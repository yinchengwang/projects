---
project: milvus
feature: index-loader-on-demand
title: 索引加载 IndexLoader 与按需加载
page_type: feature
schema_version: 2
refs:
  - path: internal/core/src/index/IndexLoader.h
    symbols: [IndexLoader, Load]
  - path: internal/core/src/index/contracts/Registry.h
    symbols: [LoaderEntry, LoaderRegistry, StaticLoaderProvider, IndexFamily, Lookup, Register]
  - path: internal/core/src/index/LoaderEntry.cpp
    symbols: [LoaderEntry, OpenIndexSource, CreateIndexLoader, SetSourceContext, Priority, Load]
  - path: internal/core/src/index/IndexLoadInput.h
    symbols: [IndexFiles, LegacyIndexSource, PackedIndexSource, OpenedIndexSource, IndexLoadRequest, Directory, Metadata]
  - path: internal/core/src/index/PackedIndexLoad.h
    symbols: [PackedPlanFn, PackedFinish, RunPackedIndexLoad, InspectPackedIndexFile]
  - path: internal/core/src/index/PackedIndexLoad-inl.h
    symbols: [RunPackedIndexLoad, FinishPackedLoad, CollectIndexFileTargets]
  - path: internal/core/src/index/IndexCacheConfig.h
    symbols: [IndexCacheConfig, meta, loaded_usage]
---

# 索引加载 IndexLoader 与按需加载

## 先讲个场景

一个集合可能有几百个 sealed 段，每段又为每个向量字段和标量字段各建了索引。查询节点收到一次搜索时，不可能把这几百段的所有索引文件一股脑读进内存——那等于把整个数据集的索引全量载入，内存瞬间爆掉。真正的做法是按需：哪个段的哪个字段索引被这次查询用到，才把那一份索引加载进来；冷段的索引只保留一个描述它的元数据，占几十字节，直到被访问才换入。更要紧的是，加载要能失败得快、失败得干净——文件格式版本不对应该在打开阶段就报错，而不是读到一半才崩；加载一半失败不能把半截文件留在缓存里。

Milvus 这一代把索引加载拆成了清晰的两段：先"准备"（打开存储源、解析元数据、生成 family 状态），再"装载"（消费源、分配目标、读 payload、初始化索引）。`LoaderEntry::Load` 是外部统一入口，`IndexLoader::Load` 是 family 内部契约，`RunPackedIndexLoad` 是新式 packed 格式的装载引擎。本页按这条真实链路讲，把"按需"落到缓存与换入这套机制上。需要先纠正清单选题里"按图载入"的措辞——源码里加载的单位是索引 entry（目录+元数据+payload 文件），"图"只是某些 family（如 HNSW）的索引内容，加载器本身不认识图结构，它只按 `IndexLoadPlan` 里列的 entry 读字节。

<figure class="wiki-viz" data-viz="milvus-loader-cache-layers" data-kind="cache-hierarchy" data-title="索引在盘、页缓存与内存之间的层级"></figure>

## 一句话职责

`LoaderEntry::Load` 按 family 注册表找到构造入口，打开索引源并创建 `IndexLoader`，再由 `IndexLoader::Load` 在给定的 `IndexCacheConfig` 缓存策略下把索引的元数据与 payload 装载成一个自持缓存与重载源的 `IndexPtr`；冷段在此之前只有描述元数据，热段才常驻内存。

## 机制是什么

### 准备与装载是两个独立阶段

`IndexLoader` 的注释把职责切得很干净：family 的 `Create` 入口负责校验与元数据解析，返回一个持有该 family 准备状态的 loader；`IndexLoader::Load` 才消费这份准备好的源、创建带缓存的索引。接口上有一条硬约束——`Load` 消费源**一次**（包括失败时），之后不得复用同一个 loader；失败要重试就必须重建 loader。为什么要这样？因为准备阶段持有的源（打开的输入流、解析好的目录）是独占的，一旦开始装载就被移动进索引对象，复用会导致状态错乱。这条约束把"可重试"的边界画在 loader 这一层，而不是让调用方小心翼翼地猜内部状态。

### family 注册表是无状态的

