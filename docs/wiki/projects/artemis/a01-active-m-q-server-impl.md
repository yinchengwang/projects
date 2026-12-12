---
project: artemis
feature: active-m-q-server-impl
title: ActiveMQServerImpl 的两段初始化与组件编排
page_type: feature
schema_version: 2
refs:
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ActiveMQServerImpl.java
    symbols: [initialisePart1, initialisePart2, internalStart, completeActivation, callActivateCallbacks]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/PrimaryOnlyActivation.java
    symbols: [PrimaryOnlyActivation, initialisePart2, completeActivation]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/SharedStorePrimaryActivation.java
    symbols: [SharedStorePrimaryActivation, nodeManagerActivateCallback]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/SharedNothingBackupActivation.java
    symbols: [SharedNothingBackupActivation, initialisePart2]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/remoting/server/impl/RemotingServiceImpl.java
    symbols: [start, startAcceptors]
  - path: artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/FileLockNodeManager.java
    symbols: [startPrimaryNode, readNodeId]
---

# ActiveMQServerImpl 的两段初始化与组件编排

## 先讲个场景

你要在一个嵌入式场景里起一个 Artemis broker：`new ActiveMQServerImpl(configuration)`，然后 `server.start()`，然后 `server.createQueue(...)`。三步，看起来简单得不像中间件。可你第一次写完就撞墙了——`createQueue` 返回 `null`，或者抛一个说不清来路的异常。你打开日志，看到服务器确实"起来了"，但队列就是建不出来。

问题在于：`start()` 返回的那一刻，这个服务器**可能还没有初始化**。这不是 bug，而是这套代码的核心设计。Artemis 的服务器启动被切成两段：`initialisePart1` 只装基础设施——线程池、存储管理器、分页管理器、邮局、集群管理器、远程服务壳子；`initialisePart2` 才读日志、加载协议服务、部署配置里的地址和队列、最后才真正把 acceptor 挂上监听端口。而这两段不一定是 `start()` 自己调的，它们通常由 `Activation.run()` 在另一个线程里调。

为什么要这么拗？因为这个 broker 支持五种高可用形态：单机、共享存储主/备、复制主/备、复制备份。这五种形态的"什么时候算我该干活"完全不同——共享存储的备机要先抢文件锁，复制的备机要先跟主机同步完日志，单机没有这个概念。如果把这些判断塞进 `start()`，它会长成一棵没人敢碰的巨型 switch。Artemis 的做法是：`start()` 只做**与 HA 无关的准备**，然后把"我该以什么身份活着"这件事抽象成 `Activation` 接口，由 `HAPolicy` 造出一个具体实现，那个实现的 `run()` 里才按顺序调 `initialisePart1`、`initialisePart2`、`completeActivation`。

于是你看到的顺序问题就有了出处：`createQueue` 依赖 `postOffice`、`queueFactory`、`storageManager`、`nodeManager.getNodeId()` 四样东西，全都在两段初始化里才有值。`createQueue` 的入口有一句非常坦白的代码：如果 `postOffice` 还是 null，直接返回 null，不抛异常、不打日志。它假定你已经等到服务器真正激活了。

这一页讲的就是这套编排：`start()` 到底决定了什么，两个 `initialise` 各自装配哪些组件、按什么顺序 start，`Activation` 为什么是"两段之间"的那个空档，以及 `completeActivation` 为什么必须最后调用。看懂之后你会明白：为什么 Artemis 的"启动完成"有四个不同的判据（`state`、`activationLatch`、acceptor 是否绑定、`activateCallbacks` 是否通知完），以及为什么这四个判据不能互相替代。

## 一句话职责

`ActiveMQServerImpl` 把"一个 broker 从配置对象变成可接受连接的服务"拆成三段可重入的编排点：`internalStart` 决定 HA 策略并选定一个 `Activation`；`initialisePart1` 创建并 start 全部与数据无关的组件（存储、分页、邮局、集群、远程服务的壳）；`initialisePart2` 装载持久化数据与协议服务、部署配置里的地址队列、通知 `activateCallbacks`；最后由 `completeActivation` 置 `STARTED`、启动锁协调器、绑定 acceptor、放行 `activationLatch`——**状态机、组件图、持久数据的加载点三件事被刻意分成三个时刻**，任何依赖"队列已存在"或"数据已加载"的代码都必须等到第三段之后。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应 Artemis 里一类真实故障：

1. **同一套组件装配要服务五种 HA 形态**。单机、共享存储主、共享存储备、复制主、复制备，它们的区别不在"要哪些组件"，而在"什么时候能 start 这些组件、什么时候能碰 journal"。共享存储备机在抢到文件锁之前不能碰 journal，复制备机在同步完成之前也不能。把这些差异抽到 `Activation` 里，`ActiveMQServerImpl` 就只剩下一份组件装配逻辑，五份差异各自写在五个 `run()` 里。
2. **启动过程中必须允许被打断**。`initialisePart2` 的第一行就是判 `state == STOPPED || state == STOPPING` 然后 `return`。这意味着一个正在启动的 broker 可以在任何一段之间被 `stop()` 掉，而第二段会安静退出、不再往一个已经拆了一半的组件图上继续装东西。启动不是原子的，所以每一段开头都要重新确认"我还该继续吗"。
3. **"通知依赖方"必须有一个明确的时刻**。`registerActivateCallback` 注册的回调会在四个不同时点被调用：`preActivate`、`activated`、`deActivate`、`preDeActivate`，外加 `completeActivation` 之后的 `activationComplete`。集群连接、备份管理器、管理 MBean、节点管理器全都挂在这些回调上。把它们分成五个时刻，是因为它们依赖的东西不一样：有的只要组件字段有值，有的要 journal 已加载，有的要 acceptor 已绑定。

### 它不解决什么

四条边界，都很容易误判：

