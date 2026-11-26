# 充电预约演示系统（Vue 3 + FastAPI + PostgreSQL）

司机按「站点 + 时间窗 + 停留时长 + 最低功率」预约充电，运营方维护枪口并评估对既有预约的影响。
系统同时支持两种预约粒度，并以同一套容量数据给出可核验结论：

- **固定枪口（CONNECTOR）**：确认时锁定一支兼容枪口，位置承诺直观；枪口故障时需迁移订单。
- **资源池（POOL）**：只承诺一个满足插头/功率/无障碍条件的站点名额，到站再分配枪口；
  以「池内同时可履约的枪口数」限制订单，绝不会因为两支枪各自「空闲」就把同一份容量卖两次。

系统还内置一套**与充电电量无关的占位费流程**（模拟支付网关，不接真实扣款）：
每笔预约在确认时冻结当时生效的收费规则版本与完整条款，取消、到站、爽约、设备故障、
站点改期等**业务事实**驱动费用结论；预授权、扣款、撤销、退款分别写入只追加的财务流水，
支付渠道回执的重复与乱序不会覆盖业务结论，也不会重复扣退。

## 占位费规则（v1，确认时冻结，规则改版只增新版本）

- 占位费 **5 元**；
- **提前 30 分钟（含）以上取消免收**；不足 30 分钟取消则保留已收 5 元；
- 开始后**超过 10 分钟宽限期仍未到场**，爽约事实才成立，可收 5 元爽约费；
- **设备故障或站点主动改期不得罚款**；即使爽约候选先生成，稍晚到达的故障回执也会
  阻止/撤销尚未结算闭环的处罚。

两种收款路线在同一规则下最终应收额完全一致：

| 路线 | 确认时 | 免收时 | 爽约成立时 | 取舍 |
| --- | --- | --- | --- | --- |
| `CAPTURE_NOW` 确认即扣 | 立即实扣 5 元 | 追加退款 | 保留已扣 5 元 | 用户立刻看到实扣；退款等待/失败需人工处理 |
| `AUTHORIZE` 先授权 | 仅冻结 5 元额度 | 撤销授权（VOID） | 才捕获（CAPTURE）5 元 | 免收无需退款；但占用额度，依赖授权在预约期内持续有效 |


## 一、目录结构

```
.
├── docker-compose.yml          # 一键启动 db + backend + frontend
├── backend/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── e2e_check.sh            # 题面场景手工 E2E（16 项检查）
│   ├── app/
│   │   ├── main.py             # FastAPI 入口（含 /docs Swagger UI）
│   │   ├── models.py           # 车辆/站点/枪口/维护窗口/预约/事件/客服动作/幂等记录
│   │   ├── enums.py
│   │   ├── schemas.py
│   │   ├── deps.py             # 幂等端点（事务咨询锁 + 首次响应留存与回放）
│   │   ├── seed.py             # 东站 A/B/C/D 四枪 + 规则 v1 + 模拟钱包等样例数据
│   │   ├── bootstrap.py        # 容器启动：建表，空库才灌种子（可重复执行）
│   │   ├── services/
│   │   │   ├── capacity.py     # 时间切片容量引擎（两种粒度共用）
│   │   │   ├── reservation.py  # 确认/取消/迟到/到站/开始充电 状态机（接入占位费）
│   │   │   ├── maintenance.py  # 降额/停用/恢复 + 影响判定 + 故障免罚 + 客服动作
│   │   │   ├── fees.py         # 收费规则快照与判定（30 分钟免收/10 分钟宽限/故障免罚）
│   │   │   ├── payments.py     # 模拟支付网关、指令/流水/回执幂等与乱序纠偏、人工复核
│   │   │   └── events.py       # 预约事件流写入（避免服务间循环导入）
│   │   └── routers/            # resources / search / reservations / operations / payments
│   ├── tests/test_scenarios.py # 20 个既有 pytest 场景用例
│   ├── tests/test_fees.py      # 20 个占位费 pytest 场景（P1/P2/P3 双路线、幂等、乱序、免罚）
│   ├── e2e_check.sh            # 题面容量/状态机手工 E2E（16 项检查）
│   └── e2e_fees_check.py       # 占位费真实 HTTP 回放（33 项检查）
└── frontend/
    ├── Dockerfile              # 多阶段构建：vite build → nginx 静态托管 + API 代理
    ├── nginx.conf
    └── src/
        ├── views/DriverView.vue       # 司机端
        └── views/OperationsView.vue   # 运营端
```

