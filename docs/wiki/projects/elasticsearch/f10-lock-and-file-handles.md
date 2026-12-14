---
project: elasticsearch
feature: lock-and-file-handles
title: lock 与文件句柄：索引目录的写锁与目录工厂管理
page_type: feature
schema_version: 2
refs:
  - path: server/src/main/java/org/elasticsearch/index/store/FsDirectoryFactory.java
    symbols: [FsDirectoryFactory, INDEX_LOCK_FACTOR_SETTING, newDirectory, newFSDirectory, NativeFSLockFactory, SimpleFSLockFactory, HybridDirectory]
  - path: server/src/main/java/org/elasticsearch/index/IndexModule.java
    symbols: [IndexModule, INDEX_STORE_TYPE_SETTING, DEFAULT_DIRECTORY_FACTORY, getDirectoryFactory]
  - path: server/src/main/java/org/elasticsearch/index/store/Store.java
    symbols: [Store, StoreDirectory, getMetadata, renameTempFilesSafe, cleanupAndVerify]
  - path: server/src/main/java/org/elasticsearch/env/NodeEnvironment.java
    symbols: [NodeEnvironment, shardLock, InternalShardLock, NODE_LOCK_FILENAME, NodeLock, ShardLockObtainFailedException, ShardLocker]
  - path: server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java
    symbols: [InternalEngine, createWriter, LockObtainFailedException]
  - path: server/src/main/java/org/elasticsearch/index/shard/RemoveCorruptedShardDataCommand.java
    symbols: [RemoveCorruptedShardDataCommand, WRITE_LOCK_NAME, LockObtainFailedException]
  - path: server/src/main/java/org/elasticsearch/index/shard/LocalShardSnapshot.java
    symbols: [LocalShardSnapshot, obtainLock, NoLockFactory]
---

# lock 与文件句柄：索引目录的写锁与目录工厂管理

## 先讲个场景

一个分片目录本质上是一个 Lucene `Directory`——一堆文件加上一套读写这些文件的句柄。问题在于，同一个目录可能被多个角色同时打开：一个正在运行的 `IndexWriter` 要写它，一次 peer recovery 要读它的提交点，一个本地快照任务要复制它的文件，一个 `elasticsearch-shard` 修复工具要在节点停掉时清理损坏文件。如果大家都能随意写，`write.lock`、`segments_N`、`.si` 这些文件就会互相踩踏，轻则读到半写状态，重则写出一个谁都打不开的损坏索引。

ES 用两套互补的锁来解决这件事。第一套是**进程间的文件锁**：Lucene 的 `IndexWriter` 在打开目录时会去拿一个叫 `write.lock` 的文件锁（`IndexWriter.WRITE_LOCK_NAME`），拿不到就抛 `LockObtainFailedException`。这个锁由 `FsDirectoryFactory` 通过 `INDEX_LOCK_FACTOR_SETTING`（`index.store.fs.fs_lock`）决定用哪种实现——默认 `native`（`NativeFSLockFactory`），NFS 场景可切 `simple`（`SimpleFSLockFactory`）。它保证同一时刻只有一个进程能用 `IndexWriter` 写这个目录。第二套是**进程内的分片锁**：`NodeEnvironment.shardLock` 用一个 `Semaphore` 管理同一节点内对同一 `ShardId` 的独占访问，拿不到就抛 `ShardLockObtainFailedException`。它保证同一节点内不会有同一分片的两个实例同时活动。

至于"文件句柄由目录工厂统一管理"，指的是分片目录下的 `Directory` 不是裸的 `FSDirectory`，而是经过 `FsDirectoryFactory.newDirectory` → `IndexModule` 的工厂链 → `Store` 构造器层层包装后得到的 `StoreDirectory`。这一串包装把字节统计、指标、字段信息缓存、codec 跨段状态都套在 `Directory` 上，最终所有文件句柄都从这个包装对象出入。理解这三件事——文件锁、分片锁、句柄包装——是理解 ES 如何安全共享索引目录的前提。

<figure class="wiki-viz" data-viz="es-lock-write-fail" data-kind="flow-chart" data-title="获取写锁失败的分支"></figure>

## 一句话职责

