"""占位费（与充电电量无关）端到端场景测试。

题面三个预约在两种收款路线（CAPTURE_NOW 确认即扣 / AUTHORIZE 先授权）下回放：
- P1：17:20 创建、18:00 开始、17:40 取消（距开始仅 20 分钟，不足 30 分钟 -> 晚取消保留 5 元）；
- P2：18:00 开始、18:10 仍未签到先出爽约候选，随后发现枪口 18:05 已故障 -> 故障免罚；
- P3：同一扣款回执重复到达 -> 幂等，不重复扣退。
另覆盖：提前取消免收退款、退款失败人工处理、规则版本冻结、流水只追加、双路线净额一致。
"""

import pytest

from tests.conftest import dt

SITE = 1
V1, V2, V3, V4 = 1, 2, 3, 4
GUN_A, GUN_B, GUN_C, GUN_D = 1, 2, 3, 4

FRIDAY = "2026-11-27"


def _iso(hm: str) -> str:
    return f"{FRIDAY}T{hm}:00"


def _reset_gateway(client, auto=True, fail_next=""):
    r = client.put("/api/payments/control",
                   json={"auto_deliver": auto, "fail_next": fail_next})
    assert r.status_code == 200
    return r.json()


def _confirm(client, start, minutes, payment_mode, *, vehicle=V4, power=90,
             mode="CONNECTOR", preferred=GUN_B, key=None):
    body = {
        "vehicle_id": vehicle, "site_id": SITE,
        "start_at": dt(start), "duration_minutes": minutes,
        "min_power_kw": power, "mode": mode,
        "payment_mode": payment_mode,
        "idempotency_key": key or f"k-fee-{start}-{payment_mode}-{mode}",
    }
    if preferred is not None:
        body["preferred_connector_id"] = preferred
    r = client.post("/api/reservations", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _transition(client, rid, action, key, occurred_at=None):
    body = {"idempotency_key": key}
    if occurred_at:
        body["occurred_at"] = _iso(occurred_at)
    return client.post(f"/api/reservations/{rid}/{action}", json=body)


def _summary(client, rid):
    return client.get(f"/api/payments/reservations/{rid}/fee-summary").json()


def _ledger_types(client, rid):
    return [(e["entry_type"], e["status"]) for e in
            client.get(f"/api/payments/ledger?reservation_id={rid}").json()]


def _wallet(client, vehicle=V4):
    ws = [w for w in client.get("/api/payments/wallets").json()
          if w["vehicle_id"] == vehicle]
    return ws[0]


# ---------- P1：17:40 取消（距 18:00 仅 20 分钟，晚取消，保留 5 元） ----------

@pytest.mark.parametrize("payment_mode", ["CAPTURE_NOW", "AUTHORIZE"])
def test_p1_late_cancel_keeps_fee_both_routes(client, payment_mode):
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, payment_mode, key=f"p1-{payment_mode}")
    rid = book["id"]
    assert book["fee_rule_version"] == "v1"
    assert book["payment_mode"] == payment_mode

    if payment_mode == "CAPTURE_NOW":
        # 确认即实扣 5 元
        assert _wallet(client)["balance"] == 95.0
    else:
        # 只冻结 5 元，余额不动
        w = _wallet(client)
        assert w["balance"] == 100.0 and w["held_amount"] == 5.0

    # 17:40 取消：距开始 20 分钟 < 30 分钟，不满足免收
    r = _transition(client, rid, "cancel", f"p1-cancel-{payment_mode}", "17:40")
    assert r.status_code == 200
    assert r.json()["fee_decision"] == "LATE_CANCEL_FEE_DUE"

    s = _summary(client, rid)
    assert s["net_due"] == 5.0          # 两种路线最终应收都为 5 元
    assert s["refunded_total"] == 0.0
    if payment_mode == "CAPTURE_NOW":
        assert s["captured_total"] == 5.0
        assert ("DIRECT_CHARGE", "SUCCEEDED") in _ledger_types(client, rid)
    else:
        # 授权路线：晚取消需把冻结捕获
        assert s["captured_total"] == 5.0
        assert ("AUTHORIZATION", "SUCCEEDED") in _ledger_types(client, rid)
        assert ("CAPTURE", "SUCCEEDED") in _ledger_types(client, rid)
        assert _wallet(client)["held_amount"] == 0.0