`LoaderRegistry` 持有进程级的 family 入口表，注册的是无状态的函数指针：`derive_caps`（从参数推导 reader 能力）、`create`（打开源并创建 loader）、可选的 `check_nested_compatible`。`LoaderEntry` 的 `operator bool` 要求 `derive_caps` 与 `create` 都非空才算可用。`LoaderRegistry::Lookup` 只返回函数指针，不打开源、不做 I/O；真正的 I/O 边界在 `LoaderEntry::Load`。`StaticLoaderProvider` 概念在编译期约束 family 实现者必须提供 `kFamily`、`DeriveCaps`、`Create`。这套设计让"选哪个 family"与"怎么加载这个 family"解耦——注册表只按名字派发，family 自己解析剩余参数。

### 源有两类：旧格式与 packed

`OpenedIndexSource` 是两选一的 `variant`：`LegacyIndexSource`（旧格式，持一个 `FileSource` 与是否异步的布尔）与 `PackedIndexSource`（新格式，持已解析的 entry 目录与索引元数据，以及同步或异步的 reader）。`IndexFiles` 描述未打开的路径与存储上下文；`OpenIndexSource` 根据 `storage_config` 的形状决定走哪条路：旧格式用 `V1RemoteSource::OpenAsync` 打开，packed 格式断言路径恰好一个、用 `MemFileManagerImpl` 打开输入流再构造 `IndexEntryReader`。这个分叉在源这一层完成，family  decoding 之前就选好了格式路径——这是兼容旧段的入口，不问内部猜。

### 缓存策略是显式入参

`IndexCacheConfig` 描述一个不可变索引代的准入估算与策略：缓存 key、缓存元数据 `meta`、`loaded_usage`（已装载占用）、`loading_overhead`（装载开销）、`storage_bytes`、`load_priority`、`shared_loading_overhead`。`IndexLoadRequest` 强制调用方显式提供这份配置——构造函数注释写明"持久化加载总是用缓存，调用方必须显式给策略"。这意味着"要不要常驻、占多少内存预算、什么优先级"是调用方（段加载器）的决策，加载器只执行。按需加载的"按需"就体现在这里：调用方只在段真正要被查询时才发起带缓存配置的加载请求。

<figure class="wiki-viz" data-viz="milvus-loader-load-steps" data-kind="step-machine" data-title="一次索引加载的推进步骤"></figure>

## 数据结构长什么样

### IndexLoadRequest 是完整的一次加载描述

`IndexLoadRequest` 持三个字段：`source`（`IndexFiles` 或已打开的 `OpenedIndexSource`）、`options`（`storage::LoadOptions`，含 `op_ctx` 优先级与取消令牌）、`cache`（`IndexCacheConfig`）。注释明确 `options.op_ctx` 在整个顶层加载期间借用；具体 loader 保留固定 options 时会把这个指针清空，并通过 `Load` 的单独参数收到 context。这避免了 loader 生命周期长于请求时持有一个悬空指针——context 是"借来用一下"，loader 是"自己持有"，两者边界划得很清楚。

### PackedIndexSource 把目录与读法定死

`PackedIndexSource` 的 `reader` 是 `IndexEntryReader`（同步）或 `AsyncIndexEntryReader`（异步）的 `variant`，reader 的替代项**固定传输模式**——不会在装载中途切换。`Directory()` 返回 reader 持有的 entry 位置目录，`Metadata()` 返回解析好的索引属性 JSON；两者都是 reader 的属性，不是每个 loader 的能力。前置条件：选中的 reader 非空且不被并发使用。这个结构让"目录与元数据属于源"成为不变量，family 不能假装自己能提供这些信息。

### IndexCacheConfig 把准入预算量化

`IndexCacheConfig` 的字段直接对应缓存准入判断：`loaded_usage` 与 `loading_overhead` 是 `cachinglayer::ResourceUsage`，`storage_bytes` 是磁盘占用，`load_priority` 决定装载优先级，`shared_loading_overhead` 记共享装载开销。段加载器在发起加载前用这些字段估算"把这份索引换进来要占多少"，再与内存上限比较——这就是"内存上限与全量索引的差由换入兜底"的落点：全量索引的元数据都登记着，但只有被准入的才真正装载。

### IndexLoadPlan 描述目标分配

