import os,tempfile,unittest,io,json,urllib.error,time
from pathlib import Path
from unittest.mock import patch
os.environ['QT_QPA_PLATFORM']='offscreen'
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt,QPoint,QPointF,QEvent
from PySide6.QtGui import QMouseEvent
from desktop import DesktopPet
from codex_startup import ExitGate
from app_updates import check_release,API,REPOSITORY,release_without_api,UpdateError
APP=QApplication.instance() or QApplication([])
class Changes(unittest.TestCase):
 def test_codex_task_hint_works_with_status_panel_hidden_and_returns_to_remaining_task(self):
  from enhanced_core import ActivityReducer,Session
  p=self.pet;p.show();p.apply_settings(dict(bubble=False,commentary=True,sound=False,status_actions=False),save=False)
  reducer=ActivityReducer()
  reducer.sessions['first-task']=Session(turn='first',state='working',done=False,title='检查部署',display='正在读取文件')
  reducer.sessions['second-task']=Session(turn='second',state='working',done=False,title='修正边距',display='正在编辑文件')
  for sid,turn in (('first-task','first'),('second-task','second')):
   for event in reducer.set_runtime(sid,True,turn):p.on_activity(event)
  hint=p._task_hint
  self.assertTrue(hint.isVisible());self.assertFalse(p.bubble.isVisible())
  self.assertEqual((hint.title,hint.subtitle),('Codex 正在工作','修正边距\n正在编辑文件'))
  with patch.object(p,'notify') as notify,patch.object(p._completion_quota_refresh,'request'):
   events=reducer.apply('second-task',dict(type='event_msg',payload=dict(type='task_complete',turn_id='second')))
   self.assertEqual([e['kind'] for e in events],['complete','status'])
   for event in events:p.on_activity(event)
   p.on_activity(events[0]);notify.assert_called_once()
  self.assertEqual((hint.title,hint.subtitle),('Codex 任务已完成','修正边距'))
  hint.clear_completion();self.assertEqual(hint.subtitle,'检查部署\n正在读取文件')
  p.toggle_pet();self.assertFalse(hint.isVisible())
  p.toggle_pet();self.assertTrue(hint.isVisible())
  p.apply_settings(dict(commentary=False),save=False);self.assertEqual(hint.subtitle,'检查部署')
  p.open_settings();dialog=p.settings_dialog
  dialog.fields['task_hint_visible'].setChecked(False);dialog.apply()
  self.assertFalse(hint.isVisible());self.assertFalse(hint.expiry.isActive())
  saved=json.loads((Path(self.tmp.name)/'settings.json').read_text(encoding='utf-8'))
  self.assertFalse(saved['task_hint_visible'])
  with patch.object(p,'notify') as notify,patch.object(p._completion_quota_refresh,'request'):
   for event in reducer.terminate('first-task','completed','first'):p.on_activity(event)
   notify.assert_called_once()
  self.assertFalse(hint.isVisible())

 def test_codex_task_hint_avoids_the_sprite_at_edges_and_follows_the_tilt(self):
  from PySide6.QtCore import QRectF
  from PySide6.QtGui import QImage,QPainter
  p=self.pet;p.show();p.apply_settings(dict(bubble=False,commentary=True,sound=False,status_actions=False),save=False)
  image=QImage(256,256,QImage.Format.Format_ARGB32);image.fill(Qt.GlobalColor.transparent)
  painter=QPainter(image);painter.fillRect(80,80,96,120,Qt.GlobalColor.white);painter.end()
  p.current=dict(id='hint-position');p._hit_image=image;p._materials_missing=False
  p.press_feedback=0.;p.walk_direction=1
  p.on_activity(dict(kind='status',session='hint-position',turn='active',state='working',active=1,title='检查气泡'))
  area=p.screen().availableGeometry();canvas=QRectF(p.rect());scale=p.width()/256
  silhouette=QRectF(80*scale,80*scale,96*scale,120*scale)
  top=QPoint(area.center().x()-p.width()//2,area.top())
  bottom_right=QPoint(area.right()-p.width()+1,area.bottom()-p.height()+1)
  hint=p._task_hint
  for pos,side,amount in ((top,None,0.),(bottom_right,None,0.),(bottom_right,'right',.6),(bottom_right,'right',1.)):
   p.move(pos);p.edge_dock.side=side;p.edge_dock._advance(amount)
   anchor=p.frame_transform(canvas).mapRect(silhouette).intersected(canvas).toAlignedRect().translated(p.pos())
   frame=hint.geometry();self.assertTrue(hint.isVisible());self.assertTrue(area.contains(frame))
   self.assertFalse(frame.intersects(anchor))
   distance=max(0,anchor.left()-frame.right()-1,frame.left()-anchor.right()-1,
                anchor.top()-frame.bottom()-1,frame.top()-anchor.bottom()-1)
   self.assertLessEqual(distance,12)
  p.edge_dock.side=None;p.edge_dock._advance(0.)
  p.setFixedSize(p.width(),area.height());p.move(area.center().x()-p.width()//2,area.top())
  image.fill(Qt.GlobalColor.white);p._hit_image=image;p.current=dict(id='tall-hint-position')
  hint.follow();self.assertTrue(hint.motion_side)
  body,outline=hint.outline();self.assertGreater(outline.boundingRect().width(),body.width())

 def test_attached_minimal_quota_ball_anchors_to_character_lower_side_without_blocking_task_hint(self):
  from PySide6.QtCore import QRectF
  from PySide6.QtGui import QImage,QPainter
  p=self.pet;p.tick.stop();p.show();p.apply_settings(dict(bubble=True,bubble_mode='minimal',panel_detached=False,commentary=True,sound=False,status_actions=False),save=False)
  p.bubble.size_transition.complete();p.bubble.size_transition.release_landing();APP.processEvents()
  image=QImage(256,256,QImage.Format.Format_ARGB32);image.fill(Qt.GlobalColor.transparent)
  painter=QPainter(image);painter.fillRect(76,56,104,172,Qt.GlobalColor.white);painter.end()
  p.current=dict(id='minimal-side-anchor');p._hit_image=image;p._materials_missing=False
  p.press_feedback=0.;p.walk_direction=1;p.edge_dock._standing_bounds=None
  p.on_activity(dict(kind='status',source='antigravity',session='antigravity:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',turn='t1',state='working',active=1,title='桌宠接入反重力',display='正在运行命令'))
  area=p.screen().availableGeometry();canvas=QRectF(p.rect());scale=p.width()/256
  center_pos=QPoint(area.center().x()-p.width()//2,area.center().y()-p.height()//2)
  p.move(center_pos);p.position_bubble();APP.processEvents()
  body=p.edge_dock.standing_bounds(canvas).translated(p.edge_dock.standing_offset(canvas)).intersected(canvas).toAlignedRect().translated(p.pos())
  ball=p.bubble.geometry();hint=p._task_hint.geometry()
  self.assertTrue(p.bubble.is_minimal());self.assertTrue(p._task_hint.isVisible())
  self.assertGreater(ball.left(),body.right())
  self.assertLessEqual(abs(ball.bottom()-body.bottom()),1)
  self.assertFalse(ball.intersects(body));self.assertFalse(ball.intersects(hint))
  self.assertLess(hint.bottom(),body.top())
  # Near right edge, minimal quota ball flips cleanly to lower-left of the character.
  p.move(area.right()-p.width()+1,center_pos.y());p.position_bubble();APP.processEvents()
  body_r=p.edge_dock.standing_bounds(canvas).translated(p.edge_dock.standing_offset(canvas)).intersected(canvas).toAlignedRect().translated(p.pos())
  ball_r=p.bubble.geometry();hint_r=p._task_hint.geometry()
  self.assertTrue(area.contains(ball_r));self.assertLess(ball_r.right(),body_r.left())
  self.assertLessEqual(abs(ball_r.bottom()-body_r.bottom()),1)
  self.assertFalse(ball_r.intersects(body_r));self.assertFalse(ball_r.intersects(hint_r))

 def test_nomirror_prevents_horizontal_flip_on_speech_bubble_clips_while_allowing_walk(self):
  from PySide6.QtCore import QRectF
  from PySide6.QtGui import QImage,QPainter
  p=self.pet;p.show();p.press_feedback=0.;p.walk_direction=-1;p._materials_missing=False
  image=QImage(256,256,QImage.Format.Format_ARGB32);image.fill(Qt.GlobalColor.transparent)
  painter=QPainter(image);painter.fillRect(20,80,40,80,Qt.GlobalColor.white);painter.end()
  p._hit_image=image;canvas=QRectF(p.rect())
  # Normal action without noMirror mirrors when facing left.
  p.manifest=dict(p.manifest,noMirror=False);p.current=dict(id='normal');p.mode='variant'
  self.assertTrue(p.is_mirrored());self.assertLess(p.frame_transform(canvas).m11(),0)
  # Item-level noMirror disables horizontal flip even when facing left.
  p.current=dict(id='speech',noMirror=True);p.mode='variant'
  self.assertFalse(p.is_mirrored());self.assertGreater(p.frame_transform(canvas).m11(),0)
  # Hit-testing stays aligned with unmirrored drawing (left rect at x=20..60).
  sx=int(round(40*p.width()/256));sy=int(round(120*p.height()/256))
  self.assertTrue(p.alpha_hit(sx,sy));self.assertFalse(p.alpha_hit(p.width()-sx,sy))
  # Character-level noMirror disables flip for idle/variant, but still allows normal walk clips to mirror.
  p.manifest=dict(p.manifest,noMirror=True);p.current=dict(id='plain');p.mode='variant'
  self.assertFalse(p.is_mirrored())
  p.mode='walk';self.assertTrue(p.is_mirrored())
  p.walk_direction=1

 def test_minimal_orb_and_task_hint_avoid_mid_action_expansion_and_return_on_idle(self):
  from PySide6.QtCore import QRectF
  from PySide6.QtGui import QImage,QPainter
  from PIL import Image,ImageDraw
  p=self.pet;p.tick.stop();p.show();p.apply_settings(dict(bubble=True,bubble_mode='minimal',panel_detached=False,commentary=True,sound=False,status_actions=False),save=False)
  p.bubble.size_transition.complete();p.bubble.size_transition.release_landing();APP.processEvents()
  # Build a real 3-frame animated WebP whose frame 0 is narrow/short and frame 1 expands right & up.
  clip=Path(self.tmp.name)/'expand_action.webp'
  f0=Image.new('RGBA',(256,256),(0,0,0,0));ImageDraw.Draw(f0).rectangle([96,104,160,216],fill=(255,255,255,255))
  f1=Image.new('RGBA',(256,256),(0,0,0,0));ImageDraw.Draw(f1).rectangle([80,24,232,224],fill=(255,255,255,255))
  f0.save(clip,save_all=True,append_images=[f1,f0],duration=100,loop=0)
  idle_img=QImage(256,256,QImage.Format.Format_ARGB32);idle_img.fill(Qt.GlobalColor.transparent)
  painter=QPainter(idle_img);painter.fillRect(96,104,64,112,Qt.GlobalColor.white);painter.end()
  idle_item=p.manifest.get('idle') or dict(id='idle')
  class StubPlayer:
   def __init__(self,path):self.path=path;self.frame_index=0
  p.player=StubPlayer(None);p.current=idle_item;p.mode='idle';p._hit_image=idle_img;p._materials_missing=False
  p.press_feedback=0.;p.walk_direction=1;p.edge_dock._standing_bounds=None;p.edge_dock._action_bounds.clear()
  p.on_activity(dict(kind='status',source='antigravity',session='antigravity:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',turn='t1',state='working',active=1,title='避让验收',display='动作外框避让'))
  area=p.screen().availableGeometry();canvas=QRectF(p.rect())
  center_pos=QPoint(area.center().x()-p.width()//2,area.center().y()-p.height()//2)
  p.move(center_pos);p.position_bubble();APP.processEvents()
  ball_idle=p.bubble.geometry();hint_idle=p._task_hint.geometry()
  # Switch to expanding action; sync-populate cache to deterministically assert full-action avoidance.
  p.current=dict(id='expand',file='expand_action.webp');p.mode='variant';p.player=StubPlayer(clip)
  union_local=p.edge_dock.action_bounds(canvas,sync=True)
  p._task_hint._placement=None;p.position_bubble();APP.processEvents()
  union_global=union_local.toAlignedRect().translated(p.pos())
  ball_act=p.bubble.geometry();hint_act=p._task_hint.geometry()
  self.assertGreater(ball_act.left(),ball_idle.left())
  self.assertFalse(ball_act.intersects(union_global))
  self.assertLess(hint_act.bottom(),hint_idle.bottom())
  self.assertFalse(hint_act.intersects(union_global))
  # Returning to idle snaps both back to the compact standing anchor.
  p.current=idle_item;p.mode='idle';p.player=StubPlayer(None);p._task_hint._placement=None
  p.position_bubble();APP.processEvents()
  self.assertEqual(p.bubble.geometry(),ball_idle)
  self.assertEqual(p._task_hint.geometry(),hint_idle)

 def test_system_notifications_default_off_and_can_be_enabled_in_settings(self):
  p=self.pet
  self.assertFalse(p.settings['system_notifications'])
  sent=[]
  class DummyTray:
   def silentMessage(self,title,text):sent.append((title,text))
  original_tray=p.tray
  try:
   p._tray_shell_enabled=True;p.tray=DummyTray()
   p.notify('Antigravity 任务已完成','测试任务')
   self.assertEqual(sent,[])
   self.assertEqual(len(p.notify_history),1)
   p.open_settings();dialog=p.settings_dialog
   self.assertFalse(dialog.fields['system_notifications'].isChecked())
   dialog.fields['system_notifications'].setChecked(True);dialog.apply()
   saved=json.loads((Path(self.tmp.name)/'settings.json').read_text(encoding='utf-8'))
   self.assertTrue(saved['system_notifications'])
   p.notify('Antigravity 任务已完成','开启后测试')
   self.assertEqual(sent,[('Antigravity 任务已完成','开启后测试')])
  finally:
   p.tray=original_tray;p._tray_shell_enabled=False

 def speaking_task(self):
  p=self.pet;p.apply_settings(dict(bubble_mode='auto',self_talk=True,talk_quiet=False,wandering=False,random_actions=False,status_actions=False),save=False)
  p.on_activity(dict(kind='status',session='speech-test',state='working',active=1,title='测试会话',display='正在编辑文件'))
  p.status_hold=0;p.flush_status();return p
 def test_click_speech_is_visible_then_restores_latest_codex_status(self):
  p=self.speaking_task();b=p.bubble
  with patch.object(p,'play',return_value=True),patch.object(p,'play_click_sound'):
   p.choose(dict(id='synthetic',line='测试点击台词'),interactive=True)
  self.assertEqual(b.status_view.text(),'测试点击台词')
  p.on_activity(dict(kind='status',session='speech-test',state='working',active=1,title='测试会话',display='正在运行命令'))
  self.assertEqual(b.status_view.text(),'测试点击台词')
  p.status_hold=time.monotonic()-1;p.flush_status();self.assertIn('正在运行命令',b.status_view.text())
 def test_auto_speech_obeys_busy_quiet_setting_and_stays_silent(self):
  p=self.speaking_task();p.settings['talk_lines']=['测试自动台词'];p.next_talk=0
  with patch.object(p,'play_click_sound') as sound:p._move_frame();sound.assert_not_called()
  self.assertEqual(p.bubble.status_view.text(),'测试自动台词')
  p.status_hold=0;p.bubble.set_activity_text('正在编辑文件');p.settings['talk_quiet']=True;p.next_talk=0
  with patch.object(p,'say') as say:p._move_frame();say.assert_not_called()
 def test_five_second_talk_interval_is_saved_and_loaded_on_restart(self):
  p=self.pet
  with patch('desktop_settings.autostart_enabled',return_value=False),patch('codex_startup.enabled',return_value=False):p.open_settings()
  s=p.settings_dialog;s.tabs.setCurrentIndex(4);s.fields['self_talk'].setChecked(True)
  s.fields['talk_min'].setValue(5);s.fields['talk_max'].setValue(5);s.apply()
  saved=json.loads((Path(self.tmp.name)/'settings.json').read_text(encoding='utf-8'))
  self.assertEqual((saved['talk_min'],saved['talk_max']),(5,5))
  p.close();APP.processEvents();self.pet=DesktopPet(monitor=False)
  self.assertEqual((self.pet.settings['talk_min'],self.pet.settings['talk_max']),(5,5))
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();r=Path(self.tmp.name);self.patches=[patch(m+'.'+k,r/('settings.json' if k=='CONFIG' else '')) for m in ('desktop','enhanced') for k in ('CONFIG','STATE_DIR')]
  for p in self.patches:p.start()
  self.pet=DesktopPet(monitor=False);self.pet.apply_settings(dict(wandering=False,random_actions=False,drag_physics=False),save=False);self.pet.bubble.size_transition.complete();APP.processEvents()
 def tearDown(self):
  self.pet.close();APP.processEvents()
  for p in reversed(self.patches):p.stop()
  self.tmp.cleanup()
 def test_hidden_panel_stays_hidden_after_data_and_message(self):
  p=self.pet;p.apply_settings({'bubble':False},save=False)
  p.bubble.message('test');p.position_bubble();p.bubble.size_transition.complete();APP.processEvents();self.assertFalse(p.bubble.isVisible())
  p.apply_settings({'bubble':True},save=False);p.bubble.size_transition.complete();APP.processEvents();self.assertTrue(p.bubble.isVisible())
 def test_view_status_does_not_replace_saved_minimal_preference(self):
  p=self.pet;b=p.bubble;p.apply_settings({'bubble_mode':'minimal'})
  b.size_transition.complete();p.open_status();b.size_transition.complete();APP.processEvents()
  self.assertEqual(b.bubble_mode,'minimal');self.assertEqual(p.settings['bubble_mode'],'minimal')
  saved=json.loads((Path(self.tmp.name)/'settings.json').read_text(encoding='utf-8'))
  self.assertEqual(saved['bubble_mode'],'minimal');self.assertFalse(b.is_compact())
  b.evaluate_mode(b.last_task_update+100);b.size_transition.complete();self.assertTrue(b.is_minimal())
 def test_minimal_setting_clears_previous_automatic_capsule_state(self):
  p=self.pet;b=p.bubble;b.auto_compact=True
  p.apply_settings({'bubble_mode':'minimal'},save=False);b.size_transition.complete();APP.processEvents()
  self.assertFalse(b.auto_compact);self.assertFalse(b.is_island());self.assertTrue(b.is_minimal())
 def test_detached_panel_keeps_anchor_when_pet_moves(self):
  p=self.pet;p.apply_settings({'panel_detached':True},save=False);p.bubble.size_transition.complete();APP.processEvents();before=p.bubble.pos()
  p.move(p.x()-50,p.y()-30);p.position_bubble();self.assertEqual(p.bubble.pos(),before)
  p.bubble.show_status(True);p.bubble.size_transition.complete();p.position_bubble();self.assertEqual(p.bubble.geometry(),p.card_geometry(p.bubble.content.size()))
 def test_pet_and_panel_can_each_be_dragged_without_moving_the_other(self):
  p=self.pet;p.apply_settings(dict(panel_detached=True,no_move=False,drag_physics=False),save=False);b=p.bubble;b.size_transition.complete();b.size_transition.release_landing();APP.processEvents()
  def drag(widget,delta):
   start=widget.mapToGlobal(widget.rect().center());end=start+delta
   for kind,pos,button,buttons in [(QEvent.Type.MouseButtonPress,start,Qt.MouseButton.LeftButton,Qt.MouseButton.LeftButton),(QEvent.Type.MouseMove,end,Qt.MouseButton.NoButton,Qt.MouseButton.LeftButton),(QEvent.Type.MouseButtonRelease,end,Qt.MouseButton.LeftButton,Qt.MouseButton.NoButton)]:
    APP.sendEvent(widget,QMouseEvent(kind,QPointF(widget.mapFromGlobal(pos)),QPointF(pos),button,buttons,Qt.KeyboardModifier.NoModifier))
    if widget is p and kind==QEvent.Type.MouseMove:self.assertTrue(b.isVisible())
  panel_before=b.pos();pet_before=p.pos();drag(p,QPoint(-25,-20));APP.processEvents();self.assertNotEqual(p.pos(),pet_before);self.assertEqual(b.pos(),panel_before)
  pet_before=p.pos();panel_before=b.pos();drag(b,QPoint(-30,-25));APP.processEvents();self.assertEqual(p.pos(),pet_before);self.assertNotEqual(b.pos(),panel_before);self.assertIsInstance(p.settings['card_anchor'],dict)
 def test_hiding_panel_from_editor_does_not_reopen_editor_on_data(self):
  from PySide6.QtWidgets import QWidget
  p=self.pet;b=p.bubble;b.show_page('settings',QWidget());b.size_transition.complete();b.size_transition.release_landing()
  p.apply_settings({'bubble':False},save=False);b.message('new data');b.size_transition.complete();APP.processEvents();self.assertEqual(b.panel_page,'status');self.assertFalse(b.isVisible())
 def test_glide_uses_precise_16ms_scheduler(self):
  p=self.pet;p.throwing=True;p.motion_timer.start();p.schedule_movement();self.assertEqual(p.motion_timer.interval(),16);self.assertEqual(p.motion_timer.timerType(),Qt.TimerType.PreciseTimer)
 def test_exit_gate_requires_seen_and_three_confirmed_absences(self):
  g=ExitGate()
  for _ in range(5):self.assertFalse(g.observe(set()))
  self.assertFalse(g.observe({(1,1)}));self.assertFalse(g.observe(set()));self.assertFalse(g.observe(None));self.assertFalse(g.observe(set()));self.assertFalse(g.observe(set()));self.assertTrue(g.observe(set()))
  g.reset();self.assertFalse(g.observe({(2,2)}));self.assertFalse(g.observe(set()));self.assertFalse(g.observe({(3,3)}))
class DownloadFallback(unittest.TestCase):
 def test_api_limit_falls_back_to_same_repo_verified_full_package(self):
  tag='v0.8.6';name='bailong-desktop-pet-0.8.6-windows-x64.zip';sha='a'*64;calls=[]
  class Response(io.BytesIO):
   headers={'Content-Range':'bytes 0-0/1234'}
   def geturl(self):return 'https://github.com/'+REPOSITORY+'/releases/tag/'+tag
  def fetch(url,headers=None):
   calls.append(url)
   if url==API:raise urllib.error.HTTPError(API,429,'limit',{},None)
   if url.endswith('SHA256SUMS.txt'):return Response((sha+'  '+name+'\n').encode())
   return Response(b'')
  r=check_release('0.8.5',fetch);self.assertEqual((r.version,r.sha256,r.size,r.kind),('0.8.6',sha,1234,'full'));self.assertTrue(r.download_url.startswith('https://github.com/'+REPOSITORY+'/releases/download/'))
 def test_fallback_rejects_missing_checksum(self):
  class Response(io.BytesIO):
   def geturl(self):return 'https://github.com/other/repo/releases/tag/v0.8.6'
  with self.assertRaises(UpdateError):release_without_api(lambda *args:Response(b''))
if __name__=='__main__':unittest.main()
