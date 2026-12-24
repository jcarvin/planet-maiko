"""Claude bridge framework (plugins/bridge.py): allowlist guard, output
validation, ingest + dedup, watermark, failure handling, concurrency, API.

The runtime is always stubbed; no test spawns `claude`. All data invented.
"""

import sys
import threading
import types
from datetime import datetime, timedelta, timezone

import pytest

from planet_maiko.plugins import bridge as bridge_mod
from planet_maiko.plugins.base import _pupdate_id
from planet_maiko.plugins.bridge import (
    BridgeError,
    BridgePlugin,
    check_allowlist,
    expand_allowlist,
    extract_json_object,
    is_write_tool,
    safety_args,
    task_matches_ref,
    validate_items,
)


READ_TOOLS = [
    "mcp__acme_chat__chat_read_channel",
    "mcp__acme_chat__chat_search_messages",
]
KNOWN = READ_TOOLS + [
    "mcp__acme_chat__chat_send_message",
    "mcp__acme_chat__chat_add_reaction",
    "mcp__other__get_things",
]


# ---------------------------------------------------------------------------
# Test double
# ---------------------------------------------------------------------------

class StubRuntime:
    """Records send_json calls and returns a canned result."""

    def __init__(self, result=None, gate=None):
        self.result = result if result is not None else {
            "success": True, "parsed": {"items": []}, "output": "{}", "total_cost_usd": 0.01,
        }
        self.calls = []
        self.gate = gate

    def send_json(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        if self.gate is not None:
            self.gate.wait(5)
        return self.result


class EchoBridge(BridgePlugin):
    """Tests-only bridge: echoes whatever the stub runtime returns."""

    name = "echo_bridge"
    label = "Echo"

    def __init__(self, runtime=None, config=None, enabled=True):
        super().__init__()
        self.runtime = runtime or StubRuntime()
        self.runtime_factory = lambda claude_bin: self.runtime
        self.config = config if config is not None else {
            "enabled": True,
            "interval_minutes": 30,
            "lookback_hours": 24,
            "allowed_tools": list(READ_TOOLS),
        }
        self.enabled = enabled

    def get_config(self):
        return self.config

    def is_enabled(self):
        return self.enabled

    def build_prompt(self, since, config):
        return "Echo test prompt."


def payload(*items):
    return {"success": True, "parsed": {"items": list(items)}, "output": "", "total_cost_usd": 0.02}


def item(kind="update", sid="c1:100.1", **kw):
    d = {"kind": kind, "source_id": sid, "title": f"Title {sid}", "body": "Body",
         "url": "https://chat.example.test/p/1", "priority": "normal"}
    d.update(kw)
    return d


def _get(model, pk):
    from planet_maiko.database import db
    return db.session.get(model, pk)


def run_sync(app, bridge, trigger="manual"):
    from planet_maiko.database import db
    from planet_maiko.models.bridge_run import BridgeRun
    run_id = bridge.start_run(app, trigger=trigger, background=False)
    assert run_id is not None
    db.session.expire_all()
    return db.session.get(BridgeRun, run_id)


# ---------------------------------------------------------------------------
# Write-tool guard (pure)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool", [
    "mcp__acme_chat__chat_send_message",
    "mcp__acme_chat__chat_post_message",
    "mcp__acme_chat__chat.postMessage",
    "mcp__acme_chat__createIssue",
    "mcp__acme_chat__UPDATE_STATUS",
    "mcp__acme_chat__delete_file",
    "mcp__acme_chat__remove_member",
    "mcp__acme_chat__add_reaction",
    "mcp__acme_chat__react",
    "mcp__acme_chat__write_doc",
    "mcp__acme_chat__edit_message",
    "mcp__acme_chat__upload_file",
    "mcp__acme_chat__invite_user",
    "mcp__acme_chat__archive_channel",
    "mcp__acme_chat__unarchive_channel",
    "mcp__acme_chat__set_topic",
    "mcp__home__light__LightSet",
    "mcp__acme_chat__chat_reply",
])
def test_write_tools_are_detected(tool):
    assert is_write_tool(tool)


@pytest.mark.parametrize("tool", [
    "mcp__acme_chat__chat_read_channel",
    "mcp__acme_chat__chat_search_messages",
    "mcp__acme_chat__get_settings",       # "settings" is not "set"
    "mcp__acme_chat__list_assets",        # "assets" is not "set"
    "mcp__acme_chat__get_user_profile",
    "mcp__acme_chat__readThread",
    "mcp__metrics__query_timeseries",
])
def test_read_tools_are_not_write_tools(tool):
    assert not is_write_tool(tool)


