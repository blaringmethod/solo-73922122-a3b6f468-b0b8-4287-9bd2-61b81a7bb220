# 接力赛交棒判定（FastAPI + SQLite）

两台相机时钟未对齐。系统用整数毫秒、闭区间记录对时点，求出唯一固定时差；
只有当一次交棒的**所有可能时刻全部在区内、或全部在区外**时才允许裁判公布判定，
否则待复核。对时点可整组更正；更正或手动撤下后公告立即失效，且不会自动复活。
撤回按**实际落库批次**记账并倒序成流水（不依赖墙钟），裁判凭成功响应里的批号对账。

## 启动

```bash
docker compose up --build -d
```

打开 <http://localhost:8000/docs>。数据库位于命名卷 `relay-data`（容器内 `/data/relay.db`），
重启后数据保留。健康检查：`GET /healthz`。

本地（无 Docker）运行：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
RELAY_DB_PATH=./data/relay.db .venv/bin/python -m uvicorn app.main:app --port 8000
```

## 时钟模型

以 A 机时刻为准，B 机读数为 `t_B = t_A + delta`，`delta` 为固定整数毫秒时差。

一条对时点：同一闪光在 A 机上的区间 `[a_from_ms, a_to_ms]`（含端点）、在 B 机上的时刻 `b_ms`。
它与时差相容当且仅当

```
delta ∈ [b_ms - a_to_ms,  b_ms - a_from_ms]
```

一组对时点的可行时差 = 各区间交集。交集为空即「无共同解」，整组更正退回、原记录不动。

一次交棒的可能的 A 机交棒时刻为

```
[b_ms - delta_hi,  b_ms - delta_lo]
```

可行范围整体落在 `[zone_a_from_ms, zone_a_to_ms]` 内 → 区内；整体落在其外 → 区外；
部分落在区内 → 待复核（`possible_times_straddle_zone_boundary`）。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/sync-points` | 记录或**整组更正**对时点（整体替换，≥1 条）；无共同解返回 422 且不改动旧记录。撤下公告时响应返回 `retraction_batch_id`，没有撤下则为 `null` |
| GET | `/api/sync-points` | 当前对时点与可行时差 |
| POST | `/api/handovers` | 记录一次交接，返回当前可公布与否 |
| GET | `/api/handovers` / `/api/handovers/{id}` | 交接列表 / 单条当前判定（含 `pending_reason`） |
| POST | `/api/handovers/{id}/publication` | 公布判定；在写事务内读取落库证据 |
| POST | `/api/handovers/{id}/publication/retraction` | 手动撤下当前公告（可选 `expected_revision` 乐观锁）；一次手动撤回**单独成批**，响应返回批号 |
| GET | `/api/handovers/{id}/publications` | 全部公告版本（含已撤回） |
| GET | `/api/publications/retractions` | 撤回流水：按**实际落库批次倒序**，含更正触发的自动撤回 |
| GET | `/api/publications/retractions/batches/{batch_id}` | 按成功响应里的批号对账，重启后仍可查到原批 |
| GET | `/api/public/announcements` | 观众查询：仅当前生效公告，单一已提交快照 |

## 撤回批次与流水顺序

撤回不再按墙钟时间排序。两次撤回若挤在同一毫秒、或赛务机把时钟往回调，
按 `closed_at` 排序就会把后办的撤回排到前一笔下面。系统改为以**落库批次**为准：

- 新增 `retraction_batch` 表，批号是 `INTEGER PRIMARY KEY AUTOINCREMENT`，
  即实际写入顺序：单调递增、永不复用，与墙钟完全无关。流水固定
  `ORDER BY id DESC`（响应字段 `ordering = "retraction_batch_id_desc"`）。
- **一次手动撤回单独成批**；**一次对时更正撤下的多个公告归在同一批**
  （同一事务、同一批号）。更正在真有公告撤下时才建批，否则不发批号
  （`retraction_batch_id` 为 `null`，`retracted_publications` 为空）。
- 批号在成功响应中返回：手动撤回看 `RetractionOut.retraction_batch_id`，
  更正看 `SyncPointsReplaceOut.retraction_batch_id`。裁判凭批号到
  `/api/publications/retractions/batches/{batch_id}` 对账；批次持久化在
  数据库中，**重启后批号不变、仍可查到原批**。
- 流水的每批仍逐条列出撤回公告的**原签名时间** `signed_at`、**撤回原因**
  `close_reason` 与**公告版本** `revision`（以及交棒 id、判定）。
- **写入失败原子性**：批号与公告状态更新在同一个 `BEGIN IMMEDIATE`
  事务内提交。任一步失败整体回滚，公告与流水都保持原样（见
  `test_failed_write_leaves_announcement_and_audit_untouched`）。
