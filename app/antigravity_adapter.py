"""Read-only Antigravity (AGY) activity, hook and token adapter.

Retains lifecycle metadata, counters and workspace paths only; never stores
conversation prose, hidden reasoning, tool arguments or credentials.
"""
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from desktop_core import atomic_json
from enhanced_core import clean_text, operation_label
from performance_metrics import METRICS
from status_reactions import tool_activity
from token_calendar import counter

PREFIX = 'antigravity:'
ACTIVITY_SOURCES = ('codex', 'both', 'antigravity')
HOOK_NAME = 'bailong-desktop-pet'
HOOK_EVENTS_LIMIT = 512 * 1024
DEFAULT_TITLE = 'Antigravity 对话'
PROJECT_FALLBACK = 'project:antigravity'

AGY_TOOL_OPERATIONS = {
    'run_command': 'execute',
    'edit_file': 'edit',
    'write_file': 'edit',
    'read_file': 'read',
    'read_resource': 'read',
    'list_resources': 'read',
    'search_web': 'research',
    'search_marketplace': 'research',
    'update_focus': 'plan',
    'update_steps': 'plan',
    'invoke_subagent': 'collab_start',
    'define_subagent': 'collab_start',
    'manage_subagents': 'tool',
    'send_message': 'chat_send',
    'swarm': 'collab_start',
    'call_mcp_tool': 'tool',
    'run_workflow': 'execute',
    'schedule': 'plan',
    'manage_task': 'tool',
    'ask_question': 'waiting',
}


def is_antigravity_session(value):
    return isinstance(value, str) and value.lower().startswith(PREFIX)


def raw_conversation_id(value):
    text = str(value or '')
    if text.lower().startswith(PREFIX):
        return text[len(PREFIX):].strip().lower()
    return text.strip().lower()


def antigravity_session_id(conversation_id):
    cid = raw_conversation_id(conversation_id)
    return PREFIX + cid if cid else ''


def antigravity_home(home=None):
    if home:
        return Path(os.path.expandvars(str(home).strip().strip('"'))).expanduser().resolve()
    env = (os.environ.get('BAILONG_ANTIGRAVITY_HOME') or '').strip().strip('"')
    if env:
        return Path(os.path.expandvars(env)).expanduser().resolve()
    try:
        from codex_connection import saved_paths
        saved = (saved_paths().get('antigravity_home') or '').strip().strip('"')
        if saved:
            return Path(os.path.expandvars(saved)).expanduser().resolve()
    except Exception:
        pass
    return (Path.home() / '.gemini' / 'antigravity').resolve()


def is_antigravity_log(path):
    try:
        p = Path(path)
        return (
            p.name.lower() == 'transcript.jsonl'
            and len(p.parts) >= 4
            and p.parent.name == 'logs'
            and p.parents[1].name == '.system_generated'
        )
    except Exception:
        return False


def conversation_id_from_log(path):
    p = Path(path)
    if is_antigravity_log(p):
        return p.parents[2].name.lower()
    return p.stem.lower()


def antigravity_home_from_log(path):
    p = Path(path)
    if is_antigravity_log(p) and len(p.parents) >= 5 and p.parents[3].name == 'brain':
        return p.parents[4]
    return None


def parse_stamp(obj):
    if not isinstance(obj, dict):
        return None
    raw = obj.get('created_at') or obj.get('timestamp')
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw).replace('Z', '+00:00')).timestamp()
        return value if math.isfinite(value) and value > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def parse_model(obj):
    value = obj.get('model') if isinstance(obj, dict) else None
    if isinstance(value, str) and value.strip():
        return value.strip()[:128]
    return None


def parse_usage(obj):
    """Return (total, total_input, cached, output, model) for one PLANNER_RESPONSE."""
    if not isinstance(obj, dict) or obj.get('type') != 'PLANNER_RESPONSE':
        return None
    uncached = counter(obj.get('input_tokens'))
    cached_raw = obj.get('cache_read_tokens')
    cached = 0 if cached_raw is None else counter(cached_raw)
    output = counter(obj.get('output_tokens'))
    if uncached is None or cached is None or output is None:
        return None
    total_input = uncached + cached
    total = total_input + output
    if total <= 0:
        return None
    return total, total_input, cached, output, parse_model(obj)


def usage_fingerprint(sid, obj, total, total_input, cached, output):
    identity = json.dumps(
        ['antigravity', sid, obj.get('step_index'), obj.get('created_at'), total, total_input, cached, output],
        separators=(',', ':'),
    )
    return hashlib.sha256(identity.encode()).hexdigest()


def extract_user_title(content):
    if not isinstance(content, str) or not content.strip():
        return ''
    match = re.search(r'<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>', content)
    text = match.group(1) if match else content
    text = re.sub(r'<[A-Z0-9_]+>[\s\S]*?</[A-Z0-9_]+>', '', text)
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), '')
    return clean_text(first_line, 80)


_PBTXT_TITLE_RE = re.compile(r'(?:^|\s)title\s*:\s*"((?:\\.|[^"\\])*)"')


def _decode_pbtxt_string(raw):
    """Decode a protobuf text-format string literal (UTF-8 and escapes)."""
    out = bytearray()
    i = 0
    n = len(raw)
    simple = {'n': 10, 'r': 13, 't': 9, '\\': 92, '"': 34, "'": 39, 'a': 7, 'b': 8, 'f': 12, 'v': 11}
    while i < n:
        ch = raw[i]
        if ch != '\\' or i + 1 >= n:
            out.extend(ch.encode('utf-8'))
            i += 1
            continue
        nxt = raw[i + 1]
        if nxt in simple:
            out.append(simple[nxt])
            i += 2
        elif '0' <= nxt <= '7':
            j = i + 1
            while j < n and j < i + 4 and '0' <= raw[j] <= '7':
                j += 1
            out.append(int(raw[i + 1:j], 8) & 0xFF)
            i = j
        elif nxt == 'x' and i + 3 < n:
            hex_part = raw[i + 2:i + 4]
            try:
                out.append(int(hex_part, 16))
                i += 4
            except ValueError:
                out.extend(b'\\x')
                i += 2
        elif nxt == 'u' and i + 5 < n:
            hex_part = raw[i + 2:i + 6]
            try:
                out.extend(chr(int(hex_part, 16)).encode('utf-8'))
                i += 6
            except ValueError:
                out.extend(b'\\u')
                i += 2
        else:
            out.extend(nxt.encode('utf-8'))
            i += 2
    return out.decode('utf-8', errors='replace')


