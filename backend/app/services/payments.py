"""模拟支付网关与占位费资金编排。

渠道模型（不接真实扣款，只用 MockWallet 模拟资金）：
- 业务侧只能“提交支付指令”（授权/扣款/捕获/撤销/退款），每条指令对应一条
  PaymentAttempt + 一条只追加的 LedgerEntry；
- 网关以 PaymentEvent 回执驱动指令终态。回执可能：
  * 重复（event_id 相同）-> 落库标记 duplicate，不产生第二次资金动作；
  * 乱序（指令已终态、或失败后来了成功回执）-> 不覆盖业务结论，按既有结论纠偏；
  * 延迟（auto_deliver=False 时指令停在 PENDING，等运营端手工注入）。
- 业务事实（取消/到站/爽约/故障/客服更正）决定费用结论 fee_decision；
  支付回执永远不能覆盖它。若资金成功回执晚于“免收”结论到达，
  成功入账后立即自动追加反向流水（退款/撤销），保证最终应收额仍符合规则。
"""

import json
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..enums import (
    FeeDecision,
    LedgerDirection,
    LedgerEntryType,
    LedgerStatus,
    PaymentEventType,
    PaymentMode,
    ReviewKind,
    ReviewStatus,
)
from ..models import (
    GatewayControl,
    LedgerEntry,
    ManualReview,
    MockWallet,
    PaymentAttempt,
    PaymentEvent,
    Reservation,
)
from . import fees
from .events import add_event as _add_event

# 回执类型 -> (对应指令类型, 是否成功, 失败时的人工复核类型)
EVENT_MAP: dict[PaymentEventType, tuple[LedgerEntryType, bool, ReviewKind]] = {
    PaymentEventType.AUTH_SUCCESS: (LedgerEntryType.AUTHORIZATION, True, ReviewKind.AUTH_FAILED),
    PaymentEventType.AUTH_FAILED: (LedgerEntryType.AUTHORIZATION, False, ReviewKind.AUTH_FAILED),
    PaymentEventType.CHARGE_SUCCESS: (LedgerEntryType.DIRECT_CHARGE, True, ReviewKind.CHARGE_FAILED),
    PaymentEventType.CHARGE_FAILED: (LedgerEntryType.DIRECT_CHARGE, False, ReviewKind.CHARGE_FAILED),
    PaymentEventType.CAPTURE_SUCCESS: (LedgerEntryType.CAPTURE, True, ReviewKind.CAPTURE_FAILED),
    PaymentEventType.CAPTURE_FAILED: (LedgerEntryType.CAPTURE, False, ReviewKind.CAPTURE_FAILED),
    PaymentEventType.VOID_SUCCESS: (LedgerEntryType.VOID, True, ReviewKind.VOID_FAILED),
    PaymentEventType.VOID_FAILED: (LedgerEntryType.VOID, False, ReviewKind.VOID_FAILED),
    PaymentEventType.REFUND_SUCCESS: (LedgerEntryType.REFUND, True, ReviewKind.REFUND_FAILED),
    PaymentEventType.REFUND_FAILED: (LedgerEntryType.REFUND, False, ReviewKind.REFUND_FAILED),
}

_DIRECTION = {
    LedgerEntryType.AUTHORIZATION: LedgerDirection.DEBIT,
    LedgerEntryType.DIRECT_CHARGE: LedgerDirection.DEBIT,
    LedgerEntryType.CAPTURE: LedgerDirection.DEBIT,
    LedgerEntryType.VOID: LedgerDirection.CREDIT,
    LedgerEntryType.REFUND: LedgerDirection.CREDIT,
    LedgerEntryType.REVERSAL: LedgerDirection.CREDIT,
    LedgerEntryType.MANUAL_ADJUSTMENT: LedgerDirection.CREDIT,
}


# ---------- 模拟钱包与网关控制面 ----------

def get_or_create_wallet(db: Session, vehicle_id: int) -> MockWallet:
    wallet = db.scalars(
        select(MockWallet).where(MockWallet.vehicle_id == vehicle_id)
    ).one_or_none()
    if wallet is None:
        wallet = MockWallet(vehicle_id=vehicle_id, balance=Decimal("100.00"),
                            held_amount=Decimal("0.00"))
        db.add(wallet)
        db.flush()
    return wallet


