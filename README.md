# 跨校巡回课酬结算服务（coursepay）

乡村学校临时共用巡回教师。甲方把一名教师某个已约定的时间段让给乙方（借调），
乙方可用其中一部分，未用的部分在甲方许可下再让给丙方（转借）。本服务把排好的
借调与实际课堂结成双方确认的课酬单，并提供输入、两校确认、按校读取课酬与争议的
JSON HTTP 接口。数据落在 SQLite，进程重启后继续结算。

## 运行

```bash
python3 -m coursepay.app 8080 data/coursepay.db
# 或：
PORT=8080 COURSEPAY_DB=data/coursepay.db python3 -m coursepay.app
HOST=0.0.0.0 python3 -m coursepay.app   # 允许外部访问
```

无第三方依赖，仅用 Python 3.11 标准库。

## 规则（与实现对应）

### 时间来源与收款方
- **home**：教师本校、且本人已约定的课时覆盖该分钟。本校本职授课不产生跨校课酬。
- **loan**：借调 A→B 覆盖该分钟的约定时段。收款方恒为最早让出时间的甲校 A，
  即使时间再转借到丙校。
- **re_loan**：借调 A→B 中乙校实际未用的部分，经甲校许可后让给丙校；收款方仍是 A。
  丙校只能使用「甲校时段 - 乙校已用分钟」的剩余部分，越界分钟按 `RE_LOAN_OVERLAP` 阻止。

### 计价
- 按**授课事件所在校**（事件发生时的校）与**业务发生时间**选价目表，
  以整数「分/分钟」计，事件跨价目表边界时自动分段。
- 缺价目表时为 `NO_PRICE_TABLE` 争议，不产生金额。

### 撤回（recall）
- 借调撤回只需让出方（A）同意；转借撤回需根让出方（A）与持有方（C）**双方**同意，
  因此丙校仅「预留」的尾段可被双方同意后调回。
- 撤回从撤回请求时刻起生效：已在上课（请求前已开始）的分钟仍计酬，
  请求之后的分钟被撤回，见 `RECALLED` 阻止原因。
- 撤回父借调同样使其转借尾段失效。

### 连排接棒 / 临时替课 / 双占
- 同一课堂可由多人接棒（`handoffs`），各按实际分钟、按各自的时间来源付给
  最早让出那段教师时间的学校。
- 临时代课（`substitutions`）：替入教师的可支配时间与欠款来源按**其自己的**借调链确认。
- 同一教师同一分钟只能实际上一处；多份记录冲突时按记录先后，较早者保留实际分钟，
  较晚者按分钟给出 `DOUBLE_BOOKING` 阻止原因及精确分钟。
- 无合法时间来源的分钟给出 `NO_TIME_SOURCE`。

### 补录与更正
- 补录/更正（`corrections`、新增 `sessions`）可更正实际教师、地点或换班界点。
- 结算截止（close）前，待审课酬单随实际事实更新（`refresh` 或在确认时重算）。
- 关账后原单冻结；变化只产生指向该单的**差额单**（adjustment），
  差额相对同一收款/付款校、同一窗口的全部已关账金额计算，
  因此改回原记录时既不会重复付款，也不会遗漏已经清偿的差额（差额会再冲回）。

## 接口

输入：`POST /schools` `POST /teachers` `POST /lessons` `POST /loans` `POST /re-loans`
`POST /approvals` `POST /recalls` `POST /sessions` `POST /handoffs`
`POST /substitutions` `POST /corrections` `POST /price-tables`

课酬单（双方确认）：
- `POST /slips/statements` — 生成待审课酬单（`payee_school`, `payer_school`, `start`, `end`）
- `POST /slips/{id}/confirm` — 校方确认（`{"school":"A"}`），两校都确认后转为 confirmed
- `POST /slips/{id}/close` — 付款方关账（需双方已确认）
- `POST /slips/{id}/refresh` — 关账前按当前事实重算
- `POST /slips/{id}/adjust` — 对已关账单开差额单（也可 `POST /adjustments {"slip_id":...}`）
- `GET /slips` `GET /slips/{id}` `GET /slips?payee=A&payer=B&school=A`

