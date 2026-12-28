import os
import threading
import hmac
import hashlib
import time
import ipaddress
from zoneinfo import ZoneInfo
import re
import json
import logging
import urllib.request
import urllib.error
import urllib.parse

from datetime import datetime, timedelta
from flask import Flask, request, jsonify, Response


app = Flask(__name__)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("adms")

app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


# ==========================================
# CONFIGURATION
# ==========================================

ERP_URL = os.environ.get("ERP_URL", "").rstrip("/")
ERP_API_KEY = os.environ.get("ERP_API_KEY", "")
ERP_API_SECRET = os.environ.get("ERP_API_SECRET", "")

ERP_SYNC_ENABLED = (
    os.environ.get("ERP_SYNC_ENABLED", "false")
    .strip().lower() == "true"
)

SYNC_START_TEXT = os.environ.get("SYNC_FROM_DATE", "").strip()
SYNC_START_DATE = max(datetime(2026, 11, 26), datetime.strptime(SYNC_START_TEXT, "%Y-%m-%d %H:%M:%S") if SYNC_START_TEXT else datetime(2026, 11, 26))

DEVICE_SERIAL = os.environ.get(
    "ALLOWED_DEVICE_SN", ""
).strip()

DUPLICATE_BLOCK_SECONDS = 30
FUTURE_SECONDS = max(0, int(os.environ.get("FUTURE_TOLERANCE_SECONDS", "300")))
DEVICE_TZ = ZoneInfo(os.environ.get("DEVICE_TIMEZONE", "Asia/Kolkata"))
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "")
DEVICE_NETWORKS = [ipaddress.ip_network(x.strip()) for x in os.environ.get("DEVICE_ALLOWED_CIDRS", "").split(",") if x.strip()]
PROCESS_LOCK = threading.Lock()
ACKNOWLEDGED_BATCHES = {}  # SHA-256 digest -> monotonic time; bounded per worker
CHECKIN_PATH = "/api/resource/Employee%20Checkin"


class RefuseAPIRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never convert an authenticated attendance POST into a GET.
        return None


ERP_OPENER = urllib.request.build_opener(RefuseAPIRedirect)

# ==========================================
# ERP API REQUEST
# ==========================================

def erp_request(path, method="GET", data=None):

    if not all([
        ERP_URL,
        ERP_API_KEY,
        ERP_API_SECRET
    ]):
        raise RuntimeError("ERP configuration missing")

    if not ERP_URL.startswith("https://"):
        raise RuntimeError("ERP HTTPS required")

    headers = {
        "Authorization": (
            f"token {ERP_API_KEY}:{ERP_API_SECRET}"
        ),
        "Accept": "application/json",
        "Content-Type": "application/json"
    }

    body = None

    if data is not None:
        body = json.dumps(data).encode("utf-8")

    req = urllib.request.Request(
        ERP_URL + path,
        data=body,
        headers=headers,
        method=method
    )

    try:
        with ERP_OPENER.open(req, timeout=10) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Log a fixed category only, never tokens or attendance data.
        if 300 <= exc.code < 400:
            target = urllib.parse.urlsplit(exc.headers.get("Location", ""))
            logger.error("ERP REDIRECT BLOCKED; status=%s; target_host=%s; target_path=%s",
                         exc.code, target.hostname or "(relative)", target.path or "/")
            raise
        raw = exc.read(8192).decode("utf-8", errors="replace")
        try:
            failure = json.loads(raw)
        except (ValueError, TypeError):
            failure = {}
        raw_messages = failure.get("_server_messages", [])
        if isinstance(raw_messages, str):
            try:
                raw_messages = json.loads(raw_messages)
            except ValueError:
                raw_messages = []
        messages = []
        for item in raw_messages:
            try:
                messages.append(json.loads(item).get("message", ""))
            except (ValueError, TypeError):
                pass
        # The traceback includes the script source; classifying its text
        # produces false positives. Use only actual Frappe messages.
        error_text = " ".join(messages).lower()
        error_type = re.sub(r"[^A-Za-z0-9_.]", "", str(failure.get("exc_type", "unknown")))[:80]
        categories = {
            "adms integration access required": "integration_role_missing",
            "adms requires post": "wrong_http_method",
            "adms integration role missing for authenticated user": "integration_role_missing",
            "invalid attendance batch": "invalid_batch",
            "latest employee checkin needs a valid log type": "invalid_prior_log_type",
            "employee checkin direction was overridden": "direction_overridden",
            "duplicate employee checkin": "duplicate_checkin",
            "not permitted": "permission_denied",
            "permissionerror": "permission_denied",
            "syntaxerror": "server_script_syntax",
            "safeexec": "server_script_restriction",
        }
        category = next((label for phrase, label in categories.items()
                         if phrase in error_text), "unclassified_erp_error")
        observed = re.search(r"observed ([a-z]{1,12})", error_text)
        logger.error("ERP REQUEST REJECTED; http_status=%s; category=%s; exc_type=%s; observed_method=%s",
                     exc.code, category, error_type,
                     observed.group(1) if observed else "unknown")
        raise


