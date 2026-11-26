import os
import threading
import time
import hmac
import ipaddress
from zoneinfo import ZoneInfo
import re
import json
import hashlib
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

DUPLICATE_BLOCK_SECONDS = int(os.environ.get("DUPLICATE_BLOCK_SECONDS", "30"))
if DUPLICATE_BLOCK_SECONDS < 0:
    raise ValueError("DUPLICATE_BLOCK_SECONDS must be non-negative")

RECOVERY_FROM = os.environ.get("RECOVERY_FROM_DATE", "").strip()
RECOVERY_START = datetime.strptime(RECOVERY_FROM, "%Y-%m-%d %H:%M:%S") if RECOVERY_FROM else None
if ERP_SYNC_ENABLED and RECOVERY_START is None:
    raise ValueError("RECOVERY_FROM_DATE required before enabling sync")
RECOVERY_INTERVAL = max(15, int(os.environ.get("RECOVERY_INTERVAL_SECONDS", "60")))
FUTURE_SECONDS = max(0, int(os.environ.get("FUTURE_TOLERANCE_SECONDS", "300")))
DEVICE_TZ = ZoneInfo(os.environ.get("DEVICE_TIMEZONE", "Asia/Kolkata"))
DEVICE_TOKEN = os.environ.get("DEVICE_TOKEN", "")
DEVICE_NETWORKS = [ipaddress.ip_network(x.strip()) for x in os.environ.get("DEVICE_ALLOWED_CIDRS", "").split(",") if x.strip()]
PROCESS_LOCK = threading.Lock()
WAKE = threading.Event()
STATE = {"last_recovery": None, "last_error": None, "last_started": None, "last_progress": None, "counts": {}}
RECOVERY_THREAD = None
START_LOCK = threading.Lock()
BUFFER_PATH = "/api/resource/Biometric%20Punch%20Log"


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

    with urllib.request.urlopen(
        req,
        timeout=10
    ) as res:

        return json.loads(
            res.read().decode("utf-8")
        )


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
    try:
        checkpoint = get_sync_checkpoint()
        checkpoint_error = None
    except Exception as exc:
        checkpoint = {}
        checkpoint_error = type(exc).__name__

    return jsonify({
        "recovery_thread_alive": bool(RECOVERY_THREAD and RECOVERY_THREAD.is_alive()),
        "last_recovery_started": STATE["last_started"],
        "last_recovery_progress": STATE["last_progress"],
        "last_recovery_counts": STATE["counts"],
        "checkpoint": checkpoint,
        "checkpoint_error": checkpoint_error,
        "application": "eSSL X2008 ADMS Receiver",
        "status": "running",
        "erp_sync_enabled": ERP_SYNC_ENABLED,
        "sync_start_date": str(SYNC_START_DATE),
        "duplicate_block_seconds": DUPLICATE_BLOCK_SECONDS,
        "version": "2.3",
        "recovery_from_date": RECOVERY_FROM or None,
        "recovery_interval_seconds": RECOVERY_INTERVAL,
        "last_recovery": STATE["last_recovery"],
        "last_recovery_error": STATE["last_error"]
    })


@app.get("/health")
def health():

    return jsonify({
        "status": "ok"
    })


@app.get("/ready")
def ready():
    try:
        erp_request(BUFFER_PATH + "?limit_page_length=1&fields=%5B%22name%22%5D")
        return jsonify({"erp": "reachable"})
    except Exception:
        return jsonify({"erp": "unavailable"}), 503


# ==========================================
# EMPLOYEE MAPPING
# ==========================================

def get_employee(device_id):

    params = urllib.parse.urlencode({
        "filters": json.dumps([
            ["attendance_device_id", "=", device_id]
        ]),
        "fields": json.dumps([
            "name",
            "status"
        ]),
        "limit_page_length": 2
    })

    result = erp_request(
        "/api/resource/Employee?" + params
    )

    employees = result.get("data", [])

    if len(employees) != 1:
        return None

    employee = employees[0]

    if employee.get("status") != "Active":
        return None

    return employee["name"]


# ==========================================
# PARSE ATTENDANCE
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
# UNIQUE PUNCH KEY
# ==========================================

def generate_punch_key(sn, device_id, punch_time):

    value = json.dumps([
        sn,
        device_id,
        punch_time
    ])

    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


# ==========================================
# BIOMETRIC PUNCH LOG
# ==========================================

