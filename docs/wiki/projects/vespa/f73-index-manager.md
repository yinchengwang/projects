---
project: vespa
feature: index-manager
title: IndexManager：内存段与磁盘段的统一管理
page_type: feature
schema_version: 2
refs:
  - path: searchcore/src/vespa/searchcore/proton/index/indexmanager.h
    symbols: [IndexManager, IndexConfig, MaintainerOperations, _operations, _maintainer, createMemoryIndex, loadDiskIndex, reloadDiskIndex, runFusion, putDocument, removeDocuments, getSearchable, getFlushTargets, commit]
  - path: searchcore/src/vespa/searchcore/proton/index/indexmanager.cpp
    symbols: [IndexManager, createMemoryIndex, loadDiskIndex, reloadDiskIndex, runFusion, compactLidSpace]
  - path: searchcore/src/vespa/searchcorespi/index/indexmaintainer.h
    symbols: [IndexMaintainer, _disk_indexes, _layout, _source_list, _current_index, _frozenMemoryIndexes, _maxFlushed, _current_index_id, _last_fusion_id, _source_selector_changes, _current_serial_num, _flush_serial_num, FrozenMemoryIndexRef, FlushArgs, FusionArgs, SetSchemaArgs, initFlush, doFlush, doneInitFlush, doneFlush, doneFusion, scheduleFusion, getFlushTargets]
  - path: searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp
    symbols: [IndexMaintainer, putDocument, removeDocuments, initFlush, doneInitFlush, doFlush, flushMemoryIndex, doneFlush, reconfigure, scheduleFusion, doneFusion, getLeaf, swapInNewIndex, createNewSourceCollection, setSchema, doneSetSchema, getFlushTargets]
  - path: searchcore/src/vespa/searchcorespi/index/indexcollection.h
    symbols: [IndexCollection, SourceWithId, _sources, _source_selector, setSource, replace, append, createBlueprint, replaceAndRenumber]
  - path: searchcore/src/vespa/searchcorespi/index/indexcollection.cpp
    symbols: [IndexCollection, Mixer, CreateBlueprintVisitor, visitTerm, visit, createBlueprint, SourceBlenderBlueprint]
  - path: searchcore/src/vespa/searchcorespi/index/indexflushtarget.cpp
    symbols: [IndexFlushTarget, init_flush, needUrgentFlush, getApproxBytesToWriteToDisk]
  - path: searchcore/src/vespa/searchcorespi/index/indexfusiontarget.cpp
    symbols: [IndexFusionTarget, needUrgentFlush, init_flush, can_flush, Fusioner]
  - path: searchcore/src/vespa/searchcorespi/index/indexmaintainerconfig.h
    symbols: [IndexMaintainerConfig, getMaxFlushed]
  - path: searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.h
    symbols: [MemoryIndexWrapper, _index, _serialNum, _fileHeaderContext, _tuneFileIndexing, insertDocument, removeDocuments, getMemoryUsage, flushToDisk]
  - path: searchcore/src/vespa/searchcore/proton/index/diskindexwrapper.h
    symbols: [DiskIndexWrapper, _index, _serialNum, createBlueprint, getIndexDir, getSchema]
---

# IndexManager：内存段与磁盘段的统一管理

## 先讲个场景

一个用于全文检索的后端正在接收新文档。此刻一部分文档仍可在活跃内存索引中收到效果，一部分已写成磁盘段，还有旧的磁盘段在等待合并。查询不先判断某个词在哪些索引结构里，而是由索引管理者将它交给同一份可搜索视图；更新则只改变目标文档当前该由哪个源提供命中。

这里的“段”是常驻的索引生命周期对象：可能是可接收写入的内存段、已经封住但仍在内存的段、可读磁盘段，或者包装磁盘段的预热的检索层。`IndexManager` 是 Proton 的薄转接；统一管理大量状态和调度的是它持有的 `IndexMaintainer`。旧磁盘段也参与候选，等后台融合后再改用新的源排列。下面讲这套可见性、刷盘与回收的边界，不把所有阶段都当作一种文件形态。

<figure class="wiki-viz" data-viz="vespa-segments-step-machine" data-kind="step-machine" data-title="当前写入、封存等待刷盘与磁盘可见性的推进"></figure>