- **不保证 `start()` 返回时服务器可用**。`start()` 里如果 `haPolicy.isWaitForActivation()` 为真，它就在调用线程上直接跑 `activation.run()`，此时返回即激活；否则它会 `new ActivationThread(activation).start()`，`start()` 立刻返回，服务器还在初始化的路上。判断"能不能用了"的正确方式是 `isActive()`（看 `activationLatch`）或 `waitForActivation(timeout, unit)`，不是看 `start()` 有没有抛异常。
- **不负责组件的生命期管理**。`ActiveMQServerImpl` 里那二十多个 `volatile` 组件字段没有统一容器，`stop()` 里是一个个手工 `stopComponent(...)`，顺序还得刻意安排（先 groupingHandler 再 clusterManager，先 remoting 的 pauseAcceptors 再 freezeConnections）。加一个新的可 start 组件，你必须自己在 `initialisePart1` 或 `initialisePart2` 里加 start、在 `stop()` 里加 stop，没有编译期提醒。
- **不做配置热加载的语义判断**。`reloadManager` 只在 `configuration.getConfigurationFileRefreshPeriod() > 0` 时才创建，而它回调用的是整体的 `reloadConfigurationFile`。哪些配置项真的能热替换，由 `Configuration` 自己的 reloadable 属性集合决定，服务器这里只负责"文件变了就重来一遍"。
- **不保证 part1 与 part2 之间的一致性快照**。两段之间没有事务、没有屏障，只靠 `synchronized` 的方法修饰和 `state` 检查。所以 part1 结束时服务器处于一个"组件都在跑但没有任何队列、也没有加载任何消息"的状态，这个中间态对外是不一致但合法的——正因为它是合法中间态，`initialisePart2` 才能被多次调用（故障切换、scale-down 都会再来一次）。

### 上下游是谁

- **上游**：`ActiveMQServer.start()` 是唯一入口，`final synchronized`。它下面立刻调 `internalStart()`，再往下就是 `HAPolicy.createActivation(...)` 造出的 `Activation`。
- **下游**：`StorageManager`（`JournalStorageManager` 或 `NullStorageManager`）、`PagingManager`、`PostOffice`、`QueueFactory`、`ClusterManager`、`FederationManager`、`RemotingService`、`ManagementService`、`ResourceManager`。它们都是在 part1 里被 `new` 出来并立刻 `start()` 的。
- **邻居**：`NodeManager` 管节点身份与主备锁，它的 `startPrimaryNode()` 返回的回调会被注册进 `activateCallbacks`；`ReusableLatch activationLatch` 是外部等待激活的闸门。

<figure class="wiki-viz" data-viz="artemis-init-two-parts" data-kind="step-machine" data-title="从 start 到 STARTED：两段初始化之间到底插了什么"></figure>

## 数据结构长什么样

### 三组字段：组件、回调、状态

`ActiveMQServerImpl` 有两百多个成员，但启动路径上只有三组值得看：

第一组是**组件字段**，几乎全部是 `private volatile`：`storageManager`、`pagingManager`、`postOffice`、`queueFactory`、`clusterManager`、`federationManager`、`backupManager`、`remotingService`、`managementService`、`resourceManager`、`connectionRouterManager`、`connectorsService`、`messagingServerControl`。写成 `volatile` 不是为了可见性竞争——写入全部发生在 `synchronized` 的方法里——而是为了让那些不走锁的读路径（管理 MBean、日志、测试）能看到最新值。真正的一致性靠 `synchronized` 方法与 `state` 检查。

第二组是**回调集合**：`activateCallbacks` 是 `ConcurrentHashMap.newKeySet()`，`activationFailureListeners`、`ioCriticalErrorListeners`、`postQueueCreationCallbacks`、`postQueueDeletionCallbacks` 同型。用并发集合而不是 `ArrayList`，是因为它们可以在启动过程中被注册（`PrimaryOnlyActivation.run()` 就在 part1 之后、part2 之前注册了节点管理器的回调），也可以在停机过程中被移除（`CleaningActivateCallback` 的 `stop`/`shutdown` 会把自己摘掉）。

第三组是**状态与闸门**：`private volatile SERVER_STATE state` 初始 `STOPPED`，取值域是 `STARTING`、`STARTED`、`STOPPING`、`STOPPED` 四个；`private final ReusableLatch activationLatch` 初始计数为 0，`internalStart` 里 `setCount(1)`，`completeActivation` 里 `countDown()`，`stop()` 里又 `setCount(1)`。`isActive()` 的实现就是 `activationLatch.getCount() < 1`。

### 四个判据各自回答一个不同的问题

启动路径上散落着四种"算不算起来了"的判断，混用是最常见的错误来源：

| 判据 | 实现位置 | 回答的问题 | 什么时候变真 |
|---|---|---|---|
| `state == STARTED` | `setState` / `getState` | 状态机到终态了吗 | `completeActivation` 开头 |
| `activationLatch.getCount() < 1` | `isActive` | 外部可以开始用了吗 | `completeActivation` 末尾 |
| acceptor 已绑定端口 | `RemotingServiceImpl.startAcceptors` | 客户端能连进来了吗 | `completeActivation` 里 `startAcceptors()` |
| `activateCallbacks` 都通了 | `callActivateCallbacks` | 依赖方拿到通知了吗 | `initialisePart2` 中段 |

注意第三行和第四行的**顺序是反的**：`callActivateCallbacks()` 在 `initialisePart2` 里就被调了，而 `startAcceptors()` 要到 `completeActivation` 才调。这不是笔误，源码里有注释解释：`RemotingServiceImpl.start()` 只 `createAcceptor(...)` 建壳，明确不启动，注释写着等到启动流程**最后**才 `startAcceptors`，"to avoid race conditions"。理由很实在——如果 acceptor 早早绑定端口，客户端可能在你还没加载完队列的时候连进来并开始投递，那条消息会路由到不存在的绑定上。

