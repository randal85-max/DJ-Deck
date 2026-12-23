#!/usr/bin/env python3
"""MixDeck DJ Workstation - Developed by CA Randal Rodrigues.

A two-deck DJ mixing desktop program. It opens in its own window (no web browser),
imports whole folders of songs and videos, and remembers the library between sessions.

Run from source:
    pip install PySide6 mutagen imageio-ffmpeg
    python mixdeck_dj.py

The screen and the audio engine (Web Audio API) are embedded at the bottom of this file.
They are drawn by Qt WebEngine, which is built into the program, and are served only to
this program's own window over a private, key-protected loopback address (127.0.0.1).
Nothing is sent to the internet.
"""
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

APP_NAME = "MixDeck DJ Workstation"
AUTHOR = "CA Randal Rodrigues"
TITLE = f"{APP_NAME}  -  Developed by {AUTHOR}"
VERSION = "1.0.0"

NATIVE_AUDIO = {".mp3", ".wav", ".ogg", ".flac"}          # decoded directly by the engine
CONVERT_AUDIO = {".m4a", ".aac", ".wma", ".aiff", ".aif", ".opus"}
VIDEO = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".mpg", ".mpeg", ".flv"}
SUPPORTED = NATIVE_AUDIO | CONVERT_AUDIO | VIDEO
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # hide ffmpeg's console
CONVERSIONS = set()  # running converters, stopped when the program closes


def ffmpeg_path():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def run_ffmpeg(args, target):
    """Run ffmpeg into a temporary name, then move into place. Raises on failure."""
    exe = ffmpeg_path()
    if not exe:
        raise RuntimeError("The media converter (ffmpeg) is not available.")
    stem, ext = os.path.splitext(target)
    part = f"{stem}.{threading.get_ident()}.part{ext}"
    process = subprocess.Popen([exe, "-nostdin", "-y", "-loglevel", "error", *args, part],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=NO_WINDOW)
    CONVERSIONS.add(process)
    try:
        process.wait()
    finally:
        CONVERSIONS.discard(process)
    if process.returncode != 0 or not os.path.exists(part):
        if os.path.exists(part):
            os.remove(part)
        raise RuntimeError("This file has no readable audio or is damaged.")
    os.replace(part, target)


def read_info(path):
    """Fast tag reading: title, artist, BPM, key and duration without decoding the file."""
    base, ext = os.path.splitext(os.path.basename(path))
    artist, _, title = base.partition(" - ")
    if not title:
        artist, title = "Unknown Artist", base
    info = {"title": title.strip(), "artist": artist.strip(), "bpm": 0, "key": "",
            "duration": 0, "video": ext.lower() in VIDEO}
    try:
        import mutagen
        media = mutagen.File(path, easy=True)
        if media is not None:
            info["duration"] = round(float(getattr(media.info, "length", 0) or 0), 2)
            tags = media.tags or {}
            for field, names in (("title", ("title", "TIT2")), ("artist", ("artist", "TPE1")),
                                 ("bpm", ("bpm", "TBPM")), ("key", ("initialkey", "TKEY"))):
                for name in names:
                    try:
                        value = tags[name]
                    except Exception:
                        continue
                    value = str(value[0] if isinstance(value, list) else value).strip()
                    if not value:
                        continue
                    if field == "bpm":
                        try:
                            bpm = float(value)
                            info["bpm"] = round(bpm, 2) if 40 <= bpm <= 250 else 0
                        except ValueError:
                            pass
                    else:
                        info[field] = value
                    break
    except Exception:
        pass  # an unreadable tag must never stop an import
    return info


class Library:
    """Tracks and playlists saved on disk. Only registered files can ever be read."""

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.file = os.path.join(folder, "library.json")
        self.cache = tempfile.mkdtemp(prefix="mixdeck-")
        self.lock = threading.RLock()
        self.tracks, self.playlists, self.next_id = {}, {}, 1
        self.by_path = {}
        self.dirty = False
        self.scan = {"running": False, "found": 0, "done": 0, "ids": []}
        self.load()

    def load(self):
        try:
            with open(self.file, encoding="utf-8") as handle:
                data = json.load(handle)
            for track in data.get("tracks", []):
                self.tracks[track["id"]] = track
                self.by_path[os.path.normcase(track["path"])] = track["id"]
            self.playlists = data.get("playlists", {})
            self.next_id = data.get("next_id", len(self.tracks) + 1)
        except FileNotFoundError:
            pass
        except Exception:
            # keep a damaged file for recovery instead of silently overwriting it
            shutil.copyfile(self.file, self.file + ".damaged")

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            keep = [t for t in self.tracks.values() if not t.get("temp")]
            part = self.file + ".part"
            with open(part, "w", encoding="utf-8") as handle:
                json.dump({"tracks": keep, "playlists": self.playlists, "next_id": self.next_id}, handle)
            os.replace(part, self.file)
            self.dirty = False

    def add(self, path, temp=False, name=None):
        path = os.path.abspath(path)
        key = os.path.normcase(path)
        with self.lock:
            if key in self.by_path:
                return self.tracks[self.by_path[key]]
        info = read_info(path)
        if name:  # uploaded copy: take the title from the original file name
            base = os.path.splitext(name)[0]
            artist, _, title = base.partition(" - ")
            info["title"], info["artist"] = (title, artist) if title else (base, "Unknown Artist")
        with self.lock:
            if key in self.by_path:
                return self.tracks[self.by_path[key]]
            track = {"id": f"d{self.next_id}", "path": path, "offset": 0, "analyzed": False, "temp": temp, **info}
            self.next_id += 1
            self.tracks[track["id"]] = track
            self.by_path[key] = track["id"]
            self.dirty = True
            return track

    def scan_folder(self, root):
        with self.lock:
            if self.scan["running"]:
                return False
            self.scan = {"running": True, "found": 0, "done": 0, "ids": []}
        threading.Thread(target=self._scan, args=(root,), daemon=True).start()
        return True

    def _scan(self, root):
        try:
            paths = []
            for folder, _, files in os.walk(root):
                paths += [os.path.join(folder, f) for f in files
                          if os.path.splitext(f)[1].lower() in SUPPORTED]
                self.scan["found"] = len(paths)
            for path in sorted(paths, key=str.lower):
                try:
                    with self.lock:
                        is_new = os.path.normcase(os.path.abspath(path)) not in self.by_path
                    track = self.add(path)
                    if is_new:
                        self.scan["ids"].append(track["id"])
                except Exception:
                    pass
                self.scan["done"] += 1
            self.save()
        finally:
            self.scan["running"] = False

    def public(self, track):
        return {k: v for k, v in track.items() if k != "path"}

    def audio_file(self, track, rate):
        """Path of something the engine can decode (converting video / AAC etc. if needed)."""
        path = track["path"]
        if os.path.splitext(path)[1].lower() in NATIVE_AUDIO:
            return path
        stamp = f"{path}|{os.path.getmtime(path)}|{rate}"
        target = os.path.join(self.cache, hashlib.sha1(stamp.encode()).hexdigest() + ".flac")
        if not os.path.exists(target):
            run_ffmpeg(["-i", path, "-vn", "-ac", "2", "-ar", str(rate), "-sample_fmt", "s16"], target)
        return target

    def video_file(self, track):
        """A picture-only WebM preview the screen can always play."""
        path = track["path"]
        stamp = f"{path}|{os.path.getmtime(path)}|video"
        target = os.path.join(self.cache, hashlib.sha1(stamp.encode()).hexdigest() + ".webm")
        if not os.path.exists(target):
            run_ffmpeg(["-i", path, "-an", "-sn", "-map", "0:v:0", "-vf", "scale=-2:360,fps=25",
                        "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "900k",
                        "-g", "25", "-pix_fmt", "yuv420p"], target)
        return target

    def close(self):
        self.save()
        for process in list(CONVERSIONS):
            process.kill()
            process.wait()
        shutil.rmtree(self.cache, ignore_errors=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, library, pick_folder=None, pick_files=None, pick_save=None, music=None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.library = library
        self.key = secrets.token_urlsafe(24)
        self.pick_folder, self.pick_files, self.pick_save = pick_folder, pick_files, pick_save
        self.music = music or os.path.join(os.path.expanduser("~"), "Music")
        self.url = f"http://127.0.0.1:{self.server_address[1]}/?k={self.key}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass  # the window closing a video stream mid-way is normal


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", kind="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, kind):
        size = os.path.getsize(path)
        start, end = 0, size - 1
        header = self.headers.get("Range", "")
        if header.startswith("bytes="):
            first, _, last = header[6:].split(",")[0].partition("-")
            try:
                if first:
                    start, end = int(first), min(int(last) if last else end, end)
                else:
                    start = max(0, size - int(last))
            except ValueError:
                return self.reply(416)
            if start > end:
                return self.reply(416)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(path, "rb") as handle:
            handle.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = handle.read(min(left, 1 << 18))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def route(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        host = self.headers.get("Host", "")
        allowed = host == f"127.0.0.1:{self.server.server_address[1]}"
        if not allowed or not secrets.compare_digest(query.get("k", ""), self.server.key):
            self.reply(403, {"error": "forbidden"})
            return None, None
        return url.path, query

    def do_GET(self):
        if self.path == "/favicon.ico":
            return self.reply(204)
        path, query = self.route()
        if path is None:
            return
        lib = self.server.library
        if path == "/":
            return self.reply(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/library":
            with lib.lock:
                return self.reply(200, {"tracks": [lib.public(t) for t in lib.tracks.values()],
                                        "playlists": lib.playlists})
        if path == "/api/scan":
            since = int(query.get("since", 0))
            scan = lib.scan
            running = scan["running"]
            ids = scan["ids"][since:]
            with lib.lock:
                new = [lib.public(lib.tracks[i]) for i in ids if i in lib.tracks]
            return self.reply(200, {"running": running, "found": scan["found"], "done": scan["done"],
                                    "tracks": new, "next": since + len(ids)})
        if path in ("/api/audio", "/api/video"):
            track = lib.tracks.get(query.get("id", ""))
            if not track or not os.path.isfile(track["path"]):
                return self.reply(404, {"error": "The file was moved or deleted."})
            try:
                if path == "/api/video":
                    return self.send_file(lib.video_file(track), "video/webm")
                return self.send_file(lib.audio_file(track, int(query.get("rate", 48000))), "application/octet-stream")
            except (ConnectionError, BrokenPipeError):
                return None
            except Exception as error:
                return self.reply(500, {"error": str(error)})
        return self.reply(404, {"error": "not found"})

    def save_recording(self, query, length):
        """Write a finished mix to disk. A cancelled or failed save never loses the recording."""
        name = os.path.basename(query.get("name", "MixDeck-mix.webm").replace("\\", "/"))
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".webm", ".wav"):
            return self.reply(415, {"error": "Unsupported recording type."})
        backup = os.path.join(self.server.music, "MixDeck recordings")
        os.makedirs(backup, exist_ok=True)
        safe = os.path.join(backup, name)
        left = length
        with open(safe, "wb") as out:  # on disk before anything else can go wrong
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 18))
                if not chunk:
                    break
                out.write(chunk)
                left -= len(chunk)
        chosen = self.server.pick_save(name) if self.server.pick_save else ""
        if chosen:
            if not chosen.lower().endswith(ext):
                chosen += ext
            try:
                shutil.move(safe, chosen)
                return self.reply(200, {"path": os.path.normpath(chosen), "backup": False})
            except OSError:
                pass  # for example a read-only folder; the copy in Music stays
        return self.reply(200, {"path": os.path.normpath(safe), "backup": True})

    def do_POST(self):
        path, query = self.route()
        if path is None:
            return
        lib = self.server.library
        length = int(self.headers.get("Content-Length", 0))
        if path == "/api/upload":
            # a file dragged onto the window: keep a temporary copy for this session
            name = os.path.basename(query.get("name", "file").replace("\\", "/"))
            ext = os.path.splitext(name)[1].lower()
            if ext not in SUPPORTED:
                self.rfile.read(length)
                return self.reply(415, {"error": "Unsupported file type."})
            handle, target = tempfile.mkstemp(suffix=ext, dir=lib.cache)
            with os.fdopen(handle, "wb") as out:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 18))
                    if not chunk:
                        break
                    out.write(chunk)
                    left -= len(chunk)
            return self.reply(200, lib.public(lib.add(target, temp=True, name=name)))
        if path == "/api/recording":
            return self.save_recording(query, length)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.reply(400, {"error": "bad request"})
        if path == "/api/import-folder":
            folder = data.get("folder") or (self.server.pick_folder() if self.server.pick_folder else "")
            if not folder or not os.path.isdir(folder):
                return self.reply(200, {"started": False})
            return self.reply(200, {"started": lib.scan_folder(folder)})
        if path == "/api/import-files":
            files = self.server.pick_files() if self.server.pick_files else []
            tracks = [lib.public(lib.add(f)) for f in files if os.path.splitext(f)[1].lower() in SUPPORTED]
            lib.save()
            return self.reply(200, {"tracks": tracks})
        with lib.lock:
            if path == "/api/update":
                track = lib.tracks.get(data.get("id"))
                if track:
                    for field in ("bpm", "key", "offset", "duration", "analyzed"):
                        if field in data:
                            track[field] = data[field]
                    lib.dirty = True
            elif path == "/api/playlists":
                lib.playlists = data.get("playlists", {})
                lib.dirty = True
            elif path == "/api/remove":
                for track_id in data.get("ids", []):
                    track = lib.tracks.pop(track_id, None)
                    if track:
                        lib.by_path.pop(os.path.normcase(track["path"]), None)
                        lib.dirty = True
            else:
                return self.reply(404, {"error": "not found"})
            lib.save()
        return self.reply(200, {"ok": True})


def run_window():
    # Audio must start without a "click first" restriction and keep running when minimised.
    flags = ("--autoplay-policy=no-user-gesture-required --disable-background-timer-throttling "
             "--disable-renderer-backgrounding")
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = (
        os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "") + " " + flags).strip()
    try:
        from PySide6.QtCore import QObject, QStandardPaths, Qt, QUrl, Signal
        from PySide6.QtGui import QColor, QKeySequence, QShortcut
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
        from PySide6.QtWebEngineWidgets import QWebEngineView
        from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox
        from shiboken6 import delete
    except ImportError:
        sys.exit("Missing packages. Install them with:  pip install PySide6 mutagen imageio-ffmpeg")

    class Dialogs(QObject):
        """Lets the server thread open a native dialog on the window thread and wait for it."""
        request = Signal(object)

        def __init__(self):
            super().__init__()
            self.window = None
            self.request.connect(lambda job: job(), Qt.ConnectionType.QueuedConnection)

        def ask(self, make):
            done, result = threading.Event(), []

            def job():
                try:
                    result.append(make())
                finally:
                    done.set()

            self.request.emit(job)
            done.wait()
            return result[0] if result else None

        def folder(self):
            return self.ask(lambda: QFileDialog.getExistingDirectory(
                self.window, "Choose your music / video folder")) or ""

        def files(self):
            pattern = " ".join("*" + e for e in sorted(SUPPORTED))
            picked = self.ask(lambda: QFileDialog.getOpenFileNames(
                self.window, "Add songs and videos", "", f"Songs and videos ({pattern})"))
            return picked[0] if picked else []

        def save(self, name):
            ext = os.path.splitext(name)[1].lstrip(".")
            picked = self.ask(lambda: QFileDialog.getSaveFileName(
                self.window, "Save your mix", os.path.join(music, name), f"{ext.upper()} audio (*.{ext})"))
            return picked[0] if picked else ""

    class Page(QWebEnginePage):
        def __init__(self, profile, home, parent):
            super().__init__(profile, parent)
            self.home = home

        def acceptNavigationRequest(self, url, kind, is_main_frame):
            return url.scheme() == "blob" or url.toString().startswith(self.home)

        def javaScriptConsoleMessage(self, level, message, line, source):
            if sys.stderr:
                print(f"[screen] {message} (line {line})", file=sys.stderr)

    class Window(QMainWindow):
        def __init__(self, url):
            super().__init__()
            self.setWindowTitle(TITLE)
            self.closing = False
            self.profile = QWebEngineProfile(self)  # nothing from the screen is written to disk
            self.view = QWebEngineView(self)
            page = Page(self.profile, url.split("?")[0], self.view)
            page.setBackgroundColor(QColor("#0b0b0e"))
            settings = page.settings()
            settings.setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, False)
            settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, True)
            page.fullScreenRequested.connect(self.full_screen)
            self.view.setPage(page)
            self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
            self.setCentralWidget(self.view)
            self.view.load(QUrl(url))
            self.view.loadFinished.connect(self.fit_to_screen)
            QShortcut(QKeySequence("F11"), self, lambda: self.showMaximized() if self.isFullScreen()
                      else self.showFullScreen())
            self.resize(1440, 900)
            self.setMinimumSize(900, 600)

        def full_screen(self, request):
            request.accept()
            if request.toggleOn():
                self.showFullScreen()
            else:
                self.showMaximized()

        def fit_to_screen(self, *_):
            # the desk and library together are about 1360 x 1290; scale to suit the screen
            fit = min(self.view.width() / 1360, self.view.height() / 1290)
            self.view.setZoomFactor(max(0.65, min(1.15, fit)))

        def resizeEvent(self, event):
            super().resizeEvent(event)
            self.fit_to_screen()

        def closeEvent(self, event):
            """Warn before closing while a mix is still being recorded."""
            if self.closing:
                event.accept()
                return
            event.ignore()
            self.view.page().runJavaScript(
                "typeof rec !== 'undefined' && (rec.on || rec.busy)", 0, self.confirm_close)

        def confirm_close(self, recording):
            if recording is True:
                answer = QMessageBox.question(
                    self, APP_NAME, "A mix is still being recorded and has not been saved.\nClose anyway?")
                if answer != QMessageBox.StandardButton.Yes:
                    return
            self.closing = True
            self.close()

    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Randal.MixDeckDJ")
    app = QApplication(sys.argv[:1])
    app.setApplicationName("MixDeckDJ")
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(VERSION)
    data = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation) \
        or os.path.join(os.path.expanduser("~"), ".mixdeck")
    music = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MusicLocation) \
        or os.path.expanduser("~")
    library = Library(data)
    dialogs = Dialogs()
    server = Server(library, dialogs.folder, dialogs.files, dialogs.save, music)
    window = Window(server.url)
    dialogs.window = window
    window.showMaximized()
    code = app.exec()
    delete(window.view.page())  # the page must go before its profile
    library.close()
    return code


PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>MixDeck DJ Workstation - Developed by CA Randal Rodrigues</title>
<style>/*! tailwindcss v4.3.5 | MIT License | https://tailwindcss.com */
@layer properties{@supports (((-webkit-hyphens:none)) and (not (margin-trim:block))) or ((-moz-orient:inline) and (not (color:rgb(from red r g b)))){*,:before,:after,::backdrop{--tw-translate-x:0;--tw-translate-y:0;--tw-translate-z:0;--tw-space-y-reverse:0;--tw-border-style:solid;--tw-gradient-position:initial;--tw-gradient-from:#0000;--tw-gradient-via:#0000;--tw-gradient-to:#0000;--tw-gradient-stops:initial;--tw-gradient-via-stops:initial;--tw-gradient-from-position:0%;--tw-gradient-via-position:50%;--tw-gradient-to-position:100%;--tw-leading:initial;--tw-font-weight:initial;--tw-tracking:initial;--tw-shadow:0 0 #0000;--tw-shadow-color:initial;--tw-shadow-alpha:100%;--tw-inset-shadow:0 0 #0000;--tw-inset-shadow-color:initial;--tw-inset-shadow-alpha:100%;--tw-ring-color:initial;--tw-ring-shadow:0 0 #0000;--tw-inset-ring-color:initial;--tw-inset-ring-shadow:0 0 #0000;--tw-ring-inset:initial;--tw-ring-offset-width:0px;--tw-ring-offset-color:#fff;--tw-ring-offset-shadow:0 0 #0000;--tw-blur:initial;--tw-brightness:initial;--tw-contrast:initial;--tw-grayscale:initial;--tw-hue-rotate:initial;--tw-invert:initial;--tw-opacity:initial;--tw-saturate:initial;--tw-sepia:initial;--tw-drop-shadow:initial;--tw-drop-shadow-color:initial;--tw-drop-shadow-alpha:100%;--tw-drop-shadow-size:initial}}}@layer theme{:root,:host{--font-sans:-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", "Noto Sans", Arial, sans-serif, "Apple Color Emoji", "Segoe UI Emoji", "Segoe UI Symbol", "Noto Color Emoji";--font-mono:ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;--color-red-400:oklch(70.4% .191 22.216);--color-orange-400:oklch(75% .183 55.934);--color-orange-500:oklch(70.5% .213 47.604);--color-amber-300:oklch(87.9% .169 91.605);--color-cyan-300:oklch(86.5% .127 207.078);--color-cyan-400:oklch(78.9% .154 211.53);--color-zinc-100:oklch(96.7% .001 286.375);--color-zinc-400:oklch(70.5% .015 286.067);--color-zinc-500:oklch(55.2% .016 285.938);--color-zinc-600:oklch(44.2% .017 285.786);--color-zinc-800:oklch(27.4% .006 286.033);--color-zinc-900:oklch(21% .006 285.885);--color-black:#000;--color-white:#fff;--spacing:.25rem;--text-xs:.75rem;--text-xs--line-height:calc(1 / .75);--text-sm:.875rem;--text-sm--line-height:calc(1.25 / .875);--text-lg:1.125rem;--text-lg--line-height:calc(1.75 / 1.125);--text-2xl:1.5rem;--text-2xl--line-height:calc(2 / 1.5);--text-4xl:2.25rem;--text-4xl--line-height:calc(2.5 / 2.25);--font-weight-semibold:600;--font-weight-bold:700;--font-weight-black:900;--tracking-widest:.1em;--aspect-video:16 / 9;--default-font-family:var(--font-sans);--default-mono-font-family:var(--font-mono)}}@layer base{*,:after,:before,::backdrop{box-sizing:border-box;border:0 solid;margin:0;padding:0}::file-selector-button{box-sizing:border-box;border:0 solid;margin:0;padding:0}html,:host{-webkit-text-size-adjust:100%;tab-size:4;line-height:1.5;font-family:var(--default-font-family,-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", "Noto Sans", Arial, sans-serif, "Apple Color Emoji", "Segoe UI Emoji", "Segoe UI Symbol", "Noto Color Emoji");font-feature-settings:var(--default-font-feature-settings,normal);font-variation-settings:var(--default-font-variation-settings,normal);-webkit-tap-highlight-color:transparent}hr{height:0;color:inherit;border-top-width:1px}abbr:where([title]){-webkit-text-decoration:underline dotted;text-decoration:underline dotted}h1,h2,h3,h4,h5,h6{font-size:inherit;font-weight:inherit}a{color:inherit;-webkit-text-decoration:inherit;-webkit-text-decoration:inherit;-webkit-text-decoration:inherit;text-decoration:inherit}b,strong{font-weight:bolder}code,kbd,samp,pre{font-family:var(--default-mono-font-family,ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace);font-feature-settings:var(--default-mono-font-feature-settings,normal);font-variation-settings:var(--default-mono-font-variation-settings,normal);font-size:1em}small{font-size:80%}sub,sup{vertical-align:baseline;font-size:75%;line-height:0;position:relative}sub{bottom:-.25em}sup{top:-.5em}table{text-indent:0;border-color:inherit;border-collapse:collapse}:-moz-focusring:where(:not(iframe)){outline:auto}progress{vertical-align:baseline}summary{display:list-item}ol,ul,menu{list-style:none}img,svg,video,canvas,audio,iframe,embed,object{vertical-align:middle;display:block}img,video{max-width:100%;height:auto}button,input,select,optgroup,textarea{font:inherit;font-feature-settings:inherit;font-variation-settings:inherit;letter-spacing:inherit;color:inherit;opacity:1;background-color:#0000;border-radius:0}::file-selector-button{font:inherit;font-feature-settings:inherit;font-variation-settings:inherit;letter-spacing:inherit;color:inherit;opacity:1;background-color:#0000;border-radius:0}:where(select:is([multiple],[size])) optgroup{font-weight:bolder}:where(select:is([multiple],[size])) optgroup option{padding-inline-start:20px}::file-selector-button{margin-inline-end:4px}::placeholder{opacity:1}@supports (not ((-webkit-appearance:-apple-pay-button))) or (contain-intrinsic-size:1px){::placeholder{color:currentColor}@supports (color:color-mix(in lab, red, red)){::placeholder{color:color-mix(in oklab, currentcolor 50%, transparent)}}}textarea{resize:vertical}::-webkit-search-decoration{-webkit-appearance:none}::-webkit-date-and-time-value{min-height:1lh;text-align:inherit}::-webkit-datetime-edit{display:inline-flex}::-webkit-datetime-edit-fields-wrapper{padding:0}::-webkit-datetime-edit{padding-block:0}::-webkit-datetime-edit-year-field{padding-block:0}::-webkit-datetime-edit-month-field{padding-block:0}::-webkit-datetime-edit-day-field{padding-block:0}::-webkit-datetime-edit-hour-field{padding-block:0}::-webkit-datetime-edit-minute-field{padding-block:0}::-webkit-datetime-edit-second-field{padding-block:0}::-webkit-datetime-edit-millisecond-field{padding-block:0}::-webkit-datetime-edit-meridiem-field{padding-block:0}::-webkit-calendar-picker-indicator{line-height:1}:-moz-ui-invalid{box-shadow:none}button,input:where([type=button],[type=reset],[type=submit]){appearance:button}::file-selector-button{appearance:button}::-webkit-inner-spin-button{height:auto}::-webkit-outer-spin-button{height:auto}[hidden]:where(:not([hidden=until-found])){display:none!important}}@layer components;@layer utilities{.absolute{position:absolute}.fixed{position:fixed}.relative{position:relative}.inset-0{inset:0}.bottom-4{bottom:calc(var(--spacing) * 4)}.left-1\/2{left:50%}.z-40{z-index:40}.mx-3{margin-inline:calc(var(--spacing) * 3)}.mt-1{margin-top:var(--spacing)}.mt-2{margin-top:calc(var(--spacing) * 2)}.mt-3{margin-top:calc(var(--spacing) * 3)}.mb-1{margin-bottom:var(--spacing)}.mb-2{margin-bottom:calc(var(--spacing) * 2)}.mb-3{margin-bottom:calc(var(--spacing) * 3)}.mb-5{margin-bottom:calc(var(--spacing) * 5)}.ml-1{margin-left:var(--spacing)}.flex{display:flex}.grid{display:grid}.hidden{display:none}.aspect-video{aspect-ratio:var(--aspect-video)}.h-7{height:calc(var(--spacing) * 7)}.h-64{height:calc(var(--spacing) * 64)}.w-4{width:calc(var(--spacing) * 4)}.w-12{width:calc(var(--spacing) * 12)}.w-24{width:calc(var(--spacing) * 24)}.w-\[520px\]{width:520px}.w-full{width:100%}.min-w-0{min-width:0}.flex-1{flex:1}.-translate-x-1\/2{--tw-translate-x:calc(calc(1 / 2 * 100%) * -1);translate:var(--tw-translate-x) var(--tw-translate-y)}.grid-cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}.grid-cols-4{grid-template-columns:repeat(4,minmax(0,1fr))}.grid-cols-\[1fr_auto_1fr\]{grid-template-columns:1fr auto 1fr}.grid-cols-\[190px_1fr\]{grid-template-columns:190px 1fr}.grid-cols-\[minmax\(0\,1fr\)_340px_minmax\(0\,1fr\)\]{grid-template-columns:minmax(0,1fr) 340px minmax(0,1fr)}.flex-col{flex-direction:column}.items-center{align-items:center}.items-end{align-items:flex-end}.items-start{align-items:flex-start}.justify-between{justify-content:space-between}.justify-center{justify-content:center}.justify-end{justify-content:flex-end}.gap-0\.5{gap:calc(var(--spacing) * .5)}.gap-1{gap:var(--spacing)}.gap-2{gap:calc(var(--spacing) * 2)}.gap-3{gap:calc(var(--spacing) * 3)}:where(.space-y-0\.5>:not(:last-child)){--tw-space-y-reverse:0;margin-block-start:calc(calc(var(--spacing) * .5) * var(--tw-space-y-reverse));margin-block-end:calc(calc(var(--spacing) * .5) * calc(1 - var(--tw-space-y-reverse)))}:where(.space-y-1>:not(:last-child)){--tw-space-y-reverse:0;margin-block-start:calc(var(--spacing) * var(--tw-space-y-reverse));margin-block-end:calc(var(--spacing) * calc(1 - var(--tw-space-y-reverse)))}.self-center{align-self:center}.truncate{text-overflow:ellipsis;white-space:nowrap;overflow:hidden}.overflow-hidden{overflow:hidden}.overflow-y-scroll{overflow-y:scroll}.rounded{border-radius:.25rem}.border{border-style:var(--tw-border-style);border-width:1px}.border-t{border-top-style:var(--tw-border-style);border-top-width:1px}.border-r{border-right-style:var(--tw-border-style);border-right-width:1px}.border-b{border-bottom-style:var(--tw-border-style);border-bottom-width:1px}.border-amber-300\/40{border-color:#ffd23666}@supports (color:color-mix(in lab, red, red)){.border-amber-300\/40{border-color:color-mix(in oklab, var(--color-amber-300) 40%, transparent)}}.border-white\/10{border-color:#ffffff1a}@supports (color:color-mix(in lab, red, red)){.border-white\/10{border-color:color-mix(in oklab, var(--color-white) 10%, transparent)}}.bg-black{background-color:var(--color-black)}.bg-zinc-100{background-color:var(--color-zinc-100)}.bg-gradient-to-b{--tw-gradient-position:to bottom in oklab;background-image:linear-gradient(var(--tw-gradient-stops))}.from-zinc-800{--tw-gradient-from:var(--color-zinc-800);--tw-gradient-stops:var(--tw-gradient-via-stops,var(--tw-gradient-position), var(--tw-gradient-from) var(--tw-gradient-from-position), var(--tw-gradient-to) var(--tw-gradient-to-position))}.to-zinc-900{--tw-gradient-to:var(--color-zinc-900);--tw-gradient-stops:var(--tw-gradient-via-stops,var(--tw-gradient-position), var(--tw-gradient-from) var(--tw-gradient-from-position), var(--tw-gradient-to) var(--tw-gradient-to-position))}.px-1{padding-inline:var(--spacing)}.px-2{padding-inline:calc(var(--spacing) * 2)}.px-3{padding-inline:calc(var(--spacing) * 3)}.px-4{padding-inline:calc(var(--spacing) * 4)}.px-8{padding-inline:calc(var(--spacing) * 8)}.py-0\.5{padding-block:calc(var(--spacing) * .5)}.py-1{padding-block:var(--spacing)}.py-1\.5{padding-block:calc(var(--spacing) * 1.5)}.py-2{padding-block:calc(var(--spacing) * 2)}.py-3{padding-block:calc(var(--spacing) * 3)}.pt-1{padding-top:var(--spacing)}.pt-2{padding-top:calc(var(--spacing) * 2)}.pr-2{padding-right:calc(var(--spacing) * 2)}.pr-4{padding-right:calc(var(--spacing) * 4)}.text-center{text-align:center}.text-right{text-align:right}.font-mono{font-family:var(--font-mono)}.text-2xl{font-size:var(--text-2xl);line-height:var(--tw-leading,var(--text-2xl--line-height))}.text-4xl{font-size:var(--text-4xl);line-height:var(--tw-leading,var(--text-4xl--line-height))}.text-lg{font-size:var(--text-lg);line-height:var(--tw-leading,var(--text-lg--line-height))}.text-sm{font-size:var(--text-sm);line-height:var(--tw-leading,var(--text-sm--line-height))}.text-xs{font-size:var(--text-xs);line-height:var(--tw-leading,var(--text-xs--line-height))}.text-\[10px\]{font-size:10px}.text-\[11px\]{font-size:11px}.leading-none{--tw-leading:1;line-height:1}.font-black{--tw-font-weight:var(--font-weight-black);font-weight:var(--font-weight-black)}.font-bold{--tw-font-weight:var(--font-weight-bold);font-weight:var(--font-weight-bold)}.font-semibold{--tw-font-weight:var(--font-weight-semibold);font-weight:var(--font-weight-semibold)}.tracking-widest{--tw-tracking:var(--tracking-widest);letter-spacing:var(--tracking-widest)}.text-amber-300{color:var(--color-amber-300)}.text-cyan-300{color:var(--color-cyan-300)}.text-cyan-400{color:var(--color-cyan-400)}.text-orange-400{color:var(--color-orange-400)}.text-orange-500{color:var(--color-orange-500)}.text-red-400{color:var(--color-red-400)}.text-zinc-400{color:var(--color-zinc-400)}.text-zinc-500{color:var(--color-zinc-500)}.text-zinc-600{color:var(--color-zinc-600)}.text-zinc-900{color:var(--color-zinc-900)}.shadow-xl{--tw-shadow:0 20px 25px -5px var(--tw-shadow-color,#0000001a), 0 8px 10px -6px var(--tw-shadow-color,#0000001a);box-shadow:var(--tw-inset-shadow), var(--tw-inset-ring-shadow), var(--tw-ring-offset-shadow), var(--tw-ring-shadow), var(--tw-shadow)}.ring{--tw-ring-shadow:var(--tw-ring-inset, ) 0 0 0 calc(1px + var(--tw-ring-offset-width)) var(--tw-ring-color,currentcolor);box-shadow:var(--tw-inset-shadow), var(--tw-inset-ring-shadow), var(--tw-ring-offset-shadow), var(--tw-ring-shadow), var(--tw-shadow)}.blur{--tw-blur:blur(8px);filter:var(--tw-blur, ) var(--tw-brightness, ) var(--tw-contrast, ) var(--tw-grayscale, ) var(--tw-hue-rotate, ) var(--tw-invert, ) var(--tw-saturate, ) var(--tw-sepia, ) var(--tw-drop-shadow, )}}html,body{color:#e4e4e7;-webkit-user-select:none;user-select:none;background:#0b0b0e}html{overflow-x:hidden}body{min-width:1180px;font-family:Segoe UI,system-ui,sans-serif}input[type=search],input:not([type]),#newListName{-webkit-user-select:text;user-select:text}.deck-a{--accent:#22d3ee}.deck-b{--accent:#ff6a2b}.panel{background:linear-gradient(#18181d,#121216);border:1px solid #ffffff14;border-radius:10px;padding:8px}.deck{border:1px solid var(--accent);background:linear-gradient(#18181d,#121216)}@supports (color:color-mix(in lab, red, red)){.deck{border:1px solid color-mix(in srgb, var(--accent) 35%, transparent)}}.deck{border-radius:10px;min-width:0;padding:8px}.deck.dropping{outline:2px dashed var(--accent)}.lbl{letter-spacing:.08em;color:#8b8b96;text-align:center;font-size:10px;font-weight:700}.btn{cursor:pointer;background:linear-gradient(#32323a,#222228);border:1px solid #ffffff1f;border-radius:5px;padding-top:3px;padding-bottom:3px;font-size:12px;font-weight:700;line-height:1.2}.btn:hover{filter:brightness(1.25)}.btn.active{background:var(--accent,#fbbf24);color:#0b0b0e;box-shadow:0 0 10px var(--accent,#fbbf24)}.sel{color:#e4e4e7;background:#0f0f13;border:1px solid #ffffff26;border-radius:5px;padding:2px 6px;font-size:12px}.zoom{cursor:ew-resize;touch-action:none;background:#050507;border-radius:6px;width:100%;height:64px}.overview{cursor:pointer;background:#050507;border-radius:5px;width:100%;height:44px}.jog{touch-action:none;cursor:grab;width:190px;height:190px}.jog:active{cursor:grabbing}.transport{flex:1;padding:8px 0;font-size:14px}.pad{cursor:pointer;background:#1d1d23;border:1px solid #ffffff1a;border-radius:6px;height:38px;font-size:11px;font-weight:800;box-shadow:inset 0 0 8px #0008}.pad.lit{background:var(--pad,var(--accent))}@supports (color:color-mix(in lab, red, red)){.pad.lit{background:color-mix(in srgb, var(--pad,var(--accent)) 35%, #16161b)}}.pad.lit{border-color:var(--pad,var(--accent));box-shadow:0 0 9px var(--pad,var(--accent))}@supports (color:color-mix(in lab, red, red)){.pad.lit{box-shadow:0 0 9px color-mix(in srgb, var(--pad,var(--accent)) 60%, transparent)}}.pad.hit,.pad:active{background:var(--pad,var(--accent));color:#000}.strip{flex-direction:column;align-items:center;gap:3px;display:flex}.knob{cursor:ns-resize;touch-action:none;flex-direction:column;align-items:center;display:flex}.knob .dial{background:radial-gradient(circle at 35% 30%,#4a4a55,#1b1b21);border:1px solid #000;border-radius:50%;width:34px;height:34px;position:relative;box-shadow:0 0 0 2px #2c2c34}.knob .dial:after{content:"";background:var(--accent,#fbbf24);transform-origin:1px 14px;width:2px;height:11px;transform:rotate(var(--angle,0deg));margin-left:-1px;position:absolute;top:3px;left:50%}.knob span{color:#8b8b96;margin-top:2px;font-size:9px;font-weight:700}.kill{padding:0 5px;font-size:9px}.kill.active{color:#fff;background:#ef4444;box-shadow:0 0 8px #ef4444}input[type=range]{appearance:none;cursor:pointer;background:0 0}input[type=range]::-webkit-slider-runnable-track{background:#050507;border:1px solid #ffffff1a;border-radius:4px}input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;background:linear-gradient(#e4e4e7,#8b8b96);border:1px solid #000;border-radius:3px}.vfader{writing-mode:vertical-lr;width:30px;height:120px}.vfader.up{direction:rtl}.vfader::-webkit-slider-runnable-track{width:8px}.vfader::-webkit-slider-thumb{width:26px;height:13px;margin-left:-10px}.xfader,.hfader{width:100%;height:22px}.xfader::-webkit-slider-runnable-track{height:8px}.hfader::-webkit-slider-runnable-track{height:8px}.xfader::-webkit-slider-thumb{width:18px;height:22px;margin-top:-8px}.hfader{height:14px}.hfader::-webkit-slider-thumb{width:12px;height:14px;margin-top:-4px}.folder{cursor:pointer;border-radius:4px;justify-content:space-between;padding:2px 6px;display:flex}.folder.active{color:#fcd34d;background:#fbbf2426}.folder.dropping{outline:1px dashed #fbbf24}.overlay{z-index:50;background:#07070aee;justify-content:center;align-items:center;display:flex;position:fixed;inset:0}.overlay.hidden{display:none}.trow{grid-template-columns:minmax(0,2.2fr) minmax(0,1.4fr) 70px 70px 80px 200px;align-items:center;gap:6px;padding:0 8px;font-size:13px;display:grid}.trow>*{white-space:nowrap;text-overflow:ellipsis;overflow:hidden}.thead{color:#71717a;scrollbar-gutter:stable;background:#18181b;height:22px;font-size:11px;font-weight:700;overflow-y:scroll}.thead span[data-sort]{cursor:pointer}.row{border-top:1px solid #ffffff0d;height:28px;position:absolute;left:0;right:0}.row:hover{background:#ffffff0d}#monitor video{object-fit:contain;width:100%;height:100%;position:absolute;inset:0}#monitor video.hidden{display:none}.thead::-webkit-scrollbar{width:10px}#scroller::-webkit-scrollbar{width:10px}.thead::-webkit-scrollbar{background:0 0}#scroller::-webkit-scrollbar-thumb{background:#3f3f46;border-radius:5px}@property --tw-translate-x{syntax:"*";inherits:false;initial-value:0}@property --tw-translate-y{syntax:"*";inherits:false;initial-value:0}@property --tw-translate-z{syntax:"*";inherits:false;initial-value:0}@property --tw-space-y-reverse{syntax:"*";inherits:false;initial-value:0}@property --tw-border-style{syntax:"*";inherits:false;initial-value:solid}@property --tw-gradient-position{syntax:"*";inherits:false}@property --tw-gradient-from{syntax:"<color>";inherits:false;initial-value:#0000}@property --tw-gradient-via{syntax:"<color>";inherits:false;initial-value:#0000}@property --tw-gradient-to{syntax:"<color>";inherits:false;initial-value:#0000}@property --tw-gradient-stops{syntax:"*";inherits:false}@property --tw-gradient-via-stops{syntax:"*";inherits:false}@property --tw-gradient-from-position{syntax:"<length-percentage>";inherits:false;initial-value:0%}@property --tw-gradient-via-position{syntax:"<length-percentage>";inherits:false;initial-value:50%}@property --tw-gradient-to-position{syntax:"<length-percentage>";inherits:false;initial-value:100%}@property --tw-leading{syntax:"*";inherits:false}@property --tw-font-weight{syntax:"*";inherits:false}@property --tw-tracking{syntax:"*";inherits:false}@property --tw-shadow{syntax:"*";inherits:false;initial-value:0 0 #0000}@property --tw-shadow-color{syntax:"*";inherits:false}@property --tw-shadow-alpha{syntax:"<percentage>";inherits:false;initial-value:100%}@property --tw-inset-shadow{syntax:"*";inherits:false;initial-value:0 0 #0000}@property --tw-inset-shadow-color{syntax:"*";inherits:false}@property --tw-inset-shadow-alpha{syntax:"<percentage>";inherits:false;initial-value:100%}@property --tw-ring-color{syntax:"*";inherits:false}@property --tw-ring-shadow{syntax:"*";inherits:false;initial-value:0 0 #0000}@property --tw-inset-ring-color{syntax:"*";inherits:false}@property --tw-inset-ring-shadow{syntax:"*";inherits:false;initial-value:0 0 #0000}@property --tw-ring-inset{syntax:"*";inherits:false}@property --tw-ring-offset-width{syntax:"<length>";inherits:false;initial-value:0}@property --tw-ring-offset-color{syntax:"*";inherits:false;initial-value:#fff}@property --tw-ring-offset-shadow{syntax:"*";inherits:false;initial-value:0 0 #0000}@property --tw-blur{syntax:"*";inherits:false}@property --tw-brightness{syntax:"*";inherits:false}@property --tw-contrast{syntax:"*";inherits:false}@property --tw-grayscale{syntax:"*";inherits:false}@property --tw-hue-rotate{syntax:"*";inherits:false}@property --tw-invert{syntax:"*";inherits:false}@property --tw-opacity{syntax:"*";inherits:false}@property --tw-saturate{syntax:"*";inherits:false}@property --tw-sepia{syntax:"*";inherits:false}@property --tw-drop-shadow{syntax:"*";inherits:false}@property --tw-drop-shadow-color{syntax:"*";inherits:false}@property --tw-drop-shadow-alpha{syntax:"<percentage>";inherits:false;initial-value:100%}@property --tw-drop-shadow-size{syntax:"*";inherits:false}</style>
</head>
<body>
<header class="flex items-center gap-3 px-3 py-1.5 border-b border-white/10 bg-gradient-to-b from-zinc-800 to-zinc-900">
  <div class="text-lg font-black tracking-widest"><span class="text-cyan-400">MIX</span><span class="text-orange-500">DECK</span> <span class="text-zinc-400 font-semibold text-sm">DJ WORKSTATION</span></div>
  <div class="text-xs text-amber-300 border border-amber-300/40 rounded px-2 py-0.5">Developed by CA Randal Rodrigues</div>
  <div class="flex-1"></div>
  <div id="status" class="text-xs text-zinc-400"></div>
  <span id="recTime" class="font-mono text-sm text-red-400">00:00</span>
  <select id="recFormat" class="sel" aria-label="Recording format"><option value="webm">WEBM</option><option value="wav">WAV</option></select>
  <button id="recBtn" class="btn px-3 text-red-400">● RECORD MIX</button>
  <button id="helpBtn" class="btn px-2" title="Keyboard shortcuts">⌨ KEYS</button>
</header>

<section class="px-3 pt-2 space-y-1">
  <div class="flex items-center gap-2"><span class="w-4 text-cyan-400 font-black">A</span><canvas id="zoom0" class="zoom"></canvas></div>
  <div class="flex items-center gap-2"><span class="w-4 text-orange-500 font-black">B</span><canvas id="zoom1" class="zoom"></canvas></div>
  <div class="flex justify-end gap-1 text-xs"><span class="text-zinc-500 self-center">WAVE ZOOM</span><button id="zoomOut" class="btn px-2">−</button><button id="zoomIn" class="btn px-2">+</button></div>
</section>

<main class="grid grid-cols-[minmax(0,1fr)_340px_minmax(0,1fr)] gap-2 px-3 py-1">
  <div id="deck0" class="deck deck-a"></div>
  <section id="mixer" class="panel flex flex-col gap-2">
    <div class="grid grid-cols-[1fr_auto_1fr] gap-2">
      <div id="strip0" class="strip deck-a"></div>
      <div class="flex flex-col items-center gap-1">
        <div class="lbl">MASTER</div>
        <div id="kMaster"></div>
        <canvas id="vuMaster" width="14" height="120"></canvas>
        <div id="kCueVol"></div>
        <canvas id="vuCue" width="14" height="50"></canvas>
        <button id="splitBtn" class="btn text-[10px] px-1" title="Headphone split: left ear = cue, right ear = master">SPLIT<br>PHONES</button>
      </div>
      <div id="strip1" class="strip deck-b"></div>
    </div>
    <div>
      <div class="flex justify-between lbl"><span class="text-cyan-400">A</span><span>CROSSFADER</span><span class="text-orange-500">B</span></div>
      <input id="xfader" class="xfader" type="range" min="0" max="1" step="0.005" value="0.5" aria-label="Crossfader">
      <div class="flex justify-center gap-1 mt-1">
        <button id="curveSmooth" class="btn text-[10px] px-2 active">SMOOTH BLEND</button>
        <button id="curveSharp" class="btn text-[10px] px-2">SHARP CUT</button>
      </div>
    </div>
    <div>
      <div class="lbl">VIDEO MONITOR (double-click: full screen)</div>
      <div id="monitor" class="relative w-full aspect-video bg-black rounded overflow-hidden">
        <video id="video0" class="hidden" muted playsinline preload="auto"></video>
        <video id="video1" class="hidden" muted playsinline preload="auto"></video>
        <div id="monitorHint" class="absolute inset-0 flex items-center justify-center text-[11px] text-zinc-600">Load a video on a deck</div>
      </div>
    </div>
  </section>
  <div id="deck1" class="deck deck-b"></div>
</main>

<section id="library" class="mx-3 mb-3 panel grid grid-cols-[190px_1fr] gap-3">
  <aside class="border-r border-white/10 pr-2">
    <div class="lbl mb-1">PLAYLISTS</div>
    <ul id="folders" class="space-y-0.5 text-sm"></ul>
    <button id="newList" class="btn w-full mt-2 text-xs">+ NEW PLAYLIST</button>
    <form id="newListForm" class="hidden mt-1 flex gap-1"><input id="newListName" class="sel w-full" maxlength="40" placeholder="Playlist name"><button class="btn px-2">OK</button></form>
  </aside>
  <div class="min-w-0">
    <div class="flex gap-2 mb-1 items-center">
      <input id="search" class="sel flex-1" type="search" placeholder="Search title, artist or key…">
      <span id="count" class="text-xs text-zinc-500"></span>
      <button id="importFolder" class="btn px-3 text-amber-300">📂 IMPORT FOLDER</button>
      <button id="addFiles" class="btn px-3">+ ADD FILES</button>
      <button id="analyzeBtn" class="btn px-3" title="Find BPM and key for the tracks in this list">ANALYZE BPM/KEY</button>
    </div>
    <div class="trow thead"><span data-sort="title">TITLE</span><span data-sort="artist">ARTIST</span><span data-sort="bpm">BPM</span><span data-sort="key">KEY</span><span data-sort="duration">DURATION</span><span class="text-right">LOAD</span></div>
    <div id="scroller" class="h-64 overflow-y-scroll relative"><div id="tracks" class="relative"></div></div>
    <div class="text-[11px] text-zinc-500 mt-1">Click a column title to sort. Drag files anywhere to add them, or onto a deck to load. Drag a track onto a playlist to add it.</div>
  </div>
</section>

<div id="toast" class="fixed bottom-4 left-1/2 -translate-x-1/2 bg-zinc-100 text-zinc-900 text-sm font-semibold rounded px-4 py-2 shadow-xl hidden z-40" role="status"></div>

<div id="help" class="overlay hidden">
  <div class="panel w-[520px] text-sm">
    <h2 class="text-lg font-bold mb-2">Keyboard shortcuts</h2>
    <table class="w-full"><tbody id="keys"></tbody></table>
    <p class="mt-2 text-zinc-400 text-xs">Jog wheel: drag the centre to scratch, drag the outer ring to nudge. Double-click any knob to reset it.</p>
    <p class="mt-2 text-amber-300 text-xs">MixDeck DJ Workstation — Developed by CA Randal Rodrigues</p>
    <button id="helpClose" class="btn px-4 mt-3">CLOSE</button>
  </div>
</div>

<div id="splash" class="overlay">
  <div class="text-center">
    <div class="text-4xl font-black tracking-widest"><span class="text-cyan-400">MIX</span><span class="text-orange-500">DECK</span></div>
    <div class="text-zinc-400 mb-1">DJ WORKSTATION</div>
    <div class="text-amber-300 mb-5">Developed by CA Randal Rodrigues</div>
    <button id="startBtn" class="btn px-8 py-3 text-lg">START</button>
    <div id="splashMsg" class="text-xs text-zinc-500 mt-3">Demo tracks are generated on start, no files needed.</div>
  </div>
</div>

<script>
'use strict';
const WORKLET_SOURCE = String.raw`/* AudioWorklet processors: deck transport (scratch, loop, key lock), bitcrusher, recorder tap. */
const HOP = 1024, SEARCH = 600, FADE = 256;

class DeckProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.reset();
    this.port.onmessage = (e) => this.onMessage(e.data);
  }
  reset() {
    this.L = null; this.R = null; this.len = 0;
    this.playing = false; this.pos = 0; this.rate = 1; this.bend = 0;
    this.keylock = false; this.loop = null; this.gain = 0;
    this.scratching = false; this.target = 0;
    this.fadeOld = 0; this.fadeN = 0; this.ws = null; this.seq = 0; this.blocks = 0;
  }
  onMessage(m) {
    if (m.seq !== undefined) this.seq = m.seq;
    switch (m.type) {
      case 'load':
        { const s = this.seq; this.reset(); this.seq = s; }
        this.L = m.left; this.R = m.right; this.len = m.left.length;
        break;
      case 'play':
        if (this.L) { if (this.pos >= this.len - 1) this.pos = 0; this.playing = true; this.ws = null; }
        break;
      case 'pause': this.playing = false; break;
      case 'stopAt':
        this.playing = false; this.gain = 0; this.fadeN = 0; this.ws = null;
        this.pos = this.clamp(m.pos); this.target = this.pos;
        break;
      case 'seek':
        if (this.gain > 0 && !this.scratching) { this.fadeOld = this.pos; this.fadeN = FADE; }
        this.pos = this.clamp(m.pos); this.target = this.pos; this.ws = null;
        break;
      case 'rate': this.rate = m.rate; break;
      case 'bend': this.bend = m.bend; break;
      case 'keylock': this.keylock = m.on; this.ws = null; break;
      case 'loop': this.loop = m.loop; this.ws = null; break;
      case 'scratchStart': this.scratching = true; this.target = this.pos; this.ws = null; break;
      case 'scratchMove': this.target = this.clamp(this.target + m.delta); break;
      case 'scratchEnd': this.scratching = false; this.gain = 0; this.fadeN = 0; this.ws = null; break;
    }
    this.report();
  }
  clamp(p) { return Math.max(0, Math.min(this.len, p)); }
  wrap(x) {
    const l = this.loop;
    if (l && x >= l.end && this.pos < l.end) return l.start + ((x - l.start) % (l.end - l.start));
    return x;
  }
  /* 4-point Hermite interpolation */
  read(buf, x) {
    const i = Math.floor(x), f = x - i, n = this.len;
    if (i < 0 || i >= n) return 0;
    const x0 = buf[i > 0 ? i - 1 : 0], x1 = buf[i];
    const x2 = buf[i + 1 < n ? i + 1 : n - 1], x3 = buf[i + 2 < n ? i + 2 : n - 1];
    const c1 = 0.5 * (x2 - x0), c2 = x0 - 2.5 * x1 + 2 * x2 - 0.5 * x3, c3 = 0.5 * (x3 - x0) + 1.5 * (x1 - x2);
    return ((c3 * f + c2) * f + c1) * f + x1;
  }
  /* WSOLA: find the grain start near the target that best continues the previous grain */
  bestStart(target, natural) {
    const L = this.L, n = this.len;
    let best = target, bestScore = -Infinity;
    for (let d = -SEARCH; d <= SEARCH; d += 6) {
      const s = target + d;
      if (s < 0 || s + HOP >= n) continue;
      let c = 0, e = 1e-9;
      for (let k = 0; k < HOP; k += 8) {
        const a = L[s + k], b = L[natural + k] || 0;
        c += a * b; e += a * a;
      }
      const score = c / Math.sqrt(e);
      if (score > bestScore) { bestScore = score; best = s; }
    }
    return best;
  }
  report() {
    this.port.postMessage({ type: 'pos', pos: this.pos, playing: this.playing, t: currentTime, seq: this.seq });
  }
  process(inputs, outputs) {
    const out = outputs[0], oL = out[0], oR = out[1] || out[0];
    const n = oL.length;
    if (!this.L) return true;
    let ended = false;
    for (let i = 0; i < n; i++) {
      let l = 0, r = 0;
      if (this.scratching) {
        const v = (this.target - this.pos) * (1 / (0.025 * sampleRate));
        this.pos = this.clamp(this.pos + v);
        const amp = Math.min(1, Math.abs(v) * 20);
        l = this.read(this.L, this.pos) * amp; r = this.read(this.R, this.pos) * amp;
      } else {
        if (this.playing) { if (this.gain < 1) this.gain = Math.min(1, this.gain + 1 / FADE); }
        else if (this.gain > 0) this.gain = Math.max(0, this.gain - 1 / FADE);
        if (this.gain > 0) {
          const adv = Math.max(0, this.rate * (1 + this.bend));
          if (this.keylock && Math.abs(adv - 1) > 0.0005) {
            if (!this.ws) { const p = Math.round(this.pos); this.ws = { k: 0, cur: p, prev: p - HOP }; }
            const w = this.ws;
            if (w.k >= HOP) {
              const start = this.bestStart(Math.round(this.pos), w.cur + HOP);
              w.prev = w.cur; w.cur = start; w.k = 0;
            }
            const a = 0.5 - 0.5 * Math.cos(Math.PI * w.k / HOP);
            const i1 = this.wrap(w.cur + w.k), i0 = this.wrap(w.prev + HOP + w.k);
            l = this.read(this.L, i1) * a + this.read(this.L, i0) * (1 - a);
            r = this.read(this.R, i1) * a + this.read(this.R, i0) * (1 - a);
            w.k++;
          } else {
            this.ws = null;
            l = this.read(this.L, this.pos); r = this.read(this.R, this.pos);
          }
          if (this.fadeN > 0) {
            const t = this.fadeN / FADE;
            l = l * (1 - t) + this.read(this.L, this.fadeOld) * t;
            r = r * (1 - t) + this.read(this.R, this.fadeOld) * t;
            this.fadeOld += adv; this.fadeN--;
          }
          l *= this.gain; r *= this.gain;
          this.pos += adv;
          const lp = this.loop;
          if (lp && this.pos >= lp.end) {
            this.fadeOld = this.pos; this.fadeN = FADE;
            this.pos = lp.start + ((this.pos - lp.start) % (lp.end - lp.start));
            this.ws = null;
          }
          if (this.pos >= this.len) {
            this.pos = this.len;
            if (this.playing) { this.playing = false; ended = true; }
          }
        }
      }
      oL[i] = l; if (oR !== oL) oR[i] = r;
    }
    if (ended || ++this.blocks >= 6) { this.blocks = 0; this.report(); }
    return true;
  }
}
registerProcessor('deck-processor', DeckProcessor);

class CrusherProcessor extends AudioWorkletProcessor {
  static get parameterDescriptors() {
    return [
      { name: 'bits', defaultValue: 6, minValue: 1, maxValue: 16 },
      { name: 'reduction', defaultValue: 6, minValue: 1, maxValue: 64 },
    ];
  }
  constructor() { super(); this.hold = [0, 0]; this.count = [0, 0]; }
  process(inputs, outputs, params) {
    const input = inputs[0], output = outputs[0];
    const step = Math.pow(0.5, params.bits[0] - 1), red = params.reduction[0];
    for (let c = 0; c < output.length; c++) {
      const src = input[c] || input[0], dst = output[c];
      for (let i = 0; i < dst.length; i++) {
        if (++this.count[c] >= red) {
          this.count[c] = 0;
          this.hold[c] = src ? step * Math.round(src[i] / step) : 0;
        }
        dst[i] = this.hold[c];
      }
    }
    return true;
  }
}
registerProcessor('crusher-processor', CrusherProcessor);

class TapProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.on = false; this.buf = []; this.frames = 0;
    this.port.onmessage = (e) => {
      if (e.data === 'start') { this.on = true; this.buf = []; this.frames = 0; }
      else { this.on = false; this.flush(); this.port.postMessage({ done: true }); }
    };
  }
  flush() {
    if (!this.frames) return;
    const pcm = new Int16Array(this.frames * 2);
    let o = 0;
    for (const chunk of this.buf) { pcm.set(chunk, o); o += chunk.length; }
    this.port.postMessage({ pcm }, [pcm.buffer]);
    this.buf = []; this.frames = 0;
  }
  process(inputs) {
    if (!this.on) return true;
    const inp = inputs[0], n = 128, chunk = new Int16Array(n * 2);
    const L = inp[0], R = inp[1] || inp[0];
    if (L) for (let i = 0; i < n; i++) {
      chunk[2 * i] = Math.max(-1, Math.min(1, L[i])) * 32767;
      chunk[2 * i + 1] = Math.max(-1, Math.min(1, R[i])) * 32767;
    }
    this.buf.push(chunk); this.frames += n;
    if (this.frames >= 16384) this.flush();
    return true;
  }
}
registerProcessor('tap-processor', TapProcessor);
`;
/* ===== Audio routing graph ===== */
const AC = window.AudioContext || window.webkitAudioContext;
let ctx = null, master = null;

const G = (v = 1) => { const g = ctx.createGain(); g.gain.value = v; return g; };
const BQ = (type, freq, q) => {
  const f = ctx.createBiquadFilter(); f.type = type; f.frequency.value = freq;
  if (q !== undefined) f.Q.value = q;
  return f;
};
/* For lowpass/highpass the Web Audio Q value is in dB: -3.01 dB = Butterworth. */
const BUTTER = -3.0103;
const lr4 = (type, freq) => { const a = BQ(type, freq, BUTTER), b = BQ(type, freq, BUTTER); a.connect(b); return { in: a, out: b }; };
const ramp = (param, v, tc = 0.01) => { param.cancelScheduledValues(ctx.currentTime); param.setTargetAtTime(v, ctx.currentTime, tc); };
const analyser = () => { const a = ctx.createAnalyser(); a.fftSize = 1024; return a; };
const forceStereo = (node) => { node.channelCount = 2; node.channelCountMode = 'explicit'; node.channelInterpretation = 'speakers'; return node; };

/* 3-band isolator built from Linkwitz-Riley crossovers: flat at unity, true kill at zero. */
class Isolator {
  constructor() {
    this.input = G(); this.output = G();
    const low = lr4('lowpass', 250), rest = lr4('highpass', 250);
    const lowAP = BQ('allpass', 2500, Math.SQRT1_2);
    const mid = lr4('lowpass', 2500), high = lr4('highpass', 2500);
    this.bands = { low: G(), mid: G(), high: G() };
    this.input.connect(low.in); this.input.connect(rest.in);
    low.out.connect(lowAP); lowAP.connect(this.bands.low);
    rest.out.connect(mid.in); rest.out.connect(high.in);
    mid.out.connect(this.bands.mid); high.out.connect(this.bands.high);
    Object.values(this.bands).forEach((b) => b.connect(this.output));
  }
}

/* Stem isolation: band splitting plus mid/side processing.
   bass = below 180 Hz; vocals = centre (mid) 180 Hz-6 kHz; drums = stereo sides + centre highs. */
class Stems {
  constructor() {
    this.input = forceStereo(G()); this.output = G();
    this.direct = G(1); this.processed = G(0);
    this.input.connect(this.direct); this.direct.connect(this.output);

    const low = lr4('lowpass', 180), rest = lr4('highpass', 180), lowAP = BQ('allpass', 6000, Math.SQRT1_2);
    this.input.connect(low.in); this.input.connect(rest.in);
    low.out.connect(lowAP);
    this.bass = G(); lowAP.connect(this.bass); this.bass.connect(this.processed);

    const split = ctx.createChannelSplitter(2);
    rest.out.connect(split);
    const mid = G(1), side = G(1);
    const half = (ch, sign, dest) => { const g = G(0.5 * sign); split.connect(g, ch); g.connect(dest); };
    half(0, 1, mid); half(1, 1, mid); half(0, 1, side); half(1, -1, side);

    const mv = lr4('lowpass', 6000), mh = lr4('highpass', 6000), sAP = BQ('allpass', 6000, Math.SQRT1_2);
    mid.connect(mv.in); mid.connect(mh.in); side.connect(sAP);
    this.vocals = G(); this.drumsMid = G(); this.drumsSide = G();
    mv.out.connect(this.vocals); mh.out.connect(this.drumsMid); sAP.connect(this.drumsSide);

    const merge = ctx.createChannelMerger(2), inv = G(-1);
    for (const m of [this.vocals, this.drumsMid]) { m.connect(merge, 0, 0); m.connect(merge, 0, 1); }
    this.drumsSide.connect(merge, 0, 0); this.drumsSide.connect(inv); inv.connect(merge, 0, 1);
    merge.connect(this.processed);
    this.processed.connect(this.output);
    this.levels = { vocals: 1, drums: 1, bass: 1 };
  }
  set(name, v) {
    this.levels[name] = v;
    const L = this.levels, neutral = L.vocals === 1 && L.drums === 1 && L.bass === 1;
    ramp(this.vocals.gain, L.vocals); ramp(this.bass.gain, L.bass);
    ramp(this.drumsMid.gain, L.drums); ramp(this.drumsSide.gain, L.drums);
    ramp(this.direct.gain, neutral ? 1 : 0); ramp(this.processed.gain, neutral ? 0 : 1);
  }
}

/* One assignable effect slot */
class FxSlot {
  constructor(type) {
    this.input = G(); this.output = G();
    this.dry = G(1); this.send = G(0); this.wet = G(0);
    this.input.connect(this.dry); this.dry.connect(this.output);
    this.input.connect(this.send); this.wet.connect(this.output);
    this.on = false; this.amount = 0.5; this.beats = 0.5; this.bpm = 120; this.fx = null;
    this.setType(type);
  }
  setType(type) {
    if (this.fx) { this.send.disconnect(); this.fx.output.disconnect(); this.fx.stop(); }
    this.type = type;
    this.fx = FX_BUILDERS[type]();
    this.send.connect(this.fx.input); this.fx.output.connect(this.wet);
    this.update();
  }
  update() {
    const tail = this.type === 'echo' || this.type === 'reverb';
    const beat = 60 / this.bpm;
    this.fx.time(Math.max(0.01, this.beats * beat));
    ramp(this.send.gain, this.on ? 1 : 0);
    ramp(this.wet.gain, tail ? this.amount : (this.on ? this.amount : 0));
    ramp(this.dry.gain, this.on ? (tail ? 1 - this.amount * 0.4 : 1 - this.amount) : 1);
  }
}

const lfo = (depth, dest) => {
  const o = ctx.createOscillator(), g = G(depth);
  o.connect(g); g.connect(dest); o.start();
  return o;
};
const FX_BUILDERS = {
  echo() {
    const input = G(), delay = ctx.createDelay(8), fb = G(0.5), lp = BQ('lowpass', 5000, BUTTER), output = G();
    input.connect(delay); delay.connect(lp); lp.connect(fb); fb.connect(delay); lp.connect(output);
    return { input, output, time: (t) => ramp(delay.delayTime, Math.min(8, t), 0.03), stop: () => { fb.disconnect(); delay.disconnect(); } };
  },
  reverb() {
    const input = G(), conv = ctx.createConvolver(), output = G();
    input.connect(conv); conv.connect(output);
    let last = 0;
    return {
      input, output, stop: () => conv.disconnect(),
      time: (t) => {
        const secs = Math.round(Math.max(0.3, Math.min(6, t * 2)) * 10) / 10;
        if (secs === last) return;
        last = secs;
        const n = Math.floor(secs * ctx.sampleRate), ir = ctx.createBuffer(2, n, ctx.sampleRate);
        for (let c = 0; c < 2; c++) {
          const d = ir.getChannelData(c);
          for (let i = 0; i < n; i++) d[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / n, 3);
        }
        conv.buffer = ir;
      },
    };
  },
  flanger() {
    const input = G(), delay = ctx.createDelay(0.05), fb = G(0.6), output = G(0.8);
    delay.delayTime.value = 0.005;
    input.connect(delay); delay.connect(fb); fb.connect(delay); delay.connect(output); input.connect(output);
    const o = lfo(0.0018, delay.delayTime);
    return { input, output, time: (t) => ramp(o.frequency, 1 / (t * 4), 0.02), stop: () => { o.stop(); fb.disconnect(); delay.disconnect(); } };
  },
  phaser() {
    const input = G(), output = G(0.8);
    const stages = [0, 1, 2, 3, 4, 5].map(() => BQ('allpass', 900, 0.6));
    stages.reduce((a, b) => { a.connect(b); return b; }, input).connect(output);
    input.connect(output);
    const o = ctx.createOscillator(), depth = G(700);
    o.connect(depth); stages.forEach((s) => depth.connect(s.frequency)); o.start();
    return { input, output, time: (t) => ramp(o.frequency, 1 / (t * 4), 0.02), stop: () => { o.stop(); depth.disconnect(); stages.forEach((s) => s.disconnect()); } };
  },
  bitcrusher() {
    const node = new AudioWorkletNode(ctx, 'crusher-processor', { outputChannelCount: [2] });
    return {
      input: node, output: node, stop: () => node.disconnect(),
      /* the beat control sets how coarse the crush is: shorter = harsher */
      time: (t) => {
        node.parameters.get('reduction').value = Math.max(2, Math.min(32, 3 / t));
        node.parameters.get('bits').value = Math.max(3, Math.min(12, 3 + t * 8));
      },
    };
  },
};

/* One mixer channel */
class Channel {
  constructor() {
    this.stems = new Stems(); this.trim = G(); this.eq = new Isolator();
    this.lp = BQ('lowpass', 22000, BUTTER); this.hp = BQ('highpass', 10, BUTTER);
    this.fx = [new FxSlot('echo'), new FxSlot('reverb')];
    this.fader = G(0.85); this.meter = analyser(); this.xf = G(); this.pfl = G(0);
    this.stems.output.connect(this.trim); this.trim.connect(this.eq.input);
    this.eq.output.connect(this.lp); this.lp.connect(this.hp); this.hp.connect(this.fx[0].input);
    this.fx[0].output.connect(this.fx[1].input);
    this.fx[1].output.connect(this.fader); this.fx[1].output.connect(this.pfl);
    this.fader.connect(this.meter); this.fader.connect(this.xf);
    this.input = this.stems.input;
  }
  setFilter(v) {
    const ny = ctx.sampleRate / 2;
    let lp = Math.min(22000, ny), hp = 10, q = BUTTER;
    if (v < -0.03) { lp = 20000 * Math.pow(80 / 20000, -v); q = 2; }
    else if (v > 0.03) { hp = 20 * Math.pow(8000 / 20, v); q = 2; }
    ramp(this.lp.frequency, Math.min(lp, ny), 0.015); ramp(this.hp.frequency, hp, 0.015);
    ramp(this.lp.Q, v < -0.03 ? q : BUTTER); ramp(this.hp.Q, v > 0.03 ? q : BUTTER);
  }
}

async function createEngine(workletSource) {
  ctx = new AC({ latencyHint: 'interactive' });
  const url = URL.createObjectURL(new Blob([workletSource], { type: 'application/javascript' }));
  await ctx.audioWorklet.addModule(url);
  URL.revokeObjectURL(url);

  const bus = G(), volume = G(0.8), limiter = ctx.createDynamicsCompressor();
  limiter.threshold.value = -3; limiter.knee.value = 0; limiter.ratio.value = 20;
  limiter.attack.value = 0.002; limiter.release.value = 0.15;
  const meter = analyser(), stream = ctx.createMediaStreamDestination();
  const tap = new AudioWorkletNode(ctx, 'tap-processor', { numberOfOutputs: 1, outputChannelCount: [2], channelCount: 2, channelCountMode: 'explicit' });
  bus.connect(volume); volume.connect(limiter);
  limiter.connect(meter); limiter.connect(stream); limiter.connect(tap);
  const silent = G(0); tap.connect(silent); silent.connect(ctx.destination);

  /* cue (headphone) bus */
  const cueBus = G(), cueVol = G(0.8), cueMeter = analyser();
  cueBus.connect(cueVol); cueVol.connect(cueMeter);

  /* output matrix: normal stereo, or split headphones (left = cue, right = master) */
  const normal = G(1), split = G(0), merger = ctx.createChannelMerger(2);
  const monoCue = G(); monoCue.channelCount = 1; monoCue.channelCountMode = 'explicit';
  const monoMaster = G(); monoMaster.channelCount = 1; monoMaster.channelCountMode = 'explicit';
  limiter.connect(normal); normal.connect(ctx.destination);
  cueVol.connect(monoCue); limiter.connect(monoMaster);
  monoCue.connect(merger, 0, 0); monoMaster.connect(merger, 0, 1);
  merger.connect(split); split.connect(ctx.destination);

  const sampler = G(0.8); sampler.connect(bus);
  const channels = [new Channel(), new Channel()];
  channels.forEach((c) => { c.xf.connect(bus); c.pfl.connect(cueBus); });

  master = {
    bus, volume, limiter, meter, stream, tap, cueBus, cueVol, cueMeter, sampler, channels,
    setSplit(on) { ramp(normal.gain, on ? 0 : 1); ramp(split.gain, on ? 1 : 0); },
  };
  return master;
}

/* ===== Procedural demo tracks, sampler sounds, BPM / key analysis, WAV writer ===== */
const TAU = Math.PI * 2;
const tick = () => new Promise((r) => setTimeout(r, 0));
function rng(seed) { return () => { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; }; }
const midi = (n) => 440 * Math.pow(2, (n - 69) / 12);

const DEMOS = [
  { title: 'Neon Pulse', artist: 'MixDeck Demo', bpm: 124, root: 45, chords: [0, -4, -7, -5], style: 'house', seed: 11 },
  { title: 'Orbit Runner', artist: 'MixDeck Demo', bpm: 128, root: 41, chords: [0, 3, -2, 5], style: 'house', seed: 29 },
  { title: 'Concrete Breaks', artist: 'MixDeck Demo', bpm: 100, root: 43, chords: [0, 0, 5, -2], style: 'breaks', seed: 47 },
];

/* 32 bars with a simple arrangement: intro, groove, breakdown, drop */
async function renderDemo(spec, sr) {
  const beat = 60 / spec.bpm, bars = 32, len = Math.round(bars * 4 * beat * sr);
  const L = new Float32Array(len), R = new Float32Array(len), rand = rng(spec.seed);
  const add = (t, dur, fn, pan = 0) => {
    const s = Math.round(t * sr), n = Math.min(Math.round(dur * sr), len - s);
    for (let i = 0; i < n; i++) {
      const v = fn(i / sr);
      L[s + i] += v * (1 - pan); R[s + i] += v * (1 + pan);
    }
  };
  const kick = (t) => add(t, 0.28, (x) => Math.sin(TAU * (48 * x + 3.2 * (1 - Math.exp(-x * 34)))) * Math.exp(-x * 13) * 0.75);
  const noiseHit = (t, dur, decay, amp, wide) => {
    let pl = 0, pr = 0;
    const s = Math.round(t * sr), n = Math.min(Math.round(dur * sr), len - s);
    for (let i = 0; i < n; i++) {
      const env = Math.exp(-(i / sr) * decay) * amp, a = rand() * 2 - 1, b = wide ? rand() * 2 - 1 : a;
      L[s + i] += (a - pl) * env; R[s + i] += (b - pr) * env; pl = a; pr = b;
    }
  };
  const bass = (t, note, dur) => {
    const f = midi(note);
    add(t, dur, (x) => (Math.sin(TAU * f * x) + 0.25 * Math.sin(TAU * 2 * f * x)) * Math.min(1, x * 200) * Math.min(1, (dur - x) * 60) * 0.3);
  };
  const pad = (t, note, dur) => {
    [0, 3, 7].forEach((iv, k) => {
      const f = midi(note + 12 + iv), pan = (k - 1) * 0.7;
      add(t, dur, (x) => (Math.sin(TAU * f * x) + 0.3 * Math.sin(TAU * f * 2.003 * x)) * Math.min(1, x * 8) * Math.min(1, (dur - x) * 8) * 0.045, pan);
    });
  };
  /* centre "vocal-like" lead: harmonics weighted by two formants */
  const voice = (t, note, dur) => {
    const f = midi(note), hs = [];
    for (let h = 1; h <= 12; h++) {
      const fr = f * h;
      hs.push([fr, Math.exp(-Math.pow((fr - 750) / 300, 2)) + 0.6 * Math.exp(-Math.pow((fr - 1900) / 450, 2)) + 0.12 / h]);
    }
    add(t, dur, (x) => {
      const vib = 0.004 * Math.sin(TAU * 5.5 * x);
      let v = 0;
      for (const [fr, a] of hs) v += a * Math.sin(TAU * fr * x + (fr / f) * vib * 20);
      return v * Math.min(1, x * 40) * Math.min(1, (dur - x) * 25) * 0.09;
    });
  };
  const melody = [24, 27, 31, 29, 27, 24, 22, 24];
  for (let bar = 0; bar < bars; bar++) {
    const t0 = bar * 4 * beat, chord = spec.root + spec.chords[Math.floor(bar / 2) % 4];
    const breakdown = bar >= 16 && bar < 20, intro = bar < 4;
    for (let b = 0; b < 4; b++) {
      const t = t0 + b * beat;
      if (!breakdown) {
        if (spec.style === 'house') kick(t);
        else { if (b === 0) kick(t); if (b === 2) { kick(t + beat * 0.5); } if (b === 1) kick(t + beat * 0.75); }
        if (b === 1 || b === 3) noiseHit(t, 0.18, 24, spec.style === 'house' ? 0.2 : 0.3, true);
      } else if (b === 0) kick(t);
      noiseHit(t + beat * 0.5, 0.06, 70, 0.14, true);
      if (spec.style === 'breaks') { noiseHit(t + beat * 0.25, 0.03, 120, 0.07, true); noiseHit(t + beat * 0.75, 0.03, 120, 0.07, true); }
      if (!intro && !breakdown) bass(t + beat * 0.5, chord - 12 + (b === 3 ? 12 : 0), beat * 0.45);
    }
    if (bar >= 4) pad(t0, chord, beat * 4);
    if (bar >= 8 && bar % 4 < 2) {
      for (let k = 0; k < 4; k++) voice(t0 + k * beat + (k % 2 ? beat * 0.5 : 0), chord - 12 + melody[(bar * 4 + k) % 8], beat * 0.42);
    }
    if (bar % 4 === 3) await tick();
  }
  for (let i = 0; i < len; i++) { L[i] = Math.tanh(L[i]) * 0.92; R[i] = Math.tanh(R[i]) * 0.92; }
  const buf = ctx.createBuffer(2, len, sr);
  buf.copyToChannel(L, 0); buf.copyToChannel(R, 1);
  return buf;
}

const SAMPLE_NAMES = ['Airhorn', 'Siren', 'Kick', 'Snare', 'Hi-Hat', 'Sweep', 'Clap', 'Laser'];
function renderSamples(sr) {
  const rand = rng(7), noise = () => rand() * 2 - 1;
  const make = (dur, fn) => {
    const b = ctx.createBuffer(1, Math.round(dur * sr), sr), d = b.getChannelData(0);
    for (let i = 0; i < d.length; i++) d[i] = Math.max(-1, Math.min(1, fn(i / sr, dur)));
    return b;
  };
  const saw = (p) => 2 * (p - Math.floor(p + 0.5));
  let prev = 0, ph = 0, lp = 0;
  return [
    make(1.3, (t) => {
      const on = t < 0.14 || (t > 0.2 && t < 0.34) || t > 0.4 ? 1 : 0;
      return on * (saw(415 * t) + saw(523 * t) + saw(622 * t)) * 0.22 * Math.min(1, (1.3 - t) * 8);
    }),
    make(2.0, (t) => { ph += (750 + 350 * Math.sin(TAU * 2 * t)) / sr; return Math.sin(TAU * ph) * 0.45 * Math.min(1, t * 20) * Math.min(1, (2 - t) * 8); }),
    make(0.4, (t) => Math.sin(TAU * (50 * t + 3 * (1 - Math.exp(-t * 35)))) * Math.exp(-t * 10) * 0.95),
    make(0.25, (t) => (noise() * 0.6 * Math.exp(-t * 20) + Math.sin(TAU * 185 * t) * 0.5 * Math.exp(-t * 30))),
    make(0.1, (t) => { const n = noise(), v = n - prev; prev = n; return v * Math.exp(-t * 55) * 0.45; }),
    make(2.0, (t, d) => { const n = noise(), k = 0.01 + 0.6 * Math.pow(t / d, 2); lp += k * (n - lp); return lp * 0.7 * Math.min(1, (d - t) * 6) * (t / d + 0.2); }),
    make(0.3, (t) => noise() * (Math.exp(-(t % 0.012) * 300) * (t < 0.036 ? 1 : 0) + (t >= 0.036 ? Math.exp(-(t - 0.036) * 22) : 0)) * 0.7),
    make(0.6, (t) => { const f = 2200 * Math.exp(-t * 6) + 80; return Math.sin(TAU * f * t) * Math.exp(-t * 4) * 0.5; }),
  ];
}

/* ----- analysis ----- */
const PPS = 150; /* waveform points per second */

async function analyzeTrack(buf) {
  const sr = buf.sampleRate, n = buf.length;
  const L = buf.getChannelData(0), R = buf.numberOfChannels > 1 ? buf.getChannelData(1) : L;
  const mono = new Float32Array(n);
  for (let i = 0; i < n; i++) mono[i] = (L[i] + R[i]) * 0.5;
  await tick();

  /* three-band peaks for colored waveforms */
  const points = Math.max(1, Math.ceil(buf.duration * PPS));
  const lo = new Float32Array(points), mi = new Float32Array(points), hi = new Float32Array(points), pk = new Float32Array(points);
  const a1 = 1 - Math.exp(-TAU * 200 / sr), a2 = 1 - Math.exp(-TAU * 2500 / sr);
  let z1 = 0, z2 = 0;
  for (let i = 0; i < n; i++) {
    const x = mono[i];
    z1 += a1 * (x - z1); z2 += a2 * (x - z2);
    const p = Math.min(points - 1, Math.floor(i * PPS / sr));
    const l = Math.abs(z1), m = Math.abs(z2 - z1), h = Math.abs(x - z2), a = Math.abs(x);
    if (l > lo[p]) lo[p] = l; if (m > mi[p]) mi[p] = m; if (h > hi[p]) hi[p] = h; if (a > pk[p]) pk[p] = a;
  }
  await tick();
  const tempo = detectTempo(mono, sr);
  await tick();
  const key = detectKey(mono, sr);
  return { lo, mi, hi, pk, bpm: tempo.bpm, offset: tempo.offset, key };
}

/* Onset-peak based tempo detection: autocorrelation, then a fine comb-filter search for BPM and phase. */
function detectTempo(mono, sr) {
  const hop = 256, fps = sr / hop, frames = Math.floor(mono.length / hop);
  if (frames < fps * 3) return { bpm: 120, offset: 0 };
  const env = new Float32Array(frames), lowOn = new Float32Array(frames), snapOn = new Float32Array(frames);
  const a = 1 - Math.exp(-TAU * 150 / sr);
  let z = 0, prevLo = 0, prevHi = 0, prevSnap = 0, zs = 0;
  const as = 1 - Math.exp(-TAU * 2000 / sr);
  for (let f = 0; f < frames; f++) {
    let el = 0, eh = 0, es = 0;
    for (let i = f * hop, e = i + hop; i < e; i++) {
      z += a * (mono[i] - z); el += z * z; eh += (mono[i] - z) * (mono[i] - z);
      zs += as * (mono[i] - zs); es += (mono[i] - zs) * (mono[i] - zs);
    }
    el = Math.sqrt(el / hop); eh = Math.sqrt(eh / hop); es = Math.sqrt(es / hop);
    lowOn[f] = Math.max(0, el - prevLo) ** 2; snapOn[f] = Math.max(0, es - prevSnap) ** 2; prevSnap = es;
    env[f] = 2 * Math.max(0, el - prevLo) + Math.max(0, eh - prevHi);
    prevLo = el; prevHi = eh;
  }
  let mean = 0;
  for (let i = 0; i < frames; i++) mean += env[i];
  mean /= frames;
  if (mean <= 1e-7) return { bpm: 120, offset: 0 };
  const x = new Float32Array(frames);
  for (let i = 0; i < frames; i++) x[i] = env[i] - mean;

  const minLag = Math.floor(fps * 60 / 180), maxLag = Math.ceil(fps * 60 / 70);
  const span = Math.min(frames, Math.floor(fps * 120));
  const ac = (lag) => { let s = 0; for (let i = 0; i + lag < span; i++) s += x[i] * x[i + lag]; return s / Math.max(1, span - lag); };
  let best = minLag, bestScore = -Infinity;
  for (let lag = minLag; lag <= maxLag; lag++) {
    const bpm = 60 * fps / lag, w = Math.exp(-0.5 * Math.pow(Math.log2(bpm / 122) / 0.8, 2));
    const s = (ac(lag) + 0.5 * ac(lag * 2)) * w;
    if (s > bestScore) { bestScore = s; best = lag; }
  }
  const coarse = 60 * fps / best;

  const comb = (bpm, power = 1) => {
    const period = 60 * fps / bpm, bins = Math.ceil(period);
    const acc = new Float32Array(bins);
    for (let i = 0; i < frames; i++) acc[Math.floor(i % period)] += power === 1 ? env[i] : env[i] ** power;
    let m = 0, mi = 0;
    for (let b = 0; b < bins; b++) {
      const v = acc[(b + bins - 1) % bins] * 0.5 + acc[b] + acc[(b + 1) % bins] * 0.5;
      if (v > m) { m = v; mi = b; }
    }
    return { score: m, phase: mi };
  };
  let bpm = coarse, top = comb(coarse);
  for (let c = coarse - 3; c <= coarse + 3; c += 0.02) {
    const r = comb(c);
    if (r.score > top.score) { top = r; bpm = c; }
  }
  if (Math.abs(bpm - Math.round(bpm)) < 0.12) bpm = Math.round(bpm);
  bpm = Math.round(bpm * 100) / 100;
  const beat = 60 / bpm;
  /* A grid can lock half a beat out (on the hats or off-beat bass). Compare both positions:
     kicks (low band) and snares / claps (bright band) mark the real beat. */
  const period = beat * fps, phase = comb(bpm, 2).phase;
  const at = (on, ph) => {
    let sum = 0;
    for (let t = ph; t < frames; t += period) {
      let m = 0;
      for (let k = Math.max(0, Math.round(t) - 2), e = Math.min(frames - 1, Math.round(t) + 2); k <= e; k++) if (on[k] > m) m = on[k];
      sum += m;
    }
    return sum;
  };
  const other = (phase + period / 2) % period;
  const low = [at(lowOn, phase), at(lowOn, other)], snap = [at(snapOn, phase), at(snapOn, other)];
  const score = (i) => low[i] / (low[0] + low[1] || 1) + snap[i] / (snap[0] + snap[1] || 1);
  let offset = ((score(1) > score(0) ? other : phase) / fps) % beat;
  if (offset > beat - 0.04) offset = 0;
  return { bpm, offset };
}

function fft(re, im) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) { let t = re[i]; re[i] = re[j]; re[j] = t; t = im[i]; im[i] = im[j]; im[j] = t; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = -TAU / len, wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cr = 1, ci = 0;
      for (let k = 0; k < len / 2; k++) {
        const u = i + k, v = u + len / 2;
        const tr = re[v] * cr - im[v] * ci, ti = re[v] * ci + im[v] * cr;
        re[v] = re[u] - tr; im[v] = im[u] - ti; re[u] += tr; im[u] += ti;
        const t = cr * wr - ci * wi; ci = cr * wi + ci * wr; cr = t;
      }
    }
  }
}

