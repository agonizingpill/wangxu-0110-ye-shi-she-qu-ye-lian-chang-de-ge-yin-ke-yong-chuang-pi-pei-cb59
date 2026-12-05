"""Rank valid room windows and hedge the night-complaint attributions.

Search keeps the original result quota. A complaint whose incident overlaps the
searched window is one *attribution case*. While a case is unidentified it
implicates all circled suspect rooms; once identified it implicates only the
blamed room. A window is *involved* for a case when it overlaps the incident and
sits in an implicated room. The selector tries to leave at least one chosen
window uninvolved under every case. If that is impossible it still returns the
candidates and the rationale names the cases under which all of them are
involved. The rationale also states what rank score was traded for those
uninvolved windows.
"""
from dataclasses import dataclass
import itertools
import json
import math

from runtime.errors import BusinessError
from domain import complaints, contracts, input_fields as parse, rooms


@dataclass(frozen=True)
class Need:
    day: str
    starts: int
    ends: int
    group_size: int
    minimum_duration: int
    district: str
    limit: int

    @classmethod
    def read(cls, body):
        starts, ends = parse.minute_interval(body["starts"], body["ends"])
        minimum = parse.whole(body["minimum_duration"], "requested duration", 15, 360)
        if minimum > ends - starts:
            raise BusinessError("Requested duration exceeds the requested window")
        return cls(
            parse.day(body["day"]),
            starts,
            ends,
            parse.whole(body["group_size"], "ensemble size", 1, 40),
            minimum,
            parse.words(body["district"], "requested district", maximum=35),
            parse.whole(body.get("limit", 5), "result limit", 1, 15),
        )


def suitable(slot, need):
    if slot["status"] != "open" or not slot["enabled"]:
        return False
    if slot["capacity"] < need.group_size:
        return False
    start = max(slot["starts"], need.starts)
    end = min(slot["ends"], need.ends)
    if end > rooms.NIGHT_START and not slot["night_allowed"]:
        return False
    return end - start >= need.minimum_duration


def occupied(conn, opening):
    return bool(conn.execute(
        "SELECT 1 FROM commitments WHERE opening=? AND state IN ('held','confirmed')",
        (opening,),
    ).fetchone())


def score(slot, assessment, need):
    overlap = min(slot["ends"], need.ends) - max(slot["starts"], need.starts)
    margin = min(assessment["loss"] / 12.0, 4.0)
    timing = min((overlap - need.minimum_duration) / 45.0, 1.5)
    location = 1.75 if slot["district"].casefold() == need.district.casefold() else 0.0
    recent = 1.0 / (1 + assessment["age_days"] / 7.0)
    conversion = -.35 if assessment["layout"] == "converted" else 0.0
    return round(margin + timing + location + recent + conversion, 5)


def reserve_review(conn, slot, contract, reason):
    conn.execute(
        "INSERT INTO acoustic_review_queue(opening,epoch,reason) VALUES(?,?,?) ON CONFLICT DO NOTHING",
        (slot["code"], contract["epoch"], reason),
    )


def _relevant(decisions, need):
    """Complaints of the day whose incident can bear on the requested window."""
    return [
        record for record in decisions["records"]
        if record["starts"] < need.ends and record["ends"] > need.starts
    ]


def _branches(records):
    """One attribution branch per possible blamed room.

    An identified complaint has a single branch: its attributed room. An
    unidentified complaint still circles several suspects, so each suspect is
    its own possible attribution branch. A branch is *covered* when some
    recommended window is not in that possibly-blamed room.
    """
    pairs = []
    for record in records:
        if record["attributed_room"] is not None:
            pairs.append((record["complaint"], record["attributed_room"], record))
        else:
            for room in record["suspects"]:
                pairs.append((record["complaint"], room, record))
    return pairs