def top_up_wallet(db: Session, vehicle_id: int, amount: Decimal) -> MockWallet:
    wallet = get_or_create_wallet(db, vehicle_id)
    wallet.balance = Decimal(str(wallet.balance)) + amount
    db.flush()
    return wallet


def get_control(db: Session) -> GatewayControl:
    ctrl = db.get(GatewayControl, 1)
    if ctrl is None:
        ctrl = GatewayControl(id=1, auto_deliver=True, fail_next="")
        db.add(ctrl)
        db.flush()
    return ctrl


def _gateway_ref() -> str:
    return f"GW-{uuid4().hex[:12].upper()}"


# ---------- 流水/指令构造 ----------

def _rule_info(reservation: Reservation) -> tuple[str | None, str]:
    return reservation.fee_rule_version, reservation.fee_rule_snapshot or "{}"


def _find_attempt_by_key(db: Session, key: str) -> PaymentAttempt | None:
    return db.scalars(
        select(PaymentAttempt).where(PaymentAttempt.idempotency_key == key)
    ).one_or_none()


def _has_succeeded_entry(reservation: Reservation, entry_type: LedgerEntryType,
                         exclude_attempt: int | None = None) -> bool:
    return any(
        e.entry_type == entry_type and e.status == LedgerStatus.SUCCEEDED
        and (exclude_attempt is None or e.attempt_id != exclude_attempt)
        for e in reservation.ledger_entries
    )


def submit_attempt(
    db: Session,
    reservation: Reservation,
    entry_type: LedgerEntryType,
    amount: Decimal,
    reason: str,
    idempotency_key: str,
    parent: PaymentAttempt | None = None,
    detail: dict | None = None,
) -> PaymentAttempt:
    """提交一条支付指令并落 PENDING 流水；按网关控制面决定是否同步回执。

    同一 idempotency_key 重放只返回首次指令，绝不会产生第二笔扣/退。
    """
    existing = _find_attempt_by_key(db, idempotency_key)
    if existing is not None:
        return existing

    rule_version, rule_snapshot = _rule_info(reservation)
    attempt = PaymentAttempt(
        reservation_id=reservation.id,
        idempotency_key=idempotency_key,
        entry_type=entry_type,
        amount=amount,
        status=LedgerStatus.PENDING,
        parent_attempt_id=parent.id if parent else None,
    )
    db.add(attempt)
    db.flush()

    entry = LedgerEntry(
        reservation_id=reservation.id,
        attempt_id=attempt.id,
        entry_type=entry_type,
        direction=_DIRECTION[entry_type],
        amount=amount,
        status=LedgerStatus.PENDING,
        reason=reason,
        rule_version=rule_version,
        rule_snapshot=rule_snapshot,
        detail=json.dumps(detail or {}, ensure_ascii=False, default=str),
    )
    db.add(entry)
    db.flush()
    attempt.gateway_reference = _gateway_ref()
    db.flush()

    ctrl = get_control(db)
    failing = entry_type.value in [t.strip() for t in ctrl.fail_next.split(",") if t.strip()]
    if failing:
        # 一次性消费失败标记
        remaining = [t.strip() for t in ctrl.fail_next.split(",") if t.strip()
                     and t.strip() != entry_type.value]
        ctrl.fail_next = ",".join(remaining)
        success = False
        event_type = next(et for et, (etp, ok, _) in EVENT_MAP.items()
                          if etp == entry_type and not ok)
        _synthesize_and_apply(db, reservation, attempt, event_type, success)
    elif ctrl.auto_deliver:
        event_type = next(et for et, (etp, ok, _) in EVENT_MAP.items()
                          if etp == entry_type and ok)
        _synthesize_and_apply(db, reservation, attempt, event_type, True)
    # auto_deliver=False：保持 PENDING，等待运营端注入回执
    return attempt


def _synthesize_and_apply(db: Session, reservation: Reservation,
                          attempt: PaymentAttempt, event_type: PaymentEventType,
                          success: bool) -> PaymentEvent:
    event_id = f"EVT-{uuid4().hex[:12].upper()}"
    event = PaymentEvent(
        event_id=event_id,
        attempt_id=attempt.id,
        reservation_id=reservation.id,
        event_type=event_type,
        gateway_reference=attempt.gateway_reference,
        amount=attempt.amount,
        payload=json.dumps({"source": "gateway-auto", "synthesized_at": datetime.now()},
                           ensure_ascii=False, default=str),
        processed=True,
    )
    db.add(event)
    db.flush()
    _apply_event(db, reservation, attempt, event, success, EVENT_MAP[event_type][2])
    return event


