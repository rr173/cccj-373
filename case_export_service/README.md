# 公益案例协作网络 · 定向导出服务

纯 Python 3 标准库实现（无第三方依赖）。内容用短字符串模拟；片段一旦离开
`not_started`，系统只保留哈希形式的**非内容证据**。

服务包含四块互相解耦的业务：

1. **定向导出（交接包）**：拥有者授权、经理冻结交接包、接收方取片与回执。
2. **名额协调与跨机构调换**：经理设置机构名额、登记安置、办理普通转介；
   两家机构都满员时，用「调换单」互换个案，各机构分别核准后一次交割。
   调换只涉及个案编号与安置关系，交接包仍走既有接口。
3. **资助款报销结算**：经理登记已完成服务（核对当前安置机构）、登记定向
   资助款；机构提交请款，经理在申请额内核准并可只降不升地核减；经理按
   请款/资助款编号顺序开付款批次、用全局唯一银行流水号模拟银行回执对账，
   核减多付按成功入账顺序反向分摊追缴、分次登记退款并恢复资助款余额。
   全部金额按**整数分**记账，状态持久化、幂等重放、并发可线性化。
4. **个案身份纠错（重复档案合并 / 误并拆回）**：同一位服务对象被登记成
   两个编号时，经理按合并编号合并两个当前主编号、指定保留主编号与合并后
   唯一保留的安置机构；所有旧编号此后在安置查询/变更、调换申请/修订、
   服务登记中自动指向同一档案。发现误并可按合并编号拆回：链式合并须先拆
   外层；合并前的服务各归原边，合并期间新服务逐条指定归属；拆回时分别
   指定两边安置并按当前名额核对。合并与拆回都会作废涉及受影响编号的待批
   调换单；纠错记录持久化，重启后可查询、可继续纠错。

## 角色

| 角色 | 请求头 | 职责 |
|---|---|---|
| 案例拥有者 | `X-Actor-Role: owner` | 维护每个字段的当前可外发范围（授权/撤权）；只读审计 |
| 个案经理 | `X-Actor-Role: manager` | 准备并冻结交接包；设置名额、登记安置、普通转介、结束服务；提交/修订/撤回调换单；**个案身份纠错**（合并重复档案、按合并编号拆回、分配合并期间服务、查询合并档案）；**兼任财务**：登记服务与资助款、核准/核减请款、开付款批次、登记银行回执与退款 |
| 接收方（机构） | `X-Actor-Role: recipient` + `X-Org-Id: <机构>` | 取片、确认、出具回执；对本机构涉及的调换单作出核准/拒绝；**提交本机构服务的请款，查看本机构请款及其付款、追缴明细** |

## 核心规则（定向导出）

- 包冻结时对当时生效的授权做**代次快照**（`frozen_scope: field -> epoch`）。
- 下载被接受即"可能已取走"（`possibly_taken`）；确认实际接收版本后进入
  `confirmed`；只有显式**不接收回执**才能撤销回 `not_started`。
