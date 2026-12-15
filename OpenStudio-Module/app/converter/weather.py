"""Find, download and attach CWEC weather files (climate.onebuilding.org) and their design days."""

from __future__ import annotations

import difflib
import io
import json
import math
import re
import unicodedata
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

import openstudio

from .. import config

OS = openstudio.model
_LISTING_CACHE: dict[str, list[str]] = {}
_UA = {"User-Agent": "osm-agent/0.1 (+api-surrogate-test)"}


@dataclass
class WeatherFiles:
    station: str
    epw: Path
    ddy: Path | None
    stat: Path | None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def list_stations(province_folder: str) -> list[str]:
    """CWEC2020 zip names in a province folder (cached per process)."""
    if province_folder not in _LISTING_CACHE:
        url = f"{config.WEATHER_BASE_URL}/{province_folder}/"
        with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=30) as r:
            html = r.read().decode("utf-8", "ignore")
        names = sorted(set(re.findall(r'href="([^"/]+_CWEC2020\.zip)"', html)))
        _LISTING_CACHE[province_folder] = names
    return _LISTING_CACHE[province_folder]


def _station_city(zip_name: str) -> str:
    # CAN_QC_Montreal-Trudeau.Intl.AP.716270_CWEC2020.zip -> "montreal trudeau intl ap"
    core = zip_name.split("_", 2)[2].rsplit("_", 1)[0]
    return _norm(core.rsplit(".", 1)[0].replace(".", " "))


def search_stations(province_folder: str, query: str, limit: int = 5) -> list[tuple[str, float]]:
    q = _norm(query)
    scored = []
    for name in list_stations(province_folder):
        city = _station_city(name)
        score = difflib.SequenceMatcher(None, q, city).ratio()
        if city.startswith(q) or (len(q.split(" ")[0]) > 3 and q.split(" ")[0] == city.split(" ")[0]):
            score = max(score, 0.9)
        scored.append((name, round(score, 3)))
    return sorted(scored, key=lambda t: -t[1])[:limit]


def download_station(province_folder: str, zip_name: str) -> WeatherFiles:
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+_CWEC2020\.zip", zip_name):
        raise ValueError("Unexpected weather file name")
    dest = config.WEATHER_DIR / zip_name.removesuffix(".zip")
    if not any(dest.glob("*.epw")):
        dest.mkdir(parents=True, exist_ok=True)
        url = f"{config.WEATHER_BASE_URL}/{province_folder}/{zip_name}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=60) as r:
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for member in z.namelist():
                if member.lower().endswith((".epw", ".ddy", ".stat")) and "/" not in member:
                    (dest / member).write_bytes(z.read(member))
    return _files_in(dest, zip_name.removesuffix(".zip"))


def _files_in(folder: Path, station: str) -> WeatherFiles:
    epw = next(folder.glob("*.epw"))
    return WeatherFiles(station, epw, next(folder.glob("*.ddy"), None), next(folder.glob("*.stat"), None))


_DATA = Path(__file__).with_name("data")
_INDEX: dict[str, list[dict]] = {}


def _index(name: str) -> list[dict]:
    if name not in _INDEX:
        _INDEX[name] = json.loads((_DATA / f"{name}.json").read_text(encoding="utf-8"))
    return _INDEX[name]


def _km(a: dict, b: dict) -> float:
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    c = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    return 6371.0 * math.acos(max(-1.0, min(1.0, c)))


def _tokens(s: str) -> list[str]:
    alias = {"saint": "st", "sainte": "ste", "mount": "mt", "fort": "ft", "international": "intl"}
    return [alias.get(t, t) for t in _norm(s).split()]


def hot2000_station(province_folder: str, location: str) -> tuple[dict | None, str]:
    """HOT2000 climate-map station (one per HOT2000 climate zone) for an H2K weather location.
    Returns (station, how): exact name match, else the best name match in the province (older Wth110 libraries
    use e.g. 'TORONTO' or 'SAINT JOHN'S' where the map has 'TORONTO INTL' / 'ST-JOHN'S INTL')."""
    prov = (province_folder or "")[:2]
    q = _tokens(location or "")
    if not q:
        return None, ""
    cands = [s for s in _index("hot2000_stations") if not prov or s["prov"] == prov]
    for s in cands:
        if _tokens(s["name"]) == q:
            return s, "exact"
    best, score = None, 0.0
    for s in cands:
        n = _tokens(s["name"])
        r = difflib.SequenceMatcher(None, " ".join(q), " ".join(n)).ratio()
        if set(q) <= set(n):
            r = max(r, 0.9)
        elif n[0] == q[0] and len(q[0]) > 3:
            r = max(r, 0.85)
        r += 0.01 * ("intl" in n)  # several stations for one city: the airport one (older libraries' default)
        if r > score:
            best, score = s, r
    return (best, f"name match {score:.2f}") if score >= 0.75 else (None, "")


def nearest_cwec(station: dict) -> tuple[dict, float]:
    """Closest CWEC2020 EPW location to a point {lat, lon}; returns (cwec entry, distance km)."""
    best = min(_index("cwec2020_stations"), key=lambda c: _km(station, c))
    return best, _km(station, best)


