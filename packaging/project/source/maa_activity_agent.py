#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Autonomous SideStory clear + lowest-net-stock 4000-sanity shop-clear agent.

Responsibilities:
1. Dual-source active SideStory discovery: merges StageActivityV2.json with local
   MaaResource (version.json + Arknights-Tile-Pos/overview.json + stages.json +
   item_index.json) so Day-1 events work immediately even before GUI API updates.
2. Net-inventory T3 material stage selection:
   net_stock = depot_stock - (active_cultivation_demand + active_mastery_demand).
   Picks the lowest-net-stock farmable T3 stage while spent_sanity < target_sanity.
3. Per-event sanity budget ledger (default 4000 sanity to clear the event shop),
   idempotent run accounting, and one-time Telegram reminder upon reaching target.
4. Autonomous stage-clear matcher & runner: queries PRTS Copilot sets / hot guides,
   enforces 100% owned operators from operator-box.json (support_unit_usage = 0),
   separates tutorial (*-TR-*) 2-star bypass from 3-star combat stages, and patches
   per-run tasks.json snapshots for ST story-stage transitions & Day-1 stage nav.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import copy
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable, Mapping, Sequence
import urllib.parse
import urllib.request

CN_TZ = timezone(timedelta(hours=8))
GAME_DAY_OFFSET_HOURS = 4
SCHEMA_VERSION = 1
DEFAULT_TARGET_SANITY = 4000
DEFAULT_RERUN_TARGET_SANITY = 2000
MIN_TARGET_SANITY = 100
MAX_TARGET_SANITY = 50000
MAX_STAGE_FAILURES = 2
MAX_CLEAR_FAILED_DAYS = 2
MAX_PROCESSED_RUNS = 240
PRTS_BASE_URL = "https://prts.maa.plus"


def _resolve_default_paths() -> tuple[Path, Path, Path, Path, Path, Path]:
    script_dir = Path(os.environ.get("MAA_HOME") or Path(__file__).resolve().parent)
    config_dir = Path(
        os.environ.get("MAA_CONFIG_DIR")
        or (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "maa")
    )
    data_dir = Path(
        os.environ.get("MAA_DATA_DIR")
        or (Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "maa")
    )
    cache_dir = Path(
        os.environ.get("MAA_CACHE_DIR")
        or (Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "maa")
    )
    resource_dir = Path(os.environ.get("MAA_RESOURCE_DIR") or (data_dir / "resource"))
    activity_file = Path(
        os.environ.get("MAA_ACTIVITY_FILE") or (cache_dir / "StageActivityV2.json")
    )
    copilot_cache = (
        Path(os.environ["MAA_COPILOT_CACHE_DIR"])
        if os.environ.get("MAA_COPILOT_CACHE_DIR")
        else (cache_dir / "activity-copilot")
    )
    legacy_copilot = Path("/root/.cache/maa/activity-copilot")
    return script_dir, config_dir, resource_dir, activity_file, copilot_cache, legacy_copilot


(
    SCRIPT_DIR,
    DEFAULT_CONFIG_DIR,
    DEFAULT_RESOURCE_DIR,
    DEFAULT_ACTIVITY_FILE,
    _INIT_COPILOT_CACHE_DIR,
    LEGACY_COPILOT_CACHE_DIR,
) = _resolve_default_paths()
DEFAULT_COPILOT_CACHE_DIR = _INIT_COPILOT_CACHE_DIR
MAX_RETAINED_EVENTS = 12
EVENT_PRUNE_AGE_DAYS = 180
COPILOT_CACHE_PRUNE_AGE_DAYS = 60
COPILOT_CACHE_MIN_KEEP_DIRS = 4
CATALOG_FILENAME = "maa-cultivation-data.json"
ACTIVITY_RUN_TASK_NAME = "cultivation-activity-agent-run"


def _effective_copilot_cache_root(cache_root: str | Path | None) -> Path:
    if cache_root is not None:
        return Path(cache_root)
    if DEFAULT_COPILOT_CACHE_DIR != _INIT_COPILOT_CACHE_DIR:
        return DEFAULT_COPILOT_CACHE_DIR
    if os.environ.get("MAA_COPILOT_CACHE_DIR"):
        return Path(os.environ["MAA_COPILOT_CACHE_DIR"])
    if os.environ.get("MAA_CACHE_DIR"):
        return Path(os.environ["MAA_CACHE_DIR"]) / "activity-copilot"
    return DEFAULT_COPILOT_CACHE_DIR


def _resolve_client_type(config_dir: str | Path | None) -> str:
    if config_dir is None:
        return "Official"
    try:
        from maa_schedule_control import resolve_active_client

        resolved = resolve_active_client(config_dir)
        if isinstance(resolved, tuple) and resolved and isinstance(resolved[0], str):
            return resolved[0]
    except Exception:
        pass
    return "Official"


def _configured_proxy_url(config_dir: str | Path | None = None) -> str:
    try:
        from maa_schedule_control import load_runtime_settings, runtime_settings_file

        cfg_dir = Path(config_dir) if config_dir is not None else DEFAULT_CONFIG_DIR
        if config_dir is not None or runtime_settings_file(cfg_dir).is_file():
            settings = load_runtime_settings(cfg_dir)
            val = str((settings.get("network") or {}).get("http_proxy") or "").strip()
            if val:
                return val
    except Exception:
        pass
    return str(os.environ.get("MAA_RT_HTTP_PROXY") or "").strip()

DEFAULT_ENTRY_KEYWORDS: dict[str, list[str]] = {
    "星星不愿入睡": ["美梦时间"],
}
NON_SIDESTORY_TITLE_KEYWORDS = (
    "故事集",
    "危机合约",
    "集成战略",
    "生息演算",
    "纷争演绎",
    "矢量突破",
    "尖灭测试",
    "卫戍协议",
    "促融共竞",
    "引航者试炼",
    "多维合作",
    "保全派驻",
)

_THREAD_LOCK = threading.RLock()
_ACT_NUM_RE = re.compile(r"^act(\d+)side$", re.IGNORECASE)
_MAIN_STAGE_RE = re.compile(r"^([A-Za-z0-9]+)-(\d+)$")
_TR_STAGE_RE = re.compile(r"^([A-Za-z0-9]+)-TR-(\d+)$", re.IGNORECASE)
_ST_STAGE_RE = re.compile(r"^([A-Za-z0-9]+)-ST-(\d+)$", re.IGNORECASE)
_T3_ITEM_ID_RE = re.compile(r"^3[01]\d+3$")
_LOAD_STAGE_RE = re.compile(r'"what"\s*:\s*"CopilotListLoadTaskFileSuccess".*?"stage_name"\s*:\s*"([^"]+)"')
_COPILOT_CLI_LOAD_RE = re.compile(r"Loading copilot task file.*?for stage\s+([A-Za-z0-9_-]+)", re.IGNORECASE)


class ActivityAgentError(ValueError):
    def __init__(self, message: str, *, status: int = 400, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _now_cn(now: datetime | str | None = None) -> datetime:
    if isinstance(now, datetime):
        return now.replace(tzinfo=CN_TZ) if now.tzinfo is None else now.astimezone(CN_TZ)
    if isinstance(now, str) and now.strip():
        parsed = datetime.fromisoformat(now.strip().replace("/", "-").replace(" ", "T").replace("Z", "+00:00"))
        return parsed.replace(tzinfo=CN_TZ) if parsed.tzinfo is None else parsed.astimezone(CN_TZ)
    return datetime.now(CN_TZ)


def _iso_cn(value: datetime | None = None) -> str:
    return (value or _now_cn()).astimezone(CN_TZ).isoformat()


def _game_day_cn(now: datetime | str | None = None) -> str:
    return (_now_cn(now) - timedelta(hours=4)).strftime("%Y-%m-%d")


def _parse_iso(raw: str) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return _now_cn(raw)
    except ValueError:
        return None


def _read_optional_json(path: str | Path | None) -> Any:
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: str | Path, value: Mapping[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            try:
                os.unlink(name)
            except OSError:
                pass


@contextmanager
def _agent_lock(config_dir: str | Path):
    directory = Path(config_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / "activity-agent.lock"
    with _THREAD_LOCK:
        with lock_path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt

                if handle.tell() == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "settings": {
            "enabled": False,
            "auto_clear": True,
            "target_sanity": DEFAULT_TARGET_SANITY,
            "rerun_target_sanity": DEFAULT_RERUN_TARGET_SANITY,
            "allow_clear_medicine": False,
            "entry_keywords": copy.deepcopy(DEFAULT_ENTRY_KEYWORDS),
        },
        "runtime": {
            "status": "idle",
            "message": "",
            "updated_at": "",
        },
        "events": {},
    }


def _normalize_entry_keywords(raw: Any) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = copy.deepcopy(DEFAULT_ENTRY_KEYWORDS)
    if isinstance(raw, Mapping):
        for k, val in raw.items():
            key = str(k or "").strip()
            if not key:
                continue
            if isinstance(val, str):
                words = [w.strip() for w in re.split(r"[,，/|]+", val) if w.strip()]
            elif isinstance(val, list):
                words = [str(w).strip() for w in val if isinstance(w, str) and w.strip()]
            else:
                continue
            if words:
                merged[key] = words[:6]
            else:
                # Explicit empty list clears even a built-in default keyword.
                merged[key] = []
    return merged


def load_state(config_dir: str | Path) -> dict[str, Any]:
    path = Path(config_dir) / "activity-agent.json"
    if not path.is_file():
        return default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ActivityAgentError("活动代理状态不可读，未覆盖现有数据") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        raise ActivityAgentError("活动代理状态版本或结构无效")
    settings = raw.get("settings")
    if not isinstance(settings, dict):
        settings = {}
    target_sanity = settings.get("target_sanity", DEFAULT_TARGET_SANITY)
    if type(target_sanity) is not int or not (MIN_TARGET_SANITY <= target_sanity <= MAX_TARGET_SANITY):
        target_sanity = DEFAULT_TARGET_SANITY
    rerun_target_sanity = settings.get("rerun_target_sanity", DEFAULT_RERUN_TARGET_SANITY)
    if type(rerun_target_sanity) is not int or not (MIN_TARGET_SANITY <= rerun_target_sanity <= MAX_TARGET_SANITY):
        rerun_target_sanity = DEFAULT_RERUN_TARGET_SANITY
    norm_settings = {
        "enabled": bool(settings.get("enabled", False)),
        "auto_clear": bool(settings.get("auto_clear", True)),
        "target_sanity": target_sanity,
        "rerun_target_sanity": rerun_target_sanity,
        "allow_clear_medicine": bool(settings.get("allow_clear_medicine", False)),
        "entry_keywords": _normalize_entry_keywords(settings.get("entry_keywords")),
    }
    runtime = raw.get("runtime") if isinstance(raw.get("runtime"), dict) else {}
    norm_runtime = {
        "status": str(runtime.get("status") or "idle"),
        "message": str(runtime.get("message") or ""),
        "updated_at": str(runtime.get("updated_at") or ""),
    }
    events_raw = raw.get("events") if isinstance(raw.get("events"), dict) else {}
    norm_events: dict[str, dict[str, Any]] = {}
    for act_id, ev in events_raw.items():
        if not isinstance(act_id, str) or not act_id or not isinstance(ev, dict):
            continue
        cleared = [
            str(s).strip()
            for s in (ev.get("cleared_stages") or [])
            if isinstance(s, str) and str(s).strip()
        ]
        seen_c: set[str] = set()
        dedup_cleared = [s for s in cleared if not (s in seen_c or seen_c.add(s))]
        failures_raw = ev.get("stage_failures") if isinstance(ev.get("stage_failures"), dict) else {}
        failures = {
            str(k): max(0, int(v))
            for k, v in failures_raw.items()
            if isinstance(k, str) and isinstance(v, int) and v > 0
        }
        fdays_raw = ev.get("stage_failed_days") if isinstance(ev.get("stage_failed_days"), dict) else {}
        fdays: dict[str, list[str]] = {}
        for k, v in fdays_raw.items():
            if isinstance(k, str) and isinstance(v, list):
                days = sorted({str(d).strip() for d in v if isinstance(d, str) and len(str(d).strip()) == 10})
                if days:
                    fdays[k] = days[-14:]
        freasons_raw = ev.get("stage_fail_reasons") if isinstance(ev.get("stage_fail_reasons"), dict) else {}
        freasons = {
            str(k): str(v)[:120]
            for k, v in freasons_raw.items()
            if isinstance(k, str) and isinstance(v, str) and str(v).strip()
        }
        mnotified_raw = ev.get("manual_clear_notified") if isinstance(ev.get("manual_clear_notified"), list) else []
        mnotified: list[str] = []
        for mn in mnotified_raw:
            mns = str(mn or "").strip()
            if mns and mns not in mnotified:
                mnotified.append(mns)
        runs_raw = ev.get("processed_runs") if isinstance(ev.get("processed_runs"), list) else []
        runs = [str(r) for r in runs_raw if isinstance(r, str) and r][-MAX_PROCESSED_RUNS:]
        fcids_raw = ev.get("failed_copilot_ids") if isinstance(ev.get("failed_copilot_ids"), list) else []
        fcids: list[str] = []
        for fc in fcids_raw:
            fcs = str(fc or "").strip()
            if fcs and fcs not in fcids:
                fcids.append(fcs)
        fcids = fcids[-64:]
        spent = ev.get("spent_sanity", 0)
        if type(spent) is not int or spent < 0:
            spent = 0
        norm_events[act_id] = {
            "activity_id": act_id,
            "name": str(ev.get("name") or ""),
            "prefix": str(ev.get("prefix") or ""),
            "start": str(ev.get("start") or ""),
            "end": str(ev.get("end") or ""),
            "spent_sanity": spent,
            "cleared_stages": dedup_cleared,
            "stage_failures": failures,
            "stage_failed_days": fdays,
            "stage_fail_reasons": freasons,
            "manual_clear_notified": mnotified,
            "failed_copilot_ids": fcids,
            "rerun_needs_clear": bool(ev.get("rerun_needs_clear", False)),
            "selected_set_id": str(ev.get("selected_set_id") or ""),
            "selected_set_title": str(ev.get("selected_set_title") or ""),
            "processed_runs": runs,
            "shop_notified": bool(ev.get("shop_notified", False)),
            "updated_at": str(ev.get("updated_at") or ""),
        }
    rev = raw.get("revision", 0)
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": rev if type(rev) is int and rev >= 0 else 0,
        "settings": norm_settings,
        "runtime": norm_runtime,
        "events": norm_events,
    }


def save_state(config_dir: str | Path, state: Mapping[str, Any]) -> None:
    _atomic_write_json(Path(config_dir) / "activity-agent.json", state)


def set_runtime_status(config_dir: str | Path, status: str, message: str) -> None:
    try:
        with _agent_lock(config_dir):
            state = load_state(config_dir)
            state["runtime"] = {
                "status": str(status or "idle"),
                "message": str(message or "")[:240],
                "updated_at": _iso_cn(),
            }
            save_state(config_dir, state)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Dual-Source Active Event Discovery
# ---------------------------------------------------------------------------


def _is_t3_material(item_id: str, item_map: Mapping[str, Any]) -> bool:
    if not item_id or item_id in ("4001", "3003", "4006", "32001", "furni"):
        return False
    if item_id.startswith("200"):
        return False
    meta = item_map.get(item_id)
    if isinstance(meta, Mapping):
        rarity = meta.get("rarity")
        item_type = str(meta.get("item_type") or meta.get("classify_type") or "")
        if item_type == "MATERIAL" and rarity == 2:
            return True
        if rarity in (0, 1, 3, 4, 5):
            return False
    return bool(_T3_ITEM_ID_RE.fullmatch(item_id))


def _default_combat_ap_cost(code: str) -> int:
    if _TR_STAGE_RE.match(code):
        return 0
    m = _MAIN_STAGE_RE.match(code)
    if not m:
        return 21
    num = int(m.group(2))
    if num <= 2:
        return 9
    if num <= 5:
        return 12
    return 21


def _stage_sort_key(code: str) -> tuple[int, int, str]:
    m_tr = _TR_STAGE_RE.match(code)
    if m_tr:
        num = int(m_tr.group(2))
        # TR-1 unlocks before stage 1; mid-chapter TR-2+ unlocks after stage 4 (before stage 5).
        if num <= 1:
            return (0, 0, code)
        return (min(8, num * 2), 2, code)
    m_main = _MAIN_STAGE_RE.match(code)
    if m_main:
        return (int(m_main.group(2)), 1, code)
    return (999, 3, code)


def _extract_official_open_sidestories(
    activity_data: Mapping[str, Any] | None,
    item_map: Mapping[str, Any],
    now_cn: datetime,
    *,
    stage_ap_by_code: Mapping[str, int] | None = None,
    client_type: str = "Official",
) -> list[dict[str, Any]]:
    if not isinstance(activity_data, Mapping):
        return []
    region = (
        client_type
        if client_type in activity_data and isinstance(activity_data.get(client_type), Mapping)
        else "Official"
    )
    official = activity_data.get(region) or {}
    side_story = official.get("sideStoryStage") or official.get("SideStoryStage") or {}
    if not isinstance(side_story, Mapping):
        return []
    ap_lookup = stage_ap_by_code or {}
    found: list[dict[str, Any]] = []
    for key, info in side_story.items():
        if not isinstance(info, Mapping):
            continue
        win = info.get("Activity") or info.get("activity") or {}
        start_raw = win.get("UtcStartTime") or win.get("utcStartTime")
        end_raw = win.get("UtcExpireTime") or win.get("utcExpireTime")
        if not start_raw or not end_raw:
            continue
        try:
            offset = int(win.get("TimeZone", win.get("timeZone", 8)))
        except (TypeError, ValueError):
            offset = 8
        tz = timezone(timedelta(hours=max(-12, min(14, offset))))
        try:
            start_dt = datetime.fromisoformat(str(start_raw).replace("/", "-").replace(" ", "T"))
            end_dt = datetime.fromisoformat(str(end_raw).replace("/", "-").replace(" ", "T"))
            start_cn = (start_dt.replace(tzinfo=tz) if start_dt.tzinfo is None else start_dt).astimezone(CN_TZ)
            end_cn = (end_dt.replace(tzinfo=tz) if end_dt.tzinfo is None else end_dt).astimezone(CN_TZ)
        except ValueError:
            continue
        if not (start_cn <= now_cn < end_cn):
            continue
        act_name = str(win.get("StageName") or win.get("Name") or win.get("Tip") or key or "").strip()
        farm_stages: list[dict[str, Any]] = []
        prefixes: list[str] = []
        for st in info.get("Stages") or info.get("stages") or []:
            if not isinstance(st, Mapping):
                continue
            code = str(st.get("Value") or st.get("value") or "").strip()
            if not code or "-" not in code:
                continue
            pfx = code.split("-", 1)[0]
            if pfx and pfx not in prefixes:
                prefixes.append(pfx)
            drop = str(st.get("Drop") or st.get("drop") or "").strip()
            item_id = ""
            item_name = ""
            if drop:
                if drop in item_map and isinstance(item_map[drop], Mapping):
                    item_id = drop
                    item_name = str(item_map[drop].get("name") or drop)
                else:
                    matches = [
                        str(ik)
                        for ik, iv in item_map.items()
                        if isinstance(iv, Mapping) and str(iv.get("name") or "") == drop
                    ]
                    if len(matches) == 1:
                        item_id = matches[0]
                        item_name = str(item_map[item_id].get("name") or item_id)
            if item_id:
                real_ap = int(ap_lookup.get(code, 0) or 0)
                farm_stages.append({
                    "stage": code,
                    "stage_id": "",
                    "ap_cost": real_ap if real_ap > 0 else 21,
                    "item_id": item_id,
                    "item_name": item_name,
                })
        prefix = prefixes[0] if prefixes else ""
        found.append({
            "key": str(key),
            "name": act_name,
            "prefix": prefix,
            "start": start_cn,
            "end": end_cn,
            "farm_stages": farm_stages,
        })
    found.sort(key=lambda item: item["end"])
    return found


def _load_resource_stage_groups(
    resource_dir: Path,
    item_map: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, int]]:
    """Index activities/<act_id> from overview.json + stages.json without cross-event collisions."""
    overview_data = _read_optional_json(resource_dir / "Arknights-Tile-Pos" / "overview.json")
    stages_list = _read_optional_json(resource_dir / "stages.json")
    stages_by_code: dict[str, dict[str, Any]] = {}
    stages_by_id: dict[str, dict[str, Any]] = {}
    stage_ap_by_code: dict[str, int] = {}
    if isinstance(stages_list, list):
        for entry in stages_list:
            if not isinstance(entry, Mapping):
                continue
            sid = str(entry.get("stageId") or "").strip()
            code = str(entry.get("code") or "").strip()
            if sid:
                stages_by_id[sid] = dict(entry)
            if code:
                if not sid.endswith("_perm") or code not in stages_by_code:
                    stages_by_code[code] = dict(entry)
                ap = entry.get("apCost")
                if type(ap) is int and ap > 0 and (not sid.endswith("_perm") or code not in stage_ap_by_code):
                    stage_ap_by_code[code] = ap

    groups: dict[str, dict[str, Any]] = {}
    prefix_to_act: dict[str, str] = {}
    if not isinstance(overview_data, Mapping):
        return groups, prefix_to_act, stage_ap_by_code

    for item in overview_data.values():
        if not isinstance(item, Mapping):
            continue
        level_id = str(item.get("levelId") or "")
        code = str(item.get("code") or "").strip()
        stage_id = str(item.get("stageId") or "").strip()
        if not level_id.startswith("activities/") or not code or "-" not in code:
            continue
        parts = level_id.split("/")
        if len(parts) < 2:
            continue
        act_id = parts[1]
        prefix = code.split("-", 1)[0]
        grp = groups.setdefault(act_id, {
            "activity_id": act_id,
            "prefix": prefix,
            "has_live_stages": False,
            "stages": {},
        })
        # Match strictly by stage_id when present so permanent/older events sharing a 2-letter
        # prefix (e.g. SS, CW, NL, DS) never pollute another event's apCost or dropInfos!
        if stage_id:
            st_meta = (
                stages_by_id.get(stage_id)
                or stages_by_id.get(f"{stage_id}_rep")
                or stages_by_id.get(f"{stage_id}_perm")
                or {}
            )
            if (stage_id in stages_by_id and not stage_id.endswith("_perm")) or (
                f"{stage_id}_rep" in stages_by_id
            ):
                grp["has_live_stages"] = True
        else:
            cand_meta = stages_by_code.get(code) or {}
            cand_sid = str(cand_meta.get("stageId") or "")
            st_meta = cand_meta if (not cand_sid or cand_sid.startswith(act_id)) else {}
            if st_meta and not cand_sid.endswith("_perm"):
                grp["has_live_stages"] = True
        ap_cost = st_meta.get("apCost")
        if type(ap_cost) is not int or ap_cost < 0:
            ap_cost = _default_combat_ap_cost(code)
        grp["stages"][code] = {
            "code": code,
            "stage_id": stage_id,
            "name": str(item.get("name") or ""),
            "ap_cost": ap_cost,
            "drop_infos": st_meta.get("dropInfos") if isinstance(st_meta.get("dropInfos"), list) else [],
        }

    # Prefer a currently-live group first, then highest act<N>side when two act_ids share a prefix.
    def act_rank(aid: str) -> tuple[int, int, str]:
        live_flag = 1 if groups[aid].get("has_live_stages") else 0
        m = _ACT_NUM_RE.match(aid)
        return (live_flag, int(m.group(1)) if m else -1, aid)

    for act_id in sorted(groups, key=act_rank):
        pfx = groups[act_id]["prefix"]
        if pfx:
            prefix_to_act[pfx] = act_id

    for grp in groups.values():
        raw_clear: list[dict[str, Any]] = []
        farm_stages: list[dict[str, Any]] = []
        for code, sdata in sorted(grp["stages"].items(), key=lambda kv: _stage_sort_key(kv[0])):
            if _TR_STAGE_RE.match(code):
                raw_clear.append({
                    "code": code,
                    "stage_id": sdata["stage_id"],
                    "ap_cost": 0,
                    "kind": "tutorial",
                })
            elif _MAIN_STAGE_RE.match(code):
                raw_clear.append({
                    "code": code,
                    "stage_id": sdata["stage_id"],
                    "ap_cost": sdata["ap_cost"],
                    "kind": "combat",
                })
                if sdata["ap_cost"] >= 15:
                    t3_drops: list[str] = []
                    for d in sdata["drop_infos"]:
                        if not isinstance(d, Mapping):
                            continue
                        dtype = d.get("dropType")
                        iid = str(d.get("itemId") or "").strip()
                        if dtype in ("NORMAL_DROP", 2) and _is_t3_material(iid, item_map):
                            if iid not in t3_drops:
                                t3_drops.append(iid)
                    if len(t3_drops) == 1:
                        iid = t3_drops[0]
                        imeta = item_map.get(iid) if isinstance(item_map.get(iid), Mapping) else {}
                        farm_stages.append({
                            "stage": code,
                            "stage_id": sdata["stage_id"],
                            "ap_cost": sdata["ap_cost"],
                            "item_id": iid,
                            "item_name": str((imeta or {}).get("name") or iid),
                        })
        # Include all ordinary-chapter stages (TR + 1..8/9/10; EX/S/MO are excluded by regex)
        # so the player collects all first-clear Originium Prime & event milestone rewards.
        # Any tough late boss stage (e.g. TL-10) that fails auto-clear for 2 consecutive days
        # automatically stops retrying, notifies the user on Telegram, and never blocks farming.
        clear_stages = raw_clear
        grp["all_stage_count"] = len(raw_clear)
        grp["clear_stages"] = clear_stages
        grp["farm_stages"] = farm_stages

    return groups, prefix_to_act, stage_ap_by_code