def test_early_cancel_is_refunded_or_voided(client):
    """对照：18:30 开始的预约 17:40 取消（提前 50 分钟）-> 免收，退款/撤销。"""
    for payment_mode in ("CAPTURE_NOW", "AUTHORIZE"):
        book = _confirm(client, "18:30", 30, payment_mode,
                        key=f"early-{payment_mode}")
        rid = book["id"]
        r = _transition(client, rid, "cancel", f"early-c-{payment_mode}", "17:40")
        assert r.status_code == 200
        assert r.json()["fee_decision"] == "WAIVED_FREE_CANCEL"
        s = _summary(client, rid)
        assert s["net_due"] == 0.0
        if payment_mode == "CAPTURE_NOW":
            assert ("DIRECT_CHARGE", "SUCCEEDED") in _ledger_types(client, rid)
            assert ("REFUND", "SUCCEEDED") in _ledger_types(client, rid)
            assert s["refunded_total"] == 5.0
        else:
            assert ("AUTHORIZATION", "SUCCEEDED") in _ledger_types(client, rid)
            assert ("VOID", "SUCCEEDED") in _ledger_types(client, rid)
            assert s["held_total"] == 0.0


# ---------- P2：18:10 爽约候选，随后发现 18:05 故障 -> 免罚 ----------

@pytest.mark.parametrize("payment_mode", ["CAPTURE_NOW", "AUTHORIZE"])
def test_p2_late_fault_receipt_blocks_unsettled_penalty(client, payment_mode):
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, payment_mode, preferred=GUN_B,
                    key=f"p2-{payment_mode}")
    rid = book["id"]

    # 18:10 仍未签到：开始后恰好 10 分钟，爽约候选成立（此时系统还不知道故障）
    ns = _transition(client, rid, "no-show", f"p2-ns-{payment_mode}", "18:10")
    assert ns.status_code == 200
    assert ns.json()["status"] == "NO_SHOW"
    assert ns.json()["fee_decision"] == "NO_SHOW_FEE_DUE"

    # 随后录入枪口 18:05 已故障的回执（迟到的故障事实）
    impact = client.post("/api/operations/maintenance", json={
        "connector_id": GUN_B, "kind": "OUTAGE",
        "start_at": _iso("18:05"), "planned_end_at": _iso("19:00"),
        "reason": "枪口 18:05 突发故障", "idempotency_key": f"p2-fault-{payment_mode}",
    })
    assert impact.status_code == 200

    r = client.get(f"/api/reservations/{rid}").json()
    # 迟到故障阻止/撤销了尚未结算闭环的爽约处罚
    assert r["fee_decision"] == "WAIVED_FAULT"
    s = _summary(client, rid)
    assert s["net_due"] == 0.0
    if payment_mode == "CAPTURE_NOW":
        # 已实扣的 5 元被追加退款
        assert s["refunded_total"] == 5.0
        assert ("REFUND", "SUCCEEDED") in _ledger_types(client, rid)
    else:
        # 授权路线：若已捕获则退款，最终净额仍为 0
        assert s["net_due"] == 0.0
        assert s["held_total"] == 0.0


def test_p2_fault_known_before_noshow_is_exempt(client):
    """故障在爽约判定前已录入：判爽约时直接识别宽限期内故障而免罚。"""
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", preferred=GUN_B,
                    key="p2-early-fault")
    rid = book["id"]
    # 18:05 故障先到达，预约进入改选并免罚
    client.post("/api/operations/maintenance", json={
        "connector_id": GUN_B, "kind": "OUTAGE",
        "start_at": _iso("18:05"), "planned_end_at": _iso("19:00"),
        "reason": "故障先于爽约录入", "idempotency_key": "p2-ef-1-0001",
    })
    r = client.get(f"/api/reservations/{rid}").json()
    assert r["fee_decision"] == "WAIVED_FAULT"
    assert _summary(client, rid)["net_due"] == 0.0


