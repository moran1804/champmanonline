#!/usr/bin/env python3
"""Builds games/Win9x/catalog.json from the unpacked eXoWin9x collection (Windows 95/98 games that
boot Windows 98 in DOSBox-X on a seat).

Run on the NAS as root, next to import-scummvm.py (whose metadata helpers it shares):

    sudo python3 import-win9x.py --existing /tmp/catalog.json [--only "Afterlife (1996)" ...] [--no-boot-check]

For every game with an eXo DOSBox-X config (!win9x/<year>/<game>/Play.conf) it:
  * writes seat-play.conf into the game folder: eXo's config with the paths pointed at the seat
    (Windows' C: drive is a fresh scratch copy of eXo's parent disk every session; the game's own
    disk D: is shared read-only, and each player gets a small differencing disk on top of it, which
    is what their save holds), the window sized to the seat's 1024x768 screen and MIDI music through
    FluidSynth;
  * reads the title, year, genre, developer, description and age rating from eXo's LaunchBox data;
  * copies the front box art to cover.<ext> and the manual PDF to manual.pdf in the game's folder.

Then it boot-checks every game: boots it headless in a throwaway container of the seat image (several
at a time) and looks at the screen after 2 and 3 minutes. A game still on a black screen, sitting on
the bare Windows desktop, or whose DOSBox-X quit is left out. Results are cached by game and config
(_meta/boot-check.json, with a screenshot of each in _meta/boot-shots), so re-runs carry on where
they stopped and only check new or changed games.

Games that eXo runs in 86Box or PCBox instead (no Play.conf) are left out, as are games already in
the site's own catalog. Everything skipped is listed in import-report.txt next to the catalog.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter

ROOT = "/mnt/AppStore/AppData/champman/games/Win9x"
META = os.path.join(ROOT, "_meta")
XO = os.path.join(META, "XOWin9xMetadata")
CONFS = os.path.join(META, "!Win9Xmetadata", "eXo", "eXoWin9x", "!win9x")
EMU = "_emu/emulators"  # eXo's emulators folder (parent disks), relative to ROOT
PLATFORM = "Windows 9x"
OWNER = (3000, 0)  # moran1804:root, like the rest of the games folder
SCREEN = "1024x768"
SOUNDFONT = "/usr/share/soundfonts/FluidR3_GM.sf2"
TEMPLATE = "seat-play.conf"
SEAT_IMAGE = "ghcr.io/moran1804/champmanonline-seat:latest"
BOOT_CACHE = os.path.join(META, "boot-check.json")
BOOT_SHOTS = os.path.join(META, "boot-shots")
DESKTOP_REF = os.path.join(META, "boot-ref-desktop.png")  # eXo's Windows 98 desktop, no game running
BOOT_WORKERS = 8

# Runs inside the seat image: boots each game ([id, folder, dataDir, template]) on its own virtual
# screen, BOOT_WORKERS at a time, and prints one JSON line [id, problem or null] per game.
BOOT_HELPER = r"""
import json, os, re, shutil, socket, struct, subprocess, sys, threading, time, zlib, queue
jobs = json.load(sys.stdin)
WORKERS = int(os.environ["WORKERS"])
CHECKS = [120, 180]
out_lock = threading.Lock()

def read_png(path):
    d = open(path, "rb").read()
    pos, w, h, idat = 8, 0, 0, b""
    while pos < len(d):
        n = struct.unpack(">I", d[pos:pos+4])[0]; tag = d[pos+4:pos+8]; body = d[pos+8:pos+8+n]; pos += 12 + n
        if tag == b"IHDR": w, h = struct.unpack(">II", body[:8])
        elif tag == b"IDAT": idat += body
    raw = zlib.decompress(idat)
    return w, h, [raw[r*(w*3+1)+1:(r+1)*(w*3+1)] for r in range(h)]  # vncshot.py writes filter 0, RGB

REF = read_png("/ref.png")