# ---------- 回执处理（幂等 / 乱序 / 重复） ----------

def process_receipt(db: Session, receipt) -> dict:
    # 1) 同一渠道回执号重复到达：只追加留痕，不驱动任何状态变化
    dup = db.scalars(
        select(PaymentEvent).where(PaymentEvent.event_id == receipt.event_id)
    ).one_or_none()
    if dup is not None:
        mark = PaymentEvent(
            event_id=f"{receipt.event_id}-DUP{uuid4().hex[:6].upper()}",
            attempt_id=dup.attempt_id,
            reservation_id=dup.reservation_id,
            event_type=receipt.event_type,
            gateway_reference=receipt.gateway_reference,
            amount=Decimal(str(receipt.amount)) if receipt.amount is not None else None,
            payload=json.dumps(receipt.payload or {"redelivery_of": receipt.event_id},
                               ensure_ascii=False, default=str),
            duplicate=True,
            processed=False,
        )
        db.add(mark)
        db.flush()
        return {"duplicate": True, "event_id": receipt.event_id,
                "message": "同一支付事件重发，已忽略，未产生新的扣/退"}

    if receipt.event_type not in EVENT_MAP:
        raise HTTPException(422, f"未知回执类型 {receipt.event_type}")
    entry_type, success, review_kind = EVENT_MAP[receipt.event_type]

    # 2) 定位指令：网关流水号优先；否则按预约 + 类型找最新一条 PENDING
    attempt = None
    if receipt.gateway_reference:
        attempt = db.scalars(
            select(PaymentAttempt).where(
                PaymentAttempt.gateway_reference == receipt.gateway_reference
            )
        ).one_or_none()
    if attempt is None and receipt.reservation_id is not None:
        attempt = db.scalars(
            select(PaymentAttempt)
            .where(
                PaymentAttempt.reservation_id == receipt.reservation_id,
                PaymentAttempt.entry_type == entry_type,
                PaymentAttempt.status == LedgerStatus.PENDING,
            )
            .order_by(PaymentAttempt.id.desc())
        ).first()
    if attempt is None and receipt.reservation_id is not None:
        # 迟到回执指向已终态指令：不报错，落库后由 _apply_event 标记“已终态、忽略”
        attempt = db.scalars(
            select(PaymentAttempt)
            .where(
                PaymentAttempt.reservation_id == receipt.reservation_id,
                PaymentAttempt.entry_type == entry_type,
            )
            .order_by(PaymentAttempt.id.desc())
        ).first()
    if attempt is None:
        raise HTTPException(422, "回执找不到对应的支付指令（不属于本系统或预约不存在）")

    reservation = db.get(Reservation, attempt.reservation_id)
    event = PaymentEvent(
        event_id=receipt.event_id,
        attempt_id=attempt.id,
        reservation_id=reservation.id,
        event_type=receipt.event_type,
        gateway_reference=attempt.gateway_reference,
        amount=Decimal(str(receipt.amount)) if receipt.amount is not None else attempt.amount,
        payload=json.dumps(receipt.payload or {}, ensure_ascii=False, default=str),
        processed=True,
    )
    db.add(event)
    db.flush()
    warning = _apply_event(db, reservation, attempt, event, success, review_kind)
    return {"duplicate": False, "event_id": receipt.event_id,
            "attempt_id": attempt.id, "status": attempt.status.value,
            "warning": warning}


