/**
 * Client for the always-on wake word that runs in the Jarvis server.
 *
 * The server owns the microphone for wake-word listening (a tiny CPU model,
 * no Whisper until "Jarvis" is heard), so it works with this tab in the
 * background. The page only reacts to its events and tells it when Jarvis is
 * speaking (so Jarvis's own voice cannot wake it).
 */
import { create } from 'zustand';

export type ServerWakeState = 'off' | 'listening' | 'awake' | 'transcribing' | 'error';

export interface WakeEvent {
  type: 'state' | 'wake' | 'command' | 'unheard' | 'level' | 'server_turn' | 'server_reply';
  id?: string;
  reply?: string;
  phase?: string;
  state?: ServerWakeState;
  reason?: string;
  text?: string;
  raw?: string;
  score?: number;
  v?: number;
  error?: string;
}

export const useServerWake = create<{
  connected: boolean;
  /** The server has a wake listener at all (decided once, not per connection blip). */
  available: boolean;
  /** /v1/wake/status has answered (until then, nobody may open a browser mic). */
  checked: boolean;
  state: ServerWakeState;
  level: number;
  error: string;
}>(() => ({ connected: false, available: false, checked: false, state: 'off', level: 0, error: '' }));

// Ask once whether the server can listen; a dropped stream later must NOT
// switch the page back to in-browser listening (that fought for the mic).
if (typeof window !== 'undefined') {
  const check = (attempt: number) => {
    fetch('/v1/wake/status').then((r) => (r.ok ? r.json() : null)).then((j) => {
      useServerWake.setState({ available: Boolean(j?.available), checked: true });
    }).catch(() => {
      // Server still starting: try again rather than falling back to the browser mic.
      if (attempt < 20) setTimeout(() => check(attempt + 1), 1500);
      else useServerWake.setState({ checked: true });
    });
  };
  check(0);
}

const HEADERS = { 'Content-Type': 'application/json', 'X-Jarvis-Action': 'wake' };

export async function wakePost(path: 'speaking' | 'listen' | 'cancel' | 'config', body: object = {}): Promise<boolean> {
  try {
    const r = await fetch(`/v1/wake/${path}`, { method: 'POST', headers: HEADERS, body: JSON.stringify(body) });
    return r.ok;
  } catch {
    return false;
  }
}

/** Claim a heard command. False = the server is already handling it itself. */
export async function claimCommand(id: string | undefined): Promise<boolean> {
  if (!id) return true; // older server: no handshake
  try {
    const r = await fetch('/v1/wake/ack', { method: 'POST', headers: HEADERS, body: JSON.stringify({ id }) });
    if (!r.ok) return r.status === 404; // no ack route -> old server -> take it
    return Boolean((await r.json()).ok);
  } catch {
    return false;
  }
}

/** True when the server listener is connected and running. */
export function serverWakeActive(): boolean {
  const s = useServerWake.getState();
  return s.available && s.state !== 'off';
}

type Listener = (e: WakeEvent) => void;
const listeners = new Set<Listener>();
let source: EventSource | null = null;
let retry: ReturnType<typeof setTimeout> | null = null;

function connect(): void {
  if (source || typeof EventSource === 'undefined') return;
  const es = new EventSource('/v1/wake/events');
  source = es;
  es.onopen = () => useServerWake.setState({ connected: true, available: true, error: '' });
  es.onmessage = (msg) => {
    let ev: WakeEvent;
    try {
      ev = JSON.parse(msg.data);
    } catch {
      return;
    }
    if (ev.type === 'level') {
      useServerWake.setState({ level: ev.v ?? 0 });
      return;
    }
    if (ev.type === 'state' && ev.state) {
      useServerWake.setState({ state: ev.state, error: ev.error ?? '' });
    }
    listeners.forEach((l) => l(ev));
  };
  es.onerror = () => {
    // Let EventSource reconnect by itself (server sends `retry: 2000`); its
    // native retry isn't throttled like timers in background tabs are.
    useServerWake.setState({ connected: false });
    if (es.readyState === EventSource.CLOSED) {
      // Fatal (e.g. 503): rebuild, with a timer as the last resort.
      source = null;
      if (!retry) retry = setTimeout(() => { retry = null; if (listeners.size) connect(); }, 3000);
    }
  };
}

/** Subscribe to wake events; the stream opens with the first subscriber. */
export function onWakeEvent(fn: Listener): () => void {
  listeners.add(fn);
  connect();
  return () => {
    listeners.delete(fn);
    if (!listeners.size && source) {
      source.close();
      source = null;
      useServerWake.setState({ connected: false });
    }
  };
}
