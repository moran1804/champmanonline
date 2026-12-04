import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, formatBytes, type GameInspect, type GameSummary } from "../api";
import { useAuth } from "../auth";

/** Library genres, in display order (the API and the ScummVM import use the same names). */
const GENRES = [
  "Football management",
  "Point & click adventure",
  "First-person adventure",
  "Interactive fiction",
  "Role-playing",
  "Strategy & simulation",
  "Action & platform",
  "Shooters",
  "Puzzle & board games",
  "Sports & racing",
  "Kids & educational",
  "Other",
];
const ADULT = "18+";
const PLATFORMS = ["DOS", "Windows", "Macintosh", "Amiga", "Other"];
const SOURCES = [
  { id: "", label: "All games" },
  { id: "site", label: "Our picks" },
  { id: "scummvm", label: "ScummVM collection" },
  { id: "win9x", label: "Windows 95/98 collection" },
];
const ADULT_KEY = "cmo-adult-ok";
/** Games per genre on the browse view, and per page of search results. */
const PREVIEW = 10;
const PAGE = 120;

type Indexed = GameSummary & { haystack: string; titleKey: string; platformGroup: string; decade: string };

/** Lower-case words only, so "kings quest" finds "King's Quest" and "e" finds "é". */
function norm(s: string) {
  return s
    .toLowerCase()
    .normalize("NFD")
    .replace(/[̀-ͯ]/g, "")
    .replace(/['’]/g, "")
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

function platformLabel(g: GameSummary) {
  return g.platformLabel ?? (g.platform === "dos" ? "DOS" : "Windows");
}

function platformGroup(g: GameSummary) {
  const l = platformLabel(g).toLowerCase();
  if (/\bdos\b/.test(l)) return "DOS";
  if (/\bwin/.test(l)) return "Windows";
  if (/\bmac/.test(l)) return "Macintosh";
  if (/amiga/.test(l)) return "Amiga";
  return "Other";
}

function genreOf(g: GameSummary) {
  return g.category === "adult" ? ADULT : GENRES.includes(g.genre) ? g.genre : "Other";
}

/** The site's own games first (they're the hand-picked ones), playable first, then A–Z. */
function browseOrder(a: GameSummary, b: GameSummary) {
  return (
    Number(!!a.collection) - Number(!!b.collection) ||
    Number(b.playable) - Number(a.playable) ||
    a.title.localeCompare(b.title)
  );
}

export function LibraryPage() {
  const { user } = useAuth();
  const [games, setGames] = useState<GameSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [params, setParams] = useSearchParams();
  const [limit, setLimit] = useState(PAGE);
  const [adultOk, setAdultOk] = useState(() => {
    try {
      return localStorage.getItem(ADULT_KEY) === "1";
    } catch {
      return false;
    }
  });
  const searchRef = useRef<HTMLInputElement>(null);
  // Admins: pick games to remove (their files are deleted by the NAS cleanup job later).
  const [manage, setManage] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirm, setConfirm] = useState<{ games: GameInspect[] | null; busy: boolean } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const approved = user?.status === "approved";
  const admin = user?.role === "admin";
  // The search box updates at once; the address follows shortly after typing stops.
  const [q, setQ] = useState(() => params.get("q") ?? "");
  const urlQ = params.get("q") ?? "";
  const genre = params.get("genre") ?? "";
  const platform = params.get("platform") ?? "";
  const decade = params.get("decade") ?? "";
  const theme = params.get("theme") ?? "";
  const source = params.get("source") ?? "";
  const sort = params.get("sort") ?? "";
  const filtering = !!(q.trim() || genre || platform || decade || theme || source);

  function loadGames() {
    api
      .games()
      .then((r) => setGames(r.games))
      .catch((e) => setError((e as Error).message));
  }

  useEffect(() => {
    if (approved) loadGames();
  }, [approved]);

  // "/" jumps to the search box, as on many sites.
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement;
      if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName)) {
        e.preventDefault();
        searchRef.current?.focus();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => setLimit(PAGE), [q, genre, platform, decade, theme, source, sort]);

  // Back/forward (or Clear) changed the address: show its search.
  useEffect(() => setQ(urlQ), [urlQ]);
  useEffect(() => {
    if (q === urlQ) return;
    const t = setTimeout(
      () =>
        setParams(
          (prev) => {
            const next = new URLSearchParams(prev);
            if (q) next.set("q", q);
            else next.delete("q");
            return next;
          },
          { replace: true },
        ),
      300,
    );
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [q]);

  const indexed = useMemo<Indexed[]>(
    () =>
      (games ?? []).map((g) => ({
        ...g,
        titleKey: norm(g.title),
        haystack: norm(
          [
            g.title,
            ...(g.aka ? [g.aka] : []),
            ...g.series,
            ...g.themes,
            g.developer ?? "",
            g.publisher ?? "",
            g.genre,
            platformLabel(g),
            String(g.year),
          ].join(" | "),
        ),
        platformGroup: platformGroup(g),
        decade: g.year > 0 ? `${Math.floor(g.year / 10) * 10}s` : "",
      })),
    [games],
  );

  if (!approved) {
    return (
      <div className="card notice">
        <h1>Awaiting approval</h1>
        <p>
          Thanks for signing up, <strong>{user?.username}</strong>. An admin needs to approve your account before you
          can play. Check back soon.
        </p>
      </div>
    );
  }

  function set(key: string, value: string) {
    setParams((prev) => {
      const next = new URLSearchParams(prev);
      if (q) next.set("q", q);
      else next.delete("q");
      if (value) next.set(key, value);
      else next.delete(key);
      return next;
    });
  }

  function clearAll() {
    setQ("");
    setParams(new URLSearchParams());
  }

  function confirmAdult() {
    setAdultOk(true);
    try {
      localStorage.setItem(ADULT_KEY, "1");
    } catch {
      // Not remembered; still shown for this visit.
    }
  }

  function toggle(id: string) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function startRemove() {
    const ids = [...selected];
    setConfirm({ games: null, busy: true });
    try {
      const r = await api.admin.inspectGames(ids);
      setConfirm({ games: r.games, busy: false });
    } catch (e) {
      setConfirm(null);
      setNotice((e as Error).message);
    }
  }

  async function doRemove() {
    const ids = (confirm?.games ?? []).filter((g) => !g.problem).map((g) => g.id);
    setConfirm((c) => c && { ...c, busy: true });
    try {
      const r = await api.admin.removeGames(ids);
      setNotice(
        `Removed ${r.removed.length} game${r.removed.length === 1 ? "" : "s"}. ` +
          (r.skipped.length ? `${r.skipped.length} couldn't be removed. ` : "") +
          "Their files are deleted in 10–25 minutes; until then you can undo it on the Admin page.",
      );
      setSelected(new Set());
      setConfirm(null);
      loadGames();
    } catch (e) {
      setConfirm(null);
      setNotice((e as Error).message);
    }
  }

  function tile(g: GameSummary) {
    const body = (
      <>
        <div className="cover">
          {g.hasCover ? (
            <img src={`/api/games/${g.id}/cover`} alt="" loading="lazy" />
          ) : (
            <div className="cover-placeholder">{g.title}</div>
          )}
          {!g.playable && <span className="badge">{g.unavailable ? "Not available" : "Coming soon"}</span>}
          {g.category === "adult" && <span className="badge adult">18+</span>}
        </div>
        <div className="tile-body">
          <strong>{g.title}</strong>
          <span className="muted small">
            {g.year > 0 ? `${g.year} · ` : ""}
            {platformLabel(g)}
          </span>
          {g.unavailable && <span className="muted small">{g.unavailable}</span>}
        </div>
      </>
    );
    if (manage) {
      const on = selected.has(g.id);
      return (
        <button
          key={g.id}
          type="button"
          className={`game-tile managing${on ? " selected" : ""}`}
          aria-pressed={on}
          onClick={() => toggle(g.id)}
        >
          <span className="select-mark" aria-hidden>
            {on ? "✓" : ""}
          </span>
          {body}
        </button>
      );
    }
    return g.playable ? (
      <Link key={g.id} to={`/games/${g.id}`} className="game-tile">
        {body}
      </Link>
    ) : (
      <div key={g.id} className="game-tile disabled" aria-disabled>
        {body}
      </div>
    );
  }

  if (error) return <p className="error">{error}</p>;
  if (!games) return <p className="muted">Loading games…</p>;

  const words = norm(q).split(" ").filter(Boolean);
  // Everything except the genre filter, so the genre buttons can show how many each would give.
  const base = indexed.filter(
    (g) =>
      words.every((w) => g.haystack.includes(w)) &&
      (!platform || g.platformGroup === platform) &&
      (!decade || g.decade === decade) &&
      (!theme || g.themes.includes(theme)) &&
      (!source || (source === "site" ? !g.collection : g.collection === source)),
  );
  const counts = new Map<string, number>();
  for (const g of base) counts.set(genreOf(g), (counts.get(genreOf(g)) ?? 0) + 1);
  const genreChips = [...GENRES, ADULT].filter((x) => counts.get(x));

  const decades = [...new Set(indexed.map((g) => g.decade).filter(Boolean))].sort();
  const themes = [...new Set(indexed.flatMap((g) => g.themes))].sort();

  const matching = base.filter((g) => !genre || genreOf(g) === genre);
  const hiddenAdult = adultOk ? 0 : matching.filter((g) => g.category === "adult").length;
  const results = matching.filter((g) => adultOk || g.category !== "adult");
  const relevance = (g: Indexed) => {
    const t = norm(q);
    return g.titleKey.startsWith(t) ? 0 : g.titleKey.includes(t) ? 1 : words.every((w) => g.titleKey.includes(w)) ? 2 : 3;
  };
  results.sort((a, b) => {
    if (sort === "new") return b.year - a.year || a.title.localeCompare(b.title);
    if (sort === "old") return (a.year || 9999) - (b.year || 9999) || a.title.localeCompare(b.title);
    if (sort === "az") return a.title.localeCompare(b.title);
    return (words.length ? relevance(a) - relevance(b) : 0) || browseOrder(a, b);
  });

  // What "Select all" picks: the current results, or everything in the browse view.
  const selectable = filtering ? results : base.filter((g) => adultOk || g.category !== "adult");
  const totalBytes = (confirm?.games ?? []).filter((g) => !g.problem).reduce((n, g) => n + g.bytes, 0);
  const totalSaves = (confirm?.games ?? []).filter((g) => !g.problem).reduce((n, g) => n + g.saves, 0);
  const blocked = (confirm?.games ?? []).filter((g) => g.problem);
  const removable = (confirm?.games?.length ?? 0) - blocked.length;

  const adultGate = (count: number) => (
    <div className="card adult-gate">
      <p>
        {count} adult-rated game{count === 1 ? "" : "s"} {count === 1 ? "is" : "are"} hidden. They have adult themes and
        nudity.
      </p>
      <button className="btn" onClick={confirmAdult}>
        I'm 18 or over, show them
      </button>
    </div>
  );

  return (
    <>
      <div className="library-head">
        <div>
          <h1>Game library</h1>
          <p className="muted">
            {games.length} games. Your saves are stored with your account, so you can carry on from any computer.
          </p>
        </div>
      </div>

      <div className="library-tools">
        <input
          ref={searchRef}
          className="library-search"
          type="search"
          placeholder="Search by title, series, developer, year…"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          aria-label="Search games"
        />
        <div className="library-filters">
          <select value={platform} onChange={(e) => set("platform", e.target.value)} aria-label="Platform">
            <option value="">Any platform</option>
            {PLATFORMS.map((p) => (
              <option key={p} value={p}>
                {p}
              </option>
            ))}
          </select>
          <select value={decade} onChange={(e) => set("decade", e.target.value)} aria-label="Decade">
            <option value="">Any year</option>
            {decades.map((d) => (
              <option key={d} value={d}>
                {d}
              </option>
            ))}
          </select>
          <select value={theme} onChange={(e) => set("theme", e.target.value)} aria-label="Theme">
            <option value="">Any theme</option>
            {themes.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
          <select value={source} onChange={(e) => set("source", e.target.value)} aria-label="Collection">
            {SOURCES.map((s) => (
              <option key={s.id} value={s.id}>
                {s.label}
              </option>
            ))}
          </select>
          {filtering && (
            <select value={sort} onChange={(e) => set("sort", e.target.value)} aria-label="Sort">
              <option value="">{words.length ? "Best match" : "Our picks first"}</option>
              <option value="az">A–Z</option>
              <option value="new">Newest first</option>
              <option value="old">Oldest first</option>
            </select>
          )}
          {filtering && (
            <button className="btn small" onClick={clearAll}>
              Clear
            </button>
          )}
          {admin && (
            <button
              className={`btn small${manage ? " primary" : ""}`}
              onClick={() => {
                setManage(!manage);
                setSelected(new Set());
              }}
            >
              {manage ? "Done" : "Manage"}
            </button>
          )}
        </div>
      </div>
      {notice && (
        <p className="card notice-line">
          {notice}{" "}
          <button className="link-btn" onClick={() => setNotice(null)}>
            OK
          </button>
        </p>
      )}

      <nav className="genre-chips" aria-label="Genres">
        <button className={genre ? "" : "active"} onClick={() => set("genre", "")}>
          All <span>{base.length}</span>
        </button>
        {genreChips.map((x) => (
          <button key={x} className={genre === x ? "active" : ""} onClick={() => set("genre", genre === x ? "" : x)}>
            {x} <span>{counts.get(x)}</span>
          </button>
        ))}
      </nav>

      {filtering ? (
        <section className="category">
          <h2>
            {genre || "Results"} <span className="muted small">{results.length}</span>
          </h2>
          {results.length === 0 && hiddenAdult === 0 && (
            <p className="muted">
              No games match. <button className="link-btn" onClick={clearAll}>Clear the filters</button>
            </p>
          )}
          <div className="game-grid">{results.slice(0, limit).map(tile)}</div>
          {results.length > limit && (
            <button className="btn show-all" onClick={() => setLimit(limit + PAGE)}>
              Show more ({results.length - limit} left)
            </button>
          )}
          {hiddenAdult > 0 && adultGate(hiddenAdult)}
        </section>
      ) : (
        [...GENRES, ADULT].map((x) => {
          const list = base.filter((g) => genreOf(g) === x).sort(browseOrder);
          if (list.length === 0) return null;
          return (
            <section key={x} className="category">
              <h2>
                {x} <span className="muted small">{list.length}</span>
                {list.length > PREVIEW && (x !== ADULT || adultOk) && (
                  <button className="link-btn see-all" onClick={() => set("genre", x)}>
                    See all
                  </button>
                )}
              </h2>
              {x === ADULT && !adultOk ? (
                adultGate(list.length)
              ) : (
                <div className="game-grid">{list.slice(0, PREVIEW).map(tile)}</div>
              )}
            </section>
          );
        })
      )}

      {manage && (
        <div className="manage-bar" role="region" aria-label="Remove games">
          <span>
            <strong>{selected.size}</strong> selected
          </span>
          <button className="link-btn" onClick={() => setSelected(new Set(selectable.map((g) => g.id)))}>
            Select all {selectable.length}
          </button>
          {selected.size > 0 && (
            <button className="link-btn" onClick={() => setSelected(new Set())}>
              Clear selection
            </button>
          )}
          <button className="btn danger-solid" disabled={selected.size === 0} onClick={startRemove}>
            Remove…
          </button>
        </div>
      )}

      {confirm && (
        <div className="modal-backdrop" onClick={() => !confirm.busy && setConfirm(null)}>
          <div className="card modal" role="dialog" aria-modal="true" onClick={(e) => e.stopPropagation()}>
            <h2>Remove games</h2>
            {!confirm.games ? (
              <p className="muted">Checking the selected games…</p>
            ) : (
              <>
                <p>
                  Remove <strong>{removable}</strong> game{removable === 1 ? "" : "s"} from the site? This frees{" "}
                  <strong>{formatBytes(totalBytes)}</strong>
                  {totalSaves > 0 && (
                    <>
                      {" "}
                      and deletes <strong>{totalSaves}</strong> player save{totalSaves === 1 ? "" : "s"}
                    </>
                  )}
                  .
                </p>
                <p className="muted small">
                  They disappear from the library now. The files are deleted for good in 10–25 minutes; until then you can
                  undo it on the Admin page.
                </p>
                {blocked.length > 0 && (
                  <div className="modal-list">
                    <p className="small">
                      <strong>{blocked.length}</strong> can't be removed:
                    </p>
                    <ul className="small">
                      {blocked.slice(0, 20).map((g) => (
                        <li key={g.id}>
                          {g.title}: {g.problem}
                        </li>
                      ))}
                      {blocked.length > 20 && <li>…and {blocked.length - 20} more</li>}
                    </ul>
                  </div>
                )}
              </>
            )}
            <div className="modal-actions">
              <button className="btn" disabled={confirm.busy} onClick={() => setConfirm(null)}>
                Cancel
              </button>
              <button className="btn danger-solid" disabled={confirm.busy || removable === 0} onClick={doRemove}>
                {confirm.busy && confirm.games ? "Removing…" : `Remove ${removable} game${removable === 1 ? "" : "s"}`}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