def _apply_event(db: Session, reservation: Reservation, attempt: PaymentAttempt,
                 event: PaymentEvent, success: bool,
                 review_kind: ReviewKind) -> str:
    warning = ""
    wallet = get_or_create_wallet(db, reservation.vehicle_id)
    amount = Decimal(str(attempt.amount))

    # 乱序：指令已有终态，回执不能再改写资金，只留痕
    if attempt.status != LedgerStatus.PENDING:
        event.processed = False
        warning = f"指令 #{attempt.id} 已处于 {attempt.status.value}，迟到回执不再驱动资金变化"
        _add_event(db, reservation, "PAYMENT_RECEIPT_IGNORED", {
            "attempt_id": attempt.id, "event_type": event.event_type.value,
            "attempt_status": attempt.status.value, "event_id": event.event_id,
        })
        return warning

    if success:
        _apply_money(wallet, attempt.entry_type, amount)
        attempt.status = LedgerStatus.SUCCEEDED
        attempt.last_error = ""
        entry = attempt.ledger_entry
        entry.status = LedgerStatus.SUCCEEDED
        entry.settled_at = datetime.now()
        _add_event(db, reservation, f"PAYMENT_{attempt.entry_type.value}_SUCCESS", {
            "attempt_id": attempt.id, "amount": float(amount),
            "gateway_reference": attempt.gateway_reference, "event_id": event.event_id,
        })
        # 失败后迟到的成功回执：立即冲正，避免账实不符
        # （正常情况下失败指令不会再收到成功，此分支只在模拟乱序时出现）
        # 成功入账后，若业务结论已是免收/履约，自动追加反向流水纠偏
        _post_success_compensation(db, reservation, attempt, amount)
    else:
        attempt.status = LedgerStatus.FAILED
        attempt.last_error = f"网关回执 {event.event_type.value} 表明失败"
        entry = attempt.ledger_entry
        entry.status = LedgerStatus.FAILED
        entry.detail = json.dumps({"failed_event_id": event.event_id,
                                   "at": datetime.now()}, ensure_ascii=False, default=str)
        _open_review(db, reservation, attempt, review_kind,
                     f"{attempt.entry_type.value} 失败：{attempt.last_error}")
        _add_event(db, reservation, f"PAYMENT_{attempt.entry_type.value}_FAILED", {
            "attempt_id": attempt.id, "event_id": event.event_id,
            "review_kind": review_kind.value,
        })
    db.flush()
    return warning


def _apply_money(wallet: MockWallet, entry_type: LedgerEntryType, amount: Decimal) -> None:
    balance = Decimal(str(wallet.balance))
    held = Decimal(str(wallet.held_amount))
    if entry_type == LedgerEntryType.AUTHORIZATION:
        if balance - held < amount:
            raise HTTPException(422, "模拟钱包可用余额不足，授权失败")
        wallet.held_amount = held + amount
    elif entry_type == LedgerEntryType.DIRECT_CHARGE:
        if balance - held < amount:
            raise HTTPException(422, "模拟钱包可用余额不足，扣款失败")
        wallet.balance = balance - amount
    elif entry_type == LedgerEntryType.CAPTURE:
        # 捕获已授权冻结的资金：余额减少、冻结释放
        wallet.balance = balance - amount
        wallet.held_amount = max(held - amount, Decimal("0"))
    elif entry_type == LedgerEntryType.VOID:
        wallet.held_amount = max(held - amount, Decimal("0"))
    elif entry_type == LedgerEntryType.REFUND:
        wallet.balance = balance + amount
    elif entry_type == LedgerEntryType.REVERSAL:
        wallet.balance = balance + amount
    elif entry_type == LedgerEntryType.MANUAL_ADJUSTMENT:
        wallet.balance = balance + amount


# ---------- 免收/履约后的自动纠偏（处理乱序回执的关键） ----------

_WAIVER_DECISIONS = {FeeDecision.WAIVED_FREE_CANCEL, FeeDecision.WAIVED_FAULT}


