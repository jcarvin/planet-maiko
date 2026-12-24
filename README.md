# Grove (working name)

A personal fork of [Planet Maiko](https://github.com/bkawa-bot/planet-maiko): a local, single-user developer dashboard with agent orchestration.

This fork is being reworked for a Jira, Slack, Datadog, Fullstory, Google Calendar, GitHub and PagerDuty workflow, with a calm, natural look. A woodland theme is in progress. The product name ("Grove") and the host's name are placeholders, set in `frontend/src/copy.js` and `src/planet_maiko/copy.py`.

## What it does

- **One view of your work.** Pollers pull updates from your tools into a Home page with a short daily overview, your calendar, and what is waiting on you.
- **Agent orchestration.** Runs coding, review and investigation agents in isolated git worktrees, with in-app diff review, chat with each agent, and a visual flow builder.
- **Memory that learns.** A local RAG index builds review rules from your PR history so agents stop repeating old mistakes.
- **Automations.** Small when/then rules for routine work.
- **Local.** Runs on your machine. No telemetry.

## Install

Needs Python 3.10+ and Node.js 18+.

```
git clone <this repo> && cd planet-maiko
make install
```

## Run

```
source .venv/bin/activate
maiko up
```

`maiko up` starts the backend and the frontend and opens the browser. Config and data live outside the repo (see `docs/fork/WORK_MACHINE.md`).

## Docs

- [Fork roadmap](docs/fork/ROADMAP.md): planned steps for this fork
- [Guide](docs/GUIDE.md): mental model, architecture, plugins, CLI reference
- [Feature list](docs/FEATURES.md)
- [CLAUDE.md](CLAUDE.md): rules for agents working on this repo

## Credit

Planet Maiko was created by [Brigitte Kawaguchi](https://github.com/bkawa-bot) ([github.com/bkawa-bot/planet-maiko](https://github.com/bkawa-bot/planet-maiko)). This fork builds on her work. See [LICENSE](LICENSE).
