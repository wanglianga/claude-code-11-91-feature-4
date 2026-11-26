from datetime import datetime
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

from .enums import (
    FeeDecision,
    ImpactDecision,
    LedgerDirection,
    LedgerEntryType,
    LedgerStatus,
    MaintenanceKind,
    PaymentEventType,
    PaymentMode,
    ReservationMode,
    ReservationStatus,
    ReviewKind,
    ReviewStatus,
    ServiceActionKind,
)

# 数据库用 Numeric 保证精度，API 统一以 JSON number 输出
DecimalNum = Annotated[
    Decimal,
    PlainSerializer(lambda v: float(v) if v is not None else None, return_type=float | None),
]


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------- 基础资源 ----------

class VehicleOut(ORMModel):
    id: int
    name: str
    connector_type: str
    max_power_kw: DecimalNum
    accessible: bool


class ConnectorOut(ORMModel):
    id: int
    code: str
    connector_type: str
    rated_power_kw: DecimalNum
    accessible: bool
    position_note: str


class SiteOut(ORMModel):
    id: int
    name: str
    location: str
    connectors: list[ConnectorOut]


# ---------- 候选搜索 ----------

class SearchRequest(BaseModel):
    vehicle_id: int
    site_id: int
    start_at: datetime
    duration_minutes: int = Field(gt=0, le=600)
    min_power_kw: float = Field(gt=0)
    mode: ReservationMode = ReservationMode.CONNECTOR


class RejectReason(BaseModel):
    connector_code: str
    reasons: list[str]


class SegmentInfo(BaseModel):
    start_at: datetime
    end_at: datetime
    available_power_kw: float
    note: str = ""


class ConnectorCandidate(BaseModel):
    connector_id: int
    connector_code: str
    eligible: bool
    effective_power_kw: float          # 时间窗内最差（最小）有效功率
    locked_by_ref: str | None = None   # 被哪笔有效预约占用
    segments: list[SegmentInfo]
    reasons: list[str]                 # 不合格原因


class PoolCandidate(BaseModel):
    site_id: int
    mode: ReservationMode
    eligible: bool
    # 时间窗内可同时履约的最少合格枪数（容量瓶颈）
    confirmable_slots: int
    window_segments: list[SegmentInfo]
    connector_candidates: list[ConnectorCandidate]


# ---------- 预约 ----------

class ConfirmRequest(BaseModel):
    vehicle_id: int
    site_id: int
    start_at: datetime
    duration_minutes: int = Field(gt=0, le=600)
    min_power_kw: float = Field(gt=0)
    mode: ReservationMode = ReservationMode.CONNECTOR
    # 固定枪口模式可指定偏好枪口；为空时由后端选择一支合格枪并锁住
    preferred_connector_id: int | None = None
    # 占位费收款路线：确认即扣（稍后按规则退款）或先授权冻结（爽约才捕获）
    payment_mode: PaymentMode = PaymentMode.CAPTURE_NOW
    idempotency_key: str = Field(min_length=8, max_length=64)


class ReservationEventOut(ORMModel):
    id: int
    event_type: str
    detail: str
    created_at: datetime


class ServiceActionOut(ORMModel):
    id: int
    kind: ServiceActionKind
    order_status_at_action: ReservationStatus
    connector_state_snapshot: str
    target_connector_id: int | None
    amount: DecimalNum | None
    note: str
    created_at: datetime


class ReservationOut(ORMModel):
    id: int
    ref: str
    vehicle_id: int
    site_id: int
    mode: ReservationMode
    status: ReservationStatus
    start_at: datetime
    end_at: datetime
    min_power_kw: DecimalNum
    connector_id: int | None
    confirmation_snapshot: str
    payment_mode: PaymentMode | None = None
    fee_rule_version: str | None = None
    fee_rule_snapshot: str = "{}"
    fee_decision: FeeDecision | None = None
    fee_exempt_reason: str = ""
    fee_settled_at: datetime | None = None
    created_at: datetime
    events: list[ReservationEventOut] = []
    service_actions: list[ServiceActionOut] = []
    ledger_entries: list["LedgerEntryOut"] = []
    payment_attempts: list["PaymentAttemptOut"] = []
    reviews: list["ManualReviewOut"] = []


class TransitionRequest(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=64)
    # 业务事实发生时刻；不传则用服务器当前时间。
    # 题面回放（17:40 取消、18:10 爽约判定）需要显式指定以保证规则判定确定性。
    occurred_at: datetime | None = None


# ---------- 维护 ----------

class MaintenanceCreate(BaseModel):
    connector_id: int
    kind: MaintenanceKind
    start_at: datetime
    planned_end_at: datetime
    effective_power_kw: float | None = None
    reason: str = ""
    idempotency_key: str = Field(min_length=8, max_length=64)


