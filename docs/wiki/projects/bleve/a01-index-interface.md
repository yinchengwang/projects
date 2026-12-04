---
project: bleve
feature: index-interface
title: 索引接口与实现装配
page_type: feature
schema_version: 1
refs:
  - path: ./index.go
    symbols: [Index, New, Open, NewUsing, Batch, NewMemOnly]
  - path: ./index_impl.go
    symbols: [indexImpl, newIndexUsing, openIndexUsing, storePath, Index, Delete]
  - path: ./index_meta.go
    symbols: [indexMeta, metaFilename, newIndexMeta, openIndexMeta, indexMetaPath]
---
## 一句话职责

定义「一个索引」对外必须提供哪些读写能力，并把一次新建或打开装配成 `indexImpl` → 底层 `index.Index` → KV 后端的三层结构，同时把索引类型与存储类型写进索引目录里的元数据文件。

## 机制是什么

Bleve 的对外契约只有 `Index` 一个接口，方法按用途分成六簇：写入 `Index`、`Delete`、`NewBatch`、`Batch`；读取 `Document`、`DocCount`；检索 `Search`、`SearchInContext`；字典枚举 `Fields`、`FieldDict`、`FieldDictRange`、`FieldDictPrefix`；内部键值 `GetInternal`、`SetInternal`、`DeleteInternal`；生命周期 `Close`、`Name`、`SetName`、`Advanced`。

这套设计的核心手法是**主接口保持窄、能力用扩展接口探测**。同文件里另有 `IndexCopyable`（在线拷贝）、`SynonymIndex`（写同义词定义）、`TrainableIndex`（向量索引训练）、`InsightsIndex`（词频与聚类质心统计）、`IndexWithCallbacks`（文件写入者登记）、`IndexFileCopyable`（逐文件复制）。调用点用 Go 的类型断言探测能力，装不上就退化成通用路径或直接报错，而不是把二十几个方法全塞进主接口、逼所有实现都写空函数。

构造入口有四个层次：`New` 用配置里的默认索引类型与默认 KV 存储；`NewMemOnly` 固定用 `upside_down` 与默认内存 KV；`NewUsing` 让调用方显式指定 `indexType`、`kvstore` 与 `kvconfig`；`Open`/`OpenUsing` 从已有目录读回元数据重建。落盘形态是「一个目录 + 一个元数据文件 + 一个 store 子目录」：`index_meta.json` 记 `storage`（KV 后端名）与 `index_type`（索引类型名），真正的键值数据在 `storePath` 常量命名的子目录里。

`indexImpl` 是门面，字段只有 path、name、meta、底层 i、映射 m、mutex、open、stats 八个。它不持有任何索引结构，所有写操作都转发给底层实现，所以「换索引类型」对上层是透明的。

写入口除了单条的 `Index`/`Delete` 之外还有 `Batch`，它是一个「先攒后交」的容器：`Batch.Index` 不做任何索引动作，只把 `MapDocument` 的结果塞进内部 `index.Batch`，同时累加 `lastDocSize` 与 `totalSize` 两个体量统计（`LastDocSize`/`TotalDocsSize` 就是给它们开的访问器）。`Batch` 还携带 `SetInternal`/`DeleteInternal` 的操作、`Merge` 可以把另一个批并进来、`Reset` 清空复用。因此「批量写」在这套 API 里不是一句 `for` 循环，而是一等公民——文档分析、段生成、落盘都按批做。

内部键（internal）是这套接口里容易被忽略的一条通道：`GetInternal`/`SetInternal`/`DeleteInternal` 让调用方能在索引里存任意字节。索引自己的映射就存在 `util.MappingInternalKey` 这个内部键上；`scorch` 的快照里也有一个 `internal` map 随快照一起落盘与回滚。也就是说内部键不是「旁挂的元数据」，而是索引状态的一部分——它参与快照、参与恢复、也参与回滚。

## 怎么实现的