/* Krumhansl-Schmuckler key estimate from a chroma vector */
function detectKey(mono, sr) {
  const N = 8192, chroma = new Float64Array(12);
  const count = Math.min(160, Math.floor(mono.length / N));
  const re = new Float32Array(N), im = new Float32Array(N);
  for (let f = 0; f < count; f++) {
    const s = Math.floor(f * (mono.length - N) / Math.max(1, count - 1));
    for (let i = 0; i < N; i++) { re[i] = mono[s + i] * (0.5 - 0.5 * Math.cos(TAU * i / N)); im[i] = 0; }
    fft(re, im);
    for (let k = Math.ceil(55 * N / sr); k < Math.floor(1600 * N / sr); k++) {
      const m = Math.hypot(re[k], im[k]);
      if (m > Math.hypot(re[k - 1], im[k - 1]) && m >= Math.hypot(re[k + 1], im[k + 1])) {
        const note = Math.round(69 + 12 * Math.log2(k * sr / N / 440));
        chroma[((note % 12) + 12) % 12] += Math.sqrt(m);
      }
    }
  }
  if (!chroma.some((v) => v > 0)) return '—';
  const maj = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88];
  const min = [6.33, 2.68, 3.52, 5.38, 2.6, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17];
  const corr = (p, rot) => {
    let mp = 0, mc = 0;
    for (let i = 0; i < 12; i++) { mp += p[i] / 12; mc += chroma[i] / 12; }
    let s = 0, a = 0, b = 0;
    for (let i = 0; i < 12; i++) {
      const u = p[i] - mp, v = chroma[(i + rot) % 12] - mc;
      s += u * v; a += u * u; b += v * v;
    }
    return s / Math.sqrt(a * b || 1);
  };
  const names = ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B'];
  const camMaj = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1], camMin = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10];
  let best = '', score = -Infinity;
  for (let r = 0; r < 12; r++) {
    const a = corr(maj, r), b = corr(min, r);
    if (a > score) { score = a; best = `${names[r]} (${camMaj[r]}B)`; }
    if (b > score) { score = b; best = `${names[r]}m (${camMin[r]}A)`; }
  }
  return best;
}

