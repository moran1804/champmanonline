#!/usr/bin/env python3
"""Builds games/Win9x/catalog.json from the unpacked eXoWin9x collection (Windows 95/98 games that
boot Windows 98 in DOSBox-X on a seat).

Run on the NAS as root, next to import-scummvm.py (whose metadata helpers it shares):

    sudo python3 import-win9x.py --existing /tmp/catalog.json [--only "Afterlife (1996)" ...]

For every game with an eXo DOSBox-X config (!win9x/<year>/<game>/Play.conf) it:
  * writes seat-play.conf into the game folder: eXo's config with the paths pointed at the seat
    (Windows' C: drive is a fresh scratch copy of eXo's parent disk every session; the game's own
    disk D: is shared read-only, and each player gets a small differencing disk on top of it, which
    is what their save holds), the window sized to the seat's 1024x768 screen and MIDI music through
    FluidSynth;
  * reads the title, year, genre, developer, description and age rating from eXo's LaunchBox data;
  * copies the front box art to cover.<ext> and the manual PDF to manual.pdf in the game's folder.

Games that eXo runs in 86Box or PCBox instead (no Play.conf) are left out, as are games already in
the site's own catalog. Everything skipped is listed in import-report.txt next to the catalog.
"""
import argparse
import importlib.util
import json
import os
import re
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--existing", required=True, help="the site's own catalog.json (its titles are skipped)")
    ap.add_argument("--only", nargs="*", help="import just these game folders (e.g. for a trial)")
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