def _post_success_compensation(db: Session, reservation: Reservation,
                               attempt: PaymentAttempt, amount: Decimal) -> None:
    """资金成功入账后，若业务结论要求免收，则立即追加反向流水。

    这样即使“故障/取消免收”的事实早于或晚于支付回执到达，最终应收都收敛到规则值。
    """
    decision = reservation.fee_decision
    if decision in _WAIVER_DECISIONS or decision == FeeDecision.FULFILLED:
        t = attempt.entry_type
        if t in (LedgerEntryType.DIRECT_CHARGE, LedgerEntryType.CAPTURE):
            if not _has_succeeded_entry(reservation, LedgerEntryType.REFUND,
                                        exclude_attempt=attempt.id):
                comp = submit_attempt(
                    db, reservation, LedgerEntryType.REFUND, amount,
                    reason=f"AUTO_WAIVER:{decision.value}",
                    idempotency_key=f"auto-refund-{attempt.id}",
                    parent=attempt,
                    detail={"trigger": decision.value, "origin_attempt": attempt.id},
                )
                _add_event(db, reservation, "FEE_AUTO_REFUND", {
                    "origin_attempt_id": attempt.id, "refund_attempt_id": comp.id,
                    "decision": decision.value,
                })
        elif t == LedgerEntryType.AUTHORIZATION:
            if not _has_succeeded_entry(reservation, LedgerEntryType.VOID):
                if decision == FeeDecision.NO_SHOW_FEE_DUE:
                    # 授权回执晚于爽约结论到达：按已成立的结论补捕获
                    if not _has_succeeded_entry(reservation, LedgerEntryType.CAPTURE):
                        comp = submit_attempt(
                            db, reservation, LedgerEntryType.CAPTURE, amount,
                            reason="LATE_AUTH_CAPTURE",
                            idempotency_key=f"late-capture-{reservation.id}-{attempt.id}",
                            parent=attempt,
                            detail={"note": "授权回执晚于爽约结论到达，按结论补捕获"},
                        )
                        _add_event(db, reservation, "FEE_LATE_CAPTURE", {
                            "auth_attempt_id": attempt.id, "capture_attempt_id": comp.id,
                        })
                else:
                    comp = submit_attempt(
                        db, reservation, LedgerEntryType.VOID, amount,
                        reason=f"AUTO_WAIVER:{decision.value}",
                        idempotency_key=f"auto-void-{attempt.id}",
                        parent=attempt,
                        detail={"trigger": decision.value, "origin_attempt": attempt.id},
                    )
                    _add_event(db, reservation, "FEE_AUTO_VOID", {
                        "origin_attempt_id": attempt.id, "void_attempt_id": comp.id,
                        "decision": decision.value,
                    })


# ---------- 人工复核 ----------

def _open_review(db: Session, reservation: Reservation, attempt: PaymentAttempt,
                 kind: ReviewKind, note: str) -> ManualReview:
    # 同一指令只开一条 OPEN 复核
    existing = db.scalars(
        select(ManualReview).where(
            ManualReview.attempt_id == attempt.id,
            ManualReview.status == ReviewStatus.OPEN,
        )
    ).one_or_none()
    if existing is not None:
        return existing
    review = ManualReview(
        reservation_id=reservation.id, attempt_id=attempt.id,
        kind=kind, status=ReviewStatus.OPEN, note=note,
    )
    db.add(review)
    db.flush()
    return review


