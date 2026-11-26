from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .enums import (
    FeeDecision,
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


class Base(DeclarativeBase):
    pass


class Vehicle(Base):
    __tablename__ = "vehicles"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    connector_type: Mapped[str] = mapped_column(String(16))
    max_power_kw: Mapped[float] = mapped_column(Numeric(6, 2))
    accessible: Mapped[bool] = mapped_column(Boolean, default=False)

    reservations: Mapped[list["Reservation"]] = relationship(back_populates="vehicle")


class Site(Base):
    __tablename__ = "sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    location: Mapped[str] = mapped_column(String(128))

    connectors: Mapped[list["Connector"]] = relationship(
        back_populates="site", cascade="all, delete-orphan"
    )


class Connector(Base):
    __tablename__ = "connectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"))
    code: Mapped[str] = mapped_column(String(16))
    connector_type: Mapped[str] = mapped_column(String(16))
    # 枪口额定/当前可用功率上限（kW）。维护降额通过维护窗口的 effective_power_kw 叠加
    rated_power_kw: Mapped[float] = mapped_column(Numeric(6, 2))
    accessible: Mapped[bool] = mapped_column(Boolean, default=False)
    position_note: Mapped[str] = mapped_column(String(255), default="")

    site: Mapped[Site] = relationship(back_populates="connectors")
    maintenance_windows: Mapped[list["MaintenanceWindow"]] = relationship(
        back_populates="connector", cascade="all, delete-orphan"
    )

    __table_args__ = (UniqueConstraint("site_id", "code", name="uq_connector_site_code"),)


class MaintenanceWindow(Base):
    """运营端记录的降额/停用/恢复生效时段。

    恢复 = 给此前的降额/停用窗口设置实际结束时刻（ended_at），
    窗口本身保留，作为历史审计与“按真实交集判断影响”的依据。
    """

    __tablename__ = "maintenance_windows"

    id: Mapped[int] = mapped_column(primary_key=True)
    connector_id: Mapped[int] = mapped_column(ForeignKey("connectors.id"))
    kind: Mapped[MaintenanceKind] = mapped_column(Enum(MaintenanceKind))
    start_at: Mapped[datetime] = mapped_column(DateTime)
    planned_end_at: Mapped[datetime] = mapped_column(DateTime)
    # 提前恢复时写入实际结束时刻；为空表示仍在生效
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 降额后的功率；停用窗口为空
    effective_power_kw: Mapped[float | None] = mapped_column(Numeric(6, 2), nullable=True)
    reason: Mapped[str] = mapped_column(String(255), default="")

    connector: Mapped[Connector] = relationship(back_populates="maintenance_windows")


class Reservation(Base):
    __tablename__ = "reservations"

    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(String(32), unique=True)
    vehicle_id: Mapped[int] = mapped_column(ForeignKey("vehicles.id"))
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id"))
    mode: Mapped[ReservationMode] = mapped_column(Enum(ReservationMode))
    status: Mapped[ReservationStatus] = mapped_column(
        Enum(ReservationStatus), default=ReservationStatus.CONFIRMED
    )
    start_at: Mapped[datetime] = mapped_column(DateTime)
    end_at: Mapped[datetime] = mapped_column(DateTime)
    min_power_kw: Mapped[float] = mapped_column(Numeric(6, 2))
    # 固定枪口模式：确认时锁定；资源池模式：确认时为空，到站分配
    connector_id: Mapped[int | None] = mapped_column(
        ForeignKey("connectors.id"), nullable=True
    )
    # 确认时的承诺快照（插头/功率/无障碍/锁定枪口或池名额），后续任何变化不得改写
    confirmation_snapshot: Mapped[str] = mapped_column(Text, default="{}")
    # ---------- 占位费（与充电电量无关） ----------
    # 种子/历史订单可能没有占位费流程，故 payment_mode 允许为空
    payment_mode: Mapped[PaymentMode | None] = mapped_column(
        Enum(PaymentMode), nullable=True
    )
    # 预约引用的是“确认生效时”的收费规则：版本号 + 完整规则快照，规则后续改版不影响本单
    fee_rule_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fee_rule_snapshot: Mapped[str] = mapped_column(Text, default="{}")
    # 业务事实驱动的费用结论；支付回执只推进流水状态，绝不覆盖该结论
    fee_decision: Mapped[FeeDecision | None] = mapped_column(
        Enum(FeeDecision), nullable=True
    )
    fee_exempt_reason: Mapped[str] = mapped_column(String(255), default="")
    fee_settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(), onupdate=lambda: datetime.now()
    )

    vehicle: Mapped[Vehicle] = relationship(back_populates="reservations", foreign_keys=[vehicle_id])
    connector: Mapped[Connector | None] = relationship(foreign_keys=[connector_id])
    events: Mapped[list["ReservationEvent"]] = relationship(
        back_populates="reservation",
        cascade="all, delete-orphan",
        order_by="ReservationEvent.id",
    )
    service_actions: Mapped[list["ServiceAction"]] = relationship(
        back_populates="reservation", cascade="all, delete-orphan"
    )
    ledger_entries: Mapped[list["LedgerEntry"]] = relationship(
        back_populates="reservation",
        cascade="all, delete-orphan",
        order_by="LedgerEntry.id",
    )
    payment_attempts: Mapped[list["PaymentAttempt"]] = relationship(
        back_populates="reservation",
        cascade="all, delete-orphan",
        order_by="PaymentAttempt.id",
    )
    reviews: Mapped[list["ManualReview"]] = relationship(
        back_populates="reservation",
        cascade="all, delete-orphan",
        order_by="ManualReview.id",
    )


