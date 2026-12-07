"""Fresh, bounded hot-update snapshots shared by all phases of one locked run.

Only the seven small hot-update JSON files are downloaded. Never copy the
general cache (which also contains APKs), credentials, or saved task files.
The real CLI is exec'd once; a failed game task is never retried here.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request

from maa_cultivation_runtime import dump_document
from maa_activity_cache import publish_activity

DEFAULT_API = 'https://api.maa.plus/MaaAssistantArknights/api'
MAX_AGE = 3 * 3600
CACHE_INTERVAL = 6 * 3600
MAX_BYTES = 8 * 1024 * 1024
QUICKSWITCH_MAX_TIMES = 25
FREEZE_TAIL_BYTES = 327680
FREEZE_MIN_FRAMES = 60
FREEZE_MIN_SECONDS = 120
FREEZE_MIN_CLICKS = 45
FREEZE_MAX_STALE_SECONDS = 120
_ASST_SCREENCAP_RE = re.compile(
    r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+\].*screencap.*ret 0 , cost \d+ ms , stdout size: (\d+)'
)
_ASST_SUBTASK_START_RE = re.compile(
    r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+\].*SubTaskStart (\{.*\})$'
)
_ASST_TASKCHAIN_RE = re.compile(r'TaskChain(Start|Completed|Error|Stopped) (\{.*\})$')
TARGETS = [('gui/StageActivityV2.json', 'StageActivityV2.json')]
for prefix in ('', 'platform_diff/iOS/resource/', 'global/YoStarEN/resource/',
               'global/YoStarJP/resource/', 'global/YoStarKR/resource/', 'global/txwy/resource/'):
    TARGETS.append((f'resource/{prefix}tasks.json', f'resource/{prefix}tasks/tasks.json'))


class SessionError(RuntimeError):
    pass


def safe_api_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or
            parsed.password or parsed.query or parsed.fragment):
        raise SessionError('hot-update API must be HTTPS without credentials/query')
    return url.rstrip('/')


def fetch(url: str) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={'User-Agent': 'maa-run-session/1'})
    with urllib.request.urlopen(request, timeout=8) as response:
        data = response.read(MAX_BYTES + 1)
        if response.status != 200 or len(data) > MAX_BYTES:
            raise SessionError('invalid status or oversized response')
        return data, response.headers.get('ETag', '')


def _local_fallback_bytes(local: str) -> tuple[bytes, str] | None:
    if not local:
        return None
    cache_root = Path(os.environ.get('MAA_CACHE_DIR') or
                      str(Path(os.environ.get('XDG_CACHE_HOME') or Path.home()/'.cache')/'maa'))
    data_root = Path(os.environ.get('MAA_DATA_DIR') or
                     str(Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')/'maa'))
    candidates = [cache_root / local, data_root / local]
    res_override = os.environ.get('MAA_RESOURCE_DIR')
    if res_override and local.startswith('resource/'):
        candidates.append(Path(res_override) / local[len('resource/'):])
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw = candidate.read_bytes()
            if len(raw) <= MAX_BYTES and isinstance(json.loads(raw), dict):
                etag_path = Path(str(candidate) + '.etag')
                etag = etag_path.read_text(encoding='utf-8').strip() if etag_path.is_file() else ''
                return raw, etag
        except Exception:
            continue
    res_root = Path(res_override) if res_override else (data_root / 'resource')
    base_tasks = res_root / 'tasks/tasks.json'
    if base_tasks.is_file() and local in (
        'StageActivityV2.json',
        'resource/platform_diff/iOS/resource/tasks/tasks.json',
    ):
        return b'{}', ''
    return None


def download_one(
    url: str,
    local_or_target: str | Path,
    target: Path | None = None,
    *,
    sleep=time.sleep,
) -> None:
    if target is None:
        local = ''
        dest_target = Path(local_or_target)
    else:
        local = str(local_or_target)
        dest_target = Path(target)
    for attempt in range(1, 3):
        try:
            data, etag = fetch(url)
            if not isinstance(json.loads(data), dict):
                raise SessionError('resource JSON must be an object')
            dest_target.parent.mkdir(parents=True, exist_ok=True)
            dest_target.write_bytes(data)
            # This timestamp represents a just-completed, validated HTTP fetch.
            Path(str(dest_target) + '.etag').write_text(etag, encoding='utf-8')
            print(f'[RUN_SESSION] fetched {url}', flush=True)
            return
        except Exception as error:
            # Do not print arbitrary exception text: it can contain proxy credentials.
            print(f'[RUN_SESSION] update attempt={attempt}/2 url={url} error={type(error).__name__}',
                  file=sys.stderr, flush=True)
            if attempt < 2:
                sleep(2)
    fallback = _local_fallback_bytes(local)
    if fallback is not None:
        data, etag = fallback
        dest_target.parent.mkdir(parents=True, exist_ok=True)
        dest_target.write_bytes(data)
        Path(str(dest_target) + '.etag').write_text(etag, encoding='utf-8')
        print(f'[RUN_SESSION] offline/CDN fallback used for {local}', flush=True)
        return
    raise SessionError(f'hot update failed: {url}')


def with_mooncake_announcement(tasks: dict, base_tasks: dict | None = None) -> dict:
    """Close observed CN blocking popups and bound GameStart retries per snapshot.

    Patch the per-run snapshot, never the installed resources. Keep the existing
    announcement routes, including upstream additions. Coordinates use MaaCore's
    1280x720 reference frame.
    """
    result = copy.deepcopy(tasks)
    base = base_tasks or {}
    defaults = ['CloseAnno', 'CloseAnnoTexas', 'CloseAnnoSpecialAccess',
                'TodaysSupplies', 'NotDownloadVoice']
    route = result.setdefault('StartUp@CloseAnnos', copy.deepcopy(
        base.get('StartUp@CloseAnnos', {})))
    original = route.get('next', result.get('CloseAnnos', {}).get('next',
                         base.get('CloseAnnos', {}).get('next', defaults)))
    if not isinstance(original, list) or any(not isinstance(x, str) for x in original):
        raise SessionError('invalid announcement routes')
    popup = 'StartUp@MooncakeTutorial'
    sim_popup = 'StartUp@SimPlugOutDialog'
    routes = [x if '@' in x or x.startswith('#') else 'StartUp@' + x for x in original]
    route['next'] = [popup, sim_popup, *[x for x in routes if x not in (popup, sim_popup)]]
    result[popup] = {
        'algorithm': 'OcrDetect', 'text': ['月饼烘焙小教程'],
        'roi': [460, 145, 360, 70], 'action': 'ClickRect',
        'specificRect': [1157, 80, 22, 24], 'postDelay': 1000,
        'maxTimes': 2, 'next': ['StartUp', 'StartUp@CloseAnnos#next'],
    }
    has_startup_themes = 'StartUpThemes' in result or 'StartUpThemes' in base
    has_game_start = 'GameStart' in result or 'GameStart' in base
    sim_rule = {
        'algorithm': 'OcrDetect', 'text': ['未安装SIM卡', '未安装 SIM 卡'],
        'roi': [480, 290, 320, 90], 'action': 'ClickRect',
        'specificRect': [605, 418, 68, 38], 'postDelay': 1000,
        'maxTimes': 5,
        'next': ['StartUp@StartUpThemes#next'] if has_startup_themes else ['StartUp', 'StartUp@CloseAnnos#next'],
    }
    if has_game_start:
        sim_rule['reduceOtherTimes'] = ['StartUp@GameStart']
        game_start = copy.deepcopy(result.get('GameStart', base.get('GameStart', {})))
        if isinstance(game_start, dict) and game_start:
            game_start.setdefault('template', 'GameStart.png')
            existing_max = game_start.get('maxTimes')
            game_start['maxTimes'] = min(existing_max, 15) if isinstance(existing_max, int) and existing_max > 0 else 15
            if not game_start.get('exceededNext'):
                game_start['exceededNext'] = [sim_popup, 'StartUp@CloseAnnos#next']
            result['GameStart'] = game_start
    result[sim_popup] = sim_rule
    return result


def with_stop_at_login(tasks: dict) -> dict:
    """Stop StartUp cleanly once the Arknights login screen is reached without logging in."""
    result = copy.deepcopy(tasks)
    result['StartToWakeUp'] = {
        'action': 'Stop',
        'roi': [520, 460, 240, 100],
        'postDelay': 1000,
        'next': [],
    }
    result['StartToWakeUpOCR'] = {
        'algorithm': 'OcrDetect',
        'text': [
            '开始唤醒', '账号管理', '账号登录', '手机号登录',
            '密码登录', '验证码登录', '输入手机号', '获取验证码', '登录',
        ],
        'fullMatch': False,
        'roi': [250, 100, 780, 600],
        'action': 'Stop',
        'postDelay': 1000,
        'next': [],
    }
    result['StartLoginBServer'] = {
        'action': 'Stop',
        'roi': [400, 350, 500, 150],
        'postDelay': 1000,
        'next': [],
    }
    result['AccountManager'] = {
        'action': 'Stop',
        'roi': [697, 663, 144, 39],
        'postDelay': 1000,
        'next': [],
    }
    result['AccountManagerLoginButton'] = {
        'algorithm': 'OcrDetect',
        'text': ['登录'],
        'fullMatch': True,
        'roi': [423, 329, 448, 147],
        'action': 'Stop',
        'postDelay': 1000,
        'next': [],
    }
    for stale in (
        'StartUp@StartToWakeUp',
        'StartUp@StartToWakeUpOCR',
        'StartUp@StartLoginBServer',
        'StartUp@AccountManager',
        'StartUp@AccountManagerLoginButton',
    ):
        result.pop(stale, None)
    return result


def _is_bounded_quickswitch_key(key: str) -> bool:
    if key == 'QuickSwitch@Confirm':
        return True
    return ('@QuickSwitch@' in key or key.startswith('QuickSwitch@')) and (
        key.endswith('@Open') or key.endswith('@Entry')
    )


def with_quickswitch_bounds(
    tasks: dict,
    base_tasks: dict | None = None,
    quickswitch_tasks: dict | None = None,
    *,
    max_times: int = QUICKSWITCH_MAX_TIMES,
) -> tuple[dict, list[str]]:
    """Bound QuickSwitch self-loop retries per snapshot so frozen UI cannot spin 150m."""
    result = copy.deepcopy(tasks)
    base = base_tasks or {}
    qs = quickswitch_tasks or {}
    candidate_keys = sorted({
        key
        for source in (qs, base, result)
        if isinstance(source, dict)
        for key in source
        if isinstance(key, str) and _is_bounded_quickswitch_key(key)
    })
    patched_keys: list[str] = []
    for key in candidate_keys:
        merged: dict = {}
        for source in (qs, base, result):
            item = source.get(key) if isinstance(source, dict) else None
            if isinstance(item, dict):
                merged.update(copy.deepcopy(item))
        if not merged:
            continue
        existing = merged.get('maxTimes')
        if isinstance(existing, int) and not isinstance(existing, bool) and existing > 0:
            merged['maxTimes'] = min(existing, max_times)
        else:
            merged['maxTimes'] = max_times
        result[key] = merged
        patched_keys.append(key)
    return result, patched_keys


def detect_asst_render_freeze(
    asst_log: Path,
    *,
    max_tail_bytes: int = FREEZE_TAIL_BYTES,
    min_identical_frames: int = FREEZE_MIN_FRAMES,
    min_stall_seconds: int = FREEZE_MIN_SECONDS,
    min_click_repeats: int = FREEZE_MIN_CLICKS,
    max_stale_seconds: int = FREEZE_MAX_STALE_SECONDS,
    now: datetime | None = None,
) -> dict:
    """Detect sustained byte-identical screencap stall in the bounded tail of asst.log."""
    empty = {
        'suspect': False,
        'click_loop': False,
        'reason': 'not_frozen',
        'taskchain': '',
        'task': '',
        'action': '',
        'click_count': 0,
        'exec_times': 0,
        'same_size': 0,
        'same_count': 0,
        'span_seconds': 0,
        'age_seconds': -1,
        'first_ts': '',
        'last_ts': '',
    }
    if not asst_log.is_file():
        empty['reason'] = 'missing_log'
        return empty
    try:
        file_size = asst_log.stat().st_size
        seek_pos = max(0, file_size - max(4096, int(max_tail_bytes)))
        with asst_log.open('rb') as handle:
            if seek_pos > 0:
                handle.seek(seek_pos)
                handle.readline()
            tail_text = handle.read().decode('utf-8', errors='replace')
    except OSError:
        empty['reason'] = 'read_error'
        return empty

    current_chain = ''
    seen_startup = False
    same_size = 0
    same_count = 0
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    click_key: tuple[str, str, str] | None = None
    click_count = 0
    click_last_exec = 0
    last_task = ''
    last_action = ''

    for line in tail_text.splitlines():
        cm = _ASST_TASKCHAIN_RE.search(line)
        if cm:
            kind = cm.group(1)
            chain_name = ''
            try:
                chain_name = str(json.loads(cm.group(2)).get('taskchain') or '')
            except ValueError:
                chain_name = ''
            same_size = 0
            same_count = 0
            first_ts = None
            last_ts = None
            click_key = None
            click_count = 0
            click_last_exec = 0
            last_task = ''
            last_action = ''
            if kind == 'Start':
                current_chain = chain_name
                seen_startup = (chain_name == 'StartUp')
            else:
                current_chain = ''
                seen_startup = False
            continue

        if '"taskchain":"StartUp"' in line:
            seen_startup = True
            current_chain = 'StartUp'

        sm = _ASST_SCREENCAP_RE.match(line)
        if sm:
            try:
                ts = datetime.strptime(sm.group(1), '%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue
            sz = int(sm.group(2))
            if sz <= 100000:
                same_size = 0
                same_count = 0
                first_ts = None
                last_ts = None
                click_key = None
                click_count = 0
                click_last_exec = 0
            elif sz == same_size:
                same_count += 1
                last_ts = ts
            else:
                same_size = sz
                same_count = 1
                first_ts = ts
                last_ts = ts
                click_key = None
                click_count = 0
                click_last_exec = 0
            continue

        stm = _ASST_SUBTASK_START_RE.match(line)
        if stm:
            try:
                payload = json.loads(stm.group(2))
            except ValueError:
                continue
            tc = str(payload.get('taskchain') or current_chain or '')
            if tc:
                current_chain = tc
                if tc == 'StartUp':
                    seen_startup = True
            details = payload.get('details')
            if not isinstance(details, dict):
                continue
            action = str(details.get('action') or '')
            task = str(details.get('task') or '')
            exec_times = details.get('exec_times')
            if task:
                last_task = task
            if action:
                last_action = action
            if (
                same_count >= 1
                and action in ('ClickSelf', 'ClickRect')
                and isinstance(exec_times, int)
                and not isinstance(exec_times, bool)
            ):
                key = (current_chain, task, action)
                if key == click_key and exec_times > click_last_exec:
                    click_count += 1
                    click_last_exec = exec_times
                else:
                    click_key = key
                    click_count = 1
                    click_last_exec = exec_times

    now_dt = now if now is not None else datetime.now()
    span_seconds = int((last_ts - first_ts).total_seconds()) if first_ts and last_ts else 0
    age_seconds = int((now_dt - last_ts).total_seconds()) if last_ts else -1
    fresh = last_ts is not None and (-60 <= age_seconds <= max_stale_seconds)

    result = {
        'suspect': False,
        'click_loop': False,
        'reason': 'not_frozen',
        'taskchain': current_chain,
        'task': (click_key[1] if click_key else last_task),
        'action': (click_key[2] if click_key else last_action),
        'click_count': click_count,
        'exec_times': click_last_exec,
        'same_size': same_size,
        'same_count': same_count,
        'span_seconds': span_seconds,
        'age_seconds': age_seconds,
        'first_ts': first_ts.strftime('%Y-%m-%d %H:%M:%S') if first_ts else '',
        'last_ts': last_ts.strftime('%Y-%m-%d %H:%M:%S') if last_ts else '',
    }
    if seen_startup or current_chain == 'StartUp':
        result['reason'] = 'in_startup'
        return result
    if not fresh:
        result['reason'] = 'stale_or_empty'
        return result
    if same_count >= min_identical_frames and span_seconds >= min_stall_seconds:
        result['suspect'] = True
        result['click_loop'] = click_count >= min_click_repeats
        result['reason'] = 'static_frame_click_loop' if result['click_loop'] else 'static_frame_stall'
    return result


def format_freeze_kv(info: dict) -> str:
    def _clean(val: object) -> str:
        return re.sub(r'[^A-Za-z0-9_.:@/-]', '_', str(val))

    return '\n'.join([
        f"SUSPECT={1 if info.get('suspect') else 0}",
        f"CLICK_LOOP={1 if info.get('click_loop') else 0}",
        f"REASON={_clean(info.get('reason', 'unknown'))}",
        f"TASKCHAIN={_clean(info.get('taskchain', ''))}",
        f"TASK={_clean(info.get('task', ''))}",
        f"ACTION={_clean(info.get('action', ''))}",
        f"CLICK_COUNT={int(info.get('click_count', 0))}",
        f"EXEC_TIMES={int(info.get('exec_times', 0))}",
        f"SAME_SIZE={int(info.get('same_size', 0))}",
        f"SAME_COUNT={int(info.get('same_count', 0))}",
        f"SPAN_SECONDS={int(info.get('span_seconds', 0))}",
        f"AGE_SECONDS={int(info.get('age_seconds', -1))}",
    ])


def prepare(config_dir: Path, dest: Path) -> None:
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    api = DEFAULT_API
    cli_path = config_dir / 'cli.toml'
    if cli_path.exists():
        api = tomllib.loads(cli_path.read_text(encoding='utf-8')).get('hot_update', {}).get('api_url', api)
    api = safe_api_url(api)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(download_one, f'{api}/{url}', local, dest/'cache'/local) for url, local in TARGETS]
        for future in futures:
            future.result()
    res_dir = Path(os.environ.get('MAA_RESOURCE_DIR') or (
        Path(os.environ.get('MAA_DATA_DIR') or
             str(Path(os.environ.get('XDG_DATA_HOME') or Path.home()/'.local/share')/'maa')) / 'resource'
    ))
    base_path = res_dir/'tasks/tasks.json'
    base = json.loads(base_path.read_text(encoding='utf-8')) if base_path.is_file() else {}
    qs_path = res_dir/'tasks/UiTheme/QuickSwitch.json'
    qs_base = json.loads(qs_path.read_text(encoding='utf-8')) if qs_path.is_file() else {}
    cn_tasks = dest/'cache/resource/tasks/tasks.json'
    patched_tasks = with_mooncake_announcement(
        json.loads(cn_tasks.read_text(encoding='utf-8')), base)
    patched_tasks, qs_patched = with_quickswitch_bounds(patched_tasks, base, qs_base)
    if qs_patched:
        print(
            f'[RUN_SESSION] QuickSwitch retry bounds applied ({len(qs_patched)} tasks, maxTimes={QUICKSWITCH_MAX_TIMES})',
            flush=True,
        )
    try:
        from maa_activity_agent import apply_session_overlays

        patched_tasks = apply_session_overlays(
            patched_tasks,
            config_dir=config_dir,
            resource_dir=res_dir,
            activity_file=dest/'cache/StageActivityV2.json',
        )
        print('[RUN_SESSION] activity plot-fix & Day-1 stage overlay applied to snapshot', flush=True)
    except Exception as overlay_err:
        print(f'[RUN_SESSION] activity overlay skipped: {type(overlay_err).__name__}',
              file=sys.stderr, flush=True)
    if os.environ.get('MAA_STARTUP_STOP_AT_LOGIN') == '1':
        patched_tasks = with_stop_at_login(patched_tasks)
        print('[RUN_SESSION] stop-at-login guard enabled for this snapshot', flush=True)
    cn_tasks.write_text(json.dumps(patched_tasks, ensure_ascii=False), encoding='utf-8')
    print('[RUN_SESSION] CN mooncake tutorial close rule added to this snapshot', flush=True)
    hashes = {}
    for _, relative in TARGETS:
        for suffix in ('', '.etag'):
            path = dest/'cache'/(relative + suffix)
            hashes[relative + suffix] = hashlib.sha256(path.read_bytes()).hexdigest()
    (dest/'manifest.json').write_text(json.dumps({
        'created_at': time.time(), 'api': api, 'hashes': hashes,
    }), encoding='utf-8')
    # Keep the guard, planner and WebUI on the same catalog the CLI just fetched.
    publish_activity(json.loads((dest/'cache/StageActivityV2.json').read_text(encoding='utf-8')))
    print('[RUN_SESSION] ready: seven validated resources; max age=3h', flush=True)


def validate_session(root: Path) -> dict:
    manifest = json.loads((root/'manifest.json').read_text(encoding='utf-8'))
    age = time.time() - manifest['created_at']
    if not 0 <= age <= MAX_AGE:
        raise SessionError('run session expired or clock moved backwards')
    expected = {local + suffix for _, local in TARGETS for suffix in ('', '.etag')}
    if set(manifest['hashes']) != expected:
        raise SessionError('incomplete session manifest')
    for relative, digest in manifest['hashes'].items():
        path = root/'cache'/relative
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise SessionError('run resource snapshot changed')
        if relative.endswith('.etag') and not 0 <= time.time() - path.stat().st_mtime < MAX_AGE:
            raise SessionError('resource check timestamp expired')
    return manifest


def without_duplicate_start(document: dict) -> dict:
    result = copy.deepcopy(document)
    tasks = result.get('tasks', [])
    if tasks and tasks[0].get('type') == 'StartUp':
        startup = tasks[0]
        startup.setdefault('params', {})['start_game_enabled'] = False
        for variant in startup.get('variants', []):
            variant.setdefault('params', {})['start_game_enabled'] = False
    return result


def _safe_symlink_or_copy(source: Path, target: Path) -> None:
    try:
        target.symlink_to(source.resolve(), target_is_directory=source.is_dir())
    except OSError:
        if source.is_dir():
            shutil.copytree(source, target)
        else:
            shutil.copy2(source, target)


def build_command(root: Path, original: Path, args: list[str], maa: str,
                  prewarm_token: str = '') -> tuple[list[str], dict[str, str]]:
    manifest = validate_session(root)
    if len(args) < 2 or args[0] != 'run' or Path(args[1]).name != args[1] or args[1] in ('.', '..'):
        raise SessionError('session accepts only maa run <task-name>')
    task_name = args[1]
    path = original/'tasks'/f'{task_name}.toml'
    document = tomllib.loads(path.read_text(encoding='utf-8'))
    if prewarm_token:
        token = hashlib.sha256(prewarm_token.encode()).hexdigest()
        marker = root/f'prewarm-{token}.consumed'
        try:
            with marker.open('x', encoding='utf-8') as handle:
                handle.write('consumed')
        except FileExistsError:
            pass
        else:
            document = without_duplicate_start(document)
            print('[RUN_SESSION] prewarm token consumed; only leading StartUp may skip relaunch', flush=True)
    phase = Path(tempfile.mkdtemp(prefix='phase-', dir=root))
    (phase/'tasks').mkdir()
    (phase/'tasks'/f'{task_name}.toml').write_text(dump_document(document), encoding='utf-8')
    # Link configuration, do not copy profile secrets or modify the originals.
    for name in ('profiles', 'resource', 'asst.toml', 'asst.json', 'asst.yaml', 'asst.yml'):
        source = original/name
        if source.exists():
            _safe_symlink_or_copy(source, phase/name)
    (phase/'cli.toml').write_text(
        '[resource]\nauto_update = false\n[hot_update]\n'
        f'api_url = {json.dumps(manifest["api"])}\ncheck_interval = {CACHE_INTERVAL}\n', encoding='utf-8')
    env = dict(os.environ)
    cache_dir = root/'cache'
    if env.get('MAA_ACTIVITY_TR_BYPASS') == '1':
        tr_cache = phase/'tr-cache'
        for item in cache_dir.rglob('*'):
            rel = item.relative_to(cache_dir)
            dst = tr_cache/rel
            if item.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif rel.as_posix() == 'resource/tasks/tasks.json':
                dst.parent.mkdir(parents=True, exist_ok=True)
                tdata = json.loads(item.read_text(encoding='utf-8'))
                bypass = tdata.get('Copilot@WaitUntilEndOfAction-Bypass', {
                    'algorithm': 'JustReturn',
                    'maxTimes': 50,
                    'exceededNext': ['Copilot@EndOfAction-Bypass'],
                    'next': [
                        'Copilot@SkipThePreBattlePlot',
                        'Copilot@EndOfAction-Bypass',
                        'Copilot@EndOfAction-Sandbox',
                        'Copilot@FightMissionFailed',
                        'Copilot@WaitUntilEndOfAction-Bypass',
                    ],
                })
                tdata['Copilot@WaitUntilEndOfAction'] = copy.deepcopy(bypass)
                dst.write_text(json.dumps(tdata, ensure_ascii=False), encoding='utf-8')
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(item.read_bytes())
        cache_dir = tr_cache
        env.pop('MAA_ACTIVITY_TR_BYPASS', None)
        print('[RUN_SESSION] tutorial 2-star bypass enabled for this phase only', flush=True)
    env.update(MAA_CONFIG_DIR=str(phase), MAA_CACHE_DIR=str(cache_dir))
    return [maa, *args], env


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('prepare', 'exec', 'detect-freeze'))
    parser.add_argument('--session', type=Path)
    parser.add_argument('--config-dir', type=Path)
    parser.add_argument('--maa', default='maa')
    parser.add_argument('--asst-log', type=Path)
    parser.add_argument('--min-frames', type=int, default=FREEZE_MIN_FRAMES)
    parser.add_argument('--min-seconds', type=int, default=FREEZE_MIN_SECONDS)
    parser.add_argument('--min-clicks', type=int, default=FREEZE_MIN_CLICKS)
    parser.add_argument('--format', choices=('json', 'kv'), default='json')
    argv = sys.argv[1:]
    boundary = argv.index('--') if '--' in argv else len(argv)
    options = parser.parse_args(argv[:boundary])
    try:
        if options.mode == 'detect-freeze':
            if options.asst_log is None:
                raise SessionError('detect-freeze requires --asst-log')
            info = detect_asst_render_freeze(
                options.asst_log,
                min_identical_frames=options.min_frames,
                min_stall_seconds=options.min_seconds,
                min_click_repeats=options.min_clicks,
            )
            if options.format == 'kv':
                print(format_freeze_kv(info), flush=True)
            else:
                print(json.dumps(info, ensure_ascii=False), flush=True)
            return 0
        if options.session is None or options.config_dir is None:
            raise SessionError(f'{options.mode} requires --session and --config-dir')
        if options.mode == 'prepare':
            prepare(options.config_dir, options.session)
            return 0
        args = argv[boundary + 1:]
        command, env = build_command(options.session, options.config_dir, args, options.maa,
                                     os.environ.get('MAA_PREWARM_TOKEN', ''))
        os.execvpe(command[0], command, env)
    except Exception as error:
        print(f'[RUN_SESSION] stopped before MaaCore: {type(error).__name__}', file=sys.stderr)
        return 10
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