按校读取：
- `GET /schools/{school}` — 应收/应付课酬（按对校、按教师汇总并给出分段）、
  待审与已关课酬单、本校相关争议
- `GET /disputes` — 全部争议（含 `code`、`minutes`、精确 `intervals`、涉及学校与引用单号）
- `GET /facts` — 全部分辨出的实际事实与其金额

## 测试

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

## 多校抵销与模拟汇款（clearing）

在已关账课酬单之上提供一套汇款登记与多校抵销（轧差）清算子系统，金额一律为
**整数分**，无真实资金流动。代码见 `coursepay/clearing.py`（业务与求解器）、
`coursepay/clearing_http.py`（路由），表结构追加在 `coursepay/schema.sql` 末尾。

### 欠款与余额口径

- 已关账且金额非零的**原单**与**差额单**各是一笔独立欠款。
- 正金额由原付款校（`payer_school`）付给原收款校（`payee_school`）；负差额由原
  收款校向原付款校偿还，金额取绝对值（现金方向与单据方向相反）。
- 每单余额 `balance = debt − 已成功汇款 − 已入账抵销`；再扣除在途汇款得到
  `available`，即还能用于新汇款或新抵销的金额。
- 财务按单登记正整数分的部分或全额汇款，登记即在途占用；银行回执给唯一最终
  结果：`succeeded` 冲减余额，`failed` 释放占用。同一笔汇款只能有一个回执。

### 抵销方案规则

- 创建方案时提交**按优先级排列且不重复**的课酬单编号；每单可提议冲减零到当时
  可用金额。系统用负环消圈的最小费用环流求解：每所学校被冲减的应付合计恒等于
  应收合计；先最大化全部单据冲减额之和，同分时按提交顺序优先让较前的单据多冲减。
- 无可抵销金额时返回 `total_offset_cents = 0` 的零方案（草案仍保留）。
- 只有在**实际被冲减（金额>0）**的欠款上作为付款方或收款方的学校才有权确认，
  每所这样的学校都要确认同一份明细（可用返回的 `detail_hash` 核对）。
- 草案可并存；确认期间财务仍可汇款或办理其他轮次。入账时若任一对口单据已无法
  覆盖约定金额（被新的在途汇款或别的已入账方案占用），整份方案拒绝入账
  （409，`code=INSUFFICIENT_AVAILABLE` 并列出缺口），明细保持草案，财务可另开
  方案重新征求同意；仍可覆盖则按原明细一次原子入账，每一分只冲减一次。
- 所有写操作都要带 `op_id`：重送同一写操作（请求体一致）返回原结果；`op_id`
  相同而内容有变返回 409。状态全部落 SQLite，重启后已入账明细、学校同意与汇款
  结果均可查。

### 接口

汇款与回执（财务模拟）：
- `POST /remittances` — `{"op_id","slip_id","amount_cents"}`，登记在途汇款（201）
- `POST /remittances/receipts` — `{"op_id","remittance_id","result"
  ,"detail"?}`，`result` 为 `succeeded` 或 `failed`
- `GET /remittances` — 全部汇款；`GET /remittances?slip_id=...` 按单过滤
- `GET /remittances/{id}` — 单笔汇款及其回执

抵销方案：
- `POST /offset-plans` — `{"op_id","slip_ids":[...]}`，按优先级提交，返回逐单方案
- `POST /offset-plans/{id}/confirm` — `{"op_id","school","detail_hash"?}`
- `POST /offset-plans/{id}/post` — `{"op_id"}`，校验覆盖与同意后原子入账
- `GET /offset-plans` / `GET /offset-plans/{id}` — 方案列表 / 方案明细

余额查询：
- `GET /clearing/balances` — 全部已关账非零欠款单的已汇款、在途、已抵销、余额、可用
- `GET /clearing/slips/{slip_id}/balance` — 单笔的上述口径

### 命令行示例

