"""Tests for the issue-tracker abstraction (plugins/trackers.py).

All Linear network calls are mocked; fixtures use invented data.
"""

from unittest.mock import MagicMock

import pytest

from planet_maiko.models.pupdate import Pupdate  # noqa: F401 (mapper registry)
from planet_maiko.models.project import Project  # noqa: F401 (mapper registry)
from planet_maiko.models.task import Task
from planet_maiko.plugins import trackers
from planet_maiko.plugins.trackers import (
    LinearTracker,
    active_tracker_kind,
    backfill_task_links,
    get_active_tracker,
    get_task_link,
    get_tracker,
    push_close_to_tracker,
)


def _cfg(active=None, linear_enabled=False, team_id="team-uuid-1"):
    cfg = {"linear": {"enabled": linear_enabled, "api_key": "lin_api_fake", "team_id": team_id}}
    if active is not None:
        cfg["tracker"] = {"active": active}
    return cfg


@pytest.fixture
def fake_config(monkeypatch):
    """Patch load_config with a mutable dict."""
    holder = {"cfg": _cfg()}
    monkeypatch.setattr("planet_maiko.config.load_config", lambda: holder["cfg"])
    return holder


@pytest.fixture
def fake_linear_client(monkeypatch):
    client = MagicMock()
    client.team_meta.return_value = {"states": [
        {"id": "state-started", "type": "started"},
        {"id": "state-done", "type": "completed"},
        {"id": "state-cancel", "type": "canceled"},
    ]}
    client.create_issue.return_value = {
        "id": "issue-uuid-9", "identifier": "ACME-42",
        "url": "https://linear.app/acme/issue/ACME-42", "title": "Fix the widget",
    }
    monkeypatch.setattr(LinearTracker, "_client", staticmethod(lambda: client))
    return client


# ── Registry / back-compat ──────────────────────────────────────────

def test_default_is_none():
    assert active_tracker_kind({}) == "none"
    assert get_active_tracker({}) is None
    assert active_tracker_kind(_cfg()) == "none"


def test_linear_enabled_without_tracker_key_resolves_to_linear():
    assert active_tracker_kind(_cfg(linear_enabled=True)) == "linear"
    assert isinstance(get_active_tracker(_cfg(linear_enabled=True)), LinearTracker)


def test_tracker_none_plus_linear_enabled_is_linear():
    assert active_tracker_kind(_cfg(active="none", linear_enabled=True)) == "linear"


def test_explicit_linear():
    assert active_tracker_kind(_cfg(active="linear")) == "linear"
    t = get_active_tracker(_cfg(active="linear"))
    assert t.name == "linear" and t.display_name == "Linear"


def test_jira_not_registered_yet_returns_none():
    assert active_tracker_kind(_cfg(active="jira", linear_enabled=True)) == "jira"
    assert get_active_tracker(_cfg(active="jira", linear_enabled=True)) is None


def test_unknown_value_falls_back_to_none():
    assert active_tracker_kind(_cfg(active="bogus")) == "none"


def test_get_tracker_by_kind():
    assert isinstance(get_tracker("linear"), LinearTracker)
    assert get_tracker("nope") is None
    assert get_tracker(None) is None


# ── Read shim ───────────────────────────────────────────────────────

def test_shim_prefers_generic_link():
    link = {"kind": "linear", "id": "a", "key": "ACME-1", "url": "u", "sync_close": True}
    extra = {"tracker": link, "linear_id": "stale"}
    assert get_task_link(extra) == link


def test_shim_reads_legacy_linear_keys():
    extra = {
        "linear_id": "issue-uuid-1", "linear_identifier": "ACME-7",
        "linear_url": "https://linear.app/acme/issue/ACME-7",
        "linear_team_id": "team-uuid-2", "linear_sync_close": True,
    }
    assert get_task_link(extra) == {
        "kind": "linear", "id": "issue-uuid-1", "key": "ACME-7",
        "url": "https://linear.app/acme/issue/ACME-7",
        "sync_close": True, "team_id": "team-uuid-2",
    }


