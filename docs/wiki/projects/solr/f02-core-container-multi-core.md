---
project: solr
feature: core-container-multi-core
title: CoreContainer 的多核管理
page_type: feature
schema_version: 2
refs:
  - path: solr/core/src/java/org/apache/solr/core/CoreContainer.java
    symbols: [CoreContainer, getCore, create, createFromDescriptor, inFlightCreations, unloadWithoutCoreOp]
  - path: solr/core/src/java/org/apache/solr/core/SolrCores.java
    symbols: [SolrCores, putCore, getCoreFromAnyList, isLoaded, remove, waitAddPendingCoreOps]
  - path: solr/core/src/java/org/apache/solr/core/ZkContainer.java
    symbols: [ZkContainer, getZkController, registerInZk]
  - path: solr/core/src/java/org/apache/solr/core/CoreDescriptor.java
    symbols: [CoreDescriptor, getName, getCloudDescriptor]
  - path: solr/core/src/java/org/apache/solr/core/SolrCore.java
    symbols: [SolrCore, open, close]
---

# CoreContainer 的多核管理

## 先讲个场景

你刚装好一个 Solr 节点，管理员通过 Core Admin API 连续创建了三个核心：一个装商品索引、一个装订单索引、一个装日志索引。三个核心各有自己的 schema、索引目录和配置文件，但它们跑在同一个 JVM、同一个进程里。你打开监控，发现这三个核心共享同一个 ZooKeeper 连接、同一套请求处理线程池和同一个 overseer 客户端——而不是各自建一份。

更值得注意的是按名字取核心这件事。当你请求 `/solr/products/select` 时，Solr 要把 `products` 这个名字解析成一个 `SolrCore` 对象。如果它已经加载在内存里，就直接返回并增加引用计数；如果还没加载，就触一次懒加载，从磁盘上的 core descriptor 把它装载起来。同一时刻如果多个线程都在取同一个未加载的核心，`waitAddPendingCoreOps` 会让它们排队，避免建出两份索引对象。重复注册同名核心会被 `inFlightCreations` 挡住——这是 SOLR-14969 修复的竞态。

这一页讲的就是这层"节点级容器"：它如何持有多个核心、如何按名字查找并共享集群级单例、以及加载与复用是怎样防止重复建索引的。

## 一句话职责

`CoreContainer` 是一个节点内的核心注册表：它持有一个 `SolrCores` 管理已加载核心的引用计数表和一个 `ZkContainer` 管理集群级单例，`getCore(name)` 先查已加载核心直接返回、未加载才从 `CoreDescriptor` 触发懒加载，并通过 `inFlightCreations` 与 `waitAddPendingCoreOps` 防止同名核心被并发创建出两份。

## 机制是什么

### 容器持有核心，核心持有索引

Solr 的一个节点由 `CoreContainer` 代表，它是所有核心的父容器。每个 `SolrCore` 是一个独立的索引实例：有自己的 `IndexSchema`、`SolrConfig`、索引目录和 searcher。容器本身不存文档，它只负责核心的生命周期——创建、按名查找、加载、卸载、重载。这套分层让一个节点能同时托管多个业务索引，而它们之间互不干扰。

容器与核心的关系还体现在资源归属上。集群级的组件——ZooKeeper 连接、`SolrClientCache`、 overseer 客户端、共享的线程池——都挂在容器上，而不是挂在单个核心上。`CoreContainer` 持有 `zkSys`（一个 `ZkContainer`），通过 `getZkController()` 暴露给所有核心。这就是为什么多个核心能共享同一个 overseer 连接：连接是容器级的单例，核心只是使用者。

### 已加载与未加载核心的两张表

`SolrCores` 内部维护两类信息：已加载核心的 map（`cores`）和核心描述符集合（`residentDescriptors`）。一个核心可以"未加载但仍有描述符"—— descriptor 记录了核心的名字、实例目录和云描述，但核心对象还没被装载进内存。`isLoaded(name)` 查的是 `cores.containsKey(name)`，只反映已加载状态；`getCoreDescriptor(name)` 查的是描述符，不需要加载。

