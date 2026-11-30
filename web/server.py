"""Serve LightWorld's browser frontend and relay it to the background service.

The UPBGE player draws the world on a virtual display, as it does in the macOS app's
window. This server sends that display to the page as pictures, passes the page's keys
and mouse to the player, and pauses the player around each request as the macOS app does.
"""

import argparse
import base64
import ctypes
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.model import DesignModel, ModelError
from bridge.client import upbge_home

STATIC = Path(__file__).resolve().parent / "static"
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json",
    ".svg": "image/svg+xml", ".png": "image/png", ".txt": "text/plain; charset=utf-8",
}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
MAX_PROMPT = 2000
MAX_REQUEST = 1 << 20
MAX_UPLOAD = 256 << 20
MAX_RECORDS = 600
UNTITLED = "Untitled World"
# Pictures are taken faster than the player draws them, so that none is missed. One encoder
# thread keeps up with that rate up to about two megapixels; larger pictures are taken slower.
FRAME_RATE = 60
LARGE_PICTURE = 2_100_000
LARGE_FRAME_RATE = 30
# ffmpeg's JPEG scale runs from 2 (best) to 31.
JPEG_QUALITY = 4
MESA_EGL = Path("/usr/share/glvnd/egl_vendor.d/50_mesa.json")
WEBSOCKET_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WEBSOCKET_TEXT, WEBSOCKET_BINARY, WEBSOCKET_CLOSE, WEBSOCKET_PING, WEBSOCKET_PONG = 1, 2, 8, 9, 10
# Browser key codes the player understands, as X key symbols. The arrows walk like W, A, S and D.
KEYS = {
    "KeyW": 0x77, "KeyA": 0x61, "KeyS": 0x73, "KeyD": 0x64, "KeyV": 0x76,
    "ArrowUp": 0x77, "ArrowLeft": 0x61, "ArrowDown": 0x73, "ArrowRight": 0x64,
    "ShiftLeft": 0xFFE1, "ShiftRight": 0xFFE2,
}
LEFT_BUTTON, WHEEL_UP, WHEEL_DOWN = 1, 4, 5