### `state` 的四个值不是对称的

`SERVER_STATE` 的 javadoc 说得很清楚：`STARTING` 只是 `STARTED` 与 `STOPPED` 之间的**过渡值**，它存在的目的是让那些只判这两个值的旧方法（尤其是 `stop`）行为不变。而 `STOPPING` 存在的目的是"避免 `stop()` 正在执行时有人把组件又 start 起来"。

还有一处不对称值得单独记住：`ReusableLatch` 不是一次性的。`CountDownLatch` 降到底就永远停在零，而这里 `stop()` 末尾会把它 `setCount(1)` 重新关上，`internalStart` 开头也会 `setCount(1)`。所以同一台服务器可以被"启停启停"多轮，每一轮 latch 都从 1 走到 0。这也是它叫 reusable 的原因，也是 `isActive()` 不能缓存结果的原因。

这解释了一个反直觉的现象：`initialisePart1` 判的是 `state == STOPPED` 就返回 false（说明服务器在被调用之前就已经停了），它**不**检查 `STARTING`；而 `initialisePart2` 判的是 `STOPPED || STOPPING`。两段检查的集合不同，因为 part1 只可能在启动早期被调用，那时 `STARTING` 是正常值；part2 在故障切换时会晚得多被调用，那时 `STOPPING` 才是要防的状态。

<figure class="wiki-viz" data-viz="artemis-component-layers" data-kind="arch-layers" data-title="组件是怎么被注入的：谁构造谁、谁 start 谁"></figure>

## 怎么实现的

### 第一步：start 只做四个决定

`start()` 本身极薄，`final synchronized`，`try { internalStart(); } catch (Throwable t) { 记日志; throw t; } finally { if (originalState == STOPPED) reloadNetworkHealthCheck(); }`。注意 `finally` 里那个条件：只有"进来时是 STOPPED"才重装网络健康检查，避免重复启动时把已经挂好的 `networkCheckMonitor` 又加一遍。

真正的工作在 `internalStart`，它做的事可以归成四类**决定**，而不是四类装配：

1. **线程资源**：`initializeExecutorServices()` 建 `threadPool`、`scheduledPool`、`executorFactory`，如果 `configuration.getThreadPoolMaxSize()` 是 -1 就用无界池配 `SynchronousQueue`。这些必须在任何组件之前，因为组件构造函数要拿它们。
2. **致命错误探测器**：`initializeCriticalAnalyzer()`。它管的是"IO 卡住多久算完蛋"，存储管理器创建时要 `getCriticalAnalyzer().add(journal)`，所以必须先有。
3. **HA 策略**：`if (haPolicy == null) haPolicy = ConfigurationUtils.getHAPolicy(...)`。这个字段一确定，后面"我是主还是备"就全靠它。
4. **激活闸门**：`activationLatch.setCount(1)`。把闸门先关上，这样任何在 `start()` 返回后立刻调 `isActive()` 的线程都会得到 false，直到 `completeActivation` 放行。

然后 `state = SERVER_STATE.STARTING`，`OperationContextImpl.clearContext()` 清一次线程本地的操作上下文——注释说明这是为了避免嵌入式调用方带着脏上下文进来。

### 第二步：internalStart 做与 HA 无关的硬前置

在选定 `Activation` 之前有三件事必须先做完，且它们全都与数据无关：

- `checkJournalDirectory()`：检查日志目录可用性与磁盘空间。放在最前面，因为目录不可用时后面的任何装配都是白费。
- `configureJdbcNetworkTimeout()`：注释说这一步会顺带创建 JDBC 连接提供者。它必须先于节点管理器，因为 JDBC 型 `NodeManager` 要用那个连接。
- `nodeManager = createNodeManager(...)` 然后 `nodeManager.start()`。失败时**先** `stopTheServer(true)` 再抛出，注释写的是"ensure remaining threads shut down"——节点管理器起不来时，前面建的线程池还在跑，不收拾就是线程泄漏。

接着 `createLockCoordinators()`：把配置里的每个 `LockCoordinatorConfiguration` 造成一个 `LockCoordinator` 放进 `lockCoordinators` 映射。这个方法上的注释非常值得读：它强调协调器在**每次** `internalStart` 都会无条件创建，且必须早于激活完成，因为 acceptor 和 broker connection 会按名字查它；但它**不开始轮询锁**，那要等 `startLockCoordinators()`，由 `completeActivation` 调。否则一台被动备机会跟着一起抢锁。

### 第三步：Activation 是两段之间的那个空档

`internalStart` 的后半段几乎全是 `Activation` 的创建与启动，而且分成主、备两个分支：

- 主分支（`!haPolicy.isBackup()`）：`activation = haPolicy.createActivation(this, false, activationParams, ioCriticalErrorListener)`，跑一次 `afterActivationCreated`（如果有），然后看 `haPolicy.isWaitForActivation()`：真则当场 `activation.run()`，假则 `new ActivationThread(activation, ...).start()`。
- 备分支（`haPolicy.isBackup()`）：共享存储用 `createActivation(this, false, ...)`，非共享存储用 `createActivation(this, wasPrimary, ...)`——那个 `wasPrimary` 参数把"我原来是不是主"传给备份，供它在切换时判断。然后同样可能走 `ActivationThread`。

`Activation` 是个抽象类，`run()` 由五个子类各自实现。以最常见的 `PrimaryOnlyActivation` 为例，`run()` 的顺序是：可能要 `reloadConfigurationFile`（配置刷新周期内跑太久了，配置可能已过期）、`initialisePart1(false)`、`registerActivateCallback(nodeManager.startPrimaryNode())`、再判一次 `state` 是否已 STOPPED/STOPPING、`initialisePart2(false)`、`completeActivation(false)`、最后打一条 `serverIsActive` 日志。整个 `try` 捕获 `Exception` 后只做两件事：`initializationError(e)` 和 `callActivationFailureListeners(e)`——它**不**回滚已经 start 的组件。