ES 用Lucene 文件锁（`write.lock`）防止多进程同时写索引目录，用 `NodeEnvironment.shardLock` 防止节点内同一分片被重复打开，并让 `FsDirectoryFactory` 与 `Store` 统一创建和包装 `Directory`，把文件句柄的生命周期收在一处管理。

## 机制是什么

### 两类锁解决两个不同维度的问题

`write.lock` 是跨进程的文件系统锁，回答"有没有别的进程正在写这个目录"；`shardLock` 是节点内基于 `Semaphore` 的锁，回答"本节点内这个分片是不是已经被分配了"。两者互不替代：一个刚启动的节点可能没有 writer 持有 `write.lock`，但仍要通过 `shardLock` 声明"这个分片在我这里"。反过来，修复工具 `RemoveCorruptedShardDataCommand` 在节点停掉后运行，此时没有 `shardLock`，但仍要拿 `write.lock` 防止另一个修复工具实例并发改文件。

### 锁工厂是可配置的索引+节点级设置

`FsDirectoryFactory.INDEX_LOCK_FACTOR_SETTING` 定义为 `new Setting<>("index.store.fs.fs_lock", "native", ...)`，默认值 `native` 映射到 `NativeFSLockFactory.INSTANCE`，`simple` 映射到 `SimpleFSLockFactory.INSTANCE`，其他值抛 `IllegalArgumentException("unrecognized ... must be native or simple")`。它同时带 `Property.IndexScope` 与 `Property.NodeScope`——源码注释点出原因："some nodes might be running on NFS so they might need simple rather than native"。这是把"锁语义与文件系统匹配"的决定权交给运维。

### shardLock 用信号量实现独占

`NodeEnvironment.shardLock(shardId, details, timeout)` 在 `shardLocks` 这个 map 上同步：若该 `ShardId` 没有条目，就新建一个 `InternalShardLock` 放进去并标记 acquired；若已存在，就增加 `waitCount` 并调用 `shardLock.acquire(timeout, details)`。`InternalShardLock` 内部有一个 `Semaphore(1)`，构造时 `mutex.acquireUninterruptibly()` 占住；`acquire` 用 `mutex.tryAcquire(timeout, MILLISECONDS)` 等待，超时就抛 `ShardLockObtainFailedException`，异常信息里带上锁被谁持有（details）与持有了多久（stateAge）。`waitCount` 归零时把锁从 map 里移除。`ShardLocker` 是一个函数式接口，让调用方（如 `Store.tryOpenIndex`）能以统一方式拿分片锁。

### 句柄由工厂和 Store 层层包装

`IndexModule.DEFAULT_DIRECTORY_FACTORY` 是一个 `FsDirectoryFactory` 实例，`getDirectoryFactory` 按 `INDEX_STORE_TYPE_SETTING` 找到对应工厂。`FsDirectoryFactory.newDirectory` 先 `Files.createDirectories(location)`，再取 `INDEX_LOCK_FACTOR_SETTING` 的锁工厂，交给 `newFSDirectory`。后者按 store 类型选择：`HYBRIDFS` 用 `FSDirectory.open(location, lockFactory)` 并可能包成 `HybridDirectory`，`MMAPFS` 用 `MMapDirectory`，`SIMPLEFS`/`NIOFS` 用 `NIOFSDirectory`。`Store` 构造器再把这些包装成 `ByteSizeCachingDirectory` → `StoreMetricsDirectory` → `FieldInfoCachingDirectory` → `ShardCodecStateDirectory` → `StoreDirectory`，最终 `directory()` 返回最外层的 `StoreDirectory`。所有句柄从这一条链出入。

<figure class="wiki-viz" data-viz="es-lock-dir-ownership" data-kind="graph-relate" data-title="锁文件与索引目录的归属关系"></figure>

## 数据结构长什么样

### 锁的层次与归属

