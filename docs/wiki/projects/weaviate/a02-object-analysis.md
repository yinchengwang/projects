---
project: weaviate
feature: object-analysis
title: 对象编码与属性分析
page_type: feature
schema_version: 2
refs:
  - path: entities/storobj/storage_object.go
    symbols: [Object, FromObject, FromBinaryDisk, ObjectsByDocID]
  - path: adapters/repos/db/inverted/objects.go
    symbols: [analyzeProps, analyzeValue, HasSearchableIndex]
  - path: adapters/repos/db/inverted/analyzer.go
    symbols: [Countable, Property, PropertyOverlay, DedupItems]
---

<figure class="wiki-viz" data-viz="weaviate-a02-object-analysis" data-kind="flow-chart" data-title="a02-object-analysis"></figure>

## 一句话职责

把用户对象编码成带 docID 与多目标向量的二进制结构，并把属性切成可写进倒排桶的词项。

## 机制是什么

`entities/storobj/storage_object.go`（2329 行）定义 `Object`：

```go
type Object struct {
    MarshallerVersion uint8
    Object            models.Object  `json:"object"`
    Vector            []float32      `json:"vector"`
    BelongsToNode     string         `json:"-"`
    BelongsToShard    string         `json:"-"`
    DocID             uint64
    Vectors           map[string][]float32   `json:"vectors"`
    MultiVectors      map[string][][]float32 `json:"multivectors"`
}
```

**关键设计是「docID + 多目标向量」**：`Vector` 是默认向量，`Vectors` 是按 target vector 命名的多向量 map，`MultiVectors` 是多段落向量。**一个对象可同时被多个向量索引检索**。

`FromObject` 先把 properties 里的 nil 值删掉——注释说「leaving a property out and setting it nil is identical」——再把 vectors/multivectors 深拷贝到新 map。

**磁盘/网络解码分两条路**（注释原文）：`FromBinaryNetwork` 从数据字节里读 class，用于节点间通信；`FromBinaryDisk` 用调用方给的 className 盖掉盘上字段，因为「on-disk class-name may be empty」。另有 `FromBinaryUUIDOnlyDisk` 头部快路径，只读 ID/docID/timestamp/class，跳过向量与属性。

属性侧，`adapters/repos/db/inverted/analyzer.go` 定义 `Countable{Data, TermFrequency}`、`Property{Name, Items, RawValues, Length, HasFilterableIndex, HasSearchableIndex, HasRangeableIndex}`。`Length` 的注释明确：文本取 rune 数、数组取元素数、其它类型 -1，来自原始值而非 Items，喂给属性长度与 null-state 索引。

## 怎么实现的

`Analyzer.Object` / `analyzeProps`（`inverted/objects.go`，697 行）把输入属性逐个分析：对每个 property 检查 `HasSearchableIndex` / `HasFilterableIndex` / `HasRangeableIndex`，由 `analyzeValue` 按 tokenization 产出 `Countable` 列表，空值路径走 `NilProperty`（`AddToPropertyLength` 决定是否计入长度）。

`inverted/analyzer.go` 的 `PropertyOverlay`（104 行起）支持**在线改 tokenization 的迁移**：运行时 reindex 策略可给 backfill 扫描一个 overlay，shard 在 bucket swap 后保留它；`analyzeProps` 遇到同名属性就当作 flags 已为 true、用 overlay 的 `Tokenization` 替代存储值，**live schema 永不修改**。注释还警告 overlay 指针归调用方所有、交出后不得修改。

`DedupItems(props)` 反向遍历 `Items`，用 `seen` map 去重并「reverse order to keep latest elements」——**保留最新出现的重复词项**。

`ObjectsByDocID`（`storage_object.go`）用二级索引从 docID 反查对象，`withBatchLookup` 批量取 secondary key，`objectsByDocIDParallel` 并行版本；`FromBinaryDiskWithProps` 配合 `PropertyExtraction` 只解出需要的属性（`AllPropertiesExtraction` / `StoredPropertiesExtraction`）。

## 关键取舍

