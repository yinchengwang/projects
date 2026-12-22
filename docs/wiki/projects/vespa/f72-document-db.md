---
project: vespa
feature: document-db
title: DocumentDB：文档数据库与子数据库组织
page_type: feature
schema_version: 2
refs:
  - path: searchcore/src/vespa/searchcore/proton/server/documentdb.h
    symbols: [DocumentDB, _docTypeName, _bucketSpace, _writeService, _activeConfigSnapshot, _subDBs, _feedHandler, _state, _baseDir, DocumentDBConfigSP]
  - path: searchcore/src/vespa/searchcore/proton/server/documentdb.cpp
    symbols: [DocumentDB, prepare_reconfig, performReconfig, reconfigure, applyConfig, applySubDBConfig, setActiveConfig, close]
  - path: searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.h
    symbols: [DocumentSubDBCollection, _subDBs, _retrievers, _reprocessingRunner, _readySubDbId, _remSubDbId, _notReadySubDbId, prepare_reconfig, applyConfig, getFeedView, getFlushTargets, createRetrievers]
  - path: searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp
    symbols: [DocumentSubDBCollection, prepare_reconfig, complete_prepare_reconfig, applyConfig, getFeedView, getFlushTargets, createRetrievers, close]
  - path: searchcore/src/vespa/searchcore/proton/server/document_db_reconfig.h
    symbols: [DocumentDBReconfig, _ready_reconfig, _not_ready_reconfig, _start_time]
  - path: searchcore/src/vespa/searchcore/proton/server/document_subdb_reconfig.h
    symbols: [DocumentSubDBReconfig, _old_matchers, _new_matchers, _old_attribute_manager, _new_attribute_manager, _attribute_manager_reconfig, complete]
  - path: searchcore/src/vespa/searchcore/proton/server/reconfig_params.h
    symbols: [ReconfigParams, configHasChanged, shouldSubDbsChange, shouldIndexManagerChange, shouldAttributeManagerChange, shouldMaintenanceControllerChange]
  - path: searchcore/src/vespa/searchcore/proton/server/documentdbconfig.h
    symbols: [DocumentDBConfig, compare, ComparisonResult, attributesChanged, indexschemaChanged, documenttypesChanged]
  - path: searchcore/src/vespa/searchcore/proton/server/searchabledocsubdb.h
    symbols: [SearchableDocSubDB, _indexMgr, _rSearchView, _rFeedView, _fastUpdCtx]
  - path: searchcore/src/vespa/searchcore/proton/server/storeonlydocsubdb.h
    symbols: [StoreOnlyDocSubDB, Config, Context, _doc_type_and_subdb_name, _baseDir, _bucketDB, _metaStoreCtx, _dms, _iSummaryMgr, _iSearchView, _iFeedView]
  - path: searchcore/src/vespa/searchcore/proton/server/fast_access_doc_subdb.h
    symbols: [FastAccessDocSubDB, _fastAccessAttributesOnly, _fastAccessFeedView, AttributeManager, createAttributeManagerInitializer]
  - path: searchcore/src/vespa/searchcore/proton/server/combiningfeedview.h
    symbols: [CombiningFeedView, _views, _metaStores, _calc, _forceReady, getReadyFeedView, getRemFeedView, getNotReadyFeedView, getDocumentMetaStorePtr, shouldBeReady, findPrevDbdId]
  - path: searchcore/src/vespa/searchcore/proton/server/maintenancecontroller.h
    symbols: [MaintenanceController, killJobs, syncSubDBs, getPaused]
---

# DocumentDB：文档数据库与子数据库组织

## 先讲个场景

某台内容节点问：“这篇文档属于哪份数据库？”答案不能只缩小到文档类型。Proton 中，`DocumentDB` 管理指定文档类型的文档集合，并绑定用于存放它的 `BucketSpace`。数据库里还有更细的单元：按元数据管理数个存储或可搜索子库，数据库级的写入服务、配置、维护、指标和 feed 视图再把这些单元组织成一致的入口。

