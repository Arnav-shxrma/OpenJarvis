import { useCallback, useEffect, useState } from 'react';
import { toast } from 'sonner';

/* Inspect, add, edit and delete what Jarvis remembers about you.
 * Backed by /v1/system/memories (loopback-only; writes need a custom header,
 * which forces a CORS preflight so other sites can't change your memories). */

interface Memory { id: number; text: string; category: string; created_at: number; trust: string }

const HEADERS = { 'Content-Type': 'application/json', 'X-Jarvis-Action': 'memory' };

export function MemoryManager() {
  const [items, setItems] = useState<Memory[]>([]);
  const [cats, setCats] = useState<string[]>([]);
  const [filter, setFilter] = useState('');
  const [draft, setDraft] = useState('');
  const [draftCat, setDraftCat] = useState('preference');
  const [editing, setEditing] = useState<number | null>(null);
  const [editText, setEditText] = useState('');
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await fetch('/v1/system/memories');
      if (!r.ok) throw new Error(String(r.status));
      const j = await r.json();
      setItems(j.memories);
      setCats(j.categories);
    } catch {
      toast.error('Could not load memories (is Jarvis running?)');
    } finally {
      setLoaded(true);
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const add = async () => {
    if (!draft.trim()) return;
    const r = await fetch('/v1/system/memories', { method: 'POST', headers: HEADERS, body: JSON.stringify({ text: draft, category: draftCat }) });
    if (r.ok) { setDraft(''); void load(); } else toast.error('Could not save that memory');
  };
  const save = async (m: Memory) => {
    const r = await fetch(`/v1/system/memories/${m.id}`, { method: 'PUT', headers: HEADERS, body: JSON.stringify({ text: editText, expected: m.text }) });
    if (!r.ok) toast.error('That memory changed; reloaded');
    setEditing(null);
    void load();
  };
  const remove = async (m: Memory) => {
    const r = await fetch(`/v1/system/memories/${m.id}?expected=${encodeURIComponent(m.text)}`, { method: 'DELETE', headers: HEADERS });
    if (!r.ok) toast.error('That memory changed; reloaded');
    void load();
  };

  const q = filter.trim().toLowerCase();
  const shown = items.filter((m) => !q || m.text.toLowerCase().includes(q) || m.category.includes(q));

  return (
    <div className="memory-manager">
      <p className="text-xs mb-3" style={{ color: 'var(--color-text-tertiary)' }}>
        Facts Jarvis keeps between conversations. Say “Jarvis, remember…” or “forget…”, or edit them here.
      </p>
      <div className="flex gap-2 mb-3">
        <input className="mm-input flex-1" placeholder="Add a memory, e.g. I prefer dark mode"
          value={draft} onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && void add()} />
        <select className="mm-input" value={draftCat} onChange={(e) => setDraftCat(e.target.value)}>
          {cats.map((c) => <option key={c} value={c}>{c}</option>)}
        </select>
        <button className="mm-btn" onClick={() => void add()}>Add</button>
      </div>
      <input className="mm-input w-full mb-2" placeholder={`Search ${items.length} memories…`} value={filter}
        onChange={(e) => setFilter(e.target.value)} />
      <ul className="mm-list">
        {loaded && shown.length === 0 && <li className="mm-empty">No memories yet.</li>}
        {shown.map((m) => (
          <li key={`${m.id}-${m.text}`} className="mm-item">
            <span className={`mm-cat mm-cat--${m.category}`}>{m.category}</span>
            {editing === m.id ? (
              <input className="mm-input flex-1" value={editText} autoFocus onChange={(e) => setEditText(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter') void save(m); if (e.key === 'Escape') setEditing(null); }} />
            ) : (
              <span className="mm-text">{m.text}</span>
            )}
            {editing === m.id ? (
              <button className="mm-btn" onClick={() => void save(m)}>Save</button>
            ) : (
              <button className="mm-btn mm-btn--ghost" onClick={() => { setEditing(m.id); setEditText(m.text); }}>Edit</button>
            )}
            <button className="mm-btn mm-btn--ghost mm-btn--danger" onClick={() => void remove(m)} title="Delete this memory">Delete</button>
          </li>
        ))}
      </ul>
    </div>
  );
}
