// Runs inside /seat.html (an iframe on the Play page) for Windows games. The game itself runs on
// the server in a "seat" (Wine on a virtual screen); this page asks for a seat, then shows the
// seat's screen with noVNC and sends it the player's mouse and keyboard.
//
// It offers the Play page the same window.cmo API and status messages as the DOS player, so the
// toolbar (Save to cloud, Exit, phone keyboard) works the same for both.
// Saving is done by the server: it copies the game's changed files into the save slot every
// minute, on "Save to cloud", and when the session ends.
import RFB from "@novnc/novnc";
import type { PlayerApi, SpecialKey, SyncStatus } from "../player/protocol";
import { startSeatAudio, type SeatAudio } from "./audio";

const params = new URLSearchParams(location.search);
const gameId = params.get("game") ?? "";
const slot = Number(params.get("slot") ?? "1");

let rfb: RFB | null = null;
let audio: SeatAudio | null = null;
let stopped = false;
let connectedOnce = false;
let reconnects = 0;

function report(status: SyncStatus) {
  window.parent.postMessage({ type: "cmo-status", status }, location.origin);
}

async function post<T>(url: string): Promise<T> {
  const res = await fetch(url, { method: "POST", credentials: "same-origin" });
  const body = (await res.json().catch(() => ({}))) as T & { error?: string };
  if (!res.ok) throw new Error(body.error ?? `HTTP ${res.status}`);
  return body;
}

function connect() {
  const scheme = location.protocol === "https:" ? "wss" : "ws";
  rfb = new RFB(document.getElementById("screen")!, `${scheme}://${location.host}/api/seat/ws`);
  rfb.scaleViewport = true; // fit the 800×600 game to the window
  rfb.resizeSession = false;
  rfb.background = "#000";
  rfb.focusOnClick = true;
  // Stream settings (overridable with ?q= and ?c= for tuning).
  rfb.qualityLevel = Number(params.get("q") ?? 8);
  rfb.compressionLevel = Number(params.get("c") ?? 2);
  (window as unknown as { __rfb: RFB }).__rfb = rfb;
  rfb.addEventListener("connect", () => {
    connectedOnce = true;
    reconnects = 0;
    report({ kind: "running" });
    rfb?.focus();
  });
  rfb.addEventListener("disconnect", () => {
    rfb = null;
    if (stopped) return;
    // A dropped connection (Wi-Fi blip, laptop sleep): the game keeps running on the server.
    if (reconnects++ < 5) {
      report({ kind: "loading", message: "Reconnecting…" });
      setTimeout(connect, 1000 * reconnects);
    } else {
      report({ kind: "error", message: "Lost the connection to the game. Your progress is saved every minute." });
    }
  });
}

async function start() {
  try {
    report({ kind: "loading", message: "Finding a free seat…" });
    await post(`/api/seat/${encodeURIComponent(gameId)}/${slot}/start`);
    report({ kind: "loading", message: "Starting the game…" });
    connect();
    let muted = false;
    try {
      muted = localStorage.getItem("cmo-muted") === "1";
    } catch {
      // Storage blocked: start with sound on.
    }
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    audio = startSeatAudio(`${scheme}://${location.host}/api/seat/audio`, muted);
    (window as unknown as { __cmoAudio: SeatAudio }).__cmoAudio = audio;
  } catch (e) {
    report({ kind: "error", message: (e as Error).message });
  }
}

async function sync(): Promise<boolean> {
  if (stopped) return true;
  try {
    report({ kind: "saving" });
    const { result } = await post<{ result: "saved" | "nochange" }>("/api/seat/sync");
    report(result === "saved" ? { kind: "saved", at: Date.now() } : { kind: "nochange" });
    return true;
  } catch (e) {
    report({ kind: "error", message: `Cloud save failed: ${(e as Error).message}` });
    return false;
  }
}

async function shutdown(): Promise<boolean> {
  if (stopped) return true;
  stopped = true;
  try {
    await post("/api/seat/stop"); // saves, then frees the seat
    return true;
  } catch {
    return false;
  } finally {
    rfb?.disconnect();
    audio?.stop();
  }
}

// X11 keysyms for keys phone keyboards don't have.
const KEYSYMS: Record<string, number> = {
  enter: 0xff0d,
  esc: 0xff1b,
  backspace: 0xff08,
  tab: 0xff09,
  up: 0xff52,
  down: 0xff54,
  left: 0xff51,
  right: 0xff53,
  home: 0xff50,
  end: 0xff57,
  pageup: 0xff55,
  pagedown: 0xff56,
  delete: 0xffff,
};

function keysymFor(ch: string): number {
  if (ch === "\n") return KEYSYMS.enter;
  const code = ch.codePointAt(0)!;
  return code < 0x100 ? code : 0x01000000 + code; // Latin-1 keysyms equal the code; others are Unicode keysyms
}

