---
project: vespa
feature: index-wrappers
title: 内存段与磁盘段包装：同一检索接口的两种实现与预热
page_type: feature
schema_version: 2
refs:
  - path: searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.h
    symbols: [MemoryIndexWrapper, _index, _serialNum, _fileHeaderContext, _tuneFileIndexing, createBlueprint, getSerialNum, getPrunedSchema, getMemoryUsage, getStaticMemoryFootprint, insertDocument, removeDocuments, commit, flushToDisk, pruneRemovedFields, insert_write_context_state]
  - path: searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.cpp
    symbols: [MemoryIndexWrapper, flushToDisk]
  - path: searchcore/src/vespa/searchcore/proton/index/diskindexwrapper.h
    symbols: [DiskIndexWrapper, _index, _serialNum, createBlueprint, get_index_stats, getSerialNum, accept, getIndexDir, getSchema, create_and_freeze_times]
  - path: searchcore/src/vespa/searchcore/proton/index/diskindexwrapper.cpp
    symbols: [DiskIndexWrapper, accept, getSerialNum, get_field_length_info, create_and_freeze_times]
  - path: searchcore/src/vespa/searchcorespi/index/imemoryindex.h
    symbols: [IMemoryIndex, insertDocument, removeDocuments, commit, flushToDisk, getMemoryUsage, getStaticMemoryFootprint, hasReceivedDocumentInsert]
  - path: searchcore/src/vespa/searchcorespi/index/idiskindex.h
    symbols: [IDiskIndex, getIndexDir, getSchema, create_and_freeze_times]
  - path: searchcore/src/vespa/searchcorespi/index/indexsearchable.h
    symbols: [IndexSearchable, get_index_stats, getSerialNum, accept]
  - path: searchcore/src/vespa/searchcorespi/index/indexcollection.cpp
    symbols: [IndexCollection, getSearchable, get_index_stats, getSerialNum, accept, createBlueprint]
  - path: searchcore/src/vespa/searchcore/proton/index/indexmanager.cpp
    symbols: [IndexManager, createMemoryIndex, loadDiskIndex, reloadDiskIndex, runFusion, compactLidSpace]
  - path: searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp
    symbols: [IndexMaintainer, getLeaf, doFlush, updateDiskIndexSchema, reopenDiskIndexes, updateIndexSchemas]
  - path: searchcore/src/vespa/searchcorespi/index/warmupindexcollection.h
    symbols: [WarmupIndexCollection, IWarmupDone, _prev, _next, _warmup, _warmupEndTime, _handledTerms, _pendingTasks, getNextIndexCollection, createBlueprint, warmupDone, drainPending]
  - path: searchcore/src/vespa/searchcorespi/index/warmupindexcollection.cpp
    symbols: [WarmupIndexCollection, WarmupTask, WarmupRequestContext, createBlueprint, fireWarmup, handledBefore, getSerialNum, getSourceSelector, get_index_stats, get_field_length_info, warmupDone]
  - path: searchcore/src/vespa/searchcorespi/index/index_manager_stats.cpp
    symbols: [IndexManagerStats, IndexManagerStats, Visitor, visit, accept, getSearchable]
  - path: searchcore/src/vespa/searchcorespi/index/index_manager_explorer.cpp
    symbols: [IndexManagerExplorer, insertDiskIndex, insertMemoryUsage, insertMemoryIndex, WriteContextInserter, get_state]
---

# 内存段与磁盘段包装：同一检索接口的两种实现与预热

## 先讲个场景

一个全文索引从写入到刷盘，查询入口一直都在。刚写入的文档先由内存承载，随后旧段变成磁盘索引；若此时已经有开着的搜索，旧查询还要正常响应。上层管理的不是两套独立搜索服务，而是几种都能创建查询蓝图的实现。`MemoryIndexWrapper` 和 `DiskIndexWrapper` 分别把内存与磁盘索引接入这一层，新磁盘段上架时另有预热包装，让查询观察、后台准备与最终切换各有位置。

本页聚焦两类包装如何满足同一套读取契约，以及提交、刷盘、阈值和计数在包装上代表什么。这里的“包装器”是围绕已有索引的对象，不是在内存外加一个串行锁，也不是把磁盘索引的全部容量整份拷入内存。解析器、倒排编码和磁盘 OS 页缓存属于下层，后文会把源码能推出的行为与不能划归到本页的保证区分开。