def grab(port):
    s = socket.create_connection(("127.0.0.1", port), timeout=20)
    def recv(n):
        b = b""
        while len(b) < n:
            c = s.recv(n - len(b))
            if not c: raise EOFError
            b += c
        return b
    s.sendall(recv(12)); n = recv(1)[0]; recv(n); s.sendall(b"\x01"); recv(4); s.sendall(b"\x01")
    w, h = struct.unpack(">HH", recv(4)); recv(16); recv(struct.unpack(">I", recv(4))[0])
    s.sendall(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
    s.sendall(struct.pack(">BxHi", 2, 1, 0))
    s.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, w, h))
    fb = bytearray(w * h * 4)
    while True:
        t = recv(1)[0]
        if t == 0:
            recv(1)
            for _ in range(struct.unpack(">H", recv(2))[0]):
                x, y, rw, rh, enc = struct.unpack(">HHHHi", recv(12))
                if enc == -223: continue
                data = recv(rw * rh * 4)
                for row in range(rh):
                    o = ((y + row) * w + x) * 4
                    fb[o:o + rw * 4] = data[row * rw * 4:(row + 1) * rw * 4]
            break
        elif t == 3: recv(3); recv(struct.unpack(">I", recv(4))[0])
    s.close()
    return w, h, fb

def classify(w, h, fb):
    dark = same = total = 0
    for y in range(0, h, 8):
        refrow = REF[2][y] if y < REF[1] else b""
        for x in range(0, w, 8):
            o = (y * w + x) * 4
            b, g, r = fb[o], fb[o+1], fb[o+2]
            total += 1
            if r + g + b < 40: dark += 1
            if x * 3 + 2 < len(refrow):
                rr, rg, rb = refrow[x*3], refrow[x*3+1], refrow[x*3+2]
                if abs(rr - r) + abs(rg - g) + abs(rb - b) < 40: same += 1
    if dark > total * 0.985: return "black"
    if same > total * 0.85: return "desktop"
    return "game"

