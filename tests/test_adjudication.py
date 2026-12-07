"""Joint adjudication of handoffs that recorded the same shared replica."""
from service.domain import handoffs
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench


T0 = 1796680000
ENTRY_LATE = 1796680300          # second team enters at 11:30, before the window starts
DECIDE_AT = 1796680400
WINDOW = (1796680600, 1796708800)
WIDE = [{"station": "textures", "touch_type": "fiber", "surface_cm": 150}]
NARROW = [{"station": "cabinet", "touch_type": "fiber", "surface_cm": 60}]


class AdjudicationTests(Workbench):
    def setUp(self):
        super().setUp()
        self.start()
        # start() already records event 1 for relief-panel. The catalog then offers
        # woven-grid (light fiber piece, fits narrow+wide) and wide-buckle (heavy
        # fiber piece, only fits the wide surface).

    def make_plan(self, plan_id, stations, known_at=T0):
        return self.app.dispatch("recommend-tactile-cargo", {
            "plan_id": plan_id, "known_at": known_at, "start_at": WINDOW[0], "end_at": WINDOW[1],
            "stations": stations, "destination": "estuary", "truck_cm": 65,
            "load_kg": 40, "install_seconds": 600, "open_at": 1796681800})[0]

    def record_fact(self, subject, expected_event, at, lendable=True, condition=4):
        return self.app.dispatch("record-replica-condition", {
            "fact_id": f"fact-{subject}-{at}", "subject": subject,
            "recorded_at": at, "effective_at": at,
            "state": {"lendable": lendable, "condition": condition},
            "expected_event": expected_event})[0]

    def open_pair(self, wide_at=T0 + 8, narrow_at=ENTRY_LATE):
        wide = self.make_plan("wide-plan", WIDE)
        narrow = self.make_plan("narrow-plan", NARROW)
        self.assertEqual([option["id"] for option in wide["options"]], ["wide-buckle", "woven-grid"])
        self.assertEqual([option["id"] for option in narrow["options"]], ["woven-grid"])
        # Both site arrangements recorded the same light piece: the duplicate placeholder.
        self.app.dispatch("open-tactile-loan", {"plan_id": "wide-plan", "option_id": "woven-grid",
                          "handoff": "wide-review", "actor": "op-lin", "at": wide_at})
        self.app.dispatch("open-tactile-loan", {"plan_id": "narrow-plan", "option_id": "woven-grid",
                          "handoff": "narrow-review", "actor": "op-lin", "at": narrow_at})
        return wide, narrow

    def adjudicate(self, at=DECIDE_AT):
        return self.app.dispatch("adjudicate-tactile-loans", {
            "handoffs": ["wide-review", "narrow-review"],
            "actor": "op-mira", "at": at, "note": "联合裁决两份安排"})[0]

    def result(self, outcome, handoff):
        return next(item for item in outcome["results"] if item["handoff"] == handoff)

    def test_light_piece_yields_wide_station_when_both_sets_are_available(self):
        self.open_pair()
        outcome = self.adjudicate()
        self.assertEqual((outcome["approved"], outcome["declined"]), (2, 0))
        wide, narrow = self.result(outcome, "wide-review"), self.result(outcome, "narrow-review")
        self.assertEqual(wide["station_assignment"], {"textures": "wide-buckle"})
        self.assertTrue(wide["yielded_recorded_set"])
        self.assertEqual(narrow["station_assignment"], {"cabinet": "woven-grid"})
        self.assertFalse(narrow["yielded_recorded_set"])
        with self.app.storage.connection() as db:
            subjects = [claim["subject"] for claim in handoffs.occupied(db, *WINDOW)]
        self.assertEqual(sorted(subjects),
                         ["box-wide-buckle", "box-woven-grid", "wide-buckle", "woven-grid"])

    def test_sequential_approval_lets_the_first_handoff_hoard_the_shared_piece(self):
        self.open_pair()
        self.app.dispatch("review-tactile-loan", {"handoff": "wide-review", "expected_sequence": 1,
                          "action": "approve", "actor": "op-mira", "at": DECIDE_AT, "note": "x"})
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("review-tactile-loan", {"handoff": "narrow-review", "expected_sequence": 1,
                              "action": "approve", "actor": "op-mira", "at": DECIDE_AT + 1, "note": "x"})
        self.assertEqual(failure.exception.code, "capacity_taken")

    def test_only_one_piece_remains_wide_station_survives_and_narrow_explains_the_gap(self):
        self.open_pair()
        # Late record lands after the 11:00 wide review opened but before the 11:30 one.
        self.record_fact("woven-grid", 0, T0 + 200, lendable=False, condition=2)
        outcome = self.adjudicate()
        self.assertEqual((outcome["approved"], outcome["declined"]), (1, 1))
        wide = self.result(outcome, "wide-review")
        narrow = self.result(outcome, "narrow-review")
        self.assertEqual(wide["outcome"], "approved")
        self.assertEqual(wide["station_assignment"], {"textures": "wide-buckle"})
        self.assertEqual(narrow["outcome"], "declined")
        self.assertEqual(narrow["reason"], "no_replica_set_still_fits")
        self.assertEqual(narrow["station_assignment"], {"cabinet": "woven-grid"})

    def test_already_opened_review_keeps_its_own_as_of_window(self):
        # Open the wide review before the late hold exists; the narrow one opens after it.
        self.open_pair()
        self.record_fact("woven-grid", 0, ENTRY_LATE - 1, lendable=False, condition=2)
        outcome = self.adjudicate()
        wide = self.result(outcome, "wide-review")
        # The wide review still sees its pre-hold live sets and can take the heavy piece.
        self.assertEqual(wide["validity"], "current")
        self.assertEqual(wide["outcome"], "approved")
        with self.app.storage.connection() as db:
            narrow = handoffs.get(db, "narrow-review")
            self.assertEqual(narrow["state"], "declined")

    def test_retry_after_a_decision_adds_no_new_transition(self):
        self.open_pair()
        first = self.adjudicate()
        with self.assertRaises(ServiceError) as failure:
            self.adjudicate()
        self.assertEqual(failure.exception.code, "handoff_decided")
        with self.app.storage.connection() as db:
            for identity in ("wide-review", "narrow-review"):
                actions = [row["action"] for row in db.execute(
                    "SELECT action FROM work_transitions WHERE handoff=? ORDER BY sequence", (identity,))]
                self.assertEqual(actions, ["open", "adjudicate"])
        self.assertEqual(len([a for a in self.app.recent_actions(10)
                              if a["action"] == "adjudicate-tactile-loans"]), 1)
        self.assertEqual(first["approved"], 2)

    def test_adjudication_requires_a_distinct_reviewer_and_pending_state(self):
        self.open_pair()
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("adjudicate-tactile-loans", {
                "handoffs": ["wide-review", "narrow-review"],
                "actor": "op-lin", "at": DECIDE_AT, "note": "self review"})
        self.assertEqual(failure.exception.code, "second_review_required")
        self.app.dispatch("review-tactile-loan", {"handoff": "wide-review", "expected_sequence": 1,
                          "action": "reject", "actor": "op-mira", "at": DECIDE_AT, "note": "x"})
        with self.assertRaises(ServiceError) as failure:
            self.adjudicate()
        self.assertEqual(failure.exception.code, "handoff_decided")

    def test_a_blocked_station_does_not_drag_down_a_still_grantable_one(self):
        # Three reviews: the wide one yields to the heavy piece; the narrow one keeps
        # the light piece. A third station loses every set to those grants but must not
        # stop the other two from being approved in the same decision.
        self.open_pair()
        third = self.make_plan("third-plan", NARROW)
        self.assertEqual([option["id"] for option in third["options"]], ["woven-grid"])
        self.app.dispatch("open-tactile-loan", {"plan_id": "third-plan", "option_id": "woven-grid",
                          "handoff": "third-review", "actor": "op-lin", "at": ENTRY_LATE + 1})
        outcome = self.app.dispatch("adjudicate-tactile-loans", {
            "handoffs": ["wide-review", "narrow-review", "third-review"],
            "actor": "op-mira", "at": DECIDE_AT, "note": "三份一起裁决"})[0]
        self.assertEqual((outcome["approved"], outcome["declined"]), (2, 1))
        by_id = {item["handoff"]: item for item in outcome["results"]}
        self.assertEqual(by_id["third-review"]["outcome"], "declined")
        self.assertEqual(by_id["third-review"]["reason"], "station_set_lost_to_shared_resource")
        self.assertEqual(by_id["wide-review"]["outcome"], "approved")
        self.assertEqual(by_id["narrow-review"]["outcome"], "approved")

    def test_adjudication_rejects_mixed_windows_duplicates_and_late_clocks(self):
        self.open_pair()
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("adjudicate-tactile-loans", {
                "handoffs": ["wide-review", "wide-review"],
                "actor": "op-mira", "at": DECIDE_AT, "note": "dup"})
        self.assertEqual(failure.exception.status, 422)
        with self.assertRaises(ServiceError) as failure:
            self.app.dispatch("adjudicate-tactile-loans", {
                "handoffs": ["wide-review", "narrow-review"],
                "actor": "op-mira", "at": WINDOW[0] + 1, "note": "late"})
        self.assertEqual(failure.exception.code, "window_started")