`RunPackedIndexLoad` 接收一个 `PackedPlanFn`，它以目录、元数据、选项为输入返回一个 `IndexLoadPlan`。计划只分配目标（内存目标或文件目标），不读 payload。`PackedFinish` 是同步函数指针与异步 coroutine 函数指针的 `variant`，在所有目标写完后被调用做 family 的存储/索引初始化。`finish` 分两态是为了让同步 family 走内联路径、异步 family 自己卸载阻塞文件阶段。

### LegacyIndexSource 与 V1RemoteSource

旧格式的 `LegacyIndexSource` 只持一个 `shared_ptr<storage::FileSource>` 和一个 `use_async` 布尔。它描述的是"逻辑 entry 源文件"，由 `V1RemoteSource::OpenAsync` 打开，并把优先级与取消令牌设进远程源——注释说只有远程旧源保留准入优先级与取消状态。共享同一源的多个操作必须顺序执行；借用源适配器要求原持有者活得比这些调用久。这与 packed 源形成对照：后者把目录与元数据解析进 reader，前者仍把解析职责留给 family 的 loader。

### 两个 variant 的分工

这条加载链路由两个 `variant` 串起来：`OpenedIndexSource` 在 source 层选旧格式还是 packed，`PackedIndexSource.reader` 在 packed 内部选同步还是异步 reader。两层的正交性很关键——格式选择与传输选择互不干扰。若把两者揉成一个扁平的 `variant`，就必须为"旧格式+异步""packed+同步"等组合各自写分支；现在 `use_async` 是一个独立布尔、reader 是另一个 `variant`，`LoaderEntry::Load` 先定传输、再按格式打开，分支数从乘积降到和。

### 缓存 key 与重载源由索引自持

`IndexLoader::Load` 的注释强调返回的 `IndexPtr` "owns its cache and reload source independently"——索引对象自己持有缓存与重载入口，不依赖外部长期存在的 loader。这就是按需加载能"冷段只占元数据"的结构前提：调用方可以丢弃 loader，只留下一个带缓存 key 的索引代描述；真正装载时通过重载源重建内容。若索引还反向依赖 loader，loader 就必须一直存活，冷段也省不下内存。

## 怎么实现的

### 第 1 步：按 family 选入口

`LoaderEntry::Load` 先确定 `use_async`。若源是 `IndexFiles`，用 `files.context.use_async_load` 或全局 `LoadAsyncReadEnabled()` 决定，并把选择写回 context，保证执行器选择与存储打开用同一个快照。若源已打开，则看 `LegacyIndexSource::use_async` 或 `PackedIndexSource.reader` 是不是异步 reader。这步的意义是：传输模式一旦定下，后面所有阶段都遵守，不会中途变卦。

### 第 2 步：确定优先级与取消令牌

`Priority(context)` 把可选的运行时加载优先级映射成存储准入优先级：`runtime_load_priority` 非零或非空 context 时为 LOW，否则 HIGH。`OperationCancellationToken` 复制操作令牌；`OpenIndexSource` 与 `CreateIndexLoader` 各自调 `co_current_cancellation_token` 取调用方令牌，用 `folly::cancellation_token_merge` 合并，并在关键节点 `ThrowIfCancelled`。取消因此能从最外层的请求一路传到存储打开——查询被取消时，不会白等一个已经没人要的索引加载。

### 第 3 步：打开源

`OpenIndexSource` 分两条主路。旧格式：`V1RemoteSource::OpenAsync` 打开文件源，`SetLegacyContext` 把优先级与令牌设进远程源，返回 `LegacyIndexSource`。packed 格式：断言只有一个路径，`MemFileManagerImpl::OpenInputStream`（同步）或 `OpenInputStreamAsync`（异步）打开输入流，再由 `IndexEntryReader::OpenAsync` 或 `AsyncIndexEntryReader::Open` 解析出目录与元数据，返回 `PackedIndexSource`。异步路径在打开元数据前后各查一次取消，确保流打开在租约释放前完成。

### 第 4 步：绑定源上下文并创建 loader

`CreateIndexLoader` 打开源后调 `SetSourceContext`：旧格式把优先级与令牌设进远程源；packed 格式按 reader 类型把 `ThreadPoolPriority::HIGH/LOW` 与令牌设进同步或异步 reader。随后用一个 `folly::makeGuard` 在退出时把源上下文复位（detach）——即使 family 校验抛异常也不留下残留状态。关键一步：把 `request.options.op_ctx = nullptr`，这样借来的 context 不会随 loader 逃逸。最后调 `loader_entry.create(source, options)` 拿到 `IndexLoader`。

