---
project: tdengine
feature: vnode-lifecycle
title: vnode 生命周期与目录装配
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/vnode/src/vnd/vnodeOpen.c
    symbols: [vnodeOpen, vnodeCreate, vnodeStart, vnodeGetPrimaryDir]
  - path: source/dnode/vnode/src/vnd/vnodeCfg.c
    symbols: [vnodeCfgDefault, vnodeCheckCfg, vnodeValidateTableHash]
  - path: source/dnode/vnode/src/vnd/vnodeBufPool.c
    symbols: [vnodeOpenBufPool, vnodeBufPoolRef, vnodeBufPoolUnRef]
  - path: source/dnode/vnode/src/vnd/vnodeTxn.c
    symbols: [vnodeTxnInit, vnodeTxnRebuildFromMeta, vnodeTxnCheckConflict]
  - path: source/dnode/mnode/impl/src/mndVgroup.c
    symbols: [mndAllocVgroup, mndGetAvailableDnode, mndBuildCreateVnodeReq]
  - path: source/dnode/mnode/impl/src/mndDb.c
    symbols: [mndCreateDb, mndSetCreateDbRedoLogs]
---
## 一句话职责

`vnodeOpen` 把一个 vgroup 在某台 dnode 上对应的磁盘目录装配成一个可读写的 `SVnode` 实例：定位主目录、加载配置、打开 TSDB 与 meta 两个子模块、初始化缓冲池与事务环境，最后等两阶段启动完成才对外服务。它不决定数据落在哪个 vgroup（那是 mnode 的 `mndAllocVgroup`），也不定义文件格式与提交语义（那是 tsdb 与 meta 各自的职责）。

## 机制是什么

**vnode 是 TDengine 的数据副本单元，一个 vgroup 在集群里有 N 个副本，每个副本就是一台 dnode 上的一个 vnode 目录。** 目录里装三样东西：`meta/`（元数据 KV，用自研的 tdb 存储）、`tsdb/`（时序数据文件集与内存表）、`wal/`（预写日志）。这个布局决定了 `vnodeOpen` 的装配顺序 —— 先 WAL 后 TSDB 再 meta，因为崩溃恢复要求「日志先能读，才知道数据文件该怎么补」。

**主目录定位是第一个坑。** `vnodeGetPrimaryDir(relPath, diskPrimary, pTfs, buf, bufLen)` 的注释明写了失败模式：`diskPrimary` 在磁盘布局变更（比如某块盘被卸载后重新挂载成不同 id）之后可能是**过期的**。若 `tfsGetDiskPath` 返回 NULL（该盘不在本地），代码会回退到 `tfsGetPrimaryPath`，但**必须打 `vError` 让运维看见**，因为静默切盘会打开一个空目录（表现为数据丢失）或把元数据分叉到错误的盘上。这是全篇最值得记住的一条：**磁盘 id 不是稳定的业务标识，它只是当次挂载顺序的编号**。

**配置校验在开目录之前。** `vnodeCfgDefault` 填默认值（`tsdbCfg.maxRows`、`minRows`、`compression`、页大小、`cacheLast` 相关参数），`vnodeCheckCfg` 检查取值合法，`vnodeValidateTableHash` 校验表哈希桶数是不是 2 的幂 —— 因为后续所有按 table id 取模的定位都依赖这一点。

**缓冲池是引用计数的。** `vnodeOpenBufPool` 打开（或复用）一个按 vnode 维度共享的页缓冲池，`vnodeBufPoolRef` / `vnodeBufPoolUnRef` 做增减计数。多个 vnode 可能指向同一个池（同一块盘上的 vnode 共享），因此关闭时不能直接释放，必须等计数归零。**这个模式与主核的 buffer pool 引用计数完全同源**。

**事务环境在 `vnodeTxnInit` 里建。** 它初始化读视图结构，`vnodeTxnRebuildFromMeta` 从 meta 的已提交状态重建读快照（崩溃恢复时用），`vnodeTxnCheckConflict` 做写冲突检测。**注意：vnode 级事务只解决单副本内的可见性与冲突**，跨副本的一致性靠 mnode 与 WAL 复制，两层职责严格分开。

**创建 vnode 是 mnode 发起的。** `mndAllocVgroup` 决定新 vgroup 的 id 与副本分布，`mndGetAvailableDnode` 挑目标节点（按磁盘余量与已有 vgroup 数打分），`mndBuildCreateVnodeReq` 把决策编成请求下发。dnode 侧收到请求后调 `vnodeCreate` 落目录、`vnodeOpen` 装配。`mndCreateDb` 与 `mndSetCreateDbRedoLogs` 是建库时的批量创建路径 —— 一个库要建多个 vgroup，这些创建动作被打包成一条可重放的 redo log。

**启动分两阶段。** `vnodeStart` 并不在 `vnodeOpen` 返回后就立刻对外服务：它先完成「本地可读」（WAL 重放完、TSDB 文件集加载完、meta 可查），再把状态置为 ready 才会被路由到。这个两阶段设计让「正在恢复的 vnode」不会被写入请求污染。