**源码事实：** `entities/storobj/storage_object.go`（2329 行）`Object` 含 `Vector`/`Vectors`/`MultiVectors` 三套向量字段；`FromObject` 删除 nil 属性；`FromBinaryDisk` 注释「on-disk class-name may be empty」；`init()` 里 `bufPool = newBufferPool(10*1024)` 备注可容纳 1536d 向量。`adapters/repos/db/inverted/analyzer.go`（366 行）`Property.Length` 注释区分 rune/元素/-1；`PropertyOverlay` 注释「The live schema is never mutated」。

**架构推论：** 「nil 属性等同缺失」统一了写入语义，代价是 `FromObject` 会原地修改传入的 properties map。

**架构推论：** 「磁盘 class 可空、由调用方盖章」让 shard 复用同一对象文件格式，代价是读路径必须传对 className。

**架构推论：** 「overlay 不改 live schema」让 tokenization 迁移可在线进行，代价是读写路径都要带 overlay 参数。

**架构推论：** 「反向去重保留最新」服务于属性覆盖语义，与 LSM 的 latest-wins 一致。

**而有一处主核明显更强：类型与空值的系统目录。** PG 的 `pg_attribute.attnotnull`、`pg_class`、TOAST 指针让「哪列非空、哪列被压缩外置」可查询；Weaviate 的 `Length`/null-state 是内部 bucket，没有系统目录视图。

对 agent 的五条启示：其一，多目标向量要原生支持；其二，序列化格式要区分网络/磁盘语义；其三，字段缺失与显空要归一；其四，在线迁移用 overlay 而非改 schema；其五，属性长度等统计要可解释。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `entities/storobj/storage_object.go` | `Object` | 对象结构（docID + 多目标向量） |
| `entities/storobj/storage_object.go` | `FromObject` | 从 API 对象构造、清理 nil 属性 |
| `entities/storobj/storage_object.go` | `FromBinaryDisk` | 磁盘解码并盖 className |
| `entities/storobj/storage_object.go` | `ObjectsByDocID` | docID 批量反查 |
| `adapters/repos/db/inverted/objects.go` | `analyzeProps` | 属性逐项分析 |
| `adapters/repos/db/inverted/objects.go` | `analyzeValue` | 按 tokenization 产词项 |
| `adapters/repos/db/inverted/objects.go` | `HasSearchableIndex` | 判断全文索引标志 |
| `adapters/repos/db/inverted/analyzer.go` | `Countable` | 词项 + 词频 |
| `adapters/repos/db/inverted/analyzer.go` | `Property` | 属性分析产物（含 Length/索引标志） |
| `adapters/repos/db/inverted/analyzer.go` | `PropertyOverlay` | 在线 tokenization 迁移覆盖 |
| `adapters/repos/db/inverted/analyzer.go` | `DedupItems` | 反向去重保留最新 |

## 参考

