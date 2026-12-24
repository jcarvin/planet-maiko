"""BridgePlugin: pull dashboard data out of MCP-only sources via headless Claude.

Some sources (Slack, and possibly Calendar / Datadog / Fullstory) are only
reachable through the MCP connectors on the user's own Claude Code, with
no admin-approved app or token. A bridge runs `claude -p` locally with an
explicit allowlist of READ-ONLY MCP tools, asks for a strict JSON payload,
validates it, and ingests it as pupdates / proposals / memos / task notes.

Subclass it, set `name`, implement build_prompt():

    from planet_maiko.plugins.bridge import BridgePlugin

    class SlackBridge(BridgePlugin):
        name = "slack_bridge"
        label = "Slack"

        def build_prompt(self, since, config):
            return "Find Slack messages since ... that ask me to do something."

        # allowed_tools(config) defaults to config["allowed_tools"]
        # ingest(items) defaults to default_ingest(items)

Safety model (see docs/fork/BRIDGE.md):
  - Only `mcp__<server>__<tool>` entries are ever passed. Built-ins (Bash,
    Write, Edit, WebFetch, ...) and server-wide entries (`mcp__slack`,
    `mcp__slack__*`) are refused.
  - check_allowlist() refuses any tool whose final name segment contains a
    write-ish verb (send, post, create, update, delete, react, ...).
  - The CLI is invoked with `--tools ""` (no built-in tools at all),
    `--permission-mode dontAsk` (anything not allowlisted is denied, even if
    the user's settings default to a looser mode) and `--disallowedTools`
    for the built-in write tools plus any known write-ish MCP tools.
  - skip_permissions is never used.

Lifecycle: on_cycle_tick() throttles on `interval_minutes`, then
start_run() spawns a background thread (a run can take minutes; it must
not block the brain cycle). One run per bridge at a time. Every run is a
BridgeRun row; the watermark is the started_at of the last successful run.
"""

import fnmatch
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone

from planet_maiko.plugins.base import MaikoPlugin, _pupdate_id

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Verbs that mark a tool as write-ish. Matched case-insensitively as whole
#: words of the tool's final name segment (snake_case, kebab-case and
#: camelCase are all split into words), and also with an "un" prefix
#: (unarchive, unpin). The first block is the required list; the second is
#: extra caution. Over-blocking a read tool is a visible, fixable
#: annoyance; under-blocking a write tool is not.
WRITE_VERBS = frozenset({
    "send", "post", "create", "update", "delete", "remove", "react",
    "write", "edit", "upload", "invite", "archive", "set",
    # extra caution
    "reply", "add", "upsert", "insert", "patch", "put", "publish", "submit",
    "schedule", "assign", "move", "mark", "merge", "close", "cancel",
    "mute", "pin", "share", "approve", "trigger", "reset", "kick", "join",
    "leave", "rename", "modify", "transition", "ack", "acknowledge",
    "snooze", "dismiss",
})

VALID_KINDS = ("proposal", "update", "memo", "task_update", "metric")
VALID_PRIORITIES = ("low", "normal", "high", "urgent")

#: Built-in Claude Code tools a bridge must never be able to use. They are
#: already removed by `--tools ""`; this list is belt-and-braces for
#: `--disallowedTools`.
BUILTIN_DENY = (
    "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch",
    "WebSearch", "Task", "Agent",
)

_GLOB_CHARS = ("*", "?", "[")

MAX_TITLE = 500
MAX_BODY = 10000
MAX_SOURCE_ID = 200
MAX_ACTIVITY = 50

BRIDGE_DEFAULTS = {
    "claude_bin": "claude",
    "model": "haiku",
    "timeout_seconds": 300,
}


class BridgeError(Exception):
    """A run-level failure: the run is marked failed and the watermark
    doesn't move."""


# ---------------------------------------------------------------------------
# Allowlist safety (pure functions)
# ---------------------------------------------------------------------------

def tool_name_segment(entry):
    """Final name segment of a tool entry.

    `mcp__claude_ai_Slack__slack_read_channel` -> `slack_read_channel`.
    Anything after a `(` (a permission-rule argument) is ignored.
    """
    name = (entry or "").strip().split("(", 1)[0]
    if name.startswith("mcp__"):
        return name.split("__")[-1]
    return name


