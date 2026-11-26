# 实训提醒效果月报供数接口

职校教务核对**短信（sms）**与**站内信（in_app）**实训提醒效果的供数服务。
FastAPI + SQLite，单容器 Docker Compose 启动；写入时增量维护配对与月报，
查询只读预计算表，不重扫原始日志。

另提供**按课次的短信试发核查**：教务把漏发、误发交发送方核对时，用版本化
匿名名单冻结核查口径，结果预计算、按版可查，改报与现行清单一起生效。

## 1. 业务规则

| 规则 | 实现 |
| --- | --- |
| 每条记录带记录号、匿名学员号、课次、UTC 秒；提醒另带渠道 | `source_records` 表，`record_id` 主键 |
| 同一学员同一课次只用**首次签到** | `ts ASC, record_id ASC LIMIT 1` |
| 归给签到前 **7 天内（含恰好 7 天前）最后一条提醒**，同一学员同一课次 | `ts BETWEEN checkin-7d AND checkin`，`ts DESC, record_id DESC LIMIT 1` |
| 同类记录同秒按记录号升序 | 记录号按文本字典序；首次签到取升序第一条，最后提醒取降序第一条 |
| 按提醒的 **UTC 发送月**（`YYYY-MM`）+ 渠道汇总 | 月界用 `calendar.timegm` 按 UTC 计算 |
| 批量补报/更正/撤销，批内重号整批拒收 | `POST /v1/records/batch`，409 拒收 |
| 只重算受影响学员课次；跨月/跨渠道移动扣回旧数 | 受影响 (学员,课次) 配对重建 + 受影响 (月,渠道) 整格重建 |
| 来源记录、配对、月报一起生效，失败保留原状 | 单事务 `BEGIN IMMEDIATE`，异常回滚 |
| 查询不重扫原始日志 | 月报读 `monthly_report`，配对读 `pairings` |

月报指标（每个 `月 + 渠道` 一格）：

- `reminders_sent`：该 UTC 月该渠道发送的提醒条数
- `attributed_count`：归因到该格提醒的不同学员课次数（与配对数一致）
- `pairing_ids`：提醒与签到的配对编号列表（`pairings.id`，升序）

## 2. 启动

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务在 http://localhost:8000 ，SQLite 数据在 named volume reminder-data
# 交互式文档：http://localhost:8000/docs
# 核查 API 一键演示（新库上跑完整建版/计算/启用/改报/换版流程）：
# bash examples/verification-demo.sh
```

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
export REMINDER_DB_PATH=/tmp/reminders.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 3. API

### 3.1 批量补报 / 更正 / 撤销

`POST /v1/records/batch`，请求体为指令数组，一个事务内整批生效或整批拒收。

| 字段 | 说明 |
| --- | --- |
| `op` | `insert`（补报）/ `update`（更正）/ `delete`（撤销） |
| `record_type` | `reminder` / `checkin`，记录类型不可更改 |
| `record_id` | 记录号，1-64 位字母数字及 `._:-`，全库唯一 |
| `student_id` / `session_id` / `ts` | insert、update 必填；delete 可省略 |
| `channel` | reminder 必填 `sms`/`in_app`；checkin 不允许携带 |

- 批内 `record_id` 重复 → `409` 整批拒收
- insert 撞号、update/delete 记录不存在、类型不符 → `409` 整批拒收
- 字段缺失/非法 → `422`，请求体不合法同样不会落库

### 3.2 月报查询

`GET /v1/reports/monthly?month=2024-10[&channel=sms]`

- `month` 必填，格式 `YYYY-MM`（UTC 月）；`channel` 可选，不传返回该月全部渠道
- 无数据的格返回零值（`reminders_sent=0, attributed_count=0, pairing_ids=[]`）

### 3.3 配对明细（核对用）

`GET /v1/pairings[?month=2024-10][&channel=sms][&student_id=stu1001]`

### 3.4 按课次短信核查（版本化名单）

短信试发结束后，按课次把**漏发**（短信组学员窗内无短信发送记录）、
**误发**（静默组学员收到短信，或名单外学员收到短信）交发送方核对。
每个课次维护严格递增的核查版号，每版冻结自己的 UTC 窗口与学员名单；
每人只归 `sms`（短信组）或 `silent`（静默组），名单重复整单 422。

核查版状态机：`building`（已登记，计算中/待计算）→ `active`（现行，至多一版）
→ `superseded`（被新版取代，结果行永久保留、只读可查）。

| API | 说明 |
| --- | --- |
| `POST /v1/verifications/{session_id}/versions` | 登记新版（building）：递增版号、`window_start`/`window_end`（UTC 秒，**含起不含止**）、名单；只写名单不扫日志。版号非严格递增 → 409 |
| `POST /v1/verifications/{session_id}/versions/{version}/compute` | 计算 building 版。窗内短信扫描在**写事务外**完成，写事务内只置换结果；扫描期间有改报入库则按数据版号自动重算（有界重试，耗尽返回 409，无半成品） |
| `POST /v1/verifications/{session_id}/versions/{version}/activate` | 启用新版。结果落后于最新改报时先重算再启用；低版号不能覆盖已启用的高版号（409）；重复启用现行版幂等；未计算先启用 → 409 |
| `GET /v1/verifications/{session_id}/result` | 现行版核查结果（无现行版 → 404） |
| `GET /v1/verifications/{session_id}/versions/{version}/result` | 指定版结果（含 building / superseded 旧版） |
| `GET /v1/verifications/{session_id}/versions` | 列课次全部版本与状态、名单人数、数据版号 |

结果三个列表分开，全部读预计算表（`verification_missing` /
`verification_hits`），**不重扫原始日志**：

- `missing_sms`：短信组、窗内未见短信发送记录的学员号（升序）
- `silent_records`：静默组学员在窗内的短信记录号（误发，升序）
- `outside_records`：名单外学员在窗内的短信记录号（误发，升序）

核查口径与一致性保证：

- 全局数据版 `data_seq` 每批改报在同一写事务内 +1；现行版结果在该事务内
  **按受影响学员增量维护**（索引点查，不重扫全课提醒），与改报一起生效，
  补报/更正/撤销不用等新版算完；整批拒收时数据版与结果均不变
- building 版不做增量维护，启用前若 `data_seq` 落后则强制重算，
  **新版一启用就包含启用前已入库的全部变动**
- 换版的全课扫描只在写事务外进行，写事务内只改版本状态；换版失败仅回滚
  短事务，现行名单保留，期间已入库改报照旧
- 旧版被取代后结果冻结（后续改报不再改写），算新版期间旧版照常可查
- 站内信（in_app）与窗外短信（含恰好等于 `window_end` 的记录）不参与核查

## 4. 可直接试跑的请求

以下时间戳均为 UTC 秒：`1727740800` = 2024-10-01 00:00:00Z。

```bash
# 1) 补报：同一学员课次两条提醒 + 一条签到（签到在 10-04，两条提醒均在 7 天内）
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"r-sms-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727740800,"channel":"sms"},
  {"op":"insert","record_type":"reminder","record_id":"r-app-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727913600,"channel":"in_app"},
  {"op":"insert","record_type":"checkin","record_id":"c-001",
   "student_id":"stu1001","session_id":"ses204","ts":1728000000}
]'

