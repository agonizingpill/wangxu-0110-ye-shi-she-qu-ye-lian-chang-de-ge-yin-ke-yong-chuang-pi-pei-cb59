from concurrent.futures import ThreadPoolExecutor

from runtime import dispatch
from runtime.errors import BusinessError
from tests.helpers import RehearsalCase


class ComplaintTests(RehearsalCase):
    """Complaints, one-room attribution, late corrections and risk-aware search."""

    def prepare(self):
        """Hold and confirm SOUTH and EAST so a complaint can cite both orders."""
        for reference, opening, acknowledgement in (
            ("HOLD-S", "WIN-SOUTH", "ACK-S"), ("HOLD-E", "WIN-EAST", "ACK-E"),
        ):
            ranked = self.search()
            self.call("hold", {"reference": reference, "opening": opening,
                               "result": ranked["result"], "group_name": "Night group"})
            self.call("confirm", {"reference": reference,
                                  "acknowledgement": acknowledgement}, "admin")
            self.call("release", {"reference": reference, "notice": "Session ended"}, "admin")

    def complaint(self, code="NC-1", **fields):
        body = {"code": code, "day": "2026-12-18", "starts": 1150, "ends": 1200,
                "detail": "Amplified bass after curfew"}
        return self.call("register-complaint", {**body, **fields})

    def test_interval_and_confirmations_shortlist_suspects(self):
        self.prepare()
        found = self.complaint(confirmations=["ACK-S", "ACK-E"])
        self.assertEqual(found["suspects"], ["ROOM-EAST", "ROOM-SOUTH"])
        self.assertIsNone(found["attributed_room"])
        self.assertEqual(found["state"], "unidentified")
        self.assertEqual(len(found["evidence"]), 2)
        # A single confirmation circles exactly one room.
        single = self.complaint("NC-2", starts=1160, ends=1210, confirmations=["ACK-E"])
        self.assertEqual((single["suspects"], single["attributed_room"]),
                         (["ROOM-EAST"], None))
        # A window outside every confirmed order has no suspect yet, but the
        # complaint is still registered and may gain evidence through a correction.
        empty = self.complaint("NC-3", starts=900, ends=960, confirmations=["ACK-S"])
        self.assertEqual((empty["suspects"], empty["state"]), ([], "unidentified"))
        # A confirmation reference from outside the incident does not count.
        numbered = self.complaint("NC-4", starts=1250, ends=1265, confirmations=["ACK-S"])
        self.assertEqual(numbered["suspects"], ["ROOM-SOUTH"])

    def test_a_bare_reference_cannot_stand_in_for_a_confirmation(self):
        self.prepare()
        with self.assertRaisesRegex(BusinessError, "confirmed order"):
            self.complaint("NC-1", confirmations=["HOLD-NOT-CONFIRMED"])

    def test_only_one_room_is_attributed_and_it_must_be_a_suspect(self):
        self.prepare()
        self.complaint(confirmations=["ACK-S", "ACK-E"])
        with self.assertRaisesRegex(BusinessError, "not a suspect"):
            self.call("attribute-complaint", {"code": "NC-1", "room": "ROOM-OLD",
                                             "revision": 1})
        attributed = self.call("attribute-complaint",
                               {"code": "NC-1", "room": "ROOM-SOUTH", "revision": 1})
        self.assertEqual((attributed["attributed_room"], attributed["revision"]),
                         ("ROOM-SOUTH", 2))
        self.assertEqual(attributed["state"], "identified")
        with self.assertRaisesRegex(BusinessError, "already been attributed"):
            self.call("attribute-complaint", {"code": "NC-1", "room": "ROOM-EAST",
                                             "revision": 2})
        with self.assertRaisesRegex(BusinessError, "revision has changed"):
            self.call("attribute-complaint", {"code": "NC-1", "room": "ROOM-EAST",
                                             "revision": 1})

    def test_a_late_correction_redefines_the_incident(self):
        self.prepare()
        narrowed = self.complaint("NC-1", confirmations=["ACK-S"])
        self.assertEqual(narrowed["suspects"], ["ROOM-SOUTH"])
        # The late correction widens the incident and cites the EAST order too.
        corrected = self.call("correct-complaint",
                              {"code": "NC-1", "revision": 1, "ends": 1265,
                               "confirmations": ["ACK-E"]})
        self.assertEqual(corrected["suspects"], ["ROOM-EAST", "ROOM-SOUTH"])
        self.assertEqual(corrected["revision"], 2)
        named = self.call("correct-complaint",
                          {"code": "NC-1", "revision": 2, "room": "ROOM-EAST"})
        self.assertEqual(named["attributed_room"], "ROOM-EAST")
        stale = self.call("complaints", {"day": "2026-12-18"})["complaints"]
        self.assertEqual((stale[0]["state"], stale[0]["revision"]), ("identified", 3))

    def test_attribution_is_reported_in_the_recommendation_rationale(self):
        self.prepare()
        self.complaint(confirmations=["ACK-S", "ACK-E"])
        plain = self.search(limit=2)
        # South and East together keep one window out of each suspect room, so
        # the rationale can name every possible blame branch as covered.
        self.assertEqual([entry["opening"] for entry in plain["choices"]],
                         ["WIN-SOUTH", "WIN-EAST"])
        self.assertEqual(plain["fully_involved_branches"], [])
        self.assertEqual([branch["attribution"] for branch in plain["rationale"]["branches"]],
                         ["ROOM-EAST", "ROOM-SOUTH"])
        attributed = self.call("attribute-complaint",
                               {"code": "NC-1", "room": "ROOM-SOUTH", "revision": 1})
        self.assertEqual(attributed["state"], "identified")

    def test_recommendation_keeps_a_window_out_of_each_blame_branch(self):
        self.prepare()
        self.complaint(confirmations=["ACK-S"])  # only SOUTH is implicated
        result = self.search(limit=2)
        self.assertIn("WIN-EAST", [entry["opening"] for entry in result["choices"]])
        self.assertEqual(result["fully_involved_branches"], [])

    def test_quota_is_never_expanded_to_escape_blame(self):
        self.prepare()
        self.complaint(confirmations=["ACK-S", "ACK-E"])
        result = self.search(limit=1)
        self.assertEqual(len(result["choices"]), 1)
        self.assertEqual(result["rationale"]["chosen_count"], 1)
        self.assertEqual(result["rationale"]["requested_limit"], 1)
        self.assertEqual(len(result["fully_involved_branches"]), 1)

    def test_receipt_turns_stale_after_a_complaint_decision(self):
        ranked = self.search()
        before = self.call("search-receipt", {"result": ranked["result"]}, "viewer")
        self.assertFalse(before["requires_refresh"])
        self.prepare()
        self.complaint(confirmations=["ACK-S", "ACK-E"])
        after = self.call("search-receipt", {"result": ranked["result"]}, "viewer")
        self.assertTrue(after["requires_refresh"])
        self.assertEqual(after["result"]["rationale"]["decision_version"], 0)
        self.assertEqual(self.call("complaints")["complaints"][0]["state"], "unidentified")

    def test_concurrent_correction_and_search_share_one_decision_version(self):
        self.prepare()
        self.complaint(confirmations=["ACK-S", "ACK-E"])

        def correction():
            try:
                return self.call("correct-complaint",
                                 {"code": "NC-1", "revision": 1, "room": "ROOM-EAST"})
            except BusinessError as error:
                return str(error)

        def recommendation():
            result = self.search()
            return (result["complaint_version"],
                    result["rationale"]["decision_version"])

        with ThreadPoolExecutor(max_workers=2) as executor:
            changed = executor.submit(correction)
            ranked = executor.submit(recommendation)
            correction_outcome, search_outcome = changed.result(), ranked.result()
        # The recommendation and its rationale always agree on one decision
        # version, whether the correction committed just before or just after.
        self.assertEqual(search_outcome[0], search_outcome[1])
        self.assertIn(search_outcome[0], (1, 2))
        if isinstance(correction_outcome, str):
            self.assertIn("revision has changed", correction_outcome)
        else:
            self.assertEqual(correction_outcome["attributed_room"], "ROOM-EAST")

    def test_complaint_commands_are_listed_and_role_checked(self):
        from domain import commands
        for name in ("register-complaint", "attribute-complaint", "correct-complaint",
                     "complaints", "complaint"):
            self.assertIn(name, commands.OPERATIONS)
        with self.assertRaisesRegex(BusinessError, "Role cannot"):
            dispatch.invoke("register-complaint",
                            {"code": "NC-X", "day": "2026-12-18", "starts": 1150, "ends": 1200,
                             "detail": "test complaint"}, "viewer", self.db)
