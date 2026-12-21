"""Targeted unit and Qt integration tests for fun desktop interactions."""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ['BAILONG_ISOLATED'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt
from PySide6.QtWidgets import QApplication

import desktop_core
from desktop_services import all_items
from pet_interactions import (
    HeadPatTracker,
    InteractionLock,
    WindowQuipEngine,
    classify_desktop_entry,
    classify_process_name,
    file_peek_line,
    game_hide_pose,
    head_zone,
    is_ignored_desktop_entry,
    manifest_slot_items,
    resolve_interaction_action,
)


def settle(ms=20):
    app = QApplication.instance()
    if app is None:
        return
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.004)


class PureInteractionLogicTests(unittest.TestCase):
    def test_dedicated_slot_resolution_and_graceful_fallback(self):
        base_manifest = {
            'character': '北美大豆包',
            'idle': {'id': 'idle', 'name': '待机观望', 'file': 'idle.webp'},
            'turnAnimations': [{'id': 'turn01', 'name': '猫转身', 'file': 'turn.webp'}],
            'variants': [
                {'id': 'work01', 'name': '蹭脸', 'file': 'rub.webp'},
                {'id': 'work05', 'name': '炸毛', 'file': 'fluff.webp'},
            ],
        }
        item, dedicated = resolve_interaction_action(base_manifest, 'pet_happy', choose=lambda seq: seq[0])
        self.assertFalse(dedicated)
        self.assertEqual(item['name'], '蹭脸')

        item, dedicated = resolve_interaction_action(base_manifest, 'pet_tease', choose=lambda seq: seq[0])
        self.assertFalse(dedicated)
        self.assertEqual(item['name'], '炸毛')

        item, dedicated = resolve_interaction_action(base_manifest, 'peek', choose=lambda seq: seq[0])
        self.assertFalse(dedicated)
        self.assertIn(item['id'], ('idle', 'turn01'))

        # Once a dedicated Veo peekAnimation is added, it takes priority and is registered by all_items().
        with_dedicated = dict(base_manifest)
        with_dedicated['peekAnimation'] = {'id': 'peek01', 'name': '贴边偷看', 'file': 'peek.webp', 'peekSide': 'right'}
        with_dedicated['inspectAnimation'] = {'id': 'inspect01', 'name': '凑近偷看文件', 'file': 'inspect.webp'}
        item, dedicated = resolve_interaction_action(with_dedicated, 'peek', choose=lambda seq: seq[0])
        self.assertTrue(dedicated)
        self.assertEqual(item['id'], 'peek01')
        self.assertEqual(len(manifest_slot_items(with_dedicated, 'peek')), 1)
        all_ids = {entry['id'] for entry in all_items(with_dedicated)}
        self.assertIn('peek01', all_ids)
        self.assertIn('inspect01', all_ids)

    def test_priority_lock_arbitration_and_expiry(self):
        lock = InteractionLock()
        self.assertTrue(lock.acquire('file_peek', 3.0, now=10.0))
        self.assertFalse(lock.acquire('window_quip', 2.0, now=11.0))
        self.assertTrue(lock.acquire('pet_head', 3.0, now=11.5))
        self.assertEqual(lock.active_owner(12.0), 'pet_head')
        self.assertEqual(lock.active_owner(15.0), 'idle')
        self.assertTrue(lock.acquire('window_quip', 2.0, now=15.0))

    def test_head_pat_ignores_pass_through_and_triggers_rub_and_tease(self):
        tracker = HeadPatTracker(cooldown=4.0, window=1.4, streak_window=20.0)
        zone = head_zone(QRectF(50, 40, 120, 180))
        self.assertFalse(zone.isEmpty())

        # Single straight pass across the head should NOT trigger.
        t = 10.0
        for x in (65, 80, 95, 110, 125, 140):
            self.assertIsNone(tracker.observe(x, zone.center().y(), t, zone))
            t += 0.04

        # Back-and-forth horizontal rubbing triggers 'happy', respects cooldown, and 3rd streak triggers 'tease'.
        def rub(start_t):
            res = None
            pts = (80, 105, 130, 105, 80, 105, 130)
            cur = start_t
            for x in pts:
                out = tracker.observe(x, zone.center().y(), cur, zone)
                if out is not None:
                    res = out
                cur += 0.05
            return res

        self.assertEqual(rub(12.0), 'happy')
        # Within cooldown: suppressed.
        self.assertIsNone(rub(13.0))
        # Second rub after cooldown: still happy.
        self.assertEqual(rub(16.5), 'happy')
        # Third rub within streak window: tease easter egg.
        self.assertEqual(rub(21.0), 'tease')

    def test_window_quip_classification_and_rate_limit(self):
        self.assertEqual(classify_process_name(r'C:\Program Files\Microsoft VS Code\Code.exe'), 'code')
        self.assertEqual(classify_process_name('steam.exe'), 'game')
        self.assertIsNone(classify_process_name('unknown_app.exe'))

        engine = WindowQuipEngine(cooldown=120.0, probability=1.0)
        # First observation starts dwell timer.
        self.assertIsNone(engine.observe('code.exe', now=10.0, rand=lambda: 0.0))
        # After >=3s dwell, emits a quip.
        out = engine.observe('code.exe', now=13.5, rand=lambda: 0.0)
        self.assertIsNotNone(out)
        self.assertEqual(out[0], 'code')
        # Switching immediately within cooldown suppresses quip.
        self.assertIsNone(engine.observe('chrome.exe', now=20.0, rand=lambda: 0.0))
        self.assertIsNone(engine.observe('chrome.exe', now=24.0, rand=lambda: 0.0))
        # Switching after cooldown emits again.
        self.assertIsNone(engine.observe('steam.exe', now=140.0, rand=lambda: 0.0))
        out2 = engine.observe('steam.exe', now=144.0, rand=lambda: 0.0)
        self.assertIsNotNone(out2)
        self.assertEqual(out2[0], 'game')

    def test_desktop_file_filter_and_quip_formatting(self):
        self.assertTrue(is_ignored_desktop_entry('desktop.ini'))
        self.assertTrue(is_ignored_desktop_entry('foo.crdownload'))
        self.assertTrue(is_ignored_desktop_entry('~$report.docx'))
        self.assertFalse(is_ignored_desktop_entry('screenshot.png'))

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / 'capture.png'
            img.write_bytes(b'123')
            z = Path(tmp) / 'pack.zip'
            z.write_bytes(b'123')
            f3 = Path(tmp) / 'note.md'
            f3.write_text('hi', encoding='utf-8')
            self.assertEqual(classify_desktop_entry(img), 'image')
            self.assertIn('capture.png', file_peek_line([img]))
            batch = file_peek_line([img, z, f3])
            self.assertIn('3', batch)

    def test_upgrade_defaults_preserve_existing_values(self):
        old_raw = {'scale': 1.25, 'theme': 'gemini', 'wandering': False}
        norm = desktop_core.normalized(old_raw)
        self.assertEqual(norm['scale'], 1.25)
        self.assertEqual(norm['theme'], 'gemini')
        self.assertFalse(norm['wandering'])
        for key in ('fun_interactions', 'pet_head_pat', 'pet_window_quip', 'pet_file_peek'):
            self.assertTrue(norm[key])

        explicit_off = desktop_core.normalized({'fun_interactions': False, 'pet_file_peek': False})
        self.assertFalse(explicit_off['fun_interactions'])
        self.assertFalse(explicit_off['pet_file_peek'])
        self.assertTrue(explicit_off['pet_head_pat'])

    def test_game_hide_pose_dedicated_vs_fallback(self):
        canvas = QRectF(0, 0, 256, 256)
        t_fallback = game_hide_pose(canvas, 'right', 0.6, dedicated=False)
        t_dedicated = game_hide_pose(canvas, 'right', 0.6, dedicated=True)
        # Fallback rotates (non-zero m12), dedicated translates horizontally without rotation.
        self.assertNotAlmostEqual(t_fallback.m12(), 0.0, places=3)
        self.assertAlmostEqual(t_dedicated.m12(), 0.0, places=5)
        self.assertGreater(t_dedicated.dx(), 0.0)


class DesktopPetInteractionIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.state_dir = root / 'state'
        cls.state_dir.mkdir(parents=True, exist_ok=True)

        import enhanced
        import desktop
        cls._orig_state = enhanced.STATE_DIR
        cls._orig_cfg = enhanced.CONFIG
        cls._orig_d_state = desktop.STATE_DIR
        cls._orig_d_cfg = desktop.CONFIG
        enhanced.STATE_DIR = cls.state_dir
        enhanced.CONFIG = cls.state_dir / 'settings.json'
        desktop.STATE_DIR = cls.state_dir
        desktop.CONFIG = cls.state_dir / 'settings.json'

        # Create a minimal synthetic character package so tests never depend on built-in white dragon assets.
        from PIL import Image
        char_dir = cls.state_dir / 'characters' / 'test_pet'
        char_dir.mkdir(parents=True, exist_ok=True)
        for fname in ('idle.webp', 'rub.webp', 'peek.webp', 'inspect.webp'):
            im = Image.new('RGBA', (64, 64), (0, 0, 0, 0))
            for y in range(10, 58):
                for x in range(16, 48):
                    im.putpixel((x, y), (120, 140, 220, 255))
            im.save(char_dir / fname, format='WEBP')
        manifest = {
            'character': '测试豆包',
            'idle': {'id': 'idle', 'name': '待机观望', 'file': 'idle.webp', 'durationMs': 1200},
            'variants': [{'id': 'rub', 'name': '蹭脸', 'file': 'rub.webp', 'durationMs': 1200}],
            'peekAnimation': {'id': 'peek', 'name': '贴边偷看', 'file': 'peek.webp', 'durationMs': 1200, 'peekSide': 'right'},
            'inspectAnimation': {'id': 'inspect', 'name': '偷看文件', 'file': 'inspect.webp', 'durationMs': 1200},
        }
        import json
        (char_dir / '素材清单.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        (cls.state_dir / 'settings.json').write_text(
            json.dumps({'character': 'test_pet', 'character_visible': True, 'bubble': True}, ensure_ascii=False),
            encoding='utf-8',
        )

        cls.pet = desktop.DesktopPet(monitor=False)
        cls.pet.show()
        settle(40)

    @classmethod
    def tearDownClass(cls):
        cls.pet.close()
        settle(20)
        import enhanced
        import desktop
        enhanced.STATE_DIR = cls._orig_state
        enhanced.CONFIG = cls._orig_cfg
        desktop.STATE_DIR = cls._orig_d_state
        desktop.CONFIG = cls._orig_d_cfg
        cls.tmp.cleanup()

    def setUp(self):
        p = self.pet
        if p.interactions.game_hide.active:
            p.interactions.game_hide.exit(restore_pos=True, announce=False)
        p.apply_settings(dict(
            character_visible=True,
            bubble=True,
            mouse_through=False,
            fun_interactions=True,
            pet_head_pat=True,
            pet_window_quip=True,
            pet_file_peek=True,
            no_move=False,
        ), save=False)
        p._desktop_hidden = False
        p._fullscreen_yielded = False
        p.apply_surface_visibility()
        settle(20)

    def test_game_hide_lifecycle_pass_through_dedicated_mirror_and_recover(self):
        p = self.pet
        gh = p.interactions.game_hide
        original_pos = QPoint(p.pos())

        self.assertTrue(gh.enter())
        settle(20)
        self.assertTrue(gh.active)
        self.assertEqual(gh.phase, 'hiding')
        # Temporary pass-through active, but saved setting remains False!
        self.assertTrue(gh.should_pass_through())
        self.assertFalse(p.settings['mouse_through'])
        self.assertFalse(p.alpha_hit(p.width() // 2, p.height() // 2))
        # Attached panel (including minimal floating quota ball) stays hidden even after quota/status redraws.
        self.assertTrue(p.settings['bubble'])
        self.assertFalse(p.card_surface_visible())
        self.assertFalse(p.bubble.isVisible())
        prev_mode = p.bubble.bubble_mode
        p.bubble.bubble_mode = 'minimal'
        p.bubble.redraw()
        settle(15)
        self.assertFalse(p.bubble.isVisible())
        p.bubble.bubble_mode = prev_mode
        p.bubble.redraw()
        settle(15)
        self.assertFalse(p.bubble.isVisible())

        # Trigger peek -> dedicated peekAnimation plays and mirrors cleanly when docked on left edge.
        gh.side = 'left'
        gh.start_peek(line=False)
        settle(20)
        self.assertEqual(gh.phase, 'peeking')
        self.assertTrue(gh.dedicated_peek)
        self.assertEqual(p.current['id'], 'peek')
        self.assertTrue(p.is_mirrored())

        # Startled retreat returns to hiding state.
        gh.retreat_to_hide(startled=True)
        self.assertEqual(gh.phase, 'startled')

        # Summon ready disables pass-through so user can click "揪出来" or drag pet out.
        gh.side = 'right'
        gh.enter_summon_ready()
        settle(20)
        self.assertEqual(gh.phase, 'summon_ready')
        self.assertFalse(gh.should_pass_through())
        self.assertTrue(gh.summon.isVisible())
        vis_anchor = gh._visible_anchor(target_amount=0.0)
        gap_to_face = vis_anchor.left() - gh.summon.frameGeometry().right()
        self.assertLessEqual(abs(gap_to_face - 10), 6)

        # Active Codex/Antigravity task hint stays hidden during game hide and restores on exit.
        from hover_hints import CodexTaskHint
        if p._task_hint is None:
            p._task_hint = CodexTaskHint(p)
        p._task_hint.message = ('Antigravity 正在工作', '正在分析任务')
        p._task_hint.follow()
        self.assertFalse(p._task_hint.isVisible())

        # Fullscreen yield stops timers and hides glow/summon cleanly (zero idle burn).
        p.set_fullscreen_yield(True)
        self.assertFalse(gh.cursor_timer.isActive())
        self.assertFalse(gh.peek_timer.isActive())
        self.assertFalse(gh.glow.isVisible())
        self.assertFalse(gh.summon.isVisible())
        p.set_fullscreen_yield(False)

        # Tray recover cleanly exits game mode and restores saved position + panel + task hint.
        p.recover()
        settle(30)
        self.assertFalse(gh.active)
        self.assertEqual(gh.phase, 'off')
        self.assertFalse(p.settings['mouse_through'])
        self.assertTrue(p.bubble.isVisible())
        self.assertLessEqual((p.pos() - original_pos).manhattanLength(), 8)
        self.assertTrue(p._task_hint.isVisible())

        # When Codex/Antigravity task hint is visible, an interaction hint never overlaps it.
        p.interactions.hint.show_line('呼呼…再摸两下也可以哦', 3000)
        if p.interactions.hint.isVisible():
            self.assertFalse(p.interactions.hint.frameGeometry().intersects(p._task_hint.frameGeometry()))
        p._task_hint.message = None
        p._task_hint.follow()

    def test_head_pat_and_read_only_file_peek_on_live_pet(self):
        p = self.pet
        self.assertTrue(p.hasMouseTracking())
        self.assertTrue(p.interactions.trigger_head_pat('happy'))
        self.assertEqual(p.current['id'], 'rub')
        self.assertTrue(p.interactions.hint.isVisible())

        # Read-only desktop file watch in an isolated temp folder.
        with tempfile.TemporaryDirectory() as desk:
            desk_path = Path(desk)
            p.interactions._stop_file_watch()
            p.interactions._desktop_dir = desk_path
            p.interactions._start_file_watch()
            p.interactions._last_file_peek_at = -999.0
            p.interactions.lock.release()

            sample = desk_path / 'demo_shot.png'
            sample.write_bytes(b'png')
            p.interactions._on_desktop_changed(str(desk_path))
            self.assertEqual(len(p.interactions._pending_new_files), 1)

            # Force flush with fallback (icon_physical_pos=None) -> plays inspectAnimation + shows hint.
            p.interactions._apply_file_peek([sample], None)
            self.assertEqual(p.current['id'], 'inspect')
            self.assertIn('demo_shot.png', p.interactions.hint._text)

            # Even when autonomous wandering is disabled (but position is not locked),
            # receiving a valid icon position walks over to inspect and schedules return walk.
            p.apply_settings(dict(wandering=False, no_move=False), save=False)
            p.interactions.lock.release()
            p.move(600, 400)
            origin = QPoint(p.pos())
            p.interactions._apply_file_peek([sample], (100, 120))
            self.assertTrue(p.walking)
            self.assertTrue(p.interactions.is_inspect_walk_active())
            # Silhouette target must sit beside the icon rather than overlapping its center.
            tx, ty, _ = p.walk_target
            bounds = p.edge_dock.frame_bounds(QRectF(p.rect()))
            if p.interactions._inspect_arrival_pending[1] == -1:
                vis_left = tx + (p.width() - bounds.right())
                self.assertGreaterEqual(vis_left, 100 + 72)
            p.stop_walk(land=False)
            self.assertTrue(p.interactions.on_walk_finished())
            self.assertEqual(p.current['id'], 'inspect')
            # Long quip wraps cleanly with generous padding instead of clipping single-line at 34px.
            p.interactions.hint.show_line('新建了「新建文件夹」，是要开始收拾桌面了吗？', 3000)
            bw, bh = p.interactions.hint.hint_size()
            self.assertGreater(bh, 44)
            self.assertLessEqual(bw, 268)
            self.assertEqual(p.interactions._return_target, origin)
            self.assertTrue(p.interactions._return_timer.isActive())
            p.interactions.on_user_interrupt()
            self.assertFalse(p.interactions._return_timer.isActive())

            # Turning off fun_interactions detaches watcher and stops window timer immediately.
            p.apply_settings(dict(fun_interactions=False), save=False)
            self.assertFalse(p.interactions._window_timer.isActive())
            self.assertEqual(p.interactions._watcher.directories() if p.interactions._watcher else [], [])
            self.assertFalse(p.hasMouseTracking())

    def test_staged_file_peek_discover_approach_inspect_reaction_and_return(self):
        p = self.pet
        # Equip optional staged slots (discover -> approach run/sneak -> inspect -> reaction -> return)
        p.manifest['discoverAnimation'] = dict(p.manifest['idle'], id='发现有文件', name='发现有文件', durationMs=2000)
        p.manifest['inspectMoveAnimations'] = [
            dict(p.manifest['idle'], id='普通小跑-桌面靠近循环', name='普通小跑-桌面靠近循环', durationMs=714),
            dict(p.manifest['idle'], id='蹑手蹑脚走路-桌面靠近循环', name='蹑手蹑脚走路-桌面靠近循环', durationMs=1386),
        ]
        p.manifest['inspectReactionAnimation'] = dict(p.manifest['idle'], id='一脸嫌弃', name='一脸嫌弃', durationMs=2200)
        p.apply_settings(dict(wandering=False, no_move=False, fun_interactions=True, pet_file_peek=True), save=False)
        p.interactions.lock.release()
        p.interactions._reaction_chance = 1.0
        p.move(620, 420)
        origin = QPoint(p.pos())

        with tempfile.TemporaryDirectory() as desk:
            sample = Path(desk) / 'demo_note.txt'
            sample.write_text('hi', encoding='utf-8')

            # Stage 1: discover in place before walking
            p.interactions._apply_file_peek([sample], (100, 120))
            self.assertEqual(p.current['id'], '发现有文件')
            self.assertFalse(p.walking)
            self.assertTrue(p.interactions._discover_timer.isActive())
            self.assertTrue(p.interactions.is_inspect_walk_active())
            self.assertFalse(p.autonomous_boundary(time.monotonic() + 999.0))

            # Stage 2: preferred approach move starts when discover completes
            p.interactions._discover_timer.stop()
            p.interactions._begin_pending_inspect_walk()
            self.assertTrue(p.walking)
            self.assertIn(p.current['id'], ('普通小跑-桌面靠近循环', '蹑手蹑脚走路-桌面靠近循环'))

            # Stage 3: arrival plays inspectAnimation and schedules reaction
            p.stop_walk(land=False)
            self.assertTrue(p.interactions.on_walk_finished())
            self.assertEqual(p.current['id'], 'inspect')
            # Verify nativeFacing='left' does not flip when facing left (-1) and flips when facing right (+1).
            p.current = dict(p.current, nativeFacing='left')
            p.walk_direction = -1
            self.assertFalse(p.is_mirrored())
            p.walk_direction = 1
            self.assertTrue(p.is_mirrored())
            self.assertTrue(p.interactions._reaction_timer.isActive())
            self.assertFalse(p.interactions._return_timer.isActive())

            # Stage 4: optional disdain reaction plays and schedules return walk
            p.interactions._reaction_timer.stop()
            p.interactions._run_inspect_reaction()
            self.assertEqual(p.current['id'], '一脸嫌弃')
            self.assertEqual(p.interactions._return_target, origin)
            self.assertTrue(p.interactions._return_timer.isActive())

            # Stage 5: return walk uses preferred approach move and releases cleanly
            p.interactions._return_timer.stop()
            p.interactions._start_return_walk()
            self.assertTrue(p.walking)
            self.assertIn(p.current['id'], ('普通小跑-桌面靠近循环', '蹑手蹑脚走路-桌面靠近循环'))
            self.assertTrue(p.interactions._inspect_returning)
            p.stop_walk(land=True)
            self.assertTrue(p.interactions.on_walk_finished())
            self.assertFalse(p.interactions.is_inspect_walk_active())

            # User interrupt cancels staged timers cleanly
            p.interactions._apply_file_peek([sample], (100, 120))
            self.assertTrue(p.interactions._discover_timer.isActive())
            p.interactions.on_user_interrupt()
            self.assertFalse(p.interactions._discover_timer.isActive())
            self.assertFalse(p.interactions.is_inspect_walk_active())

    def test_settings_dialog_fun_interaction_switches_and_child_enable_state(self):
        p = self.pet
        from desktop_settings import SettingsDialog
        dlg = SettingsDialog(p, embedded=False, lazy=False)
        try:
            for key in ('fun_interactions', 'pet_head_pat', 'pet_window_quip', 'pet_file_peek'):
                self.assertIn(key, dlg.fields)
                self.assertTrue(dlg.fields[key].isChecked())
                self.assertTrue(dlg.fields[key].isEnabled())
            dlg.fields['fun_interactions'].setChecked(False)
            settle(15)
            for key in ('pet_head_pat', 'pet_window_quip', 'pet_file_peek'):
                self.assertFalse(dlg.fields[key].isEnabled())
            dlg.fields['fun_interactions'].setChecked(True)
            settle(15)
            for key in ('pet_head_pat', 'pet_window_quip', 'pet_file_peek'):
                self.assertTrue(dlg.fields[key].isEnabled())
        finally:
            dlg.close()
            dlg.deleteLater()


if __name__ == '__main__':
    unittest.main()