class RequestError(Exception):
    def __init__(self, message, status=HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


def atomic_write(path, text, mode=0o600):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def service_python():
    # The MCP server's packages are built for the engine's own interpreter.
    bundled = sorted(upbge_home().glob("*/python/bin/python3.*"))
    return str(bundled[0]) if bundled else sys.executable


def world_filename(value):
    if not isinstance(value, str):
        raise RequestError("Enter a name for the world.")
    name = value.strip()
    if name.lower().endswith(".blend"):
        name = name[:-6].rstrip()
    if (not name or len(name) > 120 or name.startswith(".")
            or any(char in name for char in '/\\\x00') or any(ord(char) < 32 for char in name)):
        raise RequestError("World names cannot be empty, start with a dot, or contain slashes.")
    return name + ".blend"


class Display:
    """A virtual X display for the player's window."""

    def __init__(self, size, log):
        environment = dict(os.environ)
        # Xvfb only draws in software. Left to choose, it can crash in a GPU vendor's EGL library.
        if MESA_EGL.is_file():
            environment.setdefault("__EGL_VENDOR_LIBRARY_FILENAMES", str(MESA_EGL))
        reader, writer = os.pipe()
        try:
            self.process = subprocess.Popen(
                ["Xvfb", "-displayfd", str(writer), "-screen", "0", f"{size[0]}x{size[1]}x24", "-nolisten", "tcp"],
                pass_fds=[writer], env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        finally:
            os.close(writer)
        try:
            # Xvfb writes the number of the display it took once it accepts connections.
            ready, _, _ = select.select([reader], [], [], 15)
            number = os.read(reader, 16).strip() if ready else b""
        finally:
            os.close(reader)
        if not number.isdigit():
            self.close()
            raise OSError("Xvfb did not start")
        self.name = ":" + number.decode()

    def close(self):
        end_process(self.process)


class Capture:
    """The display as JPEG pictures. A picture is kept only when it differs from the last one."""

    def __init__(self, display, size, log, ended):
        self.changed = threading.Condition()
        self.picture = None
        self.serial = 0
        self.ended = ended
        rate = FRAME_RATE if size[0] * size[1] <= LARGE_PICTURE else LARGE_FRAME_RATE
        self.process = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "x11grab", "-framerate", str(rate),
             "-video_size", f"{size[0]}x{size[1]}", "-draw_mouse", "0", "-i", display,
             # One encoder thread: a pool of them holds pictures back until every thread has one.
             "-c:v", "mjpeg", "-threads", "1", "-pix_fmt", "yuvj420p", "-q:v", str(JPEG_QUALITY),
             "-flush_packets", "1", "-f", "mpjpeg", "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
        )
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        stream = self.process.stdout
        while True:
            line = stream.readline()
            if not line:
                break
            if not line.lower().startswith(b"content-length:"):
                continue
            length = int(line.split(b":", 1)[1])
            while stream.readline().strip():
                pass
            picture = stream.read(length)
            if len(picture) < length:
                break
            if picture != self.picture:
                with self.changed:
                    self.picture = picture
                    self.serial += 1
                    self.changed.notify_all()
        self.ended()

    def after(self, serial, seconds):
        """Wait for a picture newer than `serial`. Returns the latest picture and its number."""
        with self.changed:
            self.changed.wait_for(lambda: self.serial != serial, seconds)
            return self.picture, self.serial

    def close(self):
        end_process(self.process)


class Controls:
    """Keys and mouse for the player's window, sent through the display's XTEST extension."""

    def __init__(self, display, size):
        self.size = size
        self.lock = threading.Lock()
        self.held = {}
        x11 = ctypes.CDLL("libX11.so.6")
        self.xtest = xtest = ctypes.CDLL("libXtst.so.6")
        pointer, number, unsigned, long = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_ulong
        x11.XOpenDisplay.restype = pointer
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XKeysymToKeycode.argtypes = [pointer, long]
        x11.XFlush.argtypes = [pointer]
        xtest.XTestFakeKeyEvent.argtypes = [pointer, unsigned, number, long]
        xtest.XTestFakeButtonEvent.argtypes = [pointer, unsigned, number, long]
        xtest.XTestFakeMotionEvent.argtypes = [pointer, number, number, number, long]
        self.flush = x11.XFlush
        self.display = x11.XOpenDisplay(display.encode())
        if not self.display:
            raise OSError("could not connect to the virtual display")
        self.keycodes = {code: x11.XKeysymToKeycode(self.display, symbol) for code, symbol in KEYS.items()}
        # With no window manager, the window under the pointer has the keyboard.
        self.move(0.5, 0.5)

    def move(self, x, y):
        width, height = self.size
        with self.lock:
            self.xtest.XTestFakeMotionEvent(self.display, -1, round(min(1, max(0, x)) * (width - 1)),
                                            round(min(1, max(0, y)) * (height - 1)), 0)
            self.flush(self.display)

    def press(self, viewer, control, down):
        """Hold or release a key (a browser key code) or the left mouse button for one viewer."""
        keycode = None if control == LEFT_BUTTON else self.keycodes.get(control)
        if control != LEFT_BUTTON and not keycode:
            return
        holder = (viewer, control)
        with self.lock:
            if down == (holder in self.held):
                return
            if down:
                self.held[holder] = keycode
            else:
                del self.held[holder]
            # Two controls can share a key, and two pages can hold the same one.
            if any(other != holder and (other[1] == control or (keycode and code == keycode))
                   for other, code in self.held.items()):
                return
            if control == LEFT_BUTTON:
                self.xtest.XTestFakeButtonEvent(self.display, LEFT_BUTTON, down, 0)
            else:
                self.xtest.XTestFakeKeyEvent(self.display, keycode, down, 0)
            self.flush(self.display)

    def wheel(self, notches):
        button = WHEEL_UP if notches > 0 else WHEEL_DOWN
        with self.lock:
            for _ in range(min(abs(notches), 8)):
                self.xtest.XTestFakeButtonEvent(self.display, button, True, 0)
                self.xtest.XTestFakeButtonEvent(self.display, button, False, 0)
            self.flush(self.display)

    def release(self, viewer):
        for item in [item for item in list(self.held) if item[0] == viewer]:
            self.press(viewer, item[1], False)

    def apply(self, viewer, event):
        """Carry out one input message from a page."""
        kind = event.get("type")
        if kind == "key" and isinstance(event.get("code"), str):
            self.press(viewer, event["code"], event.get("down") is True)
        elif kind == "move" and all(type(event.get(axis)) in (int, float) and math.isfinite(event[axis]) for axis in "xy"):
            self.move(event["x"], event["y"])
        elif kind == "button":
            self.press(viewer, LEFT_BUTTON, event.get("down") is True)
        elif kind == "wheel" and type(event.get("notches")) is int and event["notches"]:
            self.wheel(event["notches"])
        elif kind == "release":
            self.release(viewer)


def end_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def websocket_frame(opcode, payload=b""):
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, length])
    elif length < 1 << 16:
        header = bytes([0x80 | opcode, 126]) + length.to_bytes(2, "big")
    else:
        header = bytes([0x80 | opcode, 127]) + length.to_bytes(8, "big")
    return header + payload