| 锁 | 粒度 | 实现 | 失败异常 | 归属 |
|---|---|---|---|---|
| `write.lock` | 目录（跨进程） | `NativeFSLockFactory` / `SimpleFSLockFactory` | `LockObtainFailedException` | Lucene `Directory` |
| `shardLock` | 分片（节点内） | `InternalShardLock` + `Semaphore(1)` | `ShardLockObtainFailedException` | `NodeEnvironment.shardLocks` |
| `node.lock` | 节点数据路径 | `NodeLock` + `Lucene` 目录锁 | 启动失败 | `NodeEnvironment` |
| `metadataLock` | Store 元数据 | `ReentrantReadWriteLock` | 不抛，阻塞等待 | `Store` |

`write.lock` 的名字来自 `IndexWriter.WRITE_LOCK_NAME`，它是 Lucene 约定的固定文件名，落在索引目录下。`node.lock` 由 `NodeEnvironment.NODE_LOCK_FILENAME = "node.lock"` 定义，在 `NodeLock` 用 `luceneDir.obtainLock(NODE_LOCK_FILENAME)` 获取，防止两个 ES 节点进程用同一个数据目录。这三层锁从大到小是：节点数据路径 → 分片 → 目录写入，各管一层。

### 目录包装链的每一层

`Store` 构造器里 `directory` 字段的实际类型是 `StoreDirectory`，它的 `getDelegate()` 下面是若干层包装：

| 层 | 类 | 作用 |
|---|---|---|
| 基础 | `NIOFSDirectory` / `MMapDirectory` / `HybridDirectory` | 真正的 OS 文件句柄 |
| 字节统计 | `ByteSizeCachingDirectory` | 按刷新间隔缓存目录字节数 |
| 指标 | `StoreMetricsDirectory` | 开启 store metrics 时统计 IO |
| 字段缓存 | `FieldInfoCachingDirectory` | 启用时缓存字段信息 |
| codec 状态 | `ShardCodecStateDirectory` | codec 跨段共享状态 |
| 门面 | `StoreDirectory` | 对外暴露、记录删除日志 |

源码注释解释为什么"holding per-shard state"的层要插在 `byteSizeDirectory` 与 `StoreDirectory` 之间：这样 `store.directory()` 仍返回调用方期待的 `StoreDirectory`，只是它的 `getDelegate()` 下面多了几层。这是一种"包装对调用方透明"的设计——上层代码不需要知道目录被套了几层。

### 锁工厂与 store 类型的组合

`newFSDirectory` 的 switch 根据 `IndexModule.Type` 选择具体实现：`HYBRIDFS` 是默认（`IndexModule.defaultStoreType(NODE_STORE_ALLOW_MMAP.get(...))`），它用 `FSDirectory.open` 得到 Lucene 默认目录，若结果是 `MMapDirectory` 就 `adjustSharedArenaGrouping` 后包成 `HybridDirectory`；`MMAPFS` 用 `MMapDirectory` 并 `setMMapFunctions` 设置预加载；`SIMPLEFS`/`NIOFS` 用 `NIOFSDirectory`。无论哪种，锁工厂 `lockFactory` 都作为参数传进去——这意味着锁语义与 IO 实现是正交的两个维度：选 mmap 还是 nio 不影响用 native 还是 simple 锁。

### 读快照时的无锁路径

`LocalShardSnapshot.obtainLock(String name)` 直接返回 `NoLockFactory.INSTANCE.obtainLock(in, name)`——一个空操作锁。这是快照读取场景：它只读文件不写，所以故意绕过 `write.lock`。`Store.getMetadata(commit, lockDirectory)` 也体现了同样的区分：`lockDirectory=true` 时拿 `metadataLock.writeLock()` 且 `directory.obtainLock(WRITE_LOCK_NAME)`，否则只拿 `metadataLock.readLock()`；断言 `lockDirectory ? commit == null : true` 说明"如果有提交点可用就不该拿 IW 锁"。这种"按读写意图选择是否上锁"的分支，是锁粒度的精细化。

### 写锁与读锁的持有者对照

把四类锁的"谁拿、何时拿、何时放"排在一起，能看清它们为何不冲突。`node.lock` 由 `NodeEnvironment` 在节点启动期拿、节点关闭才放；`shardLock` 由分片加载流程拿、分片卸载才放；`write.lock` 由 `IndexWriter` 构造时拿、writer 关闭才放；`metadataLock` 是 `Store` 对象内的读写锁，每次 `getMetadata` / `cleanupAndVerify` 调用期间持有，用完即放。生命周期从长到短正好对应粒度从粗到细——越是全局的锁持有越久，越是细粒度的锁越频繁拿放。理解这个对照，就不会把"锁"当成一种单一机制：它们是按作用域分层的一组工具。