`SharedStorePrimaryActivation.run()` 多了两处：抢锁之前先 `checkJournalDirectory()`；抢到 `nodeManager.startPrimaryNode()` 之后立刻把返回的回调注册进 `activateCallbacks`，然后整段 part2 与 `completeActivation` 包在 `synchronized (activeMQServer)` 里。这个 `synchronized` 是有意的：共享存储的激活必须与 `stop()` 互斥，否则"我刚抢到锁，服务器已经在拆"这种交错就没人管了。

### 第四步：initialisePart1 的三段式装配

part1 内部可以按动作类型切成三段，顺序不能乱：

**第一段：造组件（不 start）**。`managementService = new ManagementServiceImpl(mbeanServer, configuration)`、`memoryManager`（仅当内存检测间隔不是 -1）、`storageManager = createStorageManager()`、`securityStore = new SecurityStoreImpl(...)`、`queueFactory = new QueueFactoryImpl(executorFactory, scheduledPool, addressSettingsRepository, storageManager, this)`、`pagingManager = createPagingManager()`、`resourceManager = new ResourceManagerImpl(...)`、`metricsManager`（仅当配了 metrics 插件）、`postOffice = new PostOfficeImpl(this, storageManager, pagingManager, queueFactory, managementService, ...)`。

这里有个细节：`createPagingManager()` 之前会先 `if (pagingManager != null) pagingManager.stop()`，并且 `catch (Throwable)` 只记日志。因为 part1 可能在故障切换后被第二次调用，旧的 `pagingManager` 还是上一轮的对象，必须先停掉再换新的——旧对象的所有引用就在这一行里被丢弃。

**第二段：deploy（注册，不监听）**。`clusterManager.deploy()`、`federationManager.deploy()`、`connectionRouterManager.deploy(configuration)`，然后 `remotingService = new RemotingServiceImpl(...)`、`messagingServerControl = managementService.registerServer(...)`。`deploy` 与 `start` 是两件事：前者的语义是"把配置变成对象图里的一批待启动部件"，后者才是"让它们开始工作"。集群连接在 deploy 时就建好了 `ClusterConnection` 对象，但真正连出去要等 `clusterManager.start()`。

**第三段：start（按依赖顺序）**。顺序是 `storageManager.start()` → `postOffice.start()` → `pagingManager.start()` → `managementService.start()` → `resourceManager.start()`。这五步的先后有明确理由：`postOffice` 要用 `storageManager` 生成 ID 和读绑定；`pagingManager` start 时要读地址设置（所以 `deployAddressSettingsFromConfiguration()` 必须在它之前，源码里那行注释"Address settings need to deployed initially, since they're require on paging manager.start()"就是为此）；`managementService.start()` 要注册一个已经有存储的服务器。

### 第五步：part1 的尾巴是三件可选部署

start 完之后还剩三块，全部有条件：`deploySecurityFromConfiguration()` 与 `deployGroupingHandlerConfiguration(...)` 无条件跑；然后是 `if (configurationFileRefreshPeriod > 0)` 才建 `reloadManager`，并往它上面挂三类回调——配置 URL 本身、`propertiesFileUrl` 指向的每个文件、以及 `login.config` 的父目录（因为 JAAS 配置重载要能触发 `PropertiesLoader.reload()`）；再然后 `if (hasBrokerPlugins())` 注册插件，最后 `if (metricsConfiguration 有 plugin) plugin.registered(this)`。

还有一处容易漏掉的判断，在 start 之前：`if (!scalingDown) deployAddressSettingsFromConfiguration();`。也就是说 **scale-down 模式下连地址设置都不从配置部署**——因为那时这台服务器的地址设置要从被并入的目标节点继承，用本地配置反而会覆盖错。同一段里还有针对 `ARTEMIS-1823` 的检查：持久化关闭时如果地址策略是 `PAGE`，打一条"page 会被持久化"的警告。

最后 `return true`。这个返回值的唯一消费者是 `SharedStorePrimaryActivation` 与 `ReplicationBackupActivation` 里的 `if (!activeMQServer.initialisePart1(...)) { return; }`——false 表示"我该停了，别再往下走"。

### 第六步：initialisePart2 为什么必须晚

part2 的第一件事是判状态并可能直接 return，第二件事才是 `loadProtocolServices()`。这个顺序本身就是设计：在加载任何持久数据之前先确认"我还没被叫停"。

`loadProtocolServices()` 转调 `remotingService.loadProtocolServices(protocolServices)`，而 `remotingService` 是 part1 造的。这个依赖关系是最直白的证据——part2 拿不到 part1 的产物就无法运行。

接下来三件与数据强相关的事：`pagingManager.reloadStores()` 重新打开分页存储；`loadJournals(storedLargeMessages)` 读绑定日志与消息日志；`if (rebuildCounters)` 则 `pagingManager.rebuildCounters(...)`，并用 `pagingManager.execute(...)` 派一个异步任务把 `storedLargeMessages` 里残留的大消息文件删掉（每个删除都 `try/catch` 且注释写明"下次启动会重试"）。

`loadJournals` 里的顺序也值得逐条读：先 `activation.createJournalLoader(...)` 拿一个 loader（基类 `Activation` 返回 `PostOfficeJournalLoader`，复制型激活会返回自己的实现），然后 `storageManager.loadBindingJournal(...)` 把地址绑定、队列绑定、分组信息**装进三个 List**，接着 `recoverStoredConfigs()` 恢复地址设置与安全设置，再 `journalLoader.initAddresses(...)`、`journalLoader.initQueues(...)`、`journalLoader.handleGroupingBindings(...)`，最后才是 `storageManager.loadMessageJournal(...)` 把消息灌进队列。**绑定先于消息**是硬约束：消息必须落在一个已存在的队列上。

