---
project: tdengine
feature: mnode-transaction
title: mnode 元数据事务与 sdb 落盘
page_type: feature
schema_version: 1
refs:
  - path: source/dnode/mnode/impl/src/mndTrans.c
    symbols: [mndTransAppendAction, mndTransExecuteRedoLogs, mndTransExecuteUndoLogs, mndTransPerformCommitStage]
  - path: source/dnode/mnode/impl/inc/mndDef.h
    symbols: [ETrnStage, TRN_STAGE_PREPARE, TRN_STAGE_COMMIT_ACTION]
  - path: source/dnode/mnode/sdb/src/sdb.c
    symbols: [sdbInit, sdbSetApplyInfo, sdbGetCommitInfo]
  - path: source/dnode/mnode/impl/src/mndVgroup.c
    symbols: [mndProcessBalanceVgroupMsg, mndGetVgroupEpset, mndReleaseVgroup]
  - path: source/dnode/mnode/impl/src/mndCluster.c
    symbols: [mndCreateDefaultCluster, mndGetClusterUpTime, mndRestoreClusterId]
---
## 一句话职责

mnode 的事务层把一条 DDL（建库、建表、删表、vgroup 迁移）拆成「多个可独立重做/回滚的 action」，按阶段执行并落进 sdb。它保证的是**元数据变更的原子性与崩溃可恢复性**：要么整条 DDL 生效，要么完全没生效。它不涉及 vnode 内的数据提交，也不参与查询执行。

## 机制是什么

**事务 = action 队列 + 阶段状态机。** 每个事务维护一个 `SArray` 形式的 action 列表，每个 action 是一个函数指针加参数（「在 sdb 里插一条记录」「给某个 vnode 发消息」「更新内存里的哈希表」）。`ETrnStage` 定义了阶段枚举，核心两个是 `TRN_STAGE_PREPARE`（准备，可回滚）与 `TRN_STAGE_COMMIT_ACTION`（已提交，只能前进）。

**redo 与 undo 成对存在。** `mndTransAppendAction` 每追加一个 action，同时登记它的 redo 与 undo 两种执行方式。崩溃恢复时：若事务在 `PREPARE` 阶段崩，执行 undo（回滚）；若已进入 `COMMIT_ACTION`，执行 redo（补完）。**这个「先写意图、再执行、按阶段选择重做或回滚」的模型与经典 WAL 的两阶段提交同源**，只是它的「日志」就是 sdb 里的 action 记录本身。

**sdb 是 mnode 的持久化 KV，也是事务的日志载体。** `sdbInit` 打开 sdb 环境，`sdbSetApplyInfo` 写入「本事务应用到哪一步」，`sdbGetCommitInfo` 读出这些信息用于恢复。**关键点：事务的进度不是存在独立日志文件里，而是存在 sdb 自身的特殊 key 里** —— 这让「读进度」与「读数据」在同一个存储引擎内，恢复时一次扫描就能定位所有未完成事务。

**action 的类型决定了它能否重复执行。** 幂等 action（「确保某个 sdb key 的值为 X」）可以安全重做多次；非幂等 action（「给 vnode 发一条创建消息」）必须靠阶段标记保证只执行一次。`mndTransPerformCommitStage` 就是做这个切换的：进入 `COMMIT_ACTION` 后，后续重放只走 redo 不走 undo。

**vgroup 相关的 DDL 是这套机制最重的使用者。** `mndProcessBalanceVgroupMsg` 处理负载均衡请求（把某个 vgroup 从 A 节点迁到 B 节点），`mndGetVgroupEpset` 取当前副本集，`mndReleaseVgroup` 释放旧副本。一次迁移涉及「新节点建 vnode」「旧节点删 vnode」「更新路由表」三个 action，必须整体成功或整体回滚 —— 否则会出现「两个节点都认为自己是副本」的分裂状态。

**集群级初始化也走事务。** `mndCreateDefaultCluster` 建默认集群记录，`mndRestoreClusterId` 从 sdb 恢复集群 id（若丢失会重新生成，但这意味着集群身份变了），`mndGetClusterUpTime` 只是读统计。**集群 id 是全局唯一标识，一旦重生成，其它节点的握手全部失败** —— 这也是为什么它必须在事务里落盘而不是缓存在内存。

## 怎么实现的

一次 DDL 的完整路径：mnode 收到请求 → 创建 `SMTrans` 对象 → 逐个子步骤调 `mndTransAppendAction` 追加 action（同时登记 redo/undo）→ 事务进入 `TRN_STAGE_PREPARE` → 顺序执行各 action 的 prepare 部分 → 全部成功则通过 `sdbSetApplyInfo` 把阶段推进到 `COMMIT_ACTION` 并落盘 → 执行 commit 部分 → 清理。