## 怎么实现的

`vnodeOpen` 的执行顺序是固定的：`vnodeGetPrimaryDir` 定位主目录 → `vnodeCfgDefault` + `vnodeCheckCfg` + `vnodeValidateTableHash` 校验配置 → 打开 WAL → `tsdbOpenFS` 打开数据文件集 → 打开 meta → `vnodeOpenBufPool` 拿到页池 → `vnodeTxnInit` 建事务环境 → `vnodeTxnRebuildFromMeta` 重建读视图。

**WAL 必须最先打开。** 因为 TSDB 的文件集（`current.json` + 多级 STT 文件）可能落后于 WAL 里的最后一条提交 —— 恢复时要靠 WAL 的 `lastVer` 与 TSDB 的 `commitVer` 比对，决定要不要重放。若先打开 TSDB 再打开 WAL，就失去了判断依据。

**meta 在 TSDB 之后打开。** meta 里存的是「有哪些表、表有哪些标签、标签索引在哪」，它是查询的前提但不是数据本身。先 TSDB 后 meta 的顺序保证：即使 meta 打不开，TSDB 的数据文件仍在原位，可以人工介入恢复。

**缓冲池按盘共享而不是按 vnode 私有。** `vnodeOpenBufPool` 的入参是盘标识，同一块盘上的多个 vnode 复用同一个池。这让页缓存的总量可控（按盘配置而不是按 vnode 数乘），代价是单个 vnode 的缓存命中率会被邻居影响 —— 一个热点 vnode 可能把同盘其它 vnode 的页挤出去。

**冲突检测在写入前而不是提交时。** `vnodeTxnCheckConflict` 在拿到写锁之前先检查读视图里有没有冲突的写集，有则直接失败重试。这把「冲突发现」提前到了执行前，避免做无用功；代价是需要维护写集（write set）的哈希表。

**建库的批量创建走 redo log。** `mndSetCreateDbRedoLogs` 把「建库 + 建 N 个 vgroup」的多步操作编成一条事务的 redo 序列，落到 mnode 的 sdb 里。若中途崩溃，重放时按顺序重做，已存在的 vgroup 会被跳过（幂等）。这是 mnode 事务机制的典型用法，与 `mndTransAppendAction` 的 action 队列是同一套。

## 关键取舍

**源码事实：** `vnodeGetPrimaryDir` 在 `tfsGetDiskPath` 返回 NULL 时回退到主盘路径并打 `vError`，注释明确说明静默切盘会导致「打开空目录（数据看似丢失）」；`vnodeCfgDefault` 填 `tsdbCfg.maxRows` / `minRows` / `compression`、页大小、`cacheLast` 相关参数；`vnodeValidateTableHash` 校验表哈希桶数为 2 的幂；`vnodeOpenBufPool` 按盘共享并配 `vnodeBufPoolRef` / `vnodeBufPoolUnRef` 引用计数；`vnodeTxnRebuildFromMeta` 从 meta 已提交状态重建读快照；`mndAllocVgroup` / `mndGetAvailableDnode` / `mndBuildCreateVnodeReq` 是 mnode 侧的三步决策；`mndSetCreateDbRedoLogs` 把建库打包成可重放 redo；`vnodeStart` 有「本地可读」到「对外服务」的两阶段。

**架构推论：**

- **vnode 是「目录即副本」的物理绑定。** 一个 vnode 的全部状态（数据、元数据、日志）都在一个目录下，迁移副本就是搬目录。这让备份、迁移、故障隔离都变得简单，代价是单目录的大小与 inode 数成为容量瓶颈 —— 数据量极大的库会被切成很多 vgroup 来规避。
- **磁盘 id 不是稳定标识，这是分布式存储的普遍陷阱。** 注释里那个「静默切盘会打开空目录」的警告，本质是「位置（locality）被误当成身份（identity）」。同样的错误在主核里表现为「数据文件路径硬编码」，在 k8s 里表现为「PV 与 PVC 的绑定关系被破坏」。**任何靠路径/编号定位数据的系统都要回答：这个编号在什么情况下会变。**
- **两阶段启动是「恢复期不接受写入」的必要实现。** 若 vnode 一打开就对外服务，客户端可能写入一个尚未完成 WAL 重放的 vnode，导致新写的版本号与重放的版本号冲突。两阶段把「能读」「能写」分开，代价是启动时间变长（对大库可能几分钟）。
- **按盘共享缓冲池是「总量可控」优先于「命中率最优」。** 按 vnode 私有池会随 vgroup 数线性增长内存，按盘共享能把内存锁在「盘数 × 每盘配额」。代价是邻居干扰，这在多租户场景下可能导致某个库的热点拖慢同盘其它库。
- **建库走 redo log 而不是直接下发 N 条创建请求。** 前者在崩溃后可重放且幂等（已存在的跳过），后者会产生「建了一半」的不一致状态且无法自动修复。**这是分布式系统的标准做法：任何多步操作必须能被压缩成一条可重放的事务。**
- **配置校验前置到开目录之前。** `vnodeValidateTableHash` 检查 2 的幂、`vnodeCheckCfg` 检查取值范围 —— 若留到运行期，问题会在某个具体的取模运算上以「随机越界」的形式暴露，极难定位。