def test_check_allowlist_keeps_only_exact_read_mcp_tools():
    allowed, rejected = check_allowlist([
        *READ_TOOLS,
        READ_TOOLS[0],                         # dupe, silently collapsed
        "mcp__acme_chat__chat_send_message",   # write verb
        "Bash", "Write", "Edit", "WebFetch",   # built-ins
        "mcp__acme_chat",                      # whole server
        "mcp__acme_chat__*",                   # unexpanded glob
        "mcp__acme_chat__read(foo)",           # rule argument
        "",
    ])
    assert allowed == READ_TOOLS
    refused = {r["tool"] for r in rejected}
    assert {"mcp__acme_chat__chat_send_message", "Bash", "Write", "Edit", "WebFetch",
            "mcp__acme_chat", "mcp__acme_chat__*", "mcp__acme_chat__read(foo)"} <= refused


def test_expand_allowlist_then_guard_strips_write_tools():
    expanded, unmatched = expand_allowlist(
        ["mcp__acme_chat__*", "mcp__nope__*", "mcp__other__get_things"], KNOWN,
    )
    assert unmatched == ["mcp__nope__*"]
    assert "mcp__acme_chat__chat_send_message" in expanded
    allowed, rejected = check_allowlist(expanded)
    assert allowed == READ_TOOLS + ["mcp__other__get_things"]
    assert {r["tool"] for r in rejected} == {
        "mcp__acme_chat__chat_send_message", "mcp__acme_chat__chat_add_reaction",
    }


def test_expand_allowlist_is_case_insensitive():
    expanded, _ = expand_allowlist(["MCP__ACME_CHAT__*READ*"], KNOWN)
    assert expanded == ["mcp__acme_chat__chat_read_channel"]


def test_safety_args_disable_builtins_and_deny_known_write_tools():
    args = safety_args(READ_TOOLS, KNOWN)
    assert args[:2] == ["--tools", ""]
    deny = args[args.index("--disallowedTools") + 1].split(",")
    assert "Bash" in deny and "Write" in deny and "Edit" in deny and "WebFetch" in deny
    assert "mcp__acme_chat__chat_send_message" in deny
    assert not any(t in deny for t in READ_TOOLS)


# ---------------------------------------------------------------------------
# Output validation (pure)
# ---------------------------------------------------------------------------

def test_validate_items_accepts_every_kind():
    items, drops = validate_items({"items": [
        item("update"), item("memo", "c1:2"), item("proposal", "c1:3"),
        item("task_update", "c1:4", task_ref="ABC-12"),
        {"kind": "metric", "key": "errors.rate", "value": 3, "unit": "%"},
    ]})
    assert drops == []
    assert [i["kind"] for i in items] == ["update", "memo", "proposal", "task_update", "metric"]
    assert items[4]["value"] == 3.0


@pytest.mark.parametrize("bad,reason", [
    ({"kind": "tweet", "source_id": "x", "title": "t"}, "unknown kind"),
    ({"kind": "update", "title": "t"}, "missing source_id"),
    ({"kind": "update", "source_id": "x"}, "missing title"),
    ({"kind": "update", "source_id": "x" * 300, "title": "t"}, "source_id longer"),
    ({"kind": "task_update", "source_id": "x", "title": "t"}, "task_ref"),
    ({"kind": "metric", "value": 1}, "without key"),
    ({"kind": "metric", "key": "k", "value": "12"}, "not a number"),
    ({"kind": "metric", "key": "k", "value": True}, "not a number"),
    ("a string", "not an object"),
])
def test_validate_items_drops_invalid(bad, reason):
    items, drops = validate_items({"items": [bad, item()]})
    assert len(items) == 1
    assert len(drops) == 1 and reason in drops[0]["reason"]


def test_validate_items_normalizes_fields():
    items, _ = validate_items({"items": [
        item(priority="URGENT", url="javascript:alert(1)", title="  x  ", source_id=42),
        item(sid="c1:2", priority="whenever"),
    ]})
    assert items[0]["priority"] == "urgent"
    assert items[0]["url"] is None
    assert items[0]["title"] == "x"
    assert items[0]["source_id"] == "42"
    assert items[1]["priority"] == "normal"


@pytest.mark.parametrize("bad", [None, [], {"items": "nope"}, {"stuff": []}])
def test_validate_items_rejects_bad_top_level(bad):
    with pytest.raises(BridgeError):
        validate_items(bad)


