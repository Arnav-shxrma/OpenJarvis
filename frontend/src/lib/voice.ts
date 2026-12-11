import { create } from 'zustand';

/**
 * "Jarvis" plus the ways speech-to-text tends to mishear it, optionally led by
 * "hey"/"ok". Whisper is also biased toward "Jarvis" via hotwords, so the
 * misspellings are a safety net rather than the main path.
 */
export const WAKE_RE =
  /\b(?:(?:hey|hi|ok|okay|yo)[\s,]+)?(?:jarvis|jarvas|javis|javas|jervis|jarves|jarvus|jarviss|charvis|jarbis)\b[\s,.!?:;-]*/i;

/** Tidy the words left after removing the wake word. */
export function cleanCommand(text: string): string {
  return text
    .replace(/\s+/g, ' ')
    .replace(/^[\s,.!?:;-]+/, '')
    .replace(/\s+([,.!?])/g, '$1')
    .replace(/[\s,;:-]+$/, '')
    .trim();
}

/** What the user last said, for the reactor view's captions. */
export const useVoiceCaption = create<{ heard: string; heardAt: number }>(() => ({
  heard: '',
  heardAt: 0,
}));

/** Short two-tone "I'm listening" chime, synthesised locally. */
export function playChime(): void {
  try {
    const AC = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AC) return;
    const ctx = new AC();
    const now = ctx.currentTime;
    [880, 1320].forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.value = freq;
      const t = now + i * 0.09;
      gain.gain.setValueAtTime(0, t);
      gain.gain.linearRampToValueAtTime(0.12, t + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.18);
      osc.connect(gain).connect(ctx.destination);
      osc.start(t);
      osc.stop(t + 0.2);
    });
    setTimeout(() => { void ctx.close().catch(() => {}); }, 600);
  } catch {
    // purely cosmetic
  }
}
