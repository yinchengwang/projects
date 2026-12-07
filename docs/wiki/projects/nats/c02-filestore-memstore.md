---
project: nats
feature: filestore-memstore
title: 文件存储与内存存储后端
page_type: feature
schema_version: 1
refs:
  - path: server/filestore.go
    symbols: [fileStore, StoreMsg, StoreRawMsg, LoadMsg, Compact, deleteFirstMsg]
  - path: server/memstore.go
    symbols: [memStore, StoreMsg, LoadMsg]
---
## 一句话职责

两个存储后端实现同一个 `StreamStore` 接口：`fileStore` 把消息落磁盘（按大小切块的 `.blk` 文件 + 索引文件），`memStore` 放在内存哈希表里。它们只负责「按序号存、按序号取、按序号删」，不负责 stream 语义（去重、限额、复制）。

## 机制是什么

**文件存储按「块」切分，不是一个大文件。** 路径常量写明：`msgDir = "msgs"` 存消息块、`blkScan = "%d.blk"` 是块文件名格式、`indexScan = "%d.idx"` 是索引文件名格式。**切块的收益是「删除旧消息只需删整个块文件」**，不必在文件中间挖洞。

**块头有魔数与版本。** `magic = uint8(22)`、`version = uint8(1)`、`newVersion = uint8(2)`、`hdrLen = 2`。**魔数用于识别「这是 NATS 的块文件」**，版本用于「新格式兼容旧数据」。`newVersion = 2` 说明索引格式演进过一次。

**每条消息的记录头固定 22 字节 + 8 字节校验和。** `msgHdrSize = 22`、`checksumSize = 8`、`emptyRecordLen = msgHdrSize + checksumSize`。**22 + 8 = 30 字节是「空消息」的最小开销** —— 这条常量暴露了「每条消息都有固定成本」，短消息的存储效率因此受限。

**purge 用「目录改名」而非逐个删文件。** `purgeDir = "__msgs__"` 是「临时移动旧目录」的目标、`newMsgDir = "__new_msgs__"` 是「新目录」。**改名是原子的**，比「逐个删几百个块文件」快一个数量级，且崩溃后能通过「检查这两个特殊目录」恢复。

**`fileStore` 有四个定时器/状态字段围绕「老化」。** `ageChk`（过期检查定时器）、`ageChkRun`（是否正在跑）、`ageChkTime`（计划运行时间）、`recovering`（恢复中则不触发定时器）。**`recovering` 这个标志很关键** —— 恢复期间不能触发 TTL 与定时器，否则会「边恢复边删数据」。

**`syncTmr` 与 `syncMu` 管刷盘。** `syncMu` 的注释是 `Serializes background and explicit block syncs` —— **后台定时刷盘与显式刷盘必须串行**，否则两次 `fsync` 同时进行会浪费且可能互相干扰。

**三个 `atomic.Bool` 表达三种刷盘策略。** `syncAlways`（总是同步）、`syncOnFlush`（刷盘时同步，注释写 `True only if SyncAlways and replicas > 1`）、`logBacked`（注释写 `Writes are backed by the stream's Raft log, which relaxes SyncAlways and allows async flush`）。**`logBacked` 是最重要的一条**：若写入已被 raft 日志持久化，本地文件就不必每条 fsync —— **这是「复制即持久」的优化**。

**`bim map[uint32]*msgBlock` 是「块号 → 块」的索引。** 按序号定位时，先用序号算出块号（每块覆盖固定的序号范围），再从 `bim` 取块。**这让「按序号读」是 O(1) 定位而非遍历块列表**。

**`psim *stree.SubjectTree[psi]` 是「按主题索引序号」。** `stree` 是「主题树」，`psi` 大概是「主题 → 序号信息」的结构。**这张表让「按主题查消息」不必扫全部消息** —— 是 JetStream 支持「按主题过滤消费」的基础。

**索引文件与消息文件分离。** `.blk` 是消息内容、`.idx` 是索引。**分离让「重建索引」不必读消息内容**（虽然读内容也行），且索引可以被映射到内存加速查找。

**`memStore` 是简单的哈希表。** `msgs map[uint64]*StoreMsg` —— **序号直接做键**。**简单到几乎没有优化空间**，因为它的定位是「测试与非持久化场景」。

**`memStore` 也要检查限额。** 代码里 `if ms.cfg.MaxBytes > 0 && ms.state.Bytes+memStoreMsgSize(subj, hdr, msg) > uint64(ms.cfg.MaxBytes)` —— **内存存储同样受 `MaxBytes` 限制**，超限要淘汰。

**`Compact` 与 `deleteFirstMsg` 是两个删除粒度。** `Compact(seq)` 是「删除 seq 之前的全部」，`deleteFirstMsg()` 是「删一条」。**两个粒度服务不同场景**：限额淘汰用前者（一次删一批更快），按条删除用后者。