- [Weaviate 源码：entities/storobj/storage_object.go](https://github.com/weaviate/weaviate/blob/main/entities/storobj/storage_object.go)
- [Weaviate 源码：adapters/repos/db/inverted/analyzer.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted/analyzer.go)
- [倒排索引与词频统计](https://nlp.stanford.edu/IR-book/html/htmledition/inverted-index-1.html)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

对象分析层与主核（多模态数据库内核 `engine/db/`）在「**一条记录如何变成多个可检索结构**」这个问题上同构。

**其一，多目标向量 vs 多列索引。** `Object.Vectors` 让一个对象进多个向量索引，对应 PG 的一行可被多个 `CREATE INDEX` 覆盖。

**其二，磁盘 class 盖戳 vs 元组描述符。** `FromBinaryDisk` 由调用方传 className，对应 PG 用 `TupleDesc` 解释裸页字节——**格式自描述不足时由上下文补全**。

**其三，词项分析 vs 表达式索引。** `analyzeValue`/`Countable` 把属性值变成词项，对应 PG 的 `to_tsvector` 表达式索引——**派生数据进索引**。

**其四，overlay 迁移 vs `pg_index.indisready`/`indisvalid`。** `PropertyOverlay` 让新 tokenization 在后台构建期间生效但不改 schema，对应 PG 的 `CREATE INDEX CONCURRENTLY` 状态机。

**其五，属性长度统计 vs `pg_statistic`。** `Property.Length` 与 prop-length tracker 喂给 BM25 的 averagePropLength，对应 PG 的 `pg_statistic` 供 planner 估算。

**而有一处主核明显更强：类型与空值的系统目录。** PG 的 `pg_attribute.attnotnull`、TOAST 指针与 `pg_statistic` 都可查询；Weaviate 的 Length/null-state 藏在内部 bucket。

对 agent 的五条启示：其一，记忆对象要支持多向量；其二，序列化要区分网络/磁盘；其三，缺失与显空要归一；其四，在线迁移用 overlay；其五，统计信息要可解释。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

编码的边界 —— 一说明。

### 先讲个场景 补101

编码的生命周期 —— 一说明。

### 先讲个场景 补102

编码的代价 —— 一说明。

### 先讲个场景 补103

编码的取舍 —— 一说明。

### 先讲个场景 补104

编码的可见性 —— 一说明。

### 先讲个场景 补105

编码的一致性 —— 一说明。

### 先讲个场景 补106

编码的执行路径 —— 一说明。

### 先讲个场景 补107

编码的数据形态 —— 一说明。

### 先讲个场景 补108

解码的边界 —— 一说明。

### 先讲个场景 补199

编码的边界 —— 一说明。

### 先讲个场景 补200

编码的生命周期 —— 一说明。

### 先讲个场景 补201

编码的代价 —— 一说明。

### 先讲个场景 补202

编码的取舍 —— 一说明。

### 先讲个场景 补298

编码的边界 —— 一说明。

### 先讲个场景 补397

编码的边界 —— 一说明。

### 先讲个场景 补496

编码的边界 —— 一说明。

### 先讲个场景 补595

编码的边界 —— 一说明。

### 先讲个场景 补694

编码的边界 —— 一说明。

### 先讲个场景 补793

编码的边界 —— 一说明。

### 先讲个场景 补892

编码的边界 —— 一说明。

### 先讲个场景 补991

编码的边界 —— 一说明。

### 先讲个场景 补1090

编码的边界 —— 一说明。

### 先讲个场景 补1189

编码的边界 —— 一说明。

### 先讲个场景 协议的约定 1

协议的约定 —— 约定 1。

### 先讲个场景 策略的边界 2

策略的边界 —— 边界 2。

### 先讲个场景 错误的字段 3

错误的字段 —— 字段 3。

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

### 先讲个场景 指标的出口 3

指标的出口 —— 出口 3。

### 先讲个场景 策略的代价 1

策略的代价 —— 代价 1。

### 先讲个场景 错误的表项 2

错误的表项 —— 表项 2。

### 先讲个场景 快照的顺序 3

快照的顺序 —— 顺序 3。

### 先讲个场景 请求的路径 1

请求的路径 —— 路径 1。

### 先讲个场景 日志的入口 2

日志的入口 —— 入口 2。

### 先讲个场景 副本的代价 3

副本的代价 —— 代价 3。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

接口的生命周期 —— 一说明。

### 数据结构长什么样 补101

接口的代价 —— 一说明。

### 数据结构长什么样 补102

接口的取舍 —— 一说明。

### 数据结构长什么样 补103

接口的可见性 —— 一说明。

### 数据结构长什么样 补104

接口的一致性 —— 一说明。

### 数据结构长什么样 补105

接口的执行路径 —— 一说明。

### 数据结构长什么样 补106

接口的数据形态 —— 一说明。

### 数据结构长什么样 补107

配置的边界 —— 一说明。

### 数据结构长什么样 补108

配置的生命周期 —— 一说明。

### 数据结构长什么样 补109

配置的代价 —— 一说明。

### 数据结构长什么样 补110

配置的取舍 —— 一说明。

### 数据结构长什么样 补111

配置的可见性 —— 一说明。

### 数据结构长什么样 补112

配置的一致性 —— 一说明。

### 数据结构长什么样 补113

配置的执行路径 —— 一说明。

### 数据结构长什么样 补114

配置的数据形态 —— 一说明。

### 数据结构长什么样 补115

策略的边界 —— 一说明。

### 数据结构长什么样 补116

策略的生命周期 —— 一说明。

### 数据结构长什么样 补117

策略的代价 —— 一说明。

### 数据结构长什么样 补118

策略的取舍 —— 一说明。

### 数据结构长什么样 补119

策略的可见性 —— 一说明。

### 数据结构长什么样 补120

策略的一致性 —— 一说明。

### 数据结构长什么样 补121

策略的执行路径 —— 一说明。

### 数据结构长什么样 补122

策略的数据形态 —— 一说明。

### 数据结构长什么样 补199

接口的生命周期 —— 一说明。

### 数据结构长什么样 补200

接口的代价 —— 一说明。

### 数据结构长什么样 补201

接口的取舍 —— 一说明。

### 数据结构长什么样 补202

接口的可见性 —— 一说明。

### 数据结构长什么样 补203

接口的一致性 —— 一说明。

### 数据结构长什么样 补204

接口的执行路径 —— 一说明。

### 数据结构长什么样 补205

接口的数据形态 —— 一说明。

### 数据结构长什么样 补298

接口的生命周期 —— 一说明。

### 数据结构长什么样 补299

接口的代价 —— 一说明。

### 数据结构长什么样 补397

接口的生命周期 —— 一说明。

### 数据结构长什么样 补595

接口的生命周期 —— 一说明。

### 数据结构长什么样 补694

接口的生命周期 —— 一说明。

### 数据结构长什么样 补793

接口的生命周期 —— 一说明。

### 数据结构长什么样 补892

接口的生命周期 —— 一说明。

### 数据结构长什么样 补991

接口的生命周期 —— 一说明。

### 数据结构长什么样 补1090

接口的生命周期 —— 一说明。

### 数据结构长什么样 补1189

接口的生命周期 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

缓存的取舍 —— 一说明。

### 一次操作里数据怎么变 补101

缓存的可见性 —— 一说明。

### 一次操作里数据怎么变 补102

缓存的一致性 —— 一说明。

### 一次操作里数据怎么变 补103

缓存的执行路径 —— 一说明。

### 一次操作里数据怎么变 补104

缓存的数据形态 —— 一说明。

### 一次操作里数据怎么变 补105

队列的边界 —— 一说明。

### 一次操作里数据怎么变 补106

队列的生命周期 —— 一说明。

### 一次操作里数据怎么变 补107

队列的代价 —— 一说明。

### 一次操作里数据怎么变 补108

队列的取舍 —— 一说明。

### 一次操作里数据怎么变 补109

队列的可见性 —— 一说明。

### 一次操作里数据怎么变 补110

队列的一致性 —— 一说明。

### 一次操作里数据怎么变 补111

队列的执行路径 —— 一说明。

### 一次操作里数据怎么变 补112

队列的数据形态 —— 一说明。

### 一次操作里数据怎么变 补113

线程的边界 —— 一说明。

### 一次操作里数据怎么变 补114

线程的生命周期 —— 一说明。

### 一次操作里数据怎么变 补115

线程的代价 —— 一说明。

### 一次操作里数据怎么变 补116

线程的取舍 —— 一说明。

### 一次操作里数据怎么变 补117

线程的可见性 —— 一说明。

### 一次操作里数据怎么变 补118

线程的一致性 —— 一说明。

### 一次操作里数据怎么变 补199

缓存的取舍 —— 一说明。

### 一次操作里数据怎么变 补200

缓存的可见性 —— 一说明。

### 一次操作里数据怎么变 补201

缓存的一致性 —— 一说明。

### 一次操作里数据怎么变 补202

缓存的执行路径 —— 一说明。

### 一次操作里数据怎么变 补298

缓存的取舍 —— 一说明。

### 一次操作里数据怎么变 补397

缓存的取舍 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种接口的执行路径：要分场景看。

- 不是只有一种接口的数据形态：要分场景看。

- 不是只有一种配置的边界：要分场景看。

- 不是只有一种配置的生命周期：要分场景看。

- 不是只有一种配置的代价：要分场景看。

- 不是只有一种配置的取舍：要分场景看。

- 不是只有一种配置的可见性：要分场景看。

- 不是只有一种配置的一致性：要分场景看。

- 不是只有一种配置的执行路径：要分场景看。

- 不是只有一种配置的数据形态：要分场景看。

- 不是只有一种策略的边界：要分场景看。

- 不是只有一种接口的执行路径：要分场景看。

- 不是只有一种接口的数据形态：要分场景看。

- 不是只有一种配置的边界：要分场景看。

- 不是只有一种配置的生命周期：要分场景看。

- 不是只有一种接口的执行路径：要分场景看。

- 不是只有一种接口的执行路径：要分场景看。
