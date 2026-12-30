---
project: bleve
feature: index-interface
title: 索引接口与实现装配
page_type: feature
schema_version: 2
refs:
  - path: ./index.go
    symbols: [Index, New, Open, NewUsing, Batch, NewMemOnly]
  - path: ./index_impl.go
    symbols: [indexImpl, newIndexUsing, openIndexUsing, storePath, Index, Delete]
  - path: ./index_meta.go
    symbols: [indexMeta, metaFilename, newIndexMeta, openIndexMeta, indexMetaPath]
---

<figure class="wiki-viz" data-viz="bleve-a01-index-interface" data-kind="flow-chart" data-title="Bleve 索引接口：窄接口与能力探测的三层装配"></figure>

## 一句话职责
定义「一个索引」对外必须提供哪些读写能力，并把一次新建或打开装配成 indexImpl → 底层 index.Index → KV 后端的三层结构，同时把索引类型与存储类型写进索引目录里的元数据文件。

场景一：bleve.New(path, mapping) —— 按默认索引类型与默认 KV 建索引。

场景二：Open(path) —— 从已有目录读回 index_meta.json 重建。

场景三：在线拷贝 —— 实现必须满足 IndexCopyable 扩展接口。

这一页讲三件事：窄接口与扩展接口（机制）、三级装配链（实现）、以及确认开关与兼容性（取舍）。

## 先讲个场景
### 为什么主接口要窄

Bleve 的 Index 接口只有二十来方法，按六簇分：写入、读取、检索、字典枚举、内部键、生命周期。可选能力（拷贝、同义词、训练、统计、回调、逐文件复制）各自是一个扩展接口 —— 装不上就退化成通用路径或直接报错，而不是让每个实现都写一堆空函数。

### 三种构造入口与它们的关系

New（默认类型 + 默认 KV）、NewMemOnly（固定 upside_down + 默认内存 KV）、NewUsing（显式 indexType/kvstore/kvconfig）、Open/OpenUsing（从已有目录读回元数据重建）。四条路最终都汇到 newIndexUsing 或 openIndexUsing。

### 场景四：用 NewUsing 指定 scorch 与 boltdb

NewUsing(path, mapping, scorch, boltdb, cfg) —— 显式选索引实现与 KV 后端，scorch 是段式实现、boltdb 是持久化 KV。cfg 里可写 create_if_missing 之类选项。

### 场景五：在线拷贝索引

调用方想克隆一个索引：先做类型断言 i.(IndexCopyable)，成功才调 Copy()；失败只能走「重建 + 重灌」的退化路径。

### 场景六：更新字段映射

运行时想给索引加字段：设 option updated_mapping、UpdateFields 算差量，再 Open。要求底层实现满足 UpdateIndex 接口。

## 数据结构长什么样
六簇方法：写入（Index/Delete/NewBatch/Batch）、读取（Document/DocCount）、检索（Search/SearchInContext）、字典枚举（Fields/FieldDict/FieldDictRange/FieldDictPrefix）、内部键（GetInternal/SetInternal/DeleteInternal）、生命周期（Close/Name/SetName/Advanced）。

扩展接口：IndexCopyable、SynonymIndex、TrainableIndex、InsightsIndex、IndexWithCallbacks、IndexFileCopyable —— 调用方用 Go 类型断言探测。

indexImpl 只有八个字段：path、name、meta、i、m、mutex、open、stats。它是门面，不持有索引结构，写操作全部转发。

### Index 接口的六簇方法

写入簇：Index、Delete、NewBatch、Batch；读取簇：Document、DocCount；检索簇：Search、SearchInContext；字典枚举簇：Fields、FieldDict、FieldDictRange、FieldDictPrefix；内部键簇：GetInternal、SetInternal、DeleteInternal；生命周期簇：Close、Name、SetName、Advanced。

### 扩展接口清单