def resolve_for_spec(province_folder: str, location: str) -> tuple[WeatherFiles | None, str]:
    """CWEC2020 weather for an H2K weather location: the HOT2000 climate-map station's coordinates -> nearest
    CWEC2020 EPW; locations not on the map fall back to matching CWEC2020 file names. Returns (files, message)."""
    if not province_folder or not location:
        return None, "H2K file has no weather region/location"
    st, how = hot2000_station(province_folder, location)
    if st is not None:
        cw, km = nearest_cwec(st)
        try:
            files = download_station(cw["folder"], cw["zip"])
        except OSError as exc:
            return None, f"Weather download failed ({exc})"
        hdd = f", HDD {cw['hdd']} vs HOT2000 {st['hdd']:.0f}" if cw.get("hdd") else ""
        return files, (f"Weather station {files.station}: nearest CWEC2020 file ({km:.0f} km) to HOT2000 station "
                       f"{st['name']}, {st['prov']} ({how} for '{location}'){hdd}")
    try:
        matches = search_stations(province_folder, location, 3)
    except OSError as exc:
        return None, f"Weather listing unavailable ({exc}); attach an EPW manually"
    if not matches or matches[0][1] < 0.6:
        return None, f"No CWEC2020 station close to '{location}' in {province_folder}; candidates: {matches}"
    try:
        files = download_station(province_folder, matches[0][0])
    except OSError as exc:
        return None, f"Weather download failed ({exc})"
    return files, f"Weather station {files.station} (match {matches[0][1]:.2f} for '{location}')"


# ---------------------------------------------------------------- attach to a model
def _epw_monthly_means(epw: Path) -> list[float]:
    sums, counts = [0.0] * 12, [0] * 12
    with epw.open(encoding="latin-1") as fh:
        for i, line in enumerate(fh):
            if i < 8:
                continue
            parts = line.split(",")
            if len(parts) > 6:
                m = int(parts[1]) - 1
                sums[m] += float(parts[6])
                counts[m] += 1
    return [s / c for s, c in zip(sums, counts) if c]


def attach_weather(model: OS.Model, epw: Path, ddy: Path | None = None) -> list[str]:
    """Set the weather file, site location, water-mains temperatures and design days. Returns notes."""
    notes = []
    epw_file = openstudio.EpwFile(openstudio.path(str(epw)))
    OS.WeatherFile.setWeatherFile(model, epw_file)
    site = model.getSite()
    site.setName(f"{epw_file.city()}, {epw_file.stateProvinceRegion()}")
    site.setLatitude(epw_file.latitude())
    site.setLongitude(epw_file.longitude())
    site.setTimeZone(epw_file.timeZone())
    site.setElevation(epw_file.elevation())
    means = _epw_monthly_means(epw)
    if len(means) == 12:
        mains = model.getSiteWaterMainsTemperature()
        mains.setAnnualAverageOutdoorAirTemperature(sum(means) / 12)
        mains.setMaximumDifferenceInMonthlyAverageOutdoorAirTemperatures(max(means) - min(means))
    notes.append(f"Weather file {epw.name} attached")
    if ddy is not None and ddy.exists():
        ddy_model = openstudio.energyplus.loadAndTranslateIdf(openstudio.path(str(ddy)))
        if ddy_model.is_initialized():
            chosen = [d for d in ddy_model.get().getDesignDays()
                      if re.search(r"Htg 99\.6% Condns DB|Clg 1% Condns DB=>MWB", d.nameString())]
            if chosen:
                for d in model.getDesignDays():
                    d.remove()
                for d in chosen:
                    d.clone(model)
                notes.append("Design days: " + "; ".join(d.nameString() for d in chosen))
    return notes


def fallback_design_days(model: OS.Model, hdd: float) -> str:
    """Rough design days from heating degree-days when no DDY is available (replace with real ones)."""
    t_heat = round(4.5 - 0.0066 * hdd, 1)
    for name, month, tdb, rng, twb, dtype, clear in (
        (f"Estimated heating design day {t_heat}C (from HDD {hdd:.0f})", 1, t_heat, 0.0, t_heat, "WinterDesignDay", 0.0),
        ("Estimated cooling design day 30C/22C", 7, 30.0, 10.0, 22.0, "SummerDesignDay", 1.0),
    ):
        dd = OS.DesignDay(model)
        dd.setName(name)
        dd.setMonth(month)
        dd.setDayOfMonth(21)
        dd.setMaximumDryBulbTemperature(tdb)
        dd.setDailyDryBulbTemperatureRange(rng)
        dd.setHumidityConditionType("WetBulb")
        dd.setWetBulbOrDewPointAtMaximumDryBulb(twb)
        dd.setWindSpeed(5.0 if dtype == "WinterDesignDay" else 3.0)
        dd.setDayType(dtype)
        dd.setSkyClearness(clear)
    return f"No DDY file: estimated heating design temperature {t_heat} C from HDD"