def parse_pbtxt_title(text):
    if not isinstance(text, str) or 'title' not in text:
        return ''
    match = _PBTXT_TITLE_RE.search(text)
    if not match:
        return ''
    return clean_text(_decode_pbtxt_string(match.group(1)), 80)


def read_annotation_title(cid, home=None):
    cid = raw_conversation_id(cid)
    if not cid:
        return ''
    path = antigravity_home(home) / 'annotations' / f'{cid}.pbtxt'
    try:
        if not path.is_file():
            return ''
        return parse_pbtxt_title(path.read_text(encoding='utf-8', errors='replace'))
    except OSError:
        return ''


def read_summary_titles(cids, home=None):
    cleaned = [raw_conversation_id(c) for c in cids if raw_conversation_id(c)]
    if not cleaned:
        return {}
    db_path = antigravity_home(home) / 'conversation_summaries.db'
    if not db_path.is_file():
        return {}
    found = {}
    try:
        uri = db_path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
            for offset in range(0, len(cleaned), 200):
                batch = cleaned[offset:offset + 200]
                placeholders = ','.join('?' * len(batch))
                rows = conn.execute(
                    f'SELECT conversation_id, title FROM conversation_summaries WHERE conversation_id IN ({placeholders})',
                    batch,
                ).fetchall()
                for cid, title in rows:
                    text = clean_text(str(title or ''), 80)
                    if text:
                        found[raw_conversation_id(cid)] = text
    except (sqlite3.Error, OSError, ValueError):
        pass
    return found


def read_summary_run_states(cids, home=None):
    """Read authoritative idle/running states from conversation_summaries.db."""
    cleaned = [raw_conversation_id(c) for c in cids if raw_conversation_id(c)]
    if not cleaned:
        return {}
    db_path = antigravity_home(home) / 'conversation_summaries.db'
    if not db_path.is_file():
        return {}
    found = {}
    try:
        uri = db_path.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as conn:
            for offset in range(0, len(cleaned), 200):
                batch = cleaned[offset:offset + 200]
                placeholders = ','.join('?' * len(batch))
                rows = conn.execute(
                    f'SELECT conversation_id, status, not_fully_idle, killed FROM conversation_summaries WHERE conversation_id IN ({placeholders})',
                    batch,
                ).fetchall()
                for cid, status, not_fully_idle, killed in rows:
                    found[raw_conversation_id(cid)] = (
                        str(status or '').upper(),
                        bool(not_fully_idle),
                        bool(killed),
                    )
    except (sqlite3.Error, OSError, ValueError):
        pass
    return found


def resolve_antigravity_titles(sids, home=None):
    """Resolve user-renamed / current Antigravity titles for a batch of session IDs."""
    base = antigravity_home(home)
    out = {}
    missing = []
    for sid in sids:
        cid = raw_conversation_id(sid)
        if not cid:
            continue
        title = read_annotation_title(cid, base)
        if title:
            out[antigravity_session_id(cid)] = title
        else:
            missing.append(cid)
    if missing:
        for cid, title in read_summary_titles(missing, base).items():
            out[antigravity_session_id(cid)] = title
    return out


class AntigravityTitleCatalog:
    """Stat-cached reader for renamed Antigravity titles (annotations + summaries DB)."""

    def __init__(self, home=None):
        self.home = antigravity_home(home)
        self._ann_cache = {}
        self._db_sig = None
        self._db_titles = {}

    @staticmethod
    def _file_sig(path):
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _refresh_db(self, cids):
        db_path = self.home / 'conversation_summaries.db'
        wal_path = self.home / 'conversation_summaries.db-wal'
        sig = (self._file_sig(db_path), self._file_sig(wal_path))
        if sig == (None, None):
            self._db_sig = sig
            self._db_titles = {}
            return
        missing = [c for c in cids if c not in self._db_titles]
        if sig != self._db_sig or missing:
            self._db_sig = sig
            targets = list(set(cids) | set(self._db_titles))[:256]
            self._db_titles = read_summary_titles(targets, self.home)

    def title_for(self, cid):
        cid = raw_conversation_id(cid)
        if not cid:
            return ''
        ann_path = self.home / 'annotations' / f'{cid}.pbtxt'
        sig = self._file_sig(ann_path)
        cached = self._ann_cache.get(cid)
        if sig is not None:
            if cached is None or cached[0] != sig:
                try:
                    title = parse_pbtxt_title(ann_path.read_text(encoding='utf-8', errors='replace'))
                except OSError:
                    title = ''
                self._ann_cache[cid] = (sig, title)
            title = self._ann_cache[cid][1]
            if title:
                return title
        elif cached is not None:
            self._ann_cache.pop(cid, None)
        self._refresh_db([cid])
        return self._db_titles.get(cid, '')

    def prune(self, keep_cids):
        keep = {raw_conversation_id(c) for c in keep_cids}
        for cid in list(self._ann_cache):
            if cid not in keep:
                self._ann_cache.pop(cid, None)
        for cid in list(self._db_titles):
            if cid not in keep:
                self._db_titles.pop(cid, None)


def tool_operations(tool_calls):
    if not isinstance(tool_calls, list):
        return []
    kinds = []
    for call in tool_calls:
        if not isinstance(call, dict):
            continue
        name = str(call.get('name') or '').strip().lower()
        if not name:
            continue
        leaf = re.split(r'__|\.', name)[-1]
        kind = AGY_TOOL_OPERATIONS.get(leaf)
        if kind is None:
            kind = tool_activity(leaf)
        if kind not in kinds:
            kinds.append(kind)
    return kinds


class AntigravityLogCatalog:
    """Directory-change polling for Antigravity brain transcript logs."""

    def __init__(self, home=None, interval=5, full_interval=60):
        self.home = antigravity_home(home)
        self.interval = interval
        self.full_interval = full_interval
        self.paths = set()
        self.directories = {}
        self.last_check = -1e9
        self.last_full = -1e9
        self.errors = 0
        self.revision = 0

    @staticmethod
    def signature(path):
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_ctime_ns)
        except OSError:
            return None

    def discover(self, now=None, force=False, check=False):
        now = time.monotonic() if now is None else now
        if not force and not check and now - self.last_check < self.interval:
            return self.paths
        self.last_check = now
        brain = self.home / 'brain'
        dirs = self.directories or {brain: None}
        changed = force or (now - self.last_full >= self.full_interval)
        with METRICS.span('agy_log_directory_check'):
            if not changed:
                changed = any(self.signature(p) != sig for p, sig in dirs.items())
        if not changed:
            return self.paths
        paths = set()
        directories = {brain: self.signature(brain)}
        errors = 0
        with METRICS.span('agy_log_full_discovery'):
            if brain.is_dir():
                try:
                    entries = list(brain.iterdir())
                except OSError:
                    entries = []
                    errors += 1
                for child in entries:
                    try:
                        if child.is_symlink() or not child.is_dir():
                            continue
                        logs_dir = child / '.system_generated' / 'logs'
                        if not logs_dir.is_dir():
                            continue
                        directories[logs_dir] = self.signature(logs_dir)
                        transcript = logs_dir / 'transcript.jsonl'
                        if transcript.is_file():
                            paths.add(transcript)
                    except OSError:
                        errors += 1
        self.paths = (paths | self.paths) if errors else paths
        self.directories = directories
        self.errors = errors
        self.last_full = now
        self.revision += 1
        return self.paths


