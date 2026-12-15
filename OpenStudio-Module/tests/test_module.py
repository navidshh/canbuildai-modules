"""Offline tests (no Bedrock, no network). EnergyPlus tests run only when OSM_ENERGYPLUS_EXE / energyplus is found.

Run:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="osm_agent_test_")
os.environ.update({"OSM_RUNTIME_DIR": _TMP, "OSM_WEATHER_AUTO_DOWNLOAD": "0", "OSM_ROUTER_MODE": "heuristic",
                   "COGNITO_USER_POOL_ID": ""})

from app import config  # noqa: E402
from app.agent import router  # noqa: E402
from app.agent.bedrock_agent import OsmAgent  # noqa: E402
from app.converter.h2k_parser import H2KParseError, parse_h2k  # noqa: E402
from app.converter.pipeline import create_from_h2k  # noqa: E402
from app.osm_tools import project_store as store  # noqa: E402
from app.osm_tools import report as R  # noqa: E402
from app.osm_tools import tools as T  # noqa: E402

CORPUS = Path(__file__).resolve().parents[2] / "HOT2000-Module" / "representatives"
SAMPLE = CORPUS / "1A1HD00029.h2k"
TEST_EPW = Path(os.getenv("OSM_TEST_EPW", "__none__"))


class FakeBedrock:
    """Scripted Converse responses; records requests."""

    def __init__(self, script):
        self.script, self.requests = list(script), []

    def converse(self, **req):
        self.requests.append(req)
        return self.script.pop(0)


def tool_use(name, args, tid="t1"):
    return {"output": {"message": {"role": "assistant", "content": [{"toolUse": {"toolUseId": tid, "name": name,
                                                                                 "input": args}}]}},
            "stopReason": "tool_use", "usage": {"inputTokens": 100, "outputTokens": 10}}


def text(t):
    return {"output": {"message": {"role": "assistant", "content": [{"text": t}]}}, "stopReason": "end_turn",
            "usage": {"inputTokens": 50, "outputTokens": 5, "cacheReadInputTokens": 40}}


def new_project():
    return create_from_h2k("alice", SAMPLE.name, SAMPLE.read_bytes())["project_id"]


@unittest.skipUnless(SAMPLE.exists(), "HOT2000 corpus not available")
class ConverterTests(unittest.TestCase):
    def test_parse_sample(self):
        spec = parse_h2k(SAMPLE)
        self.assertGreater(spec.hfa_above, 50)
        self.assertTrue(spec.walls and spec.openings and spec.foundations)
        self.assertIn("space_heating_gj", spec.hot2000_results)

    def test_parse_rejects_garbage(self):
        with self.assertRaises(H2KParseError):
            parse_h2k(b"not xml")

    def test_weather_from_hot2000_climate_map(self):
        from app.converter import weather as wx
        for prov, loc, station, epw in (("QC_Quebec", "BEAUCEVILLE", "BEAUCEVILLE", "Beauceville"),
                                        ("ON_Ontario", "TORONTO", "TORONTO INTL", "Toronto-Pearson"),
                                        ("QC_Quebec", "MONTREAL MIRABEL", "MONTRÉAL MIRABEL  INTL", "Mirabel"),
                                        ("NL_Newfoundland_and_Labrador", "SAINT JOHN'S", "ST-JOHN'S INTL", "St.Johns")):
            with self.subTest(loc):
                st, _ = wx.hot2000_station(prov, loc)
                self.assertEqual(st["name"], station)
                cw, km = wx.nearest_cwec(st)
                self.assertIn(epw, cw["zip"])
                self.assertLess(km, 25)

    def test_corpus_sample_builds_and_translates(self):
        for f in sorted(CORPUS.glob("*.h2k"))[::120]:
            with self.subTest(f.name):
                res = create_from_h2k("bob", f.name, f.read_bytes())
                self.assertEqual(res["check"]["translation_errors"], 0, res["check"]["errors"])

    def test_openings_are_spread_out(self):
        import math
        from app.converter import massing
        from app.converter.builder import build_model
        spec = parse_h2k(SAMPLE)
        model, _ = build_model(spec, None, massing.box_spec(spec))
        door_walls, offsets = set(), []
        for s in model.getSurfaces():
            subs = list(s.subSurfaces())
            if not subs:
                continue
            vs = s.vertices()
            x0, y0 = min(v.x() for v in vs), min(v.y() for v in vs)
            length = math.hypot(max(v.x() for v in vs) - x0, max(v.y() for v in vs) - y0)
            for ss in subs:
                if ss.subSurfaceType() == "Door":
                    door_walls.add(s.nameString())
                else:
                    c = ss.centroid()
                    offsets.append(math.hypot(c.x() - x0, c.y() - y0) / length)
        self.assertGreater(len(door_walls), 1)
        self.assertAlmostEqual(sum(offsets) / len(offsets), 0.5, delta=0.15)

    def test_overhangs_follow_h2k_header_height(self):
        from app.converter import massing
        from app.converter.builder import build_model
        spec = parse_h2k(SAMPLE)
        model, _ = build_model(spec, None, massing.box_spec(spec))
        heights = set()
        eave = max(p.z() for s in model.getSurfaces() if s.surfaceType() == "Wall"
                   and s.outsideBoundaryCondition() == "Outdoors" for p in s.vertices())
        for g in model.getShadingSurfaceGroups():
            if not g.shadedSubSurface().is_initialized():
                continue
            head = max(p.z() for p in g.shadedSubSurface().get().vertices())
            for s in g.shadingSurfaces():
                v = s.vertices()
                self.assertLessEqual(min(p.z() for p in v), eave + 1e-6)  # never floating above the roof line
                depth = min(max(p.x() for p in v) - min(p.x() for p in v), max(p.y() for p in v) - min(p.y() for p in v))
                self.assertLessEqual(depth, massing.MAX_OVERHANG + 1e-6)
                heights.add(round(min(p.z() for p in v) - head, 1))
        # 1A1HD00029: main-floor windows are shaded by the roof eave (H2K header 2.46 m, clamped to the model's eave)
        self.assertTrue(any(h >= 2.0 for h in heights), heights)


@unittest.skipUnless(SAMPLE.exists(), "HOT2000 corpus not available")
class ToolTests(unittest.TestCase):
    def setUp(self):
        self.pid = new_project()

    def test_edit_creates_version_and_undo_restores(self):
        r = T.call("set_thermostat", self.pid, heating_c=20, setback_c=16)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["version"], 2)
        diff = T.call("diff_versions", self.pid, version_a=1)
        self.assertTrue(any("Heating 20C" in a for a in diff["added"]))
        self.assertTrue(T.call("undo", self.pid)["ok"])
        self.assertEqual(T.call("diff_versions", self.pid, version_a=1).get("added"), [])

    def test_hvac_swap_and_errors_are_returned(self):
        r = T.call("replace_hvac", self.pid, system="mini_split", params={"capacity_kw": 6})
        self.assertTrue(r["ok"], r)
        self.assertIn("Mini-split", json.dumps(T.call("get_hvac", self.pid)))
        self.assertFalse(T.call("replace_hvac", self.pid, system="nuclear")["ok"])
        self.assertFalse(T.call("get_object", self.pid, name="does not exist")["ok"])
        self.assertEqual(store.current_version(self.pid), 2)  # failed edits save nothing

    def test_owner_isolation(self):
        with self.assertRaises(store.ProjectError):
            store.check_owner(self.pid, "mallory")

    def test_dashboard_before_simulation(self):
        d = R.dashboard(self.pid)
        self.assertIsNone(d["results"])
        self.assertGreater(d["building"]["conditioned_floor_m2"], 50)
        self.assertTrue(any(s["role"] == "Space heating" for s in d["systems"]), d["systems"])
        self.assertTrue(d["envelope"]["components"])
        with self.assertRaises(store.ProjectError):
            R.hourly(self.pid)
        self.assertIn("<html", R.report_html(self.pid).lower())

    def test_simulation_without_weather_is_a_clear_error(self):
        r = T.call("run_simulation", self.pid, period="design_days")
        self.assertFalse(r["ok"])
        self.assertIn("weather file", r["error"])

    @unittest.skipUnless(config.ENERGYPLUS_EXE and TEST_EPW.is_file(), "set OSM_ENERGYPLUS_EXE and OSM_TEST_EPW")
    def test_design_day_simulation(self):
        ddy = TEST_EPW.with_suffix(".ddy")
        pid = create_from_h2k("alice", SAMPLE.name, SAMPLE.read_bytes(), TEST_EPW.read_bytes(),
                              ddy.read_bytes() if ddy.exists() else None)["project_id"]
        r = T.call("run_simulation", pid, period="design_days")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["severe"], 0)
        self.assertGreater(sum(r["design_loads"]["heating_w"].values()), 1000)


class RouterTests(unittest.TestCase):
    def test_heuristic(self):
        self.assertEqual(router.heuristic("What is the wall RSI?"), "query")
        self.assertEqual(router.heuristic("Change the heating setpoint to 20C"), "edit")
        self.assertEqual(router.heuristic("Compare a heat pump retrofit with better windows"), "complex")


class AllowListTests(unittest.TestCase):
    def test_groups_and_emails(self):
        from unittest import mock

        from fastapi import HTTPException

        from app import auth
        with mock.patch.object(config, "ALLOWED_GROUPS", {"openstudio-users"}), \
                mock.patch.object(config, "ALLOWED_EMAILS", {"me@example.com"}):
            auth._authorize({"cognito:groups": ["openstudio-users"]})
            auth._authorize({"email": "Me@Example.com"})
            with self.assertRaises(HTTPException) as ctx:
                auth._authorize({"cognito:groups": ["other"], "email": "x@example.com"})
            self.assertEqual(ctx.exception.status_code, 403)
        auth._authorize({})  # no allow-list configured -> open to the pool


@unittest.skipUnless(SAMPLE.exists(), "HOT2000 corpus not available")
class AgentTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, agent, pid, msg, tier=None):
        return [ev async for ev in agent.chat(pid, msg, owner="alice", tier=tier)]

    async def test_edit_turn_through_mcp(self):
        pid = new_project()
        fake = FakeBedrock([tool_use("set_infiltration", {"ach50": 3.0}), text("ACH50 set to 3.0 (v2).")])
        events = await self._run(OsmAgent(fake), pid, "Set airtightness to 3 ACH50")
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "route")
        self.assertEqual(events[0]["model"], config.MODEL_MAIN)
        self.assertIn("tool_result", kinds)
        self.assertTrue(next(e for e in events if e["type"] == "tool_result")["ok"])
        self.assertEqual(events[-1], {"type": "done", "version": 2, "changed": True})
        req = fake.requests[0]
        names = [t["toolSpec"]["name"] for t in req["toolConfig"]["tools"] if "toolSpec" in t]
        self.assertIn("replace_hvac", names)
        self.assertNotIn("project_id", json.dumps(req["toolConfig"]))  # id is injected, never exposed
        self.assertIn("cachePoint", req["system"][-1])
        self.assertEqual(len(store.read_json(pid, "chat.json")), 2)

    async def test_query_tier_is_read_only_and_can_escalate(self):
        pid = new_project()
        fake = FakeBedrock([tool_use("escalate", {"reason": "needs edit"}),
                            tool_use("set_hrv", {"flow_ls": 30}, "t2"), text("HRV added.")])
        events = await self._run(OsmAgent(fake), pid, "how is the ventilation?")
        first = [t["toolSpec"]["name"] for t in fake.requests[0]["toolConfig"]["tools"] if "toolSpec" in t]
        self.assertNotIn("set_hrv", first)
        self.assertIn("escalate", first)
        self.assertEqual(fake.requests[0]["modelId"], config.MODEL_FAST)
        self.assertEqual(fake.requests[1]["modelId"], config.MODEL_MAIN)
        self.assertTrue(events[-1]["changed"])


@unittest.skipUnless(SAMPLE.exists(), "HOT2000 corpus not available")
class ApiTests(unittest.TestCase):
    def test_upload_chat_download(self):
        from fastapi.testclient import TestClient
        from app import main
        main.agent = OsmAgent(FakeBedrock([text("The house has 3 zones.")]))
        config.GEOMETRY_AGENT = False  # no Bedrock in tests: rule-based massing
        with TestClient(main.app) as c:
            self.assertEqual(c.get("/health").status_code, 200)
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
            r = c.post("http://localhost/mcp", json=init, headers={"Accept": "application/json, text/event-stream"},
                       follow_redirects=False)
            self.assertEqual(r.status_code, 200, r.text)  # no 307 to /mcp/ (breaks behind API Gateway)
            r = c.post("/api/osm/projects", files={"h2k": (SAMPLE.name, SAMPLE.read_bytes())})
            self.assertEqual(r.status_code, 200, r.text)
            pid = r.json()["project_id"]
            self.assertEqual(r.json()["status"], "building")
            self.assertEqual(c.post("/api/osm/projects", files={"h2k": ("x.h2k", b"junk")}).status_code, 422)
            for _ in range(240):  # background build
                meta = c.get(f"/api/osm/projects/{pid}").json()["meta"]
                if meta["status"] != "building":
                    break
                time.sleep(0.25)
            self.assertEqual(meta["status"], "ready", meta)
            g = c.get(f"/api/osm/projects/{pid}/geometry").json()
            self.assertTrue(g["surfaces"] and g["subsurfaces"])
            self.assertTrue(all(len(s["vertices"]) >= 3 for s in g["surfaces"]))
            r = c.post(f"/api/osm/projects/{pid}/chat", json={"message": "How many zones?"})
            events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[-1]["type"], "done")
            r = c.post(f"/api/osm/projects/{pid}/tools/set_infiltration", json={"ach50": 2})
            self.assertEqual(r.json()["version"], 2)
            self.assertEqual(c.post(f"/api/osm/projects/{pid}/tools/get_object", json={"name": "nope"}).status_code, 400)
            r = c.get(f"/api/osm/projects/{pid}/download")
            self.assertTrue(r.content.startswith(b"\nOS:Version") or b"OS:Version" in r.content[:200])
            r = c.get(f"/api/osm/projects/{pid}/download.idf")
            self.assertEqual(r.status_code, 200)
            self.assertIn(b"Output:Meter", r.content)
            self.assertIn(".idf", r.headers["content-disposition"])
            self.assertEqual(c.get("/api/osm/projects/ffffffffffff").status_code, 404)

            # A slow model call must not leave the SSE connection silent (proxies drop idle streams).
            # Same client: the MCP session manager lifespan can only run once per process.
            class SlowBedrock(FakeBedrock):
                def converse(self, **req):
                    time.sleep(0.6)
                    return super().converse(**req)

            main.agent = OsmAgent(SlowBedrock([text("Done.")]))
            old, config.SSE_HEARTBEAT_S = config.SSE_HEARTBEAT_S, 0.2
            try:
                r = c.post(f"/api/osm/projects/{pid}/chat", json={"message": "How many zones?", "tier": "query"})
            finally:
                config.SSE_HEARTBEAT_S = old
            self.assertIn(": ping", r.text)
            events = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[-1]["type"], "done")


if __name__ == "__main__":
    unittest.main()


class PlanTests(unittest.TestCase):
    """Architectural plan (PDF) projects: geometry from the (scripted) plan reader, inputs completed by the user."""

    def test_location_is_asked_never_guessed(self):
        from app.converter import plan_inputs as P
        plan = json.loads((Path(__file__).with_name("data") / "sample_plan.json").read_text())
        plan["project"] = {"house_type": "Single detached"}  # drawings without address or north arrow
        ctx = P.context(plan)
        st, err = P.update(P.from_plan(plan), typical="all", context=ctx)
        self.assertEqual(err, [])
        self.assertTrue({"province", "city", "front_faces"} <= set(P.readiness(st, ctx)["missing"]))
        st, err = P.update(st, values={"province": "QC", "city": "OTTAWA INTL"}, context=ctx)
        self.assertTrue(err)  # not a station in Quebec
        st, err = P.update(st, values={"province": "QC", "city": "BEAUCEVILLE", "front_faces": "S"}, context=ctx)
        self.assertEqual(err, [])
        self.assertEqual(P.readiness(st, ctx)["missing"], [])
        st, _ = P.update(st, confirm=P.readiness(st, ctx)["unconfirmed"], context=ctx)
        self.assertTrue(P.readiness(st, ctx)["ready"])
        self.assertEqual(P.build_spec(plan, P.plain(st)).weather_location, "BEAUCEVILLE")

    def test_plan_upload_inputs_gate_simulation(self):
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from app import main
        data = Path(__file__).with_name("data")
        plan = json.loads((data / "sample_plan.json").read_text())
        fake = FakeBedrock([tool_use("check_plan", {"plan": plan}), tool_use("submit_plan", {"plan": plan}, "t2")])
        config.PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
        c = TestClient(main.app)  # no lifespan: the MCP session manager may only start once per process
        with patch("app.agent.bedrock_agent.bedrock_client", return_value=fake):
            self.assertEqual(c.post("/api/osm/projects", files={"plan": ("x.pdf", b"%PDF-1.4 junk")}).status_code, 422)
            r = c.post("/api/osm/projects", files={"plan": ("maple.pdf", (data / "sample_plan.pdf").read_bytes())})
            self.assertEqual(r.status_code, 200, r.text)
            pid = r.json()["project_id"]
            for _ in range(240):
                meta = c.get(f"/api/osm/projects/{pid}").json()["meta"]
                if meta["status"] != "building":
                    break
                time.sleep(0.25)
            self.assertEqual(meta["status"], "ready", meta)
            self.assertFalse(meta["inputs_ready"])
            first = fake.requests[0]["messages"][0]["content"]
            self.assertTrue(any("image" in b for b in first) and any("MAPLE STREET" in b.get("text", "") for b in first))
            g = c.get(f"/api/osm/projects/{pid}/geometry").json()
            self.assertTrue(any(s["type"] == "Door" for s in g["subsurfaces"]))
            inp = c.get(f"/api/osm/projects/{pid}/inputs").json()
            self.assertFalse(inp["ready"])
            self.assertIn("wall_rsi", inp["unconfirmed"])
            self.assertIn("heating_system", inp["missing"])
            self.assertEqual(c.post(f"/api/osm/projects/{pid}/simulate", json={"period": "annual"}).status_code, 409)
            self.assertEqual(c.put(f"/api/osm/projects/{pid}/inputs", json={"values": {"wall_rsi": 99}}).status_code, 400)

            def put(body):
                r = c.put(f"/api/osm/projects/{pid}/inputs", json=body)
                self.assertEqual(r.status_code, 200, r.text)
                for _ in range(240):
                    r = c.get(f"/api/osm/projects/{pid}/inputs").json()
                    if r["rebuild"].get("status") != "running":
                        return r
                    time.sleep(0.25)

            r = put({"values": {"heating_system": "heat_pump", "ach50": 1.5}, "typical": "all"})
            self.assertEqual(r["rebuild"]["status"], "done", r["rebuild"])
            self.assertFalse(r["ready"])  # plan values still unconfirmed
            r = put({"confirm": r["unconfirmed"]})
            self.assertTrue(r["ready"], r)
            hvac = {f["key"]: f for f in r["sections"]["hvac"]["fields"]}
            self.assertEqual(hvac["heating_fuel"]["source"], "typical")
            self.assertNotIn("cooling", hvac)  # a heat pump provides the cooling
            self.assertTrue(c.get(f"/api/osm/projects/{pid}").json()["meta"]["inputs_ready"])
            d = c.get(f"/api/osm/projects/{pid}/results").json()
            self.assertTrue(any("heat pump" in (s.get("equipment") or "").lower() for s in d["systems"]), d["systems"])
            self.assertEqual(d["building"]["ach50"], 1.5)
            if not TEST_EPW.exists():
                return
            r = c.post(f"/api/osm/projects/{pid}/weather", files={"epw": ("w.epw", TEST_EPW.read_bytes())})
            self.assertEqual(r.status_code, 200, r.text)
            r = c.post(f"/api/osm/projects/{pid}/simulate", json={"period": "design_days", "wait": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json().get("severe"), 0, r.json())
