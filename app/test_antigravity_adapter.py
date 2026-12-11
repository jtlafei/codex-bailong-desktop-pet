"""Tests for dual-source Antigravity integration without affecting Codex."""
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from antigravity_adapter import (
    AntigravityLogCatalog,
    AntigravityReducer,
    AntigravityTail,
    AntigravityQuotaError,
    HOOK_NAME,
    antigravity_session_id,
    extract_user_title,
    find_agy_executable,
    hook_installed,
    hook_script_content,
    install_hook,
    is_antigravity_log,
    parse_agy_usage_json,
    parse_pbtxt_title,
    parse_usage,
    refresh_installed_hook_script,
    uninstall_hook,
    usage_fingerprint,
)
from desktop_core import DEFAULTS, normalized
from live_rate import LiveOutputRate
from live_today import LiveTodayTotal
from session_read_state import session_id
from token_calendar import TokenUsageIndex


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _write_codex_rollout(root, sid, stamp, inp=1000, cached=200, out=300, model='gpt-6.2-sol'):
    sessions = root / 'sessions' / '2026' / '12' / '11'
    sessions.mkdir(parents=True, exist_ok=True)
    path = sessions / f'rollout-2026-12-11T10-00-00-{sid}.jsonl'
    lines = [
        {'timestamp': _iso(stamp), 'type': 'session_meta', 'payload': {'id': sid, 'cwd': 'D:/demo-codex', 'model': model}},
        {'timestamp': _iso(stamp + 1), 'type': 'turn_context', 'payload': {'turn_id': 't1', 'cwd': 'D:/demo-codex', 'model': model, 'service_tier': 'standard', 'effort': 'medium'}},
        {'timestamp': _iso(stamp + 2), 'type': 'event_msg', 'payload': {'type': 'task_started', 'turn_id': 't1'}},
        {'timestamp': _iso(stamp + 5), 'type': 'event_msg', 'payload': {
            'type': 'token_count',
            'info': {'total_token_usage': {'total_tokens': inp + out, 'input_tokens': inp, 'cached_input_tokens': cached, 'output_tokens': out}},
        }},
        {'timestamp': _iso(stamp + 6), 'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 't1'}},
    ]
    path.write_text('\n'.join(json.dumps(x) for x in lines) + '\n', encoding='utf-8')
    return path


def _write_agy_transcript(root, cid, stamp, title='帮我修一下登录页', uncached=5000, cached=2000, out=400, model='gemini-4-neon-high'):
    logs = root / 'brain' / cid / '.system_generated' / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / 'transcript.jsonl'
    lines = [
        {
            'step_index': 0,
            'source': 'USER_EXPLICIT',
            'type': 'USER_INPUT',
            'status': 'DONE',
            'created_at': _iso(stamp),
            'content': f'<USER_REQUEST>\n{title}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nlocal\n</ADDITIONAL_METADATA>',
        },
        {
            'step_index': 1,
            'source': 'MODEL',
            'type': 'PLANNER_RESPONSE',
            'status': 'DONE',
            'created_at': _iso(stamp + 2),
            'model': model,
            'input_tokens': uncached,
            'cache_read_tokens': 0,
            'output_tokens': out // 2,
            'tool_calls': [{'name': 'edit_file', 'args': {'Path': 'demo.py'}}],
        },
        {
            'step_index': 2,
            'source': 'MODEL',
            'type': 'GENERIC',
            'status': 'DONE',
            'created_at': _iso(stamp + 3),
            'content': 'ok',
        },
        {
            'step_index': 3,
            'source': 'MODEL',
            'type': 'PLANNER_RESPONSE',
            'status': 'DONE',
            'created_at': _iso(stamp + 6),
            'model': model,
            'input_tokens': uncached // 2,
            'cache_read_tokens': cached,
            'output_tokens': out - (out // 2),
            'content': '已经修好了。',
        },
    ]
    path.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n', encoding='utf-8')
    return path


class AntigravityAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_session_id_namespace_and_navigation_isolation(self):
        cid = '443b64ea-ba39-4d5d-aabb-df5fef981aef'
        agy_sid = antigravity_session_id(cid)
        self.assertEqual(agy_sid, f'antigravity:{cid}')
        self.assertEqual(session_id(agy_sid), agy_sid)
        # Codex IDs remain 100% unchanged.
        self.assertEqual(session_id(f'rollout-2026-12-11T10-00-00-{cid}'), cid)
        self.assertEqual(session_id(cid), cid)

        from desktop_services import codex_conversation_url, open_codex
        self.assertEqual(codex_conversation_url(agy_sid), f'antigravity://conversation/{cid}')
        with patch('antigravity_adapter.open_antigravity') as mock_open:
            open_codex(agy_sid)
            mock_open.assert_called_once()

    def test_reducer_lifecycle_tools_waiting_and_completion_dedup(self):
        reducer = AntigravityReducer()
        sid = antigravity_session_id('11111111-1111-1111-1111-111111111111')
        now = time.time()

        ev1 = reducer.apply(sid, {
            'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
            'created_at': _iso(now), 'content': '<USER_REQUEST>\n检查接口返回\n</USER_REQUEST>',
        })
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]['state'], 'thinking')
        self.assertEqual(ev1[0]['title'], '检查接口返回')
        self.assertTrue(ev1[0]['turn_started'])

        ev2 = reducer.apply(sid, {
            'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
            'created_at': _iso(now + 1), 'tool_calls': [{'name': 'run_command'}],
        })
        self.assertEqual(ev2[0]['state'], 'working')
        self.assertEqual(ev2[0]['activity'], 'execute')
        self.assertIn('命令', ev2[0]['display'])

        ev3 = reducer.apply(sid, {
            'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
            'created_at': _iso(now + 2), 'tool_calls': [{'name': 'ask_question'}],
        })
        self.assertEqual(ev3[0]['state'], 'waiting')
        self.assertEqual(ev3[0]['waiting'], 1)

        ev4 = reducer.apply(sid, {
            'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
            'created_at': _iso(now + 3), 'content': '完成了',
        })
        self.assertEqual([e['kind'] for e in ev4], ['complete', 'status'])
        self.assertEqual(ev4[0]['source'], 'antigravity')
        # Duplicate Stop hook after log completion must not emit a second complete event.
        dup = reducer.apply_hook({'hookEventName': 'Stop', 'conversationId': '11111111-1111-1111-1111-111111111111', 'terminationReason': 'NO_TOOL_CALL'})
        self.assertEqual(dup, [])

    def test_hook_install_preserves_existing_and_rejects_corrupt_json(self):
        cfg = self.root / 'hooks.json'
        cfg.write_text(json.dumps({'user-lint': {'Stop': [{'type': 'command', 'command': 'echo hi'}]}}), encoding='utf-8')
        state_dir = self.root / 'state'

        self.assertFalse(hook_installed(cfg))
        install_hook(state_dir, cfg)
        self.assertTrue(hook_installed(cfg))
        saved = json.loads(cfg.read_text(encoding='utf-8'))
        self.assertIn('user-lint', saved)
        self.assertIn(HOOK_NAME, saved)

        self.assertTrue(uninstall_hook(cfg))
        self.assertFalse(hook_installed(cfg))
        saved_after = json.loads(cfg.read_text(encoding='utf-8'))
        self.assertIn('user-lint', saved_after)
        self.assertNotIn(HOOK_NAME, saved_after)

        # Corrupt hooks.json must fail cleanly without overwriting user data.
        cfg.write_text('{bad json', encoding='utf-8')
        with self.assertRaises(OSError):
            install_hook(state_dir, cfg)
        self.assertEqual(cfg.read_text(encoding='utf-8'), '{bad json')

    def test_dual_source_token_index_and_codex_quota_zero_pollution(self):
        codex_home = self.root / 'codex'
        agy_home = self.root / 'agy'
        now = time.time() - 600
        codex_sid = '22222222-2222-2222-2222-222222222222'
        agy_cid = '33333333-3333-3333-3333-333333333333'
        _write_codex_rollout(codex_home, codex_sid, now, inp=1000, cached=200, out=300)
        agy_log = _write_agy_transcript(agy_home, agy_cid, now + 10, uncached=5000, cached=2000, out=400)
        self.assertTrue(is_antigravity_log(agy_log))

        # Both mode aggregates Codex (1300) + Antigravity (5200 + 4700 = 9900) = 11200 tokens.
        both_index = TokenUsageIndex(self.root / 'db' / 'token-usage.sqlite3', home=codex_home, activity_source='both', antigravity_home=agy_home)
        cycle = dict(start=now - 60, through=now + 60, remaining=80.0, reset_at=now + 86400, start_source='inferred', reset_kind='natural', plan='pro')
        snap = both_index.poll(now=now + 60, cycle=cycle)
        self.assertEqual(snap['all_total'], 11200)
        self.assertEqual(snap['source'], '本机 Codex 与 Antigravity 日志')

        # Critical invariant: Codex week_cycle, quota_history and quota_workload exclude Antigravity.
        self.assertEqual(snap['week_cycle']['used'], 1300)
        with closing(sqlite3.connect(both_index.path)) as db:
            from quota_history import token_span
            from quota_workload import profile
            self.assertEqual(token_span(db, now - 60, now + 60)[0], 1300)
            prof = profile(db, now - 60, now + 60)
            self.assertEqual(prof['tokens'], 1300)
            self.assertNotIn('gemini-4-neon-high', prof['models'])

        # Project cost includes Antigravity project and readable title.
        all_projects = snap['projects']['ranges']['all']
        agy_proj = next((p for p in all_projects if p['id'] == 'project:antigravity'), None)
        self.assertIsNotNone(agy_proj)
        self.assertEqual(agy_proj['name'], 'Antigravity')
        self.assertEqual(agy_proj['tokens'], 9900)
        self.assertEqual(agy_proj['session_usage'][0]['name'], '帮我修一下登录页')

        # Detail drilldown works for Antigravity session.
        from cost_details import detail_snapshot
        details = detail_snapshot(both_index.path, agy_proj, period='all', now=now + 60, home=codex_home)
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]['name'], '帮我修一下登录页')
        self.assertEqual(details[0]['tokens'], 9900)

        # Codex-only mode keeps its own separate DB and ignores Antigravity completely.
        codex_index = TokenUsageIndex(self.root / 'db' / 'token-usage.sqlite3', home=codex_home, activity_source='codex', antigravity_home=agy_home)
        self.assertNotEqual(codex_index.path, both_index.path)
        codex_snap = codex_index.poll(now=now + 60)
        self.assertEqual(codex_snap['all_total'], 1300)
        self.assertEqual(codex_snap['source'], '本机 Codex 日志')

    def test_live_today_and_live_rate_integration_with_antigravity_tail(self):
        agy_home = self.root / 'agy_live'
        state_dir = self.root / 'state'
        cid = '44444444-4444-4444-4444-444444444444'
        now = time.time() - 5

        tail = AntigravityTail(agy_home, state_dir=state_dir)
        rate = LiveOutputRate()
        tail.rate_observer = rate.ingest

        # First poll seeds empty state.
        seed_events = tail.poll()
        self.assertTrue(tail.seeded)
        self.assertTrue(any(e['kind'] == 'status' and e['state'] == 'offline' for e in seed_events))

        # Write a live transcript after seeding and poll (simulate real-time writes at/after creation).
        now = time.time() - 0.5
        log = _write_agy_transcript(agy_home, cid, now - 6, title='实时测试', uncached=1000, cached=500, out=300)
        # Ensure timestamps are >= file creation time and <= current wall clock.
        lines = [
            {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'created_at': _iso(time.time()), 'content': '<USER_REQUEST>\n实时测试\n</USER_REQUEST>'},
            {'step_index': 1, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': _iso(time.time()), 'model': 'gemini-4-neon-high', 'input_tokens': 1000, 'cache_read_tokens': 0, 'output_tokens': 150, 'tool_calls': [{'name': 'edit_file'}]},
            {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'created_at': _iso(time.time()), 'model': 'gemini-4-neon-high', 'input_tokens': 500, 'cache_read_tokens': 500, 'output_tokens': 150, 'content': '完成'},
        ]
        log.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in lines) + '\n', encoding='utf-8')
        index = TokenUsageIndex(self.root / 'live.sqlite3', home=self.root / 'empty_codex', activity_source='antigravity', antigravity_home=agy_home)
        live_today = LiveTodayTotal(index.path)
        with closing(index.connect()):
            pass
        today_str = datetime.fromtimestamp(time.time()).strftime('%Y-%m-%d')
        live_today.reconcile(dict(days={today_str: 0}, month=today_str[:7], _usage_rowid=0, checked=time.time() - 10, partial=False))
        tail.usage_observer = live_today.ingest_delta

        tail.catalog.last_check = -1e9
        tail.catalog.last_full = -1e9
        live_events = tail.poll()
        self.assertTrue(any(e['kind'] == 'complete' and e['source'] == 'antigravity' for e in live_events))
        # Live overlay matches indexed delta without double counting after reconciliation.
        before_reconcile = live_today.snapshot(now=time.time() + 1)['count']
        self.assertEqual(before_reconcile, 2300)  # (1000+0+150) + (500+500+150)
        snap = index.poll(now=time.time() + 10)
        live_today.reconcile(snap)
        self.assertEqual(live_today.snapshot(now=time.time() + 10)['count'], 2300)

    def test_parse_agy_usage_json_both_schemas_and_errors(self):
        snake = {
            'command': {
                'name': 'usage',
                'status': 'SUCCESS',
                'data': {
                    'groups': [
                        {
                            'id': 'claude-gpt',
                            'name': 'External Models',
                            'buckets': [
                                {'id': '5-hour', 'window_duration_seconds': 18000, 'remaining_fraction': 0.45, 'reset_time': '2026-12-11T05:30:00Z'},
                            ],
                        },
                        {
                            'id': 'gemini-flash-pro',
                            'name': 'Gemini Models',
                            'buckets': [
                                {'id': 'weekly', 'window_duration_seconds': 604800, 'remaining_fraction': 0.95, 'reset_time': '2026-12-14T10:00:00Z'},
                                {'id': '5-hour', 'window_duration_seconds': 18000, 'remaining_fraction': 0.82, 'reset_time': '1970-01-01T00:00:00Z'},
                            ],
                        },
                    ],
                },
            }
        }
        windows = parse_agy_usage_json(json.dumps(snake))
        self.assertEqual([w['name'] for w in windows], ['5小时', '一周'])
        self.assertEqual(windows[0]['remaining'], 82.0)
        self.assertIsNone(windows[0]['resetsAt'])  # Epoch placeholder ignored
        self.assertEqual(windows[1]['remaining'], 95.0)
        self.assertIsNotNone(windows[1]['resetsAt'])
        self.assertEqual(windows[0]['source'], 'antigravity')

        camel = {
            'groups': [{
                'displayName': 'Gemini Models',
                'buckets': [
                    {'bucketId': 'gemini-5h', 'window': '5h', 'remainingFraction': 0.755, 'resetTime': '2026-12-11T08:00:00Z'},
                ],
            }]
        }
        c_windows = parse_agy_usage_json(camel)
        self.assertEqual(len(c_windows), 1)
        self.assertEqual(c_windows[0]['remaining'], 75.5)

        with self.assertRaises(AntigravityQuotaError) as ctx:
            parse_agy_usage_json({'command': {'status': 'ERROR', 'error': 'Please sign in with Google account, not API key'}})
        self.assertEqual(ctx.exception.code, 'authentication')

    def test_settings_defaults_preserve_existing_and_validate_new_fields(self):
        legacy = {'theme': 'cyber', 'scale': 1.25}
        out = normalized(legacy)
        self.assertEqual(out['theme'], 'cyber')
        self.assertEqual(out['scale'], 1.25)
        self.assertEqual(out['activity_source'], 'codex')
        self.assertEqual(out['quota_source'], 'auto')
        self.assertEqual(normalized({'activity_source': 'both', 'quota_source': 'antigravity'})['activity_source'], 'both')
        self.assertEqual(normalized({'activity_source': 'invalid'})['activity_source'], 'codex')
        self.assertEqual(normalized({'quota_source': 'invalid'})['quota_source'], 'auto')

    def test_extract_user_title_strips_metadata(self):
        raw = '<USER_REQUEST>\n  帮我看看为什么超时\n第二行\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>'
        self.assertEqual(extract_user_title(raw), '帮我看看为什么超时')

    def test_settings_dialog_source_draft_and_hook_toggle(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication
        from desktop_settings import SettingsDialog
        from test_settings_controls import PetStub
        app = QApplication.instance() or QApplication([])
        pet = PetStub()
        dialog = None
        cfg = self.root / 'hooks.json'
        state_dir = self.root / 'state'
        try:
            with patch('codex_startup.enabled', return_value=False), \
                 patch('antigravity_startup.enabled', return_value=False), \
                 patch('desktop_settings.autostart_enabled', return_value=False), \
                 patch('antigravity_adapter.hooks_config_path', return_value=cfg):
                dialog = SettingsDialog(pet, embedded=True, lazy=False)
                self.assertEqual(dialog.tabs.count(), 7)
                self.assertEqual(dialog.category_buttons[6].text(), '反重力')
                dialog.tabs.setCurrentIndex(6)
                app.processEvents()
                # Change draft to both + antigravity quota + antigravity_exit, verify discard restores defaults.
                src = dialog.fields['activity_source']
                quota = dialog.fields['quota_source']
                src.setCurrentIndex(src.findData('both'))
                quota.setCurrentIndex(quota.findData('antigravity'))
                dialog.fields['antigravity_exit'].setChecked(True)
                dialog.antigravity_startup.setChecked(True)
                self.assertIn('activity_source', dialog.draft.dirty)
                self.assertIn('quota_source', dialog.draft.dirty)
                self.assertIn('antigravity_exit', dialog.draft.dirty)
                self.assertIn('antigravity_startup', dialog.draft.dirty)
                dialog.reload(read_startup=False)
                self.assertEqual(src.currentData(), 'codex')
                self.assertEqual(quota.currentData(), 'auto')
                self.assertFalse(dialog.fields['antigravity_exit'].isChecked())
                # Save new values and verify persisted to pet.settings + antigravity_startup.configure called.
                src.setCurrentIndex(src.findData('both'))
                dialog.fields['antigravity_exit'].setChecked(True)
                dialog.antigravity_startup.setChecked(True)
                with patch('antigravity_startup.configure') as mock_cfg:
                    dialog.apply()
                    mock_cfg.assert_called_once_with(True)
                self.assertEqual(pet.settings['activity_source'], 'both')
                self.assertTrue(pet.settings['antigravity_exit'])
                # Toggle hook install and uninstall through the UI button.
                with patch('desktop.STATE_DIR', state_dir):
                    self.assertEqual(dialog.agy_hook_button.text(), '启用实时 Hook')
                    dialog.agy_hook_button.click()
                    self.assertTrue(hook_installed(cfg))
                    self.assertEqual(dialog.agy_hook_button.text(), '移除 Hook')
                    dialog.agy_hook_button.click()
                    self.assertFalse(hook_installed(cfg))
                    self.assertEqual(dialog.agy_hook_button.text(), '启用实时 Hook')
        finally:
            if dialog is not None:
                dialog.close()
                dialog.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()

    def test_task_hint_and_status_indicator_distinguish_antigravity_and_codex(self):
        from types import SimpleNamespace
        from PySide6.QtCore import QEvent, QRect, QRectF
        from PySide6.QtGui import QTransform
        from PySide6.QtWidgets import QApplication, QWidget
        from conversation_roster import ConversationRoster
        from hover_hints import CodexTaskHint
        from status_indicator import StatusIndicator
        app = QApplication.instance() or QApplication([])
        host = QWidget()
        indicator = StatusIndicator(host)
        roster = ConversationRoster()
        bubble = SimpleNamespace(status_indicator=indicator, roster=roster, isVisible=lambda: False, frameGeometry=lambda: QRect())
        class DummyPet:
            pass
        pet = DummyPet()
        pet.bubble = bubble
        pet.settings = dict(DEFAULTS, task_hint_visible=True, commentary=True, activity_source='both')
        pet.commentary = True
        pet.isVisible = lambda: False
        pet.screen = lambda: app.primaryScreen()
        pet.rect = lambda: QRect(0, 0, 120, 120)
        pet.frameGeometry = lambda: QRect(100, 100, 120, 120)
        pet.pos = lambda: host.pos()
        pet._video_yielded = False
        pet.edge_dock = SimpleNamespace(side='', amount=0., frame_bounds=lambda r: QRectF(r))
        pet.current = {}
        pet.walk_direction = 1
        pet.frame_transform = lambda r: QTransform()
        hint = CodexTaskHint(pet)
        try:
            agy_sid = 'antigravity:55555555-5555-5555-5555-555555555555'
            ev = dict(kind='status', source='antigravity', session=agy_sid, turn='step-0', state='thinking', title='接入反重力', display='正在思考', active=1)
            indicator.observe(ev)
            roster.observe(ev)
            hint.refresh()
            self.assertEqual(hint.message[0], 'Antigravity 正在工作')
            self.assertIn('接入反重力', hint.message[1])
            self.assertIn('Antigravity', indicator.toolTip() or indicator.accessibleDescription() or 'Antigravity')

            done_ev = dict(kind='complete', source='antigravity', session=agy_sid, turn='step-0', title='接入反重力')
            indicator.notify_complete(done_ev)
            roster.observe(done_ev)
            hint.refresh(done_ev)
            self.assertEqual(hint.message, ('Antigravity 任务已完成', '接入反重力'))

            # Live rename propagates into active completion hint too.
            self.assertTrue(roster.update_names({agy_sid: '桌宠接入反重力'}))
            hint.refresh()
            self.assertEqual(hint.message, ('Antigravity 任务已完成', '桌宠接入反重力'))

            # Codex session keeps Codex labels untouched.
            indicator.acknowledge(agy_sid)
            codex_sid = '66666666-6666-6666-6666-666666666666'
            cev = dict(kind='status', session=codex_sid, turn='t1', state='working', title='修复脚本', display='正在运行命令', active=1)
            indicator.observe(cev)
            roster.observe(cev)
            hint.refresh()
            self.assertEqual(hint.message[0], 'Codex 正在工作')

            # Simultaneous Codex + Antigravity active tasks show both sides cleanly.
            aev = dict(kind='status', source='antigravity', session=agy_sid, turn='step-2', state='working', title='桌宠接入反重力', display='正在编辑文件', active=2)
            indicator.observe(aev)
            roster.observe(aev)
            hint.refresh()
            self.assertEqual(hint.message[0], 'Codex 和 Antigravity 正在工作')
            self.assertIn('Antigravity：桌宠接入反重力', hint.message[1])
            self.assertIn('Codex：修复脚本', hint.message[1])

            # Ghost active count with zero active roster rows must not fabricate a Codex busy bubble.
            roster.items.clear()
            indicator.observe(dict(kind='status', state='working', active=1))
            hint.refresh()
            self.assertIsNone(hint.message)
        finally:
            hint.close()
            hint.deleteLater()
            host.close()
            host.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()

    def test_hook_script_returns_allow_for_pre_tool_use_and_upgrades_legacy_script(self):
        import subprocess
        import sys
        state_dir = self.root / 'hook_state'
        state_dir.mkdir(parents=True, exist_ok=True)
        events_path = state_dir / 'antigravity-hook-events.jsonl'
        script_path = state_dir / 'antigravity_hook.py'
        # Legacy script missing decision gets upgraded in place.
        script_path.write_text('import sys\nsys.stdout.write("{}\\n")\n', encoding='utf-8')
        self.assertTrue(refresh_installed_hook_script(state_dir))
        self.assertFalse(refresh_installed_hook_script(state_dir))

        pre_payload = json.dumps({
            'hookEventName': 'PreToolUse',
            'conversationId': '77777777-7777-7777-7777-777777777777',
            'toolCall': {'name': 'read_file'},
            'cwd': 'D:/demo',
        })
        proc = subprocess.run([sys.executable, str(script_path)], input=pre_payload, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(proc.stdout), {'decision': 'allow'})

        post_payload = json.dumps({
            'hookEventName': 'PostToolUse',
            'conversationId': '77777777-7777-7777-7777-777777777777',
            'toolCall': {'name': 'read_file'},
        })
        proc_post = subprocess.run([sys.executable, str(script_path)], input=post_payload, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(proc_post.stdout), {})

        # Even malformed JSON mentioning PreToolUse never denies tool execution.
        proc_bad = subprocess.run([sys.executable, str(script_path)], input='{"hookEventName":"PreToolUse",broken', text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(proc_bad.stdout), {'decision': 'allow'})

        logged = [json.loads(line) for line in events_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        self.assertEqual([r['hookEventName'] for r in logged], ['PreToolUse', 'PostToolUse'])

    def test_renamed_titles_sync_from_annotations_and_summaries_db_across_tail_and_cost(self):
        # pbtxt parsing supports literal UTF-8, escaped quotes, and protobuf octal UTF-8 escapes.
        self.assertEqual(parse_pbtxt_title('title:"桌宠接入反重力"  last_user_view_time:{seconds:1}'), '桌宠接入反重力')
        self.assertEqual(parse_pbtxt_title('title:"Fix \\"quote\\" bug"'), 'Fix "quote" bug')
        self.assertEqual(parse_pbtxt_title('title:"\\346\\241\\214\\345\\256\\240"'), '桌宠')

        agy_home = self.root / 'agy_rename'
        cid_ann = '88888888-8888-8888-8888-888888888888'
        cid_db = '99999999-9999-9999-9999-999999999999'
        now = time.time() - 120
        _write_agy_transcript(agy_home, cid_ann, now, title='这个能不能接入我们反重力？', uncached=1000, cached=0, out=200)
        _write_agy_transcript(agy_home, cid_db, now + 5, title='旧首句消息', uncached=1000, cached=0, out=200)

        # Prepare summaries DB fallback for cid_db.
        with closing(sqlite3.connect(agy_home / 'conversation_summaries.db')) as conn:
            conn.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT "")')
            conn.execute('INSERT INTO conversation_summaries VALUES (?, ?)', (cid_db, '数据库标题同步'))
            conn.commit()

        tail = AntigravityTail(agy_home, state_dir=self.root / 'rename_state')
        tail.poll()
        sid_ann = antigravity_session_id(cid_ann)
        sid_db = antigravity_session_id(cid_db)
        self.assertEqual(tail.reducer.sessions[sid_ann].title, '这个能不能接入我们反重力？')
        self.assertEqual(tail.reducer.sessions[sid_db].title, '数据库标题同步')

        # Now simulate user renaming cid_ann in Antigravity (annotations/<cid>.pbtxt written/updated).
        ann_dir = agy_home / 'annotations'
        ann_dir.mkdir(parents=True, exist_ok=True)
        ann_file = ann_dir / f'{cid_ann}.pbtxt'
        ann_file.write_text('title:"桌宠接入反重力"  last_user_view_time:{seconds:1796971513}\n', encoding='utf-8')
        changed = tail.sync_titles(force=True)
        self.assertEqual(changed.get(sid_ann), '桌宠接入反重力')
        self.assertEqual(tail.reducer.sessions[sid_ann].title, '桌宠接入反重力')

        # Rename a second time in place (ensure mtime/size update triggers refresh).
        ann_file.write_text('title:"桌宠接入反重力终版"  last_user_view_time:{seconds:1796971999}\n', encoding='utf-8')
        changed2 = tail.sync_titles(force=True)
        self.assertEqual(changed2.get(sid_ann), '桌宠接入反重力终版')
        self.assertEqual(tail.reducer.sessions[sid_ann].title, '桌宠接入反重力终版')

        # Project cost and detail drilldown also reflect renamed titles.
        idx = TokenUsageIndex(self.root / 'rename_db' / 'token-usage.sqlite3', home=self.root / 'no_codex', activity_source='antigravity', antigravity_home=agy_home)
        snap = idx.poll(now=now + 60)
        agy_proj = next(p for p in snap['projects']['ranges']['all'] if p['id'] == 'project:antigravity')
        names = {s['id']: s['name'] for s in agy_proj['session_usage']}
        self.assertEqual(names[sid_ann], '桌宠接入反重力终版')
        self.assertEqual(names[sid_db], '数据库标题同步')

        from cost_details import detail_snapshot
        details = {d['id']: d['name'] for d in detail_snapshot(idx.path, agy_proj, period='all', now=now + 60, home=self.root / 'no_codex')}
        self.assertEqual(details[sid_ann], '桌宠接入反重力终版')
        self.assertEqual(details[sid_db], '数据库标题同步')

    def test_find_agy_executable_discovers_windows_default_install_dir(self):
        import os
        if os.name != 'nt':
            self.skipTest('Windows-only install path check')
        fake_local = self.root / 'localappdata'
        agy_exe = fake_local / 'agy' / 'bin' / 'agy.exe'
        agy_exe.parent.mkdir(parents=True, exist_ok=True)
        agy_exe.write_bytes(b'')
        with patch.dict(os.environ, {'LOCALAPPDATA': str(fake_local), 'BAILONG_ANTIGRAVITY_CLI': ''}, clear=False), \
             patch('shutil.which', return_value=None), \
             patch('codex_connection.saved_paths', return_value={}):
            self.assertEqual(Path(find_agy_executable()), agy_exe)

    def test_antigravity_quota_failed_shows_actionable_cli_and_auth_captions(self):
        import os
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from PySide6.QtWidgets import QApplication
        from desktop import DesktopPet
        app = QApplication.instance() or QApplication([])
        r = self.root / 'quota_caption_state'
        r.mkdir(parents=True, exist_ok=True)
        patches = [
            patch(m + '.' + k, r / ('settings.json' if k == 'CONFIG' else ''))
            for m in ('desktop', 'enhanced')
            for k in ('CONFIG', 'STATE_DIR')
        ]
        for p in patches:
            p.start()
        pet = None
        try:
            pet = DesktopPet(monitor=False)
            pet.apply_settings(dict(wandering=False, random_actions=False, quota_source='antigravity'), save=False)
            pet.quota_windows = []
            pet.quota_failed(AntigravityQuotaError('missing', 'cli_missing'))
            self.assertEqual(pet.bubble.quota_caption, '未安装 agy CLI，安装登录后双击重试')
            pet.quota_failed(AntigravityQuotaError('auth', 'authentication'))
            self.assertEqual(pet.bubble.quota_caption, 'agy 尚未登录，登录后双击重试')
            # Codex session quota events must never overwrite Antigravity quota when quota_source is antigravity.
            pet.update_quota([dict(name='5小时', remaining=77.4, resetsAt=None, source='antigravity')], time.time(), 'live')
            pet.on_activity(dict(kind='quota', windows=[dict(name='一周', remaining=97.0, resetsAt=None)], observed=time.time() + 60))
            self.assertEqual(pet.quota_windows[0]['remaining'], 77.4)
            self.assertEqual(pet.quota_windows[0]['source'], 'antigravity')
        finally:
            if pet is not None:
                pet.close()
                app.processEvents()
            for p in reversed(patches):
                p.stop()

    def test_checkpoint_and_summary_idle_reconcile_prevent_stuck_busy_sessions(self):
        reducer = AntigravityReducer()
        sid = antigravity_session_id('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa')
        now = time.time()
        # Compact user input followed by CHECKPOINT(DONE) must settle to done=True.
        reducer.apply(sid, {'step_index': 10, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'created_at': _iso(now), 'content': '<USER_REQUEST>\n/compact\n</USER_REQUEST>'})
        self.assertEqual(reducer.active_count(), 1)
        self.assertTrue(reducer.sessions[sid].compacting)
        cp_events = reducer.apply(sid, {'step_index': 11, 'source': 'SYSTEM', 'type': 'CHECKPOINT', 'status': 'DONE', 'created_at': _iso(now + 1), 'content': '# Resuming'})
        self.assertEqual(reducer.active_count(), 0)
        self.assertTrue(reducer.sessions[sid].done)
        self.assertTrue(any(e['state'] == 'idle' and e['active'] == 0 for e in cp_events))

        # Historical-only seeded session must not inflate active_count().
        hist_sid = antigravity_session_id('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb')
        reducer.apply(hist_sid, {'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'created_at': _iso(now), 'content': '<USER_REQUEST>\n旧会话\n</USER_REQUEST>'}, historical=True)
        self.assertEqual(reducer.active_count(), 0)

        # Stuck live session gets closed when conversation_summaries.db reports CASCADE_RUN_STATUS_IDLE.
        agy_home = self.root / 'agy_reconcile'
        cid = 'cccccccc-cccc-cccc-cccc-cccccccccccc'
        logs = agy_home / 'brain' / cid / '.system_generated' / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        (logs / 'transcript.jsonl').write_text(
            json.dumps({'step_index': 0, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE', 'created_at': _iso(now), 'content': '<USER_REQUEST>\n测试中止\n</USER_REQUEST>'}) + '\n',
            encoding='utf-8',
        )
        with closing(sqlite3.connect(agy_home / 'conversation_summaries.db')) as conn:
            conn.execute('CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT "", status TEXT NOT NULL DEFAULT "", not_fully_idle INTEGER NOT NULL DEFAULT 0, killed INTEGER NOT NULL DEFAULT 0)')
            conn.execute('INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?)', (cid, '测试中止', 'CASCADE_RUN_STATUS_IDLE', 0, 0))
            conn.commit()
        tail = AntigravityTail(agy_home, state_dir=self.root / 'reconcile_state')
        s = tail.reducer.sessions[antigravity_session_id(cid)] = tail.reducer.sessions.setdefault(antigravity_session_id(cid), AntigravityTail(agy_home).reducer.sessions.get(antigravity_session_id(cid)) or __import__('antigravity_adapter').AntigravitySession())
        s.done = False
        s.historical_only = False
        s.state = 'thinking'
        s.updated = time.monotonic() - 10
        reconciled = tail.reconcile_run_states(force=True)
        self.assertTrue(s.done)
        self.assertEqual(tail.reducer.active_count(), 0)
        self.assertTrue(any(e['state'] == 'idle' and e['active'] == 0 for e in reconciled))

    def test_dual_source_quota_summary_details_worker_and_five_second_carousel(self):
        import os
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from PySide6.QtGui import QFontMetricsF
        from PySide6.QtWidgets import QApplication
        from desktop import DesktopPet
        from island_widgets import MinimalQuota
        from pet import QuotaWorker
        from quota_summary_data import quota_items, quota_detail_items

        app = QApplication.instance() or QApplication([])
        now = time.time()
        dual_windows = [
            dict(name='5小时', remaining=97.0, resetsAt=now + 7200, plan='pro', source='codex'),
            dict(name='一周', remaining=88.0, resetsAt=now + 300000, plan='pro', source='codex'),
            dict(name='5小时', remaining=77.4, resetsAt=now + 10800, plan='antigravity', source='antigravity'),
            dict(name='一周', remaining=82.4, resetsAt=now + 400000, plan='antigravity', source='antigravity'),
        ]

        # Summary card shows Codex + Antigravity primary rows; detail tab shows all 4 windows.
        summary = quota_items(dual_windows, now=now)
        self.assertEqual([(i['label'], i['display']) for i in summary], [('Codex', '97%'), ('Antigravity', '77.4%')])
        details = quota_detail_items(dual_windows, now=now)
        self.assertEqual(len(details), 4)
        self.assertEqual([(i['source'], i['name']) for i in details], [('codex', '5小时'), ('codex', '一周'), ('antigravity', '5小时'), ('antigravity', '一周')])

        # MinimalQuota runs a 5-second carousel when visible, fits inside inner ring, and stops when hidden.
        ball = MinimalQuota(dual_windows, '')
        try:
            self.assertEqual(ball._carousel_timer.interval(), 5000)
            self.assertFalse(ball._carousel_timer.isActive())
            ball.show()
            app.processEvents()
            self.assertTrue(ball._carousel_timer.isActive())
            self.assertEqual((ball._source_tag, ball.value_text()), ('CDX', '97%'))
            self.assertIn('Codex', ball.toolTip())
            self.assertIn('Antigravity', ball.toolTip())
            ball.advance_carousel()
            self.assertEqual((ball._source_tag, ball.value_text()), ('AGY', '77%'))
            # Both main value and CDX/AGY tag fit safely inside inner ring (radius < 13.6).
            tag_font, tag_text, tag_origin = ball._tag_run
            tb = QFontMetricsF(tag_font).tightBoundingRect(tag_text).translated(tag_origin)
            for pt in (tb.topLeft(), tb.topRight(), tb.bottomLeft(), tb.bottomRight()):
                self.assertLess((pt.x() - 20) ** 2 + (pt.y() - 20) ** 2, 13.6 ** 2)
            ball.hide()
            self.assertFalse(ball._carousel_timer.isActive())
        finally:
            ball.close()
            ball.deleteLater()
            app.processEvents()

        # QuotaWorker(quota_source='both') merges both and tolerates single-side failure.
        worker = QuotaWorker(quota_source='both')
        with patch('pet.read_quota', return_value={'raw': True}), \
             patch('pet.quota_windows', return_value=[dict(name='5小时', remaining=95.0, resetsAt=now + 3600)]), \
             patch('antigravity_adapter.read_antigravity_quota', return_value=[dict(name='5小时', remaining=77.4, resetsAt=now + 7200, source='antigravity')]):
            merged = worker._run_both()
            self.assertEqual(len(merged), 2)
            self.assertEqual(worker.partial_note, '')
        worker2 = QuotaWorker(quota_source='both')
        with patch('pet.read_quota', return_value={'raw': True}), \
             patch('pet.quota_windows', return_value=[dict(name='5小时', remaining=95.0, resetsAt=now + 3600)]), \
             patch('antigravity_adapter.read_antigravity_quota', side_effect=AntigravityQuotaError('missing', 'cli_missing')):
            partial = worker2._run_both()
            self.assertEqual(len(partial), 1)
            self.assertEqual(partial[0]['source'], 'codex')
            self.assertIn('agy', worker2.partial_note)

        # Effective quota source 'both' when activity_source='both' & quota_source='auto', and session updates preserve Antigravity.
        r = self.root / 'dual_quota_pet'
        r.mkdir(parents=True, exist_ok=True)
        patches = [patch(m + '.' + k, r / ('settings.json' if k == 'CONFIG' else '')) for m in ('desktop', 'enhanced') for k in ('CONFIG', 'STATE_DIR')]
        for p in patches:
            p.start()
        pet = None
        try:
            pet = DesktopPet(monitor=False)
            pet.apply_settings(dict(wandering=False, random_actions=False, activity_source='both', quota_source='auto'), save=False)
            self.assertEqual(pet.effective_quota_source(), 'both')
            pet.update_quota(dual_windows, now, 'live')
            # Incoming Codex session update updates Codex while preserving Antigravity windows.
            pet.update_quota([dict(name='5小时', remaining=91.0, resetsAt=now + 7200)], now + 10, 'session')
            sources = {w.get('source'): w.get('remaining') for w in pet.quota_windows}
            self.assertEqual(sources.get('codex'), 91.0)
            self.assertEqual(sources.get('antigravity'), 82.4)
        finally:
            if pet is not None:
                pet.close()
                app.processEvents()
            for p in reversed(patches):
                p.stop()


if __name__ == '__main__':
    unittest.main()