“仅存储”在类名上不等于整个对象只含一个字节数组：实际用 `StoreOnlyDocSubDB` 这一族承载，就可能有文档存储、元数据、快速访问或 feed 等能力，但并没有装配与 `SearchableDocSubDB` 相同的索引与属性管理器。删除中和未就绪的文档也可能保留字段内容，却不会因为文档还在后端就自动进入全文或属性检索。这一页要讲的是这些库由谁装配、谁负责查询与写入，以及配置为何需要知道它们的变化。

<figure class="wiki-viz" data-viz="vespa-documentdb-arch-layers" data-kind="arch-layers" data-title="文档数据库统管边界，子库的字段存储与查询能力分层"></figure>

## 一句话职责

`DocumentDB` 面向一个文档类型、一个桶空间组织内容节点数据：在顶层维护文档写入、配置快照、桶状态、维护调度与家族接口，在内部通过 `DocumentSubDBCollection` 聚合具体子库。它把 feed view、重处理、刷盘目标和关闭等动作转化为各子库的管理操作；子库分别持有自己的元数据、存储及/或查询组件。

## 机制是什么

### 一个文档数据库是以文档类型为范围的应用数据单元

看 [文档数据库声明](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.h#L101-L113)，它的顶层内容准确说是“每个文档类型需要的结构”，同时通过 `_bucketSpace` 区分空间。数据库持有文档类型名、桶空间、持久目录及 `IDocumentDBOwner` 引用。实现多个接口并非装饰：作为 `IFeedHandlerOwner` 交出 feed 入口，`IReplayConfig` 接收重放配置；作为 `IDocumentSubDBOwner` 为子库提供所有者接口，作为 `IClusterStateChangedHandler` 接收集群状态通知。因此，`DocumentDB` 是编排者，也常被上层以家族接口使用。

其构造函数把 `_baseDir` 拼成传入根目录加文档类型名，自己获得一份文档专属的持久目录；创建子库时再加入 `0.ready`、`1.removed`、`2.notready` 路径。实际的文档访问按文档类型、桶空间及 LID 等条件落到后端，每个子库保留自己的元数据和文档存储，有不同查询能力，维护共享的命名空间约束。这里数据库是文档类型范围内的运行边界，子库是同一运行家族中的角色与数据承载层。

### 子库集合有固定三种角色，不是同一类对象的三个副本

[`DocumentSubDBCollection` 的构造](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp#L30-L68)依次向 `_subDBs` 加入就绪、已删除、未就绪三类对象，`_readySubDbId=0`、`_remSubDbId=1`、`_notReadySubDbId=2`。就绪项使用 `SearchableDocSubDB`，包装 `FastAccessDocSubDB` 的上下文；已删除项用 `StoreOnlyDocSubDB`；未就绪项用 `FastAccessDocSubDB`，并配置其属性快速访问标志。三者都收到与当前数据库相关的上下文：写入服务、变更追踪、持久化目录等基础设施可以共享，各子库本身仍维护相应角色下的字段与查询责任。

这个结构解释两件容易混淆的事：一是文档被标记删除后，其内容仍可能留在删除子库，需要刷盘和清理流程使治理发生，不是单次标记便同步删掉所有物理副本；二是更新需要看见尚未就绪文档时，可使用保留的快速访问能力读取必要字段。未就绪并不等同于“完全无索引对象”，但与就绪子库的完整搜索管理器不在同一装配层级。读代码时应看对应子库的字段成员，而不是把三个角色合并成一套缓存。

### 顶层有价值的原因，是它统一拥有了跨子库的入口

`DocumentDB` 里有 `_writeService`，供各子库及写入流程使用；有 `_feedHandler` 记录文档操作、序列号、事务日志与重放状况；有 `_state` 管理加载、重放、在线和重配置等状态。`_subDBs` 只是这些成员中的一项，因此“增加一个可搜索子库”不仅是多一个存储容器，还关系 feed 视图如何组装和选用、LID 到各子库引用的回调、可查询的接收者列表及接口边界。

例如，`DocumentSubDBCollection.getFeedView` 从每个子库取得视图，再用 `CombiningFeedView` 组装，按桶空间和当前状态计算在视图前可以确定的分支；动态文档选择由 [组合 feed view 的构造及处理规则](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/combiningfeedview.cpp#L39-L57)完成。看 `getFlushTargets`，顶层收集各子库的刷盘目标；`createRetrievers` 从每个子库取检索器并交给集合级读取入口，强一致的视图还会经提交与等待去包装。这些方法避免让调用者自行猜当前文档落在哪个物理子库，而由已有规则和家族接口决定。

### 两种改变会走不同代价的道路

[`DocumentDB.applyConfig`](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.cpp#L380-L478)一开始对比旧、新配置，调用 `ReconfigParams` 询问某些组件是否需要改变。`shouldIndexManagerChange` 看索引模式，`shouldAttributeManagerChange` 看属性、导入字段或相关配置的变化，`shouldSubDbsChange` 涉及文档类型、存储、刷盘等变化。不是所有“应用了新快照”都对应相同的资源替换：只变排序程序或某个常量，可能只驱动匹配器和相关组件，索引模式不等于 Sorting 参数的别名。

`shouldSubDbsChange` 为真时，`applySubDBConfig` 投入子库应用路径，处理后更新 feed 视图；索引模式或属性管理器的维护则另有判断，消息接收者可调整，但不必等于把整个 `DocumentDB` 赋予新地址或把整套集合从头加入。已存在的子库是按角色静态创建的对象，基于配置谓词重装内部管理组件与新增一个运行时子库不是同一操作。若更改字段用途或类型，约束与已有的数据、存储需要一致，这是为什么工程上要划出索引回填、配置应用和在线拿新结构这些边界。

## 数据结构长什么样

### 顶层与子库家族：所有者、状态、装配对象

`_subDBs` 由 `DocumentSubDBCollection` 持有；配置、权重和资源出口则由通过接口注入的拥有者及指标设施管理，不由每个存储对象各自创建。

| 对象与位置 | 关键成员或职责 | 生命周期与边界 |
|---|---|---|
| `DocumentDB` | `_docTypeName`、`_bucketSpace`、`_baseDir` | 构造绑定某个文档类型；提供该数据库的目录与拥有者入口 |
| 顶层运行设施 | `_writeService`、`_feedHandler`、`_maintenanceController`、`_metrics` | 数据库层面承接写入、维护、追踪与报告；每个子库不用重新定义整个节点服务 |
| 快照 | `_activeConfigSnapshot`、`_pendingConfigSnapshot`、`_initConfigSnapshot` | 准备与应用的配置须有各自可见范围；受 `_configMutex` 等约束，不把一份新配置当作一上来就替换所有组件 |
| `_subDBs` | `SubDBVector` 与 `_retrievers` | 数组包含具体子库指针；集合字段另有检测器与共享的桶、重处理、复检设施 |
| `DocumentSubDBCollection` 的索引角色 | `_readySubDbId`、`_remSubDbId`、`_notReadySubDbId` | 索引是构造时的固定角色位置；不代表枚举出全部文档类型或文件 |
| `DocumentDBReconfig` | `_ready_reconfig`、`_not_ready_reconfig` | 将准备结果装在本次重配置对象里；含不同子库的准备项，但不是一条文档记录 |
| `DocumentSubDBReconfig` | 旧的与新的 `_matchers`、`_attribute_manager` 等待换引用，和 `_attribute_manager_reconfig` | 重配前准备新的组件或替换计划；应用时由拥有者决定互换边界 |
| `FastAccessDocSubDB` | `_fastAccessAttributesOnly`、`_fastAccessFeedView`、属性资源管理器 | 就绪和未就绪路径的共享能力层；属性快速访问存在的范围受角色与配置约束 |
| `CombiningFeedView` | `_views`、`_metaStores`、`_calc`、`_bucketSpace` | 同一入口携带各角色视图、元数据探测和状态计算器，不把内容整份复制到组合对象 |
| `DocumentSubDBCollection` 的读取与后台列表 | `_retrievers`、`_reprocessingRunner` | 被组合保留的角色服务列表；后者收纳应用配置所得任务，由上层按状态与序列安排推进 |

“新版本已有新对象”和“新版本已经作为当前配置发布”是两件事。源码结构先制造可替换的候选，再把完成后的对象用于应用；不能只凭出现 `_new_` 成员就认为读请求已看到新布局。`DocumentDB` 的线程注释提醒：除明确说明线程安全的方法，类方法不能直接当并发调用入口，不能因为准备了新对象就假定整个类自带无锁并发读写。

其次是角色与数据的区分：每个子库可能有自己的元数据、文档存储及索引、属性管理组件；顶层也有自己的文档类型名、桶空间和共享的写入服务。同一进程中的多个数据库可以共用线程基础设施，不等于它们共享文档或设计成同一恢复退路。集合只保存子库引用和聚合接口，底下的配置、索引能按变化替换；数据库目录和角色位置具有更长的生命周期。阅读共享基础时，应区分传进去的 `Context` 与各子库持有的内容。

上层还应知道为什么同一套子库接口不能随便多出第四种角色。首先要设计 feed view 怎样按文档定位并处理新旧位置，然后要说明检索器、提交顺序、维护任务和跨子库引用如何得到正确解释；缺一项都可能让调用者在正常搜索里看到不同角色不兼容的值。若只在集合里追加一个普通存储容器，却没有这样的协调，很难说它已被纳入已有路由。

<figure class="wiki-viz" data-viz="vespa-documentdb-roles-state" data-kind="collection-state" data-title="三种子库角色在构造时固定，重配置改为在内部准备并应用新的组件"></figure>

## 怎么实现的

### 拥有者先给出文档容器，子库才在里面分工

看 `DocumentDB` 的构造初始化列表：它从传入快照取线程服务配置，初始化数据库写入服务、创建 feed handler，再构造 `_subDBs`。集合构造器构造三处子库并共享一个桶数据库句柄；每个子库有自己的路径角色、状态或查询组件。数据库构造函数随后把桶处理器的回调设置到 feed handler，意识到上层看不到子库的内部字段，必须借该家族接口连入写入流程。

反过来的指向也有：子库通过所有者访问相关基础设施；外部的 `IDocumentDBOwner` 则可能管理多个数据库并提供全局资源。`DocumentDB` 的成员里还有一个资源转发器和一个 `IDocumentDBReference` 注册区间的用法，表明一个数据库既被本地树持有，也被节点层的路由和资源观察看到。它的构造函数没有把每一份子库对象复制到外层；而是给每个子库传入所需上下文，最后为上层返回相应的 `DocumentDB::SP`。

### 三类角色为何恰好各自选择不同能力

看 `SearchableDocSubDB`，它在 `FastAccessDocSubDB` 及 `StoreOnlyDocSubDB` 的基础上保存 `_indexMgr`、`_indexWriter`，搜索视图提供匹配和属性管理者；文档存储、元数据和摘要则沿继承链组合。`FastAccessDocSubDB` 继承存储角色，保存 `_fastAccessAttributesOnly` 与快速访问 feed view；未就绪库使用后者但限制为快速访问属性。`StoreOnlyDocSubDB` 自身直接拥有元数据 `_dms` 与摘要适配等成员，给删除文档保留资料；它不装配完整的可搜索库，却也并非没有索引对象。快速访问子库用属性值配合文档存储支持部分更新与选择，未就绪的角色可只保留这条路径。

数据库会用桶空间与状态决定如何路由：`CombiningFeedView` 保留 `_views` 与相应 `_metaStores`，在操作准备时可选择未就绪或就绪库，并检查其他角色的已有文档。公开查询还要看具体子库暴露的搜索接口和状态，不能因 manager 框架接受查询就认为删除中、未就绪都可被普通全文检索命中；同名的正常文档访问与不同角色之间内部协调是两条边界。

### 先装可运行的一部分，再把继承的写入流程打开

源码的启动路径分成任务准备与提交：`DocumentDB.start` 通过内部初始化入口启动初始化，`waitForInitDone` 与初始化状态分开等待。初始化任务先经 `_subDBs.createInitializer` 请求各子库准备自己的资源，之后汇总文档元数据与属性初始化等结果，才经初始化门让可用状态推进；重放恢复可由另一个入口等待。这还是管理层的启动阶段，构造器里已经开始处理日志、加载配置及设置桶处理器，不能概括成只有一个 `sleep` 后切入在线。

`_feedView` 被 `VarHolder<IFeedView::SP>` 持有，`syncFeedView` 从当前子库集合取组合视图后更新，供 feed handler 使用；这是替换视图引用，不是改写各子库的存储。`_state` 给出启动重放状态，在线变更时的判断使重配置不误触发重处理；状态变化不意味着某个属性对象无故被重新分配。数据库把自己接收的集群状态转向子库，使各子库有相应状态，同时更新给组合视图用到的计算器。

### 重配置的准备与提交不能单看一个大开关

看 [`DocumentSubDBCollection` 的三个重配置方法](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp#L206-L237)。`prepare_reconfig` 先向就绪与未就绪子库准备新组件，返回 `DocumentDBReconfig`；此处不跑删除子库的完整准备。`complete_prepare_reconfig` 在拿得到文档号上限及序列号时完成可运行准备，遵循数据库的提交时序。`applyConfig` 才把新对象和重处理任务在各子库应用进去；已删除子库也在该路径上准备并应用，所以不能省略它而说所有配置更新只影响可查询集合。

`DocumentDB.applyConfig` 在 `_subDBs.complete_prepare_reconfig` 前按当前块判断是否写入一份新配置：先完成文档同步，再在新版本确有差别且已有重放条件时落配置与日志并取得序列号。应用后同步 feed view；某些索引或维护变化进一步触发相应处理。任务准备好的内存对象不会自动替代持久配置，新的序列号只有在配置实际记录时才会取得。准备中的新属性管理器和 matchers 是候选对象；完成准备若创建新管理器，也仍由应用步骤纳入可见结构，配置构建成功不等于查询端已经可以访问。

### 四种子库装配与数据可见性

`ReconfigParams` 的输出是细粒度意图：`shouldMatchersChange`、`shouldIndexManagerChange`、`shouldAttributeManagerChange`、`shouldSummaryManagerChange`、`shouldSubDbsChange`、`shouldMaintenanceControllerChange`。例如重排模型或某些排序规则可能只涉及匹配器一侧；文档类型的存储变动则既影响字段如何表示，也涉及子库的装配输入。它驱动匹配器、属性管理者、摘要管理者和子库相关的重配置动作；`ReconfigParams` 各项条件决定应更新什么，不能把任一开关为真都当成整套对象必换。可有不同的管理与更新范围。参数更新还需与字段布局约束一致，不能只声称“热改参数很便宜”而不看它所触发的管理器和数据路径。

### 四种子库装配与数据可见性的几个判断

- **就绪库出现新字段。** 可搜索子库的装配包含相应属性或索引管理器；新结构是否生效取决于配置、管理器和相关数据是否可恢复。一个字段由属性变为带全文用途并不是换一个“更高级的容器”，会触发针对 `indexschemaChanged`、`attributesChanged` 等的判别，且必须考虑重处理与已有数据。
- **只调整维护或某内部参数。** `applyConfig` 可能只涉及索引配置或 maintenance，前者向索引管理器处理 schema，后者在控制器需要变化时清理旧作业并重新下发配置；不需要增加新的子库条目。重处理队列与片上管理器更新是两条应分辨的路径。
- **关闭前先处理跨库并发。** `close` 等待在线入口，设关闭状态并等待引用归零；停止维护后清引用，经视图提交并关闭各子库。上层应先解除 feed 路由，因为等待操作与停止线程有明确假设。构造与关闭都要遵守这类前提。
- **恢复错误不能推成“整个数据库已经替换”。** 删除子库的替换、单个管理器的准备等都有各自边界。本页的检查说明某些准备先于发布；它并没有给任一步失败一律继续沿用旧库的代码级保证。应用层如何处理加载或重配置失败，须另看运算符及生命周期代码，不把中间变量名字当作故障策略。

## 一次操作里数据怎么变

下面以一条已经到在线模式、字段使用方式发生变化的 schema 配置为例。没有把每条文档操作也算成一次重配。

1. **比较旧快照与新快照。** `DocumentDB.applyConfig` 从 `_activeConfigSnapshot` 取得旧值，`compare` 判断索引结构、字段属性或刷盘等项是否改变，派生轻重意图。这是一个文档类型边界的配置比较，不是逐条扫描该数据库中的所有文档。
2. **准备候选。** 通知负责人可能在更早的 Proton 重配置线程处理；`prepare_reconfig` 只对需要改动的子库产生候选，装入 `DocumentDBReconfig`。对应的旧对象仍属于运行路径，新 matcher、attribute manager 或待换状态仅在准备物里待用，执行删除库上的独立应用准备另有后步。
3. **按数据库次序完成与记录。** 主执行线程对候选完成准备并先同步到需要的序列；若重放配置确有变化，写配置与日志、取序号。写线程在应用前后各有协调；不是由后端随便一个子库返回就另行宣称全局配置已生效。
4. **应用、汇合与后续。** 根据 `params`，子库应用新组件、索引管理器处理新 schema，维护运行辅助也许重配；collection 将重处理任务放入 runner，顶层用 `syncFeedView` 安装由当前各子库取出的新视图，更新管理器用的写入限制及配置，调用结束前还可清理移除字段的相关数据。不是整个文档内容在切换瞬间全部被复制到新数据库。
5. **读与写入下次经新边界。** 后续请求继续从同一数据库入口取视图或路由到子库；就绪集合套用新的匹配规则，按需触发重处理，完成后再按字段可用性查询。引用可用性与补建状态影响端到端可见性；内存旧引用不保证某次正在执行的算术或取档请求已改用新属性列。

<figure class="wiki-viz" data-viz="vespa-documentdb-type-flow" data-kind="flow-chart" data-title="比较配置后分开处理结构应用与局部参数更新"></figure>

## 关键取舍

### 让顶层成为边界，不把它做成所有索引算法的合集

如果把 `DocumentDB` 做成一个同时拥有全部索引、全部字段类型的单块，它会替不同字段实现处理查询。这里由索引管理器、属性和摘要各自继承并组合在子库；顶层保留统一配置、写入、状态和资源边界。关键好处是能从该类找到“这份数据库有哪些角色”及“一份配置会触及哪一区域”，而不是把日志、缓存、每文档倒排都塞进同一个类。代价则在类名与能力有错位：`StoreOnlyDocSubDB` 仍可保留专用的索引实现，想要区分出不走全文与属性搜索必须沿成员和继承链看，而不是只看商店的标签。

### 固定的库角色与统一生命期，换来可推断的路由

共享桶空间计算器、组合 feed view 和元数据救援路径，都是以稳定的角色与对象身份为依据。耦合有成本：改变角色集合比替换某个查询执行器更重，库的删除、关闭及重配要同时协调。收益是同一个数据库可以安全区分真正就绪、删除中与未就绪，而不同查询入口不必各自记住地下管理器布局。

### 先准备、后包装、再提交，留出不同步代价

变更不以输入一行新配置作为完成条件：准备可占独立线程，写入主执行线程在确定的序列边界挂上新对象，需要的数据变更则交由重处理机制。读者的后果是重配可能不是瞬时的，但设计避免让一次普通字段更新在每次被查询前再准备转换。代价是存在多个配置经验和需要清理的中间复制件；没有这些工作而有多个库位，就容易同时写入两套准备态。

## 边界与常见误解

- **“一个 DocumentDB 等于一台机器或一个节点。”** 在 Proton 一侧它按文档类型组织，还带桶空间边界。是否同一台节点、有哪些集群或其他空间，由节点装配和更高层负责；不能从文档类型称谓推断数据只有一个分片或无副本。
- **“仅存储子库什么都不索引。”** 其类名表示角色偏重存储，可能有元数据与快速访问结构；就绪可搜索子库与未就绪/删除角色需要分开看。没有完整的可搜索管理器，不等于内部没有任何索引组件。
- **“配置变了都会热插一个子库或完全重建数据库。”** 子库作为固定角色被构造，内部管理器和管理器内的数据布局可以按差异准备与更新。对比新配置决定变化范围和动作；索引结构变化需要有意安排重处理，见“数据库”这一层和具体组件的共同实现。
- **“`prepare` 成功就代表马上已应用，应用后的请求无等待。”** 准备与记录、完成和应用并不在同一成员的同一语句内，有执行线程与时序约束；重处理任务给人额外的恢复窗口。仅把一个字段塞到 MVCC拷贝就称重配原子完成，有过分简化之嫌。

## 源码落点

| 源码 | 关键证据 | 作用 |
|---|---|---|
| [documentdb.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.h#L88-L165) | `ActiveDocs`、`DocumentDB` 成员 | 顶层管线、配置、状态与子库容器 |
| [documentdb.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.h#L285-L336) | `start`、`waitForInitDone`、`getNumDocs`、`getDocumentSubDBs` | 启动与查询入口 |
| [documentdb.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.cpp#L144-L230) | 构造与 `init` 相关设置 | 每个数据库目录及子库上下文的装配 |
| [documentdb.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.cpp#L365-L400) | 子库应用和比较 | 先给配置差异命名 |
| [documentdb.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentdb.cpp#L403-L470) | 配置记录、子库变更、序列操作与维护 | 应用边界与各类动作 |
| [documentsubdbcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp#L30-L69) | 三个索引角色及其对象 | 子库家族不是可随意扩大的集合 |
| [documentsubdbcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp#L206-L237) | `prepare_reconfig`、`applyConfig` | 就绪与未就绪准备，删除库应用；重处理进入 runner |
| [documentsubdbcollection.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/documentsubdbcollection.cpp#L239-L280) | `getFeedView`、`getFlushTargets`、`setBucketStateCalculator` | 顶层聚合视图、刷盘与集群状态 |
| [document_db_reconfig.h](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/document_db_reconfig.h#L12-L44) | 三步说明与两个子库成员 | 解释重配置对象 |
| [reconfig_params.cpp](/D:/opensource-repos/vector/vespa/searchcore/src/vespa/searchcore/proton/server/reconfig_params.cpp#L10-L51) | 各管理器是否更新 | 比较事实如何成为重配决策 |

## 参考

- [Vespa：Proton 引擎](https://docs.vespa.ai/en/proton.html)：内容节点引擎、文档存储与索引之间关系的概念入口。
- [Vespa：内容节点配置应用](https://docs.vespa.ai/en/content/reconfig.html)：应用包的配置生效及重处理的部署语境；具体类顺序以这里的源码为准。
- [Vespa：应用的 schema](https://docs.vespa.ai/en/reference/schemas.html)：模式字段、存储与索引用途的声明入口。

## 与主核 / AI 的关系

`DocumentDB` 是检索数据在内容节点上的组织单元：近似最近邻、张量评分和摘要返回都能在相应子库中使用，但数据库顶层不做召回或生成。它类似数据库主核的运行时对象：一个所有者管理存储、事务协调与辅助结构，字段存储再选择专有索引。对主核和面向助手的系统，有意思的责任边界在这里：放大或改变向量索引，使更新完成较早；改变文档数据模型或存储角色，则要重新安排检索、过滤与返回的数据来源。模型提供候选、改写或质量标注，数据库负责让字段值和支撑它的索引可运行，两者不可混进同一个 manager。
