
import os
import re
import json
import logging
import threading
import urllib.request
import urllib.error
import urllib.parse

from datetime import datetime
from flask import Flask, request, jsonify, Response


app = Flask(__name__)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("adms")

app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


# ==========================================
# CONFIGURATION
# ==========================================

ERP_URL = os.environ.get(
    "ERP_URL", ""
).rstrip("/")

ERP_API_KEY = os.environ.get(
    "ERP_API_KEY", ""
)

ERP_API_SECRET = os.environ.get(
    "ERP_API_SECRET", ""
)

ERP_SYNC_ENABLED = (
    os.environ.get("ERP_SYNC_ENABLED", "false")
    .strip().lower() == "true"
)

SYNC_FROM_DATE = os.environ.get(
    "SYNC_FROM_DATE", ""
).strip()

ALLOWED_DEVICE_SN = os.environ.get(
    "ALLOWED_DEVICE_SN", ""
).strip()

SYNC_LOCK = threading.Lock()


# ==========================================
# COMMON RESPONSE
# ==========================================

def plain_response(message, status=200):

    return Response(
        message,
        status=status,
        mimetype="text/plain"
    )


def authorized_device(sn):

    return bool(
        sn
        and ALLOWED_DEVICE_SN
        and sn == ALLOWED_DEVICE_SN
    )


# ==========================================
# ERP API REQUEST
# ==========================================

def erp_request(path, method="GET", data=None):

    if not all([
        ERP_URL,
        ERP_API_KEY,
        ERP_API_SECRET
    ]):
        raise RuntimeError(
            "ERP configuration missing"
        )

    if not ERP_URL.startswith("https://"):
        raise RuntimeError(
            "ERP HTTPS required"
        )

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
# HOME AND HEALTH
# ==========================================

