#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""培养目标运行编排 runtime（只做运行编排，不做领域计算，也不直接读写状态文件）。

上游接口
========

* ``maa_cultivation_service.py``（唯一状态/计划来源，关键字调用）::

      load_state(config_dir) -> dict              # settings.enabled / revision / goals / inventory
      save_inventory(config_dir, items, *, scanned_at=None) -> dict   # 只成功替换，不累加
      set_runtime(config_dir, status, message) -> None
      pending_notifications(config_dir, catalog_path) -> list[{key, text}]
      mark_notified(config_dir, key) -> None
      get_payload(config_dir, catalog_path) -> dict  # plan / catalog / currency 的唯一来源
      record_lmd_drops(config_dir, event_id, amount, *, confirmed_at=None) -> bool
      invalidate_balance(config_dir, reason) -> None

  runtime 不再自己调用 domain 计算计划：每批之前重新取 get_payload()，直接用其中的 plan
  （service 已按 currency 规则剔除/阻塞龙门币目标）与 catalog。runtime 从 plan 的 farm 列表
  读取 (item_id, stage, open_weekdays, ap_cost) 并按游戏日（UTC+8 04:00 换日）复核开放日；
  索引里没有的关卡、或 verified=false / navigable=false / expired=true 的关卡一律不自动导航。

* 龙门币：成功 Depot 返回的 4001 余额为准，并替换旧余额和掉落事件；逐战 INFO 行 Drops:
  龙门币 × N 仅在同一余额 epoch 内补记，旧 epoch 不跨扫描重复累加。成功的龙门币本若未
  返回 Depot 龙门币余额，invalidate_balance 并停止刷钱。可能扣款的 phase 在执行前失效余额：
  白名单（Mall/Award/Fight/StartUp/CloseDown/
  Depot/OperBox）不扣；Recruit 看 catalog.currency.recruitment_free；Infrast 只看 params.replenish；
  其余未知类型（含 Custom）保守失效。未接管路径由 --mode invalidate-for-task 在运行前处理。

执行语义（--mode execute）
=========================

1. 读取 runner 已做过活动守门 / 基建 takeover 的 effective TOML，保留任务顺序、
   非目标 Fight 语义、剿灭任务以及非 tasks 顶层字段；前置段必须已含 StartUp，
   否则不接管、按原始基线原样执行并提示（不替用户发明启动，也不给后缀补 StartUp）。
2. 第一段前置日常附加 Depot / OperBox 扫描。只有子进程 exit=0、回调 what=DepotInfo、
   details.done=true 且 details.data 非空的完整快照才算真实库存，绝不用估算值。
3. 第一个需要理智的 Fight（剿灭除外）被接管：按 plan.farm 缺料分批插入
   times=5 / series=1 的小批量 Fight，每批之前重读 settings.enabled 与 revision，
   每批之后 Depot 重扫并按真实库存重算；中途关闭或目标变更立即按新状态处理。
4. 仅在“目标已齐料”或“没有开放可刷缺口”时才用 settings.fallback_stage 消耗剩余理智。
5. 连续无库存增益、失败批次过多、批次/次数上限、StartUp/设备失败都会安全停止。
6. 首版无药无石：runtime 生成的每个 Fight 都显式 medicine=0 / stone=0 /
   expiring_medicine=0，防止从原任务 params 或 variants 泄漏。
7. 运行始终在原 runner 的外层任务锁、设备预检、看门狗与日志路径之下；失败一律不自动
   重跑（由 maa-run.sh 保证），避免药剂与副产统计重复。
