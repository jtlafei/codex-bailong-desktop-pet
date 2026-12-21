"""Fun desktop interactions: priority lock, head-pat, window quips, game-mode peek, and read-only desktop file watch."""
import ctypes
import math
import os
import random
import sys
import threading
import time
import weakref
from ctypes import wintypes
from pathlib import Path

from PySide6.QtCore import (
    QEasingCurve,
    QFileSystemWatcher,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget

from desktop_services import all_items
from hover_hints import HintBubble
from settings_controls import motion_enabled
from theme_registry import color as theme_color
from typography import FONT_CSS, ui_font
from ui_theme import ACCENT, BORDER, INK, PRIMARY, SELECTED, SURFACE


# ---------------------------------------------------------------------------
# Dedicated animation slot resolution with graceful fallback
# ---------------------------------------------------------------------------

SLOT_MANIFEST_KEYS = {
    'peek': ('peekAnimation', 'peekAnimations'),
    'inspect': ('inspectAnimation', 'inspectAnimations'),
    'discover': ('discoverAnimation', 'discoverAnimations'),
    'inspect_move': ('inspectMoveAnimations', 'inspectMoveAnimation'),
    'inspect_reaction': ('inspectReactionAnimation', 'inspectReactionAnimations'),
    'pet_happy': ('petHeadAnimations', 'petHeadAnimation'),
    'pet_tease': ('shyHideAnimation', 'shyHideAnimations', 'petTeaseAnimations'),
}

SLOT_KEYWORDS = {
    'pet_happy': (
        '蹭脸', '挠痒', '咯咯笑', '开心', '可爱', '比心', '害羞', '查看发饰',
        'Wink', '剪刀手', '摇头晃脑', '小跳', '挥手', '跃动',
    ),
    'pet_tease': (
        '炸毛', '猫猫拳', '被吓一跳', '偷吃', '傲娇', '生气', '抓尾巴',
        '喷火', '转圈摔倒', '大笑', '警告',
    ),
    'peek': (
        '偷看', '探头', '东张西望', '回头望', '左右观察', '观望', '猫转身',
    ),
    'inspect': (
        '偷看', '观察', '东张西望', '猫转身', '回头望', '左右观察',
        '对屏碎碎念', '翻书', '思考', '观望',
    ),
}


def manifest_slot_items(manifest, slot):
    """Return dedicated animation items configured for a fun interaction slot."""
    if not isinstance(manifest, dict):
        return []
    found = []
    for key in SLOT_MANIFEST_KEYS.get(slot, ()):
        value = manifest.get(key)
        if isinstance(value, dict) and (value.get('file') or value.get('playbackFile')):
            found.append(value)
        elif isinstance(value, list):
            for entry in value:
                if isinstance(entry, dict) and (entry.get('file') or entry.get('playbackFile')):
                    found.append(entry)
    return found


def resolve_interaction_action(manifest, slot, choose=random.choice):
    """Resolve (item, is_dedicated) for an interaction slot with safe fallbacks."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get('idle'), dict):
        return None, False
    dedicated = manifest_slot_items(manifest, slot)
    if dedicated:
        return choose(dedicated), True

    pool = all_items(manifest)
    keywords = SLOT_KEYWORDS.get(slot, ())
    if keywords and pool:
        matched = []
        for item in pool:
            label = f"{item.get('name', '')} {item.get('id', '')}"
            if any(word in label for word in keywords):
                matched.append(item)
        if matched:
            return choose(matched), False

    if slot in ('pet_happy', 'pet_tease'):
        fallback = manifest.get('clickAnimations') or manifest.get('variants') or [manifest['idle']]
    elif slot in ('peek', 'inspect'):
        fallback = manifest.get('turnAnimations') or [manifest['idle']]
    else:
        fallback = [manifest['idle']]
    valid = [item for item in fallback if isinstance(item, dict)]
    return (choose(valid) if valid else manifest['idle']), False


def resolve_optional_slot(manifest, slot, keywords=(), choose=random.choice):
    """Resolve an optional stage animation without falling back to idle."""
    if not isinstance(manifest, dict):
        return None, False
    dedicated = manifest_slot_items(manifest, slot)
    if dedicated:
        return choose(dedicated), True
    if keywords:
        pool = all_items(manifest)
        matched = [
            item for item in pool
            if isinstance(item, dict) and any(word in f"{item.get('name', '')} {item.get('id', '')}" for word in keywords)
        ]
        if matched:
            return choose(matched), False
    return None, False


def resolve_inspect_move(manifest, fallback_idle=None, choose=random.choice):
    """Pick a preferred desktop-approach run/sneak clip before generic moveAnimations."""
    if isinstance(manifest, dict):
        dedicated = manifest_slot_items(manifest, 'inspect_move')
        if dedicated:
            return choose(dedicated)
        moves = [item for item in manifest.get('moveAnimations', []) if isinstance(item, dict)]
        if moves:
            preferred = [
                item for item in moves
                if any(word in f"{item.get('name', '')} {item.get('id', '')}" for word in ('普通小跑', '蹑手蹑脚', '桌面靠近'))
            ]
            return choose(preferred or moves)
        drag = manifest.get('dragAnimation')
        if isinstance(drag, dict):
            return drag
        idle = manifest.get('idle')
        if isinstance(idle, dict):
            return idle
    return fallback_idle


# ---------------------------------------------------------------------------
# Priority lock & pure logic trackers (unit-testable without native OS hooks)
# ---------------------------------------------------------------------------

LOCK_LEVELS = {
    'idle': 0,
    'window_quip': 20,
    'file_peek': 25,
    'pet_head': 50,
    'game_hide': 70,
    'system': 90,
}


class InteractionLock:
    """Coordinate fun interactions so they never fight drags, tasks, or game-hide."""

    def __init__(self):
        self.owner = 'idle'
        self.until = 0.0

    def active_owner(self, now):
        if self.owner != 'idle' and self.until > 0 and now >= self.until:
            self.owner = 'idle'
            self.until = 0.0
        return self.owner

    def level(self, now):
        return LOCK_LEVELS.get(self.active_owner(now), 0)

    def acquire(self, owner, duration, now, force=False):
        current = self.active_owner(now)
        if not force and LOCK_LEVELS.get(owner, 0) < LOCK_LEVELS.get(current, 0):
            return False
        self.owner = owner
        self.until = (now + duration) if duration > 0 else 0.0
        return True

    def release(self, owner=None):
        if owner is None or self.owner == owner:
            self.owner = 'idle'
            self.until = 0.0


def head_zone(bounds):
    """Return the upper-head interaction rect from a character's visible bounds."""
    if bounds is None or bounds.isEmpty():
        return QRectF()
    inset_x = bounds.width() * 0.08
    width = max(16.0, bounds.width() - inset_x * 2.0)
    height = max(24.0, bounds.height() * 0.45)
    return QRectF(bounds.left() + inset_x, bounds.top(), width, min(bounds.height(), height))


class HeadPatTracker:
    """Detect intentional horizontal rubbing over the head zone while ignoring pass-throughs."""

    def __init__(self, cooldown=4.0, window=1.4, streak_window=22.0):
        self.cooldown = float(cooldown)
        self.window = float(window)
        self.streak_window = float(streak_window)
        self.last_triggered = -999.0
        self.streak = 0
        self.reset()

    def reset(self):
        self._last_point = None
        self._last_time = 0.0
        self._started_at = 0.0
        self._travel = 0.0
        self._segment = 0.0
        self._direction = 0
        self._reversals = 0

    def observe(self, x, y, now, zone):
        if zone is None or zone.isEmpty() or not zone.contains(QPointF(x, y)):
            self.reset()
            return None
        if now - self.last_triggered < self.cooldown:
            return None
        if self._last_point is None or now - self._last_time > 0.45 or now - self._started_at > self.window:
            self.reset()
            self._last_point = (float(x), float(y))
            self._last_time = now
            self._started_at = now
            return None

        dx = float(x) - self._last_point[0]
        dy = float(y) - self._last_point[1]
        self._last_point = (float(x), float(y))
        self._last_time = now

        # Ignore tiny jitter or mostly-vertical movement.
        if abs(dx) < 1.5 or abs(dy) > abs(dx) * 1.8:
            return None

        self._travel += abs(dx)
        step_dir = 1 if dx > 0 else -1
        min_turn = max(10.0, zone.width() * 0.12)

        if self._direction == 0:
            self._direction = step_dir
            self._segment = abs(dx)
        elif step_dir == self._direction:
            self._segment += abs(dx)
        else:
            if self._segment >= min_turn:
                self._reversals += 1
                self._direction = step_dir
                self._segment = abs(dx)
            else:
                self._segment = max(0.0, self._segment - abs(dx))

        min_travel = max(42.0, zone.width() * 0.55)
        if self._reversals >= 2 and self._travel >= min_travel:
            if now - self.last_triggered <= self.streak_window:
                self.streak += 1
            else:
                self.streak = 1
            self.last_triggered = now
            self.reset()
            return 'tease' if self.streak >= 3 else 'happy'
        return None


# ---------------------------------------------------------------------------
# Lightweight local quip catalogs (0 token, process-name / file-suffix only)
# ---------------------------------------------------------------------------

PET_HAPPY_LINES = (
    '呼呼…再摸两下也可以哦',
    '手感怎么样呀？',
    '嘿嘿，今天也在认真营业！',
    '唔…有点舒服是怎么回事',
    '好耶，收到摸头充能！',
    '贴贴～继续加油干活吧',
)

PET_TEASE_LINES = (
    '呀！发型都要被揉乱啦！',
    '再摸我可要出招了哦！',
    '喂喂，摸太久要收费的啦',
    '好啦好啦，知道你喜欢我啦',
)

GAME_PEEK_LINES = (
    '嘘…我就偷偷瞄一眼',
    '打得怎么样啦？我不出声',
    '悄悄探个头，不会被发现吧',
    '我在边上给你加油哦',
    '诶嘿，偷看一秒就缩回去',
)

GAME_STARTLED_LINES = (
    '呀！被发现了！',
    '溜了溜了～',
    '我什么都没看到！',
)

GAME_SUMMON_LINES = (
    '好吧，被你揪出来啦！',
    '回来上班咯～',
    '终于想起我啦！',
)

PROCESS_CATEGORIES = {
    'code': {
        'code.exe', 'cursor.exe', 'windsurf.exe', 'antigravity.exe', 'devenv.exe',
        'pycharm64.exe', 'idea64.exe', 'webstorm64.exe', 'clion64.exe',
        'rider64.exe', 'goland64.exe', 'zed.exe', 'sublime_text.exe',
    },
    'terminal': {
        'windowsterminal.exe', 'powershell.exe', 'pwsh.exe', 'cmd.exe',
        'mintty.exe', 'wezterm-gui.exe', 'alacritty.exe',
    },
    'browser': {
        'chrome.exe', 'msedge.exe', 'firefox.exe', 'brave.exe',
        'arc.exe', 'vivaldi.exe', 'opera.exe', '360chrome.exe',
    },
    'chat': {
        'wechat.exe', 'weixin.exe', 'qq.exe', 'tim.exe', 'feishu.exe',
        'lark.exe', 'dingtalk.exe', 'telegram.exe', 'discord.exe', 'slack.exe',
    },
    'office': {
        'winword.exe', 'excel.exe', 'powerpnt.exe', 'wps.exe', 'et.exe',
        'wpp.exe', 'obsidian.exe', 'notion.exe', 'typora.exe',
    },
    'design': {
        'photoshop.exe', 'illustrator.exe', 'afterfx.exe', 'premiere.exe',
        'jianyingpro.exe', 'capcut.exe', 'blender.exe', 'figma.exe', 'davinciresolve.exe',
    },
    'media': {
        'potplayermini64.exe', 'vlc.exe', 'mpv.exe', 'bilibili.exe',
        'cloudmusic.exe', 'qqmusic.exe', 'spotify.exe',
    },
    'game': {
        'steam.exe', 'steamwebhelper.exe', 'epicgameslauncher.exe',
        'genshinimpact.exe', 'starrail.exe', 'zenlesszonezero.exe',
        'league of legends.exe', 'cs2.exe', 'valorant-win64-shipping.exe',
        'dota2.exe', 'eldenring.exe', 'b1-win64-shipping.exe', 'minecraft.exe',
    },
}

WINDOW_QUIPS = {
    'code': (
        '又在敲代码啦，记得喝口水～',
        '这一段逻辑看起来很厉害的样子！',
        '有 bug 别急，慢慢排查总会好的',
    ),
    'terminal': (
        '黑框框里刷屏好快，看得我眼花啦',
        '终端大师上线！希望这次一遍过',
    ),
    'browser': (
        '是在查资料，还是在偷偷摸鱼呀？',
        '标签页是不是又开了一长排啦',
    ),
    'chat': (
        '叮咚～在跟谁聊天呢？',
        '回完消息别忘了回来找我玩呀',
    ),
    'office': (
        '写文档辛苦啦，记得随时 Ctrl+S 哦',
        '排版看着好认真，加油加油！',
    ),
    'design': (
        '哇，开始搞创作了吗？我也想围观！',
        '注意护眼呀，细节调太久会累的',
    ),
    'media': (
        '看片时间到？需要我开游戏模式躲边上吗',
        '好好放松一下吧，我在旁边乖乖待着',
    ),
    'game': (
        '要开游戏了吗？右键可以开「游戏模式」让我躲边上哦',
        '祝你这把顺风大捷！',
    ),
}


def classify_process_name(name):
    if not name:
        return None
    low = Path(str(name)).name.lower()
    for category, names in PROCESS_CATEGORIES.items():
        if low in names:
            return category
    return None


class WindowQuipEngine:
    """Rate-limited foreground category observer (process name only, no window titles)."""

    def __init__(self, cooldown=180.0, probability=0.38):
        self.cooldown = float(cooldown)
        self.probability = float(probability)
        self.last_category = None
        self.last_spoken_at = -999.0
        self.last_spoken_category = None
        self._pending_category = None
        self._pending_since = 0.0

    def observe(self, process_name, now, rand=random.random, choose=random.choice):
        category = classify_process_name(process_name)
        if category is None:
            self._pending_category = None
            return None
        if category != self._pending_category:
            self._pending_category = category
            self._pending_since = now
            return None
        # Require the user to stay in the newly focused app briefly before commenting.
        if now - self._pending_since < 3.0:
            return None
        if category == self.last_category:
            return None
        self.last_category = category
        if now - self.last_spoken_at < self.cooldown:
            return None
        if category == self.last_spoken_category and now - self.last_spoken_at < self.cooldown * 2.0:
            return None
        if rand() > self.probability:
            return None
        lines = WINDOW_QUIPS.get(category)
        if not lines:
            return None
        self.last_spoken_at = now
        self.last_spoken_category = category
        return category, choose(lines)


def read_foreground_process_name(own_pid=None):
    """Read only the foreground window's executable basename on Windows."""
    if sys.platform != 'win32':
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return None
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value or pid.value == (own_pid if own_pid is not None else os.getpid()):
            return None
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return None
        try:
            size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).name
        finally:
            kernel32.CloseHandle(handle)
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# Read-only desktop new-file classification & COM icon position lookup
# ---------------------------------------------------------------------------