# 2) 查 10 月月报（全渠道）：站内信 1 发送 1 归因，短信 1 发送 0 归因
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10"

# 3) 查配对明细：归因到最后一条提醒 r-app-001
curl -s "http://localhost:8000/v1/pairings?month=2024-10"

# 4) 批内重号 -> 整批拒收（HTTP 409，库不变）
curl -s -i -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"dup",
   "student_id":"s","session_id":"x","ts":1727740800,"channel":"sms"},
  {"op":"insert","record_type":"checkin","record_id":"dup",
   "student_id":"s","session_id":"x","ts":1727741000}
]'

# 5) 撤销站内信提醒 -> 归因回落到 7 天内最后剩余的短信提醒
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"delete","record_type":"reminder","record_id":"r-app-001"}
]'
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10"

# 6) 更正：把短信提醒移到 9-28（签到前 2 天），归因从 10 月扣回、移入 9 月
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"update","record_type":"reminder","record_id":"r-sms-001",
   "student_id":"stu1001","session_id":"ses204","ts":1727481600,"channel":"sms"}
]'
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-09&channel=sms"
curl -s "http://localhost:8000/v1/reports/monthly?month=2024-10&channel=sms"
```

### 4.1 按课次短信核查（建版 → 计算 → 启用 → 查询 → 改报 → 换版）

窗口 `1727740800`（2024-10-01T00:00Z，含）至 `1728604800`（2024-10-11T00:00Z，不含）。

```bash
# 0) 试发数据：stu1 正常收到短信；stu3 是静默组却收到短信（误发）；
#    stux 不在名单内却收到短信（误发）；stu2 只有站内信 -> 短信漏发
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"sms-1",
   "student_id":"stu1","session_id":"ses204","ts":1727827200,"channel":"sms"},
  {"op":"insert","record_type":"reminder","record_id":"sms-2",
   "student_id":"stu3","session_id":"ses204","ts":1727913600,"channel":"sms"},
  {"op":"insert","record_type":"reminder","record_id":"sms-3",
   "student_id":"stux","session_id":"ses204","ts":1728000000,"channel":"sms"},
  {"op":"insert","record_type":"reminder","record_id":"app-1",
   "student_id":"stu2","session_id":"ses204","ts":1727827200,"channel":"in_app"}
]'

