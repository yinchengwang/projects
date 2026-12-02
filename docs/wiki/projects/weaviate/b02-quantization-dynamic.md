---
project: weaviate
feature: quantization-dynamic
title: 向量量化与动态升级
page_type: feature
schema_version: 1
refs:
  - path: adapters/repos/db/vector/compressionhelpers/product_quantization.go
    symbols: [ProductQuantizer, DistanceLookUpTable, PrecomputeTable, LookUp]
  - path: adapters/repos/db/vector/compressionhelpers/scalar_quantization.go
    symbols: [ScalarQuantizer, NewScalarQuantizer, DistanceBetweenCompressedVectors]
  - path: adapters/repos/db/vector/flat/index.go
    symbols: [flat, ShouldUpgrade, AlreadyIndexed]
  - path: adapters/repos/db/vector/dynamic/index.go
    symbols: [dynamic, upgradableIndexer, TryUpgrading, verdictUpgraded, upgradingMarkerKey]
---
## 一句话职责

用 PQ/SQ 把向量压成字节码并加速距离计算，同时让小数据集从 Flat 索引按持久状态机升级到 HNSW。

## 机制是什么

`compressionhelpers/product_quantization.go`（499 行）的 `ProductQuantizer` 把向量切成 segments，每段用 kmeans 量化成 centroid 编号。`DistanceLookUpTable` 保存 `segments × centroids` 的距离表：**`PrecomputeTable` 注释用 1536d / 4 dims per seg / 384 centroids 举例——预计算 98304 个距离，「still pretty fast and allows us to remove all branches from the LookUp function on the hot path」**。`LookUp` 再手动 8 路展开循环（注释「sweet spot on M1 macbook」），并对 encoded 长度做 panic 提示以利编译器消边界检查。

`scalar_quantization.go`（232 行）的 `ScalarQuantizer` 用 `a`（range）与 `b`（min）两个标量把 float 映射成 byte：`a2 = a²/255²`、`ab = a·b/255`、`ib2 = b²·dimensions`。`DistanceBetweenCompressedVectors` 按 `l2-squared` / `dot` / `cosine-dot` 分别用预乘系数还原距离；`NewScalarQuantizer` 一趟扫描同时求 min 与 range。

**Flat**（`vector/flat/index.go`，1505 行）是暴力索引：`flat` 结构含 `quantizer`、`cache`、`cachePrefilled`（注释：memtable 里的向量预填看不到时保持 false）、`rescore atomic.Pointer`（「swapped whole on config updates, so a search never pairs a new limit with an old factor」）。`ShouldUpgrade`/`AlreadyIndexed` 提供升级判定。

**Dynamic**（`vector/dynamic/index.go`，1442 行）包装 flat/hnsw：接口 `upgradableIndexer` 要求 `Upgraded()`/`Upgrade()`/`ShouldUpgrade()`/`AlreadyIndexed()`/`UpgradeInProgress()`。

## 怎么实现的

Dynamic 的持久化状态机是重点：

- `status`（基于 `atomic.Pointer[string]`）三态：`nil`（flat）、`upgrading`、`upgraded`；`TryUpgrading()` 用 `CompareAndSwap(nil, &upgrading)` 保证只有一个升级者；
- 磁盘上 verdict 用 `verdictFlat=0` / `verdictUpgraded=1`（`StateNamespace="dynamic"` 的 bolt 命名空间）；
- 独立的 `upgradingMarkerKey = "upgrading"`（注释整段解释）：**不能从 verdict key 加后缀派生，否则目标向量名 `<tv>_upgrading` 会与 `<tv>` 的 verdict 冲突**；两套键空间前缀 `upgraded…` / `upgrading…` 在任何名字下都不相交；
- 分开的 marker 还让旧二进制读到 `{0}` 时按 flat 启动、对污染桶报「vector lengths don't match」而失败 loud（issue 451），而不是静默启动半填充 HNSW；
- `recoverInterruptedUpgrade()` / `rebuildCompressedFromRaw()` / `flushCompressedBucket()` 处理中断后的共享压缩桶修复。

`dynamic.Add`/`AddBatch`/`SearchByVector` 都转发给当前 `index`（flat 或升级后的 hnsw）；`PostStartup` 后触发升级检查。

## 关键取舍

**源码事实：** `adapters/repos/db/vector/compressionhelpers/product_quantization.go`（499 行）`PrecomputeTable` 注释「98304 distance computations...remove all branches from the LookUp function on the hot path」，`LookUp` 手动 8 路展开。`adapters/repos/db/vector/compressionhelpers/scalar_quantization.go`（232 行）用 `codes=255`/`codes2` 常量与 `a2/ab/ib2` 预乘系数。`adapters/repos/db/vector/dynamic/index.go`（1442 行）注释整段解释 `upgradingMarkerKey` 不能用 verdict 后缀（issue 451），`upgradedFromVerdict(v, marker, ...)` 联合判定。`flat/index.go`（1505 行）`rescore` 用 atomic pointer 整体替换。