def _covering(ranked, limit, blamed):
    """Best-scoring selection of the requested size that covers every branch.

    Returns (selection, achievable, base). `base` is the plain score ranking cut
    to the quota. The selection equals `base` when every branch is already
    covered or when no quota-sized selection can cover all of them. Otherwise it
    is the highest-scoring quota-size selection whose chosen windows together
    leave at least one uninvolved window under every attribution branch.
    """
    def hit(branch, slot):
        return slot["room"] == branch[1]

    def covers(selection):
        return all(any(not hit(branch, slot) for _, slot in selection)
                   for branch in blamed)

    base = list(ranked[:limit])
    if not blamed or covers(base):
        return base, True, base
    if len(ranked) <= limit:
        choice = list(ranked)
        return choice, covers(choice), base
    candidates = ranked
    if math.comb(len(candidates), limit) <= 40000:
        best, best_score = None, None
        for selection in itertools.combinations(candidates, limit):
            if not covers(selection):
                continue
            total = round(sum(pair[0]["score"] for pair in selection), 5)
            # Keep the first (rank-order) selection when totals tie.
            if best is None or total > best_score:
                best, best_score = list(selection), total
        if best is not None:
            return best, True, base
        return base, False, base
    # Larger pools: start from the base and repair uncovered branches greedily.
    selection = list(base)

    def other_branches_keep_cover(removed_index, replacement):
        trial = selection[:removed_index] + selection[removed_index + 1:] + [replacement]
        for other in blamed:
            if other == branch:
                continue
            was = any(not hit(other, slot) for _, slot in selection)
            now = any(not hit(other, slot) for _, slot in trial)
            if was and not now:
                return False
        return True

    for _ in range(len(blamed) + 1):
        uncovered = [branch for branch in blamed
                     if not any(not hit(branch, slot) for _, slot in selection)]
        if not uncovered:
            break
        branch = uncovered[0]
        pool = [pair for pair in ranked
                if not hit(branch, pair[1]) and pair not in selection]
        removable = [
            index for index in range(len(selection))
            if hit(branch, selection[index][1])
            and any(other_branches_keep_cover(index, pair) for pair in pool)
        ]
        if not pool or not removable:
            return base, False, base
        index = min(removable, key=lambda i: selection[i][0]["score"])
        replacement = next(pair for pair in pool if other_branches_keep_cover(index, pair))
        selection = selection[:index] + selection[index + 1:] + [replacement]
    if not covers(selection):
        return base, False, base
    return selection, True, base


def search(conn, body, _role):
    need = Need.read(body)
    contract = contracts.active(conn)
    # Read the decision epoch and every complaint row in one transaction, so
    # the recommendation and the rationale it returns share one decision version.
    decisions = complaints.decisions(conn, need.day)
    candidates, fallback = [], []
    for slot in rooms.openings_for(conn, need.day, need.starts, need.ends):
        if not suitable(slot, need) or occupied(conn, slot["code"]):
            continue
        assess = contracts.assessment(conn, contract, slot["room"], need.day)
        item = {"opening": slot["code"], "room": slot["room"], "name": slot["name"],
                "district": slot["district"], "starts": slot["starts"], "ends": slot["ends"]}
        if assess["state"] == "review":
            reserve_review(conn, slot, contract, assess["reason"])
            fallback.append({**item, "state": "review_required", "reason": assess["reason"]})
        elif assess["state"] == "eligible":
            candidates.append(({**item, "state": "bookable", "score": score(slot, assess, need),
                                "reading": assess["reading"], "layout": assess["layout"]}, slot))
    relevant = _relevant(decisions, need)
    ranked = sorted(candidates, key=lambda pair: (-pair[0]["score"], pair[0]["opening"]))
    blamed = {(case, room): record for case, room, record in _branches(relevant)}
    chosen, achievable, base = _covering(ranked, need.limit, blamed)
    version = decisions["version"]
    rationale = _rationale(need, version, ranked, base, chosen, blamed, achievable)
    result = conn.execute(
        "INSERT INTO availability_results(day,group_size,district,lower_minute,upper_minute,"
        "minimum_duration,contract,epoch,complaint_version,rationale) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (need.day, need.group_size, need.district, need.starts, need.ends, need.minimum_duration,
         contract["name"], contract["epoch"], version, json.dumps(rationale, sort_keys=True)),
    ).lastrowid
    conn.executemany(
        "INSERT INTO availability_choices VALUES(?,?,?,?,?,?)",
        [(result, item["opening"], item["score"], slot["revision"], slot["room_revision"],
          item["reading"]) for item, slot in chosen],
    )
    return {
        "result": result,
        "contract": contract["name"],
        "epoch": contract["epoch"],
        "complaint_version": version,
        "choices": [item for item, _ in chosen],
        "degraded": fallback,
        "rationale": rationale,
        "fully_involved_branches": rationale["fully_involved_branches"],
    }


