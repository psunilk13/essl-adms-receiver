import os
import logging
import urllib.request
import urllib.error
import json
import urllib.parse
from flask import Flask, request, jsonify, Response

app = Flask(__name__)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("adms")

app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024


@app.get("/")
def home():
    return jsonify({
        "application": "eSSL X2008 ADMS Receiver",
        "status": "running",
        "mode": "ADMS CONNECTION TEST"
    })


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


# ADMS Device Initialization
@app.get("/iclock/cdata")
@app.get("/iclock/cdata.aspx")
def initialize_device():

    sn = request.args.get("SN", "")

    if not sn:
        return Response(
            "Missing SN",
            status=400,
            mimetype="text/plain"
        )

    logger.info(
        "ADMS INITIALIZATION RECEIVED; serial_present=True"
    )

    response = (
        f"GET OPTION FROM: {sn}\n"
        "ErrorDelay=60\n"
        "Delay=30\n"
        "Realtime=1\n"
    )

    return Response(
        response,
        mimetype="text/plain"
    )


# Attendance Data Reception
@app.post("/iclock/cdata")
@app.post("/iclock/cdata.aspx")
def receive_attendance():

    sn = request.args.get("SN", "")
    table = request.args.get("table", "")
    payload = request.get_data(cache=False)

    if table == "ATTLOG":

        try:
            lines = [
                line for line in payload.decode("utf-8").splitlines()
                if line.strip()
            ]

            logger.info(
                "ATTLOG RECORD COUNT: %s",
                len(lines)
            )

            for line in lines[:3]:

                fields = line.split("\t")

                logger.info(
                    "ATTLOG FORMAT; fields=%s; "
                    "status=%s; verification=%s",
                    len(fields),
                    fields[2] if len(fields) > 2 and fields[2].isdigit() else "Unknown",
                    fields[3] if len(fields) > 3 and fields[3].isdigit() else "Unknown"
                )

        except UnicodeDecodeError:
            logger.error("ATTLOG DECODING FAILED")

    logger.info(
        "ADMS DATA RECEIVED; serial_present=%s; "
        "table=%r; bytes=%s",
        bool(sn),
        table[:32],
        len(payload)
    )

    return Response(
        "DATA NOT STORED",
        status=503,
        mimetype="text/plain"
    )

# Device Polling - No Pending Commands
@app.get("/iclock/getrequest")
@app.get("/iclock/getrequest.aspx")
def get_request():

    sn = request.args.get("SN", "")

    logger.info(
        "ADMS DEVICE POLLING; serial_present=%s",
        bool(sn)
    )

    return Response(
        "OK",
        mimetype="text/plain"
    )


# Device Command Response
@app.route(
    "/iclock/devicecmd",
    methods=["GET", "POST"]
)
@app.route(
    "/iclock/devicecmd.aspx",
    methods=["GET", "POST"]
)
def device_command():

    logger.info("ADMS COMMAND RESPONSE RECEIVED")

    return Response(
        "NOT IMPLEMENTED",
        status=503,
        mimetype="text/plain"
    )
def test_erp_connection():

    erp_url = os.environ.get("ERP_URL", "").rstrip("/")
    api_key = os.environ.get("ERP_API_KEY", "")
    api_secret = os.environ.get("ERP_API_SECRET", "")

    if not all([erp_url, api_key, api_secret]):
        logger.error("ERP CONNECTION: Missing configuration")
        return

    url = (
        erp_url
        + "/api/method/frappe.auth.get_logged_user"
    )

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"token {api_key}:{api_secret}",
            "Accept": "application/json"
        },
        method="GET"
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            logger.info(
                "ERP CONNECTION SUCCESS; status=%s",
                res.status
            )

    except urllib.error.HTTPError as e:
        logger.error(
            "ERP CONNECTION FAILED; status=%s",
            e.code
        )

    except Exception as e:
        logger.error(
            "ERP CONNECTION FAILED; type=%s",
            type(e).__name__
        )


test_erp_connection()

def test_employee_mapping():

    erp_url = os.environ.get("ERP_URL", "").rstrip("/")
    api_key = os.environ.get("ERP_API_KEY", "")
    api_secret = os.environ.get("ERP_API_SECRET", "")

    device_id = "101"

    params = urllib.parse.urlencode({
        "filters": json.dumps([
            ["attendance_device_id", "=", device_id]
        ]),
        "fields": json.dumps([
            "name",
            "attendance_device_id",
            "status"
        ]),
        "limit_page_length": 2
    })

    url = erp_url + "/api/resource/Employee?" + params

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"token {api_key}:{api_secret}",
            "Accept": "application/json"
        },
        method="GET"
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as res:

            result = json.loads(res.read().decode("utf-8"))
            employees = result.get("data", [])

            if len(employees) == 1:

                employee = employees[0]

                logger.info(
                    "EMPLOYEE MAPPING SUCCESS; "
                    "device_id=%s; employee=%s; status=%s",
                    device_id,
                    employee["name"],
                    employee["status"]
                )

            elif len(employees) > 1:
                logger.error("EMPLOYEE MAPPING: Duplicate Device ID")

            else:
                logger.warning("EMPLOYEE MAPPING: Employee not found")

    except urllib.error.HTTPError as e:
        logger.error(
            "EMPLOYEE MAPPING FAILED; status=%s",
            e.code
        )

    except Exception as e:
        logger.error(
            "EMPLOYEE MAPPING FAILED; type=%s",
            type(e).__name__
        )


test_employee_mapping()



if __name__ == "__main__":

    port = int(os.environ.get("PORT", 10000))

    app.run(
        host="0.0.0.0",
        port=port
    )
