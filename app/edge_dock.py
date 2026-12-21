"""Manual edge peeking on the existing pet surface; no extra native window."""
from collections import OrderedDict
import threading
from PySide6.QtCore import QObject,QPoint,QPointF,QRect,QRectF,QTimer,QVariantAnimation,QEasingCurve,Signal
from PySide6.QtGui import QTransform,QCursor,QImage
from PySide6.QtWidgets import QApplication
from settings_controls import motion_enabled

def candidate(position,size,area,threshold=3):
    left=area.left();right=max(left,area.right()-size.width()+1)
    if abs(position.x()-left)<=threshold:return 'left'
    if abs(position.x()-right)<=threshold:return 'right'
    return None

def pose(canvas,side,amount):
    t=QTransform()
    if not side or amount<=0:return t
    sign=-1 if side=='left' else 1
    c=canvas.center();t.translate(c.x()+sign*canvas.width()*.40*amount,c.y())
    t.rotate(-sign*60*amount);t.translate(-c.x(),-c.y());return t

def standing_axis_offset(near,far,near_padding,far_padding,reach):
    distance=max(0,min(near,far))
    if distance>=reach:return 0.
    padding,sign=(near_padding,-1) if near<=far else (far_padding,1)
    return sign*max(0.,padding-6)*(1-distance/reach)

