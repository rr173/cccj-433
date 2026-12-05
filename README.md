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

## 离线补助发放与县级对账（subsidy）

在课酬结算之上另有一套独立持久化的离线补助子系统：县财务开立补助项目并登记已关账
原课酬单的报销上限，学校财务用**每项目每校一份的独立本地账本**断网办理拨款接收、
分次报销、校间转拨与交回，凭证以 JSON 文件离线交接，县端支持乱序/缺件凭证的
定点对账、待核保留、冲突拒收与按原拨款追查流向。金额均为整数分，无真实支付。

详见 [SUBSIDY.md](SUBSIDY.md)，测试见 `tests/test_subsidy_*.py`。