新建路径 `newIndexUsing` 是一条固定顺序的装配链。第一步 `mapping.Validate()`，把映射里所有具名分析器、日期解析器都实例化一遍，名字写错在这里就失败。第二步建 `indexMeta` 并立刻落盘，源码注释直白地说「到这一步才有成功的希望，所以先存元数据」。第三步往 kvconfig 里注入三个键：`create_if_missing`、`error_if_exists`、`path`（值为 `indexStorePath` 拼出的 store 子目录）。第四步用 `registry.IndexTypeConstructorByName` 按名字取索引类型构造函数，取不到返回 `ErrorUnknownIndexType`。第五步构造并 `Open()`。第六步把映射序列化后写进内部键 `util.MappingInternalKey`，置 open 位，登记进全局的索引统计表。

内存索引是同一个函数的退化分支：path 为空时 kvconfig 的 `path` 置空，`NewMemOnly` 直接把 `upside_down` 与默认内存 KV 传下去。也就是说内存索引走的是旧代行式实现，而不是段式实现。

打开路径 `openIndexUsing` 要处理三类兼容。其一，元数据里 `IndexType` 为空的老索引回退成 `upside_down`，让升级前建的库还能开。其二，`runtimeConfig` 与元数据里的 `Config` 合并，后者提供默认值、前者覆盖。其三，`updated_mapping` 分支：把传入 JSON 解析成 `IndexMappingImpl`，要求底层实现满足 `index.UpdateIndex` 接口（不满足就报 unupdatable index），先 `OpenMeta()` 读元数据，再用 `DeletedFields` 比较新旧映射算出字段差量，调 `UpdateFields` 落差量，最后才正式 `Open()`。打开成功后从 `reader.GetInternal` 读回映射并 `Validate`，所以「映射」这件事的唯一真相在索引内部，不在调用方内存里。

写路径 `indexImpl.Index` 很短：建 `document.NewDocument(id)`、`m.MapDocument` 把任意 Go 值遍历成字段、`i.Update(doc)`。它**不做分析**——分词在底层 `Batch` 里由 `analysisQueue` 并行完成。`Delete` 直接转 `i.Delete(id)`，`Batch` 转 `i.Batch(b.internal)`。读路径每次 `i.Reader()` 取一个只读快照并 defer 关闭，写路径的 `mutex.RLock` 只保护 open 标志，因此并发行为完全由底层实现决定。

检索入口 `SearchInContext` 承担了门面该承担的编排：判是否要预搜（同义词展开、BM25 统计、KNN 命中）、按需装 `rescorer` 做分数融合、用回调计量 IO、把 `search_before` 反转成反向执行，最后交给 `buildTopNCollector`。

## 关键取舍

**源码事实：** `Index` 接口把 `GetInternal`/`SetInternal`/`DeleteInternal` 直接暴露给调用方，而索引自己的映射就是通过这三个方法存进内部键的——也就是说「目录」与「用户自定义元数据」共用同一条通道，没有独立命名空间。**源码事实：** 新建时先 `Save` 元数据、后打开底层索引，中途失败会在磁盘上留下一个只有 `index_meta.json` 的空目录。**源码事实：** 打开时若元数据缺少 `IndexType` 就静默回退 `upside_down`，这是一条为向后兼容留的硬编码分支，而不是配置项。**源码事实：** `updated_mapping` 只支持「算字段差量再落差量」这一种演进方式，差量计算失败或底层不支持就整体失败，不做部分更新。

**架构推论：** 「窄主接口 + 扩展接口探测」让新增能力不必改动任何既有实现，代价是能力发现全靠文档——调用方必须知道该断言哪个接口，编译器帮不上忙。

**架构推论：** 元数据只记「后端名 + 索引类型名」，重建完全依赖注册表；隐含约束是**任何自定义后端或索引类型都必须在打开前完成注册**，否则库在磁盘上、进程却打不开。

**架构推论：** 把映射写进索引内部而不是旁边放一份文件，避免了「映射与数据不一致」的经典故障；代价是改映射必须走专门的更新通道，且这条通道只覆盖字段增减。

**架构推论：** 索引类型与 KV 后端是**两个正交维度**，但默认配置把它们绑在一起（`New` 用 `Config.DefaultIndexType` 配 `Config.DefaultKVStore`，而 `NewMemOnly` 固定 `upside_down` 加默认内存 KV）。实际可用的组合是被实现约束的：`scorch` 自己管文件、不吃 KV 后端，`upside_down` 才需要 kvstore 名。所以「两个维度正交」只是接口层面的说法，语义层面它们强耦合。

