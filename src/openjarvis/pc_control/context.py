"""Short-term session context: what actually happened, not just what was said.

* ``Session.actions``: ledger of executed tools with their *verified* outcome.
* ``Session.entities``: apps, files, folders, URLs, windows and issues recently
  touched or mentioned by tool results (newest last).
* ``resolve()``: maps "it / that / the app I just opened / again / the previous
  issue" onto that state. Exactly one confident candidate -> resolved;
  none or several -> the caller asks the user instead of guessing.
* ``context_block()``: the compact facts given to the model each turn (last few
  turns, last few verified actions, active window, resolved references, and
  only the *relevant* long-term memories).

Kept separate from long-term memory (pc_control/memories.py).
"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional

RECENT_S = 15 * 60  # references older than this are not "it"


@dataclass
class Entity:
    kind: str  # app | file | folder | url | window | issue | text
    name: str
    path: str = ""
    at: float = field(default_factory=time.time)
    turn: int = 0
    source: str = ""

    def label(self) -> str:
        return self.path or self.name


@dataclass
class Action:
    tool: str
    args: Dict[str, Any]
    result: str
    status: str  # verified | failed | unverifiable | read | declined
    note: str = ""
    at: float = field(default_factory=time.time)
    turn: int = 0
    risky: bool = False


_PATH_RE = re.compile(r"([A-Za-z]:\\[^\n\r\"<>|*?]+?\.[A-Za-z0-9]{1,6})(?=[\s,)\]]|$)")


class Session:
    def __init__(self) -> None:
        self.actions: Deque[Action] = deque(maxlen=30)
        self.entities: Deque[Entity] = deque(maxlen=40)
        self.turns: Deque[tuple] = deque(maxlen=10)
        self.turn = 0

    def reset(self) -> None:
        self.__init__()

    # -- recording ------------------------------------------------------------
    def new_turn(self, user_text: str) -> None:
        self.turn += 1
        self.turns.append(("user", user_text))

    def add_reply(self, text: str) -> None:
        self.turns.append(("assistant", text))

    def add_entity(self, kind: str, name: str, path: str = "", source: str = "") -> None:
        name = (name or "").strip()
        if not name:
            return
        self.entities.append(Entity(kind, name, path, turn=self.turn, source=source))

    def record(self, tool: str, args: Dict[str, Any], result: str, status: str,
               note: str = "", risky: bool = False) -> Action:
        act = Action(tool, dict(args), result, status, note, turn=self.turn, risky=risky)
        self.actions.append(act)
        if status in ("failed", "declined"):
            return act
        a = args
        if tool in ("open_app", "switch_to_window"):
            self.add_entity("app", str(a.get("name", "")), source=tool)
        elif tool == "close_app":
            self.add_entity("closed_app", str(a.get("name", "")), source=tool)
        elif tool == "chrome_open":
            self.add_entity("url", str(a.get("target", "")), source=tool)
        elif tool in ("find_files",):
            for p in _PATH_RE.findall(result)[:8]:
                self.add_entity("file", p.rsplit("\\", 1)[-1], p, source=tool)
        elif tool in ("read_document", "open_file", "file_info"):
            p = str(a.get("path", ""))
            self.add_entity("file", p.replace("/", "\\").rsplit("\\", 1)[-1], p, source=tool)
        elif tool in ("move_file", "copy_file"):
            m = re.search(r" to (.+?)\.?$", result.strip())
            dest = m.group(1) if m else str(a.get("destination", ""))
            self.add_entity("file", dest.rsplit("\\", 1)[-1], dest, source=tool)
        elif tool == "rename_file":
            self.add_entity("file", str(a.get("new_name", "")), source=tool)
        elif tool in ("create_folder", "organize_folder", "open_project"):
            p = str(a.get("path") or a.get("folder") or a.get("name") or "")
            self.add_entity("folder", p.replace("/", "\\").rsplit("\\", 1)[-1], p, source=tool)
        elif tool == "coding_task":
            self.add_entity("issue", str(a.get("task", "")), str(a.get("folder", "")), source=tool)
        return act

    # -- queries ----------------------------------------------------------------
    def recent_entities(self, kinds: tuple, within_s: float = RECENT_S) -> List[Entity]:
        now = time.time()
        return [e for e in self.entities if e.kind in kinds and now - e.at <= within_s]

    def last_repeatable(self) -> Optional[Action]:
        for a in reversed(self.actions):
            if a.status in ("verified", "unverifiable", "read") and a.tool not in ("remember", "forget"):
                return a
        return None

    def last_failure(self) -> Optional[Action]:
        for a in reversed(self.actions):
            if a.status == "failed":
                return a
        return None


SESSION = Session()


# --- reference resolution ---------------------------------------------------------

@dataclass
class Resolution:
    kind: str  # repeat | entity | none
    phrase: str = ""
    verb: str = ""
    chosen: Optional[Entity] = None
    action: Optional[Action] = None
    candidates: List[Entity] = field(default_factory=list)
    question: str = ""  # set when the user must be asked

    @property
    def ambiguous(self) -> bool:
        return bool(self.question)


_REPEAT = re.compile(r"\b(do (?:it|that) again|again|repeat (?:that|it|the last)|one more time|same (?:thing|again))\b", re.I)
_VERB_KINDS = [
    (r"close|quit|exit|kill|shut", ("app",)),
    (r"summari[sz]e|read|what(?:'s| is) in|open|show|launch|play|delete|remove|trash|move|rename|copy",
     ("file", "folder", "app", "url")),
    (r"fix|debug|solve|retry|look into", ("issue",)),
    (r"switch (?:back )?to|go (?:back )?to|bring (?:back|up)|focus|minimi[sz]e|maximi[sz]e", ("app", "window")),
]
_PRONOUN = re.compile(
    r"\b(?P<verb>close|quit|exit|kill|shut|summari[sz]e|read|open|show|launch|play|delete|remove|trash|move|"
    r"rename|copy|fix|debug|solve|retry|switch (?:back )?to|go back to|bring (?:back|up)|focus|minimi[sz]e|maximi[sz]e)\b"
    r"(?:\s+\w+){0,2}?\s+(?P<ref>it|that(?! is)|this(?! is)|them|those|these|"
    r"the (?:app|application|program|file|document|pdf|folder|one|window|page|site|tab|issue|"
    r"problem|error|bug)(?:\s+(?:i|you|we)\s+(?:just\s+)?(?:opened|found|mentioned|had|saw|launched|"
    r"created|moved))?|the (?:last|previous|first|second|third) (?:one|file|app|issue|problem|error))\b",
    re.I,
)
_ORDINAL = {"first": 0, "second": 1, "third": 2, "last": -1}


def _kinds_for(verb: str, ref: str) -> tuple:
    r = ref.lower()
    if re.search(r"app|application|program|window", r):
        return ("app",)
    if re.search(r"file|document|pdf", r):
        return ("file",)
    if "folder" in r:
        return ("folder",)
    if re.search(r"page|site|tab", r):
        return ("url",)
    if re.search(r"issue|problem|error|bug", r):
        return ("issue",)
    for pat, kinds in _VERB_KINDS:
        if re.fullmatch(pat, verb.lower()):
            return kinds
    return ("file", "app", "folder", "url")


def resolve(text: str, session: Session = SESSION) -> Resolution:
    """Resolve references against verified session state (no model call)."""
    if _REPEAT.search(text) and not _PRONOUN.search(text.replace("again", "")):
        act = session.last_repeatable()
        if act is None:
            return Resolution("repeat", "again", question="What would you like me to do again, sir?")
        return Resolution("repeat", "again", action=act)
    m = _PRONOUN.search(text)
    if not m:
        return Resolution("none")
    verb, ref = m.group("verb"), m.group("ref")
    kinds = _kinds_for(verb, ref)
    cands = session.recent_entities(kinds)
    if "issue" in kinds and not cands:
        fail = session.last_failure()
        if fail:
            return Resolution("entity", ref, chosen=Entity("issue", f"{fail.tool} failed: {fail.note or fail.result[:80]}"))
    if not cands:
        what = {"app": "app", "file": "file", "folder": "folder", "url": "page", "issue": "issue"}.get(kinds[0], "thing")
        return Resolution("entity", ref, question=f"I don't have a recent {what} to go on, sir. Which {what} do you mean?")
    # Ordinals pick from the newest batch ("the second one").
    om = re.search(r"\b(first|second|third|last)\b", ref, re.I)
    latest_turn = max(e.turn for e in cands)
    bare = ref.lower() in ("it", "that", "this", "them", "those", "these")
    if bare and not om and latest_turn < session.turn - 1:
        # "it" means the thing we were just dealing with. If that was further
        # back (another request came in between), don't guess: ask.
        newest = []
        for e in sorted(cands, key=lambda e: -e.at):
            if e.label() not in {n.label() for n in newest}:
                newest.append(e)
        newest = newest[:3]
        names = [n.name for n in newest]
        listing = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" or {names[-1]}"
        return Resolution("entity", ref, verb=verb.lower(), candidates=newest,
                          question=f"Just to be sure, sir: do you mean {listing}?")
    batch = []
    for e in cands:
        if e.turn == latest_turn and e.label() not in {b.label() for b in batch}:
            batch.append(e)
    if om:
        idx = _ORDINAL[om.group(1).lower()]
        if -len(batch) <= idx < len(batch):
            return Resolution("entity", ref, verb=verb.lower(), chosen=batch[idx], candidates=batch)
    if len(batch) == 1:
        return Resolution("entity", ref, verb=verb.lower(), chosen=batch[0], candidates=batch)
    names = [b.name for b in batch[:4]]
    listing = ", ".join(names[:-1]) + f" or {names[-1]}"
    return Resolution("entity", ref, candidates=batch,
                      question=f"Which one do you mean, sir: {listing}?")


def substitute(text: str, res: "Resolution") -> str:
    """Put the resolved target into the request itself ("open that" -> "open C:\\...\\CV.pdf").

    The small model follows an explicit target far more reliably than a note
    in the context block.
    """
    if res.chosen is None or not res.phrase:
        return text
    target = res.chosen.label() if res.chosen.kind in ("file", "folder") else res.chosen.name
    pat = re.compile(rf"\b{re.escape(res.phrase)}\b", re.I)
    return pat.sub(lambda _m: target, text, count=1)


def direct_call(text: str, res: "Resolution") -> Optional[tuple]:
    """A resolved target plus an unambiguous verb needs no model: (tool, args).

    Only for whole requests that are just "<verb> <reference>" (e.g. "open the
    second one", "close it"), so extra instructions still go to the model.
    """
    if res.chosen is None or not res.verb:
        return None
    rest = re.sub(rf"\b{re.escape(res.phrase)}\b", "", text, count=1, flags=re.I)
    rest = re.sub(rf"\b{re.escape(res.verb)}\b", "", rest, count=1, flags=re.I)
    if re.sub(r"\b(please|now|jarvis|sir|for me|can you|could you|back|up|again)\b|\W", "", rest, flags=re.I):
        return None  # more was asked than verb + target
    e, v = res.chosen, res.verb
    if e.kind in ("file", "folder") and e.path and v in ("open", "show", "launch", "play"):
        return "open_file", {"path": e.path}
    if e.kind in ("file", "folder") and e.path and v in ("delete", "remove", "trash"):
        return "delete_file", {"path": e.path}
    if e.kind == "app" and v in ("close", "quit", "exit", "kill", "shut"):
        return "close_app", {"name": e.name}
    if e.kind == "app" and v in ("open", "launch", "show"):
        return "open_app", {"name": e.name}
    if e.kind == "app" and re.match(r"switch|go back|bring|focus", v):
        return "switch_to_window", {"name": e.name}
    return None


# Tools that change things, and the words a user would actually use for them.
# A mismatch ("delete everything" -> organize_folder) is refused before it can
# even be proposed: similar-sounding requests must not become different actions.
_TOOL_VERBS = {
    "delete_file": r"delete|remove|erase|trash|bin|get rid|wipe|clear out|clean out",
    "organize_folder": r"organi[sz]e|tidy|sort|arrange|clean ?up|declutter|group",
    "move_file": r"move|put|transfer|relocate|send .* to|drag",
    "rename_file": r"rename|call it|change (?:the )?name",
    "copy_file": r"copy|duplicate|back ?up",
    "close_app": r"close|quit|exit|kill|shut|end|stop|get rid",
    "type_text": r"type|write|enter|fill|put .* text|say .* in",
    "press_keys": r"press|hit|shortcut|save|undo|redo|refresh|reload|select all|copy|paste|cut|tab|enter|escape|key",
    "forget": r"forget|delete|remove|erase|wipe|clear",
    "click_on_screen": r"click|press|tap|hit|select|choose|close|open|play|pause",
    "mouse_click": r"click|press|tap|hit|select",
    "drag": r"drag|move|select|slide",
}


_DESTRUCTIVE = re.compile(r"\b(delete|remove|erase|wipe|format|trash|destroy|uninstall|get rid of|clear out)\b", re.I)
_READ_ONLY_TOOLS = {"list_open_windows", "look_at_screen", "look_through_camera", "system_status", "list_controls",
                    "find_files", "read_document", "file_info", "find_duplicates", "recall"}


def verb_mismatch(tool: str, user_text: str) -> bool:
    # A destructive request may only lead to looking around or the matching
    # (confirmed) delete: never to opening, typing or clicking things.
    if _DESTRUCTIVE.search(user_text) and tool not in _READ_ONLY_TOOLS | {"delete_file", "forget"}:
        return True
    pat = _TOOL_VERBS.get(tool)
    return bool(pat) and not re.search(rf"\b(?:{pat})", user_text, re.I)


def is_actionish(text: str) -> bool:
    """Does the user's message ask for something to be done on the PC?"""
    return bool(_DEVICE.search(text) or re.search(
        r"\b(open|close|quit|delete|move|copy|rename|find|search|play|pause|skip|mute|switch|click|type|press|"
        r"organi[sz]e|tidy|launch|fire up|check|show|read|summari[sz]e|turn|set|make it|minimi|maximi|"
        r"take me|go to|bring|remember|forget|look)\b", text, re.I))


_DONE_WORDS = {"open_file": "Opened {t}", "open_app": "{t} is open", "switch_to_window": "{t} is in front"}


# --- context for the model ----------------------------------------------------------

def _ago(t: float) -> str:
    s = int(time.time() - t)
    return f"{s}s ago" if s < 90 else f"{s // 60} min ago"


def describe_action(a: Action) -> str:
    target = a.args.get("name") or a.args.get("target") or a.args.get("path") or a.args.get("query") \
        or a.args.get("folder") or a.args.get("action") or ""
    return f"{a.tool}({target}) -> {a.status}{': ' + a.note if a.note else ''}"


def active_window() -> str:
    try:
        from openjarvis.pc_control import winapi

        return winapi.foreground_title()[:80]
    except Exception:
        return ""


def context_block(session: Session, resolution: Resolution, memories: List[str],
                  *, window: Optional[str] = None) -> str:
    lines = ["Session facts (verified by the system; use them, don't invent others):"]
    win = active_window() if window is None else window
    if win:
        lines.append(f"- Window in front: {win}")
    acts = [a for a in session.actions if time.time() - a.at <= RECENT_S][-4:]
    for a in acts:
        lines.append(f"- {_ago(a.at)}: {describe_action(a)}")
    if resolution.chosen is not None:
        e = resolution.chosen
        lines.append(f'- "{resolution.phrase}" refers to the {e.kind.replace("_", " ")}: {e.label()}')
    if memories:
        lines.append("Relevant things you remember about the user:")
        lines += [f"- {m}" for m in memories]
    return "\n".join(lines) if len(lines) > 1 else ""


# --- relevant long-term memory --------------------------------------------------------

_STOP = set("the a an and or to of in on for with my me i you it is are was be this that what how "
            "can could would please jarvis sir do does just".split())


def relevant_memories(query: str, facts: List[str], k: int = 5) -> List[str]:
    words = {w for w in re.findall(r"[a-z0-9']+", query.lower()) if len(w) > 2 and w not in _STOP}
    if not words:
        return []
    scored = []
    for i, f in enumerate(facts):
        fw = set(re.findall(r"[a-z0-9']+", f.lower()))
        hit = len(words & fw) + sum(0.5 for w in words for x in fw if len(w) > 4 and (w in x or x in w) and w != x)
        if hit:
            scored.append((hit, i, f))
    scored.sort(key=lambda s: (-s[0], -s[1]))
    return [f for _, _, f in scored[:k]]


# --- small talk filter (no model) -------------------------------------------------------

_DEVICE = re.compile(
    r"\b(my|this|the)\s+(computer|laptop|pc|screen|files?|folders?|downloads|desktop|documents|apps?|"
    r"windows?|volume|music|camera|webcam|cpu|gpu|ram|vram|disk|battery|project|code|browser|tabs?)\b|"
    r"\b(open|close|launch|start|play|pause|mute|unmute|volume|louder|quieter|switch|find|search|delete|"
    r"move|copy|rename|organi[sz]e|click|scroll|type|press|remember|forget|look at|show me|take me|"
    r"fire up|turn (?:up|down|on|off)|minimi[sz]e|maximi[sz]e|screenshot)\b|"
    r"\b(again|it|that|this|them)\s*[.?!]*$|"
    r"\b(where|find)\b.{0,30}\b(my|i)\b",
    re.I,
)
_SMALLTALK = re.compile(
    r"^\W*(hi|hello|hey|yo|good (?:morning|afternoon|evening|night)|thanks?|thank you|cheers|"
    r"(?:jarvis,?\s*)?(?:are you|you) (?:there|awake|listening|ok(?:ay)?|alive)|can you hear me|"
    r"jarvis\W*$|you'?re (?:the best|great|awesome|funny)|good (?:job|work)|well done|never ?mind|"
    r"how are you|what'?s up|who are you|tell me (?:a|another) (?:joke|story|fact)|"
    r"(?:what|who|when|where|why) (?:is|are|was|were|did) (?!(?:my|this|that|on|in my)\b)|"
    r"explain|define|what does .+ mean|write (?:me )?(?:a|an) |translate|how (?:do|does|can) (?:i|you|one) "
    r"(?:make|cook|learn|write|say)|nice|great|cool|ok(?:ay)?|lol|haha)\b",
    re.I,
)


def is_small_talk(text: str) -> bool:
    """Clearly conversational, with no sign of a device action -> plain chat."""
    t = text.strip()
    if not t or _DEVICE.search(t):
        return False
    return bool(_SMALLTALK.search(t))
