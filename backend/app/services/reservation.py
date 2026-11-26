"""预约用例：确认/取消/迟到/到站/开始充电的状态机与并发控制。

并发安全：确认事务先取站点级 pg_advisory_xact_lock，再在同一事务内
重新计算重叠时段容量后落单，两笔并发请求必然串行，后到者看到先到者
已提交的占用，因此同一份服务能力不会被卖出两次。
幂等回放由路由层（app.deps）统一负责，本模块只实现业务本身。
"""

import hashlib
import json
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..enums import FeeDecision, ReservationMode, ReservationStatus
from ..models import Reservation, ReservationEvent, Site, Vehicle
from ..schemas import ConfirmRequest
from . import fees, payments
from .capacity import evaluate_site, find_connector_eval

# 咨询锁命名空间（固定常量 + 站点 id / 预约 id）
LOCK_NS_SITE = 91001
LOCK_NS_RESERVATION = 91002


def _body_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


# 兼容既有调用：事件写入统一在 events 模块，保留 _add_event 名称
from .events import add_event as _add_event  # noqa: E402


def _new_ref() -> str:
    return f"R-{uuid4().hex[:8].upper()}"


# ---------- 确认 ----------

def confirm_reservation(db: Session, req: ConfirmRequest) -> Reservation:
    vehicle = db.get(Vehicle, req.vehicle_id)
    if vehicle is None:
        raise HTTPException(404, "车辆不存在")
    site = db.get(Site, req.site_id)
    if site is None:
        raise HTTPException(404, "站点不存在")
    if req.duration_minutes <= 0:
        raise HTTPException(422, "停留时长必须为正")

    start = req.start_at
    end = datetime.fromtimestamp(start.timestamp() + req.duration_minutes * 60)

    # 站点级串行化：同站并发确认在此排队
    db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :sid)"),
        {"ns": LOCK_NS_SITE, "sid": site.id},
    )

    evaluation = evaluate_site(db, site.id, vehicle, start, end, req.min_power_kw)

    connector_id: int | None = None
    snapshot: dict

    if req.mode == ReservationMode.CONNECTOR:
        chosen = None
        if req.preferred_connector_id is not None:
            chosen = find_connector_eval(evaluation.connector_evals, req.preferred_connector_id)
            if chosen is None:
                raise HTTPException(404, "指定枪口不在该站点")
            if not chosen.eligible:
                raise HTTPException(
                    409,
                    {"message": "指定枪口无法满足本预约", "reasons": chosen.reasons},
                )
        else:
            for ev in evaluation.connector_evals:
                if ev.eligible:
                    chosen = ev
                    break
        if chosen is None:
            raise HTTPException(
                409,
                {
                    "message": "该时间窗内没有可确认的合格枪口（候选搜索不构成订单）",
                    "connector_reasons": [
                        {"connector_code": ev.connector.code, "reasons": ev.reasons}
                        for ev in evaluation.connector_evals
                    ],
                },
            )
        connector_id = chosen.connector.id
        snapshot = {
            "mode": req.mode.value,
            "connector_id": chosen.connector.id,
            "connector_code": chosen.connector.code,
            "connector_type": chosen.connector.connector_type,
            "min_power_kw": req.min_power_kw,
            "effective_power_kw": chosen.min_power,
            "accessible": chosen.connector.accessible,
            "promise": f"锁定枪口 {chosen.connector.code}，全程有效功率不低于 {chosen.min_power:g}kW",
        }
    else:
        if evaluation.confirmable_pool_slots < 1:
            raise HTTPException(
                409,
                {
                    "message": "资源池内已无可同时履约的合格名额",
                    "confirmable_slots": 0,
                    "connector_reasons": [
                        {"connector_code": ev.connector.code, "reasons": ev.reasons}
                        for ev in evaluation.connector_evals
                    ],
                },
            )
        snapshot = {
            "mode": req.mode.value,
            "connector_id": None,
            "connector_code": None,
            "connector_type": vehicle.connector_type,
            "min_power_kw": req.min_power_kw,
            "accessible_required": vehicle.accessible,
            "confirmable_slots_at_booking": evaluation.confirmable_pool_slots,
            "promise": (
                f"站点资源池名额 1 个（当时池内可同时履约名额 "
                f"{evaluation.confirmable_pool_slots}），到站再分配具体枪口"
            ),
        }

    reservation = Reservation(
        ref=_new_ref(),
        vehicle_id=vehicle.id,
        site_id=site.id,
        mode=req.mode,
        status=ReservationStatus.CONFIRMED,
        start_at=start,
        end_at=end,
        min_power_kw=req.min_power_kw,
        connector_id=connector_id,
        confirmation_snapshot=json.dumps(snapshot, ensure_ascii=False, default=str),
        payment_mode=req.payment_mode,
    )
    db.add(reservation)
    db.flush()

    # 占位费：冻结“确认生效时”的收费规则版本与完整条款，规则改版不影响本单
    rule = fees.get_active_rule(db)
    reservation.fee_rule_version = rule.version
    reservation.fee_rule_snapshot = json.dumps(
        fees.rule_snapshot(rule), ensure_ascii=False, default=str
    )
    payments.get_or_create_wallet(db, vehicle.id)
    _add_event(db, reservation, "CONFIRMED", {"snapshot": snapshot})
    # 资金动作（确认即扣 / 预授权冻结）在同一事务内提交；
    # 回执只推进流水状态，费用结论保持业务事实驱动
    payments.charge_on_confirm(db, reservation, f"confirm-{reservation.id}")
    return reservation