def resolve_review(db: Session, review_id: int, action: str, note: str) -> ManualReview:
    review = db.get(ManualReview, review_id)
    if review is None:
        raise HTTPException(404, "人工复核单不存在")
    if review.status == ReviewStatus.RESOLVED:
        raise HTTPException(409, "该复核单已处理，不能重复处理")
    reservation = db.get(Reservation, review.reservation_id)
    attempt = db.get(PaymentAttempt, review.attempt_id) if review.attempt_id else None

    if action == "RETRY":
        if attempt is None:
            raise HTTPException(422, "该复核单没有可重试的支付指令")
        retry = submit_attempt(
            db, reservation, attempt.entry_type, Decimal(str(attempt.amount)),
            reason=f"RETRY:{attempt.entry_type.value}",
            idempotency_key=f"retry-{attempt.id}-{uuid4().hex[:8]}",
            parent=db.get(PaymentAttempt, attempt.parent_attempt_id)
            if attempt.parent_attempt_id else None,
            detail={"retry_of": attempt.id, "review_id": review.id},
        )
        if retry.status == LedgerStatus.SUCCEEDED:
            review.status = ReviewStatus.RESOLVED
            review.resolution_note = f"重试成功（新指令 #{retry.id}）。{note}"
            review.resolved_at = datetime.now()
        else:
            review.note = f"{review.note} | 重试仍未成功，新指令 #{retry.id} 状态 {retry.status.value}"
            raise HTTPException(409, f"重试指令状态为 {retry.status.value}，复核单保持 OPEN")
    else:  # OFFLINE：线下处理，只追加一条人工调整流水作为凭证
        amount = Decimal(str(attempt.amount)) if attempt else Decimal("0")
        direction_note = ""
        if attempt is not None:
            wallet = get_or_create_wallet(db, reservation.vehicle_id)
            if attempt.entry_type in (LedgerEntryType.REFUND, LedgerEntryType.VOID):
                # 线下把钱退回用户 / 线下释放冻结
                if attempt.entry_type == LedgerEntryType.REFUND:
                    wallet.balance = Decimal(str(wallet.balance)) + amount
                else:
                    wallet.held_amount = max(
                        Decimal(str(wallet.held_amount)) - amount, Decimal("0"))
                direction_note = "线下退款/释放冻结"
            elif attempt.entry_type in (LedgerEntryType.DIRECT_CHARGE,
                                        LedgerEntryType.CAPTURE):
                wallet.balance = Decimal(str(wallet.balance)) + amount
                direction_note = "线下撤销追收"
        adj = LedgerEntry(
            reservation_id=reservation.id, attempt_id=None,
            entry_type=LedgerEntryType.MANUAL_ADJUSTMENT,
            direction=LedgerDirection.CREDIT, amount=amount,
            status=LedgerStatus.SUCCEEDED, reason=f"OFFLINE_RESOLVE:{review.kind.value}",
            rule_version=reservation.fee_rule_version,
            rule_snapshot=reservation.fee_rule_snapshot or "{}",
            detail=json.dumps({"review_id": review.id, "origin_attempt_id":
                               review.attempt_id, "note": note,
                               "direction_note": direction_note},
                              ensure_ascii=False, default=str),
        )
        adj.settled_at = datetime.now()
        db.add(adj)
        db.flush()
        review.status = ReviewStatus.RESOLVED
        review.resolution_note = f"线下处理完成（人工调整流水 #{adj.id}，{direction_note}）。{note}"
        review.resolved_at = datetime.now()
        _add_event(db, reservation, "FEE_MANUAL_RESOLVE", {
            "review_id": review.id, "ledger_entry_id": adj.id,
            "entry_type": adj.entry_type.value,
            "amount": float(amount), "note": note,
        })
    db.flush()
    return review


# ---------- 业务事实驱动的费用编排 ----------

def charge_on_confirm(db: Session, reservation: Reservation, idem_base: str) -> PaymentAttempt:
    """确认预约：CAPTURE_NOW 立即实扣；AUTHORIZE 只冻结额度。"""
    amount = fees.hold_amount(reservation)
    fees.set_decision(reservation, FeeDecision.PENDING)
    if reservation.payment_mode == PaymentMode.CAPTURE_NOW:
        return submit_attempt(
            db, reservation, LedgerEntryType.DIRECT_CHARGE, amount,
            reason="CONFIRMED", idempotency_key=f"{idem_base}:charge",
            detail={"policy": "确认即收取占位费，符合免收条件时再退款"},
        )
    return submit_attempt(
        db, reservation, LedgerEntryType.AUTHORIZATION, amount,
        reason="CONFIRMED", idempotency_key=f"{idem_base}:auth",
        detail={"policy": "预授权冻结，爽约成立才捕获，免收则撤销"},
    )


def _latest_succeeded(db: Session, reservation: Reservation,
                      entry_type: LedgerEntryType) -> PaymentAttempt | None:
    for a in sorted(reservation.payment_attempts, key=lambda x: x.id, reverse=True):
        if a.entry_type == entry_type and a.status == LedgerStatus.SUCCEEDED:
            return a
    return None