def _words(segment):
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", segment)
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return [w.lower() for w in re.split(r"[^A-Za-z0-9]+", s) if w]


def is_write_tool(entry):
    """True if the tool's final name segment contains a write-ish verb.

    Pure; case-insensitive. `slack_send_message`, `chat.postMessage`,
    `HassLightSet`, `unarchive_channel` are write tools;
    `slack_read_channel`, `get_settings`, `list_assets` are not.
    """
    for word in _words(tool_name_segment(entry)):
        if word in WRITE_VERBS:
            return True
        if word.startswith("un") and word[2:] in WRITE_VERBS:
            return True
    return False


def check_allowlist(entries):
    """Split an allowlist into (allowed, rejected). Pure.

    allowed:  de-duplicated list of exact `mcp__<server>__<tool>` names.
    rejected: list of {"tool": entry, "reason": str}.

    Refuses: non-MCP (built-in) tools, server-wide entries, unexpanded
    glob patterns, permission-rule arguments, and write-ish tool names.
    Run expand_allowlist() first if the config holds patterns.
    """
    allowed, rejected, seen = [], [], set()
    for raw in entries or []:
        if not isinstance(raw, str) or not raw.strip():
            rejected.append({"tool": raw, "reason": "empty or not a string"})
            continue
        tool = raw.strip()
        if not tool.startswith("mcp__"):
            rejected.append({"tool": tool, "reason": "not an MCP tool; built-in tools are never allowed in a bridge"})
            continue
        if "(" in tool:
            rejected.append({"tool": tool, "reason": "permission-rule arguments are not supported; list the tool name only"})
            continue
        if any(c in tool for c in _GLOB_CHARS):
            rejected.append({"tool": tool, "reason": "pattern did not expand to exact tool names"})
            continue
        parts = tool.split("__")
        if len(parts) < 3 or not parts[-1] or not parts[1]:
            rejected.append({"tool": tool, "reason": "server-wide entry would allow every tool on the server, including write tools; list read tools explicitly"})
            continue
        if is_write_tool(tool):
            rejected.append({"tool": tool, "reason": "tool name contains a write-ish verb"})
            continue
        if tool in seen:
            continue
        seen.add(tool)
        allowed.append(tool)
    for r in rejected:
        logger.warning(f"[bridge] refused allowlist entry {r['tool']!r}: {r['reason']}")
    return allowed, rejected


def has_pattern(entry):
    return isinstance(entry, str) and any(c in entry for c in _GLOB_CHARS)


def expand_allowlist(entries, known_tools):
    """Expand glob entries against known tool names. Pure.

    Exact entries pass through unchanged. A pattern (`*`, `?`, `[...]`) is
    replaced by every known tool it matches (case-insensitive fnmatch).
    Returns (expanded, unmatched_patterns). Expanded entries still need
    check_allowlist(): a pattern like `mcp__slack__*` expands to the
    server's write tools too, and the guard strips them.
    """
    known = [t for t in (known_tools or []) if isinstance(t, str)]
    expanded, unmatched, seen = [], [], set()
    for entry in entries or []:
        if has_pattern(entry):
            pat = entry.strip().lower()
            hits = [t for t in known if fnmatch.fnmatchcase(t.lower(), pat)]
            if not hits:
                unmatched.append(entry)
            for t in hits:
                if t not in seen:
                    seen.add(t)
                    expanded.append(t)
        else:
            if entry not in seen:
                seen.add(entry)
                expanded.append(entry)
    return expanded, unmatched


def mcp_server(tool):
    parts = (tool or "").split("__")
    return parts[1] if len(parts) >= 3 and parts[0] == "mcp" else None


# ---------------------------------------------------------------------------
# Output validation (pure functions)
# ---------------------------------------------------------------------------

def extract_json_object(text):
    """Best-effort parse of a JSON object out of model text: the whole
    string, a fenced block, or the outermost {...} span."""
    if not text or not isinstance(text, str):
        return None
    candidates = [text.strip()]
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        candidates.append(fenced.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for c in candidates:
        try:
            return json.loads(c)
        except (ValueError, TypeError):
            continue
    return None


def _opt_str(value, limit):
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit] if value else None


