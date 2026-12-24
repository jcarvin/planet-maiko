# Test & lint baseline

**Status: all green** as of ROADMAP step 0.3 (branch `0.3-test-repair`). Python 3.12 (uv), Node 22.

- `pytest`: 124 passed, 0 failed, 0 collection errors.
- `npm run lint`: 0 errors, 0 warnings.
- `npm run build`: passes.

Rule for every step from here on: **keep it all green.** New code needs its own passing tests.

## History

Upstream left the suite broken (recorded on `0.1-baseline`): 2 collection errors, 38 failing tests and lint errors. Nearly all came from tests that still targeted code upstream had moved or deliberately removed. Step 0.3 repaired them as follows.

### Tests deleted (code under test was deliberately removed upstream)

- `tests/test_auto_investigate.py`: `brain/pupdates/auto_investigate.py` was folded into Automations (00cce66).
- `tests/test_llm_triage_rate_limit.py`: LLM pupdate triage was ripped (76a4170).
- `tests/test_e2e_flow.py::TestCorrelator`: `brain/pupdates/correlator.py` was replaced by seeded Automations (00cce66).

### Tests updated (code moved or behavior deliberately changed)

- Conflict helpers (`UnionFind`, `_extract_methods_ast`, `_conflict_key`, ...) moved to `brain/awareness/conflicts/_helpers.py` (274e683).
- `scene._generate_creative_note` was removed (5e7fab9). Dropped the obsolete patch decorators and kept the assertions.
- Diff-review routes moved from `/tasks/<id>/` to `/jobs/<id>/` (7775e90).
- `Pupdate.read` was dropped (1e1f7c7). The prune test now keys on `brain_processed` and `ACTION_TYPES`.
- User-chosen agent names are kept verbatim. Only the random fallback name gets a tech suffix (b16bbd9, ab9c702).
- Single-signal learnings start as `incubating` (a93b77e).
- E2E: coding-agent helpers moved to `agents/runtime/scaffold.py`. The brain-cycle phase list changed (correlator and heartbeats gone, automations added). `/agents/assign` now enqueues an AgentJob. `agent_done` pupdates are record-only. Default skills are soft-deleted.

### Lint

Fixes were mechanical with no behavior change: unused vars, optional catch bindings and useless escapes. React-hooks compiler rules got targeted `eslint-disable-next-line` comments with a reason, because restructuring those effects would change runtime behavior.
