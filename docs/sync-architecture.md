# Local Canvas synchronization

## Data flow

1. `sync_cli.py` validates settings and dispatches a read-only command.
2. `client.py` verifies the Canvas account, follows same-origin API pagination,
   and bounds retries and network timeouts. Never place the bearer token in a
   URL. The inherited file downloader may follow HTTPS redirects from
   authorized Canvas file metadata, without sending the Canvas bearer token to
   the external host.
3. `sync.py` traverses courses and normalizes relevant fields. It captures
   independent endpoint failures, then passes observed resources to the index.
   Nested records such as module items do not overwrite their parent columns.
4. `files.py`, `cache.py` and `extraction.py` handle file discovery, bounded
   downloads, integrity checks and offline parsing. Raw downloaded documents
   and parsed sidecars stay local. The legacy export retains original page HTML;
   the sync index uses extracted text and filtered structured fields.
5. `index.py` stores a student-account binding, current resource records and
   individual run reports in SQLite. Stable keys are course/kind/Canvas ID
   (page URL if no ID exists). Updates and the report commit together. Prior
   content is retained when a resource cannot be observed. Report counts describe
   the current scan, not all cached records.
6. `search`, `report` and `assignments upcoming` operate on the local index.
   Search supports case-insensitive substring matching and course filters;
   it has no embedding or LLM requirement.

## Canvas endpoints

All paths below are GETs under `/api/v1`.

| Path | Use |
| --- | --- |
| `users/self/profile` | Verify authorization and bind the local cache to the account ID. |
| `courses`, `courses/:id` | Visible student courses, enrollment/term metadata and syllabus. |
| `courses/:id/assignments` | Assignment descriptions, personal deadlines and submission state. |
| `courses/:id/front_page`, `courses/:id/pages`, `courses/:id/pages/:slug` | Front page, visible page index and linked course pages. |
| `courses/:id/modules`, `courses/:id/modules/:id/items` | Modules and ordered items. A discussion or quiz is represented by its metadata/link when exposed in a module. |
| `courses/:id/files`, `courses/:id/files/:file_id` | File inventory and authorized metadata for linked files. |
| `announcements`, `calendar_events` | Updates and events for the course context only. |

## Validation and limits

Run `python -m pip install -e ".[dev,files]"`,
`python -m unittest discover -s tests -v`, `ruff check .`, and
`ruff format --check .`. The test transport emulates paginated Canvas responses,
an external download host, changed resources, HTTP errors and a second account.
It exercises the actual CLI, SQLite commits, downloads and parsers, but never
requires access to Chalmers or a real token. The legacy `--demo` is separate and
does not create a persistent live sync database.

Source references drop credentials, query strings and fragments where stored
in the sync index. No official deletion state is inferred from absence, so the
index can contain stale records and their last-observed timestamps. Snapshot
search is deliberately local and intended for one student's courses; for
larger indexes, consider full-text indexing. Scanned PDFs require OCR and
legacy Office formats are not parsed. Restricted endpoints remain restricted.
Future integrations can use the local search interface for RAG, but sending
private course content to a remote service must be a separate opt-in.
