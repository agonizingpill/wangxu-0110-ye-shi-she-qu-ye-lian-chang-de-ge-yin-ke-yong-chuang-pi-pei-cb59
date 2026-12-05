"""Night-rehearsal complaints: suspect rooms, one attribution, late corrections.

A complaint is opened with the incident interval and the confirmed orders
(confirmation slips / acknowledgements) that overlap it. The rooms of those
orders are the suspects. A complaint is attributed to exactly one room; when
the room is not yet known the complaint stays *unidentified* with all suspects.
A correction is a new revision: it may move the interval, add confirmed
evidence, or (re)name the single attributed room.

Every mutation advances one global decision epoch. Search reads the epoch and
all complaint rows inside a single write transaction, so the recommendation and
the rationale it reports always use the same decision version.
"""
from runtime.errors import BusinessError
from domain import input_fields as parse, rooms

EPOCH_NAME = "complaint:epoch"
EVIDENCE_STATES = ("confirmed", "released")


def epoch(conn):
    row = conn.execute("SELECT value FROM service_metadata WHERE name=?", (EPOCH_NAME,)).fetchone()
    try:
        return int(row["value"]) if row else 0
    except (TypeError, ValueError):
        return 0


def _advance(conn):
    current = epoch(conn)
    conn.execute(
        "INSERT INTO service_metadata(name,value) VALUES(?,?) "
        "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (EPOCH_NAME, str(current + 1)),
    )


def suspects(conn, code):
    return [row["room"] for row in conn.execute(
        "SELECT room FROM complaint_suspects WHERE complaint=? ORDER BY room", (code,)
    ).fetchall()]


def evidence(conn, code):
    return [dict(row) for row in conn.execute(
        "SELECT commitment,opening,room,acknowledgement FROM complaint_evidence "
        "WHERE complaint=? ORDER BY commitment", (code,),
    ).fetchall()]


def load(conn, code):
    return parse.require_row(
        conn.execute("SELECT * FROM complaints WHERE code=?", (code,)).fetchone(),
        "Complaint",
    )


def involved_rooms(complaint, suspect_rooms):
    """Rooms one complaint case implicates.

    Once attributed, the blamed room is the only implicated room. Until then
    every circled suspect stays implicated: any one could be the blamed room.
    """
    if complaint["attributed_room"] is not None:
        return [complaint["attributed_room"]]
    return list(suspect_rooms)


def overlaps(complaint, slot):
    """The confirmed order must fall on the complaint's day inside the incident."""
    return slot["day"] == complaint["day"] and min(complaint["ends"], slot["ends"]) > max(
        complaint["starts"], slot["starts"]
    )


def _confirmation(conn, reference):
    """A confirmation slip (acknowledgement) or a commitment reference."""
    row = conn.execute(
        "SELECT * FROM commitments WHERE acknowledgement=? AND state IN ('confirmed','released')",
        (reference,),
    ).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM commitments WHERE reference=?", (reference,)).fetchone()
    if row is None:
        raise BusinessError("Confirmation order not found", 404)
    if row["state"] not in EVIDENCE_STATES or row["acknowledgement"] is None:
        raise BusinessError("Only a confirmed order can shortlist a suspect room")
    return row


def _references(body):
    values = []
    for key in ("confirmations", "acknowledgements", "orders", "openings"):
        value = body.get(key)
        if value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise BusinessError(f"{key} must be a list of references", 400)
        values.extend(value)
    return values


def _auto_overlaps(conn, complaint):
    """Confirmed orders whose windows overlap the incident on the same day."""
    return conn.execute(
        "SELECT c.*, o.room AS opening_room FROM commitments c JOIN openings o ON o.code=c.opening "
        "WHERE o.day=? AND c.state IN ('confirmed','released') AND o.starts<? AND o.ends>? "
        "ORDER BY c.reference",
        (complaint["day"], complaint["ends"], complaint["starts"]),
    ).fetchall()


