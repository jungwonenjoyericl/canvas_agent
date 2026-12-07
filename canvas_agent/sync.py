"""Orchestrate authorized Canvas retrieval and resilient local indexing."""

import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from .client import CanvasClient, CanvasError, JsonObject, QueryValue
from .config import FileSettings
from .content import _body, prepare_course_content
from .discovery import discover_file_ids
from .files import add_file_content, referenced_files
from .index import Resource, bind_account, save_run
from .planner import assignment_due_date


def _text(value: object, default: str = "") -> str:
    return value if isinstance(value, str) and value else default


def source_url(value: object, origin: str, fallback: str = "") -> str:
    """Retain a navigation path, never a signed URL, credentials or its query."""
    raw = _text(value, fallback)
    if not raw:
        return ""
    try:
        url = urlsplit(urljoin(origin, raw))
    except ValueError:
        return fallback
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        return fallback
    return urlunsplit((url.scheme, url.netloc, url.path, "", ""))


def _id(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _scalar_data(raw: JsonObject, fields: Sequence[str]) -> JsonObject:
    return {
        k: raw[k]
        for k in fields
        if k in raw and isinstance(raw[k], (str, bool, int, float, type(None)))
    }


def discover_courses(
    client: CanvasClient, *, supplemental_errors: list[JsonObject] | None = None
) -> list[JsonObject]:
    """List visible student courses, including completed and invited when allowed."""
    params = {"enrollment_type": "student", "include[]": ["term"]}
    batches = [(None, client.list_items("courses", params))]
    for state in ("completed", "invited_or_pending"):
        try:
            batches.append(
                (
                    state,
                    client.list_items("courses", {**params, "enrollment_state": state}),
                )
            )
        except CanvasError as error:
            if supplemental_errors is None:
                raise
            supplemental_errors.append(
                {
                    "course_id": None,
                    "operation": f"courses ({state})",
                    "status_code": error.status_code,
                    "message": client.redact(str(error)),
                }
            )
    by_id: dict[int, JsonObject] = {}
    for requested_state, rows in batches:
        for course in rows:
            course_id = _id(course.get("id"))
            if course_id is None:
                continue
            data = _scalar_data(
                course, ("course_code", "workflow_state", "start_at", "end_at")
            )
            term = course.get("term")
            if isinstance(term, dict):
                data["term"] = _scalar_data(term, ("name", "start_at", "end_at"))
            enrollments = course.get("enrollments")
            states = set(by_id.get(course_id, {}).get("enrollment_states", []))
            if requested_state:
                states.add(requested_state)
            if isinstance(enrollments, list):
                states.update(
                    enrollment["enrollment_state"]
                    for enrollment in enrollments
                    if isinstance(enrollment, dict)
                    and isinstance(enrollment.get("enrollment_state"), str)
                )
            if states:
                data["enrollment_states"] = sorted(states)
            by_id[course_id] = {
                **by_id.get(course_id, {}),
                "id": course_id,
                "name": _text(
                    course.get("name"),
                    by_id.get(course_id, {}).get("name", f"Course {course_id}"),
                ),
                **data,
            }
    return [_sanitize(client, row) for row in by_id.values()]


def _sanitize(client: CanvasClient, value: object) -> object:
    if isinstance(value, str):
        return client.redact(value)
    if isinstance(value, dict):
        return {key: _sanitize(client, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize(client, item) for item in value]
    return value


class CourseSync:
    """Gather course resources; report failed operations without replacing old data."""

    def __init__(
        self, client: CanvasClient, files: FileSettings, mode: str, download: bool
    ) -> None:
        self.client = client
        self.files = files
        self.mode = mode
        self.download = download
        self.resources: dict[tuple[int, str, str], Resource] = {}
        self.errors: list[JsonObject] = []
        self.warnings: list[JsonObject] = []
        self.counts: Counter[str] = Counter()

    def failure(self, course: int | None, operation: str, error: CanvasError) -> None:
        self.errors.append(
            {
                "course_id": course,
                "operation": self.client.redact(operation),
                "status_code": error.status_code,
                "message": self.client.redact(str(error)),
            }
        )

    def fetch_list(
        self, course: int, endpoint: str, params: Mapping[str, QueryValue] | None = None
    ) -> list[JsonObject]:
        try:
            return self.client.list_items(endpoint, params)
        except CanvasError as error:
            self.failure(course, endpoint, error)
            return []

    def object(
        self, course: int, endpoint: str, params: Mapping[str, QueryValue] | None = None
    ) -> JsonObject:
        try:
            return self.client.get_object(endpoint, params)
        except CanvasError as error:
            self.failure(course, endpoint, error)
            return {}

    def add(
        self,
        course: int,
        kind: str,
        identifier: object,
        title: object,
        url: str,
        body: str = "",
        data: JsonObject | None = None,
    ) -> None:
        if not (isinstance(identifier, (int, str)) and identifier != ""):
            self.failure(course, kind, CanvasError("Skipped a resource without an ID."))
            return
        identifier = self.client.redact(str(identifier))
        data = _sanitize(self.client, data or {})
        assert isinstance(data, dict)
        key = (course, kind, identifier)
        self.resources[key] = Resource(
            *key,
            self.client.redact(_text(title, kind.title())),
            self.client.redact(url),
            self.client.redact(body),
            data,
        )

    def _assignment(self, course: int, course_name: str, raw: JsonObject) -> None:
        origin = self.client.base_url
        identifier = _id(raw.get("id"))
        if identifier is None:
            self.failure(
                course, "assignments", CanvasError("Skipped invalid assignment ID.")
            )
            return
        url = source_url(
            raw.get("html_url"),
            origin,
            f"{origin}/courses/{course}/assignments/{identifier}",
        )
        submission = raw.get("submission")
        if not isinstance(submission, dict):
            submission = {}
        safe_submission = _scalar_data(submission, ("workflow_state", "excused"))
        if "cached_due_date" in submission:
            due_value = submission["cached_due_date"]
        else:
            due_value = raw.get("due_at")
        try:
            if due_value is not None and not isinstance(due_value, str):
                raise ValueError
            due = assignment_due_date({"due_at": due_value}, {})
        except ValueError:
            self.failure(
                course,
                f"assignments/{identifier}",
                CanvasError("Invalid due date; kept the previous record, if any."),
            )
            return
        locked = bool(raw.get("locked_for_user"))
        description = _body("" if locked else _text(raw.get("description")), url)
        data = {
            "id": identifier,
            "course_id": course,
            "course_name": course_name,
            "name": _text(raw.get("name"), "Untitled assignment"),
            "due_at": due.astimezone(UTC).isoformat() if due else None,
            "html_url": url,
            **_scalar_data(
                raw, ("unlock_at", "lock_at", "points_possible", "locked_for_user")
            ),
        }
        if not locked:
            data["description"] = description["text"]
            data["file_ids"] = sorted(
                discover_file_ids(description["html"], f"{origin}/courses/{course}")
            )
        if safe_submission:
            data["submission"] = safe_submission
        self.add(
            course,
            "assignment",
            identifier,
            data["name"],
            url,
            description["text"],
            data,
        )

    def _course_content(
        self, course_id: int, metadata: JsonObject, path: str
    ) -> JsonObject:
        root = f"{self.client.base_url}/{path}"
        front = (
            self.object(course_id, f"{path}/front_page")
            if metadata.get("default_view") == "wiki"
            else None
        )
        modules = []
        for module in self.fetch_list(course_id, f"{path}/modules"):
            module_id = _id(module.get("id"))
            if module.get("published") is False:
                continue
            if module_id is None:
                self.failure(
                    course_id,
                    f"{path}/modules",
                    CanvasError("Skipped invalid module ID."),
                )
                continue
            raw_items = self.fetch_list(course_id, f"{path}/modules/{module_id}/items")
            items = [
                item
                for item in raw_items
                if _id(item.get("id")) is not None
                and item.get("published") is not False
            ]
            if any(_id(item.get("id")) is None for item in raw_items):
                self.failure(
                    course_id,
                    f"{path}/modules/{module_id}/items",
                    CanvasError("Skipped invalid module item ID."),
                )
            modules.append({**module, "items": items})
        raw_errors: list[JsonObject] = []
        raw_pages = self.client._course_pages(
            metadata, front, modules, [], errors=raw_errors
        )
        for issue in raw_errors:
            self.failure(
                course_id,
                issue["operation"],
                CanvasError(issue["message"], status_code=issue["status_code"]),
            )
        prepared = prepare_course_content(
            [{**metadata, "front_page": front, "modules": modules, "pages": raw_pages}],
            self.client.base_url,
        )[0]
        if "syllabus_body" in metadata:
            syllabus = prepared["syllabus"]
            self.add(
                course_id,
                "syllabus",
                "syllabus",
                "Syllabus",
                f"{root}/assignments/syllabus",
                syllabus["text"],
            )
        pages = [*prepared["pages"]]
        if prepared["front_page"]:
            pages.append(prepared["front_page"])
        for page in pages:
            if page["status"] != "available":
                self.warnings.append(
                    {
                        "course_id": course_id,
                        "kind": "page",
                        "title": self.client.redact(_text(page["title"])),
                        "status": page["status"],
                    }
                )
                continue
            url = source_url(page["url"], self.client.base_url, root)
            self.add(
                course_id,
                "page",
                page["id"] or url,
                page["title"],
                url,
                page["body"]["text"],
                _scalar_data(page, ("updated_at",)),
            )
        for module in prepared["modules"]:
            module_id = module["id"]
            self.add(
                course_id,
                "module",
                module_id,
                module["name"],
                f"{root}/modules/{module_id}",
                data=_scalar_data(module, ("position", "state", "unlock_at")),
            )
            for item in module["items"]:
                item_data = {
                    "module_id": module_id,
                    **_scalar_data(
                        item, ("type", "position", "content_id", "page_url")
                    ),
                }
                external = source_url(item.get("external_url"), self.client.base_url)
                if external:
                    item_data["external_url"] = external
                self.add(
                    course_id,
                    "module_item",
                    item["id"],
                    item["title"],
                    source_url(
                        item.get("url"),
                        self.client.base_url,
                        f"{root}/modules/items/{item['id']}",
                    ),
                    data=item_data,
                )
        return prepared

    def _file_records(
        self,
        course_id: int,
        course: JsonObject,
        raw_assignments: list[JsonObject],
        path: str,
    ) -> None:
        rows = self.fetch_list(course_id, f"{path}/files")
        inventory = {row["id"]: row for row in rows if _id(row.get("id")) is not None}
        references = referenced_files(course, raw_assignments)
        self.counts["files_discovered"] += len(set(inventory) | set(references))
        if self.download:
            errors: list[JsonObject] = []
            add_file_content(
                self.client,
                [course],
                raw_assignments,
                self.files,
                refresh=self.mode == "full",
                inventory=inventory,
                partial_errors=errors,
            )
            for issue in errors:
                self.failure(
                    course_id,
                    issue["operation"],
                    CanvasError(issue["message"], status_code=issue["status_code"]),
                )
        else:
            course["files"] = []
        harvested = {record["id"]: record for record in course["files"]}
        for identifier in dict.fromkeys([*inventory, *references, *harvested]):
            rec = harvested.get(identifier, {})
            original = inventory.get(identifier, {})
            status = rec.get("status", "metadata_only")
            if original.get("locked_for_user") or original.get("hidden_for_user"):
                status = "locked"
            if rec.get("cached") is True:
                self.counts["files_reused"] += 1
            if rec.get("cached") is False:
                self.counts["files_downloaded"] += 1
            if rec.get("parsed") is True:
                self.counts["documents_parsed"] += 1
            if rec.get("parsed") is False:
                self.counts["document_text_reused"] += 1
            if status not in ("ok", "metadata_only"):
                self.warnings.append(
                    {
                        "course_id": course_id,
                        "kind": "file",
                        "id": identifier,
                        "status": status,
                        "message": self.client.redact(_text(rec.get("message"))),
                    }
                )
            name = (
                rec.get("name")
                or original.get("display_name")
                or original.get("filename")
            )
            if status in (
                "locked",
                "unavailable",
                "error",
                "too_large",
                "limit_reached",
            ):
                continue
            file_data = _scalar_data(original, ("size", "updated_at", "modified_at"))
            mime = original.get("content-type")
            file_data["content_type"] = _text(mime) or None
            file_data["referenced_by"] = sorted(
                {
                    source_url(link, self.client.base_url)
                    for link in references.get(identifier, [])
                    if source_url(link, self.client.base_url)
                }
            )
            file_data.update(
                _scalar_data(rec, ("size", "updated_at", "modified_at", "content_type"))
            )
            self.add(
                course_id,
                "file",
                identifier,
                _text(name, f"File {identifier}"),
                f"{course['url']}/files/{identifier}",
                data=file_data,
            )
            # Metadata-only runs cannot overwrite previously extracted text.
            if status in ("ok", "partial", "no_text"):
                self.add(
                    course_id,
                    "document",
                    identifier,
                    _text(name, f"File {identifier}"),
                    f"{course['url']}/files/{identifier}",
                    _text(rec.get("text")),
                    {"status": status},
                )

    def course(self, course_id: int, listed: JsonObject) -> None:
        origin = self.client.base_url
        path = f"courses/{course_id}"
        url = f"{origin}/{path}"
        metadata = self.object(course_id, path, {"include[]": ["syllabus_body"]})
        if not metadata and not listed:
            return
        full_metadata = bool(metadata)
        metadata = {**listed, **metadata, "id": course_id}
        for field in ("syllabus_body", "public_description", "default_view"):
            if field in metadata and not isinstance(metadata[field], str):
                metadata[field] = ""
        name = _text(metadata.get("name"), f"Course {course_id}")
        course_data = {
            **listed,
            **_scalar_data(
                metadata, ("course_code", "workflow_state", "start_at", "end_at")
            ),
        }
        if full_metadata:
            self.add(
                course_id,
                "course",
                course_id,
                name,
                url,
                _body(_text(metadata.get("public_description")), url)["text"],
                course_data,
            )

        raw_assignments = [
            {
                **raw,
                "course_id": course_id,
                "description": _text(raw.get("description")),
            }
            for raw in self.fetch_list(
                course_id,
                f"{path}/assignments",
                {"include[]": ["submission"], "override_assignment_dates": "true"},
            )
            if raw.get("published") is not False
        ]
        for raw in raw_assignments:
            self._assignment(course_id, name, raw)
        course = self._course_content(course_id, metadata, path)
        context = {"context_codes[]": [f"course_{course_id}"]}
        for announcement in self.fetch_list(
            course_id, "announcements", {**context, "start_date": "2000-01-01"}
        ):
            if announcement.get("published") is False:
                continue
            identifier = _id(announcement.get("id"))
            link = source_url(
                announcement.get("html_url"),
                origin,
                f"{url}/discussion_topics/{identifier}" if identifier else url,
            )
            self.add(
                course_id,
                "announcement",
                identifier,
                announcement.get("title"),
                link,
                _body(_text(announcement.get("message")), link)["text"],
                _scalar_data(announcement, ("posted_at", "updated_at")),
            )
        for event in self.fetch_list(
            course_id,
            "calendar_events",
            {**context, "all_events": "true", "type": "event"},
        ):
            if event.get("hidden") or event.get("workflow_state") == "deleted":
                continue
            link = source_url(event.get("html_url"), origin, url)
            self.add(
                course_id,
                "calendar_event",
                _id(event.get("id")),
                event.get("title"),
                link,
                _body(_text(event.get("description")), link)["text"],
                _scalar_data(event, ("start_at", "end_at", "location_name")),
            )
        self._file_records(course_id, course, raw_assignments, path)


def synchronize(
    client: CanvasClient,
    conn: sqlite3.Connection,
    course_ids: Sequence[int],
    files: FileSettings,
    *,
    mode: str = "incremental",
    download: bool = False,
    cache_dir: Path | None = None,
) -> JsonObject:
    """Read Canvas, persist safe fields and report actual counts and partial errors."""
    if mode not in ("full", "incremental"):
        raise ValueError("Unknown synchronization mode.")
    started = datetime.now(UTC)
    profile = client.get_object("users/self/profile")
    account_id = _id(profile.get("id"))
    if account_id is None:
        raise CanvasError("Canvas did not identify the authenticated account.")
    namespace = bind_account(conn, client.base_url, account_id)
    if cache_dir is not None:
        files = replace(files, download_dir=cache_dir / namespace)
    runner = CourseSync(client, files, mode, download)
    try:
        listed = {
            row["id"]: row
            for row in discover_courses(client, supplemental_errors=runner.errors)
        }
    except CanvasError as error:
        runner.failure(None, "courses", error)
        listed = {}
    selected = list(dict.fromkeys(course_ids or list(listed)))
    successful = 0
    failed = 0
    for course_id in selected:
        before = len(runner.errors)
        runner.course(course_id, listed.get(course_id, {}))
        successful += len(runner.errors) == before
        failed += (course_id, "course", str(course_id)) not in runner.resources
    counts = dict(Counter(key[1] for key in runner.resources))
    counters = {
        key: runner.counts[key]
        for key in (
            "files_discovered",
            "files_downloaded",
            "files_reused",
            "documents_parsed",
            "document_text_reused",
        )
    }
    upcoming = [
        {
            "course_id": r.course_id,
            "title": r.title,
            "due_at": r.data["due_at"],
            "url": r.url,
            "submission_status": r.data.get("submission", {}).get(
                "workflow_state", "unknown"
            ),
        }
        for r in runner.resources.values()
        if r.kind == "assignment"
        and r.data.get("due_at")
        and r.data["due_at"] >= started.isoformat()
        and not r.data.get("submission", {}).get("excused")
        and r.data.get("submission", {}).get("workflow_state")
        not in {"submitted", "graded", "pending_review"}
    ]
    upcoming.sort(key=lambda row: row["due_at"])
    status = "ok" if not runner.errors else "partial" if runner.resources else "failed"
    return save_run(
        conn,
        list(runner.resources.values()),
        {
            "status": status,
            "mode": mode,
            "started_at": started.isoformat(),
            "completed_at": datetime.now(UTC).isoformat(),
            "courses_processed": len(selected),
            "courses_successful": successful,
            "courses_partial": len(selected) - successful - failed,
            "courses_failed": failed,
            "resources": counts,
            **counters,
            "upcoming": upcoming,
            "errors": runner.errors,
            "warnings": runner.warnings,
        },
    )
