"""Offline tests for storage.py using in-memory fakes of the Google APIs.

Failure scenarios modelled on run 47287610807 (BrokenPipeError while sending
the Sheets append after ~9 minutes of Gemini work).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httplib2
import pytest
from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage  # noqa: E402

TAB = "Master_Index"
NO_SLEEP = lambda _seconds: None  # noqa: E731


def http_error(status: int, reason: str = "") -> HttpError:
    resp = httplib2.Response({"status": status})
    body = {"error": {"code": status, "errors": [{"reason": reason}] if reason else []}}
    return HttpError(resp, json.dumps(body).encode())


class Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


# ------------------------------------------------------------------ Sheets fake

class SheetsBackend:
    """Server-side state shared by all client instances."""

    def __init__(self, rows=None, tabs=(TAB,)):
        self.tabs = set(tabs)
        self.rows = [list(r) for r in (rows or [])]
        self.append_calls = 0
        # Each entry: (operation, mode) where mode is
        #   "before" -> raise before the server applies the request
        #   "after"  -> apply the request, then lose the response
        self.faults: list[tuple[str, str, Exception]] = []
        self.clients_built = 0
        self.header_updates: list[str] = []
        self.batch_writes = 0

    # ---- A1 helpers used by the backfill tests (rows are 1-based, as in Sheets)
    @staticmethod
    def _col(letters: str) -> int:
        index = 0
        for letter in letters:
            index = index * 26 + (ord(letter) - ord("A") + 1)
        return index - 1

    def read_range(self, a1: str) -> list[list[str]]:
        ref = a1.split("!", 1)[1]
        m = re.fullmatch(r"([A-Z]+)(\d*):([A-Z]+)(\d*)", ref)
        c0, c1 = self._col(m.group(1)), self._col(m.group(3))
        r0 = int(m.group(2) or 1)
        r1 = int(m.group(4) or len(self.rows))
        out = []
        for row in self.rows[r0 - 1:r1]:
            out.append([str(v) for v in row[c0:c1 + 1]])
        while out and not any(out[-1]):  # Sheets omits trailing empty rows
            out.pop()
        return [[v for v in row] if any(row) else [] for row in out]

    def write_range(self, a1: str, values: list[list]) -> None:
        ref = a1.split("!", 1)[1]
        m = re.fullmatch(r"([A-Z]+)(\d+):([A-Z]+)(\d+)", ref)
        c0, r0 = self._col(m.group(1)), int(m.group(2))
        for dr, vals in enumerate(values):
            row = self.rows[r0 - 1 + dr]
            row.extend([""] * max(0, c0 + len(vals) - len(row)))
            row[c0:c0 + len(vals)] = list(vals)

    def _maybe_fail(self, op: str, apply):
        for i, (fault_op, mode, exc) in enumerate(self.faults):
            if fault_op == op:
                del self.faults[i]
                if mode == "after":
                    apply()
                raise exc
        return apply()


class FakeSheets:
    def __init__(self, backend: SheetsBackend):
        self.b = backend

    def spreadsheets(self):
        return self

    def values(self):
        return self

    def get(self, spreadsheetId, range=None, fields=None):  # noqa: A002
        b = self.b
        if range is None:
            return Req(lambda: {"sheets": [{"properties": {"title": t}} for t in b.tabs]})
        if range.endswith("!1:1"):
            return Req(lambda: {"values": [list(b.rows[0])]} if b.rows else {})
        if range.endswith("!A:A"):
            return Req(lambda: b._maybe_fail("get", lambda: {"values": [[r[0]] for r in b.rows]}))
        return Req(lambda: b._maybe_fail("get", lambda: {"values": b.read_range(range)}))

    def batchUpdate(self, spreadsheetId, body):
        if "data" in body:  # values().batchUpdate
            def write():
                for item in body["data"]:
                    self.b.write_range(item["range"], item["values"])
                self.b.batch_writes += 1
                return {}
            return Req(lambda: self.b._maybe_fail("batchUpdate", write))

        def apply():
            self.b.tabs.add(body["requests"][0]["addSheet"]["properties"]["title"])
            return {}
        return Req(apply)

    def update(self, spreadsheetId, range, valueInputOption, body):  # noqa: A002
        def apply():
            self.b.header_updates.append(range)
            column = re.match(r".*!([A-Z]+)1$", range).group(1)
            start = 0
            for letter in column:
                start = start * 26 + (ord(letter) - ord("A") + 1)
            start -= 1
            if not self.b.rows:
                self.b.rows.append([])
            row = self.b.rows[0]
            row.extend([""] * max(0, start - len(row)))
            row[start:start + len(body["values"][0])] = list(body["values"][0])
            return {}
        return Req(apply)

    def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):  # noqa: A002
        def apply():
            self.b.append_calls += 1
            self.b.rows.extend(list(r) for r in body["values"])
            return {"updates": {"updatedRows": len(body["values"])}}
        return Req(lambda: self.b._maybe_fail("append", apply))


def sheets_factory(backend):
    def factory(api, version, credentials):
        assert api == "sheets"
        backend.clients_built += 1
        return FakeSheets(backend)
    return factory


def ledger(*ids):
    return [[pid, f"title {pid}", "cat", "cat", "2026-12-04", 5, "s", "u", "2026-12-04"] for pid in ids]


HEADER_ROW = [storage.SHEET_HEADER]


def test_append_recovers_from_broken_pipe_with_fresh_client():
    backend = SheetsBackend(rows=HEADER_ROW)
    backend.faults.append(("append", "before", BrokenPipeError(32, "Broken pipe")))
    result = storage.append_new_rows(
        None, "sid", TAB, ledger("2612.00001", "2612.00002"),
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert result.appended == 2
    assert [r[0] for r in backend.rows[1:]] == ["2612.00001", "2612.00002"]
    # attempt 1 + attempt 2 + verification each build their own client
    assert backend.clients_built == 3


def test_append_lost_response_does_not_duplicate_rows():
    backend = SheetsBackend(rows=HEADER_ROW)
    # Server applies the append, but the client sees a connection reset.
    backend.faults.append(("append", "after", ConnectionResetError(104, "reset")))
    result = storage.append_new_rows(
        None, "sid", TAB, ledger("2612.00001", "2612.00002"),
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    ids = [r[0] for r in backend.rows[1:]]
    assert ids == ["2612.00001", "2612.00002"]  # no duplicates
    assert backend.append_calls == 1
    assert result.requested == 2


def test_append_skips_ids_already_in_sheet_and_deduplicates_input():
    backend = SheetsBackend(rows=HEADER_ROW + [["2612.00001"]])
    result = storage.append_new_rows(
        None, "sid", TAB, ledger("2612.00001", "2612.00002", "2612.00002"),
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert [r[0] for r in backend.rows[1:]] == ["2612.00001", "2612.00002"]
    assert (result.requested, result.already_present, result.appended) == (2, 1, 1)


def test_append_retries_on_retryable_http_status():
    backend = SheetsBackend(rows=HEADER_ROW)
    backend.faults.append(("append", "before", http_error(503)))
    backend.faults.append(("append", "before", http_error(429)))
    result = storage.append_new_rows(
        None, "sid", TAB, ledger("2612.00001"),
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert result.appended == 1


def test_append_fails_fast_on_non_retryable_error():
    backend = SheetsBackend(rows=HEADER_ROW)
    backend.faults.append(("append", "before", http_error(400, "badRequest")))
    with pytest.raises(HttpError):
        storage.append_new_rows(
            None, "sid", TAB, ledger("2612.00001"),
            service_factory=sheets_factory(backend), sleep=NO_SLEEP,
        )
    assert backend.rows == HEADER_ROW


def test_retries_are_bounded():
    backend = SheetsBackend(rows=HEADER_ROW)
    for _ in range(storage.MAX_ATTEMPTS):
        backend.faults.append(("append", "before", BrokenPipeError(32, "Broken pipe")))
    with pytest.raises(BrokenPipeError):
        storage.append_new_rows(
            None, "sid", TAB, ledger("2612.00001"),
            service_factory=sheets_factory(backend), sleep=NO_SLEEP,
        )
    assert backend.clients_built == storage.MAX_ATTEMPTS


def test_refuses_unknown_layout():
    backend = SheetsBackend(rows=[["something else"]])
    with pytest.raises(RuntimeError, match="header"):
        storage.append_new_rows(
            None, "sid", TAB, ledger("2612.00001"),
            service_factory=sheets_factory(backend), sleep=NO_SLEEP,
        )
    assert backend.rows == [["something else"]]


def test_ensure_sheet_creates_tab_and_header():
    backend = SheetsBackend(rows=[], tabs=("シート1",))
    ids = storage.ensure_sheet_and_get_existing_ids(
        None, "sid", TAB, service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert ids == set()
    assert TAB in backend.tabs
    assert backend.rows == HEADER_ROW


# ------------------------------------------------------------------- Drive fake

class DriveBackend:
    def __init__(self, files=None):
        self.files = list(files or [])
        self.create_calls = 0
        self.create_faults: list[tuple[str, Exception]] = []


class FakeDrive:
    def __init__(self, backend: DriveBackend):
        self.b = backend

    def files(self):
        return self

    def list(self, q, **_kwargs):
        def run():
            out = [f for f in self.b.files if not f.get("trashed")]
            key = re.search(r"value='([^']*)'", q)
            if "properties has" in q:
                out = [f for f in out
                       if f.get("properties", {}).get(storage.DIGEST_KEY_PROPERTY) == key.group(1)]
            name = re.search(r"name contains '([^']*)'", q)
            if name:
                out = [f for f in out if name.group(1) in f["name"]]
            return {"files": [dict(f) for f in out]}
        return Req(run)

    def create(self, body, media_body, fields, supportsAllDrives):
        def apply():
            self.b.create_calls += 1
            new = {
                "id": f"doc{len(self.b.files) + 1}",
                "name": body["name"],
                "webViewLink": f"https://docs.google.com/document/d/doc{len(self.b.files) + 1}",
                "properties": dict(body.get("properties", {})),
            }
            self.b.files.append(new)
            return new

        def run():
            if self.b.create_faults:
                mode, exc = self.b.create_faults.pop(0)
                if mode == "after":
                    apply()
                raise exc
            return apply()
        return Req(run)


def drive_factory(backend):
    return lambda api, version, credentials: FakeDrive(backend)


def test_digest_key_is_order_independent():
    assert storage.digest_key(["b", "a", "a"]) == storage.digest_key(["a", "b"])
    assert storage.digest_key(["a"]) != storage.digest_key(["a", "b"])


def test_save_digest_creates_doc_with_key_and_url():
    backend = DriveBackend()
    result = storage.save_digest(
        None, "folder", "arXiv_Digest_2026-12-04", "# review", "k1", "2026-12-04",
        service_factory=drive_factory(backend), sleep=NO_SLEEP,
    )
    assert result.created and result.url.startswith("https://")
    assert backend.files[0]["properties"][storage.DIGEST_KEY_PROPERTY] == "k1"


def test_save_digest_lost_response_does_not_create_twice():
    backend = DriveBackend()
    backend.create_faults.append(("after", BrokenPipeError(32, "Broken pipe")))
    result = storage.save_digest(
        None, "folder", "arXiv_Digest_2026-12-04", "# review", "k1", "2026-12-04",
        service_factory=drive_factory(backend), sleep=NO_SLEEP,
    )
    assert backend.create_calls == 1
    assert len(backend.files) == 1
    assert result.created is True  # created by this run, response was lost


def test_save_digest_reuses_previous_run_doc():
    backend = DriveBackend([{"id": "old", "name": "arXiv_Digest_2026-12-04",
                             "webViewLink": "u", "properties": {storage.DIGEST_KEY_PROPERTY: "k1"}}])
    found = storage.find_existing_digest(
        None, "folder", "k1", service_factory=drive_factory(backend), sleep=NO_SLEEP)
    assert found and found.file_id == "old" and not found.created
    result = storage.save_digest(
        None, "folder", "arXiv_Digest_2026-12-04", "# review", "k1", "2026-12-04",
        service_factory=drive_factory(backend), sleep=NO_SLEEP,
    )
    assert backend.create_calls == 0 and result.file_id == "old"


def test_save_digest_never_overwrites_legacy_doc_with_same_title():
    legacy = {"id": "legacy", "name": "arXiv_Digest_2026-12-04", "webViewLink": "u"}
    backend = DriveBackend([legacy])
    result = storage.save_digest(
        None, "folder", "arXiv_Digest_2026-12-04", "# review", "k2", "2026-12-04",
        service_factory=drive_factory(backend), sleep=NO_SLEEP,
    )
    assert result.title == "arXiv_Digest_2026-12-04 (2)"
    assert backend.files[0] == legacy


# ---------------------------------------------------------- error classification

@pytest.mark.parametrize("error, expected", [
    (BrokenPipeError(32, "Broken pipe"), True),
    (ConnectionResetError(), True),
    (TimeoutError(), True),
    (TransportError("dns"), True),
    (http_error(500), True),
    (http_error(502), True),
    (http_error(503), True),
    (http_error(504), True),
    (http_error(429), True),
    (http_error(403, "userRateLimitExceeded"), True),
    (http_error(403, "insufficientPermissions"), False),
    (http_error(404), False),
    (http_error(400), False),
    (RefreshError("invalid_grant"), False),
    (ValueError("bug"), False),
])
def test_is_retryable_google_error(error, expected):
    assert storage.is_retryable_google_error(error) is expected


# ------------------------------------------------------- header / cell limits

LEGACY_HEADER = storage.SHEET_HEADER[:9]


def test_legacy_header_gains_authors_and_abstract_columns():
    backend = SheetsBackend(rows=[list(LEGACY_HEADER), ["2612.00001"]])
    ids = storage.ensure_sheet_and_get_existing_ids(
        None, "sid", TAB, service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert ids == {"2612.00001"}
    assert backend.rows[0] == storage.SHEET_HEADER
    assert backend.header_updates == [f"{TAB}!J1"]  # only the missing cells
    assert backend.rows[1] == ["2612.00001"]        # data rows untouched


def test_current_header_is_not_rewritten():
    backend = SheetsBackend(rows=HEADER_ROW + [["2612.00001"]])
    storage.ensure_sheet_and_get_existing_ids(
        None, "sid", TAB, service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert backend.header_updates == []


def test_extra_user_columns_to_the_right_are_left_alone():
    backend = SheetsBackend(rows=[storage.SHEET_HEADER + ["my_notes"]])
    storage.ensure_sheet_and_get_existing_ids(
        None, "sid", TAB, service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert backend.header_updates == []
    assert backend.rows[0][-1] == "my_notes"


def test_conflicting_header_is_never_overwritten():
    header = list(LEGACY_HEADER) + ["notes"]
    backend = SheetsBackend(rows=[list(header)])
    with pytest.raises(RuntimeError, match="unknown layout"):
        storage.ensure_sheet_and_get_existing_ids(
            None, "sid", TAB, service_factory=sheets_factory(backend), sleep=NO_SLEEP,
        )
    assert backend.rows[0] == header
    assert backend.header_updates == []


def test_fit_cell_truncates_only_oversized_strings():
    assert storage.fit_cell("short") == "short"
    assert storage.fit_cell(5) == 5
    long = "x" * (storage.MAX_CELL_CHARS + 10)
    fitted = storage.fit_cell(long)
    assert len(fitted) == storage.MAX_CELL_CHARS
    assert fitted.endswith("[truncated]")


def test_append_truncates_oversized_author_list():
    backend = SheetsBackend(rows=HEADER_ROW)
    row = ledger("2612.00001")[0] + ["A" * (storage.MAX_CELL_CHARS * 2), "abstract"]
    storage.append_new_rows(
        None, "sid", TAB, [row],
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    written = backend.rows[1]
    assert len(written) == len(storage.SHEET_HEADER)
    assert len(written[9]) == storage.MAX_CELL_CHARS
    assert written[10] == "abstract"


# ------------------------------------------------------------ metadata backfill

def full_row(pid, date, authors="", abstract=""):
    return [pid, "t", "cat", "cat", "d", 5, "s", "u", date, authors, abstract]


def test_find_rows_missing_metadata_only_looks_at_recent_rows():
    backend = SheetsBackend(rows=HEADER_ROW + [
        full_row("2611.00001", "2026-11-20"),            # too old: ignored
        full_row("2612.00001", "2026-12-08"),            # missing
        full_row("2612.00002", "2026-12-08", "A", "abs"),  # complete
        ledger("2612.00003")[0][:9],                     # legacy 9-column row
    ])
    backend.rows[4][8] = "2026-12-09"
    missing = storage.find_rows_missing_metadata(
        None, "sid", TAB, "2026-12-02",
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert missing == {"2612.00001": 3, "2612.00003": 5}


def test_find_rows_missing_metadata_handles_trailing_complete_rows():
    backend = SheetsBackend(rows=HEADER_ROW + [
        full_row("2612.00001", "2026-12-08"),
        full_row("2612.00002", "2026-12-09", "A", "abs"),
    ])
    missing = storage.find_rows_missing_metadata(
        None, "sid", TAB, "2026-12-01",
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert missing == {"2612.00001": 2}


def test_write_metadata_fills_only_rows_that_still_hold_the_id():
    backend = SheetsBackend(rows=HEADER_ROW + [
        full_row("2612.00001", "2026-12-08"),
        full_row("2612.00002", "2026-12-08"),
    ])
    written = storage.write_metadata(
        None, "sid", TAB,
        {
            "2612.00001": (2, "Alice, Bob", "Abstract one."),
            "2612.00009": (3, "X", "row 3 now holds another paper"),
        },
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert written == 1
    assert backend.rows[1][9:11] == ["Alice, Bob", "Abstract one."]
    assert backend.rows[2][9:11] == ["", ""]
    assert backend.rows[1][:9] == full_row("2612.00001", "2026-12-08")[:9]  # untouched


def test_write_metadata_retries_after_lost_response_without_harm():
    backend = SheetsBackend(rows=HEADER_ROW + [full_row("2612.00001", "2026-12-08")])
    backend.faults.append(("batchUpdate", "after", BrokenPipeError(32, "Broken pipe")))
    written = storage.write_metadata(
        None, "sid", TAB, {"2612.00001": (2, "A", "abs")},
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert written == 1
    assert backend.rows[1][9:11] == ["A", "abs"]
    assert backend.batch_writes == 2


def test_write_metadata_truncates_oversized_cells():
    backend = SheetsBackend(rows=HEADER_ROW + [full_row("2612.00001", "2026-12-08")])
    storage.write_metadata(
        None, "sid", TAB, {"2612.00001": (2, "A" * (storage.MAX_CELL_CHARS + 5), "abs")},
        service_factory=sheets_factory(backend), sleep=NO_SLEEP,
    )
    assert len(backend.rows[1][9]) == storage.MAX_CELL_CHARS