def _extract_official_nav_bundle(
    resource_dir: Path,
    prefix: str,
    extra_tasks: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract official terminal-open & lobby-chapter tasks from Stages/<prefix>.json or tasks.json."""
    merged: dict[str, Any] = {}
    if isinstance(extra_tasks, Mapping):
        for k, v in extra_tasks.items():
            if isinstance(k, str) and isinstance(v, Mapping) and (
                k.startswith(f"{prefix}-")
                or k.startswith(f"{prefix}Chapter")
                or k.startswith(f"{prefix}To")
                or k.startswith(f"EnterChapter{prefix}")
            ):
                merged[k] = dict(v)
    stage_file = resource_dir / "tasks" / "Stages" / f"{prefix}.json"
    file_data = _read_optional_json(stage_file)
    has_file = stage_file.is_file() and isinstance(file_data, Mapping)
    if has_file:
        for k, v in file_data.items():
            if isinstance(k, str) and isinstance(v, Mapping):
                merged[k] = dict(v)

    chapter_tasks: list[tuple[str, dict[str, Any]]] = []
    for k, v in merged.items():
        if (
            k.startswith(f"{prefix}ChapterTo")
            or k.startswith(f"{prefix}To{prefix}-Chapter")
            or re.match(rf"^{re.escape(prefix)}-Chapter\d*$", k)
            or k.startswith(f"EnterChapter{prefix}")
        ):
            chapter_tasks.append((k, dict(v)))

    open_tasks: dict[str, dict[str, Any]] = {}
    for cand in (f"{prefix}-OpenOpt", f"{prefix}-OpenOcr", f"{prefix}-Open"):
        if isinstance(merged.get(cand), Mapping):
            open_tasks[cand] = dict(merged[cand])

    entry_texts: list[str] = []
    for _ck, cv in chapter_tasks:
        for t in (cv.get("text") or []) if isinstance(cv.get("text"), list) else []:
            ts = str(t).strip()
            if len(ts) >= 2 and ts not in entry_texts:
                entry_texts.append(ts)

    has_stage_rules = any(
        _MAIN_STAGE_RE.match(k) is not None for k in merged.keys()
    )
    return {
        "has_official_nav": bool(has_file or has_stage_rules or chapter_tasks or open_tasks),
        "has_stage_rules": has_stage_rules or has_file,
        "chapter_tasks": chapter_tasks,
        "open_tasks": open_tasks,
        "official_entry_texts": entry_texts,
    }


def _match_prefix_from_stage_tasks(resource_dir: Path, activity_name: str) -> tuple[str, list[str]]:
    clean_name = activity_name.replace("·复刻", "").replace("复刻", "").strip()
    stage_dir = resource_dir / "tasks" / "Stages"
    if not clean_name or not stage_dir.is_dir():
        return "", []
    for path in sorted(stage_dir.glob("*.json")):
        if path.stem in ("base", "Supplies"):
            continue
        data = _read_optional_json(path)
        if not isinstance(data, Mapping):
            continue
        prefix = path.stem
        for key in (f"{prefix}-OpenOcr", f"{prefix}-Open"):
            node = data.get(key)
            texts = (node.get("text") if isinstance(node, Mapping) else None) or []
            if any(
                isinstance(t, str)
                and ((len(t) >= 2 and (t in clean_name or clean_name in t)) or (len(t) == 1 and t == clean_name))
                for t in texts
            ):
                bundle = _extract_official_nav_bundle(resource_dir, prefix)
                return prefix, bundle["official_entry_texts"]
    return "", []


def _effective_event_target_sanity(settings: Mapping[str, Any], is_rerun: bool) -> int:
    base = int(settings.get("target_sanity", DEFAULT_TARGET_SANITY) or DEFAULT_TARGET_SANITY)
    if is_rerun:
        rerun_cap = int(settings.get("rerun_target_sanity", DEFAULT_RERUN_TARGET_SANITY) or DEFAULT_RERUN_TARGET_SANITY)
        return min(base, rerun_cap)
    return base


def discover_active_event(
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    catalog: Mapping[str, Any] | None = None,
    extra_tasks: Mapping[str, Any] | None = None,
    now: datetime | str | None = None,
) -> dict[str, Any] | None:
    now_cn = _now_cn(now)
    res_dir = Path(resource_dir)
    cfg_dir = Path(config_dir)

    item_map: dict[str, Any] = dict((catalog or {}).get("items") or {})
    ext_items = _read_optional_json(res_dir / "item_index.json")
    if isinstance(ext_items, Mapping):
        for k, v in ext_items.items():
            if k not in item_map and isinstance(v, Mapping):
                item_map[str(k)] = v

    activity_data = _read_optional_json(activity_file)
    if not isinstance(activity_data, Mapping) and Path(activity_file) == DEFAULT_ACTIVITY_FILE:
        try:
            from maa_activity_cache import get_activity

            try:
                activity_data = get_activity(activity_file, config_dir=cfg_dir)[0]
            except TypeError:
                activity_data = get_activity(activity_file)[0]
        except Exception:
            activity_data = None

    state = load_state(cfg_dir)
    settings = state["settings"]
    entry_keywords = settings["entry_keywords"]
    client_type = _resolve_client_type(cfg_dir)
    groups, prefix_to_act, stage_ap_by_code = _load_resource_stage_groups(res_dir, item_map)
    official_open = _extract_official_open_sidestories(
        activity_data,
        item_map,
        now_cn,
        stage_ap_by_code=stage_ap_by_code,
        client_type=client_type,
    )

    version_data = _read_optional_json(res_dir / "version.json") or {}
    ver_act = version_data.get("activity") if isinstance(version_data, Mapping) else {}
    ver_name = str((ver_act or {}).get("name") or "").strip() if isinstance(ver_act, Mapping) else ""
    ver_ts = (ver_act or {}).get("time") if isinstance(ver_act, Mapping) else None

    def _resolve_act_id_for_official(cand: Mapping[str, Any]) -> str:
        pfx = str(cand.get("prefix") or "")
        if pfx in prefix_to_act:
            return prefix_to_act[pfx]
        # Collab prefix mismatch fallback (e.g. AveMujica-6/7/8 vs overview.json SS-6/7/8):
        # match by exact T3 drop item_id set against live resource groups!
        off_items = {str(f.get("item_id") or "") for f in (cand.get("farm_stages") or []) if f.get("item_id")}
        if off_items:
            best_aid = ""
            best_overlap = 0
            for aid, g in groups.items():
                g_items = {str(f.get("item_id") or "") for f in (g.get("farm_stages") or []) if f.get("item_id")}
                overlap = len(off_items & g_items)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_aid = aid
            if best_aid and best_overlap >= min(2, len(off_items)):
                return best_aid
        return pfx.lower() or str(cand.get("key") or "")

    chosen_act_id = ""
    chosen_prefix = ""
    chosen_name = ""
    start_cn: datetime | None = None
    end_cn: datetime | None = None
    source = ""
    official_farms: list[dict[str, Any]] = []

    if official_open:
        # When two SideStories overlap (e.g. Rerun + New SideStory), automatically advance
        # to the next open SideStory once the earlier-expiring one meets its shop sanity budget!
        picked = official_open[0]
        for cand in official_open:
            cand_aid = _resolve_act_id_for_official(cand)
            cand_is_rerun = "复刻" in str(cand.get("name") or "") or "reopen" in str(cand.get("key") or "").lower()
            cand_target = _effective_event_target_sanity(settings, cand_is_rerun)
            cand_spent = int((state["events"].get(cand_aid) or {}).get("spent_sanity", 0) or 0)
            if cand_spent < cand_target:
                picked = cand
                break
        chosen_prefix = picked["prefix"]
        chosen_act_id = _resolve_act_id_for_official(picked)
        chosen_name = picked["name"]
        start_cn = picked["start"]
        end_cn = picked["end"]
        official_farms = picked["farm_stages"]
        source = "official"
        if ver_name and chosen_prefix:
            clean_ver = ver_name.strip()
            if (
                clean_ver
                and not any(bad in clean_ver for bad in NON_SIDESTORY_TITLE_KEYWORDS)
                and (not chosen_name or chosen_name == chosen_prefix or chosen_name in clean_ver)
            ):
                chosen_name = clean_ver

    if (
        not chosen_prefix
        and ver_name
        and not any(bad in ver_name for bad in NON_SIDESTORY_TITLE_KEYWORDS)
        and isinstance(ver_ts, (int, float))
        and ver_ts > 0
    ):
        v_start = datetime.fromtimestamp(int(ver_ts), CN_TZ)
        is_rerun = "复刻" in ver_name
        matched_pfx, _ = _match_prefix_from_stage_tasks(res_dir, ver_name)
        cand_aid = ""
        cand_pfx = ""
        if matched_pfx and matched_pfx in prefix_to_act:
            cand_aid = prefix_to_act[matched_pfx]
            cand_pfx = matched_pfx
        elif not is_rerun and groups:
            # Brand-new Day-1 SideStory before tasks/Stages/<prefix>.json exists:
            # MUST have live non-_perm stages & T3 farm stages in stages.json, MUST NOT belong
            # to a prefix whose Stages/<prefix>.json already exists for another event, and MUST NOT
            # already be recorded as expired in state["events"] — preventing Vignettes (`mini`),
            # Contingency Contracts, or closed historical `act<N>side` events from false-triggering.
            side_candidates: list[tuple[int, str]] = []
            for aid, g in groups.items():
                m = _ACT_NUM_RE.match(aid)
                if m is None or not g.get("has_live_stages") or not g.get("farm_stages"):
                    continue
                gpfx = str(g.get("prefix") or "")
                if gpfx and (res_dir / "tasks" / "Stages" / f"{gpfx}.json").is_file():
                    continue
                prev_end = _parse_iso(str((state["events"].get(aid) or {}).get("end") or ""))
                if prev_end is not None and prev_end <= now_cn:
                    continue
                side_candidates.append((int(m.group(1)), aid))
            if side_candidates:
                side_candidates.sort(reverse=True)
                cand_aid = side_candidates[0][1]
                cand_pfx = groups[cand_aid]["prefix"]
        if cand_pfx:
            cand_grp = groups.get(cand_aid) or {}
            # 10+ main/TR stage Carnival SideStories (Anniversary / CNY / Summer) run 21 days.
            duration_days = 10 if is_rerun else (21 if int(cand_grp.get("all_stage_count", 0) or 0) >= 10 else 14)
            v_end = (v_start + timedelta(days=duration_days)).replace(hour=3, minute=59, second=59, microsecond=0)
            if v_start <= now_cn < v_end:
                chosen_act_id = cand_aid
                chosen_prefix = cand_pfx
                chosen_name = ver_name
                start_cn = v_start
                end_cn = v_end
                source = "resource"

    if not chosen_prefix or start_cn is None or end_cn is None:
        return None

    grp = groups.get(chosen_act_id) or {}
    map_prefix = str(grp.get("prefix") or chosen_prefix)
    clear_stages = list(grp.get("clear_stages") or [])
    res_farms = list(grp.get("farm_stages") or [])

    if res_farms and official_farms:
        source = "merged"
        res_by_stage = {f["stage"]: f for f in res_farms}
        res_by_item = {f["item_id"]: f for f in res_farms if f.get("item_id")}
        merged_farms: list[dict[str, Any]] = []
        seen_items: set[str] = set()
        for of in official_farms:
            rf = res_by_stage.get(of["stage"]) or res_by_item.get(of["item_id"])
            merged_farms.append({
                "stage": of["stage"],
                "map_stage": rf["stage"] if rf else of["stage"],
                "stage_id": rf["stage_id"] if rf else of.get("stage_id", ""),
                "ap_cost": rf["ap_cost"] if rf else of.get("ap_cost", 21),
                "item_id": of["item_id"],
                "item_name": of["item_name"],
            })
            if of.get("item_id"):
                seen_items.add(of["item_id"])
        for rf in res_farms:
            if rf["item_id"] not in seen_items and all(m["stage"] != rf["stage"] for m in merged_farms):
                merged_farms.append({**rf, "map_stage": rf["stage"]})
        farm_stages = merged_farms
    elif res_farms:
        farm_stages = [{**rf, "map_stage": rf["stage"]} for rf in res_farms]
    else:
        farm_stages = [{**of, "map_stage": of["stage"]} for of in official_farms]

    farm_stages.sort(key=lambda item: _stage_sort_key(item["stage"]))
    nav_bundle = _extract_official_nav_bundle(res_dir, chosen_prefix, extra_tasks=extra_tasks)
    has_official_nav = bool(nav_bundle["has_official_nav"])
    clean_title = chosen_name.replace("·复刻", "").strip()

    user_entry_texts: list[str] = []
    for candidate_key in (chosen_name, clean_title, chosen_prefix):
        if candidate_key and candidate_key in entry_keywords:
            for w in entry_keywords[candidate_key]:
                if w and w not in user_entry_texts:
                    user_entry_texts.append(w)

    entry_texts: list[str] = list(user_entry_texts)
    for w in nav_bundle["official_entry_texts"]:
        if w not in entry_texts:
            entry_texts.append(w)

    is_rerun_ev = "复刻" in (chosen_name or "") or chosen_act_id.endswith("sre")
    return {
        "activity_id": chosen_act_id or chosen_prefix.lower(),
        "name": chosen_name or chosen_prefix,
        "prefix": chosen_prefix,
        "map_prefix": map_prefix,
        "is_rerun": is_rerun_ev,
        "start": start_cn.isoformat(),
        "end": end_cn.isoformat(),
        "remaining_seconds": max(0, int((end_cn - now_cn).total_seconds())),
        "source": source,
        "has_official_stage_nav": has_official_nav,
        "has_official_stage_rules": bool(nav_bundle["has_stage_rules"]),
        "official_chapter_tasks": nav_bundle["chapter_tasks"],
        "official_open_tasks": nav_bundle["open_tasks"],
        "user_entry_keyword": " / ".join(user_entry_texts),
        "entry_texts": entry_texts,
        "clear_stages": clear_stages,
        "farm_stages": farm_stages,
    }


# ---------------------------------------------------------------------------
# Net-Inventory Demand & Stage Selection
# ---------------------------------------------------------------------------


def _expand_mastery_item_demand(
    target_item_id: str,
    direct_reqs: Mapping[str, int],
    pool: dict[str, int],
    recipes: Mapping[str, Any],
) -> int:
    missing_target = 0

    def consume_or_craft(item_id: str, count: int, depth: int) -> None:
        nonlocal missing_target
        if count <= 0 or depth > 10:
            return
        if item_id == target_item_id:
            missing_target += count
            return
        have = max(0, int(pool.get(item_id, 0) or 0))
        used = min(have, count)
        if used > 0:
            pool[item_id] = have - used
        rem = count - used
        if rem <= 0:
            return
        recipe = recipes.get(item_id)
        if not isinstance(recipe, Mapping):
            return
        station = recipe.get("station") if isinstance(recipe.get("station"), Mapping) else {}
        if station.get("kind") and station.get("kind") != "workshop":
            return
        inputs = recipe.get("inputs")
        if not isinstance(inputs, Mapping) or not inputs:
            return
        out_cnt = max(1, int(recipe.get("output_count") or recipe.get("count") or 1))
        batches = math.ceil(rem / out_cnt)
        produced = batches * out_cnt
        if produced > rem:
            pool[item_id] = pool.get(item_id, 0) + (produced - rem)
        for sub_id, sub_qty in inputs.items():
            if isinstance(sub_qty, (int, float)) and int(sub_qty) > 0:
                consume_or_craft(str(sub_id), batches * int(sub_qty), depth + 1)

    for req_id, req_cnt in direct_reqs.items():
        if int(req_cnt or 0) > 0:
            consume_or_craft(str(req_id), int(req_cnt), 0)
    return missing_target


def _collect_mastery_direct_reqs(
    catalog: Mapping[str, Any],
    mastery_plans: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    operators = catalog.get("operators") if isinstance(catalog.get("operators"), Mapping) else {}
    reqs: dict[str, int] = {}
    for plan in mastery_plans:
        if not isinstance(plan, Mapping):
            continue
        if not plan.get("enabled", True) or plan.get("completed", False):
            continue
        op_id = str(plan.get("operator_id") or "")
        op_meta = operators.get(op_id) if isinstance(operators, Mapping) else None
        skills = ((op_meta or {}).get("mastery") or {}).get("skills") if isinstance(op_meta, Mapping) else None
        if not isinstance(skills, list):
            continue
        targets = plan.get("skill_mastery") if isinstance(plan.get("skill_mastery"), list) else [0, 0, 0]
        currents = plan.get("current_mastery") if isinstance(plan.get("current_mastery"), list) else [0, 0, 0]
        for idx in range(min(3, len(skills), len(targets))):
            tgt = int(targets[idx] or 0)
            cur = int(currents[idx] or 0) if idx < len(currents) else 0
            if tgt <= cur:
                continue
            sk_entry = skills[idx] if isinstance(skills[idx], Mapping) else {}
            costs_map = sk_entry.get("costs") if isinstance(sk_entry.get("costs"), Mapping) else {}
            for step in range(max(0, cur) + 1, min(3, tgt) + 1):
                step_costs = costs_map.get(str(step))
                if not isinstance(step_costs, Mapping):
                    continue
                for iid, qty in step_costs.items():
                    if isinstance(qty, int) and qty > 0:
                        reqs[str(iid)] = reqs.get(str(iid), 0) + qty
    return reqs


def compute_item_active_demand(
    item_id: str,
    catalog: Mapping[str, Any],
    cult_state: Mapping[str, Any],
    inventory_items: Mapping[str, int],
) -> dict[str, int]:
    pool = {
        str(k): max(0, int(v))
        for k, v in (inventory_items or {}).items()
        if not isinstance(v, bool) and isinstance(v, (int, float))
    }
    pool[item_id] = 0
    goals = [
        g for g in (cult_state.get("goals") or [])
        if isinstance(g, Mapping) and g.get("enabled", True) and not g.get("completed", False)
    ]
    cult_need = 0
    if goals and isinstance(catalog, Mapping) and catalog.get("operators"):
        try:
            from maa_cultivation import calculate_plan

            plan = calculate_plan(catalog, goals, pool)
            cult_need += int((plan.get("missing") or {}).get(item_id, 0) or 0)
            for blk in plan.get("blocked") or []:
                if isinstance(blk, Mapping) and str(blk.get("item_id") or "") == item_id:
                    cult_need += max(0, int(blk.get("count") or 0))
            rem_inv = ((plan.get("inventory") or {}).get("remaining")) if isinstance(plan.get("inventory"), Mapping) else None
            if isinstance(rem_inv, Mapping):
                pool = {
                    str(k): max(0, int(v))
                    for k, v in rem_inv.items()
                    if str(k) != item_id and not isinstance(v, bool) and isinstance(v, (int, float))
                }
                pool[item_id] = 0
            else:
                for req_id, req_cnt in (plan.get("requirements") or {}).items():
                    if req_id != item_id and isinstance(req_cnt, int) and req_cnt > 0:
                        pool[str(req_id)] = max(0, pool.get(str(req_id), 0) - req_cnt)
        except Exception:
            cult_need = 0

    mastery = cult_state.get("mastery") if isinstance(cult_state.get("mastery"), Mapping) else {}
    mastery_plans = mastery.get("plans") if isinstance(mastery.get("plans"), list) else []
    mastery_direct = _collect_mastery_direct_reqs(catalog or {}, mastery_plans)
    recipes = (catalog or {}).get("recipes") if isinstance((catalog or {}).get("recipes"), Mapping) else {}
    mastery_need = _expand_mastery_item_demand(item_id, mastery_direct, pool, recipes or {})

    depot_stock = max(0, int((inventory_items or {}).get(item_id, 0) or 0))
    total_demand = cult_need + mastery_need
    return {
        "depot_stock": depot_stock,
        "cultivation_demand": cult_need,
        "mastery_demand": mastery_need,
        "active_demand": total_demand,
        "net_stock": depot_stock - total_demand,
    }


def evaluate_event_plan(
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    catalog_path: str | Path | None = None,
    catalog: Mapping[str, Any] | None = None,
    inventory_items: Mapping[str, int] | None = None,
    inventory_verified: bool | None = None,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    extra_tasks: Mapping[str, Any] | None = None,
    now: datetime | str | None = None,
    blocked_stages: Sequence[str] = (),
) -> dict[str, Any]:
    cfg_dir = Path(config_dir)
    cat_data = dict(catalog) if isinstance(catalog, Mapping) and catalog else None
    if cat_data is None:
        cpath = Path(catalog_path) if catalog_path else (SCRIPT_DIR / CATALOG_FILENAME)
        if cpath.is_file():
            try:
                from maa_cultivation import load_catalog

                cat_data = load_catalog(cpath)
            except Exception:
                cat_data = {}
        else:
            cat_data = {}

    cult_raw = _read_optional_json(cfg_dir / "cultivation" / "state.json") or {}
    if inventory_items is None:
        inv_obj = cult_raw.get("inventory") if isinstance(cult_raw.get("inventory"), Mapping) else {}
        inventory_items = inv_obj.get("items") if isinstance(inv_obj.get("items"), Mapping) else {}
        if inventory_verified is None:
            inventory_verified = bool(inv_obj.get("available") and not inv_obj.get("last_error"))
    elif inventory_verified is None:
        inventory_verified = True

    agent_state = load_state(cfg_dir)
    settings = agent_state["settings"]
    event = discover_active_event(
        config_dir=cfg_dir,
        resource_dir=resource_dir,
        activity_file=activity_file,
        catalog=cat_data,
        extra_tasks=extra_tasks,
        now=now,
    )
    if event is None:
        return {
            "settings": settings,
            "runtime": agent_state["runtime"],
            "revision": agent_state["revision"],
            "active_event": None,
            "decision": {
                "action": "no_active_event",
                "reason": "当前没有开放中的 SideStory 活动",
                "selected_stage": "",
            },
        }

    act_id = event["activity_id"]
    ev_ledger = agent_state["events"].get(act_id) or {
        "activity_id": act_id,
        "name": event["name"],
        "prefix": event["prefix"],
        "start": event["start"],
        "end": event["end"],
        "spent_sanity": 0,
        "cleared_stages": [],
        "stage_failures": {},
        "stage_failed_days": {},
        "stage_fail_reasons": {},
        "manual_clear_notified": [],
        "failed_copilot_ids": [],
        "rerun_needs_clear": False,
        "selected_set_id": "",
        "selected_set_title": "",
        "processed_runs": [],
        "shop_notified": False,
        "updated_at": "",
    }
    cleared_set = set(ev_ledger.get("cleared_stages") or [])
    failures_map = dict(ev_ledger.get("stage_failures") or {})
    failed_days_map = dict(ev_ledger.get("stage_failed_days") or {})
    fail_reasons_map = dict(ev_ledger.get("stage_fail_reasons") or {})
    manual_notified_set = set(ev_ledger.get("manual_clear_notified") or [])
    runtime_blocked = {str(s) for s in blocked_stages if s}
    rerun_assumed_clear = bool(event.get("is_rerun")) and not bool(ev_ledger.get("rerun_needs_clear", False))
    today_gday = _game_day_cn(now)

    clear_rows: list[dict[str, Any]] = []
    uncleared_stages: list[dict[str, Any]] = []
    chain_halted_by_manual = ""
    chain_halted_today_by = ""
    for cst in event["clear_stages"]:
        code = str(cst["code"])
        is_done = code in cleared_set
        eff_done = is_done or rerun_assumed_clear
        fcnt = int(failures_map.get(code, 0) or 0)
        f_days = [] if eff_done else list(failed_days_map.get(code) or [])
        f_day_cnt = len(f_days)
        f_reason = "" if eff_done else str(fail_reasons_map.get(code) or "")
        own_manual_req = (not eff_done) and f_day_cnt >= MAX_CLEAR_FAILED_DAYS
        own_deferred_today = (not eff_done) and (not own_manual_req) and (today_gday in f_days)
        own_rt_blk = (not eff_done) and (code in runtime_blocked)

        manual_req = False
        deferred_today = False
        blk = False
        blocked_by = ""
        if not eff_done:
            if own_manual_req:
                manual_req = True
                blk = True
                if not chain_halted_by_manual:
                    chain_halted_by_manual = code
            elif own_rt_blk:
                blk = True
                if not chain_halted_by_manual:
                    chain_halted_by_manual = code
            elif chain_halted_by_manual:
                blk = True
                blocked_by = chain_halted_by_manual
            elif own_deferred_today:
                deferred_today = True
                if not chain_halted_today_by:
                    chain_halted_today_by = code
            elif chain_halted_today_by:
                deferred_today = True
                blocked_by = chain_halted_today_by

        row = {
            **cst,
            "cleared": is_done,
            "assumed_unlocked": eff_done,
            "failures": fcnt,
            "failed_days": f_days,
            "failed_day_count": f_day_cnt,
            "fail_reason": f_reason,
            "deferred_today": deferred_today,
            "manual_clear_required": manual_req,
            "manual_notified": code in manual_notified_set,
            "blocked": blk,
            "blocked_by": blocked_by,
        }
        clear_rows.append(row)
        if not eff_done and not blk and not deferred_today:
            uncleared_stages.append(row)

    clear_row_by_code = {str(r["code"]): r for r in clear_rows}
    manual_clear_stages = [str(r["code"]) for r in clear_rows if r["manual_clear_required"]]
    deferred_today_stages = [
        str(r["code"])
        for r in clear_rows
        if r["deferred_today"] and not r["blocked_by"]
    ]

    candidates: list[dict[str, Any]] = []
    for idx, fst in enumerate(event["farm_stages"]):
        st_code = str(fst["stage"])
        map_stage = str(fst.get("map_stage") or st_code)
        metrics = compute_item_active_demand(
            fst["item_id"],
            cat_data or {},
            cult_raw,
            inventory_items or {},
        )
        fail_cnt = max(int(failures_map.get(st_code, 0) or 0), int(failures_map.get(map_stage, 0) or 0))
        actually_cleared = st_code in cleared_set or map_stage in cleared_set
        effective_cleared = actually_cleared or rerun_assumed_clear
        crow = clear_row_by_code.get(map_stage) or clear_row_by_code.get(st_code) or {}
        if effective_cleared:
            is_blocked = st_code in runtime_blocked or map_stage in runtime_blocked or fail_cnt >= MAX_STAGE_FAILURES
        else:
            is_blocked = st_code in runtime_blocked or map_stage in runtime_blocked or bool(crow.get("blocked"))
        candidates.append({
            **fst,
            "map_stage": map_stage,
            **metrics,
            "order_index": idx,
            "cleared": actually_cleared,
            "assumed_unlocked": effective_cleared,
            "failures": fail_cnt,
            "deferred_today": bool(crow.get("deferred_today")) if not effective_cleared else False,
            "manual_clear_required": bool(crow.get("manual_clear_required")) if not effective_cleared else False,
            "blocked": is_blocked,
        })

    ranked = sorted(
        candidates,
        key=lambda row: (
            1 if row["blocked"] else 0,
            int(row["net_stock"]),
            int(row["depot_stock"]),
            -int(row["order_index"]),
        ),
    )

    spent_sanity = int(ev_ledger.get("spent_sanity", 0) or 0)
    target_sanity = _effective_event_target_sanity(settings, bool(event.get("is_rerun")))
    remaining_sanity = max(0, target_sanity - spent_sanity)
    budget_met = spent_sanity >= target_sanity

    usable_ranked = [r for r in ranked if not r["blocked"]]
    best_overall = usable_ranked[0] if usable_ranked else None
    cleared_ranked = [r for r in usable_ranked if r["assumed_unlocked"] or not settings["auto_clear"]]
    best_ready = cleared_ranked[0] if cleared_ranked else None

    # Clear all eligible ordinary-chapter stages (TR + 1..8/9/10) so all first-clear Originium Prime
    # and event mission rewards are collected, even if best_overall (e.g. DS-6) is already unlocked.
    needed_clear_stages = list(uncleared_stages)

    if not settings["enabled"]:
        decision = {
            "action": "disabled",
            "reason": "活动自动代理未启用",
            "selected_stage": best_overall["stage"] if best_overall else "",
            "selected_item_id": best_overall["item_id"] if best_overall else "",
            "selected_item_name": best_overall["item_name"] if best_overall else "",
            "needed_clear_stages": [],
        }
    elif budget_met:
        decision = {
            "action": "budget_met",
            "reason": f"本期活动已累计刷取 {spent_sanity}/{target_sanity} 理智（够搬空商店），已自动切回培养/常驻",
            "selected_stage": "",
            "selected_item_id": "",
            "selected_item_name": "",
            "needed_clear_stages": [],
        }
    elif not event["has_official_stage_nav"] and not event["entry_texts"]:
        decision = {
            "action": "entry_keyword_missing",
            "reason": f"新活动〈{event['name']}〉尚未同步官方导航且未配置大厅关卡入口词，暂回退常驻关卡",
            "selected_stage": "",
            "selected_item_id": "",
            "selected_item_name": "",
            "needed_clear_stages": [],
        }
    elif settings["auto_clear"] and needed_clear_stages:
        next_codes = [u["code"] for u in needed_clear_stages]
        span_text = " → ".join(next_codes[:4]) + ("…" if len(next_codes) > 4 else "")
        if best_overall and best_overall.get("assumed_unlocked"):
            clear_reason = (
                f"待自动补全活动普通关首通（剩余 {len(next_codes)} 关：{span_text}），"
                f"随后继续刷取最低净库存关卡 {best_overall['stage']}（{best_overall['item_name']} 净库存 {best_overall['net_stock']}）"
            )
        else:
            clear_reason = (
                f"待自动抄作业首通解锁（需通 {len(next_codes)} 关：{span_text}"
                + (
                    f"），解锁后锁定最低净库存关卡 {best_overall['stage']}（{best_overall['item_name']} 净库存 {best_overall['net_stock']}）"
                    if best_overall
                    else "）"
                )
            )
        decision = {
            "action": "clear_then_farm",
            "reason": clear_reason,
            "selected_stage": best_overall["stage"] if best_overall else "",
            "selected_map_stage": best_overall["map_stage"] if best_overall else "",
            "selected_item_id": best_overall["item_id"] if best_overall else "",
            "selected_item_name": best_overall["item_name"] if best_overall else "",
            "selected_ap_cost": best_overall["ap_cost"] if best_overall else 21,
            "remaining_sanity_budget": remaining_sanity,
            "needed_clear_stages": needed_clear_stages,
        }
    elif best_ready is not None:
        if best_overall is not None and best_overall["stage"] != best_ready["stage"]:
            farm_reason = (
                f"最高优 {best_overall['stage']} 暂未解锁（今日已暂缓至次日重试），当前先刷已解锁低库存关 "
                f"{best_ready['stage']}（{best_ready['item_name']} 净库存 {best_ready['net_stock']}；"
                f"搬店进度 {spent_sanity}/{target_sanity} 理智）"
            )
        else:
            farm_reason = (
                f"锁定净库存最少关卡 {best_ready['stage']}（{best_ready['item_name']}："
                f"仓库 {best_ready['depot_stock']} - 需求 {best_ready['active_demand']} = 净库存 {best_ready['net_stock']}；"
                f"搬店进度 {spent_sanity}/{target_sanity} 理智）"
            )
        if manual_clear_stages:
            farm_reason += f"（{', '.join(manual_clear_stages)} 连续 {MAX_CLEAR_FAILED_DAYS} 天自动未通，待人工通关）"
        decision = {
            "action": "farm",
            "reason": farm_reason,
            "selected_stage": best_ready["stage"],
            "selected_map_stage": best_ready["map_stage"],
            "selected_item_id": best_ready["item_id"],
            "selected_item_name": best_ready["item_name"],
            "selected_ap_cost": best_ready["ap_cost"],
            "remaining_sanity_budget": remaining_sanity,
            "needed_clear_stages": [],
        }
    else:
        if manual_clear_stages:
            blk_reason = f"前置关卡 {', '.join(manual_clear_stages)} 连续 {MAX_CLEAR_FAILED_DAYS} 天自动首通失败，已停止自动尝试并回退培养/常驻（请人工通关）"
        elif deferred_today_stages:
            blk_reason = f"前置关卡 {', '.join(deferred_today_stages)} 今日自动首通失败，暂回退培养/常驻并于次日重试"
        else:
            blk_reason = "当期可刷活动材料关均未解锁或已熔断，自动回退培养/常驻关卡"
        decision = {
            "action": "all_blocked",
            "reason": blk_reason,
            "selected_stage": "",
            "selected_item_id": "",
            "selected_item_name": "",
            "needed_clear_stages": [],
        }

    return {
        "settings": settings,
        "runtime": agent_state["runtime"],
        "revision": agent_state["revision"],
        "inventory_verified": bool(inventory_verified),
        "active_event": {
            **event,
            "spent_sanity": spent_sanity,
            "target_sanity": target_sanity,
            "remaining_sanity": remaining_sanity,
            "shop_budget_met": budget_met,
            "shop_notified": bool(ev_ledger.get("shop_notified", False)),
            "rerun_needs_clear": bool(ev_ledger.get("rerun_needs_clear", False)),
            "selected_set_id": ev_ledger.get("selected_set_id", ""),
            "selected_set_title": ev_ledger.get("selected_set_title", ""),
            "failed_copilot_ids": list(ev_ledger.get("failed_copilot_ids") or []),
            "cleared_stages": list(ev_ledger.get("cleared_stages") or []),
            "clear_progress": {
                "cleared_count": sum(1 for r in clear_rows if r["cleared"]),
                "total_count": len(clear_rows),
                "manual_clear_stages": manual_clear_stages,
                "deferred_today_stages": deferred_today_stages,
                "stages": clear_rows,
            },
            "candidates": ranked,
        },
        "decision": decision,
    }


def get_payload(
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    catalog_path: str | Path | None = None,
    *,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    return evaluate_event_plan(
        config_dir=config_dir,
        catalog_path=catalog_path,
        resource_dir=resource_dir,
        activity_file=activity_file,
        now=now,
    )


def update_settings(
    config_dir: str | Path,
    body: Any,
    *,
    catalog_path: str | Path | None = None,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
) -> dict[str, Any]:
    if not isinstance(body, Mapping):
        raise ActivityAgentError("请求体必须是 JSON 对象")
    allowed = {
        "enabled",
        "auto_clear",
        "target_sanity",
        "rerun_target_sanity",
        "allow_clear_medicine",
        "entry_keyword",
        "entry_activity_name",
        "mark_all_cleared",
        "reset_failures",
        "spent_sanity",
        "revision",
    }
    extra = set(body.keys()) - allowed
    if extra:
        raise ActivityAgentError(f"不支持的设置字段: {', '.join(sorted(extra))}")
    for bkey in ("enabled", "auto_clear", "allow_clear_medicine", "mark_all_cleared", "reset_failures"):
        if bkey in body and type(body[bkey]) is not bool:
            raise ActivityAgentError(f"{bkey} 必须为布尔值")
    for tkey in ("target_sanity", "rerun_target_sanity"):
        if tkey in body:
            ts = body[tkey]
            if type(ts) is not int or not (MIN_TARGET_SANITY <= ts <= MAX_TARGET_SANITY):
                raise ActivityAgentError(f"{tkey} 必须为 {MIN_TARGET_SANITY}~{MAX_TARGET_SANITY} 的整数")
    if "spent_sanity" in body:
        sp = body["spent_sanity"]
        if type(sp) is not int or not (0 <= sp <= MAX_TARGET_SANITY * 2):
            raise ActivityAgentError("已消耗理智必须为非负整数")

    with _agent_lock(config_dir):
        state = load_state(config_dir)
        if "revision" in body and body["revision"] is not None:
            if type(body["revision"]) is not int or body["revision"] != state["revision"]:
                raise ActivityAgentError("活动代理设置已被其他操作修改，请刷新后重试", status=409, code="conflict")
        event = discover_active_event(
            config_dir=config_dir,
            resource_dir=resource_dir,
            activity_file=activity_file,
        )
        cur = state["settings"]
        for key in ("enabled", "auto_clear", "target_sanity", "rerun_target_sanity", "allow_clear_medicine"):
            if key in body:
                cur[key] = body[key]
        if "entry_keyword" in body:
            act_name = str(body.get("entry_activity_name") or (event or {}).get("name") or "").strip()
            raw_kw = str(body.get("entry_keyword") or "").strip()
            if len(raw_kw) > 40:
                raise ActivityAgentError("大厅关卡入口词过长")
            if act_name:
                words = [w.strip() for w in re.split(r"[,，/|]+", raw_kw) if w.strip()]
                if words:
                    cur["entry_keywords"][act_name] = words[:4]
                elif act_name in DEFAULT_ENTRY_KEYWORDS:
                    cur["entry_keywords"][act_name] = []
                else:
                    cur["entry_keywords"].pop(act_name, None)

        if event is not None:
            ev_rec = _ensure_event_record(state, event)
            if body.get("mark_all_cleared") is True:
                for st in event["clear_stages"]:
                    if st["code"] not in ev_rec["cleared_stages"]:
                        ev_rec["cleared_stages"].append(st["code"])
                ev_rec["stage_failures"] = {}
                ev_rec["stage_failed_days"] = {}
                ev_rec["stage_fail_reasons"] = {}
                ev_rec["manual_clear_notified"] = []
                ev_rec["failed_copilot_ids"] = []
                ev_rec["rerun_needs_clear"] = False
                ev_rec["updated_at"] = _iso_cn()
            if body.get("reset_failures") is True:
                ev_rec["stage_failures"] = {}
                ev_rec["stage_failed_days"] = {}
                ev_rec["stage_fail_reasons"] = {}
                ev_rec["manual_clear_notified"] = []
                ev_rec["failed_copilot_ids"] = []
                ev_rec["updated_at"] = _iso_cn()
            if "spent_sanity" in body:
                ev_rec["spent_sanity"] = int(body["spent_sanity"])
                eff_target = _effective_event_target_sanity(cur, bool(event.get("is_rerun")))
                if ev_rec["spent_sanity"] < eff_target:
                    ev_rec["shop_notified"] = False
                ev_rec["updated_at"] = _iso_cn()

        active_aid = str(event["activity_id"]) if event is not None else ""
        prune_copilot_cache(state["events"], active_activity_id=active_aid)
        prune_ended_events(state, active_activity_id=active_aid)
        state["revision"] += 1
        save_state(config_dir, state)

    return get_payload(
        config_dir,
        catalog_path,
        resource_dir=resource_dir,
        activity_file=activity_file,
    )


def _ensure_event_record(state: dict[str, Any], event: Mapping[str, Any]) -> dict[str, Any]:
    act_id = str(event["activity_id"])
    rec = state["events"].get(act_id)
    if not isinstance(rec, dict):
        rec = {
            "activity_id": act_id,
            "name": str(event.get("name") or ""),
            "prefix": str(event.get("prefix") or ""),
            "start": str(event.get("start") or ""),
            "end": str(event.get("end") or ""),
            "spent_sanity": 0,
            "cleared_stages": [],
            "stage_failures": {},
            "stage_failed_days": {},
            "stage_fail_reasons": {},
            "manual_clear_notified": [],
            "failed_copilot_ids": [],
            "rerun_needs_clear": False,
            "selected_set_id": "",
            "selected_set_title": "",
            "processed_runs": [],
            "shop_notified": False,
            "updated_at": _iso_cn(),
        }
        state["events"][act_id] = rec
    else:
        rec["name"] = str(event.get("name") or rec.get("name") or "")
        rec["prefix"] = str(event.get("prefix") or rec.get("prefix") or "")
        rec["start"] = str(event.get("start") or rec.get("start") or "")
        rec["end"] = str(event.get("end") or rec.get("end") or "")
        if not isinstance(rec.get("stage_failed_days"), dict):
            rec["stage_failed_days"] = {}
        if not isinstance(rec.get("stage_fail_reasons"), dict):
            rec["stage_fail_reasons"] = {}
        if not isinstance(rec.get("manual_clear_notified"), list):
            rec["manual_clear_notified"] = []
        if not isinstance(rec.get("failed_copilot_ids"), list):
            rec["failed_copilot_ids"] = []
        if not isinstance(rec.get("rerun_needs_clear"), bool):
            rec["rerun_needs_clear"] = False
    return rec


def flush_pending_notifications(
    config_dir: str | Path,
    event: Mapping[str, Any],
    *,
    sender: Callable[[str], bool] | None = None,
) -> None:
    if not callable(sender):
        return
    act_id = str(event["activity_id"])
    is_rerun_ev = bool(event.get("is_rerun"))
    manual_jobs: list[tuple[str, str]] = []
    shop_notify_text = ""

    with _agent_lock(config_dir):
        state = load_state(config_dir)
        rec = state["events"].get(act_id)
        if not isinstance(rec, dict):
            return
        cleared_set = set(rec.get("cleared_stages") or [])
        notified_set = set(rec.get("manual_clear_notified") or [])
        fdays_map = dict(rec.get("stage_failed_days") or {})
        freasons_map = dict(rec.get("stage_fail_reasons") or {})
        unlocked_farm = [
            str(f.get("stage") or "")
            for f in (event.get("farm_stages") or [])
            if str(f.get("stage") or "") in cleared_set
            or str(f.get("map_stage") or "") in cleared_set
        ]
        farm_note = (
            f"已解锁材料关（{'/'.join(unlocked_farm)}）将继续按最低净库存正常刷取；"
            if unlocked_farm
            else "当前尚无已解锁活动材料关，日常已暂回退培养/常驻；"
        )
        for cst in event.get("clear_stages") or []:
            code = str(cst.get("code") or "").strip()
            if not code or code in cleared_set or code in notified_set:
                continue
            days_list = list(fdays_map.get(code) or [])
            if len(days_list) < MAX_CLEAR_FAILED_DAYS:
                continue
            downstream_codes = [
                str(s.get("code") or "")
                for s in (event.get("clear_stages") or [])
                if str(s.get("code") or "")
                and str(s.get("code") or "") not in cleared_set
                and _stage_sort_key(str(s.get("code") or "")) > _stage_sort_key(code)
            ]
            tail_note = f"（连带后续 {', '.join(downstream_codes)} 暂停自动推进）" if downstream_codes else ""
            reason_note = str(freasons_map.get(code) or "自动抄作业未满三星")
            msg = (
                f"[MAA] 活动关卡需人工通关：〈{rec.get('name') or act_id}〉关卡 {code} 已连续 "
                f"{len(days_list)} 个游戏日（{', '.join(days_list)}）自动首通失败（原因：{reason_note}），"
                f"后续不再自动尝试{tail_note}。\n"
                f"请手动借助战通关拿首通源石；{farm_note}若人工满三星后需纳入刷取或消除提示，可在面板点击「全部标为已首通」。"
            )
            manual_jobs.append((code, msg))

        target = _effective_event_target_sanity(state["settings"], is_rerun_ev)
        if int(rec.get("spent_sanity", 0) or 0) >= target and not rec.get("shop_notified"):
            shop_notify_text = (
                f"[MAA] 活动商店搬空理智目标已达成：〈{rec.get('name') or act_id}〉"
                f"累计消耗 {rec['spent_sanity']}/{target} 理智，预计活动代币已够搬空商店，"
                "请及时前往活动商店兑换奖励！后续理智已自动切回干员培养/常驻周计划。"
            )

    for code, msg in manual_jobs:
        try:
            if sender(msg):
                with _agent_lock(config_dir):
                    st_m = load_state(config_dir)
                    rec_m = st_m["events"].get(act_id)
                    if (
                        isinstance(rec_m, dict)
                        and code not in rec_m["cleared_stages"]
                        and len((rec_m.get("stage_failed_days") or {}).get(code) or []) >= MAX_CLEAR_FAILED_DAYS
                        and code not in rec_m["manual_clear_notified"]
                    ):
                        rec_m["manual_clear_notified"].append(code)
                        save_state(config_dir, st_m)
        except Exception:
            pass

    if shop_notify_text:
        try:
            if sender(shop_notify_text):
                with _agent_lock(config_dir):
                    st2 = load_state(config_dir)
                    if act_id in st2["events"]:
                        eff_target = _effective_event_target_sanity(st2["settings"], is_rerun_ev)
                        if int(st2["events"][act_id].get("spent_sanity", 0) or 0) >= eff_target:
                            st2["events"][act_id]["shop_notified"] = True
                            save_state(config_dir, st2)
        except Exception:
            pass


def prune_ended_events(
    state: dict[str, Any],
    *,
    active_activity_id: str = "",
    now: datetime | str | None = None,
    max_events: int = MAX_RETAINED_EVENTS,
    max_age_days: int = EVENT_PRUNE_AGE_DAYS,
) -> list[str]:
    """Prune ended state['events'] ONLY when len(events) > 12 AND end > 180 days old."""
    events = state.get("events")
    if not isinstance(events, dict) or len(events) <= max_events:
        return []
    now_cn = _now_cn(now)
    cutoff = now_cn - timedelta(days=max_age_days)
    candidates: list[tuple[datetime, str]] = []
    for aid, rec in events.items():
        if aid == active_activity_id or not isinstance(rec, Mapping):
            continue
        end_dt = _parse_iso(str(rec.get("end") or ""))
        if end_dt is not None and end_dt < cutoff:
            candidates.append((end_dt, aid))
    if not candidates:
        return []
    candidates.sort(key=lambda item: (item[0], item[1]))
    excess = len(events) - max_events
    pruned: list[str] = []
    for _end_dt, aid in candidates[:excess]:
        events.pop(aid, None)
        pruned.append(aid)
    return pruned


def prune_copilot_cache(
    events: Mapping[str, Any],
    *,
    active_activity_id: str = "",
    cache_root: str | Path | None = None,
    now: datetime | str | None = None,
    max_age_days: int = COPILOT_CACHE_PRUNE_AGE_DAYS,
    keep_newest: int = COPILOT_CACHE_MIN_KEEP_DIRS,
) -> list[str]:
    """Prune non-active activity-copilot/<act_id>/ dirs whose end > 60 days old (keeping newest 4)."""
    root = _effective_copilot_cache_root(cache_root)
    if not root.is_dir():
        return []
    now_cn = _now_cn(now)
    cutoff = now_cn - timedelta(days=max_age_days)
    try:
        subdirs = [entry for entry in root.iterdir() if entry.is_dir() and not entry.is_symlink()]
    except OSError:
        return []
    if len(subdirs) <= keep_newest:
        return []

    def _dir_sort_key(entry: Path) -> tuple[float, str]:
        rec = events.get(entry.name) if isinstance(events, Mapping) else None
        end_dt = _parse_iso(str(rec.get("end") or "")) if isinstance(rec, Mapping) else None
        if end_dt is not None:
            return (end_dt.timestamp(), entry.name)
        try:
            return (entry.stat().st_mtime, entry.name)
        except OSError:
            return (0.0, entry.name)

    ordered = sorted(subdirs, key=_dir_sort_key, reverse=True)
    protected = {entry.name for entry in ordered[:keep_newest]}
    if active_activity_id:
        protected.add(active_activity_id)

    removed: list[str] = []
    for entry in ordered[keep_newest:]:
        aid = entry.name
        if aid in protected:
            continue
        rec = events.get(aid) if isinstance(events, Mapping) else None
        if not isinstance(rec, Mapping):
            continue
        end_dt = _parse_iso(str(rec.get("end") or ""))
        if end_dt is None or end_dt >= cutoff:
            continue
        try:
            shutil.rmtree(entry)
            removed.append(aid)
        except OSError:
            continue
    return removed


def record_event_progress(
    config_dir: str | Path,
    event: Mapping[str, Any],
    *,
    run_id: str,
    added_sanity: int = 0,
    newly_cleared: Sequence[str] = (),
    failed_stage: str = "",
    failed_copilot_id: str = "",
    record_clear_day_failure: bool = False,
    fail_reason: str = "",
    skip_stage_failure_increment: bool = False,
    rerun_fight_failed: bool = False,
    selected_set_id: str = "",
    selected_set_title: str = "",
    now: datetime | str | None = None,
    sender: Callable[[str], bool] | None = None,
    cache_root: str | Path | None = None,
) -> dict[str, Any]:
    act_id = str(event["activity_id"])
    is_rerun_ev = bool(event.get("is_rerun"))
    with _agent_lock(config_dir):
        state = load_state(config_dir)
        rec = _ensure_event_record(state, event)
        already_counted = bool(run_id and run_id in rec["processed_runs"])
        if run_id and not already_counted:
            rec["processed_runs"].append(run_id)
            if len(rec["processed_runs"]) > MAX_PROCESSED_RUNS:
                rec["processed_runs"] = rec["processed_runs"][-MAX_PROCESSED_RUNS:]
            if added_sanity > 0:
                rec["spent_sanity"] = int(rec.get("spent_sanity", 0) or 0) + int(added_sanity)
        for st in newly_cleared:
            code = str(st or "").strip()
            if code:
                if code not in rec["cleared_stages"]:
                    rec["cleared_stages"].append(code)
                rec["stage_failures"].pop(code, None)
                rec["stage_failed_days"].pop(code, None)
                rec["stage_fail_reasons"].pop(code, None)
                if code in rec["manual_clear_notified"]:
                    rec["manual_clear_notified"].remove(code)
        if rerun_fight_failed and is_rerun_ev and not rec["cleared_stages"]:
            rec["rerun_needs_clear"] = True
        if failed_stage and not already_counted:
            fcode = str(failed_stage).strip()
            if fcode and fcode not in rec["cleared_stages"]:
                if not skip_stage_failure_increment:
                    rec["stage_failures"][fcode] = int(rec["stage_failures"].get(fcode, 0) or 0) + 1
                if record_clear_day_failure:
                    gday = _game_day_cn(now)
                    cur_days = sorted({*(rec["stage_failed_days"].get(fcode) or []), gday})[-14:]
                    rec["stage_failed_days"][fcode] = cur_days
                    if fail_reason.strip():
                        rec["stage_fail_reasons"][fcode] = fail_reason.strip()[:120]
            fcid = str(failed_copilot_id or "").strip()
            if fcid and fcid not in rec["failed_copilot_ids"]:
                rec["failed_copilot_ids"].append(fcid)
                if len(rec["failed_copilot_ids"]) > 64:
                    rec["failed_copilot_ids"] = rec["failed_copilot_ids"][-64:]
        if selected_set_id:
            rec["selected_set_id"] = str(selected_set_id)
        if selected_set_title:
            rec["selected_set_title"] = str(selected_set_title)
        rec["updated_at"] = _iso_cn(_now_cn(now) if now is not None else None)
        prune_copilot_cache(
            state["events"],
            active_activity_id=act_id,
            cache_root=cache_root,
            now=now,
        )
        prune_ended_events(state, active_activity_id=act_id, now=now)
        save_state(config_dir, state)

    flush_pending_notifications(config_dir, event, sender=sender)
    return load_state(config_dir)["events"].get(act_id, {})


# ---------------------------------------------------------------------------
# Per-Run Snapshot Overlay (ST Plot Fix + Day-1 / Official Event Navigation)
# ---------------------------------------------------------------------------


def with_plot_stage_navigation_fix(tasks: Mapping[str, Any]) -> dict[str, Any]:
    """Fix MaaCore v6.23.2 Copilot ST plot-stage click offset & retry_times=0 race.

    MaaCore runs Copilot@ChapterSwipeToTheRightAndPlot with retry_times=0, meaning
    any single frame without a matching task aborts with SubTaskError. Adding
    JustReturn waiters + clicking right onto the ST stage nameplate makes ST-1/2/3
    auto-skip deterministic while keeping EndOfPlot -> ClickStageName continuation.
    Every MatchTemplate override must declare 'template' explicitly so MaaCore
    does not look for '<TaskName>.png'.
    """
    result = copy.deepcopy(dict(tasks))
    # Note: In MaaCore AsstTypes.h, Rect::move(m) returns {x+m.x, y+m.y, m.width, m.height}
    # (width and height are POSITIVE dimensions, NOT deltas!). [35, 10, 70, 24] lands on
    # the ST stage nameplate to the right of the 48x44 film-reel icon across badge widths.
    result["Copilot@ClickPlotStage"] = {
        "baseTask": "ClickPlotStage",
        "template": "Battle/Plot/ClickPlotStage.png",
        "rectMove": [35, 10, 70, 24],
        "postDelay": 2000,
        "maxTimes": 5,
        "next": ["Copilot@BattleStartPlot", "Copilot@PlotWaitStart"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    result["Copilot@BattleStartPlot"] = {
        "baseTask": "BattleStartPlot",
        "template": "Battle/StartButton/BattleStartPlot.png",
        "postDelay": 2500,
        "next": ["Copilot@SkipBattlePlot", "Copilot@PlotWaitSkip"],
    }
    result["Copilot@PlotWaitStart"] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "postDelay": 900,
        "maxTimes": 12,
        "next": ["Copilot@BattleStartPlot", "Copilot@PlotWaitStart"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    result["Copilot@SkipBattlePlot"] = {
        "baseTask": "SkipBattlePlot",
        "template": "Battle/Plot/SkipThePreBattlePlot.png",
        "postDelay": 1200,
        "next": ["Copilot@SkipBattlePlotConfirm", "Copilot@PlotWaitConfirm"],
    }
    result["Copilot@PlotWaitSkip"] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "postDelay": 1000,
        "maxTimes": 20,
        "next": ["Copilot@SkipBattlePlot", "Copilot@PlotWaitSkip"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    result["Copilot@SkipBattlePlotConfirm"] = {
        "baseTask": "SkipBattlePlotConfirm",
        "template": "Battle/Plot/SkipThePreBattlePlotConfirm.png",
        "postDelay": 2200,
        "next": ["Copilot@EndOfPlot", "Copilot@PlotWaitEnd"],
    }
    result["Copilot@PlotWaitConfirm"] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "postDelay": 900,
        "maxTimes": 12,
        "next": ["Copilot@SkipBattlePlotConfirm", "Copilot@SkipBattlePlot", "Copilot@PlotWaitConfirm"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    result["Copilot@EndOfPlot"] = {
        "baseTask": "EndOfPlot",
        "template": "Battle/Plot/EndOfPlot.png",
        "postDelay": 2500,
        "maxTimes": 3,
        "reduceOtherTimes": (
            ["Copilot@FullStageNavigation"] * 8
            + ["Copilot@StageNavigationSlowlySwipeLeft"] * 12
            + ["Copilot@ChapterSwipeToTheRightAndPlot"] * 8
        ),
        "next": ["Copilot@ClickStageName", "Copilot@FullStageNavigation"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    result["Copilot@PlotWaitEnd"] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "postDelay": 1000,
        "maxTimes": 15,
        "next": ["Copilot@EndOfPlot", "Copilot@PlotWaitEnd"],
        "exceededNext": ["Copilot@PlotStop"],
    }
    # Force RetryFailed/SubTaskError when plot skipping exhausts retries (e.g. clicking an
    # already-cleared ST icon with no EndOfPlot reward popup) instead of spinning forever.
    result["Copilot@PlotStop"] = {
        "algorithm": "OcrDetect",
        "action": "DoNothing",
        "text": ["__MAA_PLOT_STAGE_ABORT__"],
        "roi": [0, 0, 16, 16],
    }
    result["ActivityAgent@DismissModal"] = {
        "algorithm": "OcrDetect",
        "action": "ClickRect",
        "text": ["使用药剂恢复", "使用至纯源石", "源石不足", "采购中心", "理智合剂", "清空"],
        "roi": [320, 50, 920, 560],
        "specificRect": [120, 340, 120, 120],
        "postDelay": 1200,
        "maxTimes": 3,
        "next": ["Stop"],
    }
    return result


def build_event_navigation_overlay(event: Mapping[str, Any]) -> dict[str, Any]:
    """Generate per-run tasks.json rules for entering the event map & Day-1 Fight stages."""
    prefix = str(event.get("prefix") or "").strip()
    if not prefix:
        return {}
    map_prefix = str(event.get("map_prefix") or prefix).strip()
    entry_texts = [str(t).strip() for t in (event.get("entry_texts") or []) if str(t).strip()]
    user_kw_raw = str(event.get("user_entry_keyword") or "").strip()
    user_words = [w.strip() for w in user_kw_raw.split("/") if w.strip()]
    official_chapter_tasks = list(event.get("official_chapter_tasks") or [])
    official_open_tasks = dict(event.get("official_open_tasks") or {})

    if not entry_texts and not official_chapter_tasks and not event.get("has_official_stage_nav"):
        return {}

    # Terminal bottom-left banner text across Week 1 ("活动已开放") and Week 2 EX ("关卡已开放"/"新区域已开放").
    open_texts: list[str] = ["活动已开放", "关卡已开放", "已开放"]

    stage_codes: list[str] = []
    for s in event.get("clear_stages") or []:
        if isinstance(s, Mapping) and str(s.get("code") or ""):
            c = str(s["code"])
            if c not in stage_codes:
                stage_codes.append(c)
    for fs in event.get("farm_stages") or []:
        if isinstance(fs, Mapping):
            for k in ("map_stage", "stage"):
                c = str(fs.get(k) or "")
                if c and c not in stage_codes:
                    stage_codes.append(c)

    enter_key = f"{prefix}-EnterStageMap"
    already_key = f"{prefix}-AlreadyInStageMap"
    home_term_key = f"{prefix}-HomeTerminalOcr"
    sub_menu_open = f"{prefix}-OpenQuickMenu"
    sub_menu_term = f"{prefix}-ClickQuickTerminal"
    term_open_key = f"{prefix}-TerminalOpenEvent"
    term_tab_key = f"{prefix}-TerminalOpenTab"
    lobby_enter_key = f"{prefix}-LobbyEnterStages"
    wait_key = f"{prefix}-NavWait"

    overlay: dict[str, Any] = {}
    lobby_keys: list[str] = []

    if user_words:
        user_lobby_key = f"{prefix}-UserLobbyEnter"
        overlay[user_lobby_key] = {
            "algorithm": "OcrDetect",
            "action": "ClickSelf",
            "text": user_words,
            "roi": [40, 120, 1220, 580],
            "postDelay": 3500,
            "maxTimes": 3,
            "next": ["Stop"],
        }
        lobby_keys.append(user_lobby_key)

    for idx, ch_pair in enumerate(official_chapter_tasks):
        if not isinstance(ch_pair, (list, tuple)) or len(ch_pair) != 2:
            continue
        orig_cname, orig_cdict = str(ch_pair[0]), ch_pair[1]
        if not isinstance(orig_cdict, Mapping):
            continue
        ckey = f"{prefix}-OfficialLobbyEnter{idx}"
        cnode = copy.deepcopy(dict(orig_cdict))
        cnode.pop("sub", None)
        cnode.pop("exceededNext", None)
        if cnode.get("algorithm", "MatchTemplate") == "MatchTemplate" and "template" not in cnode:
            cnode["template"] = f"{orig_cname}.png"
        cnode["action"] = cnode.get("action") or "ClickSelf"
        cnode["postDelay"] = max(int(cnode.get("postDelay", 0) or 0), 3000)
        cnode["maxTimes"] = 3
        cnode["next"] = ["Stop"]
        overlay[ckey] = cnode
        lobby_keys.append(ckey)

    if entry_texts:
        overlay[lobby_enter_key] = {
            "algorithm": "OcrDetect",
            "action": "ClickSelf",
            "text": entry_texts,
            "roi": [40, 120, 1220, 580],
            "postDelay": 3500,
            "maxTimes": 3,
            "next": ["Stop"],
        }
        lobby_keys.append(lobby_enter_key)

    term_keys: list[str] = []
    off_ocr_src = official_open_tasks.get(f"{prefix}-OpenOcr")
    if isinstance(off_ocr_src, Mapping) and off_ocr_src.get("text"):
        off_ocr_key = f"{prefix}-OfficialOpenOcr"
        onode = copy.deepcopy(dict(off_ocr_src))
        onode.pop("sub", None)
        onode["postDelay"] = max(int(onode.get("postDelay", 0) or 0), 4000)
        onode["maxTimes"] = 4
        onode["next"] = [already_key, *lobby_keys, wait_key]
        overlay[off_ocr_key] = onode
        term_keys.append(off_ocr_key)

    overlay[term_open_key] = {
        "algorithm": "OcrDetect",
        "action": "ClickSelf",
        "text": open_texts,
        "roi": [0, 480, 500, 170],
        "postDelay": 4500,
        "maxTimes": 4,
        "next": [already_key, *lobby_keys, wait_key],
    }
    term_keys.append(term_open_key)

    off_tab_src = official_open_tasks.get(f"{prefix}-Open")
    if isinstance(off_tab_src, Mapping) and off_tab_src.get("algorithm", "MatchTemplate") == "MatchTemplate":
        tnode = copy.deepcopy(dict(off_tab_src))
        tnode.pop("sub", None)
        if "template" not in tnode:
            tnode["template"] = (
                ["StageSideStory.png", "StageActivity.png"]
                if tnode.get("baseTask") == "SS-Open"
                else f"{prefix}-Open.png"
            )
        tnode["postDelay"] = max(int(tnode.get("postDelay", 0) or 0), 4000)
        tnode["maxTimes"] = 3
        tnode["next"] = [already_key, *lobby_keys, wait_key]
        overlay[term_tab_key] = tnode
    else:
        overlay[term_tab_key] = {
            "baseTask": "SS-Open",
            "template": ["StageSideStory.png", "StageActivity.png"],
            "roi": [505, 57, 462, 628],
            "postDelay": 4000,
            "maxTimes": 3,
            "next": [already_key, *lobby_keys, wait_key],
        }
    term_keys.append(term_tab_key)

    base_already = stage_codes[:14] if stage_codes else [f"{map_prefix}-{i}" for i in range(1, 9)]
    already_texts = list(base_already)
    for extra_prefix in (f"{map_prefix}-ST-", f"{map_prefix}-TR-"):
        if extra_prefix not in already_texts:
            already_texts.append(extra_prefix)
    abort_key = f"{prefix}-NavAbort"
    nav_chain = [
        already_key,
        *lobby_keys,
        *term_keys,
        home_term_key,
        sub_menu_term,
        sub_menu_open,
        wait_key,
    ]
    overlay[enter_key] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "next": list(nav_chain),
    }
    overlay[already_key] = {
        "algorithm": "OcrDetect",
        "action": "Stop",
        "isAscii": True,
        "text": already_texts,
        "roi": [0, 80, 1280, 520],
    }
    overlay[home_term_key] = {
        "algorithm": "OcrDetect",
        "action": "ClickSelf",
        "text": ["终端"],
        "roi": [780, 70, 360, 190],
        "postDelay": 3200,
        "maxTimes": 4,
        "next": [*term_keys, wait_key],
    }
    overlay[sub_menu_open] = {
        "baseTask": "QuickSwitch@Base",
        "template": "QuickSwitch/Menu.png",
        "roi": [197, 0, 144, 134],
        "postDelay": 1000,
        "maxTimes": 4,
        "next": [sub_menu_term, wait_key],
    }
    overlay[sub_menu_term] = {
        "baseTask": "QuickSwitch@Base",
        "template": "QuickSwitch/Terminal.png",
        "roi": [450, 0, 159, 148],
        "postDelay": 3000,
        "maxTimes": 4,
        "next": [*term_keys, wait_key],
    }
    overlay[wait_key] = {
        "algorithm": "JustReturn",
        "action": "DoNothing",
        "postDelay": 1200,
        "maxTimes": 10,
        "next": list(nav_chain),
        "exceededNext": [abort_key],
    }
    overlay[abort_key] = {
        "algorithm": "OcrDetect",
        "action": "DoNothing",
        "text": ["__MAA_NAV_ABORT__"],
        "roi": [0, 0, 16, 16],
    }

    # If official stage navigation rules do NOT exist yet (Day-1),
    # inject direct FightTask stage navigation rules so Fight(stage="DS-6") works!
    if not event.get("has_official_stage_rules") and entry_texts:
        open_opt = f"{prefix}-OpenOpt"
        open_ocr = f"{prefix}-OpenOcr"
        open_tab = f"{prefix}-Open"
        chap_to = f"{prefix}ChapterTo{prefix}"
        overlay[open_opt] = {
            "algorithm": "JustReturn",
            "next": [open_ocr, open_tab],
        }
        overlay[open_ocr] = {
            "baseTask": "SS-OpenOcr",
            "text": open_texts,
            "roi": [0, 480, 500, 170],
            "postDelay": 4000,
            "next": [chap_to],
        }
        overlay[open_tab] = {
            "baseTask": "SS-Open",
            "template": ["StageSideStory.png", "StageActivity.png"],
            "postDelay": 4000,
            "next": [chap_to],
        }
        # Note: Do NOT put "#self" first in chap_to.next because 2026 SideStories keep
        # the stage-tab label (e.g. "美梦时间") visible on the stage map bottom-right.
        overlay[chap_to] = {
            "algorithm": "OcrDetect",
            "action": "ClickSelf",
            "text": entry_texts,
            "preDelay": 1500,
            "postDelay": 3500,
            "maxTimes": 2,
            "roi": [40, 120, 1220, 580],
            "next": ["SideStoryStage", "ChapterSwipeToTheRight"],
        }
        stage_ocr_map: dict[str, str] = {}
        for code in stage_codes:
            if _MAIN_STAGE_RE.match(code):
                stage_ocr_map[code] = code
        for fs in event.get("farm_stages") or []:
            if isinstance(fs, Mapping) and fs.get("stage"):
                stage_ocr_map[str(fs["stage"])] = str(fs.get("map_stage") or fs["stage"])
        for task_code, ocr_code in stage_ocr_map.items():
            overlay[task_code] = {
                "algorithm": "JustReturn",
                "sub": [f"{task_code}@{open_opt}"],
                "next": [f"{task_code}@SideStoryStage", f"{task_code}@SwipeToStage"],
            }
            overlay[f"{task_code}@SideStoryStage"] = {
                "text": [ocr_code],
            }
    return overlay


def apply_session_overlays(
    tasks: Mapping[str, Any],
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    patched = with_plot_stage_navigation_fix(tasks)
    try:
        event = discover_active_event(
            config_dir=config_dir,
            resource_dir=resource_dir,
            activity_file=activity_file,
            extra_tasks=tasks,
            now=now,
        )
        if event is not None:
            overlay = build_event_navigation_overlay(event)
            for key, val in overlay.items():
                if key not in patched:
                    patched[key] = val
    except Exception:
        pass
    return patched


# ---------------------------------------------------------------------------
# PRTS Copilot Matcher & Validator
# ---------------------------------------------------------------------------


def load_owned_operators(config_dir: str | Path) -> dict[str, dict[str, int]]:
    snap = _read_optional_json(Path(config_dir) / "operator-box.json")
    if not isinstance(snap, Mapping):
        return {}
    own_list = snap.get("own_opers")
    if not isinstance(own_list, list) and isinstance(snap.get("details"), Mapping):
        own_list = snap["details"].get("own_opers")
    if not isinstance(own_list, list):
        return {}
    owned: dict[str, dict[str, int]] = {}
    for op in own_list:
        if not isinstance(op, Mapping) or op.get("own") is False:
            continue
        name = str(op.get("name") or "").strip()
        if not name:
            continue
        owned[name] = {
            "elite": int(op.get("elite", 0) or 0),
            "level": int(op.get("level", 1) or 1),
            "rarity": int(op.get("rarity", 1) or 1),
        }
    return owned


_AMIYA_CLASS_VARIANT_RE = re.compile(r"^阿米娅[（(](?:近卫|医疗)[)）]$")


def _normalize_oper_name_and_min_elite(raw_name: str) -> tuple[str, int]:
    clean = raw_name.strip()
    if _AMIYA_CLASS_VARIANT_RE.match(clean):
        return "阿米娅", 2
    return clean, 0


def _oper_satisfied_detail(
    req: Mapping[str, Any],
    owned: Mapping[str, Mapping[str, int]],
) -> tuple[bool, str, float]:
    raw_name = str(req.get("name") or "").strip()
    base_name, variant_min_elite = _normalize_oper_name_and_min_elite(raw_name)
    if not base_name or base_name not in owned:
        return False, base_name, 0.0
    have = owned[base_name]
    nested = req.get("requirements") if isinstance(req.get("requirements"), Mapping) else {}
    explicit_elite = max(int(req.get("elite", 0) or 0), int(nested.get("elite", 0) or 0))
    req_level = max(int(req.get("level", 1) or 1), int(nested.get("level", 1) or 1))
    skill = int(req.get("skill", 1) or 1)
    module = max(int(req.get("module", 0) or 0), int(nested.get("module", 0) or 0))

    rarity = int(have.get("rarity", 1) or 1)
    min_skill_elite = 0
    if skill >= 3:
        if rarity < 6 and base_name != "阿米娅":
            return False, base_name, 0.0
        min_skill_elite = 2
    elif skill == 2 and rarity >= 4:
        min_skill_elite = 1

    min_mod_elite = 2 if module > 0 else 0
    min_elite = max(explicit_elite, variant_min_elite, min_skill_elite, min_mod_elite)
    if int(have.get("elite", 0) or 0) < min_elite:
        return False, base_name, 0.0
    if int(have.get("elite", 0) or 0) == explicit_elite and int(have.get("level", 1) or 1) < req_level:
        return False, base_name, 0.0

    penalty = -600.0 if module > 0 else 0.0
    return True, base_name, penalty


def _oper_satisfied(req: Mapping[str, Any], owned: Mapping[str, Mapping[str, int]]) -> bool:
    ok, _base, _pen = _oper_satisfied_detail(req, owned)
    return ok


def validate_copilot_content(
    content: Mapping[str, Any],
    owned: Mapping[str, Mapping[str, int]],
    *,
    expected_stage_codes: set[str] | None = None,
    is_tutorial: bool = False,
) -> tuple[bool, str, float]:
    """Validate a PRTS copilot JSON against owned operators (0 support units).

    Returns (ok, reason, quality_bonus).
    """
    if not isinstance(content, Mapping):
        return False, "not_mapping", 0.0
    raw_stage = str(content.get("stage_name") or "").strip()
    if not raw_stage:
        return False, "missing_stage_name", 0.0
    if raw_stage.endswith("_f#") or "_f#" in raw_stage or "#f#" in raw_stage:
        return False, "raid_only", 0.0
    if int(content.get("difficulty", 0) or 0) == 2:
        return False, "raid_difficulty", 0.0
    if expected_stage_codes and raw_stage not in expected_stage_codes:
        return False, "stage_mismatch", 0.0

    opers = content.get("opers") if isinstance(content.get("opers"), list) else []
    groups = content.get("groups") if isinstance(content.get("groups"), list) else []
    actions = content.get("actions") if isinstance(content.get("actions"), list) else []
    if not actions:
        return False, "empty_actions", 0.0

    oper_penalty = 0.0
    if not is_tutorial:
        if not opers and not groups:
            return False, "empty_squad", 0.0
        used_names: set[str] = set()
        for op in opers:
            if not isinstance(op, Mapping):
                return False, "missing_oper:?", 0.0
            ok, base_name, pen = _oper_satisfied_detail(op, owned)
            if not ok:
                return False, f"missing_oper:{op.get('name', '?')}", 0.0
            if base_name in used_names:
                return False, f"duplicate_oper:{base_name}", 0.0
            used_names.add(base_name)
            oper_penalty += pen

        group_candidates: list[tuple[str, list[tuple[str, float]]]] = []
        for grp in groups:
            if not isinstance(grp, Mapping):
                return False, "invalid_group", 0.0
            gname = str(grp.get("name") or "?")
            g_opers = grp.get("opers") if isinstance(grp.get("opers"), list) else []
            valid_members: list[tuple[str, float]] = []
            seen_g: set[str] = set()
            for go in g_opers:
                if not isinstance(go, Mapping):
                    continue
                ok, base_name, pen = _oper_satisfied_detail(go, owned)
                if ok and base_name not in used_names and base_name not in seen_g:
                    seen_g.add(base_name)
                    valid_members.append((base_name, pen))
            if not valid_members:
                return False, f"missing_group:{gname}", 0.0
            group_candidates.append((gname, valid_members))

        if group_candidates:
            best_group_pen: float | None = None

            def assign_group(g_idx: int, chosen: set[str], acc_pen: float) -> bool:
                nonlocal best_group_pen
                if g_idx >= len(group_candidates):
                    if best_group_pen is None or acc_pen > best_group_pen:
                        best_group_pen = acc_pen
                    return True
                _gname, members = group_candidates[g_idx]
                found_any = False
                for m_name, m_pen in members:
                    if m_name in chosen:
                        continue
                    chosen.add(m_name)
                    if assign_group(g_idx + 1, chosen, acc_pen + m_pen):
                        found_any = True
                        if m_pen == 0.0:
                            chosen.remove(m_name)
                            return True
                    chosen.remove(m_name)
                return found_any

            if not assign_group(0, set(used_names), 0.0) or best_group_pen is None:
                return False, "group_oper_collision", 0.0
            oper_penalty += best_group_pen

    doc = content.get("doc") if isinstance(content.get("doc"), Mapping) else {}
    title = str(doc.get("title") or "")
    details = str(doc.get("details") or "")
    text_blob = f"{title}\n{details}"
    if "必须借" in text_blob or "必借" in text_blob:
        return False, "requires_support_text", 0.0

    bonus = oper_penalty
    if "一摆到底" in text_blob:
        bonus += 5000.0
    if "摆完挂机" in text_blob:
        bonus += 3500.0
    if "挂机" in text_blob:
        bonus += 1000.0
    if "单核" in text_blob or "双核" in text_blob or "低配" in text_blob:
        bonus += 800.0
    if any(bad in text_blob for bad in ("极限", "卡帧", "高难", "凹")):
        bonus -= 3000.0
    squad_size = len(opers) + len(groups)
    bonus -= squad_size * 25.0
    return True, "ok", bonus


def _default_http_json(
    url: str,
    payload: Mapping[str, Any] | None = None,
    *,
    proxy_url: str = "",
) -> dict[str, Any]:
    body_text = json.dumps(payload, ensure_ascii=False) if payload is not None else None
    if proxy_url and proxy_url.lower().startswith(("socks5://", "socks5h://")):
        for val in (url, proxy_url):
            if any(ch in val for ch in ("\r", "\n", "\x00")):
                raise ValueError("URL 或代理地址包含非法控制字符")
        esc_url = url.replace("\\", "\\\\").replace('"', '\\"')
        esc_proxy = proxy_url.replace("\\", "\\\\").replace('"', '\\"')
        cfg_lines = [
            f'url = "{esc_url}"',
            f'proxy = "{esc_proxy}"',
            'user-agent = "MAA-ActivityAgent/1.0"',
            "silent",
            "show-error",
            "location",
            "fail",
            "connect-timeout = 8",
            "max-time = 15",
        ]
        if body_text is not None:
            if any(ch in body_text for ch in ("\r", "\n", "\x00")):
                raise ValueError("请求体包含非法控制字符")
            esc_body = body_text.replace("\\", "\\\\").replace('"', '\\"')
            cfg_lines.append('header = "Content-Type: application/json"')
            cfg_lines.append(f'data = "{esc_body}"')
        res = subprocess.run(
            ["curl", "--config", "-"],
            input=("\n".join(cfg_lines) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=20,
            check=False,
        )
        if res.returncode != 0:
            raise OSError(f"PRTS proxy fetch failed (rc={res.returncode})")
        parsed = json.loads(res.stdout[: 8 * 1024 * 1024].decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}

    body = body_text.encode("utf-8") if body_text is not None else None
    headers = {"User-Agent": "MAA-ActivityAgent/1.0"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    if proxy_url:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
        with opener.open(req, timeout=12) as resp:
            data = resp.read(8 * 1024 * 1024)
    else:
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = resp.read(8 * 1024 * 1024)
    parsed = json.loads(data.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _resolve_copilot_stage_code(
    raw_stage_name: str,
    clear_stages: Sequence[Mapping[str, Any]],
) -> str:
    by_code = {str(s["code"]).upper(): str(s["code"]) for s in clear_stages}
    by_id = {str(s["stage_id"]).lower(): str(s["code"]) for s in clear_stages if s.get("stage_id")}
    clean = raw_stage_name.strip()
    if clean.upper() in by_code:
        return by_code[clean.upper()]
    if clean.lower() in by_id:
        return by_id[clean.lower()]
    return ""


def match_event_copilots(
    event: Mapping[str, Any],
    owned: Mapping[str, Mapping[str, int]],
    *,
    needed_stages: Sequence[Mapping[str, Any]],
    cache_root: str | Path | None = None,
    exclude_copilot_ids: set[str] | None = None,
    http_json: Callable[[str, Mapping[str, Any] | None], dict[str, Any]] = _default_http_json,
    config_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Match 100%-owned PRTS Copilot guides for needed stages, caching files locally."""
    act_id = str(event["activity_id"])
    act_name = str(event.get("name") or "").replace("·复刻", "").strip()
    cache_root_path = _effective_copilot_cache_root(cache_root)
    cache_dir = cache_root_path / act_id
    cache_dir.mkdir(parents=True, exist_ok=True)
    legacy_cache_dir = (
        LEGACY_COPILOT_CACHE_DIR / act_id
        if cache_root is None
        and LEGACY_COPILOT_CACHE_DIR != cache_root_path
        else None
    )
    excluded = exclude_copilot_ids or set()
    effective_http_json = http_json
    if http_json is _default_http_json:
        proxy_url = _configured_proxy_url(config_dir)
        if proxy_url:
            effective_http_json = lambda u, p=None: _default_http_json(u, p, proxy_url=proxy_url)

    all_clear = list(event.get("clear_stages") or [])
    needed_codes = [str(s["code"]) for s in needed_stages]
    valid_codes_all = {
        x
        for s in all_clear
        for x in (str(s["code"]), str(s.get("stage_id") or ""))
        if x
    }

    # stage_code -> list of (score, copilot_id, content_dict, meta_dict)
    pool_by_stage: dict[str, list[tuple[float, str, dict[str, Any], dict[str, Any]]]] = {
        code: [] for code in needed_codes
    }
    seen_ids: set[str] = set()

    def ingest_row(row: Mapping[str, Any], *, set_bonus: float = 0.0, set_meta: Mapping[str, Any] | None = None) -> None:
        cid = str(row.get("id") or "").strip()
        if not cid or cid in excluded or cid in seen_ids:
            return
        raw_content = row.get("content")
        if isinstance(raw_content, str):
            try:
                content = json.loads(raw_content)
            except ValueError:
                return
        elif isinstance(raw_content, Mapping):
            content = dict(raw_content)
        else:
            return
        stage_code = _resolve_copilot_stage_code(str(content.get("stage_name") or ""), all_clear)
        if not stage_code or stage_code not in pool_by_stage:
            return
        is_tr = bool(_TR_STAGE_RE.match(stage_code))
        ok, _reason, q_bonus = validate_copilot_content(
            content,
            owned,
            expected_stage_codes=valid_codes_all,
            is_tutorial=is_tr,
        )
        if not ok:
            return
        seen_ids.add(cid)
        likes = float(row.get("like", 0) or 0)
        dislikes = float(row.get("dislike", 0) or 0)
        hot = float(row.get("hot_score", 0.0) or 0.0)
        score = likes - 3.0 * dislikes + hot * 25.0 + q_bonus + set_bonus
        meta = {
            "copilot_id": cid,
            "stage": stage_code,
            "title": str(((content.get("doc") or {}).get("title")) or stage_code),
            "uploader": str(row.get("uploader") or (set_meta or {}).get("creator") or ""),
            "like": int(likes),
            "set_id": str((set_meta or {}).get("id") or ""),
            "set_name": str((set_meta or {}).get("name") or ""),
        }
        pool_by_stage[stage_code].append((score, cid, content, meta))

    http_calls = 0
    http_errors = 0
    batch_query_failed = False
    stage_query_errors: set[str] = set()

    def _tracked_http_json(url: str, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        nonlocal http_calls, http_errors
        http_calls += 1
        try:
            return effective_http_json(url, payload)
        except Exception:
            http_errors += 1
            raise

    def fetch_copilot_by_id(cid: str) -> dict[str, Any] | None:
        cached_raw = _read_optional_json(cache_dir / f"raw-{cid}.json")
        if isinstance(cached_raw, dict) and cached_raw.get("content"):
            return cached_raw
        if legacy_cache_dir is not None:
            legacy_raw = _read_optional_json(legacy_cache_dir / f"raw-{cid}.json")
            if isinstance(legacy_raw, dict) and legacy_raw.get("content"):
                return legacy_raw
        resp = _tracked_http_json(f"{PRTS_BASE_URL}/copilot/get/{urllib.parse.quote(cid)}", None)
        data = resp.get("data")
        if isinstance(data, dict) and data.get("content"):
            _atomic_write_json(cache_dir / f"raw-{cid}.json", data)
            return data
        return None

    selected_set_id = ""
    selected_set_title = ""

    # 1. Query curated sets by activity Chinese name (prefer "一摆到底" / "摆完挂机").
    if act_name:
        try:
            s_resp = _tracked_http_json(
                f"{PRTS_BASE_URL}/set/query",
                {"page": 1, "limit": 15, "keyword": act_name},
            )
            sets_list = ((s_resp.get("data") or {}).get("data")) or []
            if isinstance(sets_list, list):
                def set_Quick_rank(s_item: Mapping[str, Any]) -> int:
                    sname = str(s_item.get("name") or "") + " " + str(s_item.get("description") or "")
                    pts = 0
                    if "一摆到底" in sname:
                        pts += 30
                    if "摆完挂机" in sname:
                        pts += 20
                    if "全关" in sname or "1-8" in sname or "1~8" in sname or "1-10" in sname or "1~10" in sname:
                        pts += 10
                    return pts

                ranked_sets = sorted(
                    [s for s in sets_list if isinstance(s, Mapping)],
                    key=set_Quick_rank,
                    reverse=True,
                )[:4]
                for s_item in ranked_sets:
                    cids = s_item.get("copilot_ids")
                    if not isinstance(cids, list) or not cids:
                        sid = str(s_item.get("id") or "")
                        if sid:
                            try:
                                g_resp = _tracked_http_json(
                                    f"{PRTS_BASE_URL}/set/get?id={urllib.parse.quote(sid)}", None
                                )
                                cids = ((g_resp.get("data") or {}).get("copilot_ids")) or []
                            except Exception:
                                cids = []
                    sname = str(s_item.get("name") or "")
                    s_bonus = 2500.0 if ("一摆到底" in sname or "摆完挂机" in sname) else 500.0
                    matched_before = sum(1 for k in needed_codes if pool_by_stage[k])
                    for raw_cid in (cids or [])[:30]:
                        try:
                            row = fetch_copilot_by_id(str(raw_cid))
                        except Exception:
                            row = None
                        if row:
                            ingest_row(row, set_bonus=s_bonus, set_meta=s_item)
                    matched_after = sum(1 for k in needed_codes if pool_by_stage[k])
                    if matched_after > matched_before and not selected_set_id:
                        selected_set_id = str(s_item.get("id") or "")
                        selected_set_title = sname
                    if all(pool_by_stage[k] for k in needed_codes):
                        break
        except Exception:
            pass

    # 2. Single batch query across the whole activity_id ordered by hot_score.
    if not all(pool_by_stage[k] for k in needed_codes) and act_id:
        try:
            q_url = (
                f"{PRTS_BASE_URL}/copilot/query?page=1&limit=50"
                f"&level_keyword={urllib.parse.quote(act_id)}&order_by=hot&desc=true"
            )
            q_resp = _tracked_http_json(q_url, None)
            rows = ((q_resp.get("data") or {}).get("data")) or []
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, Mapping):
                        ingest_row(row)
        except Exception:
            batch_query_failed = True

    # 3. Per-stage targeted fallback for any still-missing stage.
    for st in needed_stages:
        code = str(st["code"])
        if pool_by_stage.get(code):
            continue
        kw = str(st.get("stage_id") or code)
        try:
            q_url = (
                f"{PRTS_BASE_URL}/copilot/query?page=1&limit=25"
                f"&level_keyword={urllib.parse.quote(kw)}&order_by=hot&desc=true"
            )
            q_resp = _tracked_http_json(q_url, None)
            rows = ((q_resp.get("data") or {}).get("data")) or []
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, Mapping):
                        ingest_row(row)
        except Exception:
            stage_query_errors.add(code)
            continue

    matched: dict[str, dict[str, Any]] = {}
    unmatched: list[str] = []
    for st in needed_stages:
        code = str(st["code"])
        cands = pool_by_stage.get(code) or []
        if not cands:
            unmatched.append(code)
            if batch_query_failed and code in stage_query_errors:
                stage_query_errors.add(code)
            continue
        cands.sort(key=lambda item: item[0], reverse=True)
        best_score, best_cid, best_content, best_meta = cands[0]
        # IMPORTANT: MaaCore CopilotTask reads content["stage_name"] for TilePack lookup
        # (while copilot_list[].stage_name is used for on-screen OCR navigation).
        # Always write the unambiguous stage_id (e.g. "act56side_02") when available so
        # 2-letter codes like "DS-1"/"DS-2" never collide with older events (e.g. act1dp).
        stage_id_val = str(st.get("stage_id") or "").strip()
        normalized_doc = copy.deepcopy(best_content)
        normalized_doc["stage_name"] = stage_id_val or code
        file_path = cache_dir / f"{code}-{best_cid}.json"
        _atomic_write_json(file_path, normalized_doc)
        if not selected_set_id and best_meta.get("set_id"):
            selected_set_id = best_meta["set_id"]
            selected_set_title = best_meta.get("set_name", "")
        matched[code] = {
            **best_meta,
            "stage_id": stage_id_val,
            "score": round(best_score, 1),
            "filename": str(file_path),
            "ap_cost": int(st.get("ap_cost", 0) or 0),
            "kind": str(st.get("kind") or "combat"),
        }

    err_stages = sorted(s for s in stage_query_errors if s in unmatched)
    return {
        "matched": matched,
        "unmatched": unmatched,
        "selected_set_id": selected_set_id,
        "selected_set_title": selected_set_title,
        "network_error_stages": err_stages,
        "network_error": bool(
            (http_calls > 0 and http_errors >= http_calls)
            or (unmatched and unmatched[0] in stage_query_errors)
        ),
    }