<figure class="wiki-viz" data-viz="vespa-wrappers-layers" data-kind="arch-layers" data-title="索引管理者、共同接口、两种具体段与后端结构"></figure>

## 一句话职责

两种包装把底层索引接到 `searchcorespi::IndexSearchable` 与相连接口：`MemoryIndexWrapper` 增加写入、提交、修剪与刷盘能力；`DiskIndexWrapper` 增加磁盘目录、落盘模式与重开；`WarmupIndexCollection` 在转换期间同时持有前后视图，使普通查询仍走旧视图，异步副本准备走新索引。

## 机制是什么

### 接口相同，装配的方法却明确不同

共同读取接口提供 `createBlueprint`，让一次查询为某个字段或字段列表创建蓝图，并传入请求上下文和全局匹配数据布局。它还要求返回索引统计、复制序号和按具体类型访问的 visitor，同时能回答特定字段的长度信息，供需要长度参与计算的算子使用。管理者把这些抽象接到同一个索引设计里；上层可以遍历来源，不需要先判断其是否在文件里。

实际能力并不完全对称。内存包装有直接插入和删除、修剪已移除字段的方法，后面还有写上下文诊断；磁盘包装暴露 `_index.setup` 的装载和重开以及创建、冻结时刻。许多属于写入的接口不是把它实现成空操作，而是根本不放在磁盘类型上；反过来内存接口不提供一份假定存在的磁盘路径。这个划分比“两种类都继承自同一接口，所以所有操作都可用”更能解释代码的调用关系。

### 内存可以消费文档，磁盘主要回答检索问题

内存包装的 `insertDocument` 直接把 (LID, Document, 完成回调) 送进底层 `MemoryIndex`。`removeDocuments` 送 LID 向量；`pruneRemovedFields` 接受 trimmed schema，事实上若索引已删某字段，刷盘与磁盘打开配合让旧字段内容不再作为活跃查询内容。这不等于任意写入都立刻完成提交，`IMemoryIndex.commit` 的注释说明把上次提交后的插入和删除做成可搜索。包装里的提交方法在送入操作信号后，又保存了这次传入的序号。

磁盘包装当前读取的是 setup 后拥有的具体磁盘索引。`getIndexDir`、`getSchema` 和创建/冻结时刻来自它的成员或下层；`createBlueprint` 与字段长度也如此询问；统计查询还可传递清磁盘 I/O 计数的意图。磁盘对象被构造时连接固定位置和打开方式，之后通过重开得到新的对象，而不是在旧文件目录上把格式就地变成内存表示。包装初始化期间用 `setup` 的结果作 `CHECK`，因此需要的是已经可装载的磁盘索引，不是单纯的文件存在检查成功。

### 同样叫 get，两个包装返回不同层次的信息

内存的 `get_index_stats` 直接返回 `_index.get_stats()`，忽略传入的清理标志；统计中可有内存容量、文档和词项等结构信息。磁盘的 `get_index_stats` 将清计数标志传给内部的 `get_stats(clear_disk_io_stats)`，磁盘侧的访问次数与容量通告属于不同方面；读请求可能要花磁盘 I/O，不能把一次统计确认理解为所有数据已经装进包装内存。两者都可给出字段长度，但磁盘端来自所装载的结构，内存端还会被其他索引组件借用。

`getSerialNum` 也分别保存：内存包装读其 `_serialNum`，常规磁盘装载从索引的序列信息读取，重开时保留旧包装的序号。内存提交采用 `memory_order_relaxed` 存该值，磁盘包装读到后就固定为这个成员，不意味着所有并发存储访问都可以由单个原子数替代。记录的最大序号和结果完整写入是两件事；如果只要名字里叫序号便推断全库恢复点会忽略外层提交协议。

## 数据结构长什么样

### `MemoryIndexWrapper`：一个内部索引，加维护用的状态

| 成员 | 源码类型与位置 | 用途和限制 |
|---|---|---|
| `_index` | 内嵌 `search::memoryindex::MemoryIndex` | 承载内存写入、删除、冻结、导出、检索和统计 |
| `_serialNum` | `std::atomic<SerialNum>` | 复制的包装级记录，提交时写入传入值 |
| `_fileHeaderContext` | 对 `FileHeaderContext` 的引用 | 刷盘时生成带本段序列号的头部来源 |
| `_tuneFileIndexing` | 值成员 `TuneFileIndexing` | 与底层导出索引时的文件选项关联 |
| 构造注入的 writer 与 inspector | 传给底层索引，不由包装逐文档另行拷贝 | 索引写入通道、字段长度来源是实际装配依赖 |