`initQueues` 里有一段防重名逻辑：如果 `postOffice.getBinding(name)` 已经非空，判断 filter 是不是 topic 识别（`FilterUtils.isTopicIdentification`），是则删掉这条队列绑定（旧版本遗留），否则给队列改名为"原名-序号"并打警告。这就是"日志里的队列名和配置里的队列名撞了"时的处理方式。

### 第七步：part2 的部署段与通知时刻

数据加载完之后是**配置部署**，顺序是 `deployAddressesFromConfiguration()` → `deployQueuesFromConfiguration()` → `undeployAddressesAndQueueNotInConfiguration()` → `deployReloadableConfigFromConfiguration()`。前两个把 `broker.xml` 里的地址和队列建出来（内部就是调 `createQueue(QueueConfiguration, ignoreIfExists)`）；第三个把"配置里已经没有、且地址策略要求 FORCE 删除"的地址队列删掉。第四步重放那些 reloadable 的配置项。

然后就是 `callActivateCallbacks()`。注意它前面那行注释的措辞：这一步给"任何依赖方一个部署自己地址的机会"，而且必须在集群完全激活**之前**。所以 `activated()` 回调的语义是"大部分服务已 start，但集群与 JMS 资源还没起"（`ActivateCallback` 的 javadoc 原话如此）。

再往后一整段被 `if (!scalingDown)` 包着：`deployDiverts()`、`groupingHandler.start()`、`remotingService.start()`、`clusterManager.start()`、`federationManager.start()`、`connectionRouterManager.start()`、`startProtocolServices()`、`postOffice.startExpiryScanner()`、`postOffice.startAddressQueueScanner()`、`recoverStoredConnectors()`、`recoverStoredBridges()`。

这段里有两个交叉顺序，源码写得比注释更清楚：

- **集群与远程服务谁先**，取决于 `groupingHandler` 是不是 `LocalGroupingHandler`。是，则先 `clusterManager.start()`、`federationManager.start()`，再 `groupingHandler.awaitBindings()`，最后才 `remotingService.start()`——本地分组处理器需要先看到集群的绑定表，才能决定消息往哪个节点送，所以远程服务要等它。不是，则 `remotingService.start()` 在前，`clusterManager.start()` 与 `federationManager.start()` 在后。
- **过期扫描器必须最后**。注释说"我们只能在这之后做，否则会和过期消息产生讨厌的竞争"：扫描器一启动就会删消息，而此时队列可能还没加载完。

`if (nodeManager.getNodeId() == null) throw nodeIdNull()` 也在这段里。**节点 ID 是 part2 结束前的硬断言**：没有身份就不许对外服务。不同 `NodeManager` 的实现时机不同——`FileLockNodeManager` 在 `acquireBackupLock` 路径里 `readNodeId()`，`ReplicationPrimaryActivation` 在同步完成后自己 `setNodeID(...)`，共享存储的备机升主时 `SharedNothingBackupActivation` 会给它 `setNodeID(nodeID)`。

### 第八步：scalingDown 这一个布尔切掉了什么

`scalingDown` 只在两个地方被读，但切掉的面很大。part1 里它挡住 `deployAddressSettingsFromConfiguration()`；part2 里它挡住上面那一整段（diverts、grouping、remoting 的 start、集群、协议服务、两个扫描器、连接器与桥的恢复）。剩下的只有数据加载、配置部署、`callActivateCallbacks()`、`checkForPotentialOOMEInAddressConfiguration()`，以及最后的 `deployFileStoreMonitor()`。

合起来看语义很清晰：**scale-down 的节点只负责"把自己的数据交出去"，不对外提供服务**。它不绑端口、不连集群、不跑扫描器，但会加载 journal 并把地址队列照配置建好，因为它需要遍历本地数据做迁移。`SharedNothingBackupActivation` 在"我要缩容"和"我要转正"两条路上分别调 `initialisePart2(true)` 与 `initialisePart2(false)`，就是这一个布尔在区分。

`deployFileStoreMonitor()` 放在 `if (!scalingDown)` 之外，因为它要监视磁盘并把 IO 错误交给 `ioCriticalErrorListener`——缩容过程中磁盘满了同样是致命问题。

### 第九步：remoting 的两段启动

`RemotingServiceImpl.start()` 里做了四件事：重置 `paused`、建一个 cached 线程池、对每个 `TransportConfiguration` 调 `createAcceptor(info)`、启动 `failureCheckAndFlushThread`，最后 `started = true`。中间那段注释是全篇最关键的注释之一：不要在这里启动 acceptor，只在启动流程最后调 `startAcceptors()`，"to avoid race conditions"。

`createAcceptor(info)` 做的事情很多：查 `AcceptorFactory`、解析协议参数、找关联的 `ClusterConnection`、给每个协议工厂造一个 `ProtocolManager`、最后 `factory.createAcceptor(...)`。也就是说 acceptor **对象**很早就造好了，只是没 `start`。真正的绑定端口发生在 `startAcceptors()`。

这个两段式带来的直接后果是：`completeActivation` 里调 `getRemotingService().startAcceptors()` 的那一刻，才是"客户端能连进来"的时刻，而此刻 `state` 已经被置成 `STARTED`、锁协调器也已启动。三者顺序是有意的——先让状态对，再让锁对，最后才开门。

### 第十步：completeActivation 的四步收尾

`completeActivation(boolean replicated)` 只有四步，但每一步都换一个维度的"可用"：

1. `setState(SERVER_STATE.STARTED)`：状态机到终态。
2. `if (replicated)` 给每个集群连接 `setSplitBrainDetection(true)`：复制模式下要防脑裂——主备同时认为自己是主时，这条检测会触发。
3. `startLockCoordinators()`：开始轮询分布式锁（`createLockCoordinators` 只建不跑的那一半，在这里补上）。
4. `getRemotingService().startAcceptors()`，然后 `activationLatch.countDown()`，最后 `callActivationCompleteCallbacks()`。

