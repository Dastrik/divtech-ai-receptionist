import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from threading import RLock


BUSINESS_HOURS = ("10:00", "20:00")
OPEN_DAYS = {0, 1, 2, 3, 4, 5, 6}
SERVICES = {
    "haircut": "Haircut",
    "hair cut": "Haircut",
    "hair colour": "Hair Colour",
    "haircolor": "Hair Colour",
    "facial": "Facial",
    "manicure": "Mani-pedi",
    "pedicure": "Mani-pedi",
    "mani-pedi": "Mani-pedi",
    "bridal": "Bridal package",
}
PROCESS_LOCK = RLock()


def load_phone_pepper():
    configured = os.environ.get("RECEPTIONIST_HASH_PEPPER")
    if configured:
        return configured.encode("utf-8")
    pepper_path = Path(__file__).resolve().parent / ".receptionist-pepper"
    if pepper_path.exists():
        return pepper_path.read_bytes()
    value = secrets.token_bytes(32)
    pepper_path.write_bytes(value)
    pepper_path.chmod(0o600)
    return value


PHONE_PEPPER = load_phone_pepper()


def phone_digest(phone):
    if not isinstance(phone, str) or not phone:
        return None
    return hmac.new(PHONE_PEPPER, phone.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_phone(phone):
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if len(digits) <= 4:
        return "*" * len(digits)
    return "*" * (len(digits) - 4) + digits[-4:]


def normalize_phone(phone):
    if not isinstance(phone, str) or not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    if digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


def normalize_service(service):
    if not isinstance(service, str) or not service:
        return None
    key = re.sub(r"[^a-z ]", "", service.lower().strip())
    return SERVICES.get(key)


def normalize_time(value):
    if not isinstance(value, str) or not value:
        return None
    text = re.sub(r"\s+", " ", value.lower().strip())
    match = re.fullmatch(r"(1[0-2]|0?[1-9]):([0-5]\d)\s*(am|pm)", text)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        suffix = match.group(3)
        if suffix == "pm" and hour != 12:
            hour += 12
        if suffix == "am" and hour == 12:
            hour = 0
        return f"{hour:02d}:{minute:02d}"

    match = re.fullmatch(r"(?:([01]?\d|2[0-3]):([0-5]\d)|([01]?\d|2[0-3])\s*(am|pm))", text)
    if not match:
        return None
    if match.group(3):
        hour = int(match.group(3))
        if match.group(4) == "pm" and hour != 12:
            hour += 12
        if match.group(4) == "am" and hour == 12:
            hour = 0
        minute = 0
    else:
        hour = int(match.group(1))
        minute = int(match.group(2))
    return f"{hour:02d}:{minute:02d}"


def time_minutes(value):
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def initialize_database(connection):
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS leads (
            call_id TEXT PRIMARY KEY,
            name_masked TEXT,
            phone_hash TEXT,
            service TEXT,
            requested_time TEXT,
            status TEXT NOT NULL,
            confidence INTEGER NOT NULL,
            validation_errors TEXT NOT NULL,
            review_status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT,
            event TEXT NOT NULL,
            details TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS unique_confirmed_booking
        ON leads(phone_hash, service, requested_time)
        WHERE status = 'confirmed'
        """
    )


def process_call(connection, call_id, call, requested_day=None):
    with PROCESS_LOCK:
        return _process_call(connection, call_id, call, requested_day)


def _process_call(connection, call_id, call, requested_day=None):
    errors = []
    if not isinstance(call, dict):
        call = {}
        errors.append("malformed_payload")
    name_value = call.get("name")
    phone_value = call.get("phone")
    service_value = call.get("service")
    time_value = call.get("time")

    name = name_value.strip() if isinstance(name_value, str) else ""
    phone = normalize_phone(phone_value)
    service = normalize_service(service_value)
    requested_time = normalize_time(time_value)

    if not isinstance(name_value, str) or not name:
        errors.append("missing_name")
    elif len(re.findall(r"\S", name)) < 2:
        errors.append("invalid_name")
    if phone_value is not None and not isinstance(phone_value, str):
        errors.append("invalid_phone_type")
    if service_value is not None and not isinstance(service_value, str):
        errors.append("invalid_service_type")
    if time_value is not None and not isinstance(time_value, str):
        errors.append("invalid_time_type")
    if call.get("human_escalation") is True:
        errors.append("human_escalation_requested")
    if not phone:
        errors.append("invalid_or_missing_phone")
    if not service:
        errors.append("unknown_or_missing_service")
    if not requested_time:
        errors.append("invalid_or_missing_time")

    if requested_time:
        open_minutes = time_minutes(BUSINESS_HOURS[0])
        close_minutes = time_minutes(BUSINESS_HOURS[1])
        if not open_minutes <= time_minutes(requested_time) <= close_minutes:
            errors.append("outside_business_hours")

    if requested_day is not None and requested_day == "Monday":
        errors.append("closed_monday")

    confidence = 100 - len(set(errors)) * 20
    confidence = max(0, confidence)

    if not errors:
        phone_hash = phone_digest(phone)
        existing_self = connection.execute(
            """
            SELECT call_id FROM leads
            WHERE call_id = ? AND phone_hash = ? AND service = ? AND requested_time = ? AND status = 'confirmed'
            """,
            (call_id, phone_hash, service, requested_time),
        ).fetchone()
        if existing_self:
            return {
                "call_id": call_id,
                "name_masked": (name[0] + "*" * max(len(name) - 1, 0)) if name else None,
                "phone_masked": mask_phone(phone),
                "service": service,
                "time": requested_time,
                "status": "confirmed",
                "confidence": confidence,
                "errors": [],
                "review_status": "none",
            }
        existing = connection.execute(
            """
            SELECT call_id FROM leads
            WHERE call_id != ? AND phone_hash = ? AND service = ? AND requested_time = ? AND status = 'confirmed'
            """,
            (call_id, phone_hash, service, requested_time),
        ).fetchone()
        if existing:
            errors.append("duplicate_booking")
            confidence = 20

    status = "confirmed" if not errors else "needs_review"
    review_status = "none" if status == "confirmed" else "pending_human_review"

    try:
        connection.execute(
        """
        INSERT OR REPLACE INTO leads (
            call_id, name_masked, phone_hash, service, requested_time,
            status, confidence, validation_errors, review_status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            call_id,
            (name[0] + "*" * max(len(name) - 1, 0)) if name else None,
            phone_digest(phone),
            service,
            requested_time,
            status,
            confidence,
            json.dumps(errors),
            review_status,
            datetime.now().isoformat(timespec="seconds"),
        ),
        )
    except sqlite3.IntegrityError:
        status = "needs_review"
        review_status = "pending_human_review"
        errors.append("duplicate_booking")
        connection.execute(
            """
            INSERT OR REPLACE INTO leads (
                call_id, name_masked, phone_hash, service, requested_time,
                status, confidence, validation_errors, review_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                call_id,
                (name[0] + "*" * max(len(name) - 1, 0)) if name else None,
                phone_digest(phone),
                service,
                requested_time,
                status,
                20,
                json.dumps(errors),
                review_status,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )

    event = "lead_confirmed" if status == "confirmed" else "human_review_required"
    connection.execute(
        "INSERT INTO audit_events (call_id, event, details, created_at) VALUES (?, ?, ?, ?)",
        (
            call_id,
            event,
            json.dumps({"errors": errors, "confidence": confidence}),
            datetime.now().isoformat(timespec="seconds"),
        ),
    )
    connection.commit()

    return {
        "call_id": call_id,
        "name_masked": (name[0] + "*" * max(len(name) - 1, 0)) if name else None,
        "phone_masked": mask_phone(phone),
        "service": service,
        "time": requested_time,
        "status": status,
        "confidence": confidence,
        "errors": errors,
        "review_status": review_status,
    }


def generate_report(connection):
    counts = dict(connection.execute(
        "SELECT status, COUNT(*) FROM leads GROUP BY status"
    ).fetchall())
    review_count = connection.execute(
        "SELECT COUNT(*) FROM leads WHERE review_status = 'pending_human_review'"
    ).fetchone()[0]
    audit_failures = connection.execute(
        "SELECT COUNT(*) FROM audit_events WHERE event = 'automation_failure'"
    ).fetchone()[0]
    average_confidence = connection.execute(
        "SELECT ROUND(AVG(confidence), 1) FROM leads"
    ).fetchone()[0]

    return {
        "leads_discovered": sum(counts.values()),
        "qualified_leads": counts.get("confirmed", 0),
        "outreach_drafts": 0,
        "customers_acquired": 0,
        "revenue_collected": 0,
        "pending_payments": 0,
        "operating_expenses": 0,
        "pending_reviews": review_count,
        "automation_failures": audit_failures,
        "time_saved_minutes": 0,
        "security_issues": 0,
        "average_confidence": average_confidence,
        "pii_redaction": "phone numbers masked",
    }


def main():
    parser = argparse.ArgumentParser(description="Zero-budget AI receptionist MVP test harness")
    mvp_directory = Path(__file__).resolve().parent
    parser.add_argument("--database", default=str(mvp_directory / "leads.db"))
    parser.add_argument("--fixture", default=str(mvp_directory / "test_cases.json"))
    args = parser.parse_args()

    database_path = Path(args.database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    fixture_path = Path(args.fixture)

    with sqlite3.connect(database_path) as connection:
        initialize_database(connection)
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        results = []
        for test in fixture:
            result = process_call(connection, test["call_id"], test["call"], test.get("requested_day"))
            expected_status = test["expected_status"]
            results.append({
                "call_id": test["call_id"],
                "name": test["name"],
                "passed": result["status"] == expected_status,
                "actual_status": result["status"],
                "expected_status": expected_status,
                "errors": result["errors"],
            })

        report = generate_report(connection)

    passed = sum(1 for result in results if result["passed"])
    print(json.dumps({"passed": passed, "failed": len(results) - passed, "results": results, "report": report}, indent=2))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
