import enum


class ConnectorType(str, enum.Enum):
    CCS = "CCS"
    CHADEMO = "CHAdeMO"
    GBT = "GBT"


class MaintenanceKind(str, enum.Enum):
    DERATE = "DERATE"          # 降额：枪口可用但功率下调
    OUTAGE = "OUTAGE"          # 停用：窗口内完全不可用


class ReservationMode(str, enum.Enum):
    CONNECTOR = "CONNECTOR"    # 固定枪口：确认即锁定具体枪口
    POOL = "POOL"              # 资源池：只承诺名额，到站再分配枪口


class ReservationStatus(str, enum.Enum):
    CONFIRMED = "CONFIRMED"                    # 已确认，持有容量
    ARRIVED = "ARRIVED"                        # 已到站（池模式此时分配枪口）
    CHARGING = "CHARGING"                      # 充电中，预约管理不可直接释放
    COMPLETED = "COMPLETED"                    # 已完成
    CANCELLED = "CANCELLED"                    # 已取消，释放容量
    NO_SHOW = "NO_SHOW"                        # 迟到失约，释放容量
    NEEDS_RESELECTION = "NEEDS_RESELECTION"    # 维护影响：需改选
    MANUAL_CONTACT = "MANUAL_CONTACT"          # 维护影响：需人工联系


# 仍持有服务容量、会在容量计算中占位的状态
HOLDING_STATUSES = (
    ReservationStatus.CONFIRMED,
    ReservationStatus.ARRIVED,
    ReservationStatus.CHARGING,
)


class ServiceActionKind(str, enum.Enum):
    ALTERNATIVE_CONNECTOR = "ALTERNATIVE_CONNECTOR"  # 客服指定替代枪口
    FEE_ADJUSTMENT = "FEE_ADJUSTMENT"                # 费用调整
    NOTE = "NOTE"                                    # 人工联系备注
    SITE_RESCHEDULE = "SITE_RESCHEDULE"              # 站点主动改期（免罚事由）


class PaymentMode(str, enum.Enum):
    """占位费的两种收款路线，同一收费规则下最终应收额一致。"""
    CAPTURE_NOW = "CAPTURE_NOW"  # 确认即实扣 5 元，符合免收条件再退款
    AUTHORIZE = "AUTHORIZE"      # 先授权冻结 5 元，爽约成立才捕获，免收则撤销


class LedgerDirection(str, enum.Enum):
    DEBIT = "DEBIT"    # 资金正向：用户 -> 平台（授权/扣款/退款失败冲正）
    CREDIT = "CREDIT"  # 资金反向：平台 -> 用户（撤销/退款/扣款失败冲正）


class LedgerEntryType(str, enum.Enum):
    """财务流水类型：预授权、扣款、撤销、退款分别独立留痕，只追加不改写。"""
    AUTHORIZATION = "AUTHORIZATION"      # 预授权冻结（AUTHORIZE 路线）
    CAPTURE = "CAPTURE"                  # 扣款捕获（AUTHORIZE 路线爽约后捕获）
    DIRECT_CHARGE = "DIRECT_CHARGE"      # 直接扣款（CAPTURE_NOW 路线确认即扣）
    VOID = "VOID"                        # 撤销授权（释放冻结，无资金移动）
    REFUND = "REFUND"                    # 退款（已扣款资金退回）
    REVERSAL = "REVERSAL"                # 失败冲正（模拟网关失败时的反向纠偏流水）
    MANUAL_ADJUSTMENT = "MANUAL_ADJUSTMENT"  # 客服人工费用更正（只追加）


class LedgerStatus(str, enum.Enum):
    PENDING = "PENDING"        # 指令已生成，等待网关回执
    SUCCEEDED = "SUCCEEDED"    # 网关确认成功
    FAILED = "FAILED"          # 网关确认失败，进入人工处理
    REVERSED = "REVERSED"      # 已被反向流水冲正（仅失败指令的终态标注）


class PaymentEventType(str, enum.Enum):
    """支付渠道回执类型（模拟网关 -> 平台），回执可能重复或乱序到达。"""
    AUTH_SUCCESS = "AUTH_SUCCESS"
    AUTH_FAILED = "AUTH_FAILED"
    CAPTURE_SUCCESS = "CAPTURE_SUCCESS"
    CAPTURE_FAILED = "CAPTURE_FAILED"
    CHARGE_SUCCESS = "CHARGE_SUCCESS"
    CHARGE_FAILED = "CHARGE_FAILED"
    VOID_SUCCESS = "VOID_SUCCESS"
    VOID_FAILED = "VOID_FAILED"
    REFUND_SUCCESS = "REFUND_SUCCESS"
    REFUND_FAILED = "REFUND_FAILED"


class FeeDecision(str, enum.Enum):
    """预约维度的占位费结论，由业务事实驱动，不由支付回执覆盖。"""
    PENDING = "PENDING"              # 尚未到结算时点
    WAIVED_FREE_CANCEL = "WAIVED_FREE_CANCEL"  # 提前 30 分钟取消，免收
    WAIVED_FAULT = "WAIVED_FAULT"    # 设备故障/站点主动改期，免罚
    NO_SHOW_FEE_DUE = "NO_SHOW_FEE_DUE"        # 爽约事实成立，应收 5 元
    LATE_CANCEL_FEE_DUE = "LATE_CANCEL_FEE_DUE"  # 不足 30 分钟取消，保留已收 5 元
    FULFILLED = "FULFILLED"          # 正常履约（到站/充电/完成），免收占位费


class ReviewKind(str, enum.Enum):
    REFUND_FAILED = "REFUND_FAILED"          # 退款失败，需人工重试或线下退回
    CAPTURE_FAILED = "CAPTURE_FAILED"        # 爽约扣款失败，需人工追收
    CHARGE_FAILED = "CHARGE_FAILED"          # 确认即扣失败，需人工处理
    AUTH_FAILED = "AUTH_FAILED"              # 预授权失败，冻结未成立
    VOID_FAILED = "VOID_FAILED"              # 撤销授权失败，冻结未释放
    AUTH_EXPIRY_RISK = "AUTH_EXPIRY_RISK"    # 授权可能在预约期间失效


class ReviewStatus(str, enum.Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"


class ImpactDecision(str, enum.Enum):
    UNCHANGED = "UNCHANGED"                      # 仍能履约，订单不动
    NEEDS_RESELECTION = "NEEDS_RESELECTION"      # 进入改选
    MANUAL_CONTACT = "MANUAL_CONTACT"            # 已到站，人工联系
    PROTECTED_CHARGING = "PROTECTED_CHARGING"    # 充电中，受保护不可释放
