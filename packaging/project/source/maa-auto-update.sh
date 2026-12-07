#!/bin/bash
# ============================================
# MAA 自动更新脚本
# 作用: 自动检查并更新 maa-cli, MaaCore 以及资源
# ============================================
set -uo pipefail

MAA_HOME="${MAA_HOME:-/root/maa-scripts}"
MAA_CONFIG_DIR="${MAA_CONFIG_DIR:-/root/.config/maa}"
MAA_DATA_DIR="${MAA_DATA_DIR:-/root/.local/share/maa}"
MAA_STATE_DIR="${MAA_STATE_DIR:-/root/.local/state/maa}"
MAA_CACHE_DIR="${MAA_CACHE_DIR:-/root/.cache/maa}"
MAA_LOG_DIR="${MAA_LOG_DIR:-/var/log/maa}"
export MAA_HOME MAA_CONFIG_DIR MAA_DATA_DIR MAA_STATE_DIR MAA_CACHE_DIR MAA_LOG_DIR
export PATH="${HOME}/.local/bin:${MAA_HOME}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export LANG="${LANG:-en_US.UTF-8}"
export PYTHONDONTWRITEBYTECODE=1

resolve_core_channel() {
    if [[ -n "${MAA_CORE_CHANNEL:-}" ]]; then
        printf '%s' "$MAA_CORE_CHANNEL"
        return 0
    fi
    local detected=""
    if [[ -f "$MAA_CONFIG_DIR/cli.toml" ]]; then
        detected=$(python3 - "$MAA_CONFIG_DIR/cli.toml" 2>/dev/null <<'PY' || true
import pathlib
import sys
import tomllib

p = pathlib.Path(sys.argv[1])
try:
    data = tomllib.loads(p.read_text("utf-8"))
    ch = str(data.get("core", {}).get("channel", "")).strip().lower()
    if ch in {"stable", "beta", "alpha"}:
        print(ch)
except Exception:
    pass
PY
        )
    fi
    printf '%s' "${detected:-stable}"
}

LOG_DIR="$MAA_LOG_DIR"
LOG_FILE="$LOG_DIR/update-$(date +%Y%m%d-%H%M%S).log"
LOCK_FILE="/tmp/maa-task.lock"
UPDATE_TIMEOUT="${MAA_UPDATE_TIMEOUT:-30m}"
UPDATE_MARKER="$LOG_DIR/last-update-ok"
UPDATE_RETRIES=2
UPDATE_RETRY_DELAY=20
SCHEDULE_CONTROL_SCRIPT="${MAA_SCHEDULE_CONTROL_SCRIPT:-$MAA_HOME/maa_schedule_control.py}"
MAA_RT_HTTP_PROXY=""
MAA_RT_GITHUB_MIRROR=""
if [[ -f "$SCHEDULE_CONTROL_SCRIPT" ]]; then
    if _rt_env=$(python3 "$SCHEDULE_CONTROL_SCRIPT" env --config-dir "$MAA_CONFIG_DIR" 2>/dev/null); then
        eval "$_rt_env"
    fi
fi
if [[ -n "${MAA_RT_HTTP_PROXY:-}" ]]; then
    export HTTP_PROXY="$MAA_RT_HTTP_PROXY" HTTPS_PROXY="$MAA_RT_HTTP_PROXY"
    export http_proxy="$MAA_RT_HTTP_PROXY" https_proxy="$MAA_RT_HTTP_PROXY"
    export NO_PROXY="127.0.0.1,localhost,::1" no_proxy="127.0.0.1,localhost,::1"
fi
if [[ -n "${MAA_RT_GITHUB_MIRROR:-}" ]]; then
    export MAA_RT_GITHUB_MIRROR
fi
DEFAULT_RESOURCE_TARBALL_URL="https://codeload.github.com/MaaAssistantArknights/MaaResource/tar.gz/refs/heads/main"
if [[ -z "${MAA_RESOURCE_TARBALL_URL:-}" && -n "${MAA_RT_GITHUB_MIRROR:-}" ]]; then
    RESOURCE_TARBALL_URL="${MAA_RT_GITHUB_MIRROR%/}/$DEFAULT_RESOURCE_TARBALL_URL"
