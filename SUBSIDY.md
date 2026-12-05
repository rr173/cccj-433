# 离线巡回教师课酬补助与县级对账（coursepay.subsidy）

在原有课酬结算服务之外新增的一套**离线补助**子系统。县财务开立补助项目并拨款，
学校财务在断网的笔记本上用独立账本办理报销、转拨、交回，所有跨端交接都通过
可导出/导入的 JSON **凭证文件**完成（U 盘、邮件附件皆可）。不涉及真实支付，
金额一律为正整数「分」。

- 无第三方依赖，仅用 Python 3.11 标准库（与主服务一致）。
- 各端只使用自己的 SQLite 文件与收到的凭证；**没有共享数据库，也不依赖共同时钟**。
  凭证上的时间只是标签，任何业务规则都不读取它。
- 模拟范围：独立账本的正常运行，以及凭证的重送、乱序、缺件和同身份内容冲突。
  伪造凭证、复制或篡改数据库不在范围内，因此凭证只带内容哈希用于冲突识别，不做签名。

## 角色与账本文件

| 角色 | 入口 | 存储 |
| --- | --- | --- |
| 县财务 | `CountyService` | 一个县级对账库（含项目、拨款、全部凭证、资金批次 lot、待核/冲突记录） |
| 学校财务 | `SchoolNode` | **每个项目每所学校一个独立 sqlite 文件**：`<node-dir>/<项目>__<学校>.db` |

学校端导入县端的项目包之后，所有业务都只读写自己的账本文件，可完全离线。

## 资金模型

- **项目总额**开立时固定；县端可多次拨款，但
  `已拨款合计 − 已核实交回 + 未拨余额 ≤ 项目总额`，超额拨款直接拒绝。
- 项目开立时登记一组**已关账、金额为正的原课酬单**：
  - 每张单的报销上限 = 开立时该单所载金额，**冻结不变**；之后的差额单在原业务里
    独立办理，不影响本项目上限。
  - 领取方固定为原单的收款校（`payee_school`），其他校无法认领。
  - 一张原单只能纳入一个项目（第二次纳入报 `CONFLICT`）。
- **资金批次（lot）**：每笔拨款在收款校生成一个 lot；每笔已入账的转入凭证在收款校
  生成一个新 lot。lot 之间相互独立，支配时余额可合用（默认 FIFO，也可显式指定来源）。
- 守恒恒等式（县端视图始终成立）：

  ```
  可拨余额 + 已核实报销 + 未收回额度 = 项目总额
  未收回额度 = 各校可支配余额 + 校间在途款
  ```

## 凭证

四类凭证，均为带 SHA-256 `hash` 的密封 JSON（对排序后的紧凑规范形式取指纹）：

| kind | 发起方 | 关键字段 |
| --- | --- | --- |
| `appropriation` | 县 | `payer=COUNTY`，`payee=学校` |
| `reimbursement` | 学校 | `slip_id`，`sources=[{lot_id, amount_cents}]` |
| `transfer` | 学校 | `payee=另一所学校`，`sources` 列出所动用的 lot |
| `return` | 学校 | `payee=COUNTY`，`sources` 列出所动用的 lot |

- 凭证编号全局唯一：县拨款为 `AP-序号`；学校凭证为
  `<种类>-<学校>-<项目>-<本地序号>`，因此从不联网的各账本各自编号也不会在县端相撞。
- 学校签发的转出/报销/交回凭证在 `sources` 中写明每分钱来自哪个 lot，
  县端据此**从原拨款逐笔核对来源**，无需共享数据库。
- 同身份（同一 `id`）不同内容：先受理的记录永久保留，后到的变体记入
  `identity_conflicts` 并拒绝，不会覆盖原记录；原样重送幂等返回。

## 关键规则

### 学校端（离线）

- **接收**：只有凭证指定的收款校能入账（其他校报 `WRONG_RECIPIENT`）；
  一份凭证只能入账一次，原样重送返回 `already_booked`，改内容重送报冲突。
- **转出/交回**：本地办理成功的同一刻即从可支配余额扣离，**不需要对方回执**，
  因此同一笔钱不可能被动用两次。
- **报销**：可分多次，累计不得超过该单上限；超额、余额不足、显式来源不合法均拒绝。
- 收到多笔来源后余额合用，可继续拆分转拨、报销或交回。
- 所有变更都在 `BEGIN IMMEDIATE` 事务内；每个操作带调用方 `op_id`，
  同 `op_id` 同内容重放返回原结果，改内容重用报 `409 CONFLICT`。
  重启后状态与 op 日志都在；同端并发请求串行化，不会重复支取/接收/拨款。

### 县端（乱序对账）

- 学校凭证可能**先到下游、后到上游**。前件缺失的凭证保留为 `pending` 并记录
  缺哪张前件；每收到新凭证就跑定点重核，前件补齐后整条链自动转正。
- 前件齐备但内容非法（超上限、超余额、错校、未知单据等）→ `rejected`，
  保留原因，不再参与后续核对。
- 转出生效后，接收校的 lot 先标记为**在途（未确认）**；只有收到接收校的
  交接回执（同一份 transfer 凭证）后才转为该校可支配。
- **交回只有在来源合法且已从学校可支配额度扣离、通过核实后**才回到可拨池；
  学校长期不报账不会导致额度被收回。
