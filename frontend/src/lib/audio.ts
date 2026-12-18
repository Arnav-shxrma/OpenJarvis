/**
 * One AudioContext for the whole app, shared by the microphone analyser and
 * Jarvis's voice.
 *
 * Why: Chrome blocks sound from a page the user hasn't clicked on. But a
 * context that is already running -- which happens while the microphone is
 * live, e.g. during wake-word listening -- may keep playing. Playing replies
 * through that same context means hands-free use ("Jarvis, ...") is audible
 * even if the page was never clicked.
 */
let ctx: AudioContext | null = null;

export function getAudioContext(): AudioContext | null {
  if (ctx) return ctx;
  const AC = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AC) return null;
  ctx = new AC();
  return ctx;
}

/** Try to get the shared context running; resolves to whether it is. */
export async function ensureAudioRunning(): Promise<boolean> {
  const c = getAudioContext();
  if (!c) return false;
  if (c.state === 'running') return true;
  try {
    await Promise.race([c.resume(), new Promise((r) => setTimeout(r, 300))]);
  } catch {
    // ignored: reported through the returned state
  }
  // Re-read: TypeScript narrowed `state` above, but resume() changes it.
  return (c.state as AudioContextState) === 'running';
}

// Any click or key press unlocks audio for the rest of the session.
if (typeof window !== 'undefined') {
  const unlock = () => { void ensureAudioRunning(); };
  window.addEventListener('pointerdown', unlock, { capture: true });
  window.addEventListener('keydown', unlock, { capture: true });
}