**架构推论：** 「查表 + 展开」把量化距离压成内存顺序访问，代价是一次性预计算与更多代码。

**架构推论：** 「标量预乘系数」把距离公式折叠进量化参数，运行期只剩整数点积。

**架构推论：** 「双命名空间状态机」牺牲一点磁盘键数量，换来中断恢复的确定性——**这是 agent 长任务可借鉴的模式**。

**架构推论：** 「旧二进制失败 loud」是有意的向后兼容边界：宁可报错也不静默错误索引。

**而有一处主核明显更强：压缩/存储参数可查询。** PG 有 `pg_settings.source` 与 `pg_class.relpages`，TOAST 策略（`PLAIN`/`EXTENDED`/`MAIN`）可用 `ALTER TABLE ... SET STORAGE` 查看；Weaviate 的量化配置与升级状态散在 bolt 键和内存。

对 agent 的五条启示：其一，热路径计算尽量查表化；其二，量化参数要预乘减少运行期分支；其三，长任务升级用双命名空间状态机；其四，中断后 loud fail 优于静默错误；其五，索引配置与状态要可查询。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `ProductQuantizer` | 乘积量化器 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `DistanceLookUpTable` | 段×质心距离表 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `PrecomputeTable` | 查询向量预计算全部距离 |
| `adapters/repos/db/vector/compressionhelpers/product_quantization.go` | `LookUp` | 无分支 8 路展开查表 |
| `adapters/repos/db/vector/compressionhelpers/scalar_quantization.go` | `ScalarQuantizer` | 标量量化器 |
| `adapters/repos/db/vector/compressionhelpers/scalar_quantization.go` | `NewScalarQuantizer` | 一趟求 min/range |
| `adapters/repos/db/vector/compressionhelpers/scalar_quantization.go` | `DistanceBetweenCompressedVectors` | 预乘系数还原距离 |
| `adapters/repos/db/vector/flat/index.go` | `flat` | 暴力索引 |
| `adapters/repos/db/vector/flat/index.go` | `ShouldUpgrade` | 升级阈值判定 |
| `adapters/repos/db/vector/flat/index.go` | `AlreadyIndexed` | 已索引计数 |
| `adapters/repos/db/vector/dynamic/index.go` | `dynamic` | flat→hnsw 包装器 |
| `adapters/repos/db/vector/dynamic/index.go` | `upgradableIndexer` | 升级能力接口 |
| `adapters/repos/db/vector/dynamic/index.go` | `TryUpgrading` | CAS 抢占升级 |
| `adapters/repos/db/vector/dynamic/index.go` | `verdictUpgraded` | 升级完成 verdict |
| `adapters/repos/db/vector/dynamic/index.go` | `upgradingMarkerKey` | 升级中断标记键 |

## 参考

- [Weaviate 源码：vector/dynamic/index.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/dynamic/index.go)
- [Weaviate 源码：vector/compressionhelpers/product_quantization.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/vector/compressionhelpers/product_quantization.go)
- [乘积量化论文（arXiv:1707.03401）](https://arxiv.org/abs/1707.03401)
- [PostgreSQL TOAST 存储策略](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

量化与动态升级与主核（多模态数据库内核 `engine/db/`）在「**存储格式切换如何安全持久**」这个问题上同构。

**其一，PQ/SQ vs TOAST 压缩。** `ProductQuantizer`/`ScalarQuantizer` 把浮点向量压成字节，对应 PG 的 TOAST 压缩与 `SET STORAGE`——**逻辑值不变、物理表示改变**。

**其二，查表 vs 预计算缓存。** `DistanceLookUpTable` 把距离计算化为表查找，对应 PG 的 `pg_statistic` 让 planner 免于扫描。

**其三，flat→hnsw vs heap→index。** `ShouldUpgrade` 按数据量切换结构，对应 PG 的小表 Seq Scan 到大表 Index Scan。

**其四，双命名空间状态 vs `pg_index.indisvalid`。** `upgradingMarkerKey` 与 `verdictUpgraded` 分离，对应 PG 把「构建中」与「可用」分成 `indisready`/`indisvalid` 两位。

**其五，loud fail vs 损坏检测。** 旧二进制遇污染桶报「vector lengths don't match」，对应 PG 的 `amcheck` 扩展主动发现结构损坏。

**而有一处主核明显更强：存储参数与状态可查询。** PG 的 `pg_settings.source`、`ALTER TABLE ... SET STORAGE`、`pg_index.indisvalid` 都能 SQL 查询；Weaviate 的量化配置与升级 verdict 藏在 bolt 命名空间。

对 agent 的五条启示：其一，热路径查表化；其二，量化参数预乘；其三，长任务用双命名空间状态机；其四，中断后 loud fail；其五，配置与状态可查询。
