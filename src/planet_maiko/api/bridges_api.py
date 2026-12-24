"""Claude bridge API: list bridges + their run history, and run one now.

    GET  /api/bridges              every loaded BridgePlugin: config summary,
                                   last run, recent history
    POST /api/bridges/<name>/run   start a run in a background thread;
                                   202 {run_id}, 409 if one is already running
"""

from flask import Blueprint, current_app, jsonify

bridges_bp = Blueprint("bridges", __name__)


def _find(name):
    from planet_maiko.plugins.bridge import get_bridges
    return next((b for b in get_bridges() if b.name == name), None)


@bridges_bp.route("/bridges", methods=["GET"])
def list_bridges():
    from planet_maiko.plugins.bridge import get_bridges
    return jsonify([b.summary() for b in get_bridges()])


@bridges_bp.route("/bridges/<name>/run", methods=["POST"])
def run_bridge(name):
    bridge = _find(name)
    if bridge is None:
        return jsonify({"error": f"Unknown bridge: {name}"}), 404
    if not bridge.is_enabled():
        return jsonify({"error": f"{bridge.label or name} is turned off. Enable it first."}), 400
    run_id = bridge.start_run(current_app._get_current_object(), trigger="manual")
    if run_id is None:
        return jsonify({"error": "A run is already in progress.", "running": True}), 409
    return jsonify({"status": "started", "bridge": name, "run_id": run_id}), 202