class ReservationEvent(Base):
    """订单生命周期事件流，所有转换与维护影响均留痕。"""

    __tablename__ = "reservation_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    event_type: Mapped[str] = mapped_column(String(48))
    detail: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )

    reservation: Mapped[Reservation] = relationship(back_populates="events")


class ServiceAction(Base):
    """客服动作：替代枪口/费用调整必须指向当时的订单与设备状态。"""

    __tablename__ = "service_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    kind: Mapped[ServiceActionKind] = mapped_column(Enum(ServiceActionKind))
    # 动作发生时的订单状态与设备状态快照（只读留痕）
    order_status_at_action: Mapped[ReservationStatus] = mapped_column(Enum(ReservationStatus))
    connector_state_snapshot: Mapped[str] = mapped_column(Text, default="{}")
    target_connector_id: Mapped[int | None] = mapped_column(
        ForeignKey("connectors.id"), nullable=True
    )
    amount: Mapped[float | None] = mapped_column(Numeric(8, 2), nullable=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )

    reservation: Mapped[Reservation] = relationship(back_populates="service_actions")
    target_connector: Mapped[Connector | None] = relationship(foreign_keys=[target_connector_id])


class IdempotencyRecord(Base):
    """幂等键 -> 首次请求的响应内容；重复提交原样返回。"""

    __tablename__ = "idempotency_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    request_path: Mapped[str] = mapped_column(String(128))
    response_code: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )


class FeeRule(Base):
    """版本化占位费规则。预约确认时冻结当时生效版本的完整快照。

    规则只增不改：需要调整时新建版本，历史预约永远引用自己确认时的版本，
    客服界面据此展示“原收费依据”。
    """

    __tablename__ = "fee_rules"

    id: Mapped[int] = mapped_column(primary_key=True)
    version: Mapped[str] = mapped_column(String(16), unique=True)
    # 占位费金额（本题固定 5 元；放在规则内以便版本化）
    hold_amount: Mapped[float] = mapped_column(Numeric(8, 2))
    # 提前多少分钟取消免收
    free_cancel_minutes: Mapped[int] = mapped_column(Integer)
    # 开始后多少分钟未到场才构成爽约（宽限期）
    no_show_grace_minutes: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )


class MockWallet(Base):
    """模拟用户钱包：演示用资金账户，网关据此扣款/退款，不接真实支付。"""

    __tablename__ = "mock_wallets"

    id: Mapped[int] = mapped_column(primary_key=True)
    vehicle_id: Mapped[int] = mapped_column(ForeignKey("vehicles.id"), unique=True)
    balance: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    # 授权冻结中的总额（余额里仍含冻结部分，单独统计便于演示）
    held_amount: Mapped[float] = mapped_column(Numeric(10, 2), default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(), onupdate=lambda: datetime.now()
    )


class GatewayControl(Base):
    """模拟支付网关控制面（单行 id=1）。

    - auto_deliver=True：指令提交后网关同步回送成功回执（快乐路径）；
    - auto_deliver=False：指令停在 PENDING，由运营端手工注入回执，
      用于演示延迟、乱序、重复的渠道回调；
    - fail_next：下一条对应类型指令自动回送失败回执（逗号分隔，一次性消费），
      用于制造退款失败/扣款失败等需人工处理的场景。
    """

    __tablename__ = "gateway_control"

    id: Mapped[int] = mapped_column(primary_key=True)
    auto_deliver: Mapped[bool] = mapped_column(Boolean, default=True)
    fail_next: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(), onupdate=lambda: datetime.now()
    )


