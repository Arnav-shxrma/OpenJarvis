import { useAppStore } from '../../lib/store';
import { useTtsLevel } from '../../lib/tts';
import { useMicLevel } from '../../hooks/useSpeech';
import { useServerWake } from '../../lib/wakeServer';
import { useVoiceCaption } from '../../lib/voice';
import { stripThinkTags, toSpeakableText } from '../../lib/message-text';
import { JarvisCore, useCoreMode, type CoreMode } from './JarvisCore';
import { ActivityPanel, SystemPanel } from './HudPanels';

const MODE_COLOR: Record<CoreMode, string> = {
  standby: '34, 211, 238',
  listening: '56, 189, 248',
  transcribing: '167, 139, 250',
  thinking: '245, 158, 11',
  speaking: '34, 211, 238',
};

function clip(text: string, max: number): string {
  const t = text.trim();
  return t.length > max ? '…' + t.slice(t.length - max).replace(/^\S*\s/, '') : t;
}

interface ReactorViewProps {
  onListen?: () => void;
}

/**
 * Full-screen J.A.R.V.I.S. mode: the reactor fills the view, the whole screen
 * glows in the colour of what Jarvis is doing, and only the latest exchange is
 * shown as captions. The transcript is still saved and reachable via chat view.
 */
export function ReactorView({ onListen }: ReactorViewProps) {
  const mode = useCoreMode();
  const browserMic = useMicLevel((s) => s.level);
  const serverMic = useServerWake((s) => s.level);
  const micLevel = Math.max(browserMic, serverMic);
  const ttsLevel = useTtsLevel((s) => s.level);
  const messages = useAppStore((s) => s.messages);
  const activeId = useAppStore((s) => s.activeId);
  const stream = useAppStore((s) => s.streamState);
  const wakeWord = useAppStore((s) => s.settings.wakeWord);
  const speechEnabled = useAppStore((s) => s.settings.speechEnabled);
  const heard = useVoiceCaption((s) => s.heard);
  const overheard = useVoiceCaption((s) => s.overheard);
  const overheardAt = useVoiceCaption((s) => s.overheardAt);
  const showOverheard = overheard && Date.now() - overheardAt < 8000 && mode === 'standby';

  const lastUser = [...messages].reverse().find((m) => m.role === 'user');
  const lastAssistant = [...messages].reverse().find((m) => m.role === 'assistant');
  const live = stream.isStreaming && stream.conversationId === activeId;
  const reply = live ? stream.content : lastAssistant?.content ?? '';
  const replyText = clip(toSpeakableText(stripThinkTags(reply)) || '', 280);
  const youText = clip(mode === 'listening' ? '' : (lastUser?.content ?? heard), 160);

  const energy = mode === 'listening' ? micLevel : mode === 'speaking' ? ttsLevel : mode === 'thinking' ? 0.35 : 0.12;
  const rgb = MODE_COLOR[mode];
  const size = 'min(54vh, 46vw, 440px)';

  const hint = !speechEnabled
    ? 'Turn on Speech-to-Text in Settings to talk to Jarvis'
    : wakeWord
      ? 'Say “Jarvis” and your request · or tap the core · Esc to stop'
      : 'Tap the core to speak · Esc to stop';

  return (
    <div
      className="reactor-view"
      style={{
        ['--rv-rgb' as string]: rgb,
        ['--rv-energy' as string]: String(0.35 + energy * 0.9),
      }}
    >
      <div className="reactor-view__glow" aria-hidden="true" />
      <div className="reactor-view__rings" aria-hidden="true" />
      <SystemPanel />
      <ActivityPanel />

      <div className="reactor-view__stage">
        <div className="reactor-view__core" style={{ width: size, height: size }}>
          <ReactorSizedCore onListen={speechEnabled ? onListen : undefined} />
        </div>

        <div className="reactor-view__captions" aria-live="polite">
          {youText && mode !== 'listening' && (
            <p className="reactor-caption reactor-caption--you">
              <span>YOU</span>{youText}
            </p>
          )}
          {mode === 'listening' && (
            <p className="reactor-caption reactor-caption--you"><span>YOU</span>…</p>
          )}
          {replyText && mode !== 'listening' && (
            <p className="reactor-caption reactor-caption--jarvis">
              <span>JARVIS</span>{replyText}
            </p>
          )}
        </div>

        {showOverheard && (
          <p className="reactor-view__overheard">heard “{clip(overheard, 90)}” · not for me</p>
        )}
        <p className="jarvis-subtitle reactor-view__hint">{hint}</p>
      </div>
    </div>
  );
}

/** The core scaled to fill its box (JarvisCore takes a pixel size). */
function ReactorSizedCore({ onListen }: { onListen?: () => void }) {
  return (
    <div className="reactor-view__core-inner">
      <JarvisCore size={440} onClick={onListen} />
    </div>
  );
}