**而有一处主核明显更强：** 主核 `engine/db/` 的「打开一个数据库」是**单文件 + 单 WAL** 的模型：`db_open` 拿到 pager、加载 catalog、重放 WAL，全部在一个进程、一套 latch 下完成，且 `catalog` 与数据页在同一个 pager 里共用事务边界。TDengine 把一个 vnode 的打开拆成三套独立的存储（`wal/` 的 `SWal`、`tsdb/` 的文件集 + 内存表、`meta/` 的 tdb 环境），三者各有自己的版本号（`lastVer` / `commitVer` / `appliedVer` 与 meta 的提交序列），恢复时要按固定顺序打开并交叉比对。**同一个「这个 vnode 恢复到了哪个状态」的问题，在主核里读 `catalog` 的 `catversion` 加 WAL 末尾，在 TDengine 里要读 WAL 的三个 version 字段、TSDB 的 `current.json`、meta 的提交序列三处并理解它们的偏序关系。** 这是「按数据类型分存储」的必然代价：分得越细，每类的恢复逻辑越独立，但跨类的一致性论证就越复杂。

## 源码落点

- `source/dnode/vnode/src/vnd/vnodeOpen.c` —— 装配入口。`vnodeOpen`（打开已存在的 vnode）、`vnodeCreate`（新建目录）、`vnodeStart`（两阶段启动的第二阶段）、`vnodeGetPrimaryDir`（主目录定位与切盘回退）。
- `source/dnode/vnode/src/vnd/vnodeCfg.c` —— 配置。`vnodeCfgDefault`、`vnodeCheckCfg`、`vnodeValidateTableHash`，以及 `cacheLast` / `cacheLastSize` / `cacheLastShardBits` 这几个 last 缓存相关字段的默认值。
- `source/dnode/vnode/src/vnd/vnodeBufPool.c` —— 页缓冲池。`vnodeOpenBufPool`（按盘打开或复用）、`vnodeBufPoolRef` / `vnodeBufPoolUnRef`（引用计数）。
- `source/dnode/vnode/src/vnd/vnodeTxn.c` —— 单副本事务环境。`vnodeTxnInit`、`vnodeTxnRebuildFromMeta`、`vnodeTxnCheckConflict`。
- `source/dnode/mnode/impl/src/mndVgroup.c` —— vgroup 分配。`mndAllocVgroup`、`mndGetAvailableDnode`、`mndBuildCreateVnodeReq`、`mndProcessBalanceVgroupMsg`。
- `source/dnode/mnode/impl/src/mndDb.c` —— 建库路径。`mndCreateDb`、`mndSetCreateDbRedoLogs`。
- 下游被装配的模块：`source/dnode/vnode/src/tsdb/tsdbFS2.c` 的 `tsdbOpenFS`（数据文件集）、`source/libs/wal/src/walWrite.c` 的 `walAppendLog`（WAL）、`source/dnode/vnode/src/meta/metaCommit.c` 的 `metaBegin`（meta 事务）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 集群与 vnode 架构](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [TDengine 数据模型：超级表与子表](https://docs.tdengine.com/basic-features/data-model/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的 vnode 代表两种「存储单元」定义。对照两者，给 agent 五条工程启示：

1. **先问「存储单元是什么，它的身份靠什么确定」。** 主核是「文件 + catalog 条目」，TDengine 是「vnode 目录 + vgroup id」。**身份与位置必须分离** —— 一旦用路径或磁盘编号当身份，任何布局变更都会变成数据丢失。这是 `vnodeGetPrimaryDir` 那段警告的全部含义。
2. **恢复顺序是正确性的一部分，不是实现细节。** 「先 WAL 再 TSDB 再 meta」的顺序决定了崩溃后能否判断「数据文件落后多少」。主核的 `db_open` 同样有隐含顺序（pager → catalog → WAL 重放），任何改动都要能说出「换顺序会破坏什么」。
3. **共享资源要引用计数，不要共享所有权。** `vnodeBufPoolRef` / `vnodeBufPoolUnRef` 让多 vnode 安全共享一个池。主核若有跨对象共享的资源（如 temp buffer、relation cache），同样必须有显式 ref/unref 而不是裸指针传递。
4. **多步操作必须能压缩成可重放事务。** `mndSetCreateDbRedoLogs` 把「建库 + N 个 vgroup」打包成一条 redo 序列且幂等。主核的 DDL 若涉及多步（建表 + 建索引 + 建约束），同样要能整体重放或整体回滚。
5. **配置校验前置，且校验失败的报错要指向具体字段。** `vnodeValidateTableHash` 若留到运行期，问题会以「随机越界」的形式出现。主核的参数校验应在 `db_connect` 阶段全部做完，并把非法值原样写进错误信息。