else
    RESOURCE_TARBALL_URL="${MAA_RESOURCE_TARBALL_URL:-$DEFAULT_RESOURCE_TARBALL_URL}"
fi
RESOURCE_DIR="${MAA_RESOURCE_DIR:-$MAA_DATA_DIR/resource}"
RESOURCE_CLONE_DIR="${MAA_RESOURCE_CLONE_DIR:-$MAA_DATA_DIR/MaaResource/resource}"
RESOURCE_OVERLAY_SCRIPT="${MAA_RESOURCE_OVERLAY_SCRIPT:-$MAA_HOME/maa-resource-overlay.sh}"
CLI_TOML_CHANNEL="$(MAA_CORE_CHANNEL="" resolve_core_channel)"
MAA_CORE_CHANNEL="$(resolve_core_channel)"
MAA_UPDATE_TEST_TIME="${MAA_UPDATE_TEST_TIME:-0}"

# === 锁保护 (防止更新与运行任务抢占) ===
if [[ "${FLOCKER:-}" != "$LOCK_FILE" ]]; then
    env FLOCKER="$LOCK_FILE" flock -n -E 75 -o "$LOCK_FILE" "$0" "$@"
    ec=$?
    if [[ "$ec" -eq 75 ]]; then
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] 已有 MAA 更新或任务正在运行，跳过本次更新"
        exit 0
    fi
    exit "$ec"
fi

mkdir -p "$LOG_DIR"

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$msg" | tee -a "$LOG_FILE"
}

trim_log_file() {
    local f="$1"
    local max_lines="$2"
    local keep_lines="$3"
    local count tmp
    [[ -f "$f" ]] || return 0
    count=$(wc -l < "$f" 2>/dev/null | tr -d '[:space:]')
    [[ "$count" =~ ^[0-9]+$ ]] || return 0
    if (( count > max_lines )); then
        tmp="${f}.trim.$$"
        if tail -n "$keep_lines" "$f" > "$tmp" 2>/dev/null; then
            mv -f "$tmp" "$f" 2>/dev/null || rm -f "$tmp" 2>/dev/null || true
        else
            rm -f "$tmp" 2>/dev/null || true
        fi
    fi
}

prune_maa_cli_cache() {
    local cache_dir="${MAA_CACHE_DIR:-/root/.cache/maa}"
    [[ -d "$cache_dir" ]] || return 0

    rm -f -- \
        "$cache_dir"/MAA-v*.tar.gz.partial \
        "$cache_dir"/maa_cli-v*.tar.gz.partial \
        "$cache_dir"/maa-cli-*.tar.gz.partial 2>/dev/null || true

    local old_file
    while IFS= read -r old_file; do
        [[ -n "$old_file" && -f "$old_file" ]] || continue
        rm -f -- "$old_file" 2>/dev/null || true
    done < <({ ls -1t "$cache_dir"/MAA-v*-linux-aarch64.tar.gz 2>/dev/null || true; } | tail -n +3)

    while IFS= read -r old_file; do
        [[ -n "$old_file" && -f "$old_file" ]] || continue
        rm -f -- "$old_file" 2>/dev/null || true
    done < <({ ls -1t "$cache_dir"/maa_cli-v*-*.tar.gz 2>/dev/null || true; } | tail -n +3)
}

cache_progress_summary() {
    python3 - "$MAA_CACHE_DIR" 2>/dev/null <<'PY' || true
import pathlib
import sys

cache_dir = pathlib.Path(sys.argv[1])
if not cache_dir.is_dir():
    raise SystemExit(0)
files = [p for p in cache_dir.rglob("*") if p.is_file()]
if not files:
    raise SystemExit(0)
newest = max(files, key=lambda p: p.stat().st_mtime)
size_mb = newest.stat().st_size / (1024 * 1024)
if size_mb >= 0.1:
    print(f"{newest.name} {size_mb:.1f} MiB")
PY
}

