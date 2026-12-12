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
  type: 'state' | 'wake' | 'command' | 'unheard' | 'level';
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
  state: ServerWakeState;
  level: number;
  error: string;
}>(() => ({ connected: false, state: 'off', level: 0, error: '' }));

const HEADERS = { 'Content-Type': 'application/json', 'X-Jarvis-Action': 'wake' };

export async function wakePost(path: 'speaking' | 'listen' | 'cancel' | 'config', body: object = {}): Promise<boolean> {
  try {
    const r = await fetch(`/v1/wake/${path}`, { method: 'POST', headers: HEADERS, body: JSON.stringify(body) });
    return r.ok;
  } catch {
    return false;
  }
}

/** True when the server listener is connected and running. */
export function serverWakeActive(): boolean {
  const s = useServerWake.getState();
  return s.connected && s.state !== 'off';
}

type Listener = (e: WakeEvent) => void;
const listeners = new Set<Listener>();
let source: EventSource | null = null;
let retry: ReturnType<typeof setTimeout> | null = null;

function connect(): void {
  if (source || typeof EventSource === 'undefined') return;
  const es = new EventSource('/v1/wake/events');
  source = es;
  es.onopen = () => useServerWake.setState({ connected: true, error: '' });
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
    // 503 (not available) or server restarting: back off and try again.
    es.close();
    source = null;
    useServerWake.setState({ connected: false, state: 'off' });
    if (!retry) retry = setTimeout(() => { retry = null; if (listeners.size) connect(); }, 5000);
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
