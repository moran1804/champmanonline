#!/usr/bin/env python3
"""Control API for one seat. Only the app container talks to it (port 7000, internal network).

  POST /start   header X-Seat-Game: base64 JSON game config; body: the player's save zip (may be empty)
                → resets the game from its read-only master copy, lays the save over it, starts it
  GET  /save    → zip of every file that differs from the master copy (204 when nothing differs);
                  ?final=1 (end of session) first stops a game whose files are only safe to copy
                  once it has stopped (cfg "stopBeforeSave", e.g. DOSBox-X's disk images)
  POST /stop    → stops the game
  GET  /status  → {"running": bool}

Every request needs "Authorization: Bearer $SEAT_TOKEN".

Games that read raw mouse movement (Windows 98 in DOSBox-X: no absolute pointer driver) get it over a
separate stream: the browser locks the pointer and sends 5-byte records (see input_server) through
websockify :6082 → 127.0.0.1:4716, which are played into the X server as relative motion with XTest.
"""
import ctypes
import base64
import hmac
import io
import json
import os
import re
import shutil
import signal
import subprocess
import socket
import struct
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = os.environ["WINEPREFIX"]
GAMES_ROOT = os.environ.get("GAMES_ROOT", "/games")
TOKEN = os.environ.get("SEAT_TOKEN", "")
MAX_SAVE_BYTES = 200 * 1024 * 1024
CD_LETTERS = ["d", "e", "f", "g"]
LINK_OVER_BYTES = 64 * 1024 * 1024
NATIVE_ROOT = "/home/player/native"
# Native (non-Wine) programs a game config may start.
NATIVE_PROGRAMS = {"scummvm": "/usr/bin/scummvm", "dosbox-x": "/usr/bin/dosbox-x"}
# Starting settings for a native program's work folder, written when the player's save doesn't have
# the file yet. ScummVM: skip the "not yet fully supported" prompt that some games open with (the
# import already leaves out games this build can't run).
NATIVE_DEFAULT_FILES = {"scummvm": {"scummvm.ini": "[scummvm]\nenable_unsupported_game_warning=false\n"}}

lock = threading.Lock()
state = {"proc": None, "workdir": None, "baseline": {}, "scratch": set(), "stop_before_save": False}


def win_to_unix(win_path: str) -> str:
    """C:\\Program Files (x86)\\X → $WINEPREFIX/drive_c/Program Files (x86)/X"""
    drive, _, rest = win_path.partition(":")
    if drive.lower() != "c" or ".." in rest.replace("\\", "/").split("/"):
        raise ValueError("windowsPath must be on C: and must not contain ..")
    return os.path.join(PREFIX, "drive_c", *[p for p in rest.replace("\\", "/").split("/") if p])


def inside(base: str, rel: str) -> str:
    path = os.path.realpath(os.path.join(base, rel))
    if path != base and not path.startswith(base + os.sep):
        raise ValueError(f"path escapes the game folder: {rel}")
    return path


def file_stats(root: str) -> dict:
    out = {}
    for dirpath, _, names in os.walk(root):
        for n in names:
            full = os.path.join(dirpath, n)
            if os.path.islink(full):
                continue  # linked read-only master files are never part of a save
            st = os.stat(full)
            out[os.path.relpath(full, root)] = (st.st_size, int(st.st_mtime))
    return out


def stop_game():
    proc = state["proc"]
    if proc and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    subprocess.run(["wineserver", "-k"], check=False)
    subprocess.run(["wineserver", "-w"], check=False, timeout=30)
    state["proc"] = None


def apply_save(workdir: str, save_zip: bytes):
    if not save_zip:
        return
    with zipfile.ZipFile(io.BytesIO(save_zip)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            dest = inside(workdir, info.filename)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)


