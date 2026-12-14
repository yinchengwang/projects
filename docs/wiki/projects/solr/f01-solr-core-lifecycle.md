---
project: solr
feature: solr-core-lifecycle
title: SolrCore 的创建与卸载：容器管生命周期，核心持有索引
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/core/CoreContainer.java
    symbols: [CoreContainer, create, getCore, unload, unloadWithoutCoreOp, createFromDescriptor, inFlightCreations]
  - path: solr/core/src/java/org/apache/solr/core/SolrCore.java
    symbols: [SolrCore, doClose, closeSearcher, initSearcher, refCount, reload, cloneForReloadCore, unloadOnClose]
  - path: solr/core/src/java/org/apache/solr/core/SolrCores.java
    symbols: [SolrCores, putCore, remove, isLoaded, getCoreFromAnyList, getCoreDescriptor]
  - path: solr/core/src/java/org/apache/solr/core/ConfigSet.java
    symbols: [ConfigSet, getSolrConfig, getIndexSchema]
  - path: solr/core/src/java/org/apache/solr/core/StandardIndexReaderFactory.java
    symbols: [StandardIndexReaderFactory, newReader]
  - path: solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java
    symbols: [SolrIndexSearcher, getIndexReader]
---

# SolrCore 的创建与卸载：容器管生命周期，核心持有索引

## 先讲个场景

你接手一台跑着十几个 collection 的 Solr 节点，运维问了三个问题。第一，为什么同一个 JVM 里能同时挂这么多互相独立的索引，一个 collection 改配置不会影响另一个？第二，为什么 `UNLOAD` 一个 core 之后，手里还攥着旧 `SolrCore` 引用的那段代码会在下一次查询时抛异常，而不是继续返回旧数据？第三，为什么按名字请求一个尚未加载的 core 时，Solr 会自动把它加载起来，而重复请求同一个名字又不会造出两份索引？

这三个问题都落在同一个对象上：`SolrCore`。它是 Solr 里「一个独立索引 + 一套独立配置」的持有者，而它的生与死由外面的 `CoreContainer` 掌管。`CoreContainer` 只维护「名字到 core」的登记表与一组集群级单例，`SolrCore` 才真正持有 `SolrConfig`、`IndexSchema`、`SolrIndexSearcher`、`UpdateHandler` 与目录工厂。卸载时，容器先把 core 从登记表里摘掉，再让 core 自己释放读写器与监听器——所以旧引用在卸载后仍然指向那个对象，但它依赖的资源已经被关掉了。

这一页沿着源码逐行讲清楚这件事：`CoreContainer.create` / `getCore` / `unload` 怎么编排生命周期，`SolrCore` 的构造函数怎么把一份 `ConfigSet` 装配成一个可查询的索引，`refCount` 为什么是「延迟释放」的闸门，以及 `close()` 里那一长串资源关闭顺序为什么不能随意调换。

## 一句话职责

`SolrCore` 是一个自带配置、schema、searcher 与更新处理器的独立索引实例；`CoreContainer` 是按名字登记、查找、创建和卸载这些实例的容器，它掌握生命周期却不持有索引正文，真正的数据与读写器都归 core 自己所有，因此多核心能在同一进程内彼此隔离，而卸载一个 core 只会释放它自己的那一份资源。

## 机制是什么

### 三层归属：容器、核心、索引

Solr 的对象层级是 `CoreContainer` → `SolrCore` → `SolrIndexSearcher`/`IndexReader`。`CoreContainer` 里维护的是一张「core 名字到 `SolrCore`」的映射（实际由 `SolrCores` 承载）和一批集群级组件（ZooKeeper 控制器、指标管理器、Jersey 处理器缓存等）；它知道有哪些 core、各自什么状态，但不碰具体索引文件。每个 `SolrCore` 才持有自己的 `solrConfig`、`schema`、`updateHandler`、`directoryFactory` 与 `_searcher`。而 `_searcher` 是一个 `RefCounted<SolrIndexSearcher>`，包住真正读 Lucene 索引的 `SolrIndexSearcher`，后者通过 `getIndexReader()` 暴露底层的 `IndexReader`。

这层归属决定了多租户隔离的边界：不同 core 可以指向不同数据目录、用不同 schema、装不同请求处理器，因为这些东西全是 core 的字段；但它们共享容器的集群组件，所以一个节点上的多个 core 能共用同一条 overseer 连接与同一套指标后端。隔离发生在 core 这一层，共享发生在容器这一层。

### `ConfigSet` 是装配蓝图，不是索引本身

