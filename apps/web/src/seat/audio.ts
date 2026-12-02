// Low-delay game sound for seats. The seat streams raw 22.05 kHz mono mu-law over a WebSocket
// (/api/seat/audio). A Web Worker receives and decodes it and hands the samples straight to an
// AudioWorklet over a MessagePort, so busy video decoding on the page's main thread can't delay
// the sound. The worklet plays from a ~150 ms jitter buffer and keeps it there by nudging the
// playback rate by under 1% (inaudible) instead of skipping audio; only a backlog of more than a
// second is dropped.
const RATE = 22050;
const TARGET_MS = 150;
const MAX_MS = 1000;

// G.711 mu-law decoding, shared by the worker (as source) and the fallback player.
const ULAW_SRC = `
const ULAW = new Float32Array(256);
for (let i = 0; i < 256; i++) {
  const u = ~i & 0xff;
  let t = ((u & 0x0f) << 3) + 0x84;
  t <<= (u & 0x70) >> 4;
  ULAW[i] = ((u & 0x80 ? 0x84 - t : t - 0x84) / 32768);
}`;

// The worklet: a ring buffer with adaptive-rate playback. Inlined (Blob URL), so no build step.
const WORKLET = `
class SeatAudio extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const { step, target, max } = options.processorOptions;
    this.base = step;          // source samples per output sample at nominal speed
    this.target = target;      // buffer level to aim for (and to refill to after an underrun)
    this.max = max;            // only a backlog beyond this is dropped
    this.buf = new Float32Array(1 << 17);
    this.mask = this.buf.length - 1;
    this.r = 0; this.w = 0; this.n = 0; this.frac = 0; this.playing = false;
    this.avg = target; this.underruns = 0; this.drops = 0; this.lastReport = 0;
    const push = (d) => {
      for (let i = 0; i < d.length; i++) { this.buf[this.w] = d[i]; this.w = (this.w + 1) & this.mask; }
      this.n = Math.min(this.n + d.length, this.buf.length);
      if (this.n > this.max) { const drop = this.n - this.target; this.r = (this.r + drop) & this.mask; this.n -= drop; this.drops++; }
    };
    this.port.onmessage = (e) => {
      if (e.data && e.data.port) e.data.port.onmessage = (m) => push(m.data);  // samples from the worker
      else if (e.data instanceof Float32Array) push(e.data);
    };
  }
  process(_inputs, outputs) {
    const out = outputs[0];
    const ch = out[0];
    if (!this.playing && this.n >= this.target) this.playing = true;
    // Steer the fill level towards the target with a tiny rate change (clamped to +/-0.8%).
    this.avg += (this.n - this.avg) * 0.01;
    const err = (this.avg - this.target) / this.target;
    const step = this.base * (1 + Math.max(-0.008, Math.min(0.008, err * 0.01)));
    for (let i = 0; i < ch.length; i++) {
      if (!this.playing || this.n < 2) {
        if (this.playing) this.underruns++;
        ch[i] = 0; this.playing = false; continue;
      }
      const a = this.buf[this.r], b = this.buf[(this.r + 1) & this.mask];
      ch[i] = a + (b - a) * this.frac;
      this.frac += step;
      while (this.frac >= 1) { this.frac -= 1; this.r = (this.r + 1) & this.mask; this.n--; }
    }
    for (let c = 1; c < out.length; c++) out[c].set(ch);
    if (currentTime - this.lastReport > 1) {
      this.lastReport = currentTime;
      this.port.postMessage({ underruns: this.underruns, drops: this.drops, fillMs: Math.round(this.n / ${RATE} * 1000) });
    }
    return true;
  }
}
registerProcessor("seat-audio", SeatAudio);
`;

// The worker: owns the WebSocket, decodes mu-law and posts samples to the worklet's port.
const WORKER = `
${ULAW_SRC}
let ws = null, out = null, url = "", open = false, retry = 0, bytes = 0, peak = 0;
function connect() {
  if (!open || ws) return;
  ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => { retry = 0; };
  ws.onmessage = (e) => {
    const data = new Uint8Array(e.data);
    bytes += data.length;
    const f = new Float32Array(data.length);
    let p = 0;
    for (let i = 0; i < data.length; i++) { const v = ULAW[data[i]]; f[i] = v; if (Math.abs(v) > p) p = Math.abs(v); }
    peak = Math.max(p, peak * 0.9);
    out && out.postMessage(f, [f.buffer]);
  };
  ws.onclose = () => { ws = null; if (open && retry < 20) setTimeout(connect, Math.min(1000 * ++retry, 10000)); };
}
setInterval(() => postMessage({ bytes, peak, ws: ws ? ws.readyState : -1, retry }), 1000);
onmessage = (e) => {
  const m = e.data;
  if (m.port) { out = m.port; url = m.url; }
  if (m.cmd === "open") { open = true; connect(); }
  if (m.cmd === "close") { open = false; if (ws) ws.close(); }
};
`;

export type SeatAudio = {
  setMuted(muted: boolean): void;
  stop(): void;
  /** For testing: bytes received, loudest recent sample, and playback health. */
  stats(): {
    bytes: number;
    peak: number;
    state: string;
    ws: number;
    retry: number;
    failed: string;
    mode: string;
    underruns: number;
    drops: number;
    fillMs: number;
  };
};

/** Fallback for pages without AudioWorklet (plain-http addresses, old browsers): the same buffer
 *  driven by a ScriptProcessorNode on the main thread, fed by a WebSocket on the main thread. */