# 1) 登记核查版 v1（building，不扫日志）
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions \
  -H 'Content-Type: application/json' -d '{
  "session_id":"ses204","version":1,
  "window_start":1727740800,"window_end":1728604800,
  "roster":[
    {"student_id":"stu1","group":"sms"},
    {"student_id":"stu2","group":"sms"},
    {"student_id":"stu3","group":"silent"},
    {"student_id":"stu4","group":"silent"}
  ]}'

# 2) 计算 v1（事务外扫描；返回漏发/静默组误发/名单外误发三个列表）
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions/1/compute

# 3) 启用 v1（首个现行版，previous_active_version 为 null）
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions/1/activate

# 4) 查现行结果：missing_sms=["stu2"], silent_records=["sms-2"], outside_records=["sms-3"]
curl -s http://localhost:8000/v1/verifications/ses204/result

# 5) 改报与现行清单一起生效：给 stu2 补发短信后，漏发立即清空，无需等新版
curl -s -X POST http://localhost:8000/v1/records/batch \
  -H 'Content-Type: application/json' -d '[
  {"op":"insert","record_type":"reminder","record_id":"sms-4",
   "student_id":"stu2","session_id":"ses204","ts":1728086400,"channel":"sms"}
]'
curl -s http://localhost:8000/v1/verifications/ses204/result

# 6) 登记并计算 v2；计算期间 v1 结果照常可查
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions \
  -H 'Content-Type: application/json' -d '{
  "session_id":"ses204","version":2,
  "window_start":1727740800,"window_end":1728604800,
  "roster":[
    {"student_id":"stu1","group":"sms"},
    {"student_id":"stu2","group":"sms"},
    {"student_id":"stu3","group":"silent"},
    {"student_id":"stu4","group":"silent"}
  ]}'
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions/2/compute
curl -s http://localhost:8000/v1/verifications/ses204/versions/1/result

# 7) 启用 v2：若计算后又有改报入库，接口自动重算后再切换
curl -s -X POST http://localhost:8000/v1/verifications/ses204/versions/2/activate

# 8) 低版号不能覆盖已启用的高版号 -> 409，现行名单不变
curl -s -i -X POST http://localhost:8000/v1/verifications/ses204/versions/1/activate

