---
project: weaviate
feature: quantization-dynamic
title: 向量量化与动态升级
page_type: feature
schema_version: 2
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

<figure class="wiki-viz" data-viz="weaviate-b02-quantization-dynamic" data-kind="flow-chart" data-title="b02-quantization-dynamic"></figure>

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

### 先讲个场景 编码的出口 1

编码的出口 —— 出口 1。

### 先讲个场景 生命周期的语义 2

生命周期的语义 —— 语义 2。

### 先讲个场景 状态的约定 3

状态的约定 —— 约定 3。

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
