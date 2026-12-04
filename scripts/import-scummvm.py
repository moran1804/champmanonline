#!/usr/bin/env python3
"""Builds games/ScummVM/catalog.json from the unpacked eXoScummVM collection.

Run on the NAS as root (it reads the unpacked games and writes covers, manuals and the catalog
next to them):

    sudo python3 import-scummvm.py --existing /tmp/catalog.json

For every game folder it:
  * lists the versions the way eXo's own launcher (util/launch_svm.bat) does, using eXo's index
    (util/scummvm.txt) for each version's ScummVM engine and game id, and skipping "Other Languages";
  * checks each version with the seat image's own `scummvm --detect` (in a throwaway container)
    and picks the best detected one: English, then DOS/Windows CD, DOS, Windows, Mac, Amiga...;
  * reads the title, year, genre, developer, description and age rating from eXo's LaunchBox XML
    (M and Adult ratings go behind the site's 18+ gate);
  * copies the front box art to cover.<ext> and the manual PDF to manual.pdf in the game's folder.

Games already in the site's own catalog (--existing) are skipped. Everything skipped or unusual is
listed in import-report.txt next to the catalog. Safe to re-run: covers and manuals are only copied
when missing or changed, and the catalog is replaced in one go.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter

ROOT = "/mnt/AppStore/AppData/champman/games/ScummVM"
META = os.path.join(ROOT, "_meta")
XO = os.path.join(META, "XOScummVMMetadata")
UTIL_ZIP = os.path.join(META, "leftover", "eXo", "util", "utilSVM.zip")
SEAT_IMAGE = "ghcr.io/moran1804/champmanonline-seat:latest"
OWNER = (3000, 0)  # moran1804:root, like the rest of the games folder
COVER_TYPES = ["Box - Front", "Box - Front - Reconstructed", "Fanart - Box - Front", "Screenshot - Game Title", "Screenshot - Gameplay"]
SKIP_NAMES = {"note.txt", "menu.txt"}
# ScummVM's --platform codes; eXo's platform.txt sometimes names others ("spectrum", "bbc").
SCUMMVM_PLATFORMS = {"2gs", "apple2gs", "apple2", "3do", "acorn", "amiga", "atari8", "atari", "c64", "pc", "pc98",
                     "wii", "coco", "coco3", "fmtowns", "linux", "macintosh", "mac", "nes", "segacd", "windows", "win",
                     "playstation", "playstation2", "xbox", "cdi", "ios", "android", "os2", "beos", "ppc", "megadrive",
                     "saturn", "pippin", "zx", "ti994", "spectrum"}
PLATFORM_ALIASES = {"spectrum": "zx", "bbc": "acorn"}
# eXo option-file arguments that are safe to pass on (its sound-driver choices point at Windows paths).
SAFE_ARG = re.compile(r"^--(music-volume|speech-volume|sfx-volume|render-mode)=\S+$|^--subtitles$")
# Games that pass the trial launch but don't work on a seat (checked by hand): Infocom's graphical
# Z-machine version 6 games hang on ScummVM's splash screen or crash a few seconds in.
KNOWN_BROKEN = {"glk:questforexcalibur": "hangs on the splash screen or crashes (Infocom V6)",
                "glk:zork0": "hangs on the splash screen or crashes (Infocom V6)",
                "glk:journey": "Infocom V6, untested", "glk:shogun": "Infocom V6, untested"}
# Library games whose title is spelled differently in eXo's XML.
ALSO_IN_LIBRARY = {"Leisure Suit Larry 5 - Passionate Patty Does a Little Undercover Work (Multi-Platform)":
                   "Leisure Suit Larry 5: Passionate Patti Does a Little Undercover Work"}
PLATFORM_WORDS = re.compile(r"\b(dos|windows|win|mac|macintosh|amiga|apple ii|c64|bbc|spectrum|cpc|atari|fm-towns|"
                            r"pc-98|ps1|3do|amstrad|msx|nes|cd-i|dvd)\b", re.I)
IF_WORDS = re.compile(r"\b(if|zcode|z-code|hugo|glulx|tads\d?|adrift|inform|release \d+)\b", re.I)

LANGUAGES = ["german", "french", "spanish", "italian", "russian", "hebrew", "polish", "korean", "chinese", "japanese",
             "swedish", "dutch", "portuguese", "czech", "hungarian", "danish", "norwegian", "finnish", "greek", "catalan",
             "brazilian", "taiwan", "deutsch", "francais", "español", "espanol"]
# The best matching positive score counts (so "DOS CD" beats "DOS"); every penalty is added.
PLATFORM_SCORES = [("pc-98", -10), ("pc98", -10), ("demo", -15), ("hercules", -4), ("cga", -4), ("ega", -2),
                   ("tandy", -3), ("spectrum", -2), ("c64", -2), ("cpc", -2), ("atari", -1), ("apple ii", -2),
                   ("fm-towns", 1), ("fm towns", 1), ("amiga", 3), ("macintosh", 4), ("dos", 8), ("windows", 9),
                   ("cd windows", 11), ("windows cd", 11), ("cd dos", 12), ("dos cd", 12)]

DETECT_HELPER = r"""
import json, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
paths = json.load(sys.stdin)
def detect(p):
    try:
        r = subprocess.run(["scummvm", "--config=/tmp/detect.ini", "--detect", "--path=" + p],
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        sys.stderr.write("detection timed out: " + p + "\n")
        return p, []
    ids, seen = [], False
    for line in r.stdout.splitlines():
        if line.startswith("-----"):
            seen = True
        elif seen and line.strip():
            ids.append({"id": line.split()[0], "desc": line[31:89].strip()})
    return p, ids
with ThreadPoolExecutor(6) as pool:
    print(json.dumps(dict(pool.map(detect, paths))))
"""


# Starts each game on a virtual display for 30 seconds (some crash a few seconds in): a game this ScummVM build can't run (e.g. an unstable
# engine left out of the release build) logs "failed to instantiate engine" or quits straight away.
LAUNCH_HELPER = r"""
import json, os, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
jobs = json.load(sys.stdin)
BAD = ("failed to instantiate engine", "Error running game", "Could not find any engine", "Unrecognized game target",
       "3D software renderer is not supported")
def check(job):
    gid, args = job
    work = tempfile.mkdtemp()
    with open(os.path.join(work, "scummvm.ini"), "w") as f:
        f.write("[scummvm]\nenable_unsupported_game_warning=false\n")
    args = [a.replace("{workdir}", work) for a in args]
    try:
        r = subprocess.run(["scummvm", *args], capture_output=True, text=True, timeout=30)
        out, quit = r.stdout + r.stderr, True
    except subprocess.TimeoutExpired as e:
        out, quit = ((e.stdout or b"") + (e.stderr or b"")).decode("utf-8", "replace"), False
    bad = next((l.strip() for l in out.splitlines() if any(b in l for b in BAD)), None)
    if bad or quit:
        return gid, (bad or "quit straight away: " + " | ".join(out.strip().splitlines()[-2:]))[:300]
    return gid, None
# One JSON line per game as it finishes, so a run that's cut short keeps what it has done.
with ThreadPoolExecutor(6) as pool:
    for gid, problem in pool.map(check, jobs):
        print(json.dumps([gid, problem]), flush=True)
"""


def norm(s):
    s = re.sub(r"[^a-z0-9]", "", (s or "").lower().replace("&", "and"))
    return s[3:] if s.startswith("the") else s


def slug(s):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s.lower())).strip("-")[:70].rstrip("-")


def paren(label):
    m = re.findall(r"\(([^()]*)\)", label)
    return m[-1] if m else None


def read_text(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace").replace("\r", "")
    except OSError:
        return ""


def load_index():
    """eXo's util/scummvm.txt: "<name>;<engine[:gameid]>;<exe>" for every game and version folder."""
    with zipfile.ZipFile(UTIL_ZIP) as z:
        text = z.read("scummvm.txt").decode("utf-8", "replace")
    index = {}
    for line in text.splitlines():
        parts = line.strip().split(";")
        if len(parts) >= 2 and parts[0] not in index:
            index[parts[0]] = parts[1]
    return index


def load_xml():
    games = {}
    for name in ("ScummVM.xml", "ScummVM SVN.xml"):
        for g in ET.parse(os.path.join(XO, "xml", "all", name)).getroot().iter("Game"):
            folder = (g.findtext("RootFolder") or "").replace("\\", "/").rstrip("/").split("/")[-1]
            if folder:
                games.setdefault(folder, {c.tag: (c.text or "").strip() for c in g})
    return games


def cover_index():
    """norm(title) -> best image file, per LaunchBox platform."""
    out = {}
    for plat in ("ScummVM", "ScummVM SVN"):
        best = {}
        for rank, kind in enumerate(COVER_TYPES):
            base = os.path.join(XO, "Images", plat, kind)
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
        out[plat] = {k: v[1] for k, v in best.items()}
    return out


def versions(stem, index):
    """The launchable version folders of one game, as eXo's launcher offers them: (path, exo id)."""
    top = os.path.join(ROOT, stem)
    inner = os.path.join(top, stem)
    if not os.path.isdir(inner):
        inner = top
    base_id = index.get(stem)

    def kids(d):
        return sorted(n for n in os.listdir(d) if n not in SKIP_NAMES and os.path.isdir(os.path.join(d, n)))

    def walk(d, inherited, first_level):
        ks = kids(d)
        if not ks:
            return [(d, inherited)]
        if len(ks) == 1 and first_level:
            k = os.path.join(d, ks[0])
            if os.path.exists(os.path.join(k, "menu.txt")):
                return walk(k, index.get(ks[0]) or inherited, False)
            return [(k, inherited or index.get(ks[0]))]
        out = []
        for n in ks:
            if n == "Other Languages":
                continue
            k = os.path.join(d, n)
            gid = index.get(n) or inherited
            if os.path.exists(os.path.join(k, "menu.txt")):
                sub = kids(k)
                if len(sub) == 1:
                    out.append((os.path.join(k, sub[0]), index.get(sub[0]) or gid))
                else:
                    out += walk(k, gid, False)
            else:
                out.append((k, gid))
        return out

    return walk(inner, base_id, True)


def score(rel):
    lab = rel.lower()
    hits = [pts for word, pts in PLATFORM_SCORES if word in lab]
    s = max([p for p in hits if p > 0], default=0) + sum(p for p in hits if p < 0)
    if any(w in lab for w in LANGUAGES):
        s -= 20
    if "english" in lab:
        s += 3
    if "talkie" in lab or "speech" in lab:
        s += 4
    if "enhanced" in lab or "restored" in lab:
        s += 1
    return s


KIDS_PUBLISHERS = ("humongous", "living books", "broderbund kids", "7th level kids")


def genre_of(meta):
    """One of the site's genres (shared with its own games' categories; see Library.tsx)."""
    tags = [t.strip() for t in (meta.get("Genre") or "").split(";") if t.strip()]
    tops = [t.split(" / ")[0] for t in tags]
    publisher = (meta.get("Publisher") or "").lower()
    if any(t in ("Education", "Creativity") or t == "Adventure / Interactive Book" for t in tags) or \
            any(k in publisher for k in KIDS_PUBLISHERS):
        return "Kids & educational"
    first, top = (tags[0], tops[0]) if tags else ("", "")
    if first == "Adventure / Interactive Fiction":
        return "Interactive fiction"
    if first == "Adventure / First Person":
        return "First-person adventure"
    if top == "Adventure":
        return "Point & click adventure"
    if top == "Role-Playing":
        return "Role-playing"
    if top in ("Strategy", "Simulation"):
        return "Strategy & simulation"
    if top == "Shooter":
        return "Shooters"
    if top in ("Action", "Pinball"):
        return "Action & platform"
    if top in ("Puzzle", "Cards & Tiles", "Board Game", "Hidden Object", "Quiz"):
        return "Puzzle & board games"
    if top in ("Sports", "Racing & Driving"):
        return "Sports & racing"
    return "Other"


def series_and_themes(meta):
    """eXo's Series field mixes series ("King's Quest series") with "Theme: Horror" tags."""
    series, themes = [], []
    for x in (meta.get("Series") or "").split(";"):
        x = x.strip()
        if x.lower().startswith("theme:"):
            t = x[6:].strip()
            if t and t != "Adult":
                themes.append(t)
        elif x and not x.startswith("Education:"):
            series.append(re.sub(r"\s+(series|games|licensees|universe)$", "", x))
    return series, themes


def platform_label(stem, rel):
    """The most specific platform name in the version's folder names, e.g. "CD DOS" or "Macintosh"."""
    for comp in reversed(rel.split(os.sep)):
        for text in [*reversed(re.findall(r"\(([^()]*)\)", comp)), comp]:
            if PLATFORM_WORDS.search(text):
                return text
    outer = paren(stem) or ""
    if outer == "IF" or IF_WORDS.search(rel):
        return "Interactive fiction"
    return "ScummVM" if outer in ("", "Multi-Platform") else outer


def option(path, name):
    """eXo's per-version option files (platform.txt, video.txt...): the text before the first ':'."""
    t = read_text(os.path.join(path, name)).strip()
    return t.split(":")[0].strip() if t else ""


def note_text(paths):
    parts = []
    for p in paths:
        t = re.sub(r"\s+", " ", read_text(os.path.join(p, "note.txt"))).strip()
        t = re.sub(r"^Note:\s*", "", t)
        if t and t not in parts:
            parts.append(t)
    return " ".join(parts) or None


def copy_if_changed(src, dst):
    try:
        if os.path.getsize(src) == os.path.getsize(dst):
            return False
    except OSError:
        pass
    shutil.copyfile(src, dst)
    os.chown(dst, *OWNER)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--existing", required=True, help="the site's own catalog.json (its titles are skipped)")
    ap.add_argument("--image", default=SEAT_IMAGE)
    args = ap.parse_args()

    existing = {norm(re.sub(r"\s*\([^)]*\)", "", g["title"])): g["title"] for g in json.load(open(args.existing))}
    existing.update({norm(g["title"]): g["title"] for g in json.load(open(args.existing))})
    index = load_index()
    xml = load_xml()
    covers = cover_index()
    stems = sorted(n for n in os.listdir(ROOT) if not n.startswith(("_", ".")) and os.path.isdir(os.path.join(ROOT, n)))
    print(f"{len(stems)} game folders, {len(xml)} in the XML, {len(index)} index entries", flush=True)

    plan = {stem: versions(stem, index) for stem in stems}
    paths = sorted({p for vs in plan.values() for p, _ in vs})
    print(f"detecting {len(paths)} version folders", flush=True)
    to_container = ["/svm" + p[len(ROOT):] for p in paths]
    r = subprocess.run(
        ["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "python3",
         "-e", "SDL_VIDEODRIVER=dummy", "-e", "SDL_AUDIODRIVER=dummy", "-e", "HOME=/tmp",
         "-v", f"{ROOT}:/svm:ro", args.image, "-c", DETECT_HELPER],
        input=json.dumps(to_container), capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("detection failed: " + r.stderr[-2000:])
    for line in r.stderr.splitlines():
        if line.startswith("detection timed out"):
            print("  " + line, flush=True)
    detected = {ROOT + p[len("/svm"):]: ids for p, ids in json.loads(r.stdout).items()}

    catalog, report, used_ids = [], {"skipped (already in the library)": [], "skipped (ScummVM didn't recognize it)": [],
                                     "no metadata in eXo's XML": [], "no cover": [], "adult (18+ gate)": []}, set()
    for stem in stems:
        meta = xml.get(stem, {})
        title = meta.get("Title") or re.sub(r"\s*\([^)]*\)$", "", stem)
        dup = ALSO_IN_LIBRARY.get(stem) or existing.get(norm(title)) or existing.get(norm(re.sub(r"\s*\([^)]*\)$", "", stem)))
        if dup:
            report["skipped (already in the library)"].append(f"{stem}  (= {dup})")
            continue
        best = None
        for path, exo_id in plan[stem]:
            ids = detected.get(path) or []
            if not ids:
                continue
            want = exo_id or ""
            match = next((d for d in ids if d["id"] == want), None) or \
                next((d for d in ids if want and d["id"].split(":")[0] == want.split(":")[0]), None) or ids[0]
            rel = os.path.relpath(path, os.path.join(ROOT, stem))
            cand = (score(rel) + (2 if match["id"] == want else 0), -len(rel), path, match, rel)
            if best is None or cand[:2] > best[:2]:
                best = cand
        if best is None:
            report["skipped (ScummVM didn't recognize it)"].append(f"{stem}  (eXo id: {plan[stem][0][1] if plan[stem] else '?'})")
            continue
        _, _, path, match, rel = best
        if not meta:
            report["no metadata in eXo's XML"].append(stem)

        flags = ["--opl-driver=nuked", "--output-rate=44100"]
        plat = (option(path, "platform.txt") or option(os.path.dirname(path), "platform.txt")).lower()
        plat = PLATFORM_ALIASES.get(plat, plat)
        if plat in SCUMMVM_PLATFORMS:
            flags.append(f"--platform={plat}")
        extra = " ".join(option(path, n) for n in ("video.txt", "subtitle.txt"))
        extra += " " + (option(path, "audio.txt") or option(path, "sb_audio.txt"))
        flags += [a for a in extra.split() if SAFE_ARG.match(a)]
        if match["id"].startswith("wintermute:"):
            flags.append("--renderer=opengl")  # its 3D games refuse ScummVM's default (software) renderer

        rating = meta.get("Rating", "")
        adult = rating.startswith(("A -", "M -"))
        if adult:
            report["adult (18+ gate)"].append(f"{title}  ({rating})")
        year = meta.get("ReleaseYear") or (meta.get("ReleaseDate") or "")[:4]
        genre = genre_of(meta)
        series, themes = series_and_themes(meta)
        label = platform_label(stem, rel)
        gid = "svm-" + slug(stem)
        while gid in used_ids:
            gid += "-2"
        used_ids.add(gid)

        dest = os.path.join(ROOT, stem)
        cover = covers.get(meta.get("Platform") or "ScummVM", {}).get(norm(title)) or \
            covers["ScummVM"].get(norm(title)) or covers["ScummVM SVN"].get(norm(title))
        for old in os.listdir(dest):
            if re.match(r"cover\.", old) and (not cover or old != "cover" + os.path.splitext(cover)[1].lower()):
                os.remove(os.path.join(dest, old))
        if cover:
            copy_if_changed(cover, os.path.join(dest, "cover" + os.path.splitext(cover)[1].lower()))
        else:
            report["no cover"].append(title)
        manual = meta.get("ManualPath", "").replace("\\", "/")
        has_manual = False
        if manual.lower().endswith(".pdf") and os.path.isfile(os.path.join(XO, manual)):
            copy_if_changed(os.path.join(XO, manual), os.path.join(dest, "manual.pdf"))
            has_manual = True

        text_game = genre == "Interactive fiction" or match["id"].startswith(("glk:", "adrift:", "comprehend:"))
        controls = ([["Type", "Your commands, e.g. LOOK, GO NORTH, TAKE LAMP"], ["Enter", "Send the command"]]
                    if text_game else
                    [["Left-click", "Walk, look or use (depends on the game)"], ["Right-click", "Cycle actions or look (many games)"],
                     ["F5", "The game's own menu (in many games)"], ["Esc", "Skip a cut-scene"]])
        controls.append(["Ctrl + F5", "ScummVM menu: save, load, options and quit"])
        note = note_text([os.path.join(ROOT, stem, stem), *[os.path.join(ROOT, stem, *rel.split(os.sep)[:i]) for i in range(1, rel.count(os.sep) + 2)]])
        version = f"Version: {match['desc']}." if match.get("desc") else None

        entry = {
            "id": gid,
            "title": title,
            "year": int(year) if year.isdigit() else 0,
            "platform": "dos" if "dos" in label.lower() else "windows",
            "category": "adult" if adult else "scummvm",
            "emulator": "wine",
            "enabled": True,
            "folder": f"ScummVM/{stem}",
            "gameSubdir": ".",
            "collection": "scummvm",
            "platformLabel": label,
            "genre": genre,
            "developer": meta.get("Developer") or None,
            "publisher": meta.get("Publisher") or None,
            "aka": meta.get("SortTitle") if norm(meta.get("SortTitle")) not in ("", norm(title)) else None,
            "series": series or None,
            "themes": themes or None,
            "description": meta.get("Notes") or None,
            "note": " ".join(x for x in (version, note) if x) or None,
            "controls": controls,
            "seat": {
                "native": True,
                "exe": "scummvm",
                "dataDir": rel,
                "args": ["--config={workdir}/scummvm.ini", "--savepath={workdir}", "--path={data}", "--fullscreen",
                         *flags, match["id"]],
            },
        }
        if has_manual:
            entry["manualFile"] = "manual.pdf"
        catalog.append({k: v for k, v in entry.items() if v is not None})

    # Trial launches (cached by id and arguments, so re-runs only check new or changed games).
    cache_file = os.path.join(META, "launch-check.json")
    try:
        cache = json.load(open(cache_file))
    except (OSError, ValueError):
        cache = {}
    key = lambda g: g["id"] + "|" + json.dumps(g["seat"]["args"])
    todo = [g for g in catalog if key(g) not in cache]
    if todo:
        print(f"trial-launching {len(todo)} games", flush=True)
        jobs = [[g["id"], [a.replace("{data}", f"/svm/{g['folder'][len('ScummVM/'):]}/{g['seat']['dataDir']}") for a in g["seat"]["args"]]]
                for g in todo]
        proc = subprocess.Popen(
            ["docker", "run", "--rm", "-i", "--network", "none", "--entrypoint", "sh",
             "-e", "SDL_AUDIODRIVER=dummy", "-e", "HOME=/tmp", "-e", "DISPLAY=:9",
             "-v", f"{ROOT}:/svm:ro", args.image, "-c",
             "Xvnc :9 -geometry 800x600 -depth 24 -SecurityTypes None >/dev/null 2>&1 & sleep 3; exec python3 -c \"$0\"",
             LAUNCH_HELPER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        proc.stdin.write(json.dumps(jobs))
        proc.stdin.close()
        by_id = {g["id"]: g for g in todo}
        done = 0

        def save_cache():
            with open(cache_file + ".tmp", "w") as f:
                json.dump(cache, f, indent=1)
            os.replace(cache_file + ".tmp", cache_file)

        for line in proc.stdout:
            try:
                gid, problem = json.loads(line)
            except ValueError:
                continue
            if gid in by_id:
                cache[key(by_id[gid])] = problem
                done += 1
                if done % 10 == 0:
                    save_cache()
                    print(f"  {done}/{len(todo)} trial-launched", flush=True)
        save_cache()
        if proc.wait() != 0 or done < len(todo):
            sys.exit(f"trial launches stopped after {done} of {len(todo)} games; run again to carry on")
    report["skipped (doesn't start in this ScummVM build)"] = [
        f"{g['title']}  ({g['folder']}): {cache[key(g)]}" for g in catalog if cache.get(key(g))]
    catalog = [g for g in catalog if not cache.get(key(g))]
    report["skipped (known not to work on a seat)"] = [
        f"{g['title']}  ({g['folder']}): {KNOWN_BROKEN[g['seat']['args'][-1]]}" for g in catalog if g["seat"]["args"][-1] in KNOWN_BROKEN]
    catalog = [g for g in catalog if g["seat"]["args"][-1] not in KNOWN_BROKEN]

    catalog.sort(key=lambda g: norm(g["title"]))
    tmp = os.path.join(ROOT, ".catalog.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=1)
    os.chown(tmp, *OWNER)
    os.replace(tmp, os.path.join(ROOT, "catalog.json"))

    lines = [f"Imported {len(catalog)} of {len(stems)} games.",
             f"Genres: {dict(Counter(g['genre'] for g in catalog).most_common())}",
             f"Platforms: {dict(Counter(g['platformLabel'] for g in catalog).most_common())}",
             f"Engines: {dict(Counter(g['seat']['args'][-1].split(':')[0] for g in catalog).most_common())}",
             f"With manual: {sum('manualFile' in g for g in catalog)}", ""]
    for k, v in report.items():
        lines.append(f"== {k}: {len(v)}")
        lines += [f"  {x}" for x in v]
        lines.append("")
    with open(os.path.join(ROOT, "import-report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chown(os.path.join(ROOT, "import-report.txt"), *OWNER)
    print("\n".join(lines[:6]))
    for k, v in report.items():
        print(f"{k}: {len(v)}")


if __name__ == "__main__":
    sys.exit(main())
