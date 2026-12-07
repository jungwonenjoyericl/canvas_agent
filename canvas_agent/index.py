"""Private, local SQLite index for Canvas synchronization."""

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resources (
    course_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    url TEXT NOT NULL,
    data TEXT NOT NULL,
    digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (course_id, kind, external_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    report TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class Resource:
    """Searchable course resource with a stable Canvas identifier and provenance."""

    course_id: int
    kind: str
    external_id: str
    title: str
    url: str
    body: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@contextmanager
def open_index(path: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the index; offline operations do not create a missing database."""
    if create:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            try:
                path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass  # Another scheduler invocation created it first.
    if not path.is_file():
        raise ValueError("No sync database found. Run canvas-study sync first.")
    # Non-creating readers must not silently initialise a wrong or empty file.
    mode = "rw" if create else "ro"
    conn = sqlite3.connect(path.resolve().as_uri() + f"?mode={mode}", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and create:
            conn.executescript(
                f"BEGIN;{SCHEMA}PRAGMA user_version={SCHEMA_VERSION};COMMIT;"
            )
        elif version != SCHEMA_VERSION:
            raise ValueError("Unsupported or uninitialised sync database schema.")
        yield conn
    finally:
        conn.close()


def bind_account(conn: sqlite3.Connection, origin: str, user_id: int) -> str:
    """Keep independent student accounts out of the same index and cache."""
    account = hashlib.sha256(f"{origin}\0{user_id}".encode()).hexdigest()
    with conn:
        conn.execute("INSERT OR IGNORE INTO settings VALUES ('account', ?)", (account,))
        saved = conn.execute(
            "SELECT value FROM settings WHERE key='account'"
        ).fetchone()
        if saved[0] != account:
            raise ValueError(
                "This database belongs to another Canvas account. Use --db."
            )
    return account


def _resource_fields(resource: Resource) -> tuple[str, str]:
    payload = json.dumps(asdict(resource), ensure_ascii=False, sort_keys=True)
    return json.dumps(
        resource.data, ensure_ascii=False, sort_keys=True
    ), hashlib.sha256(payload.encode()).hexdigest()


def save_run(
    conn: sqlite3.Connection, resources: list[Resource], report: dict[str, Any]
) -> dict[str, Any]:
    """Atomically update observed resources and record the real outcome.

    Absence from a list or failed read is not proof of deletion. Such resources
    retain their last successfully observed data and time.
    """
    distinct = {(r.course_id, r.kind, r.external_id): r for r in resources}
    changes: list[dict[str, Any]] = []
    unchanged = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for key, resource in distinct.items():
            previous = conn.execute(
                "SELECT digest, data FROM resources "
                "WHERE course_id=? AND kind=? AND external_id=?",
                key,
            ).fetchone()
            payload, digest = _resource_fields(resource)
            if previous is None or previous["digest"] != digest:
                change = {
                    "type": "new" if previous is None else "updated",
                    "course_id": resource.course_id,
                    "kind": resource.kind,
                    "id": resource.external_id,
                    "title": resource.title,
                    "url": resource.url,
                }
                if previous is not None and resource.kind == "assignment":
                    old_due = json.loads(previous["data"]).get("due_at")
                    new_due = resource.data.get("due_at")
                    if old_due != new_due:
                        change.update(previous_due_at=old_due, due_at=new_due)
                changes.append(change)
            else:
                unchanged += 1
            conn.execute(
                """INSERT INTO resources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(course_id, kind, external_id) DO UPDATE SET
                   title=excluded.title, body=excluded.body, url=excluded.url,
                   data=excluded.data, digest=excluded.digest,
                   observed_at=excluded.observed_at""",
                (
                    *key,
                    resource.title,
                    resource.body,
                    resource.url,
                    payload,
                    digest,
                    report["completed_at"],
                ),
            )
        report = {
            **report,
            "new": sum(c["type"] == "new" for c in changes),
            "updated": sum(c["type"] == "updated" for c in changes),
            "unchanged": unchanged,
            "changes": changes,
        }
        conn.execute(
            "INSERT INTO runs (started_at, report) VALUES (?, ?)",
            (report["started_at"], json.dumps(report, ensure_ascii=False)),
        )
    return report


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    course_id: int | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search local titles and body text, prioritizing matches in titles."""
    query = query.strip().casefold()
    if not query or not 1 <= limit <= 100:
        raise ValueError("Provide a nonempty search and a limit between 1 and 100.")
    conn.create_function("fold", 1, str.casefold, deterministic=True)
    rows = conn.execute(
        """SELECT course_id, kind, external_id, title, body, url, observed_at
           FROM resources
           WHERE (? IS NULL OR course_id = ?)
             AND (instr(fold(title), ?) > 0 OR instr(fold(body), ?) > 0)
           ORDER BY instr(fold(title), ?) > 0 DESC, observed_at DESC, title, external_id
           LIMIT ?""",
        (course_id, course_id, query, query, query, limit),
    )
    results = []
    for row in rows:
        hit = dict(row)
        body = hit.pop("body")
        match = body.casefold().find(query)
        start = max(match - 60, 0)
        hit["excerpt"] = ("…" if start else "") + body[start : start + 240]
        if len(body) > start + 240:
            hit["excerpt"] += "…"
        results.append(hit)
    return results


def assignments(
    conn: sqlite3.Connection, course_id: int | None
) -> list[dict[str, Any]]:
    return [
        {**json.loads(row["data"]), "last_observed_at": row["observed_at"]}
        for row in conn.execute(
            """SELECT data, observed_at FROM resources WHERE kind='assignment'
               AND (? IS NULL OR course_id=?)""",
            (course_id, course_id),
        )
    ]


def latest_report(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute("SELECT report FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise ValueError("No completed synchronization report.")
    return json.loads(row["report"])