构造 `SolrCore` 时传入的是一个 `ConfigSet`。`ConfigSet.getSolrConfig()` 与 `ConfigSet.getIndexSchema()` 分别给出这个 core 的运行配置与字段模型。`SolrCore` 的构造函数把 `solrConfig` 与 `resourceLoader` 存成字段，把 schema 通过 `setLatestSchema(schema)` 挂上去，然后依次初始化目录工厂、恢复策略、`SolrCoreState`、数据目录、编解码器与索引。换句话说，core 不等于配置，core 是「配置 + 一份具体索引」的绑定；同一份 `ConfigSet` 可以被多个 core 共享，但每个 core 有自己的索引目录与 searcher。

`reload` 走的是另一条路：它不就地修改现有 core，而是用 `cloneForReloadCore` 造一个继承同一 `UpdateHandler` 与 `SolrCoreState` 的新 core，再 `newIndexWriter` 让 writer 读上新配置、`getSearcher(true, ...)` 强制开一个新 searcher。旧 core 由调用方在切换指针后减引用释放。这是「广泛读取的对象做成不可变快照 + 指针替换」这一工程立场在 core 层的体现。

### 生命周期由引用计数裁决

`SolrCore` 有一个 `private final AtomicInteger refCount = new AtomicInteger(1)`：core 创建时计数是 1（容器持有这一份），`open()` 把计数加一，`close()` 把计数减一，只有当减到 0 才真正调用 `doClose()` 释放资源。这个设计让「正在服务请求的 core」不会因为你调了一次 `unload` 就被抽掉底层资源：只要还有请求持有引用，计数就大于 0，资源继续可用；等最后一个引用归还，资源才被回收。

`close()` 里还有一道防御：`count < 0` 时只记错误日志并断言，不再重复释放。`isClosed()` 直接判 `refCount.get() <= 0`，`getOpenCount()` 返回当前计数。这把「core 是否可用」变成了一个整数状态，而不是一个需要跨线程同步的布尔标志。

### 卸载是一次「摘牌 + 减引用」

`CoreContainer.unload(name, ...)` 先 `waitAddPendingCoreOps(name)` 拿到这个 core 的操作锁，再调 `unloadWithoutCoreOp`。后者从 `SolrCores` 取出 descriptor、从登记表里 `remove(name)`、删掉 descriptor 与 `core.properties`，然后在云模式下取消恢复、停掉从 leader 的复制，最后 `core.unloadOnClose(...)` 加上 `core.closeAndWait()`。`closeAndWait` 本质就是 `close()` 后再等 searcher 彻底关掉。所以卸载分成两个动作：容器层把 core 从「可按名找到」的状态里摘掉，core 层才去释放它占的资源。

### 资源关闭有严格顺序

`doClose()` 的顺序不是随意排的。它先关带后台线程的异步执行器与熔断器，再停指标上报，再通知 `CloseHook.preClose`；接着关请求处理器、响应写入器、搜索组件、查询解析器、值源解析器与转换器工厂，再关 `updateHandler`；然后 `decrefSolrCoreState` 减索引写入器状态，关 searcher 执行器并 `closeSearcher()`；最后按 `coreStateClosed` 决定是否清理旧索引目录、释放快照目录、关目录工厂，并通知 `postClose`。注释明确写了「先关熔断器再关指标，因为有些熔断器用指标」——这种顺序约束是卸载逻辑里最容易踩坑的地方。

<figure class="wiki-viz" data-viz="solr-core-lifecycle-layers" data-kind="arch-layers" data-title="CoreContainer 到 SolrCore 再到 SolrIndexSearcher/IndexReader 的三层归属与隔离边界"></figure>

## 数据结构长什么样

### `CoreContainer` 的登记表

`CoreContainer` 不直接用一个裸 `Map` 管 core，而是把状态拆进 `SolrCores`：`putCore` 登记一个新 core，`remove(name)` 摘掉一个 core，`isLoaded(name)` 判断是否已加载，`getCoreFromAnyList(name, incRefCount, id)` 按名字查找并按需要增加引用，`getCoreDescriptor(name)` 拿描述符。此外还有 `inFlightCreations` 这个 `ConcurrentHashMap.newKeySet()`，专门记录正在创建中的 core 名字——源码注释指向 SOLR-14969，防止同名 core 被并发创建两次。core 的描述符（CoreDescriptor）与实例（SolrCore）分开存放，卸载时两者都要清掉。

### `SolrCore` 持有的资源清单

| 字段 | 类型 | 谁初始化 | 卸载时怎么释放 |
|---|---|---|---|
| `solrConfig` | `SolrConfig` | 构造时取 `configSet.getSolrConfig()` | 随 core 对象回收 |
| `schema` | `IndexSchema` | `setLatestSchema(schema)` | 随 core 对象回收 |
| `_searcher` | `RefCounted<SolrIndexSearcher>` | `initSearcher(prev)` | `closeSearcher()` |
| `updateHandler` | `UpdateHandler` | `initUpdateHandler(...)` | `updateHandler.close()` |
| `directoryFactory` | `DirectoryFactory` | `initDirectoryFactory()` 或从 state 复用 | 仅在 `coreStateClosed` 时关闭 |
| `solrCoreState` | `SolrCoreState` | `new DefaultSolrCoreState(...)` | `decrefSolrCoreState(...)` |
| `coreMetricManager` | `SolrCoreMetricManager` | `initCoreMetricManager(...)` | `coreMetricManager.close()` |
| `refCount` | `AtomicInteger` | 初值 1 | `close()` 减到 0 触发 `doClose()` |

