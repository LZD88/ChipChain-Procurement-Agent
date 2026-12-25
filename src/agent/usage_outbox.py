"""Local outbox for metering when both MySQL write paths fail."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3


def outbox_path(storage) -> Path | None:
    settings = getattr(storage, "settings", None)
    if settings is None:
        return None
    root = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/state") / "ChipSupply"
    directory = Path(os.getenv("AGENT_USAGE_OUTBOX_DIR") or root / "usage-outbox")
    target = json.dumps([settings.host, settings.port, settings.database]).encode()
    return directory / (sha256(target).hexdigest() + ".sqlite3")


@contextmanager
def _open(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS pending (
            request_id TEXT PRIMARY KEY, owner TEXT NOT NULL, completed TEXT NOT NULL, payload TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS pending_time ON pending(completed)")
        yield db


def _project(summary):
    # Exclude conversation text, links, identifiers for threads and callback metadata.
    row = {key: summary.get(key) for key in
           ("requestId", "owner", "outcome", "route", "taskType", "durationSeconds")}
    usage = summary.get("usage") or {}
    fields = ("inputTokens", "outputTokens", "modelCalls", "usageCalls", "pricedCalls", "knownCosts")
    row["usage"] = {key: usage[key] for key in (*fields, "usageState", "costState",
                    "accountingVersion", "accountingScope", "priceFingerprint") if key in usage}
    row["usage"]["byModel"] = [{k: model[k] for k in (*fields, "model") if k in model}
                               for model in usage.get("byModel") or []]
    stamp = summary.get("completedAt")
    when = datetime.fromisoformat(stamp) if stamp else datetime.now(timezone.utc)
    return (summary["requestId"], summary["owner"], when.astimezone(timezone.utc).isoformat(), json.dumps(row))


def enqueue(path: Path, summaries) -> None:
    with _open(path) as db:
        db.executemany("INSERT INTO pending VALUES (?,?,?,?) ON CONFLICT(request_id) DO NOTHING",
                       map(_project, summaries))


def has_pending(path: Path, owner: str | None, start: datetime, end: datetime) -> bool:
    if not path.exists():
        return False
    with _open(path) as db:
        return db.execute("""SELECT 1 FROM pending WHERE completed >= ? AND completed < ?
                             AND (? IS NULL OR owner=?) LIMIT 1""",
                          (start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat(),
                           owner, owner)).fetchone() is not None


def pending_batch(path: Path, limit: int) -> list:
    if not path.exists():
        return []
    with _open(path) as db:
        rows = db.execute("SELECT completed,payload FROM pending ORDER BY completed LIMIT ?", (limit,))
        return [(datetime.fromisoformat(stamp).replace(tzinfo=None), json.loads(payload))
                for stamp, payload in rows]


def acknowledge(path: Path, batch) -> None:
    with _open(path) as db:
        db.executemany("DELETE FROM pending WHERE request_id=?", [(row["requestId"],) for _, row in batch])
