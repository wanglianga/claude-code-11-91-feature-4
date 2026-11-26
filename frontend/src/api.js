async function request(method, path, body) {
  const resp = await fetch(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const data = await resp.json().catch(() => ({}))
  if (!resp.ok) {
    // FastAPI 的 detail 可能是字符串或结构化对象
    const detail = data.detail
    const message =
      typeof detail === 'string'
        ? detail
        : detail?.message || JSON.stringify(detail || data)
    const err = new Error(message)
    err.status = resp.status
    err.detail = detail
    throw err
  }
  return data
}

export const api = {
  get: (p) => request('GET', p),
  post: (p, b) => request('POST', p, b),
}

export function newIdempotencyKey() {
  // 前端生成可读幂等键；重复提交时复用同一个键即可回放原结果
  return 'ui-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8)
}

export const STATUS_LABELS = {
  CONFIRMED: '已确认',
  ARRIVED: '已到站',
  CHARGING: '充电中（受保护）',
  COMPLETED: '已完成',
  CANCELLED: '已取消（已释放）',
  NO_SHOW: '迟到失约（已释放）',
  NEEDS_RESELECTION: '需改选',
  MANUAL_CONTACT: '需人工联系',
}

export const MODE_LABELS = {
  CONNECTOR: '固定枪口',
  POOL: '资源池',
}

export const IMPACT_LABELS = {
  UNCHANGED: '继续履约',
  NEEDS_RESELECTION: '进入改选',
  MANUAL_CONTACT: '人工联系',
  PROTECTED_CHARGING: '充电中受保护',
}

export const PAYMENT_MODE_LABELS = {
  CAPTURE_NOW: '确认即扣 5 元（免收时退款）',
  AUTHORIZE: '先授权冻结 5 元（爽约才捕获）',
}

export const FEE_DECISION_LABELS = {
  PENDING: '待结算',
  WAIVED_FREE_CANCEL: '免收·提前取消',
  WAIVED_FAULT: '免收·故障/改期',
  NO_SHOW_FEE_DUE: '爽约收费 5 元',
  LATE_CANCEL_FEE_DUE: '晚取消保留 5 元',
  FULFILLED: '免收·正常履约',
}

export const LEDGER_TYPE_LABELS = {
  AUTHORIZATION: '预授权冻结',
  CAPTURE: '捕获扣款',
  DIRECT_CHARGE: '直接扣款',
  VOID: '撤销授权',
  REFUND: '退款',
  REVERSAL: '失败冲正',
  MANUAL_ADJUSTMENT: '人工调整',
}

export const LEDGER_STATUS_LABELS = {
  PENDING: '待回执',
  SUCCEEDED: '成功',
  FAILED: '失败',
  REVERSED: '已冲正',
}

export function feeBadge(decision) {
  return {
    PENDING: 'warn',
    WAIVED_FREE_CANCEL: 'ok',
    WAIVED_FAULT: 'ok',
    FULFILLED: 'ok',
    NO_SHOW_FEE_DUE: 'bad',
    LATE_CANCEL_FEE_DUE: 'bad',
  }[decision] || 'muted'
}

export function ledgerStatusBadge(status) {
  return { PENDING: 'warn', SUCCEEDED: 'ok', FAILED: 'bad', REVERSED: 'muted' }[status] || 'muted'
}
