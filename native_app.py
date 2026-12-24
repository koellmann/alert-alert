"""Alert! Alert! — native PySide6 app (no Flask, no QtWebEngine, no HTML/JS).

A native Qt Widgets clip tool for streamers: load a source (URL via yt-dlp, or a
local file), preview it natively (QMediaPlayer + QVideoWidget/QGraphicsVideoItem
— H.264 decoded by the OS, no WebM proxy), set an aspect-locked crop + in/out
trim, and export a square alert clip with ffmpeg.

The heavy pipeline (yt-dlp profiles/retries, ffprobe, ffmpeg location, tool
discovery) is imported unchanged from the existing modules; only the UI and the
direct ffmpeg export are new here.

Run: python native_app.py
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from PySide6.QtCore import (
    Qt, QThread, Signal, QUrl, QRectF, QPointF, QSizeF, QTimer, QPoint, QRect,
    QPropertyAnimation, QEasingCurve, QVariantAnimation, QSize,
)
from PySide6.QtGui import (
    QColor, QPen, QBrush, QPainter, QAction, QPixmap, QIcon, QPainterPath, QRegion, QRadialGradient,
    QLinearGradient,
)
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLineEdit, QPushButton, QLabel, QFileDialog, QSlider, QButtonGroup,
    QGraphicsView, QGraphicsScene, QGraphicsRectItem, QGraphicsPixmapItem, QProgressBar, QFrame,
    QListWidget, QListWidgetItem, QGraphicsDropShadowEffect, QScrollArea,
)
from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput, QMediaDevices
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem

from app import (
    DOWNLOADS_DIR, YTDLP, FFMPEG, FFPROBE, FFMPEG_DIR, run_subprocess,
    probe_media_file, is_youtube_url, has_deno_runtime, get_env, get_output_dir,
    set_output_dir, download_separate_audio, INTERNAL_DIR, _missing_tool_error, is_writable_dir,
)
from ytdlp import build_ytdlp_profiles, explain_download_error, run_ytdlp_with_retries

# Colours come from the app icon: amber on night navy. Amber marks only what is
# selected or what to press next.
ACCENT, ACCENT_HI, ACCENT_LO = "#FFB547", "#FFC876", "#E89F33"
BG, PANEL, RAISED, HOVER = "#0D1521", "#121D2B", "#1B2939", "#26374B"
WELL, LINE, PICKED = "#080E17", "#2A3B50", "#2B2F33"
TEXT, MUTED, DIM, INK = "#EEF3FA", "#A3B3C7", "#74879E", "#0D1521"
GOOD, BAD = "#8FD9A8", "#FF9C8C"
WAVE = "#8FA6C0"
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SAMPLE_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"  # sample clip to try without your own

# label -> aspect ratio (w/h); None = free/original
RATIOS = {
    "Original": None, "1:1": 1 / 1, "16:9": 16 / 9, "9:16": 9 / 16,
    "4:3": 4 / 3, "3:4": 3 / 4, "21:9": 21 / 9,
}


def probe_dimensions(path):
    """Return (width, height, duration_seconds) as the clip is shown on screen.

    Phones store vertical video sideways plus a rotation flag, and ffmpeg applies
    that flag before the crop filter runs, so the sides swap here as well."""
    try:
        r = run_subprocess(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_streams", "-show_format", str(path)], timeout=20)
        info = json.loads(r.stdout or "{}")
        vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                   and not s.get("disposition", {}).get("attached_pic")), {})
        w = int(vs.get("width", 0) or 0)
        h = int(vs.get("height", 0) or 0)
        turn = next((int(d["rotation"]) for d in vs.get("side_data_list", []) if "rotation" in d), 0)
        if turn % 180:
            w, h = h, w
        return w, h, _picture_seconds(vs) or float(info.get("format", {}).get("duration", 0) or 0)
    except Exception:
        return 0, 0, 0.0


def export_fps(path):
    """The steady frame rate to export at: the source's own, 60 at most."""
    r = run_subprocess([FFPROBE, "-v", "quiet", "-print_format", "json", "-select_streams", "v:0",
                        "-show_entries", "stream=r_frame_rate,avg_frame_rate", str(path)], timeout=20)
    streams = json.loads(r.stdout or "{}").get("streams") or [{}]
    for key in ("r_frame_rate", "avg_frame_rate"):  # the first one is a tick rate in some files
        num, _, den = streams[0].get(key, "").partition("/")
        if num.isdigit() and den.isdigit() and int(den) and 1 <= int(num) / int(den) <= 121:
            return streams[0][key] if int(num) / int(den) <= 60 else "60"
    return "30"


def _picture_seconds(stream):
    """Length of the picture track. The file length also counts sound that runs on
    after the last frame, and a trim into that part would export short."""
    if stream.get("duration"):
        return float(stream["duration"])
    tag = stream.get("tags", {}).get("DURATION", "")   # Matroska/WebM: 00:00:18.933000000
    if tag.count(":") == 2:
        hours, minutes, seconds = tag.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return 0.0


# ──────────────────────────────────────────────────────────────────────
# Crop overlay
# ──────────────────────────────────────────────────────────────────────
class CropItem(QGraphicsRectItem):
    """An aspect-lockable, draggable, resizable crop rectangle whose rect() is
    in source-pixel coordinates (the scene is sized to the source video)."""

    HANDLE = 5   # drawn handle half-size, in screen px
    GRAB = 11    # half-size of the area that catches the mouse, in screen px

    def __init__(self, on_change=None):
        super().__init__()
        self.setAcceptHoverEvents(True)
        self.setPen(QPen(QColor(ACCENT), 0))  # cosmetic (0-width) pen
        self.setBrush(QBrush(Qt.transparent))
        self.setZValue(10)
        self._bounds = QRectF(0, 0, 0, 0)   # source frame rect
        self._ratio = None                  # locked aspect (w/h) or None
        self._drag_mode = None              # 'move' | corner/edge id | None
        self._press_scene = QPointF()
        self._press_rect = QRectF()
        self._on_change = on_change

    # --- geometry helpers ---
    def set_bounds(self, w, h):
        self._bounds = QRectF(0, 0, w, h)

    def _scene_px(self, px):
        """Screen pixels in scene units, so handles look the same on any source."""
        views = self.scene().views() if self.scene() else []
        zoom = views[0].transform().m11() if views else 1.0
        return px / max(zoom, 1e-6)

    def _handles(self, half):
        r = self.rect()
        s = self._scene_px(half)
        pts = {
            "tl": r.topLeft(), "tr": r.topRight(), "bl": r.bottomLeft(), "br": r.bottomRight(),
            "t": QPointF(r.center().x(), r.top()), "b": QPointF(r.center().x(), r.bottom()),
            "l": QPointF(r.left(), r.center().y()), "rt": QPointF(r.right(), r.center().y()),
        }
        return {k: QRectF(p.x() - s, p.y() - s, 2 * s, 2 * s) for k, p in pts.items()}

    def boundingRect(self):
        s = self._scene_px(self.GRAB)
        return self.rect().adjusted(-s, -s, s, s)

    def paint(self, painter, option, widget=None):
        painter.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect()
        pen = QPen(QColor(ACCENT))
        pen.setCosmetic(True)
        pen.setWidth(2)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(r)
        # rule-of-thirds guides
        thin = QPen(QColor(255, 255, 255, 60)); thin.setCosmetic(True)
        painter.setPen(thin)
        for i in (1, 2):
            x = r.left() + r.width() * i / 3
            y = r.top() + r.height() * i / 3
            painter.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            painter.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
        # handles
        painter.setPen(QPen(QColor(ACCENT), 0))
        painter.setBrush(QBrush(QColor(ACCENT)))
        for hr in self._handles(self.HANDLE).values():
            painter.drawRoundedRect(hr, hr.width() / 4, hr.width() / 4)

    # --- interaction ---
    def _hit(self, pos):
        for name, hr in self._handles(self.GRAB).items():
            if hr.contains(pos):
                return name
        if self.rect().contains(pos):
            return "move"
        return None

    def hoverMoveEvent(self, event):
        name = self._hit(event.pos())
        cursors = {
            "tl": Qt.SizeFDiagCursor, "br": Qt.SizeFDiagCursor,
            "tr": Qt.SizeBDiagCursor, "bl": Qt.SizeBDiagCursor,
            "t": Qt.SizeVerCursor, "b": Qt.SizeVerCursor,
            "l": Qt.SizeHorCursor, "rt": Qt.SizeHorCursor, "move": Qt.SizeAllCursor,
        }
        self.setCursor(cursors.get(name, Qt.ArrowCursor))
        super().hoverMoveEvent(event)

    def mousePressEvent(self, event):
        self._drag_mode = self._hit(event.pos())
        self._press_scene = event.scenePos()
        self._press_rect = QRectF(self.rect())
        event.accept()

    def mouseMoveEvent(self, event):
        if not self._drag_mode:
            return
        delta = event.scenePos() - self._press_scene
        r = QRectF(self._press_rect)
        if self._drag_mode == "move":
            r.translate(delta)
            r = self._clamp_move(r)
        else:
            r = self._resize(r, self._drag_mode, delta)
        self.prepareGeometryChange()
        self.setRect(r)
        if self._on_change:
            self._on_change()
        event.accept()

    def mouseReleaseEvent(self, event):
        self._drag_mode = None
        event.accept()

    def _clamp_move(self, r):
        b = self._bounds
        if r.left() < b.left():
            r.moveLeft(b.left())
        if r.top() < b.top():
            r.moveTop(b.top())
        if r.right() > b.right():
            r.moveRight(b.right())
        if r.bottom() > b.bottom():
            r.moveBottom(b.bottom())
        return r

    def _resize(self, r, mode, delta):
        b = self._bounds
        small = max(16, b.width() * 0.05)
        left, right = mode in ("l", "tl", "bl"), mode in ("rt", "tr", "br")
        top, bottom = mode in ("t", "tl", "tr"), mode in ("b", "bl", "br")
        if not self._ratio:
            if left:
                r.setLeft(max(b.left(), min(r.left() + delta.x(), r.right() - small)))
            if right:
                r.setRight(min(b.right(), max(r.right() + delta.x(), r.left() + small)))
            if top:
                r.setTop(max(b.top(), min(r.top() + delta.y(), r.bottom() - small)))
            if bottom:
                r.setBottom(min(b.bottom(), max(r.bottom() + delta.y(), r.top() + small)))
            return r
        # Locked shape: the opposite side stays put, and the width is limited by the
        # room on both axes so the box can never leave the picture or lose its shape.
        cx, cy = r.center().x(), r.center().y()
        if left or right:
            w = r.width() + (-delta.x() if left else delta.x())
        else:
            w = (r.height() + (-delta.y() if top else delta.y())) * self._ratio
        room_w = (r.right() - b.left()) if left else (b.right() - r.left()) if right \
            else 2 * min(cx - b.left(), b.right() - cx)
        room_h = (r.bottom() - b.top()) if top else (b.bottom() - r.top()) if bottom \
            else 2 * min(cy - b.top(), b.bottom() - cy)
        w = max(small, min(w, room_w, room_h * self._ratio))
        h = w / self._ratio
        x = r.right() - w if left else r.left() if right else cx - w / 2
        y = r.bottom() - h if top else r.top() if bottom else cy - h / 2
        return QRectF(x, y, w, h)

    def apply_ratio(self, ratio, zoom=1.0, center=None):
        """Set the crop to `ratio`, scaled by zoom (0.1..1.0), around `center`
        (default: the middle of the picture)."""
        self._ratio = ratio
        b = self._bounds
        w, h = b.width(), b.height()
        if ratio is not None:
            w, h = (h * ratio, h) if w / h > ratio else (w, w / ratio)
        w *= zoom; h *= zoom
        c = center or b.center()
        self._set(self._clamp_move(QRectF(c.x() - w / 2, c.y() - h / 2, w, h)))

    def nudge(self, dx, dy):
        """Move by a fraction of the picture size (keyboard control)."""
        r = QRectF(self.rect())
        r.translate(dx * self._bounds.width(), dy * self._bounds.height())
        self._set(self._clamp_move(r))

    def _set(self, r):
        self.prepareGeometryChange()
        self.setRect(r)
        if self._on_change:
            self._on_change()

    def crop_px(self):
        """Return integer (x, y, w, h) clamped to source bounds for ffmpeg."""
        r = self.rect().intersected(self._bounds)
        x = max(0, int(round(r.left())))
        y = max(0, int(round(r.top())))
        w = int(round(r.width()))
        h = int(round(r.height()))
        w = max(2, min(w, int(self._bounds.width()) - x))
        h = max(2, min(h, int(self._bounds.height()) - y))
        # even dimensions for yuv420p
        w -= w % 2; h -= h % 2
        return x, y, w, h


