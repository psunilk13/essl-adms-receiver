
import os
from datetime import datetime, timezone
from flask import Flask, request, jsonify, Response

app = Flask(__name__)

# Test mode only. No real attendance data is stored.
# Do not connect a live biometric device yet.

@app.route("/")
def home():
    return jsonify({
        "application": "eSSL X2008 ADMS Receiver",
        "mode": "TEST ONLY",
        "status": "running"
    })


@app.route("/health")
def health():
    return jsonify({
        "status": "ok",
        "timestamp": datetime.now(
            timezone.utc
        ).isoformat()
    })


@app.route(
    "/iclock/cdata",
    methods=["GET", "POST"]
)
@app.route(
    "/iclock/cdata.aspx",
    methods=["GET", "POST"]
)
def cdata():

    # Prevent accidental acceptance of real device data.
    # This endpoint is for synthetic testing only.
    if request.method == "GET":
        return Response(
            "TEST RECEIVER - NOT READY FOR DEVICE\n",
            mimetype="text/plain"
        )

    return Response(
        "TEST MODE - ATTENDANCE NOT ACCEPTED\n",
        status=503,
        mimetype="text/plain"
    )


@app.route("/iclock/getrequest")
@app.route("/iclock/getrequest.aspx")
def getrequest():
    return Response(
        "TEST RECEIVER\n",
        mimetype="text/plain"
    )


@app.route(
    "/iclock/devicecmd",
    methods=["GET", "POST"]
)
@app.route(
    "/iclock/devicecmd.aspx",
    methods=["GET", "POST"]
)
def devicecmd():
    return Response(
        "TEST RECEIVER\n",
        mimetype="text/plain"
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
