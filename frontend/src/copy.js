/**
 * User-facing names and themed nouns, in one place.
 *
 * The product name, the host's name and the words for the app's
 * concepts are placeholders while the woodland rebrand settles. Change
 * them here and the UI follows. Code identifiers, routes and API
 * fields (pupdate, pack, maiko) are NOT renamed; only what a user
 * reads goes through this file.
 *
 * Backend mirror: src/planet_maiko/copy.py. Keep the two in sync.
 */

export const APP_NAME = "Grove";
export const HOST_NAME = "Host";

export const NOUNS = {
  // The group of agents and the Agents page (was "Pack").
  crew: "Crew",
  // Incoming notifications from pollers (was "pupdate").
  update: "update",
  updates: "updates",
  // End-of-day agent reflection session (was "Pack Insights" / "campfire").
  retro: "Retro",
  retroLibrary: "Retro library",
  // Chat with the host (was "Ask Maiko").
  askHost: `Ask ${HOST_NAME}`,
  // Knowledge page (was "Lore").
  knowledge: "Knowledge",
  knowledgePool: "Knowledge pool",
  // Automations page.
  workshop: "Workshop",
  // Active-agents avatar strip on the left edge (was "Pack dock").
  crewBar: "Crew bar",
};

/** Capitalize the first letter: cap(NOUNS.updates) -> "Updates". */
export const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : s);