run_with_timeout() {
    local label="$1"
    shift
    local start_ts=$SECONDS
    local monitor_pid=""

    log "$label"
    (
        trap 'exit 0' TERM INT
        tick=0
        while sleep 1 </dev/null >/dev/null 2>&1; do
            tick=$((tick + 1))
            (( tick % 15 == 0 )) || continue
            elapsed=$(( SECONDS - start_ts ))
            cache_info=$(cache_progress_summary)
            if [[ -n "$cache_info" ]]; then
                log "⏳ 正在执行（已耗时 ${elapsed}s，缓存文件: ${cache_info}）..."
            else
                log "⏳ 正在执行（已耗时 ${elapsed}s）..."
            fi
        done
    ) &
    monitor_pid=$!

    "$@" 2>&1 | tr '\r' '\n' | tee -a "$LOG_FILE"
    local ec=${PIPESTATUS[0]}

    if [[ -n "$monitor_pid" ]]; then
        kill "$monitor_pid" 2>/dev/null || true
        wait "$monitor_pid" 2>/dev/null || true
    fi
    return "$ec"
}

sync_resource_from_clone() {
    if [[ ! -d "$RESOURCE_CLONE_DIR" ]]; then
        log "未找到 MaaResource clone 资源目录，跳过 clone 同步: $RESOURCE_CLONE_DIR"
        return 0
    fi

    log "同步 MaaResource clone 到运行资源目录..."
    mkdir -p "$RESOURCE_DIR"
    if cp -a "$RESOURCE_CLONE_DIR"/. "$RESOURCE_DIR"/ >> "$LOG_FILE" 2>&1; then
        if ! apply_navigation_overlay "$RESOURCE_CLONE_DIR"; then
            log "❌ 导航覆盖层应用失败"
            return 1
        fi
        log "✅ 运行资源目录已同步: $RESOURCE_DIR"
        return 0
    fi

    log "❌ 运行资源目录同步失败"
    return 1
}

apply_navigation_overlay() {
    local source_dir="${1:-$RESOURCE_CLONE_DIR}"
    if [[ ! -x "$RESOURCE_OVERLAY_SCRIPT" ]]; then
        log "未找到导航覆盖层脚本，跳过: $RESOURCE_OVERLAY_SCRIPT"
        return 0
    fi

    log "检查官方主仓导航覆盖层..."
    LOG_FILE="$LOG_FILE" RESOURCE_DIR="$RESOURCE_DIR" RESOURCE_SOURCE_DIR="$source_dir" "$RESOURCE_OVERLAY_SCRIPT"
}

log_resource_versions() {
    python3 - "$RESOURCE_DIR/version.json" "$RESOURCE_CLONE_DIR/version.json" >> "$LOG_FILE" 2>&1 <<'PY' || true
import json
import sys
from pathlib import Path

for label, path in (("runtime", Path(sys.argv[1])), ("clone", Path(sys.argv[2]))):
    try:
        data = json.loads(path.read_text("utf-8"))
        activity = data.get("activity", {}).get("name", "unknown")
        gacha = data.get("gacha", {}).get("pool", "unknown")
        updated = data.get("last_updated", "unknown")
        print(f"[resource-version] {label}: activity={activity} gacha={gacha} last_updated={updated}")
    except Exception as exc:
        print(f"[resource-version] {label}: unavailable ({exc})")
PY
}

