"""Google Drive / Sheets persistence for the arXiv pipeline.

Design goals (see PR description for the incident that motivated them):

* Every attempt builds a *fresh* API client with its own HTTP connection.
  A client built at start-up and reused after ~9 minutes of Gemini work hit a
  connection the server had already closed (``BrokenPipeError``); httplib2
  does not reconnect when the failure happens while *sending* the request.
* Transient failures (connection drops, timeouts, 429/5xx, Drive rate-limit
  403s) are retried a bounded number of times with exponential backoff.
* Writes are idempotent so a retry or a re-run never duplicates data:
  - Sheets: before every append the existing arXiv IDs are re-read and only
    missing IDs are written.
  - Drive: each digest carries a ``properties`` key derived from the set of
    arXiv IDs it covers; a retry or re-run finds and reuses that document.
* Nothing here deletes or overwrites existing Drive files or sheet rows.
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import random
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Callable, Iterable, TypeVar

import google_auth_httplib2
import httplib2
from google.auth.exceptions import TransportError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

T = TypeVar("T")

HTTP_TIMEOUT_SECONDS = 120
MAX_ATTEMPTS = 5
BASE_DELAY_SECONDS = 4
MAX_DELAY_SECONDS = 60
RETRYABLE_HTTP_STATUS = {429, 500, 502, 503, 504}
RETRYABLE_403_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}

SHEET_HEADER = [
    "arxiv_id", "title", "primary_cat", "all_cats", "submit_date",
    "relevance_score", "stage1_summary", "abs_url", "processed_date",
    # Verbatim arXiv metadata, so downstream reviewers can check claims
    # against the source text without fetching arxiv.org again.
    "authors", "abstract",
]
# Google Sheets rejects cells longer than 50,000 characters. Abstracts are far
# shorter, but large-collaboration author lists can exceed it.
MAX_CELL_CHARS = 45_000
DIGEST_KEY_PROPERTY = "arxivDigestKey"
DIGEST_DATE_PROPERTY = "arxivDigestDate"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"


# --------------------------------------------------------------------------
# Retry infrastructure
# --------------------------------------------------------------------------

def _http_error_reasons(error: HttpError) -> set[str]:
    try:
        payload = json.loads(error.content.decode("utf-8"))
    except Exception:
        return set()
    details = payload.get("error", {}) if isinstance(payload, dict) else {}
    reasons = {
        item.get("reason", "")
        for item in details.get("errors", []) or []
        if isinstance(item, dict)
    }
    if details.get("status"):
        reasons.add(str(details["status"]))
    return {reason for reason in reasons if reason}


def is_retryable_google_error(error: BaseException) -> bool:
    """Return True only for failures that can plausibly succeed on retry."""
    if isinstance(error, HttpError):
        status = getattr(error.resp, "status", None)
        try:
            status = int(status)
        except (TypeError, ValueError):
            return False
        if status in RETRYABLE_HTTP_STATUS:
            return True
        if status == 403:
            return bool(_http_error_reasons(error) & RETRYABLE_403_REASONS)
        return False
    # google.auth.exceptions.RefreshError (e.g. invalid_grant) is NOT a
    # TransportError, so a revoked token still fails fast.
    if isinstance(error, TransportError):
        return True
    return isinstance(error, (
        ConnectionError,          # BrokenPipeError, ConnectionResetError, ...
        TimeoutError,             # includes socket.timeout
        socket.timeout,
        ssl.SSLError,
        http.client.HTTPException,
        httplib2.ServerNotFoundError,
    ))


def run_with_retry(
    operation: Callable[[int], T],
    description: str,
    *,
    max_attempts: int = MAX_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run ``operation(attempt_number)`` with bounded exponential backoff.

    The operation must create its own API client so that each attempt uses a
    new HTTP connection.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            return operation(attempt)
        except Exception as error:
            retryable = is_retryable_google_error(error)
            if not retryable or attempt == max_attempts:
                reason = "non-retryable" if not retryable else "retries exhausted"
                print(
                    f"[{description}] failed on attempt {attempt}/{max_attempts} "
                    f"({reason}): {type(error).__name__}: {error}"
                )
                raise
            delay = min(BASE_DELAY_SECONDS * (2 ** (attempt - 1)), MAX_DELAY_SECONDS)
            delay += random.uniform(0, delay * 0.25)
            print(
                f"[{description}] transient {type(error).__name__} on attempt "
                f"{attempt}/{max_attempts}: {error}; reconnecting in {delay:.1f}s"
            )
            sleep(delay)
    raise AssertionError("unreachable")


def build_service(api: str, version: str, credentials):
    """Build an API client with a brand-new HTTP connection and a socket timeout."""
    authorized_http = google_auth_httplib2.AuthorizedHttp(
        credentials, http=httplib2.Http(timeout=HTTP_TIMEOUT_SECONDS)
    )
    return build(api, version, http=authorized_http, cache_discovery=False)


ServiceFactory = Callable[[str, str, object], object]


# --------------------------------------------------------------------------
# Sheets
# --------------------------------------------------------------------------

def _read_indexed_ids(sheets, spreadsheet_id: str, tab: str) -> list[list[str]]:
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"{tab}!A:A"
    ).execute()
    return result.get("values", [])


def _ids_from_column(values: list[list[str]], tab: str) -> set[str]:
    if not values or not values[0] or values[0][0].strip().lower() != "arxiv_id":
        raise RuntimeError(
            f"{tab} row 1 is not the expected arxiv_id header; "
            "refusing to write into an unknown layout."
        )
    return {row[0].strip() for row in values[1:] if row and row[0].strip()}


def fit_cell(value, limit: int = MAX_CELL_CHARS):
    """Truncate a string so it fits in one Sheets cell; other types pass through."""
    if not isinstance(value, str) or len(value) <= limit:
        return value
    marker = " …[truncated]"
    return value[: limit - len(marker)] + marker


def _upgrade_header(sheets, spreadsheet_id: str, tab: str) -> None:
    """Extend an older header row (a strict prefix of SHEET_HEADER) in place.

    Only the missing header cells are written. A header that disagrees with
    SHEET_HEADER is never overwritten: new columns would otherwise land under
    someone else's column names.
    """
    result = sheets.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"{tab}!1:1"
    ).execute()
    current = [str(cell).strip() for cell in (result.get("values") or [[]])[0]]
    while current and not current[-1]:
        current.pop()
    if current[: len(SHEET_HEADER)] == SHEET_HEADER:
        return  # up to date; extra columns to the right are left alone
    if current != SHEET_HEADER[: len(current)]:
        raise RuntimeError(
            f"{tab} header row {current} does not match the expected layout "
            f"{SHEET_HEADER}; refusing to write into an unknown layout."
        )
    start = len(current)
    sheets.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"{tab}!{_column_letter(start + 1)}1",
        valueInputOption="RAW",
        body={"values": [SHEET_HEADER[start:]]},
    ).execute()
    print(f"[Sheets] Added header columns {SHEET_HEADER[start:]} to {tab}.")


def _column_letter(index: int) -> str:
    """1 -> A, 26 -> Z, 27 -> AA."""
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def ensure_sheet_and_get_existing_ids(
    credentials, spreadsheet_id: str, tab: str,
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> set[str]:
    def attempt(_: int) -> set[str]:
        sheets = service_factory("sheets", "v4", credentials)
        metadata = sheets.spreadsheets().get(
            spreadsheetId=spreadsheet_id, fields="sheets.properties.title"
        ).execute()
        tabs = {sheet["properties"]["title"] for sheet in metadata.get("sheets", [])}
        if tab not in tabs:
            sheets.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": tab}}}]},
            ).execute()
        values = _read_indexed_ids(sheets, spreadsheet_id, tab)
        if not values:
            # Writing the header to A1 is idempotent, so retrying is safe.
            sheets.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"{tab}!A1",
                valueInputOption="RAW",
                body={"values": [SHEET_HEADER]},
            ).execute()
            return set()
        existing = _ids_from_column(values, tab)
        # Writing only the missing header cells is idempotent, so retrying is safe.
        _upgrade_header(sheets, spreadsheet_id, tab)
        return existing

    return run_with_retry(attempt, "Sheets read", sleep=sleep)


@dataclass
class SheetsResult:
    requested: int
    already_present: int
    appended: int


def append_new_rows(
    credentials, spreadsheet_id: str, tab: str, rows: list[list],
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> SheetsResult:
    """Append rows whose arXiv ID (column A) is not yet in the sheet.

    The existing IDs are re-read on *every* attempt. If a previous attempt's
    append reached the server but the response was lost, the retry sees
    those IDs and does not write them again.
    """
    unique_rows: list[list] = []
    seen: set[str] = set()
    for row in rows:
        paper_id = str(row[0]).strip()
        if paper_id and paper_id not in seen:
            seen.add(paper_id)
            unique_rows.append([fit_cell(cell) for cell in row])
    if not unique_rows:
        return SheetsResult(requested=0, already_present=0, appended=0)

    present_before_run: set[str] | None = None

    def attempt(_: int) -> None:
        nonlocal present_before_run
        sheets = service_factory("sheets", "v4", credentials)
        existing = _ids_from_column(_read_indexed_ids(sheets, spreadsheet_id, tab), tab)
        if present_before_run is None:
            present_before_run = existing & seen
        pending = [row for row in unique_rows if str(row[0]).strip() not in existing]
        if not pending:
            print(f"[Sheets append] all {len(unique_rows)} IDs already present; nothing to append.")
            return
        sheets.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"{tab}!A1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": pending},
        ).execute()

    run_with_retry(attempt, "Sheets append", sleep=sleep)

    def verify(_: int) -> set[str]:
        sheets = service_factory("sheets", "v4", credentials)
        return _ids_from_column(_read_indexed_ids(sheets, spreadsheet_id, tab), tab)

    final_ids = run_with_retry(verify, "Sheets verify", sleep=sleep)
    missing = seen - final_ids
    if missing:
        raise RuntimeError(
            f"Sheets append reported success but {len(missing)} IDs are absent: "
            f"{sorted(missing)[:10]}"
        )
    already = len(present_before_run or set())
    return SheetsResult(
        requested=len(unique_rows),
        already_present=already,
        appended=len(unique_rows) - already,
    )


# --------------------------------------------------------------------------
# Backfill of verbatim arXiv metadata (authors / abstract)
# --------------------------------------------------------------------------

_DATE_COL = _column_letter(SHEET_HEADER.index("processed_date") + 1)
_AUTHORS_COL = _column_letter(SHEET_HEADER.index("authors") + 1)
_ABSTRACT_COL = _column_letter(SHEET_HEADER.index("abstract") + 1)
# values.batchUpdate accepts many ranges per call; keep requests modest.
MAX_RANGES_PER_BATCH = 500


def _cell(values: list[list], index: int, column: int = 0) -> str:
    if index < len(values) and len(values[index]) > column:
        return str(values[index][column]).strip()
    return ""


def find_rows_missing_metadata(
    credentials, spreadsheet_id: str, tab: str, since_date: str,
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> dict[str, int]:
    """Map arXiv ID -> sheet row number for rows that still lack an abstract.

    Only rows whose processed_date is on or after ``since_date`` (YYYY-MM-DD)
    are considered, and only that row span of the authors/abstract columns is
    read, so the cost does not grow with the age of the ledger.
    """
    def attempt(_: int) -> dict[str, int]:
        sheets = service_factory("sheets", "v4", credentials)
        ids = _read_indexed_ids(sheets, spreadsheet_id, tab)
        _ids_from_column(ids, tab)  # validates the header
        dates = sheets.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"{tab}!{_DATE_COL}:{_DATE_COL}"
        ).execute().get("values", [])
        candidates = [
            index + 1  # 1-based sheet row
            for index in range(1, len(ids))
            if _cell(ids, index) and _cell(dates, index) >= since_date
        ]
        if not candidates:
            return {}
        first, last = min(candidates), max(candidates)
        metadata = sheets.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id,
            range=f"{tab}!{_AUTHORS_COL}{first}:{_ABSTRACT_COL}{last}",
        ).execute().get("values", [])
        return {
            _cell(ids, row - 1): row
            for row in candidates
            if not _cell(metadata, row - first, 1)
        }

    return run_with_retry(attempt, "Sheets backfill read", sleep=sleep)


def write_metadata(
    credentials, spreadsheet_id: str, tab: str,
    updates: dict[str, tuple[int, str, str]],
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> int:
    """Write authors/abstract for ``{arxiv_id: (row, authors, abstract)}``.

    Column A is re-read on every attempt, and a row is written only if it
    still holds the same arXiv ID, so a sheet that was sorted or edited in the
    meantime never gets metadata in the wrong row. Writing the same values
    again is harmless, so retries are safe. Returns the number of rows written.
    """
    if not updates:
        return 0

    def attempt(_: int) -> int:
        sheets = service_factory("sheets", "v4", credentials)
        ids = _read_indexed_ids(sheets, spreadsheet_id, tab)
        _ids_from_column(ids, tab)
        data = []
        for paper_id, (row, authors, abstract) in sorted(
            updates.items(), key=lambda item: item[1][0]
        ):
            if _cell(ids, row - 1) != paper_id:
                print(f"[Sheets backfill] row {row} no longer holds {paper_id}; skipped.")
                continue
            data.append({
                "range": f"{tab}!{_AUTHORS_COL}{row}:{_ABSTRACT_COL}{row}",
                "values": [[fit_cell(authors), fit_cell(abstract)]],
            })
        for start in range(0, len(data), MAX_RANGES_PER_BATCH):
            sheets.spreadsheets().values().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"valueInputOption": "RAW", "data": data[start:start + MAX_RANGES_PER_BATCH]},
            ).execute()
        return len(data)

    return run_with_retry(attempt, "Sheets backfill write", sleep=sleep)


# --------------------------------------------------------------------------
# Drive
# --------------------------------------------------------------------------

def digest_key(paper_ids: Iterable[str]) -> str:
    """Stable identifier for 'the review of exactly this set of new papers'."""
    canonical = "\n".join(sorted({str(pid).strip() for pid in paper_ids if str(pid).strip()}))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


@dataclass
class DriveResult:
    file_id: str
    title: str
    url: str
    created: bool


def _find_by_key(drive, folder_id: str, key: str) -> dict | None:
    query = (
        f"'{_quote(folder_id)}' in parents and trashed = false and "
        f"properties has {{ key='{DIGEST_KEY_PROPERTY}' and value='{_quote(key)}' }}"
    )
    response = drive.files().list(
        q=query,
        spaces="drive",
        fields="files(id,name,webViewLink,createdTime)",
        orderBy="createdTime",
        pageSize=10,
        supportsAllDrives=True,
        includeItemsFromAllDrives=True,
    ).execute()
    files = response.get("files", [])
    return files[0] if files else None


def find_existing_digest(
    credentials, folder_id: str, key: str,
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> DriveResult | None:
    def attempt(_: int):
        return _find_by_key(service_factory("drive", "v3", credentials), folder_id, key)

    found = run_with_retry(attempt, "Drive lookup", sleep=sleep)
    if not found:
        return None
    return DriveResult(found["id"], found["name"], found.get("webViewLink", ""), created=False)


def _available_title(drive, folder_id: str, base_title: str) -> str:
    """Never reuse a title already present in the folder (e.g. a legacy digest
    created before digests carried an idempotency key)."""
    query = (
        f"'{_quote(folder_id)}' in parents and trashed = false and "
        f"name contains '{_quote(base_title)}'"
    )
    response = drive.files().list(
        q=query, spaces="drive", fields="files(name)", pageSize=100,
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute()
    names = {item.get("name", "") for item in response.get("files", [])}
    if base_title not in names:
        return base_title
    suffix = 2
    while f"{base_title} ({suffix})" in names:
        suffix += 1
    return f"{base_title} ({suffix})"


def save_digest(
    credentials, folder_id: str, base_title: str, markdown_content: str,
    key: str, date_str: str,
    *, service_factory: ServiceFactory = build_service, sleep=time.sleep,
) -> DriveResult:
    """Create the digest as a Google Doc, or return the one already created
    for the same key (by an earlier attempt or an earlier run)."""

    def attempt(attempt_number: int) -> DriveResult:
        drive = service_factory("drive", "v3", credentials)
        existing = _find_by_key(drive, folder_id, key)
        if existing:
            # On attempt > 1 this is our own earlier create whose response
            # was lost; on attempt 1 it was created by a previous run.
            created_by_this_run = attempt_number > 1
            print(
                f"[Drive save] found digest for key {key} "
                f"({'created by an earlier attempt' if created_by_this_run else 'from a previous run'}); "
                "not creating another copy."
            )
            return DriveResult(
                existing["id"], existing["name"], existing.get("webViewLink", ""),
                created=created_by_this_run,
            )
        title = _available_title(drive, folder_id, base_title)
        metadata = {
            "name": title,
            "parents": [folder_id],
            "mimeType": GOOGLE_DOC_MIME,
            "properties": {DIGEST_KEY_PROPERTY: key, DIGEST_DATE_PROPERTY: date_str},
        }
        media = MediaIoBaseUpload(
            io.BytesIO(markdown_content.encode("utf-8")),
            mimetype="text/markdown",
            resumable=True,
        )
        created = drive.files().create(
            body=metadata, media_body=media,
            fields="id,name,webViewLink", supportsAllDrives=True,
        ).execute()
        return DriveResult(created["id"], created.get("name", title),
                           created.get("webViewLink", ""), created=True)

    return run_with_retry(attempt, "Drive save", sleep=sleep)