function scriptProcessorPlayer(ctx: AudioContext, target: number, max: number) {
  const buf = new Float32Array(1 << 17);
  const mask = buf.length - 1;
  const step = RATE / ctx.sampleRate;
  let r = 0, w = 0, n = 0, frac = 0, playing = false;
  const node = ctx.createScriptProcessor(2048, 0, 2);
  node.onaudioprocess = (e) => {
    const ch = e.outputBuffer.getChannelData(0);
    if (!playing && n >= target) playing = true;
    for (let i = 0; i < ch.length; i++) {
      if (!playing || n < 2) {
        ch[i] = 0;
        playing = false;
        continue;
      }
      const a = buf[r], b = buf[(r + 1) & mask];
      ch[i] = a + (b - a) * frac;
      frac += step;
      while (frac >= 1) {
        frac -= 1;
        r = (r + 1) & mask;
        n--;
      }
    }
    e.outputBuffer.getChannelData(1).set(ch);
  };
  node.connect(ctx.destination);
  return (d: Float32Array) => {
    for (let i = 0; i < d.length; i++) {
      buf[w] = d[i];
      w = (w + 1) & mask;
    }
    n = Math.min(n + d.length, buf.length);
    if (n > max) {
      const drop = n - target;
      r = (r + drop) & mask;
      n -= drop;
    }
  };
}

export function startSeatAudio(url: string, initiallyMuted: boolean): SeatAudio {
  let ctx: AudioContext | null = null;
  let worker: Worker | null = null;
  let fallbackPush: ((d: Float32Array) => void) | null = null;
  let fallbackWs: WebSocket | null = null;
  let muted = initiallyMuted;
  let stopped = false;
  let failed = "";
  const s = { bytes: 0, peak: 0, ws: -1, retry: 0, underruns: 0, drops: 0, fillMs: 0 };

  async function setup() {
    try {
      ctx = new AudioContext({ sampleRate: RATE, latencyHint: "interactive" });
    } catch {
      ctx = new AudioContext({ latencyHint: "interactive" }); // the worklet resamples
    }
    const target = Math.round((RATE * TARGET_MS) / 1000);
    const max = Math.round((RATE * MAX_MS) / 1000);
    if (!ctx.audioWorklet) {
      fallbackPush = scriptProcessorPlayer(ctx, target, max);
      return;
    }
    const workletUrl = URL.createObjectURL(new Blob([WORKLET], { type: "text/javascript" }));
    await ctx.audioWorklet.addModule(workletUrl);
    URL.revokeObjectURL(workletUrl);
    const node = new AudioWorkletNode(ctx, "seat-audio", {
      numberOfInputs: 0,
      outputChannelCount: [2],
      processorOptions: { step: RATE / ctx.sampleRate, target, max },
    });
    node.connect(ctx.destination);
    node.port.onmessage = (e) => Object.assign(s, e.data);

    // Worker → worklet directly, over a MessageChannel.
    const channel = new MessageChannel();
    node.port.postMessage({ port: channel.port1 }, [channel.port1]);
    const workerUrl = URL.createObjectURL(new Blob([WORKER], { type: "text/javascript" }));
    worker = new Worker(workerUrl);
    URL.revokeObjectURL(workerUrl);
    worker.onmessage = (e) => Object.assign(s, e.data);
    worker.postMessage({ port: channel.port2, url }, [channel.port2]);
  }

  function open() {
    if (stopped || muted) return;
    if (worker) worker.postMessage({ cmd: "open" });
    else if (fallbackPush && !fallbackWs) openFallbackSocket();
  }

  function close() {
    if (worker) worker.postMessage({ cmd: "close" });
    fallbackWs?.close();
  }

  // Fallback path only: WebSocket on the main thread.
  const ULAW = new Float32Array(256);
  for (let i = 0; i < 256; i++) {
    const u = ~i & 0xff;
    let t = ((u & 0x0f) << 3) + 0x84;
    t <<= (u & 0x70) >> 4;
    ULAW[i] = (u & 0x80 ? 0x84 - t : t - 0x84) / 32768;
  }
  function openFallbackSocket() {
    const ws = new WebSocket(url);
    fallbackWs = ws;
    ws.binaryType = "arraybuffer";
    ws.onmessage = (e) => {
      const data = new Uint8Array(e.data as ArrayBuffer);
      s.bytes += data.length;
      const f = new Float32Array(data.length);
      for (let i = 0; i < data.length; i++) f[i] = ULAW[data[i]];
      fallbackPush?.(f);
    };
    ws.onclose = () => {
      fallbackWs = null;
      if (!stopped && !muted && s.retry < 20) setTimeout(openFallbackSocket, Math.min(1000 * ++s.retry, 10_000));
    };
  }

  // Browsers only allow sound after the player interacts with the page.
  const unlock = () => void ctx?.resume();
  for (const ev of ["pointerdown", "keydown", "touchend"]) window.addEventListener(ev, unlock, { capture: true });

  void setup()
    .then(() => {
      if (!muted) void ctx!.resume();
      open();
    })
    .catch((e: Error) => {
      failed = e.message || String(e);
      console.warn("Game sound unavailable:", e);
    });

  return {
    setMuted(m) {
      muted = m;
      if (m) {
        close();
        void ctx?.suspend();
      } else {
        void ctx?.resume();
        open();
      }
    },
    stop() {
      stopped = true;
      close();
      worker?.terminate();
      void ctx?.close();
    },
    stats: () => ({
      ...s,
      state: ctx?.state ?? "none",
      failed,
      mode: ctx ? (worker ? "worklet+worker" : "fallback") : "none",
    }),
  };
}
