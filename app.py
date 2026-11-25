import os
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
SYNC_START_DATE = datetime.strptime(SYNC_START_TEXT, "%Y-%m-%d %H:%M:%S") if SYNC_START_TEXT else datetime(1970, 1, 1)

DEVICE_SERIAL = os.environ.get(
    "ALLOWED_DEVICE_SN", ""
).strip()

DUPLICATE_BLOCK_SECONDS = int(os.environ.get("DUPLICATE_BLOCK_SECONDS", "30"))
if DUPLICATE_BLOCK_SECONDS < 0:
    raise ValueError("DUPLICATE_BLOCK_SECONDS must be non-negative")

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

def valid_device(sn):

    return bool(
        DEVICE_SERIAL
        and sn
        and sn == DEVICE_SERIAL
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
        "duplicate_block_seconds": DUPLICATE_BLOCK_SECONDS
    })


@app.get("/health")
def health():

    return jsonify({
        "status": "ok"
    })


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

def create_checkin(employee, punch_time, sn):

    data = {
        "employee": employee,
        "time": punch_time,
        "device_id": sn,
        "skip_auto_attendance": 0
    }

    try:

        result = erp_request(
            "/api/resource/Employee%20Checkin",
            method="POST",
            data=data
        )

        return result["data"]["name"]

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

    # Do not process already completed punches.

    if (
        log.get("status") in ("Processed", "Duplicate")
        and log.get("employee_checkin")
    ):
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

        for record in records:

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

    # ======================================
    # PROCESS BUFFERED PUNCHES
    # ======================================

    counts = {
        "created": 0,
        "would_create": 0,
        "duplicates": 0,
        "blocked": 0,
        "unmapped": 0,
        "failed": 0
    }

    for log in buffered:

        try:

            result = process_punch(log)

            counts[result] += 1

        except Exception as e:

            counts["failed"] += 1

            logger.error(
                "PUNCH PROCESSING FAILED; "
                "type=%s; http_status=%s",
                type(e).__name__,
                getattr(e, "code", "")
            )

            try:

                update_punch_log(log["name"], {
                    "status": "Failed",
                    "remarks": type(e).__name__
                })

            except Exception:

                logger.error(
                    "FAILED TO UPDATE PUNCH STATUS"
                )

    # ======================================
    # SYNC SUMMARY
    # ======================================

    logger.info(
        "SYNC COMPLETE; total=%s; created=%s; "
        "would_create=%s; duplicates=%s; "
        "blocked=%s; unmapped=%s; failed=%s",
        len(records),
        counts["created"],
        counts["would_create"],
        counts["duplicates"],
        counts["blocked"],
        counts["unmapped"],
        counts["failed"]
    )

    if counts["failed"]:

        return plain_response(
            "PROCESSING FAILED",
            503
        )

    # Acknowledge only after permanent storage.
    # Blocked and unmapped records remain in ERP.

    logger.info(
        "DEVICE ACKNOWLEDGED; records=%s",
        len(records)
    )

    return plain_response(
        f"OK: {len(records)}"
    )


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
