CREATE TABLE complaints (
    code TEXT PRIMARY KEY,
    day TEXT NOT NULL,
    starts INTEGER NOT NULL CHECK(starts >= 0),
    ends INTEGER NOT NULL CHECK(ends <= 1440 AND ends > starts),
    detail TEXT NOT NULL,
    attributed_room TEXT REFERENCES rooms(code),
    revision INTEGER NOT NULL DEFAULT 1,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE complaint_suspects (
    complaint TEXT NOT NULL REFERENCES complaints(code),
    room TEXT NOT NULL REFERENCES rooms(code),
    PRIMARY KEY(complaint, room)
);
CREATE INDEX complaint_suspect_rooms ON complaint_suspects(room);
CREATE TABLE complaint_evidence (
    complaint TEXT NOT NULL REFERENCES complaints(code),
    commitment TEXT NOT NULL REFERENCES commitments(reference),
    opening TEXT NOT NULL REFERENCES openings(code),
    room TEXT NOT NULL REFERENCES rooms(code),
    acknowledgement TEXT,
    PRIMARY KEY(complaint, commitment)
);
CREATE TABLE complaint_history (
    id INTEGER PRIMARY KEY,
    complaint TEXT NOT NULL REFERENCES complaints(code),
    event TEXT NOT NULL,
    detail TEXT NOT NULL,
    role TEXT NOT NULL,
    occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE availability_results ADD COLUMN complaint_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE availability_results ADD COLUMN rationale TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(rationale));