update_resource_from_tarball() {
    local work_dir="/tmp/maa-resource-tarball.$$"
    local tarball="/tmp/MaaResource-main.$$.tar.gz"
    local src_dir

    log "Git 更新失败，尝试通过官方 tarball 更新 MaaResource..."
    rm -rf "$work_dir" "$tarball"
    mkdir -p "$work_dir"

    if ! timeout --foreground -k 30s "$UPDATE_TIMEOUT" curl -L --fail --connect-timeout 20 --max-time 600 -o "$tarball" -- "$RESOURCE_TARBALL_URL" >> "$LOG_FILE" 2>&1; then
        rm -rf "$work_dir" "$tarball"
        return 1
    fi

    if ! tar -xzf "$tarball" -C "$work_dir" >> "$LOG_FILE" 2>&1; then
        rm -rf "$work_dir" "$tarball"
        return 1
    fi

    if [[ -n "$(find "$work_dir" -type l -print -quit 2>/dev/null)" ]]; then
        log "tarball 包含不受信任的符号链接，拒绝覆盖运行资源"
        rm -rf "$work_dir" "$tarball"
        return 1
    fi

    src_dir="$work_dir/MaaResource-main/resource"
    if [[ ! -d "$src_dir" ]]; then
        log "tarball 中未找到 resource 目录"
        rm -rf "$work_dir" "$tarball"
        return 1
    fi

    mkdir -p "$RESOURCE_DIR"
    if cp -a "$src_dir"/. "$RESOURCE_DIR"/ >> "$LOG_FILE" 2>&1; then
        if ! apply_navigation_overlay "$src_dir"; then
            rm -rf "$work_dir" "$tarball"
            return 1
        fi
        rm -rf "$work_dir" "$tarball"
        return 0
    fi

    rm -rf "$work_dir" "$tarball"
    return 1
}

log "=== 开始 MAA 检查更新流程 ==="
if [[ -n "${MAA_RT_HTTP_PROXY:-}" ]]; then
    log "🌐 已加载全局网络代理设置 (HTTP_PROXY/HTTPS_PROXY)"
fi
if [[ -n "${MAA_RT_GITHUB_MIRROR:-}" ]]; then
    log "🪞 已加载 GitHub 镜像加速前缀"
fi
exit_code=0

# 1. maa-cli 自更新不放在高频路径，避免网络抖动拖住资源更新。
if [[ "${MAA_SELF_UPDATE:-0}" == "1" ]]; then
    if run_with_timeout "1. 正在检查并更新 maa-cli (self update)..." timeout --foreground -k 30s "$UPDATE_TIMEOUT" maa self update --batch; then
        log "✅ maa-cli 检查/更新成功"
    else
        log "⚠️ maa-cli 检查/更新失败，继续检查 MaaCore 与资源"
    fi
else
    log "1. 跳过 maa-cli 自更新；如需执行请设置 MAA_SELF_UPDATE=1"
fi

# 2. 自动安装（首次运行无 MaaCore 时）并更新 MaaCore 及资源
fresh_core_installed=0
if [[ ! -f "$MAA_DATA_DIR/lib/libMaaCore.so" ]]; then
    if run_with_timeout "2a. 首次运行未检测到 libMaaCore.so，正在自动初始化安装 MaaCore 与资源 (channel=$MAA_CORE_CHANNEL)..." timeout --foreground -k 30s "$UPDATE_TIMEOUT" maa install --batch; then
        if [[ -f "$MAA_DATA_DIR/lib/libMaaCore.so" ]]; then
            fresh_core_installed=1
            log "✅ 首次 MaaCore 与资源安装完成"
        else
            log "⚠️ maa install 返回 0 但仍未检测到 libMaaCore.so，继续尝试更新与同步流程"
        fi
    else
        log "⚠️ maa install 执行未完全成功，继续尝试更新与同步流程"
    fi
fi

resource_updated=0
if [[ "$fresh_core_installed" -eq 1 && "${MAA_CORE_CHANNEL,,}" == "${CLI_TOML_CHANNEL,,}" && ( -d "$RESOURCE_CLONE_DIR" || -s "$RESOURCE_DIR/version.json" ) ]]; then
    if sync_resource_from_clone; then
        resource_updated=1
    fi
fi