@dataclass
class AntigravitySession:
    title: str = DEFAULT_TITLE
    state: str = 'idle'
    message: str = '等待新的 Antigravity 消息'
    display: str = ''
    turn: str = ''
    completed_turn: str = ''
    done: bool = True
    waiting_reason: str = ''
    updated: float = 0.0
    historical_only: bool = False
    output_water: int = 0
    workspace: str = ''
    source_subagent: bool = False
    attached_parent: str = ''
    compacting: bool = False

    @property
    def source_hidden(self):
        return False


class AntigravityReducer:
    def __init__(self):
        self.sessions = {}

    def active_count(self):
        return sum(1 for x in self.sessions.values() if not x.done and not x.historical_only)

    def waiting_count(self):
        return sum(1 for x in self.sessions.values() if not x.done and not x.historical_only and bool(x.waiting_reason))

    def _status(self, sid, s, activity='commentary', user_message=False, turn_started=False, short_status=False):
        waiting = s.waiting_reason if not s.done else ''
        label = {'input': '等待你的输入', 'approval': '等待你的批准'}.get(waiting)
        event = dict(
            kind='status',
            source='antigravity',
            session=sid,
            state='waiting' if waiting else s.state,
            text=label or s.message,
            title=s.title,
            turn=s.turn,
            activity='waiting' if waiting else activity,
            display=label or s.display or '正在处理任务',
            compacting=bool(s.compacting),
            waiting_reason=waiting,
            waiting=self.waiting_count(),
            user_message=user_message,
            turn_started=turn_started,
            active=self.active_count(),
        )
        if short_status and event['state'] == 'working':
            event['short_status'] = True
        return event

    def apply(self, sid, obj, historical=False):
        if not isinstance(obj, dict):
            return []
        s = self.sessions.setdefault(sid, AntigravitySession())
        s.updated = time.monotonic()
        kind = obj.get('type')
        source = obj.get('source')
        status = obj.get('status')
        step_index = obj.get('step_index')
        events = []

        if kind == 'USER_INPUT' and source == 'USER_EXPLICIT':
            title = extract_user_title(obj.get('content'))
            if title and (s.title == DEFAULT_TITLE or not s.title):
                s.title = title
            compacting = title.strip().lower().startswith('/compact')
            new_turn = f'step-{step_index}' if step_index is not None else str(parse_stamp(obj) or int(time.time()))
            s.turn = new_turn
            s.done = False
            s.compacting = compacting
            s.waiting_reason = ''
            s.state = 'thinking'
            s.message = '正在压缩上下文…' if compacting else '收到任务，正在思考…'
            s.display = '正在压缩上下文' if compacting else '正在思考'
            s.historical_only = bool(historical)
            if not historical:
                events.append(self._status(sid, s, activity='thinking', user_message=True, turn_started=True))
            return events

        if kind == 'PLANNER_RESPONSE':
            if not s.turn:
                s.turn = f'step-{step_index}' if step_index is not None else str(parse_stamp(obj) or int(time.time()))
            tool_calls = obj.get('tool_calls') or []
            if status == 'ERROR':
                s.waiting_reason = ''
                if not s.done:
                    s.done = True
                    s.state = 'interrupted'
                    s.message = s.display = '任务执行失败'
                    if not historical:
                        events.append(self._status(sid, s, activity='interrupted'))
                return events
            if tool_calls:
                kinds = tool_operations(tool_calls)
                s.done = False
                if not historical:
                    s.historical_only = False
                if 'waiting' in kinds:
                    s.waiting_reason = 'input'
                    s.state = 'waiting'
                    s.message = s.display = '等待你的输入'
                    if not historical:
                        events.append(self._status(sid, s, activity='waiting'))
                else:
                    s.waiting_reason = ''
                    s.state = 'working'
                    s.message = s.display = operation_label(kinds or ['tool'])
                    activity = next((v for v in ('execute', 'edit', 'read', 'research') if v in kinds), 'commentary')
                    if not historical:
                        events.append(self._status(sid, s, activity=activity))
                return events
            if status == 'DONE':
                s.waiting_reason = ''
                if not s.done:
                    s.done = True
                    s.completed_turn = s.turn
                    s.state = 'complete'
                    s.message = '任务已完成，可以查看 Antigravity 回复啦。'
                    s.display = '任务已完成'
                    if not historical:
                        events.append(dict(
                            kind='complete',
                            source='antigravity',
                            session=sid,
                            turn=s.turn,
                            title=s.title,
                            text=s.message,
                        ))
                        events.append(self._status(sid, s, activity='complete'))
                return events

        if kind == 'CHECKPOINT' and status == 'DONE':
            s.waiting_reason = ''
            s.compacting = False
            if not s.done:
                s.done = True
                s.state = 'idle'
                s.message = s.display = '上下文已压缩'
                if not historical:
                    events.append(self._status(sid, s, activity='idle'))
            return events

        if kind == 'GENERIC':
            if status == 'ERROR' and not s.done:
                s.waiting_reason = ''
                s.state = 'working'
                s.message = s.display = '操作未成功'
                if not historical:
                    events.append(self._status(sid, s, activity='retry', short_status=True))
                return events
            if status == 'DONE' and not s.done and s.waiting_reason:
                s.waiting_reason = ''
                s.state = 'thinking'
                s.message = '正在思考下一步…'
                s.display = '正在思考下一步'
                if not historical:
                    events.append(self._status(sid, s, activity='thinking'))
                return events

        return events

    def apply_hook(self, payload):
        if not isinstance(payload, dict):
            return []
        cid = raw_conversation_id(payload.get('conversationId') or '')
        if not cid:
            return []
        sid = antigravity_session_id(cid)
        s = self.sessions.setdefault(sid, AntigravitySession())
        s.updated = time.monotonic()
        workspace = str(payload.get('workspace') or payload.get('cwd') or '').strip()
        if workspace:
            s.workspace = workspace
        event_name = str(payload.get('hookEventName') or '')
        events = []

        if event_name == 'SessionStart':
            return []
        if event_name == 'PreInvocation':
            was_done = s.done
            if s.done or not s.turn:
                s.turn = f'hook-{int(payload.get("stamp") or time.time())}'
            s.done = False
            s.historical_only = False
            s.waiting_reason = ''
            s.state = 'thinking'
            s.message = '正在思考…'
            s.display = '正在思考'
            events.append(self._status(sid, s, activity='thinking', turn_started=was_done))
            return events
        if event_name == 'PreToolUse':
            tool_name = str(payload.get('toolName') or '')
            kinds = tool_operations([{'name': tool_name}]) if tool_name else ['tool']
            if s.done or not s.turn:
                s.turn = f'hook-{int(payload.get("stamp") or time.time())}'
            s.done = False
            s.historical_only = False
            if 'waiting' in kinds:
                s.waiting_reason = 'input'
                s.state = 'waiting'
                s.message = s.display = '等待你的输入'
                events.append(self._status(sid, s, activity='waiting'))
            else:
                s.waiting_reason = ''
                s.state = 'working'
                s.message = s.display = operation_label(kinds)
                activity = next((v for v in ('execute', 'edit', 'read', 'research') if v in kinds), 'commentary')
                events.append(self._status(sid, s, activity=activity))
            return events
        if event_name == 'PostToolUse':
            if payload.get('hasError') and not s.done:
                s.state = 'working'
                s.message = s.display = '操作未成功'
                events.append(self._status(sid, s, activity='retry', short_status=True))
            return events
        if event_name == 'Stop':
            reason = str(payload.get('terminationReason') or 'NO_TOOL_CALL')
            s.waiting_reason = ''
            if not s.done:
                s.done = True
                if reason in ('ERROR', 'USER_CANCELED'):
                    s.state = 'interrupted'
                    s.message = s.display = '任务已中断' if reason == 'USER_CANCELED' else '任务执行失败'
                    events.append(self._status(sid, s, activity='interrupted'))
                else:
                    s.completed_turn = s.turn
                    s.state = 'complete'
                    s.message = '任务已完成，可以查看 Antigravity 回复啦。'
                    s.display = '任务已完成'
                    if s.turn:
                        events.append(dict(
                            kind='complete',
                            source='antigravity',
                            session=sid,
                            turn=s.turn,
                            title=s.title,
                            text=s.message,
                        ))
                    events.append(self._status(sid, s, activity='complete'))
            return events
        return events


