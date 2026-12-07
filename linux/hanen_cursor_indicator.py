#!/usr/bin/env python3
"""
HanEn Cursor Indicator for Ubuntu / Linux (X11 / GNOME + IBus / Fcitx5).

Displays a transparent, click-through mascot (or text badge) next to the mouse
cursor indicating the current Korean/English input state (`한`, `en`, `EN`),
with a system tray menu for sizing, display modes, image packs, and autostart.
"""

from __future__ import annotations

import ctypes
import fcntl
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PyQt5.QtCore import QPoint, QRect, QRectF, QSize, Qt, QTimer
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QAction,
    QActionGroup,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

# Optional GI bindings for IBus + GNOME input-sources (standard on Ubuntu)
try:
    import gi

    gi.require_version("IBus", "1.0")
    from gi.repository import Gio, IBus  # type: ignore

    HAS_IBUS = True
except Exception:
    HAS_IBUS = False
    Gio = None
    IBus = None


APP_NAME = "HanEn Cursor Indicator"
APP_ID = "hanen-cursor-indicator"
REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path.home() / ".config" / APP_ID
SETTINGS_PATH = CONFIG_DIR / "settings.json"
CUSTOM_IMAGES_DIR = CONFIG_DIR / "images"
AUTOSTART_DIR = Path.home() / ".config" / "autostart"
AUTOSTART_DESKTOP = AUTOSTART_DIR / f"{APP_ID}.desktop"
LOCK_PATH = Path.home() / ".cache" / f"{APP_ID}.lock"

LABEL_KO = "한"
LABEL_EN = "en"
LABEL_UPPER = "EN"

POSE_IDLE = "idle"
POSE_POINT = "point"
POSE_CHEER = "cheer"
ALL_POSES = (POSE_IDLE, POSE_POINT, POSE_CHEER)

STYLE_MASCOT_3 = "mascot3"
STYLE_MASCOT_9 = "mascot9"
STYLE_TEXT = "text"

MODE_ALWAYS = "always"
MODE_IDLE = "idle"
MODE_ON_CHANGE = "on_change"

# Exact geometry & color defaults from CursorImeIndicator.cs
DEFAULT_FACE_CENTERS: Dict[str, Tuple[float, float]] = {
    POSE_IDLE: (0.500, 0.370),
    POSE_POINT: (0.543, 0.370),
    POSE_CHEER: (0.505, 0.370),
}

# Visor centers for the 9-image state pack (images/ko-*, en-*, upper-*)
STATE9_FACE_CENTERS: Dict[str, Tuple[float, float]] = {
    POSE_IDLE: (0.460, 0.410),
    POSE_POINT: (0.310, 0.410),
    POSE_CHEER: (0.460, 0.410),
}

LABEL_COLORS: Dict[str, QColor] = {
    LABEL_KO: QColor(24, 128, 91),
    LABEL_EN: QColor(38, 78, 140),
    LABEL_UPPER: QColor(21, 70, 160),
}

BADGE_BG_COLORS: Dict[str, QColor] = {
    LABEL_KO: QColor(24, 128, 91, 235),
    LABEL_EN: QColor(38, 78, 140, 235),
    LABEL_UPPER: QColor(120, 68, 185, 235),
}

BASE_MASCOT_PX = 76
CURSOR_OFFSET_X = 4
CURSOR_OFFSET_Y_CENTER_BIAS = 6
POINT_DURATION_SEC = 1.0
ON_CHANGE_DURATION_SEC = 1.6
IDLE_HIDE_DELAY_SEC = 0.25
CHEER_HOLD_SEC = 0.22
MOVE_THRESHOLD_PX = 3