if [[ "$resource_updated" -eq 0 ]]; then
    for attempt in $(seq 1 "$UPDATE_RETRIES"); do
        if run_with_timeout "2. 正在检查并更新 MaaCore 与资源 (channel=$MAA_CORE_CHANNEL, attempt=$attempt/$UPDATE_RETRIES)..." timeout --foreground -k 30s "$UPDATE_TIMEOUT" maa update "$MAA_CORE_CHANNEL" --batch --test-time "$MAA_UPDATE_TEST_TIME"; then
            if sync_resource_from_clone; then
                resource_updated=1
                break
            fi
            log "❌ MaaResource clone 同步失败 attempt=$attempt/$UPDATE_RETRIES"
        fi

        log "❌ MaaCore 与资源 检查/更新失败 attempt=$attempt/$UPDATE_RETRIES"
        if update_resource_from_tarball; then
            resource_updated=1
            break
        fi

        if [[ "$attempt" -lt "$UPDATE_RETRIES" ]]; then
            log "等待 ${UPDATE_RETRY_DELAY}s 后重试资源更新..."
            sleep "$UPDATE_RETRY_DELAY"
        fi
    done
fi

if [[ "$resource_updated" -eq 1 && -f "$MAA_DATA_DIR/lib/libMaaCore.so" ]]; then
    log "✅ MaaCore 与资源 检查/更新成功"
    log_resource_versions
    date '+%Y-%m-%d %H:%M:%S' > "$UPDATE_MARKER"
    if python3 "$MAA_HOME/patch_config.py" >> "$LOG_FILE" 2>&1; then
        log "✅ 稳定截图配置补丁已应用"
    else
        log "⚠️ 稳定截图配置补丁应用失败"
    fi
    mkdir -p "$MAA_CACHE_DIR"
    if python3 "$MAA_HOME/maa_infrast_requirements.py" \
        --update \
        --output "$MAA_CACHE_DIR/infrast-operator-requirements.json" \
        >> "$LOG_FILE" 2>&1; then
        log "✅ 基建技能建议门槛索引已更新"
    else
        log "⚠️ 基建技能建议门槛索引更新失败，保留上一份可用索引"
    fi
    if [[ -f "$MAA_HOME/maa_cultivation_catalog_sync.py" ]]; then
        if timeout --foreground -k 20s 180s python3 "$MAA_HOME/maa_cultivation_catalog_sync.py" \
            --output "$MAA_CACHE_DIR/maa-cultivation-data.json" \
            --avatar-dir "$MAA_CACHE_DIR/avatars" \
            --state-file "$MAA_CACHE_DIR/cultivation-catalog-sync.json" \
            >> "$LOG_FILE" 2>&1; then
            log "✅ 培养干员目录与头像缓存已检查/同步"
        else
            log "⚠️ 培养干员目录与头像缓存同步失败，保留上一份可用目录"
        fi
    fi
elif [[ "$resource_updated" -eq 1 ]]; then
    log "❌ 资源目录已同步，但未检测到核心库 $MAA_DATA_DIR/lib/libMaaCore.so；MaaCore 安装尚未完成"
    exit_code=1
else
    log "❌ MaaCore 与资源 检查/更新最终失败"
    exit_code=1
fi

log "=== MAA 检查更新流程完成 ==="
# 清理超过 30 天的更新日志
find "$LOG_DIR" -name "update-*.log" -mtime +30 -delete 2>/dev/null || true
prune_maa_cli_cache
trim_log_file "$LOG_DIR/cron.log" 4000 2000
trim_log_file "$LOG_DIR/cron-apk-update.log" 1000 500
trim_log_file "$LOG_DIR/cron-reboot.log" 1000 500
if [[ "${MAA_SELF_UPDATE:-0}" != "1" ]]; then
    trim_log_file "$LOG_DIR/cron-self-update.log" 1000 500
fi
trim_log_file "$LOG_DIR/mastery-scheduler.log" 2000 1000
trim_log_file "$LOG_DIR/operator-scan-cron.log" 1000 500
exit "$exit_code"