**而有一处主核明显更强：catalog 的独立与事务性。** 主核 `engine/db/` 把 catalog 做成 L2 独立子系统，表、schema、根页指针都进 catalog，而 catalog 自己就是一张表、有自己的页链与 MVCC 版本；Bleve 的「目录」只是索引目录里一个 JSON 文件加一个内部键，既没有跨索引的元数据一致性，也没有事务化的 DDL。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index.go` | `Index` | 对外主接口，六簇能力全在一处声明 |
| `index.go` | `New` / `Open` | 用默认索引类型与默认 KV 新建 / 打开 |
| `index.go` | `NewUsing` | 显式指定索引类型、KV 后端与后端配置 |
| `index.go` | `NewMemOnly` | 纯内存索引，固定走 upside_down + 内存 KV |
| `index.go` | `Batch` | 批量写，附带回调与文档体量统计 |
| `index_impl.go` | `indexImpl` | 八字段门面，全部写读转发给底层 |
| `index_impl.go` | `newIndexUsing` | 新建装配链：校验映射 → 存元数据 → 注入 kvconfig → 建底层 → 存映射 |
| `index_impl.go` | `openIndexUsing` | 打开装配链：合并配置 → 兼容老类型 → 可选映射演进 → 读回映射 |
| `index_impl.go` | `storePath` | KV 数据子目录名，值为 `store` |
| `index_meta.go` | `indexMeta` | 元数据模型：storage / index_type / config |
| `index_meta.go` | `metaFilename` | 元数据文件名 `index_meta.json` |
| `index_meta.go` | `newIndexMeta` / `openIndexMeta` | 建 / 读元数据，读时带 `_temp` 恢复与文件读写回调 |
| `index_meta.go` | `indexMetaPath` | 由索引目录拼出元数据文件路径 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [Bleve 官方文档](https://blevesearch.com/docs/)
- [bleve_index_api 接口定义](https://github.com/blevesearch/bleve_index_api)
- [Go 标准库 encoding/json](https://pkg.go.dev/encoding/json)

## 与主核 / AI 的关系

与主核 `engine/db/` 对照，Bleve 的索引门面更像「驱动层」而主核更像「数据库」：前者把元数据摊在外面的 JSON 文件里，后者把目录做成可事务化的表。

**其一，元数据的落点决定演进能力。** Bleve 的 `index_meta.json` 只有三个键，`openIndexUsing` 靠「缺字段就填默认」处理老版本；主核的 catalog 是带页链与版本的表，DDL 与数据变更在同一套 WAL 里。做 agent 应用时同理：**凡是需要演进的状态，都要么进事务化的目录，要么至少带一个显式版本号**，别靠字段缺失做隐式推断。

**其二，能力探测优于接口膨胀。** `IndexCopyable`/`TrainableIndex` 这类扩展接口让新增能力零侵入；反过来说，agent 工具集若把所有可选能力都塞进一个统一 Tool 接口，会让每个实现都写一堆空返回。**主接口窄、可选能力用探测**是更可持续的结构。

**其三，配置合并要有明确优先级。** `openIndexUsing` 里元数据配置是底、runtimeConfig 是覆盖，两者平铺合并、同名覆盖。这种「底 + 覆盖」两源模型是可以直接照搬到 agent 运行时的：**默认配置、环境覆盖、请求级覆盖必须三层且顺序固定**，否则同一份 agent 在不同部署下行为漂移。

**其四，跨存储的「唯一真相」要选一处。** Bleve 把映射存在索引内部键里，打开时读回并校验；好处是不会出现映射与数据不一致，坏处是外部工具改不了。主核把 schema 放 catalog，允许运行时 DDL。选择哪一种取决于是否需要外部变更入口——**若允许外部改，就必须同时提供变更通道与校验**。

**其五，写路径分层要可观测。** `Index` 只做映射与转发、分析在 `Batch` 里并行，这让「索引耗时」被拆成分析时间与写入时间两个统计量。agent 的写路径同样应拆成「解析/校验」「分析/嵌入」「落库」三段分别计时，否则优化只能靠猜。