class PaymentAttempt(Base):
    """一次支付指令（授权/扣款/撤销/退款）及其渠道回执状态。

    同一业务动作只生成一条指令；渠道回执以 PaymentEvent 追加，
    重复回执按 event_id 幂等丢弃，绝不产生第二笔扣/退。
    """

    __tablename__ = "payment_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    # 业务幂等键：同一动作重放只会命中同一条指令
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    entry_type: Mapped[LedgerEntryType] = mapped_column(Enum(LedgerEntryType))
    amount: Mapped[float] = mapped_column(Numeric(8, 2))
    status: Mapped[LedgerStatus] = mapped_column(
        Enum(LedgerStatus), default=LedgerStatus.PENDING
    )
    # 关联的前置指令（捕获->授权、退款/撤销->原扣款/授权），用于乱序回执校验
    parent_attempt_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_attempts.id"), nullable=True
    )
    gateway_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(), onupdate=lambda: datetime.now()
    )

    reservation: Mapped[Reservation] = relationship(back_populates="payment_attempts")
    events: Mapped[list["PaymentEvent"]] = relationship(
        back_populates="attempt",
        cascade="all, delete-orphan",
        order_by="PaymentEvent.id",
    )
    ledger_entry: Mapped["LedgerEntry | None"] = relationship(
        back_populates="attempt", uselist=False
    )


class PaymentEvent(Base):
    """模拟支付渠道回执（webhook）。只追加；event_id 唯一保证重复投递幂等。"""

    __tablename__ = "payment_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 渠道侧回执号：同一回执重复到达时 event_id 相同
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    attempt_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_attempts.id"), nullable=True
    )
    reservation_id: Mapped[int | None] = mapped_column(
        ForeignKey("reservations.id"), nullable=True
    )
    event_type: Mapped[PaymentEventType] = mapped_column(Enum(PaymentEventType))
    gateway_reference: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[float | None] = mapped_column(Numeric(8, 2), nullable=True)
    payload: Mapped[str] = mapped_column(Text, default="{}")
    # 回执是否已被业务处理；重复回执落库但 duplicate=True，不再驱动任何状态变化
    duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    processed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )

    attempt: Mapped[PaymentAttempt | None] = relationship(back_populates="events")


class LedgerEntry(Base):
    """财务流水（只追加账本）。授权/扣款/撤销/退款分别成行，历史不可删除、不可改写。"""

    __tablename__ = "ledger_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    attempt_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_attempts.id"), nullable=True
    )
    entry_type: Mapped[LedgerEntryType] = mapped_column(Enum(LedgerEntryType))
    direction: Mapped[LedgerDirection] = mapped_column(Enum(LedgerDirection))
    amount: Mapped[float] = mapped_column(Numeric(8, 2))
    status: Mapped[LedgerStatus] = mapped_column(
        Enum(LedgerStatus), default=LedgerStatus.PENDING
    )
    # 触发该流水的业务事实（CONFIRMED/CANCELLED/NO_SHOW/FAULT_EXEMPT/SERVICE_FEE_ADJUSTMENT...）
    reason: Mapped[str] = mapped_column(String(64), default="")
    # 收费依据快照：规则版本 + 关键条款，客服更正时也原样保留原依据
    rule_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    rule_snapshot: Mapped[str] = mapped_column(Text, default="{}")
    detail: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )
    settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    reservation: Mapped[Reservation] = relationship(back_populates="ledger_entries")
    attempt: Mapped[PaymentAttempt | None] = relationship(back_populates="ledger_entry")


class ManualReview(Base):
    """人工处理队列：退款失败、扣款失败等不能自动闭环的问题。"""

    __tablename__ = "manual_reviews"

    id: Mapped[int] = mapped_column(primary_key=True)
    reservation_id: Mapped[int] = mapped_column(ForeignKey("reservations.id"))
    attempt_id: Mapped[int | None] = mapped_column(
        ForeignKey("payment_attempts.id"), nullable=True
    )
    kind: Mapped[ReviewKind] = mapped_column(Enum(ReviewKind))
    status: Mapped[ReviewStatus] = mapped_column(
        Enum(ReviewStatus), default=ReviewStatus.OPEN
    )
    note: Mapped[str] = mapped_column(String(255), default="")
    resolution_note: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    reservation: Mapped[Reservation] = relationship(back_populates="reviews")