def test_extract_json_object_handles_prose_and_fences():
    assert extract_json_object('Sure! {"items": []} hope that helps') == {"items": []}
    assert extract_json_object('```json\n{"items": [1]}\n```') == {"items": [1]}
    assert extract_json_object("no json here") is None


# ---------------------------------------------------------------------------
# Ingest + dedup
# ---------------------------------------------------------------------------

def test_ingest_creates_rows_and_dedups_on_rerun(app):
    from planet_maiko.models.memo import Memo
    from planet_maiko.models.pupdate import Pupdate

    rt = StubRuntime(payload(item("update", "c1:1"), item("memo", "c1:2"), item("proposal", "c1:3")))
    b = EchoBridge(runtime=rt)

    run = run_sync(app, b)
    assert run.status == "success", run.error
    assert (run.items_received, run.items_accepted, run.items_dropped) == (3, 3, 0)
    assert run.details["created"] == 3
    assert run.cost_usd == 0.02

    upd = _get(Pupdate, _pupdate_id("echo_bridge", "c1:1"))
    assert upd.type == "echo_bridge_update" and upd.source == "echo_bridge"
    assert upd.url == "https://chat.example.test/p/1"
    memo_pup = _get(Pupdate, _pupdate_id("echo_bridge", "c1:2"))
    assert memo_pup.type == "echo_bridge_memo"
    assert Memo.query.filter_by(source_pupdate_id=memo_pup.id).count() == 1
    prop = _get(Pupdate, _pupdate_id("echo_bridge", "c1:3"))
    assert prop.type == "agent_proposal"
    assert prop.extra["draft"]["title"] == "Title c1:3"

    run2 = run_sync(app, b)
    assert run2.status == "success"
    assert run2.details["created"] == 0 and run2.details["duplicates"] == 3
    assert Pupdate.query.count() == 3
    assert Memo.query.count() == 1


def test_bridge_proposal_approves_through_existing_flow(app, client):
    from planet_maiko.models.task import Task
    b = EchoBridge(runtime=StubRuntime(payload(item("proposal", "c9:1", title="Reply to the vendor"))))
    run_sync(app, b)
    pid = _pupdate_id("echo_bridge", "c9:1")
    resp = client.post(f"/api/proposals/{pid}/approve", json={})
    assert resp.status_code == 201
    task = _get(Task, resp.get_json()["task"]["id"])
    assert task.title == "Reply to the vendor"
    assert task.url == "https://chat.example.test/p/1"


def test_task_update_appends_activity_and_dedups(app):
    from planet_maiko.database import db
    from planet_maiko.models.task import Task

    db.session.add(Task(id="t-url", title="PR task", url="https://git.example.test/org/repo/pull/7"))
    db.session.add(Task(id="t-key", title="Issue task", url="https://tracker.example.test/browse/ABC-123",
                        extra={"tracker": {"key": "ABC-123"}}))
    db.session.commit()

    rt = StubRuntime(payload(
        item("task_update", "c1:1", task_ref="https://git.example.test/org/repo/pull/7/"),
        item("task_update", "c1:2", task_ref="abc-123"),
        item("task_update", "c1:3", task_ref="ZZZ-999"),
    ))
    b = EchoBridge(runtime=rt)
    run = run_sync(app, b)
    assert run.status == "success"
    assert run.items_accepted == 2 and run.items_dropped == 1
    assert "no task matches" in run.details["drops"][0]["reason"]

    db.session.expire_all()
    act = _get(Task, "t-url").extra["activity"]
    assert len(act) == 1 and act[0]["source_id"] == "c1:1" and act[0]["source"] == "echo_bridge"
    assert _get(Task, "t-key").extra["activity"][0]["source_id"] == "c1:2"
    assert _get(Task, "t-key").extra["tracker"] == {"key": "ABC-123"}

    run_sync(app, b)
    db.session.expire_all()
    assert len(_get(Task, "t-url").extra["activity"]) == 1


def test_task_matches_ref_key_needs_token_boundary(app):
    from planet_maiko.models.task import Task
    t = Task(id="t", title="x", url="https://tracker.example.test/browse/ABC-123")
    assert task_matches_ref(t, "ABC-123")
    assert not task_matches_ref(t, "ABC-12")