这种区分支撑了懒加载：启动时容器可以从磁盘或 ZooKeeper 读出所有核心描述符，但只在实际请求到达时才把核心对象装载进内存。`getCore(name)` 的方法注释明确写着"Do this in two phases since we don't want to lock access to the cores over a load"——它先无锁地查一次，只有未命中时才进入慢路径。

### 按名查找的快路径与慢路径

`getCore(name, id)` 的两阶段查找是关键。第一阶段调 `solrCores.getCoreFromAnyList(name, true, id)`，它在 `modifyLock` 同步块里查 `cores`，命中且 `incRefCount=true` 就调 `core.open()` 增加引用计数后返回。引用计数的存在是因为卸载一个正在被请求使用的核心是危险的——`open()` 让核心在使用期间不会被关闭。

慢路径仅在未命中时触发。它先查 `CoreLoadFailure`——如果这个核心之前初始化失败过，直接抛 `SolrCoreInitializationException` 给客户端一个明确的 500，而不是反复尝试。然后检查 descriptor：若 `desc == null`（没这个核心）或运行在 ZooKeeper 模式（`zkSys.getZkController() != null`，此时核心由集群状态管理），返回 null。否则调 `waitAddPendingCoreOps(name)` 登记一个待处理操作，再 `createFromDescriptor(desc, true, false)` 真正加载，最后 `core.open()` 并移除 pending 标记。

### inFlightCreations 挡住重复创建

`create(name, parameters)` 用 `inFlightCreations`（一个 `ConcurrentHashMap.newKeySet()`，注释指向 SOLR-14969）防重。它调 `inFlightCreations.add(coreName)`，如果返回 false 说明同名核心正在创建，拒绝重复。创建路径里还会检查 `getCoreDescriptor(coreName) != null`——描述符存在就不该再创建。这两道检查分别覆盖"正在创建"和"已经存在"两种重复情形。

创建成功后走 `coresLocator.create(this, cd)` 持久化描述符，再 `createFromDescriptor(cd, true, newCollection)` 装载核心。如果装载失败，代码会清理已创建的描述符和目录——这就是方法注释里"create it first and clean it up if there's an error"的含义。整个流程的 finally 里 `inFlightCreations.remove(coreName)` 释放标记。

<figure class="wiki-viz" data-viz="solr-core-container-ownership" data-kind="graph-relate" data-title="CoreContainer 持有 SolrCores 与 ZkContainer，核心共享容器级组件"></figure>

## 数据结构长什么样

### CoreContainer 的关键字段

| 字段 | 类型 | 作用 |
|---|---|---|
| `solrCores` | `SolrCores` | 已加载核心的引用计数表与描述符集合 |
| `zkSys` | `ZkContainer` | ZooKeeper 连接、 overseer 等集群单例 |
| `cfg` | `SolrXmlConfig` | 节点级配置（核心根目录、线程池等） |
| `inFlightCreations` | `Set<String>` | 正在创建中的核心名，防重复创建 |
| `coreConfigService` | `ConfigSetService` | 按核心加载配置集 |

`zkSys` 是容器级的，所有核心通过 `getZkController()` 拿到同一个 `ZkController`。`SolrClientCache` 也是容器级——`getSolrClientCache()` 在云模式下返回 `zkSys.getZkController().getSolrClientCache()`。这些单例的存在让多个核心不必各自维护一套集群连接。

### SolrCores 的内部表

`SolrCores` 用 `modifyLock` 保护两张表：`cores`（`Map<String, SolrCore>`，已加载核心）和 `residentDescriptors`（核心描述符集合）。`pendingCoreOps` 记录正在进行加载/卸载/重载操作的核心名——`waitAddPendingCoreOps(name)` 在一个 `while(true)` 循环里等待，直到该核心没有待处理操作。`currentlyLoadingCores` 单独标记正在加载的核心，加载期间会阻塞 `getCore`。

`putCore(cd, core)` 把核心放进 `cores` 并注册描述符；`remove(name)` 在锁内从 `cores` 移除并返回核心；`getCoreFromAnyList(name, incRefCount, coreId)` 是取核心的入口，可选地校验 `coreId`——如果传入的 id 与核心的 `uniqueId` 不符就返回 null，这用于 reload 场景下区分新旧核心实例。