def workspaces_file(state_dir):
    return Path(state_dir) / 'antigravity-workspaces.json'


def load_workspaces(state_dir):
    try:
        data = json.loads(workspaces_file(state_dir).read_text(encoding='utf-8'))
        return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_workspaces(state_dir, mapping):
    try:
        atomic_json(workspaces_file(state_dir), dict(mapping))
    except OSError:
        pass


class AntigravityTail:
    """Incremental reader for Antigravity transcripts and optional hook events."""

    def __init__(self, home=None, state_dir=None):
        self.home = antigravity_home(home)
        self.state_dir = Path(state_dir) if state_dir else None
        self.catalog = AntigravityLogCatalog(self.home)
        self.titles = AntigravityTitleCatalog(self.home)
        self.reducer = AntigravityReducer()
        self.files = {}
        self.discovered = set()
        self.generation = None
        self.seeded = False
        self.health = dict(state='unknown', code='starting')
        self.rate_observer = None
        self.usage_observer = None
        self.hook_offset = 0
        self.hook_initialized = False
        self.workspaces = load_workspaces(self.state_dir) if self.state_dir else {}
        self._workspaces_dirty = False
        self._last_title_sync = -1e9
        self._last_state_reconcile = -1e9
        if self.state_dir is not None:
            refresh_installed_hook_script(self.state_dir)

    def reconcile_run_states(self, force=False, now=None):
        """Close out sessions that Antigravity's own summary DB reports as idle/killed."""
        now = time.monotonic() if now is None else now
        if not force and now - self._last_state_reconcile < 3.0:
            return []
        self._last_state_reconcile = now
        open_sids = [sid for sid, s in self.reducer.sessions.items() if not s.done]
        if not open_sids:
            return []
        states = read_summary_run_states([raw_conversation_id(sid) for sid in open_sids], self.home)
        if not states:
            return []
        touched_by_sid = {v['sid']: v.get('touched', 0.0) for v in self.files.values()}
        events = []
        for sid in open_sids:
            s = self.reducer.sessions.get(sid)
            if s is None or s.done:
                continue
            info = states.get(raw_conversation_id(sid))
            if not info:
                continue
            db_status, not_fully_idle, killed = info
            quiet_enough = s.historical_only or (now - max(s.updated, touched_by_sid.get(sid, 0.0)) >= 3.0)
            if (killed or (db_status == 'CASCADE_RUN_STATUS_IDLE' and not not_fully_idle)) and quiet_enough:
                was_historical = s.historical_only
                s.done = True
                s.waiting_reason = ''
                s.compacting = False
                s.historical_only = False
                s.state = 'interrupted' if killed else 'idle'
                s.message = s.display = '任务已中断' if killed else '等待新的 Antigravity 消息'
                if not was_historical:
                    events.append(self.reducer._status(sid, s, activity='interrupted' if killed else 'idle'))
        return events

    def sync_titles(self, force=False, now=None):
        """Refresh session titles from Antigravity annotations / summaries DB."""
        now = time.monotonic() if now is None else now
        if not force and now - self._last_title_sync < 2.0:
            return {}
        self._last_title_sync = now
        changed = {}
        cids = []
        for sid, session in list(self.reducer.sessions.items()):
            cid = raw_conversation_id(sid)
            if not cid:
                continue
            cids.append(cid)
            live = self.titles.title_for(cid)
            if live and session.title != live:
                session.title = live
                changed[sid] = live
        self.titles.prune(cids)
        return changed

    def _hook_events_path(self):
        if self.state_dir is None:
            return None
        return self.state_dir / 'antigravity-hook-events.jsonl'

    def _poll_hooks(self, now):
        events = []
        path = self._hook_events_path()
        if path is None or not path.is_file():
            self.hook_initialized = True
            return events
        try:
            size = path.stat().st_size
            if not self.hook_initialized:
                self.hook_offset = size
                self.hook_initialized = True
                return events
            if size < self.hook_offset:
                self.hook_offset = 0
            if size == self.hook_offset:
                return events
            with path.open('rb') as stream:
                stream.seek(self.hook_offset)
                raw = stream.read(1024 * 1024)
                self.hook_offset = stream.tell()
        except OSError:
            return events
        for line in raw.splitlines():
            try:
                payload = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(payload, dict):
                continue
            stamp = payload.get('stamp')
            if isinstance(stamp, (int, float)) and time.time() - stamp > 60:
                continue
            cid = raw_conversation_id(payload.get('conversationId') or '')
            workspace = str(payload.get('workspace') or payload.get('cwd') or '').strip()
            if cid and workspace:
                sid = antigravity_session_id(cid)
                if self.workspaces.get(sid) != workspace:
                    self.workspaces[sid] = workspace
                    self._workspaces_dirty = True
            events.extend(self.reducer.apply_hook(payload))
        if self._workspaces_dirty and self.state_dir:
            if len(self.workspaces) > 512:
                keys = list(self.workspaces.keys())[-512:]
                self.workspaces = {k: self.workspaces[k] for k in keys}
            save_workspaces(self.state_dir, self.workspaces)
            self._workspaces_dirty = False
        return events

    def poll(self):
        now = time.monotonic()
        events = []
        readable = 0
        paths = self.catalog.discover()
        errors = self.catalog.errors
        if self.generation != self.catalog.revision:
            self.generation = self.catalog.revision
            new_paths = paths - self.discovered
            def modified(p):
                try:
                    return p.stat().st_mtime
                except OSError:
                    return 0
            ordered = sorted(new_paths, key=modified, reverse=True)
            targets = ordered if self.seeded else ordered[:16]
            for path in targets:
                if path in self.files:
                    continue
                cid = conversation_id_from_log(path)
                sid = antigravity_session_id(cid)
                try:
                    st = path.stat()
                except OSError:
                    errors += 1
                    continue
                # Prefer user-renamed / current title from Antigravity metadata; fall back to first user message.
                title = self.titles.title_for(cid)
                if not title:
                    try:
                        with path.open('rb') as header:
                            for _ in range(4):
                                raw_line = header.readline(128 * 1024)
                                if not raw_line or not raw_line.endswith(b'\n'):
                                    break
                                try:
                                    first = json.loads(raw_line)
                                except (ValueError, UnicodeError):
                                    continue
                                if isinstance(first, dict) and first.get('type') == 'USER_INPUT':
                                    title = extract_user_title(first.get('content'))
                                    if title:
                                        break
                    except OSError:
                        pass
                session = self.reducer.sessions.setdefault(sid, AntigravitySession())
                if title:
                    session.title = title
                if sid in self.workspaces and not session.workspace:
                    session.workspace = self.workspaces[sid]
                is_new = self.seeded
                self.files[path] = dict(
                    sid=sid,
                    offset=0 if is_new else max(0, st.st_size - 512000),
                    buffer=b'',
                    history=not is_new,
                    skip=not is_new and st.st_size > 512000,
                    recognized=False,
                    touched=now,
                    discovery_cutoff=math.floor(st.st_ctime)-1 if is_new else None,
                )
            self.discovered = set(paths)

        for path, state in list(self.files.items()):
            if path not in paths:
                self.files.pop(path, None)
                continue
            try:
                size = path.stat().st_size
                if size < state['offset']:
                    state.update(offset=0, buffer=b'', history=True, skip=False)
                if size == state['offset']:
                    readable += 1
                    state['history'] = False
                    continue
                with METRICS.span('agy_activity_read'), path.open('rb') as stream:
                    stream.seek(state['offset'])
                    raw = stream.read(4 * 1024 * 1024)
                    state['offset'] = stream.tell()
                    readable += 1
                METRICS.add('activity_bytes', bytes_read=len(raw))
                state['touched'] = now
            except OSError:
                errors += 1
                continue
            lines = (state['buffer'] + raw).split(b'\n')
            state['buffer'] = lines.pop()
            if len(state['buffer']) > 4 * 1024 * 1024:
                state['buffer'] = b''
                state['skip'] = True
            if state['skip'] and lines:
                lines.pop(0)
                state['skip'] = False
            sid = state['sid']
            for line in lines:
                try:
                    obj = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get('type') in ('USER_INPUT', 'PLANNER_RESPONSE', 'GENERIC', 'SYSTEM_MESSAGE', 'CHECKPOINT'):
                    state['recognized'] = True
                stamp = parse_stamp(obj)
                historical = state['history'] or (
                    state.get('discovery_cutoff') is not None
                    and stamp is not None
                    and stamp < state['discovery_cutoff']
                )
                self._notify_observers(sid, obj, stamp, historical)
                events.extend(self.reducer.apply(sid, obj, historical=historical))
            if state['offset'] >= size:
                state['history'] = False
                state['discovery_cutoff'] = None

        events.extend(self._poll_hooks(now))
        events.extend(self.reconcile_run_states(now=now))
        changed_titles = self.sync_titles(now=now)
        if changed_titles and events:
            for ev in events:
                esid = ev.get('session')
                if esid in changed_titles:
                    ev['title'] = changed_titles[esid]

        active = {sid for sid, s in self.reducer.sessions.items() if not s.done}
        recent = sorted(self.files, key=lambda p: self.files[p]['touched'], reverse=True)[:32]
        self.files = {p: v for p, v in self.files.items() if p in recent or v['sid'] in active}
        protected = {v['sid'] for v in self.files.values()} | active
        disposable = sorted(
            (sid for sid, s in self.reducer.sessions.items() if sid not in protected and s.done),
            key=lambda sid: self.reducer.sessions[sid].updated,
            reverse=True,
        )
        for sid in disposable[256:]:
            self.reducer.sessions.pop(sid, None)

        if not self.seeded:
            self.seeded = True
            events.append(dict(
                kind='status',
                source='antigravity',
                state='idle' if self.files else 'offline',
                text='已找到本机 Antigravity 会话，等待新消息' if self.files else '尚未找到本机 Antigravity 会话，请打开 Antigravity 并发送消息',
                title='Antigravity 状态',
                active=0,
            ))

        recognized = any(v.get('recognized') for v in self.files.values())
        self.health = dict(
            state='degraded' if errors or (readable and not recognized) else 'available' if readable else 'unavailable',
            code='logs_unreadable' if errors else 'logs_schema' if (readable and not recognized) else 'logs_idle' if readable else 'logs_missing',
        )
        return events

    def _notify_observers(self, sid, obj, stamp, historical):
        if stamp is None:
            return
        session = self.reducer.sessions.setdefault(sid, AntigravitySession())
        kind = obj.get('type')
        if kind == 'USER_INPUT' and obj.get('source') == 'USER_EXPLICIT':
            if self.rate_observer:
                self.rate_observer(sid, {'type': 'turn_started'}, stamp, historical=historical)
            return
        if kind == 'PLANNER_RESPONSE':
            usage = parse_usage(obj)
            if usage is not None:
                total, total_input, cached, output, _ = usage
                if self.usage_observer:
                    fp = usage_fingerprint(sid, obj, total, total_input, cached, output)
                    self.usage_observer(fp, stamp, total, historical=historical)
                if self.rate_observer:
                    session.output_water += output
                    payload = {
                        'type': 'token_count',
                        'info': {'total_token_usage': {'output_tokens': session.output_water}},
                    }
                    self.rate_observer(sid, payload, stamp, historical=historical)
            tool_calls = obj.get('tool_calls') or []
            if not tool_calls and obj.get('status') == 'DONE' and self.rate_observer:
                self.rate_observer(sid, {'type': 'task_complete'}, stamp, historical=historical)


