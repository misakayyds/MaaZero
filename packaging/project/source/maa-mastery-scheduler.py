#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thin CLI entrypoint for the independent Fast Mastery V1 scheduler."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import maa_cultivation_service as service  # noqa: E402
import maa_mastery_scheduler as scheduler  # noqa: E402


QUIET_NOOP_ACTIONS = frozenset({
    "disabled",
    "not_due",
    "coalesced",
    "already_running",
    "scheduler_lock_busy",
})


def _now_local() -> datetime:
    return datetime.now().astimezone()


def _should_print_tick_result(
    result: Mapping[str, Any],
    *,
    quiet_noop: bool,
    now_dt: datetime | None = None,
) -> bool:
    if not quiet_noop:
        return True
    action = str(result.get("action") or "")
    exit_code = result.get("exit_code")
    if type(exit_code) is not int or exit_code != 0 or action not in QUIET_NOOP_ACTIONS:
        return True
    current = now_dt if now_dt is not None else _now_local()
    return current.minute == 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MAA 快速专精独立调度器")
    parser.add_argument(
        "command",
        choices=("tick", "status", "replan", "cancel"),
        help="tick=cron 定时检查并按需唤醒；status=输出当前排程状态；replan=离线重算；cancel=取消本次唤醒",
    )
    parser.add_argument(
        "--config-dir",
        default=str(scheduler.DEFAULT_CONFIG_DIR),
        help="MAA 配置目录（默认读取 MAA_CONFIG_DIR 或 ~/.config/maa）",
    )
    parser.add_argument(
        "--catalog-path",
        default=str(scheduler.DEFAULT_CATALOG_PATH),
        help="培养索引 JSON 路径",
    )
    parser.add_argument(
        "--resource-dir",
        default=str(scheduler.DEFAULT_RESOURCE_DIR),
        help="MaaResource 目录（读取 infrast.json）",
    )
    parser.add_argument(
        "--runner-script",
        default=str(scheduler.DEFAULT_RUNNER_SCRIPT),
        help="maa-run.sh 路径",
    )
    parser.add_argument(
        "--scheduler-lock",
        default=str(scheduler.DEFAULT_SCHEDULER_LOCK),
        help="调度器独立锁路径",
    )
    parser.add_argument(
        "--task-lock",
        default=str(scheduler.DEFAULT_TASK_LOCK),
        help="maa-run.sh 任务锁路径",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅评估不拉起游戏（仅对 tick 生效）",
    )
    parser.add_argument(
        "--quiet-noop",
        action="store_true",
        help="无操作 tick 仅在整点输出心跳（仅对 tick 生效）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    config_dir = Path(args.config_dir)
    catalog_path = Path(args.catalog_path)
    resource_dir = Path(args.resource_dir)

    if args.command == "tick":
        tick_now = _now_local()
        result = scheduler.tick(
            config_dir=config_dir,
            catalog_path=catalog_path,
            resource_dir=resource_dir,
            runner_script=Path(args.runner_script),
            scheduler_lock_path=Path(args.scheduler_lock),
            task_lock_path=Path(args.task_lock),
            dry_run=bool(args.dry_run),
        )
        if _should_print_tick_result(
            result,
            quiet_noop=bool(args.quiet_noop),
            now_dt=tick_now,
        ):
            print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.command == "status":
        state = service.load_state(str(config_dir))
        view = scheduler.public_fast_schedule(state.get("mastery"))
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return 0

    if args.command == "replan":
        payload = service.update_mastery_schedule(
            str(config_dir),
            str(catalog_path),
            {"action": "replan"},
            resource_dir=resource_dir,
        )
        print(
            json.dumps(
                (payload.get("mastery") or {}).get("fast_schedule") or {},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "cancel":
        payload = service.update_mastery_schedule(
            str(config_dir),
            str(catalog_path),
            {"action": "cancel"},
            resource_dir=resource_dir,
        )
        print(
            json.dumps(
                (payload.get("mastery") or {}).get("fast_schedule") or {},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