### CoreDescriptor 携带的核心身份

`CoreDescriptor` 记录核心的名字（`getName()`）、实例目录、以及云模式下的 `CloudDescriptor`（含 collection 名、shard 名、coreNodeName）。`getCore(name, id)` 的慢路径在 ZooKeeper 模式下会调 `throwErrorIfReplicaReplaced(desc)`——如果当前副本已被集群替换，就拒绝加载旧描述符。这说明描述符不只是配置，还承载着副本身份。

### 三张表的分工

理解容器的关键是把三张表分开：`cores` 是"已经装载进内存的核心对象"，`residentDescriptors` 是"注册过但未必装载的核心身份"，`inFlightCreations` 是"正在创建过程中、还没有描述符的临时占位"。一张表对应一种生命周期阶段：第二张表里有、第一张表里没有，就是懒加载的候选；第三张表里有、第二张表里还没有，就是并发创建的窗口。容器的所有防重逻辑，本质上就是保证一张核心身份在任意时刻只落在这三张表的一个阶段里，不会同时出现在两个地方被两条路径处理。

`CoreContainer` 还持有 `coreInitFailures`——一张名字到 `CoreLoadFailure` 的映射。它不属于上面三张生命周期表，而是失败记录：某核心加载失败后，异常被缓存下来，`getCore` 慢路径查到它就直接抛给客户端。这避免了坏核心被反复尝试加载——每次请求都失败一次、每次都重新读配置、每次都抛异常，是很难排查的性能黑洞。

<figure class="wiki-viz" data-viz="solr-core-lookup-flow" data-kind="flow-chart" data-title="getCore 按名查找：已加载直接返回，未加载才触发懒加载"></figure>

## 怎么实现的

### 第一步：容器启动时登记描述符

`CoreContainer.createAndLoad(solrHome, configFile)` 构造容器并从 `solr.xml` 读取配置。云模式下 `zkSys.initZooKeeper` 建立集群连接。启动时 `coresLocator` 提供核心描述符列表，容器把它们登记进 `SolrCores` 的 `residentDescriptors`——此刻只有描述符，核心对象还没装载。

### 第二步：请求按核心名路由到 getCore

一个 `/solr/<core>/...` 请求最终会调 `container.getCore(coreName)` 拿到核心对象。这是所有核心操作的入口——查询、更新、管理都从这里开始。容器对名字做解析，把字符串映射到 `SolrCore` 实例。

### 第三步：快路径命中直接返回

`getCoreFromAnyList(name, true, id)` 在 `modifyLock` 内查 `cores`。命中时如果 `incRefCount=true`，调 `core.open()` 增加引用计数——这是一个"借用"语义，调用方用完要 `close()`。已加载核心的查找因此是一次 map 命中，代价极小，不需要碰磁盘或 ZooKeeper。

### 第四步：慢路径检查失败记录

未命中时先查 `getCoreInitFailures().get(name)`。如果之前这个核心初始化抛过异常，直接抛 `SolrCoreInitializationException(name, exception)`。这让坏配置在第一次访问时就给出明确错误，而不是每次请求都重新尝试加载并失败。

### 第五步： descriptors 与云模式判定

接着取 `desc = solrCores.getCoreDescriptor(name)`。若 `desc == null` 返回 null——这个名字根本没登记。若 `zkSys.getZkController() != null`（云模式），也返回 null——云模式下核心由集群状态驱动加载，不走这条懒加载路径。只有独立模式且有描述符时才继续。

### 第六步：pending 操作串行化

`waitAddPendingCoreOps(name)` 登记 pending 标记并等待该核心的其他操作完成。`getCore` 的方法注释特别指出：把 `waitAddPendingCoreOps` 移到 `createFromDescriptor` 里会引入竞态——因为其他代码路径依赖"核心在 pending 列表中"这一事实来决定是否调用创建。这里的位置是经过权衡的。最后在 `finally` 里 `removeFromPendingOps(name)` 释放。

### 第七步：createFromDescriptor 真正装载

`createFromDescriptor(desc, true, false)` 读 `ConfigSet`、构造 `SolrCore`、打开索引目录、初始化 searcher。创建过程中若 ZooKeeper 可用，会调 `preRegister(dcore, publishState)`。装载完成后 `core.open()` 增加引用计数返回。同一核心的并发请求因为 pending 机制不会各自装载一份。

