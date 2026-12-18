# divtech-ai-receptionist

## Local MVP test harness

The `mvp/` directory contains a zero-external-service receptionist test harness.
It validates sample call data, persists non-secret lead fields in SQLite, records audit
events, masks phone numbers in reports, and requires human review for uncertain leads.

Run:

```bash
cd mvp
python3 receptionist_mvp.py
python3 -m unittest test_receptionist_mvp.py -v
```

Run the local demo server:

```bash
cd mvp
python3 receptionist_server.py
```

Open `http://127.0.0.1:8765`. This server intentionally runs on localhost only and
does not connect to telephony, LLM providers, CRM, email or payment systems.

The harness does not make telephone calls, send email or messages, publish content,
contact prospects, spend money, or modify production CRM or billing systems.