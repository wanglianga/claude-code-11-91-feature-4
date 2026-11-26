"""模拟支付网关与占位费路由。

提供：收费规则版本管理、模拟钱包、网关控制面（自动/手动回执、失败注入）、
渠道回执注入（天然按 event_id 幂等）、财务流水/支付指令/回执查询、
人工复核处理。所有写操作要么走幂等端点，要么由渠道回执号保证幂等。
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import IdempotentConflict, idempotent_endpoint
from ..models import (
    FeeRule,
    LedgerEntry,
    ManualReview,
    MockWallet,
    PaymentAttempt,
    PaymentEvent,
    Reservation,
)
from ..schemas import (
    FeeRuleCreate,
    FeeRuleOut,
    FeeSummary,
    GatewayReceiptIn,
    LedgerEntryOut,
    ManualReviewOut,
    PaymentAttemptOut,
    PaymentEventOut,
    ReviewResolve,
    WalletOut,
    WalletTopUp,
)
from ..services import fees, payments

router = APIRouter(prefix="/api/payments", tags=["payments"])


# ---------- 收费规则（只增新版本，不改写历史） ----------

@router.get("/rules", response_model=list[FeeRuleOut])
def list_rules(db: Session = Depends(get_db)):
    return db.scalars(select(FeeRule).order_by(FeeRule.id)).all()


@router.post("/rules", response_model=FeeRuleOut)
def create_rule(req: FeeRuleCreate, request: Request, db: Session = Depends(get_db)):
    payload = req.model_dump(mode="json")

    def work() -> dict:
        version = req.version
        if version is None:
            latest = db.scalars(select(FeeRule).order_by(FeeRule.id.desc())).first()
            next_n = (int(latest.version.lstrip("v")) + 1) if latest else 1
            version = f"v{next_n}"
        if db.scalars(select(FeeRule).where(FeeRule.version == version)).first():
            from fastapi import HTTPException
            raise HTTPException(409, f"规则版本 {version} 已存在")
        # 旧生效规则失效；历史预约保留各自的规则快照，不受影响
        for old in db.scalars(select(FeeRule).where(FeeRule.active.is_(True))).all():
            old.active = False
        rule = FeeRule(
            version=version,
            hold_amount=Decimal(str(req.hold_amount)),
            free_cancel_minutes=req.free_cancel_minutes,
            no_show_grace_minutes=req.no_show_grace_minutes,
            active=True,
            note=req.note,
        )
        db.add(rule)
        db.flush()
        return FeeRuleOut.model_validate(rule).model_dump(mode="json")

    try:
        return idempotent_endpoint(db, req.idempotency_key, request.url.path, payload, work)
    except IdempotentConflict as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.body)


# ---------- 模拟钱包 ----------

@router.get("/wallets", response_model=list[WalletOut])
def list_wallets(db: Session = Depends(get_db)):
    return db.scalars(select(MockWallet).order_by(MockWallet.id)).all()


@router.post("/wallets/top-up", response_model=WalletOut)
def top_up(req: WalletTopUp, db: Session = Depends(get_db)):
    wallet = payments.top_up_wallet(db, req.vehicle_id, Decimal(str(req.amount)))
    db.commit()
    return wallet


# ---------- 网关控制面 ----------

@router.get("/control")
def get_gateway_control(db: Session = Depends(get_db)):
    ctrl = payments.get_control(db)
    db.commit()
    return {
        "auto_deliver": ctrl.auto_deliver,
        "fail_next": ctrl.fail_next,
        "note": "auto_deliver=false 时指令停留 PENDING，等待 /receipts 手工注入；"
                "fail_next 填指令类型（如 REFUND,CAPTURE），下一条该类指令自动失败",
    }


class GatewayControlUpdate(BaseModel):
    auto_deliver: bool | None = None
    fail_next: str | None = None


@router.put("/control")
def update_gateway_control(req: GatewayControlUpdate, db: Session = Depends(get_db)):
    ctrl = payments.get_control(db)
    if req.auto_deliver is not None:
        ctrl.auto_deliver = req.auto_deliver
    if req.fail_next is not None:
        ctrl.fail_next = req.fail_next
    db.commit()
    return {"auto_deliver": ctrl.auto_deliver, "fail_next": ctrl.fail_next}


# ---------- 渠道回执（重复/乱序演示入口） ----------

@router.post("/receipts")
def inject_receipt(req: GatewayReceiptIn, db: Session = Depends(get_db)):
    # 回执幂等由 event_id 保证：同一回执重发只会被标记 duplicate
    result = payments.process_receipt(db, req)
    db.commit()
    return result


@router.get("/receipts", response_model=list[PaymentEventOut])
def list_receipts(reservation_id: int | None = None, db: Session = Depends(get_db)):
    stmt = select(PaymentEvent).order_by(PaymentEvent.id)
    if reservation_id is not None:
        stmt = stmt.where(PaymentEvent.reservation_id == reservation_id)
    return db.scalars(stmt).all()


# ---------- 支付指令 / 流水 / 复核 ----------

@router.get("/attempts", response_model=list[PaymentAttemptOut])
def list_attempts(reservation_id: int | None = None, db: Session = Depends(get_db)):
    stmt = select(PaymentAttempt).order_by(PaymentAttempt.id)
    if reservation_id is not None:
        stmt = stmt.where(PaymentAttempt.reservation_id == reservation_id)
    return db.scalars(stmt).all()


@router.get("/ledger", response_model=list[LedgerEntryOut])
def list_ledger(reservation_id: int | None = None, db: Session = Depends(get_db)):
    stmt = select(LedgerEntry).order_by(LedgerEntry.id)
    if reservation_id is not None:
        stmt = stmt.where(LedgerEntry.reservation_id == reservation_id)
    return db.scalars(stmt).all()


@router.get("/reviews", response_model=list[ManualReviewOut])
def list_reviews(status: str | None = None, db: Session = Depends(get_db)):
    stmt = select(ManualReview).order_by(ManualReview.id)
    if status:
        stmt = stmt.where(ManualReview.status == status)
    return db.scalars(stmt).all()


@router.post("/reviews/{review_id}/resolve", response_model=ManualReviewOut)
def resolve_review(review_id: int, req: ReviewResolve, request: Request,
                   db: Session = Depends(get_db)):
    payload = {"review_id": review_id, **req.model_dump(mode="json")}

    def work() -> dict:
        review = payments.resolve_review(db, review_id, req.action, req.resolution_note)
        return ManualReviewOut.model_validate(review).model_dump(mode="json")

    try:
        return idempotent_endpoint(db, req.idempotency_key, request.url.path, payload, work)
    except IdempotentConflict as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.body)


# ---------- 单预约费用汇总（双路线净额一致性核验） ----------

@router.get("/reservations/{reservation_id}/fee-summary", response_model=FeeSummary)
def fee_summary(reservation_id: int, db: Session = Depends(get_db)):
    r = db.get(Reservation, reservation_id)
    if r is None:
        from fastapi import HTTPException
        raise HTTPException(404, "预约不存在")
    summary = fees.summarize(r)
    summary["ledger"] = [LedgerEntryOut.model_validate(e) for e in summary["ledger"]]
    return summary
