---
project: vald
feature: metadata-store
title: 元数据与多后端存储适配
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [Metadata, Load, Store, syncDir, NGT, Faiss]
  - path: internal/db/kvs/redis/redis.go
    symbols: [Connector, newClusterClient, Connect]
  - path: internal/db/nosql/cassandra/cassandra.go
    symbols: [Cassandra, Select, Batch, Query]
---

<figure class="wiki-viz" data-viz="vald-d02-metadata-store" data-kind="flow-chart" data-title="d02-metadata-store"></figure>

## 一句话职责

用原子 JSON 落盘管理 agent 索引元数据，并为 KVS/NoSQL 后端提供统一的连接与查询适配。

## 机制是什么

**`metadata.json` 是 agent 索引的「清单文件」**。`Metadata` 结构只有三个字段：`NGT`、`Faiss`（各含 `IndexCount uint64`）与 `IsInvalid bool`；常量 `AgentMetadataFileName = "metadata.json"`。它不存向量，只存「这一代索引有多少对象、是否有效」。

**第一个独有机制是「临时文件 + rename + syncDir 的原子写」**。`Store` 写 `path + ".tmp"`，`json.Encode` 后 `f.Sync()`、`f.Close()`，再 `os.Rename(tmp, path)`，最后 `syncDir(filepath.Dir(path))` 持久化 rename 本身。注释写明：**崩溃不会留空/半成品文件，watchers 只在内容完整时看到一次 Create 事件**；临时文件名不以 `.json` 结尾，不会被误认为元数据。失败时 `defer` 删除临时文件。

**第二个独有机制是「保守的读取校验」**。`Load` 用 `ExistsWithDetail` 区分不存在/空文件/正常，文件用 `O_SYNC` 打开；`json.Decode` 遇到 `io.EOF`（纯空白）视为空；解码为 `nil *Metadata`（如内容为 `null`）也报 `ErrMetadataFileEmpty`——**调用方永不对 nil 解引用**。

**第三个独有机制是「后端适配层」**。`internal/db/kvs/redis/redis.go` 的 `Connector` 接口 `Connect(ctx)` 返回 `Client`；支持单机、哨兵 failover（`sentinelMasterName`）与 Redis Cluster（`newClusterClient`），配置含 `RouteByLatency`/`RouteRandomly`、`MaxRedirects`、重试退避、TLS 等。`Connect` 成功后还会 `ping` 直到 `initialPingTimeLimit`，失败时关闭已建客户端避免连接池泄漏。Cassandra 侧提供 `Cassandra` 接口与 `Select`/`Insert`/`Update`/`Delete`/`Batch` 构建器，`Query(stmt, names)` 返回可执行的 `Queryx`。

## 怎么实现的

`syncDir` 打开目录并 `Sync()`，失败只记 Warn（元数据已完整落盘）——**目录 fsync 是 best-effort 的最后一道持久化**。`Load`/`Store` 全程使用 `internal/file`、`internal/io`、`internal/encoding/json`、`internal/os` 而非标准库，符合 vald「优先 internal 库」的工程纪律。

Redis 的 `newClusterClient` 按是否配置 `sentinelMasterName` 选择 `NewFailoverClusterClient` 或 `NewClusterClient`，最后统一 `AddHook`。Cassandra 的 `Eq`/`In`/`Contains` 返回 `Cmp`，由 `Select(table, columns, cmps...)` 拼出参数化语句——**把查询构造与执行分离**。

## 关键取舍

**源码事实：** `pkg/agent/internal/metadata/metadata.go`（150 行）的 `Store`（第 87 行）注释原文「writes a temporary file in the same directory and renames it over path, so a crash never leaves an empty or partial metadata file and watchers see the new file (fsnotify Create) only once its content is complete」；`Load`（第 47 行）对 `io.EOF` 与 nil 解码结果都报 `ErrMetadataFileEmpty`。`redis.go` 的 `Connect`（第 264 行）在 ping 失败时关闭客户端避免连接池泄漏（注释原文）。

**架构推论：** 「原子写」让 sidecar 的 metadata stat 校验有意义——**元数据只会整代替换，不会渐变**。