- **旧库兼容**：旧版数据库没有批次表/列。启动时自动迁移（给
  `publication` 加可空外键 `retraction_batch_id`），旧撤回记录仍可查，
  但无法核实批次与先后，统一列在流水的 `legacy_retractions` 中、批号标为
  `null`（未知）；迁移幂等，重复启动不报错、不重复建列。

## 并发与证据语义

- 每次写操作使用 SQLite `BEGIN IMMEDIATE` 事务，SQLite 写锁将「更正」与「公布」串行化。
- **公布以落库时的证据为准**：公布在写事务内读取对时点并计算，写入的 `evidence`
  就是签名落库瞬间已提交的那组对时点，绝不会拿更正前的旧快照签名。
- **更正即撤**：整组更正在与写入对时点相同的事务内重算所有生效公告；判定不再成立或
  变为无法确定的，立刻置为 `retracted`。观众读不到「新证据 + 旧公告」的组合。
- **撤回不复活**：被撤回的公告不会因对时点改回原值而自动恢复，必须重新签名（版本号 +1）。
- 同一交棒至多一条 `active` 公告，由部分唯一索引强制。

## 演示（/docs 或脚本）

在 `/docs` 中依次：`PUT /api/sync-points` → 对两个交棒各 `POST /api/handovers` →
各自 `POST /api/handovers/{id}/publication` → `GET /api/public/announcements`；
随后 `PUT` 一组新对时点使判定变化，观察两条公告在**同一批**自动撤下，响应给出
`retraction_batch_id`；再 `GET /api/publications/retractions` 看按批次倒序的流水；
重新公布后 `POST .../publication/retraction` 手动撤回（单独成批）；最后用批号调
`GET /api/publications/retractions/batches/{batch_id}` 对账。

也可运行脚本（服务已启动）：

```bash
.venv/bin/python -I scripts/demo.py http://127.0.0.1:8000
```

示例数据（演示用）：对时点 `(1000–1010 @ 5000)`、`(2000–2010 @ 6000)` 得时差
`[3990, 4000]`；交棒区内 `[1470, 1480]`、B 机 `5470` → 可能时刻 `[1470, 1480]`，判**区内**。
把对时点更正为 `(1035–1040 @ 5000)`、`(2035–2040 @ 6000)` 后时差变为 `[3960, 3965]`，
可能时刻 `[1505, 1510]`，判**区外**——旧公告随之撤下。

## 测试

```bash
.venv/bin/python -m pytest -q
```

覆盖：纯时差模型（交集、端点包含、无共同解）、API 状态流转、更正联动撤回、
改回不复活、乐观锁、观众视图，以及三类真实多线程并发测试（公布 vs 更正、
并发公布只产生一条 active、更正期间观众不读到陈旧 active）。

撤回批次另有 `tests/test_retraction_batches.py` 专项覆盖：

- **同毫秒**：冻结时钟让两批撤回时间戳完全相同，流水仍按批号倒序（落库顺序）。
- **时钟回拨**：先盖「晚」时间戳、再把时钟往回调后盖「早」时间戳，后办的批
  仍排在前面（按批号而非时间戳）。
- **一次更正撤多条**：两条生效公告被同一更正撤下，共用一个批号；更正没撤下
  公告时不产生批号。
- **写失败原子性**：注入 `UPDATE publication` 故障，公告仍 active、流水无新增
  （同事务回滚，批号不残留）；更正失败时对时点与公告均不变。
- **旧库迁移**：旧 schema（无批次表/列）启动后自动加列，旧撤回列入
  `legacy_retractions` 且批号为 `null`；迁移幂等。
- **重启对账**：新进程指向同一库，原批号仍可 200 查到；不存在批号返回 404。

## 已知限制 / 未完成项

- **仅保存一场比赛**：`race` 表固定单行（`id = 1`），接口无比赛维度。多场比赛需扩展模型。
- **Docker 未在本环境实测**：交付环境无 Docker 二进制，`docker compose up` 的实际
  构建未能在此执行；已验证 compose YAML 可解析、Dockerfile 的启动命令与本地实测一致，
  并以同样的 `uvicorn app.main:app` 在本地跑通完整演示、旧库迁移与重启对账。
- **无鉴权**：裁判接口与观众接口未做身份区分，生产部署需在网关层加认证。
- **单实例假设**：并发正确性依赖 SQLite 写锁与单进程；多副本共享同一 SQLite 文件不在设计范围。
- **公告「签名」为记录性字段**：`signed_at` 与证据快照构成审计凭据，未做密码学签名。
- **旧批次先后无法还原**：旧库撤回记录没有批号，只能标为未知、单独列出，无法与
  新批次排在一起比较先后；批号本身也不携带墙钟之外的额外因果信息。