def _validate_item(raw):
    """Return (item, None) or (None, reason)."""
    if not isinstance(raw, dict):
        return None, "item is not an object"
    kind = raw.get("kind")
    if kind not in VALID_KINDS:
        return None, f"unknown kind {kind!r}"

    item = {"kind": kind}

    sid = raw.get("source_id")
    if isinstance(sid, (int, float)) and not isinstance(sid, bool):
        sid = str(sid)
    if isinstance(sid, str):
        sid = sid.strip()
    if kind != "metric" or sid:
        if not isinstance(sid, str) or not sid:
            return None, "missing source_id"
        if len(sid) > MAX_SOURCE_ID:
            return None, f"source_id longer than {MAX_SOURCE_ID} chars"
    item["source_id"] = sid or None

    title = raw.get("title")
    if isinstance(title, str):
        title = title.strip()
    if kind != "metric" and (not isinstance(title, str) or not title):
        return None, "missing title"
    item["title"] = title[:MAX_TITLE] if isinstance(title, str) and title else None

    item["body"] = _opt_str(raw.get("body"), MAX_BODY)

    url = _opt_str(raw.get("url"), 1024)
    if url and not re.match(r"^https?://", url, re.I):
        url = None
    item["url"] = url

    prio = raw.get("priority")
    prio = prio.strip().lower() if isinstance(prio, str) else "normal"
    item["priority"] = prio if prio in VALID_PRIORITIES else "normal"

    if kind == "task_update":
        ref = _opt_str(raw.get("task_ref"), 1024)
        if not ref:
            return None, "task_update without task_ref"
        item["task_ref"] = ref

    if kind == "metric":
        key = _opt_str(raw.get("key"), 200)
        if not key:
            return None, "metric without key"
        value = raw.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, "metric value is not a number"
        if not math.isfinite(float(value)):
            return None, "metric value is not finite"
        item["key"] = key
        item["value"] = float(value)
        item["unit"] = _opt_str(raw.get("unit"), 50)

    return item, None