## 一句话职责

`IndexManager` 实现 `searchcorespi::IIndexManager`，把文档写入、提交、取索引搜索接口、取刷盘目标与融合交给 `IndexMaintainer`。管理者以一份源选择器和源列表共同表示活跃内存、冻结内存及磁盘索引的可见关系，通过刷盘与融合替换源，避免一个文档由多个版本同时贡献命中。

## 机制是什么

### 名字叫 IndexManager，真正的维护逻辑不在这里

[`IndexManager` 的装配](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/indexmanager.h#L59-L113)有 `_operations` 和 `_maintainer` 两个成员。大部分操作直接 `return _maintainer.putDocument(...)` 一类转给后者。`MaintainerOperations` 把内存索引的构造、磁盘索引装载和磁盘融合委托给具体实现；例如联合操作把 schema、目录、源列表、选择器、调优参数和序列号交给 `search::diskindex::Fusion`，再调用 `merge` 拿结果。它还把 `_posting_list_cache` 和 threading service 注入这种操作。

所以 `IndexMaintainer` 是读索引结构变化的编码主体，`IndexManager` 是 Proton 对上层接口的适配和实现装配。看 [维护者构造](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L700-L763)时，文档类型名、基础目录、原模式表、调优信息等组装成配置。上层增减文档不一定经过名称里那个薄包装的全部公共方法；内部提交或刷盘回调仍会进入维护者的协调点。阅读时抓不住这个区分，就可能误以为 `getFlushTargets()` 会让上层直接遍历底层内存数组。

### 可搜索视图由索引集合而非单个内存结构回答

`IndexMaintainer._source_list` 指向 `ISearchableIndexCollection`，真正的根集合由 `IndexCollection` 持有 `_sources` 和源选择器。`SourceWithId` 将源编号和 `IndexSearchable::SP` 绑定；在创建查询蓝图时，`CreateBlueprintVisitor.visitTerm` 对每个源调用其 `createBlueprint`，用该源编号标记结果，再由 `SourceBlenderBlueprint` 聚合。选择器提供文档当前应取哪一份命中的依据，不只是按权重拼各份结果。

本例的集合在线程切换、刷盘上架、融合与模式变化中多次替换。`getLeaf` 剥开 `WarmupIndexCollection` 包装，`createNewSourceCollection` 先复制现有叶集合引用关系，再在副本上加一个新源或换一个源，经 `swapInNewIndex` 发布。若配置了正时长预热，交换前可把新磁盘索引包装进预热视图，完成以后再复原叶集合；没有磁盘段或时长为零时不走同样的耗时步骤。旧集合里活着的查询可以继续完成，这是持有旧引用与发布新引用的目的。

### 内存写入不要求先变成文件才能“可见”

`MemoryIndexWrapper` 把内部 `search::memoryindex::MemoryIndex` 接到 `IMemoryIndex` 接口，封装插入和删除也转交内部索引。`IndexMaintainer.putDocument` 将插入交给 `_current_index`，然后更新选择器及集合的文档源。文档更新之后，同一文档在更新前后可能留下多条词项路径，但查询选择器最终只选当前源为其提供命中。`removeDocuments` 把相关 LID 指向当前源，使历史结构不再为这些文档贡献有效命中，而不必立即改写所有旧磁盘段。一源记录一次删除，其他仍在的段可同步成为过时结构。

这里 LID 定位的是文档，不是“插入事件”。同一篇文档只选当前源，多个不同文档仍可能分布在多个源。`SerialNum` 同时记录到 `_current_serial_num`，`commit` 再通知当前索引和序列状态。单篇插入成为可解释状态与整批数据持久落盘、重放安全是不同保证；内存结构有易变性，只有序列号改变了并不等于每个旧磁盘文件都已同步更新。

### 封存的段还在内存，不是为了立即停写

`IndexMaintainer` 有活跃 `_current_index`，还有 `_frozenMemoryIndexes` 列表，每项 `FrozenMemoryIndexRef` 除了索引，还带序列号、选择器保存信息、绝对编号。它们用来表示不再接收写入、因模式更新或内部结构需要而另外封存的索引。接着可显式换入一个新的活跃内存段；调用刷盘时先处理仍有内容的旧段，再处理当前段。空段并非按项数盲目诞生再清空，初始化时判断是否已有插入、源选择器是否变化，以及显式要求刷新空段的标志。

旧段还在内存中保存数据，新的活跃段可以继续接收插入。后台将封存对象输出为文件，读取端仍保留旧对象直至引用和发布关系允许退出。若要区分“当前源”和“旧段可以搜但不再是某文档的来源”，看 `_current_index_id`、`_frozenMemoryIndexes` 与 `_source_list` 的作用即可。冻结可以由更新或刷盘产生，不必等待用户针对某个文件调用专属接口；两次结构变更也可能产生不同代的对象，是列表存在多个冻结项的原因。

## 数据结构长什么样

| 字段或结构 | 在源码中的含义 | 读图时不要混淆 |
|---|---|---|
| `_current_index` 与 `_current_index_id` | 活跃内存索引及它在集合中的源位置 | 当前可写对象并非一定是某个固定文件名；源编号随融合与移动而变 |
| `_frozenMemoryIndexes` | 由 `FrozenMemoryIndexRef` 构成的等待刷盘集合 | 它是额外冻结的内存段，不为每个磁盘段建一项 |
| `_selector` 与 `_source_selector_changes` | 活动/历史文档的源选择和变化计数 | 保存了一份定位而非更多文本副本；计数用于空段及提交判断 |
| `_source_list` | 可搜索索引集合，准备由新快照替换 | 不同时间替换的是集合引用；旧查询可以抓取到旧视图 |
| `_disk_indexes` 与 `_layout` | 磁盘索引管理和目录布局 | 磁盘文件可达性与哪些索引出现在查询集合中，不宜只凭文件存在推断 |
| `_last_fusion_id` 与 `_current_index_id` | 融合输出所对应的源相对编号 | `get_absolute_id()` 组合二者；融合后 `_current_index_id` 会被重新编号 |
| `_maxFlushed` | 融合目标提示的上限，由 `setMaxFlushed` 更新 | 是提示不新鲜历史的配置值，不是本次刷盘已经写出的文件数 |
| `_current_serial_num`、`_flush_serial_num` | 当前文档序列与已上架刷盘标记 | 保存同步进度；与 `Fusioner::getFlushSerial` 返回零的特殊情况不可混谈 |
| `FlushArgs` | 某次刷盘的旧活跃源、旧集合、编号、序列号、变化代及额外冻结项 | 它是工作快照，后台 I/O 会根据它读取旧数据，不直接替代全局集合 |
| `FusionArgs` 与 `FusionSpec` | 保存用到的源、模式、变化代及代际结果 | 规格是一批待融合的源列表，不是已经被合并后的查询蓝图 |

集合的布局也非常具体：`IndexCollection` 持有源选择的共享句柄，另有含 `id` 与 `source_wrapper` 的源数组。源在内存与磁盘包装中可提供各自的具体蓝图，集合负责把同一 term 分发到不同源并标记来源。管理者不必在查询传输上一一搜每个文件；若一个内存、两个磁盘源都恰有候选，蓝图混合器再按文档当前归属决定由哪个来源命中产生该 LID 的结果。

<figure class="wiki-viz" data-viz="vespa-segments-collection-state" data-kind="collection-state" data-title="可见源集合可含多段，而每份文档只选择当前来源"></figure>

这阶段对调用者的要求是保持同一主执行线程上的维护与发布，后台工作则通过变化代证明它看到的仍是可提交结构。沿序列看，能够更新的是源集合及归属，能够确认的刷盘标记是另一项有条件的进度；不能从一次方法返回就推出全部目标和磁盘对象已经刷新或回收。

## 怎么实现的

### 从活跃插入到封存，位置字段是同一个协调对象

`putDocument` 执行于索引线程，锁住 `_index_update_lock`，向当前索引插入，再把 LID 的源设向当前源。`removeDocuments` 与重插、删除有相同优先级：先告诉选择器这个 LID 的最后一版在哪里，再向内存索引送删。新写入在调度期间，完成回调与后续提交相继推进文档可见状态；刷盘的后台上架不能拿一个不存在的“已写好旧快照”覆盖期间新增版。

`FlushArgs` 的旧索引 ID 与活跃 ID 分开。`doneInitFlush` 在文档数据库主执行上下文里持有协调锁，检查空段，需要时延长源选择器的有效范围并提取保存信息，再把新活跃段换进来。`flushMemoryIndex` 从旧内存包装经 `flushToDisk` 调 `IndexBuilder`、`_index.dump`，生成的目标用磁盘包装重新打开。`MemoryIndexWrapper::flushToDisk` 调 `IndexBuilder` 并 `dump`，不把内存对象保存给人逐条重放。这个入口负责产生磁盘表示，与后面替换可搜索源是两段职责。

### 刷盘的完成并不等于融合已经完成

`doFlush` 在后台先遍历额外冻结索引、再处理最后的内存索引；每当上架一个磁盘段，加一个待融合的源号。打开磁盘段后调用 `reconfigure` 把提交闭包排到维护线程。`doneFlush` 检查变化代和修剪后的模式，若不符就要求重新做相应处理，若相符才把该源号替换为磁盘段，并更新刷盘序列。

[融合提交 `doneFusion`](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L537-L576)也是带检查的发布：旧视图保留在 `_old_source_list`；新选择器经克隆和调整编号，集合以 `IndexCollection::replaceAndRenumber` 建立新的源排列，换掉合并前的若干项。`_maxFlushed` 超限与 `_canRunFusion` 是融合目标的紧急度来源，真正决定能否运行还看待融合源个数及已有历史；一次独立落盘不自动把磁盘段数量降下来。后台合并和查询请求访问的是同一份维护对象的不同持有物，故不能对文件直接删除就假定安全回收。

### 取两处目标，分工是刷新和回收

[`IndexMaintainer.getFlushTargets`](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L1102-L1109)返回两个目标：`IndexFlushTarget` 和 `IndexFusionTarget`。前者在初始化时发起内存索引刷盘任务；`IndexFusionTarget::init_flush` 创建 `Fusioner` 交给调度执行。它们不是一次调用中背靠背同步执行的两步，调度可能各自运行。`IndexFusionTarget` 报告的是 `Type::GC`、索引资源的 `Component::INDEX`，用于描述空间回收任务；刷盘目标管理内存到磁盘转换。

`IndexFusionTarget.needUrgentFlush` 看未融合段数及紧急融合条件，另要求当前确有合适源可融合。`FusionSpec` 若只有一个待刷源而之前没有融合历史，也可能没有合并的必要。调用 `can_flush` 检查的是这个实际条件。`getFlushedSerialNum` 在这种情况下也不拿空融合来宣称所有新写入已经持久化，注释明说没有执行融合不应阻止事务日志裁剪。持久化、空间回收和序列可见性由不同组件同时回答；它们共享上列索引，但不是一个计数器。

### 源列表和选择器是查询与写入之间的边界

`IndexCollection::createBlueprint` 使用集合中各源同一查询构造蓝图，由 `CreateBlueprintVisitor` 给它贴源号，再由 `SourceBlenderBlueprint` 混合。名字叫混合，但结合的判据是选择器给出的每文档来源；它允许的不同源保存同一关键词的相同匹配得到正确归属，不代表把不同版本拼成一个结果。

刷盘时，旧活跃段仍可能是集合的一部分直到新磁盘段上架；旧段退出查询而不再提供词项命中，是另一种终结方式；不要只看到对象仍由冻结列表持有，就推断它永远必须留一份在查询集合中。做合并的两个磁盘段变成一个新聚合的源集合部分，原文档的选择会随新编号调整。维护者在处理中的任务若看到变化代给了别的更新，会重做检查，避免任务基于旧结构提交到新结构。发布是带锁下改变 `_source_list`，代价在刷盘/融合时重装集合、克隆选择器，收益在正常查询能沿同一接口跨源，不必每次叠查后再找旧值去重。

### 文件存在也不证明仍是当前，不宜直接删文件

磁盘包装在读侧暴露 `getIndexDir()`、`getSchema()` 等接口，能通过磁盘结构回答蓝图和字段信息。后台释放旧磁盘对象会把持旧视图的查询和其文件绑定在销毁关系中，避免只按目录名删除文件而别的请求仍在做磁盘访问。融合只在确定的新结果生成后，替换源并进入生命周期回收；旧快照还可达时先保留其所需资源，是 `_old_source_list` 与磁盘对象清理要解决的问题。

模式改变时还有一条单独路径。`setSchema` 接到新模式，清掉已删字段，创建新内存索引，`commit_and_wait` 让之前的索引任务结束，再由 `doneSetSchema` 对旧活跃段做保存标记、在需要时把旧段放入冻结列表并上新段。这不等于不论变化如何都全量重处理；新模式的哪些内容重用已有段、哪些需要重建由索引管理与上层重配置共管。并发任务观察到的变化代要求另外重试，因此“一次调用一定完成全部合并且用户永不等待”不是实现事实。

## 一次操作里数据怎么变

用一个不含外部真实时序的四个不同文档示例：A 在一号内存段，B 从该段刷到磁盘一，C 在二号内存段，D 从内存刷到磁盘二。实际调度可交错，查值以源集合和选择器为准。

1. **A、B 写入一号内存。** 当前活跃源 ID 为一。插入将 A、B 的 LID 指向它，集合能把同一个词在内存中的命中归给这两份文档；匹配结果读取每份文档当前来源的内容，不把别的源中旧项相加。
2. **封住一号并换入二号。** 初始化刷新需要当前文档可继续写入，保存有效范围与选择器信息，新的当前源 ID 为二，集合保留一号并加入二号；旧段在此刻既未删文件也未退出查询。C 写入二号后，只把 C 定位到二。
3. **一号变磁盘源一。** 后台经 `flushToDisk` 写出索引，创建磁盘包装并排队；维护线程确认变化代仍匹配，在集合中把一号替换成磁盘源一。A、B 仍指该源，因此它们可以被搜到但产生命中的对象已经从内存变成可读磁盘。一号不再接收写入；这并不意味着三号磁盘融合已经在做。
4. **磁盘二在之后上架。** 二号内存中的 C 写出后也换入磁盘二，D 指常驻磁盘的不同源；此时有足够历史源可尝试融合时，调度才可能选择融合。后台合并期间查询仍可用当前源列表；实际发布由维护线程把融合后的集合换入，不依赖勾一条“会话已清空”的前置条件。
5. **融合后集合重新编号。** 新源结果按被合并的来路编号，选择器减去编号偏移，原列表被新的索引集合替换，活跃内存源仍占自己的位置。查询继续跨新旧结构，不能通过旧的相对源号去寻找一个已回收的文件。失败或信息不足时，维护者没有完成后融合发布条件，不能把重试设想成成功删除或已合入。

这里所说的“源”是内存段、磁盘段、预热包装所代表的结构，不是文档类型或不同机器上的副本；同一数据库内选择源与集群中把请求送到哪台内容节点是不同层次。

## 关键取舍

### 用一份选择器筛历史匹配，允许副本多的旧视图存在

每次更新不去同步清理所有文件中的旧词项；内存把删除落入当前源，查询以选择器为准。这允许内存写法和磁盘结构差异并存，并给后台释放空间时间。代价是查询蓝图仍可能要面对多份源，文档量变大时没经过融合的源越多，建立和混合候选的成本又如何变化需由实现与基准确定。索引融合减少保留的旧段数，不是让查询少做所有过滤。

<figure class="wiki-viz" data-viz="vespa-segments-flow" data-kind="flow-chart" data-title="内存刷新和磁盘融合分属两种目标与调度路径"></figure>

借助 `_new_search_lock` 与 `_source_list` 切换可用的集合版本，后台提交在 `_state_lock` 下确认模式并取得读图所需信息；这些锁和普通查询持有的集合引用不是同一层保护。更新时序由主执行线程发布，文件读写可在其后独立完成。

### 一个维护者持多个读视图，后台工作用快照加提交验证

由主线程交换集合，查询在锁的区间拿到一份集合引用；后台 I/O 使用 `FlushArgs` 与 `FusionArgs` 中的旧材料和检查代号。若期间模式或文档信息改变，不能仍把旧结果当成最终状态，需重做。这对并发有真实成本，但换来旧请求可完成和发布状态一致的边界；不能说后台工作完全无锁或读者永不看到等待。

### “全部已刷”与“旧段已融合”不同，分开达成目标

一次刷新期望把当前批次的内存结构转成磁盘可读形式；融合只处理多个磁盘源的空间结构。融合目标可以报告不能运行却仍让序列记录向前推进，内存目标则有其可能的空段跳过和刷盘序列更新。把两者混成一个布尔值，将无法同时表达“数据已经可持久、却还不需要回收”的状态。

## 边界与常见误解

- **“IndexManager 保存所有的历史磁盘列表。”** 薄类主要转给 `IndexMaintainer`，底层列出磁盘结构并交给维护和查询视图。Freezing、刷盘上架、合并和移除文件的职责有分工，不能只看门面构造体里有没有几个文件数组。
- **“一个当前索引 ID 始终代表活跃内存段。”** `_current_index_id` 是源集合里的相对位置；`_current_index` 才是当前活跃内存，融合会重编号。源 ID 不足以代替指到具体段对象的引用。
- **“融合完成之前要停止接收或查询。”** 融合与刷盘有后台 I/O 路径，可继续创建内存输入；源列表是原子替换引用，查询还能持有旧集合。这里不推导整个引擎在未来任何配置下都无锁；维护者确实有锁、提交队列和重试要求。
- **“磁盘上出现文件就说明查询已经使用且可以删旧文件。”** 结果被包装和发布后才进入相应源视图；仍在使用的旧集合可能继续依赖旧磁盘结构。多数上架还有回到维护线程的提交条件、模式及变化代号校验。
- **“两段之间存在合并冲突，所以只保留一份副本便够。”** 内存、磁盘与包装可同时存在，由不同性质的角色支撑写入、查询与回收；真实存储可能是同时在内存映射或缓冲区中的文件。本页不拿一个笼统的副本倍数替代实际内存开销。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [indexmanager.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/indexmanager.h#L16-L61) | `IndexConfig`、成员和操作实现 | 门面、默认上限与真实维护者的分工 |
| [indexmanager.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/indexmanager.cpp#L46-L82) | 构造、内存/磁盘包装和融合委托 | 从上层公开接口到具体后端操作的连接 |
| [indexmaintainer.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.h#L40-L103) | `FrozenMemoryIndexRef`、当前索引和列表 | 内存段的两类角色 |
| [indexmaintainer.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.h#L185-L230) | `FlushArgs`、`FusionArgs` | 后台任务的输入与旧引用 |
| [indexmaintainer.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L296-L340) | `swapInNewIndex`、`replaceSource`、`appendSource` | 集合变动与预热 |
| [indexmaintainer.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L364-L424) | 新源启用、封存列表处理和输出源 ID | 初始化刷盘与后续上架 |
| [indexmaintainer.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L503-L568) | `doneFlush`、`doneFusion` 校验与替换 | 发布前验证、源号重排 |
| [indexmaintainer.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexmaintainer.cpp#L1037-L1064) | 插入、删除与源选择同步 | 当前源与文档版本的关系 |
| [indexcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcorespi/index/indexcollection.cpp#L114-L151) | 混合器与遍历源创建蓝图 | 查询如何跨源工作 |
| [memoryindexwrapper.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/index/memoryindexwrapper.cpp#L33-L44) | `flushToDisk`、`IndexBuilder`、`getSerialNum` | 内存包装负责的输出形态 |

## 参考

- [Vespa：内存中全文索引](https://docs.vespa.ai/en/proton.html)：数据写入、内存索引和磁盘索引的部署语境。
- [Vespa：刷新和融合](https://docs.vespa.ai/en/proton.html#indexing)：检查磁盘段的默认机制与配置，源码实现以本页引用为准。
- [Vespa：刷盘操作](https://docs.vespa.ai/en/reference/proton.html)：运维目标的入口；监控显示与内部提交顺序不能混同。

## 与主核 / AI 的关系

这一层处理的是词项、位置及倒排等全文索引数据，不能仅因它把多个可搜索结构包装成集合，就断定其中所有源都是 HNSW 图。张量、ANN 和属性字段有自己的对象与存储，管理者的跨源发布和序列号思路可以作为相近系统设计的参照，但不替代它们各自的生命周期。对检索应用，结论是先用合适的召回层得到指定数量的文档，再读取真正可排序的特征；旧磁盘命中是否是当前版本、以及预计算结果能否立即被查到，要回到索引发布与选择语义。索引融合降低结构数量，并不意味着它改变了原文档的定义、模型评分或助力解释它生成内容。