内存索引的构造器接受 schema、inspector、两条字段 writer 通道以及 threading service。这些配置不是对每个文档冒出来的成员字段。包装把创建放在 `IndexManager::MaintainerOperations.createMemoryIndex` 后返回 `shared_ptr<IMemoryIndex>`，因此维护者和检索来源看到的是抽象内存索引。底层怎样按词项或字段组织倒排、如何维护 posting 数据，可在专门的索引结构中追踪；这个包装不补一套额外的 `std::map<word, docs>`。

### `DiskIndexWrapper`：核心对象和一个稳定的报告值

磁盘包装的主要状态是 `_index`（`search::diskindex::DiskIndex`）和 `_serialNum`。正常构造有目录参数、读文件的 `TuneFileSearch` 以及可选的 posting-list cache；`_index` 构造后经 `setup` 接通结构，再读目录中的序列号。重开构造 `DiskIndexWrapper(oldIndex, tuneFileSearch)` 则是使用旧索引所指目录与缓存，把旧索引提供为重新 setup 的参照，随后复制旧的序号，而不是从头重新取得一个别的值。两个分支都有一定的成功要求，失败的情况不能仅用 `shared_ptr` 构造成功概括。

这里把事项分层：`_serialNum` 是包装记录的标识副本；目录是文件布局的定位；`getSchema` 是返回已装载索引的模式的只读引用。`create_and_freeze_times` 是读取装载器记录的创建、冻结时刻，不能直接拿当前时间代替，也不表示某次查询触发了那些事件。字段调优、缓存注入等全部提到内部磁盘索引，没有包装层额外一份完整文档表。

### 两者共同的读取位置与差异视图

底层对象、包装、`IndexCollection` 中的 `SourceWithId` 和上层的维护状态属于不同结构。读时从集合按源号对不同来源分别构造蓝图，<figure class="wiki-viz" data-viz="vespa-wrappers-routing" data-kind="graph-relate" data-title="同一种查询请求沿共同入口流向两种段的读取方法"></figure>来源选择仍由集合持有；两类包装自身没有为了正确性而给每篇文档复制一份版本标签。

包装只定义检索的统一接口，例如词项查询经字段位置构造蓝图；它不会仅因名字相同就把两种底层结构当成同一种编码。普通结果显示与诊断列表是分别从对象读取，不应互相替代。

## 怎么实现的

### 从内存到磁盘的操作，不依赖把源对象原地改名

`MemoryIndexWrapper::flushToDisk` 先取得 `_index.getNumWords()`，再调用 `_index.freeze()`，构造以本段序列号提供文件头的上下文，用当前索引的 schema、`flushDir`、`docIdLimit`、词数以及 writer 调优设置生成 `IndexBuilder`。最后 `_index.dump(indexBuilder)` 让该索引输出给磁盘 builder。包装本身不持有下一份磁盘包装；真正写出与打开两段路径分开，写出是在文件系统填出可装载布局，打开则用构造和 setup 验证结构。`IMemoryIndex` 的注释明确，出口目录应当能打开成 `IDiskIndex`，且模式信息也随该导出保存。

`IndexMaintainer.doneInitFlush` 在比较是否为空后，可能把同一活跃内存包装封入冻结列表，随后把新包装交给当前的写入入口，而原内存对象继续由 `FlushArgs` 使用。冻结在后台准备开始时有意义，但现在并不按每个文档逐条从旧内存搬出。`dump` 使构建器拿到内容，写盘的对象与仍可读的旧对象在代码上是两套对象，有不同寿命。这个分工也解释为什么导出同一份内存不需停止上一个查询的读取逻辑。

### 写介质、配置与调用入口不能混谈

内存类负责插入、移除和提交，磁盘类负责装载、重新打开和读取其模式/统计；对变更的处理通常不在磁盘包装内新增 API。`Pruned schema` 来自内存索引，刷盘输出的布局以其中的字段安排与导出时数据为基础。若新的内存模式移除了内容，磁盘模式的读取者就不能继续仅按旧字段含义解读这些磁盘结构。