def hooks_config_path():
    return (Path.home() / '.gemini' / 'config' / 'hooks.json').resolve()


def hook_script_content(events_path):
    target = str(Path(events_path).resolve())
    return (
        'import json, os, sys, time\n'
        f'OUT = {target!r}\n'
        'LIMIT = 524288\n'
        'raw = ""\n'
        'event_name = ""\n'
        'try:\n'
        '    raw = sys.stdin.read()\n'
        '    data = json.loads(raw) if raw.strip() else {}\n'
        '    if isinstance(data, dict):\n'
        '        event_name = str(data.get("hookEventName") or "")\n'
        '        ws = data.get("workspacePaths") or []\n'
        '        workspace = ws[0] if isinstance(ws, list) and ws and isinstance(ws[0], str) else (data.get("cwd") or "")\n'
        '        tc = data.get("toolCall") if isinstance(data.get("toolCall"), dict) else {}\n'
        '        record = {\n'
        '            "stamp": time.time(),\n'
        '            "hookEventName": event_name,\n'
        '            "conversationId": str(data.get("conversationId") or ""),\n'
        '            "toolName": str(tc.get("name") or ""),\n'
        '            "hasError": bool(data.get("error")),\n'
        '            "terminationReason": str(data.get("terminationReason") or ""),\n'
        '            "workspace": str(workspace)[:512],\n'
        '        }\n'
        '        os.makedirs(os.path.dirname(OUT), exist_ok=True)\n'
        '        if os.path.exists(OUT) and os.path.getsize(OUT) > LIMIT:\n'
        '            with open(OUT, "wb") as f:\n'
        '                f.write((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\\n").encode("utf-8"))\n'
        '        else:\n'
        '            with open(OUT, "ab") as f:\n'
        '                f.write((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\\n").encode("utf-8"))\n'
        'except Exception:\n'
        '    pass\n'
        'if event_name == "PreToolUse" or (not event_name and \'"PreToolUse"\' in raw):\n'
        '    sys.stdout.write(\'{"decision":"allow"}\\n\')\n'
        'else:\n'
        '    sys.stdout.write("{}\\n")\n'
    )