IGNORED_EXACT_NAMES = {'desktop.ini', 'thumbs.db', '.ds_store'}
IGNORED_SUFFIXES = ('.tmp', '.crdownload', '.part', '.download', '.partial', '.opdownload', '.!ut')

FILE_EXTENSION_GROUPS = {
    'image': {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.svg', '.ico', '.heic', '.avif'},
    'archive': {'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz'},
    'doc': {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.txt', '.md', '.csv'},
    'code': {'.py', '.js', '.ts', '.tsx', '.jsx', '.json', '.yaml', '.yml', '.html', '.css', '.c', '.cpp', '.rs', '.go', '.java', '.sh', '.ps1'},
    'video': {'.mp4', '.mkv', '.mov', '.webm', '.avi', '.flv'},
    'audio': {'.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac'},
    'installer': {'.exe', '.msi', '.msix', '.bat', '.cmd', '.lnk'},
}

FILE_QUIPS = {
    'image': ('诶，新保存了一张图「{name}」，我凑近看看！', '哇，桌面上多了张图片「{name}」～'),
    'archive': ('又来一个压缩包「{name}」，里面藏着什么宝贝呀？', '看到新压缩包「{name}」啦，解压小心别铺满桌面哦'),
    'doc': ('新文档「{name}」落桌！今天也要努力搬砖吗？', '偷偷看一眼新文档「{name}」，放心我只看名字不乱翻～'),
    'code': ('桌面上冒出了代码文件「{name}」，是大作吗？', '新脚本「{name}」来啦，让我围观一下'),
    'video': ('新视频「{name}」到手，是刚做好的素材吗？', '桌面上多了个视频「{name}」，好想看看！'),
    'audio': ('新音频「{name}」，是好听的曲子吗？', '发现新声音文件「{name}」～'),
    'installer': ('新程序「{name}」出现，准备装什么新玩具呀？', '桌面上多了「{name}」，注意安全来源哦'),
    'folder': ('新文件夹「{name}」安家桌面啦，整齐第一步！', '新建了「{name}」，是要开始收拾桌面了吗？'),
    'other': ('诶？桌面上新来了个「{name}」，让我瞅瞅～', '发现新访客「{name}」，我过来围观一下！'),
}

FILE_DISCOVER_LINES = (
    '咦？桌面上好像多了新东西…',
    '嗯？那边是不是新来了文件？',
    '雷达启动！我过去瞅瞅桌面上多了啥～',
)

FILE_REACTION_LINES = (
    '哼，桌面又堆新东西了…',
    '这啥呀，看着就让人嫌弃～',
    '行吧行吧，回头记得收拾干净哦',
    '啧，桌面真是越来越热闹了呢',
)


def is_ignored_desktop_entry(name):
    low = str(name or '').strip().lower()
    if not low or low in IGNORED_EXACT_NAMES:
        return True
    if low.startswith(('~$', '.~', '~')):
        return True
    if any(low.endswith(sfx) for sfx in IGNORED_SUFFIXES):
        return True
    return False


def short_entry_name(name, limit=20):
    text = str(name or '').strip()
    if len(text) <= limit:
        return text
    stem = Path(text).stem
    suffix = Path(text).suffix
    keep = max(4, limit - len(suffix) - 1)
    return stem[:keep] + '…' + suffix


def classify_desktop_entry(path):
    p = Path(path)
    if p.is_dir():
        return 'folder'
    suffix = p.suffix.lower()
    for group, exts in FILE_EXTENSION_GROUPS.items():
        if suffix in exts:
            return group
    return 'other'


def file_peek_line(paths, choose=random.choice):
    paths = [Path(p) for p in paths]
    if not paths:
        return None
    if len(paths) >= 3:
        return choose((
            f'哇！桌面上一下子冒出 {len(paths)} 个新文件，热闹起来啦！',
            f'一下多了 {len(paths)} 个新文件，桌面要变百宝箱了哦',
        ))
    if len(paths) == 2:
        a = short_entry_name(paths[0].name, 14)
        b = short_entry_name(paths[1].name, 14)
        return f'桌面上新来了「{a}」和「{b}」，我过来瞅一眼～'
    target = paths[0]
    group = classify_desktop_entry(target)
    template = choose(FILE_QUIPS.get(group, FILE_QUIPS['other']))
    return template.format(name=short_entry_name(target.name))


def desktop_directory():
    """Return the user's real Desktop directory (compatible with OneDrive redirection)."""
    if sys.platform == 'win32':
        try:
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
                candidate = Path(buf.value)
                if candidate.is_dir():
                    return candidate
        except OSError:
            pass
    fallback = Path.home() / 'Desktop'
    return fallback if fallback.is_dir() else None


class _GUID(ctypes.Structure):
    _fields_ = [
        ('Data1', wintypes.DWORD),
        ('Data2', wintypes.WORD),
        ('Data3', wintypes.WORD),
        ('Data4', ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, value):
        import uuid
        u = uuid.UUID(value)
        g = cls()
        g.Data1 = u.time_low
        g.Data2 = u.time_mid
        g.Data3 = u.time_hi_version
        g.Data4[:] = u.bytes[8:]
        return g


class _VARIANT_EMPTY(ctypes.Structure):
    _fields_ = [('vt', wintypes.WORD), ('r1', wintypes.WORD), ('r2', wintypes.WORD), ('r3', wintypes.WORD), ('p1', ctypes.c_void_p), ('p2', ctypes.c_void_p)]


def find_desktop_icon_screen_pos(filename):
    """Best-effort read-only desktop icon screen coordinates via official Windows Shell COM.

    Uses IShellWindows(SWC_DESKTOP) -> IServiceProvider -> IShellBrowser -> IFolderView
    with zero cross-process memory injection into explorer.exe. Returns (x, y) in
    physical screen pixels or None if unavailable (e.g., third-party desktop organizer).
    """
    if sys.platform != 'win32' or not filename:
        return None
    target_norm = str(filename).casefold()
    target_stem = Path(str(filename)).stem.casefold()

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32

    coinit = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    need_uninit = coinit in (0, 1)

    CLSID_ShellWindows = _GUID.from_str('{9BA05972-F6A8-11CF-A442-00A0C90A8F39}')
    IID_IShellWindows = _GUID.from_str('{85CB6900-4D95-11CF-960C-0080C7F4EE85}')
    IID_IServiceProvider = _GUID.from_str('{6D5140C1-7436-11CE-8034-00AA006009FA}')
    SID_STopLevelBrowser = _GUID.from_str('{4C96BE40-915C-11CF-99D3-00AA004AE837}')
    IID_IShellBrowser = _GUID.from_str('{000214E2-0000-0000-C000-000000000046}')
    IID_IFolderView = _GUID.from_str('{CDE725B0-CCC9-4519-917E-325D72FAB4CE}')
    IID_IShellFolder = _GUID.from_str('{000214E6-0000-0000-C000-000000000046}')

    def vtbl_fn(ptr, index, restype, *argtypes):
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])

    def release(ptr):
        if ptr and ptr.value:
            try:
                vtbl_fn(ptr, 2, wintypes.ULONG)(ptr)
            except Exception:
                pass

    sw = ctypes.c_void_p()
    disp = ctypes.c_void_p()
    sp = ctypes.c_void_p()
    browser = ctypes.c_void_p()
    shell_view = ctypes.c_void_p()
    folder_view = ctypes.c_void_p()
    shell_folder = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_ShellWindows), None, 0x4,  # CLSCTX_LOCAL_SERVER
            ctypes.byref(IID_IShellWindows), ctypes.byref(sw),
        )
        if hr != 0 or not sw.value:
            return None

        # IShellWindows::FindWindowSW (vtable index 15: IUnknown 0..2, IDispatch 3..6, IShellWindows 7..15)
        empty1 = _VARIANT_EMPTY()
        empty2 = _VARIANT_EMPTY()
        hwnd_out = wintypes.LONG(0)
        find_sw = vtbl_fn(
            sw, 15, ctypes.c_long,
            ctypes.POINTER(_VARIANT_EMPTY), ctypes.POINTER(_VARIANT_EMPTY),
            ctypes.c_int, ctypes.POINTER(wintypes.LONG), ctypes.c_int, ctypes.POINTER(ctypes.c_void_p),
        )
        # SWC_DESKTOP = 0x8, SWFO_NEEDDISPATCH = 0x1
        hr = find_sw(sw, ctypes.byref(empty1), ctypes.byref(empty2), 0x8, ctypes.byref(hwnd_out), 0x1, ctypes.byref(disp))
        if hr != 0 or not disp.value:
            return None

        # IUnknown::QueryInterface -> IServiceProvider
        qi = vtbl_fn(disp, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        if qi(disp, ctypes.byref(IID_IServiceProvider), ctypes.byref(sp)) != 0 or not sp.value:
            return None

        # IServiceProvider::QueryService (index 3) -> IShellBrowser
        qs = vtbl_fn(sp, 3, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        if qs(sp, ctypes.byref(SID_STopLevelBrowser), ctypes.byref(IID_IShellBrowser), ctypes.byref(browser)) != 0 or not browser.value:
            return None

        # IShellBrowser::QueryActiveShellView (index 15)
        qasv = vtbl_fn(browser, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
        if qasv(browser, ctypes.byref(shell_view)) != 0 or not shell_view.value:
            return None

        # IShellView::GetWindow (index 3) for ClientToScreen origin
        sv_hwnd = wintypes.HWND(0)
        get_win = vtbl_fn(shell_view, 3, ctypes.c_long, ctypes.POINTER(wintypes.HWND))
        get_win(shell_view, ctypes.byref(sv_hwnd))
        lv_hwnd = user32.FindWindowExW(sv_hwnd.value, None, 'SysListView32', None) if sv_hwnd.value else 0
        anchor_hwnd = lv_hwnd or sv_hwnd.value

        # QueryInterface -> IFolderView
        qi_sv = vtbl_fn(shell_view, 0, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        if qi_sv(shell_view, ctypes.byref(IID_IFolderView), ctypes.byref(folder_view)) != 0 or not folder_view.value:
            return None

        # IFolderView::GetFolder (index 5) -> IShellFolder
        get_folder = vtbl_fn(folder_view, 5, ctypes.c_long, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        if get_folder(folder_view, ctypes.byref(IID_IShellFolder), ctypes.byref(shell_folder)) != 0 or not shell_folder.value:
            return None

        # IFolderView::ItemCount (index 7, SVGIO_ALLVIEW=2)
        count = ctypes.c_int(0)
        item_count = vtbl_fn(folder_view, 7, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_int))
        if item_count(folder_view, 2, ctypes.byref(count)) != 0 or count.value <= 0:
            return None

        # IFolderView::Item (index 6) and GetItemPosition (index 11)
        get_item = vtbl_fn(folder_view, 6, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))
        get_pos = vtbl_fn(folder_view, 11, ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.POINT))

        # IShellFolder::GetDisplayNameOf (index 11)
        class _STRRET(ctypes.Structure):
            _fields_ = [('uType', wintypes.UINT), ('data', ctypes.c_byte * 264)]

        get_name = vtbl_fn(shell_folder, 11, ctypes.c_long, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_STRRET))
        strret_to_buf = ctypes.windll.shlwapi.StrRetToBufW
        strret_to_buf.argtypes = [ctypes.POINTER(_STRRET), ctypes.c_void_p, wintypes.LPWSTR, wintypes.UINT]
        strret_to_buf.restype = ctypes.c_long
        shell32.ILFree.argtypes = [ctypes.c_void_p]

        name_buf = ctypes.create_unicode_buffer(260)
        matched_pos = None
        for idx in range(min(count.value, 400)):
            pidl = ctypes.c_void_p()
            if get_item(folder_view, idx, ctypes.byref(pidl)) != 0 or not pidl.value:
                continue
            try:
                # SHGDN_FORPARSING | SHGDN_INFOLDER = 0x8001
                sr = _STRRET()
                label = ''
                if get_name(shell_folder, pidl, 0x8001, ctypes.byref(sr)) == 0:
                    if strret_to_buf(ctypes.byref(sr), pidl, name_buf, 260) == 0:
                        label = name_buf.value
                low = label.casefold()
                if low == target_norm or low == target_stem or Path(label).name.casefold() == target_norm:
                    pt = wintypes.POINT()
                    if get_pos(folder_view, pidl, ctypes.byref(pt)) == 0:
                        if anchor_hwnd:
                            user32.ClientToScreen(anchor_hwnd, ctypes.byref(pt))
                        matched_pos = (int(pt.x), int(pt.y))
                        break
            finally:
                shell32.ILFree(pidl)
        return matched_pos
    except Exception:
        return None
    finally:
        for ptr in (shell_folder, folder_view, shell_view, browser, sp, disp, sw):
            release(ptr)
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Floating interaction hint bubble (shares HintBubble theme & outline styling)
# ---------------------------------------------------------------------------

class InteractionHint(HintBubble):
    """Short-lived speech bubble near the pet silhouette for fun interactions."""

    PAD_X = 14
    PAD_Y = 9
    MAX_TEXT_W = 228

    def __init__(self, pet):
        super().__init__()
        self.pet = weakref.proxy(pet)
        self._text = ''
        self._expiry = QTimer(self)
        self._expiry.setSingleShot(True)
        self._expiry.timeout.connect(self.clear)

    def show_line(self, text, ms=3800):
        text = str(text or '').strip()
        if not text:
            return
        self._text = text
        self._expiry.start(max(1200, int(ms)))
        self.follow()

    def clear(self, immediate=False):
        self._expiry.stop()
        self._text = ''
        self.dismiss(immediate=immediate)

    def _text_font(self):
        return ui_font(12)

    def hint_size(self):
        from PySide6.QtGui import QFontMetrics
        metrics = QFontMetrics(self._text_font())
        text = str(self.title or self._text or '')
        single_w = metrics.horizontalAdvance(text) + 2
        if single_w <= self.MAX_TEXT_W:
            width = max(72, single_w + self.PAD_X * 2 + 4)
            height = metrics.height() + self.PAD_Y * 2 + 8
            return width, height
        flags = Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft
        br = metrics.boundingRect(QRect(0, 0, self.MAX_TEXT_W, 1000), flags, text)
        width = min(self.MAX_TEXT_W, max(72, br.width() + 2)) + self.PAD_X * 2 + 4
        height = br.height() + self.PAD_Y * 2 + 8
        return width, height

    def outline(self):
        origin = self.motion_origin
        if self.motion_side and origin is not None:
            left = origin.x() < self.width() / 2.0
            body = QRectF(self.rect()).adjusted(6 if left else 1, 1, -1 if left else -6, -1)
            x = body.left() if left else body.right()
            y = max(14.0, min(self.height() - 14.0, origin.y()))
            arrow = QPainterPath()
            arrow.moveTo(x, y - 4)
            arrow.lineTo(x + (-5 if left else 5), y)
            arrow.lineTo(x, y + 4)
            arrow.closeSubpath()
            shape = QPainterPath()
            shape.addRoundedRect(body, 11, 11)
            return body, shape.united(arrow)
        if origin is not None:
            self.tip_x = max(14.0, min(self.width() - 14.0, origin.x()))
        body = QRectF(1, 6 if self.below else 1, self.width() - 2, self.height() - 7)
        shape = QPainterPath()
        shape.addRoundedRect(body, 11, 11)
        arrow = QPainterPath()
        edge = body.top() if self.below else body.bottom()
        arrow.moveTo(self.tip_x - 4, edge)
        arrow.lineTo(self.tip_x, edge - 5 if self.below else edge + 5)
        arrow.lineTo(self.tip_x + 4, edge)
        arrow.closeSubpath()
        return body, shape.united(arrow)

    def paintEvent(self, event):
        from PySide6.QtGui import QFontMetrics
        p = QPainter(self)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.GlobalColor.transparent)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        if not self.apply_motion(p):
            p.end()
            return
        body, shape = self.outline()
        self.paint_shell(p, shape)
        font = self._text_font()
        p.setFont(font)
        p.setPen(QColor(theme_color(INK)))
        text_rect = body.adjusted(self.PAD_X, self.PAD_Y - 1, -self.PAD_X, -(self.PAD_Y - 1))
        multiline = QFontMetrics(font).horizontalAdvance(self.title) > text_rect.width() + 1
        align = (Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap) if multiline else (Qt.AlignmentFlag.AlignCenter)
        p.drawText(text_rect, align, self.title)
        p.end()

    def follow(self):
        pet = self.pet
        if not self._text or not pet.isVisible():
            if self.isVisible():
                self.dismiss(immediate=True)
            return
        screen = pet.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        canvas = QRectF(pet.rect())
        dock = getattr(pet, 'edge_dock', None)
        bounds = dock.frame_bounds(canvas) if dock else QRectF()
        if bounds.isEmpty():
            bounds = QRectF(canvas.width() * 0.25, canvas.height() * 0.15, canvas.width() * 0.5, canvas.height() * 0.7)
        anchor = pet.frame_transform(canvas).mapRect(bounds).intersected(canvas).toAlignedRect().translated(pet.pos())
        if anchor.isEmpty():
            anchor = QRect(pet.pos(), pet.size()).intersected(area)
        if anchor.isEmpty():
            self.dismiss(immediate=True)
            return
        self.title = self._text
        self.subtitle = ''
        width, height = self.hint_size()
        from public_status import bubble_position
        card = pet.bubble.frameGeometry() if getattr(pet, 'bubble', None) and pet.bubble.isVisible() else QRect()
        task_hint = getattr(pet, '_task_hint', None)
        task_rect = task_hint.frameGeometry() if task_hint is not None and task_hint.isVisible() else QRect()
        obstacles = [r for r in (card, task_rect) if not r.isEmpty()]
        # Pick a placement around the character silhouette that avoids both the
        # status card/orb and any visible Codex/Antigravity task hint.
        gap = 8
        cx = max(area.left() + 2, min(anchor.center().x() - width // 2, area.right() - width - 1))
        cy = max(area.top() + 2, min(anchor.center().y() - height // 2, area.bottom() - height - 1))
        candidates = [
            QRect(cx, anchor.top() - gap - height, width, height),
            QRect(cx, anchor.bottom() + gap + 1, width, height),
            QRect(anchor.left() - gap - width, cy, width, height),
            QRect(anchor.right() + gap + 1, cy, width, height),
        ]
        target = None
        for rect in candidates:
            if area.contains(rect) and not any(rect.intersects(obs) for obs in obstacles):
                target = rect
                break
        if target is None:
            avoid = card
            if not task_rect.isEmpty():
                avoid = task_rect if avoid.isEmpty() else avoid.united(task_rect)
            target = bubble_position(avoid if not avoid.isEmpty() else anchor, anchor, (width, height), area, near_anchor=True)
            if not task_rect.isEmpty() and target.intersects(task_rect):
                # Never visually overlap an active Codex/Antigravity task hint.
                self.dismiss(immediate=True)
                return
        self.present(self._text, '', anchor, screen, owner=pet, geometry=target, initial_level=1.0)


# ---------------------------------------------------------------------------
# Game-mode edge glow bar and "揪出来" summon button
# ---------------------------------------------------------------------------

class EdgeGlowBar(QWidget):
    """Thin glowing strip along the screen edge while the pet is hiding in game mode."""

    def __init__(self, pet):
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTransparentForInput
        )
        super().__init__(None, flags)
        self.pet = weakref.proxy(pet)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.side = 'right'
        self._phase = 0.0
        self._pulse = QTimer(self)
        self._pulse.setInterval(80)
        self._pulse.timeout.connect(self._step)
        self.setFixedSize(10, 62)
        self.hide()

    def activate(self, side, anchor_y, area):
        self.side = side
        x = area.left() if side == 'left' else area.right() - self.width() + 1
        y = max(area.top() + 12, min(int(anchor_y) - self.height() // 2, area.bottom() - self.height() - 12))
        self.move(x, y)
        if not self.isVisible():
            self.show()
            self.raise_()
        if motion_enabled():
            if not self._pulse.isActive():
                self._pulse.start()
        else:
            self._pulse.stop()
            self._phase = 0.5
        self.update()

    def deactivate(self):
        self._pulse.stop()
        if self.isVisible():
            self.hide()

    def _step(self):
        if not self.isVisible():
            self._pulse.stop()
            return
        self._phase = (self._phase + 0.14) % (math.pi * 2.0)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        wave = 0.45 + 0.45 * (0.5 + 0.5 * math.sin(self._phase))
        glow = QColor(theme_color(PRIMARY))
        glow.setAlphaF(0.28 * wave)
        core = QColor(theme_color(PRIMARY))
        core.setAlphaF(0.85 * wave)
        outer = QRectF(0, 3, 8, self.height() - 6) if self.side == 'left' else QRectF(self.width() - 8, 3, 8, self.height() - 6)
        inner = QRectF(0, 7, 4, self.height() - 14) if self.side == 'left' else QRectF(self.width() - 4, 7, 4, self.height() - 14)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawRoundedRect(outer, 4, 4)
        painter.setBrush(core)
        painter.drawRoundedRect(inner, 2, 2)
        painter.end()


class SummonButton(QWidget):
    """Compact floating '揪出来' button shown when hovering the edge glow bar."""

    summonClicked = Signal()

    def __init__(self, pet):
        flags = (
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(None, flags)
        self.pet = weakref.proxy(pet)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        self.button = QPushButton('揪出来', self)
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.setFixedHeight(28)
        self.button.clicked.connect(self.summonClicked.emit)
        layout.addWidget(self.button)
        self._apply_style()
        self.adjustSize()
        self.hide()

    def _apply_style(self):
        surface = theme_color(SURFACE)
        border = theme_color(BORDER)
        primary = theme_color(PRIMARY)
        selected = theme_color(SELECTED)
        self.button.setStyleSheet(
            f'QPushButton{{{FONT_CSS}font-size:12px;font-weight:600;'
            f'background:{surface};color:{primary};border:1px solid {border};'
            f'border-radius:14px;padding:0 12px;}}'
            f'QPushButton:hover{{background:{selected};}}'
            f'QPushButton:pressed{{background:{border};}}'
        )

    def show_near(self, side, anchor_rect, area):
        self._apply_style()
        self.adjustSize()
        w, h = self.width(), self.height()
        if side == 'left':
            x = min(area.right() - w - 4, max(area.left() + 8, anchor_rect.right() + 10))
        else:
            x = max(area.left() + 4, min(area.right() - w - 8, anchor_rect.left() - w - 10))
        y = max(area.top() + 8, min(anchor_rect.center().y() - h // 2, area.bottom() - h - 8))
        self.move(x, y)
        if not self.isVisible():
            self.show()
            self.raise_()


# ---------------------------------------------------------------------------
# Game-mode hide-and-seek controller
# ---------------------------------------------------------------------------

def game_hide_pose(canvas, side, amount, dedicated=False):
    """Compute QTransform for hiding/peeking on the left or right screen edge."""
    t = QTransform()
    if not side or amount <= 0.0:
        return t
    sign = -1.0 if side == 'left' else 1.0
    a = max(0.0, min(1.05, float(amount)))
    if dedicated:
        # Dedicated peek clips already depict the peeking posture; slide cleanly horizontally.
        t.translate(sign * canvas.width() * 0.96 * a, 0.0)
        return t
    c = canvas.center()
    # Gentle tilt while peeking, sliding completely off-canvas at amount=1.0.
    tilt = min(1.0, a * 1.15) * 52.0
    shift_x = sign * canvas.width() * (0.58 * a + 0.44 * max(0.0, a - 0.45) / 0.55)
    t.translate(c.x() + shift_x, c.y())
    t.rotate(-sign * tilt)
    t.translate(-c.x(), -c.y())
    return t


class GameHideController(QObject):
    """Hide on screen edge, randomly peek out, shy away on hover, or summon back."""

    def __init__(self, pet, hub):
        super().__init__(pet)
        self.pet = pet
        self.hub = hub
        self.active = False
        self.phase = 'off'  # off | hiding | peeking | startled | summon_ready
        self.side = None
        self.amount = 0.0
        self.dedicated_peek = False
        self.dedicated_peek_side = 'right'
        self._saved_pos = None
        self._saved_facing = 1
        self._last_startle_line = -999.0
        self._edge_hover_since = None
        self._summon_away_since = None
        self._closed = False

        self._glow = None
        self._summon = None

        self.anim = QVariantAnimation(self)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.anim.valueChanged.connect(self._on_anim)

        self.peek_timer = QTimer(self)
        self.peek_timer.setSingleShot(True)
        self.peek_timer.timeout.connect(self._on_peek_timer)

        self.cursor_timer = QTimer(self)
        self.cursor_timer.setInterval(120)
        self.cursor_timer.timeout.connect(self._poll_cursor)

    @property
    def glow(self):
        if self._glow is None and not self._closed:
            self._glow = EdgeGlowBar(self.pet)
        return self._glow

    @property
    def summon(self):
        if self._summon is None and not self._closed:
            self._summon = SummonButton(self.pet)
            self._summon.summonClicked.connect(lambda: self.exit(restore_pos=True, announce=True))
        return self._summon

    def should_pass_through(self):
        return self.active and self.phase in ('hiding', 'peeking', 'startled')

    def mirror_override(self):
        if not self.active or not self.dedicated_peek or self.phase not in ('peeking', 'summon_ready'):
            return None
        return self.side != self.dedicated_peek_side

    def transform(self, canvas):
        if not self.active and self.amount <= 0.0:
            return QTransform()
        return game_hide_pose(canvas, self.side, self.amount, dedicated=self.dedicated_peek)

    def enter(self):
        p = self.pet
        if self._closed or self.active:
            return bool(self.active)
        if p._materials_missing or not p.settings.get('character_visible', True):
            return False
        screen = p.screen() or QApplication.primaryScreen()
        if screen is None:
            return False
        area = screen.availableGeometry()
        p.stop_walk()
        p.throwing = False
        p.sustained.cancel()
        p.continuous.clear()
        p.restore_square_surface()
        if getattr(p, 'edge_dock', None):
            p.edge_dock.clear(immediate=True, update_panel=False)
        self._saved_pos = QPoint(p.pos())
        self._saved_facing = p.walk_direction
        center_x = p.x() + p.width() / 2.0
        self.side = 'left' if (center_x - area.left()) <= (area.right() - center_x) else 'right'
        x = area.left() if self.side == 'left' else max(area.left(), area.right() - p.width() + 1)
        y = max(area.top() + 8, min(p.y(), max(area.top() + 8, area.bottom() - p.height() - 8)))
        p.move(x, y)

        self.active = True
        self.phase = 'hiding'
        self._edge_hover_since = None
        self._summon_away_since = None
        self.hub._clear_inspect_pipeline()
        self.hub.lock.acquire('game_hide', 0.0, time.monotonic(), force=True)
        # Hide attached panel (card / minimal floating ball / report) temporarily without touching saved settings['bubble'].
        if not p.settings.get('panel_detached') and p.bubble.panel_page == 'status':
            if p.bubble.isVisible():
                p.bubble.hide()
            if getattr(p.bubble, 'report', None) and p.bubble.report.isVisible():
                p.bubble.report.hide()
        self.hub.clear_hint(immediate=True)
        self._select_peek_clip(play_now=False)
        self._sync_pass_through()
        self._animate_to(1.0, 260)
        self._update_glow(area)
        if getattr(p, '_task_hint', None):
            p._task_hint.follow()
        self.cursor_timer.start()
        self.peek_timer.start(1800)  # First cheeky peek soon after entering
        return True

    def exit(self, restore_pos=True, announce=False):
        if not self.active and self.amount <= 0.0:
            return
        p = self.pet
        self.peek_timer.stop()
        self.cursor_timer.stop()
        self.anim.stop()
        if self._glow is not None:
            self._glow.deactivate()
        if self._summon is not None:
            self._summon.hide()
        self.active = False
        self.phase = 'off'
        self.amount = 0.0
        self.dedicated_peek = False
        self._edge_hover_since = None
        self._summon_away_since = None
        self.hub.lock.release('game_hide')
        self._sync_pass_through()
        if restore_pos and self._saved_pos is not None:
            p.move(p.constrained_position(self._saved_pos))
        p.walk_direction = self._saved_facing
        p.gate.state = 'idle'
        if announce and p.isVisible():
            item, _ = resolve_interaction_action(p.manifest, 'pet_happy')
            if item:
                p.play(item, 'interact')
            self.hub.hint.show_line(random.choice(GAME_SUMMON_LINES), 3400)
        elif p.isVisible():
            p.idle()
        p.apply_surface_visibility()
        p.update()
        p.position_bubble()
        if getattr(p, '_task_hint', None):
            p._task_hint.follow()

    def toggle(self):
        if self.active:
            self.exit(restore_pos=True, announce=True)
        else:
            self.enter()

    def reconcile(self):
        if self._closed or not self.active:
            return
        p = self.pet
        visible = p.isVisible() and not p._desktop_hidden and not p._fullscreen_yielded and p.settings.get('character_visible', True)
        if not visible:
            self.peek_timer.stop()
            self.cursor_timer.stop()
            self.anim.stop()
            if self._glow is not None:
                self._glow.deactivate()
            if self._summon is not None:
                self._summon.hide()
            return
        screen = p.screen() or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            x = area.left() if self.side == 'left' else max(area.left(), area.right() - p.width() + 1)
            y = max(area.top() + 8, min(p.y(), max(area.top() + 8, area.bottom() - p.height() - 8)))
            if p.pos() != QPoint(x, y):
                p.move(x, y)
            self._update_glow(area)
        if not self.cursor_timer.isActive():
            self.cursor_timer.start()
        if self.phase == 'hiding' and not self.peek_timer.isActive():
            self.peek_timer.start(random.randint(45000, 120000))

    def _select_peek_clip(self, play_now=True):
        p = self.pet
        item, dedicated = resolve_interaction_action(p.manifest, 'peek')
        self.dedicated_peek = bool(dedicated)
        self.dedicated_peek_side = str((item or {}).get('peekSide') or 'right')
        if play_now and item and p.isVisible():
            p.gate.state = 'idle'
            p.play(item, 'interact')

    def _update_glow(self, area):
        p = self.pet
        if not self._closed and self.active and p.isVisible() and not p._desktop_hidden and not p._fullscreen_yielded:
            self.glow.activate(self.side, p.y() + p.height() // 2, area)
        elif self._glow is not None:
            self._glow.deactivate()

    def _sync_pass_through(self):
        if hasattr(self.pet, 'sync_mouse_through'):
            self.pet.sync_mouse_through()

    def _animate_to(self, target, duration_ms=260):
        self.anim.stop()
        target = float(target)
        if not motion_enabled() or not self.pet.isVisible():
            self._on_anim(target)
            return
        self.anim.setDuration(max(60, int(duration_ms)))
        self.anim.setStartValue(self.amount)
        self.anim.setEndValue(target)
        self.anim.start()

    def _on_anim(self, value):
        if self._closed:
            return
        self.amount = float(value)
        self.pet.update()
        if self.hub._hint is not None and self.hub._hint.isVisible():
            self.hub._hint.follow()

    def _on_peek_timer(self):
        if not self.active or not self.pet.isVisible():
            return
        if self.phase == 'hiding':
            self.start_peek()
        elif self.phase == 'peeking':
            self.retreat_to_hide(startled=False)

    def start_peek(self, depth=None, line=True):
        if self._closed or not self.active:
            return
        self.phase = 'peeking'
        if self._summon is not None:
            self._summon.hide()
        self._sync_pass_through()
        self._select_peek_clip(play_now=True)
        # Dedicated clips are already anchored flush to the canvas edge:
        # depth 0.0 shows full hands-on-edge peek, 0.08-0.14 shows a shyer half-face peek.
        if depth is None:
            depth = random.uniform(0.0, 0.12) if self.dedicated_peek else random.uniform(0.50, 0.64)
        self._animate_to(depth, 340)
        if line and random.random() < 0.75:
            QTimer.singleShot(280, self, lambda: self.hub.hint.show_line(random.choice(GAME_PEEK_LINES), 3400) if not self._closed and self.active and self.phase == 'peeking' else None)
        self.peek_timer.start(random.randint(5200, 8200))

    def retreat_to_hide(self, startled=False):
        if self._closed or not self.active:
            return
        self.phase = 'startled' if startled else 'hiding'
        if self._summon is not None:
            self._summon.hide()
        self._sync_pass_through()
        self._animate_to(1.0, 150 if startled else 280)
        now = time.monotonic()
        if startled and now - self._last_startle_line >= 8.0:
            self._last_startle_line = now
            self.hub.hint.show_line(random.choice(GAME_STARTLED_LINES), 2000)
        elif not startled:
            self.hub.clear_hint()
        if startled:
            QTimer.singleShot(220, self, self._finish_startle)
        else:
            self.peek_timer.start(random.randint(45000, 120000))

    def _finish_startle(self):
        if not self._closed and self.active and self.phase == 'startled':
            self.phase = 'hiding'
            self.peek_timer.start(random.randint(45000, 120000))

    def _visible_anchor(self, target_amount=None):
        p = self.pet
        canvas = QRectF(p.rect())
        dock = getattr(p, 'edge_dock', None)
        bounds = dock.frame_bounds(canvas) if dock else QRectF()
        if bounds.isEmpty():
            if self.side == 'left':
                bounds = QRectF(0.0, canvas.height() * 0.15, canvas.width() * 0.45, canvas.height() * 0.70)
            else:
                bounds = QRectF(canvas.width() * 0.55, canvas.height() * 0.15, canvas.width() * 0.45, canvas.height() * 0.70)
        t = QTransform()
        if p.is_mirrored():
            t.translate(canvas.x() * 2 + canvas.width(), 0)
            t.scale(-1, 1)
        amt = self.amount if target_amount is None else float(target_amount)
        t = t * game_hide_pose(canvas, self.side, amt, dedicated=self.dedicated_peek)
        mapped = t.mapRect(bounds).intersected(canvas).toAlignedRect()
        if mapped.isEmpty():
            return QRect(p.pos(), p.size())
        return mapped.translated(p.pos())

    def enter_summon_ready(self):
        if self._closed or not self.active:
            return
        p = self.pet
        self.phase = 'summon_ready'
        self.peek_timer.stop()
        self._summon_away_since = None
        self._sync_pass_through()
        self._select_peek_clip(play_now=True)
        target = 0.0 if self.dedicated_peek else 0.28
        self._animate_to(target, 220)
        screen = p.screen() or QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            anchor = self._visible_anchor(target_amount=target).intersected(area)
            if anchor.isEmpty():
                anchor = QRect(p.pos(), p.size()).intersected(area)
            self.summon.show_near(self.side, anchor, area)

    def _poll_cursor(self):
        if self._closed or not self.active or not self.pet.isVisible():
            return
        p = self.pet
        if p.dragging:
            # Dragging the pet out immediately exits game mode cleanly.
            self.exit(restore_pos=False, announce=False)
            return
        pos = QCursor.pos()
        now = time.monotonic()
        glow_zone = self._glow.frameGeometry().adjusted(-14, -18, 14, 18) if self._glow is not None and self._glow.isVisible() else QRect()

        if self.phase == 'peeking':
            pet_zone = self._visible_anchor().adjusted(-20, -20, 20, 20)
            if pet_zone.contains(pos) and not glow_zone.contains(pos):
                self.retreat_to_hide(startled=True)
                return

        if self.phase in ('hiding', 'peeking'):
            if glow_zone.contains(pos):
                if self._edge_hover_since is None:
                    self._edge_hover_since = now
                elif now - self._edge_hover_since >= 0.25:
                    self._edge_hover_since = None
                    self.enter_summon_ready()
            else:
                self._edge_hover_since = None
        elif self.phase == 'summon_ready':
            summon_rect = self._summon.frameGeometry() if self._summon is not None and self._summon.isVisible() else QRect()
            safe_zone = self._visible_anchor().united(summon_rect).united(glow_zone).adjusted(-18, -18, 18, 18)
            if safe_zone.contains(pos):
                self._summon_away_since = None
            else:
                if self._summon_away_since is None:
                    self._summon_away_since = now
                elif now - self._summon_away_since >= 1.25:
                    self._summon_away_since = None
                    self.retreat_to_hide(startled=False)

    def shutdown(self):
        self._closed = True
        self.active = False
        self.phase = 'off'
        self.peek_timer.stop()
        self.cursor_timer.stop()
        self.anim.stop()
        if self._glow is not None:
            glow = self._glow
            self._glow = None
            glow.deactivate()
            glow.deleteLater()
        if self._summon is not None:
            summon = self._summon
            self._summon = None
            summon.hide()
            summon.deleteLater()


# ---------------------------------------------------------------------------
# Unified FunInteractions controller attached to DesktopPet
# ---------------------------------------------------------------------------

class FunInteractions(QObject):
    """Orchestrate head-pat, window quips, game-mode hide, and read-only file peek."""

    iconPosReady = Signal(object, object)  # (paths_list, pos_or_none)

    def __init__(self, pet):
        super().__init__(pet)
        self.pet = pet
        self.lock = InteractionLock()
        self.head_pat = HeadPatTracker()
        self.window_quips = WindowQuipEngine()
        self._hint = None
        self._closed = False
        self.game_hide = GameHideController(pet, self)

        self._desktop_dir = None
        self._known_desktop_entries = set()
        self._pending_new_files = []
        self._last_file_peek_at = -999.0
        self._discover_pending = None  # (tx, ty, bounds, paths, face, return_pos, dist)
        self._discover_timer = QTimer(self)
        self._discover_timer.setSingleShot(True)
        self._discover_timer.timeout.connect(self._begin_pending_inspect_walk)
        self._inspect_arrival_pending = None  # (paths, facing_dir, return_pos_or_none)
        self._reaction_pending = None  # (reaction_item, return_pos_or_none)
        self._reaction_timer = QTimer(self)
        self._reaction_timer.setSingleShot(True)
        self._reaction_timer.timeout.connect(self._run_inspect_reaction)
        self._reaction_chance = 0.45
        self._inspect_returning = False
        self._return_timer = QTimer(self)
        self._return_timer.setSingleShot(True)
        self._return_timer.timeout.connect(self._start_return_walk)
        self._return_target = None

        self._watcher = None

        self._file_debounce = QTimer(self)
        self._file_debounce.setSingleShot(True)
        self._file_debounce.setInterval(1200)
        self._file_debounce.timeout.connect(self._flush_new_files)

        self._window_timer = QTimer(self)
        self._window_timer.setInterval(3000)
        self._window_timer.timeout.connect(self._poll_foreground_window)

        self.iconPosReady.connect(self._apply_file_peek)

    @property
    def hint(self):
        if self._hint is None and not self._closed:
            self._hint = InteractionHint(self.pet)
        return self._hint

    def clear_hint(self, immediate=False):
        if self._hint is not None:
            self._hint.clear(immediate=immediate)

    # --- Settings & visibility lifecycle ---

    def _enabled(self, key=None):
        s = getattr(self.pet, 'settings', {})
        if not s.get('fun_interactions', True):
            return False
        if key is None:
            return True
        return bool(s.get(key, True))

    def _pet_visible_for_interactions(self):
        p = self.pet
        return (
            not getattr(p, '_materials_missing', False)
            and p.settings.get('character_visible', True)
            and not getattr(p, '_desktop_hidden', False)
            and not getattr(p, '_fullscreen_yielded', False)
            and p.isVisible()
        )

    def _passive_allowed(self, now):
        p = self.pet
        if not self._pet_visible_for_interactions():
            return False
        if self.game_hide.active:
            return False
        if p.dragging or p.throwing or p.walking:
            return False
        if getattr(p, 'edge_dock', None) and p.edge_dock.active:
            return False
        if getattr(p, 'settings_dialog', None) and p.settings_dialog.isVisible():
            return False
        if p.bubble.panel_page != 'status':
            return False
        if p.gate.state in ('drag', 'throw', 'task', 'landing', 'click'):
            return False
        busy = p.bubble.status_indicator.is_busy()
        if busy and (p.settings.get('talk_quiet', True) or p.reactions.busy(now)):
            return False
        return self.lock.level(now) <= LOCK_LEVELS['file_peek']

    def configure(self):
        if self._closed:
            return
        p = self.pet
        visible = self._pet_visible_for_interactions()
        head_on = visible and self._enabled('pet_head_pat') and not self.game_hide.active
        p.setMouseTracking(head_on)
        if not head_on:
            self.head_pat.reset()

        quip_on = visible and self._enabled('pet_window_quip') and not self.game_hide.active
        if quip_on:
            if not self._window_timer.isActive():
                self._window_timer.start()
        else:
            self._window_timer.stop()

        file_on = visible and self._enabled('pet_file_peek') and not self.game_hide.active
        if file_on:
            self._start_file_watch()
        else:
            self._stop_file_watch()

        self.game_hide.reconcile()
        if not visible:
            self.clear_hint(immediate=True)
            self._clear_inspect_pipeline()

    # --- Head pat interaction ---

    def on_mouse_move(self, pos):
        if not self._enabled('pet_head_pat') or not self._pet_visible_for_interactions():
            return
        p = self.pet
        if self.game_hide.active or p.dragging or p.throwing or p._pointer_pressed:
            self.head_pat.reset()
            return
        if getattr(p, 'edge_dock', None) and p.edge_dock.active:
            self.head_pat.reset()
            return
        if p.gate.state in ('drag', 'throw', 'task'):
            self.head_pat.reset()
            return
        x, y = float(pos.x()), float(pos.y())
        if not p.alpha_hit(int(x), int(y)):
            self.head_pat.reset()
            return
        canvas = QRectF(p.rect())
        bounds = p.edge_dock.standing_bounds(canvas) if getattr(p, 'edge_dock', None) else QRectF()
        zone = head_zone(bounds)
        now = time.monotonic()
        result = self.head_pat.observe(x, y, now, zone)
        if result:
            self.trigger_head_pat(result)

    def on_mouse_leave(self):
        self.head_pat.reset()

    def trigger_head_pat(self, mood='happy'):
        p = self.pet
        now = time.monotonic()
        if not self._pet_visible_for_interactions() or self.game_hide.active:
            return False
        if not self.lock.acquire('pet_head', 3.5, now):
            return False
        p.stop_walk()
        p.throwing = False
        p.press_feedback = now
        slot = 'pet_tease' if mood == 'tease' else 'pet_happy'
        item, _ = resolve_interaction_action(p.manifest, slot)
        if item:
            p.play(item, 'interact')
        lines = PET_TEASE_LINES if mood == 'tease' else PET_HAPPY_LINES
        self.hint.show_line(random.choice(lines), 3600)
        p.schedule_animation()
        return True

    # --- Foreground window lightweight quips ---

    def _poll_foreground_window(self):
        now = time.monotonic()
        if not self._enabled('pet_window_quip') or not self._passive_allowed(now):
            return
        proc = read_foreground_process_name()
        res = self.window_quips.observe(proc, now)
        if res is None:
            return
        if not self.lock.acquire('window_quip', 3.8, now):
            return
        _, line = res
        self.hint.show_line(line, 3800)

    # --- Read-only desktop new-file peek ---

    def _start_file_watch(self):
        if self._closed:
            return
        # Never attach host Desktop filesystem watches during isolated test runs
        # unless a test explicitly assigns self._desktop_dir.
        if self._desktop_dir is None and os.environ.get('BAILONG_ISOLATED') == '1':
            return
        directory = self._desktop_dir or desktop_directory()
        if directory is None or not directory.is_dir():
            return
        self._desktop_dir = directory
        if self._watcher is None:
            self._watcher = QFileSystemWatcher(self)
            self._watcher.directoryChanged.connect(self._on_desktop_changed)
        key = str(directory)
        if key not in self._watcher.directories():
            self._known_desktop_entries = self._scan_desktop_names(directory)
            self._watcher.addPath(key)

    def _stop_file_watch(self):
        self._file_debounce.stop()
        self._pending_new_files.clear()
        if self._watcher is not None:
            dirs = self._watcher.directories()
            if dirs:
                self._watcher.removePaths(dirs)

    @staticmethod
    def _scan_desktop_names(directory):
        try:
            return {
                entry.name
                for entry in os.scandir(directory)
                if not is_ignored_desktop_entry(entry.name)
            }
        except OSError:
            return set()

    def _on_desktop_changed(self, path):
        if not self._enabled('pet_file_peek') or not self._desktop_dir:
            return
        current = self._scan_desktop_names(self._desktop_dir)
        added = sorted(current - self._known_desktop_entries)
        self._known_desktop_entries = current
        if not added:
            return
        for name in added:
            full = self._desktop_dir / name
            if full not in self._pending_new_files:
                self._pending_new_files.append(full)
        self._file_debounce.start()

    def _flush_new_files(self):
        paths = [p for p in self._pending_new_files if p.exists()]
        self._pending_new_files.clear()
        if not paths:
            return
        now = time.monotonic()
        if now - self._last_file_peek_at < 20.0:
            return
        if not self._enabled('pet_file_peek') or not self._passive_allowed(now):
            return
        self._last_file_peek_at = now
        self.inspect_desktop_files(paths)

    def inspect_desktop_files(self, paths):
        """Look up the newest file's desktop icon position off the UI thread, then react."""
        paths = [Path(p) for p in paths if p]
        if not paths:
            return
        p = self.pet
        can_walk = (
            not p.settings.get('no_move', False)
            and sys.platform == 'win32'
            and QApplication.platformName() == 'windows'
        )
        if not can_walk:
            self._apply_file_peek(paths, None)
            return

        target_name = paths[0].name

        def lookup():
            pos = find_desktop_icon_screen_pos(target_name)
            try:
                self.iconPosReady.emit(paths, pos)
            except RuntimeError:
                pass

        threading.Thread(target=lookup, name='BailongDesktopIconLookup', daemon=True).start()

    def _screen_px_to_logical(self, px, py):
        p = self.pet
        if sys.platform == 'win32' and QApplication.platformName() == 'windows':
            try:
                from native_coordinates import client_position
                rel = client_position(int(p.winId()), int(px), int(py), p.width(), p.height())
                if rel is not None:
                    return p.x() + rel[0], p.y() + rel[1]
            except (OSError, ValueError, RuntimeError):
                pass
        dpr = max(1.0, p.devicePixelRatioF())
        return round(px / dpr), round(py / dpr)

    def _apply_file_peek(self, paths, icon_physical_pos):
        now = time.monotonic()
        if not self._enabled('pet_file_peek') or not self._passive_allowed(now):
            return
        p = self.pet
        if icon_physical_pos is not None and not p.settings.get('no_move', False):
            lx, ly = self._screen_px_to_logical(icon_physical_pos[0], icon_physical_pos[1])
            screen = QApplication.screenAt(QPoint(lx, ly)) or p.screen() or QApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                if area.contains(QPoint(lx, ly)):
                    if self._walk_to_inspect(lx, ly, area, paths):
                        return
        self._perform_inspect(paths)

    def _clear_inspect_pipeline(self):
        self._discover_timer.stop()
        self._discover_pending = None
        self._inspect_arrival_pending = None
        self._reaction_timer.stop()
        self._reaction_pending = None
        self._return_timer.stop()
        self._return_target = None
        self._inspect_returning = False

    def _walk_to_inspect(self, icon_x, icon_y, area, paths):
        p = self.pet
        now = time.monotonic()
        if not self.lock.acquire('file_peek', 18.0, now):
            return False
        self._clear_inspect_pipeline()
        return_pos = QPoint(p.pos()) if not p.settings.get('wandering', True) else None
        # Compute accurate silhouette-aligned side placement so the character
        # stands/crouches cleanly beside the desktop icon rather than on top of it.
        canvas = QRectF(p.rect())
        dock = getattr(p, 'edge_dock', None)
        bounds = dock.frame_bounds(canvas) if dock else QRectF()
        if bounds.isEmpty():
            bounds = QRectF(p.width() * 0.25, p.height() * 0.20, p.width() * 0.50, p.height() * 0.70)
        icon_left = float(icon_x) + 4.0
        icon_right = float(icon_x) + 72.0
        icon_bottom = float(icon_y) + 86.0
        gap = 12.0
        min_x, max_x = area.left(), max(area.left(), area.right() - p.width() + 1)
        min_y, max_y = area.top(), max(area.top(), area.bottom() - p.height() + 1)

        # Right of icon (facing left, mirrored): mirrored left edge = p.width() - bounds.right()
        mirrored_left = p.width() - bounds.right()
        tx_right = round(icon_right + gap - mirrored_left)
        # Left of icon (facing right, unmirrored): visible right edge = bounds.right()
        tx_left = round(icon_left - gap - bounds.right())

        right_fits = min_x <= tx_right <= max_x
        left_fits = min_x <= tx_left <= max_x
        if right_fits and left_fits:
            if abs(tx_right - p.x()) <= abs(tx_left - p.x()):
                tx, face = tx_right, -1
            else:
                tx, face = tx_left, 1
        elif right_fits:
            tx, face = tx_right, -1
        elif left_fits:
            tx, face = tx_left, 1
        else:
            tx = max(min_x, min(max_x, tx_right))
            face = -1

        # Solve ty so the rendered visual bottom (accounting for EdgeDock.standing_offset
        # near top/bottom screen edges) lands cleanly on icon_bottom.
        from edge_dock import standing_axis_offset
        top_pad = bounds.top() - canvas.top()
        bot_pad = canvas.bottom() - bounds.bottom()
        reach_y = p.height() / 3.0
        def visual_bottom(cand_y):
            near = cand_y - area.top()
            far = area.bottom() + 1 - cand_y - p.height()
            return cand_y + bounds.bottom() + standing_axis_offset(near, far, top_pad, bot_pad, reach_y)
        lo, hi = min_y, max_y
        while lo < hi:
            mid = (lo + hi) // 2
            if visual_bottom(mid) < icon_bottom:
                lo = mid + 1
            else:
                hi = mid
        ty = lo
        if ty > min_y and abs(visual_bottom(ty - 1) - icon_bottom) < abs(visual_bottom(ty) - icon_bottom):
            ty -= 1
        tx = max(min_x, min(max_x, tx))
        ty = max(min_y, min(max_y, ty))
        dist = math.hypot(tx - p.x(), ty - p.y())
        walk_bounds = (min_x, min_y, max_x, max_y)

        # Optional Stage 1: spot the new file in place before trotting over.
        discover_item, _ = resolve_optional_slot(p.manifest, 'discover', ('发现有文件',))
        if discover_item is not None:
            discover_ms = max(1200, min(4200, int(discover_item.get('durationMs') or 3600)))
            self.lock.acquire('file_peek', discover_ms / 1000.0 + 18.0, now, force=True)
            p.walk_direction = 1 if tx >= p.x() else -1
            p.gate.state = 'idle'
            p.play(discover_item, 'interact')
            self.hint.show_line(random.choice(FILE_DISCOVER_LINES), min(3200, discover_ms))
            self._discover_pending = (tx, ty, walk_bounds, paths, face, return_pos, dist)
            self._discover_timer.start(discover_ms)
            return True

        return self._launch_inspect_walk(tx, ty, walk_bounds, paths, face, return_pos, dist)

    def _begin_pending_inspect_walk(self):
        pending = self._discover_pending
        self._discover_pending = None
        if pending is None or self._closed:
            return
        p = self.pet
        if not self._pet_visible_for_interactions() or self.game_hide.active or p.dragging or p.throwing or p.settings.get('no_move', False):
            self.lock.release('file_peek')
            return
        tx, ty, walk_bounds, paths, face, return_pos, dist = pending
        self._launch_inspect_walk(tx, ty, walk_bounds, paths, face, return_pos, dist)

    def _launch_inspect_walk(self, tx, ty, walk_bounds, paths, face, return_pos, dist):
        p = self.pet
        now = time.monotonic()
        if dist < 28.0:
            self._perform_inspect(paths, facing=face, return_pos=None)
            return True
        p.walk_direction = 1 if tx >= p.x() else -1
        p._fx, p._fy = float(p.x()), float(p.y())
        p.walk_target = (float(tx), float(ty), walk_bounds)
        selected = resolve_inspect_move(p.manifest, fallback_idle=p.idles[0])
        p.walk_speed = max(180.0, float(p.settings.get('move_speed', 55.0)) * 2.8)
        p.walking = True
        p.gate.state = 'idle'
        self._inspect_arrival_pending = (paths, face, return_pos)
        if not p.play(selected, 'walk'):
            self._inspect_arrival_pending = None
            p.stop_walk()
            self._perform_inspect(paths, facing=face, return_pos=None)
            return True
        walk_lock = max(15.0, dist / max(20.0, p.walk_speed) + 6.0)
        self.lock.acquire('file_peek', walk_lock, now, force=True)
        p.gesture_until = now + walk_lock
        return True

    def is_inspect_walk_active(self):
        return (
            self._discover_pending is not None
            or self._inspect_arrival_pending is not None
            or self._reaction_pending is not None
            or self._return_target is not None
            or self._inspect_returning
        )

    def on_walk_finished(self):
        if self._inspect_returning:
            self._inspect_returning = False
            self.lock.release('file_peek')
            return True
        pending = self._inspect_arrival_pending
        if pending is None:
            return False
        self._inspect_arrival_pending = None
        paths, face, return_pos = pending
        self._perform_inspect(paths, facing=face, return_pos=return_pos)
        return True

    def _perform_inspect(self, paths, facing=None, return_pos=None):
        p = self.pet
        now = time.monotonic()
        if not self._pet_visible_for_interactions() or self.game_hide.active:
            return False
        item, _ = resolve_interaction_action(p.manifest, 'inspect')
        duration_ms = int((item or {}).get('durationMs') or 4500)
        reaction_item, _ = resolve_optional_slot(p.manifest, 'inspect_reaction', ('一脸嫌弃',))
        use_reaction = reaction_item is not None and random.random() < self._reaction_chance
        reaction_ms = max(1800, min(4600, int((reaction_item or {}).get('durationMs') or 3800))) if use_reaction else 0
        lock_sec = max(4.8, (duration_ms + reaction_ms) / 1000.0 + 1.0)
        if not self.lock.acquire('file_peek', lock_sec, now):
            return False
        if facing in (-1, 1):
            p.walk_direction = facing
        if item:
            p.gate.state = 'idle'
            p.play(item, 'interact')
        line = file_peek_line(paths)
        if line:
            self.hint.show_line(line, max(4400, min(6800, duration_ms)))
        if use_reaction:
            self._reaction_pending = (reaction_item, return_pos)
            self._reaction_timer.start(max(4400, duration_ms + 150))
        elif return_pos is not None and not p.settings.get('wandering', True) and not p.settings.get('no_move', False):
            self._return_target = QPoint(return_pos)
            self._return_timer.start(max(4600, duration_ms + 300))
        return True

    def _run_inspect_reaction(self):
        pending = self._reaction_pending
        self._reaction_pending = None
        if pending is None or self._closed:
            return
        reaction_item, return_pos = pending
        p = self.pet
        now = time.monotonic()
        if not self._pet_visible_for_interactions() or self.game_hide.active or p.dragging or p.throwing:
            self.lock.release('file_peek')
            return
        reaction_ms = max(1800, min(4600, int(reaction_item.get('durationMs') or 3800)))
        self.lock.acquire('file_peek', reaction_ms / 1000.0 + 1.0, now, force=True)
        p.gate.state = 'idle'
        p.play(reaction_item, 'interact')
        self.hint.show_line(random.choice(FILE_REACTION_LINES), min(3600, reaction_ms))
        if return_pos is not None and not p.settings.get('wandering', True) and not p.settings.get('no_move', False):
            self._return_target = QPoint(return_pos)
            self._return_timer.start(max(2400, reaction_ms + 250))

    def _start_return_walk(self):
        target = self._return_target
        self._return_target = None
        if target is None or self._closed:
            return
        p = self.pet
        now = time.monotonic()
        if not self._pet_visible_for_interactions() or self.game_hide.active or p.dragging or p.throwing or p.settings.get('no_move', False):
            return
        screen = QApplication.screenAt(target) or p.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        min_x, max_x = area.left(), max(area.left(), area.right() - p.width() + 1)
        min_y, max_y = area.top(), max(area.top(), area.bottom() - p.height() + 1)
        tx = max(min_x, min(max_x, target.x()))
        ty = max(min_y, min(max_y, target.y()))
        dist = math.hypot(tx - p.x(), ty - p.y())
        if dist < 16.0:
            return
        bounds = (min_x, min_y, max_x, max_y)
        p.walk_direction = 1 if tx >= p.x() else -1
        p._fx, p._fy = float(p.x()), float(p.y())
        p.walk_target = (float(tx), float(ty), bounds)
        selected = resolve_inspect_move(p.manifest, fallback_idle=p.idles[0])
        p.walk_speed = max(180.0, float(p.settings.get('move_speed', 55.0)) * 2.8)
        p.walking = True
        p.gate.state = 'idle'
        self._inspect_returning = True
        self.lock.acquire('file_peek', 15.0, now, force=True)
        if not p.play(selected, 'walk'):
            self._inspect_returning = False
            p.stop_walk()
            return
        p.gesture_until = now + max(15.0, dist / max(20.0, p.walk_speed) + 6.0)

    def on_character_moved(self):
        if not self._closed and self._hint is not None and self._hint.isVisible():
            self._hint.follow()

    def on_user_interrupt(self):
        self._clear_inspect_pipeline()
        if self.lock.active_owner(time.monotonic()) in ('window_quip', 'file_peek'):
            self.lock.release()

    def shutdown(self):
        self._closed = True
        self._clear_inspect_pipeline()
        self._stop_file_watch()
        if self._watcher is not None:
            watcher = self._watcher
            self._watcher = None
            try:
                watcher.directoryChanged.disconnect(self._on_desktop_changed)
            except (RuntimeError, TypeError):
                pass
            watcher.deleteLater()
        self._window_timer.stop()
        if self._hint is not None:
            hint = self._hint
            self._hint = None
            hint.clear(immediate=True)
            hint.deleteLater()
        self.game_hide.shutdown()
