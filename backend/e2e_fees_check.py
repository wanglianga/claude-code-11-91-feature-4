#!/usr/bin/env python3
"""占位费题面场景的真实 HTTP 端到端回放（模拟支付网关，不接真实扣款）。

前置：已执行 `python -m app.seed`，后端在 BASE（默认 http://127.0.0.1:8000）运行。
用法：python e2e_fees_check.py

两种收款路线（CAPTURE_NOW 确认即扣 / AUTHORIZE 先授权）在同一收费规则 v1 下，
对 P1/P2/P3 等场景必须收敛到相同最终应收额。脚本逐项断言并打印核对结论。
"""

import os
import sys

import httpx

BASE = os.getenv("BASE", "http://127.0.0.1:8000")
FRIDAY = "2026-11-27"
SITE, V4, GUN_B = 1, 4, 2

passed = failed = 0


def check(desc, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✅ {desc} {detail}")
    else:
        failed += 1
        print(f"  ❌ {desc} {detail}")


def iso(hm: str) -> str:
    return f"{FRIDAY}T{hm}:00"


def shift(hm: str, minutes: int) -> str:
    from datetime import datetime, timedelta
    t = datetime.fromisoformat(iso(hm)) + timedelta(minutes=minutes)
    return t.strftime("%H:%M")


class Api:
    def __init__(self):
        self.c = httpx.Client(base_url=BASE, timeout=30)
        self.n = 0

    def _key(self, tag):
        self.n += 1
        return f"e2efee-{tag}-{self.n:04d}"

    def control(self, auto=True, fail_next=""):
        r = self.c.put("/api/payments/control",
                       json={"auto_deliver": auto, "fail_next": fail_next})
        r.raise_for_status()
        return r.json()

    def confirm(self, start, minutes, payment_mode, preferred=GUN_B):
        r = self.c.post("/api/reservations", json={
            "vehicle_id": V4, "site_id": SITE, "start_at": iso(start),
            "duration_minutes": minutes, "min_power_kw": 90,
            "mode": "CONNECTOR", "preferred_connector_id": preferred,
            "payment_mode": payment_mode, "idempotency_key": self._key("confirm"),
        })
        r.raise_for_status()
        return r.json()

    def transition(self, rid, action, occurred_hm):
        r = self.c.post(f"/api/reservations/{rid}/{action}", json={
            "idempotency_key": self._key(action), "occurred_at": iso(occurred_hm),
        })
        return r

    def fault(self, start_hm, end_hm, reason):
        r = self.c.post("/api/operations/maintenance", json={
            "connector_id": GUN_B, "kind": "OUTAGE",
            "start_at": iso(start_hm), "planned_end_at": iso(end_hm),
            "reason": reason, "idempotency_key": self._key("fault"),
        })
        r.raise_for_status()
        return r.json()

    def summary(self, rid):
        return self.c.get(f"/api/payments/reservations/{rid}/fee-summary").json()

    def wallet(self):
        return next(w for w in self.c.get("/api/payments/wallets").json()
                    if w["vehicle_id"] == V4)

    def attempts(self, rid):
        return self.c.get(f"/api/payments/attempts",
                          params={"reservation_id": rid}).json()

    def receipts(self, rid):
        return self.c.get(f"/api/payments/receipts",
                          params={"reservation_id": rid}).json()

    def inject(self, **kw):
        return self.c.post("/api/payments/receipts", json=kw).json()

    def reviews_open(self):
        return self.c.get("/api/payments/reviews", params={"status": "OPEN"}).json()

    def resolve(self, review_id, action):
        return self.c.post(f"/api/payments/reviews/{review_id}/resolve", json={
            "action": action, "resolution_note": "e2e 人工处理",
            "idempotency_key": self._key("resolve"),
        })


def main():
    api = Api()
    assert api.c.get("/health").json()["status"] == "ok"
    print("== 0. 健康检查通过，规则 v1：5 元 / 提前 30 分钟取消免收 / 超 10 分钟未到场爽约 / 故障改期免罚 ==")

    # ---------------- P1：晚取消（不足 30 分钟）保留 5 元，双路线一致 ----------------
    # 全部预约排入相邻且互不重叠的半小时槽位（18:00 起），故障窗口收口在本槽位内，
    # 避免跨场景的容量/维护窗口串扰。
    print("\n== P1：开始前 20 分钟取消（晚取消），两种收款方式都应保留 5 元 ==")
    p1 = {}
    for mode, start in (("CAPTURE_NOW", "18:00"), ("AUTHORIZE", "19:00")):
        api.control()
        book = api.confirm(start, 30, mode)
        check(f"P1[{mode}] 确认冻结规则版本", book["fee_rule_version"] == "v1")
        cancel_hm = shift(start, -20)
        r = api.transition(book["id"], "cancel", cancel_hm)
        check(f"P1[{mode}] 晚取消结论 LATE_CANCEL_FEE_DUE",
              r.json()["fee_decision"] == "LATE_CANCEL_FEE_DUE",
              f"实际 {r.json()['fee_decision']}")
        s = api.summary(book["id"])
        p1[mode] = s["net_due"]
        check(f"P1[{mode}] 最终应收 5 元", s["net_due"] == 5.0,
              f"净额={s['net_due']} 捕获={s['captured_total']} 退款={s['refunded_total']} 冻结={s['held_total']}")
    check("P1 两种收款方式最终应收一致", p1["CAPTURE_NOW"] == p1["AUTHORIZE"] == 5.0,
          f"{p1}")

    # ---------------- 对照：提前 30 分钟以上取消 -> 免收，净额 0 ----------------
    print("\n== 对照：开始前 50 分钟取消，免收；确认即扣路线退款，授权路线撤销 ==")
    early = {}
    for mode, start in (("CAPTURE_NOW", "18:30"), ("AUTHORIZE", "19:30")):
        api.control()
        book = api.confirm(start, 30, mode)
        r = api.transition(book["id"], "cancel", shift(start, -50))
        check(f"免收[{mode}] 结论 WAIVED_FREE_CANCEL",
              r.json()["fee_decision"] == "WAIVED_FREE_CANCEL")
        s = api.summary(book["id"])
        early[mode] = s["net_due"]
        check(f"免收[{mode}] 净额为 0", s["net_due"] == 0.0,
              f"退款={s['refunded_total']} 冻结={s['held_total']}")
    check("免收场景双路线净额一致为 0", early["CAPTURE_NOW"] == early["AUTHORIZE"] == 0.0)

    # ---------------- P2：爽约候选后发现故障，迟到故障阻止未结算处罚 ----------------
    print("\n== P2：开始后 10 分钟未到场先出爽约候选，随后发现开始后 5 分钟枪口已故障 -> 免罚 ==")
    p2 = {}
    for mode, start in (("CAPTURE_NOW", "20:00"), ("AUTHORIZE", "20:30")):
        api.control()
        book = api.confirm(start, 30, mode)
        ns = api.transition(book["id"], "no-show", shift(start, 10))
        check(f"P2[{mode}] 爽约候选成立",
              ns.json()["fee_decision"] == "NO_SHOW_FEE_DUE")
        # 迟到的故障回执，窗口收口在本预约槽位 [start, start+30) 内
        api.fault(shift(start, 5), shift(start, 30), "枪口突发故障，回执晚到")
        got = api.c.get(f"/api/reservations/{book['id']}").json()
        check(f"P2[{mode}] 迟到故障改判 WAIVED_FAULT",
              got["fee_decision"] == "WAIVED_FAULT",
              f"实际 {got['fee_decision']}")
        s = api.summary(book["id"])
        p2[mode] = s["net_due"]
        check(f"P2[{mode}] 故障免罚后净额为 0", s["net_due"] == 0.0,
              f"捕获={s['captured_total']} 退款={s['refunded_total']} 冻结={s['held_total']}")
    check("P2 两种收款方式最终应收一致为 0", p2["CAPTURE_NOW"] == p2["AUTHORIZE"] == 0.0)

    # ---------------- P2b：故障先于爽约录入，判爽约时直接免罚 ----------------
    print("\n== P2b：故障先录入，宽限期后判爽约也直接免罚 ==")
    api.control()
    book = api.confirm("21:00", 30, "CAPTURE_NOW")
    api.fault("21:05", "21:30", "故障先于爽约录入")
    got = api.c.get(f"/api/reservations/{book['id']}").json()
    check("故障先到时预约即 WAIVED_FAULT", got["fee_decision"] == "WAIVED_FAULT")
    check("故障先到净额为 0", api.summary(book["id"])["net_due"] == 0.0)

    # ---------------- P3：同一扣款回执重复到达，幂等不重复扣 ----------------
    print("\n== P3：手动网关下同一扣款成功回执重发，只能扣一次 ==")
    api.control(auto=False)
    book = api.confirm("21:30", 30, "CAPTURE_NOW")
    rid = book["id"]
    charge = next(a for a in api.attempts(rid) if a["entry_type"] == "DIRECT_CHARGE")
    check("P3 扣款指令初始为待回执", charge["status"] == "PENDING")
    receipt = {
        "event_id": "EVT-E2E-P3-0001", "event_type": "CHARGE_SUCCESS",
        "gateway_reference": charge["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    }
    first = api.inject(**receipt)
    balance_after_first = api.wallet()["balance"]
    check("P3 首次回执正常处理", first["duplicate"] is False)
    second = api.inject(**receipt)  # 同 event_id 重发
    check("P3 重复回执被标记 duplicate", second["duplicate"] is True)
    check("P3 重复回执未再次扣款", api.wallet()["balance"] == balance_after_first,
          f"余额 {api.wallet()['balance']}")
    dup_count = sum(1 for e in api.receipts(rid) if e["duplicate"])
    check("P3 回执台账记录 1 条重复", dup_count == 1)

    # ---------------- 乱序：免收先成立，成功扣款回执晚到，自动退款纠偏 ----------------
    print("\n== 乱序：免收结论先行，扣款成功回执晚到后自动补退款，净额收敛 0 ==")
    api.control(auto=False)
    book = api.confirm("22:00", 30, "CAPTURE_NOW")
    rid = book["id"]
    api.transition(rid, "cancel", shift("22:00", -50))  # 提前 50 分钟
    charge = next(a for a in api.attempts(rid) if a["entry_type"] == "DIRECT_CHARGE")
    api.inject(event_id="EVT-E2E-OOO-1", event_type="CHARGE_SUCCESS",
               gateway_reference=charge["gateway_reference"],
               reservation_id=rid, amount=5.0)
    refund = next(a for a in api.attempts(rid) if a["entry_type"] == "REFUND")
    api.inject(event_id="EVT-E2E-OOO-2", event_type="REFUND_SUCCESS",
               gateway_reference=refund["gateway_reference"],
               reservation_id=rid, amount=5.0)
    check("乱序后净额收敛为 0", api.summary(rid)["net_due"] == 0.0,
          str(api.summary(rid)))

    # ---------------- 退款失败 -> 人工复核 -> 重试成功 ----------------
    print("\n== 退款失败进入人工队列，网关恢复后重试闭环 ==")
    api.control(fail_next="REFUND")
    book = api.confirm("22:30", 30, "CAPTURE_NOW")
    rid = book["id"]
    api.transition(rid, "cancel", shift("22:30", -50))  # 提前 50 分钟 -> 应退款，但该笔退款失败
    open_reviews = [r for r in api.reviews_open() if r["reservation_id"] == rid]
    check("退款失败生成 OPEN 人工复核", len(open_reviews) == 1
          and open_reviews[0]["kind"] == "REFUND_FAILED")
    api.control(auto=True)
    res = api.resolve(open_reviews[0]["id"], "RETRY")
    check("重试后复核单闭环", res.status_code == 200
          and res.json()["status"] == "RESOLVED")
    check("重试退款后净额为 0", api.summary(rid)["net_due"] == 0.0)

    # ---------------- 规则版本：发布 v2 不影响历史订单 ----------------
    print("\n== 规则版本化：发布 v2 后，历史订单仍引用 v1 原收费依据 ==")
    api.control()
    old = api.confirm("23:00", 30, "CAPTURE_NOW")
    v2 = api.c.post("/api/payments/rules", json={
        "hold_amount": 8.0, "free_cancel_minutes": 60,
        "no_show_grace_minutes": 15, "note": "e2e 新版规则",
        "idempotency_key": api._key("rule"),
    })
    check("发布规则 v2", v2.status_code == 200 and v2.json()["version"] == "v2")
    old_got = api.c.get(f"/api/reservations/{old['id']}").json()
    check("历史订单仍引用 v1 且金额快照 5 元",
          old_got["fee_rule_version"] == "v1"
          and '"hold_amount": 5.0' in old_got["fee_rule_snapshot"])
    new = api.confirm("23:30", 30, "CAPTURE_NOW")  # 相邻不重叠槽位
    check("新订单引用 v2", new["fee_rule_version"] == "v2"
          and "8.0" in new["fee_rule_snapshot"])

    print(f"\n==== 占位费 E2E 结果：通过 {passed} 项，失败 {failed} 项 ====")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
