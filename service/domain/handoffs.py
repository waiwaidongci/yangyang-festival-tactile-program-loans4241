"""Turn one live recommendation into a reviewed handoff, booking its claim atomically."""
import json

from ..codec import encode
from ..errors import ServiceError
from . import feeds, planning


UNAVAILABLE_REASONS = {
    "window_started": "service_window_started",
    "feed_changed": "source_publication_changed",
    "no_longer_recommended": "no_replica_set_still_fits",
    "evidence_changed": "recorded_evidence_moved",
    "capacity_taken": "resource_already_booked",
}


STATES = {"review": {"approve": "approved", "reject": "declined", "cancel": "cancelled"},
          "approved": {"complete": "completed", "cancel": "cancelled"},
          "declined": {}, "cancelled": {}, "completed": {}}


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_handoffs (
            id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES business_plans(plan_id), option_id TEXT NOT NULL,
            opened_by TEXT NOT NULL, touched_at INTEGER NOT NULL, state TEXT NOT NULL, sequence INTEGER NOT NULL,
            UNIQUE(plan_id, option_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_transitions (
            handoff TEXT NOT NULL REFERENCES work_handoffs(id), sequence INTEGER NOT NULL, action TEXT NOT NULL,
            actor TEXT NOT NULL, at INTEGER NOT NULL, note TEXT NOT NULL, to_state TEXT NOT NULL,
            PRIMARY KEY(handoff, sequence)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS work_claims (
            handoff TEXT NOT NULL REFERENCES work_handoffs(id), subject TEXT NOT NULL, start_at INTEGER NOT NULL,
            end_at INTEGER NOT NULL, PRIMARY KEY(handoff, subject, start_at), CHECK(start_at < end_at)
        )
    """)


def occupied(db, start, end, except_id=None):
    return [dict(row) for row in db.execute("""
        SELECT c.subject, c.start_at, c.end_at FROM work_claims c JOIN work_handoffs h ON c.handoff=h.id
        WHERE h.state IN ('approved', 'completed') AND c.start_at<? AND c.end_at>?
          AND (? IS NULL OR h.id<>?) ORDER BY c.subject, c.start_at, c.end_at
    """, (end, start, except_id, except_id))]


def get(db, identity):
    row = db.execute("SELECT * FROM work_handoffs WHERE id=?", (identity,)).fetchone()
    if not row:
        raise ServiceError(404, "handoff_unknown", "No handoff with this identifier")
    return row


def present(db, row):
    plan = planning.get(db, row["plan_id"])
    return dict(row) | {"version": plan["version"], "feed": plan["feed"],
                        "option": planning.selected(plan, row["option_id"])}


def open_review(db, data):
    feeds.fields(data, ("handoff", "plan_id", "option_id", "actor", "at"))
    identity = feeds.token(data["handoff"], "handoff")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    plan = planning.get(db, feeds.token(data["plan_id"], "plan_id"))
    option = planning.selected(plan, data["option_id"])
    if not plan["known_at"] <= at <= plan["start_at"]:
        raise ValueError("Open review between planning and the start of the service window")
    before = db.execute("SELECT * FROM work_handoffs WHERE id=?", (identity,)).fetchone()
    if before:
        initial = db.execute("SELECT * FROM work_transitions WHERE handoff=? AND sequence=1", (identity,)).fetchone()
        if (before["plan_id"], before["option_id"], before["opened_by"], initial["at"]) != (
                plan["plan_id"], option["id"], actor, at):
            raise ServiceError(409, "handoff_conflict", "Handoff identifier already names a different review")
        return present(db, before)
    db.execute("INSERT INTO work_handoffs VALUES (?, ?, ?, ?, ?, 'review', 1)",
               (identity, plan["plan_id"], option["id"], actor, at))
    db.execute("INSERT INTO work_transitions VALUES (?, 1, 'open', ?, ?, '', 'review')", (identity, actor, at))
    return present(db, get(db, identity))


def transition(db, data, rules):
    feeds.fields(data, ("handoff", "expected_sequence", "action", "actor", "at", "note"))
    identity = feeds.token(data["handoff"], "handoff")
    actor = feeds.token(data["actor"], "actor")
    action = feeds.token(data["action"], "action")
    sequence = feeds.number(data["expected_sequence"], "expected_sequence", 1, 2**62)
    at = feeds.timestamp(data["at"], "at")
    note = feeds.text(data["note"], "note", 200)
    current = get(db, identity)
    if current["sequence"] != sequence:
        prior = db.execute("SELECT * FROM work_transitions WHERE handoff=? AND sequence=?", (identity, sequence + 1)).fetchone()
        if prior and (prior["actor"], prior["action"], prior["at"], prior["note"]) == (actor, action, at, note):
            return present(db, current)
        raise ServiceError(409, "handoff_moved", "Review the most recent handoff transition")
    following = STATES[current["state"]].get(action)
    if not following:
        raise ServiceError(409, "transition_denied", "Action is unavailable from the current handoff state")
    if at < current["touched_at"]:
        raise ServiceError(409, "clock_conflict", "Handoff action predates the current handoff state")
    plan = planning.get(db, current["plan_id"])
    if action == "approve":
        if actor == current["opened_by"]:
            raise ServiceError(422, "second_review_required", "Approval must be performed by another operator")
        booked = occupied(db, plan["start_at"], plan["end_at"], identity)
        validity, confirmed = planning.recheck(db, plan, current["option_id"], at, rules, booked)
        if validity != "current":
            raise ServiceError(409, validity, "This recommendation needs to be refreshed before approval")
        db.executemany("INSERT INTO work_claims VALUES (?, ?, ?, ?)", [(identity, claim["subject"], claim["start_at"],
                      claim["end_at"]) for claim in confirmed["claims"]])
    if action == "complete" and at < plan["start_at"]:
        raise ServiceError(409, "completion_early", "Completion cannot predate the service window")
    db.execute("UPDATE work_handoffs SET state=?, sequence=?, touched_at=? WHERE id=?", (following, sequence + 1, at, identity))
    db.execute("INSERT INTO work_transitions VALUES (?, ?, ?, ?, ?, ?, ?)",
               (identity, sequence + 1, action, actor, at, note, following))
    return present(db, get(db, identity))


def detail(db, data):
    feeds.fields(data, ("handoff",))
    identity = feeds.token(data["handoff"], "handoff")
    current = get(db, identity)
    history = db.execute("SELECT sequence, action, actor, at, note, to_state FROM work_transitions WHERE handoff=? ORDER BY sequence",
                         (identity,))
    return present(db, current) | {"history": [dict(row) for row in history]}


def inbox(db, data):
    feeds.fields(data, (), ("state", "limit"))
    state = data.get("state", "review")
    if not isinstance(state, str) or state not in STATES:
        raise ValueError("Unknown handoff state")
    limit = feeds.number(data.get("limit", 20), "limit", 1, 100)
    items = db.execute("""
        SELECT h.id, h.plan_id, h.option_id, h.opened_by, h.sequence, p.start_at, p.end_at, p.version
        FROM work_handoffs h JOIN business_plans p USING(plan_id) WHERE h.state=?
        ORDER BY p.start_at, h.touched_at, h.id LIMIT ?
    """, (state, limit))
    return {"state": state, "handoffs": [dict(item) for item in items]}


def conflicts(db, data):
    feeds.fields(data, ("start_at", "end_at"), ("subject",))
    start, end = feeds.interval(data)
    claimed = occupied(db, start, end)
    if "subject" in data:
        target = feeds.token(data["subject"], "subject")
        claimed = [item for item in claimed if item["subject"] == target]
    return {"start_at": start, "end_at": end, "claims": claimed}


def _adjudication_token(value, name):
    if not isinstance(value, list) or not 2 <= len(value) <= 4:
        raise ValueError(f"{name} must list 2–4 handoffs")
    return [feeds.token(item, name[:-1]) for item in value]


def _live_options(db, plan, rules, booked, at):
    """Recompute the still-valid sets for one plan, using facts visible at opening time."""
    query = json.loads(plan["request"])
    active, options, _omissions = planning.evaluate(
        db, rules, query, at, plan["start_at"], plan["end_at"], booked)
    return options


def adjudicate(db, data, rules):
    """Resolve duplicate placements across pending handoffs in one decision.

    The handoffs are judged together rather than in arrival order: a replica that
    only fits the wide station keeps that station and the lighter replica yields
    to another feasible slot. A handoff with no surviving set is declined with a
    reason; the surviving station keeps its booking.
    """
    feeds.fields(data, ("handoffs", "actor", "at", "note"))
    identities = _adjudication_token(data["handoffs"], "handoffs")
    if len(set(identities)) != len(identities):
        raise ValueError("Adjudication cannot name the same handoff twice")
    actor = feeds.token(data["actor"], "actor")
    at = feeds.timestamp(data["at"], "at")
    note = feeds.text(data["note"], "note", 200)
    reviews = [get(db, identity) for identity in identities]
    for review in reviews:
        if review["state"] != "review":
            raise ServiceError(409, "handoff_decided",
                               "Only handoffs still in review can be adjudicated together")
        if review["opened_by"] == actor:
            raise ServiceError(422, "second_review_required",
                               "Adjudication must be performed by another operator")
        if at < review["touched_at"]:
            raise ServiceError(409, "clock_conflict",
                               "Adjudication predates the opening of one handoff")
    plans = {review["plan_id"]: planning.get(db, review["plan_id"]) for review in reviews}
    window = {(plan["start_at"], plan["end_at"]) for plan in plans.values()}
    if len(window) != 1:
        raise ValueError("Adjudication only covers handoffs sharing one service window")
    start_at, end_at = next(iter(window))
    if at > start_at:
        raise ServiceError(409, "window_started",
                           "Adjudication must complete before the service window starts")
    booked = occupied(db, start_at, end_at)
    records = {}
    for review in reviews:
        plan = plans[review["plan_id"]]
        validity, _recorded = planning.recheck(
            db, plan, review["option_id"], review["touched_at"], rules, booked)
        # Every handoff is judged against the facts visible at its own opening time,
        # so a record that is still current also keeps its other live sets and can
        # yield the shared replica to a station with no alternative.
        options = _live_options(db, plan, rules, booked, review["touched_at"])
        reason = None if validity == "current" else UNAVAILABLE_REASONS.get(validity, validity)
        records[review["id"]] = {"review": review, "plan": plan, "validity": validity,
                                 "options": options, "had_live_set": bool(options),
                                 "reason": reason, "chosen": None}

    # Handoffs whose recorded set no longer stands are parked first so the remaining
    # stations arbitrate over the live resource pool.
    pending = [item for item in records.values() if item["options"]]
    granted_subjects = set()

    def subjects(option):
        return {entry["subject"] for entry in option["claims"]}

    def free_option(entry):
        for option in sorted(entry["options"], key=lambda candidate: (len(candidate["claims"]),
                                                                      candidate["id"])):
            if not (subjects(option) & granted_subjects):
                return option
        return None

    while pending:
        # The station with the fewest live alternatives cannot yield; it secures its
        # set first, which makes a wide-only (heavy) replica keep the wide station.
        entry = min(pending, key=lambda item: (len(item["options"]), item["review"]["touched_at"],
                                               item["review"]["id"]))
        option = free_option(entry)
        pending.remove(entry)
        if option is None:
            # This station has no set left after the earlier grants; leave it declined
            # but keep arbitrating the stations that still have a free alternative.
            continue
        entry["chosen"] = option
        granted_subjects |= subjects(option)
        for other in pending:
            other["options"] = [candidate for candidate in other["options"]
                                if not (subjects(candidate) & granted_subjects)]

    results = []
    approved, declined = 0, 0
    for identity in identities:
        entry = records[identity]
        review, plan = entry["review"], entry["plan"]
        chosen = entry["chosen"]
        recorded_id = review["option_id"]
        if chosen is None:
            if entry["validity"] != "current":
                code = entry["reason"]
            elif entry["had_live_set"]:
                code = "station_set_lost_to_shared_resource"
            else:
                code = "no_replica_set_still_fits"
            detail = {"handoff": identity, "outcome": "declined", "reason": code,
                      "validity": entry["validity"], "recorded_option_id": recorded_id,
                      "station_assignment": planning.selected(plan, recorded_id)["evidence"]
                      .get("station_assignment", {})}
            declined += 1
            following = "declined"
        else:
            following = "approved"
            detail = {"handoff": identity, "outcome": "approved", "validity": entry["validity"],
                      "recorded_option_id": recorded_id, "option_id": chosen["id"],
                      "yielded_recorded_set": chosen["id"] != recorded_id,
                      "station_assignment": chosen["evidence"]["station_assignment"],
                      "claims": chosen["claims"]}
            approved += 1
        sequence = review["sequence"] + 1
        db.execute("UPDATE work_handoffs SET state=?, sequence=?, touched_at=? WHERE id=?",
                   (following, sequence, at, identity))
        db.execute("INSERT INTO work_transitions VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (identity, sequence, "adjudicate", actor, at, note, following))
        if following == "approved":
            db.executemany("INSERT INTO work_claims VALUES (?, ?, ?, ?)",
                           [(identity, item["subject"], item["start_at"], item["end_at"])
                            for item in chosen["claims"]])
        results.append(detail)

    return {"window": {"start_at": start_at, "end_at": end_at}, "decided_at": at,
            "approved": approved, "declined": declined, "results": results}
