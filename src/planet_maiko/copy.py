"""User-facing names and themed nouns for backend-emitted text.

Mirror of ``frontend/src/copy.js``. Keep the two in sync. Use these for
anything a person reads: overview headings, memo titles, CLI help and
banner output. Do NOT use them for code identifiers, routes, DB fields,
config keys, the ``maiko`` CLI command or the ``planet_maiko`` package,
which keep their original names.
"""

APP_NAME = "Grove"
HOST_NAME = "Host"

NOUNS = {
    # The group of agents and the Agents page (was "Pack").
    "crew": "Crew",
    # Incoming notifications from pollers (was "pupdate").
    "update": "update",
    "updates": "updates",
    # End-of-day agent reflection session (was "Pack Insights" / "campfire").
    "retro": "Retro",
    # Chat with the host (was "Ask Maiko").
    "ask_host": f"Ask {HOST_NAME}",
    # Knowledge page (was "Lore").
    "knowledge": "Knowledge",
    # Automations page.
    "workshop": "Workshop",
}