这张表说明了一个要点：不是所有字段在卸载时都被无条件释放。`directoryFactory` 与旧索引目录的清理都挂在 `coreStateClosed` 这个布尔上——只有当这个 core 是最后一个持有 `SolrCoreState` 的使用者时，才由它负责关掉底层目录。多个 core 通过 reload 共享 state 时，先卸载的那个不能把别人还在用的目录关掉。

### `SolrIndexReaderFactory` 的可插拔性

`initIndexReaderFactory()` 会先看 `solrConfig` 里有没有配置 `IndexReaderFactory` 插件：有就用 `resourceLoader.newInstance` 造一个自定义实现并 `init(info.initArgs)`，没有就用默认的 `StandardIndexReaderFactory`。`StandardIndexReaderFactory.newReader` 是真正打开 Lucene `IndexReader` 的地方，它被 `getSearcher` 路径上的 `indexReaderFactory.newReader(writer.get(), this)` 调用。这一层让「怎么把索引变成可查询的 reader」成为可替换策略，而 core 生命周期逻辑不依赖具体 reader 实现。

自定义 reader 工厂的价值在卸载路径上也能看到：`doClose` 里 `decrefSolrCoreState((IndexWriterCloser) updateHandler)` 把 `updateHandler` 作为「怎么关 writer」的策略交给 state，若 `updateHandler` 实现了 `IndexWriterCloser` 接口就走它的自定义关闭逻辑，否则传 null 用默认。这与 reader 工厂是对称的设计——core 自己不写死「怎么开 reader」「怎么关 writer」，而是把这两端做成可注入策略。代价是关闭顺序的正确性依赖于这些策略实现是否守约：一个自定义的 `IndexWriterCloser` 如果在 `searcherExecutor` 还没停时就关掉 writer，后台 warming 的 searcher 就会拿到一个已关闭的 writer。源码用「先停 searcher 执行器、再 closeSearcher、再减 state」的顺序把这类风险挡在外面。

从归属上看，这三层还决定了缓存的边界：`SolrIndexSearcher` 持有的 filterCache、queryResultCache 都挂在 searcher 上，而 searcher 是通过 `RefCounted` 被请求的。core reload 或新 searcher 注册时，旧 searcher 的缓存随对象一起被回收——缓存命中率是「换 searcher」的直接成本。这也解释了为什么 Solr 用 `maxWarmingSearchers` 限制同时预热的 searcher 数量：每次换指针都意味着一批缓存失效，预热太密会让缓存永远热不起来。

<figure class="wiki-viz" data-viz="solr-core-lifecycle-state" data-kind="state-diff" data-title="核心创建、reload 与卸载之间的资源状态差别：谁被新建、谁被减引用、谁被摘牌"></figure>

## 怎么实现的

### 第一段：`CoreContainer.create` 的七道关卡

`create(String coreName, Path instancePath, Map<String, String> parameters, boolean newCollection)` 是创建入口。它做的第一件事是用 `inFlightCreations.add(coreName)` 抢占创建权，抢不到就抛 `ErrorCode.CONFLICT`——这是防止同名 core 并发创建的第一道闸。接着 `assertPathAllowed(instancePath)` 校验路径合法，避免路径穿越；再 `new CoreDescriptor(...)` 构造描述符。

第三道闸是 `getCoreDescriptor(coreName) != null` 检查：名字已经存在就直接抛错，不允许覆盖。第四道是 `assertPathAllowed(Path.of(cd.getDataDir()))`，同样针对路径安全。第五道是云模式下的 `checkIfCoreNodeNameAlreadyExists(cd)`，若 ZK 里已经有同名节点，记下 `preExistingZkEntry`，决定失败回滚时要不要反注册。第六道是 `coresLocator.create(this, cd)`，先把 `core.properties` 落盘——注释说得很清楚：很多 core 处理逻辑预设这个文件已经存在，所以要先写、出错再清。第七道是 `solrCores.waitAddPendingCoreOps(cd.getName())` 登记待处理操作，然后才 `createFromDescriptor(cd, true, newCollection)` 真正造 core，成功后 `coresLocator.persist` 固化属性，最后在 `finally` 里 `removeFromPendingOps` 撤销待处理标记。

任何一步抛异常，catch 块都会 `coresLocator.delete(this, cd)` 清掉描述符；如果云模式下这个 ZK 条目是本轮新建的，还要 `getZkController().unregister(coreName, cd)` 反注册。也就是说，创建是一个带完整回滚的复合动作：内存登记表、磁盘属性文件、ZK 节点三处状态必须一起成功，否则一起撤销。

