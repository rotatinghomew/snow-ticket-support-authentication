"""本地身份支持服务：接续同一次办理的本人核验与权益取回。

合作方来件由 transcript.py 只读提供，本服务在本地整理出：

- 同一次办理内可接续的本人核验链（恢复请求、登记渠道确认、新设备持有证明）；
- 坐席视角的通话办理、转接与缺项；
- 买家视角的权益取回状态（已接回 / 等待售票端确认 / 应由同行人处理）；
- 主管可复核的“核验为何未被复用”说明；
- 联系归属冲突的转查指引（不透露另一账号的联系方式）。

购买、付款与退票仍由各售票方办理，本服务不改动交易。
"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from transcript import load

REQUIRED_FIELDS = ("observed", "source", "kind", "record_id", "relates_to", "payload")

# 各来源只允许提交本职来件：坐席通话来源不能替用户提交本人确认。
SOURCE_KINDS = {
    "voice": {"operator", "call", "handoff", "delegate-contact"},
    "contact": {"account-link", "intent", "channel-change", "confirmation", "possession"},
    "pine": {"account", "purchase", "entitlement", "receipt"},
    "fir": {"account", "purchase", "entitlement", "receipt"},
}

BUCKET_LABELS = {
    "restored": "已接回",
    "pending-seller": "等待售票端确认",
    "companion": "应由同行人处理",
    "awaiting-verification": "待本人完成核验",
    "with-holder": "凭据已在持有人处",
}

IDENTITY_NOTE = "坐席与知晓订单号的随行者都不是购票账户，本人身份以预登记渠道核验为准"


class CaseBook:
    """把合作方来件整理成一次办理可接续的案卷。"""

    def __init__(self, records=(), sources=None):
        self.sources = dict(sources or {})
        self.records = []
        self.by_id = {}
        for record in sorted(records, key=lambda row: row["observed"]):
            self.add(record)

    def add(self, record):
        """接入一条新来件，校验来源本职与关联编号。"""
        missing = [field for field in REQUIRED_FIELDS if field not in record]
        if missing:
            raise ValueError(f"来件缺少字段: {', '.join(missing)}")
        if not isinstance(record["observed"], int):
            raise ValueError("观测时刻应为整数")
        source = record["source"]
        if self.sources and source not in self.sources:
            raise ValueError(f"未登记该来源: {source}")
        allowed = SOURCE_KINDS.get(source)
        if allowed is not None and record["kind"] not in allowed:
            raise ValueError(f"来源 {source} 不能提交 {record['kind']} 类来件")
        if record["record_id"] in self.by_id:
            raise ValueError(f"来件编号重复: {record['record_id']}")
        unknown = [ref for ref in record["relates_to"] if ref not in self.by_id]
        if unknown:
            raise ValueError(f"来件关联了未知编号: {', '.join(unknown)}")
        self.records.append(record)
        self.by_id[record["record_id"]] = record
        self.records.sort(key=lambda row: row["observed"])
        return record

    def visible(self, through=None):
        return [row for row in self.records if through is None or row["observed"] <= through]

    def of_kind(self, kind, through=None):
        return [row for row in self.visible(through) if row["kind"] == kind]

    def record(self, record_id, kind=None):
        row = self.by_id.get(record_id)
        if row is None or (kind is not None and row["kind"] != kind):
            raise KeyError(record_id)
        return row

    # ---- 登记渠道 ----

    def channel_timeline(self, person, through=None):
        """本人登记渠道的生效区间，含起点、不含终点。"""
        spans = []
        for row in self.visible(through):
            payload = row["payload"]
            if row["kind"] == "account-link" and payload.get("person") == person:
                spans.append({"channel": payload["channel"], "generation": payload["generation"],
                              "from": row["observed"], "until": None, "record": row["record_id"]})
            elif row["kind"] == "channel-change" and payload.get("person") == person:
                for span in spans:
                    if span["channel"] == payload["old_channel"] and span["until"] is None:
                        span["until"] = payload["at"]
                spans.append({"channel": payload["new_channel"], "generation": payload["generation"],
                              "from": payload["at"], "until": None, "record": row["record_id"]})
        spans.sort(key=lambda span: span["from"])
        return spans

    # ---- 本人确认 ----

    def confirmation_status(self, record_id, through=None):
        """核对一份本人确认是否成立。已失效的确认不会被迟到的回执重新启用。"""
        row = self.record(record_id, "confirmation")
        payload = row["payload"]
        reasons = []
        intents = [self.by_id[ref] for ref in row["relates_to"] if self.by_id[ref]["kind"] == "intent"]
        if not intents:
            reasons.append("回执没有对应的办理请求")
            return {"confirmation": record_id, "valid": False, "reasons": reasons}
        intent = intents[0]
        person = intent["payload"]["person"]
        asked = (intent["payload"]["channel"], intent["payload"]["generation"])
        got = (payload["channel"], payload["generation"])
        if got != asked:
            reasons.append("回执的渠道代次与请求不符")
        spans = [span for span in self.channel_timeline(person, through)
                 if (span["channel"], span["generation"]) == got]
        if not spans:
            reasons.append("该渠道未登记在本人名下")
        for span in spans:
            if span["until"] is not None and span["until"] <= payload["confirmed_at"]:
                reasons.append(
                    f"渠道 {span['channel']} 第 {span['generation']} 代已于 {span['until']} 停用，"
                    "停用后送达旧渠道的确认不算重新取得本人同意，也不能被迟到的回执重新启用")
        return {"confirmation": record_id, "valid": not reasons, "reasons": reasons}

    def possession_for(self, person, device, through=None):
        """新设备需另行证明持有。"""
        proofs = [row for row in self.of_kind("possession", through)
                  if row["payload"].get("owner") == person and row["payload"].get("device") == device]
        if not proofs:
            return None
        return max(proofs, key=lambda row: row["payload"]["verified_at"])

    # ---- 恢复请求 ----

    @staticmethod
    def purpose_key(intent_row):
        payload = intent_row["payload"]
        return (payload["person"], payload["choice"], payload["new_device"])

    def usable_confirmations(self, intent_row, through=None):
        """已核定且仍适用于同一办理目的、同一渠道代次的确认可以接续。"""
        payload = intent_row["payload"]
        usable = []
        for conf in self.of_kind("confirmation", through):
            if (conf["payload"]["channel"], conf["payload"]["generation"]) != (
                    payload["channel"], payload["generation"]):
                continue
            if not self.confirmation_status(conf["record_id"], through)["valid"]:
                continue
            for ref in conf["relates_to"]:
                other = self.by_id[ref]
                if other["kind"] == "intent" and self.purpose_key(other) == self.purpose_key(intent_row):
                    usable.append({"record": conf["record_id"],
                                   "reused": ref != intent_row["record_id"],
                                   "via_intent": ref})
                    break
        return usable

    def intent_assessment(self, intent_row, through=None):
        payload = intent_row["payload"]
        confirmations = self.usable_confirmations(intent_row, through)
        possession = self.possession_for(payload["person"], payload["new_device"], through)
        missing = []
        if not confirmations:
            direct = [row for row in self.of_kind("confirmation", through)
                      if intent_row["record_id"] in row["relates_to"]]
            missing.append("尚未收到本人从登记渠道发来的确认" if not direct
                           else "已有确认不成立，需本人在现行登记渠道重新确认")
        if possession is None:
            missing.append("缺少新设备的持有证明")
        possession_note = None
        if possession is not None:
            possession_note = {"record": possession["record_id"],
                               "verified_at": possession["payload"]["verified_at"],
                               "reused": intent_row["record_id"] not in possession["relates_to"]}
        return {"confirmations": confirmations, "possession": possession_note, "missing": missing}

    def session_decisions(self, through=None):
        """同一办理目的只保留一个获准申请，其余并入，不另出等效凭据。"""
        groups = {}
        for row in self.of_kind("intent", through):
            groups.setdefault(self.purpose_key(row), []).append(row)
        decisions = {}
        for rows in groups.values():
            rows.sort(key=lambda row: (row["observed"], row["record_id"]))
            granted = None
            for row in rows:
                assessment = self.intent_assessment(row, through)
                if assessment["missing"]:
                    decisions[row["record_id"]] = {**assessment, "decision": "pending"}
                elif granted is None:
                    granted = row["record_id"]
                    decisions[row["record_id"]] = {**assessment, "decision": "approved"}
                else:
                    decisions[row["record_id"]] = {
                        **assessment, "decision": "merged", "approved_intent": granted,
                        "note": "同一办理目的已有获准申请，不另出等效凭据"}
        return decisions

    def intent_scope(self, intent_row):
        """买家应看到的办理范围：哪一项恢复、给哪个新设备、是否涉及同行人凭据。"""
        purchases = set()
        for ref in intent_row["relates_to"]:
            target = self.by_id[ref]
            if target["kind"] == "purchase":
                purchases.add(ref)
            elif target["kind"] in ("call", "entitlement"):
                purchases.update(r for r in target["relates_to"] if self.by_id[r]["kind"] == "purchase")
            elif target["kind"] == "account":
                purchases.update(row["record_id"] for row in self.of_kind("purchase")
                                 if ref in row["relates_to"])
        companions = sorted(
            row["record_id"] for row in self.of_kind("entitlement")
            if purchases & set(row["relates_to"]) and row["payload"].get("kind") == "companion")
        payload = intent_row["payload"]
        return {"choice": payload["choice"], "new_device": payload["new_device"],
                "purchases": sorted(purchases), "companion_entitlements": companions,
                "involves_companion": bool(companions)}

    def intent_overview(self, person=None, through=None):
        decisions = self.session_decisions(through)
        overview = []
        for row in self.of_kind("intent", through):
            if person is not None and row["payload"]["person"] != person:
                continue
            overview.append({"record": row["record_id"], **decisions[row["record_id"]],
                             "scope": self.intent_scope(row)})
        return overview

    # ---- 凭据状态 ----

    def receipt_state(self, entitlement_id, through=None):
        """售票端对一张凭据的最新确认；unknown 只表示来源尚不能确认。"""
        related = []
        frontier = {entitlement_id}
        for row in self.of_kind("receipt", through):
            if frontier & set(row["relates_to"]):
                related.append(row)
                frontier.add(row["record_id"])
        decisive = [row for row in related if row["payload"].get("state") != "unknown"]
        if decisive:
            latest = decisive[-1]
            return latest["payload"]["state"], latest
        if related:
            return "unknown", related[-1]
        return None, None

    def entitlement_status(self, entitlement_id, through=None):
        row = self.record(entitlement_id, "entitlement")
        payload = row["payload"]
        holder = payload.get("holder")
        state, receipt = self.receipt_state(entitlement_id, through)
        result = {"entitlement": entitlement_id, "kind": payload.get("kind"),
                  "holder": holder, "seller": payload.get("confirmed_source", row["source"])}
        if state == "received":
            actual = receipt["payload"].get("actual_holder", holder)
            if actual != holder:
                result.update(category="companion", recipient=actual,
                              note="凭据已确认由同行受领人领走，恢复买家登录不带回该凭据")
            else:
                result.update(category="with-holder", note="凭据已在登记持有人处")
        elif state == "unknown":
            result.update(category="pending-seller",
                          note="售票端尚未确认凭据去向，恢复期间不以同类凭据替换")
        elif state in ("not-received", None):
            result.update(category="restorable", note="权益仍由买家控制，可随本人核验接回")
        else:
            result.update(category="pending-seller", note=f"售票端回执状态待核: {state}")
        return result

    # ---- 买家视角 ----

    def buyer_view(self, person, through=None):
        links = [row for row in self.of_kind("account-link", through)
                 if row["payload"].get("person") == person]
        account_ids = [ref for link in links for ref in link["relates_to"]
                       if self.by_id[ref]["kind"] == "account"]
        purchases = [row for row in self.of_kind("purchase", through)
                     if any(ref in row["relates_to"] for ref in account_ids)]
        decisions = self.session_decisions(through)
        own = {intent_id: decision for intent_id, decision in decisions.items()
               if self.by_id[intent_id]["payload"]["person"] == person}
        approved = next((intent_id for intent_id, decision in own.items()
                         if decision["decision"] == "approved"), None)
        verified = approved is not None
        device = (self.by_id[approved]["payload"]["new_device"] if verified else None)

        entitlements = []
        joint_groups = []
        for purchase in purchases:
            members = [row for row in self.of_kind("entitlement", through)
                       if purchase["record_id"] in row["relates_to"]]
            joint_groups.append((purchase, members))
        for purchase, members in joint_groups:
            joint = set(purchase["payload"].get("joint_use", []))
            statuses = {row["record_id"]: self.entitlement_status(row["record_id"], through)
                        for row in members}
            restored_in_group = {
                eid for eid, st in statuses.items()
                if st["category"] in ("restorable", "with-holder") and verified}
            for row in members:
                status = statuses[row["record_id"]]
                item = {"entitlement": status["entitlement"], "kind": status["kind"],
                        "seller": status["seller"]}
                if status["category"] == "companion":
                    item.update(bucket="companion", note=status["note"],
                                recipient=status.get("recipient"))
                elif status["category"] == "pending-seller":
                    item.update(bucket="pending-seller", note=status["note"])
                elif not verified:
                    item.update(bucket="awaiting-verification",
                                note="本人核验尚未完成，暂不能接回")
                else:
                    item.update(bucket="restored", via_intent=approved, device=device,
                                note=f"已随获准办理 {approved} 接回新设备 {device}")
                if item["entitlement"] in joint and not joint <= restored_in_group:
                    item["note"] = item["note"] + "；联票项需同时使用，仍有项目未接回，暂不能凭局部状态入场"
                item["label"] = BUCKET_LABELS[item["bucket"]]
                entitlements.append(item)

        landing = {}
        for item in entitlements:
            if item["bucket"] == "restored":
                landing.setdefault(item["seller"], []).append(item["entitlement"])
        return {"person": person, "through": through, "verified": verified,
                "decisions": [{"intent": intent_id, **decision}
                              for intent_id, decision in own.items()],
                "entitlements": entitlements, "landing": landing}

    # ---- 坐席视角 ----

    def handoff_status(self, handoff):
        payload = handoff["payload"]
        reasons = []
        if not payload.get("authorized"):
            reasons.append("转接未获允许")
        operators = [self.by_id[ref] for ref in handoff["relates_to"]
                     if self.by_id[ref]["kind"] == "operator"]
        at = payload.get("at")
        for operator in operators:
            shift = operator["payload"]
            if not (shift["from"] <= at < shift["until"]):
                reasons.append(f"坐席 {shift['account']} 在 {at} 不在岗")
        if payload.get("next_agent") not in {op["payload"]["account"] for op in operators}:
            reasons.append("接替坐席不在本次通话登记的坐席中")
        return not reasons, reasons

    def handling_view(self, call_id, through=None):
        call = self.record(call_id, "call")
        purchases = [ref for ref in call["relates_to"] if self.by_id[ref]["kind"] == "purchase"]
        calls = [row for row in self.of_kind("call", through)
                 if any(ref in row["relates_to"] for ref in purchases)]
        call_ids = {row["record_id"] for row in calls}
        handoffs = [row for row in self.of_kind("handoff", through)
                    if call_ids & set(row["relates_to"])]
        call_notes = []
        for row in calls:
            payload = row["payload"]
            note = {"call": row["record_id"], "call_ref": payload.get("call_ref"),
                    "public_phone": payload.get("public_phone", False),
                    "agent": payload.get("agent"), "handoffs": []}
            if note["public_phone"]:
                note["note"] = "公共电话来电，通话本身不作为本人依据"
            call_notes.append(note)
        notes_by_id = {note["call"]: note for note in call_notes}
        for handoff in handoffs:
            target = next(ref for ref in handoff["relates_to"] if ref in call_ids)
            valid, reasons = self.handoff_status(handoff)
            notes_by_id[target]["handoffs"].append(
                {"record": handoff["record_id"], "valid": valid, "reasons": reasons,
                 "next_agent": handoff["payload"].get("next_agent")})
            if valid:
                notes_by_id[target]["agent"] = handoff["payload"]["next_agent"]
        delegates = [{"record": row["record_id"], "caller": row["payload"]["caller"],
                      "allowed_action": row["payload"]["allowed_action"],
                      "authorizing_person": row["payload"].get("authorizing_person"),
                      "note": "代理仅可在授权范围内说明办理意图，确认须买家本人从独立渠道完成"}
                     for row in self.of_kind("delegate-contact", through)
                     if call_ids & set(row["relates_to"])]
        entitlements = [row for row in self.of_kind("entitlement", through)
                        if any(ref in row["relates_to"] for ref in purchases)]
        accounts = {ref for purchase in purchases for ref in self.by_id[purchase]["relates_to"]
                    if self.by_id[ref]["kind"] == "account"}
        session_ids = call_ids | set(purchases) | accounts | {row["record_id"] for row in entitlements}
        decisions = self.session_decisions(through)
        intents = []
        for row in self.of_kind("intent", through):
            if session_ids & set(row["relates_to"]):
                intents.append({"record": row["record_id"], **decisions[row["record_id"]],
                                "scope": self.intent_scope(row)})
        missing = sorted({step for intent in intents for step in intent["missing"]})
        return {"call": call_id, "through": through, "identity_note": IDENTITY_NOTE,
                "calls": call_notes, "delegates": delegates, "intents": intents,
                "missing": missing}

    # ---- 主管复核与冲突转查 ----

    def explain_confirmation(self, record_id, through=None):
        """主管可复核：一份核验为何成立、为何未被复用。"""
        status = self.confirmation_status(record_id, through)
        used_by = []
        if status["valid"]:
            for row in self.of_kind("intent", through):
                usable = self.usable_confirmations(row, through)
                if any(entry["record"] == record_id for entry in usable):
                    used_by.append(row["record_id"])
        if not status["valid"]:
            message = "该确认未成立，不能被任何办理复用：" + "；".join(status["reasons"])
        elif used_by:
            message = "该确认成立，适用于办理目的与渠道代次相同的请求：" + "、".join(used_by)
        else:
            message = "该确认成立，但没有办理目的与渠道代次相同的请求复用它"
        return {**status, "used_by": used_by, "message": message}

    def conflicts(self, through=None):
        """联系归属资料冲突时告知可转哪一方核查，不透露另一账号的联系信息。"""
        by_sub = {}
        for row in self.of_kind("account", through):
            by_sub.setdefault(row["payload"].get("merchant_sub"), []).append(row)
        found = []
        for sub, accounts in sorted(by_sub.items()):
            principals = {row["payload"].get("principal") for row in accounts}
            channels = {row["payload"].get("registered_channel") for row in accounts}
            if len(accounts) > 1 and (len(principals) > 1 or len(channels) > 1):
                found.append({"merchant_sub": sub,
                              "parties": sorted(row["source"] for row in accounts),
                              "referral": "contact",
                              "note": "联系归属资料彼此冲突，转身份与预登记渠道方核查；"
                                      "不向坐席透露另一账号的联系信息"})
        return found


def handler(book):
    class Support(BaseHTTPRequestHandler):
        def reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            request = urlsplit(self.path)
            query = parse_qs(request.query)
            try:
                through = int(query["through"][0]) if "through" in query else None
            except ValueError:
                return self.reply(400, {"message": "观测截止时间应为整数"})
            try:
                if request.path == "/handling":
                    call = query.get("call", [None])[0]
                    if call is None:
                        return self.reply(400, {"message": "缺少 call 参数"})
                    return self.reply(200, book.handling_view(call, through))
                if request.path == "/buyer":
                    person = query.get("person", [None])[0]
                    if person is None:
                        return self.reply(400, {"message": "缺少 person 参数"})
                    return self.reply(200, book.buyer_view(person, through))
                if request.path == "/intents":
                    return self.reply(200, book.intent_overview(query.get("person", [None])[0], through))
                if request.path == "/explain":
                    confirmation = query.get("confirmation", [None])[0]
                    if confirmation is None:
                        return self.reply(400, {"message": "缺少 confirmation 参数"})
                    return self.reply(200, book.explain_confirmation(confirmation, through))
                if request.path == "/conflicts":
                    return self.reply(200, book.conflicts(through))
                return self.reply(404, {"message": "未找到服务入口"})
            except KeyError as error:
                return self.reply(404, {"message": f"未登记该编号: {error.args[0]}"})

        def do_POST(self):
            request = urlsplit(self.path)
            if request.path != "/observations":
                return self.reply(404, {"message": "未找到服务入口"})
            length = int(self.headers.get("Content-Length", 0))
            try:
                record = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self.reply(400, {"message": "来件应为 JSON 对象"})
            if not isinstance(record, dict):
                return self.reply(400, {"message": "来件应为 JSON 对象"})
            try:
                book.add(record)
            except ValueError as error:
                return self.reply(400, {"message": str(error)})
            return self.reply(201, {"stored": record["record_id"]})

    return Support


def serve(host, port, book=None):
    """启动本地身份支持服务。"""
    if book is None:
        sources, records = load()
        book = CaseBook(records, sources)
    return ThreadingHTTPServer((host, port), handler(book))


def main():
    parser = argparse.ArgumentParser(description="本地身份支持服务")
    parser.add_argument("--port", default=8092, type=int, help="本机监听端口")
    args = parser.parse_args()
    with serve("127.0.0.1", args.port) as server:
        print(f"本地身份支持端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