## 怎么实现的

**写入路径**：`StoreMsg(subj, hdr, msg, ttl)` → 判断当前块是否还有空间 → 有则追加，无则新建块 → 写入 22 字节头 + payload + 8 字节校验 → 更新 `state`（消息数、字节数、首末序号）→ 按 `syncAlways` 决定是否立即 fsync。

**`StoreRawMsg` 是 `StoreMsg` 的「指定序号」版本。** 入参多一个 `seq uint64` 与 `discardNewCheck bool`。**用于「从 raft 复制过来的消息」** —— 序号由 leader 定，follower 不能自己分配。

**读取路径**：`LoadMsg(seq, sm)` → 用 `seq / 每块容量` 算块号 → `bim[块号]` 取块 → 在块内按索引定位 → 返回消息。**两次定位（块 + 块内）而不是遍历**。

**块内定位靠「索引条目」。** `.idx` 文件存「序号 → 块内偏移」的映射。**若索引缺失或损坏，可以顺序扫块重建**（因为每条记录有固定头 + 长度字段）。

**删除路径**：`deleteFirstMsg()` 删一条（改索引，不改消息文件），`Compact(seq)` 删一批（可能整个块文件删除）。**注意块文件的删除是「整个文件删」**，所以「删除首条消息」只改索引，块文件仍在（`msgBlock.rfseq` 字段注释说 `Can be below first, since removing the first message doesn't rewrite the block`）。

**`rfseq` 字段记录了「磁盘上仍存在的最老序号」。** 注释原文：`Lowest sequence of a message still stored on disk, or zero if unknown. Can be below first, since removing the first message doesn't rewrite the block`。**这个字段区分「逻辑上已删除」与「物理上已消失」** —— 逻辑删除只改索引，物理删除才删块。

**加密是块级可选的。** `aek cipher.AEAD`（AEAD 加密）、`bek cipher.Stream`（流加密）、`seed` / `nonce` 字段。**支持两种加密模式**（`ChaCha` / `AES`，见 `StoreCipher` 枚举）。**加密在块级而非消息级，减少每消息的加密开销**。

**压缩是块级可选的。** `StoreCompression` 枚举有 `NoCompression` 与 `S2Compression`。**S2 是 Google 的 Snappy 后继**，压缩比与速度平衡较好。**块级压缩意味着「读一块要解压整块」**，但块的读放大可接受。

**权限位是保守的。** `defaultDirPerms = os.FileMode(0700)`、`defaultFilePerms = os.FileMode(0600)` —— **目录仅属主可访问，文件仅属主可读写**。这是安全默认值的好例子。

**临时目录用于「压缩时的暂存」。** `newScan = "%d.new"` 是「已压缩但未替换的块」的命名。**替换是「写新文件 → 原子改名 → 删旧文件」**，崩溃后能通过「存在 `.new` 文件」判断需要清理。

## 关键取舍

**源码事实：** `magic = 22` / `version = 1` / `newVersion = 2` / `hdrLen = 2`；`msgHdrSize = 22`、`checksumSize = 8`、`emptyRecordLen = 30`；`msgDir = "msgs"`、`purgeDir = "__msgs__"`、`newMsgDir = "__new_msgs__"`、`blkScan = "%d.blk"`、`indexScan = "%d.idx"`；`syncAlways` / `syncOnFlush` / `logBacked` 三个 atomic 布尔；`msgBlock.rfseq` 注释「Can be below first, since removing the first message doesn't rewrite the block」；`defaultDirPerms = 0700`、`defaultFilePerms = 0600`；`StoreCipher` 有 ChaCha/AES/NoCipher，`StoreCompression` 有 NoCompression/S2Compression；`memStore.msgs map[uint64]*StoreMsg` 且同样受 `MaxBytes` 限制。

**架构推论：**

- **按块切分是「日志型存储」的标准做法，让删除变廉价。** 一个 1GB 的流 vs 一个 1GB 的单文件：前者删旧数据是「删几个文件」，后者要「重写整个文件」。**代价是「块内删除」不释放空间**（`rfseq` 的存在就是为此）。
- **`logBacked` 是「复制即持久」的核心优化。** 若消息已被 raft 日志持久化到多数派，本地文件不必每条 fsync —— 崩溃后从 raft 日志重放即可。**这把「多次 fsync」降到「一次 raft 复制」**，是集群模式吞吐高的关键。
- **22 字节头 + 8 字节校验的固定开销，让短消息存储效率低。** 一条 10 字节的消息实际占 40 字节（4 倍放大）。**这是「保留序号、时间戳、主题等元信息」的必然成本**，也解释了为什么 NATS 建议「消息不宜过小」。
- **purge 用目录改名是「原子且快」的技巧。** 逐文件删几百个文件要几秒，改名是微秒级。**代价是「旧目录要等确认后才真正删」**，需要额外的清理逻辑与崩溃恢复判断。
- **三个 atomic 布尔的分工体现了「刷盘策略的层次」。** `syncAlways` 是用户配置，`syncOnFlush` 是「复制数 > 1 时」的推导，`logBacked` 是「有 raft 时」的放宽。**三者叠加形成最终行为**，这种「层层放宽」的设计避免了「一个布尔表达所有情况」。
- **索引与消息分离，让「按序号读」是两次定位而非一次遍历。** 代价是「两处状态要同步」（写消息时要更新索引），且「索引损坏需要重建」。
- **`recovering` 标志防「恢复期间触发定时器」是很实在的防御。** 若恢复时 TTL 定时器触发，可能删掉「还没来得及加载」的消息。**这类「初始化期间抑制后台动作」的标志在主核的启动流程里同样必要**。
- **`memStore` 简单到几乎无优化，是「明确边界」的好例子。** 它的定位是「测试与非持久化」，不需要复杂逻辑。**很多项目的错误是「把测试用的实现也做得很复杂」**。

