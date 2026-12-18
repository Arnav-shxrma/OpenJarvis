import { useAppStore } from '../../lib/store';
import { useTtsStore, useTtsLevel } from '../../lib/tts';
import { useMicLevel } from '../../hooks/useSpeech';
import { useServerWake } from '../../lib/wakeServer';

export type CoreMode = 'standby' | 'listening' | 'transcribing' | 'thinking' | 'speaking';

const LABELS: Record<CoreMode, string> = {
  standby: 'STANDING BY',
  listening: 'LISTENING',
  transcribing: 'PROCESSING AUDIO',
  thinking: 'THINKING',
  speaking: 'SPEAKING',
};

/** Which state Jarvis is in right now, from mic, stream and voice output. */
export function useCoreMode(): CoreMode {
  const micState = useMicLevel((s) => s.state);
  const purpose = useMicLevel((s) => s.purpose);
  const streaming = useAppStore((s) => s.streamState.isStreaming);
  const tts = useTtsStore((s) => s.state);
  const server = useServerWake((s) => (s.connected ? s.state : 'off'));
  if (server === 'awake') return 'listening';
  if (server === 'transcribing') return 'transcribing';
  // Background wake-word monitoring is still "standing by" to the user.
  if (micState === 'recording' && purpose === 'command') return 'listening';
  if (micState === 'transcribing' && purpose === 'command') return 'transcribing';
  if (streaming || tts === 'loading') return 'thinking';
  if (tts === 'speaking') return 'speaking';
  return 'standby';
}

/** Tick marks around a ring, as an SVG path. */
function ticks(r: number, count: number, len: number): string {
  let d = '';
  for (let i = 0; i < count; i++) {
    const a = (i / count) * Math.PI * 2;
    const x1 = 100 + Math.cos(a) * r;
    const y1 = 100 + Math.sin(a) * r;
    const x2 = 100 + Math.cos(a) * (r - len);
    const y2 = 100 + Math.sin(a) * (r - len);
    d += `M${x1.toFixed(2)} ${y1.toFixed(2)}L${x2.toFixed(2)} ${y2.toFixed(2)}`;
  }
  return d;
}

const TICKS_OUTER = ticks(96, 72, 4);
const TICKS_INNER = ticks(58, 36, 3);

interface JarvisCoreProps {
  size?: number;
  showLabel?: boolean;
  onClick?: () => void;
}

/**
 * The J.A.R.V.I.S. "reactor": layered rotating rings that change speed and
 * colour with Jarvis's state and swell with the user's voice while listening.
 */
export function JarvisCore({ size = 220, showLabel = true, onClick }: JarvisCoreProps) {
  const mode = useCoreMode();
  const browserLevel = useMicLevel((s) => s.level);
  const purpose = useMicLevel((s) => s.purpose);
  const micState = useMicLevel((s) => s.state);
  const needsGesture = useMicLevel((s) => s.needsGesture);
  const ttsLevel = useTtsLevel((s) => s.level);
  const server = useServerWake((s) => (s.connected ? s.state : 'off'));
  const serverLevel = useServerWake((s) => s.level);
  const serverOn = server !== 'off';
  const level = serverOn && micState === 'idle' ? serverLevel : browserLevel;
  const waitingForWake = mode === 'standby'
    && ((micState !== 'idle' && purpose === 'wake') || server === 'listening');
  const scale = mode === 'listening' ? 1 + level * 0.35
    : mode === 'speaking' ? 1 + ttsLevel * 0.3
    : waitingForWake ? 1 + level * 0.12
    : 1;
  const label = needsGesture ? 'CLICK ANYWHERE TO ACTIVATE'
    : server === 'error' ? 'MICROPHONE UNAVAILABLE'
    : waitingForWake ? 'SAY “JARVIS”'
    : LABELS[mode];

  return (
    <div className={`jarvis-core jarvis-core--${mode}`} style={{ width: size }}>
      <button
        type="button"
        className="jarvis-core__disc"
        onClick={onClick}
        disabled={!onClick}
        title={onClick ? 'Talk to Jarvis' : undefined}
        aria-label={`Jarvis: ${label.toLowerCase()}`}
        style={{ width: size, height: size }}
      >
        <svg viewBox="0 0 200 200" width={size} height={size} aria-hidden="true">
          <defs>
            <radialGradient id="jc-glow" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="var(--jc-core)" stopOpacity="0.95" />
              <stop offset="35%" stopColor="var(--jc-color)" stopOpacity="0.55" />
              <stop offset="70%" stopColor="var(--jc-color)" stopOpacity="0.08" />
              <stop offset="100%" stopColor="var(--jc-color)" stopOpacity="0" />
            </radialGradient>
          </defs>

          <g className="jc-ring jc-ring--ticks">
            <path d={TICKS_OUTER} stroke="var(--jc-color)" strokeWidth="1" opacity="0.55" />
          </g>
          <g className="jc-ring jc-ring--a">
            <circle cx="100" cy="100" r="86" fill="none" stroke="var(--jc-color)" strokeWidth="2"
              strokeDasharray="60 18 8 18" opacity="0.8" />
          </g>
          <g className="jc-ring jc-ring--b">
            <circle cx="100" cy="100" r="74" fill="none" stroke="var(--jc-color)" strokeWidth="6"
              strokeDasharray="4 6" opacity="0.45" />
          </g>
          <g className="jc-ring jc-ring--c">
            <circle cx="100" cy="100" r="64" fill="none" stroke="var(--jc-color)" strokeWidth="1.5"
              strokeDasharray="110 40 30 40" opacity="0.9" />
          </g>
          <g className="jc-ring jc-ring--d">
            <path d={TICKS_INNER} stroke="var(--jc-color)" strokeWidth="1.5" opacity="0.7" />
          </g>

          <g style={{ transform: `scale(${scale})`, transformOrigin: '100px 100px', transition: 'transform 80ms linear' }}>
            <circle cx="100" cy="100" r="52" fill="url(#jc-glow)" className="jc-glow" />
            <circle cx="100" cy="100" r="30" fill="none" stroke="var(--jc-color)" strokeWidth="2" opacity="0.9" />
            <circle cx="100" cy="100" r="18" fill="var(--jc-core)" className="jc-heart" />
          </g>
        </svg>
      </button>
      {showLabel && (
        <div className="jarvis-core__label">
          <span className="jarvis-core__dot" />
          {label}
        </div>
      )}
    </div>
  );
}
