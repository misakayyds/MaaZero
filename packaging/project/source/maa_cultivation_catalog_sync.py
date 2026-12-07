#!/usr/bin/env python3
"""Auto-sync runtime cultivation catalog (elite + skill mastery) and operator avatars.

Designed to run inside ``maa-auto-update.sh`` (and manually via CLI) on the phone:
1. Resolve ``yuanyan3060/ArknightsGameResource`` HEAD commit via ``git ls-remote``
   (zero GitHub API rate-limit usage, ~0.5s).
2. If the cached runtime catalog already matches that commit (and avatars were synced
   for that commit), exit immediately with zero downloads.
3. Otherwise fetch the required Arknights gamedata Excel JSON tables, build the full
   catalog (including ``char_patch_table.json`` alter forms and ``skill_table.json``
   mastery costs), validate it with ``maa_cultivation.validate_catalog()``, verify
   operator count never shrinks below baseline, and atomically write to
   ``$MAA_CACHE_DIR/maa-cultivation-data.json`` (default ``/root/.cache/maa/maa-cultivation-data.json``).
4. Incrementally download only missing operator avatars into
   ``$MAA_CACHE_DIR/avatars/<char_id>.webp`` (72x72 RGBA WebP via Pillow, or
   validated raw ``<char_id>.png`` fallback when Pillow is absent).
   Missing upstream avatars (e.g. non-playable IS temporary units) are recorded and
   skipped without failing catalog sync.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request


SCRIPT_DIR = Path(os.environ.get("MAA_HOME") or Path(__file__).resolve().parent)
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

REPOSITORY = "yuanyan3060/ArknightsGameResource"
GIT_REPO_URL = f"https://github.com/{REPOSITORY}.git"
RAW_BASE = f"https://raw.githubusercontent.com/{REPOSITORY}"
API_MAIN_COMMIT_URL = f"https://api.github.com/repos/{REPOSITORY}/commits/main"
EXCEL_DIR = "gamedata/excel"
AVATAR_DIR_REMOTE = "avatar"
USER_AGENT = "maa-cultivation-catalog-sync/1"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_DEFAULT_CACHE_DIR = Path(os.environ.get("MAA_CACHE_DIR") or "/root/.cache/maa")
DEFAULT_CONFIG_DIR = Path(
    os.environ.get("MAA_CONFIG_DIR")
    or (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "maa")
)
DEFAULT_OUTPUT = Path(
    os.environ.get("MAA_CULTIVATION_CATALOG_CACHE")
    or (_DEFAULT_CACHE_DIR / "maa-cultivation-data.json")
)
DEFAULT_BASELINE = SCRIPT_DIR / "maa-cultivation-data.json"
DEFAULT_AVATAR_DIR = Path(
    os.environ.get("MAA_AVATAR_DIR") or (_DEFAULT_CACHE_DIR / "avatars")
)
DEFAULT_STATE_FILE = _DEFAULT_CACHE_DIR / "cultivation-catalog-sync.json"

SCHEMA_VERSION = 1
FULL_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
CONSERVATIVE_ZONE_RE = re.compile(r"^(main_\d+|weekly_\d+)$")
CONSERVATIVE_STAGE_TYPES = {"MAIN", "DAILY"}

REQUIRED_EXCEL_FILES = (
    "character_table.json",
    "skill_table.json",
    "item_table.json",
    "building_data.json",
    "stage_table.json",
    "zone_table.json",
    "gamedata_const.json",
    "gacha_table.json",
)
OPTIONAL_EXCEL_FILES = ("char_patch_table.json",)

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
EXP_KEY = "EXP"
GOLD_ITEM_ID = "4001"
ORIGINITE_PRIME_ITEM_ID = "4002"
RED_TICKET_ITEM_ID = "4006"
CHIP_CATALYST_ITEM_ID = "32001"
CHIP_CATALYST_PRICE = 90
AVATAR_SIZE = (72, 72)

MAX_LEVELS_BY_RARITY = {
    1: [30],
    2: [30],
    3: [40, 55],
    4: [45, 60, 70],
    5: [50, 70, 80],
    6: [50, 80, 90],
}

PROFESSION_LABELS = {
    "PIONEER": "先锋",
    "WARRIOR": "近卫",
    "TANK": "重装",
    "SNIPER": "狙击",
    "CASTER": "术师",
    "MEDIC": "医疗",
    "SUPPORT": "辅助",
    "SPECIAL": "特种",
}

EXP_ITEMS = {
    "2001": 200,
    "2002": 400,
    "2003": 1000,
    "2004": 2000,
}

EXCHANGE_ITEMS: dict[str, dict[str, object]] = {
    CHIP_CATALYST_ITEM_ID: {
        "kind": "red_ticket_exchange",
        "currency": RED_TICKET_ITEM_ID,
        "price": CHIP_CATALYST_PRICE,
        "automatable": True,
        "detail": "采购中心红票兑换(90 采购凭证 → 1 芯片助剂, 可由 OperProgress 自动购买)",
    }
}

MANUAL_EXCHANGE_ITEMS: dict[str, dict[str, object]] = {}
ROOM_KIND = {4: "manufacture", 1024: "workshop"}
RECRUIT_TIME_MIN = 10
RECRUIT_TIME_MAX = 540
RECRUIT_TIME_STEP = 10
RECRUIT_TAG_KEYS = ("0", "1", "2", "3")

STANDARD_NOTES = [
    "EXP 为统一虚拟经验单位(gamedata_const.characterExpMap),仓库不可见,需用作战记录换算",
    "关卡映射仅取常驻保守可导航关卡(主线 NORMAL + 资源收集/芯片搜索),不承诺最优",
    "不模拟源石/至纯源石兑换;芯片助剂(32001)按 90 采购凭证(4006)展开并映射到 AP-5",
    "物品来源规则:关卡常规掉落(dropType=2)优先刷取;否则有加工站/制造站配方则递归合成;"
    "否则可自动兑换项展开为对应常驻凭证;否则仅额外掉落(dropType=3)按关卡刷取;都没有则阻塞",
    "rarity 为星级(1-6),等于原始数据 rarity+1",
    "作战记录虚拟经验 200/400/1000/2000 为稳定常量(不在 excel 表内),索引按常量来源标注",
    "龙门币(4001)与采购凭证(4006) classifyType=NORMAL,余额由服务层基于有效仓库识别处理",
    "currency.recruitment_free 仅在招募刷新价格全 0 且时间 10..540/标签 0..3 覆盖完整时为 true",
]


def _iso_utc() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, value: object, *, compact: bool = True) -> None:
    if compact:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=False, separators=(",", ":")) + "\n"
    else:
        raw = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_bytes(path, raw.encode("utf-8"))


def _read_optional_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _load_network_settings(config_dir: Path | None = None) -> tuple[str, str]:
    proxy_url = ""
    github_mirror = ""
    cfg_dir = Path(config_dir) if config_dir is not None else DEFAULT_CONFIG_DIR
    try:
        from maa_schedule_control import load_runtime_settings, runtime_settings_file

        if config_dir is not None or runtime_settings_file(cfg_dir).is_file():
            settings = load_runtime_settings(cfg_dir)
            net = settings.get("network") if isinstance(settings, Mapping) else {}
            if isinstance(net, Mapping):
                proxy_url = str(net.get("http_proxy") or "").strip()
                github_mirror = str(net.get("github_mirror") or "").strip()
    except Exception:
        pass
    if not proxy_url:
        proxy_url = str(os.environ.get("MAA_RT_HTTP_PROXY") or "").strip()
    if not github_mirror:
        github_mirror = str(os.environ.get("MAA_RT_GITHUB_MIRROR") or "").strip()
    return proxy_url, github_mirror


def _apply_github_mirror(url: str, github_mirror: str) -> str:
    mirror = (github_mirror or "").strip().rstrip("/")
    if not mirror:
        return url
    if url.startswith(("https://github.com/", "https://raw.githubusercontent.com/")):
        return f"{mirror}/{url}"
    return url


def _fetch_raw_single(url: str, timeout: int, proxy_url: str) -> bytes:
    if proxy_url and proxy_url.lower().startswith(("socks5://", "socks5h://")):
        for val in (url, proxy_url):
            if any(ch in val for ch in ("\r", "\n", "\x00")):
                raise ValueError("URL 或代理地址包含非法控制字符")
        esc_url = url.replace("\\", "\\\\").replace('"', '\\"')
        esc_proxy = proxy_url.replace("\\", "\\\\").replace('"', '\\"')
        connect_timeout = max(5, min(15, int(timeout)))
        cfg = (
            f'url = "{esc_url}"\n'
            f'proxy = "{esc_proxy}"\n'
            f'user-agent = "{USER_AGENT}"\n'
            "silent\nshow-error\nlocation\nfail\n"
            f"connect-timeout = {connect_timeout}\n"
            f"max-time = {max(connect_timeout, int(timeout))}\n"
        ).encode("utf-8")
        res = subprocess.run(
            ["curl", "--config", "-"],
            input=cfg,
            capture_output=True,
            timeout=max(10, int(timeout) + 5),
            check=False,
        )
        if res.returncode != 0:
            stderr_text = res.stderr.decode("utf-8", errors="replace")
            if "returned error: 404" in stderr_text or " 404" in stderr_text:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            raise OSError(f"curl fetch failed (rc={res.returncode})")
        return res.stdout
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    if proxy_url:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
        with opener.open(request, timeout=timeout) as response:
            return response.read()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _fetch_bytes(
    url: str,
    timeout: int = 45,
    *,
    proxy_url: str = "",
    github_mirror: str = "",
) -> bytes:
    mirrored = _apply_github_mirror(url, github_mirror)
    if mirrored != url:
        try:
            return _fetch_raw_single(mirrored, timeout, proxy_url)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                raise
        except Exception:
            pass
    return _fetch_raw_single(url, timeout, proxy_url)


def resolve_latest_commit(
    *,
    fetch_bytes: Callable[[str, int], bytes] = _fetch_bytes,
    timeout: int = 25,
    proxy_url: str = "",
    github_mirror: str = "",
) -> str:
    """Resolve upstream main HEAD SHA via git ls-remote, falling back to GitHub API."""

    git_urls = [GIT_REPO_URL]
    mirrored_git = _apply_github_mirror(GIT_REPO_URL, github_mirror)
    if mirrored_git != GIT_REPO_URL:
        git_urls.insert(0, mirrored_git)

    git_env = dict(os.environ)
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    if proxy_url:
        git_env["HTTP_PROXY"] = proxy_url
        git_env["HTTPS_PROXY"] = proxy_url
        git_env["http_proxy"] = proxy_url
        git_env["https_proxy"] = proxy_url
        git_env["NO_PROXY"] = "127.0.0.1,localhost,::1"
        git_env["no_proxy"] = "127.0.0.1,localhost,::1"

    for repo_url in git_urls:
        try:
            result = subprocess.run(
                ["git", "ls-remote", repo_url, "refs/heads/main"],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=git_env,
            )
            if result.returncode == 0 and result.stdout.strip():
                sha = result.stdout.strip().split()[0].lower()
                if FULL_COMMIT_RE.fullmatch(sha):
                    return sha
        except FileNotFoundError:
            break
        except (subprocess.SubprocessError, OSError):
            continue

    payload = fetch_bytes(API_MAIN_COMMIT_URL, timeout)
    parsed = json.loads(payload.decode("utf-8"))
    raw_sha = parsed.get("sha") if isinstance(parsed, dict) else ""
    sha = str(raw_sha or "").strip().lower()
    if not FULL_COMMIT_RE.fullmatch(sha):
        raise ValueError(f"无法解析上游最新 commit SHA: {sha!r}")
    return sha


def _parse_rarity_index(raw: Any) -> int | None:
    if type(raw) is int and 0 <= raw <= 5:
        return raw
    if isinstance(raw, str) and raw.startswith("TIER_"):
        tail = raw[5:]
        if tail.isdigit():
            stars = int(tail)
            if 1 <= stars <= 6:
                return stars - 1
    return None


def _stage_rank(stage: dict[str, object]) -> tuple[int, int, int, str]:
    zone_id = str(stage.get("zoneId") or "")
    code = str(stage.get("code") or "")
    match = re.match(r"^(main|weekly)_(\d+)$", zone_id)
    zone_number = int(match.group(2)) if match else 99
    ap_cost = int(stage.get("apCost") or 0)
    if zone_id.startswith("weekly_"):
        return 1, -ap_cost, zone_number, code
    return 0, zone_number, ap_cost, code


def _code_number(code: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", code))


def is_conservative_stage(stage: object) -> bool:
    if not isinstance(stage, dict):
        return False
    zone_id = str(stage.get("zoneId") or "")
    if not CONSERVATIVE_ZONE_RE.match(zone_id):
        return False
    if stage.get("stageType") not in CONSERVATIVE_STAGE_TYPES:
        return False
    if stage.get("difficulty") != "NORMAL":
        return False
    if int(stage.get("apCost") or 0) <= 0:
        return False
    return bool(stage.get("code"))


def collect_stage_drops(
    stages: Mapping[str, Any], items: Mapping[str, Any]
) -> dict[str, dict[str, list[dict[str, object]]]]:
    result: dict[str, dict[str, list[dict[str, object]]]] = {}
    for stage in stages.values():
        if not isinstance(stage, dict) or not is_conservative_stage(stage):
            continue
        drop_info = stage.get("stageDropInfo") or {}
        rewards = drop_info.get("displayRewards") if isinstance(drop_info, dict) else None
        for reward in rewards or []:
            if not isinstance(reward, dict):
                continue
            item_id = reward.get("id")
            if not isinstance(item_id, str) or item_id not in items:
                continue
            if item_id == ORIGINITE_PRIME_ITEM_ID:
                continue
            kind = {2: "primary", 3: "bonus"}.get(reward.get("dropType"))
            if kind is None:
                continue
            bucket = result.setdefault(item_id, {"primary": [], "bonus": []})
            bucket[kind].append(stage)
    for bucket in result.values():
        for kind in ("primary", "bonus"):
            bucket[kind].sort(key=_stage_rank)
    return result


def collect_recipes(
    building: Mapping[str, Any],
) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    candidates: list[dict[str, object]] = []
    groups = (
        (building.get("manufactFormulas") or {}, "manufacture"),
        (building.get("workshopFormulas") or {}, "workshop"),
    )
    for formulas, fallback_kind in groups:
        if not isinstance(formulas, dict):
            continue
        for formula_id, formula in formulas.items():
            if not isinstance(formula, dict):
                continue
            item_id = str(formula.get("itemId"))
            inputs: dict[str, int] = {}
            for cost in formula.get("costs") or []:
                if isinstance(cost, dict) and cost.get("id") is not None:
                    count = int(cost.get("count") or 0)
                    if count > 0:
                        inputs[str(cost["id"])] = inputs.get(str(cost["id"]), 0) + count
            if not inputs or formula.get("itemId") is None:
                continue
            rooms = formula.get("requireRooms") or []
            room_id = rooms[0].get("roomId") if rooms and isinstance(rooms[0], dict) else None
            room_level = rooms[0].get("roomLevel") if rooms and isinstance(rooms[0], dict) else None
            candidates.append(
                {
                    "item_id": item_id,
                    "output_count": int(formula.get("count") or 1),
                    "gold": int(formula.get("goldCost") or 0),
                    "inputs": inputs,
                    "station": {
                        "kind": ROOM_KIND.get(room_id, fallback_kind),
                        "room_id": room_id,
                        "room_level": room_level,
                    },
                    "formula_id": str(formula_id),
                    "formula_type": formula.get("formulaType"),
                }
            )

    outputs = {str(entry["item_id"]) for entry in candidates}
    edges: dict[str, set[str]] = {}
    for entry in candidates:
        item_id = str(entry["item_id"])
        inputs_set = {str(key) for key in entry["inputs"]}
        edges.setdefault(item_id, set()).update(inputs_set & outputs)

    def reaches(start: str, target: str, seen: set[str]) -> bool:
        for child in edges.get(start, ()):
            if child == target:
                return True
            if child not in seen:
                seen.add(child)
                if reaches(child, target, seen):
                    return True
        return False

    cyclic = {node for node in outputs if reaches(node, node, {node})}

    recipes: dict[str, dict[str, object]] = {}
    chip_exchange: dict[str, dict[str, object]] = {}
    for entry in candidates:
        item_id = str(entry["item_id"])
        if item_id in cyclic:
            if item_id not in chip_exchange:
                excluded = dict(entry)
                excluded["usable"] = False
                excluded["reason"] = "该配方与同类配方互为循环(3:2 类间互换),首版不参与递归合成"
                chip_exchange[item_id] = excluded
            continue
        existing = recipes.get(item_id)
        if existing is None or int(entry["output_count"]) > int(existing["output_count"]):
            recipes[item_id] = entry
    return recipes, chip_exchange


def build_recruitment_status(gacha_table: object) -> dict[str, object]:
    pool = gacha_table.get("recruitPool") if isinstance(gacha_table, dict) else None
    pool = pool if isinstance(pool, dict) else {}
    table = pool.get("recruitTimeTable")
    constants = pool.get("recruitConstants")
    constants = constants if isinstance(constants, dict) else {}
    tags = constants.get("tagPriceList")

    time_prices: dict[int, int] = {}
    if isinstance(table, list):
        for row in table:
            if not isinstance(row, dict):
                continue
            length = row.get("timeLength")
            price = row.get("recruitPrice")
            if type(length) is int:
                time_prices[length] = price if type(price) is int else -1
    expected_times = list(range(RECRUIT_TIME_MIN, RECRUIT_TIME_MAX + 1, RECRUIT_TIME_STEP))
    missing_times = [t for t in expected_times if t not in time_prices]

    tag_prices: dict[str, int] = {}
    if isinstance(tags, dict):
        for key, price in tags.items():
            tag_prices[str(key)] = price if type(price) is int else -1
    missing_tags = [k for k in RECRUIT_TAG_KEYS if k not in tag_prices]

    prices = list(time_prices.values()) + list(tag_prices.values())
    all_prices_zero = bool(prices) and all(p == 0 for p in prices)
    return {
        "recruitment_free": all_prices_zero and not missing_times and not missing_tags,
        "recruitment_basis": {
            "source_ref": "gacha_table.json#recruitPool",
            "time_min": RECRUIT_TIME_MIN,
            "time_max": RECRUIT_TIME_MAX,
            "time_step": RECRUIT_TIME_STEP,
            "time_entries": len(time_prices),
            "time_missing": missing_times,
            "tag_keys": sorted(tag_prices),
            "tag_missing": missing_tags,
            "max_price": max(prices) if prices else None,
            "all_prices_zero": all_prices_zero,
        },
    }


def _stage_summary(
    stage: Mapping[str, Any], weekly: Mapping[str, Any], item_ids: list[str]
) -> dict[str, object]:
    zone_id = str(stage.get("zoneId") or "")
    weekdays = list(WEEKDAYS)
    if zone_id.startswith("weekly_"):
        entry = weekly.get(zone_id)
        if isinstance(entry, dict) and isinstance(entry.get("daysOfWeek"), list):
            weekdays = [
                WEEKDAYS[day - 1]
                for day in entry["daysOfWeek"]
                if isinstance(day, int) and 1 <= day <= 7
            ]
    return {
        "stage": stage.get("code"),
        "stage_id": stage.get("stageId"),
        "zone_id": zone_id,
        "name": stage.get("name"),
        "stage_type": stage.get("stageType"),
        "ap_cost": int(stage.get("apCost") or 0),
        "open_weekdays": weekdays,
        "items": item_ids,
        "source_ref": f"stage_table.json#{stage.get('stageId')}",
    }


def _build_mastery_meta(
    character: Mapping[str, Any], skill_table: Mapping[str, Any]
) -> dict[str, Any]:
    skills_out: list[dict[str, Any]] = []
    for raw_skill in character.get("skills") or []:
        if not isinstance(raw_skill, dict):
            continue
        skill_id = str(raw_skill.get("skillId") or "").strip()
        if not skill_id:
            continue
        skill_entry = skill_table.get(skill_id)
        skill_name = skill_id
        if isinstance(skill_entry, dict):
            levels = skill_entry.get("levels")
            if isinstance(levels, list) and levels and isinstance(levels[0], dict):
                candidate = str(levels[0].get("name") or "").strip()
                if candidate:
                    skill_name = candidate
        costs_by_level: dict[str, dict[str, int]] = {}
        for lv_idx, cond in enumerate(raw_skill.get("levelUpCostCond") or [], start=1):
            if lv_idx > 3 or not isinstance(cond, dict):
                continue
            lv_costs: dict[str, int] = {}
            for cost in cond.get("levelUpCost") or []:
                if not isinstance(cost, dict) or cost.get("id") is None:
                    continue
                count = int(cost.get("count") or 0)
                if count > 0:
                    cid = str(cost["id"])
                    lv_costs[cid] = lv_costs.get(cid, 0) + count
            if lv_costs:
                costs_by_level[str(lv_idx)] = lv_costs
        skills_out.append({"id": skill_id, "name": skill_name, "costs": costs_by_level})

    level_7_costs: dict[str, int] = {}
    for step in character.get("allSkillLvlup") or []:
        if not isinstance(step, dict):
            continue
        for cost in step.get("lvlUpCost") or []:
            if not isinstance(cost, dict) or cost.get("id") is None:
                continue
            count = int(cost.get("count") or 0)
            if count > 0:
                cid = str(cost["id"])
                level_7_costs[cid] = level_7_costs.get(cid, 0) + count

    return {"skills": skills_out, "level_7_costs": level_7_costs}


def build_catalog(
    documents: Mapping[str, Any], commit: str, files: list[dict[str, object]]
) -> dict[str, Any]:
    characters_raw = documents["character_table.json"]
    patch_raw = documents.get("char_patch_table.json") or {}
    skill_table = documents.get("skill_table.json") or {}
    items = documents["item_table.json"]["items"]
    building = documents["building_data.json"]
    stage_table = documents["stage_table.json"]
    zone_table = documents["zone_table.json"]
    const = documents["gamedata_const.json"]
    gacha_table = documents["gacha_table.json"]
    stages = stage_table["stages"]
    weekly = zone_table.get("weeklyAdditionInfo") or {}
    recruitment = build_recruitment_status(gacha_table)

    exp_map = const["characterExpMap"]
    gold_map = const["characterUpgradeCostMap"]
    evolve_gold = const["evolveGoldCost"]

    def trim(row: list[int]) -> list[int]:
        values = list(row)
        while values and values[-1] == -1:
            values.pop()
        return values

    leveling = {
        "exp_per_level": [trim(row) for row in exp_map],
        "gold_per_level": [trim(row) for row in gold_map],
        "source_ref": "gamedata_const.json#characterExpMap/characterUpgradeCostMap",
    }

    recipes, chip_exchange = collect_recipes(building)

    # Merge base character_table with patchChars (e.g. Amiya Guard / Amiya Medic).
    combined_characters: list[tuple[str, dict[str, Any], bool]] = []
    base_names: set[str] = set()
    for char_id, character in characters_raw.items():
        if not isinstance(character, dict) or not str(char_id).startswith("char_"):
            continue
        raw_name = character.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            base_names.add(raw_name.strip())
        combined_characters.append((str(char_id), character, False))

    patch_chars = patch_raw.get("patchChars") if isinstance(patch_raw, dict) else None
    if isinstance(patch_chars, dict):
        seen_ids = {cid for cid, _, _ in combined_characters}
        for char_id, character in patch_chars.items():
            if not isinstance(character, dict) or not str(char_id).startswith("char_"):
                continue
            if str(char_id) in seen_ids:
                continue
            combined_characters.append((str(char_id), character, True))

    operators: dict[str, dict[str, Any]] = {}
    for char_id, character, is_patch in combined_characters:
        raw_name = character.get("name")
        rarity_index = _parse_rarity_index(character.get("rarity"))
        if not isinstance(raw_name, str) or not raw_name.strip() or rarity_index is None:
            continue
        phases = character.get("phases") or []
        max_levels = [
            int(phase.get("maxLevel"))
            for phase in phases
            if isinstance(phase, dict) and phase.get("maxLevel") is not None
        ]
        if not max_levels:
            continue
        stars = rarity_index + 1
        if MAX_LEVELS_BY_RARITY.get(stars) != max_levels:
            # Skip non-standard/dummy units cleanly rather than aborting catalog updates.
            continue

        profession = str(character.get("profession") or "")
        display_name = raw_name.strip()
        if is_patch and display_name in base_names and profession in PROFESSION_LABELS:
            display_name = f"{display_name}({PROFESSION_LABELS[profession]})"

        phase_costs: dict[str, dict[str, Any]] = {}
        for elite, phase in enumerate(phases):
            if elite == 0 or not isinstance(phase, dict):
                continue
            materials: dict[str, int] = {}
            for cost in phase.get("evolveCost") or []:
                if not isinstance(cost, dict):
                    continue
                count = int(cost.get("count") or 0)
                if count <= 0:
                    continue
                if cost.get("type") == "GOLD":
                    materials[GOLD_ITEM_ID] = materials.get(GOLD_ITEM_ID, 0) + count
                    continue
                if cost.get("id") is None:
                    continue
                item_id = str(cost["id"])
                materials[item_id] = materials.get(item_id, 0) + count
            gold = int(materials.pop(GOLD_ITEM_ID, 0))
            declared = (
                evolve_gold[rarity_index][elite - 1]
                if rarity_index < len(evolve_gold) and elite - 1 < len(evolve_gold[rarity_index])
                else -1
            )
            if declared != -1 and gold and declared != gold:
                raise ValueError(f"干员 {char_id} 精英 {elite} 龙门币与 evolveGoldCost 不一致")
            if gold == 0 and declared != -1:
                gold = int(declared)
            phase_costs[str(elite)] = {
                "gold": gold,
                "items": {key: value for key, value in sorted(materials.items()) if value},
            }

        mastery_meta = _build_mastery_meta(character, skill_table)
        operators[char_id] = {
            "name": display_name,
            "rarity": stars,
            "profession": profession or None,
            "max_levels": max_levels,
            "phase_costs": phase_costs,
            "mastery": mastery_meta,
        }

    drops = collect_stage_drops(stages, items)

    needed: set[str] = {GOLD_ITEM_ID, EXP_KEY}
    for operator in operators.values():
        for cost in operator["phase_costs"].values():
            needed.update(cost["items"])
        mastery = operator.get("mastery") or {}
        for skill in mastery.get("skills") or []:
            for lv_costs in (skill.get("costs") or {}).values():
                for mid in lv_costs:
                    if mid in items:
                        needed.add(mid)
        for mid in mastery.get("level_7_costs") or {}:
            if mid in items:
                needed.add(mid)
    for item_id, recipe in recipes.items():
        needed.add(item_id)
        needed.update(recipe["inputs"])
    for item_id in list(needed):
        exchange = EXCHANGE_ITEMS.get(item_id)
        if exchange and isinstance(exchange.get("currency"), str):
            needed.add(str(exchange["currency"]))

    def item_type(item_id: str) -> str:
        raw = items.get(item_id) or {}
        return str(raw.get("itemType") or raw.get("classifyType") or "")

    def candidates(item_id: str, kind: str) -> list[dict[str, object]]:
        pool = list((drops.get(item_id) or {}).get(kind) or [])
        if item_type(item_id) == "GOLD":
            pool = [s for s in pool if str(s.get("zoneId") or "").startswith("weekly_")]
        return pool

    item_entries: dict[str, dict[str, object]] = {}
    blocked_items: list[str] = []
    for item_id in sorted(needed):
        if item_id == EXP_KEY:
            continue
        raw = items.get(item_id) or {}
        primary = candidates(item_id, "primary")
        bonus = candidates(item_id, "bonus")
        recipe = recipes.get(item_id)
        chosen = primary or bonus
        stage_kind = "primary" if primary else ("bonus" if bonus else None)
        exchange_meta = EXCHANGE_ITEMS.get(item_id)
        if stage_kind is None and not recipe:
            if exchange_meta and exchange_meta.get("automatable") is True:
                source_kind = "exchange"
            else:
                source_kind = "manual_exchange" if item_id in MANUAL_EXCHANGE_ITEMS else "unavailable"
                blocked_items.append(item_id)
        elif stage_kind == "primary":
            source_kind = "stage_primary"
        elif recipe:
            source_kind = "craft"
        else:
            source_kind = "stage_bonus"
        entry: dict[str, object] = {
            "name": raw.get("name") or item_id,
            "item_type": raw.get("itemType"),
            "classify_type": raw.get("classifyType"),
            "rarity": raw.get("rarity"),
            "icon_id": raw.get("iconId"),
            "depot_visible": raw.get("classifyType") == "MATERIAL",
            "stages": [str(stage["code"]) for stage in chosen],
            "stage_kind": stage_kind,
            "stage_alternatives": len(primary) if primary else len(bonus),
            "source_kind": source_kind,
        }
        if exchange_meta:
            entry["acquisition"] = dict(exchange_meta)
        elif item_id in MANUAL_EXCHANGE_ITEMS:
            entry["acquisition"] = dict(MANUAL_EXCHANGE_ITEMS[item_id])
        if not entry["depot_visible"]:
            entry["depot_reason"] = "Depot 只识别 classifyType=MATERIAL 的物品"
        item_entries[item_id] = entry

    stage_items: dict[str, list[str]] = {}
    for item_id, entry in item_entries.items():
        for stage_code in entry["stages"]:
            stage_items.setdefault(stage_code, []).append(item_id)
    stages_by_code: dict[str, dict[str, object]] = {}
    for stage in stages.values():
        if not is_conservative_stage(stage):
            continue
        code = stage.get("code")
        if code not in stage_items:
            continue
        if code not in stages_by_code:
            stages_by_code[code] = stage

    card_exp_ids = {
        item_id
        for item_id, item in items.items()
        if isinstance(item, dict) and item.get("itemType") == "CARD_EXP"
    }
    ls_stages: list[tuple[dict[str, object], list[str]]] = []
    for stage in stages.values():
        if not is_conservative_stage(stage):
            continue
        code = str(stage.get("code"))
        if not code.startswith("LS-"):
            continue
        rewards = ((stage.get("stageDropInfo") or {}).get("displayRewards")) or []
        dropped = sorted(
            {
                str(reward["id"])
                for reward in rewards
                if isinstance(reward, dict)
                and reward.get("id") in card_exp_ids
                and reward.get("dropType") in (2, 3)
            }
        )
        if dropped:
            ls_stages.append((stage, dropped))
    ls_stages.sort(
        key=lambda pair: (-int(pair[0].get("apCost") or 0), _code_number(str(pair[0].get("code"))))
    )
    exp_stage_codes: list[str] = []
    for stage, dropped in ls_stages:
        code = str(stage.get("code"))
        exp_stage_codes.append(code)
        stage_items[code] = dropped
        stages_by_code.setdefault(code, stage)

    stage_rows = [
        _stage_summary(stages_by_code[code], weekly, sorted(stage_items[code]))
        for code in sorted(stage_items, key=_code_number)
    ]

    exp_entries = {}
    for item_id, exp_value in sorted(EXP_ITEMS.items()):
        raw = items.get(item_id) or {}
        exp_entries[item_id] = {
            "name": raw.get("name") or item_id,
            "exp": exp_value,
            "classify_type": raw.get("classifyType"),
            "depot_visible": raw.get("classifyType") == "MATERIAL",
            "in_pinned_dataset": False,
            "source_ref": "constant",
            "note": "作战记录虚拟经验为稳定常量,不在 excel 数据表内",
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso_utc(),
        "source": {
            "repository": REPOSITORY,
            "commit": commit,
            "ref": commit,
            "files": files,
        },
        "currency": {
            "gold_item_id": GOLD_ITEM_ID,
            "red_ticket_item_id": RED_TICKET_ITEM_ID,
            "chip_catalyst_item_id": CHIP_CATALYST_ITEM_ID,
            "chip_catalyst_price": CHIP_CATALYST_PRICE,
            "recruitment_free": recruitment["recruitment_free"],
            "recruitment_basis": recruitment["recruitment_basis"],
        },
        "virtual_resources": {
            EXP_KEY: {
                "display_name": "经验(虚拟)",
                "unit": "exp",
                "depot_visible": False,
                "source_ref": "gamedata_const.json#characterExpMap",
                "note": "由作战记录换算而来,仓库不存在该字段",
                "stages": exp_stage_codes,
                "stage_kind": "exp_card",
                "stage_source_ref": "stage_table.json#displayRewards(CARD_EXP)",
            }
        },
        "exp_items": exp_entries,
        "depot": {
            "derived": [EXP_KEY],
            "not_visible": sorted(
                [item_id for item_id, item in item_entries.items() if not item["depot_visible"]]
                + [item_id for item_id, item in exp_entries.items() if not item["depot_visible"]]
            ),
            "rule": "MAA Depot 只识别 classifyType=MATERIAL 的物品;货币与 NORMAL 类无法自动读取余额",
            "note": (
                "领域模块不读仓库;depot_visible=false 的键在服务层必须按 unknown 处理,"
                "不能当作 0,也不允许 runtime 靠无限刷关凑余额"
            ),
        },
        "operators": operators,
        "leveling": leveling,
        "items": item_entries,
        "recipes": recipes,
        "chip_exchange": chip_exchange,
        "stages": stage_rows,
        "blocked_items": sorted(set(blocked_items)),
        "notes": STANDARD_NOTES,
    }


def load_upstream_documents(
    commit: str,
    *,
    source_dir: Path | None = None,
    fetch_bytes: Callable[[str, int], bytes] = _fetch_bytes,
    timeout: int = 45,
) -> tuple[dict[str, Any], list[dict[str, object]]]:
    documents: dict[str, Any] = {}
    files: list[dict[str, object]] = []
    all_names = (*REQUIRED_EXCEL_FILES, *OPTIONAL_EXCEL_FILES)
    for name in all_names:
        optional = name in OPTIONAL_EXCEL_FILES
        if source_dir is not None:
            local_path = Path(source_dir) / name
            if not local_path.is_file():
                local_path = Path(source_dir) / EXCEL_DIR / name
            if not local_path.is_file():
                if optional:
                    documents[name] = {}
                    continue
                raise FileNotFoundError(f"缺少本地数据表: {local_path}")
            payload = local_path.read_bytes()
            source_kind = "local-file"
        else:
            url = f"{RAW_BASE}/{commit}/{EXCEL_DIR}/{name}"
            try:
                payload = fetch_bytes(url, timeout)
            except urllib.error.HTTPError as err:
                if optional and err.code == 404:
                    documents[name] = {}
                    continue
                raise
            source_kind = "raw.githubusercontent"
        documents[name] = json.loads(payload.decode("utf-8"))
        files.append(
            {
                "source": source_kind,
                "path": f"{EXCEL_DIR}/{name}",
                "sha256": _sha256(payload),
                "bytes": len(payload),
            }
        )
    return documents, files


def _pillow_available() -> bool:
    try:
        import PIL.Image  # noqa: F401
        return True
    except ImportError:
        return False


def _png_to_webp_bytes(png_bytes: bytes) -> bytes:
    from PIL import Image

    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    with Image.open(io.BytesIO(png_bytes)) as img:
        rgba = img.convert("RGBA")
        if rgba.size != AVATAR_SIZE:
            rgba = rgba.resize(AVATAR_SIZE, resample)
        buf = io.BytesIO()
        rgba.save(buf, format="WEBP", quality=82, method=4)
        return buf.getvalue()


def sync_missing_avatars(
    operator_ids: list[str],
    avatar_dir: Path,
    commit: str,
    *,
    fetch_bytes: Callable[[str, int], bytes] = _fetch_bytes,
    converter: Callable[[bytes], bytes] = _png_to_webp_bytes,
    timeout: int = 20,
) -> dict[str, Any]:
    target_dir = Path(avatar_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[str] = []
    skipped_missing: list[str] = []
    failed: list[str] = []
    already_present = 0
    use_raw_png = (converter is _png_to_webp_bytes) and not _pillow_available()

    for char_id in sorted(set(operator_ids)):
        webp_path = target_dir / f"{char_id}.webp"
        png_path = target_dir / f"{char_id}.png"
        try:
            if (webp_path.is_file() and webp_path.stat().st_size > 0) or (
                png_path.is_file() and png_path.stat().st_size > 0
            ):
                already_present += 1
                continue
        except OSError:
            pass
        candidate_urls = (
            f"{RAW_BASE}/{commit}/{AVATAR_DIR_REMOTE}/{char_id}.png",
            f"{RAW_BASE}/{commit}/{AVATAR_DIR_REMOTE}/{char_id}_2.png",
        )
        raw_png: bytes | None = None
        last_err: str | None = None
        all_404 = True
        for url in candidate_urls:
            try:
                raw_png = fetch_bytes(url, timeout)
                all_404 = False
                break
            except urllib.error.HTTPError as err:
                if err.code == 404:
                    continue
                all_404 = False
                last_err = f"{char_id}:HTTP{err.code}"
                break
            except Exception as err:
                all_404 = False
                last_err = f"{char_id}:{type(err).__name__}"
                break
        if raw_png is None:
            if all_404:
                skipped_missing.append(char_id)
            elif last_err:
                failed.append(last_err)
            continue
        try:
            if use_raw_png:
                if not raw_png.startswith(_PNG_MAGIC):
                    raise ValueError("invalid png magic")
                _atomic_write_bytes(png_path, raw_png)
            else:
                webp_bytes = converter(raw_png)
                if not webp_bytes:
                    raise ValueError("empty webp output")
                _atomic_write_bytes(webp_path, webp_bytes)
            downloaded.append(char_id)
        except Exception as err:
            failed.append(f"{char_id}:{type(err).__name__}")

    return {
        "present": already_present + len(downloaded),
        "downloaded": downloaded,
        "skipped_missing": skipped_missing,
        "failed": failed,
        "avatar_format": "png" if use_raw_png else "webp",
    }


def _baseline_min_operators(baseline_path: Path | None) -> int:
    if baseline_path is None:
        return 300
    data = _read_optional_json(baseline_path)
    ops = (data or {}).get("operators")
    if isinstance(ops, dict) and len(ops) >= 300:
        return len(ops)
    return 300


def sync_catalog(
    *,
    output: Path = DEFAULT_OUTPUT,
    baseline: Path | None = DEFAULT_BASELINE,
    avatar_dir: Path = DEFAULT_AVATAR_DIR,
    state_file: Path = DEFAULT_STATE_FILE,
    config_dir: Path | None = None,
    commit: str | None = None,
    source_dir: Path | None = None,
    force: bool = False,
    skip_avatars: bool = False,
    resolve_commit_fn: Callable[[], str] | None = None,
    fetch_bytes: Callable[[str, int], bytes] = _fetch_bytes,
    converter: Callable[[bytes], bytes] = _png_to_webp_bytes,
) -> dict[str, Any]:
    import maa_cultivation

    proxy_url, github_mirror = ("", "")
    effective_fetch = fetch_bytes
    if source_dir is None and fetch_bytes is _fetch_bytes:
        proxy_url, github_mirror = _load_network_settings(config_dir)
        if proxy_url or github_mirror:
            effective_fetch = lambda u, t=45: _fetch_bytes(
                u, t, proxy_url=proxy_url, github_mirror=github_mirror
            )

    target_commit = (commit or "").strip().lower()
    if not target_commit:
        if source_dir is not None:
            target_commit = "0" * 40
        else:
            resolver = resolve_commit_fn or (
                lambda: resolve_latest_commit(
                    fetch_bytes=effective_fetch,
                    proxy_url=proxy_url,
                    github_mirror=github_mirror,
                )
            )
            target_commit = resolver()
    if not FULL_COMMIT_RE.fullmatch(target_commit):
        raise ValueError(f"commit 必须是 40 位小写 SHA: {target_commit!r}")

    existing_catalog = _read_optional_json(output)
    existing_valid = False
    existing_commit = ""
    if existing_catalog is not None:
        try:
            maa_cultivation.validate_catalog(existing_catalog)
            existing_valid = True
            existing_commit = str(((existing_catalog.get("source") or {}).get("commit")) or "").lower()
        except Exception:
            existing_valid = False
            existing_commit = ""
    prev_state = _read_optional_json(state_file) or {}
    min_ops = _baseline_min_operators(baseline)

    catalog_updated = False
    catalog_data = existing_catalog
    if (
        force
        or not existing_valid
        or existing_commit != target_commit
        or len((existing_catalog or {}).get("operators") or {}) < min_ops
    ):
        documents, files = load_upstream_documents(
            target_commit, source_dir=source_dir, fetch_bytes=effective_fetch
        )
        built = build_catalog(documents, target_commit, files)
        maa_cultivation.validate_catalog(built)
        op_count = len(built["operators"])
        if op_count < min_ops:
            raise ValueError(
                f"上游干员数异常收缩({op_count} < 基线 {min_ops})，拒绝覆盖现有培养目录"
            )
        _atomic_write_json(output, built, compact=True)
        # Re-read and verify written file before reporting success.
        maa_cultivation.load_catalog(output, use_runtime_cache=False)
        catalog_data = built
        catalog_updated = True

    operators_map = (catalog_data or {}).get("operators") or {}
    avatar_result: dict[str, Any] = {
        "present": 0,
        "downloaded": [],
        "skipped_missing": [],
        "failed": [],
        "skipped_run": True,
    }
    if not skip_avatars:
        need_avatar_sync = (
            force
            or catalog_updated
            or str(prev_state.get("avatars_synced_commit") or "").lower() != target_commit
        )
        if need_avatar_sync:
            avatar_result = sync_missing_avatars(
                list(operators_map.keys()),
                avatar_dir,
                target_commit,
                fetch_bytes=effective_fetch,
                converter=converter,
            )
            avatar_result["skipped_run"] = False

    did_avatar_run = not skip_avatars and not avatar_result.get("skipped_run")
    if catalog_updated or did_avatar_run or not state_file.is_file():
        avatars_synced_commit = str(prev_state.get("avatars_synced_commit") or "")
        if did_avatar_run:
            # Clear synced marker on transient errors (including --force) so next run retries.
            avatars_synced_commit = "" if avatar_result.get("failed") else target_commit
        new_state = {
            "schema_version": 1,
            "commit": target_commit,
            "updated_at": _iso_utc(),
            "output": str(output),
            "operator_count": len(operators_map),
            "item_count": len((catalog_data or {}).get("items") or {}),
            "avatars_synced_commit": avatars_synced_commit,
            "avatars_downloaded_last": avatar_result.get("downloaded", [])
            if did_avatar_run
            else prev_state.get("avatars_downloaded_last", []),
            "avatars_missing_upstream": avatar_result.get("skipped_missing", [])
            if did_avatar_run
            else prev_state.get("avatars_missing_upstream", []),
            "avatars_failed_last": avatar_result.get("failed", [])
            if did_avatar_run
            else prev_state.get("avatars_failed_last", []),
        }
        _atomic_write_json(state_file, new_state, compact=False)

    return {
        "status": "updated" if catalog_updated else "up_to_date",
        "commit": target_commit,
        "operators": len(operators_map),
        "items": len((catalog_data or {}).get("items") or {}),
        "output": str(output),
        "avatars": avatar_result,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync runtime cultivation catalog and missing operator avatars from ArknightsGameResource."
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--avatar-dir", type=Path, default=DEFAULT_AVATAR_DIR)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--config-dir", type=Path, default=DEFAULT_CONFIG_DIR)
    parser.add_argument("--commit", default="", help="Optional pinned 40-hex commit SHA")
    parser.add_argument("--source-dir", type=Path, help="Optional local gamedata directory (offline)")
    parser.add_argument("--force", action="store_true", help="Force rebuild even if commit matches")
    parser.add_argument("--skip-avatars", action="store_true", help="Skip avatar WebP sync")
    args = parser.parse_args(argv)

    summary = sync_catalog(
        output=args.output,
        baseline=args.baseline,
        avatar_dir=args.avatar_dir,
        state_file=args.state_file,
        config_dir=args.config_dir,
        commit=args.commit or None,
        source_dir=args.source_dir,
        force=args.force,
        skip_avatars=args.skip_avatars,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