def validate_items(payload):
    """Validate a bridge payload `{"items": [...]}`. Pure.

    Returns (items, drops): normalized valid items, and a list of
    {"index", "source_id", "reason"} for every dropped item. Raises
    BridgeError if the payload itself has the wrong shape (the whole run
    fails and the watermark stays put).
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise BridgeError('bridge output must be a JSON object {"items": [...]}')
    items, drops = [], []
    for i, raw in enumerate(payload["items"]):
        item, reason = _validate_item(raw)
        if item is None:
            sid = raw.get("source_id") if isinstance(raw, dict) else None
            drops.append({"index": i, "source_id": sid, "reason": reason})
            logger.info(f"[bridge] dropped item #{i} ({sid!r}): {reason}")
        else:
            items.append(item)
    return items, drops


# ---------------------------------------------------------------------------
# Ingest helpers
# ---------------------------------------------------------------------------

def record_metric_hook(source, key, value, ts=None, label=None, unit=None):
    """Hand a metric to the metrics store (ROADMAP D1) if it exists.

    Returns True if recorded, False if the metrics module isn't there yet
    (the item is still counted as accepted; there's nowhere to put it).
    """
    try:
        from planet_maiko.metrics import record_metric
    except ImportError:
        return False
    record_metric(source, key, value, ts or datetime.now(timezone.utc), label=label, unit=unit)
    return True


_CLOSED_STATUSES = ("done", "cancelled", "canceled")


def _norm_ref(s):
    return (s or "").strip().rstrip("/").lower()


def _iter_strings(obj, depth=0):
    if depth > 2:
        return
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_strings(v, depth + 1)


def task_matches_ref(task, ref):
    """True if `ref` (a URL or an issue key like ABC-123) points at task.

    Matches task.url exactly, any string in task.extra exactly (covers
    linear_identifier, tracker.key/url, jira keys, PR URLs), or, for a
    non-URL key, the key appearing as a whole token in task.url.
    """
    want = _norm_ref(ref)
    if not want:
        return False
    if _norm_ref(task.url) == want:
        return True
    extra = dict(task.extra or {})
    extra.pop("activity", None)
    for s in _iter_strings(extra):
        if _norm_ref(s) == want:
            return True
    if "://" not in want and task.url:
        if re.search(rf"(?<![a-z0-9]){re.escape(want)}(?![a-z0-9])", task.url.lower()):
            return True
    return False


def find_task_by_ref(ref):
    """Most recently updated open task matching `ref`, else any match."""
    from planet_maiko.models.task import Task
    tasks = Task.query.order_by(Task.updated_at.desc()).all()
    matches = [t for t in tasks if task_matches_ref(t, ref)]
    for t in matches:
        if (t.status or "") not in _CLOSED_STATUSES:
            return t
    return matches[0] if matches else None


# ---------------------------------------------------------------------------
# Runtime
# ---------------------------------------------------------------------------

def _make_runtime(claude_bin):
    from planet_maiko.agents.runtimes.claude_code import ClaudeCodeRuntime

    class BridgeRuntime(ClaudeCodeRuntime):
        """ClaudeCodeRuntime that honors bridge.claude_bin."""

        def _find_claude(self):
            b = (claude_bin or "").strip()
            if b and b != "claude":
                path = os.path.expanduser(b)
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    return path
                found = shutil.which(b)
                if found:
                    return found
            return super()._find_claude()

    return BridgeRuntime()


# Discovered MCP tool names, cached per process: {"at": epoch, "tools": [...]}
_tool_cache = {"at": 0.0, "tools": []}
_TOOL_CACHE_TTL = 6 * 3600


def bridge_settings():
    from planet_maiko.config import load_config
    s = dict(BRIDGE_DEFAULTS)
    s.update(load_config().get("bridge") or {})
    return s


def safety_args(allowed, known_tools=()):
    """Extra CLI flags for a read-only bridge run.

    `--tools ""` removes every built-in tool; `--permission-mode dontAsk`
    denies anything not on --allowedTools even if the user's settings use
    a looser default mode; `--disallowedTools` names the built-in write
    tools plus any known write-ish MCP tools on the servers in use (deny
    rules beat allow rules in the user's own settings).
    """
    servers = {mcp_server(t) for t in allowed}
    deny = list(BUILTIN_DENY)
    for t in known_tools or []:
        if mcp_server(t) in servers and is_write_tool(t) and t not in deny:
            deny.append(t)
    return ["--tools", "", "--disallowedTools", ",".join(deny)]


# ---------------------------------------------------------------------------
# Prompt contract
# ---------------------------------------------------------------------------

OUTPUT_CONTRACT = """\
## Rules for this run

You are running headless as a READ-ONLY data bridge for the user's personal
dashboard. Use only the read tools you have been given. Never send, post,
reply, react, create, edit, delete, archive or otherwise change anything in
any external system. If a tool would change something, do not call it.

Cover activity from {since} (UTC) up to now ({now}).

## Output

Return ONLY one JSON object. No prose, no markdown fences:

{{"items": [ ... ]}}

Each item is an object with:
- "kind": one of
    "proposal"    a task the user may want to do (they approve it first)
    "update"      an FYI worth showing on the dashboard
    "memo"        something the user should read or reply to
    "task_update" news about a task the user already has (set "task_ref")
    "metric"      a numeric reading (set "key", "value", "unit")
- "source_id": a stable unique id for the underlying thing (for example
  "<channel_id>:<message_ts>"). The same thing must always get the same id.
- "title": one short line.
- "body": a few sentences of detail, or null.
- "url": a link back to the source (a permalink), or null.
- "priority": "low" | "normal" | "high" | "urgent".
- "task_ref": task_update only. The issue key or the PR/issue URL of the task.
- "key", "value", "unit": metric only. "value" is a number.

If nothing qualifies, return {{"items": []}}.
"""


# ---------------------------------------------------------------------------
# The plugin base
# ---------------------------------------------------------------------------

def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class BridgePlugin(MaikoPlugin):
    """Run headless Claude against read-only MCP tools on an interval.

    Subclass overrides:
      build_prompt(since, config)  required. The source-specific ask; the
                                   base appends the safety rules + JSON
                                   contract.
      allowed_tools(config)        optional. Default: config["allowed_tools"].
                                   Entries may be exact names or globs.
      ingest(items)                optional. Default: default_ingest(items).
      pupdate_type(kind)           optional. Default: f"{name}_{kind}".

    Class attrs:
      name, label                  label is the Settings → Sources title.
      config_key                   top-level config key (defaults to name).
      default_interval_minutes     30
      default_lookback_hours       24 (first-run lookback and max window)
    """

    label = None
    default_interval_minutes = 30
    default_lookback_hours = 24

    def __init__(self):
        self._last_started = None  # epoch seconds, lazily seeded from the DB
        self._run_lock = threading.Lock()
        self._thread = None
        self.runtime_factory = _make_runtime

    # ----- subclass surface -----

    def build_prompt(self, since, config):
        raise NotImplementedError

    def allowed_tools(self, config):
        return list(config.get("allowed_tools") or [])

    def ingest(self, items):
        return self.default_ingest(items)

    def pupdate_type(self, kind):
        return f"{self.name}_{kind}"

    # ----- config -----

    def get_config_defaults(self):
        if not self.name:
            return {}
        return {
            (self.config_key or self.name): {
                "enabled": False,
                "interval_minutes": self.default_interval_minutes,
                "lookback_hours": self.default_lookback_hours,
                "allowed_tools": [],
            }
        }

    def register_pupdate_types(self):
        group = self.label or self.name
        return [
            {"name": self.pupdate_type("update"), "label": f"{group} update", "group": group},
            {"name": self.pupdate_type("memo"), "label": f"{group} memo", "group": group},
        ]

    def get_config(self):
        from planet_maiko.config import load_config
        return load_config().get(self.config_key or self.name, {}) or {}

    def interval_minutes(self, config):
        try:
            return float(config.get("interval_minutes", self.default_interval_minutes))
        except (TypeError, ValueError):
            return float(self.default_interval_minutes)

    def lookback_hours(self, config):
        try:
            return float(config.get("lookback_hours", self.default_lookback_hours))
        except (TypeError, ValueError):
            return float(self.default_lookback_hours)

    # ----- watermark -----

    def last_success(self):
        from planet_maiko.models.bridge_run import BridgeRun
        return (
            BridgeRun.query
            .filter_by(bridge=self.name, status="success")
            .order_by(BridgeRun.started_at.desc(), BridgeRun.id.desc())
            .first()
        )

    def watermark(self):
        """started_at of the last successful run, or None.

        started_at rather than finished_at: anything that happened while
        the previous run was in flight is covered again next time instead
        of falling into a gap. The overlap is harmless because ingest
        dedups on source_id.
        """
        row = self.last_success()
        return _aware(row.started_at) if row else None

    def compute_since(self, config, now):
        floor = now - timedelta(hours=self.lookback_hours(config))
        wm = self.watermark()
        return max(wm, floor) if wm else floor

    # ----- allowlist -----

    def known_tools(self, settings):
        tools = [t for t in (settings.get("known_tools") or []) if isinstance(t, str)]
        for t in _tool_cache["tools"]:
            if t not in tools:
                tools.append(t)
        return tools

    def discover_tools(self, settings, runtime=None):
        """Ask headless Claude (no tools allowed) to list its MCP tool
        names. Cached per process for 6h. Used only to expand patterns."""
        if _tool_cache["tools"] and time.time() - _tool_cache["at"] < _TOOL_CACHE_TTL:
            return list(_tool_cache["tools"])
        runtime = runtime or self.runtime_factory(settings.get("claude_bin"))
        result = runtime.send_json(
            "List the exact name of every MCP tool available to you (names start "
            'with "mcp__"). Do not call any tool. Return a JSON array of strings.',
            timeout=int(settings.get("timeout_seconds") or 300),
            model=settings.get("model") or None,
            allowed_tools=[],
            permission_mode="dontAsk",
            effort="low",
            source=f"bridge:{self.name}:discover",
            extra_args=safety_args([]),
        )
        parsed = result.get("parsed")
        if not isinstance(parsed, list):
            parsed = None
        tools = [t for t in (parsed or []) if isinstance(t, str) and t.startswith("mcp__")]
        if tools:
            _tool_cache.update({"at": time.time(), "tools": tools})
        return tools

    def resolve_allowed_tools(self, config, settings, runtime=None):
        """Configured entries -> (allowed, rejected, known_tools)."""
        entries = self.allowed_tools(config) or []
        known = self.known_tools(settings)
        if any(has_pattern(e) for e in entries) and not known:
            try:
                self.discover_tools(settings, runtime=runtime)
            except Exception as e:
                logger.warning(f"[bridge:{self.name}] tool discovery failed: {e}")
            known = self.known_tools(settings)
        expanded, unmatched = expand_allowlist(entries, known)
        allowed, rejected = check_allowlist(expanded)
        for pat in unmatched:
            rejected.append({"tool": pat, "reason": "pattern matched no known tool"})
        return allowed, rejected, known

    # ----- prompt -----

    def compose_prompt(self, since, config):
        now = datetime.now(timezone.utc)
        body = (self.build_prompt(since, config) or "").strip()
        return body + "\n\n" + OUTPUT_CONTRACT.format(
            since=since.isoformat(timespec="seconds"),
            now=now.isoformat(timespec="seconds"),
        )

    # ----- scheduling -----

    def is_running(self):
        return self._run_lock.locked()

    def on_cycle_tick(self, app):
        config = self.get_config()
        interval = self.interval_minutes(config) * 60
        now = time.time()
        if self._last_started is None:
            try:
                with app.app_context():
                    self._last_started = self._last_started_from_db()
            except Exception:
                self._last_started = 0.0
        if now - self._last_started < interval:
            return
        self._last_started = now
        self.start_run(app, trigger="schedule")

    def force_poll(self, app):
        """Run now (interval-bypassing), honoring the enabled flag.
        Returns the run id, or None if disabled / already running."""
        if not self.is_enabled():
            return None
        return self.start_run(app, trigger="manual")

    def _last_started_from_db(self):
        from planet_maiko.models.bridge_run import BridgeRun
        row = (
            BridgeRun.query.filter_by(bridge=self.name)
            .order_by(BridgeRun.started_at.desc()).first()
        )
        return _aware(row.started_at).timestamp() if row else 0.0

    def reap_stale_runs(self):
        """Mark `running` rows failed when no run is in flight in this
        process (the server restarted mid-run). Caller must ensure no run
        is active (hold the lock, or check is_running())."""
        from planet_maiko.database import db
        from planet_maiko.models.bridge_run import BridgeRun
        stale = BridgeRun.query.filter_by(bridge=self.name, status="running").all()
        for row in stale:
            row.status = "failed"
            row.error = "Interrupted: the server stopped before this run finished."
            row.finished_at = row.finished_at or datetime.now(timezone.utc)
        if stale:
            db.session.commit()

    def start_run(self, app, trigger="manual", background=True):
        """Create a BridgeRun row and execute it (in a daemon thread by
        default). Returns the run id, or None if a run is already going."""
        if not self._run_lock.acquire(blocking=False):
            logger.info(f"[bridge:{self.name}] run refused: one is already running")
            return None
        try:
            from planet_maiko.database import db
            from planet_maiko.models.bridge_run import BridgeRun
            with app.app_context():
                self.reap_stale_runs()
                run = BridgeRun(
                    bridge=self.name,
                    trigger=trigger,
                    status="running",
                    started_at=datetime.now(timezone.utc),
                )
                db.session.add(run)
                db.session.commit()
                run_id = run.id
        except Exception:
            self._run_lock.release()
            raise
        self._last_started = time.time()
        if background:
            self._thread = threading.Thread(
                target=self._thread_main, args=(app, run_id),
                daemon=True, name=f"bridge-{self.name}",
            )
            self._thread.start()
        else:
            self._thread_main(app, run_id)
        return run_id

    def _thread_main(self, app, run_id):
        try:
            with app.app_context():
                self.execute_run(run_id)
        except Exception as e:
            logger.error(f"[bridge:{self.name}] run {run_id} crashed: {e}")
        finally:
            self._run_lock.release()

    # ----- the run -----

    def execute_run(self, run_id):
        """Do one run against an existing BridgeRun row. Never raises;
        the outcome lands on the row."""
        from planet_maiko.database import db
        from planet_maiko.models.bridge_run import BridgeRun

        run = db.session.get(BridgeRun, run_id)
        config = self.get_config()
        settings = bridge_settings()
        try:
            runtime = self.runtime_factory(settings.get("claude_bin"))
            started = _aware(run.started_at)
            # Never hold a DB transaction open across a claude call (tool
            # discovery below, the main run further down): SQLite writers
            # elsewhere in the app would queue behind it.
            db.session.commit()
            allowed, rejected, known = self.resolve_allowed_tools(config, settings, runtime=runtime)
            since = self.compute_since(config, started)
            run.since = since
            run.allowed_tools = allowed
            run.rejected_tools = rejected
            db.session.commit()
            if not allowed:
                raise BridgeError(
                    "No read-only tools left in the allowlist. Set allowed_tools "
                    "to exact mcp__<server>__<tool> names (see docs/fork/BRIDGE.md)."
                )

            prompt = self.compose_prompt(since, config)
            db.session.commit()  # close any read tx build_prompt opened
            logger.info(f"[bridge:{self.name}] run {run_id}: since={since.isoformat()} tools={allowed}")
            result = runtime.send_json(
                prompt,
                timeout=int(settings.get("timeout_seconds") or 300),
                model=settings.get("model") or None,
                allowed_tools=allowed,
                permission_mode="dontAsk",
                effort="low",
                source=f"bridge:{self.name}",
                extra_args=safety_args(allowed, known),
            ) or {}
            run.cost_usd = result.get("total_cost_usd")
            denials = result.get("permission_denials") or []
            if not result.get("success"):
                raise BridgeError(result.get("error") or "claude run failed")

            payload = result.get("parsed")
            if payload is None:
                payload = extract_json_object(result.get("output"))
            if payload is None:
                raise BridgeError(result.get("error") or "Claude did not return JSON")

            raw_items = payload.get("items") if isinstance(payload, dict) else None
            items, drops = validate_items(payload)
            outcome = self.ingest(items) or {}
            ingest_drops = list(outcome.get("drops") or [])
            all_drops = drops + ingest_drops

            run = db.session.get(BridgeRun, run_id)
            run.items_received = len(raw_items or [])
            run.items_dropped = len(all_drops)
            run.items_accepted = max(0, len(items) - len(ingest_drops))
            run.details = {
                "created": int(outcome.get("created") or 0),
                "duplicates": int(outcome.get("duplicates") or 0),
                "drops": all_drops[:50],
                "permission_denials": [
                    d.get("tool_name") for d in denials if isinstance(d, dict)
                ][:50],
                "metrics_skipped": int(outcome.get("metrics_skipped") or 0),
            }
            run.status = "success"
        except Exception as e:
            logger.warning(f"[bridge:{self.name}] run {run_id} failed: {e}")
            db.session.rollback()
            run = db.session.get(BridgeRun, run_id)
            run.status = "failed"
            run.error = str(e)[:2000]
        run.finished_at = datetime.now(timezone.utc)
        db.session.commit()
        return run

    # ----- default ingest -----

    def default_ingest(self, items):
        """Route validated items into Maiko. Returns
        {"created", "duplicates", "drops", "metrics_skipped"}.

        update      -> pupdate type pupdate_type("update")
        memo        -> pupdate type pupdate_type("memo") + an info Memo
        proposal    -> agent_proposal pupdate (same path as POST /api/proposals)
        task_update -> entry appended to task.extra["activity"]
        metric      -> record_metric() if the metrics module exists

        Pupdate ids come from (bridge name, source_id) exactly like
        emit_pupdates(), so a re-run never double-inserts.
        """
        from planet_maiko.database import db

        out = {"created": 0, "duplicates": 0, "drops": [], "metrics_skipped": 0}
        handlers = {
            "update": self._ingest_update,
            "memo": self._ingest_memo,
            "proposal": self._ingest_proposal,
            "task_update": self._ingest_task_update,
            "metric": self._ingest_metric,
        }
        for item in items:
            try:
                status = handlers[item["kind"]](item)
            except Exception as e:
                db.session.rollback()
                status = f"error: {e}"
            if status == "created":
                out["created"] += 1
            elif status == "duplicate":
                out["duplicates"] += 1
            elif status == "metric_skipped":
                out["metrics_skipped"] += 1
            else:
                out["drops"].append({
                    "source_id": item.get("source_id"),
                    "reason": status,
                })
                logger.info(f"[bridge:{self.name}] dropped {item['kind']} {item.get('source_id')!r}: {status}")
        return out

    def _pupdate_exists(self, pid):
        from planet_maiko.database import db
        from planet_maiko.models.pupdate import Pupdate
        return db.session.get(Pupdate, pid) is not None

    def _pupdate_payload(self, item, kind):
        return {
            "id": _pupdate_id(self.name, item["source_id"]),
            "source": self.name,
            "source_id": item["source_id"],
            "type": self.pupdate_type(kind),
            "priority": item["priority"],
            "title": item["title"],
            "body": item.get("body"),
            "url": item.get("url"),
            "actionable": False,
            "tags": ["bridge", self.name],
            "metadata": {"bridge": self.name, "kind": kind},
        }

    def _ingest_update(self, item):
        from planet_maiko.api.pupdates import create_pupdate_record
        data = self._pupdate_payload(item, "update")
        if self._pupdate_exists(data["id"]):
            return "duplicate"
        create_pupdate_record(data)
        return "created"

    def _ingest_memo(self, item):
        from planet_maiko.api.pupdates import create_pupdate_record
        from planet_maiko.brain.memos import create_memo
        from planet_maiko.database import db
        data = self._pupdate_payload(item, "memo")
        if self._pupdate_exists(data["id"]):
            return "duplicate"
        pupdate = create_pupdate_record(data, commit=False)
        create_memo(
            kind="notification",
            category="info",
            title=item["title"],
            body=item.get("body"),
            url=item.get("url"),
            priority=item["priority"],
            source_pupdate_id=pupdate.id,
            extra={"bridge": self.name, "source_id": item["source_id"]},
        )
        db.session.commit()
        return "created"

    def _ingest_proposal(self, item):
        from planet_maiko.api.pupdates import create_proposal_record
        pid = _pupdate_id(self.name, item["source_id"])
        if self._pupdate_exists(pid):
            return "duplicate"
        create_proposal_record(
            title=item["title"],
            draft={
                "title": item["title"],
                "type": "todo",
                "priority": item["priority"],
                "repo": "",
                "category": "",
                "description": item.get("body") or "",
            },
            reasoning=item.get("body"),
            priority=item["priority"],
            pupdate_id=pid,
            source=self.name,
            source_id=item["source_id"],
            url=item.get("url"),
            extra={"bridge": self.name},
        )
        return "created"

    def _ingest_task_update(self, item):
        """Append a note to task.extra["activity"] on the task matched by
        task_ref. Dedup on (bridge, source_id) within that list; the list
        keeps the newest MAX_ACTIVITY entries."""
        from planet_maiko.database import db
        task = find_task_by_ref(item["task_ref"])
        if task is None:
            return f"no task matches task_ref {item['task_ref']!r}"
        extra = dict(task.extra or {})
        activity = list(extra.get("activity") or [])
        if any(
            isinstance(a, dict) and a.get("source") == self.name
            and a.get("source_id") == item["source_id"]
            for a in activity
        ):
            return "duplicate"
        activity.append({
            "at": datetime.now(timezone.utc).isoformat(),
            "source": self.name,
            "source_id": item["source_id"],
            "title": item["title"],
            "body": item.get("body"),
            "url": item.get("url"),
            "priority": item["priority"],
        })
        extra["activity"] = activity[-MAX_ACTIVITY:]
        task.extra = extra  # reassign: JSON columns don't track in-place edits
        db.session.commit()
        return "created"

    def _ingest_metric(self, item):
        recorded = record_metric_hook(
            self.name, item["key"], item["value"],
            label=item.get("title"), unit=item.get("unit"),
        )
        return "created" if recorded else "metric_skipped"

    # ----- API summary -----

    def summary(self, history_limit=10):
        from planet_maiko.models.bridge_run import BridgeRun
        if not self.is_running():
            try:
                self.reap_stale_runs()
            except Exception:
                pass
        config = self.get_config()
        settings = bridge_settings()
        runs = (
            BridgeRun.query.filter_by(bridge=self.name)
            .order_by(BridgeRun.started_at.desc(), BridgeRun.id.desc())
            .limit(history_limit).all()
        )
        wm = self.watermark()
        return {
            "name": self.name,
            "label": self.label or self.name,
            "config_key": self.config_key or self.name,
            "enabled": self.is_enabled(),
            "interval_minutes": self.interval_minutes(config),
            "lookback_hours": self.lookback_hours(config),
            "allowed_tools": self.allowed_tools(config),
            "model": settings.get("model"),
            "running": self.is_running(),
            "watermark": wm.isoformat() if wm else None,
            "last_run": runs[0].to_dict() if runs else None,
            "history": [r.to_dict() for r in runs],
        }


def get_bridges():
    """Loaded BridgePlugin instances (named ones only)."""
    from planet_maiko.plugins.loader import get_plugins
    return [p for p in get_plugins() if isinstance(p, BridgePlugin) and p.name]