### 第二段：`createFromDescriptor` 与构造函数的装配顺序

`createFromDescriptor` 最终会 new 出一个 `SolrCore`。它先检查 `isShutDown`，再 `validateCoreName`，云模式下 `zkSys.getZkController().preRegister(dcore, publishState)` 预注册；然后 `coreConfigService.loadConfigSet(dcore)` 装载配置，`new SolrCore(this, dcore, coreConfig)` 构造 core；非云模式下若 `updateLog` 存在还会 `recoverFromLog()`；最后 `registerCore(dcore, core, publishState, newCollection)` 把 core 登记进容器并发布集群状态。构造失败被包装成 `CoreLoadFailure` 放进 `coreInitFailures`，这正是 `getCore` 第二阶段查到失败时要抛出的那个对象。

构造函数 `protected SolrCore(CoreContainer, CoreDescriptor, ConfigSet, String dataDir, UpdateHandler, IndexDeletionPolicyWrapper, SolrCore prev, boolean reload)` 里，`reload` 与 `prev` 两个参数决定了这是全新构造还是 reload 克隆。构造一开头 `ObjectReleaseTracker.track(searcherExecutor)` 登记异步执行器，然后建 `CountDownLatch(1)` 作为闸门——注意它的用途：构造函数会往单线程的 `searcherExecutor` 里先提交一个「等 latch」的任务，让 firstSearcher 事件在所有组件 `inform` 完成之前不触发。

随后按顺序装配：`coreContainer`、`circuitBreakerRegistry`、`configSet`、`coreDescriptor`、`name`、`coreProvider`、`solrConfig`、`resourceLoader`，并把 resourceLoader 反向指回 core；`IndexSchema schema = configSet.getIndexSchema()` 取 schema，`setLatestSchema(schema)` 挂上，`initCoreAttributes()` 初始化属性。接着根据 `updateHandler` 是否传入分两条路：全新 core 走 `initDirectoryFactory()` + `initRecoveryStrategyBuilder()` + `new DefaultSolrCoreState(...)`，reload 克隆则复用传入 handler 的 state 与目录工厂并把 `isReloaded` 置 true。再往下是数据目录、`checkVersionFieldExistsInSchema`、指标、断路器、`initListeners()`、快照管理器、删除策略、codec、`initIndex(reload)`、`initWriters()`、各种插件与请求处理器。

序列化的收尾尤其讲究：`initSearcher(prev)` 之前有 `updateHandler` 就绪，之后才 `restManager`、`resourceLoader.inform(...)`、`updateHandler.informEventListeners(this)`、`infoRegistry.put("core", this)`，最后 `finally` 里 `latch.countDown()` 放行 firstSearcher 事件。这段顺序保证了任何被 `inform` 的组件在被调用时都能安全地从 core 拿到 searcher。构造函数 catch 到 `Throwable` 时会先 `latch.countDown()` 再 `close()`，避免自己把自己卡死——这是构造失败路径上最容易漏掉的一步。

### 第三段：`initSearcher` 与 reader 工厂的接合

`initSearcher(prev)` 从 `RefCounted<IndexWriter>` 开始：它 `getSolrCoreState().getIndexWriter(...)` 拿到 writer 引用，然后通过 `indexReaderFactory.newReader(iw, core)`（源码里对应 `newReaderCreator` 的 lambda）打开 reader，再 `getSearcher(false, false, null, true)` 把它注册成当前 searcher。如果这是 reload 克隆，`prev` 参数会让新 core 使用旧 searcher 做 autowarm 的热身来源。这一层把「索引如何变成 reader」委托给 `IndexReaderFactory`，把「reader 如何变成可引用计数的 searcher」留给 `getSearcher`，职责切得很干净。

`SolrIndexSearcher` 是真正持有 `IndexReader` 的对象，`getIndexReader()` 把它暴露给查询路径。查询请求通过 `getSearcher()` 拿到的是 `RefCounted<SolrIndexSearcher>`，用完 `decref()` 归还；`withSearcher(lambda)` 这个 helper 就是「拿引用 → 用 lambda 读 searcher → 归还」的封装，源码注释还特意警告不要直接把 `IndexReader` 逃逸出 lambda，因为那样引用计数的边界会被破坏。

### 第四段：`getCore` 的两阶段查找

`CoreContainer.getCore(String name, UUID id)` 是「按名字拿 core」的入口。它刻意分成两个阶段，注释写明「Do this in two phases since we don't want to lock access to the cores over a load」：第一阶段 `solrCores.getCoreFromAnyList(name, true, id)` 不加锁地查所有列表，命中就直接返回，并且因为 `incRefCount=true` 已经帮你加了引用；这一步让绝大多数「已加载 core」的请求走快路。

