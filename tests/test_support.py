"""核对本地身份支持服务的办理规则。"""
import json
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from support import CaseBook, serve
from transcript import load


def casebook():
    sources, records = load()
    return CaseBook(records, sources)


class ConfirmationRules(unittest.TestCase):
    def setUp(self):
        self.book = casebook()

    def test_stale_channel_confirmation_invalid(self):
        status = self.book.confirmation_status("confirm-stale")
        self.assertFalse(status["valid"])
        self.assertTrue(any("停用" in reason for reason in status["reasons"]))

    def test_current_channel_confirmation_valid(self):
        self.assertTrue(self.book.confirmation_status("confirm-current")["valid"])

    def test_late_receipt_cannot_revive_stale_confirmation(self):
        self.book.add({"observed": 40, "source": "contact", "kind": "confirmation",
                       "record_id": "confirm-late", "relates_to": ["intent-web"],
                       "payload": {"channel": "care-31", "generation": 1, "confirmed_at": 40}})
        self.assertFalse(self.book.confirmation_status("confirm-late")["valid"])
        self.assertEqual(self.book.session_decisions()["intent-web"]["decision"], "pending")

    def test_decisions(self):
        decisions = self.book.session_decisions()
        self.assertEqual(decisions["intent-web"]["decision"], "pending")
        self.assertTrue(any("重新确认" in step for step in decisions["intent-web"]["missing"]))
        self.assertEqual(decisions["intent-renew"]["decision"], "approved")
        merged = decisions["overlap-web"]
        self.assertEqual(merged["decision"], "merged")
        self.assertEqual(merged["approved_intent"], "intent-renew")
        self.assertTrue(any(entry["reused"] for entry in merged["confirmations"]))

    def test_explain(self):
        note = self.book.explain_confirmation("confirm-stale")
        self.assertFalse(note["valid"])
        self.assertIn("停用", note["message"])
        self.assertIn("复用", note["message"])
        reused = self.book.explain_confirmation("confirm-current")
        self.assertTrue(reused["valid"])
        self.assertIn("intent-renew", reused["used_by"])
        self.assertIn("overlap-web", reused["used_by"])

    def test_scope_shows_device_and_companion(self):
        overview = {item["record"]: item for item in self.book.intent_overview("fan-77")}
        scope = overview["intent-renew"]["scope"]
        self.assertEqual(scope["new_device"], "handset-2")
        self.assertTrue(scope["involves_companion"])
        self.assertEqual(scope["companion_entitlements"], ["p-guest"])


class BuyerView(unittest.TestCase):
    def setUp(self):
        self.book = casebook()

    def test_final_state(self):
        view = self.book.buyer_view("fan-77")
        buckets = {item["entitlement"]: item["bucket"] for item in view["entitlements"]}
        self.assertEqual(buckets["p-main"], "restored")
        self.assertEqual(buckets["f-main"], "restored")
        self.assertEqual(buckets["p-guest"], "companion")
        companion = next(item for item in view["entitlements"] if item["entitlement"] == "p-guest")
        self.assertEqual(companion["recipient"], "guest-c")
        self.assertEqual(view["landing"], {"pine": ["p-main"], "fir": ["f-main"]})
        approved = [item["intent"] for item in view["decisions"] if item["decision"] == "approved"]
        self.assertEqual(approved, ["intent-renew"])

    def test_pending_joint_use(self):
        view = self.book.buyer_view("fan-77", through=27)
        items = {item["entitlement"]: item for item in view["entitlements"]}
        self.assertEqual(items["f-main"]["bucket"], "pending-seller")
        self.assertEqual(items["p-guest"]["bucket"], "pending-seller")
        self.assertIn("不以同类凭据替换", items["f-main"]["note"])
        self.assertEqual(items["p-main"]["bucket"], "restored")
        self.assertIn("暂不能凭局部状态入场", items["p-main"]["note"])

    def test_awaiting_verification_before_confirmation(self):
        view = self.book.buyer_view("fan-77", through=19)
        self.assertFalse(view["verified"])
        buckets = {item["entitlement"]: item["bucket"] for item in view["entitlements"]}
        self.assertEqual(buckets["p-main"], "awaiting-verification")


