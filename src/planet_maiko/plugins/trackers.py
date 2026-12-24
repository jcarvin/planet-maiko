"""Issue-tracker abstraction.

Tasks and projects used to talk to Linear directly. This module puts a
small interface in between so another tracker (Jira) can plug in
without touching every call site.

Pieces:

- ``IssueTracker``: the interface every tracker implements.
- ``LinearTracker``: wraps the existing helpers in
  ``plugins/builtin/linear.py`` and ``plugins/clients/linear_client.py``.
- A registry: ``get_tracker(kind)`` and ``get_active_tracker()``. The
  active tracker comes from the ``tracker.active`` config key
  ("linear" | "jira" | "none"). For back-compat, an unset/"none" value
  with ``linear.enabled: true`` resolves to Linear.
- The task link: ``task.extra["tracker"] = {kind, id, key, url,
  sync_close}``. ``get_task_link()`` reads it, falling back to the
  legacy ``linear_*`` keys, and ``backfill_task_links()`` writes the
  generic dict onto old rows once at startup.
"""

import logging

logger = logging.getLogger(__name__)

TRACKER_KINDS = ("linear", "jira", "none")
CLOSE_STATE_TYPES = ("completed", "canceled")


class IssueTracker:
    """Interface for an external issue tracker.

    Subclasses set ``name`` (the config/link kind, e.g. "linear") and
    ``display_name`` (what the UI shows, e.g. "Linear").
    """

    name = "none"
    display_name = "None"

    def create_issue(self, task, description, **opts):
        """Create an issue from a Maiko task.

        ``opts`` are tracker-specific fields from the request body.
        Returns a dict with at least ``id``, ``key``, ``url``. Raises
        ValueError for user-fixable problems (missing config) and any
        other exception for upstream failures.
        """
        raise NotImplementedError

    def transition(self, task, state_type):
        """Move the task's linked issue to a terminal state.

        ``state_type`` is "completed" or "canceled". Returns True when
        a transition was pushed, False when there was nothing to do.
        """
        raise NotImplementedError

    def fetch_projects(self):
        """Upsert the tracker's projects into Maiko projects.

        Returns ``{"created": n, "updated": n}``.
        """
        raise NotImplementedError

    def import_issues(self):
        """Import the user's assigned issues as Maiko tasks.

        Returns stats with ``tasks_created``, ``tasks_skipped``,
        ``projects_created``, ``projects_updated``.
        """
        raise NotImplementedError

    def link_task(self, extra, issue, **opts):
        """Record a newly created issue on a task's ``extra`` dict
        (mutated in place). The default writes only the generic link.
        """
        extra["tracker"] = {
            "kind": self.name,
            "id": issue.get("id"),
            "key": issue.get("key"),
            "url": issue.get("url"),
            "sync_close": bool(opts.get("sync_close")),
        }
        return extra


class LinearTracker(IssueTracker):
    name = "linear"
    display_name = "Linear"

    @staticmethod
    def _config():
        from planet_maiko.config import load_config
        return load_config().get("linear") or {}

    @staticmethod
    def _client():
        from planet_maiko.plugins.clients.linear_client import LinearClient
        return LinearClient()

    def _api_key(self):
        api_key = self._config().get("api_key")
        if not api_key:
            raise ValueError("Linear API key not configured. Set it in Settings.")
        return api_key

    def create_issue(self, task, description, **opts):
        from planet_maiko.plugins.builtin.linear import MAIKO_TO_LINEAR_PRIORITY

        linear_cfg = self._config()
        team_id = opts.get("team_id") or linear_cfg.get("team_id")
        if not team_id:
            raise ValueError("Linear team not configured — pick one in Settings")

        # Priority: explicit numeric > mapped from task priority name.
        priority = opts.get("priority")
        if priority is None:
            priority = MAIKO_TO_LINEAR_PRIORITY.get(
                (task.priority or "normal").lower(), 3,
            )

        # Due date: explicit > task.due_date. Linear wants YYYY-MM-DD.
        due_date = opts.get("due_date")
        if due_date is None and task.due_date is not None:
            try:
                due_date = task.due_date.isoformat()
            except Exception:
                due_date = None

        issue = self._client().create_issue(
            team_id=team_id,
            title=opts.get("title") or task.title,
            description=description,
            stateId=opts.get("state_id"),
            priority=priority,
            estimate=opts.get("estimate"),
            assigneeId=opts.get("assignee_id"),
            labelIds=opts.get("label_ids") or None,
            cycleId=opts.get("cycle_id"),
            projectId=opts.get("project_id") or linear_cfg.get("default_project_id"),
            parentId=opts.get("parent_id"),
            dueDate=due_date,
        )
        return {
            "id": issue.get("id"),
            "key": issue.get("identifier"),
            "url": issue.get("url"),
            "title": issue.get("title"),
            "team_id": team_id,
        }

    def link_task(self, extra, issue, **opts):
        # Keep writing the legacy keys: the Linear poller's status sync
        # and dedup still look up tasks by extra.linear_id.
        extra["linear_id"] = issue.get("id")
        extra["linear_identifier"] = issue.get("key")
        extra["linear_url"] = issue.get("url")
        extra["linear_team_id"] = issue.get("team_id")
        # Persist cycle membership from the modal payload — the next
        # poll's sync_statuses() keeps it fresh if the issue moves.
        if opts.get("cycle_id"):
            extra["linear_cycle_id"] = opts.get("cycle_id")
            if opts.get("cycle_number") is not None:
                extra["linear_cycle_number"] = opts.get("cycle_number")
            if opts.get("cycle_name"):
                extra["linear_cycle_name"] = opts.get("cycle_name")
        if opts.get("sync_close"):
            extra["linear_sync_close"] = True
        super().link_task(extra, issue, **opts)
        if issue.get("team_id"):
            extra["tracker"]["team_id"] = issue.get("team_id")
        return extra

    def transition(self, task, state_type):
        link = get_task_link(task) or {}
        issue_id = link.get("id") or link.get("key")
        if not issue_id:
            return False
        team_id = link.get("team_id")
        if not team_id:
            # Fallback to the configured team. Works when the issue was
            # created against it (the common case).
            team_id = self._config().get("team_id")
        if not team_id:
            logger.warning(f"[linear-sync] No team_id for task {task.id}, skipping")
            return False

        client = self._client()
        meta = client.team_meta(team_id)
        target_state = next(
            (s for s in (meta.get("states") or [])
             if s.get("type") == state_type),
            None,
        )
        if not target_state:
            logger.warning(
                f"[linear-sync] Team {team_id} has no {state_type!r} state"
            )
            return False
        client.update_issue(issue_id, stateId=target_state["id"])
        logger.info(
            f"[linear-sync] Pushed {state_type} to Linear issue "
            f"{link.get('key')} ({issue_id})"
        )
        return True

    def fetch_projects(self):
        from planet_maiko.plugins.builtin.linear import LinearPlugin
        return LinearPlugin().import_led_projects(self._api_key())

    def import_issues(self):
        from planet_maiko.plugins.builtin.linear import LinearPlugin
        return LinearPlugin.import_issues(self._api_key())