第二阶段只在没命中时走：先查 `getCoreDescriptor(name)`，若描述符也没有、或当前在云模式下，就返回 null；若描述符在但之前初始化失败，`getCoreInitFailures().get(name)` 会命中并抛 `SolrCoreInitializationException`，把上次的失败原因暴露给调用方。若一切正常，`solrCores.waitAddPendingCoreOps(name)` 登记待处理操作，等别人正在进行的同-name 操作完成；醒来后再检查 `isShutDown`，避免容器正在关闭时还去加载；然后 `createFromDescriptor(desc, true, false)` 真正加载，`core.open()` 加引用，`finally` 里 `removeFromPendingOps(name)`。注意注释强调「把 `waitAddPendingCoreOps` 挪到 `createFromDescriptor` 里会引入竞态」——因为「检查未加载」和「登记待加载」之间不能让出锁，否则两个线程会同时决定加载。

### 第五段：`unload` 的摘牌与资源释放

`unload(name, deleteIndexDir, deleteDataDir, deleteInstanceDir)` 先 `waitAddPendingCoreOps(name)` 再 `unloadWithoutCoreOp(...)`。`unloadWithoutCoreOp` 分两条路径：若 `coreInitFailures.remove(name)` 命中，说明这个 core 上次加载失败过，直接 `SolrCore.deleteUnloadedCore(loadFailure.cd, ...)` 按描述符清目录、删 descriptor 与 `core.properties`，然后 return——失败的 core 根本没造出可用对象，无需走引用计数。

正常路径上，`cd == null` 时抛 `ErrorCode.BAD_REQUEST`；否则 `solrCores.remove(name)` 从登记表摘掉 core，`removeCoreDescriptor(cd)` 与 `coresLocator.delete(this, cd)` 清掉描述符与属性文件，`metricManager.removeRegistry(...)` 删掉这个 core 专属的指标注册表。云模式下还要 `cancelRecovery()` 取消恢复，以及若副本类型需要 `replicateFromLeader` 就 `stopReplicationFromLeader(name)`。最后 `core.unloadOnClose(...)` 让 core 记住卸载时要不要删数据，再 `core.closeAndWait()` 减引用并等待彻底关闭。

这里的关键次序是「先摘牌、后释放」：一旦 `remove(name)` 完成，新的 `getCore(name)` 就再也拿不到这个 core，会重新加载或返回 null；而持有旧引用的请求走的是引用计数路径，不受摘牌影响。这就是为什么卸载不会让在途请求读到半成品。

### 第六段：`close()` 与 `doClose()` 的释放链

`close()` 先把 `refCount` 减一。`count < 0` 记错误并断言；`count == 0` 才调 `doClose()`；否则什么都不做。`doClose()` 是一条长达百余行的释放链，每一段都包在 `try/catch(Throwable)` 里，把单个组件的关闭失败隔离掉，避免一个插件的异常阻断后续资源释放。

顺序上：先 `ExecutorUtil.shutdownAndAwaitTermination(coreAsyncTaskExecutor)` 停异步任务；再关熔断器注册表（注释说它可能有后台线程，且要在指标之前，因为某些熔断器用指标）；再 `coreMetricManager.close()` 停指标；再遍历 `closeHooks.preClose(this)`；然后依次关 `reqHandlers`、`responseWriters`、`searchComponents`、`qParserPlugins`、`valueSourceParsers`、`transformerFactories`；接着 `updateHandler.close()`；随后 `decrefSolrCoreState(...)` 减索引写入器状态，返回 `coreStateClosed`；再 `searcherExecutor` 关停后 `closeSearcher()`——注释解释此时不该再有后台 warming 的 searcher，若 searcher 在 warming 前已注册，异常路径会兜底关闭它。

最后一段都受 `coreStateClosed` 约束：`cleanupOldIndexDirectories(false)`、快照目录 `directoryFactory.release(...)`、`directoryFactory.close()`；然后 `infoRegistry.clear()`、`closeHooks.postClose(this)`，并 `ObjectReleaseTracker.release(this)` 核销登记。`getOpenCount()`/`isClosed()` 让外部能观察计数状态，`isReady()` 还要求 `newSearcherReady`，所以「对象还没关」不等于「已经能服务查询」。

### 第七段：reload 是「造新 core 换指针」

`reload(ConfigSet coreConfig)` 先在 `getUpdateHandler().getSolrCoreState().getReloadLock()` 上同步，保证同一时刻只有一个 reload。`solrCoreState.increfSolrCoreState()` 增加 state 引用，因为 reload 期间新旧 core 会共享它。接着判断 `cloneCoreState = getNewIndexDir().equals(getIndexDir())`——目录没变才克隆 state，目录变了就必须让新 core 建自己的 state。然后 `cloneForReloadCore(cd, coreConfig, cloneCoreState)` 造新 core，`newIndexWriter(core, false)` 让它读上新配置，`core.getSearcher(true, false, null, true)` 强制开新 searcher。整个过程中 `success` 标志保证任何失败都会把新 core `closeQuietly` 掉。