@dataclass
class Settings:
    enabled: bool = True
    size_percent: int = 100
    display_mode: str = MODE_ALWAYS
    style: str = STYLE_MASCOT_9
    show_label: bool = True
    custom_image_dir: str = ""
    label_ko: str = LABEL_KO
    label_en: str = LABEL_EN
    label_upper: str = LABEL_UPPER
    label_centers: Dict[str, List[float]] = field(default_factory=dict)

    def display_text_for(self, state_key: str) -> str:
        if state_key == LABEL_KO:
            return self.label_ko or LABEL_KO
        if state_key == LABEL_UPPER:
            return self.label_upper or LABEL_UPPER
        return self.label_en or LABEL_EN

    @staticmethod
    def _center_key(style: str, state_key: str, pose: str) -> str:
        return f"{style}:{state_key}:{pose}"

    @staticmethod
    def default_center(style: str, pose: str) -> Tuple[float, float]:
        centers = STATE9_FACE_CENTERS if style == STYLE_MASCOT_9 else DEFAULT_FACE_CENTERS
        return centers.get(pose, centers[POSE_IDLE])

    def get_label_center(self, style: str, state_key: str, pose: str) -> Tuple[float, float]:
        val = self.label_centers.get(self._center_key(style, state_key, pose))
        if isinstance(val, (list, tuple)) and len(val) == 2:
            return (
                max(0.0, min(1.0, float(val[0]))),
                max(0.0, min(1.0, float(val[1]))),
            )
        return self.default_center(style, pose)

    def set_label_center(
        self, style: str, state_key: str, pose: str, cx: float, cy: float
    ) -> None:
        self.label_centers[self._center_key(style, state_key, pose)] = [
            round(max(0.0, min(1.0, cx)), 4),
            round(max(0.0, min(1.0, cy)), 4),
        ]

    def reset_label_center(self, style: str, state_key: str, pose: str) -> None:
        self.label_centers.pop(self._center_key(style, state_key, pose), None)

    @classmethod
    def load(cls) -> "Settings":
        try:
            if SETTINGS_PATH.exists():
                data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
                obj = cls()
                for key in asdict(obj):
                    if key in data:
                        setattr(obj, key, data[key])
                obj.size_percent = max(25, min(250, int(obj.size_percent)))
                if obj.display_mode not in (MODE_ALWAYS, MODE_IDLE, MODE_ON_CHANGE):
                    obj.display_mode = MODE_ALWAYS
                if obj.style not in (STYLE_MASCOT_3, STYLE_MASCOT_9, STYLE_TEXT):
                    obj.style = STYLE_MASCOT_9
                return obj
        except Exception:
            pass
        return cls()

    def save(self) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            SETTINGS_PATH.write_text(
                json.dumps(asdict(self), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass


class X11CapsLockReader:
    """Fast, zero-subprocess X11 Caps Lock reader via libX11."""

    def __init__(self) -> None:
        self._lib = None
        self._display = None
        if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
            return
        try:
            lib = ctypes.cdll.LoadLibrary("libX11.so.6")
            lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
            lib.XkbGetIndicatorState.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.POINTER(ctypes.c_uint),
            ]
            lib.XkbGetIndicatorState.restype = ctypes.c_int

            display = lib.XOpenDisplay(None)
            if display:
                self._lib = lib
                self._display = display
        except Exception:
            self._lib = None
            self._display = None

    def is_caps_lock_on(self) -> bool:
        if self._lib and self._display:
            state = ctypes.c_uint(0)
            # 0x0100 = XkbUseCoreKbd
            res = self._lib.XkbGetIndicatorState(
                self._display, 0x0100, ctypes.byref(state)
            )
            if res == 0:
                return bool(state.value & 1)
        return False

    def close(self) -> None:
        if self._lib and self._display:
            try:
                self._lib.XCloseDisplay(self._display)
            except Exception:
                pass
            self._display = None


class LinuxImeDetector:
    """
    Detects Korean vs English (lowercase / Caps Lock uppercase) on Ubuntu/Linux.

    Supports:
    - GNOME + IBus (including ibus-hangul and xkb:us <-> ibus:hangul switching)
    - Fcitx5 (via fcitx5-remote fallback when active)
    """

    def __init__(self) -> None:
        self._caps = X11CapsLockReader()
        self._ibus = None
        self._gsettings = None
        self._has_fcitx5 = shutil.which("fcitx5-remote") is not None
        self._use_fcitx5 = False
        self._last_fcitx_check = 0.0
        self._last_fcitx_korean = False

        if HAS_IBUS:
            try:
                bus = IBus.Bus()
                if bus.is_connected():
                    self._ibus = bus
            except Exception:
                self._ibus = None
            try:
                schema_source = Gio.SettingsSchemaSource.get_default()
                if schema_source and schema_source.lookup(
                    "org.gnome.desktop.input-sources", True
                ):
                    self._gsettings = Gio.Settings.new(
                        "org.gnome.desktop.input-sources"
                    )
            except Exception:
                self._gsettings = None

        if self._ibus is None and self._has_fcitx5:
            self._use_fcitx5 = True

    def _is_korean_ibus(self) -> Optional[bool]:
        # 1. Check IBus global engine directly (fast, works with GNOME + IBus)
        if self._ibus is not None:
            try:
                if not self._ibus.is_connected():
                    self._ibus = IBus.Bus()
                engine = self._ibus.get_global_engine()
                if engine is not None:
                    name = (engine.get_name() or "").lower()
                    if any(k in name for k in ("hangul", "korean", "kr")):
                        return True
                    if name.startswith("xkb:") or "eng" in name or name == "us":
                        return False
            except Exception:
                pass

        # 2. Fallback to GNOME mru-sources (first tuple is active source)
        if self._gsettings is not None:
            try:
                mru = self._gsettings.get_value("mru-sources").unpack()
                if mru:
                    src_type, src_id = mru[0]
                    combined = f"{src_type}:{src_id}".lower()
                    return any(k in combined for k in ("hangul", "korean", "kr"))
            except Exception:
                pass

        return None

    def _is_korean_fcitx5(self) -> bool:
        now = time.monotonic()
        if now - self._last_fcitx_check < 0.08:
            return self._last_fcitx_korean
        self._last_fcitx_check = now
        try:
            out = subprocess.check_output(
                ["fcitx5-remote"], timeout=0.15, stderr=subprocess.DEVNULL
            )
            self._last_fcitx_korean = out.strip() == b"2"
        except Exception:
            self._last_fcitx_korean = False
        return self._last_fcitx_korean

    def current_label(self) -> str:
        is_korean: Optional[bool] = None
        if not self._use_fcitx5:
            is_korean = self._is_korean_ibus()
        if is_korean is None and self._has_fcitx5:
            is_korean = self._is_korean_fcitx5()

        if is_korean:
            return LABEL_KO
        return LABEL_UPPER if self._caps.is_caps_lock_on() else LABEL_EN

    def close(self) -> None:
        self._caps.close()


class AssetStore:
    """Loads 3-image shared packs and 9-image state packs from repo or custom dir."""

    EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif")

    def __init__(self) -> None:
        self.shared: Dict[str, QPixmap] = {}
        self.state_pose: Dict[Tuple[str, str], QPixmap] = {}

    def _find_image(self, directory: Path, stem: str) -> Optional[QPixmap]:
        for ext in self.EXTS:
            p = directory / f"{stem}{ext}"
            if p.is_file():
                pm = QPixmap(str(p))
                if not pm.isNull():
                    return pm
        return None

    def reload(self, custom_dir: str = "") -> None:
        self.shared.clear()
        self.state_pose.clear()

        shared_dirs = []
        state_dirs = []
        if custom_dir:
            cpath = Path(custom_dir)
            if cpath.is_dir():
                shared_dirs.append(cpath)
                state_dirs.append(cpath)
        if CUSTOM_IMAGES_DIR.is_dir():
            shared_dirs.append(CUSTOM_IMAGES_DIR)
            state_dirs.append(CUSTOM_IMAGES_DIR)

        shared_dirs.extend([REPO_ROOT / "dist" / "images", REPO_ROOT / "images"])
        state_dirs.extend([REPO_ROOT / "images", REPO_ROOT / "dist" / "images"])

        for pose in ALL_POSES:
            for d in shared_dirs:
                pm = self._find_image(d, pose)
                if pm is not None:
                    self.shared[pose] = pm
                    break

        state_prefixes = {
            LABEL_KO: "ko",
            LABEL_EN: "en",
            LABEL_UPPER: "upper",
        }
        for label, prefix in state_prefixes.items():
            for pose in ALL_POSES:
                for d in state_dirs:
                    pm = self._find_image(d, f"{prefix}-{pose}")
                    if pm is not None:
                        self.state_pose[(label, pose)] = pm
                        break

    def get_pixmap(self, style: str, label: str, pose: str) -> Tuple[Optional[QPixmap], bool]:
        """Returns (pixmap, should_draw_face_label)."""
        if style == STYLE_MASCOT_9:
            pm = self.state_pose.get((label, pose))
            if pm is not None:
                return pm, True
            # Fallback to 3-image shared pack
            pm = self.shared.get(pose) or self.shared.get(POSE_IDLE)
            return pm, True
        if style == STYLE_MASCOT_3:
            pm = self.shared.get(pose) or self.shared.get(POSE_IDLE)
            return pm, True
        return None, False


def create_tray_icon(state_key: str, font_family: str, display_text: Optional[str] = None) -> QIcon:
    """Renders a crisp 64x64 tray badge for the Ubuntu top panel."""
    size = 64
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.TextAntialiasing)

    text = display_text or state_key
    bg = BADGE_BG_COLORS.get(state_key, BADGE_BG_COLORS[LABEL_EN])
    path = QPainterPath()
    path.addRoundedRect(QRectF(4, 4, size - 8, size - 8), 14, 14)
    painter.fillPath(path, bg)

    font = QFont(font_family)
    font.setBold(True)
    font.setPixelSize(34 if len(text) <= 1 else (28 if len(text) == 2 else 22))
    painter.setFont(font)
    painter.setPen(QColor(255, 255, 255))
    painter.drawText(QRect(0, 0, size, size), Qt.AlignCenter, text)
    painter.end()

    return QIcon(pm)