def png(path, w, h, fb):
    raw = bytearray()
    for row in range(h):
        raw.append(0)
        line = fb[row * w * 4:(row + 1) * w * 4]
        for i in range(0, len(line), 4): raw += bytes((line[i + 2], line[i + 1], line[i]))
    def chunk(tag, data): return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    open(path, "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + chunk(b"IEND", b""))

def check(slot, gid, folder, data_dir, template):
    work = f"/tmp/bc/{slot}"
    shutil.rmtree(work, ignore_errors=True); os.makedirs(work)
    data = f"/games/{folder}/{data_dir}"
    lines = []
    for line in open(f"{data}/{template}", encoding="utf-8").read().split("\n"):
        m = re.match(r"\{fresh:[^}]+\}", line)
        if m: line = line[m.end():]
        lines.append(line.replace("{workdir}", work).replace("{data}", data).replace("{games}", "/games"))
    open(f"{work}/play.conf", "w").write("\n".join(lines))
    disp = 20 + slot
    for f in (f"/tmp/.X{disp}-lock", f"/tmp/.X11-unix/X{disp}"):
        try: os.remove(f)
        except OSError: pass
    x = subprocess.Popen(["Xvnc", f":{disp}", "-geometry", "1024x768", "-depth", "24", "-SecurityTypes", "None",
                          "-rfbport", str(5900 + disp), "-localhost", "yes"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(2)
    env = dict(os.environ, DISPLAY=f":{disp}", SDL_AUDIODRIVER="dummy", SDL_RENDER_DRIVER="software", HOME=work)
    d = subprocess.Popen(["dosbox-x", "-conf", f"{work}/play.conf", "-nomenu", "-fastlaunch"], cwd=work, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    t0 = time.time(); problem = None; frame = None
    try:
        for t in CHECKS:
            while time.time() - t0 < t and d.poll() is None: time.sleep(1)
            if d.poll() is not None:
                problem = f"DOSBox-X quit after {int(time.time() - t0)} s"; break
            frame = grab(5900 + disp)
            kind = classify(*frame)
            if kind == "game": problem = None; break
            problem = {"black": "still a black screen after %d s", "desktop": "Windows started but the game didn't (bare desktop after %d s)"}[kind] % t
    except Exception as e:
        problem = f"check failed: {e}"
    finally:
        d.kill(); x.kill(); d.wait(); x.wait()
        if frame: png(f"/shots/{gid}.png", *frame)
        shutil.rmtree(work, ignore_errors=True)
    return problem

q = queue.Queue()
for j in jobs: q.put(j)
def worker(slot):
    while True:
        try: j = q.get_nowait()
        except queue.Empty: return
        p = check(slot, *j)
        with out_lock: print(json.dumps([j[0], p]), flush=True)
ts = [threading.Thread(target=worker, args=(i,)) for i in range(WORKERS)]
for t in ts: t.start()
for t in ts: t.join()
"""

_spec = importlib.util.spec_from_file_location("svm", os.path.join(os.path.dirname(os.path.abspath(__file__)), "import-scummvm.py"))
svm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(svm)
norm, slug, genre_of, series_and_themes, copy_if_changed = svm.norm, svm.slug, svm.genre_of, svm.series_and_themes, svm.copy_if_changed
COVER_TYPES = svm.COVER_TYPES

# Settings forced in the seat's copy of each config: [section] → {key: value}.
FORCED = {
    "sdl": {"output": "texture", "fullscreen": "false", "windowresolution": SCREEN, "windowposition": "0,0",
            "autolock": "true"},
    "midi": {"mididevice": "synth", "midiconfig": SOUNDFONT},
}
EXO_PATH = re.compile(r'"?\.\\eXoWin9x\\\d{4}\\[^\\"]+\\([^"]*)"?', re.I)
EMU_PATH = re.compile(r'"?\.\\emulators\\([^" ]*)"?', re.I)


def load_xml():
    """eXo's LaunchBox data (a bare list of <Game> elements), by game folder name."""
    with open(os.path.join(XO, "xml", "all", "1994-1996.9x"), encoding="utf-8-sig") as f:
        root = ET.fromstring("<LaunchBox>" + f.read() + "</LaunchBox>")
    games = {}
    for g in root.iter("Game"):
        parts = (g.findtext("ApplicationPath") or "").split("\\")
        if len(parts) >= 5:
            games.setdefault(parts[4], {c.tag: (c.text or "").strip() for c in g})
    return games


def cover_index():
    best = {}
    for rank, kind in enumerate(COVER_TYPES):
        base = os.path.join(XO, "Images", PLATFORM, kind)
        for dirpath, _, names in os.walk(base):
            depth = dirpath[len(base):].count(os.sep)
            for n in names:
                stem, ext = os.path.splitext(n)
                if ext.lower() not in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                    continue
                m = re.match(r"(.*)-(\d+)$", stem)
                key = norm(m.group(1) if m else stem)
                order = (rank, depth, int(m.group(2)) if m else 0, n)
                if key not in best or order < best[key][0]:
                    best[key] = (order, os.path.join(dirpath, n))
    return {k: v[1] for k, v in best.items()}


# eXoWin9x genre names that the shared genre mapping doesn't know, as the nearest one it does.
GENRE_ALIASES = {"First Person Shooter": "Shooter", "Flight Simulator": "Simulation", "Fighting": "Action",
                 "Paddle & Pong": "Action", "Construction and Management Simulation": "Simulation",
                 "Life Simulation": "Simulation", "Vehicle Simulation": "Simulation", "Beat 'em Up": "Action",
                 "Horror": "Adventure", "Music": "Other", "Sandbox": "Simulation", "Stealth": "Action"}


def genre9x(meta):
    tags = []
    for t in (meta.get("Genre") or "").split(";"):
        t = t.strip()
        top, _, rest = t.partition(" / ")
        tags.append(GENRE_ALIASES.get(top, top) + (" / " + rest if rest else "") if t else "")
    return genre_of({**meta, "Genre": "; ".join(x for x in tags if x)})


def real_case(folder, name):
    """eXo's configs don't match the parent disks' file name case (win95Dx8.vhd vs Win95DX8.vhd)."""
    for n in os.listdir(folder):
        if n.lower() == name.lower():
            return n
    raise FileNotFoundError(os.path.join(folder, name))


def seat_conf(text, data_dir):
    """eXo's Play.conf → the seat's template (see the module docstring). Returns (text, problems)."""
    problems = []
    out, section, forced_done = [], None, set()
    # Split at the [autoexec] header line itself ("[autoexec]" also appears inside comments).
    head, _, auto = re.split(r"(?m)^\s*(\[autoexec\])\s*$", text.replace("\r", ""), maxsplit=1)
    for line in head.split("\n"):
        m = re.match(r"\s*\[([^\]]+)\]", line)
        if m:
            section = m.group(1).strip().lower()
            out.append(line.rstrip())
            if section in FORCED and section not in forced_done:
                forced_done.add(section)
                out += [f"{k} = {v}" for k, v in FORCED[section].items()]
            continue
        key = line.split("=")[0].strip().lower() if "=" in line else None
        if section in FORCED and key in FORCED[section]:
            continue
        out.append(line.rstrip())
    for sec, values in FORCED.items():
        if sec not in forced_done:
            out += [f"[{sec}]", *[f"{k} = {v}" for k, v in values.items()]]

    out.append("[autoexec]")
    for raw in auto.split("\n"):
        line = raw.strip()
        low = line.lower()
        if not line or line.startswith("#"):
            continue
        if low.startswith("vhdmake"):
            parent = line.split()[-2].replace("\\", "/").split("/")[-1]
            folder = os.path.join(ROOT, EMU, "dosbox", "x98", "parent")
            out.append(f'vhdmake -f -l "{{games}}/Win9x/{EMU}/dosbox/x98/parent/{real_case(folder, parent)}" "{{workdir}}/C.vhd"')
            continue
        if low.startswith("imgmount c "):
            out.append('IMGMOUNT c "{workdir}/C.vhd"')
            continue
        if low.startswith("imgmount d ") and ".vhd" in low:
            m = EXO_PATH.search(line)
            if not m:
                problems.append(f"unexpected D: line: {line}")
                continue
            disk = m.group(1).replace("\\", "/")
            if not os.path.isfile(os.path.join(data_dir, disk)):
                problems.append(f"D: disk missing: {disk}")
            # The player's own changes go into a small differencing disk over the shared game disk,
            # created on their first run (after that it comes back from their save).
            out.append(f'{{fresh:D.vhd}}vhdmake -f -l "{{data}}/{disk}" "{{workdir}}/D.vhd"')
            out.append('IMGMOUNT d "{workdir}/D.vhd"')
            continue
        line = EXO_PATH.sub(lambda m: '"{data}/' + m.group(1).replace("\\", "/") + '"', line)
        line = EMU_PATH.sub(lambda m: f'"{{games}}/Win9x/{EMU}/' + m.group(1).replace("\\", "/") + '"', line)
        if ".\\" in line:
            problems.append(f"unconverted path: {line}")
        out.append(line)
    return "\n".join(out) + "\n", problems


def boot_check(catalog, report, image):
    """Leave out games that don't get past booting (see the module docstring)."""
    def key(g):
        with open(os.path.join(ROOT, g["folder"][len("Win9x/"):], g["seat"]["dataDir"], TEMPLATE), "rb") as f:
            return g["id"] + "|" + hashlib.sha256(f.read()).hexdigest()[:16]
    try:
        cache = json.load(open(BOOT_CACHE))
    except (OSError, ValueError):
        cache = {}
    keys = {g["id"]: key(g) for g in catalog}
    todo = [g for g in catalog if keys[g["id"]] not in cache]
    if todo:
        os.makedirs(BOOT_SHOTS, exist_ok=True)
        print(f"boot-checking {len(todo)} games, {BOOT_WORKERS} at a time (about {len(todo) * 3 // BOOT_WORKERS + 1} minutes)", flush=True)
        jobs = [[g["id"], g["folder"], g["seat"]["dataDir"], TEMPLATE] for g in todo]
        # The helper goes in as a file: TrueNAS's docker wrapper (sudo) mangles long arguments.
        helper = os.path.join(META, "boot-helper.py")
        with open(helper, "w") as f:
            f.write(BOOT_HELPER)
        proc = subprocess.Popen(
            ["docker", "run", "--rm", "-i", "--network", "none", "--user", "0", "--entrypoint", "python3",
             "-e", f"WORKERS={BOOT_WORKERS}", "-v", f"{os.path.dirname(ROOT)}:/games:ro", "-v", f"{BOOT_SHOTS}:/shots",
             "-v", f"{DESKTOP_REF}:/ref.png:ro", "-v", f"{helper}:/helper.py:ro", image, "/helper.py"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        proc.stdin.write(json.dumps(jobs))
        proc.stdin.close()
        done = 0

        def save_cache():
            with open(BOOT_CACHE + ".tmp", "w") as f:
                json.dump(cache, f, indent=1)
            os.replace(BOOT_CACHE + ".tmp", BOOT_CACHE)

        for line in proc.stdout:
            try:
                gid, problem = json.loads(line)
            except ValueError:
                continue
            if gid in keys:
                cache[keys[gid]] = problem
                done += 1
                if problem:
                    print(f"  {gid}: {problem}", flush=True)
                if done % 8 == 0:
                    save_cache()
                    print(f"  {done}/{len(todo)} boot-checked", flush=True)
        save_cache()
        if proc.wait() != 0 or done < len(todo):
            sys.exit(f"boot check stopped after {done} of {len(todo)} games; run again to carry on")
    failed = [g for g in catalog if cache.get(keys[g["id"]])]
    report["skipped (didn't get past booting)"] = [f"{g['title']}  ({g['folder']}): {cache[keys[g['id']]]}" for g in failed]
    return [g for g in catalog if not cache.get(keys[g["id"]])]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--existing", required=True, help="the site's own catalog.json (its titles are skipped)")
    ap.add_argument("--only", nargs="*", help="import just these game folders (e.g. for a trial)")
    ap.add_argument("--no-boot-check", action="store_true", help="skip the boot check (and its exclusions)")
    ap.add_argument("--image", default=SEAT_IMAGE)
    args = ap.parse_args()

    site = json.load(open(args.existing))
    existing = {norm(re.sub(r"\s*\([^)]*\)", "", g["title"])): g["title"] for g in site}
    existing.update({norm(g["title"]): g["title"] for g in site})
    try:  # the ScummVM collection too, so a game isn't listed twice
        for g in json.load(open(os.path.join(os.path.dirname(ROOT), "ScummVM", "catalog.json"))):
            existing.setdefault(norm(g["title"]), g["title"] + " (ScummVM)")
    except OSError:
        pass
    xml = load_xml()
    covers = cover_index()
    games = sorted((y, s) for y in os.listdir(ROOT) if re.fullmatch(r"\d{4}", y)
                   for s in os.listdir(os.path.join(ROOT, y)) if os.path.isdir(os.path.join(ROOT, y, s)))
    if args.only:
        games = [(y, s) for y, s in games if s in set(args.only)]
    print(f"{len(games)} game folders, {len(xml)} in the XML", flush=True)

    catalog, used_ids = [], set()
    report = {k: [] for k in ("skipped (already in the library)", "skipped (runs in 86Box/PCBox, not DOSBox-X)",
                              "skipped (config problem)", "no metadata in eXo's XML", "no cover", "adult (18+ gate)")}
    for year, stem in games:
        meta = xml.get(stem, {})
        title = meta.get("Title") or re.sub(r"\s*\([^)]*\)$", "", stem)
        dup = existing.get(norm(title))
        if dup:
            report["skipped (already in the library)"].append(f"{stem}  (= {dup})")
            continue
        conf = os.path.join(CONFS, year, stem, "Play.conf")
        if not os.path.isfile(conf):
            report["skipped (runs in 86Box/PCBox, not DOSBox-X)"].append(stem)
            continue
        dest = os.path.join(ROOT, year, stem)
        data_dir = os.path.join(dest, stem)
        with open(conf, encoding="latin-1") as f:
            try:
                text, problems = seat_conf(f.read(), data_dir)
            except FileNotFoundError as e:
                text, problems = "", [f"missing {e}"]
        if problems:
            report["skipped (config problem)"].append(f"{stem}: {'; '.join(problems)}")
            continue
        tmp = os.path.join(data_dir, "." + TEMPLATE + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.chown(tmp, *OWNER)
        os.replace(tmp, os.path.join(data_dir, TEMPLATE))
        if not meta:
            report["no metadata in eXo's XML"].append(stem)

        rating = meta.get("Rating", "")
        adult = rating.startswith(("A -", "M -", "AO -")) or "Adult" in (meta.get("Series") or "")
        if adult:
            report["adult (18+ gate)"].append(f"{title}  ({rating or 'Theme: Adult'})")
        yr = meta.get("ReleaseYear") or (meta.get("ReleaseDate") or "")[:4] or year
        series, themes = series_and_themes(meta)
        gid = "w9x-" + slug(stem)
        while gid in used_ids:
            gid += "-2"
        used_ids.add(gid)

        cover = covers.get(norm(title)) or covers.get(norm(re.sub(r"\s*\([^)]*\)$", "", stem)))
        for old in os.listdir(dest):
            if re.match(r"cover\.", old) and (not cover or old != "cover" + os.path.splitext(cover)[1].lower()):
                os.remove(os.path.join(dest, old))
        if cover:
            copy_if_changed(cover, os.path.join(dest, "cover" + os.path.splitext(cover)[1].lower()))
        else:
            report["no cover"].append(title)
        manual = meta.get("ManualPath", "").replace("\\", "/")
        has_manual = manual.lower().endswith(".pdf") and os.path.isfile(os.path.join(XO, manual))
        if has_manual:
            copy_if_changed(os.path.join(XO, manual), os.path.join(dest, "manual.pdf"))

        entry = {
            "id": gid,
            "title": title,
            "year": int(yr) if str(yr).isdigit() else 0,
            "platform": "windows",
            "category": "adult" if adult else "win9x",
            "emulator": "wine",
            "enabled": True,
            "folder": f"Win9x/{year}/{stem}",
            "gameSubdir": ".",
            "collection": "win9x",
            "platformLabel": "Windows 95",
            "genre": genre9x(meta),
            "developer": meta.get("Developer") or None,
            "publisher": meta.get("Publisher") or None,
            "aka": meta.get("SortTitle") if norm(meta.get("SortTitle")) not in ("", norm(title)) else None,
            "series": series or None,
            "themes": themes or None,
            "description": meta.get("Notes") or None,
            "note": "Runs on Windows 98, which takes about a minute to start up before the game appears.",
            "mouseLock": True,
            "controls": [["Mouse", "Click the game to take control of the mouse"],
                         ["Esc", "Give the mouse back to your computer"],
                         ["`", "Send Esc to the game (while the mouse is locked)"]],
            "seat": {
                "native": True,
                "exe": "dosbox-x",
                "dataDir": stem,
                "templates": {"play.conf": TEMPLATE},
                "scratch": ["C.vhd"],
                "screen": SCREEN,
                "stopBeforeSave": True,
                "captureMouse": True,
                "env": {"SDL_RENDER_DRIVER": "software", "SDL_MOUSE_RELATIVE_MODE_WARP": "0"},
                "args": ["-conf", "{workdir}/play.conf", "-nomenu", "-fastlaunch"],
            },
        }
        if has_manual:
            entry["manualFile"] = "manual.pdf"
        catalog.append({k: v for k, v in entry.items() if v is not None})

    if not args.no_boot_check:
        catalog = boot_check(catalog, report, args.image)

    catalog.sort(key=lambda g: norm(g["title"]))
    out = os.path.join(ROOT, "catalog.json")
    tmp = os.path.join(ROOT, ".catalog.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=1)
    os.chown(tmp, *OWNER)
    os.replace(tmp, out)

    lines = [f"Imported {len(catalog)} of {len(games)} games.",
             f"Genres: {dict(Counter(g['genre'] for g in catalog).most_common())}",
             f"With manual: {sum('manualFile' in g for g in catalog)}", ""]
    for k, v in report.items():
        lines.append(f"== {k}: {len(v)}")
        lines += [f"  {x}" for x in v]
        lines.append("")
    with open(os.path.join(ROOT, "import-report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chown(os.path.join(ROOT, "import-report.txt"), *OWNER)
    print("\n".join(lines[:3]))
    for k, v in report.items():
        print(f"{k}: {len(v)}")


if __name__ == "__main__":
    sys.exit(main())