def _add_evidence(conn, complaint, references):
    """Attach confirmed orders; without a list every overlapping order counts."""
    added = []
    if references:
        orders = []
        for reference in references:
            try:
                orders.append(_confirmation(conn, reference))
            except BusinessError:
                shortlist = conn.execute(
                    "SELECT * FROM commitments WHERE opening=? AND state IN ('confirmed','released') "
                    "ORDER BY reference LIMIT 1",
                    (reference,),
                ).fetchone()
                if shortlist is None or shortlist["acknowledgement"] is None:
                    raise BusinessError("Only a confirmed order can shortlist a suspect room")
                orders.append(shortlist)
        pairs = [(order, order["opening"]) for order in orders]
    else:
        pairs = [(order, order["code"]) for order in _auto_overlaps(conn, complaint)]
    for order, opening_code in pairs:
        slot = rooms.opening(conn, opening_code)
        if not overlaps(complaint, slot):
            # Only orders inside the incident interval identify suspects; a
            # confirmation from outside the stated period simply does not count.
            continue
        conn.execute(
            "INSERT INTO complaint_evidence(complaint,commitment,opening,room,acknowledgement) "
            "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
            (complaint["code"], order["reference"], opening_code, slot["room"],
             order["acknowledgement"]),
        )
        added.append(slot["room"])
    return added


def _rebuild_suspects(conn, complaint):
    """Recompute suspects; drop evidence that no longer meets the incident."""
    conn.execute("DELETE FROM complaint_suspects WHERE complaint=?", (complaint["code"],))
    rooms_seen = []
    for row in conn.execute(
        "SELECT opening,room FROM complaint_evidence WHERE complaint=? ORDER BY commitment",
        (complaint["code"],),
    ).fetchall():
        slot = rooms.opening(conn, row["opening"])
        if not overlaps(complaint, slot):
            conn.execute(
                "DELETE FROM complaint_evidence WHERE complaint=? AND opening=?",
                (complaint["code"], row["opening"]),
            )
            continue
        if row["room"] not in rooms_seen:
            rooms_seen.append(row["room"])
            conn.execute(
                "INSERT INTO complaint_suspects(complaint,room) VALUES(?,?) ON CONFLICT DO NOTHING",
                (complaint["code"], row["room"]),
            )
    return rooms_seen


def _set_attribution(conn, complaint, room):
    present = suspects(conn, complaint["code"])
    if room not in present:
        raise BusinessError("Room is not a suspect in this complaint")
    conn.execute("UPDATE complaints SET attributed_room=? WHERE code=?",
                 (room, complaint["code"]))


def register(conn, body, actor):
    code = parse.identifier(body["code"], "complaint")
    day = parse.day(body["day"])
    start, end = parse.minute_interval(body["starts"], body["ends"])
    detail = parse.words(body["detail"], "complaint description", maximum=140)
    if conn.execute("SELECT 1 FROM complaints WHERE code=?", (code,)).fetchone():
        raise BusinessError("Complaint has already been registered")
    conn.execute(
        "INSERT INTO complaints(code,day,starts,ends,detail,revision) VALUES(?,?,?,?,?,1)",
        (code, day, start, end, detail),
    )
    complaint = load(conn, code)
    _add_evidence(conn, complaint, _references(body))
    present = _rebuild_suspects(conn, complaint)
    # The room may not be known yet: an incident with no overlapping confirmed
    # order is still registered and can gain evidence through a correction.
    room = body.get("attributed_room", body.get("room"))
    if room is not None:
        # Naming a suspect at registration means the room is already identified.
        _set_attribution(conn, complaint, parse.identifier(room, "room"))
    _advance(conn)
    _history(conn, code, "registered", ",".join(present) or "no suspected room", actor)
    return _read(conn, code)