# ==========================================
# DEVICE VALIDATION
# ==========================================

def allowed_network():
    if not DEVICE_NETWORKS:
        return True
    # Only enable behind a trusted proxy that overwrites this header.
    try:
        address = ipaddress.ip_address(request.headers.get("X-Forwarded-For", "").split(",")[-1].strip())
        return any(address in network for network in DEVICE_NETWORKS)
    except ValueError:
        return False


def valid_device(sn):

    return bool(
        DEVICE_SERIAL
        and sn
        and hmac.compare_digest(sn, DEVICE_SERIAL)
        and (not DEVICE_TOKEN or hmac.compare_digest(request.headers.get("X-Device-Token", ""), DEVICE_TOKEN))
        and allowed_network()
    )


def plain_response(message, status=200):

    return Response(
        message,
        status=status,
        mimetype="text/plain"
    )


# ==========================================
# HOME AND HEALTH
# ==========================================

@app.get("/")
def home():
    return jsonify({
        "application": "eSSL X2008 ADMS Receiver",
        "status": "running",
        "erp_sync_enabled": ERP_SYNC_ENABLED,
        "sync_start_date": str(SYNC_START_DATE),
        "duplicate_block_seconds": DUPLICATE_BLOCK_SECONDS,
        "version": "3.0"
    })


@app.get("/health")
def health():

    return jsonify({
        "status": "ok"
    })


@app.get("/ready")
def ready():
    try:
        erp_request(CHECKIN_PATH + "?limit_page_length=1&fields=%5B%22name%22%5D")
        return jsonify({"erp": "reachable"})
    except Exception:
        return jsonify({"erp": "unavailable"}), 503


# ==========================================
# EMPLOYEE MAPPING
# ==========================================

def parse_attendance(payload):

    records = []

    lines = [
        line
        for line in payload.decode("utf-8").splitlines()
        if line.strip()
    ]

    if not lines:
        raise ValueError("Empty attendance batch")

    for line in lines:

        fields = line.split("\t")

        if len(fields) < 4:
            raise ValueError("Invalid attendance format")

        device_id = fields[0].strip()

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{1,100}",
            device_id
        ):
            raise ValueError("Invalid device user ID")

        punch_datetime = datetime.strptime(
            fields[1].strip(),
            "%Y-%m-%d %H:%M:%S"
        )

        records.append({
            "device_id": device_id,
            "punch_time": punch_datetime.strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        })

    records.sort(
        key=lambda record: record["punch_time"]
    )

    return records


# ==========================================
# DIRECT EMPLOYEE CHECKIN
# ==========================================

def sync_batch(sn, records):
    ceiling = datetime.now(DEVICE_TZ).replace(tzinfo=None) + timedelta(seconds=FUTURE_SECONDS)
    eligible = [r for r in records if SYNC_START_DATE <= datetime.fromisoformat(r["punch_time"]) <= ceiling]
    created = 0
    for offset in range(0, len(eligible), 100):
        chunk = eligible[offset:offset + 100]
        response = erp_request("/api/method/adms_ingest_checkins", method="POST",
                               data={"serial": sn, "punches": chunk})
        result = response.get("message", {})
        if result.get("handled") != len(chunk):
            raise ValueError("Incomplete ERP acknowledgement")
        created += int(result.get("created", 0))
    return {"handled": len(eligible), "created": created,
            "outside_cutoff": len(records) - len(eligible)}