顺序里最值得注意的是 `countDown` 在 `startAcceptors` **之后**。这意味着 `waitForActivation` 返回 true 时，acceptor 一定已经绑好了。如果把两步调换，`waitForActivation` 的调用方会在端口还没监听时就开始连，然后收到连接拒绝。

`callActivationCompleteCallbacks()` 是最后一个通知点，`ActivateCallback` 里对它的描述是"所有资源都已启动，包括 JMS 资源"。`FileLockNodeManager.startPrimaryNode()` 返回的那个 `CleaningActivateCallback` 就是在这一步里 `setActive()` 并 `startLockMonitoring()`——**节点管理器真正宣布自己是主，是在最后一个回调里，而不是在抢到锁的时候**。

### 第十一步：谁把异常变成通知

`PrimaryOnlyActivation.run()` 捕获 `Exception` 后调 `callActivationFailureListeners(e)`；`SharedStorePrimaryActivation` 还额外区分了几种 `NodeManagerException` 的 cause：`ClosedChannelException` 直接 return（说明我们正在被停，属于正常路径），`ActiveMQLockAcquisitionTimeoutException` 走 `onActivationFailure`，其他则先 `unregisterActiveLockListener` 再 `ioCriticalErrorListener.onIOException(...)`。

这三条分支的差别是"这次失败要不要被当成 IO 致命错误"。抢锁超时只影响激活，可以重试；而通道关闭、其他节点管理器异常意味着锁的状态不可知，必须上报给 `ioCriticalErrorListener`。**同一个 `catch` 块里，三种异常含义不同**——这是读这套代码最容易读漏的一段。

失败之后没有回滚：已经 `start` 的组件留在原地，等 `stop()` 来收。这也是为什么 `initialisePart2` 开头要判 `STOPPING`：失败后通常会跟着一次停机，此时不应该再往里装东西。

<figure class="wiki-viz" data-viz="artemis-activate-handshake" data-kind="sequence-diagram" data-title="registerActivateCallback 到 completeActivation：五次通知各在什么时刻"></figure>

## 一次操作里数据怎么变

拿一次最普通的单机启动走完：配置里有 2 个 acceptor、1 个地址、2 个队列，journal 里已有 1 个队列绑定的旧数据。

| 阶段 | 动作 | `state` | 组件字段 | `activationLatch` |
|---|---|---|---|---|
| 0 | 构造完成 | `STOPPED` | 全 null（`configuration` 除外） | 0 |
| 1 | `internalStart` 定 HA 与 `STARTING` | `STARTING` | 线程池、analyzer 有值 | 1 |
| 2 | `nodeManager.start()` | `STARTING` | `nodeManager` 有值 | 1 |
| 3 | `initialisePart1` 造组件 | `STARTING` | storage/paging/postOffice/queueFactory/remoting 有值，都未 start | 1 |
| 4 | part1 的 start 五连 | `STARTING` | 同上，都已 start，但无队列 | 1 |
| 5 | `registerActivateCallback` | `STARTING` | `activateCallbacks` 多一条 | 1 |
| 6 | `initialisePart2` 加载 journal | `STARTING` | postOffice 里多出 1 个地址、1 个队列绑定 | 1 |
| 7 | `deployQueuesFromConfiguration` | `STARTING` | 队列变成 2 个（配置那条新建） | 1 |
| 8 | `callActivateCallbacks` | `STARTING` | 依赖方开始部署自己的地址 | 1 |
| 9 | `remotingService.start()` | `STARTING` | 2 个 acceptor **对象**已建，端口未绑 | 1 |
| 10 | `completeActivation` | `STARTED` | 锁协调器在轮询 | 0 |

四点值得留意。**第 4 行到第 6 行之间，服务器"看起来在跑"但没有任何队列**：组件都 start 了，管理 MBean 也注册了，可 `createQueue` 这时仍会因为队列绑定还在 journal 里读不出来而建出重复。**第 7 行是一次真正的合并**：journal 里那条队列和配置里那条，谁先存在决定了走"更新"还是"新建"——`deployQueuesFromListQueueConfiguration` 用 `locateQueue(config.getName())` 判重，命中就 `updateQueue(config, true)`，没命中才 `createQueue(...)`。**第 9 行到第 10 行之间是最短的窗口**：acceptor 对象已在列表里，但端口没监听，此时进来的连接会被拒。**第 10 行的 `state` 与 latch 变化不在同一行**：`setState` 在最前，`countDown` 在最后，中间隔着锁协调器与 acceptor 绑定。

### 为什么 part2 必须能重复调用

因为故障切换会再来一次。`SharedNothingBackupActivation` 在转正时做的是：`nodeManager.stopBackup()`、`storageManager.start()`、`backupManager.activated()`、`setActivation(new SharedNothingPrimaryActivation(...))`、`initialisePart2(false)`，最后 `completeActivation`。也就是说这台机器上的**第二个** `Activation` 对象会再跑一遍 part2，而组件还是 part1 造的那一批。

这就是 part2 里那些"幂等"痕迹的来源：`pagingManager.reloadStores()` 而不是 `start`（它已经 start 过）、`deployAddressesFromConfiguration` 用的是 `addOrUpdateAddressInfo` 而不是 `addAddressInfo`、`initQueues` 遇到重名会改名或删绑定。**part2 的每一次调用都必须假设"上一轮的残留还在"。**

### 为什么 part1 不能在切换时重跑

因为 part1 会 `new` 出全新的 `storageManager`、`postOffice`、`remotingService`，把旧的直接丢掉。共享存储的主备切换里，`storageManager` 需要保留同一个对象（它管着同一个 journal 目录的句柄），重造等于把已经打开的日志文件丢掉。所以切换路径只调 part2，不碰 part1——`setActivation` 换的是"谁来指挥"，不是"有哪些部件"。

## 关键取舍

