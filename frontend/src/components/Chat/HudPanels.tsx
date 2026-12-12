import { useEffect, useRef, useState } from 'react';
import { useMicLevel } from '../../hooks/useSpeech';
import { useTtsLevel } from '../../lib/tts';
import { useServerWake } from '../../lib/wakeServer';

/* Side panels for the reactor view: live system telemetry, what Jarvis is
 * doing, recent tool history and the wake listener's status. Data comes from
 * GET /v1/system/stats and /v1/system/activity (loopback-only, read-only). */

interface Gpu { name: string; util_pct: number; temp_c: number | null; vram_used_mb: number; vram_total_mb: number }
interface Proc { name: string; count: number; memory_mb: number; cpu_pct: number }
interface Stats {
  cpu_pct: number; ram_used_gb: number; ram_total_gb: number; ram_pct: number;
  gpus: Gpu[]; disks: { mount: string; pct: number }[]; net: { up_kbps: number; down_kbps: number };
  battery: { pct: number; plugged: boolean } | null; top_memory: Proc[];
}
interface ActivityEvent { at: number; event: string; detail: Record<string, unknown> }
interface PlanStep { text: string; status: string }
interface Activity {
  current: string | null; since: number; events: ActivityEvent[]; pending: string | null;
  phase?: string; request?: string; plan?: PlanStep[];
}

function usePoll<T>(url: string, ms: number): T | null {
  const [data, setData] = useState<T | null>(null);
  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      try {
        const r = await fetch(url);
        if (r.ok && alive) setData(await r.json());
      } catch {
        // server restarting: keep the last reading
      }
      if (alive) timer = setTimeout(tick, document.hidden ? ms * 4 : ms);
    };
    void tick();
    return () => { alive = false; clearTimeout(timer); };
  }, [url, ms]);
  return data;
}

function Gauge({ label, pct, detail, warn = 80 }: { label: string; pct: number; detail: string; warn?: number }) {
  const p = Math.max(0, Math.min(100, pct));
  return (
    <div className={`hud-gauge${p >= warn ? ' hud-gauge--hot' : ''}`}>
      <div className="hud-gauge__row">
        <span>{label}</span>
        <span>{detail}</span>
      </div>
      <div className="hud-gauge__bar"><div style={{ width: `${p}%` }} /></div>
    </div>
  );
}

export function SystemPanel() {
  const s = usePoll<Stats>('/v1/system/stats', 2500);
  if (!s) return <aside className="hud-panel hud-panel--left"><h4>SYSTEMS</h4><p className="hud-dim">connecting…</p></aside>;
  const gpu = s.gpus[0];
  const sysDisk = s.disks.find((d) => d.mount.toUpperCase().startsWith('C')) ?? s.disks[0];
  return (
    <aside className="hud-panel hud-panel--left" aria-label="System status">
      <h4>SYSTEMS</h4>
      <Gauge label="CPU" pct={s.cpu_pct} detail={`${Math.round(s.cpu_pct)}%`} />
      <Gauge label="RAM" pct={s.ram_pct} detail={`${s.ram_used_gb}/${s.ram_total_gb} GB`} warn={85} />
      {gpu && (
        <>
          <Gauge label="GPU" pct={gpu.util_pct} detail={`${gpu.util_pct}%${gpu.temp_c != null ? ` · ${gpu.temp_c}°C` : ''}`} />
          <Gauge label="VRAM" pct={(gpu.vram_used_mb / gpu.vram_total_mb) * 100}
            detail={`${(gpu.vram_used_mb / 1024).toFixed(1)}/${(gpu.vram_total_mb / 1024).toFixed(0)} GB`} warn={90} />
        </>
      )}
      {sysDisk && <Gauge label={`DISK ${sysDisk.mount.slice(0, 2)}`} pct={sysDisk.pct} detail={`${Math.round(sysDisk.pct)}%`} warn={90} />}
      <div className="hud-kv"><span>NET</span><span>↓ {fmtRate(s.net.down_kbps)} · ↑ {fmtRate(s.net.up_kbps)}</span></div>
      {s.battery && <div className="hud-kv"><span>POWER</span><span>{Math.round(s.battery.pct)}%{s.battery.plugged ? ' ⚡' : ''}</span></div>}
      {s.top_memory[0] && (
        <div className="hud-kv"><span>TOP</span><span>{s.top_memory[0].name.replace(/\.exe$/i, '')} {(s.top_memory[0].memory_mb / 1024).toFixed(1)} GB</span></div>
      )}
    </aside>
  );
}

function fmtRate(kbps: number): string {
  return kbps >= 1024 ? `${(kbps / 1024).toFixed(1)} MB/s` : `${Math.round(kbps)} KB/s`;
}

const TOOL_LABEL: Record<string, string> = {
  planning: 'Planning', open_app: 'Opening app', close_app: 'Closing app', look_at_screen: 'Reading screen',
  look_through_camera: 'Looking through camera', system_status: 'Checking systems', click_control: 'Clicking',
  click_on_screen: 'Locating target', find_files: 'Searching files', read_document: 'Reading document',
  organize_folder: 'Organising', coding_task: 'Coding', chrome_open: 'Opening page', chrome_tab: 'Switching tab',
  remember: 'Saving memory', forget: 'Forgetting', list_controls: 'Scanning window',
};