function wavBlob(chunks, sr) {
  const bytes = chunks.reduce((a, c) => a + c.byteLength, 0);
  const h = new DataView(new ArrayBuffer(44));
  const str = (o, s) => { for (let i = 0; i < s.length; i++) h.setUint8(o + i, s.charCodeAt(i)); };
  str(0, 'RIFF'); h.setUint32(4, 36 + bytes, true); str(8, 'WAVE'); str(12, 'fmt ');
  h.setUint32(16, 16, true); h.setUint16(20, 1, true); h.setUint16(22, 2, true); h.setUint32(24, sr, true);
  h.setUint32(28, sr * 4, true); h.setUint16(32, 4, true); h.setUint16(34, 16, true); str(36, 'data'); h.setUint32(40, bytes, true);
  return new Blob([h, ...chunks], { type: 'audio/wav' });
}

/* ===== User interface and application logic ===== */
const $ = (s, root = document) => root.querySelector(s);
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
const fmt = (s) => { s = Math.max(0, s); return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}`; };
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const HOT_COLORS = ['#f43f5e', '#fb923c', '#facc15', '#4ade80', '#22d3ee', '#60a5fa', '#a78bfa', '#f472b6'];
const LOOP_BEATS = [0.25, 0.5, 1, 2, 4, 8, 16];
const beatLabel = (b) => (b < 1 ? `1/${1 / b}` : String(b));
let decks = [], zoomSeconds = 6, samples = [], toastTimer = 0;

function toast(msg) {
  const t = $('#toast');
  t.textContent = msg; t.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.add('hidden'), 2600);
}

/* Rotary knob: drag vertically, wheel, double-click resets */
function knob(host, { label, min = -1, max = 1, value = 0, reset = value, onChange }) {
  const k = el('div', 'knob'), dial = el('div', 'dial'), name = el('span', '', label);
  k.append(dial, name);
  k.setAttribute('role', 'slider'); k.setAttribute('aria-label', label);
  let v = value;
  const set = (nv, fire = true) => {
    v = clamp(nv, min, max);
    if (Math.abs(v - reset) < (max - min) * 0.015) v = reset;
    dial.style.setProperty('--angle', `${-135 + 270 * (v - min) / (max - min)}deg`);
    k.setAttribute('aria-valuenow', v.toFixed(2));
    if (fire) onChange(v);
  };
  let y = null, raw = 0;
  k.addEventListener('pointerdown', (e) => { y = e.clientY; raw = v; k.setPointerCapture(e.pointerId); });
  k.addEventListener('pointermove', (e) => { if (y === null) return; raw = clamp(raw + (y - e.clientY) * (max - min) / 140, min, max); y = e.clientY; set(raw); });
  k.addEventListener('pointerup', () => { y = null; });
  k.addEventListener('pointercancel', () => { y = null; });
  k.addEventListener('dblclick', () => set(reset));
  k.addEventListener('wheel', (e) => { e.preventDefault(); set(v + (e.deltaY < 0 ? 1 : -1) * (max - min) / 30); }, { passive: false });
  host.append(k);
  set(v, false);
  return { set, get: () => v };
}

/* ---------- Deck ---------- */
class Deck {
  constructor(i) {
    this.i = i; this.name = i ? 'B' : 'A';
    this.ch = master.channels[i];
    this.node = new AudioWorkletNode(ctx, 'deck-processor', { numberOfInputs: 0, outputChannelCount: [2] });
    this.node.connect(this.ch.input);
    this.node.port.onmessage = (e) => this.onState(e.data);
    this.seq = 0; this.track = null; this.loading = false;
    this.pos = 0; this.t = 0; this.playing = false; this.scratching = false; this.bend = 0;
    this.pitch = 0; this.range = 8; this.keylock = false; this.quantize = true;
    this.cue = 0; this.hot = Array(8).fill(null); this.loop = null; this.loopIn = null;
    this.mode = 'hot'; this.deleteMode = false; this.previewing = false;
    this.accent = i ? '#ff6a2b' : '#22d3ee';
    this.zoomCanvas = $(`#zoom${i}`);
    this.video = $(`#video${i}`);
    this.build();
  }
  send(msg, transfer) { msg.seq = ++this.seq; this.node.port.postMessage(msg, transfer || []); }
  onState(s) {
    if (s.seq < this.seq) return; /* stale report from before the latest command */
    const was = this.playing;
    this.pos = s.pos; this.t = s.t; this.playing = s.playing;
    if (was !== s.playing) this.refreshTransport();
  }
  get sr() { return ctx.sampleRate; }
  get length() { return this.track ? this.frames : 0; }
  get rate() { return 1 + this.pitch / 100; }
  get bpm() { return this.track ? this.track.bpm : 0; }
  get effBpm() { return this.bpm * this.rate; }
  get beatLen() { return this.track ? this.sr * 60 / this.track.bpm : 0; } /* in samples */
  get offset() { return this.track ? this.track.offset * this.sr : 0; }
  position() {
    if (!this.playing || this.scratching) return this.pos;
    let p = this.pos + Math.max(0, ctx.currentTime - this.t) * this.sr * this.rate * (1 + this.bend);
    const l = this.loop;
    if (l && this.pos < l.end && p >= l.end) p = l.start + ((p - l.start) % (l.end - l.start));
    return clamp(p, 0, this.length);
  }

  /* ----- loading ----- */
  async load(track) {
    const playingMsg = `Deck ${this.name} is playing. Pause it before loading a new track.`;
    if (this.playing || this.scratching) { toast(playingMsg); return false; }
    const request = this.request = (this.request || 0) + 1;
    let buf, analysis;
    this.ui.artist.textContent = `Loading ${track.title}…`;
    try {
      ({ buffer: buf, analysis } = await prepareTrack(track));
    } catch (err) {
      console.warn(err);
      if (request === this.request) this.ui.artist.textContent = this.track ? this.track.artist : 'Load from the library or drop a file here';
      toast(`Could not load ${track.title}: ${err.message || 'unsupported or damaged file'}`);
      return false;
    }
    if (request !== this.request) return false; /* a newer load replaced this one */
    if (this.playing || this.scratching) { this.ui.artist.textContent = this.track.artist; toast(playingMsg); return false; }
    const left = buf.getChannelData(0).slice();
    const right = (buf.numberOfChannels > 1 ? buf.getChannelData(1) : buf.getChannelData(0)).slice();
    this.track = track; this.frames = buf.length; this.analysis = analysis;
    this.pos = 0; this.playing = false; this.previewing = false;
    this.cue = track.offset * this.sr; this.hot = Array(8).fill(null); this.loop = null; this.loopIn = null;
    this.send({ type: 'load', left, right }, [left.buffer, right.buffer]);
    this.send({ type: 'rate', rate: this.rate });
    this.send({ type: 'keylock', on: this.keylock });
    this.send({ type: 'bend', bend: 0 });
    this.send({ type: 'loop', loop: null });
    this.seek(this.cue);
    this.overviewCache = null;
    this.ch.fx.forEach((f) => { f.bpm = this.effBpm; f.update(); });
    this.setVideo(track);
    this.refresh();
    return true;
  }
  setVideo(track) {
    const v = this.video;
    v.pause(); v.removeAttribute('src'); v.load(); v.classList.add('hidden');
    if (!track.video) return updateMonitor();
    v.dataset.id = track.id;
    toast(`Preparing video picture for Deck ${this.name}…`);
    v.onloadeddata = () => { v.classList.remove('hidden'); updateMonitor(); };
    v.onerror = () => { if (v.getAttribute('src')) toast(`No picture available for ${track.title}.`); };
    v.src = api('video', { id: track.id });
    updateMonitor();
  }
  followVideo(pos) {
    const v = this.video;
    if (!this.track || !this.track.video || v.readyState < 2) return;
    const want = Math.min(pos / this.sr, Math.max(0, v.duration - 0.05));
    if (this.playing && !this.scratching && pos / this.sr < v.duration - 0.05) {
      v.playbackRate = clamp(this.rate * (1 + this.bend), 0.25, 4);
      if (!v.seeking && Math.abs(v.currentTime - want) > 0.2) v.currentTime = want;
      if (v.paused) v.play().catch(() => {});
    } else {
      if (!v.paused) v.pause();
      if (!v.seeking && Math.abs(v.currentTime - want) > 0.05) v.currentTime = want;
    }
  }

  /* ----- transport ----- */
  seek(p) {
    if (!this.track) return;
    p = clamp(p, 0, this.length);
    if (this.loop && (p < this.loop.start - 1 || p >= this.loop.end)) this.setLoop(null);
    this.pos = p; this.t = ctx.currentTime;
    this.send({ type: 'seek', pos: p });
  }
  play() {
    if (!this.track) return toast(`Load a track on Deck ${this.name} first.`);
    ctx.resume();
    if (this.pos >= this.length - 1) this.pos = 0;
    this.playing = true; this.t = ctx.currentTime;
    this.send({ type: 'play' });
    this.refreshTransport();
  }
  pause() {
    this.pos = this.position(); this.playing = false;
    this.send({ type: 'pause' });
    this.refreshTransport();
  }
  toggle() {
    if (this.previewing) { this.previewing = false; this.refreshTransport(); return; } /* latch */
    if (this.playing) this.pause(); else this.play();
  }
  stopAt(p) {
    this.playing = false; this.pos = p;
    if (this.loop && (p < this.loop.start - 1 || p >= this.loop.end)) this.setLoop(null);
    this.send({ type: 'stopAt', pos: p });
    this.refreshTransport();
  }
  cueDown() {
    if (!this.track) return;
    if (this.playing) { this.previewing = false; this.stopAt(this.cue); return; }
    if (Math.abs(this.pos - this.cue) > this.sr * 0.02) { this.cue = this.pos; toast(`Deck ${this.name}: cue point set`); return; }
    this.previewing = true; this.play();
  }
  cueUp() {
    if (!this.previewing) return;
    this.previewing = false;
    this.stopAt(this.cue);
  }

  /* ----- tempo ----- */
  setPitch(p) {
    this.pos = this.position(); this.t = ctx.currentTime;
    this.pitch = clamp(p, -this.range, this.range);
    this.send({ type: 'rate', rate: this.rate });
    this.ui.pitch.value = this.pitch;
    this.ch.fx.forEach((f) => { f.bpm = this.effBpm || 120; f.update(); });
    this.refreshTempo();
  }
  setRange(r) {
    this.range = r;
    this.ui.pitch.min = -r; this.ui.pitch.max = r;
    this.ui.range.value = String(r);
    this.setPitch(this.pitch);
  }
  setBend(b) {
    if (b === this.bend) return;
    this.pos = this.position(); this.t = ctx.currentTime;
    this.bend = b;
    this.send({ type: 'bend', bend: b });
  }
  scaleBpm(k) {
    if (!this.track) return;
    const v = this.track.bpm * k;
    if (v < 50 || v > 220) return;
    this.track.bpm = Math.round(v * 100) / 100;
    saveTrack(this.track);
    decks.forEach((d) => { if (d.track === this.track) d.setPitch(d.pitch); });
    renderLibrary();
  }
  shiftGrid(ms) {
    if (!this.track) return;
    const beat = 60 / this.track.bpm;
    this.track.offset = (((this.track.offset + ms / 1000) % beat) + beat) % beat;
    saveTrack(this.track);
  }
  sync() {
    const other = decks[1 - this.i];
    if (!this.track || !other.track) return toast('Load a track on both decks to sync.');
    const target = other.effBpm;
    let best = null;
    for (const m of [0.5, 1, 2]) {
      const need = (target * m / this.bpm - 1) * 100;
      if (best === null || Math.abs(need) < Math.abs(best)) best = need;
    }
    if (Math.abs(best) > 50) return toast('Tempo difference is too large to sync.');
    if (Math.abs(best) > this.range) this.setRange(Math.abs(best) > 16 ? 50 : 16);
    this.setPitch(best);
    if (this.playing && other.playing) {
      const frac = (d) => { const x = (d.position() - d.offset) / d.beatLen; return x - Math.floor(x); };
      let diff = frac(other) - frac(this);
      diff -= Math.round(diff);
      const l = this.loop;
      let p = this.position() + diff * this.beatLen;
      if (l && p >= l.end) p -= this.beatLen; else if (l && p < l.start) p += this.beatLen;
      this.seek(p);
    }
    toast(`Deck ${this.name} synced to ${this.effBpm.toFixed(2)} BPM`);
  }

  /* ----- hot cues and loops ----- */
  hotCue(n, del) {
    if (!this.track) return toast(`Load a track on Deck ${this.name} first.`);
    if (del || this.deleteMode) this.hot[n] = null;
    else if (this.hot[n] === null) this.hot[n] = this.position();
    else this.seek(this.hot[n]);
    this.renderPads();
  }
  snap(p, beats) {
    if (!this.quantize) return p;
    const grid = this.beatLen * Math.min(1, beats);
    let q = this.offset + Math.floor((p - this.offset) / grid + 0.02) * grid;
    if (q < 0) q += grid;
    return q;
  }
  setLoop(loop) {
    this.pos = this.position(); this.t = ctx.currentTime;
    this.loop = loop;
    this.send({ type: 'loop', loop });
    if (this.ui) this.renderPads();
  }
  autoLoop(beats) {
    if (!this.track) return toast(`Load a track on Deck ${this.name} first.`);
    const len = this.beatLen * beats;
    if (this.loop && this.loop.beats === beats) return this.setLoop(null);
    const p = this.position();
    let start = this.loop ? this.loop.start : this.snap(p, beats);
    if (start + len > this.length) start = Math.max(0, this.length - len);
    const end = Math.min(this.length, start + len);
    this.setLoop({ start, end, beats });
    if (p >= end) this.seek(start + ((p - start) % (end - start)));
    else if (p < start) this.seek(start);
  }
  markIn() {
    if (!this.track) return;
    if (this.loop) this.setLoop(null);
    this.loopIn = this.snap(this.position(), 1);
    toast(`Deck ${this.name}: loop in set`);
    this.renderPads();
  }
  markOut() {
    if (!this.track || this.loopIn === null) return toast('Press Loop In first.');
    let end = this.position();
    if (this.quantize) end = this.offset + Math.round((end - this.offset) / this.beatLen) * this.beatLen;
    end = Math.min(end, this.length);
    if (end - this.loopIn < this.sr * 0.05) return toast('Loop Out must come after Loop In.');
    this.setLoop({ start: this.loopIn, end, beats: null });
    this.seek(this.loopIn);
  }

  /* ----- DOM ----- */
  build() {
    const root = $(`#deck${this.i}`);
    root.innerHTML = `
      <div class="flex items-start gap-2">
        <div class="text-2xl font-black leading-none" style="color:var(--accent)">${this.name}</div>
        <div class="min-w-0 flex-1">
          <div data-ref="title" class="font-bold truncate">No track loaded</div>
          <div data-ref="artist" class="text-xs text-zinc-500 truncate">Load from the library or drop a file here</div>
        </div>
        <div class="text-right">
          <div class="font-mono text-2xl leading-none" style="color:var(--accent)" data-ref="bpm">---.--</div>
          <div class="text-[10px] text-zinc-500"><span data-ref="pct">+0.00%</span> · KEY <span data-ref="key">—</span></div>
        </div>
      </div>
      <div class="flex justify-between font-mono text-xs mt-1"><span data-ref="elapsed">00:00</span><span data-ref="remain">-00:00</span></div>
      <canvas class="overview" data-ref="overview"></canvas>
      <div class="flex gap-3 mt-2 justify-center">
        <div class="flex flex-col items-center gap-1">
          <canvas class="jog" width="380" height="380" data-ref="jog"></canvas>
          <div class="flex gap-1">
            <button class="btn px-2" data-ref="nudgeDown" title="Hold to slow down">◀ NUDGE</button>
            <button class="btn px-2" data-ref="nudgeUp" title="Hold to speed up">NUDGE ▶</button>
          </div>
        </div>
        <div class="flex flex-col gap-1 text-[10px] w-24">
          <button class="btn" data-ref="half" title="Halve detected BPM">BPM ÷2</button>
          <button class="btn" data-ref="dbl" title="Double detected BPM">BPM ×2</button>
          <button class="btn" data-ref="gridL" title="Move beat grid earlier">GRID ◀</button>
          <button class="btn" data-ref="gridR" title="Move beat grid later">GRID ▶</button>
          <button class="btn active" data-ref="quant" title="Snap loops to beats">QUANTIZE</button>
          <button class="btn" data-ref="keylock" title="Master tempo">KEY LOCK</button>
        </div>
        <div class="flex flex-col items-center gap-1">
          <select class="sel" data-ref="range" aria-label="Pitch range"><option value="8">±8%</option><option value="16">±16%</option><option value="50">±50%</option></select>
          <div class="lbl">−</div>
          <input type="range" class="vfader" style="height:150px" data-ref="pitch" min="-8" max="8" step="0.02" value="0" aria-label="Pitch" title="Double-click to reset">
          <div class="lbl">+ PITCH</div>
        </div>
      </div>
      <div class="flex gap-2 mt-2">
        <button class="btn transport" data-ref="cueBtn">CUE</button>
        <button class="btn transport" data-ref="playBtn">▶ PLAY</button>
        <button class="btn transport" data-ref="syncBtn">SYNC</button>
      </div>
      <div class="flex gap-1 mt-2">
        <button class="btn flex-1" data-mode="hot">HOT CUE</button>
        <button class="btn flex-1" data-mode="loop">LOOP</button>
        <button class="btn flex-1" data-mode="sampler">SAMPLER</button>
      </div>
      <div class="grid grid-cols-4 gap-1 mt-1" data-ref="pads"></div>
      <div class="h-7 mt-1 flex items-center gap-1" data-ref="padTools"></div>
      <div class="mt-1 border-t border-white/10 pt-1">
        <div class="lbl">FX RACK</div>
        <div data-ref="fx" class="space-y-1"></div>
      </div>
      <div class="mt-1 border-t border-white/10 pt-1">
        <div class="lbl">STEMS (EQ + MID/SIDE ISOLATION)</div>
        <div data-ref="stems" class="grid grid-cols-3 gap-2"></div>
      </div>`;
    const u = {};
    root.querySelectorAll('[data-ref]').forEach((e) => { u[e.dataset.ref] = e; });
    u.modes = [...root.querySelectorAll('[data-mode]')];
    this.ui = u; this.root = root;

    u.playBtn.onclick = () => this.toggle();
    u.syncBtn.onclick = () => this.sync();
    u.cueBtn.addEventListener('pointerdown', (e) => { u.cueBtn.setPointerCapture(e.pointerId); this.cueDown(); });
    u.cueBtn.addEventListener('pointerup', () => this.cueUp());
    u.cueBtn.addEventListener('pointercancel', () => this.cueUp());
    u.pitch.oninput = () => this.setPitch(Number(u.pitch.value));
    u.pitch.ondblclick = () => this.setPitch(0);
    u.range.onchange = () => { this.setRange(Number(u.range.value)); u.range.blur(); };
    u.keylock.onclick = () => { this.keylock = !this.keylock; this.send({ type: 'keylock', on: this.keylock }); u.keylock.classList.toggle('active', this.keylock); };
    u.quant.onclick = () => { this.quantize = !this.quantize; u.quant.classList.toggle('active', this.quantize); };
    u.half.onclick = () => this.scaleBpm(0.5);
    u.dbl.onclick = () => this.scaleBpm(2);
    u.gridL.onclick = () => this.shiftGrid(-10);
    u.gridR.onclick = () => this.shiftGrid(10);
    for (const [btn, dir] of [[u.nudgeDown, -1], [u.nudgeUp, 1]]) {
      btn.addEventListener('pointerdown', (e) => { btn.setPointerCapture(e.pointerId); this.setBend(0.04 * dir); });
      btn.addEventListener('pointerup', () => this.setBend(0));
      btn.addEventListener('pointercancel', () => this.setBend(0));
    }
    u.modes.forEach((b) => { b.onclick = () => { this.mode = b.dataset.mode; this.deleteMode = false; this.renderPads(); }; });
    u.overview.addEventListener('pointerdown', (e) => {
      const r = u.overview.getBoundingClientRect();
      this.seek((e.clientX - r.left) / r.width * this.length);
    });
    this.bindJog(u.jog);
    this.bindZoom(this.zoomCanvas);
    this.buildFx(u.fx);
    this.buildStems(u.stems);
    this.renderPads();

    root.addEventListener('dragover', (e) => { e.preventDefault(); root.classList.add('dropping'); });
    root.addEventListener('dragleave', () => root.classList.remove('dropping'));
    root.addEventListener('drop', async (e) => {
      e.preventDefault(); e.stopPropagation(); root.classList.remove('dropping');
      const id = e.dataTransfer.getData('text/x-track');
      if (id) { const t = library.find((x) => x.id === id); if (t) this.load(t); return; }
      const added = await importFiles([...e.dataTransfer.files]);
      if (added.length) this.load(added[0]);
    });
  }

  buildFx(host) {
    this.fxUi = this.ch.fx.map((slot, n) => {
      const row = el('div', 'flex items-center gap-1');
      const on = el('button', 'btn px-2 w-12', `FX${n + 1}`);
      const type = el('select', 'sel');
      [['echo', 'Echo / Delay'], ['reverb', 'Reverb'], ['flanger', 'Flanger'], ['phaser', 'Phaser'], ['bitcrusher', 'Bitcrusher']].forEach(([v, t]) => type.add(new Option(t, v)));
      type.value = slot.type;
      const beats = el('select', 'sel'); beats.title = 'Beat / rate';
      [0.125, 0.25, 0.5, 0.75, 1, 2, 4].forEach((b) => beats.add(new Option(b === 0.75 ? '3/4' : beatLabel(b), b)));
      beats.value = String(slot.beats);
      const wet = el('input', 'hfader flex-1'); wet.type = 'range'; wet.min = 0; wet.max = 1; wet.step = 0.01; wet.value = slot.amount; wet.title = 'Wet / Dry';
      on.onclick = () => { ctx.resume(); slot.on = !slot.on; on.classList.toggle('active', slot.on); slot.update(); };
      type.onchange = () => { slot.setType(type.value); type.blur(); };
      beats.onchange = () => { slot.beats = Number(beats.value); slot.update(); beats.blur(); };
      wet.oninput = () => { slot.amount = Number(wet.value); slot.update(); };
      row.append(on, type, beats, el('span', 'text-[10px] text-zinc-500', 'WET'), wet);
      host.append(row);
      return { on, type, beats, wet };
    });
  }

  buildStems(host) {
    this.stemUi = {};
    for (const [key, label] of [['vocals', 'VOCALS'], ['drums', 'DRUMS'], ['bass', 'BASS']]) {
      const box = el('div', 'flex flex-col gap-0.5');
      const row = el('div', 'flex gap-1');
      const mute = el('button', 'btn flex-1 active', label);
      const solo = el('button', 'btn px-1 text-[10px]', 'SOLO');
      const fader = el('input', 'hfader'); fader.type = 'range'; fader.min = 0; fader.max = 1; fader.step = 0.01; fader.value = 1; fader.setAttribute('aria-label', `${label} level`);
      const set = (v) => { this.ch.stems.set(key, v); fader.value = v; mute.classList.toggle('active', v > 0); };
      mute.onclick = () => set(this.ch.stems.levels[key] > 0 ? 0 : 1);
      solo.onclick = () => {
        const L = this.ch.stems.levels, isSolo = L[key] > 0 && Object.keys(L).every((k) => k === key || L[k] === 0);
        for (const k of Object.keys(this.stemUi)) this.stemUi[k](isSolo || k === key ? 1 : 0);
      };
      fader.oninput = () => set(Number(fader.value));
      row.append(mute, solo); box.append(row, fader); host.append(box);
      this.stemUi[key] = set;
    }
  }

  renderPads() {
    const u = this.ui, pads = u.pads, tools = u.padTools;
    u.modes.forEach((b) => b.classList.toggle('active', b.dataset.mode === this.mode));
    pads.textContent = ''; tools.textContent = '';
    const pad = (label, lit, color, onDown) => {
      const p = el('button', `pad${lit ? ' lit' : ''}`, label);
      if (color) p.style.setProperty('--pad', color);
      p.addEventListener('pointerdown', (e) => { if (e.button === 0) onDown(e, p); });
      pads.append(p);
      return p;
    };
    const tool = (label, cls, fn) => { const b = el('button', `btn flex-1 ${cls || ''}`, label); b.onclick = fn; tools.append(b); return b; };
    if (this.mode === 'hot') {
      this.hot.forEach((h, n) => pad(h === null ? String(n + 1) : `${n + 1} · ${fmt(h / this.sr)}`, h !== null, HOT_COLORS[n], (e) => this.hotCue(n, e.shiftKey)));
      tool(this.deleteMode ? 'DELETE MODE ON — click a pad' : 'SHIFT / DELETE', this.deleteMode ? 'active' : '', () => { this.deleteMode = !this.deleteMode; this.renderPads(); });
      tool('CLEAR ALL', '', () => { this.hot.fill(null); this.renderPads(); });
    } else if (this.mode === 'loop') {
      LOOP_BEATS.forEach((b) => pad(`${beatLabel(b)} BEAT`, this.loop && this.loop.beats === b, null, () => this.autoLoop(b)));
      pad('EXIT', !!this.loop, '#ef4444', () => this.setLoop(null));
      tool('LOOP IN', this.loopIn !== null ? 'active' : '', () => this.markIn());
      tool('LOOP OUT', '', () => this.markOut());
      tool('EXIT LOOP', '', () => this.setLoop(null));
    } else {
      SAMPLE_NAMES.forEach((name, n) => pad(name, true, HOT_COLORS[n], (e, p) => { playSample(n); p.classList.add('hit'); setTimeout(() => p.classList.remove('hit'), 120); }));
      tools.append(el('span', 'lbl', 'SAMPLER VOL'));
      const vol = el('input', 'hfader flex-1'); vol.type = 'range'; vol.min = 0; vol.max = 1; vol.step = 0.01; vol.value = samplerLevel; vol.setAttribute('aria-label', 'Sampler volume');
      vol.oninput = () => { samplerLevel = Number(vol.value); ramp(master.sampler.gain, samplerLevel); decks.forEach((d) => { if (d !== this && d.mode === 'sampler') d.renderPads(); }); };
      tools.append(vol);
      const stop = el('button', 'btn px-2', 'STOP ALL'); stop.onclick = stopSamples; tools.append(stop);
    }
  }

  refreshTransport() {
    this.ui.playBtn.textContent = this.playing ? '❚❚ PAUSE' : '▶ PLAY';
    this.ui.playBtn.classList.toggle('active', this.playing);
  }
  refreshTempo() {
    const u = this.ui;
    u.bpm.textContent = this.track ? this.effBpm.toFixed(2) : '---.--';
    u.pct.textContent = `${this.pitch >= 0 ? '+' : ''}${this.pitch.toFixed(2)}%`;
  }
  refresh() {
    const u = this.ui;
    u.title.textContent = this.track.title; u.artist.textContent = this.track.artist; u.key.textContent = this.track.key;
    this.refreshTempo(); this.refreshTransport(); this.renderPads();
  }

  /* ----- jog wheel and waveform dragging ----- */
  bindJog(c) {
    let mode = null, last = 0, lastTime = 0, timer = 0;
    const polar = (e) => {
      const r = c.getBoundingClientRect(), x = e.clientX - r.left - r.width / 2, y = e.clientY - r.top - r.height / 2;
      return { a: Math.atan2(y, x), d: Math.hypot(x, y) / (r.width / 2) };
    };
    c.addEventListener('pointerdown', (e) => {
      if (!this.track) return;
      const p = polar(e);
      if (p.d > 1.02) return;
      c.setPointerCapture(e.pointerId);
      last = p.a; lastTime = e.timeStamp;
      mode = p.d < 0.72 ? 'scratch' : 'nudge';
      if (mode === 'scratch') this.scratchStart();
    });
    c.addEventListener('pointermove', (e) => {
      if (!mode) return;
      const p = polar(e);
      let da = p.a - last;
      if (da > Math.PI) da -= 2 * Math.PI; else if (da < -Math.PI) da += 2 * Math.PI;
      const dt = Math.max(8, e.timeStamp - lastTime) / 1000;
      last = p.a; lastTime = e.timeStamp;
      const seconds = da / (2 * Math.PI) * 1.8; /* one turn = 1.8 s at 33 rpm */
      if (mode === 'scratch') this.scratchMove(seconds * this.sr);
      else if (this.playing) {
        this.setBend(clamp(seconds / dt * 0.12, -0.16, 0.16));
        clearTimeout(timer);
        timer = setTimeout(() => this.setBend(0), 90);
      } else this.seek(this.pos + seconds * this.sr * 0.25);
    });
    const up = () => {
      if (mode === 'scratch') this.scratchEnd();
      if (mode === 'nudge') { clearTimeout(timer); this.setBend(0); }
      mode = null;
    };
    c.addEventListener('pointerup', up);
    c.addEventListener('pointercancel', up);
  }
  scratchStart() {
    ctx.resume();
    this.pos = this.position(); this.scratching = true; this.scratchPos = this.pos;
    if (this.loop) this.setLoop(null);
    this.send({ type: 'scratchStart' });
  }
  scratchMove(delta) {
    this.scratchPos = clamp(this.scratchPos + delta, 0, this.length);
    this.pos = this.scratchPos;
    this.send({ type: 'scratchMove', delta });
  }
  scratchEnd() {
    this.scratching = false; this.pos = this.scratchPos; this.t = ctx.currentTime;
    this.send({ type: 'scratchEnd' });
    this.send({ type: 'seek', pos: this.pos });
  }
  bindZoom(c) {
    let x = null;
    c.addEventListener('pointerdown', (e) => { if (!this.track) return; c.setPointerCapture(e.pointerId); x = e.clientX; this.scratchStart(); });
    c.addEventListener('pointermove', (e) => {
      if (x === null) return;
      const secPerPx = zoomSeconds * this.rate / c.clientWidth;
      this.scratchMove((x - e.clientX) * secPerPx * this.sr);
      x = e.clientX;
    });
    const up = () => { if (x !== null) this.scratchEnd(); x = null; };
    c.addEventListener('pointerup', up);
    c.addEventListener('pointercancel', up);
  }

  /* ----- drawing ----- */
  fit(c) {
    const d = window.devicePixelRatio || 1, w = Math.round(c.clientWidth * d), h = Math.round(c.clientHeight * d);
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; this.overviewCache = null; }
    const g = c.getContext('2d');
    g.setTransform(d, 0, 0, d, 0, 0);
    return g;
  }
  drawZoom(pos) {
    const c = this.zoomCanvas, g = this.fit(c), w = c.clientWidth, h = c.clientHeight, mid = h / 2;
    g.clearRect(0, 0, w, h);
    if (this.track) {
      const a = this.analysis, sr = this.sr, offset = this.track.offset;
      const span = zoomSeconds * this.rate, secPerPx = span / w, t0 = pos / sr - span / 2;
      const X = (samples) => (samples / sr - t0) / secPerPx;
      if (this.loop) { g.fillStyle = '#4ade8033'; g.fillRect(X(this.loop.start), 0, X(this.loop.end) - X(this.loop.start), h); }
      for (let x = 0; x < w; x++) {
        const i0 = Math.floor((t0 + x * secPerPx) * PPS), i1 = Math.max(i0 + 1, Math.floor((t0 + (x + 1) * secPerPx) * PPS));
        if (i1 <= 0 || i0 >= a.pk.length) continue;
        let lo = 0, mi = 0, hi = 0;
        for (let i = Math.max(0, i0); i < Math.min(a.pk.length, i1); i++) {
          if (a.lo[i] > lo) lo = a.lo[i]; if (a.mi[i] > mi) mi = a.mi[i]; if (a.hi[i] > hi) hi = a.hi[i];
        }
        const bar = (v, color) => { const y = Math.min(1, v) * (mid - 2); g.fillStyle = color; g.fillRect(x, mid - y, 1, y * 2); };
        bar(lo * 1.1, this.i ? '#c2410c' : '#1d4ed8'); bar(mi * 0.9, this.i ? '#fb923c' : '#22d3ee'); bar(hi * 0.7, '#f8fafc');
      }
      const beat = 60 / this.track.bpm;
      for (let n = Math.ceil((t0 - offset) / beat); offset + n * beat < t0 + span; n++) {
        const t = offset + n * beat;
        if (t < 0 || t > this.track.duration) continue;
        const bar = ((n % 4) + 4) % 4 === 0;
        g.fillStyle = bar ? '#ffffffcc' : '#ffffff55';
        g.fillRect((t - t0) / secPerPx, 0, 1, bar ? h : 8);
        if (!bar) g.fillRect((t - t0) / secPerPx, h - 8, 1, 8);
      }
      const flag = (p, color, label) => {
        const x = X(p);
        if (x < -10 || x > w + 10) return;
        g.fillStyle = color; g.fillRect(x, 0, 2, h); g.fillRect(x, 0, 12, 12);
        g.fillStyle = '#000'; g.font = 'bold 10px sans-serif'; g.fillText(label, x + 3, 10);
      };
      flag(this.cue, '#fbbf24', 'C');
      this.hot.forEach((p, n) => { if (p !== null) flag(p, HOT_COLORS[n], String(n + 1)); });
    }
    g.fillStyle = '#ef4444';
    g.fillRect(w / 2 - 1, 0, 2, h);
  }
  drawOverview(pos) {
    const c = this.ui.overview, g = this.fit(c), w = c.clientWidth, h = c.clientHeight;
    g.clearRect(0, 0, w, h);
    if (!this.track) return;
    const a = this.analysis;
    if (!this.overviewCache) {
      const o = document.createElement('canvas'); o.width = Math.max(1, Math.round(w)); o.height = h;
      const og = o.getContext('2d');
      for (let x = 0; x < o.width; x++) {
        const i0 = Math.floor(x / o.width * a.pk.length), i1 = Math.max(i0 + 1, Math.floor((x + 1) / o.width * a.pk.length));
        let pk = 0, lo = 0;
        for (let i = i0; i < i1 && i < a.pk.length; i++) { if (a.pk[i] > pk) pk = a.pk[i]; if (a.lo[i] > lo) lo = a.lo[i]; }
        og.fillStyle = this.accent; og.fillRect(x, h / 2 - pk * h / 2, 1, pk * h);
        og.fillStyle = '#ffffff99'; og.fillRect(x, h / 2 - lo * h / 4, 1, lo * h / 2);
      }
      this.overviewCache = o;
    }
    g.drawImage(this.overviewCache, 0, 0, w, h);
    const X = (p) => p / this.length * w;
    g.fillStyle = '#000000aa'; g.fillRect(0, 0, X(pos), h);
    if (this.loop) { g.fillStyle = '#4ade8055'; g.fillRect(X(this.loop.start), 0, Math.max(2, X(this.loop.end - this.loop.start)), h); }
    g.fillStyle = '#fbbf24'; g.fillRect(X(this.cue), 0, 2, h);
    this.hot.forEach((p, n) => { if (p !== null) { g.fillStyle = HOT_COLORS[n]; g.fillRect(X(p), 0, 2, h); g.fillRect(X(p) - 2, 0, 6, 6); } });
    g.fillStyle = '#fff'; g.fillRect(X(pos) - 1, 0, 2, h);
  }
  drawJog(pos) {
    const g = this.ui.jog.getContext('2d'), r = 190;
    g.clearRect(0, 0, 380, 380);
    g.save(); g.translate(r, r);
    const disc = (rad, color) => { g.beginPath(); g.arc(0, 0, rad, 0, 7); g.fillStyle = color; g.fill(); };
    disc(186, '#2a2a31'); disc(176, '#101013');
    g.rotate((pos / ctx.sampleRate / 1.8) * Math.PI * 2);
    for (let i = 0; i < 48; i++) { g.rotate(Math.PI / 24); g.fillStyle = '#55555f'; g.fillRect(-2, -184, 4, 7); }
    g.strokeStyle = '#ffffff0f'; g.lineWidth = 2;
    for (let rad = 80; rad < 134; rad += 9) { g.beginPath(); g.arc(0, 0, rad, 0, 7); g.stroke(); }
    disc(66, this.accent); disc(52, '#141418');
    g.fillStyle = '#fff'; g.fillRect(-3, -130, 6, 66);
    g.restore();
    g.fillStyle = this.accent; g.font = 'bold 44px sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle';
    g.fillText(this.name, r, r);
    if (this.track) {
      g.strokeStyle = this.accent; g.lineWidth = 5; g.beginPath();
      g.arc(r, r, 150, -Math.PI / 2, -Math.PI / 2 + Math.PI * 2 * pos / this.length); g.stroke();
    }
  }
  draw() {
    const pos = this.position();
    this.drawZoom(pos); this.drawOverview(pos); this.drawJog(pos); this.followVideo(pos);
    if (this.track) {
      const e = fmt(pos / this.sr), r = `-${fmt((this.length - pos) / this.sr)}`;
      if (this.ui.elapsed.textContent !== e) this.ui.elapsed.textContent = e;
      if (this.ui.remain.textContent !== r) this.ui.remain.textContent = r;
    }
  }
}

