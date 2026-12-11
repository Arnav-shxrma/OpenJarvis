import { useState } from 'react';
import { createPortal } from 'react-dom';
import { Power } from 'lucide-react';
import { apiFetch } from '../lib/api';
import { useTtsStore } from '../lib/tts';

/**
 * Shuts the whole Jarvis stack down (UI, server, model engine) in one click,
 * then shows an "offline" screen since the page has nothing left to talk to.
 */
export function ShutdownButton() {
  const [phase, setPhase] = useState<'idle' | 'stopping' | 'offline' | 'error'>('idle');
  const [message, setMessage] = useState('');

  const shutdown = async () => {
    if (phase === 'stopping') return;
    setPhase('stopping');
    useTtsStore.getState().stop();
    window.dispatchEvent(new CustomEvent('jarvis-shutdown'));
    try {
      const res = await apiFetch('/v1/system/shutdown', {
        method: 'POST',
        headers: { 'X-Jarvis-Action': 'shutdown' },
      });
      if (!res.ok) {
        let detail = '';
        try { detail = (await res.json()).detail ?? ''; } catch { /* not json */ }
        throw new Error(detail || `Shutdown failed (${res.status})`);
      }
      setPhase('offline');
      // Works only if the tab was opened by a script; otherwise the overlay stays.
      setTimeout(() => window.close(), 2500);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : String(err));
      setPhase('error');
    }
  };

  return (
    <>
      <button
        type="button"
        className="shutdown-btn"
        onClick={shutdown}
        disabled={phase === 'stopping'}
        title="Shut Jarvis down completely (model, server and this interface)"
      >
        <Power size={12} />
        {phase === 'stopping' ? 'Shutting down…' : 'Shut down'}
      </button>
      {(phase === 'offline' || phase === 'error') && createPortal(
        <div className="shutdown-overlay">
          <div className="shutdown-overlay__ring" />
          {phase === 'offline' ? (
            <>
              <h2 className="jarvis-title">OFFLINE</h2>
              <p className="jarvis-subtitle">Jarvis has shut down and released the GPU. You can close this tab.</p>
              <p className="jarvis-subtitle" style={{ opacity: 0.6 }}>Use “Start Jarvis” on your desktop to bring it back.</p>
            </>
          ) : (
            <>
              <h2 className="jarvis-title" style={{ color: 'var(--color-error)' }}>SHUTDOWN FAILED</h2>
              <p className="jarvis-subtitle">{message}</p>
              <p className="jarvis-subtitle" style={{ opacity: 0.6 }}>Use “Stop Jarvis” on your desktop instead.</p>
              <button type="button" className="view-toggle" onClick={() => setPhase('idle')}>Dismiss</button>
            </>
          )}
        </div>,
        document.body,
      )}
    </>
  );
}
