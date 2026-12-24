from datetime import datetime, timezone

from planet_maiko.database import db, iso_utc


class BridgeRun(db.Model):
    """One run of a Claude bridge (plugins/bridge.py).

    A bridge runs headless `claude -p` against read-only MCP tools and
    ingests the JSON it returns. Each run gets a row here so Settings →
    Sources can show status/history and so the next run knows where to
    pick up: the bridge's watermark is the `started_at` of its most
    recent `success` row (see BridgePlugin.watermark()). Failed runs never
    move the watermark, so the next run re-covers the same window.

    status: running | success | failed
    trigger: schedule | manual
    """

    __tablename__ = "bridge_runs"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    bridge = db.Column(db.String(100), nullable=False, index=True)
    trigger = db.Column(db.String(20), nullable=False, default="manual")
    status = db.Column(db.String(20), nullable=False, default="running", index=True)
    started_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
        index=True,
    )
    finished_at = db.Column(db.DateTime, nullable=True)
    # The `since` this run asked Claude to cover (previous watermark or
    # now - lookback on first run).
    since = db.Column(db.DateTime, nullable=True)
    items_received = db.Column(db.Integer, nullable=False, default=0)
    items_accepted = db.Column(db.Integer, nullable=False, default=0)
    items_dropped = db.Column(db.Integer, nullable=False, default=0)
    error = db.Column(db.Text, nullable=True)
    cost_usd = db.Column(db.Float, nullable=True)
    # Audit trail: exactly which tools this run was allowed to call, and
    # which configured entries the safety guard refused.
    allowed_tools = db.Column(db.JSON, default=list)
    rejected_tools = db.Column(db.JSON, default=list)
    # Free-form run details: drop reasons, created/duplicate counts,
    # permission denials reported by the CLI.
    details = db.Column(db.JSON, default=dict)

    def to_dict(self):
        return {
            "id": self.id,
            "bridge": self.bridge,
            "trigger": self.trigger,
            "status": self.status,
            "started_at": iso_utc(self.started_at),
            "finished_at": iso_utc(self.finished_at),
            "since": iso_utc(self.since),
            "items_received": self.items_received,
            "items_accepted": self.items_accepted,
            "items_dropped": self.items_dropped,
            "error": self.error,
            "cost_usd": self.cost_usd,
            "allowed_tools": self.allowed_tools or [],
            "rejected_tools": self.rejected_tools or [],
            "details": self.details or {},
        }