IndexCopyable（在线拷贝）、SynonymIndex（写同义词定义）、TrainableIndex（向量索引训练）、InsightsIndex（词频与聚类质心统计）、IndexWithCallbacks（文件写入者登记）、IndexFileCopyable（逐文件复制）。调用点用类型断言探测。

### indexImpl 的八个字段

path、name、meta、i、m、mutex、open、stats。它只是门面 —— 不持有索引结构，所有写操作转发给底层实现。

### indexMeta 与落盘形态

index_meta.json 记录 storage（KV 后端名）与 index_type（索引类型名）；真正的键值数据在 storePath 常量命名的 store 子目录里。一个目录 + 一个元数据文件 + 一个 store 子目录。

### Batch 这个一等公民

Batch 是「先攒后交」：Index 不做任何索引动作，只把 MapDocument 的结果塞进内部 index.Batch，同时累加 lastDocSize 与 totalSize。它携带 SetInternal/DeleteInternal 操作，Merge 合并、Reset 清空复用。

### indexImpl 的字段作用

path 是索引目录（空 = 内存），name 是索引名，meta 是读回来的索引元数据，i 是底层 index.Index 实现，m 是映射（mapping.IndexMapping），mutex 保护 open 位与统计，stats 是索引统计。

### 映射的三件套

索引映射包含：类型映射（文档类型 → 字段映射）、默认类型、默认分析器、以及具名分析器表。字段映射决定每个字段的分析、index/store/facet 属性。

### 统计与索引名

stats（IndexStat）保存索引的全局统计（更新次数、查询数、各段大小等）；Name/SetName 给索引起名 —— 存进 index_meta.json。

### 索引目录的三个组成

一个索引目录里：index_meta.json（元数据）、store/（KV 数据，名字来自 storePath 常量）、以及 scorch 的段文件。内存索引没有这些。

### mapping 的校验时机

mapping.Validate() 在 newIndexUsing 的第一步就调用 —— 具名分析器、日期解析器都实例化一遍，名字写错在此失败。

### Batch 累加的两个字段

lastDocSize（上一文档大小）、totalSize（批内累计大小）—— 由 LastDocSize()/TotalDocsSize() 访问。还有 internal 相关的操作（SetInternal/DeleteInternal）。

### registry：类型注册表

indexType 与 kvstore 各有一张全局注册表（registry 包）。构造函数按名字查表：查不到返回 ErrorUnknownIndexType / ErrorUnknownKVStore —— 这就是为什么名字必须注册过。

### Index 与底层 index.Index 的区别

Index 是 Bleve 层（带映射、批、分析器），index.Index 是 bleve_index_api 层（笨的、只认 Document/Field/TokenStream）。bleve 用适配层把前者翻成后者。

### 索引实例的并发模型

indexImpl 的 mutex 保护 open 位与统计；读操作可并发，写操作由底层索引自己保证串行。所以「Close 与新请求同时到达」靠 mutex 挡。

## 一次操作里数据怎么变
newIndexUsing：mapping.Validate() → 建 indexMeta 并立刻落盘 → 往 kvconfig 注入三个键（create_if_missing、error_if_exists、path）→ registry.IndexTypeConstructorByName 取构造函数 → 构造并 Open → 把映射序列化写进内部键 util.MappingInternalKey → 置 open 位、登记统计表。

openIndexUsing 三类兼容：IndexType 为空回退 upside_down；runtimeConfig 覆盖元数据 Config；updated_mapping 用 DeletedFields 算差量调 UpdateFields。

Batch.Index 只把 MapDocument 结果塞进内部 index.Batch，同时累加 lastDocSize 与 totalSize；Batch.Merge/Reset。

### 一次 newIndexUsing 的装配链

mapping.Validate() → 建 indexMeta 并立刻落盘 → 往 kvconfig 注入 create_if_missing、error_if_exists、path 三个键 → registry.IndexTypeConstructorByName 取构造函数 → 构造并 Open() → 把映射序列化写进内部键 util.MappingInternalKey → 置 open 位、登记全局索引统计表。