### 锁工厂实例的单例性质

`INDEX_LOCK_FACTOR_SETTING` 的解析函数返回的是 `NativeFSLockFactory.INSTANCE` 或 `SimpleFSLockFactory.INSTANCE`——两个都是枚举式的单例。这意味着同一节点上所有使用 native 锁的索引目录共享同一个锁工厂实例，但锁工厂本身是无状态的：真正的文件锁对象由每次 `obtainLock` 调用创建，绑定具体的目录与锁名。这种"工厂单例、锁实例每次新建"的设计让配置简单（一个 setting 值对应一个工厂），又不牺牲并发——不同目录的 `write.lock` 互不干扰。

<figure class="wiki-viz" data-viz="es-lock-crash-cleanup" data-kind="state-diff" data-title="崩溃后锁残留的清理结果"></figure>

## 怎么实现的

### 第一步：节点启动拿 node.lock

`NodeEnvironment` 的 `NodeLock` 构造时对每个数据路径 `luceneDir.obtainLock(NODE_LOCK_FILENAME)` 拿到 `node.lock`。这是最外层的锁，确保一个数据目录只被一个节点进程占用。`NODE_LOCK_FILENAME` 常量定义为 `"node.lock"`。若拿不到，节点启动失败——这是比分片锁更早的一道防线。

### 第二步：分片分配拿 shardLock

分片要加载时，调用方通过 `ShardLocker.lock(shardId, details, timeout)` 拿节点内分片锁。`NodeEnvironment.shardLock` 在 map 上同步，新建或等待已有 `InternalShardLock`。等待用 `Semaphore.tryAcquire(timeout)`；超时抛 `ShardLockObtainFailedException`，异常信息带持有者 details 与 stateAge，还 `maybeLogThreadDump` 打线程转储帮助诊断。`Store.tryOpenIndex` 里 `shardLocker.lock(shardId, "open index", 5 秒)` 就是这条路径，5 秒超时。

### 第三步：目录工厂创建带锁语义的 Directory

`IndexModule.getDirectoryFactory` 按 `INDEX_STORE_TYPE_SETTING` 找工厂，默认 `FsDirectoryFactory`。`newDirectory` 创建索引目录、读 `INDEX_LOCK_FACTOR_SETTING` 的锁工厂、调 `newFSDirectory` 按 store 类型实例化具体 `Directory`。所有实现都接收同一个 `lockFactory`——这是"锁语义与 IO 实现正交"的落地点。

### 第四步：Store 包装句柄链

`Store` 构造器把工厂给的 `Directory` 依次包成 `ByteSizeCachingDirectory`（`byteSizeDirectory` 方法：若已是 `ByteSizeDirectory` 就直接用，否则用 refreshInterval 包一层）、可选的 `StoreMetricsDirectory`、`FieldInfoCachingDirectory`、`ShardCodecStateDirectory`，最后是 `StoreDirectory`。`directory()` 返回这个门面。所有文件句柄从它出入，`close()` 也只有 `Store` 能调（源码有断言 "Nobody should close this directory except of the Store itself"）。

### 第五步：IndexWriter 拿 write.lock

`InternalEngine.createWriter` 里 `createWriter(store.directory(), iwc)` 最终 `new ElasticsearchIndexWriter(directory, iwc, logger)`。Lucene 的 `IndexWriter` 构造时会去 `directory` 上拿 `WRITE_LOCK_NAME`（`write.lock`）。若被别的进程持有，`createWriter` 的 catch 捕获 `LockObtainFailedException`，打 "could not lock IndexWriter" 警告后重抛——这是写锁获取失败在 ES 侧的唯一处理点。

### 第六步：只读操作走无锁或短锁路径