# ── Registry ────────────────────────────────────────────────────────

_REGISTRY = {
    "linear": LinearTracker,
}


def register_tracker(cls):
    """Register an IssueTracker subclass under its ``name``."""
    _REGISTRY[cls.name] = cls
    return cls


def get_tracker(kind):
    """Instantiate the tracker registered under ``kind``, or None."""
    cls = _REGISTRY.get((kind or "").lower())
    return cls() if cls else None


def active_tracker_kind(config=None):
    """Resolve which tracker kind is active.

    ``tracker.active`` wins when it names a tracker. When it's unset or
    "none", an enabled Linear integration still counts as active so
    existing Linear users see no change.
    """
    if config is None:
        from planet_maiko.config import load_config
        config = load_config()
    active = str(((config.get("tracker") or {}).get("active")) or "none").lower()
    if active not in TRACKER_KINDS:
        logger.warning(f"[tracker] Unknown tracker.active {active!r}, treating as none")
        active = "none"
    if active == "none" and (config.get("linear") or {}).get("enabled"):
        active = "linear"
    return active


def get_active_tracker(config=None):
    """Return the active IssueTracker instance, or None."""
    kind = active_tracker_kind(config)
    if kind == "none":
        return None
    return get_tracker(kind)


# ── Task link shim ──────────────────────────────────────────────────

def _extra_of(task_or_extra):
    if isinstance(task_or_extra, dict):
        return task_or_extra, None
    return (getattr(task_or_extra, "extra", None) or {}), getattr(task_or_extra, "url", None)


def legacy_linear_link(extra, task_url=None):
    """Build a generic link dict from legacy ``linear_*`` keys, or None."""
    linear_id = extra.get("linear_id")
    key = extra.get("linear_identifier") or extra.get("identifier")
    if not (linear_id or extra.get("linear_identifier")):
        return None
    url = extra.get("linear_url")
    if not url and task_url and "linear.app" in task_url:
        url = task_url
    link = {
        "kind": "linear",
        "id": linear_id,
        "key": key,
        "url": url,
        "sync_close": bool(extra.get("linear_sync_close")),
    }
    if extra.get("linear_team_id"):
        link["team_id"] = extra.get("linear_team_id")
    return link


def get_task_link(task_or_extra):
    """Return the task's tracker link dict, or None.

    Accepts a Task or its ``extra`` dict. Prefers ``extra["tracker"]``
    and falls back to the legacy Linear keys.
    """
    extra, task_url = _extra_of(task_or_extra)
    link = extra.get("tracker")
    if isinstance(link, dict) and link.get("kind"):
        return link
    return legacy_linear_link(extra, task_url)


def backfill_task_links():
    """One-time startup pass: write ``extra["tracker"]`` onto tasks
    that only carry legacy ``linear_*`` keys. Idempotent — tasks that
    already have a link are skipped. Returns the number updated.
    """
    from planet_maiko.database import db
    from planet_maiko.models.task import Task

    updated = 0
    for task in Task.query.all():
        extra = task.extra or {}
        if isinstance(extra.get("tracker"), dict) and extra["tracker"].get("kind"):
            continue
        link = legacy_linear_link(extra, task.url)
        if not link:
            continue
        new_extra = dict(extra)
        new_extra["tracker"] = link
        task.extra = new_extra
        updated += 1
    if updated:
        db.session.commit()
    return updated


def push_close_to_tracker(task, state_type):
    """Best-effort close-sync: if the task's link opted in, transition
    the linked issue. Dispatches on the link's kind (not the active
    tracker) so an issue keeps syncing with the tracker it lives in.
    Never raises.
    """
    link = get_task_link(task)
    if not link or not link.get("sync_close"):
        return False
    tracker = get_tracker(link.get("kind"))
    if tracker is None:
        logger.warning(
            f"[tracker-sync] No tracker registered for {link.get('kind')!r}, "
            f"task {task.id}"
        )
        return False
    try:
        return bool(tracker.transition(task, state_type))
    except Exception as e:
        logger.warning(f"[{tracker.name}-sync] close-sync failed for task {task.id}: {e}")
        return False