const playerApi: PlayerApi = {
  sync,
  shutdown,
  setMuted: (m) => audio?.setMuted(m),
  type(text) {
    for (const ch of text) rfb?.sendKey(keysymFor(ch), null);
    noteActivity();
  },
  key(k: SpecialKey) {
    const sym = /^f\d+$/.test(k) ? 0xffbe + Number(k.slice(1)) - 1 : KEYSYMS[k];
    if (sym) rfb?.sendKey(sym, null);
    noteActivity();
  },
};
(window as unknown as { cmo: PlayerApi }).cmo = playerApi;

// Tell the server the player is still here (at most once a minute) so the seat isn't freed as idle.
let lastPing = 0;
function noteActivity() {
  if (stopped || Date.now() - lastPing < 60_000) return;
  lastPing = Date.now();
  void post("/api/seat/ping").catch(() => {});
}
for (const ev of ["pointerdown", "keydown", "wheel", "touchstart"]) {
  window.addEventListener(ev, noteActivity, { capture: true, passive: true });
}

// Notice when the game has been closed from inside (its own "Exit Game"): the server has already
// saved and freed the seat by then.
setInterval(async () => {
  if (stopped || !connectedOnce) return;
  try {
    const res = await fetch("/api/seat/status", { credentials: "same-origin" });
    const s = (await res.json()) as { active: boolean; running?: boolean };
    if (!s.active || s.running === false) {
      stopped = true;
      rfb?.disconnect();
      audio?.stop();
      report({ kind: "error", message: "The game has closed. Your progress has been saved to the cloud." });
    }
  } catch {
    // Temporary network trouble: the reconnect logic deals with it.
  }
}, 15_000);

