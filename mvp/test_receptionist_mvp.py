import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from receptionist_mvp import (
    generate_report,
    initialize_database,
    process_call,
    normalize_phone,
    normalize_service,
)


class ReceptionistMvpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.database = sqlite3.connect(Path(cls.tempdir.name) / "test.db")
        initialize_database(cls.database)
        cls.fixture = json.loads(
            (Path(__file__).parent / "test_cases.json").read_text(encoding="utf-8")
        )

    @classmethod
    def tearDownClass(cls):
        cls.database.close()
        cls.tempdir.cleanup()

    def test_all_fixture_cases(self):
        for test in self.fixture:
            with self.subTest(call_id=test["call_id"], name=test["name"]):
                result = process_call(
                    self.database,
                    test["call_id"],
                    test["call"],
                    test.get("requested_day"),
                )
                self.assertEqual(result["status"], test["expected_status"])

    def test_normalizers(self):
        self.assertEqual(normalize_phone("+91 98765 43210"), "9876543210")
        self.assertEqual(normalize_phone("9876543210"), "9876543210")
        self.assertIsNone(normalize_phone("12345"))
        self.assertIsNone(normalize_phone({"phone": "9876543210"}))
        self.assertEqual(normalize_service("Hair cut"), "Haircut")
        self.assertIsNone(normalize_service("Tattoo removal"))

    def test_duplicate_booking_is_review_required(self):
        first = process_call(
            self.database,
            "unit-duplicate-first",
            {"name": "Test", "phone": "9999999999", "service": "Facial", "time": "11:00"},
        )
        second = process_call(
            self.database,
            "unit-duplicate-second",
            {"name": "Test", "phone": "9999999999", "service": "Facial", "time": "11:00"},
        )
        self.assertEqual(first["status"], "confirmed")
        self.assertEqual(second["status"], "needs_review")
        self.assertIn("duplicate_booking", second["errors"])

    def test_phone_is_not_stored_in_report(self):
        report = generate_report(self.database)
        report_text = json.dumps(report)
        self.assertNotRegex(report_text, r"\d{10}")
        self.assertEqual(report["pii_redaction"], "phone numbers masked")

    def test_malformed_top_level_payload_is_review_required(self):
        result = process_call(self.database, "unit-malformed-payload", None)
        self.assertEqual(result["status"], "needs_review")
        self.assertIn("malformed_payload", result["errors"])


if __name__ == "__main__":
    unittest.main()
