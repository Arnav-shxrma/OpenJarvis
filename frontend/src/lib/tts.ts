import { create } from 'zustand';
import { synthesizeSpeech, fetchTtsHealth } from './api';
import { toSpeakableText } from './message-text';
import { getAudioContext, ensureAudioRunning } from './audio';

export type TtsState = 'idle' | 'loading' | 'speaking';

/**
 * Voice output is a single shared resource: one utterance at a time, for the
 * whole app. The state lives in one store rather than per component, because a
 * per-component hook would give every message its own audio element -- two
 * replies would then talk over each other, and autoplay would make that the
 * normal case rather than the exception.
 */
interface TtsStore {
  state: TtsState;
  /** id of the message currently loading or speaking, if any. */
  speakingId: string | null;
  error: string | null;
  /** Message whose read-aloud attempt failed, if any. */
  errorId: string | null;
  /** null until the health probe has answered. */
  available: boolean | null;
  /** Last message spoken by autoplay, so a re-render never repeats it. */
  autoSpokenId: string | null;
  speak: (id: string, text: string) => Promise<void>;
  stop: () => void;
  ensureHealth: () => Promise<void>;
  markAutoSpoken: (id: string) => void;
}

// Playback handles are not render state -- keeping them out of the store avoids
// re-rendering every subscriber when an audio element is swapped.
let audio: HTMLAudioElement | null = null;
let objectUrl: string | null = null;
let controller: AbortController | null = null;
let token = 0;
let healthProbe: Promise<void> | null = null;

/** Loudness (0..1) of the reply being spoken, for the reactor HUD. */
export const useTtsLevel = create<{ level: number }>(() => ({ level: 0 }));

let levelTimer: ReturnType<typeof setInterval> | null = null;
let bufferSource: AudioBufferSourceNode | null = null;

function startLevelMeter(analyser: AnalyserNode): void {
  const buf = new Float32Array(analyser.fftSize);
  if (levelTimer) clearInterval(levelTimer);
  levelTimer = setInterval(() => {
    analyser.getFloatTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
    useTtsLevel.setState({ level: Math.min(1, Math.sqrt(sum / buf.length) * 5) });
  }, 50);
}

function detachLevelMeter(): void {
  if (levelTimer) {
    clearInterval(levelTimer);
    levelTimer = null;
  }
  useTtsLevel.setState({ level: 0 });
}

/**
 * Play a reply through the shared (already running) AudioContext. Returns a
 * promise that resolves when playback ends, or null if Web Audio can't be
 * used right now (caller falls back to an <audio> element).
 */
async function playViaWebAudio(blob: Blob): Promise<{ ended: Promise<void> } | null> {
  if (!(await ensureAudioRunning())) return null;
  const ctx = getAudioContext();
  if (!ctx) return null;
  const data = await blob.arrayBuffer();
  const decoded = await ctx.decodeAudioData(data);
  const src = ctx.createBufferSource();
  src.buffer = decoded;
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 512;
  src.connect(analyser);
  analyser.connect(ctx.destination);
  bufferSource = src;
  startLevelMeter(analyser);
  const ended = new Promise<void>((resolve) => {
    src.onended = () => resolve();
  });
  src.start();
  // Wrapped in an object: returning the bare promise from an async function
  // would make callers wait for playback to END instead of start.
  return { ended };
}

/** Only a stream ending in the active conversation may trigger autoplay. */
export function shouldAutoplayFinishedReply(
  previousStreamingConversationId: string | null,
  activeId: string | null,
  streamIsActive: boolean,
  lastMessage: { id: string; role: string } | undefined,
  autoSpokenId: string | null,
): boolean {
  return previousStreamingConversationId !== null
    && previousStreamingConversationId === activeId
    && !streamIsActive
    && lastMessage !== undefined
    && lastMessage.role === 'assistant'
    && lastMessage.id !== autoSpokenId;
}