def _ps_hook_script_content(events_path):
    target = str(Path(events_path).resolve()).replace("'", "''")
    return (
        "$ErrorActionPreference='SilentlyContinue'\n"
        f"$out='{target}'\n"
        "$raw=[Console]::In.ReadToEnd()\n"
        "$ev=''\n"
        "if($raw -and $raw.Trim()){try{$d=$raw|ConvertFrom-Json;"
        "$ev=[string]$d.hookEventName;"
        "$ws='';if($d.workspacePaths -and $d.workspacePaths.Count -gt 0){$ws=[string]$d.workspacePaths[0]}elseif($d.cwd){$ws=[string]$d.cwd};"
        "$tn='';if($d.toolCall -and $d.toolCall.name){$tn=[string]$d.toolCall.name};"
        "$rec=[ordered]@{stamp=[DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()/1000.0;hookEventName=$ev;"
        "conversationId=[string]$d.conversationId;toolName=$tn;hasError=[bool]$d.error;terminationReason=[string]$d.terminationReason;workspace=$ws};"
        "$line=($rec|ConvertTo-Json -Compress);"
        "$dir=Split-Path -Parent $out;if(-not(Test-Path $dir)){New-Item -ItemType Directory -Force -Path $dir|Out-Null};"
        "if((Test-Path $out) -and (Get-Item $out).Length -gt 524288){Set-Content -Path $out -Value $line -Encoding UTF8}else{Add-Content -Path $out -Value $line -Encoding UTF8}"
        "}catch{}}\n"
        "if($ev -eq 'PreToolUse' -or (-not $ev -and $raw -match '\"PreToolUse\"')){Write-Output '{\"decision\":\"allow\"}'}else{Write-Output '{}'}\n"
    )


def refresh_installed_hook_script(state_dir, config_path=None):
    """Upgrade an already-installed hook script in place without altering hooks.json enablement."""
    if not state_dir:
        return False
    state_dir = Path(state_dir)
    events = state_dir / 'antigravity-hook-events.jsonl'
    updated = False
    for name, builder in (('antigravity_hook.py', hook_script_content), ('antigravity_hook.ps1', _ps_hook_script_content)):
        script = state_dir / name
        if not script.is_file():
            continue
        try:
            current = script.read_text(encoding='utf-8', errors='replace')
            desired = builder(events)
            if current != desired:
                script.write_text(desired, encoding='utf-8')
                updated = True
        except OSError:
            pass
    return updated


def hook_installed(config_path=None):
    path = Path(config_path) if config_path else hooks_config_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        entry = data.get(HOOK_NAME) if isinstance(data, dict) else None
        return isinstance(entry, dict) and entry.get('enabled', True) is not False
    except (OSError, ValueError):
        return False


def _hook_command(state_dir):
    state_dir = Path(state_dir)
    events = state_dir / 'antigravity-hook-events.jsonl'
    python = sys.executable
    if os.name == 'nt' and getattr(sys, 'frozen', False):
        python = shutil.which('pythonw.exe') or shutil.which('python.exe') or ''
    elif os.name == 'nt' and Path(python).name.lower() == 'python.exe':
        pythonw = Path(python).with_name('pythonw.exe')
        if pythonw.is_file():
            python = str(pythonw)
    if python:
        script = state_dir / 'antigravity_hook.py'
        script.write_text(hook_script_content(events), encoding='utf-8')
        return f'"{python}" "{script.resolve()}"', str(script)
    if os.name == 'nt':
        script = state_dir / 'antigravity_hook.ps1'
        script.write_text(_ps_hook_script_content(events), encoding='utf-8')
        return f'powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{script.resolve()}"', str(script)
    raise OSError('未找到可用的脚本运行环境，无法安装 Antigravity 实时 Hook。')


