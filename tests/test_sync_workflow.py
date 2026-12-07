"""End-to-end tests for the real CLI, Canvas client and SQLite with fixture HTTP."""

import io
import json
import os
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from canvas_agent.cli import main

ORIGIN = "https://school.example"
TOKEN = "fixture-secret-86f902"
FILENAME = "Notes.md"


class Response(io.BytesIO):
    def __init__(self, value, headers=None):
        super().__init__(
            value if isinstance(value, bytes) else json.dumps(value).encode()
        )
        self.headers = headers or {}


class FixtureTransport:
    """A synthetic student with two courses; fail on unknown HTTP requests."""

    def __init__(self):
        self.calls = []
        self.failures = {}
        self.user_id = 7
        self.due = (datetime.now(UTC) + timedelta(days=3)).isoformat()
        self.slides = b"Lecture: Greens formula and line integrals."
        self.version = "2026-12-01T10:00:00Z"
        self.invalid_assignment = False

    def open(self, request, timeout):
        parsed = urlsplit(request.full_url)
        query = parse_qs(parsed.query)
        path = parsed.path.removeprefix("/api/v1/")
        assert timeout > 0
        assert request.get_method() == "GET"
        if parsed.hostname == "files.example" and path.endswith("downloads/notes"):
            assert parsed.hostname == "files.example"
            assert not request.get_header("Authorization")
            self.calls.append(path)
            return Response(self.slides)
        assert parsed.hostname == "school.example"
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        self.calls.append(path)
        if path in self.failures:
            failure = self.failures[path]
            if isinstance(failure, Exception):
                raise failure
            raise HTTPError(
                request.full_url, failure, TOKEN, {}, io.BytesIO(TOKEN.encode())
            )
        if path == "users/self/profile":
            return Response({"id": self.user_id, "name": "Private Name"})
        if path == "courses":
            state = query.get("enrollment_state")
            if state == ["invited_or_pending"]:
                return Response([])
            if state == ["completed"]:
                return Response([{"id": 20, "name": "Design"}])
            if query.get("page") == ["2"]:
                return Response(
                    [
                        {"id": 10, "name": "Calculus"},
                        {
                            "id": 20,
                            "name": "Design",
                            "enrollments": [{"enrollment_state": "completed"}],
                        },
                    ]
                )
            return Response(
                [{"id": 10, "name": "Calculus"}, {"invalid": True}],
                {"Link": '</api/v1/courses?page=2>; rel="next"'},
            )
        if path == "courses/10":
            return Response(
                {
                    "id": 10,
                    "name": "Calculus",
                    "default_view": "wiki",
                    "syllabus_body": '<p>Limits</p><a href="/courses/10/pages/linked">Linked</a>',
                }
            )
        if path == "courses/20":
            return Response(
                {"id": 20, "name": "Design", "syllabus_body": "<p>Architecture</p>"}
            )
        if path == "courses/10/front_page":
            return Response(
                {
                    "page_id": 51,
                    "url": "front",
                    "title": "Welcome",
                    "body": "<p>Course introduction</p>",
                }
            )
        if path == "courses/10/assignments":
            return Response(
                [
                    {
                        "id": 101,
                        "name": "Worksheet",
                        "due_at": "bad-date" if self.invalid_assignment else self.due,
                        "description": f"<p>Find critical points.</p><script>hidden_data()</script>{TOKEN}",
                        "html_url": f"{ORIGIN}/courses/10/assignments/101?verifier=hidden-link",
                        "submission": {
                            "workflow_state": None,
                            "score": 99,
                            "user_id": 999,
                        },
                    },
                    {"id": 102, "name": "No submission info"},
                ]
            )
        if path == "courses/10/modules":
            return Response([{"id": 201, "name": "Advanced topics", "position": 1}])
        if path == "courses/10/modules/201/items":
            return Response(
                [
                    {
                        "id": 301,
                        "type": "Page",
                        "title": "Linked",
                        "position": 1,
                        "page_url": "linked",
                    }
                ]
            )
        if path == "courses/10/pages":
            return Response([{"page_id": 50, "url": "linked"}])
        if path == "courses/10/pages/linked":
            return Response(
                {
                    "page_id": 50,
                    "url": "linked",
                    "title": "Linked page",
                    "body": "<h2>Extrema</h2><p>Use Lagrange multipliers.</p>",
                }
            )
        if path == "courses/10/files":
            return Response(
                [
                    {
                        "id": 501,
                        "filename": FILENAME,
                        "size": len(self.slides),
                        "modified_at": self.version,
                        "url": "https://files.example/downloads/notes?signature=never-export",
                    }
                ]
            )
        if path in ("announcements", "calendar_events"):
            scope = query["context_codes[]"][0]
            if scope == "course_20":
                return Response([])
            if path == "announcements":
                assert query.get("start_date") == ["2000-01-01"]
                return Response(
                    [
                        {
                            "id": 60,
                            "title": "New practice session",
                            "message": "<p>Review line integrals.</p>",
                            "html_url": f"{ORIGIN}/courses/10/discussion_topics/60",
                            "author": {"name": "Private Name"},
                        }
                    ]
                )
            assert query["all_events"] == ["true"]
            return Response(
                [{"id": 70, "title": "Practice session", "start_at": self.due}]
            )
        if path in (
            "courses/20/assignments",
            "courses/20/modules",
            "courses/20/pages",
            "courses/20/files",
        ):
            return Response([])
        raise AssertionError(f"Unmocked fixture request: {path}")


class SyncWorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "canvas.sqlite3"
        self.config = self.root / "config.local.toml"
        self.config.write_text(
            f'[canvas]\nbase_url = "{ORIGIN}"\n[files]\ndownload_dir = "{self.root.as_posix()}/files"\n',
            encoding="utf-8",
        )
        self.http = FixtureTransport()
        env = patch.dict(
            os.environ, {"CANVAS_API_TOKEN": TOKEN, "CANVAS_BASE_URL": ORIGIN}
        )
        self.addCleanup(env.stop)
        env.start()
        opener = patch("canvas_agent.client.build_opener", return_value=self.http)
        self.addCleanup(opener.stop)
        opener.start()

    def cli(self, *args):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(list(args))
        return code, output.getvalue(), error.getvalue()

    def sync(self, *opts, expected=0):
        status, out, error = self.cli(
            "sync",
            "--db",
            str(self.db),
            "--config",
            str(self.config),
            "--format",
            "json",
            "--retries",
            "0",
            *opts,
        )
        self.assertEqual(status, expected, out + error)
        self.assertNotIn(TOKEN, out + error)
        return json.loads(out) if out else error

    def test_auth_and_paginated_course_discovery(self):
        for command, expected in (("auth check", True), ("courses list", [10, 20])):
            code, out, errors = self.cli(
                *command.split(), "--config", str(self.config), "--format", "json"
            )
            self.assertEqual(code, 0, errors)
            result = json.loads(out)
            if isinstance(result, list):
                self.assertEqual([row["id"] for row in result], expected)
                self.assertEqual(result[1]["enrollment_states"], ["completed"])
            else:
                self.assertEqual(result, {"authenticated": expected})
        self.assertFalse(self.db.exists())

    def test_end_to_end_new_then_unchanged_incremental_and_full(self):
        first = self.sync("--include-files")
        self.assertEqual(first["new"], 14)
        self.assertEqual(first["courses_successful"], 2)
        self.assertEqual(first["files_downloaded"], 1)
        self.assertEqual(first["documents_parsed"], 1)
        second = self.sync("--include-files")
        self.assertEqual(
            (second["new"], second["updated"], second["unchanged"]), (0, 0, 14)
        )
        self.assertEqual(second["files_downloaded"], 0)
        self.assertEqual(second["document_text_reused"], 1)
        full = self.sync("--include-files", "--mode", "full")
        self.assertEqual(full["files_downloaded"], 1)
        self.assertEqual(full["documents_parsed"], 1)
        self.assertEqual(self.http.calls.count("/downloads/notes"), 2)
        self.assertNotIn("signature=", self.db.read_bytes().decode(errors="ignore"))

    def test_updated_deadline_and_document(self):
        self.sync("--course", "10", "--include-files")
        old_due = self.http.due
        self.http.due = (datetime.now(UTC) + timedelta(days=5)).isoformat()
        self.http.slides = b"Revised lecture notes on integration."
        self.http.version = "2026-12-06T10:00:00Z"
        changed = self.sync("--course", "10", "--include-files")
        deadline = next(c for c in changed["changes"] if c["kind"] == "assignment")
        self.assertEqual(deadline["previous_due_at"], old_due)
        self.assertEqual(deadline["due_at"], self.http.due)
        self.assertIn("document", {c["kind"] for c in changed["changes"]})
        self.assertEqual(changed["files_downloaded"], 1)

    def test_errors_are_partial_and_store_remains_searchable(self):
        self.sync("--include-files")
        self.http.failures["courses/10/modules/201/items"] = 403
        self.http.failures["courses/10/pages/linked"] = 404
        self.http.failures["courses/10/files"] = URLError(TOKEN)
        self.http.failures["courses/20/assignments"] = 503
        report = self.sync("--include-files", expected=2)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["courses_partial"], 2)
        self.assertEqual(
            {e["status_code"] for e in report["errors"]}, {403, 404, 503, None}
        )
        self.assertEqual(report["updated"], 0)
        code, out, err = self.cli(
            "search",
            "LAGRANGE",
            "--course",
            "10",
            "--db",
            str(self.db),
            "--format",
            "json",
        )
        self.assertEqual(code, 0, err)
        hit = json.loads(out)[0]
        self.assertEqual(hit["title"], "Linked page")
        self.assertEqual(hit["url"], f"{ORIGIN}/courses/10/pages/linked")
        self.assertIn(
            "last_observed_at",
            self.cli(
                "assignments", "upcoming", "--db", str(self.db), "--format", "json"
            )[1],
        )

    def test_search_filters_and_offline_report_do_not_call_canvas(self):
        first = self.sync("--include-files")
        count = len(self.http.calls)
        code, out, err = self.cli(
            "search",
            "integrals",
            "--db",
            str(self.db),
            "--course",
            "10",
            "--format",
            "json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            {row["kind"] for row in json.loads(out)}, {"announcement", "document"}
        )
        self.assertEqual(
            json.loads(
                self.cli(
                    "search",
                    "integrals",
                    "--db",
                    str(self.db),
                    "--course",
                    "20",
                    "--format",
                    "json",
                )[1]
            ),
            [],
        )
        self.assertEqual(
            json.loads(self.cli("report", "--db", str(self.db), "--format", "json")[1]),
            first,
        )
        self.assertEqual(len(self.http.calls), count)

    def test_invalid_assignment_preserves_previous_and_no_unknown_completion_guess(
        self,
    ):
        self.sync()
        self.http.invalid_assignment = True
        report = self.sync(expected=2)
        self.assertTrue(
            any("Invalid due date" in row["message"] for row in report["errors"])
        )
        code, out, err = self.cli(
            "assignments", "upcoming", "--db", str(self.db), "--format", "json"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual({row["status"] for row in json.loads(out)}, {"unknown"})
        conn = sqlite3.connect(self.db)
        with conn:
            data = [v[0] for v in conn.execute("SELECT data FROM resources")]
        conn.close()
        for forbidden in (
            TOKEN,
            "Private Name",
            "score",
            "user_id",
            "hidden_data",
            "hidden-link",
        ):
            self.assertFalse(any(forbidden in value for value in data), forbidden)

    def test_refuses_account_changes_without_replacing_index(self):
        self.sync()
        n = len(self.http.calls)
        self.http.user_id = 12
        self.assertIn("another Canvas account", self.sync(expected=1))
        self.assertEqual(self.http.calls[n:], ["users/self/profile"])

    def test_rejects_nonexistent_report_without_creating_database(self):
        self.assertEqual(self.cli("report", "--db", str(self.db))[0], 1)
        self.assertFalse(self.db.exists())

    def test_failed_auth_does_not_store_a_run_or_expose_token(self):
        self.http.failures["users/self/profile"] = 401
        self.assertIn("HTTP 401", self.sync(expected=1))
        self.assertEqual(self.http.calls, ["users/self/profile"])
        self.assertIn(
            "No completed synchronization", self.cli("report", "--db", str(self.db))[2]
        )

    def test_metadata_refresh_never_discards_document_text(self):
        self.sync("--include-files")
        self.sync()
        output = self.cli("search", "Greens", "--db", str(self.db), "--format", "json")[
            1
        ]
        self.assertEqual(json.loads(output)[0]["kind"], "document")
