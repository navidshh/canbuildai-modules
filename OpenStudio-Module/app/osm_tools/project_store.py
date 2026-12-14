"""Project/version store on local disk.

runtime/projects/{id}/
    meta.json      owner, name, created, versions [{n, note, created}], weather {epw, ddy, station}
    source.h2k     uploaded HOT2000 file
    spec.json      parsed BuildingSpec (for reference + HOT2000 results)
    v001.osm ...   every edit saves a new version; undo/revert copy an older one forward (linear history)
    chat.json      text-only conversation history for the agent
    runs/          EnergyPlus runs
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path

import openstudio

from .. import config

OS = openstudio.model
_ID_RE = re.compile(r"^[a-f0-9]{12}$")
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()
_cache: "OrderedDict[tuple[str, int], OS.Model]" = OrderedDict()
_CACHE_SIZE = 8


class ProjectError(Exception):
    pass


def _lock(pid: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(pid, threading.RLock())


def project_dir(pid: str) -> Path:
    if not _ID_RE.match(pid or ""):
        raise ProjectError(f"invalid project id '{pid}'")
    d = config.PROJECTS_DIR / pid
    if not d.exists():
        raise ProjectError(f"project '{pid}' not found")
    return d


def _meta_path(pid: str) -> Path:
    return project_dir(pid) / "meta.json"


def _retry(fn, tries: int = 20):
    # Windows refuses to replace a file that another thread is reading (and vice versa).
    for i in range(tries):
        try:
            return fn()
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05)


def load_meta(pid: str) -> dict:
    return json.loads(_retry(lambda: _meta_path(pid).read_text(encoding="utf-8")))


def save_meta(pid: str, meta: dict) -> None:
    p = _meta_path(pid)
    tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(meta, indent=1), encoding="utf-8")
    _retry(lambda: tmp.replace(p))


def create_project(owner: str, name: str, h2k_bytes: bytes | None = None) -> str:
    pid = uuid.uuid4().hex[:12]
    d = config.PROJECTS_DIR / pid
    (d / "runs").mkdir(parents=True)
    if h2k_bytes is not None:
        (d / "source.h2k").write_bytes(h2k_bytes)
    meta = {"id": pid, "owner": owner, "name": name, "created": time.time(), "versions": [], "weather": {}}
    (d / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    return pid


def list_projects(owner: str | None = None) -> list[dict]:
    out = []
    if not config.PROJECTS_DIR.exists():
        return out
    for d in config.PROJECTS_DIR.iterdir():
        mp = d / "meta.json"
        if mp.exists():
            meta = json.loads(mp.read_text(encoding="utf-8"))
            if owner is None or meta.get("owner") == owner:
                out.append({k: meta.get(k) for k in ("id", "name", "created", "status")} | {"versions": len(meta["versions"])})
    return sorted(out, key=lambda m: m["created"], reverse=True)


def check_owner(pid: str, owner: str | None) -> dict:
    meta = load_meta(pid)
    if owner is not None and meta.get("owner") not in (owner, None):
        raise ProjectError(f"project '{pid}' not found")
    return meta


def delete_project(pid: str) -> None:
    d = project_dir(pid)
    with _lock(pid):
        for k in [k for k in _cache if k[0] == pid]:
            _cache.pop(k, None)
        shutil.rmtree(d)


def version_path(pid: str, n: int) -> Path:
    return project_dir(pid) / f"v{n:03d}.osm"


def current_version(pid: str) -> int:
    v = load_meta(pid)["versions"]
    if not v:
        raise ProjectError("project has no model yet")
    return v[-1]["n"]


def load_model(pid: str, version: int | None = None) -> OS.Model:
    """Returns a private copy of the model (callers may mutate it and save_version it)."""
    n = version or current_version(pid)
    key = (pid, n)
    with _lock(pid):
        if key not in _cache:
            p = version_path(pid, n)
            if not p.exists():
                raise ProjectError(f"version {n} not found")
            m = OS.Model.load(openstudio.path(str(p)))
            if not m.is_initialized():
                raise ProjectError(f"version {n} could not be loaded")
            _cache[key] = m.get()
            while len(_cache) > _CACHE_SIZE:
                _cache.popitem(last=False)
        _cache.move_to_end(key)
        return _cache[key].clone(True).to_Model()


def save_version(pid: str, model: OS.Model, note: str) -> int:
    with _lock(pid):
        meta = load_meta(pid)
        n = (meta["versions"][-1]["n"] + 1) if meta["versions"] else 1
        model.save(openstudio.path(str(version_path(pid, n))), True)
        meta["versions"].append({"n": n, "note": note[:300], "created": time.time()})
        save_meta(pid, meta)
        _cache[(pid, n)] = model.clone(True).to_Model()
        return n


@contextmanager
def editing(pid: str, note: str):
    """with editing(pid, "set HRV") as m: ...  -> saves a new version unless the block raises.
    Yields a dict holder so the block can override the note: holder['note'] = '...'."""
    with _lock(pid):
        model = load_model(pid)
        holder = {"model": model, "note": note, "skip": False}
        yield holder
        if not holder["skip"]:
            holder["version"] = save_version(pid, model, holder["note"])


def revert(pid: str, to_version: int | None = None) -> int:
    """Copy an older version forward as the new head (to_version defaults to the one before the head)."""
    with _lock(pid):
        vs = load_meta(pid)["versions"]
        if to_version is None:
            if len(vs) < 2:
                raise ProjectError("nothing to undo")
            to_version = vs[-2]["n"]
        m = load_model(pid, to_version)
        return save_version(pid, m, f"revert to v{to_version}")


def save_json(pid: str, name: str, data) -> None:
    (project_dir(pid) / name).write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")


def read_json(pid: str, name: str, default=None):
    p = project_dir(pid) / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def run_dir(pid: str) -> Path:
    d = project_dir(pid) / "runs" / time.strftime("%Y%m%d-%H%M%S")
    d.mkdir(parents=True, exist_ok=True)
    return d


def store_weather(pid: str, epw_bytes: bytes, ddy_bytes: bytes | None, station: str) -> dict:
    d = project_dir(pid)
    (d / "weather.epw").write_bytes(epw_bytes)
    if ddy_bytes:
        (d / "weather.ddy").write_bytes(ddy_bytes)
    w = {"epw": str(d / "weather.epw"), "ddy": str(d / "weather.ddy") if ddy_bytes else None, "station": station,
         "uploaded": True}
    meta = load_meta(pid)
    meta["weather"] = w
    save_meta(pid, meta)
    return w