**「阶段推进」是一次持久化写，就是提交点。** 从 `PREPARE` 到 `COMMIT_ACTION` 的那次 sdb 写入是原子性的分界线：写成功之前崩溃，恢复时看到的是 `PREPARE`，走 undo；写成功之后崩溃，恢复时看到 `COMMIT_ACTION`，走 redo。**这与数据库的「commit record 落盘即提交」是同一个原理**，只不过这里的 commit record 是 sdb 里的一条特殊记录。

**`mndTransExecuteRedoLogs` 与 `mndTransExecuteUndoLogs` 是恢复时调用的两个入口。** 它们在 mnode 启动时被逐个未完成事务调用。redo 按 action 顺序正向执行，undo 按**逆序**执行（因为「建表然后建索引」的回滚必须「先删索引再删表」）。**这个逆序是 undo 正确性的必要条件**，也是最容易被忽略的点。

**action 执行失败会中止后续并触发回滚。** `mndTransPerformCommitStage` 内的执行循环一旦某个 action 返回错误，就停止执行剩余 action 并进入回滚路径。**但有一个例外**：若已进入 `COMMIT_ACTION` 阶段，失败只能重试而不能回滚 —— 因为 redo 语义要求「最终成功」，此时只能把错误上报让运维介入。

**sdb 的 `SDbRaw` 与普通 key 混存。** 事务进度记录与业务数据（集群、数据库、vgroup、用户等）都在同一个 sdb 环境里，用不同的 key 前缀区分。这在恢复时很方便（一次扫描拿到全部未完成事务），但也意味着**事务进度与业务数据的写入必须在同一个 sdb 事务里**，否则进度推进了但数据没落地。

**`mndGetClusterUpTime` 与 `mndRestoreClusterId` 的分工是「可失 vs 不可失」。** 启动时间丢了无所谓（下次启动重新算），集群 id 丢了就是灾难。**同一个模块里同时存在「可恢复的统计量」与「不可恢复的身份」，这正是需要在代码层明确区分的**。

## 关键取舍

**源码事实：** `mndTransAppendAction` 每追加一个 action 同时登记 redo 与 undo；`ETrnStage` 有 `TRN_STAGE_PREPARE` 与 `TRN_STAGE_COMMIT_ACTION` 两个核心阶段；`mndTransExecuteRedoLogs` 正向执行、`mndTransExecuteUndoLogs` 逆序执行；`sdbSetApplyInfo` / `sdbGetCommitInfo` 把事务进度存进 sdb 自身的特殊 key；`mndTransPerformCommitStage` 是阶段切换与 action 执行的入口；vgroup 迁移涉及 `mndProcessBalanceVgroupMsg` / `mndGetVgroupEpset` / `mndReleaseVgroup` 三个 action；`mndRestoreClusterId` 丢失时会重新生成集群 id。

**架构推论：**

- **mnode 事务是「用 sdb 当 WAL」的实现，省掉了独立日志但耦合了存储。** 经典做法是「独立 WAL 记 action 意图 + 数据存储存结果」，两套存储各自优化；这里把两者合成一套，好处是恢复时不用交叉比对，坏处是**任何 sdb 的 bug 会同时影响业务数据与事务恢复** —— 没有隔离层。
- **redo/undo 成对登记意味着每个 action 必须写两份逻辑。** 这是「精确回滚」的代价，也是对开发者的强约束：写一个 action 就必须想清楚怎么撤销它。相比之下，「只写 redo + 幂等重放」的模型（如某些日志系统）只需一份逻辑，但要求所有操作都幂等，对「发消息」「删文件」这类非幂等操作不成立。
- **阶段推进的那次 sdb 写就是提交点，这与数据库的 commit record 完全同构。** 理解这一点后，「为什么崩溃后能判断该 redo 还是 undo」就不再是魔法：只看阶段字段的值就够了。
- **undo 必须逆序，因为 action 之间存在依赖。** 「建表 → 建索引」的逆序是「删索引 → 删表」；如果正序 undo 会先删表，此时索引还引用着已删除的表。**这个顺序依赖没有任何机制强制检查**，完全靠开发者理解 —— 是最容易引入 bug 的地方。
- **进入 `COMMIT_ACTION` 后不能回滚，只能重试。** 这是 redo 语义的必然结果：一旦「承诺提交」，就必须保证最终成功。代价是这类失败（比如目标节点永久下线）需要人工介入，无法自动收敛。
- **集群 id 这类「不可恢复的身份」与「可恢复的统计量」共处一个模块。** `mndRestoreClusterId` 丢失时重新生成会导致全集群握手失败，而 `mndGetClusterUpTime` 丢失毫无影响。**两者在代码形态上差异不大，但故障后果差了两个数量级** —— 这是最需要注释区分的地方。