/* ---------- Sampler ---------- */
let samplerLevel = 0.8, activeSamples = new Set();
function playSample(n) {
  ctx.resume();
  const s = ctx.createBufferSource();
  s.buffer = samples[n]; s.connect(master.sampler);
  activeSamples.add(s);
  s.onended = () => { activeSamples.delete(s); s.disconnect(); };
  s.start();
}
function stopSamples() { activeSamples.forEach((s) => s.stop()); }

/* ---------- Library ---------- */
const library = [];
const playlists = new Map();
const KEY = new URLSearchParams(location.search).get('k') || '';
const ROW = 28;
let folder = 'all', demoId = 1, view = [], sortBy = null, sortDir = 1, analyzing = false, scanning = false;

const api = (name, params = {}) => `/api/${name}?${new URLSearchParams({ ...params, k: KEY })}`;
async function post(name, body = {}) {
  const res = await fetch(api(name), { method: 'POST', body: JSON.stringify(body) });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `Request failed (${res.status})`);
  return res.json();
}

/* tracks from disk are stored by the program; demo tracks live only in memory */
function addRecord(r) {
  let t = library.find((x) => x.id === r.id);
  if (!t) { t = { ...r, demo: false }; library.push(t); }
  return t;
}
function saveTrack(t) {
  if (t.demo || t.temp) return;
  post('update', { id: t.id, bpm: t.bpm, key: t.key, offset: t.offset, duration: t.duration, analyzed: t.analyzed }).catch((e) => console.warn(e));
}
function savePlaylists() {
  const out = {};
  for (const [name, ids] of playlists) out[name] = [...ids]; /* demo ids (m1-m3) are the same every run */
  post('playlists', { playlists: out }).catch((e) => console.warn(e));
}
async function loadLibrary() {
  try {
    const data = await (await fetch(api('library'))).json();
    data.tracks.forEach(addRecord);
    for (const [name, ids] of Object.entries(data.playlists || {})) playlists.set(name, new Set(ids));
  } catch (err) {
    console.warn(err);
    toast('The saved library could not be read.');
  }
  renderLibrary();
}

