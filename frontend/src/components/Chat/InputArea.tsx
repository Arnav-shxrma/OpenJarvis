import { useState, useRef, useCallback, useEffect } from 'react';
import { Send, Square, Paperclip, Search } from 'lucide-react';
import { toast } from 'sonner';
import { useAppStore, generateId } from '../../lib/store';
import { streamChat, streamResearch } from '../../lib/sse';
import { fetchSavings } from '../../lib/api';
import { listConnectors, getSyncStatus } from '../../lib/connectors-api';
import { serializeToolCallArguments } from '../../lib/tool-call';
import {
  audioFromCompletionChunk,
  engineFromCompletionChunk,
  resolveChatEngine,
} from '../../lib/chat-telemetry';
import { MicButton } from './MicButton';
import { useSpeech, useMicLevel } from '../../hooks/useSpeech';
import { useTtsStore } from '../../lib/tts';
import { findWake, playChime, useVoiceCaption } from '../../lib/voice';
import { claimCommand, onWakeEvent, serverWakeActive, useServerWake, wakePost } from '../../lib/wakeServer';
import type {
  ChatMessage,
  MessageTelemetry,
  ResearchSearchTrace,
  ResearchSource,
  TokenUsage,
  ToolCallInfo,
} from '../../types';

// While Deep Research is toggled on, poll connected sources for sync
// progress so we can surface "Searching over N items — sync in progress"
// next to the toggle. Polling is gated on `enabled` so toggling DR off
// stops the network chatter immediately.
function useResearchCorpusSync(enabled: boolean): {
  syncing: boolean;
  itemsSynced: number;
} {
  const [state, setState] = useState({ syncing: false, itemsSynced: 0 });

  useEffect(() => {
    if (!enabled) {
      setState({ syncing: false, itemsSynced: 0 });
      return;
    }
    let cancelled = false;

    const poll = async () => {
      try {
        const list = await listConnectors();
        const connected = list.filter((c) => c.connected);
        if (connected.length === 0) {
          if (!cancelled) setState({ syncing: false, itemsSynced: 0 });
          return;
        }
        const results = await Promise.all(
          connected.map(async (c) => {
            try {
              return await getSyncStatus(c.connector_id);
            } catch {
              return null;
            }
          }),
        );
        let syncing = false;
        let itemsSynced = 0;
        for (const r of results) {
          if (!r) continue;
          if (r.state === 'syncing') syncing = true;
          itemsSynced += r.items_synced ?? 0;
        }
        if (!cancelled) setState({ syncing, itemsSynced });
      } catch {
        // Network blip — leave previous state intact.
      }
    };

    poll();
    const interval = setInterval(poll, 5000);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, [enabled]);

  return state;
}

export function InputArea() {
  const [input, setInput] = useState('');
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const abortRef = useRef<AbortController | null>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const activeId = useAppStore((s) => s.activeId);
  const selectedModel = useAppStore((s) => s.selectedModel);
  const streamState = useAppStore((s) => s.streamState);
  const messages = useAppStore((s) => s.messages);
  const speechEnabled = useAppStore((s) => s.settings.speechEnabled);
  const voiceHandsFree = useAppStore((s) => s.settings.voiceHandsFree);
  const wakeWord = useAppStore((s) => s.settings.wakeWord);
  const maxTokens = useAppStore((s) => s.settings.maxTokens);
  const temperature = useAppStore((s) => s.settings.temperature);
  const createConversation = useAppStore((s) => s.createConversation);
  const addMessage = useAppStore((s) => s.addMessage);
  const updateLastAssistant = useAppStore((s) => s.updateLastAssistant);
  const setStreamState = useAppStore((s) => s.setStreamState);
  const resetStream = useAppStore((s) => s.resetStream);
  const modelLoading = useAppStore((s) => s.modelLoading);
  const deepResearch = useAppStore((s) => s.deepResearch);
  const setDeepResearch = useAppStore((s) => s.setDeepResearch);
  const corpusSync = useResearchCorpusSync(deepResearch);
  const isCurrentChatStreaming = streamState.isStreaming && streamState.conversationId === activeId;

  const {
    state: speechState,
    error: speechError,
    available: speechAvailable,
    startRecording,
    stopRecording,
    cancelRecording,
  } = useSpeech();

  // Set while a spoken conversation is running: each voice turn re-opens the
  // mic once Jarvis has finished speaking its reply.
  const voiceLoopRef = useRef(false);
  // Latest sendMessage, so async voice callbacks never call a stale closure.
  const sendRef = useRef<(override?: string) => Promise<void>>(async () => {});

  // Abort in-flight stream when the user switches models mid-generation.
  // This prevents errors from trying to continue a stream with a stale model.
  const prevModelRef = useRef(selectedModel);
  useEffect(() => {
    if (prevModelRef.current !== selectedModel && streamState.isStreaming) {
      abortRef.current?.abort();
      if (timerRef.current) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
      resetStream();
      abortRef.current = null;
    }
    prevModelRef.current = selectedModel;
  }, [selectedModel, streamState.isStreaming, resetStream]);

  const micDisabled = !speechEnabled || !speechAvailable || streamState.isStreaming;
  const micReason: 'not-enabled' | 'no-backend' | 'streaming' | undefined =
    !speechEnabled ? 'not-enabled'
    : !speechAvailable ? 'no-backend'
    : streamState.isStreaming ? 'streaming'
    : undefined;

  useEffect(() => {
    if (speechError) {
      toast.error(speechError, { duration: 8000 });
    }
  }, [speechError]);

  // Transcribe what was just said and, in hands-free mode, send it right away.
  const finishUtterance = useCallback(async () => {
    try {
      const text = (await stopRecording()).trim();
      if (!text) {
        voiceLoopRef.current = false;
        return;
      }
      useVoiceCaption.setState({ heard: text, heardAt: Date.now() });
      if (voiceHandsFree) {
        voiceLoopRef.current = true;
        await sendRef.current(text);
      } else {
        setInput((prev) => (prev ? prev + ' ' + text : text));
      }
    } catch {
      // Error is captured in useSpeech
      voiceLoopRef.current = false;
    }
  }, [stopRecording, voiceHandsFree]);

  const startListening = useCallback(async () => {
    // Don't talk over Jarvis: listening interrupts any reply being read aloud.
    useTtsStore.getState().stop();
    await startRecording({
      onAutoStop: (heardSpeech) => {
        if (!voiceHandsFree) return; // dictation mode: user clicks to stop
        if (heardSpeech) {
          void finishUtterance();
        } else {
          // Nobody spoke: close the mic quietly and end the conversation loop.
          voiceLoopRef.current = false;
          cancelRecording();
        }
      },
    });
  }, [startRecording, finishUtterance, cancelRecording, voiceHandsFree]);

  // A wake-word listen in progress is just background monitoring: an explicit
  // request to talk drops it and opens a real command listen instead.
  const listenNow = useCallback(async () => {
    const mic = useMicLevel.getState();
    if (mic.state === 'recording' && mic.purpose === 'wake') {
      cancelRecording();
      voiceLoopRef.current = true;
      await startListening();
    } else if (mic.state === 'recording') {
      await finishUtterance();
    } else if (mic.state === 'idle') {
      voiceLoopRef.current = true;
      await startListening();
    }
  }, [cancelRecording, startListening, finishUtterance]);

  const handleMicClick = listenNow;

  // ---- Wake word: listen in the background for "Jarvis ..." ----------------
  const ttsState = useTtsStore((s) => s.state);
  const [shuttingDown, setShuttingDown] = useState(false);
  useEffect(() => {
    const onShutdown = () => {
      setShuttingDown(true);
      voiceLoopRef.current = false;
      cancelRecording();
    };
    window.addEventListener('jarvis-shutdown', onShutdown);
    return () => window.removeEventListener('jarvis-shutdown', onShutdown);
  }, [cancelRecording]);
  // The server-side listener (always on, works with the tab in the background)
  // replaces the in-browser Whisper loop whenever it is connected.
  // If the server can listen, the browser never opens its own wake mic (two
  // listeners fought over the mic and the browser one dies in background tabs).
  const serverWake = useServerWake((s) => s.available);
  const wakeChecked = useServerWake((s) => s.checked);
  const wakeEnabled = wakeWord && speechEnabled && speechAvailable && !shuttingDown && !serverWake && wakeChecked;
  const serverWakeWanted = wakeWord && speechEnabled && !shuttingDown;

  // Keep the server listener in step with the "Wake word" setting. Only an
  // actual change of the setting may switch it off: merely opening a page
  // (e.g. a stale tab on the other origin with different settings) must not.
  const prevWanted = useRef<boolean | null>(null);
  useEffect(() => {
    const prev = prevWanted.current;
    prevWanted.current = serverWakeWanted;
    if (serverWakeWanted) void wakePost('config', { enabled: true });
    else if (prev === true && wakeWord === false) void wakePost('config', { enabled: false });
  }, [serverWakeWanted, wakeWord]);

  useEffect(() => {
    if (!serverWakeWanted) return;
    return onWakeEvent((ev) => {
      if (ev.type === 'wake') {
        // "Jarvis" interrupts whatever Jarvis is saying.
        useTtsStore.getState().stop();
        playChime();
      } else if (ev.type === 'command' && ev.text) {
        const text = ev.text;
        void claimCommand(ev.id).then((mine) => {
          if (!mine) return; // the server handled it (this tab was too slow / frozen)
          handleCommand(text);
        });
      } else if (ev.type === 'server_reply' && ev.text) {
        // Spoken by the server while this tab was asleep: keep the transcript whole.
        let convId = useAppStore.getState().activeId;
        if (!convId) convId = createConversation(useAppStore.getState().selectedModel);
        addMessage(convId, { id: generateId(), role: 'user', content: ev.text, timestamp: Date.now() });
        addMessage(convId, { id: generateId(), role: 'assistant', content: ev.reply ?? '', timestamp: Date.now() });
        useVoiceCaption.setState({ heard: ev.text, heardAt: Date.now() });
      }
    });

    function handleCommand(text: string) {
        useVoiceCaption.setState({ heard: text, heardAt: Date.now() });
        voiceLoopRef.current = true;
        if (useAppStore.getState().streamState.isStreaming) {
          abortRef.current?.abort();
          setTimeout(() => { void sendRef.current(text); }, 200);
        } else {
          void sendRef.current(text);
        }
    }
  }, [serverWakeWanted]);

  useEffect(() => {
    if (!serverWakeWanted) return;
    return onWakeEvent((ev) => {
      if (ev.type === 'unheard') {
        if (ev.reason === 'followup') voiceLoopRef.current = false;
        if (ev.raw) useVoiceCaption.setState({ overheard: ev.raw, overheardAt: Date.now() });
      }
    });
  }, [serverWakeWanted]);

  // Tell the listener while Jarvis is talking, so its own voice can't wake it.
  useEffect(() => {
    if (!serverWake) return;
    // Only real playback counts; while audio is still being generated the
    // server already knows (it sized a speaking window from the audio length).
    void wakePost('speaking', { speaking: ttsState === 'speaking' });
  }, [ttsState, serverWake]);
  const wakeBusyRef = useRef(false);

  const handleWakeUtterance = useCallback(async () => {
    wakeBusyRef.current = true;
    try {
      const text = (await stopRecording()).trim();
      const wake = findWake(text);
      if (!wake) {
        // Not addressed to Jarvis: ignore and keep waiting (shown dimly in the
        // reactor so it's clear Jarvis is listening and what it heard).
        if (text) useVoiceCaption.setState({ overheard: text, overheardAt: Date.now() });
        return;
      }
      const command = wake.command;
      useVoiceCaption.setState({ heard: text, heardAt: Date.now() });
      voiceLoopRef.current = true;
      if (command.split(/\s+/).filter(Boolean).length >= 2) {
        // "Jarvis, what's the weather" -> act on it straight away.
        await sendRef.current(command);
      } else {
        // Just "Jarvis" -> acknowledge, then listen for the command.
        playChime();
        await startListening();
      }
    } catch {
      // transcription errors are surfaced by useSpeech
    } finally {
      wakeBusyRef.current = false;
    }
  }, [stopRecording, startListening]);

  useEffect(() => {
    if (!wakeEnabled) {
      if (useMicLevel.getState().purpose === 'wake' && speechState === 'recording') cancelRecording();
      return;
    }
    const jarvisBusy = streamState.isStreaming || ttsState !== 'idle';
    if (jarvisBusy && speechState === 'recording' && useMicLevel.getState().purpose === 'wake') {
      cancelRecording(); // never let the wake listener hear Jarvis talking
      return;
    }
    const quiet = speechState === 'idle' && !jarvisBusy && !voiceLoopRef.current && !wakeBusyRef.current;
    if (!quiet) return;
    const t = setTimeout(() => {
      // Re-check: something may have started in the meantime.
      if (useMicLevel.getState().state !== 'idle' || voiceLoopRef.current || wakeBusyRef.current) return;
      if (useAppStore.getState().streamState.isStreaming || useTtsStore.getState().state !== 'idle') return;
      void startRecording({
        purpose: 'wake',
        noSpeechTimeoutMs: 15000,
        maxUtteranceMs: 12000,
        onAutoStop: (heard) => {
          if (heard) void handleWakeUtterance();
          else cancelRecording(); // nothing said: recycle the recording
        },
      });
    }, 400);
    return () => clearTimeout(t);
  }, [wakeEnabled, speechState, streamState.isStreaming, ttsState, startRecording, cancelRecording, handleWakeUtterance]);

  // Hands-free loop: when Jarvis finishes speaking a reply to a spoken
  // question, open the mic again for the follow-up.
  useEffect(() => {
    return useTtsStore.subscribe((s, prev) => {
      const finishedSpeaking = prev.state !== 'idle' && s.state === 'idle';
      if (!finishedSpeaking || !voiceLoopRef.current) return;
      const settings = useAppStore.getState().settings;
      if (!settings.voiceHandsFree || !settings.speechEnabled) return;
      if (useAppStore.getState().streamState.isStreaming) return;
      if (serverWakeActive()) {
        void wakePost('listen'); // playback has ended: hear the follow-up right away
      } else {
        setTimeout(() => { void startListening(); }, 250);
      }
    });
  }, [startListening]);

  // Without spoken replies there is no "finished speaking" moment to re-open
  // the mic on, so a voice conversation ends with the reply (wake word resumes).
  const wasStreamingRef = useRef(false);
  useEffect(() => {
    const was = wasStreamingRef.current;
    wasStreamingRef.current = streamState.isStreaming;
    if (!was || streamState.isStreaming) return;
    const s = useAppStore.getState().settings;
    if (!(s.voiceOutputEnabled && s.voiceAutoplay)) voiceLoopRef.current = false;
  }, [streamState.isStreaming]);

  // The HUD core asks to listen via a window event (the mic lives here).
  useEffect(() => {
    const onListen = () => {
      if (micDisabled) return;
      void listenNow();
    };
    window.addEventListener('jarvis-listen', onListen);
    return () => window.removeEventListener('jarvis-listen', onListen);
  }, [micDisabled, listenNow]);

  // Escape ends a spoken conversation (wake-word listening then resumes).
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      voiceLoopRef.current = false;
      if (serverWakeActive()) void wakePost('cancel');
      if (speechState === 'recording' && useMicLevel.getState().purpose === 'command') cancelRecording();
      useTtsStore.getState().stop();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [speechState, cancelRecording]);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 200) + 'px';
  }, [input]);

  const stopStreaming = useCallback(() => {
    abortRef.current?.abort();
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    resetStream();
  }, [resetStream]);

  const sendMessage = useCallback(async (override?: string) => {
    const content = (override ?? input).trim();
    if (!content || streamState.isStreaming) return;
    if (!selectedModel) {
      toast.error('Pick a model first (⌘K)');
      return;
    }

    setInput('');

    let convId = activeId;
    if (!convId) {
      convId = createConversation(selectedModel);
    }

    const userMsg: ChatMessage = {
      id: generateId(),
      role: 'user',
      content,
      timestamp: Date.now(),
    };
    addMessage(convId, userMsg);

    // Build API messages before adding assistant placeholder
    const currentMessages = useAppStore.getState().messages;
    const apiMessages = currentMessages.map((m) => ({
      role: m.role,
      content: m.content,
    }));

    const assistantMsg: ChatMessage = {
      id: generateId(),
      role: 'assistant',
      content: '',
      timestamp: Date.now(),
      isResearch: deepResearch || undefined,
    };
    addMessage(convId, assistantMsg);

    // Start streaming
    const startTime = Date.now();
    const timer = setInterval(() => {
      setStreamState({ elapsedMs: Date.now() - startTime });
    }, 100);
    timerRef.current = timer;

    const controller = new AbortController();
    abortRef.current = controller;

    let accumulatedContent = '';
    let usage: TokenUsage | undefined;
    let complexity: { score: number; tier: string; suggested_max_tokens: number } | undefined;
    let audioMeta: { url: string } | undefined;
    let routedEngine: string | undefined;
    const toolCalls: ToolCallInfo[] = [];
    const researchTraces: ResearchSearchTrace[] = [];
    const researchSourcesByRef = new Map<number, ResearchSource>();
    const flushSources = () =>
      Array.from(researchSourcesByRef.values()).sort((a, b) => a.ref - b.ref);
    let lastFlush = 0;
    let ttftMs: number | undefined;

    setStreamState({
      conversationId: convId,
      isStreaming: true,
      phase: deepResearch ? 'Researching...' : 'Generating...',
      elapsedMs: 0,
      activeToolCalls: [],
      content: '',
    });
    useAppStore.getState().addLogEntry({
      timestamp: Date.now(),
      level: 'info',
      category: 'chat',
      message: deepResearch
        ? `Research: "${content.slice(0, 80)}${content.length > 80 ? '...' : ''}"`
        : `Request: "${content.slice(0, 80)}${content.length > 80 ? '...' : ''}" → ${selectedModel}`,
    });

    try {
      if (deepResearch) {
        for await (const ev of streamResearch(
          content,
          selectedModel,
          controller.signal,
        )) {
          if (ev.type === 'search_call') {
            const trace: ResearchSearchTrace = {
              id: generateId(),
              query: ev.arguments?.query ?? '',
              person: ev.arguments?.person,
              timeRange: ev.arguments?.time_range,
              status: 'pending',
            };
            researchTraces.push(trace);
            setStreamState({ phase: `Searching: ${trace.query}` });
            updateLastAssistant(
              convId,
              accumulatedContent,
              undefined,
              undefined,
              undefined,
              undefined,
              [...researchTraces],
              flushSources(),
            );
            useAppStore.getState().addLogEntry({
              timestamp: Date.now(),
              level: 'info',
              category: 'tool',
              message: `Search: "${trace.query}"${trace.person ? ` (person: ${trace.person})` : ''}`,
            });
          } else if (ev.type === 'search_result') {
            const pending = [...researchTraces].reverse().find((t) => t.status === 'pending');
            if (pending) {
              pending.status = 'complete';
              pending.numHits = ev.num_hits;
              pending.topTitles = ev.top_titles;
            }
            if (ev.sources) {
              for (const src of ev.sources) {
                if (src && typeof src.ref === 'number' && !researchSourcesByRef.has(src.ref)) {
                  researchSourcesByRef.set(src.ref, src);
                }
              }
            }
            updateLastAssistant(
              convId,
              accumulatedContent,
              undefined,
              undefined,
              undefined,
              undefined,
              [...researchTraces],
              flushSources(),
            );
          } else if (ev.type === 'synthesis') {
            if (!ttftMs) ttftMs = Date.now() - startTime;
            accumulatedContent += ev.text;
            setStreamState({ content: accumulatedContent, phase: '' });
            const now = Date.now();
            if (now - lastFlush >= 80) {
              updateLastAssistant(
                convId,
                accumulatedContent,
                undefined,
                undefined,
                undefined,
                undefined,
                [...researchTraces],
                flushSources(),
              );
              lastFlush = now;
            }
          } else if (ev.type === 'system_metrics') {
            // Live GPU sample — feed straight to the System panel so Power
            // (W) and Energy (kJ) tick up in real time as the agent runs.
            useAppStore.getState().setLiveEnergy({
              power_w: ev.power_w,
              energy_j: ev.energy_j,
              duration_s: ev.duration_s,
            });
          } else if (ev.type === 'error') {
            // Backend setup/worker failure (Ollama down, planner model
            // missing, KnowledgeStore locked, etc.). Without surfacing the
            // message, the user sees only the generic "No response was
            // generated" fallback and has no way to self-diagnose.
            const msg = ev.message || 'Research failed (no detail provided)';
            accumulatedContent = accumulatedContent
              ? `${accumulatedContent}\n\n**Research stopped:** ${msg}`
              : `**Research failed:** ${msg}`;
            setStreamState({ content: accumulatedContent, phase: '' });
            useAppStore.getState().addLogEntry({
              timestamp: Date.now(),
              level: 'error',
              category: 'chat',
              message: `Deep Research error: ${msg}`,
            });
            toast.error(msg, { duration: 8000 });
          } else if (ev.type === 'done') {
            if (ev.usage) {
              usage = {
                prompt_tokens: ev.usage.prompt_tokens ?? 0,
                completion_tokens: ev.usage.completion_tokens ?? 0,
                total_tokens:
                  ev.usage.total_tokens ??
                  (ev.usage.prompt_tokens ?? 0) +
                    (ev.usage.completion_tokens ?? 0),
              };
              // Optimistically roll this research turn into the session
              // counters so the Session panel updates the moment the
              // stream finishes, regardless of how /v1/savings aggregates
              // research telemetry server-side.
              useAppStore.getState().incrementSavings(usage);
            }
            // Hold the final live numbers visible for a beat so the panel
            // doesn't flash to 0 between the SSE close and the next
            // /v1/telemetry/energy poll picking up the persisted record.
            window.setTimeout(() => {
              useAppStore.getState().setLiveEnergy(null);
            }, 1500);
            break;
          }
        }
      } else {
      for await (const sseEvent of streamChat(
        { model: selectedModel, messages: apiMessages, stream: true, temperature, max_tokens: maxTokens },
        controller.signal,
      )) {
        const eventName = sseEvent.event;

        if (eventName === 'agent_turn_start') {
          setStreamState({ phase: 'Agent thinking...' });
        } else if (eventName === 'inference_start') {
          setStreamState({ phase: 'Generating...' });
          useAppStore.getState().addLogEntry({
            timestamp: Date.now(), level: 'info', category: 'chat',
            message: `Generating with ${selectedModel}...`,
          });
        } else if (eventName === 'tool_call_start') {
          try {
            const data = JSON.parse(sseEvent.data);
            const tc: ToolCallInfo = {
              id: generateId(),
              tool: data.tool,
              arguments: serializeToolCallArguments(data.arguments),
              status: 'running',
            };
            toolCalls.push(tc);
            setStreamState({
              phase: `Calling ${data.tool}...`,
              activeToolCalls: [...toolCalls],
            });
            updateLastAssistant(convId, accumulatedContent, [...toolCalls]);
            useAppStore.getState().addLogEntry({
              timestamp: Date.now(), level: 'info', category: 'tool',
              message: `Calling ${data.tool}(${serializeToolCallArguments(data.arguments)})`,
            });
          } catch {}
        } else if (eventName === 'tool_call_end') {
          try {
            const data = JSON.parse(sseEvent.data);
            const tc = toolCalls.find(
              (t) => t.tool === data.tool && t.status === 'running',
            );
            if (tc) {
              tc.status = data.success ? 'success' : 'error';
              tc.latency = data.latency;
              tc.result = data.result;
            }
            setStreamState({
              phase: 'Generating...',
              activeToolCalls: [...toolCalls],
            });
            updateLastAssistant(convId, accumulatedContent, [...toolCalls]);
          } catch {}
        } else {
          try {
            const data = JSON.parse(sseEvent.data);
            const delta = data.choices?.[0]?.delta;
            if (data.usage) usage = data.usage;
            if (data.complexity) complexity = data.complexity;
            audioMeta = audioFromCompletionChunk(data) ?? audioMeta;
            routedEngine = engineFromCompletionChunk(data) ?? routedEngine;
            if (delta?.content) {
              if (!ttftMs) ttftMs = Date.now() - startTime;
              accumulatedContent += delta.content;
              setStreamState({ content: accumulatedContent, phase: '' });

              const now = Date.now();
              if (now - lastFlush >= 80) {
                updateLastAssistant(
                  convId,
                  accumulatedContent,
                  toolCalls.length > 0 ? [...toolCalls] : undefined,
                );
                lastFlush = now;
              }
            }
            if (data.choices?.[0]?.finish_reason === 'stop') break;
          } catch {}
        }
      }
      }
    } catch (err: any) {
      if (err.name === 'AbortError') {
        // User cancelled or model switch — keep whatever was accumulated
        if (!accumulatedContent) accumulatedContent = '(Generation stopped)';
      } else {
        const errMsg = err?.message || String(err);
        accumulatedContent =
          accumulatedContent || `Error: ${errMsg}`;
        useAppStore.getState().addLogEntry({
          timestamp: Date.now(), level: 'error', category: 'chat',
          message: `Stream error: ${errMsg}`,
        });
      }
      // If we tore out mid-research, make sure the live System panel
      // numbers don't get stuck on the last sample.
      useAppStore.getState().setLiveEnergy(null);
    } finally {
      if (!accumulatedContent) {
        accumulatedContent = 'No response was generated. Please try again.';
      }
      const totalMs = Date.now() - startTime;
      const appState = useAppStore.getState();
      const selectedOwner = appState.models.find((m) => m.id === selectedModel)?.owned_by;
      const engineLabel = resolveChatEngine({
        routedEngine,
        serverEngine: appState.serverInfo?.engine,
        selectedModel,
        selectedOwner,
      });
      const telemetry: MessageTelemetry = {
        engine: engineLabel,
        model_id: selectedModel,
        total_ms: totalMs,
        ttft_ms: ttftMs,
        tokens_per_sec: usage?.completion_tokens
          ? usage.completion_tokens / (totalMs / 1000)
          : undefined,
        complexity_score: complexity?.score,
        complexity_tier: complexity?.tier,
        suggested_max_tokens: complexity?.suggested_max_tokens,
      };
      // audioMeta comes from the completion itself, above: the server sets it
      // only when this run produced audio.

      updateLastAssistant(
        convId,
        accumulatedContent,
        toolCalls.length > 0 ? toolCalls : undefined,
        usage,
        telemetry,
        audioMeta,
        researchTraces.length > 0 ? researchTraces : undefined,
        researchSourcesByRef.size > 0 ? flushSources() : undefined,
      );
      if (timerRef.current) {
        clearInterval(timerRef.current);
        timerRef.current = null;
      }
      resetStream();
      useAppStore.getState().addLogEntry({
        timestamp: Date.now(), level: 'info', category: 'chat',
        message: `Response: ${accumulatedContent.length} chars`,
      });
      abortRef.current = null;

      // Research path updates session counters optimistically from the
      // `done` event's usage payload — re-fetching here would overwrite
      // it with a potentially stale snapshot if the server's research
      // telemetry hasn't been merged into /v1/savings yet.
      if (!deepResearch) {
        fetchSavings()
          .then((data) => useAppStore.getState().setSavings(data))
          .catch(() => {});
      }
    }
  }, [
    input,
    activeId,
    selectedModel,
    streamState.isStreaming,
    createConversation,
    addMessage,
    updateLastAssistant,
    setStreamState,
    resetStream,
    deepResearch,
    temperature,
    maxTokens,
  ]);
  sendRef.current = sendMessage;

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      voiceLoopRef.current = false;
      void sendMessage();
    }
  };

  return (
    <div className="px-4 pb-4 pt-2" style={{ maxWidth: 'var(--chat-max-width)', margin: '0 auto', width: '100%' }}>
      <div className="mb-2 flex flex-col gap-1">
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setDeepResearch(!deepResearch)}
            disabled={streamState.isStreaming}
            aria-pressed={deepResearch}
            className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs transition-colors cursor-pointer disabled:cursor-default disabled:opacity-50"
            style={{
              background: deepResearch ? 'var(--color-accent-subtle)' : 'transparent',
              border: `1px solid ${deepResearch ? 'var(--color-accent)' : 'var(--color-border)'}`,
              color: deepResearch ? 'var(--color-accent)' : 'var(--color-text-tertiary)',
            }}
            title={deepResearch ? 'Deep Research: on' : 'Deep Research: off'}
          >
            <Search size={12} />
            Deep Research
          </button>
        </div>
        {deepResearch && corpusSync.syncing && corpusSync.itemsSynced > 0 && (
          <div
            className="text-[11px] leading-snug"
            style={{ color: 'var(--color-text-tertiary)' }}
          >
            Searching over{' '}
            <span key={corpusSync.itemsSynced} className="sync-bump" style={{ color: 'var(--color-text-secondary)' }}>
              {corpusSync.itemsSynced.toLocaleString()}
            </span>{' '}
            items — sync in progress, results will improve as more data is indexed.
          </div>
        )}
      </div>
      <div
        className={`flex items-center gap-2 rounded-2xl px-4 py-3 transition-shadow ${speechState === 'recording' ? 'jarvis-input--listening' : ''}`}
        style={{
          background: 'var(--color-input-bg)',
          border: '1px solid var(--color-input-border)',
          boxShadow: 'var(--shadow-sm)',
        }}
      >
        <textarea
          ref={textareaRef}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          placeholder={
            !selectedModel ? 'Pick a model first (⌘K)...'
            : speechState === 'recording' ? 'Listening, sir... (just stop talking to send · Esc to cancel)'
            : speechState === 'transcribing' ? 'Processing audio...'
            : 'Speak or type to Jarvis...'
          }
          rows={1}
          className="flex-1 bg-transparent outline-none resize-none text-sm leading-relaxed"
          style={{ color: 'var(--color-text)', maxHeight: '200px' }}
          disabled={streamState.isStreaming || modelLoading}
        />
        {isCurrentChatStreaming ? (
          <button
            onClick={stopStreaming}
            className="p-2 rounded-xl transition-colors shrink-0 cursor-pointer"
            style={{ background: 'var(--color-error)', color: 'var(--color-on-accent)' }}
            title="Stop generating"
          >
            <Square size={16} />
          </button>
        ) : (
          <div className="flex items-center gap-1">
            <MicButton
              state={speechState}
              onClick={handleMicClick}
              disabled={micDisabled}
              reason={micReason}
            />
            <button
              onClick={() => { voiceLoopRef.current = false; void sendMessage(); }}
              disabled={streamState.isStreaming || !input.trim() || modelLoading || !selectedModel}
              title={selectedModel ? 'Send message' : 'Pick a model first (⌘K)'}
              className="p-2 rounded-xl transition-colors shrink-0 cursor-pointer disabled:opacity-30 disabled:cursor-default"
              style={{
                background: input.trim() ? 'var(--color-accent)' : 'var(--color-bg-tertiary)',
                color: input.trim() ? 'white' : 'var(--color-text-tertiary)',
              }}
            >
              <Send size={16} />
            </button>
          </div>
        )}
      </div>
      <div className="flex items-center justify-center mt-2 text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
        <span>
          <kbd className="font-mono">Enter</kbd> to send &middot;{' '}
          <kbd className="font-mono">Shift+Enter</kbd> for new line
          {speechEnabled && voiceHandsFree && (
            <> &middot; mic sends when you stop talking &middot; <kbd className="font-mono">Esc</kbd> ends voice chat</>
          )}
        </span>
      </div>
    </div>
  );
}
