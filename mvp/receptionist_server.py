import argparse
import json
import re
import sqlite3
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from threading import RLock
from time import monotonic

from receptionist_mvp import initialize_database, process_call


MVP_DIRECTORY = Path(__file__).resolve().parent
REPOSITORY_DIRECTORY = MVP_DIRECTORY.parent
STATIC_FILE = REPOSITORY_DIRECTORY / "divtech-ai-receptionist-demo.html"
SESSION_TTL_SECONDS = 1800


def extract_phone(text):
    matches = re.findall(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)", text)
    return matches[0] if matches else None


def extract_service(text):
    lowered = text.lower()
    if re.search(r"\b(and|or|price|cost|laser|tattoo)\b", lowered):
        return None
    matches = []
    for phrase, normalized in (
        ("bridal package", "bridal"),
        ("bridal", "bridal"),
        ("manicure-pedicure", "mani-pedi"),
        ("mani-pedi", "mani-pedi"),
        ("manicure", "manicure"),
        ("pedicure", "pedicure"),
        ("hair colour", "hair colour"),
        ("haircolor", "hair colour"),
        ("haircut", "haircut"),
        ("hair cut", "hair cut"),
        ("facial", "facial"),
    ):
        if re.search(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])", lowered):
            matches.append(normalized)
    unique_matches = list(dict.fromkeys(matches))
    return unique_matches[0] if len(unique_matches) == 1 else None


def extract_time(text):
    matches = re.findall(
        r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\b(?:1[0-2]|0?[1-9])\s*(?:am|pm)\b",
        text,
        re.IGNORECASE,
    )
    return matches[0] if len(matches) == 1 else None


def extract_name(text):
    match = re.search(r"\b(?:my name is|mera naam|main)\s+([A-Za-z][A-Za-z -]{1,39})", text, re.IGNORECASE)
    if match:
        return match.group(1).strip().split()[0]
    return None


def process_turn(connection, call_id, text, fields, requested_day=None):
    phone = extract_phone(text)
    service = extract_service(text)
    name = extract_name(text)
    time_value = extract_time(text)

    if phone:
        fields["phone"] = phone
    if service:
        fields["service"] = service
    if name:
        fields["name"] = name
    if time_value:
        fields["time"] = time_value

    if "human_escalation" in text.lower():
        fields["human_escalation"] = True

    result = process_call(connection, call_id, fields, requested_day)
    missing = [key for key in ("name", "phone", "service", "time") if not fields.get(key)]

    if missing:
        spoken = "Please share " + ", ".join(missing) + " so I can complete the booking."
    elif result["status"] == "confirmed":
        spoken = f"Your {result['service']} appointment is confirmed for {result['time']}. Thank you!"
    else:
        spoken = "I need to check this request with the team before confirming. Please wait for a callback."

    return {
        "spoken": spoken,
        "lead": {
            "name": result["name_masked"],
            "phone": result["phone_masked"],
            "service": result["service"],
            "time": result["time"],
            "status": result["status"],
        },
    }


class ReceptionistHandler(BaseHTTPRequestHandler):
    sessions = {}
    session_expires = {}
    sessions_lock = RLock()
    latest_resets = {}
    latest_reset_expires = {}
    database = None

    def log_message(self, format_string, *args):
        print("%s - - [%s] %s" % (self.client_address[0], self.log_date_time_string(), format_string % args))

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path not in ("/", "/divtech-ai-receptionist-demo.html"):
            self.send_json(404, {"error": "not_found"})
            return
        if not STATIC_FILE.exists():
            self.send_json(404, {"error": "demo_not_found"})
            return
        body = STATIC_FILE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            return None
        if length <= 0 or length > 10000:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def do_POST(self):
        path = urlparse(self.path).path
        payload = self.read_json()
        if payload is None:
            self.send_json(400, {"error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"error": "json_object_required"})
            return

        if path == "/api/reset":
            with self.sessions_lock:
                now = monotonic()
                expired_tokens = [
                    token for token, expires in self.latest_reset_expires.items()
                    if expires <= now
                ]
                for token in expired_tokens:
                    self.latest_reset_expires.pop(token, None)
                    self.latest_resets.pop(token, None)
                    self.latest_resets.pop(token + ":call_id", None)
                old_call_id = payload.get("old_call_id")
                browser_token = payload.get("browser_token")
                reset_generation = payload.get("reset_generation")
                if isinstance(browser_token, str) and isinstance(reset_generation, int):
                    previous_generation = self.latest_resets.get(browser_token, 0)
                    if reset_generation < previous_generation:
                        existing_call_id = self.latest_resets.get(browser_token + ":call_id")
                        self.send_json(200, {"status": "reset", "call_id": existing_call_id})
                        return
                    self.latest_resets[browser_token] = reset_generation
                    self.latest_reset_expires[browser_token] = now + SESSION_TTL_SECONDS
                if isinstance(old_call_id, str):
                    self.sessions.pop(old_call_id, None)
                    self.session_expires.pop(old_call_id, None)
                call_id = "demo-" + uuid.uuid4().hex
                expired = [
                    sid for sid, expires in self.session_expires.items()
                    if expires <= now
                ]
                for sid in expired:
                    self.sessions.pop(sid, None)
                    self.session_expires.pop(sid, None)
                self.sessions[call_id] = {}
                self.session_expires[call_id] = now + SESSION_TTL_SECONDS
                if isinstance(browser_token, str):
                    self.latest_resets[browser_token + ":call_id"] = call_id
            self.send_json(200, {"status": "reset", "call_id": call_id})
            return

        call_id = payload.get("call_id")
        if path != "/api/message":
            self.send_json(404, {"error": "not_found"})
            return

        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            self.send_json(400, {"error": "text_required"})
            return

        with self.sessions_lock:
            if not isinstance(call_id, str) or call_id not in self.sessions:
                self.send_json(400, {"error": "invalid_or_inactive_call_id"})
                return
            if self.session_expires.get(call_id, 0) <= monotonic():
                self.sessions.pop(call_id, None)
                self.session_expires.pop(call_id, None)
                self.send_json(400, {"error": "invalid_or_inactive_call_id"})
                return
            fields = self.sessions.setdefault(call_id, {})
            self.session_expires[call_id] = monotonic() + SESSION_TTL_SECONDS
            response = process_turn(self.database, call_id, text, fields)
            self.session_expires[call_id] = monotonic() + SESSION_TTL_SECONDS
        self.send_json(200, response)


def main():
    parser = argparse.ArgumentParser(description="Local AI receptionist demo server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--database", default=str(MVP_DIRECTORY / "leads.db"))
    args = parser.parse_args()

    database = sqlite3.connect(args.database, check_same_thread=False)
    initialize_database(database)
    ReceptionistHandler.database = database

    server = ThreadingHTTPServer((args.host, args.port), ReceptionistHandler)
    print(f"Receptionist demo available at http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        database.close()
        server.server_close()


if __name__ == "__main__":
    main()