# ---------- 状态转换 ----------

ALLOWED_TRANSITIONS = {
    "cancel": {ReservationStatus.CONFIRMED: ReservationStatus.CANCELLED},
    "arrive": {ReservationStatus.CONFIRMED: ReservationStatus.ARRIVED},
    "start_charging": {
        ReservationStatus.CONFIRMED: ReservationStatus.CHARGING,
        ReservationStatus.ARRIVED: ReservationStatus.CHARGING,
    },
    "no_show": {ReservationStatus.CONFIRMED: ReservationStatus.NO_SHOW},
    "complete": {ReservationStatus.CHARGING: ReservationStatus.COMPLETED},
}


def _locked_reservation(db: Session, reservation_id: int) -> Reservation:
    db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :rid)"),
        {"ns": LOCK_NS_RESERVATION, "rid": reservation_id},
    )
    reservation = db.get(Reservation, reservation_id)
    if reservation is None:
        raise HTTPException(404, "预约不存在")
    return reservation


def _transition(db: Session, reservation_id: int, action: str, build) -> Reservation:
    reservation = _locked_reservation(db, reservation_id)
    allowed = ALLOWED_TRANSITIONS[action]
    if reservation.status not in allowed:
        raise HTTPException(
            409,
            f"预约 {reservation.ref} 当前状态 {reservation.status.value} 不允许 {action}",
        )
    build(reservation)
    db.flush()
    return reservation


def cancel(db: Session, reservation_id: int, occurred_at: datetime | None = None) -> Reservation:
    def build(r: Reservation) -> None:
        cancel_at = occurred_at or datetime.now()
        r.status = ReservationStatus.CANCELLED
        # 取消即释放：connector_id 保留用于审计，但容量引擎只统计 HOLDING 状态
        _add_event(db, r, "CANCELLED", {
            "released_connector_id": r.connector_id,
            "occurred_at": cancel_at,
            "note": "容量已释放，可被新预约使用",
        })
        # 费用结论由“取消时刻相对开始时刻”的业务事实决定，与支付回执无关
        if r.payment_mode is not None:
            if fees.is_free_cancel(r, cancel_at):
                payments.on_free_cancel(db, r)
            else:
                fees.set_decision(
                    r, FeeDecision.LATE_CANCEL_FEE_DUE,
                    "不足免费取消时限取消，按规则保留已收占位费 5 元",
                )
                _add_event(db, r, "FEE_LATE_CANCEL", {
                    "decision": FeeDecision.LATE_CANCEL_FEE_DUE.value,
                    "cancel_at": cancel_at, "rule_version": r.fee_rule_version,
                })
                # AUTHORIZE 路线：保留收费需把授权捕获（若授权仍在途，成功回执后补捕获）
                payments.capture_due_if_authorized(db, r, "LATE_CANCEL_FEE_DUE")
    return _transition(db, reservation_id, "cancel", build)


