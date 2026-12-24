/**
 * Active issue tracker ({active, display_name}) from GET /api/tracker.
 * Cached for the page lifetime; active is "none" when no tracker is
 * configured, in which case tracker buttons should be hidden.
 */

import { useEffect, useState } from "react";
import { api } from "../api/client";

const NONE = { active: "none", display_name: null };
let _cached = null;
let _inflight = null;

function loadTracker() {
  if (_cached) return Promise.resolve(_cached);
  if (!_inflight) {
    _inflight = api
      .getTracker()
      .then((t) => {
        _cached = t && t.active ? t : NONE;
        return _cached;
      })
      .catch(() => NONE)
      .finally(() => {
        _inflight = null;
      });
  }
  return _inflight;
}

export function useTracker() {
  const [tracker, setTracker] = useState(_cached || NONE);
  useEffect(() => {
    let cancelled = false;
    loadTracker().then((t) => {
      if (!cancelled) setTracker(t);
    });
    return () => {
      cancelled = true;
    };
  }, []);
  return tracker;
}
