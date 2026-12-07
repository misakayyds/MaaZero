#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent Fast Mastery V1 scheduler, OCR/formula estimator, and lock coordinator.

Lock hierarchy (strictly ordered to prevent deadlocks and FD leaks):
  L1: /tmp/maa-mastery-scheduler.lock  (outer flock or O_CLOEXEC fcntl)
  L2: /tmp/maa-task.lock               (non-blocking pre-probe + maa-run.sh outer flock)
  L3: <config_dir>/cultivation/state.lock (service._state_lock, held milliseconds only)
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Sequence


_THIS_DIR = Path(__file__).resolve().parent
SCRIPT_DIR = Path(os.environ.get("MAA_HOME") or _THIS_DIR)
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

CN_TZ = timezone(timedelta(hours=8))

DEFAULT_CONFIG_DIR = Path(
    os.environ.get("MAA_CONFIG_DIR")
    or (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "maa")
)
DEFAULT_RESOURCE_DIR = Path(
    os.environ.get("MAA_RESOURCE_DIR")
    or (
        Path(
            os.environ.get("MAA_DATA_DIR")
            or (Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "maa")
        )
        / "resource"
    )
)
DEFAULT_CATALOG_PATH = SCRIPT_DIR / "maa-cultivation-data.json"
DEFAULT_RUNNER_SCRIPT = Path(
    os.environ.get("MAA_RUN_SCRIPT") or (SCRIPT_DIR / "maa-run.sh")
)
DEFAULT_SCHEDULER_LOCK = Path(
    os.environ.get("MAA_MASTERY_SCHEDULER_LOCK") or "/tmp/maa-mastery-scheduler.lock"
)
DEFAULT_TASK_LOCK = Path(os.environ.get("MAA_TASK_LOCK") or "/tmp/maa-task.lock")
DEFAULT_STARTUP_HEALTH_FILE = Path(
    os.environ.get("MAA_STARTUP_HEALTH_FILE")
    or (Path(os.environ.get("MAA_LOG_DIR") or "/var/log/maa") / "startup-health.env")
)

MASTERY_FAST_TASK_NAME = "cultivation-mastery-fast"
LOCK_BUSY_EXIT = 75
EXIT_STARTUP_FAILED = 91
DEFAULT_DISPATCH_TIMEOUT_SECONDS = 55 * 60  # > maa-run.sh MASTERY_FAST_TIMEOUT (45m) + snapshot/cleanup headroom

DEFAULT_COALESCE_MINUTES = 30
DEFAULT_BUFFER_MINUTES = 4
DEFAULT_MAX_WAKES_24H = 4
DEFAULT_MAX_RETRIES = 3
DEFAULT_MAX_BUSY_RESCHEDULES = 2
LOCK_BACKOFF_MINUTES = 10
BUSY_OCR_FAIL_BACKOFF_MINUTES = 30
REBOOT_BLACKOUT_START_MIN = 5 * 60       # 05:00 CST
REBOOT_BLACKOUT_END_MIN = 5 * 60 + 15    # 05:15 CST
REBOOT_SHIFT_TARGET_MIN = 5 * 60 + 16    # 05:16 CST

BASE_MASTERY_DURATION_SEC = {
    1: 8 * 3600,
    2: 16 * 3600,
    3: 24 * 3600,
}
REDUCETIME_MIN_PRIOR_SECONDS = 5 * 3600  # 5h continuous prior training triggers -50%
MAX_VALID_OCR_SECONDS = 87000  # 24h10m upper guard