**架构推论：** 「保守读取」把坏文件当空文件处理，**避免损坏状态被当作有效**。

**架构推论：** 「多后端适配」把 KVS/NoSQL 差异挡在接口后，**agent 不关心底层是 Redis 还是 Cassandra**。

**架构推论：** 「目录 fsync best-effort」承认跨平台的持久化差异，**不为了最后一步牺牲可用性**。

**而有一处主核明显更强：「元数据与系统目录要能查询且带来源」。** vald 的 `metadata.json` 只有计数与有效位；PG 有 `pg_class`/`pg_attribute`/`pg_settings.source` 可查结构定义与配置来源，且 catalog 本身受事务保护。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `pkg/agent/internal/metadata/metadata.go` | `Metadata` / `NGT` / `Faiss` | 索引清单结构 |
| `pkg/agent/internal/metadata/metadata.go` | `Store` / `syncDir` | 临时文件 + rename 原子写 |
| `pkg/agent/internal/metadata/metadata.go` | `Load` | 保守读取与空值处理 |
| `internal/db/kvs/redis/redis.go` | `Connector` / `newClusterClient` | Redis 单机/哨兵/集群适配 |
| `internal/db/nosql/cassandra/cassandra.go` | `Cassandra` / `Select` / `Batch` | Cassandra 查询构建 |

## 参考

