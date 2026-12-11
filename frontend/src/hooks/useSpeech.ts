import { useState, useCallback, useRef, useEffect } from 'react';
import { create } from 'zustand';
import { transcribeAudio, fetchSpeechHealth } from '../lib/api';
import { getAudioContext } from '../lib/audio';

export type SpeechState = 'idle' | 'recording' | 'transcribing';
/** 'command' = the user is talking to Jarvis; 'wake' = waiting for "Jarvis". */
export type ListenPurpose = 'command' | 'wake';

/**
 * Live microphone state shared with the HUD so the reactor can react to the
 * user's voice. Kept in a tiny store so only the HUD re-renders at ~20 Hz.
 */
export const useMicLevel = create<{
  level: number;
  state: SpeechState;
  purpose: ListenPurpose;
  /** Chrome keeps audio analysis paused until the user clicks the page once. */
  needsGesture: boolean;
  /** Current speech threshold (adapts to the room's background noise). */
  threshold: number;
}>(() => ({
  threshold: 0.02,
  level: 0,
  state: 'idle',
  purpose: 'command',
  needsGesture: false,
}));

/** Voice-activity detection tuning. */
const VAD = {
  /** Lowest RMS that ever counts as speech (quiet rooms). */
  minThreshold: 0.012,
  /** Highest threshold, however noisy the room. */
  maxThreshold: 0.08,
  /** Speech must be this many times louder than the room's background noise. */
  noiseMultiplier: 2.8,
  /** Silence after speech that ends the utterance. */
  endSilenceMs: 1300,
  /** Default: give up if the user never starts talking. */
  noSpeechTimeoutMs: 8000,
  /** Default hard cap on one utterance. */
  maxUtteranceMs: 45000,
  tickMs: 50,
};

/** Whisper is biased towards these words, so "Jarvis" isn't heard as "Javas". */
const HOTWORDS = 'Jarvis';
const LANGUAGE = 'en';

export interface StartRecordingOptions {
  /**
   * Called once the user has spoken and then gone quiet. When `heardSpeech` is
   * false nobody spoke before the no-speech timeout.
   */
  onAutoStop?: (heardSpeech: boolean) => void;
  noSpeechTimeoutMs?: number;
  maxUtteranceMs?: number;
  purpose?: ListenPurpose;
}

export function useSpeech() {
  const [state, setStateRaw] = useState<SpeechState>('idle');
  const [error, setError] = useState<string | null>(null);
  const [available, setAvailable] = useState(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const streamRef = useRef<MediaStream | null>(null);
  const vadSourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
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
    // The context is shared with voice output, so disconnect -- never close.
    if (vadSourceRef.current) {
      try { vadSourceRef.current.disconnect(); } catch { /* already gone */ }
      vadSourceRef.current = null;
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

  const startVad = useCallback((stream: MediaStream, opts: StartRecordingOptions) => {
    const ctx = getAudioContext();
    if (!ctx) return;

    // Without a click on the page Chrome may start the context suspended, and
    // a suspended analyser only reads silence. A live mic usually lets it run.
    if (ctx.state === 'suspended') {
      void ctx.resume().catch(() => {});
      const arm = () => {
        void ctx.resume().catch(() => {});
        useMicLevel.setState({ needsGesture: false });
      };
      window.addEventListener('pointerdown', arm, { once: true });
      window.addEventListener('keydown', arm, { once: true });
      setTimeout(() => {
        useMicLevel.setState({ needsGesture: ctx.state !== 'running' });
      }, 400);
    } else {
      useMicLevel.setState({ needsGesture: false });
    }

    const source = ctx.createMediaStreamSource(stream);
    vadSourceRef.current = source;
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    source.connect(analyser);
    const buf = new Float32Array(analyser.fftSize);

    const noSpeechTimeout = opts.noSpeechTimeoutMs ?? VAD.noSpeechTimeoutMs;
    const maxUtterance = opts.maxUtteranceMs ?? VAD.maxUtteranceMs;
    let startedAt = Date.now();
    let lastVoiceAt = 0;
    let noiseFloor = 0.01;
    let fired = false;
    heardSpeechRef.current = false;

    vadTimerRef.current = setInterval(() => {
      // Time spent waiting for the user's first click doesn't count.
      if (ctx.state !== 'running') {
        startedAt = Date.now();
        return;
      }
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const rms = Math.sqrt(sum / buf.length);
      useMicLevel.setState({ level: Math.min(1, rms * 8) });

      const now = Date.now();
      // Track the room's background noise: follow quiet moments down at once,
      // drift up only slowly (so speech itself doesn't raise the floor).
      noiseFloor = rms < noiseFloor ? rms : noiseFloor + (rms - noiseFloor) * 0.003;
      const threshold = Math.min(VAD.maxThreshold, Math.max(VAD.minThreshold, noiseFloor * VAD.noiseMultiplier));
      useMicLevel.setState({ threshold });
      if (rms > threshold) {
        heardSpeechRef.current = true;
        lastVoiceAt = now;
      }
      if (fired || !opts.onAutoStop) return;

      const endOfUtterance = heardSpeechRef.current && now - lastVoiceAt > VAD.endSilenceMs;
      const noSpeech = !heardSpeechRef.current && now - startedAt > noSpeechTimeout;
      const tooLong = now - startedAt > maxUtterance;
      if (endOfUtterance || noSpeech || tooLong) {
        fired = true;
        opts.onAutoStop(heardSpeechRef.current);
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
      useMicLevel.setState({ purpose: opts.purpose ?? 'command' });
      setState('recording');
      startVad(stream, opts);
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
          const result = await transcribeAudio(blob, 'recording.webm', {
            hotwords: HOTWORDS,
            language: LANGUAGE,
          });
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
