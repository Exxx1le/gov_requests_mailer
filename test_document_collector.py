import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from docx import Document

import document_collector as collector
import utils
from constants import AUTHORITY_ID, AUTHORITY_NAMES


class DocumentCollectorTests(unittest.TestCase):
    start = date(2026, 11, 16)
    end = date(2026, 11, 17)
    primary, secondary, empty = AUTHORITY_ID[:3]
    excluded = next(iter(collector.EXCLUDED_TYPES))

    def setUp(self):
        for patcher in (
            patch.object(collector.requests, "get"),
            patch.object(collector, "AUTHORITY_ID", [self.primary, self.secondary, self.empty]),
            patch.object(collector, "PAGE_SIZE", 2),
            patch.object(collector, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.get = collector.requests.get

    @staticmethod
    def response(items, *, total=None, page=1, size=2, **override):
        total = len(items) if total is None else total
        payload = {
            "items": items, "itemsTotalCount": total, "itemsPerPage": size,
            "currentPage": page, "pagesTotalCount": (total + size - 1) // size,
        }
        return Mock(json=Mock(return_value={**payload, **override}))

    def test_collects_inclusive_range_normalizes_and_deduplicates(self):
        document = {
            "id": "ABC123", "eoNumber": "0001202611160035", "complexName": "Постановление",
            "signatoryAuthorityId": self.primary, "documentTypeId": "another-type",
            "number": "124-А", "documentDate": "2026-11-14T00:00:00",
            "publishDateShort": "2026-11-16T00:00:00", "pagesCount": 2, "hasSvg": False,
        }
        self.get.side_effect = [
            self.response([document, {"id": "excluded", "documentTypeId": self.excluded}]),
            self.response([{"eoNumber": document["eoNumber"]}]),
            self.response([]),
            self.response([{"id": "abc123"}, {"id": "missing", "number": " "}]),
            self.response([]),
            self.response([]),
        ]

        result = collector.collect_documents(self.start, self.end)

        self.assertTrue(result["complete"])
        self.assertEqual(result["start_date"], "2026-11-16")
        self.assertEqual(result["end_date"], "2026-11-17")
        self.assertEqual(datetime.fromisoformat(result["retrieved_at"]).utcoffset(), timezone.utc.utcoffset(None))
        self.assertEqual(result["document_count"], 2)
        self.assertEqual(result["counts_by_authority"], {self.primary: 2, self.secondary: 1, self.empty: 0})
        self.assertEqual(result["document_indexes_by_authority"], {self.primary: [0, 1], self.secondary: [0]})
        self.assertEqual(result["excluded_document_types"], collector.EXCLUDED_TYPES)
        first, missing = result["documents"]
        self.assertEqual(first["matchedAuthorityIds"], [self.primary, self.secondary])
        self.assertEqual(first["id"], "ABC123")
        self.assertEqual(first["complexName"], "Постановление")
        self.assertEqual(first["number"], document["number"])
        self.assertEqual(first["signatoryAuthorityName"], AUTHORITY_NAMES[self.primary])
        self.assertEqual(first["signatoryAuthorityId"], self.primary)
        self.assertEqual(first["documentTypeId"], "another-type")
        self.assertIsNone(first["documentTypeName"])
        self.assertEqual(first["documentDate"], "2026-11-14T00:00:00")
        self.assertEqual(first["publishDateShort"], "2026-11-16T00:00:00")
        self.assertEqual(first["publicationUrl"], f"{collector.PORTAL_URL}/document/{document['eoNumber']}")
        self.assertEqual(first["metadata"], {"pagesCount": 2, "hasSvg": False})
        for field in (
            "eoNumber", "complexName", "signatoryAuthorityId", "signatoryAuthorityName",
            "documentTypeId", "documentTypeName", "number", "documentDate", "publishDateShort", "publicationUrl",
        ):
            self.assertIsNone(missing[field], field)
        self.assertEqual(
            [(request.kwargs["params"]["date"], request.kwargs["params"]["SignatoryAuthorityId"])
             for request in self.get.call_args_list],
            [(day, authority) for day in ("16.11.2026", "17.11.2026")
             for authority in (self.primary, self.secondary, self.empty)],
        )

    def test_reads_all_pages_before_applying_exclusions(self):
        self.get.side_effect = [
            self.response([{"id": "a", "documentTypeId": self.excluded}, {"id": "b"}], total=5),
            self.response([{"id": "c"}, {"id": "d"}], total=5, page=2),
            self.response([{"id": "e"}], total=5, page=3),
        ]

        rows = collector.fetch_documents_by_date("16.11.2026", self.primary)

        self.assertEqual([row["id"] for row in rows], ["b", "c", "d", "e"])
        self.assertEqual([request.kwargs["params"]["Index"] for request in self.get.call_args_list], [1, 2, 3])

    def test_rejects_repeated_or_incomplete_pages(self):
        first = [{"id": "a"}, {"id": "b"}]
        second = [{"id": "c"}, {"id": "d"}]
        for invalid_page in (
            self.response(first, total=4, page=2),
            self.response(second, total=4, page=1),
            self.response(second[:1], total=4, page=2),
            self.response(second, total=5, page=2),
            self.response(second, total=4, page=2, pagesTotalCount=1),
        ):
            with self.subTest(invalid_page=invalid_page.json.return_value):
                self.get.side_effect = [self.response(first, total=4), invalid_page]
                with self.assertRaises(collector.IncompleteResultsError):
                    collector.fetch_documents_by_date("16.11.2026", self.primary)

    def test_requires_pagination_metadata_even_for_an_empty_list(self):
        self.get.return_value.json.return_value = {"items": []}
        with self.assertRaises(collector.IncompleteResultsError):
            collector.fetch_documents_by_date("16.11.2026", self.primary)

    def test_cli_writes_utf8_json(self):
        self.get.side_effect = [
            self.response([{"id": "a", "complexName": "Указ"}]), self.response([]), self.response([]),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            self.assertEqual(collector.main([
                "--start-date", "2026-11-16", "--end-date", "2026-11-16", "--output", str(path),
            ]), 0)
            exported = path.read_text(encoding="utf-8")

        self.assertIn("Указ", exported)
        self.assertTrue(json.loads(exported)["complete"])

    def test_failed_api_never_replaces_existing_export(self):
        self.get.side_effect = [
            self.response([{"id": "a"}]),
            requests.exceptions.Timeout("late failure"),
            requests.exceptions.Timeout("late failure"),
            requests.exceptions.Timeout("late failure"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            path.write_text("previous export", encoding="utf-8")
            with self.assertLogs("document_collector", level="WARNING"):
                self.assertEqual(collector.main([
                    "--start-date", "2026-11-16", "--end-date", "2026-11-16", "--output", str(path),
                ]), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), "previous export")
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_incomplete_pages_never_create_export(self):
        self.get.side_effect = [
            self.response([{"id": "a"}, {"id": "b"}], total=3),
            self.response([], total=3, page=2),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            with self.assertLogs("document_collector", level="ERROR"):
                self.assertEqual(collector.main([
                    "--start-date", "2026-11-16", "--end-date", "2026-11-16", "--output", str(path),
                ]), 1)
            self.assertFalse(path.exists())

    def test_existing_word_entrypoint_keeps_name_headings_dates_and_link(self):
        self.get.side_effect = [
            self.response([{
                "id": "a", "eoNumber": "0001202611160035", "complexName": "Постановление",
                "documentDate": "2026-11-14T00:00:00", "publishDateShort": "2026-11-16T00:00:00",
            }]),
            self.response([]),
            self.response([]),
        ]
        original_directory = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            try:
                os.chdir(directory)
                path = Path(utils.process_documents(self.start, self.start))
                self.assertEqual(path.parent, Path("generated"))
                self.assertEqual(path.name, "Документы за 2026-11-16 - 2026-11-16.docx")
                rendered = Document(path)
            finally:
                os.chdir(original_directory)

        self.assertEqual(rendered.paragraphs[0].text, AUTHORITY_NAMES[self.primary])
        self.assertEqual(rendered.paragraphs[1].text, "Постановление (2026-11-14T00:00:00)")
        self.assertIn(
            f"{collector.PORTAL_URL}/document/0001202611160035",
            [relationship.target_ref for relationship in rendered.part.rels.values() if relationship.is_external],
        )
        self.assertEqual(self.get.call_count, 3)

    def test_snapshot_can_be_used_for_json_and_word_without_refetching(self):
        first = {"id": "a", "complexName": "Указ"}
        second = {"id": "b", "complexName": "Приказ"}
        self.get.side_effect = [self.response([first, second]), self.response([second, first]), self.response([])]
        collection = collector.collect_documents(self.start, self.start)
        with tempfile.TemporaryDirectory() as directory, patch.object(utils, "save_to_doc") as save:
            path = Path(directory) / "export.json"
            collector._write_export(path, collection)
            utils.save_collection_to_doc(collection)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), collection)

        save.assert_called_once_with(
            {
                self.primary: [{"complexName": "Указ"}, {"complexName": "Приказ"}],
                self.secondary: [{"complexName": "Приказ"}, {"complexName": "Указ"}],
            },
            "Документы за 2026-11-16 - 2026-11-16.docx",
        )
        self.assertEqual(self.get.call_count, 3)