def get_punch_log(punch_key):

    try:

        result = erp_request(
            BUFFER_PATH + "/" + punch_key
        )

        return result["data"]

    except urllib.error.HTTPError as e:

        if e.code == 404:
            return None

        raise


def store_punch(sn, record):

    device_id = record["device_id"]
    punch_time = record["punch_time"]

    punch_datetime = datetime.strptime(
        punch_time,
        "%Y-%m-%d %H:%M:%S"
    )

    punch_key = generate_punch_key(
        sn,
        device_id,
        punch_time
    )

    existing = get_punch_log(punch_key)

    if existing:
        return existing

    status = "Pending"
    remarks = ""

    if punch_datetime < SYNC_START_DATE:

        status = "Blocked"
        remarks = "Before synchronization start time"
    elif punch_datetime > datetime.now(DEVICE_TZ).replace(tzinfo=None) + timedelta(seconds=FUTURE_SECONDS):
        status = "Blocked"
        remarks = "Future timestamp - manual review required"

    data = {
        "punch_key": punch_key,
        "device_serial_number": sn,
        "device_user_id": device_id,
        "punch_time": punch_time,
        "status": status,
        "remarks": remarks
    }

    try:

        result = erp_request(
            BUFFER_PATH,
            method="POST",
            data=data
        )

        logger.info(
            "PUNCH BUFFERED; status=%s",
            status
        )

        return result["data"]

    except Exception:

        existing = get_punch_log(punch_key)

        if existing:
            return existing

        raise


def update_punch_log(name, data):

    return erp_request(
        BUFFER_PATH + "/" + urllib.parse.quote(
            name,
            safe=""
        ),
        method="PUT",
        data=data
    )


# ==========================================
# EMPLOYEE CHECKIN DUPLICATE CHECK
# ==========================================

def checkin_exists(employee, punch_time):

    params = urllib.parse.urlencode({
        "filters": json.dumps([
            ["employee", "=", employee],
            ["time", "=", punch_time]
        ]),
        "fields": json.dumps(["name"]),
        "limit_page_length": 1
    })

    result = erp_request(
        "/api/resource/Employee%20Checkin?" + params
    )

    records = result.get("data", [])

    if records:
        return records[0]["name"]

    return None


def nearby_checkin(employee, punch_time):
    # Exact matches are handled separately, including POST recovery.
    if DUPLICATE_BLOCK_SECONDS == 0:
        return None

    moment = datetime.strptime(punch_time, "%Y-%m-%d %H:%M:%S")
    window = timedelta(seconds=DUPLICATE_BLOCK_SECONDS)
    lower = (moment - window).strftime("%Y-%m-%d %H:%M:%S")
    upper = (moment + window).strftime("%Y-%m-%d %H:%M:%S")
    params = urllib.parse.urlencode({
        "filters": json.dumps([
            ["employee", "=", employee],
            ["time", ">", lower],
            ["time", "<", upper]
        ]),
        "fields": json.dumps(["name", "time"]),
        "order_by": "time asc",
        "limit_page_length": 1
    })
    result = erp_request("/api/resource/Employee%20Checkin?" + params)
    records = result.get("data", [])
    return records[0]["name"] if records else None


# ==========================================
# CREATE EMPLOYEE CHECKIN
# ==========================================

def next_log_type(employee, punch_time):
    day_start = punch_time[:10] + " 00:00:00"
    params = urllib.parse.urlencode({
        "filters": json.dumps([
            ["employee", "=", employee],
            ["time", ">=", day_start],
            ["time", "<", punch_time]
        ]),
        "fields": json.dumps(["name", "time", "log_type"]),
        "order_by": "time desc, creation desc",
        "limit_page_length": 1
    })
    rows = erp_request("/api/resource/Employee%20Checkin?" + params)["data"]
    if not rows:
        return "IN"
    previous = rows[0].get("log_type")
    if previous not in ("IN", "OUT"):
        raise ValueError("Previous checkin has no valid log type")
    return "OUT" if previous == "IN" else "IN"


def create_checkin(employee, punch_time, sn):
    log_type = next_log_type(employee, punch_time)

    data = {
        "employee": employee,
        "time": punch_time,
        "device_id": sn,
        "log_type": log_type,
        "skip_auto_attendance": 0
    }

    try:

        result = erp_request(
            "/api/resource/Employee%20Checkin",
            method="POST",
            data=data
        )

        saved = result["data"]
        if saved.get("log_type") != log_type:
            logger.warning("ERP LOG TYPE MISMATCH; expected=%s actual=%s", log_type, saved.get("log_type"))
        return saved["name"]

    except Exception:

        existing = checkin_exists(
            employee,
            punch_time
        )

        if existing:
            return existing

        raise


