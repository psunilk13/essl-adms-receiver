
import os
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

ERP_URL = os.environ.get("ERP_URL", "").rstrip("/")
ERP_API_KEY = os.environ.get("ERP_API_KEY", "")
ERP_API_SECRET = os.environ.get("ERP_API_SECRET", "")

ERP_SYNC_ENABLED = (
    os.environ.get("ERP_SYNC_ENABLED", "false").lower()
    == "true"
)

ALLOWED_DEVICE_SN = os.environ.get(
    "ALLOWED_DEVICE_SN", ""
).strip()

SYNC_FROM_DATE = os.environ.get(
    "SYNC_FROM_DATE", ""
).strip()

SYNC_LOCK = threading.Lock()


# ==========================================
# RESPONSE HELPER
# ==========================================

def plain_response(message, status=200):

    return Response(
        message,
        status=status,
        mimetype="text/plain"
    )


# ==========================================
# DEVICE FILTER
# ==========================================

def authorized_device(sn):

    return bool(
        ALLOWED_DEVICE_SN
        and sn
        and sn == ALLOWED_DEVICE_SN
    )


# ==========================================
# ERPNext API HELPER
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
# FIND EMPLOYEE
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
        raise ValueError(
            "Employee missing or duplicate mapping"
        )

    employee = employees[0]

    if employee.get("status") != "Active":
        raise ValueError("Employee is not active")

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

    if not ERP_SYNC_ENABLED:
        raise RuntimeError("Live sync disabled")

    data = {
        "employee": employee,
        "time": punch_time,
        "device_id": sn,
        "skip_auto_attendance": 0
    }

    # Log Type is intentionally omitted.
    # ERPNext determines IN/OUT using Shift Type.

    result = erp_request(
        "/api/resource/Employee%20Checkin",
        method="POST",
        data=data
    )

    if not result.get("data", {}).get("name"):
        raise RuntimeError("Checkin creation unconfirmed")

    return result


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
        raise ValueError("Empty attendance batch")

    for line in lines:

        fields = line.split("\t")

        if len(fields) < 4:
            raise ValueError("Invalid attendance format")

        device_id = fields[0].strip()

        if not device_id:
            raise ValueError("Missing biometric user ID")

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
# HOME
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

    return jsonify({"status": "ok"})


# ==========================================
# DEVICE INITIALIZATION
# ==========================================

@app.get("/iclock/cdata")
@app.get("/iclock/cdata.aspx")
def initialize_device():

    sn = request.args.get("SN", "")

    if not authorized_device(sn):
        return plain_response("Unauthorized", 403)

    logger.info("ADMS INITIALIZATION SUCCESS")

    response = (
        f"GET OPTION FROM: {sn}\n"
        "ErrorDelay=60\n"
        "Delay=30\n"
        "Realtime=1\n"
    )

    return plain_response(response)


# ==========================================
# RECEIVE ATTENDANCE
# ==========================================

@app.post("/iclock/cdata")
@app.post("/iclock/cdata.aspx")
def receive_attendance():

    sn = request.args.get("SN", "")
    table = request.args.get("table", "")

    if not authorized_device(sn):
        return plain_response("Unauthorized", 403)

    if table != "ATTLOG":
        return plain_response("Unsupported table", 503)

    if not SYNC_LOCK.acquire(blocking=False):
        return plain_response("Receiver busy", 503)

    try:

        payload = request.get_data(cache=False)
        records = parse_attendance(payload)

        logger.info(
            "ATTLOG BATCH; records=%s",
            len(records)
        )

        if not SYNC_FROM_DATE:
            raise ValueError("SYNC_FROM_DATE missing")

        cutoff = datetime.strptime(
            SYNC_FROM_DATE,
            "%Y-%m-%d"
        ).date()

        employee_cache = {}
        planned = set()

        duplicates = 0
        pending = 0
        blocked = 0
        created = 0

        # Validate the complete batch before writing.

        for record in records:

            device_id = record["device_id"]
            punch_time = record["punch_time"]

            punch_date = datetime.strptime(
                punch_time,
                "%Y-%m-%d %H:%M:%S"
            ).date()

            if device_id not in employee_cache:
                employee_cache[device_id] = get_employee(
                    device_id
                )

            employee = employee_cache[device_id]

            key = (employee, punch_time)

            if key in planned:
                duplicates += 1
                continue

            if checkin_exists(employee, punch_time):
                duplicates += 1
                continue

            if punch_date < cutoff:
                blocked += 1
                continue

            planned.add(key)
            pending += 1

        logger.info(
            "ATTLOG VALIDATION; total=%s; "
            "employees=%s; duplicates=%s; "
            "pending=%s; blocked=%s",
            len(records),
            len(employee_cache),
            duplicates,
            pending,
            blocked
        )

        if not ERP_SYNC_ENABLED:

            logger.info(
                "DRY RUN COMPLETE; would_create=%s; "
                "duplicates=%s; blocked=%s",
                pending,
                duplicates,
                blocked
            )

            return plain_response(
                "DRY RUN - DATA NOT STORED",
                503
            )

        if blocked:
            return plain_response(
                "Historical records require review",
                503
            )

        # Store validated records in chronological order.

        for employee, punch_time in sorted(
            planned,
            key=lambda item: item[1]
        ):

            # Recheck before creation.
            if checkin_exists(employee, punch_time):
                continue

            create_checkin(
                employee,
                punch_time,
                sn
            )

            created += 1

        logger.info(
            "ATTLOG SYNC SUCCESS; "
            "total=%s; created=%s",
            len(records),
            created
        )

        # Acknowledge only after successful processing.

        return plain_response(
            f"OK: {len(records)}"
        )

    except urllib.error.HTTPError as e:

        logger.error(
            "ATTLOG ERP ERROR; status=%s",
            e.code
        )

        return plain_response(
            "ERP SYNC FAILED",
            503
        )

        except ValueError as e:

        safe_errors = {
            "Employee missing or duplicate mapping",
            "Employee is not active",
            "SYNC_FROM_DATE missing"
        }

        reason = (
            str(e) if str(e) in safe_errors
            else "Invalid configuration or data"
        )

        logger.error(
            "ATTLOG VALIDATION FAILED; reason=%s",
            reason
        )

        return plain_response(
            "ATTLOG VALIDATION FAILED",
            503
        )

        except ValueError as e:

        safe_errors = {
            "Employee missing or duplicate mapping",
            "Employee is not active",
            "SYNC_FROM_DATE missing"
        }

        reason = (
            str(e) if str(e) in safe_errors
            else "Invalid configuration or data"
        )

        logger.error(
            "ATTLOG VALIDATION FAILED; reason=%s",
            reason
        )

        return plain_response(
            "ATTLOG VALIDATION FAILED",
            503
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
        return plain_response("Unauthorized", 403)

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
# STARTUP
# ==========================================

logger.info(
    "RECEIVER MODE: %s",
    "LIVE SYNC" if ERP_SYNC_ENABLED else "DRY RUN"
)

if __name__ == "__main__":

    port = int(os.environ.get("PORT", 10000))

    app.run(
        host="0.0.0.0",
        port=port
    )
