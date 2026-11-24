import os
import logging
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

    logger.info(
        "ADMS DATA RECEIVED; serial_present=%s; "
        "table=%r; bytes=%s",
        bool(sn),
        table[:32],
        len(payload)
    )

    # Do not acknowledge records until
    # permanent storage is implemented.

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


if __name__ == "__main__":

    port = int(os.environ.get("PORT", 10000))

    app.run(
        host="0.0.0.0",
        port=port
    )