# 9) 版本历史与旧版结果（旧版已 superseded 且冻结）
curl -s http://localhost:8000/v1/verifications/ses204/versions
```

## 5. 自测

```bash
pip install httpx pytest
pytest tests/ -v
```

34 个用例覆盖：

- 原月报链路 15 个：基础归因、最后提醒胜出、7 天边界（含恰好 7 天）、首次签到
  与同秒排序、无提醒不配对、批内重号/撞号/缺号/类型不符整批拒收、空批次、
  跨月跨渠道扣回、级联撤销、纯提醒撤销的发送数扣回、字段校验、全渠道查询、
  多学员课次独立计数
- 短信核查 19 个：建版/计算/启用/查询全链路、窗口含起不含止与排序、
  查询只读预计算表（删空来源表结果不变）、请求校验、版号严格递增、
  状态机冲突（未算先启用/重复计算/重启用已取代版）、低版号不能覆盖高版号、
  算新版期间旧版可查、补报/更正/撤销/跨课次移动的增量维护、整批拒收不影响
  核查结果、计算后改报启用时自动重算、换版失败保留现行版且改报照旧、
  扫描与改报真实交错的重算重试、换版与改报多线程并发、重试耗尽保护及
  耗尽后可重试成功、新版名单重新分组、旧版取代后冻结

## 6. 存储与增量重算设计

- `source_records`：来源记录（提醒/签到），只在写入路径与受影响课次重算时按索引访问
- `pairings`：预计算配对，`checkin_record` 唯一约束保证一个学员课次至多一条配对
- `monthly_report`：预计算月报，主键 `(report_month, channel)`，`pairing_ids` 存逗号分隔编号
- `kv_meta`：全局数据版 `data_seq`，每批改报在写事务内 +1，是核查结果新鲜度的唯一判据
- `verification_versions`：核查版（building/active/superseded），部分唯一索引保证
  同一课次至多一个 active；`verification_roster` 为版本化名单
- `verification_missing` / `verification_hits`：预计算核查结果，查询只读这两张表

写入一批时：

1. 事务外先查批内重号；事务内 `BEGIN IMMEDIATE` 预校验撞号/缺号/类型
2. 圈定受影响 `(学员,课次)`（记录旧归属 + 载荷新归属）并记下**旧配对格与旧提醒格**
   （删除/更正提醒后原格发送数需要扣回，必须在写入前收集）
3. 收集受影响课次**现行核查版**的窗内旧短信（索引点查），并推进 `data_seq`
4. 落来源记录（delete 先解配对外键）
5. 仅对受影响课次删除旧配对并按规则重新归因
6. 同一事务内增量维护现行核查版：只重判受影响学员的漏发与受影响记录号的分组，
   不扫全课；building/superseded 版不触碰
7. 汇总写入后实际涉及的提醒格、新配对格与第 2 步记下的旧格，逐格整表重建月报
   —— 旧格重建即把移走的发送数/归因数/配对编号自然扣回
8. 全部成功才 commit；任一异常 rollback，库保留原状

核查换版（compute / activate）：

1. 全课次窗内短信扫描走**独立只读连接**（WAL 快照），不开写事务、不拿写锁
2. 扫描结果连同快照 `data_seq` 进入短写事务置换预计算行；版号不一致即判定
   快照过期，整体重算重试（最多 10 次），保证不丢扫描期间入库的改报
3. activate 的写事务只做状态翻转与高版号校验；低版号覆盖请求在事务内外双重拦截
4. 重试耗尽返回 409：不产生半成品、现行版不动、已入库改报不受影响，停滞后可重试

并发：进程内写锁串行化所有写事务，SQLite 开 WAL + busy_timeout，读写互不阻塞。

## 7. 完工说明（已实现 / 已验证 / 未做）

### 已实现

- 提醒/签到接收，记录号、匿名学员号、课次、UTC 秒、提醒渠道完整落库
- 首次签到、签到前 7 天内最后提醒归因、同秒按记录号排序（文本字典序）
- 按提醒 UTC 发送月 + 渠道的发送数、归因课次数、配对编号月报
- 按记录号批量 insert/update/delete，批内重号及各类冲突整批拒收
- 增量重算：只动受影响学员课次与月-渠道格；跨月/跨渠道移动自动扣回旧数
- 单事务原子性；月报/配对查询只读预计算表；WAL + 写锁支持并发读
- **按课次短信核查**：递增版号 + UTC 含起不含止窗口 + 短信组/静默组名单；
  漏发学员、静默组误发记录号、名单外误发记录号三个列表分开
- 核查结果预计算、查询不重扫日志；现行版随每批改报在同事务内增量生效；
  building 版启用前强制对齐最新数据版；旧版取代后冻结且永久可查
- 换版扫描只在写事务外进行，写事务内仅状态翻转；快照过期有界重算重试，
  低版号覆盖高版号在事务内外双重拦截，失败保留现行名单与已入库改报
- Dockerfile、docker-compose（named volume 持久化、healthcheck）、OpenAPI 文档

### 已验证

- `pytest` 34/34 通过，连跑 3 轮无 flaky（含真实线程的换版/改报并发用例）
- 真实 uvicorn 进程 + curl 端到端冒烟：建版/计算/启用/查询、改报实时生效、
  计算后改报启用自动重算、低版号 409、状态机冲突 409、旧版可查均符合预期
- `EXPLAIN QUERY PLAN` 核实：写事务内核查维护全部为索引 SEARCH，无全表扫描；
  全课扫描只出现在 compute 的只读连接上
- 并发压测（脉冲式改报与连续换版交错，120 批改报）：零错误、现行版唯一、
  漏发结果与独立重算一致、`data_seq` 与批次数相等；持续高压耗尽重试预算时
  返回 409 且库状态完好，停滞后重试成功
- 月报/配对原有 15 个测试零改动通过，接口行为保持原样
- compose YAML 语法校验通过（见下）
- 自测过程中发现并修复四个真实缺陷：①首批数据的月报格未被收集导致月报缺失；
  ②纯提醒撤销时旧提醒格未重算导致发送数未扣回；③换版后改报仍改写已取代
  旧版的结果行（已加 active 二次确认，旧版取代即冻结）；④换版重算重试后
  `previous_active_version` 残留错误值（改为提交后回库读取）

### 还没做完 / 已知边界

- 本环境无 Docker daemon，`docker compose up` 未在本机实际拉起，仅做了
  YAML 语法校验；镜像内流程与本地 uvicorn 一致，需在有 Docker 的环境复跑一次
- 配对编号为 SQLite 自增 id，课次重算后编号可能变化（月报里的 `pairing_ids`
  始终与当前 `pairings` 表一致）；如需稳定编号可改为业务哈希键
- 未做鉴权/限流、分页（pairings 全量返回）与多实例部署（单卷 SQLite 仅支持单写者）
- 月报只保留被触碰过的格，未出现过的月-渠道查询时返回空列表而非零值行
- 若改报持续以高于重算速度的频率不停写入，compute/activate 会在 10 次重试后
  返回 409（保护写事务不被长扫描拖住）；写入停滞后原样重试即可成功
- 核查只看短信（sms）渠道，站内信不参与；同一学员窗内多条短信只影响误发
  记录号列表，漏发按学员去重