class MaintenanceRecover(BaseModel):
    ended_at: datetime
    idempotency_key: str = Field(min_length=8, max_length=64)


class MaintenanceOut(ORMModel):
    id: int
    connector_id: int
    kind: MaintenanceKind
    start_at: datetime
    planned_end_at: datetime
    ended_at: datetime | None
    effective_power_kw: DecimalNum | None
    reason: str


class ImpactItem(BaseModel):
    reservation_id: int
    ref: str
    status: ReservationStatus
    mode: ReservationMode
    connector_id: int | None
    decision: ImpactDecision
    reason: str
    overlap_start: datetime | None
    overlap_end: datetime | None


class MaintenanceImpactOut(BaseModel):
    maintenance: MaintenanceOut
    impacts: list[ImpactItem]


# ---------- 客服动作 ----------

class ServiceActionCreate(BaseModel):
    reservation_id: int
    kind: ServiceActionKind
    target_connector_id: int | None = None
    amount: float | None = None
    note: str = ""
    idempotency_key: str = Field(min_length=8, max_length=64)


# ---------- 收费规则 ----------

class FeeRuleOut(ORMModel):
    id: int
    version: str
    hold_amount: DecimalNum
    free_cancel_minutes: int
    no_show_grace_minutes: int
    active: bool
    note: str
    created_at: datetime


class FeeRuleCreate(BaseModel):
    # 不传版本号时由后端递增生成（v2、v3…）
    version: str | None = None
    hold_amount: float = Field(gt=0)
    free_cancel_minutes: int = Field(ge=0)
    no_show_grace_minutes: int = Field(ge=0)
    note: str = ""
    idempotency_key: str = Field(min_length=8, max_length=64)


# ---------- 模拟钱包 ----------

class WalletOut(ORMModel):
    id: int
    vehicle_id: int
    balance: DecimalNum
    held_amount: DecimalNum


class WalletTopUp(BaseModel):
    vehicle_id: int
    amount: float = Field(gt=0)


# ---------- 支付指令 / 回执 / 流水 / 人工复核 ----------

class PaymentEventOut(ORMModel):
    id: int
    event_id: str
    attempt_id: int | None
    reservation_id: int | None
    event_type: PaymentEventType
    gateway_reference: str | None
    amount: DecimalNum | None
    payload: str
    duplicate: bool
    processed: bool
    created_at: datetime


class PaymentAttemptOut(ORMModel):
    id: int
    reservation_id: int
    idempotency_key: str
    entry_type: LedgerEntryType
    amount: DecimalNum
    status: LedgerStatus
    parent_attempt_id: int | None
    gateway_reference: str | None
    last_error: str
    created_at: datetime
    updated_at: datetime
    events: list[PaymentEventOut] = []


class LedgerEntryOut(ORMModel):
    id: int
    reservation_id: int
    attempt_id: int | None
    entry_type: LedgerEntryType
    direction: LedgerDirection
    amount: DecimalNum
    status: LedgerStatus
    reason: str
    rule_version: str | None
    rule_snapshot: str
    detail: str
    created_at: datetime
    settled_at: datetime | None


class ManualReviewOut(ORMModel):
    id: int
    reservation_id: int
    attempt_id: int | None
    kind: ReviewKind
    status: ReviewStatus
    note: str
    resolution_note: str
    created_at: datetime
    resolved_at: datetime | None


class GatewayReceiptIn(BaseModel):
    """模拟渠道回执注入。event_id 相同即视为同一回执重发。"""
    event_id: str = Field(min_length=4, max_length=64)
    event_type: PaymentEventType
    # 优先按网关流水号匹配指令；也允许直接按预约 + 类型匹配最新一条待处理指令
    gateway_reference: str | None = None
    reservation_id: int | None = None
    amount: float | None = None
    payload: dict | None = None


class ReviewResolve(BaseModel):
    resolution_note: str = ""
    # 人工处理方式：重试网关指令 / 标记线下完成
    action: str = Field(pattern="^(RETRY|OFFLINE)$")
    idempotency_key: str = Field(min_length=8, max_length=64)


class FeeSummary(BaseModel):
    """单笔预约的占位费汇总：两种收款路线在同一规则下最终应收一致。"""
    reservation_id: int
    ref: str
    payment_mode: PaymentMode | None
    rule_version: str | None
    fee_decision: FeeDecision | None
    fee_exempt_reason: str
    # 最终应收净额（成功扣款 − 成功退款）；免收为 0
    net_due: float
    # 成功扣款合计（含直接扣款与捕获）
    captured_total: float
    # 成功退款合计
    refunded_total: float
    # 当前冻结中的授权金额
    held_total: float
    open_reviews: int
    ledger: list[LedgerEntryOut]


# ReservationOut 前向引用了本文件后定义的流水/指令/复核模型，此处统一重建
ReservationOut.model_rebuild()