### 第八步：卸载与引用计数

`unload(name)` 最终调 `unloadWithoutCoreOp`，它取描述符、`stopReplicationFromLeader`、`unregister`、从 `SolrCores` 移除核心并 `core.unloadOnClose(...)`。引用计数保证卸载时若有在途请求持有核心，核心不会提前关闭。`SolrCore.close()` 递减引用计数，归零时才真正释放资源。

<figure class="wiki-viz" data-viz="solr-core-create-dedup" data-kind="step-machine" data-title="创建同名核心的防重步骤：inFlightCreations 与描述符检查"></figure>

## 一次操作里数据怎么变

跟踪一个核心从创建到查询再到卸载，`getCore` 的每一步只改一处状态。

| 步 | 动作 | cores 表 | residentDescriptors | inFlightCreations | 引用计数 |
|---|---|---|---|---|---|
| 0 | 容器启动 | 空 | 含 products | 空 | — |
| 1 | getCore(products) | 加入 products | 含 products | 空 | open +1 |
| 2 | 再次 getCore | 不变 | 不变 | 空 | +1 |
| 3 | close() | 不变 | 不变 | 空 | -1 |
| 4 | unload | 移除 products | 移除 products | 空 | 归零关闭 |

### 第 0 步：只有描述符

容器启动后 `products` 核心有描述符但没有核心对象。`isLoaded("products")` 返回 false，`getCoreDescriptor("products")` 返回非 null。

### 第 1 步：首次 getCore 触发加载

快路径未命中，慢路径经 pending 串行化后 `createFromDescriptor` 装载核心，`putCore` 把它放进 `cores` 表，`core.open()` 让引用计数变成 1。此后 `isLoaded` 返回 true。

### 第 2 步：再次 getCore 走快路径

核心已在 `cores` 表里，`getCoreFromAnyList` 直接命中并 `open()`，引用计数变成 2。没有磁盘或 ZooKeeper 访问。

### 第 3 步：close 递减引用

请求处理完 `close()`，引用计数回到 1。核心仍加载着——只要还有其他请求持有，它就不会被关闭。

### 第 4 步：unload 移除

`unload` 从 `cores` 和描述符集合里都移除 products，核心在所有引用释放后关闭。随后 `getCore("products")` 会返回 null。

### 卸载与加载的对称

把加载路径与卸载路径并排看：加载是"描述符 → pending → createFromDescriptor → open()"，卸载是"unload → unregister → remove → unloadOnClose"。两条路径都由 pending 操作串行化，都涉及容器级组件（ZooKeeper 注册、指标注册表）的挂钩与摘除。这种对称性说明容器的核心职责就是维护核心身份从注册到销毁的完整生命周期，而引用计数贯穿始终——加载时 open、卸载时等引用归零。

### 并发取核心时的表变化

把第 1 步和第 2 步换成并发场景更说明问题。假设线程 A、B 同时 `getCore("products")` 且核心未加载：两者快路径都未命中；A 先 `waitAddPendingCoreOps` 拿到占位、进入 `createFromDescriptor`；B 在 pending 等待里被阻塞，直到 A 完成加载并 `removeFromPendingOps`；B 醒来后重新走快路径，这次 `getCoreFromAnyList` 命中 A 装载的核心，直接 open 返回。整个过程只装载了一份核心对象——pending 机制把"并发加载"折叠成了"串行加载 + 后续复用"，这正是懒加载不做无谓重复工作的保证。

## 关键取舍

### 取舍一：懒加载 vs. 启动全加载

把所有核心在启动时装载可以简化 `getCore`，但节点可能有上百个核心、每个都要打开索引目录和初始化 searcher，启动会很慢且占内存。Solr 选择懒加载，代价是 `getCore` 的慢路径复杂（需要 pending 串行化、失败记录、描述符检查），收益是启动快、内存按需分配。

### 取舍二：引用计数 vs. 读写锁