# ==========================================
# ADMS INITIALIZATION
# ==========================================

@app.get("/iclock/cdata")
@app.get("/iclock/cdata.aspx")
def initialize_device():

    sn = request.args.get("SN", "")

    if not valid_device(sn):

        return plain_response(
            "Unknown device",
            403
        )

    logger.info("ADMS INITIALIZATION RECEIVED")

    response = (
        f"GET OPTION FROM: {sn}\n"
        "ErrorDelay=60\n"
        "Delay=30\n"
        "Realtime=1\n"
        "TransFlag=1000000000\n"
    )

    return plain_response(response)


# ==========================================
# RECEIVE ATTENDANCE
# ==========================================

@app.post("/iclock/cdata")
@app.post("/iclock/cdata.aspx")
def receive_attendance():

    sn = request.args.get("SN", "")
    table = request.args.get(
        "table", ""
    ).strip().upper()

    # Validate device.

    if not valid_device(sn):

        return plain_response(
            "Unknown device",
            403
        )

    # Only accept attendance records.
    # Do not acknowledge unsupported data.

    if table == "OPERLOG":
        payload = request.get_data(cache=False)
        lines = [line.strip() for line in payload.splitlines() if line.strip()]
        if lines and all(re.match(rb"^(OPLOG|USER)(?:\s|$)", line) for line in lines):
            logger.info("OPERLOG ACKNOWLEDGED; records=%s", len(lines))
            return plain_response(f"OK: {len(lines)}")
        logger.warning("UNSUPPORTED OPERLOG; records=%s", len(lines))
        return plain_response("Unsupported OPERLOG", 503)

    if table == "BIODATA":
        payload = request.get_data(cache=False)
        lines = [line for line in payload.splitlines() if line.strip()]
        if not lines:
            return plain_response("Empty BIODATA", 400)
        logger.info("BIODATA IGNORED; records=%s", len(lines))
        return plain_response(f"OK: {len(lines)}")

    if table != "ATTLOG":
        logger.warning("UNSUPPORTED TABLE; table=%s", table or "(empty)")
        return plain_response("Unsupported table", 503)

    payload = request.get_data(cache=False)
    try:
        records = parse_attendance(payload)
    except ValueError:
        return plain_response("Invalid attendance batch", 400)

    if not ERP_SYNC_ENABLED:
        return plain_response("ERP sync disabled", 503)

    digest = hashlib.sha256(sn.encode("utf-8") + b"\0" + payload).digest()
    try:
        with PROCESS_LOCK:
            now = time.monotonic()
            if now - ACKNOWLEDGED_BATCHES.get(digest, -86400) < 86400:
                return plain_response(f"OK: {len(records)}")
            counts = sync_batch(sn, records)
            if len(ACKNOWLEDGED_BATCHES) >= 4096:
                oldest = min(ACKNOWLEDGED_BATCHES, key=ACKNOWLEDGED_BATCHES.get)
                del ACKNOWLEDGED_BATCHES[oldest]
            ACKNOWLEDGED_BATCHES[digest] = now
    except Exception as exc:
        logger.error("ATTLOG SYNC FAILED; type=%s; http_status=%s",
                     type(exc).__name__, getattr(exc, "code", ""))
        return plain_response("ATTLOG SYNC FAILED", 503)

    logger.info("ATTLOG ACKNOWLEDGED; records=%s; counts=%s", len(records), counts)
    return plain_response(f"OK: {len(records)}")


# ==========================================
# DEVICE POLLING
# ==========================================

@app.get("/iclock/getrequest")
@app.get("/iclock/getrequest.aspx")
def get_request():

    sn = request.args.get("SN", "")

    if not valid_device(sn):

        return plain_response(
            "Unknown device",
            403
        )

    return plain_response("OK")


# ==========================================
# DEVICE COMMAND RESPONSE
# ==========================================

@app.route(
    "/iclock/devicecmd",
    methods=["GET", "POST"]
)
@app.route(
    "/iclock/devicecmd.aspx",
    methods=["GET", "POST"]
)
def device_command():

    return plain_response(
        "NOT IMPLEMENTED",
        503
    )


# ==========================================
# START APPLICATION
# ==========================================

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port
    )