_STRICT_THREE_STAR_RE = re.compile(
    r'SubTaskCompleted[^\n]*"task"\s*:\s*"(?:Copilot@)?StageDrops-Stars-(?:3|Adverse)"'
    r"|analyze \| MatchTemplate Copilot@StageDrops-Stars-(?:3|Adverse)"
)
_STRICT_TR_BYPASS_RE = re.compile(
    r'SubTaskCompleted[^\n]*"task"\s*:\s*"(?:Copilot@)?EndOfAction-Bypass"'
    r"|analyze \| MatchTemplate Copilot@EndOfAction-Bypass"
)
# Note: "Copilot@FightMissionFailed" appears inside "to_be_recognized":[...] on every normal
# WaitUntilEndOfAction poll! Only match when FightMissionFailed was actually recognized/entered.
_STRICT_MISSION_FAILED_RE = re.compile(
    r"analyze \| OcrDetect (?:Copilot@)?FightMissionFailed"
    r'|"(?:cur_task|pre_task)"\s*:\s*"(?:Copilot@)?FightMissionFailed"'
    r'|SubTaskCompleted[^\n]*"task"\s*:\s*"(?:Copilot@)?FightMissionFailed"'
)
_SANITY_MODAL_OCR_RE = re.compile(
    r"理智\?|理智合剂|清空[选远]择|使用药剂恢复|使用至纯源石|源石不足|前往采购中心"
)
_JSON_STAGE_NAME_RE = re.compile(r'"stage_name"\s*:\s*"([^"]+)"')
_JSON_FILE_NAME_RE = re.compile(r'"file_name"\s*:\s*"([^"]+)"')