### 取舍一：start 不阻塞，把"可用"交给 latch

代价是 `start()` 的返回值得不到任何保证。调 `start()` 之后立刻 `createQueue` 会拿到 null（`postOffice` 还是 null 时直接 return），而调用方没有编译期提醒，也没有异常可以捕获——null 是静默的。

换成"`start()` 等到全部就绪再返回"会怎样：嵌入式场景会好写很多，但 HA 场景下 `start()` 就永远返回不了——备机在等锁，可能等几分钟甚至永远。**用"可能静默失败"的接口换掉"备机启动能返回"这个能力**，代价是每个调用方都必须自己 `waitForActivation`。

### 取舍二：组件装配硬编码在方法体里，不用 DI 容器

代价极其具体：没有统一的 `stop` 顺序，`stop()` 里那二十多行 `stopComponent(...)` 全靠人手维护，漏一个就是线程泄漏；加组件要改三处（part1 造、part1 或 part2 start、stop 收）；组件字段全是 `volatile` 裸字段，谁都可以读，谁都可以在测试里替换。

换成容器会怎样：生命期与依赖注入自动管理，但 `ActiveMQServerImpl` 需要在五种 HA 形态下被**部分**装配——part1 造完、part2 之前那段是可观察的中间态，容器很难表达"造但先别 start，等我叫"。**用可维护性换掉了"部分装配"这个表达力**，这是这个类两千多行的主要来源之一。

### 取舍三：`synchronized` 方法 + `volatile` 字段的双轨

代价是锁的粒度极粗：`start()` 是 `final synchronized`，`initialisePart1` 与 `initialisePart2` 也都是 `synchronized`。这意味着 `internalStart` 还没返回时，被 `ActivationThread` 启动的 `Activation.run()` 会卡在 `initialisePart1` 的入口上等监视器。整个启动过程在服务器对象上完全串行。

为什么不干脆只用 `volatile` 或只用锁：字段用 `volatile` 是为了让不走锁的读路径看到最新引用（管理 MBean、日志、`getStorageManager()` 之类的 getter），而方法用 `synchronized` 是为了让 `stop()` 与两段初始化互斥。**两条机制各管一半**，代价是读代码时必须同时看两处才能推出顺序，而且"哪个 getter 是在锁外被调的"这件事没有任何标记。

### 取舍四：`initialisePart2` 幂等靠调用方自律

代价是幂等性没有集中保证。`reloadStores` 与 `addOrUpdateAddressInfo` 是幂等的，但 `deployDiverts()`、`startProtocolServices()`、`recoverStoredConnectors()` 这些并不显式防重，它们能被安全地重跑，靠的是"只在新 `Activation` 里跑一次"这个外部约定。写在代码里的唯一护栏是开头那个 `state` 检查。

换成在每个方法里加"已执行过"标记会怎样：状态位会迅速膨胀，而且这些标记本身要与 `stop()` 的清理对齐，出错面更大。**用"调用路径唯一"这个约定换掉了二十个布尔标记**，代价是任何新的调用路径（比如将来的第三种激活）都必须自己承担这份推理。

## 边界与常见误解

**误解一：以为 `start()` 返回就代表服务器可用。** 实际取决于 `haPolicy.isWaitForActivation()`。为真时 `internalStart` 在调用线程上直接 `activation.run()`，返回即激活完成；为假时它 `new ActivationThread(activation).start()` 就返回，服务器还在 part1 里。正确判据是 `isActive()`（即 `activationLatch.getCount() < 1`）或 `waitForActivation(timeout, unit)`。`createQueue` 在 `postOffice` 为 null 时**返回 null 而不是抛异常**，所以这个误解的代价是静默的。

**误解二：以为 `createQueue` 只要配置里有地址就能建。** 实际它需要四样东西同时就位：`postOffice`（part1 造）、`queueFactory`（part1 造）、`storageManager`（part1 造并 start）、`nodeManager.getNodeId()`（part2 结束前的硬断言）。在 part2 里 `deployAddressesFromConfiguration` 之前手动建队列，`nodeManager.getNodeId()` 可能还是 null，`LocalQueueBinding` 就会带着 null 节点 ID 落进 journal。

**误解三：以为 acceptor 在 `RemotingServiceImpl.start()` 时就绑定了端口。** 不是。`start()` 只 `createAcceptor(...)` 造对象并启动 `failureCheckAndFlushThread`，注释明确要求 acceptor 留到启动流程最后才启动。真正的绑定在 `startAcceptors()`，由 `completeActivation` 在置 `STARTED` 与启动锁协调器**之后**调用。三者的相对顺序（状态、锁、端口）就是这个设计要保证的东西。

**误解四：以为 `initialisePart1` 与 `initialisePart2` 是同一个方法的上下两半，只会各跑一次。** 实际 part2 会在故障切换时被第二次调用（`SharedNothingBackupActivation` 转正路径），而 part1 不会——因为 part1 会重造 `storageManager` 与 `postOffice`，把正在使用的 journal 句柄丢掉。所以 part2 里到处是 `reloadStores`、`addOrUpdateAddressInfo` 这类幂等写法，而 part1 里到处是 `new`。

**误解五：以为 `state == STARTED` 与 `isActive()` 是一回事。** 两者在同一方法里但不同行：`completeActivation` 开头 `setState(STARTED)`，末尾 `activationLatch.countDown()`。中间夹着 `startLockCoordinators()` 与 `startAcceptors()`。所以存在一个极短窗口，`getState()` 已是 `STARTED` 而 `isActive()` 仍是 false。

**误解六：以为 `activateCallbacks` 的回调都在启动结束时统一调一次。** 实际有五个时刻：`preActivate` 在 part1 开头（`callPreActiveCallbacks`）、`activated` 在 part2 的中段（`callActivateCallbacks`，在集群完全激活之前）、`activationComplete` 在 `completeActivation` 末尾、`preDeActivate` 与 `deActivate` 在 `stop()` 的两端。挂错时刻的后果很具体：挂在 `activated` 上却需要 acceptor 已监听，就会拿到连接拒绝。