`MemoryIndexWrapper::getStaticMemoryFootprint` 把平常估算的空容量大小与当前 `getMemoryUsage` 分开，提供可分配/已用/可回收等不同度量。这里是底层内存索引的通用开销口径，并非实测热点、分配器段数或 OS RSS。`insert_write_context_state` 把内部写上下文状态交给 Slime；`accept` 的实现才绑定访问者的类型分派。看到 `_tuneFileIndexing` 不表示每篇文档各带一份调优对象，看到 `getMemoryUsage` 也不表示刷盘后同样的拷贝仍由这个包装常驻。

### 新磁盘段上架之前，有人能先替查询访问它

`WarmupIndexCollection` 保存 `_prev` 旧集合、`_next` 新集合和 `_warmup` 要访问的新磁盘索引；构造时记录预热期限，若 `_next` 有效，把该集合的当前源映射接过来。预热时长大于零才由 `IndexMaintainer.swapInNewIndex` 加入这一层。它未就绪时执行普通查询蓝图准备，走 `_prev->createBlueprint`；新域准备则走专门的 `_warmup->createBlueprint` 和请求上下文，不跟当前业务请求争用相同的 `global_layout` 或实际搜索迭代器。这样普通请求仍只从原来的源视图得到文档命中，底层新文件可以同时被读取。

预热不表示无限等待。`WarmupTask` 有自己的 `_requestContext`、`MatchDataLayout`、蓝图及保持对象的引用。请求上下文把扩张到并行与截止时间的查询维度收缩，读取属性等可返回空，因为预热任务关心的是为字段词项建立相应结构；它不是一个业务请求，不应被误认为复制了一次最终回答或计算了所有排序特征。`handledBefore` 处理字符串词项时按 (字段 ID, 字符串) 查已运行集合，字段列表只要有一项未处理，就向后台送一次新蓝图准备；其他未纳入此表的语法查询在记录层面按已处理处理，是否重做与该分支有关，不能把这一小段记录说成覆盖所有查询节点的全局热缓存。

### 后台准备失败、延迟或拥堵时，主查询仍有旧路线

`fireWarmup` 允许执行器接收任务；若它退回任务，日志提示过载，并未因此强行把普通查询切换到 `_next`。只有到达截止时间，才发 `warmupDone`。`WarmupIndexCollection.createBlueprint` 一旦 `_warmupEndTime` 为零，就直接调用 `_next`，不再为该包装调用单独的 warmup 方法。过期结束和后继维护者的再包装决定最终把哪个视图留在维护者里，旧查询持有原包装时，也不能只替后来创建的新查询切换而污染它已取得的引用关系。

维护者收到完成回调时，在保持结构引用的情况下取得 `_source_list` 的后续叶集合，取出所用查询视图；再在正确的执行线程发出收尾任务，`drainPending` 等到挂起工作不再占用引用。`getLeaf` 在发布后续集合时用 `_next` 去包装，旧层仍可有一份自己持有的引用。这意味着预热结束、查询还是从前驱取出结果的短暂阶段，不应被误称为某一种段文件已经变成另一种。对象回收、查询结果和预热任务完成因而要求引用计数与执行顺序，而非简单删除旧 `_prev`。

### 不因为接口叫 getMemoryUsage，就预言磁盘访问没有内存消耗

磁盘包装读到统计和长度可以先经下层取得，底层读文件可有 OS 页缓存或索引自己的缓冲；`IPostingListCache` 也可被传给磁盘索引。这些不是 `DiskIndexWrapper` 内声明的一整块倒排数组，也不等于把所有输入文档再次放在内存。可把磁盘包装理解为数据主要由文件结构承载的适配器，不能解释为主要数据完全不在内存。

同样，热身后下放到 `next` 的蓝图为业务查询提供新的访问来源，之前 preparer 做的只是同域上的读取工作；查询的过滤、排序、相关性评分在之后才根据用户问题发生。内存模式提交后已成可检索数据，也不等于它已经进入“磁盘全量备份”的检查清单。`DiskIndexWrapper` 提供了磁盘的读取、重开接口，`MemoryIndexWrapper` 负责按指定输出目录导出文件；刷盘、原子上架与预热是边界上协作的一组工作，而不是其中单个类包办所有结果。


### 读一类接口，却按具体段类型巡察

