"""Focused tests for document formats, retry controls and transaction safety."""

import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from zipfile import ZipFile

from canvas_agent.client import CanvasClient, CanvasError
from canvas_agent.extraction import ExtractionError, extract_document
from canvas_agent.index import Resource, bind_account, open_index, save_run, search


class ExtendedClientTests(unittest.TestCase):
    @patch("canvas_agent.client.time.sleep")
    def test_connection_errors_retry_with_configured_timeout(self, sleep):
        client = CanvasClient(
            "https://school.example", "fixture-token", timeout=5, max_retries=1
        )
        with patch.object(
            client.opener, "open", side_effect=URLError("fixture-token")
        ) as request:
            with self.assertRaisesRegex(
                CanvasError, "Could not reach Canvas"
            ) as caught:
                client.list_items("courses")
        self.assertNotIn("fixture-token", str(caught.exception))
        self.assertEqual(request.call_count, 2)
        self.assertTrue(
            all(call.kwargs["timeout"] == 5 for call in request.call_args_list)
        )
        sleep.assert_called_once_with(1)

    @patch("canvas_agent.client.time.sleep")
    def test_does_not_retry_before_long_retry_after(self, sleep):
        client = CanvasClient("https://school.example", "fixture-token")
        with patch.object(
            client.opener,
            "open",
            side_effect=HTTPError(
                client.base_url, 429, "rate", {"Retry-After": "1000"}, io.BytesIO()
            ),
        ) as request:
            with self.assertRaises(CanvasError):
                client.list_items("courses")
        self.assertEqual(request.call_count, 1)
        sleep.assert_not_called()

    @patch("canvas_agent.client.time.sleep")
    def test_permanent_statuses_do_not_retry(self, sleep):
        client = CanvasClient("https://school.example", "fixture-token")
        for code in (400, 401, 403, 404):
            with (
                self.subTest(code=code),
                patch.object(
                    client.opener,
                    "open",
                    side_effect=HTTPError(
                        client.base_url, code, "fixture-token", {}, io.BytesIO()
                    ),
                ) as request,
            ):
                with self.assertRaises(CanvasError) as caught:
                    client.list_items("courses")
                self.assertEqual(caught.exception.status_code, code)
                self.assertEqual(request.call_count, 1)
                self.assertNotIn("fixture-token", str(caught.exception))
        sleep.assert_not_called()


class DocumentTests(unittest.TestCase):
    def test_txt_markdown_and_docx_extract_without_optional_parsers(self):
        with (
            TemporaryDirectory() as folder,
            patch(
                "canvas_agent.extraction.require_extractors", side_effect=AssertionError
            ),
        ):
            root = Path(folder)
            for ext in (".txt", ".md"):
                file = root / ("lecture" + ext)
                file.write_text(
                    "Chapter 1\nÅngström and gradients", encoding="utf-8-sig"
                )
                self.assertIn("Ångström", extract_document(file)["text"])
            doc = root / "notes.docx"
            with ZipFile(doc, "w") as archive:
                archive.writestr(
                    "word/document.xml",
                    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    "<w:body><w:p><w:r><w:t>Vector fields</w:t></w:r></w:p>"
                    "<w:p><w:r><w:t>Stokes</w:t></w:r></w:p></w:body></w:document>",
                )
            result = extract_document(doc)
            self.assertIn("Vector fields\nStokes", result["text"])
            self.assertEqual(result["status"], "ok")

    def test_corrupt_and_unsupported_documents_are_reported(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            bad = root / "broken.docx"
            bad.write_bytes(b"not a zip")
            with self.assertRaisesRegex(ExtractionError, "Could not parse"):
                extract_document(bad)
            with self.assertRaisesRegex(ExtractionError, "Unsupported"):
                extract_document(root / "legacy.ppt")


class IndexTests(unittest.TestCase):
    def test_unique_keys_and_utf8_in_local_search(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "index.sqlite3"
            with open_index(path, create=True) as db:
                bind_account(db, "https://school.example", 7)
                old = Resource(10, "page", "1", "Ångström", "https://school.example/1")
                updated = Resource(10, "page", "1", "Ångström paper", old.url)
                report = save_run(
                    db, [old, updated], {"started_at": "t1", "completed_at": "t2"}
                )
                self.assertEqual((report["new"], report["updated"]), (1, 0))
            with open_index(path) as db:
                rows = search(db, "ångström")
                self.assertEqual([r["title"] for r in rows], ["Ångström paper"])
                self.assertEqual(rows[0]["observed_at"], "t2")

    def test_save_run_reverts_rows_on_bad_resource_payload(self):
        with TemporaryDirectory() as folder:
            with open_index(Path(folder) / "local.sqlite3", create=True) as db:
                normal = Resource(
                    10, "page", "1", "Added first", "https://school.example/1"
                )
                bad = Resource(
                    10,
                    "page",
                    "2",
                    "Cannot save",
                    "https://school.example/2",
                    data={"unsupported": object()},
                )
                with self.assertRaises(TypeError):
                    save_run(
                        db, [normal, bad], {"started_at": "t1", "completed_at": "t2"}
                    )
                self.assertEqual(search(db, "Added"), [])
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0
                )