def mark_no_show(db: Session, reservation_id: int, occurred_at: datetime | None = None) -> Reservation:
    def build(r: Reservation) -> None:
        now = occurred_at or datetime.now()
        if now < r.start_at:
            raise HTTPException(409, "预约开始时间未到，不能标记迟到；如需放弃请取消")
        if not fees.is_no_show_mature(r, now):
            mature = fees.no_show_mature_at(r)
            raise HTTPException(
                409,
                f"开始后 {json.loads(r.fee_rule_snapshot or '{}').get('no_show_grace_minutes', 10)}"
                f" 分钟宽限期内（{mature:%H:%M} 前）未到场不构成爽约，不能收取爽约费",
            )
        r.status = ReservationStatus.NO_SHOW
        _add_event(db, r, "NO_SHOW", {
            "released_connector_id": r.connector_id, "occurred_at": now,
        })
        if r.payment_mode is None:
            return
        # 爽约候选成立后仍要先排除免罚事由：宽限期内设备故障 -> 免罚
        fault = fees.fault_during_grace(db, r)
        if fault is not None:
            payments.on_fault_exempt(
                db, r,
                f"枪口在宽限期内故障（维护窗口 #{fault.id}，{fault.start_at:%H:%M} 起停用），"
                "未到场有设备原因，按规则免罚",
            )
        else:
            payments.on_fee_due(
                db, r,
                f"开始后超过宽限期仍未到场，且无设备故障/改期免罚事由，"
                f"按规则收取爽约费 {fees.hold_amount(r):g} 元",
                "FEE_NO_SHOW_DUE",
            )
    return _transition(db, reservation_id, "no_show", build)


def arrive(db: Session, reservation_id: int, occurred_at: datetime | None = None) -> Reservation:
    def build(r: Reservation) -> None:
        arrive_at = occurred_at or datetime.now()
        if r.mode == ReservationMode.POOL and r.connector_id is None:
            # 到站分配：在当前真实设备状态下挑一支合格且未锁定的枪
            vehicle = db.get(Vehicle, r.vehicle_id)
            evaluation = evaluate_site(
                db, r.site_id, vehicle, r.start_at, r.end_at, float(r.min_power_kw)
            )
            for ev in evaluation.connector_evals:
                # eligible 已包含接口/无障碍/功率/未被锁定
                if ev.eligible:
                    r.connector_id = ev.connector.id
                    break
            if r.connector_id is None:
                raise HTTPException(
                    409,
                    {
                        "message": "到站时资源池已无合格枪口，请等待人工联系或改选",
                        "connector_reasons": [
                            {"connector_code": ev.connector.code, "reasons": ev.reasons}
                            for ev in evaluation.connector_evals
                        ],
                    },
                )
        r.status = ReservationStatus.ARRIVED
        _add_event(db, r, "ARRIVED", {
            "assigned_connector_id": r.connector_id, "occurred_at": arrive_at,
        })
        # 到站 = 履约事实成立，占位费免收（退款/撤销由支付服务按收款路线处理）
        if r.payment_mode is not None:
            payments.on_fulfilled(db, r, "ARRIVED")
    return _transition(db, reservation_id, "arrive", build)


def start_charging(db: Session, reservation_id: int, occurred_at: datetime | None = None) -> Reservation:
    def build(r: Reservation) -> None:
        if r.connector_id is None:
            raise HTTPException(409, "资源池预约尚未分配枪口，无法开始充电")
        r.status = ReservationStatus.CHARGING
        _add_event(db, r, "CHARGING_STARTED", {
            "connector_id": r.connector_id, "occurred_at": occurred_at or datetime.now(),
        })
        # 兼容直接开始充电（未先到站）的情况：同样构成履约事实
        if r.payment_mode is not None and r.fee_decision in (
            None, FeeDecision.PENDING,
        ):
            payments.on_fulfilled(db, r, "CHARGING_STARTED")
    return _transition(db, reservation_id, "start_charging", build)


def complete(db: Session, reservation_id: int, occurred_at: datetime | None = None) -> Reservation:
    def build(r: Reservation) -> None:
        r.status = ReservationStatus.COMPLETED
        _add_event(db, r, "COMPLETED", {
            "connector_id": r.connector_id, "occurred_at": occurred_at or datetime.now(),
        })
        if r.payment_mode is not None and r.fee_decision in (
            None, FeeDecision.PENDING,
        ):
            payments.on_fulfilled(db, r, "COMPLETED")
    return _transition(db, reservation_id, "complete", build)
