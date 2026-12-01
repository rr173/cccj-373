# 公益案例协作网络 · 定向导出服务

纯 Python 3 标准库实现（无第三方依赖）。内容用短字符串模拟；片段一旦离开
`not_started`，系统只保留哈希形式的**非内容证据**。

## 角色

| 角色 | 请求头 | 职责 |
|---|---|---|
| 案例拥有者 | `X-Actor-Role: owner` | 维护每个字段的当前可外发范围（授权/撤权） |
| 个案经理 | `X-Actor-Role: manager` | 替某家机构准备并冻结交接包 |
| 接收方 | `X-Actor-Role: recipient` + `X-Org-Id: <机构>` | 取片、确认、出具回执 |

## 核心规则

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

## 接口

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

## 运行

```bash
# 测试（16 个交错场景 + 真实 socket 冒烟）
cd case_export_service
python3 -m unittest discover -s tests -v

# 启动 HTTP 服务
python3 -m case_export.server --port 8080
```

## 片段状态机

```
not_started --download--> possibly_taken --confirm--> confirmed（终态）
               ^              |
               |--not-received┘
```