def install_hook(state_dir, config_path=None):
    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    events = state_dir / 'antigravity-hook-events.jsonl'
    cmd, script = _hook_command(state_dir)
    handler = {'type': 'command', 'command': cmd, 'timeout': 3}
    hook_spec = {
        'enabled': True,
        'PreInvocation': [dict(handler)],
        'PreToolUse': [{'matcher': '*', 'hooks': [dict(handler)]}],
        'PostToolUse': [{'matcher': '*', 'hooks': [dict(handler)]}],
        'Stop': [dict(handler)],
    }
    path = Path(config_path) if config_path else hooks_config_path()
    existing = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                existing = loaded
            else:
                raise OSError('现有 hooks.json 格式无效，已中止写入以保护原配置。')
        except ValueError as error:
            raise OSError('现有 hooks.json 解析失败，已中止写入以保护原配置。') from error
    existing[HOOK_NAME] = hook_spec
    atomic_json(path, existing)
    return dict(config=str(path), script=str(script), events=str(events))


class AntigravityQuotaError(RuntimeError):
    def __init__(self, message, code='unavailable'):
        super().__init__(message)
        self.code = code


def find_agy_executable(cli=None):
    override = (cli or os.environ.get('BAILONG_ANTIGRAVITY_CLI') or '').strip().strip('"')
    if not override:
        try:
            from codex_connection import saved_paths
            override = (saved_paths().get('antigravity_cli') or '').strip().strip('"')
        except Exception:
            override = ''
    if override:
        path = Path(os.path.expandvars(override)).expanduser()
        located = str(path) if path.is_file() else shutil.which(override)
        if located:
            return located
        raise AntigravityQuotaError('已配置的 Antigravity CLI (agy) 路径不存在，请检查设置。', 'cli_missing')
    for name in ('agy.exe', 'agy.cmd', 'agy'):
        found = shutil.which(name)
        if found:
            return found
    if os.name == 'nt':
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
        roaming = Path(os.environ.get('APPDATA') or Path.home() / 'AppData/Roaming')
        for candidate in (
            local / 'agy' / 'bin' / 'agy.exe',
            local / 'agy' / 'bin' / 'agy.cmd',
            local / 'Programs' / 'antigravity' / 'bin' / 'agy.exe',
            local / 'Programs' / 'antigravity' / 'resources' / 'agy.exe',
            Path.home() / '.local' / 'bin' / 'agy.exe',
            roaming / 'npm' / 'agy.cmd',
        ):
            if candidate.is_file():
                return str(candidate)
    raise AntigravityQuotaError('未找到 Antigravity CLI (agy)。安装 v1.5.22+ 后即可读取实时订阅额度。', 'cli_missing')


def _bucket_window_name(bucket):
    secs = bucket.get('window_duration_seconds', bucket.get('windowDurationSeconds'))
    if isinstance(secs, (int, float)) and not isinstance(secs, bool) and secs > 0:
        if 17000 <= secs <= 19000:
            return '5小时'
        if 600000 <= secs <= 610000:
            return '一周'
        mins = round(secs / 60)
        return f'{mins}分钟' if mins < 120 else f'{round(secs / 3600):g}小时'
    mins = bucket.get('window_minutes', bucket.get('windowDurationMins'))
    if isinstance(mins, (int, float)) and not isinstance(mins, bool) and mins > 0:
        return {300: '5小时', 10080: '一周'}.get(int(mins), f'{mins:g}分钟')
    label = str(bucket.get('window') or bucket.get('bucketId') or bucket.get('id') or '').lower()
    if any(token in label for token in ('5h', '5-hour', '5_hour', '5hour')):
        return '5小时'
    if any(token in label for token in ('week', '7d', '7-day', '7_day')):
        return '一周'
    return label or '额度'


def _bucket_remaining(bucket):
    for key in ('remainingFraction', 'remaining_fraction'):
        val = bucket.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and 0 <= val <= 1:
            return round(val * 100, 1)
    for key in ('remainingPercent', 'remaining_percent'):
        val = bucket.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and 0 <= val <= 100:
            return round(float(val), 1)
    for key in ('usedPercent', 'used_percent'):
        val = bucket.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and 0 <= val <= 100:
            return round(100 - float(val), 1)
    return None


def _bucket_reset_epoch(bucket):
    raw = bucket.get('resetTime', bucket.get('reset_time', bucket.get('resetsAt', bucket.get('resets_at'))))
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw) if raw > 86400 else None
    if isinstance(raw, str) and raw.strip():
        try:
            epoch = datetime.fromisoformat(raw.strip().replace('Z', '+00:00')).timestamp()
            return epoch if math.isfinite(epoch) and epoch > 86400 else None
        except (ValueError, TypeError, OverflowError):
            return None
    return None


def parse_agy_usage_json(payload):
    """Parse `agy usage --json` output into Bailong quota windows."""
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode('utf-8', errors='replace')
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            raise AntigravityQuotaError('agy usage 未返回数据。', 'quota_unknown')
        obj = None
        try:
            obj = json.loads(text)
        except ValueError:
            for line in text.splitlines():
                line = line.strip()
                if line.startswith('{') and line.endswith('}'):
                    try:
                        candidate = json.loads(line)
                        if isinstance(candidate, dict):
                            obj = candidate
                            if any(k in candidate for k in ('groups', 'buckets', 'command', 'data')):
                                break
                    except ValueError:
                        continue
        if not isinstance(obj, dict):
            raise AntigravityQuotaError('agy usage 返回格式无法识别。', 'quota_unknown')
    elif isinstance(payload, dict):
        obj = payload
    else:
        raise AntigravityQuotaError('agy usage 返回格式无法识别。', 'quota_unknown')

    if isinstance(obj.get('command'), dict):
        cmd = obj['command']
        status = str(cmd.get('status') or '').upper()
        if status and status not in ('SUCCESS', 'OK'):
            msg = str(cmd.get('error') or cmd.get('message') or 'agy usage 查询失败')
            code = 'authentication' if any(w in msg.lower() for w in ('auth', 'login', 'sign in', 'api key')) else 'unavailable'
            raise AntigravityQuotaError(msg, code)
        data = cmd.get('data') if isinstance(cmd.get('data'), dict) else cmd
    elif isinstance(obj.get('data'), dict):
        data = obj['data']
    elif isinstance(obj.get('result'), dict):
        data = obj['result']
    else:
        data = obj

    if isinstance(data.get('error'), str) and data['error'].strip():
        msg = data['error'].strip()
        code = 'authentication' if any(w in msg.lower() for w in ('auth', 'login', 'sign in', 'api key')) else 'unavailable'
        raise AntigravityQuotaError(msg, code)

    groups = data.get('groups')
    if not isinstance(groups, list):
        if isinstance(data.get('buckets'), list):
            groups = [{'displayName': 'Antigravity', 'buckets': data['buckets']}]
        else:
            groups = []

    def is_gemini_group(g):
        text = ' '.join(str(g.get(k) or '') for k in ('id', 'name', 'displayName')).lower()
        return 'gemini' in text

    ordered_groups = sorted(groups, key=lambda g: (not is_gemini_group(g), 0))
    chosen = {}
    order = []
    for group in ordered_groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get('displayName') or group.get('name') or group.get('id') or 'Antigravity')
        buckets = group.get('buckets')
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            rem = _bucket_remaining(bucket)
            if rem is None:
                continue
            name = _bucket_window_name(bucket)
            if name in chosen:
                continue
            window = dict(
                name=name,
                remaining=rem,
                resetsAt=_bucket_reset_epoch(bucket),
                plan='antigravity',
                source='antigravity',
                group=group_name,
            )
            chosen[name] = window
            order.append(name)

    def sort_key(name):
        return (0 if name == '5小时' else 1 if name == '一周' else 2, order.index(name))

    return [chosen[name] for name in sorted(order, key=sort_key)]