### 一次 openIndexUsing 的兼容处理

IndexType 为空的老索引回退成 upside_down；runtimeConfig 与元数据的 Config 合并（后者默认、前者覆盖）；updated_mapping 分支要求实现满足 UpdateIndex 接口，用 DeletedFields 算字段差量调 UpdateFields。

### 一次文档写入的路径

Index(id, data) → 映射（mapping.DocumentMapping.Mapping）→ 分析器切 token → 生成 TokenStream → 交给底层实现写入。分析器由映射里「具名分析器」登记。

### 一次内部键的读写

GetInternal/SetInternal/DeleteInternal 让调用方在索引里存任意字节：映射就存在 util.MappingInternalKey 上，scorch 快照里有 internal map 随快照落盘与回滚。

### 一次单条 Index 调用的开销

Index(id, data) 要先 MAP（映射文档）+ ANALYZE（分析字段）+ 生成 batch → 交给底层。单条调用与 Batch 的区别只是「立即提交」还是「先攒一批」。

### 一次 Close 的收尾

Close 置 open=false、关底层索引（段提交/刷盘）。之后再调用 Index 会报越界或索引已关闭；Rebuild/Swap 这类接管操作要先 Close。

### 一次 Search 的入口

Search 把 SearchRequest 交给底层 searcher，返回 SearchResult（命中数 + 命中列表 + 计时）。

### 一次 kvconfig 注入的三个键

create_if_missing、error_if_exists、path —— 由 newIndexUsing 注入，决定 KV 后端怎么打开。

### 一次 upsert

Index 同一个 id 第二次调用 → 底层用新文档替换旧文档（旧版本的索引项被移除）。

### 一次映射变更（updated_mapping）

映射 JSON 变了 → 解析成 IndexMappingImpl → 要求底层实现是 UpdateIndex（否则报 unupdatable index）→ OpenMeta 读旧元数据 → DeletedFields 算字段差量 → UpdateFields 落差量 → 再 Open。

### 一次 Delete

Delete(id) 删除文档 —— 底层把该文档的索引项移除（段里打删除位，后续合并时清理）。

### 一次 Batch 的提交

Batch.Reset() 清空；Batch.Index 攒入；最后交给索引的 Batch(b) 一次性分析并写入 —— 这就是「先攒后交」。

### 一次索引名变更

SetName 把新名字写回 index_meta.json —— 只是元数据变更，不影响已存数据。

## 边界与常见误解
内存索引是退化分支：path 为空时 kvconfig 的 path 置空；NewMemOnly 固定用 upside_down 与默认内存 KV（旧代行式实现）。

内部键是状态的一部分：映射就存在 util.MappingInternalKey 上；scorch 快照里的 internal map 随快照落盘与回滚。

打开成功后从 reader.GetInternal 读回映射并 Validate：映射的唯一真相在索引内部，不在调用方内存里。

- 内存索引走的是旧代行式实现

NewMemOnly 直接把 upside_down 与默认内存 KV 传下去 —— 不是段式实现。所以内存索引的行为/性能与磁盘索引不同。

- 映射的唯一真相在索引内部

打开成功后从 reader.GetInternal 读回映射并 Validate —— 调用方内存里那份只是副本，改它不会生效（除非走 UpdateFields 流程）。

- 批量写不是一句 for 循环

在这套 API 里 Batch 是一等公民：文档分析、段生成、落盘都按批做。

- 类型断言的用法

IndexCopyable 等扩展接口的探测是 if c, ok := i.(IndexCopyable); ok { ... } —— 实现方不必支持全部扩展，调用方按需退化。

- 索引类型与存储类型是不同的注册表

indexType（upside_down/scorch）与 kvstore（boltdb/mossStore/memStore）是两套注册表；index_meta.json 里分别记 index_type 与 storage。

- 元数据里 schema 版本

index_meta.json 带版本；升级 Bleve 时旧索引要能从老版本读入（那就是「三类兼容」的由来）。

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
