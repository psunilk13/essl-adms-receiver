
import os
import logging
from flask import Flask, request, jsonify, Response

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("adms")

TEST_MODE = True


@app.get("/")
def home():
    return jsonify({
        "application": "eSSL X2008 ADMS Receiver",
        "status": "running",
        "mode": "TEST ONLY"
    })


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/iclock/cdata")
def initialize_device():
    sn = request.args.get("SN", "")

    logger.info(
        "ADMS initialization received; serial_present=%s",
        bool(sn)
    )

    # Safe test response: do not register real devices yet.
    return Response(
        "TEST RECEIVER - NOT READY FOR DEVICE",
        mimetype="text/plain"
    )


@app.post("/iclock/cdata")
def receive_attendance():
    table = request.args.get("table", "")
    payload = request.get_data(cache=False)

    logger.info(
        "ADMS POST test; table=%s; bytes=%s",
        table[:32],
        len(payload)
    )

    # Never store or forward attendance in test mode.
    return Response(
        "TEST ONLY - DATA NOT STORED",
        status=503,
        mimetype="text/plain"
    )


@app.route("/iclock/getrequest", methods=["GET", "POST"])
def get_request():
    return Response("TEST RECEIVER", mimetype="text/plain")


@app.route("/iclock/devicecmd", methods=["GET", "POST"])
def device_command():
    return Response("TEST RECEIVER", mimetype="text/plain")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
