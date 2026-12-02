---
project: vald
feature: metadata-store
title: 元数据与多后端存储适配
page_type: feature
schema_version: 1
refs:
  - path: pkg/agent/internal/metadata/metadata.go
    symbols: [Metadata, Load, Store, syncDir, NGT, Faiss]
  - path: internal/db/kvs/redis/redis.go
    symbols: [Connector, newClusterClient, Connect]
  - path: internal/db/nosql/cassandra/cassandra.go
    symbols: [Cassandra, Select, Batch, Query]
---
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