- 撤权后：未开始的取片读不出该字段（`withheld: revoked`）；已确认/可能已
  取走的片段保留哈希证据，分别形成**待删除**/**待确认**责任；只针对真正
  暴露过该字段的片段生成责任，不因建过包就群发任务。
- 补报取走（撤权后确认）推进到"实际已收"，责任由待确认转为待删除，
  但任何响应都不再含内容。
- 撤权后再授权产生新代次，**只对新冻结的包生效**（旧包取片得
  `withheld: grant_superseded`）。

## 核心规则（名额与调换）

- **名额与安置**：经理为每家机构设置名额上限；登记个案的当前安置（一个个案
  最多一处）、办理普通转介或结束服务。设置容量、普通安置/转介都要算入
  现有占用与有效预留。
- **调换单**：经理给出唯一编号、未来的截止时刻与若干条
  `{case_id, from_org_id, to_org_id}`。每条在两家不同机构之间转介；同一个案
  在单内只出现一次，且同一时间只能参与一张待批单。提交/修订时逐条核对
  当前安置；待批期间原安置继续占额。
- **预留**：对每家机构只预留本单**净增**名额 `max(0, 转入-转出)`，同单转出
  与转入相抵；预期净转出的名额在实际交割以前不供其他调换单或普通转介
  使用。
- **审批交割**：转入/转出涉及的每家机构对同一版各决定一次。最后一份同意
  到达时，安置、容量占用与调换结果**一起生效**；任一机构拒绝、经理撤回
  或到达截止时刻，立即解除本单预留与个案占用，原安置照常。
- **紧急通道**：待批期间可办理紧急普通转介/结束服务——按"解除本单预留后"
  的容量判断能否办理；成功则同时作废涉及该个案的待批单，失败则该单仍
  有效。
- **版本**：经理可修订待批单的转介安排与截止时刻，新版重新审批、按新版
  重新预留；修订失败则原版的预留与核准原封不动。修订、撤回与机构决定
  都须指明所针对的版本；过时决定不能生效，同一决定重送不会重复交割。
- **并发**：所有读写在同一把锁内串行，外部结果总对应某种完整先后顺序；
  到期采用惰性结算（任何请求先结算已到期单据），查询不会看到只转完
  一半的调换。
- **持久化**：调换与安置状态在每次变更后原子写入
  `<data-dir>/placement_state.json`（临时文件 + `os.replace`），重启后恢复。

## 接口

### 定向导出（交接包）

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/fields` | owner | 建字段 `{field_id, content}` |
| POST | `/fields/{f}/grants` | owner | 授权 `{org_id}`，返回新 `epoch` |
| DELETE | `/fields/{f}/grants/{org}` | owner | 撤权，返回新生成的责任列表 |
| POST | `/packages` | manager | 建包 `{org_id, fragments: [[field...]]}` |
| POST | `/packages/{p}/freeze` | manager | 冻结并快照授权代次 |
| GET | `/packages/{p}` | 三方 | 包元数据（无内容） |
| POST | `/packages/{p}/fragments/{fr}/download` | recipient | 取片；唯一可能输出内容的入口 |
| POST | `/fragments/{fr}/confirm` | recipient | 确认实际接收版本 `{delivery_id, version}` |
| POST | `/fragments/{fr}/not-received` | recipient | 显式不接收回执 |
| GET | `/fragments/{fr}/evidence` | 三方 | 非内容证据（哈希/版本/确认指向） |
| GET | `/responsibilities?org_id=&status=` | 三方 | 责任列表（接收方仅见本机构） |
| POST | `/responsibilities/{r}/ack-deletion` | recipient | 删除回执，关闭待删除责任 |

取片时逐字段校验：字段须在冻结快照内、当前授权有效、且授权代次与冻结
代次一致，否则进入 `withheld`（`not_in_frozen_scope` / `revoked` /
`grant_superseded`）。

### 名额与安置

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| PUT | `/orgs/{org}/capacity` | manager | 设置名额上限 `{capacity}`；不得低于现有占用+有效预留 |
| GET | `/orgs` | owner/manager | 各机构名额、占用、有效预留一览 |
| GET | `/orgs/{org}/capacity` | 三方 | 单家机构名额视图（接收方仅本机构） |
| POST | `/placements` | manager | 登记当前安置 `{case_id, org_id}` |
| GET | `/placements?org_id=&case_id=` | 三方 | 安置列表（接收方仅本机构） |
| GET | `/placements/{case}` | 三方 | 单个个案的安置（含 `locked_by` 待批单号） |
| POST | `/transfers` | manager | 普通转介 `{case_id, to_org_id}`；紧急转介会作废待批单 |
| DELETE | `/placements/{case}` | manager | 结束服务；涉及待批单的个案会同时作废该单 |

### 跨机构调换

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/swaps` | manager | 提交调换单 `{swap_id, deadline, items:[{case_id, from_org_id, to_org_id}]}` |
| GET | `/swaps?status=` | 三方 | 调换单列表（接收方仅见本机构参与的单） |
| GET | `/swaps/{id}` | 三方 | 调换单结果（机构只见本机构涉及的调换项） |
| POST | `/swaps/{id}/decisions` | recipient | 机构决定 `{version, decision: approve\|reject}` |
| POST | `/swaps/{id}/revise` | manager | 修订 `{version, deadline, items}`，生成新版重新审批 |
| POST | `/swaps/{id}/withdraw` | manager | 撤回 `{version}` |

调换单状态机：

```
pending --全体核准--> executed（终态，安置已交割）
   |--任一拒绝-------> rejected（终态）
   |--经理撤回-------> withdrawn（终态）
   |--到达截止时刻---> expired（终态）
   └--紧急转介/结束--> voided（终态，个案被紧急办理）
```

## 核心规则（个案身份纠错）

同一位服务对象有时被登记成两个个案：重复占用名额，已完成服务散在不同
编号下。纠错由独立的身份层（`case_export/correction.py`）实现，与安置/
结算共用同一把领域锁，状态持久化到
`<data-dir>/case_corrections_state.json`。

### 合并（`POST /corrections/merges`）

- 请求体：`{merge_id, case_id_a, case_id_b, kept_master, retained_org_id?}`。
  `merge_id` 是**合并编号**（全局唯一）；`case_id_a/case_id_b` 是两个要
  合并的**当前主编号**（必须是安置/服务/调换记录中出现过、且未被其他
  active 合并收编的编号；传旧编号返回 `409 not_current_master` 并给出
  当前主编号）；`kept_master` 必须是二者之一，指定合并后保留哪个作为
  主编号（合并档案的根编号）。
- `retained_org_id` 必须从两边**原有安置机构**（两个主编号在合并时刻的
  当前安置机构）中选定：两边在不同机构时必传且必须是候选之一
  （`409 retained_org_required` / `retained_org_invalid`，错误 details
  带 `candidate_orgs`）；只有一个候选时可省略（自动取该机构）；两边都
  没有安置时不传或传 `null`，合并后也没有安置（硬传机构返回
  `retained_org_invalid`）。
- 合并生效后：两个档案的全部编号（主编号与各自旧编号）都解析到
  `kept_master`；安置收敛为 `kept_master @ retained_org` 唯一一处
  （重复占用的名额随即释放）；合并时刻两边已有的服务编号分别快照到
  `sides[].pre_merge_service_ids`，拆回时自动各归原边。
- **旧编号全程识别**：`GET /placements/{旧号}`、`GET /placements?case_id=`、
  `POST /placements`（对已归并档案重复登记）、`POST /transfers`、
  `DELETE /placements/{旧号}`、调换提交/修订/交割、`POST /services`
  登记核对，都先经身份解析到当前主编号。调换条目保留经理提交的原始
  `case_id` 留痕，并额外返回 `canonical_case_id`。
- **同案两号同单拒绝**：同一张调换单（含修订新版）里两个条目解析到同一
  主编号时，无论用的是主号还是旧号，都按重复个案拒绝
  `400 duplicate_case`（与单内编号重复同码）。
- 合并会**作废涉及任一受影响编号的待批调换单**（`outcome_reason=
  case_identity_merge`）并解除其全部预留；`executed/rejected/withdrawn/
  expired` 等已结束调换记录原样保留（条目、决定、历史不改写）。
- 合并校验失败（编号不存在/不是主编号/保留机构非法/编号相同等）不产生
  任何变更；所有校验通过后在同一把锁、同一临界区内完成身份索引、安置、
  调发作废与三个状态文件的落盘。

### 拆回（`POST /corrections/merges/{merge_id}/split`）

- 请求体：
  ```json
  {
    "assignments": [{"service_id": "svc-9", "side": "case-1"}],
    "placements": {
      "case-1": {"keep": true, "org_id": "org-a"},
      "case-2": {"keep": false}
    }
  }
  ```
  - `assignments` 必须**恰好**覆盖该合并"合并后新归入该组"的全部服务
    （`GET /corrections/merges/{id}` 的 `pending_service_ids` /
    `pending_services`）。`side` 可填该边主编号（如 `case-1`）或边键
    `"a"/"b"`（对应提交顺序 `case_id_a/case_id_b`）。缺项
    （`409 assignment_mismatch`，details.`missing_service_ids`）、
    多填（details.`extra_service_ids`）、重复指定（`400
    assignment_duplicate`）、非法边（`400 bad_assignment_side`）一律
    拒绝；任何分配校验失败都不拆回。
  - `placements` 必须为两边各给一条规格：`keep` 为布尔；`keep:true` 时
    必须给已登记名额的 `org_id`（否则 `400 bad_split_placement` /
    `404 unknown_org`），`keep:false` 表示该边拆回后不保留安置。
  - 名额按**拆回后的占用 + 作废受影响单后其余有效预留**核对：把两边
    规格的新增安置（同机构两边累加）与其他仍有效待批单的净增预留
    一起和机构上限比较，超限返回 `409 capacity_exceeded`（details 带
    `capacity/occupancy_after/reserved_after`），整次拆回无副作用。
- **链式合并的拆回顺序**：若该合并的结果后来又参与了其他 active 合并，
  拆回内层会被拒绝 `409 merge_covered`，details 给出
  `blocking_merge_ids` 与应先拆的最外层 `split_first_merge_id`；必须
  按合并树从外到内逐层拆回。拆回后重建身份索引，恢复当时两边的主编号
  及其各自旧编号（仍生效的更内层合并关系保持不变）。
- 拆回同样作废涉及任一受影响编号的待批调换单
  （`outcome_reason=case_identity_split`，单号记入
  `split_voided_swap_ids`）；已结束记录原样保留。
- 服务/请款/付款的**原记录不改写**：`services.case_id` 始终是登记时
  使用的个案号，`services.org_id` 是登记时冻结的服务机构，请款归属、
  付款明细与银行流水照旧按原记录查询，机构可见范围不变；经理在拆回时
  作出的服务边归属决定保存在合并记录的 `assignments` 与历史中。

### 经理查询（仅 `manager`；其他角色一律 `403`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/corrections/merges` | 合并 `{merge_id, case_id_a, case_id_b, kept_master, retained_org_id?}` → 合并档案 |
| `GET` | `/corrections/merges` | 全部合并记录（含 `status`、`splittable`、`blocking_merge_ids`、`pending_service_ids`） |
| `GET` | `/corrections/merges/{merge_id}` | 合并详情：两边快照（主编号/包含编号/合并时机构/合并前服务）、待分配服务明细、拆回分配与安置规格、作废单号、历史 |
| `POST` | `/corrections/merges/{merge_id}/split` | 拆回 `{assignments[], placements{<边主编号或a/b>: {keep, org_id?}}}` |
| `GET` | `/cases/{case_id}` | 档案视图：任意编号 → `master_id`、`numbers`（档案包含的全部编号）、`current_placement`、名下已完成服务（含 `claim_id`）、相关合并链 |

并发上，纠错与普通转介、调换决定、服务登记共用同一把 `RLock` 串行，
任意并发交错的外部结果都对应某种完整先后顺序；查询在锁内构建，不会
看到合并/拆回做了一半的状态。重启后从
`case_corrections_state.json` 重建合并记录与编号索引，可继续查询和
拆回（见 `tests/test_correction.py` 的真实 socket 两次重启冒烟）。

### 一次完整纠错（curl 示例）

```bash
B=http://127.0.0.1:8080
# 前置：两家机构名额、两个重复个案各自安置、各自已有服务
curl -X PUT  -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"capacity": 5}' $B/orgs/org-a/capacity
curl -X PUT  -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"capacity": 5}' $B/orgs/org-b/capacity
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"case_id":"case-1","org_id":"org-a"}' $B/placements
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"case_id":"case-2","org_id":"org-b"}' $B/placements
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"service_id":"svc-1","case_id":"case-1","org_id":"org-a"}' $B/services
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"service_id":"svc-2","case_id":"case-2","org_id":"org-b"}' $B/services
# 1) 合并：mg-1；两个当前主 case-1/case-2；保留 case-1；唯一保留机构 org-a
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"merge_id":"mg-1","case_id_a":"case-1","case_id_b":"case-2",
          "kept_master":"case-1","retained_org_id":"org-a"}' \
     $B/corrections/merges
# 2) 旧编号照样查到同一档案；同案两号进同一张调换单会被 duplicate_case 拒绝
curl -H "X-Actor-Role: manager" $B/placements/case-2      # -> case_id=case-1@org-a
curl -H "X-Actor-Role: manager" $B/cases/case-2           # master_id=case-1, numbers=[case-1,case-2]
# 3) 合并期间用旧号登记了一条新服务 svc-3（机构须是当前合并安置 org-a）
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"service_id":"svc-3","case_id":"case-2","org_id":"org-a"}' $B/services
curl -H "X-Actor-Role: manager" $B/corrections/merges/mg-1  # pending_service_ids=["svc-3"]
# 4) 发现误并，按合并编号拆回：svc-3 逐条指定归 case-1 边；
#    两边分别指定保留安置（case-1@org-a、case-2@org-b）
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"assignments":[{"service_id":"svc-3","side":"case-1"}],
          "placements":{"case-1":{"keep":true,"org_id":"org-a"},
                        "case-2":{"keep":true,"org_id":"org-b"}}}' \
     $B/corrections/merges/mg-1/split
curl -H "X-Actor-Role: manager" $B/placements/case-2        # -> case-2@org-b 恢复
```

## 报销结算（资助款 · 请款 · 批次 · 银行回执 · 追缴）

纯标准库实现，与既有接口共用同一个 `Api` / HTTP 服务；领域逻辑在
`case_export/settlement.py`，状态持久化到
`<data-dir>/settlement_state.json`（原子写，重启恢复）。**所有金额都是
整数分**（如 `10000` = 100.00 元），请求体里的金额字段只接受整数
（或整数字符串），不使用浮点。银行回执由 HTTP 请求模拟：经理用全局唯一
银行流水号确认付款明细整笔 `paid` / `failed`。

### 核心规则

- **服务登记**（经理 `POST /services`）：`{service_id, case_id, org_id}`，
  服务编号全局唯一。登记时核对 `org_id` 确为该个案的**当前安置机构**
  （复用安置服务），不符返回 `409 placement_mismatch`。登记后服务机构
  冻结：此后个案转介调走或结束结案，该服务仍由原机构请款。
- **请款**（机构 `POST /claims`，必须带 `X-Org-Id`）：
  `{claim_id, service_id, amount}`。服务必须归属调用机构（否则
  `403 wrong_org`）；每个服务**限请款一次**（换请款编号也不行，
  `409 service_already_claimed`）；请款编号全局唯一。
- **核准 / 核减**（经理）：`POST /claims/{id}/approve` 可带
  `{approved_amount}`（≤ 申请额；不传则全额核准）。核准后只能用
  `POST /claims/{id}/reduce` 把核准总额**下调**（`{approved_amount}`
  为新总额，最低 0；上调返回 `409 approved_amount_increase`）。
  核减不动任何在途付款：待回执款仍占原资助款。
- **资助款**（经理 `POST /funds`）：`{fund_id, cap_amount, allowed_orgs}`，
  登记编号、金额上限（分）与可使用机构名单；名单外机构的请款不会使用该款。
- **付款批次**（经理 `POST /batches`）：`{batch_id, claim_ids}`。
  1. 所有请款须存在且已核准（整批先校验，失败无副作用）；批次内请款
     编号不得重复。
  2. 请款按 `claim_id` 升序逐笔处理；每笔待付额
     `payable = max(0, approved_amount - net_paid - pending_receipt)`。
  3. 对该请款的收款机构**适用**的资助款按 `fund_id` 升序，逐笔用尽
     可用余额分摊；一笔请款可由多笔资助款分担；资金不足的余数留待
     后续批次（下一批次按当时的待付额继续分摊）。
  4. 每条分摊立即生成带编号的付款明细 `{batch_id}-D{序号:03d}`，
     标明 `payment_id / fund_id / claim_id / org_id / amount / status`，
     并实时占用对应资助款余额。同一批次号重放且业务内容（规范化后的
     请款编号集合指纹）相同，只返回原批次；内容有变返回
     `409 idempotency_conflict`。
- **银行回执**（经理）：`POST /payments/{payment_id}/receipts`
  `{bank_serial, result: paid|failed}`（`success/confirmed` 等别名归一为
  `paid`）；也提供银行回调式入口 `POST /bank-receipts`
  `{bank_serial, payment_id, result}`。流水号全局唯一（付款回执与退款
  共用一个台账）：
  - `paid`：明细转实付，并按**成功回执入账顺序**分配单调 `booking_seq`；
  - `failed`：释放这条待回执占款（资助款可用余额实时恢复）；
  - 同一流水号同内容重放只记一次并返回 `200`（响应带
    `idempotent_replay: true`）；同流水号内容有变返回
    `409 serial_conflict`；已回执明细不能再用新流水号确认
    （`409 payment_already_receipted`）。
  - 核减后才到达的成功回执照实记账：先成为最近入账笔，再参与追缴分摊。
- **核减追缴（向后分摊）**：请款
  `net_paid = Σ(成功明细金额 − 该明细已确认退款)`，
  超额 `excess = max(0, net_paid − approved_amount)`（即请款
  `recoverable_amount` 待追回）。把超额按成功回执的入账顺序
  **从最近一笔向前**，在各笔成功付款的净余额
  `(付款额 − 已退额)` 上切分，得到每笔原付款的
  `current_due_refund`（当前应退额）；`GET /claims/{id}` 的
  `recovery_schedule` 与每条付款明细都给出该值。
- **退款登记**（经理）：`POST /payments/{payment_id}/refunds`
  `{bank_serial, amount}`，按原付款明细分次登记实际到账退款，每次使用
  独立流水号；金额必须为正整数分且**不超过该明细当前应退额**
  （否则 `409 refund_exceeds_due`）；只能对 `paid` 明细登记
  （`409 payment_not_paid`）。退款入账多少，就给原资助款恢复多少
  可用余额；退款记录与恢复后的余额在同一把锁、同一快照内同时生效、
  同时可查。流水号幂等规则同回执。
- **余额派生**（不维护容易不一致的计数器）：
  `fund.available = cap_amount − Σ(待回执+已付明细金额) + Σ(已确认退款)`；
  失败明细不计占用。请款四量：`pending_amount`（待回执）、`net_paid`
  （净实付）、`payable_amount`（待付）、`recoverable_amount`（待追回）。
- **机构隔离**：`recipient` 角色只能 `POST /claims` 提交本机构服务的
  请款，并只能 `GET` 本机构的服务 / 请款 / 付款明细（含其中的退款与
  追缴分摊）；`/funds`、`/batches`、`/settlement/overview` 及全部
  经理写接口仅 `manager` 可用。
- **并发**：结算所有公共方法在同一把 `RLock` 内串行，开批、核减、
  回执、退款任意并发到达，外部结果都等价于某种完整先后顺序；查询在
  锁内构建，不会看到分摊/退款做了一半的状态。

### 结算接口一览

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/services` | manager | 登记已完成服务 `{service_id, case_id, org_id}`，核对当前安置 |
| GET | `/services` | manager/recipient | 服务列表（机构仅本机构，可 `?org_id=`） |
| GET | `/services/{service_id}` | manager/recipient | 单个服务（机构越权 403） |
| POST | `/claims` | recipient | 机构请款 `{claim_id, service_id, amount}`（带 `X-Org-Id`） |
| GET | `/claims` | manager/recipient | 请款列表（机构强制本机构；经理可 `?org_id=&status=&service_id=`） |
| GET | `/claims/{claim_id}` | manager/recipient | 请款四量 + 付款明细 + 追缴分摊表 |
| POST | `/claims/{claim_id}/approve` | manager | 核准 `{approved_amount?}`（≤ 申请额，缺省全额） |
| POST | `/claims/{claim_id}/reduce` | manager | 核减 `{approved_amount}`（新总额，只降不升，≥0） |
| POST | `/funds` | manager | 登记资助款 `{fund_id, cap_amount, allowed_orgs[]}` |
| GET | `/funds` | manager | 资助款余额一览（占用/待回执/已付/已退/可用） |
| GET | `/funds/{fund_id}` | manager | 单笔资助款及名下全部付款明细 |
| POST | `/batches` | manager | 开批次 `{batch_id, claim_ids[]}`，返回编号付款明细 |
| GET | `/batches` | manager | 批次列表 |
| GET | `/batches/{batch_id}` | manager | 批次结果（含各明细当前状态） |
| POST | `/payments/{payment_id}/receipts` | manager | 银行回执 `{bank_serial, result}` |
| POST | `/bank-receipts` | manager | 银行回调式回执 `{bank_serial, payment_id, result}` |
| POST | `/payments/{payment_id}/refunds` | manager | 登记退款 `{bank_serial, amount}`（≤ 当前应退） |
| GET | `/payments` | manager/recipient | 付款明细（机构仅本机构；可 `?claim_id=&fund_id=&org_id=`） |
| GET | `/payments/{payment_id}` | manager/recipient | 单条明细（含退款记录与当前应退） |
| GET | `/settlement/overview` | manager | 资金/请款/批次总览与计数 |

错误响应沿用既有格式 `{"error": {"code": ..., "message": ...}}`，
HTTP 状态：`400` 参数/金额非法、`403` 角色或机构越权、`404` 编号不存在、
`409` 业务冲突（重复、幂等内容冲突、超核准、退款超应退等）。

### 一次完整结算（curl 示例，金额单位：分）

```bash
B=http://127.0.0.1:8080
# 每个请求都显式带上角色头（经理兼财务用 X-Actor-Role: manager；
# 机构用 recipient + X-Org-Id）与 Content-Type。
# 前置：机构名额与个案当前安置（结算登记服务要核对它）
curl -X PUT  -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"capacity": 10}' $B/orgs/org-a/capacity
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"case_id":"case-1","org_id":"org-a"}' $B/placements
# 1) 经理登记已完成服务；2) 机构请款 10000；3) 经理全额核准
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" \
     -d '{"service_id":"svc-1","case_id":"case-1","org_id":"org-a"}' $B/services
curl -X POST -H "X-Actor-Role: recipient" -H "X-Org-Id: org-a" \
     -H "Content-Type: application/json" \
     -d '{"claim_id":"clm-1","service_id":"svc-1","amount":10000}' $B/claims
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"approved_amount":10000}' $B/claims/clm-1/approve
# 4) 两笔定向款（名单都含 org-a）：4000 + 6000
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"fund_id":"fund-a","cap_amount":4000,"allowed_orgs":["org-a"]}' $B/funds
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"fund_id":"fund-b","cap_amount":6000,"allowed_orgs":["org-a"]}' $B/funds
# 5) 开批：clm-1 拆成 b1-D001=fund-a 4000、b1-D002=fund-b 6000（待回执）
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"batch_id":"b1","claim_ids":["clm-1"]}' $B/batches
# 6) 银行回执：两笔先后成功（流水号全局唯一；顺序决定追缴分摊次序）
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"bank_serial":"BNK-1","result":"paid"}' $B/payments/b1-D001/receipts
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"bank_serial":"BNK-2","result":"paid"}' $B/payments/b1-D002/receipts
# 7) 核减到 3000：超额 7000 从最近一笔 D002 向前分摊 -> D002 应退 6000、D001 应退 1000
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"approved_amount":3000}' $B/claims/clm-1/reduce
curl -H "X-Actor-Role: manager" $B/claims/clm-1   # 看四量与 recovery_schedule
# 8) 分次登记退款（独立流水号，不超过当前应退）；余额自动恢复原资助款
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"bank_serial":"RF-1","amount":3000}' $B/payments/b1-D002/refunds
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"bank_serial":"RF-2","amount":3000}' $B/payments/b1-D002/refunds
curl -X POST -H "X-Actor-Role: manager" -H "Content-Type: application/json" -d '{"bank_serial":"RF-3","amount":1000}' $B/payments/b1-D001/refunds
# 9) 对账查询：批次结果 / 资金可用 / 请款四量；机构侧只见本机构
curl -H "X-Actor-Role: manager" $B/batches/b1
curl -H "X-Actor-Role: manager" $B/funds
curl -H "X-Actor-Role: recipient" -H "X-Org-Id: org-a" $B/claims
```

> 想直接跑通上面的 curl 剧本，可先在临时目录启动
> `python3 -m case_export.server --port 8080 --data-dir /tmp/ce-demo`
> （示例里的编号 `b1-D001/b1-D002` 由确定性的编号升序分摊产生）；
> `tests/test_settlement.py` 中的 `SettlementHttpSmokeTest` 用真实
> socket 覆盖同一链路与重启恢复。

## 运行

```bash
# 全部测试：导出交错场景 + 调换/冲突/并发/持久化 + 报销结算 + 个案身份纠错
# （合并归并、旧编号识别、同单重复拒绝、服务分配缺/多/重校验、名额核对、
#   链式反向拆回、作废待批单、失败原子性、角色隔离、并发线性化、
#   真实 socket + 两次重启恢复），共 86 个用例
cd case_export_service
python3 -m unittest discover -s tests -v

# 只跑身份纠错测试（25 个用例）
python3 -m unittest tests.test_correction -v

# 只跑结算测试
python3 -m unittest tests.test_settlement -v

# 启动 HTTP 服务（状态持久化到 ./case-export-data：
#   placement_state.json 安置/调换 + settlement_state.json 报销结算
#   + case_corrections_state.json 合并/拆回纠错记录，重启后恢复）
python3 -m case_export.server --port 8080
# 自定义持久化目录 / 纯内存运行：
python3 -m case_export.server --port 8080 --data-dir /var/lib/case-export
python3 -m case_export.server --port 8080 --data-dir ""
```

### 一次完整的调换（curl 示例）

```bash
B=http://127.0.0.1:8080
M='-H "X-Actor-Role: manager"'
# 经理设置名额（两家各 1 个）、登记两个个案 -> 两家都满员
curl -X PUT  -H "X-Actor-Role: manager" -d '{"capacity": 1}'        $B/orgs/org-a/capacity
curl -X PUT  -H "X-Actor-Role: manager" -d '{"capacity": 1}'        $B/orgs/org-b/capacity
curl -X POST -H "X-Actor-Role: manager" -d '{"case_id":"case-1","org_id":"org-a"}' $B/placements
curl -X POST -H "X-Actor-Role: manager" -d '{"case_id":"case-2","org_id":"org-b"}' $B/placements
# 满员时普通转介被拒（409 capacity_exceeded），于是提交调换单
curl -X POST -H "X-Actor-Role: manager" -d '{
  "swap_id": "sw-1",
  "deadline": "2027-01-01T00:00:00Z",
  "items": [{"case_id":"case-1","from_org_id":"org-a","to_org_id":"org-b"},
            {"case_id":"case-2","from_org_id":"org-b","to_org_id":"org-a"}]}' $B/swaps
# 两家机构分别核准；最后一份同意到达时一次交割
curl -X POST -H "X-Actor-Role: recipient" -H "X-Org-Id: org-a" \
     -d '{"version": 1, "decision": "approve"}' $B/swaps/sw-1/decisions
curl -X POST -H "X-Actor-Role: recipient" -H "X-Org-Id: org-b" \
     -d '{"version": 1, "decision": "approve"}' $B/swaps/sw-1/decisions
# 查询结果
curl -H "X-Actor-Role: manager" $B/swaps/sw-1            # executed
curl -H "X-Actor-Role: manager" $B/placements            # case-1@org-b, case-2@org-a
curl -H "X-Actor-Role: manager" $B/orgs/org-a/capacity   # 占用/预留/可用
```

## 片段状态机

```
not_started --download--> possibly_taken --confirm--> confirmed（终态）
               ^              |
               |--not-received┘
```