def parse_copilot_clear_output(
    output: str,
    core_log: str,
    submitted_stages: Sequence[Mapping[str, Any]],
    *,
    is_tutorial_bypass: bool = False,
    exit_code: int = 0,
) -> dict[str, Any]:
    """Determine which submitted stages cleared vs stopped on insufficient sanity vs failed."""
    combined = (core_log or "") + "\n" + (output or "")
    submitted_codes = [str(s["stage"]) for s in submitted_stages]
    ap_by_stage: dict[str, int] = {}
    code_lookup: dict[str, str] = {}
    for s in submitted_stages:
        code = str(s["stage"]).strip()
        ap_by_stage[code] = int(s.get("ap_cost", 0) or 0)
        code_lookup[code.upper()] = code
        sid = str(s.get("stage_id") or "").strip()
        if sid:
            code_lookup[sid.lower()] = code
        fname = str(s.get("filename") or "").strip()
        if fname:
            code_lookup[Path(fname).name.lower()] = code

    def _lookup_stage(raw_stage: str, raw_file: str = "") -> str:
        rs = raw_stage.strip()
        if rs:
            if rs.upper() in code_lookup:
                return code_lookup[rs.upper()]
            if rs.lower() in code_lookup:
                return code_lookup[rs.lower()]
        rf = raw_file.strip()
        if rf:
            base = Path(rf).name.lower()
            if base in code_lookup:
                return code_lookup[base]
        return ""

    # Track stage load boundaries in order from MaaCore (meojson sorts keys alphabetically:
    # "stage_name" appears BEFORE "what":"CopilotListLoadTaskFileSuccess") or CLI output.
    loaded_order: list[tuple[int, str]] = []
    offset = 0
    for line in combined.splitlines(keepends=True):
        if "CopilotListLoadTaskFileSuccess" in line:
            sm = _JSON_STAGE_NAME_RE.search(line)
            fm = _JSON_FILE_NAME_RE.search(line)
            resolved = _lookup_stage(sm.group(1) if sm else "", fm.group(1) if fm else "")
            if resolved:
                loaded_order.append((offset, resolved))
        offset += len(line)

    if not loaded_order:
        for m in _COPILOT_CLI_LOAD_RE.finditer(combined):
            resolved = _lookup_stage(m.group(1))
            if resolved:
                loaded_order.append((m.start(), resolved))
    loaded_order.sort(key=lambda item: item[0])
    copilot_started = bool(loaded_order)

    # Merge consecutive loads of the same stage while preserving slices.
    slices: list[tuple[str, str]] = []
    for idx, (pos, st) in enumerate(loaded_order):
        end_pos = loaded_order[idx + 1][0] if idx + 1 < len(loaded_order) else len(combined)
        seg_text = combined[pos:end_pos]
        if slices and slices[-1][0] == st:
            slices[-1] = (st, slices[-1][1] + seg_text)
        else:
            slices.append((st, seg_text))

    cleared: list[str] = []
    failed_stage = ""
    sanity_stopped_stage = ""
    navigation_failed = False

    if not slices and len(submitted_codes) == 1:
        has_copilot_evidence = (
            "Copilot@" in combined
            or "BattleProcessTask" in combined
            or "Current Sanity:" in combined
            or "Current sanity:" in combined
            or "UseMedicine" in combined
            or "RestoreSanity" in combined
            or bool(_SANITY_MODAL_OCR_RE.search(combined))
            or bool(_STRICT_THREE_STAR_RE.search(combined))
            or bool(_STRICT_TR_BYPASS_RE.search(combined))
            or bool(_STRICT_MISSION_FAILED_RE.search(combined))
        )
        if has_copilot_evidence:
            copilot_started = True
            slices = [(submitted_codes[0], combined)]

    if not slices and exit_code != 0 and not copilot_started:
        # Custom `<prefix>-EnterStageMap` failed BEFORE CopilotTask loaded any stage JSON:
        # never blame `submitted_codes[0]` or blacklist its PRTS copilot_id.
        navigation_failed = True
        return {
            "cleared_stages": [],
            "spent_sanity": 0,
            "failed_stage": "",
            "sanity_stopped_stage": "",
            "copilot_started": False,
            "navigation_failed": True,
        }

    for idx, (st, seg) in enumerate(slices):
        has_next_stage_loaded = idx + 1 < len(slices) and slices[idx + 1][0] != st
        three_star = bool(_STRICT_THREE_STAR_RE.search(seg)) or (
            is_tutorial_bypass and bool(_STRICT_TR_BYPASS_RE.search(seg))
        )
        mission_failed = bool(_STRICT_MISSION_FAILED_RE.search(seg))
        if (has_next_stage_loaded or three_star) and not mission_failed:
            if st not in cleared:
                cleared.append(st)
            continue

        # Did it stop BEFORE combat due to insufficient sanity?
        sanity_vals = [
            int(sm.group(1))
            for sm in re.finditer(r"Current [Ss]anity:\s*(\d+)", seg)
        ]
        combat_started = (
            "BattleProcessTask" in seg
            or "Begin battle" in seg
            or '"task":"BattleStartNormal"' in seg
            or "analyze | MatchTemplate BattleStartNormal" in seg
        )
        formation_failed = bool(re.search(r"SubTaskError[^\n]*BattleFormationTask", seg))
        need_ap = ap_by_stage.get(st, 0)
        if not mission_failed and not combat_started and not formation_failed and (
            (sanity_vals and sanity_vals[-1] < max(1, need_ap))
            or "UseMedicine" in seg
            or "RestoreSanity" in seg
            or bool(_SANITY_MODAL_OCR_RE.search(seg))
        ):
            sanity_stopped_stage = st
            break
        failed_stage = st
        break

    if (
        exit_code != 0
        and copilot_started
        and not sanity_stopped_stage
        and not failed_stage
        and len(cleared) < len(submitted_codes)
    ):
        failed_stage = submitted_codes[len(cleared)]

    spent_sanity = sum(ap_by_stage.get(c, 0) for c in cleared)
    return {
        "cleared_stages": cleared,
        "spent_sanity": spent_sanity,
        "failed_stage": failed_stage,
        "sanity_stopped_stage": sanity_stopped_stage,
        "copilot_started": copilot_started,
        "navigation_failed": navigation_failed,
    }


