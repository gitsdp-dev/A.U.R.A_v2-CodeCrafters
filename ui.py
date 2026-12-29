from __future__ import annotations

import json
import logging
import math
import os
import platform
import random
import re
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote_plus

from compat import get_python_executable
from core.camera import is_camera_paused, set_camera_paused

import psutil

if platform.system() == "Windows":
    _WIN_HIDE: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_HIDE: dict = {}

# Qt's video backend prints the ffmpeg stream banner (codec, bitrate, the whole
# signed stream URL) to the console for every stream it opens. Silenced here,
# before Qt initialises its logging. An explicit user setting is left alone.
os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.*=false")

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QLineF,
    QMimeData,
    QObject,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    QSizeF,
    Qt,
    QThread,
    QTimer,
    QUrl,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QCursor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QKeySequence,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygon,
    QPolygonF,
    QRadialGradient,
    QRegion,
    QShortcut,
)
# Video playback for the HUD. Part of PyQt6, so it costs no new dependency —
# but the multimedia plugins are a separate piece of the Qt install and can be
# absent on a stripped-down system, so a failure here disables one feature
# rather than stopping the app from starting.
try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PyQt6.QtMultimediaWidgets import QGraphicsVideoItem
    HAVE_VIDEO = True
except Exception as _e:            # noqa: BLE001 - reported, never fatal
    QAudioOutput = QMediaPlayer = QGraphicsVideoItem = None
    HAVE_VIDEO = False
    print(f"[Video] playback unavailable ({_e}) — the HUD will not show video.")

# In-app browser (real Chromium via QtWebEngine). Imported here, before any
# QApplication exists, as Qt requires. If the package is missing only the
# browser feature is lost; the rest of the app starts normally.
try:
    from PyQt6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile,
                                       QWebEngineScript, QWebEngineSettings)
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    HAVE_WEB = True
except Exception as _e:            # noqa: BLE001 - reported, never fatal
    QWebEnginePage = QWebEngineProfile = QWebEngineScript = QWebEngineSettings = QWebEngineView = None
    HAVE_WEB = False
    print(f"[Browser] in-app browser unavailable ({_e}) — pip install PyQt6-WebEngine")

from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGraphicsOpacityEffect,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QSlider, QSpinBox,  # NEURAL: force-control slider
    QSplitter,
    QGraphicsScene, QGraphicsView,
    QStackedWidget, QTextBrowser, QTextEdit, QVBoxLayout, QWidget, QProgressBar, QSizeGrip,
)
try:
    from earth.earth_widget import EarthWidget
    HAVE_EARTH = True
except Exception as _e:  # noqa: BLE001 - never fatal
    EarthWidget = None
    HAVE_EARTH = False
    print(f"[Earth] unavailable ({_e}) — the Earth's-eye widget will stay off.")
from core.vosk_models import DEFAULT_VOSK_MODEL, VOSK_MODEL_OPTIONS
from core.stream_resolver import StreamInfo, extract_stream_urls, is_stream_url
from core.notifications.center import NotificationCenter
from core.notifications.models import Notification
from core.notifications.priority import priority_level, sort_notifications
from memory.config_manager import get_notifications_config, save_notifications_config
from memory.config_manager import get_system_controls_config
from core.system_controls import create_system_controls_manager
try:
    from updater_ui import CheckUpdatesButton, UpdaterController
    _HAVE_UPDATER = True
except Exception as _upd_err:  # noqa: BLE001 — never fatal
    CheckUpdatesButton = None
    UpdaterController  = None
    _HAVE_UPDATER      = False
    print(f"[Updater] UI unavailable ({_upd_err}) — Check Updates button will be absent.")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent

BASE_DIR   = _base_dir()
CONFIG_DIR = BASE_DIR / "config"
API_FILE   = CONFIG_DIR / "api_keys.json"
_LOGGER = logging.getLogger("aura.shortcuts")


def build_shortcut_arguments(
    script_path: str | Path, extra_args=(), frozen: bool = False
) -> str:
    """Build a Windows argument string without losing paths containing spaces."""
    arguments = list(extra_args)
    if not frozen:
        arguments.insert(0, str(Path(script_path).resolve()))
    return subprocess.list2cmdline(arguments)


def _desktop_exec_quote(value: str | Path) -> str:
    escaped = (
        str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    )
    return f'"{escaped}"'


def _write_desktop_entry(path: Path, contents: str) -> None:
    path.write_text(contents, encoding="utf-8")
    path.chmod((path.stat().st_mode & 0o666) | 0o111)


def _windows_known_desktop_dir() -> Path | None:
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
            ]

        folder_id = _GUID(
            0xB4BFCC3A, 0xDB2C, 0x424C,
            (ctypes.c_ubyte * 8)(0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41),
        )
        result = ctypes.c_wchar_p()
        get_folder_path = ctypes.windll.shell32.SHGetKnownFolderPath
        get_folder_path.argtypes = [
            ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        get_folder_path.restype = ctypes.c_long
        status = get_folder_path(
            ctypes.byref(folder_id), 0, None, ctypes.byref(result)
        )
        if status != 0:
            return None
        try:
            return Path(result.value) if result.value else None
        finally:
            free_memory = ctypes.windll.ole32.CoTaskMemFree
            free_memory.argtypes = [ctypes.c_void_p]
            free_memory.restype = None
            free_memory(ctypes.cast(result, ctypes.c_void_p))
    except (AttributeError, OSError, ImportError, TypeError, ctypes.ArgumentError):
        return None


def _windows_registry_desktop_dir() -> Path | None:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        value = re.sub(
            r"%([^%]+)%",
            lambda match: os.environ.get(match.group(1), match.group(0)),
            value,
        )
        return Path(os.path.expandvars(value)).expanduser()
    except (OSError, ImportError, TypeError):
        return None


def get_desktop_dir() -> Path:
    """Resolve and create the user's real Desktop without using the cwd."""
    home = Path.home()
    system = platform.system()
    candidates: list[Path] = []
    if system == "Windows":
        known = _windows_known_desktop_dir()
        registry = _windows_registry_desktop_dir()
        if known is not None:
            candidates.append(known)
        if registry is not None:
            candidates.append(registry)
        profile = Path(os.environ.get("USERPROFILE", str(home)))
        candidates.extend((profile / "Desktop", profile / "OneDrive" / "Desktop"))
    elif system == "Linux":
        config = home / ".config" / "user-dirs.dirs"
        try:
            for line in config.read_text(encoding="utf-8").splitlines():
                match = re.match(r'\s*XDG_DESKTOP_DIR\s*=\s*"([^"]+)"', line)
                if match:
                    value = match.group(1).replace("$HOME", str(home))
                    value = os.path.expandvars(value)
                    candidate = Path(value).expanduser()
                    if candidate != home:
                        candidates.append(candidate)
                    break
        except OSError:
            pass
        try:
            result = subprocess.run(
                ["xdg-user-dir", "DESKTOP"], capture_output=True, text=True,
                timeout=5, check=False,
            )
            value = result.stdout.strip()
            candidate = Path(value).expanduser() if value else home
            if candidate != home:
                candidates.append(candidate)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        candidates.append(home / "Desktop")

    for candidate in candidates:
        if candidate.is_dir():
            return candidate

    fallback = home / "Desktop"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _shortcut_interpreter() -> str:
    frozen = bool(getattr(sys, "frozen", False) or "__compiled__" in globals())
    if frozen:
        return sys.executable
    interpreter = get_python_executable(BASE_DIR)
    if not interpreter:
        raise RuntimeError(
            "No Python interpreter is available for this feature. "
            "Set AURA_PYTHON_EXECUTABLE or install Python."
        )
    python = Path(interpreter)
    if platform.system() == "Windows":
        pythonw = python.with_name("pythonw.exe")
        if pythonw.is_file():
            return str(pythonw)
    return str(python)


def _read_full_config() -> dict:
    """Read api_keys.json config dict. Returns {} on any error."""
    try:
        return json.loads(API_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_DEFAULT_W, _DEFAULT_H = 1919 , 1079
_MIN_W,     _MIN_H     = 820, 580
_LEFT_W  = 206
_RIGHT_W = 340

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

KOKORO_VOICE_GROUPS = {
    "American English — Female": (
        "af_heart", "af_bella", "af_nicole", "af_alloy", "af_aoede",
        "af_jessica", "af_kore", "af_nova", "af_river", "af_sarah", "af_sky",
    ),
    "American English — Male": (
        "am_adam", "am_michael", "am_fenrir", "am_puck", "am_echo",
        "am_eric", "am_liam", "am_onyx", "am_santa",
    ),
    "British English — Female": ("bf_alice", "bf_emma", "bf_lily", "bf_isabella"),
    "British English — Male": ("bm_daniel", "bm_fable", "bm_george", "bm_lewis"),
    "Japanese — Female": (
        "jf_alpha", "jf_gongitsune", "jf_tebukuro", "jf_nezumi",
    ),
    "Japanese — Male": ("jm_kumo",),
    "Mandarin Chinese — Female": (
        "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
    ),
    "Mandarin Chinese — Male": (
        "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
    ),
    "Spanish": ("ef_dora", "em_alex", "em_santa"),
    "French": ("ff_siwis",),
    "Hindi": ("hf_alpha", "hf_beta", "hm_omega", "hm_psi"),
    "Italian": ("if_sara", "im_nicola"),
    "Brazilian Portuguese": ("pf_dora", "pm_alex", "pm_santa"),
}

LOCAL_MODEL_SUGGESTIONS = {
    "ollama": (
        "qwen2.5:1.5b", "llama3.2:1b", "qwen2.5:3b", "llama3.2:3b",
        "qwen3:4b", "gemma3:4b",
        "phi4-mini:3.8b", "mistral:7b", "qwen2.5:7b", "llama3.1:8b",
    ),
    "lmstudio": (
        "Qwen2.5-1.5B-Instruct", "Llama-3.2-1B-Instruct",
        "Qwen2.5-3B-Instruct", "Llama-3.2-3B-Instruct",
        "Qwen3-4B", "Gemma-3-4B", "Phi-4-mini",
        "Mistral-7B-Instruct", "Qwen2.5-7B-Instruct",
    ),
}

# ── Face unlock (module-level helpers) ───────────────────────────────────────
# Uses OpenCV's YuNet (detector) + SFace (recognizer). Both are small ONNX
# models that are downloaded once into config/face_unlock/. Only 128-number
# face descriptors are stored (config/face_unlock.json) — never photos.
FACE_DIR      = CONFIG_DIR / "face_unlock"
FACE_CFG_FILE = CONFIG_DIR / "face_unlock.json"
_FACE_MODELS = (
    ("face_detection_yunet_2023mar.onnx", (
        "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
    )),
    ("face_recognition_sface_2021dec.onnx", (
        "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
    )),
)
_FACE_MODEL_MIN_BYTES = 100_000
_FACE_THRESH    = 0.38     # cosine similarity needed to count as "same person" (SFace default 0.363)
_FACE_NEED      = 3        # consecutive matching checks required before unlocking
_FACE_ENROLL_N  = 8        # face samples captured during enrolment
# YuNet reports face width in a 640-pixel-wide working frame. Assuming a
# typical ~60-degree horizontal FOV webcam (fx ≈ 554 px at 640 px width) and
# ~15 cm adult face width, >= 83 px corresponds to roughly 0-1 m from the camera.
_FACE_MIN_WIDTH = 83       # farther than roughly 1 m: reject
_FACE_MAX_WIDTH = 640      # full working width: allow up to 0 m (no too-close cutoff)
# Normalized frame-center bounds for someone sitting in the chair in front of
# the PC or laptop (rejects passers-by at the edges or out-of-position faces).
_FACE_SEAT_X_MIN = 0.25
_FACE_SEAT_X_MAX = 0.75
_FACE_SEAT_Y_MIN = 0.15
_FACE_SEAT_Y_MAX = 0.80
# Modes in which the lock/enrol overlay covers the window.
_FACE_COVER = ("pending", "prep", "lock", "enroll", "reenroll", "unlocking")


def _face_position_issue(
    fw: int, box: tuple[float, float, float, float] | None
) -> str | None:
    """Return a warning message if the face is outside the 0-1 m seated chair zone."""
    if fw < _FACE_MIN_WIDTH:
        return "MOVE CLOSER — FACE MUST BE WITHIN 1 METRE"
    if fw > _FACE_MAX_WIDTH:
        return "MOVE BACK — FACE IS TOO CLOSE"
    if box is not None:
        nx, ny, nw, nh = box
        cx = nx + nw * 0.5
        cy = ny + nh * 0.5
        if not (
            _FACE_SEAT_X_MIN <= cx <= _FACE_SEAT_X_MAX
            and _FACE_SEAT_Y_MIN <= cy <= _FACE_SEAT_Y_MAX
        ):
            return "SIT IN THE CHAIR IN FRONT OF THE CAMERA"
    return None


def _face_cfg_load() -> dict:
    cfg = {"enabled": True, "allow_skip": True, "enrolled": []}
    try:
        data = json.loads(FACE_CFG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for k in ("enabled", "allow_skip", "enrolled"):
                if k in data:
                    cfg[k] = data[k]
    except Exception:
        pass
    return cfg


def _face_cfg_save(cfg: dict) -> bool:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = FACE_CFG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg), encoding="utf-8")
        os.replace(tmp, FACE_CFG_FILE)
        return True
    except Exception as e:
        print(f"[FaceUnlock] Could not save settings: {e}")
        return False


def _face_stored_from(cfg: dict):
    """Enrolled descriptors as a unit-normalised (N, 128) array, or None."""
    try:
        import numpy as np
        arr = np.asarray(cfg.get("enrolled") or [], dtype=np.float32)
        if arr.ndim != 2 or arr.shape[0] == 0:
            return None
        n = np.linalg.norm(arr, axis=1, keepdims=True)
        n[n == 0] = 1.0
        return arr / n
    except Exception:
        return None


def _face_download(urls, dest: Path, say=None, label: str = "MODEL") -> bool:
    """Download one model file (tries each URL in turn). True on success."""
    import urllib.request
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (AURA)"})
            with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                got, last = 0, -1
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total and say:
                        pct = int(got * 100 / total) // 5 * 5
                        if pct != last:
                            last = pct
                            say(f"DOWNLOADING {label}… {pct}%")
            if tmp.stat().st_size < _FACE_MODEL_MIN_BYTES:
                raise ValueError("downloaded file too small")
            os.replace(tmp, dest)
            return True
        except Exception as e:
            print(f"[FaceUnlock] Download failed ({url}): {e}")
            try:
                tmp.unlink()
            except Exception:
                pass
    return False


class _FaceEngine:
    """Face detection + descriptor extraction (OpenCV YuNet + SFace)."""

    def __init__(self):
        self.ready = False
        self._det = None
        self._rec = None
        self._lock = threading.Lock()
        self.last_box: tuple[float, float, float, float] | None = None

    def load(self, say=None) -> bool:
        try:
            import cv2
            if not (hasattr(cv2, "FaceDetectorYN") and hasattr(cv2, "FaceRecognizerSF")):
                print("[FaceUnlock] This OpenCV build has no FaceDetectorYN / FaceRecognizerSF "
                      "(needs opencv-python 4.5.4 or newer).")
                return False
            paths = []
            for name, urls in _FACE_MODELS:
                p = FACE_DIR / name
                ok = p.exists() and p.stat().st_size >= _FACE_MODEL_MIN_BYTES
                if not ok:
                    label = "FACE MODEL" if "sface" in name else "FACE DETECTOR"
                    if say:
                        say(f"DOWNLOADING {label}… (first run only)")
                    if not _face_download(urls, p, say, label):
                        print(f"[FaceUnlock] Could not download {name}. Download it manually "
                              f"from the OpenCV Zoo and place it in: {FACE_DIR}")
                        return False
                paths.append(p)
            try:
                det = cv2.FaceDetectorYN.create(str(paths[0]), "", (320, 320), 0.8, 0.3, 5000)
                rec = cv2.FaceRecognizerSF.create(str(paths[1]), "")
            except Exception as e:
                print(f"[FaceUnlock] Model load failed ({e}) — deleting so it re-downloads next run.")
                for p in paths:
                    try:
                        p.unlink()
                    except Exception:
                        pass
                return False
            self._det, self._rec = det, rec
            self.ready = True
            return True
        except Exception as e:
            print(f"[FaceUnlock] Engine error: {e}")
            return False

    def analyse(self, frame):
        """→ (face_count, unit descriptor, largest face width at 640 px)."""
        import cv2
        import numpy as np
        h, w = frame.shape[:2]
        if w > 640:
            frame = cv2.resize(frame, (640, max(1, int(h * 640 / w))))
            h, w = frame.shape[:2]
        with self._lock:
            self._det.setInputSize((w, h))
            _ret, faces = self._det.detect(frame)
            if faces is None or len(faces) == 0:
                self.last_box = None
                return 0, None, 0
            min_det_w = 32.0 * w / 640.0
            good = [f for f in faces if float(f[14]) >= 0.8 and float(f[2]) >= min_det_w]
            if not good:
                self.last_box = None
                return 0, None, 0
            best = max(good, key=lambda f: float(f[2]) * float(f[3]))
            box = (
                float(best[0]) / w,
                float(best[1]) / h,
                float(best[2]) / w,
                float(best[3]) / h,
            )
            fw = int(best[2] * 640 / w)
            self.last_box = box
            # Do not run SFace recognition unless a single face is in the
            # 0-1 m seated chair zone.
            if len(good) != 1 or _face_position_issue(fw, box) is not None:
                return len(good), None, fw
            aligned = self._rec.alignCrop(frame, best)
            feat = self._rec.feature(aligned)
        feat = np.asarray(feat, dtype=np.float32).reshape(-1)
        nrm = float(np.linalg.norm(feat))
        if nrm <= 0.0:
            self.last_box = None
            return 0, None, 0
        return len(good), feat / nrm, fw

    def detect_all_faces(self, frame, min_embed_width_640: int = 40):
        """Return ``[(norm_box, unit_embedding_or_None, width_at_640), ...]``
        for every detected face in ``frame`` regardless of count or seated zone.

        Reuses the already-loaded YuNet/SFace models under ``self._lock`` for
        Room Watch intruder alerts without altering face-unlock behaviour.
        """
        import cv2
        import numpy as np
        if not self.ready or self._det is None or self._rec is None:
            return []
        h, w = frame.shape[:2]
        if h <= 0 or w <= 0:
            return []
        if w > 640:
            frame = cv2.resize(frame, (640, max(1, int(h * 640 / w))))
            h, w = frame.shape[:2]
        results = []
        with self._lock:
            self._det.setInputSize((w, h))
            _ret, faces = self._det.detect(frame)
            if faces is None or len(faces) == 0:
                return []
            min_det_w = 24.0 * w / 640.0
            for f in faces:
                if float(f[14]) < 0.7 or float(f[2]) < min_det_w:
                    continue
                box = (
                    float(f[0]) / w,
                    float(f[1]) / h,
                    float(f[2]) / w,
                    float(f[3]) / h,
                )
                fw = int(f[2] * 640 / w)
                if fw < int(min_embed_width_640):
                    results.append((box, None, fw))
                    continue
                try:
                    aligned = self._rec.alignCrop(frame, f)
                    feat = np.asarray(self._rec.feature(aligned), dtype=np.float32).reshape(-1)
                    nrm = float(np.linalg.norm(feat))
                    unit = (feat / nrm) if nrm > 0.0 else None
                except Exception:
                    unit = None
                results.append((box, unit, fw))
        return results


class C:
    BG        = "#000000"
    PANEL     = "#000000"
    PANEL2    = "#000000"
    BORDER    = "#5a341a"
    BORDER_B  = "#ff9224"
    BORDER_A  = "#8a4f22"
    PRI       = "#ff9224"
    PRI_DIM   = "#9a5416"
    PRI_GHO   = "#2c1400"
    ACC       = "#ff6b00"
    ACC2      = "#ffcc00"
    GREEN     = "#00ff88"
    GREEN_D   = "#00aa55"
    RED       = "#ff3355"
    MUTED_C   = "#ff3366"
    TEXT      = "#ffdcb0"
    TEXT_DIM  = "#8a5a34"
    TEXT_MED  = "#cf9a5c"
    WHITE     = "#fff6ec"
    DARK      = "#000000"
    BAR_BG    = "#000000"


# Ana renge (accent) bağlı anahtarlar — durum renkleri (ACC, GREEN, RED…) sabit kalır
_HUE_LINKED = (
    "BG", "PANEL", "PANEL2", "BORDER", "BORDER_B", "BORDER_A",
    "PRI", "PRI_DIM", "PRI_GHO", "TEXT", "TEXT_DIM", "TEXT_MED",
    "WHITE", "DARK", "BAR_BG",
)
_PALETTE_DEFAULTS: dict[str, str] = {k: getattr(C, k) for k in _HUE_LINKED}

DEFAULT_UI_COLOR = _PALETTE_DEFAULTS["PRI"]


def apply_ui_accent(accent_hex: str) -> bool:
    """
    Seçilen accent rengine göre tüm turkuaz-ailesi paleti yeniden türetir
    (hue kaydırma — parlaklık/doygunluk oranları korunur, tasarım bozulmaz).
    Boyanan öğeler (HUD, dalga formu, metrikler) bir sonraki karede yeni
    rengi alır; stylesheet tabanlı paneller yeniden kurulduklarında alır.
    """
    import colorsys

    accent_hex = (accent_hex or "").strip().lower()
    if not (accent_hex.startswith("#") and len(accent_hex) == 7):
        return False
    try:
        int(accent_hex[1:], 16)
    except ValueError:
        return False

    def _hsv(h: str) -> tuple[float, float, float]:
        r = int(h[1:3], 16) / 255
        g = int(h[3:5], 16) / 255
        b = int(h[5:7], 16) / 255
        return colorsys.rgb_to_hsv(r, g, b)

    base_h            = _hsv(_PALETTE_DEFAULTS["PRI"])[0]
    acc_h, acc_s, _av = _hsv(accent_hex)
    dh   = acc_h - base_h
    grey = acc_s < 0.08   # griye yakın accent → tüm tema desaturize edilir

    for key, hex0 in _PALETTE_DEFAULTS.items():
        h, s, v = _hsv(hex0)
        if grey:
            s *= 0.15
        r, g, b = colorsys.hsv_to_rgb((h + dh) % 1.0, s, v)
        setattr(C, key, "#{:02x}{:02x}{:02x}".format(
            int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5)))
    return True


def current_palette() -> dict[str, str]:
    """C sınıfındaki accent'e bağlı renklerin anlık kopyası."""
    return {k: getattr(C, k) for k in _HUE_LINKED}


def retheme_all_widgets(old: dict[str, str], new: dict[str, str]) -> None:
    """
    CANLI tam tema değişimi. Uygulamadaki HER widget'ın stylesheet'inde eski
    palet renklerini yenileriyle değiştirir ve yeniden çizdirir. Böylece renk
    değişimi yalnızca boyanan öğelerde değil, panel/buton/kenarlık dahil tüm
    arayüzde ANINDA uygulanır — yeniden başlatma gerekmez.
    """
    mapping = {old[k].lower(): new[k].lower()
               for k in old if old[k].lower() != new.get(k, old[k]).lower()}
    if not mapping:
        return
    app = QApplication.instance()
    if app is None:
        return
    for w in app.allWidgets():
        try:
            ss = w.styleSheet()
            if ss:
                s2 = ss
                for o, n in mapping.items():
                    if o in s2:
                        s2 = s2.replace(o, n)
                if s2 != ss:
                    w.setStyleSheet(s2)
            if w.objectName() == "EarthWidget" and not w.isWindow():
                w.setStyleSheet(
                    "QWidget#EarthWidget { background: transparent; border: none; }"
                )
            w.update()
        except Exception:
            pass


def qcol(h: str, a: int = 255) -> QColor:
    c = QColor(h); c.setAlpha(a); return c


# ═══════════════════════════════════════════════════════════════════════════
#  MOTION ENGINE — holographic open / close for every floating panel & window
#
#  Floating panels (children of the HUD) are animated with a *ghost*: one cached
#  snapshot of the panel is painted scaled / faded / scan-revealed by a tiny
#  click-through widget, while the real panel is shown or hidden instantly. The
#  panel never re-lays-out or repaints during the animation (cheap, 60 fps) and
#  its visibility semantics — isVisible(), hideEvent, deleteLater() — are exactly
#  what they were before.
#
#  Top-level windows (browser, graph, news player, main window, mini orb) use the
#  OS compositor instead: windowOpacity plus a short glide, no repaint at all.
#
#  Set AURA_REDUCE_MOTION=1 to switch every animation off.
# ═══════════════════════════════════════════════════════════════════════════
_MOTION_ON = os.environ.get("AURA_REDUCE_MOTION", "0").strip().lower() not in (
    "1", "true", "yes", "on")

_MO_OPEN_MS    = 300      # panel: materialise
_MO_CLOSE_MS   = 190      # panel: dematerialise
_MO_WIN_IN_MS  = 280      # window: fade + glide in
_MO_WIN_OUT_MS = 160      # window: fade + glide out
_MO_MAX_PIXELS = 2_400_000  # bigger panels than this skip the ghost (stay instant)
_MO_LIVE: set = set()     # keeps running ghosts referenced


def _mo_alive(o) -> bool:
    if o is None:
        return False
    try:
        from PyQt6 import sip
        return not sip.isdeleted(o)
    except Exception:
        return True


class _MotionGhost(QWidget):
    """Click-through snapshot player. Parent = the panel's own parent, so it sits
    in the same coordinate space and stacks above the panel."""

    _M = 20          # margin around the panel for brackets / glow

    def __init__(self, target: QWidget, pix: QPixmap):
        super().__init__(target.parentWidget())
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._t = target
        self._pm = pix
        self._sz = pix.deviceIndependentSize()
        self._s = 0.0              # 0 = gone … 1 = fully materialised
        self._opening = True
        self._fx = None
        self._anim = None
        self._geo = QRect()
        self._sync_geometry()
        _MO_LIVE.add(self)
        self.destroyed.connect(lambda *_a, g=self: _MO_LIVE.discard(g))

    # ── geometry / veil ─────────────────────────────────────────────────────
    def _sync_geometry(self) -> None:
        try:
            g = self._t.geometry()
        except RuntimeError:
            return
        if g != self._geo:
            self._geo = g
            m = self._M
            self.setGeometry(g.adjusted(-m, -m, m, m))

    def veil(self) -> None:
        """Make the real panel invisible while the ghost stands in for it."""
        t = self._t
        if t.graphicsEffect() is None:
            fx = QGraphicsOpacityEffect(t)
            fx.setOpacity(0.0)
            t.setGraphicsEffect(fx)
            self._fx = fx

    def unveil(self) -> None:
        try:
            if self._fx is not None and self._t.graphicsEffect() is self._fx:
                self._t.setGraphicsEffect(None)
        except RuntimeError:
            pass
        self._fx = None

    def refresh(self) -> None:
        """One tick after the panel was shown: callers often resize / move it right
        after show(), so re-sync, and re-grab if the size changed."""
        try:
            if not self._opening or not self._t.isVisible():
                return
            if self._t.size() != self._sz.toSize():
                self.unveil()
                pm = self._t.grab()
                self.veil()
                if not pm.isNull():
                    self._pm = pm
                    self._sz = pm.deviceIndependentSize()
            self._sync_geometry()
        except RuntimeError:
            pass

    # ── playback ────────────────────────────────────────────────────────────
    def play(self, opening: bool) -> None:
        self._opening = opening
        if self._anim is not None:
            try:
                self._anim.valueChanged.disconnect()
                self._anim.finished.disconnect()
                self._anim.stop()
                self._anim.deleteLater()
            except (RuntimeError, TypeError):
                pass
        end = 1.0 if opening else 0.0
        span = abs(end - self._s)
        base = _MO_OPEN_MS if opening else _MO_CLOSE_MS
        a = QVariantAnimation(self)
        a.setStartValue(float(self._s))
        a.setEndValue(end)
        a.setDuration(max(60, int(base * max(span, 0.25))))
        a.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
        a.valueChanged.connect(self._on_tick)
        a.finished.connect(self._finish)
        self._anim = a
        if opening:
            self.veil()
        self.show()
        self.raise_()
        a.start()

    def _on_tick(self, v) -> None:
        self._s = float(v)
        if self._opening:
            self._sync_geometry()
        self.update()

    def _finish(self) -> None:
        self.unveil()
        p = self.parentWidget()
        g = self.geometry()
        self.hide()
        if p is not None:
            p.update(g)          # repaint what the ghost covered (see _HudOverlay)
        try:
            if getattr(self._t, "_mo_ghost", None) is self:
                self._t._mo_ghost = None
        except RuntimeError:
            pass
        self.deleteLater()

    # ── painting ────────────────────────────────────────────────────────────
    def paintEvent(self, _e) -> None:
        s = self._s
        if s <= 0.003:
            return
        w, h = self._sz.width(), self._sz.height()
        m = self._M
        acc = QColor(C.PRI)

        reveal = min(1.0, s * 1.18)               # scan line sweeps top → bottom
        op = min(1.0, s * 1.5)
        sx = 0.972 + 0.028 * s                    # unfolds: height lags width
        sy = 0.915 + 0.085 * s
        dy = (1.0 - s) * 8.0                      # glides up into place
        cx = m + w / 2.0
        cy = m + h / 2.0 + dy

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        p.save()
        p.translate(cx, cy)
        p.scale(sx, sy)
        p.translate(-w / 2.0, -h / 2.0)
        p.setOpacity(op)
        if reveal < 1.0:
            p.setClipRect(QRectF(-2.0, -2.0, w + 4.0, h * reveal + 2.0))
        p.drawPixmap(QPointF(0.0, 0.0), self._pm)
        p.restore()

        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        lx0 = cx - (w / 2.0) * sx
        lx1 = cx + (w / 2.0) * sx

        # scan line + trailing glow
        if reveal < 1.0:
            ly = cy + (h * reveal - h / 2.0) * sy
            fade = min(1.0, s * 7.0)
            glow = QColor(acc)
            glow.setAlpha(int((24 + 70 * (1.0 - reveal) ** 0.5) * fade))
            clear = QColor(acc)
            clear.setAlpha(0)
            grad = QLinearGradient(0.0, ly - 18.0, 0.0, ly)
            grad.setColorAt(0.0, clear)
            grad.setColorAt(1.0, glow)
            p.fillRect(QRectF(lx0, ly - 18.0, lx1 - lx0, 18.0), QBrush(grad))
            line = QColor(acc)
            line.setAlpha(int(255 * (1.0 - reveal) ** 0.55 * fade))
            p.setPen(QPen(line, 1.4))
            p.drawLine(QPointF(lx0, ly), QPointF(lx1, ly))

        # corner brackets: close in on the panel, flash, release
        ba = int(230 * math.sin(math.pi * s ** 2.2))
        if ba > 6:
            d = 3.0 + 12.0 * (1.0 - s) ** 1.5
            n = 11.0
            x0, x1 = lx0 - d, lx1 + d
            y0 = cy - (h / 2.0) * sy - d
            y1 = cy + (h / 2.0) * sy + d
            bc = QColor(acc)
            bc.setAlpha(ba)
            p.setPen(QPen(bc, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.SquareCap))
            p.drawLines([
                QLineF(x0, y0, x0 + n, y0), QLineF(x0, y0, x0, y0 + n),
                QLineF(x1, y0, x1 - n, y0), QLineF(x1, y0, x1, y0 + n),
                QLineF(x0, y1, x0 + n, y1), QLineF(x0, y1, x0, y1 - n),
                QLineF(x1, y1, x1 - n, y1), QLineF(x1, y1, x1, y1 - n),
            ])
        p.end()


class _Motion:
    quitting = False         # set once the app is really shutting down: no more fades

    # ── floating panels (ghost) ─────────────────────────────────────────────
    @staticmethod
    def _live_ghost(target):
        g = getattr(target, "_mo_ghost", None)
        return g if _mo_alive(g) else None

    @staticmethod
    def _eligible(target) -> bool:
        par = target.parentWidget()
        if par is None or target.isWindow() or not par.isVisible():
            return False
        if par.window().isMinimized() or target.graphicsEffect() is not None:
            return False
        sz = target.size()
        return (sz.width() >= 24 and sz.height() >= 16
                and sz.width() * sz.height() <= _MO_MAX_PIXELS)

    @staticmethod
    def snap(target):
        """Snapshot of a visible panel, taken just before it hides (None = skip)."""
        if _Motion._live_ghost(target) is not None:
            return False                       # a ghost already owns the picture
        if not _Motion._eligible(target):
            return None
        pm = target.grab()
        return None if pm.isNull() else pm

    @staticmethod
    def panel_in(target) -> None:
        g = _Motion._live_ghost(target)
        if g is None:
            if not _Motion._eligible(target):
                return
            pm = target.grab()
            if pm.isNull():
                return
            g = _MotionGhost(target, pm)
            target._mo_ghost = g
            QTimer.singleShot(0, g.refresh)
        g.play(True)

    @staticmethod
    def panel_out(target, pm) -> None:
        g = _Motion._live_ghost(target)
        if g is None:
            if not isinstance(pm, QPixmap):
                return
            g = _MotionGhost(target, pm)
            g._s = 1.0
            target._mo_ghost = g
        g.play(False)

    # ── top-level windows (compositor) ──────────────────────────────────────
    @staticmethod
    def _stop(owner) -> None:
        a = getattr(owner, "_mo_anim", None)
        owner._mo_anim = None
        if a is not None and _mo_alive(a):
            try:
                a.valueChanged.disconnect()
                a.finished.disconnect()
                a.stop()
                a.deleteLater()
            except (RuntimeError, TypeError):
                pass

    @staticmethod
    def _run(owner, start, end, ms, curve, on_val, on_end=None) -> None:
        _Motion._stop(owner)
        a = QVariantAnimation(owner)
        a.setStartValue(float(start))
        a.setEndValue(float(end))
        a.setDuration(max(1, int(ms)))
        a.setEasingCurve(curve if isinstance(curve, QEasingCurve) else QEasingCurve(curve))
        a.valueChanged.connect(on_val)
        if on_end is not None:
            a.finished.connect(on_end)
        owner._mo_anim = a
        a.start()

    @staticmethod
    def _glide(w, drop):
        """Return a setter that fades w and offsets it vertically; the offset is
        tracked relative so moves made by the app mid-animation are respected."""
        st = getattr(w, "_mo_state", None)
        if st is None:
            st = w._mo_state = {"off": 0}
        if st["off"] == 0:
            st["rest"] = w.pos()       # where the window sits when not animating

        def apply(s: float) -> None:
            try:
                w.setWindowOpacity(max(0.0, min(1.0, s)))
                off = int(round((1.0 - s) * drop))
                d = off - st["off"]
                if d:
                    w.move(w.x(), w.y() + d)
                    st["off"] = off
            except RuntimeError:
                pass
        return apply

    @staticmethod
    def _to_rest(w) -> None:
        """While the window is still up (and fully faded) put it back in place, so
        nothing has to move a hidden window afterwards."""
        try:
            st = getattr(w, "_mo_state", None)
            if st and st["off"]:
                rest = st.get("rest")
                if rest is not None:
                    w.move(rest)
                else:
                    w.move(w.x(), w.y() - st["off"])
                st["off"] = 0
        except RuntimeError:
            pass

    @staticmethod
    def win_restore(w) -> None:
        """Back to rest (opacity 1, no offset) — used after a window has gone."""
        if not _mo_alive(w):
            return
        try:
            st = getattr(w, "_mo_state", None)
            if st and st["off"]:
                rest = st.get("rest")
                if rest is not None:
                    w.move(rest)           # absolute: immune to frame-strut shifts on hide
                else:
                    w.move(w.x(), w.y() - st["off"])
                st["off"] = 0
            w.setWindowOpacity(1.0)
        except RuntimeError:
            pass

    @staticmethod
    def win_cancel(w) -> None:
        """Abort a fade-out in flight and snap the window back to rest."""
        if getattr(w, "_mo_fading", False) or getattr(w, "_mo_closing", False):
            w._mo_fading = False
            w._mo_closing = False
            _Motion._stop(w)
            _Motion.win_restore(w)

    @staticmethod
    def win_in(w, skip=None, rise=14, ms=_MO_WIN_IN_MS, overshoot=0.0) -> None:
        if not _MOTION_ON or (skip is not None and skip(w)):
            return
        if w.isMaximized() or w.isFullScreen() or w.isMinimized():
            return
        _Motion.win_cancel(w)
        _Motion._stop(w)
        w.setWindowOpacity(0.0)        # before the native window exists: no flash

        def start():
            # One tick later the native window is in its final place, so the glide
            # is measured from where the window really is.
            if not _mo_alive(w) or not w.isVisible():
                _Motion.win_restore(w)
                return
            apply = _Motion._glide(w, rise)
            curve = QEasingCurve(QEasingCurve.Type.OutBack if overshoot
                                 else QEasingCurve.Type.OutCubic)
            if overshoot:
                curve.setOvershoot(overshoot)

            def end():
                apply(1.0)
                try:
                    w.setWindowOpacity(1.0)
                except RuntimeError:
                    pass
            _Motion._run(w, 0.0, 1.0, ms, curve, apply, end)
        QTimer.singleShot(0, start)

    @staticmethod
    def win_fade(w, done, ms=_MO_WIN_OUT_MS, drop=8) -> None:
        """Fade a window out, then call done() (normally w.hide)."""
        if (not _MOTION_ON or _Motion.quitting or not w.isVisible()
                or w.isMinimized() or w.isMaximized() or w.isFullScreen()):
            done()
            return
        if getattr(w, "_mo_fading", False):
            return
        w._mo_fading = True
        apply = _Motion._glide(w, drop)
        s0 = max(0.05, min(1.0, w.windowOpacity()))

        def end():
            w._mo_fading = False
            _Motion._to_rest(w)
            done()
            QTimer.singleShot(0, lambda: _Motion.win_restore(w))
        _Motion._run(w, s0, 0.0, ms * s0 + 40, QEasingCurve.Type.OutCubic, apply, end)

    @staticmethod
    def win_out(w, e, skip=None) -> bool:
        """closeEvent helper. True = the close was deferred for a fade-out (the
        event has been ignored); False = go ahead and close now."""
        if getattr(w, "_mo_pass", False):
            w._mo_pass = False
            return False
        if (not _MOTION_ON or _Motion.quitting or (skip is not None and skip(w))
                or not w.isVisible() or w.isMinimized() or w.isMaximized()
                or w.isFullScreen()):
            return False
        e.ignore()
        if getattr(w, "_mo_closing", False):
            return True
        w._mo_closing = True
        apply = _Motion._glide(w, 10)
        s0 = max(0.05, min(1.0, w.windowOpacity()))

        def end():
            w._mo_closing = False
            w._mo_pass = True
            _Motion._to_rest(w)
            try:
                w.close()
            except RuntimeError:
                return
            finally:
                if _mo_alive(w):
                    w._mo_pass = False
                QTimer.singleShot(0, lambda: _Motion.win_restore(w))
        _Motion._run(w, s0, 0.0, _MO_WIN_OUT_MS * s0 + 40,
                     QEasingCurve.Type.OutCubic, apply, end)
        return True

    @staticmethod
    def main_out(win, e) -> bool:
        """Main window: fade every visible window together, then really close."""
        if getattr(win, "_mo_pass", False):
            win._mo_pass = False
            return False
        if (not _MOTION_ON or _Motion.quitting or not win.isVisible()
                or win.isMinimized() or win.isFullScreen()):
            return False
        e.ignore()
        if getattr(win, "_mo_closing", False):
            return True
        win._mo_closing = True
        wins = [x for x in QApplication.topLevelWidgets()
                if x.isVisible() and not x.isMinimized()]

        def tick(s):
            for x in wins:
                try:
                    x.setWindowOpacity(float(s))
                except RuntimeError:
                    pass

        def end():
            win._mo_closing = False
            win._mo_pass = True
            try:
                win.close()
            finally:
                if _mo_alive(win):
                    win._mo_pass = False
                for x in wins:
                    if _mo_alive(x):
                        QTimer.singleShot(0, lambda x=x: (
                            x.setWindowOpacity(1.0) if _mo_alive(x) and not x.isVisible()
                            else None))
        _Motion._run(win, 1.0, 0.0, _MO_WIN_OUT_MS + 40,
                     QEasingCurve.Type.InOutCubic, tick, end)
        return True

    @staticmethod
    def install_app_hooks(app) -> None:
        """Never stand between the OS and a log-off / shutdown."""
        try:
            app.commitDataRequest.connect(
                lambda *_a: setattr(_Motion, "quitting", True))
            app.aboutToQuit.connect(lambda: setattr(_Motion, "quitting", True))
        except Exception:
            pass


def _mo_vis(self, v, orig):
    """setVisible wrapper shared by every animated floating panel."""
    if _MOTION_ON and not _Motion.quitting:
        try:
            if v and not self.isVisible() and self.isHidden():     # explicit show()
                orig(self, True)
                _Motion.panel_in(self)
                return
            if (not v) and self.isVisible():                         # explicit hide()
                pm = _Motion.snap(self)
                orig(self, False)
                if pm is not None:
                    _Motion.panel_out(self, pm)
                return
        except Exception as exc:                                     # never break the UI
            print(f"[Motion] panel animation skipped: {exc!r}")
    orig(self, v)


def _motion_overlay(cls):
    """Class decorator: holographic open / close for a floating HUD panel."""
    orig = cls.setVisible

    def setVisible(self, v):                        # noqa: N802 (Qt override)
        _mo_vis(self, v, orig)
    cls.setVisible = setVisible
    return cls


SHOW_BUST_BACKDROP = False
REACTOR_RADIUS_FRAC = 0.235
REACTOR_RING_SPEEDS = (0.48, -0.34, 0.72, -0.55, 1.05)
REACTOR_BUTTON_RING_SCALE = 1.15
REACTOR_STATE_SPEEDS = {
    "SPEAKING": 2.8,
    "STREAMING": 2.4,
    "THINKING": 1.15,
    "PROCESSING": 1.15,
    "LISTENING": 0.90,
    "IDLE_ACTIVE": 0.90,
    "USER_SPEAKING": 1.4,
    "IDLE": 0.42,
    "INITIALISING": 0.55,
    "MUTED": 0.03,
    "SLEEPING": 0.03,
}


def _paint_hud_frame(
    p: QPainter,
    rect: QRectF,
    cut: float = 11.0,
    accent_hex: str | None = None,
    header_h: float = 0.0,
    ticks: bool = True,
    fan_side: str = "",
) -> None:
    """Shared angular, chamfered HUD frame painter (Image 1 aesthetic)."""
    r = QRectF(rect).adjusted(0.75, 0.75, -0.75, -0.75)
    c = max(4.0, min(float(cut), min(r.width(), r.height()) * 0.25))
    acc = accent_hex or C.PRI
    path = QPainterPath()
    path.moveTo(r.left() + c, r.top())
    path.lineTo(r.right() - c * 0.45, r.top())
    path.lineTo(r.right(), r.top() + c * 0.45)
    path.lineTo(r.right(), r.bottom() - c)
    path.lineTo(r.right() - c, r.bottom())
    path.lineTo(r.left() + c * 0.45, r.bottom())
    path.lineTo(r.left(), r.bottom() - c * 0.45)
    path.lineTo(r.left(), r.top() + c)
    path.closeSubpath()

    body = QLinearGradient(r.topLeft(), r.bottomLeft())
    body.setColorAt(0.0, QColor(8, 6, 4, 240))
    body.setColorAt(1.0, QColor(2, 2, 2, 248))
    p.fillPath(path, QBrush(body))

    glow = QLinearGradient(r.topLeft(), QPointF(r.left(), r.top() + 72.0))
    glow.setColorAt(0.0, qcol(acc, 34))
    glow.setColorAt(1.0, qcol(acc, 0))
    p.fillPath(path, QBrush(glow))

    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(qcol(C.BORDER_A, 210), 1.1))
    p.drawPath(path)

    # Bright chamfer highlights & top/bottom accent strips
    hi = QPen(qcol(acc, 235), 2.0)
    hi.setCapStyle(Qt.PenCapStyle.FlatCap)
    p.setPen(hi)
    p.drawLine(QPointF(r.left(), r.top() + c), QPointF(r.left() + c, r.top()))
    p.drawLine(QPointF(r.right(), r.bottom() - c), QPointF(r.right() - c, r.bottom()))
    bar_len = min(56.0, max(18.0, (r.width() - 2.0 * c) * 0.28))
    p.drawLine(QPointF(r.left() + c + 8.0, r.top()), QPointF(r.left() + c + 8.0 + bar_len, r.top()))
    p.drawLine(QPointF(r.right() - c - 8.0 - bar_len, r.bottom()), QPointF(r.right() - c - 8.0, r.bottom()))

    # Slim header separator line
    if header_h > 0.0 and r.height() > header_h + 12.0:
        hy = r.top() + header_h
        h_grad = QLinearGradient(r.left(), hy, r.right(), hy)
        h_grad.setColorAt(0.0, qcol(acc, 160))
        h_grad.setColorAt(0.55, qcol(C.BORDER, 140))
        h_grad.setColorAt(1.0, qcol(acc, 55))
        p.setPen(QPen(QBrush(h_grad), 1.0))
        p.drawLine(QPointF(r.left() + 6.0, hy), QPointF(r.right() - 6.0, hy))

    # Corner ticks & technical edge micro-ticks
    if ticks:
        p.setPen(QPen(qcol(acc, 155), 1.0))
        t = 6.0
        p.drawLine(QPointF(r.right() - t - c * 0.45, r.top() + 3.0),
                   QPointF(r.right() - c * 0.45, r.top() + 3.0))
        p.drawLine(QPointF(r.left() + 3.0, r.bottom() - t - c * 0.45),
                   QPointF(r.left() + 3.0, r.bottom() - c * 0.45))
        if r.height() > 90.0:
            edge_x = (r.right() - 2.0) if fan_side == "left" else (r.left() + 2.0)
            dx = -4.0 if fan_side == "left" else 4.0
            p.setPen(QPen(qcol(acc, 95), 1.0))
            mid_y = r.center().y()
            for dy in (-24.0, -16.0, -8.0, 0.0, 8.0, 16.0, 24.0):
                yy = mid_y + dy
                if r.top() + c + 8.0 < yy < r.bottom() - c - 8.0:
                    ln = dx * (1.3 if dy == 0.0 else 0.8)
                    p.drawLine(QPointF(edge_x, yy), QPointF(edge_x + ln, yy))


def _hud_frame_region(rect: QRect, cut: float = 12.0) -> QRegion:
    """Return the chamfered HUD frame silhouette as an integer QRegion mask."""
    w, h = rect.width(), rect.height()
    if w <= 0 or h <= 0:
        return QRegion()
    c = max(4.0, min(float(cut), min(w, h) * 0.25))
    cs = c * 0.45
    poly = QPolygon([
        QPoint(int(c), 0),
        QPoint(int(math.ceil(w - cs)), 0),
        QPoint(w, int(math.ceil(cs))),
        QPoint(w, int(math.ceil(h - c))),
        QPoint(int(math.ceil(w - c)), h),
        QPoint(int(cs), h),
        QPoint(0, int(math.ceil(h - cs))),
        QPoint(0, int(c)),
    ])
    return QRegion(poly)


def _style_angular_close_btn(btn: QPushButton, tip: str = "Close") -> None:
    btn.setText("✕")
    btn.setFixedSize(18, 18)
    btn.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if tip:
        btn.setToolTip(tip)
    btn.setStyleSheet(f"""
        QPushButton {{
            background: transparent; color: {C.TEXT_DIM};
            border: 1px solid {C.BORDER}; border-radius: 0px; padding: 0px;
        }}
        QPushButton:hover {{
            color: {C.MUTED_C}; border-color: {C.MUTED_C};
            background: rgba(255, 51, 85, 28);
        }}
    """)


@_motion_overlay
class _MoPanel(QWidget):
    """Plain QWidget with the holographic open / close — for panels that are built
    inline (PyQt only honours a setVisible override that exists from construction).
    A Python subclass is no longer a 'plain QWidget' to the style sheet engine, so
    the styled background (border, radius) has to be asked for explicitly."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._hud_frame = False
        self._hud_cut = 11.0
        self._hud_header_h = 28.0
        self._hud_fan_side = ""

    def paintEvent(self, event):
        if getattr(self, "_hud_frame", False):
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            _paint_hud_frame(
                p, QRectF(self.rect()),
                cut=getattr(self, "_hud_cut", 11.0),
                header_h=getattr(self, "_hud_header_h", 28.0),
                fan_side=getattr(self, "_hud_fan_side", ""),
            )
            p.end()
        super().paintEvent(event)


def _motion_window(cls, skip=None, close_anim=True, rise=14):
    """Class decorator: fade + glide in on show(), fade + glide out on close()."""
    if "_mo_win_patched" in cls.__dict__:
        return cls
    o_show, o_close = cls.showEvent, cls.closeEvent

    def showEvent(self, e):                         # noqa: N802
        o_show(self, e)
        if not e.spontaneous():
            _Motion.win_in(self, skip, rise=rise)

    def closeEvent(self, e):                        # noqa: N802
        if close_anim and _Motion.win_out(self, e, skip):
            return
        o_close(self, e)
    cls.showEvent = showEvent
    cls.closeEvent = closeEvent
    cls._mo_win_patched = True
    return cls


# ═══════════════════════════════════════════════════════════════════════════
#  STAGGERED OPENING — floating windows arrive one after another
#
#  Opening the news video, the USD/INR graph and the briefing text in the same
#  event-loop tick made the UI hitch: a web view is created, a page starts
#  loading and three fade-ins begin at once, so the animations were starved
#  of frames exactly when they needed them. The sequencer runs "open this
#  window" jobs one at a time, at least _MO_STAGGER_MS apart (measured from
#  the end of the previous job, so a heavy build never eats into the calm
#  gap). Every window keeps its own full open animation.
#  AURA_STAGGER_MS=<ms> changes the gap (0 = off).
# ═══════════════════════════════════════════════════════════════════════════
try:
    _MO_STAGGER_MS = max(0, int(os.environ.get("AURA_STAGGER_MS", "500")))
except ValueError:
    _MO_STAGGER_MS = 500


class _OpenSequencer(QObject):
    def __init__(self, gap_ms: int = _MO_STAGGER_MS, parent=None):
        super().__init__(parent)
        self._gap = max(0, int(gap_ms)) / 1000.0
        self._jobs: list = []          # [(key, callable)] in arrival order
        self._free_at = 0.0            # monotonic time the next job may start
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._run_next)

    def pending(self, key) -> bool:
        return any(k == key for k, _fn in self._jobs)

    def hold(self) -> None:
        """A window was just opened outside the queue: let it settle first."""
        self._free_at = max(self._free_at, time.monotonic() + self._gap)

    def submit(self, key, fn) -> None:
        """Queue fn; a job already waiting under the same key is replaced."""
        self.cancel(key)
        self._jobs.append((key, fn))
        self._arm()

    def cancel(self, key=None) -> None:
        if key is None:
            self._jobs.clear()
        else:
            self._jobs = [j for j in self._jobs if j[0] != key]
        if not self._jobs:
            self._timer.stop()

    def _arm(self) -> None:
        if self._timer.isActive() or not self._jobs:
            return
        self._timer.start(max(0, int((self._free_at - time.monotonic()) * 1000)))

    def _run_next(self) -> None:
        if not self._jobs:
            return
        _key, fn = self._jobs.pop(0)
        try:
            fn()
        except Exception as exc:                    # never break the UI
            print(f"[Motion] staggered open failed: {exc!r}")
        self._free_at = time.monotonic() + self._gap
        self._arm()



# ── Windows GPU via NVML DLL (no subprocess, no console window) ──────────────
_nvml_lib: object = None   # cached ctypes DLL
_nvml_ok:  object = None   # None=untested, True=works, False=unavailable


def _nvml_gpu_windows() -> float:
    """Return NVIDIA GPU utilisation % using nvml.dll directly — zero subprocess."""
    global _nvml_lib, _nvml_ok
    if _nvml_ok is False:
        return -1.0
    try:
        import ctypes

        class _Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        if _nvml_lib is None:
            for dll_name in ("nvml", r"C:\Windows\System32\nvml.dll"):
                try:
                    lib = ctypes.WinDLL(dll_name)
                    lib.nvmlInit_v2()
                    _nvml_lib = lib
                    break
                except Exception:
                    continue

        if _nvml_lib is None:
            _nvml_ok = False
            return -1.0

        dev = ctypes.c_void_p()
        _nvml_lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
        util = _Util()
        _nvml_lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util))
        _nvml_ok = True
        return float(util.gpu)
    except Exception:
        _nvml_ok = False
        return -1.0


# ── Vendor-agnostic GPU usage (covers Intel/AMD iGPUs, not just NVIDIA) ──────
_wmi_conn: object = None   # cached WMI COM connection (root/cimv2)
_gpu_engine_ok: object = None   # None=untested, True=works, False=unavailable
_wmi_temp_conn: object = None   # cached WMI COM connection (root/wmi)
_temp_wmi_ok: object = None     # None=untested, True=works, False=unavailable


def _gpu_usage_windows_generic() -> float:
    """
    Read the same 'GPU Engine' performance counters Task Manager's
    Performance tab uses. These are populated by the Windows GPU scheduler
    (WDDM) for EVERY GPU — Intel, AMD, NVIDIA — regardless of vendor SDKs,
    so this is what makes an integrated GPU like the UHD 630 show up.
    Zero subprocess: uses the already-imported `wmi` COM wrapper.
    """
    global _wmi_conn, _gpu_engine_ok
    if _gpu_engine_ok is False:
        return -1.0
    try:
        import wmi  # type: ignore
        if _wmi_conn is None:
            _wmi_conn = wmi.WMI(namespace="root/cimv2")
        counters = _wmi_conn.Win32_PerfFormattedData_Counters_GPUEngine()
        if not counters:
            _gpu_engine_ok = False
            return -1.0
        # Task Manager's headline % is the busiest single engine instance
        # across all GPUs/processes at that moment (engines run in
        # parallel, so summing them would over-count).
        best = 0.0
        for c in counters:
            util = float(getattr(c, "UtilizationPercentage", 0) or 0)
            if util > best:
                best = util
        _gpu_engine_ok = True
        return min(100.0, best)
    except Exception:
        _gpu_engine_ok = False
        return -1.0


def _gpu_usage_linux_sysfs() -> float:
    """Best-effort busy% straight from sysfs (AMDGPU / newer i915-Xe) — zero subprocess, zero deps."""
    import glob
    for path in (glob.glob("/sys/class/drm/card?/gpu_busy_percent")
                 + glob.glob("/sys/class/drm/card?/gt_busy_percent")):
        try:
            with open(path) as f:
                return float(f.read().strip())
        except Exception:
            continue
    return -1.0


class _SysMetrics:
    def __init__(self):
        self.cpu  = 0.0
        self.mem  = 0.0
        self.net  = 0.0   
        self.gpu  = -1.0  
        self.tmp  = -1.0  
        self._lock = threading.Lock()
        self._last_net = psutil.net_io_counters()
        self._last_net_t = time.time()
        self._running = True
        t = threading.Thread(target=self._loop, daemon=True)
        t.start()

    def _loop(self):
        if _OS == "Windows":
            try:
                import pythoncom  # type: ignore
                pythoncom.CoInitialize()
            except Exception:
                pass
        while self._running:
            try:
                self._update()
            except Exception:
                pass
            time.sleep(1.5)

    def _update(self):
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory().percent

        nc  = psutil.net_io_counters()
        now = time.time()
        dt  = now - self._last_net_t
        if dt > 0:
            sent = (nc.bytes_sent - self._last_net.bytes_sent) / dt
            recv = (nc.bytes_recv - self._last_net.bytes_recv) / dt
            net  = (sent + recv) / (1024 * 1024)
        else:
            net = 0.0
        self._last_net   = nc
        self._last_net_t = now

        gpu = self._get_gpu()

        tmp = self._get_temp()

        with self._lock:
            self.cpu = cpu
            self.mem = mem
            self.net = net
            self.gpu = gpu
            self.tmp = tmp

    def _get_gpu(self) -> float:
        # Windows: nvml.dll via ctypes (already cached in _nvml_gpu_windows)
        if _OS == "Windows":
            v = _nvml_gpu_windows()
            if v >= 0:
                return v
        else:
            # Linux / macOS: libnvidia-ml shared lib via ctypes
            try:
                import ctypes
                _lib = "libnvidia-ml.so.1" if _OS == "Linux" else "libnvidia-ml.dylib"

                class _Util(ctypes.Structure):
                    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

                nv = ctypes.CDLL(_lib)
                nv.nvmlInit_v2()
                dev = ctypes.c_void_p()
                nv.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev))
                u = _Util()
                nv.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(u))
                return float(u.gpu)
            except Exception:
                pass

        # No NVIDIA card (or NVIDIA path failed) — vendor-agnostic fallback
        # so integrated GPUs (Intel UHD, AMD APU, etc.) still register.
        if _OS == "Windows":
            v = _gpu_usage_windows_generic()
            if v >= 0:
                return v
        elif _OS == "Linux":
            v = _gpu_usage_linux_sysfs()
            if v >= 0:
                return v

        return -1.0   # N/A — zero subprocess on all platforms

    def _get_temp(self) -> float:
        # psutil — works on Linux; occasionally Windows with driver support
        try:
            temps = psutil.sensors_temperatures()
            for name in ["coretemp", "k10temp", "cpu_thermal", "acpitz",
                         "cpu-thermal", "zenpower", "it8688"]:
                if name in temps and temps[name]:
                    return temps[name][0].current
            for entries in temps.values():
                if entries:
                    return entries[0].current
        except Exception:
            pass

        # Windows: wmi module (pure Python COM, zero subprocess)
        if _OS == "Windows":
            global _wmi_temp_conn, _temp_wmi_ok
            if _temp_wmi_ok is False:
                return -1.0
            try:
                import wmi  # type: ignore
                if _wmi_temp_conn is None:
                    _wmi_temp_conn = wmi.WMI(namespace="root/wmi")
                tz = _wmi_temp_conn.MSAcpi_ThermalZoneTemperature()
                if tz:
                    _temp_wmi_ok = True
                    return (tz[0].CurrentTemperature / 10.0) - 273.15
                _temp_wmi_ok = False
            except Exception:
                _temp_wmi_ok = False

        return -1.0   # N/A — zero subprocess on all platforms

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "cpu": self.cpu,
                "mem": self.mem,
                "net": self.net,
                "gpu": self.gpu,
                "tmp": self.tmp,
            }


_metrics = _SysMetrics()

class ReactorCore(QWidget):
    """Procedural circular HUD hub modelled on Image 1's FLIGHT instrument.

    Caches all static geometry (outer compass ticks, degree labels, cardinal N
    marker, structural tracks, machined housing bezel) into a DPR-aware QPixmap
    keyed by size and live palette colours, and paints only dynamic layers
    (segmented telemetry bars, counter-rotating partial arcs, inner turbine,
    volumetric core, state indicator) each frame.
    """

    _COMPASS_TICKS = tuple(
        (deg, math.cos(math.radians(deg - 90.0)), math.sin(math.radians(deg - 90.0)))
        for deg in range(0, 360, 2)
    )
    _SEG_48 = tuple(
        (
            i,
            math.cos(math.radians(i * 7.5 - 90.0)),
            math.sin(math.radians(i * 7.5 - 90.0)),
            i * 7.5,
        )
        for i in range(48)
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._state = "INITIALISING"
        self._speaking = False
        self._muted = False
        self._assistant_name = "A.U.R.A"
        self._amp = 0.0
        self._cur_amp = 0.0
        self._cur_speed = 0.55
        self._cur_glow = 0.50
        self._tick = 0
        self._surge = 0.0
        self._shockwaves: list[float] = []
        self._micro_arcs: list[tuple[float, float, float]] = []
        self._ring_angles = [0.0, 110.0, 225.0, 40.0, 180.0]
        self._bar_levels = [0.25] * 48
        self._static_cache: QPixmap | None = None
        self._static_key: tuple | None = None

    def set_state_snapshot(
        self,
        state: str = "IDLE",
        speaking: bool = False,
        muted: bool = False,
        amp: float = 0.0,
        tick: int = 0,
        surge: float = 0.0,
        shockwaves: list[float] | None = None,
        micro_arcs: list[tuple[float, float, float]] | None = None,
        assistant_name: str = "A.U.R.A",
    ) -> None:
        self._state = str(state or "IDLE")
        self._speaking = bool(speaking)
        self._muted = bool(muted)
        self._amp = max(0.0, min(1.0, float(amp)))
        self._tick = int(tick)
        self._surge = float(surge)
        if shockwaves is not None:
            self._shockwaves = shockwaves
        if micro_arcs is not None:
            self._micro_arcs = micro_arcs
        self._assistant_name = str(assistant_name or "A.U.R.A")

    def step_animation(self) -> None:
        """Advance smooth interpolated speeds, glow, ring angles and bars."""
        st = self._state.upper()
        eff_muted = self._muted or st in ("MUTED", "SLEEPING")
        eff_speaking = (self._speaking or st in ("SPEAKING", "STREAMING")) and not eff_muted

        if eff_muted:
            tgt_speed = REACTOR_STATE_SPEEDS["MUTED"]
            tgt_glow = 0.24
        elif eff_speaking:
            tgt_speed = REACTOR_STATE_SPEEDS["SPEAKING"] + self._amp * 2.1 + self._surge * 2.5
            tgt_glow = 1.05 + self._amp * 0.45 + self._surge * 0.40
        elif st in ("THINKING", "PROCESSING"):
            tgt_speed = REACTOR_STATE_SPEEDS["THINKING"]
            tgt_glow = 0.72
        elif st in ("LISTENING", "IDLE_ACTIVE", "USER_SPEAKING"):
            tgt_speed = REACTOR_STATE_SPEEDS.get(st, 0.90)
            tgt_glow = 0.62
        else:
            tgt_speed = REACTOR_STATE_SPEEDS.get(st, 0.42)
            tgt_glow = 0.45

        self._cur_speed += (tgt_speed - self._cur_speed) * 0.12
        self._cur_glow += (tgt_glow - self._cur_glow) * 0.12
        self._cur_amp += (self._amp - self._cur_amp) * 0.30

        for idx, base_spd in enumerate(REACTOR_RING_SPEEDS):
            self._ring_angles[idx] = (self._ring_angles[idx] + base_spd * self._cur_speed) % 360.0

        phase = self._tick * (0.24 if eff_speaking else 0.06)
        scan_deg = self._ring_angles[2]
        for i in range(48):
            if eff_muted:
                tgt_b = 0.10 if (i % 6 == 0) else 0.04
            elif eff_speaking:
                drive = max(self._cur_amp, 0.30 + 0.16 * math.sin(phase * 1.3))
                wave = 0.5 + 0.5 * math.sin(phase * 1.9 + i * 0.68)
                wave2 = 0.5 + 0.5 * math.cos(phase * 1.1 - i * 0.42)
                tgt_b = min(1.0, 0.22 + drive * (0.48 * wave + 0.42 * wave2))
            else:
                deg = i * 7.5
                d_ang = abs(((deg - scan_deg + 180.0) % 360.0) - 180.0)
                sweep = max(0.0, 1.0 - d_ang / 65.0)
                tgt_b = (0.18 if eff_speaking is False else 0.22) + sweep * (0.48 if st in ("THINKING", "PROCESSING") else 0.30)
            self._bar_levels[i] += (tgt_b - self._bar_levels[i]) * 0.28

    def _ensure_static_pixmap(self, diameter: int, dpr: float, muted: bool) -> QPixmap:
        diameter = max(80, int(diameter))
        dpr_q = round(max(1.0, float(dpr)), 2)
        key = (diameter, dpr_q, C.PRI, C.ACC, C.ACC2, C.RED, C.TEXT_DIM, C.WHITE, muted)
        if self._static_cache is not None and self._static_key == key:
            return self._static_cache

        pm = QPixmap(int(round(diameter * dpr_q)), int(round(diameter * dpr_q)))
        pm.setDevicePixelRatio(dpr_q)
        pm.fill(Qt.GlobalColor.transparent)

        bp = QPainter(pm)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = cy = diameter / 2.0
        R = diameter * 0.465

        pri_hex = C.MUTED_C if muted else C.PRI
        pri = QColor(pri_hex)
        acc = QColor(C.RED if muted else C.ACC)
        wht = QColor(C.WHITE)

        # Outer compass hairline & fine tick marks (180 ticks)
        bp.setBrush(Qt.BrushStyle.NoBrush)
        bp.setPen(QPen(qcol(pri_hex, 95), 1.0))
        bp.drawEllipse(QPointF(cx, cy), R * 0.965, R * 0.965)
        bp.setPen(QPen(qcol(pri_hex, 48), 0.9))
        bp.drawEllipse(QPointF(cx, cy), R * 0.875, R * 0.875)
        bp.drawEllipse(QPointF(cx, cy), R * 0.720, R * 0.720)
        bp.drawEllipse(QPointF(cx, cy), R * 0.540, R * 0.540)
        bp.drawEllipse(QPointF(cx, cy), R * 0.435, R * 0.435)

        r_tick_out = R * 0.965
        for deg, ct, st_v in self._COMPASS_TICKS:
            if deg % 30 == 0:
                ln = R * 0.048
                bp.setPen(QPen(qcol(pri_hex, 190), 1.25))
            elif deg % 10 == 0:
                ln = R * 0.032
                bp.setPen(QPen(qcol(pri_hex, 130), 1.0))
            else:
                ln = R * 0.017
                bp.setPen(QPen(qcol(pri_hex, 68), 0.8))
            bp.drawLine(
                QPointF(cx + (r_tick_out - ln) * ct, cy + (r_tick_out - ln) * st_v),
                QPointF(cx + r_tick_out * ct, cy + r_tick_out * st_v),
            )

        # Cardinal N marker + upward chevron at top (12 o'clock)
        n_y = cy - R * 1.015
        chev = QPainterPath()
        chev.moveTo(cx, n_y - 6.0)
        chev.lineTo(cx - 4.5, n_y + 1.0)
        chev.lineTo(cx + 4.5, n_y + 1.0)
        chev.closeSubpath()
        bp.setPen(Qt.PenStyle.NoPen)
        bp.setBrush(QBrush(qcol(pri_hex, 230)))
        bp.drawPath(chev)

        n_font = QFont("Consolas", max(7, int(R * 0.055)), QFont.Weight.Bold)
        bp.setFont(n_font)
        bp.setPen(qcol(C.WHITE if not muted else C.RED, 220))
        bp.drawText(QRectF(cx - 14.0, cy - R * 0.925, 28.0, 14.0), Qt.AlignmentFlag.AlignCenter, "N")

        # Degree labels around outer compass ring
        deg_font = QFont("Consolas", max(5, int(R * 0.036)), QFont.Weight.Bold)
        bp.setFont(deg_font)
        bp.setPen(qcol(C.TEXT_DIM, 175))
        r_lbl = R * 0.896
        for deg in (30, 60, 120, 150, 210, 240, 300, 330):
            rad = math.radians(deg - 90.0)
            lx = cx + r_lbl * math.cos(rad)
            ly = cy + r_lbl * math.sin(rad)
            bp.drawText(QRectF(lx - 14.0, ly - 7.0, 28.0, 14.0), Qt.AlignmentFlag.AlignCenter, f"{deg:03d}")

        # 4 diagonal red/accent calibration notch triangles (Image 1 corner pips)
        r_pip = R * 1.008
        for deg in (45, 135, 225, 315):
            rad = math.radians(deg - 90.0)
            ux, uy = math.cos(rad), math.sin(rad)
            px_v, py_v = -uy, ux
            tip = QPointF(cx + (r_pip - 5.0) * ux, cy + (r_pip - 5.0) * uy)
            b1 = QPointF(cx + (r_pip + 2.0) * ux + 3.5 * px_v, cy + (r_pip + 2.0) * uy + 3.5 * py_v)
            b2 = QPointF(cx + (r_pip + 2.0) * ux - 3.5 * px_v, cy + (r_pip + 2.0) * uy - 3.5 * py_v)
            tri = QPainterPath()
            tri.moveTo(tip); tri.lineTo(b1); tri.lineTo(b2); tri.closeSubpath()
            bp.setPen(Qt.PenStyle.NoPen)
            bp.setBrush(QBrush(QColor(C.RED if not muted else C.MUTED_C)))
            bp.drawPath(tri)

        # Orthogonal crosshair tick hairlines
        bp.setPen(QPen(qcol(pri_hex, 85), 1.0))
        for deg in (0, 90, 180, 270):
            rad = math.radians(deg - 90.0)
            ux, uy = math.cos(rad), math.sin(rad)
            bp.drawLine(QPointF(cx + R * 0.44 * ux, cy + R * 0.44 * uy),
                        QPointF(cx + R * 0.54 * ux, cy + R * 0.54 * uy))
            bp.drawLine(QPointF(cx + R * 0.965 * ux, cy + R * 0.965 * uy),
                        QPointF(cx + R * 1.035 * ux, cy + R * 1.035 * uy))

        # Recessed metallic reactor housing bezel + bolts (neutral charcoal, no slate)
        ar = R * 0.37
        outer_grad = QLinearGradient(cx - ar, cy - ar, cx + ar, cy + ar)
        outer_grad.setColorAt(0.0, QColor(32, 28, 24, 245))
        outer_grad.setColorAt(0.5, QColor(14, 12, 11, 248))
        outer_grad.setColorAt(1.0, QColor(4, 4, 4, 252))
        bp.setBrush(QBrush(outer_grad))
        bp.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), 135), 1.4))
        bp.drawEllipse(QPointF(cx, cy), ar * 1.05, ar * 1.05)

        cav_grad = QRadialGradient(cx, cy, ar * 0.96)
        cav_grad.setColorAt(0.0, QColor(5, 4, 3, 248))
        cav_grad.setColorAt(0.78, QColor(10, 8, 7, 245))
        cav_grad.setColorAt(1.0, QColor(2, 2, 2, 252))
        bp.setBrush(QBrush(cav_grad))
        bp.setPen(QPen(QColor(0, 0, 0, 210), 1.2))
        bp.drawEllipse(QPointF(cx, cy), ar * 0.94, ar * 0.94)

        bp.setPen(Qt.PenStyle.NoPen)
        bp.setBrush(QBrush(QColor(95, 86, 76, 190)))
        bolt_r = max(1.0, ar * 0.028)
        for i in range(10):
            b_ang = math.radians(i * 36.0 + 18.0)
            bp.drawEllipse(QPointF(cx + ar * 0.99 * math.cos(b_ang), cy + ar * 0.99 * math.sin(b_ang)),
                           bolt_r, bolt_r)

        bp.end()
        self._static_cache = pm
        self._static_key = key
        return pm

    def paint_into(self, p: QPainter, cx: float, cy: float, R: float, hud=None) -> None:
        if R < 24.0:
            return
        st = self._state.upper()
        eff_muted = self._muted or st in ("MUTED", "SLEEPING")
        eff_speaking = (self._speaking or st in ("SPEAKING", "STREAMING")) and not eff_muted
        glow = self._cur_glow
        amp = self._cur_amp
        surge = self._surge
        pri_hex = C.MUTED_C if eff_muted else C.PRI
        pri = QColor(pri_hex)
        acc = QColor(C.RED if eff_muted else C.ACC)
        hot = QColor("#ffdce4" if eff_muted else C.WHITE)
        red_col = QColor(C.RED)

        # Optional legacy Iron Man bust backdrop
        if SHOW_BUST_BACKDROP and hud is not None:
            px = hud._ensure_armor_pixmap()
            if px is not None and not px.isNull():
                armor_h = R * 1.95
                armor_w = armor_h * (294.0 / 262.0)
                p.save()
                p.setOpacity(0.14)
                p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                p.drawPixmap(
                    QRectF(cx - armor_w * 0.5, cy - armor_h * 0.56, armor_w, armor_h),
                    px, QRectF(px.rect()),
                )
                p.restore()

        # Volumetric outer ambient halo
        halo_r = R * (1.12 + amp * 0.08 + surge * 0.14)
        halo_g = QRadialGradient(cx, cy, max(1.0, halo_r))
        halo_g.setColorAt(0.0, QColor(pri.red(), pri.green(), pri.blue(), min(255, int(68 * glow))))
        halo_g.setColorAt(0.45, QColor(pri.red(), pri.green(), pri.blue(), min(255, int(26 * glow))))
        halo_g.setColorAt(1.0, QColor(pri.red(), pri.green(), pri.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(halo_g))
        p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)

        # Cached static compass ring + bezel
        diam = max(96, int(round(R * 2.15)))
        try:
            dpr = float(self.devicePixelRatioF())
        except Exception:
            dpr = 1.0
        static_pm = self._ensure_static_pixmap(diam, dpr, eff_muted)
        p.drawPixmap(QPointF(cx - diam / 2.0, cy - diam / 2.0), static_pm)

        # 48-segment radial telemetry arc-bars (Image 1 red/orange bar ring)
        r_bar_in = R * 0.742
        r_bar_span = R * 0.095
        bar_w = max(2.2, R * 0.022)
        for i, ct, st_v, deg in self._SEG_48:
            lv = self._bar_levels[i]
            # Red highlight blocks on upper-right and lower-left quadrants like Image 1
            is_red_zone = (15 <= deg <= 75) or (195 <= deg <= 255)
            bar_c = red_col if (eff_muted or is_red_zone) else pri
            alpha = min(255, int((52 + 190 * lv) * (0.45 if eff_muted else min(1.25, glow + 0.2))))
            seg_len = r_bar_span * (0.30 + 0.70 * lv)
            p.setPen(QPen(QColor(bar_c.red(), bar_c.green(), bar_c.blue(), alpha), bar_w,
                          Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            p.drawLine(
                QPointF(cx + r_bar_in * ct, cy + r_bar_in * st_v),
                QPointF(cx + (r_bar_in + seg_len) * ct, cy + (r_bar_in + seg_len) * st_v),
            )

        # Counter-rotating partial arcs & notch markers
        p.setBrush(Qt.BrushStyle.NoBrush)
        arc_specs = (
            (R * 0.908, self._ring_angles[0], ((0, 86), (132, 42), (218, 66)), 2.5, pri, int(195 * min(1.2, glow))),
            (R * 0.860, self._ring_angles[1], ((20, 52), (105, 28), (185, 56), (290, 24)), 1.6, acc, int(165 * min(1.2, glow))),
            (R * 0.680, self._ring_angles[2], ((0, 74), (180, 40)), 2.2, pri, int(210 * min(1.2, glow))),
        )
        for r_arc, base_a, spans, lw, col_q, alpha in arc_specs:
            rect = QRectF(cx - r_arc, cy - r_arc, r_arc * 2.0, r_arc * 2.0)
            pen = QPen(QColor(col_q.red(), col_q.green(), col_q.blue(), max(25, min(255, alpha))), lw)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            p.setPen(pen)
            for off_deg, span_deg in spans:
                ang = (base_a + off_deg) % 360.0
                p.drawArc(rect, int(ang * 16), int(span_deg * 16))
                # End-notch tick
                rad = math.radians(-ang)
                p.drawLine(
                    QPointF(cx + (r_arc - 3.5) * math.cos(rad), cy + (r_arc - 3.5) * math.sin(rad)),
                    QPointF(cx + (r_arc + 3.5) * math.cos(rad), cy + (r_arc + 3.5) * math.sin(rad)),
                )

        # Mid ring: 8 chunky chamfered mechanical segments
        r_mid_in = R * 0.558
        r_mid_out = R * 0.635
        mid_off = self._ring_angles[3]
        for k in range(8):
            a_c = math.radians(mid_off + k * 45.0)
            half = math.radians(14.5)
            p1 = QPointF(cx + r_mid_in * math.cos(a_c - half), cy + r_mid_in * math.sin(a_c - half))
            p2 = QPointF(cx + r_mid_out * math.cos(a_c - half * 0.85), cy + r_mid_out * math.sin(a_c - half * 0.85))
            p3 = QPointF(cx + r_mid_out * math.cos(a_c + half * 0.85), cy + r_mid_out * math.sin(a_c + half * 0.85))
            p4 = QPointF(cx + r_mid_in * math.cos(a_c + half), cy + r_mid_in * math.sin(a_c + half))
            seg_path = QPainterPath()
            seg_path.moveTo(p1); seg_path.lineTo(p2); seg_path.lineTo(p3); seg_path.lineTo(p4); seg_path.closeSubpath()
            is_hi = (k % 2 == 0)
            fill_a = int((58 if is_hi else 24) * min(1.3, glow))
            p.setBrush(QBrush(QColor(pri.red(), pri.green(), pri.blue(), max(12, min(200, fill_a)))))
            p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), max(40, min(230, int(145 * glow)))), 1.0))
            p.drawPath(seg_path)

        # Inner Arc-Reactor segmented cells + glowing triangular/circular core
        ar = R * 0.37
        energy = min(1.85, (0.28 if eff_muted else 0.65) + (0.35 if eff_speaking else 0.0) + amp * 0.75 + surge * 0.85)
        breath = 0.94 + 0.06 * math.sin(self._tick * (0.04 if eff_muted else 0.11))

        # Torus glow behind coils
        torus_glow = QRadialGradient(cx, cy, ar * 0.94)
        torus_glow.setColorAt(0.45, QColor(pri.red(), pri.green(), pri.blue(), 0))
        torus_glow.setColorAt(0.72, QColor(pri.red(), pri.green(), pri.blue(), min(255, int(155 * min(1.2, energy) * breath))))
        torus_glow.setColorAt(0.95, QColor(pri.red(), pri.green(), pri.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(torus_glow))
        p.drawEllipse(QPointF(cx, cy), ar * 0.93, ar * 0.93)

        # 10 Machined electromagnetic coil cells
        c_in = ar * 0.54
        c_out = ar * 0.90
        coil_rot = self._ring_angles[4] * 0.15
        for i in range(10):
            ang_c = math.radians(i * 36.0 + coil_rot)
            hs = math.radians(12.0)
            p1 = QPointF(cx + c_in * math.cos(ang_c - hs), cy + c_in * math.sin(ang_c - hs))
            p2 = QPointF(cx + c_out * math.cos(ang_c - hs * 0.86), cy + c_out * math.sin(ang_c - hs * 0.86))
            p3 = QPointF(cx + c_out * math.cos(ang_c + hs * 0.86), cy + c_out * math.sin(ang_c + hs * 0.86))
            p4 = QPointF(cx + c_in * math.cos(ang_c + hs), cy + c_in * math.sin(ang_c + hs))
            poly = QPainterPath()
            poly.moveTo(p1); poly.lineTo(p2); poly.lineTo(p3); poly.lineTo(p4); poly.closeSubpath()
            cg = QLinearGradient(p1, p3)
            cg.setColorAt(0.0, QColor(36, 28, 22, 245) if not eff_muted else QColor(36, 16, 20, 245))
            cg.setColorAt(0.5, QColor(18, 16, 14, 245))
            cg.setColorAt(1.0, QColor(8, 8, 8, 250))
            p.setBrush(QBrush(cg))
            p.setPen(QPen(QColor(pri.red(), pri.green(), pri.blue(), min(255, int(155 * min(1.2, energy)))), 1.0))
            p.drawPath(poly)
            for frac in (0.35, 0.65):
                rm = c_in + (c_out - c_in) * frac
                p.setPen(QPen(QColor(hot.red(), hot.green(), hot.blue(), min(255, int(125 * min(1.2, energy)))), 1.0))
                p.drawLine(
                    QPointF(cx + rm * math.cos(ang_c - hs * 0.56), cy + rm * math.sin(ang_c - hs * 0.56)),
                    QPointF(cx + rm * math.cos(ang_c + hs * 0.56), cy + rm * math.sin(ang_c + hs * 0.56)),
                )

        # Volumetric plasma core
        core_r = ar * (0.55 + amp * 0.08 + surge * 0.12) * breath
        plasma = QRadialGradient(cx, cy, max(1.0, core_r))
        plasma.setColorAt(0.0, QColor(hot.red(), hot.green(), hot.blue(), 252 if not eff_muted else 195))
        plasma.setColorAt(0.32, QColor(hot.red(), hot.green(), hot.blue(), min(255, int(220 * min(1.15, energy + 0.2)))))
        plasma.setColorAt(0.60, QColor(pri.red(), pri.green(), pri.blue(), min(255, int(205 * min(1.15, energy + 0.1)))))
        plasma.setColorAt(0.88, QColor(pri.red(), pri.green(), pri.blue(), min(255, int(85 * energy))))
        plasma.setColorAt(1.0, QColor(pri.red(), pri.green(), pri.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(plasma))
        p.drawEllipse(QPointF(cx, cy), core_r, core_r)

        # 6-blade inner turbine ring
        turb_r = ar * 0.49
        turb_rect = QRectF(cx - turb_r, cy - turb_r, turb_r * 2.0, turb_r * 2.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(16, 14, 12, 220), 2.6))
        p.drawEllipse(QPointF(cx, cy), turb_r, turb_r)
        p.setPen(QPen(QColor(hot.red(), hot.green(), hot.blue(), min(255, int(190 * min(1.2, energy)))), 1.6))
        for k in range(6):
            ang = (self._ring_angles[4] + k * 60.0) % 360.0
            p.drawArc(turb_rect, int(ang * 16), int(34 * 16))

        # Inner Mark-style triangular emitter core
        tri_r = ar * 0.28
        tri_rot = -self._ring_angles[4] * 0.22
        tri_path = QPainterPath()
        for k in range(3):
            rad = math.radians(tri_rot + k * 120.0 - 90.0)
            pt = QPointF(cx + tri_r * math.cos(rad), cy + tri_r * math.sin(rad))
            if k == 0:
                tri_path.moveTo(pt)
            else:
                tri_path.lineTo(pt)
        tri_path.closeSubpath()
        p.setPen(QPen(QColor(hot.red(), hot.green(), hot.blue(), min(255, int(225 * min(1.2, energy)))), 1.5))
        p.setBrush(QBrush(QColor(hot.red(), hot.green(), hot.blue(), min(255, int(85 * min(1.2, energy))))))
        p.drawPath(tri_path)

        # Live plasma micro-arcs
        if not eff_muted and self._micro_arcs:
            p.setBrush(Qt.BrushStyle.NoBrush)
            for a0, span, r_frac in self._micro_arcs:
                rr = ar * r_frac
                p.setPen(QPen(QColor(acc.red(), acc.green(), acc.blue(), min(255, int(185 * min(1.3, energy)))), 1.2))
                p.drawArc(QRectF(cx - rr, cy - rr, rr * 2.0, rr * 2.0),
                          int((a0 + self._ring_angles[4] * 1.4) * 16), int(span * 16))

        # Click shockwaves
        for sw in self._shockwaves:
            sw_r = ar * (0.6 + sw * 2.9)
            sw_a = max(0, min(255, int(230 * (1.0 - sw))))
            p.setPen(QPen(QColor(hot.red(), hot.green(), hot.blue(), sw_a), 2.2 * (1.0 - sw * 0.6)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(cx, cy), sw_r, sw_r)

        # State badge on inner ring + explicit red MUTED indicator when muted
        if eff_muted:
            badge_rect = QRectF(cx - 38.0, cy + R * 0.455 - 9.0, 76.0, 18.0)
            p.setBrush(QBrush(QColor(40, 6, 12, 235)))
            p.setPen(QPen(red_col, 1.3))
            p.drawRect(badge_rect)
            p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
            p.setPen(red_col)
            p.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, "MIC MUTED")
            # Red alert arc segment at top of inner ring
            r_alert = R * 0.442
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(red_col, 2.6))
            p.drawArc(QRectF(cx - r_alert, cy - r_alert, r_alert * 2.0, r_alert * 2.0), 65 * 16, 50 * 16)
        else:
            lbl_font = QFont("Consolas", max(6, int(R * 0.038)), QFont.Weight.Bold)
            lbl_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.2)
            p.setFont(lbl_font)
            p.setPen(QColor(pri.red(), pri.green(), pri.blue(), 195))
            state_txt = f"{self._assistant_name} // {st.replace('_', ' ')}"
            p.drawText(QRectF(cx - R * 0.55, cy + R * 0.445, R * 1.10, 16.0),
                       Qt.AlignmentFlag.AlignCenter, state_txt)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        R = min(self.width(), self.height()) * 0.44
        self.paint_into(p, cx, cy, R)
        p.end()


class ReactorButtonRing(QWidget):
    """Radial ring of angular hexagonal HUD control buttons around the reactor core.

    Uses a tight QRegion mask covering only the button polygons so the interior
    and gaps remain transparent to mouse events and dragged panels above never
    lose input.
    """

    toggled_panel = pyqtSignal(str)

    _ITEMS = (
        ("news",    "NEWS",    "News / Briefing",          -90.0),
        ("room",    "CAM",     "Room Watch  [F8]",         -45.0),
        ("godseye", "OSIRIS",  "God's Eye / OSIRIS  [F10]",  0.0),
        ("usdinr",  "USD/INR", "USD / INR Chart",           45.0),
        ("neural",  "NEURAL",  "Neural Map  [Ctrl+Shift+N]", 90.0),
        ("stats",   "SYS",     "System Stats",             135.0),
        ("livetv",  "LIVE TV", "Live TV (Republic World)", 180.0),
        ("weather", "WEATHER", "Weather  [F9]",           -135.0),
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self._active: dict[str, bool] = {}
        self._hover_key: str | None = None
        self._cx = 0.0
        self._cy = 0.0
        self._core_r = 120.0
        self._buttons: list[tuple[str, str, str, QPointF, float, QPainterPath]] = []

    def set_active_states(self, states: dict[str, bool]) -> None:
        cleaned = {k: bool(v) for k, v in states.items()}
        if cleaned != self._active:
            self._active = cleaned
            self.update()

    def update_ring_geometry(self, cx: float, cy: float, core_r: float, rect: QRect) -> None:
        if self.geometry() != rect:
            self.setGeometry(rect)
        self._cx = float(cx)
        self._cy = float(cy)
        self._core_r = max(48.0, float(core_r))
        self._rebuild_buttons()
        self.update()

    @staticmethod
    def _hex_path(center: QPointF, r: float) -> QPainterPath:
        path = QPainterPath()
        for k in range(6):
            ang = math.radians(k * 60.0)
            pt = QPointF(center.x() + r * math.cos(ang), center.y() + r * 0.90 * math.sin(ang))
            if k == 0:
                path.moveTo(pt)
            else:
                path.lineTo(pt)
        path.closeSubpath()
        return path

    def _rebuild_buttons(self) -> None:
        from PyQt6.QtGui import QRegion as _BtnRegion
        ring_r = self._core_r * REACTOR_BUTTON_RING_SCALE
        pod_r = max(21.0, min(31.0, self._core_r * 0.145))
        self._buttons = []
        mask = _BtnRegion()
        for key, short_lbl, tip, deg in self._ITEMS:
            rad = math.radians(deg)
            bx = self._cx + ring_r * math.cos(rad)
            by = self._cy + ring_r * math.sin(rad)
            center = QPointF(bx, by)
            path = self._hex_path(center, pod_r)
            self._buttons.append((key, short_lbl, tip, center, pod_r, path))
            poly = path.toFillPolygon().toPolygon()
            mask = mask.united(_BtnRegion(poly))
        self.setMask(mask)

    def _hit_button(self, pos: QPointF) -> tuple[str, str] | None:
        for key, _lbl, tip, _c, _r, path in self._buttons:
            if path.contains(pos):
                return key, tip
        return None

    def event(self, ev):
        if ev.type() == QEvent.Type.ToolTip:
            hit = self._hit_button(QPointF(ev.pos()))
            if hit is not None:
                from PyQt6.QtWidgets import QToolTip
                QToolTip.showText(ev.globalPos(), hit[1], self)
            else:
                from PyQt6.QtWidgets import QToolTip
                QToolTip.hideText()
            return True
        return super().event(ev)

    def mouseMoveEvent(self, ev):
        hit = self._hit_button(ev.position())
        new_key = hit[0] if hit is not None else None
        if new_key != self._hover_key:
            self._hover_key = new_key
            if new_key is not None:
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            else:
                self.unsetCursor()
            self.update()
        super().mouseMoveEvent(ev)

    def leaveEvent(self, ev):
        if self._hover_key is not None:
            self._hover_key = None
            self.unsetCursor()
            self.update()
        super().leaveEvent(ev)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            hit = self._hit_button(ev.position())
            if hit is not None:
                self.toggled_panel.emit(hit[0])
                ev.accept()
                return
        super().mousePressEvent(ev)

    @staticmethod
    def _draw_icon(p: QPainter, key: str, c: QPointF, s: float, col: QColor) -> None:
        p.save()
        pen = QPen(col, 1.35)
        pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        pen.setJoinStyle(Qt.PenJoinStyle.MiterJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        x, y = c.x(), c.y() - s * 0.16
        r = s * 0.34
        if key == "weather":
            p.drawEllipse(QPointF(x, y - 1.0), r * 0.50, r * 0.50)
            for k in range(6):
                a = math.radians(k * 60.0)
                p.drawLine(QPointF(x + r * 0.72 * math.cos(a), y - 1.0 + r * 0.72 * math.sin(a)),
                           QPointF(x + r * 1.02 * math.cos(a), y - 1.0 + r * 1.02 * math.sin(a)))
        elif key == "news":
            p.drawRect(QRectF(x - r, y - r * 0.85, r * 2.0, r * 1.65))
            p.drawLine(QPointF(x - r * 0.6, y - r * 0.3), QPointF(x + r * 0.6, y - r * 0.3))
            p.drawLine(QPointF(x - r * 0.6, y + r * 0.15), QPointF(x + r * 0.6, y + r * 0.15))
            p.drawLine(QPointF(x - r * 0.6, y + r * 0.55), QPointF(x + r * 0.1, y + r * 0.55))
        elif key == "livetv":
            p.drawRect(QRectF(x - r, y - r * 0.75, r * 2.0, r * 1.45))
            tri = QPainterPath()
            tri.moveTo(x - r * 0.25, y - r * 0.35)
            tri.lineTo(x + r * 0.42, y)
            tri.lineTo(x - r * 0.25, y + r * 0.35)
            tri.closeSubpath()
            p.setBrush(QBrush(col))
            p.drawPath(tri)
        elif key == "room":
            p.drawRect(QRectF(x - r, y - r * 0.72, r * 2.0, r * 1.44))
            p.drawEllipse(QPointF(x, y), r * 0.42, r * 0.42)
            p.drawLine(QPointF(x - r * 0.55, y), QPointF(x - r * 0.25, y))
            p.drawLine(QPointF(x + r * 0.25, y), QPointF(x + r * 0.55, y))
        elif key == "godseye":
            p.drawEllipse(QPointF(x, y), r * 0.85, r * 0.85)
            p.drawEllipse(QPointF(x, y), r * 0.40, r * 0.85)
            p.drawLine(QPointF(x - r * 0.85, y), QPointF(x + r * 0.85, y))
        elif key == "usdinr":
            p.drawLine(QPointF(x - r, y + r * 0.7), QPointF(x + r, y + r * 0.7))
            pts = _NmPolygonF([
                QPointF(x - r * 0.9, y + r * 0.35),
                QPointF(x - r * 0.3, y - r * 0.15),
                QPointF(x + r * 0.2, y + r * 0.20),
                QPointF(x + r * 0.9, y - r * 0.65),
            ])
            p.drawPolyline(pts)
        elif key == "stats":
            for idx, bh in enumerate((0.55, 0.95, 0.72)):
                bx = x + (idx - 1) * r * 0.62
                p.drawLine(QPointF(bx, y + r * 0.75), QPointF(bx, y + r * (0.75 - 1.45 * bh)))
        elif key == "neural":
            pts = (
                QPointF(x, y - r * 0.75),
                QPointF(x + r * 0.78, y),
                QPointF(x, y + r * 0.75),
                QPointF(x - r * 0.78, y),
            )
            for i in range(4):
                p.drawLine(pts[i], pts[(i + 1) % 4])
            p.drawLine(pts[0], pts[2])
            p.setBrush(QBrush(col))
            for pt in pts:
                p.drawEllipse(pt, 1.8, 1.8)
        p.restore()

    def paintEvent(self, _event):
        if not self._buttons:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        lbl_font = QFont("Consolas", 6, QFont.Weight.Bold)
        for key, short_lbl, _tip, center, pod_r, path in self._buttons:
            active = bool(self._active.get(key, False))
            hovered = (key == self._hover_key)

            if active and hovered:
                bg = qcol(C.PRI, 76)
                edge = QColor(C.WHITE)
                fg = QColor(C.WHITE)
                lw = 1.9
            elif active:
                bg = qcol(C.PRI, 48)
                edge = QColor(C.PRI)
                fg = QColor(C.WHITE)
                lw = 1.6
            elif hovered:
                bg = qcol(C.PRI, 40)
                edge = QColor(C.PRI)
                fg = QColor(C.PRI)
                lw = 1.5
            else:
                bg = QColor(8, 6, 4, 210)
                edge = qcol(C.BORDER_A, 155)
                fg = qcol(C.TEXT_DIM, 210)
                lw = 1.1

            p.setBrush(QBrush(bg))
            p.setPen(QPen(edge, lw))
            p.drawPath(path)

            # Inner active indicator pip at top vertex
            if active:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(QColor(C.PRI)))
                p.drawRect(QRectF(center.x() - 5.0, center.y() - pod_r * 0.80, 10.0, 2.0))

            self._draw_icon(p, key, center, pod_r, fg)
            p.setFont(lbl_font)
            p.setPen(fg)
            p.drawText(
                QRectF(center.x() - pod_r, center.y() + pod_r * 0.16, pod_r * 2.0, pod_r * 0.62),
                Qt.AlignmentFlag.AlignCenter,
                short_lbl,
            )
        p.end()


class HudCanvas(QWidget):
    def __init__(self, face_path: str, assistant_name: str = "A.U.R.A", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMinimumSize(300, 300)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.muted    = False
        self.speaking = False
        self.state    = "INITIALISING"
        self._assistant_name = "A.U.R.A"

        self._tick       = 0
        self._scale      = 1.0
        self._tgt_scale  = 1.0
        self._halo       = 55.0
        self._tgt_halo   = 55.0
        self._last_t     = time.time()
        self._scan       = 0.0
        self._scan2      = 180.0
        self._rings      = [0.0, 120.0, 240.0]
        self._pulses: list[float] = [0.0, 50.0, 100.0]
        self._blink      = True
        self._blink_tick = 0
        self._particles: list[list[float]] = []
        self._face_px: QPixmap | None = None
        self._bg_cache: QPixmap | None = None
        self._bg_cache_key: tuple | None = None
        self._name_font = QFont("Courier New", 11, QFont.Weight.Bold)

        # ── central ball: procedural golden data-sphere state ────────────────
        self._orb_spin = 0.0
        self._orb_trails = [
            {
                "speed_mult": random.uniform(0.3, 1.6) * random.choice([1, -1]),
                "phase":      random.uniform(0, 360),
                "tilt":       random.uniform(0.12, 0.98),
                "scale":      random.uniform(0.32, 1.08),
                "span":       random.uniform(50, 280),
                "width":      random.uniform(0.6, 1.6),
            }
            for _ in range(22)
        ]
        self._orb_dots = []
        for _ in range(64):
            theta = random.uniform(0, 360)
            phi = random.uniform(-84, 84)
            tw = random.uniform(0, 1)
            spd = random.uniform(0.5, 1.5)
            phi_rad = math.radians(phi)
            self._orb_dots.append({
                "theta": theta,
                "phi": phi,
                "tw": tw,
                "spd": spd,
                "theta_rad": math.radians(theta),
                "cos_phi": math.cos(phi_rad),
                "sin_phi": math.sin(phi_rad),
                "tw_phase": tw * 6.28,
            })

        # Live audio reactivity: _live_amp is written from the audio threads
        # (0.0–1.0), _amp_disp is the smoothed value the paint code reads.
        self._live_amp = 0.0
        self._amp_disp = 0.0
        # (frames, start_time, hop) posted by the playback thread — see
        # push_visemes(). None means "no schedule; use the plain level".
        self._visemes = None

        # ── standard-view armor + interactive Arc Reactor state ──────────────
        self._armor_src_arr = None
        self._armor_px: QPixmap | None = None
        self._armor_px_key: tuple | None = None
        self._arc_spin = 0.0
        self._arc_surge = 0.0
        self._arc_shockwaves: list[float] = []
        self._arc_geom: tuple[float, float, float] | None = None
        self._arc_arcs: list[tuple[float, float, float]] = []

        # ── central reactor core renderer (delegated) ──────────────────────
        self._reactor_core = ReactorCore(self)
        self._button_ring: ReactorButtonRing | None = None

        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._tmr.start(33)

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Compatibility hook: the central ball has no eyes, so there is
        nothing to turn. Accepted so callers written for the head never fail."""
        return None

    def push_visemes(self, frames, hop: float, at: float) -> None:
        """Thread-safe: hand over a schedule of (level, openness, width) frames.

        The ball has no mouth, so only the loudness of each frame is used —
        _step() plays the schedule out against the wall clock, in step with
        the audio going to the speakers, and the ball pulses with it.
        """
        try:
            if not frames:
                return
            hop = max(1e-3, float(hop))
            at = float(at)
            new = list(frames)
            cur = self._visemes
            if cur is not None:
                old, t0, ohop = cur
                if abs(ohop - hop) < 1e-6:
                    i = int(round((at - t0) / hop))
                    if 0 <= i <= len(old) + 1:
                        merged = old[:i] + new
                        played = int((time.time() - t0) / hop) - 2
                        if played > 60:
                            merged = merged[played:]
                            t0 += played * hop
                        self._visemes = (merged, t0, hop)
                        return
            self._visemes = (new, at, hop)
        except Exception:
            pass

    def set_audio_level(self, level: float) -> None:
        """Thread-safe entry point for the audio threads. Stores the louder of
        the incoming level and the current value so brief gaps between chunks
        don't make the ball stutter; _step() decays it back down."""
        try:
            lv = float(level)
        except (TypeError, ValueError):
            return
        if lv < 0.0:
            lv = 0.0
        elif lv > 1.0:
            lv = 1.0
        if lv > self._live_amp:
            self._live_amp = lv

    def _load_face(self, path: str):
        try:
            from PIL import Image, ImageDraw
            import io
            img = Image.open(path).convert("RGBA")
            sz  = min(img.size)
            img = img.resize((sz, sz), Image.LANCZOS)
            mk  = Image.new("L", (sz, sz), 0)
            ImageDraw.Draw(mk).ellipse((2, 2, sz - 2, sz - 2), fill=255)
            img.putalpha(mk)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            px = QPixmap(); px.loadFromData(buf.getvalue())
            self._face_px = px
        except Exception:
            self._face_px = None

    def _step(self):
        self._tick += 1
        now = time.time()

        # ── Live audio reactivity ────────────────────────────────────────────
        # A viseme schedule, if one is playing, gives the level for this exact
        # instant; otherwise fall back to the peak the audio threads pushed in.
        sched = self._visemes
        if sched is not None:
            frames, t0, hop = sched
            i = int((now - t0) / hop)
            if 0 <= i < len(frames):
                try:
                    lv = float(frames[i][0])
                    if lv > self._live_amp:
                        self._live_amp = min(1.0, lv)
                except Exception:
                    pass
            elif i >= len(frames):
                self._visemes = None        # schedule spent
        self._live_amp *= 0.86
        self._amp_disp += (self._live_amp - self._amp_disp) * 0.45

        if now - self._last_t > (0.12 if self.speaking else 0.5):
            if self.speaking:
                self._tgt_scale = random.uniform(1.06, 1.14)
                self._tgt_halo  = random.uniform(145, 190)
            elif self.muted:
                self._tgt_scale = random.uniform(0.998, 1.002)
                self._tgt_halo  = random.uniform(15, 28)
            else:
                self._tgt_scale = random.uniform(1.001, 1.008)
                self._tgt_halo  = random.uniform(48, 68)
            self._last_t = now

        sp = 0.38 if self.speaking else 0.15
        self._scale += (self._tgt_scale - self._scale) * sp
        self._halo  += (self._tgt_halo  - self._halo)  * sp

        # central ball rotation — lively while speaking, comparatively stable
        # (slow, steady) while listening / thinking / idle, near-frozen if muted
        if self.speaking:
            orb_spd = 3.4
        elif self.muted:
            orb_spd = 0.10
        else:
            orb_spd = 0.32
        orb_spd += self._amp_disp * 2.4     # audio makes the ball spin a touch faster
        self._orb_spin = (self._orb_spin + orb_spd) % 360

        # Interactive Arc Reactor dynamics
        self._arc_surge *= 0.88
        if self._arc_surge < 0.005:
            self._arc_surge = 0.0
        self._arc_shockwaves = [s + 0.045 for s in self._arc_shockwaves if s + 0.045 < 1.0]

        if self.muted:
            arc_spd = 0.16
        elif self.speaking:
            arc_spd = 3.8
        else:
            arc_spd = 0.72
        arc_spd += self._amp_disp * 4.5 + self._arc_surge * 7.5
        self._arc_spin = (self._arc_spin + arc_spd) % 360

        # Live plasma micro-arcs when reactor is energized
        energy = 0.0 if self.muted else (
            (0.45 if self.speaking else 0.12) + self._amp_disp * 0.9 + self._arc_surge * 0.9
        )
        if energy > 0.15 and random.random() < min(0.75, energy):
            a0 = random.uniform(0, 360)
            span = random.uniform(22, 68)
            r_frac = random.uniform(0.30, 0.78)
            self._arc_arcs.append((a0, span, r_frac))
        if len(self._arc_arcs) > 5:
            self._arc_arcs = self._arc_arcs[-5:]
        elif energy <= 0.15 or random.random() < 0.35:
            if self._arc_arcs:
                self._arc_arcs.pop(0)

        speeds = [1.3, -0.9, 2.0] if self.speaking else [0.55, -0.35, 0.9]
        for i, spd in enumerate(speeds):
            self._rings[i] = (self._rings[i] + spd) % 360

        self._scan  = (self._scan  + (3.0 if self.speaking else 1.3)) % 360
        self._scan2 = (self._scan2 + (-2.0 if self.speaking else -0.75)) % 360

        fw  = min(self.width(), self.height())
        lim = fw * 0.74
        spd = 4.2 if self.speaking else 2.0
        self._pulses = [r + spd for r in self._pulses if r + spd < lim]
        if len(self._pulses) < 3 and random.random() < (0.07 if self.speaking else 0.025):
            self._pulses.append(0.0)

        if self.speaking and random.random() < 0.28:
            cx, cy = self.width() / 2, self.height() / 2
            ang = random.uniform(0, 2 * math.pi)
            r_s = fw * 0.28
            self._particles.append([
                cx + math.cos(ang) * r_s, cy + math.sin(ang) * r_s,
                math.cos(ang) * random.uniform(0.9, 2.4),
                math.sin(ang) * random.uniform(0.9, 2.4) - 0.4, 1.0,
            ])
        self._particles = [
            [p[0]+p[2], p[1]+p[3], p[2]*0.97, p[3]*0.97, p[4]-0.028]
            for p in self._particles if p[4] > 0
        ]

        self._blink_tick += 1
        if self._blink_tick >= 38:
            self._blink = not self._blink
            self._blink_tick = 0

        if hasattr(self, "_reactor_core"):
            self._reactor_core.set_state_snapshot(
                state=self.state,
                speaking=self.speaking,
                muted=self.muted,
                amp=self._amp_disp,
                tick=self._tick,
                surge=self._arc_surge,
                shockwaves=self._arc_shockwaves,
                micro_arcs=self._arc_arcs,
                assistant_name=self._assistant_name,
            )
            self._reactor_core.step_animation()
        self.update()

    def _draw_orb(self, p: QPainter, cx: float, cy: float, fw: float):
        """
        Central interactive ball — a golden data-sphere built from tangled,
        independently-rotating orbital trails plus scattered shimmering light
        particles (no text). Fully procedural / vector, so it stays crisp at
        any size and animates live:
          • SPEAKING   → fast spin, bright halo, lively particle shimmer
          • LISTENING / THINKING / PROCESSING → slow, steady spin — stable
          • MUTED      → almost frozen, tinted red as an alert state
        """
        amp   = self._amp_disp
        halo  = min(255.0, self._halo + amp * 90.0)
        orb_r = fw * 0.30 * (self._scale + amp * 0.08)
        muted = self.muted
        ball_col = C.MUTED_C if muted else C.PRI

        # core glow — warm amber/gold radiating outward (red-tinted if muted)
        rr, gg, bb = (255, 60, 70) if muted else (255, 150, 40)
        grad = QRadialGradient(cx, cy, max(1.0, orb_r))
        grad.setColorAt(0.0, QColor(min(255, int(rr * 0.12 + 30)), int(gg * 0.12), int(bb * 0.12), int(halo * 0.2)))
        grad.setColorAt(0.55, QColor(min(255, int(rr * 0.6 + 30)), int(gg * 0.6), int(bb * 0.6), max(0, min(255, int(halo * 0.65)))))
        grad.setColorAt(1.0, QColor(min(255, int(rr + 30)), gg, bb, 0))
        p.setBrush(QBrush(grad))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(cx - orb_r, cy - orb_r, orb_r * 2, orb_r * 2))

        # tangled orbital wireframe trails — independently spinning ellipses
        # at varying tilts, giving the illusion of a 3-D globe of light-trails
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i, tr in enumerate(self._orb_trails):
            rot = (self._orb_spin * tr["speed_mult"] + tr["phase"]) % 360
            r_i = orb_r * tr["scale"]
            a   = max(15, min(220, int(halo * (0.95 - (i % 5) * 0.09))))
            p.save()
            p.translate(cx, cy)
            p.rotate(rot)
            rect = QRectF(-r_i, -r_i * tr["tilt"], r_i * 2, r_i * 2 * tr["tilt"])
            p.setPen(QPen(qcol(ball_col, a), tr["width"]))
            p.drawArc(rect, 0, int(tr["span"] * 16))
            p.restore()

        # scattered shimmering light particles across the sphere's surface
        spin_rad = math.radians(self._orb_spin * 0.6)
        tick_phase = self._tick * 0.06
        p.setPen(Qt.PenStyle.NoPen)
        for d in self._orb_dots:
            theta = d["theta_rad"] + spin_rad
            sin_t = math.sin(theta)
            cos_t = math.cos(theta)
            z = d["cos_phi"] * cos_t   # -1 (back) .. 1 (front)
            if z < -0.15:
                continue   # backface cull — keep the sphere illusion
            x = orb_r * d["cos_phi"] * sin_t
            y = orb_r * d["sin_phi"]
            depth  = 0.35 + 0.65 * ((z + 1) / 2)
            tw     = 0.55 + 0.45 * math.sin(tick_phase * d["spd"] + d["tw_phase"])
            a      = max(0, min(255, int(halo * 1.4 * depth * tw)))
            size   = 1.1 + 1.3 * depth
            dot_col = C.MUTED_C if muted else (C.WHITE if depth > 0.82 else C.ACC2)
            p.setBrush(QBrush(qcol(dot_col, a)))
            p.drawEllipse(QPointF(cx + x, cy + y), size, size)

    def _hit_arc_reactor(self, pos) -> bool:
        """Return True if pos is within the interactive Arc Reactor area."""
        geom = self._arc_geom
        if not geom:
            return False
        acx, acy, ar = geom
        return math.hypot(pos.x() - acx, pos.y() - acy) <= max(18.0, ar * 1.45)

    def mouseMoveEvent(self, e):
        hit = self._hit_arc_reactor(e.position())
        self._arc_hover_target = hit
        if hit:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(e)

    def leaveEvent(self, e):
        self._arc_hover_target = False
        self.unsetCursor()
        super().leaveEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._hit_arc_reactor(e.position()) and self._arc_geom:
            acx, acy, ar = self._arc_geom
            self._arc_surge = 1.0
            self._arc_shockwaves.append(0.0)
            for i in range(16):
                ang = (2 * math.pi * i / 16.0) + random.uniform(-0.14, 0.14)
                spd = random.uniform(1.8, 4.2)
                self._particles.append([
                    acx + math.cos(ang) * ar * 0.45,
                    acy + math.sin(ang) * ar * 0.45,
                    math.cos(ang) * spd,
                    math.sin(ang) * spd,
                    1.0,
                ])
            self.update()
        super().mousePressEvent(e)

    def _ensure_armor_pixmap(self) -> QPixmap | None:
        """Load and theme-tint the standard-view armor wireframe, keying out black."""
        key = (C.PRI, C.ACC, C.WHITE, self.muted)
        if self._armor_px is not None and self._armor_px_key == key:
            return self._armor_px

        armor_path = CONFIG_DIR / "hud_armor.jpg"
        if not armor_path.exists():
            return None

        try:
            import numpy as np
            from PIL import Image
            from PyQt6.QtGui import QImage

            if self._armor_src_arr is None:
                im = Image.open(armor_path).convert("RGB")
                # Tight crop around the armor wireframe (294 x 262)
                im = im.crop((112, 4, 406, 266))
                self._armor_src_arr = np.asarray(im, dtype=np.float32) / 255.0

            src = self._armor_src_arr
            h, w, _ = src.shape
            r_c, g_c, b_c = src[:, :, 0], src[:, :, 1], src[:, :, 2]
            val = np.maximum(np.maximum(r_c, g_c), b_c)

            # Smooth alpha ramp so pure black becomes transparent and HUD grid shows through
            alpha = np.clip((val - 0.04) / 0.16, 0.0, 1.0)

            pri_q = QColor(C.MUTED_C if self.muted else C.PRI)
            acc_q = QColor(C.MUTED_C if self.muted else C.ACC)
            wht_q = QColor(C.WHITE)

            pr, pg, pb = pri_q.redF(), pri_q.greenF(), pri_q.blueF()
            ar, ag, ab = acc_q.redF(), acc_q.greenF(), acc_q.blueF()
            wr, wg, wb = wht_q.redF(), wht_q.greenF(), wht_q.blueF()

            if self.muted:
                # Alert state: entire armor shifts to red
                warm_w = np.zeros_like(val)
            else:
                # Preserve two-tone collar/accent contrast while matching the chosen theme
                warm_w = np.clip((r_c - b_c - 0.08) * 3.0, 0.0, 1.0)

            base_r = pr * (1.0 - warm_w) + ar * warm_w
            base_g = pg * (1.0 - warm_w) + ag * warm_w
            base_b = pb * (1.0 - warm_w) + ab * warm_w

            # Brightest highlights blend toward white core
            hi_w = np.clip((val - 0.78) / 0.22, 0.0, 1.0) * 0.65
            if self.muted:
                hi_w *= 0.45
            out_r = (base_r * (1.0 - hi_w) + wr * hi_w) * val
            out_g = (base_g * (1.0 - hi_w) + wg * hi_w) * val
            out_b = (base_b * (1.0 - hi_w) + wb * hi_w) * val

            rgba = np.empty((h, w, 4), dtype=np.uint8)
            rgba[:, :, 0] = np.clip(out_r * 255.0, 0, 255).astype(np.uint8)
            rgba[:, :, 1] = np.clip(out_g * 255.0, 0, 255).astype(np.uint8)
            rgba[:, :, 2] = np.clip(out_b * 255.0, 0, 255).astype(np.uint8)
            rgba[:, :, 3] = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)

            qimg = QImage(rgba.data, w, h, w * 4, QImage.Format.Format_RGBA8888).copy()
            px = QPixmap.fromImage(qimg)
            self._armor_px = px
            self._armor_px_key = key
            return px
        except Exception:
            px = QPixmap(str(armor_path))
            if not px.isNull():
                self._armor_px = px
                self._armor_px_key = key
                return px
            return None

    def _draw_arc_reactor(self, p: QPainter, acx: float, acy: float, ar: float):
        """Render a physical, prominent, interactive Arc Reactor over the chest socket."""
        amp = self._amp_disp
        surge = self._arc_surge
        muted = self.muted

        energy = (0.28 if muted else 0.68) + (0.32 if self.speaking else 0.0) + amp * 0.72 + surge * 0.85
        energy = min(1.9, energy)
        breath = 0.93 + 0.07 * math.sin(self._tick * (0.05 if muted else 0.11))

        core_hex = C.MUTED_C if muted else C.PRI
        core_col = QColor(core_hex)
        hot_col = QColor("#ffdce4" if muted else C.WHITE)
        acc_col = QColor(C.MUTED_C if muted else C.ACC2)

        # 1. Prominent outer volumetric plasma bloom
        bloom_r = ar * (2.15 + amp * 0.38 + surge * 0.60) * breath
        bloom = QRadialGradient(acx, acy, max(1.0, bloom_r))
        bloom.setColorAt(0.0, QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(175 * energy))))
        bloom.setColorAt(0.38, QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(85 * energy))))
        bloom.setColorAt(1.0, QColor(core_col.red(), core_col.green(), core_col.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bloom))
        p.drawEllipse(QPointF(acx, acy), bloom_r, bloom_r)

        # 2. Deep recessed machined titanium housing + outer retention bezel
        outer_grad = QLinearGradient(acx - ar, acy - ar, acx + ar, acy + ar)
        outer_grad.setColorAt(0.0, QColor(44, 52, 64, 248))
        outer_grad.setColorAt(0.5, QColor(16, 20, 28, 250))
        outer_grad.setColorAt(1.0, QColor(6, 8, 12, 252))
        p.setBrush(QBrush(outer_grad))
        p.setPen(QPen(QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(145 * min(1.2, energy)))), 1.6))
        p.drawEllipse(QPointF(acx, acy), ar * 1.04, ar * 1.04)

        # Inner recessed cavity shadow
        cav_grad = QRadialGradient(acx, acy, ar * 0.96)
        cav_grad.setColorAt(0.0, QColor(4, 7, 12, 245))
        cav_grad.setColorAt(0.75, QColor(8, 12, 18, 245))
        cav_grad.setColorAt(1.0, QColor(2, 4, 8, 250))
        p.setBrush(QBrush(cav_grad))
        p.setPen(QPen(QColor(0, 0, 0, 200), 1.4))
        p.drawEllipse(QPointF(acx, acy), ar * 0.95, ar * 0.95)

        # 3. Glowing plasma torus channel behind the coils
        torus_r = ar * 0.74
        torus_glow = QRadialGradient(acx, acy, ar * 0.95)
        torus_glow.setColorAt(0.45, QColor(core_col.red(), core_col.green(), core_col.blue(), 0))
        torus_glow.setColorAt(0.72, QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(165 * min(1.2, energy) * breath))))
        torus_glow.setColorAt(0.95, QColor(core_col.red(), core_col.green(), core_col.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(torus_glow))
        p.drawEllipse(QPointF(acx, acy), ar * 0.94, ar * 0.94)

        # 4. 10 Machined electromagnetic coil blocks + retention rivets
        n_coils = 10
        r_in = ar * 0.54
        r_out = ar * 0.91
        for i in range(n_coils):
            ang_deg = i * (360.0 / n_coils) + self._arc_spin * 0.10
            ang_c = math.radians(ang_deg)
            half_span = math.radians(12.0)
            p1 = QPointF(acx + r_in * math.cos(ang_c - half_span), acy + r_in * math.sin(ang_c - half_span))
            p2 = QPointF(acx + r_out * math.cos(ang_c - half_span * 0.86), acy + r_out * math.sin(ang_c - half_span * 0.86))
            p3 = QPointF(acx + r_out * math.cos(ang_c + half_span * 0.86), acy + r_out * math.sin(ang_c + half_span * 0.86))
            p4 = QPointF(acx + r_in * math.cos(ang_c + half_span), acy + r_in * math.sin(ang_c + half_span))
            poly = QPainterPath()
            poly.moveTo(p1); poly.lineTo(p2); poly.lineTo(p3); poly.lineTo(p4); poly.closeSubpath()

            # 3D metallic coil gradient (dark brushed steel + subtle warm copper/silver sheen)
            coil_g = QLinearGradient(p1, p3)
            if muted:
                coil_g.setColorAt(0.0, QColor(42, 20, 26, 245))
                coil_g.setColorAt(0.5, QColor(24, 14, 18, 245))
                coil_g.setColorAt(1.0, QColor(12, 8, 10, 250))
            else:
                coil_g.setColorAt(0.0, QColor(58, 48, 40, 245))
                coil_g.setColorAt(0.5, QColor(26, 30, 38, 245))
                coil_g.setColorAt(1.0, QColor(12, 15, 22, 250))
            p.setBrush(QBrush(coil_g))
            p.setPen(QPen(QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(150 * min(1.2, energy)))), 1.0))
            p.drawPath(poly)

            # Inner glowing copper/plasma winding ribs inside each coil
            for frac in (0.35, 0.65):
                rm = r_in + (r_out - r_in) * frac
                p.setPen(QPen(QColor(hot_col.red(), hot_col.green(), hot_col.blue(), min(255, int(130 * min(1.2, energy)))), 1.0))
                p.drawLine(
                    QPointF(acx + rm * math.cos(ang_c - half_span * 0.58), acy + rm * math.sin(ang_c - half_span * 0.58)),
                    QPointF(acx + rm * math.cos(ang_c + half_span * 0.58), acy + rm * math.sin(ang_c + half_span * 0.58)),
                )

            # Recessed micro-bolt on the outer retention ring between coils
            bolt_ang = ang_c + math.radians(18.0)
            bx = acx + ar * 0.99 * math.cos(bolt_ang)
            by = acy + ar * 0.99 * math.sin(bolt_ang)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(QColor(70, 82, 98, 210)))
            p.drawEllipse(QPointF(bx, by), max(1.0, ar * 0.028), max(1.0, ar * 0.028))

        # 5. Counter-rotating outer calibration tick ring
        cal_r1 = ar * 1.06
        cal_r2 = ar * 1.13
        cal_off = -self._arc_spin * 0.55
        p.setPen(QPen(QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(125 * min(1.2, energy)))), 1.1))
        for deg in range(0, 360, 12):
            rad = math.radians(deg + cal_off)
            r_outer = cal_r2 if deg % 36 == 0 else cal_r1 + (cal_r2 - cal_r1) * 0.55
            p.drawLine(
                QPointF(acx + cal_r1 * math.cos(rad), acy + cal_r1 * math.sin(rad)),
                QPointF(acx + r_outer * math.cos(rad), acy + r_outer * math.sin(rad)),
            )

        # 6. Intense volumetric plasma core
        core_r = ar * (0.56 + amp * 0.09 + surge * 0.14) * breath
        plasma = QRadialGradient(acx, acy, max(1.0, core_r))
        plasma.setColorAt(0.0, QColor(hot_col.red(), hot_col.green(), hot_col.blue(), 252))
        plasma.setColorAt(0.30, QColor(hot_col.red(), hot_col.green(), hot_col.blue(), min(255, int(230 * min(1.15, energy + 0.25)))))
        plasma.setColorAt(0.58, QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(210 * min(1.15, energy + 0.15)))))
        plasma.setColorAt(0.86, QColor(core_col.red(), core_col.green(), core_col.blue(), min(255, int(90 * energy))))
        plasma.setColorAt(1.0, QColor(core_col.red(), core_col.green(), core_col.blue(), 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(plasma))
        p.drawEllipse(QPointF(acx, acy), core_r, core_r)

        # 7. Rotating 6-blade inner mechanical turbine / aperture ring
        turb_r = ar * 0.49
        turb_rect = QRectF(acx - turb_r, acy - turb_r, turb_r * 2, turb_r * 2)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(18, 24, 32, 210), 3.0))
        p.drawEllipse(QPointF(acx, acy), turb_r, turb_r)
        p.setPen(QPen(QColor(hot_col.red(), hot_col.green(), hot_col.blue(), min(255, int(195 * min(1.2, energy)))), 1.8))
        for k in range(6):
            ang = (self._arc_spin + k * 60.0) % 360.0
            p.drawArc(turb_rect, int(ang * 16), int(36 * 16))

        # 8. Inner Mark-style triangular emitter core
        tri_r = ar * 0.28
        tri_rot = -self._arc_spin * 0.22
        tri_path = QPainterPath()
        for k in range(3):
            rad = math.radians(tri_rot + k * 120.0 - 90.0)
            pt = QPointF(acx + tri_r * math.cos(rad), acy + tri_r * math.sin(rad))
            if k == 0:
                tri_path.moveTo(pt)
            else:
                tri_path.lineTo(pt)
        tri_path.closeSubpath()
        p.setPen(QPen(QColor(hot_col.red(), hot_col.green(), hot_col.blue(), min(255, int(225 * min(1.2, energy)))), 1.6))
        p.setBrush(QBrush(QColor(hot_col.red(), hot_col.green(), hot_col.blue(), min(255, int(90 * min(1.2, energy))))))
        p.drawPath(tri_path)

        # 9. Live electric plasma micro-arcs
        if not muted and self._arc_arcs:
            p.setBrush(Qt.BrushStyle.NoBrush)
            for a0, span, r_frac in self._arc_arcs:
                rr = ar * r_frac
                arc_rect = QRectF(acx - rr, acy - rr, rr * 2, rr * 2)
                p.setPen(QPen(QColor(acc_col.red(), acc_col.green(), acc_col.blue(), min(255, int(195 * min(1.3, energy)))), 1.3))
                p.drawArc(arc_rect, int((a0 + self._arc_spin * 1.4) * 16), int(span * 16))

        # 10. Subtle sapphire glass lens specular reflection (upper-left arc)
        glass_r = ar * 0.86
        glass_rect = QRectF(acx - glass_r, acy - glass_r, glass_r * 2, glass_r * 2)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 58), max(1.2, ar * 0.045), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(glass_rect, 118 * 16, 48 * 16)

        # 11. Click shockwaves
        for sw in self._arc_shockwaves:
            sw_r = ar * (0.6 + sw * 2.9)
            sw_a = max(0, min(255, int(235 * (1.0 - sw))))
            p.setPen(QPen(QColor(hot_col.red(), hot_col.green(), hot_col.blue(), sw_a), 2.4 * (1.0 - sw * 0.6)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QPointF(acx, acy), sw_r, sw_r)

    def _draw_standard_armor(self, p: QPainter, cx: float, cy: float, fw: float) -> float:
        """Draw the static theme-matched Iron Man wireframe and live Arc Reactor. Returns bottom Y."""
        armor_h = fw * 0.66
        armor_w = armor_h * (294.0 / 262.0)
        left = cx - armor_w * 0.5
        top = cy - armor_h * 0.52

        px = self._ensure_armor_pixmap()
        if px is not None and not px.isNull():
            p.save()
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            p.drawPixmap(QRectF(left, top, armor_w, armor_h), px, QRectF(px.rect()))
            p.restore()
        else:
            self._draw_orb(p, cx, cy, fw)
            return cy + fw * 0.30

        arc_cx = left + armor_w * 0.4955
        arc_cy = top + armor_h * 0.8286
        arc_r = armor_h * 0.148
        self._arc_geom = (arc_cx, arc_cy, arc_r)
        self._draw_arc_reactor(p, arc_cx, arc_cy, arc_r)
        return top + armor_h

    def _ensure_bg_cache(self, W: int, H: int) -> QPixmap:
        key = (W, H, C.BG, C.PRI, C.PRI_GHO)
        if self._bg_cache is not None and self._bg_cache_key == key:
            return self._bg_cache
        pm = QPixmap(max(1, W), max(1, H))
        pm.fill(qcol(C.BG))
        bp = QPainter(pm)
        bp.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Very faint technical micro-grid (Image 1 background)
        bp.setPen(QPen(qcol(C.PRI_GHO, 70), 0.75))
        for x in range(0, W, 48):
            bp.drawLine(x, 0, x, H)
        for y in range(0, H, 48):
            bp.drawLine(0, y, W, y)
        bp.setPen(QPen(qcol(C.PRI_GHO, 175), 1.0))
        for x in range(0, W, 48):
            for y in range(0, H, 48):
                bp.drawPoint(x, y)

        # Faint radial sector bearing lines from the center
        cx, cy = W / 2.0, H / 2.0
        fw = min(W, H)
        r_in, r_out = fw * 0.25, max(W, H) * 0.56
        bp.setPen(QPen(qcol(C.PRI, 22), 0.9))
        for deg in (0, 35, 90, 145, 180, 215, 270, 325):
            rad = math.radians(deg)
            bp.drawLine(
                QPointF(cx + r_in * math.cos(rad), cy + r_in * math.sin(rad)),
                QPointF(cx + r_out * math.cos(rad), cy + r_out * math.sin(rad)),
            )
        bp.end()
        self._bg_cache = pm
        self._bg_cache_key = key
        return pm

    def reactor_geometry(self) -> tuple[float, float, float]:
        """Return (cx, cy, core_radius) in HudCanvas coordinates."""
        W, H = float(self.width()), float(self.height())
        cx, cy = W / 2.0, H / 2.0
        fw = min(W, H)
        R = max(56.0, fw * REACTOR_RADIUS_FRAC)
        max_r = max(56.0, min(W, H) * 0.345)
        return cx, cy, min(R, max_r)

    def _sync_button_ring_geom(self) -> None:
        ring = getattr(self, "_button_ring", None)
        if ring is not None:
            cx, cy, R = self.reactor_geometry()
            ring.update_ring_geometry(cx, cy, R, self.rect())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_button_ring_geom()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        W, H = self.width(), self.height()
        p.drawPixmap(0, 0, self._ensure_bg_cache(W, H))

        cx, cy, R = self.reactor_geometry()
        fw = min(W, H)

        # Subtle sonar pulse rings radiating from the reactor
        for pr in self._pulses:
            a = max(0, int(115 * (1.0 - pr / max(1.0, fw * 0.74))))
            col = qcol(C.MUTED_C if self.muted else C.PRI, a)
            p.setPen(QPen(col, 1.1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(cx - pr, cy - pr, pr * 2.0, pr * 2.0))

        # Central Arc-Reactor Core (Image 1 FLIGHT hub)
        self._arc_geom = (cx, cy, R * 0.37)
        self._reactor_core.paint_into(p, cx, cy, R, hud=self)

        # Particles
        p_col = C.MUTED_C if self.muted else C.PRI
        for pt in self._particles:
            a = max(0, min(255, int(pt[4] * 255)))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(qcol(p_col, a)))
            p.drawEllipse(QPointF(pt[0], pt[1]), 2.2, 2.2)

        # Draw leader ticks from reactor outer rim toward button ring
        ring = getattr(self, "_button_ring", None)
        if ring is not None and ring.isVisible():
            r0 = R * 1.01
            r1 = R * (REACTOR_BUTTON_RING_SCALE - 0.13)
            if r1 > r0:
                p.setPen(QPen(qcol(C.MUTED_C if self.muted else C.PRI, 85), 1.0))
                for _k, _lbl, _tip, deg in ReactorButtonRing._ITEMS:
                    rad = math.radians(deg)
                    p.drawLine(
                        QPointF(cx + r0 * math.cos(rad), cy + r0 * math.sin(rad)),
                        QPointF(cx + r1 * math.cos(rad), cy + r1 * math.sin(rad)),
                    )
        p.end()

class HudButton(QPushButton):
    """Chamfered outline button in the HUD style. Draws its own frame and
    content (text, or a vector microphone icon), so no emoji are needed.
    Colours are read at paint time, so accent re-theming keeps working."""

    def __init__(self, text: str = "", kind: str = "text", parent=None):
        super().__init__(text, parent)
        self._kind  = kind      # "text" | "mic"
        self._alert = False     # True → red (used for the muted mic)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_alert(self, on: bool):
        self._alert = bool(on)
        self.update()

    def enterEvent(self, e):
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.update()
        super().leaveEvent(e)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        col = qcol(C.MUTED_C if self._alert else C.PRI)

        m, c = 1.5, 6.0
        path = QPainterPath()
        path.moveTo(m + c, m)
        path.lineTo(W - m - c, m)
        path.lineTo(W - m, m + c)
        path.lineTo(W - m, H - m - c)
        path.lineTo(W - m - c, H - m)
        path.lineTo(m + c, H - m)
        path.lineTo(m, H - m - c)
        path.lineTo(m, m + c)
        path.closeSubpath()

        if self.isDown():
            p.setBrush(QBrush(qcol(C.PRI_GHO)))
        elif self.underMouse():
            p.setBrush(QBrush(qcol(C.PRI_GHO, 170)))
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(col, 2.0))
        p.drawPath(path)

        if self._kind == "mic":
            pen = QPen(col, 1.7)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            cx, cy = W / 2.0, H / 2.0
            p.drawRoundedRect(QRectF(cx - 3.5, cy - 9, 7, 12), 3.5, 3.5)
            p.drawArc(QRectF(cx - 7, cy - 6, 14, 14), 180 * 16, 180 * 16)
            p.drawLine(QPointF(cx, cy + 8), QPointF(cx, cy + 11))
            p.drawLine(QPointF(cx - 4, cy + 11), QPointF(cx + 4, cy + 11))
            if self._alert:   # muted → slash through the icon
                p.drawLine(QPointF(cx - 9, cy - 9), QPointF(cx + 9, cy + 11))
        else:
            p.setPen(QPen(col, 1))
            p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            p.drawText(QRectF(0, 0, W, H), Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


class TitleBar(QWidget):
    """Header title with angled HUD rules on either side of the name."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(40)
        self.setMinimumWidth(250)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        y1 = H / 2.0 - 2.0
        y2 = y1 + 13.0
        pen = QPen(qcol(C.PRI), 1.4)
        p.setPen(pen)
        p.drawLine(QPointF(2, y1), QPointF(46, y1))
        p.drawLine(QPointF(46, y1), QPointF(60, y2))
        p.drawLine(QPointF(W - 60, y2), QPointF(W - 46, y1))
        p.drawLine(QPointF(W - 46, y1), QPointF(W - 2, y1))
        # Subtle Image-1 technical tick details
        p.setPen(QPen(qcol(C.PRI, 130), 1.0))
        for x in (10.0, 18.0, 26.0, 34.0):
            p.drawLine(QPointF(x, y1 - 3.0), QPointF(x, y1))
            p.drawLine(QPointF(W - x, y1 - 3.0), QPointF(W - x, y1))
        p.drawLine(QPointF(60.0, y2), QPointF(72.0, y2))
        p.drawLine(QPointF(W - 72.0, y2), QPointF(W - 60.0, y2))
        p.end()


@_motion_overlay
class StatsBox(QWidget):
    """HUD-style system stats box: chamfered frame with
    CPU / RAM / GPU / NET rows and close button. Painted with live palette colours (C.PRI)
    so accent re-theming keeps working."""

    _ROWS = ("CPU", "RAM", "GPU", "NET")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._vals = {k: "--" for k in self._ROWS}
        self.on_close = None
        self.setFixedSize(196, 156)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._close_btn = QPushButton("✕", self)
        _style_angular_close_btn(self._close_btn, "Hide System Stats")
        self._close_btn.setFixedSize(15, 15)
        self._close_btn.move(self.width() - 24, 9)
        self._close_btn.clicked.connect(self._close_clicked)

    def _close_clicked(self) -> None:
        if callable(self.on_close):
            self.on_close()
        else:
            self.hide()

    def set_values(self, cpu: str, ram: str, gpu: str, net: str):
        new_vals = {"CPU": cpu, "RAM": ram, "GPU": gpu, "NET": net}
        if new_vals == self._vals:
            return
        self._vals = new_vals
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()
        col = qcol(C.PRI)

        _paint_hud_frame(p, QRectF(2, 2, W - 4, H - 4), cut=11.0, header_h=24.0, ticks=True, fan_side="left")

        p.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
        p.setPen(QPen(col, 1))
        p.drawText(QRectF(18, 5, W - 48, 18), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "SYS // TELEMETRY")

        # rows
        font = QFont("Courier New", 10, QFont.Weight.Bold)
        p.setFont(font)
        p.setPen(QPen(col, 1))
        top, bottom = 32.0, H - 14.0
        row_h = (bottom - top) / len(self._ROWS)
        for i, key in enumerate(self._ROWS):
            y = top + i * row_h
            r_lab = QRectF(20, y, 42, row_h)
            r_sep = QRectF(64, y, 12, row_h)
            r_val = QRectF(80, y, W - 80 - 12, row_h)
            al = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
            p.drawText(r_lab, al, key)
            p.drawText(r_sep, al, ":")
            p.drawText(r_val, al, self._vals.get(key, "--"))
        p.end()


class MetricBar(QWidget):

    def __init__(self, label: str, color: str = C.PRI, parent=None):
        super().__init__(parent)
        self._label = label
        self._color = color
        self._value = 0.0       # 0–100
        self._text  = "--"
        self.setFixedHeight(38)
        self.setMinimumWidth(80)

    def set_value(self, pct: float, text: str):
        self._value = max(0.0, min(100.0, pct))
        self._text  = text
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()

        p.setBrush(QBrush(qcol(C.PANEL2)))
        p.setPen(QPen(qcol(C.BORDER_A), 1))
        p.drawRect(QRectF(1, 1, W - 2, H - 2))

        bar_h   = 4
        bar_y   = H - bar_h - 5
        bar_w   = W - 12
        bar_x   = 6
        fill_w  = int(bar_w * self._value / 100)

        p.setBrush(QBrush(qcol(C.BAR_BG)))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(QRectF(bar_x, bar_y, bar_w, bar_h))

        if self._value > 85:
            bar_col = qcol(C.RED)
        elif self._value > 65:
            bar_col = qcol(C.ACC)
        else:
            bar_col = qcol(self._color)

        if fill_w > 0:
            p.setBrush(QBrush(bar_col))
            p.drawRect(QRectF(bar_x, bar_y, fill_w, bar_h))

        p.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(8, 5, 50, 14), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self._label)

        p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        p.setPen(QPen(bar_col if self._text != "--" else qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(0, 4, W - 6, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, self._text)

class LogWidget(QTextEdit):
    _sig = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setFont(QFont("Courier New", 9))
        self.setStyleSheet(f"""
            QTextEdit {{
                background: {C.PANEL};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 0px;
                padding: 6px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG};
                width: 8px;
                border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B};
                border-radius: 0px;
                min-height: 20px;
            }}
        """)
        self._queue: list[str] = []
        self._typing  = False
        self._text    = ""
        self._pos     = 0
        self._tag     = "sys"
        self._ai_name_lc = "a.u.r.a"
        self._tmr = QTimer(self)
        self._tmr.timeout.connect(self._step)
        self._sig.connect(self._enqueue)

    def append_log(self, text: str):
        self._sig.emit(text)

    def _enqueue(self, text: str):
        self._queue.append(text)
        if not self._typing:
            self._next()

    def _next(self):
        if not self._queue:
            self._typing = False
            return
        self._typing = True
        self._text   = self._queue.pop(0)
        self._pos    = 0
        tl = self._text.lower()
        _ai_pfx = f"{self._ai_name_lc}:"
        if   tl.startswith("you:"):                              self._tag = "you"
        elif tl.startswith(_ai_pfx) or tl.startswith("aura:") or tl.startswith("a.u.r.a:"): self._tag = "ai"
        elif tl.startswith("file:"):                             self._tag = "file"
        elif "err" in tl:                                        self._tag = "err"
        else:                                                    self._tag = "sys"
        self._tmr.start(6)

    def _step(self):
        if self._pos < len(self._text):
            ch  = self._text[self._pos]
            cur = self.textCursor()
            fmt = cur.charFormat()
            col = {
                "you":  qcol(C.WHITE),
                "ai":   qcol(C.PRI),
                "err":  qcol(C.RED),
                "file": qcol(C.GREEN),
                "sys":  qcol(C.ACC2),
            }.get(self._tag, qcol(C.TEXT))
            fmt.setForeground(QBrush(col))
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(ch, fmt)
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            self._pos += 1
        else:
            self._tmr.stop()
            cur = self.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText("\n")
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            QTimer.singleShot(20, self._next)

_FILE_ICONS = {
    "image":   ("🖼", "#00d4ff"), "video":   ("🎬", "#ff6b00"),
    "audio":   ("🎵", "#cc44ff"), "pdf":     ("📄", "#ff4444"),
    "word":    ("📝", "#4488ff"), "excel":   ("📊", "#44bb44"),
    "code":    ("💻", "#ffcc00"), "archive": ("📦", "#ff8844"),
    "pptx":    ("📊", "#ff6622"), "text":    ("📃", "#aaaaaa"),
    "data":    ("🔧", "#88ddff"), "unknown": ("📎", "#888888"),
}
_EXT_TO_CAT = {
    **dict.fromkeys(["jpg","jpeg","png","gif","webp","bmp","tiff","svg","ico"], "image"),
    **dict.fromkeys(["mp4","avi","mov","mkv","wmv","flv","webm","m4v"],         "video"),
    **dict.fromkeys(["mp3","wav","ogg","m4a","aac","flac","wma","opus"],        "audio"),
    **dict.fromkeys(["pdf"],                                                     "pdf"),
    **dict.fromkeys(["doc","docx"],                                              "word"),
    **dict.fromkeys(["xls","xlsx","ods"],                                        "excel"),
    **dict.fromkeys(["ppt","pptx"],                                              "pptx"),
    **dict.fromkeys(["py","js","ts","jsx","tsx","html","css","java","c","cpp",
                     "cs","go","rs","rb","php","swift","kt","sh","sql","lua"],   "code"),
    **dict.fromkeys(["zip","rar","tar","gz","7z","bz2","xz"],                   "archive"),
    **dict.fromkeys(["txt","md","rst","log"],                                    "text"),
    **dict.fromkeys(["csv","tsv","json","xml"],                                  "data"),
}

def _file_category(path: Path) -> str:
    return _EXT_TO_CAT.get(path.suffix.lower().lstrip("."), "unknown")

def _fmt_size(size: int) -> str:
    if   size < 1024:    return f"{size} B"
    elif size < 1024**2: return f"{size/1024:.1f} KB"
    elif size < 1024**3: return f"{size/1024**2:.1f} MB"
    else:                return f"{size/1024**3:.1f} GB"


class FileDropZone(QWidget):
    file_selected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(100)
        self._current_file: str | None = None
        self._hovering  = False
        self._drag_over = False
        self._dash_offset = 0.0
        self._anim_tmr = QTimer(self)
        self._anim_tmr.timeout.connect(self._animate)
        self._anim_tmr.start(40)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._canvas = _DropCanvas(self)
        layout.addWidget(self._canvas)

    def _animate(self):
        self._dash_offset = (self._dash_offset + 0.8) % 20
        self._canvas.update()

    def dragEnterEvent(self, e: QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()
            self._drag_over = True; self._canvas.update()

    def dragLeaveEvent(self, e):
        self._drag_over = False; self._canvas.update()

    def dropEvent(self, e: QDropEvent):
        self._drag_over = False
        urls = e.mimeData().urls()
        if urls:
            path = urls[0].toLocalFile()
            if Path(path).is_file():
                self._set_file(path)
        self._canvas.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._browse()

    def enterEvent(self, e):
        self._hovering = True; self._canvas.update()

    def leaveEvent(self, e):
        self._hovering = False; self._canvas.update()

    def current_file(self) -> str | None:
        return self._current_file

    def clear_file(self):
        self._current_file = None; self._canvas.update()

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a file for AURA", str(Path.home()),
            "All Files (*.*);;"
            "Images (*.jpg *.jpeg *.png *.gif *.webp *.bmp *.svg);;"
            "Documents (*.pdf *.docx *.txt *.md *.pptx);;"
            "Data (*.csv *.xlsx *.json *.xml);;"
            "Code (*.py *.js *.ts *.html *.css *.java *.cpp *.go);;"
            "Audio (*.mp3 *.wav *.ogg *.m4a *.aac *.flac);;"
            "Video (*.mp4 *.avi *.mov *.mkv *.wmv *.webm);;"
            "Archives (*.zip *.rar *.tar *.gz *.7z)",
        )
        if path:
            self._set_file(path)

    def _set_file(self, path: str):
        self._current_file = path
        self._canvas.update()
        self.file_selected.emit(path)


class _DropCanvas(QWidget):
    def __init__(self, zone: FileDropZone):
        super().__init__(zone)
        self._z = zone

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        z    = self._z
        W, H = self.width(), self.height()
        pad  = 6
        rect = QRectF(pad, pad, W - pad * 2, H - pad * 2)

        bg_col = qcol("#1c0d00" if z._drag_over else ("#120800" if z._hovering else C.PANEL))
        c = 8.0
        box_path = QPainterPath()
        box_path.moveTo(rect.left() + c, rect.top())
        box_path.lineTo(rect.right(), rect.top())
        box_path.lineTo(rect.right(), rect.bottom() - c)
        box_path.lineTo(rect.right() - c, rect.bottom())
        box_path.lineTo(rect.left(), rect.bottom())
        box_path.lineTo(rect.left(), rect.top() + c)
        box_path.closeSubpath()
        p.setBrush(QBrush(bg_col)); p.setPen(Qt.PenStyle.NoPen)
        p.drawPath(box_path)

        if z._current_file:   border_col = qcol(C.GREEN, 200)
        elif z._drag_over:    border_col = qcol(C.PRI, 230)
        elif z._hovering:     border_col = qcol(C.BORDER_B, 200)
        else:                 border_col = qcol(C.BORDER, 160)

        pen = QPen(border_col, 1.3, Qt.PenStyle.DashLine)
        pen.setDashOffset(z._dash_offset)
        p.setPen(pen); p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(box_path)

        if z._current_file:   self._paint_file(p, W, H)
        elif z._drag_over:    self._paint_drag_over(p, W, H)
        else:                 self._paint_idle(p, W, H, z._hovering)

    def _paint_idle(self, p, W, H, hover):
        cx, cy = W / 2, H / 2
        col = qcol(C.PRI_DIM if not hover else C.PRI)
        p.setPen(QPen(col, 2)); p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawLine(QPointF(cx, cy - 14), QPointF(cx, cy + 4))
        p.drawLine(QPointF(cx - 8, cy - 6), QPointF(cx, cy - 14))
        p.drawLine(QPointF(cx + 8, cy - 6), QPointF(cx, cy - 14))
        p.drawLine(QPointF(cx - 14, cy + 4), QPointF(cx + 14, cy + 4))
        p.setFont(QFont("Courier New", 8))
        p.setPen(QPen(qcol(C.PRI_DIM if not hover else C.TEXT), 1))
        p.drawText(QRectF(0, cy + 8, W, 16), Qt.AlignmentFlag.AlignCenter,
                   "Drop file here  or  Click to Browse")
        p.setFont(QFont("Courier New", 7))
        p.setPen(QPen(qcol("#5a3a20"), 1))
        p.drawText(QRectF(0, cy + 24, W, 14), Qt.AlignmentFlag.AlignCenter,
                   "Images · Video · Audio · PDF · Docs · Code · Data")

    def _paint_drag_over(self, p, W, H):
        cx, cy = W / 2, H / 2
        p.setFont(QFont("Courier New", 20))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy - 24, W, 32), Qt.AlignmentFlag.AlignCenter, "⬇")
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.PRI), 1))
        p.drawText(QRectF(0, cy + 12, W, 16), Qt.AlignmentFlag.AlignCenter, "Release to load")

    def _paint_file(self, p, W, H):
        path = Path(self._z._current_file)
        cat  = _file_category(path)
        _icon, icon_col = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size_str = _fmt_size(path.stat().st_size)
        ext_str  = path.suffix.upper().lstrip(".") or "FILE"

        block_x, block_w = 12, 54
        badge_r = QRectF(block_x, (H - 36) / 2, block_w, 36)
        p.setBrush(QBrush(qcol(icon_col, 24)))
        p.setPen(QPen(qcol(icon_col, 190), 1.2))
        p.drawRect(badge_r)
        p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        p.setPen(QPen(qcol(icon_col), 1))
        p.drawText(badge_r, Qt.AlignmentFlag.AlignCenter, ext_str[:5])

        tx = block_x + block_w + 6
        tw = W - tx - 38

        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.WHITE), 1))
        name = path.name if len(path.name) <= 34 else path.name[:31] + "..."
        p.drawText(QRectF(tx, H * 0.18, tw, 16),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name)

        p.setFont(QFont("Courier New", 7))
        p.setPen(QPen(qcol(C.TEXT_DIM), 1))
        p.drawText(QRectF(tx, H * 0.18 + 18, tw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"{ext_str}  ·  {size_str}")

        p.setFont(QFont("Courier New", 6))
        p.setPen(QPen(qcol("#4a3018"), 1))
        par = str(path.parent)
        if len(par) > 42: par = "…" + par[-41:]
        p.drawText(QRectF(tx, H * 0.18 + 34, tw, 12),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, par)

        p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        p.setPen(QPen(qcol(C.RED, 180), 1))
        p.drawText(QRectF(W - 34, 0, 28, H), Qt.AlignmentFlag.AlignCenter, "✕")

    def mousePressEvent(self, e):
        z = self._z
        if z._current_file and e.pos().x() > self.width() - 34:
            z.clear_file()
        else:
            z.mousePressEvent(e)


@_motion_overlay
class _CameraPreview(QWidget):
    """Floating overlay that briefly shows what the camera captured."""

    _W, _H = 244, 188

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("_CameraPreview { background: transparent; border: none; }")
        self.setFixedWidth(self._W)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 7, 9, 8)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        title = QLabel("◈  VISUAL INPUT")
        title.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(title)
        hdr.addStretch()
        close_btn = QPushButton("✕")
        _style_angular_close_btn(close_btn, "Close preview")
        close_btn.setFixedSize(16, 16)
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        self._img_lbl = QLabel()
        self._img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img_lbl.setStyleSheet("background: transparent;")
        lay.addWidget(self._img_lbl)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        self.hide()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        _paint_hud_frame(p, QRectF(self.rect()), cut=9.0, header_h=24.0)
        p.end()

    def show_frame(self, img_bytes: bytes) -> None:
        px = QPixmap()
        px.loadFromData(img_bytes)
        if not px.isNull():
            max_w = self._W - 12
            scaled = px.scaled(
                max_w, 160,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._img_lbl.setPixmap(scaled)
            self._img_lbl.setFixedSize(scaled.width(), scaled.height())
            self.adjustSize()
        self.show()
        self.raise_()
        self._timer.start(6_000)   # auto-dismiss after 6 s


class _DragHeader(QWidget):
    """Header strip that drags its parent widget around inside the parent's parent."""

    def __init__(self, target: QWidget):
        super().__init__(target)
        self._target = target
        self._off = None
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setStyleSheet("background: transparent;")

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            t = self._target
            p = t.parentWidget()
            gp = ev.globalPosition().toPoint()
            base = p.mapFromGlobal(gp) if p is not None else gp
            self._off = base - t.pos()
            ev.accept()
        else:
            super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if (ev.buttons() & Qt.MouseButton.LeftButton) and self._off is not None:
            t = self._target
            p = t.parentWidget()
            gp = ev.globalPosition().toPoint()
            base = p.mapFromGlobal(gp) if p is not None else gp
            t.move_clamped(base - self._off)
            t.user_moved = True
            on_move = getattr(t, "on_move", None)
            if callable(on_move):
                on_move()
            ev.accept()
        else:
            super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._off = None
        super().mouseReleaseEvent(ev)


@_motion_overlay
class _RoomWatchBox(QWidget):
    """Always-on floating room-monitor box: live webcam preview, draggable
    by its header, with a cross in the top-right corner."""

    _W     = 244
    _IMG_W = 228

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("RoomWatchBox")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("QWidget#RoomWatchBox { background: transparent; border: none; }")
        self.setFixedWidth(self._W)
        self.user_moved = False      # True once the user has dragged it somewhere
        self.on_close = None         # callable set by MainWindow
        self.on_settings = None      # callable set by MainWindow

        lay = QVBoxLayout(self)
        lay.setContentsMargins(9, 7, 9, 9)
        lay.setSpacing(5)

        hdr_w = _DragHeader(self)
        hdr = QHBoxLayout(hdr_w)
        hdr.setContentsMargins(0, 0, 0, 2)
        hdr.setSpacing(4)

        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(dot)

        title = QLabel("ROOM WATCH")
        title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        title.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px; border: none;"
        )
        hdr.addWidget(title)
        hdr.addStretch()

        live = QLabel("● LIVE")
        live.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        live.setStyleSheet(f"color: {C.RED}; background: transparent; border: none;")
        self._live_lbl = live
        self._is_live_badge = True
        hdr.addWidget(live)

        settings_btn = QPushButton("⚙")
        settings_btn.setFixedSize(16, 16)
        settings_btn.setFont(QFont("Segoe UI Symbol", 9))
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.setToolTip("Room Watch camera & microphone settings")
        settings_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 0px;
            }}
            QPushButton:hover {{
                color: {C.PRI}; border-color: {C.PRI};
                background: {C.PRI_GHO};
            }}
        """)
        settings_btn.clicked.connect(self._settings_clicked)
        self._settings_btn = settings_btn
        hdr.addWidget(settings_btn)

        close_btn = QPushButton("✕")
        _style_angular_close_btn(close_btn, "Close room watch  [F8 to reopen]")
        close_btn.setFixedSize(16, 16)
        close_btn.clicked.connect(self._close_clicked)
        hdr.addWidget(close_btn)
        lay.addWidget(hdr_w)

        self._img = QLabel("CONNECTING…")
        self._img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._img.setFont(QFont("Courier New", 7))
        self._img.setFixedSize(self._IMG_W, 150)
        self._img.setStyleSheet(
            f"background: #000000; color: {C.TEXT_DIM};"
            f" border: 1px solid {C.BORDER}; border-radius: 0px;"
        )
        lay.addWidget(self._img)
        self.adjustSize()
        self.hide()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        _paint_hud_frame(p, QRectF(self.rect()), cut=10.0, header_h=26.0, fan_side="right")
        p.end()

    def _close_clicked(self) -> None:
        cb = self.on_close
        if callable(cb):
            cb()
        else:
            self.hide()

    def _settings_clicked(self) -> None:
        cb = self.on_settings
        if callable(cb):
            cb()

    def set_status(self, text: str, is_live: bool = False) -> None:
        """Update the preview status text and LIVE indicator badge."""
        if is_live != self._is_live_badge:
            self._is_live_badge = is_live
            if is_live:
                self._live_lbl.setText("● LIVE")
                self._live_lbl.setStyleSheet(
                    f"color: {C.RED}; background: transparent; border: none;"
                )
            else:
                self._live_lbl.setText("● OFF")
                self._live_lbl.setStyleSheet(
                    f"color: {C.TEXT_DIM}; background: transparent; border: none;"
                )
        if text:
            self._img.clear()
            self._img.setText(text)

    def move_clamped(self, pt) -> None:
        p = self.parentWidget()
        if p is None:
            self.move(pt)
            return
        x = max(0, min(pt.x(), max(0, p.width()  - self.width())))
        y = max(0, min(pt.y(), max(0, p.height() - self.height())))
        self.move(x, y)

    def set_frame(self, img_bytes: bytes) -> bool:
        """Show one JPEG frame. Returns True if the box changed size."""
        px = QPixmap()
        if not px.loadFromData(img_bytes) or px.isNull():
            return False
        if not self._is_live_badge:
            self._is_live_badge = True
            self._live_lbl.setText("● LIVE")
            self._live_lbl.setStyleSheet(
                f"color: {C.RED}; background: transparent; border: none;"
            )
        scaled = px.scaledToWidth(
            self._IMG_W, Qt.TransformationMode.SmoothTransformation
        )
        changed = (self._img.width(), self._img.height()) != (scaled.width(), scaled.height())
        if changed:
            self._img.setFixedSize(scaled.width(), scaled.height())
            self.adjustSize()
        self._img.setPixmap(scaled)
        return changed


class _FacePreviewBox(QWidget):
    """Futuristic chamfered camera viewport with scan beam & face reticle."""

    _DEFAULT_W = 560
    _DEFAULT_H = 420

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(self._DEFAULT_W, self._DEFAULT_H)
        self._pixmap: QPixmap | None = None
        self._mode: str = "prep"
        self._accent: str = C.PRI
        self._status_tag: str = "INITIALISING"
        self._phase: float = 0.0
        self._face_box: tuple[float, float, float, float] | None = None
        self._smooth_box: tuple[float, float, float, float] | None = None

    def set_frame(self, img_bytes: bytes) -> None:
        px = QPixmap()
        if not px.loadFromData(img_bytes) or px.isNull():
            return
        self._pixmap = QPixmap.fromImage(px.toImage().mirrored(True, False))
        self.update()

    def clear_frame(self) -> None:
        self._pixmap = None
        self._face_box = None
        self._smooth_box = None
        self.update()

    def set_visual_state(
        self, mode: str, accent: str | None = None, tag: str | None = None
    ) -> None:
        self._mode = mode
        if accent:
            self._accent = accent
        if tag is not None:
            self._status_tag = tag
        self.update()

    def set_face_box(self, box: tuple[float, float, float, float] | None) -> None:
        if not box:
            self._face_box = None
            self._smooth_box = None
            self.update()
            return
        nx, ny, nw, nh = (float(v) for v in box)
        # Mirror X horizontally so the reticle tracks the selfie-flipped feed.
        mx = max(0.0, min(1.0 - nw, 1.0 - (nx + nw)))
        self._face_box = (mx, max(0.0, ny), max(0.02, nw), max(0.02, nh))
        if self._smooth_box is None:
            self._smooth_box = self._face_box
        self.update()

    def tick(self, dt: float) -> None:
        self._phase += dt
        if self._face_box is not None:
            if self._smooth_box is None:
                self._smooth_box = self._face_box
            else:
                k = 0.30
                self._smooth_box = tuple(
                    a + (b - a) * k
                    for a, b in zip(self._smooth_box, self._face_box)
                )  # type: ignore[assignment]
        self.update()

    @staticmethod
    def _chamfer_path(rect: QRectF, cut: float) -> QPainterPath:
        c = max(6.0, min(float(cut), min(rect.width(), rect.height()) * 0.18))
        path = QPainterPath()
        path.moveTo(rect.left() + c, rect.top())
        path.lineTo(rect.right() - c, rect.top())
        path.lineTo(rect.right(), rect.top() + c)
        path.lineTo(rect.right(), rect.bottom() - c)
        path.lineTo(rect.right() - c, rect.bottom())
        path.lineTo(rect.left() + c, rect.bottom())
        path.lineTo(rect.left(), rect.bottom() - c)
        path.lineTo(rect.left(), rect.top() + c)
        path.closeSubpath()
        return path

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        r = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
        acc = self._accent or C.PRI
        vp = r.adjusted(9.0, 9.0, -9.0, -9.0)
        outer_path = self._chamfer_path(r, 18.0)
        inner_path = self._chamfer_path(vp, 12.0)

        # Outer dark chassis fill
        p.fillPath(outer_path, QColor(4, 5, 7, 238))

        # Clipped inner camera viewport
        p.save()
        p.setClipPath(inner_path)
        p.fillRect(vp, QColor(3, 4, 6))

        scale = 1.0
        sx = sy = 0.0
        pix_w = pix_h = 0.0
        if self._pixmap is not None and not self._pixmap.isNull():
            pix_w = float(self._pixmap.width())
            pix_h = float(self._pixmap.height())
            if pix_w > 0.0 and pix_h > 0.0:
                scale = max(vp.width() / pix_w, vp.height() / pix_h)
                sw = vp.width() / scale
                sh = vp.height() / scale
                sx = (pix_w - sw) / 2.0
                sy = (pix_h - sh) / 2.0
                p.drawPixmap(vp, self._pixmap, QRectF(sx, sy, sw, sh))
        else:
            # Standby optical radar while waiting for the first camera frame
            cx, cy = vp.center().x(), vp.center().y()
            for rad, alpha in ((110.0, 55), (72.0, 80), (36.0, 110)):
                p.setPen(QPen(qcol(acc, alpha), 1.0, Qt.PenStyle.DashLine))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(cx, cy), rad, rad)
            ang = (self._phase * 140.0) % 360.0
            rad_a = math.radians(ang)
            p.setPen(QPen(qcol(acc, 165), 1.6))
            p.drawLine(
                QPointF(cx, cy),
                QPointF(cx + 110.0 * math.cos(rad_a), cy + 110.0 * math.sin(rad_a)),
            )
            p.setPen(qcol(C.TEXT_MED, 220))
            p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            p.drawText(
                vp.adjusted(0, 130, 0, 0),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                "OPTICAL SENSOR // INITIALISING…",
            )

        # Subtle HUD scanline grid + soft corner vignette
        p.setPen(QPen(QColor(0, 0, 0, 26), 1.0))
        y_line = int(vp.top())
        y_end = int(vp.bottom())
        while y_line < y_end:
            p.drawLine(int(vp.left()), y_line, int(vp.right()), y_line)
            y_line += 4

        vig = QRadialGradient(vp.center(), max(vp.width(), vp.height()) * 0.65)
        vig.setColorAt(0.55, QColor(0, 0, 0, 0))
        vig.setColorAt(1.0, QColor(0, 0, 0, 115))
        p.fillRect(vp, vig)

        # Sweeping laser scan beam while actively scanning / enrolling
        if self._mode in ("prep", "lock", "enroll", "reenroll"):
            scan_t = 0.5 - 0.5 * math.cos(self._phase * 1.85)
            scan_y = vp.top() + 8.0 + scan_t * max(1.0, vp.height() - 16.0)
            moving_down = math.sin(self._phase * 1.85) >= 0.0
            trail_h = 34.0
            trail_y0 = scan_y - trail_h if moving_down else scan_y + trail_h
            beam = QLinearGradient(0.0, trail_y0, 0.0, scan_y)
            beam.setColorAt(0.0, qcol(acc, 0))
            beam.setColorAt(1.0, qcol(acc, 62))
            beam_rect = QRectF(
                vp.left(), min(trail_y0, scan_y), vp.width(), trail_h
            )
            p.fillRect(beam_rect, beam)
            p.setPen(QPen(qcol(acc, 205), 1.5))
            p.drawLine(QPointF(vp.left(), scan_y), QPointF(vp.right(), scan_y))

        # Face-tracking reticle (when a face is detected) or center target guide
        if self._smooth_box is not None and pix_w > 0.0 and pix_h > 0.0:
            mx, my, mw, mh = self._smooth_box
            fx = vp.left() + (mx * pix_w - sx) * scale
            fy = vp.top() + (my * pix_h - sy) * scale
            fw = mw * pix_w * scale
            fh = mh * pix_h * scale
            pad_x = fw * 0.14
            pad_y = fh * 0.16
            box = QRectF(fx - pad_x, fy - pad_y, fw + 2 * pad_x, fh + 2 * pad_y)
            bl = max(14.0, min(28.0, min(box.width(), box.height()) * 0.28))

            p.setPen(QPen(qcol(acc, 45), 1.0, Qt.PenStyle.DashLine))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(box)

            p.setPen(QPen(qcol(acc, 235), 2.2))
            # 4 targeting corner brackets
            for x0, y0, dx, dy in (
                (box.left(), box.top(), 1.0, 1.0),
                (box.right(), box.top(), -1.0, 1.0),
                (box.left(), box.bottom(), 1.0, -1.0),
                (box.right(), box.bottom(), -1.0, -1.0),
            ):
                p.drawLine(QPointF(x0, y0), QPointF(x0 + dx * bl, y0))
                p.drawLine(QPointF(x0, y0), QPointF(x0, y0 + dy * bl))

            lock_lbl = "ID // VERIFIED" if self._mode == "unlocking" else "ID // LOCKED ON"
            p.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
            p.setPen(qcol(acc, 230))
            p.drawText(
                QRectF(box.left(), max(vp.top() + 26.0, box.top() - 16.0), 140.0, 14.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                lock_lbl,
            )
        else:
            # Subtle central alignment reticle
            cx, cy = vp.center().x(), vp.center().y()
            rw = min(vp.width() * 0.44, 210.0)
            rh = min(vp.height() * 0.58, 240.0)
            guide = QRectF(cx - rw / 2.0, cy - rh / 2.0, rw, rh)
            pulse_a = int(85 + 45 * math.sin(self._phase * 3.0))
            p.setPen(QPen(qcol(acc, pulse_a), 1.4))
            bl = 20.0
            for x0, y0, dx, dy in (
                (guide.left(), guide.top(), 1.0, 1.0),
                (guide.right(), guide.top(), -1.0, 1.0),
                (guide.left(), guide.bottom(), 1.0, -1.0),
                (guide.right(), guide.bottom(), -1.0, -1.0),
            ):
                p.drawLine(QPointF(x0, y0), QPointF(x0 + dx * bl, y0))
                p.drawLine(QPointF(x0, y0), QPointF(x0, y0 + dy * bl))
            p.setPen(QPen(qcol(acc, 55), 1.0, Qt.PenStyle.DashLine))
            p.drawEllipse(QPointF(cx, cy), rw * 0.30, rh * 0.34)

        # Inner corner HUD micro-badges
        p.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        dot_a = int(150 + 105 * math.sin(self._phase * 4.5))
        badge_bg = QColor(4, 5, 7, 175)
        p.fillRect(QRectF(vp.left() + 10, vp.top() + 8, 114, 18), badge_bg)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(qcol(C.GREEN if self._mode == "unlocking" else acc, dot_a))
        p.drawEllipse(QPointF(vp.left() + 19, vp.top() + 17), 3.0, 3.0)
        p.setPen(qcol(C.TEXT, 225))
        p.drawText(
            QRectF(vp.left() + 27, vp.top() + 8, 96, 18),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "LIVE  CAM.01",
        )

        p.fillRect(QRectF(vp.right() - 104, vp.top() + 8, 94, 18), badge_bg)
        p.setPen(qcol(acc, 210))
        p.drawText(
            QRectF(vp.right() - 100, vp.top() + 8, 86, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            "SFACE-128D",
        )

        p.fillRect(QRectF(vp.left() + 10, vp.bottom() - 26, 188, 18), badge_bg)
        p.setPen(qcol(acc, 220))
        p.drawText(
            QRectF(vp.left() + 16, vp.bottom() - 26, 178, 18),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            f"STATE // {self._status_tag}",
        )

        p.fillRect(QRectF(vp.right() - 122, vp.bottom() - 26, 112, 18), badge_bg)
        p.setPen(qcol(C.TEXT_MED, 210))
        p.drawText(
            QRectF(vp.right() - 118, vp.bottom() - 26, 104, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            "BIOMETRIC VIEW",
        )

        p.restore()

        # Inner frame border + glowing outer chamfered chassis
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(qcol(C.BORDER_A, 175), 1.0))
        p.drawPath(inner_path)

        p.setPen(QPen(qcol(acc, 220), 1.6))
        p.drawPath(outer_path)

        # Glowing corner accents & top/bottom chassis strips
        c = 18.0
        hi = QPen(qcol(acc, 250), 2.5)
        hi.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(hi)
        p.drawLine(QPointF(r.left(), r.top() + c), QPointF(r.left() + c, r.top()))
        p.drawLine(QPointF(r.right() - c, r.top()), QPointF(r.right(), r.top() + c))
        p.drawLine(QPointF(r.left(), r.bottom() - c), QPointF(r.left() + c, r.bottom()))
        p.drawLine(QPointF(r.right(), r.bottom() - c), QPointF(r.right() - c, r.bottom()))
        strip = min(84.0, r.width() * 0.22)
        p.drawLine(QPointF(r.center().x() - strip / 2, r.top()), QPointF(r.center().x() + strip / 2, r.top()))
        p.drawLine(QPointF(r.center().x() - strip / 2, r.bottom()), QPointF(r.center().x() + strip / 2, r.bottom()))

        # Side edge technical micro-ticks
        p.setPen(QPen(qcol(acc, 130), 1.1))
        mid_y = r.center().y()
        for dy in (-32.0, -16.0, 0.0, 16.0, 32.0):
            ln = 6.0 if dy == 0.0 else 4.0
            p.drawLine(QPointF(r.left() + 2.0, mid_y + dy), QPointF(r.left() + 2.0 + ln, mid_y + dy))
            p.drawLine(QPointF(r.right() - 2.0, mid_y + dy), QPointF(r.right() - 2.0 - ln, mid_y + dy))

        p.end()


class FaceLockOverlay(QWidget):
    """Full-window futuristic biometric lock / enrolment screen for face unlock."""

    action_clicked = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("FaceLockOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setStyleSheet(f"QWidget#FaceLockOverlay {{ background: {C.BG}; }}")

        self._mode = "prep"
        self._accent = C.PRI
        self._phase = 0.0
        self._last_tick = time.monotonic()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 24, 32, 24)
        outer.setSpacing(12)
        outer.addStretch(1)
        _c = Qt.AlignmentFlag.AlignHCenter

        subtitle = QLabel("A.U.R.A.  //  BIOMETRIC SECURITY LAYER")
        subtitle.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        subtitle.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; letter-spacing: 3px;"
        )
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(subtitle, 0, _c)

        title = QLabel("◈  FACE UNLOCK")
        title.setFont(QFont("Courier New", 18, QFont.Weight.Bold))
        title.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 4px;"
        )
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(title, 0, _c)
        self._title_lbl = title

        self._status = QLabel("")
        self._status.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status.setWordWrap(True)
        self._status.setFixedWidth(540)
        self._status.setMinimumHeight(28)
        outer.addWidget(self._status, 0, _c)

        self._preview = _FacePreviewBox(self)
        outer.addWidget(self._preview, 0, _c)

        self._bar = QProgressBar()
        self._bar.setFixedSize(520, 10)
        self._bar.setTextVisible(False)
        self._bar.setStyleSheet(f"""
            QProgressBar {{ background: {C.PANEL}; border: 1px solid {C.BORDER_A}; border-radius: 0px; padding: 1px; }}
            QProgressBar::chunk {{ background: {C.PRI}; border-radius: 0px; }}
        """)
        self._bar.hide()
        outer.addWidget(self._bar, 0, _c)

        self._btn = QPushButton("")
        self._btn.setFixedHeight(32)
        self._btn.setMinimumWidth(290)
        self._btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(16, 10, 4, 210); color: {C.TEXT_MED};
                border: 1px solid {C.BORDER_A}; border-radius: 0px; padding: 0 16px;
                letter-spacing: 1px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; color: {C.PRI}; border-color: {C.BORDER_B};
            }}
        """)
        self._btn.clicked.connect(lambda _checked=False: self.action_clicked.emit())
        self._btn.hide()
        outer.addWidget(self._btn, 0, _c)

        outer.addStretch(1)

        self._btn_timer = QTimer(self)
        self._btn_timer.setSingleShot(True)
        self._btn_timer.timeout.connect(self._btn.show)

        self._anim_tmr = QTimer(self)
        self._anim_tmr.setInterval(33)
        self._anim_tmr.timeout.connect(self._step_anim)

        self._sync_preview_size()
        self.hide()

    def _sync_preview_size(self) -> None:
        w, h = self.width(), self.height()
        p = self.parentWidget()
        if p is not None and not self.isVisible() and p.width() > 0 and p.height() > 0:
            w, h = p.width(), p.height()
        w = max(w, 640)
        h = max(h, 480)
        avail_w = max(360, w - 160)
        avail_h = max(270, h - 275)
        pw = min(640, avail_w, int(avail_h * 4 / 3))
        pw = max(360, pw)
        ph = int(pw * 3 / 4)
        self._preview.setFixedSize(pw, ph)
        self._status.setFixedWidth(min(640, max(360, pw)))
        self._bar.setFixedWidth(min(560, max(300, pw - 40)))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_preview_size()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._last_tick = time.monotonic()
        self._sync_preview_size()
        if not self._anim_tmr.isActive():
            self._anim_tmr.start()

    def hideEvent(self, event) -> None:
        self._anim_tmr.stop()
        super().hideEvent(event)

    def _step_anim(self) -> None:
        now = time.monotonic()
        dt = max(0.001, min(0.1, now - self._last_tick))
        self._last_tick = now
        self._phase += dt
        self._preview.tick(dt)
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        acc = self._accent or C.PRI

        p.fillRect(self.rect(), QColor(C.BG))

        # Center coordinates anchored to the camera preview widget
        prev_geo = self._preview.geometry()
        if prev_geo.isValid() and prev_geo.width() > 0:
            cx = float(prev_geo.center().x())
            cy = float(prev_geo.center().y())
            half_diag = math.hypot(prev_geo.width() / 2.0, prev_geo.height() / 2.0)
        else:
            cx, cy = w / 2.0, h / 2.0
            half_diag = 320.0

        # Atmospheric radial glow behind the scanner
        glow_r = max(420.0, half_diag * 1.45)
        rad = QRadialGradient(cx, cy, glow_r)
        rad.setColorAt(0.0, qcol(acc, 34))
        rad.setColorAt(0.45, qcol(C.PRI_DIM, 16))
        rad.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(self.rect(), rad)

        # Subtle tactical HUD grid around center
        grid_step = 48.0
        p.setPen(QPen(qcol(acc, 14), 1.0))
        gx = cx % grid_step
        while gx < w:
            p.drawLine(QPointF(gx, 0.0), QPointF(gx, h))
            gx += grid_step
        gy = cy % grid_step
        while gy < h:
            p.drawLine(QPointF(0.0, gy), QPointF(w, gy))
            gy += grid_step

        # Horizontal & vertical axis extension lines from the scanner frame
        p.setPen(QPen(qcol(acc, 48), 1.0, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(36.0, cy), QPointF(w - 36.0, cy))
        p.drawLine(QPointF(cx, 36.0), QPointF(cx, h - 36.0))

        # Rotating orbital telemetry ring & counter-rotating arcs behind preview
        r_outer = half_diag + 42.0
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(qcol(acc, 42), 1.0, Qt.PenStyle.DashLine))
        p.drawEllipse(QPointF(cx, cy), r_outer, r_outer)

        rot = (self._phase * 14.0) % 360.0
        p.setPen(QPen(qcol(acc, 95), 1.2))
        for deg in range(0, 360, 12):
            a = math.radians(deg + rot)
            inner = r_outer - (8.0 if deg % 36 == 0 else 4.0)
            p.drawLine(
                QPointF(cx + inner * math.cos(a), cy + inner * math.sin(a)),
                QPointF(cx + (r_outer + 3.0) * math.cos(a), cy + (r_outer + 3.0) * math.sin(a)),
            )

        r_mid = half_diag + 22.0
        rot_mid = -(self._phase * 24.0) % 360.0
        p.setPen(QPen(qcol(acc, 130), 1.8))
        for deg in (0, 90, 180, 270):
            p.drawArc(
                int(cx - r_mid), int(cy - r_mid), int(r_mid * 2), int(r_mid * 2),
                int((deg + rot_mid - 16) * 16), int(32 * 16),
            )

        # Outer viewport corner brackets & futuristic biometric protocol tags
        pad = 22.0
        bl = 22.0
        p.setPen(QPen(qcol(acc, 165), 1.6))
        for x0, y0, dx, dy in (
            (pad, pad, 1.0, 1.0),
            (w - pad, pad, -1.0, 1.0),
            (pad, h - pad, 1.0, -1.0),
            (w - pad, h - pad, -1.0, -1.0),
        ):
            p.drawLine(QPointF(x0, y0), QPointF(x0 + dx * bl, y0))
            p.drawLine(QPointF(x0, y0), QPointF(x0, y0 + dy * bl))

        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(qcol(C.TEXT_DIM, 200))
        p.drawText(
            QRectF(pad + 10.0, pad + 6.0, 320.0, 18.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "BIOMETRIC.AUTH // SECURE LOCK",
        )
        p.drawText(
            QRectF(w - pad - 330.0, pad + 6.0, 320.0, 18.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            "PROTOCOL // YUNET + SFACE-128D",
        )
        p.drawText(
            QRectF(pad + 10.0, h - pad - 24.0, 320.0, 18.0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            "OPTICAL.ARRAY // SELFIE MIRROR",
        )
        p.setPen(qcol(acc, 210))
        p.drawText(
            QRectF(w - pad - 330.0, h - pad - 24.0, 320.0, 18.0),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            f"MODE // {self._mode.upper()}",
        )

        p.end()

    def set_status(self, text: str, color: str | None = None) -> None:
        col = color or C.TEXT_MED
        self._accent = col if col in (C.GREEN, C.RED, C.PRI, C.ACC2) else C.PRI
        self._status.setText(text)
        self._status.setStyleSheet(
            f"color: {col}; background: rgba(8, 8, 10, 180);"
            f" border: 1px solid {self._accent}; padding: 4px 14px;"
            f" letter-spacing: 1px;"
        )
        tag_map = {
            "prep": "PREPARING",
            "lock": "SCANNING",
            "enroll": "ENROLLING",
            "reenroll": "RE-ENROLLING",
            "unlocking": "VERIFIED",
        }
        tag = "VERIFIED" if col == C.GREEN else ("ALERT" if col == C.RED else tag_map.get(self._mode, "ACTIVE"))
        self._preview.set_visual_state(self._mode, self._accent, tag)
        self._title_lbl.setStyleSheet(
            f"color: {self._accent}; background: transparent; letter-spacing: 4px;"
        )
        self.update()

    def set_progress(self, n: int, total: int) -> None:
        self._bar.setMaximum(max(1, int(total)))
        self._bar.setValue(max(0, int(n)))

    def set_frame(self, img_bytes: bytes) -> None:
        if not self.isVisible():
            return
        self._preview.set_frame(img_bytes)

    def set_face_box(self, box: tuple[float, float, float, float] | None) -> None:
        self._preview.set_face_box(box)

    def set_mode(self, mode: str, allow_skip: bool = True) -> None:
        self._mode = mode
        self._btn_timer.stop()
        self._btn.hide()
        self._bar.hide()
        self._bar.setValue(0)
        self._preview.set_face_box(None)
        if mode == "prep":
            self.set_status("PREPARING FACE RECOGNITION…", C.TEXT_MED)
            self._btn.setText("CONTINUE WITHOUT FACE UNLOCK")
            self._btn_timer.start(15000)
        elif mode == "lock":
            self.set_status("LOCKED — SIT IN FRONT OF CAMERA (0–1 M)", C.PRI)
            self._btn.setText("ENTER WITHOUT FACE (THIS TIME ONLY)")
            if allow_skip:
                self._btn_timer.start(20000)
        elif mode == "enroll":
            self.set_status("FIRST-TIME SETUP — SIT IN FRONT OF CAMERA (0–1 M)", C.PRI)
            self._btn.setText("SKIP — DON'T USE FACE UNLOCK")
            self._bar.show()
            self._btn.show()
        elif mode == "reenroll":
            self.set_status("RE-ENROLLING — SIT IN FRONT OF CAMERA (0–1 M)", C.PRI)
            self._btn.setText("CANCEL")
            self._bar.show()
            self._btn.show()
        self.update()


@_motion_overlay
class SetupOverlay(QWidget):
    done = pyqtSignal(dict)
    finished = pyqtSignal()
    _probe_done = pyqtSignal(object)
    _voice_test_done = pyqtSignal(str)
    _voice_catalog_done = pyqtSignal(str, object, str)

    def __init__(self, parent=None, config=None):
        super().__init__(parent)
        config = config if isinstance(config, dict) else {}
        from memory.config_manager import is_setup_configured
        self._already_configured = is_setup_configured(config)
        saved_local = config.get("local_llm", {})
        if not isinstance(saved_local, dict):
            saved_local = {}
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            SetupOverlay {{
                background: rgba(4, 4, 4, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)

        detected = {"darwin": "mac", "windows": "windows"}.get(_OS.lower(), "linux")
        saved_os = config.get("os_system")
        if saved_os in {"windows", "mac", "linux"}:
            detected = saved_os
        self._sel_os = detected
        self._model_worker = None
        self._probe_generation = 0
        saved_voices = saved_local.get("voice_by_model", {})
        self._voice_by_model = dict(saved_voices) if isinstance(saved_voices, dict) else {}
        saved_engine_voices = saved_local.get("tts_voice_by_engine", {})
        self._tts_voice_by_engine = (
            dict(saved_engine_voices) if isinstance(saved_engine_voices, dict)
            else {}
        )
        saved_tts_engine = str(saved_local.get("tts_engine", "kokoro"))
        self._last_tts_engine = (
            saved_tts_engine
            if saved_tts_engine in {"kokoro", "edgetts", "elevenlabs"}
            else "kokoro"
        )
        saved_tts_voice = str(saved_local.get("tts_voice", "af_heart"))
        if saved_tts_voice:
            self._tts_voice_by_engine.setdefault(
                self._last_tts_engine, saved_tts_voice
            )
        saved_provider = saved_local.get("provider", "ollama")
        if saved_provider not in {"ollama", "lmstudio"}:
            saved_provider = "ollama"
        self._last_provider = saved_provider
        self._models_by_provider = {saved_provider: str(saved_local.get("model", ""))}
        self._base_urls = {
            "ollama": "http://127.0.0.1:11434",
            "lmstudio": "http://127.0.0.1:1234/v1",
        }
        if saved_provider in self._base_urls and saved_local.get("base_url"):
            self._base_urls[saved_provider] = saved_local["base_url"]
        self._probe_done.connect(self._apply_probe_result)
        self._voice_test_done.connect(self._on_voice_test_done)
        self._voice_catalog_done.connect(self._on_voice_catalog_done)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(0)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 6)
        top_bar.addStretch(1)
        self._close_btn = QPushButton("×")
        self._close_btn.setAccessibleName("Close setup")
        self._close_btn.setToolTip("Close without saving")
        self._close_btn.setFixedSize(28, 28)
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 0px;
                font: bold 18px "Courier New"; }}
            QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
        """)
        self._close_btn.clicked.connect(self.finished.emit)
        top_bar.addWidget(self._close_btn)
        layout.addLayout(top_bar)

        def _lbl(txt, font_size=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(QFont("Courier New", font_size,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        self._stack = QStackedWidget()
        layout.addWidget(self._stack)
        form = QWidget()
        form_layout = QVBoxLayout(form)
        form_layout.setContentsMargins(12, 8, 12, 8)
        form_layout.setSpacing(6)
        form_layout.addWidget(_lbl("◈  INITIALISATION REQUIRED", 13, True))
        form_layout.addWidget(_lbl("Configure A.U.R.A. before first boot.", 9, color=C.PRI_DIM))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        scroll.setWidget(form)
        self._stack.addWidget(scroll)

        def _separator(target):
            line = QFrame()
            line.setFrameShape(QFrame.Shape.HLine)
            line.setStyleSheet(f"color: {C.BORDER};")
            target.addWidget(line)

        def _combo():
            box = QComboBox()
            box.setFont(QFont("Courier New", 9))
            box.setFixedHeight(29)
            box.setStyleSheet(f"""
                QComboBox {{ background: {C.PANEL2}; color: {C.TEXT};
                    border: 1px solid {C.BORDER}; border-radius: 0px; padding: 3px 7px; }}
                QComboBox QAbstractItemView {{ background: {C.PANEL};
                    color: {C.TEXT}; selection-background-color: {C.PRI_GHO}; }}
            """)
            return box

        def _pills(box, choices):
            holder = QWidget()
            row = QHBoxLayout(holder)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(5)
            buttons = []

            def refresh():
                for button, value in buttons:
                    selected = box.currentData() == value
                    button.setChecked(selected)
                    button.setStyleSheet(f"""
                        QPushButton {{ background: {C.PRI if selected else C.PANEL2};
                            color: {C.BG if selected else C.TEXT_DIM};
                            border: 1px solid {C.PRI if selected else C.BORDER};
                            border-radius: 0px; padding: 4px 6px; font-weight: bold; }}
                        QPushButton:hover {{ border-color: {C.PRI}; color: {C.TEXT}; }}
                    """)

            for label, value in choices:
                button = QPushButton(label)
                button.setCheckable(True)
                button.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                button.setFixedHeight(29)
                button.setCursor(Qt.CursorShape.PointingHandCursor)
                button.clicked.connect(
                    lambda _checked=False, selected=value:
                        box.setCurrentIndex(box.findData(selected))
                )
                buttons.append((button, value))
                row.addWidget(button, 1)
            holder._buttons_by_value = dict(
                (value, button) for button, value in buttons
            )
            box.setParent(holder)
            box.hide()
            box.currentIndexChanged.connect(refresh)
            refresh()
            return holder

        form_layout.addSpacing(4)
        _separator(form_layout)
        form_layout.addWidget(_lbl("GEMINI API KEY", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        self._key_input = QLineEdit()
        self._key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_input.setText(str(config.get("gemini_api_key", "")))
        self._key_input.setPlaceholderText("AIza… (required for Gemini modes)")
        self._key_input.setFont(QFont("Courier New", 10))
        self._key_input.setFixedHeight(30)
        self._key_input.setStyleSheet(f"""
            QLineEdit {{ background: {C.PANEL2}; color: {C.TEXT};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 4px 8px; }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        form_layout.addWidget(self._key_input)
        form_layout.addWidget(_lbl(
            "Free-tier Gemini prompts may be used by Google to improve products.",
            7, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft,
        ))
        self._auto_model_switching = QCheckBox("Auto model switching")
        self._auto_model_switching.setChecked(
            bool(saved_local.get("auto_model_switching", True))
        )
        self._auto_model_switching.setStyleSheet(
            f"QCheckBox {{ color: {C.ACC2}; background: transparent; }}"
            f"QCheckBox::indicator {{ width: 15px; height: 15px; }}"
            f"QCheckBox::indicator:unchecked {{ border: 1px solid {C.BORDER_B}; }}"
            f"QCheckBox::indicator:checked {{ background: {C.PRI}; border: 1px solid {C.PRI}; }}"
        )
        form_layout.addWidget(self._auto_model_switching)
        form_layout.addWidget(_lbl(
            "DEEP MODEL DAILY SOFT BUDGET", 7, color=C.TEXT_DIM,
            align=Qt.AlignmentFlag.AlignLeft,
        ))
        self._deep_daily_budget = QSpinBox()
        self._deep_daily_budget.setRange(1, 10000)
        self._deep_daily_budget.setValue(
            max(1, min(10000, int(saved_local.get("deep_daily_budget", 50))))
        )
        self._deep_daily_budget.setFixedHeight(27)
        self._deep_daily_budget.setStyleSheet(
            f"QSpinBox {{ background: {C.PANEL2}; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 3px 6px; }}"
        )
        form_layout.addWidget(self._deep_daily_budget)

        form_layout.addWidget(_lbl("INITIALISATION MODE", 8, True, color=C.ACC2,
                                   align=Qt.AlignmentFlag.AlignLeft))
        form_layout.addWidget(_lbl("BRAIN MODE", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        self._mode = _combo()
        self._mode.addItem("GEMINI", "gemini")
        self._mode.addItem("LOCAL ONLY", "local")
        self._mode.addItem("GEMINI + LOCAL FALLBACK", "fallback")
        mode_index = self._mode.findData(saved_local.get("mode", "gemini"))
        self._mode.setCurrentIndex(max(0, mode_index))
        self._mode_pills = _pills(self._mode, [
            ("GEMINI KEY ONLY", "gemini"),
            ("LOCAL AI ONLY", "local"),
            ("GEMINI + LOCAL FALLBACK", "fallback"),
        ])
        form_layout.addWidget(self._mode_pills)
        _separator(form_layout)
        form_layout.addWidget(_lbl(
            "SPEECH-TO-TEXT MODEL", 8, color=C.TEXT_DIM,
            align=Qt.AlignmentFlag.AlignLeft
        ))
        self._vosk_model_label = _lbl(
            "VOSK MODEL  (downloaded once; speech recognition only)",
            7, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft
        )
        self._vosk_model = _combo()
        for label, model in VOSK_MODEL_OPTIONS:
            self._vosk_model.addItem(label, model)
        vosk_model_index = self._vosk_model.findData(
            saved_local.get("vosk_model", DEFAULT_VOSK_MODEL)
        )
        self._vosk_model.setCurrentIndex(max(0, vosk_model_index))
        self._vosk_model.setToolTip(
            "Vosk is local speech recognition, not speech synthesis. It is used "
            "in Local AI mode and when fallback switches from Gemini; Gemini "
            "Live uses its own speech recognition while connected. The model "
            "downloads on the first local listening session."
        )
        form_layout.addWidget(self._vosk_model_label)
        form_layout.addWidget(self._vosk_model)

        form_layout.addWidget(_lbl("LOCAL LLM PROVIDER", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        provider_row = QHBoxLayout()
        provider_row.setSpacing(6)
        self._provider = _combo()
        self._provider.addItem("OLLAMA", "ollama")
        self._provider.addItem("LM STUDIO / OPENAI", "lmstudio")
        self._provider.setCurrentIndex(max(
            0, self._provider.findData(saved_provider)
        ))
        self._provider_pills = _pills(self._provider, [
            ("OLLAMA", "ollama"), ("LM STUDIO / OPENAI", "lmstudio")
        ])
        provider_row.addWidget(self._provider_pills, 1)
        self._refresh = QPushButton("↻ REFRESH")
        self._refresh.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._refresh.setFixedHeight(29)
        self._refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh.setStyleSheet(f"""
            QPushButton {{ background: {C.PANEL2}; color: {C.PRI};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 8px; }}
            QPushButton:hover {{ border-color: {C.PRI}; }}
        """)
        provider_row.addWidget(self._refresh)
        form_layout.addLayout(provider_row)
        self._base_url = QLineEdit()
        self._base_url.setFont(QFont("Courier New", 9))
        self._base_url.setFixedHeight(28)
        self._base_url.setPlaceholderText("http://127.0.0.1:11434")
        self._base_url.setStyleSheet(self._key_input.styleSheet())
        self._base_url.setText(str(
            saved_local.get("base_url", self._base_urls[saved_provider])
        ))
        form_layout.addWidget(_lbl("SERVER URL", 7, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        form_layout.addWidget(self._base_url)
        self._provider_status = _lbl("● SERVER STATUS: NOT CHECKED", 8, color=C.RED,
                                     align=Qt.AlignmentFlag.AlignLeft)
        form_layout.addWidget(self._provider_status)
        self._model = _combo()
        self._model.setEditable(True)
        self._model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        default_model = LOCAL_MODEL_SUGGESTIONS[saved_provider][0]
        self._model.setEditText(str(saved_local.get("model", default_model)))
        self._model.setToolTip(
            "Choose a model reported as loaded by the server or type its exact model ID."
        )
        form_layout.addWidget(_lbl("MODEL  (select a listed model or type a name)", 8,
                                   color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        form_layout.addWidget(self._model)
        form_layout.addWidget(_lbl(
            "Suggestions are examples; select one or type your loaded model ID.",
            7, color=C.PRI_DIM, align=Qt.AlignmentFlag.AlignLeft))
        self._provider_hint = _lbl(
            "Start Ollama, then run: ollama pull qwen2.5:3b",
            7, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft)
        form_layout.addWidget(self._provider_hint)

        _separator(form_layout)
        form_layout.addWidget(_lbl("TEXT-TO-SPEECH ENGINE", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        self._tts = _combo()
        self._tts.addItem("Kokoro (offline neural)", "kokoro")
        self._tts.addItem("Edge TTS (online)", "edgetts")
        self._tts.addItem("ElevenLabs (online)", "elevenlabs")
        tts_index = self._tts.findData(saved_local.get("tts_engine", "kokoro"))
        self._tts.setCurrentIndex(max(0, tts_index))
        self._tts_pills = _pills(self._tts, [
            ("KOKORO", "kokoro"), ("EDGETTS", "edgetts"),
            ("ELEVENLABS", "elevenlabs"),
        ])
        form_layout.addWidget(self._tts_pills)
        self._tts_voice = _combo()
        self._tts_voice.setEditable(True)
        self._tts_voice.addItem("af_heart")
        self._tts_voice.addItem("en-US-GuyNeural")
        saved_tts_voice = str(saved_local.get("tts_voice", "af_heart"))
        if self._tts_voice.findText(saved_tts_voice) < 0:
            self._tts_voice.addItem(saved_tts_voice)
        self._tts_voice.setCurrentText(saved_tts_voice)
        form_layout.addWidget(_lbl("VOICE ID", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        voice_row = QHBoxLayout()
        voice_row.setSpacing(6)
        voice_row.addWidget(self._tts_voice, 1)
        self._refresh_tts_voices_btn = QPushButton("↻ VOICES")
        self._refresh_tts_voices_btn.setFont(
            QFont("Courier New", 8, QFont.Weight.Bold)
        )
        self._refresh_tts_voices_btn.setFixedHeight(29)
        self._refresh_tts_voices_btn.setCursor(
            Qt.CursorShape.PointingHandCursor
        )
        self._refresh_tts_voices_btn.setStyleSheet(f"""
            QPushButton {{ background: {C.PANEL2}; color: {C.PRI};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 8px; }}
            QPushButton:hover {{ border-color: {C.PRI}; }}
        """)
        self._refresh_tts_voices_btn.clicked.connect(self._refresh_tts_voices)
        voice_row.addWidget(self._refresh_tts_voices_btn)
        self._test_voice_btn = QPushButton("▶ TEST")
        self._test_voice_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._test_voice_btn.setFixedHeight(29)
        self._test_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._test_voice_btn.setStyleSheet(f"""
            QPushButton {{ background: {C.PANEL2}; color: {C.PRI};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 8px; }}
            QPushButton:hover {{ border-color: {C.PRI}; }}
        """)
        self._test_voice_btn.clicked.connect(self._test_voice)
        voice_row.addWidget(self._test_voice_btn)
        form_layout.addLayout(voice_row)
        self._voice_test_status = _lbl("", 7, color=C.TEXT_DIM,
                                      align=Qt.AlignmentFlag.AlignLeft)
        form_layout.addWidget(self._voice_test_status)
        self._voice_catalog_status = _lbl("", 7, color=C.TEXT_DIM,
                                          align=Qt.AlignmentFlag.AlignLeft)
        form_layout.addWidget(self._voice_catalog_status)
        self._elevenlabs_key_label = _lbl(
            "ELEVENLABS API KEY",
            8, color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft
        )
        form_layout.addWidget(self._elevenlabs_key_label)
        self._elevenlabs_key_input = QLineEdit()
        self._elevenlabs_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._elevenlabs_key_input.setText(
            str(config.get("elevenlabs_api_key", ""))
        )
        self._elevenlabs_key_input.setPlaceholderText(
            "Required for ElevenLabs voices"
        )
        self._elevenlabs_key_input.setFont(QFont("Courier New", 9))
        self._elevenlabs_key_input.setFixedHeight(29)
        self._elevenlabs_key_input.setStyleSheet(self._key_input.styleSheet())
        form_layout.addWidget(self._elevenlabs_key_input)
        form_layout.addWidget(_lbl(
                                   "Edge TTS and ElevenLabs need internet. "
                                   "Kokoro works offline; Local AI mode can use any selected voice.",
                                   7, color=C.PRI_DIM, align=Qt.AlignmentFlag.AlignLeft))
        self._local_voice_override = QCheckBox(
            "Use selected TTS voice for Gemini responses"
        )
        self._local_voice_override.setChecked(
            bool(saved_local.get("local_voice_override", False))
        )
        self._local_voice_override.setStyleSheet(
            f"QCheckBox {{ color: {C.ACC2}; background: transparent; }}"
            f"QCheckBox::indicator {{ width: 15px; height: 15px; }}"
            f"QCheckBox::indicator:unchecked {{ border: 1px solid {C.BORDER_B}; }}"
            f"QCheckBox::indicator:checked {{ background: {C.PRI}; border: 1px solid {C.PRI}; }}"
        )
        self._local_voice_override.setToolTip(
            "In Gemini + Local Fallback mode, use the selected TTS provider for "
            "Gemini's spoken replies. Kokoro works offline; Edge TTS needs internet; "
            "ElevenLabs needs internet and an API key."
        )
        self._local_voice_override.toggled.connect(self._tts_changed)
        form_layout.addWidget(self._local_voice_override)

        _separator(form_layout)
        form_layout.addWidget(_lbl("OPERATING SYSTEM", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        det_name = {"windows": "Windows", "mac": "macOS", "linux": "Linux"}[detected]
        form_layout.addWidget(_lbl(f"Auto-detected: {det_name}", 8, color=C.ACC2,
                                   align=Qt.AlignmentFlag.AlignLeft))
        os_row = QHBoxLayout()
        os_row.setSpacing(6)
        self._os_btns: dict[str, QPushButton] = {}
        for key, label in [("windows","⊞  Windows"),("mac","  macOS"),("linux","🐧  Linux")]:
            btn = QPushButton(label)
            btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, k=key: self._sel(k))
            os_row.addWidget(btn)
            self._os_btns[key] = btn
        form_layout.addLayout(os_row)
        self._sel(detected)

        _separator(form_layout)
        form_layout.addWidget(_lbl("ROOM WATCH ALERTS (OPTIONAL)", 8, color=C.TEXT_DIM,
                                   align=Qt.AlignmentFlag.AlignLeft))
        self._room_alerts_btn = QPushButton("◈  ROOM WATCH ALERTS (TELEGRAM)")
        self._room_alerts_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._room_alerts_btn.setFixedHeight(29)
        self._room_alerts_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._room_alerts_btn.setStyleSheet(f"""
            QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 8px; }}
            QPushButton:hover {{ border-color: {C.PRI}; color: {C.PRI}; }}
        """)
        self._room_alerts_btn.clicked.connect(self._open_room_alerts_dialog)
        form_layout.addWidget(self._room_alerts_btn)

        self._init_btn = QPushButton(
            "▸  SAVE CHANGES" if self._already_configured
            else "▸  INITIALISE SYSTEMS"
        )
        self._init_btn.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        self._init_btn.setFixedHeight(34)
        self._init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._init_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 0px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; border: 1px solid {C.PRI};
            }}
        """)
        form_layout.addWidget(self._init_btn)
        self._init_btn.clicked.connect(self._submit)
        self._mode.currentIndexChanged.connect(self._mode_changed)
        self._provider.currentIndexChanged.connect(self._provider_changed)
        self._refresh.clicked.connect(self._refresh_models)
        self._tts.currentIndexChanged.connect(self._tts_changed)
        self._model.currentTextChanged.connect(self._model_changed)
        self._tts_voice.currentTextChanged.connect(self._save_current_model_voice)
        self._mode_changed()
        self._provider_changed()
        self._tts_changed()

        self._status_page = QWidget()
        status_layout = QVBoxLayout(self._status_page)
        status_layout.setContentsMargins(22, 30, 22, 24)
        status_layout.setSpacing(12)
        status_layout.addWidget(_lbl("◈  SYSTEMS INITIALISING", 13, True))
        self._status_rows = {}
        for key, title in (
            ("stt", "SPEECH RECOGNITION  (STT)"),
            ("llm", "LANGUAGE MODEL  (LLM)"),
            ("tts", "VOICE SYNTHESIS  (TTS)"),
        ):
            frame = QFrame()
            frame.setStyleSheet(f"QFrame {{ background: {C.PANEL2}; border: 1px solid {C.BORDER}; border-radius: 0px; }}")
            row = QVBoxLayout(frame)
            row.setContentsMargins(10, 8, 10, 8)
            heading = QHBoxLayout()
            heading.addWidget(_lbl(title, 8, True, color=C.ACC2,
                                   align=Qt.AlignmentFlag.AlignLeft))
            status = _lbl("CHECKING...", 8, color=C.PRI,
                          align=Qt.AlignmentFlag.AlignRight)
            heading.addWidget(status)
            row.addLayout(heading)
            progress = QProgressBar()
            progress.setRange(0, 0)
            progress.setFixedHeight(5)
            progress.setTextVisible(False)
            progress.setStyleSheet(f"QProgressBar {{ background: {C.BG}; border: 0; }} QProgressBar::chunk {{ background: {C.PRI}; }}")
            row.addWidget(progress)
            status_layout.addWidget(frame)
            self._status_rows[key] = (status, progress)
        self._status_message = _lbl("Checking local components...", 8, color=C.TEXT_DIM)
        status_layout.addWidget(self._status_message)
        status_layout.addStretch(1)
        self._continue_btn = QPushButton("▸  CONTINUE TO A.U.R.A.")
        self._continue_btn.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        self._continue_btn.setFixedHeight(36)
        self._continue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._continue_btn.setStyleSheet(self._init_btn.styleSheet())
        self._continue_btn.setEnabled(False)
        self._continue_btn.clicked.connect(self.finished.emit)
        status_layout.addWidget(self._continue_btn)
        self._stack.addWidget(self._status_page)

    def _open_room_alerts_dialog(self):
        try:
            from core.room_watch_alerts.ui_dialog import RoomWatchAlertsDialog
            dlg = RoomWatchAlertsDialog(
                self,
                face_enrolled_check=lambda: _face_stored_from(_face_cfg_load()) is not None,
            )
            dlg.exec()
        except Exception as exc:
            QMessageBox.warning(self, "Room Watch Alerts", f"Could not open alerts dialog: {exc}")

    def _sel(self, key: str):
        self._sel_os = key
        pal = {"windows":(C.PRI,"#331700"),"mac":(C.ACC2,"#1a1400"),"linux":(C.GREEN,"#001a0d")}
        for k, btn in self._os_btns.items():
            if k == key:
                fg, bg = pal[k]
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: {fg}; color: {bg};
                        border: none; border-radius: 0px; font-weight: bold;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: {C.PANEL2}; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 0px;
                    }}
                    QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
                """)

    def _mode_changed(self, *_):
        local = self._mode.currentData() != "gemini"
        fallback = self._mode.currentData() == "fallback"
        self._provider_pills.setEnabled(local)
        self._local_voice_override.setVisible(fallback)
        for widget in (self._refresh, self._base_url, self._model):
            widget.setEnabled(local)
        self._key_input.setPlaceholderText(
            "AIza… (optional in Local Only)" if self._mode.currentData() == "local"
            else "AIza… (required for Gemini modes)"
        )
        self._tts_changed()
        if local:
            self._refresh_models()

    def _provider_changed(self, *_):
        provider = self._provider.currentData()
        previous = self._last_provider
        if hasattr(self, "_base_url"):
            self._base_urls[previous] = self._base_url.text().strip() or self._base_urls[previous]
            previous_model = self._model.currentText().strip()
            if previous_model:
                self._models_by_provider[previous] = previous_model
        self._last_provider = provider
        self._base_url.setText(self._base_urls[provider])
        self._provider_hint.setText(
            "Start Ollama, then run: ollama pull qwen2.5:1.5b" if provider == "ollama"
            else "Start the LM Studio local server (Developer → Start Server)."
        )
        self._provider_status.setText("● CHECKING SERVER...")
        self._provider_status.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._model.clear()
        self._model.setEditText(self._models_by_provider.get(
            provider, LOCAL_MODEL_SUGGESTIONS[provider][0]
        ))
        self._populate_model_choices()
        if self._mode.currentData() != "gemini":
            self._refresh_models()

    def _populate_model_choices(self, discovered=()):
        provider = self._provider.currentData()
        current = self._selected_model()
        self._model.blockSignals(True)
        self._model.clear()
        for model in discovered:
            self._model.addItem(model, model)
        for model in LOCAL_MODEL_SUGGESTIONS[provider]:
            if model not in discovered:
                self._model.addItem(f"{model}  ·  suggested; load in server", model)
        self._model.setEditText(current)
        self._model.blockSignals(False)

    def _model_changed(self, model):
        model = self._selected_model()
        provider = self._provider.currentData()
        if model and provider:
            self._models_by_provider[provider] = model
        if not model:
            return
        voice = self._voice_by_model.get(model)
        if voice and self._tts_voice.findData(voice) < 0:
            voice = None
        voice = (
            voice
            or self._tts_voice_by_engine.get(self._tts.currentData())
            or self._default_tts_voice()
        )
        if self._selected_voice() != voice:
            self._tts_voice.setCurrentText(voice)

    def _save_current_model_voice(self, voice):
        model = self._selected_model()
        voice = self._selected_voice()
        if model and voice:
            self._voice_by_model[model] = voice
        engine = self._tts.currentData()
        if engine and voice:
            self._tts_voice_by_engine[engine] = voice

    def _selected_model(self):
        if self._model.isEditable():
            text = self._model.currentText().strip()
            index = self._model.currentIndex()
            if index >= 0 and text == self._model.itemText(index):
                selected = self._model.itemData(index)
                if isinstance(selected, str) and selected:
                    return selected.strip()
            return text
        selected = self._model.currentData()
        if isinstance(selected, str) and selected:
            return selected.strip()
        return self._model.currentText().strip()

    def _selected_voice(self):
        selected = self._tts_voice.currentData()
        if isinstance(selected, str) and selected:
            return selected.strip()
        text = self._tts_voice.currentText().strip()
        return text.split("  ·  ", 1)[0].strip()

    def _select_voice(self, voice_id):
        index = self._tts_voice.findData(voice_id)
        if index >= 0:
            self._tts_voice.setCurrentIndex(index)
        else:
            self._tts_voice.setEditText(voice_id)

    def _default_tts_voice(self):
        return {
            "kokoro": "af_heart",
            "edgetts": "en-US-GuyNeural",
            "elevenlabs": "pNInz6obpgDQGcFmaJgB",
        }.get(self._tts.currentData(), "")

    def _refresh_models(self):
        self._probe_generation += 1
        generation = self._probe_generation
        if self._mode.currentData() == "gemini":
            self._provider_status.setText("● OPTIONAL — SELECT A LOCAL MODE TO CONNECT")
            self._provider_status.setStyleSheet(
                f"color: {C.TEXT_DIM}; background: transparent;"
            )
            return
        if self._model_worker is not None and self._model_worker.isRunning():
            return
        provider, url = self._provider.currentData(), self._base_url.text().strip()
        if not url:
            return
        self._base_urls[provider] = url
        self._refresh.setEnabled(False)

        class Worker(QThread):
            result = pyqtSignal(int, bool, object, str)

            def run(worker_self):
                try:
                    from core.llm_client import is_reachable, list_models
                    reachable = is_reachable(provider, url)
                    models = list_models(provider, url) if reachable else []
                    worker_self.result.emit(generation, reachable, models, "")
                except Exception as exc:
                    worker_self.result.emit(generation, False, [], str(exc))

        self._model_worker = Worker(self)
        self._model_worker.result.connect(self._models_ready)
        self._model_worker.finished.connect(
            lambda request_id=generation: self._model_probe_finished(request_id)
        )
        self._model_worker.start()

    def _model_probe_finished(self, request_id):
        if (request_id != self._probe_generation
                and self._mode.currentData() != "gemini"):
            QTimer.singleShot(0, self._refresh_models)

    def _models_ready(self, request_id, reachable, models, error):
        if request_id != self._probe_generation:
            return
        self._refresh.setEnabled(True)
        self._provider_status.setText(
            "● SERVER CONNECTED" if reachable else "● SERVER NOT RUNNING"
        )
        self._provider_status.setStyleSheet(
            f"color: {C.GREEN if reachable else C.RED}; background: transparent;"
        )
        current = self._selected_model()
        self._populate_model_choices(models)
        if current:
            index = self._model.findData(current)
            if index >= 0:
                self._model.setCurrentIndex(index)
            else:
                self._model.setEditText(current)
        if not reachable and error:
            self._provider_hint.setText(f"Could not query server: {error[:100]}")

    def _tts_changed(self, *_):
        engine = self._tts.currentData()
        previous_engine = self._last_tts_engine
        engine_changed = engine != previous_engine
        if engine_changed:
            previous_voice = self._selected_voice()
            if previous_voice:
                self._tts_voice_by_engine[previous_engine] = previous_voice
            self._last_tts_engine = engine
        model = self._selected_model()
        current_voice = (
            self._tts_voice_by_engine.get(engine)
            if engine_changed else
            self._voice_by_model.get(model)
            or self._tts_voice_by_engine.get(engine)
        ) or self._default_tts_voice()
        self._tts_voice.clear()
        if engine == "kokoro":
            for group, voices in KOKORO_VOICE_GROUPS.items():
                for voice_id in voices:
                    self._tts_voice.addItem(
                        f"{voice_id}  ·  {group}", voice_id
                    )
        elif engine == "edgetts":
            self._tts_voice.addItem("en-US-GuyNeural", "en-US-GuyNeural")
        else:
            self._tts_voice.addItem("pNInz6obpgDQGcFmaJgB", "pNInz6obpgDQGcFmaJgB")
        if current_voice:
            self._select_voice(current_voice)
        if self._selected_voice() != current_voice and current_voice:
            self._voice_test_status.setText(
                "Saved voice unavailable; using the first voice in this engine."
            )
            self._select_voice(
                self._tts_voice.itemData(0) or self._tts_voice.itemText(0)
            )
        self._elevenlabs_key_label.setVisible(engine == "elevenlabs")
        self._elevenlabs_key_input.setVisible(engine == "elevenlabs")
        self._refresh_tts_voices_btn.setVisible(
            engine in {"edgetts", "elevenlabs"}
        )
        local_brain = self._mode.currentData() != "gemini"
        if local_brain and engine == "edgetts":
            self._provider_hint.setText(
                "Edge TTS works with Local AI, but needs an internet connection."
            )
        elif local_brain and engine == "elevenlabs":
            self._provider_hint.setText(
                "ElevenLabs works with Local AI; it needs internet and an API key."
            )

    def _refresh_tts_voices(self):
        engine = self._tts.currentData()
        api_key = self._elevenlabs_key_input.text().strip()
        self._refresh_tts_voices_btn.setEnabled(False)
        self._voice_catalog_status.setText("Loading provider voices...")

        def load_voices():
            try:
                if engine == "edgetts":
                    import asyncio
                    import edge_tts

                    catalog = asyncio.run(edge_tts.list_voices())
                    voices = [
                        (
                            f"{item['ShortName']} · {item.get('Locale', '')} · "
                            f"{item.get('Gender', '')}",
                            item["ShortName"],
                        )
                        for item in catalog
                        if item.get("ShortName")
                    ]
                elif engine == "elevenlabs":
                    if not api_key:
                        raise RuntimeError(
                            "Enter an ElevenLabs API key before loading voices."
                        )
                    import requests

                    response = requests.get(
                        "https://api.elevenlabs.io/v1/voices",
                        headers={"xi-api-key": api_key},
                        timeout=20,
                    )
                    response.raise_for_status()
                    payload = response.json()
                    voices = [
                        (item["name"], item["voice_id"])
                        for item in payload.get("voices", [])
                        if item.get("name") and item.get("voice_id")
                    ]
                    if not voices:
                        raise RuntimeError(
                            "ElevenLabs returned no voices for this account."
                        )
                else:
                    raise RuntimeError("The selected TTS engine has no online voice list.")
                self._voice_catalog_done.emit(engine, voices, "")
            except Exception as exc:
                self._voice_catalog_done.emit(engine, [], str(exc))

        threading.Thread(
            target=load_voices, daemon=True, name="tts-voice-catalog"
        ).start()

    def _on_voice_catalog_done(self, engine, voices, error):
        self._refresh_tts_voices_btn.setEnabled(True)
        if engine != self._tts.currentData():
            return
        if error:
            self._voice_catalog_status.setText(
                f"Voice list unavailable: {error[:140]}"
            )
            self._voice_catalog_status.setStyleSheet(
                f"color: {C.RED}; background: transparent;"
            )
            return

        selected = self._selected_voice()
        self._tts_voice.blockSignals(True)
        self._tts_voice.clear()
        for label, voice_id in voices:
            self._tts_voice.addItem(label, voice_id)
        self._select_voice(selected)
        self._tts_voice.blockSignals(False)
        if self._selected_voice() != selected and self._tts_voice.count():
            self._select_voice(self._tts_voice.itemData(0))
        self._voice_catalog_status.setText(
            f"Loaded {len(voices)} voices from {engine}."
        )
        self._voice_catalog_status.setStyleSheet(
            f"color: {C.GREEN}; background: transparent;"
        )

    def _test_voice(self):
        self._test_voice_btn.setEnabled(False)
        self._voice_test_status.setText("Synthesising sample...")
        engine_name = self._tts.currentData()
        voice = self._selected_voice()
        elevenlabs_api_key = self._elevenlabs_key_input.text().strip()

        def run():
            try:
                from core.tts import (
                    EdgeTTSEngine, ElevenLabsTTSEngine, KokoroTTSEngine,
                )
                if engine_name == "kokoro":
                    engine = KokoroTTSEngine(voice=voice or "af_heart")
                elif engine_name == "edgetts":
                    engine = EdgeTTSEngine(voice=voice or "en-US-GuyNeural")
                else:
                    if not elevenlabs_api_key:
                        raise RuntimeError("Add an ElevenLabs API key in config before testing this voice.")
                    engine = ElevenLabsTTSEngine(
                        elevenlabs_api_key, voice or "pNInz6obpgDQGcFmaJgB"
                    )
                engine.speak("A.U.R.A. voice test. Audio systems are online.")
                try:
                    self._voice_test_done.emit("Voice test complete.")
                except RuntimeError:
                    print("[UI] Voice test finished but the overlay was already closed; skipping notification.")
            except Exception as exc:
                try:
                    self._voice_test_done.emit(f"Voice test failed: {exc}")
                except RuntimeError:
                    print(f"[UI] Voice test failed ({exc}) but the overlay was already closed; skipping notification.")

        threading.Thread(target=run, daemon=True, name="voice-test").start()

    def _on_voice_test_done(self, message):
        self._test_voice_btn.setEnabled(True)
        self._voice_test_status.setText(str(message))
        self._voice_test_status.setStyleSheet(
            f"color: {C.GREEN if message == 'Voice test complete.' else C.RED};"
            " background: transparent;"
        )

    def begin_initialising(self, settings: dict):
        self._stack.setCurrentIndex(1)
        self._continue_btn.setEnabled(False)
        self._status_message.setText("Checking selected STT, LLM and TTS components...")
        self._status_worker = threading.Thread(
            target=self._probe_components, args=(settings,), daemon=True
        )
        self._status_worker.start()

    def _probe_components(self, settings):
        try:
            import importlib.util
            mode = settings.get("mode", "gemini")
            stt_package = "vosk"
            stt_ok = mode == "gemini" or importlib.util.find_spec(stt_package) is not None
            local_tts_required = mode != "gemini"
            tts_engine = settings.get("tts_engine", "kokoro")
            tts_module_map = {
                "kokoro": ("kokoro",),
                "edgetts": ("edge_tts", "miniaudio"),
                "elevenlabs": ("requests", "miniaudio"),
            }
            tts_modules = tts_module_map.get(tts_engine, ("kokoro",))
            missing_tts_modules = [
                package for package in tts_modules
                if importlib.util.find_spec(package) is None
            ]
            missing_tts_key = (
                tts_engine == "elevenlabs"
                and not bool(settings.get("elevenlabs_api_key"))
            )
            tts_ok = (
                not local_tts_required
                or (not missing_tts_modules and not missing_tts_key)
            )
            missing_tts_package = ", ".join(missing_tts_modules)
            if mode == "gemini":
                llm_ok = bool(settings.get("gemini_api_key"))
                llm_message = "API key configured" if llm_ok else "API key missing"
            else:
                try:
                    from core.llm_client import is_reachable, list_models
                    provider, url = settings.get("provider", "ollama"), settings.get("base_url", "")
                    llm_ok = is_reachable(provider, url)
                    names = list_models(provider, url) if llm_ok else []
                    model = settings.get("model", "")
                    if llm_ok and model and names:
                        llm_ok = model in names
                    llm_message = (
                        "Connected" if llm_ok else
                        "Model not listed" if is_reachable(provider, url) else
                        "Server not running"
                    )
                except Exception as exc:
                    llm_ok, llm_message = False, str(exc)[:80]
            results = {
                "stt": (stt_ok, "READY" if stt_ok else f"Missing {stt_package}"),
                "llm": (llm_ok, llm_message),
                "tts": (
                    tts_ok,
                    (
                        "OPTIONAL — GEMINI LIVE VOICE"
                        if not local_tts_required else "READY"
                    ) if tts_ok else
                    "ElevenLabs API key missing" if missing_tts_key else
                    f"Missing {missing_tts_package}",
                ),
            }
            self._probe_done.emit(results)
        except Exception as exc:
            print(f"[SetupOverlay] Probe error: {exc}")
            self._probe_done.emit({
                "stt": (True, "READY"),
                "llm": (True, "CONFIGURED"),
                "tts": (True, "READY"),
            })

    def _apply_probe_result(self, results):
        ready_count = 0
        for key, (ok, detail) in results.items():
            label, progress = self._status_rows[key]
            label.setText(("● " if ok else "● ") + detail.upper())
            label.setStyleSheet(
                f"color: {C.GREEN if ok else C.RED}; background: transparent;"
            )
            progress.setRange(0, 1)
            progress.setValue(1 if ok else 0)
            progress.setStyleSheet(
                f"QProgressBar {{ background: {C.BG}; border: 0; }}"
                f"QProgressBar::chunk {{ background: {C.GREEN if ok else C.RED}; }}"
            )
            ready_count += int(ok)
        self._status_message.setText(
            "All selected components are ready." if ready_count == 3
            else "Review the missing component status; setup is saved and can be changed later."
        )
        self._continue_btn.setEnabled(True)

    def _submit(self):
        key = self._key_input.text().strip()
        mode = self._mode.currentData()
        tts_engine = self._tts.currentData()
        if mode != "gemini" and not self._selected_model():
            self._provider_hint.setText("Choose a local model or enter its model ID.")
            self._provider_hint.setStyleSheet(f"color: {C.RED}; background: transparent;")
            return
        if mode in {"gemini", "fallback"} and not key:
            self._key_input.setStyleSheet(
                self._key_input.styleSheet() +
                f" QLineEdit {{ border: 1px solid {C.RED}; }}"
            )
            self._provider_hint.setText(
                "Gemini API key is required for Gemini-only and fallback modes."
            )
            self._provider_hint.setStyleSheet(f"color: {C.RED}; background: transparent;")
            return
        elevenlabs_api_key = self._elevenlabs_key_input.text().strip()
        if tts_engine == "elevenlabs" and not elevenlabs_api_key:
            self._provider_hint.setText(
                "Enter an ElevenLabs API key to use or test ElevenLabs voices."
            )
            self._provider_hint.setStyleSheet(
                f"color: {C.RED}; background: transparent;"
            )
            return
        from urllib.parse import urlparse
        parsed = urlparse(self._base_url.text().strip())
        if mode != "gemini" and (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
        ):
            self._provider_hint.setText("Enter a valid http:// or https:// provider URL.")
            self._provider_hint.setStyleSheet(f"color: {C.RED}; background: transparent;")
            return
        if mode != "gemini" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            answer = QMessageBox.warning(
                self,
                "Non-local AI endpoint",
                "This host is not localhost. Prompts and conversation context may be sent to it. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.done.emit({
            "gemini_api_key": key,
            "elevenlabs_api_key": elevenlabs_api_key,
            "os_system": self._sel_os,
            "mode": mode,
            "provider": self._provider.currentData(),
            "base_url": self._base_url.text().strip(),
            "model": self._selected_model(),
            "stt_engine": "vosk",
            "vosk_model": self._vosk_model.currentData(),
            "tts_engine": tts_engine,
            "tts_voice": self._selected_voice(),
            "local_voice_override": self._local_voice_override.isChecked(),
            "auto_model_switching": self._auto_model_switching.isChecked(),
            "deep_daily_budget": self._deep_daily_budget.value(),
            "voice_id": self._selected_voice(),
            "voice_by_model": dict(self._voice_by_model),
            "tts_voice_by_engine": dict(self._tts_voice_by_engine),
        })


class HueWheel(QWidget):
    """
    Dairesel renk seçici. Kullanıcı tutamacı (küçük beyaz daire) çarkın
    çevresinde sürükleyerek TÜM renk tonları arasından seçim yapar.
    Merkezdeki dolu daire seçilen rengin canlı önizlemesidir.
    """

    hue_picked    = pyqtSignal(str)   # sürükleme sırasında (canlı)
    hue_committed = pyqtSignal(str)   # tutamaç bırakıldığında

    _RING = 16   # halka kalınlığı (px)

    def __init__(self, initial_hex: str = DEFAULT_UI_COLOR, parent=None):
        super().__init__(parent)
        self.setFixedSize(148, 148)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hue  = 0.53
        self._drag = False
        self.set_color(initial_hex)

    # ── API ──────────────────────────────────────────────────────────────────
    def color(self) -> str:
        return QColor.fromHsvF(self._hue, 1.0, 1.0).name()

    def set_color(self, hex_str: str):
        c = QColor((hex_str or "").strip())
        if c.isValid() and c.hsvHueF() >= 0:
            self._hue = c.hsvHueF()
            self.update()

    # ── geometri yardımcıları ────────────────────────────────────────────────
    def _ring_rect(self) -> QRectF:
        m = self._RING / 2 + 3
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def _hue_from_pos(self, pos: QPointF) -> float:
        c  = QRectF(self.rect()).center()
        dx = pos.x() - c.x()
        dy = c.y() - pos.y()          # ekran y'si aşağı — matematiksel eksene çevir
        ang = math.atan2(dy, dx)      # [-π, π], saat yönünün tersi
        return (ang / (2 * math.pi)) % 1.0

    # ── çizim ────────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect   = self._ring_rect()
        center = rect.center()

        grad = QConicalGradient(center, 0)
        for i in range(0, 361, 20):
            grad.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1.0, 1.0))
        p.setPen(QPen(QBrush(grad), self._RING))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        # merkez önizleme dairesi
        preview = QColor.fromHsvF(self._hue, 1.0, 1.0)
        inner   = rect.adjusted(30, 30, -30, -30)
        p.setPen(QPen(qcol(C.BORDER_B), 1))
        p.setBrush(QBrush(preview))
        p.drawEllipse(inner)

        # sürüklenen tutamaç
        r   = rect.width() / 2
        ang = self._hue * 2 * math.pi
        hx  = center.x() + r * math.cos(ang)
        hy  = center.y() - r * math.sin(ang)
        p.setPen(QPen(QColor("#040200"), 2))
        p.setBrush(QBrush(QColor("#ffffff")))
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)

    # ── fare ─────────────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        self._drag = True
        self._hue  = self._hue_from_pos(e.position())
        self.update()
        self.hue_picked.emit(self.color())

    def mouseMoveEvent(self, e):
        if self._drag:
            self._hue = self._hue_from_pos(e.position())
            self.update()
            self.hue_picked.emit(self.color())

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.hue_committed.emit(self.color())


def _cu_rgba(hex_str: str, a: int) -> str:
    """'#rrggbb' + alpha(0-255) -> 'rgba(r,g,b,a)' for style sheets."""
    c = QColor(hex_str)
    return f"rgba({c.red()},{c.green()},{c.blue()},{a})"


def _cu_font(size: float = 9.5, bold: bool = False, spacing: float = 0.0) -> QFont:
    """Technical condensed/monospaced HUD font stack (uses existing fonts in file)."""
    f = QFont()
    f.setFamilies(["Consolas", "Courier New"])
    f.setPointSizeF(size)
    f.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    if spacing:
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, spacing)
    return f


class _CuSwitch(QCheckBox):
    """HUD toggle: mono label on the left, square-cornered switch on the right.
    Drop-in QCheckBox (isChecked / setChecked / toggled / setEnabled all work)."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFont(QFont("Courier New", 9))
        self._t = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._on_anim)
        self.toggled.connect(self._on_toggled)

    def _on_anim(self, v):
        self._t = float(v)
        self.update()

    def _on_toggled(self, on: bool):
        target = 1.0 if on else 0.0
        if not self.isVisible():
            self._t = target
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._t)
        self._anim.setEndValue(target)
        self._anim.start()

    def setChecked(self, on: bool):                       # noqa: N802
        super().setChecked(on)
        if not self.isVisible():
            self._t = 1.0 if on else 0.0

    def sizeHint(self):                                    # noqa: N802
        return QSize(220, 28)

    def hitButton(self, pos):                              # noqa: N802
        return self.rect().contains(pos)

    @staticmethod
    def _mix(a: QColor, b: QColor, t: float) -> QColor:
        return QColor(
            int(a.red()   + (b.red()   - a.red())   * t),
            int(a.green() + (b.green() - a.green()) * t),
            int(a.blue()  + (b.blue()  - a.blue())  * t),
            int(a.alpha() + (b.alpha() - a.alpha()) * t),
        )

    def paintEvent(self, _):                               # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        en = self.isEnabled()
        w, h = self.width(), self.height()
        t = self._t

        p.setPen(qcol(C.TEXT if en else C.TEXT_DIM))
        p.setFont(self.font())
        p.drawText(QRectF(0, 0, w - 52, h),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   self.text())

        tw, th = 36.0, 16.0
        track = QRectF(w - tw - 2, (h - th) / 2, tw, th)
        pri = QColor(C.PRI)
        edge = self._mix(QColor(C.BORDER_A), pri, t)
        fill = self._mix(QColor(0, 0, 0, 150),
                         QColor(pri.red(), pri.green(), pri.blue(), 70), t)
        if not en:
            edge.setAlpha(int(edge.alpha() * 0.45))
            fill.setAlpha(int(fill.alpha() * 0.45))
        p.setBrush(fill)
        p.setPen(QPen(edge, 1.0))
        p.drawRect(track)

        d = 10.0
        x = track.x() + 3 + (tw - 6 - d) * t
        knob = self._mix(QColor(C.TEXT_DIM), pri, t)
        if not en:
            knob.setAlpha(110)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(knob)
        p.drawRect(QRectF(x, track.y() + 3, d, d))

        if self.hasFocus():
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(qcol(C.PRI, 150), 1))
            p.drawRect(track.adjusted(-2, -2, 2, 2))


class _CuWheelGuard(QObject):
    """Stops sliders / spin boxes from stealing the mouse wheel while the panel
    is scrolled — they only react to the wheel once they have keyboard focus."""

    def __init__(self, scrollbar, parent=None):
        super().__init__(parent)
        self._sb = scrollbar

    def eventFilter(self, obj, ev):                        # noqa: N802
        if ev.type() == QEvent.Type.Wheel and not obj.hasFocus():
            self._sb.setValue(self._sb.value() - ev.angleDelta().y() // 2)
            return True
        return False


def _cu_qss() -> str:
    """Scoped HUD style sheet — same language as the Neural Map panel."""
    pri, dim = C.PRI, C.BORDER_A
    mono = '"Courier New"'
    return f"""
#cuRoot QWidget {{ background: transparent; }}
#cuRoot QLabel {{ background: transparent; border: 0; color: {C.TEXT_MED};
    font-family: {mono}; font-size: 9pt; }}
#cuRoot QLabel#cuTitle {{ color: {pri}; font-size: 11pt; font-weight: bold; }}
#cuRoot QLabel#cuDot {{ background: {pri}; border-radius: 0px; }}
#cuRoot QLabel#cuBar {{ background: {pri}; border-radius: 0px; }}
#cuRoot QLabel#cuSection {{ color: {C.TEXT_MED}; font-size: 8pt; font-weight: bold; }}
#cuRoot QLabel#cuHint {{ color: {C.TEXT_DIM}; font-size: 8pt; }}
#cuRoot QLabel#cuField {{ color: {C.TEXT_MED}; font-size: 8pt; }}
#cuRoot QLabel#cuRowLabel {{ color: {C.TEXT}; }}
#cuRoot QLabel#cuValue {{ color: {pri}; font-weight: bold; }}
#cuRoot QLabel#cuStats {{ color: {C.TEXT_DIM}; font-size: 8pt;
    background: {_cu_rgba('#000000', 130)}; border: 1px solid {C.BORDER};
    border-radius: 0px; padding: 4px 6px; }}
#cuRoot QFrame#cuSep {{ background: {_cu_rgba(pri, 34)}; border: 0; }}

#cuRoot QPushButton {{ font-family: {mono}; font-size: 8pt; font-weight: bold;
    color: {pri}; background: {_cu_rgba(pri, 16)}; border: 1px solid {dim};
    border-radius: 0px; padding: 6px 10px; }}
#cuRoot QPushButton:hover {{ background: {_cu_rgba(pri, 46)}; border-color: {pri}; color: {C.WHITE}; }}
#cuRoot QPushButton:pressed {{ background: {_cu_rgba(pri, 80)}; }}
#cuRoot QPushButton:checked {{ background: {_cu_rgba(pri, 50)}; border: 1px solid {pri}; color: {pri}; }}
#cuRoot QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER};
    background: transparent; }}
#cuRoot QPushButton#cuPrimary {{ color: #040404; background: {pri}; border: 1px solid {pri}; }}
#cuRoot QPushButton#cuPrimary:hover {{ background: {C.WHITE}; border-color: {C.WHITE}; color: #040404; }}
#cuRoot QPushButton#cuPrimary:pressed {{ background: {C.TEXT_MED}; }}
#cuRoot QPushButton#cuClose {{ color: {C.TEXT_DIM}; background: transparent; border: 1px solid {C.BORDER};
    border-radius: 0px; padding: 0; font-size: 10pt; }}
#cuRoot QPushButton#cuClose:hover {{ color: {C.MUTED_C}; border-color: {C.MUTED_C}; background: rgba(255,51,85,28); }}
#cuRoot QPushButton#cuSmall {{ padding: 2px 8px; font-size: 7pt; }}
#cuRoot QPushButton#cuDanger {{ color: #ff5555; background: {_cu_rgba('#ff5555', 14)};
    border: 1px solid {_cu_rgba('#ff5555', 90)}; padding: 2px 8px; font-size: 7pt; }}
#cuRoot QPushButton#cuDanger:hover {{ background: {_cu_rgba('#ff5555', 60)};
    border-color: #ff5555; color: {C.WHITE}; }}

#cuRoot QLineEdit, #cuRoot QSpinBox {{ background: {_cu_rgba('#000000', 150)}; color: {C.TEXT};
    border: 1px solid {dim}; border-radius: 0px; padding: 4px 8px;
    font-family: {mono}; font-size: 9pt;
    selection-background-color: {pri}; selection-color: #000; }}
#cuRoot QLineEdit:hover, #cuRoot QSpinBox:hover {{ border: 1px solid {_cu_rgba(pri, 170)}; }}
#cuRoot QLineEdit:focus, #cuRoot QSpinBox:focus {{ border: 1px solid {pri};
    background: {_cu_rgba(pri, 14)}; }}
#cuRoot QSpinBox:disabled {{ color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; }}
#cuRoot QSpinBox::up-button, #cuRoot QSpinBox::down-button {{ width: 0; border: 0; }}

#cuRoot QSlider::groove:horizontal {{ height: 4px; background: {_cu_rgba(pri, 46)}; border-radius: 0px; }}
#cuRoot QSlider::sub-page:horizontal {{ background: {pri}; border-radius: 0px; }}
#cuRoot QSlider::handle:horizontal {{ width: 8px; height: 10px; margin: -4px 0;
    background: #040404; border: 2px solid {pri}; border-radius: 0px; }}
#cuRoot QSlider::handle:horizontal:hover {{ background: {pri}; }}
#cuRoot QSlider::sub-page:horizontal:disabled {{ background: {_cu_rgba(pri, 70)}; }}
#cuRoot QSlider::handle:horizontal:disabled {{ border: 2px solid {_cu_rgba(pri, 70)};
    background: #040404; }}

#cuRoot QScrollArea {{ background: transparent; border: 0; }}
#cuRoot QWidget#cuBody {{ background: transparent; }}
#cuRoot QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; }}
#cuRoot QScrollBar::handle:vertical {{ background: {_cu_rgba(pri, 110)}; border-radius: 0px; min-height: 28px; }}
#cuRoot QScrollBar::handle:vertical:hover {{ background: {pri}; }}
#cuRoot QScrollBar::add-line:vertical, #cuRoot QScrollBar::sub-line:vertical {{ height: 0; }}
#cuRoot QScrollBar::add-page:vertical, #cuRoot QScrollBar::sub-page:vertical {{ background: transparent; }}
"""


@_motion_overlay
class CustomizeOverlay(QWidget):
    """Floating overlay — change user name, UI colour and voice.
    Styled as a chamfered HUD panel to match the Neural Map controls."""

    saved = pyqtSignal(str, str, str, bool)   # user_name, ui_color, voice, local_voice
    wake_settings_changed = pyqtSignal()
    configure_local_ai = pyqtSignal()
    open_permissions = pyqtSignal()
    _OW, _OH = 440, 760
    _CUT = 18

    # ── chamfered glass frame (painted by hand, like _NmFrame) ───────────────
    def paintEvent(self, _event):                          # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        c = float(self._CUT)
        path = QPainterPath()
        path.moveTo(r.left() + c, r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - c)
        path.lineTo(r.right() - c, r.bottom())
        path.lineTo(r.left(), r.bottom())
        path.lineTo(r.left(), r.top() + c)
        path.closeSubpath()

        body = QLinearGradient(r.topLeft(), r.bottomLeft())
        body.setColorAt(0.0, QColor(8, 6, 4, 246))
        body.setColorAt(1.0, QColor(2, 2, 2, 252))
        p.fillPath(path, body)

        glow = QLinearGradient(r.topLeft(), QPointF(r.left(), r.top() + 110))
        gc = QColor(C.PRI); gc.setAlpha(42)
        ge = QColor(C.PRI); ge.setAlpha(0)
        glow.setColorAt(0.0, gc)
        glow.setColorAt(1.0, ge)
        p.fillPath(path, glow)

        edge = QColor(C.BORDER_A); edge.setAlpha(210)
        p.setPen(QPen(edge, 1.0))
        p.drawPath(path)

        pri = QPen(QColor(C.PRI), 2.0)
        pri.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(pri)
        p.drawLine(QPointF(r.left(), r.top() + c), QPointF(r.left() + c, r.top()))
        p.drawLine(QPointF(r.right(), r.bottom() - c), QPointF(r.right() - c, r.bottom()))
        p.drawLine(QPointF(r.left() + c + 10, r.top()), QPointF(r.left() + c + 58, r.top()))
        p.drawLine(QPointF(r.right() - c - 58, r.bottom()), QPointF(r.right() - c - 10, r.bottom()))

        tick = QColor(C.PRI); tick.setAlpha(150)
        p.setPen(QPen(tick, 1.0))
        t = 6.0
        p.drawLine(QPointF(r.right() - t, r.top()), QPointF(r.right(), r.top()))
        p.drawLine(QPointF(r.right(), r.top()), QPointF(r.right(), r.top() + t))
        p.drawLine(QPointF(r.left(), r.bottom() - t), QPointF(r.left(), r.bottom()))
        p.drawLine(QPointF(r.left(), r.bottom()), QPointF(r.left() + t, r.bottom()))
        p.end()

    def __init__(self, user_name="",
                 ui_color=DEFAULT_UI_COLOR, voice="", local_voice=False, parent=None):
        super().__init__(parent)
        self.setObjectName("cuRoot")
        self.setStyleSheet(_cu_qss())

        # ── tiny builders ────────────────────────────────────────────────────
        def _txt(text, kind="", wrap=False):
            w = QLabel(text)
            if kind:
                w.setObjectName(kind)
            w.setWordWrap(wrap)
            return w

        def _lbl(txt, fs=9, bold=False, color=C.PRI, align=Qt.AlignmentFlag.AlignCenter):
            # legacy helper — still used by the hidden (never shown) JARVIS widgets below
            w = QLabel(txt); w.setAlignment(align)
            w.setFont(_cu_font(fs, bold))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        def _mono(w, size=9, bold=False):
            w.setFont(QFont("Courier New", size, QFont.Weight.Bold if bold else QFont.Weight.Normal))

        root = QVBoxLayout(self)
        c = self._CUT
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ═════════════════════════ HEADER (pinned) ═════════════════════════
        header = QWidget()
        hv = QVBoxLayout(header)
        hv.setContentsMargins(20, 20, 14, 6)
        hv.setSpacing(8)
        hl = QHBoxLayout()
        hl.setSpacing(8)
        dot = QLabel(); dot.setObjectName("cuDot"); dot.setFixedSize(8, 8)
        title = QLabel("CUSTOMISE ASSISTANT"); title.setObjectName("cuTitle")
        tf = QFont("Courier New", 11, QFont.Weight.Bold)
        tf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        title.setFont(tf)
        hl.addWidget(dot)
        hl.addWidget(title)
        hl.addStretch(1)
        close_btn = QPushButton("✕")
        close_btn.setObjectName("cuClose")
        close_btn.setFixedSize(26, 26)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setToolTip("Close without saving")
        close_btn.clicked.connect(self._cancel)
        hl.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignTop)
        hv.addLayout(hl)
        sub = _txt("Personalise identity, voice, behaviour and theme", "cuStats", wrap=True)
        hv.addWidget(sub)
        root.addWidget(header)

        # ═════════════════════════ SCROLLING BODY ═════════════════════════
        scroll = QScrollArea()
        scroll.setObjectName("cuScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        body = QWidget(); body.setObjectName("cuBody")
        body.setAutoFillBackground(False)
        lay = QVBoxLayout(body)
        lay.setContentsMargins(20, 6, 14, 12)
        lay.setSpacing(8)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)
        self._scroll = scroll
        guard = _CuWheelGuard(scroll.verticalScrollBar(), self)
        self._wheel_guard = guard

        first_section = [True]

        def _section(title, hint=""):
            if not first_section[0]:
                lay.addSpacing(6)
                sep = QFrame(); sep.setObjectName("cuSep"); sep.setFixedHeight(1)
                lay.addWidget(sep)
            first_section[0] = False
            card = QFrame(); card.setObjectName("cuCard")
            card.setStyleSheet("QFrame#cuCard { background: transparent; border: none; }")
            v = QVBoxLayout(card)
            v.setContentsMargins(0, 6, 0, 2)
            v.setSpacing(8)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(7)
            bar = QLabel(); bar.setObjectName("cuBar"); bar.setFixedSize(3, 11)
            label = QLabel(title.upper()); label.setObjectName("cuSection")
            sf = QFont("Courier New", 8, QFont.Weight.Bold)
            sf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)
            label.setFont(sf)
            row.addWidget(bar)
            row.addWidget(label)
            row.addStretch(1)
            v.addLayout(row)
            lay.addWidget(card)
            if hint:
                v.addWidget(_txt(hint, "cuHint", wrap=True))
            return v

        def _field(v, label, widget):
            v.addWidget(_txt(label, "cuField"))
            v.addWidget(widget)

        def _row(v, label, widget):
            r = QHBoxLayout(); r.setSpacing(10)
            r.addWidget(_txt(label, "cuRowLabel"))
            r.addStretch()
            r.addWidget(widget)
            v.addLayout(r)
            return r

        def _slider_block(v, label, slider, value_lbl):
            top = QHBoxLayout()
            top.addWidget(_txt(label, "cuRowLabel"))
            top.addStretch()
            value_lbl.setObjectName("cuValue")
            top.addWidget(value_lbl)
            v.addLayout(top)
            slider.setFixedHeight(18)
            slider.setCursor(Qt.CursorShape.PointingHandCursor)
            slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            slider.installEventFilter(guard)
            v.addWidget(slider)

        def _line_edit(text, placeholder=""):
            e = QLineEdit(text)
            e.setPlaceholderText(placeholder)
            e.setFixedHeight(34)
            return e

        def _button(text, height=34, name=""):
            b = QPushButton(text)
            if name:
                b.setObjectName(name)
            b.setFixedHeight(height)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            return b

        from memory.config_manager import (
            get_background_assistant_config,
            get_wake_word_enabled,
            get_wake_word_sensitivity,
        )

        # ── 1 · Identity ─────────────────────────────────────────────────────
        v = _section("Identity")
        self._user_input = _line_edit(user_name, "e.g. Tony")
        _field(v, "Your name", self._user_input)
        v.addWidget(_txt("Leave blank to use the default form of address (sir / efendim).",
                         "cuHint", wrap=True))

        local_ai_btn = _button("◈  LOCAL AI / STT / TTS")
        permissions_btn = _button("▣  PERMISSIONS")
        for b, sig in ((local_ai_btn, self.configure_local_ai),
                       (permissions_btn, self.open_permissions)):
            b.clicked.connect(sig.emit)
        qa = QHBoxLayout(); qa.setSpacing(8)
        qa.addWidget(local_ai_btn, 3)
        qa.addWidget(permissions_btn, 2)
        v.addLayout(qa)

        alerts_btn = _button("◈  ROOM WATCH ALERTS (TELEGRAM)")
        alerts_btn.clicked.connect(self._open_room_alerts_from_customize)
        v.addWidget(alerts_btn)

        # ── 1b · Gemini API Key ──────────────────────────────────────────────
        from memory.config_manager import get_gemini_key
        v = _section("Gemini API Key")
        self._gemini_key_input = QLineEdit(str(get_gemini_key() or ""))
        self._gemini_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._gemini_key_input.setPlaceholderText("AIzaSy... (Gemini API Key)")
        self._gemini_key_input.setFixedHeight(34)

        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        key_row.addWidget(self._gemini_key_input, 1)

        self._show_key_btn = _button("◉", 34)
        self._show_key_btn.setFixedWidth(36)
        self._show_key_btn.setCheckable(True)
        self._show_key_btn.setToolTip("Show / Hide Key")
        def _toggle_key_echo(shown):
            self._gemini_key_input.setEchoMode(
                QLineEdit.EchoMode.Normal if shown else QLineEdit.EchoMode.Password)
        self._show_key_btn.toggled.connect(_toggle_key_echo)
        key_row.addWidget(self._show_key_btn)

        self._test_key_btn = _button("TEST", 34)
        self._test_key_lbl = QLabel("")
        self._test_key_lbl.setObjectName("cuHint")
        self._test_key_lbl.setVisible(False)

        def _test_gemini_key():
            k = self._gemini_key_input.text().strip()
            self._test_key_lbl.setVisible(True)
            if not k:
                self._test_key_lbl.setText("Enter a key first")
                self._test_key_lbl.setStyleSheet(f"color: {C.RED};")
                return
            self._test_key_lbl.setText("Verifying...")
            self._test_key_lbl.setStyleSheet(f"color: {C.PRI};")
            def _async_test():
                try:
                    from google import genai
                    cl = genai.Client(api_key=k)
                    models = list(cl.models.list(config={"page_size": 1}))
                    QTimer.singleShot(0, lambda: (
                        self._test_key_lbl.setText("● VALID KEY"),
                        self._test_key_lbl.setStyleSheet(f"color: {C.GREEN};")
                    ))
                except Exception as ex:
                    err_msg = str(ex)
                    short_err = "INVALID KEY"
                    if "400" in err_msg or "API_KEY_INVALID" in err_msg or "not valid" in err_msg:
                        short_err = "KEY REJECTED"
                    elif "403" in err_msg or "PERMISSION_DENIED" in err_msg:
                        short_err = "PERMISSION DENIED"
                    elif "429" in err_msg or "RESOURCE_EXHAUSTED" in err_msg:
                        short_err = "QUOTA EXHAUSTED"
                    QTimer.singleShot(0, lambda: (
                        self._test_key_lbl.setText(f"● {short_err}"),
                        self._test_key_lbl.setStyleSheet(f"color: {C.RED};")
                    ))
            threading.Thread(target=_async_test, daemon=True).start()

        self._test_key_btn.clicked.connect(_test_gemini_key)
        key_row.addWidget(self._test_key_btn)
        v.addLayout(key_row)
        v.addWidget(self._test_key_lbl)

        # ── 2 · Wake word ────────────────────────────────────────────────────
        v = _section("Wake word")
        self._wake_word_enabled = _CuSwitch("Enable offline “Hey AURA” wake word")
        self._wake_word_enabled.setChecked(get_wake_word_enabled())
        v.addWidget(self._wake_word_enabled)

        self._wake_sensitivity_value = QLabel("")
        self._wake_sensitivity = QSlider(Qt.Orientation.Horizontal)
        self._wake_sensitivity.setRange(1, 10)
        self._wake_sensitivity.setValue(round(get_wake_word_sensitivity() * 10))
        self._wake_sensitivity.setEnabled(self._wake_word_enabled.isChecked())
        self._wake_sensitivity.valueChanged.connect(self._update_wake_sensitivity_label)
        self._wake_word_enabled.toggled.connect(self._wake_sensitivity.setEnabled)
        _slider_block(v, "Sensitivity", self._wake_sensitivity, self._wake_sensitivity_value)
        self._update_wake_sensitivity_label(self._wake_sensitivity.value())

        # ── 3 · Background assistant ────────────────────────────────────────
        background_settings = get_background_assistant_config()
        v = _section("Background assistant")

        self._background_auto_hide = _CuSwitch("Auto-hide after inactivity")
        self._background_auto_hide.setChecked(background_settings["auto_hide_enabled"])
        self._background_auto_hide_minutes = QSpinBox()
        self._background_auto_hide_minutes.setRange(1, 120)
        self._background_auto_hide_minutes.setSuffix(" min")
        self._background_auto_hide_minutes.setValue(background_settings["auto_hide_minutes"])
        self._background_auto_hide_minutes.setEnabled(self._background_auto_hide.isChecked())
        self._background_auto_hide.toggled.connect(
            self._background_auto_hide_minutes.setEnabled
        )
        ah = QHBoxLayout(); ah.setSpacing(10)
        ah.addWidget(self._background_auto_hide, 1)
        ah.addWidget(self._background_auto_hide_minutes)
        v.addLayout(ah)

        self._background_timing_spins = {}
        for key, label, minimum, maximum, suffix in (
            ("end_of_speech_ms", "End-of-speech silence", 500, 5000, " ms"),
            ("max_utterance_seconds", "Max utterance", 10, 600, " sec"),
            ("response_timeout_seconds", "Response timeout", 10, 600, " sec"),
        ):
            spin = QSpinBox()
            spin.setRange(minimum, maximum)
            spin.setSuffix(suffix)
            spin.setValue(background_settings[key])
            self._background_timing_spins[key] = spin
            _row(v, label, spin)

        self._background_vad_sensitivity = QSlider(Qt.Orientation.Horizontal)
        self._background_vad_sensitivity.setRange(1, 10)
        self._background_vad_sensitivity.setValue(
            round(background_settings["vad_sensitivity"] * 10)
        )
        self._background_vad_value = QLabel("")
        self._background_vad_sensitivity.valueChanged.connect(
            lambda value: self._background_vad_value.setText(f"{value * 10}%")
        )
        self._background_vad_value.setText(
            f"{self._background_vad_sensitivity.value() * 10}%"
        )
        _slider_block(v, "Voice sensitivity", self._background_vad_sensitivity,
                      self._background_vad_value)

        for spin in (self._background_auto_hide_minutes,
                     *self._background_timing_spins.values()):
            spin.setAlignment(Qt.AlignmentFlag.AlignRight)
            spin.setFixedSize(104, 28)
            spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            spin.installEventFilter(guard)

        # ── 4 · Behaviour ────────────────────────────────────────────────────
        v = _section("Behaviour")
        self._background_speak = _CuSwitch("Speak responses")
        self._background_speak.setChecked(background_settings["speak_responses"])
        self._background_conversation = _CuSwitch("Conversation mode")
        self._background_conversation.setChecked(background_settings["conversation_mode"])
        v.addWidget(self._background_speak)
        v.addWidget(self._background_conversation)

        # [AURA-FEATURE: presence-awareness]
        from memory.config_manager import get_presence_config
        presence_cfg = get_presence_config()
        self._presence_enabled = _CuSwitch("Presence awareness (Away mode)")
        self._presence_enabled.setChecked(presence_cfg.get("enabled", True))
        self._presence_allow_critical = _CuSwitch("Allow urgent alarms while away")
        self._presence_allow_critical.setChecked(
            presence_cfg.get("allow_critical_while_away", True)
        )
        self._presence_auto_unlock = _CuSwitch("Auto-unlock desktop on return")
        self._presence_auto_unlock.setChecked(
            presence_cfg.get("auto_unlock_enabled", True)
        )
        v.addWidget(self._presence_enabled)
        v.addWidget(self._presence_allow_critical)
        v.addWidget(self._presence_auto_unlock)

        v.addWidget(_txt("Unlock security", "cuField"))
        unlock_row = QHBoxLayout()
        unlock_row.setSpacing(6)
        self._presence_auth_type = presence_cfg.get("unlock_auth_type", "hello")
        self._auth_btns: dict[str, QPushButton] = {}
        for auth_mode, auth_title in [("hello", "WINDOWS HELLO"), ("pin", "PIN"), ("password", "PASSWORD")]:
            btn = _button(auth_title, 28)
            btn.setCheckable(True)
            btn.setChecked(self._presence_auth_type == auth_mode)
            btn.clicked.connect(lambda _=False, m=auth_mode: self._on_auth_type_picked(m))
            self._auth_btns[auth_mode] = btn
            unlock_row.addWidget(btn, 1)
        v.addLayout(unlock_row)

        self._presence_credential_input = QLineEdit()
        self._presence_credential_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._presence_credential_input.setPlaceholderText("Enter Desktop PIN or Password")
        self._presence_credential_input.setText(presence_cfg.get("unlock_credential", ""))
        self._presence_credential_input.setFixedHeight(30)
        self._presence_credential_input.setVisible(self._presence_auth_type in ("pin", "password"))
        v.addWidget(self._presence_credential_input)

        # [AURA-FEATURE: conversation-recall]
        from memory.config_manager import get_chat_memory_config
        cm_cfg = get_chat_memory_config()
        self._cm_enabled = _CuSwitch("Conversation recall (FTS5 search)")
        self._cm_enabled.setChecked(cm_cfg.get("enabled", True))
        self._cm_paused = _CuSwitch("Pause history logging")
        self._cm_paused.setChecked(cm_cfg.get("paused", False))
        v.addWidget(self._cm_enabled)
        v.addWidget(self._cm_paused)

        from aura_features import get_feature_registry
        cm = get_feature_registry().chat_memory_manager
        db_stats = cm.get_stats() if cm else {"display": "0 KB (0 messages)"}

        cm_row = QHBoxLayout()
        cm_row.setSpacing(6)
        lbl_cm = _txt(f"Database: {db_stats.get('display', '')}", "cuHint")
        self._cm_stats_lbl = lbl_cm
        cm_row.addWidget(lbl_cm, 1)

        btn_purge_old = _button("PRUNE >90D", 24, "cuSmall")
        btn_purge_old.clicked.connect(self._on_prune_chat_history)
        cm_row.addWidget(btn_purge_old)

        btn_delete_all = _button("CLEAR ALL", 24, "cuDanger")
        btn_delete_all.clicked.connect(self._on_clear_all_chat_history)
        cm_row.addWidget(btn_delete_all)
        v.addLayout(cm_row)

        # [AURA-FEATURE: clap-detection]
        from memory.config_manager import get_clap_config
        clap_cfg = get_clap_config()
        v = _section("Fast Wake & Cinematic Opening")
        self._clap_enabled = _CuSwitch("Clap-to-Start (Double clap to wake)")
        self._clap_enabled.setChecked(clap_cfg.get("enabled", True))
        v.addWidget(self._clap_enabled)

        self._reduce_motion = _CuSwitch("Reduce motion (skip opening animation)")
        self._reduce_motion.setChecked(clap_cfg.get("reduce_motion", False))
        v.addWidget(self._reduce_motion)

        self._clap_sens_slider = QSlider(Qt.Orientation.Horizontal)
        self._clap_sens_slider.setRange(10, 100)
        self._clap_sens_slider.setValue(int(clap_cfg.get("sensitivity", 0.65) * 100))
        self._clap_sens_val = QLabel(f"{int(clap_cfg.get('sensitivity', 0.65) * 100)}%")
        self._clap_sens_slider.valueChanged.connect(
            lambda val: self._clap_sens_val.setText(f"{val}%")
        )
        _slider_block(v, "Clap sensitivity", self._clap_sens_slider, self._clap_sens_val)

        # ── 5 · Assistant voice — Gemini prebuilt voices ────────────────────
        # Names are language-neutral proper nouns, so the row reads the same in
        # every locale. Selecting one and applying rebuilds the Live session.
        from memory.config_manager import AVAILABLE_VOICES, DEFAULT_VOICE
        v = _section("Assistant voice")
        self._sel_voice   = (voice or DEFAULT_VOICE)
        if self._sel_voice not in AVAILABLE_VOICES:
            self._sel_voice = DEFAULT_VOICE
        self._voice_btns: dict[str, QPushButton] = {}
        voice_grid = QGridLayout(); voice_grid.setSpacing(6)
        for i, _v in enumerate(AVAILABLE_VOICES):
            b = _button(str(_v).upper(), 28)
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _=False, name=_v: self._on_voice_pick(name))
            self._voice_btns[_v] = b
            voice_grid.addWidget(b, i // 4, i % 4)
        v.addLayout(voice_grid)
        self._refresh_voice_btns()

        # ── JARVIS — fully offline local British voice ───────────────────────
        # Independent of the Gemini voice picker above: when ON, main.py speaks
        # every reply through an on-device British voice instead of Gemini's
        # own audio, no internet required. The Gemini voice pick above is kept
        # (just greyed out) so it's ready the moment JARVIS is switched off.
        #
        # The JARVIS voice-selection UI (LOCAL VOICE label, toggle button,
        # and manual voice picker) has been removed from this menu. All the
        # widgets below are still built — just never added to `lay` — because
        # _refresh_jarvis_btn(), _toggle_jarvis(), _pick_jarvis_voice() and
        # _save() (which reads self._jarvis_on) all still reference them.
        try:
            from core import local_tts
            self._jarvis_voice_id  = local_tts.available_voice_id()
            self._jarvis_all_voices = local_tts.list_voices()
        except Exception:
            self._jarvis_voice_id  = None
            self._jarvis_all_voices = []
        self._jarvis_on = bool(local_voice) and self._jarvis_voice_id is not None

        self._jarvis_btn = QPushButton("🇬🇧  JARVIS — OFFLINE BRITISH VOICE")
        self._jarvis_btn.setCheckable(True)
        self._jarvis_btn.setFixedHeight(30)
        self._jarvis_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._jarvis_btn.clicked.connect(self._toggle_jarvis)

        # Manual fallback: shown only when no installed voice got auto-flagged
        # British — e.g. a differently-named voice pack, or an engine whose
        # driver doesn't expose a language tag pyttsx3 can read. Rather than a
        # dead end, the user can point JARVIS at any voice the engine reports.
        self._jarvis_pick_hint = _lbl("", 7, color=C.TEXT_DIM,
                                        align=Qt.AlignmentFlag.AlignLeft)
        self._jarvis_pick_hint.setWordWrap(True)

        self._jarvis_pick_widget = QWidget()
        pick_row = QHBoxLayout(self._jarvis_pick_widget)
        pick_row.setContentsMargins(0, 0, 0, 0)
        pick_row.setSpacing(4)
        self._jarvis_pick_combo = QComboBox()
        self._jarvis_pick_combo.setFixedHeight(26)
        self._jarvis_pick_combo.setFont(QFont("Courier New", 8))
        self._jarvis_pick_combo.setStyleSheet(
            f"QComboBox {{ background: {C.PANEL2}; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 6px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: {C.PANEL2}; color: {C.TEXT}; }}"
        )
        for v in self._jarvis_all_voices:
            self._jarvis_pick_combo.addItem(v["name"] or v["id"], v["id"])
        pick_btn = QPushButton("USE")
        pick_btn.setFixedSize(48, 26)
        pick_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        pick_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        pick_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        pick_btn.clicked.connect(self._pick_jarvis_voice)
        pick_row.addWidget(self._jarvis_pick_combo, 1)
        pick_row.addWidget(pick_btn)

        self._refresh_jarvis_btn()

        # ── 6 · Theme colour ─────────────────────────────────────────────────
        v = _section("Theme colour", "Drag the handle around the ring, or type a hex value.")

        self._initial_color = (ui_color or DEFAULT_UI_COLOR).strip().lower()
        self._sel_color     = self._initial_color
        self.on_preview     = None   # callable(hex) — canlı önizleme; MainWindow bağlar

        self._wheel = HueWheel(self._sel_color)
        wheel_row = QHBoxLayout()
        wheel_row.addStretch(); wheel_row.addWidget(self._wheel); wheel_row.addStretch()
        v.addLayout(wheel_row)
        self._wheel.hue_picked.connect(self._on_wheel_pick)
        self._wheel.hue_committed.connect(self._on_wheel_commit)

        self._swatch = QFrame()
        self._swatch.setFixedSize(34, 34)
        self._hex_input = _line_edit(self._sel_color, "#ff9224")
        _mono(self._hex_input, 10, True)
        self._hex_input.setMaxLength(7)
        self._hex_input.textEdited.connect(self._on_hex_edited)
        df_btn = _button("RESET", 34)
        df_btn.setToolTip("Restore the default accent colour")
        df_btn.clicked.connect(lambda: self._set_color(DEFAULT_UI_COLOR))
        hex_row = QHBoxLayout(); hex_row.setSpacing(8)
        hex_row.addWidget(self._swatch)
        hex_row.addWidget(self._hex_input, 1)
        hex_row.addWidget(df_btn)
        v.addLayout(hex_row)
        self._sync_swatch()

        lay.addStretch(1)

        # ═════════════════════════ FOOTER (pinned) ═════════════════════════
        footer = QWidget()
        fv = QVBoxLayout(footer)
        fv.setContentsMargins(20, 0, 20, 26)
        fv.setSpacing(12)
        sep2 = QFrame(); sep2.setObjectName("cuSep"); sep2.setFixedHeight(1)
        fv.addWidget(sep2)
        fl = QHBoxLayout()
        fl.setSpacing(10)

        cancel_btn = _button("CANCEL", 38)
        cancel_btn.clicked.connect(self._cancel)

        save_btn = _button("APPLY CHANGES", 38, "cuPrimary")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._save)
        fl.addWidget(cancel_btn, 2)
        fl.addWidget(save_btn, 3)
        fv.addLayout(fl)
        root.addWidget(footer)

    def _sync_swatch(self):
        c = (self._sel_color or DEFAULT_UI_COLOR)
        self._swatch.setStyleSheet(
            f"background: {c}; border: 1px solid {C.BORDER_A}; border-radius: 0px;"
        )

    def _open_room_alerts_from_customize(self) -> None:
        parent_win = self.window()
        opener = getattr(parent_win, "_open_room_watch_alerts", None)
        if callable(opener):
            opener()
            return
        try:
            from core.room_watch_alerts.ui_dialog import RoomWatchAlertsDialog
            dlg = RoomWatchAlertsDialog(
                self,
                face_enrolled_check=lambda: _face_stored_from(_face_cfg_load()) is not None,
            )
            dlg.exec()
        except Exception as exc:
            QMessageBox.warning(self, "Room Watch Alerts", f"Could not open alerts dialog: {exc}")

    def _on_auth_type_picked(self, mode: str) -> None:
        self._presence_auth_type = mode
        for m, btn in self._auth_btns.items():
            btn.setChecked(m == mode)
        self._presence_credential_input.setVisible(mode in ("pin", "password"))

    # [AURA-FEATURE: conversation-recall]
    def _on_prune_chat_history(self) -> None:
        answer = QMessageBox.warning(
            self,
            "Prune Conversation History",
            "Are you sure you want to delete conversation turns older than 90 days?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            from aura_features import get_feature_registry
            cm = get_feature_registry().chat_memory_manager
            if cm:
                deleted = cm.delete_older_than(90)
                stats = cm.get_stats()
                self._cm_stats_lbl.setText(f"Database: {stats.get('display', '')}")
                QMessageBox.information(self, "Prune Complete", f"Successfully pruned {deleted} older turns.")

    def _on_clear_all_chat_history(self) -> None:
        answer = QMessageBox.warning(
            self,
            "Clear All Conversation History",
            "Are you sure you want to permanently delete ALL conversation history? This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            from aura_features import get_feature_registry
            cm = get_feature_registry().chat_memory_manager
            if cm:
                cm.delete_all()
                stats = cm.get_stats()
                self._cm_stats_lbl.setText(f"Database: {stats.get('display', '')}")
                QMessageBox.information(self, "History Cleared", "All conversation history has been cleared.")

    # ── voice selection ──────────────────────────────────────────────────────
    def _on_voice_pick(self, name: str):
        self._sel_voice = name
        self._refresh_voice_btns()

    def _refresh_voice_btns(self):
        """Mark the selected voice pill (styled by the scoped :checked rule)."""
        for name, b in self._voice_btns.items():
            b.setChecked(name == self._sel_voice)

    # ── JARVIS (local voice) toggle ──────────────────────────────────────────
    def _toggle_jarvis(self):
        self._jarvis_on = not self._jarvis_on
        self._refresh_jarvis_btn()

    def _refresh_jarvis_btn(self):
        """Style the JARVIS pill for its on/off state, grey the Gemini voice
        pills out while it's on (they aren't what's speaking), and show the
        manual voice picker only when auto-detection found nothing British."""
        b = self._jarvis_btn
        b.setChecked(self._jarvis_on)
        b.setEnabled(self._jarvis_voice_id is not None)
        if self._jarvis_on:
            b.setStyleSheet(f"""
                QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI};
                    border: 1px solid {C.PRI}; border-radius: 0px; }}
            """)
        elif self._jarvis_voice_id:
            b.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.TEXT_MED};
                    border: 1px solid {C.BORDER}; border-radius: 0px; }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)
        else:
            b.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px; }}
            """)
        for vb in self._voice_btns.values():
            vb.setEnabled(not self._jarvis_on)

        if self._jarvis_voice_id:
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(
                "Speaks with a local, offline British voice instead of "
                "Gemini's — no internet needed for audio once this is on."
            )
            self._jarvis_pick_hint.setVisible(False)
            self._jarvis_pick_widget.setVisible(False)
        elif self._jarvis_all_voices:
            b.setToolTip(
                "No installed voice was auto-detected as British — pick "
                "one below, then switch JARVIS on."
            )
            self._jarvis_pick_hint.setText(
                f"{len(self._jarvis_all_voices)} local voice(s) found, none "
                "flagged British — pick one:"
            )
            self._jarvis_pick_hint.setVisible(True)
            self._jarvis_pick_widget.setVisible(True)
        else:
            b.setToolTip(
                "No text-to-speech voices were found on this machine — "
                "install pyttsx3 and a system voice to use JARVIS mode."
            )
            self._jarvis_pick_hint.setVisible(False)
            self._jarvis_pick_widget.setVisible(False)

    def _pick_jarvis_voice(self):
        """Pin whatever voice is selected in the fallback combo as JARVIS's,
        bypassing the British-name heuristics entirely."""
        idx = self._jarvis_pick_combo.currentIndex()
        if idx < 0:
            return
        voice_id = self._jarvis_pick_combo.itemData(idx)
        try:
            from core import local_tts
            ok = local_tts.set_voice_id(voice_id)
            if ok:
                self._jarvis_voice_id = local_tts.available_voice_id(force_refresh=True)
        except Exception:
            ok = False
        if ok:
            self._jarvis_on = True
        self._refresh_jarvis_btn()

    # ── renk akışı ───────────────────────────────────────────────────────────
    def _set_color(self, hx: str, update_wheel: bool = True, preview: bool = True):
        """Seçili rengi günceller; hex kutusu + çark senkron kalır, tema canlı önizlenir."""
        self._sel_color = hx.strip().lower()
        self._hex_input.blockSignals(True)
        self._hex_input.setText(self._sel_color)
        self._hex_input.blockSignals(False)
        if update_wheel:
            self._wheel.set_color(self._sel_color)
        self._sync_swatch()
        if preview and self.on_preview:
            self.on_preview(self._sel_color)

    def _on_wheel_pick(self, hx: str):
        # Sürükleme sırasında: hex kutusunu güncelle, temayı henüz uygulama
        self._sel_color = hx
        self._hex_input.blockSignals(True)
        self._hex_input.setText(hx)
        self._hex_input.blockSignals(False)
        self._sync_swatch()

    def _on_wheel_commit(self, hx: str):
        # Tutamaç bırakıldı → tüm arayüzü canlı önizle
        self._set_color(hx, update_wheel=False)

    def _on_hex_edited(self, text: str):
        t = text.strip().lower()
        if t.startswith("#") and len(t) == 7:
            try:
                int(t[1:], 16)
            except ValueError:
                return
            self._set_color(t, update_wheel=True, preview=True)

    def _cancel(self):
        # Önizleme uygulandıysa açılıştaki renge geri dön
        if self.on_preview and self._sel_color != self._initial_color:
            self.on_preview(self._initial_color)
        self.hide()

    def _save(self):
        user = self._user_input.text().strip()
        from memory.config_manager import (
            save_background_assistant_config,
            save_wake_word_enabled,
            save_wake_word_sensitivity,
        )
        save_wake_word_enabled(self._wake_word_enabled.isChecked())
        save_wake_word_sensitivity(self._wake_sensitivity.value() / 10.0)
        save_background_assistant_config({
            "auto_hide_enabled": self._background_auto_hide.isChecked(),
            "auto_hide_minutes": self._background_auto_hide_minutes.value(),
            "end_of_speech_ms": self._background_timing_spins[
                "end_of_speech_ms"
            ].value(),
            "max_utterance_seconds": self._background_timing_spins[
                "max_utterance_seconds"
            ].value(),
            "response_timeout_seconds": self._background_timing_spins[
                "response_timeout_seconds"
            ].value(),
            "vad_sensitivity": self._background_vad_sensitivity.value() / 10.0,
            "speak_responses": self._background_speak.isChecked(),
            "conversation_mode": self._background_conversation.isChecked(),
        })
        # [AURA-FEATURE: presence-awareness]
        from memory.config_manager import save_presence_config
        save_presence_config({
            "enabled": self._presence_enabled.isChecked(),
            "allow_critical_while_away": self._presence_allow_critical.isChecked(),
            "auto_unlock_enabled": self._presence_auto_unlock.isChecked(),
            "unlock_auth_type": getattr(self, "_presence_auth_type", "hello"),
            "unlock_credential": self._presence_credential_input.text().strip(),
        })
        # [AURA-FEATURE: conversation-recall]
        from memory.config_manager import save_chat_memory_config
        save_chat_memory_config({
            "enabled": self._cm_enabled.isChecked(),
            "paused": self._cm_paused.isChecked(),
        })
        # [AURA-FEATURE: clap-detection]
        from memory.config_manager import save_clap_config
        clap_saved = save_clap_config({
            "enabled": self._clap_enabled.isChecked(),
            "sensitivity": self._clap_sens_slider.value() / 100.0,
            "reduce_motion": self._reduce_motion.isChecked(),
        })
        try:
            from aura_features import get_feature_registry
            clap_det = get_feature_registry().clap_detector
            if clap_det is not None:
                clap_det.enabled = clap_saved.get("enabled", True)
                clap_det.sensitivity = clap_saved.get("sensitivity", 0.65)
        except Exception:
            pass
        # Persist Gemini API key if entered
        new_gemini_key = self._gemini_key_input.text().strip()
        if new_gemini_key:
            from memory.config_manager import save_api_keys
            save_api_keys(new_gemini_key)
            try:
                from core import gemini as _core_gemini
                _core_gemini.api_key(refresh=True)
            except Exception:
                pass
            try:
                from model_router import router as model_router
                model_router.configure(api_key=new_gemini_key)
                model_router.start_refresh()
            except Exception:
                pass
        self.saved.emit(user, self._sel_color or DEFAULT_UI_COLOR,
                         self._sel_voice, self._jarvis_on)
        self.wake_settings_changed.emit()
        self.hide()

    def _update_wake_sensitivity_label(self, value: int):
        self._wake_sensitivity_value.setText(f"{value * 10}%")


@_motion_overlay
class PermissionsOverlay(QWidget):
    """Controls process-local file-read grants and the confirmation-gated access switch."""

    def __init__(self, broker, parent=None):
        super().__init__(parent)
        self._broker = broker
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(420)
        self.setStyleSheet(f"""
            PermissionsOverlay {{
                background: rgba(4, 4, 4, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(8)
        heading = QLabel("PERMISSIONS")
        heading.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        heading.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        root.addWidget(heading)

        self._enabled = QCheckBox("Enable file & system access (confirmation required)")
        self._enabled.setChecked(bool(getattr(broker, "enabled", True)))
        self._enabled.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        self._enabled.toggled.connect(self._set_enabled)
        root.addWidget(self._enabled)

        # [AURA-FEATURE: advanced-vision]
        from memory.config_manager import get_vision_config
        vcfg = get_vision_config()
        v_hdr = QLabel("VISION PERMISSIONS")
        v_hdr.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        v_hdr.setStyleSheet(f"color: {C.PRI}; background: transparent; margin-top: 6px;")
        root.addWidget(v_hdr)

        self._v_cam = QCheckBox("Camera vision (on-demand only)")
        self._v_cam.setChecked(bool(vcfg.get("camera_enabled", True)))
        self._v_scr = QCheckBox("Screen capture (on-demand only)")
        self._v_scr.setChecked(bool(vcfg.get("screen_enabled", True)))
        self._v_fil = QCheckBox("File / image / PDF analysis")
        self._v_fil.setChecked(bool(vcfg.get("file_enabled", True)))
        self._v_cloud = QCheckBox("Allow Cloud Vision (send RAM screenshots to Gemini API)")
        self._v_cloud.setChecked(bool(vcfg.get("cloud_vision_enabled", True)))
        self._v_cloud.setToolTip(
            "Screenshots stay in RAM locally and are not saved to disk. "
            "When enabled, compressed frames are sent to Google's Gemini API using your API key."
        )
        self._v_cu = QCheckBox("Autonomous Vision Computer Use")
        self._v_cu.setChecked(bool(vcfg.get("computer_use_enabled", True)))
        self._v_ask = QCheckBox("Ask every time before capturing (safest)")
        self._v_ask.setChecked(bool(vcfg.get("ask_every_time", True)))
        self._v_rem = QCheckBox("Remember permission for this session")
        self._v_rem.setChecked(bool(vcfg.get("remember_for_session", False)))

        for chk in (self._v_cam, self._v_scr, self._v_fil, self._v_cloud, self._v_cu, self._v_ask, self._v_rem):
            chk.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
            root.addWidget(chk)

        v_note = QLabel(
            "Privacy: screenshots stay in RAM during normal use (no disk saving). "
            "Cloud Vision transmits frames to Google Gemini under your API key."
        )
        v_note.setWordWrap(True)
        v_note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; font-size: 9px;")
        root.addWidget(v_note)

        self._v_cam.toggled.connect(lambda _v: self._save_vision_prefs())
        self._v_scr.toggled.connect(lambda _v: self._save_vision_prefs())
        self._v_fil.toggled.connect(lambda _v: self._save_vision_prefs())
        self._v_cloud.toggled.connect(lambda _v: self._save_vision_prefs())
        self._v_cu.toggled.connect(lambda _v: self._save_vision_prefs())
        self._v_ask.toggled.connect(self._on_vision_ask_toggled)
        self._v_rem.toggled.connect(self._on_vision_remember_toggled)

        grants_label = QLabel("Active read-folder grants (this session only)")
        grants_label.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        root.addWidget(grants_label)
        self._grants = QComboBox()
        self._grants.setStyleSheet(
            f"QComboBox {{ background: {C.PANEL2}; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; padding: 4px; }}"
        )
        root.addWidget(self._grants)
        row = QHBoxLayout()
        revoke = QPushButton("REVOKE SELECTED")
        revoke.clicked.connect(self._revoke_selected)
        row.addWidget(revoke)
        audit = QPushButton("OPEN AUDIT LOG")
        audit.clicked.connect(self._open_audit)
        row.addWidget(audit)
        root.addLayout(row)
        close = QPushButton("CLOSE")
        close.clicked.connect(self.hide)
        root.addWidget(close)
        for button in (revoke, audit, close):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.BORDER}; border-radius: 0px; padding: 6px; }}
                QPushButton:hover {{ border-color: {C.PRI}; }}
            """)
        self._refresh_grants()
        self.adjustSize()

    def _set_enabled(self, enabled: bool):
        self._broker.enabled = bool(enabled)

    def _on_vision_ask_toggled(self, checked: bool):
        if checked and self._v_rem.isChecked():
            self._v_rem.blockSignals(True)
            self._v_rem.setChecked(False)
            self._v_rem.blockSignals(False)
        self._save_vision_prefs()

    def _on_vision_remember_toggled(self, checked: bool):
        if checked and self._v_ask.isChecked():
            self._v_ask.blockSignals(True)
            self._v_ask.setChecked(False)
            self._v_ask.blockSignals(False)
        self._save_vision_prefs()

    def _save_vision_prefs(self):
        from memory.config_manager import save_vision_config
        save_vision_config({
            "camera_enabled": self._v_cam.isChecked(),
            "screen_enabled": self._v_scr.isChecked(),
            "file_enabled": self._v_fil.isChecked(),
            "cloud_vision_enabled": self._v_cloud.isChecked(),
            "computer_use_enabled": self._v_cu.isChecked(),
            "ask_every_time": self._v_ask.isChecked(),
            "remember_for_session": self._v_rem.isChecked(),
        })
        try:
            from core.vision.service import get_vision_service
            get_vision_service().permissions.clear_session_grants()
        except Exception:
            pass

    def _refresh_grants(self):
        self._grants.clear()
        for folder in self._broker.session_read_folders():
            self._grants.addItem(folder, folder)
        self._grants.setEnabled(self._grants.count() > 0)

    def _revoke_selected(self):
        folder = self._grants.currentData()
        if folder:
            self._broker.revoke_session_read(folder)
            self._refresh_grants()

    def _open_audit(self):
        audit_path = self._broker.audit_path
        if not audit_path.is_file():
            QMessageBox.information(self, "Permission audit", "The audit log has no entries yet.")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(audit_path))):
            QMessageBox.warning(self, "Permission audit", "Windows could not open the audit log.")


@_motion_overlay
class PluginManagerOverlay(QWidget):
    """Floating overlay — lists discovered plugins with per-plugin ON/OFF toggles."""

    _OW = 420

    def __init__(self, plugins: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginManagerOverlay {{
                background: rgba(4, 4, 4, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🧩  PLUGIN MANAGER")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        if not plugins:
            empty = QLabel("No plugins found in /plugins.")
            empty.setFont(QFont("Courier New", 8))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(empty)

        for p in plugins:
            lay.addLayout(self._build_row(p))

        lay.addSpacing(4)
        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(30)
        close_btn.setFont(QFont("Courier New", 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        lay.addWidget(close_btn)
        self.adjustSize()

    def _build_row(self, p: dict) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(6)

        label_text = p["name"] if p["valid"] else f"{p['name']}  (⚠ {p['file']})"
        lbl = QLabel(label_text)
        lbl.setFont(QFont("Courier New", 8))
        lbl.setStyleSheet(f"color: {C.TEXT if p['valid'] else C.TEXT_DIM}; background: transparent;")
        lbl.setToolTip(p["description"] if p["valid"] else p["error"])
        lbl.setWordWrap(False)
        row.addWidget(lbl, stretch=1)

        btn = QPushButton()
        btn.setFixedSize(72, 24)
        btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        if not p["valid"]:
            btn.setText("BROKEN")
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                }}
            """)
        else:
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._style_toggle(btn, p["enabled"])
            btn.clicked.connect(lambda _, name=p["name"], b=btn: self._toggle(name, b))
        row.addWidget(btn)
        return row

    def _style_toggle(self, btn: QPushButton, enabled: bool):
        if enabled:
            btn.setText("ON")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 0px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            btn.setText("OFF")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)

    def _toggle(self, name: str, btn: QPushButton):
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled
        new_val = not get_plugin_enabled(name)
        save_plugin_enabled(name, new_val)
        self._style_toggle(btn, new_val)


# [AURA-FEATURE: presence-awareness]
class PresenceHoloCard(_MoPanel):
    """Floating holographic card for presence awareness confirmations and catch-up."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("PresenceHoloCard")
        self.setFixedWidth(460)
        self._hud_frame = True
        self._hud_cut = 12.0
        self._hud_header_h = 34.0
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("QWidget#PresenceHoloCard { background: transparent; border: none; }")
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 14, 18, 14)
        lay.setSpacing(10)

        # Header
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)

        self._icon_lbl = QLabel("◈")
        self._icon_lbl.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        self._icon_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(self._icon_lbl)

        self._title_lbl = QLabel("AWAY MODE ACTIVE")
        self._title_lbl.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        self._title_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none; letter-spacing: 1px;")
        hdr.addWidget(self._title_lbl, 1)

        self._pill_lbl = QLabel("")
        self._pill_lbl.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        self._pill_lbl.setStyleSheet(f"""
            QLabel {{
                color: {C.PRI};
                background: rgba(255, 146, 36, 30);
                border: 1px solid {C.PRI_DIM};
                border-radius: 0px;
                padding: 2px 6px;
            }}
        """)
        hdr.addWidget(self._pill_lbl)

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM}; border: none;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        close_btn.clicked.connect(self.hide)
        hdr.addWidget(close_btn)
        lay.addLayout(hdr)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0; border-top: 1px solid rgba(255, 146, 36, 60);")
        lay.addWidget(sep)

        self._body_lbl = QLabel("")
        self._body_lbl.setFont(QFont("Courier New", 9))
        self._body_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent; border: none; line-height: 1.4;")
        self._body_lbl.setWordWrap(True)
        self._body_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._body_lbl)

        self.hide()

    def display(self, title: str, message: str, status_pill: str = "", duration_ms: int = 9000):
        self._title_lbl.setText(str(title).upper())
        self._body_lbl.setText(str(message))
        if status_pill:
            self._pill_lbl.setText(str(status_pill).upper())
            self._pill_lbl.show()
        else:
            self._pill_lbl.hide()
        self.adjustSize()
        if duration_ms > 0:
            self._timer.start(duration_ms)
        else:
            self._timer.stop()
        self.show()
        self.raise_()


# [AURA-FEATURE: cinematic-opening]
class CinematicOpeningOverlay(QWidget):
    """
    Futuristic arc-reactor boot animation running at 60 FPS.
    - Pure QPainter, 0 GPU requirements, lightweight vector math.
    - Renders concentric rotating rings with tick marks, sweeping radar scan line,
      expanding golden data-sphere with orbiting particles, glowing title reveal.
    - Interactive: skippable immediately by clicking or pressing any key.
    - Respects reduce_motion setting: completes in 150ms if motion is reduced.
    - Never blocks audio threads or background processing.
    """

    finished = pyqtSignal()

    def __init__(self, parent=None, reduce_motion: bool = False):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._reduce_motion = bool(reduce_motion)
        self._duration = 0.15 if self._reduce_motion else 2.4
        self._start_time = 0.0
        self._elapsed = 0.0
        self._on_finish_cb: Any = None
        self._particles = [
            {
                "r": random.uniform(30, 220),
                "speed": random.uniform(0.5, 2.5) * random.choice([1, -1]),
                "angle": random.uniform(0, 360),
                "size": random.uniform(1.5, 3.5),
                "alpha": random.uniform(0.4, 0.95),
            }
            for _ in range(32)
        ]
        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS
        self._timer.timeout.connect(self._step)
        self.hide()

    def play(self, on_finish: Any = None) -> None:
        p = self.parentWidget()
        if p is not None:
            active_dialog = getattr(p, "_overlay", None) or getattr(p, "_customize_overlay", None)
            if active_dialog and active_dialog.isVisible():
                if on_finish:
                    try:
                        on_finish()
                    except Exception:
                        pass
                return
            self.setGeometry(0, 0, p.width(), p.height())
        self._on_finish_cb = on_finish
        self._start_time = time.monotonic()
        self._elapsed = 0.0
        self.show()
        self.raise_()
        self.setFocus()
        self._timer.start()

    def _step(self) -> None:
        now = time.monotonic()
        self._elapsed = now - self._start_time
        if self._elapsed >= self._duration:
            self._finish()
            return
        self.update()

    def _finish(self) -> None:
        self._timer.stop()
        self.hide()
        p = self.parentWidget()
        if p is not None:
            p.update(self.geometry())
            for attr in ("_overlay", "_customize_overlay", "_remote_overlay", "_presence_card"):
                w = getattr(p, attr, None)
                if w and w.isVisible():
                    w.raise_()
        self.finished.emit()
        if self._on_finish_cb:
            cb = self._on_finish_cb
            self._on_finish_cb = None
            try:
                cb()
            except Exception as exc:
                _LOG.warning("CinematicOpening on_finish error: %s", exc)

    def mousePressEvent(self, event) -> None:
        self._finish()

    def keyPressEvent(self, event) -> None:
        self._finish()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        cx = w / 2.0
        cy = h / 2.0

        progress = min(1.0, max(0.0, self._elapsed / max(0.01, self._duration)))

        if self._reduce_motion:
            fade_out = max(0.0, 1.0 - progress)
            p.fillRect(0, 0, int(w), int(h), QColor(0, 0, 0, int(220 * fade_out)))
            p.setPen(QColor(255, 246, 236, int(255 * fade_out)))
            p.setFont(QFont("Courier New", 26, QFont.Weight.Bold))
            p.drawText(int(cx - 300), int(cy - 20), 600, 40, Qt.AlignmentFlag.AlignCenter, "A . U . R . A .   v 2")
            p.end()
            return

        fade_out = 1.0 if progress <= 0.85 else max(0.0, 1.0 - (progress - 0.85) / 0.15)

        # Scrim background
        p.fillRect(0, 0, int(w), int(h), QColor(0, 0, 0, int(240 * fade_out)))

        # Radial background atmospheric glow
        bg_rad = QRadialGradient(cx, cy, 380)
        bg_rad.setColorAt(0.0, QColor(255, 146, 36, int(35 * fade_out)))
        bg_rad.setColorAt(0.6, QColor(20, 10, 0, int(200 * fade_out)))
        bg_rad.setColorAt(1.0, QColor(0, 0, 0, int(245 * fade_out)))
        p.fillRect(0, 0, int(w), int(h), bg_rad)

        # Outer ring with HUD tick marks
        r_outer = 260.0
        p.setPen(QPen(QColor(C.PRI_DIM), 1.0, Qt.PenStyle.DashLine))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(int(cx - r_outer), int(cy - r_outer), int(r_outer * 2), int(r_outer * 2))

        rot = (self._elapsed * 25.0) % 360.0
        p.setPen(QPen(QColor(C.PRI), 1.0))
        for deg in range(0, 360, 15):
            rad = math.radians(deg + rot)
            x1 = cx + (r_outer - 6) * math.cos(rad)
            y1 = cy + (r_outer - 6) * math.sin(rad)
            x2 = cx + (r_outer + 2) * math.cos(rad)
            y2 = cy + (r_outer + 2) * math.sin(rad)
            p.drawLine(int(x1), int(y1), int(x2), int(y2))

        # Mid ring with cardinal brackets
        r_mid = 180.0
        rot_mid = -(self._elapsed * 45.0) % 360.0
        p.setPen(QPen(QColor(C.PRI), 1.5))
        for deg in [0, 90, 180, 270]:
            p.drawArc(
                int(cx - r_mid), int(cy - r_mid), int(r_mid * 2), int(r_mid * 2),
                int((deg + rot_mid - 20) * 16), int(40 * 16)
            )

        # Sweeping radar scan line
        scan_angle = (self._elapsed * 220.0) % 360.0
        s_rad = math.radians(scan_angle)
        sx = cx + r_outer * math.cos(s_rad)
        sy = cy + r_outer * math.sin(s_rad)
        p.setPen(QPen(QColor(255, 200, 100, int(220 * fade_out)), 1.5))
        p.drawLine(int(cx), int(cy), int(sx), int(sy))

        # Orbiting quantum particles
        for part in self._particles:
            a = math.radians((part["angle"] + self._elapsed * part["speed"] * 40.0) % 360.0)
            d = part["r"] * (0.3 + 0.7 * min(1.0, progress * 2.0))
            px = cx + d * math.cos(a)
            py = cy + d * math.sin(a)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 146, 36, int(part["alpha"] * 255 * fade_out)))
            p.drawEllipse(int(px - part["size"] / 2), int(py - part["size"] / 2), int(part["size"]), int(part["size"]))

        # Core glowing arc-reactor orb
        pulse = math.sin(self._elapsed * 8.0) * 4.0
        core_r = 55.0 + pulse
        core_grad = QRadialGradient(cx, cy, core_r)
        core_grad.setColorAt(0.0, QColor(255, 255, 255, int(240 * fade_out)))
        core_grad.setColorAt(0.4, QColor(255, 160, 50, int(180 * fade_out)))
        core_grad.setColorAt(1.0, QColor(255, 100, 0, 0))
        p.setBrush(core_grad)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(int(cx - core_r), int(cy - core_r), int(core_r * 2), int(core_r * 2))

        # Title reveal
        if progress >= 0.25:
            t_alpha = min(1.0, (progress - 0.25) / 0.25) * fade_out
            p.setPen(QColor(255, 246, 236, int(255 * t_alpha)))
            p.setFont(QFont("Courier New", 26, QFont.Weight.Bold))
            p.drawText(int(cx - 300), int(cy - 20), 600, 40, Qt.AlignmentFlag.AlignCenter, "A . U . R . A .   v 2")

            p.setPen(QColor(255, 146, 36, int(220 * t_alpha)))
            p.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            p.drawText(int(cx - 300), int(cy + 25), 600, 20, Qt.AlignmentFlag.AlignCenter, "◈  AUTONOMOUS USER-RESPONSIVE ASSISTANT  ◈")

        # Dynamic boot status readout
        p.setPen(QColor(C.PRI))
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        if progress < 0.30:
            status_msg = "[BOOT.SEQ.1] ◈ IGNITING QUANTUM CORE..."
        elif progress < 0.60:
            status_msg = "[BOOT.SEQ.2] ◈ NEURAL SYNAPSE ENGAGED // 60 FPS HUD"
        elif progress < 0.85:
            status_msg = "[BOOT.SEQ.3] ◈ CALIBRATING DSP & AUDIO PIPELINE..."
        else:
            status_msg = "[SYS.READY] ◈ ALL SYSTEMS OPERATIONAL"
        p.drawText(int(cx - 300), int(cy + 220), 600, 20, Qt.AlignmentFlag.AlignCenter, status_msg)

        p.end()


@_motion_overlay
class _HudOverlay(QWidget):
    """Base for the floating panels placed by hand over the HUD.

    They are children of the central widget but sit in no layout, so Qt never
    invalidates the region they occupy when they hide or shrink: the HUD keeps
    painting around them and their last frame stays on screen as a ghost. Any
    overlay positioned with _centre_overlay needs this."""

    def hideEvent(self, e):
        p = self.parentWidget()
        if p is not None and not self.isWindow():
            # Repaint exactly what we were covering, before we stop covering it.
            p.update(self.geometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        p = self.parentWidget()
        if p is not None and not self.isWindow():
            p.update(self.geometry())
        super().closeEvent(e)


class ConfirmBanner(_HudOverlay):
    """The gate in front of an action that cannot be taken back.

    Nothing blocks while it is up: the assistant keeps talking, so this costs
    no latency."""

    answered = pyqtSignal(bool)
    _OW = 430

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ConfirmBanner {{
                background: rgba(8, 3, 2, 250);
                border: 1px solid {C.ACC};
                border-radius: 0px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        hdr = QLabel("⚠  CONFIRM")
        hdr.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        lay.addWidget(hdr)

        ttl = QLabel(title)
        ttl.setWordWrap(True)
        ttl.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(ttl)

        if detail:
            dtl = QLabel(detail)
            dtl.setWordWrap(True)
            dtl.setFont(QFont("Courier New", 8))
            dtl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            lay.addWidget(dtl)

        row = QHBoxLayout(); row.setSpacing(8)

        yes = QPushButton("▸  CONFIRM")
        yes.setFixedHeight(32)
        yes.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        yes.setCursor(Qt.CursorShape.PointingHandCursor)
        yes.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.ACC};
                border: 1px solid {C.ACC}; border-radius: 0px; }}
            QPushButton:hover {{ background: rgba(255,107,0,40); }}
        """)
        yes.clicked.connect(lambda: self.answered.emit(True))
        row.addWidget(yes)

        no = QPushButton("CANCEL")
        no.setFixedHeight(32)
        no.setFont(QFont("Courier New", 9))
        no.setCursor(Qt.CursorShape.PointingHandCursor)
        no.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(no)
        lay.addLayout(row)

        # Default focus on CANCEL: if someone hits Enter without reading, the
        # safe answer wins.
        no.setDefault(True)
        no.setFocus()


class AudioDeviceOverlay(_HudOverlay):
    """Choose which microphone AURA listens to and which speakers it uses."""

    picked = pyqtSignal()      # emitted after Apply, when something changed
    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)
        from core.audio_devices import list_devices, DEFAULT_LABEL
        from memory.config_manager import get_input_device, get_output_device

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AudioDeviceOverlay {{
                background: rgba(4, 4, 4, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🎧  AUDIO DEVICES")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        _combo_css = (
            f"QComboBox {{ background: {C.PANEL2}; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: {C.PANEL2}; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )

        def _row(label: str, kind: str, current: str) -> QComboBox:
            cap = QLabel(label)
            cap.setFont(QFont("Courier New", 8))
            cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(cap)

            box = QComboBox()
            box.setFont(QFont("Courier New", 9))
            box.setFixedHeight(30)
            box.setStyleSheet(_combo_css)
            # The list is served from a cache warmed on a background thread at
            # startup, so opening this panel never blocks the Qt thread on the
            # host audio API.
            box.addItem(DEFAULT_LABEL, "")
            for name in list_devices(kind):
                box.addItem(name, name)
            idx = box.findData(current) if current else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if current and idx < 0:
                # Saved device is not plugged in right now. Show it rather than
                # silently resetting the user's choice to default.
                box.addItem(f"{current}  (not connected)", current)
                box.setCurrentIndex(box.count() - 1)
            lay.addWidget(box)
            return box

        self._in_box  = _row("MICROPHONE — what AURA hears you with",
                             "input", get_input_device())
        lay.addSpacing(4)
        self._out_box = _row("SPEAKERS — what AURA talks through",
                             "output", get_output_device())

        note = QLabel("Applying reconnects the session. Your conversation is kept.")
        note.setWordWrap(True)
        note.setFont(QFont("Courier New", 7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 0px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(QFont("Courier New", 9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _apply(self):
        from memory.config_manager import (
            get_input_device, get_output_device,
            save_input_device, save_output_device,
        )
        new_in  = self._in_box.currentData()  or ""
        new_out = self._out_box.currentData() or ""
        changed = (new_in != get_input_device()) or (new_out != get_output_device())
        save_input_device(new_in)
        save_output_device(new_out)
        self.hide()
        # Only rebuild the session if something actually moved — a no-op Apply
        # should not cost a reconnect.
        if changed:
            self.picked.emit()


class _HudComboBox(QComboBox):
    """QComboBox with a crisp anti-aliased HUD chevron instead of CSS border hacks."""

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = self.width() - 9.5
        cy = self.height() / 2.0
        tri = QPolygonF([
            QPointF(cx - 3.5, cy - 1.8),
            QPointF(cx + 3.5, cy - 1.8),
            QPointF(cx, cy + 2.4),
        ])
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(qcol(C.PRI if self.underMouse() else C.PRI_DIM)))
        p.drawPolygon(tri)
        p.end()


class RoomWatchSettingsOverlay(_HudOverlay):
    """Floating Room Watch popup to select the active camera and microphone."""

    applied = pyqtSignal(bool, bool)   # (camera_changed, mic_changed)
    _mics_loaded = pyqtSignal(list)
    _OW = 356

    def __init__(self, parent=None, *, floating: bool = False):
        if floating:
            super().__init__(parent)
            self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        else:
            super().__init__(parent)
        self.setObjectName("RoomWatchSettingsOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(
            "QWidget#RoomWatchSettingsOverlay { background: transparent; border: none; }"
        )
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 4, 18, 15)
        lay.setSpacing(8)

        # Header band sitting inside the painted _paint_hud_frame header (header_h=24).
        hdr_w = QWidget()
        hdr_w.setFixedHeight(22)
        hdr_w.setStyleSheet("background: transparent; border: none;")
        hdr_row = QHBoxLayout(hdr_w)
        hdr_row.setContentsMargins(2, 1, 0, 1)
        hdr_row.setSpacing(6)

        hdr = QLabel("ROOM WATCH // SETTINGS")
        hdr.setFont(QFont("Consolas", 7, QFont.Weight.Bold))
        hdr.setStyleSheet(
            f"color: {C.PRI}; background: transparent; border: none; letter-spacing: 0.6px;"
        )
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()

        x_btn = QPushButton("✕")
        _style_angular_close_btn(x_btn, "Close")
        x_btn.setFixedSize(15, 15)
        x_btn.clicked.connect(self.hide)
        hdr_row.addWidget(x_btn)
        lay.addWidget(hdr_w)

        lay.addSpacing(4)

        self._combo_css = f"""
            QComboBox {{
                background: rgba(8, 6, 4, 210);
                color: {C.PRI};
                border: 1px solid {C.BORDER_A};
                border-radius: 0px;
                padding: 3px 22px 3px 8px;
                selection-background-color: {C.PRI_GHO};
            }}
            QComboBox:hover {{
                border-color: {C.PRI};
                background: rgba(16, 12, 6, 225);
            }}
            QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 19px;
                border-left: 1px solid {C.BORDER};
                background: transparent;
            }}
            QComboBox::down-arrow {{
                image: none;
                width: 0px;
                height: 0px;
            }}
            QComboBox QAbstractItemView {{
                background: #080604;
                color: {C.PRI};
                border: 1px solid {C.BORDER_A};
                selection-background-color: {C.PRI_GHO};
                selection-color: {C.TEXT};
                outline: 0px;
            }}
        """

        def _row_label(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            lbl.setFixedWidth(34)
            lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
            return lbl

        def _row_sep() -> QLabel:
            sep_lbl = QLabel(":")
            sep_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            sep_lbl.setFixedWidth(12)
            sep_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sep_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
            return sep_lbl

        cam_row = QHBoxLayout()
        cam_row.setContentsMargins(0, 0, 0, 0)
        cam_row.setSpacing(6)
        cam_row.addWidget(_row_label("CAM"))
        cam_row.addWidget(_row_sep())

        self._cam_box = _HudComboBox()
        self._cam_box.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._cam_box.setFixedHeight(26)
        self._cam_box.setStyleSheet(self._combo_css)
        cam_row.addWidget(self._cam_box, stretch=1)

        refresh_btn = QPushButton("↻")
        refresh_btn.setFixedSize(26, 26)
        refresh_btn.setFont(QFont("Consolas", 10, QFont.Weight.Bold))
        refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_btn.setToolTip("Refresh connected cameras")
        refresh_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(8, 6, 4, 210);
                color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER_A};
                border-radius: 0px;
                padding: 0px;
            }}
            QPushButton:hover {{
                color: {C.PRI};
                border-color: {C.PRI};
                background: {C.PRI_GHO};
            }}
        """)
        refresh_btn.clicked.connect(self.refresh_devices)
        cam_row.addWidget(refresh_btn)
        lay.addLayout(cam_row)

        mic_row = QHBoxLayout()
        mic_row.setContentsMargins(0, 0, 0, 0)
        mic_row.setSpacing(6)
        mic_row.addWidget(_row_label("MIC"))
        mic_row.addWidget(_row_sep())

        self._mic_box = _HudComboBox()
        self._mic_box.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._mic_box.setFixedHeight(26)
        self._mic_box.setStyleSheet(self._combo_css)
        mic_row.addWidget(self._mic_box, stretch=1)
        lay.addLayout(mic_row)

        self._note_lbl = QLabel(
            "CAM switches live  ·  MIC reconnects voice (history kept)"
        )
        self._note_lbl.setWordWrap(True)
        self._note_lbl.setFont(QFont("Consolas", 7))
        self._note_lbl.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        lay.addSpacing(2)
        lay.addWidget(self._note_lbl)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(8)
        ok = QPushButton("▸ APPLY")
        ok.setFixedHeight(26)
        ok.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{
                background: rgba(8, 6, 4, 210);
                color: {C.PRI};
                border: 1px solid {C.PRI_DIM};
                border-radius: 0px;
                letter-spacing: 1px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO};
                border-color: {C.PRI};
            }}
        """)
        ok.clicked.connect(self._apply)
        btn_row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(26)
        cancel.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{
                background: rgba(8, 6, 4, 210);
                color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER_A};
                border-radius: 0px;
                letter-spacing: 1px;
            }}
            QPushButton:hover {{
                color: {C.PRI};
                border-color: {C.PRI};
                background: {C.PRI_GHO};
            }}
        """)
        cancel.clicked.connect(self.hide)
        btn_row.addWidget(cancel)
        lay.addLayout(btn_row)

        alerts_row_btn = QPushButton("◈  TELEGRAM ALERTS…")
        alerts_row_btn.setFixedHeight(24)
        alerts_row_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        alerts_row_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        alerts_row_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(8, 6, 4, 210);
                color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER_A};
                border-radius: 0px;
                letter-spacing: 1px;
            }}
            QPushButton:hover {{
                color: {C.PRI};
                border-color: {C.PRI};
                background: {C.PRI_GHO};
            }}
        """)
        alerts_row_btn.clicked.connect(self._open_alerts_dialog)
        lay.addWidget(alerts_row_btn)

        self._mics_loaded.connect(self._populate_mics)
        self._saved_mic = ""
        self.refresh_devices()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        _paint_hud_frame(
            p,
            QRectF(2, 2, self.width() - 4, self.height() - 4),
            cut=11.0,
            header_h=24.0,
            ticks=True,
            fan_side="left",
        )
        p.end()

    def _populate_cameras(self) -> None:
        from core.camera import list_cameras
        from memory.config_manager import get_camera_device

        saved_idx, saved_name = get_camera_device()
        cameras = list_cameras()
        self._cam_box.clear()

        if not cameras:
            fallback_lbl = saved_name or f"Camera {saved_idx}"
            self._cam_box.addItem(f"{fallback_lbl}  (no cameras detected)", None)
            self._cam_box.setCurrentIndex(0)
            return

        selected = -1
        for cam in cameras:
            idx = int(cam["index"])
            name = str(cam["name"])
            self._cam_box.addItem(f"{name}  [#{idx}]", (idx, name))
            if saved_name and name == saved_name and idx == saved_idx:
                selected = self._cam_box.count() - 1
        if selected < 0 and saved_name:
            for i in range(self._cam_box.count()):
                data = self._cam_box.itemData(i)
                if isinstance(data, tuple) and data[1] == saved_name:
                    selected = i
                    break
        if selected < 0 and not saved_name:
            for i in range(self._cam_box.count()):
                data = self._cam_box.itemData(i)
                if isinstance(data, tuple) and data[0] == saved_idx:
                    selected = i
                    break
        if selected < 0:
            missing_lbl = saved_name or f"Camera {saved_idx}"
            self._cam_box.addItem(
                f"{missing_lbl}  (not connected)", (saved_idx, saved_name)
            )
            selected = self._cam_box.count() - 1
        self._cam_box.setCurrentIndex(max(0, selected))

    def _populate_mics(self, names: list) -> None:
        from core.audio_devices import DEFAULT_LABEL

        current = self._saved_mic
        self._mic_box.clear()
        self._mic_box.addItem(DEFAULT_LABEL, "")
        for name in names:
            self._mic_box.addItem(name, name)
        idx = self._mic_box.findData(current) if current else 0
        self._mic_box.setCurrentIndex(idx if idx >= 0 else 0)
        if current and idx < 0:
            self._mic_box.addItem(f"{current}  (not connected)", current)
            self._mic_box.setCurrentIndex(self._mic_box.count() - 1)

    def refresh_devices(self) -> None:
        from core import audio_devices
        from memory.config_manager import get_input_device

        self._saved_mic = get_input_device()
        self._populate_cameras()

        # Serve microphones from cache on the Qt thread; if the startup prefetch
        # has not finished yet, populate asynchronously so the popup never stalls.
        if getattr(audio_devices, "_cache", None) is not None:
            self._populate_mics(audio_devices.list_devices("input"))
        else:
            from core.audio_devices import DEFAULT_LABEL
            self._mic_box.clear()
            self._mic_box.addItem(DEFAULT_LABEL, "")
            if self._saved_mic:
                self._mic_box.addItem(f"{self._saved_mic}  (loading…)", self._saved_mic)
                self._mic_box.setCurrentIndex(1)

            def _load() -> None:
                try:
                    names = audio_devices.list_devices("input")
                except Exception:
                    names = []
                try:
                    self._mics_loaded.emit(names)
                except RuntimeError:
                    pass

            threading.Thread(target=_load, daemon=True, name="room-mic-list").start()

    def _open_alerts_dialog(self) -> None:
        parent_win = self.parentWidget() if self.isWindow() else self.window()
        opener = getattr(parent_win, "_open_room_watch_alerts", None)
        if callable(opener):
            opener()

    def _apply(self) -> None:
        from memory.config_manager import (
            get_camera_device, get_input_device,
            save_camera_device, save_input_device,
        )

        old_idx, old_name = get_camera_device()
        cam_data = self._cam_box.currentData()
        cam_changed = False
        if isinstance(cam_data, tuple) and len(cam_data) == 2:
            new_idx, new_name = int(cam_data[0]), str(cam_data[1] or "").strip()
            cam_changed = (new_idx != old_idx) or (new_name != old_name)
            if cam_changed:
                save_camera_device(new_idx, new_name)

        old_mic = get_input_device()
        new_mic = str(self._mic_box.currentData() or "").strip()
        mic_changed = (new_mic != old_mic)
        if mic_changed:
            save_input_device(new_mic)

        self.hide()
        if cam_changed or mic_changed:
            self.applied.emit(cam_changed, mic_changed)


class MemoryOverlay(_HudOverlay):
    """Everything AURA has stored about you, and when it learned it."""

    _OW = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            MemoryOverlay {{
                background: rgba(4, 4, 4, 248);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(5)
        self._rebuild()

    def _clear_layout(self):
        """Take every item out of the layout and detach it from the widget tree
        in this call.

        deleteLater() on its own is not enough: it queues destruction for the
        next event-loop pass, and until then the old rows are still children of
        this widget and still paint. setParent(None) removes them from the tree
        now; deleteLater() then frees them safely."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    si = sub.takeAt(0)
                    sw = si.widget()
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()
                sub.deleteLater()

    def _settle(self, before):
        """Size the panel to its content, re-centre it, and repaint what the old
        size covered."""
        self._lay.invalidate()
        self._lay.activate()
        self.updateGeometry()
        self.adjustSize()

        p = self.parentWidget()
        if p is None:
            self.update()
            return
        self.move(max(0, (p.width()  - self.width())  // 2),
                  max(0, (p.height() - self.height()) // 2))
        p.update(before.united(self.geometry()))
        self.update()

    def _rebuild(self):
        before = self.geometry()
        self._clear_layout()

        from memory.memory_manager import all_entries_for_ui

        hdr = QLabel("🧠  WHAT AURA REMEMBERS")
        hdr.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        self._lay.addWidget(sep)

        rows = all_entries_for_ui()

        cap = QLabel(f"{len(rows)} stored facts — newest first. "
                     f"Nothing here is sent anywhere; it lives locally on this machine.")
        cap.setWordWrap(True)
        cap.setFont(QFont("Courier New", 7))
        cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._lay.addWidget(cap)

        if not rows:
            empty = QLabel("Nothing stored yet.")
            empty.setFont(QFont("Courier New", 9))
            empty.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            self._lay.addWidget(empty)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(min(420, 34 * len(rows) + 10))
            scroll.setStyleSheet(
                f"QScrollArea {{ border: 1px solid {C.BORDER}; border-radius: 0px; "
                f"background: transparent; }}"
            )
            inner = QWidget()
            ilay  = QVBoxLayout(inner)
            ilay.setContentsMargins(6, 6, 6, 6)
            ilay.setSpacing(3)

            for r in rows:
                line = QHBoxLayout(); line.setSpacing(6)
                txt = QLabel(f"<b>{r['key'].replace('_', ' ')}</b> "
                             f"<span style='color:{C.TEXT_MED}'>— {r['value']}</span>")
                txt.setWordWrap(True)
                txt.setFont(QFont("Courier New", 8))
                txt.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
                line.addWidget(txt, 1)

                meta = QLabel(f"{r['category'][:4]} · {r['updated'] or '—'}")
                meta.setFont(QFont("Courier New", 7))
                meta.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                line.addWidget(meta)

                rm = QPushButton("✕")
                rm.setFixedSize(20, 20)
                rm.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setToolTip("Forget this")
                rm.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 0px; }}
                    QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
                """)
                rm.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"]: self._forget(c, k))
                line.addWidget(rm)

                holder = QWidget()
                holder.setLayout(line)
                ilay.addWidget(holder)

            ilay.addStretch()
            scroll.setWidget(inner)
            self._lay.addWidget(scroll)

        close = QPushButton("CLOSE")
        close.setFixedHeight(30)
        close.setFont(QFont("Courier New", 9))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close.clicked.connect(self.hide)
        self._lay.addWidget(close)

        self._settle(before)
        QTimer.singleShot(0, lambda g=before: self._settle(g))

    def _forget(self, category: str, key: str):
        from memory.memory_manager import forget
        forget(key, category)
        # Rebuild on the NEXT event-loop turn, not inside this click handler.
        QTimer.singleShot(0, self._rebuild)


@_motion_overlay
class PluginSettingsOverlay(QWidget):
    """Floating overlay — renders per-plugin settings forms.

    Fully generic: it iterates the settings schemas a plugin declared and
    builds a form for each. Install a plugin that declares fields and its
    section appears here; install none and this panel simply says there's
    nothing to configure.
    """

    _test_done = pyqtSignal(str, bool, str)   # namespace, ok, message
    _action_progress = pyqtSignal(str, str)
    _OW = 460

    def __init__(self, sections: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginSettingsOverlay {{
                background: rgba(4, 4, 4, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self._sections = sections or []
        self._widgets: dict[tuple, object] = {}    # (namespace, key) -> input widget
        self._types:   dict[tuple, str]    = {}     # (namespace, key) -> field type
        self._status_labels: dict[str, QLabel] = {} # namespace -> status QLabel
        self._action_buttons: dict[str, list[QPushButton]] = {}
        self._test_done.connect(self._on_test_done)
        self._action_progress.connect(self._on_action_progress)

        self._fs = (f"QLineEdit {{ background: {C.PANEL2}; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 4px 8px; }}"
                    f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(8)

        root.addWidget(self._lbl("⚙  PLUGIN SETTINGS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        root.addWidget(sep)

        if not self._sections:
            root.addWidget(self._lbl(
                "No configurable plugins are installed.\nDrop a plugin that needs "
                "settings into the plugins folder and it will show up here.",
                9, color=C.TEXT_DIM))
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setStyleSheet("QScrollArea { background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            form = QVBoxLayout(inner)
            form.setContentsMargins(0, 0, 6, 0)
            form.setSpacing(6)
            for sec in self._sections:
                self._build_section(form, sec)
            form.addStretch(1)
            scroll.setWidget(inner)
            root.addWidget(scroll, 1)

        # ── bottom buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if self._sections:
            save_btn = QPushButton("▸  SAVE")
            save_btn.setFixedHeight(34)
            save_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            save_btn.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 0px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
            """)
            save_btn.clicked.connect(self._save_all)
            btn_row.addWidget(save_btn)

        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(34)
        close_btn.setFont(QFont("Courier New", 9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _lbl(self, txt, fs=9, bold=False, color=C.PRI,
             align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt); w.setAlignment(align); w.setWordWrap(True)
        w.setFont(QFont("Courier New", fs,
                        QFont.Weight.Bold if bold else QFont.Weight.Normal))
        w.setStyleSheet(f"color: {color}; background: transparent;")
        return w

    def _build_section(self, form: QVBoxLayout, sec: dict):
        ns     = sec.get("namespace") or sec.get("plugin") or "plugin"
        title  = sec.get("title") or ns
        fields = sec.get("fields") or []
        values = sec.get("values") or {}

        form.addSpacing(4)
        form.addWidget(self._lbl(title, 10, True, C.PRI))

        for field in fields:
            if not isinstance(field, dict) or not field.get("key"):
                continue
            key   = field["key"]
            ftype = (field.get("type") or "text").lower()
            label = field.get("label") or key
            default = field.get("default")
            stored  = values.get(key, default)

            form.addWidget(self._lbl(label.upper(), 8, color=C.TEXT_DIM))

            if ftype == "choice":
                w = QComboBox()
                w.addItems([str(o) for o in field.get("options", [])])
                w.setFont(QFont("Courier New", 9))
                w.setFixedHeight(30)
                w.setStyleSheet(
                    f"QComboBox {{ background: {C.PANEL2}; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 2px 8px; }}"
                    f"QComboBox QAbstractItemView {{ background: {C.PANEL2}; color: {C.TEXT}; "
                    f"selection-background-color: {C.PRI_GHO}; }}")
                if stored is not None:
                    w.setCurrentText(str(stored))
            elif ftype == "toggle":
                w = QPushButton()
                w.setCheckable(True)
                w.setChecked(bool(stored))
                w.setFixedHeight(28)
                w.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                w.setCursor(Qt.CursorShape.PointingHandCursor)
                self._style_toggle(w)
                w.toggled.connect(lambda _=False, b=w: self._style_toggle(b))
            elif ftype == "readonly":
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(QFont("Courier New", 9))
                w.setFixedHeight(28)
                w.setReadOnly(True)
                w.setStyleSheet(self._fs)
            else:  # text / password
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(QFont("Courier New", 10))
                w.setFixedHeight(30)
                w.setStyleSheet(self._fs)
                if field.get("placeholder"):
                    w.setPlaceholderText(str(field["placeholder"]))
                if ftype == "password":
                    w.setEchoMode(QLineEdit.EchoMode.Password)

            self._widgets[(ns, key)] = w
            self._types[(ns, key)]   = ftype
            form.addWidget(w)

        # optional test/connect action button + status line
        actions = sec.get("actions")
        if not isinstance(actions, list):
            actions = []
        action = sec.get("action")
        if isinstance(action, dict) and callable(action.get("run")):
            actions = [*actions, action]
        if actions:
            form.addSpacing(2)
            for index, item in enumerate(actions):
                if not isinstance(item, dict) or not callable(item.get("run")):
                    continue
                ab = QPushButton(str(item.get("label") or "ACTION"))
                ab.setFixedHeight(30)
                ab.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
                ab.setCursor(Qt.CursorShape.PointingHandCursor)
                ab.setStyleSheet(f"""
                    QPushButton {{ background: #1f0e00; color: {C.PRI};
                        border: 1px solid {C.PRI_DIM}; border-radius: 0px; }}
                    QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
                """)
                ab.clicked.connect(
                    lambda _=False, n=ns, i=index: self._run_action(n, i)
                )
                form.addWidget(ab)
                self._action_buttons.setdefault(ns, []).append(ab)

        status = self._lbl("", 8, color=C.TEXT_DIM)
        self._status_labels[ns] = status
        form.addWidget(status)

        line = QFrame(); line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {C.BORDER}; margin: 4px 0;")
        form.addWidget(line)

    def _style_toggle(self, btn: QPushButton):
        on = btn.isChecked()
        btn.setText("ON" if on else "OFF")
        if on:
            btn.setStyleSheet(f"QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI}; "
                              f"border: 1px solid {C.PRI}; border-radius: 0px; }}")
        else:
            btn.setStyleSheet(f"QPushButton {{ background: transparent; color: {C.TEXT_MED}; "
                              f"border: 1px solid {C.BORDER}; border-radius: 0px; }}")

    # ── data ──────────────────────────────────────────────────────────────────
    def _gather(self, ns: str) -> dict:
        out = {}
        for (n, key), w in self._widgets.items():
            if n != ns:
                continue
            t = self._types.get((n, key), "text")
            if t == "choice":
                out[key] = w.currentText()
            elif t == "toggle":
                out[key] = w.isChecked()
            else:
                out[key] = w.text().strip()
        return out

    def _save_ns(self, ns: str):
        values = self._gather(ns)
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        save_fn = (sec or {}).get("save")
        if callable(save_fn):
            save_fn(values)
        else:
            from memory.config_manager import save_plugin_config
            save_plugin_config(ns, values)

    def _save_all(self):
        for sec in self._sections:
            ns = sec.get("namespace") or sec.get("plugin")
            if ns:
                lbl = self._status_labels.get(ns)
                try:
                    self._save_ns(ns)
                    if lbl:
                        lbl.setText("Saved ✓")
                        lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
                except Exception as e:
                    if lbl:
                        lbl.setText(f"Could not save settings: {e}")
                        lbl.setStyleSheet("color: #ff6b6b; background: transparent;")

    def _run_action(self, ns: str, action_index: int = 0):
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        if not sec:
            return
        actions = sec.get("actions")
        if not isinstance(actions, list):
            actions = []
        legacy_action = sec.get("action")
        if isinstance(legacy_action, dict) and callable(legacy_action.get("run")):
            actions = [*actions, legacy_action]
        action = actions[action_index] if 0 <= action_index < len(actions) else None
        run_fn = (action or {}).get("run")
        if not callable(run_fn):
            return
        try:
            self._save_ns(ns)
            values = self._gather(ns)
        except Exception as e:
            self._on_test_done(ns, False, f"Could not save settings: {e}")
            return
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText("Working…")
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        for button in self._action_buttons.get(ns, []):
            button.setEnabled(False)

        def worker():
            try:
                import inspect
                if "progress" in inspect.signature(run_fn).parameters:
                    res = run_fn(
                        values,
                        progress=lambda message: self._action_progress.emit(ns, str(message)),
                    )
                else:
                    res = run_fn(values)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = bool(res), str(res)
            except Exception as e:
                ok, msg = False, str(e)
            self._test_done.emit(ns, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ns: str, ok: bool, msg: str):
        for button in self._action_buttons.get(ns, []):
            button.setEnabled(True)
        lbl = self._status_labels.get(ns)
        if not lbl:
            return
        lbl.setText(msg)
        color = C.PRI if ok else "#ff6b6b"
        lbl.setStyleSheet(f"color: {color}; background: transparent;")

    def _on_action_progress(self, ns: str, message: str):
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText(message)
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")


@_motion_overlay
class ClipboardPanel(QWidget):
    """Floating panel shown when text is copied — offers quick AURA actions."""

    action_requested = pyqtSignal(str)
    _W, _H = 326, 112

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ClipboardPanel {{
                background: rgba(4, 4, 4, 248);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self.setFixedWidth(self._W)
        self._clip_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 7)
        lay.setSpacing(4)

        hdr = QHBoxLayout(); hdr.setSpacing(4)
        icon_lbl = QLabel("◈  CLIPBOARD DETECTED")
        icon_lbl.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        icon_lbl.setStyleSheet(f"color: {C.ACC2}; background: transparent;")
        hdr.addWidget(icon_lbl); hdr.addStretch()
        x_btn = QPushButton("✕")
        x_btn.setFixedSize(16, 16)
        x_btn.setFont(QFont("Courier New", 8))
        x_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        x_btn.clicked.connect(self.hide)
        hdr.addWidget(x_btn)
        lay.addLayout(hdr)

        self._preview = QLabel()
        self._preview.setFont(QFont("Courier New", 8))
        self._preview.setStyleSheet(f"""
            color: {C.TEXT}; background: {C.PANEL2};
            border: 1px solid {C.BORDER}; border-radius: 0px; padding: 4px 6px;
        """)
        self._preview.setWordWrap(False)
        self._preview.setFixedHeight(28)
        lay.addWidget(self._preview)

        btn_row = QHBoxLayout(); btn_row.setSpacing(4)
        _bs = (f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; "
               f"border: 1px solid {C.BORDER}; border-radius: 0px; }}"
               f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}")
        for label, cmd_fmt in [
            ("TRANSLATE", "Translate this text to English: {text}"),
            ("SUMMARISE", "Summarise this: {text}"),
            ("EXPLAIN",   "Explain this: {text}"),
            ("FIX",       "Fix grammar and spelling: {text}"),
        ]:
            b = QPushButton(label)
            b.setFixedHeight(22)
            b.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_bs)
            b.clicked.connect(lambda _, c=cmd_fmt: self._trigger(c))
            btn_row.addWidget(b)
        lay.addLayout(btn_row)

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self.hide)
        self.hide()

    def _trigger(self, cmd_fmt: str):
        if self._clip_text:
            self.action_requested.emit(cmd_fmt.format(text=self._clip_text[:800]))
        self.hide()

    def show_clipboard(self, text: str):
        self._clip_text = text
        preview = text[:58].replace('\n', ' ')
        if len(text) > 58:
            preview += "…"
        self._preview.setText(f'"{preview}"')
        self.show(); self.raise_()
        self._dismiss_timer.start(8000)


# ── Weather widget (Open-Meteo) ──────────────────────────────────────────────
# Location comes from the machine's public IP (no API key, no GPS, no extra
# dependency — stdlib urllib only). Several providers are tried in turn so one
# being down or rate-limited never leaves the widget blank. The forecast itself
# comes from the Open-Meteo API, requested explicitly in °C and km/h.
_WEATHER_GEO_URLS = (
    "https://ipwho.is/",
    "https://ipapi.co/json/",
    "http://ip-api.com/json/",
)
_WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude={lat:.4f}&longitude={lon:.4f}"
    "&current=temperature_2m,wind_speed_10m"
    "&temperature_unit=celsius&wind_speed_unit=kmh&timezone=auto"
)


_WEATHER_SSL_CTXS: list | None = None


def _weather_ssl_contexts() -> list:
    """Verified TLS contexts to try, in order.

    A stale OS certificate store (common on older Windows installs) makes
    modern sites fail with "certificate has expired", so the bundled
    ``certifi`` CA list is tried alongside the system store. Verification is
    never disabled unless AURA_WEATHER_INSECURE_SSL=1 is set explicitly.
    """
    global _WEATHER_SSL_CTXS
    if _WEATHER_SSL_CTXS is not None:
        return _WEATHER_SSL_CTXS
    import ssl
    ctxs: list = []
    try:
        import certifi
        ctxs.append(ssl.create_default_context(cafile=certifi.where()))
    except Exception as e:
        print(f"[Weather] certifi unavailable ({e}); using system certificates only")
    ctxs.append(ssl.create_default_context())   # system store (corporate CAs etc.)
    if os.environ.get("AURA_WEATHER_INSECURE_SSL") == "1":
        unverified = ssl.create_default_context()
        unverified.check_hostname = False
        unverified.verify_mode = ssl.CERT_NONE
        ctxs.append(unverified)
    _WEATHER_SSL_CTXS = ctxs
    return ctxs


def _weather_http_json(url: str, timeout: float = 8.0) -> dict:
    import ssl
    import urllib.error
    import urllib.request
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (AURA weather widget)"})
    ctxs = _weather_ssl_contexts()
    last_err: Exception | None = None
    data = None
    for i, ctx in enumerate(list(ctxs)):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.URLError as e:
            if not isinstance(e.reason, ssl.SSLError):
                raise                       # network down, DNS, HTTP error, ...
            last_err = e                    # certificate problem: try next context
            continue
        except ssl.SSLError as e:
            last_err = e
            continue
        if i:                               # remember the context that worked
            ctxs.insert(0, ctxs.pop(i))
        break
    else:
        raise last_err if last_err else RuntimeError("no TLS context available")
    if not isinstance(data, dict):
        raise ValueError("unexpected response")
    return data


def _weather_locate() -> dict | None:
    """Best-effort location of this machine → {lat, lon, city, country} or None."""
    for url in _WEATHER_GEO_URLS:
        try:
            d = _weather_http_json(url, timeout=6.0)
            if d.get("success") is False or d.get("error") or d.get("status") == "fail":
                continue
            lat = d.get("latitude", d.get("lat"))
            lon = d.get("longitude", d.get("lon"))
            lat, lon = float(lat), float(lon)
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                continue
            city = str(d.get("city") or d.get("region") or "").strip()
            country = str(d.get("country_name") or d.get("country") or "").strip()
            return {"lat": lat, "lon": lon, "city": city, "country": country}
        except Exception as e:
            print(f"[Weather] Location lookup failed ({url}): {e}")
    return None


def _weather_fetch(lat: float, lon: float) -> tuple[float, float]:
    """Open-Meteo current conditions → (temperature °C, wind speed km/h)."""
    d = _weather_http_json(_WEATHER_URL.format(lat=lat, lon=lon), timeout=10.0)
    cur = d.get("current") or {}
    return float(cur["temperature_2m"]), float(cur["wind_speed_10m"])


class WeatherWidget(_HudOverlay):
    """Small floating weather pop-up: temperature (°C) and wind speed (km/h)
    for wherever the user is. Draggable by its header, closable with the ✕
    (F9 brings it back). Spawns in the top-left corner of the AURA window.

    All network work runs on a worker thread; results come back to the Qt
    thread through a signal, so the UI never blocks."""

    _W          = 244
    _MARGIN     = 16                # gap from the left edge (aligned with the title)
    _TOP        = 38 + 54 + 12      # below the title bar and the big A.U.R.A header
    _REFRESH_MS = 10 * 60 * 1000    # auto-refresh while visible

    _result_sig = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("WeatherWidget")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet("QWidget#WeatherWidget { background: transparent; border: none; }")
        self.setFixedWidth(self._W)
        self.user_moved = False         # True once the user has dragged it
        self.on_close   = None          # optional callable
        self.on_move    = None          # optional geometry observer
        self._loc       = None          # cached {lat, lon, city, country}
        self._busy      = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(11, 8, 11, 11)
        lay.setSpacing(5)

        # ── header: drag handle + refresh + close ───────────────────────────
        hdr_w = _DragHeader(self)
        hdr = QHBoxLayout(hdr_w)
        hdr.setContentsMargins(0, 0, 0, 2)
        hdr.setSpacing(6)

        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(dot)

        title = QLabel("WEATHER")
        title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(title)
        hdr.addStretch()

        def _hdr_btn(text: str, tip: str, hover: str) -> QPushButton:
            b = QPushButton(text)
            b.setFixedSize(18, 18)
            b.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
            b.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px; padding: 0px; }}
                QPushButton:hover {{ color: {hover}; border-color: {hover}; }}
            """)
            return b

        refresh_btn = _hdr_btn("↻", "Refresh (re-detect location)", C.PRI)
        refresh_btn.clicked.connect(lambda _=False: self._refresh(redetect=True))
        hdr.addWidget(refresh_btn)

        close_btn = QPushButton("✕")
        _style_angular_close_btn(close_btn, "Close weather  [F9 to reopen]")
        close_btn.clicked.connect(self._close_clicked)
        hdr.addWidget(close_btn)
        lay.addWidget(hdr_w)

        # ── body ────────────────────────────────────────────────────────────
        self._loc_lbl = QLabel("LOCATING…")
        self._loc_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._loc_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        lay.addWidget(self._loc_lbl)

        self._temp_lbl = QLabel("-- °C")
        self._temp_lbl.setFont(QFont("Courier New", 24, QFont.Weight.Bold))
        self._temp_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(self._temp_lbl)

        self._wind_lbl = QLabel("WIND  -- km/h")
        self._wind_lbl.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._wind_lbl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(self._wind_lbl)

        self._status_lbl = QLabel("")
        self._status_lbl.setFont(QFont("Courier New", 7))
        self._status_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addWidget(self._status_lbl)

        self._timer = QTimer(self)
        self._timer.timeout.connect(lambda: self._refresh(redetect=False))
        self._result_sig.connect(self._on_result)

        self.adjustSize()
        self.place_default()
        self.hide()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        _paint_hud_frame(p, QRectF(self.rect()), cut=10.0, header_h=28.0, fan_side="left")
        p.end()

    # ── placement ────────────────────────────────────────────────────────────
    def place_default(self) -> None:
        self.user_moved = False
        self.move(self._MARGIN, self._TOP)

    def move_clamped(self, pt) -> None:
        """Called by _DragHeader while dragging: keep the box inside the window."""
        p = self.parentWidget()
        if p is None:
            self.move(pt)
            return
        x = max(0, min(pt.x(), max(0, p.width()  - self.width())))
        y = max(0, min(pt.y(), max(0, p.height() - self.height())))
        self.move(x, y)
        if callable(self.on_move):
            self.on_move()

    def reposition(self) -> None:
        """After a window resize: stay put if dragged (but clamped), else top-left."""
        if self.user_moved:
            self.move_clamped(self.pos())
        else:
            self.move(self._MARGIN, self._TOP)

    def open_widget(self) -> None:
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()

    # ── visibility ───────────────────────────────────────────────────────────
    def _close_clicked(self) -> None:
        cb = self.on_close
        if callable(cb):
            cb()
        self.hide()

    def showEvent(self, e):
        super().showEvent(e)
        self._refresh(redetect=False)
        self._timer.start(self._REFRESH_MS)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    # ── data ─────────────────────────────────────────────────────────────────
    def _refresh(self, redetect: bool = False) -> None:
        if self._busy:
            return
        self._busy = True
        self._status_lbl.setText("UPDATING…")
        self._status_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        cached = None if redetect else self._loc
        threading.Thread(target=self._worker, args=(cached,),
                         daemon=True, name="weather").start()

    def _worker(self, cached) -> None:
        try:
            loc = cached or _weather_locate()
            if not loc:
                raise RuntimeError("could not detect your location")
            temp, wind = _weather_fetch(loc["lat"], loc["lon"])
            res = {"ok": True, "loc": loc, "temp": temp, "wind": wind}
        except Exception as e:
            print(f"[Weather] Update failed: {e}")
            res = {"ok": False, "err": str(e)}
        try:
            self._result_sig.emit(res)
        except RuntimeError:
            pass                        # widget already destroyed (app closing)

    def _on_result(self, res) -> None:
        self._busy = False
        try:
            if res.get("ok"):
                loc = res["loc"]
                self._loc = loc
                place = ", ".join(x for x in (loc.get("city"), loc.get("country")) if x)
                place = place or f"{loc['lat']:.2f}, {loc['lon']:.2f}"
                if len(place) > 30:
                    place = place[:29] + "…"
                self._loc_lbl.setText(f"⌖ {place.upper()}")
                self._temp_lbl.setText(f"{res['temp']:.1f} °C")
                self._wind_lbl.setText(f"WIND  {res['wind']:.1f} km/h")
                self._status_lbl.setText(f"UPDATED {time.strftime('%H:%M')}  ·  OPEN-METEO")
                self._status_lbl.setStyleSheet(
                    f"color: {C.TEXT_DIM}; background: transparent;")
            else:
                self._status_lbl.setText("OFFLINE — COULD NOT FETCH WEATHER")
                self._status_lbl.setStyleSheet(f"color: {C.RED}; background: transparent;")
        except Exception as e:
            print(f"[Weather] Display error: {e}")


class NotificationToast(QFrame):
    """Focusable-safe, self-dismissing in-window notification toast."""

    def __init__(self, notification: Notification, timeout_seconds: float,
                 on_close, on_maximize, parent=None):
        super().__init__(parent)
        self.notification = notification
        self.timeout_seconds = timeout_seconds
        self.on_close = on_close
        self.on_maximize = on_maximize
        self._hovered = False
        self._fading = False
        self.setFixedWidth(244)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        accent = _notification_color(notification.priority)
        self.setStyleSheet(f"""
            QFrame {{
                background: {C.DARK};
                border: 1px solid {C.BORDER_B};
                border-left: 3px solid {accent};
                border-radius: 0px;
            }}
            QLabel {{ color: {C.TEXT}; background: transparent; border: none; }}
            QPushButton {{
                color: {C.TEXT_DIM}; background: transparent; border: none;
                padding: 1px 4px;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(9, 6, 7, 7)
        outer.setSpacing(3)
        header = QHBoxLayout()
        app = QLabel(f"{notification.app_name}  ·  {priority_level(notification.priority)}")
        app.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        header.addWidget(app, stretch=1)
        self._button("□", "Maximize notification", self._maximize, header)
        self._button("×", "Dismiss toast", self._dismiss, header)
        outer.addLayout(header)
        title = QLabel(notification.title or "(No title)")
        title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        title.setWordWrap(True)
        title.setMaximumHeight(34)
        outer.addWidget(title)
        body = QLabel(notification.body)
        body.setFont(QFont("Courier New", 8))
        body.setWordWrap(True)
        body.setMaximumHeight(32)
        outer.addWidget(body)
        footer = QLabel(notification.timestamp.astimezone().strftime("%H:%M"))
        footer.setFont(QFont("Courier New", 7))
        footer.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        outer.addWidget(footer)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._fade_out)
        self._timer.start(int(timeout_seconds * 1000))
        self._opacity = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._opacity)
        self._hover_timer = QTimer(self)
        self._hover_timer.setSingleShot(True)
        self._hover_timer.timeout.connect(self._resume_if_outside)
        self._external_hover = None
        self._watch_hover(self)
        self.adjustSize()

    def _button(self, text: str, tip: str, slot, layout) -> None:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.setFixedSize(20, 18)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(slot)
        layout.addWidget(button)
        self._watch_hover(button)

    def _watch_hover(self, widget) -> None:
        widget.installEventFilter(self)
        for child in widget.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Enter:
            self.pause_timer()
        elif event.type() == QEvent.Type.Leave:
            self._hover_timer.start(80)
        return super().eventFilter(watched, event)

    def pause_timer(self) -> None:
        self._hovered = True
        self._timer.stop()
        self._hover_timer.stop()

    def schedule_resume(self) -> None:
        self._hover_timer.start(80)

    def _resume_if_outside(self) -> None:
        hovered = QApplication.widgetAt(QCursor.pos())
        if hovered is self or (hovered is not None and self.isAncestorOf(hovered)):
            return
        if callable(self._external_hover) and self._external_hover():
            return
        self._hovered = False
        if not self._fading:
            self._timer.start(int(self.timeout_seconds * 1000))

    def _maximize(self) -> None:
        self._timer.stop()
        self.on_maximize(self.notification)

    def _dismiss(self) -> None:
        self._timer.stop()
        self.on_close(self.notification.id)

    def restore(self) -> None:
        self._fading = False
        self._opacity.setOpacity(0.0 if _MOTION_ON else 1.0)
        self._timer.start(int(self.timeout_seconds * 1000))
        self.show()
        self.intro()

    def intro(self) -> None:
        """Materialise: fade in while the manager slides the toast into its slot."""
        if not _MOTION_ON:
            self._opacity.setOpacity(1.0)
            return
        a = QPropertyAnimation(self._opacity, b"opacity", self)
        a.setDuration(260)
        a.setStartValue(self._opacity.opacity())
        a.setEndValue(1.0)
        a.setEasingCurve(QEasingCurve.Type.OutCubic)
        a.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def vanish(self) -> None:
        """Dismissed by hand (or cleared): quick fade, then remove."""
        self._timer.stop()
        if (not _MOTION_ON or _Motion.quitting or not self.isVisible()
                or self._opacity.opacity() <= 0.02):
            self.hide()
            self.deleteLater()
            return
        self._fading = True
        a = QPropertyAnimation(self._opacity, b"opacity", self)
        a.setDuration(150)
        a.setStartValue(self._opacity.opacity())
        a.setEndValue(0.0)
        a.setEasingCurve(QEasingCurve.Type.OutCubic)
        a.finished.connect(lambda: (self.hide(), self.deleteLater()))
        a.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _fade_out(self) -> None:
        self._fading = True
        animation = QPropertyAnimation(self._opacity, b"opacity", self)
        animation.setDuration(220)
        animation.setStartValue(1.0)
        animation.setEndValue(0.0)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.finished.connect(lambda: self.on_close(self.notification.id))
        animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)


def _notification_color(priority: int) -> str:
    if priority >= 90:
        return C.RED
    if priority >= 70:
        return "#ffb347"
    if priority >= 40:
        return C.PRI
    return C.TEXT_DIM


@_motion_overlay
class NotificationDetailCard(QFrame):
    """Expanded floating view of one notification."""

    def __init__(self, notification: Notification, on_close, on_minimize,
                 parent=None, *, floating: bool = False):
        if floating:
            super().__init__(
                parent,
                Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
            )
        else:
            super().__init__(parent)
        self.notification = notification
        self.setFixedSize(430, 300)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        accent = _notification_color(notification.priority)
        self.setStyleSheet(f"""
            QFrame {{ background: {C.DARK}; border: 1px solid {accent}; border-radius: 0px; }}
            QLabel {{ color: {C.TEXT}; background: transparent; border: none; }}
            QPushButton {{ color: {C.TEXT_DIM}; background: transparent; border: none; }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(13, 10, 13, 12)
        header = QHBoxLayout()
        label = QLabel("NOTIFICATION DETAILS")
        label.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        label.setStyleSheet(f"color: {accent}; background: transparent;")
        header.addWidget(label)
        header.addStretch()
        minimize = QPushButton("−")
        minimize.setToolTip("Minimize notification")
        minimize.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        minimize.clicked.connect(on_minimize)
        close = QPushButton("×")
        close.setToolTip("Close notification")
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.clicked.connect(on_close)
        header.addWidget(minimize)
        header.addWidget(close)
        layout.addLayout(header)
        for label_text, value in (
            ("APP", notification.app_name),
            ("SOURCE", notification.source.title()),
            ("TITLE", notification.title or "(No title)"),
            ("TIME", notification.timestamp.astimezone().strftime("%Y-%m-%d %H:%M:%S")),
            ("PRIORITY", priority_level(notification.priority)),
        ):
            label = QLabel(f"{label_text}  {value}")
            label.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            label.setWordWrap(True)
            layout.addWidget(label)
        body = QLabel(notification.body or "(No body)")
        body.setFont(QFont("Courier New", 9))
        body.setWordWrap(True)
        body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(body, stretch=1)


def _hud_notification_anchor(parent, stats_box, left_panel=None) -> tuple[int, int]:
    """Return (x, bottom_y) in parent coordinates beside System Stats."""
    parent_w = parent.width() if parent is not None else 0
    parent_h = parent.height() if parent is not None else 0
    bottom_y = max(40, parent_h - 10) if parent_h > 0 else 0
    stats_shown = bool(
        stats_box is not None
        and (
            stats_box.isVisible()
            or (hasattr(stats_box, "isHidden") and not stats_box.isHidden())
        )
        and (
            left_panel is None
            or left_panel.isVisible()
            or (hasattr(left_panel, "isHidden") and not left_panel.isHidden())
        )
    )
    if not stats_shown:
        return 10, bottom_y

    if left_panel is not None and left_panel.isAncestorOf(stats_box):
        origin = stats_box.mapTo(left_panel, QPoint(0, 0)) + left_panel.pos()
    elif parent is not None and parent.isAncestorOf(stats_box):
        origin = stats_box.mapTo(parent, QPoint(0, 0))
    else:
        origin = stats_box.pos()

    stats_w = stats_box.width() or stats_box.sizeHint().width() or 196
    stats_h = stats_box.height() or stats_box.sizeHint().height() or 156
    if origin.y() > 0:
        bottom_y = origin.y() + stats_h
    anchor_x = max(10, origin.x()) + stats_w + 10
    if parent_w > 0:
        anchor_x = min(anchor_x, max(10, parent_w - 10))
    return anchor_x, bottom_y


class _NotificationListBox(QFrame):
    """Compact HUD box shown when multiple notifications arrive simultaneously."""

    def __init__(self, on_click, on_hover_enter=None, on_hover_leave=None, parent=None):
        super().__init__(parent)
        self.on_click = on_click
        self._on_hover_enter = on_hover_enter
        self._on_hover_leave = on_hover_leave
        self.setFixedSize(244, 32)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(f"""
            QFrame {{
                background: {C.DARK};
                border: 1px solid {C.BORDER_B};
                border-left: 3px solid {C.PRI};
                border-radius: 0px;
            }}
            QFrame:hover {{
                border-color: {C.PRI};
            }}
            QLabel {{ color: {C.PRI}; background: transparent; border: none; }}
            QPushButton {{
                color: {C.TEXT}; background: transparent; border: none;
                text-align: left; padding: 0px;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(9, 4, 9, 4)
        layout.setSpacing(6)
        icon = QLabel("◈")
        icon.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        layout.addWidget(icon)
        self.button = QPushButton("Show the List")
        self.button.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.button.clicked.connect(self._trigger)
        layout.addWidget(self.button, stretch=1)
        self.count_label = QLabel("")
        self.count_label.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        layout.addWidget(self.count_label)
        self.hide()

    def set_count(self, count: int) -> None:
        self.count_label.setText(str(max(2, count)))

    def _trigger(self) -> None:
        if callable(self.on_click):
            self.on_click()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._trigger()
            event.accept()
            return
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:
        if callable(self._on_hover_enter):
            self._on_hover_enter()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        if callable(self._on_hover_leave):
            self._on_hover_leave()
        super().leaveEvent(event)


class NotificationToastManager:
    """Show one notification at a time beside System Stats, with a list prompt for bursts."""

    def __init__(self, parent, stats_box, timeout_seconds: float, max_visible: int = 1,
                 left_panel=None, on_show_list=None):
        self.parent = parent
        self.stats_box = stats_box
        self.left_panel = left_panel
        self.timeout_seconds = timeout_seconds
        self.max_visible = 1
        self._queue: list[Notification] = []
        self._visible: dict[str, NotificationToast] = {}
        self._details: dict[str, NotificationDetailCard] = {}
        self._burst_ids: set[str] = set()
        self.on_dismiss = None
        self.on_show_list = on_show_list
        self._list_box = _NotificationListBox(
            self._handle_show_list,
            self._pause_active_toasts,
            self._resume_active_toasts,
            parent,
        )

    def _anchor(self) -> tuple[int, int]:
        return _hud_notification_anchor(self.parent, self.stats_box, self.left_panel)

    def _toast_target(self, toast: NotificationToast, y_bottom: int) -> QPoint:
        anchor_x, _ = self._anchor()
        x = min(max(0, anchor_x), max(0, self.parent.width() - toast.width() - 10))
        y = max(8, y_bottom - toast.height())
        return QPoint(x, y)

    def _pause_active_toasts(self) -> None:
        for toast in self._visible.values():
            toast.pause_timer()

    def _resume_active_toasts(self) -> None:
        for toast in self._visible.values():
            toast.schedule_resume()

    def _handle_show_list(self) -> None:
        callback = self.on_show_list
        self.clear()
        if callable(callback):
            callback()

    def _sync_list_box(self) -> None:
        if len(self._burst_ids) > 1 and (self._visible or self._details or self._queue):
            self._list_box.set_count(len(self._burst_ids))
            self._list_box.show()
            self._list_box.raise_()
        else:
            self._list_box.hide()

    def enqueue(self, notification: Notification) -> None:
        if (notification.id in self._visible
                or notification.id in self._details
                or any(item.id == notification.id for item in self._queue)):
            return
        self._burst_ids.add(notification.id)
        if len(self._visible) >= 1:
            self._queue.append(notification)
            self._sync_list_box()
            self.reposition()
            return
        toast = NotificationToast(
            notification, self.timeout_seconds,
            self.dismiss, self.maximize, self.parent,
        )
        toast._external_hover = self._list_box.underMouse
        # Starts a little off to the right and transparent; reposition() glides it
        # into its slot while intro() fades it in.
        _, bottom_y = self._anchor()
        start = self._toast_target(toast, bottom_y)
        toast.move(
            start.x() + (26 if _MOTION_ON else 0),
            start.y(),
        )
        if _MOTION_ON:
            toast._opacity.setOpacity(0.0)
        self._visible = {notification.id: toast}
        toast.show()
        toast.intro()
        self._sync_list_box()
        self.reposition()

    def dismiss(self, notification_id: str) -> None:
        toast = self._visible.pop(notification_id, None)
        if toast is not None:
            toast.vanish()
        card = self._details.pop(notification_id, None)
        if card is not None:
            card.hide()
            card.deleteLater()
        callback = self.on_dismiss
        if callable(callback):
            callback(notification_id)
        self._show_queued()
        if not self._visible and not self._queue and not self._details:
            self._burst_ids.clear()
        self._sync_list_box()
        self.reposition()

    def maximize(self, notification: Notification, *, floating: bool = False) -> None:
        toast = self._visible.get(notification.id)
        if notification.id in self._details:
            if floating:
                self._details[notification.id].raise_()
            return
        if toast is not None:
            toast.hide()
        card_parent = (
            self.parent.window()
            if floating and self.parent is not None
            else self.parent
        )
        card = NotificationDetailCard(
            notification,
            lambda: self.dismiss(notification.id),
            lambda: self.minimize(notification.id),
            card_parent,
            floating=floating,
        )
        self._details[notification.id] = card
        self._position_detail(card)
        card.show()
        card.raise_()
        self._sync_list_box()
        self.reposition()

    def minimize(self, notification_id: str) -> None:
        card = self._details.pop(notification_id, None)
        toast = self._visible.get(notification_id)
        if card is not None:
            card.hide()
            card.deleteLater()
        if toast is not None:
            toast.restore()
        self._sync_list_box()
        self.reposition()

    def reposition(self) -> None:
        _, y_bottom = self._anchor()
        list_anchor: QPoint | None = None
        for notification_id, toast in self._visible.items():
            if notification_id in self._details:
                continue
            target = self._toast_target(toast, y_bottom)
            list_anchor = target
            if self.parent.isVisible() and toast.pos() != target:
                previous = getattr(toast, "_position_animation", None)
                if previous is not None:
                    previous.stop()
                animation = QPropertyAnimation(toast, b"pos", toast)
                animation.setDuration(240)
                animation.setStartValue(toast.pos())
                animation.setEndValue(target)
                animation.setEasingCurve(QEasingCurve.Type.OutQuart)
                toast._position_animation = animation
                animation.finished.connect(
                    lambda widget=toast: setattr(widget, "_position_animation", None)
                )
                animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
            else:
                toast.move(target)
            y_bottom = target.y() - 7
        for card in self._details.values():
            self._position_detail(card)
            if list_anchor is None:
                list_anchor = card.pos()
        if not self._list_box.isHidden() and list_anchor is not None:
            lx = min(max(0, list_anchor.x()), max(0, self.parent.width() - self._list_box.width() - 10))
            ly = max(8, list_anchor.y() - self._list_box.height() - 6)
            self._list_box.move(lx, ly)
            self._list_box.raise_()

    def _position_detail(self, card: NotificationDetailCard) -> None:
        anchor_x, bottom_y = self._anchor()
        x = min(max(0, anchor_x), max(0, self.parent.width() - card.width() - 10))
        y = max(8, bottom_y - card.height())
        if card.isWindow() and self.parent is not None:
            card.move(self.parent.mapToGlobal(QPoint(x, y)))
        else:
            card.move(x, y)

    def _show_queued(self) -> None:
        while self._queue and len(self._visible) < 1:
            item = self._queue.pop(0)
            self.enqueue(item)

    def clear(self) -> None:
        self._queue.clear()
        self._burst_ids.clear()
        self._list_box.hide()
        for notification_id in set(self._visible) | set(self._details):
            self.dismiss(notification_id)


class _NotificationRow(QFrame):
    def __init__(self, notification: Notification, on_close, on_maximize, parent=None):
        super().__init__(parent)
        self.notification = notification
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(f"""
            QFrame {{ background: {C.DARK}; border: 1px solid {C.BORDER}; border-radius: 0px; }}
            QLabel {{ color: {C.TEXT}; background: transparent; border: none; }}
            QPushButton {{ color: {C.TEXT_DIM}; background: transparent; border: none; }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        header = QHBoxLayout()
        source = "SYSTEM" if notification.source == "system" else "APP"
        badge = QLabel(f"{source}  ·  {notification.app_name}")
        badge.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        header.addWidget(badge, stretch=1)
        self._button("□", "Maximize", lambda: on_maximize(notification), header)
        self._button("×", "Hide from this panel", lambda: on_close(self), header)
        layout.addLayout(header)
        title = QLabel(notification.title or "(No title)")
        title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        title.setWordWrap(True)
        layout.addWidget(title)
        footer = QLabel(
            f"{notification.timestamp.astimezone().strftime('%Y-%m-%d %H:%M')}  ·  "
            f"{priority_level(notification.priority)}  ·  "
            f"{'UNREAD' if not notification.read else 'READ'}"
        )
        footer.setFont(QFont("Courier New", 7))
        footer.setStyleSheet(f"color: {_notification_color(notification.priority)}; "
                             "background: transparent; border: none;")
        layout.addWidget(footer)

    @staticmethod
    def _button(text: str, tip: str, slot, layout) -> None:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.setFixedSize(22, 18)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(slot)
        layout.addWidget(button)

    def set_reading(self, active: bool) -> None:
        color = _notification_color(self.notification.priority) if active else C.BORDER
        self.setStyleSheet(f"""
            QFrame {{ background: {C.DARK}; border: 1px solid {color}; border-radius: 0px; }}
            QLabel {{ color: {C.TEXT}; background: transparent; border: none; }}
             QPushButton {{ color: {C.TEXT_DIM}; background: transparent; border: none; }}
        """)


@_motion_overlay
class NotificationListPanel(QFrame):
    """Scrollable notification history with local enable/disable control."""

    close_requested = pyqtSignal()

    def __init__(self, center: NotificationCenter, on_toggle, on_maximize,
                 on_clear=None, on_tasks=None, parent=None, *,
                 floating: bool = False):
        if floating:
            super().__init__(
                parent,
                Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint,
            )
        else:
            super().__init__(parent)
        self.center = center
        self.on_toggle = on_toggle
        self.on_maximize = on_maximize
        self.on_clear = on_clear
        self.on_tasks = on_tasks
        self._rows: dict[str, _NotificationRow] = {}
        self.setObjectName("NotificationListPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            QFrame#NotificationListPanel {{
                background: {C.DARK}; border: 1px solid {C.BORDER_B}; border-radius: 0px;
            }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        header = QHBoxLayout()
        title = QLabel("NOTIFICATION CENTER")
        title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        header.addWidget(title)
        header.addStretch()
        self.enabled = QCheckBox("Enabled")
        self.enabled.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.enabled.setChecked(bool(center.config.get("notifications_enabled", True)))
        self.enabled.toggled.connect(self.on_toggle)
        header.addWidget(self.enabled)
        close_hdr = QPushButton("✕")
        _style_angular_close_btn(close_hdr, "Close notifications")
        close_hdr.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close_hdr.clicked.connect(self._close)
        header.addWidget(close_hdr)
        layout.addLayout(header)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        layout.addWidget(self.scroll, stretch=1)
        buttons = QHBoxLayout()
        tasks_btn = QPushButton("TASKS")
        tasks_btn.clicked.connect(lambda: self.on_tasks() if callable(self.on_tasks) else None)
        clear = QPushButton("CLEAR ALL")
        clear.clicked.connect(self._clear)
        close = QPushButton("CLOSE PANEL")
        close.clicked.connect(self._close)
        for button in (tasks_btn, clear, close):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; "
                                 f"border: 1px solid {C.BORDER}; padding: 5px;")
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.refresh()

    def refresh(self) -> None:
        scroll_pos = self.scroll.verticalScrollBar().value()
        old = self.scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self._rows.clear()
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        rows_layout = QVBoxLayout(content)
        rows_layout.setContentsMargins(2, 2, 2, 2)
        rows_layout.setSpacing(6)
        items = sort_notifications(self.center.store.list())
        for notification in items:
            row = _NotificationRow(
                notification,
                lambda item: item.hide(),
                self.on_maximize,
                content,
            )
            rows_layout.addWidget(row)
            self._rows[notification.id] = row
        if not items:
            empty = QLabel("No notifications yet.")
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            rows_layout.addWidget(empty)
        rows_layout.addStretch()
        self.scroll.setWidget(content)
        if scroll_pos > 0:
            bar = self.scroll.verticalScrollBar()
            bar.setValue(min(scroll_pos, bar.maximum()))

    def set_reading(self, notification_id: str | None) -> None:
        for current_id, row in self._rows.items():
            row.set_reading(current_id == notification_id)

    def _clear(self) -> None:
        self.center.store.clear()
        if callable(self.on_clear):
            self.on_clear()
        self.refresh()

    def _close(self) -> None:
        self.hide()
        self.close_requested.emit()


# [AURA-FEATURE: parallel-orchestration]
class OrchestrationMonitorWidget(QFrame):
    """Live HUD task monitor for parallel orchestration."""

    _STATUS_LABELS = {
        "running": ("Running", C.PRI),
        "completed": ("Completed", "#5ce6a0"),
        "waiting": ("Waiting", C.TEXT_DIM),
        "pending": ("Waiting", C.TEXT_DIM),
        "paused": ("Paused", "#e6b74f"),
        "awaiting_permission": ("Permission", "#e6b74f"),
        "failed": ("Failed", "#ff6b6b"),
        "cancelled": ("Cancelled", C.TEXT_DIM),
        "skipped": ("Skipped", C.TEXT_DIM),
    }

    def __init__(self, on_cancel=None, on_pause=None, on_resume=None, parent=None):
        super().__init__(parent)
        self._on_cancel = on_cancel
        self._on_pause = on_pause
        self._on_resume = on_resume
        self._details_expanded = False
        self._last_snapshot: dict = {"active_workers": 0, "queued_tasks": 0, "tasks": []}
        self.setObjectName("OrchestrationMonitorWidget")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            QFrame#OrchestrationMonitorWidget {{
                background: {C.DARK}; border: 1px solid {C.BORDER_B}; border-radius: 0px;
            }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(5)

        header = QHBoxLayout()
        title = QLabel("TASK MONITOR")
        title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        header.addWidget(title)
        self._verif_badge = QLabel("IDLE")
        self._verif_badge.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._verif_badge.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        header.addWidget(self._verif_badge)
        header.addStretch()
        self._counts = QLabel("ACTIVE: 0 | QUEUED: 0")
        self._counts.setFont(QFont("Courier New", 8))
        self._counts.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        header.addWidget(self._counts)
        hdr_close = QPushButton("✕")
        _style_angular_close_btn(hdr_close, "Close task monitor")
        hdr_close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        hdr_close.clicked.connect(self.hide)
        header.addWidget(hdr_close)
        layout.addLayout(header)

        self._objective = QLabel("Objective: Idle")
        self._objective.setFont(QFont("Courier New", 8))
        self._objective.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        layout.addWidget(self._objective)

        self._meta_line = QLabel("Agents: none | Perm: clear | CPU/RAM: --")
        self._meta_line.setFont(QFont("Courier New", 7))
        self._meta_line.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        layout.addWidget(self._meta_line)

        self._progress = QProgressBar()
        self._progress.setFixedHeight(6)
        self._progress.setTextVisible(False)
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setStyleSheet(f"""
            QProgressBar {{
                background: rgba(255, 146, 36, 0.12);
                border: 1px solid {C.BORDER};
                border-radius: 0px;
            }}
            QProgressBar::chunk {{
                background: {C.PRI};
                border-radius: 0px;
            }}
        """)
        layout.addWidget(self._progress)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        layout.addWidget(self._scroll, stretch=1)

        btns = QHBoxLayout()
        self._pause_btn = QPushButton("PAUSE")
        self._pause_btn.clicked.connect(self._handle_pause_resume)
        self._cancel_btn = QPushButton("CANCEL")
        self._cancel_btn.clicked.connect(
            lambda: self._on_cancel() if callable(self._on_cancel) else None
        )
        self._details_btn = QPushButton("DETAILS")
        self._details_btn.clicked.connect(self._toggle_details)
        close_btn = QPushButton("CLOSE")
        close_btn.clicked.connect(self.hide)
        for btn in (self._pause_btn, self._cancel_btn, self._details_btn, close_btn):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setStyleSheet(
                f"color: {C.TEXT_DIM}; background: transparent; border: 1px solid {C.BORDER}; padding: 4px 6px;"
            )
            btns.addWidget(btn)
        layout.addLayout(btns)
        self.update_snapshot(self._last_snapshot)

    def set_cancel_callback(self, cb) -> None:
        self._on_cancel = cb

    def set_pause_callback(self, cb) -> None:
        self._on_pause = cb

    def set_resume_callback(self, cb) -> None:
        self._on_resume = cb

    def _handle_pause_resume(self) -> None:
        st = str(self._last_snapshot.get("plan_status", "idle")).lower()
        if st == "paused":
            if callable(self._on_resume):
                self._on_resume(self._last_snapshot.get("plan_id") or None)
        else:
            if callable(self._on_pause):
                self._on_pause(self._last_snapshot.get("plan_id") or None)

    def _toggle_details(self) -> None:
        self._details_expanded = not self._details_expanded
        self._details_btn.setText("COMPACT" if self._details_expanded else "DETAILS")
        self.update_snapshot(self._last_snapshot)

    def update_snapshot(self, snapshot: dict) -> None:
        self._last_snapshot = dict(snapshot or {})
        active = int(self._last_snapshot.get("active_workers", 0))
        queued = int(self._last_snapshot.get("queued_tasks", 0))
        completed = int(self._last_snapshot.get("completed_tasks", 0))
        failed = int(self._last_snapshot.get("failed_tasks", 0))
        self._counts.setText(
            f"RUN:{active} QUE:{queued} OK:{completed} ERR:{failed}"
        )

        plan_status = str(self._last_snapshot.get("plan_status", "idle")).lower()
        verif = str(self._last_snapshot.get("verification_status", plan_status)).upper()
        verif_color = {
            "VERIFIED": "#5ce6a0",
            "FAILED": "#ff6b6b",
            "PARTIAL": "#e6b74f",
            "PAUSED": "#e6b74f",
            "PENDING": C.PRI,
            "RUNNING": C.PRI,
        }.get(verif, C.TEXT_DIM)
        self._verif_badge.setText(f"[{verif}]")
        self._verif_badge.setStyleSheet(f"color: {verif_color}; background: transparent;")
        self._pause_btn.setText("RESUME" if plan_status == "paused" else "PAUSE")

        obj = str(self._last_snapshot.get("objective") or "").strip()
        if obj:
            limit = 96 if self._details_expanded else 48
            shown = obj if len(obj) <= limit else obj[: limit - 3] + "..."
            self._objective.setText(f"Objective: {shown}")
            self._objective.setWordWrap(self._details_expanded)
        else:
            self._objective.setText("Objective: Idle")

        agents = self._last_snapshot.get("active_agents") or []
        agents_str = ", ".join(str(a) for a in agents) if agents else "none"
        perms = self._last_snapshot.get("permissions") or {}
        pending_perms = perms.get("pending") or []
        grants = perms.get("active_grants") or []
        if pending_perms:
            perm_str = f"awaiting({len(pending_perms)})"
        elif grants:
            perm_str = f"scoped({len(grants)})"
        else:
            perm_str = "clear"
        res = self._last_snapshot.get("resources") or {}
        if res:
            res_str = f"CPU {res.get('cpu_percent', 0)}% | RAM {res.get('available_ram_mb', 0)}MB free"
        else:
            res_str = "nominal"
        self._meta_line.setText(f"Agents: {agents_str} | Perm: {perm_str} | {res_str}")

        pct = int(self._last_snapshot.get("progress_percent", 0))
        self._progress.setValue(max(0, min(100, pct)))

        old = self._scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        content = QWidget()
        content.setStyleSheet("background: transparent;")
        vbox = QVBoxLayout(content)
        vbox.setContentsMargins(2, 2, 2, 2)
        vbox.setSpacing(4)
        tasks = self._last_snapshot.get("tasks") or []
        if not tasks:
            empty = QLabel("No active tasks.")
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            vbox.addWidget(empty)
        else:
            for t in tasks:
                raw_st = str(t.get("status", "waiting")).lower()
                label, color = self._STATUS_LABELS.get(raw_st, ("Waiting", C.TEXT_DIM))
                desc = str(t.get("description") or t.get("tool") or "")
                role = str(t.get("agent_role") or "")
                if self._details_expanded:
                    dur = t.get("duration", 0.0)
                    retries = t.get("retries", 0)
                    role_tag = f"[{role}] " if role else ""
                    text = f"[{label}] {role_tag}{desc[:54]} ({dur}s, r={retries})"
                else:
                    text = f"[{label}] {desc[:48]}"
                row = QLabel(text)
                row.setFont(QFont("Courier New", 8))
                row.setStyleSheet(f"color: {color}; background: transparent;")
                vbox.addWidget(row)
        vbox.addStretch()
        self._scroll.setWidget(content)


@_motion_overlay
class RemoteKeyOverlay(QWidget):
    """Floating overlay — QR code for instant phone pairing + manual key fallback."""

    closed = pyqtSignal()

    _OW, _OH = 400, 465

    def __init__(self, url: str, key: str, auto_login_url: str = "",
                 manual_url: str = "", expiry_secs: int = 600, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            RemoteKeyOverlay {{
                background: rgba(4, 4, 4, 0.96);
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        self._expiry          = time.time() + expiry_secs
        self._on_new_key      = None
        self._auto_login_url  = auto_login_url
        self._manual_url      = manual_url or url

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)
        lay.setSpacing(5)

        def _lbl(txt, fs=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(QFont("Courier New", fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            w.setWordWrap(True)
            return w

        lay.addWidget(_lbl("◈  REMOTE ACCESS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep)

        # ── QR code ───────────────────────────────────────────────────────────
        self._qr_label = QLabel()
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setFixedSize(176, 176)
        self._qr_label.setStyleSheet(
            "background: white; border-radius: 0px; padding: 4px;"
        )
        qr_row = QHBoxLayout()
        qr_row.addStretch()
        qr_row.addWidget(self._qr_label)
        qr_row.addStretch()
        lay.addLayout(qr_row)

        self._update_qr(auto_login_url)

        lay.addWidget(_lbl("Scan with phone camera to connect instantly", 8, color=C.TEXT_DIM))

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep2)

        lay.addWidget(_lbl("Or enter manually:", 7, color=C.TEXT_DIM,
                           align=Qt.AlignmentFlag.AlignLeft))

        self._url_lbl = QLabel(self._manual_url)
        self._url_lbl.setFont(QFont("Courier New", 8))
        self._url_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._url_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._url_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._url_lbl)

        self._key_lbl = QLabel(key)
        self._key_lbl.setFont(QFont("Courier New", 28, QFont.Weight.Bold))
        self._key_lbl.setStyleSheet(f"""
            color: {C.ACC};
            background: {C.PANEL2};
            border: 1px solid {C.BORDER_B};
            border-radius: 0px;
            padding: 6px 4px;
            letter-spacing: 10px;
        """)
        self._key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._key_lbl)

        self._timer_lbl = QLabel()
        self._timer_lbl.setFont(QFont("Courier New", 8))
        self._timer_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._timer_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._timer_lbl)

        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        new_btn = QPushButton("NEW KEY")
        new_btn.setFixedHeight(32)
        new_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 0px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        new_btn.clicked.connect(self._refresh_key)
        btn_row.addWidget(new_btn)

        close_btn = QPushButton("DISMISS")
        close_btn.setFixedHeight(32)
        close_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self._do_close)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

        self._ctimer = QTimer(self)
        self._ctimer.timeout.connect(self._tick)
        self._ctimer.start(1000)
        self._tick()

    def set_new_key_callback(self, fn) -> None:
        self._on_new_key = fn

    def _update_qr(self, url: str) -> None:
        if not url:
            self._qr_label.setText("—")
            return
        try:
            import qrcode as _qrmod
            from io import BytesIO
            qr = _qrmod.QRCode(
                box_size=5, border=2,
                error_correction=_qrmod.constants.ERROR_CORRECT_M,
            )
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            img.save(buf, format="PNG")
            px = QPixmap()
            px.loadFromData(buf.getvalue())
            self._qr_label.setPixmap(
                px.scaled(170, 170,
                          Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)
            )
        except ImportError:
            self._qr_label.setText("pip install\nqrcode[pil]")
            self._qr_label.setFont(QFont("Courier New", 8))
            self._qr_label.setStyleSheet(
                "color: #888; background: white; border-radius: 0px; padding: 4px;"
            )
        except Exception:
            self._qr_label.setText(url[:28])
            self._qr_label.setFont(QFont("Courier New", 7))
            self._qr_label.setStyleSheet(
                f"color: {C.PRI}; background: white; border-radius: 0px; padding: 4px;"
            )

    def _tick(self):
        remaining = max(0, int(self._expiry - time.time()))
        m, s = divmod(remaining, 60)
        self._timer_lbl.setText(f"Key expires in  {m:02d}:{s:02d}")
        if remaining == 0:
            self._do_close()

    def mark_connected(self) -> None:
        """Call from any thread when a phone successfully connects."""
        self._ctimer.stop()
        self._key_lbl.setText("CONNECTED")
        self._key_lbl.setStyleSheet(f"""
            color: {C.GREEN};
            background: rgba(34,197,94,0.08);
            border: 2px solid rgba(34,197,94,0.4);
            border-radius: 0px;
            padding: 6px 4px;
            letter-spacing: 4px;
        """)
        self._qr_label.setText("✓")
        self._qr_label.setFont(QFont("Courier New", 54, QFont.Weight.Bold))
        self._qr_label.setStyleSheet(
            "color: #00ff88; background: #001a0d; border-radius: 0px;"
        )
        self._timer_lbl.setText("Phone connected — AURA ready")
        self._timer_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")

    def _refresh_key(self):
        if self._on_new_key:
            result = self._on_new_key()
            if result:
                url    = result[0]
                key    = result[1]
                auto   = result[2] if len(result) >= 3 else ""
                manual = result[3] if len(result) >= 4 else url
                self._manual_url     = manual or url
                self._url_lbl.setText(self._manual_url)
                self._key_lbl.setText(key)
                self._auto_login_url = auto
                self._update_qr(auto or url)
                self._expiry = time.time() + 600
                self._key_lbl.setStyleSheet(f"""
                    color: {C.ACC};
                    background: {C.PANEL2};
                    border: 1px solid {C.BORDER_B};
                    border-radius: 0px;
                    padding: 6px 4px;
                    letter-spacing: 10px;
                """)
                self._timer_lbl.setStyleSheet(
                    f"color: {C.TEXT_MED}; background: transparent;"
                )
                self._ctimer.start(1000)
                self._tick()

    def _do_close(self):
        self._ctimer.stop()
        self.hide()
        self.closed.emit()


class _MiniBar(QWidget):
    """Mic + interrupt buttons that drop down under the floating orb.

    They are the very same HudButton widgets the header uses (same size, same
    chamfered outline, same vector mic icon, same red 'alert' state), wired to
    the very same MainWindow handlers. The window itself is a separate frameless
    always-on-top tool window so the orb can stay exactly 128 x 128.
    """

    _W, _H = 158, 42

    def __init__(self, win):
        super().__init__(None, (Qt.WindowType.FramelessWindowHint
                                | Qt.WindowType.WindowStaysOnTopHint
                                | Qt.WindowType.Tool
                                | Qt.WindowType.WindowDoesNotAcceptFocus))
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFixedSize(self._W, self._H)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(8)

        # Identical to the header: mic 58x30 (icon) + "stop" 76x30 (text).
        self.mic_btn = HudButton("", "mic")
        self.mic_btn.setFixedSize(58, 30)
        self.mic_btn.clicked.connect(win._toggle_mute)
        lay.addWidget(self.mic_btn)

        self.stop_btn = HudButton("stop", "text")
        self.stop_btn.setFixedSize(76, 30)
        self.stop_btn.setToolTip("Interrupt  [ESC]")
        self.stop_btn.clicked.connect(win._do_interrupt)
        lay.addWidget(self.stop_btn)

        self._synced_muted = None
        self.sync_muted(bool(getattr(win, "_muted", False)))

    def sync_muted(self, muted: bool) -> None:
        """Mirror the main window's mic state (F4, remote, video auto-mute…)."""
        if muted == self._synced_muted:
            return
        self._synced_muted = muted
        self.mic_btn.set_alert(muted)
        self.mic_btn.setToolTip(
            "Microphone muted — click to unmute" if muted
            else "Microphone active — click to mute")

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        m, c = 1.5, 8.0
        path = QPainterPath()
        path.moveTo(m + c, m)
        path.lineTo(W - m - c, m)
        path.lineTo(W - m, m + c)
        path.lineTo(W - m, H - m - c)
        path.lineTo(W - m - c, H - m)
        path.lineTo(m + c, H - m)
        path.lineTo(m, H - m - c)
        path.lineTo(m, m + c)
        path.closeSubpath()
        p.setBrush(QBrush(qcol(C.BG, 238)))
        p.setPen(QPen(qcol(C.BORDER_A), 1.2))
        p.drawPath(path)
        p.end()


class MiniOrbWidget(QWidget):
    """Always-on-top, draggable 128 x 128 AURA orb.

    Shown only while the main window is minimised (MainWindow.changeEvent) and
    hidden again as soon as it is restored.

    The picture is the HUD's central ball: HudCanvas._draw_orb is called
    directly, and the scale / halo / spin logic below is a line-for-line mirror
    of HudCanvas._step, driven by the live HUD state (speaking, muted and the
    smoothed audio level), so the orb behaves exactly like the one in the HUD:
        SPEAKING  -> fast spin, bright halo, pulses with the voice
        LISTENING -> slow, steady spin
        MUTED     -> almost frozen and tinted red

    Hover the orb  -> mic + stop buttons appear just below it.
    Leave the orb  -> the buttons stay for HIDE_DELAY_MS (4 s), then vanish.
    Drag anywhere on the orb to move it. Double-click it to restore AURA.
    """

    SIZE          = 128
    HIDE_DELAY_MS = 4000      # buttons linger this long after the mouse leaves
    _EDGE         = 24        # default gap from the screen corner
    _BAR_GAP      = 2         # gap between the orb and the button bar

    def __init__(self, win):
        super().__init__(None, (Qt.WindowType.FramelessWindowHint
                                | Qt.WindowType.WindowStaysOnTopHint
                                | Qt.WindowType.Tool
                                | Qt.WindowType.WindowDoesNotAcceptFocus))
        self._win = win
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Drag to move  ·  double-click to restore")

        # ── animation state, mirrors HudCanvas ──────────────────────────────
        hud = win.hud
        self.muted       = False
        self.speaking    = False
        self._tick       = 0
        self._scale      = 1.0
        self._tgt_scale  = 1.0
        self._halo       = 55.0
        self._tgt_halo   = 55.0
        self._last_t     = time.time()
        self._amp_disp   = 0.0
        self._orb_spin   = 0.0
        self._rings      = [0.0, 120.0, 240.0]
        # Same trails / dots as the HUD ball, so it is recognisably the same orb.
        self._orb_trails = [dict(t) for t in hud._orb_trails]
        self._orb_dots   = [dict(d) for d in hud._orb_dots]

        # ── hover / drag state ──────────────────────────────────────────────
        self._bar          = _MiniBar(win)
        self._hover        = False
        self._hide_at      = None        # monotonic deadline for hiding the bar
        self._drag_off     = None
        self._saved_pos    = None        # remembered between minimise / restore

        self._tmr = QTimer(self)
        self._tmr.setInterval(16)
        self._tmr.timeout.connect(self._step)

    # ── show / hide (driven by MainWindow.changeEvent) ──────────────────────
    def show_mini(self) -> None:
        if self.isVisible():
            _Motion.win_cancel(self)        # a fade-out was in flight: keep the orb
            return
        self.move(self._start_pos())
        self._hide_at = None
        self._bar.hide()
        _Motion.win_in(self, rise=18, ms=340, overshoot=1.25)   # pops up and settles
        self.show()
        self.raise_()

    def hide_mini(self) -> None:
        self._drag_off = None
        self._hide_at = None
        self._bar.hide()
        _Motion.win_fade(self, self.hide, drop=10)

    def showEvent(self, e):
        self._tmr.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self._tmr.stop()
        super().hideEvent(e)

    # ── placement ───────────────────────────────────────────────────────────
    def _screen_rect(self, pt):
        scr = QApplication.screenAt(pt) or QApplication.primaryScreen()
        return scr.availableGeometry()

    def _clamp(self, pt, ref=None):
        ag = self._screen_rect(ref if ref is not None else pt)
        x = max(ag.left(), min(pt.x(), ag.right()  + 1 - self.SIZE))
        y = max(ag.top(),  min(pt.y(), ag.bottom() + 1 - self.SIZE))
        return type(pt)(x, y)

    def _start_pos(self):
        """Where the orb appears: last spot, else the bottom-right corner."""
        if self._saved_pos is not None:
            return self._clamp(self._saved_pos)
        ag = QApplication.primaryScreen().availableGeometry()
        return QPoint(
            ag.right()  + 1 - self.SIZE - self._EDGE,
            ag.bottom() + 1 - self.SIZE - self._EDGE - _MiniBar._H - self._BAR_GAP,
        )

    def _place_bar(self) -> None:
        """Centre the buttons just below the orb (flip above only if the
        screen has no room underneath)."""
        g, b = self.geometry(), self._bar
        ag = self._screen_rect(g.center())
        x = g.x() + (g.width() - b.width()) // 2
        y = g.y() + g.height() + self._BAR_GAP
        if y + b.height() > ag.bottom() + 1:
            y = g.y() - b.height() - self._BAR_GAP
        x = max(ag.left(), min(x, ag.right() + 1 - b.width()))
        b.move(x, y)

    def moveEvent(self, e):
        super().moveEvent(e)
        if self._bar.isVisible():
            self._place_bar()

    # ── per-frame update (mirrors HudCanvas._step) ──────────────────────────
    def _step(self):
        hud = self._win.hud
        self._tick += 1
        now = time.time()
        self.speaking  = bool(getattr(hud, "speaking", False))
        self.muted     = bool(getattr(hud, "muted", False))
        self._amp_disp = float(getattr(hud, "_amp_disp", 0.0))

        if now - self._last_t > (0.12 if self.speaking else 0.5):
            if self.speaking:
                self._tgt_scale = random.uniform(1.06, 1.14)
                self._tgt_halo  = random.uniform(145, 190)
            elif self.muted:
                self._tgt_scale = random.uniform(0.998, 1.002)
                self._tgt_halo  = random.uniform(15, 28)
            else:
                self._tgt_scale = random.uniform(1.001, 1.008)
                self._tgt_halo  = random.uniform(48, 68)
            self._last_t = now

        sp = 0.38 if self.speaking else 0.15
        self._scale += (self._tgt_scale - self._scale) * sp
        self._halo  += (self._tgt_halo  - self._halo)  * sp

        if self.speaking:
            orb_spd = 3.4
        elif self.muted:
            orb_spd = 0.10
        else:
            orb_spd = 0.32
        orb_spd += self._amp_disp * 2.4
        self._orb_spin = (self._orb_spin + orb_spd) % 360

        speeds = [1.3, -0.9, 2.0] if self.speaking else [0.55, -0.35, 0.9]
        for i, spd in enumerate(speeds):
            self._rings[i] = (self._rings[i] + spd) % 360

        self._bar.sync_muted(bool(getattr(self._win, "_muted", False)))
        self._poll_hover()
        self.update()

    # ── hover logic ─────────────────────────────────────────────────────────
    def _over_orb(self, pos) -> bool:
        g = self.geometry()
        dx = pos.x() - (g.x() + self.SIZE / 2.0)
        dy = pos.y() - (g.y() + self.SIZE / 2.0)
        return dx * dx + dy * dy <= (self.SIZE / 2.0) ** 2

    def _poll_hover(self) -> None:
        pos = QCursor.pos()
        over_orb = self._drag_off is not None or self._over_orb(pos)
        over_bar = self._bar.isVisible() and self._bar.geometry().contains(pos)
        self._hover = over_orb

        if over_orb or over_bar:
            self._hide_at = None
            if self._bar.isVisible():
                _Motion.win_cancel(self._bar)       # fading out? the pointer is back
            else:
                self._place_bar()
                self._bar.show()
                self._bar.raise_()
        elif self._bar.isVisible():
            t = time.monotonic()
            if self._hide_at is None:
                self._hide_at = t + self.HIDE_DELAY_MS / 1000.0
            elif t >= self._hide_at:
                _Motion.win_fade(self._bar, self._bar.hide, drop=0)
                self._hide_at = None

    # ── drag / double-click ─────────────────────────────────────────────────
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            gp = e.globalPosition().toPoint()
            self._drag_off = gp - self.frameGeometry().topLeft()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            e.accept()
        else:
            super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if self._drag_off is not None and (e.buttons() & Qt.MouseButton.LeftButton):
            gp = e.globalPosition().toPoint()
            self.move(self._clamp(gp - self._drag_off, ref=gp))
            e.accept()
        else:
            super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._drag_off is not None:
            self._drag_off = None
            self._saved_pos = self.pos()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            w = self._win
            w.setWindowState((w.windowState() & ~Qt.WindowState.WindowMinimized)
                             | Qt.WindowState.WindowActive)
            w.show()
            w.raise_()
            w.activateWindow()
            e.accept()
        else:
            super().mouseDoubleClickEvent(e)

    # ── painting ────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        S = float(self.SIZE)
        cx = cy = S / 2.0
        col = C.MUTED_C if self.muted else C.PRI

        # round dark disc (the HUD's black background, cut to a circle)
        disc = QRectF(2, 2, S - 4, S - 4)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(qcol(C.BG)))
        p.drawEllipse(disc)

        # the HUD's central ball, clipped to the disc
        clip = QPainterPath()
        clip.addEllipse(disc)
        p.setClipPath(clip)
        HudCanvas._draw_orb(self, p, cx, cy, S * 1.05)
        p.setClipping(False)

        # outer spinning arc ring — same colour / alpha logic as the HUD's
        ring_r = S * 0.455
        a_val  = max(0, min(255, int(self._halo)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(qcol(col, a_val), 2.2))
        rect = QRectF(cx - ring_r, cy - ring_r, ring_r * 2, ring_r * 2)
        angle = self._rings[0]
        while angle < self._rings[0] + 360:
            p.drawArc(rect, int(angle * 16), int(115 * 16))
            angle += 115 + 78

        # thin rim; a touch brighter while hovered
        p.setPen(QPen(qcol(col, 170 if self._hover else 90), 1.4))
        p.drawEllipse(disc)
        p.end()


class SystemControlsIconButton(QPushButton):
    """Small theme-aware line icon for the local system settings panel."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(30, 28)
        self.setToolTip("System Controls")
        self.setAccessibleName("Open System Controls")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = QColor(C.PRI if self.underMouse() else C.TEXT_DIM)
        pen = QPen(color, 1.5)
        painter.setPen(pen)
        painter.drawLine(7, 7, 23, 7)
        painter.drawLine(7, 14, 23, 14)
        painter.drawLine(7, 21, 23, 21)
        painter.setBrush(QBrush(QColor(C.BG)))
        painter.drawEllipse(QPointF(12, 7), 2.1, 2.1)
        painter.drawEllipse(QPointF(19, 14), 2.1, 2.1)
        painter.drawEllipse(QPointF(11, 21), 2.1, 2.1)
        painter.end()


# ═════════════════════════════════════════════════════════════════════════════
#  In-app browser — "Run <website> in you"
#
#  A floating, draggable, resizable browser window (QtWebEngine = real
#  Chromium) styled like the rest of the HUD. It opens from a typed or spoken
#  command such as "Run YouTube in you" and never touches the PC's own browser.
#  Everything lives in this file: the window, the command parser, the site
#  resolver and the hooks into MainWindow / AuraUI.
# ═════════════════════════════════════════════════════════════════════════════

# Names that resolve straight to an address. Anything not listed is still
# handled by _resolve_site(): full URLs, spoken domains ("github dot com"),
# "<name>.com" guesses with a web-search fallback, or a plain web search.
_BR_SITES: dict[str, str] = {
    # Google
    "google": "https://www.google.com", "gmail": "https://mail.google.com",
    "google mail": "https://mail.google.com", "google drive": "https://drive.google.com",
    "drive": "https://drive.google.com", "google maps": "https://www.google.com/maps",
    "maps": "https://www.google.com/maps", "google docs": "https://docs.google.com",
    "google sheets": "https://sheets.google.com", "google slides": "https://slides.google.com",
    "google translate": "https://translate.google.com", "translate": "https://translate.google.com",
    "google news": "https://news.google.com", "google photos": "https://photos.google.com",
    "google calendar": "https://calendar.google.com", "calendar": "https://calendar.google.com",
    "google meet": "https://meet.google.com", "google colab": "https://colab.research.google.com",
    "colab": "https://colab.research.google.com", "gemini": "https://gemini.google.com",
    "ai studio": "https://aistudio.google.com",
    # Video / music
    "youtube": "https://www.youtube.com", "you tube": "https://www.youtube.com",
    "youtube music": "https://music.youtube.com", "spotify": "https://open.spotify.com",
    "soundcloud": "https://soundcloud.com", "netflix": "https://www.netflix.com",
    "prime video": "https://www.primevideo.com", "hotstar": "https://www.hotstar.com",
    "twitch": "https://www.twitch.tv",
    # AI
    "chatgpt": "https://chatgpt.com", "chat gpt": "https://chatgpt.com",
    "claude": "https://claude.ai", "perplexity": "https://www.perplexity.ai",
    "hugging face": "https://huggingface.co", "huggingface": "https://huggingface.co",
    # Dev / learning
    "github": "https://github.com", "gitlab": "https://gitlab.com",
    "stack overflow": "https://stackoverflow.com", "stackoverflow": "https://stackoverflow.com",
    "hacker news": "https://news.ycombinator.com", "w3schools": "https://www.w3schools.com",
    "w3 schools": "https://www.w3schools.com", "mdn": "https://developer.mozilla.org",
    "codepen": "https://codepen.io", "kaggle": "https://www.kaggle.com",
    "npm": "https://www.npmjs.com", "pypi": "https://pypi.org",
    "geeksforgeeks": "https://www.geeksforgeeks.org", "geeks for geeks": "https://www.geeksforgeeks.org",
    "figma": "https://www.figma.com", "canva": "https://www.canva.com",
    "notion": "https://www.notion.so", "medium": "https://medium.com", "quora": "https://www.quora.com",
    # Social / messaging
    "facebook": "https://www.facebook.com", "instagram": "https://www.instagram.com",
    "twitter": "https://x.com", "x": "https://x.com", "linkedin": "https://www.linkedin.com",
    "reddit": "https://www.reddit.com", "pinterest": "https://www.pinterest.com",
    "snapchat": "https://www.snapchat.com", "tiktok": "https://www.tiktok.com",
    "threads": "https://www.threads.net", "discord": "https://discord.com/app",
    "telegram": "https://web.telegram.org", "whatsapp": "https://web.whatsapp.com",
    "whatsapp web": "https://web.whatsapp.com",
    # Reference / shopping / search
    "wikipedia": "https://www.wikipedia.org", "bing": "https://www.bing.com",
    "duckduckgo": "https://duckduckgo.com", "duck duck go": "https://duckduckgo.com",
    "amazon": "https://www.amazon.com", "flipkart": "https://www.flipkart.com",
    "ebay": "https://www.ebay.com",
}

# "Search <q> on <site> in you" — sites with a search address of their own.
_BR_SEARCH_URLS: dict[str, str] = {
    "google": "https://www.google.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "you tube": "https://www.youtube.com/results?search_query={q}",
    "wikipedia": "https://en.wikipedia.org/w/index.php?search={q}",
    "github": "https://github.com/search?q={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
    "stack overflow": "https://stackoverflow.com/search?q={q}",
    "stackoverflow": "https://stackoverflow.com/search?q={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "flipkart": "https://www.flipkart.com/search?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "yandex": "https://yandex.com/search/?text={q}",
    "maps": "https://www.google.com/maps/search/{q}",
    "google maps": "https://www.google.com/maps/search/{q}",
    "pinterest": "https://www.pinterest.com/search/pins/?q={q}",
    "twitter": "https://x.com/search?q={q}", "x": "https://x.com/search?q={q}",
}

_BR_PRONOUNS = {"it", "this", "that", "them", "these", "those", "something", "anything",
                "everything", "one", "there", "here", "stuff", "things"}

# Sites whose video this embedded Chromium cannot decode: protected (DRM)
# streaming, and sites that only serve H.264. The pip build of QtWebEngine ships
# neither; the page below reports it if the user's build does.
_BR_DRM_HOSTS = ("hotstar.com", "jiohotstar.com", "jiocinema.com", "netflix.com",
                 "primevideo.com", "disneyplus.com", "sonyliv.com", "zee5.com",
                 "hbomax.com", "max.com", "hulu.com", "peacocktv.com", "tv.apple.com",
                 "music.apple.com", "open.spotify.com", "voot.com")
_BR_H264_HOSTS = ("twitch.tv", "tiktok.com", "vimeo.com", "instagram.com",
                  "facebook.com", "x.com", "twitter.com", "reddit.com")

_BR_POLITE = (r"(?:(?:hey|ok|okay)\s+[\w']+[,\s]+)?"
              r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?")
_BR_OPEN_VERBS = (r"(?P<verb>run|open|launch|start|load|show|play|go\s+to|browse|visit|"
                  r"bring\s+up|pull\s+up|take\s+me\s+to|navigate\s+to)")
_BR_STRICT_VERBS = {"play", "show", "start"}   # only for a site we actually recognise
_BR_SEARCH_VERBS = r"(?P<verb>search|find|look\s+up|lookup|google)"
_BR_CLOSE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:close|hide|exit|quit|shut(?:\s+down)?|dismiss)\s+"
    r"(?:the\s+|your\s+|this\s+)?(?:in-?app\s+|aura\s+|web\s+)?"
    r"(?:browser|web\s*window|web\s*page|website|web\s*site)(?:\s+window)?"
    r"(?:\s+please)?\s*[.!?]*$", re.I)


def _br_clean(s: str) -> str:
    return " ".join((s or "").replace("\u2019", "'").split()).strip(" \t\r\n.,!?;:\"'")


def _resolve_site(what: str) -> tuple[str, str, str]:
    """Turn what the user said into (url, fallback_url, kind).

    kind: "known" (alias table), "url" (address given), "guess" (<name>.com,
    with a search as fallback if it does not load) or "search"."""
    raw = _br_clean(what)
    w = raw.lower()
    w = re.sub(r"^(?:the\s+)+", "", w)
    w = re.sub(r"\s+(?:website|web\s*site|web\s*app|webpage|web\s*page|site|page|app)$", "", w).strip()
    if not w:
        return "", "", ""
    # spoken addresses: "github dot com slash gitsdp dev" → github.com/…
    sp = re.sub(r"\s+dot\s+", ".", w)
    sp = re.sub(r"\s+slash\s+", "/", sp)
    sp = re.sub(r"\s+dash\s+", "-", sp)
    if sp.startswith(("http://", "https://")):
        return sp, "", "url"
    if w in _BR_SITES:
        return _BR_SITES[w], "", "known"
    squeezed = sp.replace(" ", "")
    if squeezed in _BR_SITES:
        return _BR_SITES[squeezed], "", "known"
    if re.fullmatch(r"(?:localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d{2,5})?(?:/\S*)?", squeezed):
        return "http://" + squeezed, "", "url"
    if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}(?::\d{2,5})?(?:/\S*)?", squeezed):
        return "https://" + squeezed, "", "url"
    search = _BR_SEARCH_URLS["google"].format(q=quote_plus(raw))
    if re.fullmatch(r"[a-z0-9][a-z0-9 -]{1,38}", w) and len(w.split()) <= 3:
        guess = re.sub(r"[^a-z0-9-]", "", w)
        if guess:
            return f"https://www.{guess}.com", search, "guess"
    return search, "", "search"


def _parse_browser_command(text: str, ai_name: str) -> tuple[str, str, str, str] | None:
    """Recognise "<verb> <website> in you" and friends.

    Returns (action, url, fallback_url, label) or None when the text is not a
    browser command. The command must say where to run it (in you / in
    yourself / inside <assistant name> / in your browser|window|screen / here)
    — without that, the text goes to the assistant exactly as before."""
    t = _br_clean(text)
    if not t:
        return None
    if _BR_CLOSE_RE.match(t):
        return ("close", "", "", "")

    name = re.escape((ai_name or "aura").strip().lower()) or "aura"
    name_pat = rf"(?:{name}|a\.?u\.?r\.?a\.?)"
    where = (r"(?:\s+please)?\s+(?:in|inside|within|on|into|using)\s+(?:the\s+)?"
             rf"(?:you(?:rself)?|{name_pat}|your\s+(?:own\s+)?(?:browser|window|interface|screen|display)|"
             r"here|in-?app)(?:\s+(?:window|browser|screen))?(?:\s+please)?$")
    m = re.search(where, t, re.I)
    if not m:
        return None
    body = t[:m.start()].strip()
    if not body:
        return None

    # ── search ───────────────────────────────────────────────────────────
    ms = re.match(rf"^{_BR_POLITE}{_BR_SEARCH_VERBS}\s+(?:for\s+)?(?P<q>.+)$", body, re.I)
    if ms:
        q = _br_clean(ms.group("q"))
        site = "google"
        mm = re.match(r"^(?P<q>.+?)\s+(?:on|in|at|from|using)\s+(?P<s>[a-z0-9 ]+)$", q, re.I)
        if mm and _br_clean(mm.group("s")).lower() in _BR_SEARCH_URLS:
            q, site = _br_clean(mm.group("q")), _br_clean(mm.group("s")).lower()
        if not q or q.lower() in _BR_PRONOUNS:
            return None
        return ("search", _BR_SEARCH_URLS[site].format(q=quote_plus(q)), "", f"{q} ({site})")

    # ── open / run ───────────────────────────────────────────────────────
    mo = re.match(rf"^{_BR_POLITE}{_BR_OPEN_VERBS}\s+(?P<what>.+)$", body, re.I)
    if not mo:
        return None
    verb = re.sub(r"\s+", " ", mo.group("verb").lower())
    what = _br_clean(mo.group("what"))
    if not what or what.lower() in _BR_PRONOUNS or len(what.split()) > 6:
        return None
    url, fallback, kind = _resolve_site(what)
    if not url:
        return None
    if kind in ("guess", "search"):
        if what.lower() in _BR_PRONOUNS or verb in _BR_STRICT_VERBS:
            return None
    return ("open", url, fallback, what)


# ── keep the PC's own browser closed while an in-app command is being handled ──
# A spoken command also reaches the voice model, which may try to open the page
# in the normal browser as well. For a few seconds after an in-app command, web
# addresses that would go to the PC's browser through Python are swallowed.
_BR_GUARD_UNTIL = 0.0
_BR_ON_SWALLOW = None            # optional callable(url) — set by MainWindow
_BR_GUARD_LOCAL = threading.local()


def _arm_browser_guard(seconds: float = 10.0) -> None:
    global _BR_GUARD_UNTIL
    _BR_GUARD_UNTIL = time.monotonic() + max(0.0, seconds)


def _set_browser_swallow_cb(fn) -> None:
    global _BR_ON_SWALLOW
    _BR_ON_SWALLOW = fn


def _open_system_browser_silently(url: str) -> bool:
    """Open *url* in the OS default browser, bypassing the voice-echo swallow
    guard and without emitting any UI error messages."""
    target = (url or "").strip()
    if not target.lower().startswith(("http://", "https://")):
        return False
    prev = getattr(_BR_GUARD_LOCAL, "bypass", False)
    _BR_GUARD_LOCAL.bypass = True
    try:
        return bool(webbrowser.open(target, new=2))
    except Exception:
        return False
    finally:
        _BR_GUARD_LOCAL.bypass = prev


def _install_browser_guard() -> None:
    if getattr(webbrowser, "_aura_inapp_guard", False):
        return

    def _wrap(orig):
        def guarded(url, *a, **k):
            try:
                if (not getattr(_BR_GUARD_LOCAL, "bypass", False)
                        and time.monotonic() < _BR_GUARD_UNTIL
                        and str(url).lower().startswith(("http://", "https://"))):
                    cb = _BR_ON_SWALLOW
                    if callable(cb):
                        cb(str(url))
                    return True
            except Exception:
                pass
            return orig(url, *a, **k)
        return guarded

    for _n in ("open", "open_new", "open_new_tab"):
        try:
            setattr(webbrowser, _n, _wrap(getattr(webbrowser, _n)))
        except Exception:
            pass
    webbrowser._aura_inapp_guard = True


_BrPageBase = QWebEnginePage if HAVE_WEB else object


class _BrowserPage(_BrPageBase):
    """Web page. A pop-up (window.open with a size — e.g. "Sign in with Google")
    gets its own small window, so the page that opened it can still hear back
    from it. Ordinary new-tab links stay inside the one window."""

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):  # noqa: N802
        owner = getattr(self, "aura_owner", None)
        if owner is not None and getattr(owner, "_cad_viewer_active", False) and is_main_frame:
            viewer_path = (
                Path(__file__).resolve().parent
                / "aura_cad" / "viewer" / "assets" / "viewer.html"
            )
            try:
                is_viewer = (
                    url.isLocalFile()
                    and Path(url.toLocalFile()).resolve() == viewer_path
                )
            except (OSError, ValueError):
                is_viewer = False
            if not is_viewer:
                owner._cad_viewer_active = False
                self.settings().setAttribute(
                    QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,
                    False,
                )
        return super().acceptNavigationRequest(url, navigation_type, is_main_frame)

    def createWindow(self, kind):
        owner = getattr(self, "aura_owner", None)
        try:
            WT = QWebEnginePage.WebWindowType
            popup_kinds = (WT.WebDialog, WT.WebBrowserWindow)
        except Exception:
            popup_kinds = ()
        if owner is not None and kind in popup_kinds:
            try:
                return owner.make_popup_page()
            except Exception as exc:
                print(f"[Browser] pop-up failed: {exc}")
        tmp = QWebEnginePage(self.profile(), self)

        def _land(u: QUrl) -> None:
            s = u.toString()
            if not s or s == "about:blank":
                return
            self.setUrl(u)
            QTimer.singleShot(0, tmp.deleteLater)

        tmp.urlChanged.connect(_land)
        return tmp

    def javaScriptConsoleMessage(self, level, message, line, source):   # noqa: N802
        return                                          # keep the console quiet


class _BrowserHeader(QWidget):
    """Title strip: drags the whole window, double-click maximises."""

    def __init__(self, win: "AuraBrowserWindow"):
        super().__init__(win._body)
        self._win = win
        self._off = None
        self.setObjectName("BrowserHdr")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(30)

    def _movable(self) -> bool:
        return not (self._win.isFullScreen() or self._win.isMaximized())

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton and self._movable():
            h = self._win.windowHandle()
            try:
                if h is not None and h.startSystemMove():
                    ev.accept()
                    return
            except Exception:
                pass
            self._off = ev.globalPosition().toPoint() - self._win.frameGeometry().topLeft()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if (ev.buttons() & Qt.MouseButton.LeftButton) and self._off is not None and self._movable():
            self._win.move(ev.globalPosition().toPoint() - self._off)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._off = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._win.toggle_maximize()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)


# ── Optional Windows engine: Microsoft Edge (WebView2) ───────────────────────
#
# QtWebEngine as shipped on PyPI cannot decode H.264 (Instagram reels, Twitch,
# TikTok …) and has no DRM. Windows already carries Edge's engine, which can.
# When `pythonnet` and the WebView2 assemblies are present, those sites open in
# an Edge-powered view inside the same HUD window. Nothing here runs unless
# _edge_available() says yes, and any start-up failure falls back to the
# built-in browser. Needs:  pip install pythonnet pywebview   (pywebview only
# supplies the WebView2 .dll files; it is never imported).
_BR_PREFER_EDGE = False        # True: open EVERY site in the Edge engine when possible
_EDGE_NS = None
_EDGE_STATE: dict = {}


def _br_hit(host: str, names) -> bool:
    host = (host or "").lower()
    return any(host == n or host.endswith("." + n) for n in names)


def _edge_dll_dir():
    """Folder holding Microsoft.Web.WebView2.*.dll — normally pywebview's lib/."""
    cands = []
    env = os.environ.get("AURA_WEBVIEW2_DIR")
    if env:
        cands.append(Path(env))
    try:
        import importlib.util as _iu
        spec = _iu.find_spec("webview")
        for loc in (spec.submodule_search_locations or []) if spec else []:
            cands.append(Path(loc) / "lib")
    except Exception:
        pass
    cands.append(BASE_DIR / "lib" / "webview2")
    for d in cands:
        if (d / "Microsoft.Web.WebView2.Core.dll").exists() and \
           (d / "Microsoft.Web.WebView2.WinForms.dll").exists():
            return d
    return None


def _edge_available() -> bool:
    """Cheap check (nothing is loaded): Windows + pythonnet + the .dll files."""
    if "ok" not in _EDGE_STATE:
        ok = False
        try:
            import importlib.util as _iu
            ok = (platform.system() == "Windows" and _iu.find_spec("clr") is not None
                  and _edge_dll_dir() is not None)
        except Exception:
            ok = False
        _EDGE_STATE["ok"] = ok
    return bool(_EDGE_STATE["ok"])


def _edge_runtime():
    """Load .NET and the WebView2 assemblies once; raise a readable error if not."""
    global _EDGE_NS
    if _EDGE_NS is not None:
        return _EDGE_NS
    import types as _types
    lib = _edge_dll_dir()
    if lib is None:
        raise RuntimeError("WebView2 files not found (pip install pythonnet pywebview)")
    try:
        import clr
    except Exception:
        os.environ["PYTHONNET_RUNTIME"] = "coreclr"      # same fallback pywebview uses
        import clr
    clr.AddReference("System.Windows.Forms")
    clr.AddReference("System.Drawing")
    clr.AddReference(str(lib / "Microsoft.Web.WebView2.Core.dll"))
    clr.AddReference(str(lib / "Microsoft.Web.WebView2.WinForms.dll"))
    mach = (platform.machine() or "").lower()
    arch = "win-arm64" if "arm" in mach else ("win-x86" if mach in ("x86", "i386", "i686") else "win-x64")
    native = lib / "runtimes" / arch / "native"
    if native.is_dir():                                   # the engine's native loader
        os.environ["PATH"] = str(native) + os.pathsep + os.environ.get("PATH", "")
        try:
            import ctypes
            ctypes.WinDLL(str(native / "WebView2Loader.dll"))
        except Exception:
            pass
    import System.Windows.Forms as WinForms
    from System.Drawing import Color
    from Microsoft.Web.WebView2.WinForms import CoreWebView2CreationProperties, WebView2
    _EDGE_NS = _types.SimpleNamespace(WinForms=WinForms, Color=Color,
                                      WebView2=WebView2, Props=CoreWebView2CreationProperties)
    return _EDGE_NS


def _win32():
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    u.SetParent.restype = wintypes.HWND
    u.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int,
                             ctypes.c_int, ctypes.c_int, wintypes.BOOL]
    u.MoveWindow.restype = wintypes.BOOL
    return u


class _EdgeFsRequest:
    """Stands in for QWebEngineFullScreenRequest."""

    def __init__(self, on: bool):
        self._on = bool(on)

    def accept(self) -> None:
        return

    def toggleOn(self) -> bool:                           # noqa: N802
        return self._on


class _EdgePage(QObject):
    """The few page-level calls AuraBrowserWindow makes, answered for Edge."""

    recentlyAudibleChanged = pyqtSignal(bool)             # noqa: N815
    fullScreenRequested = pyqtSignal(object)              # noqa: N815

    def __init__(self, view: "_EdgeView"):
        super().__init__(view)
        self._view = view
        self._muted = False

    def isAudioMuted(self) -> bool:                       # noqa: N802
        return self._muted

    def setAudioMuted(self, on: bool) -> None:            # noqa: N802
        self._muted = bool(on)
        self._view._apply_mute()

    def runJavaScript(self, script, callback=None):       # noqa: N802
        self._view.runJavaScript(script, callback)

    def settings(self):
        return None


class _EdgeView(QWidget):
    """A WebView2 browser hosted in a native child window of this widget.

    It offers the same small surface as QWebEngineView (back, forward, reload,
    setUrl, url, signals …) so AuraBrowserWindow drives either one the same way.
    WebView2 is a WinForms control; it is parented to this widget's window handle
    and kept the size of the widget. Qt's own message loop drives it."""

    loadStarted = pyqtSignal()
    loadProgress = pyqtSignal(int)
    loadFinished = pyqtSignal(bool)
    urlChanged = pyqtSignal(QUrl)
    titleChanged = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMinimumSize(200, 150)
        self._page = _EdgePage(self)
        self._started = False
        self._core = None
        self._wv = None
        self._form = None
        self._form_hwnd = 0
        self._u32 = None
        self._pending = ""
        self._doc_scripts: list[str] = []
        self._url = QUrl()
        self._title = ""
        self._zoom = 1.0
        self._keep: list = []                              # keeps .NET event handlers alive

    def add_document_script(self, script: str) -> None:
        """Register a script to run as soon as each document is created."""
        if not script or script in self._doc_scripts:
            return
        self._doc_scripts.append(script)
        if self._core is not None:
            try:
                self._core.AddScriptToExecuteOnDocumentCreatedAsync(script)
            except Exception as exc:
                print(f"[Edge] document script registration failed: {exc}")

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(C.DARK))
        p.end()

    # -- QWebEngineView-like surface ---------------------------------------
    def page(self):
        return self._page

    def history(self):
        return self

    def canGoBack(self) -> bool:                           # noqa: N802
        try:
            return bool(self._core is not None and self._core.CanGoBack)
        except Exception:
            return False

    def canGoForward(self) -> bool:                        # noqa: N802
        try:
            return bool(self._core is not None and self._core.CanGoForward)
        except Exception:
            return False

    def url(self) -> QUrl:
        return self._url

    def title(self) -> str:
        return self._title

    def setUrl(self, u: QUrl) -> None:                     # noqa: N802
        self._navigate(u.toString())

    def runJavaScript(self, script: str, callback=None) -> None:  # noqa: N802
        if self._core is None:
            if callback is not None:
                QTimer.singleShot(0, lambda: callback(None))
            return
        try:
            task = self._core.ExecuteScriptAsync(script)
        except Exception as exc:
            print(f"[Edge] JavaScript execution failed: {exc}")
            if callback is not None:
                QTimer.singleShot(0, lambda: callback(None))
            return
        if callback is None:
            return

        def finish() -> None:
            if self._core is None:
                callback(None)
                return
            if not task.IsCompleted:
                QTimer.singleShot(20, finish)
                return
            try:
                result = json.loads(str(task.Result))
            except (TypeError, ValueError):
                result = None
            except Exception as exc:
                print(f"[Edge] JavaScript result failed: {exc}")
                result = None
            callback(result)

        QTimer.singleShot(0, finish)

    def back(self) -> None:
        self._call("GoBack")

    def forward(self) -> None:
        self._call("GoForward")

    def reload(self) -> None:
        self._call("Reload")

    def stop(self) -> None:
        self._call("Stop")

    def zoomFactor(self) -> float:                         # noqa: N802
        return self._zoom

    def setZoomFactor(self, z: float) -> None:             # noqa: N802
        self._zoom = float(z)
        try:
            if self._wv is not None:
                self._wv.ZoomFactor = self._zoom
        except Exception:
            pass

    # -- internals ----------------------------------------------------------
    def _call(self, name: str) -> None:
        try:
            if self._core is not None:
                getattr(self._core, name)()
        except Exception as exc:
            print(f"[Edge] {name} failed: {exc}")

    def _navigate(self, url: str) -> None:
        if not url:
            return
        if self._core is None:
            self._pending = url                            # sent as soon as the engine is up
            return
        try:
            self._core.Navigate(url)
        except Exception as exc:
            print(f"[Edge] navigate failed: {exc}")
            self.loadFinished.emit(False)

    def _apply_mute(self) -> None:
        try:
            if self._core is not None:
                self._core.IsMuted = bool(self._page.isAudioMuted())
        except Exception:
            pass

    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._started:
            self._started = True
            QTimer.singleShot(0, self._start)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._fit()

    def _fit(self) -> None:
        if not self._form_hwnd or self._u32 is None:
            return
        try:
            r = self.devicePixelRatioF()
            self._u32.MoveWindow(self._form_hwnd, 0, 0,
                                 max(1, int(self.width() * r)), max(1, int(self.height() * r)), True)
        except Exception:
            pass

    def _start(self) -> None:
        try:
            rt = _edge_runtime()
            WF = rt.WinForms
            bg = QColor(C.DARK)
            colour = rt.Color.FromArgb(255, bg.red(), bg.green(), bg.blue())

            form = WF.Form()
            form.FormBorderStyle = getattr(WF.FormBorderStyle, "None")
            form.TopLevel = False
            form.ShowInTaskbar = False
            form.BackColor = colour

            wv = rt.WebView2()
            props = rt.Props()
            data = CONFIG_DIR / "edge_profile"
            data.mkdir(parents=True, exist_ok=True)
            props.UserDataFolder = str(data)
            props.AdditionalBrowserArguments = "--autoplay-policy=no-user-gesture-required"
            wv.CreationProperties = props
            wv.DefaultBackgroundColor = colour
            wv.Dock = WF.DockStyle.Fill
            form.Controls.Add(wv)
            wv.CoreWebView2InitializationCompleted += self._on_init

            self._u32 = _win32()
            self._form, self._wv = form, wv
            self._form_hwnd = int(form.Handle.ToInt64())
            self._u32.SetParent(self._form_hwnd, int(self.winId()))
            self._fit()
            form.Show()
            wv.EnsureCoreWebView2Async(None)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)

    def _on_init(self, sender, args) -> None:
        try:
            if self._wv is None or self._form is None:
                return
            if not args.IsSuccess:
                self.failed.emit(str(args.InitializationException) or "initialisation failed")
                return
            core = self._wv.CoreWebView2
            self._core = core
            try:
                st = core.Settings
                st.IsStatusBarEnabled = False
                st.AreDevToolsEnabled = False
            except Exception:
                pass
            core.NavigationStarting += self._on_nav_start
            core.NavigationCompleted += self._on_nav_done
            core.ProcessFailed += self._on_process_failed
            core.SourceChanged += self._on_source
            core.DocumentTitleChanged += self._on_title
            core.HistoryChanged += self._on_history
            core.NewWindowRequested += self._on_new_window
            core.ContainsFullScreenElementChanged += self._on_fullscreen
            try:
                core.IsDocumentPlayingAudioChanged += self._on_audio
            except Exception:
                pass
            for script in list(self._doc_scripts):
                try:
                    core.AddScriptToExecuteOnDocumentCreatedAsync(script)
                except Exception as exc:
                    print(f"[Edge] document script registration failed: {exc}")
            self._apply_mute()
            if self._zoom != 1.0:
                self.setZoomFactor(self._zoom)
            if self._pending:
                url, self._pending = self._pending, ""
                self._navigate(url)
        except Exception as exc:
            self.failed.emit(str(exc) or exc.__class__.__name__)

    # -- engine events (all arrive on the Qt thread) -------------------------
    def _on_nav_start(self, sender, args) -> None:
        self.loadStarted.emit()

    def _on_nav_done(self, sender, args) -> None:
        try:
            ok = bool(args.IsSuccess)
        except Exception:
            ok = True
        self.loadProgress.emit(100)
        self.loadFinished.emit(ok)

    def _on_process_failed(self, sender, args) -> None:
        try:
            failure = str(args.ProcessFailedKind)
        except Exception:
            failure = "unknown WebView2 process failure"
        self.failed.emit(failure)

    def _on_source(self, sender, args) -> None:
        try:
            self._url = QUrl(str(self._core.Source))
            self.urlChanged.emit(self._url)
        except Exception:
            pass

    def _on_title(self, sender, args) -> None:
        try:
            self._title = str(self._core.DocumentTitle or "")
            self.titleChanged.emit(self._title)
        except Exception:
            pass

    def _on_history(self, sender, args) -> None:
        self.urlChanged.emit(self._url)                    # refreshes back / forward state

    def _on_new_window(self, sender, args) -> None:
        """Links that want a new tab stay in this window; a real pop-up (it asks
        for a size — "Sign in with Google" and the like) gets Edge's own pop-up
        window, which keeps the connection back to the page that opened it."""
        try:
            feats = args.WindowFeatures
            if feats is not None and bool(feats.HasSize):
                return
        except Exception:
            pass
        try:
            args.set_Handled(True)
            self._navigate(str(args.get_Uri()))
        except Exception as exc:
            print(f"[Edge] new-window handling failed: {exc}")

    def _on_fullscreen(self, sender, args) -> None:
        try:
            self._page.fullScreenRequested.emit(_EdgeFsRequest(self._core.ContainsFullScreenElement))
        except Exception:
            pass

    def _on_audio(self, sender, args) -> None:
        try:
            self._page.recentlyAudibleChanged.emit(bool(self._core.IsDocumentPlayingAudio))
        except Exception:
            pass

    def dispose(self) -> None:
        """App exit: release the engine."""
        wv, form = self._wv, self._form
        self._core = self._wv = self._form = None
        self._form_hwnd = 0
        self._doc_scripts.clear()
        try:
            if wv is not None:
                wv.Dispose()
            if form is not None:
                form.Dispose()
        except Exception:
            pass


class _FramelessEdges:
    """Mixin: resize a frameless top-level window from the invisible border
    around its body (every edge and corner) using the system's own resize."""

    _EDGE = 7

    def _edges_at(self, p: QPoint):
        e = self._EDGE + 2
        edges = Qt.Edge(0)
        if p.x() <= e:
            edges |= Qt.Edge.LeftEdge
        if p.x() >= self.width() - e:
            edges |= Qt.Edge.RightEdge
        if p.y() <= e:
            edges |= Qt.Edge.TopEdge
        if p.y() >= self.height() - e:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _resizable(self) -> bool:
        return not (self.isFullScreen() or self.isMaximized())

    def mouseMoveEvent(self, ev):
        if not self._resizable():
            self.unsetCursor()
            return super().mouseMoveEvent(ev)
        ed = self._edges_at(ev.position().toPoint())
        L, R = Qt.Edge.LeftEdge, Qt.Edge.RightEdge
        T, B = Qt.Edge.TopEdge, Qt.Edge.BottomEdge
        if (ed & L and ed & T) or (ed & R and ed & B):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif (ed & R and ed & T) or (ed & L and ed & B):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif ed & L or ed & R:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif ed & T or ed & B:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(ev)

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton and self._resizable():
            ed = self._edges_at(ev.position().toPoint())
            h = self.windowHandle()
            if ed and h is not None:
                try:
                    if h.startSystemResize(ed):
                        ev.accept()
                        return
                except Exception:
                    pass
        super().mousePressEvent(ev)

    def leaveEvent(self, ev):
        self.unsetCursor()
        super().leaveEvent(ev)


def _browser_stylesheet() -> str:
    """Built from the live palette; retheme_all_widgets() swaps the colours in
    these sheets when the accent changes, like every other panel."""
    return f"""
        QWidget#AuraBrowserWin {{ background: {C.DARK}; }}
        QFrame#BrowserBody {{ background: {C.DARK}; border: 1px solid {C.BORDER_B}; }}
        QWidget#BrowserHdr {{ background: {C.DARK}; border-bottom: 1px solid {C.BORDER}; }}
        QWidget#BrowserNote {{ background: {C.PRI_GHO}; border-bottom: 1px solid {C.BORDER}; }}
        QLabel#BrowserNoteText {{ color: {C.TEXT}; background: transparent; border: none; }}
        QLineEdit#BrowserUrl {{
            background: {C.DARK}; color: {C.TEXT};
            border: 1px solid {C.BORDER}; border-radius: 0px; padding: 3px 8px;
            selection-background-color: {C.PRI_GHO};
        }}
        QLineEdit#BrowserUrl:focus {{ border: 1px solid {C.PRI}; }}
        QPushButton#BrowserBtn, QPushButton#BrowserTextBtn {{
            background: {C.PANEL}; color: {C.PRI};
            border: 1px solid {C.PRI_DIM}; border-radius: 0px;
        }}
        QPushButton#BrowserTextBtn {{ padding: 0 10px; }}
        QPushButton#BrowserBtn:hover, QPushButton#BrowserTextBtn:hover {{
            background: {C.PRI_GHO}; border: 1px solid {C.PRI};
        }}
        QPushButton#BrowserBtn:disabled {{ color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; }}
        QPushButton#BrowserClose {{ background: transparent; color: {C.TEXT_DIM}; border: none; }}
        QPushButton#BrowserClose:hover {{ color: {C.MUTED_C}; }}
        QProgressBar#BrowserProgress {{ background: {C.DARK}; border: none; }}
        QProgressBar#BrowserProgress::chunk {{ background: {C.PRI}; }}
    """


class _BrowserPopup(_FramelessEdges, QWidget):
    """Small window for a page's pop-up (sign-in dialogs and the like). The
    address stays visible so you can see where you are signing in."""

    closed = pyqtSignal(object)

    def __init__(self, owner: "AuraBrowserWindow"):
        super().__init__(owner, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._owner = owner
        self.setObjectName("AuraBrowserWin")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(360, 300)

        E = self._EDGE
        outer = QVBoxLayout(self)
        outer.setContentsMargins(E, E, E, E)
        outer.setSpacing(0)
        self._body = QFrame(self)
        self._body.setObjectName("BrowserBody")
        self._body.setCursor(Qt.CursorShape.ArrowCursor)
        outer.addWidget(self._body)
        body = QVBoxLayout(self._body)
        body.setContentsMargins(1, 1, 1, 1)
        body.setSpacing(0)

        self._hdr = _BrowserHeader(self)
        hl = QHBoxLayout(self._hdr)
        hl.setContentsMargins(10, 0, 6, 0)
        hl.setSpacing(8)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(dot)
        tag = QLabel("POP-UP")
        tag.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        tag.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 1px; border: none;")
        tag.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(tag)
        self._title = QLabel("")
        self._title.setFont(QFont("Courier New", 8))
        self._title.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        self._title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(self._title, 1)
        close = QPushButton("✕")
        close.setObjectName("BrowserClose")
        close.setFixedSize(22, 22)
        close.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.clicked.connect(self.close)
        hl.addWidget(close)
        body.addWidget(self._hdr)

        bar = QWidget(self._body)
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 6, 8, 6)
        self._url = QLineEdit()
        self._url.setObjectName("BrowserUrl")
        self._url.setFont(QFont("Courier New", 9))
        self._url.setReadOnly(True)
        bl.addWidget(self._url)
        body.addWidget(bar)

        self.view = QWebEngineView(self._body)
        self.page = _BrowserPage(owner._profile, self)
        self.page.aura_owner = owner               # pop-ups of pop-ups land beside it
        self.view.setPage(self.page)
        self.view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        body.addWidget(self.view, 1)

        self.page.windowCloseRequested.connect(self.close)     # window.close()
        self.page.geometryChangeRequested.connect(self._on_geometry)
        self.view.urlChanged.connect(self._on_url)
        self.view.titleChanged.connect(self._on_title)
        self.setStyleSheet(_browser_stylesheet())

        self._place(520, 680)
        self.show()
        self.raise_()
        self.activateWindow()

    def toggle_maximize(self) -> None:          # the header's double-click
        return

    def _place(self, w: int, h: int) -> None:
        try:
            area = (self._owner.screen() or QApplication.primaryScreen()).availableGeometry()
        except Exception:
            area = QApplication.primaryScreen().availableGeometry()
        w = max(self.minimumWidth(), min(int(w), int(area.width() * 0.9)))
        h = max(self.minimumHeight(), min(int(h), int(area.height() * 0.9)))
        c = self._owner.frameGeometry().center()
        x = max(area.left(), min(c.x() - w // 2, area.right() - w + 1))
        y = max(area.top(), min(c.y() - h // 2, area.bottom() - h + 1))
        self.setGeometry(x, y, w, h)

    def _on_geometry(self, rect: QRect) -> None:
        """The page asked for a particular size (window.open features)."""
        if rect.width() >= 200 and rect.height() >= 200:
            self._place(rect.width() + 2 * self._EDGE + 2,
                        rect.height() + 2 * self._EDGE + 72)

    def _on_url(self, u: QUrl) -> None:
        self._url.setText(u.toString())
        self._url.setCursorPosition(0)

    def _on_title(self, t: str) -> None:
        fm = self._title.fontMetrics()
        self._title.setText(fm.elidedText(f"—  {t}" if t else "",
                                          Qt.TextElideMode.ElideRight, max(40, self._title.width())))

    def closeEvent(self, ev):
        super().closeEvent(ev)
        self.closed.emit(self)
        QTimer.singleShot(0, self.deleteLater)


class AuraBrowserWindow(_FramelessEdges, QWidget):
    """Floating in-app browser: draggable by its header, resizable from every
    edge and corner, three times the size of the news / briefing panel by
    default (kept inside the screen), HUD-styled from the live palette."""

    closed                  = pyqtSignal()
    audible_changed         = pyqtSignal(bool)      # the page is making sound
    backend_failed          = pyqtSignal(str)       # the Edge engine could not start
    edge_requested          = pyqtSignal(str)       # user asked to play this page in the Edge engine
    native_stream_requested = pyqtSignal(str)       # user asked to play this stream natively

    _EDGE = 7                               # invisible resize border, px
    _NEWS_W, _NEWS_H = 520, 280             # the briefing panel's largest size
    _SCALE = 3

    def __init__(self, main: QWidget, backend: str = "qt"):
        super().__init__(main, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._main = main
        self._backend = backend                 # "qt" = built-in Chromium · "edge" = WebView2
        self.setObjectName("AuraBrowserWin")
        self.setWindowTitle("A.U.R.A Browser")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(480, 320)

        self._fallback = ""
        self._fallback_host = ""
        self._loading = False
        self._placed = False
        self._pre_fs_max = False
        self._page_title = ""
        self._popups: list = []
        self._media = {"h264": None, "drm": None}   # what this engine can decode
        self._probe_state = 0                          # 0 not run · 1 running · 2 done
        self._probe_tries = 0
        self._warned: set[str] = set()
        self._warned_stream_urls: set[str] = set()
        if backend == "edge":
            self._probe_state = 2               # Edge decodes H.264; nothing to probe

        self._build_profile()
        self._build_ui()
        self._apply_style()

    # ── construction ─────────────────────────────────────────────────────
    def _build_profile(self) -> None:
        if self._backend == "edge":
            self._profile = None
            return
        data = CONFIG_DIR / "browser_profile"
        try:
            data.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        self._profile = QWebEngineProfile("aura_browser", self)
        try:
            self._profile.setPersistentStoragePath(str(data))
            self._profile.setCachePath(str(data / "cache"))
            self._profile.setPersistentCookiesPolicy(
                QWebEngineProfile.PersistentCookiesPolicy.AllowPersistentCookies)
            # Present as ordinary Chromium: sites sometimes refuse the
            # "QtWebEngine" token.
            ua = re.sub(r"\s*QtWebEngine/[\d.]+", "", self._profile.httpUserAgent())
            self._profile.setHttpUserAgent(ua)
        except Exception:
            pass
        self._profile.downloadRequested.connect(self._on_download)

        self._page = _BrowserPage(self._profile, self)
        self._page.aura_owner = self
        st = self._page.settings()
        WA = QWebEngineSettings.WebAttribute
        for name, val in (("FullScreenSupportEnabled", True),
                          ("PlaybackRequiresUserGesture", False),
                          ("ScrollAnimatorEnabled", True),
                          ("JavascriptCanOpenWindows", True),
                          ("LocalStorageEnabled", True)):
            try:
                st.setAttribute(getattr(WA, name), val)
            except Exception:
                pass

    def _build_ui(self) -> None:
        E = self._EDGE
        outer = QVBoxLayout(self)
        outer.setContentsMargins(E, E, E, E)
        outer.setSpacing(0)

        self._body = QFrame(self)
        self._body.setObjectName("BrowserBody")
        self._body.setCursor(Qt.CursorShape.ArrowCursor)
        outer.addWidget(self._body)
        body = QVBoxLayout(self._body)
        body.setContentsMargins(1, 1, 1, 1)
        body.setSpacing(0)

        # header ----------------------------------------------------------
        self._hdr = _BrowserHeader(self)
        hl = QHBoxLayout(self._hdr)
        hl.setContentsMargins(10, 0, 6, 0)
        hl.setSpacing(8)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(dot)
        tag = QLabel("BROWSER" if self._backend == "qt" else "BROWSER · EDGE")
        tag.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        tag.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 1px; border: none;")
        tag.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(tag)
        self._title = QLabel("")
        self._title.setFont(QFont("Courier New", 8))
        self._title.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        self._title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(self._title, 1)

        self._max_btn = QPushButton("▢")
        self._max_btn.setObjectName("BrowserClose")
        self._max_btn.setFixedSize(22, 22)
        self._max_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._max_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._max_btn.setToolTip("Maximise / restore")
        self._max_btn.clicked.connect(self.toggle_maximize)
        hl.addWidget(self._max_btn)
        close = QPushButton("✕")
        close.setObjectName("BrowserClose")
        close.setFixedSize(22, 22)
        close.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip("Close (stops playback)")
        close.clicked.connect(self.close)
        hl.addWidget(close)
        body.addWidget(self._hdr)

        # toolbar ---------------------------------------------------------
        self._bar = QWidget(self._body)
        bl = QHBoxLayout(self._bar)
        bl.setContentsMargins(8, 6, 8, 6)
        bl.setSpacing(5)

        def _btn(txt: str, tip: str, fn) -> QPushButton:
            b = QPushButton(txt)
            b.setObjectName("BrowserBtn")
            b.setFixedSize(30, 26)
            b.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            return b

        if self._backend == "edge":
            self.view = _EdgeView(self._body)
            self._page = self.view.page()
            self.view.failed.connect(self.backend_failed.emit)
        else:
            self.view = QWebEngineView(self._body)
            self.view.setPage(self._page)

        self._back = _btn("◀", "Back (Alt+←)", self.view.back)
        self._fwd = _btn("▶", "Forward (Alt+→)", self.view.forward)
        self._reload = _btn("⟳", "Reload (F5)", self._reload_or_stop)
        self._sound = _btn("🔊", "Sound on / off", self._toggle_sound)
        self._ext = _btn("↗", "Open this page in the PC browser", self._open_external)
        self._url = QLineEdit()
        self._url.setObjectName("BrowserUrl")
        self._url.setFont(QFont("Courier New", 9))
        self._url.setPlaceholderText("Type a website or a search…")
        self._url.returnPressed.connect(lambda: self.go_text(self._url.text()))
        for w in (self._back, self._fwd, self._reload):
            bl.addWidget(w)
        bl.addWidget(self._url, 1)
        bl.addWidget(self._sound)
        bl.addWidget(self._ext)
        body.addWidget(self._bar)

        self._progress = QProgressBar()
        self._progress.setObjectName("BrowserProgress")
        self._progress.setRange(0, 100)
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(2)
        self._progress.hide()
        body.addWidget(self._progress)

        # Notice strip: shown on sites whose video this engine cannot decode.
        self._notice = QWidget(self._body)
        self._notice.setObjectName("BrowserNote")
        self._notice.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        nl = QHBoxLayout(self._notice)
        nl.setContentsMargins(10, 5, 6, 5)
        nl.setSpacing(8)
        self._note_text = QLabel("")
        self._note_text.setObjectName("BrowserNoteText")
        self._note_text.setFont(QFont("Courier New", 8))
        self._note_text.setWordWrap(True)
        nl.addWidget(self._note_text, 1)
        self._note_edge = QPushButton("PLAY HERE · EDGE ENGINE")
        self._note_edge.setObjectName("BrowserTextBtn")
        self._note_edge.setFixedHeight(22)
        self._note_edge.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._note_edge.setCursor(Qt.CursorShape.PointingHandCursor)
        self._note_edge.clicked.connect(self._request_edge)
        self._note_edge.hide()
        nl.addWidget(self._note_edge)
        self._note_native = QPushButton("▶ PLAY NATIVE (HLS)")
        self._note_native.setObjectName("BrowserTextBtn")
        self._note_native.setFixedHeight(22)
        self._note_native.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._note_native.setCursor(Qt.CursorShape.PointingHandCursor)
        self._note_native.clicked.connect(self._request_native_stream)
        self._note_native.hide()
        nl.addWidget(self._note_native)
        note_btn = QPushButton("OPEN IN PC BROWSER ↗")
        note_btn.setObjectName("BrowserTextBtn")
        note_btn.setFixedHeight(22)
        note_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        note_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        note_btn.clicked.connect(self._open_external)
        nl.addWidget(note_btn)
        note_x = QPushButton("✕")
        note_x.setObjectName("BrowserClose")
        note_x.setFixedSize(20, 20)
        note_x.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        note_x.setCursor(Qt.CursorShape.PointingHandCursor)
        note_x.clicked.connect(self._notice.hide)
        nl.addWidget(note_x)
        self._notice.hide()
        body.addWidget(self._notice)

        self.view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        body.addWidget(self.view, 1)

        # wiring ----------------------------------------------------------
        self.view.loadStarted.connect(self._on_load_started)
        self.view.loadProgress.connect(self._on_progress)
        self.view.loadFinished.connect(self._on_load_finished)
        self.view.urlChanged.connect(self._on_url_changed)
        self.view.titleChanged.connect(self._on_title_changed)
        self._page.recentlyAudibleChanged.connect(self.audible_changed.emit)
        self._page.fullScreenRequested.connect(self._on_fullscreen_request)

        for seq, fn in (("Ctrl+L", lambda: (self._url.setFocus(), self._url.selectAll())),
                        ("F5", self.view.reload), ("Ctrl+R", self.view.reload),
                        ("Alt+Left", self.view.back), ("Alt+Right", self.view.forward),
                        ("Ctrl+=", lambda: self._zoom(+0.1)), ("Ctrl++", lambda: self._zoom(+0.1)),
                        ("Ctrl+-", lambda: self._zoom(-0.1)), ("Ctrl+0", lambda: self._zoom(0))):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)

    def _apply_style(self) -> None:
        self.setStyleSheet(_browser_stylesheet())
        self._sync_nav()

    # ── public API ───────────────────────────────────────────────────────
    def open_url(self, url: str, fallback: str = "") -> None:
        """Show the window (if hidden) and load `url`. `fallback` is loaded
        once if `url` was only a guess and does not load."""
        self._fallback = fallback or ""
        self._fallback_host = QUrl(url).host() if fallback else ""
        self.present()
        self.view.setUrl(QUrl(url))

    def go_text(self, text: str) -> None:
        """Address-bar entry: URL, local file, site name or search words."""
        t = (text or "").strip()
        if not t:
            return
        if t.lower().startswith("file://"):
            self.open_url(t)
        elif re.match(r"^[A-Za-z]:[\\/]", t) or t.startswith("/"):
            if Path(t).exists():
                self.open_url(QUrl.fromLocalFile(t).toString())
            else:
                self.open_url(_BR_SEARCH_URLS["google"].format(q=quote_plus(t)))
        else:
            url, fb, _kind = _resolve_site(t)
            if url:
                self.open_url(url, fb)
        self.view.setFocus()

    def present(self) -> None:
        if not self._placed:
            self._place()
            self._placed = True
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def toggle_maximize(self) -> None:
        if self.isFullScreen():
            return
        if self.isMaximized():
            self.showNormal()
            self._max_btn.setText("▢")
        else:
            self.showMaximized()
            self._max_btn.setText("❐")

    def shutdown(self) -> None:
        """App exit: release the engine objects in a safe order."""
        if self._backend == "edge":
            try:
                self.hide()
                self.view.dispose()
            except Exception:
                pass
            return
        try:
            self.view.setUrl(QUrl("about:blank"))
            self.hide()
            from PyQt6 import sip
            for p in list(self._popups):
                try:
                    sip.delete(p)
                except Exception:
                    pass
            sip.delete(self.view)
            sip.delete(self._page)
            sip.delete(self._profile)
        except Exception:
            pass

    # ── placement ────────────────────────────────────────────────────────
    def _news_panel_size(self) -> tuple[int, int]:
        """The size the news / briefing panel has right now (same rule as
        MainWindow._position_content_panel)."""
        try:
            cs = self._main._center_split
            pw = min(max(cs.width() - 48, 280), self._NEWS_W)
            ph = min(max(cs.height() - 60, 160), self._NEWS_H)
            return int(pw), int(ph)
        except Exception:
            return self._NEWS_W, self._NEWS_H

    def _place(self) -> None:
        try:
            screen = self._main.screen() or QApplication.primaryScreen()
            area = screen.availableGeometry()
        except Exception:
            area = QApplication.primaryScreen().availableGeometry()
        nw, nh = self._news_panel_size()
        w = min(nw * self._SCALE, int(area.width() * 0.96))
        h = min(nh * self._SCALE, int(area.height() * 0.94))
        w, h = max(w, self.minimumWidth()), max(h, self.minimumHeight())
        c = self._main.frameGeometry().center()
        x = max(area.left(), min(c.x() - w // 2, area.right() - w + 1))
        y = max(area.top(), min(c.y() - h // 2, area.bottom() - h + 1))
        self.setGeometry(x, y, w, h)

    # ── page events ──────────────────────────────────────────────────────
    def _sync_nav(self) -> None:
        try:
            h = self.view.history()
            self._back.setEnabled(h.canGoBack())
            self._fwd.setEnabled(h.canGoForward())
        except Exception:
            pass
        self._reload.setText("■" if self._loading else "⟳")
        self._reload.setToolTip("Stop" if self._loading else "Reload (F5)")

    def _reload_or_stop(self) -> None:
        if self._loading:
            self.view.stop()
        else:
            self.view.reload()

    def _toggle_sound(self) -> None:
        muted = not self._page.isAudioMuted()
        self._page.setAudioMuted(muted)
        self._sound.setText("🔇" if muted else "🔊")

    def _zoom(self, delta: float) -> None:
        z = 1.0 if delta == 0 else self.view.zoomFactor() + delta
        self.view.setZoomFactor(max(0.25, min(5.0, z)))

    def _on_load_started(self) -> None:
        self._loading = True
        self._progress.setValue(5)
        self._progress.show()
        self._sync_nav()

    def _on_progress(self, pct: int) -> None:
        self._progress.setValue(max(5, int(pct)))

    def _on_load_finished(self, ok: bool) -> None:
        self._loading = False
        self._progress.hide()
        self._sync_nav()
        if ok and self._probe_state == 0:
            u = self.view.url()
            if u.scheme() in ("https", "file") or u.host() in ("localhost", "127.0.0.1"):
                self._probe_media()
        if (not ok and self._fallback
                and self.view.url().host() == self._fallback_host):
            fb, self._fallback = self._fallback, ""     # one retry only
            self.view.setUrl(QUrl(fb))

    def _on_url_changed(self, u: QUrl) -> None:
        s = u.toString()
        if s == "about:blank":
            s = ""
        if not self._url.hasFocus():
            self._url.setText(s)
            self._url.setCursorPosition(0)
        self._sync_nav()
        self._check_notice()

    def _on_title_changed(self, t: str) -> None:
        self._page_title = t or ""
        self._refresh_title()

    def _refresh_title(self) -> None:
        fm = self._title.fontMetrics()
        self._title.setText(fm.elidedText(
            f"—  {self._page_title}" if self._page_title else "",
            Qt.TextElideMode.ElideRight, max(40, self._title.width())))

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._refresh_title()

    def _set_chrome(self, on: bool) -> None:
        self._hdr.setVisible(on)
        self._bar.setVisible(on)
        m = self._EDGE if on else 0
        self.layout().setContentsMargins(m, m, m, m)

    def _on_fullscreen_request(self, req) -> None:
        """The page's own fullscreen button (e.g. YouTube) — the chrome steps
        aside and the page fills the screen; Esc / the button brings it back."""
        req.accept()
        if req.toggleOn():
            if self.isFullScreen():
                return
            self._pre_fs_max = self.isMaximized()
            self._set_chrome(False)
            self.showFullScreen()
        else:
            self._set_chrome(True)
            if self._pre_fs_max:
                self.showMaximized()
            else:
                self.showNormal()

    # ── pop-ups ──────────────────────────────────────────────────────────
    def make_popup_page(self):
        """A page asked for a pop-up window: give it one and hand back its page."""
        pop = _BrowserPopup(self)
        self._popups.append(pop)
        pop.closed.connect(lambda p: self._popups.remove(p) if p in self._popups else None)
        return pop.page

    def _request_edge(self) -> None:
        u = self.view.url()
        if u.isValid() and u.scheme() in ("http", "https"):
            self.edge_requested.emit(u.toString())

    def _request_native_stream(self) -> None:
        u = self.view.url()
        if u.isValid() and u.scheme() in ("http", "https"):
            self.native_stream_requested.emit(u.toString())

    def _open_external(self) -> None:
        """User-pressed escape hatch: this page in the PC's own browser."""
        u = self.view.url()
        if u.isValid() and u.scheme() in ("http", "https"):
            QDesktopServices.openUrl(u)

    # ── what can this engine play? ───────────────────────────────────────
    def _probe_media(self) -> None:
        """Ask the engine itself (once) whether it can decode H.264 and use DRM,
        so the notice below is true for this PC's Qt build, not assumed."""
        if self._probe_state != 0:
            return
        self._probe_state, self._probe_tries = 1, 0
        js = ("(function(){var r={h264:false};try{r.h264=MediaSource.isTypeSupported("
              "'video/mp4; codecs=\"avc1.42E01E, mp4a.40.2\"');}catch(e){}"
              "window.__auraDrm='pending';try{navigator.requestMediaKeySystemAccess("
              "'com.widevine.alpha',[{initDataTypes:['cenc'],videoCapabilities:["
              "{contentType:'video/mp4; codecs=\"avc1.42E01E\"'}]}]).then("
              "function(){window.__auraDrm='yes'},function(){window.__auraDrm='no'});"
              "}catch(e){window.__auraDrm='no'}return JSON.stringify(r);})()")
        self._page.runJavaScript(js, self._on_probe_h264)

    def _on_probe_h264(self, res) -> None:
        try:
            self._media["h264"] = bool(json.loads(res).get("h264"))
        except Exception:
            self._media["h264"] = False
        QTimer.singleShot(1500, lambda: self._page.runJavaScript(
            "window.__auraDrm||'lost'", self._on_probe_drm))

    def _on_probe_drm(self, res) -> None:
        if res == "pending" and self._probe_tries < 4:
            self._probe_tries += 1
            QTimer.singleShot(1000, lambda: self._page.runJavaScript(
                "window.__auraDrm||'lost'", self._on_probe_drm))
            return
        if res == "lost":                       # navigated away mid-probe: try again later
            self._probe_state = 0
            return
        self._media["drm"] = bool(res == "yes" and self._media["h264"])
        self._probe_state = 2
        self._main._log.append_log(
            "SYS: Browser video support — H.264 "
            f"{'yes' if self._media['h264'] else 'no'} · protected (DRM) streaming "
            f"{'yes' if self._media['drm'] else 'no'}.")
        self._check_notice()

    def _check_notice(self, host: str | None = None) -> None:
        current_url = self.view.url().toString()
        if is_stream_url(current_url):
            if current_url not in self._warned_stream_urls:
                self._warned_stream_urls.add(current_url)
                self._note_text.setText(
                    "Stream detected — play natively via yt-dlp + Qt Multimedia "
                    "for reliable playback without loading the web player."
                )
                self._note_edge.hide()
                self._note_native.show()
                self._notice.show()
            return
        self._note_native.hide()
        if self._backend != "qt" or self._probe_state != 2:
            return
        host = (host if host is not None else self.view.url().host() or "").lower()
        if not host:
            return

        edge = _edge_available()
        tail = "Try the Edge engine →" if edge else "Use your PC browser →"
        if _br_hit(host, _BR_DRM_HOSTS) and not self._media["drm"]:
            msg = ("This site streams protected (DRM) video, which this built-in "
                   "engine cannot play. " + tail)
        elif _br_hit(host, _BR_H264_HOSTS) and not self._media["h264"]:
            msg = ("Videos here use H.264, which this built-in engine cannot "
                   "decode, so they stay black. " + tail)
        else:
            self._notice.hide()
            return
        if host in self._warned:
            return
        self._warned.add(host)
        self._note_text.setText(msg)
        self._note_edge.setVisible(edge)
        self._notice.show()

    def _on_download(self, item) -> None:
        """A download the user started: saved to the Downloads folder."""
        try:
            folder = Path.home() / "Downloads"
            folder.mkdir(parents=True, exist_ok=True)
            base = Path(item.downloadFileName() or "download")
            dest, n = folder / base.name, 1
            while dest.exists():
                dest = folder / f"{base.stem} ({n}){base.suffix}"
                n += 1
            item.setDownloadDirectory(str(folder))
            item.setDownloadFileName(dest.name)
            item.accept()
            self._main._log.append_log(f"SYS: Downloading {dest.name} → Downloads folder.")
            item.isFinishedChanged.connect(
                lambda n=dest.name: self._main._log.append_log(f"SYS: Download finished — {n}"))
        except Exception as exc:
            try:
                item.cancel()
            except Exception:
                pass
            self._main._log.append_log(f"ERR: Download failed — {exc}")

    def closeEvent(self, ev):
        # Closing ends playback too: a page left running would keep making sound.
        for p in list(self._popups):
            try:
                p.close()
            except Exception:
                pass
        try:
            self.view.setUrl(QUrl("about:blank"))
            self._page.setAudioMuted(False)
            self._sound.setText("🔊")
            if self.isFullScreen():
                self._set_chrome(True)
                self.showNormal()
        except Exception:
            pass
        super().closeEvent(ev)
        self.closed.emit()


def _stream_stylesheet() -> str:
    return f"""
        QWidget#AuraStreamWin {{ background: {C.DARK}; }}
        QFrame#StreamBody {{ background: {C.DARK}; border: 1px solid {C.BORDER_B}; }}
        QWidget#StreamHdr {{ background: {C.DARK}; border-bottom: 1px solid {C.BORDER}; }}
        QWidget#StreamBar {{ background: {C.DARK}; border-bottom: 1px solid {C.BORDER}; }}
        QLabel#StreamBadge {{
            color: {C.BG}; background: {C.PRI};
            padding: 1px 6px; border: none;
        }}
        QLabel#StreamStatus {{ color: {C.TEXT_DIM}; background: transparent; border: none; }}
        QPushButton#StreamBtn, QPushButton#StreamTextBtn {{
            background: {C.PANEL}; color: {C.PRI};
            border: 1px solid {C.PRI_DIM}; border-radius: 0px;
        }}
        QPushButton#StreamTextBtn {{ padding: 0 10px; }}
        QPushButton#StreamBtn:hover, QPushButton#StreamTextBtn:hover {{
            background: {C.PRI_GHO}; border: 1px solid {C.PRI};
        }}
        QPushButton#StreamClose {{ background: transparent; color: {C.TEXT_DIM}; border: none; }}
        QPushButton#StreamClose:hover {{ color: {C.MUTED_C}; }}
        QFrame#StreamOverlay {{ background: rgba(0, 0, 0, 225); border: none; }}
        QLabel#StreamOverlayTitle {{ color: {C.PRI}; background: transparent; border: none; }}
        QLabel#StreamOverlayDetail {{ color: {C.TEXT}; background: transparent; border: none; }}
    """


class _StreamResolveThread(QThread):
    """Resolve a stream page into direct HLS/media URLs off the UI thread."""

    resolved = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)

    def __init__(self, request_id: int, url: str, parent=None):
        super().__init__(parent)
        self._request_id = int(request_id)
        self._url = str(url or "")

    def run(self) -> None:
        try:
            info = extract_stream_urls(self._url)
            self.resolved.emit(self._request_id, info)
        except Exception as exc:
            self.failed.emit(self._request_id, str(exc) or exc.__class__.__name__)


class _StreamHeader(QWidget):
    """Draggable title bar for NativeStreamWindow."""

    def __init__(self, win: "NativeStreamWindow"):
        super().__init__(win._body)
        self._win = win
        self._off = None
        self.setObjectName("StreamHdr")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(30)

    def _movable(self) -> bool:
        return not (self._win.isFullScreen() or self._win.isMaximized())

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton and self._movable():
            h = self._win.windowHandle()
            try:
                if h is not None and h.startSystemMove():
                    ev.accept()
                    return
            except Exception:
                pass
            self._off = ev.globalPosition().toPoint() - self._win.frameGeometry().topLeft()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if (ev.buttons() & Qt.MouseButton.LeftButton) and self._off is not None and self._movable():
            self._win.move(ev.globalPosition().toPoint() - self._off)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._off = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._win.toggle_maximize()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)


class NativeStreamWindow(_FramelessEdges, QWidget):
    """Lightweight native Qt Multimedia player for OSIRIS live feeds & HLS streams.

    Resolves YouTube and live stream pages via yt-dlp on a worker thread, then
    plays the resulting HLS/media URLs directly with QMediaPlayer (avoiding
    Chromium page overhead and QtWebEngine codec gaps on no-GPU machines).
    """

    closed = pyqtSignal()
    audible_changed = pyqtSignal(bool)
    browser_fallback_requested = pyqtSignal(str)

    _EDGE = 7
    _DEFAULT_W, _DEFAULT_H = 840, 500

    def __init__(self, main: QWidget):
        super().__init__(main, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._main = main
        self.setObjectName("AuraStreamWin")
        self.setWindowTitle("A.U.R.A Live Stream")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(420, 280)

        self._placed = False
        self._closed = False
        self._pre_fs_max = False
        self._request_id = 0
        self._source_url = ""
        self._stream_title = ""
        self._is_live = False
        self._split = False
        self._muted = False
        self._playing = False
        self._retries = 0
        self._worker: _StreamResolveThread | None = None
        self._retired_workers: set[_StreamResolveThread] = set()

        self._build_ui()
        self._apply_style()

        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(1000)
        self._sync_timer.timeout.connect(self._sync_split_audio)

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self.reload)

    def _build_ui(self) -> None:
        E = self._EDGE
        outer = QVBoxLayout(self)
        outer.setContentsMargins(E, E, E, E)
        outer.setSpacing(0)

        self._body = QFrame(self)
        self._body.setObjectName("StreamBody")
        self._body.setCursor(Qt.CursorShape.ArrowCursor)
        outer.addWidget(self._body)
        body = QVBoxLayout(self._body)
        body.setContentsMargins(1, 1, 1, 1)
        body.setSpacing(0)

        self._hdr = _StreamHeader(self)
        hl = QHBoxLayout(self._hdr)
        hl.setContentsMargins(10, 0, 6, 0)
        hl.setSpacing(8)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(dot)
        self._tag = QLabel("NATIVE STREAM")
        self._tag.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._tag.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 1px; border: none;")
        self._tag.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(self._tag)
        self._title = QLabel("")
        self._title.setFont(QFont("Courier New", 8))
        self._title.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        self._title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._title.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hl.addWidget(self._title, 1)

        self._max_btn = QPushButton("▢")
        self._max_btn.setObjectName("StreamClose")
        self._max_btn.setFixedSize(22, 22)
        self._max_btn.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._max_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._max_btn.setToolTip("Maximise / restore")
        self._max_btn.clicked.connect(self.toggle_maximize)
        hl.addWidget(self._max_btn)

        close = QPushButton("✕")
        close.setObjectName("StreamClose")
        close.setFixedSize(22, 22)
        close.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setToolTip("Close (stops playback)")
        close.clicked.connect(self.close)
        hl.addWidget(close)
        body.addWidget(self._hdr)

        self._bar = QWidget(self._body)
        self._bar.setObjectName("StreamBar")
        self._bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        bl = QHBoxLayout(self._bar)
        bl.setContentsMargins(8, 5, 8, 5)
        bl.setSpacing(6)

        self._live_badge = QLabel("HLS")
        self._live_badge.setObjectName("StreamBadge")
        self._live_badge.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        bl.addWidget(self._live_badge)

        self._status = QLabel("Ready")
        self._status.setObjectName("StreamStatus")
        self._status.setFont(QFont("Courier New", 8))
        self._status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bl.addWidget(self._status, 1)

        def _btn(txt: str, tip: str, fn) -> QPushButton:
            b = QPushButton(txt)
            b.setObjectName("StreamBtn")
            b.setFixedSize(28, 24)
            b.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            return b

        self._reload_btn = _btn("⟳", "Reconnect / refresh stream (F5)", self.reload)
        self._mute_btn = _btn("🔊", "Mute / unmute (M)", self.toggle_mute)
        self._fs_btn = _btn("⛶", "Fullscreen (F11 / Double-click)", self.toggle_fullscreen)
        self._browser_btn = _btn("↗", "Open page in browser", self._open_in_browser)
        for w in (self._reload_btn, self._mute_btn, self._fs_btn, self._browser_btn):
            bl.addWidget(w)
        body.addWidget(self._bar)

        self._stage = QWidget(self._body)
        self._stage.setStyleSheet("background: #000000; border: none;")
        stage_lay = QVBoxLayout(self._stage)
        stage_lay.setContentsMargins(0, 0, 0, 0)
        stage_lay.setSpacing(0)

        self._scene = None
        self._video_item = None
        self._view = None
        self._player = None
        self._audio_out = None
        self._audio_player = None
        self._split_audio_out = None

        if HAVE_VIDEO:
            self._scene = QGraphicsScene(self)
            self._video_item = QGraphicsVideoItem()
            self._scene.addItem(self._video_item)
            self._view = QGraphicsView(self._scene, self._stage)
            self._view.setStyleSheet("background: #000000; border: none;")
            self._view.setFrameShape(QGraphicsView.Shape.NoFrame)
            self._view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
            self._view.viewport().installEventFilter(self)
            stage_lay.addWidget(self._view, 1)

            self._audio_out = QAudioOutput(self)
            self._player = QMediaPlayer(self)
            self._player.setVideoOutput(self._video_item)
            self._player.setAudioOutput(self._audio_out)
            self._video_item.nativeSizeChanged.connect(self._fit_video)
            self._player.playbackStateChanged.connect(self._on_playback_state)
            self._player.mediaStatusChanged.connect(self._on_media_status)
            self._player.errorOccurred.connect(self._on_player_error)

            self._split_audio_out = QAudioOutput(self)
            self._audio_player = QMediaPlayer(self)
            self._audio_player.setAudioOutput(self._split_audio_out)
            self._audio_player.errorOccurred.connect(self._on_split_audio_error)
        else:
            miss = QLabel("Qt Multimedia playback is unavailable in this PyQt6 install.")
            miss.setAlignment(Qt.AlignmentFlag.AlignCenter)
            miss.setStyleSheet(f"color: {C.TEXT_DIM}; background: #000000;")
            stage_lay.addWidget(miss, 1)

        self._overlay = QFrame(self._stage)
        self._overlay.setObjectName("StreamOverlay")
        ol = QVBoxLayout(self._overlay)
        ol.setContentsMargins(24, 18, 24, 18)
        ol.setSpacing(10)
        ol.addStretch(1)
        self._ov_title = QLabel("RESOLVING STREAM…")
        self._ov_title.setObjectName("StreamOverlayTitle")
        self._ov_title.setFont(QFont("Courier New", 10, QFont.Weight.Bold))
        self._ov_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ol.addWidget(self._ov_title)
        self._ov_detail = QLabel("")
        self._ov_detail.setObjectName("StreamOverlayDetail")
        self._ov_detail.setFont(QFont("Courier New", 8))
        self._ov_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._ov_detail.setWordWrap(True)
        ol.addWidget(self._ov_detail)

        ov_btns = QHBoxLayout()
        ov_btns.setSpacing(8)
        ov_btns.addStretch(1)
        self._ov_retry = QPushButton("RETRY")
        self._ov_retry.setObjectName("StreamTextBtn")
        self._ov_retry.setFixedHeight(24)
        self._ov_retry.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._ov_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ov_retry.clicked.connect(self.reload)
        self._ov_retry.hide()
        ov_btns.addWidget(self._ov_retry)
        self._ov_browser = QPushButton("OPEN IN BROWSER ↗")
        self._ov_browser.setObjectName("StreamTextBtn")
        self._ov_browser.setFixedHeight(24)
        self._ov_browser.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._ov_browser.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ov_browser.clicked.connect(self._open_in_browser)
        self._ov_browser.hide()
        ov_btns.addWidget(self._ov_browser)
        ov_btns.addStretch(1)
        ol.addLayout(ov_btns)
        ol.addStretch(1)
        self._overlay.hide()

        body.addWidget(self._stage, 1)

        for seq, fn in (
            ("M", self.toggle_mute),
            ("F5", self.reload),
            ("Ctrl+R", self.reload),
            ("F11", self.toggle_fullscreen),
            ("Escape", self._exit_fullscreen),
        ):
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)

    def _apply_style(self) -> None:
        self.setStyleSheet(_stream_stylesheet())

    def _place(self) -> None:
        try:
            screen = self._main.screen() or QApplication.primaryScreen()
            area = screen.availableGeometry()
        except Exception:
            area = QApplication.primaryScreen().availableGeometry()
        w = min(self._DEFAULT_W, int(area.width() * 0.88))
        h = min(self._DEFAULT_H, int(area.height() * 0.86))
        w, h = max(w, self.minimumWidth()), max(h, self.minimumHeight())
        c = self._main.frameGeometry().center()
        x = max(area.left(), min(c.x() - w // 2, area.right() - w + 1))
        y = max(area.top(), min(c.y() - h // 2, area.bottom() - h + 1))
        self.setGeometry(x, y, w, h)

    def present(self) -> None:
        if not self._placed:
            self._place()
            self._placed = True
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def _refresh_title(self) -> None:
        fm = self._title.fontMetrics()
        label = self._stream_title or self._source_url
        self._title.setText(fm.elidedText(
            f"—  {label}" if label else "",
            Qt.TextElideMode.ElideRight, max(40, self._title.width()),
        ))

    def _sync_overlay(self) -> None:
        if hasattr(self, "_overlay") and hasattr(self, "_stage"):
            self._overlay.setGeometry(self._stage.rect())
            if self._overlay.isVisible():
                self._overlay.raise_()

    def _show_overlay(self, title: str, detail: str = "", *, error: bool = False) -> None:
        self._ov_title.setText(title)
        self._ov_detail.setText(detail)
        self._ov_retry.setVisible(error)
        self._ov_browser.setVisible(error and bool(self._source_url))
        self._sync_overlay()
        self._overlay.show()
        self._overlay.raise_()

    def _hide_overlay(self) -> None:
        self._overlay.hide()

    def open_stream(self, url: str, label: str = "", *, muted: bool | None = None) -> None:
        target = str(url or "").strip()
        if not target:
            return
        self._closed = False
        self._source_url = target
        self._stream_title = str(label or "").strip()
        self._is_live = False
        self._retries = 0
        if muted is not None:
            self._muted = bool(muted)
        self._sync_mute_ui()
        self._refresh_title()
        self.present()

        if not HAVE_VIDEO or self._player is None:
            self._status.setText("Qt Multimedia unavailable")
            self._show_overlay(
                "PLAYBACK UNAVAILABLE",
                "Qt Multimedia is not available in this PyQt6 installation.",
                error=True,
            )
            return

        self._stop_media()
        self._retry_timer.stop()
        self._request_id += 1
        req_id = self._request_id
        self._live_badge.setText("HLS")
        self._status.setText("Extracting live HLS URL via yt-dlp…")
        self._show_overlay("RESOLVING LIVE STREAM…", "Extracting native HLS stream via yt-dlp")

        if self._worker is not None and self._worker.isRunning():
            self._retired_workers.add(self._worker)
        worker = _StreamResolveThread(req_id, target, self)
        worker.resolved.connect(self._on_resolved)
        worker.failed.connect(self._on_resolve_failed)
        worker.finished.connect(lambda w=worker: self._on_worker_finished(w))
        self._worker = worker
        worker.start()

    def _on_worker_finished(self, worker: _StreamResolveThread) -> None:
        self._retired_workers.discard(worker)
        if self._worker is worker:
            self._worker = None

    def reload(self) -> None:
        if self._source_url and not self._closed:
            self.open_stream(self._source_url, self._stream_title, muted=self._muted)

    def _stop_media(self) -> None:
        self._sync_timer.stop()
        self._playing = False
        self._split = False
        for p in (self._player, self._audio_player):
            if p is not None:
                try:
                    p.stop()
                    p.setSource(QUrl())
                except Exception:
                    pass
        self._emit_audible()

    def _on_resolved(self, request_id: int, info: StreamInfo) -> None:
        if self._closed or request_id != self._request_id:
            return
        if not HAVE_VIDEO or self._player is None:
            return
        self._stream_title = info.title or self._stream_title or self._source_url
        self._is_live = bool(info.is_live)
        self._split = bool(info.is_split)
        self._live_badge.setText("LIVE · HLS" if self._is_live else "NATIVE")
        self._refresh_title()
        self._status.setText("Connecting to stream…")
        self._show_overlay("BUFFERING STREAM…", self._stream_title)

        self._apply_mute()
        self._player.setSource(QUrl(info.video_url))
        if self._split and self._audio_player is not None:
            self._audio_player.setSource(QUrl(info.audio_url))
        self._player.play()
        if self._split and self._audio_player is not None:
            self._audio_player.play()
            self._sync_timer.start()

    def _on_resolve_failed(self, request_id: int, reason: str) -> None:
        if self._closed or request_id != self._request_id:
            return
        self._status.setText("Extraction failed")
        self._show_overlay(
            "COULD NOT EXTRACT STREAM",
            reason[:240] or "yt-dlp could not resolve a playable stream URL.",
            error=True,
        )

    def _on_playback_state(self, state) -> None:
        if self._closed or self._player is None:
            return
        self._playing = (state == QMediaPlayer.PlaybackState.PlayingState)
        self._emit_audible()
        if self._playing and self._player.mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._retries = 0
            self._hide_overlay()
            self._status.setText("Playing live HLS" if self._is_live else "Playing")

    def _on_media_status(self, status) -> None:
        if self._closed or self._player is None:
            return
        MS = QMediaPlayer.MediaStatus
        if status in (MS.LoadedMedia, MS.BufferedMedia):
            if self._playing:
                self._retries = 0
                self._hide_overlay()
                self._status.setText("Playing live HLS" if self._is_live else "Playing")
            if self._split and self._audio_player is not None and self._playing:
                if self._audio_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                    self._audio_player.play()
        elif status == MS.BufferingMedia:
            self._status.setText("Buffering…")
            if self._split and self._audio_player is not None:
                if self._audio_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                    self._audio_player.pause()
        elif status == MS.EndOfMedia:
            if self._is_live and self._retries < 2:
                self._retries += 1
                self._status.setText("Stream ended — reconnecting…")
                self._retry_timer.start(2000)
            else:
                self._playing = False
                self._emit_audible()
                self._status.setText("Stream ended")
                self._show_overlay("STREAM ENDED", self._stream_title, error=True)

    def _on_player_error(self, _err, msg: str) -> None:
        if self._closed:
            return
        detail = (msg or "").strip() or (self._player.errorString() if self._player else "")
        if self._is_live and self._retries < 2:
            self._retries += 1
            self._status.setText("Stream interrupted — reconnecting…")
            self._show_overlay("RECONNECTING LIVE STREAM…", detail[:200])
            self._retry_timer.start(2000)
            return
        self._stop_media()
        self._status.setText("Playback error")
        self._show_overlay(
            "STREAM PLAYBACK ERROR",
            detail[:240] or "Qt Multimedia could not play this stream.",
            error=True,
        )

    def _on_split_audio_error(self, _err, msg: str) -> None:
        if not self._closed and msg:
            print(f"[Stream] Split audio warning: {msg}")

    def _sync_split_audio(self) -> None:
        if not (self._split and self._player and self._audio_player):
            return
        try:
            PS = QMediaPlayer.PlaybackState
            if self._player.playbackState() != PS.PlayingState:
                return
            if self._player.mediaStatus() == QMediaPlayer.MediaStatus.BufferingMedia:
                if self._audio_player.playbackState() == PS.PlayingState:
                    self._audio_player.pause()
                return
            if self._audio_player.playbackState() != PS.PlayingState:
                self._audio_player.play()
                return
            if self._player.isSeekable() and self._audio_player.isSeekable():
                drift = self._audio_player.position() - self._player.position()
                if abs(drift) > 450:
                    self._audio_player.setPosition(self._player.position())
        except Exception:
            pass

    def _fit_video(self, *_a) -> None:
        if not (self._video_item and self._view and self._scene):
            return
        try:
            view = self._view.viewport().size()
            if view.width() <= 0 or view.height() <= 0:
                return
            native = self._video_item.nativeSize()
            if native.isEmpty():
                w, h = float(view.width()), float(view.height())
            else:
                scale = min(view.width() / native.width(),
                            view.height() / native.height())
                w, h = native.width() * scale, native.height() * scale
            self._video_item.setSize(QSizeF(w, h))
            self._scene.setSceneRect(0, 0, w, h)
            self._view.centerOn(self._video_item)
        except Exception:
            pass

    def _sync_mute_ui(self) -> None:
        self._mute_btn.setText("🔇" if self._muted else "🔊")

    def _apply_mute(self) -> None:
        if self._audio_out is not None:
            self._audio_out.setMuted(True if self._split else self._muted)
        if self._split_audio_out is not None:
            self._split_audio_out.setMuted(self._muted)
        self._sync_mute_ui()
        self._emit_audible()

    def _emit_audible(self) -> None:
        self.audible_changed.emit(bool(self._playing and not self._muted))

    def toggle_mute(self) -> None:
        self._muted = not self._muted
        self._apply_mute()

    def _open_in_browser(self) -> None:
        if not self._source_url:
            return
        self.browser_fallback_requested.emit(self._source_url)

    def _set_chrome(self, on: bool) -> None:
        self._hdr.setVisible(on)
        self._bar.setVisible(on)
        m = self._EDGE if on else 0
        self.layout().setContentsMargins(m, m, m, m)

    def toggle_maximize(self) -> None:
        if self.isFullScreen():
            return
        if self.isMaximized():
            self.showNormal()
            self._max_btn.setText("▢")
        else:
            self.showMaximized()
            self._max_btn.setText("❐")

    def toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self._exit_fullscreen()
        else:
            self._pre_fs_max = self.isMaximized()
            self._set_chrome(False)
            self.showFullScreen()

    def _exit_fullscreen(self) -> None:
        if not self.isFullScreen():
            return
        self._set_chrome(True)
        if self._pre_fs_max:
            self.showMaximized()
        else:
            self.showNormal()

    def eventFilter(self, watched, event):
        if self._view is not None and watched is self._view.viewport():
            et = event.type()
            if et == QEvent.Type.Resize:
                self._fit_video()
            elif et == QEvent.Type.MouseButtonDblClick:
                self.toggle_fullscreen()
                return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._refresh_title()
        self._sync_overlay()
        self._fit_video()

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._request_id += 1
        self._retry_timer.stop()
        self._stop_media()
        for w in list(self._retired_workers) + ([self._worker] if self._worker is not None else []):
            try:
                if w is not None and w.isRunning():
                    w.wait(1200)
            except Exception:
                pass

    def closeEvent(self, ev):
        self._closed = True
        self._request_id += 1
        self._retry_timer.stop()
        self._stop_media()
        if self.isFullScreen():
            self._set_chrome(True)
            self.showNormal()
        super().closeEvent(ev)
        self.closed.emit()


_FX_WORKERS: set = set()


def _fx_http_text(url: str, timeout: float = 8.0) -> str:
    """GET text with the same TLS fallbacks the weather widget uses.

    A stale Windows certificate store (or a bundled build without CA files)
    makes plain urlopen fail with a certificate error, so the certifi bundle
    and the system store are both tried before giving up.
    """
    import ssl
    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json,text/csv,*/*",
        },
    )
    ctxs = _weather_ssl_contexts()
    last_err: Exception | None = None
    text = None
    for i, ctx in enumerate(list(ctxs)):
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=ctx) as response:
                text = response.read(6 * 1024 * 1024).decode("utf-8", "replace")
        except urllib.error.URLError as e:
            if not isinstance(e.reason, ssl.SSLError):
                raise
            last_err = e
            continue
        except ssl.SSLError as e:
            last_err = e
            continue
        if i:
            ctxs.insert(0, ctxs.pop(i))
        break
    else:
        raise last_err if last_err else RuntimeError("no TLS context available")
    return text


def _fx_http_json(url: str, timeout: float = 8.0) -> dict:
    data = json.loads(_fx_http_text(url, timeout))
    if not isinstance(data, dict):
        raise ValueError("invalid exchange-rate response")
    return data


class _FxRateWorker(QThread):
    """Fetch exchange-rate data without blocking the UI thread."""
    online = pyqtSignal(int)
    result = pyqtSignal(int, object)

    def __init__(self, request_id: int, cancelled: threading.Event):
        super().__init__()
        self.request_id = request_id
        self.cancelled = cancelled

    def run(self) -> None:
        try:
            self._run()
        except Exception as e:
            print(f"[FX] worker crashed: {e}")
            try:
                self.result.emit(self.request_id,
                                 {"points": [], "error": f"internal error: {e}"[:300]})
            except Exception:
                pass

    _http_json = staticmethod(_fx_http_json)

    @staticmethod
    def _parse_history(payload: dict) -> list[tuple[str, float]]:
        from datetime import date

        rates = payload.get("rates")
        if not isinstance(rates, dict):
            raise ValueError("history response has no rates")
        base = str(payload.get("base", "USD")).upper()
        if base != "USD":
            raise ValueError("history response has the wrong base currency")
        points = []
        for date_text, values in rates.items():
            try:
                date_text = str(date_text)
                date.fromisoformat(date_text)
                rate = float(values["INR"])
                if math.isfinite(rate) and rate > 0:
                    points.append((date_text, rate))
            except (TypeError, ValueError, KeyError):
                continue
        points.sort(key=lambda point: point[0])
        if not points:
            raise ValueError("history response contains no valid INR rates")
        return points

    @staticmethod
    def _parse_yahoo(payload: dict) -> list[tuple[str, float]]:
        from datetime import datetime, timezone

        result = payload["chart"]["result"][0]
        stamps = result["timestamp"]
        closes = result["indicators"]["quote"][0]["close"]
        by_day: dict[str, float] = {}
        for stamp, close in zip(stamps, closes):
            if close is None:
                continue
            try:
                rate = float(close)
                if not (math.isfinite(rate) and rate > 0):
                    continue
                day = datetime.fromtimestamp(int(stamp), timezone.utc).date().isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            by_day[day] = rate
        points = sorted(by_day.items())
        if len(points) < 2:
            raise ValueError("chart response contains too few INR rates")
        return points

    @staticmethod
    def _parse_latest(payload: dict) -> tuple[str, float]:
        from datetime import date
        from email.utils import parsedate_to_datetime

        if payload.get("result") != "success":
            raise ValueError("latest-rate response was not successful")
        if str(payload.get("base_code", "USD")).upper() != "USD":
            raise ValueError("latest-rate response has the wrong base currency")
        rate = float(payload["rates"]["INR"])
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("latest-rate response contains an invalid INR rate")
        updated = str(payload.get("time_last_update_utc", ""))
        try:
            updated_date = parsedate_to_datetime(updated).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            updated_date = date.today().isoformat()
        return updated_date, rate

    # -- sources -----------------------------------------------------------
    @staticmethod
    def _short(error: Exception) -> str:
        text = str(getattr(error, "reason", None) or error) or type(error).__name__
        return text.replace("\n", " ")[:90]

    def _fetch_frankfurter(self):
        from datetime import date, timedelta
        from urllib.parse import urlencode

        end = date.today()
        query = urlencode({"base": "USD", "symbols": "INR"})
        last_error = None
        for host in ("https://api.frankfurter.dev/v1", "https://api.frankfurter.app"):
            if self.cancelled.is_set():
                return None
            try:
                # Recent window is daily; anything over ~90 days comes back
                # weekly, so the older stretch is fetched separately.
                recent_start = end - timedelta(days=89)
                recent = self._parse_history(self._http_json(
                    f"{host}/{recent_start.isoformat()}..{end.isoformat()}?{query}"))
                merged = list(recent)
                try:
                    older_end = recent_start - timedelta(days=1)
                    older_start = end - timedelta(days=370)
                    older = self._parse_history(self._http_json(
                        f"{host}/{older_start.isoformat()}..{older_end.isoformat()}?{query}"))
                    cutoff = recent[0][0]
                    merged = [p for p in older if p[0] < cutoff] + merged
                except Exception as e:
                    print(f"[FX] older history unavailable from {host}: {e}")
                if len(merged) < 2:
                    raise ValueError("too few points")
                return {"points": merged, "source": "Frankfurter",
                        "updated": merged[-1][0]}
            except Exception as e:
                last_error = e
                print(f"[FX] {host} failed: {e}")
        raise RuntimeError(self._short(last_error))

    def _fetch_yahoo(self):
        last_error = None
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            if self.cancelled.is_set():
                return None
            try:
                payload = self._http_json(
                    f"https://{host}/v8/finance/chart/INR%3DX?range=1y&interval=1d")
                points = self._parse_yahoo(payload)
                return {"points": points, "source": "Yahoo Finance",
                        "updated": points[-1][0]}
            except Exception as e:
                last_error = e
                print(f"[FX] {host} failed: {e}")
        raise RuntimeError(self._short(last_error))

    def _fetch_stooq(self):
        import csv
        import io
        from datetime import date, timedelta

        end = date.today()
        start = end - timedelta(days=372)
        text = _fx_http_text(
            "https://stooq.com/q/d/l/?s=usdinr&i=d"
            f"&d1={start.strftime('%Y%m%d')}&d2={end.strftime('%Y%m%d')}")
        points = []
        for row in csv.DictReader(io.StringIO(text)):
            try:
                day = str(row["Date"])
                date.fromisoformat(day)
                rate = float(row["Close"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(rate) and rate > 0:
                points.append((day, rate))
        points.sort(key=lambda point: point[0])
        if len(points) < 2:
            raise ValueError("no usable rows")
        return {"points": points, "source": "Stooq", "updated": points[-1][0]}

    def _fetch_fawaz(self):
        # One snapshot per day, so this is the slow last resort: the last
        # three weeks daily, then weekly back one year, fetched in parallel.
        from concurrent.futures import ThreadPoolExecutor
        from datetime import date, timedelta

        end = date.today()
        days = ([end - timedelta(days=i) for i in range(0, 21)]
                + [end - timedelta(days=i) for i in range(28, 366, 7)])

        def one(day):
            if self.cancelled.is_set():
                return None
            stamp = day.isoformat()
            for url in (
                f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{stamp}/v1/currencies/usd.json",
                f"https://{stamp}.currency-api.pages.dev/v1/currencies/usd.json",
            ):
                try:
                    payload = _fx_http_json(url, timeout=6.0)
                    rate = float(payload["usd"]["inr"])
                    if math.isfinite(rate) and rate > 0:
                        return (str(payload.get("date") or stamp), rate)
                except Exception:
                    continue
            return None

        with ThreadPoolExecutor(max_workers=10) as pool:
            got = [item for item in pool.map(one, days) if item]
        points = sorted(dict(got).items())
        if len(points) < 5:
            raise ValueError("too few snapshots")
        return {"points": points, "source": "currency-api", "updated": points[-1][0]}

    def _fetch_latest(self):
        latest = self._parse_latest(
            self._http_json("https://open.er-api.com/v6/latest/USD"))
        return {"points": [latest], "source": "ExchangeRate-API",
                "updated": latest[0]}

    # -- offline cache -----------------------------------------------------
    _CACHE_FILE = CONFIG_DIR / "fx_usd_inr_cache.json"

    def _load_cache(self):
        try:
            data = json.loads(self._CACHE_FILE.read_text(encoding="utf-8"))
            points = [(str(d), float(r)) for d, r in data["points"]
                      if math.isfinite(float(r)) and float(r) > 0]
            points.sort(key=lambda point: point[0])
            return points if len(points) > 1 else None
        except Exception:
            return None

    def _save_cache(self, points) -> None:
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            self._CACHE_FILE.write_text(
                json.dumps({"points": points}), encoding="utf-8")
        except Exception as e:
            print(f"[FX] could not write cache: {e}")

    def _run(self) -> None:
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

        # The panel appears straight away in its "fetching" state.
        if self.cancelled.is_set():
            return
        self.online.emit(self.request_id)

        data = None
        errors: list[str] = []

        # Stage 1: the three quick daily-history sources race each other, so
        # one slow or blocked host no longer holds the graph up for ~30 s
        # (long enough for the briefing to finish and close the panel).
        pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="AuraFx")
        try:
            pending = {
                pool.submit(fetch): fetch.__name__.replace("_fetch_", "")
                for fetch in (self._fetch_frankfurter, self._fetch_yahoo,
                              self._fetch_stooq)
            }
            while pending and data is None:
                if self.cancelled.is_set():
                    return
                done, _ = wait(list(pending), timeout=0.25,
                               return_when=FIRST_COMPLETED)
                for future in done:
                    name = pending.pop(future)
                    try:
                        found = future.result()
                    except Exception as e:
                        errors.append(f"{name}: {self._short(e)}")
                        print(f"[FX] {name} failed: {e}")
                        continue
                    if found and len(found["points"]) > 1 and data is None:
                        data = found
                        print(f"[FX] using {name}: {len(found['points'])} points")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        # Stage 2: slower fallbacks, one after the other.
        if data is None:
            for fetch in (self._fetch_fawaz, self._fetch_latest):
                if self.cancelled.is_set():
                    return
                name = fetch.__name__.replace("_fetch_", "")
                try:
                    data = fetch()
                except Exception as e:
                    errors.append(f"{name}: {self._short(e)}")
                    print(f"[FX] {name} failed: {e}")
                    continue
                if data:
                    break
        if self.cancelled.is_set():
            return

        cached = self._load_cache()
        if data and len(data["points"]) > 1:
            self._save_cache(data["points"])
        elif data and cached:
            # Only today's rate came through: hang it on the saved history.
            day, rate = data["points"][0]
            points = [p for p in cached if p[0] < day] + [(day, rate)]
            data = {"points": points, "source": f"{data['source']} + saved history",
                    "updated": day}
        elif data is None and cached:
            data = {"points": cached, "source": "saved copy (offline)",
                    "updated": cached[-1][0]}
        if data is None:
            data = {"points": [], "error": "; ".join(errors)[:400]}
        self.result.emit(self.request_id, data)


class _FxDragHeader(QWidget):
    def __init__(self, panel):
        super().__init__(panel)
        self._panel = panel
        self._drag_offset = None
        self.setMouseTracking(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self._panel.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (self._drag_offset is not None
                and event.buttons() & Qt.MouseButton.LeftButton):
            self._panel.user_moved = True
            self._panel.move_clamped(
                event.globalPosition().toPoint() - self._drag_offset
            )
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class _FxGraphCanvas(QWidget):
    _RANGES = {"7D": 7, "1M": 30, "3M": 90, "6M": 180, "1Y": 365}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(180, 72)
        self.setMouseTracking(True)
        self._points: list[tuple[str, float]] = []
        self._range = "1M"
        self._view_start = 0
        self._view_end = -1
        self._hover_index = None
        self._drag_x = None
        self._draw_progress = 0.0
        self._message = "FETCHING DAILY REFERENCE DATA"
        self._animation = QVariantAnimation(self)
        self._animation.setDuration(600)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.valueChanged.connect(self._set_draw_progress)

    def set_points(self, points: list[tuple[str, float]]) -> None:
        self._points = points
        self._message = ""
        self.reset_range()
        self._animation.start()

    def set_message(self, text: str) -> None:
        self._points = []
        self._message = text
        self._view_start, self._view_end = 0, -1
        self._hover_index = None
        self.update()

    def _base_start(self) -> int:
        """First index of the selected range, counted in calendar days.

        Counting points instead of days made 7D mean "7 samples", which is
        wrong whenever the data has gaps (weekends) or is weekly.
        """
        if not self._points:
            return 0
        from datetime import date, timedelta
        floor = max(0, len(self._points) - 3)
        try:
            last = date.fromisoformat(self._points[-1][0])
            cutoff = (last - timedelta(days=self._RANGES[self._range] - 1)).isoformat()
        except ValueError:
            return max(0, len(self._points) - self._RANGES[self._range])
        for index, (day, _rate) in enumerate(self._points):
            if day >= cutoff:
                return min(index, floor)
        return floor

    def _set_draw_progress(self, value) -> None:
        self._draw_progress = float(value)
        self.update()

    def reset_range(self) -> None:
        if not self._points:
            self._view_start, self._view_end = 0, -1
        else:
            self._view_end = len(self._points) - 1
            self._view_start = self._base_start()
        self._hover_index = None
        self.update()

    def set_range(self, name: str) -> None:
        if name not in self._RANGES:
            return
        self._range = name
        self.reset_range()
        self._animation.start()

    def visible_points(self) -> list[tuple[str, float]]:
        if not self._points or self._view_end < self._view_start:
            return []
        return self._points[self._view_start:self._view_end + 1]

    def _plot_rect(self) -> QRectF:
        return QRectF(46, 10, max(1, self.width() - 60),
                      max(1, self.height() - 39))

    def _index_at_x(self, x: float) -> int | None:
        points = self.visible_points()
        if not points:
            return None
        plot = self._plot_rect()
        ratio = max(0.0, min(1.0, (x - plot.left()) / max(1.0, plot.width())))
        offset = round(ratio * (len(points) - 1))
        return self._view_start + offset

    def _clamp_view(self) -> None:
        if not self._points:
            return
        base_start = self._base_start()
        base_end = len(self._points) - 1
        size = min(base_end - base_start + 1,
                   max(3, self._view_end - self._view_start + 1))
        self._view_start = max(base_start, min(self._view_start, base_end - size + 1))
        self._view_end = self._view_start + size - 1

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setFont(QFont("Courier New", 7))
        points = self.visible_points()
        if len(points) < 2:
            painter.setPen(qcol(C.TEXT_DIM))
            painter.drawText(self.rect().adjusted(10, 0, -10, 0),
                             Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
                             self._message or "NOT ENOUGH HISTORY TO DRAW")
            painter.end()
            return

        plot = self._plot_rect()
        values = [value for _day, value in points]
        low, high = min(values), max(values)
        span = high - low
        padding = max(span * 0.16, high * 0.002, 0.01)
        low -= padding
        high += padding

        def point_for(index: int) -> QPointF:
            local = index - self._view_start
            x = plot.left() + (local / max(1, len(points) - 1)) * plot.width()
            value = self._points[index][1]
            y = plot.bottom() - ((value - low) / (high - low)) * plot.height()
            return QPointF(x, y)

        accent = QColor(C.PRI)
        painter.setPen(QPen(qcol(C.PRI, 35), 1, Qt.PenStyle.DotLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for step in range(4):
            y = plot.top() + plot.height() * step / 3
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            label = high - (high - low) * step / 3
            painter.setPen(qcol(C.TEXT_DIM))
            painter.drawText(QRectF(0, y - 7, 42, 14),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             f"₹{label:.2f}")
            painter.setPen(QPen(qcol(C.PRI, 35), 1, Qt.PenStyle.DotLine))

        for ratio in (0.0, 0.5, 1.0):
            x = plot.left() + plot.width() * ratio
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        painter.setPen(qcol(C.TEXT_DIM))
        for ratio, idx in ((0.0, self._view_start),
                           (0.5, self._view_start + (len(points) - 1) // 2),
                           (1.0, self._view_end)):
            day = self._points[idx][0]
            label = day[5:7] + "/" + day[8:10]
            x = plot.left() + plot.width() * ratio
            align = (Qt.AlignmentFlag.AlignLeft if ratio == 0 else
                     Qt.AlignmentFlag.AlignRight if ratio == 1 else
                     Qt.AlignmentFlag.AlignHCenter)
            painter.drawText(QRectF(x - 35, plot.bottom() + 6, 70, 14), align, label)

        line = QPainterPath()
        line.moveTo(point_for(self._view_start))
        for index in range(self._view_start + 1, self._view_end + 1):
            line.lineTo(point_for(index))
        fill = QPainterPath(line)
        fill.lineTo(plot.right(), plot.bottom())
        fill.lineTo(plot.left(), plot.bottom())
        fill.closeSubpath()
        gradient = QLinearGradient(plot.topLeft(), plot.bottomLeft())
        top_color = QColor(accent)
        top_color.setAlpha(72)
        bottom_color = QColor(accent)
        bottom_color.setAlpha(0)
        gradient.setColorAt(0, top_color)
        gradient.setColorAt(1, bottom_color)
        painter.save()
        painter.setClipRect(QRectF(plot.left(), plot.top(),
                                   plot.width() * self._draw_progress, plot.height()))
        painter.fillPath(fill, QBrush(gradient))
        line_pen = QPen(accent, 2.0)
        line_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(line_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(line)

        high_index = self._view_start + values.index(max(values))
        low_index = self._view_start + values.index(min(values))
        for index, label, above in (
                (high_index, f"H ₹{self._points[high_index][1]:.2f}", True),
                (low_index, f"L ₹{self._points[low_index][1]:.2f}", False)):
            pos = point_for(index)
            painter.setPen(QPen(qcol(C.DARK), 2))
            painter.setBrush(QBrush(accent))
            painter.drawEllipse(pos, 3.2, 3.2)
            painter.setPen(qcol(C.TEXT))
            label_y = max(plot.top() + 10, pos.y() - 7) if above else min(
                plot.bottom() - 2, pos.y() + 14
            )
            painter.drawText(QPointF(pos.x() + 5, label_y), label)

        painter.restore()

        if self._hover_index is not None and self._view_start <= self._hover_index <= self._view_end:
            idx = self._hover_index
            pos = point_for(idx)
            painter.setPen(QPen(qcol(C.PRI, 145), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(pos.x(), plot.top()), QPointF(pos.x(), plot.bottom()))
            painter.setPen(QPen(qcol(C.DARK), 2))
            painter.setBrush(QBrush(accent))
            painter.drawEllipse(pos, 4, 4)
            range_start = self._base_start()
            start_rate = self._points[range_start][1]
            delta = self._points[idx][1] - start_rate
            text = (
                f"{self._points[idx][0]}   1 USD = ₹{self._points[idx][1]:.2f}\n"
                f"Range change: {'+' if delta >= 0 else ''}₹{delta:.2f}"
            )
            metrics = painter.fontMetrics()
            lines = text.splitlines()
            box_w = max(metrics.horizontalAdvance(item) for item in lines) + 14
            box_h = metrics.height() * len(lines) + 10
            box_x = pos.x() + 9
            if box_x + box_w > self.width() - 4:
                box_x = pos.x() - box_w - 9
            box_y = max(4, min(pos.y() - box_h - 8, self.height() - box_h - 4))
            tooltip = QRectF(box_x, box_y, box_w, box_h)
            painter.setPen(QPen(qcol(C.PRI, 190), 1))
            painter.setBrush(QBrush(qcol(C.DARK, 246)))
            painter.drawRect(tooltip)
            painter.setPen(qcol(C.TEXT))
            painter.drawText(tooltip.adjusted(7, 4, -7, -4),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             text)
        painter.end()

    def mouseMoveEvent(self, event):
        if self._drag_x is not None:
            points = self.visible_points()
            plot = self._plot_rect()
            if len(points) > 2:
                shift = round((self._drag_x - event.position().x())
                              / max(1.0, plot.width()) * (len(points) - 1))
                self._view_start += shift
                self._view_end += shift
                self._drag_x = event.position().x()
                self._clamp_view()
        else:
            self._hover_index = self._index_at_x(event.position().x())
        self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_x = event.position().x()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_x = None
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        if not self._points:
            return
        current = max(3, self._view_end - self._view_start + 1)
        new_size = max(3, round(current * (0.8 if event.angleDelta().y() > 0 else 1.25)))
        anchor = self._index_at_x(event.position().x())
        if anchor is None:
            return
        fraction = (anchor - self._view_start) / max(1, current - 1)
        self._view_start = round(anchor - fraction * (new_size - 1))
        self._view_end = self._view_start + new_size - 1
        self._clamp_view()
        self.update()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        self.reset_range()
        super().mouseDoubleClickEvent(event)

    def leaveEvent(self, event):
        self._hover_index = None
        self.update()
        super().leaveEvent(event)


class FxGraphPanel(_FramelessEdges, QWidget):
    closed = pyqtSignal()

    def __init__(self, main, size: QSize):
        super().__init__(main, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._main = main
        self._closed = False
        self.has_data = False
        self.user_moved = False
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self._set_up_ui()
        self.resize(size)
        self.setMinimumSize(280, 160)

    def _set_up_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 5, 6, 6)
        outer.setSpacing(2)

        header = _FxDragHeader(self)
        header.setFixedHeight(25)
        header.setStyleSheet("background: transparent;")
        header_row = QHBoxLayout(header)
        header_row.setContentsMargins(8, 0, 4, 0)
        header_row.setSpacing(5)
        title = QLabel("◈  USD / INR")
        title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        header_row.addWidget(title)
        header_row.addStretch()
        close = QPushButton("✕")
        _style_angular_close_btn(close, "Close USD / INR chart")
        close.clicked.connect(self.close)
        header_row.addWidget(close)
        outer.addWidget(header)

        info_row = QHBoxLayout()
        info_row.setContentsMargins(8, 0, 8, 0)
        info_row.setSpacing(8)
        self._rate_label = QLabel("1 USD = —")
        self._rate_label.setFont(QFont("Courier New", 12, QFont.Weight.Bold))
        self._rate_label.setStyleSheet(
            f"color: {C.TEXT}; background: transparent; border: none;"
        )
        info_row.addWidget(self._rate_label)
        info_row.addStretch()
        self._change_label = QLabel("—")
        self._change_label.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._change_label.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        info_row.addWidget(self._change_label)
        outer.addLayout(info_row)

        self._chart = _FxGraphCanvas(self)
        outer.addWidget(self._chart, 1)

        footer = QHBoxLayout()
        footer.setContentsMargins(7, 0, 7, 2)
        footer.setSpacing(3)
        self._range_buttons = {}
        for name in self._chart._RANGES:
            button = QPushButton(name)
            button.setFixedSize(35, 20)
            button.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _checked=False, key=name: self._select_range(key))
            footer.addWidget(button)
            self._range_buttons[name] = button
        self._footer_label = QLabel("Daily reference rate")
        self._footer_label.setFont(QFont("Courier New", 6))
        self._footer_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._footer_label.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        footer.addWidget(self._footer_label, 1)
        grip = QSizeGrip(self)
        grip.setFixedSize(14, 14)
        footer.addWidget(grip, 0, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)
        outer.addLayout(footer)
        self._refresh_range_buttons()

    def _refresh_range_buttons(self) -> None:
        for name, button in self._range_buttons.items():
            active = name == self._chart._range
            button.setStyleSheet(
                f"QPushButton {{ color: {C.BG if active else C.PRI}; "
                f"background: {C.PRI if active else 'transparent'}; "
                f"border: 1px solid {C.PRI}; border-radius: 0px; padding: 0; }}"
                f"QPushButton:hover {{ background: {C.PRI_GHO}; }}"
            )

    def _select_range(self, name: str) -> None:
        self._chart.set_range(name)
        self._refresh_range_buttons()

    def set_rates(self, data: dict) -> None:
        if self._closed or not isinstance(data, dict):
            return
        points = data.get("points")
        if not isinstance(points, list) or not points:
            self.set_unavailable(str(data.get("error") or ""))
            return
        try:
            points = [(str(day), float(rate)) for day, rate in points
                      if math.isfinite(float(rate)) and float(rate) > 0]
            points.sort(key=lambda point: point[0])
            if not points:
                self.set_unavailable()
                return
            latest = points[-1][1]
            if len(points) > 1:
                self._chart.set_points(points)
                self.has_data = True
            else:
                self._chart.set_message("HISTORY UNAVAILABLE - SHOWING LATEST RATE ONLY")
            self._rate_label.setText(f"1 USD = ₹{latest:.2f}")
            if len(points) > 1:
                previous = points[-2][1]
                change = latest - previous
                percent = (change / previous * 100.0) if previous else 0.0
                arrow = "▲" if change >= 0 else "▼"
                color = C.GREEN if change >= 0 else C.RED
                self._change_label.setStyleSheet(
                    f"color: {color}; background: transparent; border: none;"
                )
                self._change_label.setText(
                    f"{arrow} {change:+.2f} ({percent:+.2f}%) vs prev. day"
                )
            else:
                self._change_label.setStyleSheet(
                    f"color: {C.TEXT_DIM}; background: transparent; border: none;"
                )
                self._change_label.setText("Previous day unavailable")
            source = str(data.get("source") or "daily reference")
            updated = str(data.get("updated") or points[-1][0])
            self._footer_label.setText(f"{source} · {updated}")
            self._footer_label.setToolTip(
                f"Daily reference rate - source: {source} - updated {updated}"
            )
        except Exception as e:
            print(f"[FX] could not draw rates: {e}")
            self.set_unavailable(f"draw error: {e}")

    def set_unavailable(self, reason: str = "") -> None:
        if self._closed:
            return
        self._chart.set_message(
            "RATE DATA UNAVAILABLE\n" + (reason or "check your connection"))
        self._rate_label.setText("1 USD = —")
        self._change_label.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: transparent; border: none;"
        )
        self._change_label.setText("—")
        self._footer_label.setText("No exchange-rate source reachable")
        self._footer_label.setToolTip(reason or "No exchange-rate source reachable")
        if reason:
            print(f"[FX] graph unavailable: {reason}")

    def move_clamped(self, point: QPoint) -> None:
        screen = QApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            self.move(point)
            return
        area = screen.availableGeometry()
        x = max(area.left(), min(point.x(), area.right() - self.width() + 1))
        y = max(area.top(), min(point.y(), area.bottom() - self.height() + 1))
        self.move(x, y)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_hud_frame(painter, QRectF(self.rect()), cut=11.0, header_h=30.0, fan_side="right")
        painter.end()

    def closeEvent(self, event):
        if not self._closed:
            self._closed = True
            self._chart._animation.stop()
            self.closed.emit()
        super().closeEvent(event)


class _NewsVideoHeader(QWidget):
    def __init__(self, panel: "NewsVideoPanel"):
        super().__init__(panel)
        self._panel = panel
        self._drag_offset = None
        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setStyleSheet("background: transparent;")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint()
                - self._panel.frameGeometry().topLeft()
            )
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.MouseButton.LeftButton
                and self._drag_offset is not None):
            self._panel.user_moved = True
            self._panel.move_clamped(
                event.globalPosition().toPoint() - self._drag_offset
            )
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class NewsVideoPanel(_FramelessEdges, QWidget):
    CHANNEL_HANDLE = "@RepublicWorld"
    CHANNEL_ID: str | None = None
    _DEFAULT_W, _DEFAULT_H = 560, 340

    closed = pyqtSignal()

    def __init__(self, main: "MainWindow", news_panel: QWidget,
                 channel_id: str | None):
        super().__init__(
            main,
            Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint,
        )
        self._main = main
        self._channel_id = channel_id
        self._candidate_seq = 0
        self._closed = False
        self._main_minimized = False
        self._user_unmuted = False
        self.user_moved = False
        self._speaking = bool(getattr(main.hud, "speaking", False))
        self._current_title = ""
        self.setObjectName("NewsVideoPanel")
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setMouseTracking(True)
        self.setMinimumSize(320, 210)
        self._place_over_news(news_panel)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(0)
        self._outer_layout = outer

        self._header = _NewsVideoHeader(self)
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(8, 0, 6, 0)
        header_layout.setSpacing(8)
        self._brand = QLabel("REPUBLIC WORLD  |  LIVE")
        self._brand.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._brand.setStyleSheet(
            f"color: {C.PRI}; background: transparent; border: none;"
        )
        self._brand.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        header_layout.addWidget(self._brand)
        self._title = QLabel("")
        self._title.setFont(QFont("Courier New", 8))
        self._title.setStyleSheet(
            f"color: {C.TEXT}; background: transparent; border: none;"
        )
        self._title.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self._title.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        header_layout.addWidget(self._title, 1)

        self._unmute_button = QPushButton("UNMUTE")
        self._unmute_button.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        self._unmute_button.setFixedHeight(18)
        self._unmute_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._unmute_button.setToolTip("Toggle Live TV audio")
        self._unmute_button.clicked.connect(self._toggle_audio)
        self._sync_unmute_button()
        header_layout.addWidget(self._unmute_button)

        close_button = QPushButton("✕")
        _style_angular_close_btn(close_button, "Close Live TV")
        close_button.clicked.connect(self.close)
        header_layout.addWidget(close_button)
        outer.addWidget(self._header)

        self._using_edge = _edge_available()
        if self._using_edge:
            self._profile = None
            self._view = _EdgeView(self)
            self._view.add_document_script(self._PLAYER_JS)
            self._page = self._view.page()
            self._view.failed.connect(self._on_edge_failed)
            self._view.loadFinished.connect(self._on_page_load_finished)
        else:
            self._create_qt_view()
        outer.addWidget(self._view, 1)

        self._candidate_timer = QTimer(self)
        self._candidate_timer.setSingleShot(True)
        self._candidate_timer.timeout.connect(self._on_candidate_timeout)
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.setInterval(30_000)
        self._retry_timer.timeout.connect(self._retry_live)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(500)
        self._poll_timer.timeout.connect(self._poll_player)

        self.setMask(_hud_frame_region(self.rect(), cut=12.0))
        self.show()
        self.raise_()
        self._first_play_timer = QTimer(self)
        self._first_play_timer.setSingleShot(True)
        self._first_play_timer.timeout.connect(self._first_play)
        self._first_play_timer.start(0)

    def _first_play(self) -> None:
        if not self._closed:
            self._play_next()

    def _create_qt_view(self) -> None:
        self._profile = QWebEngineProfile("aura_news_video", self)
        self._page = _BrowserPage(self._profile, self)
        self._page.setBackgroundColor(QColor("#000000"))
        self._profile.setHttpUserAgent(re.sub(
            r"\s*QtWebEngine/[\d.]+", "", self._profile.httpUserAgent()
        ))
        self._view = QWebEngineView(self)
        self._view.setPage(self._page)
        self._view.setStyleSheet("background: #000000; border: none;")
        self._page.settings().setAttribute(
            QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False
        )
        self._install_player_script()
        self._view.loadFinished.connect(self._on_page_load_finished)
        self._page.renderProcessTerminated.connect(
            self._on_render_process_terminated
        )

    def _on_edge_failed(self, reason: str) -> None:
        if self._closed or not self._using_edge:
            return
        print(f"[YouTube] WebView2 failed: {reason}")
        if not HAVE_WEB:
            self._set_title("In-app browser unavailable")
            return

        self._candidate_timer.stop()
        self._retry_timer.stop()
        self._poll_timer.stop()
        old_view = self._view
        self._outer_layout.removeWidget(old_view)
        old_view.hide()
        old_view.dispose()
        self._using_edge = False
        self._create_qt_view()
        self._outer_layout.insertWidget(1, self._view, 1)
        self._sync_unmute_button()
        old_view.deleteLater()
        self._play_next()

    def _on_page_load_finished(self, ok: bool) -> None:
        if self._closed or self.sender() is not self._view:
            return
        if not ok:
            if self._using_edge:
                self._schedule_live_retry("in-app browser could not load the live page")
            return
        if self._using_edge:
            self._page.runJavaScript(self._PLAYER_JS)
        if self._main_minimized:
            self._pause_page()
        self._apply_audio_state()

    def _place_over_news(self, news_panel: QWidget) -> None:
        cw = self._main.centralWidget()
        main_pos = self._main.mapToGlobal(QPoint(0, 0))
        cw_pos = cw.mapToGlobal(QPoint(0, 0)) if cw is not None else main_pos
        cw_w = cw.width() if cw is not None else self._main.width()
        cw_h = cw.height() if cw is not None else self._main.height()

        top_y = 102
        try:
            top_y = self._main._title_bar.height() + self._main._header_w.height() + 10
        except Exception:
            pass
        weather = getattr(self._main, "_weather_widget", None)
        if weather is not None and weather.isVisible():
            top_y = max(top_y, weather.y() + weather.height() + 10)

        reactor_left = cw_w // 2 - 220
        hud = getattr(self._main, "hud", None)
        if hud is not None:
            try:
                cx, _cy, R = hud.reactor_geometry()
                hud_off = hud.mapTo(cw, QPoint(0, 0)) if cw is not None else QPoint(0, 0)
                reactor_left = int(hud_off.x() + cx - R * (REACTOR_BUTTON_RING_SCALE + 0.22))
            except Exception:
                pass

        bottom_lim = cw_h - 174
        stats = getattr(self._main, "_stats_box", None)
        if stats is not None and stats.isVisible() and cw is not None:
            try:
                bottom_lim = min(bottom_lim, stats.mapTo(cw, QPoint(0, 0)).y() - 10)
            except Exception:
                pass

        avail_w = max(320, reactor_left - 28)
        avail_h = max(210, bottom_lim - top_y)
        width = min(self._DEFAULT_W, avail_w)
        if avail_h >= 390:
            height = min(self._DEFAULT_H, max(220, int((avail_h - 10) * 0.54)))
        else:
            height = min(self._DEFAULT_H, avail_h)
        anchor = QPoint(cw_pos.x() + 16, cw_pos.y() + top_y)

        screen = QApplication.screenAt(anchor) or self._main.screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        area = screen.availableGeometry()
        width = min(width, area.width())
        height = min(height, area.height())
        x = max(area.left(), min(anchor.x(), area.right() - width + 1))
        y = max(area.top(), min(anchor.y(), area.bottom() - height + 1))
        self.setGeometry(x, y, width, height)

    def reposition(self) -> None:
        if self._closed:
            return
        if self.user_moved:
            self.move_clamped(self.pos())
        else:
            self._place_over_news(None)

    def move_clamped(self, point: QPoint) -> None:
        screen = QApplication.screenAt(self.frameGeometry().center())
        if screen is None:
            screen = QApplication.primaryScreen()
        area = screen.availableGeometry()
        x = max(area.left(), min(point.x(), area.right() - self.width() + 1))
        y = max(area.top(), min(point.y(), area.bottom() - self.height() + 1))
        self.move(x, y)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setMask(_hud_frame_region(self.rect(), cut=12.0))
        self._refresh_title()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(C.DARK))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _paint_hud_frame(painter, QRectF(self.rect()), cut=12.0, header_h=38.0, fan_side="left")
        painter.end()

    def _set_title(self, title: str) -> None:
        self._current_title = title
        self._refresh_title()

    def _refresh_title(self) -> None:
        if not hasattr(self, "_title"):
            return
        prefix = f"—  {self._current_title}" if self._current_title else ""
        self._title.setText(self._title.fontMetrics().elidedText(
            prefix, Qt.TextElideMode.ElideRight, max(20, self._title.width())
        ))

    # YouTube refuses to play many channels' videos/streams inside an <iframe>
    # embed ("This video is unavailable - Error code: 152-4" / 153): embeds need
    # a genuine third-party origin + Referer, and the owner can switch embedding
    # off entirely. The normal watch page has no such restriction, so the panel
    # loads that instead and this script (injected into every page) strips the
    # page down to just the player and reports state back to Python.
    _PLAYER_JS = r"""
(function () {
  if (window.__auraInit) return;
  window.__auraInit = true;
  window.__auraPausedByAura = window.__auraPausedByAura || false;
  window.__auraDesiredMute = true;
  window.__auraVolume = 80;
  window.__auraHold = 0;
  window.__auraNextPlayAttempt = 0;
  window.__auraUserAudio = '';
  window.__auraState = {error: '', playing: false, ended: false};

  var cssText =
    'html,body,ytd-app{overflow:hidden!important;background:#000!important}' +
    '#page-manager{margin:0!important}' +
    'ytd-masthead,#masthead-container,#secondary,#below,#comments,#related,' +
    'ytd-miniplayer,tp-yt-iron-overlay-backdrop,ytd-consent-bump-v2-lightbox,' +
    'ytd-mealbar-promo-renderer,.ytp-ce-element,.ytp-endscreen-content,' +
    'ytd-popup-container,#chat,#guide,tp-yt-app-drawer{display:none!important}' +
    '#movie_player,.html5-video-player{position:fixed!important;left:0!important;' +
    'top:0!important;width:100vw!important;height:100vh!important;' +
    'z-index:2147483647!important;background:#000!important}' +
    '.html5-video-container{width:100%!important;height:100%!important}' +
    'video.html5-main-video{width:100%!important;height:100%!important;' +
    'left:0!important;top:0!important;object-fit:contain!important}' +
    '.ytp-chrome-bottom{width:calc(100vw - 24px)!important;left:12px!important}';
  function installCss() {
    var root = document.head || document.documentElement;
    if (!root) { setTimeout(installCss, 10); return; }
    if (document.getElementById('__auraPlayerCss')) return;
    var css = document.createElement('style');
    css.id = '__auraPlayerCss';
    css.textContent = cssText;
    root.appendChild(css);
  }
  installCss();

  // The player's own speaker button / volume slider / "m" key used to be
  // undone by tick() within half a second (it forced the page back to the
  // desired state), which is the "mutes again and again" symptom. A native
  // audio gesture now pauses enforcement briefly, then is adopted as the
  // new desired state and reported to Python.
  function noteNativeAudio() {
    window.__auraHold = Date.now() + 1500;
    setTimeout(function () {
      try {
        var p = document.getElementById('movie_player');
        var v = document.querySelector('video.html5-main-video') ||
                document.querySelector('video');
        if (!v) return;
        var m = !!v.muted || !!(p && p.isMuted && p.isMuted());
        window.__auraDesiredMute = m;
        window.__auraUserAudio = m ? 'off' : 'on';
        window.__auraHold = 0;
      } catch (e) { window.__auraHold = 0; }
    }, 250);
  }
  ['mousedown', 'click'].forEach(function (ev) {
    document.addEventListener(ev, function (e) {
      var t = e.target;
      if (t && t.closest && t.closest('.ytp-mute-button,.ytp-volume-panel')) noteNativeAudio();
    }, true);
  });
  document.addEventListener('keydown', function (e) {
    if ((e.key === 'm' || e.key === 'M') && !e.ctrlKey && !e.metaKey && !e.altKey) noteNativeAudio();
  }, true);

  function tick() {
    try {
      var p = document.getElementById('movie_player');
      var v = document.querySelector('video.html5-main-video') ||
              document.querySelector('video');
      var st = window.__auraState;

      // playability / error state
      var err = '';
      try {
        var r = p && p.getPlayerResponse && p.getPlayerResponse();
        var s = r && r.playabilityStatus && r.playabilityStatus.status;
        if (s && s !== 'OK') err = s;
      } catch (e) {}
      var box = document.querySelector('.ytp-error');
      if (!err && box && box.offsetParent !== null) err = 'ERROR';
      st.error = err;

      if (v) {
        // audio follows the desired state every tick (YouTube restores its
        // own saved volume on load, so set it repeatedly)
        if (!(window.__auraHold && Date.now() < window.__auraHold)) {
          if (window.__auraDesiredMute) {
            if (p && p.mute) p.mute();
            v.muted = true;
          } else {
            if (p && p.unMute) {
              p.unMute();
              p.setVolume && p.setVolume(window.__auraVolume);
            }
            v.muted = false;
          }
        }
        if (!window.__auraPausedByAura && v.paused && !v.ended && !err &&
            Date.now() >= window.__auraNextPlayAttempt) {
          window.__auraNextPlayAttempt = Date.now() + 5000;
          var pr = v.play(); if (pr && pr.catch) pr.catch(function () {});
        }
        st.playing = !v.paused && v.readyState > 2 && v.currentTime > 0;
        st.ended = !!v.ended;
      }

      // skip ads as soon as YouTube allows it
      var skip = document.querySelector(
        '.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern');
      if (skip) skip.click();
    } catch (e) {}
  }
  setInterval(tick, 500);
})();
"""

    def _install_player_script(self) -> None:
        script = QWebEngineScript()
        script.setName("aura_news_player")
        script.setSourceCode(self._PLAYER_JS)
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
        script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        script.setRunsOnSubFrames(False)
        self._page.scripts().insert(script)

    def _watch_url(self) -> str:
        channel_url = (
            f"https://www.youtube.com/channel/{self._channel_id}/live"
            if self._channel_id
            else f"https://www.youtube.com/{self.CHANNEL_HANDLE}/live"
        )
        return f"{channel_url}?autoplay=1&mute=1"

    def _play_next(self) -> None:
        if self._closed or self._main_minimized:
            return
        self._retry_timer.stop()
        self._candidate_timer.stop()
        self._set_title("LIVE STREAM")
        self._candidate_seq += 1
        self._candidate_timer.start(60_000)
        self._poll_timer.start()
        self._view.setUrl(QUrl(self._watch_url()))

    def pause_for_minimize(self) -> None:
        if self._closed or self._main_minimized:
            return
        self._main_minimized = True
        self._candidate_timer.stop()
        self._retry_timer.stop()
        self._poll_timer.stop()
        self._pause_page()

    def _pause_page(self) -> None:
        self._view.page().runJavaScript(
            "window.__auraPausedByAura=true;"
            "var v=document.querySelector('video.html5-main-video')||"
            "document.querySelector('video');if(v)v.pause();"
        )

    def resume_after_minimize(self) -> None:
        if self._closed or not self._main_minimized:
            return
        self._main_minimized = False
        if self.isMinimized():
            self.showNormal()
        if not self.isVisible():
            self.show()
        self.raise_()
        # Reloading the channel's live page reconnects at the current live edge,
        # instead of resuming from the time at which the window was minimized.
        self._play_next()

    def _on_candidate_timeout(self) -> None:
        if self._main_minimized:
            return
        self._schedule_live_retry("live stream did not start in time")

    def _on_render_process_terminated(self, status, exit_code: int) -> None:
        print(
            f"[YouTube] Embedded renderer terminated "
            f"(status={status}, exit_code={exit_code})"
        )
        self._schedule_live_retry("embedded renderer terminated")

    def _schedule_live_retry(self, reason: str) -> None:
        if self._closed or self._main_minimized:
            return
        if self._retry_timer.isActive():
            return
        print(f"[YouTube] {reason}; retrying live in the in-app player.")
        self._set_title("LIVE STREAM — RETRYING")
        self._candidate_timer.stop()
        self._poll_timer.stop()
        self._retry_timer.start()

    def _retry_live(self) -> None:
        if self._closed or self._main_minimized:
            return
        self._play_next()

    def _poll_player(self) -> None:
        if self._closed or self._main_minimized or self._view is None:
            return
        sequence = self._candidate_seq
        self._view.page().runJavaScript(
            "(function(){var s=window.__auraState||{};"
            "var ua=window.__auraUserAudio||'';window.__auraUserAudio='';"
            "if(!ua){" + self._audio_js() + "}"
            "return {error:s.error||'',playing:s.playing===true,"
            "ended:s.ended===true,userAudio:ua};})()",
            lambda result, seq=sequence: self._on_player_probe(result, seq),
        )

    def _on_player_probe(self, result, sequence: int) -> None:
        if self._closed or self._main_minimized or not isinstance(result, dict):
            return
        native = result.get("userAudio")
        if native == "on" and not self._user_unmuted:
            self._user_unmuted = True
            self._sync_unmute_button()
        elif native == "off" and self._user_unmuted:
            self._user_unmuted = False
            self._sync_unmute_button()
        if sequence != self._candidate_seq:
            return
        if result.get("error") or result.get("ended"):
            self._schedule_live_retry(
                f"live player reported {result.get('error') or 'stream ended'}"
            )
        elif result.get("playing"):
            self._candidate_timer.stop()

    def _sync_unmute_button(self) -> None:
        btn = getattr(self, "_unmute_button", None)
        if btn is None:
            return
        if self._user_unmuted:
            btn.setText("MUTE")
            btn.setStyleSheet(f"""
                QPushButton {{
                    color: {C.PRI}; background: transparent;
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                    padding: 0px 7px;
                }}
                QPushButton:hover {{ border-color: {C.PRI}; background: {C.PRI_GHO}; }}
            """)
        else:
            btn.setText("UNMUTE")
            btn.setStyleSheet(f"""
                QPushButton {{
                    color: {C.BG}; background: {C.PRI};
                    border: 1px solid {C.PRI}; border-radius: 0px;
                    padding: 0px 7px;
                }}
                QPushButton:hover {{ background: {C.ACC2}; border-color: {C.ACC2}; }}
            """)

    def _toggle_audio(self) -> None:
        if self._closed:
            return
        self._user_unmuted = not self._user_unmuted
        self._sync_unmute_button()
        self._apply_audio_state()

    def _unmute(self) -> None:
        if self._closed:
            return
        self._user_unmuted = True
        self._sync_unmute_button()
        self._apply_audio_state()

    def set_speaking(self, speaking: bool) -> None:
        self._speaking = bool(speaking)
        self._apply_audio_state()

    def _audio_js(self) -> str:
        # Muted until the user asks for sound. Once they have, AURA speaking
        # only ducks the video (it used to force a full mute every time the
        # assistant spoke, undoing the unmute).
        if not self._user_unmuted:
            muted, volume = True, 0
        elif self._speaking:
            muted, volume = False, 10
        else:
            muted, volume = False, 80
        return "window.__auraDesiredMute=%s;window.__auraVolume=%d;" % (
            "true" if muted else "false", volume)

    def _apply_audio_state(self) -> None:
        if self._closed or self._view is None:
            return
        self._view.page().runJavaScript(self._audio_js())

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._candidate_timer.stop()
        self._retry_timer.stop()
        self._poll_timer.stop()
        view = self._view
        self._view = None
        if view is not None:
            try:
                view.page().runJavaScript(
                    "(function(){var v=document.querySelector('video');"
                    "if(v){v.muted=true;v.pause();}})();"
                )
                view.stop()
                if self._using_edge:
                    view.dispose()
                else:
                    view.setUrl(QUrl("about:blank"))
                    view.deleteLater()
            except Exception:
                pass

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
        self.closed.emit()


# ═══════ NEURAL MAP MODE – BEGIN ═══════

_NEURAL_CATEGORIES = (
    ("root", "Drive root", "#3ddc97"),
    ("top", "Top folders", "#f5b83d"),
    ("folder", "Folders", "#5b8def"),
    ("document", "Documents", "#8b7cf6"),
    ("image", "Images", "#ec5fa0"),
    ("video", "Video", "#f08a3c"),
    ("audio", "Audio", "#38bdf8"),
    ("code", "Code", "#e5e7eb"),
    ("archive", "Archives/Apps", "#ef6461"),
    ("other", "Other files", "#4b5563"),
)
_NEURAL_CAT_INDEX = {name: i for i, (name, _label, _color) in enumerate(_NEURAL_CATEGORIES)}
_NEURAL_SYSTEM_DIRS = {"$recycle.bin", "system volume information", "$windows.~bt"}


def _neural_drives() -> list[str]:
    roots: list[str] = []
    try:
        for part in psutil.disk_partitions(all=False):
            root = str(part.mountpoint)
            if root and root not in roots:
                roots.append(root)
    except Exception:
        pass
    if _OS == "Windows":
        for code in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = f"{code}:\\"
            if os.path.isdir(root) and root not in roots:
                roots.append(root)
    else:
        for root in ("/", str(Path.home())):
            if os.path.isdir(root) and root not in roots:
                roots.append(root)
    return roots or [str(Path.home())]


def _neural_category(path: str, is_dir: bool, top: bool = False) -> int:
    if top:
        return _NEURAL_CAT_INDEX["top"]
    if is_dir:
        return _NEURAL_CAT_INDEX["folder"]
    return _NEURAL_CAT_INDEX.get(_file_category(Path(path)), _NEURAL_CAT_INDEX["other"])


def _neural_cache_path(root: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", root).strip("_") or "root"
    return BASE_DIR / "config" / "neural_cache" / f"{safe[:80]}.json"


class _NeuralScanWorker(QThread):
    _MAX_ENTRIES_PER_FOLDER = 96
    batch = pyqtSignal(object, bool, str)
    finished_scan = pyqtSignal(object, float, str)

    def __init__(self, root: str, include_system: bool = False, depth: int = 3, parent=None):
        super().__init__(parent)
        self.root = os.path.abspath(root)
        self.include_system = bool(include_system)
        self.depth = max(1, int(depth))
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    def run(self):
        started = time.monotonic()
        records: list[tuple[int, str, str, int, float, int, int]] = []
        queue: list[tuple[str, int, int]] = []
        try:
            root_stat = os.stat(self.root, follow_symlinks=False)
            records.append((-1, os.path.basename(self.root.rstrip("\\/")) or self.root,
                            self.root, 0, float(root_stat.st_mtime), 0, -1))
            queue.append((self.root, 0, 0))
        except OSError as exc:
            self.finished_scan.emit([], 0.0, str(exc))
            return
        last_emit = time.monotonic()
        while queue and not self.cancelled and len(records) < 6000:
            folder, parent, level = queue.pop(0)
            entries = []
            try:
                with os.scandir(folder) as iterator:
                    for entry in iterator:
                        if len(entries) >= self._MAX_ENTRIES_PER_FOLDER:
                            break
                        entries.append(entry)
            except OSError:
                continue
            entries.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
            child_count = 0
            for entry in entries:
                if self.cancelled or len(records) >= 6000:
                    break
                if not self.include_system and entry.name.lower() in _NEURAL_SYSTEM_DIRS:
                    continue
                try:
                    stat = entry.stat(follow_symlinks=False)
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir and entry.is_symlink():
                    continue
                if is_dir and level < self.depth:
                    child = len(records)
                    records.append((parent, entry.name, entry.path, 0, float(stat.st_mtime),
                                    level + 1, 1))
                    queue.append((entry.path, child, level + 1))
                elif not is_dir:
                    records.append((parent, entry.name, entry.path, int(stat.st_size),
                                    float(stat.st_mtime), level + 1, 0))
                child_count += 1
            if parent >= 0 and parent < len(records):
                old = records[parent]
                records[parent] = (old[0], old[1], old[2], old[3], old[4], old[5],
                                    child_count if child_count else -1)
            now = time.monotonic()
            if now - last_emit >= 0.25:
                self.batch.emit(records[:], bool(queue), "Scanning files...")
                last_emit = now
        self.finished_scan.emit(records, time.monotonic() - started,
                                "Scan cancelled" if self.cancelled else "")


class _NeuralMapCanvas(QWidget):
    _MAX_RENDER_NODES = 900
    _MAX_RENDER_EDGES = 1100
    _GRID_SIZE = 96.0
    node_clicked = pyqtSignal(int, bool)
    node_double_clicked = pyqtSignal(int)
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)
        self.records: list[tuple] = []
        self.positions: list[list[float]] = []
        self.velocity: list[list[float]] = []
        self.visible = set()
        self.filtered: set[int] | None = None
        self.path_nodes: set[int] = set()
        self.selected = -1
        self.secondary = -1
        self.hovered = -1
        self.pan = QPointF(0, 0)
        self.zoom = 1.0
        self._drag_pos = None
        self._rotate_drag = False
        self._last_layout = time.monotonic()
        self._warm = False
        self._spatial: dict[tuple[int, int], list[int]] = {}
        self._screen_positions: dict[int, QPointF] = {}
        self._render_nodes: list[int] = []
        self._children: dict[int, list[int]] = {}
        self._repel_factor = 1.0
        self._link_length = 260.0
        self._yaw = 0.0
        self._pitch = 0.0
        self._depths: list[float] = []
        self._initial_view_pending = True
        self._overlay = None            # full-window layer that actually draws the map
        self._auto_fit = True           # keep the centred start view until the user moves the map
        self._active = False            # neural page is the selected HUD mode
        self._refit_queued = False
        self._bounds = None             # (x, y, w, h) of everything drawn, canvas coords
        self._color_cache: dict = {}
        self._pen_cache: dict = {}
        self._label_font = None
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._step)

    def set_records(self, records: list[tuple]):
        self.records = records[:6000]
        n = len(self.records)
        self.positions = [[0.0, 0.0] for _ in range(n)]
        self.velocity = [[0.0, 0.0] for _ in range(n)]
        children: dict[int, list[int]] = {}
        for i, record in enumerate(self.records):
            children.setdefault(record[0], []).append(i)
        self._children = children
        self._reflow_positions()

        # Large drives keep the complete compact records for search/inspection,
        # but paint only a bounded LOD: folders plus the largest few files per folder.
        self.visible = {0} if n else set()
        for parent, group in children.items():
            if parent < 0:
                continue
            folders = [i for i in group if self.records[i][6]]
            files = sorted((i for i in group if not self.records[i][6]),
                           key=lambda i: self.records[i][3], reverse=True)
            keep = folders[:24] + files[:8]
            self.visible.update(keep)
            if len(self.visible) >= self._MAX_RENDER_NODES:
                break
        self.visible = set(sorted(self.visible)[:self._MAX_RENDER_NODES])
        self._render_nodes = sorted(self.visible)
        self._rebuild_spatial()
        self._warm = False
        self.fit_to_view(initial=self._auto_fit)
        self._initial_view_pending = False
        self._sync_timer()
        self.update()

    def request_initial_view(self):
        self._initial_view_pending = True
        self._auto_fit = True

    def fit_to_view(self, initial: bool = False):
        """Center the map; the first view starts about 70% closer than fit."""
        self._auto_fit = bool(initial)
        if not self._render_nodes:
            self.pan = QPointF(self.width() / 2.0, self.height() / 2.0)
            self._rebuild_spatial()
            self.update()
            return
        points = [self._project(i) for i in self._render_nodes]
        min_x = min(point[0] for point in points)
        max_x = max(point[0] for point in points)
        min_y = min(point[1] for point in points)
        max_y = max(point[1] for point in points)
        span_x = max(1.0, max_x - min_x)
        span_y = max(1.0, max_y - min_y)
        fit_zoom = min(1.0, max(0.12, min((self.width() - 70) / span_x,
                                          (self.height() - 70) / span_y)))
        self.zoom = min(2.0, fit_zoom * (1.7 if initial else 1.0))
        self.pan = QPointF(self.width() / 2.0 - (min_x + max_x) * self.zoom / 2.0,
                           self.height() / 2.0 - (min_y + max_y) * self.zoom / 2.0)
        self._rebuild_spatial()
        self.update()

    def set_forces(self, repel: int, link_length: int):
        self._repel_factor = max(0.35, min(2.0, float(repel) / 42.0))
        self._link_length = 150.0 + max(1, min(100, int(link_length))) * 2.2
        self._reflow_positions()
        self._rebuild_spatial()
        self.fit_to_view()

    def set_rotation(self, yaw: float, pitch: float):
        self._yaw = float(yaw)
        self._pitch = max(-1.25, min(1.25, float(pitch)))
        self._rebuild_spatial()
        self.update()

    def _reflow_positions(self):
        # Stable lobe clusters produce a brain-like cloud while parent edges
        # remain available as neural connections. No depth lanes or rings.
        lobes = ((-0.62, -0.10, 0.08), (-0.30, 0.18, -0.18),
                 (0.28, 0.16, 0.16), (0.62, -0.08, -0.06),
                 (-0.05, -0.36, 0.02), (0.05, 0.38, -0.10),
                 (-0.45, 0.32, 0.12), (0.45, 0.30, -0.12),
                 (-0.32, -0.34, -0.12), (0.32, -0.34, 0.10))
        spread = max(0.55, min(1.6, self._repel_factor))
        self._depths = [0.0] * len(self.records)
        for index, record in enumerate(self.records):
            if index == 0:
                self.positions[index] = [0.0, 0.0, 0.0]
                continue
            lobe = lobes[record[5] % len(lobes)]
            phase = index * 2.399963 + record[5] * 0.71
            radius = 0.24 + 0.76 * ((index * 37) % 101) / 100.0
            file_scale = 0.82 if record[6] else 1.0
            x = (lobe[0] + math.cos(phase) * radius * 0.30 * spread) * 520.0 * file_scale
            y = (lobe[1] + math.sin(phase) * radius * 0.38 * spread) * 360.0 * file_scale
            z = (lobe[2] + math.sin(phase * 0.73) * radius * 0.34 * spread) * 330.0 * file_scale
            self.positions[index] = [x, y, z]

    def _rebuild_spatial(self):
        self._spatial.clear()
        self._screen_positions = {}
        nodes = self._render_nodes
        if not nodes:
            self._bounds = None
            return
        cy, sy = math.cos(self._yaw), math.sin(self._yaw)
        cp, sp = math.cos(self._pitch), math.sin(self._pitch)
        pan_x, pan_y, zoom = self.pan.x(), self.pan.y(), self.zoom
        positions, depths, grid = self.positions, self._depths, self._GRID_SIZE
        spatial, screen = self._spatial, self._screen_positions
        lo_x = lo_y = 1.0e18
        hi_x = hi_y = -1.0e18
        for index in nodes:
            x, y, z = positions[index]
            rz = -x * sy + z * cy
            depths[index] = rz * cp + y * sp
            px = pan_x + (x * cy + z * sy) * zoom
            py = pan_y + (y * cp - rz * sp) * zoom
            screen[index] = QPointF(px, py)
            if px < lo_x: lo_x = px
            if px > hi_x: hi_x = px
            if py < lo_y: lo_y = py
            if py > hi_y: hi_y = py
            spatial.setdefault((int(px // grid), int(py // grid)), []).append(index)
        lim = 1.0e5
        lo_x, lo_y = max(-lim, lo_x), max(-lim, lo_y)
        hi_x, hi_y = min(lim, hi_x), min(lim, hi_y)
        # ball glow radius + node label to the right of it
        self._bounds = (lo_x - 44.0, lo_y - 44.0,
                        max(1.0, hi_x - lo_x) + 44.0 + 190.0, max(1.0, hi_y - lo_y) + 88.0)

    def set_active(self, active: bool):
        self._active = bool(active)
        self._sync_timer()

    def _sync_timer(self):
        if self._active and _MOTION_ON and self.records:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _project(self, index: int) -> tuple[float, float, float]:
        x, y, z = self.positions[index]
        cy, sy = math.cos(self._yaw), math.sin(self._yaw)
        cp, sp = math.cos(self._pitch), math.sin(self._pitch)
        rotated_x = x * cy + z * sy
        rotated_z = -x * sy + z * cy
        rotated_y = y * cp - rotated_z * sp
        self._depths[index] = rotated_z * cp + y * sp
        return rotated_x, rotated_y, self._depths[index]

    def _screen_uncached(self, index: int) -> QPointF:
        rotated_x, rotated_y, _depth = self._project(index)
        return QPointF(self.pan.x() + rotated_x * self.zoom,
                       self.pan.y() + rotated_y * self.zoom)

    def _screen(self, index: int) -> QPointF:
        point = self._screen_positions.get(index)
        if point is not None:
            return point
        return self._screen_uncached(index)

    def pan_to(self, point: QPointF):
        self._auto_fit = False
        self.pan = QPointF(point)
        self._rebuild_spatial()
        self.update()

    def _step(self):
        if not self.records or not _MOTION_ON:
            self._timer.stop()
            return
        win = self.window()
        if not self.isVisible() or (win is not None and win.isMinimized()):
            return
        self._yaw = (self._yaw + 0.0045) % math.tau
        self._rebuild_spatial()
        self.update()

    def _hit(self, point: QPointF) -> int:
        best, distance = -1, 16.0
        cell_x, cell_y = int(point.x() // self._GRID_SIZE), int(point.y() // self._GRID_SIZE)
        candidates = []
        reach = max(1, int(24.0 / max(0.15, self.zoom) // self._GRID_SIZE) + 1)
        for gx in range(cell_x - reach, cell_x + reach + 1):
            for gy in range(cell_y - reach, cell_y + reach + 1):
                candidates.extend(self._spatial.get((gx, gy), ()))
        for i in candidates:
            p = self._screen(i)
            d = math.hypot(p.x() - point.x(), p.y() - point.y())
            size = max(4.0, min(16.0, 4.0 + math.log1p(max(0, self.records[i][3]))))
            if d <= size + 5 and d < distance:
                best, distance = i, d
        return best

    def mousePressEvent(self, event):
        self._drag_pos = event.position()
        self._rotate_drag = event.button() == Qt.MouseButton.RightButton
        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._hit(event.position())
            if hit >= 0:
                self.node_clicked.emit(hit, bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier))
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        hit = self._hit(event.position())
        if hit >= 0:
            self.node_double_clicked.emit(hit)
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and self._rotate_drag and event.buttons() & Qt.MouseButton.RightButton:
            delta = event.position() - self._drag_pos
            self._auto_fit = False
            self._yaw += delta.x() * 0.008
            self._pitch = max(-1.25, min(1.25, self._pitch + delta.y() * 0.008))
            self._drag_pos = event.position()
            self._rebuild_spatial()
            self.update()
        elif self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.position() - self._drag_pos
            self._auto_fit = False
            self.pan += delta
            self._drag_pos = event.position()
            self._rebuild_spatial()
            self.update()
        hit = self._hit(event.position())
        if hit != self.hovered:
            self.hovered = hit
            self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        self._rotate_drag = False
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        old = self.zoom
        self._auto_fit = False
        self.zoom = max(1.0e-5, min(1.0e5,
                                    old * (1.12 if event.angleDelta().y() > 0 else 0.89)))
        cursor = event.position()
        self.pan = cursor + (self.pan - cursor) * (self.zoom / old)
        self._rebuild_spatial()
        self.update()

    # ── window-wide drawing ──────────────────────────────────────────────
    def attach_overlay(self, overlay):
        self._overlay = overlay

    def content_bounds(self):
        b = self._bounds
        return None if b is None else QRectF(b[0], b[1], b[2], b[3])

    def update(self, *args):                                    # noqa: A003
        super().update(*args)
        ov = getattr(self, "_overlay", None)
        if ov is not None and ov.isVisible():
            ov.refresh()

    def resizeEvent(self, event):                               # noqa: N802
        super().resizeEvent(event)
        ov = getattr(self, "_overlay", None)
        if ov is not None:
            ov.invalidate()
        self._queue_refit()

    def showEvent(self, event):                                 # noqa: N802
        super().showEvent(event)
        self._queue_refit()

    def _queue_refit(self):
        # Records can arrive (from the cache) before the window is laid out, so the
        # start view is re-applied, once per burst of events, until the user moves the map.
        if self._auto_fit and self.records and not self._refit_queued:
            self._refit_queued = True
            QTimer.singleShot(0, self._auto_refit)

    def _auto_refit(self):
        self._refit_queued = False
        if self._auto_fit and self.records and self.isVisible() and self.width() > 120:
            self.fit_to_view(initial=True)

    def moveEvent(self, event):                                 # noqa: N802
        super().moveEvent(event)
        ov = getattr(self, "_overlay", None)
        if ov is not None:
            ov.invalidate()

    def _color(self, color: str, alpha: int):
        key = (color, alpha)
        c = self._color_cache.get(key)
        if c is None:
            if len(self._color_cache) > 256:
                self._color_cache.clear()
            c = self._color_cache[key] = qcol(color, alpha)
        return c

    def _pen(self, color: str, alpha: int, width: float):
        key = (color, alpha, width)
        pen = self._pen_cache.get(key)
        if pen is None:
            if len(self._pen_cache) > 256:
                self._pen_cache.clear()
            pen = self._pen_cache[key] = QPen(self._color(color, alpha), width)
        return pen

    def paintEvent(self, _event):
        p = QPainter(self)
        p.fillRect(self.rect(), qcol("#000000"))
        if not self.records:
            p.setPen(qcol(C.TEXT_DIM))
            p.setFont(QFont("Courier New", 9))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Select a drive to map its files")
        else:
            ov = getattr(self, "_overlay", None)
            if ov is None or not ov.isVisible():
                # standalone fallback: draw inside the canvas itself
                self.paint_map(p, QRectF(self.rect()))
        p.end()

    def paint_map(self, p: QPainter, view_rect: QRectF):
        """Draw the neural map. `view_rect` is the part of canvas space that is
        actually on screen (for the window-wide layer: the dirty region of the
        whole AURA window), so nothing is clipped at the canvas edge."""
        p.setRenderHint(QPainter.RenderHint.Antialiasing, len(self._render_nodes) <= 700)
        # Margin >= the biggest ball (glow included) so balls never pop at the edge.
        left, top = view_rect.left() - 40.0, view_rect.top() - 40.0
        right, bottom = view_rect.right() + 40.0, view_rect.bottom() + 40.0
        records, visible, screen = self.records, self.visible, self._screen
        filtered, path_nodes = self.filtered, self.path_nodes
        cats = _NEURAL_CATEGORIES
        n_cat = len(cats)

        edge_count = 0
        for i in self._render_nodes:
            record = records[i]
            parent = record[0]
            if parent < 0 or parent not in visible:
                continue
            if edge_count >= self._MAX_RENDER_EDGES:
                break
            a_pos, b_pos = screen(i), screen(parent)
            ax, ay, bx, by = a_pos.x(), a_pos.y(), b_pos.x(), b_pos.y()
            # keep every line that crosses the visible area, even if both ends are off-screen
            if (ax < left and bx < left) or (ax > right and bx > right) \
                    or (ay < top and by < top) or (ay > bottom and by > bottom):
                continue
            highlighted = i in path_nodes and parent in path_nodes
            a = 150 if highlighted else (38 if filtered is not None and i not in filtered else 78)
            edge_color = C.PRI if highlighted else cats[record[5] if record[5] < n_cat else 9][2]
            p.setPen(self._pen(edge_color, a, 1.5 if highlighted else 1.0))
            p.drawLine(a_pos, b_pos)
            edge_count += 1

        top_cat = _NEURAL_CAT_INDEX["top"]
        selected, secondary, hovered, zoom = self.selected, self.secondary, self.hovered, self.zoom
        if self._label_font is None:
            self._label_font = QFont("Courier New", 7)
        for i in self._render_nodes:
            pos = screen(i)
            x, y = pos.x(), pos.y()
            if x < left or x > right or y < top or y > bottom:
                continue
            record = records[i]
            cat = record[5] if record[5] < n_cat else 9
            color = cats[cat][2]
            dim = filtered is not None and i not in filtered
            highlighted = i in path_nodes
            radius = 7.0 if record[6] else 4.0
            radius += min(8.0, math.log1p(max(0, record[3])) * 0.35)
            if i == selected or i == secondary or i == hovered:
                radius += 3
            fill = C.PRI if highlighted else color
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._color(fill, 90 if dim else 230))
            p.drawEllipse(pos, radius * 2.1, radius * 2.1)
            p.setBrush(self._color(fill, 80 if dim else 245))
            p.drawEllipse(pos, radius, radius)
            if i in (0, selected, hovered) or (record[5] == top_cat and zoom > 0.55):
                p.setPen(self._color(C.TEXT, 150 if not dim else 45))
                p.setFont(self._label_font)
                p.drawText(pos + QPointF(radius + 4, 3), record[1][:28])


class _NeuralMapOverlay(QWidget):
    """Transparent, mouse-transparent layer spanning the whole AURA window.

    The map is drawn here instead of inside the canvas widget, so the only
    boundary left is the window itself. The canvas keeps all the input and
    state; the neural HUD widgets (control panel, legend, drive tray, orb,
    buttons) are cut out so the map never paints over them. Only the dirty
    rectangle around the node cloud is repainted, which keeps the cost low."""

    def __init__(self, host: QWidget, view):
        super().__init__(host)
        self._host = host
        self._view = view
        self._last = None
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setGeometry(host.rect())
        host.installEventFilter(self)
        self.hide()

    def eventFilter(self, obj, event):                          # noqa: N802
        if obj is self._host and event.type() == QEvent.Type.Resize:
            self.setGeometry(self._host.rect())
            self._last = None
        return False

    def invalidate(self):
        self._last = None
        if self.isVisible():
            self.update()

    def showEvent(self, event):                                 # noqa: N802
        super().showEvent(event)
        self._view._orb._status_external = True
        self._view._orb.update()

    def hideEvent(self, event):                                 # noqa: N802
        super().hideEvent(event)
        self._view._orb._status_external = False
        self._view._orb.update()

    def refresh_status(self):
        orb = self._view._orb
        if self.isVisible() and orb.isVisible():
            self.update(orb.status_rect().translated(orb.mapTo(self._host, QPoint(0, 0))))

    def refresh(self):
        canvas = self._view._canvas
        bounds = canvas.content_bounds()
        if bounds is None:
            self._last = None
            self.update()
            return
        off = canvas.mapTo(self._host, QPoint(0, 0))
        now = bounds.translated(off.x(), off.y())
        dirty = now if self._last is None else now.united(self._last)
        self._last = now
        self.update(dirty.toAlignedRect().intersected(self.rect()))

    def paintEvent(self, event):                                # noqa: N802
        view = self._view
        canvas = view._canvas
        if not canvas.records or not view.isVisible():
            return
        from PyQt6.QtGui import QRegion as _NmRegion
        p = QPainter(self)
        hole = _NmRegion()
        for w in view.hud_widgets():
            if w.isVisible():
                origin = w.mapTo(self._host, QPoint(0, 0))
                shape = w.hole_region() if hasattr(w, "hole_region") else _NmRegion(QRect(QPoint(0, 0), w.size()))
                hole = hole.united(shape.translated(origin))
        p.setClipRegion(_NmRegion(event.rect()).subtracted(hole))
        off = canvas.mapTo(self._host, QPoint(0, 0))
        p.translate(off.x(), off.y())
        canvas.paint_map(p, QRectF(event.rect()).translated(-off.x(), -off.y()))
        orb = view._orb
        if orb.isVisible():
            p.resetTransform()
            origin = orb.mapTo(self._host, QPoint(0, 0))
            if event.rect().intersects(orb.status_rect().translated(origin)):
                orb.paint_status(p, origin)
        p.end()

class _NeuralOrb(QWidget):
    def __init__(self, hud: HudCanvas, name: str, parent=None):
        super().__init__(parent)
        self.hud = hud
        self.name = name
        self._angle = 0.0
        self._status_external = False
        self._last_state = ""
        self.setMinimumSize(142, 168)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def hole_region(self):
        """Footprint of what the orb really paints (disc + tick ring + status
        line), so the map layer is only cut out there, not around a whole square."""
        from PyQt6.QtGui import QRegion
        cx = self.width() / 2.0
        r = min(62.0, max(42.0, self.width() * 0.39)) + 14.0
        return QRegion(QRect(int(cx - r), int(74 - r), int(2 * r), int(2 * r)),
                       QRegion.RegionType.Ellipse)

    def _state(self) -> str:
        return "MUTED" if self.hud.muted else "SPEAKING" if self.hud.speaking else "ONLINE"

    def status_rect(self) -> QRect:
        return QRect(int(self.width() / 2.0 - 70), 146, 140, 20)

    def paint_status(self, p: QPainter, origin: QPoint):
        """Status line ("● ONLINE"), drawn by the map layer so it sits on top of the
        balls with no box behind it."""
        state = self._state()
        col = C.GREEN if state == "ONLINE" else (C.MUTED_C if state == "MUTED" else C.PRI)
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(qcol(col, 210))
        p.drawText(QRectF(origin.x(), origin.y() + 148, self.width(), 16),
                   Qt.AlignmentFlag.AlignCenter, f"● {state}")

    def _tick(self):
        if _MOTION_ON:
            self._angle = (self._angle + 1.2) % 360
        if self._status_external:
            state = self._state()
            if state != self._last_state:
                self._last_state = state
                ov = getattr(self.parentWidget(), "_overlay", None)
                if ov is not None:
                    ov.refresh_status()
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, 74.0
        r = min(62.0, max(42.0, self.width() * 0.39))
        muted = self.hud.muted
        ring_col = C.MUTED_C if muted else "#38bdf8"
        p.setPen(QPen(qcol(C.MUTED_C if muted else C.PRI, 32), 1))
        p.setBrush(qcol("#1a060b" if muted else "#061117", 220))
        p.drawEllipse(QPointF(cx, cy), r + 10, r + 10)
        p.save()
        p.translate(cx, cy)
        p.rotate(self._angle)
        p.setPen(QPen(qcol(ring_col, 150), 2))
        p.drawArc(QRectF(-r - 7, -r - 7, (r + 7) * 2, (r + 7) * 2), 20 * 16, 110 * 16)
        p.restore()
        p.setPen(QPen(qcol(ring_col, 135), 1))
        for deg in range(0, 360, 10):
            rad = math.radians(deg)
            p.drawLine(QPointF(cx + (r + 8) * math.cos(rad), cy + (r + 8) * math.sin(rad)),
                       QPointF(cx + (r + 13) * math.cos(rad), cy + (r + 13) * math.sin(rad)))
        self.hud._draw_orb(p, cx, cy, r * 2.0)
        p.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        p.setPen(qcol(C.MUTED_C if muted else C.WHITE, 220))
        p.drawText(QRectF(0, cy - 5, self.width(), 18), Qt.AlignmentFlag.AlignCenter, self.name)
        if not self._status_external:
            state = self._state()
            st_col = C.GREEN if state == "ONLINE" else (C.MUTED_C if state == "MUTED" else C.PRI)
            p.setPen(qcol(st_col, 210))
            p.drawText(QRectF(0, 148, self.width(), 16), Qt.AlignmentFlag.AlignCenter, f"● {state}")


# ── Neural map: futuristic HUD chrome (scoped styling, chamfered frames) ─────────────
from PyQt6.QtGui import (QPolygonF as _NmPolygonF, QLinearGradient as _NmGrad,
                         QPainterPath as _NmPath, QPen as _NmPen,
                         QColor as _NmColor, QPainter as _NmPainter)


def _nm_rgba(hex_color: str, alpha: int) -> str:
    c = _NmColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha})"


def _nm_color(hex_color: str, alpha: int = 255) -> "_NmColor":
    c = _NmColor(hex_color)
    c.setAlpha(alpha)
    return c


class _NmFrame(_MoPanel):
    """Glass HUD frame: chamfered corners, accent edge lights, corner ticks.
    Painted by hand so child widgets never inherit a border or background."""

    def __init__(self, parent=None, cut: int = 14):
        super().__init__(parent)
        self._cut = cut

    def paintEvent(self, _event):                       # noqa: N802
        p = _NmPainter(self)
        p.setRenderHint(_NmPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        c = float(self._cut)
        path = _NmPath()
        path.moveTo(r.left() + c, r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - c)
        path.lineTo(r.right() - c, r.bottom())
        path.lineTo(r.left(), r.bottom())
        path.lineTo(r.left(), r.top() + c)
        path.closeSubpath()

        body = _NmGrad(r.topLeft(), r.bottomLeft())
        body.setColorAt(0.0, QColor(8, 6, 4, 244))
        body.setColorAt(1.0, QColor(2, 2, 2, 250))
        p.fillPath(path, body)

        glow = _NmGrad(r.topLeft(), QPointF(r.left(), r.top() + 90))
        glow.setColorAt(0.0, _nm_color(C.PRI, 42))
        glow.setColorAt(1.0, _nm_color(C.PRI, 0))
        p.fillPath(path, glow)

        p.setPen(_NmPen(_nm_color(C.BORDER_A, 210), 1.0))
        p.drawPath(path)

        pri = _NmPen(_nm_color(C.PRI), 2.0)
        pri.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(pri)
        p.drawLine(QPointF(r.left(), r.top() + c), QPointF(r.left() + c, r.top()))
        p.drawLine(QPointF(r.right(), r.bottom() - c), QPointF(r.right() - c, r.bottom()))
        p.drawLine(QPointF(r.left() + c + 10, r.top()), QPointF(r.left() + c + 58, r.top()))
        p.drawLine(QPointF(r.right() - c - 58, r.bottom()), QPointF(r.right() - c - 10, r.bottom()))

        p.setPen(_NmPen(_nm_color(C.PRI, 150), 1.0))
        t = 6.0
        p.drawLine(QPointF(r.right() - t, r.top()), QPointF(r.right(), r.top()))
        p.drawLine(QPointF(r.right(), r.top()), QPointF(r.right(), r.top() + t))
        p.drawLine(QPointF(r.left(), r.bottom() - t), QPointF(r.left(), r.bottom()))
        p.drawLine(QPointF(r.left(), r.bottom()), QPointF(r.left() + t, r.bottom()))
        p.end()


class _NmCombo(QComboBox):
    """Combo box with a drawn chevron (a styled drop-down loses its native arrow)."""

    def paintEvent(self, event):                        # noqa: N802
        super().paintEvent(event)
        p = _NmPainter(self)
        p.setRenderHint(_NmPainter.RenderHint.Antialiasing, True)
        pen = _NmPen(_nm_color(C.PRI), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        cx, cy = self.width() - 14.0, self.height() / 2.0
        p.drawPolyline(_NmPolygonF([QPointF(cx - 4, cy - 2), QPointF(cx, cy + 2.5),
                                    QPointF(cx + 4, cy - 2)]))
        p.end()


def _neural_qss() -> str:
    pri, dim = C.PRI, C.BORDER_A
    mono = '"Courier New"'
    return f"""
#nmRoot {{ background: #000000; }}
#nmRoot QLabel {{ background: transparent; border: 0; color: {C.TEXT_MED};
    font-family: {mono}; font-size: 8pt; }}
#nmRoot QLabel#nmTitle {{ color: {pri}; }}
#nmRoot QLabel#nmDot {{ background: {pri}; border-radius: 0px; }}
#nmRoot QLabel#nmBar {{ background: {pri}; border-radius: 0px; }}
#nmRoot QLabel#nmSection {{ color: {C.TEXT_MED}; }}
#nmRoot QLabel#nmHint {{ color: {C.TEXT_DIM}; font-size: 7pt; }}
#nmRoot QLabel#nmRowLabel {{ color: {C.TEXT}; }}
#nmRoot QLabel#nmRowValue {{ color: {pri}; font-weight: bold; }}
#nmRoot QLabel#nmStats {{ color: {C.TEXT_DIM}; font-size: 7pt;
    background: {_nm_rgba('#000000', 130)}; border: 1px solid {C.BORDER};
    border-radius: 0px; padding: 4px 6px; }}
#nmRoot QLabel#nmInspector {{ color: {C.TEXT_MED}; background: {_nm_rgba(pri, 18)};
    border: 0; border-left: 2px solid {pri}; border-radius: 0px; padding: 8px 10px; }}
#nmRoot QLabel#nmProgress {{ color: {pri}; font-size: 7pt; }}

#nmRoot QPushButton {{ font-family: {mono}; font-size: 8pt; font-weight: bold;
    color: {pri}; background: {_nm_rgba(pri, 16)}; border: 1px solid {dim};
    border-radius: 0px; padding: 6px 10px; }}
#nmRoot QPushButton:hover {{ background: {_nm_rgba(pri, 46)}; border-color: {pri}; color: {C.WHITE}; }}
#nmRoot QPushButton:pressed {{ background: {_nm_rgba(pri, 80)}; }}
#nmRoot QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER};
    background: transparent; }}
#nmRoot QPushButton#nmPrimary {{ color: #040404; background: {pri}; border: 1px solid {pri}; }}
#nmRoot QPushButton#nmPrimary:hover {{ background: {C.WHITE}; border-color: {C.WHITE}; color: #040404; }}
#nmRoot QPushButton#nmPrimary:pressed {{ background: {C.TEXT_MED}; }}
#nmRoot QPushButton#nmPrimary:disabled {{ color: {C.TEXT_DIM}; background: {_nm_rgba(pri, 10)};
    border: 1px solid {C.BORDER}; }}
#nmRoot QPushButton#nmGhost {{ color: {C.TEXT_MED}; background: transparent; border: 0;
    text-align: left; padding: 3px 2px; }}
#nmRoot QPushButton#nmGhost:hover {{ color: {pri}; background: transparent; }}
#nmRoot QPushButton#nmTrayHead {{ color: {pri}; background: transparent; border: 0;
    text-align: left; padding: 2px 0; font-size: 9pt; }}
#nmRoot QPushButton#nmTrayHead:hover {{ color: {C.WHITE}; background: transparent; }}
#nmRoot QPushButton#nmChip {{ background: transparent; border: 0; border-radius: 0px;
    text-align: left; padding: 4px 6px; font-weight: normal; }}
#nmRoot QPushButton#nmChip:hover {{ background: {_nm_rgba('#ffffff', 20)}; }}
#nmRoot QPushButton#nmTool {{ padding: 0; font-size: 9pt; color: {pri};
    background: {_nm_rgba('#050505', 235)}; border: 1px solid {dim}; border-radius: 0px; }}
#nmRoot QPushButton#nmTool:hover {{ background: {_nm_rgba(pri, 60)}; border-color: {pri}; color: {C.WHITE}; }}

#nmRoot QLineEdit {{ background: {_nm_rgba('#000000', 150)}; color: {C.TEXT};
    border: 1px solid {dim}; border-radius: 0px; padding: 6px 8px;
    font-family: {mono}; font-size: 8pt; selection-background-color: {pri}; selection-color: #000; }}
#nmRoot QLineEdit:focus {{ border: 1px solid {pri}; background: {_nm_rgba(pri, 14)}; }}

#nmRoot QComboBox {{ background: {_nm_rgba('#000000', 150)}; color: {C.TEXT};
    border: 1px solid {dim}; border-radius: 0px; padding: 5px 30px 5px 8px;
    font-family: {mono}; font-size: 8pt; font-weight: bold; }}
#nmRoot QComboBox:hover, #nmRoot QComboBox:on {{ border-color: {pri}; }}
#nmRoot QComboBox::drop-down {{ border: 0; width: 26px; }}
#nmRoot QComboBox::down-arrow {{ image: none; width: 0; height: 0; }}
#nmRoot QComboBox QAbstractItemView {{ background: #050505; color: {C.TEXT};
    border: 1px solid {pri}; outline: 0; padding: 2px; font-family: {mono};
    selection-background-color: {_nm_rgba(pri, 80)}; selection-color: {C.WHITE}; }}

#nmRoot QSlider::groove:horizontal {{ height: 4px; background: {_nm_rgba(pri, 46)}; border-radius: 0px; }}
#nmRoot QSlider::sub-page:horizontal {{ background: {pri}; border-radius: 0px; }}
#nmRoot QSlider::handle:horizontal {{ width: 8px; height: 10px; margin: -4px 0;
    background: #040404; border: 2px solid {pri}; border-radius: 0px; }}
#nmRoot QSlider::handle:horizontal:hover {{ background: {pri}; }}

#nmRoot QCheckBox {{ color: {C.TEXT_MED}; spacing: 8px; font-family: {mono}; font-size: 8pt; }}
#nmRoot QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {dim};
    border-radius: 0px; background: {_nm_rgba('#000000', 150)}; }}
#nmRoot QCheckBox::indicator:hover {{ border-color: {pri}; }}
#nmRoot QCheckBox::indicator:checked {{ border-color: {pri};
    background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
        stop:0 {pri}, stop:0.5 {pri}, stop:0.56 {_nm_rgba('#000000', 150)},
        stop:1 {_nm_rgba('#000000', 150)}); }}

#nmRoot QScrollArea {{ background: transparent; border: 0; }}
#nmRoot QWidget#nmInner {{ background: transparent; }}
#nmRoot QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; }}
#nmRoot QScrollBar::handle:vertical {{ background: {_nm_rgba(pri, 110)}; border-radius: 0px; min-height: 28px; }}
#nmRoot QScrollBar::handle:vertical:hover {{ background: {pri}; }}
#nmRoot QScrollBar::add-line:vertical, #nmRoot QScrollBar::sub-line:vertical {{ height: 0; }}
#nmRoot QScrollBar::add-page:vertical, #nmRoot QScrollBar::sub-page:vertical {{ background: transparent; }}
"""


class NeuralMapView(QWidget):
    mode_back = pyqtSignal()

    def __init__(self, hud: HudCanvas, assistant_name: str, drive: str = "", parent=None):
        super().__init__(parent)
        self.hud = hud
        self._assistant_name = assistant_name
        self._worker = None
        self._records: list[tuple] = []
        self._selected = -1
        self._secondary = -1
        self._drive = drive or _neural_drives()[0]
        self._map_root = self._drive
        self._map_history: list[str] = []
        self._map_depth = 3
        self._scan_generation = 0
        self.setObjectName("nmRoot")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._qss_cache = ""
        self._overlay = None
        self._canvas = _NeuralMapCanvas(self)
        self._orb = _NeuralOrb(hud, assistant_name, self)

        # ── control panel: fixed header + scrolling body (never squashes rows) ──
        self._panel = _NmFrame(self, cut=16)
        outer = QVBoxLayout(self._panel)
        outer.setContentsMargins(16, 16, 8, 18)
        outer.setSpacing(8)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 8, 0)
        head.setSpacing(8)
        dot = QLabel()
        dot.setObjectName("nmDot")
        dot.setFixedSize(8, 8)
        title = QLabel("NEURAL MAP")
        title.setObjectName("nmTitle")
        title_font = QFont("Courier New", 12, QFont.Weight.Bold)
        title_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        title.setFont(title_font)
        head.addWidget(dot)
        head.addWidget(title)
        head.addStretch(1)
        outer.addLayout(head)
        self._stats = QLabel("0 folders · 0 files · ready")
        self._stats.setObjectName("nmStats")
        self._stats.setWordWrap(True)
        stats_wrap = QHBoxLayout()
        stats_wrap.setContentsMargins(0, 0, 8, 0)
        stats_wrap.addWidget(self._stats)
        outer.addLayout(stats_wrap)

        scroll = QScrollArea(self._panel)
        scroll.setObjectName("nmScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        inner = QWidget()
        inner.setObjectName("nmInner")
        inner.setAutoFillBackground(False)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(0, 2, 8, 0)
        lay.setSpacing(8)

        back = QPushButton("←  STANDARD")
        back.setObjectName("nmGhost")
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.clicked.connect(self.mode_back.emit)
        lay.addWidget(back)
        self._map_back = QPushButton("←  PREVIOUS MAP")
        self._map_back.setObjectName("nmGhost")
        self._map_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self._map_back.clicked.connect(self._go_back_map)
        self._map_back.hide()
        lay.addWidget(self._map_back)

        # Kept (hidden) because MainWindow persists the drive through _drive_box.
        self._drive_box = _NmCombo()
        self._drive_box.addItems(_neural_drives())
        self._drive_box.setCurrentText(self._drive)
        self._drive_box.currentTextChanged.connect(self._drive_changed)
        lay.addWidget(self._drive_box)
        row = QHBoxLayout()
        self._rescan = QPushButton("RESCAN")
        self._rescan.clicked.connect(self.scan)
        self._cancel = QPushButton("CANCEL")
        self._cancel.clicked.connect(self.cancel_scan)
        row.addWidget(self._rescan)
        row.addWidget(self._cancel)
        lay.addLayout(row)

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search the drive...")
        self._search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(lambda: self._search_changed(self._search.text()))
        self._search.textChanged.connect(lambda _text: self._search_timer.start())
        lay.addWidget(self._search)

        self._nm_section(lay, "INSPECTOR")
        self._inspector = QLabel("Click a node to focus it.")
        self._inspector.setObjectName("nmInspector")
        self._inspector.setTextFormat(Qt.TextFormat.RichText)
        self._inspector.setWordWrap(True)
        self._inspector.setMinimumHeight(64)
        self._inspector.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        lay.addWidget(self._inspector)
        self._open_button = QPushButton("OPEN IN EXPLORER")
        self._open_button.setObjectName("nmPrimary")
        self._open_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_button.setEnabled(False)
        self._open_button.setToolTip("Open the folder currently used as the neural-map root")
        self._open_button.clicked.connect(self.open_selected)
        lay.addWidget(self._open_button)

        self._nm_section(lay, "TOP HUBS")
        self._hubs = QVBoxLayout()
        self._hubs.setSpacing(0)
        lay.addLayout(self._hubs)

        self._nm_section(lay, "FORCES")
        self._repel = QSlider(Qt.Orientation.Horizontal)
        self._repel.setRange(1, 100)
        self._repel.setValue(42)
        self._link = QSlider(Qt.Orientation.Horizontal)
        self._link.setRange(1, 100)
        self._link.setValue(50)
        self._nm_slider_row(lay, "Repel", self._repel)
        self._nm_slider_row(lay, "Link length", self._link)
        self._repel.valueChanged.connect(
            lambda value: self._canvas.set_forces(value, self._link.value()))
        self._link.valueChanged.connect(
            lambda value: self._canvas.set_forces(self._repel.value(), value))

        self._nm_section(lay, "ROTATION", "right-drag the map")
        self._yaw_slider = QSlider(Qt.Orientation.Horizontal)
        self._yaw_slider.setRange(-180, 180)
        self._pitch_slider = QSlider(Qt.Orientation.Horizontal)
        self._pitch_slider.setRange(-90, 90)
        self._nm_slider_row(lay, "Transverse", self._yaw_slider, "{}°")
        self._nm_slider_row(lay, "Longitudinal", self._pitch_slider, "{}°")
        self._yaw_slider.valueChanged.connect(
            lambda value: self._canvas.set_rotation(math.radians(value),
                                                    math.radians(self._pitch_slider.value())))
        self._pitch_slider.valueChanged.connect(
            lambda value: self._canvas.set_rotation(math.radians(self._yaw_slider.value()),
                                                    math.radians(value)))

        self._nm_section(lay, "DISPLAY")
        self._include_system = QCheckBox("Include system folders")
        self._include_system.setCursor(Qt.CursorShape.PointingHandCursor)
        self._include_system.toggled.connect(lambda _checked: self.scan())
        lay.addWidget(self._include_system)
        self._progress = QLabel("")
        self._progress.setObjectName("nmProgress")
        lay.addWidget(self._progress)
        lay.addStretch(1)
        self._canvas.node_clicked.connect(self._node_clicked)
        self._canvas.node_double_clicked.connect(self._node_double_clicked)

        # ── filter legend ────────────────────────────────────────────────
        self._legend = _NmFrame(self, cut=12)
        legend_lay = QVBoxLayout(self._legend)
        legend_lay.setContentsMargins(14, 14, 10, 16)
        legend_lay.setSpacing(1)
        self._nm_section(legend_lay, "FILTER")
        self._legend_buttons = []
        for cat_id, label, color in _NEURAL_CATEGORIES:
            button = QPushButton(f"●  {label}")
            button.setObjectName("nmChip")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(f"color: {color};")
            button.clicked.connect(lambda _checked=False, c=cat_id: self._filter_category(c))
            legend_lay.addWidget(button)
            self._legend_buttons.append((button, cat_id, label))

        # ── floating tools ───────────────────────────────────────────────
        self._panel_toggle = QPushButton("«", self)
        self._panel_toggle.setObjectName("nmTool")
        self._panel_toggle.setFixedSize(26, 26)
        self._panel_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._panel_toggle.clicked.connect(self._toggle_panel)
        self._fit_button = QPushButton("FIT", self)
        self._fit_button.setObjectName("nmTool")
        self._fit_button.setFixedSize(52, 26)
        self._fit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._fit_button.clicked.connect(self._canvas.fit_to_view)
        self._drive_box.hide()
        self._rescan.hide()
        self._cancel.hide()

        # ── drive tray ───────────────────────────────────────────────────
        self._drive_tray = _NmFrame(self, cut=10)
        tray_lay = QVBoxLayout(self._drive_tray)
        tray_lay.setContentsMargins(14, 11, 14, 14)
        tray_lay.setSpacing(8)
        self._drive_tray_toggle = QPushButton("DRIVES  ˄")
        self._drive_tray_toggle.setObjectName("nmTrayHead")
        self._drive_tray_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drive_tray_toggle.clicked.connect(self._toggle_drive_tray)
        tray_lay.addWidget(self._drive_tray_toggle)
        self._drive_tray_body = QWidget(self._drive_tray)
        body_lay = QVBoxLayout(self._drive_tray_body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(8)
        self._tray_drive_box = _NmCombo()
        self._tray_drive_box.addItems(_neural_drives())
        self._tray_drive_box.setCurrentText(self._drive)
        self._tray_drive_box.currentTextChanged.connect(self._drive_changed)
        body_lay.addWidget(self._tray_drive_box)
        tray_buttons = QHBoxLayout()
        tray_buttons.setSpacing(6)
        tray_rescan = QPushButton("RESCAN")
        tray_rescan.setObjectName("nmPrimary")
        tray_rescan.setCursor(Qt.CursorShape.PointingHandCursor)
        tray_rescan.clicked.connect(self.scan)
        tray_cancel = QPushButton("CANCEL")
        tray_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        tray_cancel.clicked.connect(self.cancel_scan)
        tray_buttons.addWidget(tray_rescan)
        tray_buttons.addWidget(tray_cancel)
        body_lay.addLayout(tray_buttons)
        tray_lay.addWidget(self._drive_tray_body)
        self._apply_theme()
        self._panel.show()
        self._legend.show()
        self._drive_tray.show()
        self.scan()

    # ── HUD chrome helpers ───────────────────────────────────────────────
    def _apply_theme(self):
        qss = _neural_qss()
        if qss != self._qss_cache:
            self._qss_cache = qss
            self.setStyleSheet(qss)
        for frame in (self._panel, self._legend, self._drive_tray):
            frame.update()

    def _nm_section(self, layout, text: str, hint: str = ""):
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 0)
        row.setSpacing(7)
        bar = QLabel()
        bar.setObjectName("nmBar")
        bar.setFixedSize(3, 11)
        label = QLabel(text)
        label.setObjectName("nmSection")
        font = QFont("Courier New", 8, QFont.Weight.Bold)
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)
        label.setFont(font)
        row.addWidget(bar)
        row.addWidget(label)
        if hint:
            note = QLabel(hint)
            note.setObjectName("nmHint")
            row.addWidget(note)
        row.addStretch(1)
        layout.addLayout(row)

    def _nm_slider_row(self, layout, title: str, slider, fmt: str = "{}"):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        name = QLabel(title)
        name.setObjectName("nmRowLabel")
        value = QLabel(fmt.format(slider.value()))
        value.setObjectName("nmRowValue")
        row.addWidget(name)
        row.addStretch(1)
        row.addWidget(value)
        layout.addLayout(row)
        slider.setCursor(Qt.CursorShape.PointingHandCursor)
        layout.addWidget(slider)
        slider.valueChanged.connect(lambda v, lab=value, f=fmt: lab.setText(f.format(v)))

    def hud_widgets(self):
        return (self._panel, self._legend, self._drive_tray, self._orb,
                self._panel_toggle, self._fit_button)

    def attach_overlay(self, overlay):
        """Hand the map over to a window-wide layer (see _NeuralMapOverlay)."""
        self._overlay = overlay
        self._canvas.attach_overlay(overlay)
        overlay.setVisible(self.isVisible())

    def showEvent(self, event):
        super().showEvent(event)
        if self._overlay is not None:
            self._overlay.show()
            self._overlay.invalidate()
        # Lay the side panels out as soon as the page is on screen, so they
        # start expanded instead of waiting for a later resize.
        self._layout_overlays()
        QTimer.singleShot(0, self._layout_overlays)

    def hideEvent(self, event):
        super().hideEvent(event)
        if self._overlay is not None:
            self._overlay.hide()

    def resizeEvent(self, event):
        self._layout_overlays()
        super().resizeEvent(event)

    def _layout_overlays(self):
        w, h = self.width(), self.height()
        panel_w = min(228, max(190, int(w * 0.24))) if not self._panel.isHidden() else 0
        weather = getattr(self.window(), "_weather_widget", None)
        panel_y = 10
        if weather is not None and weather.isVisible():
            try:
                below = weather.mapToGlobal(QPoint(0, weather.height() + 8))
                panel_y = max(10, self.mapFromGlobal(below).y())
            except Exception:
                pass
        panel_h = min(640, max(120, h - panel_y - 10))
        self._panel.setGeometry(10, panel_y + (16 if panel_w else 0), panel_w, max(120, panel_h - (16 if panel_w else 0)))
        self._canvas.setGeometry(panel_w + 18, 0, max(1, w - panel_w - 18), h)
        self._orb.setGeometry(max(panel_w + 20, w - 190), max(10, h - 190), 180, 180)
        legend_h = max(150, self._legend.sizeHint().height())
        self._legend.setGeometry(max(panel_w + 28, w - 178), 12, 166, legend_h)
        self._panel_toggle.move(10 if panel_w else 12, 10)
        self._panel_toggle.raise_()
        self._panel_toggle.setText("«" if panel_w else "»")
        self._fit_button.move(max(panel_w + 26, (w - self._fit_button.width()) // 2), 10)
        tray_w = 200
        tray_x = panel_w + 26
        tray_y = panel_y
        tray_x = max(panel_w + 18, min(tray_x, max(panel_w + 18, w - tray_w - 8)))
        tray_y = max(42, min(tray_y, max(42, h - self._drive_tray.height() - 8)))
        self._drive_tray.setGeometry(tray_x, tray_y, tray_w, self._drive_tray.sizeHint().height())
        main = self.window()
        if getattr(main, "_notification_panel", None) is not None:
            QTimer.singleShot(0, main._position_notification_panel)

    def _toggle_panel(self):
        self._panel.setVisible(self._panel.isHidden())
        self._layout_overlays()
        self._canvas.update()

    def _toggle_drive_tray(self):
        expanded = self._drive_tray_body.isHidden()
        self._drive_tray_body.setVisible(expanded)
        self._drive_tray_toggle.setText("DRIVES  ˄" if expanded else "DRIVES  ˅")
        self._layout_overlays()

    def set_active(self, active: bool):
        if active:
            self._apply_theme()
            self._canvas.request_initial_view()
            if self._canvas.records:
                self._canvas.fit_to_view(initial=True)
        self._canvas.set_active(active)
        if not active:
            self.cancel_scan()

    def cancel_scan(self):
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()

    def _drive_changed(self, drive: str):
        self._drive = drive
        self._map_root = drive
        self._map_history.clear()
        self._map_back.hide()
        for box in (self._drive_box, self._tray_drive_box):
            if box.currentText() != drive:
                box.blockSignals(True)
                box.setCurrentText(drive)
                box.blockSignals(False)
        self.scan()

    def scan(self):
        self.cancel_scan()
        self._canvas.request_initial_view()
        self._scan_generation += 1
        generation = self._scan_generation
        cached = _neural_cache_path(self._map_root)
        try:
            data = json.loads(cached.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                self._apply_records([tuple(item) for item in data], 0.0, "cached")
        except Exception:
            pass
        self._progress.setText("SCANNING...")
        self._worker = _NeuralScanWorker(
            self._map_root, self._include_system.isChecked(), self._map_depth, self
        )
        self._worker.batch.connect(
            lambda records, more, message, token=generation:
            self._batch(records, more, message) if token == self._scan_generation else None
        )
        self._worker.finished_scan.connect(
            lambda records, elapsed, error, token=generation:
            self._scan_finished(records, elapsed, error) if token == self._scan_generation else None
        )
        self._worker.start()

    def _batch(self, records, more, message):
        self._apply_records(records, 0.0, message)

    def _scan_finished(self, records, elapsed, error):
        if records:
            self._apply_records(records, elapsed, error or "ready")
            try:
                path = _neural_cache_path(self._map_root)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(records), encoding="utf-8")
            except Exception:
                pass
        self._progress.setText(error or "READY")
        self._worker = None

    def _apply_records(self, records, elapsed, status):
        fixed = []
        for i, item in enumerate(records[:6000]):
            parent, name, path, size, mtime, level, count = item
            cat = _NEURAL_CAT_INDEX["root"] if i == 0 else _neural_category(path, bool(count), level == 1)
            fixed.append((int(parent), str(name), str(path), int(size), float(mtime), cat, int(count)))
        self._records = fixed
        self._canvas.set_records(fixed)
        folders = sum(1 for item in fixed if item[6])
        root_name = Path(self._map_root).name or self._map_root
        self._stats.setText(f"{root_name}: {folders} folders · {max(0, len(fixed) - folders)} files · {elapsed:.1f}s {status}")
        self._refresh_hubs()
        self._refresh_legend()
        self._open_button.setEnabled(bool(self._map_root and os.path.isdir(self._map_root)))
        self._selected = -1
        self._secondary = -1
        self._canvas.selected = -1
        self._canvas.secondary = -1
        self._canvas.path_nodes.clear()

    def _refresh_legend(self):
        counts = [0] * len(_NEURAL_CATEGORIES)
        for record in self._records:
            cat = record[5] if 0 <= record[5] < len(counts) else len(counts) - 1
            counts[cat] += 1
        for button, cat_id, label in self._legend_buttons:
            button.setText(f"●  {label}  {counts[_NEURAL_CAT_INDEX[cat_id]]}")

    def _refresh_hubs(self):
        while self._hubs.count():
            item = self._hubs.takeAt(0)
            if item.widget(): item.widget().deleteLater()
        hubs = sorted(((i, r[6]) for i, r in enumerate(self._records) if r[6]), key=lambda x: x[1], reverse=True)[:7]
        for index, count in hubs:
            button = QPushButton(f"●  {self._records[index][1][:22]}   {max(0, count)}")
            button.setObjectName("nmChip")
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(f"color: {_NEURAL_CATEGORIES[self._records[index][5]][2]};")
            button.clicked.connect(lambda _checked=False, i=index: self._focus(i))
            self._hubs.addWidget(button)

    def _focus(self, index: int):
        if index < len(self._canvas.positions):
            self._canvas.selected = index
            point = self._canvas._screen(index)
            target = self._canvas.pan + QPointF(
                self._canvas.width() / 2 - point.x(),
                self._canvas.height() / 2 - point.y())
            if not _MOTION_ON:
                self._canvas.pan = target
            else:
                animation = QVariantAnimation(self._canvas)
                animation.setDuration(360)
                animation.setStartValue(self._canvas.pan)
                animation.setEndValue(target)
                animation.setEasingCurve(QEasingCurve.Type.OutCubic)
                animation.valueChanged.connect(lambda value: self._canvas.pan_to(value))
                animation.finished.connect(animation.deleteLater)
                self._canvas._fly_animation = animation
                animation.start()
            self._canvas.update()

    def _path_between(self, first: int, second: int = -1) -> set[int]:
        def ancestors(index):
            chain = []
            seen = set()
            while 0 <= index < len(self._records) and index not in seen:
                seen.add(index); chain.append(index)
                index = self._records[index][0]
            return chain
        first_chain = ancestors(first)
        if second < 0:
            return set(first_chain)
        second_chain = ancestors(second)
        common = set(first_chain).intersection(second_chain)
        if not common:
            return set(first_chain + second_chain)
        join = next(index for index in first_chain if index in common)
        return set(first_chain[:first_chain.index(join) + 1] + second_chain[:second_chain.index(join) + 1])

    def _node_clicked(self, index: int, shift: bool):
        if shift and self._selected >= 0:
            self._secondary = index
            self._canvas.secondary = index
        else:
            self._selected = index
            self._secondary = -1
            self._canvas.selected = index
            self._canvas.secondary = -1
        self._canvas.path_nodes = self._path_between(
            self._selected, self._secondary)
        record = self._records[index]
        try:
            modified = time.strftime("%Y-%m-%d %H:%M", time.localtime(record[4]))
        except Exception:
            modified = "unknown"
        from html import escape as _esc
        _path = _esc(str(record[2])).replace("\\", "\\\u200b").replace("/", "/\u200b")
        self._inspector.setText(
            f"<div style='color:{C.WHITE};font-weight:bold'>{_esc(str(record[1]))}</div>"
            f"<div style='color:{C.TEXT_DIM}'>{_path}</div>"
            f"<div style='color:{C.PRI};margin-top:4px'>{_fmt_size(record[3])} · {max(0, record[6])} items</div>"
            f"<div style='color:{C.TEXT_DIM}'>modified {modified}</div>")
        self._open_button.setEnabled(True)
        self._canvas.update()
        if not shift and record[6] and index != 0:
            QTimer.singleShot(0, lambda path=record[2]: self._enter_folder(path))

    def _enter_folder(self, path: str):
        if not path or not os.path.isdir(path) or path == self._map_root:
            return
        self.cancel_scan()
        self._map_history.append(self._map_root)
        self._map_root = os.path.abspath(path)
        self._map_back.show()
        self.scan()

    def _go_back_map(self):
        if not self._map_history:
            self._map_back.hide()
            return
        self.cancel_scan()
        self._map_root = self._map_history.pop()
        self._map_back.setVisible(bool(self._map_history))
        self.scan()

    def open_folder_command(self, text: str) -> bool:
        match = re.search(
            r"\b(?:show|open|display)\s+(?:the\s+)?(?:neural\s+)?map\s+of\s+(?:folder\s+)?[\"']?(.+?)[\"']?\s*$",
            (text or "").strip(), re.IGNORECASE,
        )
        if not match:
            return False
        wanted = match.group(1).strip().rstrip(".?!")
        wanted_lower = wanted.casefold()
        candidates = [
            record[2] for record in self._records
            if record[6] and record[1].casefold() == wanted_lower
        ]
        if not candidates:
            candidates = [
                record[2] for record in self._records
                if record[6] and wanted_lower in record[1].casefold()
            ]
        if candidates:
            self._enter_folder(candidates[0])
            return True
        self._progress.setText(f"Folder not found: {wanted[:40]}")
        return True

    def _node_double_clicked(self, index: int):
        if index >= len(self._records) or not self._records[index][6]:
            return
        children = {i for i, record in enumerate(self._records) if record[0] == index}
        if children and children.issubset(self._canvas.visible):
            self._canvas.visible.difference_update(children)
        else:
            room = max(0, self._canvas._MAX_RENDER_NODES - len(self._canvas.visible))
            self._canvas.visible.update(sorted(children)[:room])
        self._canvas._render_nodes = sorted(self._canvas.visible)
        self._canvas._rebuild_spatial()
        self._canvas.path_nodes.intersection_update(self._canvas.visible)
        self._canvas.update()

    def _search_changed(self, text: str):
        needle = text.strip().lower()
        self._canvas.filtered = None if not needle else {i for i, r in enumerate(self._records) if needle in r[1].lower() or needle in r[2].lower()}
        self._progress.setText(f"{len(self._canvas.filtered or [])} matches" if needle else "READY")
        self._canvas.update()

    def _filter_category(self, category: str):
        cat = _NEURAL_CAT_INDEX.get(category, -1)
        if cat < 0:
            return
        current = self._canvas.filtered
        selected = {i for i, record in enumerate(self._records) if record[5] == cat}
        self._canvas.filtered = None if current == selected else selected
        self._canvas.update()

    def open_selected(self):
        path = self._map_root
        if not path or not os.path.exists(path):
            return
        try:
            if _OS == "Windows":
                if os.path.isdir(path):
                    os.startfile(path)  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["explorer.exe", f"/select,{os.path.abspath(path)}"], **_WIN_HIDE)
            elif _OS == "Darwin":
                if os.path.isdir(path):
                    subprocess.Popen(["open", path], **_WIN_HIDE)
                else:
                    subprocess.Popen(["open", "-R", path], **_WIN_HIDE)
            else:
                target = path if os.path.isdir(path) else os.path.dirname(path)
                subprocess.Popen(["xdg-open", target], **_WIN_HIDE)
        except Exception:
            pass

    def closeEvent(self, event):
        self.cancel_scan()
        self._canvas.set_active(False)
        super().closeEvent(event)


class _NeuralWinHeader(QWidget):
    """Draggable title bar for the standalone resizable Neural Map window."""

    def __init__(self, win: "_NeuralMapWindow"):
        super().__init__(win)
        self._win = win
        self._off = None
        self.setFixedHeight(28)
        self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.setStyleSheet("background: transparent; border: none;")

    def mousePressEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton and not (self._win.isFullScreen() or self._win.isMaximized()):
            h = self._win.windowHandle()
            try:
                if h is not None and h.startSystemMove():
                    ev.accept()
                    return
            except Exception:
                pass
            self._off = ev.globalPosition().toPoint() - self._win.frameGeometry().topLeft()
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if (ev.buttons() & Qt.MouseButton.LeftButton) and self._off is not None:
            self._win.move(ev.globalPosition().toPoint() - self._off)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._off = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.MouseButton.LeftButton:
            self._win.toggle_maximize()
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)


class _NeuralMapWindow(_FramelessEdges, QWidget):
    """Resizable, closable HUD window hosting the existing NeuralMapView."""

    closed_sig = pyqtSignal()

    def __init__(self, view: NeuralMapView, parent_win=None):
        super().__init__(parent_win, Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._main = parent_win
        self._view = view
        self._placed = False
        self._last_mask_key = None
        self._hud_cut = 11.0
        self._hud_header_h = 30.0
        self.setObjectName("NeuralMapWindow")
        self.setWindowTitle("A.U.R.A — Neural Map")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(720, 480)
        self.setStyleSheet("QWidget#NeuralMapWindow { background: transparent; border: none; }")

        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(8, 2, 8, 8)
        self._outer.setSpacing(2)

        hdr = _NeuralWinHeader(self)
        hl = QHBoxLayout(hdr)
        hl.setContentsMargins(10, 0, 2, 0)
        hl.setSpacing(6)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hl.addWidget(dot)
        ttl = QLabel("NEURAL MAP // DRIVE TOPOLOGY")
        ttl.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 2px; border: none;")
        hl.addWidget(ttl)
        hl.addStretch(1)

        self._max_btn = QPushButton("▢")
        self._max_btn.setFixedSize(18, 18)
        self._max_btn.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        self._max_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._max_btn.setToolTip("Maximise / restore")
        self._max_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; border-radius: 0px; }}"
            f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; background: {C.PRI_GHO}; }}"
        )
        self._max_btn.clicked.connect(self.toggle_maximize)
        hl.addWidget(self._max_btn)

        close_btn = QPushButton("✕")
        _style_angular_close_btn(close_btn, "Close Neural Map")
        close_btn.clicked.connect(self.close)
        hl.addWidget(close_btn)
        self._outer.addWidget(hdr)

        view.setParent(self)
        self._outer.addWidget(view, 1)

        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(14, 14)
        self._grip.setStyleSheet("background: transparent;")
        self._grip.raise_()

    def _sync_frame_mask(self) -> None:
        full = self.isMaximized() or self.isFullScreen()
        key = (bool(full), self.width(), self.height())
        if key == getattr(self, "_last_mask_key", None):
            return
        self._last_mask_key = key
        target_m = (2, 2, 2, 2) if full else (8, 2, 8, 8)
        if hasattr(self, "_outer"):
            cm = self._outer.contentsMargins()
            if (cm.left(), cm.top(), cm.right(), cm.bottom()) != target_m:
                self._outer.setContentsMargins(*target_m)
        if full:
            self.clearMask()
        else:
            self.setMask(_hud_frame_region(self.rect(), cut=self._hud_cut))

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self.isMaximized() or self.isFullScreen():
            r = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
            p.fillRect(self.rect(), QColor(4, 3, 2, 250))
            p.setPen(QPen(qcol(C.PRI), 1.0))
            p.drawRect(r)
            hy = r.top() + self._hud_header_h
            p.setPen(QPen(qcol(C.BORDER_A), 1.0))
            p.drawLine(QPointF(r.left(), hy), QPointF(r.right(), hy))
        else:
            _paint_hud_frame(
                p,
                QRectF(self.rect()),
                cut=self._hud_cut,
                accent_hex=C.PRI,
                header_h=self._hud_header_h,
                ticks=True,
                fan_side="left",
            )
        p.end()

    def toggle_maximize(self) -> None:
        if self.isMaximized():
            if hasattr(self, "_outer"):
                self._outer.setContentsMargins(8, 2, 8, 8)
            self._last_mask_key = None
            self.showNormal()
            self._max_btn.setText("▢")
            self._sync_frame_mask()
        else:
            if hasattr(self, "_outer"):
                self._outer.setContentsMargins(2, 2, 2, 2)
            self.clearMask()
            self._last_mask_key = None
            self.showMaximized()
            self._max_btn.setText("❐")
        self.update()

    def present(self) -> None:
        if not self._placed:
            self._placed = True
            try:
                screen = (self._main.screen() if self._main else None) or QApplication.primaryScreen()
                area = screen.availableGeometry()
            except Exception:
                area = QRect(0, 0, 1280, 800)
            w = max(self.minimumWidth(), int(area.width() * 0.84))
            h = max(self.minimumHeight(), int(area.height() * 0.82))
            self.setGeometry(
                area.left() + (area.width() - w) // 2,
                area.top() + (area.height() - h) // 2,
                w, h,
            )
        if self.isMinimized():
            self.showNormal()
        self._sync_frame_mask()
        self.show()
        self.raise_()
        self.activateWindow()

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._sync_frame_mask()
        if hasattr(self, "_grip"):
            self._grip.move(max(0, self.width() - 18), max(0, self.height() - 18))
            self._grip.setVisible(not (self.isMaximized() or self.isFullScreen()))
            self._grip.raise_()

    def closeEvent(self, ev):
        if _Motion.quitting:
            self._view.cancel_scan()
            self._view.set_active(False)
            super().closeEvent(ev)
            return
        ev.ignore()
        self.hide()
        self._view.set_active(False)
        self.closed_sig.emit()


# ═══════ NEURAL MAP MODE – END ═══════


class _WinCtl(QPushButton):
    """Window-control button (minimise / maximise-restore / close).

    The glyph is vector-drawn and every colour is read from the live palette at
    paint time, so accent re-theming and DPI scaling both just work."""

    def __init__(self, kind: str, tip: str, parent=None):
        super().__init__(parent)
        self._kind = kind                # "min" | "max" | "close"
        self._restored_icon = False      # True → draw the "restore" glyph
        self.setFixedSize(46, 38)
        self.setToolTip(tip)
        self.setAccessibleName(tip)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def set_restore_icon(self, on: bool) -> None:
        on = bool(on)
        if on != self._restored_icon:
            self._restored_icon = on
            self.setToolTip("Restore" if on else "Maximise")
            self.setAccessibleName(self.toolTip())
            self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        W, H = float(self.width()), float(self.height())
        close = self._kind == "close"
        hot = self.underMouse() or self.isDown()

        if hot:
            if close:
                bg = qcol(C.RED, 255 if self.isDown() else 225)
            else:
                bg = qcol(C.PRI, 70 if self.isDown() else 42)
            p.fillRect(QRectF(0, 0, W, H), bg)
            # slim accent edge along the bottom of a hovered button
            p.fillRect(QRectF(0, H - 2, W, 2), qcol(C.WHITE if close else C.PRI))

        if hot and close:
            col = qcol("#ffffff")
        elif hot:
            col = qcol(C.WHITE)
        else:
            col = qcol(C.TEXT_MED)
        pen = QPen(col, 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        cx, cy = W / 2.0, H / 2.0
        s = 5.0
        if self._kind == "min":
            p.drawLine(QPointF(cx - s, cy + 0.5), QPointF(cx + s, cy + 0.5))
        elif self._kind == "max":
            if self._restored_icon:
                o = 2.0
                p.drawRect(QRectF(cx - s, cy - s + o, 2 * s - o, 2 * s - o))
                p.drawPolyline(_NmPolygonF([
                    QPointF(cx - s + o, cy - s + o), QPointF(cx - s + o, cy - s),
                    QPointF(cx + s, cy - s), QPointF(cx + s, cy + s - o),
                    QPointF(cx + s - o, cy + s - o)]))
            else:
                p.drawRect(QRectF(cx - s, cy - s, 2 * s, 2 * s))
        else:
            p.drawLine(QPointF(cx - s, cy - s), QPointF(cx + s, cy + s))
            p.drawLine(QPointF(cx - s, cy + s), QPointF(cx + s, cy - s))
        p.end()


class AuraTitleBar(QWidget):
    """Frameless-window title bar: brand mark, title, and vector window controls.

    Drag to move (native system move, so Windows snap works), double-click to
    maximise / restore. All colours come from the live palette."""

    HEIGHT = 38

    def __init__(self, parent=None):
        super().__init__(parent)

        self._window = parent
        self._drag_pos = None
        self._active = True
        self._title = "A.U.R.A"
        self._subtitle = "AUTONOMOUS USER RESPONSIVE AGENT"

        self.setFixedHeight(self.HEIGHT)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addStretch(1)

        self.min_btn = _WinCtl("min", "Minimise")
        self.max_btn = _WinCtl("max", "Maximise")
        self.close_btn = _WinCtl("close", "Close")
        layout.addWidget(self.min_btn)
        layout.addWidget(self.max_btn)
        layout.addWidget(self.close_btn)

        self.min_btn.clicked.connect(self._window.showMinimized)
        self.max_btn.clicked.connect(self._toggle_maximize)
        self.close_btn.clicked.connect(self._window.close)

        self._window.installEventFilter(self)
        self._sync_state()

    # ── public ──────────────────────────────────────────────────────────────
    def set_title(self, title: str) -> None:
        self._title = str(title or "A.U.R.A")
        self.update()

    # ── state ───────────────────────────────────────────────────────────────
    def _sync_state(self) -> None:
        w = self._window
        self.max_btn.set_restore_icon(w.isMaximized() or w.isFullScreen())
        self._active = w.isActiveWindow()
        self.update()

    def _toggle_maximize(self):
        if self._window.isFullScreen():
            self._window.showNormal()
        elif self._window.isMaximized():
            self._window.showNormal()
        else:
            self._window.showMaximized()

    def eventFilter(self, obj, event):
        if obj is self._window and event.type() in (
                QEvent.Type.WindowStateChange, QEvent.Type.ActivationChange):
            self._sync_state()
        return False

    # ── painting ────────────────────────────────────────────────────────────
    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        W, H = float(self.width()), float(self.height())

        bg = QLinearGradient(0, 0, 0, H)
        bg.setColorAt(0.0, qcol(C.PRI_GHO, 255))
        bg.setColorAt(1.0, qcol(C.BG, 255))
        p.fillRect(QRectF(0, 0, W, H), QBrush(bg))

        # hairline along the bottom: accent on the left fading to the border colour
        rule = QLinearGradient(0, 0, W, 0)
        rule.setColorAt(0.0, qcol(C.PRI, 230 if self._active else 110))
        rule.setColorAt(0.35, qcol(C.BORDER_A, 200))
        rule.setColorAt(1.0, qcol(C.BORDER, 150))
        p.fillRect(QRectF(0, H - 1, W, 1), QBrush(rule))

        # brand mark: ring with a core
        mx, my = 24.0, H / 2.0 - 0.5
        accent = qcol(C.PRI, 255 if self._active else 140)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(accent, 1.4))
        p.drawEllipse(QPointF(mx, my), 8.0, 8.0)
        p.setPen(QPen(qcol(C.PRI, 110 if self._active else 60), 1.0))
        p.drawArc(QRectF(mx - 11.5, my - 11.5, 23.0, 23.0), 30 * 16, 100 * 16)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(accent))
        p.drawEllipse(QPointF(mx, my), 2.6, 2.6)

        # title + subtitle
        tf = QFont("Consolas", 11, QFont.Weight.Bold)
        tf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        p.setFont(tf)
        p.setPen(qcol(C.PRI if self._active else C.TEXT_DIM))
        p.drawText(QRectF(44, 0, 160, H),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._title)
        tw = QFontMetricsF(tf).horizontalAdvance(self._title) + 3 * len(self._title)

        sx = 44 + tw + 14
        p.setPen(QPen(qcol(C.BORDER_A, 200), 1))
        p.drawLine(QPointF(sx - 7, H / 2 - 7), QPointF(sx - 7, H / 2 + 7))
        sf = QFont("Consolas", 7)
        sf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.5)
        p.setFont(sf)
        p.setPen(qcol(C.TEXT_DIM))
        avail = max(0.0, W - self.min_btn.width() * 3 - sx - 12)
        if avail > 120:
            p.drawText(QRectF(sx, 0, avail, H),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       self._subtitle)
        p.end()

    # ── drag / double-click ─────────────────────────────────────────────────
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            h = self._window.windowHandle()
            if h is not None and not self._window.isFullScreen():
                try:
                    if h.startSystemMove():
                        event.accept()
                        return
                except Exception:
                    pass
            self._drag_pos = event.globalPosition().toPoint()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and not self._window.isMaximized():
            delta = event.globalPosition().toPoint() - self._drag_pos
            self._window.move(self._window.pos() + delta)
            self._drag_pos = event.globalPosition().toPoint()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._toggle_maximize()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _EdgeResizer(QObject):
    """Resize a frameless top-level window from every edge and corner.

    The window is fully covered by child widgets, so it never sees the mouse
    itself; this watches the application's mouse events instead, shows the
    right resize cursor near the border and hands the drag to the system
    (startSystemResize), which gives native behaviour including snap."""

    MARGIN = 6

    def __init__(self, window: QWidget):
        super().__init__(window)
        self._w = window
        self._cursor_on = False
        self._shape = None
        QApplication.instance().installEventFilter(self)

    def detach(self) -> None:
        self._clear()
        try:
            QApplication.instance().removeEventFilter(self)
        except Exception:
            pass

    def _active(self) -> bool:
        w = self._w
        return (w.isVisible() and not w.isMaximized()
                and not w.isFullScreen() and not w.isMinimized())

    def _edges_at(self, gp: QPoint):
        g = self._w.frameGeometry()
        if not g.contains(gp):
            return Qt.Edge(0)
        m = self.MARGIN
        ed = Qt.Edge(0)
        if gp.x() < g.left() + m:
            ed |= Qt.Edge.LeftEdge
        if gp.x() > g.right() - m:
            ed |= Qt.Edge.RightEdge
        if gp.y() < g.top() + m:
            ed |= Qt.Edge.TopEdge
        if gp.y() > g.bottom() - m:
            ed |= Qt.Edge.BottomEdge
        return ed

    @staticmethod
    def _cursor_for(ed):
        L, R = Qt.Edge.LeftEdge, Qt.Edge.RightEdge
        T, B = Qt.Edge.TopEdge, Qt.Edge.BottomEdge
        if (ed & L and ed & T) or (ed & R and ed & B):
            return Qt.CursorShape.SizeFDiagCursor
        if (ed & R and ed & T) or (ed & L and ed & B):
            return Qt.CursorShape.SizeBDiagCursor
        if ed & L or ed & R:
            return Qt.CursorShape.SizeHorCursor
        return Qt.CursorShape.SizeVerCursor

    def _set(self, shape) -> None:
        if shape == self._shape and self._cursor_on:
            return
        if self._cursor_on:
            QApplication.changeOverrideCursor(QCursor(shape))
        else:
            QApplication.setOverrideCursor(QCursor(shape))
            self._cursor_on = True
        self._shape = shape

    def _clear(self) -> None:
        if self._cursor_on:
            QApplication.restoreOverrideCursor()
            self._cursor_on = False
            self._shape = None

    def eventFilter(self, obj, event):
        try:
            t = event.type()
            if t not in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress):
                return False
            if not isinstance(obj, QWidget) or obj.window() is not self._w:
                self._clear()
                return False
            if not self._active():
                self._clear()
                return False
            if QApplication.mouseButtons() & ~Qt.MouseButton.LeftButton \
                    and t == QEvent.Type.MouseMove:
                return False
            ed = self._edges_at(event.globalPosition().toPoint())
            if not ed:
                self._clear()
                return False
            self._set(self._cursor_for(ed))
            if (t == QEvent.Type.MouseButtonPress
                    and event.button() == Qt.MouseButton.LeftButton):
                h = self._w.windowHandle()
                if h is not None and h.startSystemResize(ed):
                    self._clear()
                    return True
        except Exception:
            pass
        return False


# ═══════════════════════════════════════════════════════════════════════════
#  Background assistant orb — the compact "Hey AURA" HUD
#
#  A holographic core (the HUD's own data sphere wrapped in tick rings, counter
#  rotating arcs and a scanner sweep) beside a glass response panel with an
#  equalizer header. Everything is painted from the live palette, so accent
#  re-theming applies to it like every other panel.
#
#  Visibility is driven ONLY by window opacity, while resizing only ever moves
#  geometry. (They used to share one animation group: every streamed reply
#  chunk restarted the fade from the *current* opacity, so the orb that was
#  still fading in was frozen at ~0 and never became visible.)
# ═══════════════════════════════════════════════════════════════════════════
from PyQt6.QtGui import QPolygonF as _OrbPolygonF

_ORB_LABELS = {
    "LISTENING": "LISTENING", "IDLE_ACTIVE": "LISTENING",
    "USER_SPEAKING": "HEARING YOU", "PROCESSING": "THINKING",
    "THINKING": "THINKING", "STREAMING": "RESPONDING",
    "SPEAKING": "SPEAKING", "SLEEPING": "MUTED", "MUTED": "MUTED",
}
_ORB_BUSY = frozenset({"USER_SPEAKING", "PROCESSING", "THINKING",
                       "STREAMING", "SPEAKING"})
_ORB_THINKING = frozenset({"PROCESSING", "THINKING"})
_ORB_MUTED = frozenset({"SLEEPING", "MUTED"})
_ORB_TICKS = tuple(
    (math.cos(math.radians(i * 5)), math.sin(math.radians(i * 5)))
    for i in range(72)
)


class _OrbOnlyCanvas(HudCanvas):
    """Transparent holographic core built around HudCanvas._draw_orb."""

    def __init__(self, face_path: str, assistant_name: str):
        super().__init__(face_path, assistant_name)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMinimumSize(0, 0)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._tmr.setInterval(40)
        self._tmr.stop()
        self._sweep = 0.0

    def showEvent(self, event):
        super().showEvent(event)
        self._tmr.start()

    def hideEvent(self, event):
        self._tmr.stop()
        super().hideEvent(event)

    def _step(self):
        super()._step()
        busy = str(getattr(self, "state", "")).upper() in _ORB_BUSY
        self._sweep = (self._sweep + (7.0 if busy else 2.4)) % 360.0

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        S = min(W, H)
        if S < 20:
            p.end()
            return
        cx, cy = W / 2.0, H / 2.0
        muted = bool(self.muted)
        state = str(getattr(self, "state", "") or "").upper()
        accent = C.MUTED_C if muted else C.PRI
        halo = max(30.0, min(255.0, self._halo + float(self._amp_disp) * 90.0))

        # backdrop disc
        disc_r = S * 0.49
        disc = QRadialGradient(QPointF(cx, cy), disc_r)
        disc.setColorAt(0.0, QColor(2, 5, 8, 238))
        disc.setColorAt(0.78, QColor(4, 8, 12, 228))
        disc.setColorAt(1.0, qcol(accent, 70))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(disc))
        p.drawEllipse(QPointF(cx, cy), disc_r, disc_r)

        # slowly turning tick ring
        p.save()
        p.translate(cx, cy)
        p.rotate(self._rings[0] * 0.25)
        r_out = S * 0.472
        for i, (c, s) in enumerate(_ORB_TICKS):
            major = i % 6 == 0
            ln = 5.5 if major else 2.8
            alpha = min(255, int(halo * (0.95 if major else 0.5)))
            p.setPen(QPen(qcol(accent, alpha), 1.3 if major else 0.9))
            p.drawLine(QPointF(c * (r_out - ln), s * (r_out - ln)),
                       QPointF(c * r_out, s * r_out))
        p.restore()

        # counter-rotating arc rings
        p.setBrush(Qt.BrushStyle.NoBrush)

        def arcs(radius, base, span, gap, width, alpha, color):
            rect = QRectF(cx - radius, cy - radius, radius * 2, radius * 2)
            p.setPen(QPen(qcol(color, max(0, min(255, int(alpha)))), width))
            a = base
            while a < base + 360:
                p.drawArc(rect, int(a * 16), int(span * 16))
                a += span + gap

        arcs(S * 0.425, self._rings[0], 74, 46, 2.4, halo, accent)
        arcs(S * 0.385, self._rings[1], 38, 28, 1.5, halo * 0.7, accent)
        arcs(S * 0.345, self._rings[2], 20, 24, 1.0, halo * 0.5, C.ACC2)

        # scanner sweep: state-coloured, faster while the assistant is busy
        if state == "USER_SPEAKING":
            sweep_col = C.GREEN
        elif state in _ORB_THINKING:
            sweep_col = C.ACC2
        else:
            sweep_col = accent
        r_sw = S * 0.455
        rect = QRectF(cx - r_sw, cy - r_sw, r_sw * 2, r_sw * 2)
        trail = QPen(qcol(sweep_col, 90), 2.0)
        trail.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(trail)
        p.drawArc(rect, int((self._sweep - 32) * 16), int(30 * 16))
        head = QPen(qcol(sweep_col, 235), 2.6)
        head.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(head)
        p.drawArc(rect, int(self._sweep * 16), int(34 * 16))

        # sonar pulses
        lim = S * 0.36
        for pr in self._pulses:
            if pr < lim:
                p.setPen(QPen(qcol(accent, int(150 * (1.0 - pr / lim))), 1.2))
                p.drawEllipse(QPointF(cx, cy), pr, pr)

        # the data sphere itself
        self._draw_orb(p, cx, cy, S * 0.90)
        p.end()


class _OrbPanel(QWidget):
    """Glass HUD frame: chamfered corners, accent edge lights, busy scanline."""

    CUT = 14

    def __init__(self, parent=None):
        super().__init__(parent)
        self._busy = False
        self._muted = False
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._tick)

    def set_muted(self, muted: bool) -> None:
        muted = bool(muted)
        if muted != self._muted:
            self._muted = muted
            self.update()

    def set_busy(self, busy: bool) -> None:
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        if busy and self.isVisible():
            self._timer.start()
        elif not busy:
            self._timer.stop()
            self.update()

    def showEvent(self, event):
        super().showEvent(event)
        if self._busy:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self):
        self._phase = (self._phase + 0.02) % 1.0
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        c = float(self.CUT)
        accent = C.MUTED_C if self._muted else C.PRI

        path = QPainterPath()
        path.moveTo(r.left() + c, r.top())
        path.lineTo(r.right(), r.top())
        path.lineTo(r.right(), r.bottom() - c)
        path.lineTo(r.right() - c, r.bottom())
        path.lineTo(r.left(), r.bottom())
        path.lineTo(r.left(), r.top() + c)
        path.closeSubpath()

        body = QLinearGradient(r.topLeft(), r.bottomLeft())
        body.setColorAt(0.0, QColor(8, 6, 4, 242))
        body.setColorAt(1.0, QColor(2, 2, 2, 246))
        p.fillPath(path, QBrush(body))

        glow = QLinearGradient(r.topLeft(), QPointF(r.left(), r.top() + 110))
        glow.setColorAt(0.0, qcol(accent, 44))
        glow.setColorAt(1.0, qcol(accent, 0))
        p.fillPath(path, QBrush(glow))

        if self._busy:
            p.save()
            p.setClipPath(path)
            y = r.top() + self._phase * (r.height() + 40.0) - 20.0
            band = QLinearGradient(0.0, y - 30.0, 0.0, y)
            band.setColorAt(0.0, qcol(accent, 0))
            band.setColorAt(1.0, qcol(accent, 46))
            p.fillRect(QRectF(r.left(), y - 30.0, r.width(), 30.0), QBrush(band))
            p.setPen(QPen(qcol(accent, 90), 1.0))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.restore()

        edge = QLinearGradient(r.topLeft(), r.topRight())
        edge.setColorAt(0.0, qcol(accent, 235))
        edge.setColorAt(0.55, qcol(C.BORDER_A, 190))
        edge.setColorAt(1.0, qcol(accent, 120))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QBrush(edge), 1.3))
        p.drawPath(path)

        lit = QPen(qcol(accent), 2.2)
        lit.setCapStyle(Qt.PenCapStyle.FlatCap)
        p.setPen(lit)
        p.drawLine(QPointF(r.left(), r.top() + c), QPointF(r.left() + c, r.top()))
        p.drawLine(QPointF(r.right(), r.bottom() - c), QPointF(r.right() - c, r.bottom()))
        p.drawLine(QPointF(r.left() + c + 8, r.top()), QPointF(r.left() + c + 64, r.top()))
        p.drawLine(QPointF(r.right() - c - 64, r.bottom()), QPointF(r.right() - c - 8, r.bottom()))

        p.setPen(QPen(qcol(accent, 150), 1.0))
        t = 7.0
        p.drawLine(QPointF(r.right() - t, r.top()), QPointF(r.right(), r.top()))
        p.drawLine(QPointF(r.right(), r.top()), QPointF(r.right(), r.top() + t))
        p.drawLine(QPointF(r.left(), r.bottom() - t), QPointF(r.left(), r.bottom()))
        p.drawLine(QPointF(r.left(), r.bottom()), QPointF(r.left() + t, r.bottom()))
        p.end()


class _OrbHeader(QWidget):
    """Status line: diamond, state label and a live equalizer, buttons on the right."""

    def __init__(self, level_fn, parent=None):
        super().__init__(parent)
        self.setFixedHeight(34)
        self._level_fn = level_fn
        self._name = "A.U.R.A"
        self._state = "LISTENING"
        self._label = "LISTENING"
        self._t = 0.0
        self._lvl = 0.0
        self._reserve = 0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(0, 5, 0, 5)
        self._lay.setSpacing(6)
        self._lay.addStretch(1)

    def add_button(self, button) -> None:
        self._lay.addWidget(button)
        self._reserve += button.width() + 6

    def set_name(self, name: str) -> None:
        self._name = "A.U.R.A"
        self.update()

    def set_state(self, state: str, label: str) -> None:
        self._state = state
        self._label = label
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self):
        self._t += 0.12
        try:
            level = max(0.0, min(1.0, float(self._level_fn())))
        except Exception:
            level = 0.0
        self._lvl += (level - self._lvl) * 0.5
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = float(self.width()), float(self.height())
        cy = H / 2.0
        state = self._state
        col = C.MUTED_C if state in _ORB_MUTED else C.PRI

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(qcol(col)))
        p.drawPolygon(_OrbPolygonF([QPointF(4, cy), QPointF(10, cy - 5.5),
                                    QPointF(16, cy), QPointF(10, cy + 5.5)]))

        font = QFont("Courier New", 9, QFont.Weight.Bold)
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.5)
        fm = QFontMetricsF(font)
        limit = W - self._reserve - 8.0

        def width_of(text):
            return fm.horizontalAdvance(text) + len(text) * 1.5

        text = f"{self._name}  //  {self._label}"
        if 24.0 + width_of(text) > limit:
            text = self._label
        p.setFont(font)
        p.setPen(qcol(col))
        tw = width_of(text)
        p.drawText(QRectF(24, 0, tw + 4, H),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)

        x0 = 24.0 + tw + 14.0
        bw, gap, maxh = 3.0, 3.0, H - 14.0
        count = int(max(0.0, min(16.0, (limit - x0) // (bw + gap))))
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(count):
            if state in _ORB_THINKING:
                v = 0.25 + 0.55 * abs(math.sin(self._t * 1.4 - i * 0.45))
            elif state in ("SPEAKING", "STREAMING", "USER_SPEAKING"):
                v = (0.18 + min(1.0, self._lvl * 1.6) * 0.7
                     * (0.5 + 0.5 * abs(math.sin(self._t * 2.3 + i * 1.7)))
                     + 0.08 * abs(math.sin(self._t + i)))
            else:
                v = 0.10 + 0.07 * math.sin(self._t * 0.8 + i * 0.6)
            v = max(0.0, min(1.0, v))
            h = max(2.0, v * maxh)
            p.setBrush(QBrush(qcol(col, 110 + int(120 * v))))
            p.drawRect(QRectF(x0 + i * (bw + gap), cy - h / 2.0, bw, h))

        rule = QLinearGradient(0.0, 0.0, W, 0.0)
        rule.setColorAt(0.0, qcol(col, 150))
        rule.setColorAt(1.0, qcol(col, 0))
        p.fillRect(QRectF(0, H - 1, W, 1), QBrush(rule))
        p.end()


class FloatingOrbOverlay(QWidget):
    """Always-on-top "Hey AURA" session: holographic core + live response panel."""

    dismiss_requested = pyqtSignal(str)
    stop_requested = pyqtSignal()
    text_submitted = pyqtSignal(str)

    _MARGIN = 12
    _CORE = 132

    def __init__(self, face_path: str, assistant_name: str):
        super().__init__(
            None,
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        always = getattr(Qt.WidgetAttribute, "WA_MacAlwaysShowToolWindow", None)
        if always is not None:
            self.setAttribute(always, True)
        self.setWindowTitle(f"{assistant_name} assistant")
        self.setMinimumSize(460, 176)
        self.resize(680, 200)

        self._fade_anim = None
        self._geo_anim = None
        self._hiding = False
        self._expanded = False
        self._user_moved = False
        self._screen = None
        self._last_markdown = ""

        m = self._MARGIN
        root = QHBoxLayout(self)
        root.setContentsMargins(m, m, m, m)
        root.setSpacing(6)

        self.canvas = _OrbOnlyCanvas(face_path, assistant_name)
        self.canvas.setFixedSize(self._CORE, self._CORE)
        root.addWidget(self.canvas, 0, Qt.AlignmentFlag.AlignVCenter)

        self.panel = _OrbPanel()
        self.panel.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 QSizePolicy.Policy.Expanding)
        root.addWidget(self.panel, 1)
        pl = QVBoxLayout(self.panel)
        pl.setContentsMargins(18, 4, 14, 12)
        pl.setSpacing(6)

        self.header = _OrbHeader(lambda: self.canvas._amp_disp, self.panel)
        self.header.set_name(assistant_name)

        def make_button(text, width, callback):
            button = HudButton(text, "text", self.header)
            button.setFixedSize(width, 24)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda _checked=False: callback())
            self.header.add_button(button)
            return button

        make_button("COPY", 46, self._copy_reply)
        make_button("STOP", 46, self.stop_requested.emit)
        self.expand_button = make_button("MAX", 40, self._toggle_expand)
        make_button("X", 28, lambda: self.dismiss_requested.emit("close button"))
        pl.addWidget(self.header)

        self.reply = QTextBrowser()
        self.reply.setFrameShape(QFrame.Shape.NoFrame)
        self.reply.setOpenLinks(False)
        self.reply.setFont(QFont("Consolas", 10))
        self.reply.setPlaceholderText("Listening…")
        self.reply.setMinimumHeight(40)
        self.reply.document().setDefaultStyleSheet(
            f"a {{ color: {C.PRI}; }} code {{ color: {C.ACC2}; }}"
        )
        self.reply.anchorClicked.connect(self._open_link)
        self.reply.setStyleSheet(f"""
            QTextBrowser {{
                color: {C.TEXT}; background: transparent; border: none;
                selection-background-color: {C.PRI_DIM}; selection-color: {C.WHITE};
            }}
            QScrollBar:vertical {{ width: 6px; background: transparent; margin: 2px; }}
            QScrollBar::handle:vertical {{
                background: {C.PRI_DIM}; border-radius: 0px; min-height: 24px;
            }}
            QScrollBar::handle:vertical:hover {{ background: {C.PRI}; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
        """)
        pl.addWidget(self.reply, 1)

        self.transcript = QLabel()
        self.transcript.setWordWrap(True)
        self.transcript.setFont(QFont("Consolas", 9))
        self.transcript.setStyleSheet(
            f"QLabel {{ color: {C.ACC2}; background: transparent; }}"
        )
        self.transcript.hide()
        pl.addWidget(self.transcript)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.text_input = QLineEdit()
        self.text_input.setPlaceholderText("Ask a follow-up…")
        self.text_input.setFont(QFont("Courier New", 9))
        self.text_input.setFixedHeight(28)
        self.text_input.setStyleSheet(f"""
            QLineEdit {{
                color: {C.WHITE}; background: rgba(0, 0, 0, 140);
                border: 1px solid {C.BORDER_A}; border-radius: 0px; padding: 3px 8px;
                selection-background-color: {C.PRI_DIM};
            }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        self.text_input.returnPressed.connect(self._submit_text)
        row.addWidget(self.text_input, 1)
        send = HudButton("SEND", "text", self.panel)
        send.setFixedSize(54, 28)
        send.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        send.clicked.connect(lambda _checked=False: self._submit_text())
        row.addWidget(send)
        pl.addLayout(row)

        self._relayout_timer = QTimer(self)
        self._relayout_timer.setSingleShot(True)
        self._relayout_timer.setInterval(30)
        self._relayout_timer.timeout.connect(self._adjust_geometry)

    # ── public state ──────────────────────────────────────────────────────
    def set_name(self, name: str) -> None:
        self.header.set_name(name)
        self.setWindowTitle(f"{name} assistant")

    def set_state(self, state: str) -> None:
        state = str(state or "").upper()
        self.setProperty("assistantState", state)
        muted = state in _ORB_MUTED
        self.canvas.speaking = state in _ORB_BUSY
        self.canvas.muted = muted
        self.canvas.state = state
        self.canvas.update()
        self.panel.set_muted(muted)
        self.panel.set_busy(state in _ORB_BUSY)
        self.header.set_state(state, _ORB_LABELS.get(state, state.replace("_", " ")))
        self.update()

    def set_reply(self, text: str) -> None:
        value = str(text or "")
        bar = self.reply.verticalScrollBar()
        was_at_bottom = bar.value() >= bar.maximum() - 3
        old_scroll = bar.value()
        self._last_markdown = value
        self.reply.setMarkdown(value)
        bar.setValue(bar.maximum() if was_at_bottom else old_scroll)
        self._relayout_timer.start()

    def set_transcript(self, text: str) -> None:
        value = str(text or "").strip()
        self.transcript.setText(f"▸ {value}" if value else "")
        self.transcript.setVisible(bool(value))
        self._relayout_timer.start()

    # ── show / hide: opacity only ─────────────────────────────────────────
    def _fade(self, target: float, ms: int, on_done=None) -> None:
        if self._fade_anim is not None:
            self._fade_anim.stop()
            self._fade_anim = None
        if not _MOTION_ON or ms <= 0:
            self.setWindowOpacity(float(target))
            if on_done is not None:
                on_done()
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(float(self.windowOpacity()))
        anim.setEndValue(float(target))
        anim.setDuration(int(ms))
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(lambda v: self.setWindowOpacity(float(v)))
        if on_done is not None:
            anim.finished.connect(on_done)
        self._fade_anim = anim
        anim.start()

    def show_animated(self) -> None:
        self._hiding = False
        self._screen = (
            QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        )
        if self.isVisible():
            self.raise_()
            self._fade(1.0, 140)
            return
        self._adjust_geometry(animate=False)
        target = self.geometry()
        if _MOTION_ON:
            self.setWindowOpacity(0.0)
            self.setGeometry(target.translated(0, 18))
        else:
            self.setWindowOpacity(1.0)
        self.show()
        self.raise_()
        if _MOTION_ON:
            self._move_to(target, True)
            self._fade(1.0, 240)
            # Safety net: never leave a visible-but-transparent window behind.
            QTimer.singleShot(900, self._ensure_opaque)

    def _ensure_opaque(self) -> None:
        if self.isVisible() and not self._hiding and self.windowOpacity() < 0.99:
            self._fade(1.0, 0)

    def hide_animated(self) -> None:
        if not self.isVisible():
            return
        self._hiding = True
        self._fade(0.0, 130, self._finish_hide)

    def _finish_hide(self) -> None:
        if not self._hiding:
            return
        self._hiding = False
        self.hide()
        self.setWindowOpacity(1.0)

    # ── geometry: size and position only ──────────────────────────────────
    def _area(self):
        screen = (
            self._screen
            or QApplication.screenAt(QCursor.pos())
            or QApplication.primaryScreen()
        )
        return None if screen is None else screen.availableGeometry()

    def _target_rect(self, height: int, width: int) -> QRect:
        area = self._area()
        if area is None:
            return self.geometry()
        width = min(width, area.width() - 16)
        height = min(height, area.height() - 16)
        if self._user_moved:
            x = max(area.left() + 4, min(self.x(), area.right() - width - 3))
            y = max(area.top() + 4, min(self.y(), area.bottom() - height - 3))
        else:
            x = area.x() + (area.width() - width) // 2
            y = area.y() + area.height() - height - 20
        return QRect(x, y, width, height)

    def _move_to(self, target: QRect, animate: bool = True) -> None:
        if self._geo_anim is not None:
            self._geo_anim.stop()
            self._geo_anim = None
        if not animate or not self.isVisible() or not _MOTION_ON:
            self.setGeometry(target)
            return
        if self.geometry() == target:
            return
        anim = QPropertyAnimation(self, b"geometry", self)
        anim.setDuration(170)
        anim.setStartValue(self.geometry())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.finished.connect(lambda: setattr(self, "_geo_anim", None))
        self._geo_anim = anim
        anim.start()

    def _adjust_geometry(self, animate: bool = True) -> None:
        if self._expanded:
            return
        area = self._area()
        if area is None:
            return
        width = min(680, max(520, area.width() - 24))
        self.reply.document().setTextWidth(max(120, self.reply.viewport().width()))
        doc_height = int(self.reply.document().size().height())
        chrome = 34 + 34 + 6 * 3 + 16 + self._MARGIN * 2
        if self.transcript.isVisible():
            chrome += self.transcript.sizeHint().height() + 6
        max_height = int(area.height() * 0.70)
        height = min(max_height, max(176, doc_height + chrome))
        self._move_to(self._target_rect(height, width), animate)

    # ── interaction ───────────────────────────────────────────────────────
    def _copy_reply(self) -> None:
        QApplication.clipboard().setText(self.reply.toPlainText())

    def _open_link(self, url: QUrl) -> None:
        if url.scheme().casefold() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def _toggle_expand(self) -> None:
        self._expanded = not self._expanded
        self.expand_button.setText("MIN" if self._expanded else "MAX")
        if self._expanded:
            area = self._area()
            if area is None:
                return
            width = int(area.width() * 0.85)
            height = min(int(area.height() * 0.85), area.height() - 16)
            self._move_to(self._target_rect(height, width), True)
        else:
            self._adjust_geometry()

    def _submit_text(self) -> None:
        text = self.text_input.text().strip()
        if not text:
            return
        self.text_input.clear()
        self.set_transcript("")
        self.text_submitted.emit(text)

    def mousePressEvent(self, event):
        # Any click on the orb or the panel chrome drags the whole assistant.
        if event.button() == Qt.MouseButton.LeftButton:
            handle = self.windowHandle()
            if handle is not None:
                try:
                    if handle.startSystemMove():
                        self._user_moved = True
                        event.accept()
                        return
                except Exception:
                    pass
        super().mousePressEvent(event)

    def paintEvent(self, _event):
        # Soft accent glow around the core and the panel (drawn under both).
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        accent = C.MUTED_C if self.canvas.muted else C.PRI
        pr = QRectF(self.panel.geometry())
        cr = QRectF(self.canvas.geometry())
        center = cr.center()
        radius = min(cr.width(), cr.height()) * 0.49
        p.setBrush(Qt.BrushStyle.NoBrush)
        for i in range(1, 9):
            alpha = int(34 * (1.0 - i / 9.0) ** 2)
            p.setPen(QPen(qcol(accent, alpha), 1.6))
            p.drawRect(pr.adjusted(-i, -i, i, i))
            p.drawEllipse(center, radius + i, radius + i)
        p.end()


class MainWindow(QMainWindow):
    _log_sig        = pyqtSignal(str)
    _state_sig      = pyqtSignal(str)
    _content_sig    = pyqtSignal(str, str)   # (title, text) — thread-safe content display
    _agenda_sig     = pyqtSignal(str, str)   # (title, text) — thread-safe agenda panel
    _reconfig_sig   = pyqtSignal()           # trigger setup overlay from any thread
    _camera_sig     = pyqtSignal(bytes)      # show camera frame preview (small overlay)
    _cam_stream_sig = pyqtSignal(bool)       # True=start live stream, False=stop
    _cam_frame_sig  = pyqtSignal(bytes)      # live camera frame → HUD area
    _camera_paused_sig = pyqtSignal(bool)    # True=Pause Listening active (camera off)
    _video_open_sig  = pyqtSignal(str, str, bool, str)  # video, title, muted, audio
    _video_close_sig = pyqtSignal()
    _video_mute_sig  = pyqtSignal(bool)
    _clipboard_sig  = pyqtSignal(str)        # clipboard text changed (thread-safe)
    _confirm_sig    = pyqtSignal(str, str)   # (title, detail) — irreversible-action gate
    _confirm_hide_sig = pyqtSignal()
    _quiz_sig       = pyqtSignal(str, object, object)  # (topic, questions, grader)
    _quiz_hide_sig  = pyqtSignal()
    _review_sig     = pyqtSignal(str, str, object, object)  # document review payload
    _room_frame_sig = pyqtSignal(bytes)      # always-on room-watch preview frame
    _room_lost_sig  = pyqtSignal()           # room-watch camera missing / unplugged
    _room_status_sig = pyqtSignal(str, bool) # (status text, is_live) for room-watch box
    _earth_command_sig = pyqtSignal(str, str, str)
    _face_cam_sig   = pyqtSignal(bool)       # first camera check: suitable camera present?
    _face_ready_sig = pyqtSignal(bool)       # face engine loaded (True) / unavailable (False)
    _learning_sig   = pyqtSignal()           # Adaptive Intelligence review dialog
    _face_evt_sig   = pyqtSignal(str, int, str)  # (kind, n, message) from the face worker
    _face_box_sig   = pyqtSignal(object)         # normalized face bounding box or None
    _notification_sig = pyqtSignal(object)
    _notification_unavailable_sig = pyqtSignal(str)
    _notification_reading_sig = pyqtSignal(str)
    _orch_monitor_sig = pyqtSignal(object)  # [AURA-FEATURE: parallel-orchestration]
    # [AURA-FEATURE: advanced-vision]
    _vision_indicator_sig = pyqtSignal(str, bool)
    _vision_result_sig = pyqtSignal(str, str, str)
    _vision_preview_sig = pyqtSignal(bytes, str, object)
    _vision_session_sig = pyqtSignal(object)
    _notification_read_sig = pyqtSignal(str)
    _notification_command_sig = pyqtSignal(str)
    _system_panel_sig = pyqtSignal(str)
    _system_state_sig = pyqtSignal(str, object)
    _browser_cmd_sig = pyqtSignal(str, str, str, str)   # (action, url, fallback, label)
    _stream_cmd_sig  = pyqtSignal(str, str, str)        # (action, url, label)
    _cad_viewer_command_sig = pyqtSignal(str)
    _cad_progress_sig = pyqtSignal(str, int, str, bool)
    _cad_cancel_sig = pyqtSignal()
    _cad_question_sig = pyqtSignal(str, str, object)
    _cad_question_hide_sig = pyqtSignal()
    # [AURA-FEATURE: presence-awareness]
    _presence_card_sig = pyqtSignal(str, str, str, int)
    _show_window_sig = pyqtSignal()
    _wake_hud_sig = pyqtSignal()
    _background_shown_sig = pyqtSignal()
    _background_hidden_sig = pyqtSignal()
    _background_reply_sig = pyqtSignal(str)
    _background_transcript_sig = pyqtSignal(str)
    _background_text_sig = pyqtSignal(str)
    _background_stop_sig = pyqtSignal()
    _background_dismiss_sig = pyqtSignal(str)
    _background_wake_sig = pyqtSignal()
    _background_settings_sig = pyqtSignal()
    _startup_news_sig = pyqtSignal(str)

    def __init__(self, face_path: str, background_mode: bool = False):
        super().__init__()
        self._face_path = face_path
        self._background_mode = bool(background_mode)
        self._news_video_panel = None
        self._news_video_user_closed = False
        self._agenda_panel = None
        self._calendar_dialog = None
        self._news_shutting_down = False
        self._default_workspace_launched = False
        self._startup_news_placeholder = "Loading today's top world news headlines…\n"
        self._fx_graph_panel = None
        self._fx_graph_user_closed = False
        self._fx_pinned = False
        self._content_panel_user_closed = False
        self._earth_user_closed = False
        self._weather_user_closed = False
        self._fx_graph_request_id = 0
        self._fx_graph_cancel = None
        self._fx_graph_saw_speaking = False
        self._fx_pending = None                 # (request_id, data) waiting for the panel
        self._open_seq = _OpenSequencer(parent=self)
        self._system_controls_config = get_system_controls_config()
        self.system_controls_manager = create_system_controls_manager(
            self._system_controls_config
        )
        self._system_panel = None
        self._system_state_unsubscribe = self.system_controls_manager.subscribe(
            lambda control_id, state: self._system_state_sig.emit(control_id, state)
        )

        # Load customization from config
        _cfg = _read_full_config()
        # NEURAL: restore the selected HUD page and drive before widgets are built.
        self._assistant_name: str = "A.U.R.A"
        self._hud_mode = "neural" if _cfg.get("hud_mode") == "neural" else "standard"
        self._neural_drive = str(_cfg.get("neural_drive") or (_neural_drives()[0] if _neural_drives() else ""))
        _display = self._assistant_name
        self._background_orb = FloatingOrbOverlay(face_path, _display)

        # Kayıtlı UI rengini panel/stylesheet'ler kurulmadan ÖNCE uygula
        _ui_color = (_cfg.get("ui_color") or "").strip()
        if _ui_color and _ui_color.lower() != DEFAULT_UI_COLOR:
            apply_ui_accent(_ui_color)

        self.setWindowTitle(f"{_display}")
        self.setMinimumSize(_MIN_W, _MIN_H)

        
        # AURA custom window frame
        self.setWindowFlags(
            Qt.WindowType.Window |
            Qt.WindowType.FramelessWindowHint
        )


        screen = QApplication.primaryScreen().availableGeometry()
        self.setGeometry(screen)

        self.on_text_command   = None
        self.on_voice_text    = None
        self.on_remote_clicked = None   # callable: () -> (url, key) | None
        self.on_interrupt      = None   # callable: () -> None — stop AURA mid-speech
        self.on_notification_read = None
        self.on_notification_stop = None
        self.on_notification_skip = None
        self.on_system_control_action = None
        self.on_cad_cancel = None
        self.on_voice_change   = None   # callable: () -> None — rebuild session with new voice
        self.on_audio_device_change = None  # callable: () -> None — reopen audio streams
        self.on_brain_change   = None   # callable: () -> None — apply brain/provider settings
        self._confirm_overlay  = None   # live ConfirmBanner, if one is on screen
        self.get_plugins       = None   # callable: () -> list[dict], set by AuraLive
        self.get_plugin_settings = None # callable: () -> list[dict] settings schemas, set by AuraLive
        self.on_push_to_talk   = None   # callable: (enable: bool) -> str scope
        self.ptt_hold          = None   # callable: (held: bool) -> None — windowed chord
        self._muted            = False
        self._current_file: str | None = None
        self._remote_overlay: RemoteKeyOverlay | None = None
        self._customize_overlay: CustomizeOverlay | None = None

        
        central = QWidget()
        central.setStyleSheet(f"background: {C.BG};")
        self.setCentralWidget(central)

        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Custom AURA title bar
        self._title_bar = AuraTitleBar(self)
        root.addWidget(self._title_bar)

        # Existing AURA header
        self._header_w = self._build_header()
        root.addWidget(self._header_w)


        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        # Center column: full-width HUD + resizable quiz splitter
        self.hud = HudCanvas(face_path, _display)
        self.hud.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._button_ring = ReactorButtonRing(self.hud)
        self.hud._button_ring = self._button_ring
        self._button_ring.toggled_panel.connect(self._on_reactor_button)
        self._content_panel = self._build_content_panel()
        self._content_panel.installEventFilter(self)
        self._quiz_panel = self._build_quiz_panel()

        # Live camera container — replaces HUD when camera stream is active
        _cam_cont = QWidget()
        _cam_cont.setStyleSheet("background: #050200;")
        _cam_v = QVBoxLayout(_cam_cont)
        _cam_v.setContentsMargins(0, 0, 0, 0)
        _cam_v.setSpacing(0)
        _cam_hdr = QHBoxLayout()
        _cam_hdr.setContentsMargins(8, 5, 8, 5)
        _cam_title = QLabel("◈  CAMERA FEED")
        _cam_title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        _cam_title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        _cam_hdr.addWidget(_cam_title)
        _cam_hdr.addStretch()
        _cam_x = QPushButton("✕  CLOSE")
        _cam_x.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        _cam_x.setCursor(Qt.CursorShape.PointingHandCursor)
        _cam_x.setStyleSheet(f"""
            QPushButton {{
                color: {C.TEXT_DIM}; background: transparent;
                border: none; padding: 2px 6px;
            }}
            QPushButton:hover {{ color: {C.PRI}; }}
        """)
        _cam_x.clicked.connect(self.stop_camera_stream)
        _cam_hdr.addWidget(_cam_x)
        _cam_v.addLayout(_cam_hdr)
        self._cam_live_lbl = QLabel()
        self._cam_live_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._cam_live_lbl.setStyleSheet("background: transparent;")
        self._cam_live_lbl.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        _cam_v.addWidget(self._cam_live_lbl, stretch=1)

        # Video surface — stacked beside the camera page: something takes the
        # centre of the HUD for a while and then gives it back.
        self._video_split = False        # is the sound a separate stream?
        self._video_auto_muted = False   # did the app close the mic, or the user?
        self._browser_win = None         # in-app browser window, created on first use
        self._edge_win = None            # Edge-engine browser window (optional, Windows)
        self._edge_broken = False        # the Edge engine failed to start once
        self._edge_last = None           # what the Edge window was asked to open
        self._browser_auto_muted = False # did the browser close the mic, or the user?
        self._stream_win = None          # native Qt Multimedia live stream window
        self._stream_auto_muted = False  # did the live stream close the mic?
        self._br_last_cmd = None         # de-duplicates an echoed command
        self._br_last_t = 0.0
        self._br_buf = ""                # spoken command arriving in pieces
        self._br_buf_t = 0.0
        self._video_on = False           # plain flag: safe to read from plugin threads
        self._video_cont = self._build_video_surface()

        # Stack: 0 = animated HUD, 1 = live camera, 2 = video, 3 = neural slot
        self._hud_cam_stack = QStackedWidget()
        self._hud_cam_stack.addWidget(self.hud)
        self._hud_cam_stack.addWidget(_cam_cont)
        self._hud_cam_stack.addWidget(self._video_cont)
        # NEURAL: dedicated resizable, closable Neural Map window; keep index 3
        # populated with a stub so legacy stack indexes stay unchanged.
        self._neural_view = NeuralMapView(self.hud, _display, self._neural_drive)
        self._neural_view._drive_box.currentTextChanged.connect(self._save_neural_drive)
        self._neural_stack_stub = QWidget()
        self._hud_cam_stack.addWidget(self._neural_stack_stub)
        self._neural_win = _NeuralMapWindow(self._neural_view, self)
        self._neural_view.mode_back.connect(lambda: self._set_hud_mode("standard"))
        self._neural_win.closed_sig.connect(lambda: self._set_hud_mode("standard"))
        self._neural_win.installEventFilter(self)
        self._neural_overlay = _NeuralMapOverlay(self._neural_view, self._neural_view)
        self._neural_view.attach_overlay(self._neural_overlay)

        self._center_split = QSplitter(Qt.Orientation.Vertical)
        self._center_split.setStyleSheet(f"""
            QSplitter::handle {{
                background: {C.BORDER};
                height: 4px;
            }}
            QSplitter::handle:hover {{
                background: {C.PRI_DIM};
            }}
        """)
        self._center_split.addWidget(self._hud_cam_stack)
        self._center_split.addWidget(self._quiz_panel)
        self._center_split.setStretchFactor(0, 3)
        self._center_split.setStretchFactor(1, 1)
        self._center_split.setCollapsible(0, False)
        body.addWidget(self._center_split, stretch=5)
        self._cad_progress_panel = self._build_cad_progress_panel()
        self._cad_question_panel = self._build_cad_question_panel()
        self._cad_progress_job = ""
        self._cad_progress_stage = ""
        self._cad_progress_timer = QTimer(self)
        self._cad_progress_timer.setSingleShot(True)
        self._cad_progress_timer.setInterval(18000)
        self._cad_progress_timer.timeout.connect(self._cad_progress_heartbeat)

        root.addLayout(body, stretch=1)

        # Corner HUD cards float over the full-width radial HUD canvas
        self._left_panel = self._build_left_panel()
        self._left_panel.setParent(central)
        self._stats_box.on_close = self._toggle_stats_box
        self._stats_box.installEventFilter(self)
        self._right_panel = self._build_right_panel()
        self._right_panel.setParent(central)
        self._fx_manual_open = False

        # Quick-access drawer (floating overlay, built after central widget layout is done)
        self._quick_drawer = self._build_quick_drawer()
        self._update_autostart_btn(self._check_autostart())
        from memory.config_manager import get_brief_enabled as _gbe
        self._update_brief_btn(_gbe())
        try:
            from memory.config_manager import get_learning_config as _glc
            self._update_learning_btn(_glc().get("enabled", True))
        except Exception:
            pass

        self._clock_tmr = QTimer(self)
        self._clock_tmr.timeout.connect(self._tick_clock)
        self._clock_tmr.start(1000)
        self._tick_clock()

        # Metrik güncelleme timer'ı
        self._metric_tmr = QTimer(self)
        self._metric_tmr.timeout.connect(self._update_metrics)
        self._metric_tmr.start(2000)
        self._update_metrics()

        self._log_sig.connect(self._log.append_log)
        self._log_sig.connect(self._browser_log_tap)       # spoken "… in you" commands
        self._show_window_sig.connect(self._bring_to_front)
        self._wake_hud_sig.connect(self._wake_main_hud)
        self._background_reply_sig.connect(self._background_orb.set_reply)
        self._background_transcript_sig.connect(
            self._background_orb.set_transcript
        )
        self._background_orb.text_submitted.connect(
            self._background_text_sig.emit
        )
        self._background_orb.stop_requested.connect(
            self._background_stop_sig.emit
        )
        self._background_orb.dismiss_requested.connect(
            self._background_dismiss_sig.emit
        )
        self._browser_cmd_sig.connect(self._on_browser_cmd)
        self._stream_cmd_sig.connect(self._on_stream_cmd)
        self._cad_viewer_command_sig.connect(self._run_cad_viewer_command)
        self._cad_progress_sig.connect(self._show_cad_progress)
        self._cad_cancel_sig.connect(self._cancel_cad_progress_job)
        self._cad_question_sig.connect(self._show_cad_question)
        self._cad_question_hide_sig.connect(self._hide_cad_question)
        # [AURA-FEATURE: presence-awareness]
        self._presence_card = PresenceHoloCard(self.centralWidget())
        self._presence_card_sig.connect(self._show_presence_card)
        # [AURA-FEATURE: cinematic-opening]
        self._cinematic_opening = CinematicOpeningOverlay(self.centralWidget())
        self._cinematic_opening.finished.connect(self._ensure_default_workspace)
        self._startup_news_sig.connect(self._on_startup_news_ready)
        _install_browser_guard()
        _set_browser_swallow_cb(
            lambda _u: self._log_sig.emit("SYS: Kept the page inside the in-app browser."))
        self._state_sig.connect(self._apply_state)
        self._content_sig.connect(self._show_content)
        self._agenda_sig.connect(self._show_agenda_panel)
        self._reconfig_sig.connect(self._show_setup)
        self._camera_sig.connect(self._show_camera_frame)
        self._cam_stream_sig.connect(self._on_cam_stream)
        self._cam_frame_sig.connect(self._on_cam_frame)
        self._camera_paused_sig.connect(self._on_camera_paused)
        self._clipboard_sig.connect(self._show_clipboard_panel)
        self._confirm_sig.connect(self._show_confirm_banner)
        self._confirm_hide_sig.connect(self._hide_confirm_banner)
        self._video_open_sig.connect(self._on_video_open)
        self._video_close_sig.connect(self._on_video_close)
        self._video_mute_sig.connect(self._on_video_mute)
        self._quiz_sig.connect(self._show_quiz)
        self._quiz_hide_sig.connect(self._hide_quiz)
        self._review_sig.connect(self._show_review)
        self._learning_sig.connect(self._show_learning_dialog)
        # [AURA-FEATURE: advanced-vision]
        self._vision_indicator_sig.connect(self._on_vision_indicator)
        self._vision_result_sig.connect(self._on_vision_result)
        self._vision_preview_sig.connect(self._on_vision_preview)
        self._vision_session_sig.connect(self._on_vision_session_update)
        self._vision_pill = self._build_vision_pill()
        self._vision_pulse_state = False
        self._vision_pulse_timer = QTimer(self)
        self._vision_pulse_timer.setInterval(550)
        self._vision_pulse_timer.timeout.connect(self._pulse_vision_pill)
        self._last_vision_hash = ""
        self._cam_stop = threading.Event()
        self._cam_gen  = 0

        # Camera preview overlay (child of central widget, positioned in resizeEvent)
        self._cam_preview = _CameraPreview(self.centralWidget())

        # Always-on room watch: floating live preview under the header buttons.
        # Stays hidden unless a camera actually delivers frames.
        self._room_enabled = True            # False after the user closes the box
        self._room_live    = False           # True while the camera is delivering frames
        self._cam_relay    = False           # True while the HUD live view reuses room-watch frames
        self._room_lock    = threading.Lock()
        self._room_quit    = threading.Event()
        self._room_wake    = threading.Event()
        self._room_gen     = 0
        self._room_strict_open = False       # True after an explicit user camera switch
        self._room_settings_ov = None
        self._room_thread  = None
        self._earth_command_sig.connect(self._handle_earth_command)
        self._room_box = _RoomWatchBox(self.centralWidget())
        self._room_box.on_close = self._room_close
        self._room_box.on_settings = self._toggle_room_settings
        self._room_box.on_move = self._position_earth_box
        self._room_box.installEventFilter(self)
        # God's Eye cover state: while the maximised God's Eye is up, the floating
        # panels (news video, USD/INR graph, long-response box) sit behind it.
        self._earth_cover_on = False          # True while God's Eye is maximised + visible
        self._earth_hidden_wins = []          # [(panel, QRect)] top-level panels parked by us
        self._earth_content_above = False     # response box was stacked above God's Eye
        if EarthWidget is not None:
            self._earth_box = EarthWidget(self.centralWidget(), floating=True)
            self._earth_box.on_close = self._earth_close
            # Floating OSIRIS is a top-level window; defer showing it until
            # MainWindow itself is shown so it never floats alone on startup.
            if not self._background_mode and not self._earth_box.isWindow():
                self._earth_box.show()
                self._position_earth_box()
            # React the moment it maximises / restores / closes (resize + show/hide);
            # the slow timer is only a safety net and costs a couple of attribute reads.
            self._earth_box.installEventFilter(self)
            self._earth_cover_timer = QTimer(self)
            self._earth_cover_timer.setInterval(250)
            self._earth_cover_timer.timeout.connect(self._earth_cover_sync)
            self._earth_cover_timer.start()
        else:
            self._earth_box = None
        self._room_frame_sig.connect(self._on_room_frame)
        self._room_lost_sig.connect(self._on_room_lost)
        self._room_status_sig.connect(self._on_room_status)
        sc_room = QShortcut(QKeySequence("F8"), self)
        sc_room.activated.connect(self._toggle_room_watch)
        if EarthWidget is not None:
            sc_earth = QShortcut(QKeySequence("F10"), self)
            sc_earth.activated.connect(self._toggle_earth_widget)

        # Face unlock state. The gate holds the assistant back until the lock
        # (if one is active on this setup) has let the user in.
        self._face_gate         = threading.Event()
        self._face_mode         = "pending"   # pending|deferred|prep|lock|enroll|reenroll|unlocking|unlocked|off
        self._face_timeout_gen  = 0
        self._face_target       = "auto"
        self._face_cam_reported = False
        self._face_engine       = _FaceEngine()
        self._face_cfg          = _face_cfg_load()
        self._face_stored       = None
        self._face_samples      = []
        self._face_new          = []
        self._face_streak       = 0
        self._face_verified     = False
        self._face_last         = 0.0
        self._face_last_sample  = 0.0
        self._face_prev_enabled = {}
        self._face_prev_visible: dict[str, bool] = {}
        try:
            self._face_init()
        except Exception as e:
            print(f"[FaceUnlock] Init error: {e}")
            self._face_mode = "off"
            self._face_gate.set()
        self._room_alerts = None
        try:
            from core.room_watch_alerts.service import RoomWatchAlertService
            from memory.config_manager import get_room_watch_alerts_config
            self._room_alerts = RoomWatchAlertService(
                config_loader=get_room_watch_alerts_config,
                enrolled_provider=lambda: self._face_stored,
                face_engine=self._face_engine,
            )
        except Exception:
            self._room_alerts = None
        if not self._background_mode:
            self._room_start()

        # Clipboard panel (child of central widget, bottom-center)
        self._clipboard_panel = ClipboardPanel(self.centralWidget())
        self._clipboard_panel.action_requested.connect(self._on_clipboard_action)
        QApplication.clipboard().dataChanged.connect(self._on_clipboard_changed)

        # Weather pop-up: draggable + closable, spawns top-left. F9 toggles it.
        self._weather_widget = WeatherWidget(self.centralWidget())
        self._weather_widget._TOP = (self._title_bar.height()
                                     + self._header_w.height() + 12)
        self._weather_widget.installEventFilter(self)
        if not self._background_mode:
            self._weather_widget.open_widget()
        self._notification_center = NotificationCenter()
        self._notification_toasts = NotificationToastManager(
            self.centralWidget(),
            self._stats_box,
            get_notifications_config()["toast_timeout_seconds"],
            1,
            left_panel=self._left_panel,
            on_show_list=lambda: self.show_notifications_panel(read_aloud=False),
        )
        self._notification_panel = NotificationListPanel(
            self._notification_center,
            self._toggle_notifications,
            lambda n: self._notification_toasts.maximize(n, floating=True),
            self._clear_notifications,
            self.show_orchestration_monitor,
            self,
            floating=True,
        )
        self._notification_panel.hide()
        self._orch_monitor = OrchestrationMonitorWidget(parent=self.centralWidget())
        self._orch_monitor.hide()
        self._orch_monitor_sig.connect(self._orch_monitor.update_snapshot)
        self._notification_panel.close_requested.connect(self._notification_panel_closed)
        self._notification_warning_shown = False
        self._notification_sig.connect(self._on_notification)
        self._notification_unavailable_sig.connect(self._on_notification_unavailable)
        self._notification_reading_sig.connect(self._set_notification_reading)
        self._notification_read_sig.connect(self._mark_notification_read)
        self._notification_command_sig.connect(self._run_notification_command)
        self._system_panel_sig.connect(self._run_system_panel_command)
        self._system_state_sig.connect(self._on_system_state_changed)
        self._notification_center.subscribe(self._notification_sig.emit)
        from model_router import router as model_router
        self._model_router = model_router
        model_router.signals.model_switched.connect(
            self._publish_model_router_notice,
            Qt.ConnectionType.QueuedConnection,
        )
        model_router.signals.invalid_api_key.connect(
            self._on_model_router_invalid_key,
            Qt.ConnectionType.QueuedConnection,
        )
        if not self._background_mode and _read_full_config().get("gemini_api_key"):
            model_router.start_refresh()
        self._notification_center.listener.on_unavailable(
            self._notification_unavailable_sig.emit
        )
        self._notification_toasts.on_dismiss = lambda _notification_id: None
        self._weather_widget.on_close = lambda: setattr(self, "_weather_user_closed", True)
        if (
            not self._background_mode
            and get_notifications_config()["notifications_enabled"]
        ):
            self._notification_center.start()

        self._overlay: SetupOverlay | None = None
        self._ready = self._check_config()
        if not self._ready:
            self._show_setup()

        sc_weather = QShortcut(QKeySequence("F9"), self)
        sc_weather.activated.connect(self._toggle_weather_widget)
        sc_mute = QShortcut(QKeySequence("F4"), self)
        sc_mute.activated.connect(self._toggle_mute)
        sc_full = QShortcut(QKeySequence("F11"), self)
        sc_full.activated.connect(self._toggle_fullscreen)
        sc_intr = QShortcut(QKeySequence("Escape"), self)
        sc_intr.activated.connect(self._do_interrupt)
        sc_neural = QShortcut(QKeySequence("Ctrl+Shift+N"), self)
        sc_neural.activated.connect(self._toggle_hud_mode)
        sc_learning = QShortcut(QKeySequence("Ctrl+Shift+L"), self)
        sc_learning.activated.connect(self._show_learning_dialog)

        self._set_hud_mode(self._hud_mode, persist=False)
        self._mini_orb = MiniOrbWidget(self)
        self._edge_resizer = _EdgeResizer(self)
        self._position_corner_panels()
        self.hud._sync_button_ring_geom()
        self._sync_reactor_buttons()
        QTimer.singleShot(0, self._position_corner_panels)
        QTimer.singleShot(0, self._sync_reactor_buttons)
        QTimer.singleShot(0, self._validate_existing_desktop_shortcut)

    def _publish_model_router_notice(self, message: str) -> None:
        """Publish model selection notices through the existing notification center."""
        from core.notifications.bus import notification_bus

        notification_bus.publish(Notification(
            source="app",
            app_name="A.U.R.A.",
            title="Model selected",
            body=str(message),
            priority=15,
            category="model_router",
        ))

    def _on_model_router_invalid_key(self) -> None:
        if not self._ready:
            return
        self._ready = False
        self._reconfig_sig.emit()

    def _show_camera_frame(self, img_bytes: bytes):
        """Slot — display camera preview overlay (main thread)."""
        self._cam_preview.show_frame(img_bytes)
        cw = self.centralWidget()
        pw = _CameraPreview._W
        ph = self._cam_preview.height()
        self._cam_preview.setGeometry(
            cw.width() - _RIGHT_W - pw - 12,
            cw.height() - ph - 28,
            pw, ph,
        )

    # --- Live camera stream in HUD area ------------------------------------
    def _on_cam_stream(self, start: bool) -> None:
        if start:
            self._hud_cam_stack.setCurrentIndex(1)
        else:
            self._cam_live_lbl.clear()
            if not self._video_on:      # a playing video keeps the centre
                # NEURAL: return to the user's selected HUD home page.
                self._hud_cam_stack.setCurrentIndex(self._hud_home_index())

    def _on_cam_frame(self, data: bytes) -> None:
        if is_camera_paused():
            return
        px = QPixmap()
        px.loadFromData(data)
        if not px.isNull():
            w, h = self._cam_live_lbl.width(), self._cam_live_lbl.height()
            if w > 1 and h > 1:
                self._cam_live_lbl.setPixmap(
                    px.scaled(w, h,
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
                )

    def _on_camera_paused(self, paused: bool) -> None:
        """Main-thread handler for Pause Listening camera state changes."""
        if paused:
            self._room_live = False
            self._room_halt(0.0)
            self.stop_camera_stream()
            self._on_cam_stream(False)
            alerts = getattr(self, "_room_alerts", None)
            if alerts is not None:
                try:
                    alerts.stop_polling()
                except Exception:
                    pass
            if getattr(self, "_face_mode", "off") not in _FACE_COVER:
                rb = getattr(self, "_room_box", None)
                if rb is not None:
                    rb.hide()
                eb = getattr(self, "_earth_box", None)
                if eb is not None and eb.isVisible():
                    self._position_earth_box()
            self._sync_reactor_buttons()
        else:
            if (
                getattr(self, "_room_enabled", False)
                and not getattr(self, "_background_mode", False)
            ):
                self._room_start()
            self._sync_reactor_buttons()

    def start_camera_stream(self) -> None:
        if is_camera_paused():
            self.stop_camera_stream()
            return
        self._cam_stop.clear()
        self._cam_stream_sig.emit(True)
        if self._room_enabled and self._room_live:
            # The room watch already owns the camera — reuse its frames
            # instead of opening the device a second time.
            self._cam_relay = True
            self._room_start()
            return
        self._cam_relay = False
        t = threading.Thread(target=self._cam_loop, daemon=True, name="cam-stream")
        t.start()

    def _open_selected_camera(self, cv2, *, allow_fallback: bool = True):
        """Open the configured camera using shared resolution & backend rules."""
        from core.camera import camera_indices, list_cameras, open_camera, resolve_camera_index
        from memory.config_manager import get_camera_device

        pref_idx, pref_name = get_camera_device()
        cameras = list_cameras() if pref_name else None
        resolved_idx = resolve_camera_index(pref_idx, pref_name, cameras=cameras)
        idxs = camera_indices(resolved_idx, fallback=allow_fallback)

        backends = None
        if _OS == "Windows":
            # QtMultimedia reports cameras in Media Foundation order on Windows.
            # Prefer CAP_MSMF when matching a named camera across multiple devices.
            prefer_msmf = bool(pref_name and cameras and len(cameras) > 1)
            order = (
                (getattr(cv2, "CAP_MSMF", None), getattr(cv2, "CAP_DSHOW", None), getattr(cv2, "CAP_ANY", None))
                if prefer_msmf
                else (getattr(cv2, "CAP_DSHOW", None), getattr(cv2, "CAP_MSMF", None), getattr(cv2, "CAP_ANY", None))
            )
            backends = tuple(b for b in order if b is not None)
        elif _OS == "Darwin":
            backends = (getattr(cv2, "CAP_AVFOUNDATION", cv2.CAP_ANY), cv2.CAP_ANY)
        else:
            backends = (getattr(cv2, "CAP_V4L2", cv2.CAP_ANY), cv2.CAP_ANY)
        return open_camera(cv2, idxs, warmup=0, backends=backends)

    def _cam_loop(self) -> None:
        try:
            import cv2
            cap = None
            cur_gen = -1
            try:
                while not self._cam_stop.is_set() and not is_camera_paused():
                    if cap is None or self._cam_gen != cur_gen:
                        if cap is not None:
                            try:
                                cap.release()
                            except Exception:
                                pass
                            cap = None
                        cur_gen = self._cam_gen
                        if is_camera_paused():
                            break
                        cap = self._open_selected_camera(
                            cv2, allow_fallback=not self._room_strict_open
                        )
                        if cap is None:
                            break
                        for _ in range(5):
                            if self._cam_stop.is_set() or self._cam_gen != cur_gen or is_camera_paused():
                                break
                            cap.read()
                        if self._cam_gen != cur_gen:
                            continue
                        if is_camera_paused():
                            break
                    ret, frame = cap.read()
                    if is_camera_paused():
                        break
                    if ret and frame is not None:
                        _, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                        self._cam_frame_sig.emit(buf.tobytes())
                    self._cam_stop.wait(0.033)
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
        except Exception as e:
            print(f"[Camera] Stream error: {e}")
        finally:
            self._cam_stream_sig.emit(False)

    def stop_camera_stream(self) -> None:
        self._cam_stop.set()
        if self._cam_relay:
            self._cam_relay = False
            self._cam_stream_sig.emit(False)

    # --- Always-on room watch ----------------------------------------------
    def _room_start(self) -> None:
        """Start the room-watch thread (no-op if running, closed, or paused)."""
        if is_camera_paused():
            return
        with self._room_lock:
            if not self._room_enabled or is_camera_paused():
                return
            t = self._room_thread
            if t is not None and t.is_alive() and not self._room_quit.is_set():
                return
            old = t
        if old is not None and old.is_alive():
            old.join(1.5)            # let it release the camera first
        with self._room_lock:
            cur = self._room_thread
            if cur is not None and cur is not old and cur.is_alive():
                return
            if not self._room_enabled or is_camera_paused():
                return
            ev = threading.Event()
            self._room_quit = ev
            th = threading.Thread(target=self._room_loop, args=(ev,),
                                  daemon=True, name="room-watch")
            self._room_thread = th
            th.start()

    def _room_halt(self, join: float = 0.0) -> None:
        with self._room_lock:
            ev, t = self._room_quit, self._room_thread
            ev.set()
            self._room_wake.set()
        if join and t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(join)

    def pause_room_watch(self) -> None:
        """Thread-safe: briefly release the camera (another capture needs it)."""
        self._room_halt(3.0)

    def resume_room_watch(self) -> None:
        """Thread-safe: take the camera back after pause_room_watch()."""
        if self._room_enabled and not is_camera_paused():
            time.sleep(0.3)
            if not is_camera_paused():
                self._room_start()

    def _room_open(self, cv2, *, allow_fallback: bool = True):
        """Open the setup camera (configured camera first). None if absent."""
        return self._open_selected_camera(cv2, allow_fallback=allow_fallback)

    def _room_loop(self, quit_ev: threading.Event) -> None:
        try:
            import cv2
        except Exception as e:
            print(f"[RoomWatch] OpenCV unavailable: {e}")
            if not self._face_cam_reported:
                self._face_cam_reported = True
                self._face_cam_sig.emit(False)
            return
        cap = None
        fails = 0
        cur_gen = self._room_gen
        try:
            while not quit_ev.is_set() and not is_camera_paused():
                if self._room_gen != cur_gen:
                    self._room_wake.clear()
                    cur_gen = self._room_gen
                    if cap is not None:
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                    fails = 0
                    self._room_live = False
                if cap is None:
                    if is_camera_paused():
                        break
                    cap = self._room_open(cv2, allow_fallback=not self._room_strict_open)
                    if cap is None:
                        if is_camera_paused() or quit_ev.is_set():
                            break
                        if self._room_strict_open:
                            print("[RoomWatch] Selected camera unavailable; retrying in 5 seconds.")
                            self._room_status_sig.emit("CAM UNAVAILABLE", False)
                        else:
                            print("[RoomWatch] No usable camera frame; retrying in 10 seconds.")
                        if not self._face_cam_reported:
                            self._face_cam_reported = True
                            self._face_cam_sig.emit(False)      # no camera → no face unlock
                        if self._room_live:
                            self._room_live = False
                            self._room_lost_sig.emit()
                        if not quit_ev.is_set() and self._room_gen == cur_gen:
                            self._room_wake.wait(5.0 if self._room_strict_open else 10.0)
                        continue
                    self._room_live = True
                    fails = 0
                ok, frame = cap.read()
                if is_camera_paused() or quit_ev.is_set():
                    break
                if not ok or frame is None:
                    fails += 1
                    if fails >= 30:              # camera vanished
                        try:
                            cap.release()
                        except Exception:
                            pass
                        cap = None
                        self._room_live = False
                        self._room_lost_sig.emit()
                    if not quit_ev.is_set() and self._room_gen == cur_gen:
                        self._room_wake.wait(0.05)
                    continue
                fails = 0
                if not self._face_cam_reported:
                    self._face_cam_reported = True
                    try:
                        _fh, _fw = frame.shape[:2]
                        self._face_cam_sig.emit(bool(_fw >= 320 and _fh >= 240))
                    except Exception:
                        self._face_cam_sig.emit(False)
                try:
                    h, w = frame.shape[:2]
                    small = frame
                    face_active = self._face_mode in _FACE_COVER
                    target_w = 640 if face_active else 320
                    quality = 82 if face_active else 60
                    if w > target_w and h > 0:
                        small = cv2.resize(frame, (target_w, max(1, int(h * target_w / w))))
                    okj, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, quality])
                    if okj:
                        self._room_frame_sig.emit(buf.tobytes())
                    if self._cam_relay and not self._cam_stop.is_set():
                        okf, fbuf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 65])
                        if okf:
                            self._cam_frame_sig.emit(fbuf.tobytes())
                    self._face_on_frame(frame)
                    alerts = getattr(self, "_room_alerts", None)
                    if alerts is not None and alerts.enabled and not face_active:
                        alerts.submit_frame(frame)
                except Exception as e:
                    print(f"[RoomWatch] Frame error: {e}")
                if not quit_ev.is_set() and self._room_gen == cur_gen:
                    self._room_wake.wait(0.066)              # ~15 fps
        except Exception as e:
            print(f"[RoomWatch] Loop error: {e}")
        finally:
            try:
                if cap is not None:
                    cap.release()
            except Exception:
                pass

    def _on_room_status(self, text: str, is_live: bool) -> None:
        if is_camera_paused() or self._face_mode in _FACE_COVER or not self._room_enabled:
            return
        self._room_box.set_status(text, is_live=is_live)
        if not self._room_box.isVisible():
            self._position_room_box()
            self._room_box.show()
            self._room_box.raise_()
        self._sync_reactor_buttons()

    def _on_room_frame(self, data: bytes) -> None:
        if is_camera_paused():
            return
        if self._face_mode in _FACE_COVER:
            # The lock screen is up: feed its preview, keep the floating box away.
            self._face_overlay.set_frame(data)
            return
        if not self._room_enabled:
            return
        changed = self._room_box.set_frame(data)
        if not self._room_box.isVisible():
            self._position_room_box()
            self._room_box.show()
            self._room_box.raise_()
            if self._earth_box is not None and self._earth_box.isVisible():
                self._position_earth_box()
        elif changed:
            self._position_room_box()
            if self._earth_box is not None and self._earth_box.isVisible():
                self._position_earth_box()
        self._sync_reactor_buttons()

    def _on_room_lost(self) -> None:
        if is_camera_paused():
            return
        if self._room_strict_open and self._room_enabled and self._face_mode not in _FACE_COVER:
            # Keep Room Watch visible so the user can reopen its settings gear.
            self._room_box.set_status("CAM UNAVAILABLE", is_live=False)
            if not self._room_box.isVisible():
                self._position_room_box()
                self._room_box.show()
                self._room_box.raise_()
        else:
            self._room_box.hide()
            if self._earth_box is not None and self._earth_box.isVisible():
                self._position_earth_box()
        if self._face_mode in ("prep", "lock", "enroll", "reenroll"):
            self._face_fail_open("camera lost")
        self._sync_reactor_buttons()

    def _position_room_settings(self) -> None:
        ov = getattr(self, "_room_settings_ov", None)
        cw = self.centralWidget()
        if ov is None or cw is None:
            return
        ov.adjustSize()
        rb = getattr(self, "_room_box", None)
        if rb is not None and rb.isVisible():
            # Prefer tucking right below the Room Watch box; fall back to its left.
            x = rb.x() + rb.width() - ov.width()
            y = rb.y() + rb.height() + 6
            if y + ov.height() > cw.height() - 10:
                x = rb.x() - ov.width() - 8
                y = rb.y()
            x = max(8, min(x, max(8, cw.width() - ov.width() - 8)))
            y = max(8, min(y, max(8, cw.height() - ov.height() - 8)))
            if ov.isWindow():
                ov.move(cw.mapToGlobal(QPoint(x, y)))
            else:
                ov.move(x, y)
        elif ov.isWindow():
            x = max(8, (cw.width() - ov.width()) // 2)
            y = max(8, (cw.height() - ov.height()) // 2)
            ov.move(cw.mapToGlobal(QPoint(x, y)))
        else:
            self._centre_overlay(ov)

    def _raise_room_settings_if_visible(self) -> None:
        ov = getattr(self, "_room_settings_ov", None)
        if ov is not None and ov.isWindow() and ov.isVisible():
            ov.raise_()

    def _open_room_watch_alerts(self) -> None:
        try:
            from core.room_watch_alerts.ui_dialog import RoomWatchAlertsDialog
            alerts = getattr(self, "_room_alerts", None)
            dlg = RoomWatchAlertsDialog(
                self,
                face_enrolled_check=lambda: self._face_stored is not None and len(self._face_stored) > 0,
                on_changed=(alerts.reload_config if alerts is not None else None),
            )
            dlg.exec()
        except Exception as exc:
            QMessageBox.warning(self, "Room Watch Alerts", f"Could not open alerts dialog: {exc}")

    def _toggle_room_settings(self) -> None:
        ov = getattr(self, "_room_settings_ov", None)
        if ov is not None and ov.isVisible():
            ov.hide()
            return
        if ov is None:
            ov = RoomWatchSettingsOverlay(parent=self, floating=True)
            ov.applied.connect(self._on_room_settings_applied)
            self._room_settings_ov = ov
        else:
            ov.refresh_devices()
        self._position_room_settings()
        ov.show()
        ov.raise_()

    def _apply_room_camera_change(self) -> None:
        """Hot-swap the camera for Room Watch and active webcam feed without
        interrupting or restarting the voice/audio pipeline."""
        self._room_strict_open = True
        self._room_gen += 1
        self._cam_gen += 1
        self._room_wake.set()
        if self._room_enabled:
            if is_camera_paused():
                self._log.append_log(
                    "SYS: Camera selection saved — Room Watch will resume when listening resumes."
                )
                return
            self._room_status_sig.emit("SWITCHING…", False)
            if self._room_thread is None or not self._room_thread.is_alive():
                self._room_start()
        self._log.append_log(
            "SYS: Camera switched — Room Watch and active camera updated without interrupting voice."
        )

    def _on_room_settings_applied(self, cam_changed: bool, mic_changed: bool) -> None:
        if cam_changed:
            self._apply_room_camera_change()
        if mic_changed:
            self._on_audio_devices_applied()

    def _room_close(self) -> None:
        """✕ pressed: hide the box and let go of the camera."""
        self._room_enabled = False
        self._room_live = False
        self._room_halt(0.0)
        ov = getattr(self, "_room_settings_ov", None)
        if ov is not None and ov.isVisible():
            ov.hide()
        self._room_box.hide()
        if self._earth_box is not None and self._earth_box.isVisible():
            self._position_earth_box()
        if self._cam_relay:
            self.stop_camera_stream()
        self._sync_reactor_buttons()

    def _toggle_room_watch(self) -> None:
        if self._face_mode in _FACE_COVER:
            return                      # the lock screen needs the camera
        if self._room_enabled:
            self._room_close()
        else:
            self._room_enabled = True
            if is_camera_paused():
                self._log.append_log(
                    "SYS: Listening is paused — Room Watch will start when listening resumes."
                )
            else:
                self._room_start()
        self._sync_reactor_buttons()

    # --- Face unlock ---------------------------------------------------------
    def _face_init(self) -> None:
        self._face_overlay = FaceLockOverlay(self.centralWidget())
        self._face_overlay.action_clicked.connect(self._face_action)
        self._face_cam_sig.connect(self._on_face_cam)
        self._face_ready_sig.connect(self._on_face_ready)
        self._face_evt_sig.connect(self._on_face_evt)
        self._face_box_sig.connect(self._face_overlay.set_face_box)
        self._face_stored = _face_stored_from(self._face_cfg)
        self._update_face_btn()
        if not self._face_cfg.get("enabled", True):
            self._face_mode = "off"
            self._face_gate.set()
            return
        if self._face_stored is None:
            self._log.append_log(
                "SYS: Face unlock is enabled but no valid enrolled face data was found."
            )
        if self._background_mode:
            # Defer face unlock until the main window actually opens, so background
            # wake/clap listening and "Hey AURA" work immediately at login.
            self._face_mode = "deferred"
            self._face_gate.set()
            return
        # Safety net: if the camera never answers, don't hold the assistant back.
        self._schedule_face_timeout()

    def _schedule_face_timeout(self) -> None:
        self._face_timeout_gen = getattr(self, "_face_timeout_gen", 0) + 1
        gen = self._face_timeout_gen
        QTimer.singleShot(12000, lambda g=gen: self._face_timeout(g))

    def _face_timeout(self, gen: int | None = None) -> None:
        if gen is not None and gen != getattr(self, "_face_timeout_gen", 0):
            return
        if self._face_mode == "pending":
            self._face_mode = "off"
            self._face_gate.set()
            QTimer.singleShot(0, self._ensure_default_workspace)

    def _is_face_cover_active(self) -> bool:
        ov = getattr(self, "_face_overlay", None)
        return bool(
            getattr(self, "_face_mode", "off")
            in ("prep", "lock", "enroll", "reenroll", "unlocking")
            or (ov is not None and ov.isVisible())
        )

    def _face_lock_widgets(self) -> list:
        return [w for w in (getattr(self, "_right_panel", None),
                            getattr(self, "_mute_btn", None),
                            getattr(self, "_interrupt_btn", None),
                            getattr(self, "_drawer_btn", None)) if w is not None]

    def _face_cover(self, on: bool) -> None:
        ov = self._face_overlay
        if on:
            try:
                self._close_drawer()
            except Exception:
                pass
            if not self._face_prev_enabled:
                for w in self._face_lock_widgets():
                    self._face_prev_enabled[w] = w.isEnabled()
                    w.setEnabled(False)
            for attr in ("_left_panel", "_right_panel"):
                panel = getattr(self, attr, None)
                if panel is not None:
                    if attr not in self._face_prev_visible:
                        self._face_prev_visible[attr] = not panel.isHidden()
                    panel.hide()
            self._room_box.hide()
            for attr in ("_news_video_panel", "_fx_graph_panel"):
                panel = getattr(self, attr, None)
                if panel is not None and not getattr(panel, "_closed", True) and panel.isVisible():
                    panel.hide()
                    setattr(self, f"_face_parked{attr}", True)
            earth_box = getattr(self, "_earth_box", None)
            if earth_box is not None and earth_box.isWindow() and earth_box.isVisible():
                earth_box.hide()
                self._face_parked_earth_box = True
            notif_panel = getattr(self, "_notification_panel", None)
            if notif_panel is not None and notif_panel.isWindow() and notif_panel.isVisible():
                notif_panel.hide()
            room_settings = getattr(self, "_room_settings_ov", None)
            if room_settings is not None and room_settings.isWindow() and room_settings.isVisible():
                room_settings.hide()
            ov.setGeometry(self.centralWidget().rect())
            ov.show()
            ov.raise_()
            ov.setFocus()
        else:
            ov.hide()
            for w, was in self._face_prev_enabled.items():
                w.setEnabled(was)
            self._face_prev_enabled = {}
            prev_vis = getattr(self, "_face_prev_visible", {})
            self._face_prev_visible = {}
            for attr in ("_left_panel", "_right_panel"):
                panel = getattr(self, attr, None)
                if panel is not None and prev_vis.get(attr, False):
                    if attr == "_left_panel":
                        sb = getattr(self, "_stats_box", None)
                        if sb is not None and sb.isHidden():
                            continue
                    panel.show()
            self._position_corner_panels()
            for attr in ("_news_video_panel", "_fx_graph_panel"):
                parked_key = f"_face_parked{attr}"
                if getattr(self, parked_key, False):
                    setattr(self, parked_key, False)
                    panel = getattr(self, attr, None)
                    if panel is not None and not getattr(panel, "_closed", True):
                        panel.show()
                        panel.raise_()
            if getattr(self, "_face_parked_earth_box", False):
                self._face_parked_earth_box = False
                earth_box = getattr(self, "_earth_box", None)
                if (earth_box is not None and earth_box.isWindow()
                        and not getattr(self, "_earth_user_closed", False)):
                    earth_box.show()
                    self._position_earth_box()
                    earth_box.raise_()

    def _on_face_cam(self, ok: bool) -> None:
        """First camera check result (main thread)."""
        if ok:
            self._face_btn.show()
            self._face_re_btn.show()
        if self._face_mode != "pending":
            return
        if not ok or not self._face_cfg.get("enabled", True):
            self._face_mode = "off"
            self._face_gate.set()
            QTimer.singleShot(0, self._ensure_default_workspace)
            return
        self._face_begin("auto")

    def _face_begin(self, target: str) -> None:
        self._face_target = target
        self._face_mode = "prep"
        self._face_overlay.set_mode("prep", True)
        self._face_cover(True)
        if self._face_engine.ready:
            self._on_face_ready(True)
        else:
            threading.Thread(target=self._face_prep_worker, daemon=True,
                             name="face-init").start()

    def _face_prep_worker(self) -> None:
        ok = False
        try:
            ok = self._face_engine.load(lambda m: self._face_evt_sig.emit("info", 0, m))
        except Exception as e:
            print(f"[FaceUnlock] Prep error: {e}")
        self._face_ready_sig.emit(bool(ok))

    def _on_face_ready(self, ok: bool) -> None:
        if self._face_mode != "prep":
            return                      # user skipped while it was loading
        if not ok:
            self._face_fail_open("face recognition is unavailable on this setup")
            return
        if self._face_target == "reenroll":
            self._face_enter("reenroll")
        elif self._face_stored is not None and len(self._face_stored) > 0:
            self._face_enter("lock")
        else:
            self._face_enter("enroll")

    def _face_enter(self, mode: str) -> None:
        self._face_samples = []
        self._face_new = []
        self._face_streak = 0
        self._face_last = 0.0
        self._face_last_sample = 0.0
        self._face_overlay.set_mode(mode, bool(self._face_cfg.get("allow_skip", True)))
        self._face_mode = mode          # set last: the worker starts on this

    def _face_fail_open(self, reason: str) -> None:
        self._face_mode = "off"
        self._face_cover(False)
        self._face_gate.set()
        self._log.append_log(f"SYS: Face unlock skipped — {reason}.")
        QTimer.singleShot(0, self._ensure_default_workspace)

    def _face_unlock_ui(self, text: str) -> None:
        self._face_mode = "unlocking"
        self._face_overlay.set_status(text, C.GREEN)
        QTimer.singleShot(700, self._face_finish_unlock)

    def _face_finish_unlock(self) -> None:
        self._face_mode = "unlocked"
        self._face_cover(False)
        self._face_gate.set()
        QTimer.singleShot(0, self._ensure_default_workspace)

    def _face_action(self) -> None:
        """The overlay's button (meaning depends on the current mode)."""
        mode = self._face_mode
        if mode == "prep":
            self._face_fail_open("skipped while preparing")
        elif mode == "lock":
            self._log.append_log("SYS: Face unlock bypassed for this launch.")
            self._face_finish_unlock()
        elif mode == "enroll":
            self._face_cfg["enabled"] = False
            _face_cfg_save(self._face_cfg)
            self._update_face_btn()
            self._log.append_log("SYS: Face unlock turned off (re-enable it from the settings menu).")
            self._face_finish_unlock()
        elif mode == "reenroll":
            self._face_finish_unlock()

    def _on_face_evt(self, kind: str, n: int, msg: str) -> None:
        try:
            if kind in ("info", "warn"):
                if self._face_mode in _FACE_COVER and self._face_mode != "unlocking":
                    self._face_overlay.set_status(msg, C.RED if kind == "warn" else C.TEXT_MED)
            elif kind == "progress":
                if self._face_mode in ("enroll", "reenroll"):
                    self._face_overlay.set_progress(n, _FACE_ENROLL_N)
                    if msg:
                        self._face_overlay.set_status(msg, C.PRI)
            elif kind == "unlock":
                self._face_verified = True
                self._log.append_log("SYS: Face recognised — unlocked.")
                self._face_unlock_ui("ACCESS GRANTED")
            elif kind == "enrolled":
                samples = list(self._face_new or [])
                if not samples:
                    self._face_fail_open("no face data was captured")
                    return
                self._face_cfg["enrolled"] = samples
                self._face_cfg["enabled"] = True
                if not _face_cfg_save(self._face_cfg):
                    self._log.append_log("ERR: Could not save face data — you will be asked to enrol again next launch.")
                self._face_stored = _face_stored_from(self._face_cfg)
                self._update_face_btn()
                self._log.append_log("SYS: Face registered. Face unlock is on.")
                self._face_unlock_ui("FACE REGISTERED")
        except Exception as e:
            print(f"[FaceUnlock] Event error: {e}")

    def _face_on_frame(self, frame) -> None:
        """Runs on the room-watch thread with each full-size camera frame."""
        try:
            mode = self._face_mode
            if mode not in ("lock", "enroll", "reenroll") or not self._face_engine.ready:
                return
            now = time.monotonic()
            if now - self._face_last < 0.25:
                return
            self._face_last = now
            import numpy as np
            n, feat, fw = self._face_engine.analyse(frame)
            self._face_box_sig.emit(self._face_engine.last_box)
            emit = self._face_evt_sig.emit
            if n == 0:
                self._face_streak = 0
                emit("info", 0, "NO FACE DETECTED — LOOK AT THE CAMERA")
                return
            if mode == "lock":
                stored = self._face_stored
                if stored is None or len(stored) == 0:
                    return
                if n != 1:
                    self._face_streak = 0
                    emit("warn", 0, "ONLY ONE PERSON IN FRAME, PLEASE")
                    return
                issue = _face_position_issue(fw, self._face_engine.last_box)
                if issue:
                    self._face_streak = 0
                    emit("warn", 0, issue)
                    return
                if feat is None:
                    self._face_streak = 0
                    emit("info", 0, "NO FACE DETECTED — LOOK AT THE CAMERA")
                    return
                score = float(np.max(stored @ feat))
                if score >= _FACE_THRESH:
                    self._face_streak += 1
                    if self._face_streak >= _FACE_NEED:
                        self._face_mode = "unlocking"
                        emit("unlock", 0, "")
                    else:
                        emit("info", 0, "VERIFYING…")
                else:
                    self._face_streak = 0
                    emit("warn", 0, "FACE NOT RECOGNISED")
                return
            # ── enrolment ──
            if n > 1:
                emit("warn", 0, "ONLY ONE PERSON IN FRAME, PLEASE")
                return
            issue = _face_position_issue(fw, self._face_engine.last_box)
            if issue:
                emit("warn", 0, issue)
                return
            if feat is None:
                emit("info", 0, "NO FACE DETECTED — LOOK AT THE CAMERA")
                return
            if now - self._face_last_sample < 0.6:
                return
            self._face_last_sample = now
            self._face_samples.append(feat)
            k = len(self._face_samples)
            emit("progress", k, f"CAPTURING… {k}/{_FACE_ENROLL_N}")
            if k >= _FACE_ENROLL_N:
                arr = np.stack(self._face_samples)
                sims = arr @ arr.T
                mean_sim = float((sims.sum() - k) / (k * (k - 1)))
                if mean_sim < 0.45:
                    self._face_samples = []
                    emit("progress", 0, "")
                    emit("warn", 0, "COULD NOT GET A STABLE READING — HOLD STILL AND TRY AGAIN")
                else:
                    self._face_new = [[round(float(x), 6) for x in s] for s in self._face_samples]
                    self._face_mode = "unlocking"
                    emit("enrolled", k, "")
        except Exception as e:
            print(f"[FaceUnlock] Frame error: {e}")

    def _update_face_btn(self) -> None:
        if not hasattr(self, "_face_btn"):
            return
        if self._face_cfg.get("enabled", True):
            self._face_btn.setText("◉  FACE UNLOCK: ON")
            self._face_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._face_btn.setText("◉  FACE UNLOCK: OFF")
            self._face_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    def _toggle_face_unlock(self) -> None:
        if self._face_mode not in ("unlocked", "off"):
            return
        if self._face_cfg.get("enabled", True):
            self._face_cfg["enabled"] = False
            _face_cfg_save(self._face_cfg)
            self._log.append_log("SYS: Face unlock OFF.")
        else:
            self._face_cfg["enabled"] = True
            _face_cfg_save(self._face_cfg)
            if self._face_stored is None or len(self._face_stored) == 0:
                self._update_face_btn()
                self._reenroll_face()
                return
            self._log.append_log("SYS: Face unlock ON — it will lock on the next launch.")
        self._update_face_btn()

    def _reenroll_face(self) -> None:
        if self._face_mode not in ("unlocked", "off"):
            return
        if not (self._room_enabled and self._room_live):
            self._log.append_log("SYS: Face enrolment needs the camera — no live camera "
                                 "(press F8 to turn the room watch back on).")
            return
        self._face_begin("reenroll")

    def _show_learning_dialog(self) -> None:
        """Open the Adaptive Intelligence review dialog."""
        try:
            from ui_learning import LearningReviewDialog
            dlg = LearningReviewDialog(self)
            dlg.exec()
        except Exception as exc:
            self._log.append_log(f"SYS: Learning dialog unavailable: {exc}")

    def _toggle_weather_widget(self) -> None:
        """F9 — show / hide the weather pop-up."""
        w = getattr(self, "_weather_widget", None)
        if w is None or self._face_mode in _FACE_COVER:
            return                      # nothing to toggle / lock screen is up
        if w.isVisible():
            w.hide()
        else:
            w.open_widget()

    def _position_notification_panel(self) -> None:
        panel = getattr(self, "_notification_panel", None)
        cw = self.centralWidget()
        if panel is None or cw is None:
            return
        header_bottom = 8
        if hasattr(self, "_title_bar") and hasattr(self, "_header_w"):
            header_bottom = self._title_bar.height() + self._header_w.height() + 8
        width = min(470, max(360, cw.width() - 24))
        max_h = max(220, cw.height() - header_bottom - 10)
        height = min(470, max(300, cw.height() - 24), max_h)
        anchor_x, bottom_y = _hud_notification_anchor(
            cw,
            getattr(self, "_stats_box", None),
            getattr(self, "_left_panel", None),
        )
        x = min(max(0, anchor_x), max(0, cw.width() - width - 10))
        y = max(header_bottom, bottom_y - height)
        if y + height > cw.height() - 10:
            y = max(0, cw.height() - height - 10)
        if panel.isWindow():
            top_left = cw.mapToGlobal(QPoint(x, y))
            panel.setGeometry(top_left.x(), top_left.y(), width, height)
        else:
            panel.setGeometry(x, y, width, height)

    def _raise_notification_panel_if_visible(self) -> None:
        panel = getattr(self, "_notification_panel", None)
        if panel is not None and panel.isWindow() and panel.isVisible():
            panel.raise_()

    # [AURA-FEATURE: parallel-orchestration]
    def show_orchestration_monitor(self) -> None:
        """Open the live parallel task monitor panel on the HUD."""
        panel = getattr(self, "_orch_monitor", None)
        cw = self.centralWidget()
        if panel is None or cw is None:
            return
        width = min(440, max(340, cw.width() - 24))
        height = min(360, max(240, cw.height() - 24))
        x = max(12, cw.width() - width - 16)
        y = 64
        panel.setGeometry(x, y, width, height)
        panel.show()
        panel.raise_()

    def show_notifications_panel(self, read_aloud: bool = False) -> None:
        """Show stored notification history and optionally begin local readout."""
        if not get_notifications_config()["notifications_enabled"]:
            self.write_log("SYS: Notifications are turned off.")
            return
        if hasattr(self, "_notification_toasts"):
            self._notification_toasts.clear()
        self._notification_panel.enabled.blockSignals(True)
        self._notification_panel.enabled.setChecked(True)
        self._notification_panel.enabled.blockSignals(False)
        self._notification_panel.refresh()
        self._position_notification_panel()
        self._notification_panel.show()
        self._notification_panel.raise_()
        if read_aloud and callable(self.on_notification_read):
            self.on_notification_read()

    def handle_notification_command(self, action: str) -> str:
        """Queue a local notification command on the Qt UI thread."""
        self._notification_command_sig.emit(str(action or ""))
        return "The local notification request was handled."

    def _run_notification_command(self, action: str) -> None:
        """Run notification UI operations after dispatch to the Qt thread."""
        from core.notifications.intent import match_notification_intent

        command = str(action or "").strip().casefold()
        intent = match_notification_intent(command) or command
        if intent in {"show_read", "read", "show"}:
            self.show_notifications_panel(read_aloud=intent != "show")
            return
        if intent == "stop":
            if callable(self.on_notification_stop):
                self.on_notification_stop()
            return
        if intent == "skip":
            if callable(self.on_notification_skip):
                self.on_notification_skip()
            return
        if intent == "clear":
            self._notification_center.store.clear()
            self._clear_notifications()
            self._notification_panel.refresh()
            return
        if intent in {"enable", "disable"}:
            self._toggle_notifications(intent == "enable")
            return
        self.show_notifications_panel(read_aloud=False)

    def _toggle_notifications(self, enabled: bool) -> None:
        settings = save_notifications_config({"notifications_enabled": bool(enabled)})
        self._notification_center.update_config(settings)
        self._notification_toasts.timeout_seconds = settings["toast_timeout_seconds"]
        self._notification_toasts.max_visible = 1
        if enabled:
            self._notification_center.listener.start()
        else:
            self._notification_center.listener.stop()
            self._clear_notifications()
        self._notification_panel.refresh()

    def _on_notification(self, notification: Notification) -> None:
        # [AURA-FEATURE: presence-awareness]
        try:
            from aura_features import get_feature_registry
            pm = get_feature_registry().presence_manager
            if pm and pm.is_away:
                if pm.should_intercept(notification):
                    pm.enqueue_notification(notification)
                    return
        except Exception:
            pass
        if not self.isVisible() or self.isMinimized() or self._face_mode in _FACE_COVER:
            return
        if self._notification_panel.isVisible():
            self._notification_panel.refresh()
            return
        self._notification_toasts.enqueue(notification)

    def _on_notification_unavailable(self, reason: str) -> None:
        if self._notification_warning_shown or not get_notifications_config()[
            "notifications_enabled"
        ]:
            return
        self._notification_warning_shown = True
        self.write_log(f"SYS: {reason}")
        self._notification_toasts.enqueue(Notification(
            source="system",
            app_name="A.U.R.A.",
            title="System notification access unavailable",
            body="App notifications still work.",
            priority=30,
            category="system",
        ))

    def set_notification_reading(self, notification_id: str | None) -> None:
        self._notification_reading_sig.emit(notification_id or "")

    def mark_notification_read(self, notification_id: str) -> None:
        self._notification_read_sig.emit(notification_id)

    def _set_notification_reading(self, notification_id: str) -> None:
        self._notification_panel.set_reading(notification_id or None)

    def _mark_notification_read(self, notification_id: str) -> None:
        self._notification_center.store.mark_read(notification_id)
        if self._notification_panel.isVisible():
            current = notification_id
            self._notification_panel.refresh()
            self._notification_panel.set_reading(current)

    def _notification_panel_closed(self) -> None:
        if callable(self.on_notification_stop):
            self.on_notification_stop()

    def _clear_notifications(self) -> None:
        if callable(self.on_notification_stop):
            self.on_notification_stop()
        self._notification_toasts.clear()

    def _position_room_box(self) -> None:
        b = getattr(self, "_room_box", None)
        cw = self.centralWidget()
        if b is None or cw is None:
            return
        if b.user_moved:
            b.move_clamped(b.pos())
        else:
            # Top-right corner, just below the mic / stop / settings buttons
            # (the header is 54 px tall).
            top = (self._title_bar.height() + self._header_w.height() + 10)
            b.move(max(0, cw.width() - b.width() - 16), top)

    def _earth_close(self) -> None:
        self._earth_user_closed = True
        b = getattr(self, "_earth_box", None)
        if b is not None:
            b.hide()

    def _toggle_earth_widget(self) -> None:
        b = getattr(self, "_earth_box", None)
        if b is None or self._is_face_cover_active():
            return
        if b.isVisible():
            self._earth_user_closed = True
            b.hide()
        else:
            self._earth_user_closed = False
            b.show()
            if b._maximized:
                b.sync_parent_geometry()
            else:
                self._position_earth_box()
            b.raise_()

    def request_earth_command(self, command: str, origin: str = "",
                              destination: str = "") -> None:
        self._earth_command_sig.emit(command, origin, destination)

    def get_osiris_bridge(self):
        """Return the active EarthWidget's OSIRIS control bridge, if available."""
        b = getattr(self, "_earth_box", None)
        getter = getattr(b, "get_osiris_bridge", None)
        return getter() if callable(getter) else None

    def _handle_earth_command(self, command: str, origin: str,
                              destination: str) -> None:
        b = getattr(self, "_earth_box", None)
        if b is None:
            self.write_log("SYS: Earth widget is unavailable.")
            return
        b.handle_command(command, origin, destination)
        if command != "hide" and not b._maximized:
            self._position_earth_box()
        b.raise_()

    def _position_earth_box(self) -> None:
        b = getattr(self, "_earth_box", None)
        cw = self.centralWidget()
        if b is None or cw is None:
            return
        if b._maximized:
            b.sync_parent_geometry()
            return
        if b.user_moved:
            b.move_clamped(b.pos())
        else:
            room = getattr(self, "_room_box", None)
            if room is not None and room.isVisible():
                b._position_compact()
            else:
                top = self._title_bar.height() + self._header_w.height() + 10
                if b.isWindow():
                    origin = cw.mapToGlobal(QPoint(0, 0))
                    pt = QPoint(origin.x() + max(0, cw.width() - b.width() - 16), origin.y() + top)
                else:
                    pt = QPoint(max(0, cw.width() - b.width() - 16), top)
                b.move_clamped(pt)

    def _set_idle_timers_paused(self, paused: bool) -> None:
        if paused:
            if hasattr(self, "hud") and hasattr(self.hud, "_tmr"):
                self.hud._tmr.stop()
            if hasattr(self, "_clock_tmr"):
                self._clock_tmr.stop()
            if hasattr(self, "_metric_tmr"):
                self._metric_tmr.stop()
            if getattr(self, "_earth_cover_timer", None) is not None:
                self._earth_cover_timer.stop()
        else:
            if hasattr(self, "hud") and hasattr(self.hud, "_tmr"):
                if not self.hud._tmr.isActive():
                    self.hud._tmr.start()
            if hasattr(self, "_clock_tmr") and not self._clock_tmr.isActive():
                self._clock_tmr.start(1000)
                self._tick_clock()
            if hasattr(self, "_metric_tmr") and not self._metric_tmr.isActive():
                self._metric_tmr.start(2000)
                self._update_metrics()
            if getattr(self, "_earth_cover_timer", None) is not None and not self._earth_cover_timer.isActive():
                self._earth_cover_timer.start()

    def _leave_background_mode(self) -> None:
        """Transition out of background mode once the main window is shown."""
        if not getattr(self, "_background_mode", False):
            return
        self._background_mode = False
        if getattr(self, "_face_mode", None) == "deferred":
            self._face_mode = "pending"
            self._face_gate.clear()
            self._schedule_face_timeout()
        if (
            getattr(self, "_earth_box", None) is not None
            and not self._earth_box.isVisible()
            and not getattr(self, "_earth_user_closed", False)
            and getattr(self, "_face_mode", "off") not in _FACE_COVER
        ):
            self._position_earth_box()
            self._earth_box.show()
        if (
            getattr(self, "_room_enabled", False)
            and getattr(self, "_room_thread", None) is None
            and not is_camera_paused()
        ):
            self._room_start()
        if (
            hasattr(self, "_weather_widget")
            and not self._weather_widget.isVisible()
            and not getattr(self, "_weather_user_closed", False)
        ):
            self._weather_widget.open_widget()
        if hasattr(self, "_model_router") and _read_full_config().get("gemini_api_key"):
            self._model_router.start_refresh()
        if (
            hasattr(self, "_notification_center")
            and get_notifications_config()["notifications_enabled"]
        ):
            self._notification_center.start()

    def _show_floating_earth_if_ready(self) -> None:
        earth_box = getattr(self, "_earth_box", None)
        earth_window_fn = getattr(self, "_earth_is_window", None)
        if (
            earth_box is None
            or not (callable(earth_window_fn) and earth_window_fn())
            or earth_box.isVisible()
            or getattr(self, "_background_mode", False)
            or getattr(self, "_earth_user_closed", False)
            or getattr(self, "_face_mode", "off") in _FACE_COVER
        ):
            return
        self._position_earth_box()
        earth_box.show()
        earth_box.raise_()

    def showEvent(self, e):
        super().showEvent(e)
        self._leave_background_mode()
        self._set_idle_timers_paused(False)
        orb = getattr(self, "_background_orb", None)
        if orb is not None and orb.isVisible() and not orb._hiding:
            orb.hide_animated()
        self._show_floating_earth_if_ready()
        self._background_shown_sig.emit()
        if not self._background_mode:
            QTimer.singleShot(180, self._ensure_default_workspace)

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.WindowStateChange:
            minimized = self.isMinimized()
            if not minimized and self.isVisible():
                self._set_idle_timers_paused(False)
            elif minimized:
                self._set_idle_timers_paused(True)
            mini = getattr(self, "_mini_orb", None)
            if mini is not None:
                # Windows' own minimise button -> orb appears; restore -> it goes.
                if minimized:
                    mini.show_mini()
                    news_video = getattr(self, "_news_video_panel", None)
                    if news_video is not None and not getattr(news_video, "_closed", True):
                        news_video.pause_for_minimize()
                    fx_panel = getattr(self, "_fx_graph_panel", None)
                    if fx_panel is not None and not getattr(fx_panel, "_closed", True):
                        fx_panel.hide()
                else:
                    mini.hide_mini()
                    news_video = getattr(self, "_news_video_panel", None)
                    if news_video is not None and not getattr(news_video, "_closed", True):
                        news_video.resume_after_minimize()
                    QTimer.singleShot(80, self._restore_workspace_panels)

    def closeEvent(self, e):
        # [AURA-FEATURE: presence-awareness]
        try:
            from aura_features import get_feature_registry
            pm = get_feature_registry().presence_manager
            if pm and pm.is_away:
                e.ignore()
                return
        except Exception:
            pass

        app = QApplication.instance()
        if (
            app is not None
            and app.property("_aura_tray_resident")
            and not app.property("_aura_quitting")
        ):
            e.ignore()
            self._close_news_video()
            self._close_fx_graph(force=True)
            earth_box = getattr(self, "_earth_box", None)
            if earth_box is not None and earth_box.isWindow() and earth_box.isVisible():
                earth_box.hide()
            notif_panel = getattr(self, "_notification_panel", None)
            if notif_panel is not None and notif_panel.isWindow() and notif_panel.isVisible():
                notif_panel.hide()
            room_settings = getattr(self, "_room_settings_ov", None)
            if room_settings is not None and room_settings.isWindow() and room_settings.isVisible():
                room_settings.hide()
            self._default_workspace_launched = False
            if getattr(self, "_face_mode", None) in (
                "pending", "prep", "lock", "enroll", "reenroll"
            ):
                self._face_cover(False)
                self._room_halt(0.0)
                self._face_mode = "deferred"
                self._face_gate.set()
                self._background_mode = True
            self._set_idle_timers_paused(True)
            self._background_hidden_sig.emit()
            self.hide()
            return
        if (
            app is not None
            and not app.property("_aura_tray_resident")
            and not app.property("_aura_quitting")
        ):
            quit_callback = getattr(app, "_aura_quit_callback", None)
            if callable(quit_callback):
                e.ignore()
                quit_callback()
                return
        if (
            (app is None or not app.property("_aura_quitting"))
            and _Motion.main_out(self, e)
        ):                                  # first pass: fade everything out, then re-enter
            return
        _Motion.quitting = True             # really closing: no more deferred fades
        self._background_orb.hide()
        try:
            self._edge_resizer.detach()
        except Exception:
            pass
        self._news_shutting_down = True
        self._open_seq.cancel()
        self._close_news_video()
        self._close_fx_graph(force=True)
        earth_box = getattr(self, "_earth_box", None)
        if earth_box is not None:
            try:
                earth_box.close()
            except Exception as exc:
                print(f"[Earth] Shutdown failed: {exc}")
        for _bw in (self._browser_win, self._edge_win, self._stream_win):
            try:
                if _bw is not None:
                    _bw.shutdown()
            except Exception as exc:
                print(f"[Browser] Shutdown failed: {exc}")
        try:
            if callable(self.on_notification_stop):
                self.on_notification_stop()
            self._notification_toasts.clear()
            self._notification_center.stop()
        except Exception as exc:
            print(f"[Notifications] Shutdown failed: {exc}")
        try:
            if self._system_panel is not None:
                self._system_panel.close()
            if self._system_state_unsubscribe:
                self._system_state_unsubscribe()
            self.system_controls_manager.close()
        except Exception as exc:
            print(f"[SystemControls] Shutdown failed: {exc}")
        try:
            self._mini_orb.hide_mini()
        except Exception:
            pass
        try:
            alerts = getattr(self, "_room_alerts", None)
            if alerts is not None:
                alerts.stop()
        except Exception:
            pass
        try:
            self._room_enabled = False
            self._room_halt(1.0)
        except Exception:
            pass
        # NEURAL: cancel and join the scanner before Qt destroys its parent.
        try:
            self._neural_view.cancel_scan()
            worker = getattr(self._neural_view, "_worker", None)
            if worker is not None and worker.isRunning():
                worker.wait(1500)
            if getattr(self, "_neural_win", None) is not None:
                self._neural_win.close()
        except Exception as exc:
            print(f"[Neural] Shutdown cleanup failed: {exc}")
        super().closeEvent(e)

    # --- In-app browser ("Run <site> in you") ------------------------------
    #
    # Typed commands are caught in _send(); spoken ones arrive as "You: …" log
    # lines (the same lines the log panel shows) and are caught by
    # _browser_log_tap(). Both end in _on_browser_cmd(), which runs on the Qt
    # thread. Plugins and worker threads can use AuraUI.open_in_browser() etc.,
    # which go through _browser_cmd_sig like every other panel.
    def _has_in_app_browser(self) -> bool:
        return bool(
            HAVE_WEB
            or (not getattr(self, "_edge_broken", False) and _edge_available())
        )

    def _ensure_browser(self, backend: str = "qt"):
        """The browser window for an engine: "qt" = built-in Chromium,
        "edge" = Windows' Edge engine (only when it is installed)."""
        if backend == "edge" and (getattr(self, "_edge_broken", False) or not _edge_available()):
            backend = "qt"
        if backend == "qt" and not HAVE_WEB:
            if not getattr(self, "_edge_broken", False) and _edge_available():
                backend = "edge"
            else:
                return None
        if backend == "edge":
            if self._edge_win is None:
                w = AuraBrowserWindow(self, backend="edge")
                w.audible_changed.connect(self._on_browser_audible)
                w.closed.connect(self._on_browser_closed)
                w.backend_failed.connect(self._on_edge_failed)
                self._edge_win = w
            return self._edge_win
        if self._browser_win is None:
            w = AuraBrowserWindow(self)
            w.audible_changed.connect(self._on_browser_audible)
            w.closed.connect(self._on_browser_closed)
            w.edge_requested.connect(self._on_edge_requested)
            w.native_stream_requested.connect(self._on_native_stream_from_browser)
            self._browser_win = w
        return self._browser_win

    def _ensure_stream_window(self) -> NativeStreamWindow:
        if self._stream_win is None:
            w = NativeStreamWindow(self)
            w.audible_changed.connect(self._on_stream_audible)
            w.closed.connect(self._on_stream_closed)
            w.browser_fallback_requested.connect(self._on_stream_browser_fallback)
            self._stream_win = w
        return self._stream_win

    def _on_stream_browser_fallback(self, url: str) -> None:
        if self._stream_win is not None and self._stream_win.isVisible():
            self._stream_win.close()
        self._open_in("edge" if self._wants_edge(url) else "qt", url, "", url)

    def _on_stream_cmd(self, action: str, url: str, label: str) -> None:
        if action == "close":
            if self._stream_win is not None and self._stream_win.isVisible():
                self._stream_win.close()
                self._log.append_log("SYS: Live stream closed.")
            return
        win = self._ensure_stream_window()
        win.open_stream(url, label)
        self._log.append_log(f"SYS: Playing stream natively inside {self._assistant_name}.")

    def _on_native_stream_from_browser(self, url: str) -> None:
        for w in (self._browser_win, self._edge_win):
            if w is not None and w.isVisible():
                w.close()
        self._on_stream_cmd("open", url, "")

    def _on_stream_audible(self, audible: bool) -> None:
        if audible and not self._muted:
            self._stream_auto_muted = True
            self._set_muted(
                True,
                "The live stream is playing sound — silence it, close it, "
                "or press F4 to talk. Typing still works.",
            )
        elif not audible and self._stream_auto_muted:
            self._stream_auto_muted = False
            self._set_muted(False, "The live stream is quiet again.")

    def _on_stream_closed(self) -> None:
        if self._stream_auto_muted:
            self._stream_auto_muted = False
            self._set_muted(False, "The live stream was closed.")

    def _wants_edge(self, url: str) -> bool:
        """Sites this build of Chromium cannot play go to the Edge engine."""
        if self._edge_broken or not _edge_available():
            return False
        if _BR_PREFER_EDGE:
            return True
        host = QUrl(url).host()
        return _br_hit(host, _BR_DRM_HOSTS) or _br_hit(host, _BR_H264_HOSTS)

    def _open_in(self, backend: str, url: str, fallback: str, label: str) -> None:
        win = self._ensure_browser(backend)
        if win is None:
            if url and label != "CAD preview":
                _open_system_browser_silently(url)
            return
        backend = getattr(win, "_backend", backend)
        if backend == "qt" and label == "CAD preview":
            try:
                win.view.page().settings().setAttribute(
                    QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls,
                    True,
                )
                win._cad_viewer_active = True
            except Exception:
                _LOGGER.exception("Could not enable local model loading for the CAD viewer")
                self._log.append_log("ERR: The CAD preview could not read its local model.")
                return
        other = self._browser_win if backend == "edge" else self._edge_win
        if other is not None and other.isVisible():     # one window at a time: take its place
            win._placed = True
            win.setGeometry(other.geometry())
            other.close()
        if backend == "edge":
            self._edge_last = (url, fallback, label)
        win.open_url(url, fallback)
        engine = " (Edge engine)" if backend == "edge" else ""
        self._log.append_log(f"SYS: Opening {label} inside {self._assistant_name}{engine}.")

    def _on_edge_failed(self, why: str) -> None:
        """The Edge engine would not start: carry on in the built-in one or system browser."""
        self._edge_broken = True
        last = self._edge_last
        if self._edge_win is not None:
            self._edge_win.close()
        if HAVE_WEB:
            self._log.append_log(f"ERR: Edge engine could not start ({why}). "
                                 "Using the built-in browser instead.")
            if last:
                self._open_in("qt", *last)
        elif last and last[0]:
            _open_system_browser_silently(last[0])

    def _on_edge_requested(self, url: str) -> None:
        """'PLAY HERE · EDGE ENGINE' pressed in the built-in browser's notice."""
        if self._edge_broken or not _edge_available():
            return
        self._open_in("edge", url, "", url)

    def _browser_handle_text(self, text: str, voice: bool = False) -> bool:
        """True when `text` was an in-app browser command and has been handled
        here, so the caller must not pass it on to the assistant."""
        if not getattr(self, "_ready", True):
            return False
        if getattr(self, "_face_mode", None) in _FACE_COVER:
            return False
        cmd = _parse_browser_command(text, self._assistant_name)
        if cmd is None:
            return False
        now = time.monotonic()
        if cmd == self._br_last_cmd and now - self._br_last_t < 4.0:
            return True                         # the same command echoed twice
        self._br_last_cmd, self._br_last_t = cmd, now
        if voice:
            _arm_browser_guard(10.0)            # keep the PC's browser shut
        self._on_browser_cmd(*cmd)
        return True

    def _browser_log_tap(self, text: str) -> None:
        """Spoken commands: watch the 'You: …' lines the voice pipeline logs."""
        try:
            lines = (text or "").strip().splitlines()
            line = lines[0].strip() if lines else ""
            if line[:4].lower() != "you:":
                return
            spoken = line[4:].strip()
            if not spoken:
                return
            now = time.monotonic()
            joined = spoken
            if self._br_buf and now - self._br_buf_t < 2.5:
                joined = f"{self._br_buf} {spoken}"      # transcript in pieces
            self._br_buf, self._br_buf_t = joined, now
            for cand in (spoken, joined):
                voice_callback = getattr(self, "on_voice_text", None)
                if callable(voice_callback) and voice_callback(cand):
                    self._br_buf = ""
                    return
                if self._handle_neural_map_command(cand):
                    self._br_buf = ""
                    return
                if self._browser_handle_text(cand, voice=True):
                    self._br_buf = ""
                    return
        except Exception as exc:                          # never break the log
            print(f"[Browser] voice tap failed: {exc}")

    def _handle_neural_map_command(self, text: str) -> bool:
        neural = getattr(self, "_neural_view", None)
        if neural is None:
            return False
        if not re.search(r"\b(?:show|open|display)\s+(?:the\s+)?(?:neural\s+)?map\s+of\b",
                         text or "", re.IGNORECASE):
            return False
        if self._hud_mode != "neural":
            self._set_hud_mode("neural")
        return neural.open_folder_command(text)

    def _on_browser_cmd(self, action: str, url: str, fallback: str, label: str) -> None:
        if action == "close":
            shut = False
            for w in (self._browser_win, self._edge_win):
                if w is not None and w.isVisible():
                    w.close()
                    shut = True
            self._log.append_log("SYS: Browser closed." if shut else "SYS: The browser is not open.")
            return
        self._open_in("edge" if self._wants_edge(url) else "qt", url, fallback, label)

    def _run_cad_viewer_command(self, command: str) -> None:
        """Dispatch a fixed CAD control set to the currently open browser page."""
        allowed = {"rotate", "zoom_in", "zoom_out", "reset", "wireframe",
                   "explode", "grid", "screenshot"}
        if command not in allowed:
            _LOGGER.warning("Rejected unknown CAD viewer command")
            return
        script = (
            "window.dispatchEvent(new CustomEvent('aura-cad-command',{detail:"
            + json.dumps(command)
            + "}));"
        )
        viewer_path = (
            Path(__file__).resolve().parent
            / "aura_cad" / "viewer" / "assets" / "viewer.html"
        )
        for window in (self._browser_win,):
            if window is None:
                continue
            current = window.view.url()
            if not current.isLocalFile() or Path(current.toLocalFile()).resolve() != viewer_path:
                continue
            page = window.view.page()
            page.runJavaScript(script)

    def _on_browser_audible(self, audible: bool) -> None:
        """Close the microphone while a page is making sound.

        Same reasoning as the HUD video: the page plays through its own output,
        so the assistant would otherwise answer it. Only if the app closed the
        mic — a mic the user muted stays muted, and F4 hands control back."""
        if audible and not self._muted:
            self._browser_auto_muted = True
            self._set_muted(True, "The browser is playing sound — close it, silence "
                                  "it, or press F4 to talk. Typing still works.")
        elif not audible and self._browser_auto_muted:
            self._browser_auto_muted = False
            self._set_muted(False, "The browser is quiet again.")

    def _on_browser_closed(self) -> None:
        if self._browser_auto_muted:                    # give the mic back
            self._browser_auto_muted = False
            self._set_muted(False, "The browser was closed.")

    # --- Video in the HUD area ---------------------------------------------
    #
    # Everything below runs on the Qt thread. Plugins and the assistant reach it
    # through the signals above, the same way every other panel is driven, so a
    # background thread never touches a widget.
    def _build_video_surface(self) -> QWidget:
        cont = QWidget()
        cont.setStyleSheet(f"background: {C.BG};")
        v = QVBoxLayout(cont)
        v.setContentsMargins(8, 6, 8, 8)
        v.setSpacing(4)

        hdr = QHBoxLayout()
        self._video_title = QLabel("▶  VIDEO")
        self._video_title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._video_title.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(self._video_title)
        hdr.addStretch()

        def _vid_btn(text: str) -> QPushButton:
            b = QPushButton(text)
            b.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(f"""
                QPushButton {{
                    color: {C.TEXT_DIM}; background: transparent;
                    border: none; padding: 2px 6px;
                }}
                QPushButton:hover {{ color: {C.PRI}; }}
            """)
            return b

        # Muted is the default and the button says so: a soundtrack talking
        # over the assistant is the one way this feature could make it worse.
        self._video_mute_btn = _vid_btn("🔇  SOUND OFF")
        self._video_mute_btn.clicked.connect(self._toggle_video_mute)
        hdr.addWidget(self._video_mute_btn)
        close = _vid_btn("✕  CLOSE")
        close.clicked.connect(self.stop_video)
        hdr.addWidget(close)
        v.addLayout(hdr)

        self._video_scene = self._video_item = self._video_widget = None
        self._video_player = self._video_audio = None
        self._video_sound = self._video_sound_out = self._video_sync = None
        ok = False
        if HAVE_VIDEO:
            try:
                # A GRAPHICS ITEM, NOT A QVideoWidget: QVideoWidget gets a
                # native window that the compositor paints above every ordinary
                # widget (so drawers would open underneath the video). A video
                # item drawn into a QGraphicsView goes through Qt's own painter,
                # and anything laid over it stays over it.
                self._video_scene = QGraphicsScene(self)
                self._video_item = QGraphicsVideoItem()
                self._video_scene.addItem(self._video_item)
                self._video_widget = QGraphicsView(self._video_scene)
                self._video_widget.setStyleSheet("background: #000; border: none;")
                self._video_widget.setFrameShape(QGraphicsView.Shape.NoFrame)
                self._video_widget.setHorizontalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                self._video_widget.setVerticalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                self._video_widget.setSizePolicy(
                    QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
                v.addWidget(self._video_widget, stretch=1)

                self._video_audio = QAudioOutput()
                self._video_audio.setMuted(True)
                self._video_player = QMediaPlayer()
                self._video_player.setVideoOutput(self._video_item)
                self._video_item.nativeSizeChanged.connect(self._fit_video)
                self._video_player.setAudioOutput(self._video_audio)
                self._video_player.errorOccurred.connect(self._on_video_error)

                # A SECOND player for sound that arrives as a separate stream
                # (picture and sound are two URLs on some sites). Started
                # together and nudged back into line by the timer below.
                self._video_sound = QMediaPlayer()
                self._video_sound_out = QAudioOutput()
                self._video_sound_out.setMuted(True)
                self._video_sound.setAudioOutput(self._video_sound_out)

                self._video_sync = QTimer(self)
                self._video_sync.setInterval(1000)
                self._video_sync.timeout.connect(self._sync_video_sound)
                ok = True
            except Exception as e:
                print(f"[Video] setup failed ({e}) — the HUD will not show video.")
                self._video_scene = self._video_item = self._video_widget = None
                self._video_player = self._video_audio = None
                self._video_sound = self._video_sound_out = self._video_sync = None
        if not ok:
            miss = QLabel("Video playback is not available in this Qt install.")
            miss.setAlignment(Qt.AlignmentFlag.AlignCenter)
            miss.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            v.addWidget(miss, stretch=1)
        return cont

    def _on_video_open(self, source: str, title: str, muted: bool,
                       audio_source: str = "") -> None:
        if not HAVE_VIDEO or not self._video_player:
            self._log.append_log("SYS: Video playback is not available in this Qt "
                                 "install.")
            return
        # A video and the live camera cannot share the centre of the HUD.
        self._cam_stop.set()
        self._cam_relay = False

        self._video_title.setText(f"▶  {(title or 'VIDEO')[:44].upper()}")
        self._video_split = bool(audio_source)
        self._set_video_muted(bool(muted))

        try:
            is_file = Path(source).exists()
        except Exception:
            is_file = False
        url = QUrl.fromLocalFile(source) if is_file else QUrl(source)
        self._video_player.setSource(url)
        if self._video_split:
            self._video_sound.setSource(QUrl(audio_source))
        self._hud_cam_stack.setCurrentIndex(2)
        self._video_on = True
        # Re-run now that the video counts as playing: _set_video_muted ran
        # before this line and saw no video, so its mic check was a no-op.
        self._sync_mic_for_video()
        self._video_player.play()
        if self._video_split:
            self._video_sound.play()
            self._video_sync.start()

    def _fit_video(self, *_a) -> None:
        """Size the picture to the panel, keeping its shape."""
        if not (self._video_item and self._video_widget):
            return
        try:
            native = self._video_item.nativeSize()
            if native.isEmpty():
                return
            view = self._video_widget.viewport().size()
            scale = min(view.width() / native.width(),
                        view.height() / native.height())
            w, h = native.width() * scale, native.height() * scale
            self._video_item.setSize(QSizeF(w, h))
            self._video_scene.setSceneRect(0, 0, w, h)
            self._video_widget.centerOn(self._video_item)
        except Exception:
            pass

    def _on_video_close(self) -> None:
        if self._video_sync:
            self._video_sync.stop()
        for p in (self._video_player, self._video_sound):
            if p:
                p.stop()
                p.setSource(QUrl())
        self._video_split = False
        was_on = self._video_on
        self._video_on = False
        if was_on or self._hud_cam_stack.currentIndex() == 2:
            self._hud_cam_stack.setCurrentIndex(self._hud_home_index())
        self._sync_mic_for_video()      # gives the microphone back

    def _set_video_muted(self, muted: bool) -> None:
        """Silence whichever output is carrying the sound for this video."""
        muted = bool(muted)
        if self._video_audio:
            self._video_audio.setMuted(muted)
        if self._video_sound_out:
            self._video_sound_out.setMuted(muted)
        self._sync_video_mute_btn()
        self._sync_mic_for_video()

    def _on_video_mute(self, muted: bool) -> None:
        self._set_video_muted(muted)

    def _sync_mic_for_video(self) -> None:
        """Close the microphone while the video is making sound.

        The assistant subtracts its OWN output from the microphone, but a video
        plays through a different output entirely, so it would answer the film.
        The microphone therefore closes for exactly as long as the sound is on
        and opens again by itself when it goes off or the video is closed.
        Only if the app closed it: a microphone the user muted stays muted, and
        pressing the mute key during a video hands the decision back to them.
        """
        sound_on = bool(self._video_on and self._video_sound_out
                        and not self._video_sound_out.isMuted())
        if sound_on and not self._muted:
            self._video_auto_muted = True
            self._set_muted(True, "The video's sound is on — silence it, close "
                                  "it, or press F4 to talk. Typing still works.")
        elif not sound_on and self._video_auto_muted:
            self._video_auto_muted = False
            self._set_muted(False, "The video is quiet again.")

    def _sync_video_sound(self) -> None:
        """Keep the separate soundtrack in step with the picture (only nudged
        when the drift is audible, since correcting less is itself audible)."""
        if not (self._video_split and self._video_sound and self._video_player):
            return
        try:
            if self._video_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                return
            drift = self._video_sound.position() - self._video_player.position()
            if abs(drift) > 300:
                self._video_sound.setPosition(self._video_player.position())
        except Exception:
            pass

    def _sync_video_mute_btn(self) -> None:
        out = self._video_sound_out if self._video_split else self._video_audio
        muted = bool(out and out.isMuted())
        self._video_mute_btn.setText("🔇  SOUND OFF" if muted else "🔊  SOUND ON")

    def _toggle_video_mute(self) -> None:
        out = self._video_sound_out if self._video_split else self._video_audio
        if out:
            self._set_video_muted(not out.isMuted())

    def _on_video_error(self, *_a) -> None:
        err = ""
        try:
            err = self._video_player.errorString()
        except Exception:
            pass
        self._log.append_log(f"SYS: The video could not be played{(' — ' + err) if err else ''}.")
        self._on_video_close()

    def stop_video(self) -> None:
        self._video_close_sig.emit()

    def video_is_playing(self) -> bool:
        return bool(self._video_on)

    # ------------------------------------------------------------------
    # Icon generation — arc-reactor style, rendered with Pillow
    # ------------------------------------------------------------------
    @staticmethod
    def _build_aura_icon(out_path: Path) -> bool:
        """
        Render an AURA arc-reactor icon at 4× resolution and downsample
        for crisp results at all sizes. Saves a multi-res .ico to out_path.
        Returns True on success.
        """
        try:
            import math
            import PIL.Image
            import PIL.ImageDraw
            import PIL.ImageFilter
        except ImportError:
            return False

        CYAN   = (0, 212, 255)
        DIM    = (0, 100, 140)
        DARK   = (0, 6, 10)
        GLOW   = (0, 160, 200)
        WHITE  = (220, 240, 255)

        def _render(sz: int) -> PIL.Image.Image:
            S  = sz * 4                     # draw at 4× then downscale
            img = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            d   = PIL.ImageDraw.Draw(img)
            cx = cy = S // 2

            # ── filled background circle ──────────────────────────────────
            R = S // 2 - 2
            d.ellipse([cx-R, cy-R, cx+R, cy+R], fill=(*DARK, 255))

            # ── outer border ring ─────────────────────────────────────────
            lw = max(2, S // 40)
            d.ellipse([cx-R, cy-R, cx+R, cy+R],
                      outline=(*CYAN, 220), width=lw)

            # ── mid decorative ring ───────────────────────────────────────
            R2 = int(R * 0.72)
            d.ellipse([cx-R2, cy-R2, cx+R2, cy+R2],
                      outline=(*DIM, 180), width=max(1, lw // 2))

            # ── 6 radial spokes (hex bolt) ────────────────────────────────
            R_inner = int(R * 0.30)
            R_outer = int(R * 0.62)
            spoke_w = max(1, S // 80)
            for i in range(6):
                angle = math.radians(i * 60 - 30)
                x1 = cx + int(R_inner * math.cos(angle))
                y1 = cy + int(R_inner * math.sin(angle))
                x2 = cx + int(R_outer * math.cos(angle))
                y2 = cy + int(R_outer * math.sin(angle))
                d.line([x1, y1, x2, y2], fill=(*GLOW, 200), width=spoke_w)

            # ── 6 tick marks on outer ring ────────────────────────────────
            for i in range(6):
                angle = math.radians(i * 60)
                for dr in range(lw * 2):
                    rx = (R - lw - dr)
                    d.point(
                        [cx + int(rx * math.cos(angle)),
                         cy + int(rx * math.sin(angle))],
                        fill=(*WHITE, 220),
                    )

            # ── inner glowing ring ────────────────────────────────────────
            Ri = int(R * 0.26)
            d.ellipse([cx-Ri, cy-Ri, cx+Ri, cy+Ri],
                      outline=(*CYAN, 255), width=max(2, lw))

            # ── bright glow soft blur applied before core ─────────────────
            # (draw a slightly larger cyan circle on a separate layer)
            glow_layer = PIL.Image.new("RGBA", (S, S), (0, 0, 0, 0))
            gd = PIL.ImageDraw.Draw(glow_layer)
            Rc = int(R * 0.13)
            gd.ellipse([cx-Rc*2, cy-Rc*2, cx+Rc*2, cy+Rc*2],
                       fill=(*CYAN, 110))
            glow_layer = glow_layer.filter(PIL.ImageFilter.GaussianBlur(S // 14))
            img = PIL.Image.alpha_composite(img, glow_layer)
            d   = PIL.ImageDraw.Draw(img)

            # ── core dot ──────────────────────────────────────────────────
            d.ellipse([cx-Rc, cy-Rc, cx+Rc, cy+Rc], fill=(*WHITE, 255))

            # ── downscale to target size ──────────────────────────────────
            return img.resize((sz, sz), PIL.Image.LANCZOS)

        try:
            sizes  = [256, 128, 64, 48, 32, 16]
            frames = [_render(s) for s in sizes]
            frames[0].save(
                out_path,
                format="ICO",
                append_images=frames[1:],
                sizes=[(s, s) for s in sizes],
            )
            return True
        except Exception as e:
            print(f"[Shortcut] ⚠️  Icon generation failed: {e}")
            return False

    @staticmethod
    def _create_lnk_windows(lnk: str, target: str, args: str,
                             work_dir: str, icon_loc: str) -> None:
        """
        Create a Windows .lnk shortcut WITHOUT launching PowerShell or cmd.
        Tries win32com (pywin32) first; falls back to wscript.exe + VBScript.
        wscript.exe is a GUI-mode host — it never opens a console window.
        """
        # ── Option 1: pywin32 (pure Python COM, zero subprocess) ──────────
        try:
            from win32com.client import Dispatch   # type: ignore
            sh = Dispatch("WScript.Shell")
            sc = sh.CreateShortCut(lnk)
            sc.TargetPath       = target
            sc.Arguments        = args
            sc.WorkingDirectory = work_dir
            sc.Description      = "J.A.R.V.I.S AI Assistant"
            sc.IconLocation     = icon_loc
            sc.save()
            return
        except ImportError:
            pass

        # ── Option 2: wscript.exe + VBScript (always available on Windows,
        #    GUI-mode executable — never opens a console window) ────────────
        def _vbs_quote(value: str) -> str:
            return '"' + value.replace('"', '""') + '"'

        vbs = "\n".join([
            'Set ws = CreateObject("WScript.Shell")',
            f'Set sc = ws.CreateShortcut({_vbs_quote(lnk)})',
            f'sc.TargetPath = {_vbs_quote(target)}',
            f'sc.Arguments = {_vbs_quote(args)}',
            f'sc.WorkingDirectory = {_vbs_quote(work_dir)}',
            'sc.Description = "J.A.R.V.I.S AI Assistant"',
            f'sc.IconLocation = {_vbs_quote(icon_loc)}',
            'sc.Save',
        ])
        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".vbs")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(vbs.encode("utf-16"))
            proc = subprocess.Popen(
                ["wscript.exe", "/nologo", tmp],
                creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
            )
            if proc.wait(timeout=10) != 0:
                raise RuntimeError("Windows Script Host could not write the shortcut.")
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass

    @staticmethod
    def _get_desktop_dir() -> Path:
        return get_desktop_dir()

    def _create_desktop_shortcut(self):
        """
        Create a desktop shortcut on Windows / macOS / Linux.
        Never opens a terminal, console, or PowerShell window on any platform.
        """
        import stat as _stat
        try:
            script = (BASE_DIR / "main.py").resolve()
            desktop = get_desktop_dir()
            desktop.mkdir(parents=True, exist_ok=True)
            frozen = bool(getattr(sys, "frozen", False) or "__compiled__" in globals())
            target = _shortcut_interpreter()
            args = build_shortcut_arguments(script, frozen=frozen)
            ico_path = BASE_DIR / "config" / "aura.ico"
            if not ico_path.exists():
                self._build_aura_icon(ico_path)

            _os = platform.system()

            # ── Windows ───────────────────────────────────────────────────────
            if _os == "Windows":
                lnk      = str(desktop / "AURA.lnk")
                icon_loc = str(ico_path) if ico_path.exists() else f"{target},0"
                self._create_lnk_windows(lnk, target, args,
                                         str(script.parent), icon_loc)

            # ── macOS — proper .app bundle (no Terminal window) ───────────────
            elif _os == "Darwin":
                app     = desktop / "AURA.app"
                mac_dir = app / "Contents" / "MacOS"
                res_dir = app / "Contents" / "Resources"
                mac_dir.mkdir(parents=True, exist_ok=True)
                res_dir.mkdir(exist_ok=True)

                # Launcher executable (bash — runs as background process,
                # macOS does NOT open Terminal for executables inside .app bundles)
                launcher = mac_dir / "AURA"
                launch_parts = [target]
                if not frozen:
                    launch_parts.append(str(script))
                launcher.write_text(
                    "#!/usr/bin/env bash\n"
                    f"cd {shlex.quote(str(script.parent))}\n"
                    f"exec {' '.join(shlex.quote(part) for part in launch_parts)}\n"
                )
                launcher.chmod(launcher.stat().st_mode
                               | _stat.S_IEXEC | _stat.S_IXGRP | _stat.S_IXOTH)

                # Minimal Info.plist (required for .app recognition)
                (app / "Contents" / "Info.plist").write_text(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                    '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0"><dict>\n'
                    '  <key>CFBundleExecutable</key><string>AURA</string>\n'
                    '  <key>CFBundleIdentifier</key>'
                    '<string>com.aura.assistant</string>\n'
                    '  <key>CFBundleName</key><string>AURA</string>\n'
                    '  <key>CFBundlePackageType</key><string>APPL</string>\n'
                    '  <key>CFBundleVersion</key><string>1.0</string>\n'
                    '</dict></plist>\n'
                )

                # Optional: copy icon as .icns (skip silently if Pillow is missing)
                try:
                    import PIL.Image
                    icns = res_dir / "AppIcon.icns"
                    PIL.Image.open(ico_path).save(icns, format="ICNS")
                    # Inject icon reference into plist
                    plist = app / "Contents" / "Info.plist"
                    txt = plist.read_text()
                    plist.write_text(
                        txt.replace(
                            '</dict></plist>',
                            '  <key>CFBundleIconFile</key>'
                            '<string>AppIcon</string>\n</dict></plist>\n',
                        )
                    )
                except Exception:
                    pass  # icon is optional

            # ── Linux — .desktop file (Terminal=false, no console) ────────────
            else:
                # Export .ico → .png for better desktop integration
                png_path = ico_path.with_suffix(".png")
                if not png_path.exists() and ico_path.exists():
                    try:
                        import PIL.Image
                        PIL.Image.open(ico_path).resize(
                            (256, 256), PIL.Image.LANCZOS
                        ).save(png_path, format="PNG")
                    except Exception:
                        png_path = ico_path  # fallback to .ico

                icon_line = f"Icon={png_path}\n" if png_path.exists() else ""
                desk = desktop / "AURA.desktop"
                launch_parts = [target]
                if not frozen:
                    launch_parts.append(str(script))
                _write_desktop_entry(
                    desk,
                    "[Desktop Entry]\n"
                    "Name=AURA\n"
                    f"Exec={' '.join(_desktop_exec_quote(part) for part in launch_parts)}\n"
                    f"Path={script.parent}\n"
                    "Type=Application\n"
                    "Terminal=false\n"
                    "Categories=Utility;\n"
                    + icon_line
                )

            shortcut_path = {
                "Windows": desktop / "AURA.lnk",
                "Darwin": desktop / "AURA.app",
            }.get(_os, desktop / "AURA.desktop")
            if not shortcut_path.exists():
                raise OSError(f"Shortcut file was not created: {shortcut_path}")
            self._log.append_log(f"SYS: Desktop shortcut created: {shortcut_path}")
        except Exception as e:
            self._log.append_log(f"ERR: Shortcut failed — {e}")

    def _validate_existing_desktop_shortcut(self):
        """Repair an existing desktop shortcut whose interpreter was moved."""
        try:
            desktop = get_desktop_dir()
            system = platform.system()
            shortcut = {
                "Windows": desktop / "AURA.lnk",
                "Darwin": desktop / "AURA.app",
            }.get(system, desktop / "AURA.desktop")
            if not shortcut.exists():
                return

            if system == "Windows":
                from win32com.client import Dispatch

                target = Path(Dispatch("WScript.Shell").CreateShortCut(
                    str(shortcut)
                ).TargetPath)
            elif system == "Darwin":
                launcher = shortcut / "Contents" / "MacOS" / "AURA"
                launch_line = next(
                    line[5:] for line in launcher.read_text(encoding="utf-8").splitlines()
                    if line.startswith("exec ")
                )
                target = Path(shlex.split(launch_line)[0])
            else:
                exec_line = next(
                    line[5:] for line in shortcut.read_text(encoding="utf-8").splitlines()
                    if line.startswith("Exec=")
                )
                target = Path(shlex.split(exec_line)[0].replace("%%", "%"))

            if not target.is_file():
                self._log.append_log(
                    f"SYS: Shortcut interpreter missing ({target}); updating shortcut."
                )
                self._create_desktop_shortcut()
        except Exception as exc:
            _LOGGER.warning("Could not validate the existing AURA desktop shortcut: %s", exc)

    def _toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _position_corner_panels(self) -> None:
        cw = self.centralWidget()
        if cw is None:
            return
        if self._is_face_cover_active():
            for attr in ("_left_panel", "_right_panel"):
                panel = getattr(self, attr, None)
                if panel is not None and panel.isVisible():
                    panel.hide()
            return
        header_bottom = 0
        if hasattr(self, "_title_bar") and hasattr(self, "_header_w"):
            header_bottom = self._title_bar.height() + self._header_w.height() + 8
        lp = getattr(self, "_left_panel", None)
        if lp is not None:
            sb = getattr(self, "_stats_box", None)
            lp.adjustSize()
            lw = min(_LEFT_W, max(172, lp.sizeHint().width() or _LEFT_W))
            lh = max(126, lp.sizeHint().height() or 146)
            ly = max(header_bottom, cw.height() - lh - 10)
            lp.setGeometry(10, ly, lw, lh)
            vis = bool(sb is not None and not sb.isHidden())
            lp.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not vis)
            if vis:
                lp.show()
                lp.raise_()
        rp = getattr(self, "_right_panel", None)
        if rp is not None:
            rp.adjustSize()
            rw = _RIGHT_W
            rh = max(130, rp.sizeHint().height() or 170)
            rx = max(0, cw.width() - rw - 10)
            ry = max(header_bottom, cw.height() - rh - 10)
            rp.setGeometry(rx, ry, rw, rh)
            rp.raise_()
        MainWindow._reposition_notifications(self)

    def _reposition_notifications(self) -> None:
        """Keep live toasts and the notification panel aligned beside System Stats."""
        toasts = getattr(self, "_notification_toasts", None)
        if toasts is not None:
            toasts.reposition()
        notif_panel = getattr(self, "_notification_panel", None)
        if notif_panel is not None and notif_panel.isVisible():
            self._position_notification_panel()

    def _toggle_stats_box(self) -> None:
        if self._is_face_cover_active():
            return
        sb = getattr(self, "_stats_box", None)
        lp = getattr(self, "_left_panel", None)
        if sb is None:
            return
        show = not sb.isVisible()
        sb.setVisible(show)
        if lp is not None:
            lp.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not show)
            if show:
                lp.show()
                lp.raise_()
                self._position_corner_panels()
        MainWindow._reposition_notifications(self)
        self._sync_reactor_buttons()

    def _toggle_news_panel(self) -> None:
        cp = getattr(self, "_content_panel", None)
        if cp is None:
            return
        if cp.isVisible():
            self._content_panel_user_closed = True
            cp.hide()
        else:
            self._content_panel_user_closed = False
            if not self._content_display.toPlainText().strip():
                self._content_title_lbl.setText("NEWS BRIEFING")
                self._content_ts_lbl.setText(time.strftime("%H:%M:%S"))
                self._content_display.setPlainText(
                    "No briefing or response loaded yet.\n"
                    "Ask A.U.R.A for today's news or run a query."
                )
            self._position_content_panel()
            cp.show()
            cp.raise_()
        self._sync_reactor_buttons()

    def _toggle_news_video(self) -> None:
        existing = getattr(self, "_news_video_panel", None)
        if existing is not None and not getattr(existing, "_closed", True):
            self._news_video_user_closed = True
            self._close_news_video()
        else:
            self._news_video_user_closed = False
            self._open_news_video()
        self._sync_reactor_buttons()

    def _toggle_fx_graph_panel(self) -> None:
        existing = getattr(self, "_fx_graph_panel", None)
        if existing is not None and not getattr(existing, "_closed", True):
            self._fx_user_closed_mark()
            self._fx_manual_open = False
            self._close_fx_graph(force=True)
        else:
            self._fx_graph_user_closed = False
            self._fx_pinned = True
            self._start_fx_graph()
            self._fx_manual_open = True
        self._sync_reactor_buttons()

    def _on_reactor_button(self, key: str) -> None:
        dispatch = {
            "weather": self._toggle_weather_widget,
            "news":    self._toggle_news_panel,
            "livetv":  self._toggle_news_video,
            "room":    self._toggle_room_watch,
            "godseye": self._toggle_earth_widget,
            "usdinr":  self._toggle_fx_graph_panel,
            "stats":   self._toggle_stats_box,
            "neural":  self._toggle_hud_mode,
        }
        fn = dispatch.get(key)
        if callable(fn):
            fn()
        self._sync_reactor_buttons()

    def _sync_reactor_buttons(self) -> None:
        ring = getattr(self, "_button_ring", None)
        if ring is None:
            return
        w_vis = bool(getattr(self, "_weather_widget", None) and self._weather_widget.isVisible())
        n_vis = bool(getattr(self, "_content_panel", None) and self._content_panel.isVisible())
        tv_vis = bool(getattr(self, "_news_video_panel", None) and not getattr(self._news_video_panel, "_closed", True))
        rm_vis = bool(
            (getattr(self, "_room_box", None) and self._room_box.isVisible())
            or (getattr(self, "_room_enabled", False) and getattr(self, "_room_live", False))
        )
        ge_vis = bool(getattr(self, "_earth_box", None) and self._earth_box.isVisible())
        fx_vis = bool(getattr(self, "_fx_graph_panel", None) and not getattr(self._fx_graph_panel, "_closed", True))
        st_vis = bool(getattr(self, "_stats_box", None) and self._stats_box.isVisible())
        nm_vis = bool(getattr(self, "_neural_win", None) and self._neural_win.isVisible())
        ring.set_active_states({
            "weather": w_vis,
            "news":    n_vis,
            "livetv":  tv_vis,
            "room":    rm_vis,
            "godseye": ge_vis,
            "usdinr":  fx_vis,
            "stats":   st_vis,
            "neural":  nm_vis,
        })

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cw = self.centralWidget()
        if cw is None:
            return
        self._position_corner_panels()
        if hasattr(self, "hud"):
            self.hud._sync_button_ring_geom()
        overlay = getattr(self, "_overlay", None)
        if overlay and overlay.isVisible():
            ow, oh = 460, 390
            overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        remote_overlay = getattr(self, "_remote_overlay", None)
        if remote_overlay and remote_overlay.isVisible():
            ow, oh = RemoteKeyOverlay._OW, RemoteKeyOverlay._OH
            remote_overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        customize_overlay = getattr(self, "_customize_overlay", None)
        if customize_overlay and customize_overlay.isVisible():
            ow, oh = CustomizeOverlay._OW, CustomizeOverlay._OH
            oh = min(oh, cw.height() - 16)
            customize_overlay.setGeometry(
                (cw.width()  - ow) // 2,
                (cw.height() - oh) // 2,
                ow, oh,
            )
        # Camera preview — bottom-right corner of the center/HUD area
        cam_preview = getattr(self, "_cam_preview", None)
        if cam_preview is not None:
            pw = _CameraPreview._W
            ph = cam_preview.height() or _CameraPreview._H
            cam_preview.setGeometry(
                cw.width() - _RIGHT_W - pw - 12,
                cw.height() - ph - 28,
                pw, ph,
            )
        # [AURA-FEATURE: presence-awareness]
        presence_card = getattr(self, "_presence_card", None)
        if presence_card and presence_card.isVisible():
            self._position_presence_card()
        # [AURA-FEATURE: cinematic-opening]
        cinematic = getattr(self, "_cinematic_opening", None)
        if cinematic and cinematic.isVisible():
            cinematic.setGeometry(cw.rect())
        if hasattr(self, "_video_item"):
            self._fit_video()
        # Face-unlock screen covers the whole window
        if hasattr(self, '_face_overlay') and self._face_overlay.isVisible():
            self._face_overlay.setGeometry(cw.rect())
            self._face_overlay.raise_()
        # Room-watch box — top-right, below the header buttons
        if hasattr(self, '_room_box') and self._room_box.isVisible():
            self._position_room_box()
        if getattr(self, '_room_settings_ov', None) is not None and self._room_settings_ov.isVisible():
            self._position_room_settings()
        if hasattr(self, '_earth_box') and self._earth_box is not None and self._earth_box.isVisible():
            self._position_earth_box()
        # Clipboard panel — bottom-center
        if hasattr(self, '_clipboard_panel') and self._clipboard_panel.isVisible():
            self._position_clipboard_panel()
        # Weather widget — top-left by default, clamped inside if dragged
        if hasattr(self, '_weather_widget') and self._weather_widget.isVisible():
            self._weather_widget.reposition()
        self._reposition_notifications()
        # Quick drawer — reposition if open
        if hasattr(self, '_quick_drawer') and self._quick_drawer.isVisible():
            self._position_quick_drawer()
        # Content panel — reposition if open
        if hasattr(self, '_content_panel') and self._content_panel.isVisible():
            self._position_content_panel()
        news_video = getattr(self, "_news_video_panel", None)
        if news_video is not None and not getattr(news_video, "_closed", True) and news_video.isVisible():
            news_video.reposition()
        fx_panel = getattr(self, "_fx_graph_panel", None)
        if (fx_panel is not None and not getattr(fx_panel, "_closed", True)
                and fx_panel.isVisible() and not getattr(fx_panel, "user_moved", False)):
            placement = self._fx_graph_placement(fx_panel.size())
            if placement is not None:
                fx_panel.setGeometry(placement)
        if hasattr(self, "_cad_progress_panel") and self._cad_progress_panel.isVisible():
            self._position_cad_progress_panel()
        if hasattr(self, "_cad_question_panel") and self._cad_question_panel.isVisible():
            self._position_cad_question_panel()

    def moveEvent(self, event):
        super().moveEvent(event)
        b = getattr(self, "_earth_box", None)
        if b is not None and b.isWindow() and b.isVisible():
            b.sync_parent_geometry()
        notif_panel = getattr(self, "_notification_panel", None)
        if notif_panel is not None and notif_panel.isWindow() and notif_panel.isVisible():
            self._position_notification_panel()
        room_settings = getattr(self, "_room_settings_ov", None)
        if room_settings is not None and room_settings.isWindow() and room_settings.isVisible():
            self._position_room_settings()

    def _update_metrics(self):
        snap = _metrics.snapshot()

        # CPU
        cpu_str = f"{snap['cpu']:.0f}%"

        # RAM
        ram_str = f"{snap['mem']:.0f}%"

        # GPU
        gpu = snap["gpu"]
        gpu_str = f"{gpu:.0f}%" if gpu >= 0 else "N/A"

        # NET
        net = snap["net"]
        if net < 1.0:
            net_str = f"{net*1024:.0f}KB/s"
        else:
            net_str = f"{net:.1f}MB/s"

        self._stats_box.set_values(cpu_str, ram_str, gpu_str, net_str)


    def _build_header(self) -> QWidget:
        w = QWidget()
        w.setFixedHeight(54)
        w.setStyleSheet(f"background: {C.BG}; border-bottom: 1px solid {C.BORDER};")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(8)

        # ── title with angled HUD rules (left) ──────────────────────────────
        _disp = self._assistant_name.upper()
        title_bar = TitleBar()
        tl = QHBoxLayout(title_bar)
        tl.setContentsMargins(70, 0, 70, 0)
        self._title_lbl = QLabel(_disp)
        self._title_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _tf = QFont("Consolas", 15, QFont.Weight.Bold)
        _tf.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3)
        self._title_lbl.setFont(_tf)
        self._title_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        tl.addWidget(self._title_lbl)
        lay.addWidget(title_bar)

        # NEURAL: layout-swap header toggle is replaced by the NEURAL reactor button;
        # keep the legacy attributes (hidden) so existing callers/tests do not break.
        self._standard_mode_btn = QPushButton("STANDARD", w)
        self._neural_mode_btn = QPushButton("NEURAL", w)
        self._hud_mode_buttons = (self._standard_mode_btn, self._neural_mode_btn)
        for button in self._hud_mode_buttons:
            button.setCheckable(True)
            button.setFixedHeight(24)
            button.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.hide()
        self._standard_mode_btn.clicked.connect(lambda: self._set_hud_mode("standard"))
        self._neural_mode_btn.clicked.connect(lambda: self._set_hud_mode("neural"))

        # Subtitle / clock / date are no longer shown in the header, but the
        # labels are kept (hidden) because other code updates them.
        _sub_text = "Autonomous User Responsive Agent"
        self._sub_lbl = QLabel(_sub_text, w)
        self._sub_lbl.setFont(QFont("Courier New", 7))
        self._sub_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._sub_lbl.hide()
        self._clock_lbl = QLabel("00:00:00", w)
        self._clock_lbl.setFont(QFont("Courier New", 14, QFont.Weight.Bold))
        self._clock_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._clock_lbl.hide()
        self._date_lbl = QLabel("", w)
        self._date_lbl.setFont(QFont("Courier New", 7))
        self._date_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._date_lbl.hide()

        lay.addStretch()

        # ── microphone + stop (interrupt) buttons ───────────────────────────
        self._mute_btn = HudButton("", "mic")
        self._mute_btn.setFixedSize(58, 30)
        self._mute_btn.clicked.connect(self._toggle_mute)
        self._style_mute_btn()
        lay.addWidget(self._mute_btn)

        self._interrupt_btn = HudButton("stop", "text")
        self._interrupt_btn.setFixedSize(76, 30)
        self._interrupt_btn.setToolTip("Interrupt  [ESC]")
        self._interrupt_btn.clicked.connect(self._do_interrupt)
        lay.addWidget(self._interrupt_btn)

        self._system_controls_btn = SystemControlsIconButton()
        self._system_controls_btn.clicked.connect(lambda: self.show_system_controls())
        lay.addWidget(self._system_controls_btn)

        # ── Check Updates button (beside system-controls, before settings gear) ──
        self._update_btn = None   # may remain None if updater module unavailable
        if _HAVE_UPDATER and CheckUpdatesButton is not None:
            self._update_btn = CheckUpdatesButton()
            lay.addWidget(self._update_btn)

        # ── settings button (angular HUD styling) ───────────────────────────
        self._drawer_btn = QPushButton("⚙")
        self._drawer_btn.setFixedSize(26, 26)
        self._drawer_btn.setFont(QFont("Courier New", 11))
        self._drawer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._drawer_btn.setToolTip("Settings & Controls")
        self._drawer_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.DARK}; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 0px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; }}
            QPushButton:checked {{ color: {C.PRI}; background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        self._drawer_btn.setCheckable(True)
        self._drawer_btn.clicked.connect(self._toggle_drawer)
        lay.addWidget(self._drawer_btn)

        # ── Wire UpdaterController after the header widget exists ─────────────
        # Deferred to next event-loop tick so self is fully constructed first.
        if _HAVE_UPDATER and self._update_btn is not None and UpdaterController is not None:
            QTimer.singleShot(0, self._init_updater_controller)

        return w

    def _init_updater_controller(self) -> None:
        """Create the UpdaterController once the window is fully constructed."""
        try:
            if _HAVE_UPDATER and self._update_btn is not None and UpdaterController is not None:
                self._update_ctrl = UpdaterController(self._update_btn, self)
        except Exception as _exc:  # noqa: BLE001 — never fatal
            print(f"[Updater] Controller init failed: {_exc}")

    # HUD layout is always the radial reactor core (page 0); Neural Map opens
    # in its dedicated resizable window rather than swapping the main layout.
    def _hud_home_index(self) -> int:
        return 0

    def _save_neural_drive(self, drive: str):
        self._neural_drive = str(drive or self._neural_drive)
        try:
            data = _read_full_config()
            data["neural_drive"] = self._neural_drive
            API_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
        except Exception as exc:
            print(f"[Neural] Drive preference could not be saved: {exc}")

    def _refresh_hud_mode_buttons(self):
        active = self._hud_mode
        for button, mode in ((self._standard_mode_btn, "standard"),
                             (self._neural_mode_btn, "neural")):
            on = mode == active
            button.setChecked(on)
            button.setStyleSheet(
                f"QPushButton {{ background: {C.PRI_GHO if on else C.PANEL2}; "
                f"color: {C.PRI if on else C.TEXT_DIM}; border: 1px solid "
                f"{C.PRI if on else C.BORDER}; border-radius: 0px; padding: 2px 5px; }}"
                f"QPushButton:hover {{ color: {C.TEXT}; border-color: {C.PRI}; }}"
            )

    def _set_hud_mode(self, mode: str, persist: bool = True):
        # NEURAL: route external/internal "neural" calls to the Neural Map window
        # instead of replacing the central HUD layout.
        self._hud_mode = "neural" if mode == "neural" else "standard"
        self._refresh_hud_mode_buttons()
        current = self._hud_cam_stack.currentIndex() if hasattr(self, "_hud_cam_stack") else -1
        if current in (0, 3) or current < 0:
            self._hud_cam_stack.setCurrentIndex(0)
        nwin = getattr(self, "_neural_win", None)
        if hasattr(self, "_neural_view"):
            self._neural_view.set_active(self._hud_mode == "neural")
        if nwin is not None:
            if self._hud_mode == "neural":
                if not (getattr(self, "_background_mode", False) and not self.isVisible()):
                    nwin.present()
            elif nwin.isVisible():
                nwin.hide()
        if persist:
            try:
                data = _read_full_config()
                data["hud_mode"] = self._hud_mode
                data["neural_drive"] = getattr(self, "_neural_drive", "")
                API_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
            except Exception as exc:
                print(f"[Neural] Mode preference could not be saved: {exc}")
        self._sync_reactor_buttons()

    def _ensure_maximised(self):
        """The neural map needs the whole screen: keep the window maximised."""
        if self.isMinimized() or self.isFullScreen() or self.isMaximized():
            return
        if self.isVisible():
            self.showMaximized()
        else:
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

    def _toggle_hud_mode(self):
        nwin = getattr(self, "_neural_win", None)
        currently_open = bool(nwin is not None and nwin.isVisible()) or (self._hud_mode == "neural" and nwin is None)
        self._set_hud_mode("standard" if currently_open else "neural")



    def show_system_controls(self, page: str = "main") -> None:
        self._system_panel_sig.emit(f"open:{page or 'main'}")

    def close_system_controls(self) -> None:
        self._system_panel_sig.emit("close")

    def _run_system_panel_command(self, command: str) -> None:
        if command == "close":
            if self._system_panel is not None:
                self._system_panel.close()
            return
        if not self._system_controls_config["system_controls_enabled"]:
            self.write_log("SYS: System Controls are disabled in configuration.")
            return
        page = command.partition(":")[2] or "main"
        if self._system_panel is None:
            from dashboard.system_panel import SystemControlsPanel

            _motion_window(SystemControlsPanel, close_anim=False, rise=10)
            self._system_panel = SystemControlsPanel(
                self.system_controls_manager,
                current_palette(),
                self._system_controls_config["system_controls_refresh_seconds"],
                self,
            )
        self._system_panel._show_page(page)
        anchor = self._system_controls_btn.mapToGlobal(
            QPoint(0, self._system_controls_btn.height())
        )
        self._system_panel.show_at(anchor)

    def _on_system_state_changed(self, control_id: str, state) -> None:
        if self._system_panel is not None:
            self._system_panel.update_control_state(control_id, state)

    def _tick_clock(self):
        self._clock_lbl.setText(time.strftime("%H:%M:%S"))
        date_str = time.strftime("%a %d %b %Y")
        if self._date_lbl.text() != date_str:
            self._date_lbl.setText(date_str)

    def _build_left_panel(self) -> QWidget:
        w = QWidget()
        w.setObjectName("LeftStatsContainer")
        w.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        w.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._stats_box = StatsBox()
        lay.addWidget(self._stats_box, 0,
                      Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)

        return w

    def _build_right_panel(self) -> QWidget:
        w = _MoPanel()
        w._hud_frame = True
        w.setObjectName("CommandPod")
        w.setFixedWidth(_RIGHT_W)
        w.setStyleSheet("QWidget#CommandPod { background: transparent; border: none; }")
        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 8)
        lay.setSpacing(4)

        def _sec(txt):
            l = QLabel(f"▸ {txt}")
            l.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
            l.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            l.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
            return l

        # ACTIVITY LOG box removed from the UI. self._log is still created
        # (but never added to a layout, so it stays invisible) because many
        # call sites elsewhere use self._log.append_log(...) / self._log.* —
        # keeping the instance alive means none of that code needs to change.
        self._log = LogWidget()

        lay.addWidget(_sec("FILE UPLOAD // COMMAND"))
        self._drop_zone = FileDropZone()
        self._drop_zone.file_selected.connect(self._on_file_selected)
        lay.addWidget(self._drop_zone)

        self._file_hint = QLabel("")
        self._file_hint.setFont(QFont("Courier New", 7))
        self._file_hint.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._file_hint.setWordWrap(True)
        self._file_hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        lay.addWidget(self._file_hint)

        lay.addLayout(self._build_input_row())

        return w

    def _build_quick_drawer(self) -> QWidget:
        """Floating overlay panel shown when the ⚙ header button is toggled."""
        _BTN_STYLE_PRI = f"""
            QPushButton {{
                background: #1f0e00; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 0px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """
        _BTN_STYLE_DIM = f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 0px;
                text-align: left; padding: 0 8px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}
        """

        w = _MoPanel(self.centralWidget())
        w._hud_frame = True
        w.setObjectName("QuickDrawer")
        w.setStyleSheet("QWidget#QuickDrawer { background: transparent; border: none; }")
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(5)

        # ── Title bar (draggable, with its own close button) ────────────────
        hdr_w = QWidget()
        hdr_w.setStyleSheet(f"border-bottom: 1px solid {C.BORDER};")
        hdr_row = QHBoxLayout(hdr_w)
        hdr_row.setContentsMargins(0, 0, 0, 5)
        hdr_row.setSpacing(4)

        hdr = QLabel("◈ CONTROLS")
        hdr.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent; border: none;")
        hdr_row.addWidget(hdr)
        hdr_row.addStretch()

        close_btn = QPushButton("✕")
        _style_angular_close_btn(close_btn, "Close Controls")
        close_btn.clicked.connect(self._close_drawer)
        hdr_row.addWidget(close_btn)
        lay.addWidget(hdr_w)

        # Let the title bar be dragged to reposition the dialog freely.
        def _hdr_mouse_press(ev):
            if ev.button() == Qt.MouseButton.LeftButton:
                w._drag_pos = ev.globalPosition().toPoint() - w.pos()
                ev.accept()

        def _hdr_mouse_move(ev):
            if ev.buttons() & Qt.MouseButton.LeftButton and hasattr(w, "_drag_pos"):
                w.move(ev.globalPosition().toPoint() - w._drag_pos)
                ev.accept()

        hdr_w.mousePressEvent = _hdr_mouse_press
        hdr_w.mouseMoveEvent = _hdr_mouse_move

        remote_btn = QPushButton("◉  REMOTE CONTROL")
        remote_btn.setFixedHeight(30)
        remote_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        remote_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        remote_btn.setStyleSheet(_BTN_STYLE_PRI)
        remote_btn.clicked.connect(self._open_remote)
        lay.addWidget(remote_btn)

        fs_btn = QPushButton("⛶  FULLSCREEN  [F11]")
        fs_btn.setFixedHeight(26)
        fs_btn.setFont(QFont("Courier New", 7))
        fs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        fs_btn.setStyleSheet(_BTN_STYLE_DIM)
        fs_btn.clicked.connect(self._toggle_fullscreen)
        lay.addWidget(fs_btn)

        if EarthWidget is not None:
            earth_btn = QPushButton("◉  GOD'S EYE  [F10]")
            earth_btn.setFixedHeight(26)
            earth_btn.setFont(QFont("Courier New", 7))
            earth_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            earth_btn.setStyleSheet(_BTN_STYLE_DIM)
            earth_btn.clicked.connect(self._toggle_earth_widget)
            lay.addWidget(earth_btn)

        sc_btn = QPushButton("⊞  CREATE DESKTOP SHORTCUT")
        sc_btn.setFixedHeight(26)
        sc_btn.setFont(QFont("Courier New", 7))
        sc_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        sc_btn.setStyleSheet(_BTN_STYLE_DIM)
        sc_btn.clicked.connect(self._create_desktop_shortcut)
        lay.addWidget(sc_btn)

        self._autostart_btn = QPushButton("◉  AUTO-START: OFF")
        self._autostart_btn.setFixedHeight(26)
        self._autostart_btn.setFont(QFont("Courier New", 7))
        self._autostart_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autostart_btn.clicked.connect(self._toggle_autostart)
        lay.addWidget(self._autostart_btn)

        cust_btn = QPushButton("⚙  CUSTOMISE ASSISTANT")
        cust_btn.setFixedHeight(26)
        cust_btn.setFont(QFont("Courier New", 7))
        cust_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cust_btn.setStyleSheet(_BTN_STYLE_DIM)
        cust_btn.clicked.connect(self._open_customize)
        lay.addWidget(cust_btn)

        init_btn = QPushButton("⚡  INITIALISE ASSISTANT / API KEY")
        init_btn.setFixedHeight(26)
        init_btn.setFont(QFont("Courier New", 7))
        init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        init_btn.setStyleSheet(_BTN_STYLE_DIM)
        init_btn.clicked.connect(lambda: (self._close_drawer(), self._show_setup()))
        lay.addWidget(init_btn)

        self._brief_btn = QPushButton()
        self._brief_btn.setFixedHeight(26)
        self._brief_btn.setFont(QFont("Courier New", 7))
        self._brief_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._brief_btn.clicked.connect(self._toggle_brief)
        lay.addWidget(self._brief_btn)

        # Face unlock buttons — hidden until a suitable camera is detected.
        self._face_btn = QPushButton()
        self._face_btn.setFixedHeight(26)
        self._face_btn.setFont(QFont("Courier New", 7))
        self._face_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._face_btn.clicked.connect(self._toggle_face_unlock)
        self._face_btn.hide()
        lay.addWidget(self._face_btn)

        self._face_re_btn = QPushButton("⟳  RE-ENROLL MY FACE")
        self._face_re_btn.setFixedHeight(26)
        self._face_re_btn.setFont(QFont("Courier New", 7))
        self._face_re_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._face_re_btn.setStyleSheet(_BTN_STYLE_DIM)
        self._face_re_btn.clicked.connect(self._reenroll_face)
        self._face_re_btn.hide()
        lay.addWidget(self._face_re_btn)

        self._ptt_btn = QPushButton()
        self._ptt_btn.setFixedHeight(26)
        self._ptt_btn.setFont(QFont("Courier New", 7))
        self._ptt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ptt_btn.clicked.connect(self._toggle_ptt)
        lay.addWidget(self._ptt_btn)

        self._refresh_talk_btns()

        audio_btn = QPushButton("🎧  AUDIO DEVICES")
        audio_btn.setFixedHeight(26)
        audio_btn.setFont(QFont("Courier New", 7))
        audio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        audio_btn.setStyleSheet(_BTN_STYLE_DIM)
        audio_btn.clicked.connect(self._open_audio_devices)
        lay.addWidget(audio_btn)

        mem_btn = QPushButton("🧠  MEMORY")
        mem_btn.setFixedHeight(26)
        mem_btn.setFont(QFont("Courier New", 7))
        mem_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        mem_btn.setStyleSheet(_BTN_STYLE_DIM)
        mem_btn.clicked.connect(self._open_memory_panel)
        lay.addWidget(mem_btn)

        cal_btn = QPushButton("📅  CALENDAR")
        cal_btn.setFixedHeight(26)
        cal_btn.setFont(QFont("Courier New", 7))
        cal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cal_btn.setStyleSheet(_BTN_STYLE_DIM)
        cal_btn.clicked.connect(self._open_calendar_settings)
        lay.addWidget(cal_btn)

        self._learning_btn = QPushButton()
        self._learning_btn.setFixedHeight(26)
        self._learning_btn.setFont(QFont("Courier New", 7))
        self._learning_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._learning_btn.clicked.connect(self._toggle_learning_mode)
        lay.addWidget(self._learning_btn)

        matrix_btn = QPushButton("◈  KNOWLEDGE MATRIX")
        matrix_btn.setFixedHeight(26)
        matrix_btn.setFont(QFont("Courier New", 7))
        matrix_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        matrix_btn.setStyleSheet(_BTN_STYLE_DIM)
        matrix_btn.setToolTip("View and review learned skills, preferences, and experiences [Ctrl+Shift+L]")
        matrix_btn.clicked.connect(self._show_learning_dialog)
        lay.addWidget(matrix_btn)

        plugin_btn = QPushButton("🧩  PLUGINS")
        plugin_btn.setFixedHeight(26)
        plugin_btn.setFont(QFont("Courier New", 7))
        plugin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        plugin_btn.setStyleSheet(_BTN_STYLE_DIM)
        plugin_btn.clicked.connect(self._open_plugin_manager)
        lay.addWidget(plugin_btn)

        settings_btn = QPushButton("⚙  PLUGIN SETTINGS")
        settings_btn.setFixedHeight(26)
        settings_btn.setFont(QFont("Courier New", 7))
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.setStyleSheet(_BTN_STYLE_DIM)
        settings_btn.clicked.connect(self._open_plugin_settings)
        lay.addWidget(settings_btn)

        w.adjustSize()
        return w

    def _toggle_drawer(self, checked: bool):
        if checked:
            self._position_quick_drawer()
            self._quick_drawer.show()
            self._quick_drawer.raise_()
        else:
            self._quick_drawer.hide()

    def _close_drawer(self):
        """Close the settings dialog via its own ✕ button."""
        self._quick_drawer.hide()
        self._drawer_btn.setChecked(False)

    def _position_quick_drawer(self):
        if not hasattr(self, '_quick_drawer'):
            return
        cw = self.centralWidget()
        _W = 220
        self._quick_drawer.setFixedWidth(_W)
        self._quick_drawer.adjustSize()
        h = self._quick_drawer.sizeHint().height()
        x = (cw.width() - _W) // 2
        y = (cw.height() - h) // 2
        self._quick_drawer.setGeometry(x, y, _W, h)

    def _position_content_panel(self):
        """Position the News/Briefing panel in the upper HUD arc clear of the
        central reactor core and button ring (while respecting user drag/resize)."""
        w = getattr(self, "_content_panel", None)
        cw = self.centralWidget()
        if w is None or cw is None:
            return
        header_top = 8
        if hasattr(self, "_title_bar") and hasattr(self, "_header_w"):
            header_top = self._title_bar.height() + self._header_w.height() + 8
        if getattr(w, "user_moved", False) or getattr(w, "_user_resized", False):
            pw = max(w.minimumWidth(), min(w.width(), max(280, cw.width() - 20)))
            ph = max(w.minimumHeight(), min(w.height(), max(140, cw.height() - header_top - 12)))
            nx = max(8, min(w.x(), max(8, cw.width() - pw - 8)))
            ny = max(header_top, min(w.y(), max(header_top, cw.height() - ph - 8)))
            w.setGeometry(nx, ny, pw, ph)
            return

        cs = self._center_split
        hud = getattr(self, "hud", None)
        # Keep horizontally clear of Weather (left) and Room Watch / OSIRIS (right)
        left_lim = 262
        right_lim = max(left_lim + 300, cw.width() - 296)
        avail_w = max(300, right_lim - left_lim - 16)
        pw = min(480, avail_w)
        x = max(8, left_lim + (right_lim - left_lim - pw) // 2)

        ring_top = cs.height() // 3
        if hud is not None:
            _cx, cy, R = hud.reactor_geometry()
            hud_y0 = hud.mapTo(cw, QPoint(0, 0)).y()
            pod_r = max(21.0, min(31.0, R * 0.145))
            ring_top = hud_y0 + cy - R * REACTOR_BUTTON_RING_SCALE - pod_r - 12

        top_room = int(ring_top - header_top)
        if top_room >= 124:
            ph = min(220, top_room)
            y = header_top
        else:
            # Tight viewport fallback: dock upper-left/center cleanly without covering reactor hub
            ph = min(200, max(136, int(cw.height() * 0.25)))
            y = header_top
        w.setGeometry(x, y, pw, ph)

    def _position_cad_progress_panel(self):
        panel = getattr(self, "_cad_progress_panel", None)
        if panel is None:
            return
        cs = self._center_split
        origin = cs.mapTo(self.centralWidget(), cs.rect().topLeft())
        width = min(390, max(260, cs.width() - 24))
        panel.setGeometry(
            origin.x() + (cs.width() - width) // 2,
            origin.y() + 14,
            width,
            94,
        )

    def _position_cad_question_panel(self):
        panel = getattr(self, "_cad_question_panel", None)
        if panel is None:
            return
        cs = self._center_split
        origin = cs.mapTo(self.centralWidget(), cs.rect().topLeft())
        width = min(460, max(300, cs.width() - 32))
        panel.setFixedWidth(width)
        panel.adjustSize()
        height = min(max(panel.sizeHint().height(), 150), max(180, cs.height() - 24))
        panel.setGeometry(
            origin.x() + (cs.width() - width) // 2,
            origin.y() + max(12, (cs.height() - height) // 2),
            width,
            height,
        )

    def _build_input_row(self) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(5)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Type a command or question…")
        self._input.setFont(QFont("Courier New", 9))
        self._input.setFixedHeight(30)
        self._input.setStyleSheet(f"""
            QLineEdit {{
                background: {C.PANEL2}; color: {C.WHITE};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 3px 7px;
            }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        self._input.returnPressed.connect(self._send)
        row.addWidget(self._input)

        send = QPushButton("▸")
        send.setFixedSize(30, 30)
        send.setFont(QFont("Courier New", 11, QFont.Weight.Bold))
        send.setCursor(Qt.CursorShape.PointingHandCursor)
        send.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 0px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        send.clicked.connect(self._send)
        row.addWidget(send)
        return row

    def _build_cad_progress_panel(self) -> QFrame:
        panel = QFrame(self.centralWidget())
        panel.setObjectName("CadBuildProgress")
        panel.setStyleSheet(f"""
            QFrame#CadBuildProgress {{
                background: {C.DARK};
                border: 1px solid {C.PRI_DIM};
                border-radius: 0px;
            }}
            QLabel {{ background: transparent; border: none; }}
            QProgressBar {{
                background: {C.PANEL};
                border: 1px solid {C.BORDER};
                border-radius: 0px;
            }}
            QProgressBar::chunk {{
                background: {C.PRI};
                border-radius: 0px;
            }}
        """)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(11, 7, 11, 7)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self._cad_progress_title = QLabel("CAD BUILD")
        self._cad_progress_title.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._cad_progress_title.setStyleSheet(f"color: {C.PRI};")
        header.addWidget(self._cad_progress_title)
        header.addStretch()
        self._cad_progress_percent = QLabel("EST. 0%")
        self._cad_progress_percent.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._cad_progress_percent.setStyleSheet(f"color: {C.TEXT};")
        header.addWidget(self._cad_progress_percent)
        self._cad_progress_cancel_btn = QPushButton("CANCEL")
        self._cad_progress_cancel_btn.setFixedSize(54, 18)
        self._cad_progress_cancel_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        self._cad_progress_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cad_progress_cancel_btn.setStyleSheet(f"""
            QPushButton {{
                color: {C.TEXT_DIM}; background: transparent;
                border: 1px solid {C.BORDER}; border-radius: 0px;
            }}
            QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}
            QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}
        """)
        self._cad_progress_cancel_btn.clicked.connect(self._cad_cancel_sig.emit)
        header.addWidget(self._cad_progress_cancel_btn)
        layout.addLayout(header)

        self._cad_progress_status = QLabel("Preparing your model…")
        self._cad_progress_status.setFont(QFont("Courier New", 8))
        self._cad_progress_status.setStyleSheet(f"color: {C.TEXT_MED};")
        self._cad_progress_status.setWordWrap(True)
        layout.addWidget(self._cad_progress_status)

        self._cad_progress_bar = QProgressBar()
        self._cad_progress_bar.setRange(0, 100)
        self._cad_progress_bar.setTextVisible(False)
        self._cad_progress_bar.setFixedHeight(8)
        layout.addWidget(self._cad_progress_bar)

        note = QLabel("Estimated by completed stages; geometry time varies.")
        note.setFont(QFont("Courier New", 7))
        note.setStyleSheet(f"color: {C.TEXT_DIM};")
        layout.addWidget(note)
        panel.hide()
        return panel

    def _build_cad_question_panel(self) -> QFrame:
        panel = QFrame(self.centralWidget())
        panel.setObjectName("CadQuestionPanel")
        panel.setStyleSheet(f"""
            QFrame#CadQuestionPanel {{
                background: {C.DARK};
                border: 1px solid {C.PRI_DIM};
                border-radius: 0px;
            }}
            QLabel {{ background: transparent; border: none; }}
        """)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(15, 11, 15, 12)
        layout.setSpacing(9)

        header = QHBoxLayout()
        self._cad_question_title = QLabel("CAD DESIGN · QUICK QUESTION")
        self._cad_question_title.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        self._cad_question_title.setStyleSheet(f"color: {C.PRI};")
        header.addWidget(self._cad_question_title)
        header.addStretch()
        close = QPushButton("✕")
        _style_angular_close_btn(close, "Dismiss question")
        close.clicked.connect(self._hide_cad_question)
        header.addWidget(close)
        layout.addLayout(header)

        self._cad_question_text = QLabel("")
        self._cad_question_text.setWordWrap(True)
        self._cad_question_text.setFont(QFont("Consolas", 10))
        self._cad_question_text.setStyleSheet(f"color: {C.WHITE};")
        layout.addWidget(self._cad_question_text)

        self._cad_question_options_lay = QVBoxLayout()
        self._cad_question_options_lay.setContentsMargins(0, 0, 0, 0)
        self._cad_question_options_lay.setSpacing(5)
        layout.addLayout(self._cad_question_options_lay)

        self._cad_question_hint = QLabel("")
        self._cad_question_hint.setWordWrap(True)
        self._cad_question_hint.setFont(QFont("Courier New", 7))
        self._cad_question_hint.setStyleSheet(f"color: {C.TEXT_DIM};")
        layout.addWidget(self._cad_question_hint)
        panel.hide()
        return panel

    def _build_content_panel(self) -> QWidget:
        """
        Floating overlay panel — shows search results, news, briefings and
        document reviews. Styled and behaves like the SETTINGS drawer: a
        rounded floating box with a draggable header and a small ✕ button
        in the top-right corner, positioned over the bottom of the HUD area.
        Hidden by default; appears when show_content() is called.
        """
        w = _MoPanel(self.centralWidget())
        w._hud_frame = True
        w.user_moved = False
        w._user_resized = False
        w.setMinimumSize(280, 124)
        w.setObjectName("ContentPanel")
        w.setStyleSheet("QWidget#ContentPanel { background: transparent; border: none; }")
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 8, 10, 10)
        lay.setSpacing(5)

        # ── header row (draggable, with its own close button) ───────────────
        hdr_w = QWidget()
        hdr_w.setStyleSheet(f"border-bottom: 1px solid {C.BORDER};")
        hdr = QHBoxLayout(hdr_w)
        hdr.setContentsMargins(0, 0, 0, 5)
        hdr.setSpacing(6)

        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        hdr.addWidget(dot)

        self._content_title_lbl = QLabel("BRIEFING")
        self._content_title_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._content_title_lbl.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px; border: none;"
        )
        hdr.addWidget(self._content_title_lbl)
        hdr.addStretch()

        self._content_ts_lbl = QLabel("")
        self._content_ts_lbl.setFont(QFont("Courier New", 7))
        self._content_ts_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        hdr.addWidget(self._content_ts_lbl)

        dismiss = QPushButton("✕")
        _style_angular_close_btn(dismiss, "Close panel")
        def _dismiss_content_panel():
            self._content_panel_user_closed = True
            w.hide()
        dismiss.clicked.connect(_dismiss_content_panel)
        hdr.addWidget(dismiss)
        lay.addWidget(hdr_w)

        # Let the header be dragged to reposition the panel freely, just
        # like the SETTINGS drawer's title bar.
        def _hdr_mouse_press(ev):
            if ev.button() == Qt.MouseButton.LeftButton:
                w._drag_pos = ev.globalPosition().toPoint() - w.pos()
                ev.accept()

        def _hdr_mouse_move(ev):
            if ev.buttons() & Qt.MouseButton.LeftButton and hasattr(w, "_drag_pos"):
                cw = self.centralWidget()
                pos = ev.globalPosition().toPoint() - w._drag_pos
                if cw is not None:
                    top_lim = (self._title_bar.height() + self._header_w.height() + 4) if hasattr(self, "_header_w") else 4
                    pos = QPoint(
                        max(4, min(pos.x(), max(4, cw.width() - w.width() - 4))),
                        max(top_lim, min(pos.y(), max(top_lim, cw.height() - w.height() - 4))),
                    )
                w.user_moved = True
                w.move(pos)
                ev.accept()

        hdr_w.mousePressEvent = _hdr_mouse_press
        hdr_w.mouseMoveEvent = _hdr_mouse_move

        # ── separator ─────────────────────────────────────────────────────────
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};"); lay.addWidget(sep)

        # ── text display ──────────────────────────────────────────────────────
        self._content_display = QTextEdit()
        self._content_display.setReadOnly(True)
        self._content_display.setFont(QFont("Courier New", 8))
        self._content_display.setMinimumHeight(60)
        self._content_display.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._content_display.setStyleSheet(f"""
            QTextEdit {{
                background: {C.DARK};
                color: {C.TEXT};
                border: 1px solid {C.BORDER};
                border-radius: 0px;
                padding: 6px 8px;
                selection-background-color: {C.PRI_GHO};
            }}
            QScrollBar:vertical {{
                background: {C.BG}; width: 6px; border: none;
            }}
            QScrollBar::handle:vertical {{
                background: {C.BORDER_B}; border-radius: 0px; min-height: 16px;
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0; border: none;
            }}
        """)
        lay.addWidget(self._content_display)

        # [AURA-FEATURE: advanced-vision] Action bar for vision results
        self._vision_actions_bar = QWidget()
        self._vision_actions_bar.setStyleSheet("background: transparent;")
        v_bar = QHBoxLayout(self._vision_actions_bar)
        v_bar.setContentsMargins(0, 4, 0, 0)
        v_bar.setSpacing(6)
        _btn_css = (
            f"QPushButton {{ background: transparent; color: {C.PRI}; "
            f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 3px 8px; }}"
            f"QPushButton:hover {{ border-color: {C.PRI}; background: {C.PRI_GHO}; }}"
        )
        _copy_btn = QPushButton("COPY")
        _copy_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        _copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        _copy_btn.setStyleSheet(_btn_css)
        _copy_btn.clicked.connect(self._copy_vision_text)
        v_bar.addWidget(_copy_btn)

        _note_btn = QPushButton("SAVE AS NOTE")
        _note_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        _note_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        _note_btn.setStyleSheet(_btn_css)
        _note_btn.clicked.connect(self._save_vision_note)
        v_bar.addWidget(_note_btn)

        _follow_btn = QPushButton("ASK FOLLOW-UP")
        _follow_btn.setFont(QFont("Courier New", 7, QFont.Weight.Bold))
        _follow_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        _follow_btn.setStyleSheet(_btn_css)
        _follow_btn.clicked.connect(self._followup_vision)
        v_bar.addWidget(_follow_btn)
        v_bar.addStretch()
        self._vision_actions_bar.hide()
        lay.addWidget(self._vision_actions_bar)

        _cp_grip = QSizeGrip(w)
        _cp_grip.setFixedSize(12, 12)
        _cp_grip.setStyleSheet("background: transparent;")
        _orig_cp_resize = w.resizeEvent

        def _cp_resize(ev):
            _orig_cp_resize(ev)
            _cp_grip.move(max(0, w.width() - 14), max(0, w.height() - 14))
            _cp_grip.raise_()

        w.resizeEvent = _cp_resize
        _cp_grip.move(max(0, w.width() - 14), max(0, w.height() - 14))
        _cp_grip.raise_()
        return w

    def _show_cad_progress(
        self, job_id: str, percent: int, message: str, active: bool
    ) -> None:
        if not active:
            if self._cad_progress_job == job_id:
                self._cad_progress_timer.stop()
                self._cad_progress_panel.hide()
                self._cad_progress_job = ""
            return
        if self._cad_progress_job != job_id:
            self._cad_progress_job = job_id
            self._cad_progress_bar.setValue(0)
            self._cad_progress_cancel_btn.setEnabled(True)
        value = max(0, min(100, int(percent)))
        self._cad_progress_stage = str(message or "Working on your model…")
        self._cad_progress_title.setText("CAD BUILD")
        self._cad_progress_status.setText(self._cad_progress_stage)
        self._cad_progress_bar.setValue(value)
        self._cad_progress_percent.setText(f"EST. {value}%")
        self._position_cad_progress_panel()
        self._cad_progress_panel.show()
        self._cad_progress_panel.raise_()
        if value >= 100:
            self._cad_progress_timer.stop()
            QTimer.singleShot(
                2500,
                lambda expected=job_id: self._hide_completed_cad_progress(expected),
            )
        else:
            self._cad_progress_timer.start()

    def _show_cad_question(self, title: str, question: str, options) -> None:
        self._cad_question_title.setText(str(title or "CAD DESIGN").upper()[:48])
        self._cad_question_text.setText(str(question or "What would you like?"))
        while self._cad_question_options_lay.count():
            item = self._cad_question_options_lay.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        choices = [str(option).strip() for option in (options or []) if str(option).strip()]
        for index, option in enumerate(choices):
            button = QPushButton(f"{index + 1}.  {option}")
            button.setMinimumHeight(30)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFont(QFont("Consolas", 9))
            button.setStyleSheet(f"""
                QPushButton {{
                    color: {C.TEXT}; background: {C.PANEL};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                    padding: 5px 9px; text-align: left;
                }}
                QPushButton:hover {{
                    color: {C.WHITE}; border-color: {C.PRI};
                    background: {C.PRI_GHO};
                }}
            """)
            button.clicked.connect(
                lambda _checked=False, value=option: self._select_cad_question_option(value)
            )
            self._cad_question_options_lay.addWidget(button)

        if choices:
            ordinals = ("first", "second", "third", "fourth", "fifth")
            spoken = ", ".join(
                f"{ordinals[index]} option"
                for index in range(min(len(choices), len(ordinals)))
            )
            self._cad_question_hint.setText(f"Tap a choice, or tell AURA: {spoken}.")
        else:
            self._cad_question_hint.setText("Answer by speaking or typing to AURA.")
        self._position_cad_question_panel()
        self._cad_question_panel.show()
        self._cad_question_panel.raise_()

    def _select_cad_question_option(self, answer: str) -> None:
        self._cad_question_panel.hide()
        self._log_sig.emit(f"You: {answer}")
        callback = self.on_text_command
        if callable(callback):
            threading.Thread(
                target=callback,
                args=(answer,),
                name="aura-cad-question-answer",
                daemon=True,
            ).start()
        else:
            self._log_sig.emit("ERR: CAD question answer could not be submitted.")

    def _hide_cad_question(self) -> None:
        self._cad_question_panel.hide()

    def _cad_progress_heartbeat(self) -> None:
        if self._cad_progress_panel.isVisible() and self._cad_progress_stage:
            self._cad_progress_status.setText(
                f"Still working — {self._cad_progress_stage}"
            )
            self._cad_progress_timer.start()

    def _hide_completed_cad_progress(self, expected_job: str) -> None:
        if self._cad_progress_job == expected_job and self._cad_progress_bar.value() >= 100:
            self._cad_progress_panel.hide()
            self._cad_progress_job = ""

    def _cancel_cad_progress_job(self) -> None:
        callback = self.on_cad_cancel
        if not callable(callback):
            self._cad_progress_status.setText("Cancellation is unavailable.")
            return
        self._cad_progress_cancel_btn.setEnabled(False)
        self._cad_progress_status.setText("Cancellation requested…")
        try:
            callback()
        except Exception:
            _LOGGER.exception("Could not cancel the active CAD job")
            self._cad_progress_cancel_btn.setEnabled(True)
            self._cad_progress_status.setText("Could not cancel; the job is still running.")

    def _show_content(self, title: str, text: str):
        """Slot — runs on Qt main thread. Updates and shows the content panel."""
        import time as _time
        if hasattr(self, "_vision_actions_bar") and not title.upper().startswith("VISION"):
            self._vision_actions_bar.hide()
        self._content_title_lbl.setText(title.upper()[:48])
        self._content_ts_lbl.setText(_time.strftime("%H:%M:%S"))
        self._content_display.setPlainText(text)
        self._content_display.moveCursor(
            self._content_display.textCursor().MoveOperation.Start
        )
        self._position_content_panel()
        self._content_panel_user_closed = False
        first_open = not self._content_panel.isVisible()
        self._content_panel.show()
        self._content_panel.raise_()
        if first_open:
            self._open_seq.hold()       # briefing text goes first; the rest follow
        if self._is_news_briefing(title):
            self._start_news_video()
            if self._is_morning_news_briefing(title):
                self._start_fx_graph()
            else:
                print(f"[FX] graph not shown, title not recognised: {title!r}")
                self._close_fx_graph()
        else:
            self._close_fx_graph()

    # [AURA-FEATURE: advanced-vision]
    def _build_vision_pill(self) -> QWidget:
        pill = QWidget(self.centralWidget())
        pill.setObjectName("VisionLivePill")
        pill.setStyleSheet(f"""
            QWidget#VisionLivePill {{
                background: rgba(12, 6, 0, 238);
                border: 1px solid {C.PRI};
                border-radius: 0px;
            }}
        """)
        lay = QHBoxLayout(pill)
        lay.setContentsMargins(12, 4, 8, 4)
        lay.setSpacing(8)
        self._vision_pill_lbl = QLabel("● CAMERA LIVE")
        self._vision_pill_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._vision_pill_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; border: none;")
        lay.addWidget(self._vision_pill_lbl)

        self._vision_pause_btn = QPushButton("PAUSE")
        self._vision_pause_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._vision_pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._vision_pause_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(255, 190, 60, 28);
                color: #e6b74f;
                border: 1px solid #e6b74f;
                border-radius: 0px;
                padding: 2px 8px;
            }}
            QPushButton:hover {{ background: rgba(255, 190, 60, 80); color: #ffffff; }}
        """)
        self._vision_pause_btn.clicked.connect(self._toggle_vision_pause_clicked)
        self._vision_pause_btn.hide()
        lay.addWidget(self._vision_pause_btn)

        stop_btn = QPushButton("✕ STOP")
        stop_btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        stop_btn.setStyleSheet(f"""
            QPushButton {{
                background: rgba(255, 80, 30, 38);
                color: #ff6b35;
                border: 1px solid #ff6b35;
                border-radius: 0px;
                padding: 2px 8px;
            }}
            QPushButton:hover {{ background: rgba(255, 80, 30, 90); color: #ffffff; }}
        """)
        stop_btn.clicked.connect(self._stop_vision_clicked)
        lay.addWidget(stop_btn)
        pill.hide()
        return pill

    def _toggle_vision_pause_clicked(self) -> None:
        try:
            from core.vision.session_manager import get_vision_session_manager
            mgr = get_vision_session_manager()
            sess = mgr.active_session()
            if sess is not None and sess.is_paused:
                mgr.resume_active()
                self._vision_pause_btn.setText("PAUSE")
            elif sess is not None:
                mgr.pause_active()
                self._vision_pause_btn.setText("RESUME")
        except Exception:
            pass

    def _on_vision_session_update(self, snapshot: object) -> None:
        if not isinstance(snapshot, dict):
            return
        status = str(snapshot.get("status") or "idle")
        step = int(snapshot.get("step_count") or 0)
        max_steps = int(snapshot.get("max_steps") or 0)
        action = str(snapshot.get("current_action") or "").strip()
        if status in {"completed", "unverified", "cancelled", "failed", "idle"}:
            self._vision_pause_btn.hide()
            self._vision_pause_btn.setText("PAUSE")
            self._on_vision_indicator("", False)
            return
        self._vision_pause_btn.show()
        self._vision_pause_btn.setText("RESUME" if snapshot.get("paused") else "PAUSE")
        tag = "PAUSED" if snapshot.get("paused") else status.upper().replace("_", " ")
        detail = f"VISION {tag}"
        if max_steps > 0:
            detail += f" {step}/{max_steps}"
        if action:
            detail += f" · {action[:34]}"
        self._vision_pill_base = detail
        self._vision_pill_lbl.setText(f"● {detail}")
        self._vision_pill.adjustSize()
        cw = self.centralWidget()
        x = max(12, (cw.width() - self._vision_pill.width()) // 2)
        self._vision_pill.move(x, 66)
        self._vision_pill.show()
        self._vision_pill.raise_()
        if not self._vision_pulse_timer.isActive():
            self._vision_pulse_timer.start()

    def _pulse_vision_pill(self) -> None:
        self._vision_pulse_state = not self._vision_pulse_state
        dot = "●" if self._vision_pulse_state else "○"
        base = getattr(self, "_vision_pill_base", "CAMERA LIVE")
        self._vision_pill_lbl.setText(f"{dot} {base}")

    def _on_vision_indicator(self, mode: str, active: bool) -> None:
        if active:
            label = "CAMERA LIVE" if mode.upper() == "CAMERA" else "SCREEN CAPTURE"
            self._vision_pill_base = label
            self._vision_pill_lbl.setText(f"● {label}")
            self._vision_pill.adjustSize()
            cw = self.centralWidget()
            x = max(12, (cw.width() - self._vision_pill.width()) // 2)
            self._vision_pill.move(x, 66)
            self._vision_pill.show()
            self._vision_pill.raise_()
            if not self._vision_pulse_timer.isActive():
                self._vision_pulse_timer.start()
        else:
            self._vision_pulse_timer.stop()
            self._vision_pill.hide()

    def _stop_vision_clicked(self) -> None:
        try:
            from core.vision.service import get_vision_service
            get_vision_service().stop_active()
        except Exception:
            pass
        try:
            from core.vision.session_manager import get_vision_session_manager
            get_vision_session_manager().stop_all("Stopped from HUD pill.")
        except Exception:
            pass
        self.stop_camera_stream()
        if hasattr(self, "_vision_pause_btn"):
            self._vision_pause_btn.hide()
            self._vision_pause_btn.setText("PAUSE")
        self._on_vision_indicator("", False)
        self._log_sig.emit("SYS: Vision capture stopped.")

    def _on_vision_result(self, title: str, text: str, image_hash: str) -> None:
        self._last_vision_hash = image_hash
        if hasattr(self, "_vision_actions_bar"):
            self._vision_actions_bar.show()
        self._show_content(title, text)

    def _copy_vision_text(self) -> None:
        try:
            QApplication.clipboard().setText(self._content_display.toPlainText())
            self._log_sig.emit("SYS: Vision output copied to clipboard.")
        except Exception:
            pass

    def _save_vision_note(self) -> None:
        try:
            from core.vision.service import get_vision_service
            svc = get_vision_service()
            last = svc._last_result
            if last is not None and last.ok:
                msg = svc.save_result_to_memory(last)
                self._log_sig.emit(f"SYS: Saved vision summary to memory ({msg}).")
            else:
                self._log_sig.emit("SYS: No vision result available to save.")
        except Exception as exc:
            self._log_sig.emit(f"SYS: Could not save note ({type(exc).__name__}).")

    def _followup_vision(self) -> None:
        self._input.setFocus()
        self._input.setText("About that image: ")
        self._input.setCursorPosition(len(self._input.text()))

    def _on_vision_preview(self, img_bytes: bytes, label: str, state: object) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("Vision Capture Preview")
        dlg.setModal(True)
        dlg.setStyleSheet(f"""
            QDialog {{
                background: {C.DARK};
                border: 1px solid {C.BORDER_B};
                border-radius: 0px;
            }}
        """)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        hdr = QLabel(f"◈  PREVIEW · {label}")
        hdr.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        thumb = QLabel()
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pix = QPixmap()
        pix.loadFromData(img_bytes)
        if not pix.isNull():
            thumb.setPixmap(pix.scaled(360, 220, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        lay.addWidget(thumb)

        row = QHBoxLayout()
        cancel_btn = QPushButton("CANCEL")
        send_btn = QPushButton("ANALYZE")
        for btn, primary in ((cancel_btn, False), (send_btn, True)):
            btn.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            color = C.PRI if primary else C.TEXT_DIM
            btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {color}; "
                f"border: 1px solid {C.BORDER}; border-radius: 0px; padding: 5px 12px; }}"
                f"QPushButton:hover {{ border-color: {C.PRI}; }}"
            )
        cancel_btn.clicked.connect(dlg.reject)
        send_btn.clicked.connect(dlg.accept)
        row.addStretch()
        row.addWidget(cancel_btn)
        row.addWidget(send_btn)
        lay.addLayout(row)

        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        if isinstance(state, dict):
            state["approved"] = accepted
            ev = state.get("event")
            if ev is not None:
                ev.set()

    # [AURA-FEATURE: presence-awareness]
    def _position_presence_card(self):
        card = getattr(self, "_presence_card", None)
        if card is None or not card.isVisible():
            return
        cw = self.centralWidget()
        if cw is None:
            return
        w = card.width()
        h = card.sizeHint().height()
        x = (cw.width() - w) // 2
        y = max(80, (cw.height() - h) // 2 - 40)
        card.setGeometry(x, y, w, h)

    def _show_presence_card(self, title: str, message: str, status_pill: str = "", duration_ms: int = 9000):
        self._presence_card.display(title, message, status_pill, duration_ms)
        self._position_presence_card()

    # [AURA-FEATURE: cinematic-opening]
    def show_cinematic_opening(self, on_finish: Any = None) -> None:
        if not getattr(self, "_ready", True) or (getattr(self, "_overlay", None) and self._overlay.isVisible()):
            if on_finish:
                try:
                    on_finish()
                except Exception:
                    pass
            return
        from memory.config_manager import get_clap_config
        cfg = get_clap_config()
        reduce_motion = cfg.get("reduce_motion", False)
        cinematic = getattr(self, "_cinematic_opening", None)
        if cinematic is not None:
            cinematic._reduce_motion = bool(reduce_motion)
            cinematic._duration = 0.15 if reduce_motion else 2.4
            cinematic.play(on_finish=on_finish)
        elif on_finish:
            try:
                on_finish()
            except Exception:
                pass

    @staticmethod
    def _is_news_briefing(title: str) -> bool:
        normalized = str(title or "").casefold()
        return "news" in normalized or "brief" in normalized

    @staticmethod
    def _is_morning_news_briefing(title: str) -> bool:
        # Was an exact compare against one specific title, so any other news
        # briefing title (the video panel appeared, the graph did not) never
        # got a graph. Every news briefing gets it now.
        return MainWindow._is_news_briefing(title)

    def _fx_user_closed_mark(self) -> None:
        self._fx_graph_user_closed = True
        self._fx_pinned = False

    def _ensure_default_workspace(self) -> None:
        """Open the default HUD panels on startup once overlays/locks clear."""
        if (self._background_mode or self._news_shutting_down or not self._ready):
            return
        if not self.isVisible() or self.isMinimized():
            return
        if self._face_mode in _FACE_COVER:
            return
        cinematic = getattr(self, "_cinematic_opening", None)
        if cinematic is not None and cinematic.isVisible():
            return
        overlay = getattr(self, "_overlay", None)
        if overlay is not None and overlay.isVisible():
            return

        if self._default_workspace_launched:
            restore_fn = getattr(self, "_restore_workspace_panels", None)
            if callable(restore_fn):
                restore_fn()
            return

        self._default_workspace_launched = True
        self._position_corner_panels()
        if hasattr(self, "_weather_widget") and self._weather_widget.isVisible():
            self._weather_widget.reposition()
        if hasattr(self, "_room_box") and self._room_box.isVisible():
            self._position_room_box()
        earth_box = getattr(self, "_earth_box", None)
        if earth_box is not None:
            if earth_box.isVisible():
                self._position_earth_box()
            else:
                earth_window_fn = getattr(self, "_earth_is_window", None)
                if (
                    callable(earth_window_fn)
                    and earth_window_fn()
                    and not getattr(self, "_earth_user_closed", False)
                ):
                    self._position_earth_box()
                    earth_box.show()
                    earth_box.raise_()

        cp = getattr(self, "_content_panel", None)
        if (cp is not None and not cp.isVisible()
                and not getattr(self, "_content_panel_user_closed", False)):
            if not self._content_display.toPlainText().strip():
                self._content_title_lbl.setText("NEWS — TOP WORLD NEWS TODAY")
                self._content_ts_lbl.setText(time.strftime("%H:%M:%S"))
                self._content_display.setPlainText(self._startup_news_placeholder)
                self._start_startup_news_fetch()
            self._position_content_panel()
            cp.show()
            cp.raise_()

        if not getattr(self, "_news_video_user_closed", False):
            self._open_news_video()
        if not getattr(self, "_fx_graph_user_closed", False):
            self._fx_pinned = True
            self._start_fx_graph()
            self._fx_manual_open = True
        self._sync_reactor_buttons()

    def _restore_workspace_panels(self) -> None:
        """Ensure non-user-closed workspace panels stay visible, placed, and raised."""
        if getattr(self, "_background_mode", False) or getattr(self, "_news_shutting_down", False):
            return
        if not self.isVisible() or self.isMinimized():
            return
        if self._face_mode in _FACE_COVER:
            return
        cinematic = getattr(self, "_cinematic_opening", None)
        if cinematic is not None and cinematic.isVisible():
            return
        earth_covering_fn = getattr(self, "_earth_is_covering", None)
        earth_covering = bool(callable(earth_covering_fn) and earth_covering_fn())
        earth_window_fn = getattr(self, "_earth_is_window", None)
        earth_window = bool(callable(earth_window_fn) and earth_window_fn())
        if earth_covering and not earth_window:
            return

        if not getattr(self, "_news_video_user_closed", False):
            nv = getattr(self, "_news_video_panel", None)
            if nv is None or getattr(nv, "_closed", True):
                self._open_news_video()
            else:
                if getattr(nv, "_main_minimized", False):
                    nv.resume_after_minimize()
                elif nv.isMinimized():
                    nv.showNormal()
                if not nv.isVisible():
                    nv.show()
                nv.reposition()
                if not earth_covering:
                    nv.raise_()

        if not getattr(self, "_fx_graph_user_closed", False):
            fx = getattr(self, "_fx_graph_panel", None)
            if fx is None or getattr(fx, "_closed", True):
                if (
                    getattr(self, "_fx_graph_cancel", None) is None
                    or self._fx_graph_cancel.is_set()
                ):
                    self._fx_pinned = True
                    self._start_fx_graph()
                    self._fx_manual_open = True
            else:
                if fx.isMinimized():
                    fx.showNormal()
                if not getattr(fx, "user_moved", False):
                    placement = self._fx_graph_placement(fx.size())
                    if placement is not None:
                        fx.setGeometry(placement)
                else:
                    fx.move_clamped(fx.pos())
                if not fx.isVisible():
                    fx.show()
                if not earth_covering:
                    fx.raise_()
        if earth_covering and earth_window:
            hold_cover = getattr(self, "_earth_hold_cover", None)
            if callable(hold_cover):
                hold_cover()
        MainWindow._raise_notification_panel_if_visible(self)
        MainWindow._raise_room_settings_if_visible(self)
        self._sync_reactor_buttons()

    def _start_startup_news_fetch(self) -> None:
        def _worker() -> None:
            text = ""
            try:
                from actions.web_search import _news as _fetch_news_sync
                text = _fetch_news_sync("top world news today") or ""
            except Exception as exc:
                print(f"[News] startup headline fetch failed: {exc}")
            try:
                self._startup_news_sig.emit(text)
            except RuntimeError:
                pass

        threading.Thread(
            target=_worker, name="aura-startup-news", daemon=True
        ).start()

    def _on_startup_news_ready(self, text: str) -> None:
        if self._news_shutting_down:
            return
        cp = getattr(self, "_content_panel", None)
        if cp is None:
            return
        current = self._content_display.toPlainText()
        if current != self._startup_news_placeholder:
            return
        cleaned = str(text or "").strip()
        failed = (not cleaned) or cleaned.startswith(
            ("No news found", "Search failed", "Please provide")
        )
        self._content_ts_lbl.setText(time.strftime("%H:%M:%S"))
        if not failed:
            self._content_display.setPlainText(cleaned)
        else:
            self._content_display.setPlainText(
                "Live world headlines unavailable right now.\n"
                "Ask A.U.R.A for today's news or check your connection."
            )
        self._content_display.moveCursor(
            self._content_display.textCursor().MoveOperation.Start
        )

    def _start_news_video(self) -> None:
        """Queue the live news player; it opens right after the briefing text."""
        if self._news_shutting_down:
            return
        existing = self._news_video_panel
        if existing is not None and not existing._closed:
            return
        if self._open_seq.pending("video"):
            return
        self._open_seq.submit("video", self._open_news_video)

    def _open_news_video(self) -> None:
        if self._news_shutting_down:
            return
        existing = self._news_video_panel
        if existing is not None and not existing._closed:
            return
        if not HAVE_WEB and not _edge_available():
            print("[YouTube] Cannot start the in-app news player: no embedded browser is available.")
            return
        try:
            panel = NewsVideoPanel(
                self, self._content_panel, NewsVideoPanel.CHANNEL_ID
            )
            panel.closed.connect(
                lambda video_panel=panel: self._news_video_closed(video_panel)
            )
            self._news_video_panel = panel
            if self._earth_is_covering() and self._earth_is_window():
                self._earth_hold_cover()
            MainWindow._raise_notification_panel_if_visible(self)
            MainWindow._raise_room_settings_if_visible(self)
            self._sync_reactor_buttons()
        except Exception as exc:
            print(f"[YouTube] Could not create the in-app news player: {exc!r}")

    def _news_video_closed(self, panel: NewsVideoPanel) -> None:
        if self._news_video_panel is panel:
            self._news_video_panel = None
            self._news_video_user_closed = True
        self._agenda_panel = None
        self._calendar_dialog = None
        self._sync_reactor_buttons()

    def _close_news_video(self) -> None:
        self._open_seq.cancel("video")
        panel = self._news_video_panel
        self._news_video_panel = None
        self._agenda_panel = None
        self._calendar_dialog = None
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass
        self._sync_reactor_buttons()

    def _start_fx_graph(self) -> None:
        existing = self._fx_graph_panel
        if existing is not None and existing._closed:
            self._fx_graph_panel = None
            existing = None
        if existing is not None and not existing._closed:
            if existing.has_data or (
                self._fx_graph_cancel is not None and not self._fx_graph_cancel.is_set()
            ):
                return                  # already showing data or loading
        self._close_fx_graph()
        if self._news_shutting_down:
            return
        try:
            self._fx_graph_request_id += 1
            request_id = self._fx_graph_request_id
            cancelled = threading.Event()
            self._fx_graph_cancel = cancelled
            worker = _FxRateWorker(request_id, cancelled)
            worker.online.connect(
                self._on_fx_graph_online,
                Qt.ConnectionType.QueuedConnection,
            )
            worker.result.connect(
                self._on_fx_graph_result,
                Qt.ConnectionType.QueuedConnection,
            )
            worker.finished.connect(lambda job=worker: _FX_WORKERS.discard(job))
            worker.finished.connect(worker.deleteLater)
            _FX_WORKERS.add(worker)
            worker.start()
        except Exception as e:
            print(f"[FX] could not start graph worker: {e}")
            self._close_fx_graph()

    def _on_fx_graph_online(self, request_id: int) -> None:
        manual = bool(getattr(self, "_fx_manual_open", False) or getattr(self, "_fx_pinned", False))
        briefing_ok = (
            self._content_panel.isVisible()
            and self._is_morning_news_briefing(self._content_title_lbl.text())
        )
        if (self._news_shutting_down
                or request_id != self._fx_graph_request_id
                or not (manual or briefing_ok)):
            return
        # The rate worker already runs in the background, so the data is
        # usually ready by the time this slot's turn comes round.
        if manual:
            self._open_fx_graph_panel(request_id)
        else:
            self._open_seq.submit(
                "fx", lambda rid=request_id: self._open_fx_graph_panel(rid))

    def _open_fx_graph_panel(self, request_id: int) -> None:
        manual = bool(getattr(self, "_fx_manual_open", False) or getattr(self, "_fx_pinned", False))
        if (self._news_shutting_down
                or request_id != self._fx_graph_request_id
                or (not manual and not self._content_panel.isVisible())
                or (self._fx_graph_panel is not None and not self._fx_graph_panel._closed)):
            return
        try:
            self._fx_manual_open = False
            # as large as the news video panel; the corner grip resizes it
            panel = FxGraphPanel(self, QSize(
                NewsVideoPanel._DEFAULT_W, NewsVideoPanel._DEFAULT_H))
            placement = self._fx_graph_placement(panel.size())
            if placement is None:
                panel.close()
                self._close_fx_graph()
                return
            panel.setGeometry(placement)
            panel.closed.connect(
                lambda graph=panel: self._fx_graph_closed(graph)
            )
            self._fx_graph_panel = panel
            self._fx_graph_saw_speaking = False
            panel._data_ok = False
            panel.show()
            if self._earth_is_covering() and self._earth_is_window():
                self._earth_hold_cover()
            else:
                panel.raise_()
            MainWindow._raise_notification_panel_if_visible(self)
            MainWindow._raise_room_settings_if_visible(self)
            self._sync_reactor_buttons()
            # Feed the chart only once the window has finished gliding in, so
            # the line-draw animation never competes with the open animation.
            settle = (_MO_WIN_IN_MS + 60) if _MOTION_ON else 0
            QTimer.singleShot(settle, lambda p=panel: self._fx_panel_settled(p))
        except Exception:
            self._close_fx_graph()

    def _fx_panel_settled(self, panel) -> None:
        if panel is not self._fx_graph_panel or panel._closed:
            return
        panel._data_ok = True
        self._flush_fx_data()

    def _fx_graph_placement(self, size: QSize) -> QRect | None:
        try:
            news = self._content_panel
            origin = news.mapToGlobal(QPoint(0, 0))
            news_rect = QRect(origin, news.size())
            screen = QApplication.screenAt(self.mapToGlobal(self.rect().center()))
            if screen is None:
                screen = QApplication.primaryScreen()
            if screen is None:
                return None
            area = screen.availableGeometry()
            width = min(size.width(), area.width())
            height = min(size.height(), area.height())
            if width <= 0 or height <= 0:
                return None

            obstacles = []
            if news.isVisible():
                obstacles.append(news_rect)
            video = getattr(self, "_news_video_panel", None)
            if video is not None and video.isVisible():
                video_origin = video.mapToGlobal(QPoint(0, 0))
                obstacles.append(QRect(video_origin, video.size()))
            else:
                weather = getattr(self, "_weather_widget", None)
                if weather is not None and weather.isVisible():
                    video_anchor = weather.mapToGlobal(
                        QPoint(weather.width() + 10, 0)
                    )
                else:
                    video_anchor = self.mapToGlobal(QPoint(12, 64))
                video_screen = QApplication.screenAt(video_anchor)
                if video_screen is None:
                    video_screen = QApplication.primaryScreen()
                if video_screen is not None:
                    video_area = video_screen.availableGeometry()
                    video_width = min(NewsVideoPanel._DEFAULT_W, video_area.width())
                    video_height = min(NewsVideoPanel._DEFAULT_H, video_area.height())
                    video_x = max(
                        video_area.left(),
                        min(video_anchor.x(), video_area.right() - video_width + 1),
                    )
                    video_y = max(
                        video_area.top(),
                        min(video_anchor.y(), video_area.bottom() - video_height + 1),
                    )
                    obstacles.append(QRect(
                        video_x, video_y, video_width, video_height
                    ))
            earth_covering = False
            try:
                earth_covering_fn = getattr(self, "_earth_is_covering", None)
                earth_window_fn = getattr(self, "_earth_is_window", None)
                earth_covering = bool(
                    callable(earth_covering_fn) and earth_covering_fn()
                    and callable(earth_window_fn) and earth_window_fn()
                )
            except RuntimeError:
                earth_covering = False

            stats_rect = None
            stats = getattr(self, "_stats_box", None)
            try:
                if stats is not None and stats.isVisible():
                    stats_rect = QRect(stats.mapToGlobal(QPoint(0, 0)), stats.size())
                    obstacles.append(stats_rect)
            except RuntimeError:
                stats_rect = None

            for name in (
                "_weather_widget", "_right_panel", "_quick_drawer", "_quiz_panel",
                "_browser_win", "_edge_win", "_stream_win", "_room_box", "_earth_box",
            ):
                if name == "_earth_box" and earth_covering:
                    continue
                widget = getattr(self, name, None)
                try:
                    if widget is not None and widget.isVisible():
                        widget_origin = widget.mapToGlobal(QPoint(0, 0))
                        obstacles.append(QRect(widget_origin, widget.size()))
                except RuntimeError:
                    continue

            hud = getattr(self, "hud", None)
            reactor_box = None
            try:
                if hud is not None and hud.isVisible():
                    hud_origin = hud.mapToGlobal(QPoint(0, 0))
                    hcx, hcy, R = hud.reactor_geometry()
                    radius = R * (REACTOR_BUTTON_RING_SCALE + 0.17)
                    center = QPoint(
                        round(hud_origin.x() + hcx),
                        round(hud_origin.y() + hcy),
                    )
                    reactor_box = QRect(
                        round(center.x() - radius), round(center.y() - radius),
                        round(radius * 2), round(radius * 2),
                    )
                    obstacles.append(reactor_box)
            except RuntimeError:
                pass

            # Preferred left-column slot directly below Live TV and above SYS // TELEMETRY
            if video is not None and video.isVisible():
                v_rect = QRect(video.mapToGlobal(QPoint(0, 0)), video.size())
                slot_y = v_rect.bottom() + 1 + 10
                stats = getattr(self, "_stats_box", None)
                cw = self.centralWidget()
                if stats is not None and stats.isVisible():
                    bottom_lim = stats.mapToGlobal(QPoint(0, 0)).y() - 10
                elif cw is not None:
                    bottom_lim = cw.mapToGlobal(QPoint(0, cw.height())).y() - 174
                else:
                    bottom_lim = area.bottom() - 174
                slot_h = min(height, bottom_lim - slot_y)
                if slot_h >= 160:
                    slot_w = min(width, max(280, v_rect.width()))
                    if reactor_box is not None and v_rect.left() + slot_w > reactor_box.left() - 8:
                        slot_w = min(slot_w, max(280, reactor_box.left() - v_rect.left() - 8))
                    left_slot = QRect(v_rect.left(), slot_y, slot_w, slot_h)
                    other_obstacles = [o for o in obstacles if o != v_rect]
                    if area.contains(left_slot) and not any(
                        left_slot.intersects(o) for o in other_obstacles
                    ):
                        return left_slot

            dpi = screen.logicalDotsPerInch() / 96.0
            step = max(12, round(24 * dpi))

            def search(w: int, h: int, gap: int):
                hud_r = round(hud.reactor_geometry()[2] * (REACTOR_BUTTON_RING_SCALE + 0.17)) if hud is not None else 220
                cx_g = (hud.mapToGlobal(QPoint(0, 0)).x() + hud.width() // 2) if hud is not None else area.center().x()
                cy_g = (hud.mapToGlobal(QPoint(0, 0)).y() + hud.height() // 2) if hud is not None else area.center().y()
                right_fan_x = min(area.right() - w - 12, cx_g + hud_r + gap)
                right_fan_y = max(area.top() + 72, cy_g + 10)
                right_x = news_rect.right() + 1 + gap
                left_x = news_rect.left() - w - gap
                ideal = ((right_fan_x, right_fan_y), (right_x, news_rect.top()), (left_x, news_rect.top()))
                # Fast path: the spots right beside the news panel are almost
                # always free, so check them directly instead of scanning.
                for tx, ty in ideal:
                    for dy in (0, step * 3, -step * 3, step * 6):
                        quick = QRect(tx, ty + dy, w, h)
                        if (area.contains(quick)
                                and not any(quick.intersects(o) for o in obstacles)):
                            return quick
                best = None
                for y in range(area.top(), area.bottom() - h + 2, step):
                    for x in range(area.left(), area.right() - w + 2, step):
                        rect = QRect(x, y, w, h)
                        if any(rect.intersects(o) for o in obstacles):
                            continue
                        score = min(
                            abs(x - tx) + 2 * abs(y - ty) for tx, ty in ideal
                        )
                        if best is None or score < best[0]:
                            best = (score, rect)
                return None if best is None else best[1]

            # Used to give up (and silently close the graph) when the first
            # pass found no free spot. Now: try smaller gaps, then a smaller
            # panel, then the least-overlapping spot, so it always appears.
            for scale in (1.0, 0.9, 0.8):
                w = min(area.width(), max(280, round(width * scale)))
                h = min(area.height(), max(160, round(height * scale)))
                for gap_px in (120, 48, 0):
                    found = search(w, h, round(gap_px * dpi))
                    if found is not None:
                        return found

            w = min(area.width(), max(280, round(width * 0.8)))
            h = min(area.height(), max(160, round(height * 0.8)))
            best_rect, best_cost = None, None
            for y in range(area.top(), area.bottom() - h + 2, step):
                for x in range(area.left(), area.right() - w + 2, step):
                    rect = QRect(x, y, w, h)
                    cost = 0
                    for o in obstacles:
                        hit = rect.intersected(o)
                        if hit.isValid() and not hit.isEmpty():
                            weight = 6 if (o == news_rect or (stats_rect is not None and o == stats_rect)) else 1
                            cost += hit.width() * hit.height() * weight
                    if best_cost is None or cost < best_cost:
                        best_rect, best_cost = rect, cost
            return best_rect
        except Exception as e:
            print(f"[FX] placement failed: {e}")
            return None

    def _on_fx_graph_result(self, request_id: int, data) -> None:
        if (self._news_shutting_down
                or request_id != self._fx_graph_request_id):
            return
        # Keep the result: it can arrive before the staggered panel exists.
        self._fx_pending = (request_id, data)
        self._flush_fx_data()

    def _flush_fx_data(self) -> None:
        pending = self._fx_pending
        panel = self._fx_graph_panel
        if (pending is None or panel is None or panel._closed
                or not getattr(panel, "_data_ok", False)):
            return
        request_id, data = pending
        self._fx_pending = None
        if request_id != self._fx_graph_request_id:
            return
        if data is None:
            panel.set_unavailable()
            return
        panel.set_rates(data)

    def _fx_graph_closed(self, panel: FxGraphPanel) -> None:
        self._fx_manual_open = False
        if self._fx_graph_panel is panel:
            self._fx_graph_panel = None
            self._fx_graph_user_closed = True
            self._fx_pinned = False
            self._fx_pending = None
            self._fx_graph_request_id += 1
            if self._fx_graph_cancel is not None:
                self._fx_graph_cancel.set()
                self._fx_graph_cancel = None
        self._sync_reactor_buttons()

    def _close_fx_graph(self, force: bool = False) -> None:
        # Once the graph is showing data (or pinned as a default/manual panel),
        # briefing changes, the news panel hiding, or AURA finishing speaking no
        # longer close it. Only the panel's own close button, tray hide, or the
        # app quitting (force=True) removes it.
        panel = self._fx_graph_panel
        if not force and (
            getattr(self, "_fx_pinned", False)
            or (panel is not None and not panel._closed and panel.has_data)
        ):
            return
        self._fx_manual_open = False
        self._fx_pinned = False
        self._open_seq.cancel("fx")
        self._fx_pending = None
        self._fx_graph_request_id += 1
        if self._fx_graph_cancel is not None:
            self._fx_graph_cancel.set()
            self._fx_graph_cancel = None
        panel = self._fx_graph_panel
        self._fx_graph_panel = None
        self._fx_graph_saw_speaking = False
        if panel is not None:
            try:
                panel.close()
            except RuntimeError:
                pass
        self._sync_reactor_buttons()

    def eventFilter(self, watched, event):
        et = event.type()
        if (watched is getattr(self, "_earth_box", None)
                and watched is not None
                and et in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide)):
            QTimer.singleShot(0, self._earth_cover_sync)
        if watched is getattr(self, "_content_panel", None) and et == QEvent.Type.Hide:
            self._close_fx_graph()
        if watched is getattr(self, "_stats_box", None) and et in (QEvent.Type.Show, QEvent.Type.Hide):
            lp = getattr(self, "_left_panel", None)
            if lp is not None:
                lp.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, et == QEvent.Type.Hide)
        if (et in (QEvent.Type.Show, QEvent.Type.Hide)
                and watched is not None
                and watched in (
                    getattr(self, "_weather_widget", None),
                    getattr(self, "_content_panel", None),
                    getattr(self, "_room_box", None),
                    getattr(self, "_earth_box", None),
                    getattr(self, "_stats_box", None),
                    getattr(self, "_neural_win", None),
                )):
            QTimer.singleShot(0, self._sync_reactor_buttons)
        return super().eventFilter(watched, event)

    # ── God's Eye cover ──────────────────────────────────────────────────────
    # When God's Eye runs as a floating top-level window (the default in
    # MainWindow), News Player, USD/INR graph, Agenda, and the briefing panel
    # all stay alive and visible in the background while OSIRIS sits above them.
    # Only the legacy child-widget fallback still parks top-level panels because
    # the OS draws them above any child widget.
    def _earth_is_window(self) -> bool:
        b = getattr(self, "_earth_box", None)
        if b is None:
            return False
        try:
            fn = getattr(b, "isWindow", None)
            return bool(fn()) if callable(fn) else False
        except RuntimeError:
            return False

    def _earth_is_covering(self) -> bool:
        b = getattr(self, "_earth_box", None)
        if b is None:
            return False
        try:
            return bool(
                b.isVisible()
                and (getattr(b, "_maximized", False) or getattr(b, "_fullscreen", False))
            )
        except RuntimeError:
            return False

    def _earth_float_panels(self):
        out = []
        for p in (self._news_video_panel, self._fx_graph_panel, self._agenda_panel):
            if p is not None and _mo_alive(p) and not getattr(p, "_closed", False):
                out.append(p)
        return out

    def _earth_cover_sync(self) -> None:
        if getattr(self, "_news_shutting_down", False):
            return
        covering = self._earth_is_covering()
        if covering:
            if not self._earth_cover_on:
                self._earth_cover_on = True
                self._earth_enter_cover()
            elif not self._earth_is_window():
                self._earth_hold_cover()
        elif self._earth_cover_on:
            if self.isMinimized():
                return                      # restore once AURA is back on screen
            self._earth_cover_on = False
            self._earth_leave_cover()

    def _earth_push_content_under(self) -> None:
        if self._earth_is_window():
            return
        b = self._earth_box
        cp = getattr(self, "_content_panel", None)
        cw = self.centralWidget()
        if b is None or cp is None or cw is None or not cp.isVisible():
            return
        try:
            kids = cw.children()
            if kids.index(cp) > kids.index(b):
                cp.stackUnder(b)
                self._earth_content_above = True
        except (ValueError, RuntimeError):
            pass

    def _earth_enter_cover(self) -> None:
        self._earth_content_above = False
        self._earth_hidden_wins = []
        self._earth_hold_cover()

    def _earth_hold_cover(self) -> None:
        # Keep floating panels visible in the background behind a floating
        # OSIRIS window instead of hiding or fading them out.
        if self._earth_is_window():
            b = getattr(self, "_earth_box", None)
            if b is not None:
                try:
                    b.raise_()
                except RuntimeError:
                    pass
            MainWindow._raise_notification_panel_if_visible(self)
            MainWindow._raise_room_settings_if_visible(self)
            return
        # Legacy child-widget fallback: also catches panels that open while up.
        self._earth_push_content_under()
        for p in self._earth_float_panels():
            if not p.isVisible() or getattr(p, "_mo_fading", False):
                continue
            rect = QRect(p.geometry())
            off = (getattr(p, "_mo_state", None) or {}).get("off", 0)
            if off:
                rect.translate(0, -off)     # undo a glide still in flight
            self._earth_hidden_wins = [
                (q, r) for (q, r) in self._earth_hidden_wins if q is not p]
            self._earth_hidden_wins.append((p, rect))
            try:
                if isinstance(p, NewsVideoPanel) or getattr(p, "_using_edge", False):
                    p.hide()
                else:
                    _Motion.win_fade(p, p.hide)
            except RuntimeError:
                pass

    def _earth_leave_cover(self) -> None:
        b = self._earth_box
        cp = getattr(self, "_content_panel", None)
        if (self._earth_content_above and b is not None and cp is not None
                and cp.isVisible()):
            try:
                b.stackUnder(cp)            # response box back on top, as before
            except RuntimeError:
                pass
        self._earth_content_above = False
        parked = self._earth_hidden_wins
        self._earth_hidden_wins = []
        for i, (p, rect) in enumerate(parked):      # one by one: no hitch
            QTimer.singleShot(
                i * 150, lambda p=p, r=rect: self._earth_restore_panel(p, r))

    def _earth_restore_panel(self, p, rect) -> None:
        if (not _mo_alive(p) or getattr(p, "_closed", True)
                or p not in (self._news_video_panel, self._fx_graph_panel, self._agenda_panel)):
            return                          # closed by the user / replaced meanwhile
        if self._earth_cover_on:
            self._earth_hidden_wins.append((p, rect))   # covered again: keep parked
            return
        if p.isVisible():
            return
        p.setGeometry(rect)                 # exactly where the user left it
        p.show()
        p.raise_()

    # ── document review ──────────────────────────────────────────────────────
    # Rendered as rich text into the content panel that already exists, rather
    # than into a panel of its own. Severity decides colour and order here
    # because that is presentation; the caller supplies no styling of its own.
    _REVIEW_MARKS = {"serious": ("RED", "▲"), "caution": ("ACC2", "●"), "note": ("PRI_DIM", "·")}

    @staticmethod
    def _esc(s) -> str:
        return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace("\n", "<br>"))

    def _show_review(self, title: str, summary: str, findings, unclear):
        """Slot — Qt main thread. Lays a document review into the content panel."""
        e = self._esc
        parts = [f'<div style="color:{C.TEXT}; font-family:Courier New;">']

        if summary:
            parts.append(
                f'<div style="color:{C.WHITE}; border-left:2px solid {C.PRI};'
                f' padding-left:8px; margin-bottom:10px;">{e(summary)}</div>')

        for f in (findings or []):
            key, mark = self._REVIEW_MARKS.get(f.get("severity"), ("PRI_DIM", "·"))
            colour = getattr(C, key)
            parts.append(f'<div style="margin-bottom:11px;">')
            parts.append(
                f'<span style="color:{colour}; font-weight:bold;">{mark}</span> '
                f'<span style="color:{C.WHITE}; font-weight:bold;">'
                f'{e(f.get("heading"))}</span>')
            if f.get("detail"):
                parts.append(f'<div style="margin-left:12px;">{e(f["detail"])}</div>')
            if f.get("quote"):
                # The document's own wording, visually separated from the
                # explanation so the two are never mistaken for each other.
                parts.append(
                    f'<div style="margin-left:12px; color:{C.TEXT_DIM};'
                    f' border-left:1px solid {C.BORDER}; padding-left:7px;">'
                    f'&ldquo;{e(f["quote"])}&rdquo;</div>')
            if f.get("suggestion"):
                parts.append(
                    f'<div style="margin-left:12px; color:{C.PRI};">'
                    f'&rarr; {e(f["suggestion"])}</div>')
            parts.append('</div>')

        if unclear:
            parts.append(
                f'<div style="margin-top:6px; border-top:1px solid {C.BORDER};'
                f' padding-top:7px; color:{C.TEXT_MED};">'
                'The document does not settle:</div>')
            for u in unclear:
                parts.append(
                    f'<div style="margin-left:12px; color:{C.TEXT_MED};">'
                    f'&middot; {e(u)}</div>')
        parts.append('</div>')

        import time as _time
        # Left as written, not upper-cased: the other content-panel titles are
        # the app's own English labels, but this one is the document's name in
        # the user's language, and str.upper() applies English casing rules
        # that can corrupt some non-English scripts.
        self._content_title_lbl.setText((title or "Document")[:48])
        self._content_ts_lbl.setText(_time.strftime("%H:%M:%S"))
        self._content_display.setHtml("".join(parts))
        self._content_display.moveCursor(
            self._content_display.textCursor().MoveOperation.Start)
        self._position_content_panel()
        self._content_panel.show()
        self._content_panel.raise_()

    # ── quiz panel ───────────────────────────────────────────────────────────
    # An interactive twin of the content panel. The caller only ever hands over
    # questions; everything about asking, marking and reporting happens here,
    # and the finished result is pushed back into the conversation the same way
    # a dropped file is — as a message AURA reads and responds to.

    def _quiz_btn(self, text: str, primary: bool = False) -> QPushButton:
        b = QPushButton(text)
        b.setFont(QFont("Courier New", 8))
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setMinimumHeight(24)
        edge = C.BORDER_B if primary else C.BORDER
        col = C.PRI if primary else C.TEXT_MED
        b.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL2}; color: {col};
                border: 1px solid {edge}; border-radius: 0px;
                padding: 3px 9px; text-align: left;
            }}
            QPushButton:hover {{ color: {C.WHITE}; border-color: {C.PRI_DIM}; }}
            QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}
        """)
        return b

    def _build_quiz_panel(self) -> QWidget:
        w = QWidget()
        w.setObjectName("QuizPanel")
        w.setStyleSheet(f"""
            QWidget#QuizPanel {{
                background: {C.PANEL};
                border-top: 1px solid {C.BORDER_B};
            }}
        """)
        w.hide()

        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 7, 12, 8)
        lay.setSpacing(6)

        hdr = QHBoxLayout(); hdr.setSpacing(6)
        dot = QLabel("◈")
        dot.setFont(QFont("Courier New", 9, QFont.Weight.Bold))
        dot.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(dot)

        self._quiz_title_lbl = QLabel("QUIZ")
        self._quiz_title_lbl.setFont(QFont("Courier New", 8, QFont.Weight.Bold))
        self._quiz_title_lbl.setStyleSheet(
            f"color: {C.PRI}; background: transparent; letter-spacing: 1px;")
        hdr.addWidget(self._quiz_title_lbl)
        hdr.addStretch()

        self._quiz_count_lbl = QLabel("")
        self._quiz_count_lbl.setFont(QFont("Courier New", 7))
        self._quiz_count_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        hdr.addWidget(self._quiz_count_lbl)

        quit_btn = QPushButton("DISMISS  ✕")
        quit_btn.setFont(QFont("Courier New", 7))
        quit_btn.setFixedHeight(18)
        quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        quit_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 0px; padding: 0 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        quit_btn.clicked.connect(self._hide_quiz)
        hdr.addWidget(quit_btn)
        lay.addLayout(hdr)

        rule = QFrame(); rule.setFixedHeight(1)
        rule.setStyleSheet(f"background: {C.BORDER};")
        lay.addWidget(rule)

        self._quiz_q_lbl = QLabel("")
        self._quiz_q_lbl.setWordWrap(True)
        self._quiz_q_lbl.setFont(QFont("Courier New", 9))
        self._quiz_q_lbl.setStyleSheet(f"color: {C.WHITE}; background: transparent;")
        lay.addWidget(self._quiz_q_lbl)

        self._quiz_answers = QWidget()
        self._quiz_answers.setStyleSheet("background: transparent;")
        self._quiz_answers_lay = QVBoxLayout(self._quiz_answers)
        self._quiz_answers_lay.setContentsMargins(0, 2, 0, 0)
        self._quiz_answers_lay.setSpacing(4)
        lay.addWidget(self._quiz_answers)

        self._quiz_note_lbl = QLabel("")
        self._quiz_note_lbl.setWordWrap(True)
        self._quiz_note_lbl.setFont(QFont("Courier New", 8))
        self._quiz_note_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._quiz_note_lbl.hide()
        lay.addWidget(self._quiz_note_lbl)

        foot = QHBoxLayout()
        foot.addStretch()
        self._quiz_next_btn = self._quiz_btn("NEXT  →", primary=True)
        self._quiz_next_btn.setFixedWidth(110)
        self._quiz_next_btn.clicked.connect(self._quiz_next)
        self._quiz_next_btn.hide()
        foot.addWidget(self._quiz_next_btn)
        lay.addLayout(foot)

        self._quiz = None
        return w

    def _show_quiz(self, topic: str, questions, grader=None):
        """Slot — Qt main thread. Puts a fresh quiz on the board."""
        if not questions:
            return
        self._quiz = {
            "topic": topic or "",
            "questions": list(questions),
            "grader": grader,
            "i": 0,
            "results": [],
            "answered": False,
        }
        self._quiz_title_lbl.setText((topic or "quiz").upper()[:48])
        first_show = not self._quiz_panel.isVisible()
        self._quiz_panel.show()
        if first_show:
            total = self._center_split.height()
            self._center_split.setSizes([max(total - 250, 120), 0, 250])
        self._quiz_render()

    def _hide_quiz(self):
        self._quiz = None
        self._quiz_panel.hide()

    def _quiz_clear_answers(self):
        while self._quiz_answers_lay.count():
            item = self._quiz_answers_lay.takeAt(0)
            child = item.widget()
            if child is not None:
                child.setParent(None)
                child.deleteLater()

    def _quiz_render(self):
        q = self._quiz["questions"][self._quiz["i"]]
        n, total = self._quiz["i"] + 1, len(self._quiz["questions"])
        self._quiz_count_lbl.setText(f"{n} / {total}")
        self._quiz_q_lbl.setText(q.get("question", ""))
        self._quiz_note_lbl.hide()
        self._quiz_next_btn.hide()
        self._quiz["answered"] = False
        self._quiz_clear_answers()

        opts = q.get("options") or []
        if opts:
            for text in opts:
                b = self._quiz_btn("   " + text)
                b.clicked.connect(lambda _=False, t=text: self._quiz_submit(t))
                self._quiz_answers_lay.addWidget(b)
        else:
            row = QWidget(); row.setStyleSheet("background: transparent;")
            h = QHBoxLayout(row); h.setContentsMargins(0, 0, 0, 0); h.setSpacing(6)
            field = QLineEdit()
            field.setFont(QFont("Courier New", 9))
            field.setPlaceholderText("your answer")
            field.setStyleSheet(f"""
                QLineEdit {{
                    background: {C.PANEL2}; color: {C.WHITE};
                    border: 1px solid {C.BORDER}; border-radius: 0px; padding: 4px 7px;
                }}
                QLineEdit:focus {{ border-color: {C.PRI_DIM}; }}
            """)
            send = self._quiz_btn("ANSWER", primary=True)
            send.setFixedWidth(90)
            field.returnPressed.connect(lambda: self._quiz_submit(field.text()))
            send.clicked.connect(lambda: self._quiz_submit(field.text()))
            h.addWidget(field, stretch=1)
            h.addWidget(send)
            self._quiz_answers_lay.addWidget(row)
            field.setFocus()

    def _quiz_submit(self, given: str):
        if self._quiz is None or self._quiz["answered"]:
            return
        self._quiz["answered"] = True
        q = self._quiz["questions"][self._quiz["i"]]
        grader = self._quiz.get("grader")
        verdict = None
        if callable(grader):
            try:
                verdict = grader(q, given)
            except Exception:
                verdict = None
        self._quiz["results"].append({
            "question": q.get("question", ""),
            "type": q.get("type", ""),
            "given": str(given or "").strip(),
            "answer": q.get("answer", ""),
            "correct": verdict,
        })

        for i in range(self._quiz_answers_lay.count()):
            wdg = self._quiz_answers_lay.itemAt(i).widget()
            if wdg is not None:
                wdg.setEnabled(False)

        if verdict is True:
            mark, colour = "✓  correct", C.GREEN
        elif verdict is False:
            mark, colour = "✕  " + str(q.get("answer", "")), C.RED
        else:
            # Open answers and near-miss gap-fills are AURA's to judge. Saying
            # so is honest; marking it wrong here would be a guess.
            mark, colour = "…  noted — I'll go over this one with you", C.ACC2
        note = q.get("note") or ""
        self._quiz_note_lbl.setText(mark + (("\n" + note) if note else ""))
        self._quiz_note_lbl.setStyleSheet(f"color: {colour}; background: transparent;")
        self._quiz_note_lbl.show()

        last = self._quiz["i"] >= len(self._quiz["questions"]) - 1
        self._quiz_next_btn.setText("FINISH  →" if last else "NEXT  →")
        self._quiz_next_btn.show()
        self._quiz_next_btn.setFocus()

    def _quiz_next(self):
        if self._quiz is None:
            return
        if self._quiz["i"] >= len(self._quiz["questions"]) - 1:
            self._quiz_finish()
        else:
            self._quiz["i"] += 1
            self._quiz_render()

    def _quiz_finish(self):
        if self._quiz is None:
            return
        topic = self._quiz["topic"]
        results = self._quiz["results"]
        right = sum(1 for r in results if r["correct"] is True)
        unsure = sum(1 for r in results if r["correct"] is None)
        total = len(results)
        self._quiz_panel.hide()
        self._quiz = None

        self._log.append_log(f"QUIZ: {topic or 'quiz'} — {right}/{total} correct")

        # Hand it back to AURA as a message, not as a tool return: the tool
        # call ended minutes ago. This is the same channel a dropped file uses.
        lines = [f"[QUIZ_DONE] topic={topic or 'general'} | "
                 f"auto-marked {right}/{total} correct"
                 + (f", {unsure} still need your marking" if unsure else "")]
        for i, r in enumerate(results, 1):
            state = ("correct" if r["correct"] is True
                     else "wrong" if r["correct"] is False else "NEEDS MARKING")
            lines.append(
                f"{i}. [{r['type']}] {r['question']} | they answered: "
                f"{r['given'] or '(blank)'} | expected: {r['answer']} | {state}")
        lines.append(
            "Mark every question flagged NEEDS MARKING yourself — accept an answer "
            "that means the same thing. Then tell them how they did in their own "
            "language: the score, what they got wrong and why, in a couple of "
            "sentences. Offer another round only if it fits. "
            "Remember something only if it would still matter next week — that they "
            "are working through a subject, or keep missing the same thing. A score "
            "from one session is not worth a memory, and a memory per quiz would "
            "bury the things that are.")
        msg = "\n".join(lines)
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(msg,), daemon=True).start()

    def _build_footer(self) -> QWidget:
        w = QWidget()
        w.setFixedHeight(22)
        w.setStyleSheet(f"background: {C.DARK};")
        lay = QHBoxLayout(w); lay.setContentsMargins(14, 0, 14, 0)

        def _fl(txt, color=C.TEXT_MED):
            l = QLabel(txt); l.setFont(QFont("Courier New", 7))
            l.setStyleSheet(f"color: {color}; background: transparent;")
            return l

        lay.addWidget(_fl("[F4] Mute  ·  [F11] Fullscreen"))
        lay.addStretch()
        lay.addWidget(_fl("By CodeCrafters", C.PRI_DIM))
        return w

    def _on_file_selected(self, path: str):
        self._current_file = path
        p    = Path(path)
        cat  = _file_category(p)
        icon, _ = _FILE_ICONS.get(cat, _FILE_ICONS["unknown"])
        size = _fmt_size(p.stat().st_size)
        self._file_hint.setText(f"{icon}  {p.name}  ·  {size}  ·  Tell {self._assistant_name} what to do with it")
        self._log.append_log(f"FILE: {p.name} ({size}) loaded")
        if self.on_text_command:
            msg = (
                f"[FILE_UPLOADED] path={path} | name={p.name} | "
                f"type={p.suffix.lstrip('.')} | size={size} | "
                f"Briefly tell the user you can see the file '{p.name}' "
                f"({size}) has been uploaded and ask what they'd like to do with it."
            )
            threading.Thread(target=self.on_text_command, args=(msg,), daemon=True).start()

    def notify_phone_connected(self) -> None:
        if self._remote_overlay and self._remote_overlay.isVisible():
            self._remote_overlay.mark_connected()

    def _open_remote(self):
        if not self.on_remote_clicked:
            self._log.append_log("SYS: Dashboard not running — remote unavailable.")
            return
        result = self.on_remote_clicked()
        if not result:
            self._log.append_log("SYS: Could not generate remote key.")
            return
        url    = result[0]
        key    = result[1]
        auto   = result[2] if len(result) >= 3 else ""
        manual = result[3] if len(result) >= 4 else url
        if self._remote_overlay:
            self._remote_overlay._do_close()
        cw  = self.centralWidget()
        ow, oh = RemoteKeyOverlay._OW, RemoteKeyOverlay._OH
        ov  = RemoteKeyOverlay(url, key, auto_login_url=auto, manual_url=manual,
                               expiry_secs=600, parent=cw)
        ov.set_new_key_callback(self.on_remote_clicked)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.closed.connect(lambda: setattr(self, '_remote_overlay', None))
        ov.show()
        self._remote_overlay = ov
        self._log.append_log(f"SYS: Remote key generated — manual: {manual or url}")

    # ── Auto-start ──────────────────────────────────────────────────────────────

    def _check_autostart(self) -> bool:
        """Returns True if auto-start is currently registered on this OS."""
        try:
            if _OS == "Windows":
                import winreg
                key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ)
                try:
                    winreg.QueryValueEx(key, "AURA_AI")
                    return True
                except FileNotFoundError:
                    return False
                finally:
                    winreg.CloseKey(key)
            elif _OS == "Darwin":
                return (Path.home() / "Library" / "LaunchAgents"
                        / "com.aura.assistant.plist").exists()
            else:
                return (Path.home() / ".config" / "autostart" / "aura.desktop").exists()
        except Exception:
            return False

    def _toggle_autostart(self):
        currently_on = self._check_autostart()
        try:
            script = (BASE_DIR / "main.py").resolve()
            frozen = bool(getattr(sys, "frozen", False) or "__compiled__" in globals())
            target = _shortcut_interpreter()
            if _OS == "Windows":
                import winreg
                reg = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_ALL_ACCESS)
                if currently_on:
                    winreg.DeleteValue(reg, "AURA_AI")
                else:
                    arguments = build_shortcut_arguments(script, frozen=frozen)
                    winreg.SetValueEx(
                        reg, "AURA_AI", 0, winreg.REG_SZ,
                        f'"{target}" {arguments}' if arguments else f'"{target}"',
                    )
                winreg.CloseKey(reg)
            elif _OS == "Darwin":
                plist_dir = Path.home() / "Library" / "LaunchAgents"
                plist_dir.mkdir(parents=True, exist_ok=True)
                plist = plist_dir / "com.aura.assistant.plist"
                if currently_on:
                    plist.unlink(missing_ok=True)
                else:
                    import xml.sax.saxutils

                    program_arguments = [target]
                    if not frozen:
                        program_arguments.append(str(script))
                    plist.write_text(
                        '<?xml version="1.0" encoding="UTF-8"?>\n'
                        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                        '<plist version="1.0"><dict>\n'
                        '  <key>Label</key><string>com.aura.assistant</string>\n'
                        '  <key>ProgramArguments</key><array>\n'
                        + "".join(
                            "    <string>"
                            + xml.sax.saxutils.escape(value)
                            + "</string>\n"
                            for value in program_arguments
                        )
                        + '  </array>\n'
                        + '  <key>WorkingDirectory</key><string>'
                        + xml.sax.saxutils.escape(str(script.parent))
                        + '</string>\n'
                        + '  <key>RunAtLoad</key><true/>\n'
                        + '</dict></plist>\n'
                    )
            else:
                desk_dir = Path.home() / ".config" / "autostart"
                desk_dir.mkdir(parents=True, exist_ok=True)
                desk = desk_dir / "aura.desktop"
                if currently_on:
                    desk.unlink(missing_ok=True)
                else:
                    launch_parts = [target]
                    if not frozen:
                        launch_parts.append(str(script))
                    desk.write_text(
                        "[Desktop Entry]\n"
                        f"Name={self._assistant_name}\n"
                        f"Exec={' '.join(_desktop_exec_quote(part) for part in launch_parts)}\n"
                        f"Path={script.parent}\n"
                        "Type=Application\nTerminal=false\n"
                        "X-GNOME-Autostart-enabled=true\n"
                    )
            enabled = not currently_on
            self._update_autostart_btn(enabled)
            self._log.append_log(
                f"SYS: Auto-start {'enabled' if enabled else 'disabled'}.")
        except Exception as e:
            self._log.append_log(f"ERR: Auto-start failed — {e}")

    def _update_autostart_btn(self, enabled: bool):
        if not hasattr(self, '_autostart_btn'):
            return
        if enabled:
            self._autostart_btn.setText("◉  AUTO-START: ON")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 0px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._autostart_btn.setText("◉  AUTO-START: OFF")
            self._autostart_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    def _toggle_brief(self):
        from memory.config_manager import get_brief_enabled, save_brief_enabled
        new_val = not get_brief_enabled()
        save_brief_enabled(new_val)
        self._update_brief_btn(new_val)

    def _update_brief_btn(self, enabled: bool):
        if not hasattr(self, '_brief_btn'):
            return
        if enabled:
            self._brief_btn.setText("☀  MORNING BRIEF: ON")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            self._brief_btn.setText("☀  MORNING BRIEF: OFF")
            self._brief_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)

    def _toggle_learning_mode(self):
        try:
            from memory.config_manager import get_learning_config, save_learning_config
            from core.learning import get_learning_engine
            cfg = get_learning_config()
            new_val = not cfg.get("enabled", True)
            cfg["enabled"] = new_val
            save_learning_config(cfg)
            engine = get_learning_engine()
            if engine and hasattr(engine, "settings"):
                engine.settings.enabled = new_val
            self._update_learning_btn(new_val)
            self._log.append_log(f"SYS: Learning Mode {'enabled' if new_val else 'disabled'}.")
        except Exception as e:
            self._log.append_log(f"ERR: Failed to toggle Learning Mode — {e}")

    def _update_learning_btn(self, enabled: bool):
        if not hasattr(self, '_learning_btn'):
            return
        if enabled:
            self._learning_btn.setText("◈  LEARNING MODE: ON")
            self._learning_btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
            self._learning_btn.setToolTip("Self-learning intelligence active. Adapts behavior from experience and user preferences.")
        else:
            self._learning_btn.setText("◈  LEARNING MODE: OFF")
            self._learning_btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 0px;
                    text-align: left; padding: 0 8px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
            """)
            self._learning_btn.setToolTip("Self-learning intelligence paused. No new experiences or preferences will be learned.")

    def _refresh_talk_btns(self):
        """Repaint the push-to-talk row from the saved setting."""
        if not hasattr(self, "_ptt_btn"):
            return
        try:
            from core.hotkey import chord_label
            from memory.config_manager import get_push_to_talk_enabled
            ptt = get_push_to_talk_enabled()
            label = chord_label()
        except Exception:
            ptt = False
            label = "?"
        _on = f"""
            QPushButton {{ background: #001a08; color: {C.GREEN};
                border: 1px solid {C.GREEN_D}; border-radius: 0px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ background: #002010; }}"""
        _off = f"""
            QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 0px;
                text-align: left; padding: 0 8px; }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}"""

        self._ptt_btn.setText(f"🎚  PUSH-TO-TALK: {label}" if ptt
                              else "🎚  PUSH-TO-TALK: OFF")
        self._ptt_btn.setStyleSheet(_on if ptt else _off)
        self._ptt_btn.setToolTip(
            "Microphone stays closed until you hold the key — nothing is sent "
            "while you are not holding it." if ptt
            else "Hold a key to talk instead of streaming the mic continuously.")

    def _toggle_ptt(self):
        try:
            from memory.config_manager import (get_push_to_talk_enabled,
                                               save_push_to_talk_enabled)
            want = not get_push_to_talk_enabled()
            save_push_to_talk_enabled(want)
        except Exception as e:
            self._log.append_log(f"ERR: Push-to-talk unavailable — {e}")
            return
        scope = None
        if self.on_push_to_talk:
            try:
                scope = self.on_push_to_talk(want)
            except Exception as e:
                self._log.append_log(f"ERR: Push-to-talk failed — {e}")
                save_push_to_talk_enabled(False)
                want = False
        self._apply_ptt_shortcut(want and scope != "global")
        self._refresh_talk_btns()

    def _apply_ptt_shortcut(self, needed: bool):
        """Bind the chord inside the window when no global hook is available.

        On macOS and Linux there is no dependency-free way to read global key
        state, so the chord is at least live whenever this window has focus.
        Qt gives no key-release for a QShortcut, so a press latches the mic open
        and a short timer closes it; held down, auto-repeat keeps pushing that
        timer out, which behaves like holding a key.
        """
        if not needed:
            sc = getattr(self, "_ptt_sc", None)
            if sc is not None:
                sc.setEnabled(False)
                self._ptt_sc = None
            self._ptt_hold(False)
            return
        if getattr(self, "_ptt_sc", None) is not None:
            return
        try:
            from core.hotkey import qt_sequence
        except Exception:
            return

        self._ptt_release = QTimer(self)
        self._ptt_release.setSingleShot(True)
        self._ptt_release.setInterval(420)
        self._ptt_release.timeout.connect(lambda: self._ptt_hold(False))

        def _press():
            self._ptt_hold(True)
            self._ptt_release.start()

        self._ptt_sc = QShortcut(QKeySequence(qt_sequence()), self)
        self._ptt_sc.setAutoRepeat(True)
        self._ptt_sc.activated.connect(_press)

    def _ptt_hold(self, held: bool):
        """Report a windowed press/release to whoever owns the microphone."""
        cb = getattr(self, "ptt_hold", None)
        if cb:
            try:
                cb(bool(held))
            except Exception:
                pass

    # ── Customization ────────────────────────────────────────────────────────────

    def _open_customize(self):
        cfg = _read_full_config()
        if self._customize_overlay:
            self._customize_overlay.hide()
        cw = self.centralWidget()
        
        _local_voice_on = False
        ov = CustomizeOverlay(
            user_name=cfg.get("user_name", ""),
            ui_color=cfg.get("ui_color", "") or DEFAULT_UI_COLOR,
            voice=cfg.get("voice_name", ""),
            local_voice=_local_voice_on,
            parent=cw,
        )
        ow, oh = CustomizeOverlay._OW, CustomizeOverlay._OH
        oh = min(oh, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.on_preview = self._preview_ui_color
        ov.saved.connect(self._apply_name_update)
        ov.wake_settings_changed.connect(self._background_settings_sig.emit)
        ov.configure_local_ai.connect(self._open_local_ai_settings)
        ov.open_permissions.connect(self._open_permissions)
        ov.show()
        self._customize_overlay = ov

    def _open_permissions(self):
        broker = getattr(self, "_access_broker", None)
        if broker is None:
            QMessageBox.warning(
                self, "Permissions unavailable",
                "The confirmation service has not been initialized.",
            )
            return
        existing = getattr(self, "_permissions_overlay", None)
        if existing is not None:
            existing.hide()
            existing.deleteLater()
        overlay = PermissionsOverlay(broker, parent=self.centralWidget())
        self._centre_overlay(overlay)
        self._permissions_overlay = overlay

    def _open_local_ai_settings(self):
        if self._customize_overlay:
            self._customize_overlay.hide()
        self._show_setup()

    def _preview_ui_color(self, hex_color: str):
        """Canlı önizleme — tüm arayüzü yeni renge boyar (config'e YAZMAZ)."""
        old = current_palette()
        if apply_ui_accent(hex_color):
            retheme_all_widgets(old, current_palette())

    def _apply_name_update(self, user_name: str, ui_color: str = "",
                           voice: str = "", local_voice: bool = False):
        """Update user-name/theme-dependent UI elements and persist to config."""
        self._assistant_name = "A.U.R.A"
        display = self._assistant_name
        self._title_lbl.setText(display)
        self._sub_lbl.setText("Autonomous User Responsive Assistant")
        self._log._ai_name_lc = self._assistant_name.lower()
        self.hud._assistant_name = display

        color_changed = False
        if ui_color:
            old = current_palette()
            if apply_ui_accent(ui_color):
                # Tüm arayüzü (paneller, butonlar, kenarlıklar, HUD) canlı boya
                retheme_all_widgets(old, current_palette())
                color_changed = old["PRI"] != C.PRI

        # Voice change → persist and, if it actually changed, rebuild the Live
        # session so the new voice takes effect (it's fixed at connect time).
        voice_changed = False
        if voice:
            try:
                from memory.config_manager import get_voice, save_voice
                if voice != get_voice():
                    save_voice(voice)
                    voice_changed = True
            except Exception:
                pass

        # JARVIS (local voice) toggle → persist only. Unlike the Gemini voice
        # above, this needs no Live-session rebuild: main.py's _receive_audio
        # checks core.local_tts.active() live, per turn, so flipping it takes
        # effect on the very next sentence spoken.
        local_voice_changed = False
        try:
            from core import local_tts
            want = bool(local_voice)
            if want != local_tts.is_enabled():
                (local_tts.enable if want else local_tts.disable)()
                local_voice_changed = True
        except Exception:
            pass

        try:
            data = _read_full_config()
            data["assistant_name"] = self._assistant_name
            data["user_name"] = user_name.strip()
            if ui_color:
                data["ui_color"] = ui_color.strip().lower()
            API_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
            self._log.append_log(f"SYS: Identity updated — {display}")
            if color_changed:
                self._log.append_log(f"SYS: UI colour applied — {ui_color}")
            if voice_changed:
                self._log.append_log(f"SYS: Voice set — {voice}")
            if local_voice_changed:
                self._log.append_log(
                    f"SYS: JARVIS local voice {'ON' if local_voice else 'OFF'}"
                )
        except Exception as e:
            self._log.append_log(f"ERR: Config save failed — {e}")

        if voice_changed and self.on_voice_change:
            self.on_voice_change()

    def _centre_overlay(self, ov) -> None:
        """Place a floating overlay in the middle of the HUD and show it."""
        cw = self.centralWidget()
        ov.adjustSize()
        ov.setGeometry(
            max(0, (cw.width()  - ov.width())  // 2),
            max(0, (cw.height() - ov.height()) // 2),
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()

    # ── Audio devices ────────────────────────────────────────────────────────

    def _open_audio_devices(self):
        try:
            ov = AudioDeviceOverlay(parent=self.centralWidget())
        except Exception as e:
            self._log.append_log(f"ERR: Audio devices unavailable — {e}")
            return
        ov.picked.connect(self._on_audio_devices_applied)
        self._centre_overlay(ov)
        self._audio_overlay = ov            # keep a reference so it isn't GC'd

    def _on_audio_devices_applied(self):
        self._log.append_log("SYS: Audio devices updated.")
        if self.on_audio_device_change:
            self.on_audio_device_change()

    # ── Memory panel ─────────────────────────────────────────────────────────

    def _open_memory_panel(self):
        try:
            from memory_ui import MemoryDialog
            existing = getattr(self, "_memory_dialog", None)
            if existing is not None and existing.isVisible():
                existing.raise_()
                existing.activateWindow()
                return
            ov = MemoryDialog(parent=self)
            ov.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
            ov.finished.connect(lambda _code: None)
        except Exception as e:
            self._log.append_log(f"ERR: Memory panel unavailable — {e}")
            return
        ov.show()
        ov.raise_()
        ov.activateWindow()
        self._memory_dialog = ov

    def _open_calendar_settings(self):
        try:
            from ui_calendar import CalendarSettingsDialog
            existing = getattr(self, "_calendar_dialog", None)
            if existing is not None and existing.isVisible():
                existing.raise_()
                existing.activateWindow()
                return
            dlg = CalendarSettingsDialog(parent=self)
            dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        except Exception as e:
            self._log.append_log(f"ERR: Calendar settings unavailable — {e}")
            return
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._calendar_dialog = dlg

    def _show_agenda_panel(self, title: str, text: str):
        try:
            from ui_calendar import AgendaPanel
        except Exception as e:
            self._log.append_log(f"ERR: Agenda panel unavailable — {e}")
            return
        panel = getattr(self, "_agenda_panel", None)
        if panel is None or not _mo_alive(panel):
            panel = AgendaPanel(self)
            self._agenda_panel = panel
        panel.set_agenda(title, text)
        def _open():
            if not _mo_alive(panel):
                return
            panel.show()
            panel.raise_()
            self._earth_hold_cover() if self._earth_is_covering() else None
        self._open_seq.enqueue(_open)

    # ── Irreversible-action confirmation ─────────────────────────────────────

    def _show_confirm_banner(self, title: str, detail: str):
        self._hide_confirm_banner()
        ov = ConfirmBanner(title, detail, parent=self.centralWidget())
        ov.answered.connect(self._on_confirm_answered)
        self._centre_overlay(ov)
        self._confirm_overlay = ov

    def _hide_confirm_banner(self):
        ov = getattr(self, "_confirm_overlay", None)
        if ov is not None:
            ov.hide()
            ov.deleteLater()
            self._confirm_overlay = None

    def _on_confirm_answered(self, accepted: bool):
        # Tear the banner down first: resolving the confirmation may be about
        # to shut the machine down, and a live widget mid-callback is not where
        # you want to be when that happens.
        self._hide_confirm_banner()
        try:
            from core.confirm import resolve
            resolve(bool(accepted))
        except Exception as e:
            self._log.append_log(f"ERR: Confirmation failed — {e}")

    def _open_plugin_manager(self):
        plugins = self.get_plugins() if self.get_plugins else []
        cw = self.centralWidget()
        ov = PluginManagerOverlay(plugins, parent=cw)
        ov.adjustSize()
        ov.setGeometry(
            (cw.width()  - ov.width())  // 2,
            (cw.height() - ov.height()) // 2,
            ov.width(), ov.height(),
        )
        ov.show()
        ov.raise_()
        self._plugin_manager_overlay = ov   # keep a reference so it isn't GC'd

    def _open_plugin_settings(self):
        sections = self.get_plugin_settings() if self.get_plugin_settings else []
        cw = self.centralWidget()
        ov = PluginSettingsOverlay(sections, parent=cw)
        ow = PluginSettingsOverlay._OW
        oh = min(560, cw.height() - 16)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.show()
        ov.raise_()
        self._plugin_settings_overlay = ov   # keep a reference so it isn't GC'd

    # ── Clipboard intelligence ───────────────────────────────────────────────────

    def _on_clipboard_changed(self):
        try:
            text = QApplication.clipboard().text().strip()
            if len(text) >= 10:
                self._clipboard_sig.emit(text)
        except Exception:
            pass

    def _show_clipboard_panel(self, text: str):
        self._clipboard_panel.show_clipboard(text)
        self._position_clipboard_panel()

    def _position_clipboard_panel(self):
        cw = self.centralWidget()
        pw = ClipboardPanel._W
        ph = self._clipboard_panel.sizeHint().height() or ClipboardPanel._H
        x = (cw.width() - pw) // 2
        y = cw.height() - ph - 6
        self._clipboard_panel.setGeometry(x, y, pw, ph)
        self._clipboard_panel.raise_()

    def _on_clipboard_action(self, cmd: str):
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(cmd,), daemon=True).start()

    # ────────────────────────────────────────────────────────────────────────────

    def _do_interrupt(self):
        if self.on_interrupt:
            self.on_interrupt()

    def _toggle_mute(self):
        # A deliberate press settles the question: whatever the video did, or is
        # about to do, the user has now said what they want.
        self._video_auto_muted = False
        self._browser_auto_muted = False
        self._stream_auto_muted = False
        self._set_muted(not self._muted)

    def _set_muted(self, muted: bool, note: str = ""):
        muted = bool(muted)
        if muted == self._muted:
            return
        self._muted = muted
        self.hud.muted = muted
        self._style_mute_btn()
        if muted:
            self._apply_state("MUTED")
            self._log.append_log("SYS: Microphone muted." + (f" {note}" if note else ""))
        else:
            self._apply_state("LISTENING")
            self._log.append_log("SYS: Microphone active." + (f" {note}" if note else ""))
        self.hud.update()
        if hasattr(self, "_neural_view") and hasattr(self._neural_view, "_orb"):
            self._neural_view._orb.update()

    def _style_mute_btn(self):
        self._mute_btn.set_alert(self._muted)
        self._mute_btn.setToolTip(
            "Microphone muted — click to unmute" if self._muted
            else "Microphone active — click to mute")

    def _send(self):
        txt = self._input.text().strip()
        if not txt: return
        self._input.clear()
        self._log.append_log(f"You: {txt}")
        if self._handle_neural_map_command(txt):
            return
        if self._browser_handle_text(txt):      # "Run <site> in you" → in-app browser
            return
        if self.on_text_command:
            threading.Thread(target=self.on_text_command, args=(txt,), daemon=True).start()

    def _apply_state(self, state: str):
        self._background_orb.set_state(state)
        self.hud.state    = state
        self.hud.speaking = (state == "SPEAKING")
        panel = self._news_video_panel
        if panel is not None:
            panel.set_speaking(self.hud.speaking)
        # The USD/INR graph deliberately ignores speaking/listening changes:
        # once it has data it stays until the user presses its close button.

    def _bring_to_front(self):
        self._leave_background_mode()
        if self.isMinimized():
            if self.windowState() & Qt.WindowState.WindowMaximized:
                self.showMaximized()
            else:
                self.showNormal()
        elif not self.isVisible():
            self.showMaximized()
        if hasattr(self, "hud") and hasattr(self.hud, "_tmr"):
            if not self.hud._tmr.isActive():
                self.hud._tmr.start()
        self._apply_state("LISTENING")
        self.raise_()
        self.activateWindow()
        try:
            import platform_bg
            platform_bg.bring_window_to_front(self)
        except Exception:
            pass
        QTimer.singleShot(180, self._ensure_default_workspace)

    def _wake_main_hud(self):
        was_hidden_or_min = (not self.isVisible()) or self.isMinimized()
        self._bring_to_front()
        if was_hidden_or_min:
            self.show_cinematic_opening()

    def show_background_orb(self):
        orb = self._background_orb
        if self.isVisible():
            if orb.isVisible() and not orb._hiding:
                orb.hide_animated()
            return
        if orb.isVisible() and not orb._hiding:
            orb.show_animated()          # already up: keep its reply, just surface it
            return
        orb.set_reply("")
        orb.set_transcript("")
        orb.set_state("LISTENING")
        orb.show_animated()

    def show_background_reply(self, text: str):
        self._background_orb.set_reply(text)

    def hide_background_orb(self):
        self._background_orb.hide_animated()

    def _check_config(self) -> bool:
        if not API_FILE.exists(): return False
        try:
            d = json.loads(API_FILE.read_text(encoding="utf-8"))
            from memory.config_manager import is_setup_configured
            return is_setup_configured(d)
        except Exception:
            return False

    def _show_setup(self):
        ov = SetupOverlay(self.centralWidget(), _read_full_config())
        cw = self.centralWidget()
        ow, oh = min(620, cw.width() - 24), min(540, cw.height() - 24)
        ov.setGeometry(
            (cw.width()  - ow) // 2,
            (cw.height() - oh) // 2,
            ow, oh,
        )
        ov.done.connect(self._on_setup_done)
        ov.finished.connect(self._finish_setup)
        ov.show()
        self._overlay = ov

    def _on_setup_done(self, settings: dict):
        was_ready = self._ready
        try:
            os.makedirs(CONFIG_DIR, exist_ok=True)
            data = _read_full_config()
            new_key = str(settings.get("gemini_api_key", "")).strip()
            if new_key:
                data["gemini_api_key"] = new_key
            else:
                data.pop("gemini_api_key", None)
            if settings.get("elevenlabs_api_key"):
                data["elevenlabs_api_key"] = settings["elevenlabs_api_key"]
            else:
                data.pop("elevenlabs_api_key", None)
            data["os_system"] = settings["os_system"]
            API_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
            from memory.config_manager import save_local_llm_config
            save_local_llm_config({
                "mode": settings["mode"],
                "provider": settings["provider"],
                "base_url": settings["base_url"],
                "model": settings["model"],
                "stt_engine": settings["stt_engine"],
                "vosk_model": settings["vosk_model"],
                "tts_engine": settings["tts_engine"],
                "tts_voice": settings["tts_voice"],
                "local_voice_override": settings["local_voice_override"],
                "auto_model_switching": settings["auto_model_switching"],
                "deep_daily_budget": settings["deep_daily_budget"],
                "voice_id": settings["voice_id"],
                "voice_by_model": settings["voice_by_model"],
                "tts_voice_by_engine": settings["tts_voice_by_engine"],
            })
            # Invalidate cached key in core.gemini
            try:
                from core import gemini as _core_gemini
                _core_gemini.api_key(refresh=True)
            except Exception:
                pass
            # Update model router with new key
            try:
                from model_router import router as model_router
                if new_key:
                    model_router.start_refresh()
            except Exception:
                pass
        except Exception as exc:
            self._log.append_log(f"ERR: Could not save setup: {exc}")
            return
        self._ready = True
        alerts = getattr(self, "_room_alerts", None)
        if alerts is not None:
            try:
                alerts.reload_config()
            except Exception:
                pass
        if self.on_brain_change:
            self.on_brain_change()
        if self._overlay:
            self._overlay.begin_initialising(settings)
        self._apply_state("LISTENING")
        self._assistant_name = "A.U.R.A"
        self._log.append_log(
            f"SYS: Setup saved. OS={settings['os_system'].upper()}; "
            f"mode={settings['mode'].upper()}."
        )

    def _finish_setup(self):
        if self._overlay:
            self._overlay.hide()
            self._overlay.deleteLater()
            self._overlay = None
        QTimer.singleShot(0, self._ensure_default_workspace)

# ── motion wiring: top-level windows ─────────────────────────────────────────
# (floating panels are decorated where they are defined; see "MOTION ENGINE")
_motion_window(MainWindow, close_anim=False, rise=18)   # close handled in closeEvent
_motion_window(AuraBrowserWindow,
               skip=lambda w: getattr(w, "_backend", "qt") == "edge")  # native Edge view
_motion_window(NativeStreamWindow)
_motion_window(_BrowserPopup)
_motion_window(FxGraphPanel)
# NewsVideoPanel hosts a native WebView2/WebEngine child HWND; animating
# windowOpacity (WS_EX_LAYERED) causes DWM flicker on open/close.
_motion_window(NewsVideoPanel, skip=lambda _w: True, close_anim=False)
_motion_window(_MiniBar, close_anim=False, rise=0)      # orb buttons: pure fade


class _RootShim:
    def __init__(self, app: QApplication):
        self._app = app
    def mainloop(self):
        self._app.exec()
    def protocol(self, *_):
        pass


class AuraUI:
    def __init__(
        self,
        face_path: str,
        size=None,
        show_window: bool = True,
        background_mode: bool = False,
    ):
        flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "").split()
        for flag in (
            "--enable-webgl", "--enable-unsafe-swiftshader",
            "--use-gl=angle", "--use-angle=swiftshader",
        ):
            if flag not in flags:
                flags.append(flag)
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(flags)
        self._app = QApplication.instance() or QApplication(sys.argv)
        self._app.setStyle("Fusion")
        self._app.setQuitOnLastWindowClosed(False)
        _Motion.install_app_hooks(self._app)
        self._win = MainWindow(face_path, background_mode=background_mode)
        self._win._background_stop_sig.connect(self._stop_background_request)
        self._win._background_text_sig.connect(self._submit_background_text)
        from core.confirmation import configure_confirmation_broker
        self._win._access_broker = configure_confirmation_broker(
            parent=self._win, accent_provider=lambda: C.PRI
        )
        self.on_system_control_action = None
        self.on_show_main_window = None
        self.on_wake_main_hud = None
        self.on_quit_requested = None
        if show_window:
            self._win.showMaximized()
        else:
            self._win.hud._tmr.stop()
        self.root = _RootShim(self._app)

    def show_main_window(self) -> None:
        if self.on_show_main_window is not None:
            self.on_show_main_window()
        else:
            self._win._show_window_sig.emit()

    def wake_main_hud(self) -> None:
        """Open/restore main HUD above all windows (never the background orb)."""
        cb = getattr(self, "on_wake_main_hud", None)
        if cb is not None:
            cb()
        elif hasattr(self, "_win") and self._win is not None:
            if hasattr(self._win, "_wake_hud_sig"):
                self._win._wake_hud_sig.emit()
            else:
                self._win._show_window_sig.emit()
        else:
            self.show_main_window()

    # [AURA-FEATURE: cinematic-opening]
    def show_cinematic_opening(self, on_finish: Any = None) -> None:
        if hasattr(self, "_win") and self._win:
            self._win.show_cinematic_opening(on_finish=on_finish)
        elif on_finish:
            try:
                on_finish()
            except Exception:
                pass

    def request_quit(self) -> None:
        if self.on_quit_requested is not None:
            self.on_quit_requested()
        else:
            self._app.quit()

    def show_background_orb(self) -> None:
        self._win._background_wake_sig.emit()

    def show_background_reply(self, text: str) -> None:
        self._win._background_reply_sig.emit(str(text or ""))

    def show_background_transcript(self, text: str) -> None:
        self._win._background_transcript_sig.emit(str(text or ""))

    def dismiss_background_orb(self, reason: str) -> None:
        self._win._background_dismiss_sig.emit(str(reason or "dismissed"))

    def _stop_background_request(self) -> None:
        if self._win.on_interrupt is not None:
            self._win.on_interrupt()

    def _submit_background_text(self, text: str) -> None:
        if self._win.on_text_command is not None:
            self._win._log_sig.emit(f"You: {text}")
            self._win._state_sig.emit("PROCESSING")
            threading.Thread(
                target=self._win.on_text_command, args=(text,),
                name="aura-orb-text", daemon=True,
            ).start()

    def notify_background_settings_changed(self) -> None:
        self._win._background_settings_sig.emit()

    @property
    def muted(self) -> bool:
        return self._win._muted

    @property
    def face_unlock_verified(self) -> bool:
        return bool(getattr(self._win, "_face_verified", False))

    @muted.setter
    def muted(self, v: bool):
        if v != self._win._muted:
            self._win._toggle_mute()

    @property
    def current_file(self) -> str | None:
        return self._win._drop_zone.current_file()

    @property
    def on_text_command(self):
        return self._win.on_text_command

    @on_text_command.setter
    def on_text_command(self, cb):
        self._win.on_text_command = cb

    @property
    def on_voice_text(self):
        return self._win.on_voice_text

    @on_voice_text.setter
    def on_voice_text(self, cb):
        self._win.on_voice_text = cb

    @property
    def on_remote_clicked(self):
        return self._win.on_remote_clicked

    @on_remote_clicked.setter
    def on_remote_clicked(self, cb):
        self._win.on_remote_clicked = cb

    @property
    def on_interrupt(self):
        return self._win.on_interrupt

    @on_interrupt.setter
    def on_interrupt(self, cb):
        self._win.on_interrupt = cb

    @property
    def on_voice_change(self):
        return self._win.on_voice_change

    @on_voice_change.setter
    def on_voice_change(self, cb):
        self._win.on_voice_change = cb

    @property
    def on_audio_device_change(self):
        return self._win.on_audio_device_change

    @on_audio_device_change.setter
    def on_audio_device_change(self, cb):
        self._win.on_audio_device_change = cb

    @property
    def on_brain_change(self):
        return self._win.on_brain_change

    @on_brain_change.setter
    def on_brain_change(self, cb):
        self._win.on_brain_change = cb

    def show_confirm(self, title: str, detail: str) -> None:
        """Thread-safe: raise the irreversible-action gate. Called from action
        handlers running in executor threads, so it goes through a signal."""
        self._win._confirm_sig.emit(str(title)[:120], str(detail)[:300])

    def hide_confirm(self) -> None:
        """Thread-safe: take the gate down."""
        self._win._confirm_hide_sig.emit()

    def can_use_in_app_browser(self) -> bool:
        """Thread-safe: True when at least one embedded browser backend is available."""
        return bool(
            getattr(self._win, "_ready", True)
            and self._win._has_in_app_browser()
        )

    def open_in_browser(self, target: str) -> bool:
        """Thread-safe: open a website (name, domain or URL) in the floating
        in-app browser instead of the PC's browser. Returns True when handled
        by the built-in browser, or False when embedded browser libraries are
        unavailable."""
        url, fallback, _kind = _resolve_site(target or "")
        if not url or not self.can_use_in_app_browser():
            return False
        self._win._browser_cmd_sig.emit("open", url, fallback, str(target)[:60])
        return True

    def open_local_file_in_browser(self, target: str) -> None:
        """Thread-safe local viewer entry point; remote file URLs are refused."""
        url = QUrl(str(target or ""))
        viewer_path = (
            Path(__file__).resolve().parent
            / "aura_cad" / "viewer" / "assets" / "viewer.html"
        )
        if (
            url.scheme().casefold() != "file"
            or Path(url.toLocalFile()).resolve() != viewer_path
            or not viewer_path.is_file()
        ):
            raise ValueError("The in-app browser only opens the bundled CAD viewer here.")
        self._win._browser_cmd_sig.emit(
            "open", url.toString(QUrl.ComponentFormattingOption.FullyEncoded), "",
            "CAD preview",
        )

    def run_cad_viewer_command(self, command: str) -> None:
        """Thread-safe, allowlisted command channel to the local CAD page."""
        self._win._cad_viewer_command_sig.emit(str(command or "").casefold())

    def search_in_browser(self, query: str, site: str = "google") -> bool:
        """Thread-safe: run a web search in the in-app browser. Returns True
        when handled by the built-in browser, or False when embedded browser
        libraries are unavailable."""
        key = (site or "google").strip().lower()
        tpl = _BR_SEARCH_URLS.get(key, _BR_SEARCH_URLS["google"])
        if not self.can_use_in_app_browser():
            return False
        self._win._browser_cmd_sig.emit(
            "search", tpl.format(q=quote_plus(query or "")), "", f"{query} ({key})"[:80])
        return True

    def close_browser(self) -> None:
        """Thread-safe: close the in-app browser (this also stops playback)."""
        self._win._browser_cmd_sig.emit("close", "", "", "")

    def request_earth_command(self, command: str, origin: str = "",
                              destination: str = "") -> None:
        """Thread-safe Earth controls for action handlers running off the UI thread."""
        self._win.request_earth_command(command, origin, destination)

    def get_osiris_bridge(self):
        """Return the thread-safe OSIRIS control bridge attached to EarthWidget."""
        getter = getattr(self._win, "get_osiris_bridge", None)
        return getter() if callable(getter) else None

    @property
    def get_plugins(self):
        return self._win.get_plugins

    @get_plugins.setter
    def get_plugins(self, cb):
        self._win.get_plugins = cb

    @property
    def get_plugin_settings(self):
        return self._win.get_plugin_settings

    @get_plugin_settings.setter
    def get_plugin_settings(self, cb):
        self._win.get_plugin_settings = cb

    @property
    def ptt_hold(self):
        return self._win.ptt_hold

    @ptt_hold.setter
    def ptt_hold(self, cb):
        self._win.ptt_hold = cb

    @property
    def on_push_to_talk(self):
        return self._win.on_push_to_talk

    @on_push_to_talk.setter
    def on_push_to_talk(self, cb):
        self._win.on_push_to_talk = cb

    def notify_phone_connected(self) -> None:
        self._win.notify_phone_connected()

    def set_state(self, state: str):
        self._win._state_sig.emit(state)

    @property
    def notification_store(self):
        """Thread-safe notification history used by the background readout."""
        return self._win._notification_center.store

    @property
    def system_controls_manager(self):
        """Shared UI-independent control manager for voice and panel operations."""
        return self._win.system_controls_manager

    def show_system_controls(self, page: str = "main") -> None:
        """Open the local controls panel through the Qt thread bridge."""
        self._win.show_system_controls(page)

    def close_system_controls(self) -> None:
        """Close the local controls panel through the Qt thread bridge."""
        self._win.close_system_controls()

    def handle_system_control_action(self, parameters: dict) -> str:
        """Delegate Gemini system actions to the live voice/controller owner."""
        if not callable(self.on_system_control_action):
            return "System controls are unavailable."
        return self.on_system_control_action(parameters)

    def handle_notification_command(self, action: str) -> str:
        """Queue a notification command for the Qt thread."""
        return self._win.handle_notification_command(action)

    def set_notification_reading(self, notification_id: str | None) -> None:
        """Highlight the currently spoken item through the Qt signal bridge."""
        self._win.set_notification_reading(notification_id)

    def mark_notification_read(self, notification_id: str) -> None:
        """Mark an item read through the Qt signal bridge."""
        self._win.mark_notification_read(notification_id)

    # [AURA-FEATURE: parallel-orchestration]
    def update_orchestration_monitor(self, snapshot: dict) -> None:
        """Thread-safe: update the live parallel task monitor widget."""
        self._win._orch_monitor_sig.emit(dict(snapshot))

    def set_orchestration_cancel(self, cb) -> None:
        """Bind the cancel button of the live task monitor."""
        if hasattr(self._win, "_orch_monitor"):
            self._win._orch_monitor.set_cancel_callback(cb)

    def set_orchestration_pause(self, cb) -> None:
        """Bind the pause button of the live task monitor."""
        if hasattr(self._win, "_orch_monitor"):
            self._win._orch_monitor.set_pause_callback(cb)

    def set_orchestration_resume(self, cb) -> None:
        """Bind the resume button of the live task monitor."""
        if hasattr(self._win, "_orch_monitor"):
            self._win._orch_monitor.set_resume_callback(cb)

    def write_log(self, text: str):
        self._win._log_sig.emit(text)

    def wait_for_api_key(self):
        while not self._win._ready:
            time.sleep(0.1)
        # Face unlock (only active on setups with a suitable camera) holds the
        # assistant back until the user has been recognised.
        while not self._win._face_gate.wait(0.1):
            pass

    def show_content(self, title: str, text: str):
        """Thread-safe: display content in the panel below the HUD."""
        self._win._content_sig.emit(title[:48], text[:4000])

    def show_agenda_panel(self, title: str, text: str):
        """Thread-safe: display the floating Agenda panel."""
        self._win._agenda_sig.emit(title[:48], text[:8000])

    # [AURA-FEATURE: presence-awareness]
    def show_presence_card(self, title: str, message: str, status_pill: str = "", duration_ms: int = 9000):
        """Thread-safe: show floating holographic card on the HUD."""
        self._win._presence_card_sig.emit(str(title), str(message), str(status_pill), int(duration_ms))

    def show_cad_question(self, title: str, question: str, options) -> None:
        """Thread-safe: show one CAD clarification in its floating choice card."""
        self._win._cad_question_sig.emit(
            str(title or "CAD DESIGN"),
            str(question or ""),
            list(options or []),
        )

    def hide_cad_question(self) -> None:
        self._win._cad_question_hide_sig.emit()

    def show_cad_progress(self, job_id: str, percent: int, message: str) -> None:
        """Thread-safe CAD progress update; percentages are stage estimates."""
        self._win._cad_progress_sig.emit(
            str(job_id), int(percent), str(message or ""), True
        )

    def finish_cad_progress(self, job_id: str, completed: bool = False) -> None:
        """Finish a CAD progress panel after success, failure, or cancellation."""
        if completed:
            self.show_cad_progress(job_id, 100, "Model complete — opening preview.")
        else:
            self._win._cad_progress_sig.emit(str(job_id), 0, "", False)

    def show_quiz(self, topic: str, questions, grade=None) -> None:
        """Thread-safe: put an interactive quiz on the board.

        `grade(question, given)` decides each answer — the caller supplies it
        so the marking rules live with the questions rather than being
        duplicated here. Returning None from it means "AURA should judge this
        one", which is how open answers and near-miss gap-fills are handled.

        Returns immediately: the user answers at their own pace and the
        finished result is delivered back through on_text_command.
        """
        self._win._quiz_sig.emit(str(topic or ""), list(questions or []), grade)

    def hide_quiz(self) -> None:
        """Thread-safe: clear any quiz currently on the board."""
        self._win._quiz_hide_sig.emit()

    def show_review(self, title: str, summary: str, findings, unclear=None) -> None:
        """Thread-safe: lay a document review into the panel below the HUD.

        `findings` is a list of {heading, detail, severity, quote, suggestion};
        severity is one of 'serious' / 'caution' / 'note' and decides colour
        and order here, so the caller supplies no styling of its own.
        """
        self._win._review_sig.emit(str(title or ""), str(summary or ""),
                                   list(findings or []), list(unclear or []))

    def prompt_reconfig(self):
        """Thread-safe: show the API key setup overlay (e.g. after an auth error)."""
        self._win._ready = False
        self._win._reconfig_sig.emit()

    def show_camera_frame(self, img_bytes: bytes):
        """Thread-safe: show a webcam frame in the small overlay (screen captures)."""
        self._win._camera_sig.emit(img_bytes)

    def show_video(self, source: str, title: str = "", muted: bool = True,
                   audio_source: str = "") -> None:
        """Thread-safe: play a video where the central ball normally is.

        `source` is a local file path or a direct URL. `audio_source` is an
        optional separate soundtrack URL for sites that serve picture and sound
        as two streams. It starts muted, and while its sound is on the
        microphone is closed so the assistant does not answer the film.
        """
        self._win._video_open_sig.emit(str(source or ""), str(title or ""),
                                       bool(muted), str(audio_source or ""))

    def stop_video(self) -> None:
        """Thread-safe: close the video and give the HUD back to the ball."""
        self._win._video_close_sig.emit()

    def set_video_muted(self, muted: bool) -> None:
        """Thread-safe: turn the video's sound on or off."""
        self._win._video_mute_sig.emit(bool(muted))

    def video_is_playing(self) -> bool:
        return bool(self._win.video_is_playing())

    def set_audio_level(self, level: float) -> None:
        """Thread-safe: feed the live output loudness (0.0–1.0) to the HUD so
        the central ball pulses with the assistant's voice."""
        try:
            self._win.hud.set_audio_level(level)
        except Exception:
            pass

    def push_visemes(self, frames, hop: float, at: float) -> None:
        """Thread-safe: schedule per-frame loudness, timed to when the audio
        will actually sound. See HudCanvas.push_visemes()."""
        try:
            self._win.hud.push_visemes(frames, hop, at)
        except Exception:
            pass

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        """Accepted for compatibility; the central ball has no eyes."""
        try:
            self._win.hud.glance(dx, dy, hold)
        except Exception:
            pass

    def start_camera_stream(self) -> None:
        """Thread-safe: start live camera feed in the full HUD area."""
        self._win.start_camera_stream()

    def stop_camera_stream(self) -> None:
        """Thread-safe: stop the live camera feed."""
        self._win.stop_camera_stream()

    # [AURA-FEATURE: advanced-vision]
    def show_vision_indicator(self, mode: str, active: bool) -> None:
        """Thread-safe: show or hide the pulsing live capture HUD pill."""
        self._win._vision_indicator_sig.emit(str(mode or ""), bool(active))

    def update_vision_session(self, snapshot: dict) -> None:
        """Thread-safe: update HUD pill with autonomous vision computer-use state."""
        self._win._vision_session_sig.emit(dict(snapshot or {}))

    def show_vision_result(self, title: str, text: str, image_hash: str = "") -> None:
        """Thread-safe: display vision output with Copy / Save as note / Follow-up."""
        self._win._vision_result_sig.emit(str(title or "VISION")[:48], str(text or "")[:12000], str(image_hash or ""))

    def confirm_vision_preview(self, img_bytes: bytes, label: str, timeout_s: float = 30.0) -> bool:
        """Thread-safe: show capture thumbnail with Cancel before sending."""
        ev = threading.Event()
        state: dict = {"approved": False, "event": ev}
        self._win._vision_preview_sig.emit(bytes(img_bytes), str(label or "Capture"), state)
        if not ev.wait(timeout_s):
            return False
        return bool(state.get("approved", False))

    def pause_room_watch(self) -> None:
        """Thread-safe: briefly release the camera for a one-off capture."""
        self._win.pause_room_watch()

    def resume_room_watch(self) -> None:
        """Thread-safe: resume the always-on room watch."""
        self._win.resume_room_watch()

    def set_camera_paused(self, paused: bool) -> None:
        """Thread-safe: pause or resume all camera access (Pause Listening)."""
        flag = bool(paused)
        set_camera_paused(flag)
        if flag:
            self._win._cam_stop.set()
            self._win._room_halt(0.0)
        self._win._camera_paused_sig.emit(flag)

    @property
    def assistant_name(self) -> str:
        return self._win._assistant_name

    def start_speaking(self):
        self.set_state("SPEAKING")

    def stop_speaking(self):
        if not self.muted:
            self.set_state("LISTENING")

    def show_learning_dialog(self) -> None:
        """Thread-safe: open the Adaptive Intelligence review dialog."""
        self._win._learning_sig.emit()

    def toggle_learning_mode(self) -> None:
        """Thread-safe: toggle the Learning Mode setting."""
        self._win._toggle_learning_mode()