class CursorOverlay(QWidget):
    """Transparent, click-through overlay widget that follows the mouse cursor."""

    def __init__(self, settings: Settings, assets: AssetStore, font_family: str) -> None:
        super().__init__(None)
        self.settings = settings
        self.assets = assets
        self.font_family = font_family

        self.label: str = LABEL_EN
        self.pose: str = POSE_IDLE
        self.pop_start: float = 0.0

        flags = (
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.WindowTransparentForInput
            | Qt.X11BypassWindowManagerHint
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)

        self._resize_for_settings()

    def _canvas_size(self) -> QSize:
        ratio = self.settings.size_percent / 100.0
        if self.settings.style == STYLE_TEXT:
            w = max(24, int(round(46 * ratio * 1.15)))
            h = max(18, int(round(32 * ratio * 1.15)))
            return QSize(w, h)
        side = max(20, int(round(BASE_MASCOT_PX * ratio * 1.12)))
        return QSize(side, side)

    def _resize_for_settings(self) -> None:
        self.setFixedSize(self._canvas_size())

    def refresh_layout(self) -> None:
        self._resize_for_settings()
        self.update()

    def set_state(self, label: str, pose: str, trigger_pop: bool = False) -> None:
        changed = (label != self.label) or (pose != self.pose)
        self.label = label
        self.pose = pose
        if trigger_pop:
            self.pop_start = time.monotonic()
            changed = True
        if changed:
            self.update()

    def _pop_scale(self) -> float:
        if self.pop_start <= 0.0:
            return 1.0
        elapsed = time.monotonic() - self.pop_start
        if elapsed >= 0.22:
            self.pop_start = 0.0
            return 1.0
        # Gentle pop from 1.0 -> 1.10 -> 1.0
        return 1.0 + 0.10 * math.sin((elapsed / 0.22) * math.pi)

    def follow_cursor(self, cursor_pos: QPoint) -> None:
        # Match Windows CursorImeIndicator: right beside cursor, vertically centered
        x = cursor_pos.x() + CURSOR_OFFSET_X
        y = cursor_pos.y() - (self.height() // 2) + CURSOR_OFFSET_Y_CENTER_BIAS

        screen = QApplication.screenAt(cursor_pos) or QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            if x + self.width() > geo.right():
                x = cursor_pos.x() - self.width() - CURSOR_OFFSET_X
            if y + self.height() > geo.bottom():
                y = geo.bottom() - self.height()
            if y < geo.top():
                y = geo.top()
            x = max(geo.left(), min(x, geo.right() - self.width()))

        if self.pos().x() != x or self.pos().y() != y:
            self.move(x, y)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.TextAntialiasing)

        pop = self._pop_scale()
        pm, draw_face = self.assets.get_pixmap(self.settings.style, self.label, self.pose)

        if self.settings.style == STYLE_TEXT or pm is None:
            self._draw_text_badge(painter, pop)
        else:
            self._draw_mascot(painter, pm, pop, draw_face)

        painter.end()

    def _draw_mascot(
        self, painter: QPainter, pm: QPixmap, pop: float, draw_face: bool
    ) -> None:
        ratio = self.settings.size_percent / 100.0
        base_side = BASE_MASCOT_PX * ratio
        side = max(16, int(round(base_side * pop)))
        x = (self.width() - side) // 2
        y = (self.height() - side) // 2
        target = QRect(x, y, side, side)

        painter.drawPixmap(target, pm)

        if draw_face and self.settings.show_label:
            display_text = self.settings.display_text_for(self.label)
            cx, cy = self.settings.get_label_center(
                self.settings.style, self.label, self.pose
            )
            fw = target.width() * 0.44
            fh = target.height() * 0.30
            fx = target.left() + target.width() * cx - fw / 2.0
            fy = target.top() + target.height() * cy - fh / 2.0
            fx = max(float(target.left()), min(fx, float(target.right()) - fw))
            fy = max(float(target.top()), min(fy, float(target.bottom()) - fh))
            face_rect = QRectF(fx, fy, fw, fh)

            if self.settings.style == STYLE_MASCOT_9:
                if len(display_text) <= 1:
                    scale_factor = 0.22
                elif len(display_text) == 2:
                    scale_factor = 0.19
                else:
                    scale_factor = 0.15
            else:
                scale_factor = 0.165 if len(display_text) <= 1 else 0.145
            font_px = max(6, int(round(target.height() * scale_factor)))
            font = QFont(self.font_family)
            font.setBold(True)
            font.setPixelSize(font_px)
            painter.setFont(font)

            # Subtle white shadow for legibility on mascot face
            painter.setPen(QColor(255, 255, 255, 145))
            painter.drawText(face_rect.translated(1.0, 1.0), Qt.AlignCenter, display_text)

            painter.setPen(LABEL_COLORS.get(self.label, LABEL_COLORS[LABEL_EN]))
            painter.drawText(face_rect, Qt.AlignCenter, display_text)

    def _draw_text_badge(self, painter: QPainter, pop: float) -> None:
        ratio = self.settings.size_percent / 100.0
        bw = max(24, int(round(38 * ratio * pop)))
        bh = max(18, int(round(26 * ratio * pop)))
        rx = (self.width() - bw) / 2.0
        ry = (self.height() - bh) / 2.0
        rect = QRectF(rx, ry, bw, bh)

        path = QPainterPath()
        radius = max(5.0, 7.0 * ratio)
        path.addRoundedRect(rect, radius, radius)

        bg = BADGE_BG_COLORS.get(self.label, BADGE_BG_COLORS[LABEL_EN])
        painter.fillPath(path, bg)
        painter.setPen(QColor(255, 255, 255, 160))
        painter.drawPath(path)

        display_text = self.settings.display_text_for(self.label)
        font = QFont(self.font_family)
        font.setBold(True)
        base_px = 14 if len(display_text) <= 1 else (13 if len(display_text) == 2 else 11)
        font.setPixelSize(max(9, int(round(base_px * ratio * pop))))
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(rect, Qt.AlignCenter, display_text)


