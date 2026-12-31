"""Synthetic-only schedule tests: never fetch or mutate the real source workbook."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse
from urllib.request import Request

from fastapi import HTTPException
from openpyxl import Workbook

from backend.app import schedule
from backend.app.database import connection


def workbook_bytes(rows=None, headers=None, title="OCTOBER 2026", extra_sheet=False):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet.append(headers or ["VESSEL", "DESTINATION", "DATE", "DELIVERY TIME"])
    for row in rows or [["TEST VESSEL", "Houston", date(2026, 10, 1), "10:00"]]:
        sheet.append(row)
    if extra_sheet:
        unrelated = workbook.create_sheet("Synthetic unrelated worksheet")
        # Even matching column names must not override the sheet allowlist.
        unrelated.append(["VESSEL", "PRIVATE NOTE", "DATE"])
        unrelated.append(["DO NOT IMPORT", "synthetic private content", date(2026, 10, 1)])
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class ScheduleParsingTests(unittest.TestCase):
    def test_planned_date_is_never_relabelled_eta(self):
        rows, issues = schedule.parse_workbook(workbook_bytes())
        self.assertEqual(issues, [])
        self.assertEqual(rows[0]["date_kind"], "planned_delivery")
        self.assertEqual(rows[0]["schedule_date"], "2026-10-01")
        self.assertEqual(rows[0]["source_row"], 2)
        self.assertEqual(rows[0]["destination"], "Houston")

    def test_vessel_name_header_in_new_months_keeps_planned_date_and_ignores_repeated_headers(self):
        rows, issues = schedule.parse_workbook(workbook_bytes(
            rows=[["VESSEL NAME", "DATE"], ["TEST VESSEL", date(2026, 12, 20)]],
            headers=[" Vessel  Name ", "DATE"], title="DEC 26",
        ))
        self.assertEqual(issues, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "TEST VESSEL")
        self.assertEqual(rows[0]["date_kind"], "planned_delivery")
        self.assertEqual(rows[0]["schedule_date"], "2026-12-20")
        self.assertEqual(rows[0]["source_row"], 3)

    def test_row_identity_changes_when_vessel_date_or_destination_changes(self):
        original = ["TEST VESSEL", "Houston", date(2026, 10, 1), "10:00"]
        rows, _ = schedule.parse_workbook(workbook_bytes([original]))
        old_id = rows[0]["id"]
        for column, replacement in [(0, "ANOTHER VESSEL"), (1, "Galveston"), (2, date(2026, 10, 2))]:
            changed = list(original)
            changed[column] = replacement
            with self.subTest(column=column):
                new_rows, _ = schedule.parse_workbook(workbook_bytes([changed]))
                self.assertEqual(new_rows[0]["source_row"], rows[0]["source_row"])
                self.assertEqual(new_rows[0]["source_sheet"], rows[0]["source_sheet"])
                self.assertNotEqual(new_rows[0]["id"], old_id)
        repeated, _ = schedule.parse_workbook(workbook_bytes([original]))
        self.assertEqual(repeated[0]["id"], old_id)

    def test_explicit_eta_takes_precedence_without_guessing(self):
        content = workbook_bytes(
            [["TEST ETA", date(2026, 10, 2), date(2026, 9, 30)]],
            ["VESSEL", "ETA", "DELIVERY DATE"],
        )
        rows, _ = schedule.parse_workbook(content)
        self.assertEqual(rows[0]["date_kind"], "eta")
        self.assertEqual(rows[0]["schedule_date"], "2026-10-02")

    def test_blank_ambiguous_and_uncached_formula_dates_are_unknown(self):
        content = workbook_bytes([
            ["VALID", "Houston", date(2026, 10, 1)],
            ["BLANK", "Houston", None],
            ["AMBIGUOUS", "Houston", "10/11/26"],
            ["UNCACHED FORMULA", "Houston", "=TODAY()"],
            ["RAW NUMBER", "Houston", 46321],
        ])
        rows, issues = schedule.parse_workbook(content)
        self.assertEqual(len(issues), 4)
        self.assertTrue(all(row["schedule_date"] is None for row in rows[1:]))

    def test_unrelated_sheet_is_not_included_in_projection(self):
        rows, _ = schedule.parse_workbook(workbook_bytes(extra_sheet=True))
        self.assertEqual(len(rows), 1)
        self.assertNotIn("DO NOT IMPORT", str(rows))
        self.assertNotIn("synthetic private content", str(rows))

    def test_workbook_opened_read_only_without_external_links(self):
        real_loader = schedule.openpyxl.load_workbook
        with patch.object(schedule.openpyxl, "load_workbook", wraps=real_loader) as loader:
            schedule.parse_workbook(workbook_bytes())
        self.assertEqual(loader.call_args.kwargs,
                         {"read_only": True, "data_only": True, "keep_links": False})

    def test_non_workbook_and_compressed_size_rejected(self):
        for content in [b"<html>Sign in</html>", b"", b"PK" + b"x" * schedule.MAX_BYTES]:
            with self.assertRaises(ValueError):
                schedule.parse_workbook(content)

    def test_no_valid_date_does_not_replace_snapshot(self):
        content = workbook_bytes([["UNKNOWN", "Houston", "TBC"]])
        with self.assertRaisesRegex(ValueError, "previous snapshot retained"):
            schedule.parse_workbook(content)

    def test_iso_dates_must_obey_same_range_as_excel_dates(self):
        content = workbook_bytes([
            ["VALID", "Houston", date(2026, 10, 1)],
            ["FAR FUTURE TEXT", "Houston", "9999-01-01"],
            ["FAR PAST TEXT", "Houston", "1900-01-01"],
            ["FAR FUTURE EXCEL", "Houston", datetime(2200, 1, 1)],
        ])
        rows, issues = schedule.parse_workbook(content)
        self.assertEqual(len(issues), 3)
        self.assertTrue(all(row["schedule_date"] is None for row in rows[1:]))

    def test_sheet_row_limit_is_rejected_not_silently_truncated(self):
        content = workbook_bytes([["TEST", "Houston", date(2026, 10, 1)]] * 10000)
        with self.assertRaisesRegex(ValueError, "10,000 rows"):
            schedule.parse_workbook(content)


class ScheduleSyncTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="procure-schedule-tests-")
        self.env = patch.dict(os.environ, {"PROCUREMENT_DB": str(Path(self.directory.name) / "test.db"),
                                          "PROCUREMENT_TIMEZONE": "America/Chicago"})
        self.env.start()
        schedule.ensure_tables()

    def tearDown(self):
        self.env.stop()
        self.directory.cleanup()

    def snapshot(self):
        with connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM vessels ORDER BY id")]

    def test_repeated_sync_is_hash_idempotent_and_preserves_row_identity(self):
        content = workbook_bytes()
        first = schedule.synchronize(content)
        before = self.snapshot()
        second = schedule.synchronize(content)
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        self.assertEqual(before, self.snapshot())
        self.assertTrue(second["read_only"])
        with connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sync_runs WHERE status='succeeded'").fetchone()[0], 2)

    def test_parser_version_change_rebuilds_projection_with_same_workbook_bytes(self):
        content = workbook_bytes()
        schedule.synchronize(content)
        before = self.snapshot()
        with patch.object(schedule, "PARSER_VERSION", "synthetic-next-parser"):
            result = schedule.synchronize(content)
            self.assertTrue(result["changed"])
            with connection() as db:
                source_hash = db.execute("SELECT source_hash FROM sync_runs ORDER BY completed_at DESC LIMIT 1").fetchone()[0]
            self.assertTrue(source_hash.startswith("synthetic-next-parser:"))
        after = self.snapshot()
        self.assertEqual(before[0]["id"], after[0]["id"])
        self.assertNotEqual(before[0]["snapshot_id"], after[0]["snapshot_id"])

    def test_download_or_parse_failure_preserves_last_good_snapshot(self):
        schedule.synchronize(workbook_bytes())
        before = self.snapshot()
        last_good = schedule.list_vessels(q="", upcoming=False, limit=100, offset=0)
        with patch.object(schedule, "download_workbook", side_effect=RuntimeError("secret sharing token")):
            with self.assertRaises(HTTPException) as failure:
                schedule.synchronize()
        self.assertEqual(failure.exception.status_code, 502)
        self.assertNotIn("secret sharing token", failure.exception.detail)
        self.assertEqual(before, self.snapshot())
        retained = schedule.list_vessels(q="", upcoming=False, limit=100, offset=0)
        self.assertEqual(retained["snapshot_total"], len(before))
        self.assertEqual(retained["last_success_at"], last_good["last_success_at"])
        self.assertFalse(retained["fresh"])
        self.assertEqual(retained["sync"]["status"], "failed")
        with self.assertRaises(HTTPException):
            schedule.synchronize(b"not a workbook")
        self.assertEqual(before, self.snapshot())

    def test_sql_failure_after_delete_rolls_back_whole_snapshot(self):
        schedule.synchronize(workbook_bytes())
        before = self.snapshot()
        with connection(write=True) as db:
            db.execute("""CREATE TRIGGER simulate_storage_failure BEFORE INSERT ON vessels
                WHEN NEW.name = 'FAIL' BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END""")
        with self.assertRaises(HTTPException) as failure:
            schedule.synchronize(workbook_bytes([["FAIL", "Houston", date(2026, 10, 2)]]))
        self.assertEqual(failure.exception.status_code, 502)
        self.assertEqual(before, self.snapshot())
        with connection() as db:
            last = db.execute("SELECT status FROM sync_runs ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        self.assertEqual(last, "failed")

    def test_concurrent_sync_is_rejected_and_does_not_release_other_lock(self):
        self.assertTrue(schedule.SYNC_LOCK.acquire(blocking=False))
        try:
            with self.assertRaises(HTTPException) as failure:
                schedule.synchronize(workbook_bytes())
            self.assertEqual(failure.exception.status_code, 409)
            self.assertTrue(schedule.SYNC_LOCK.locked())
        finally:
            schedule.SYNC_LOCK.release()

    def test_listing_exposes_freshness_and_keeps_unknown_dates(self):
        schedule.synchronize(workbook_bytes([
            ["TEST A", "Houston", date(2099, 1, 1)],
            ["TEST B", "Galveston", None],
            ["PAST", "Houston", date(2020, 1, 1)],
        ]))
        result = schedule.list_vessels(q="", upcoming=True, limit=100, offset=0)
        self.assertTrue(result["fresh"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["vessels"][-1]["name"], "TEST B")
        self.assertTrue(result["read_only"])
        with connection(write=True) as db:
            old = (datetime.now(timezone.utc) - timedelta(seconds=schedule.TTL_SECONDS + 1)).isoformat()
            db.execute("UPDATE sync_runs SET completed_at=?", (old,))
        self.assertFalse(schedule.list_vessels(q="", upcoming=True, limit=100, offset=0)["fresh"])

    def test_schedule_and_ranking_freshness_boundary(self):
        origin = datetime(2026, 10, 5, 8, tzinfo=timezone.utc)
        with connection(write=True) as db:
            for i, (offset, status, expected) in enumerate([
                (-1, "succeeded", False), (0, "succeeded", True), (3599, "succeeded", True),
                (3600, "succeeded", False), (10, "failed", False), (15, "running", False),
                (None, "succeeded", False),
            ]):
                completed = (origin - timedelta(seconds=offset)).isoformat() if offset is not None else "bad"
                db.execute("INSERT INTO sync_runs(id,started_at,completed_at,status) VALUES(?,?,?,?)",
                           (str(i), origin.isoformat(), completed, status))
                self.assertIs(schedule.snapshot_status(db, origin)[2], expected)


    def test_search_wildcards_are_literal_not_sql_patterns(self):
        schedule.synchronize(workbook_bytes([
            ["TEST_100%", "Houston", date(2026, 10, 1)],
            ["TESTX100X", "Houston", date(2026, 10, 1)],
        ]))
        result = schedule.list_vessels(q="_100%", upcoming=False, limit=100, offset=0)
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["vessels"][0]["name"], "TEST_100%")


class ScheduleDownloadTests(unittest.TestCase):
    def test_remote_request_is_get_only_with_ephemeral_cookie_jar(self):
        source = f"https://{schedule.SOURCE_HOST}/:x:/g/synthetic?e=synthetic&download=0"
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b"synthetic bytes"
        with patch.dict(os.environ, {"PLANNING_SOURCE_URL": source}), patch.object(schedule, "build_opener", return_value=opener) as build:
            self.assertEqual(schedule.download_workbook(), b"synthetic bytes")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertEqual(parse_qs(urlparse(request.full_url).query)["download"], ["1"])
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 25)
        self.assertEqual(len(build.call_args.args), 2)
        self.assertIsInstance(build.call_args.args[0].cookiejar, schedule.CookieJar)
        self.assertEqual(len(build.call_args.args[0].cookiejar), 0)

    def test_bad_source_urls_are_rejected_before_request(self):
        for source in ["http://planning.example.invalid/source", "https://evil.example/source",
                       "https://user:pass@planning.example.invalid/source",
                       "https://planning.example.invalid:8443/source", "", "file:///tmp/source"]:
            with self.subTest(source=source), patch.dict(os.environ, {"PLANNING_SOURCE_URL": source}), patch.object(schedule, "build_opener") as opener:
                with self.assertRaises(ValueError):
                    schedule.download_workbook()
                opener.assert_not_called()

    def test_redirects_cannot_leave_approved_https_host(self):
        redirect = schedule.SameHostRedirect()
        request = Request(f"https://{schedule.SOURCE_HOST}/synthetic", method="GET")
        for target in ["https://evil.example/file.xlsx", f"http://{schedule.SOURCE_HOST}/file.xlsx"]:
            with self.assertRaises(ValueError):
                redirect.redirect_request(request, None, 302, "Found", {}, target)
        allowed = redirect.redirect_request(request, None, 302, "Found", {}, f"https://{schedule.SOURCE_HOST}/download.xlsx")
        self.assertEqual(allowed.get_method(), "GET")

    def test_redirect_rejects_userinfo_and_nonstandard_port(self):
        redirect = schedule.SameHostRedirect()
        request = Request(f"https://{schedule.SOURCE_HOST}/synthetic", method="GET")
        for target in [f"https://user:password@{schedule.SOURCE_HOST}/file.xlsx",
                       f"https://{schedule.SOURCE_HOST}:8443/file.xlsx"]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                redirect.redirect_request(request, None, 302, "Found", {}, target)


if __name__ == "__main__":
    unittest.main()