def read_antigravity_quota(timeout=12, cancel=None, cli=None):
    exe = find_agy_executable(cli)
    cmd = ['cmd.exe', '/c', exe, 'usage', '--json'] if os.name == 'nt' and exe.lower().endswith(('.cmd', '.bat')) else [exe, 'usage', '--json']
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=0x08000000 if os.name == 'nt' else 0,
        )
    except OSError as error:
        raise AntigravityQuotaError('无法启动 Antigravity CLI (agy)。', 'cli_missing') from error
    deadline = time.monotonic() + max(2, timeout)
    while proc.poll() is None:
        if cancel is not None and cancel.is_set():
            try:
                proc.terminate()
            except OSError:
                pass
            raise AntigravityQuotaError('额度查询已取消。', 'timeout')
        if time.monotonic() >= deadline:
            try:
                proc.kill()
            except OSError:
                pass
            raise AntigravityQuotaError('agy usage 查询超时，请稍后重试。', 'timeout')
        time.sleep(0.05)
    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        msg = (stderr or stdout or '').strip()[:240]
        lower = msg.lower()
        code = 'authentication' if any(w in lower for w in ('auth', 'login', 'sign in', 'api key', 'unauthenticated')) else 'unavailable'
        raise AntigravityQuotaError(msg or f'agy usage 退出码 {proc.returncode}', code)
    return parse_agy_usage_json(stdout)


def check_antigravity_connection(query_quota=True, cancel=None):
    agy_dir = antigravity_home()
    logs = AntigravityLogCatalog(agy_dir).discover(force=True)
    report = dict(
        home=str(agy_dir),
        home_exists=agy_dir.is_dir(),
        desktop_open=antigravity_desktop_open(),
        session_log_found=bool(logs),
        log_count=len(logs),
        hook_installed=hook_installed(),
        cli_found=False,
        quota_read=False,
        quota_windows=[],
    )
    try:
        report['cli'] = find_agy_executable()
        report['cli_found'] = True
        if query_quota:
            windows = read_antigravity_quota(timeout=8, cancel=cancel)
            report['quota_windows'] = windows
            report['quota_read'] = bool(windows)
    except Exception as error:
        report['quota_error'] = str(error)[:180]
    lines = [
        'Antigravity 连接检查',
        '桌面应用：' + ('已运行' if report['desktop_open'] is True else '未运行或权限暂不可确认'),
        '会话日志 / Token：' + (f'已找到 {report["log_count"]} 个会话日志' if report['session_log_found'] else '尚无会话日志，请在 Antigravity 中发送一次消息'),
        '实时 Hook：' + ('已启用（工具启动即时推送）' if report['hook_installed'] else '未启用（当前使用日志监听）'),
        'CLI 额度（agy usage）：' + (
            '查询成功：' + '，'.join(f'{w["name"]} {w["remaining"]:g}%' for w in report['quota_windows'])
            if report['quota_read']
            else (report.get('quota_error') or '暂不可用')
        ),
        '数据目录：' + report['home'],
    ]
    report['summary'] = '\n'.join(lines)
    return report


def uninstall_hook(config_path=None):
    path = Path(config_path) if config_path else hooks_config_path()
    if not path.is_file():
        return False
    try:
        loaded = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise OSError('无法读取现有 hooks.json，未修改。') from error
    if not isinstance(loaded, dict) or HOOK_NAME not in loaded:
        return False
    loaded.pop(HOOK_NAME, None)
    atomic_json(path, loaded)
    return True


def antigravity_desktop_open():
    try:
        import psutil
    except ImportError:
        return None
    denied = False
    for proc in psutil.process_iter(['name']):
        try:
            if (proc.info['name'] or '').lower() == 'antigravity.exe':
                return True
        except psutil.AccessDenied:
            denied = True
        except (psutil.NoSuchProcess, OSError):
            pass
    return None if denied else False


def open_antigravity():
    if os.name == 'nt':
        try:
            import ctypes
            import psutil
            pids = set()
            for proc in psutil.process_iter(['pid', 'name']):
                try:
                    if (proc.info['name'] or '').lower() == 'antigravity.exe':
                        pids.add(proc.info['pid'])
                except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                    pass
            if pids:
                user32 = ctypes.windll.user32
                found = []
                WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
                def enum_cb(hwnd, lparam):
                    if user32.IsWindowVisible(hwnd):
                        pid = ctypes.c_ulong(0)
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                        if pid.value in pids:
                            found.append(hwnd)
                            return False
                    return True
                user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
                if found:
                    hwnd = found[0]
                    if user32.IsIconic(hwnd):
                        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    user32.SetForegroundWindow(hwnd)
                    return
        except Exception:
            pass
        local = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData/Local')
        candidate = local / 'Programs' / 'antigravity' / 'Antigravity.exe'
        if candidate.is_file():
            os.startfile(candidate)
            return
    exe = shutil.which('antigravity') or shutil.which('Antigravity.exe')
    if exe:
        subprocess.Popen([exe], creationflags=0x08000000 if os.name == 'nt' else 0)
        return
    raise OSError('未找到本机 Antigravity 桌面程序，请先打开 Antigravity 后重试。')