class CropView(QGraphicsView):
    """Shows the video with the crop overlay and dims the area outside the crop."""

    def __init__(self):
        super().__init__()
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setFocusPolicy(Qt.NoFocus)  # the arrow keys belong to the player, not to scrolling
        self.setStyleSheet(f"background:{WELL}; border:none; border-radius:8px;")
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.video_item = QGraphicsVideoItem()
        self._scene.addItem(self.video_item)
        self.image_item = QGraphicsPixmapItem(); self.image_item.setZValue(5); self.image_item.hide()
        self._scene.addItem(self.image_item)
        self.crop = CropItem(on_change=self.viewport().update)
        self._scene.addItem(self.crop)
        self._w = self._h = 0
        self._still = False

    def _still_frame(self):
        side = min(self._w, self._h)
        return QRectF((self._w - side) / 2, (self._h - side) / 2, side, side)

    def show_image(self, path):
        """Preview a still-image override as the square that gets exported, or
        revert to the video. The crop box does not apply to a still."""
        pm = QPixmap(str(path)) if path and self._w else QPixmap()
        self._still = not pm.isNull()
        if self._still:
            f = self._still_frame()
            side = int(f.width())
            pm = pm.scaled(side, side, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
            self.image_item.setPixmap(pm.copy((pm.width() - side) // 2, (pm.height() - side) // 2, side, side))
            self.image_item.setOffset(f.topLeft())
        self.image_item.setVisible(self._still)
        self.video_item.setVisible(not self._still)
        self.crop.setVisible(not self._still)
        self.viewport().update()

    def set_source_size(self, w, h):
        self._w, self._h = w, h
        self.video_item.setSize(QSizeF(w, h))
        m = max(w, h) * 0.05
        self._scene.setSceneRect(-m, -m, w + 2 * m, h + 2 * m)
        self.crop.set_bounds(w, h)
        self.crop.apply_ratio(None, 1.0)
        self.fit()

    def fit(self):
        if self._w and self._h:
            m = max(self._w, self._h) * 0.012   # room for the handles on the edge
            self.fitInView(QRectF(-m, -m, self._w + 2 * m, self._h + 2 * m), Qt.KeepAspectRatio)
            self.crop.prepareGeometryChange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()

    def drawForeground(self, painter, rect):
        # dim everything in the video frame except the crop hole
        if not self._w or self._still:
            return
        frame = QRectF(0, 0, self._w, self._h)
        crop = self.crop.rect().intersected(frame)
        painter.setBrush(QColor(6, 11, 18, 165))
        painter.setPen(Qt.NoPen)
        # four bands around the crop
        painter.drawRect(QRectF(frame.left(), frame.top(), frame.width(), crop.top() - frame.top()))
        painter.drawRect(QRectF(frame.left(), crop.bottom(), frame.width(), frame.bottom() - crop.bottom()))
        painter.drawRect(QRectF(frame.left(), crop.top(), crop.left() - frame.left(), crop.height()))
        painter.drawRect(QRectF(crop.right(), crop.top(), frame.right() - crop.right(), crop.height()))


# ──────────────────────────────────────────────────────────────────────
# Workers
# ──────────────────────────────────────────────────────────────────────
class Cancelled(Exception):
    pass


class _Finished:
    """What run_ytdlp_with_retries needs from a finished process."""
    def __init__(self, returncode, stderr):
        self.returncode, self.stderr = returncode, stderr


class ToolWorker(QThread):
    """A worker that runs one external tool at a time and can stop it."""
    STALL_S = 120  # no output at all for this long means the tool hangs

    def __init__(self):
        super().__init__()
        self._proc = None
        self._cancelled = False

    def cancel(self):
        self._cancelled = True
        self._kill()

    def _kill(self):
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        if sys.platform == "win32":  # yt-dlp.exe runs its real work in a child process
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            proc.kill()

    def run_tool(self, cmd, on_line=None, timeout=None):
        """Run cmd to its end, pass every output line to on_line, and return the
        exit code plus the output. Raises Cancelled after cancel()."""
        if self._cancelled:
            raise Cancelled()
        kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL,
                  "text": True, "encoding": "utf-8", "errors": "replace", "env": get_env()}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            self._proc = proc = subprocess.Popen(cmd, **kwargs)
        except FileNotFoundError:
            raise _missing_tool_error(cmd)
        if self._cancelled:
            self._kill()
        stalled = threading.Event()

        def stop_stalled():
            stalled.set()
            self._kill()

        lines, timer = [], None
        try:
            while True:
                timer = threading.Timer(timeout or self.STALL_S, stop_stalled)
                timer.daemon = True
                timer.start()
                line = proc.stdout.readline()
                timer.cancel()
                if not line:
                    break
                line = line.strip()
                if line and not (on_line and on_line(line)):
                    lines.append(line)
        finally:
            timer.cancel()
        code = proc.wait()
        if self._cancelled:
            raise Cancelled()
        if stalled.is_set():
            lines.append("ERROR: stopped responding")
        return _Finished(code, "\n".join(lines))


class DownloadWorker(ToolWorker):
    progress = Signal(str)
    finished_ok = Signal(str, str)  # (path, title)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, url):
        super().__init__()
        self.url = url

    def _on_line(self, line):
        m = re.match(r"\[download\]\s+(\d+)(?:\.\d+)?% of", line)
        if m:
            self.progress.emit(f"Downloading… {m.group(1)}%")
        return bool(m)

    def run(self):
        job_dir = DOWNLOADS_DIR / uuid.uuid4().hex
        try:
            job_dir.mkdir(parents=True, exist_ok=True)
            self._download(job_dir)
            return
        except Cancelled:
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(explain_download_error(str(e), self.url))
        shutil.rmtree(job_dir, ignore_errors=True)

    def _download(self, job_dir):
        template = str(job_dir / "clip.%(ext)s")
        title_file = job_dir / "title.txt"

        def build_cmd(profile, use_sections):
            cmd = [YTDLP, "--no-playlist", "--force-ipv4", "-f", profile["format"],
                   "--retries", "5", "--fragment-retries", "5", "-o", template,
                   "--newline", "--progress",
                   "--print-to-file", "%(title)s", str(title_file)]  # capture real title
            if profile.get("sort"):
                cmd += ["-S", profile["sort"]]
            cmd += profile.get("extra", [])
            if FFMPEG_DIR:
                cmd += ["--ffmpeg-location", FFMPEG_DIR]
            cmd.append(self.url)
            return cmd

        profiles = build_ytdlp_profiles("video", youtube=is_youtube_url(self.url), has_deno=has_deno_runtime())

        def on_attempt(i, total, profile, _s):
            self.progress.emit("Looking for the video…" if i == 1 else f"Trying another way ({i} of {total})…")

        ok, output, err = run_ytdlp_with_retries(
            job_dir, file_glob="clip.*", build_cmd=build_cmd, profiles=profiles,
            section_modes=[False],
            run_subprocess=lambda cmd, timeout: self.run_tool(cmd, self._on_line),
            default_error="Download failed", on_attempt=on_attempt, clean_first_attempt=False)
        files = list(job_dir.glob("clip.*"))
        if not ok or not files:
            raise RuntimeError(output or err)
        self.progress.emit("Checking the file…")
        probe = probe_media_file(files[0])
        if not probe["ok"] or not probe["has_video"]:
            raise RuntimeError("There is no video in this post")
        try:
            title = title_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
        except (OSError, IndexError):
            title = ""
        self.finished_ok.emit(str(files[0]), title)


def safe_output_stem(name):
    """Sanitize a user-typed output name into a safe filename stem (no extension,
    no path separators or reserved chars). Returns "" if nothing usable remains."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    raw = raw.replace("\\", "/").split("/")[-1]  # last component only — no path traversal
    cleaned = re.sub(r'[<>:"/|?*\x00-\x1f]', "", raw).strip(" .")
    cleaned = re.sub(r'\.(mp4|mov|mkv|webm|avi)$', "", cleaned, flags=re.I).strip()
    return cleaned[:60].rstrip(" .")


def fade_gain(sec, trim_in, trim_out, a_in, a_out):
    """Linear audio-fade multiplier (0..1) at playback time `sec`, matching the
    export afade in/out lengths (seconds; 0 = off). Lets the preview sound like
    the exported file will."""
    length = max(0.0, trim_out - trim_in)
    t = sec - trim_in
    g = 1.0
    if a_in and a_in > 0 and t < a_in:
        g = min(g, t / a_in)
    if a_out and a_out > 0 and t > length - a_out:
        g = min(g, (length - t) / a_out)
    return max(0.0, min(1.0, g))


def build_export_cmd(src, out, crop, trim, out_size, crf, normalize,
                     end_buffer=0, audio_src=None, image_src=None,
                     afade_in=0.0, afade_out=0.0, vfade_in=0.0, vfade_out=0.0, fps="30"):
    """Construct the ffmpeg export command. Pure function (unit-testable).

    audio_src: replace the clip's audio with this file (separate-audio override).
    image_src: use this still image as the visual (cover-scaled), keeping audio
               from the clip (static-image override). Crop is ignored for images.
    afade_in/afade_out: audio fade-in / fade-out length in seconds (0 = off).
    vfade_in/vfade_out: visual fade-from-black / fade-to-black length in seconds
                        (0 = off). Start/end and audio/visual are all independent.
    fps: steady output frame rate. A trim rarely falls exactly on a frame, and
         phone and screen recordings space their frames unevenly; at a steady rate
         the picture still starts at 0 and ends on time.
    """
    x, y, w, h = crop
    start, end = trim
    trim_len = max(0.05, end - start)
    total = trim_len + (end_buffer or 0)
    cmd = [FFMPEG, "-y"]

    # --- video input (input 0) ---
    if image_src:
        # An animated GIF has its own reader, which knows -ignore_loop but not -loop.
        loop = ["-ignore_loop", "0"] if str(image_src).lower().endswith(".gif") \
            else ["-loop", "1", "-framerate", "30"]
        cmd += [*loop, "-t", f"{total:.3f}", "-i", str(image_src)]
        vf = (f"fps=30,tpad=stop_mode=clone:stop_duration=0.5,trim=end={total:.3f},scale={out_size}:{out_size}:force_original_aspect_ratio=increase:out_range=tv,"
              f"crop={out_size}:{out_size},setsar=1")
    else:
        cmd += ["-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(src)]
        # Freeze the last frame for the end buffer (audio ends naturally — tpad+apad
        # deadlocks ffmpeg). The extra half second is cut again by trim.
        vf = (f"fps=fps={fps}:start_time=0,"
              f"tpad=stop_mode=clone:stop_duration={(end_buffer or 0) + 0.5},trim=end={total:.3f},"
              f"crop={w}:{h}:{x}:{y},"
              f"scale={out_size}:{out_size}:force_original_aspect_ratio=decrease:out_range=tv,"
              f"pad={out_size}:{out_size}:(ow-iw)/2:(oh-ih)/2:black,setsar=1")

    # Visual fade from/to black over the full output length (incl. end buffer).
    # A fade longer than the clip is shortened to fit instead of being dropped.
    vfade_in, vfade_out = min(vfade_in or 0, total), min(vfade_out or 0, total)
    afade_in, afade_out = min(afade_in or 0, trim_len), min(afade_out or 0, trim_len)
    if vfade_in > 0:
        vf += f",fade=t=in:st=0:d={float(vfade_in)}"
    if vfade_out > 0:
        vf += f",fade=t=out:st={total - float(vfade_out):.3f}:d={float(vfade_out)}"

    # --- audio input ---
    if audio_src:
        cmd += ["-t", f"{trim_len:.3f}", "-i", str(audio_src)]
        a_idx = 1
    elif image_src:
        cmd += ["-ss", f"{start:.3f}", "-to", f"{end:.3f}", "-i", str(src)]
        a_idx = 1
    else:
        a_idx = 0

    af = []
    if normalize:
        # loudnorm works in 100 ms blocks and rounds the length up to a full one
        af.append(f"loudnorm=I=-16:TP=-1.5:LRA=11,atrim=end={trim_len:.3f}")
    if afade_in > 0:
        af.append(f"afade=t=in:st=0:d={float(afade_in)}")
    if afade_out > 0:
        af.append(f"afade=t=out:st={trim_len - float(afade_out):.3f}:d={float(afade_out)}")

    cmd += ["-map", "0:v:0", "-map", f"{a_idx}:a:0?", "-vf", vf]
    if af:
        cmd += ["-af", ",".join(af)]
    cmd += ["-c:v", "libx264", "-crf", str(crf), "-preset", "veryfast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-ar", "48000",  # loudnorm hands over 192 kHz, which AAC would store as 96 kHz
            "-movflags", "+faststart"]
    if image_src:
        cmd += ["-t", f"{total:.3f}"]  # bound the looped image
    cmd += [str(out)]
    return cmd


def explain_export_error(output):
    """Turn ffmpeg output into plain sentences that say what to do."""
    s = (output or "").lower()
    if "no space left on device" in s or "not enough space" in s:
        return "The disk is full. Free some space or pick another save folder in the App menu."
    if "permission denied" in s or "access is denied" in s:
        return "Can't write to the save folder. Pick another one with App > Set save folder."
    if "was not found. open" in s:
        return "FFmpeg isn't installed yet. Open App > Check dependencies to install it."
    if "no such file or directory" in s:
        return "The clip, sound or picture file was moved or deleted. Add it again."
    if "invalid data found" in s or "could not find codec" in s or "moov atom not found" in s:
        return "One of the files is damaged or in a format FFmpeg can't read. Try another file."
    return "FFmpeg couldn't make this clip. Try a different trim, or add the file again."


class ExportWorker(ToolWorker):
    progress = Signal(int)
    finished_ok = Signal(str)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, src, out, crop, trim, out_size, crf, normalize,
                 end_buffer=0, audio_src=None, image_src=None,
                 afade_in=0.0, afade_out=0.0, vfade_in=0.0, vfade_out=0.0):
        super().__init__()
        self.args = (src, out, crop, trim, out_size, crf, normalize,
                     end_buffer, audio_src, image_src,
                     afade_in, afade_out, vfade_in, vfade_out)

    def run(self):
        (src, out, crop, trim, out_size, crf, normalize,
         end_buffer, audio_src, image_src,
         afade_in, afade_out, vfade_in, vfade_out) = self.args
        out = Path(out)
        part = out.with_name(f"{out.stem}.part.mp4")  # a stopped export never looks finished
        cmd = build_export_cmd(src, part, crop, trim, out_size, crf, normalize,
                               end_buffer, audio_src, image_src,
                               afade_in, afade_out, vfade_in, vfade_out, export_fps(src))
        cmd[1:1] = ["-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]
        total = max(0.001, trim[1] - trim[0]) + (end_buffer or 0)

        def on_line(line):
            if line.startswith("out_time_us="):  # out_time_ms holds microseconds as well
                val = line.split("=", 1)[1]
                if val.isdigit():
                    self.progress.emit(min(99, int(int(val) / 1_000_000 / total * 100)))
            return re.match(r"[a-z_0-9]+=", line) is not None

        try:
            done = self.run_tool(cmd, on_line)
            if done.returncode != 0:
                print(f"[export] {done.stderr}")
                raise RuntimeError(done.stderr)
            os.replace(part, out)
            self.progress.emit(100)
            self.finished_ok.emit(str(out))
            return
        except Cancelled:
            self.cancelled.emit()
        except Exception as e:
            self.failed.emit(explain_export_error(str(e)))
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass


class WaveformWorker(QThread):
    """Render the clip's audio waveform to a PNG via ffmpeg showwavespic. Emits an
    empty path when the clip has no sound."""
    done = Signal(str)

    def __init__(self, src, out):
        super().__init__()
        self.src, self.out = src, out

    def run(self):
        try:
            run_subprocess([FFMPEG, "-y", "-i", str(self.src), "-filter_complex",
                            "aformat=channel_layouts=mono,"
                            f"showwavespic=s=2400x240:colors={WAVE}:scale=sqrt",
                            "-frames:v", "1", str(self.out)], timeout=60)
        except Exception:
            pass
        self.done.emit(str(self.out) if Path(self.out).exists() else "")


class AudioWorker(QThread):
    """Download a separate audio source from a URL (reuses the existing helper)."""
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, url):
        super().__init__()
        self.url = url

    def run(self):
        try:
            job_dir = DOWNLOADS_DIR / ("aud_" + uuid.uuid4().hex)
            job_dir.mkdir(parents=True, exist_ok=True)
            path = download_separate_audio(job_dir, self.url, 0, 0)
            if path and Path(path).exists():
                self.done.emit(str(path))
            else:
                self.failed.emit("There's no sound at that link.")
        except Exception as e:
            self.failed.emit(explain_download_error(str(e), self.url))


def explain_install_error(err):
    s = str(err).lower()
    if "checksum" in s:
        return "The download didn't match its publisher's checksum, so nothing was installed. Try again later."
    if "no space left" in s or "not enough space" in s:
        return "The disk is full. Free some space, then try again."
    if "being used by another process" in s or "access is denied" in s or "permission denied" in s:
        return "The old copy is still in use. Let downloads and exports finish, then try again."
    if isinstance(err, OSError):  # URLError, timeouts and dropped connections
        return "Couldn't reach the download server. Check your internet connection, then try again."
    return "The install didn't work. Try again, or install FFmpeg and yt-dlp yourself."


class DepsInstallWorker(QThread):
    """Download + install the missing third-party tools, with byte-progress.

    Only runs AFTER the user has clicked "Download & Install" in the consent
    panel. Installs only the specific tools reported missing, then refreshes
    both app.py's globals and this module's stale module-globals so the other
    workers (DownloadWorker, ExportWorker, probe_dimensions, …) pick up the
    freshly installed paths.
    """
    # tool_name, downloaded_bytes, total_bytes (total 0 => indeterminate)
    progress = Signal(str, int, int)
    status = Signal(str)
    finished_ok = Signal()
    failed = Signal(str)

    def cancel(self):
        self._cancelled = True

    def __init__(self, missing):
        super().__init__()
        self._cancelled = False
        # missing: set/list of canonical names from run_deps_check
        self.missing = set(missing)

    def run(self):
        import app
        try:
            need_ffmpeg = bool({"ffmpeg", "ffprobe"} & self.missing)
            need_ytdlp = "yt-dlp" in self.missing

            if need_ffmpeg:
                self.status.emit("Downloading FFmpeg…")

                def ff_cb(done, total):
                    self._check()
                    self.progress.emit("Downloading FFmpeg…", done, total)

                app._install_ffmpeg_windows(progress_cb=ff_cb)
                self.status.emit("Installing FFmpeg…")

            if need_ytdlp:
                self.status.emit("Downloading yt-dlp…")

                def yt_cb(done, total):
                    self._check()
                    self.progress.emit("Downloading yt-dlp…", done, total)

                app._install_ytdlp_windows(progress_cb=yt_cb)
                self.status.emit("Installing yt-dlp…")

            # Refresh app.py's globals, then this module's STALE module-globals so
            # the workers that captured FFMPEG/FFPROBE/YTDLP/FFMPEG_DIR at import
            # time use the newly installed paths.
            app.refresh_tool_paths()
            g = globals()
            g["FFMPEG"] = app.FFMPEG
            g["FFPROBE"] = app.FFPROBE
            g["YTDLP"] = app.YTDLP
            g["FFMPEG_DIR"] = app.FFMPEG_DIR

            # Verify the tools are actually present now.
            results = app.run_deps_check(force=True)
            still_missing = [n for n in ("ffmpeg", "ffprobe", "yt-dlp")
                             if not results.get(n, {}).get("installed")]
            if still_missing:
                self.failed.emit("Still missing after the install: " + ", ".join(still_missing) + ".")
                return
            self.finished_ok.emit()
        except Exception as e:
            self.failed.emit(explain_install_error(e))

    def _check(self):
        if self._cancelled:
            raise Cancelled()


class DepInstallWorker(QThread):
    """Download + install the requested tools (only after explicit user consent),
    reporting progress. Refreshes tool paths in BOTH app and this module."""
    progress = Signal(int, str)
    done = Signal(bool, str)

    def __init__(self, tools):
        super().__init__()
        self.tools = list(tools)  # subset of {"ffmpeg", "yt-dlp"}

    def run(self):
        import app
        try:
            n = max(1, len(self.tools))
            for i, tool in enumerate(self.tools):
                base = int(i / n * 100)
                span = max(1, int(100 / n))

                def cb(downloaded, total, base=base, span=span, tool=tool):
                    pct = base + (int(downloaded / total * span) if total else 0)
                    self.progress.emit(min(99, pct), f"Downloading {tool}…")

                if tool == "ffmpeg":
                    app._install_ffmpeg_windows(progress_cb=cb)
                elif tool == "yt-dlp":
                    app._install_ytdlp_windows(progress_cb=cb)
            app.refresh_tool_paths()
            g = globals()
            g["FFMPEG"] = app.FFMPEG; g["FFPROBE"] = app.FFPROBE
            g["YTDLP"] = app.YTDLP; g["FFMPEG_DIR"] = app.FFMPEG_DIR
            results = app.run_deps_check(force=True)
            missing = app._required_missing(results)
            self.progress.emit(100, "Done")
            if missing:
                self.done.emit(False, "Still missing: " + ", ".join(missing) + ".")
            else:
                ver = (results.get("yt-dlp") or {}).get("version") or ""
                self.done.emit(True, f"yt-dlp {ver}" if ver else "yt-dlp")
        except Exception as e:
            self.done.emit(False, explain_install_error(e))


class Scrubber(QWidget):
    """Combined timeline: waveform + playhead + draggable in/out trim handles
    (Premiere/TikTok style). Click or drag the body to seek; drag a handle to trim."""
    seek_to = Signal(float)              # 0..1 fraction
    trim_changed = Signal(float, float)  # in_frac, out_frac
    GRAB = 10   # px hit tolerance around a handle
    PAD = 9     # px left free at both ends, so the handles are never cut in half

    def __init__(self):
        super().__init__()
        self.setFixedHeight(68)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("Trim timeline")
        self.setToolTip("Drag the amber handles to trim, or press I and O at the playhead.")
        self._pix = None
        self._note = ""
        self._frac = 0.0
        self._in = 0.0
        self._out = 1.0
        self._gap = 0.01
        self._drag = None
        # fade ramp widths, as fractions of the full duration (0 = no fade)
        self._a_in = self._a_out = self._v_in = self._v_out = 0.0

    def set_wave(self, pix, note=""):
        self._pix, self._note = pix, note
        self.update()

    def set_min_gap(self, frac):
        self._gap = min(0.5, frac)

    def set_position(self, frac):
        self._frac = max(0.0, min(1.0, frac)); self.update()

    def set_region(self, in_frac, out_frac):
        self._in, self._out = in_frac, out_frac; self.update()

    def set_fades(self, a_in, a_out, v_in, v_out):
        self._a_in, self._a_out, self._v_in, self._v_out = a_in, a_out, v_in, v_out
        self.update()

    def _x(self, frac):
        return self.PAD + frac * max(1, self.width() - 2 * self.PAD)

    def _frac_at(self, x):
        return max(0.0, min(1.0, (x - self.PAD) / max(1, self.width() - 2 * self.PAD)))

    def _hit(self, x):
        to_in, to_out = abs(x - self._x(self._in)), abs(x - self._x(self._out))
        if min(to_in, to_out) > self.GRAB:
            return "seek"
        return "in" if to_in < to_out or (to_in == to_out and x < self._x(self._in)) else "out"

    def paintEvent(self, event):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        h = self.height()
        x0, x1 = self._x(0), self._x(1)
        body = QRectF(x0, 0, x1 - x0, h)
        p.setPen(Qt.NoPen); p.setBrush(QColor(WELL)); p.drawRoundedRect(QRectF(0, 0, self.width(), h), 8, 8)
        if not self.isEnabled():
            return
        if self._pix and not self._pix.isNull():
            p.drawPixmap(body, self._pix, QRectF(self._pix.rect()))
        elif self._note:
            p.setPen(QColor(DIM)); p.drawText(body, Qt.AlignCenter, self._note)
        xi, xo = self._x(self._in), self._x(self._out)
        px = max(xi, min(self._x(self._frac), xo))
        p.setPen(Qt.NoPen)
        c = QColor(WELL); c.setAlpha(185); p.setBrush(c)   # cut parts
        p.drawRect(QRectF(x0, 0, xi - x0, h)); p.drawRect(QRectF(xo, 0, x1 - xo, h))
        c = QColor(ACCENT); c.setAlpha(26); p.setBrush(c)
        p.drawRect(QRectF(xi, 0, xo - xi, h))

        # Fades: the picture is a real fade from/to black, the sound a rising/falling line.
        span = x1 - x0

        def width_of(frac):
            return max(0.0, min(frac, self._out - self._in)) * span
        for frac, left in ((self._v_in, True), (self._v_out, False)):
            if frac > 0:
                vw = width_of(frac)
                x = xi if left else xo - vw
                g = QLinearGradient(x, 0, x + vw, 0)
                g.setColorAt(0 if left else 1, QColor(0, 0, 0, 240)); g.setColorAt(1 if left else 0, QColor(0, 0, 0, 0))
                p.setBrush(g); p.drawRect(QRectF(x, 0, vw, h))
        p.setPen(QPen(QColor(TEXT), 1.6))
        if self._a_in > 0:
            p.drawLine(QPointF(xi, h - 6), QPointF(xi + width_of(self._a_in), 8))
        if self._a_out > 0:
            p.drawLine(QPointF(xo - width_of(self._a_out), 8), QPointF(xo, h - 6))

        p.setPen(QPen(QColor(ACCENT), 2)); p.setBrush(Qt.NoBrush)
        p.drawLine(QPointF(xi, 1), QPointF(xo, 1)); p.drawLine(QPointF(xi, h - 1), QPointF(xo, h - 1))
        for x in (xi, xo):
            p.setPen(Qt.NoPen); p.setBrush(QColor(ACCENT)); p.drawRoundedRect(QRectF(x - 5, 0, 10, h), 4, 4)
            p.setPen(QPen(QColor(INK), 1.5)); p.drawLine(QPointF(x, h * 0.36), QPointF(x, h * 0.64))
        p.setPen(QPen(QColor(INK), 4)); p.drawLine(QPointF(px, 0), QPointF(px, h))
        p.setPen(QPen(QColor(TEXT), 2)); p.drawLine(QPointF(px, 0), QPointF(px, h))

    def mousePressEvent(self, event):
        x = event.position().x()
        self._drag = self._hit(x)
        if self._drag == "seek":
            self.seek_to.emit(self._frac_at(x))

    def mouseMoveEvent(self, event):
        x = event.position().x()
        frac = self._frac_at(x)
        if self._drag == "in":
            self._in = max(0.0, min(frac, self._out - self._gap))
            self.trim_changed.emit(self._in, self._out); self.seek_to.emit(self._in); self.update()
        elif self._drag == "out":
            self._out = min(1.0, max(frac, self._in + self._gap))
            self.trim_changed.emit(self._in, self._out); self.seek_to.emit(self._out); self.update()
        elif self._drag == "seek":
            self.seek_to.emit(frac)
        else:
            self.setCursor(Qt.SizeHorCursor if self._hit(x) in ("in", "out") else Qt.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        self._drag = None


# ──────────────────────────────────────────────────────────────────────
# Start screens: shared branded backdrop + first-run welcome + clean empty
# ──────────────────────────────────────────────────────────────────────
def paint_icon(name, size=18, color=None):
    """Line icons drawn in code, so they stay sharp at every display scale."""
    icon = QIcon()
    for scale in (1, 1.5, 2, 3):
        px = round(size * scale)
        pm = QPixmap(px, px); pm.fill(Qt.transparent)
        p = QPainter(pm); p.setRenderHint(QPainter.Antialiasing, True); p.scale(px / 24, px / 24)
        c = QColor(color or TEXT)
        line = QPen(c, 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        path = QPainterPath()
        if name == "play":
            path.moveTo(7, 4.5); path.lineTo(19.5, 12); path.lineTo(7, 19.5); path.closeSubpath()
            p.setPen(line); p.setBrush(c); p.drawPath(path)
        elif name == "pause":
            p.setPen(Qt.NoPen); p.setBrush(c)
            p.drawRoundedRect(QRectF(6, 4, 4.4, 16), 1.4, 1.4); p.drawRoundedRect(QRectF(13.6, 4, 4.4, 16), 1.4, 1.4)
        elif name == "volume":
            path.moveTo(4, 9.5); path.lineTo(7.5, 9.5); path.lineTo(12, 5.5); path.lineTo(12, 18.5)
            path.lineTo(7.5, 14.5); path.lineTo(4, 14.5); path.closeSubpath()
            p.setPen(line); p.setBrush(c); p.drawPath(path); p.setBrush(Qt.NoBrush)
            p.drawArc(QRectF(11, 8, 8, 8), -50 * 16, 100 * 16)
        elif name == "queue":
            p.setPen(line)
            for y in (6, 12, 18):
                p.drawLine(QPointF(4, y), QPointF(20, y))
        elif name == "collapse":
            path.moveTo(14.5, 6); path.lineTo(8.5, 12); path.lineTo(14.5, 18)
            p.setPen(line); p.drawPath(path)
        p.end()
        pm.setDevicePixelRatio(scale)
        icon.addPixmap(pm)
    return icon


def restyle(widget, **props):
    """Change QSS properties and make Qt apply the matching rules."""
    for key, value in props.items():
        widget.setProperty(key, value)
    widget.style().unpolish(widget); widget.style().polish(widget)


class GradientBackdrop(QWidget):
    """Branded navy→amber radial backdrop (web welcome look) filling the window."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("emptyBackdrop")
        self.setFocusPolicy(Qt.ClickFocus)

    def showEvent(self, event):
        if self.parent():
            self.setGeometry(self.parent().rect())  # always cover the whole window
        super().showEvent(event)

    def focusNextPrevChild(self, forward):
        """Keep Tab inside this screen; the editor behind it is not visible."""
        stops = [w for w in self.findChildren(QWidget)
                 if w.isVisible() and w.isEnabled() and w.focusPolicy() & Qt.TabFocus]
        if not stops:
            return False
        now = self.window().focusWidget()
        i = stops.index(now) if now in stops else (-1 if forward else 0)
        stops[(i + (1 if forward else -1)) % len(stops)].setFocus(Qt.TabFocusReason)
        return True

    def paintEvent(self, event):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        base = QRadialGradient(w * 0.5, h * 1.15, max(w, h) * 1.25)
        base.setColorAt(0.0, QColor("#182739")); base.setColorAt(0.62, QColor(BG))
        base.setColorAt(1.0, QColor(BG))
        p.fillRect(self.rect(), QBrush(base))
        amber = QRadialGradient(w * 0.5, h * 0.27, max(w, h) * 0.62)
        amber.setColorAt(0.0, QColor(255, 181, 71, 40)); amber.setColorAt(0.6, QColor(255, 181, 71, 0))
        p.fillRect(self.rect(), QBrush(amber))

    def app_icon(self, size):
        lp = INTERNAL_DIR / "static" / "img" / "logo.png"
        fav = INTERNAL_DIR / "static" / "favicon.ico"
        if lp.exists():
            ratio = self.devicePixelRatioF()
            pm = QPixmap(str(lp)).scaled(round(size * ratio), round(size * ratio),
                                         Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(ratio)
            return pm
        if fav.exists():
            return QIcon(str(fav)).pixmap(size, size)
        return QPixmap()

    def glowing_icon(self, alpha, blur):
        icon = QLabel(); icon.setAlignment(Qt.AlignCenter)
        glow = QGraphicsDropShadowEffect(self); glow.setColor(QColor(255, 181, 71, alpha))
        glow.setBlurRadius(blur); glow.setOffset(0, 0); icon.setGraphicsEffect(glow)
        return icon, glow


class WelcomeScreen(GradientBackdrop):
    """The landing screen at every launch: glowing icon, wordmark, 'Get started' + Skip."""

    def __init__(self, parent, on_start_tour, on_skip):
        super().__init__(parent)
        outer = QVBoxLayout(self); outer.setAlignment(Qt.AlignCenter); outer.setContentsMargins(24, 16, 24, 16)
        col = QVBoxLayout(); col.setAlignment(Qt.AlignCenter); col.setSpacing(0)
        self.icon, glow = self.glowing_icon(175, 56)
        self._glow = QPropertyAnimation(glow, b"blurRadius", self)
        self._glow.setKeyValueAt(0.0, 46); self._glow.setKeyValueAt(0.5, 82); self._glow.setKeyValueAt(1.0, 46)
        self._glow.setDuration(2800); self._glow.setEasingCurve(QEasingCurve.InOutSine); self._glow.setLoopCount(-1)
        col.addWidget(self.icon, alignment=Qt.AlignCenter); col.addSpacing(18)
        wordmark = QLabel(f'Alert<span style="color:{ACCENT};">!</span> Alert!')
        wordmark.setTextFormat(Qt.RichText); wordmark.setObjectName("emptyWordmark"); wordmark.setAlignment(Qt.AlignCenter)
        col.addWidget(wordmark, alignment=Qt.AlignCenter); col.addSpacing(10)
        head = QLabel("Turn any video into a finished alert clip."); head.setObjectName("emptyTitle"); head.setAlignment(Qt.AlignCenter)
        col.addWidget(head, alignment=Qt.AlignCenter); col.addSpacing(12)
        sub = QLabel("Get a clip from a link or a file, crop it, trim it, export it. "
                     "Your first one takes about a minute.")
        sub.setObjectName("emptySub"); sub.setAlignment(Qt.AlignCenter); sub.setWordWrap(True); sub.setFixedWidth(470)
        col.addWidget(sub, alignment=Qt.AlignCenter); col.addSpacing(26)
        self.start_btn = QPushButton("Get started  →"); self.start_btn.setObjectName("ctaAmber")
        self.start_btn.setMinimumWidth(210); self.start_btn.setCursor(Qt.PointingHandCursor)
        self.start_btn.setFocusPolicy(Qt.TabFocus); self.start_btn.clicked.connect(on_start_tour)
        col.addWidget(self.start_btn, alignment=Qt.AlignCenter); col.addSpacing(12)
        self.skip_btn = QPushButton("Skip"); self.skip_btn.setObjectName("skipLink")
        self.skip_btn.setToolTip("Go straight to adding a clip")
        self.skip_btn.setFocusPolicy(Qt.TabFocus)
        self.skip_btn.setCursor(Qt.PointingHandCursor); self.skip_btn.clicked.connect(on_skip)
        col.addWidget(self.skip_btn, alignment=Qt.AlignCenter)
        outer.addLayout(col)
        self._busy_timer = None
        self._busy_dots = 0

    def showEvent(self, event):
        super().showEvent(event)
        self._glow.start(); self.setFocus()

    def hideEvent(self, event):
        self._glow.stop()  # an endless animation would keep repainting behind the editor
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.icon.setPixmap(self.app_icon(120 if self.height() >= 560 else 72))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.isAutoRepeat():
            self.start_btn.click()
        else:
            super().keyPressEvent(event)

    def set_busy(self, busy):
        """Animated 'Setting up…' state while the dependency check runs."""
        self.start_btn.setEnabled(not busy)
        self.skip_btn.setEnabled(not busy)
        if busy:
            self._busy_dots = 0
            if self._busy_timer is None:
                self._busy_timer = QTimer(self)
                self._busy_timer.timeout.connect(self._tick_busy)
            self._busy_timer.start(300)
            self._tick_busy()
        else:
            if self._busy_timer is not None:
                self._busy_timer.stop()
            self.start_btn.setText("Get started  →")

    def _tick_busy(self):
        self._busy_dots = (self._busy_dots + 1) % 4
        self.start_btn.setText("Setting up" + "." * self._busy_dots)


class EmptyScreen(GradientBackdrop):
    """Clean centered add screen (no video, no sample) — shown when the queue is empty."""

    def __init__(self, parent, on_url, on_file, on_cancel):
        super().__init__(parent)
        self._busy = False
        self._on_file, self._on_cancel = on_file, on_cancel
        outer = QVBoxLayout(self); outer.setAlignment(Qt.AlignCenter); outer.setContentsMargins(24, 16, 24, 16)
        col = QVBoxLayout(); col.setAlignment(Qt.AlignCenter); col.setSpacing(0)
        self.icon, _ = self.glowing_icon(110, 38)
        col.addWidget(self.icon, alignment=Qt.AlignCenter); col.addSpacing(16)
        head = QLabel("Add a clip"); head.setObjectName("emptyTitle"); head.setAlignment(Qt.AlignCenter)
        col.addWidget(head, alignment=Qt.AlignCenter); col.addSpacing(8)
        sub = QLabel("Paste a link from YouTube, TikTok, Instagram or Facebook, or drop a video file here.")
        sub.setObjectName("emptySub")
        sub.setAlignment(Qt.AlignCenter); sub.setWordWrap(True); sub.setFixedWidth(440)
        col.addWidget(sub, alignment=Qt.AlignCenter); col.addSpacing(22)
        self.url = QLineEdit(); self.url.setPlaceholderText("Paste a video URL…")
        self.url.setAccessibleName("Video URL")
        self.url.setObjectName("emptyInput"); self.url.setFixedWidth(460)
        self.url.returnPressed.connect(lambda: on_url(self.url.text()))
        col.addWidget(self.url, alignment=Qt.AlignCenter); col.addSpacing(12)
        row = QHBoxLayout(); row.setSpacing(10); row.setAlignment(Qt.AlignCenter)
        self.b_url = QPushButton("Add URL"); self.b_url.setObjectName("ctaAmber"); self.b_url.setMinimumWidth(170)
        self.b_url.clicked.connect(lambda: on_url(self.url.text()))
        self.b_file = QPushButton("Add file"); self.b_file.setObjectName("ctaGhost"); self.b_file.setMinimumWidth(130)
        self.b_file.clicked.connect(lambda: self._on_cancel() if self._busy else self._on_file())
        for b in (self.b_url, self.b_file):
            b.setCursor(Qt.PointingHandCursor); b.setFocusPolicy(Qt.TabFocus); row.addWidget(b)
        col.addLayout(row); col.addSpacing(10)
        # Busy/status line — the overlay covers the main editor, so the add
        # progress has to be shown here or the screen looks frozen mid-download.
        # Its room is reserved, so the form does not jump when a message appears.
        self.status_lbl = QLabel(""); self.status_lbl.setObjectName("emptyStatus")
        self.status_lbl.setAlignment(Qt.AlignHCenter | Qt.AlignTop); self.status_lbl.setWordWrap(True)
        self.status_lbl.setFixedWidth(460); self.status_lbl.setMinimumHeight(58)
        col.addWidget(self.status_lbl, alignment=Qt.AlignCenter)
        outer.addLayout(col)

    def showEvent(self, event):
        super().showEvent(event)
        self.url.setFocus()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.icon.setPixmap(self.app_icon(82 if self.height() >= 560 else 56))

    def set_busy(self, busy):
        self._busy = busy
        self.b_url.setText("Adding…" if busy else "Add URL")
        self.b_url.setEnabled(not busy)
        self.b_file.setText("Cancel" if busy else "Add file")
        self.url.setEnabled(not busy)
        if not busy:
            self.url.setFocus()

    def set_status(self, text, kind=""):
        self.status_lbl.setText(text)
        restyle(self.status_lbl, kind=kind)


# ──────────────────────────────────────────────────────────────────────
# Dependency consent overlay (shown only when ffmpeg/ytdlp are missing)
# ──────────────────────────────────────────────────────────────────────
class DepsConsentOverlay(GradientBackdrop):
    """Full-screen, non-dismissable-until-resolved consent panel — the first
    pre-onboarding step when tools are missing. Nothing downloads until the user
    explicitly clicks "Download & Install". Publisher checksums are verified
    before any downloaded executable is installed or launched."""

    def __init__(self, parent, results, on_install, on_continue):
        super().__init__(parent)  # GradientBackdrop: full-screen branded backdrop
        self._on_install = on_install
        self._on_continue = on_continue
        self._missing = [n for n in ("ffmpeg", "ffprobe", "yt-dlp")
                         if not results.get(n, {}).get("installed")]

        outer = QVBoxLayout(self); outer.setAlignment(Qt.AlignCenter); outer.setContentsMargins(16, 12, 16, 12)
        card = QFrame(); card.setObjectName("welcomeCard"); card.setFixedWidth(520)
        c = QVBoxLayout(card); c.setContentsMargins(36, 26, 36, 26); c.setSpacing(12)

        title = QLabel("Everything is ready" if not self._missing else
                       "Two free tools to install" if "yt-dlp" in self._missing and len(self._missing) > 1 else
                       "One free tool to install")
        title.setObjectName("welcomeTitle")
        body = QLabel("Alert! Alert! uses FFmpeg to export clips and yt-dlp to get them from links. "
                      "Nothing downloads until you click." if self._missing else
                      "FFmpeg and yt-dlp are installed. If downloads or exports act up, get fresh copies here.")
        body.setObjectName("welcomeSub"); body.setWordWrap(True)

        rows = QFrame(); rows.setObjectName("depsRows")
        grid = QGridLayout(rows); grid.setContentsMargins(16, 10, 16, 10)
        grid.setHorizontalSpacing(14); grid.setVerticalSpacing(7); grid.setColumnStretch(1, 1)
        for i, (key, label) in enumerate((("ffmpeg", "FFmpeg"), ("ffprobe", "ffprobe"), ("yt-dlp", "yt-dlp"),
                                          ("deno", "Deno (optional, helps with YouTube)"))):
            r = results.get(key, {})
            ok = bool(r.get("installed"))
            version = re.search(r"\d+(?:\.\d+)+", r.get("version") or "")
            mark = QLabel("✓" if ok else "–"); mark.setObjectName("depsMark"); mark.setProperty("ok", ok)
            state = QLabel((version.group(0) if version else "Installed") if ok else "Not installed")
            state.setObjectName("muted"); state.setAlignment(Qt.AlignRight)
            grid.addWidget(mark, i, 0); grid.addWidget(QLabel(label), i, 1); grid.addWidget(state, i, 2)

        sources = QLabel("From gyan.dev and github.com/yt-dlp, checked against each publisher's SHA-256.")
        sources.setObjectName("muted"); sources.setWordWrap(True)

        self.status_lbl = QLabel(""); self.status_lbl.setObjectName("statusline")
        self.status_lbl.setWordWrap(True); self.status_lbl.hide()
        self.bar = QProgressBar(); self.bar.setRange(0, 100); self.bar.setTextVisible(False); self.bar.hide()

        btn_row = QHBoxLayout(); btn_row.setSpacing(10)
        if self._missing:
            self.secondary_btn = QPushButton("Skip")
            self.secondary_btn.clicked.connect(lambda: self._on_continue())
            self.primary_btn = QPushButton("Download && Install")
            self.primary_btn.clicked.connect(lambda: self._on_install(self._missing))
        else:
            self.secondary_btn = QPushButton("Get fresh copies")
            self.secondary_btn.clicked.connect(lambda: self._on_install(["ffmpeg", "yt-dlp"]))
            self.primary_btn = QPushButton("Continue  →")
            self.primary_btn.clicked.connect(lambda: self._on_continue())
        self.primary_btn.setObjectName("primary")
        for b in (self.secondary_btn, self.primary_btn):
            b.setFocusPolicy(Qt.TabFocus); b.setCursor(Qt.PointingHandCursor)
        btn_row.addWidget(self.secondary_btn); btn_row.addWidget(self.primary_btn, 1)

        for w in (title, body, rows, sources, self.status_lbl, self.bar):
            c.addWidget(w)
        c.addSpacing(4)
        c.addLayout(btn_row)
        outer.addWidget(card)

    def showEvent(self, event):
        super().showEvent(event)
        self.setFocus()

    def keyPressEvent(self, event):
        # Enter continues, but never starts a download: that needs the button itself.
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not event.isAutoRepeat() \
                and not self._missing and self.primary_btn.isEnabled():
            self.primary_btn.click()
        else:
            super().keyPressEvent(event)

    def set_busy(self, busy):
        self.primary_btn.setEnabled(not busy)
        self.secondary_btn.setEnabled(not busy)
        self.status_lbl.setVisible(busy)
        self.bar.setVisible(busy)
        restyle(self.status_lbl, kind="")

    def set_error(self, text):
        self.set_busy(False)
        self.status_lbl.setText(text); self.status_lbl.show()
        restyle(self.status_lbl, kind="error")

    def set_progress(self, label, done, total):
        if total > 0:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, int(done / total * 100)))
            mb = done / (1024 * 1024)
            tmb = total / (1024 * 1024)
            self.status_lbl.setText(f"{label}  {mb:.0f} of {tmb:.0f} MB")
        else:
            # indeterminate — server gave no Content-Length
            self.bar.setRange(0, 0)
            self.status_lbl.setText(label)

    def set_status(self, text):
        self.status_lbl.setText(text)
        self.bar.setRange(0, 0)


# ──────────────────────────────────────────────────────────────────────
# Guided spotlight tour
# ──────────────────────────────────────────────────────────────────────
class TourOverlay(QWidget):
    """A guided tour: dims the window and spotlights one widget at a time with a
    floating step card (Back / Next / Skip)."""

    def __init__(self, parent, steps, on_finish=None):
        super().__init__(parent)
        self.setObjectName("tourScrim")
        self._steps = steps  # list of (widget, title, body)
        self._i = 0
        self._on_finish = on_finish
        self._hole = QRect()
        self.card = QFrame(self); self.card.setObjectName("tourCard"); self.card.setFixedWidth(330)
        c = QVBoxLayout(self.card); c.setContentsMargins(20, 18, 20, 18); c.setSpacing(9)
        self.counter = QLabel(); self.counter.setObjectName("tourCounter")
        self.title = QLabel(); self.title.setObjectName("tourTitle"); self.title.setWordWrap(True)
        self.body = QLabel(); self.body.setObjectName("tourBody"); self.body.setWordWrap(True)
        btns = QHBoxLayout(); btns.setSpacing(8)
        self.skip_btn = QPushButton("Skip"); self.skip_btn.clicked.connect(self.finish)
        self.setFocusPolicy(Qt.ClickFocus)
        self.back_btn = QPushButton("Back"); self.back_btn.clicked.connect(self._back)
        self.next_btn = QPushButton("Next"); self.next_btn.setObjectName("primary"); self.next_btn.clicked.connect(self._next)
        for b in (self.skip_btn, self.back_btn, self.next_btn):
            b.setFocusPolicy(Qt.TabFocus)
        btns.addWidget(self.skip_btn); btns.addStretch(1); btns.addWidget(self.back_btn); btns.addWidget(self.next_btn)
        for w in (self.counter, self.title, self.body):
            c.addWidget(w)
        c.addLayout(btns)
        self._pulse = 1.0
        self._pulse_anim = QVariantAnimation(self)
        self._pulse_anim.setStartValue(0.0); self._pulse_anim.setEndValue(1.0)
        self._pulse_anim.setDuration(520); self._pulse_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._pulse_anim.valueChanged.connect(self._on_pulse)

    def _on_pulse(self, v):
        self._pulse = float(v); self.update()

    def start(self):
        self._i = 0
        self.setGeometry(self.parent().rect())
        self.show(); self.raise_()
        self.relayout()
        self.setFocus()

    def keyPressEvent(self, event):
        k = event.key()
        if k in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Right) and not event.isAutoRepeat():
            self._next()
        elif k == Qt.Key_Left:
            self._back()
        elif k == Qt.Key_Escape:
            self.finish()
        else:
            super().keyPressEvent(event)

    focusNextPrevChild = GradientBackdrop.focusNextPrevChild

    def _target_rect(self):
        w = self._steps[self._i][0]
        if w is None or not w.isVisible():
            return QRect()
        return QRect(w.mapTo(self.parent(), QPoint(0, 0)), w.size())

    def relayout(self):
        self.setGeometry(self.parent().rect())
        w, title, body = self._steps[self._i]
        self.window().panel_scroll.ensureWidgetVisible(self.window().crop_group)
        self.counter.setText(f"{self._i + 1} of {len(self._steps)}")
        self.title.setText(title); self.body.setText(body)
        self.back_btn.setVisible(self._i > 0)
        self.next_btn.setText("Done" if self._i == len(self._steps) - 1 else "Next")
        r = self._target_rect()
        self._hole = r.adjusted(-8, -8, 8, 8) if not r.isNull() else QRect()
        self.card.adjustSize()
        cw, ch = self.card.width(), self.card.height()
        W, H = self.width(), self.height()
        if self._hole.isNull():
            cx, cy = (W - cw) // 2, (H - ch) // 2
        else:
            hb = self._hole
            if hb.bottom() + ch + 16 <= H:               # below the target
                cx = min(max(hb.center().x() - cw // 2, 14), W - cw - 14); cy = hb.bottom() + 16
            elif hb.top() - ch - 16 >= 0:                 # above
                cx = min(max(hb.center().x() - cw // 2, 14), W - cw - 14); cy = hb.top() - ch - 16
            elif hb.right() + cw + 20 <= W:               # to the right (tall targets like the queue)
                cx = hb.right() + 18; cy = min(max(hb.center().y() - ch // 2, 14), H - ch - 14)
            else:                                         # to the left
                cx = max(14, hb.left() - cw - 18); cy = min(max(hb.center().y() - ch // 2, 14), H - ch - 14)
        self.card.move(cx, cy)
        # Scrim everywhere except the spotlight hole (so it's click-through), but
        # always keep the card painted — never clip it against the hole.
        full = QRegion(self.rect())
        if not self._hole.isNull():
            region = full.subtracted(QRegion(self._hole)).united(QRegion(self.card.geometry()))
        else:
            region = full
        self.setMask(region)
        self._pulse_anim.stop(); self._pulse_anim.start()  # animate the highlight in on each step
        self.update()

    def _next(self):
        if self._i >= len(self._steps) - 1:
            self.finish(); return
        self._i += 1; self.relayout()

    def _back(self):
        if self._i > 0:
            self._i -= 1; self.relayout()

    def finish(self):
        self.hide()
        if self._on_finish:
            self._on_finish()

    def paintEvent(self, event):
        p = QPainter(self); p.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath(); path.addRect(QRectF(self.rect()))
        if not self._hole.isNull():
            hole = QPainterPath(); hole.addRoundedRect(QRectF(self._hole), 10, 10)
            path = path.subtracted(hole)
        p.fillPath(path, QColor(6, 11, 18, 165))  # lighter scrim — keep the UI readable
        if not self._hole.isNull():
            grow = (1.0 - self._pulse) * 16       # ring "focuses in" on each step change
            ring = QRectF(self._hole).adjusted(-grow, -grow, grow, grow)
            col = QColor(ACCENT); col.setAlphaF(0.45 + 0.55 * self._pulse)
            pen = QPen(col); pen.setWidthF(2 + (1 - self._pulse) * 2.5)
            p.setPen(pen); p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(ring, 12, 12)

    def mousePressEvent(self, event):
        event.accept()  # swallow clicks on the scrim during the tour


# ──────────────────────────────────────────────────────────────────────
# Main window
# ──────────────────────────────────────────────────────────────────────
class QueueItem:
    """One clip in the batch queue, with its own crop/trim/overrides."""
    def __init__(self, path, w, h, duration):
        self.path = path
        self.name = Path(path).name
        self.w, self.h, self.duration = w, h, duration
        self.crop = None            # (x, y, w, h) px, or None = full frame
        self.ratio = "Original"
        self.zoom = 100
        self.trim_in = 0.0
        self.trim_out = duration
        self.audio_src = None
        self.image_src = None
        self.out_name = ""
        self.wave = None            # QPixmap once rendered; a null one = no sound
        self.status = ""            # "", "busy", "ok", "fail"
        self.error = ""


class Slider(QSlider):
    """A slider that leaves the mouse wheel to the panel it sits in."""
    def __init__(self, lo, hi, value):
        super().__init__(Qt.Horizontal)
        self.setRange(lo, hi); self.setValue(value); self.setFocusPolicy(Qt.TabFocus)

    def wheelEvent(self, event):
        event.ignore()


class Segmented(QFrame):
    """A compact row of mutually-exclusive buttons — a friendlier dropdown."""
    changed = Signal(object)

    def __init__(self, items, default, fmt=None, label=""):
        super().__init__()
        self.setObjectName("segbox")
        self._items = list(items)
        self._value = self._items[default]
        lay = QHBoxLayout(self); lay.setContentsMargins(2, 2, 2, 2); lay.setSpacing(2)
        self._btns = []
        self._group = QButtonGroup(self)  # exclusive: one Tab stop, arrow keys choose
        for v in self._items:
            on = v == self._value
            text = fmt(v) if fmt else str(v)
            b = QPushButton(text); b.setObjectName("seg"); b.setCheckable(True)
            b.setAccessibleName(f"{label}: {text}" if label else text)
            b.setFocusPolicy(Qt.TabFocus if on else Qt.NoFocus)
            b.setChecked(on)
            b.clicked.connect(lambda _c=False, val=v: self._select(val))
            self._group.addButton(b)
            lay.addWidget(b, 1); self._btns.append(b)

    def _select(self, v):
        self._value = v
        self._btns[self._items.index(v)].setChecked(True)
        self.changed.emit(v)

    def currentData(self):
        return self._value


class DepsCheckWorker(QThread):
    """Run the (blocking) dependency check off the UI thread so the welcome
    screen can animate while 'Get started' is working."""
    done = Signal(dict)

    def run(self):
        import app
        self.done.emit(app.run_deps_check(force=True))


class ProbeWorker(QThread):
    """Read size and length of added files without blocking the window."""
    probed = Signal(str, str, int, int, float)  # path, title, w, h, seconds

    def __init__(self, files):
        super().__init__()
        self.files = files  # [(path, title)]

    def run(self):
        for path, title in self.files:
            self.probed.emit(path, title, *probe_dimensions(path))


class MainWindow(QMainWindow):
    NARROW = 1080  # below this width the clip list starts folded away
    _workers = set()  # every running QThread; outlives the window, see _run

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Alert! Alert!")
        _icon = INTERNAL_DIR / "static" / "favicon.ico"
        if _icon.exists():
            self.setWindowIcon(QIcon(str(_icon)))
        self.setMinimumSize(860, 460)
        room = self.screen().availableGeometry()   # logical px: 960×~500 on a 1080p screen at 200 %
        self.resize(min(1280, room.width() - 24), min(800, room.height() - 56))
        self.clip_path = None
        self.duration = 0.0
        self.dl = None
        self.ex = None
        self.aud_worker = None
        self.audio_src = None
        self.image_src = None
        self.queue = []
        self.cur = -1
        self._exporting = False   # a batch is running
        self._single = False      # one clip is exporting
        self._adding = 0
        self._queue_choice = None   # None = follow the window width
        self._last_output = None

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self._build_queue(root)
        self._build_stage(root)
        self._build_panel(root)
        self.setCentralWidget(central)
        self.trim_in = 0.0
        self.trim_out = 0.0

        self.player.positionChanged.connect(self.on_position)
        self.player.durationChanged.connect(self.on_player_duration)
        self.player.playbackStateChanged.connect(self._reflect_playback)

        self._build_menu()
        self.welcome = WelcomeScreen(central, self._begin_onboarding, self._skip_onboarding)
        self.empty = EmptyScreen(central, self._submit_url, self.on_open_file, self._cancel_adding)
        self.welcome.hide(); self.empty.hide()
        self._onboarding = False  # True from 'Get started' until the first clip -> starts tour
        self.deps = None  # created on demand by _show_setup (DepsConsentOverlay)
        self.deps_worker = None
        self._deps_results = None   # filled by the check that starts with the app
        self._deps_wanted = False   # the user is waiting for that check
        self._deps_check = None
        self.tour = TourOverlay(central, [
            (self.src_row, "Your clip is in",
             "Clips come from this bar. Paste another link and press Add URL, or use Add file."),
            (self.queue_list, "Your clips",
             "Every clip you add waits here with its own crop, trim and sound. Click one to edit it."),
            (self.crop_group, "Crop",
             "Pick a shape, then drag the box on the video. Box size zooms in."),
            (self.trim_box, "Trim",
             "Drag the amber handles to set the start and the end. "
             "While it plays, press I for the start and O for the end."),
            (self.foot, "Export",
             "Export clip saves this one. With more clips in the list, Export all saves every one of them."),
        ], on_finish=self._tour_done)
        self.tour.hide()
        self.setAcceptDrops(True)
        self.drop_hint = QLabel("Drop it to add the clip", central)
        self.drop_hint.setObjectName("drophint"); self.drop_hint.setAlignment(Qt.AlignCenter)
        self.drop_hint.hide()
        self._set_steps_enabled(False)  # nothing to edit until a clip is loaded
        self._refresh_queue_ui()
        self._show_start()
        QTimer.singleShot(0, lambda: self._deps_check or self._check_dependencies())

    # --- layout: clip list ---
    def _build_queue(self, root):
        self.qpanel = QFrame(); self.qpanel.setObjectName("qpanel"); self.qpanel.setFixedWidth(208)
        qv = QVBoxLayout(self.qpanel); qv.setContentsMargins(12, 12, 12, 12); qv.setSpacing(8)
        head = QHBoxLayout(); head.setSpacing(6)
        self.qhdr = QLabel("Clips"); self.qhdr.setObjectName("section")
        fold = self._icon_btn("collapse", "Hide the clip list", self._toggle_queue)
        head.addWidget(self.qhdr); head.addStretch(1); head.addWidget(fold)
        qv.addLayout(head)
        self.queue_list = QListWidget()
        self.queue_list.setAccessibleName("Clips")
        self.queue_list.setTextElideMode(Qt.ElideRight)
        self.queue_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.queue_list.setFocusPolicy(Qt.TabFocus)
        self.queue_list.currentRowChanged.connect(self._select_row)
        qv.addWidget(self.queue_list, 1)
        self.remove_btn = self._btn("Remove clip", self._remove_item)
        qv.addWidget(self.remove_btn)
        self.export_all_btn = self._btn("Export all", self._export_all)
        self.export_all_btn.setToolTip("Export every clip in the list (Ctrl+E)")
        qv.addWidget(self.export_all_btn)
        self.qbar = QProgressBar(); self.qbar.setRange(0, 100); self.qbar.setTextVisible(False); self.qbar.hide()
        qv.addWidget(self.qbar)
        root.addWidget(self.qpanel)

    # --- layout: add bar, preview, timeline ---
    def _build_stage(self, root):
        left = QVBoxLayout()
        left.setContentsMargins(14, 12, 14, 12); left.setSpacing(8)
        self.src_row = QWidget()
        src = QHBoxLayout(self.src_row); src.setContentsMargins(0, 0, 0, 0); src.setSpacing(8)
        self.qtoggle_btn = self._icon_btn("queue", "Show or hide the clip list", self._toggle_queue)
        self.url_input = QLineEdit(); self.url_input.setPlaceholderText("Paste a video URL, or drop a file")
        self.url_input.setAccessibleName("Video URL")
        self.url_input.returnPressed.connect(self.on_load_url)
        self.url_input.textEdited.connect(lambda _t: self._adding or self._set_add_status(""))
        self.load_btn = self._btn("Add URL", self.on_load_url)
        self.file_btn = self._btn("Add file", self._add_file_or_cancel)
        src.addWidget(self.qtoggle_btn); src.addWidget(self._step(1, "Clip")); src.addWidget(self.url_input, 1)
        src.addWidget(self.load_btn); src.addWidget(self.file_btn)
        left.addWidget(self.src_row)
        self.add_lbl = QLabel(""); self.add_lbl.setObjectName("statusline"); self.add_lbl.setWordWrap(True)
        self.add_lbl.hide()
        left.addWidget(self.add_lbl)

        self.view = CropView()
        self.view.crop._on_change = self._crop_changed
        left.addWidget(self.view, 1)

        self.player = QMediaPlayer()
        self.player.setLoops(QMediaPlayer.Loops.Infinite)  # loop preview, no black freeze at end
        self.audio = QAudioOutput(); self.audio.setVolume(0.15)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.view.video_item)
        # secondary player to preview a swapped-in audio override
        self.aud_player = QMediaPlayer()
        self.aud_out = QAudioOutput(); self.aud_out.setVolume(0.15)
        self.aud_player.setAudioOutput(self.aud_out)

        tr = QHBoxLayout(); tr.setSpacing(10)
        self.play_btn = self._icon_btn("play", "Play or pause (Space)", self.toggle_play)
        self.play_btn.setObjectName("play")
        self.time_lbl = QLabel("0:00.0 / 0:00.0"); self.time_lbl.setObjectName("mono")
        vol_ic = QLabel(); vol_ic.setPixmap(paint_icon("volume", 18, MUTED).pixmap(QSize(18, 18), self.devicePixelRatioF()))
        self.vol = Slider(0, 100, 15)
        self.vol.setFixedWidth(100); self.vol.setToolTip("Preview volume. The export is not affected.")
        self.vol.setAccessibleName("Preview volume")
        self.vol.valueChanged.connect(self._set_volume)
        tr.addWidget(self.play_btn); tr.addWidget(self.time_lbl); tr.addStretch(1)
        tr.addWidget(vol_ic); tr.addWidget(self.vol)
        left.addLayout(tr)

        self.trim_box = QWidget()
        tb = QVBoxLayout(self.trim_box); tb.setContentsMargins(0, 0, 0, 0); tb.setSpacing(6)
        th = QHBoxLayout()
        self.trim_lbl = QLabel(""); self.trim_lbl.setObjectName("mono"); self.trim_lbl.setTextFormat(Qt.RichText)
        th.addWidget(self._step(3, "Trim")); th.addStretch(1); th.addWidget(self.trim_lbl)
        tb.addLayout(th)
        self.scrub = Scrubber()
        self.scrub.seek_to.connect(self._seek_frac)
        self.scrub.trim_changed.connect(self._on_scrub_trim)
        tb.addWidget(self.scrub)
        left.addWidget(self.trim_box)
        root.addLayout(left, 1)

    # --- layout: crop and export settings, with the export action always in view ---
    def _build_panel(self, root):
        side = QFrame(); side.setObjectName("side"); side.setFixedWidth(336)
        sv = QVBoxLayout(side); sv.setContentsMargins(0, 0, 0, 0); sv.setSpacing(0)
        panel = QFrame(); panel.setObjectName("panel")
        p = QVBoxLayout(panel); p.setContentsMargins(18, 14, 18, 14); p.setSpacing(8)

        p.addWidget(self._step(2, "Crop"))
        self.crop_group = QWidget()
        cg = QVBoxLayout(self.crop_group); cg.setContentsMargins(0, 0, 0, 0); cg.setSpacing(8)
        chips = QGridLayout(); chips.setSpacing(6)
        self.ratio_btns = {}
        self._ratio_group = QButtonGroup(self)
        for i, name in enumerate(RATIOS):
            b = QPushButton(name); b.setCheckable(True); b.setObjectName("chip")
            b.setAccessibleName(f"Crop shape: {name}")
            b.setFocusPolicy(Qt.TabFocus if name == "Original" else Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c, n=name: self.set_ratio(n))
            self._ratio_group.addButton(b)
            chips.addWidget(b, i // 4, i % 4)
            self.ratio_btns[name] = b
        self.ratio_btns["Original"].setChecked(True)
        cg.addLayout(chips)
        zr = QHBoxLayout(); zr.setSpacing(10)
        self.zoom = Slider(30, 100, 100)
        self.zoom.setAccessibleName("Crop size"); self.zoom.setToolTip("Make the crop box smaller to zoom in (+ and −)")
        self.zoom_lbl = QLabel("100%"); self.zoom_lbl.setObjectName("mono"); self.zoom_lbl.setFixedWidth(40)
        self.zoom_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.zoom.valueChanged.connect(self._on_zoom)
        zr.addWidget(self._field("Box size")); zr.addWidget(self.zoom, 1); zr.addWidget(self.zoom_lbl)
        cg.addLayout(zr)
        self.crop_note = QLabel(""); self.crop_note.setObjectName("muted"); self.crop_note.setWordWrap(True)
        cg.addWidget(self.crop_note)
        p.addWidget(self.crop_group)
        p.addWidget(self._rule())

        p.addWidget(self._step(4, "Export"))
        self.export_group = QWidget()
        eg = QVBoxLayout(self.export_group); eg.setContentsMargins(0, 0, 0, 0); eg.setSpacing(6)
        self.res = self._segment(eg, "Size", ["480", "720", "1080"], 1, None,
                                 "Alerts are square. This is the width and height in pixels.")
        self.res.changed.connect(lambda _v: self._update_crop_note())
        self.preset = self._segment(eg, "Quality", ["18", "23", "28"], 1,
                                    {"18": "Best", "23": "Balanced", "28": "Small"}.get,
                                    "Best makes the largest file, Small the smallest.")
        self.buffer = self._segment(eg, "Freeze end", ["0", "1", "2", "3", "5"], 2,
                                    lambda v: "Off" if v == "0" else f"{v}s",
                                    "Hold the last picture, so the alert has time to fade out on stream.")
        self.normalize = self._segment(eg, "Even volume", ["off", "on"], 1, str.capitalize,
                                       "Bring every alert to the same loudness (about -16 LUFS).")
        # Independent fade lengths: sound + picture, each with its own in/out.
        opts = ["off", "0.25", "0.5", "1.0"]
        fmt = {"off": "Off", "0.25": "¼s", "0.5": "½s", "1.0": "1s"}.get
        eg.addSpacing(6)
        eg.addWidget(self._subhead("Fades"))
        self.afade_in = self._segment(eg, "Sound in", opts, 0, fmt, "Start silent and bring the sound up.")
        self.afade_out = self._segment(eg, "Sound out", opts, 0, fmt, "Bring the sound down to silence at the end.")
        self.vfade_in = self._segment(eg, "Picture in", opts, 0, fmt, "Start black and bring the picture up.")
        self.vfade_out = self._segment(eg, "Picture out", opts, 0, fmt, "Fade the picture to black at the end.")
        for seg in (self.afade_in, self.afade_out, self.vfade_in, self.vfade_out):
            seg.changed.connect(lambda _v: self._refresh_fades())
        p.addWidget(self.export_group)

        self.swap_group = QWidget()
        sg = QVBoxLayout(self.swap_group); sg.setContentsMargins(0, 6, 0, 0); sg.setSpacing(6)
        sg.addWidget(self._subhead("Swap sound or picture"))
        self.aud_file_btn = self._btn("File…", self.on_audio_file, "small")
        self.aud_file_btn.setAccessibleName("Swap sound with a file")
        self.aud_url_btn = self._btn("URL…", self.on_audio_url, "small")
        self.aud_url_btn.setAccessibleName("Swap sound with a URL")
        self.img_btn = self._btn("Image…", self.on_image_file, "small")
        self.img_btn.setAccessibleName("Swap picture with an image")
        self.clear_ovr_btn = self._btn("Undo swap", self.on_clear_overrides, "link")
        for label, buttons in (("Sound", (self.aud_file_btn, self.aud_url_btn)), ("Picture", (self.img_btn,))):
            row = QHBoxLayout(); row.setSpacing(6); row.addWidget(self._field(label))
            for b in buttons:
                row.addWidget(b, 1)
            sg.addLayout(row)
        self.ovr_lbl = QLabel(""); self.ovr_lbl.setObjectName("muted"); self.ovr_lbl.setWordWrap(True)
        sg.addWidget(self.ovr_lbl)
        sg.addWidget(self.clear_ovr_btn, alignment=Qt.AlignLeft)
        p.addWidget(self.swap_group)
        p.addStretch(1)

        pscroll = QScrollArea(); pscroll.setObjectName("panelScroll"); pscroll.setWidgetResizable(True)
        pscroll.setFrameShape(QFrame.NoFrame); pscroll.setFocusPolicy(Qt.NoFocus)
        pscroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        pscroll.setWidget(panel)
        self.panel_scroll = pscroll
        sv.addWidget(pscroll, 1)

        self.foot = QFrame(); self.foot.setObjectName("foot")
        fv = QVBoxLayout(self.foot); fv.setContentsMargins(18, 12, 18, 12); fv.setSpacing(8)
        self.out_name = QLineEdit(); self.out_name.setPlaceholderText("File name (optional)")
        self.out_name.setAccessibleName("File name")
        self.out_name.setToolTip("Leave this empty for an automatic name.")
        self.out_name.returnPressed.connect(self.setFocus)
        fv.addWidget(self.out_name)
        self.export_btn = self._btn("Export clip", self.on_export, "primary")
        fv.addWidget(self.export_btn)
        self.bar = QProgressBar(); self.bar.setRange(0, 100); self.bar.setTextVisible(False); self.bar.hide()
        fv.addWidget(self.bar)
        self.status = QLabel(""); self.status.setWordWrap(True); self.status.setObjectName("statusline")
        self.status.setMinimumHeight(18)
        fv.addWidget(self.status)
        self.reveal_btn = self._btn("Show in folder", self._reveal_output, "link"); self.reveal_btn.hide()
        fv.addWidget(self.reveal_btn, alignment=Qt.AlignLeft)
        sv.addWidget(self.foot)
        root.addWidget(side)

    # --- small building blocks ---
    # Buttons take focus from Tab but not from a click, so that after a click the
    # Space, I, O and arrow shortcuts still reach the player.
    def _btn(self, text, on_click, name=""):
        b = QPushButton(text); b.setObjectName(name); b.setFocusPolicy(Qt.TabFocus)
        b.setCursor(Qt.PointingHandCursor); b.clicked.connect(lambda _c=False: on_click())
        return b

    def _icon_btn(self, icon, tip, on_click):
        b = self._btn("", on_click, "icon"); b.setIcon(paint_icon(icon)); b.setIconSize(QSize(18, 18))
        b.setToolTip(tip); b.setAccessibleName(tip)
        return b

    def _step(self, number, text):
        lbl = QLabel(f'<span style="color:{ACCENT};">{number}</span>&nbsp;&nbsp;{text}')
        lbl.setTextFormat(Qt.RichText); lbl.setObjectName("step")
        return lbl

    def _subhead(self, text):
        lbl = QLabel(text); lbl.setObjectName("section")
        return lbl

    def _field(self, text):
        lbl = QLabel(text); lbl.setObjectName("fieldlabel"); lbl.setFixedWidth(80)
        return lbl

    def _rule(self):
        line = QFrame(); line.setObjectName("rule"); line.setFixedHeight(1)
        return line

    def _segment(self, layout, label, items, default, fmt=None, tip=""):
        row = QHBoxLayout(); row.setSpacing(8)
        seg = Segmented(items, default, fmt, label)
        lab = self._field(label)
        lab.setToolTip(tip); seg.setToolTip(tip)
        row.addWidget(lab); row.addWidget(seg, 1)
        layout.addLayout(row)
        return seg

    def _say(self, text, kind=""):
        """The one line under the export button. kind: "", "ok" or "error"."""
        self.status.setText(text)
        restyle(self.status, kind=kind)
        self.reveal_btn.hide()

    def _run(self, worker):
        """Start a QThread and hold on to it. Python would otherwise delete a thread
        that is still running as soon as its attribute is reused, and Qt aborts."""
        self._workers.add(worker)

        def ended():
            worker.wait()
            self._workers.discard(worker)
        worker.finished.connect(ended)
        worker.start()

    # --- menu ---
    def _build_menu(self):
        m = self.menuBar().addMenu("&App")
        a_open = QAction("Open output folder", self); a_open.triggered.connect(self._open_output)
        a_save = QAction("Set save folder…", self); a_save.triggered.connect(self._set_save_folder)
        a_tour = QAction("Take the tour", self); a_tour.triggered.connect(self._menu_tour)
        a_about = QAction("About", self); a_about.triggered.connect(self._about)
        a_update = QAction("Update yt-dlp", self); a_update.triggered.connect(self._update_ytdlp)
        a_check = QAction("Check dependencies", self); a_check.triggered.connect(self._show_deps_status)
        from PySide6.QtCore import QSettings
        a_console = QAction("Show log terminal", self); a_console.setCheckable(True)
        a_console.setChecked(QSettings("deutschmark", "AlertAlert").value("show_console", False, type=bool))
        a_console.toggled.connect(self._toggle_console)
        a_quit = QAction("Quit", self); a_quit.triggered.connect(self.close)
        for a in (a_open, a_save):
            m.addAction(a)
        m.addSeparator()
        for a in (a_check, a_update, a_console):
            m.addAction(a)
        m.addSeparator()
        for a in (a_tour, a_about):
            m.addAction(a)
        m.addSeparator(); m.addAction(a_quit)

    def _menu_tour(self):
        if self.queue:
            self.tour.start()
        else:
            self._onboarding = True  # load the bundled sample, then the tour fires on add
            self.on_sample()

    def _toggle_console(self, on):
        from PySide6.QtCore import QSettings
        QSettings("deutschmark", "AlertAlert").setValue("show_console", on)
        if on:
            attach_console()
        else:
            detach_console()
        self._say("Log terminal is on." if on else "Log terminal is off.")

    # --- dependency status + yt-dlp update ---
    def _show_deps_status(self):
        self._say("Checking the tools…")
        self._deps_wanted = True
        self._check_dependencies()

    def _update_ytdlp(self):
        """Progress shows where the user is: on the add screen or in the editor."""
        self.bar.setValue(0); self.bar.show()
        self._tell("Updating yt-dlp…")
        self._ytupd = DepInstallWorker(["yt-dlp"])
        self._ytupd.progress.connect(lambda p, l: (self.bar.setValue(p), self._tell(f"Updating yt-dlp… {p}%")))
        self._ytupd.done.connect(self._ytdlp_updated)
        self._run(self._ytupd)

    def _ytdlp_updated(self, ok, msg):
        self.bar.hide()
        self._tell(f"Updated to {msg}." if ok else msg, "ok" if ok else "error")

    def _tell(self, text, kind=""):
        self._say(text, kind)
        if self.empty.isVisible():
            self.empty.set_status(text, kind)

    def _output_dir(self):
        """The save folder, or None after telling the user it can't be used."""
        try:
            d = get_output_dir()
        except OSError:
            d = None
        if d is None or not is_writable_dir(d):
            self._tell("Can't write to the save folder. Pick another one with App > Set save folder.", "error")
            return None
        return d

    def _open_output(self):
        d = self._output_dir()
        if d and hasattr(os, "startfile"):
            os.startfile(str(d))

    def _reveal_output(self):
        if self._last_output and sys.platform == "win32":
            subprocess.Popen(f'explorer /select,"{Path(self._last_output)}"')

    def _set_save_folder(self):
        """Choose where exported clips are written (persisted via settings.json)."""
        try:
            start = str(get_output_dir())
        except OSError:
            start = str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Choose save folder", start)
        if not chosen:
            return
        try:
            out = set_output_dir(chosen)
        except OSError:
            self._tell("Can't use that folder. Pick another one.", "error"); return
        self._tell(f"Exports go to {out}", "ok")

    def _about(self):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.about(self, "Alert! Alert!",
                          "<b>Alert! Alert!</b><br>Crop, trim and export stream alerts, fast.<br><br>"
                          "By deutschmark. Built with PySide6 and FFmpeg.<br>Apache License 2.0.")

    # --- start screens ---
    def _show_start(self):
        """Launch landing — always the welcome intro (when no clip is open)."""
        if self.queue:
            return
        self.empty.hide()
        self.welcome.setGeometry(self.centralWidget().rect())
        self.welcome.show(); self.welcome.raise_()

    def _show_add(self):
        """The paste-a-URL screen (after Get started / Skip, or when the queue empties)."""
        if self.queue:
            return
        self.welcome.hide()
        if self.deps:
            self.deps.hide()
        self.empty.set_busy(False); self.empty.set_status("")  # clear any prior add state
        self.empty.setGeometry(self.centralWidget().rect())
        self.empty.show(); self.empty.raise_()

    def _begin_onboarding(self):
        """Welcome → Get started → always the dependency check, then add. The first
        clip (first run only) starts the guided tour."""
        from PySide6.QtCore import QSettings
        self._onboarding = not QSettings("deutschmark", "AlertAlert").value("onboarded", False, type=bool)
        self._deps_wanted = True
        if self._deps_results is not None:
            self._on_deps_checked(self._deps_results)
        else:
            self.welcome.set_busy(True)
            if self._deps_check is None:   # normally it started with the app
                self._check_dependencies()

    def _on_deps_checked(self, results):
        self._deps_results = results
        if self._deps_wanted:
            self._deps_wanted = False
            self.welcome.set_busy(False)
            self._say("")
            self._show_setup(results)  # always show the dependency-check step

    def _skip_onboarding(self):
        from PySide6.QtCore import QSettings
        QSettings("deutschmark", "AlertAlert").setValue("onboarded", True)
        self._onboarding = False
        self._show_add()

    def _submit_url(self, text):
        text = (text or "").strip()
        if text:
            self.url_input.setText(text)
            self.on_load_url()

    def _tour_done(self):
        self._say("That's all. Crop, trim, then press Export clip.")
        self.setFocus()

    # --- first-time setup / dependencies ---
    def _check_dependencies(self):
        """Look for the tools off the UI thread: starting yt-dlp.exe takes seconds."""
        self._deps_check = DepsCheckWorker()
        self._deps_check.done.connect(self._on_deps_checked)
        self._run(self._deps_check)

    def _show_setup(self, results):
        self.welcome.hide()
        if self.deps:
            self.deps.hide(); self.deps.deleteLater()
        self.deps = DepsConsentOverlay(
            self.centralWidget(), results, self._setup_install, self._setup_continue)
        self.deps.setGeometry(self.centralWidget().rect())
        self.deps.show(); self.deps.raise_()

    def _setup_install(self, tools):
        self.deps.set_busy(True)
        self.deps_worker = DepsInstallWorker(tools)
        self.deps_worker.progress.connect(self.deps.set_progress)
        self.deps_worker.status.connect(self.deps.set_status)
        self.deps_worker.finished_ok.connect(self._setup_continue)
        self.deps_worker.failed.connect(self.deps.set_error)
        self._run(self.deps_worker)

    def _setup_continue(self):
        from PySide6.QtCore import QSettings
        QSettings("deutschmark", "AlertAlert").setValue("onboarded", True)
        if self.deps:
            self.deps.hide(); self.deps.deleteLater(); self.deps = None
        self._show_add()  # the _onboarding flag persists → first clip starts the tour

    def resizeEvent(self, event):
        super().resizeEvent(event)
        for name in ("welcome", "empty", "deps", "drop_hint"):
            s = getattr(self, name, None)
            if s is not None:
                s.setGeometry(self.centralWidget().rect())
        self._place_queue()
        if getattr(self, "tour", None) and self.tour.isVisible():
            QTimer.singleShot(0, self.tour.relayout)

    def closeEvent(self, event):
        """Stop running tools first: an export must not live on as an orphan ffmpeg,
        and Qt aborts when a thread is destroyed while it runs."""
        self.player.stop(); self.aud_player.stop()
        for w in list(self._workers):
            if hasattr(w, "cancel"):
                w.cancel()
        for w in list(self._workers):
            w.wait(3000 if hasattr(w, "cancel") else 50)
        super().closeEvent(event)

    # --- queue toggle / sample / drag-and-drop ---
    def _place_queue(self):
        show = self._queue_choice if self._queue_choice is not None else self.width() >= self.NARROW
        self.qpanel.setVisible(show)
        self.qtoggle_btn.setVisible(not show)

    def _toggle_queue(self):
        self._queue_choice = not self.qpanel.isVisible()
        self._place_queue()

    def on_sample(self):
        sample = INTERNAL_DIR / "static" / "sample.mp4"
        if sample.exists():           # bundled — loads instantly, no download
            self._add_source(str(sample), "Sample clip")
        else:                         # dev fallback
            self.url_input.setText(SAMPLE_URL); self.on_load_url()

    def dragEnterEvent(self, event):
        md = event.mimeData()
        if md.hasUrls() or md.hasText():
            event.acceptProposedAction()
            self.drop_hint.setGeometry(self.centralWidget().rect())
            self.drop_hint.show(); self.drop_hint.raise_()

    def dragLeaveEvent(self, event):
        self.drop_hint.hide()

    def dropEvent(self, event):
        self.drop_hint.hide()
        md = event.mimeData()
        files = [(u.toLocalFile(), "") for u in md.urls() if u.isLocalFile()]
        links = [u.toString() for u in md.urls() if u.scheme() in ("http", "https")]
        if not files and not links and md.text().strip().startswith(("http://", "https://")):
            links = [md.text().strip()]
        if files:
            self._probe(files)
        for link in links:
            self.url_input.setText(link); self.on_load_url()
        event.acceptProposedAction()

    # --- source loading ---
    def _add_change(self, delta):
        self._adding = max(0, self._adding + delta)
        busy = self._adding > 0
        self.load_btn.setText("Adding…" if busy else "Add URL")
        self.load_btn.setEnabled(not busy)
        self.file_btn.setText("Cancel" if busy else "Add file")
        # When the add happens from the EmptyScreen overlay (onboarding / empty
        # queue), the main editor's button above is hidden behind it — mirror the
        # busy state onto the overlay or it looks frozen mid-download.
        if self.empty.isVisible():
            self.empty.set_busy(busy)

    def _set_add_status(self, text, kind=""):
        self.add_lbl.setText(text); self.add_lbl.setVisible(bool(text))
        restyle(self.add_lbl, kind=kind)
        if self.empty.isVisible():
            self.empty.set_status(text, kind)

    def on_load_url(self):
        url = self.url_input.text().strip().strip('"')
        if not url:
            return
        if os.path.isfile(url):  # a path pasted from Explorer
            self.url_input.clear(); self._probe([(url, "")]); return
        if " " in url or "." not in url:
            self._set_add_status(explain_download_error("is not a valid url"), "error"); return
        self._add_change(1); self._set_add_status("Looking for the video…")
        self.dl = DownloadWorker(url)
        self.dl.progress.connect(self._set_add_status)
        self.dl.finished_ok.connect(self._on_downloaded)
        self.dl.failed.connect(self._dl_failed)
        self.dl.cancelled.connect(self._dl_cancelled)
        self._run(self.dl)

    def _add_file_or_cancel(self):
        self._cancel_adding() if self._adding else self.on_open_file()

    def _cancel_adding(self):
        for w in list(self._workers):
            if isinstance(w, DownloadWorker):
                w.cancel()

    def on_open_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Add video", str(Path.home()),
            "Videos (*.mp4 *.mov *.mkv *.webm *.avi *.m4v *.gif);;All files (*.*)")
        if path:
            self._add_source(path)

    def _on_downloaded(self, path, title):
        self._add_change(-1); self._set_add_status("")
        self.url_input.clear()
        self._add_source(path, title)

    def _dl_failed(self, msg):
        # keep _onboarding armed so a successful retry still starts the tour;
        # the add screen is still showing for the retry.
        self._add_change(-1); self._set_add_status(msg, "error")

    def _dl_cancelled(self):
        self._add_change(-1); self._set_add_status("Download cancelled.")

    @staticmethod
    def _short(name, n=26):
        return name if len(name) <= n else name[: n - 1] + "…"

    def _add_source(self, path, title=""):
        self._probe([(path, title)])

    def _probe(self, files):
        self._set_add_status("Reading the file…")
        self.probe = ProbeWorker(files)
        self.probe.probed.connect(self._on_probed)
        self._run(self.probe)

    def _on_probed(self, path, title, w, h, dur):
        name = (title or "").strip() or Path(path).name
        if not w or dur <= 0:
            if Path(path).suffix.lower() in IMAGE_TYPES:
                msg = "That's a picture. Add a video first, then use Swap sound or picture."
            elif not Path(FFPROBE).exists() and not shutil.which(FFPROBE):
                msg = "FFmpeg isn't installed yet. Open App > Check dependencies to install it."
            else:
                msg = f"Can't read {self._short(name, 40)}. It has no picture, or the file is damaged."
            self._set_add_status(msg, "error")
            return
        self._set_add_status("")
        item = QueueItem(path, w, h, dur)
        if name.lower().startswith("clip.") or not name:   # generic download filename
            name = f"Clip {len(self.queue) + 1}"
        item.name = name
        self.queue.append(item)
        li = QListWidgetItem(name); li.setToolTip(name)  # hover to see full name
        self.queue_list.addItem(li)
        self._refresh_queue_ui()
        self.welcome.hide(); self.empty.hide()  # leave the start screen now that there's a clip
        if self.deps:
            self.deps.hide()
        self.queue_list.setCurrentRow(len(self.queue) - 1)  # -> _select_row loads it
        self.setFocus()   # shortcuts work at once, without a click first
        if self._onboarding:           # first clip during onboarding — run the guided editing tour
            self._onboarding = False
            QTimer.singleShot(450, self.tour.start)

    # --- queue: select / save / restore ---
    def _refresh_queue_ui(self):
        n = len(self.queue)
        self.qhdr.setText(f"Clips  {n}" if n else "Clips")
        self.remove_btn.setEnabled(n > 0 and not self._exporting)
        self.export_all_btn.setText("Cancel" if self._exporting else "Export all")
        self.export_all_btn.setEnabled(n > 0 and not self._single)
        self.export_btn.setText("Cancel export" if self._single else "Export clip")
        restyle(self.export_btn, busy=self._single)
        self.export_btn.setEnabled(n > 0 and not self._exporting)

    def _mark_row(self, i):
        it, row = self.queue[i], self.queue_list.item(i)
        row.setText({"ok": "✓  ", "fail": "✕  ", "busy": "…  "}.get(it.status, "") + it.name)
        row.setToolTip(f"{it.name}\n{it.error}" if it.error else it.name)

    def _select_row(self, row):
        if not (0 <= row < len(self.queue)):
            return
        self._save_live()
        self.cur = row
        self._load_item(self.queue[row])

    def _save_live(self):
        if not (0 <= self.cur < len(self.queue)) or not self.clip_path:
            return
        it = self.queue[self.cur]
        it.crop = self.view.crop.crop_px()
        it.ratio = self._current_ratio_name()
        it.zoom = self.zoom.value()
        it.trim_in, it.trim_out = self.trim_in, self.trim_out
        it.audio_src, it.image_src = self.audio_src, self.image_src
        it.out_name = self.out_name.text()

    def _set_steps_enabled(self, on):
        # everything that needs a loaded clip to mean anything
        for w in (self.crop_group, self.export_group, self.swap_group, self.out_name,
                  self.play_btn, self.vol, self.scrub):
            w.setEnabled(on)
        self.trim_lbl.setVisible(on); self.time_lbl.setVisible(on); self.crop_note.setVisible(on)

    def _load_item(self, it):
        self.clip_path = it.path
        self.duration = it.duration
        self.trim_in, self.trim_out = it.trim_in, it.trim_out
        self.audio_src, self.image_src = it.audio_src, it.image_src
        self.out_name.setText(it.out_name)
        self.view.set_source_size(it.w, it.h)
        self.ratio_btns[it.ratio].setChecked(True)
        self.zoom.blockSignals(True); self.zoom.setValue(it.zoom); self.zoom.blockSignals(False)
        self.zoom_lbl.setText(f"{it.zoom}%")
        self.view.crop.apply_ratio(RATIOS.get(it.ratio), it.zoom / 100)
        if it.crop:
            self.view.crop._set(QRectF(*it.crop))
        self._ensure_audio_device()  # rebind to the default sink (first-launch silent-preview guard)
        self.player.setSource(QUrl.fromLocalFile(it.path))
        self.player.play(); self.player.pause()  # show first frame but start paused (no loud autoplay loop)
        self.scrub.set_min_gap(0.1 / it.duration)
        self.scrub.set_position(self.trim_in / it.duration)
        self._set_steps_enabled(True)   # steps come alive once a clip is loaded
        self._refresh_fades()
        self._update_trim_lbl(); self._update_ovr_lbl()
        self._say(f"{it.w} × {it.h} source")
        self._show_wave(it)

    def _show_wave(self, it):
        if it.wave is not None:
            self.scrub.set_wave(it.wave, "This clip has no sound" if it.wave.isNull() else "")
            return
        self.scrub.set_wave(None)
        worker = WaveformWorker(it.path, DOWNLOADS_DIR / f"wave_{uuid.uuid4().hex}.png")

        def ready(png):
            it.wave = QPixmap(png) if png else QPixmap()
            if png:
                Path(png).unlink(missing_ok=True)
            if 0 <= self.cur < len(self.queue) and self.queue[self.cur] is it:
                self._show_wave(it)
        worker.done.connect(ready, Qt.QueuedConnection)
        worker.ready = ready
        self._run(worker)

    def _remove_item(self):
        row = self.queue_list.currentRow()
        if row < 0 or self._exporting:
            return
        self.queue.pop(row)
        self.cur = -1
        self.queue_list.blockSignals(True); self.queue_list.takeItem(row); self.queue_list.blockSignals(False)
        self._refresh_queue_ui()
        if self.queue:
            new = min(row, len(self.queue) - 1)
            self.queue_list.blockSignals(True); self.queue_list.setCurrentRow(new); self.queue_list.blockSignals(False)
            self._select_row(new)
        else:
            self.clip_path = None
            self.player.setSource(QUrl())
            self.scrub.set_wave(None); self.scrub.set_position(0.0)
            self._set_steps_enabled(False)
            self._say("")
            self._show_add()  # mid-session: back to the add screen, not the welcome

    # --- playback ---
    def _set_volume(self, v):
        self.audio.setVolume(v / 100.0)
        self.aud_out.setVolume(v / 100.0)

    def _ensure_audio_device(self):
        """Rebind the preview audio outputs to the current default device. Works
        around a first-launch race (seen right after installing tools) where the
        default audio sink isn't ready at startup, so the first preview is silent
        until the app is restarted. Export is unaffected (it uses ffmpeg)."""
        try:
            dev = QMediaDevices.defaultAudioOutput()
            if dev is not None and not dev.isNull():
                self.audio.setDevice(dev)
                self.aud_out.setDevice(dev)
        except Exception:
            pass

    def _fade_secs(self, seg):
        v = seg.currentData()
        return 0.0 if v == "off" else float(v)

    def _apply_fade_gain(self, sec):
        """Scale the live preview volume by the audio fade envelope so it sounds
        like the export."""
        base = self.vol.value() / 100.0
        out = self.trim_out if self.trim_out > self.trim_in else self.duration
        g = fade_gain(sec, self.trim_in, out,
                      self._fade_secs(self.afade_in), self._fade_secs(self.afade_out))
        self.audio.setVolume(base * g)
        self.aud_out.setVolume(base * g)

    def _refresh_fades(self):
        """Push fade lengths to the timeline so the ramps are drawn where export
        will apply them."""
        d = self.duration
        if not d:
            self.scrub.set_fades(0, 0, 0, 0); return
        self.scrub.set_fades(self._fade_secs(self.afade_in) / d, self._fade_secs(self.afade_out) / d,
                             self._fade_secs(self.vfade_in) / d, self._fade_secs(self.vfade_out) / d)

    def _reflect_playback(self, state):
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.play_btn.setIcon(paint_icon("pause" if playing else "play", 18, INK))

    def _seek_frac(self, frac):
        self.player.setPosition(int(frac * self.duration * 1000))
        self._sync_swapped_sound(frac * self.duration)

    def _sync_swapped_sound(self, sec):
        """A swapped sound starts with the trim, as it does in the export."""
        if self.audio_src:
            self.aud_player.setPosition(max(0, int((sec - self.trim_in) * 1000)))

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            if self.audio_src:
                self.aud_player.pause()
        else:
            sec = self.player.position() / 1000
            if sec >= self.trim_out - 0.05 or sec < self.trim_in:
                sec = self.trim_in
                self.player.setPosition(int(sec * 1000))
            self.player.play()
            if self.audio_src:
                self._sync_swapped_sound(sec)
                self.aud_player.play()

    def on_position(self, ms):
        sec = ms / 1000
        # keep preview playback inside the user's trim bounds (loop within in→out)
        if (self.duration and self.trim_out > self.trim_in
                and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState):
            if sec >= self.trim_out or sec < self.trim_in - 0.05:
                self.player.setPosition(int(self.trim_in * 1000)); sec = self.trim_in
                if self.audio_src:
                    self._sync_swapped_sound(sec); self.aud_player.play()
        self._apply_fade_gain(sec)
        if self.duration:
            self.scrub.set_position(sec / self.duration)
        self.time_lbl.setText(f"{self._fmt(sec)} / {self._fmt(self.duration)}")

    def _on_scrub_trim(self, in_frac, out_frac):
        if not self.duration:
            return
        self.trim_in = in_frac * self.duration
        self.trim_out = out_frac * self.duration
        self._update_trim_lbl()

    def keyPressEvent(self, event):
        busy = any(s is not None and s.isVisible() for s in (self.welcome, self.empty, self.deps, self.tour))
        if busy or not self.queue or isinstance(self.focusWidget(), QLineEdit):
            return super().keyPressEvent(event)
        k = event.key()
        ctrl = event.modifiers() & Qt.ControlModifier
        shift = event.modifiers() & Qt.ShiftModifier
        pos = self.player.position()
        move = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0), Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}.get(k)
        if shift and move:
            self.view.crop.nudge(move[0] * 0.01, move[1] * 0.01)
        elif k == Qt.Key_Space:
            self.toggle_play()
        elif k == Qt.Key_I:
            self.set_in()
        elif k == Qt.Key_O:
            self.set_out()
        elif k == Qt.Key_Left:
            self._seek_ms(pos - 1000)
        elif k == Qt.Key_Right:
            self._seek_ms(pos + 1000)
        elif k == Qt.Key_Comma:
            self._seek_ms(pos - 100)
        elif k == Qt.Key_Period:
            self._seek_ms(pos + 100)
        elif k == Qt.Key_J:
            self._seek_ms(pos - 5000)
        elif k == Qt.Key_L:
            self._seek_ms(pos + 5000)
        elif k == Qt.Key_Home:
            self._seek_ms(0)
        elif k == Qt.Key_End:
            self._seek_ms(self.duration * 1000)
        elif k == Qt.Key_Up:
            self.vol.setValue(min(100, self.vol.value() + 5))
        elif k == Qt.Key_Down:
            self.vol.setValue(max(0, self.vol.value() - 5))
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom.setValue(min(self.zoom.maximum(), self.zoom.value() + 5))
        elif k == Qt.Key_Minus:
            self.zoom.setValue(max(self.zoom.minimum(), self.zoom.value() - 5))
        elif k == Qt.Key_R:
            self.zoom.setValue(100); self.set_ratio("Original")
        elif k == Qt.Key_E and ctrl:
            self._export_all()
        elif k == Qt.Key_PageDown:
            self.queue_list.setCurrentRow(min(self.cur + 1, len(self.queue) - 1))
        elif k == Qt.Key_PageUp:
            self.queue_list.setCurrentRow(max(self.cur - 1, 0))
        else:
            return super().keyPressEvent(event)

    def _seek_ms(self, ms):
        end = max(0, int(self.duration * 1000) - 60)  # the very end shows no frame
        self.player.setPosition(int(max(0, min(ms, end))))
        self._sync_swapped_sound(self.player.position() / 1000)

    def on_player_duration(self, ms):
        if ms > 0 and self.duration <= 0:
            self.duration = ms / 1000
            self.trim_out = self.duration
            self._update_trim_lbl()

    # --- crop ---
    def _current_ratio_name(self):
        for n, b in self.ratio_btns.items():
            if b.isChecked():
                return n
        return "Original"

    def set_ratio(self, name):
        self.ratio_btns[name].setChecked(True)
        crop = self.view.crop
        crop.apply_ratio(RATIOS[name], self.zoom.value() / 100, crop.rect().center())

    def _on_zoom(self, value):
        self.zoom_lbl.setText(f"{value}%")
        self.set_ratio(self._current_ratio_name())

    def _crop_changed(self):
        self.view.viewport().update()
        self._update_crop_note()

    def _update_crop_note(self):
        size = self.res.currentData()
        x, y, w, h = self.view.crop.crop_px()
        if self.image_src:
            text = "The image fills the square, so the crop box is off."
        elif abs(w / h - 1) < 0.02:
            text = f"Fills the whole {size} × {size} alert."
        else:
            text = f"Fits inside the {size} × {size} alert, with black bars " + \
                   ("above and below." if w > h else "left and right.")
        self.crop_note.setText(text)

    # --- trim ---
    def set_in(self):
        self.trim_in = min(self.player.position() / 1000, max(0.0, self.duration - 0.1))
        if self.trim_in >= self.trim_out:
            self.trim_out = min(self.duration, self.trim_in + 0.1)
        self._update_trim_lbl()

    def set_out(self):
        self.trim_out = max(self.player.position() / 1000, min(0.1, self.duration))
        if self.trim_out <= self.trim_in:
            self.trim_in = max(0.0, self.trim_out - 0.1)
        self._update_trim_lbl()

    def _update_trim_lbl(self):
        def part(label, secs):
            return f'<span style="color:{MUTED};">{label}</span> {self._fmt(secs)}'
        self.trim_lbl.setText("&nbsp;&nbsp;&nbsp;".join((
            part("Start", self.trim_in), part("End", self.trim_out),
            part("Length", self.trim_out - self.trim_in))))
        if self.duration:
            self.scrub.set_region(self.trim_in / self.duration, self.trim_out / self.duration)

    # --- overrides ---
    def _update_ovr_lbl(self):
        swapped = []
        if self.audio_src:
            swapped.append(f"Sound: {self._short(Path(self.audio_src).name)}")
        if self.image_src:
            swapped.append(f"Picture: {self._short(Path(self.image_src).name)}")
        self.ovr_lbl.setText("\n".join(swapped) or "Using the clip's own sound and picture.")
        self.clear_ovr_btn.setVisible(bool(swapped))
        self._reflect_overrides()

    def _reflect_overrides(self):
        """Make the preview show what export will use: still image instead of
        video, and the swapped audio instead of the clip's own."""
        self.view.show_image(self.image_src)  # None reverts to the video
        self.crop_group.setEnabled(not self.image_src)
        self._update_crop_note()
        if self.audio_src:
            self.audio.setMuted(True)
            self.aud_player.setSource(QUrl.fromLocalFile(self.audio_src))
            if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._sync_swapped_sound(self.player.position() / 1000)
                self.aud_player.play()
        else:
            self.audio.setMuted(False)
            self.aud_player.stop()

    def on_audio_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose audio", str(Path.home()),
            "Audio/Video (*.mp3 *.wav *.aac *.m4a *.flac *.ogg *.opus *.mp4 *.mov *.mkv);;All files (*.*)")
        if path:
            if not probe_media_file(path)["has_audio"]:
                self._say("That file has no sound. Pick another one.", "error"); return
            self.audio_src = path; self._update_ovr_lbl()

    def on_audio_url(self):
        from PySide6.QtWidgets import QInputDialog
        url, ok = QInputDialog.getText(self, "Swap sound", "Paste a link to take the sound from:")
        if ok and url.strip():
            self._say("Getting the sound…")
            item = self.queue[self.cur]
            self.aud_url_btn.setEnabled(False)
            self.aud_worker = AudioWorker(url.strip())
            self.aud_worker.done.connect(lambda path: self._audio_ready(path, item))
            self.aud_worker.failed.connect(self._audio_failed)
            self._run(self.aud_worker)

    def _audio_ready(self, path, item):
        """The user may have moved to another clip while the sound was loading."""
        self.aud_url_btn.setEnabled(True)
        item.audio_src = path
        if self.queue and self.queue[self.cur] is item:
            self.audio_src = path; self._update_ovr_lbl()
        self._say("The new sound is in.", "ok")

    def _audio_failed(self, msg):
        self.aud_url_btn.setEnabled(True)
        self._say(msg, "error")

    def on_image_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose image", str(Path.home()),
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif);;All files (*.*)")
        if path:
            if QPixmap(path).isNull():
                self._say("Can't read that image. Try a PNG or JPG.", "error"); return
            self.image_src = path; self._update_ovr_lbl()

    def on_clear_overrides(self):
        self.audio_src = None; self.image_src = None; self._update_ovr_lbl()

    # --- export ---
    def _out_path(self, it, out_dir):
        stem = safe_output_stem(it.out_name)
        if not stem:
            title = safe_output_stem(re.sub(r"[/\\]", " ", it.name))[:24].strip()
            return out_dir / f"alert_{title}_{uuid.uuid4().hex[:6]}.mp4"
        out, n = out_dir / f"{stem}.mp4", 2
        while out.exists():  # don't clobber an existing file with the same name
            out, n = out_dir / f"{stem} ({n}).mp4", n + 1
        return out

    def _export_worker(self, it, out_dir):
        crop = it.crop if it.crop else (0, 0, it.w - it.w % 2, it.h - it.h % 2)
        trim = (it.trim_in, it.trim_out if it.trim_out > it.trim_in else it.duration)
        return ExportWorker(it.path, str(self._out_path(it, out_dir)), crop, trim,
                            int(self.res.currentData()), int(self.preset.currentData()),
                            (self.normalize.currentData() == "on"),
                            int(self.buffer.currentData()), it.audio_src, it.image_src,
                            self._fade_secs(self.afade_in), self._fade_secs(self.afade_out),
                            self._fade_secs(self.vfade_in), self._fade_secs(self.vfade_out))

    def on_export(self):
        if self._single:
            self.ex.cancel(); return
        if not self.clip_path or self._exporting:
            return
        self._save_live()
        out_dir = self._output_dir()
        if out_dir is None:
            return
        self.player.pause(); self.aud_player.pause()
        self.ex = self._export_worker(self.queue[self.cur], out_dir)
        self.ex.progress.connect(self._export_progress)
        self.ex.finished_ok.connect(self._exported)
        self.ex.failed.connect(lambda msg: self._export_over(msg, "error"))
        self.ex.cancelled.connect(lambda: self._export_over("Export cancelled. Nothing was saved."))
        self._single = True
        self.bar.setValue(0); self.bar.show()
        self._say("Exporting…")
        self._run(self.ex)
        self._refresh_queue_ui()

    def _export_progress(self, pct):
        self.bar.setValue(pct)
        self._say(f"Exporting… {pct}%")

    def _exported(self, path):
        self._last_output = path
        self._export_over(f"Saved {Path(path).name}", "ok")
        self.reveal_btn.show()

    def _export_over(self, text, kind=""):
        self._single = False
        self.bar.hide()
        self._refresh_queue_ui()
        self._say(text, kind)

    # --- export all (batch) ---
    def _export_all(self):
        if self._exporting:
            self._eq = []
            self._batch_worker.cancel(); return
        if not self.queue or self._single:
            return
        self._save_live()
        if self._output_dir() is None:
            return
        self.player.pause(); self.aud_player.pause()
        self._exporting = True
        self._eq = list(range(len(self.queue)))
        self._eq_total = len(self._eq)
        self._eq_done = 0
        for i, it in enumerate(self.queue):
            it.status = it.error = ""; self._mark_row(i)
        self.qbar.setValue(0); self.qbar.show()
        self._refresh_queue_ui()
        self._export_next()

    def _export_next(self):
        out_dir = self._output_dir() if self._eq else None
        if out_dir is None:
            self._batch_finished(); return
        idx = self._eq.pop(0)
        it = self.queue[idx]
        it.status = "busy"; self._mark_row(idx)
        self._say(f"Exporting {self._eq_done + 1} of {self._eq_total}: {self._short(it.name, 40)}")
        self._batch_worker = worker = self._export_worker(it, out_dir)
        worker.progress.connect(self._eq_progress)
        worker.finished_ok.connect(lambda p, i=idx: self._eq_item_done(i, "ok"))
        worker.failed.connect(lambda m, i=idx: self._eq_item_done(i, "fail", m))
        worker.cancelled.connect(lambda i=idx: self._eq_item_done(i, ""))
        self._run(worker)

    def _eq_progress(self, pct):
        overall = int((self._eq_done + pct / 100) / max(1, self._eq_total) * 100)
        self.qbar.setValue(min(99, overall))

    def _eq_item_done(self, idx, status, error=""):
        it = self.queue[idx]
        it.status, it.error = status, error
        self._mark_row(idx)
        self._eq_done += 1
        self._export_next()

    def _batch_finished(self):
        self._exporting = False
        self.qbar.hide()
        self._refresh_queue_ui()
        batch = self.queue[:self._eq_total]
        ok = sum(it.status == "ok" for it in batch)
        failed = [it for it in batch if it.status == "fail"]
        if failed:
            self._say(f"Saved {ok} of {self._eq_total}. {self._short(failed[0].name, 30)}: {failed[0].error}", "error")
        elif ok < self._eq_total:
            self._say(f"Stopped. Saved {ok} of {self._eq_total}.")
        else:
            self._say(f"Saved all {ok} clips." if ok > 1 else "Saved the clip.", "ok")
        if ok and hasattr(os, "startfile"):  # reveal the exports (Explorer focuses an existing window)
            try:
                os.startfile(str(get_output_dir()))
            except OSError:
                pass

    @staticmethod
    def _fmt(secs):
        tenths = round(max(0, secs) * 10)
        return f"{tenths // 600}:{tenths % 600 // 10:02d}.{tenths % 10}"


QSS = f"""
QMainWindow, QDialog, QMessageBox {{ background: {BG}; }}
QWidget {{ color: {TEXT}; font-family: 'Segoe UI Variable Text', 'Segoe UI', sans-serif; font-size: 13px; }}
QLabel {{ background: transparent; }}
QWidget:disabled {{ color: {DIM}; }}

#side, #panel, #panelScroll, #qpanel {{ background: {PANEL}; }}
#side {{ border-left: 1px solid {LINE}; }}
#qpanel {{ border-right: 1px solid {LINE}; }}
#foot {{ background: {PANEL}; border-top: 1px solid {LINE}; }}
#rule {{ background: {LINE}; margin: 0; }}

#step {{ font-size: 15px; font-weight: 600; padding: 2px 4px 2px 0; }}
#section {{ font-size: 13px; font-weight: 600; }}
#fieldlabel {{ color: {MUTED}; }}
#muted {{ color: {MUTED}; font-size: 12px; }}
#mono {{ font-family: 'Cascadia Mono', Consolas, monospace; font-size: 12px; }}
#statusline {{ color: {MUTED}; font-size: 12px; }}
#statusline[kind="ok"], #emptyStatus[kind="ok"] {{ color: {GOOD}; }}
#statusline[kind="error"], #emptyStatus[kind="error"] {{ color: {BAD}; }}

QPushButton {{ background: {RAISED}; border: 1px solid {LINE}; border-radius: 8px; padding: 7px 14px; }}
QPushButton:hover {{ background: {HOVER}; }}
QPushButton:pressed {{ background: {WELL}; }}
QPushButton:focus {{ border-color: {TEXT}; }}
QPushButton:disabled {{ color: {DIM}; background: {PANEL}; }}
QPushButton#small {{ padding: 5px 10px; }}
QPushButton#icon {{ padding: 6px; min-width: 20px; }}
QPushButton#play {{ background: {ACCENT}; border-color: {ACCENT}; padding: 6px; min-width: 32px; }}
QPushButton#play:hover {{ background: {ACCENT_HI}; }}
QPushButton#play:focus {{ border: 2px solid {TEXT}; padding: 5px; }}
QPushButton#play:disabled {{ background: {RAISED}; border-color: {LINE}; }}
QPushButton#primary {{ background: {ACCENT}; color: {INK}; border: 2px solid {ACCENT}; font-size: 15px; font-weight: 700; padding: 9px 14px; }}
QPushButton#primary:hover {{ background: {ACCENT_HI}; border-color: {ACCENT_HI}; }}
QPushButton#primary:pressed {{ background: {ACCENT_LO}; border-color: {ACCENT_LO}; }}
QPushButton#primary:focus {{ border-color: {TEXT}; }}
QPushButton#primary:disabled {{ background: {RAISED}; border-color: {RAISED}; color: {DIM}; }}
QPushButton#primary[busy="true"] {{ background: {RAISED}; border-color: {ACCENT}; color: {TEXT}; }}
QPushButton#link {{ background: transparent; border: 1px solid transparent; color: {ACCENT}; padding: 2px 4px; }}
QPushButton#link:hover {{ color: {ACCENT_HI}; }}
QPushButton#link:focus {{ border-color: {TEXT}; }}
QPushButton#chip {{ padding: 6px 4px; }}
QPushButton#chip:checked {{ background: {PICKED}; border-color: {ACCENT}; color: {ACCENT}; font-weight: 600; }}
QPushButton#chip:checked:focus {{ border: 2px solid {TEXT}; padding: 5px 3px; }}
QPushButton#chip:checked:disabled {{ border-color: {LINE}; color: {DIM}; background: {PANEL}; }}
#segbox {{ background: {WELL}; border: 1px solid {LINE}; border-radius: 8px; }}
QPushButton#seg {{ background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 4px 2px; font-size: 12px; color: {MUTED}; }}
QPushButton#seg:hover {{ color: {TEXT}; }}
QPushButton#seg:checked {{ background: {PICKED}; color: {ACCENT}; font-weight: 600; }}
QPushButton#seg:checked:focus {{ border-color: {TEXT}; }}
QPushButton#seg:disabled {{ color: {DIM}; }}
QPushButton#seg:checked:disabled {{ background: {RAISED}; color: {DIM}; }}

QLineEdit {{ background: {WELL}; border: 1px solid {LINE}; border-radius: 8px; padding: 7px 10px; selection-background-color: {ACCENT}; selection-color: {INK}; }}
QLineEdit:focus {{ border-color: {ACCENT}; }}
QListWidget {{ background: transparent; border: 1px solid transparent; border-radius: 8px; outline: none; }}
QListWidget:focus {{ border-color: {TEXT}; }}
QListWidget::item {{ padding: 8px; border-radius: 6px; margin-bottom: 2px; border-left: 3px solid transparent; }}
QListWidget::item:hover {{ background: {RAISED}; }}
QListWidget::item:selected {{ background: {PICKED}; color: {TEXT}; border-left: 3px solid {ACCENT}; }}
QProgressBar {{ background: {WELL}; border: none; border-radius: 3px; max-height: 6px; min-height: 6px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QSlider {{ min-height: 20px; }}
QSlider::groove:horizontal {{ height: 4px; background: {LINE}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {MUTED}; border-radius: 2px; }}
QSlider::sub-page:horizontal:disabled {{ background: {LINE}; }}
QSlider::handle:horizontal {{ background: {TEXT}; border: 2px solid {TEXT}; width: 11px; height: 11px; margin: -6px 0; border-radius: 7px; }}
QSlider::handle:horizontal:hover, QSlider::handle:horizontal:focus {{ background: {ACCENT}; }}
QSlider::handle:horizontal:disabled {{ background: {DIM}; border-color: {DIM}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {HOVER}; border-radius: 3px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {DIM}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {LINE}; padding: 5px 7px; }}
QMenuBar {{ background: {PANEL}; color: {MUTED}; border-bottom: 1px solid {LINE}; }}
QMenuBar::item {{ padding: 5px 12px; background: transparent; }}
QMenuBar::item:selected {{ background: {RAISED}; color: {TEXT}; }}
QMenu {{ background: {RAISED}; border: 1px solid {LINE}; padding: 4px; }}
QMenu::item {{ padding: 7px 26px 7px 22px; border-radius: 4px; }}
QMenu::item:selected {{ background: {PICKED}; color: {ACCENT}; }}
QMenu::separator {{ height: 1px; background: {LINE}; margin: 4px 8px; }}

#drophint {{ background: rgba(13,21,33,0.93); border: 3px dashed {ACCENT}; border-radius: 16px; color: {ACCENT}; font-size: 22px; font-weight: 700; }}
#emptyWordmark {{ font-size: 28px; font-weight: 800; }}
#emptyTitle {{ font-family: 'Segoe UI Variable Display', 'Segoe UI', sans-serif; font-size: 30px; font-weight: 700; }}
#emptySub {{ color: {MUTED}; font-size: 15px; }}
#emptyStatus {{ color: {MUTED}; font-size: 13px; }}
#emptyInput {{ background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.18); border-radius: 12px; padding: 13px 16px; font-size: 14px; }}
#emptyInput:focus {{ border-color: {ACCENT}; }}
QPushButton#ctaAmber {{ background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #FFC468, stop:1 {ACCENT}); color: {INK}; border: 2px solid {ACCENT}; border-radius: 23px; min-height: 42px; max-height: 42px; font-size: 16px; font-weight: 700; padding: 0 28px; }}
QPushButton#ctaAmber:hover {{ background: {ACCENT_HI}; border-color: {ACCENT_HI}; }}
QPushButton#ctaAmber:pressed {{ background: {ACCENT_LO}; border-color: {ACCENT_LO}; }}
QPushButton#ctaAmber:focus {{ border-color: {TEXT}; }}
QPushButton#ctaAmber:disabled {{ background: #6B5A37; border-color: #6B5A37; color: #E4CFA2; }}
QPushButton#ctaGhost {{ background: rgba(255,255,255,0.07); border: 2px solid rgba(255,255,255,0.18); border-radius: 23px; min-height: 42px; max-height: 42px; font-size: 15px; font-weight: 600; padding: 0 24px; }}
QPushButton#ctaGhost:hover {{ background: rgba(255,255,255,0.13); }}
QPushButton#ctaGhost:focus {{ border-color: {TEXT}; }}
QPushButton#skipLink {{ background: transparent; border: 1px solid transparent; color: {MUTED}; font-size: 14px; padding: 4px 12px; }}
QPushButton#skipLink:hover {{ color: {TEXT}; }}
QPushButton#skipLink:focus {{ border-color: {TEXT}; }}
#welcomeCard {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 16px; }}
#welcomeTitle {{ font-family: 'Segoe UI Variable Display', 'Segoe UI', sans-serif; font-size: 25px; font-weight: 700; }}
#welcomeSub {{ color: {MUTED}; font-size: 14px; }}
#depsRows {{ background: {WELL}; border-radius: 10px; }}
#depsMark {{ color: {DIM}; font-weight: 700; }}
#depsMark[ok="true"] {{ color: {GOOD}; }}
#tourCard {{ background: {RAISED}; border: 1px solid {LINE}; border-radius: 12px; }}
#tourCounter {{ color: {ACCENT}; font-size: 12px; font-weight: 600; }}
#tourTitle {{ font-size: 17px; font-weight: 700; }}
#tourBody {{ color: {MUTED}; }}
"""


def prepare_app(app):
    """Same look on every PC: Fusion draws all of it, so a light Windows theme can't
    put pale text on a white dialog, and the title bar follows the dark window."""
    app.setStyle("Fusion")
    app.styleHints().setColorScheme(Qt.ColorScheme.Dark)
    app.setStyleSheet(QSS)


def run_selftest(video_path, result_path):
    """Headless: prove this (possibly frozen) build can decode+play the clip.
    Writes a one-line result to result_path. Exit 0 = playable."""
    app = QApplication(sys.argv)
    player = QMediaPlayer()
    ao = QAudioOutput(); player.setAudioOutput(ao)
    vw = QGraphicsVideoItem()
    scene = QGraphicsScene(); scene.addItem(vw)
    gv = QGraphicsView(scene); player.setVideoOutput(vw); gv.show()
    state = {"err": None}
    player.errorOccurred.connect(lambda e, m: state.__setitem__("err", f"{e} {m}"))
    player.setSource(QUrl.fromLocalFile(video_path))
    player.play()
    code = {"v": 1}

    def check():
        ok = state["err"] is None and player.hasVideo() and player.position() > 0
        Path(result_path).write_text(
            f"error={state['err']} hasVideo={player.hasVideo()} "
            f"pos={player.position()} OK={ok}", encoding="utf-8")
        code["v"] = 0 if ok else 2
        app.quit()

    QTimer.singleShot(4500, check)
    app.exec()
    return code["v"]


BANNER = r"""
    _    _           _   _      _    _           _   _
   / \  | | ___ _ __| |_| |    / \  | | ___ _ __| |_| |
  / _ \ | |/ _ \ '__| __| |   / _ \ | |/ _ \ '__| __| |
 / ___ \| |  __/ |  | |_|_|  / ___ \| |  __/ |  | |_|_|
/_/   \_\_|\___|_|   \__(_) /_/   \_\_|\___|_|   \__(_)

  Alert! Alert! — log terminal. Close this window to hide it next launch.
"""


def attach_console():
    """Allocate a console window for this (windowed) app and route stdout/stderr
    to it, then print the banner. Windows only. Returns True on success."""
    if sys.platform != "win32":
        return False
    import ctypes
    k = ctypes.windll.kernel32
    if not k.GetConsoleWindow():
        if not k.AllocConsole():
            return False
    try:
        sys.stdout = open("CONOUT$", "w", buffering=1, encoding="utf-8", errors="replace")
        sys.stderr = open("CONOUT$", "w", buffering=1, encoding="utf-8", errors="replace")
    except OSError:
        return False
    print(BANNER, flush=True)
    return True


def detach_console():
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.FreeConsole()


def run_selftest_deps(result_path):
    """Headless: exercise the real dependency-install path (yt-dlp) in this
    (possibly frozen) build, so a progress_cb signature mismatch between
    native_app and app can't ship undetected. Exit 0 = install path works."""
    QApplication(sys.argv)
    prog = {"n": 0}
    res = {"v": None}
    w = DepInstallWorker(["yt-dlp"])
    w.progress.connect(lambda p, l: prog.__setitem__("n", prog["n"] + 1))
    w.done.connect(lambda ok, msg: res.__setitem__("v", (ok, msg)))
    w.run()
    ok, msg = res["v"] or (False, "no result")
    Path(result_path).write_text(
        f"ok={ok} progress_events={prog['n']} msg={msg}", encoding="utf-8")
    return 0 if ok else 2


def run_selftest_batch(result_path):
    """Headless: run the real _export_all over a 2-item queue (distinct crop/trim)
    in this (possibly frozen) build. Exit 0 = both items exported."""
    import tempfile
    from PySide6.QtCore import QTimer
    app = QApplication(sys.argv)
    tmp = Path(tempfile.gettempdir())
    c1, c2 = tmp / "_aa_b1.mp4", tmp / "_aa_b2.mp4"
    for c, sz, d in ((c1, "1280x720", 3), (c2, "640x480", 3)):
        subprocess.run([FFMPEG, "-y", "-v", "quiet", "-f", "lavfi", "-i",
                        f"testsrc=duration={d}:size={sz}:rate=24", "-f", "lavfi", "-i",
                        f"sine=frequency=300:duration={d}", "-c:v", "libx264", "-pix_fmt",
                        "yuv420p", "-c:a", "aac", str(c)], env=get_env())
    w = MainWindow()  # NOT shown — keeps the event loop free
    it0 = QueueItem(str(c1), 1280, 720, 3.0); it0.crop = (280, 0, 720, 720); it0.trim_in, it0.trim_out = 0.5, 2.0
    it1 = QueueItem(str(c2), 640, 480, 3.0); it1.crop = (185, 0, 270, 480); it1.trim_in, it1.trim_out = 0.0, 1.5
    w.queue = [it0, it1]
    for it in w.queue:
        w.queue_list.addItem(QListWidgetItem(it.name))
    w.cur = -1
    code = {"v": 2}

    def poll():
        if getattr(w, "_eq_total", 0) and not w._exporting:
            ok = all(it.status == "ok" for it in w.queue)
            Path(result_path).write_text(
                f"ok={ok} statuses={[it.status for it in w.queue]}", encoding="utf-8")
            code["v"] = 0 if ok else 2
            app.quit()

    QTimer.singleShot(200, w._export_all)
    t = QTimer(); t.timeout.connect(poll); t.start(300)
    QTimer.singleShot(60000, app.quit)
    app.exec()
    for c in (c1, c2):
        try: c.unlink()
        except OSError: pass
    return code["v"]


# Bump when the disclaimer text changes materially (forces re-acceptance).
# Stored under its own QSettings key so it can never be coincidentally
# satisfied by the onboarding/tour flag or any other dev-set state.
DISCLAIMER_VERSION = "1"


def require_disclaimer_acceptance() -> bool:
    """One-time acceptable-use acknowledgment. Returns True if accepted, False otherwise.

    Gated on its own dedicated QSettings key (disclaimer/accepted_version);
    never reuse `onboarded` or other flags here — a dev clearing the tour state
    must not bypass legal acceptance.
    """
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QMessageBox

    settings = QSettings("deutschmark", "AlertAlert")
    if settings.value("disclaimer/accepted_version", "", type=str) == DISCLAIMER_VERSION:
        return True

    box = QMessageBox()
    # Keep the bare app name as the window title — WaveLink / Windows audio
    # session naming picks up window titles, and a subtitle here showed up as
    # "Alert! Alert! - Acceptable Use" in capture tools.
    box.setWindowTitle("Alert! Alert!")
    box.setIcon(QMessageBox.Information)
    box.setTextFormat(Qt.RichText)
    box.setText("<b>Before you start using Alert! Alert!</b>")
    box.setInformativeText(
        "Alert! Alert! is a general-purpose video utility. It does not download, "
        "host, or distribute any copyrighted content. URL loading is delegated to "
        "<b>yt-dlp</b> &mdash; an independent open-source project &mdash; and media "
        "decoding/encoding to <b>FFmpeg</b>. Alert! Alert! does not contain any "
        "video-downloading code itself.<br><br>"
        "<b>You are solely responsible</b> for ensuring you have the legal right to "
        "download, modify, or redistribute any content you process with this tool. "
        "Use it on video you own, video you have permission to use, or content "
        "available under licenses that permit reuse. Respect the copyright of the "
        "original creators and the terms of service of any platform you interact "
        "with.<br><br>"
        "The authors of Alert! Alert! accept <b>no liability</b> for misuse. The "
        "software is provided \"as is\" without warranty of any kind, as set out "
        "in the LICENSE file."
    )
    accept_btn = box.addButton("I understand and accept", QMessageBox.AcceptRole)
    quit_btn = box.addButton("Quit", QMessageBox.RejectRole)
    # Default to Quit so Enter doesn't auto-accept legal terms via muscle memory.
    box.setDefaultButton(quit_btn)
    box.exec()

    if box.clickedButton() is accept_btn:
        settings.setValue("disclaimer/accepted_version", DISCLAIMER_VERSION)
        return True
    return False


def main():
    if "--selftest" in sys.argv:
        i = sys.argv.index("--selftest")
        return run_selftest(sys.argv[i + 1], sys.argv[i + 2])
    if "--selftest-deps" in sys.argv:
        i = sys.argv.index("--selftest-deps")
        return run_selftest_deps(sys.argv[i + 1])
    if "--selftest-batch" in sys.argv:
        i = sys.argv.index("--selftest-batch")
        return run_selftest_batch(sys.argv[i + 1])
    app = QApplication(sys.argv)
    app.setApplicationName("Alert! Alert!")
    app.setApplicationDisplayName("Alert! Alert!")  # consistent name for capture/audio tools
    prepare_app(app)
    # Optional log terminal alongside the app (off by default).
    from PySide6.QtCore import QSettings
    if QSettings("deutschmark", "AlertAlert").value("show_console", False, type=bool) \
            or "--console" in sys.argv:
        attach_console()
    if not require_disclaimer_acceptance():
        return 0
    win = MainWindow()
    win.show()
    code = app.exec()
    if any(w.isRunning() for w in win._workers):
        os._exit(code)  # a stuck network call must not keep the closed app alive
    return code


if __name__ == "__main__":
    raise SystemExit(main())