`LocalShardSnapshot` 用 `NoLockFactory` 的空锁读快照，完全绕过 `write.lock`。`Store.getMetadata` 在没有提交点时（`lockDirectory=true`）才拿写锁 + `metadataLock.writeLock()`，有提交点时只读 `metadataLock.readLock()`。`renameTempFilesSafe` 与 `cleanupAndVerify` 这种会改目录的操作则明确拿 `directory().obtainLock(WRITE_LOCK_NAME)`，并配合 `metadataLock.writeLock()` 防止并发读看到半改状态。

### 第七步：修复工具在节点停掉后拿写锁

`RemoveCorruptedShardDataCommand` 是一个离线工具。它 `indexDir.obtainLock(IndexWriter.WRITE_LOCK_NAME)` 拿到写锁后才开始清理损坏文件，注释写明这是"keep the index lock to block any runs of older versions of this tool"。若拿不到，catch `LockObtainFailedException` 后抛 `ElasticsearchException("Failed to lock shard's directory ..., is Elasticsearch still running?")`——直接提示用户"ES 是不是还在跑"。这正是文件锁跨进程语义的典型用法：工具靠 `write.lock` 判断运行中的 ES 是否占用目录。

### 第八步：崩溃后的锁残留由文件系统语义处理

`NativeFSLockFactory` 用文件锁，进程崩溃后 OS 会自动释放——这是选 native 的关键原因。若用的是 `SimpleFSLockFactory`（基于文件存在性），进程被强杀后 `write.lock` 文件可能残留，需要人工删除。这正是 `INDEX_LOCK_FACTOR_SETTING` 默认 native、NFS 才切 simple 的原因：native 的锁在崩溃后自清理，simple 需要运维介入。ES 侧没有额外的"锁残留清理"逻辑——它把这件事交给锁实现与 OS。

## 一次操作里数据怎么变

跟踪一次分片从分配到加载目录的过程，看锁与句柄在五步里的形态。

| 步 | 动作 | 锁 | 句柄来源 |
|---|---|---|---|
| 0 | 节点启动 | `node.lock` 占用数据路径 | `NodeLock` 的 Lucene 目录 |
| 1 | 分片分配 | `shardLock` 占用 ShardId | `NodeEnvironment.shardLocks` |
| 2 | 创建 Directory | 锁工厂注入 | `FsDirectoryFactory.newDirectory` |
| 3 | 包装句柄 | 无新锁 | `Store` 包装链 → `StoreDirectory` |
| 4 | 打开 writer | `write.lock` 被 IW 持有 | `ElasticsearchIndexWriter` |

### 第 0 步：节点锁先占住数据路径

`NodeLock` 在每个数据路径上 `obtainLock(NODE_LOCK_FILENAME)`，拿到 `node.lock`。这个锁在整个节点生命周期内持有，防止第二个进程用同一份数据目录启动。它是最粗粒度的锁，先于任何分片操作。

### 第 1 步：分片锁声明独占

分片要加载时 `shardLocker.lock(shardId, "open index", 5000ms)`。`NodeEnvironment.shardLock` 在 `shardLocks` map 里建 `InternalShardLock`（`Semaphore(1)` 已占住），返回 `ShardLock` 包装。若该分片已持有锁，等待 5 秒后超时抛 `ShardLockObtainFailedException`。这一步是节点内的，与文件无关。

### 第 2 步：目录工厂注入锁语义

`FsDirectoryFactory.newDirectory` 读 `INDEX_LOCK_FACTOR_SETTING`（默认 native → `NativeFSLockFactory.INSTANCE`），`newFSDirectory` 按 store 类型创建具体 `Directory` 时把 lockFactory 传进去。`write.lock` 还没被拿——锁工厂只是被"装配"进目录，等 writer 来取。

### 第 3 步：句柄包装链成形

`Store` 构造器把 `Directory` 包成 `ByteSizeCachingDirectory` → 指标 → 字段缓存 → codec 状态 → `StoreDirectory`。此时所有文件句柄都从最外层的 `StoreDirectory` 出入，`directory()` 返回它。这一步没有新锁，只是在句柄上套功能层。

### 第 4 步：writer 拿 write.lock

`ElasticsearchIndexWriter` 构造时，Lucene `IndexWriter` 在 `StoreDirectory` 上拿 `write.lock`。拿不到——比如另一个进程的 writer 还活着——`createWriter` catch 到 `LockObtainFailedException`，打警告重抛，engine 创建失败。到这里，三层锁各就各位：node.lock 守数据路径、shardLock 守分片、write.lock 守目录写入。