async function decodeTrack(t) {
  if (t.demo) return t.buffer;
  const res = await fetch(api('audio', { id: t.id, rate: ctx.sampleRate }));
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || 'file not readable');
  return ctx.decodeAudioData(await res.arrayBuffer());
}
/* decode a track and make sure it has waveforms, BPM and key */
async function prepareTrack(t) {
  const buffer = await decodeTrack(t);
  const analysis = (t.demo && t.cachedAnalysis) || await analyzeTrack(buffer);
  if (t.demo) t.cachedAnalysis = analysis;
  if (!t.analyzed) {
    t.bpm = analysis.bpm; t.offset = analysis.offset; t.key = t.key || analysis.key;
    t.analyzed = true;
  }
  t.duration = buffer.duration;
  saveTrack(t);
  renderLibrary();
  return { buffer, analysis };
}

async function addDemo(spec, buffer) {
  const t = { id: `m${demoId++}`, title: spec.title, artist: spec.artist, buffer, demo: true, video: false, bpm: 0, key: '', offset: 0, duration: buffer.duration, analyzed: false };
  t.cachedAnalysis = await analyzeTrack(buffer);
  Object.assign(t, { bpm: t.cachedAnalysis.bpm, key: t.cachedAnalysis.key, offset: t.cachedAnalysis.offset, analyzed: true });
  library.push(t);
  renderLibrary();
  return t;
}