TIME_HMS_RE = re.compile(r"^(\d{1,2}):([0-5]\d):([0-5]\d)$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
UPDATE_CRON_RE = re.compile(
    rb"^[ \t]*(\d{1,2})[ \t]+(\d{1,2})[ \t]+\*[ \t]+\*[ \t]+([^ \t]+)"
    rb"[ \t]+.*?(?:arknights-apk-update\.sh|maa-auto-update\.sh)(?:[ \t]|$)"
)
CRON_LINE_RE = re.compile(
    rb"^[ \t]*(\d{1,2})[ \t]+(\d{1,2})[ \t]+\*[ \t]+\*[ \t]+([^ \t]+)"
    rb"[ \t]+(?:\S*/)?maa-run(?:\.sh)?[ \t]+daily(?:[ \t]+(.*))?$"
)
SCHEDULED_TIME_ARG_RE = re.compile(rb"--scheduled-time[ \t]+(\d{2}:\d{2})")
DEFAULT_DAILY_TIMES = ((2, 0), (10, 0), (16, 0))
DEFAULT_UPDATE_WINDOWS = (
    (1 * 60 + 25, 2 * 60),    # 01:25 - 02:00
    (9 * 60 + 25, 10 * 60),   # 09:25 - 10:00
    (15 * 60 + 25, 16 * 60),  # 15:25 - 16:00
)

VALID_STATUSES = (
    "disabled",
    "idle",
    "armed",
    "coalesced",
    "running",
    "lock_deferred",
    "circuit_open",
    "completed",
    "skipped",
)
VALID_TIME_SOURCES = ("ocr", "formula", "none")
VALID_MATERIAL_STATES = ("ready", "craftable", "insufficient", "none", "unknown")

INFRAST_PROBE_MARKERS = (
    "Assistant::append_callback | SubTaskExtraInfo ",
    "SubTaskExtraInfo, details: ",
    "SubTaskExtraInfo ",
    "InfrastTraining: ",
)

# ---------------------------------------------------------------------------
# E2 trainer skill upgrade deduplication & upstream InfrastScore.cpp weights
# ---------------------------------------------------------------------------

# In infrast.json["Training"]["skills"], E0/E1 skills remain listed alongside
# their E2 upgrades. At E2 an operator holds only the upgraded version.
_SKILL_SUPERSEDES: dict[str, tuple[str, ...]] = {
    "bskill_train_caster&medic2": ("bskill_train_caster&medic1",),
    "bskill_train_caster&vanguard2": ("bskill_train_caster&vanguard1",),
    "bskill_train2_specialist&pioneer1": ("bskill_train_specialist&pioneer1",),
    "bskill_train_mh2_guard&sniper2": ("bskill_train_mh2_guard&sniper1",),
    "bskill_train_knight_bd2": ("bskill_train_knight_bd1",),
    "bskill_train_fighter": ("bskill_train_guard1",),
    "bskill_train_lord": ("bskill_train_guard1",),
    "bskill_train_artsprotector": ("bskill_train_defender1",),
    "bskill_train_wandermedic": ("bskill_train_medic1",),
    "bskill_train_chainhealer": ("bskill_train_medic1",),
    "bskill_train_siegesniper": ("bskill_train_sniper1",),
    "bskill_train_fastshot": ("bskill_train_sniper1",),
    "bskill_train_supportiveranger": ("bskill_train_supporter1",),
}

_PROFESSION_BASE_SKILL = {
    "vanguard": "bskill_train_vanguard1",
    "guard": "bskill_train_guard1",
    "defender": "bskill_train_defender1",
    "sniper": "bskill_train_sniper1",
    "caster": "bskill_train_caster1",
    "medic": "bskill_train_medic1",
    "supporter": "bskill_train_supporter1",
    "specialist": "bskill_train_specialist1",
}

_TIER_SKILL_RE = re.compile(
    r"^bskill_train(?:([123])_([a-z]+)([12])|_([a-z]+)([23]))$"
)

_KEY_PROFESSION_TO_ROLE = {
    "vanguard": "Pioneer",
    "pioneer": "Pioneer",
    "guard": "Warrior",
    "defender": "Tank",
    "sniper": "Sniper",
    "caster": "Caster",
    "medic": "Medic",
    "supporter": "Support",
    "specialist": "Special",
}


def _deduplicate_e2_training_skills(skills: Sequence[str]) -> list[str]:
    skill_set = set(skills)
    superseded: set[str] = set()
    for sk in skill_set:
        for older in _SKILL_SUPERSEDES.get(sk, ()):
            superseded.add(older)
        m = _TIER_SKILL_RE.match(sk)
        if m:
            prof = m.group(2) or m.group(4)
            base = _PROFESSION_BASE_SKILL.get(prof or "")
            if base and base != sk:
                superseded.add(base)
            if m.group(4) and m.group(5) == "3":
                superseded.add(f"bskill_train_{m.group(4)}2")
    return sorted(skill_set - superseded)


def _score_single_training_skill(
    skill_key: str, trainee_role: str, training_level: int
) -> tuple[float, float]:
    """Return (maacore_selection_score, true_ingame_speed_bonus) per MaaCore v6.23.3.

    Mirrors InfrastScore.cpp:1838-2030 exactly while keeping MaaCore selection
    score separate from true in-game training speed bonus.
    """
    lvl = int(training_level or 0)
    role = str(trainee_role or "").strip()

    if skill_key == "bskill_train_reducetime":
        return (0.7 if lvl < 3 else 0.0, 0.0)
    if skill_key == "bskill_train_all":
        return (0.25, 0.25)
    if skill_key == "bskill_train_spd&level":
        bonus = 0.7 if lvl == 3 else 0.0
        return (bonus, bonus)
    if skill_key == "bskill_train_spd&profession2":
        return (0.3, 0.3) if role == "Pioneer" else (0.0, 0.0)

    # Dual-profession skills (verified against phone infrast.json descriptions)
    if skill_key == "bskill_train_caster&supporter1":
        return (0.3, 0.3) if role in ("Caster", "Support") else (0.0, 0.0)
    if skill_key == "bskill_train_caster&vanguard1":
        # infrast.json: 术师与近卫干员 +30%
        return (0.3, 0.3) if role in ("Caster", "Warrior") else (0.0, 0.0)
    if skill_key == "bskill_train_caster&vanguard2":
        # infrast.json: 术师与近卫干员 +45%
        return (0.45, 0.45) if role in ("Caster", "Warrior") else (0.0, 0.0)
    if skill_key == "bskill_train_caster&medic1":
        return (0.3, 0.3) if role in ("Caster", "Medic") else (0.0, 0.0)
    if skill_key == "bskill_train_caster&medic2":
        return (0.45, 0.45) if role in ("Caster", "Medic") else (0.0, 0.0)
    if skill_key == "bskill_train_vanguard&sniper":
        # infrast.json: 近卫与狙击干员 +30% (Irene)
        return (0.3, 0.3) if role in ("Warrior", "Sniper") else (0.0, 0.0)
    if skill_key == "bskill_train_specialist&pioneer1":
        return (0.3, 0.3) if role in ("Special", "Pioneer") else (0.0, 0.0)
    if skill_key == "bskill_train2_specialist&pioneer1":
        # Upstream InfrastScore.cpp quirk: scores 0.45 flat; true speed is 30% + 50% on M2
        if role in ("Special", "Pioneer"):
            return (0.45, 0.30 + (0.50 if lvl == 2 else 0.0))
        return (0.0, 0.0)

    # Branch-bonus skills scored only for unconditional role +30% in MaaCore
    branch_base_role = {
        "bskill_train_fighter": "Warrior",
        "bskill_train_lord": "Warrior",
        "bskill_train_artsprotector": "Tank",
        "bskill_train_wandermedic": "Medic",
        "bskill_train_siegesniper": "Sniper",
    }
    if skill_key in branch_base_role:
        return (0.3, 0.3) if role == branch_base_role[skill_key] else (0.0, 0.0)

    # Single-profession tier skills: bskill_train_<prof>{1,2,3}
    m_plain = re.fullmatch(r"bskill_train_([a-z]+)([123])", skill_key)
    if m_plain:
        prof_key, tier = m_plain.group(1), m_plain.group(2)
        expected_role = _KEY_PROFESSION_TO_ROLE.get(prof_key)
        if expected_role and role == expected_role:
            val = {"1": 0.3, "2": 0.5, "3": 0.6}[tier]
            return (val, val)
        return (0.0, 0.0)

    # Mastery-level conditional skills: bskill_train{1,2,3}_<prof>{1,2}
    m_lvl = re.fullmatch(r"bskill_train([123])_([a-z]+)([12])", skill_key)
    if m_lvl:
        target_lvl = int(m_lvl.group(1))
        prof_key = m_lvl.group(2)
        tier = m_lvl.group(3)
        expected_role = _KEY_PROFESSION_TO_ROLE.get(prof_key)
        if expected_role and role == expected_role:
            extra = (0.65 if tier == "2" else 0.45) if lvl == target_lvl else 0.0
            val = 0.3 + extra
            return (val, val)
        return (0.0, 0.0)

    # Unscored faction/branch/mood-penalty skills (score 0.0, conservative speed 0.0)
    return (0.0, 0.0)


def estimate_training_duration_fallback(
    role: str,
    training_level: int,
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    reducetime_chain_active: bool = False,
) -> dict[str, Any]:
    """Formula fallback duration estimator aligned with MaaCore v6.23.3.

    Ranks owned E2 trainers with upstream InfrastScore.cpp weights and uses
    top-1's true in-game speed bonus (s_eff = max(0.0, top1.speed_bonus)).
    Applies time_mult = 0.5 ONLY when reducetime_chain_active is explicitly
    proven from a tracked >=5h prior reducetime step (never blind-guessed).
    """
    lvl = int(training_level or 0)
    base_sec = BASE_MASTERY_DURATION_SEC.get(lvl, BASE_MASTERY_DURATION_SEC[1])
    time_mult = 0.5 if reducetime_chain_active else 1.0
    chain_suffix = "，连续满 5h 触发减半 -50%" if reducetime_chain_active else ""
    base_duration_sec = int(math.ceil(base_sec * time_mult))
    fallback_default = {
        "duration_seconds": base_duration_sec,
        "base_seconds": base_sec,
        "trainer_name": "",
        "trainer_bonus_pct": 0,
        "top1_name": "",
        "top1_bonus_pct": 0,
        "top2_name": "",
        "top2_bonus_pct": 0,
        "top1_has_reducetime": False,
        "effective_speed_bonus": 0.0,
        "time_multiplier": time_mult,
        "detail": f"按基础时长估算（M{lvl or 1} +0%{chain_suffix}）",
    }

    cfg = Path(config_dir)
    res_dir = Path(resource_dir)
    box_path = cfg / "operator-box.json"
    state_path = cfg / "operator-box-state.json"
    infrast_path = res_dir / "infrast.json"

    if not box_path.is_file() or not infrast_path.is_file():
        return {
            **fallback_default,
            "detail": f"缺少干员快照或基建资源，按 M{lvl or 1} 基础时长 +0% 估算{chain_suffix}",
        }

    # If operator-box-state.json exists, respect its staleness check cleanly.
    own_opers: list[dict[str, Any]] | None = None
    if state_path.is_file():
        try:
            import maa_operator_box

            scan_status = maa_operator_box.load_scan_status(box_path, state_path)
            if not scan_status.get("available") or scan_status.get("stale"):
                return {
                    **fallback_default,
                    "detail": f"干员快照已过期，按 M{lvl or 1} 基础时长 +0% 估算{chain_suffix}",
                }
            snap = scan_status.get("snapshot") or {}
            if isinstance(snap.get("own_opers"), list):
                own_opers = snap["own_opers"]
        except Exception:
            own_opers = None

    if own_opers is None:
        try:
            box_data = json.loads(box_path.read_text(encoding="utf-8-sig"))
            if isinstance(box_data, dict) and isinstance(box_data.get("own_opers"), list):
                own_opers = box_data["own_opers"]
        except (OSError, ValueError):
            own_opers = None

    if not own_opers:
        return {
            **fallback_default,
            "detail": f"干员快照不可读，按 M{lvl or 1} 基础时长 +0% 估算{chain_suffix}",
        }

    try:
        infrast_data = json.loads(infrast_path.read_text(encoding="utf-8-sig"))
        skills_map = ((infrast_data or {}).get("Training") or {}).get("skills") or {}
        if not isinstance(skills_map, dict) or not skills_map:
            return fallback_default
    except (OSError, ValueError):
        return {
            **fallback_default,
            "detail": f"基建训练室资源不可读，按 M{lvl or 1} 基础时长 +0% 估算{chain_suffix}",
        }

    # Build operator_id -> raw skill keys mapping
    skills_by_op: dict[str, list[str]] = {}
    for sk_key, sk_meta in skills_map.items():
        if not isinstance(sk_meta, Mapping):
            continue
        op_ids = sk_meta.get("operatorIds")
        if not isinstance(op_ids, list):
            op_ids = sk_meta.get("opers") or []
        for op_id in op_ids:
            if isinstance(op_id, str) and op_id:
                skills_by_op.setdefault(op_id, []).append(str(sk_key))

    candidates: list[dict[str, Any]] = []
    for op in own_opers:
        if not isinstance(op, Mapping):
            continue
        elite = op.get("elite")
        if type(elite) is not int or elite < 2:
            continue
        op_id = str(op.get("id") or "").strip()
        if not op_id or op_id not in skills_by_op:
            continue
        op_name = str(op.get("name") or op_id).strip()
        active_skills = _deduplicate_e2_training_skills(skills_by_op[op_id])
        score = 0.0
        speed_bonus = 0.0
        for sk in active_skills:
            sc, sp = _score_single_training_skill(sk, role, lvl)
            score += sc
            speed_bonus += sp
        if score > 0.0:
            candidates.append(
                {
                    "id": op_id,
                    "name": op_name,
                    "score": round(score, 6),
                    "speed_bonus": round(speed_bonus, 6),
                    "has_reducetime": "bskill_train_reducetime" in active_skills,
                }
            )

    if not candidates:
        return {
            **fallback_default,
            "detail": f"无可用精二协助干员，按 M{lvl or 1} 基础时长 +0% 估算{chain_suffix}",
        }

    # Sort descending by MaaCore selection score; on exact score ties prefer slower speed (conservative)
    candidates.sort(key=lambda item: (-item["score"], item["speed_bonus"], item["id"]))
    top1 = candidates[0]
    top2 = candidates[1] if len(candidates) >= 2 else None
    s1 = float(top1["speed_bonus"])
    s2 = float(top2["speed_bonus"]) if top2 is not None else 0.0
    s_eff = max(0.0, s1)
    top1_has_reducetime = bool(top1["has_reducetime"])
    duration_sec = int(math.ceil(base_sec * time_mult / (1.0 + s_eff)))
    eff_pct = int(round(s_eff * 100))
    top1_pct = eff_pct
    top2_pct = int(round(max(0.0, s2) * 100))
    if s_eff == 0.0 and top1_has_reducetime:
        if reducetime_chain_active:
            detail = (
                f"公式估算（预期协助者 {top1['name']} +0%·减半铺垫，连续满 5h 触发减半 -50%）"
            )
        else:
            detail = f"公式估算（预期协助者 {top1['name']} +0%·减半铺垫，待探针校准）"
    elif reducetime_chain_active:
        detail = f"公式估算（预期协助者 {top1['name']} +{eff_pct}%，连续满 5h 触发减半 -50%）"
    else:
        detail = f"公式估算（预期协助者 {top1['name']} +{eff_pct}%，待探针校准）"
    return {
        "duration_seconds": duration_sec,
        "base_seconds": base_sec,
        "trainer_name": top1["name"],
        "trainer_bonus_pct": eff_pct,
        "top1_name": top1["name"],
        "top1_bonus_pct": top1_pct,
        "top2_name": top2["name"] if top2 is not None else "",
        "top2_bonus_pct": top2_pct,
        "top1_has_reducetime": top1_has_reducetime,
        "effective_speed_bonus": s_eff,
        "time_multiplier": time_mult,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# Schema helpers & time formatting
# ---------------------------------------------------------------------------


def _utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _iso_utc(value: datetime | None) -> str:
    if value is None:
        return ""
    return _utc_now(value).isoformat()


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=CN_TZ).astimezone(timezone.utc)
    return parsed.astimezone(timezone.utc)


def _fmt_cn_hm(dt_utc: datetime) -> str:
    return dt_utc.astimezone(CN_TZ).strftime("%H:%M")


def _fmt_cn_mdhm(dt_utc: datetime) -> str:
    return dt_utc.astimezone(CN_TZ).strftime("%m-%d %H:%M")


def default_fast_schedule() -> dict[str, Any]:
    return {
        "enabled": False,
        "coalesce_minutes": DEFAULT_COALESCE_MINUTES,
        "buffer_minutes": DEFAULT_BUFFER_MINUTES,
        "max_wakes_24h": DEFAULT_MAX_WAKES_24H,
        "max_retries": DEFAULT_MAX_RETRIES,
        "max_busy_reschedules": DEFAULT_MAX_BUSY_RESCHEDULES,
        "status": "disabled",
        "status_label": "未开启",
        "reason": "",
        "circuit_reason": "",
        "circuit_open_until": "",
        "operator_id": "",
        "operator_name": "",
        "skill_index": 0,
        "target_level": 0,
        "step_key": "",
        "trainer_name": "",
        "trainer_bonus_pct": None,
        "time_source": "none",
        "time_source_detail": "",
        "estimated_finish_at": "",
        "next_wake_at": "",
        "coalesced_into_at": "",
        "coalesced_into_label": "",
        "deferred_until": "",
        "last_probe_at": "",
        "last_wake_at": "",
        "last_wake_result": "",
        "last_wake_error": "",
        "updated_at": "",
        "wakes_24h": 0,
        "wake_history": [],
        "retry_count": 0,
        "busy_reschedules": 0,
        "skipped_step_key": "",
        "next_step_material_state": "none",
        "next_step_label": "",
        "tracked_step_key": "",
        "tracked_operator_id": "",
        "tracked_started_at": "",
        "tracked_level": 0,
        "tracked_used_reducetime": False,
        "reducetime_chain_active": False,
    }


def _prune_wake_history(
    history: Any, now: datetime | None = None, *, keep_hours: int = 48
) -> list[str]:
    if not isinstance(history, list):
        return []
    cleaned: list[str] = []
    if now is None:
        # Read-only normalization without explicit clock: preserve valid ISO entries
        # (protects against pre-NTP clock skew after reboot and deterministic test clocks).
        for entry in history:
            dt = _parse_iso(entry)
            if dt is not None:
                cleaned.append(dt.isoformat())
        return cleaned[-32:]
    cur = _utc_now(now)
    cutoff = cur - timedelta(hours=keep_hours)
    for entry in history:
        dt = _parse_iso(entry)
        if dt is not None and dt >= cutoff:
            cleaned.append(dt.isoformat())
    return cleaned[-32:]


def count_wakes_24h(history: Any, now: datetime | None = None) -> int:
    cur = _utc_now(now)
    cutoff = cur - timedelta(hours=24)
    if not isinstance(history, list):
        return 0
    total = 0
    for entry in history:
        dt = _parse_iso(entry)
        if dt is not None and dt > cutoff and dt <= cur + timedelta(minutes=5):
            total += 1
    return total


def oldest_wake_expiry_24h(history: Any, now: datetime | None = None) -> datetime | None:
    cur = _utc_now(now)
    cutoff = cur - timedelta(hours=24)
    in_window: list[datetime] = []
    if isinstance(history, list):
        for entry in history:
            dt = _parse_iso(entry)
            if dt is not None and dt > cutoff and dt <= cur + timedelta(minutes=5):
                in_window.append(dt)
    if not in_window:
        return None
    return min(in_window) + timedelta(hours=24)


def normalize_fast_schedule(raw: Any, *, now: datetime | None = None) -> dict[str, Any]:
    base = default_fast_schedule()
    if not isinstance(raw, Mapping):
        return base
    out = dict(base)
    for bool_key in ("enabled", "tracked_used_reducetime", "reducetime_chain_active"):
        if type(raw.get(bool_key)) is bool:
            out[bool_key] = raw[bool_key]
    for int_key, lo, hi in (
        ("coalesce_minutes", 5, 120),
        ("buffer_minutes", 1, 30),
        ("max_wakes_24h", 1, 12),
        ("max_retries", 0, 10),
        ("max_busy_reschedules", 0, 5),
        ("skill_index", 0, 3),
        ("target_level", 0, 3),
        ("tracked_level", 0, 3),
        ("retry_count", 0, 99),
        ("busy_reschedules", 0, 99),
    ):
        val = raw.get(int_key)
        if type(val) is int and lo <= val <= hi:
            out[int_key] = val
    status = raw.get("status")
    if isinstance(status, str) and status in VALID_STATUSES:
        out["status"] = status
    time_source = raw.get("time_source")
    if isinstance(time_source, str) and time_source in VALID_TIME_SOURCES:
        out["time_source"] = time_source
    mat_state = raw.get("next_step_material_state")
    if isinstance(mat_state, str) and mat_state in VALID_MATERIAL_STATES:
        out["next_step_material_state"] = mat_state
    bonus = raw.get("trainer_bonus_pct")
    if bonus is None or (type(bonus) is int and 0 <= bonus <= 500):
        out["trainer_bonus_pct"] = bonus
    for str_key in (
        "status_label",
        "reason",
        "circuit_reason",
        "circuit_open_until",
        "operator_id",
        "operator_name",
        "step_key",
        "trainer_name",
        "time_source_detail",
        "estimated_finish_at",
        "next_wake_at",
        "coalesced_into_at",
        "coalesced_into_label",
        "deferred_until",
        "last_probe_at",
        "last_wake_at",
        "last_wake_result",
        "last_wake_error",
        "updated_at",
        "skipped_step_key",
        "next_step_label",
        "tracked_step_key",
        "tracked_operator_id",
        "tracked_started_at",
    ):
        val = raw.get(str_key)
        if isinstance(val, str):
            out[str_key] = val[:400]
    history = _prune_wake_history(raw.get("wake_history"), now=now)
    out["wake_history"] = history
    out["wakes_24h"] = count_wakes_24h(history, now=now)
    return out


def public_fast_schedule(
    mastery: Mapping[str, Any] | None, *, now: datetime | None = None
) -> dict[str, Any]:
    """Return read-only normalized fast_schedule view with live wakes_24h & master gate."""
    m = mastery if isinstance(mastery, Mapping) else {}
    fs = normalize_fast_schedule(m.get("fast_schedule"), now=now)
    if not fs["enabled"]:
        fs["status"] = "disabled"
        fs["status_label"] = "未开启"
        fs["next_wake_at"] = ""
        fs["deferred_until"] = ""
        return fs
    if m.get("enabled") is not True:
        fs["status"] = "disabled"
        fs["status_label"] = "需先开启自动专精"
        fs["reason"] = "需先开启「随日常收尾自动推进技能专精」总开关"
        fs["next_wake_at"] = ""
        fs["deferred_until"] = ""
        return fs
    return fs


# ---------------------------------------------------------------------------
# Infrast(Training) OCR probe parser
# ---------------------------------------------------------------------------


def _extract_infrast_training_events(text: str) -> list[dict[str, Any]]:
    if not isinstance(text, str) or not text:
        return []
    cleaned = ANSI_RE.sub("", text)
    starts: list[int] = []
    for marker in INFRAST_PROBE_MARKERS:
        pos = 0
        while True:
            idx = cleaned.find(marker, pos)
            if idx < 0:
                break
            start = idx + len(marker)
            starts.append(start)
            pos = start
    if not starts:
        return []
    decoder = json.JSONDecoder()
    events: list[dict[str, Any]] = []
    seen: set[int] = set()
    for start in sorted(starts):
        if start in seen:
            continue
        seen.add(start)
        # Skip whitespace before '{'
        while start < len(cleaned) and cleaned[start] in " \t":
            start += 1
        if start >= len(cleaned) or cleaned[start] != "{":
            continue
        try:
            value, _end = decoder.raw_decode(cleaned, start)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        what = str(value.get("what") or "")
        if what in (
            "InfrastTrainingTimeLeft",
            "InfrastTrainingCompleted",
            "InfrastTrainingIdle",
        ):
            events.append(value)
    return events


def parse_hms_seconds(raw_time: Any) -> int | None:
    if not isinstance(raw_time, str):
        return None
    m = TIME_HMS_RE.fullmatch(raw_time.strip())
    if not m:
        return None
    hours, minutes, seconds = int(m.group(1)), int(m.group(2)), int(m.group(3))
    total = hours * 3600 + minutes * 60 + seconds
    if total <= 0 or total > MAX_VALID_OCR_SECONDS:
        return None
    return total


def parse_infrast_training_probe(core_log: str = "", output: str = "") -> dict[str, Any]:
    """Parse Infrast(Training) callbacks from fresh asst.log first, stdout fallback."""
    events = _extract_infrast_training_events(core_log)
    source = "asst_log"
    if not events:
        events = _extract_infrast_training_events(output)
        source = "stdout" if events else "none"
    if not events:
        return {
            "state": "none",
            "remaining_seconds": None,
            "raw_time": "",
            "operator": "",
            "skill": "",
            "level": "",
            "source": "none",
            "invalid_time": False,
        }

    # Walk in reverse so the latest meaningful callback wins.
    invalid_time_seen = False
    raw_invalid_time = ""
    for event in reversed(events):
        what = str(event.get("what") or "")
        details = event.get("details") if isinstance(event.get("details"), Mapping) else {}
        if what == "InfrastTrainingTimeLeft":
            raw_time = str(details.get("time") or "").strip()
            sec = parse_hms_seconds(raw_time)
            if sec is not None:
                return {
                    "state": "time_left",
                    "remaining_seconds": sec,
                    "raw_time": raw_time,
                    "operator": str(details.get("operator") or "").strip(),
                    "skill": str(details.get("skill") or "").strip(),
                    "level": str(details.get("level") or "").strip(),
                    "source": source,
                    "invalid_time": False,
                }
            invalid_time_seen = True
            raw_invalid_time = raw_time
        elif what == "InfrastTrainingCompleted":
            return {
                "state": "completed",
                "remaining_seconds": 0,
                "raw_time": "",
                "operator": str(details.get("operator") or "").strip(),
                "skill": str(details.get("skill") or "").strip(),
                "level": str(details.get("level") or "").strip(),
                "source": source,
                "invalid_time": False,
            }
        elif what == "InfrastTrainingIdle":
            return {
                "state": "idle",
                "remaining_seconds": None,
                "raw_time": "",
                "operator": "",
                "skill": "",
                "level": "",
                "source": source,
                "invalid_time": False,
            }

    return {
        "state": "none",
        "remaining_seconds": None,
        "raw_time": raw_invalid_time,
        "operator": "",
        "skill": "",
        "level": "",
        "source": source,
        "invalid_time": invalid_time_seen,
    }


# ---------------------------------------------------------------------------
# 3-State workshop-only material pre-check (mirrors maa-cultivation-ui.js)
# ---------------------------------------------------------------------------


def _workshop_recipe_inputs(recipe: Any) -> dict[str, int] | None:
    if not isinstance(recipe, Mapping):
        return None
    station = recipe.get("station")
    if isinstance(station, Mapping):
        kind = station.get("kind")
        if kind and kind != "workshop":
            return None
    inputs = recipe.get("inputs") or recipe.get("costs")
    if not isinstance(inputs, Mapping) or not inputs:
        return None
    parsed: dict[str, int] = {}
    for k, v in inputs.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0:
            parsed[str(k)] = int(v)
    return parsed or None


def _try_acquire_workshop_qty(
    target_id: str,
    qty: int,
    pool: dict[str, int],
    recipes: Mapping[str, Any],
    depth: int = 0,
) -> bool:
    if qty <= 0:
        return True
    if depth > 12:
        return False
    if depth > 0:
        avail = int(pool.get(target_id, 0) or 0)
        if avail > 0:
            take = min(avail, qty)
            pool[target_id] = avail - take
            qty -= take
        if qty <= 0:
            return True
    recipe = recipes.get(target_id)
    inputs = _workshop_recipe_inputs(recipe)
    if not inputs:
        return False
    out_raw = recipe.get("output_count", recipe.get("count", 1))
    out_count = max(1, int(out_raw) if isinstance(out_raw, (int, float)) and not isinstance(out_raw, bool) else 1)
    batches = (qty + out_count - 1) // out_count
    surplus = batches * out_count - qty
    for in_id, in_qty in inputs.items():
        need = in_qty * batches
        if need > 0 and not _try_acquire_workshop_qty(in_id, need, pool, recipes, depth + 1):
            return False
    if surplus > 0:
        pool[target_id] = int(pool.get(target_id, 0) or 0) + surplus
    return True


def _check_single_step_materials(
    costs: Mapping[str, Any],
    inventory_items: Mapping[str, Any],
    recipes: Mapping[str, Any],
) -> str:
    pool: dict[str, int] = {}
    for k, v in (inventory_items or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and int(v) > 0:
            pool[str(k)] = int(v)
    used_craft = False
    for item_id, raw_need in costs.items():
        if isinstance(raw_need, bool) or not isinstance(raw_need, (int, float)):
            continue
        need = int(raw_need)
        if need <= 0:
            continue
        key = str(item_id)
        avail = int(pool.get(key, 0) or 0)
        take = min(avail, need)
        pool[key] = avail - take
        rem = need - take
        if rem > 0:
            temp = dict(pool)
            if _try_acquire_workshop_qty(key, rem, temp, recipes, 0):
                pool = temp
                used_craft = True
            else:
                return "insufficient"
    return "craftable" if used_craft else "ready"


def _inventory_is_fresh(inventory: Mapping[str, Any] | None, now: datetime) -> bool:
    if not isinstance(inventory, Mapping):
        return False
    if inventory.get("available") is not True:
        return False
    if str(inventory.get("last_error") or "").strip():
        return False
    scanned = _parse_iso(inventory.get("scanned_at"))
    if scanned is None:
        return False
    age = (now - scanned).total_seconds()
    return 0 <= age <= 86400


def evaluate_next_mastery_materials(
    state: Mapping[str, Any],
    catalog: Mapping[str, Any] | None,
    *,
    owned_elites: Mapping[str, int] | None = None,
    active_step: tuple[str, int, int] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate 3-state material readiness for ALL remaining eligible mastery steps
    AFTER the currently training step (same op next skill/level OR subsequent plans).

    Returns:
      {
        "state": "ready" | "craftable" | "insufficient" | "none" | "unknown",
        "next_step_label": str,
        "has_eligible_next": bool,
      }
    """
    cur_now = _utc_now(now)
    mastery = state.get("mastery") if isinstance(state, Mapping) else None
    plans = mastery.get("plans") if isinstance(mastery, Mapping) else None
    if not isinstance(plans, list):
        return {"state": "none", "next_step_label": "", "has_eligible_next": False}

    active_op, active_skill, active_level = active_step or ("", 0, 0)
    elites_map = owned_elites if isinstance(owned_elites, Mapping) else {}

    remaining_steps: list[dict[str, Any]] = []
    for plan in plans:
        if not isinstance(plan, Mapping):
            continue
        if not plan.get("enabled", True) or plan.get("completed", False):
            continue
        op_id = str(plan.get("operator_id") or "").strip()
        op_name = str(plan.get("operator_name") or op_id).strip()
        if not op_id:
            continue
        # E2 gate: skip operators confirmed below E2 when snapshot is fresh
        if elites_map and op_id in elites_map:
            cur_e = elites_map[op_id]
            if type(cur_e) is int and cur_e < 2:
                continue
        targets = plan.get("skill_mastery")
        current = plan.get("current_mastery") or [0, 0, 0]
        if not isinstance(targets, list) or len(targets) != 3:
            continue
        for idx in range(3):
            tgt = int(targets[idx]) if type(targets[idx]) is int else 0
            cur = int(current[idx]) if idx < len(current) and type(current[idx]) is int else 0
            tgt = max(0, min(3, tgt))
            cur = max(0, min(3, cur))
            start_cur = cur
            if op_id == active_op and (idx + 1) == active_skill and active_level > start_cur:
                start_cur = min(3, active_level)
            for lv in range(start_cur + 1, tgt + 1):
                remaining_steps.append(
                    {
                        "operator_id": op_id,
                        "operator_name": op_name,
                        "skill_index": idx + 1,
                        "target_level": lv,
                        "label": f"{op_name} {idx + 1}技能专{lv}",
                    }
                )

    if not remaining_steps:
        return {"state": "none", "next_step_label": "", "has_eligible_next": False}

    first_label = remaining_steps[0]["label"]
    inventory = state.get("inventory") if isinstance(state, Mapping) else None
    if not _inventory_is_fresh(inventory, cur_now):
        return {
            "state": "unknown",
            "next_step_label": first_label,
            "has_eligible_next": True,
        }

    inv_items = inventory.get("items") if isinstance(inventory, Mapping) else {}
    operators_meta = (catalog or {}).get("operators") if isinstance(catalog, Mapping) else {}
    recipes = (catalog or {}).get("recipes") if isinstance(catalog, Mapping) else {}
    if not isinstance(operators_meta, Mapping) or not isinstance(recipes, Mapping):
        return {
            "state": "unknown",
            "next_step_label": first_label,
            "has_eligible_next": True,
        }

    # MaaCore OperProgress skips ResourceInsufficient plans and advances to the next plan
    # in queue order, so wake up as long as ANY remaining eligible step is ready/craftable/unknown.
    for step in remaining_steps:
        op_meta = operators_meta.get(step["operator_id"])
        skills_meta = (
            ((op_meta.get("mastery") or {}).get("skills"))
            if isinstance(op_meta, Mapping)
            else None
        )
        sk_idx = step["skill_index"] - 1
        if not isinstance(skills_meta, list) or sk_idx >= len(skills_meta):
            return {
                "state": "unknown",
                "next_step_label": step["label"],
                "has_eligible_next": True,
            }
        sk_meta = skills_meta[sk_idx]
        costs = (
            (sk_meta.get("costs") or {}).get(str(step["target_level"]))
            if isinstance(sk_meta, Mapping)
            else None
        )
        if not isinstance(costs, Mapping) or not costs:
            return {
                "state": "unknown",
                "next_step_label": step["label"],
                "has_eligible_next": True,
            }
        verdict = _check_single_step_materials(costs, inv_items, recipes)
        if verdict in ("ready", "craftable"):
            return {
                "state": verdict,
                "next_step_label": step["label"],
                "has_eligible_next": True,
            }

    return {
        "state": "insufficient",
        "next_step_label": first_label,
        "has_eligible_next": False,
    }


# ---------------------------------------------------------------------------
# Regular run & blackout window discovery (crontab + Stage C v1/v2 + skip-next)
# ---------------------------------------------------------------------------


def _cron_weekdays(value: str) -> set[int]:
    if value == "*":
        return set(range(7))
    result: set[int] = set()
    for token in value.split(","):
        if "-" in token:
            start_s, end_s = token.split("-", 1)
            start, end = int(start_s) % 7, int(end_s) % 7
            cur = start
            while True:
                result.add(cur)
                if cur == end:
                    break
                cur = (cur + 1) % 7
        else:
            result.add(int(token) % 7)
    return result


def read_system_crontab() -> bytes:
    if os.name == "nt":
        return b""
    try:
        completed = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            timeout=5,
            check=False,
            close_fds=True,
        )
        if completed.returncode == 0:
            return completed.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return b""


def _load_stage_c_manifest(config_dir: Path) -> dict[str, Any] | None:
    path = config_dir / "infrast-schedule.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return None
    return data


def _load_skipped_daily_utc(config_dir: Path) -> datetime | None:
    try:
        import maa_schedule_control

        info = maa_schedule_control.load_skip_next_daily(config_dir)
        if info.get("active") and info.get("scheduled_for"):
            return _parse_iso(info["scheduled_for"])
    except Exception:
        pass
    return None


def collect_regular_runs(
    now: datetime,
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    crontab_raw: bytes | None = None,
    horizon_hours: int = 48,
) -> tuple[list[tuple[datetime, str]], list[tuple[datetime, datetime, str]]]:
    """Return (regular_runs, update_blackouts) over [now - 1h, now + horizon_hours].

    regular_runs: sorted list of (utc_datetime, cn_label)
    update_blackouts: sorted list of (start_utc, end_utc, label)
    """
    cfg = Path(config_dir)
    cur_utc = _utc_now(now)
    cur_cn = cur_utc.astimezone(CN_TZ)
    raw = read_system_crontab() if crontab_raw is None else crontab_raw

    manifest = _load_stage_c_manifest(cfg)
    cycle_def = (
        manifest.get("cycle")
        if isinstance(manifest, dict) and manifest.get("schema_version") == 2
        else None
    )
    v1_days = (
        manifest.get("days")
        if isinstance(manifest, dict) and manifest.get("schema_version") == 1
        else None
    )
    skipped_utc = _load_skipped_daily_utc(cfg)

    resolve_cycle_fn = None
    if isinstance(cycle_def, dict):
        try:
            import maa_infrast_schedule

            resolve_cycle_fn = maa_infrast_schedule.resolve_cycle_slot
        except Exception:
            resolve_cycle_fn = None

    cron_entries: list[tuple[int, int, set[int], bool]] = []
    update_entries: list[tuple[int, int, set[int]]] = []
    in_managed_block = False

    for line in (raw or b"").splitlines():
        stripped = line.strip()
        if stripped == b"# BEGIN MAA_WEBUI_SCHEDULE":
            in_managed_block = True
            continue
        if stripped == b"# END MAA_WEBUI_SCHEDULE":
            in_managed_block = False
            continue
        if not stripped or stripped.startswith(b"#"):
            continue
        m_daily = CRON_LINE_RE.match(line)
        if m_daily:
            minute, hour = int(m_daily.group(1)), int(m_daily.group(2))
            if 0 <= minute <= 59 and 0 <= hour <= 23:
                try:
                    wds = _cron_weekdays(m_daily.group(3).decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    wds = set()
                args_part = m_daily.group(4) or b""
                is_stage_c = in_managed_block or bool(SCHEDULED_TIME_ARG_RE.search(args_part))
                if wds:
                    cron_entries.append((hour, minute, wds, is_stage_c))
            continue
        m_upd = UPDATE_CRON_RE.match(line)
        if m_upd:
            minute, hour = int(m_upd.group(1)), int(m_upd.group(2))
            if 0 <= minute <= 59 and 0 <= hour <= 23:
                try:
                    wds = _cron_weekdays(m_upd.group(3).decode("ascii"))
                except (UnicodeDecodeError, ValueError):
                    wds = set()
                if wds:
                    update_entries.append((hour, minute, wds))

    if not cron_entries:
        all_days = set(range(7))
        for h, m in DEFAULT_DAILY_TIMES:
            cron_entries.append((h, m, all_days, False))

    window_start = cur_utc - timedelta(hours=1)
    window_end = cur_utc + timedelta(hours=horizon_hours)
    days_span = max(3, int(math.ceil(horizon_hours / 24.0)) + 2)
    weekday_keys = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

    runs_map: dict[datetime, str] = {}
    base_day = cur_cn.date() - timedelta(days=1)

    for offset in range(days_span + 1):
        day: date = base_day + timedelta(days=offset)
        cron_wd = (day.weekday() + 1) % 7
        wd_key = weekday_keys[day.weekday()]
        v1_times = set()
        if isinstance(v1_days, dict) and isinstance(v1_days.get(wd_key), list):
            for slot in v1_days[wd_key]:
                if isinstance(slot, Mapping) and isinstance(slot.get("time"), str):
                    v1_times.add(slot["time"])

        for hour, minute, wds, is_stage_c in cron_entries:
            if cron_wd not in wds:
                continue
            hhmm = f"{hour:02d}:{minute:02d}"
            if is_stage_c and isinstance(cycle_def, dict) and callable(resolve_cycle_fn):
                try:
                    resolved = resolve_cycle_fn(
                        cycle_def, day.isoformat(), hhmm, boundary_only=True
                    )
                except Exception:
                    resolved = None
                if resolved is None:
                    continue
                label = f"{hhmm} 基建排班"
            elif is_stage_c or hhmm in v1_times:
                label = f"{hhmm} 基建排班"
            else:
                label = f"{hhmm} 常规日常"

            dt_cn = datetime(day.year, day.month, day.day, hour, minute, tzinfo=CN_TZ)
            dt_utc = dt_cn.astimezone(timezone.utc)
            if not (window_start <= dt_utc <= window_end):
                continue
            if skipped_utc is not None and abs((dt_utc - skipped_utc).total_seconds()) <= 60:
                continue
            # Prefer specific Stage C label if both collide on the same timestamp
            if dt_utc not in runs_map or "基建排班" in label:
                runs_map[dt_utc] = label

        # Also add active Stage C v2 cycle boundaries or v1 slots if crontab was unavailable
        if raw == b"":
            if isinstance(cycle_def, dict) and callable(resolve_cycle_fn):
                for hhmm in cycle_def.get("trigger_times") or []:
                    if not isinstance(hhmm, str) or ":" not in hhmm:
                        continue
                    try:
                        resolved = resolve_cycle_fn(
                            cycle_def, day.isoformat(), hhmm, boundary_only=True
                        )
                    except Exception:
                        resolved = None
                    if resolved is None:
                        continue
                    h_s, m_s = hhmm.split(":", 1)
                    dt_cn = datetime(
                        day.year, day.month, day.day, int(h_s), int(m_s), tzinfo=CN_TZ
                    )
                    dt_utc = dt_cn.astimezone(timezone.utc)
                    if not (window_start <= dt_utc <= window_end):
                        continue
                    if skipped_utc is not None and abs((dt_utc - skipped_utc).total_seconds()) <= 60:
                        continue
                    runs_map[dt_utc] = f"{hhmm} 基建排班"
            elif v1_times:
                for hhmm in v1_times:
                    try:
                        h_s, m_s = hhmm.split(":", 1)
                        dt_cn = datetime(
                            day.year, day.month, day.day, int(h_s), int(m_s), tzinfo=CN_TZ
                        )
                    except ValueError:
                        continue
                    dt_utc = dt_cn.astimezone(timezone.utc)
                    if not (window_start <= dt_utc <= window_end):
                        continue
                    if skipped_utc is not None and abs((dt_utc - skipped_utc).total_seconds()) <= 60:
                        continue
                    runs_map[dt_utc] = f"{hhmm} 基建排班"

    # Build update blackout windows
    blackouts: list[tuple[datetime, datetime, str]] = []
    for offset in range(days_span + 1):
        day = base_day + timedelta(days=offset)
        cron_wd = (day.weekday() + 1) % 7
        for start_min, end_min in DEFAULT_UPDATE_WINDOWS:
            s_cn = datetime(day.year, day.month, day.day, start_min // 60, start_min % 60, tzinfo=CN_TZ)
            e_cn = datetime(day.year, day.month, day.day, end_min // 60, end_min % 60, tzinfo=CN_TZ)
            s_utc, e_utc = s_cn.astimezone(timezone.utc), e_cn.astimezone(timezone.utc)
            if e_utc >= window_start and s_utc <= window_end:
                blackouts.append((s_utc, e_utc, f"{s_cn:%H:%M}-{e_cn:%H:%M} 更新窗口"))
        for hour, minute, wds in update_entries:
            if cron_wd not in wds:
                continue
            s_cn = datetime(day.year, day.month, day.day, hour, minute, tzinfo=CN_TZ)
            e_cn = s_cn + timedelta(minutes=35)
            s_utc, e_utc = s_cn.astimezone(timezone.utc), e_cn.astimezone(timezone.utc)
            if e_utc >= window_start and s_utc <= window_end:
                blackouts.append((s_utc, e_utc, f"{s_cn:%H:%M}-{e_cn:%H:%M} 更新窗口"))

    regular_runs = sorted(runs_map.items(), key=lambda pair: pair[0])
    blackouts.sort(key=lambda item: item[0])
    return regular_runs, blackouts


def evaluate_wake_window(
    raw_wake_utc: datetime,
    *,
    now: datetime,
    coalesce_minutes: int,
    regular_runs: Sequence[tuple[datetime, str]],
    update_blackouts: Sequence[tuple[datetime, datetime, str]],
) -> dict[str, Any]:
    """Apply 05:00-05:15 reboot shift, update blackouts, and <30m coalescing."""
    cur_utc = _utc_now(now)
    candidate_utc = max(_utc_now(raw_wake_utc), cur_utc)
    shifted_for_reboot = False
    shifted_for_update = False
    update_shift_label = ""

    # 1. Reboot / self-update window 05:00-05:15 CST -> shift to 05:16 CST
    cand_cn = candidate_utc.astimezone(CN_TZ)
    minute_of_day = cand_cn.hour * 60 + cand_cn.minute
    if REBOOT_BLACKOUT_START_MIN <= minute_of_day <= REBOOT_BLACKOUT_END_MIN:
        shifted_cn = cand_cn.replace(
            hour=REBOOT_SHIFT_TARGET_MIN // 60,
            minute=REBOOT_SHIFT_TARGET_MIN % 60,
            second=0,
            microsecond=0,
        )
        candidate_utc = shifted_cn.astimezone(timezone.utc)
        shifted_for_reboot = True

    # 2. Find earliest regular run at or after candidate_utc
    next_run: tuple[datetime, str] | None = next(
        ((dt, label) for dt, label in regular_runs if dt >= candidate_utc),
        None,
    )

    # 3. Check update blackout window collision
    hit_blackout: tuple[datetime, datetime, str] | None = next(
        ((s, e, lbl) for s, e, lbl in update_blackouts if s <= candidate_utc < e),
        None,
    )
    if hit_blackout is not None:
        if next_run is not None and (next_run[0] - candidate_utc) <= timedelta(minutes=60):
            return {
                "decision": "coalesced",
                "wake_at": None,
                "coalesced_into_at": next_run[0],
                "coalesced_into_label": next_run[1],
                "shifted_for_reboot": shifted_for_reboot,
                "shifted_for_update": False,
                "reason": f"唤醒时刻落入 {hit_blackout[2]}，自动合并至 {next_run[1]}",
            }
        # Fallback if no regular run immediately follows this update window: shift past window end
        candidate_utc = hit_blackout[1] + timedelta(minutes=1)
        shifted_for_update = True
        update_shift_label = hit_blackout[2]
        next_run = next(
            ((dt, label) for dt, label in regular_runs if dt >= candidate_utc),
            None,
        )

    # 4. Check < coalesce_minutes proximity to next regular run
    if next_run is not None:
        gap = next_run[0] - candidate_utc
        if timedelta(0) <= gap < timedelta(minutes=coalesce_minutes):
            gap_min = max(0, int(gap.total_seconds() // 60))
            if shifted_for_reboot:
                prefix = "避开 05:00-05:15 重启窗口后，"
            elif shifted_for_update:
                prefix = f"避开 {update_shift_label} 后，"
            else:
                prefix = ""
            return {
                "decision": "coalesced",
                "wake_at": None,
                "coalesced_into_at": next_run[0],
                "coalesced_into_label": next_run[1],
                "shifted_for_reboot": shifted_for_reboot,
                "shifted_for_update": shifted_for_update,
                "reason": f"{prefix}距 {next_run[1]} 仅 {gap_min} 分钟（<{coalesce_minutes} 分钟），已自动合并",
            }

    if shifted_for_reboot and shifted_for_update:
        reason = f"已避开重启窗口与 {update_shift_label}，顺延至 {_fmt_cn_hm(candidate_utc)} 唤醒"
    elif shifted_for_reboot:
        reason = f"已避开 05:00-05:15 重启窗口，顺延至 {_fmt_cn_hm(candidate_utc)} 唤醒"
    elif shifted_for_update:
        reason = f"已避开 {update_shift_label}，顺延至 {_fmt_cn_hm(candidate_utc)} 唤醒"
    else:
        reason = ""
    return {
        "decision": "armed",
        "wake_at": candidate_utc,
        "coalesced_into_at": None,
        "coalesced_into_label": "",
        "shifted_for_reboot": shifted_for_reboot,
        "shifted_for_update": shifted_for_update,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# Locking (L1 scheduler lock, L2 non-blocking task lock probe)
# ---------------------------------------------------------------------------


@contextmanager
def acquire_scheduler_lock(lock_path: str | Path = DEFAULT_SCHEDULER_LOCK):
    """Acquire non-blocking L1 scheduler lock with FD_CLOEXEC safety.

    Yields True if acquired (or already held by outer flock via
    MAA_MASTERY_SCHED_FLOCKED), False if another scheduler instance holds it.
    """
    target = Path(lock_path)
    if os.environ.get("MAA_MASTERY_SCHED_FLOCKED") == str(target):
        yield True
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        handle = target.open("a+b")
        try:
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            handle.close()
    else:
        import fcntl

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(target), flags, 0o644)
        try:
            os.set_inheritable(fd, False)
        except OSError:
            pass
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)


def is_maa_task_lock_busy(task_lock_path: str | Path = DEFAULT_TASK_LOCK) -> bool:
    """Non-blocking L2 probe on /tmp/maa-task.lock; closes FD immediately."""
    target = Path(task_lock_path)
    if not target.exists():
        return False
    if os.name == "nt":
        import msvcrt

        try:
            with target.open("r+b") as handle:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    return True
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                return False
        except OSError:
            return False
    import fcntl

    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(target), flags)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Pure planning logic (operates on state dict; service/scheduler persists under L3)
# ---------------------------------------------------------------------------


def _find_active_training_context(
    state: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """Return (plan, is_busy_only) for the active training or busy plan."""
    mastery = state.get("mastery") if isinstance(state, Mapping) else {}
    plans = mastery.get("plans") if isinstance(mastery, Mapping) else []
    if not isinstance(plans, list):
        return None, False
    for plan in plans:
        if not isinstance(plan, Mapping):
            continue
        if not plan.get("enabled", True) or plan.get("completed", False):
            continue
        if (
            plan.get("status") == "training"
            and type(plan.get("training_skill")) is int
            and 1 <= plan["training_skill"] <= 3
            and type(plan.get("training_level")) is int
            and 1 <= plan["training_level"] <= 3
        ):
            return dict(plan), False
    for plan in plans:
        if not isinstance(plan, Mapping):
            continue
        if not plan.get("enabled", True) or plan.get("completed", False):
            continue
        if plan.get("status") == "busy":
            return dict(plan), True
    return None, False


def _load_owned_elites(config_dir: Path) -> dict[str, int]:
    box_path = config_dir / "operator-box.json"
    state_path = config_dir / "operator-box-state.json"
    if not box_path.is_file():
        return {}
    try:
        if state_path.is_file():
            import maa_operator_box

            status = maa_operator_box.load_scan_status(box_path, state_path)
            if not status.get("available") or status.get("stale"):
                return {}
            snap = status.get("snapshot") or {}
        else:
            snap = json.loads(box_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    elites: dict[str, int] = {}
    for op in (snap.get("own_opers") or []) if isinstance(snap, Mapping) else []:
        if not isinstance(op, Mapping):
            continue
        op_id = str(op.get("id") or "").strip()
        elite = op.get("elite")
        if op_id and type(elite) is int and elite >= 0:
            elites[op_id] = elite
    return elites


def _clear_schedule_targets(fs: dict[str, Any]) -> None:
    fs["next_wake_at"] = ""
    fs["coalesced_into_at"] = ""
    fs["coalesced_into_label"] = ""
    fs["deferred_until"] = ""


def _clear_reducetime_tracking(fs: dict[str, Any]) -> None:
    fs["tracked_step_key"] = ""
    fs["tracked_operator_id"] = ""
    fs["tracked_started_at"] = ""
    fs["tracked_level"] = 0
    fs["tracked_used_reducetime"] = False
    fs["reducetime_chain_active"] = False


def plan_fast_schedule_in_place(
    state: dict[str, Any],
    catalog: Mapping[str, Any] | None,
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    probe: Mapping[str, Any] | None = None,
    source: str = "replan",
    busy_wake: bool = False,
    clear_circuit: bool = False,
    clear_skip: bool = False,
    now: datetime | None = None,
    crontab_raw: bytes | None = None,
    owned_elites: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Recompute state['mastery']['fast_schedule'] in place (no disk I/O).

    source:
      - "replan": offline replan (settings toggle or user replan button)
      - "regular_daily": after regular daily tail / closing-scan OperProgress
      - "manual_mastery": after manual mastery run
      - "fast_wake": after scheduled fast-mastery wake-up
    """
    cfg = Path(config_dir)
    cur_utc = _utc_now(now)
    now_iso = cur_utc.isoformat()

    mastery = state.setdefault("mastery", {})
    fs = normalize_fast_schedule(mastery.get("fast_schedule"), now=cur_utc)
    mastery["fast_schedule"] = fs
    fs["updated_at"] = now_iso

    if clear_circuit or source in ("regular_daily", "manual_mastery"):
        fs["circuit_reason"] = ""
        fs["circuit_open_until"] = ""
        fs["retry_count"] = 0
        fs["busy_reschedules"] = 0
    if clear_skip:
        fs["skipped_step_key"] = ""

    # Master-switch & fast-switch gate
    if not fs["enabled"]:
        fs["status"] = "disabled"
        fs["status_label"] = "未开启"
        fs["reason"] = ""
        _clear_schedule_targets(fs)
        _clear_reducetime_tracking(fs)
        return fs

    if mastery.get("enabled") is not True:
        fs["status"] = "disabled"
        fs["status_label"] = "需先开启自动专精"
        fs["reason"] = "需先开启「随日常收尾自动推进技能专精」总开关"
        _clear_schedule_targets(fs)
        _clear_reducetime_tracking(fs)
        return fs

    elites = dict(owned_elites) if owned_elites is not None else _load_owned_elites(cfg)
    probe_dict = dict(probe) if isinstance(probe, Mapping) else None
    probe_state = str((probe_dict or {}).get("state") or "none")
    if probe_dict is not None and probe_state != "none":
        fs["last_probe_at"] = now_iso

    active_plan, is_busy_only = _find_active_training_context(state)
    plans = mastery.get("plans") or []
    enabled_plans = [p for p in plans if isinstance(p, Mapping) and p.get("enabled", True)]
    incomplete_plans = [p for p in enabled_plans if not p.get("completed", False)]

    # Case 1: No active training/busy plan
    if active_plan is None:
        fs["operator_id"] = ""
        fs["operator_name"] = ""
        fs["skill_index"] = 0
        fs["target_level"] = 0
        fs["step_key"] = ""
        fs["estimated_finish_at"] = ""
        fs["time_source"] = "none"
        fs["time_source_detail"] = ""
        fs["busy_reschedules"] = 0
        fs["retry_count"] = 0
        _clear_schedule_targets(fs)
        mat = evaluate_next_mastery_materials(
            state, catalog, owned_elites=elites, active_step=None, now=cur_utc
        )
        fs["next_step_material_state"] = mat["state"]
        fs["next_step_label"] = mat["next_step_label"]
        if enabled_plans and not incomplete_plans:
            _clear_reducetime_tracking(fs)
            fs["status"] = "completed"
            fs["status_label"] = "队列已完成"
            fs["reason"] = "所有已启用专精计划均已达成"
        elif probe_state == "completed" and mat["has_eligible_next"]:
            # Rare edge case: training completed right as probe ran; preserve tracked_* for +4m follow-up
            fs["reducetime_chain_active"] = False
            if fs["wakes_24h"] >= fs["max_wakes_24h"]:
                fs["status"] = "circuit_open"
                fs["circuit_reason"] = "daily_wake_cap"
                exp = oldest_wake_expiry_24h(fs["wake_history"], now=cur_utc)
                fs["circuit_open_until"] = _iso_utc(exp)
                fs["status_label"] = "已达 24h 唤醒上限"
                fs["reason"] = (
                    f"过去 24 小时已执行 {fs['wakes_24h']}/{fs['max_wakes_24h']} 次唤醒，待常规日常衔接"
                )
            else:
                reg_runs, blackouts = collect_regular_runs(
                    cur_utc, config_dir=cfg, crontab_raw=crontab_raw
                )
                raw_wake = cur_utc + timedelta(minutes=fs["buffer_minutes"])
                win = evaluate_wake_window(
                    raw_wake,
                    now=cur_utc,
                    coalesce_minutes=fs["coalesce_minutes"],
                    regular_runs=reg_runs,
                    update_blackouts=blackouts,
                )
                fs["time_source"] = "ocr"
                fs["time_source_detail"] = "训练室探针检测到当前训练已完成并领取"
                fs["estimated_finish_at"] = now_iso
                if win["decision"] == "coalesced":
                    fs["status"] = "coalesced"
                    fs["status_label"] = f"合并至 {win['coalesced_into_label']}"
                    fs["coalesced_into_at"] = _iso_utc(win["coalesced_into_at"])
                    fs["coalesced_into_label"] = win["coalesced_into_label"]
                    fs["reason"] = win["reason"]
                else:
                    fs["status"] = "armed"
                    fs["next_wake_at"] = _iso_utc(win["wake_at"])
                    fs["status_label"] = f"已排程 {_fmt_cn_hm(win['wake_at'])} 续训"
                    fs["reason"] = win["reason"] or f"训练已领取，准备续训 {mat['next_step_label']}"
        else:
            _clear_reducetime_tracking(fs)
            fs["status"] = "idle"
            fs["status_label"] = "等待下次训练启动"
            fs["reason"] = (
                "当前无进行中的训练，将在日常或手动启动专精后自动排程"
                if incomplete_plans
                else "当前没有待执行的专精计划"
            )
        return fs

    # Case 2: Active training (or busy) plan exists
    op_id = str(active_plan.get("operator_id") or "").strip()
    op_name = str(active_plan.get("operator_name") or op_id).strip()
    role = str(active_plan.get("role") or "").strip()
    sk_idx = int(active_plan.get("training_skill") or 0) if not is_busy_only else 0
    tgt_lvl = int(active_plan.get("training_level") or 0) if not is_busy_only else 0
    has_concrete_step = bool(
        not is_busy_only and op_id and 1 <= sk_idx <= 3 and 1 <= tgt_lvl <= 3
    )
    new_step_key = f"{op_id}:s{sk_idx}:m{tgt_lvl}" if has_concrete_step else f"{op_id}:busy"
    prev_step_key = fs.get("step_key", "")
    step_changed = bool(prev_step_key and prev_step_key != new_step_key)

    fs["operator_id"] = op_id
    fs["operator_name"] = op_name
    fs["skill_index"] = sk_idx
    fs["target_level"] = tgt_lvl
    fs["step_key"] = new_step_key

    if step_changed:
        fs["busy_reschedules"] = 0
        fs["retry_count"] = 0
        if fs.get("skipped_step_key") and fs["skipped_step_key"] != new_step_key:
            fs["skipped_step_key"] = ""

    # Track continuous >=5h reducetime chains across step transitions (never blind-guess!)
    step_est_info: dict[str, Any] | None = None
    if probe_state != "idle":
        if has_concrete_step:
            started_utc = (
                _parse_iso(active_plan.get("training_started_at"))
                or _parse_iso(active_plan.get("last_run_at"))
                or _parse_iso(active_plan.get("updated_at"))
                or cur_utc
            )
            prev_tracked_key = str(fs.get("tracked_step_key") or "")
            if prev_tracked_key != new_step_key:
                prev_tracked_op = str(fs.get("tracked_operator_id") or "")
                prev_tracked_started = _parse_iso(fs.get("tracked_started_at"))
                prev_tracked_level = int(fs.get("tracked_level") or 0)
                prev_tracked_used_rt = bool(fs.get("tracked_used_reducetime"))
                elapsed_ok = (
                    prev_tracked_started is not None
                    and (started_utc - prev_tracked_started).total_seconds()
                    >= REDUCETIME_MIN_PRIOR_SECONDS
                )
                chain_active = bool(
                    prev_tracked_key
                    and prev_tracked_op == op_id
                    and prev_tracked_level in (1, 2)
                    and tgt_lvl == prev_tracked_level + 1
                    and prev_tracked_used_rt
                    and elapsed_ok
                )
                step_est_info = estimate_training_duration_fallback(
                    role,
                    tgt_lvl,
                    config_dir=cfg,
                    resource_dir=resource_dir,
                    reducetime_chain_active=chain_active,
                )
                fs["tracked_step_key"] = new_step_key
                fs["tracked_operator_id"] = op_id
                fs["tracked_started_at"] = _iso_utc(started_utc)
                fs["tracked_level"] = tgt_lvl
                fs["tracked_used_reducetime"] = bool(step_est_info["top1_has_reducetime"])
                fs["reducetime_chain_active"] = chain_active
            elif not fs.get("tracked_started_at"):
                fs["tracked_started_at"] = _iso_utc(started_utc)
        else:
            _clear_reducetime_tracking(fs)

    # Evaluate remaining steps material forecast AFTER this training step
    active_tuple = (op_id, sk_idx, tgt_lvl) if (1 <= sk_idx <= 3 and 1 <= tgt_lvl <= 3) else None
    mat = evaluate_next_mastery_materials(
        state, catalog, owned_elites=elites, active_step=active_tuple, now=cur_utc
    )
    fs["next_step_material_state"] = mat["state"]
    fs["next_step_label"] = mat["next_step_label"]

    # Handle post-Depot probe reporting Completed or Idle even while active_plan is still
    # marked training/busy (e.g. training completed during the ~30s window between OperProgress
    # and Infrast(Training), and Infrast(Training) clicked "训练完成" to claim it).
    if probe_state == "completed":
        fs["reducetime_chain_active"] = False
        fs["busy_reschedules"] = 0
        fs["retry_count"] = 0
        fs["time_source"] = "ocr"
        fs["time_source_detail"] = "训练室探针检测到当前训练已完成并领取"
        fs["estimated_finish_at"] = now_iso
        if fs.get("skipped_step_key") in (new_step_key, "*"):
            fs["status"] = "skipped"
            fs["status_label"] = "已跳过本次唤醒"
            fs["reason"] = "已手动取消本阶段额外唤醒，将由下次常规日常接续"
            _clear_schedule_targets(fs)
            return fs
        if not mat["has_eligible_next"]:
            fs["status"] = "idle"
            _clear_schedule_targets(fs)
            if mat["state"] == "none":
                _clear_reducetime_tracking(fs)
                fs["status_label"] = "训练已领取，队列无后续步骤"
                fs["reason"] = "当前训练已由探针领取，队列已无后续专精步骤"
            else:
                fs["status_label"] = "训练已领取，后续材料不足"
                fs["reason"] = (
                    f"当前训练已由探针领取，但后续步骤（{mat['next_step_label']}）材料不足，暂不额外唤醒"
                )
            return fs
        if fs["wakes_24h"] >= fs["max_wakes_24h"]:
            fs["status"] = "circuit_open"
            fs["circuit_reason"] = "daily_wake_cap"
            exp = oldest_wake_expiry_24h(fs["wake_history"], now=cur_utc)
            fs["circuit_open_until"] = _iso_utc(exp)
            fs["status_label"] = "已达 24h 唤醒上限"
            fs["reason"] = (
                f"训练已由探针领取，但过去 24 小时已执行 {fs['wakes_24h']}/{fs['max_wakes_24h']} 次唤醒，待常规日常衔接"
            )
            _clear_schedule_targets(fs)
            return fs
        reg_runs, blackouts = collect_regular_runs(
            cur_utc, config_dir=cfg, crontab_raw=crontab_raw
        )
        raw_wake = cur_utc + timedelta(minutes=fs["buffer_minutes"])
        win = evaluate_wake_window(
            raw_wake,
            now=cur_utc,
            coalesce_minutes=fs["coalesce_minutes"],
            regular_runs=reg_runs,
            update_blackouts=blackouts,
        )
        fs["circuit_reason"] = ""
        fs["circuit_open_until"] = ""
        fs["deferred_until"] = ""
        if win["decision"] == "coalesced":
            fs["status"] = "coalesced"
            fs["next_wake_at"] = ""
            fs["coalesced_into_at"] = _iso_utc(win["coalesced_into_at"])
            fs["coalesced_into_label"] = win["coalesced_into_label"]
            fs["status_label"] = f"已合并至 {win['coalesced_into_label']}"
            fs["reason"] = win["reason"]
        else:
            wake_utc = win["wake_at"]
            fs["status"] = "armed"
            fs["next_wake_at"] = _iso_utc(wake_utc)
            fs["coalesced_into_at"] = ""
            fs["coalesced_into_label"] = ""
            fs["status_label"] = f"已排程 {_fmt_cn_hm(wake_utc)} 自动续训"
            fs["reason"] = win["reason"] or f"训练已领取，准备续训 {mat['next_step_label']}"
        return fs

    if probe_state == "idle":
        _clear_reducetime_tracking(fs)
        fs["busy_reschedules"] = 0
        fs["retry_count"] = 0
        fs["time_source"] = "ocr"
        fs["time_source_detail"] = "训练室探针确认当前无训练进行"
        fs["estimated_finish_at"] = ""
        fs["status"] = "idle"
        fs["status_label"] = "训练室已空闲，待日常同步"
        fs["reason"] = "训练室探针确认当前空闲，已取消冗余唤醒，将在下次常规日常同步进度"
        _clear_schedule_targets(fs)
        return fs

    # Safety disarm: early-wake TrainingRoomBusy clears reducetime_chain_active immediately
    reducetime_disarmed = False
    if busy_wake and fs.get("reducetime_chain_active"):
        fs["reducetime_chain_active"] = False
        reducetime_disarmed = True

    # If fast_wake woke early and hit TrainingRoomBusy, enforce busy reschedule cap
    if source == "fast_wake" and busy_wake:
        fs["busy_reschedules"] = int(fs.get("busy_reschedules", 0)) + 1
        fs["last_wake_result"] = "busy"
        if fs["busy_reschedules"] > fs["max_busy_reschedules"]:
            fs["status"] = "circuit_open"
            fs["circuit_reason"] = "busy_reschedule_cap"
            fs["circuit_open_until"] = ""
            fs["status_label"] = "熔断：连续提前唤醒"
            fs["reason"] = (
                f"同一训练阶段已连续提前唤醒 {fs['busy_reschedules']} 次（上限 {fs['max_busy_reschedules']} 次），"
                "已熔断并交由下次常规日常接续"
            )
            _clear_schedule_targets(fs)
            return fs

    # Respect user cancel/skip for the current step_key
    if fs.get("skipped_step_key") in (new_step_key, "*"):
        fs["status"] = "skipped"
        fs["status_label"] = "已跳过本次唤醒"
        fs["reason"] = "已手动取消本阶段额外唤醒，将由下次常规日常接续"
        _clear_schedule_targets(fs)
        return fs

    # Respect active non-cap circuit breaker unless cleared
    if (
        fs.get("status") == "circuit_open"
        and fs.get("circuit_reason")
        and fs.get("circuit_reason") != "daily_wake_cap"
        and not clear_circuit
        and source == "replan"
    ):
        _clear_schedule_targets(fs)
        return fs

    # Material pre-check: disarm cleanly if queue has no remaining craftable/sufficient/unknown step
    if not mat["has_eligible_next"]:
        fs["status"] = "idle"
        _clear_schedule_targets(fs)
        if mat["state"] == "none":
            fs["status_label"] = "最终阶段，无需额外唤醒"
            fs["reason"] = "当前为队列最后一步专精，完成后由常规日常自动领取"
        else:
            fs["status_label"] = "后续材料不足，暂不额外唤醒"
            fs["reason"] = (
                f"后续步骤（{mat['next_step_label']}）仓库材料与加工站合成均不足，避免无效冷启动"
            )
        # Still record estimated finish time for UI visibility if probe or formula available
        _populate_time_estimate(
            fs,
            active_plan=active_plan,
            is_busy_only=is_busy_only,
            role=role,
            tgt_lvl=tgt_lvl,
            probe_dict=probe_dict,
            busy_wake=busy_wake,
            step_changed=step_changed,
            config_dir=cfg,
            resource_dir=resource_dir,
            cur_utc=cur_utc,
            reducetime_disarmed=reducetime_disarmed,
            precomputed_est=step_est_info,
        )
        return fs

    # Enforce hard 24h wake cap
    if fs["wakes_24h"] >= fs["max_wakes_24h"]:
        fs["status"] = "circuit_open"
        fs["circuit_reason"] = "daily_wake_cap"
        exp = oldest_wake_expiry_24h(fs["wake_history"], now=cur_utc)
        fs["circuit_open_until"] = _iso_utc(exp)
        fs["status_label"] = "已达 24h 唤醒上限"
        fs["reason"] = (
            f"过去 24 小时已执行 {fs['wakes_24h']}/{fs['max_wakes_24h']} 次快速专精唤醒，已暂停额外唤醒"
        )
        _clear_schedule_targets(fs)
        return fs

    # Compute estimated finish time (OCR primary -> formula fallback -> busy backoff)
    est_finish_utc = _populate_time_estimate(
        fs,
        active_plan=active_plan,
        is_busy_only=is_busy_only,
        role=role,
        tgt_lvl=tgt_lvl,
        probe_dict=probe_dict,
        busy_wake=busy_wake,
        step_changed=step_changed,
        config_dir=cfg,
        resource_dir=resource_dir,
        cur_utc=cur_utc,
        reducetime_disarmed=reducetime_disarmed,
        precomputed_est=step_est_info,
    )

    if est_finish_utc is None:
        fs["status"] = "idle"
        fs["status_label"] = "缺少剩余时长，待日常同步"
        fs["reason"] = "训练室正忙但无已知训练起点与 OCR 计时，将在下次常规日常自动同步"
        _clear_schedule_targets(fs)
        return fs

    # For busy wake with OCR failure, _populate_time_estimate already includes the 30m backoff
    if busy_wake and fs["time_source"] == "none":
        raw_wake_utc = est_finish_utc
    else:
        raw_wake_utc = est_finish_utc + timedelta(minutes=fs["buffer_minutes"])

    reg_runs, blackouts = collect_regular_runs(
        cur_utc, config_dir=cfg, crontab_raw=crontab_raw
    )
    win = evaluate_wake_window(
        raw_wake_utc,
        now=cur_utc,
        coalesce_minutes=fs["coalesce_minutes"],
        regular_runs=reg_runs,
        update_blackouts=blackouts,
    )

    fs["circuit_reason"] = ""
    fs["circuit_open_until"] = ""
    fs["deferred_until"] = ""

    if win["decision"] == "coalesced":
        fs["status"] = "coalesced"
        fs["next_wake_at"] = ""
        fs["coalesced_into_at"] = _iso_utc(win["coalesced_into_at"])
        fs["coalesced_into_label"] = win["coalesced_into_label"]
        fs["status_label"] = f"已合并至 {win['coalesced_into_label']}"
        fs["reason"] = win["reason"]
    else:
        wake_utc = win["wake_at"]
        fs["status"] = "armed"
        fs["next_wake_at"] = _iso_utc(wake_utc)
        fs["coalesced_into_at"] = ""
        fs["coalesced_into_label"] = ""
        fs["status_label"] = f"已排程 {_fmt_cn_hm(wake_utc)} 自动续训"
        src_hint = (
            "精确计时"
            if fs["time_source"] == "ocr"
            else ("公式估算·减半" if fs.get("reducetime_chain_active") else "公式估算")
        )
        if win["reason"]:
            fs["reason"] = f"{win['reason']}（{src_hint}，续训 {mat['next_step_label']}）"
        else:
            fs["reason"] = f"预计 {_fmt_cn_hm(est_finish_utc)} 完成（{src_hint}），+{fs['buffer_minutes']}m 缓冲后续训 {mat['next_step_label']}"

    return fs


def _populate_time_estimate(
    fs: dict[str, Any],
    *,
    active_plan: Mapping[str, Any],
    is_busy_only: bool,
    role: str,
    tgt_lvl: int,
    probe_dict: Mapping[str, Any] | None,
    busy_wake: bool,
    step_changed: bool,
    config_dir: Path,
    resource_dir: str | Path,
    cur_utc: datetime,
    reducetime_disarmed: bool = False,
    precomputed_est: Mapping[str, Any] | None = None,
) -> datetime | None:
    """Populate time_source / estimated_finish_at / trainer metadata and return finish UTC."""
    probe_state = str((probe_dict or {}).get("state") or "none")

    def _get_est_info() -> dict[str, Any]:
        want_chain = bool(fs.get("reducetime_chain_active"))
        want_mult = 0.5 if want_chain else 1.0
        if (
            precomputed_est is not None
            and not reducetime_disarmed
            and precomputed_est.get("time_multiplier") == want_mult
        ):
            return dict(precomputed_est)
        return estimate_training_duration_fallback(
            role,
            tgt_lvl,
            config_dir=config_dir,
            resource_dir=resource_dir,
            reducetime_chain_active=want_chain,
        )

    # 1. Exact OCR from Infrast(Training) — OCR ALWAYS wins
    if probe_state == "time_left" and isinstance(probe_dict.get("remaining_seconds"), int):
        rem_sec = int(probe_dict["remaining_seconds"])
        if fs.get("reducetime_chain_active") and tgt_lvl in BASE_MASTERY_DURATION_SEC:
            started_utc = (
                _parse_iso(active_plan.get("training_started_at"))
                or _parse_iso(fs.get("tracked_started_at"))
            )
            implied_total_sec = float(rem_sec)
            if started_utc is not None:
                implied_total_sec = max(
                    implied_total_sec,
                    rem_sec + max(0.0, (cur_utc - started_utc).total_seconds()),
                )
            if implied_total_sec > int(BASE_MASTERY_DURATION_SEC[tgt_lvl] * 0.5) + 300:
                fs["reducetime_chain_active"] = False
        est_finish = cur_utc + timedelta(seconds=rem_sec)
        fs["time_source"] = "ocr"
        raw_t = str(probe_dict.get("raw_time") or "")
        fs["time_source_detail"] = f"训练室 OCR 精确剩余 {raw_t}"
        fs["estimated_finish_at"] = _iso_utc(est_finish)
        if role and 1 <= tgt_lvl <= 3:
            est_info = _get_est_info()
            if step_changed or est_info["trainer_name"] or not fs.get("trainer_name"):
                fs["trainer_name"] = est_info["trainer_name"]
                fs["trainer_bonus_pct"] = est_info["trainer_bonus_pct"]
        return est_finish

    # 2. TrainingRoomBusy during fast_wake with OCR missing/invalid
    if busy_wake:
        if reducetime_disarmed and not is_busy_only and tgt_lvl in (1, 2, 3):
            est_info = _get_est_info()
            started_utc = (
                _parse_iso(active_plan.get("training_started_at"))
                or _parse_iso(active_plan.get("last_run_at"))
                or _parse_iso(active_plan.get("updated_at"))
                or cur_utc
            )
            formula_finish = started_utc + timedelta(seconds=int(est_info["duration_seconds"]))
            if formula_finish > cur_utc + timedelta(minutes=BUSY_OCR_FAIL_BACKOFF_MINUTES):
                fs["time_source"] = "formula"
                fs["time_source_detail"] = f"早醒已取消减半假设 · {est_info['detail']}"
                fs["trainer_name"] = est_info["trainer_name"]
                fs["trainer_bonus_pct"] = est_info["trainer_bonus_pct"]
                fs["estimated_finish_at"] = _iso_utc(formula_finish)
                return formula_finish
        est_finish = cur_utc + timedelta(minutes=BUSY_OCR_FAIL_BACKOFF_MINUTES)
        fs["time_source"] = "none"
        if reducetime_disarmed:
            fs["time_source_detail"] = (
                f"早醒已取消减半假设且未读到 OCR 计时，保守退避 {BUSY_OCR_FAIL_BACKOFF_MINUTES} 分钟"
            )
        else:
            fs["time_source_detail"] = (
                f"训练室仍忙且未读到 OCR 计时，保守退避 {BUSY_OCR_FAIL_BACKOFF_MINUTES} 分钟"
            )
        fs["estimated_finish_at"] = _iso_utc(est_finish)
        return est_finish

    # 3. Preserve an existing OCR estimate for the same step_key if probe didn't return fresh OCR
    if (
        not step_changed
        and fs.get("time_source") == "ocr"
        and fs.get("estimated_finish_at")
    ):
        existing_est = _parse_iso(fs["estimated_finish_at"])
        if existing_est is not None:
            if role and 1 <= tgt_lvl <= 3:
                est_info = _get_est_info()
                if est_info["trainer_name"]:
                    fs["trainer_name"] = est_info["trainer_name"]
                    fs["trainer_bonus_pct"] = est_info["trainer_bonus_pct"]
            return existing_est

    # 4. Formula fallback (requires known training level)
    if is_busy_only or tgt_lvl not in (1, 2, 3):
        fs["time_source"] = "none"
        fs["time_source_detail"] = ""
        fs["estimated_finish_at"] = ""
        fs["trainer_name"] = ""
        fs["trainer_bonus_pct"] = None
        return None

    est_info = _get_est_info()
    started_utc = (
        _parse_iso(active_plan.get("training_started_at"))
        or _parse_iso(active_plan.get("last_run_at"))
        or _parse_iso(active_plan.get("updated_at"))
        or cur_utc
    )
    est_finish = started_utc + timedelta(seconds=int(est_info["duration_seconds"]))
    fs["time_source"] = "formula"
    fs["time_source_detail"] = est_info["detail"]
    fs["trainer_name"] = est_info["trainer_name"]
    fs["trainer_bonus_pct"] = est_info["trainer_bonus_pct"]
    fs["estimated_finish_at"] = _iso_utc(est_finish)
    return est_finish


# ---------------------------------------------------------------------------
# Stateful service-integrated entrypoints (always use service._state_lock L3)
# ---------------------------------------------------------------------------


def _load_service():
    import maa_cultivation_service

    return maa_cultivation_service


def _write_state(svc: Any, config_dir: str | Path, state: dict[str, Any]) -> None:
    state["revision"] = int(state.get("revision", 0) or 0) + 1
    svc._write(str(config_dir), state)


def replan_after_oper_progress(
    config_dir: str | Path,
    catalog_path: str | Path,
    *,
    probe: Mapping[str, Any] | None = None,
    source: str = "regular_daily",
    busy_wake: bool = False,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    now: datetime | None = None,
    crontab_raw: bytes | None = None,
    sender: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Recompute and persist mastery.fast_schedule under L3 state lock."""
    svc = _load_service()
    catalog = svc.load_catalog(str(catalog_path))
    cur_utc = _utc_now(now)
    effective_crontab = read_system_crontab() if crontab_raw is None else crontab_raw
    circuit_alert: tuple[str, str] | None = None

    with svc._state_lock(str(config_dir)):
        state = svc.load_state(str(config_dir))
        prev_status = ((state.get("mastery") or {}).get("fast_schedule") or {}).get("status", "")
        fs = plan_fast_schedule_in_place(
            state,
            catalog,
            config_dir=config_dir,
            resource_dir=resource_dir,
            probe=probe,
            source=source,
            busy_wake=busy_wake,
            now=cur_utc,
            crontab_raw=effective_crontab,
        )
        if source == "fast_wake" and not busy_wake:
            fs["last_wake_result"] = "ok"
            fs["last_wake_error"] = ""
        if fs["status"] == "circuit_open" and prev_status != "circuit_open":
            circuit_alert = _build_circuit_alert(state, fs, cur_utc)
        _write_state(svc, config_dir, state)

    if circuit_alert is not None:
        _deliver_deduped_alert(config_dir, circuit_alert[0], circuit_alert[1], sender=sender)
    return fs


def cancel_fast_schedule_in_place(
    state: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    cur_utc = _utc_now(now)
    mastery = state.setdefault("mastery", {})
    fs = normalize_fast_schedule(mastery.get("fast_schedule"), now=cur_utc)
    mastery["fast_schedule"] = fs
    active_plan, is_busy_only = _find_active_training_context(state)
    if active_plan is not None:
        op_id = str(active_plan.get("operator_id") or "").strip()
        sk = int(active_plan.get("training_skill") or 0) if not is_busy_only else 0
        lv = int(active_plan.get("training_level") or 0) if not is_busy_only else 0
        step_key = (
            f"{op_id}:s{sk}:m{lv}"
            if (op_id and 1 <= sk <= 3 and 1 <= lv <= 3)
            else f"{op_id}:busy"
        )
        fs["step_key"] = step_key
    fs["skipped_step_key"] = fs.get("step_key") or "*"
    fs["status"] = "skipped"
    fs["status_label"] = "已跳过本次唤醒"
    fs["reason"] = "已手动取消本阶段额外唤醒，将由下次常规日常接续"
    fs["updated_at"] = cur_utc.isoformat()
    _clear_schedule_targets(fs)
    return fs


# ---------------------------------------------------------------------------
# Telegram circuit-breaker alert dedup helpers
# ---------------------------------------------------------------------------


def _circuit_alert_key(reason: str, step_key: str, day_str: str) -> str:
    payload = json.dumps(
        {"kind": "fast_mastery_circuit", "reason": reason, "step_key": step_key, "day": day_str},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_circuit_alert(
    state: Mapping[str, Any], fs: Mapping[str, Any], cur_utc: datetime
) -> tuple[str, str] | None:
    reason = str(fs.get("circuit_reason") or "").strip()
    if not reason:
        return None
    day_str = cur_utc.astimezone(CN_TZ).strftime("%Y-%m-%d")
    key = _circuit_alert_key(reason, str(fs.get("step_key") or ""), day_str)
    if key in (state.get("notifications") or {}):
        return None
    op_name = str(fs.get("operator_name") or "当前专精")
    sk = int(fs.get("skill_index") or 0)
    lv = int(fs.get("target_level") or 0)
    step_desc = f"{op_name} {sk}技能专{lv}" if sk and lv else op_name
    text = (
        f"[MAA] 快速专精已触发熔断保护\n"
        f"阶段：{step_desc}\n"
        f"状态：{fs.get('status_label') or '已熔断'}\n"
        f"说明：{fs.get('reason') or reason}\n"
        f"恢复：将在下次常规日常后自动恢复，也可在 WebUI 手动重新排程。"
    )
    return key, text


def _default_tg_sender(text: str, *, config_dir: str | Path) -> bool:
    try:
        import maa_cultivation_runtime

        return bool(
            maa_cultivation_runtime.telegram_sender(
                text, config_dir=Path(config_dir), script_dir=SCRIPT_DIR
            )
        )
    except Exception:
        return False


def _deliver_deduped_alert(
    config_dir: str | Path,
    key: str,
    text: str,
    *,
    sender: Callable[[str], bool] | None = None,
) -> bool:
    send_fn = sender or (lambda msg: _default_tg_sender(msg, config_dir=config_dir))
    try:
        delivered = bool(send_fn(text))
    except Exception:
        delivered = False
    if delivered:
        try:
            _load_service().mark_notified(str(config_dir), key)
        except Exception:
            pass
    return delivered


# ---------------------------------------------------------------------------
# Startup health / failure inspection
# ---------------------------------------------------------------------------


def _read_startup_health_env(path: str | Path = DEFAULT_STARTUP_HEALTH_FILE) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip()
    except OSError:
        pass
    return result


def _output_has_maintenance(text: str, startup_health: Mapping[str, str]) -> bool:
    if "SERVER_MAINTENANCE" in str(startup_health.get("reason") or ""):
        return True
    if "SERVER_MAINTENANCE" in str(startup_health.get("failure_reason") or ""):
        return True
    cleaned = text or ""
    return any(
        marker in cleaned
        for marker in (
            "SERVER_MAINTENANCE",
            "服务器停机维护公告",
            "开启服务器停机维护",
            "维护期间玩家将无法登录游戏",
        )
    )


def _record_lock_deferred_in_place(
    state: dict[str, Any],
    *,
    config_dir: Path,
    cur_utc: datetime,
    crontab_raw: bytes | None = None,
) -> dict[str, Any]:
    mastery = state.setdefault("mastery", {})
    fs = normalize_fast_schedule(mastery.get("fast_schedule"), now=cur_utc)
    mastery["fast_schedule"] = fs
    fs["retry_count"] = int(fs.get("retry_count", 0)) + 1
    fs["last_wake_result"] = "lock_busy"
    fs["updated_at"] = cur_utc.isoformat()

    if fs["retry_count"] <= fs["max_retries"]:
        retry_at = cur_utc + timedelta(minutes=LOCK_BACKOFF_MINUTES)
        reg_runs, blackouts = collect_regular_runs(
            cur_utc, config_dir=config_dir, crontab_raw=crontab_raw
        )
        win = evaluate_wake_window(
            retry_at,
            now=cur_utc,
            coalesce_minutes=fs["coalesce_minutes"],
            regular_runs=reg_runs,
            update_blackouts=blackouts,
        )
        if win["decision"] == "coalesced":
            fs["status"] = "coalesced"
            fs["next_wake_at"] = ""
            fs["deferred_until"] = ""
            fs["coalesced_into_at"] = _iso_utc(win["coalesced_into_at"])
            fs["coalesced_into_label"] = win["coalesced_into_label"]
            fs["status_label"] = f"已合并至 {win['coalesced_into_label']}"
            fs["reason"] = f"任务锁忙退避后{win['reason']}"
        else:
            deferred = win["wake_at"]
            fs["status"] = "lock_deferred"
            fs["deferred_until"] = _iso_utc(deferred)
            fs["status_label"] = f"等待任务锁 ({fs['retry_count']}/{fs['max_retries']})"
            fs["reason"] = f"当前有其他 MAA 任务运行，已延后至 {_fmt_cn_hm(deferred)} 重试"
    else:
        reg_runs, _blackouts = collect_regular_runs(
            cur_utc, config_dir=config_dir, crontab_raw=crontab_raw
        )
        next_run = next(((dt, lbl) for dt, lbl in reg_runs if dt >= cur_utc), None)
        _clear_schedule_targets(fs)
        if next_run is not None:
            fs["status"] = "coalesced"
            fs["coalesced_into_at"] = _iso_utc(next_run[0])
            fs["coalesced_into_label"] = next_run[1]
            fs["status_label"] = f"锁忙超限，合并至 {next_run[1]}"
            fs["reason"] = (
                f"任务锁连续占用 {fs['retry_count']} 次，已顺延至 {next_run[1]} 自动接续"
            )
        else:
            fs["status"] = "idle"
            fs["status_label"] = "任务锁忙，已顺延日常"
            fs["reason"] = f"任务锁连续占用 {fs['retry_count']} 次，待下次常规日常接续"
    return fs


# ---------------------------------------------------------------------------
# Subprocess dispatch & cron tick()
# ---------------------------------------------------------------------------


def _wait_pgid_gone(
    pgid: int, deadline: float, *, poll_interval: float = 0.2
) -> bool:
    """Poll os.killpg(pgid, 0) until PGID disappears (ProcessLookupError) or deadline expires."""
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval, remaining))


def _terminate_dispatch_process_group(
    proc: subprocess.Popen[str],
    *,
    grace_timeout: float = 10.0,
    poll_interval: float = 0.2,
) -> None:
    if os.name == "posix":
        deadline = time.monotonic() + max(0.0, float(grace_timeout))
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        reaped = False
        try:
            proc.wait(timeout=grace_timeout)
            reaped = True
        except subprocess.TimeoutExpired:
            pass
        if reaped and _wait_pgid_gone(proc.pid, deadline, poll_interval=poll_interval):
            return
        try:
            os.killpg(proc.pid, getattr(signal, "SIGKILL", 9))
        except ProcessLookupError:
            pass
        if not reaped:
            proc.wait()
        return

    try:
        proc.terminate()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=grace_timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    proc.wait()


def _default_dispatch_runner(
    runner_script: Path, config_dir: Path
) -> tuple[int, str]:
    env = dict(os.environ)
    env["MAA_SUPPRESS_RUNNER_TG"] = "1"
    env["MAA_MASTERY_FAST_WAKE"] = "1"
    env.setdefault("MAA_IS_CRON_RUN", "1")
    env.setdefault("MAA_HOME", str(SCRIPT_DIR))
    env["MAA_CONFIG_DIR"] = str(config_dir)
    env.pop("MAA_MASTERY_SCHED_FLOCKED", None)
    proc = subprocess.Popen(
        [str(runner_script), MASTERY_FAST_TASK_NAME, "--debug"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        close_fds=True,
        **({"start_new_session": True} if os.name == "posix" else {}),
    )
    try:
        combined, _ = proc.communicate(timeout=DEFAULT_DISPATCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            _terminate_dispatch_process_group(proc, grace_timeout=10.0)
        finally:
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        raise
    return int(proc.returncode), combined or ""


def tick(
    *,
    config_dir: str | Path = DEFAULT_CONFIG_DIR,
    catalog_path: str | Path = DEFAULT_CATALOG_PATH,
    resource_dir: str | Path = DEFAULT_RESOURCE_DIR,
    runner_script: str | Path = DEFAULT_RUNNER_SCRIPT,
    scheduler_lock_path: str | Path = DEFAULT_SCHEDULER_LOCK,
    task_lock_path: str | Path = DEFAULT_TASK_LOCK,
    startup_health_path: str | Path = DEFAULT_STARTUP_HEALTH_FILE,
    dry_run: bool = False,
    now: datetime | None = None,
    crontab_raw: bytes | None = None,
    dispatch_fn: Callable[[Path, Path], tuple[int, str]] | None = None,
    task_lock_probe_fn: Callable[[str | Path], bool] | None = None,
    sender: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Single non-blocking scheduler tick invoked every 5 minutes by /etc/cron.d."""
    cfg = Path(config_dir)
    cat_path = Path(catalog_path)
    cur_utc = _utc_now(now)
    probe_task_lock = task_lock_probe_fn or is_maa_task_lock_busy

    with acquire_scheduler_lock(scheduler_lock_path) as acquired:
        if not acquired:
            return {"action": "scheduler_lock_busy", "exit_code": 0}

        state_file = cfg / "cultivation" / "state.json"
        if not state_file.is_file():
            return {"action": "no_state", "exit_code": 0}

        svc = _load_service()
        catalog = svc.load_catalog(str(cat_path))
        effective_crontab = read_system_crontab() if crontab_raw is None else crontab_raw
        should_dispatch = False
        dispatched_ts = cur_utc.isoformat()
        circuit_alert: tuple[str, str] | None = None
        early_result: dict[str, Any] | None = None

        with svc._state_lock(str(cfg)):
            state = svc.load_state(str(cfg))
            mastery = state.setdefault("mastery", {})
            fs = normalize_fast_schedule(mastery.get("fast_schedule"), now=cur_utc)
            mastery["fast_schedule"] = fs

            if not fs["enabled"] or mastery.get("enabled") is not True:
                return {"action": "disabled", "exit_code": 0}

            # Crash / reboot mid-run recovery
            if fs["status"] == "running":
                if probe_task_lock(task_lock_path):
                    return {"action": "already_running", "exit_code": 0}
                sh = _read_startup_health_env(startup_health_path)
                if sh.get("status") == "failed" and sh.get("task") == MASTERY_FAST_TASK_NAME:
                    fs["status"] = "circuit_open"
                    fs["circuit_reason"] = (
                        "server_maintenance"
                        if _output_has_maintenance("", sh)
                        else "startup_failed"
                    )
                    fs["status_label"] = "熔断：上次唤醒启动失败"
                    fs["reason"] = "上次快速专精唤醒启动异常中止，已暂停额外唤醒，待常规日常恢复"
                    fs["last_wake_result"] = "startup_failed"
                    fs["updated_at"] = cur_utc.isoformat()
                    _clear_schedule_targets(fs)
                    circuit_alert = _build_circuit_alert(state, fs, cur_utc)
                    _write_state(svc, cfg, state)
                    early_result = {"action": "recovered_startup_failed", "exit_code": 0}
                else:
                    plan_fast_schedule_in_place(
                        state,
                        catalog,
                        config_dir=cfg,
                        resource_dir=resource_dir,
                        source="replan",
                        now=cur_utc,
                        crontab_raw=effective_crontab,
                    )
                    fs = mastery["fast_schedule"]
                    if not fs["reason"]:
                        fs["reason"] = "检测到上次唤醒中断，已自动重新排程"
                    _write_state(svc, cfg, state)
                    early_result = {"action": "recovered_running", "status": fs["status"], "exit_code": 0}

            elif fs["status"] == "circuit_open":
                if fs.get("circuit_reason") == "daily_wake_cap":
                    exp = _parse_iso(fs.get("circuit_open_until"))
                    if exp is None or cur_utc >= exp:
                        plan_fast_schedule_in_place(
                            state,
                            catalog,
                            config_dir=cfg,
                            resource_dir=resource_dir,
                            source="replan",
                            clear_circuit=True,
                            now=cur_utc,
                            crontab_raw=effective_crontab,
                        )
                        _write_state(svc, cfg, state)
                        early_result = {
                            "action": "cap_window_reset",
                            "status": mastery["fast_schedule"]["status"],
                            "exit_code": 0,
                        }
                    else:
                        return {"action": "circuit_open", "reason": "daily_wake_cap", "exit_code": 0}
                else:
                    return {
                        "action": "circuit_open",
                        "reason": fs.get("circuit_reason") or "circuit_open",
                        "exit_code": 0,
                    }

            elif fs["status"] == "coalesced":
                # If the coalesced regular run passed > 60m ago without advancing training, replan!
                coal_dt = _parse_iso(fs.get("coalesced_into_at"))
                if coal_dt is not None and cur_utc > coal_dt + timedelta(minutes=60):
                    plan_fast_schedule_in_place(
                        state,
                        catalog,
                        config_dir=cfg,
                        resource_dir=resource_dir,
                        source="replan",
                        now=cur_utc,
                        crontab_raw=effective_crontab,
                    )
                    _write_state(svc, cfg, state)
                    early_result = {
                        "action": "replanned_stale_coalesced",
                        "status": mastery["fast_schedule"]["status"],
                        "exit_code": 0,
                    }
                else:
                    return {"action": "coalesced", "exit_code": 0}

            if early_result is None:
                if fs["status"] not in ("armed", "lock_deferred"):
                    return {"action": "not_due", "status": fs["status"], "exit_code": 0}

                due_raw = fs["deferred_until"] if fs["status"] == "lock_deferred" else fs["next_wake_at"]
                due_utc = _parse_iso(due_raw)
                if due_utc is None or cur_utc < due_utc:
                    return {"action": "not_due", "status": fs["status"], "exit_code": 0}

                # Re-verify 24h wake cap right before dispatch
                if fs["wakes_24h"] >= fs["max_wakes_24h"]:
                    fs["status"] = "circuit_open"
                    fs["circuit_reason"] = "daily_wake_cap"
                    fs["circuit_open_until"] = _iso_utc(
                        oldest_wake_expiry_24h(fs["wake_history"], now=cur_utc)
                    )
                    fs["status_label"] = "已达 24h 唤醒上限"
                    fs["reason"] = (
                        f"过去 24 小时已执行 {fs['wakes_24h']}/{fs['max_wakes_24h']} 次唤醒，已熔断"
                    )
                    fs["updated_at"] = cur_utc.isoformat()
                    _clear_schedule_targets(fs)
                    circuit_alert = _build_circuit_alert(state, fs, cur_utc)
                    _write_state(svc, cfg, state)
                    early_result = {"action": "circuit_open_cap", "exit_code": 0}
                else:
                    # Re-verify <30m coalescing & blackout windows right before dispatch!
                    reg_runs, blackouts = collect_regular_runs(
                        cur_utc, config_dir=cfg, crontab_raw=effective_crontab
                    )
                    win = evaluate_wake_window(
                        cur_utc,
                        now=cur_utc,
                        coalesce_minutes=fs["coalesce_minutes"],
                        regular_runs=reg_runs,
                        update_blackouts=blackouts,
                    )
                    if win["decision"] == "coalesced":
                        fs["status"] = "coalesced"
                        fs["next_wake_at"] = ""
                        fs["deferred_until"] = ""
                        fs["coalesced_into_at"] = _iso_utc(win["coalesced_into_at"])
                        fs["coalesced_into_label"] = win["coalesced_into_label"]
                        fs["status_label"] = f"已合并至 {win['coalesced_into_label']}"
                        fs["reason"] = win["reason"]
                        fs["updated_at"] = cur_utc.isoformat()
                        _write_state(svc, cfg, state)
                        early_result = {"action": "coalesced_at_tick", "exit_code": 0}
                    elif win["wake_at"] is not None and win["wake_at"] > cur_utc:
                        fs["status"] = "armed"
                        fs["next_wake_at"] = _iso_utc(win["wake_at"])
                        fs["deferred_until"] = ""
                        fs["status_label"] = f"已顺延至 {_fmt_cn_hm(win['wake_at'])} 唤醒"
                        fs["reason"] = win["reason"]
                        fs["updated_at"] = cur_utc.isoformat()
                        _write_state(svc, cfg, state)
                        early_result = {
                            "action": (
                                "shifted_reboot_window"
                                if win.get("shifted_for_reboot")
                                else "shifted_blackout_window"
                            ),
                            "exit_code": 0,
                        }
                    else:
                        # Re-verify remaining materials before cold-starting game
                        active_plan, is_busy_only = _find_active_training_context(state)
                        active_tuple = None
                        if active_plan is not None and not is_busy_only:
                            active_tuple = (
                                str(active_plan.get("operator_id") or ""),
                                int(active_plan.get("training_skill") or 0),
                                int(active_plan.get("training_level") or 0),
                            )
                        elites = _load_owned_elites(cfg)
                        mat = evaluate_next_mastery_materials(
                            state, catalog, owned_elites=elites, active_step=active_tuple, now=cur_utc
                        )
                        fs["next_step_material_state"] = mat["state"]
                        fs["next_step_label"] = mat["next_step_label"]
                        if not mat["has_eligible_next"]:
                            fs["status"] = "idle"
                            fs["status_label"] = (
                                "最终阶段，无需额外唤醒"
                                if mat["state"] == "none"
                                else "后续材料不足，已取消唤醒"
                            )
                            fs["reason"] = (
                                "队列已无后续专精步骤，待常规日常自动领取"
                                if mat["state"] == "none"
                                else f"后续步骤（{mat['next_step_label']}）材料不足，取消额外唤醒"
                            )
                            fs["updated_at"] = cur_utc.isoformat()
                            _clear_schedule_targets(fs)
                            _write_state(svc, cfg, state)
                            early_result = {"action": "disarmed_no_materials", "exit_code": 0}
                        elif dry_run:
                            early_result = {"action": "dry_run_due", "exit_code": 0}
                        elif probe_task_lock(task_lock_path):
                            _record_lock_deferred_in_place(
                                state, config_dir=cfg, cur_utc=cur_utc, crontab_raw=effective_crontab
                            )
                            _write_state(svc, cfg, state)
                            early_result = {
                                "action": "lock_deferred",
                                "retry_count": mastery["fast_schedule"]["retry_count"],
                                "exit_code": 0,
                            }
                        else:
                            # Claim running state & release L3 BEFORE subprocess execution
                            fs["status"] = "running"
                            fs["status_label"] = "正在执行快速专精唤醒"
                            fs["reason"] = ""
                            fs["deferred_until"] = ""
                            fs["last_wake_at"] = dispatched_ts
                            fs["updated_at"] = dispatched_ts
                            history = list(fs.get("wake_history") or [])
                            history.append(dispatched_ts)
                            fs["wake_history"] = _prune_wake_history(history, now=cur_utc)
                            fs["wakes_24h"] = count_wakes_24h(fs["wake_history"], now=cur_utc)
                            _write_state(svc, cfg, state)
                            should_dispatch = True

        if circuit_alert is not None:
            _deliver_deduped_alert(cfg, circuit_alert[0], circuit_alert[1], sender=sender)
        if early_result is not None or not should_dispatch:
            return early_result or {"action": "noop", "exit_code": 0}

        # Execute runner outside L3 lock (holding L1 only)
        runner = dispatch_fn or _default_dispatch_runner
        try:
            ec, output = runner(Path(runner_script), cfg)
        except subprocess.TimeoutExpired:
            ec, output = 124, "fast_mastery_timeout"
        except Exception as err:
            ec, output = 1, f"dispatch_error:{type(err).__name__}"

        after_utc = _utc_now(now) if now is not None else _utc_now()
        post_alert: tuple[str, str] | None = None

        with svc._state_lock(str(cfg)):
            state = svc.load_state(str(cfg))
            mastery = state.setdefault("mastery", {})
            fs = normalize_fast_schedule(mastery.get("fast_schedule"), now=after_utc)
            mastery["fast_schedule"] = fs

            if ec == LOCK_BUSY_EXIT:
                # L2 race lost: roll back wake_history entry and defer cleanly
                hist = list(fs.get("wake_history") or [])
                if dispatched_ts in hist:
                    hist.remove(dispatched_ts)
                fs["wake_history"] = _prune_wake_history(hist, now=after_utc)
                fs["wakes_24h"] = count_wakes_24h(fs["wake_history"], now=after_utc)
                _record_lock_deferred_in_place(
                    state, config_dir=cfg, cur_utc=after_utc, crontab_raw=effective_crontab
                )
                _write_state(svc, cfg, state)
                return {
                    "action": "lock_deferred",
                    "exit_code": LOCK_BUSY_EXIT,
                    "retry_count": mastery["fast_schedule"]["retry_count"],
                }

            if ec == 0:
                # execute-mastery-fast already replanned; guard against stuck "running"
                if fs["status"] == "running":
                    plan_fast_schedule_in_place(
                        state,
                        catalog,
                        config_dir=cfg,
                        resource_dir=resource_dir,
                        source="fast_wake",
                        now=after_utc,
                        crontab_raw=effective_crontab,
                    )
                    fs = mastery["fast_schedule"]
                    fs["last_wake_result"] = fs.get("last_wake_result") or "ok"
                    fs["last_wake_error"] = ""
                    _write_state(svc, cfg, state)
                return {
                    "action": "dispatched",
                    "exit_code": 0,
                    "status": mastery["fast_schedule"]["status"],
                }

            # Non-zero exit: trip circuit breaker & defer to next regular daily run
            sh = _read_startup_health_env(startup_health_path)
            is_maint = _output_has_maintenance(output, sh)
            if is_maint:
                c_reason = "server_maintenance"
                c_label = "熔断：服务器停机维护"
                c_msg = "检测到官方停机维护，已暂停额外唤醒，待常规日常恢复"
                wake_res = "maintenance"
            elif ec == EXIT_STARTUP_FAILED:
                c_reason = "startup_failed"
                c_label = "熔断：StartUp 启动失败"
                c_msg = "快速专精唤醒 StartUp 失败（exit=91），已熔断，待下次常规日常恢复"
                wake_res = "startup_failed"
            else:
                c_reason = f"wake_failed_exit_{ec}"
                c_label = f"熔断：唤醒异常 (exit={ec})"
                c_msg = f"快速专精唤醒异常退出（exit={ec}），已暂停额外唤醒，待下次常规日常恢复"
                wake_res = "failed"

            fs["status"] = "circuit_open"
            fs["circuit_reason"] = c_reason
            fs["circuit_open_until"] = ""
            fs["status_label"] = c_label
            fs["reason"] = c_msg
            fs["last_wake_result"] = wake_res
            fs["last_wake_error"] = f"exit={ec}"
            fs["updated_at"] = after_utc.isoformat()
            _clear_schedule_targets(fs)
            post_alert = _build_circuit_alert(state, fs, after_utc)
            _write_state(svc, cfg, state)

        if post_alert is not None:
            _deliver_deduped_alert(cfg, post_alert[0], post_alert[1], sender=sender)

        return {
            "action": "circuit_tripped",
            "exit_code": ec,
            "circuit_reason": c_reason,
        }


def format_tg_fast_schedule_line(fast_schedule: Mapping[str, Any] | None) -> str:
    """One compact summary line for Telegram notifications when fast schedule is active."""
    if not isinstance(fast_schedule, Mapping):
        return ""
    if not fast_schedule.get("enabled"):
        return ""
    status = str(fast_schedule.get("status") or "")
    if status == "armed":
        wake_dt = _parse_iso(fast_schedule.get("next_wake_at"))
        if wake_dt is not None:
            src = (
                "精确计时"
                if fast_schedule.get("time_source") == "ocr"
                else ("公式估算·减半" if fast_schedule.get("reducetime_chain_active") else "公式估算")
            )
            return f"快速专精: 下次预计 {_fmt_cn_mdhm(wake_dt)} 自动续训（{src}）"
    if status == "coalesced":
        lbl = str(fast_schedule.get("coalesced_into_label") or "").strip()
        if lbl:
            return f"快速专精: 已合并至 {lbl}"
    if status == "circuit_open":
        lbl = str(fast_schedule.get("status_label") or "已熔断")
        return f"快速专精: {lbl}（待下次常规日常恢复）"
    return ""