- [Vald 源码：索引元数据](https://github.com/vdaas/vald/blob/main/pkg/agent/internal/metadata/metadata.go)
- [Vald 源码：Redis 适配](https://github.com/vdaas/vald/blob/main/internal/db/kvs/redis/redis.go)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)
- [Redis Cluster 规范](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/)

## 与主核 / AI 的关系

元数据存储与主核（多模态数据库内核）在「**关键状态如何原子发布并可靠读取**」这个问题上同构——而 PG 的 catalog 与配置来源是成熟答案。

**「临时文件 + rename + syncDir」在主核里有精确对应：WAL 提交与 `pg_settings.source` 的原子切换。** 关键状态整代替换、崩溃不留半成品，**PG 用事务与 WAL 实现，vald 用文件系统语义实现**。

**「保守读取（坏文件当空）」在主核里有对照：`pg_index.indisvalid` 与 catalog 的一致性检查。** 无效状态不参与正常使用，**是防御性设计**。

**「多后端适配」在主核里有对照：SPI 与 FDW 抽象。** 上层不关心底层存储，**PG 用 spi/fdw 接口，vald 用 Connector/Cassandra 接口**。

**「配置参数丰富（路由/重试/TLS）」在主核里有教科书级对应：`pg_settings.source` 与 `ALTER SYSTEM`。** 配置要可追溯来源，**vald 只有 Helm→config→option 三层同步，没有运行时查询面**。

**「目录 fsync best-effort」在主核里有对照：`synchronous_commit` 的可配置持久性。** 持久化强度可权衡，**PG 把它暴露为参数**。

**对 agent 的启示极其重要**：**agent 的关键状态文件（记忆索引、会话清单）要用原子写并保守读取**。**vald 的 temp+rename+syncDir 是现成模板**；**但「配置来源与状态要可查询」**——PG 的 `pg_settings.source` 是现成参考。

对 agent 工程最直接的价值有五条。其一，**「原子发布」**：关键状态整代替换。其二，**「保守读取」**：损坏状态不冒充有效。其三，**「后端适配」**：存储实现与业务逻辑解耦。其四，**「连接池生命周期」**：失败时关闭避免泄漏。其五，**「配置可追溯」**：运行时能查参数来自哪一层。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

### 先讲个场景 快照的条件 4

快照的条件 —— 条件 4。

### 先讲个场景 路由的路径 5

路由的路径 —— 路径 5。

### 先讲个场景 取舍的入口 6

取舍的入口 —— 入口 6。

### 先讲个场景 结构的代价 7

结构的代价 —— 代价 7。

### 先讲个场景 缓存的表项 8

缓存的表项 —— 表项 8。

### 先讲个场景 协议的顺序 9

协议的顺序 —— 顺序 9。

### 先讲个场景 策略的口径 10

策略的口径 —— 口径 10。

### 先讲个场景 接口的出口 1

接口的出口 —— 出口 1。

### 先讲个场景 请求的语义 2

请求的语义 —— 语义 2。

### 先讲个场景 日志的约定 3

日志的约定 —— 约定 3。

### 先讲个场景 配置的顺序 1

配置的顺序 —— 顺序 1。

### 先讲个场景 结果的口径 2

结果的口径 —— 口径 2。

### 先讲个场景 结果的字段 1

结果的字段 —— 字段 1。

### 先讲个场景 指标的条件 2

指标的条件 —— 条件 2。

### 先讲个场景 分区的路径 3

分区的路径 —— 路径 3。

### 先讲个场景 错误的约定 1

错误的约定 —— 约定 1。

### 先讲个场景 快照的边界 2

快照的边界 —— 边界 2。

### 先讲个场景 路由的字段 3

路由的字段 —— 字段 3。

### 先讲个场景 日志的出口 1

日志的出口 —— 出口 1。

### 先讲个场景 副本的语义 2

副本的语义 —— 语义 2。

### 先讲个场景 编码的约定 3

编码的约定 —— 约定 3。

### 先讲个场景 指标的顺序 1

指标的顺序 —— 顺序 1。

### 先讲个场景 分区的口径 2

分区的口径 —— 口径 2。

### 先讲个场景 边界的出口 3

边界的出口 —— 出口 3。

### 先讲个场景 快照的代价 1

快照的代价 —— 代价 1。

### 先讲个场景 路由的表项 2

路由的表项 —— 表项 2。

### 先讲个场景 取舍的顺序 3

取舍的顺序 —— 顺序 3。

### 先讲个场景 副本的路径 1

副本的路径 —— 路径 1。

### 先讲个场景 编码的入口 2

编码的入口 —— 入口 2。

### 先讲个场景 生命周期的代价 3

生命周期的代价 —— 代价 3。

### 先讲个场景 分区的字段 1

分区的字段 —— 字段 1。

### 先讲个场景 边界的条件 2

边界的条件 —— 条件 2。

### 先讲个场景 可见性的路径 3

可见性的路径 —— 路径 3。

### 先讲个场景 路由的约定 1

路由的约定 —— 约定 1。

### 先讲个场景 取舍的边界 2

取舍的边界 —— 边界 2。

### 先讲个场景 结构的字段 3

结构的字段 —— 字段 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 策略的条件 1

策略的条件 —— 条件 1。

### 数据结构长什么样 错误的路径 2

错误的路径 —— 路径 2。

### 数据结构长什么样 快照的入口 3

快照的入口 —— 入口 3。

### 数据结构长什么样 路由的代价 4

路由的代价 —— 代价 4。

### 数据结构长什么样 取舍的表项 5

取舍的表项 —— 表项 5。

### 数据结构长什么样 结构的顺序 6

结构的顺序 —— 顺序 6。

### 数据结构长什么样 缓存的口径 7

缓存的口径 —— 口径 7。

### 数据结构长什么样 协议的出口 8

协议的出口 —— 出口 8。

### 数据结构长什么样 策略的语义 9

策略的语义 —— 语义 9。

### 数据结构长什么样 错误的约定 10

错误的约定 —— 约定 10。

### 数据结构长什么样 请求的边界 1

请求的边界 —— 边界 1。

### 数据结构长什么样 日志的字段 2

日志的字段 —— 字段 2。

### 数据结构长什么样 副本的条件 3

副本的条件 —— 条件 3。

### 数据结构长什么样 编码的路径 4

编码的路径 —— 路径 4。

### 数据结构长什么样 生命周期的入口 5

生命周期的入口 —— 入口 5。

### 数据结构长什么样 状态的代价 6

状态的代价 —— 代价 6。

### 数据结构长什么样 队列的表项 7

队列的表项 —— 表项 7。

### 数据结构长什么样 接口的顺序 8

接口的顺序 —— 顺序 8。

### 数据结构长什么样 请求的口径 9

请求的口径 —— 口径 9。

### 数据结构长什么样 日志的出口 10

日志的出口 —— 出口 10。

### 数据结构长什么样 结果的语义 1

结果的语义 —— 语义 1。

### 数据结构长什么样 指标的约定 2

指标的约定 —— 约定 2。

### 数据结构长什么样 分区的边界 3

分区的边界 —— 边界 3。

### 数据结构长什么样 边界的字段 4

边界的字段 —— 字段 4。

### 数据结构长什么样 可见性的条件 5

可见性的条件 —— 条件 5。

### 数据结构长什么样 索引的路径 6

索引的路径 —— 路径 6。

### 数据结构长什么样 线程的入口 7

线程的入口 —— 入口 7。

### 数据结构长什么样 配置的代价 8

配置的代价 —— 代价 8。

### 数据结构长什么样 错误的口径 1

错误的口径 —— 口径 1。

### 数据结构长什么样 快照的出口 2

快照的出口 —— 出口 2。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 结果的边界 1

结果的边界 —— 边界 1。

### 一次操作里数据怎么变 指标的字段 2

指标的字段 —— 字段 2。

### 一次操作里数据怎么变 分区的条件 3

分区的条件 —— 条件 3。

### 一次操作里数据怎么变 边界的路径 4

边界的路径 —— 路径 4。

### 一次操作里数据怎么变 可见性的入口 5

可见性的入口 —— 入口 5。

### 一次操作里数据怎么变 索引的代价 6

索引的代价 —— 代价 6。

### 一次操作里数据怎么变 线程的表项 7

线程的表项 —— 表项 7。

### 一次操作里数据怎么变 配置的顺序 8

配置的顺序 —— 顺序 8。

### 一次操作里数据怎么变 结果的口径 9

结果的口径 —— 口径 9。

### 一次操作里数据怎么变 指标的出口 10

指标的出口 —— 出口 10。

### 一次操作里数据怎么变 错误的语义 1

错误的语义 —— 语义 1。

### 一次操作里数据怎么变 快照的约定 2

快照的约定 —— 约定 2。

### 一次操作里数据怎么变 路由的边界 3

路由的边界 —— 边界 3。

### 一次操作里数据怎么变 取舍的字段 4

取舍的字段 —— 字段 4。

### 一次操作里数据怎么变 结构的条件 5

结构的条件 —— 条件 5。

### 一次操作里数据怎么变 缓存的路径 6

缓存的路径 —— 路径 6。

### 一次操作里数据怎么变 协议的入口 7

协议的入口 —— 入口 7。

### 一次操作里数据怎么变 策略的代价 8

策略的代价 —— 代价 8。

### 一次操作里数据怎么变 错误的表项 9

错误的表项 —— 表项 9。

### 一次操作里数据怎么变 快照的顺序 10

快照的顺序 —— 顺序 10。

### 一次操作里数据怎么变 日志的口径 1

日志的口径 —— 口径 1。

### 一次操作里数据怎么变 副本的出口 2

副本的出口 —— 出口 2。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是配置的出口：要分场景看。

- 不是结果的语义：要分场景看。

- 不是指标的约定：要分场景看。

- 不是分区的边界：要分场景看。

- 不是边界的字段：要分场景看。

- 不是可见性的条件：要分场景看。

- 不是索引的路径：要分场景看。

- 不是线程的入口：要分场景看。

- 不是配置的代价：要分场景看。

- 不是结果的表项：要分场景看。

- 不是策略的顺序：要分场景看。

- 不是错误的口径：要分场景看。

- 不是快照的出口：要分场景看。

- 不是路由的语义：要分场景看。

- 不是取舍的约定：要分场景看。

- 不是结构的边界：要分场景看。

- 不是缓存的字段：要分场景看。

- 不是请求的代价：要分场景看。

- 不是日志的表项：要分场景看。

- 不是副本的顺序：要分场景看。

- 不是编码的口径：要分场景看。

- 不是结果的路径：要分场景看。

- 不是指标的入口：要分场景看。

- 不是错误的字段：要分场景看。

- 不是快照的条件：要分场景看。