核心的生命周期也可以用读写锁保护，但那样查询期间会持有读锁、卸载要等所有读锁释放，容易饿死写者。引用计数让多个请求并发借用核心，卸载只需等计数归零，粒度更细。代价是每个调用方必须正确配对 `open()`/`close()`。

### 取舍三：容器级共享 vs. 核心级独立

把 ZooKeeper 连接和 overseer 客户端放在容器级共享，省资源且状态一致，代价是核心不能完全独立（共享连接的故障会影响所有核心）。对同一节点上的核心来说这是合理的——它们本来就共享 JVM 和进程。

### 取舍四：inFlightCreations vs. 单纯描述符检查

只靠描述符检查无法覆盖"两个线程同时创建同名核心、都还没写入描述符"的窗口。`inFlightCreations` 用 `ConcurrentHashMap.newKeySet()` 的原子 `add` 把这个窗口关掉——这是 SOLR-14969 的修复核心。

## 边界与常见误解

**误解一：以为 CoreContainer 存文档。** 它只管核心生命周期，文档存在各 `SolrCore` 的索引目录里。容器是注册表，不是数据存储。

**误解二：以为 getCore 每次都从磁盘加载。** 已加载核心走快路径直接返回并增加引用计数，只有未命中才触发 `createFromDescriptor`。

**误解三：以为多个核心各有自己的 ZooKeeper 连接。** 集群组件挂在容器的 `ZkContainer` 上，所有核心共享 `getZkController()` 返回的同一个控制器。

**误解四：以为云模式下 getCore 也会懒加载。** 慢路径里 `zkSys.getZkController() != null` 时直接返回 null——云模式的核心由集群状态驱动加载。

**误解五：以为 isLoaded 反映描述符是否存在。** 它只查 `cores` map。核心可以有描述符却未加载，此时 `isLoaded` 为 false 但 `getCoreDescriptor` 非 null。

**误解六：以为 unload 会立即关闭核心。** 引用计数大于零时，核心要等所有在途请求 `close()` 后才真正释放资源。

**误解七：以为 coreInitFailures 只是日志。** 它是 `getCore` 慢路径的硬闸门——之前加载失败的核心再次被访问时直接抛异常，不重试加载。

**误解八：以为 createFromDescriptor 只构造对象。** 它还负责打开索引目录、初始化 searcher、在云模式下 preRegister 到集群，是加载路径里最重的一步。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `getCore` | 两阶段按名查找与懒加载 |
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `inFlightCreations` | 同名核心创建防重 |
| `solr/core/src/java/org/apache/solr/core/CoreContainer.java` | `unloadWithoutCoreOp` | 卸载核心的实际逻辑 |
| `solr/core/src/java/org/apache/solr/core/SolrCores.java` | `getCoreFromAnyList` | 引用计数安全的取核心 |
| `solr/core/src/java/org/apache/solr/core/SolrCores.java` | `waitAddPendingCoreOps` | 加载操作的串行化 |
| `solr/core/src/java/org/apache/solr/core/ZkContainer.java` | `getZkController` | 容器级集群单例 |

## 参考

- [Apache Solr 官方仓库](https://github.com/apache/solr)：`CoreContainer`、`SolrCores`、`ZkContainer` 等符号的出处。
- [Solr Core Admin API 文档](https://solr.apache.org/guide/solr/latest/configuration-guide/core-admin-api.html)：核心的创建、加载与卸载接口。
- [SolrCloud 架构说明](https://solr.apache.org/guide/solr/latest/getting-started/solrcloud.html)：容器级集群组件与核心的关系。

## 与主核 / AI 的关系

主核用句柄表管理资源，Solr 用引用计数的核心注册表做到同样的事。五条工程启示：

1. **注册表与数据分离。** 容器只管生命周期和查找，文档存在核心里，职责边界清晰。
2. **懒加载要配串行化。** `waitAddPendingCoreOps` 让并发取核心不会建出两份——延迟初始化必须处理竞态。
3. **引用计数优于粗粒度锁。** 多个读者并发借用，卸载等计数归零，粒度更细。
4. **共享单例放容器级。** 集群连接这类资源挂在高一层，所有核心复用。
5. **防重要覆盖两个窗口。** 描述符检查挡"已存在"，inFlightCreations 挡"正在创建"，缺一不可。