function describeEvent(e: ActivityEvent): { text: string; tone: string } | null {
  const d = e.detail as Record<string, string>;
  const tool = (d.tool ?? '').replace(/_/g, ' ');
  switch (e.event) {
    case 'command': return { text: `“${String(d.text ?? '').slice(0, 60)}”`, tone: 'you' };
    case 'run': return { text: `▸ ${tool}`, tone: 'run' };
    case 'result': return null; // superseded by the verification line
    case 'verified': return { text: `✓ ${tool} verified`, tone: 'ok' };
    case 'unverifiable': return { text: `◌ ${tool} sent (unconfirmed)`, tone: 'run' };
    case 'failed': return { text: `✕ ${tool}: ${String(d.note ?? '').slice(0, 50)}`, tone: 'err' };
    case 'ask': return { text: `? confirm ${tool}`, tone: 'ask' };
    case 'approved': return { text: `✓ approved ${tool}`, tone: 'ok' };
    case 'declined': return { text: `✕ declined ${tool}`, tone: 'warn' };
    case 'error': return { text: `✕ ${tool}: ${String(d.error ?? '').slice(0, 50)}`, tone: 'err' };
    case 'refused': return { text: `⛔ ${tool} refused`, tone: 'err' };
    default: return null;
  }
}

const PLAN_ICON: Record<string, string> = { pending: '○', running: '◉', waiting: '?', done: '✓', failed: '✕' };

export function ActivityPanel() {
  const a = usePoll<Activity>('/v1/system/activity', 1000);
  const wake = useServerWake((s) => (s.connected ? s.state : 'off'));
  const wakeErr = useServerWake((s) => s.error);
  const events = (a?.events ?? []).map((e) => ({ e, d: describeEvent(e) })).filter((x) => x.d).slice(-9).reverse();
  const busy = a?.current;
  return (
    <aside className="hud-panel hud-panel--right" aria-label="Activity">
      <h4>VOICE LINK</h4>
      <div className={`hud-wake hud-wake--${wake}`}>
        <span className="hud-wake__dot" />
        {wake === 'listening' ? 'Wake word armed' : wake === 'awake' ? 'Listening to you'
          : wake === 'transcribing' ? 'Processing speech' : wake === 'error' ? 'Microphone error' : 'Browser listening'}
      </div>
      {wake === 'error' && wakeErr && <p className="hud-dim hud-err">{wakeErr.slice(0, 90)}</p>}
      <Waveform />
      <h4>TASK</h4>
      {a?.pending ? (
        <p className="hud-task hud-task--ask">Awaiting your yes: {a.pending}</p>
      ) : busy ? (
        <p className="hud-task hud-task--busy">{TOOL_LABEL[busy] ?? busy.replace(/_/g, ' ')}…</p>
      ) : a?.phase && !['idle', 'done', 'failed', 'cancelled'].includes(a.phase) && Date.now() / 1000 - a.since < 120 ? (
        <p className="hud-task hud-task--busy">{a.phase.charAt(0).toUpperCase() + a.phase.slice(1)}…</p>
      ) : a?.phase === 'failed' && Date.now() / 1000 - a.since < 60 ? (
        <p className="hud-task hud-task--fail">Last task failed</p>
      ) : (
        <p className="hud-dim">Idle</p>
      )}
      {a?.plan && a.plan.length > 0 && (
        <ol className="hud-plan">
          {a.plan.map((st, i) => (
            <li key={i} className={`hud-plan--${st.status}`}>
              <span>{PLAN_ICON[st.status] ?? '·'}</span>{st.text}
            </li>
          ))}
        </ol>
      )}
      <h4>LOG</h4>
      <ul className="hud-log">
        {events.length === 0 && <li className="hud-dim">No actions yet</li>}
        {events.map(({ e, d }) => (
          <li key={`${e.at}-${e.event}`} className={`hud-log--${d!.tone}`}>
            <time>{new Date(e.at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</time>
            {d!.text}
          </li>
        ))}
      </ul>
    </aside>
  );
}

/** Scrolling audio waveform: your voice (blue) and Jarvis's (cyan). */
export function Waveform() {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const hist: number[] = new Array(64).fill(0);
    let raf = 0;
    let last = 0;
    const draw = (t: number) => {
      raf = requestAnimationFrame(draw);
      if (t - last < 50) return;
      last = t;
      const mic = Math.max(useMicLevel.getState().level, useServerWake.getState().level);
      const tts = useTtsLevel.getState().level;
      hist.push(Math.max(mic, tts));
      hist.shift();
      const { width: w, height: h } = canvas;
      ctx.clearRect(0, 0, w, h);
      const bw = w / hist.length;
      ctx.fillStyle = tts > mic ? 'rgba(34, 211, 238, 0.85)' : 'rgba(56, 189, 248, 0.85)';
      hist.forEach((v, i) => {
        const bh = Math.max(1.5, Math.min(1, v) * h * 0.95);
        ctx.globalAlpha = 0.25 + (i / hist.length) * 0.75;
        ctx.fillRect(i * bw + 1, (h - bh) / 2, Math.max(1, bw - 2), bh);
      });
      ctx.globalAlpha = 1;
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, []);
  return <canvas ref={ref} className="hud-wave" width={240} height={44} aria-hidden="true" />;
}