## 二、一键启动（Docker，推荐）

前置：本机已安装 Docker 与 Docker Compose。

```bash
docker compose up --build
```

启动后：

| 服务 | 地址 |
| --- | --- |
| 前端（司机端/运营端两个页签） | http://localhost:8080 |
| 后端 API | http://localhost:8000 |
| Swagger UI（接口文档） | http://localhost:8000/docs |
| PostgreSQL | localhost:5432，库/用户/密码均为 `ccdev` |

后端容器启动时会自动建表，并**仅在空库时**灌入样例数据；重复重启不会清空已有数据。
需要恢复初始演示数据时：

```bash
docker compose exec backend python -m app.seed
```

停止并清理数据卷：

```bash
docker compose down -v
```

## 三、本地开发启动（不使用 Docker）

容器内已预装 Python 3.12 / Node 22 / PostgreSQL 18，下面的命令也适用于普通开发机
（自行准备一个可连接的 PostgreSQL 即可）。

### 1. 后端

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# 指向你的 PostgreSQL，默认 postgresql+psycopg://ccdev:ccdev@127.0.0.1:5432/ccdev
export DATABASE_URL="postgresql+psycopg://用户:密码@主机:5432/库名"
.venv/bin/python -m app.seed           # 重置并灌入样例数据
.venv/bin/uvicorn app.main:app --reload --port 8000
```

### 2. 前端

```bash
cd frontend
npm install
npm run dev      # http://localhost:8080，/api 已代理到 127.0.0.1:8000
```

## 四、测试数据与「账号」说明

本演示系统不设登录认证（无账号体系），打开页面即可操作，预置数据如下，
相当于固定的测试入口：

- **站点**：东站充电站（id=1），四支枪口
  - **A**：CCS / 120kW / 无障碍 —— 已被有效预约 `R-SEEDA01` 在周五 18:00–18:30 占用
  - **B**：CCS / 120kW / 无障碍 —— 18:00–18:10 唯一剩余的 90kW 合格容量
  - **C**：CCS / **60kW** / 普通车位 —— 功率不足
  - **D**：**CHAdeMO** / 120kW —— 与 CCS 车辆接口不兼容
- **车辆**：
  - V1：CCS / 120kW（持有 A 枪预约的车主）
  - V2：CCS / **最大受电仅 60kW**
  - V3：CCS / 100kW / **有无障碍接入要求**
  - V4：CCS / 150kW（发起 90kW 请求的第二位车主）
- 所有演示时间固定在 **2026-11-27（周五）**，前端表单已预填 18:00。

## 五、本题验证方式（均已实际执行）

### 1. 后端单元/场景测试：40 项全部通过

```bash
cd backend
.venv/bin/python -m pytest tests/ -q
# 结果：40 passed
```

- `test_scenarios.py`（20 项）：候选与限制原因、搜索不产生订单、两种粒度并发争抢、
  成功/失败幂等回放、18:10 降额真实交集、取消释放、迟到、池模式到站分配、
  充电会话保护、客服替代枪口/费用调整快照、恢复不改写历史、无障碍约束。
- `test_fees.py`（20 项）：P1/P2/P3 在两种收款路线下的回放、双路线最终应收一致、
  提前取消免收退款/撤销、晚取消保留、宽限期内禁止判爽约、故障先到/迟到两种免罚、
  重复回执幂等、业务幂等键重放不产生第二指令、乱序成功回执自动纠偏、
  退款失败人工复核（重试/线下）、规则版本冻结、站点改期免罚、客服更正只追加流水。

### 2. 容量/状态机 E2E：16 项检查全部通过

```bash
cd backend
.venv/bin/python -m app.seed
.venv/bin/uvicorn app.main:app --port 8000 &
bash e2e_check.sh
# 结果：通过 16 项，失败 0 项
```

覆盖：候选限制原因、资源池名额、两种粒度并发一赢一拒、幂等重放、18:10 降额真实交集、
降额后 90kW 被拒而 60kW 可用、池模式并发限量、充电会话受保护。

### 3. 占位费题面回放 E2E：33 项检查全部通过

```bash
cd backend
.venv/bin/python -m app.seed
.venv/bin/uvicorn app.main:app --port 8000 &
.venv/bin/python e2e_fees_check.py
# 结果：通过 33 项，失败 0 项
```

该脚本通过真实 HTTP 对模拟支付网关回放题面三笔预约（两种收款路线各跑一遍）：

1. **P1（晚取消）**：开始前 20 分钟取消，不足 30 分钟免费时限，两种路线最终应收都为 **5 元**；
   对照提前 50 分钟取消则免收、净额 **0 元**（确认即扣路线退款、授权路线撤销）。
2. **P2（故障免罚）**：开始后 10 分钟未到场先生成 `NO_SHOW_FEE_DUE` 爽约候选，
   随后录入开始后 5 分钟的枪口故障，迟到故障把结论改判 `WAIVED_FAULT`，
   已扣款自动退款 / 冻结撤销，净额收敛 **0 元**；故障先到的情形同样免罚。
3. **P3（重复回执）**：手动网关下同一 `event_id` 的扣款成功回执重发，
   第二次被标记 `duplicate` 且钱包余额不再变化，**只扣一次**。
4. 另核验：免收结论先行、成功扣款回执乱序晚到时自动补退款；退款失败进入人工队列，
   网关恢复后重试闭环；发布规则 v2 后历史订单仍引用 v1 的 5 元条款。

### 4. 前端构建与手工验证

```bash
cd frontend
npm install
npm run build     # 实测：vite build 成功，无编译错误
npm run dev       # 本地开发，http://localhost:8080
```

- 司机端：选择收款方式（确认即扣 / 先授权），确认后在订单上查看费用结论、规则版本、
  财务流水（授权/扣款/撤销/退款分列）、原收费依据快照与待人工处理提示；
- 运营端：模拟网关控制台（切换自动/手动回执、失败注入、按 `event_id` 手工注入与重发）、
  支付指令的“送成功/送失败”、渠道回执台账（重复事件标红）、人工复核处理、
  收费规则版本台账与发布、模拟钱包余额/冻结。

> 说明：交付环境的沙箱内没有 Docker 守护进程，因此一键启动（`docker compose up --build`）
> 未在本机实跑；但已用容器内同款运行时（Python 3.12 / Node 22 / PostgreSQL 18）完成
> 后端真实 HTTP、全量 pytest、前端生产构建的等价验证，且未引入新依赖、未改动 Dockerfile/compose 结构。

## 六、关键设计与约束的落实

- **候选搜索不构成订单**：`POST /api/search` 为纯只读；真正占用容量只发生在确认事务里。
- **事务内重算 + 并发安全**：确认先取站点级 `pg_advisory_xact_lock`，
  在同一事务内重新计算所有重叠切片后落单；并发请求被串行化，同一份能力不可能卖两次。
- **池容量不重复售卖**：每个时间切片统计「合格且未锁定的枪数 − 在途池预约数」，
  全程取最小值作为可确认名额。
- **幂等**：每个写操作携带 `idempotency_key`；首次请求（含 409 业务失败）的响应码与
  响应体被持久化，重复提交原样返回，同键不同参数返回 409。
- **状态机**：`CONFIRMED → ARRIVED → CHARGING → COMPLETED`，
  以及 `CANCELLED / NO_SHOW`（释放容量）、`NEEDS_RESELECTION / MANUAL_CONTACT`
  （维护影响）；非法转换返回 409。池模式在「到站」时才分配具体枪口。
- **维护按真实交集判定**：维护窗口与预约按半开区间求交集，交集为空则完全不影响；
  整晚订单遇到中途降额时，已履约区间与待履约区间在原因中分别说明。
  仍满足车辆需求的订单继续履约，不满足的进入改选/人工联系。
- **充电会话保护**：`CHARGING` 订单不能被取消、不能被客服替代枪口流程迁移，
  维护只会给出 `PROTECTED_CHARGING` 判定。
- **历史不可改写**：确认时写入承诺快照（枪号/功率/池名额），之后降额、恢复、
  迁移都不会修改它；客服动作固化当时的订单状态与原枪/目标枪设备快照；
  设备恢复只结束维护窗口并追加 `DEVICE_RECOVERED` 事件，不自动回滚订单状态。
- **历史不可改写（占位费）**：每笔预约确认时写入 `fee_rule_version` + `fee_rule_snapshot`，
  规则改版只新增版本，历史订单永远按自己确认时的条款复算；财务流水 `ledger_entries` 只追加，
  客服更正只新增 `MANUAL_ADJUSTMENT` 流水并保留原规则依据，不删除任何已成功扣款的历史。

## 七、占位费接口与数据模型

### 主要接口（前缀 `/api/payments`）

| 方法/路径 | 作用 |
| --- | --- |
| `GET /rules` · `POST /rules` | 收费规则版本台账 / 发布新版本（旧版本置为停用，历史订单快照不变） |
| `GET /wallets` · `POST /wallets/top-up` | 模拟用户钱包余额与授权冻结 |
| `GET /control` · `PUT /control` | 模拟网关控制面：自动/手动回执、下条失败指令类型（一次性消费） |
| `POST /receipts` · `GET /receipts` | 注入渠道回执（按 `event_id` 幂等，重发标记 `duplicate`）/ 回执台账 |
| `GET /attempts` · `GET /ledger` | 支付指令（授权/扣款/捕获/撤销/退款）/ 只追加财务流水 |
| `GET /reviews` · `POST /reviews/{id}/resolve` | 人工复核队列 / 重试网关或登记线下处理 |
| `GET /reservations/{id}/fee-summary` | 单预约费用汇总：净额、捕获、退款、冻结、原规则版本 |

预约写接口（`/api/reservations`、`/api/operations/...`）扩展：

- 确认请求新增 `payment_mode`（`CAPTURE_NOW` / `AUTHORIZE`）；
- 状态转换请求新增可选 `occurred_at`，用于按题面时钟（17:40 取消、18:10 爽约判定）确定性回放；
- 客服动作新增 `SITE_RESCHEDULE`（站点主动改期，免罚事由），`FEE_ADJUSTMENT` 只追加流水。

### 数据模型要点

- `fee_rules`：版本化规则（占位费金额、免费取消分钟、爽约宽限分钟、是否生效）；
- `payment_attempts`：每条支付指令一条，带业务幂等键与网关流水号，重放命中同一指令；
- `payment_events`：渠道回执只追加，`event_id` 唯一约束保证重复事件不产生二次资金动作；
- `ledger_entries`：授权/扣款/捕获/撤销/退款/冲正/人工调整各自成行，状态随回执推进；
- `manual_reviews`：退款/扣款/授权/撤销失败的人工处理队列；
- `mock_wallets` / `gateway_control`：模拟资金账户与网关行为开关，全程不接真实支付。

### 为什么回执不会“覆盖”预约状态

- 费用结论 `fee_decision` 只由取消、到站、爽约、故障、改期等**业务事实**推进；
  支付回执只更新支付指令与流水的 `status`，不写费用结论。
- 回执**重复**：相同 `event_id` 落库但标记 `duplicate`，不再次驱动钱包变动。
- 回执**乱序/迟到**：指令已终态则回执只留痕不改账；若免收结论先成立、成功扣款回执晚到，
  入账后立即自动追加反向流水（确认即扣路线退款、授权路线撤销/补退后退款），净额仍收敛到规则值。
- 迟到的**故障回执**会拦截尚未结算闭环的爽约处罚（包括仍处于待回执的捕获指令）。

