import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api, type GameSummary } from "../api";
import { useAuth } from "../auth";

/** Homepage groups, in display order. Games with an unknown category go in "Other". */
const CATEGORIES = [
  { id: "championship-manager", label: "Championship Manager" },
  { id: "point-and-click", label: "Point & Click Adventures" },
  { id: "shoot-em-up", label: "Shoot 'em Ups" },
  { id: "strategy-sim", label: "Strategy & Simulation" },
  { id: "platform-action", label: "Platform & Action" },
  { id: "puzzle", label: "Puzzle" },
  { id: "educational", label: "Educational" },
  { id: "other", label: "Other" },
  { id: "adult", label: "18+" },
];
const ADULT_KEY = "cmo-adult-ok";
/** Collection games shown before "Show all". */
const COLLECTION_PREVIEW = 48;

export function LibraryPage() {
  const { user } = useAuth();
  const [games, setGames] = useState<GameSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [genre, setGenre] = useState("");
  const [showAll, setShowAll] = useState(false);
  const [adultOk, setAdultOk] = useState(() => {
    try {
      return localStorage.getItem(ADULT_KEY) === "1";
    } catch {
      return false;
    }
  });

  const approved = user?.status === "approved";

  useEffect(() => {
    if (!approved) return;
    api
      .games()
      .then((r) => setGames(r.games))
      .catch((e) => setError((e as Error).message));
  }, [approved]);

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
            {g.year} · {g.platformLabel ?? (g.platform === "dos" ? "DOS" : "Windows")}
          </span>
          {g.unavailable && <span className="muted small">{g.unavailable}</span>}
        </div>
      </>
    );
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

  function confirmAdult() {
    setAdultOk(true);
    try {
      localStorage.setItem(ADULT_KEY, "1");
    } catch {
      // Not remembered; still shown for this visit.
    }
  }

  if (error) return <p className="error">{error}</p>;
  if (!games) return <p className="muted">Loading games…</p>;

  const q = query.trim().toLowerCase();
  const visible = games.filter((g) => !q || g.title.toLowerCase().includes(q) || String(g.year).includes(q));
  const main = visible.filter((g) => !g.collection);
  const groups = CATEGORIES.map((c) => ({
    ...c,
    games: main
      .filter((g) => (CATEGORIES.some((k) => k.id === g.category) ? g.category : "other") === c.id)
      .sort((a, b) => Number(b.playable) - Number(a.playable) || a.year - b.year || a.title.localeCompare(b.title)),
  })).filter((c) => c.games.length > 0);

  // The imported ScummVM collection: its own section with a genre filter. Adult-rated games stay
  // hidden until the 18+ check has been confirmed.
  const allCollection = games.filter((g) => g.collection === "scummvm");
  const genres = [...new Set(allCollection.map((g) => g.genre).filter((x): x is string => !!x))].sort();
  const collection = visible
    .filter((g) => g.collection === "scummvm" && (!genre || g.genre === genre) && (adultOk || g.category !== "adult"))
    .sort((a, b) => a.title.localeCompare(b.title));
  const hiddenAdult = adultOk ? 0 : visible.filter((g) => g.collection === "scummvm" && g.category === "adult").length;
  const shown = showAll || q ? collection : collection.slice(0, COLLECTION_PREVIEW);

  return (
    <>
      <div className="library-head">
        <div>
          <h1>Game library</h1>
          <p className="muted">Pick a game. Your saves are stored with your account, so you can carry on from any computer.</p>
        </div>
        <input
          className="library-search"
          type="search"
          placeholder="Search games…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-label="Search games"
        />
      </div>

      <nav className="category-nav" aria-label="Categories">
        {groups.map((c) => (
          <a key={c.id} href={`#${c.id}`}>
            {c.label}
          </a>
        ))}
        {allCollection.length > 0 && <a href="#scummvm">ScummVM Collection</a>}
      </nav>

      {groups.length === 0 && collection.length === 0 && <p className="muted">No games match “{query}”.</p>}

      {groups.map((c) => (
        <section key={c.id} id={c.id} className="category">
          <h2>
            {c.label} <span className="muted small">{c.games.length}</span>
          </h2>
          {c.id === "adult" && !adultOk ? (
            <div className="card adult-gate">
              <p>These games have adult themes and nudity.</p>
              <button className="btn" onClick={confirmAdult}>
                I'm 18 or over, show them
              </button>
            </div>
          ) : (
            <div className="game-grid">{c.games.map(tile)}</div>
          )}
        </section>
      ))}

      {allCollection.length > 0 && (
        <section id="scummvm" className="category">
          <h2>
            ScummVM Collection <span className="muted small">{collection.length}</span>
          </h2>
          <div className="collection-tools">
            <p className="muted small">
              Classic adventures from the eXoScummVM collection. They run on our server and stream to your browser.
            </p>
            <select value={genre} onChange={(e) => setGenre(e.target.value)} aria-label="Filter by genre">
              <option value="">All genres</option>
              {genres.map((x) => (
                <option key={x} value={x}>
                  {x}
                </option>
              ))}
            </select>
          </div>
          {collection.length === 0 ? (
            <p className="muted">No games in the collection match.</p>
          ) : (
            <div className="game-grid">{shown.map(tile)}</div>
          )}
          {shown.length < collection.length && (
            <button className="btn show-all" onClick={() => setShowAll(true)}>
              Show all {collection.length} games
            </button>
          )}
          {hiddenAdult > 0 && (
            <div className="card adult-gate">
              <p>{hiddenAdult} adult-rated games in the collection are hidden.</p>
              <button className="btn" onClick={confirmAdult}>
                I'm 18 or over, show them
              </button>
            </div>
          )}
        </section>
      )}
    </>
  );
}