@app.get("/")
def home():

    return jsonify({
        "application": "eSSL X2008 ADMS Receiver",
        "status": "running",
        "mode": (
            "LIVE SYNC"
            if ERP_SYNC_ENABLED
            else "DRY RUN"
        )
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
            "status",
            "attendance_device_id"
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

    if employee.get("attendance_device_id") != device_id:
        return None

    return employee["name"]


# ==========================================
# DUPLICATE CHECK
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

    return bool(result.get("data", []))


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

    result = erp_request(
        "/api/resource/Employee%20Checkin",
        method="POST",
        data=data
    )

    document = result.get("data", {})

    if not document.get("name"):
        raise RuntimeError(
            "Checkin creation not confirmed"
        )

    return document["name"]


# ==========================================
# PARSE ATTENDANCE DATA
# ==========================================

def parse_attendance(payload):

    records = []

    lines = [
        line
        for line in payload.decode("utf-8").splitlines()
        if line.strip()
    ]

    if not lines:
        raise ValueError(
            "Empty attendance batch"
        )

    for line in lines:

        fields = line.split("\t")

        if len(fields) < 4:
            raise ValueError(
                "Invalid attendance format"
            )

        device_id = fields[0].strip()

        if not re.fullmatch(
            r"[A-Za-z0-9_-]{1,40}",
            device_id
        ):
            raise ValueError(
                "Invalid biometric ID"
            )

        punch_datetime = datetime.strptime(
            fields[1].strip(),
            "%Y-%m-%d %H:%M:%S"
        )

        punch_time = punch_datetime.strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        records.append({
            "device_id": device_id,
            "punch_time": punch_time
        })

    records.sort(
        key=lambda record: record["punch_time"]
    )

    return records


# ==========================================
# ADMS DEVICE INITIALIZATION
# ==========================================

@app.get("/iclock/cdata")
@app.get("/iclock/cdata.aspx")
def initialize_device():

    sn = request.args.get("SN", "")

    if not authorized_device(sn):
        return plain_response(
            "Unauthorized", 403
        )

    logger.info(
        "ADMS INITIALIZATION RECEIVED"
    )

    response = (
        f"GET OPTION FROM: {sn}\n"
        "ErrorDelay=60\n"
        "Delay=30\n"
        "Realtime=1\n"
    )

    return plain_response(response)


# ==========================================
# RECEIVE AND SYNC ATTENDANCE
# ==========================================

@app.post("/iclock/cdata")
@app.post("/iclock/cdata.aspx")
def receive_attendance():

    sn = request.args.get("SN", "")
    table = request.args.get("table", "")

    if not authorized_device(sn):
        return plain_response(
            "Unauthorized", 403
        )

    if table.upper() != "ATTLOG":
        return plain_response(
            "Unsupported table", 503
        )

    if not SYNC_LOCK.acquire(blocking=False):
        return plain_response(
            "Receiver busy", 503
        )

    try:

        if not SYNC_FROM_DATE:
            raise ValueError(
                "SYNC_FROM_DATE missing"
            )

        cutoff = datetime.strptime(
            SYNC_FROM_DATE,
            "%Y-%m-%d"
        ).date()

        payload = request.get_data(
            cache=False
        )

        records = parse_attendance(payload)

        logger.info(
            "ATTLOG BATCH; records=%s",
            len(records)
        )

        employee_cache = {}
        processed = set()

        created = 0
        would_create = 0
        duplicates = 0
        blocked = 0
        unmapped = 0
        failed = 0

        for record in records:

            device_id = record["device_id"]
            punch_time = record["punch_time"]

            punch_date = datetime.strptime(
                punch_time,
                "%Y-%m-%d %H:%M:%S"
            ).date()

            try:

                # Employee mapping

                if device_id not in employee_cache:

                    employee_cache[device_id] = (
                        get_employee(device_id)
                    )

                employee = employee_cache[device_id]

                if not employee:

                    unmapped += 1

                    logger.info(
                        "UNMAPPED EMPLOYEE; "
                        "device_id=%s",
                        device_id
                    )

                    continue

                # Duplicate protection

                key = (employee, punch_time)

                if key in processed:

                    duplicates += 1
                    continue

                if checkin_exists(
                    employee,
                    punch_time
                ):

                    duplicates += 1
                    processed.add(key)
                    continue

                # Date restriction

                if punch_date < cutoff:

                    blocked += 1

                    logger.info(
                        "PUNCH BLOCKED; "
                        "date=%s; cutoff=%s",
                        punch_date,
                        cutoff
                    )

                    continue

                # Create Employee Checkin

                if ERP_SYNC_ENABLED:

                    create_checkin(
                        employee,
                        punch_time,
                        sn
                    )

                    created += 1

                    logger.info(
                        "EMPLOYEE CHECKIN CREATED; "
                        "device_id=%s",
                        device_id
                    )

                else:

                    would_create += 1

                processed.add(key)

            except urllib.error.HTTPError as e:

                failed += 1

                logger.error(
                    "ERP CHECKIN FAILED; status=%s",
                    e.code
                )

            except Exception as e:

                failed += 1

                logger.error(
                    "RECORD PROCESSING FAILED; type=%s",
                    type(e).__name__
                )

        # Synchronization summary

        logger.info(
            "SYNC COMPLETE; total=%s; "
            "created=%s; would_create=%s; "
            "duplicates=%s; blocked=%s; "
            "unmapped=%s; failed=%s",
            len(records),
            created,
            would_create,
            duplicates,
            blocked,
            unmapped,
            failed
        )

        # Dry run: do not acknowledge records

        if not ERP_SYNC_ENABLED:

            return plain_response(
                "DRY RUN - DATA NOT STORED",
                503
            )

        # Preserve unresolved records

        if unmapped or blocked or failed:

            return plain_response(
                "PARTIAL SYNC - RECORDS PENDING",
                503
            )

        # Acknowledge only fully processed batch

        return plain_response(
            f"OK: {len(records)}",
            200
        )

    except Exception as e:

        logger.error(
            "ATTLOG PROCESSING FAILED; type=%s",
            type(e).__name__
        )

        return plain_response(
            "ATTLOG PROCESSING FAILED",
            503
        )

    finally:

        SYNC_LOCK.release()


# ==========================================
# DEVICE POLLING
# ==========================================

@app.get("/iclock/getrequest")
@app.get("/iclock/getrequest.aspx")
def get_request():

    sn = request.args.get("SN", "")

    if not authorized_device(sn):
        return plain_response(
            "Unauthorized", 403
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

    sn = request.args.get("SN", "")

    if not authorized_device(sn):
        return plain_response(
            "Unauthorized", 403
        )

    return plain_response(
        "NOT IMPLEMENTED", 503
    )


# ==========================================
# ERP CONNECTION TEST
# ==========================================

def test_erp_connection():

    try:

        erp_request(
            "/api/method/frappe.auth.get_logged_user"
        )

        logger.info(
            "ERP CONNECTION SUCCESS"
        )

    except Exception as e:

        logger.error(
            "ERP CONNECTION FAILED; type=%s",
            type(e).__name__
        )


test_erp_connection()

logger.info(
    "RECEIVER STARTED; sync_enabled=%s; cutoff=%s",
    ERP_SYNC_ENABLED,
    SYNC_FROM_DATE
)


# ==========================================
# APPLICATION START
# ==========================================

if __name__ == "__main__":

    port = int(
        os.environ.get("PORT", 10000)
    )

    app.run(
        host="0.0.0.0",
        port=port
    )