def attribute(conn, body, actor):
    """Identify exactly one suspect room, guarded by the complaint revision."""
    code = parse.identifier(body["code"], "complaint")
    room = parse.identifier(body["room"], "room")
    complaint = load(conn, code)
    expected = parse.whole(body.get("revision", complaint["revision"]),
                           "complaint revision", 1, 99999)
    if complaint["revision"] != expected:
        raise BusinessError("Complaint revision has changed")
    if room not in suspects(conn, code):
        raise BusinessError("Room is not a suspect in this complaint")
    if complaint["attributed_room"] == room:
        return _read(conn, code)
    if complaint["attributed_room"] is not None:
        raise BusinessError("Complaint has already been attributed to another room")
    conn.execute(
        "UPDATE complaints SET attributed_room=?,revision=revision+1 WHERE code=?", (room, code),
    )
    _advance(conn)
    _history(conn, code, "attributed", room, actor)
    return _read(conn, code)


def correct(conn, body, actor):
    """Append a late correction: interval, description, evidence or attribution."""
    code = parse.identifier(body["code"], "complaint")
    complaint = load(conn, code)
    expected = parse.whole(body.get("revision", complaint["revision"]),
                           "complaint revision", 1, 99999)
    if complaint["revision"] != expected:
        raise BusinessError("Complaint revision has changed")
    day = parse.day(body["day"]) if "day" in body else complaint["day"]
    if "starts" in body or "ends" in body:
        start, end = parse.minute_interval(
            body.get("starts", complaint["starts"]), body.get("ends", complaint["ends"]),
        )
    else:
        start, end = complaint["starts"], complaint["ends"]
    detail = parse.words(body["detail"], "complaint description", maximum=140) \
        if "detail" in body else complaint["detail"]
    conn.execute(
        "UPDATE complaints SET day=?,starts=?,ends=?,detail=?,revision=revision+1 WHERE code=?",
        (day, start, end, detail, code),
    )
    complaint = load(conn, code)
    references = _references(body)
    if references:
        _add_evidence(conn, complaint, references)
    present = _rebuild_suspects(conn, complaint)
    room = body.get("attributed_room", body.get("room"))
    if room is not None:
        _set_attribution(conn, complaint, parse.identifier(room, "room"))
        note = parse.identifier(room, "room")
    else:
        note = body.get("note") or "corrected"
    current = load(conn, code)
    if current["attributed_room"] is not None and current["attributed_room"] not in present:
        raise BusinessError("Attribution no longer matches the corrected suspects; name a room")
    _advance(conn)
    _history(conn, code, "corrected", parse.words(str(note), "correction note", maximum=140), actor)
    return _read(conn, code)


def _history(conn, code, change, detail, actor):
    conn.execute(
        "INSERT INTO complaint_history(complaint,event,detail,role) VALUES(?,?,?,?)",
        (code, change, detail, actor),
    )


def _read(conn, code):
    complaint = load(conn, code)
    present = suspects(conn, code)
    identity = dict(complaint)
    identity.update({
        "suspects": present,
        "evidence": evidence(conn, code),
        "state": "identified" if complaint["attributed_room"] else "unidentified",
        "implicated_rooms": involved_rooms(complaint, present),
        "history": [dict(row) for row in conn.execute(
            "SELECT event,detail,role,occurred_at FROM complaint_history "
            "WHERE complaint=? ORDER BY id", (code,),
        ).fetchall()],
    })
    return identity


def listing(conn, body, _role):
    day = body.get("day")
    if day is not None:
        day = parse.day(day)
    rows = conn.execute(
        "SELECT code FROM complaints WHERE (? IS NULL OR day=?) ORDER BY code", (day, day),
    ).fetchall()
    return {"complaints": [_read(conn, row["code"]) for row in rows]}


def review(conn, body, _role):
    return _read(conn, parse.identifier(body["code"], "complaint"))


def decisions(conn, day):
    """One consistent snapshot of every complaint decision relevant to a day."""
    version = epoch(conn)
    records = []
    for row in conn.execute("SELECT * FROM complaints WHERE day=? ORDER BY code", (day,)).fetchall():
        present = suspects(conn, row["code"])
        records.append({
            "complaint": row["code"],
            "state": "identified" if row["attributed_room"] else "unidentified",
            "attributed_room": row["attributed_room"],
            "revision": row["revision"],
            "starts": row["starts"],
            "ends": row["ends"],
            "suspects": present,
            "implicated_rooms": involved_rooms(row, present),
        })
    return {"version": version, "records": records}