"""

from __future__ import annotations

import argparse
import importlib
import itertools
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


SCRIPT_DIR = Path(os.environ.get("MAA_HOME", Path(__file__).resolve().parent))
DEFAULT_CONFIG_DIR = Path(
    os.environ.get("MAA_CONFIG_DIR")
    or (Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "maa")
)
CATALOG_FILENAME = "maa-cultivation-data.json"
RUNNER_SCRIPT = Path(
    os.environ.get("MAA_RUN_SCRIPT")
    or (SCRIPT_DIR / "maa-run.sh")
)
SCAN_TASK_NAME = "cultivation-scan"
MASTERY_TASK_NAME = "cultivation-mastery"
MASTERY_FAST_TASK_NAME = "cultivation-mastery-fast"
ELITE_TASK_NAME = "cultivation-elite"
PROFESSION_TO_OPER_ROLE = {
    "PIONEER": "Pioneer",
    "WARRIOR": "Warrior",
    "TANK": "Tank",
    "SNIPER": "Sniper",
    "CASTER": "Caster",
    "MEDIC": "Medic",
    "SUPPORT": "Support",
    "SPECIAL": "Special",
}
# MaaCore debug 日志：maa-cli 回调不全时从这里补取本轮最终 OperBox（与 maa-operator-scan.py 同源）。
DEFAULT_ASST_LOG = Path(
    os.environ.get("MAA_ASST_LOG")
    or (
        Path(
            os.environ.get("MAA_STATE_DIR")
            or (Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "maa")
        )
        / "debug"
        / "asst.log"
    )
)
DEFAULT_ACTIVITY_FILE = Path(
    os.environ.get("MAA_ACTIVITY_FILE")
    or (
        Path(
            os.environ.get("MAA_CACHE_DIR")
            or (Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "maa")
        )
        / "StageActivityV2.json"
    )
)
DEFAULT_ITEM_FILE = Path(
    os.environ.get("MAA_ITEM_FILE")
    or (
        Path(
            os.environ.get("MAA_DATA_DIR")
            or (Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "maa")
        )
        / "resource"
        / "item_index.json"
    )
)
OPERATOR_SNAPSHOT_NAME = "operator-box.json"
OPERATOR_STATE_NAME = "operator-box-state.json"

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
USE_MEDICINE_RE = re.compile(r"(?:^|\s)Use\s+(\d+)\s+(?:expiring\s+)?medicine\b")
DEPOT_MARKER = "Depot: "
CALLBACK_ECHO_START_RE = re.compile(r"\b(OperBox|Depot):\s*(?=\{)")
_JSON_STR_END_RE = re.compile(r'["\\]')
_JSON_OBJ_TOKEN_RE = re.compile(r'["{}]')
_CALLBACK_ECHO_MAX_BYTES = 5 * 1024 * 1024
OPER_PROGRESS_MARKERS = (
    "Assistant::append_callback | SubTaskExtraInfo ",
    "SubTaskExtraInfo, details: ",
    "OperProgress: ",
)

# DepotInfo / OperBoxInfo 是 maa-cli 的 info! 回调：子进程日志级别低于 info 时回调根本不会出现。
MAA_LOG_FLOOR = "info"
MAA_CLI = "maa"
LOCK_BUSY_EXIT = 75

# 龙门币逐战掉落行（maa-cli StageDrops 的 info! 回调）。收尾汇总是小写 "total drops:"，这里不匹配。
DROP_LINE_MARKER = "Drops: "
DROP_PAIR_RE = re.compile(r"([^,×]+?)\s*×\s*([0-9]+)")
# 领域层的虚拟经验单位：仓库里没有这个 key，必须用作战记录按 exp_items 换算。
EXP_ITEM_ID = "EXP"
# 明确不消耗龙门币的任务类型白名单（MAA 语义固定，不依赖 catalog）。
NO_LMD_SPEND_TASK_TYPES = (
    "Mall",
    "Award",
    "Fight",
    "StartUp",
    "CloseDown",
    "Depot",
    "OperBox",
)
# Infrast 只在这两个参数为 true 时才可能用源石补货（InfrastTask.cpp replenish）。
INFRAST_REPLENISH_KEY = "replenish"
INFRAST_PRODUCT_MARKER = "ProductOfFacility: "
# MaaCore 用 OriginStone 表示源石碎片产线（InfrastProductionTask.cpp 里 m_product=OriginStone，
# ReplenishOriginiumShardTaskPlugin 也按 OriginStone 判定）；ProductChanged 分支写 OriginiumShard。
# 只有这类产物才真的消耗龙门币（纯金/经验/芯片等不消耗）。
INFRAST_SHARD_PRODUCTS = ("OriginStone", "OriginiumShard")

WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
GAME_DAY_OFFSET_HOURS = 8
GAME_DAY_ROLLOVER_HOURS = 4

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_DISABLED = 3
EXIT_TIMEOUT = 124
EXIT_STARTUP_FAILED = 91

STARTUP_TASK: dict[str, Any] = {
    "name": "开始唤醒",
    "type": "StartUp",
    "params": {"client_type": "Official", "start_game_enabled": True},
}
DEPOT_TASK: dict[str, Any] = {"name": "仓库扫描", "type": "Depot"}
OPERBOX_TASK: dict[str, Any] = {"name": "干员扫描", "type": "OperBox"}
INFRAST_TRAINING_PROBE_TASK: dict[str, Any] = {
    "name": "训练室计时探针",
    "type": "Infrast",
    "params": {
        "mode": 0,
        "facility": ["Training"],
        "drones": "_NotUse",
        "continue_training": False,
        "replenish": False,
    },
}
CLOSEDOWN_TASK: dict[str, Any] = {
    "name": "关闭游戏",
    "type": "CloseDown",
    "params": {"client_type": "Official"},
}


def _active_client_type_for_config(config_dir: Path | None = None) -> str:
    if config_dir is not None:
        try:
            ctrl = load_sibling("maa_schedule_control")
            resolved = ctrl.resolve_active_client(config_dir)
            if isinstance(resolved, tuple) and resolved and isinstance(resolved[0], str):
                return resolved[0]
        except Exception:
            pass
    return "Official"


def startup_task_for_config(
    config_dir: Path | None = None,
    *,
    start_game_enabled: bool = True,
    name: str = "开始唤醒",
) -> dict[str, Any]:
    client_type = _active_client_type_for_config(config_dir)
    return {
        "name": name,
        "type": "StartUp",
        "params": {"client_type": client_type, "start_game_enabled": bool(start_game_enabled)},
    }


def closedown_task_for_config(config_dir: Path | None = None) -> dict[str, Any]:
    client_type = _active_client_type_for_config(config_dir)
    return {
        "name": "关闭游戏",
        "type": "CloseDown",
        "params": {"client_type": client_type},
    }

# runtime 生成的 Fight 必须显式关掉药/石，防止从原任务泄漏。
NO_CONSUMABLE_FIGHT_DEFAULTS: dict[str, int] = {"medicine": 0, "stone": 0, "expiring_medicine": 0}


class CultivationError(Exception):
    """runtime 内部可预期错误。"""


class StartupFailure(CultivationError):
    """StartUp 或设备级失败：必须立刻停止，不得重跑或继续后续任务。"""


class CallbackError(CultivationError):
    """回调缺失或结构不合法。"""


@dataclass(frozen=True)
class Limits:
    """刷取上限；默认值即首版稳定默认。"""

    batch_times: int = 5
    series: int = 1
    max_total_battles: int = 60
    max_batches: int = 12
    max_no_gain_streak: int = 2
    max_consecutive_failures: int = 3


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    output: str = ""
    name: str = ""
    started_ns: int = 0


@dataclass(frozen=True)
class BatchOutcome:
    """一次培养批次结果：只有完整 Depot 快照才算真实库存。"""

    stage: str
    exit_code: int
    items: dict[str, int] | None
    startup_failed: bool
    fight_error: bool = False
    device_failure: bool = False
    sanity: tuple[int, int] | None = None
    lmd_amounts: tuple[int, ...] = ()
    used_medicines: int = 0


# ---------------------------------------------------------------------------
# 日志文本与回调解析
# ---------------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    """去掉日志中的 ANSI 转义，保留原始换行。"""

    return ANSI_RE.sub("", text)


def used_medicines_from_output(text: str) -> int:
    """累加 maa-cli UseMedicine 逐次回调（大写 Use，不含汇总小写 used）。"""

    total = 0
    for line in strip_ansi(text or "").splitlines():
        for match in USE_MEDICINE_RE.finditer(line):
            total += int(match.group(1))
    return total


def extract_messages(text: str, marker: str) -> list[dict[str, Any]]:
    """按 maa-cli 回调前缀抽取 JSON 消息，支持 ANSI 与多行 pretty JSON。"""

    if not isinstance(text, str) or not text:
        return []
    cleaned = strip_ansi(text)
    decoder = json.JSONDecoder()
    messages: list[dict[str, Any]] = []
    position = 0
    while True:
        index = cleaned.find(marker, position)
        if index < 0:
            break
        start = index + len(marker)
        try:
            value, end = decoder.raw_decode(cleaned, start)
        except json.JSONDecodeError:
            position = start
            continue
        position = end
        if isinstance(value, dict):
            messages.append(value)
    return messages


def validate_depot_message(message: Mapping[str, Any]) -> dict[str, int]:
    """校验 MaaCore DepotInfo 回调并返回 {item_id: 数量}。

    真实格式（Task/Miscellaneous/DepotRecognitionTask.cpp）::

        {"what": "DepotInfo", "details": {"done": true, "data": "{\"30012\": 12}"}}

    ``details.data`` 是 JSON 字符串（旧 core 可能是对象）。done=true 但 data 为空视为
    "扫描失败"，抛 CallbackError，绝不写入库存。
    """

    if message.get("what") != "DepotInfo":
        raise CallbackError("不是 DepotInfo 回调")
    details = message.get("details")
    if not isinstance(details, Mapping):
        raise CallbackError("DepotInfo 缺少 details")
    if details.get("done") is not True:
        raise CallbackError("Depot 扫描未完成")
    data: Any = details.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError as error:
            raise CallbackError("Depot 数据不是合法 JSON") from error
    if not isinstance(data, Mapping):
        raise CallbackError("Depot 数据不是对象")
    items: dict[str, int] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key:
            raise CallbackError("Depot 物品 ID 无效")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CallbackError(f"Depot 物品数量无效: {key}")
        items[key] = value
    if not items:
        raise CallbackError("Depot 数据为空，按扫描失败处理")
    return items


def final_depot_items(text: str) -> dict[str, int] | None:
    """日志里最后一个完整 Depot 快照；没有完整快照时返回 None。"""

    result: dict[str, int] | None = None
    for message in extract_messages(text, DEPOT_MARKER):
        try:
            result = validate_depot_message(message)
        except CallbackError:
            continue
    return result


def _extract_oper_progress_from_text(
    text: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """从单份日志文本按出现顺序提取 OperProgressDetail 列表与 OperProgressSummary。"""

    if not isinstance(text, str) or not text:
        return [], None
    cleaned = strip_ansi(text)
    starts: list[int] = []
    for marker in OPER_PROGRESS_MARKERS:
        pos = 0
        while True:
            idx = cleaned.find(marker, pos)
            if idx < 0:
                break
            start = idx + len(marker)
            starts.append(start)
            pos = start
    if not starts:
        return [], None
    decoder = json.JSONDecoder()
    details_list: list[dict[str, Any]] = []
    summary: dict[str, Any] | None = None
    seen_starts: set[int] = set()
    for start in sorted(starts):
        if start in seen_starts:
            continue
        seen_starts.add(start)
        try:
            value, _end = decoder.raw_decode(cleaned, start)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        what = value.get("what")
        details = value.get("details")
        if what == "OperProgressDetail" and isinstance(details, Mapping):
            details_list.append(dict(details))
        elif what == "OperProgressSummary" and isinstance(details, Mapping):
            summary = dict(details)
    return details_list, summary


def extract_oper_progress_callbacks(
    output: str, core_log: str = ""
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """优先从本轮新鲜 MaaCore debug 日志提取 OperProgress 回调，回退至子进程 stdout。"""

    core_details, core_summary = _extract_oper_progress_from_text(core_log)
    if core_details or core_summary is not None:
        return core_details, core_summary
    return _extract_oper_progress_from_text(output)


def _owned_operator_elites(payload: Mapping[str, Any]) -> dict[str, int]:
    """从新鲜干员快照提取 {operator_id: elite}；快照不可用或过期时返回空 dict（不门禁）。"""

    if not isinstance(payload, Mapping):
        return {}
    snapshot_status = payload.get("snapshot_status")
    op_status = (
        snapshot_status.get("operators")
        if isinstance(snapshot_status, Mapping)
        else None
    )
    if (
        not isinstance(op_status, Mapping)
        or op_status.get("available") is not True
        or op_status.get("stale") is True
    ):
        return {}
    snapshot = payload.get("operator_snapshot")
    own_opers = snapshot.get("own_opers") if isinstance(snapshot, Mapping) else None
    if not isinstance(own_opers, list):
        return {}
    elites: dict[str, int] = {}
    for op in own_opers:
        if not isinstance(op, Mapping):
            continue
        op_id = str(op.get("id") or "").strip()
        elite = op.get("elite")
        if op_id and type(elite) is int and elite >= 0:
            elites[op_id] = elite
    return elites


def oper_progress_task_from_state(
    state: Mapping[str, Any],
    *,
    require_enabled: bool = False,
    operator_elites: Mapping[str, int] | None = None,
    promoting_to_e2: Sequence[Any] | set[Any] | None = None,
    deferred_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """从 state['mastery'] 组装 MaaCore OperProgress 任务；无有效待执行项时返回 None。

    当提供新鲜 ``operator_elites`` 时，若干员当前 ``elite < 2`` 且本轮没有将其晋升至精英 2 的
    ``promoting_to_e2`` 计划，则跳过该干员的普通技能升 7 与专精下发，避免精 0/精 1 空跑报错或提前抢料。
    """

    mastery = state.get("mastery")
    if not isinstance(mastery, Mapping):
        return None
    if require_enabled and mastery.get("enabled") is not True:
        return None
    raw_plans = mastery.get("plans")
    if not isinstance(raw_plans, list):
        return None
    promoting_keys: set[Any] = set(promoting_to_e2 or ())
    task_plans: list[dict[str, Any]] = []
    for item in raw_plans:
        if not isinstance(item, Mapping):
            continue
        if not item.get("enabled", True) or item.get("completed", False):
            continue
        role = str(item.get("role") or "").strip()
        name = str(item.get("operator_name") or "").strip()
        op_id = str(item.get("operator_id") or "").strip()
        targets = item.get("skill_mastery")
        current = item.get("current_mastery") or [0, 0, 0]
        if (
            not role
            or not name
            or not isinstance(targets, list)
            or len(targets) != 3
        ):
            continue
        effective = [
            0
            if (
                idx < len(current)
                and isinstance(current[idx], int)
                and isinstance(tgt, int)
                and current[idx] >= tgt
            )
            else (int(tgt) if isinstance(tgt, int) and 0 <= tgt <= 3 else 0)
            for idx, tgt in enumerate(targets)
        ]
        if all(v == 0 for v in effective):
            continue
        if isinstance(operator_elites, Mapping) and op_id in operator_elites:
            cur_elite = operator_elites[op_id]
            if type(cur_elite) is int and cur_elite < 2:
                if (role, name) not in promoting_keys and op_id not in promoting_keys:
                    if isinstance(deferred_out, list):
                        deferred_out.append(
                            {"operator_id": op_id, "name": name, "role": role, "elite": cur_elite}
                        )
                    continue
        need_skill_7 = bool(
            item.get("auto_skill_level_7", True)
            and not item.get("skill_level_7_verified", False)
        )
        # 将同一干员的多个未完成专精技能拆成按技能独立的 plans 子项：
        # 1. 若前一个技能启动训练或训练室忙，MaaCore 会在子项循环入口 0ms 跳过后续子项；
        # 2. 若前一个技能刚好在训练室领完满专三（MasterySelectSkillMaxAlready），拆成独立子项可强制
        #    下一技能先走 find_and_open_operator -> OperProgress@ReturnToOperBox 退回档案页，
        #    绕开上游 MaaCore 在训练室直接调 OperFilesImageAnalyzer::elite_level 报 RecognitionFailed 的 Bug。
        first_subplan = True
        for skill_idx, skill_target in enumerate(effective):
            if skill_target <= 0:
                continue
            single_vec = [0, 0, 0]
            single_vec[skill_idx] = skill_target
            entry: dict[str, Any] = {
                "role": role,
                "name": name,
                "skill_mastery": single_vec,
            }
            if first_subplan and need_skill_7:
                entry["skill_level"] = 7
                first_subplan = False
            task_plans.append(entry)
    if not task_plans:
        return None
    return {
        "name": "技能专精",
        "type": "OperProgress",
        "params": {"plans": task_plans},
    }


def elite_plans_from_payload(
    payload: Mapping[str, Any], *, require_auto_elite: bool = True
) -> list[dict[str, Any]]:
    """从 service.get_payload 提取已复核且齐料的干员精英化 OperProgress 子计划列表。"""

    if not isinstance(payload, Mapping):
        return []
    settings = payload.get("settings")
    if require_auto_elite:
        if not isinstance(settings, Mapping):
            return []
        if settings.get("enabled") is not True or settings.get("auto_elite") is not True:
            return []
    snapshot_status = payload.get("snapshot_status")
    inv_status = (
        snapshot_status.get("inventory")
        if isinstance(snapshot_status, Mapping)
        else None
    )
    op_status = (
        snapshot_status.get("operators")
        if isinstance(snapshot_status, Mapping)
        else None
    )
    if (
        not isinstance(inv_status, Mapping)
        or inv_status.get("available") is not True
        or inv_status.get("stale") is True
    ):
        return []
    if (
        not isinstance(op_status, Mapping)
        or op_status.get("available") is not True
        or op_status.get("stale") is True
    ):
        return []
    catalog = payload.get("catalog")
    operators_meta = catalog.get("operators") if isinstance(catalog, Mapping) else None
    if not isinstance(operators_meta, Mapping):
        operators_meta = {}
    plan = payload.get("plan")
    plan_goals = plan.get("goals") if isinstance(plan, Mapping) else None
    plan_rows_by_id: dict[str, Mapping[str, Any]] = {}
    if isinstance(plan_goals, list):
        for row in plan_goals:
            if isinstance(row, Mapping) and row.get("id"):
                plan_rows_by_id[str(row["id"])] = row
    state_goals = payload.get("goals")
    if not isinstance(state_goals, list):
        return []
    plans: list[dict[str, Any]] = []
    seen_operators: set[tuple[str, str]] = set()
    for goal in state_goals:
        if not isinstance(goal, Mapping):
            continue
        if not goal.get("enabled", True) or goal.get("completed", False):
            continue
        row = plan_rows_by_id.get(str(goal.get("id") or ""))
        if not isinstance(row, Mapping):
            continue
        promo = row.get("promotion")
        if not isinstance(promo, Mapping):
            continue
        cur_elite = int(goal.get("current_elite", promo.get("current_elite", 0)) or 0)
        ready_elite = int(promo.get("verified_ready_elite", 0) or 0)
        if ready_elite <= cur_elite or ready_elite not in (1, 2):
            continue
        op_id = str(goal.get("operator_id") or row.get("operator_id") or "")
        meta = operators_meta.get(op_id)
        if not isinstance(meta, Mapping):
            meta = {}
        profession = str(meta.get("profession") or "").strip().upper()
        role = PROFESSION_TO_OPER_ROLE.get(profession, "")
        name = str(
            meta.get("name")
            or row.get("operator_name")
            or goal.get("operator_name")
            or ""
        ).strip()
        if not role or not name or (role, name) in seen_operators:
            continue
        seen_operators.add((role, name))
        plans.append({"role": role, "name": name, "elite": ready_elite})
    return plans


def output_reports_startup_failure(text: str) -> bool:
    """日志中是否出现 StartUp 失败。"""

    return "StartUp Error" in strip_ansi(text or "")


DEVICE_FAILURE_MARKERS = (
    "ScreencapFailed",
    "Unable to connect",
    "unable to connect",
    "failed to connect",
    "Connection refused",
    "connection refused",
    "device offline",
    "DeviceNotFound",
    "adb: ",
    "连接失败",
)


def output_reports_device_failure(text: str) -> bool:
    """设备 / 连接级失败：不能当作普通关卡失败继续刷其他本。"""

    cleaned = strip_ansi(text or "")
    if "StartUp Error" in cleaned:
        return True
    return any(marker in cleaned for marker in DEVICE_FAILURE_MARKERS)


def output_reports_fight_error(text: str) -> bool:
    """战斗本自身失败：可以熔断该关卡并继续处理其他缺口。"""

    cleaned = strip_ansi(text or "")
    return "Fight Error" in cleaned or "Fight Stopped" in cleaned


def output_reports_operbox_failure(text: str, core_log: str = "") -> bool:
    """日志中是否出现 OperBox 任务失败（OperBox Error / Stopped / [干员扫描] Error 等）。"""

    try:
        module = load_sibling("maa_operator_box")
    except Exception:
        cleaned = strip_ansi(text or "")
        return bool(
            re.search(r"(?<!\w)OperBox[ \t]+Error\b", cleaned)
            or re.search(
                r"\[(?:干员扫描|OperBox)\][^\r\n]*?\b(?:Error|Stopped|Unfinished)\b",
                cleaned,
            )
        )
    return bool(module.output_reports_operbox_failure(text or "", core_log or ""))


def settlement_count(text: str) -> int:
    """Count actual StageDrops log records, not requested limits or starts.

    Generated cultivation/fallback tasks use series=1. For arbitrary prefix
    tasks this remains a settlement-record count, not a claim about battle count.
    """
    return sum(bool(re.search(r"(?:^|\s)Drops:\s", line))
               for line in strip_ansi(text or "").splitlines())


def effective_maa_log(value: Any) -> str:
    """把继承的 MAA_LOG 提升到至少 info：否则 Depot/OperBox 回调不会出现在日志里。

    比 info 更详细的 debug/trace 保持原样，warn/error/off/未设置一律提升为 info。
    """

    level = str(value or "").strip().lower()
    if level in ("trace", "debug"):
        return level
    return MAA_LOG_FLOOR


def lmd_drops_from_output(text: str, item_name: str) -> list[int]:
    """解析逐战 INFO "Drops: <名称> × N" 行，只返回龙门币条目（不含 total 汇总）。

    一行可能同时包含多种掉落（"龙门币 × 1200, 聚酸酯组 × 2"），逐个匹配物品名。
    """

    if not item_name:
        return []
    amounts: list[int] = []
    for line in strip_ansi(text or "").splitlines():
        index = line.find(DROP_LINE_MARKER)
        if index < 0:
            continue
        payload = line[index + len(DROP_LINE_MARKER):]
        for name, count in DROP_PAIR_RE.findall(payload):
            if name.strip() == item_name:
                amounts.append(int(count))
    return amounts


def experience_total(catalog: Mapping[str, Any], items: Mapping[str, Any]) -> int:
    """把仓库里的作战记录按 catalog.exp_items 换算成总经验（EXP 是虚拟物品）。"""

    exp_items = catalog.get("exp_items")
    if not isinstance(exp_items, Mapping) or not isinstance(items, Mapping):
        return 0
    total = 0
    for item_id, count in items.items():
        entry = exp_items.get(item_id)
        if not isinstance(entry, Mapping):
            continue
        value = entry.get("exp")
        if isinstance(value, int) and value > 0 and isinstance(count, int) and count > 0:
            total += value * count
    return total


CORE_LOG_TIMESTAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[.,](\d{1,3}))?")


def filter_core_log_since(text: str, since_ns: int) -> str:
    """只保留本次执行开始之后写入的 MaaCore 日志行（按行首时间戳过滤）。

    MaaCore 的 asst.log 会累积多次任务：文件 mtime 变新不代表每行都新，所以逐行比较时间戳，
    避免把上一轮的最终 OperBox 回调当成本轮结果；没有时间戳的行一律丢弃。
    """

    if since_ns <= 0:
        return ""
    since = datetime.fromtimestamp(since_ns / 1_000_000_000)
    kept: list[str] = []
    for line in (text or "").splitlines():
        match = CORE_LOG_TIMESTAMP_RE.search(line[:96])
        if not match:
            continue
        fraction = (match.group(2) or "0").ljust(3, "0")
        try:
            stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        stamp = stamp.replace(microsecond=int(fraction) * 1000)
        if stamp >= since:
            kept.append(line)
    return "\n".join(kept)


def infrast_replenishes(task: Mapping[str, Any]) -> bool:
    """Infrast 是否开启了源石补货：params.replenish 或任一 variants.params.replenish。

    continue_training 只消耗材料不消耗龙门币（最终 Depot 会刷新库存），因此不算扣款。
    """

    def enabled(params: Any) -> bool:
        return isinstance(params, Mapping) and params.get(INFRAST_REPLENISH_KEY) is True

    if enabled(task.get("params")):
        return True
    for variant in task.get("variants") or []:
        if isinstance(variant, Mapping) and enabled(variant.get("params")):
            return True
    return False


def lmd_risk_types(catalog: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]]) -> list[str]:
    """返回可能扣龙门币的任务类型标记（用于失效已确认余额）。

    规则：白名单类型不扣；Recruit 在 catalog.currency.recruitment_free 为 true 时视为免费，
    缺失或 false 一律保守失效；Infrast 仅在 replenish=true 时失效；其余未知类型（含 Custom）
    保守失效。
    """

    free_recruit = (catalog.get("currency") or {}).get("recruitment_free") is True
    risky: set[str] = set()
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        kind = str(task.get("type") or "")
        if not kind or kind in NO_LMD_SPEND_TASK_TYPES:
            continue
        if kind == "Recruit":
            if not free_recruit:
                risky.add(kind)
            continue
        if kind == "Infrast":
            # 接管路径不在这里失效：只有运行后看到源石碎片产物才真扣龙门币，
            # 由 infrast_phase_risk() 在 phase 结束后判定。
            continue
        risky.add(kind)
    return sorted(risky)


def infrast_runs_mfg(task: Mapping[str, Any]) -> bool:
    """未指定 facility 时 MAA 默认会跑制造站；显式列表里含 Mfg 也算。"""

    facility = (task.get("params") or {}).get("facility")
    if not isinstance(facility, (list, tuple)) or not facility:
        return True
    return any(str(item) == "Mfg" for item in facility)


def infrast_may_replenish(tasks: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(task, Mapping)
        and task.get("type") == "Infrast"
        and infrast_replenishes(task)
        and infrast_runs_mfg(task)
        for task in tasks
    )


def lmd_conservative_risk_types(
    catalog: Mapping[str, Any], tasks: Sequence[Mapping[str, Any]]
) -> list[str]:
    """未接管路径的整段运行前判定：拿不到逐 phase INFO，Infrast(replenish) 直接算风险。"""

    risky = set(lmd_risk_types(catalog, tasks))
    if infrast_may_replenish(tasks):
        risky.add("Infrast:" + INFRAST_REPLENISH_KEY)
    return sorted(risky)


def infrast_phase_risk(
    output: str, tasks: Sequence[Mapping[str, Any]], *, failed: bool
) -> str | None:
    """Infrast phase 结束后判断余额是否失效（只有源石碎片产线真扣龙门币）。

    出现 ProductOfFacility: OriginStone/OriginiumShard → 失效；开启 replenish 且会跑制造站，
    但没有任何可靠 ProductOfFacility 记录或本次执行失败 → 保守失效；正常 Gold/Exp 记录保持余额。
    """

    if not any(isinstance(task, Mapping) and task.get("type") == "Infrast" for task in tasks):
        return None
    text = strip_ansi(output or "")
    if any(INFRAST_PRODUCT_MARKER + product in text for product in INFRAST_SHARD_PRODUCTS):
        return "Infrast:originium_shard"
    if not infrast_may_replenish(tasks):
        return None
    if failed or INFRAST_PRODUCT_MARKER not in text:
        return "Infrast:replenish_unverified"
    return None


# ---------------------------------------------------------------------------
# TOML 读写（保留任务顺序与非 tasks 顶层字段）
# ---------------------------------------------------------------------------


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return "{ " + ", ".join(
            f"{key} = {toml_value(item)}" for key, item in value.items()
        ) + " }"
    return json.dumps(str(value), ensure_ascii=False)


def clean_mapping(mapping: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in mapping.items() if value is not None}


def inline_params_ok(params: Mapping[str, Any]) -> bool:
    if len(params) > 4:
        return False
    for value in params.values():
        if isinstance(value, Mapping):
            return False
        if isinstance(value, (list, tuple)) and len(value) > 5:
            return False
    return True


def format_task(task: Mapping[str, Any], array_name: str) -> list[str]:
    lines = [f"[[{array_name}]]"]
    if task.get("name"):
        lines.append(f"name = {toml_value(task['name'])}")
    lines.append(f"type = {toml_value(task.get('type', ''))}")
    if task.get("strategy"):
        lines.append(f"strategy = {toml_value(task['strategy'])}")
    for key, value in task.items():
        if key in {"name", "type", "strategy", "params", "variants"}:
            continue
        if value is None:
            continue
        lines.append(f"{key} = {toml_value(value)}")

    params = clean_mapping(task.get("params") or {})
    variants = task.get("variants") or []
    if params and not variants and inline_params_ok(params):
        lines.append(f"params = {toml_value(params)}")
    elif params:
        lines.append("")
        lines.append(f"[{array_name}.params]")
        for key, value in params.items():
            lines.append(f"{key} = {toml_value(value)}")

    for variant in variants:
        lines.append("")
        lines.append(f"[[{array_name}.variants]]")
        condition = variant.get("condition")
        if condition:
            lines.append(f"condition = {toml_value(condition)}")
        if variant.get("strategy"):
            lines.append(f"strategy = {toml_value(variant['strategy'])}")
        variant_params = clean_mapping(variant.get("params") or {})
        if variant_params:
            lines.append(f"params = {toml_value(variant_params)}")
    lines.append("")
    return lines


def emit_table(prefix: str, mapping: Mapping[str, Any], lines: list[str]) -> None:
    lines.append(f"[{prefix}]")
    nested: dict[str, Mapping[str, Any]] = {}
    for key, value in mapping.items():
        if isinstance(value, Mapping):
            nested[key] = value
        else:
            lines.append(f"{key} = {toml_value(value)}")
    for key, value in nested.items():
        lines.append("")
        emit_table(f"{prefix}.{key}", value, lines)


def dump_document(document: Mapping[str, Any], array_names: Sequence[str] = ("tasks", "disabled_tasks")) -> str:
    """写回 TOML：先顶层标量、再其它顶层表、最后任务数组（保持数组内顺序）。"""

    lines: list[str] = []
    scalars: dict[str, Any] = {}
    tables: dict[str, Mapping[str, Any]] = {}
    for key, value in document.items():
        if key in array_names:
            continue
        if isinstance(value, Mapping):
            tables[key] = value
        elif value is not None:
            scalars[key] = value
    for key, value in scalars.items():
        lines.append(f"{key} = {toml_value(value)}")
    if scalars:
        lines.append("")
    for key, value in tables.items():
        emit_table(key, value, lines)
        lines.append("")
    for name in array_names:
        for task in document.get(name) or []:
            lines.extend(format_task(task, name))
    return "\n".join(lines).rstrip() + "\n"


def read_task_document(path: Path | str) -> dict[str, Any]:
    raw = Path(path).read_text(encoding="utf-8-sig")
    data = tomllib.loads(raw)
    if not isinstance(data, dict):
        raise CultivationError("任务配置不是 TOML 文档")
    return data


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temporary, path)


# ---------------------------------------------------------------------------
# 任务分片与关卡选择
# ---------------------------------------------------------------------------


def is_annihilation_fight(task: Mapping[str, Any]) -> bool:
    """剿灭作战：stage 为 Annihilation 或以 @Annihilation 结尾（与 WebUI 判定一致）。"""

    if task.get("type") != "Fight":
        return False
    stage = str((task.get("params") or {}).get("stage") or "")
    if stage == "Annihilation" or stage.endswith("@Annihilation"):
        return True
    for variant in task.get("variants") or []:
        variant_stage = str((variant.get("params") or {}).get("stage") or "")
        if variant_stage.endswith("@Annihilation"):
            return True
    return False


def sanity_fight_index(tasks: Sequence[Mapping[str, Any]]) -> int | None:
    """第一个需要消耗理智的 Fight 任务下标；剿灭不算。"""

    for index, task in enumerate(tasks):
        if task.get("type") != "Fight":
            continue
        if is_annihilation_fight(task):
            continue
        return index
    return None


def game_day_start(now: datetime) -> datetime:
    zone = timezone(timedelta(hours=GAME_DAY_OFFSET_HOURS))
    local = now.astimezone(zone) if now.tzinfo else now.replace(tzinfo=zone)
    shifted = local - timedelta(hours=GAME_DAY_ROLLOVER_HOURS)
    return shifted.replace(hour=0, minute=0, second=0, microsecond=0)


def game_weekday_key(now: datetime) -> str:
    return WEEKDAY_KEYS[game_day_start(now).weekday()]


def weekdays_include(weekdays: Any, weekday_key: str) -> bool:
    if not weekdays:
        return True
    if not isinstance(weekdays, (list, tuple)):
        return False
    normalized = {str(day).strip().lower()[:3] for day in weekdays}
    return weekday_key in normalized


def stage_is_navigable(entry: Mapping[str, Any]) -> bool:
    """索引自带的保守可导航标记；显式否定的关卡不自动导航。"""

    if entry.get("verified") is False or entry.get("navigable") is False:
        return False
    if entry.get("expired") is True:
        return False
    return True


def catalog_stage_index(catalog: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    index: dict[str, Mapping[str, Any]] = {}
    for entry in catalog.get("stages") or []:
        if not isinstance(entry, Mapping):
            continue
        stage = entry.get("stage")
        if isinstance(stage, str) and stage:
            index[stage] = entry
    return index


def usable_stage(
    catalog: Mapping[str, Any],
    stage: Any,
    weekday_key: str,
    blocked: Sequence[str] = (),
    weekdays: Any = None,
) -> Mapping[str, Any] | None:
    """共享关卡判定：索引内、可自动导航、游戏日开放、本轮未熔断。

    培养批次与备用关卡必须共用该判定，避免再打已关闭或本轮已熔断的本。
    """

    if not isinstance(stage, str) or not stage or stage in set(blocked):
        return None
    entry = catalog_stage_index(catalog).get(stage)
    if entry is None or not stage_is_navigable(entry):
        return None
    if weekdays is None:
        weekdays = entry.get("open_weekdays")
    if not weekdays_include(weekdays, weekday_key):
        return None
    return entry


def farm_candidates(
    plan: Mapping[str, Any],
    catalog: Mapping[str, Any],
    weekday_key: str,
    blocked: Sequence[str] = (),
) -> list[tuple[str, str, Mapping[str, Any]]]:
    """按 plan.farm 顺序返回今天开放、可自动导航且未熔断的 (item_id, stage, entry)。"""

    candidates: list[tuple[str, str, Mapping[str, Any]]] = []
    for item in plan.get("farm") or []:
        if not isinstance(item, Mapping):
            continue
        item_id = item.get("item_id")
        stage = item.get("stage")
        if not isinstance(item_id, str) or not item_id:
            continue
        entry = usable_stage(catalog, stage, weekday_key, blocked, item.get("open_weekdays"))
        if entry is None:
            continue
        candidates.append((item_id, stage, entry))
    return candidates


def pick_farm_target(
    plan: Mapping[str, Any],
    catalog: Mapping[str, Any],
    weekday_key: str,
    blocked: Sequence[str] = (),
) -> tuple[str, str] | None:
    """按缺料选 (item_id, stage)；没有开放可刷缺口时返回 None。"""

    candidates = farm_candidates(plan, catalog, weekday_key, blocked)
    if not candidates:
        return None
    item_id, stage, _entry = candidates[0]
    return item_id, stage


def missing_items(plan: Mapping[str, Any]) -> dict[str, int]:
    """plan.missing 归一化成 {item_id: 正数缺口}。"""

    missing = plan.get("missing")
    if not isinstance(missing, Mapping):
        return {}
    result: dict[str, int] = {}
    for item, count in missing.items():
        if isinstance(count, bool) or not isinstance(count, (int, float)):
            continue
        if int(count) > 0:
            result[str(item)] = int(count)
    return result


def fight_task(
    stage: str,
    *,
    times: int,
    series: int = 1,
    name: str = "培养作战",
    drops: Mapping[str, int] | None = None,
    medicine: int = 0,
    medicine_expire_days: int = 0,
) -> dict[str, Any]:
    """生成一个显式控制理智药参数且永不碎石的 Fight 任务。"""

    params: dict[str, Any] = {"stage": stage, "times": int(times), "series": int(series)}
    if drops:
        params["drops"] = {item: int(count) for item, count in drops.items() if count > 0}
    params.update(NO_CONSUMABLE_FIGHT_DEFAULTS)
    params["medicine"] = max(0, int(medicine))
    if int(medicine_expire_days) > 0:
        params["medicine_expire_days"] = int(medicine_expire_days)
    return {"name": name, "type": "Fight", "params": params}


# ---------------------------------------------------------------------------
# 兄弟模块加载与适配
# ---------------------------------------------------------------------------


def load_sibling(name: str) -> Any:
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    return importlib.import_module(name)


class ServiceAdapter:
    """把 service 收敛成 runtime 需要的最小集合；读状态失败一律向上抛，不静默降级。"""

    def __init__(self, module: Any) -> None:
        self._module = module

    def load_state(self, config_dir: Path) -> dict[str, Any]:
        state = self._module.load_state(str(config_dir))
        if not isinstance(state, dict):
            raise CultivationError("service.load_state 返回非对象")
        return state

    def settings(self, config_dir: Path) -> dict[str, Any]:
        settings = self.load_state(config_dir).get("settings")
        if not isinstance(settings, Mapping):
            raise CultivationError("培养状态缺少 settings")
        return dict(settings)

    def get_payload(self, config_dir: Path, catalog_path: Path) -> dict[str, Any]:
        """service.get_payload：plan/catalog/currency 的唯一来源（runtime 不再自己算 plan）。"""

        payload = self._module.get_payload(str(config_dir), str(catalog_path))
        if not isinstance(payload, Mapping):
            raise CultivationError("service.get_payload 返回非对象")
        return dict(payload)

    def enabled(self, config_dir: Path) -> bool:
        return self.settings(config_dir).get("enabled") is True

    def save_inventory(self, config_dir: Path, items: Mapping[str, int]) -> None:
        self._module.save_inventory(str(config_dir), dict(items))

    def set_runtime(self, config_dir: Path, status: str, message: str) -> None:
        try:
            self._module.set_runtime(str(config_dir), status, message)
        except Exception:  # 运行状态写入失败不影响任务结果
            pass

    def set_mastery_runtime(self, config_dir: Path, status: str, message: str) -> None:
        setter = getattr(self._module, "set_mastery_runtime", None)
        if not callable(setter):
            return
        try:
            setter(str(config_dir), status, message)
        except Exception:
            pass

    def record_mastery_results(
        self,
        config_dir: Path,
        catalog_path: Path,
        details_list: Sequence[Mapping[str, Any]],
        *,
        summary: Mapping[str, Any] | None = None,
        submitted_plans: Sequence[Mapping[str, Any]] | None = None,
    ) -> bool:
        recorder = getattr(self._module, "record_mastery_results", None)
        if not callable(recorder):
            return False
        details_arg = [dict(item) for item in details_list]
        summary_arg = dict(summary) if isinstance(summary, Mapping) else None
        plans_arg = (
            [dict(item) for item in submitted_plans if isinstance(item, Mapping)]
            if isinstance(submitted_plans, Sequence)
            else None
        )
        try:
            recorder(
                str(config_dir),
                str(catalog_path),
                details_arg,
                summary=summary_arg,
                submitted_plans=plans_arg,
            )
        except TypeError:
            recorder(
                str(config_dir),
                str(catalog_path),
                details_arg,
                summary=summary_arg,
            )
        return True

    def pending_notifications(
        self,
        config_dir: Path,
        catalog_path: Path,
        *,
        include_goals: bool = True,
        include_uncompleted_goals: bool = True,
    ) -> list[dict[str, str]]:
        try:
            pending = self._module.pending_notifications(
                str(config_dir),
                str(catalog_path),
                include_goals=include_goals,
                include_uncompleted_goals=include_uncompleted_goals,
            )
        except TypeError:
            pending = self._module.pending_notifications(str(config_dir), str(catalog_path))
        if not isinstance(pending, list):
            return []
        result: list[dict[str, str]] = []
        for entry in pending:
            if isinstance(entry, Mapping) and entry.get("key") and entry.get("text"):
                result.append({"key": str(entry["key"]), "text": str(entry["text"])})
        return result

    def mark_notified(self, config_dir: Path, key: str) -> None:
        self._module.mark_notified(str(config_dir), str(key))


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------


def posix_popen_kwargs() -> dict[str, Any]:
    return {"start_new_session": True} if os.name == "posix" else {}


class _CallbackEchoFilter:
    """过滤实时回显到 stdout 的大体积 OperBox/Depot 回调，保留内部原始 buffer 不变。"""

    def __init__(
        self,
        write: Callable[[str], Any],
        flush: Callable[[], Any] | None = None,
        *,
        max_bytes: int = _CALLBACK_ECHO_MAX_BYTES,
    ) -> None:
        self._write = write
        self._flush_cb = flush
        self._max_bytes = max(1, int(max_bytes))
        self._reset()

    def _reset(self) -> None:
        self._kind: str | None = None
        self._raw_lines: list[str] = []
        self._json_chunks: list[str] = []
        self._buffered_bytes: int = 0
        self._depth: int = 0
        self._in_string: bool = False
        self._escape: bool = False

    def _emit(self, text: str) -> None:
        if not text:
            return
        self._write(text)
        if self._flush_cb is not None:
            self._flush_cb()

    def _flush_raw(self) -> None:
        if not self._raw_lines:
            self._reset()
            return
        buffered = "".join(self._raw_lines)
        self._reset()
        self._emit(buffered)

    def _scan_braces(self, text: str) -> int | None:
        pos = 0
        length = len(text)
        if self._escape:
            if not text:
                return None
            self._escape = False
            pos = 1
        while pos < length:
            if self._in_string:
                match = _JSON_STR_END_RE.search(text, pos)
                if match is None:
                    return None
                if match.group(0) == "\\":
                    next_pos = match.end() + 1
                    if next_pos > length:
                        self._escape = True
                        return None
                    pos = next_pos
                else:
                    self._in_string = False
                    pos = match.end()
            else:
                match = _JSON_OBJ_TOKEN_RE.search(text, pos)
                if match is None:
                    return None
                token = match.group(0)
                pos = match.end()
                if token == '"':
                    self._in_string = True
                elif token == "{":
                    self._depth += 1
                else:
                    self._depth -= 1
                    if self._depth <= 0:
                        return pos
        return None

    @staticmethod
    def _format_summary(kind: str, obj: Mapping[str, Any]) -> str:
        details = obj.get("details")
        payload = details if isinstance(details, Mapping) else obj
        if not payload.get("done"):
            return ""
        if kind == "OperBox":
            all_opers = payload.get("all_opers")
            if all_opers is None:
                all_opers = payload.get("all_oper")
            own_opers = payload.get("own_opers")
            all_count = len(all_opers) if isinstance(all_opers, list) else 0
            own_count = len(own_opers) if isinstance(own_opers, list) else 0
            return f"[CULTIVATION_CALLBACK] OperBox done=true all={all_count} own={own_count}\n"
        raw_data = payload.get("data")
        if isinstance(raw_data, str):
            try:
                raw_data = json.loads(raw_data)
            except json.JSONDecodeError:
                raw_data = {}
        items = raw_data if isinstance(raw_data, Mapping) else {}
        lmd_val = items.get("4001")
        lmd_text = (
            str(lmd_val)
            if isinstance(lmd_val, int) and not isinstance(lmd_val, bool)
            else "na"
        )
        return f"[CULTIVATION_CALLBACK] Depot done=true items={len(items)} lmd={lmd_text}\n"

    def _consume_json_segment(self, segment: str) -> None:
        if self._buffered_bytes > self._max_bytes:
            self._flush_raw()
            return
        end_idx = self._scan_braces(segment)
        if end_idx is None:
            self._json_chunks.append(segment)
            return

        self._json_chunks.append(segment[:end_idx])
        trailing = segment[end_idx:]
        kind = self._kind or ""
        raw_json = "".join(self._json_chunks)
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            self._flush_raw()
            return
        if not isinstance(parsed, Mapping):
            self._flush_raw()
            return

        summary = self._format_summary(kind, parsed)
        self._reset()
        if summary:
            self._emit(summary)
        if trailing.strip():
            self.feed(trailing)

    def feed(self, line: str) -> None:
        if not line:
            return
        if self._kind is None:
            cleaned = strip_ansi(line)
            match = CALLBACK_ECHO_START_RE.search(cleaned)
            if match is None:
                self._emit(line)
                return
            self._kind = match.group(1)
            self._raw_lines = [line]
            self._buffered_bytes = len(line.encode("utf-8", errors="replace"))
            self._consume_json_segment(cleaned[match.end():])
            return

        self._raw_lines.append(line)
        self._buffered_bytes += len(line.encode("utf-8", errors="replace"))
        self._consume_json_segment(strip_ansi(line))

    def flush(self) -> None:
        """在 EOF 或异常退出时安全刷出未闭合缓冲，避免截断回调静默丢失。"""
        if self._kind is not None or self._raw_lines:
            self._flush_raw()


class MaaCliRunner:
    """写临时任务文件并执行 maa run <name> --batch，实时回显原始输出。"""

    def __init__(
        self,
        *,
        config_dir: Path,
        maa_bin: str = "maa",
        env_extra: Mapping[str, str] | None = None,
        process_holder: dict[str, int] | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        self.maa_bin = maa_bin
        self.env_extra = dict(env_extra or {})
        self.process_holder = process_holder if process_holder is not None else {}
        self._sequence = 0

    def run(
        self,
        tasks: Sequence[Mapping[str, Any]],
        *,
        name_prefix: str,
        document: Mapping[str, Any] | None = None,
        env_extra: Mapping[str, str] | None = None,
        ) -> RunResult:
        self._sequence += 1
        name = f"{name_prefix}-{os.getpid()}-{self._sequence}"
        doc: dict[str, Any] = dict(document or {})
        doc["tasks"] = [dict(task) for task in tasks]
        path = self.config_dir / "tasks" / f"{name}.toml"
        write_text_atomic(path, dump_document(doc))
        started_ns = time.time_ns()
        try:
            result = self.invoke(["run", name, "--batch"], env_extra=env_extra)
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        return RunResult(result.exit_code, result.output, name, started_ns)

    def invoke(self, args: Sequence[str], *, env_extra: Mapping[str, str] | None = None) -> RunResult:
        env = dict(os.environ)
        env.setdefault("MAA_LOG", "info")
        env.update(self.env_extra)
        if env_extra:
            env.update(env_extra)
        # 普通 cron 会 export MAA_LOG=warn；这里必须强制到 info 以上，否则读不到 Depot 回调。
        env["MAA_LOG"] = effective_maa_log(env.get("MAA_LOG"))
        command = [shutil.which(self.maa_bin) or self.maa_bin, *args]
        if env.get("MAA_RUN_SESSION") and args[:1] == ["run"]:
            command = [
                sys.executable, str(Path(__file__).with_name("maa_run_session.py")), "exec",
                "--session", env["MAA_RUN_SESSION"], "--config-dir", str(self.config_dir),
                "--maa", command[0], "--", *args,
            ]
        buffer: list[str] = []
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **posix_popen_kwargs(),
        )
        self.process_holder["pid"] = process.pid
        echo_filter = _CallbackEchoFilter(sys.stdout.write, sys.stdout.flush)
        try:
            assert process.stdout is not None
            for line in process.stdout:
                buffer.append(line)
                echo_filter.feed(line)
        finally:
            try:
                echo_filter.flush()
            except OSError:
                pass
            if process.stdout is not None:
                try:
                    process.stdout.close()
                except OSError:
                    pass
            self.process_holder.pop("pid", None)
            exit_code = process.wait()
        print(f"[CULTIVATION_PHASE] child_exit={exit_code} settlements={settlement_count(''.join(buffer))}", flush=True)
        return RunResult(exit_code, "".join(buffer))


class RunnerScript:
    """调用既有 maa-run.sh（保持任务锁与设备预检），用于 scan / run 入口。"""

    def __init__(
        self,
        script: Path = RUNNER_SCRIPT,
        process_holder: dict[str, int] | None = None,
    ) -> None:
        self.script = Path(script)
        self.process_holder = process_holder if process_holder is not None else {}

    def run(
        self,
        task_name: str,
        extra_args: Sequence[str] = (),
        *,
        env_extra: Mapping[str, str] | None = None,
    ) -> RunResult:
        command = ["/bin/bash", str(self.script), task_name, *extra_args]
        buffer: list[str] = []
        started_ns = time.time_ns()
        env = None
        if env_extra:
            env = dict(os.environ)
            env.update(env_extra)
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **posix_popen_kwargs(),
        )
        self.process_holder["pid"] = process.pid
        try:
            assert process.stdout is not None
            for line in process.stdout:
                buffer.append(line)
                sys.stdout.write(line)
                sys.stdout.flush()
        finally:
            self.process_holder.pop("pid", None)
            exit_code = process.wait()
        return RunResult(exit_code, "".join(buffer), task_name, started_ns)


def telegram_sender(
    text: str,
    *,
    config_dir: Path,
    script_dir: Path = SCRIPT_DIR,
    retries: int = 3,
    retry_delay_s: float = 3.0,
) -> bool:
    """按多渠道配置或既有 tg.txt 双行格式发送通知；任何异常都不外泄（可能含 token/URL）。"""

    try:
        ctrl = load_sibling("maa_schedule_control")
        rt_exists = ctrl.runtime_settings_file(config_dir).is_file()
        settings = ctrl.load_runtime_settings(config_dir)
        if settings.get("notify", {}).get("enabled"):
            res = ctrl.send_notifications(
                text,
                title="[MaaZero] 培养目标通知",
                config_dir=config_dir,
                script_dir=script_dir,
                retries=retries,
                retry_delay_s=retry_delay_s,
            )
            return bool(res.get("any_ok")) if int(res.get("attempted", 0)) > 0 else False
        if rt_exists:
            return False
    except Exception:
        pass

    import time
    import urllib.parse
    import urllib.request

    candidate = Path(script_dir) / "tg.txt"
    if not candidate.is_file():
        candidate = Path(config_dir) / "tg.txt"
    if not candidate.is_file():
        return False
    try:
        lines = candidate.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    if len(lines) < 2:
        return False
    token = lines[0].strip()
    chat_id = lines[1].strip()
    if not token or not chat_id:
        return False
    payload = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    total_attempts = max(1, int(retries))
    for attempt in range(total_attempts):
        request = urllib.request.Request(url, data=payload)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                if 200 <= int(response.status) < 300:
                    return True
        except Exception:
            pass
        if attempt + 1 < total_attempts and retry_delay_s > 0:
            time.sleep(retry_delay_s)
    return False


SANITY_RE = re.compile(r"Current sanity:\s*(\d+)\s*/\s*(\d+)")


def last_sanity(text: str) -> tuple[int, int] | None:
    """读取 maa-cli SanityBeforeStage 输出的最后一次 当前/上限 理智。"""

    matches = SANITY_RE.findall(strip_ansi(text or ""))
    if not matches:
        return None
    current, total = matches[-1]
    return int(current), int(total)


def complete_depot(result: "RunResult") -> dict[str, int] | None:
    """完整 Depot 快照 = 子进程 exit=0 且回调 done=true 且 data 非空。"""

    if result.exit_code != 0:
        return None
    return final_depot_items(result.output)


# ---------------------------------------------------------------------------
# 编排主体
# ---------------------------------------------------------------------------


class CultivationRuntime:
    def __init__(
        self,
        *,
        config_dir: Path,
        catalog_path: Path | None = None,
        service_module: Any | None = None,
        maa_runner: Any | None = None,
        runner_script: Any | None = None,
        sender: Callable[[str], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        log: Callable[[str], None] | None = None,
        limits: Limits | None = None,
        maa_bin: str = "maa",
        env_extra: Mapping[str, str] | None = None,
        asst_log_path: Path | None = None,
        activity_file: Path | None = None,
        item_file: Path | None = None,
        resource_dir: Path | None = None,
        started_at: str | datetime | None = None,
    ) -> None:
        self.config_dir = Path(config_dir)
        # 真实索引与 WebUI/service 一样位于脚本目录（部署清单 /root/maa-scripts/maa-cultivation-data.json）；
        # 默认绝不能落到 config_dir，否则实机会读不到索引。
        self.catalog_path = (
            Path(catalog_path) if catalog_path else (SCRIPT_DIR / CATALOG_FILENAME)
        )
        self.limits = limits or Limits()
        self._log = log or self.default_log
        self._now = now or (lambda: datetime.now(timezone.utc))
        self.started_at = started_at
        self._process_holder: dict[str, int] = {}
        self._service_module = service_module
        self._service = ServiceAdapter(self.require_service())
        self._event_seq = 0
        self._instance_id = uuid.uuid4().hex[:12]
        self.asst_log_path = Path(
            asst_log_path
            or os.environ.get("MAA_ASST_LOG")
            or DEFAULT_ASST_LOG
        )
        self.activity_file = Path(
            activity_file
            or os.environ.get("MAA_ACTIVITY_FILE")
            or DEFAULT_ACTIVITY_FILE
        )
        self.item_file = Path(
            item_file
            or os.environ.get("MAA_ITEM_FILE")
            or DEFAULT_ITEM_FILE
        )
        self.resource_dir = Path(
            resource_dir
            or os.environ.get("MAA_RESOURCE_DIR")
            or self.item_file.parent
        )
        self._maa_runner = maa_runner
        if self._maa_runner is None:
            self._maa_runner = MaaCliRunner(
                config_dir=self.config_dir,
                maa_bin=maa_bin,
                env_extra=env_extra,
                process_holder=self._process_holder,
            )
        self._runner_script = runner_script
        if self._runner_script is None:
            self._runner_script = RunnerScript(process_holder=self._process_holder)
        self._sender = sender or (lambda text: telegram_sender(text, config_dir=self.config_dir))

    # -- 基础设施 ---------------------------------------------------------

    @staticmethod
    def default_log(message: str) -> None:
        sys.stdout.write(f"[CULTIVATION] {message}\n")
        sys.stdout.flush()

    def require_service(self) -> Any:
        if self._service_module is None:
            self._service_module = load_sibling("maa_cultivation_service")
        if not hasattr(self._service_module, "load_state"):
            raise CultivationError("maa_cultivation_service 缺少 load_state")
        return self._service_module

    def install_signal_forwarding(self) -> None:
        if os.name != "posix":
            return
        holder = self._process_holder

        def handler(signum, frame):  # pragma: no cover - 依赖真实信号
            pid = holder.get("pid")
            if pid:
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except Exception:
                    pass
            raise SystemExit(EXIT_TIMEOUT)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass

    # -- 状态查询 ---------------------------------------------------------

    def enabled(self) -> bool:
        return self._service.enabled(self.config_dir)

    def _payload(self) -> dict[str, Any]:
        """plan / catalog / currency / settings 的唯一来源（runtime 不再自己算 plan）。"""

        return self._service.get_payload(self.config_dir, self.catalog_path)

    def _catalog(self) -> dict[str, Any]:
        """只取 catalog（余额判定用），避免为了判断任务类型重算整份 plan。"""

        loader = getattr(self._service_module, "load_catalog", None)
        if callable(loader):
            try:
                catalog = loader(str(self.catalog_path))
            except Exception as error:
                raise CultivationError(f"培养索引不可读: {type(error).__name__}") from error
            if isinstance(catalog, Mapping):
                return dict(catalog)
        catalog = self._payload().get("catalog")
        return dict(catalog) if isinstance(catalog, Mapping) else {}

    @staticmethod
    def _currency(payload: Mapping[str, Any]) -> dict[str, Any]:
        currency = payload.get("currency")
        return dict(currency) if isinstance(currency, Mapping) else {}

    def _next_event_base(self, run_name: str) -> str:
        self._event_seq += 1
        # 事件 base 带本进程实例 uuid：PID 复用后 run 名可能重复，新掉落不能当重复事件。
        prefix = run_name or f"cultivation-{os.getpid()}-{self._event_seq}"
        return f"{prefix}#{self._instance_id}"

    @staticmethod
    def _gold_item(catalog: Mapping[str, Any]) -> tuple[str, str]:
        gold_id = str((catalog.get("currency") or {}).get("gold_item_id") or "")
        if not gold_id:
            return "", ""
        name = str(((catalog.get("items") or {}).get(gold_id) or {}).get("name") or "")
        return gold_id, name

    def _record_lmd_from_output(
        self,
        output: str,
        *,
        run_name: str,
        catalog: Mapping[str, Any],
        confirmed_at: Any,
    ) -> tuple[int, ...]:
        """解析本阶段所有逐战 Drops 行并记账（prefix/批次/tail 共用同一实现）。

        返回本次观察到的龙门币掉落；epoch 由调用方在“失效处理之后、运行之前”读取，
        避免中途人工重确认导致重复累加。
        """

        _gold_id, gold_name = self._gold_item(catalog)
        if not gold_name:
            return ()
        amounts = tuple(lmd_drops_from_output(output, gold_name))
        if amounts:
            self._record_lmd_drops(amounts, run_name=run_name, confirmed_at=confirmed_at)
        return amounts

    def _record_lmd_drops(
        self, amounts: Sequence[int], *, run_name: str, confirmed_at: Any
    ) -> None:
        """按唯一事件 ID 记账逐战观察到的龙门币掉落；事件幂等，绝不猜收益。"""

        recorder = getattr(self._service_module, "record_lmd_drops", None)
        if not callable(recorder):
            self._log("WARN service 未提供 record_lmd_drops，本轮龙门币掉落未记账")
            return
        base = self._next_event_base(run_name)
        for index, amount in enumerate(amounts):
            event_id = f"{base}#lmd-{index}"
            try:
                counted = recorder(
                    str(self.config_dir), event_id, int(amount), confirmed_at=confirmed_at
                )
            except Exception as error:
                self._log(f"WARN 龙门币掉落记账失败: {type(error).__name__}")
                continue
            if counted:
                self._log(f"龙门币掉落已记账: +{amount}（{event_id}）")
            else:
                self._log(f"WARN 龙门币掉落未记账（余额待确认或事件重复）: {event_id}")

    def _invalidate_balance(self, reason: str) -> None:
        """标记余额待重新确认；接管路径 strict=True：写失败必须停目标，不能假 ready。"""

        invalidation = getattr(self._service_module, "invalidate_balance", None)
        if not callable(invalidation):
            message = "service 未提供 invalidate_balance，无法标记龙门币待确认"
            raise CultivationError(message)
        try:
            invalidation(str(self.config_dir), str(reason)[:200])
        except Exception as error:
            raise CultivationError(
                f"invalidate_balance 失败，无法确认余额状态: {type(error).__name__}"
            ) from error
        self._log(f"龙门币余额已标记为待重新确认: {reason}")

    def _invalidate_balance_best_effort(self, reason: str) -> None:
        """未接管路径：状态写失败只能记录，绝不能挡住正常 MAA 运行。"""

        try:
            self._invalidate_balance(reason)
        except Exception as error:
            self._log(
                f"WARN 龙门币余额失效失败（本轮仍按原任务执行，状态可能不准确）: {type(error).__name__}"
            )

    def _invalidate_after_lmd_spending(
        self,
        tasks: Sequence[Mapping[str, Any]],
        phase: str,
        catalog: Mapping[str, Any] | None = None,
    ) -> None:
        """phase 即将执行前调用：出现可能扣龙门币的任务就把余额标记为待重新确认。

        判定见 lmd_risk_types：白名单类型不扣；Recruit 看 recruitment_free；Infrast 只看
        replenish；其余未知类型保守失效。startup/plain/tail 各 phase 独立判定。
        """

        risky = lmd_risk_types(catalog or {}, tasks)
        if risky:
            self._invalidate_balance(phase + ':lmd_spending:' + ','.join(risky))

    def _apply_infrast_phase_risk(
        self, output: str, tasks: Sequence[Mapping[str, Any]], *, failed: bool
    ) -> None:
        """Infrast 阶段结束后按实测产物判断余额：只有源石碎片产线真扣龙门币。"""

        reason = infrast_phase_risk(output, tasks, failed=failed)
        if reason:
            self._invalidate_balance(reason)

    def invalidate_for_task(self, task_file: Path) -> int:
        """未接管路径（普通/定时/单任务）在运行前调用：只有培养 state 存在才操作。

        永远返回成功：余额失效只是保守标记，不能阻断 MAA 运行。
        """

        state_file = self.config_dir / "cultivation" / "state.json"
        if not state_file.is_file():
            return EXIT_OK
        try:
            document = read_task_document(task_file)
        except Exception as error:
            self._log(f"WARN 无法读取任务配置，跳过余额失效检查: {type(error).__name__}")
            return EXIT_OK
        tasks = document.get("tasks")
        if isinstance(tasks, list):
            risky = lmd_conservative_risk_types(self._catalog(), tasks)
            if risky:
                self._invalidate_balance_best_effort('task_list:lmd_spending:' + ','.join(risky))
        return EXIT_OK

    def check(self) -> int:
        try:
            return EXIT_OK if self.enabled() else EXIT_DISABLED
        except Exception as error:
            self._log(f"培养状态不可读，按关闭处理: {type(error).__name__}")
            return EXIT_DISABLED

    # -- execute ----------------------------------------------------------

    def execute(self, task_file: Path) -> int:
        try:
            document = read_task_document(task_file)
        except Exception as error:
            self._log(f"无法读取任务配置: {type(error).__name__}")
            return EXIT_USAGE
        tasks = document.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            self._log("effective 任务列表为空，拒绝接管")
            return EXIT_USAGE
        try:
            payload = self._payload()
            settings = payload.get("settings")
            if not isinstance(settings, Mapping):
                raise CultivationError("service.get_payload 缺少 settings")
            settings = dict(settings)
        except Exception as error:
            self._log(f"培养状态不可读，本轮不接管: {type(error).__name__}")
            return EXIT_FAILED
        self._service.set_runtime(self.config_dir, "running", "培养运行已接管本轮日常")
        try:
            return self._execute_tasks(document, tasks, settings, task_file=Path(task_file))
        except StartupFailure as error:
            self._log(f"StartUp 失败，立即停止且不重跑: {error}")
            self._service.set_runtime(self.config_dir, "failed", "startup_failed")
            self._reset_activity_agent_if_running("failed", "StartUp 失败中止")
            return EXIT_STARTUP_FAILED
        except Exception as error:
            detail = str(error).strip().replace("\n", " ")[:200]
            self._log(f"培养编排异常中止，不触发备用关卡: {type(error).__name__}: {detail}")
            self._service.set_runtime(self.config_dir, "failed", f"error:{type(error).__name__}")
            self._reset_activity_agent_if_running("failed", f"运行异常中止: {type(error).__name__}")
            return EXIT_FAILED

    def _execute_tasks(
        self,
        document: Mapping[str, Any],
        tasks: Sequence[Mapping[str, Any]],
        settings: Mapping[str, Any],
        *,
        task_file: Path | None = None,
    ) -> int:
        index = sanity_fight_index(tasks)
        catalog = self._payload().get("catalog") or {}
        if index is None:
            self._log("未发现需要理智的 Fight，本轮按原始任务原样执行")
            # 接管标志会让 runner 跳过全局失效检查，这里必须自己按任务列表失效余额。
            self._invalidate_after_lmd_spending(tasks, "plain", catalog)
            confirmed_at = self._currency(self._payload()).get("confirmed_at")
            result = self._maa_runner.run(tasks, name_prefix="cultivation-plain", document=document)
            self._record_lmd_from_output(
                result.output,
                run_name=result.name,
                catalog=catalog,
                confirmed_at=confirmed_at,
            )
            self._apply_infrast_phase_risk(
                result.output, tasks, failed=result.exit_code != 0
            )
            return self._finish(result.exit_code, "未接管理智作战")

        original_fight = dict(tasks[index])
        head = [dict(task) for task in tasks[:index]]
        tail = [dict(task) for task in tasks[index + 1:]]
        if not any(task.get("type") == "StartUp" for task in head):
            # 不替用户发明启动、也不整轮失败：按原始基线原样执行并明确提示未接管。
            self._log("WARN 前置段没有 StartUp，本轮不接管培养，按原始任务基线执行")
            baseline = [dict(task) for task in tasks]
            self._invalidate_after_lmd_spending(baseline, "baseline", catalog)
            baseline_epoch = self._currency(self._payload()).get("confirmed_at")
            result = self._maa_runner.run(
                baseline, name_prefix="cultivation-baseline", document=document
            )
            if output_reports_startup_failure(result.output):
                raise StartupFailure("基线执行检测到 StartUp 失败")
            self._record_lmd_from_output(
                result.output,
                run_name=result.name,
                catalog=catalog,
                confirmed_at=baseline_epoch,
            )
            self._apply_infrast_phase_risk(
                result.output, baseline, failed=result.exit_code != 0
            )
            return self._finish(result.exit_code, "未接管：前置段缺少 StartUp")

        phase1 = head + [dict(DEPOT_TASK), dict(OPERBOX_TASK)]
        run_started_at = self.started_at or self._now_cn()
        self._invalidate_after_lmd_spending(phase1, "phase1", catalog)
        phase1_epoch = self._currency(self._payload()).get("confirmed_at")
        result = self._maa_runner.run(phase1, name_prefix="cultivation-scan", document=document)
        if output_reports_startup_failure(result.output):
            raise StartupFailure("前置段检测到 StartUp 失败")
        self._record_lmd_from_output(
            result.output,
            run_name=result.name,
            catalog=catalog,
            confirmed_at=phase1_epoch,
        )
        self._apply_infrast_phase_risk(result.output, phase1, failed=result.exit_code != 0)
        if result.exit_code != 0:
            return self._finish(result.exit_code, "前置日常失败")
        inventory = complete_depot(result)
        if inventory is None:
            self._log("WARN 第一段未取得完整 Depot 快照（需 exit=0 且 data 非空），本轮不刷培养材料")
            self._mark_inventory_failed("前置段 Depot 扫描不完整，保留上一次库存")
            self._persist_operbox(
                result.output,
                started_ns=result.started_ns,
                mark_stale_on_failure=True,
                exit_code=result.exit_code,
            )
            return self._run_tail(document, tail, fallback=None, force_failure=True)
        self._service.save_inventory(self.config_dir, inventory)
        self._log(f"库存快照已更新: {len(inventory)} 种物品")

        # 开始刷取前必须同时拿到 Depot 与 OperBox：仅凭旧 goal 练度可能已被手动升级改过。
        if not self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=True,
            exit_code=result.exit_code,
        ):
            self._log("WARN 前置段 OperBox 快照不完整，本轮不刷取培养材料")
            self._service.set_runtime(
                self.config_dir, "idle", "前置 OperBox 不完整：本轮不刷取培养材料"
            )
            return self._run_tail(document, tail, fallback=None, force_failure=True)
        reconcile_failed = False
        try:
            self._reconcile_snapshot(strict=True, fresh_inventory=inventory)
        except CultivationError as error:
            reconcile_failed = True
            self._log(f"WARN {error}，本轮不刷取培养材料")
            if not self._is_activity_agent_active():
                return self._run_tail(document, tail, fallback=None, force_failure=True)
        if not reconcile_failed:
            # 复核可能把目标标记为已完成：先发本轮新达标/齐料提醒，再进入刷取或兜底。
            self._deliver_notifications()

        latest_payload = self._payload()
        settings = dict(latest_payload.get("settings") or settings)
        priority_mode = str(settings.get("priority_mode") or "cultivation_first")
        medicine_mode = str(settings.get("medicine_mode") or "expire_only")
        fallback_mode = str(settings.get("fallback_mode") or "weekly")
        if priority_mode == "activity_first":
            fallback_mode = "weekly"
            settings["fallback_mode"] = "weekly"

        weekly_ctx = self._resolve_weekly_fight(
            original_fight, latest_payload.get("catalog") or {}, task_file=task_file
        )
        expiring_quota = 0
        claimed_drain_started_at: str | datetime | None = None
        if medicine_mode == "expire_only":
            drain = self._claim_medicine_drain(
                priority_mode=priority_mode,
                fresh_inventory=inventory,
                started_at=run_started_at,
            )
            if drain.get("action") == "drain":
                expiring_quota = max(0, int(drain.get("expiring_count") or 0))
                claimed_drain_started_at = run_started_at
                self._log(
                    f"检测到临期清药场次：可用临期理智药额度={expiring_quota}（{drain.get('reason', '')}）"
                )

        final_exit_code = EXIT_FAILED
        try:
            act_state = self._run_activity_agent_if_needed(
                document,
                inventory,
                medicine_mode=medicine_mode,
                expiring_quota=expiring_quota,
            )
            expiring_quota = act_state["remaining_expiring_quota"]
            if reconcile_failed or act_state.get("degraded"):
                final_exit_code = self._run_tail(document, tail, fallback=None, force_failure=True)
                return final_exit_code
            force_takeover = os.environ.get("MAA_ACTIVITY_AGENT_FORCE_TAKEOVER") == "1"
            is_standalone_act_run = bool(
                task_file is not None and "activity-agent-run" in task_file.name
            )
            if act_state.get("stop_after_activity") or (
                force_takeover and settings.get("enabled") is not True
            ):
                tail_fallback = (
                    dict(original_fight)
                    if (
                        not act_state.get("stop_after_activity")
                        and force_takeover
                        and settings.get("enabled") is not True
                        and not is_standalone_act_run
                    )
                    else None
                )
                self._log(
                    f"活动自动代理阶段结束（{act_state.get('reason', 'done')}），直接进入收尾"
                )
                final_exit_code = self._run_tail(
                    document, tail, fallback=tail_fallback, force_failure=False
                )
                return final_exit_code

            pre_state = self._run_pre_activity_if_needed(
                document,
                inventory,
                priority_mode=priority_mode,
                medicine_mode=medicine_mode,
                expiring_quota=expiring_quota,
                weekly_ctx=weekly_ctx,
            )
            expiring_quota = pre_state["remaining_expiring_quota"]
            combined_blocked = [*(act_state.get("blocked") or []), *(pre_state.get("blocked") or [])]
            combined_battles = int(act_state.get("battles") or 0) + int(pre_state.get("battles") or 0)
            if pre_state.get("degraded"):
                final_exit_code = self._run_tail(document, tail, fallback=None, force_failure=True)
                return final_exit_code
            if pre_state.get("stop_after_pre"):
                stop_reason = str(pre_state.get("reason") or "")
                pre_fallback = None
                if (
                    stop_reason == "threshold_incomplete_sanity_exhausted"
                    and medicine_mode != "strict_none"
                ):
                    refreshed_settings = dict((self._payload().get("settings") or settings))
                    pre_fallback = self._fallback_task(
                        refreshed_settings,
                        {
                            "reason": "no_farmable_gap",
                            "batches": 1,
                            "battles": combined_battles,
                            "max_battles": self.limits.max_total_battles,
                            "blocked": combined_blocked,
                            "disabled": False,
                            "degraded": False,
                            "remaining_expiring_quota": expiring_quota,
                        },
                        weekly_ctx=weekly_ctx,
                    )
                stop_note = (
                    "已达本轮作战场次上限"
                    if stop_reason == "pre_activity_battle_cap"
                    else "本轮自然理智已耗尽"
                )
                self._log(
                    f"限时活动保底阶段结束（{stop_reason}），{stop_note}，直接进入收尾"
                )
                final_exit_code = self._run_tail(
                    document, tail, fallback=pre_fallback, force_failure=False
                )
                return final_exit_code

            farming = self._farm(
                document,
                inventory,
                medicine_mode=medicine_mode,
                expiring_quota=expiring_quota,
                initial_blocked=combined_blocked,
                initial_battles=combined_battles,
            )
            refreshed_settings = dict((self._payload().get("settings") or settings))
            fallback = self._fallback_task(
                refreshed_settings, farming, weekly_ctx=weekly_ctx
            )
            self._log(f"培养刷取结束: {farming['reason']}（批次={farming['batches']} 作战额度={farming['battles']}，不含备用本；实际结算见各阶段记录）")
            final_exit_code = self._run_tail(
                document,
                tail,
                fallback=fallback,
                force_failure=bool(farming.get("degraded")),
            )
            return final_exit_code
        finally:
            if claimed_drain_started_at is not None:
                self._finish_medicine_drain(claimed_drain_started_at, final_exit_code)
            elif medicine_mode != "strict_none" or os.environ.get("MAA_ACTIVITY_CLEAR_MEDICINE") == "1":
                self._sync_medicine_evidence_after_run(run_started_at, final_exit_code)

    def _now_cn(self) -> datetime:
        cn_tz = timezone(timedelta(hours=GAME_DAY_OFFSET_HOURS))
        cur = self._now()
        return cur.replace(tzinfo=cn_tz) if cur.tzinfo is None else cur.astimezone(cn_tz)

    def _side_story_map(self, catalog: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        item_map: dict[str, Any] = dict((catalog or {}).get("items") or {})
        try:
            if self.item_file.is_file():
                ext_items = json.loads(self.item_file.read_text(encoding="utf-8-sig"))
                if isinstance(ext_items, dict):
                    for key, val in ext_items.items():
                        if key not in item_map and isinstance(val, dict):
                            item_map[key] = val
        except Exception:
            pass
        activity_data: dict[str, Any] = {}
        try:
            if self.activity_file.is_file():
                loaded = json.loads(self.activity_file.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    activity_data = loaded
            elif self.activity_file == DEFAULT_ACTIVITY_FILE:
                cache_mod = load_sibling("maa_activity_cache")
                try:
                    loaded = cache_mod.get_activity(
                        self.activity_file, config_dir=self.config_dir
                    )[0]
                except TypeError:
                    loaded = cache_mod.get_activity(self.activity_file)[0]
                if isinstance(loaded, dict):
                    activity_data = loaded
        except Exception:
            activity_data = {}
        client_type = _active_client_type_for_config(self.config_dir)
        parser = getattr(self._service_module, "_parse_side_story_stages", None)
        if callable(parser):
            try:
                try:
                    parsed = parser(activity_data, item_map, client_type=client_type)
                except TypeError:
                    parsed = parser(activity_data, item_map)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {}

    def _resolve_weekly_fight(
        self,
        original_fight: Mapping[str, Any],
        catalog: Mapping[str, Any],
        *,
        task_file: Path | None = None,
    ) -> dict[str, Any]:
        now_cn = self._now_cn()
        weekday_key = game_weekday_key(now_cn)
        fight_source: Mapping[str, Any] = original_fight
        if task_file is not None and task_file.name == "daily.toml":
            try:
                weekly_cfg_path = self.config_dir / "weekly-plan.json"
                if weekly_cfg_path.is_file():
                    weekly_cfg = json.loads(weekly_cfg_path.read_text(encoding="utf-8-sig"))
                    if isinstance(weekly_cfg, dict) and weekly_cfg.get("enabled") is True:
                        day_toml = self.config_dir / "tasks" / f"daily-{weekday_key}.toml"
                        if day_toml.is_file():
                            day_doc = read_task_document(day_toml)
                            day_tasks = day_doc.get("tasks") or []
                            day_idx = sanity_fight_index(day_tasks)
                            if day_idx is not None:
                                fight_source = dict(day_tasks[day_idx])
            except Exception:
                fight_source = original_fight

        side_story_map = self._side_story_map(catalog)
        matcher = getattr(self._service_module, "_condition_matches", None)
        base_params = dict(fight_source.get("params") or {})
        base_stage = str(base_params.get("stage") or "").strip()
        eff_params = dict(base_params)
        variants = fight_source.get("variants") or []
        if isinstance(variants, list) and variants and callable(matcher):
            matched = False
            strategy = str(fight_source.get("strategy") or "first")
            for variant in variants:
                if not isinstance(variant, Mapping):
                    continue
                v_params = variant.get("params") if isinstance(variant.get("params"), Mapping) else {}
                v_stage = str(v_params.get("stage") or "").strip()
                if matcher(variant.get("condition"), now_cn, side_story_map, v_stage):
                    eff_params.update(v_params)
                    matched = True
                    if strategy != "merge":
                        break
            if not matched and not base_stage:
                eff_params = {}
        eff_stage = str(eff_params.get("stage") or "").strip()
        meta = side_story_map.get(eff_stage)
        is_open_act = bool(meta and meta["start"] <= now_cn < meta["end"])
        if meta and not is_open_act:
            if base_stage and base_stage != eff_stage:
                eff_stage = base_stage
                meta = side_story_map.get(eff_stage)
                is_open_act = bool(meta and meta["start"] <= now_cn < meta["end"])
                if meta and not is_open_act:
                    eff_stage = ""
                    base_stage = ""
            else:
                eff_stage = ""
                if base_stage in side_story_map:
                    base_stage = ""

        threshold = 80
        try:
            med_cfg_path = self.config_dir / "medicine-plan.json"
            if med_cfg_path.is_file():
                med_cfg = json.loads(med_cfg_path.read_text(encoding="utf-8-sig"))
                if (
                    isinstance(med_cfg, dict)
                    and type(med_cfg.get("threshold")) is int
                    and 0 <= med_cfg["threshold"] <= 9999
                ):
                    threshold = med_cfg["threshold"]
        except Exception:
            threshold = 80

        return {
            "effective_stage": eff_stage or base_stage,
            "base_stage": base_stage or eff_stage,
            "is_activity_stage": is_open_act,
            "activity_item_id": str(meta["item_id"]) if is_open_act and meta else "",
            "activity_item_name": str(meta["item_name"]) if is_open_act and meta else "",
            "activity_threshold": threshold,
            "side_story_map": side_story_map,
        }

    def _claim_medicine_drain(
        self,
        *,
        priority_mode: str,
        fresh_inventory: Mapping[str, int],
        started_at: str | datetime | None = None,
    ) -> dict[str, Any]:
        try:
            med_service = load_sibling("maa_medicine_service")
        except Exception as error:
            self._log(f"WARN 无法加载 maa_medicine_service，跳过临期清药判定: {type(error).__name__}")
            return {"action": "disabled", "expiring_count": 0}
        claimer = getattr(med_service, "claim_cultivation_drain", None)
        if not callable(claimer):
            return {"action": "disabled", "expiring_count": 0}
        try:
            call_kwargs: dict[str, Any] = {
                "now": self._now_cn(),
                "priority_mode": priority_mode,
                "fresh_inventory": dict(fresh_inventory),
                "activity_file": self.activity_file,
                "item_file": self.item_file,
                "log_file": self.asst_log_path,
            }
            if started_at is not None:
                call_kwargs["started_at"] = (
                    started_at.isoformat() if isinstance(started_at, datetime) else str(started_at)
                )
            try:
                result = claimer(str(self.config_dir), **call_kwargs)
            except TypeError:
                call_kwargs.pop("started_at", None)
                result = claimer(str(self.config_dir), **call_kwargs)
            return dict(result) if isinstance(result, Mapping) else {"action": "disabled", "expiring_count": 0}
        except Exception as error:
            self._log(f"WARN 临期清药判定失败，本轮仅用自然理智: {type(error).__name__}: {error}")
            return {"action": "blocked", "expiring_count": 0}

    def _finish_medicine_drain(
        self, started_at: str | datetime, exit_code: int
    ) -> None:
        try:
            med_service = load_sibling("maa_medicine_service")
            finisher = getattr(med_service, "finish", None)
            if not callable(finisher):
                return
            started_str = (
                started_at.isoformat() if isinstance(started_at, datetime) else str(started_at)
            )
            finisher(
                str(self.config_dir),
                started_str,
                int(exit_code),
                log_file=self.asst_log_path,
            )
        except Exception as error:
            self._log(f"WARN 临期清药账本内部收尾失败: {type(error).__name__}")

    def _sync_medicine_evidence_after_run(
        self, started_at: str | datetime, exit_code: int
    ) -> None:
        """Persist fresh TRC observations or deduct blind potion usage via med_service.finish."""
        try:
            med_service = load_sibling("maa_medicine_service")
            read_fn = getattr(med_service, "read_json", None)
            if callable(read_fn):
                cached = read_fn(self.config_dir / "medicine-evidence.json")
                if (
                    isinstance(cached, dict)
                    and cached.get("attempt_started_at")
                    and not read_fn(self.config_dir / "medicine-attempt.json")
                ):
                    return
            self._finish_medicine_drain(started_at, exit_code)
        except Exception as error:
            self._log(f"WARN 理智药期限证据收尾同步失败: {type(error).__name__}")

    def _is_activity_agent_active(self) -> bool:
        if os.environ.get("MAA_ACTIVITY_AGENT_FORCE_TAKEOVER") == "1":
            return True
        try:
            agent = load_sibling("maa_activity_agent")
            st = agent.load_state(self.config_dir)
            return bool((st.get("settings") or {}).get("enabled"))
        except Exception:
            return False

    def _reset_activity_agent_if_running(self, status: str, message: str) -> None:
        try:
            agent = load_sibling("maa_activity_agent")
            st = agent.load_state(self.config_dir)
            if ((st.get("runtime") or {}).get("status")) == "running":
                agent.set_runtime_status(self.config_dir, status, message)
        except Exception:
            pass

    def _recover_screen_after_copilot(self, document: Mapping[str, Any]) -> None:
        dismiss_modal_task = {
            "name": "关闭理智弹窗",
            "type": "Custom",
            "params": {"task_names": ["ActivityAgent@DismissModal", "Stop"]},
        }
        recover_task = startup_task_for_config(
            self.config_dir, start_game_enabled=False, name="界面恢复"
        )
        res_rec = self._maa_runner.run(
            [dismiss_modal_task, recover_task],
            name_prefix="activity-screen-recover",
            document=document,
        )
        if output_reports_startup_failure(res_rec.output):
            raise StartupFailure("活动开荒后界面恢复检测到 StartUp 失败")

    def _run_activity_agent_if_needed(
        self,
        document: Mapping[str, Any],
        inventory: dict[str, int],
        *,
        medicine_mode: str,
        expiring_quota: int,
    ) -> dict[str, Any]:
        remaining_exp = max(0, int(expiring_quota))
        default_ret = {
            "remaining_expiring_quota": remaining_exp,
            "blocked": [],
            "battles": 0,
            "degraded": False,
            "stop_after_activity": False,
            "reason": "not_enabled",
        }
        try:
            agent = load_sibling("maa_activity_agent")
        except Exception:
            return default_ret

        payload = self._payload()
        catalog = payload.get("catalog") or {}
        force_takeover = os.environ.get("MAA_ACTIVITY_AGENT_FORCE_TAKEOVER") == "1"
        force_clear_med = os.environ.get("MAA_ACTIVITY_CLEAR_MEDICINE") == "1"
        try:
            plan = agent.evaluate_event_plan(
                config_dir=self.config_dir,
                catalog=catalog,
                inventory_items=inventory,
                inventory_verified=True,
                resource_dir=self.resource_dir,
                activity_file=self.activity_file,
                now=self._now_cn(),
            )
        except Exception as error:
            self._log(f"WARN 活动自动代理评估跳过: {type(error).__name__}: {error}")
            return default_ret

        ag_settings = plan.get("settings") or {}
        if not ag_settings.get("enabled") and not force_takeover:
            return default_ret
        ev = plan.get("active_event")
        dec = plan.get("decision") or {}
        if not isinstance(ev, Mapping):
            return {**default_ret, "reason": "no_active_event"}
        agent.flush_pending_notifications(self.config_dir, ev, sender=self._sender)
        if ev.get("shop_budget_met"):
            self._log(
                f"活动自动代理：〈{ev.get('name')}〉搬店理智已达标（{ev.get('spent_sanity')}/{ev.get('target_sanity')}），本轮直接交还培养/常驻"
            )
            return {**default_ret, "reason": "budget_met"}
        if dec.get("action") == "entry_keyword_missing":
            self._log(f"WARN {dec.get('reason')}")
            return {**default_ret, "reason": "entry_keyword_missing"}

        blocked_stages: list[str] = []
        battles_used = 0

        # 1) Auto-clear all eligible ordinary-chapter stages (TR + 1..8/9/10) before settling into farming.
        needed_uncleared = list(dec.get("needed_clear_stages") or [])
        if (
            dec.get("action") == "clear_then_farm"
            and ag_settings.get("auto_clear", True)
            and needed_uncleared
        ):
            owned = agent.load_owned_operators(self.config_dir)
            if not owned:
                self._log("WARN 活动自动开荒：干员快照为空，无法校验零助战作业，跳过自动首通")
            else:
                pending_retry_stage = ""
                retried_stages_this_run: set[str] = set()
                max_clear_rounds = max(2, len(needed_uncleared) + 2)
                for _clear_round in range(max_clear_rounds):
                    cur_now = self._now_cn()
                    cur_gday = agent._game_day_cn(cur_now)
                    excluded_cids = set(ev.get("failed_copilot_ids") or [])
                    try:
                        match_res = agent.match_event_copilots(
                            ev,
                            owned,
                            needed_stages=needed_uncleared,
                            exclude_copilot_ids=excluded_cids,
                            config_dir=self.config_dir,
                        )
                    except TypeError:
                        match_res = agent.match_event_copilots(
                            ev,
                            owned,
                            needed_stages=needed_uncleared,
                            exclude_copilot_ids=excluded_cids,
                        )
                    matched_map = match_res.get("matched") or {}
                    net_err_stages = set(match_res.get("network_error_stages") or [])
                    contiguous: list[dict[str, Any]] = []
                    first_unmatched = ""
                    for s in needed_uncleared:
                        scode = str(s.get("code") or "")
                        if scode in matched_map:
                            contiguous.append(matched_map[scode])
                        else:
                            first_unmatched = scode
                            self._log(f"WARN 活动关卡 {scode} 暂未找到 100% 自持干员作业，将在前序通关后停下")
                            break

                    if not contiguous:
                        target_unmatched = pending_retry_stage or first_unmatched
                        is_net_err = bool(
                            match_res.get("network_error")
                            or (target_unmatched and target_unmatched in net_err_stages)
                        )
                        if pending_retry_stage and not is_net_err:
                            agent.record_event_progress(
                                self.config_dir,
                                ev,
                                run_id=f"activity-backup-exhausted-{pending_retry_stage}-{cur_gday}#{self._instance_id}",
                                failed_stage=pending_retry_stage,
                                record_clear_day_failure=True,
                                fail_reason="主作业未满三星且无其他全自持备选作业",
                                now=cur_now,
                                sender=self._sender,
                            )
                        elif first_unmatched and not is_net_err:
                            agent.record_event_progress(
                                self.config_dir,
                                ev,
                                run_id=f"activity-no-guide-{first_unmatched}-{cur_gday}#{self._instance_id}",
                                failed_stage=first_unmatched,
                                record_clear_day_failure=True,
                                fail_reason="PRTS 暂无 100% 自持干员零助战作业",
                                now=cur_now,
                                sender=self._sender,
                            )
                        break

                    # IMPORTANT: Never pass `use_sanity_potion=True` to MaaCore CopilotTask under
                    # `expire_only` because CopilotTask.cpp hardcodes count=999999, expire_days=0!
                    use_clear_med = bool(
                        force_clear_med
                        or ag_settings.get("allow_clear_medicine")
                        or medicine_mode == "cultivation_all"
                    )
                    retry_with_backup = False
                    aborted_clear_loop = False
                    pending_retry_stage = ""

                    # Execute contiguous stages in exact prerequisite order grouped by tutorial vs combat
                    # (e.g. TR-1 -> XX-1..4 -> TR-2 -> XX-5..8) so mid-chapter TR-2 never runs before XX-1.
                    for is_tr_chunk, grp_iter in itertools.groupby(
                        contiguous, key=lambda e: e.get("kind") == "tutorial"
                    ):
                        chunk = list(grp_iter)
                        if not chunk:
                            continue
                        if is_tr_chunk:
                            self._log(
                                f"活动自动开荒（教学关 2 星放行模式）：{[e['stage'] for e in chunk]}"
                            )
                            agent.set_runtime_status(
                                self.config_dir,
                                "running",
                                f"正在推进教学关 {', '.join(e['stage'] for e in chunk)}",
                            )
                            tr_tasks = agent.build_copilot_phase_tasks(
                                str(ev["prefix"]), chunk, use_sanity_potion=False
                            )
                            res_tr = self._maa_runner.run(
                                tr_tasks,
                                name_prefix="activity-clear-tr",
                                document=document,
                                env_extra={"MAA_ACTIVITY_TR_BYPASS": "1"},
                            )
                            if output_reports_startup_failure(res_tr.output):
                                raise StartupFailure("活动教学关阶段检测到 StartUp 失败")
                            tr_core = self._read_fresh_core_log(res_tr.started_ns)
                            parsed_tr = agent.parse_copilot_clear_output(
                                res_tr.output,
                                tr_core,
                                chunk,
                                is_tutorial_bypass=True,
                                exit_code=res_tr.exit_code,
                            )
                            if parsed_tr.get("navigation_failed"):
                                self._log("WARN 活动教学关进图导航未就绪，不拉黑作业且不计熔断，本轮暂停开荒")
                                self._recover_screen_after_copilot(document)
                                aborted_clear_loop = True
                                break
                            failed_tr_st = str(parsed_tr["failed_stage"] or "")
                            failed_tr_cid = next(
                                (
                                    str(e.get("copilot_id") or "")
                                    for e in chunk
                                    if e.get("stage") == failed_tr_st
                                ),
                                "",
                            )
                            already_retried_tr = bool(failed_tr_st and failed_tr_st in retried_stages_this_run)
                            will_retry_tr = bool(
                                failed_tr_st and (not already_retried_tr) and failed_tr_cid
                            )
                            agent.record_event_progress(
                                self.config_dir,
                                ev,
                                run_id=f"{res_tr.name}#{self._instance_id}",
                                added_sanity=0,
                                newly_cleared=parsed_tr["cleared_stages"],
                                failed_stage=failed_tr_st,
                                failed_copilot_id=failed_tr_cid,
                                record_clear_day_failure=bool(failed_tr_st and not will_retry_tr),
                                fail_reason=(
                                    "教学关主备两套作业均未能通关"
                                    if (failed_tr_st and already_retried_tr)
                                    else ("教学关自动作业未能通关" if failed_tr_st else "")
                                ),
                                skip_stage_failure_increment=will_retry_tr,
                                selected_set_id=match_res.get("selected_set_id", ""),
                                selected_set_title=match_res.get("selected_set_title", ""),
                                now=self._now_cn(),
                                sender=self._sender,
                            )
                            if res_tr.exit_code != 0:
                                self._recover_screen_after_copilot(document)
                            if failed_tr_st:
                                if will_retry_tr:
                                    retried_stages_this_run.add(failed_tr_st)
                                    pending_retry_stage = failed_tr_st
                                    self._log(
                                        f"WARN 教学关 {failed_tr_st} 原作业 #{failed_tr_cid} 未通关，自动切换备选作业重试一次"
                                    )
                                    retry_with_backup = True
                                else:
                                    self._log(f"WARN 教学关 {failed_tr_st} 未能通关，今日暂停后续开荒")
                                aborted_clear_loop = True
                                break
                        else:
                            stage_span = (
                                chunk[0]["stage"]
                                if len(chunk) == 1
                                else f"{chunk[0]['stage']}~{chunk[-1]['stage']}"
                            )
                            self._log(
                                f"活动自动开荒：〈{ev.get('name')}〉推进 {stage_span}（共 {len(chunk)} 关，允许吃药={use_clear_med}，零助战三星校验）"
                            )
                            agent.set_runtime_status(
                                self.config_dir,
                                "running",
                                f"正在自动开荒〈{ev.get('name')}〉{stage_span}",
                            )
                            cb_tasks = agent.build_copilot_phase_tasks(
                                str(ev["prefix"]),
                                chunk,
                                use_sanity_potion=use_clear_med,
                            )
                            res_cb = self._maa_runner.run(
                                cb_tasks,
                                name_prefix="activity-clear-combat",
                                document=document,
                            )
                            used_med_cb = used_medicines_from_output(res_cb.output)
                            if remaining_exp > 0 and used_med_cb > 0:
                                remaining_exp = max(0, remaining_exp - used_med_cb)
                            if output_reports_startup_failure(res_cb.output):
                                raise StartupFailure("活动自动开荒阶段检测到 StartUp 失败")
                            cb_core = self._read_fresh_core_log(res_cb.started_ns)
                            parsed_cb = agent.parse_copilot_clear_output(
                                res_cb.output,
                                cb_core,
                                chunk,
                                is_tutorial_bypass=False,
                                exit_code=res_cb.exit_code,
                            )
                            if parsed_cb.get("navigation_failed"):
                                self._log("WARN 活动关卡地图导航未到达，不拉黑作业且不计关卡熔断，本轮暂停开荒")
                                self._recover_screen_after_copilot(document)
                                aborted_clear_loop = True
                                break
                            failed_cb_st = str(parsed_cb["failed_stage"] or "")
                            failed_cb_cid = next(
                                (
                                    str(e.get("copilot_id") or "")
                                    for e in chunk
                                    if e.get("stage") == failed_cb_st
                                ),
                                "",
                            )
                            already_retried_cb = bool(failed_cb_st and failed_cb_st in retried_stages_this_run)
                            will_retry_cb = bool(
                                failed_cb_st and (not already_retried_cb) and failed_cb_cid
                            )
                            cb_fail_reason = (
                                "主备两套自动作业均未满三星"
                                if (failed_cb_st and already_retried_cb)
                                else ("自动抄作业未满三星" if failed_cb_st else "")
                            )
                            agent.record_event_progress(
                                self.config_dir,
                                ev,
                                run_id=f"{res_cb.name}#{self._instance_id}",
                                added_sanity=parsed_cb["spent_sanity"],
                                newly_cleared=parsed_cb["cleared_stages"],
                                failed_stage=failed_cb_st,
                                failed_copilot_id=failed_cb_cid,
                                record_clear_day_failure=bool(failed_cb_st and not will_retry_cb),
                                fail_reason=cb_fail_reason,
                                skip_stage_failure_increment=will_retry_cb,
                                selected_set_id=match_res.get("selected_set_id", ""),
                                selected_set_title=match_res.get("selected_set_title", ""),
                                now=self._now_cn(),
                                sender=self._sender,
                            )
                            battles_used += len(parsed_cb["cleared_stages"])
                            self._log(
                                f"活动自动开荒进度: 新首通={parsed_cb['cleared_stages']} 计入理智={parsed_cb['spent_sanity']} "
                                f"理智耗尽停于={parsed_cb['sanity_stopped_stage'] or '无'} 失败关={failed_cb_st or '无'}"
                            )
                            if res_cb.exit_code != 0:
                                self._recover_screen_after_copilot(document)
                            if parsed_cb["sanity_stopped_stage"]:
                                agent.set_runtime_status(
                                    self.config_dir,
                                    "idle",
                                    f"首通已推完 {', '.join(parsed_cb['cleared_stages']) or '当前可用理智'}，待理智恢复续推 {parsed_cb['sanity_stopped_stage']}",
                                )
                                return {
                                    "remaining_expiring_quota": remaining_exp,
                                    "blocked": blocked_stages,
                                    "battles": battles_used,
                                    "degraded": False,
                                    "stop_after_activity": True,
                                    "reason": f"clear_sanity_exhausted:{parsed_cb['sanity_stopped_stage']}",
                                }
                            if failed_cb_st:
                                if will_retry_cb:
                                    retried_stages_this_run.add(failed_cb_st)
                                    pending_retry_stage = failed_cb_st
                                    self._log(
                                        f"WARN 活动关卡 {failed_cb_st} 原作业 #{failed_cb_cid} 未三星通关，自动切换备选作业重试一次"
                                    )
                                    retry_with_backup = True
                                aborted_clear_loop = True
                                break

                    if (
                        not aborted_clear_loop
                        and not retry_with_backup
                        and first_unmatched
                        and not match_res.get("network_error")
                        and first_unmatched not in net_err_stages
                    ):
                        agent.record_event_progress(
                            self.config_dir,
                            ev,
                            run_id=f"activity-no-guide-{first_unmatched}-{cur_gday}#{self._instance_id}",
                            failed_stage=first_unmatched,
                            record_clear_day_failure=True,
                            fail_reason="PRTS 暂无 100% 自持干员零助战作业",
                            now=self._now_cn(),
                            sender=self._sender,
                        )
                    if not retry_with_backup:
                        break
                    plan = agent.evaluate_event_plan(
                        config_dir=self.config_dir,
                        catalog=catalog,
                        inventory_items=inventory,
                        inventory_verified=True,
                        resource_dir=self.resource_dir,
                        activity_file=self.activity_file,
                        now=self._now_cn(),
                    )
                    ev = plan.get("active_event") or ev
                    dec = plan.get("decision") or {}
                    needed_uncleared = list(dec.get("needed_clear_stages") or [])
                    if not needed_uncleared or dec.get("action") != "clear_then_farm":
                        break

            # Re-evaluate after auto-clear so newly unlocked farm stages can run immediately!
            plan = agent.evaluate_event_plan(
                config_dir=self.config_dir,
                catalog=catalog,
                inventory_items=inventory,
                inventory_verified=True,
                resource_dir=self.resource_dir,
                activity_file=self.activity_file,
                now=self._now_cn(),
            )
            ev = plan.get("active_event") or ev
            dec = plan.get("decision") or {}

        # 2) Auto-farm lowest-net-stock cleared event stage up to target_sanity.
        # If best_overall is still locked (e.g. DS-8 lacked a PRTS guide on hour 1) while an earlier
        # T3 farm stage (e.g. DS-6) IS already unlocked, fall back to farming that unlocked stage!
        if dec.get("action") != "farm" or not dec.get("selected_stage"):
            ready_fallback = next(
                (
                    c
                    for c in (ev.get("candidates") or [])
                    if isinstance(c, Mapping) and not c.get("blocked") and c.get("assumed_unlocked")
                ),
                None,
            )
            if ready_fallback is not None and not ev.get("shop_budget_met"):
                self._log(
                    f"目标最高优关卡暂未解锁，本轮先刷已解锁低库存活动关 {ready_fallback['stage']}（{ready_fallback['item_name']}）"
                )
                dec = {
                    "action": "farm",
                    "selected_stage": ready_fallback["stage"],
                    "selected_item_id": ready_fallback["item_id"],
                    "selected_item_name": ready_fallback["item_name"],
                    "selected_ap_cost": ready_fallback["ap_cost"],
                    "remaining_sanity_budget": ev.get("remaining_sanity", 4000),
                }
            else:
                agent.set_runtime_status(self.config_dir, "idle", str(dec.get("reason") or "未进入活动刷取"))
                return {
                    "remaining_expiring_quota": remaining_exp,
                    "blocked": blocked_stages,
                    "battles": battles_used,
                    "degraded": False,
                    "stop_after_activity": False,
                    "reason": str(dec.get("action") or "skip_farm"),
                }

        act_stage = str(dec["selected_stage"])
        act_item_name = str(dec.get("selected_item_name") or "")
        ap_cost = max(1, int(dec.get("selected_ap_cost", 21) or 21))
        eff_target_sanity = int(ev.get("target_sanity") or ag_settings.get("target_sanity", 4000) or 4000)
        rem_sanity_budget = max(1, int(dec.get("remaining_sanity_budget", eff_target_sanity) or eff_target_sanity))
        budget_times = max(1, (rem_sanity_budget + ap_cost - 1) // ap_cost)
        farm_med = (
            999
            if (medicine_mode == "cultivation_all" or force_clear_med)
            else (remaining_exp if medicine_mode == "expire_only" else 0)
        )
        # Always set medicine_expire_days=1 under `expire_only` (even when farm_med == 0) so
        # MaaCore MedicineCounterTaskPlugin opens the sanity medicine dialog on 0 sanity to rescue
        # <24h expiring potions AND log `init_count medicine` TRC timestamps!
        farm_exp_days = 1 if medicine_mode == "expire_only" and not force_clear_med else 0
        max_cap = max(
            self.limits.max_total_battles,
            remaining_exp * 25 if farm_med > 0 and medicine_mode == "expire_only" else 0,
            150 if farm_med > 0 else 0,
        )
        farm_times = min(budget_times, max_cap)
        confirmed_at = self._currency(self._payload()).get("confirmed_at")

        self._log(
            f"活动净库存优先：锁定 {act_stage}（{act_item_name}，剩余搬店理智额度={rem_sanity_budget}，上限 {farm_times} 战，medicine={farm_med}，expire_days={farm_exp_days}）"
        )
        agent.set_runtime_status(
            self.config_dir,
            "running",
            f"正在刷取低库存活动关 {act_stage}（{act_item_name}）",
        )
        task = fight_task(
            act_stage,
            times=farm_times,
            series=self.limits.series,
            name="活动低库存刷取",
            medicine=farm_med,
            medicine_expire_days=farm_exp_days,
        )
        res_farm = self._maa_runner.run(
            [task, dict(DEPOT_TASK)],
            name_prefix="activity-agent-farm",
            document=document,
        )
        settled = settlement_count(res_farm.output)
        if settled == 0 and res_farm.exit_code != 0:
            farm_core = self._read_fresh_core_log(res_farm.started_ns)
            settled = farm_core.count('"what":"StageDrops"')
        used_med = used_medicines_from_output(res_farm.output)
        if remaining_exp > 0 and used_med > 0:
            remaining_exp = max(0, remaining_exp - used_med)
        battles_used += max(1, settled)
        self._log(
            f"活动低库存刷取结算={settled} 用药={used_med} stage={act_stage} exit={res_farm.exit_code}"
        )
        self._record_lmd_from_output(
            res_farm.output,
            run_name=res_farm.name,
            catalog=catalog,
            confirmed_at=confirmed_at,
        )
        if output_reports_startup_failure(res_farm.output):
            raise StartupFailure(f"活动刷取阶段检测到 StartUp 失败（{act_stage}）")
        fight_err = output_reports_fight_error(res_farm.output)
        if output_reports_device_failure(res_farm.output) or (
            res_farm.exit_code != 0 and not fight_err
        ):
            if settled > 0:
                agent.record_event_progress(
                    self.config_dir,
                    ev,
                    run_id=f"{res_farm.name}#{self._instance_id}",
                    added_sanity=settled * ap_cost,
                    sender=self._sender,
                )
            raise StartupFailure(f"活动刷取阶段疑似设备/连接失败 exit={res_farm.exit_code}（{act_stage}）")

        first_rerun_probe_failed = bool(
            fight_err and settled == 0 and ev.get("is_rerun") and not ev.get("rerun_needs_clear")
        )
        updated_rec = agent.record_event_progress(
            self.config_dir,
            ev,
            run_id=f"{res_farm.name}#{self._instance_id}",
            added_sanity=settled * ap_cost,
            failed_stage="" if first_rerun_probe_failed else (act_stage if (fight_err and settled == 0) else ""),
            rerun_fight_failed=first_rerun_probe_failed,
            sender=self._sender,
        )
        if fight_err:
            if first_rerun_probe_failed:
                self._log(
                    f"WARN 复刻活动关 {act_stage} 尚未解锁代理指挥，已自动标记需自动抄作业开荒（下一轮自动首通）"
                )
            blocked_stages.append(act_stage)
            self._log(f"WARN 活动关卡 {act_stage} 战斗或导航失败，熔断该关并回退培养/常驻关卡")
            agent.set_runtime_status(
                self.config_dir, "idle", f"活动关 {act_stage} 战斗失败，已回退常驻"
            )
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": blocked_stages,
                "battles": battles_used,
                "degraded": False,
                "stop_after_activity": False,
                "reason": "activity_fight_error",
            }

        items = complete_depot(res_farm)
        if items is None:
            self._log(f"WARN 活动刷取 {act_stage} 未取得完整 Depot 快照，本轮停止后续刷取")
            self._mark_inventory_failed("活动刷取 Depot 扫描不完整，保留上一次库存")
            agent.set_runtime_status(self.config_dir, "failed", "活动刷取后仓库扫描不完整")
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": blocked_stages,
                "battles": battles_used,
                "degraded": True,
                "stop_after_activity": True,
                "reason": "depot_incomplete",
            }
        inventory.clear()
        inventory.update(items)
        self._service.save_inventory(self.config_dir, inventory)

        sanity_pair = last_sanity(res_farm.output)
        no_sanity_for_fallback = (
            sanity_pair is not None
            and sanity_pair[0] < 6
            and remaining_exp <= 0
            and medicine_mode != "cultivation_all"
            and not force_clear_med
        )
        total_spent = int(updated_rec.get("spent_sanity", 0) or 0)
        budget_met_now = total_spent >= eff_target_sanity
        agent.set_runtime_status(
            self.config_dir,
            "idle",
            f"已刷 {act_stage} × {settled} 战（累计 {total_spent}/{eff_target_sanity} 理智）",
        )
        if budget_met_now and not no_sanity_for_fallback:
            self._log(
                f"活动搬店理智目标已达成（{total_spent}/{eff_target_sanity}），剩余理智无缝回流培养/常驻关卡"
            )
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": blocked_stages,
                "battles": battles_used,
                "degraded": False,
                "stop_after_activity": False,
                "reason": "activity_budget_met_continue",
            }
        return {
            "remaining_expiring_quota": remaining_exp,
            "blocked": blocked_stages,
            "battles": battles_used,
            "degraded": False,
            "stop_after_activity": True,
            "reason": "activity_farm_done",
        }

    def _run_pre_activity_if_needed(
        self,
        document: Mapping[str, Any],
        inventory: dict[str, int],
        *,
        priority_mode: str,
        medicine_mode: str,
        expiring_quota: int,
        weekly_ctx: Mapping[str, Any],
    ) -> dict[str, Any]:
        remaining_exp = max(0, int(expiring_quota))
        if (
            priority_mode != "activity_first"
            or not weekly_ctx.get("is_activity_stage")
            or not weekly_ctx.get("activity_item_id")
            or not weekly_ctx.get("effective_stage")
        ):
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [],
                "battles": 0,
                "degraded": False,
                "stop_after_pre": False,
                "reason": "not_needed",
            }
        act_stage = str(weekly_ctx["effective_stage"])
        act_item = str(weekly_ctx["activity_item_id"])
        threshold = max(0, int(weekly_ctx.get("activity_threshold", 80)))
        current_stock = int(inventory.get(act_item, 0) or 0)
        if current_stock >= threshold:
            self._log(
                f"限时活动优先：{act_stage} 材料 {act_item} 库存 {current_stock} >= {threshold}，直接进入培养刷取"
            )
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [],
                "battles": 0,
                "degraded": False,
                "stop_after_pre": False,
                "reason": "threshold_already_met",
            }
        need = threshold - current_stock
        pre_med = (
            999
            if medicine_mode == "cultivation_all"
            else (remaining_exp if medicine_mode == "expire_only" else 0)
        )
        pre_exp_days = 1 if medicine_mode == "expire_only" and pre_med > 0 else 0
        pre_times = max(
            self.limits.max_total_battles,
            remaining_exp * 25 if pre_med > 0 and medicine_mode == "expire_only" else 0,
            150 if pre_med > 0 else 0,
        )
        payload = self._payload()
        catalog = payload.get("catalog") or {}
        confirmed_at = self._currency(payload).get("confirmed_at")
        self._log(
            f"限时活动优先：先刷 {act_stage} 补足 {act_item} 缺口 {need}（当前 {current_stock}/{threshold}，medicine={pre_med}，expire_days={pre_exp_days}）"
        )
        task = fight_task(
            act_stage,
            times=pre_times,
            series=self.limits.series,
            name="活动保底作战",
            drops={act_item: need},
            medicine=pre_med,
            medicine_expire_days=pre_exp_days,
        )
        result = self._maa_runner.run(
            [task, dict(DEPOT_TASK)], name_prefix="cultivation-pre-activity", document=document
        )
        settled = settlement_count(result.output)
        used_med = used_medicines_from_output(result.output)
        if remaining_exp > 0 and used_med > 0:
            remaining_exp = max(0, remaining_exp - used_med)
        self._log(
            f"活动保底结算记录={settled} 用药={used_med} stage={act_stage} exit={result.exit_code}"
        )
        self._record_lmd_from_output(
            result.output,
            run_name=result.name,
            catalog=catalog,
            confirmed_at=confirmed_at,
        )
        if output_reports_startup_failure(result.output):
            raise StartupFailure(f"活动保底阶段检测到 StartUp 失败（{act_stage}）")
        fight_err = output_reports_fight_error(result.output)
        if output_reports_device_failure(result.output) or (
            result.exit_code != 0 and not fight_err
        ):
            raise StartupFailure(f"活动保底阶段疑似设备/连接失败 exit={result.exit_code}（{act_stage}）")
        if fight_err:
            self._log(f"WARN 活动保底关卡 {act_stage} 战斗失败，熔断该关卡并转入培养阶段")
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [act_stage],
                "battles": max(1, settled),
                "degraded": False,
                "stop_after_pre": False,
                "reason": "activity_fight_error",
            }
        items = complete_depot(result)
        if items is None:
            self._log(f"WARN 活动保底阶段 {act_stage} 未取得完整 Depot 快照，本轮停止后续刷取")
            self._mark_inventory_failed("活动保底 Depot 扫描不完整，保留上一次库存")
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [],
                "battles": max(1, settled),
                "degraded": True,
                "stop_after_pre": True,
                "reason": "depot_incomplete",
            }
        inventory.clear()
        inventory.update(items)
        self._service.save_inventory(self.config_dir, inventory)
        after_stock = int(inventory.get(act_item, 0) or 0)
        sanity_pair = last_sanity(result.output)
        no_sanity_left = (
            sanity_pair is not None
            and sanity_pair[0] <= 0
            and remaining_exp <= 0
            and medicine_mode != "cultivation_all"
        )
        hit_battle_cap = settled >= pre_times
        if after_stock < threshold:
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [],
                "battles": max(1, settled),
                "degraded": False,
                "stop_after_pre": True,
                "reason": (
                    "pre_activity_battle_cap"
                    if hit_battle_cap and not no_sanity_left
                    else "threshold_incomplete_sanity_exhausted"
                ),
            }
        if no_sanity_left:
            return {
                "remaining_expiring_quota": remaining_exp,
                "blocked": [],
                "battles": max(1, settled),
                "degraded": False,
                "stop_after_pre": True,
                "reason": "sanity_exhausted",
            }
        self._log(
            f"限时活动保底已达标：{act_item} 库存 {after_stock}/{threshold}，剩余理智转入培养缺口"
        )
        return {
            "remaining_expiring_quota": remaining_exp,
            "blocked": [],
            "battles": max(1, settled),
            "degraded": False,
            "stop_after_pre": False,
            "reason": "threshold_reached",
        }

    def _farm(
        self,
        document: Mapping[str, Any],
        inventory: dict[str, int],
        *,
        medicine_mode: str = "expire_only",
        expiring_quota: int = 0,
        initial_blocked: Sequence[str] = (),
        initial_battles: int = 0,
    ) -> dict[str, Any]:
        payload = self._payload()
        catalog = payload.get("catalog") or {}
        plan = payload.get("plan") or {}
        blocked: list[str] = [str(s) for s in initial_blocked if s]
        batches = 0
        battles = max(0, int(initial_battles))
        remaining_expiring_quota = max(0, int(expiring_quota))
        max_battles_used = (
            max(self.limits.max_total_battles, 150)
            if (remaining_expiring_quota > 0 or medicine_mode == "cultivation_all")
            and self.limits == Limits()
            else self.limits.max_total_battles
        )
        no_gain_streak = 0
        consecutive_failures = 0
        disabled = False
        degraded = False
        reason = "goals_ready"

        while True:
            # 每批之前重新取 payload：设置、目标、余额变化都按 service 的最新结果处理。
            payload = self._payload()
            catalog = payload.get("catalog") or {}
            plan = payload.get("plan") or {}
            currency = self._currency(payload)
            cur_settings = payload.get("settings") or {}
            if cur_settings.get("enabled") is not True:
                disabled = True
                reason = "disabled_mid_run"
                break
            cur_med_mode = str(cur_settings.get("medicine_mode") or medicine_mode)
            if cur_med_mode == "strict_none":
                remaining_expiring_quota = 0
            batch_med = (
                999
                if cur_med_mode == "cultivation_all"
                else (remaining_expiring_quota if cur_med_mode == "expire_only" else 0)
            )
            batch_exp_days = (
                1 if cur_med_mode == "expire_only" and batch_med > 0 else 0
            )
            if plan.get("ready") is True:
                reason = "goals_ready"
                # 齐料/新达标提醒必须在兜底开始前发出（服务端按 key 幂等去重）。
                self._deliver_notifications()
                break
            effective_max_batches = (
                max(self.limits.max_batches, 30)
                if batch_med > 0 and self.limits == Limits()
                else self.limits.max_batches
            )
            effective_max_battles = (
                max(self.limits.max_total_battles, 150)
                if batch_med > 0 and self.limits == Limits()
                else max_battles_used
            )
            if effective_max_battles > max_battles_used:
                max_battles_used = effective_max_battles
            if batches >= effective_max_batches:
                reason = "batch_cap"
                break
            if battles + self.limits.batch_times > effective_max_battles:
                reason = "battle_cap"
                break
            target = pick_farm_target(plan, catalog, game_weekday_key(self._now()), blocked)
            if target is None:
                reason = "no_farmable_gap"
                self._deliver_notifications()
                break
            item_id, stage = target
            gap = missing_items(plan).get(item_id) or 0
            gold_id, _gold_name = self._gold_item(catalog)
            is_money = bool(gold_id) and item_id == gold_id
            confirmed_at = currency.get("confirmed_at")
            self._log(
                f"培养批次 {batches + 1}: {stage}（缺 {item_id} × {gap}，medicine={batch_med}）"
            )
            outcome = self._run_batch(
                document,
                stage,
                item_id=item_id,
                gap=gap,
                catalog=catalog,
                confirmed_at=confirmed_at,
                medicine=batch_med,
                medicine_expire_days=batch_exp_days,
            )
            batches += 1
            battles += self.limits.batch_times
            if remaining_expiring_quota > 0 and outcome.used_medicines > 0:
                remaining_expiring_quota = max(0, remaining_expiring_quota - outcome.used_medicines)
            if outcome.startup_failed:
                raise StartupFailure(f"培养批次检测到 StartUp 失败（{stage}）")
            if outcome.device_failure or (outcome.exit_code != 0 and not outcome.fight_error):
                # 设备 / 连接级失败不得当成普通关卡失败继续重试其他本。
                raise StartupFailure(f"培养批次疑似设备/连接失败 exit={outcome.exit_code}（{stage}）")
            if outcome.fight_error:
                blocked.append(stage)
                consecutive_failures += 1
                self._log(f"WARN 关卡 {stage} 战斗失败（exit={outcome.exit_code}），本轮熔断该关卡")
                if consecutive_failures >= self.limits.max_consecutive_failures:
                    reason = "stage_failures"
                    break
                continue
            if outcome.items is None:
                # exit=0 但 Depot 不完整：旧库存不可信，停止培养刷取且不使用备用关卡。
                degraded = True
                reason = "depot_incomplete"
                self._log(f"WARN 关卡 {stage} 未取得完整 Depot 快照，本轮停止培养刷取")
                break
            if is_money and gold_id not in outcome.items:
                # 完整 Depot 未识别龙门币时不能拿掉落日志代替当前余额。
                self._service.save_inventory(self.config_dir, outcome.items)
                self._invalidate_balance("ce_without_depot_balance:" + stage)
                reason = "lmd_unconfirmed"
                break
            consecutive_failures = 0
            # 增益按目标物品真实计量单位判断：龙门币比较前后真实仓库余额，
            # EXP 看作战记录换算出的总经验，其他材料看仓库数量。
            before_items = dict(inventory)
            before_exp = experience_total(catalog, before_items)
            before_balance = currency.get("balance")
            inventory.clear()
            inventory.update(outcome.items)
            self._service.save_inventory(self.config_dir, inventory)
            after_payload = self._payload()
            plan = after_payload.get("plan") or {}
            if is_money:
                after_currency = self._currency(after_payload)
                depot_confirmed = (
                    after_currency.get("available") is True
                    and after_currency.get("balance") == outcome.items.get(gold_id)
                )
                if not depot_confirmed:
                    self._log("WARN 龙门币余额与本轮仓库不一致，本轮余额增益无法确认")
                gained = depot_confirmed and int(after_currency.get("balance") or 0) > int(
                    before_balance or 0
                )
            elif item_id == EXP_ITEM_ID:
                after_exp = experience_total(catalog, outcome.items)
                gained = after_exp > before_exp
                self._log(f"目标经验换算: {before_exp} -> {after_exp}")
            else:
                gained = outcome.items.get(item_id, 0) > before_items.get(item_id, 0)
                if item_id not in outcome.items:
                    self._log(f"WARN 目标材料 {item_id} 不在仓库快照中，按缺料处理")
            if gained:
                no_gain_streak = 0
                self._log(f"关卡 {stage} 完成，目标材料 {item_id} 已增加，按真实 Depot 重算")
            else:
                no_gain_streak += 1
                self._log(f"关卡 {stage} 未让目标材料 {item_id} 增加（连续 {no_gain_streak} 次）")
            if self._sanity_exhausted(outcome, catalog, stage):
                reason = "sanity_exhausted"
                break
            if no_gain_streak >= self.limits.max_no_gain_streak:
                reason = "no_inventory_gain"
                break

        return {
            "reason": reason,
            "batches": batches,
            "battles": battles,
            "max_battles": max_battles_used,
            "plan": plan,
            "blocked": blocked,
            "disabled": disabled,
            "degraded": degraded,
            "remaining_expiring_quota": remaining_expiring_quota,
        }

    def _sanity_exhausted(
        self, outcome: BatchOutcome, catalog: Mapping[str, Any], stage: str
    ) -> bool:
        if outcome.sanity is None:
            return False
        current, _total = outcome.sanity
        entry = catalog_stage_index(catalog).get(stage) or {}
        ap_cost = entry.get("ap_cost")
        if isinstance(ap_cost, int) and ap_cost > 0:
            return current < ap_cost
        return current <= 0

    def _run_batch(
        self,
        document: Mapping[str, Any],
        stage: str,
        *,
        item_id: str = "",
        gap: int = 0,
        catalog: Mapping[str, Any] | None = None,
        confirmed_at: Any = None,
        medicine: int = 0,
        medicine_expire_days: int = 0,
    ) -> BatchOutcome:
        drops = {item_id: int(gap)} if item_id and gap > 0 else None
        task = fight_task(
            stage,
            times=self.limits.batch_times,
            series=self.limits.series,
            drops=drops,
            medicine=medicine,
            medicine_expire_days=medicine_expire_days,
        )
        result = self._maa_runner.run(
            [task, dict(DEPOT_TASK)], name_prefix="cultivation-batch", document=document
        )
        used_med = used_medicines_from_output(result.output)
        self._log(
            f"培养批次结算记录={settlement_count(result.output)} 用药={used_med} stage={stage} exit={result.exit_code}"
        )
        lmd_amounts = self._record_lmd_from_output(
            result.output,
            run_name=result.name,
            catalog=catalog or {},
            confirmed_at=confirmed_at,
        )
        return BatchOutcome(
            stage=stage,
            exit_code=result.exit_code,
            items=complete_depot(result),
            startup_failed=output_reports_startup_failure(result.output),
            fight_error=output_reports_fight_error(result.output),
            device_failure=output_reports_device_failure(result.output),
            sanity=last_sanity(result.output),
            lmd_amounts=lmd_amounts,
            used_medicines=used_med,
        )

    def _resolve_usable_weekly_stage(
        self,
        catalog: Mapping[str, Any],
        weekly_ctx: Mapping[str, Any] | None,
        blocked: Sequence[str],
    ) -> str | None:
        if not isinstance(weekly_ctx, Mapping):
            return None
        now_cn = self._now_cn()
        weekday_key = game_weekday_key(now_cn)
        blocked_set = {str(s) for s in blocked if s}
        side_story_map = weekly_ctx.get("side_story_map")
        if not isinstance(side_story_map, Mapping):
            side_story_map = self._side_story_map(catalog)

        candidates: list[str] = []
        for key in ("effective_stage", "base_stage"):
            val = str(weekly_ctx.get(key) or "").strip()
            if val and val not in candidates:
                candidates.append(val)
        for cand in candidates:
            if cand in blocked_set:
                continue
            meta = side_story_map.get(cand)
            if isinstance(meta, Mapping):
                if meta["start"] <= now_cn < meta["end"]:
                    return cand
                continue
            if usable_stage(catalog, cand, weekday_key, blocked) is not None:
                return cand
        return None

    def _fallback_task(
        self,
        settings: Mapping[str, Any],
        farming: Mapping[str, Any],
        *,
        weekly_ctx: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """只在目标已齐料、无开放可刷缺口或关卡全部熔断时按 fallback_mode 选择兜底关卡。"""

        if farming.get("disabled"):
            self._log("培养已中途关闭，不再使用备用关卡")
            return None
        reason = farming.get("reason")
        if reason not in ("goals_ready", "no_farmable_gap", "stage_failures"):
            return None

        payload = self._payload()
        catalog = payload.get("catalog") or {}
        blocked = farming.get("blocked") or []
        priority_mode = str(settings.get("priority_mode") or "cultivation_first")
        fallback_mode = str(settings.get("fallback_mode") or "weekly")
        if priority_mode == "activity_first":
            fallback_mode = "weekly"

        stage: str | None = None
        weekday_key = game_weekday_key(self._now())
        if fallback_mode == "weekly":
            stage = self._resolve_usable_weekly_stage(catalog, weekly_ctx, blocked)
            if not stage:
                fb_cand = str(settings.get("fallback_stage") or "1-7").strip()
                if fb_cand and usable_stage(catalog, fb_cand, weekday_key, blocked) is not None:
                    self._log(
                        f"当日周计划兜底关卡不可用或已熔断，自动回退备用常驻关卡 {fb_cand}"
                    )
                    stage = fb_cand
                else:
                    self._log("WARN 当日周计划与备用常驻兜底关卡均不可用或已熔断，跳过兜底")
                    return None
        else:
            raw_stage = settings.get("fallback_stage")
            if not isinstance(raw_stage, str) or not raw_stage.strip():
                return None
            cand = raw_stage.strip()
            if usable_stage(catalog, cand, weekday_key, blocked) is None:
                self._log(f"WARN 备用关卡 {cand} 今日不可用或本轮已熔断，跳过")
                return None
            stage = cand

        medicine_mode = str(settings.get("medicine_mode") or "expire_only")
        rem_expiring = max(0, int(farming.get("remaining_expiring_quota") or 0))
        if medicine_mode == "strict_none":
            fallback_med = 0
            fallback_exp_days = 0
        elif medicine_mode == "expire_only" and rem_expiring > 0:
            fallback_med = rem_expiring
            fallback_exp_days = 1
        else:
            fallback_med = 0
            fallback_exp_days = 1

        effective_cap = int(farming.get("max_battles") or self.limits.max_total_battles)
        base_remaining = effective_cap - int(farming.get("battles") or 0)
        remaining = (
            max(base_remaining, fallback_med * 25)
            if fallback_med > 0
            else base_remaining
        )
        if remaining <= 0:
            return None
        mode_desc = "周计划兜底" if fallback_mode == "weekly" else "固定备用关卡"
        self._log(
            f"使用{mode_desc} {stage}（上限 {remaining} 次，medicine={fallback_med}，expire_days={fallback_exp_days}，无石）"
        )
        return fight_task(
            stage,
            times=remaining,
            series=self.limits.series,
            name="备用作战",
            medicine=fallback_med,
            medicine_expire_days=fallback_exp_days,
        )

    def _oper_progress_task(
        self,
        *,
        require_enabled: bool = True,
        include_elite: bool = True,
        include_mastery: bool = True,
        deferred_mastery_out: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        combined_plans: list[dict[str, Any]] = []
        payload: dict[str, Any] = {}
        if include_elite or include_mastery:
            try:
                payload = self._payload()
            except Exception:
                payload = {}
        elite_plans: list[dict[str, Any]] = []
        if include_elite:
            elite_plans = elite_plans_from_payload(
                payload, require_auto_elite=require_enabled
            )
            combined_plans.extend(elite_plans)
        if include_mastery:
            try:
                state = self._service.load_state(self.config_dir)
            except Exception:
                state = {}
            elites_fn = getattr(self._service_module, "owned_operator_elites", None)
            if callable(elites_fn):
                try:
                    operator_elites = elites_fn(payload) or {}
                except Exception:
                    operator_elites = _owned_operator_elites(payload)
            else:
                operator_elites = _owned_operator_elites(payload)
            promoting_to_e2 = {
                (str(item.get("role") or ""), str(item.get("name") or ""))
                for item in elite_plans
                if isinstance(item, Mapping) and item.get("elite") == 2
            }
            deferred_list: list[dict[str, Any]] = (
                deferred_mastery_out if isinstance(deferred_mastery_out, list) else []
            )
            mastery_task = oper_progress_task_from_state(
                state,
                require_enabled=require_enabled,
                operator_elites=operator_elites,
                promoting_to_e2=promoting_to_e2,
                deferred_out=deferred_list,
            )
            if deferred_list:
                desc = "、".join(
                    f"{entry['name']}(精英{entry['elite']})" for entry in deferred_list
                )
                self._log(f"延迟跳过未精 2 专精计划（待精 2 后自动衔接）: {desc}")
            if mastery_task is not None:
                combined_plans.extend(
                    (mastery_task.get("params") or {}).get("plans") or []
                )
        if not combined_plans:
            return None
        has_elite = any("elite" in item for item in combined_plans)
        has_mastery = any("skill_mastery" in item for item in combined_plans)
        if has_elite and has_mastery:
            task_name = "干员精英化与专精"
        elif has_elite:
            task_name = "干员精英化"
        else:
            task_name = "技能专精"
        return {
            "name": task_name,
            "type": "OperProgress",
            "params": {"plans": combined_plans},
        }

    def _record_oper_progress(
        self,
        output: str,
        *,
        started_ns: int = 0,
        submitted_plans: Sequence[Mapping[str, Any]] | None = None,
    ) -> bool:
        try:
            core_log = self._read_fresh_core_log(started_ns)
            details_list, summary = extract_oper_progress_callbacks(output, core_log)
            if not details_list and summary is None:
                return False
            recorded = self._service.record_mastery_results(
                self.config_dir,
                self.catalog_path,
                details_list,
                summary=summary,
                submitted_plans=submitted_plans,
            )
            if recorded:
                self._log(
                    f"技能专精回调已更新: 明细={len(details_list)} 条"
                    + (f" 汇总={summary}" if summary else "")
                )
            return recorded
        except Exception as error:
            self._log(f"WARN 技能专精回调记录失败: {type(error).__name__}")
            return False

    def _fast_mastery_enabled(self) -> bool:
        try:
            state = self._service.load_state(self.config_dir)
        except Exception:
            return False
        mastery = state.get("mastery") if isinstance(state, Mapping) else None
        if not isinstance(mastery, Mapping) or mastery.get("enabled") is not True:
            return False
        fs = mastery.get("fast_schedule")
        return isinstance(fs, Mapping) and fs.get("enabled") is True

    def _has_active_mastery_training(self) -> bool:
        try:
            state = self._service.load_state(self.config_dir)
        except Exception:
            return False
        mastery = state.get("mastery") if isinstance(state, Mapping) else None
        plans = mastery.get("plans") if isinstance(mastery, Mapping) else None
        if not isinstance(plans, list):
            return False
        for plan in plans:
            if not isinstance(plan, Mapping):
                continue
            if not plan.get("enabled", True) or plan.get("completed", False):
                continue
            if plan.get("status") in ("training", "busy"):
                return True
        return False

    def _run_mastery_training_probe(
        self,
        document: Mapping[str, Any],
        *,
        trailing_tasks: Sequence[Mapping[str, Any]] = (),
        include_closedown: bool = False,
    ) -> dict[str, Any] | None:
        """Isolated non-fatal Infrast(Training) OCR probe after Depot/OperBox.

        Guarantees trailing_tasks / CloseDown execute in a guarded fallback even
        if the probe run raises or exits non-zero before CloseDown completes.
        """
        close_tasks: list[dict[str, Any]] = (
            [dict(t) for t in trailing_tasks]
            if trailing_tasks
            else ([closedown_task_for_config(self.config_dir)] if include_closedown else [])
        )
        probe_tasks: list[dict[str, Any]] = [dict(INFRAST_TRAINING_PROBE_TASK), *close_tasks]
        closedown_done = False
        try:
            probe_res = self._maa_runner.run(
                probe_tasks,
                name_prefix="cultivation-mastery-probe",
                document=document,
            )
            closedown_done = probe_res.exit_code == 0
            core_log = self._read_fresh_core_log(probe_res.started_ns)
            sched = load_sibling("maa_mastery_scheduler")
            parsed = sched.parse_infrast_training_probe(core_log, probe_res.output)
            if parsed.get("state") == "time_left":
                self._log(
                    f"训练室计时探针: 剩余 {parsed.get('raw_time')} "
                    f"({parsed.get('remaining_seconds')}s, source={parsed.get('source')})"
                )
            elif parsed.get("state") in ("completed", "idle"):
                self._log(
                    f"训练室计时探针: state={parsed.get('state')} (source={parsed.get('source')})"
                )
            else:
                self._log(
                    f"训练室计时探针未读到有效剩余时长 (exit={probe_res.exit_code})，将使用保守公式估算"
                )
            return parsed
        except Exception as error:
            self._log(f"WARN 训练室计时探针异常（已隔离，不影响主任务）: {type(error).__name__}")
            return None
        finally:
            if close_tasks and not closedown_done:
                try:
                    self._maa_runner.run(
                        close_tasks,
                        name_prefix="cultivation-mastery-close-fallback",
                        document=document,
                    )
                except Exception as close_err:
                    self._log(
                        f"WARN 训练室探针后兜底收尾异常（已忽略）: {type(close_err).__name__}"
                    )

    def _replan_fast_mastery(
        self,
        *,
        probe: Mapping[str, Any] | None = None,
        source: str = "regular_daily",
        busy_wake: bool = False,
    ) -> dict[str, Any] | None:
        try:
            sched = load_sibling("maa_mastery_scheduler")
            fs = sched.replan_after_oper_progress(
                self.config_dir,
                self.catalog_path,
                probe=probe,
                source=source,
                busy_wake=busy_wake,
                resource_dir=self.resource_dir,
                now=self._now(),
                sender=self._sender,
            )
            self._log(
                f"快速专精排程更新: status={fs.get('status')} "
                f"label={fs.get('status_label')} source={fs.get('time_source')}"
            )
            return fs
        except Exception as error:
            self._log(f"WARN 快速专精排程更新失败（已隔离）: {type(error).__name__}")
            return None

    def _run_tail(
        self,
        document: Mapping[str, Any],
        tail: Sequence[Mapping[str, Any]],
        *,
        fallback: Mapping[str, Any] | None,
        force_failure: bool = False,
    ) -> int:
        phase: list[dict[str, Any]] = []
        if fallback is not None:
            phase.append(dict(fallback))
        phase.extend(dict(task) for task in tail)
        oper_task = self._oper_progress_task(require_enabled=True)
        fast_mastery_active = bool(oper_task is not None and self._fast_mastery_enabled())
        # 收尾双扫描必须插在首个 CloseDown 之前：CloseDown 之后游戏已关闭，扫描必然失败。
        closing_tasks = (
            [oper_task, dict(DEPOT_TASK), dict(OPERBOX_TASK)]
            if oper_task is not None
            else [dict(DEPOT_TASK), dict(OPERBOX_TASK)]
        )
        close_index = next(
            (
                index
                for index, task in enumerate(phase)
                if str(task.get("type") or "") == "CloseDown"
            ),
            None,
        )
        trailing_close: list[dict[str, Any]] = []
        if close_index is None:
            phase.extend(closing_tasks)
        elif fast_mastery_active:
            # 快速专精开启时，将 CloseDown 推迟到隔离的训练室探针之后执行，避免游戏提前关闭。
            trailing_close = phase[close_index:]
            phase = phase[:close_index] + closing_tasks
        else:
            # 其它任务相对次序保持原样，只把双扫描提前到 CloseDown 前。
            phase[close_index:close_index] = closing_tasks
        tail_catalog = self._payload().get("catalog") or {}
        self._invalidate_after_lmd_spending(phase, "tail", tail_catalog)
        tail_epoch = self._currency(self._payload()).get("confirmed_at")
        result = self._maa_runner.run(phase, name_prefix="cultivation-tail", document=document)
        self._log(f"收尾作战结算记录={settlement_count(result.output)}（含备用本） exit={result.exit_code}")
        if output_reports_startup_failure(result.output):
            raise StartupFailure("后续日常检测到 StartUp 失败")
        if oper_task is not None:
            self._record_oper_progress(
                result.output,
                started_ns=result.started_ns,
                submitted_plans=(oper_task.get("params") or {}).get("plans"),
            )
        self._record_lmd_from_output(
            result.output,
            run_name=result.name,
            catalog=tail_catalog,
            confirmed_at=tail_epoch,
        )
        self._apply_infrast_phase_risk(result.output, phase, failed=result.exit_code != 0)
        items = complete_depot(result)
        if items is not None:
            self._service.save_inventory(self.config_dir, items)
        else:
            self._log("WARN 最终 Depot 扫描不完整，本轮不发送通知且不覆盖库存")
            self._mark_inventory_failed("tail Depot 扫描不完整，保留上一次库存")
            self._mark_operator_stale("tail_depot_incomplete", result.output)
        trusted = False
        if self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=True,
            exit_code=result.exit_code,
        ):
            # 接管路径的收尾同样复核练度，保证前端看到最新缺口。
            trusted = self._reconcile_snapshot(strict=False, fresh_inventory=items)
        if fast_mastery_active:
            probe: dict[str, Any] | None = None
            if result.exit_code == 0 and self._has_active_mastery_training():
                probe = self._run_mastery_training_probe(
                    document, trailing_tasks=trailing_close
                )
            elif trailing_close:
                try:
                    self._maa_runner.run(
                        trailing_close,
                        name_prefix="cultivation-tail-close",
                        document=document,
                    )
                except Exception:
                    pass
            self._replan_fast_mastery(probe=probe, source="regular_daily")
        # 复核不可信（未拥有/并发修改）或本轮已记失败时，绝不按旧 goal 发齐料通知。
        allow_goals = bool(items is not None and trusted and not force_failure)
        if allow_goals or oper_task is not None:
            self._deliver_notifications(
                include_goals=allow_goals,
                include_uncompleted_goals=self.enabled(),
            )
        exit_code = result.exit_code
        if exit_code == 0 and force_failure:
            # 库存不可信 / 培养刷取未完成：即使后续日常跑通也必须明确失败，不得报 ALL DONE。
            exit_code = EXIT_FAILED
        message = "后续日常完成" if exit_code == 0 else "后续日常失败"
        if force_failure:
            message = "培养扫描未完成，本轮记失败"
        return self._finish(exit_code, message)

    def _mark_operator_stale(
        self, code: str, source_log: str = "", *, message: str | None = None
    ) -> None:
        """扫描不完整时保留旧 snapshot，只写 failed state 让 UI 判定过期。"""

        try:
            module = load_sibling("maa_operator_box")
        except Exception as error:
            self._log(f"WARN 无法加载 maa_operator_box: {type(error).__name__}")
            return
        try:
            module.save_failed_attempt(
                self.config_dir / OPERATOR_STATE_NAME,
                code=code,
                message=message or "收尾扫描未完成，保留上一次完整快照",
                source_log=source_log or "",
            )
        except Exception as error:
            self._log(f"WARN 干员快照过期标记写入失败: {type(error).__name__}")

    def _mark_inventory_failed(self, message: str) -> None:
        """库存扫描失败：保留 items/scanned_at，只把 available 置 false 并记 last_error。"""

        marker = getattr(self._service_module, "mark_inventory_failed", None)
        if not callable(marker):
            self._log("WARN service 未提供 mark_inventory_failed，仅记录日志")
            return
        try:
            marker(str(self.config_dir), str(message)[:200])
        except Exception as error:
            self._log(f"WARN 库存过期标记写入失败: {type(error).__name__}")

    def _read_fresh_core_log(self, started_ns: int) -> str:
        """只读本次执行开始之后更新过的 MaaCore 日志，避免把旧回调当成本轮结果。"""

        if started_ns <= 0:
            return ""
        try:
            stat = self.asst_log_path.stat()
        except OSError:
            return ""
        if stat.st_mtime_ns < started_ns:
            self._log("WARN MaaCore 日志早于本次执行，忽略旧回调")
            return ""
        try:
            text = self.asst_log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        fresh = filter_core_log_since(text, started_ns)
        if not fresh:
            self._log("WARN MaaCore 日志里没有本次执行之后的回调记录")
        return fresh

    def _persist_operbox(
        self,
        output: str,
        *,
        started_ns: int = 0,
        mark_stale_on_failure: bool = False,
        exit_code: int | None = None,
    ) -> bool:
        try:
            module = load_sibling("maa_operator_box")
        except Exception as error:
            self._log(f"WARN 无法加载 maa_operator_box: {type(error).__name__}")
            return False
        try:
            # maa-cli stdout 只给 done=false 时，用本轮更新过的 MaaCore 日志补最终回调。
            core_log = self._read_fresh_core_log(started_ns)
            failure = module.output_reports_operbox_failure(output or "", core_log)
            if failure:
                raise module.OperatorBoxError(
                    "operbox_task_failed",
                    "$",
                    f"OperBox 任务失败（{failure}），未保存干员快照",
                )
            callback, source = module.extract_final_callback_from_sources(output, core_log)
            if exit_code is not None and exit_code != 0:
                runner_status = module.detect_operbox_task_status(output or "")
                core_status = module.detect_core_operbox_task_status(core_log)
                if runner_status != "completed" and core_status != "completed":
                    raise module.OperatorBoxError(
                        "operbox_run_failed",
                        "$",
                        f"OperBox 所在阶段执行失败（exit={exit_code}），未保存干员快照",
                    )
            source_log = output
            if source == "maacore_debug":
                # 与 maa-operator-scan.py 一致：把最终 core 回调追加进证据文本，
                # 让快照的 source_sha256 能追溯到真正的来源而不是只有 stdout。
                source_log = output + (
                    "\n--- MAA_CORE_FINAL_CALLBACK ---\n"
                    + json.dumps(
                        callback, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    )
                )
            module.save_successful_scan(
                self.config_dir / OPERATOR_SNAPSHOT_NAME,
                self.config_dir / OPERATOR_STATE_NAME,
                callback,
                source_log=source_log,
                core_version="",
                resource_version="",
            )
            self._log(f"干员快照已更新（来源={source}）")
            return True
        except module.OperatorBoxError as error:
            self._log(f"WARN 干员快照未更新: {error.code}: {error.message}")
            if mark_stale_on_failure or error.code in {
                "operbox_task_failed",
                "empty_owned_snapshot_rejected",
            }:
                self._mark_operator_stale(
                    error.code or "operbox_callback_incomplete",
                    output,
                    message=error.message,
                )
            return False
        except Exception as error:
            self._log(f"WARN 干员快照未更新: {type(error).__name__}")
            if mark_stale_on_failure:
                self._mark_operator_stale("operbox_callback_incomplete", output)
            return False

    def _reconcile_snapshot(self, *, strict: bool,
                            fresh_inventory: Mapping[str, int] | None = None) -> bool:
        """用新鲜 OperBox 快照校正目标练度（service.reconcile_operator_snapshot）。

        strict=True（开始刷取前）：接口缺失或校验收到的 ValueError 都直接停止本轮培养目标，
        绝不沿用旧 goal 练度继续刷取；strict=False（收尾/独立扫描刷新）只记录日志。

        返回 True 表示本轮练度复核可信（调用方以此作为发送“齐料/达标”通知的前提）；
        返回 False（未拥有、并发修改、接口缺失等）时必须跳过旧 goal 的通知。
        """

        reconcile = getattr(self._service_module, "reconcile_operator_snapshot", None)
        if not callable(reconcile):
            if strict:
                raise CultivationError(
                    "service 未提供 reconcile_operator_snapshot，无法复核目标练度"
                )
            self._log("WARN service 未提供 reconcile_operator_snapshot，跳过练度复核")
            return False
        try:
            outcome = reconcile(str(self.config_dir), str(self.catalog_path))
            changed = outcome.get("changed") if isinstance(outcome, Mapping) else None
            count = len(changed) if isinstance(changed, list) else 0
            if count:
                self._log(f"已按最新干员快照校正 {count} 个目标练度（达标自动标记完成）")
                # These consecutive Depot/OperBox callbacks belong to this same
                # successful scan. Reconciliation invalidates historical money;
                # restore only this scan's warehouse, never a stored old snapshot.
                if fresh_inventory is not None:
                    self._service.save_inventory(self.config_dir, fresh_inventory)
            else:
                self._log("目标练度与最新干员快照一致，无需校正")
            return True
        except ValueError as error:
            if strict:
                raise CultivationError(f"目标练度校正失败: {error}") from error
            self._log(f"WARN 目标练度校正失败（保留旧数据）: {error}")
            return False
        except Exception as error:
            if strict:
                raise CultivationError(
                    f"目标练度校正异常: {type(error).__name__}"
                ) from error
            self._log(f"WARN 目标练度校正异常: {type(error).__name__}")
            return False

    def _deliver_notifications(
        self,
        *,
        include_goals: bool = True,
        include_uncompleted_goals: bool = True,
    ) -> None:
        try:
            try:
                pending = self._service.pending_notifications(
                    self.config_dir,
                    self.catalog_path,
                    include_goals=include_goals,
                    include_uncompleted_goals=include_uncompleted_goals,
                )
            except TypeError:
                pending = self._service.pending_notifications(self.config_dir, self.catalog_path)
        except Exception as error:
            self._log(f"WARN 待通知读取失败: {type(error).__name__}")
            return
        for entry in pending:
            try:
                delivered = bool(self._sender(entry["text"]))
            except Exception:
                delivered = False
            if not delivered:
                self._log("WARN 通知发送失败，保留待通知")
                continue
            try:
                self._service.mark_notified(self.config_dir, entry["key"])
            except Exception as error:
                self._log(f"WARN 通知标记失败: {type(error).__name__}")

    def _finish(self, exit_code: int, message: str) -> int:
        status = "idle" if exit_code == 0 else "failed"
        self._service.set_runtime(self.config_dir, status, message)
        self._reset_activity_agent_if_running(status, message)
        self._log(f"runtime_exit={exit_code} status={status} {message}")
        return exit_code

    def mark_interrupted(self, reason: str) -> None:
        """被信号或 Ctrl-C 打断时落盘 interrupted，避免 runtime 永久停在 running。"""

        self._service.set_runtime(self.config_dir, "interrupted", f"运行被中断: {reason}")
        self._reset_activity_agent_if_running("interrupted", f"运行被中断: {reason}")

    # -- scan / run 入口 --------------------------------------------------

    def scan(self) -> int:
        ensure_scan_task_file(self.config_dir)
        result = self._runner_script.run(SCAN_TASK_NAME, ["--debug"])
        if result.exit_code == LOCK_BUSY_EXIT:
            self._log("任务锁被其他 MAA 任务占用（exit=75），本次扫描未执行")
            return LOCK_BUSY_EXIT
        items = complete_depot(result)
        if items is None:
            self._log("扫描未取得完整 Depot 快照（需 exit=0 且 data 非空），库存未更新")
            self._mark_inventory_failed("独立扫描 Depot 不完整，保留上一次库存")
            return result.exit_code or EXIT_FAILED
        self._service.save_inventory(self.config_dir, items)
        if self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=True,
            exit_code=result.exit_code,
        ):
            # 独立扫描同样复核目标练度，供前端立即看到最新缺口。
            self._reconcile_snapshot(strict=False, fresh_inventory=items)
            self._log(f"库存扫描完成: {len(items)} 种物品")
            return EXIT_OK
        # 库存已保存，但干员扫描没完成：不能报“扫描成功”。
        self._log("WARN 库存已保存，但干员快照未更新，本次扫描按失败返回")
        return EXIT_FAILED

    def run_daily(self) -> int:
        if not self.enabled():
            self._log("培养未启用，拒绝运行")
            return EXIT_DISABLED
        result = self._runner_script.run("daily", ["--debug"])
        if result.exit_code == LOCK_BUSY_EXIT:
            self._log("任务锁被其他 MAA 任务占用（exit=75），本次未启动日常")
        return result.exit_code

    def run_mastery(self) -> int:
        deferred_mastery: list[dict[str, Any]] = []
        oper_task = self._oper_progress_task(
            require_enabled=False,
            include_elite=False,
            include_mastery=True,
            deferred_mastery_out=deferred_mastery,
        )
        if oper_task is None:
            if deferred_mastery:
                desc = "、".join(
                    f"{entry['name']}(精英{entry['elite']})"
                    for entry in deferred_mastery
                )
                msg = (
                    f"待执行的专精干员尚未达到精英 2（{desc}），将待精 2 后自动衔接"
                    "（若已在游戏内手动精二，请先执行库存识别）"
                )
            else:
                msg = "没有待执行的技能专精计划"
            self._log(msg)
            self._service.set_mastery_runtime(self.config_dir, "idle", msg)
            return EXIT_DISABLED
        ensure_mastery_task_file(self.config_dir, oper_task)
        self._service.set_mastery_runtime(
            self.config_dir, "running", "正在执行技能专精与加工站合成"
        )
        result = self._runner_script.run(MASTERY_TASK_NAME, ["--debug"])
        if result.exit_code == LOCK_BUSY_EXIT:
            self._log("任务锁被其他 MAA 任务占用（exit=75），本次技能专精未执行")
            self._service.set_mastery_runtime(
                self.config_dir, "idle", "任务锁忙（其他 MAA 任务运行中），稍后重试"
            )
            return LOCK_BUSY_EXIT
        if output_reports_startup_failure(result.output):
            self._log("WARN 技能专精期间检测到 StartUp 失败")
            self._service.set_mastery_runtime(
                self.config_dir, "failed", "StartUp 启动失败，未进入专精流程"
            )
            return result.exit_code or EXIT_STARTUP_FAILED
        recorded = self._record_oper_progress(
            result.output,
            started_ns=result.started_ns,
            submitted_plans=(oper_task.get("params") or {}).get("plans"),
        )
        items = complete_depot(result)
        if items is not None:
            self._service.save_inventory(self.config_dir, items)
            self._log(f"专精后库存快照已更新: {len(items)} 种物品")
        else:
            self._log("WARN 专精后 Depot 扫描不完整，保留旧库存并标记过期")
            self._mark_inventory_failed("专精执行后 Depot 扫描不完整，保留上一次库存")
            self._invalidate_balance_best_effort("mastery_depot_incomplete")
        if self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=False,
            exit_code=result.exit_code,
        ):
            self._reconcile_snapshot(strict=False, fresh_inventory=items)
        if self._fast_mastery_enabled():
            self._replan_fast_mastery(probe=None, source="manual_mastery")
        self._deliver_notifications(include_goals=False)
        if result.exit_code != 0:
            if not recorded:
                self._service.set_mastery_runtime(
                    self.config_dir,
                    "failed",
                    f"技能专精任务执行失败（exit={result.exit_code}）",
                )
            return result.exit_code
        if not recorded:
            self._service.set_mastery_runtime(
                self.config_dir, "idle", "技能专精任务已执行（未收到进度变更回调）"
            )
        return EXIT_OK

    def execute_mastery_fast(self) -> int:
        """Lightweight scheduled fast-mastery wake-up: StartUp -> OperProgress -> Depot,
        followed by isolated non-fatal Infrast(Training) OCR probe + CloseDown (omits OperBox)."""
        if not self._fast_mastery_enabled():
            self._log("快速专精未启用或总开关关闭，跳过本次轻量唤醒")
            return EXIT_OK
        oper_task = self._oper_progress_task(
            require_enabled=True,
            include_elite=False,
            include_mastery=True,
        )
        if oper_task is None:
            self._log("快速专精唤醒：当前没有待执行的技能专精计划，刷新排程后退出")
            self._replan_fast_mastery(probe=None, source="fast_wake")
            return EXIT_OK

        self._service.set_mastery_runtime(
            self.config_dir, "running", "快速专精自动唤醒：正在衔接技能专精"
        )
        phase = [startup_task_for_config(self.config_dir), oper_task, dict(DEPOT_TASK)]
        document = {"tasks": phase}
        result = self._maa_runner.run(
            phase, name_prefix=MASTERY_FAST_TASK_NAME, document=document
        )
        if output_reports_startup_failure(result.output):
            self._log("WARN 快速专精唤醒期间检测到 StartUp 失败")
            self._service.set_mastery_runtime(
                self.config_dir, "failed", "快速专精唤醒 StartUp 启动失败"
            )
            return EXIT_STARTUP_FAILED
        if result.exit_code != 0 and output_reports_device_failure(result.output):
            self._log(f"WARN 快速专精唤醒期间检测到设备/连接异常 exit={result.exit_code}")
            self._service.set_mastery_runtime(
                self.config_dir, "failed", f"快速专精唤醒设备异常（exit={result.exit_code}）"
            )
            return result.exit_code

        core_log = self._read_fresh_core_log(result.started_ns)
        details_list, summary = extract_oper_progress_callbacks(result.output, core_log)
        busy_only = False
        if details_list:
            detail_enum = getattr(self._service_module, "OPER_PROGRESS_DETAIL_ENUM", {})
            norm_details = [
                detail_enum.get(d.get("result_detail"), str(d.get("result_detail") or ""))
                if type(d.get("result_detail")) is int
                else str(d.get("result_detail") or "")
                for d in details_list
                if isinstance(d, Mapping)
            ]
            busy_only = bool(norm_details) and all(
                code == "TrainingRoomBusy" for code in norm_details
            )

        recorded = False
        if details_list or summary is not None:
            try:
                recorded = bool(
                    self._service.record_mastery_results(
                        self.config_dir,
                        self.catalog_path,
                        details_list,
                        summary=summary,
                        submitted_plans=(oper_task.get("params") or {}).get("plans"),
                    )
                )
                if recorded:
                    self._log(
                        f"技能专精回调已更新: 明细={len(details_list)} 条"
                        + (f" 汇总={summary}" if summary else "")
                    )
            except Exception as error:
                self._log(f"WARN 快速专精回调记录失败: {type(error).__name__}")

        items = complete_depot(result)
        if items is not None:
            self._service.save_inventory(self.config_dir, items)
            self._log(f"快速专精唤醒后库存快照已更新: {len(items)} 种物品")
        else:
            self._log("WARN 快速专精唤醒后 Depot 扫描不完整，保留旧库存并标记过期")
            self._mark_inventory_failed("快速专精唤醒后 Depot 扫描不完整，保留上一次库存")
            self._invalidate_balance_best_effort("mastery_fast_depot_incomplete")

        # Isolated non-fatal Infrast(Training) OCR probe + CloseDown (never poisons Depot!)
        probe: dict[str, Any] | None = None
        if result.exit_code == 0 and (self._has_active_mastery_training() or busy_only):
            probe = self._run_mastery_training_probe(document, include_closedown=True)
        else:
            try:
                self._maa_runner.run(
                    [closedown_task_for_config(self.config_dir)],
                    name_prefix="cultivation-mastery-fast-close",
                    document=document,
                )
            except Exception:
                pass

        fs = self._replan_fast_mastery(
            probe=probe, source="fast_wake", busy_wake=busy_only
        )

        # Deduped single Telegram notification (never spam on silent busy reschedule)
        if not busy_only:
            self._deliver_fast_mastery_notifications(fs)

        if result.exit_code != 0:
            if not recorded:
                self._service.set_mastery_runtime(
                    self.config_dir,
                    "failed",
                    f"快速专精唤醒执行失败（exit={result.exit_code}）",
                )
            return result.exit_code
        if not recorded:
            self._service.set_mastery_runtime(
                self.config_dir, "idle", "快速专精唤醒已执行（未收到进度变更回调）"
            )
        return EXIT_OK

    def _deliver_fast_mastery_notifications(
        self, fast_schedule: Mapping[str, Any] | None
    ) -> None:
        try:
            pending = self._service.pending_notifications(
                self.config_dir,
                self.catalog_path,
                include_goals=False,
                include_uncompleted_goals=False,
            )
        except TypeError:
            try:
                pending = self._service.pending_notifications(
                    self.config_dir, self.catalog_path
                )
            except Exception:
                return
        except Exception:
            return
        if not pending:
            return
        extra_line = ""
        try:
            sched = load_sibling("maa_mastery_scheduler")
            extra_line = sched.format_tg_fast_schedule_line(fast_schedule)
        except Exception:
            extra_line = ""
        for idx, entry in enumerate(pending):
            text = str(entry.get("text") or "")
            if extra_line and idx == len(pending) - 1:
                text = text + "\n" + extra_line
            try:
                delivered = bool(self._sender(text))
            except Exception:
                delivered = False
            if delivered:
                try:
                    self._service.mark_notified(self.config_dir, entry["key"])
                except Exception:
                    pass

    def run_elite(self) -> int:
        oper_task = self._oper_progress_task(
            require_enabled=False,
            include_elite=True,
            include_mastery=False,
        )
        if oper_task is None:
            self._log("没有已就绪可自动晋升的精英化目标")
            self._service.set_runtime(
                self.config_dir, "idle", "没有已就绪可自动晋升的精英化目标"
            )
            return EXIT_DISABLED
        ensure_elite_task_file(self.config_dir, oper_task)
        self._service.set_runtime(
            self.config_dir,
            "running",
            "正在执行干员精英化（含红票买助剂/制造站双芯片/加工站合成）",
        )
        result = self._runner_script.run(ELITE_TASK_NAME, ["--debug"])
        if result.exit_code == LOCK_BUSY_EXIT:
            self._log("任务锁被其他 MAA 任务占用（exit=75），本次精英化未执行")
            self._service.set_runtime(
                self.config_dir, "idle", "任务锁忙（其他 MAA 任务运行中），稍后重试"
            )
            return LOCK_BUSY_EXIT
        if output_reports_startup_failure(result.output):
            self._log("WARN 干员精英化期间检测到 StartUp 失败")
            self._service.set_runtime(
                self.config_dir, "failed", "StartUp 启动失败，未进入精英化流程"
            )
            return result.exit_code or EXIT_STARTUP_FAILED
        recorded = self._record_oper_progress(
            result.output,
            started_ns=result.started_ns,
            submitted_plans=(oper_task.get("params") or {}).get("plans"),
        )
        items = complete_depot(result)
        if items is not None:
            self._service.save_inventory(self.config_dir, items)
            self._log(f"精英化后库存快照已更新: {len(items)} 种物品")
        else:
            self._log("WARN 精英化后 Depot 扫描不完整，保留旧库存并标记过期")
            self._mark_inventory_failed("精英化执行后 Depot 扫描不完整，保留上一次库存")
            self._invalidate_balance_best_effort("elite_depot_incomplete")
            self._mark_operator_stale("elite_depot_incomplete", result.output)
        reconciled = False
        if self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=True,
            exit_code=result.exit_code,
        ):
            reconciled = self._reconcile_snapshot(strict=False, fresh_inventory=items)
        self._deliver_notifications(
            include_goals=bool(items is not None and reconciled),
            include_uncompleted_goals=self.enabled(),
        )
        if result.exit_code != 0:
            self._service.set_runtime(
                self.config_dir,
                "failed",
                f"干员精英化任务执行失败（exit={result.exit_code}）",
            )
            return result.exit_code
        message = (
            "干员精英化已执行并刷新仓库与干员快照"
            if recorded
            else "干员精英化任务已执行（未收到进度变更回调）"
        )
        self._service.set_runtime(self.config_dir, "idle", message)
        return EXIT_OK

    def run_activity(self, *, allow_medicine: bool = False) -> int:
        try:
            agent = load_sibling("maa_activity_agent")
            ev = agent.discover_active_event(
                config_dir=self.config_dir,
                resource_dir=self.resource_dir,
                activity_file=self.activity_file,
                now=self._now_cn(),
            )
        except Exception as error:
            self._log(f"活动自动代理初始化失败: {type(error).__name__}: {error}")
            return EXIT_FAILED
        if ev is None:
            self._log("当前没有开放中的 SideStory 活动，取消执行")
            return EXIT_DISABLED
        task_name = ensure_activity_run_task_file(self.config_dir).stem
        agent.set_runtime_status(
            self.config_dir,
            "running",
            f"正在执行活动代理〈{ev.get('name')}〉" + ("（允许吃药推进）" if allow_medicine else ""),
        )
        result = self._runner_script.run(
            task_name,
            ["--debug"],
            env_extra={
                "MAA_ACTIVITY_AGENT_FORCE_TAKEOVER": "1",
                "MAA_ACTIVITY_CLEAR_MEDICINE": "1" if allow_medicine else "0",
            },
        )
        if result.exit_code == LOCK_BUSY_EXIT:
            self._log("任务锁被其他 MAA 任务占用（exit=75），本次活动代理未执行")
            agent.set_runtime_status(self.config_dir, "idle", "任务锁忙，稍后重试")
        elif result.exit_code != 0:
            self._reset_activity_agent_if_running(
                "failed", f"活动代理执行失败（exit={result.exit_code}）"
            )
        else:
            self._reset_activity_agent_if_running("idle", "活动代理执行完成")
        return result.exit_code

    # -- 每轮收尾扫描 ------------------------------------------------------

    def closing_scan(self, task_file: Path) -> int:
        """每轮正常游戏任务收尾一次：追加 Depot + OperBox 并持久化快照。

        只在一轮游戏任务成功后由 runner 调用（失败/断链/健康检查不会走到这里）。
        扫描失败保留旧快照并标记过期，绝不重跑整轮、也不改变本轮退出码。
        """

        try:
            document = read_task_document(task_file)
        except Exception as error:
            self._log(f"WARN 无法读取任务配置，跳过收尾扫描: {type(error).__name__}")
            return EXIT_OK
        tasks = document.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return EXIT_OK
        if Path(task_file).stem.startswith((MASTERY_TASK_NAME, ELITE_TASK_NAME)) or any(
            str(t.get("type") or "") == "OperProgress"
            for t in tasks
            if isinstance(t, Mapping)
        ):
            self._log("跳过收尾扫描：当前任务本身已包含 OperProgress 与收尾扫描")
            return EXIT_OK
        oper_task = self._oper_progress_task(require_enabled=True)
        # 只扫一遍收尾（StartUp 负责把游戏带回主界面，游戏若仍在前台则直接续接）；
        # 绝不重跑本轮任务链。
        startup_item = startup_task_for_config(self.config_dir)
        if oper_task is not None:
            phase = [
                startup_item,
                oper_task,
                dict(DEPOT_TASK),
                dict(OPERBOX_TASK),
            ]
            self._log("收尾扫描: StartUp + OperProgress + Depot + OperBox（随日常收尾自动推进精英化/专精）")
        else:
            phase = [startup_item, dict(DEPOT_TASK), dict(OPERBOX_TASK)]
            self._log("收尾扫描: StartUp + Depot + OperBox（每轮一次，不重跑整轮）")
        result = self._maa_runner.run(
            phase, name_prefix="cultivation-closing", document=document
        )
        if output_reports_startup_failure(result.output):
            self._log("WARN 收尾扫描期间检测到 StartUp 失败，保留旧快照")
            self._mark_inventory_failed("收尾扫描期间 StartUp 失败，保留上一次库存")
            self._mark_operator_stale("closing_startup_failed", result.output)
            return EXIT_OK
        if oper_task is not None:
            self._record_oper_progress(
                result.output,
                started_ns=result.started_ns,
                submitted_plans=(oper_task.get("params") or {}).get("plans"),
            )
        items = complete_depot(result)
        if items is not None:
            self._service.save_inventory(self.config_dir, items)
            self._log(f"收尾库存快照已更新: {len(items)} 种物品")
        else:
            self._log("WARN 收尾 Depot 扫描不完整，保留旧库存并标记过期")
            self._mark_inventory_failed("收尾 Depot 扫描不完整，保留上一次库存")
            self._mark_operator_stale("closing_depot_incomplete", result.output)
            self._service.set_runtime(
                self.config_dir, "idle", "收尾扫描不完整：库存/干员快照保留旧值并标记过期"
            )
        reconciled = False
        if self._persist_operbox(
            result.output,
            started_ns=result.started_ns,
            mark_stale_on_failure=True,
            exit_code=result.exit_code,
        ):
            # 收尾后同步校正目标练度（手动升级过就顺势改缺口；达标记完成）。
            reconciled = self._reconcile_snapshot(strict=False, fresh_inventory=items)
        if oper_task is not None and self._fast_mastery_enabled():
            probe: dict[str, Any] | None = None
            if result.exit_code == 0 and self._has_active_mastery_training():
                probe = self._run_mastery_training_probe(document)
            self._replan_fast_mastery(probe=probe, source="regular_daily")
        if reconciled or oper_task is not None:
            self._deliver_notifications(
                include_goals=reconciled,
                include_uncompleted_goals=self.enabled(),
            )
        return EXIT_OK


def ensure_scan_task_file(config_dir: Path) -> Path:
    """写入 StartUp + Depot + OperBox 扫描任务文件（内容一致则不重写）。"""

    path = Path(config_dir) / "tasks" / f"{SCAN_TASK_NAME}.toml"
    text = dump_document(
        {"tasks": [startup_task_for_config(Path(config_dir)), dict(DEPOT_TASK), dict(OPERBOX_TASK)]}
    )
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    write_text_atomic(path, text)
    return path


def ensure_mastery_task_file(config_dir: Path, oper_task: Mapping[str, Any]) -> Path:
    """写入 StartUp + OperProgress + Depot + OperBox 专精任务文件。"""

    path = Path(config_dir) / "tasks" / f"{MASTERY_TASK_NAME}.toml"
    text = dump_document(
        {
            "tasks": [
                startup_task_for_config(Path(config_dir)),
                dict(oper_task),
                dict(DEPOT_TASK),
                dict(OPERBOX_TASK),
            ]
        }
    )
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    write_text_atomic(path, text)
    return path


def ensure_elite_task_file(config_dir: Path, oper_task: Mapping[str, Any]) -> Path:
    """写入 StartUp + OperProgress + Depot + OperBox 干员精英化任务文件。"""

    path = Path(config_dir) / "tasks" / f"{ELITE_TASK_NAME}.toml"
    text = dump_document(
        {
            "tasks": [
                startup_task_for_config(Path(config_dir)),
                dict(oper_task),
                dict(DEPOT_TASK),
                dict(OPERBOX_TASK),
            ]
        }
    )
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    write_text_atomic(path, text)
    return path


def ensure_activity_run_task_file(config_dir: Path) -> Path:
    """写入手动活动开荒与低库存刷取任务文件（经 maa-run.sh 接管设备准备与收尾）。"""

    path = Path(config_dir) / "tasks" / "cultivation-activity-agent-run.toml"
    text = dump_document(
        {
            "tasks": [
                startup_task_for_config(Path(config_dir)),
                fight_task("1-7", times=99, series=1, name="理智作战"),
                {"name": "领取奖励", "type": "Award", "params": {"award": True}},
                closedown_task_for_config(Path(config_dir)),
            ]
        }
    )
    try:
        if path.read_text(encoding="utf-8") == text:
            return path
    except OSError:
        pass
    write_text_atomic(path, text)
    return path


def resolve_config_dir(task_file: Path | None = None, explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit)
    env_dir = os.environ.get("MAA_CONFIG_DIR")
    if env_dir:
        return Path(env_dir)
    try:
        completed = subprocess.run(
            [shutil.which(MAA_CLI) or MAA_CLI, "dir", "config"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        resolved = completed.stdout.strip()
        if resolved:
            return Path(resolved)
    except (OSError, subprocess.SubprocessError):
        pass
    if task_file is not None:
        path = Path(task_file)
        if path.parent.name == "tasks":
            return path.parent.parent
        return path.parent
    return DEFAULT_CONFIG_DIR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="培养目标运行编排")
    parser.add_argument(
        "--mode",
        required=True,
        choices=(
            "check",
            "execute",
            "execute-mastery-fast",
            "scan",
            "run",
            "mastery",
            "elite",
            "activity-run",
            "activity-run-medicine",
            "invalidate-for-task",
            "closing-scan",
        ),
        help=(
            "check=是否启用；execute=runner 接管执行；scan=扫描库存；run=立即运行日常；"
            "mastery=立即执行技能专精与加工站合成；"
            "elite=立即执行已齐料干员精英化（含红票买助剂/制造站双芯片/加工站合成）；"
            "invalidate-for-task=未接管路径运行前保守失效龙门币余额；"
            "closing-scan=每轮游戏任务收尾刷新干员与库存快照"
        ),
    )
    parser.add_argument("--task-file", help="execute / invalidate-for-task 读取的 effective TOML")
    parser.add_argument("--config-dir", help="MAA 配置目录（默认 maa dir config）")
    parser.add_argument(
        "--catalog-path",
        help="培养索引 JSON（默认脚本目录下的 maa-cultivation-data.json）",
    )
    parser.add_argument(
        "--started-at",
        help="本轮任务启动时刻 ISO-8601（避免 phase1 耗时超 30m 错过 02:00 临期清药窗口）",
    )
    parser.add_argument("--debug", action="store_true", help="以 debug 级别运行 MAA")
    return parser


def main(argv: Sequence[str] | None = None, **overrides: Any) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    config_dir = resolve_config_dir(
        Path(args.task_file) if args.task_file else None, args.config_dir
    )
    options: dict[str, Any] = {"config_dir": config_dir}
    if args.catalog_path:
        options["catalog_path"] = args.catalog_path
    if args.started_at:
        options["started_at"] = args.started_at
    if args.debug:
        options["env_extra"] = {"MAA_LOG": "debug"}
    options.update(overrides)

    if args.mode == "invalidate-for-task":
        if not args.task_file:
            return EXIT_USAGE
        # 非培养用户零成本：state 不存在就直接返回，不导入 service、不读 catalog。
        if not (Path(config_dir) / "cultivation" / "state.json").is_file():
            return EXIT_OK
        try:
            return CultivationRuntime(**options).invalidate_for_task(Path(args.task_file))
        except Exception as error:
            sys.stderr.write(
                f"[CULTIVATION] 余额失效检查跳过: {type(error).__name__}\n"
            )
            return EXIT_OK

    try:
        runtime = CultivationRuntime(**options)
    except Exception as error:
        sys.stderr.write(f"[CULTIVATION] 初始化失败: {type(error).__name__}\n")
        return EXIT_DISABLED if args.mode == "check" else EXIT_FAILED
    if args.mode == "check":
        return runtime.check()
    runtime.install_signal_forwarding()
    try:
        if args.mode == "execute":
            if not args.task_file:
                sys.stderr.write("[CULTIVATION] execute 需要 --task-file\n")
                return EXIT_USAGE
            return runtime.execute(Path(args.task_file))
        if args.mode == "execute-mastery-fast":
            return runtime.execute_mastery_fast()
        if args.mode == "scan":
            return runtime.scan()
        if args.mode == "mastery":
            return runtime.run_mastery()
        if args.mode == "elite":
            return runtime.run_elite()
        if args.mode in ("activity-run", "activity-run-medicine"):
            return runtime.run_activity(allow_medicine=(args.mode == "activity-run-medicine"))
        if args.mode == "closing-scan":
            if not args.task_file:
                return EXIT_USAGE
            return runtime.closing_scan(Path(args.task_file))
        return runtime.run_daily()
    except SystemExit:
        runtime.mark_interrupted("signal")
        raise
    except KeyboardInterrupt:
        runtime.mark_interrupted("keyboard_interrupt")
        return EXIT_TIMEOUT


if __name__ == "__main__":
    raise SystemExit(main())