**误解七：以为 `scalingDown` 只是跳过几条日志。** 它挡掉了 part1 的地址设置部署，以及 part2 里从 diverts 到 `recoverStoredBridges` 的整段。scale-down 的节点不绑端口、不连集群、不跑扫描器，只加载数据并部署配置里的地址队列，因为它的任务是把数据交出去而不是服务客户端。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `artemis-server/.../server/impl/ActiveMQServerImpl.java` | `internalStart` | 定 executor、analyzer、HAPolicy、latch，建节点管理器与锁协调器，选 Activation |
| `artemis-server/.../server/impl/ActiveMQServerImpl.java` | `initialisePart1` | 造组件、deploy、按依赖顺序 start，直到注册插件与 metrics |
| `artemis-server/.../server/impl/ActiveMQServerImpl.java` | `initialisePart2` | 加载协议服务与 journal，部署配置地址队列，通知回调，起集群与远程服务 |
| `artemis-server/.../server/impl/ActiveMQServerImpl.java` | `completeActivation` | 置 STARTED、开锁协调器、绑 acceptor、放行 latch、最后一轮回调 |
| `artemis-server/.../server/impl/ActiveMQServerImpl.java` | `callActivateCallbacks` | part2 中段那次 `activated()` 通知，早于集群与 acceptor |
| `artemis-server/.../server/impl/PrimaryOnlyActivation.java` | `PrimaryOnlyActivation` | 单机形态的 `run()`：part1、注册节点回调、part2、completeActivation |
| `artemis-server/.../server/impl/PrimaryOnlyActivation.java` | `initialisePart2` | 显示两段之间插的是"注册节点管理器回调"这一动作 |
| `artemis-server/.../server/impl/SharedStorePrimaryActivation.java` | `SharedStorePrimaryActivation` | 共享存储主：先 `checkJournalDirectory`，part2 与 completeActivation 包在 synchronized 里 |
| `artemis-server/.../server/impl/SharedStorePrimaryActivation.java` | `nodeManagerActivateCallback` | 抢到主锁后返回的回调，注册进 `activateCallbacks` |
| `artemis-server/.../server/impl/SharedNothingBackupActivation.java` | `SharedNothingBackupActivation` | 复制备转正：换 Activation、按 `scalingDown` 调 `initialisePart2(true/false)` |
| `artemis-server/.../remoting/server/impl/RemotingServiceImpl.java` | `start` | 只建 acceptor 对象与失败检查线程，明确不绑端口 |
| `artemis-server/.../remoting/server/impl/RemotingServiceImpl.java` | `startAcceptors` | 真正的端口绑定，由 `completeActivation` 调用 |
| `artemis-server/.../server/impl/FileLockNodeManager.java` | `startPrimaryNode` | 抢主锁并返回 `CleaningActivateCallback`，`activationComplete` 里才 `setActive` |
| `artemis-server/.../server/impl/FileLockNodeManager.java` | `readNodeId` | 节点 ID 的一个来源，part2 结束前必须非 null |

## 参考

- [Apache Artemis 官方仓库](https://github.com/apache/artemis)：本文所有符号的出处，`artemis-server` 模块的 `core/server/impl` 与 `core/remoting/server/impl` 两个目录覆盖了全部启动路径。
- [Apache ActiveMQ Artemis 文档](https://activemq.apache.org/components/artemis/documentation/)：HA 策略（primary-only、shared-store、replication）的配置方式与语义，本文只展开它们在代码里的落点。
- [ActiveMQServerImpl 源码](https://github.com/apache/artemis/blob/main/artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/ActiveMQServerImpl.java)：两段初始化与 `internalStart` 的原文，配合 `ActivateCallback` 的 javadoc 一起读最省力。
- [Artemis 高可用与故障转移章节](https://activemq.apache.org/components/artemis/documentation/latest/ha.html)：主备抢锁、复制同步、scale-down 三种行为的运维视角说明。

## 与主核 / AI 的关系

主核的启动是"打开文件、读元数据、挂监听"一条直线，没有 HA 形态，也没有两段初始化。对照这一页，五条工程启示：

1. **启动顺序是契约，不是实现细节。** 这里 `deployAddressSettingsFromConfiguration` 必须先于 `pagingManager.start()`，注释都写了理由。给 agent 设计任何初始化流程，都要把"哪一步依赖哪一步已就绪"写进规格，否则它会把两个 `start` 调换顺序，而症状要等到压测才出现。
2. **"部分装配"是有价值的中间态，要显式建模。** 两段初始化之所以不合并，是因为 HA 切换需要在中间空档里注册回调、抢锁、同步数据。如果你的系统里也出现"造好了但还不能用"的阶段，不要用布尔标记糊过去，把它做成一个可观察的状态。
3. **回调要按依赖分时刻，不能只留一个"启动完成"。** 五个通知点各自对应一批依赖方。只留一个 `onStarted` 会让"需要 acceptor 已监听"和"只要组件字段有值"的两种订阅者挤在同一时刻，其中一方必然拿错。
4. **失败路径必须区分可重试与不可重试。** 抢锁超时可以重试、通道关闭是正常停机、其他节点管理器异常必须上报致命 IO。同一次 `catch` 里三种语义，调用方只能靠类型判断。设计 agent 的重试逻辑时，这是最容易出错的地方。
5. **幂等要落在方法上，而不是落在"调用方只会调一次"的约定上。** `initialisePart2` 里那些 `reloadStores` 与 `addOrUpdateAddressInfo` 就是幂等痕迹，而 `startProtocolServices` 这类依赖调用路径唯一的写法就是隐患。让 agent 生成恢复流程时，要求它把"这一步跑第二遍会怎样"写出来。