`cloneForReloadCore` 的实现就是把 `dataDir`、`updateHandler`、`solrDelPolicy`、以及 `cloneCoreState ? this : null` 传给构造函数，并把 `reload=true`。这就是前面构造函数里 `prev` 与 `isReloaded` 的来源。reload 完成后，调用方（往往是 `CoreContainer` 的 reload 路径）把登记表里的 core 指针换成新的，再关旧 core。整条路径没有就地改配置——它造一个新 core、预热好、换指针、释放旧的，和 Quickwit 的 split「写新换引用」是同一种工程哲学。

### 第八段：构造失败路径为什么先放行 latch 再 close

构造函数 catch 到 `Throwable` 时的处理有一条容易被忽略的次序：先 `latch.countDown()`，再判断是不是 `OutOfMemoryError`（是就直接抛，不做任何清理），否则才 `close()`，最后 `throw new SolrException(ErrorCode.SERVER_ERROR, ...)`。为什么必须先把 latch 放掉？因为构造函数在 `searcherExecutor` 里提交的那个「等 latch」任务会一直占着唯一的线程；如果失败路径不先放行，紧接着的 `close()` 里 `ExecutorUtil.shutdownAndAwaitTermination(searcherExecutor)` 会永远等不到那个任务结束，构造失败就变成死锁。这个细节说明「关闭顺序」不只是 doClose 内部的事，它从构造阶段就已开始布局——`finally` 里的 `latch.countDown()` 同样是为了保证成功路径上 firstSearcher 事件最终能触发。

这里还藏着一个资源登记机制：`ObjectReleaseTracker.track(searcherExecutor)` 在构造开头登记，`ObjectReleaseTracker.release(searcherExecutor)` 在 doClose 里核销，`ObjectReleaseTracker.release(this)` 在最后核销 core 自己。这些登记只在断言开启时生效，作用是测试里发现「某条错误路径忘了关闭资源」——对于一条有十几处 try/catch、失败分支繁多的构造/卸载链，这是比人工 review 更可靠的兜底。

### 第九段：registerCore 把 core 真正发布出去

`createFromDescriptor` 的最后一步 `registerCore(dcore, core, publishState, newCollection)` 才把构造好的 core 真正发布到两个地方：容器的 `SolrCores` 登记表（通过 `putCore`），以及云模式下的集群状态（通过 ZooKeeper）。这一步之前，core 虽然已经 new 出来、searcher 也已经就绪，但对按名字查找的请求仍然不可见。`publishState` 参数决定要不要把「这个节点上有了这个 core」写进集群状态，`newCollection` 参数则是新建 collection 场景的特殊标记。

把「构造」与「发布」分成两步，和卸载时的「摘牌」与「释放」分成两步是对称的：注册让可见性在一个明确的时刻发生，撤销让不可见性在另一个明确的时刻发生，而资源的构造与释放则可以在这两个时刻之外异步完成。这种「可见性切换点」与「资源生命周期」分离的设计，让请求在任何时刻看到的要么是完整可用的 core，要么什么都看不到，不会出现半初始化的对象。

### 第十段：失败缓存如何把错误传给后续请求

`createFromDescriptor` 的 catch 块会把异常包成 `CoreLoadFailure(dcore, e)` 放进 `coreInitFailures`，这是 `getCore` 第二阶段判断的依据。设计意图是：一个 core 如果第一次加载失败了，后续所有按名字请求它的调用都应该立刻看到同一个失败原因，而不是每次都重新走一遍漫长的加载流程、又在同一步崩溃。`getCore` 里 `if (loadFailure != null) throw new SolrCoreInitializationException(name, loadFailure.exception)` 就是把第一次的根因原封不动抛给后来者。

而 `unloadWithoutCoreOp` 的第一段专门处理这种失败记录：若 `coreInitFailures.remove(name)` 命中，说明这个 core 从没成功加载过、没有可用的 `SolrCore` 对象，于是直接 `SolrCore.deleteUnloadedCore(loadFailure.cd, ...)` 按描述符清目录、删 descriptor 与属性文件，然后 return——它不会去走引用计数或 `closeAndWait`，因为根本没有对象可关。这条分支把「加载失败的 ghost core」与「正常运行的 core」在卸载时彻底分开，避免对一个从未存在的对象执行释放动作，也让失败记录只保留到用户显式卸载为止。

<figure class="wiki-viz" data-viz="solr-core-lifecycle-flow" data-kind="flow-chart" data-title="CoreContainer.getCore 按名查找与 unload 卸载的两条分支流程"></figure>

## 一次操作里数据怎么变