async function importFiles(files) {
  const added = [];
  let skipped = 0;
  for (const [n, file] of files.entries()) {
    if (!/\.(mp3|wav|ogg|flac|m4a|aac|wma|aiff?|opus|mp4|m4v|mov|mkv|avi|webm|wmv|mpe?g|flv)$/i.test(file.name)) { skipped++; continue; }
    $('#status').textContent = `Adding ${n + 1} of ${files.length}…`;
    try {
      const res = await fetch(api('upload', { name: file.name }), { method: 'POST', body: file });
      if (!res.ok) throw new Error(res.status);
      added.push(addRecord(await res.json()));
    } catch (err) {
      console.warn(err);
      toast(`Could not add ${file.name}.`);
    }
    if (n % 25 === 0) renderLibrary();
  }
  if (skipped) toast(`${skipped} unsupported file(s) skipped.`);
  $('#status').textContent = '';
  renderLibrary();
  return added;
}

/* recursive folder import, done by the program so thousands of files stay fast */
async function importFolder(path) {
  if (scanning) return toast('A folder is already being imported.');
  scanning = true;
  try {
    const { started } = await post('import-folder', path ? { folder: path } : {});
    if (!started) return;
    let since = 0, added = 0;
    for (;;) {
      const s = await (await fetch(api('scan', { since }))).json();
      s.tracks.forEach(addRecord);
      added += s.tracks.length; since = s.next;
      $('#status').textContent = `Importing ${s.done} of ${s.found}…`;
      renderLibrary();
      if (!s.running && !s.tracks.length) break;
      await new Promise((r) => setTimeout(r, 200));
    }
    folder = 'mine';
    toast(added ? `${added} new songs and videos imported.` : 'No new songs or videos found in that folder.');
  } catch (err) {
    console.warn(err);
    toast(`Folder import failed: ${err.message}`);
  } finally {
    scanning = false;
    $('#status').textContent = '';
    renderLibrary();
  }
}

async function analyzeList() {
  if (analyzing) { analyzing = false; return; }
  const todo = view.filter((t) => !t.analyzed);
  if (!todo.length) return toast('All tracks in this list are already analyzed.');
  analyzing = true;
  $('#analyzeBtn').textContent = 'STOP ANALYZING';
  let failed = 0;
  for (const [n, t] of todo.entries()) {
    if (!analyzing) break;
    if (t.analyzed) continue;
    $('#status').textContent = `Analyzing ${n + 1} of ${todo.length}: ${t.title}`;
    try { await prepareTrack(t); } catch (err) { console.warn(err); failed++; }
    await tick();
  }
  analyzing = false;
  $('#analyzeBtn').textContent = 'ANALYZE BPM/KEY';
  $('#status').textContent = '';
  if (failed) toast(`${failed} file(s) could not be read.`);
}

function folderTracks(key) {
  if (key === 'all') return library;
  if (key === 'demo') return library.filter((t) => t.demo);
  if (key === 'mine') return library.filter((t) => !t.demo);
  if (key === 'video') return library.filter((t) => t.video);
  const set = playlists.get(key.slice(3));
  return library.filter((t) => set && set.has(t.id));
}