```bash
python3 -m coursepay.app 8080 data/coursepay.db
# 登记一笔 300 分的在途汇款
curl -s localhost:8080/remittances -H 'Content-Type: application/json' \
  -d '{"op_id":"rm-1","slip_id":"ST-0002","amount_cents":300}'
# 银行成功回执
curl -s localhost:8080/remittances/receipts -H 'Content-Type: application/json' \
  -d '{"op_id":"rc-1","remittance_id":"RM-0001","result":"succeeded"}'
# 按优先级提交一组欠款单，拿到逐单冲减方案
curl -s localhost:8080/offset-plans -H 'Content-Type: application/json' \
  -d '{"op_id":"plan-1","slip_ids":["ST-0001","ST-0002","ST-0003"]}'
# 涉及学校逐校确认（带 detail_hash 核对），随后入账
curl -s localhost:8080/offset-plans/OP-0001/confirm -H 'Content-Type: application/json' \
  -d '{"op_id":"cf-A","school":"A","detail_hash":"..."}'
curl -s localhost:8080/offset-plans/OP-0001/post -H 'Content-Type: application/json' \
  -d '{"op_id":"post-1"}'
# 查询每单可用金额
curl -s localhost:8080/clearing/slips/ST-0001/balance
```

## 离线补助发放与县级对账（subsidy）

在课酬结算之上另有一套独立持久化的离线补助子系统：县财务开立补助项目并登记已关账
原课酬单的报销上限，学校财务用**每项目每校一份的独立本地账本**断网办理拨款接收、
分次报销、校间转拨与交回，凭证以 JSON 文件离线交接，县端支持乱序/缺件凭证的
定点对账、待核保留、冲突拒收与按原拨款追查流向。金额均为整数分，无真实支付。

详见 [SUBSIDY.md](SUBSIDY.md)，测试见 `tests/test_subsidy_*.py`。

## 县教务整日行程与交通端订座（itinerary / transit）

乡村学校的巡回课程排定后，教师靠县里的多站班车赶场。本功能由**两个独立进程**
组成，两端各自持久化、通过 JSON HTTP 交接：

| 角色 | 入口 | 存储 |
| --- | --- | --- |
| 教务端（coursepay 主服务内） | `python -m coursepay.app 8080 data/coursepay.db http://127.0.0.1:8095` | 课酬库内的 `itinerary_*` 表 |
| 交通端 | `python -m coursepay.transit.server 8095 data/transit.db` | **独立** SQLite 库 |

教务给出已有教师、各人的出发/返回地点及时间限制、以及按学校和时间排好的课堂；
系统为这一天的全部教师找到能准时到课的行程，在交通端**原子订到所有座位**后发布。
课表是已排定的输入：本功能不生成借调、上课事实或课酬单。

### 交通端规则

- 每班车登记按顺序停靠的学校、各站到发时间与座位数（`POST /routes`）。
- 一次乘车占用同一班车从上车站到下车站经过的**每一段**一个座位；前一位乘客
  下车后同座在后续区段可以继续使用（按区段核算，绝不超售）。
- 交通端直接接受/取消普通乘车预订（`POST /bookings`、`POST /bookings/{id}/cancel`），
  普通预订与教师行程共用同一套余位。
- 成组订座（`POST /group-bookings`）要么全部成功要么全部失败；可带
  `supersedes` 原子换掉一个旧座位组——旧组座位在核算时视为已释放，成功即取消
  旧组、只保留新组座位，失败则旧组原样可用。
- 所有写操作带 `op_id`：同号同内容重送返回原结果，改内容重用报
  `409 OP_ID_REUSED`；被拒绝的写不入日志，可同号重试。

### 教务端规则

- 只处理**发车前安排的单日**业务：出发/返回/课堂时间都必须落在同一 `date` 内。
- 教师可以候车和换乘；换乘须在同一校且来得及赶上下班车；到站与下一项开始
  时间相等即可衔接；同校连续安排原地等候（零乘车段）；乘车不占用授课时间。
- 行程必须覆盖提交的全部教师，教师之间共用交通端的实际余位（普通预订照常
  竞争）。无法满足时返回 `422 NO_FEASIBLE_ITINERARY`；规划后座位被并发预订
  抢占时返回 `409 SEAT_CONFLICT`。