### 锁粒度与句柄生命周期的对应

五步里锁的粒度逐步收窄，句柄的包装逐步加厚。`node.lock` 与 `shardLock` 是进程/节点级，生命周期长；`write.lock` 是目录级，随 writer 开关；`metadataLock` 是 `Store` 对象内的读写锁，随单次操作。句柄这边则从裸 `Directory` 一路包到 `StoreDirectory`，最后统一由 `Store.close()` 释放。锁管"谁能访问"，包装管"访问时经过哪些功能层"——两者正交，共同保证目录安全。

### 两次拿 write.lock 的时机差异

回看五步会发现 `write.lock` 实际出现在两个不同阶段：第 2 步只是把锁工厂"装配"进 Directory，锁本身没被拿；第 4 步 writer 构造才真正 `obtainLock`。这个差异很重要——装配期失败不了（锁工厂只是个对象），真正可能失败的是 writer 构造期。所以 `FsDirectoryFactory.newDirectory` 不处理锁冲突，只有 `InternalEngine.createWriter` 才捕获 `LockObtainFailedException`。把"配置锁"与"拿锁"分开，让错误处理落在唯一能解释它的层次上：engine 知道拿不到锁意味着分片不能写，而工厂只知道要创建哪种目录。

### 修复工具填补的空档

运行中的 ES 靠 `shardLock` + `write.lock` 双重保护，但节点停掉后 `shardLock` 消失，如果此时跑修复工具，只剩 `write.lock` 能防并发。这正是 `RemoveCorruptedShardDataCommand` 要显式拿 `WRITE_LOCK_NAME` 的原因——它补上了"节点不在、但目录仍需互斥"这个空档。工具拿不到锁时的提示"is Elasticsearch still running?"把两种可能性（ES 还在跑、或另一工具实例在跑）合并成一句运维能立刻理解的话。这种"离线工具借用在线系统锁协议"的做法，让锁的语义跨越了进程边界保持一致。

## 关键取舍

### 取舍一：native 默认 vs. simple 兜底

`INDEX_LOCK_FACTOR_SETTING` 默认 `native`（OS 文件锁，崩溃自动释放），NFS 场景可切 `simple`（文件存在性，崩溃后可能残留）。好处是本地文件系统上崩溃自清理、无需人工干预；代价是 NFS 等不支持 native 语义的文件系统必须显式切换，且要承担残留文件风险。

### 取舍二：进程内 Semaphore vs. 文件锁

`shardLock` 用 `Semaphore` 而非文件锁。好处是节点内判定快、能带 details 与超时信息、便于诊断；代价是它只在单 JVM 内有效，跨进程互斥仍要靠 `write.lock`。两层锁各自覆盖一半场景，缺一不可。

### 取舍三：按读写意图选择是否上锁

`Store.getMetadata`、`LocalShardSnapshot` 对只读路径走无锁或读锁，写路径才拿 `write.lock` + 写锁。好处是并发读不被写锁阻塞、快照任务不影响写入；代价是代码里要分清每条路径的意图，分支多。

### 取舍四：句柄包装透明 vs. 扁平目录

`Store` 把 `Directory` 套五层，但对外仍返回 `StoreDirectory`。好处是调用方不用感知包装、功能层可独立插拔；代价是调试时要顺着 `getDelegate()` 一层层剥开，句柄的真实类型藏在链底。

## 边界与常见误解

**误解一：以为 `write.lock` 和 `shardLock` 是一回事。** 前者是跨进程的文件锁（目录级），后者是节点内的 `Semaphore`（分片级），覆盖不同维度，互不替代。

**误解二：以为 `index.store.fs.fs_lock` 只能按索引配。** 它同时带 `IndexScope` 与 `NodeScope`，节点级设置可为 NFS 节点统一切 simple。

**误解三：以为所有读操作都要拿 `write.lock`。** `LocalShardSnapshot` 用 `NoLockFactory` 空锁读快照，`Store.getMetadata` 有提交点时只拿 `metadataLock.readLock()`。

