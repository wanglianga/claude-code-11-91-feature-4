<template>
  <div class="grid two">
    <!-- 左：维护操作 -->
    <section class="stack">
      <div class="panel">
        <h2>① 降额 / 停用维护窗口</h2>
        <label class="field">
          <span>枪口</span>
          <select v-model="mw.connector_id">
            <template v-for="s in sites" :key="s.id">
              <option v-for="c in s.connectors" :key="c.id" :value="c.id">
                {{ s.name }} · {{ c.code }}（{{ c.connector_type }} / {{ c.rated_power_kw }}kW{{ c.accessible ? ' / 无障碍' : '' }}）
              </option>
            </template>
          </select>
        </label>
        <div class="row">
          <label class="field">
            <span>类型</span>
            <select v-model="mw.kind">
              <option value="DERATE">降额（仍可用，功率下调）</option>
              <option value="OUTAGE">停用（窗口内不可用）</option>
            </select>
          </label>
          <label class="field" v-if="mw.kind === 'DERATE'">
            <span>降额后功率 kW</span>
            <input type="number" v-model.number="mw.effective_power_kw" />
          </label>
        </div>
        <div class="row">
          <label class="field">
            <span>生效开始</span>
            <input type="datetime-local" v-model="mw.start_at" />
          </label>
          <label class="field">
            <span>计划结束</span>
            <input type="datetime-local" v-model="mw.planned_end_at" />
          </label>
        </div>
        <label class="field">
          <span>原因</span>
          <input v-model="mw.reason" placeholder="如：模块高温降额 / 紧急检修" />
        </label>
        <button @click="openMaintenance">提交并评估受影响预约</button>

        <div v-if="notice" :class="['notice', notice.kind]" style="margin-top:12px">
          {{ notice.text }}
        </div>

        <div v-if="lastImpact" style="margin-top:14px">
          <h3>本次维护影响判定（按真实时间交集）</h3>
          <p class="muted" v-if="!lastImpact.impacts.length">
            没有与维护时段重叠的在途预约——已结束的预约不会被撤销。
          </p>
          <table v-else>
            <thead><tr><th>订单</th><th>交集</th><th>判定</th><th>原因</th></tr></thead>
            <tbody>
              <tr v-for="i in lastImpact.impacts" :key="i.reservation_id">
                <td class="mono">{{ i.ref }}<br />
                  <span class="badge info">{{ MODE_LABELS[i.mode] }}</span></td>
                <td class="mono">{{ fmt(i.overlap_start) }}–{{ fmt(i.overlap_end) }}</td>
                <td><span :class="['badge', impactBadge(i.decision)]">{{ IMPACT_LABELS[i.decision] }}</span></td>
                <td class="muted" style="max-width:320px">{{ i.reason }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <div class="panel">
        <h2>② 恢复设备（不改写历史确认）</h2>
        <table v-if="activeWindows.length">
          <thead><tr><th>#</th><th>枪口</th><th>窗口</th><th>恢复时刻</th><th></th></tr></thead>
          <tbody>
            <tr v-for="w in activeWindows" :key="w.id">
              <td>{{ w.id }}</td>
              <td>{{ gunCode(w.connector_id) }} · {{ w.kind === 'DERATE' ? `降额 ${w.effective_power_kw}kW` : '停用' }}</td>
              <td class="mono">{{ fmt(w.start_at) }}–{{ fmt(w.planned_end_at) }}</td>
              <td><input type="datetime-local" v-model="recoverAt[w.id]" /></td>
              <td><button class="small secondary" @click="recover(w)">恢复</button></td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">当前没有生效中的维护窗口。</p>
      </div>
    </section>

    <!-- 右：预约与客服动作 -->
    <section class="stack">
      <div class="panel">
        <h2>③ 在途预约与维护状态</h2>
        <table>
          <thead>
            <tr><th>订单</th><th>状态</th><th>时间窗</th><th>枪/池</th><th>占位费结论</th><th>事件流</th></tr>
          </thead>
          <tbody>
            <tr v-for="r in reservations" :key="r.id">
              <td class="mono">{{ r.ref }}<br /><span class="muted">≥{{ r.min_power_kw }}kW</span></td>
              <td><span :class="['badge', statusBadge(r.status)]">{{ STATUS_LABELS[r.status] }}</span></td>
              <td class="mono">{{ fmt(r.start_at) }}–{{ fmt(r.end_at) }}</td>
              <td>
                <span v-if="r.connector_id">{{ gunCode(r.connector_id) }}</span>
                <span v-else class="muted">池名额</span>
              </td>
              <td>
                <div v-if="r.payment_mode">
                  <div class="muted" style="font-size:11px">
                    {{ PAYMENT_MODE_LABELS[r.payment_mode] }} · 规则 {{ r.fee_rule_version }}
                  </div>
                  <span :class="['badge', feeBadge(r.fee_decision)]">
                    {{ FEE_DECISION_LABELS[r.fee_decision] || r.fee_decision }}
                  </span>
                  <div v-if="openReviewCount(r)" class="badge bad" style="margin-top:3px">
                    {{ openReviewCount(r) }} 笔待人工
                  </div>
                  <details>
                    <summary>流水 {{ r.ledger_entries.length }} · 原收费依据</summary>
                    <table class="mini">
                      <thead><tr><th>类型</th><th>金额</th><th>状态</th><th>事实/依据</th></tr></thead>
                      <tbody>
                        <tr v-for="l in r.ledger_entries" :key="l.id">
                          <td>{{ LEDGER_TYPE_LABELS[l.entry_type] || l.entry_type }}</td>
                          <td class="mono">¥{{ l.amount }}</td>
                          <td><span :class="['badge', ledgerStatusBadge(l.status)]">
                            {{ LEDGER_STATUS_LABELS[l.status] || l.status }}
                          </span></td>
                          <td class="muted" style="font-size:11px">{{ l.rule_version }} · {{ l.reason }}</td>
                        </tr>
                      </tbody>
                    </table>
                    <details>
                      <summary>规则版本 {{ r.fee_rule_version }} 完整条款</summary>
                      <pre class="mono" style="white-space:pre-wrap">{{ pretty(r.fee_rule_snapshot) }}</pre>
                    </details>
                  </details>
                </div>
                <span v-else class="muted">无占位费</span>
              </td>
              <td>
                <details>
                  <summary>{{ r.events.length }} 条</summary>
                  <ul class="timeline">
                    <li v-for="e in r.events" :key="e.id">
                      <strong>{{ e.event_type }}</strong>
                      <pre class="mono" style="white-space:pre-wrap">{{ pretty(e.detail) }}</pre>
                    </li>
                  </ul>
                </details>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div class="panel">
        <h2>④ 客服处置（指向当时订单与设备状态）</h2>
        <div class="row">
          <label class="field">
            <span>预约</span>
            <select v-model="svc.reservation_id">
              <option v-for="r in reservations" :key="r.id" :value="r.id">
                {{ r.ref }} — {{ STATUS_LABELS[r.status] }}
              </option>
            </select>
          </label>
          <label class="field">
            <span>动作类型</span>
            <select v-model="svc.kind">
              <option value="ALTERNATIVE_CONNECTOR">替代枪口</option>
              <option value="FEE_ADJUSTMENT">费用调整（负=补偿，只追加流水）</option>
              <option value="SITE_RESCHEDULE">站点主动改期（免罚）</option>
              <option value="NOTE">备注</option>
            </select>
          </label>
        </div>
        <div class="row">
          <label class="field" v-if="svc.kind === 'ALTERNATIVE_CONNECTOR'">
            <span>目标枪口</span>
            <select v-model="svc.target_connector_id">
              <template v-for="s in sites" :key="s.id">
                <option v-for="c in s.connectors" :key="c.id" :value="c.id">
                  {{ c.code }}（{{ c.connector_type }} / {{ c.rated_power_kw }}kW{{ c.accessible ? ' / 无障碍' : '' }}）
                </option>
              </template>
            </select>
          </label>
          <label class="field" v-if="svc.kind === 'FEE_ADJUSTMENT'">
            <span>金额</span>
            <input type="number" step="0.01" v-model.number="svc.amount" />
          </label>
        </div>
        <label class="field">
          <span>说明</span>
          <input v-model="svc.note" />
        </label>
        <button @click="submitService">提交客服动作</button>
        <p class="muted">
          动作会固化当时的订单状态与枪口维护快照；充电中的会话不能迁移，恢复设备也不会回滚历史。
        </p>
      </div>

      <div class="panel">
        <h2>⑤ 维护窗口台账</h2>
        <table>
          <thead><tr><th>#</th><th>枪口</th><th>类型</th><th>计划窗口</th><th>实际恢复</th><th>原因</th></tr></thead>
          <tbody>
            <tr v-for="w in windows" :key="w.id">
              <td>{{ w.id }}</td>
              <td>{{ gunCode(w.connector_id) }}</td>
              <td>{{ w.kind === 'DERATE' ? `降额 ${w.effective_power_kw}kW` : '停用' }}</td>
              <td class="mono">{{ fmt(w.start_at) }}–{{ fmt(w.planned_end_at) }}</td>
              <td class="mono">{{ w.ended_at ? fmt(w.ended_at) : '—' }}</td>
              <td class="muted">{{ w.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>

      <!-- ⑥ 模拟支付网关控制台 -->
      <div class="panel">
        <h2>⑥ 模拟支付网关（不接真实扣款）</h2>
        <div class="row">
          <label class="field">
            <span>回执模式</span>
            <select v-model="gateway.auto_deliver">
              <option :value="true">自动送达成功回执（快乐路径）</option>
              <option :value="false">手动送达（指令停留“待回执”，用于演示延迟/乱序）</option>
            </select>
          </label>
          <label class="field">
            <span>下条失败指令类型（一次性，逗号分隔）</span>
            <input v-model="gateway.fail_next" placeholder="如 REFUND 或 CAPTURE,REFUND" />
          </label>
        </div>
        <button class="secondary" @click="saveGateway">保存网关设置</button>

        <h3>手工注入渠道回执（同 event_id 重发=重复事件，幂等忽略）</h3>
        <div class="row">
          <label class="field"><span>预约 ID</span>
            <input type="number" v-model.number="receipt.reservation_id" /></label>
          <label class="field"><span>回执类型</span>
            <select v-model="receipt.event_type">
              <option>AUTH_SUCCESS</option><option>AUTH_FAILED</option>
              <option>CHARGE_SUCCESS</option><option>CHARGE_FAILED</option>
              <option>CAPTURE_SUCCESS</option><option>CAPTURE_FAILED</option>
              <option>VOID_SUCCESS</option><option>VOID_FAILED</option>
              <option>REFUND_SUCCESS</option><option>REFUND_FAILED</option>
            </select>
          </label>
        </div>
        <div class="row">
          <label class="field"><span>渠道回执号 event_id</span>
            <input v-model="receipt.event_id" /></label>
          <label class="field"><span>网关流水号（可空，按预约+类型匹配待处理指令）</span>
            <input v-model="receipt.gateway_reference" /></label>
        </div>
        <button @click="injectReceipt">注入回执</button>
        <button class="ghost" @click="redeliverReceipt">用相同 event_id 再投一次（验证幂等）</button>

        <h3>支付指令（含待回执/失败）</h3>
        <table v-if="attempts.length">
          <thead><tr><th>#</th><th>订单</th><th>类型</th><th>金额</th><th>状态</th><th>网关流水号</th><th></th></tr></thead>
          <tbody>
            <tr v-for="a in attempts" :key="a.id">
              <td>{{ a.id }}</td>
              <td class="mono">{{ refOf(a.reservation_id) }}</td>
              <td>{{ LEDGER_TYPE_LABELS[a.entry_type] || a.entry_type }}</td>
              <td class="mono">¥{{ a.amount }}</td>
              <td><span :class="['badge', ledgerStatusBadge(a.status)]">
                {{ LEDGER_STATUS_LABELS[a.status] || a.status }}</span></td>
              <td class="mono" style="font-size:11px">{{ a.gateway_reference }}</td>
              <td>
                <button v-if="a.status === 'PENDING'" class="small secondary"
                  @click="quickReceipt(a, true)">送成功</button>
                <button v-if="a.status === 'PENDING'" class="small ghost"
                  @click="quickReceipt(a, false)">送失败</button>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">暂无支付指令。</p>

        <h3>渠道回执台账（重复事件标红）</h3>
        <table v-if="receipts.length">
          <thead><tr><th>event_id</th><th>类型</th><th>订单</th><th>重复</th><th>已处理</th></tr></thead>
          <tbody>
            <tr v-for="e in receipts" :key="e.id">
              <td class="mono" style="font-size:11px">{{ e.event_id }}</td>
              <td>{{ e.event_type }}</td>
              <td class="mono">{{ e.reservation_id }}</td>
              <td><span :class="['badge', e.duplicate ? 'bad' : 'muted']">
                {{ e.duplicate ? '重复已忽略' : '首次' }}</span></td>
              <td>{{ e.processed ? '是' : '否' }}</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">暂无回执。</p>
      </div>

      <!-- ⑦ 人工复核队列 -->
      <div class="panel">
        <h2>⑦ 人工处理队列（退款/扣款失败等）</h2>
        <table v-if="reviews.length">
          <thead><tr><th>#</th><th>订单</th><th>类型</th><th>状态</th><th>说明</th><th>处理</th></tr></thead>
          <tbody>
            <tr v-for="rv in reviews" :key="rv.id">
              <td>{{ rv.id }}</td>
              <td class="mono">{{ refOf(rv.reservation_id) }}</td>
              <td>{{ rv.kind }}</td>
              <td><span :class="['badge', rv.status === 'OPEN' ? 'bad' : 'ok']">
                {{ rv.status === 'OPEN' ? '待处理' : '已处理' }}</span></td>
              <td class="muted" style="max-width:220px">{{ rv.note }}<br />{{ rv.resolution_note }}</td>
              <td v-if="rv.status === 'OPEN'">
                <button class="small secondary" @click="resolveReview(rv, 'RETRY')">重试网关</button>
                <button class="small ghost" @click="resolveReview(rv, 'OFFLINE')">线下处理</button>
              </td>
              <td v-else class="muted">已闭环</td>
            </tr>
          </tbody>
        </table>
        <p v-else class="muted">没有待人工处理的事项。</p>
      </div>

      <!-- ⑧ 收费规则版本台账 -->
      <div class="panel">
        <h2>⑧ 收费规则版本（只增不改，历史订单引用确认时版本）</h2>
        <table v-if="rules.length">
          <thead><tr><th>版本</th><th>占位费</th><th>免费取消</th><th>爽约宽限</th><th>生效</th><th>说明</th></tr></thead>
          <tbody>
            <tr v-for="rule in rules" :key="rule.id">
              <td class="mono">{{ rule.version }}</td>
              <td>¥{{ rule.hold_amount }}</td>
              <td>提前 {{ rule.free_cancel_minutes }} 分钟</td>
              <td>{{ rule.no_show_grace_minutes }} 分钟</td>
              <td><span :class="['badge', rule.active ? 'ok' : 'muted']">
                {{ rule.active ? '生效中' : '已停用' }}</span></td>
              <td class="muted">{{ rule.note }}</td>
            </tr>
          </tbody>
        </table>
        <h3>发布新版本</h3>
        <div class="row">
          <label class="field"><span>占位费金额</span>
            <input type="number" step="0.01" v-model.number="newRule.hold_amount" /></label>
          <label class="field"><span>免费取消(分钟)</span>
            <input type="number" v-model.number="newRule.free_cancel_minutes" /></label>
          <label class="field"><span>爽约宽限(分钟)</span>
            <input type="number" v-model.number="newRule.no_show_grace_minutes" /></label>
        </div>
        <label class="field"><span>说明</span><input v-model="newRule.note" /></label>
        <button class="secondary" @click="createRule">发布规则新版本</button>
      </div>

      <!-- ⑨ 模拟钱包 -->
      <div class="panel">
        <h2>⑨ 模拟钱包余额 / 冻结</h2>
        <table v-if="wallets.length">
          <thead><tr><th>车辆</th><th>余额</th><th>冻结中</th><th>充值</th><th></th></tr></thead>
          <tbody>
            <tr v-for="w in wallets" :key="w.id">
              <td>V{{ w.vehicle_id }}</td>
              <td class="mono">¥{{ w.balance }}</td>
              <td class="mono">¥{{ w.held_amount }}</td>
              <td><input type="number" step="1" v-model.number="topup[w.vehicle_id]" /></td>
              <td><button class="small" @click="doTopUp(w)">充值</button></td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref, computed } from 'vue'
import {
  api, IMPACT_LABELS, MODE_LABELS, newIdempotencyKey, STATUS_LABELS,
  PAYMENT_MODE_LABELS, FEE_DECISION_LABELS,
  LEDGER_TYPE_LABELS, LEDGER_STATUS_LABELS, feeBadge, ledgerStatusBadge,
} from '../api.js'

const sites = ref([])
const reservations = ref([])
const windows = ref([])
const lastImpact = ref(null)
const notice = ref(null)
const recoverAt = reactive({})

// 支付网关 / 财务
const gateway = reactive({ auto_deliver: true, fail_next: '' })
const attempts = ref([])
const receipts = ref([])
const reviews = ref([])
const rules = ref([])
const wallets = ref([])
const topup = reactive({})
const receipt = reactive({
  reservation_id: null, event_type: 'CHARGE_SUCCESS',
  event_id: '', gateway_reference: '',
})
const newRule = reactive({
  hold_amount: 5, free_cancel_minutes: 30, no_show_grace_minutes: 10, note: '',
})

const mw = reactive({
  connector_id: 2,
  kind: 'DERATE',
  start_at: '2026-11-27T18:10',
  planned_end_at: '2026-11-27T19:00',
  effective_power_kw: 60,
  reason: '模块高温降额',
})
const svc = reactive({
  reservation_id: null,
  kind: 'ALTERNATIVE_CONNECTOR',
  target_connector_id: 3,
  amount: -20,
  note: '',
})

const activeWindows = computed(() => windows.value.filter((w) => !w.ended_at))

onMounted(loadAll)

async function loadAll() {
  sites.value = await api.get('/api/sites')
  reservations.value = await api.get('/api/reservations')
  windows.value = await api.get('/api/maintenance')
  attempts.value = await api.get('/api/payments/attempts')
  receipts.value = await api.get('/api/payments/receipts')
  reviews.value = await api.get('/api/payments/reviews')
  rules.value = await api.get('/api/payments/rules')
  wallets.value = await api.get('/api/payments/wallets')
  const ctrl = await api.get('/api/payments/control')
  gateway.auto_deliver = ctrl.auto_deliver
  gateway.fail_next = ctrl.fail_next
  for (const w of windows.value) {
    if (!recoverAt[w.id]) recoverAt[w.id] = w.planned_end_at.slice(0, 16)
  }
  if (!svc.reservation_id && reservations.value.length) {
    svc.reservation_id = reservations.value[0].id
  }
  if (!receipt.reservation_id && reservations.value.length) {
    receipt.reservation_id = reservations.value[0].id
  }
}

async function saveGateway() {
  notice.value = null
  try {
    await api.put('/api/payments/control', {
      auto_deliver: gateway.auto_deliver, fail_next: gateway.fail_next,
    })
    notice.value = { kind: 'ok', text: '网关设置已保存' }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

function _receiptType(entryType, success) {
  const map = {
    AUTHORIZATION: ['AUTH_SUCCESS', 'AUTH_FAILED'],
    DIRECT_CHARGE: ['CHARGE_SUCCESS', 'CHARGE_FAILED'],
    CAPTURE: ['CAPTURE_SUCCESS', 'CAPTURE_FAILED'],
    VOID: ['VOID_SUCCESS', 'VOID_FAILED'],
    REFUND: ['REFUND_SUCCESS', 'REFUND_FAILED'],
  }
  return map[entryType][success ? 0 : 1]
}

async function quickReceipt(a, success) {
  notice.value = null
  try {
    const eventId = `UI-${a.gateway_reference}-${success ? 'OK' : 'FAIL'}`
    const r = await api.post('/api/payments/receipts', {
      event_id: eventId,
      event_type: _receiptType(a.entry_type, success),
      gateway_reference: a.gateway_reference,
      reservation_id: a.reservation_id,
      amount: Number(a.amount),
      payload: { source: 'ops-console' },
    })
    notice.value = r.duplicate
      ? { kind: 'warn', text: '该回执已处理过（重复事件，幂等忽略）' }
      : { kind: 'ok', text: `回执已${success ? '成功' : '失败'}处理` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function injectReceipt() {
  notice.value = null
  try {
    if (!receipt.event_id) receipt.event_id = `UI-EVT-${Date.now().toString(36)}`
    const r = await api.post('/api/payments/receipts', {
      event_id: receipt.event_id,
      event_type: receipt.event_type,
      gateway_reference: receipt.gateway_reference || null,
      reservation_id: receipt.reservation_id,
      payload: { source: 'ops-manual' },
    })
    notice.value = r.duplicate
      ? { kind: 'warn', text: '重复回执已幂等忽略，未产生新扣/退' }
      : { kind: 'ok', text: '回执已处理' }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function redeliverReceipt() {
  // 复用相同 event_id 再投一次，验证重复事件幂等
  await injectReceipt()
}

async function resolveReview(rv, action) {
  notice.value = null
  try {
    await api.post(`/api/payments/reviews/${rv.id}/resolve`, {
      action,
      resolution_note: action === 'RETRY' ? '运营端人工重试网关' : '运营端登记线下处理',
      idempotency_key: newIdempotencyKey(),
    })
    notice.value = { kind: 'ok', text: `复核单 #${rv.id} 已${action === 'RETRY' ? '重试' : '线下闭环'}` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function createRule() {
  notice.value = null
  try {
    await api.post('/api/payments/rules', {
      ...newRule, idempotency_key: newIdempotencyKey(),
    })
    notice.value = { kind: 'ok', text: '规则新版本已发布并生效，历史订单仍引用各自确认时的版本' }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function doTopUp(w) {
  notice.value = null
  try {
    const amount = Number(topup[w.vehicle_id] || 0)
    if (amount <= 0) throw new Error('充值金额必须为正')
    await api.post('/api/payments/wallets/top-up', {
      vehicle_id: w.vehicle_id, amount,
    })
    notice.value = { kind: 'ok', text: `V${w.vehicle_id} 已充值 ${amount} 元` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

function refOf(reservationId) {
  const r = reservations.value.find((x) => x.id === reservationId)
  return r ? r.ref : `#${reservationId}`
}
function openReviewCount(r) {
  return (r.reviews || []).filter((x) => x.status === 'OPEN').length
}

async function openMaintenance() {
  notice.value = null
  try {
    const body = {
      connector_id: mw.connector_id,
      kind: mw.kind,
      start_at: mw.start_at + ':00',
      planned_end_at: mw.planned_end_at + ':00',
      effective_power_kw: mw.kind === 'DERATE' ? mw.effective_power_kw : null,
      reason: mw.reason,
      idempotency_key: newIdempotencyKey(),
    }
    lastImpact.value = await api.post('/api/operations/maintenance', body)
    notice.value = { kind: 'ok', text: `维护窗口 #${lastImpact.value.maintenance.id} 已生效，影响判定见下表` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function recover(w) {
  notice.value = null
  try {
    await api.post(`/api/operations/maintenance/${w.id}/recover`, {
      ended_at: (recoverAt[w.id] || w.planned_end_at.slice(0, 16)) + ':00',
      idempotency_key: newIdempotencyKey(),
    })
    notice.value = { kind: 'info', text: `窗口 #${w.id} 已恢复；历史确认快照与订单状态不会被自动改写` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

async function submitService() {
  notice.value = null
  try {
    const body = {
      reservation_id: svc.reservation_id,
      kind: svc.kind,
      target_connector_id: svc.kind === 'ALTERNATIVE_CONNECTOR' ? svc.target_connector_id : null,
      amount: svc.kind === 'FEE_ADJUSTMENT' ? svc.amount : null,
      note: svc.note,
      idempotency_key: newIdempotencyKey(),
    }
    const a = await api.post('/api/operations/service-actions', body)
    notice.value = { kind: 'ok', text: `客服动作 #${a.id} 已记录并固化当时设备状态` }
    await loadAll()
  } catch (e) {
    notice.value = { kind: 'bad', text: e.message }
  }
}

function gunCode(id) {
  for (const s of sites.value) {
    const c = s.connectors.find((x) => x.id === id)
    if (c) return c.code
  }
  return '#' + id
}
function fmt(t) { return t ? t.replace('T', ' ').slice(5, 16) : '' }
function pretty(s) {
  try { return JSON.stringify(JSON.parse(s), null, 2) } catch { return s }
}
function statusBadge(s) {
  return {
    CONFIRMED: 'ok', ARRIVED: 'info', CHARGING: 'warn', COMPLETED: 'muted',
    CANCELLED: 'muted', NO_SHOW: 'muted',
    NEEDS_RESELECTION: 'bad', MANUAL_CONTACT: 'bad',
  }[s] || 'muted'
}
function impactBadge(d) {
  return {
    UNCHANGED: 'ok', NEEDS_RESELECTION: 'bad',
    MANUAL_CONTACT: 'warn', PROTECTED_CHARGING: 'warn',
  }[d] || 'muted'
}
</script>