看一次「按名字取 core → 查询 → 卸载」的完整链路，只盯住五个量：登记表里有没有这个 core、`refCount`、searcher 是否就绪、`CoreDescriptor` 是否存在、磁盘 `core.properties` 是否存在。

| 步 | 动作 | 登记表 | `refCount` | searcher | descriptor/properties |
|---|---|---|---|---|---|
| 0 | 节点启动，core 未加载 | 无 | — | — | descriptor 在，properties 在 |
| 1 | `getCore("x")` 未命中，触发加载 | 待处理 → 有 | 1（容器）+1（请求） | `initSearcher` 后就绪 | 不变 |
| 2 | 请求用完 `decref` | 有 | 回到 1 | 就绪 | 不变 |
| 3 | 第二个请求 `getCore("x")` | 有 | 2 | 就绪 | 不变 |
| 4 | `unload("x")` | remove 掉 | 2 → 1 | 仍可用 | descriptor/properties 已删 |
| 5 | 第二个请求归还引用 | 无 | 1 → 0 → `doClose()` | `closeSearcher()` | 已删 |

### 第 1 步：两阶段查找如何避免重复加载

第一个请求在 `getCoreFromAnyList` 里没命中，拿到 descriptor 后 `waitAddPendingCoreOps("x")` 登记；若此刻第二个请求也进来，它在第一阶段同样没命中，但走到 `waitAddPendingCoreOps` 时会等第一个请求完成。第一个请求加载完并 `removeFromPendingOps` 后，第二个被唤醒，再走一次查找就命中了——它不会自己去 `createFromDescriptor`。这就是「重复注册不会建出两份索引」的真正原因：不是靠一把覆盖全程的大锁，而是靠 pending-ops 集合把并发的同名加载串行化。

### 第 4 步：摘牌与在途请求互不干扰

卸载先 `remove(name)` 把 core 从登记表摘掉，此时新的 `getCore("x")` 再也拿不到它。但第二个请求手里仍持有 `refCount=2` 的那份引用，它的查询走的是自己持有的 `RefCounted<SolrIndexSearcher>`，与登记表无关。`core.closeAndWait()` 只是把 core 的 refCount 从 2 减到 1，不会触发 `doClose()`。所以卸载不会打断在途查询。

### 第 5 步：最后一个引用归还才真正释放

第二个请求归还后，refCount 从 1 减到 0，`doClose()` 才跑那条释放链：关 searcher、关 updateHandler、减 state、关目录工厂。这也解释了为什么卸载后旧引用会失效——旧引用指向的 `SolrCore` 对象还在，但它持有的 searcher 与目录工厂已经被关掉了，再用就会抛异常。

对照加载路径还能看到一条对称的规律：加载是「先登记 pending-ops → 造 core → 放进登记表 → open 加引用 → 撤销 pending-ops」，卸载是「先登记 pending-ops → 从登记表摘牌 → 删 descriptor → unloadOnClose → closeAndWait 减引用 → 撤销 pending-ops」。两条路径都把 pending-ops 当作互斥栅栏包在最外层，都把「登记表状态变更」放在加/减引用之前。加载时先入表再加引用，保证别人在你加引用之前也能通过查找拿到它；卸载时先摘牌再减引用，保证别人在你减引用之前拿不到它。这一先一后正好构成「可见性」与「生命周期」的一致边界。

## 关键取舍

### 取舍一：容器只管生命周期，不管索引

把 core 的创建/查找/卸载放进容器、把索引与读写器放进 core，换来的是清晰的多租户边界：容器可以安全地枚举、加载、卸载 core，而不必理解索引内部；core 可以独立 reload 而不影响其他 core。代价是每个 core 都要重复装配一整套资源（目录工厂、searcher、插件），内存开销随 core 数量线性增长。

### 取舍二：引用计数而不是强制关闭

`refCount` 让卸载变成「摘牌 + 延迟释放」。好处是在途请求不会被抽掉资源、卸载调用不必阻塞等待所有请求完成；坏处是 core 对象的实际释放时点不确定，出现泄漏时（某个请求忘了 `decref`）资源会一直不被回收，`isClosed()` 永远是 false。Solr 用 `ObjectReleaseTracker` 与断言来兜底这类泄漏。

### 取舍三：先摘牌后释放，而不是先释放后摘牌

如果反过来，先关资源再摘牌，摘牌前的这段窗口里新请求仍能从登记表拿到 core，却拿到一个资源已关闭的对象——必然报错。先摘牌保证「新请求看不到它」，再释放保证「旧引用能跑完」。这是一条在所有热替换系统里都成立的次序纪律。

### 取舍四：创建/重载都造新对象，而不是就地改

`create` 失败会三处回滚，`reload` 造新 core 换指针。用「造新 + 换引用 + 释放旧」替代就地修改，换来的是失败可回滚、读路径无锁；代价是每次 reload 都要重建一整套组件并预热 searcher，成本不低。`maxWarmingSearchers` 与 `useColdSearcher` 这组配置就是在给这个代价设上限。

