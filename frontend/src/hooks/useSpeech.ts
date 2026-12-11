import { useState, useCallback, useRef, useEffect } from 'react';
import { create } from 'zustand';
import { transcribeAudio, fetchSpeechHealth } from '../lib/api';

export type SpeechState = 'idle' | 'recording' | 'transcribing';

/**
 * Live microphone level (0..1) shared with the HUD, so the reactor core can
 * react to the user's voice. Kept outside React state of the hook so only the
 * HUD subscribes to the ~30 Hz updates.
 */
export const useMicLevel = create<{ level: number; state: SpeechState }>(() => ({
  level: 0,
  state: 'idle',
}));

/** Voice-activity detection tuning. */
const VAD = {
  /** RMS above this counts as speech. */
  speechThreshold: 0.035,
  /** Silence after speech that ends the utterance. */
  endSilenceMs: 1300,
  /** Give up if the user never starts talking. */
  noSpeechTimeoutMs: 8000,
  /** Hard cap on one utterance. */
  maxUtteranceMs: 45000,
  tickMs: 50,
};

export interface StartRecordingOptions {
  /**
   * Called once the user has spoken and then gone quiet. When `heardSpeech` is
   * false the user never said anything before the no-speech timeout.
   */
  onAutoStop?: (heardSpeech: boolean) => void;
}

export function useSpeech() {
  const [state, setStateRaw] = useState<SpeechState>('idle');
  const [error, setError] = useState<string | null>(null);
  const [available, setAvailable] = useState(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const streamRef = useRef<MediaStream | null>(null);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const vadTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const heardSpeechRef = useRef(false);

  const setState = useCallback((s: SpeechState) => {
    setStateRaw(s);
    useMicLevel.setState({ state: s, ...(s !== 'recording' ? { level: 0 } : {}) });
  }, []);

  // Check if speech backend is available on mount
  useEffect(() => {
    fetchSpeechHealth()
      .then((health) => setAvailable(health.available))
      .catch(() => setAvailable(false));
  }, []);

  const stopVad = useCallback(() => {
    if (vadTimerRef.current) {
      clearInterval(vadTimerRef.current);
      vadTimerRef.current = null;
    }
    if (audioCtxRef.current) {
      void audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    useMicLevel.setState({ level: 0 });
  }, []);

  const releaseMic = useCallback(() => {
    stopVad();
    streamRef.current?.getTracks().forEach((track) => track.stop());
    streamRef.current = null;
  }, [stopVad]);

  // Never leave the microphone open when the chat unmounts.
  useEffect(() => () => {
    const rec = mediaRecorderRef.current;
    if (rec && rec.state === 'recording') {
      rec.onstop = null;
      rec.stop();
    }
    releaseMic();
    useMicLevel.setState({ level: 0, state: 'idle' });
  }, [releaseMic]);

  const startVad = useCallback((stream: MediaStream, onAutoStop?: (heard: boolean) => void) => {
    const AC = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AC) return;
    const ctx = new AC();
    audioCtxRef.current = ctx;
    const source = ctx.createMediaStreamSource(stream);
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
    const buf = new Float32Array(analyser.fftSize);

    const startedAt = Date.now();
    let lastVoiceAt = 0;
    let fired = false;
    heardSpeechRef.current = false;

    vadTimerRef.current = setInterval(() => {
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      useMicLevel.setState({ level: Math.min(1, rms * 8) });

      const now = Date.now();
      if (rms > VAD.speechThreshold) {
        heardSpeechRef.current = true;
        lastVoiceAt = now;
      }
      if (fired || !onAutoStop) return;

      const endOfUtterance = heardSpeechRef.current && now - lastVoiceAt > VAD.endSilenceMs;
      const noSpeech = !heardSpeechRef.current && now - startedAt > VAD.noSpeechTimeoutMs;
      const tooLong = now - startedAt > VAD.maxUtteranceMs;
      if (endOfUtterance || noSpeech || tooLong) {
        fired = true;
        onAutoStop(heardSpeechRef.current);
      }
    }, VAD.tickMs);
  }, []);

  const startRecording = useCallback(async (opts: StartRecordingOptions = {}): Promise<void> => {
    setError(null);

    if (!navigator.mediaDevices?.getUserMedia) {
      setError('Microphone not supported in this browser');
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      streamRef.current = stream;

      const recorder = new MediaRecorder(stream);
      chunksRef.current = [];

      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) chunksRef.current.push(e.data);
      };

      recorder.start();
      mediaRecorderRef.current = recorder;
      setState('recording');
      startVad(stream, opts.onAutoStop);
    } catch {
      releaseMic();
      setError('Microphone access denied');
      setState('idle');
    }
  }, [releaseMic, setState, startVad]);

  /** Stop and throw the recording away (no transcription). */
  const cancelRecording = useCallback(() => {
    const recorder = mediaRecorderRef.current;
    if (recorder && recorder.state === 'recording') {
      recorder.onstop = null;
      recorder.stop();
    }
    chunksRef.current = [];
    releaseMic();
    setState('idle');
  }, [releaseMic, setState]);

  const stopRecording = useCallback(async (): Promise<string> => {
    return new Promise((resolve, reject) => {
      const recorder = mediaRecorderRef.current;
      if (!recorder || recorder.state !== 'recording') {
        reject(new Error('Not recording'));
        return;
      }

      recorder.onstop = async () => {
        setState('transcribing');
        releaseMic();

        const blob = new Blob(chunksRef.current, { type: recorder.mimeType || 'audio/webm' });
        chunksRef.current = [];

        try {
          const result = await transcribeAudio(blob);
          setState('idle');
          resolve(result.text);
        } catch (err) {
          setState('idle');
          const msg = err instanceof Error ? err.message : 'Transcription failed';
          setError(msg);
          reject(err);
        }
      };

      recorder.stop();
    });
  }, [releaseMic, setState]);

  return {
    state,
    error,
    available,
    startRecording,
    stopRecording,
    cancelRecording,
    isRecording: state === 'recording',
    isTranscribing: state === 'transcribing',
  };
}
