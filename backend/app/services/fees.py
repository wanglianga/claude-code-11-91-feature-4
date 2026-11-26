"""占位费规则引擎：只根据“业务事实 + 预约确认时冻结的规则版本”给出费用结论。

设计原则：
- 每笔预约在确认时引用当时生效的收费规则（版本号 + 完整条款快照），
  规则后续改版不影响历史订单，客服看到的“原收费依据”永远是该快照；
- 规则条款（本题 v1）：
  * 提前 30 分钟取消免收占位费；
  * 开始后超过 10 分钟仍未到场，爽约事实才成立，可收 5 元；
  * 设备故障或站点主动改期不得罚款（无论是否已到爽约时点）；
- 本模块只做判定与快照，不直接改资金；资金动作由 payments.py 在同一事务内完成。
  支付渠道回执只推进支付指令/流水状态，绝不覆盖这里的费用结论。
"""

import json
from datetime import datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..enums import FeeDecision, PaymentMode
from ..models import FeeRule, LedgerEntry, Reservation

DEFAULT_RULE_VERSION = "v1"


def rule_snapshot(rule: FeeRule) -> dict:
    return {
        "version": rule.version,
        "hold_amount": float(rule.hold_amount),
        "free_cancel_minutes": rule.free_cancel_minutes,
        "no_show_grace_minutes": rule.no_show_grace_minutes,
        "terms": (
            f"占位费 {float(rule.hold_amount):g} 元；提前 {rule.free_cancel_minutes} 分钟取消免收；"
            f"开始后超过 {rule.no_show_grace_minutes} 分钟未到场计爽约费 "
            f"{float(rule.hold_amount):g} 元；设备故障或站点主动改期免罚"
        ),
    }


def get_active_rule(db: Session) -> FeeRule:
    rule = db.scalars(
        select(FeeRule)
        .where(FeeRule.active.is_(True))
        .order_by(FeeRule.id.desc())
    ).first()
    if rule is None:
        raise HTTPException(500, "系统缺少生效中的占位费规则，请先初始化收费规则")
    return rule


def get_or_create_default_rule(db: Session) -> FeeRule:
    """种子/测试辅助：不存在任何规则时创建题面 v1 规则。"""
    rule = db.scalars(select(FeeRule).order_by(FeeRule.id)).first()
    if rule is not None:
        return rule
    rule = FeeRule(
        version=DEFAULT_RULE_VERSION,
        hold_amount=Decimal("5.00"),
        free_cancel_minutes=30,
        no_show_grace_minutes=10,
        active=True,
        note="题面基线规则：提前30分钟取消免收、开始后超10分钟未到场收5元爽约费、故障/改期免罚",
    )
    db.add(rule)
    db.flush()
    return rule


# ---------- 纯规则判定（全部基于预约冻结的规则快照，保证历史可复算） ----------

def _frozen_rule(reservation: Reservation) -> dict:
    try:
        return json.loads(reservation.fee_rule_snapshot or "{}")
    except json.JSONDecodeError:
        return {}


def hold_amount(reservation: Reservation) -> Decimal:
    snap = _frozen_rule(reservation)
    return Decimal(str(snap.get("hold_amount", "5")))


def is_free_cancel(reservation: Reservation, cancel_at: datetime) -> bool:
    """提前不少于 free_cancel_minutes 取消 -> 免收。"""
    snap = _frozen_rule(reservation)
    free_minutes = int(snap.get("free_cancel_minutes", 30))
    lead_seconds = (reservation.start_at - cancel_at).total_seconds()
    return lead_seconds >= free_minutes * 60


def no_show_mature_at(reservation: Reservation) -> datetime:
    """爽约事实成立时刻 = 开始时间 + 宽限期。"""
    snap = _frozen_rule(reservation)
    grace = int(snap.get("no_show_grace_minutes", 10))
    from datetime import timedelta
    return reservation.start_at + timedelta(minutes=grace)


def is_no_show_mature(reservation: Reservation, now: datetime) -> bool:
    return now >= no_show_mature_at(reservation)


def fault_during_grace(db: Session, reservation: Reservation):
    """宽限期内（或之前发生并延续到预约开始后）是否存在设备停用故障。

    固定枪口查该枪；资源池未分配枪口时查站点内任一枪的停用窗口。
    返回命中的维护窗口，无则 None。
    """
    from ..enums import MaintenanceKind
    from ..models import Connector, MaintenanceWindow

    mature = no_show_mature_at(reservation)
    windows = db.scalars(
        select(MaintenanceWindow)
        .join(Connector, Connector.id == MaintenanceWindow.connector_id)
        .where(
            Connector.site_id == reservation.site_id,
            MaintenanceWindow.kind == MaintenanceKind.OUTAGE,
            MaintenanceWindow.start_at <= mature,
        )
    ).all()
    for m in windows:
        m_end = m.ended_at or m.planned_end_at
        # 故障与 [开始, 爽约成立时刻] 有真实交集，才可能是“未到场的真实原因”
        if m_end > reservation.start_at and m.start_at < mature:
            if reservation.connector_id is None or m.connector_id == reservation.connector_id:
                return m
    return None


# ---------- 结算汇总：两种收款路线在同一规则下净额必须一致 ----------

def summarize(reservation: Reservation) -> dict:
    captured = Decimal("0")     # 已成功捕获的资金（直接扣款/捕获）
    refunded = Decimal("0")     # 已成功退回的资金
    held = Decimal("0")         # 仍处于冻结中的授权
    for e in reservation.ledger_entries:
        if e.status.value != "SUCCEEDED":
            continue
        kind = e.entry_type.value
        amount = Decimal(str(e.amount))
        if kind in ("DIRECT_CHARGE", "CAPTURE"):
            captured += amount
        elif kind == "REFUND":
            refunded += amount
        elif kind == "AUTHORIZATION":
            held += amount
        elif kind == "VOID":
            held -= amount
        if kind == "CAPTURE":
            # 捕获会消耗对应的授权冻结，与钱包 held_amount 的扣减保持一致
            held -= amount
    held = max(held, Decimal("0"))
    net_due = captured - refunded
    open_reviews = sum(1 for rv in reservation.reviews if rv.status.value == "OPEN")
    return {
        "reservation_id": reservation.id,
        "ref": reservation.ref,
        "payment_mode": reservation.payment_mode,
        "rule_version": reservation.fee_rule_version,
        "fee_decision": reservation.fee_decision,
        "fee_exempt_reason": reservation.fee_exempt_reason,
        "net_due": float(net_due),
        "captured_total": float(captured),
        "refunded_total": float(refunded),
        "held_total": float(held),
        "open_reviews": open_reviews,
        "ledger": reservation.ledger_entries,
    }


def set_decision(reservation: Reservation, decision: FeeDecision, reason: str = "") -> None:
    """费用结论只由业务事实推进；同一结论重复到达时保持幂等。"""
    if reservation.fee_decision != decision:
        reservation.fee_decision = decision
    if reason:
        reservation.fee_exempt_reason = reason
    reservation.fee_settled_at = datetime.now()