def reset_screen(mode: str | None = None):
    # Start every session on the default screen mode (a previous game may have changed it). Set the
    # output's mode, not just the screen size, and restore the physical size (96 DPI): each game
    # mode change rescales the millimetre size with rounding, and once it reaches 0 Wine's next
    # mode change fails (X error RRSetScreenSize BadValue) and the game crashes.
    subprocess.run(["xrandr", "--output", "VNC-0", "--mode", mode or os.environ.get("SEAT_GEOMETRY", "800x600"), "--dpi", "96"],
                   check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_native(cfg: dict, save_zip: bytes):
    """A native Linux program (ScummVM): no Wine prefix, the game data is read straight from the
    read-only games folder, and the work folder holds only what the game writes (config, saves)."""
    program = NATIVE_PROGRAMS.get(cfg["exe"])
    if not program:
        raise ValueError(f"unknown native program {cfg['exe']}")
    data = inside(GAMES_ROOT, os.path.join(cfg["folder"], cfg.get("dataDir", ".")))
    if not os.path.isdir(data):
        raise ValueError("game data not found")
    workdir = os.path.join(NATIVE_ROOT, re.sub(r"[^A-Za-z0-9_-]", "_", cfg.get("id", "game")))
    shutil.rmtree(workdir, ignore_errors=True)
    os.makedirs(workdir)
    state["baseline"] = {}
    state["workdir"] = workdir
    state["stop_before_save"] = bool(cfg.get("stopBeforeSave"))
    apply_save(workdir, save_zip)
    for name, text in NATIVE_DEFAULT_FILES.get(cfg["exe"], {}).items():
        f = os.path.join(workdir, name)
        if not os.path.exists(f):
            with open(f, "w") as out:
                out.write(text)

    def expand(text: str) -> str:
        return text.replace("{workdir}", workdir).replace("{data}", data).replace("{games}", GAMES_ROOT)

    # Config files written fresh for every session from a template in the game folder. A line that
    # starts with {fresh:NAME} is kept only when the save didn't bring back NAME (e.g. create the
    # player's copy of a disk on the first run only).
    for name, rel in (cfg.get("templates") or {}).items():
        lines = []
        with open(inside(data, rel), encoding="utf-8") as fh:
            for line in fh.read().split("\n"):
                m = re.match(r"\{fresh:([^}]+)\}", line)
                if m:
                    if os.path.exists(inside(workdir, m.group(1))):
                        continue
                    line = line[m.end():]
                lines.append(expand(line))
        with open(inside(workdir, name), "w", encoding="utf-8") as out:
            out.write("\n".join(lines))
    # Files the game needs during the session but that never go into a save (templates, scratch disks).
    state["scratch"] = set(cfg.get("templates") or {}) | set(cfg.get("scratch") or [])
    reset_screen(cfg.get("screen"))
    args = [expand(str(a)) for a in cfg.get("args", [])]
    env = {**os.environ, **{str(k): str(v) for k, v in (cfg.get("env") or {}).items()}}
    state["proc"] = subprocess.Popen(
        [program, *args],
        cwd=workdir,
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if cfg.get("captureMouse"):
        # DOSBox-X only reads raw mouse movement once it has captured (grabbed) the mouse, which it
        # does on a click in its window (autolock) once the guest is using the mouse. Click in the
        # middle until it has; with no window manager it then keeps the capture for the session.
        def capture(proc=state["proc"]):
            w, h = (cfg.get("screen") or "800x600").split("x")
            deadline = time.time() + 300
            while proc.poll() is None and time.time() < deadline:
                time.sleep(3)
                if pointer_grabbed():
                    return
                subprocess.run(["xdotool", "mousemove", str(int(w) // 2), str(int(h) // 2), "click", "1"],
                               check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=capture, daemon=True).start()


def start(cfg: dict, save_zip: bytes):
    stop_game()
    if cfg.get("native"):
        return start_native(cfg, save_zip)
    master = inside(GAMES_ROOT, os.path.join(cfg["folder"], cfg["installDir"]))
    if not os.path.isdir(master):
        raise ValueError("master copy not found")
    workdir = win_to_unix(cfg["windowsPath"])

    # Fresh copy of the installed game (copy2 keeps the master's timestamps for change detection).
    # Very large files (e.g. Red Alert's 450 MB MAIN.MIX) are only read by games, so they're linked
    # to the read-only master instead of copied, keeping session start-up fast.
    def copy_or_link(src, dst):
        if os.path.getsize(src) > LINK_OVER_BYTES:
            os.symlink(src, dst)
        else:
            shutil.copy2(src, dst)
    shutil.rmtree(workdir, ignore_errors=True)
    shutil.copytree(master, workdir, copy_function=copy_or_link)
    state["baseline"] = file_stats(workdir)
    state["workdir"] = workdir

    apply_save(workdir, save_zip)

    # The game's CDs: each drive letter points at an unpacked disc (its .windows-label gives the
    # volume name). "discDir" is the single-disc shorthand for D:.
    discs = list(cfg.get("discs", []))
    if cfg.get("discDir"):
        discs.insert(0, {"dir": cfg["discDir"], "letter": "d"})
    dosdevices = os.path.join(PREFIX, "dosdevices")
    for letter in CD_LETTERS:
        link = os.path.join(dosdevices, letter + ":")
        if os.path.lexists(link):
            os.remove(link)
    for disc in discs:
        letter = disc["letter"].lower().rstrip(":")
        if letter not in CD_LETTERS:
            raise ValueError(f"disc drive must be one of {CD_LETTERS}")
        os.symlink(inside(GAMES_ROOT, os.path.join(cfg["folder"], disc["dir"])), os.path.join(dosdevices, letter + ":"))

    # Some games refuse to run unless Windows reports an older version (e.g. Red Alert: win95).
    if cfg.get("windowsVersion"):
        subprocess.run(["wine", "reg", "add", "HKCU\\Software\\Wine\\AppDefaults\\" + os.path.basename(cfg["exe"]),
                        "/v", "Version", "/d", cfg["windowsVersion"], "/f"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Per-game DLL load order, e.g. {"ddraw": "native,builtin"} to use a game-supplied cnc-ddraw.
    for dll, order in (cfg.get("dllOverrides") or {}).items():
        subprocess.run(["wine", "reg", "add", "HKCU\\Software\\Wine\\AppDefaults\\" + os.path.basename(cfg["exe"]) + "\\DllOverrides",
                        "/v", dll, "/d", order, "/f"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    reset_screen()

    # Registry keys the installer wrote (into the 32-bit view, as the 32-bit installer did).
    if cfg.get("registry"):
        # Wine's regedit only reads UTF-16 .reg files (a UTF-8 one is silently ignored), so convert.
        reg = inside(GAMES_ROOT, os.path.join(cfg["folder"], cfg["registry"]))
        raw = open(reg, "rb").read()
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        tmp = "/tmp/seat-import.reg"
        with open(tmp, "w", encoding="utf-16") as f:  # writes a BOM
            f.write(text.replace("\r\n", "\n").replace("\n", "\r\n"))
        subprocess.run(["wine", "C:\\windows\\syswow64\\regedit.exe", "/S", "Z:" + tmp.replace("/", "\\")], check=False)
        subprocess.run(["wineserver", "-w"], check=False, timeout=60)

    # Per-game environment, e.g. Seven Kingdoms' SKCONFIG pointing its saves into the game folder.
    env = {**os.environ, **{str(k): str(v) for k, v in (cfg.get("env") or {}).items()}}
    state["proc"] = subprocess.Popen(
        ["wine", cfg["exe"], *cfg.get("args", [])],
        cwd=workdir,
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def build_save(final: bool = False) -> bytes | None:
    workdir = state["workdir"]
    if final and state["stop_before_save"]:
        stop_game()
    if not workdir or not os.path.isdir(workdir):
        return None
    # Don't zip a file the game is halfway through writing: wait (up to 10 s) for writes to settle.
    for _ in range(10):
        now = time.time()
        changed = [
            rel
            for rel, st in file_stats(workdir).items()
            if state["baseline"].get(rel) != st and rel not in state["scratch"]
        ]
        if all(now - os.stat(os.path.join(workdir, r)).st_mtime > 2 for r in changed):
            break
        time.sleep(1)
    if not changed:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for rel in sorted(changed):
            z.write(os.path.join(workdir, rel), rel.replace(os.sep, "/"))
    return buf.getvalue()


def pointer_grabbed() -> bool:
    """Whether a program on the seat's screen holds the pointer (DOSBox-X does while it's captured)."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
    except OSError:
        return True
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XGrabPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    x11.XUngrabPointer.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    dpy = x11.XOpenDisplay(os.environ.get("DISPLAY", ":1").encode())
    if not dpy:
        return True
    try:
        # GrabModeAsync = 1; AlreadyGrabbed = 1 (GrabSuccess = 0).
        if x11.XGrabPointer(dpy, x11.XDefaultRootWindow(dpy), 0, 0, 1, 1, 0, 0, 0) == 0:
            x11.XUngrabPointer(dpy, 0)
            return False
        return True
    finally:
        x11.XCloseDisplay(dpy)


def input_server():
    """Raw mouse input for games that read relative movement. Records of 5 bytes:
    b"m" + int16 dx + int16 dy (move), b"b" + int16 button + int16 pressed (1/0). Wheel = buttons 4/5."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xtst = ctypes.CDLL("libXtst.so.6")
    except OSError:
        return
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XFlush.argtypes = [ctypes.c_void_p]
    xtst.XTestFakeRelativeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    dpy = None
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 4716))
    srv.listen(4)
    while True:
        conn, _ = srv.accept()
        held = set()
        try:
            if dpy is None:
                dpy = x11.XOpenDisplay(os.environ.get("DISPLAY", ":1").encode())
            buf = b""
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= 5:
                    kind, a, b = struct.unpack("<chh", buf[:5])
                    buf = buf[5:]
                    if kind == b"m":
                        xtst.XTestFakeRelativeMotionEvent(dpy, a, b, 0)
                    elif kind == b"b" and 1 <= a <= 7:
                        xtst.XTestFakeButtonEvent(dpy, a, 1 if b else 0, 0)
                        (held.add if b else held.discard)(a)
                x11.XFlush(dpy)
        except OSError:
            pass
        finally:
            conn.close()
            if dpy:
                for btn in held:  # don't leave a button stuck down when the browser goes away
                    xtst.XTestFakeButtonEvent(dpy, btn, 0, 0)
                x11.XFlush(dpy)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _auth(self) -> bool:
        got = self.headers.get("Authorization", "")
        if TOKEN and hmac.compare_digest(got, f"Bearer {TOKEN}"):
            return True
        self._json(401, {"error": "unauthorised"})
        return False

    def _json(self, code: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._auth():
            return
        with lock:
            if self.path == "/status":
                proc = state["proc"]
                return self._json(200, {"running": bool(proc and proc.poll() is None)})
            if self.path.split("?")[0] == "/save":
                data = build_save(final="final=1" in self.path)
                if data is None:
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth():
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_SAVE_BYTES:
            return self._json(413, {"error": "save too large"})
        body = self.rfile.read(length) if length else b""
        with lock:
            try:
                if self.path == "/start":
                    cfg = json.loads(base64.b64decode(self.headers["X-Seat-Game"]))
                    start(cfg, body)
                    return self._json(200, {"ok": True})
                if self.path == "/stop":
                    stop_game()
                    return self._json(200, {"ok": True})
            except Exception as e:  # report, don't crash the agent
                return self._json(500, {"error": str(e)})
        self._json(404, {"error": "not found"})


if __name__ == "__main__":
    threading.Thread(target=input_server, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 7000), Handler).serve_forever()