**而有一处主核明显更强：** 主核 `engine/db/` 的事务是**数据事务**：`txn/` 里的 xid、`mvcc_visible` 的可见性判定、WAL 的 `wal_append_xid` 全部围绕「数据页的变更」构建，且 catalog 变更与数据变更共用同一个事务边界 —— 一次 `CREATE TABLE` 与随后的 `INSERT` 在同一个事务里可见性一致。TDengine 的 mnode 事务只管**元数据**，vnode 的数据写入完全独立、走另一套 WAL（`walAppendLog` 的 `lastVer` / `commitVer`）。**这意味着「表已建好」与「表能写数据」之间存在窗口**：mnode 事务提交后，vnode 可能还没完成 vgroup 分配和目录创建。主核因为没有这个分裂，DDL 与 DML 的原子性天然成立；TDengine 则必须在客户端侧处理「元数据已可见但数据面未就绪」的临时错误。这是「元数据与数据分属不同节点」的分布式架构必然引入的复杂性。

## 源码落点

- `source/dnode/mnode/impl/src/mndTrans.c` —— 事务主体。`mndTransAppendAction`（追加 action 并登记 redo/undo）、`mndTransExecuteRedoLogs`（正向重做）、`mndTransExecuteUndoLogs`（逆序回滚）、`mndTransPerformCommitStage`（阶段切换与执行）。
- `source/dnode/mnode/impl/inc/mndDef.h` —— 类型定义。`ETrnStage` 枚举、`TRN_STAGE_PREPARE`、`TRN_STAGE_COMMIT_ACTION`。
- `source/dnode/mnode/sdb/src/sdb.c` —— sdb 存储。`sdbInit`、`sdbSetApplyInfo`（写进度）、`sdbGetCommitInfo`（读进度）。
- `source/dnode/mnode/impl/src/mndVgroup.c` —— vgroup 相关 action。`mndProcessBalanceVgroupMsg`、`mndGetVgroupEpset`、`mndReleaseVgroup`。
- `source/dnode/mnode/impl/src/mndCluster.c` —— 集群身份。`mndCreateDefaultCluster`、`mndGetClusterUpTime`、`mndRestoreClusterId`。
- 上游调用方的典型路径：`source/dnode/mnode/impl/src/mndDb.c` 的 `mndCreateDb` / `mndSetCreateDbRedoLogs`（建库）、`mndStb.c` 的 `mndProcessCreateStbReq`（建超级表）。

## 参考

- [TDengine 官方文档](https://docs.tdengine.com/)
- [TDengine 集群管理：mnode 与 vnode](https://docs.tdengine.com/tdinternal/arch/)
- [TDengine GitHub 仓库](https://github.com/taosdata/TDengine)
- [TDengine 数据复制与高可用](https://docs.tdengine.com/deployment/)

## 与主核 / AI 的关系

主核 `engine/db/` 与 TDengine 的 mnode 事务代表两种「原子性边界」定义。对照两者，给 agent 五条工程启示：

1. **先问「这个事务保护的是元数据还是数据，还是两者」。** 主核的 `txn/` 同时保护 catalog 与数据页；TDengine 的 mnode 事务只管元数据，数据写入走 vnode 的另一套 WAL。**边界不同，能提供的保证就不同** —— 前者能保证「建表与插入原子」，后者只能保证「建表原子」。agent 读事务代码时，第一件该确认的就是这个边界。
2. **redo/undo 成对登记是精确回滚的代价。** 每写一个 action 就要想清楚怎么撤销它，且 undo 必须逆序。主核若引入任何「多步操作」，同样需要成对的补偿逻辑，否则「做了一半」无法收拾。
3. **「阶段推进即提交点」是最简洁的提交模型。** sdb 里那次阶段写入就是分界线。主核的 `wal_append_xid` 落盘同样是提交点 —— 理解这两者的同构性，就能理解为什么「崩溃后能判断该 redo 还是 undo」。
4. **不可恢复的身份必须显式标注。** `mndRestoreClusterId` 丢失即重生成会导致全集群握手失败，而 `mndGetClusterUpTime` 丢失毫无影响。主核若有类似的「身份类」持久数据（如 `catversion`、数据库 oid），必须在定义处标注「丢失即灾难」。
5. **跨存储的一致性需要交叉验证。** TDengine 靠「WAL 的三个 version + TSDB 的 current.json + meta 的提交序列」三方比对判断恢复状态。主核若也分多个存储（pager / WAL / catalog），恢复逻辑必须显式定义「三者不一致时以谁为准」。