def _rationale(need, version, ranked, base, chosen, blamed, achievable):
    """Explain how the original recommendation score traded against clean rooms.

    `base` is the plain score selection; `chosen` may swap a window out for a
    clean one. The rationale states the score before and after, what was
    dropped and added, the clean rooms that remain, and — when the quota cannot
    avoid a blamed room — which attribution branches stay fully involved.
    """
    def hit(branch, slot):
        # A blamed or still-suspected room counts for the whole evening: the
        # complaint is about that room, not just the incident minutes.
        return slot["room"] == branch[1]

    def entry(item, slot):
        return {"opening": item["opening"], "room": slot["room"], "score": item["score"]}

    before = {item["opening"] for item, _ in base}
    after = {item["opening"] for item, _ in chosen}
    branches, fully_involved = [], []
    for branch in blamed:
        record = blamed[branch]
        free = [entry(item, slot) for item, slot in chosen if not hit(branch, slot)]
        involved_windows = [entry(item, slot) for item, slot in chosen if hit(branch, slot)]
        note = {
            "complaint": branch[0],
            "complaint_revision": record["revision"],
            "state": record["state"],
            "attribution": branch[1],
            "incident": {"starts": record["starts"], "ends": record["ends"]},
            "kept_free": bool(free),
            "free": free,
            "involved": involved_windows,
            "free_room_count": len({item["room"] for item in free}),
        }
        branches.append(note)
        if chosen and not free:
            fully_involved.append({
                "complaint": branch[0],
                "state": record["state"],
                "attribution": branch[1],
                "reason": "every chosen window uses this blamed room",
            })
    clean = [entry(item, slot) for item, slot in chosen
             if not any(hit(branch, slot) for branch in blamed)]
    score_before = round(sum(item["score"] for item, _ in base), 5)
    score_after = round(sum(item["score"] for item, _ in chosen), 5)
    return {
        "rule": (
            "Keep the requested quota. Rank the windows with the original score, "
            "then prefer the highest-scoring selection that still leaves at least "
            "one chosen window outside every possible blamed room. If no such "
            "selection exists, fall back to the plain score order and report the "
            "blame branches under which every chosen window uses the blamed room."
        ),
        "decision_version": version,
        "requested_limit": need.limit,
        "chosen_count": len(chosen),
        "ranked_pool": [entry(item, slot) for item, slot in ranked],
        "plain_score_selection": [entry(item, slot) for item, slot in base],
        "chosen": [entry(item, slot) for item, slot in chosen],
        "score_before": score_before,
        "score_after": score_after,
        "score_exchanged": round(score_before - score_after, 5),
        "dropped_for_clean_rooms": [
            entry(item, slot) for item, slot in base if item["opening"] not in after],
        "added_for_clean_rooms": [
            entry(item, slot) for item, slot in chosen if item["opening"] not in before],
        "uninvolved_in_chosen": clean,
        "uninvolved_room_count": len({item["room"] for item in clean}),
        "branches": branches,
        "fully_involved_branches": fully_involved,
        "clean_selection_possible": achievable,
    }


def recorded(conn, result):
    row = conn.execute("SELECT * FROM availability_results WHERE id=?", (result,)).fetchone()
    return parse.require_row(row, "Search result")


def choice(conn, result, opening):
    row = conn.execute(
        "SELECT * FROM availability_choices WHERE result=? AND opening=?",
        (result, opening),
    ).fetchone()
    if row is None:
        raise BusinessError("Opening was not present in the bookable result")
    return row


def read_result(conn, body, _role):
    key = parse.whole(body["result"], "search result", 1, 10**9)
    result = recorded(conn, key)
    contract = contracts.active(conn)
    rows = conn.execute(
        "SELECT opening,score,reading FROM availability_choices WHERE result=? ORDER BY score DESC,opening",
        (key,),
    ).fetchall()
    rationale = json.loads(result["rationale"]) if result["rationale"] else {}
    # A receipt is stale when the acoustic policy or the complaint decision
    # version it was ranked against has moved on.
    return {"result": {**dict(result), "rationale": rationale}, "recorded_choices": rows,
            "complaint_version": result["complaint_version"],
            "requires_refresh": contract["epoch"] != result["epoch"]
            or complaints.epoch(conn) != result["complaint_version"]}


def background(conn):
    row = conn.execute(
        "SELECT opening,epoch FROM acoustic_review_queue WHERE processed=0 ORDER BY epoch,opening LIMIT 1"
    ).fetchone()
    if row:
        conn.execute(
            "UPDATE acoustic_review_queue SET processed=1 WHERE opening=? AND epoch=?",
            (row["opening"], row["epoch"]),
        )
