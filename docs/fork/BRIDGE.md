# The Claude bridge

Some sources (Slack for sure; maybe Google Calendar, Datadog and Fullstory) are only reachable through the MCP connectors on your own Claude Code. Getting at them any other way would need a workspace admin. A **bridge** runs headless `claude -p` on your machine with a short list of **read-only** MCP tools, asks for a strict JSON answer, and turns that answer into dashboard data.

Code lives in:
- `src/planet_maiko/plugins/bridge.py`: the `BridgePlugin` base class, the allowlist guard, the validator and the default ingest.
- `src/planet_maiko/models/bridge_run.py`: the `bridge_runs` table.
- `src/planet_maiko/api/bridges_api.py`: `GET /api/bridges` and `POST /api/bridges/<name>/run`.
- `frontend/src/components/settings/SourcesSection.jsx`: Settings → Sources.

## How a run works

1. **Schedule.** `on_cycle_tick` fires every brain cycle. It runs the bridge when `interval_minutes` has passed since the last run started (it reads the last start from `bridge_runs` after a restart). "Run now" (`POST /api/bridges/<name>/run`, or `force_poll(app)`) skips the interval check. Each run happens in a background thread with its own app context, and only one run per bridge can be going at a time (a second request gets `409`).
2. **Window.** `since` is the watermark (the `started_at` of the last successful run), capped at `lookback_hours` back. The first run uses `now - lookback_hours`. The watermark uses the start time, not the finish time, so that anything posted while a run is in progress gets picked up next time. The overlap is harmless because ingest dedups on `source_id`.
3. **Allowlist.** The bridge's `allowed_tools` entries are expanded (see "Patterns" below) and checked by the safety guard. Every allowed or refused entry is stored on the run row.
4. **Prompt.** The subclass's `build_prompt(since, config)` comes first. The base class then appends the read-only rules and the JSON contract.
5. **Call.** `ClaudeCodeRuntime.send_json` gets the allowlist, `model` (default `haiku`), `timeout_seconds`, `effort=low`, and the safety flags below.
6. **Validate.** The output must be `{"items": [...]}`. Invalid items are dropped and logged, and the reason is kept in `details.drops`. If the whole payload is bad (not JSON, or the wrong top-level shape), the run fails.
7. **Ingest.** The run row records `items_received / items_accepted / items_dropped`, `cost_usd`, and any `permission_denials` the CLI reported.

A failed run (CLI error, timeout, bad JSON, no safe tools) is marked `failed` with its error, and **the watermark does not move**, so the next run covers the same window again. A row still marked `running` after a server restart is set to `failed` ("Interrupted") the next time that bridge runs or is listed.

### Item schema

```json
{"items": [{
  "kind": "proposal | update | memo | task_update | metric",
  "source_id": "stable id, e.g. <channel_id>:<ts>",
  "title": "one line",
  "body": "detail or null",
  "url": "permalink or null",
  "priority": "low | normal | high | urgent",
  "task_ref": "task_update only: issue key or PR/issue URL",
  "key": "metric only", "value": 1.5, "unit": "metric only"
}]}
```

Validation rules:
- `source_id` and `title` are required, except on metrics. `source_id` can be at most 200 characters.
- An unknown priority becomes `normal`.
- A `url` that isn't http(s) is dropped from the item. The item itself is kept.
- A metric needs a `key` and a numeric `value`.

### Default ingest

| kind | becomes |
|---|---|
| `update` | A pupdate of type `<bridge>_update`. |
| `memo` | A pupdate of type `<bridge>_memo`, plus an `info` Memo linked to it (`source_pupdate_id`). |
| `proposal` | An `agent_proposal` pupdate created by `create_proposal_record()`, which is the same code that `POST /api/proposals` uses. It shows up in Home's proposal queue and is approved through `/api/proposals/<id>/approve`. The new task's `url` is the item's url. |
| `task_update` | An entry appended to `task.extra["activity"]` on the matched task. |
| `metric` | `planet_maiko.metrics.record_metric(...)`, once step D1 adds it. Until then the item is a no-op, counted in `details.metrics_skipped`. |

**Dedup.** Pupdate ids come from `_pupdate_id(bridge_name, source_id)`, the same deterministic scheme `emit_pupdates()` uses. If the id already exists, the item counts as a duplicate and nothing is written. `task_update` entries dedup on `(bridge, source_id)` within the task's activity list.

**Task matching (`task_ref`).** An open task matches when any of these is true:
- its `url` equals the ref (case and a trailing `/` are ignored),
- any string in `task.extra` equals the ref (this covers `tracker.key`/`tracker.url`, `linear_identifier`, PR URLs and so on),
- the ref is an issue key such as `ABC-123` and appears as a whole token in `task.url`.

If several tasks match, the most recently updated open task wins. If no task matches, the item is dropped with a logged reason.

**Activity entries.** Each entry is `{at, source, source_id, title, body, url, priority}`, and the newest 50 are kept. This was the lightest mechanism available: no new column and no new table. Nothing in the UI shows `extra.activity` yet. C2 (or a later UI step) should render it on the task card.

## Safety model

Bridges are read-only (CLAUDE.md, hard rule 4). There are several layers:

1. **Allowlist guard** (`check_allowlist`, a pure function with tests). Only exact `mcp__<server>__<tool>` names get through. The guard refuses:
   - built-in tools (`Bash`, `Write`, `Edit`, `WebFetch` and the rest),
   - server-wide entries (`mcp__slack`), which would allow every tool on that server,
   - patterns that didn't expand to exact names,
   - permission-rule arguments,
   - any tool whose **final name segment** contains a write-ish verb.

   The verb match is case-insensitive and works word by word. snake_case, kebab-case, dots and camelCase are all split, and an `un` prefix counts too. The verbs are:
   - required: `send post create update delete remove react write edit upload invite archive set`
   - extra caution: `reply add upsert insert patch put publish submit schedule assign move mark merge close cancel mute pin share approve trigger reset kick join leave rename modify transition ack acknowledge snooze dismiss`

   Refused entries are logged, stored on the run, and shown in Settings → Sources. If nothing is left after the guard, the run fails without calling Claude.
2. **No built-in tools.** The CLI runs with `--tools ""`, so Bash, file editing and web access don't exist in that session.
3. **`--permission-mode dontAsk`.** Any tool that isn't on `--allowedTools` is denied, even if your settings default to a looser mode.
4. **`--disallowedTools`.** This lists the built-in write tools, plus every known write-ish MCP tool on the servers in use. Deny rules beat allow rules, including any allow rules in your own `~/.claude/settings.json`.
5. **Prompt rules.** The appended contract tells the model never to send, post, reply, react, create, edit or delete anything.
6. `skip_permissions` / `--dangerously-skip-permissions` is never used.

Limits to be aware of:
- The verb guard is a backstop, not a whitelist. A write tool with an unusual name (for example `HassTurnOn`) gets through the guard if you list it. Only list tools you know are reads.
- If your own Claude settings `permissions.allow` pre-approves an MCP write tool, layer 4 only blocks it when the tool's name is known to the bridge (through `bridge.known_tools` or discovery) **and** it matches the verb list. Keep write tools out of your global allow rules.

## Finding your MCP tool names (work machine)

Connectors from claude.ai (Slack, Google Calendar and others) load in headless mode too. Their names look like `mcp__claude_ai_Slack__slack_read_channel`. Run this from a terminal:

```
claude -p "list your MCP tools with exact names, grouped by server, and say which are read-only" --tools ""
```

`--tools ""` means the answer can't involve running anything. Copy the exact names of the **read** tools into the bridge's config in `~/.maiko/config.yaml` (never into the repo):

```yaml
slack_bridge:
  enabled: true
  interval_minutes: 30
  allowed_tools:
    - mcp__claude_ai_Slack__slack_read_channel
    - mcp__claude_ai_Slack__slack_search_messages
```

**Patterns.** Entries may use globs (`mcp__claude_ai_Slack__*read*`). A glob is expanded against `bridge.known_tools` in config. If that list is empty, the bridge makes one discovery call to headless Claude with no tools allowed, and caches the result for 6 hours. The guard still runs on every expanded name, so `mcp__claude_ai_Slack__*` expands to that server's tools minus the write-ish ones. Exact names are more predictable, though: prefer them.

Shared runner settings live under `bridge:` in config:

```yaml
bridge:
  claude_bin: claude      # or an absolute path
  model: haiku            # cheap and fast
  timeout_seconds: 300
  known_tools: []         # optional exact names for pattern expansion
```

To check after a run, open Settings → Sources, or call `GET /api/bridges`. The latest run's `allowed_tools`, `rejected_tools` and `details.permission_denials` show exactly what Claude was allowed to call and what it tried to call anyway.

## Writing a bridge

Put it in `src/planet_maiko/plugins/builtin/<name>.py`. The loader picks up any `MaikoPlugin` subclass defined in that module.

```python
from planet_maiko.plugins.bridge import BridgePlugin


class SlackBridge(BridgePlugin):
    name = "slack_bridge"          # pupdate source + config key
    label = "Slack"                # Settings → Sources title
    default_interval_minutes = 30
    default_lookback_hours = 24

    def get_config_defaults(self):
        d = super().get_config_defaults()   # enabled, interval_minutes,
        d[self.name].update({               # lookback_hours, allowed_tools
            "channels": [],
            "include_dms": True,
        })
        return d

    def build_prompt(self, since, config):
        # Only the source-specific ask. The base class appends the
        # read-only rules, the time window and the JSON contract.
        return (
            f"Look through Slack for messages since {since.isoformat()} in "
            f"{', '.join(config.get('channels') or ['my DMs'])} that ask me "
            "to do something (kind=proposal) or need a reply (kind=memo). "
            "Use '<channel_id>:<ts>' as source_id and the permalink as url."
        )

    # Optional overrides:
    # def allowed_tools(self, config): ...   # default: config["allowed_tools"]
    # def ingest(self, items):               # default: self.default_ingest(items)
    #     out = self.default_ingest(items)   # returns {"created", "duplicates", "drops", ...}
    #     return out
    # def pupdate_type(self, kind): ...      # default: f"{self.name}_{kind}"
```

Notes:
- `build_prompt` runs inside an app context, so it can query the DB. C2 does this to list open tasks for `task_update` matching.
- Override `_ingest_<kind>` to change how a single kind is stored, and keep the rest of the default ingest.
- Pupdate types `<name>_update` and `<name>_memo` are registered for the Automation editor through `register_pupdate_types()`.
- Tests: stub the runtime by setting `bridge.runtime_factory = lambda claude_bin: stub`. The stub's `send_json(prompt, **kw)` returns `{"success": True, "parsed": {"items": [...]}, "total_cost_usd": 0.01}`. Then call `bridge.start_run(app, background=False)`. `tests/test_bridge.py` has a complete example (`EchoBridge`).
