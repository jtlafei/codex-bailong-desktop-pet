"""Display recovery preserves decoded frame size and native window placement."""
import os,unittest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from unittest.mock import Mock,patch
from PySide6.QtCore import QObject
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication
from decode_runtime import display_decode_size
from desktop import DesktopPet
APP=QApplication.instance() or QApplication([])

class Owner(QObject):
    desired_decode_size=DesktopPet.desired_decode_size
    request_decode_sync=DesktopPet.request_decode_sync
    sync_decode_size=DesktopPet.sync_decode_size
    def __init__(self):
        super().__init__();self.settings={'scale':1};self.dpr=.5;self.frame_size=128
        self.player=Mock(size=128);self.sustained=Mock(active=False)
        self.player.resize.side_effect=lambda size:QPixmap(size,size)
        self.update_frame=Mock()
    def devicePixelRatioF(self):return self.dpr
    def height(self):raise AssertionError('Transient native height is not display policy')

class DecodeGeometryTests(unittest.TestCase):
    def test_physical_policy_preserves_fractional_dpi_and_source_cap(self):
        for scale,dpr,result in ((1,1,256),(1,1.25,320),(1,1.5,384),(.5,1,128),(2.5,2,720)):
            self.assertEqual(display_decode_size(scale,dpr),result)
    def test_restored_display_uses_configured_size_not_transient_native_height(self):
        owner=Owner();owner.dpr=1
        self.assertEqual(owner.desired_decode_size(),256)
        owner.sync_decode_size();self.assertEqual(owner.frame_size,256)
        self.assertEqual(owner.frames[0].width(),256);self.assertEqual(owner._hit_image.width(),256)
    def test_metric_requests_read_settled_dpi_and_coalesce(self):
        owner=Owner();queued=[]
        with patch('desktop.QTimer.singleShot',side_effect=lambda delay,context,callback:queued.append(callback)):
            owner.request_decode_sync();owner.request_decode_sync()
        self.assertEqual(len(queued),1)
        owner.dpr=1;queued[0]()
        owner.player.resize.assert_called_once_with(256)
        self.assertFalse(owner._decode_sync_pending)
    def test_same_metrics_do_not_redecode(self):
        owner=Owner();queued=[]
        with patch('desktop.QTimer.singleShot',side_effect=lambda delay,context,callback:queued.append(callback)):owner.request_decode_sync()
        queued[0]();owner.player.resize.assert_not_called()
    def test_remote_dpi_mismatch_moves_companion_in_anchor_physical_coordinates(self):
        from ctypes import cast,POINTER
        from ctypes.wintypes import RECT
        from native_coordinates import align_companion_position
        api=Mock();rects={1:(-1400,288,-1195,493),2:(-200,622,470,1132)}
        def read(hwnd,result):
            cast(result,POINTER(RECT))[0]=RECT(*rects[hwnd]);return True
        api.GetWindowRect.side_effect=read
        api.GetDpiForWindow.side_effect=lambda hwnd:96 if hwnd==1 else 240
        align_companion_position(1,2,(-32,-212),(268,204),1,api)
        api.SetWindowPos.assert_called_once_with(2,None,-1432,76,268,204,0x215)
        api.SetWindowPos.reset_mock()
        rects[2]=(-1432,76,-762,586)
        api.GetDpiForWindow.side_effect=lambda hwnd:96
        align_companion_position(1,2,(-32,-212),(268,204),1,api)
        api.SetWindowPos.assert_called_once_with(2,None,-1432,76,268,204,0x216)
        api.SetWindowPos.reset_mock()
        rects[2]=(-1432,76,-1164,280)
        align_companion_position(1,2,(-32,-212),(268,204),1,api)
        api.SetWindowPos.assert_not_called()

    def test_native_recovery_returns_clipped_pet_to_its_monitor_without_resizing(self):
        from ctypes import cast,POINTER
        from ctypes.wintypes import RECT
        from native_coordinates import MonitorInfo,keep_window_in_work_area

        api=Mock()
        api.SetThreadDpiAwarenessContext.return_value=42
        rect=RECT(-1800,1420,-1287,1933)

        def read_window(hwnd,result):
            cast(result,POINTER(RECT))[0]=rect
            return True

        def read_monitor(monitor,result):
            cast(result,POINTER(MonitorInfo)).contents.work=RECT(-2560,0,0,1392)
            return True

        api.GetWindowRect.side_effect=read_window
        api.GetMonitorInfoW.side_effect=read_monitor
        self.assertTrue(keep_window_in_work_area(7,api))
        api.SetWindowPos.assert_called_once_with(7,None,-1800,879,0,0,0x0215)
        api.SetThreadDpiAwarenessContext.assert_called_with(42)
        api.SetWindowPos.reset_mock()
        rect=RECT(-1800,879,-1287,1392)
        self.assertFalse(keep_window_in_work_area(7,api))
        api.SetWindowPos.assert_not_called()
        # After the switch back to 100%, Qt and Windows agree on DPI but
        # the character HWND can still be the size from the 250% display.
        api.GetDpiForWindow.return_value=240
        self.assertFalse(keep_window_in_work_area(7,api,logical_size=205,qt_ratio=1))
        api.SetWindowPos.assert_not_called()
        api.GetDpiForWindow.return_value=96
        self.assertTrue(keep_window_in_work_area(7,api,logical_size=205,qt_ratio=1))
        api.SetWindowPos.assert_called_once_with(7,None,-1646,1187,205,205,0x0214)

    def test_native_recovery_preserves_wide_logical_size_tuple(self):
        from ctypes import cast,POINTER
        from ctypes.wintypes import RECT
        from native_coordinates import MonitorInfo,keep_window_in_work_area

        api=Mock()
        api.SetThreadDpiAwarenessContext.return_value=42
        rect=RECT(200,400,616,656)
        api.GetWindowRect.side_effect=lambda hwnd,result:(cast(result,POINTER(RECT)).__setitem__(0,rect),True)[1]
        api.GetMonitorInfoW.side_effect=lambda monitor,result:(setattr(cast(result,POINTER(MonitorInfo)).contents,'work',RECT(0,0,1920,1040)),True)[1]
        api.GetDpiForWindow.return_value=96
        self.assertFalse(keep_window_in_work_area(9,api,logical_size=(416,256),qt_ratio=1))
        api.SetWindowPos.assert_not_called()
        rect=RECT(1650,400,2066,656)
        self.assertTrue(keep_window_in_work_area(9,api,logical_size=(416,256),qt_ratio=1))
        api.SetWindowPos.assert_called_once_with(9,None,1504,400,0,0,0x0215)

    def test_stream_player_preserves_wide_aspect_ratio_across_advance_and_resize(self):
        import tempfile,time
        from pathlib import Path
        from PIL import Image
        from stream_player import StreamPlayer

        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'wide.webp'
            f0=Image.new('RGBA',(832,512),(120,80,220,255))
            f1=Image.new('RGBA',(832,512),(220,120,80,255))
            f0.save(path,save_all=True,append_images=[f1],duration=40,loop=0)
            player=StreamPlayer()
            try:
                first=player.start(path,128,duration=.08)
                self.assertEqual((first.width(),first.height()),(208,128))
                self.assertEqual(player.size,128)
                self.assertEqual(player.frame_dims,(208,128))
                deadline=time.monotonic()+2
                nxt=None
                while nxt is None and time.monotonic()<deadline:
                    time.sleep(.05)
                    nxt,_=player.advance(128)
                self.assertIsNotNone(nxt)
                self.assertEqual((nxt.width(),nxt.height()),(208,128))
                resized=player.resize(256)
                self.assertEqual((resized.width(),resized.height()),(416,256))
            finally:
                player.close()

    def test_wide_canvas_surface_expands_anchors_and_restores_square_bounds(self):
        from PySide6.QtCore import QPoint,QRect
        from PySide6.QtWidgets import QWidget

        class FakeSurface(QWidget):
            base_surface_size=DesktopPet.base_surface_size
            base_surface_rect=DesktopPet.base_surface_rect
            restore_square_surface=DesktopPet.restore_square_surface
            _apply_wide_geometry=DesktopPet._apply_wide_geometry
            sync_canvas_surface=DesktopPet.sync_canvas_surface
            resize_character_surface=DesktopPet.resize_character_surface
            is_mirrored=DesktopPet.is_mirrored
            def __init__(self):
                super().__init__()
                self.settings={'scale':1.0}
                self._surface_preview=None
                self._wide_base_rect=None
                self._wide_canvas_meta=None
                self.edge_dock=None
                self.walk_direction=1
                self.current=None
                self.manifest={}
                self.mode='click'
                self.dragging=False
                self.setFixedSize(256,256)
                self.move(500,300)
            def constrained_position(self,position,pointer=None):
                return QPoint(position)

        surf=FakeSurface()
        area=QRect(0,0,1920,1040)
        screen=Mock(availableGeometry=Mock(return_value=area))
        with patch('desktop.QApplication.screenAt',return_value=screen),patch('desktop.QApplication.primaryScreen',return_value=screen):
            # Unmirrored: 832x512 (aspect=1.625) with canvasLeftRatio=0.25 -> 416x256 shifted left by 64px
            self.assertTrue(surf.sync_canvas_surface(QPixmap(832,512),{'canvasLeftRatio':0.25}))
            self.assertEqual((surf.width(),surf.height()),(416,256))
            self.assertEqual((surf.x(),surf.y()),(436,300))
            # Base rect stays original square (500,300,256,256) for save_settings()
            self.assertEqual(surf.base_surface_rect(),QRect(500,300,256,256))

            # Mirrored: left extension flips to (1.625 - 1.0) - 0.25 = 0.375 -> shifted left by 96px
            surf.walk_direction=-1
            self.assertTrue(surf.sync_canvas_surface(QPixmap(832,512),{'canvasLeftRatio':0.25}))
            self.assertEqual((surf.x(),surf.y()),(404,300))

            # Returning to square animation restores exact original square geometry
            self.assertTrue(surf.sync_canvas_surface(QPixmap(512,512),{}))
            self.assertEqual((surf.width(),surf.height()),(256,256))
            self.assertEqual((surf.x(),surf.y()),(500,300))
            self.assertIsNone(surf._wide_base_rect)

            # Near right screen edge: wide window clamps inside available work area, then restores cleanly
            surf.walk_direction=1
            surf.move(1640,300)
            self.assertTrue(surf.sync_canvas_surface(QPixmap(832,512),{'canvasLeftRatio':0.25}))
            self.assertEqual((surf.width(),surf.height()),(416,256))
            self.assertLessEqual(surf.x()+surf.width(),area.right()+1)
            self.assertTrue(surf.restore_square_surface())
            self.assertEqual((surf.width(),surf.height()),(256,256))
            self.assertEqual((surf.x(),surf.y()),(1640,300))

if __name__=='__main__':unittest.main()