function renderLibrary() {
  const list = $('#folders');
  list.textContent = '';
  const item = (key, label) => {
    const li = el('li', `folder${folder === key ? ' active' : ''}`);
    li.append(el('span', 'truncate', label), el('span', 'text-zinc-500 text-xs', folderTracks(key).length));
    li.onclick = () => { folder = key; $('#scroller').scrollTop = 0; renderLibrary(); };
    if (key.startsWith('pl:')) {
      li.addEventListener('dragover', (e) => { e.preventDefault(); li.classList.add('dropping'); });
      li.addEventListener('dragleave', () => li.classList.remove('dropping'));
      li.addEventListener('drop', (e) => {
        const id = e.dataTransfer.getData('text/x-track');
        if (!id) return;
        e.preventDefault(); e.stopPropagation();
        playlists.get(key.slice(3)).add(id);
        savePlaylists(); renderLibrary();
      });
      const x = el('button', 'text-zinc-500 px-1', '×');
      x.title = 'Delete playlist';
      x.onclick = (e) => { e.stopPropagation(); playlists.delete(key.slice(3)); if (folder === key) folder = 'all'; savePlaylists(); renderLibrary(); };
      li.append(x);
    }
    list.append(li);
  };
  item('all', '📁 All Tracks'); item('demo', '🎛 Demo Tracks'); item('mine', '🎵 My Files'); item('video', '🎬 Videos');
  for (const name of playlists.keys()) item(`pl:${name}`, `☰ ${name}`);

  const q = $('#search').value.trim().toLowerCase();
  const source = folderTracks(folder);
  view = q ? source.filter((t) => `${t.title} ${t.artist} ${t.key}`.toLowerCase().includes(q)) : source.slice();
  if (sortBy) view.sort((a, b) => sortDir * (typeof a[sortBy] === 'number' ? a[sortBy] - b[sortBy] : String(a[sortBy]).localeCompare(String(b[sortBy]), undefined, { numeric: true })));
  $('#count').textContent = `${view.length.toLocaleString()} track${view.length === 1 ? '' : 's'}`;
  renderRows(true);
}

/* only the rows on screen exist in the page, so very large libraries stay smooth */
let firstRow = -1;
function renderRows(force) {
  const scroller = $('#scroller'), body = $('#tracks');
  const first = Math.max(0, Math.floor(scroller.scrollTop / ROW) - 4);
  if (!force && first === firstRow) return;
  firstRow = first;
  body.style.height = `${Math.max(view.length * ROW, ROW)}px`;
  body.textContent = '';
  if (!view.length) {
    body.append(el('div', 'text-center text-zinc-500 py-1 text-sm', $('#search').value ? 'No tracks match your search.' : 'This list is empty.'));
    return;
  }
  const last = Math.min(view.length, first + Math.ceil(scroller.clientHeight / ROW) + 8);
  for (let i = first; i < last; i++) {
    const t = view[i], tr = el('div', 'trow row');
    tr.style.top = `${i * ROW}px`;
    tr.draggable = true;
    tr.addEventListener('dragstart', (e) => e.dataTransfer.setData('text/x-track', t.id));
    const title = el('span', 'font-semibold', `${t.video ? '🎬 ' : ''}${t.title}`);
    title.title = `${t.artist} – ${t.title}`;
    tr.append(title, el('span', 'text-zinc-400', t.artist), el('span', 'font-mono', t.bpm ? t.bpm.toFixed(2) : '—'),
      el('span', 'font-mono', t.key || '—'), el('span', 'font-mono', t.duration ? fmt(t.duration) : '—'));
    const td = el('span', 'text-right');
    decks.forEach((d) => {
      const b = el('button', `btn px-2 ml-1 ${d.i ? 'text-orange-400' : 'text-cyan-300'}`, `Load ${d.name}`);
      b.onclick = () => d.load(t);
      td.append(b);
    });
    if (!t.demo) {
      const x = el('button', 'btn px-2 ml-1', '×');
      const inList = folder.startsWith('pl:');
      x.title = inList ? 'Remove from playlist' : 'Remove from library (the file stays on disk)';
      x.onclick = () => {
        if (inList) { playlists.get(folder.slice(3)).delete(t.id); savePlaylists(); }
        else {
          library.splice(library.indexOf(t), 1);
          playlists.forEach((s) => s.delete(t.id));
          post('remove', { ids: [t.id] }).catch((e) => console.warn(e));
          savePlaylists();
        }
        renderLibrary();
      };
      td.append(x);
    }
    tr.append(td);
    body.append(tr);
  }
}

function bindLibrary() {
  let timer = 0;
  $('#search').oninput = () => { clearTimeout(timer); timer = setTimeout(() => { $('#scroller').scrollTop = 0; renderLibrary(); }, 120); };
  $('#scroller').onscroll = () => renderRows(false);
  document.querySelectorAll('[data-sort]').forEach((h) => {
    h.onclick = () => { sortDir = sortBy === h.dataset.sort ? -sortDir : 1; sortBy = h.dataset.sort; renderLibrary(); };
  });
  $('#importFolder').onclick = () => importFolder();
  $('#addFiles').onclick = async () => {
    try {
      const { tracks } = await post('import-files');
      tracks.forEach(addRecord);
      if (tracks.length) toast(`${tracks.length} file(s) added.`);
      renderLibrary();
    } catch (err) { toast(`Could not add files: ${err.message}`); }
  };
  $('#analyzeBtn').onclick = analyzeList;
  $('#newList').onclick = () => { $('#newListForm').classList.toggle('hidden'); $('#newListName').focus(); };
  $('#newListForm').onsubmit = (e) => {
    e.preventDefault();
    const name = $('#newListName').value.trim();
    if (!name) return;
    if (playlists.has(name)) return toast('A playlist with that name already exists.');
    playlists.set(name, new Set());
    $('#newListName').value = ''; $('#newListForm').classList.add('hidden');
    folder = `pl:${name}`;
    savePlaylists(); renderLibrary();
  };
}

/* ---------- Mixer ---------- */
let crossCurve = 'smooth', stripUi = [];
function applyCrossfader() {
  const x = Number($('#xfader').value);
  const [a, b] = crossCurve === 'smooth'
    ? [Math.cos(x * Math.PI / 2), Math.sin(x * Math.PI / 2)]
    : [Math.min(1, (1 - x) / 0.05), Math.min(1, x / 0.05)];
  ramp(master.channels[0].xf.gain, Math.abs(a) < 1e-6 ? 0 : a, 0.005);
  ramp(master.channels[1].xf.gain, Math.abs(b) < 1e-6 ? 0 : b, 0.005);
  updateMonitor();
}
/* the video monitor mixes the two pictures the same way the sound is mixed */
function updateMonitor() {
  if (!decks.length) return;
  const x = Number($('#xfader').value);
  const has = decks.map((d) => d.track && d.track.video && !d.video.classList.contains('hidden'));
  /* video B sits on top of video A, so B's opacity alone sets the blend */
  $('#video1').style.opacity = has[0] ? x : 1;
  $('#video0').style.opacity = has[1] && x > 0.999 ? 0 : 1;
  $('#monitorHint').classList.toggle('hidden', has[0] || has[1]);
}
const eqGain = (v) => (v <= 0 ? Math.pow(1 + v, 2) : Math.pow(10, 6 * v / 20));

function buildStrip(i) {
  const host = $(`#strip${i}`), ch = master.channels[i], knobs = {}, kills = {}, state = {};
  host.append(el('div', 'lbl', `CH ${i ? 'B' : 'A'}`));
  knob(host, { label: 'GAIN', onChange: (v) => ramp(ch.trim.gain, Math.pow(10, v * 12 / 20)) });
  for (const [band, label] of [['high', 'HIGH'], ['mid', 'MID'], ['low', 'LOW']]) {
    const row = el('div', 'flex items-center gap-1');
    const kill = el('button', 'btn kill', 'KILL');
    const update = () => ramp(ch.eq.bands[band].gain, state[band] ? 0 : eqGain(knobs[band].get()), 0.008);
    kill.onclick = () => { state[band] = !state[band]; kill.classList.toggle('active', !!state[band]); update(); };
    if (i) row.append(kill);
    knobs[band] = knob(row, { label, onChange: update });
    if (!i) row.append(kill);
    kills[band] = kill;
    host.append(row);
  }
  knob(host, { label: 'LPF ◄ FILTER ► HPF', onChange: (v) => ch.setFilter(v) });
  const pfl = el('button', 'btn px-2 text-[10px]', '🎧 CUE');
  pfl.title = 'Pre-fader listen';
  let on = false;
  pfl.onclick = () => { on = !on; pfl.classList.toggle('active', on); ramp(ch.pfl.gain, on ? 1 : 0); };
  host.append(pfl);
  const row = el('div', 'flex gap-2 items-end');
  const vu = el('canvas'); vu.width = 14; vu.height = 120;
  const fader = el('input', 'vfader up'); fader.type = 'range'; fader.min = 0; fader.max = 1; fader.step = 0.005; fader.value = 0.85; fader.setAttribute('aria-label', `Channel ${i ? 'B' : 'A'} volume`);
  fader.oninput = () => ramp(ch.fader.gain, Number(fader.value));
  if (i) row.append(vu, fader); else row.append(fader, vu);
  host.append(row);
  stripUi[i] = { vu };
}

const meterData = new Float32Array(1024), meterState = new Map();
function drawMeter(canvas, node) {
  node.getFloatTimeDomainData(meterData);
  let peak = 0;
  for (let i = 0; i < meterData.length; i++) { const v = Math.abs(meterData[i]); if (v > peak) peak = v; }
  const db = 20 * Math.log10(peak + 1e-6);
  const level = Math.max(clamp((db + 42) / 45, 0, 1), (meterState.get(canvas) || 0) - 0.02);
  meterState.set(canvas, level);
  const g = canvas.getContext('2d'), h = canvas.height, n = Math.floor(h / 6);
  g.clearRect(0, 0, 14, h);
  for (let s = 0; s < n; s++) {
    const lit = level * n > s, f = s / n;
    g.fillStyle = f > 0.87 ? (lit ? '#ef4444' : '#3b1212') : f > 0.68 ? (lit ? '#facc15' : '#36300c') : (lit ? '#4ade80' : '#0f2f1c');
    g.fillRect(1, h - (s + 1) * 6, 12, 4);
  }
}

/* ---------- Recording ---------- */
const rec = { on: false, started: 0, recorder: null, chunks: [], busy: false };
/* the program writes the file itself and asks where to put it */
async function saveMix(blob, ext) {
  const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
  $('#status').textContent = 'Saving your mix…';
  try {
    const res = await fetch(api('recording', { name: `MixDeck-mix-${stamp}.${ext}` }), { method: 'POST', body: blob });
    if (!res.ok) throw new Error(res.status);
    const out = await res.json();
    rec.saved = out.path;
    toast(out.backup ? `Mix kept in ${out.path}` : `Mix saved to ${out.path}`);
  } catch (err) {
    console.warn(err);
    toast('The mix could not be saved. Check free disk space.');
  } finally {
    rec.busy = false;
    $('#status').textContent = '';
  }
}
function toggleRecord() {
  if (rec.busy) return toast('Still saving the last mix.');
  const btn = $('#recBtn'), format = $('#recFormat');
  if (!rec.on) {
    ctx.resume();
    rec.format = format.value; rec.chunks = [];
    if (rec.format === 'webm') {
      const type = ['audio/webm;codecs=opus', 'audio/webm'].find((t) => MediaRecorder.isTypeSupported(t));
      if (!type) return toast('WEBM recording is not available. Choose WAV.');
      rec.recorder = new MediaRecorder(master.stream.stream, { mimeType: type, audioBitsPerSecond: 256000 });
      rec.recorder.ondataavailable = (e) => { if (e.data.size) rec.chunks.push(e.data); };
      rec.recorder.onstop = () => { saveMix(new Blob(rec.chunks, { type: 'audio/webm' }), 'webm'); };
      rec.recorder.start(1000);
    } else {
      master.tap.port.onmessage = (e) => {
        if (e.data.pcm) rec.chunks.push(e.data.pcm);
        if (e.data.done) { saveMix(wavBlob(rec.chunks, ctx.sampleRate), 'wav'); rec.chunks = []; }
      };
      master.tap.port.postMessage('start');
    }
    rec.on = true; rec.started = performance.now(); format.disabled = true;
    btn.textContent = '■ STOP & SAVE'; btn.classList.add('active');
  } else {
    rec.on = false; rec.busy = true; format.disabled = false;
    if (rec.format === 'webm') rec.recorder.stop(); else master.tap.port.postMessage('stop');
    btn.textContent = '● RECORD MIX'; btn.classList.remove('active');
  }
}

/* ---------- Keyboard ---------- */
const SHORTCUTS = [
  ['Q / W', 'Play or pause Deck A / B'], ['A / S', 'Cue Deck A / B (hold to preview)'], ['Z / X', 'Sync Deck A / B'],
  ['1 – 4', 'Hot cues 1–4 on Deck A'], ['7 8 9 0', 'Hot cues 1–4 on Deck B'], ['Shift + number', 'Delete that hot cue'],
  ['← / →', 'Move the crossfader'], ['↓', 'Centre the crossfader'], ['R', 'Start or stop recording'], ['Esc', 'Close this help or leave full-screen video'], ['F11', 'Full-screen window'],
];
function bindKeys() {
  SHORTCUTS.forEach(([k, d]) => { const tr = el('tr'); tr.append(el('td', 'font-mono text-amber-300 pr-4', k), el('td', '', d)); $('#keys').append(tr); });
  const hotKeys = { Digit1: [0, 0], Digit2: [0, 1], Digit3: [0, 2], Digit4: [0, 3], Digit7: [1, 0], Digit8: [1, 1], Digit9: [1, 2], Digit0: [1, 3] };
  const typing = (t) => t && ((t.tagName === 'INPUT' && t.type !== 'range') || t.tagName === 'SELECT' || t.tagName === 'TEXTAREA');
  window.addEventListener('keydown', (e) => {
    if (e.code === 'Escape') { $('#help').classList.add('hidden'); if (document.fullscreenElement) document.exitFullscreen(); return; }
    if (typing(e.target) || e.ctrlKey || e.metaKey || e.altKey || !$('#splash').classList.contains('hidden')) return;
    const x = $('#xfader');
    if (e.code === 'ArrowLeft' || e.code === 'ArrowRight' || e.code === 'ArrowDown') {
      e.preventDefault();
      x.value = e.code === 'ArrowDown' ? 0.5 : clamp(Number(x.value) + (e.code === 'ArrowLeft' ? -0.05 : 0.05), 0, 1);
      applyCrossfader();
      return;
    }
    if (e.repeat) return;
    if (e.code === 'KeyQ') decks[0].toggle();
    else if (e.code === 'KeyW') decks[1].toggle();
    else if (e.code === 'KeyA') decks[0].cueDown();
    else if (e.code === 'KeyS') decks[1].cueDown();
    else if (e.code === 'KeyZ') decks[0].sync();
    else if (e.code === 'KeyX') decks[1].sync();
    else if (e.code === 'KeyR') toggleRecord();
    else if (hotKeys[e.code]) { const [d, n] = hotKeys[e.code]; decks[d].hotCue(n, e.shiftKey); }
  });
  window.addEventListener('keyup', (e) => {
    if (e.code === 'KeyA') decks[0].cueUp();
    if (e.code === 'KeyS') decks[1].cueUp();
  });
  window.addEventListener('blur', () => decks.forEach((d) => { d.cueUp(); d.setBend(0); }));
}

/* ---------- Startup ---------- */
function frame() {
  decks.forEach((d) => d.draw());
  master.channels.forEach((c, i) => drawMeter(stripUi[i].vu, c.meter));
  drawMeter($('#vuMaster'), master.meter);
  drawMeter($('#vuCue'), master.cueMeter);
  if (rec.on) $('#recTime').textContent = fmt((performance.now() - rec.started) / 1000);
  requestAnimationFrame(frame);
}

async function start() {
  const msg = $('#splashMsg'), btn = $('#startBtn');
  btn.disabled = true;
  try {
    msg.textContent = 'Starting audio engine…';
    await createEngine(WORKLET_SOURCE);
    ctx.resume();
    samples = renderSamples(ctx.sampleRate);
    decks = [new Deck(0), new Deck(1)];
    buildStrip(0); buildStrip(1);
    knob($('#kMaster'), { label: 'VOLUME', min: 0, max: 1, value: 0.8, onChange: (v) => ramp(master.volume.gain, v) });
    knob($('#kCueVol'), { label: 'PHONES', min: 0, max: 1, value: 0.8, onChange: (v) => ramp(master.cueVol.gain, v) });
    applyCrossfader();
    renderLibrary();
    await loadLibrary();
    for (let i = 0; i < DEMOS.length; i++) {
      msg.textContent = `Generating demo track ${i + 1} of ${DEMOS.length}…`;
      await tick();
      const spec = DEMOS[i];
      await addDemo(spec, await renderDemo(spec, ctx.sampleRate));
    }
    const demos = library.filter((t) => t.demo);
    await decks[0].load(demos[0]); await decks[1].load(demos[1]);
    $('#splash').classList.add('hidden');
    requestAnimationFrame(frame);
    window.appReady = true;
  } catch (err) {
    console.error(err);
    msg.textContent = `Could not start the audio engine: ${err.message}. Check that a sound device is connected and restart.`;
    btn.disabled = false;
  }
}

function init() {
  $('#startBtn').onclick = start;
  $('#xfader').oninput = applyCrossfader;
  for (const [id, mode] of [['#curveSmooth', 'smooth'], ['#curveSharp', 'sharp']]) {
    $(id).onclick = () => {
      crossCurve = mode;
      $('#curveSmooth').classList.toggle('active', mode === 'smooth');
      $('#curveSharp').classList.toggle('active', mode === 'sharp');
      applyCrossfader();
    };
  }
  let split = false;
  $('#splitBtn').onclick = () => { split = !split; $('#splitBtn').classList.toggle('active', split); master.setSplit(split); };
  $('#recBtn').onclick = toggleRecord;
  $('#zoomIn').onclick = () => { zoomSeconds = Math.max(2, zoomSeconds / 1.5); };
  $('#zoomOut').onclick = () => { zoomSeconds = Math.min(20, zoomSeconds * 1.5); };
  $('#helpBtn').onclick = () => $('#help').classList.remove('hidden');
  $('#helpClose').onclick = () => $('#help').classList.add('hidden');
  bindLibrary();
  /* file drops outside a deck go to the library; never let a drop navigate away */
  window.addEventListener('dragover', (e) => e.preventDefault());
  window.addEventListener('drop', (e) => { e.preventDefault(); if (e.dataTransfer.files.length && master) importFiles([...e.dataTransfer.files]); });
  $('#monitor').ondblclick = () => {
    if (document.fullscreenElement) document.exitFullscreen(); else $('#monitor').requestFullscreen();
  };
  /* buttons and sliders must not keep focus, so shortcuts keep working */
  window.addEventListener('pointerup', () => {
    const a = document.activeElement;
    if (a && (a.tagName === 'BUTTON' || a.type === 'range')) a.blur();
  });
  window.addEventListener('contextmenu', (e) => e.preventDefault());
  bindKeys();
  /* in the desktop window audio may start at once; no button press needed */
  if (navigator.userAgent.includes('QtWebEngine')) start();
}
init();

</script>
</body>
</html>'''

if __name__ == "__main__":
    sys.exit(run_window())