### 第 5 步：同步等待并执行装载

`LoaderEntry::Load` 用 `blockingWait` 等待 `CreateIndexLoader` 完成：异步时用 `co_withExecutor` 把准备阶段挂到 `ResolveAsyncLoadExecutor`，同步时直接等。注意注释"同步 warmup 不能阻塞装载它的执行器"——所以 `loader->Load(context, cache)` 在 `CreateIndexLoader` 之外单独调用，让 warmup 的 I/O 与装载 cell 的执行器分离。这一步把"准备"与"装载"的边界落成代码：准备可以异步卸载，装载用调用方给的缓存策略同步完成。

### 第 6 步：规划与读 entry

`RunPackedIndexLoad` 同步路径：先 `make_plan(directory, index_meta, options)` 得到 `IndexLoadPlan`，用 `CollectIndexFileTargets` 收集文件目标并 `Prepare`。然后遍历 `plan.entries`，先断言目录声明的 `plaintext_size` 不超过目标容量，再用 `ReadEntryStreamAtAsync` 或 `ReadEntryStreamAsync` 把每个 entry 的字节写进内存目标或文件目标。写内存用 `memcpy`，写文件带对齐 padding（`ALIGNMENT_MASK`），并处理"保留小段 EOF pad 而非整块对齐"的 FM-index 特例。每个 entry 的 offset 与 size 都被断言在预期内——防止损坏文件越界写。

### 第 7 步：初始化、提交与失败回收

所有 entry 写完，`file->Finish()` 收尾，再调 `FinishPackedLoad(finish, plan, options, use_async)` 做 family 初始化，断言结果非空，最后 `plan.Commit()` 把目标提交为正式索引。失败路径更讲究：异步路径用 `try/catch` 抓住异常，把结果 `reader.reset()` 在删除计划文件**之前**销毁（因为结果可能持有映射到计划文件的内存），再 `plan.reset()` 清理未提交目标——注释明确这个顺序。同步路径靠 `folly::makeGuard` 复位 reader 上下文，`plan.Commit()` 只在成功时调用。这套"失败先销毁结果再删文件"的顺序，是按需加载能干净回滚的关键。

### 第 8 步：为什么版本不符在开头失败

格式选择的入口分叉在 `OpenIndexSource`：packed 格式断言一个路径、解析目录与元数据；旧格式走 `V1RemoteSource`。若文件头/元数据不符合 family 的解析预期，`loader_entry.create`（family 的 `Create`）在准备阶段就会抛错——此时还没读任何 payload、没分配任何目标。`LoaderEntry::Load` 的 `blockingWait` 会把这个异常直接抛给调用方，段加载器据此把该段标记为加载失败。这就是"版本不符在开头就失败"的机制：校验发生在创建 loader 的阶段，而非装载中途。

### 第 9 步：段级可见性由调用方推进

`IndexLoader` 本身不决定段何时可查——它只返回一个 `IndexPtr`。段加载器（`ChunkedSegmentSealedImpl::LoadIndex` 与 `SealedIndexLoader`）拿到索引后才把它装进段字段，段进入可搜索集。因此"加载进度按段可见"是上层语义：每加载完一段的一个索引，该段就多一个可下推的索引、查询能力随之提升。这与清单选题"未载段不可查、载入后进搜索集"一致，但要准确表述为：段的可查性由段加载器在装载完成后推进，加载器只提供索引对象。

<figure class="wiki-viz" data-viz="milvus-loader-state-diff" data-kind="state-diff" data-title="加载前后段可用状态的变化"></figure>

## 一次操作里数据怎么变

第一帧，查询节点决定加载某个 sealed 段的 age 标量索引。它构造 `IndexLoadRequest`：`source` 是 `IndexFiles`（一个 packed 文件路径 + 存储上下文），`options` 带取消令牌与优先级，`cache` 是一份算好 `loaded_usage` / `storage_bytes` 的 `IndexCacheConfig`。

第二帧，`LoaderEntry::Load` 取 `use_async = true`（全局开启异步），把 choice 写回 `files.context.use_async_load`，按优先级解析出异步执行器。`CreateIndexLoader` 在异步执行器上启动，合并取消令牌，调用 `OpenIndexSource`。