def test_metric_without_metrics_module_is_a_noop(app, monkeypatch):
    monkeypatch.setitem(sys.modules, "planet_maiko.metrics", None)  # import -> ImportError
    b = EchoBridge(runtime=StubRuntime(payload({"kind": "metric", "key": "k", "value": 2.5})))
    run = run_sync(app, b)
    assert run.status == "success"
    assert run.items_accepted == 1 and run.details["metrics_skipped"] == 1


def test_metric_is_handed_to_record_metric_when_available(app, monkeypatch):
    calls = []
    fake = types.ModuleType("planet_maiko.metrics")
    fake.record_metric = lambda source, key, value, ts, label=None, unit=None: calls.append(
        (source, key, value, unit))
    monkeypatch.setitem(sys.modules, "planet_maiko.metrics", fake)
    b = EchoBridge(runtime=StubRuntime(payload(
        {"kind": "metric", "key": "errors.rate", "value": 4, "unit": "%"})))
    run = run_sync(app, b)
    assert run.details["created"] == 1
    assert calls == [("echo_bridge", "errors.rate", 4.0, "%")]


def test_invalid_items_are_dropped_but_run_succeeds(app):
    b = EchoBridge(runtime=StubRuntime(payload(item(), {"kind": "bogus"}, {"kind": "update"})))
    run = run_sync(app, b)
    assert run.status == "success"
    assert (run.items_received, run.items_accepted, run.items_dropped) == (3, 1, 2)


# ---------------------------------------------------------------------------
# Runtime call shape
# ---------------------------------------------------------------------------

def test_runtime_gets_only_the_read_allowlist(app):
    rt = StubRuntime()
    b = EchoBridge(runtime=rt)
    b.config["allowed_tools"] = READ_TOOLS + ["mcp__acme_chat__chat_send_message", "Bash"]
    run = run_sync(app, b)
    call = rt.calls[0]
    assert call["allowed_tools"] == READ_TOOLS
    assert call["permission_mode"] == "dontAsk"
    assert "skip_permissions" not in call
    assert call["extra_args"][:2] == ["--tools", ""]
    assert "never send, post" in call["prompt"].lower()
    assert '{"items": [' in call["prompt"]
    assert run.allowed_tools == READ_TOOLS
    assert {r["tool"] for r in run.rejected_tools} == {"mcp__acme_chat__chat_send_message", "Bash"}


def test_no_safe_tools_fails_without_calling_claude(app):
    rt = StubRuntime()
    b = EchoBridge(runtime=rt)
    b.config["allowed_tools"] = ["mcp__acme_chat__chat_send_message", "Bash"]
    run = run_sync(app, b)
    assert run.status == "failed" and "No read-only tools" in run.error
    assert rt.calls == []


def test_claude_code_send_passes_extra_args_and_never_skips_permissions(monkeypatch):
    from planet_maiko.agents.runtimes import claude_code

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return types.SimpleNamespace(
            returncode=0, stderr="",
            stdout='{"result": "{\\"items\\": []}", "total_cost_usd": 0.001, '
                   '"permission_denials": [{"tool_name": "mcp__x__send"}]}',
        )

    monkeypatch.setattr(claude_code.subprocess, "run", fake_run)
    rt = bridge_mod._make_runtime("claude")
    res = rt.send_json("hi", allowed_tools=READ_TOOLS, permission_mode="dontAsk",
                       effort="low", extra_args=safety_args(READ_TOOLS))
    cmd = captured["cmd"]
    assert "--dangerously-skip-permissions" not in cmd
    assert cmd[cmd.index("--tools") + 1] == ""
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--allowedTools"] == READ_TOOLS
    assert res["parsed"] == {"items": []}
    assert res["permission_denials"] == [{"tool_name": "mcp__x__send"}]


# ---------------------------------------------------------------------------
# Watermark + failures
# ---------------------------------------------------------------------------

def test_first_run_uses_lookback(app):
    rt = StubRuntime()
    b = EchoBridge(runtime=rt)
    b.config["lookback_hours"] = 6
    run = run_sync(app, b)
    started = run.started_at.replace(tzinfo=timezone.utc)
    since = run.since.replace(tzinfo=timezone.utc)
    assert abs((started - since) - timedelta(hours=6)) < timedelta(seconds=5)


