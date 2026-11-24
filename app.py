

# ==========================================
# PROCESS INDIVIDUAL PUNCH
# ==========================================

def process_punch(log):

    name = log["name"]
    device_id = log["device_user_id"]
    punch_time = log["punch_time"]

    if (
        log.get("status") in ("Processed", "Duplicate")
        and log.get("employee_checkin")
    ):
        return "duplicates"

    punch_date = datetime.strptime(
        punch_time,
        "%Y-%m-%d %H:%M:%S"
    ).date()

    if punch_date < SYNC_START_DATE:

        update_punch_log(name, {
            "status": "Blocked",
            "remarks": "Before synchronization start date"
        })

        return "blocked"

    employee = get_employee(device_id)

    if not employee:

        update_punch_log(name, {
            "status": "Unmapped",
            "remarks": "Missing, inactive or duplicate employee mapping"
        })

        return "unmapped"

    existing = checkin_exists(
        employee,
        punch_time
    )

    if existing:

        update_punch_log(name, {
            "employee": employee,
            "status": "Duplicate",
            "employee_checkin": existing,
            "remarks": "Employee Checkin already exists"
        })

        return "duplicates"

    if not ERP_SYNC_ENABLED:

        update_punch_log(name, {
            "employee": employee,
            "status": "Pending",
            "remarks": "Dry run - ready for synchronization"
        })

        logger.info(
            "WOULD CREATE CHECKIN; device_id=%s",
            device_id
        )

        return "would_create"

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

    logger.info(
        "CHECKIN CREATED; device_id=%s",
        device_id
    )

    return "created"


# ==========================================
# ADMS INITIALIZATION
# ==========================================

@app.get("/iclock/cdata")
@app.get("/iclock/cdata.aspx")
def initialize_device():

    sn = request.args.get("SN", "")

    if not valid_device(sn):
        return plain_response("Unknown device", 403)

    logger.info("ADMS INITIALIZATION RECEIVED")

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

    if not valid_device(sn):
        return plain_response("Unknown device", 403)

    if table != "ATTLOG":
        return plain_response("Unsupported table", 503)

    payload = request.get_data(cache=False)

    try:

        records = parse_attendance(payload)

        logger.info(
            "ATTLOG BATCH; records=%s",
            len(records)
        )

        # First store the entire batch permanently.

        buffered = []

        for record in records:

            log = store_punch(sn, record)

            buffered.append(log)

        logger.info(
            "BUFFER COMPLETE; total=%s",