def test_shim_imported_task_shape_uses_identifier_and_task_url():
    task = Task(id="task-acme-3", title="x", url="https://linear.app/acme/issue/ACME-3",
                extra={"linear_id": "issue-uuid-3", "identifier": "ACME-3"})
    link = get_task_link(task)
    assert link["key"] == "ACME-3"
    assert link["url"] == "https://linear.app/acme/issue/ACME-3"
    assert link["sync_close"] is False


def test_shim_unlinked_returns_none():
    assert get_task_link({}) is None
    assert get_task_link({"repo": "acme/widgets"}) is None
    assert get_task_link(Task(id="t", title="x", extra=None)) is None


# ── Backfill ────────────────────────────────────────────────────────

def test_backfill_is_idempotent(db):
    db.session.add_all([
        Task(id="t-legacy", title="legacy", extra={
            "linear_id": "issue-uuid-5", "linear_identifier": "ACME-5",
            "linear_sync_close": True,
        }),
        Task(id="t-plain", title="plain", extra={"repo": "acme/widgets"}),
        Task(id="t-new", title="new", extra={"tracker": {
            "kind": "linear", "id": "issue-uuid-6", "key": "ACME-6",
            "url": None, "sync_close": False,
        }}),
    ])
    db.session.commit()

    assert backfill_task_links() == 1
    legacy = db.session.get(Task, "t-legacy")
    assert legacy.extra["tracker"]["kind"] == "linear"
    assert legacy.extra["tracker"]["key"] == "ACME-5"
    assert legacy.extra["tracker"]["sync_close"] is True
    # Legacy keys are kept.
    assert legacy.extra["linear_id"] == "issue-uuid-5"
    assert "tracker" not in db.session.get(Task, "t-plain").extra
    assert db.session.get(Task, "t-new").extra["tracker"]["key"] == "ACME-6"

    assert backfill_task_links() == 0


# ── Close-sync dispatch ─────────────────────────────────────────────

def test_close_sync_skipped_without_opt_in(fake_config, fake_linear_client):
    task = Task(id="t1", title="x", extra={"linear_id": "issue-uuid-1"})
    assert push_close_to_tracker(task, "completed") is False
    fake_linear_client.update_issue.assert_not_called()


def test_close_sync_legacy_keys_push_completed(fake_config, fake_linear_client):
    task = Task(id="t1", title="x", extra={
        "linear_id": "issue-uuid-1", "linear_identifier": "ACME-1",
        "linear_team_id": "team-uuid-7", "linear_sync_close": True,
    })
    assert push_close_to_tracker(task, "completed") is True
    fake_linear_client.team_meta.assert_called_once_with("team-uuid-7")
    fake_linear_client.update_issue.assert_called_once_with("issue-uuid-1", stateId="state-done")


def test_close_sync_generic_link_canceled_uses_config_team(fake_config, fake_linear_client):
    task = Task(id="t1", title="x", extra={"tracker": {
        "kind": "linear", "id": "issue-uuid-2", "key": "ACME-2",
        "url": None, "sync_close": True,
    }})
    assert push_close_to_tracker(task, "canceled") is True
    fake_linear_client.team_meta.assert_called_once_with("team-uuid-1")
    fake_linear_client.update_issue.assert_called_once_with("issue-uuid-2", stateId="state-cancel")


def test_close_sync_dispatches_on_link_kind_not_active(fake_config, fake_linear_client):
    fake_config["cfg"] = _cfg(active="none", linear_enabled=False)
    task = Task(id="t1", title="x", extra={"linear_id": "i", "linear_sync_close": True})
    assert push_close_to_tracker(task, "completed") is True


def test_close_sync_unknown_kind_is_noop(fake_config, fake_linear_client):
    task = Task(id="t1", title="x", extra={"tracker": {"kind": "jira", "id": "1", "sync_close": True}})
    assert push_close_to_tracker(task, "completed") is False
    fake_linear_client.update_issue.assert_not_called()