def test_noshow_within_grace_rejected(client):
    """开始后 10 分钟宽限期内不允许判爽约收费。"""
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", key="grace-1-0001")
    rid = book["id"]
    early = _transition(client, rid, "no-show", "grace-2-0001", "18:08")
    assert early.status_code == 409
    assert "宽限" in early.json()["detail"]


# ---------- P3：同一扣款回执重复到达，幂等不重复扣 ----------

def test_p3_duplicate_charge_receipt_is_idempotent(client):
    # 关闭自动送达，拿到 PENDING 指令后手工注入回执
    _reset_gateway(client, auto=False)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", key="p3-1-0001")
    rid = book["id"]
    attempts = client.get(f"/api/payments/attempts?reservation_id={rid}").json()
    charge = next(a for a in attempts if a["entry_type"] == "DIRECT_CHARGE")
    assert charge["status"] == "PENDING"
    gw_ref = charge["gateway_reference"]

    receipt = {
        "event_id": "EVT-P3-DUP-0001",
        "event_type": "CHARGE_SUCCESS",
        "gateway_reference": gw_ref,
        "reservation_id": rid,
        "amount": 5.0,
        "payload": {"channel": "mock", "note": "首次扣款成功回执"},
    }
    first = client.post("/api/payments/receipts", json=receipt)
    assert first.status_code == 200 and first.json()["duplicate"] is False
    assert _wallet(client)["balance"] == 95.0

    # 同一 event_id 重发：标记 duplicate，不产生第二次扣款
    second = client.post("/api/payments/receipts", json=receipt)
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert _wallet(client)["balance"] == 95.0           # 余额不再变化

    charges = [e for e in client.get(
        f"/api/payments/ledger?reservation_id={rid}").json()
        if e["entry_type"] == "DIRECT_CHARGE"]
    assert len(charges) == 1 and charges[0]["status"] == "SUCCEEDED"
    receipts = client.get(f"/api/payments/receipts?reservation_id={rid}").json()
    assert sum(1 for x in receipts if x["duplicate"]) == 1


def test_duplicate_business_submission_returns_same_attempt(client):
    """同一业务幂等键重放确认，不会生成第二条支付指令。"""
    _reset_gateway(client)
    body = {
        "vehicle_id": V4, "site_id": SITE, "start_at": dt("18:00"),
        "duration_minutes": 30, "min_power_kw": 90, "mode": "CONNECTOR",
        "preferred_connector_id": GUN_B, "payment_mode": "CAPTURE_NOW",
        "idempotency_key": "p3-idem-key",
    }
    r1 = client.post("/api/reservations", json=body).json()
    client.post("/api/reservations", json=body)  # 同键重放
    attempts = client.get(
        f"/api/payments/attempts?reservation_id={r1['id']}").json()
    assert len(attempts) == 1