- 县端视图分别给出：可拨余额（未拨 + 已核实收回）、已核实报销、
  其余未收回额度（拆成各校可支配与在途）、待核凭证、拒绝凭证与身份冲突，
  并可按原拨款 `trace` 出完整核实流向 DAG。
- 「未核实」只代表县端材料不全，**不代表学校本地未办理**——学校账本独立有效。

## HTTP 接口

沿用主服务的 stdlib JSON HTTP 风格，但使用独立路由表，不改动原课酬接口。

县端（`python -m coursepay.subsidy.county_server <port> <县库> <课酬库>`）：

```
POST /county/projects                              开立项目（op_id, project_id, total_cents, slips）
GET  /county/projects/{id}/package                 导出给学校的项目包
POST /county/projects/{id}/appropriate             拨款（op_id, school, amount_cents）
POST /county/vouchers                              批量对账（支持 {"voucher":..,"as":"receipt"} 回执信封）
POST /county/vouchers/receipt                      单份转入回执
GET  /county/projects/{id}                         县级对账视图
GET  /county/projects/{id}/vouchers                凭证清单
GET  /county/appropriations/{ap_id}/trace          按原拨款追查流向
```

学校端（`python -m coursepay.subsidy.school_server <port> <node目录> <学校id>`）：

```
POST /school/projects                              导入项目包
GET  /school/projects                              本机已导入项目
POST /school/vouchers/receive                      接收入账（拨款/转入）
POST /school/projects/{id}/reimburse               报销（op_id, slip_id, amount_cents[, sources]）
POST /school/projects/{id}/transfer                转拨（op_id, to_school, amount_cents[, sources]）
POST /school/projects/{id}/return                  交回（op_id, amount_cents[, sources]）
GET  /school/projects/{id}/balance                 本校账本视图
GET  /school/projects/{id}/vouchers[/{vid}]        凭证
GET  /school/projects/{id}/export                  导出全部对外凭证包
GET  /school/projects/{id}/export-receipts         导出转入回执包（供县端确认在途款）
```

## 命令行（纯文件交接，全程可断网）

```bash
# 县端
python -m coursepay.subsidy.county_cli --db county.db --coursepay-db coursepay.db \
  open-project --op-id o1 --project-id P1 --total-cents 10000 --slip SL-1 --out package.json
python -m coursepay.subsidy.county_cli --db county.db --coursepay-db coursepay.db \
  appropriate --op-id a1 --project-id P1 --school A --amount-cents 7000 --out ap.json
python -m coursepay.subsidy.county_cli --db county.db submit --file 学校交来的.json
python -m coursepay.subsidy.county_cli --db county.db view --project-id P1
python -m coursepay.subsidy.county_cli --db county.db trace --appropriation-id AP-000001

# 学校端（每个 --dir/--school 是一台独立笔记本）
python -m coursepay.subsidy.school_cli --dir nodes --school A import-project --file package.json
python -m coursepay.subsidy.school_cli --dir nodes --school A receive --file ap.json
python -m coursepay.subsidy.school_cli --dir nodes --school A reimburse \
  --op-id r1 --project-id P1 --slip-id SL-1 --amount-cents 2000 --out rb.json
python -m coursepay.subsidy.school_cli --dir nodes --school A transfer \
  --op-id t1 --project-id P1 --to-school B --amount-cents 3000 --out tf.json
python -m coursepay.subsidy.school_cli --dir nodes --school A export --project-id P1 --out A-bundle.json
python -m coursepay.subsidy.school_cli --dir nodes --school B export --project-id P1 --receipts --out B-receipts.json
```

## 两个演示场景（测试可复跑）

1. **县里缺中间交接凭证，下游已在当地办结**
   见 `tests/test_subsidy_county.py::test_missing_intermediate_handover_but_downstream_already_booked`
   与 `tests/test_subsidy_http.py` 同名用例：C 校的报销先到县端，因 A→B、B→C 的
   转拨凭证缺失而挂 `pending`；C 校本地账本显示钱已花完。中间凭证与回执补齐后，
   定点重核自动把整条链核实，无重复入账。
2. **先收到交回凭证时能否再次拨款**
   见 `test_return_arrives_first_cannot_be_reappropriated_until_sourced`：
   交回先到时只能挂 `pending`，可拨余额不增加，超额再拨款被拒；
   来源链与回执补齐、交回核实后，该额度才重新可拨。

## 测试

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

新增 49 个用例（学校账本、县端对账、HTTP 端到端），与原 33 个课酬用例合计 82 个，
全部通过。模块布局：

```
coursepay/subsidy/
  vouchers.py      规范 JSON、指纹、密封与常量
  errors.py        错误类型（含 HTTP 状态码）
  db.py            一调用一连接、WAL、BEGIN IMMEDIATE 的独立账本存储
  schema_school.sql / schema_county.sql
  school.py        SchoolNode：离线学校账本
  county.py        CountyService：开立、拨款、乱序定点对账、视图与追查
  http.py          县/校两套独立 HTTP 路由
  cli.py county_cli.py school_cli.py        命令行
  county_server.py school_server.py         HTTP 进程入口
tests/
  subsidy_fixtures.py
  test_subsidy_school.py test_subsidy_county.py test_subsidy_http.py
```