def test_close_sync_swallows_errors(fake_config, fake_linear_client):
    fake_linear_client.update_issue.side_effect = RuntimeError("boom")
    task = Task(id="t1", title="x", extra={"linear_id": "i", "linear_sync_close": True})
    assert push_close_to_tracker(task, "completed") is False


def test_close_sync_no_matching_state(fake_config, fake_linear_client):
    fake_linear_client.team_meta.return_value = {"states": []}
    task = Task(id="t1", title="x", extra={"linear_id": "i", "linear_sync_close": True})
    assert push_close_to_tracker(task, "completed") is False
    fake_linear_client.update_issue.assert_not_called()


def test_done_endpoint_pushes_close(client, db, fake_config, fake_linear_client):
    db.session.add(Task(id="t-done", title="x", extra={
        "linear_id": "issue-uuid-8", "linear_sync_close": True,
    }))
    db.session.commit()
    resp = client.post("/api/tasks/t-done/done")
    assert resp.status_code == 200
    fake_linear_client.update_issue.assert_called_once_with("issue-uuid-8", stateId="state-done")


# ── Create endpoints ────────────────────────────────────────────────

def test_tracker_endpoint_none_returns_400(client, db, fake_config):
    db.session.add(Task(id="t-a", title="x"))
    db.session.commit()
    resp = client.post("/api/tasks/t-a/tracker", json={})
    assert resp.status_code == 400


@pytest.mark.parametrize("route", ["tracker", "linear"])
def test_create_writes_generic_and_legacy_link(route, client, db, fake_config, fake_linear_client):
    fake_config["cfg"] = _cfg(linear_enabled=True)
    db.session.add(Task(id="t-b", title="Fix the widget", priority="high"))
    db.session.commit()
    resp = client.post(f"/api/tasks/t-b/{route}", json={"sync_close": True, "cycle_id": "cyc-1"})
    assert resp.status_code == 201, resp.get_json()
    body = resp.get_json()
    assert body["linear_identifier"] == "ACME-42"
    assert body["tracker"]["kind"] == "linear"
    assert body["key"] == "ACME-42"

    kwargs = fake_linear_client.create_issue.call_args.kwargs
    assert kwargs["team_id"] == "team-uuid-1"
    assert kwargs["priority"] == 2
    assert kwargs["cycleId"] == "cyc-1"

    task = db.session.get(Task, "t-b")
    assert task.extra["tracker"] == {
        "kind": "linear", "id": "issue-uuid-9", "key": "ACME-42",
        "url": "https://linear.app/acme/issue/ACME-42", "sync_close": True,
        "team_id": "team-uuid-1",
    }
    assert task.extra["linear_id"] == "issue-uuid-9"
    assert task.extra["linear_identifier"] == "ACME-42"
    assert task.extra["linear_sync_close"] is True
    assert task.extra["linear_cycle_id"] == "cyc-1"
    assert task.url == "https://linear.app/acme/issue/ACME-42"

    again = client.post(f"/api/tasks/t-b/{route}", json={})
    assert again.get_json()["already_synced"] is True
    assert fake_linear_client.create_issue.call_count == 1


def test_tracker_info_endpoint(client, fake_config):
    assert client.get("/api/tracker").get_json() == {"active": "none", "display_name": None}
    fake_config["cfg"] = _cfg(linear_enabled=True)
    assert client.get("/api/tracker").get_json() == {"active": "linear", "display_name": "Linear"}


def test_import_tracker_merges_project_stats(client, fake_config, monkeypatch):
    fake_config["cfg"] = _cfg(active="linear")
    monkeypatch.setattr(LinearTracker, "import_issues", lambda self: {
        "tasks_created": 2, "tasks_skipped": 0, "projects_created": 1, "projects_updated": 0,
    })
    monkeypatch.setattr(LinearTracker, "fetch_projects", lambda self: {"created": 1, "updated": 3})
    resp = client.post("/api/tasks/import-tracker")
    assert resp.status_code == 200
    assert resp.get_json() == {
        "tasks_created": 2, "tasks_skipped": 0, "projects_created": 2, "projects_updated": 3,
    }


def test_registry_is_module_level():
    assert "linear" in trackers._REGISTRY