# ==========================================
# PROCESS INDIVIDUAL PUNCH
# ==========================================

def process_punch(log):

    name = log["name"]
    device_id = log["device_user_id"]
    punch_time = log["punch_time"]

    if log.get("status") == "Blocked" and log.get("remarks") != "Before synchronization start time":
        return "blocked"
    if RECOVERY_START and datetime.fromisoformat(punch_time) < RECOVERY_START:
        return "excluded"
    if datetime.fromisoformat(punch_time) > datetime.now(DEVICE_TZ).replace(tzinfo=None) + timedelta(seconds=FUTURE_SECONDS):
        update_punch_log(name, {"status": "Blocked", "remarks": "Future timestamp - manual review required"})
        return "blocked"

    # Do not process already completed punches.

    if log.get("status") in ("Processed", "Duplicate"):
        return "duplicates"

    punch_datetime = datetime.strptime(
        punch_time,
        "%Y-%m-%d %H:%M:%S"
    )

    # ======================================
    # BLOCK ALL OLD PUNCHES
    # ======================================

    if punch_datetime < SYNC_START_DATE:

        if log.get("status") != "Blocked":

            update_punch_log(name, {
                "status": "Blocked",
                "remarks": (
                    "Before synchronization start time"
                )
            })

        return "blocked"

    # ======================================
    # EMPLOYEE MAPPING
    # ======================================

    employee = get_employee(device_id)

    if not employee:

        update_punch_log(name, {
            "status": "Unmapped",
            "remarks": (
                "Missing, inactive or duplicate "
                "employee mapping"
            )
        })

        logger.info("EMPLOYEE MAPPING NOT FOUND")

        return "unmapped"

    # ======================================
    # DUPLICATE CHECK
    # ======================================

    existing = checkin_exists(
        employee,
        punch_time
    )

    reason = "Employee Checkin already exists"
    if not existing:
        existing = nearby_checkin(employee, punch_time)
        reason = f"Employee Checkin within {DUPLICATE_BLOCK_SECONDS} seconds"

    if existing:

        update_punch_log(name, {
            "employee": employee,
            "status": "Duplicate",
            "employee_checkin": existing,
            "remarks": reason
        })

        return "duplicates"

    # ======================================
    # DRY RUN
    # ======================================

    if not ERP_SYNC_ENABLED:

        update_punch_log(name, {
            "employee": employee,
            "status": "Pending",
            "remarks": "Dry run - ready for synchronization"
        })

        logger.info("WOULD CREATE CHECKIN")

        return "would_create"

    # ======================================
    # CREATE EMPLOYEE CHECKIN
    # ======================================

    checkin = create_checkin(
        employee,
        punch_time,
        log["device_serial_number"]
    )

    update_punch_log(name, {
        "employee": employee,
        "status": "Processed",
        "employee_checkin": checkin,
        "remarks": "Employee Checkin synchronized"
    })

    logger.info("CHECKIN CREATED")

    return "created"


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
    # ======================================
    # PERMANENTLY STORE ATTENDANCE
    # ======================================

    try:

        records = parse_attendance(payload)

        logger.info(
            "ATTLOG BATCH; records=%s",
            len(records)
        )

        buffered = []

        deadline = time.monotonic() + 45
        for record in records:
            if time.monotonic() > deadline:
                raise TimeoutError("Buffer budget exceeded; retry batch")
            log = store_punch(sn, record)

            buffered.append(log)

        logger.info(
            "BUFFER COMPLETE; total=%s",
            len(buffered)
        )

    except Exception as e:

        logger.error(
            "BUFFER FAILED; type=%s; http_status=%s",
            type(e).__name__,
            getattr(e, "code", "")
        )

        return plain_response(
            "BUFFER FAILED",
            503
        )

    WAKE.set()
    logger.info("DEVICE ACKNOWLEDGED; records=%s", len(records))
    return plain_response(f"OK: {len(records)}")