def test_late_fault_blocks_pending_capture_on_authorize_route(client):
    """授权路线：爽约先产生 PENDING 捕获指令，故障回执随后到达并阻止该处罚。

    即使捕获成功回执再晚到，也因免收结论自动退款，最终应收仍为 0。
    """
    _reset_gateway(client, auto=False)
    book = _confirm(client, "18:00", 30, "AUTHORIZE", preferred=GUN_B,
                    key="late-fault-auth-0001")
    rid = book["id"]
    # 授权回执先送达，冻结成立
    auth = next(a for a in client.get(
        f"/api/payments/attempts?reservation_id={rid}").json()
        if a["entry_type"] == "AUTHORIZATION")
    client.post("/api/payments/receipts", json={
        "event_id": "EVT-LF-AUTH-1", "event_type": "AUTH_SUCCESS",
        "gateway_reference": auth["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    })

    # 18:10 爽约成立 -> 生成 CAPTURE 指令（手动模式停在 PENDING，处罚尚未结算）
    ns = _transition(client, rid, "no-show", "late-fault-ns-0001", "18:10")
    assert ns.json()["fee_decision"] == "NO_SHOW_FEE_DUE"
    capture = next(a for a in client.get(
        f"/api/payments/attempts?reservation_id={rid}").json()
        if a["entry_type"] == "CAPTURE")
    assert capture["status"] == "PENDING"

    # 迟到的故障回执：免罚，并产生对该冻结的 VOID（同样 PENDING）
    client.post("/api/operations/maintenance", json={
        "connector_id": GUN_B, "kind": "OUTAGE",
        "start_at": _iso("18:05"), "planned_end_at": _iso("19:00"),
        "reason": "故障晚到", "idempotency_key": "late-fault-mw-0001",
    })
    assert client.get(f"/api/reservations/{rid}").json()["fee_decision"] == "WAIVED_FAULT"

    # 捕获成功回执此时才乱序到达：入账后按免收结论自动退款，处罚未成立
    client.post("/api/payments/receipts", json={
        "event_id": "EVT-LF-CAP-1", "event_type": "CAPTURE_SUCCESS",
        "gateway_reference": capture["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    })
    after_capture = _summary(client, rid)
    assert after_capture["captured_total"] == 5.0  # 捕获曾入账
    # 自动退款已生成（手动模式 PENDING），送达成功回执后净额归 0
    refund = next(a for a in client.get(
        f"/api/payments/attempts?reservation_id={rid}").json()
        if a["entry_type"] == "REFUND")
    client.post("/api/payments/receipts", json={
        "event_id": "EVT-LF-REF-1", "event_type": "REFUND_SUCCESS",
        "gateway_reference": refund["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    })
    assert _summary(client, rid)["net_due"] == 0.0


# ---------- 乱序：免收结论先行，成功支付回执晚到仍自动纠偏 ----------

def test_out_of_order_success_receipt_after_waiver_auto_compensates(client):
    _reset_gateway(client, auto=False)
    book = _confirm(client, "18:30", 30, "CAPTURE_NOW", key="ooo-1-0001")
    rid = book["id"]
    # 先提前取消（免收结论成立），但扣款回执还卡在网关
    r = _transition(client, rid, "cancel", "ooo-2-0001", "17:40")
    assert r.json()["fee_decision"] == "WAIVED_FREE_CANCEL"
    charge = next(a for a in client.get(
        f"/api/payments/attempts?reservation_id={rid}").json()
        if a["entry_type"] == "DIRECT_CHARGE")
    # 成功扣款回执晚到：入账后立即自动生成退款（手动模式下退款也停在 PENDING）
    client.post("/api/payments/receipts", json={
        "event_id": "EVT-OOO-CHARGE-1", "event_type": "CHARGE_SUCCESS",
        "gateway_reference": charge["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    })
    mid = _summary(client, rid)
    assert mid["captured_total"] == 5.0 and mid["refunded_total"] == 0.0

    # 补送自动退款的成功回执后，净额才收敛为 0（模拟退款回执本身也可能延迟）
    refund = next(a for a in client.get(
        f"/api/payments/attempts?reservation_id={rid}").json()
        if a["entry_type"] == "REFUND")
    client.post("/api/payments/receipts", json={
        "event_id": "EVT-OOO-REFUND-1", "event_type": "REFUND_SUCCESS",
        "gateway_reference": refund["gateway_reference"],
        "reservation_id": rid, "amount": 5.0,
    })
    s = _summary(client, rid)
    assert s["captured_total"] == 5.0 and s["refunded_total"] == 5.0
    assert s["net_due"] == 0.0


# ---------- 退款失败 -> 人工复核队列 -> 重试/线下处理 ----------

def test_refund_failure_creates_manual_review_and_resolve(client):
    # 让下一条 REFUND 指令自动失败
    _reset_gateway(client, fail_next="REFUND")
    book = _confirm(client, "18:30", 30, "CAPTURE_NOW", key="rf-1-0001")
    rid = book["id"]
    _transition(client, rid, "cancel", "rf-2-0001", "17:40")  # 提前取消 -> 应退款

    reviews = client.get("/api/payments/reviews?status=OPEN").json()
    review = next(x for x in reviews if x["reservation_id"] == rid)
    assert review["kind"] == "REFUND_FAILED"
    # 退款失败期间款项仍在平台，净额暂时为 5，等待人工
    assert _summary(client, rid)["open_reviews"] == 1

    # 网关恢复后人工重试（默认自动送达成功）
    _reset_gateway(client, auto=True)
    resolved = client.post(f"/api/payments/reviews/{review['id']}/resolve", json={
        "action": "RETRY", "resolution_note": "网关恢复，重试退款",
        "idempotency_key": "rf-retry-1",
    })
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "RESOLVED"
    assert _summary(client, rid)["net_due"] == 0.0
    assert _wallet(client)["balance"] == 100.0


def test_offline_resolve_appends_ledger_never_deletes(client):
    _reset_gateway(client, fail_next="REFUND")
    book = _confirm(client, "18:30", 30, "CAPTURE_NOW", key="off-1-0001")
    rid = book["id"]
    _transition(client, rid, "cancel", "off-2-0001", "17:40")
    review = next(x for x in client.get(
        "/api/payments/reviews?status=OPEN").json()
        if x["reservation_id"] == rid)

    before = client.get(f"/api/payments/ledger?reservation_id={rid}").json()
    res = client.post(f"/api/payments/reviews/{review['id']}/resolve", json={
        "action": "OFFLINE", "resolution_note": "线下原路退回",
        "idempotency_key": "off-res-1",
    })
    assert res.status_code == 200
    after = client.get(f"/api/payments/ledger?reservation_id={rid}").json()
    # 只追加：原成功扣款流水仍在，新增一条 MANUAL_ADJUSTMENT
    assert len(after) == len(before) + 1
    assert any(e["entry_type"] == "DIRECT_CHARGE" and e["status"] == "SUCCEEDED"
               for e in after)
    assert any(e["entry_type"] == "MANUAL_ADJUSTMENT" for e in after)


# ---------- 规则版本冻结与只增不改 ----------

def test_fee_rule_version_frozen_at_confirmation(client):
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", key="rule-1-0001")
    rid = book["id"]
    assert book["fee_rule_version"] == "v1"

    # 发布 v2（改金额/时限），旧生效规则失效
    v2 = client.post("/api/payments/rules", json={
        "hold_amount": 8.0, "free_cancel_minutes": 60,
        "no_show_grace_minutes": 15, "note": "新版占位费",
        "idempotency_key": "rule-v2-1",
    })
    assert v2.status_code == 200 and v2.json()["version"] == "v2"

    # 历史订单仍引用 v1，收费依据快照不变
    old = client.get(f"/api/reservations/{rid}").json()
    assert old["fee_rule_version"] == "v1"
    assert '"hold_amount": 5.0' in old["fee_rule_snapshot"]

    # 新订单引用 v2
    new = _confirm(client, "20:00", 30, "CAPTURE_NOW", key="rule-2-0001")
    assert new["fee_rule_version"] == "v2"
    assert new["fee_rule_snapshot"].find("8.0") >= 0


# ---------- 站点主动改期免罚 ----------

def test_site_reschedule_is_exempt(client):
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", key="resched-1")
    rid = book["id"]
    r = client.post("/api/operations/service-actions", json={
        "reservation_id": rid, "kind": "SITE_RESCHEDULE",
        "note": "站点检修主动改期至明天", "idempotency_key": "resched-2",
    })
    assert r.status_code == 200
    assert client.get(f"/api/reservations/{rid}").json()["fee_decision"] == "WAIVED_FAULT"
    assert _summary(client, rid)["net_due"] == 0.0


# ---------- 客服费用更正只追加，且展示原收费依据 ----------

def test_service_fee_adjustment_appends_and_keeps_original(client):
    _reset_gateway(client)
    book = _confirm(client, "18:00", 30, "CAPTURE_NOW", key="adj-1-0001")
    rid = book["id"]
    before = client.get(f"/api/payments/ledger?reservation_id={rid}").json()
    client.post("/api/operations/service-actions", json={
        "reservation_id": rid, "kind": "FEE_ADJUSTMENT",
        "amount": -2.0, "note": "客服补偿券", "idempotency_key": "adj-2-0001",
    })
    after = client.get(f"/api/payments/ledger?reservation_id={rid}").json()
    assert len(after) == len(before) + 1
    adj = next(e for e in after if e["entry_type"] == "MANUAL_ADJUSTMENT")
    # 人工调整流水仍携带原规则版本作为收费依据
    assert adj["rule_version"] == "v1"
    # 原扣款流水未被删除或改写
    assert any(e["entry_type"] == "DIRECT_CHARGE" and e["status"] == "SUCCEEDED"
               for e in after)


# ---------- 双路线在同一规则下的最终应收额一致性（多场景矩阵） ----------

from datetime import datetime, timedelta


def _shift(base_hm: str, minutes: int) -> str:
    t = datetime.fromisoformat(f"{FRIDAY}T{base_hm}:00") + timedelta(minutes=minutes)
    return t.strftime("%H:%M")


@pytest.mark.parametrize("scenario", [
    "free_cancel", "late_cancel", "no_show_fault", "fulfilled",
])
def test_two_routes_converge_to_same_net_due(client, scenario):
    # 两条路线使用互不重叠的时间窗（18:00 / 20:00），避免容量与故障窗口跨路线串扰
    start_hm = {"CAPTURE_NOW": "18:00", "AUTHORIZE": "20:00"}
    results = {}
    for payment_mode in ("CAPTURE_NOW", "AUTHORIZE"):
        _reset_gateway(client)
        start = start_hm[payment_mode]
        if scenario == "free_cancel":
            book = _confirm(client, start, 30, payment_mode,
                            key=f"m-{scenario}-{payment_mode}-0001")
            _transition(client, book["id"], "cancel",
                        f"m-{scenario}-c-{payment_mode}", _shift(start, -50))
        elif scenario == "late_cancel":
            book = _confirm(client, start, 30, payment_mode,
                            key=f"m-{scenario}-{payment_mode}-0001")
            _transition(client, book["id"], "cancel",
                        f"m-{scenario}-c-{payment_mode}", _shift(start, -20))
        elif scenario == "no_show_fault":
            book = _confirm(client, start, 30, payment_mode,
                            preferred=GUN_B, key=f"m-{scenario}-{payment_mode}-0001")
            _transition(client, book["id"], "no-show",
                        f"m-{scenario}-n-{payment_mode}", _shift(start, 10))
            client.post("/api/operations/maintenance", json={
                "connector_id": GUN_B, "kind": "OUTAGE",
                "start_at": _iso(_shift(start, 5)),
                "planned_end_at": _iso(_shift(start, 60)),
                "reason": "故障", "idempotency_key": f"m-{scenario}-f-{payment_mode}",
            })
        else:  # fulfilled：到站即履约
            book = _confirm(client, start, 30, payment_mode,
                            key=f"m-{scenario}-{payment_mode}-0001")
            _transition(client, book["id"], "arrive",
                        f"m-{scenario}-a-{payment_mode}", _shift(start, -5))
        results[payment_mode] = _summary(client, book["id"])["net_due"]
    assert results["CAPTURE_NOW"] == results["AUTHORIZE"]