`IndexManagerStats` 的构造函数先取 `getSearchable` 的共享对象，再调用 `accept`；内部访问者按磁盘与内存两个重载分别构造统计条目，并排序整理。它和普通查询按字段与词项构造蓝图不同：这是按具体索引类型巡察，收集磁盘与内存各自的统计条目，再排序整理。`IndexManagerExplorer` 能据这两种条目把序列号、目录、创建冻结时刻或内存指标写入诊断对象，又从内存访问者取出一次写上下文。因此在排障时看到 `indexDir` 列表，并不意味着所有来源都已转存成磁盘索引；看到 `_prev`、`_next` 在预热对象里，也不能把两个视图都当成可供一次查询直接计数的候选。

## 一次操作里数据怎么变

以一个新磁盘段需要预热，对一个先前已在旧段中的查询为例。任务被退回或已结束等边界按源码分别处理，这里保留正常进展的主要步骤。

1. **内存构建。** `createMemoryIndex` 给出一个 `MemoryIndexWrapper`，对象内只有其内部内存索引和相应设置。新文档通过插入进入当时活跃段，`_serialNum` 在调用提交时写入相应序号；底层如何立刻开放查询走其自身提交约定。
2. **导出。** 刷盘侧的 `flushToDisk` 冻结那个底层索引、建立 `IndexBuilder` 和带本段序列号的头部信息，用 schema、目标目录、LID 上限等将倒排输出成磁盘表示。这里传入的是该源自己的系列号和文档号上限，不是把另一个内存段的版本拼接进来。此时源端输出已经分离；旧读请求和内存包装不会被原地替换为新磁盘包装。
3. **装载磁盘切面。** 新 `DiskIndexWrapper` 在输出目录上做 `setup`，读取磁盘索引的序列号；它提供该段的路径、模式和字段长度。若后续模式及源替换仍适用，就在新查询视图里以该磁盘包装替代原来的可检索源。
4. **短期让旧视图服务。** 正时长的预热使根集合暂时成为 `WarmupIndexCollection`：旧视图照常产生查询蓝图，新磁盘包装在后台接收经 handler 过滤的字符串词项建图请求。历史来源归属和当前活跃内存源仍由原集合结构负责；另存的 `_warmup` 访问不会自行给业务查询添加命中文档。
5. **结束并收回包装。** 期限到达后回调请求维护线程收尾，排出后续工作后发布已剥开包装的集合；以后普通查询调用新磁盘源。旧包装可能由别的查询仍持有，因而销毁与资源清理不等同于一发完成信号；只有到可以回收的时刻，具有销毁约束的磁盘对象才会释放相应资源。

<figure class="wiki-viz" data-viz="vespa-wrappers-warmup-flow" data-kind="flow-chart" data-title="新磁盘段上架：正常业务仍从旧视图取蓝图，到期后新视图继续服务"></figure>

## 关键取舍

### 两个包装避免让上层理解每种结构，也免去强行统一写入接口

`MemoryIndexWrapper` 与 `DiskIndexWrapper` 接同一份读取契约，让集合、字段长度使用者和查询合并认为它们都是可查的对象；写操作保留在内存接口，磁盘能重开与读模式，不硬塞写入口。上层少一大堆实例类型判断，但学习者追字段含义时仍要沿下探，如磁盘统计支持清计数而内存会忽略 flag。共享名字不代表结果属于同一种物理资源。

### 把导出、装载和预热拆开，以额外引用换稳定读取

刷盘不立即替换 `_source_list`，新磁盘段要过打开、提交、预热或调度；预热会多留一些集合、若干任务和内存统计的对象，成本高于零时长的直接切换，却能减少首次查询访问尚未准备好的磁盘结构的机会。它不是无限制并行执行且永不超时：`fireWarmup` 已有处理执行器退回的情况，部分准备失败时不能替查询保证结果完整性，也不能说后台加载完就取到了完全一样的执行状态。

### 内存用量和磁盘统计各说各事

内存包装能报告内存已分配与已用等量，磁盘通过下层报告其磁盘容量和读取信息。这些数字让索引的世界显得可计量，但包装存在并不等于实际占几兆内存，也不等于执行一次融合会省去相同内存。`getStaticMemoryFootprint` 是空版本容量，`getMemoryUsage` 是当前对象，`get_index_stats(true)` 还可改变磁盘 I/O 计数的读取；混用掩盖的是测量目标和数据载体。