def get_sync_checkpoint():
    # Read durable state from ERP, never from a local cursor.
    # Latest inserted row and greatest punch time can differ on delayed uploads.
    base = [["device_serial_number", "=", DEVICE_SERIAL]]
    def latest(filters, order):
        params = urllib.parse.urlencode({
            "filters": json.dumps(base + filters),
            "fields": json.dumps(["punch_time", "creation"]),
            "order_by": order,
            "limit_page_length": 1
        })
        rows = erp_request(BUFFER_PATH + "?" + params)["data"]
        return rows[0] if rows else {}
    received = latest([], "creation desc, name desc")
    processed = latest([["status", "=", "Processed"]], "punch_time desc, name desc")
    return {
        "last_received_punch_time": received.get("punch_time"),
        "last_received_record_creation": received.get("creation"),
        "last_processed_punch_time": processed.get("punch_time")
    }


def recover_once():
    # ERP is the durable queue; no local cursor is needed after restart.
    if not ERP_SYNC_ENABLED or RECOVERY_START is None:
        return
    with PROCESS_LOCK:
        STATE["last_started"] = datetime.now(DEVICE_TZ).isoformat()
        counts = {}
        STATE["counts"] = counts
        # Fetch two disjoint queues, including only old-cutoff blocked rows.
        # Snapshot before changing statuses; process oldest first across both.
        rows_all = []
        base = [["device_serial_number", "=", DEVICE_SERIAL],
                ["punch_time", ">=", max(SYNC_START_DATE, RECOVERY_START).strftime("%Y-%m-%d %H:%M:%S")]]
        for extra in ([ ["status", "in", ["Pending", "Failed", "Unmapped"]] ],
                      [["status", "=", "Blocked"], ["remarks", "=", "Before synchronization start time"]]):
            offset = 0
            while True:
                params = urllib.parse.urlencode({"filters": json.dumps(base + extra),
                    "fields": json.dumps(["name", "device_user_id", "device_serial_number", "punch_time", "status", "employee_checkin", "remarks"]),
                    "order_by": "punch_time asc, name asc", "limit_page_length": 100, "limit_start": offset})
                rows = erp_request(BUFFER_PATH + "?" + params)["data"]
                rows_all.extend(rows)
                if len(rows) < 100:
                    break
                offset += len(rows)
        rows_all.sort(key=lambda row: (row["punch_time"], row["name"]))
        for rows in (rows_all,):
            for log in rows:
                try:
                    # Refresh status in case an administrator changed it.
                    current = get_punch_log(log["name"])
                    if not current:
                        continue
                    result = process_punch(current)
                except Exception as exc:
                    result = "failed"
                    reason = f"{type(exc).__name__}; HTTP {getattr(exc, 'code', '')}"
                    logger.error("RECOVERY FAILED; %s", reason)
                    try:
                        update_punch_log(log["name"], {"status": "Failed", "remarks": reason})
                    except Exception:
                        logger.error("FAILED TO UPDATE PUNCH STATUS")
                counts[result] = counts.get(result, 0) + 1
                STATE["last_progress"] = datetime.now(DEVICE_TZ).isoformat()
        STATE["last_recovery"] = datetime.now(DEVICE_TZ).isoformat()
        STATE["last_error"] = "Individual punch failures" if counts.get("failed") else None
        logger.info("RECOVERY COMPLETE; %s", counts)


def recovery_loop():
    startup = True
    while True:
        try:
            if startup:
                try:
                    logger.info("STARTUP CHECKPOINT; %s", get_sync_checkpoint())
                    startup = False
                except Exception as exc:
                    logger.warning("CHECKPOINT UNAVAILABLE; %s", type(exc).__name__)
            recover_once()
        except Exception as exc:
            STATE["last_error"] = type(exc).__name__
            logger.error("RECOVERY CYCLE FAILED; type=%s; HTTP=%s", type(exc).__name__, getattr(exc, "code", ""))
        WAKE.wait(RECOVERY_INTERVAL)
        WAKE.clear()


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

# Start only after Gunicorn forks: do not use --preload or multiple workers.
def ensure_recovery_thread():
    global RECOVERY_THREAD
    if not ERP_SYNC_ENABLED:
        return
    with START_LOCK:
        if RECOVERY_THREAD is None or not RECOVERY_THREAD.is_alive():
            RECOVERY_THREAD = threading.Thread(target=recovery_loop, name="punch-recovery", daemon=True)
            RECOVERY_THREAD.start()

@app.before_request
def ensure_worker_recovery():
    ensure_recovery_thread()

ensure_recovery_thread()

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port
    )