// Arrow-key scrolling for games that only scroll by pushing the mouse against a screen edge
// (?arrows=1, the C&C games). While arrow keys are held, the game's pointer is moved to that edge
// (or corner); on release it goes back to where the real mouse is. The arrow keys themselves aren't
// sent to the game, which doesn't use them.
if (params.get("arrows") === "1") {
  const DIRS: Record<string, [number, number]> = {
    ArrowLeft: [-1, 0],
    ArrowRight: [1, 0],
    ArrowUp: [0, -1],
    ArrowDown: [0, 1],
  };
  const held = new Set<string>();
  let real: { x: number; y: number } | null = null; // the real mouse, in page coordinates
  let buttons = 0; // keep a held button (e.g. a drag-select) held while scrolling
  const canvas = () => document.querySelector<HTMLCanvasElement>("#screen canvas");
  const moveTo = (x: number, y: number) => {
    canvas()?.dispatchEvent(new MouseEvent("mousemove", { clientX: x, clientY: y, buttons, bubbles: true, cancelable: true }));
  };
  const apply = () => {
    const c = canvas();
    if (!c) return;
    const r = c.getBoundingClientRect();
    if (held.size === 0) {
      if (real) moveTo(real.x, real.y);
      else moveTo(r.left + r.width / 2, r.top + r.height / 2);
      return;
    }
    let dx = 0, dy = 0;
    for (const k of held) {
      dx += DIRS[k][0];
      dy += DIRS[k][1];
    }
    const base = real ?? { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    const x = dx < 0 ? r.left + 1 : dx > 0 ? r.right - 1 : Math.min(Math.max(base.x, r.left + 1), r.right - 1);
    const y = dy < 0 ? r.top + 1 : dy > 0 ? r.bottom - 1 : Math.min(Math.max(base.y, r.top + 1), r.bottom - 1);
    moveTo(x, y);
  };
  window.addEventListener(
    "mousemove",
    (e) => {
      if (e.isTrusted) {
        real = { x: e.clientX, y: e.clientY };
        buttons = e.buttons;
      }
    },
    { capture: true, passive: true },
  );
  const onKey = (e: KeyboardEvent) => {
    if (!(e.key in DIRS) || e.ctrlKey || e.metaKey || e.altKey) return;
    e.preventDefault();
    e.stopImmediatePropagation(); // keep the key away from noVNC
    if (e.type === "keydown") {
      if (e.repeat || held.has(e.key)) return;
      held.add(e.key);
    } else {
      held.delete(e.key);
    }
    apply();
    noteActivity();
  };
  for (const ev of ["mousedown", "mouseup"] as const) {
    window.addEventListener(ev, (e) => e.isTrusted && (buttons = e.buttons), { capture: true, passive: true });
  }
  window.addEventListener("keydown", onKey, { capture: true });
  window.addEventListener("keyup", onKey, { capture: true });
  window.addEventListener("blur", () => {
    if (held.size) {
      held.clear();
      apply();
    }
  });
}

// Raw mouse movement (?rel=1) for games that only read relative movement: Windows 98 in DOSBox-X,
// which has no driver to place its pointer where the VNC pointer is. A click locks the pointer, and
// from then on movement and buttons go to the seat over /api/seat/input (5-byte records, see
// docker/seat/seat-agent.py) instead of through noVNC. Esc gives the mouse back; ` sends Esc.
// On touch screens the screen works like a laptop touchpad: drag to move, tap to click.
if (params.get("rel") === "1") {
  const screenEl = document.getElementById("screen")!;
  const REMOTE_WIDTH = 1024; // the session's screen width (seat config "screen")
  let ws: WebSocket | null = null;
  let pending = { dx: 0, dy: 0 };
  let flushQueued = false;
  const held = new Set<number>();

  const openInput = () => {
    if (stopped) return;
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const sock = new WebSocket(`${scheme}://${location.host}/api/seat/input`, ["binary"]);
    sock.binaryType = "arraybuffer";
    sock.addEventListener("close", () => {
      if (ws === sock) ws = null;
      if (!stopped) setTimeout(openInput, 2000);
    });
    ws = sock;
  };
  const record = (kind: "m" | "b", a: number, b: number) => {
    if (ws?.readyState !== WebSocket.OPEN) return;
    const buf = new DataView(new ArrayBuffer(5));
    buf.setUint8(0, kind.charCodeAt(0));
    buf.setInt16(1, Math.max(-32768, Math.min(32767, a)), true);
    buf.setInt16(3, Math.max(-32768, Math.min(32767, b)), true);
    ws.send(buf.buffer);
  };
  const scale = () => REMOTE_WIDTH / Math.max(1, screenEl.querySelector("canvas")?.getBoundingClientRect().width ?? REMOTE_WIDTH);
  const move = (dx: number, dy: number) => {
    pending.dx += dx * scale();
    pending.dy += dy * scale();
    if (flushQueued) return;
    flushQueued = true;
    requestAnimationFrame(() => {
      flushQueued = false;
      const x = Math.trunc(pending.dx);
      const y = Math.trunc(pending.dy);
      pending = { dx: pending.dx - x, dy: pending.dy - y }; // keep the fractions
      if (x || y) record("m", x, y);
    });
  };
  const button = (n: number, down: boolean) => {
    if (down) held.add(n);
    else held.delete(n);
    record("b", n, down ? 1 : 0);
  };
  const releaseAll = () => {
    for (const n of [...held]) button(n, false);
  };
  const locked = () => document.pointerLockElement === screenEl;
  const BUTTONS = [1, 2, 3]; // DOM button 0/1/2 → X button 1 (left) / 2 (middle) / 3 (right)

  // Everything mouse-related is ours: noVNC would move the server's pointer to absolute positions,
  // which DOSBox-X reads as huge jumps.
  const swallow = (e: Event) => {
    e.preventDefault();
    e.stopImmediatePropagation();
  };
  window.addEventListener("mousemove", (e) => {
    swallow(e);
    if (locked()) move(e.movementX, e.movementY);
  }, { capture: true });
  for (const type of ["mousedown", "mouseup"] as const) {
    window.addEventListener(type, (e) => {
      swallow(e);
      if (!locked()) {
        if (type === "mousedown") {
          rfb?.focus();
          void screenEl.requestPointerLock?.();
        }
        return;
      }
      const n = BUTTONS[e.button];
      if (n) button(n, type === "mousedown");
    }, { capture: true });
  }
  window.addEventListener("wheel", (e) => {
    swallow(e);
    if (!locked() || !e.deltaY) return;
    const n = e.deltaY < 0 ? 4 : 5;
    button(n, true);
    button(n, false);
  }, { capture: true, passive: false });
  window.addEventListener("contextmenu", swallow, { capture: true });
  document.addEventListener("pointerlockchange", () => {
    if (!locked()) releaseAll();
  });
  // ` stands in for Esc while the mouse is locked (Esc itself unlocks the mouse).
  for (const type of ["keydown", "keyup"] as const) {
    window.addEventListener(type, (e) => {
      if (!locked() || e.code !== "Backquote" || e.ctrlKey || e.altKey || e.metaKey) return;
      swallow(e);
      if (type === "keydown" && !e.repeat) rfb?.sendKey(KEYSYMS.esc, "Escape");
    }, { capture: true });
  }

  // Touch: drag = move, quick tap = left click, two-finger tap = right click.
  let last: { x: number; y: number } | null = null;
  let touchStart = 0;
  let travelled = 0;
  let fingers = 0;
  window.addEventListener("touchstart", (e) => {
    swallow(e);
    const t = e.touches[0];
    last = { x: t.clientX, y: t.clientY };
    if (e.touches.length === 1) {
      touchStart = Date.now();
      travelled = 0;
    }
    fingers = Math.max(fingers, e.touches.length);
  }, { capture: true, passive: false });
  window.addEventListener("touchmove", (e) => {
    swallow(e);
    const t = e.touches[0];
    if (!last || !t) return;
    const dx = t.clientX - last.x;
    const dy = t.clientY - last.y;
    travelled += Math.abs(dx) + Math.abs(dy);
    last = { x: t.clientX, y: t.clientY };
    move(dx, dy);
  }, { capture: true, passive: false });
  window.addEventListener("touchend", (e) => {
    swallow(e);
    if (e.touches.length > 0) return;
    if (Date.now() - touchStart < 250 && travelled < 10) {
      const n = fingers >= 2 ? 3 : 1;
      button(n, true);
      setTimeout(() => button(n, false), 40);
    }
    last = null;
    fingers = 0;
  }, { capture: true, passive: false });

  openInput();
}

if (!gameId || !Number.isInteger(slot)) {
  report({ kind: "error", message: "Missing game details" });
} else {
  void start();
}
