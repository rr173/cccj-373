# 公益案例协作网络 · 定向导出服务

纯 Python 3 标准库实现（无第三方依赖）。内容用短字符串模拟；片段一旦离开
`not_started`，系统只保留哈希形式的**非内容证据**。

服务包含两块互相解耦的业务：

1. **定向导出（交接包）**：拥有者授权、经理冻结交接包、接收方取片与回执。
2. **名额协调与跨机构调换**：经理设置机构名额、登记安置、办理普通转介；
   两家机构都满员时，用「调换单」互换个案，各机构分别核准后一次交割。
   调换只涉及个案编号与安置关系，交接包仍走既有接口。

## 角色

| 角色 | 请求头 | 职责 |
|---|---|---|
| 案例拥有者 | `X-Actor-Role: owner` | 维护每个字段的当前可外发范围（授权/撤权）；只读审计 |
| 个案经理 | `X-Actor-Role: manager` | 准备并冻结交接包；设置名额、登记安置、普通转介、结束服务；提交/修订/撤回调换单 |
| 接收方（机构） | `X-Actor-Role: recipient` + `X-Org-Id: <机构>` | 取片、确认、出具回执；对本机构涉及的调换单作出核准/拒绝 |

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

## 运行

```bash
# 测试（16 个导出交错场景 + 27 个调换/冲突/并发/持久化场景 + 真实 socket 冒烟）
cd case_export_service
python3 -m unittest discover -s tests -v

# 启动 HTTP 服务（调换/安置状态持久化到 ./case-export-data，重启后恢复）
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