第三帧，`OpenIndexSource` 看到 `storage_config` 是 `PackedIndexStorageConfig`，断言路径数等于 1，异步打开输入流，从流中解析出 `IndexEntryDirectory`（列了 age 索引的各个 entry 与大小）和索引元数据 JSON，构造 `AsyncIndexEntryReader`，返回 `PackedIndexSource`。此时只碰了元数据，**没有读任何 payload**——冷段到这一步的成本仅是文件头与目录。

第四帧，`SetSourceContext` 把 LOW 优先级与令牌设进异步 reader；`request.options.op_ctx` 被清空；`loader_entry.create` 按 family（例如 `sort`）解析元数据、生成准备状态，返回 `SortedIndexLoader`。`CreateIndexLoader` 退出时 guard 把源上下文复位。第五帧，`loader->Load(context, cache)` 被调用：`RunPackedIndexLoad` 走异步分支，在 `RunLocalFileIOAsync` 里规划目标（内存目标），`ReadEntriesAsync` 批量读取 entry 字节。

第六帧，所有 entry 写完，`FinishPackedLoad` 调 family 的同步/异步 finish，把字节初始化成可查询的 `SortedIndexReader`（`SortedIndexStorage<T>` 由它构造），断言非空。第七帧，成功路径 `plan.Commit()` 提交目标、返回 `IndexPtr`；若中途取消，`catch` 抓到异常，先 `reader.reset()` 再 `plan.reset()`，未提交目标全部丢弃，缓存里不留半截索引。

第八帧，段加载器把 `IndexPtr` 装进 age 字段，段的 age 索引就绪，后续带 age 谓词的查询可以下推到该索引。整个过程里，未被查询的其它段仍只有元数据，没有付过装载成本——这正是按需加载相对全量载入的差别。

第九帧，设想查询在 `ReadEntriesAsync` 中途被取消。`ThrowIfCancelled` 在读到一半时抛异常，异步 reader 先把自己发出的读写排空再传播失败，保证 `plan` 里的目标仍存活；`catch` 抓住异常后，`reader.reset()` 先销毁这个可能持有计划文件内存映射的结果，然后才 `plan.reset()` 删除未提交目标。若顺序反过来，映射还活着时文件就没了，后续访问会踩到悬空地址。

第十帧，换一个旧格式段。它的 `storage_config` 是 `LegacyIndexStorageConfig`，`OpenIndexSource` 走 `V1RemoteSource::OpenAsync`，把优先级与令牌设进远程源，返回 `LegacyIndexSource`。后续 `LoaderEntry::Load` 因 `legacy->use_async` 为假而走同步分支，用 `blockingWait` 等准备完成——同一个统一入口下，新旧格式只在源打开这一处分叉，装载接口对上层完全一致。

第十一帧，同一批里的另一个段也被查询命中，但它的索引已经在缓存里。段加载器按 `IndexCacheConfig.key` 查到已有索引代，复用而不重新装载；这正是"热索常驻"的收益——第一次查询付装载成本，后续查询只走缓存命中。缓存未命中的冷段则重复第二到第八帧，按需换入。

## 关键取舍

**显式缓存策略 vs 隐式全局。** `IndexLoadRequest` 强制调用方传 `IndexCacheConfig`，把"装载多少、什么优先级"的预算决策留在段加载器，加载器只执行。代价是调用方要多做一步估算，收益是不同段可以按冷热给不同策略，内存上限由上层统一掌控。

**准备与装载分离 vs 一步到位。** 两段式让元数据解析、family 校验可以先做，格式错误在创建 loader 阶段就暴露；代价是多一次 coroutine 调度与状态传递。收益是失败成本低（还没读 payload 就报错）且取消能传到存储层。

**同步与异步双路径 vs 单一路径。** 同步 family 内联执行、异步 family 卸载阻塞文件阶段，用 `variant` 承载两种 finish。代价是 `PackedIndexLoad-inl.h` 里有两套读 entry 的实现；收益是 CPU 转换始终留在调用方执行器，不被阻塞 I/O 拖住。

**失败先销毁结果再删文件。** 结果可能持有映射到计划文件的内存，若先删文件再销毁结果是悬空映射。源码坚持先 `reader.reset()` 再 `plan.reset()`，宁可多一步也要保证回滚顺序——这是按需加载能"干净失败"的硬性纪律。

## 边界与常见误解