def build_copilot_phase_tasks(
    prefix: str,
    stage_entries: Sequence[Mapping[str, Any]],
    *,
    use_sanity_potion: bool = False,
    include_startup: bool = False,
    client_type: str = "Official",
    config_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    if include_startup:
        resolved_client = (
            _resolve_client_type(config_dir)
            if config_dir is not None
            else (client_type or "Official")
        )
        tasks.append({
            "name": "启动游戏",
            "type": "StartUp",
            "params": {"client_type": resolved_client, "start_game_enabled": True},
        })
    tasks.append({
        "name": "进入活动关卡地图",
        "type": "Custom",
        "params": {"task_names": [f"{prefix}-EnterStageMap"]},
    })
    tasks.append({
        "name": "活动自动抄作业首通",
        "type": "Copilot",
        "params": {
            "formation": True,
            "add_trust": False,
            "ignore_requirements": True,
            "use_sanity_potion": bool(use_sanity_potion),
            "support_unit_usage": 0,
            "copilot_list": [
                {
                    "filename": str(entry["filename"]),
                    "stage_name": str(entry["stage"]),
                    "is_raid": False,
                }
                for entry in stage_entries
            ],
        },
    })
    return tasks


# ---------------------------------------------------------------------------
# Ordinary Daily (cultivation_active == 0) & Telegram Summary Helpers
# ---------------------------------------------------------------------------


def prepare_ordinary_daily(
    config_dir: str | Path,
    source_toml: str | Path,
    dest_toml: str | Path,
    *,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Rewrite temporary daily TOML's sanity Fight to the lowest-net-stock cleared event stage."""
    plan = evaluate_event_plan(
        config_dir=config_dir,
        resource_dir=resource_dir,
        activity_file=activity_file,
        now=now,
    )
    decision = plan["decision"]
    if decision.get("action") != "farm" or not decision.get("selected_stage"):
        return {"action": "unchanged", "stage": "", "reason": decision.get("reason", "")}

    target_stage = str(decision["selected_stage"])
    ap_cost = max(1, int(decision.get("selected_ap_cost", 21) or 21))
    rem_sanity = max(1, int(decision.get("remaining_sanity_budget", DEFAULT_TARGET_SANITY) or DEFAULT_TARGET_SANITY))
    max_times = max(1, math.ceil(rem_sanity / ap_cost))

    doc = tomllib.loads(Path(source_toml).read_text(encoding="utf-8-sig"))
    tasks = doc.get("tasks")
    if not isinstance(tasks, list):
        return {"action": "unchanged", "stage": "", "reason": "no_tasks"}

    from maa_cultivation_runtime import dump_document, sanity_fight_index, write_text_atomic

    idx = sanity_fight_index(tasks)
    if idx is None:
        return {"action": "unchanged", "stage": "", "reason": "no_sanity_fight"}

    new_tasks = [copy.deepcopy(t) for t in tasks]
    orig_fight = copy.deepcopy(new_tasks[idx])
    fight = dict(new_tasks[idx])
    params = dict(fight.get("params") or {})
    params["stage"] = target_stage
    old_times = params.get("times")
    if type(old_times) is int and old_times > 0:
        params["times"] = min(old_times, max_times)
    else:
        params["times"] = max_times
    fight["params"] = params
    fight.pop("variants", None)

    if rem_sanity < 240 and str((orig_fight.get("params") or {}).get("stage") or "") != target_stage:
        # Near the 4000-sanity shop budget cap: prepend the capped activity Fight and keep
        # the original daily Fight right behind it so leftover natural sanity is not wasted.
        fb_fight = copy.deepcopy(orig_fight)
        fb_params = dict(fb_fight.get("params") or {})
        fb_params["medicine"] = 0
        fb_params["expiring_medicine"] = 0
        fb_params["medicine_expire_days"] = 0
        fb_fight["params"] = fb_params
        new_tasks[idx : idx + 1] = [fight, fb_fight]
    else:
        new_tasks[idx] = fight

    new_doc = dict(doc)
    new_doc["tasks"] = new_tasks
    write_text_atomic(Path(dest_toml), dump_document(new_doc))
    return {
        "action": "overridden",
        "stage": target_stage,
        "item_name": decision.get("selected_item_name", ""),
        "reason": decision.get("reason", ""),
    }


_SUMMARY_FIGHT_TIMES_RE = re.compile(r"(?:^|\s)Fight\s+([A-Za-z0-9_-]+)\s+(\d+)\s+times\b")


def record_ordinary_daily_from_log(
    config_dir: str | Path,
    log_path: str | Path,
    *,
    run_id: str,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    sender: Callable[[str], bool] | None = None,
) -> None:
    plan = evaluate_event_plan(
        config_dir=config_dir,
        resource_dir=resource_dir,
        activity_file=activity_file,
    )
    ev = plan.get("active_event")
    if not isinstance(ev, Mapping) or not plan["settings"].get("enabled"):
        return
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    ap_map: dict[str, int] = {}
    for s in ev.get("clear_stages") or []:
        if isinstance(s, Mapping) and s.get("code"):
            ap_map[str(s["code"])] = int(s.get("ap_cost", 0) or 0)
    for f in ev.get("farm_stages") or []:
        if isinstance(f, Mapping) and f.get("stage"):
            ap_cost_val = int(f.get("ap_cost", 21) or 21)
            ap_map[str(f["stage"])] = ap_cost_val
            if f.get("map_stage"):
                ap_map[str(f["map_stage"])] = ap_cost_val

    # 1. Primary: parse maa-cli end-of-run `Summary:` (`Fight DS-6 N times, drops: ...`),
    # which is ALWAYS printed even under production `MAA_LOG=warn`.
    summary_sanity = 0
    saw_event_fight_attempt = False
    for line in text.splitlines():
        m_sum = _SUMMARY_FIGHT_TIMES_RE.search(line)
        if m_sum and m_sum.group(1) in ap_map:
            saw_event_fight_attempt = True
            summary_sanity += int(m_sum.group(2)) * ap_map.get(m_sum.group(1), 21)

    added_sanity = summary_sanity
    # 2. Fallback: verbose per-drop lines (`Fight <stage>` followed by `Drops:`).
    if added_sanity == 0:
        current_stage = ""
        for line in text.splitlines():
            m_start = re.search(r"Fight\s+([A-Za-z0-9_-]+)", line)
            if m_start:
                if m_start.group(1) in ap_map:
                    current_stage = m_start.group(1)
                    saw_event_fight_attempt = True
                else:
                    current_stage = ""
            if current_stage and re.search(r"(?:^|\s)Drops:\s", line):
                added_sanity += ap_map.get(current_stage, 21)

    if added_sanity > 0:
        record_event_progress(
            config_dir,
            ev,
            run_id=run_id,
            added_sanity=added_sanity,
            sender=sender,
        )
    elif saw_event_fight_attempt and ev.get("is_rerun") and ("Error" in text or "Failed" in text):
        # Self-heal Rerun assumption on new accounts if Fight failed with 0 clears!
        record_event_progress(
            config_dir,
            ev,
            run_id=run_id,
            added_sanity=0,
            rerun_fight_failed=True,
            sender=sender,
        )
    else:
        flush_pending_notifications(config_dir, ev, sender=sender)


def format_tg_summary(
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    *,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    activity_file: str | Path = DEFAULT_ACTIVITY_FILE,
    now: datetime | str | None = None,
) -> str:
    try:
        payload = evaluate_event_plan(
            config_dir=config_dir,
            resource_dir=resource_dir,
            activity_file=activity_file,
            now=now,
        )
    except Exception:
        return ""
    settings = payload.get("settings") or {}
    ev = payload.get("active_event")
    if not settings.get("enabled") or not isinstance(ev, Mapping):
        return ""
    spent = ev.get("spent_sanity", 0)
    target = ev.get("target_sanity", DEFAULT_TARGET_SANITY)
    cp = ev.get("clear_progress") or {}
    cleared_str = f"首通 {cp.get('cleared_count', 0)}/{cp.get('total_count', 0)} 关"
    manual_list = cp.get("manual_clear_stages") or []
    deferred_list = cp.get("deferred_today_stages") or []
    extra_note = ""
    if manual_list:
        extra_note = f" · ⚠️ 待人工首通 {'/'.join(str(x) for x in manual_list)}"
    elif deferred_list:
        extra_note = f" · 今日首通暂缓 {'/'.join(str(x) for x in deferred_list)}"
    dec = payload.get("decision") or {}
    if dec.get("selected_stage"):
        return (
            f"活动代理: 〈{ev.get('name')}〉目标 {dec['selected_stage']}（{dec.get('selected_item_name')}）"
            f" · 搬店理智 {spent}/{target} · {cleared_str}{extra_note}"
        )
    if ev.get("shop_budget_met"):
        return f"活动代理: 〈{ev.get('name')}〉搬店理智已达标（{spent}/{target}），已回流培养/常驻{extra_note}"
    return f"活动代理: 〈{ev.get('name')}〉{dec.get('reason', '')}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MAA 活动自动开荒与净库存刷取代理")
    parser.add_argument(
        "mode",
        choices=("status", "prepare-daily", "record-daily", "summary", "needs-takeover"),
    )
    parser.add_argument("--config-dir", default=str(DEFAULT_CONFIG_DIR))
    parser.add_argument("--resource-dir", default=str(DEFAULT_RESOURCE_DIR))
    parser.add_argument("--activity-file", default=str(DEFAULT_ACTIVITY_FILE))
    parser.add_argument("--source")
    parser.add_argument("--dest")
    parser.add_argument("--log-file")
    parser.add_argument("--run-id", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.mode == "status":
        print(json.dumps(get_payload(
            args.config_dir,
            resource_dir=args.resource_dir,
            activity_file=args.activity_file,
        ), ensure_ascii=False, indent=2))
        return 0
    if args.mode == "needs-takeover":
        try:
            payload = evaluate_event_plan(
                config_dir=args.config_dir,
                resource_dir=args.resource_dir,
                activity_file=args.activity_file,
            )
            need = (payload.get("decision") or {}).get("action") == "clear_then_farm"
            print("1" if need else "0")
        except Exception:
            print("0")
        return 0
    if args.mode == "prepare-daily":
        if not args.source or not args.dest:
            return 2
        res = prepare_ordinary_daily(
            args.config_dir,
            args.source,
            args.dest,
            resource_dir=args.resource_dir,
            activity_file=args.activity_file,
        )
        print(res["action"])
        return 0
    if args.mode == "record-daily":
        if not args.log_file:
            return 2
        from maa_cultivation_runtime import telegram_sender

        record_ordinary_daily_from_log(
            args.config_dir,
            args.log_file,
            run_id=args.run_id or f"daily-{int(time.time())}",
            resource_dir=args.resource_dir,
            activity_file=args.activity_file,
            sender=lambda msg: telegram_sender(
                msg, config_dir=Path(args.config_dir), script_dir=SCRIPT_DIR
            ),
        )
        return 0
    if args.mode == "summary":
        line = format_tg_summary(
            args.config_dir,
            resource_dir=args.resource_dir,
            activity_file=args.activity_file,
        )
        if line:
            print(line)
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
