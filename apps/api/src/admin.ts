import fs from "node:fs";
import path from "node:path";
import type { FastifyInstance } from "fastify";
import { db, toPublic, type User } from "./db.ts";
import { requireAdmin } from "./auth.ts";
import { hashPassword } from "./passwords.ts";
import { config } from "./config.ts";
import { getGame, loadFullCatalog, removedChanged, type Game } from "./games.ts";
import { activeSeatGames } from "./seats.ts";

/** Folders that hold many games; never removable as a game's own folder. */
const SHARED_ROOTS = new Set(["scummvm", "win9x", "retropcgames"]);

type RemovedRow = {
  game_id: string;
  title: string;
  folder: string;
  collection: string | null;
  removed_at: number;
  purged_at: number | null;
  bytes: number | null;
  purge_error: string | null;
};

function folderParts(folder: string) {
  return path.posix.normalize(folder.replace(/\\/g, "/")).replace(/\/+$/, "").split("/").filter(Boolean);
}

/** Why this game can't be removed (its files would take others with them), or null. */
function removalProblem(game: Game, playing: Set<string>, all: Game[]): string | null {
  if (playing.has(game.id)) return "Someone is playing it right now";
  const parts = folderParts(game.folder);
  if (parts.length === 0 || parts.includes("..") || parts[0]!.startsWith("_") || (parts.length === 1 && SHARED_ROOTS.has(parts[0]!.toLowerCase())))
    return "Its folder is shared with other games";
  const mine = parts.join("/").toLowerCase();
  const other = all.find((g) => {
    if (g.id === game.id) return false;
    return [g.folder, g.coverFolder].some((f) => {
      if (!f) return false;
      const theirs = folderParts(f).join("/").toLowerCase();
      return theirs === mine || theirs.startsWith(mine + "/") || mine.startsWith(theirs + "/");
    });
  });
  return other ? `Its folder is also used by "${other.title}"` : null;
}

/** Total size of a folder (the cleanup job deletes it), following no links. */
function folderBytes(dir: string): number {
  let total = 0;
  let entries: fs.Dirent[];
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch {
    return 0;
  }
  for (const e of entries) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) total += folderBytes(p);
    else if (e.isFile()) {
      try {
        total += fs.statSync(p).size;
      } catch {
        // gone meanwhile
      }
    }
  }
  return total;
}

function idList(body: unknown): string[] | null {
  const ids = (body as { ids?: unknown } | undefined)?.ids;
  if (!Array.isArray(ids) || ids.length === 0 || ids.length > 2000 || !ids.every((x) => typeof x === "string")) return null;
  return [...new Set(ids as string[])];
}

export async function adminRoutes(app: FastifyInstance) {
  app.get("/api/admin/users", { preHandler: requireAdmin }, async () => {
    const users = db.prepare(`SELECT * FROM users ORDER BY status = 'pending' DESC, created_at DESC`).all() as User[];
    return { users: users.map(toPublic) };
  });

  app.post<{ Params: { id: string }; Body: { status?: string } }>(
    "/api/admin/users/:id/status",
    { preHandler: requireAdmin },
    async (req, reply) => {
      const id = Number(req.params.id);
      const status = req.body?.status;
      if (status !== "approved" && status !== "rejected" && status !== "pending")
        return reply.code(400).send({ error: "Invalid status" });
      if (id === req.user!.id) return reply.code(400).send({ error: "You can't change your own status" });
      const res = db.prepare(`UPDATE users SET status = ? WHERE id = ?`).run(status, id);
      if (res.changes === 0) return reply.code(404).send({ error: "User not found" });
      // Kick out sessions of users who are rejected.
      if (status === "rejected") db.prepare(`DELETE FROM sessions WHERE user_id = ?`).run(id);
      return { ok: true };
    },
  );

  // Before removing: what would go (size on disk, players' saves) and what can't be removed.
  app.post("/api/admin/games/inspect", { preHandler: requireAdmin }, async (req, reply) => {
    const ids = idList(req.body);
    if (!ids) return reply.code(400).send({ error: "No games given" });
    const playing = activeSeatGames();
    const all = loadFullCatalog();
    const saves = db.prepare("SELECT COUNT(*) AS n FROM saves WHERE game_id = ?");
    return {
      games: ids.map((id) => {
        const g = getGame(id);
        if (!g) return { id, title: id, bytes: 0, saves: 0, problem: "Not found (already removed?)" };
        return {
          id,
          title: g.title,
          bytes: folderBytes(path.join(config.gamesRoot, g.folder)),
          saves: (saves.get(id) as { n: number }).n,
          problem: removalProblem(g, playing, all),
        };
      }),
    };
  });

  app.post("/api/admin/games/remove", { preHandler: requireAdmin }, async (req, reply) => {
    const ids = idList(req.body);
    if (!ids) return reply.code(400).send({ error: "No games given" });
    const playing = activeSeatGames();
    const all = loadFullCatalog();
    const insert = db.prepare(
      "INSERT OR IGNORE INTO removed_games (game_id, title, folder, collection, removed_at, removed_by) VALUES (?, ?, ?, ?, ?, ?)",
    );
    const removed: string[] = [];
    const skipped: { id: string; reason: string }[] = [];
    for (const id of ids) {
      const g = getGame(id);
      const problem = g ? removalProblem(g, playing, all) : "Not found (already removed?)";
      if (!g || problem) {
        skipped.push({ id, reason: problem ?? "Not found" });
        continue;
      }
      insert.run(g.id, g.title, folderParts(g.folder).join("/"), g.collection ?? null, Date.now(), req.user!.id);
      removed.push(id);
    }
    removedChanged();
    return { removed, skipped };
  });

  app.get("/api/admin/games/removed", { preHandler: requireAdmin }, async () => {
    const rows = db.prepare("SELECT * FROM removed_games ORDER BY removed_at DESC").all() as RemovedRow[];
    return { games: rows };
  });

  // Undo, while the cleanup job hasn't deleted the files yet.
  app.post<{ Params: { id: string } }>("/api/admin/games/:id/restore", { preHandler: requireAdmin }, async (req, reply) => {
    const res = db.prepare("DELETE FROM removed_games WHERE game_id = ? AND purged_at IS NULL").run(req.params.id);
    if (res.changes === 0) return reply.code(409).send({ error: "Its files have already been deleted" });
    removedChanged();
    return { ok: true };
  });

  // No email means no "forgot password" flow, so an admin can set a new one.
  app.post<{ Params: { id: string }; Body: { password?: string } }>(
    "/api/admin/users/:id/password",
    { preHandler: requireAdmin },
    async (req, reply) => {
      const id = Number(req.params.id);
      const password = String(req.body?.password ?? "");
      if (password.length < 8) return reply.code(400).send({ error: "Password must be at least 8 characters" });
      const res = db.prepare(`UPDATE users SET password_hash = ? WHERE id = ?`).run(await hashPassword(password), id);
      if (res.changes === 0) return reply.code(404).send({ error: "User not found" });
      db.prepare(`DELETE FROM sessions WHERE user_id = ?`).run(id); // sign them out everywhere
      return { ok: true };
    },
  );
}