- **误解一：IndexLoader 装载的单位是"图"。** 不是。加载器只认 `IndexLoadPlan` 里的 entry 与文件，"图"是某些 family 的索引内容，加载器不解析图结构。
- **误解二：一个 loader 失败后可以重试。** 不行。`IndexLoader::Load` 消费源一次（含失败），失败必须重建 loader；源码明确"do not reuse the loader afterward"。
- **误解三：family 注册表会打开源、做 I/O。** 不会。`LoaderRegistry::Lookup` 只返回无状态函数指针，I/O 边界在 `LoaderEntry::Load` 的 `OpenIndexSource`。
- **误解四：加载器决定段何时可查。** 不。加载器只返回 `IndexPtr`；段的可查性由 `ChunkedSegmentSealedImpl::LoadIndex` / `SealedIndexLoader` 在装载完成后推进，是上层语义。
- **误解五：新旧格式在装载中途按内容猜。** 不。格式在 `OpenIndexSource` 就按 `storage_config` 形状分叉：旧格式走 `V1RemoteSource`，packed 走 `IndexEntryReader`；family 解码在这之后。
- **误解六：取消令牌只在加载开头检查一次。** 不。`ThrowIfCancelled` 出现在打开源、规划、读 entry、初始化、发布等每个关键节点，且操作令牌与调用方令牌会合并。
- **误解七：失败时先删文件再清理结果。** 相反。结果可能持有映射到计划文件的内存，必须先 `reader.reset()` 再 `plan.reset()`，顺序反了会留下悬空映射。
- **误解八：冷段完全不占内存。** 不准确。冷段仍占一份描述元数据（路径、entry 目录、缓存 key 与准入估算），省下的是索引 payload 与就绪内容；按需加载优化的是后者，不是把段从内存里彻底抹掉。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `internal/core/src/index/IndexLoader.h` | `IndexLoader` / `Load` | family 内部契约：一次消费源、创建带缓存的索引 |
| `internal/core/src/index/contracts/Registry.h` | `LoaderEntry` / `LoaderRegistry` | 无状态 family 注册表与统一加载入口 |
| `internal/core/src/index/LoaderEntry.cpp` | `OpenIndexSource` / `CreateIndexLoader` | 源打开、上下文绑定与准备/装载边界 |
| `internal/core/src/index/IndexLoadInput.h` | `OpenedIndexSource` / `IndexLoadRequest` | 两类源与完整加载描述 |
| `internal/core/src/index/PackedIndexLoad-inl.h` | `RunPackedIndexLoad` / `FinishPackedLoad` | 规划、读 entry、初始化提交与失败回收 |

## 参考

- [Milvus 源码：IndexLoader.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/IndexLoader.h)：一次消费源的 family 加载契约。
- [Milvus 源码：LoaderEntry.cpp](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/LoaderEntry.cpp)：源打开、上下文绑定与准备/装载边界。
- [Milvus 源码：PackedIndexLoad-inl.h](https://github.com/milvus-io/milvus/blob/master/internal/core/src/index/PackedIndexLoad-inl.h)：规划、读 entry、初始化与失败回收。

## 与主核 / AI 的关系

主核（`engine/db/`）的索引懒加载与这里的 IndexLoader 共享同一条原则：索引的元数据先登记、真正装载推迟到被访问，装入后由调用方推进可见性。

1. **预算决策留在上层。** `IndexCacheConfig` 由段加载器算好再传入，主核的 buffer pool 也把"装入多少页"留给上层 planner——加载器只执行策略，不替上层决定冷热。
2. **失败要干净回滚。** "先销毁结果再删计划文件"的顺序，对应主核加载索引失败时先释放内存映射再删临时文件的纪律，避免悬空引用。
3. **取消要贯穿到底。** 操作令牌与调用方令牌合并后传到存储打开与每个 entry 读取，对应主核长操作把取消信号传到 I/O 层的做法。
4. **准备与装载分离是 AI 容易写错的地方。** 生成式写作常把"解析元数据"与"读 payload"揉成一步；源码刻意分成 `Create` 与 `Load` 两段，让格式错误早暴露、失败代价低。
5. **不照抄清单措辞。** 清单写"按图载入"，实仓加载单位是 entry 与文件，图只是某些 family 的内容；回源码确认再用词，是写准机制页的底线。