- 换程（`POST /itinerary/replans`）须指定当前已发布的方案 `base_plan_id`，
  整组教师一次换成同一天的新课表与新行程：原方案座位计入本次换程可用余位，
  成功后原方案转为 superseded，确定失败时原行程仍可乘坐。
- 每个发布/换程操作带 `op_id`，状态机为 `booking → published | failed`。
  行程方案在呼叫交通端**之前**落库，交通端操作号由教务操作号确定性派生；
  两端都可能重启、交通端可能已办妥而答复丢失——用**原操作号**重试即可查清
  并完成同一次发布或换程（交通端幂等返回原结果，不会重复订座）。
  结果未明时 `GET /itinerary/days/{date}` 显示 `processing`，并暂停当日其他
  发布或换程（`409 PLAN_PENDING`）；恢复通信后重试得到最终结果，
  当前行程与实际订座一致。

### 接口

教务端（coursepay 主服务，与课酬/抵销接口并列）：

```
POST /itinerary/plans            发布整日行程 {"op_id","date","teachers":[{teacher,
                                 origin:{school,ready_at},destination:{school,latest_arrival},
                                 classes:[{school,start,end}]}]}
POST /itinerary/replans          换程 {"op_id","date","base_plan_id","teachers":[...]}
GET  /itinerary/days/{date}      当日状态：none|processing|published、当前方案、操作历史
GET  /itinerary/plans/{plan_id}  方案明细（班次、上下车站、课堂时间、订座号）
GET  /itinerary/ops/{op_id}      操作状态（处理中/已发布/已失败及原因）
```

交通端（独立进程）：

```
POST /routes                     登记班车 {"route_id","date","seats","stops":[{school,arrive?,depart?}]}
GET  /routes[?date=]             班车列表；GET /routes/{id} 含各区段余位与在订名单
POST /bookings                   普通乘车预订 {"op_id","route_id","from_seq"|"from_school",
                                 "to_seq"|"to_school","seats"?,"passenger"?}
POST /bookings/{id}/cancel       取消普通预订 {"op_id"}
GET  /bookings[?route_id=&grp=&status=&date=]   预订查询
POST /group-bookings             原子成组订座 {"op_id","group","legs":[...],"supersedes"?}
GET  /group-bookings/{group}     组内预订
POST /group-bookings/{group}/cancel   整组取消 {"op_id"}
```

### 命令行示例

```bash
python3 -m coursepay.transit.server 8095 data/transit.db &
TRANSIT_URL=http://127.0.0.1:8095 python3 -m coursepay.app 8080 data/coursepay.db &
# 交通端登记班车
curl -s localhost:8095/routes -H 'Content-Type: application/json' -d '{
  "route_id":"R1","date":"2026-12-08","seats":2,
  "stops":[{"school":"A","depart":"2026-12-08T07:00"},
           {"school":"B","arrive":"2026-12-08T07:45"}]}'
# 教务端发布整日行程（教师 T1 须已在 coursepay 注册）
curl -s localhost:8080/itinerary/plans -H 'Content-Type: application/json' -d '{
  "op_id":"pub-1","date":"2026-12-08",
  "teachers":[{"teacher":"T1",
    "origin":{"school":"A","ready_at":"2026-12-08T06:30"},
    "destination":{"school":"A","latest_arrival":"2026-12-08T18:00"},
    "classes":[{"school":"B","start":"2026-12-08T08:30","end":"2026-12-08T10:00"}]}]}'
# 换成同一天的新课表与行程
curl -s localhost:8080/itinerary/replans -H 'Content-Type: application/json' -d '{
  "op_id":"re-1","date":"2026-12-08","base_plan_id":"PL-0001","teachers":[...]}'
# 查询当日状态（处理中/已发布）
curl -s localhost:8080/itinerary/days/2026-12-08
```

测试（全部可复跑，含两端并发、崩溃恢复与丢答复场景）：

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
# 仅本功能：tests/test_transit.py tests/test_itinerary.py tests/test_itinerary_http.py
```
