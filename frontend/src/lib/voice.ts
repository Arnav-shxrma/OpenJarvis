import { create } from 'zustand';

/**
 * "Jarvis" plus the ways speech-to-text tends to mishear it, optionally led by
 * "hey"/"ok". Whisper is also biased toward "Jarvis" via hotwords, so the
 * misspellings are a safety net rather than the main path.
 */
export const WAKE_RE =
  /\b(?:(?:hey|hi|ok|okay|yo)[\s,]+)?(?:jarvis|jarvas|javis|javas|jervis|jarves|jarvus|jarviss|charvis|jarbis)\b[\s,.!?:;-]*/i;

function editDistance(a: string, b: string): number {
  const dp = Array.from({ length: a.length + 1 }, (_, i) => [i, ...Array(b.length).fill(0)]);
  for (let j = 1; j <= b.length; j++) dp[0][j] = j;
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      dp[i][j] = Math.min(dp[i - 1][j] + 1, dp[i][j - 1] + 1,
        dp[i - 1][j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    }
  }
  return dp[a.length][b.length];
}

/** A word that sounds like "jarvis" (Jervis, Garvis, Charvis...), not just any word. */
function soundsLikeJarvis(word: string): boolean {
  const w = word.toLowerCase().replace(/[^a-z]/g, '');
  if (w.length < 5 || w.length > 8 || !/^[jgcdy]/.test(w)) return false;
  return editDistance(w, 'jarvis') <= 2;
}

/**
 * Find the wake word in a transcript and return the request that goes with
 * it ("Jarvis, what's the time" -> "what's the time"), or null if the user
 * wasn't talking to Jarvis. Accepts close mishearings, and a name split in
 * two ("jar vis").
 */
export function findWake(text: string): { command: string } | null {
  const exact = text.match(WAKE_RE);
  if (exact) return { command: cleanCommand(text.replace(exact[0], ' ')) };
  const words = text.split(/\s+/);
  for (let i = 0; i < words.length; i++) {
    const one = words[i];
    const two = i + 1 < words.length ? words[i] + words[i + 1] : '';
    const span = soundsLikeJarvis(one) ? 1 : (two && soundsLikeJarvis(two) ? 2 : 0);
    if (!span) continue;
    let start = i;
    if (start > 0 && /^(hey|hi|ok|okay|yo)[,.!]?$/i.test(words[start - 1])) start -= 1;
    const rest = [...words.slice(0, start), ...words.slice(i + span)].join(' ');
    return { command: cleanCommand(rest) };
  }
  return null;
}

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
export const useVoiceCaption = create<{ heard: string; heardAt: number; overheard: string; overheardAt: number }>(() => ({
  heard: '',
  heardAt: 0,
  /** Last thing the wake listener picked up that wasn't addressed to Jarvis. */
  overheard: '',
  overheardAt: 0,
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