def _waiver(db: Session, reservation: Reservation, decision: FeeDecision,
            reason: str, event_type: str) -> None:
    """免收结论：已入账资金退回/冻结撤销；在途指令等回执到达后自动纠偏。"""
    fees.set_decision(reservation, decision, reason)
    amount = fees.hold_amount(reservation)
    _add_event(db, reservation, event_type, {
        "decision": decision.value, "reason": reason,
        "rule_version": reservation.fee_rule_version,
    })
    if reservation.payment_mode == PaymentMode.CAPTURE_NOW:
        charge = _latest_succeeded(db, reservation, LedgerEntryType.DIRECT_CHARGE)
        if charge is not None and not _has_succeeded_entry(
                reservation, LedgerEntryType.REFUND):
            submit_attempt(
                db, reservation, LedgerEntryType.REFUND, amount,
                reason=event_type,
                idempotency_key=f"waiver-refund-{reservation.id}-{event_type}",
                parent=charge, detail={"decision": decision.value, "reason": reason},
            )
    else:
        # AUTHORIZE 路线：若已捕获（钱已实扣）则退款；否则只撤销仍在冻结中的授权
        capture = _latest_succeeded(db, reservation, LedgerEntryType.CAPTURE)
        if capture is not None and not _has_succeeded_entry(
                reservation, LedgerEntryType.REFUND):
            submit_attempt(
                db, reservation, LedgerEntryType.REFUND, amount,
                reason=event_type,
                idempotency_key=f"waiver-refund-{reservation.id}-{event_type}",
                parent=capture, detail={"decision": decision.value, "reason": reason},
            )
        elif capture is None:
            auth = _latest_succeeded(db, reservation, LedgerEntryType.AUTHORIZATION)
            if auth is not None and not _has_succeeded_entry(
                    reservation, LedgerEntryType.VOID):
                submit_attempt(
                    db, reservation, LedgerEntryType.VOID, amount,
                    reason=event_type,
                    idempotency_key=f"waiver-void-{reservation.id}-{event_type}",
                    parent=auth, detail={"decision": decision.value, "reason": reason},
                )
    # 仍在 PENDING 的扣款/授权/捕获指令：成功回执到达时由 _post_success_compensation 纠偏


def on_free_cancel(db: Session, reservation: Reservation) -> None:
    free_minutes = json.loads(reservation.fee_rule_snapshot).get("free_cancel_minutes", 30)
    _waiver(db, reservation, FeeDecision.WAIVED_FREE_CANCEL,
            f"提前至少 {free_minutes} 分钟取消，按规则免收占位费", "FEE_FREE_CANCEL")


def on_fulfilled(db: Session, reservation: Reservation, fact: str) -> None:
    """正常履约（到站/开始充电/完成）：免收占位费。"""
    _waiver(db, reservation, FeeDecision.FULFILLED,
            f"业务事实 {fact} 成立，正常履约免收占位费", "FEE_FULFILLED")


def on_fault_exempt(db: Session, reservation: Reservation, reason: str) -> None:
    """设备故障 / 站点主动改期免罚。晚到的故障事实同样可以阻止未结算处罚。"""
    _waiver(db, reservation, FeeDecision.WAIVED_FAULT, reason, "FEE_FAULT_EXEMPT")


def on_fee_due(db: Session, reservation: Reservation, reason: str,
               event_type: str) -> PaymentAttempt | None:
    """爽约事实成立且无免罚事由：应收占位费。"""
    fees.set_decision(reservation, FeeDecision.NO_SHOW_FEE_DUE, reason)
    _add_event(db, reservation, event_type, {
        "decision": FeeDecision.NO_SHOW_FEE_DUE.value, "reason": reason,
        "rule_version": reservation.fee_rule_version,
    })
    return capture_due_if_authorized(db, reservation, "NO_SHOW_FEE_DUE")


def capture_due_if_authorized(db: Session, reservation: Reservation,
                              decision: str) -> PaymentAttempt | None:
    """AUTHORIZE 路线在“保留收费”结论成立时捕获冻结；CAPTURE_NOW 无需新动作。

    若授权回执仍在途（PENDING），不立即捕获，授权成功回执到达后会按
    已登记的 fee_decision 自动补捕获（见 _post_success_compensation）。
    """
    if reservation.payment_mode != PaymentMode.AUTHORIZE:
        return None
    amount = fees.hold_amount(reservation)
    auth = _latest_succeeded(db, reservation, LedgerEntryType.AUTHORIZATION)
    if auth is None:
        _add_event(db, reservation, "FEE_CAPTURE_PENDING_AUTH", {
            "decision": decision,
            "note": "收费结论已成立，等待授权回执；授权成功后自动补捕获，授权失败转人工",
        })
        return None
    if not _has_succeeded_entry(reservation, LedgerEntryType.CAPTURE):
        return submit_attempt(
            db, reservation, LedgerEntryType.CAPTURE, amount,
            reason=f"FEE_DUE:{decision}",
            idempotency_key=f"fee-due-capture-{reservation.id}-{decision}",
            parent=auth, detail={"decision": decision},
        )
    return None
