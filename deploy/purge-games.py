#!/usr/bin/env python3
"""Deletes the files of games an admin removed in the web UI.

The app only hides a removed game (table removed_games) and can't touch the game files, which it
mounts read-only. This job, run as root on the NAS by a systemd timer, finishes the job for games
removed more than GRACE ago (until then the admin can still undo it):

  * the game's folder under the games root (game files, cover, manual),
  * its entry in a collection catalog (ScummVM/catalog.json, Win9x/catalog.json),
  * every player's saves for it, and the app's cached bundles of it,

then records when and how many bytes were freed (purged_at, bytes) or why it failed (purge_error).

    sudo python3 purge-games.py [--dry-run]
"""
import json
import os
import shutil
import sqlite3
import sys
import time

APP = "/mnt/AppStore/AppData/champman"
GAMES = os.path.join(APP, "games")
DATA = os.path.join(APP, "data")
DB = os.path.join(DATA, "app.db")
COLLECTION_CATALOGS = ["ScummVM/catalog.json", "Win9x/catalog.json"]
SHARED_ROOTS = {"scummvm", "win9x", "retropcgames"}
GRACE = 10 * 60  # seconds after removal before files go
OWNER = (3000, 0)  # moran1804:root, like the rest of the games folder


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def game_dir(folder):
    """The game's own folder, or an error if it isn't one (outside the root, or a shared folder)."""
    parts = [p for p in folder.replace("\\", "/").split("/") if p]
    if not parts or ".." in parts or any(p.startswith(("_", ".")) for p in parts) or \
            (len(parts) == 1 and parts[0].lower() in SHARED_ROOTS):
        raise ValueError(f"refusing to delete shared or invalid folder {folder!r}")
    root = os.path.realpath(GAMES)
    path = os.path.realpath(os.path.join(GAMES, *parts))
    if not path.startswith(root + os.sep) or path == root:
        raise ValueError(f"folder {folder!r} is outside the games folder")
    return path


def size_of(path):
    total = 0
    for dirpath, _, names in os.walk(path):
        for n in names:
            try:
                total += os.lstat(os.path.join(dirpath, n)).st_size
            except OSError:
                pass
    return total


def other_games_inside(folder, game_id):
    """Games still in a collection catalog whose folder is this one or inside it (e.g. a year folder)."""
    mine = "/".join(p for p in folder.replace("\\", "/").split("/") if p).lower()
    found = []
    for rel in COLLECTION_CATALOGS:
        f = os.path.join(GAMES, rel)
        if os.path.exists(f):
            with open(f, encoding="utf-8") as fh:
                for g in json.load(fh):
                    theirs = "/".join(p for p in str(g.get("folder", "")).split("/") if p).lower()
                    if g.get("id") != game_id and (theirs == mine or theirs.startswith(mine + "/")):
                        found.append(g.get("id"))
    return found


def drop_from_catalogs(game_id, dry):
    for rel in COLLECTION_CATALOGS:
        f = os.path.join(GAMES, rel)
        if not os.path.exists(f):
            continue
        with open(f, encoding="utf-8") as fh:
            games = json.load(fh)
        kept = [g for g in games if g.get("id") != game_id]
        if len(kept) == len(games) or dry:
            continue
        tmp = f + ".purge.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(kept, fh, ensure_ascii=False, indent=1)
        os.chown(tmp, *OWNER)
        os.replace(tmp, f)
        log(f"  removed from {rel}")


def main():
    dry = "--dry-run" in sys.argv
    db = sqlite3.connect(DB, timeout=30)
    rows = db.execute(
        "SELECT game_id, title, folder FROM removed_games WHERE purged_at IS NULL AND removed_at < ?",
        (int((time.time() - GRACE) * 1000),),
    ).fetchall()
    for game_id, title, folder in rows:
        log(f"{'(dry run) ' if dry else ''}purging {title} [{game_id}] folder={folder}")
        try:
            path = game_dir(folder)
            others = other_games_inside(folder, game_id)
            if others:
                raise ValueError(f"folder also holds other games: {', '.join(others[:5])}")
            freed = size_of(path) if os.path.isdir(path) else 0
            if not dry:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                drop_from_catalogs(game_id, dry)
                saves = os.path.join(DATA, "saves")
                if os.path.isdir(saves):
                    for user in os.listdir(saves):
                        d = os.path.join(saves, user, game_id)
                        if os.path.isdir(d) and os.path.realpath(d).startswith(os.path.realpath(saves) + os.sep):
                            freed += size_of(d)
                            shutil.rmtree(d)
                bundles = os.path.join(DATA, "cache", "bundles")
                if os.path.isdir(bundles):
                    for n in os.listdir(bundles):
                        if n.startswith(game_id + "-"):
                            freed += os.path.getsize(os.path.join(bundles, n))
                            os.remove(os.path.join(bundles, n))
                db.execute("DELETE FROM saves WHERE game_id = ?", (game_id,))
                db.execute(
                    "UPDATE removed_games SET purged_at = ?, bytes = ?, purge_error = NULL WHERE game_id = ?",
                    (int(time.time() * 1000), freed, game_id),
                )
                db.commit()
            log(f"  freed {freed / 1e6:.1f} MB")
        except Exception as e:  # leave it for the admin to see; try again next run
            log(f"  FAILED: {e}")
            if not dry:
                db.execute("UPDATE removed_games SET purge_error = ? WHERE game_id = ?", (str(e)[:300], game_id))
                db.commit()
    db.close()


if __name__ == "__main__":
    main()