class FaceCenterPreview(QWidget):
    """Interactive mascot preview: click or drag to position the face label."""

    def __init__(
        self,
        settings: Settings,
        assets: AssetStore,
        font_family: str,
        on_changed,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.assets = assets
        self.font_family = font_family
        self.on_changed = on_changed
        self.state_key = LABEL_KO
        self.pose = POSE_IDLE
        self.cx = 0.5
        self.cy = 0.4
        self._dragging = False
        self.setFixedSize(240, 240)
        self.setCursor(Qt.CrossCursor)

    def set_preview(self, state_key: str, pose: str, cx: float, cy: float) -> None:
        self.state_key = state_key
        self.pose = pose
        self.cx = max(0.0, min(1.0, cx))
        self.cy = max(0.0, min(1.0, cy))
        self.update()

    def _image_rect(self) -> QRect:
        pad = 16
        side = min(self.width(), self.height()) - pad * 2
        return QRect((self.width() - side) // 2, (self.height() - side) // 2, side, side)

    def _update_from_pos(self, pos: QPoint) -> None:
        rect = self._image_rect()
        nx = max(0.0, min(1.0, (pos.x() - rect.left()) / max(1.0, float(rect.width()))))
        ny = max(0.0, min(1.0, (pos.y() - rect.top()) / max(1.0, float(rect.height()))))
        self.cx = nx
        self.cy = ny
        self.update()
        self.on_changed(nx, ny)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._update_from_pos(event.pos())

    def mouseMoveEvent(self, event) -> None:
        if self._dragging:
            self._update_from_pos(event.pos())

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = False

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.TextAntialiasing)

        # Checkerboard-like soft background
        painter.fillRect(self.rect(), QColor(242, 244, 248))
        rect = self._image_rect()
        painter.setPen(QColor(210, 214, 222))
        painter.drawRect(rect)

        style = self.settings.style if self.settings.style != STYLE_TEXT else STYLE_MASCOT_9
        pm, _ = self.assets.get_pixmap(style, self.state_key, self.pose)
        if pm is not None:
            painter.drawPixmap(rect, pm)

        # Crosshair at label center
        px = rect.left() + rect.width() * self.cx
        py = rect.top() + rect.height() * self.cy
        painter.setPen(QColor(220, 60, 60, 140))
        painter.drawLine(int(px - 10), int(py), int(px + 10), int(py))
        painter.drawLine(int(px), int(py - 10), int(px), int(py + 10))

        # Live label text
        display_text = self.settings.display_text_for(self.state_key)
        fw = rect.width() * 0.44
        fh = rect.height() * 0.30
        fx = max(float(rect.left()), min(px - fw / 2.0, float(rect.right()) - fw))
        fy = max(float(rect.top()), min(py - fh / 2.0, float(rect.bottom()) - fh))
        face_rect = QRectF(fx, fy, fw, fh)

        if style == STYLE_MASCOT_9:
            scale_factor = 0.22 if len(display_text) <= 1 else (0.19 if len(display_text) == 2 else 0.15)
        else:
            scale_factor = 0.165 if len(display_text) <= 1 else 0.145
        font = QFont(self.font_family)
        font.setBold(True)
        font.setPixelSize(max(10, int(round(rect.height() * scale_factor))))
        painter.setFont(font)

        painter.setPen(QColor(255, 255, 255, 160))
        painter.drawText(face_rect.translated(1.5, 1.5), Qt.AlignCenter, display_text)
        painter.setPen(LABEL_COLORS.get(self.state_key, LABEL_COLORS[LABEL_EN]))
        painter.drawText(face_rect, Qt.AlignCenter, display_text)
        painter.end()


class HanEnUbuntuApp:
    """Main controller wiring IME detection, cursor overlay, and system tray."""

    def __init__(self) -> None:
        self.settings = Settings.load()
        self.font_family = self._load_bundled_font()
        self.assets = AssetStore()
        self.assets.reload(self.settings.custom_image_dir)
        self.detector = LinuxImeDetector()

        self.overlay = CursorOverlay(self.settings, self.assets, self.font_family)
        self.last_label: str = ""
        self.last_cursor: QPoint = QCursor.pos()
        self.last_move_time: float = time.monotonic()
        self.last_change_time: float = 0.0

        self.tray = QSystemTrayIcon()
        self.tray.setToolTip(APP_NAME)
        self.tray_menu = self._build_menu()
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self._on_tray_activated)

        initial_label = self.detector.current_label()
        self.last_label = initial_label
        self.overlay.set_state(initial_label, POSE_IDLE, trigger_pop=False)
        self._update_tray_visual(initial_label)
        self.tray.show()

        self.timer = QTimer()
        self.timer.setInterval(30)  # ~33 FPS smooth cursor tracking
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    def _load_bundled_font(self) -> str:
        font_path = REPO_ROOT / "fonts" / "NanumGothic-Regular.ttf"
        if font_path.is_file():
            fid = QFontDatabase.addApplicationFont(str(font_path))
            if fid != -1:
                families = QFontDatabase.applicationFontFamilies(fid)
                if families:
                    return families[0]
        return "Noto Sans CJK KR"

    def _build_menu(self) -> QMenu:
        menu = QMenu()

        self.status_action = QAction("현재 상태: -", menu)
        self.status_action.setEnabled(False)
        menu.addAction(self.status_action)
        menu.addSeparator()

        self.enabled_action = QAction("커서 표시 켜기", menu, checkable=True)
        self.enabled_action.setChecked(self.settings.enabled)
        self.enabled_action.toggled.connect(self._on_toggle_enabled)
        menu.addAction(self.enabled_action)

        # Display mode submenu
        mode_menu = menu.addMenu("표시 모드")
        mode_group = QActionGroup(menu)
        mode_group.setExclusive(True)
        for key, title in (
            (MODE_ALWAYS, "항상 따라다니기"),
            (MODE_IDLE, "멈췄을 때만 표시"),
            (MODE_ON_CHANGE, "전환할 때만 잠시 표시"),
        ):
            act = QAction(title, menu, checkable=True)
            act.setChecked(self.settings.display_mode == key)
            act.triggered.connect(lambda _c, k=key: self._set_display_mode(k))
            mode_group.addAction(act)
            mode_menu.addAction(act)

        # Style submenu
        style_menu = menu.addMenu("표시 스타일")
        style_group = QActionGroup(menu)
        style_group.setExclusive(True)
        for key, title in (
            (STYLE_MASCOT_9, "미니미 9종 (상태별 이미지)"),
            (STYLE_MASCOT_3, "미니미 3종 (데모 공용 + 얼굴 글자)"),
            (STYLE_TEXT, "텍스트 배지"),
        ):
            act = QAction(title, menu, checkable=True)
            act.setChecked(self.settings.style == key)
            act.triggered.connect(lambda _c, k=key: self._set_style(k))
            style_group.addAction(act)
            style_menu.addAction(act)

        # Built-in character packs from list/packs/
        packs_root = REPO_ROOT / "list" / "packs"
        if packs_root.is_dir():
            pack_dirs = sorted([p for p in packs_root.iterdir() if p.is_dir()])
            if pack_dirs:
                pack_menu = menu.addMenu("캐릭터 팩 (list/packs)")
                for pdir in pack_dirs:
                    act = QAction(pdir.name, menu)
                    act.triggered.connect(
                        lambda _c, d=str(pdir): self._select_pack_dir(d)
                    )
                    pack_menu.addAction(act)

        self.show_label_action = QAction("미니미 얼굴 글자 표시", menu, checkable=True)
        self.show_label_action.setChecked(self.settings.show_label)
        self.show_label_action.toggled.connect(self._on_toggle_show_label)
        menu.addAction(self.show_label_action)

        edit_labels_action = QAction("표시 텍스트 설정 (한 / en / EN)...", menu)
        edit_labels_action.triggered.connect(self._on_edit_labels)
        menu.addAction(edit_labels_action)

        edit_pos_action = QAction("글자 표시 위치 조정...", menu)
        edit_pos_action.triggered.connect(self._on_edit_label_position)
        menu.addAction(edit_pos_action)

        # Size submenu
        size_menu = menu.addMenu("크기")
        size_group = QActionGroup(menu)
        size_group.setExclusive(True)
        for pct in (30, 40, 50, 60, 70, 85, 100, 125, 150, 175, 200):
            act = QAction(f"{pct}%", menu, checkable=True)
            act.setChecked(self.settings.size_percent == pct)
            act.triggered.connect(lambda _c, p=pct: self._set_size(p))
            size_group.addAction(act)
            size_menu.addAction(act)

        menu.addSeparator()

        pick_dir_action = QAction("커스텀 이미지 폴더 선택...", menu)
        pick_dir_action.triggered.connect(self._on_pick_image_dir)
        menu.addAction(pick_dir_action)

        reset_dir_action = QAction("기본 미니미 이미지로 복원", menu)
        reset_dir_action.triggered.connect(self._on_reset_image_dir)
        menu.addAction(reset_dir_action)

        menu.addSeparator()

        self.autostart_action = QAction("로그인 시 자동 실행", menu, checkable=True)
        self.autostart_action.setChecked(AUTOSTART_DESKTOP.exists())
        self.autostart_action.toggled.connect(self._on_toggle_autostart)
        menu.addAction(self.autostart_action)

        menu.addSeparator()

        quit_action = QAction("종료", menu)
        quit_action.triggered.connect(self.quit)
        menu.addAction(quit_action)

        return menu

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.DoubleClick:
            self.enabled_action.setChecked(not self.settings.enabled)

    def _on_toggle_enabled(self, checked: bool) -> None:
        self.settings.enabled = checked
        self.settings.save()
        if not checked:
            self.overlay.hide()

    def _set_display_mode(self, mode: str) -> None:
        self.settings.display_mode = mode
        self.settings.save()

    def _set_style(self, style: str) -> None:
        self.settings.style = style
        self.settings.save()
        self.overlay.refresh_layout()

    def _on_toggle_show_label(self, checked: bool) -> None:
        self.settings.show_label = checked
        self.settings.save()
        self.overlay.update()

    def _on_edit_labels(self) -> None:
        dialog = QDialog()
        dialog.setWindowTitle("표시 텍스트 설정")
        dialog.setMinimumWidth(280)
        layout = QVBoxLayout(dialog)
        form = QFormLayout()

        ko_edit = QLineEdit(self.settings.label_ko)
        en_edit = QLineEdit(self.settings.label_en)
        upper_edit = QLineEdit(self.settings.label_upper)
        for ed in (ko_edit, en_edit, upper_edit):
            ed.setMaxLength(6)

        form.addRow("한글 입력:", ko_edit)
        form.addRow("영어 소문자:", en_edit)
        form.addRow("영어 대문자 (Caps):", upper_edit)
        layout.addLayout(form)

        reset_btn = QPushButton("기본값 (한 / en / EN)")

        def _reset() -> None:
            ko_edit.setText(LABEL_KO)
            en_edit.setText(LABEL_EN)
            upper_edit.setText(LABEL_UPPER)

        reset_btn.clicked.connect(_reset)
        layout.addWidget(reset_btn)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        if dialog.exec_() == QDialog.Accepted:
            self.settings.label_ko = ko_edit.text().strip() or LABEL_KO
            self.settings.label_en = en_edit.text().strip() or LABEL_EN
            self.settings.label_upper = upper_edit.text().strip() or LABEL_UPPER
            self.settings.save()
            self._update_tray_visual(self.last_label or LABEL_EN)
            self.overlay.update()

    def _on_edit_label_position(self) -> None:
        style = self.settings.style if self.settings.style != STYLE_TEXT else STYLE_MASCOT_9
        original_centers = {k: list(v) for k, v in self.settings.label_centers.items()}

        dialog = QDialog()
        dialog.setWindowTitle("글자 표시 위치 조정")
        layout = QVBoxLayout(dialog)

        hint = QLabel("미니미 이미지를 클릭하거나 드래그해 글자 위치를 맞추세요.")
        layout.addWidget(hint)

        selector_row = QHBoxLayout()
        state_combo = QComboBox()
        state_items = [
            (LABEL_KO, f"한글 ({self.settings.label_ko})"),
            (LABEL_EN, f"영어 소문자 ({self.settings.label_en})"),
            (LABEL_UPPER, f"영어 대문자 ({self.settings.label_upper})"),
        ]
        for key, title in state_items:
            state_combo.addItem(title, key)

        pose_combo = QComboBox()
        for key, title in (
            (POSE_IDLE, "정지 (idle)"),
            (POSE_POINT, "전환 포인팅 (point)"),
            (POSE_CHEER, "이동 응원 (cheer)"),
        ):
            pose_combo.addItem(title, key)

        selector_row.addWidget(QLabel("상태:"))
        selector_row.addWidget(state_combo)
        selector_row.addWidget(QLabel("포즈:"))
        selector_row.addWidget(pose_combo)
        layout.addLayout(selector_row)

        x_slider = QSlider(Qt.Horizontal)
        x_slider.setRange(0, 1000)
        y_slider = QSlider(Qt.Horizontal)
        y_slider.setRange(0, 1000)
        x_val_label = QLabel("50.0%")
        y_val_label = QLabel("40.0%")
        syncing = [False]

        def current_keys() -> Tuple[str, str]:
            return state_combo.currentData(), pose_combo.currentData()

        def on_preview_drag(nx: float, ny: float) -> None:
            st, ps = current_keys()
            self.settings.set_label_center(style, st, ps, nx, ny)
            syncing[0] = True
            x_slider.setValue(int(round(nx * 1000)))
            y_slider.setValue(int(round(ny * 1000)))
            x_val_label.setText(f"{nx * 100:.1f}%")
            y_val_label.setText(f"{ny * 100:.1f}%")
            syncing[0] = False
            self.overlay.update()

        preview = FaceCenterPreview(
            self.settings, self.assets, self.font_family, on_preview_drag
        )
        preview_wrap = QHBoxLayout()
        preview_wrap.addStretch()
        preview_wrap.addWidget(preview)
        preview_wrap.addStretch()
        layout.addLayout(preview_wrap)

        sliders = QFormLayout()
        x_row = QHBoxLayout()
        x_row.addWidget(x_slider)
        x_row.addWidget(x_val_label)
        y_row = QHBoxLayout()
        y_row.addWidget(y_slider)
        y_row.addWidget(y_val_label)
        sliders.addRow("가로 (X):", x_row)
        sliders.addRow("세로 (Y):", y_row)
        layout.addLayout(sliders)

        def load_current() -> None:
            st, ps = current_keys()
            cx, cy = self.settings.get_label_center(style, st, ps)
            syncing[0] = True
            x_slider.setValue(int(round(cx * 1000)))
            y_slider.setValue(int(round(cy * 1000)))
            x_val_label.setText(f"{cx * 100:.1f}%")
            y_val_label.setText(f"{cy * 100:.1f}%")
            syncing[0] = False
            preview.set_preview(st, ps, cx, cy)

        def on_slider_change() -> None:
            if syncing[0]:
                return
            st, ps = current_keys()
            nx = x_slider.value() / 1000.0
            ny = y_slider.value() / 1000.0
            x_val_label.setText(f"{nx * 100:.1f}%")
            y_val_label.setText(f"{ny * 100:.1f}%")
            self.settings.set_label_center(style, st, ps, nx, ny)
            preview.set_preview(st, ps, nx, ny)
            self.overlay.update()

        x_slider.valueChanged.connect(lambda _v: on_slider_change())
        y_slider.valueChanged.connect(lambda _v: on_slider_change())
        state_combo.currentIndexChanged.connect(lambda _i: load_current())
        pose_combo.currentIndexChanged.connect(lambda _i: load_current())

        btn_row = QHBoxLayout()
        apply_all_states = QPushButton("이 포즈를 한/en/EN 모두 적용")
        reset_btn = QPushButton("기본 위치로 복원")

        def _apply_all_states() -> None:
            st, ps = current_keys()
            cx, cy = self.settings.get_label_center(style, st, ps)
            for key in (LABEL_KO, LABEL_EN, LABEL_UPPER):
                self.settings.set_label_center(style, key, ps, cx, cy)
            self.overlay.update()

        def _reset() -> None:
            st, ps = current_keys()
            self.settings.reset_label_center(style, st, ps)
            load_current()
            self.overlay.update()

        apply_all_states.clicked.connect(_apply_all_states)
        reset_btn.clicked.connect(_reset)
        btn_row.addWidget(apply_all_states)
        btn_row.addWidget(reset_btn)
        layout.addLayout(btn_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        # Default to current active IME state
        idx = state_combo.findData(self.last_label)
        if idx >= 0:
            state_combo.setCurrentIndex(idx)
        load_current()

        if dialog.exec_() == QDialog.Accepted:
            self.settings.save()
        else:
            self.settings.label_centers = original_centers
            self.overlay.update()

    def _set_size(self, pct: int) -> None:
        self.settings.size_percent = pct
        self.settings.save()
        self.overlay.refresh_layout()

    def _select_pack_dir(self, path: str) -> None:
        self.settings.custom_image_dir = path
        self.settings.style = STYLE_MASCOT_3
        self.settings.save()
        self.assets.reload(path)
        self.overlay.refresh_layout()

    def _on_pick_image_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            None, "미니미 이미지 폴더 선택", str(REPO_ROOT / "list" / "packs")
        )
        if chosen:
            self.settings.custom_image_dir = chosen
            self.settings.save()
            self.assets.reload(chosen)
            self.overlay.update()

    def _on_reset_image_dir(self) -> None:
        self.settings.custom_image_dir = ""
        self.settings.save()
        self.assets.reload("")
        self.overlay.update()

    def _on_toggle_autostart(self, checked: bool) -> None:
        try:
            if checked:
                AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
                run_sh = REPO_ROOT / "linux" / "run.sh"
                entry = (
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    f"Name={APP_NAME}\n"
                    "Comment=Korean/English cursor indicator for Ubuntu\n"
                    f"Exec={run_sh}\n"
                    "Terminal=false\n"
                    "X-GNOME-Autostart-enabled=true\n"
                )
                AUTOSTART_DESKTOP.write_text(entry, encoding="utf-8")
            else:
                if AUTOSTART_DESKTOP.exists():
                    AUTOSTART_DESKTOP.unlink()
        except Exception:
            pass

    def _update_tray_visual(self, label: str) -> None:
        display_text = self.settings.display_text_for(label)
        self.tray.setIcon(create_tray_icon(label, self.font_family, display_text))
        mode_name = {
            LABEL_KO: f"한글 ({display_text})",
            LABEL_EN: f"영어 소문자 ({display_text})",
            LABEL_UPPER: f"영어 대문자 ({display_text})",
        }.get(label, display_text)
        self.tray.setToolTip(f"{APP_NAME} — {mode_name}")
        self.status_action.setText(f"현재 상태: {mode_name}")

    def _should_show(self, now: float) -> bool:
        if not self.settings.enabled:
            return False
        if self.settings.display_mode == MODE_ALWAYS:
            return True
        if self.settings.display_mode == MODE_IDLE:
            return (now - self.last_move_time) >= IDLE_HIDE_DELAY_SEC
        if self.settings.display_mode == MODE_ON_CHANGE:
            return (now - self.last_change_time) < ON_CHANGE_DURATION_SEC
        return True

    def _tick(self) -> None:
        now = time.monotonic()
        cursor = QCursor.pos()
        dx = cursor.x() - self.last_cursor.x()
        dy = cursor.y() - self.last_cursor.y()
        moved = (dx * dx + dy * dy) >= (MOVE_THRESHOLD_PX * MOVE_THRESHOLD_PX)
        if moved:
            self.last_cursor = cursor
            self.last_move_time = now

        label = self.detector.current_label()
        changed = label != self.last_label
        if changed:
            self.last_label = label
            self.last_change_time = now
            self._update_tray_visual(label)

        # Pose priority: Point (1s after mode change) > Cheer (moving) > Idle
        if (now - self.last_change_time) < POINT_DURATION_SEC:
            pose = POSE_POINT
        elif (now - self.last_move_time) < CHEER_HOLD_SEC:
            pose = POSE_CHEER
        else:
            pose = POSE_IDLE

        self.overlay.set_state(label, pose, trigger_pop=changed)
        if self.overlay.pop_start > 0.0:
            self.overlay.update()

        if self._should_show(now):
            self.overlay.follow_cursor(cursor)
            if not self.overlay.isVisible():
                self.overlay.show()
                self.overlay.raise_()
        else:
            if self.overlay.isVisible():
                self.overlay.hide()

    def quit(self) -> None:
        self.timer.stop()
        self.overlay.hide()
        self.tray.hide()
        self.detector.close()
        QApplication.quit()


def acquire_single_instance_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fp = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write(str(os.getpid()))
        fp.flush()
        return fp
    except BlockingIOError:
        fp.close()
        return None


def main() -> int:
    lock_fp = acquire_single_instance_lock()
    if lock_fp is None:
        print(f"{APP_NAME} is already running.", file=sys.stderr)
        return 0

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)

    controller = HanEnUbuntuApp()
    try:
        return app.exec_()
    finally:
        controller.detector.close()
        try:
            lock_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