**而有一处主核明显更强：** 主核 `engine/db/` 的存储是**页 + B+ 树 + 统一的 buffer pool**：数据页按固定大小（`BLCKSZ`）切分，B+ 树索引给出「某行在某页某槽」，buffer pool 统一缓存。NATS 的 `fileStore` 要自己管：块文件切分、索引文件、三种刷盘策略、加密、压缩、purge 的特殊目录、`rfseq` 的「逻辑删除 vs 物理删除」。**同一个「把数据存下来再按标识取回」的需求，在主核里是「buffer pool + B+ 树」两层抽象，在 NATS 里是「块文件 + 索引 + 刷盘策略 + 加密压缩」四层叠加。** 主核之所以简单，是因为它只服务「随机读写 + 事务」一种模式；NATS 之所以复杂，是因为它要同时支持「顺序追加（消息）」「按序号读（消费）」「按主题过滤（订阅）」「集群复制（raft）」「加密压缩（安全与成本）」五种需求叠在同一个存储上。

## 源码落点

- `server/filestore.go` —— 文件存储。`fileStore`（结构定义，含 `syncAlways` / `syncOnFlush` / `logBacked` / `ageChk*` / `bim` / `psim`）、`StoreMsg`（追加）、`StoreRawMsg`（指定序号追加，用于复制）、`LoadMsg`（按序号读）、`Compact`（批量删）、`deleteFirstMsg`（删一条）、`msgBlock`（块结构，含 `rfseq`）、`msgHdrSize = 22` / `checksumSize = 8` / `emptyRecordLen = 30`、`magic = 22` / `version = 1` / `newVersion = 2`、路径常量（`msgDir` / `purgeDir` / `newMsgDir` / `blkScan` / `indexScan` / `newScan`）、`defaultDirPerms = 0700` / `defaultFilePerms = 0600`、`StoreCipher`（ChaCha/AES/NoCipher）、`StoreCompression`（NoCompression/S2Compression）。
- `server/memstore.go` —— 内存存储。`memStore`（`msgs map[uint64]*StoreMsg`）、`StoreMsg`、`LoadMsg`，以及 `MaxBytes` 限额检查。
- 接口定义：`StreamStore`（两个后端的共同契约，在 `stream.go` 或独立文件中）。

## 参考

- [NATS 官方文档](https://docs.nats.io/)
- [JetStream 存储](https://docs.nats.io/nats-concepts/jetstream/streams)
- [NATS Server GitHub 仓库](https://github.com/nats-io/nats-server)
- [JetStream 加密与压缩](https://docs.nats.io/running-a-nats-service/configuration)

## 与主核 / AI 的关系

主核 `engine/db/` 与 NATS 的存储后端代表两种「落盘」组织。对照两者，给 agent 五条工程启示：

1. **先问「删除是按条还是按块」。** 主核按条（标记删除 + vacuum 回收），NATS 按块（删整个文件）。**按块删除廉价但不精确**（块内单条删除不释放空间）。选哪个取决于「删除模式」（顺序淘汰 vs 随机删）。
2. **「复制即持久」能省掉本地 fsync。** `logBacked` 让集群模式下不必每条 fsync。**主核若有同步备机，同样可以放宽本地刷盘策略**。
3. **固定头开销决定最小消息成本。** 22 + 8 = 30 字节意味着短消息有 4 倍放大。**主核的行头开销（tuple header 23 字节 + 对齐）同理**，小行存储效率受限。
4. **原子改名是「批量操作」的通用加速手段。** purge 用目录改名而非逐文件删。**主核的 `VACUUM FULL` 用「写新文件 + 改名」替换旧表文件，同一技巧**。
5. **初始化期间要抑制后台动作。** `recovering` 标志防「边恢复边删数据」。**主核的崩溃恢复期间同样必须抑制 autovacuum、checkpoint 等后台任务**。
