"""Schedule helpers: build rulesets from compact hourly profiles and describe them compactly."""

from __future__ import annotations

import openstudio

OS = openstudio.model
Profile = list[tuple[float, float]]  # [(until_hour, value), ...] ending at 24

LIMITS = {"fraction": ("Fraction", 0.0, 1.0, "Dimensionless"),
          "temperature": ("Temperature", None, None, "Temperature"),
          "activity": ("Activity Level", 0.0, None, "ActivityLevel"),
          "onoff": ("On/Off", 0.0, 1.0, "Availability")}
DAY_SETTERS = {"monday": "setApplyMonday", "tuesday": "setApplyTuesday", "wednesday": "setApplyWednesday",
               "thursday": "setApplyThursday", "friday": "setApplyFriday", "saturday": "setApplySaturday",
               "sunday": "setApplySunday"}
DAY_GROUPS = {"weekdays": ["monday", "tuesday", "wednesday", "thursday", "friday"], "weekends": ["saturday", "sunday"]}


def type_limits(model: OS.Model, kind: str) -> OS.ScheduleTypeLimits:
    name, lo, hi, unit = LIMITS[kind]
    found = model.getScheduleTypeLimitsByName(name)
    if found.is_initialized():
        return found.get()
    t = OS.ScheduleTypeLimits(model)
    t.setName(name)
    if lo is not None:
        t.setLowerLimitValue(lo)
    if hi is not None:
        t.setUpperLimitValue(hi)
    t.setNumericType("Discrete" if kind == "onoff" else "Continuous")
    t.setUnitType(unit)
    return t


def validate_profile(profile) -> Profile:
    prof = [(float(h), float(v)) for h, v in profile]
    if not prof:
        raise ValueError("profile is empty")
    hours = [h for h, _ in prof]
    if hours != sorted(hours) or len(set(hours)) != len(hours) or hours[0] <= 0 or abs(hours[-1] - 24) > 1e-6:
        raise ValueError("profile must be [[until_hour, value], ...] with increasing hours ending at 24")
    return prof


def set_day(day: OS.ScheduleDay, profile: Profile) -> None:
    day.clearValues()
    for h, v in validate_profile(profile):
        hh = int(h)
        mm = int(round((h - hh) * 60))
        day.addValue(openstudio.Time(0, hh, mm, 0), v)


def ruleset(model: OS.Model, name: str, profile: Profile, kind: str = "fraction") -> OS.ScheduleRuleset:
    s = OS.ScheduleRuleset(model)
    s.setName(name)
    s.setScheduleTypeLimits(type_limits(model, kind))
    day = s.defaultDaySchedule()
    day.setName(name + " Default")
    set_day(day, profile)
    s.setSummerDesignDaySchedule(day)
    s.setWinterDesignDaySchedule(day)
    return s


def day_profile(day: OS.ScheduleDay) -> list[list[float]]:
    return [[round(t.totalHours(), 3), round(v, 4)] for t, v in zip(day.times(), day.values())]


def full_load_hours(profile) -> float:
    t0, tot = 0.0, 0.0
    for h, v in profile:
        tot += (h - t0) * v
        t0 = h
    return tot


def describe(sched: OS.Schedule) -> dict:
    out = {"name": sched.nameString(), "type": sched.iddObjectType().valueName().replace("OS_", "")}
    rs = sched.to_ScheduleRuleset()
    if rs.is_initialized():
        rs = rs.get()
        out["default_day"] = day_profile(rs.defaultDaySchedule())
        out["rules"] = []
        for r in rs.scheduleRules():
            days = [d for d, _ in DAY_SETTERS.items() if getattr(r, "apply" + d.capitalize())()]
            sd, ed = r.startDate(), r.endDate()
            out["rules"].append({"name": r.nameString(), "days": days,
                                 "dates": (f"{sd.get().monthOfYear().value()}/{sd.get().dayOfMonth()}-"
                                           f"{ed.get().monthOfYear().value()}/{ed.get().dayOfMonth()}")
                                 if sd.is_initialized() and ed.is_initialized() else "all year",
                                 "profile": day_profile(r.daySchedule())})
        out["limits"] = rs.scheduleTypeLimits().get().nameString() if rs.scheduleTypeLimits().is_initialized() else ""
        return out
    sc = sched.to_ScheduleConstant()
    if sc.is_initialized():
        out["value"] = sc.get().value()
        return out
    out["idf"] = str(sched.idfObject())[:1500]
    return out


def set_rule_profile(rs: OS.ScheduleRuleset, profile: Profile, days: str = "all",
                     start: tuple[int, int] | None = None, end: tuple[int, int] | None = None) -> str:
    """Apply a profile to all days (default day), or add a rule for weekdays/weekends/specific days/dates."""
    validate_profile(profile)
    if days == "all" and start is None:
        set_day(rs.defaultDaySchedule(), profile)
        for r in rs.scheduleRules():  # a full-year default replaces existing rules
            r.remove()
        if rs.summerDesignDaySchedule().handle() != rs.defaultDaySchedule().handle():
            set_day(rs.summerDesignDaySchedule(), profile)
        if rs.winterDesignDaySchedule().handle() != rs.defaultDaySchedule().handle():
            set_day(rs.winterDesignDaySchedule(), profile)
        return "default day profile replaced (all days, rules cleared)"
    selected = DAY_GROUPS.get(days, [d.strip() for d in days.split(",")] if days != "all" else list(DAY_SETTERS))
    unknown = [d for d in selected if d not in DAY_SETTERS]
    if unknown:
        raise ValueError(f"unknown days {unknown}; use all, weekdays, weekends or monday,tuesday,...")
    rule = OS.ScheduleRule(rs)
    rule.setName(f"{rs.nameString()} {days}" + (f" {start}-{end}" if start else ""))
    for d in selected:
        getattr(rule, DAY_SETTERS[d])(True)
    if start and end:
        rule.setStartDate(openstudio.Date(openstudio.MonthOfYear(start[0]), start[1]))
        rule.setEndDate(openstudio.Date(openstudio.MonthOfYear(end[0]), end[1]))
    set_day(rule.daySchedule(), profile)
    rs.setScheduleRuleIndex(rule, 0)  # highest priority
    return f"rule '{rule.nameString()}' added"