class HandlingView(unittest.TestCase):
    def setUp(self):
        self.book = casebook()

    def test_handoff_and_missing(self):
        view = self.book.handling_view("support-61")
        calls = {note["call"]: note for note in view["calls"]}
        self.assertEqual(calls["support-61"]["agent"], "agent-b")
        self.assertTrue(calls["support-61"]["handoffs"][0]["valid"])
        self.assertEqual(calls["support-66"]["agent"], "agent-a")
        self.assertIn("公共电话", calls["support-61"]["note"])
        intents = {item["record"]: item for item in view["intents"]}
        self.assertEqual(intents["intent-web"]["decision"], "pending")
        self.assertTrue(intents["intent-web"]["missing"])
        self.assertEqual(intents["overlap-web"]["decision"], "merged")

    def test_delegate_scope(self):
        view = self.book.handling_view("support-61")
        self.assertEqual(len(view["delegates"]), 1)
        delegate = view["delegates"][0]
        self.assertEqual(delegate["allowed_action"], "discuss")
        self.assertIn("本人", delegate["note"])
        self.assertIn("购票账户", view["identity_note"])


class Conflicts(unittest.TestCase):
    def test_referral_without_leaking_channels(self):
        found = casebook().conflicts()
        self.assertEqual(len(found), 1)
        entry = found[0]
        self.assertEqual(entry["merchant_sub"], "77")
        self.assertEqual(entry["referral"], "contact")
        text = json.dumps(entry, ensure_ascii=False)
        self.assertNotIn("care-31", text)
        self.assertNotIn("care-42", text)


class Feed(unittest.TestCase):
    def test_server(self):
        book = casebook()
        with serve("127.0.0.1", 0, book) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                root = f"http://127.0.0.1:{server.server_address[1]}"
                with urlopen(f"{root}/buyer?person=fan-77", timeout=2) as response:
                    view = json.load(response)
                self.assertTrue(view["verified"])
                with urlopen(f"{root}/explain?confirmation=confirm-stale", timeout=2) as response:
                    self.assertIn("停用", json.load(response)["message"])
                with urlopen(f"{root}/handling?call=support-61", timeout=2) as response:
                    self.assertIn("intents", json.load(response))

                receipt = {"observed": 40, "source": "pine", "kind": "receipt",
                           "record_id": "p-main-check", "relates_to": ["p-main"],
                           "payload": {"enrollment_ref": "r-p-99", "state": "unknown"}}
                request = Request(f"{root}/observations", data=json.dumps(receipt).encode("utf-8"),
                                  headers={"Content-Type": "application/json"}, method="POST")
                with urlopen(request, timeout=2) as response:
                    self.assertEqual(response.status, 201)
                with urlopen(f"{root}/buyer?person=fan-77", timeout=2) as response:
                    items = {item["entitlement"]: item for item in json.load(response)["entitlements"]}
                self.assertEqual(items["p-main"]["bucket"], "pending-seller")
                self.assertIn("暂不能凭局部状态入场", items["f-main"]["note"])

                def post(body):
                    request = Request(f"{root}/observations", data=json.dumps(body).encode("utf-8"),
                                      headers={"Content-Type": "application/json"}, method="POST")
                    return urlopen(request, timeout=2)

                with self.assertRaises(HTTPError) as failure:
                    post({"observed": 41, "source": "voice", "kind": "confirmation",
                          "record_id": "agent-confirm", "relates_to": ["intent-web"],
                          "payload": {"channel": "care-33", "generation": 2, "confirmed_at": 41}})
                self.assertEqual(failure.exception.code, 400)
                failure.exception.close()
                with self.assertRaises(HTTPError) as failure:
                    post({"observed": 42, "source": "pine", "kind": "receipt",
                          "record_id": "ghost", "relates_to": ["no-such-record"], "payload": {}})
                self.assertEqual(failure.exception.code, 400)
                failure.exception.close()
                with self.assertRaises(HTTPError) as failure:
                    urlopen(f"{root}/buyer", timeout=2)
                self.assertEqual(failure.exception.code, 400)
                failure.exception.close()
                with self.assertRaises(HTTPError) as failure:
                    urlopen(f"{root}/nope", timeout=2)
                self.assertEqual(failure.exception.code, 404)
                failure.exception.close()
            finally:
                server.shutdown()
                worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