## 边界与常见误解

**误解一：以为 `CoreContainer` 持有索引。** 它只持有登记表与集群级组件；`SolrConfig`、`IndexSchema`、`SolrIndexSearcher`、`UpdateHandler`、目录工厂全是 `SolrCore` 的字段。容器的职责是生命周期编排，不是数据访问。

**误解二：以为 `unload` 会立刻关闭 core。** 它只把 refCount 减一；只有当计数到 0 才 `doClose()`。若还有在途请求持有引用，资源会保留到最后一个引用归还。

**误解三：以为卸载后旧引用还能继续查询。** 旧引用指向的对象还在，但它依赖的 searcher、目录工厂、updateHandler 都已关闭，继续用会抛异常。`isClosed()` 反映的就是这个状态。

**误解四：以为 `reload` 是就地改配置。** 它用 `cloneForReloadCore` 造一个新 core，`newIndexWriter` 让 writer 读新配置，强制开新 searcher，然后换指针释放旧 core。旧 core 的配置对象从头到尾没被改过。

**误解五：以为 `getCore` 直接用一把锁保护整个加载。** 它刻意分两阶段：无锁快路命中就直接返回，未命中才用 `waitAddPendingCoreOps` 串行化加载。注释明确说把等待挪进 `createFromDescriptor` 会引入竞态。

**误解六：以为目录工厂在每次卸载时都关。** 它只在 `coreStateClosed` 为真时关闭——即这个 core 是 `SolrCoreState` 的最后一个使用者。reload 共享 state 时，先卸载的 core 不能关掉别人还在用的目录。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `create` | 创建 core 的七道关卡与三处回滚 |
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `getCore` | 两阶段查找：无锁命中与 pending-ops 加载 |
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `unload` / `unloadWithoutCoreOp` | 摘牌、删描述符、取消恢复、减引用 |
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `inFlightCreations` | 防同名 core 并发创建的集合 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `SolrCore` 构造函数 | 从 ConfigSet 装配出可查询索引 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `initSearcher` | 用 IndexReaderFactory 打开 reader 并注册 searcher |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `refCount` / `close` / `doClose` | 引用计数与有序资源释放 |
| `solr/core/src/java/org/apache/solr/core/SolrCore.java` | `reload` / `cloneForReloadCore` | 造新 core 换指针的重载路径 |
| `solr/core/src/java/org/apache/solr/core/SolrCores.java` | `putCore` / `remove` / `getCoreFromAnyList` | core 登记表与按名查找 |
| `solr/core/src/java/org/apache/solr/core/ConfigSet.java` | `getSolrConfig` / `getIndexSchema` | 装配 core 所需的配置与 schema |
| `solr/core/src/java/org/apache/solr/core/StandardIndexReaderFactory.java` | `newReader` | 默认打开 Lucene IndexReader 的实现 |
| `solr/core/src/java/org/apache/solr/search/SolrIndexSearcher.java` | `getIndexReader` | searcher 暴露底层 reader 的入口 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`CoreContainer`、`SolrCore`、`SolrCores` 等全部符号的出处。
- [Solr Core Admin API 文档](https://solr.apache.org/guide/solr/latest/configuration-guide/core-admin-api.html)：CREATE、UNLOAD、RELOAD 等 core 生命周期操作的用户侧语义。
- [Apache Lucene IndexReader 文档](https://lucene.apache.org/core/current/core/org/apache/lucene/index/IndexReader.html)：`SolrIndexSearcher` 底层 reader 的契约。

## 与主核 / AI 的关系

主核把「对象的生命周期」与「对象持有的数据」也分成不同层次，Solr 的容器/core 分层给出了一个可对照的样本。五条工程启示：

1. **生命周期管理与数据持有要分开。** 容器负责登记、查找、卸载，core 负责持有索引与读写器。给 agent 设计多租户系统时，先问「谁是所有者、谁是管理者」，别把两者塞进同一个对象。
2. **热替换要「先摘牌后释放」。** 卸载先让新请求看不到对象，再释放旧引用持有的资源。次序反了就会让新请求拿到资源已关闭的对象。
3. **引用计数让卸载变成延迟动作。** 只要还有在途使用者，资源就不能释放。代价是释放时点不确定，必须配登记与断言来发现泄漏。
4. **广泛读取的对象的变更走「造新换指针」。** reload 不就地改配置，而是造新 core、预热、换指针、释放旧对象。这类模式让读路径无锁，但要求失败路径完整回滚。
5. **关闭顺序是契约，不是细节。** `doClose` 里「先关熔断器再关指标」「先关 searcher 执行器再 closeSearcher」都写在注释里。给 agent 生成资源释放代码时，要显式编码这种依赖顺序，而不是逐个 `close()` 了事。