function teardown(): void {
  detachLevelMeter();
  if (bufferSource) {
    bufferSource.onended = null;
    try { bufferSource.stop(); } catch { /* not started */ }
    try { bufferSource.disconnect(); } catch { /* already gone */ }
    bufferSource = null;
  }
  if (audio) {
    // Detach first: clearing src re-runs the media load algorithm, which fails
    // on an empty source and dispatches an `error` event. With the handler
    // still attached that surfaces as a bogus "Playback failed" after every
    // successful utterance.
    audio.onended = null;
    audio.onerror = null;
    audio.pause();
    audio.src = '';
    audio = null;
  }
  if (objectUrl) {
    URL.revokeObjectURL(objectUrl);
    objectUrl = null;
  }
  if (controller) {
    controller.abort();
    controller = null;
  }
}

export const useTtsStore = create<TtsStore>((set, get) => ({
  state: 'idle',
  speakingId: null,
  error: null,
  errorId: null,
  available: null,
  autoSpokenId: null,

  ensureHealth: () => {
    if (healthProbe) return healthProbe;
    healthProbe = fetchTtsHealth()
      .then((health) => {
        set({ available: health.available });
        if (!health.available) healthProbe = null;
      })
      .catch(() => {
        set({ available: false });
        healthProbe = null;
      });
    return healthProbe;
  },

  markAutoSpoken: (id: string) => set({ autoSpokenId: id }),

  speak: async (id: string, text: string) => {
    const trimmed = toSpeakableText(text);
    if (!trimmed) return;

    // Bump before teardown so a synthesis still in flight is both aborted and
    // fenced off by the token, even if the abort loses the race.
    token += 1;
    const mine = token;
    teardown();
    set({ state: 'loading', speakingId: id, error: null, errorId: null });

    const ac = new AbortController();
    controller = ac;

    try {
      const blob = await synthesizeSpeech(trimmed, { signal: ac.signal });
      if (mine !== token) return;

      // Preferred: the shared Web Audio context (audible even when the page
      // was never clicked, as long as the mic has been running).
      const playback = await playViaWebAudio(blob).catch(() => null);
      if (mine !== token) return;
      if (playback) {
        set({ state: 'speaking', speakingId: id });
        await playback.ended;
        if (mine !== token) return;
        teardown();
        set({ state: 'idle', speakingId: null });
        return;
      }

      // Fallback: a plain <audio> element.
      const url = URL.createObjectURL(blob);
      objectUrl = url;
      const el = new Audio(url);
      audio = el;

      el.onended = () => {
        if (mine !== token) return;
        teardown();
        set({ state: 'idle', speakingId: null });
      };
      el.onerror = () => {
        if (mine !== token) return;
        teardown();
        set({ state: 'idle', speakingId: null, error: 'Playback failed', errorId: id });
      };

      await el.play();
      if (mine === token) set({ state: 'speaking', speakingId: id });
    } catch (err) {
      if (mine !== token) return;
      if (err instanceof DOMException && err.name === 'AbortError') return;
      teardown();
      if (err instanceof DOMException && err.name === 'NotAllowedError') {
        // Chrome blocked sound because the page was never clicked.
        set({
          state: 'idle',
          speakingId: null,
          error: 'Click anywhere on the page once to let Jarvis speak',
          errorId: id,
        });
        return;
      }
      set({
        state: 'idle',
        speakingId: null,
        error: err instanceof Error ? err.message : 'Speech synthesis failed',
        errorId: id,
      });
    }
  },

  stop: () => {
    token += 1;
    teardown();
    set({ state: 'idle', speakingId: null, error: null, errorId: null });
  },
}));

/** Test seam: reset module-level playback handles between cases. */
export function __resetTtsForTests(): void {
  teardown();
  token = 0;
  healthProbe = null;
  useTtsStore.setState({
    state: 'idle',
    speakingId: null,
    error: null,
    errorId: null,
    available: null,
    autoSpokenId: null,
  });
}