def read_websocket(stream):
    """Read one short, unfragmented message from a page. Returns its opcode and payload."""
    header = stream.read(2)
    if len(header) < 2:
        return WEBSOCKET_CLOSE, b""
    length = header[1] & 0x7F
    # Pages mask what they send, and nothing the page sends needs a long frame.
    if not header[0] & 0x80 or not header[1] & 0x80 or length > 125:
        raise ValueError("unsupported WebSocket frame")
    mask = stream.read(4)
    payload = stream.read(length)
    if len(mask) < 4 or len(payload) < length:
        return WEBSOCKET_CLOSE, b""
    return header[0] & 0x0F, bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))


class Session:
    def __init__(self, state, worlds, settings_path, size):
        self.state = state
        self.worlds = worlds
        self.settings_path = settings_path
        self.size = size
        self.uploads = state / "uploads"
        self.lock = threading.RLock()
        self.records = []
        self.sequence = 0
        self.listeners = set()
        self.phase = "booting"
        self.fatal = None
        self.blend_path = None
        self.world_name = UNTITLED
        self.world_file = None
        self.operation = None
        self.saving = None
        self.third_person = True
        self.id = uuid4().hex
        self.closing = False
        self.service = None
        self.display = None
        self.capture = None
        self.controls = None
        self.player = None
        self.logs = []

    # Records are the event stream shown to every open page.

    def record(self, record_type, **fields):
        with self.lock:
            self.sequence += 1
            entry = {"seq": self.sequence, "time": round(time.time() * 1000), "type": record_type, **fields}
            self.records.append(entry)
            del self.records[:-MAX_RECORDS]
            for listener in self.listeners:
                listener.put(entry)
            return entry

    def subscribe(self, after):
        listener = Queue()
        with self.lock:
            for entry in self.records:
                if entry["seq"] > after:
                    listener.put(entry)
            self.listeners.add(listener)
        return listener

    def unsubscribe(self, listener):
        with self.lock:
            self.listeners.discard(listener)

    def snapshot(self):
        with self.lock:
            start = max((index for index, entry in enumerate(self.records) if entry["type"] == "begin"), default=0)
            return {
                "session": self.id, "phase": self.phase, "fatal": self.fatal, "sequence": self.sequence,
                "world_name": self.world_name, "world_file": self.world_file,
                "operation": self.operation and {key: self.operation[key] for key in ("id", "kind", "prompt", "name")},
                "saving": self.saving is not None,
                "third_person": self.third_person,
                "log": self.records[start:],
                "settings": self.public_settings(),
            }

    # Model settings take the place of the macOS Keychain item.

    def load_settings(self):
        try:
            settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
            DesignModel(settings)
        except (OSError, ValueError, ModelError):
            return None
        return {key: settings[key].strip() for key in ("api_key", "base_url", "model")}

    def public_settings(self):
        settings = self.load_settings()
        if settings is None:
            return {"configured": False, "base_url": "", "model": "", "key_hint": ""}
        key = settings["api_key"]
        hint = f"{key[:3]}…{key[-4:]}" if len(key) >= 12 else "…"
        return {"configured": True, "base_url": settings["base_url"], "model": settings["model"], "key_hint": hint}

    def save_settings(self, values):
        if not isinstance(values, dict):
            raise RequestError("Enter your API key, Base URL, and model ID.")
        settings = {key: values.get(key).strip() if isinstance(values.get(key), str) else ""
                    for key in ("api_key", "base_url", "model")}
        if not settings["api_key"]:
            saved = self.load_settings()
            if saved is not None:
                # A saved key only goes to the address it was saved for.
                if settings["base_url"] != saved["base_url"]:
                    raise RequestError("Enter the API key again to change the Base URL.")
                settings["api_key"] = saved["api_key"]
        try:
            DesignModel(settings)
        except ModelError as error:
            raise RequestError(str(error)) from None
        self.settings_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_write(self.settings_path, json.dumps(settings) + "\n")
        return self.public_settings()

    # The virtual display and the background service.

    def log(self, name):
        output = (self.state / name).open("ab")
        self.logs.append(output)
        return output

    def start(self):
        self.state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state.mkdir(exist_ok=True, mode=0o700)
        self.uploads.mkdir(exist_ok=True)
        self.worlds.mkdir(parents=True, exist_ok=True)
        self.display = Display(self.size, self.log("display.log"))
        self.controls = Controls(self.display.name, self.size)
        self.capture = Capture(self.display.name, self.size, self.log("capture.log"), self.capture_ended)
        environment = dict(os.environ)
        certificates = ROOT / "blender-mcp/site-packages/certifi/cacert.pem"
        if "SSL_CERT_FILE" not in environment and certificates.is_file():
            environment["SSL_CERT_FILE"] = str(certificates)
        self.service = subprocess.Popen(
            [service_python(), "-I", "-B", str(ROOT / "backend/main.py"), "--state", str(self.state)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log("service.log"),
            env=environment, encoding="utf-8", errors="replace",
        )
        threading.Thread(target=self.read_service, daemon=True).start()
        threading.Thread(target=self.watch_view, daemon=True).start()

    def read_service(self):
        for line in self.service.stdout:
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    self.handle(event)
            except Exception as error:
                print(f"[LightWorld] Could not handle a service event: {error!r}", file=sys.stderr, flush=True)
        self.stopped("The background service stopped. See service.log for details.")

    def capture_ended(self):
        self.stopped("The picture of the world stopped. See capture.log for details.")

    def stopped(self, message):
        with self.lock:
            if not self.closing and self.phase != "fatal":
                self.fail(message)

    def send(self, **command):
        with self.lock:
            try:
                self.service.stdin.write(json.dumps(command, ensure_ascii=False) + "\n")
                self.service.stdin.flush()
            except (OSError, ValueError):
                raise RequestError("Could not reach the background service.", HTTPStatus.SERVICE_UNAVAILABLE) from None

    def fail(self, message):
        self.phase = "fatal"
        self.fatal = message
        self.operation = None
        self.saving = None
        self.record("fatal", message=message)

    # The player.

    def open_player(self, blend_path):
        """Start the player on the first scene and wait until it shows it."""
        width, height = self.size
        environment = {**os.environ, "DISPLAY": self.display.name, "LIGHTWORLD_STATE_DIR": str(self.state),
                       "LIGHTWORLD_AVATAR": str(ROOT / "runtime/avatar.blend")}
        environment.pop("WAYLAND_DISPLAY", None)
        log = self.log("player.log")
        try:
            player = subprocess.Popen(
                [str(upbge_home() / "blenderplayer"), "-w", str(width), str(height), "0", "0", blend_path],
                cwd=self.state, env=environment, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            )
        except OSError:
            self.stopped("Could not start the UPBGE player. Run scripts/setup-linux.sh again.")
            return
        self.player = player
        threading.Thread(target=self.watch_exit, args=(player,), daemon=True).start()
        report = self.await_player(lambda report: report.get("status") == "ready"
                                   and report.get("blend_path") == blend_path, 90)
        with self.lock:
            if self.phase != "booting":
                return
            if report is None:
                self.fail("The player did not show the first scene. See player.log for details.")
                return
            self.blend_path = blend_path
            self.phase = "ready"
            self.record("boot")

    def watch_exit(self, player):
        player.wait()
        self.stopped("The UPBGE player stopped. See player.log for details.")

    def watch_view(self):
        while not self.closing:
            time.sleep(0.2)
            report = self.player_report()
            if report is None:
                continue
            third_person = report.get("third_person") is True
            with self.lock:
                if third_person != self.third_person:
                    self.third_person = third_person
                    self.record("view", third_person=third_person)

    def player_report(self):
        """What the running player last wrote about itself, or None before it has."""
        player = self.player
        try:
            report = json.loads((self.state / "player.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if player is None or not isinstance(report, dict) or report.get("pid") != player.pid:
            return None
        return report

    def await_player(self, accept, seconds):
        """Wait for a report from the player that `accept` takes. Returns None when none comes in time."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.closing and self.phase != "fatal":
            report = self.player_report()
            if report is not None and accept(report):
                return report
            time.sleep(0.05)
        return None

    def pause(self, paused):
        atomic_write(self.state / "movement.json", json.dumps({"pid": self.player.pid, "paused": paused}))

    def handle(self, event):
        kind = event.get("event")
        with self.lock:
            if kind == "boot":
                threading.Thread(target=self.open_player, args=(event["blend_path"],), daemon=True).start()
            elif kind == "stage":
                fields = {key: event[key] for key in ("phase", "message", "level", "request_id", "operation") if key in event}
                self.record("stage", **fields)
            elif kind == "published":
                operation = self.operation
                if operation is not None and event.get("request_id") == operation["id"]:
                    threading.Thread(target=self.published, args=(operation, event), daemon=True).start()
            elif kind == "error":
                self.failed(event)
            elif kind in ("saved", "save_error"):
                self.saved(kind, event)
            elif kind == "fatal":
                self.fail(event.get("message") or "LightWorld could not start.")

    def published(self, operation, event):
        """Wait for the player to load the scene the service published, then let the viewer walk again."""
        blend_path = event["blend_path"]
        report = self.await_player(
            lambda report: (report.get("status") == "ready" and report.get("blend_path") == blend_path)
            or (report.get("status") == "load_error" and report.get("target_blend_path") == blend_path), 45)
        with self.lock:
            if self.operation is not operation:
                return
            if report is None or report["status"] != "ready":
                # The service has moved on to a scene that the player does not show.
                self.fail((report or {}).get("message")
                          or "The player did not load the updated scene. See player.log for details.")
                return
            self.blend_path = blend_path
            if operation["kind"] == "open":
                self.world_name = operation["name"]
                self.world_file = operation["file"]
            self.finish(operation)
            try:
                self.send(command="scene_loaded", player_pid=self.player.pid)
            except RequestError as error:
                print(f"[LightWorld] Could not confirm the scene load: {error}", file=sys.stderr, flush=True)
            self.record("published", kind=operation["kind"], request_id=operation["id"],
                        changes=event.get("changes"), world_name=self.world_name)

    def failed(self, event):
        operation = self.operation
        request = event.get("request_id")
        if operation is None or (request is not None and request != operation["id"]):
            return
        self.finish(operation)
        self.record("error", kind=operation["kind"], request_id=operation["id"],
                    message=event.get("message") or "The operation did not complete.", phase=event.get("phase"))

    def finish(self, operation):
        self.operation = None
        self.phase = "ready"
        upload = operation.get("upload")
        if upload is not None:
            upload.unlink(missing_ok=True)
        try:
            self.pause(False)
        except OSError as error:
            print(f"[LightWorld] Could not resume navigation: {error}", file=sys.stderr, flush=True)

    def saved(self, kind, event):
        saving = self.saving
        if saving is None or event.get("request_id") != saving["id"]:
            return
        self.saving = None
        if kind == "saved":
            self.world_file = saving["file"]
            self.world_name = saving["file"][:-6]
            self.record("saved", message=event.get("message") or "World saved.", world_name=self.world_name)
        else:
            self.record("save_error", message=event.get("message") or "Could not save the world.")

    # Requests from the page.

    def begin(self, kind, **details):
        """Claim the session for one request and stop the viewer where they stand."""
        with self.lock:
            if self.phase == "fatal":
                raise RequestError(self.fatal, HTTPStatus.SERVICE_UNAVAILABLE)
            if self.phase != "ready" or self.saving is not None:
                raise RequestError("LightWorld is busy. Wait for the current request to finish.", HTTPStatus.CONFLICT)
            operation = {"id": uuid4().hex, "kind": kind, "prompt": None, "name": None, **details}
            self.operation = operation
            self.phase = "busy"
            blend_path = self.blend_path
        # The service reads the viewer's position from the paused player.
        report = None
        try:
            self.pause(True)
            report = self.await_player(lambda report: report.get("status") == "ready" and report.get("paused") is True
                                       and report.get("blend_path") == blend_path, 6)
        except OSError:
            pass
        with self.lock:
            if self.operation is not operation:
                raise RequestError(self.fatal or "The request was interrupted.", HTTPStatus.SERVICE_UNAVAILABLE)
            if report is None:
                self.finish(operation)
                raise RequestError("The player did not pause. Send the request again.", HTTPStatus.SERVICE_UNAVAILABLE)
            self.record("begin", kind=kind, request_id=operation["id"], prompt=operation["prompt"],
                        name=operation["name"], position=report.get("position"), yaw=report.get("yaw"))
        return operation

    def dispatch(self, operation, **command):
        try:
            self.send(request_id=operation["id"], player_pid=self.player.pid, **command)
        except RequestError as error:
            self.failed({"request_id": operation["id"], "message": str(error)})
            raise

    def submit(self, prompt):
        if not isinstance(prompt, str) or not prompt.strip():
            raise RequestError("Enter a design prompt.")
        prompt = prompt.strip()
        if len(prompt) > MAX_PROMPT:
            raise RequestError("Design prompts can contain up to 2,000 characters.")
        settings = self.load_settings()
        if settings is None:
            raise RequestError("Enter your API key, Base URL, and model ID in Model Settings.")
        operation = self.begin("design", prompt=prompt)
        self.dispatch(operation, command="submit", prompt=prompt, model_settings=settings)
        return {"request_id": operation["id"]}

    def open_world(self, name=None, upload=None, label=None):
        if upload is None:
            file = world_filename(name)
            path = self.worlds / file
            if not path.is_file():
                raise RequestError("The selected world file could not be found.", HTTPStatus.NOT_FOUND)
        else:
            file, path = None, upload
        operation = self.begin("open", name=label or file[:-6], file=file, upload=upload)
        self.dispatch(operation, command="open_world", path=str(path))
        return {"request_id": operation["id"]}

    def save_world(self, name, overwrite):
        file = world_filename(name)
        with self.lock:
            if self.phase != "ready" or self.saving is not None:
                raise RequestError("LightWorld is busy. Wait for the current request to finish.", HTTPStatus.CONFLICT)
            if (self.worlds / file).exists() and not overwrite:
                raise RequestError("A world with this name already exists.", HTTPStatus.PRECONDITION_FAILED)
            self.saving = {"id": uuid4().hex, "file": file}
            try:
                self.send(command="save_world", path=str(self.worlds / file), request_id=self.saving["id"])
            except RequestError:
                self.saving = None
                raise
        return {"file": file}

    def list_worlds(self):
        worlds = []
        for path in self.worlds.glob("*.blend"):
            try:
                info = path.stat()
            except OSError:
                continue
            if path.is_file() and not path.name.startswith("."):
                worlds.append({"name": path.name[:-6], "size": info.st_size, "modified": round(info.st_mtime * 1000)})
        worlds.sort(key=lambda item: item["modified"], reverse=True)
        return {"folder": str(self.worlds), "worlds": worlds}

    def close(self):
        with self.lock:
            self.closing = True
            service = self.service
        if service is not None:
            try:
                service.stdin.close()
            except OSError:
                pass
            end_process(service)
        if self.player is not None:
            # The player does not quit when asked to.
            self.player.kill()
            self.player.wait()
        for part in (self.capture, self.display):
            if part is not None:
                part.close()
        for log in self.logs:
            log.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LightWorld"

    def log_message(self, format, *args):
        pass

    @property
    def session(self):
        return self.server.session

    def allowed(self):
        hosts = self.server.allowed_hosts
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        if host is None or host.lower() not in hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or (urlsplit(origin).hostname or "").lower() in hosts

    def reply(self, value, status=HTTPStatus.OK):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def refuse(self, message, status):
        self.close_connection = True
        self.reply({"error": message}, status)

    def body(self, limit=MAX_REQUEST):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise RequestError("The request has no length.", HTTPStatus.LENGTH_REQUIRED) from None
        if not 0 <= length <= limit:
            raise RequestError("The request is too large.", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        return length

    def json_body(self):
        if self.headers.get_content_type() != "application/json":
            raise RequestError("Send the request as JSON.", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            value = json.loads(self.rfile.read(self.body()))
        except ValueError:
            raise RequestError("The request is not valid JSON.") from None
        if not isinstance(value, dict):
            raise RequestError("The request is not a JSON object.")
        return value

    def route(self, method):
        if not self.allowed():
            self.refuse("Open LightWorld through localhost, or start the server with --allow-host.",
                        HTTPStatus.FORBIDDEN)
            return
        path = urlsplit(self.path).path
        try:
            handler = getattr(self, f"{method}_{path[5:].replace('-', '_')}", None) if path.startswith("/api/") else None
            if handler is not None:
                handler()
            elif method == "get" and not path.startswith("/api/"):
                self.static(path)
            else:
                self.refuse("Not found.", HTTPStatus.NOT_FOUND)
        except RequestError as error:
            self.refuse(str(error), error.status)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            traceback.print_exc()
            self.refuse("The request could not be completed. See the server's output for details.",
                        HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_GET(self):
        self.route("get")

    def do_POST(self):
        self.route("post")

    def do_PUT(self):
        self.route("put")

    def static(self, path):
        relative = "index.html" if path == "/" else path.lstrip("/")
        target = (STATIC / relative).resolve()
        if not target.is_relative_to(STATIC) or not target.is_file() or target.suffix not in CONTENT_TYPES:
            self.refuse("Not found.", HTTPStatus.NOT_FOUND)
            return
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", CONTENT_TYPES[target.suffix])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def get_state(self):
        self.reply(self.session.snapshot())

    def get_play(self):
        """The world as a WebSocket: pictures go to the page, its keys and mouse come back."""
        key = self.headers.get("Sec-WebSocket-Key")
        if self.headers.get("Upgrade", "").lower() != "websocket" or not key:
            raise RequestError("Connect to this address with a WebSocket.", HTTPStatus.UPGRADE_REQUIRED)
        accept = base64.b64encode(hashlib.sha1((key + WEBSOCKET_GUID).encode("ascii")).digest()).decode("ascii")
        self.close_connection = True
        self.send_response(HTTPStatus.SWITCHING_PROTOCOLS)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()

        session = self.session
        viewer = object()
        writing = threading.Lock()
        closed = threading.Event()

        def write(opcode, payload=b""):
            with writing:
                self.connection.sendall(websocket_frame(opcode, payload))

        def show():
            serial = 0
            try:
                while not closed.is_set() and not self.server.stopping.is_set():
                    picture, latest = session.capture.after(serial, 10)
                    if latest != serial:
                        serial = latest
                        write(WEBSOCKET_BINARY, picture)
                    else:
                        # A still world sends nothing, so check that the page is there.
                        write(WEBSOCKET_PING)
            except OSError:
                pass
            closed.set()

        threading.Thread(target=show, daemon=True).start()
        try:
            while not closed.is_set():
                opcode, payload = read_websocket(self.rfile)
                if opcode == WEBSOCKET_CLOSE:
                    break
                if opcode == WEBSOCKET_PING:
                    write(WEBSOCKET_PONG, payload)
                elif opcode == WEBSOCKET_TEXT:
                    event = json.loads(payload)
                    if isinstance(event, dict):
                        session.controls.apply(viewer, event)
        except (OSError, ValueError):
            pass
        finally:
            closed.set()
            session.controls.release(viewer)

    def get_events(self):
        try:
            after = int(self.headers.get("Last-Event-ID") or urlsplit(self.path).query.removeprefix("after=") or 0)
        except ValueError:
            after = 0
        listener = self.session.subscribe(after)
        self.close_connection = True
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            while not self.server.stopping.is_set():
                try:
                    entry = listener.get(timeout=15)
                    chunk = f"id: {entry['seq']}\ndata: {json.dumps(entry, ensure_ascii=False)}\n\n"
                except Empty:
                    chunk = ": waiting\n\n"
                self.wfile.write(chunk.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.session.unsubscribe(listener)

    def post_submit(self):
        self.reply(self.session.submit(self.json_body().get("prompt")))

    def post_open(self):
        self.reply(self.session.open_world(name=self.json_body().get("name")))

    def post_upload(self):
        if self.headers.get_content_type() != "application/octet-stream":
            raise RequestError("Send the world file as binary data.", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        length = self.body(MAX_UPLOAD)
        try:
            details = json.loads(unquote(self.headers.get("X-LightWorld-Open", "")))
            label = world_filename(details.get("name"))[:-6]
        except (ValueError, AttributeError):
            raise RequestError("The upload is missing its name.") from None
        session = self.session
        target = session.uploads / f"{uuid4().hex}.blend"
        remaining = length
        with target.open("wb") as output:
            while remaining:
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                output.write(chunk)
                remaining -= len(chunk)
        try:
            if remaining:
                raise RequestError("The upload was interrupted.")
            self.reply(session.open_world(upload=target, label=label))
        except RequestError:
            target.unlink(missing_ok=True)
            raise

    def post_save(self):
        request = self.json_body()
        self.reply(self.session.save_world(request.get("name"), request.get("overwrite") is True))

    def get_worlds(self):
        self.reply(self.session.list_worlds())

    def get_settings(self):
        self.reply(self.session.public_settings())

    def put_settings(self):
        self.reply(self.session.save_settings(self.json_body()))

    def get_download(self):
        session = self.session
        with session.lock:
            if session.blend_path is None:
                raise RequestError("The world is still opening.", HTTPStatus.SERVICE_UNAVAILABLE)
            path = Path(session.blend_path)
            name = session.world_name + ".blend"
            try:
                data = path.read_bytes()
            except OSError:
                raise RequestError("The world file could not be read.", HTTPStatus.NOT_FOUND) from None
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name)}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    # Session files are temporary and belong on a local disk, not a network home folder.
    sessions = Path(tempfile.gettempdir()) / f"lightworld-{os.getuid()}"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "lightworld"
    parser = argparse.ArgumentParser(description="Serve LightWorld in a browser.")
    parser.add_argument("--host", default="127.0.0.1", help="the address to listen on (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8770, help="the port to listen on (default: 8770)")
    parser.add_argument("--allow-host", action="append", default=[],
                        help="an extra host name the page may be opened through")
    parser.add_argument("--worlds", type=Path, default=ROOT / "data" / "worlds",
                        help="the folder for saved worlds (default: data/worlds in the project folder)")
    parser.add_argument("--state", type=Path, default=None,
                        help="the session's working folder (default: a new temporary one)")
    parser.add_argument("--size", default="1280x800", metavar="WIDTHxHEIGHT",
                        help="the size of the world's picture in pixels (default: 1280x800)")
    args = parser.parse_args()
    try:
        size = tuple(int(side) for side in args.size.lower().split("x"))
    except ValueError:
        size = ()
    if len(size) != 2 or not all(320 <= side <= 4096 and side % 2 == 0 for side in size):
        parser.error("Give the size as WIDTHxHEIGHT, with even sides from 320 to 4096 pixels.")

    custom_state = args.state or (Path(os.environ["LIGHTWORLD_STATE_DIR"]) if os.environ.get("LIGHTWORLD_STATE_DIR") else None)
    state = (custom_state or sessions / uuid4().hex).resolve()
    worlds = args.worlds.expanduser().resolve()
    if worlds.is_relative_to(state):
        parser.error("Choose a worlds folder outside the session's working folder.")
    session = Session(state, worlds, config / "model-settings.json", size)

    server = Server((args.host, args.port), Handler)
    server.session = session
    server.stopping = threading.Event()
    hosts = {*LOOPBACK, *(host.lower() for host in args.allow_host)}
    if args.host not in ("", "0.0.0.0", "::"):
        hosts.add(args.host.lower())
    server.allowed_hosts = hosts

    def stop(_signal, _frame):
        server.stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        session.start()
    except OSError as error:
        session.close()
        server.server_close()
        print(f"LightWorld could not start its virtual display: {error}.\n"
              "Run scripts/setup-linux.sh; it checks for Xvfb, ffmpeg and libXtst.", file=sys.stderr)
        return 1
    print(f"LightWorld is running at http://{args.host}:{args.port}", flush=True)
    print(f"Session folder: {state}", flush=True)
    print(f"Saved worlds: {worlds}", flush=True)
    try:
        server.serve_forever()
    finally:
        session.close()
        server.server_close()
        if custom_state is None and session.phase != "fatal":
            shutil.rmtree(state, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