def test_watermark_progresses_and_failed_runs_do_not_move_it(app):
    b = EchoBridge(runtime=StubRuntime(payload(item())))
    assert b.watermark() is None

    ok1 = run_sync(app, b)
    wm1 = b.watermark()
    assert wm1 == ok1.started_at.replace(tzinfo=timezone.utc)

    b.runtime.result = {"success": False, "error": "claude exited with code 1", "output": ""}
    bad = run_sync(app, b)
    assert bad.status == "failed" and "exited" in bad.error
    assert bad.finished_at is not None
    assert b.watermark() == wm1

    b.runtime.result = {"success": True, "parsed": None, "output": "not json at all", "error": "Invalid JSON"}
    bad2 = run_sync(app, b)
    assert bad2.status == "failed"
    assert b.watermark() == wm1

    b.runtime.result = payload()
    ok2 = run_sync(app, b)
    assert ok2.since.replace(tzinfo=timezone.utc) == wm1
    assert b.watermark() == ok2.started_at.replace(tzinfo=timezone.utc)


def test_since_is_capped_by_lookback(app):
    from planet_maiko.database import db
    from planet_maiko.models.bridge_run import BridgeRun
    old = datetime.now(timezone.utc) - timedelta(days=10)
    db.session.add(BridgeRun(bridge="echo_bridge", status="success", started_at=old, finished_at=old))
    db.session.commit()
    b = EchoBridge()
    now = datetime.now(timezone.utc)
    since = b.compute_since(b.config, now)
    assert now - since == timedelta(hours=24)


def test_stale_running_rows_are_reaped(app):
    from planet_maiko.database import db
    from planet_maiko.models.bridge_run import BridgeRun
    db.session.add(BridgeRun(bridge="echo_bridge", status="running"))
    db.session.commit()
    run_sync(app, EchoBridge())
    statuses = sorted(r.status for r in BridgeRun.query.all())
    assert statuses == ["failed", "success"]
    assert "Interrupted" in BridgeRun.query.filter_by(status="failed").one().error


# ---------------------------------------------------------------------------
# Scheduling + concurrency
# ---------------------------------------------------------------------------

def test_concurrent_run_is_refused(app):
    gate = threading.Event()
    b = EchoBridge(runtime=StubRuntime(payload(), gate=gate))
    first = b.start_run(app, trigger="manual")
    assert first is not None
    try:
        assert b.is_running()
        assert b.start_run(app, trigger="manual") is None
    finally:
        gate.set()
        b._thread.join(5)
    assert not b.is_running()
    assert b.start_run(app, background=False) is not None


def test_on_cycle_tick_throttles(app):
    rt = StubRuntime()
    b = EchoBridge(runtime=rt)
    b.on_cycle_tick(app)
    b._thread.join(5)
    b.on_cycle_tick(app)  # inside the interval: no second run
    assert len(rt.calls) == 1
    b._last_started -= 31 * 60
    b.on_cycle_tick(app)
    b._thread.join(5)
    assert len(rt.calls) == 2


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

@pytest.fixture
def registered(monkeypatch):
    from planet_maiko.plugins import loader
    b = EchoBridge(runtime=StubRuntime(payload(item())))
    monkeypatch.setattr(loader, "_plugins", [b])
    return b


def test_api_list_bridges_empty(client, monkeypatch):
    from planet_maiko.plugins import loader
    monkeypatch.setattr(loader, "_plugins", [])
    resp = client.get("/api/bridges")
    assert resp.status_code == 200 and resp.get_json() == []


def test_api_run_and_list(client, registered):
    resp = client.post("/api/bridges/echo_bridge/run")
    assert resp.status_code == 202
    run_id = resp.get_json()["run_id"]
    registered._thread.join(5)

    data = client.get("/api/bridges").get_json()
    assert len(data) == 1
    s = data[0]
    assert s["name"] == "echo_bridge" and s["label"] == "Echo"
    assert s["enabled"] is True and s["interval_minutes"] == 30
    assert s["running"] is False
    assert s["last_run"]["id"] == run_id and s["last_run"]["status"] == "success"
    assert s["watermark"] is not None
    assert len(s["history"]) == 1


def test_api_run_refuses_while_running(client, registered):
    gate = threading.Event()
    registered.runtime.gate = gate
    try:
        assert client.post("/api/bridges/echo_bridge/run").status_code == 202
        resp = client.post("/api/bridges/echo_bridge/run")
        assert resp.status_code == 409
        assert client.get("/api/bridges").get_json()[0]["running"] is True
    finally:
        gate.set()
        registered._thread.join(5)


def test_api_run_unknown_and_disabled(client, registered):
    assert client.post("/api/bridges/nope/run").status_code == 404
    registered.enabled = False
    assert client.post("/api/bridges/echo_bridge/run").status_code == 400
