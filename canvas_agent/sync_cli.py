"""Commands for persistent synchronization and local retrieval."""

import argparse
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import index
from .client import CanvasClient, CanvasError, JsonObject
from .config import load_settings
from .extraction import require_extractors
from .planner import prepare, render_markdown
from .storage import write_output
from .sync import discover_courses, synchronize

COMMANDS = frozenset({"auth", "courses", "sync", "assignments", "search", "report"})


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="canvas-study")
    subs = parser.add_subparsers(dest="command", required=True)
    for name in sorted(COMMANDS):
        sub = subs.add_parser(name)
        sub.add_argument("--format", choices=("text", "json"), default="text")
        if name in {"auth", "courses", "sync", "assignments"}:
            sub.add_argument("--config", type=Path, default=Path("config.local.toml"))
        if name in {"sync", "assignments", "search", "report"}:
            sub.add_argument(
                "--db", type=Path, default=Path("output/.state/canvas.sqlite3")
            )
        if name in {"assignments", "search"}:
            sub.add_argument("--course", type=_positive)
        if name in {"auth", "courses", "assignments"}:
            action = {"auth": "check", "courses": "list", "assignments": "upcoming"}[
                name
            ]
            sub.add_argument("action", choices=(action,))
        if name in {"auth", "courses", "sync"}:
            sub.add_argument("--timeout", type=_positive, default=30)
            sub.add_argument("--retries", type=int, default=2)
        if name == "sync":
            sub.add_argument("--course", type=_positive, action="append")
            sub.add_argument(
                "--mode", choices=("incremental", "full"), default="incremental"
            )
            sub.add_argument("--include-files", action="store_true")
            sub.add_argument(
                "--output", type=Path, help="Write the report to this file"
            )
        if name == "assignments":
            sub.add_argument("--days", type=_positive)
        if name == "search":
            sub.add_argument("query")
            sub.add_argument("--limit", type=_positive, default=20)
    return parser


def _report_text(report: JsonObject, zone: ZoneInfo) -> str:
    lines = [
        f"Canvas sync: {report['status']} ({report['mode']})",
        f"Started: {report['started_at']}",
        f"Completed: {report['completed_at']}",
        f"Courses: {report['courses_processed']} processed, {report['courses_successful']} complete, "
        f"{report['courses_partial']} partial, {report['courses_failed']} failed",
        "Resources: "
        + (
            ", ".join(
                f"{key}={value}" for key, value in sorted(report["resources"].items())
            )
            or "none"
        ),
        f"Files: {report['files_discovered']} found, {report['files_downloaded']} downloaded, "
        f"{report['files_reused']} downloads reused; {report['documents_parsed']} documents parsed, "
        f"{report['document_text_reused']} parsed texts reused",
        f"Changes: {report['new']} new, {report['updated']} updated, {report['unchanged']} unchanged",
        f"Errors: {len(report['errors'])}; warnings: {len(report['warnings'])}",
    ]
    for issue in report["errors"]:
        lines.append(
            f"- Course {issue['course_id']} / {issue['operation']}: {issue['message']}"
        )
    if report["upcoming"]:
        lines.append("Upcoming assignments (observed this run):")
        for item in report["upcoming"][:10]:
            due = datetime.fromisoformat(item["due_at"]).astimezone(zone)
            lines.append(f"- {due:%Y-%m-%d %H:%M %Z}: {item['title']} ({item['url']})")
    return "\n".join(lines)


def _json_text(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def main(argv: list[str]) -> int:
    """Return 0 for success, 1 for failure, 2 for an incomplete sync/CLI error."""
    args = _parser().parse_args(argv)
    try:
        data: object
        message: str
        output = getattr(args, "output", None)
        code = 0
        if args.command in {"auth", "courses", "sync"}:
            settings = load_settings(args.config)
            client = CanvasClient(
                settings.base_url,
                settings.token,
                timeout=args.timeout,
                max_retries=args.retries,
            )
        if args.command == "auth":
            profile = client.get_object("users/self/profile")
            if type(profile.get("id")) is not int or profile["id"] < 1:
                raise CanvasError("Canvas did not identify the authenticated account.")
            data, message = {"authenticated": True}, "Authenticated to Canvas."
        elif args.command == "courses":
            rows = discover_courses(client)
            data = rows
            message = (
                "\n".join(
                    f"{row['id']}  {row['name']}  {row.get('course_code') or ''}".rstrip()
                    for row in rows
                )
                or "No visible courses."
            )
        elif args.command == "sync":
            if args.include_files:
                require_extractors()
            if output and (
                output.resolve() == args.db.resolve()
                or output.resolve() == args.config.resolve()
            ):
                raise ValueError(
                    "Report output must not overwrite your database or config."
                )
            with index.open_index(args.db, create=True) as db:
                report = synchronize(
                    client,
                    db,
                    args.course or settings.course_ids,
                    settings.files,
                    mode=args.mode,
                    download=args.include_files,
                    cache_dir=settings.files.download_dir / ".sync",
                )
            data, message = report, _report_text(report, settings.zone)
            code = {"ok": 0, "partial": 2, "failed": 1}[report["status"]]
        elif args.command == "report":
            with index.open_index(args.db) as db:
                data = index.latest_report(db)
            message = _report_text(data, ZoneInfo("Europe/Stockholm"))
        elif args.command == "search":
            with index.open_index(args.db) as db:
                rows = index.search(
                    db, args.query, course_id=args.course, limit=args.limit
                )
            data = rows
            message = (
                "\n".join(
                    f"{row['title']} [{row['course_id']} / {row['kind']}] — {row['url']}\n  {row['excerpt']}"
                    for row in rows
                )
                or "No matching cached resources."
            )
        else:
            settings = load_settings(args.config, demo=True)
            now = datetime.now(UTC)
            with index.open_index(args.db) as db:
                cached = index.assignments(db, args.course)
            items = prepare(
                cached, now, settings.zone, args.days or settings.days_ahead, False
            )
            seen = {(r["course_id"], r["id"]): r["last_observed_at"] for r in cached}
            data = [
                {**item, "last_observed_at": seen[(item["course_id"], item["id"])]}
                for item in items
            ]
            message = (
                "Offline snapshot: dates may have changed since the last successful observation.\n\n"
                + render_markdown(items, settings.style, now, settings.zone)
            )
        text = _json_text(data) if args.format == "json" else message.rstrip()
        if output:
            write_output(output, text + "\n")
        else:
            print(text)
        return code
    except (CanvasError, ValueError, OSError, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