class EdgeDock(QObject):
    _action_bounds_ready=Signal(object,object)
    def __init__(self,pet):
        super().__init__(pet);self.pet=pet;self.side=None;self.amount=0.;self.temporary=False;self.drop_latched=False
        self.animation=QVariantAnimation(self);self.animation.setDuration(240)
        self.target_amount=0.
        self._measured_item=None;self._frame_bounds=OrderedDict();self._standing_bounds=None;self._action_bounds=OrderedDict();self._pending_action_bounds=set()
        self._action_bounds_ready.connect(self._on_action_bounds_ready)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic);self.animation.valueChanged.connect(self._advance)
        self.hover_timer=QTimer(self);self.hover_timer.setSingleShot(True);self.hover_timer.timeout.connect(self._hover_check)
    @property
    def active(self):return self.side is not None
    def available(self):
        p=self.pet
        return bool(p.settings.get('edge_docking',True) and p.settings.get('character_visible',True) and not p._materials_missing)
    def visible(self):
        p=self.pet
        return p.isVisible() and not p._desktop_hidden and not p._fullscreen_yielded
    def try_dock(self,requested_x=None):
        p=self.pet
        if not self.available() or p.settings.get('no_move') or not self.visible():return False
        screen=p.screen() or QApplication.primaryScreen()
        if screen is None:return False
        area=screen.availableGeometry();side=candidate(p.pos(),p.size(),area)
        if not side:return False
        if requested_x is not None:
            outward=(requested_x-p.x())*(1 if side=='right' else -1)
            if outward<12:return False
        p.stop_walk();p.throwing=False;p.sustained.cancel();p.continuous.clear();p.gate.state='idle'
        self.side=side;self.target_amount=1.;self.temporary=False;self.drop_latched=True;self.reanchor(area)
        p.play(p.manifest['idle'],'idle');p.bubble.set_edge_compact(not p.settings.get('panel_detached',False))
        self._animate(1.);p.position_bubble();return True
    def reanchor(self,area=None):
        p=self.pet
        if not self.active:return
        if area is None:
            screen=p.screen() or QApplication.primaryScreen()
            if screen is None:return
            area=screen.availableGeometry()
        x=area.left() if self.side=='left' else max(area.left(),area.right()-p.width()+1)
        y=max(area.top(),min(p.y(),max(area.top(),area.bottom()-p.height()+1)))
        point=QPoint(x,y)
        if p.pos()!=point:p.move(point)
    def reveal(self,temporary=False):
        if not self.active:return
        if not temporary:self.clear();return
        if self.pet._pointer_pressed:return
        if self.drop_latched:return
        self.temporary=True;self._animate(0.);self.hover_timer.start(650)
    def observe_pointer(self):
        # Use the full canvas: alpha-hit changes during the fold generate
        # synthetic enter/leave events even though the pointer never moved.
        if self.drop_latched and not self.pet.frameGeometry().contains(QCursor.pos()):self.drop_latched=False
    def leave(self):
        if self.drop_latched:self.observe_pointer();return
        if self.active and self.temporary:self.hover_timer.start(250)
    def _hover_check(self):
        if not self.active or not self.visible():self.temporary=False;return
        if self.pet._pointer_pressed or self.pet.frameGeometry().contains(QCursor.pos()):self.hover_timer.start(250);return
        self.temporary=False;self._animate(1.)
    def _animate(self,value,immediate=False):
        self.animation.stop()
        self.target_amount=float(value)
        if immediate or not self.visible() or not motion_enabled():self._advance(value);return
        self.animation.setStartValue(self.amount);self.animation.setEndValue(float(value));self.animation.start()
    def _advance(self,value):self.amount=float(value);self.pet.update();self.pet.position_bubble()
    def clear(self,immediate=False,update_panel=True):
        if not self.active and self.amount==0:return
        self.hover_timer.stop();self.temporary=False;self.drop_latched=False
        # Keep the pose's side until the final frame of its reveal animation.
        if immediate:self.animation.stop();self.amount=0.;self.target_amount=0.;self.side=None;self.pet.update()
        else:
            self._animate(0.)
            # The logical dock state ends now; paint still needs the old side.
            self._revealing_side=self.side;self.side=None
        if update_panel:self.pet.bubble.set_edge_compact(False)
        self.pet.next_chain=__import__('time').monotonic()+self.pet.settings['random_interval']
    def frame_bounds(self,canvas):
        p=self.pet
        if p._materials_missing or not p.current or p._hit_image is None or p._hit_image.isNull():return QRectF()
        if self._measured_item is not p.current:
            self._measured_item=p.current;self._frame_bounds.clear()
        image=p._hit_image;player=p.player
        frame=(player.path,player.frame_index,image.width(),image.height()) if player and player.path else image.cacheKey()
        if frame not in self._frame_bounds:
            from PIL import Image
            alpha=image.convertToFormat(QImage.Format.Format_Alpha8)
            bounds=Image.frombuffer('L',(alpha.width(),alpha.height()),alpha.constBits(),
                                    'raw','L',alpha.bytesPerLine(),1).point([0]*12+[255]*244).getbbox()
            self._frame_bounds[frame]=(bounds[0]/alpha.width(),bounds[1]/alpha.height(),
                                       bounds[2]/alpha.width(),bounds[3]/alpha.height()) if bounds else None
            if len(self._frame_bounds)>512:self._frame_bounds.popitem(last=False)
        bounds=self._frame_bounds[frame]
        if bounds is None:return QRectF()
        x0,y0,x1,y1=bounds;target=p.frame_target(canvas)
        return QRectF(target.left()+x0*target.width(),target.top()+y0*target.height(),
                      (x1-x0)*target.width(),(y1-y0)*target.height())
    def _is_mirrored(self):
        p=self.pet
        return p.is_mirrored() if hasattr(p,'is_mirrored') else getattr(p,'walk_direction',1)<0
    def _mirror_rect(self,rect,canvas):
        return QRectF(canvas.right()-(rect.right()-canvas.left()),rect.top(),rect.width(),rect.height())
    def _scan_action_bounds(self,path):
        try:
            from PIL import Image
            with Image.open(path) as im:
                w,h=im.size;n=getattr(im,'n_frames',1)
                if w<=0 or h<=0 or n<=0:return None
                idxs=range(n) if n<=12 else sorted({round(i*(n-1)/11) for i in range(12)})
                ux0,uy0,ux1,uy1=w,h,0,0
                for idx in idxs:
                    im.seek(idx)
                    alpha=im.convert('RGBA').getchannel('A')
                    bb=alpha.point([0]*12+[255]*244).getbbox()
                    if bb:
                        if bb[0]<ux0:ux0=bb[0]
                        if bb[1]<uy0:uy0=bb[1]
                        if bb[2]>ux1:ux1=bb[2]
                        if bb[3]>uy1:uy1=bb[3]
                if ux1>ux0 and uy1>uy0:return (ux0/w,uy0/h,ux1/w,uy1/h)
        except OSError:return None
        return None
    def _request_action_bounds(self,path,key):
        if key in self._pending_action_bounds:return
        self._pending_action_bounds.add(key)
        def worker():
            norm=self._scan_action_bounds(path)
            try:self._action_bounds_ready.emit(key,norm)
            except RuntimeError:pass
        threading.Thread(target=worker,name='action-bounds',daemon=True).start()
    def _on_action_bounds_ready(self,key,norm):
        self._pending_action_bounds.discard(key)
        self._action_bounds[key]=norm
        if len(self._action_bounds)>64:self._action_bounds.popitem(last=False)
        p=self.pet;player=getattr(p,'player',None);path=getattr(player,'path',None) if player else None
        if not path or str(path)!=key[0]:return
        if getattr(p,'_task_hint',None):p._task_hint._placement=None
        if getattr(p,'enhanced_ready',False) and getattr(p,'_visibility_ready',False):
            p.position_bubble()
        elif getattr(p,'_task_hint',None):
            p._task_hint.follow()
    def action_bounds(self,canvas,sync=False):
        """Return the sampled full-clip visible union rect (unmirrored) without blocking the UI thread."""
        p=self.pet
        frame_rect=self.frame_bounds(canvas)
        if p._materials_missing or not p.current:return frame_rect
        player=getattr(p,'player',None)
        path=getattr(player,'path',None) if player else None
        if not path:return frame_rect
        try:
            stat=path.stat();key=(str(path),stat.st_mtime_ns,stat.st_size)
        except OSError:return frame_rect
        if key not in self._action_bounds:
            if sync:
                self._action_bounds[key]=self._scan_action_bounds(path)
                if len(self._action_bounds)>64:self._action_bounds.popitem(last=False)
            else:
                self._request_action_bounds(path,key)
                return frame_rect
        else:
            self._action_bounds.move_to_end(key)
        norm=self._action_bounds[key]
        if norm is None:return frame_rect
        x0,y0,x1,y1=norm;target=p.frame_target(canvas)
        union=QRectF(target.left()+x0*target.width(),target.top()+y0*target.height(),
                     (x1-x0)*target.width(),(y1-y0)*target.height())
        return frame_rect.united(union) if not frame_rect.isEmpty() else union
    def standing_bounds(self,canvas):
        """Return a stable standing silhouette rect so attached minimal badges do not jitter per frame."""
        p=self.pet
        if p._materials_missing or not p.current or p._hit_image is None or p._hit_image.isNull():return QRectF()
        idle=p.manifest.get('idle') if isinstance(getattr(p,'manifest',None),dict) else None
        player=getattr(p,'player',None)
        if p.current is idle and player and player.path:
            key=('idle',player.path,canvas.width(),canvas.height())
        elif self._standing_bounds and self._standing_bounds[0][0]=='idle' and idle and self._standing_bounds[0][2:]==(canvas.width(),canvas.height()) and p.mode!='idle':
            bounds=QRectF(self._standing_bounds[1])
            if self._is_mirrored():bounds=self._mirror_rect(bounds,canvas)
            return bounds
        else:
            key=('frame',id(p.current),p._hit_image.cacheKey(),canvas.width(),canvas.height())
        if self._standing_bounds and self._standing_bounds[0]==key:
            bounds=QRectF(self._standing_bounds[1])
        else:
            bounds=self.frame_bounds(canvas)
            if not bounds.isEmpty():self._standing_bounds=(key,QRectF(bounds))
        if not bounds.isEmpty() and self._is_mirrored():
            bounds=self._mirror_rect(bounds,canvas)
        return bounds
    def action_attached_bounds(self,canvas):
        """Stable standing rect during idle; expands once to full-action bounds when a non-idle clip widens/drops."""
        base=self.standing_bounds(canvas)
        if getattr(self.pet,'mode','idle')=='idle':return base
        union=self.action_bounds(canvas)
        if union.isEmpty():return base
        if self._is_mirrored():union=self._mirror_rect(union,canvas)
        if base.isEmpty():return union
        expanded=base.united(union)
        # Ignore tiny breathing/hand shifts so the minimal orb stays steady on subtle clips.
        if (base.left()-expanded.left()<=10. and expanded.right()-base.right()<=10.
                and expanded.bottom()-base.bottom()<=10.):
            return base
        return expanded
    def standing_offset(self,canvas):
        p=self.pet;screen=p.screen()
        if screen is None:return QPointF()
        area=screen.availableGeometry()
        left=p.x()-area.left();right=area.right()+1-p.x()-p.width()
        top=p.y()-area.top();bottom=area.bottom()+1-p.y()-p.height()
        horizontal_reach=p.width()/3;vertical_reach=p.height()/3
        if min(left,right)>=horizontal_reach and min(top,bottom)>=vertical_reach:return QPointF()
        # During non-idle animations (e.g. crouching/lying low to peek at a file),
        # keep the stable idle silhouette padding so lowering the head never lifts
        # the character upward toward the top screen edge.
        if (p.mode!='idle' and self._standing_bounds and self._standing_bounds[0][0]=='idle'
                and self._standing_bounds[0][2:]==(canvas.width(),canvas.height())):
            bounds=QRectF(self._standing_bounds[1])
        else:
            bounds=self.frame_bounds(canvas)
        if bounds.isEmpty():return QPointF()
        left_padding=bounds.left()-canvas.left();right_padding=canvas.right()-bounds.right()
        top_padding=bounds.top()-canvas.top();bottom_padding=canvas.bottom()-bounds.bottom()
        if self._is_mirrored():left_padding,right_padding=right_padding,left_padding
        return QPointF(standing_axis_offset(left,right,left_padding,right_padding,horizontal_reach),
                       standing_axis_offset(top,bottom,top_padding,bottom_padding,vertical_reach))
    def transform(self,canvas):
        folded=pose(canvas,self.side or getattr(self,'_revealing_side',None),self.amount)
        if self.amount>=1.:return folded
        offset=self.standing_offset(canvas)*(1.-self.amount)
        return folded*QTransform.fromTranslate(offset.x(),offset.y())
    def card_geometry(self,size,progress=None):
        p=self.pet;b=p.bubble
        side=self.side or getattr(self,'_revealing_side',None)
        f=self.amount if progress is None else progress
        if not side or f<=0:return b.content_geometry(size,docked=False)
        area=(p.screen() or QApplication.primaryScreen()).availableGeometry()
        head=pose(QRectF(p.rect()),side,1.).mapRect(QRectF(p.width()*.30,p.height()*.10,p.width()*.45,p.height()*.42)).intersected(QRectF(p.rect()))
        head.translate(p.x(),p.y())
        # Keep more breathing room than 1.9.1, scaled with the character.
        x=round(head.center().x()-size.width()/2);y=round(head.top()-size.height()+p.height()*.025)
        if y<area.top():y=round(head.bottom()+10)
        reserve=b.report.reserved_height(size)+6 if b.report and b.report.requested else 0
        reserve=min(reserve,max(0,area.height()-size.height()))
        x=max(area.left(),min(x,area.right()-size.width()+1));y=max(area.top()+reserve,min(y,area.bottom()-size.height()+1))
        base=b.content_geometry(size,docked=False);f=max(0.,min(1.,f))
        return QRect(round(base.x()+(x-base.x())*f),round(base.y()+(y-base.y())*f),size.width(),size.height())
    def reconcile(self):
        if not self.available():self.clear(immediate=True);return
        if not self.active:return
        self.pet.bubble.set_edge_compact(not self.pet.settings.get('panel_detached',False))
        if not self.visible():
            self.animation.stop();self.hover_timer.stop();self.temporary=False;self.amount=1.;return
        self.reanchor()
    def shutdown(self):self.animation.stop();self.hover_timer.stop()