## 边界与常见误解

- **“包装器就是复制一份原始索引供只读查看。”** 第一种包装让已有的内存索引符合上层接口，第二种接通原磁盘索引并重开或问统计；没有在这两个构造中复制所有文档。原始模式、写服务和缓存等由上下文传入，生命周期属于不同的所有者。
- **“磁盘包装只保存名字，读磁盘才属于查询的事。”** 它保存并驱动实际 `DiskIndex`，`setup` 与逐字段查询在包装后接通。相对地，普通查询可遇 OS 页缓存贡献，磁盘包装不把其全部当成预加载内容，更不能断言一次读盘没有内存分配。
- **“内存对象调用 commit 就等于导出完成。”** 提交以传入的序号更新包装标记并通知底层使操作可被检索；写出文件仍需 `flushToDisk` 的导出与独立开段。导出后的源替换也由维护者完成，不能单靠修改包装成员就宣告磁盘文件已经进查询集合。
- **“预热一定算建好完整查询，或者成功后普通查询立即不再碰旧库。”** 预热头只处理特定的查询构造方面，并且普通读取在它存续期仍由 `_prev` 提供。结束回调与 `drainPending` 有先后，其他活跃查询也能继续持有引用；安全切换不靠猜测最晚何时释放。
- **“磁盘已占用很多，同为属性内存一定很少。”** 本页说明倒排存储和包装接口；不同字段类型的实现及缓存会消耗不同的载体容量，不能录在一个固定全局比值下或凭 `_index` 名字套用。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [memoryindexwrapper.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.h#L20-L81) | 对象成员与多处委托 | 区分包装组件和内部内存索引 |
| [memoryindexwrapper.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.cpp#L21-L40) | `_index` 构造、`flushToDisk`、`IndexBuilder` | 内存导出与写入参数 |
| [diskindexwrapper.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/diskindexwrapper.cpp#L16-L35) | 构造 setup、重开与序列号 | 磁盘包装真正拥有的对象和核对条件 |
| [diskindexwrapper.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/diskindexwrapper.h#L11-L42) | 蓝图委托、目录、模式 | 导出与读接口 |
| [imemoryindex.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/imemoryindex.h#L50-L89) | 插入、提交、输出和模式修剪约定 | 使用内存索引的契约 |
| [warmupindexcollection.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/warmupindexcollection.h#L25-L81) | 集合与预热引用、期限、任务计数 | 转换理由与前驱后继 |
| [warmupindexcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/warmupindexcollection.cpp#L42-L78) | 请求上下文与任务独立成员 | 预热不代表查询访问源被换掉 |
| [warmupindexcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/warmupindexcollection.cpp#L150-L208) | `fireWarmup`、去重与选择 `_prev` | 可拒绝的调度和实际主查询路径 |
| [indexmanager.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/indexmanager.cpp#L46-L68) | 包装构造、重开和导出合并操作 | 实现是怎样被上层买进来的 |
| [index_manager_explorer.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/index_manager_explorer.cpp#L23-L70) | 两种报告与 visitor 访问 | 不同载体上的统计意义 |

## 参考

- [Vespa：内存索引](https://docs.vespa.ai/en/proton.html#memory-indexes-and-flushing)：功能边界、刷盘与搜索语义的概念背景。
- [Vespa：磁盘前置预热](https://docs.vespa.ai/en/proton.html#index-warmup)：调优的官方语境；本文的 `WarmupIndexCollection` 控制流另行对照源码。
- [Vespa：查询评估](https://docs.vespa.ai/en/performance/feature-tuning.html)：查询、排序、字段访问及性能取舍，作为检索层与底层索引关系的背景。

## 与主核 / AI 的关系

它把不同载荷的存储介质隐藏在查询蓝图背后，为全文索引写入与读服务提供稳定接口。最近邻图、稠密或稀疏张量、属性管理器和 AI 模型配置在这条倒排索引链之外各有宿主；这里的工厂只创建这两种段包装，不据此推断也会创建任意向量索引。搜索与排序模块在此基础上计算相关性并返回文档结果，AI 模型提供嵌入、候选或语义解释并不改变包装的职责：包装回答能构造什么匹配蓝图，而不是替用户形成问题、自适应选择排名规则或生成最终答复。把不同层次分开，才能讨论修改底层索引是否会改动查询接口，而不把一次转换误当成模型升级。