**误解四：以为 store 类型决定锁类型。** 锁工厂与 IO 实现正交：`MMapDirectory`、`NIOFSDirectory`、`HybridDirectory` 都接收同一个 lockFactory。

**误解五：以为崩溃后 `write.lock` 一定残留。** native 锁由 OS 自动释放；只有 simple 锁基于文件存在性，强杀后才可能残留。

**误解六：以为 `directory()` 返回的是 `NIOFSDirectory`。** 它返回最外层的 `StoreDirectory`，下面套着字节统计、指标、字段缓存、codec 状态等若干层。

**误解七：以为修复工具靠 `shardLock` 防并发。** 离线修复工具 `RemoveCorruptedShardDataCommand` 靠 `write.lock`，因为节点停掉后没有 `shardLock`。

**误解八：以为 `node.lock` 是分片级的。** `NODE_LOCK_FILENAME = "node.lock"` 是节点数据路径级，在 `NodeLock` 里获取，防止两个节点进程共用数据目录。

**误解九：以为 `shardLock` 拿不到会一直阻塞。** `InternalShardLock.acquire` 用 `tryAcquire(timeout)`，超时抛 `ShardLockObtainFailedException`，并带上持有者与持有时长。

**误解十：以为 `write.lock` 由 ES 自己实现。** 它是 Lucene 的 `IndexWriter.WRITE_LOCK_NAME`，ES 只通过锁工厂选择实现并在 `createWriter` 捕获获取失败。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `server/src/main/java/org/elasticsearch/index/store/FsDirectoryFactory.java` | `INDEX_LOCK_FACTOR_SETTING` / `newFSDirectory` | 锁工厂选择与目录实例化 |
| `server/src/main/java/org/elasticsearch/index/IndexModule.java` | `getDirectoryFactory` | 按 store 类型选目录工厂 |
| `server/src/main/java/org/elasticsearch/index/store/Store.java` | `StoreDirectory` / `cleanupAndVerify` | 句柄包装链与写锁保护 |
| `server/src/main/java/org/elasticsearch/env/NodeEnvironment.java` | `shardLock` / `InternalShardLock` | 节点内分片独占锁 |
| `server/src/main/java/org/elasticsearch/index/engine/InternalEngine.java` | `createWriter` | 捕获 `LockObtainFailedException` |
| `server/src/main/java/org/elasticsearch/index/shard/RemoveCorruptedShardDataCommand.java` | `WRITE_LOCK_NAME` | 离线工具拿写锁 |
| `server/src/main/java/org/elasticsearch/index/shard/LocalShardSnapshot.java` | `NoLockFactory` | 快照读的无锁路径 |

## 参考

- [Elasticsearch 官方仓库](https://github.com/elastic/elasticsearch)：`FsDirectoryFactory`、`NodeEnvironment`、`Store` 的源码出处。
- [Lucene LockFactory 文档](https://lucene.apache.org/core/9_12_0/core/org/apache/lucene/store/LockFactory.html)：`write.lock` 与各类锁实现的语义。
- [Elasticsearch 存储模块文档](https://www.elastic.co/guide/en/elasticsearch/reference/current/index-modules-store.html)：`index.store.fs.fs_lock` 与 store 类型的说明。

## 与主核 / AI 的关系

主核用页级 latch 管内存、用文件锁管进程间互斥，ES 则把锁按节点/分片/目录三层拆开。五条工程启示：

1. **锁按维度分层。** 进程内用信号量、进程间用文件锁，各管一层——AI 系统的并发控制也应区分线程内与跨进程。
2. **锁语义可配置。** native 崩溃自清理、simple 兼容 NFS，把选择权交给文件系统环境——没有一种锁适合所有部署。
3. **读写意图决定是否上锁。** 只读快照走无锁路径，写操作才拿独占锁——锁粒度越贴合意图，并发度越高。
4. **句柄收在一处包装。** 所有文件句柄从 `StoreDirectory` 出入，功能层可插拔——资源生命周期集中管理，便于加指标与诊断。
5. **诊断信息要带上下文。** `ShardLockObtainFailedException` 带持有者与持有时长，修复工具提示"ES 是否还在跑"——失败信息要告诉用户怎么排查。
