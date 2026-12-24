---
project: lancedb
feature: prune-old-versions
title: prune 旧版本清理
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/optimize.rs
    symbols: [OptimizeAction, OptimizeStats, execute_optimize, cleanup_old_versions, cleanup_old_versions_before, test_optimize_prune_versions, test_optimize_prune_retains_tagged_versions]
  - path: rust/lancedb/src/table/cleanup.rs
    symbols: [CleanupOptions, CleanupResult, CleanupPlan, CleanupResultWire, cleanup_result_distinguishes_known_zero_unknown_and_invalid]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [explain_cleanup, cleanup_async, optimize]
  - path: rust/lancedb/src/remote/table/cleanup.rs
    symbols: [statement, plan, map_error, cleanup_statement_preserves_inheritance_zero_and_quoting, cleanup_compatibility_preserves_permissions_and_transport_errors]
  - path: rust/lancedb/src/table/freshness.rs
    symbols: [prune_sidecars, SIDECAR_UNVERIFIED_THRESHOLD_DAYS, SIDECAR_DIR, referenced_digests, sidecar_path]
  - path: rust/lancedb/src/table.rs
    symbols: [optimize, optimize_prune_before, optimize_full, optimize_full_with_overrides, cleanup_async, explain_cleanup]
  - path: python/python/lancedb/table.py
    symbols: [cleanup_old_versions, optimize, explain_cleanup, cleanup_async, _optimize_cleanup_since_ms]
  - path: python/python/lancedb/remote/table.py
    symbols: [cleanup_old_versions, explain_cleanup, cleanup_async, optimize]
  - path: python/src/table.rs
    symbols: [cleanup_async, explain_cleanup, optimize]
---

# prune 旧版本清理

## 先讲个场景

一张知识库表每天追加或更新文档。用户误删一批资料之后，管理员可以签出过去的版本，找回删除前的行。这靠的是旧版本仍然引用原来的分片，而不是备份了每条修改语句。当表的生命周期越来越长，一部分早已过期的旧版本一直留着原来的数据文件，即使当前版本已经不再读取，那些文件也仍然占着存储。`prune` 解决的正是这段历史占用的取舍：把较老的版本从表中清理，顺带释放只有这些版本还在引用的对象。

判断是否能回收，不能只看一条记录或一份文件有多大。表可以把分片带进新版本，即使内容的行没变，引用它的对象也没有从最新 manifest 消失；另一位处理任务的清理或分支状态，有时也会改变保留原因。下文以本地 LanceDB 的入口为主，标清实际进入依赖的删除边界和本仓额外清理的那一部分。

## 一句话职责

本地 `OptimizeAction::Prune` 把年龄条件、未认证对象的宽松删除设置和标签冲突策略交给 Lance 的版本清理，再把同一数据集交给本仓的 `prune_sidecars` 清扫未被任何保留版本引用的计算列签名文件。远端表的对应语义分为 `cleanup_async` 与 `explain_cleanup`：前者提交 `VACUUM` 作业，后者用只读查询解释预计清理计划。版本和文件到底能删哪些，由内核的引用分析决定；本仓负责入口选择、策略传递、外部伴随文件与结果解释，并不重做整个垃圾回收器。

## 机制是什么

### 越老越先被考虑，但不是“所有非最新都可删”

称一个版本超龄，只是使它成为淘汰的候选。过去几小时刚写入的最新版本，即便把年龄设为零，也要保留。被钉住的版本同样不能因为旧而消失。合理理解清理问题是：哪些固定版本和文件仍在为当前版本、后续保留的历史或其他当前有效引用服务？先有这层保护，再把年龄阈值用于可删部分。用“所有比最新小的版本号全部删除”来近似，容易误判稀疏版本号或长期保留的检查点。

本地核心清理调用由 `cleanup_old_versions` 负责，并将清理结果放在 `OptimizeStats.prune`；远端清理还会在结果里明示解析到的保留时长和统计完整性。远端 non-null 的统计并不总代表真实磁盘释放，源码还保留了服务端估算口径与上传中的候选文件检查。

### 阈值之外还有保护期

`older_than` 回答操作者愿意放弃多老的回溯历史；`delete_unverified` 决定读取内核时，是否放宽对未经版本引用验证对象的保护。后者默认保护近七天的新对象，是避免删掉“已经写出文件，但还没提交引用”的并发事务产物。按年龄清掉早已过期的版本不代表可以顺手删掉刚出现且不能被现存版本认证的碎片。另一种清理入口 `cleanup_old_versions_before` 使用绝对截止时间，本地几种条件不是一条把文件年龄、提交年龄和版本数量混算的规则。

## 数据结构长什么样

### 清理输入与本地结果

| 对象 | 可核对字段或内容 | 在清理中的意义 |
|---|---|---|
| `OptimizeAction::Prune` | `older_than`、`delete_unverified`、`error_if_tagged_old_versions` | 选区入口、使用时间窗、是否对标签冲突报错分别表达 |
| `CleanupOptions` | `min_age_seconds: Option<u64>` | 远端单次清理，`None` 继承所选的表或分支策略，零是明确值 |
| Lance 的 `RemovalStats` | `bytes_removed`、`old_versions` | 本地 `OptimizeStats.prune` 承载的统计项；回收字节只描述这个内部清理返回的数量 |
| `CleanupResult` | `failed_deletes`、`format_version`、`min_age_seconds`、`statistics_complete`、`old_versions`、`bytes_removed` | 远端作业终态跨序列化回传，未知统计可为 `None` |

`CleanupResultWire` 接收同形字段，再由 `TryFrom` 检查一致性。当前 `format_version` 为 1。若 `statistics_complete` 为真，两项删除计数必须都为 Some；若为假，版本数、字节数和失败删除数都不能给确定数字。`failed_deletes` 的含义是清理行动中测得的失败删除对象数，语句注释说其他删除仍然已提交，所以失败对象数可以为 Some 而整体计数又不完整。已知零、未知与非法的组合不能转换成一样的零。

#### 两个签名槽与一份签名文件

一个计算列字段并不只挂着一个可能指向磁盘的标记。`SOURCE_SIGNATURE_META_KEY` 说明已发布来源的摘要，`PENDING_FILL_SIGNATURE_META_KEY` 则还可能指出正在填充待用的版本。这两个键均先在字段的 `metadata` 字典里查找字符串值，再用 `SIDECAR_REF` 前缀识别；只有具备此前缀的值才作为摘要放进集合，不是把任意元数据都当成文件路径。磁盘上对应的对象由 `sidecar_path` 在 `_computed` 下形成 `<digest>.sig`。因此字段散布于多个 schema、甚至多个同名字段分支时，保护的依据是每个字段自己保存的签名，而不是只查当前默认列。回收端 `referenced_digests` 会把所有命中项的摘要合并，随后才决定某个文件是否仍然有人用。

三张表描述不同时刻、不同统计对象，不能拿来直接相加：`CleanupResult` 是远端任务回传的版本回收与失败删除统计，`CleanupPlan` 是查询快照的估算，`prune_sidecars` 返回的是本次实际删除伴随文件数。远端计划里的 `bytes_to_remove` 也仅是计划层面的估算，不自动等于服务结束后云账号账单中的差额。表中“未知”并非清理失败数的否定，而是服务没有足够统计信心把它表示为确定值。实际核对存储时可用对象版本、保留引用和清理审计记录互相印证，不能从表格字段是否存在推测回收已经发生。

### 只读预览不是任务快照

`CleanupPlan` 是一个有版本的估算，包含 `source_version`、`min_age_seconds`、`cutoff_millis`、`versions_to_remove` 与 `bytes_to_remove`。它只有计划数字而不是一份已预约删除清单。`cleanup_plan` 的计划字段不承诺重放。远端 `explain_cleanup` 发的是只读解释查询，返回的这些编码再本地解析；没有提交可用执行作业，更不可能在查看计划后再凭空占住待删对象。辅助清扫也不计入这个版本删除估计。

### 跟踪不到全部引用的伴随文件

`prune_sidecars` 不放从 Lance 的数据目录随便找出的未知文件。它只读取本仓计算列机制用的 `_computed` 目录内、以 `.sig` 结尾的伴随文件；名称实质是签名的摘要，对应字段中保存的 `SIDECAR_REF`。收集引用时，它列每个保留版本的 schema 字段，并查 `SOURCE_SIGNATURE_META_KEY`、`PENDING_FILL_SIGNATURE_META_KEY`；随后遍历主线和已知分支的版本，将摘要放入共享集合。引用可跨分支也跨版本，只算当前可搜到的行会漏保护。

## 怎么实现的

### 1. 本地一次动作只处理清理

`execute_optimize` 的 Prune 分支把传入时长交给 `cleanup_old_versions`，缺省为七天；它返回只带 `prune` 的 `OptimizeStats`。All 则是先压缩、再清理、再优化索引；全套调用并不把三步合并提交。若单独删历史，不应假设每次都要先跑同一套全表整理。只清理的测试在内存表中建表并追加几次后指定零年龄与 `delete_unverified` 为真，检查删过五个旧版本同时仍能取到六十四条有效行，这演示了删版本不是删当前有效记录。

实际删除包在 `NativeTable` 的数据集管理下，入口先 `ensure_mutable`。持久远端历史句柄不拿来改本地。传入直接的时长入口调用 `Dataset::cleanup_old_versions`，交给 Lance 决定版本与共享文件引用；本仓不把一条删除 SQL 或 `delete_file` 结果当作 Lance 版本的真值。

### 2. 两个独立入口能选择绝对时间线

`cleanup_old_versions_before` 面向绑定提供绝对时间；它用 `CleanupPolicyBuilder::before_timestamp`，有设置再追加未认证文件策略和标签报错策略，交给 `dataset.cleanup_with_policy`。两个入口都把最后一项未指定视为不报错；这符合 `OptimizeAction::Prune` 注释解释的 LanceDB 包装层选择：一旦有旧标签，默认保留，并继续其他步骤。按秒数的远端保留时间则是另一个协议，断点等数值校验由对应实现完成。

绝对截止时间适合管理员确定了某个文本时间点之后的历史不再需要；相对年龄适合常规调度，每次按期判断。不要让业务通过反复微调浮点小时冒充一个确定提交时间记录，尤其当版本号与提交时间本来不同。本地两个入口中的年龄含义可以这样对照，远端 `min_age_seconds` 的继承和服务端执行由服务端负责。

### 3. 内核拿到三类策略，文件引用由其解决

年龄资格由 `older_than` 或绝对截止决定。`delete_unverified` 控制未经核验对象；标签策略主要影响旧标签版本。Lance 的 `cleanup_old_versions` 返回 `RemovalStats`；清理还须留意当前、钉住和其它引用对文件的共同保护。因为 Lance 实现不在本仓，哪些内存索引、事务缓存或底层流作锚点、各操作怎样比较对象年龄，都不能从本页导入列表单独推断。

数据文件的物理回收依赖最后引用消失。如果旧版本存在，即便最新版本已写出新副本，原先的对象也未必可以删除。反过来，若一个 manifest 不再存在，它用过的某些文件仍可能被另一个保留版本共享。故这里不按版本逐个删除文件也按文件逐个猜测版本，而是把需要保留的整个引用图交给内核。本仓只保证自己会先问哪个入口，然后走哪套发布规则。

### 4. 标签默认保，显式冲突可以抬闸

`error_if_tagged_old_versions=true` 是让旧标签触发错误，识别的目标不是悄悄删掉标签。本仓包装在显式策略与默认策略之间做了选择，默认给依赖 `false`，避免因某条过龄标签导致 `optimize` 在清理一步中断，使下游索引步骤没有被调用。

`test_optimize_prune_retains_tagged_versions` 对版本 1 设置标签，之后又提交数版。把年龄设为零且更宽松删除未核验对象，出现超龄标签时显式要求报错会返回错误，表仍保留四个版本；默认运行时删掉两个无标签旧版，保留标签和最新版本。测试最后检出该标签取得原来的十行，说明保护覆盖的是引用和它所需的文件，而不仅是标签表这一条登记。原生默认继续处理非标签候选，与远端专门的清理服务并不因此共享同一调度权。

### 5. `optimize` 仍可能不调用远端清理

在原生表绑定中，清理参数进入 `optimize_full`，压缩后依年龄或截止条件清理，再对原生表调用索引优化。远端表支持的仍是提交压缩任务；携带清理时窗口或显式更宽松的未认证删除参数，会在上游校验返回 `NotSupported`，不会先假装提交一个成功 returned-zero 清理。若只调用没有清理条件的普通包装，可能仅压缩并返回默认的空清理标记，Tag、实际状态以有结果的专门的 `cleanup_async` 为准。

Python 远端 `Table.cleanup_old_versions` 是历史兼容入口，文档注明 zero no-op，见警告告诉用户改用专门清理；不能因为函数存在就以为它发出了 `VACUUM`。Python 本地旧入口则调用底层 Lance 清理，源码将调用标为弃用并建议 `optimize`。这些区别说明同样方法名在不同表类型的动作，比常看 Rust enum 或服务能力矩阵。

### 6. 远端提交由明确的协议描述

`RemoteTable::cleanup_async` 先验证可变，再生成 `VACUUM <table>`，有分支或年龄时追加 `WITH` 项目；需要 Flight SQL 和 VACUUM 能力。绑定 `CleanupOptions::new` 能产生空覆盖，`min_age_seconds(0)` 则把 Some(0) 原样放进语句。零是有意义的清理请求，不被当缺省去继承很长的保留期。

提交只走 SQL 通道，之后用 `JobReceipt::Cleanup` 封装受理状态。需要拿到稳定可追踪的 `Job<CleanupResult>`，后台超时或取消不会自动撤销。源码注释强调不得重放含糊的受理响应；能换进度、想暂停工作与想逆转已删文件是不同的操作。远端执行还需要表 Ownership 与父目录 Usage 权限，服务端不会靠客户端假装正常成功扩展权限。这里说的是提交契约，不把本仓中 `explain` 校验当作对远端删除器的完整实现。

### 7. 预览有明确输入和明确失败

`explain_cleanup` 构造 `EXPLAIN (FORMAT JSON) VACUUM` 语句，组合分支和年龄，经 Query 通道吐 Arrow 批。`cleanup::plan` 只接受能够凑出一条计划的响应：总行数是一，能找到 `plan_type` 与 `plan` 两个字符串列，且类型为 `logical_plan` 并有 JSON。这里会检查并序列化解析的结果，不是看到任意 JSON 都成功，也不是执行了清理之后才返回。

`map_error` 把无对应接口、Invalid explain format JSON、某些真空解析或选项不支持错误映射为 `NotSupported`，保留原错误文本和作业/请求标识，且不删除参数后换 REST 路径重试。其他拒绝，例如权限错误或年龄本身被拒绝，不能一律洗成“升级即可”。预览也不能预约执行资产，因此实际点执行时可能发现有人新增版本或删掉分支，打算删除集合也可能变化。

### 8. 部分成功、失败与未知计数

`cleanup_async` 返回 `Job<CleanupResult>`，提交成功后经 `wait` 或恢复 Job 取得结果。结果显式记录服务受理时解析到的 `min_age_seconds`，用户不必从提交时的本地时钟或稍后的政策调整去猜。计数完整但为已知零时字段是 Some(0)；重试与恢复后不可知时可为 None；`statistics_complete=false` 的三个计数都不允许给出可信数字。这么设计防止一次统计 RPC 的短暂失败被当作整个清理没删过东西。

取消清理不能撤销已经删掉对象，也不能由客户端保证存储 I/O 已停。接口说明要求手动清理前停掉自动清理并排空相关操作，同时协调其他清理、标签或分支发布和恢复，包括直接存储客户端。服务本身不替操作者强制这个协调，调用方不是只锁住自己这个 SDK 实例就成立互斥。

### 9. 标签之外，计算列签名有本仓自己的清扫

Lance 完成版本清理后，本仓 `prune_sidecars` 才能检查 `_computed`。对把手里的数据集是分支的情况，它先切出主版本引用上下文，再取得对象存储。它列举文件时，若 `delete_unverified` 为假，就传早于当前时间七天的修改时间要求；未知的新伴随文件保留。为收集所有保留下来的引用，先处理主线版本的每个字段和两种签名键，再列分支、各签 checkout 后按同样规则读取。收集只读取字段 metadata，不物化签名文件本身。

不在引用集合里的 `.sig` 才删除，若清理函数失败从列举读目录的路径有特例会返回删零，不是无限重试或原子关闭所有并发发布。函数注释明确 sidecar 先放、后由 commit 引用，所以未认证文件仍在时也给发布流程一个七天窗口。`cleanup_old_versions` 与 `before_timestamp` 路径都紧接着调用它；其它独立的旧历史不通过这两个策略入口、或者不看 `_computed` 的清理入口，不应自动声称会扫掉这组 companion。

### 10. 它和压缩、签出、表格重建不是同一个动作

清理删的是内核判断可删的版本登记和不再共享的对象，不是当前有效数据的某几条。版本删除使旧编号不在 list_versions 中，之后签出、沿特定版本的旧路径读取都可能失败；已经查出的行若仍由保留版本共享，会继续可得，但不应以旧版本还能否寻址来等价判断单行是否有效。当前版本不交给这一动作删去；几百条修改并不能推出存储被回收多少。

如果另一维护进程刚合并，存储里的新分片还会留在最新版本里，prune 不能把刚合并的新分片算旧垃圾。只有早已不再被任何保留版本引用的重片/前期对象才可回收。API 也没有把版本修剪变成任意的 office 文件回收或业务元数据删除。未验证删除默认保护文件新近状态、标签保护版本、清理日龄保护读取快照，三者分别回答不同问题。

## 一次操作里数据怎么变

设一张表保留版本 V1 到 V4，提交时间依次更早到今天。V1 被标为发布样本，V2 是已超龄且无保护的回溯版本，V3 在阈值内，V4 是当前。数据文件 F 既被 V2 使用也被 V3 使用，G 只有 V2 使用，H 被 V4 使用。年龄达到阈值后，默认的标签宽容路径可以清掉 V2 的登记；V1 虽很老但继续保留，V3 不因早于今天便删，V4 仍可读取。G 随唯一引用消失而被允许回收；F 因为 V3 还需要，不能在删 V2 时从共享存储中消失。

如果单独调用旧版本清理的显式标签报错模式，第一步会在 V1 超龄而被发现标签时报错，本次无删除计数发生；不能再假定后续会帮你保留标签同时删掉别的旧版本。若 V2 未超龄，仅标签已删除或清理窗口很短，它也不会被列作应删。全会话中仍有读取时，即便版本登记被清掉，已经打开的旧流也未必立刻失去底层对象。资源是否还可以安全释放取决于实际持有者；不能拿一次 API 返回后本地目录尚可见的字节总数，替代对其它进程、存储版本与只读扫描的保护。定位这类风险时，需要区分：登记仍然存在、被某个版本保护、以及当前仍有执行者拿着文件。前两者可以由版本与文件引用分析，最后一种要靠应用协调维护窗口。：后来的读取已释放、或分支状态已变了，下一次扫描重新评估才能反映实际回收。源码并不在本仓保证某一秒两次操作可释放多少 GiB。

<figure class="wiki-viz" data-viz="lancedb-g71-prune-collection" data-kind="collection-state" data-title="版本、标签与共享文件的保留原因要一起看"></figure>

一种运行时又称“零容忍”——将清理年龄直接设为零并要求尽量删未认证对象。本仓文档确实允许这样快速清理，但它剥夺仍在运行的其他读者或旧句柄的必要资源。只看后台这份任务成功，并不证明其他进程的工作没有被中断；因此调用前需要应用上确认能不能停掉，不把它当作空闲机器上的没成本开关。远端单次覆盖和本地 `optimize` 的零年龄处理不一致，操作时须按表类型核对。

## 关键取舍

- **空间从放弃精确历史换回来。** 年龄阈值越宽，保留下来的旧版本更少，能回溯的版本跨度通常越短；超过界线的书签可能消失。当前版本与仍被钉住的版本是保护，而非当前最新版本之前的所有历史都永远可读。
- **年龄资格不用删除近七天的未知对象。** 默认的未核验保护给可能已经落盘但未提交的产物留等待空间。代价是停掉的旧任务可能留下残余，只清理版本计数而不消除所有存储字节。放宽它只在能确认没有进行中事务时适用。
- **标签默认保留，清理不一定删除那么多。** 可以精确复现发布或实验版本，代价是旧数据常驻。外地请求若显式要求报错，可发现这种占用，但不能默认所有包装都这样报错。
- **不是一次无风险瞬间操作。** 远端任务要处理受理、取消与未知统计，不把已经删除当可补偿；本地 improve 是分步骤的流程，客户端没有提供回滚整次维护的保存点。调度需要让自己的维护窗口与其他进程错开，而不是在事后依赖清理恢复所有引用。

## 边界与常见误解

**“最近几天没更新，就能让 prune 把七个旧版本都回收。”** 最新版本总不在该清理的候选范围。标签、分支或其它仍然有效的引用可能保护旧版本。即便版本登记还在，数据文件也可能因共享继续保留；清理结论要把引用和年龄一起解释，不能拿版本号数量直接计算回收集合。

**“将年龄设为零后，未认证或上传中的对象也会立即删除；远端旧入口也会为我清。”** 默认 `delete_unverified` 仍保护未被验证的新文件，零年龄并没有关闭这种保护。Python 企业表的遗留 `cleanup_old_versions` 是警告后空操作，远端要正视有受理语义的 `cleanup_async`；而且显式取消不会撤回已经删除的对象。

**“已知零、返回值缺失、部分失败可以都仔细读截图，然后再估。”** `CleanupResult` 专门让统计完整性与数值分离，缺数据不能用零替代，`statistics_complete=false` 时数值必须缺省。这并非所有辅助清扫的精确账单，也不是对任意普通文件回收的兜底。

**“内核能清理所有相关文件，或本仓的伴随文件清理已处理整个桶。”** 本仓只对 `_computed` 下未被保留版本引用的签名文件做额外清扫，且非明确验证删除时也有一周修改时间保护。超期版本和这些辅助文件都不是一个入口自动万能修复的证明；不相关第三方文件、应用保存的另一份查询快照以及未协调的并发操作仍需要服务与用户自己管理。

<figure class="wiki-viz" data-viz="lancedb-g71-prune-flow" data-kind="flow-chart" data-title="清理入口与保护：标签、旧引用与未核验文件分路"></figure>

## 源码落点

- [本地策略与执行](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/optimize.rs#L449-L498)、[清理枚举说明](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/optimize.rs#L342-L370) 与 [标签及零年龄的保留测试](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/optimize.rs#L1001-L1158)。
- [伴随文件清扫](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/freshness.rs#L866-L938)；[远端结果及预览类型](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/cleanup.rs#L6-L106)。
- [远端命令及只读计划解析](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table/cleanup.rs#L9-L99)；[远端调度](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs#L4543-L4594)；[Python 两种表中的语义](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/remote/table.py#L1127-L1164)。

## 参考

- [Lance 格式仓库](https://github.com/lance-format/lance)：数据集清单、历史签出、共享文件与底层清理由依赖实现。本页聚焦 LanceDB 的契约和接线，不臆造依赖内部垃圾回收算法。
- [PostgreSQL VACUUM](https://www.postgresql.org/docs/current/sql-vacuum.html)：LanceDB 文档借用的类比；此类比不能移作服务端的远端清理结果保证。

## 与主核 / AI 的关系

检索系统为了一次引用核验经常需要打开旧版票据；向量召回自身不需要无限保留一份对应旧正文。应用应由数据产品的保留周期决定哪些版本值得钉住，把其余历史释放掉。抓取与清理必须协调：如果模型增强的只是摘要、向量或引用 URL，却仍依赖已删旧快照，查询虽留在本地也不能凭身份恢复原始附件。清理不是模型知识更新步骤，也不撤销已经给下游的字节，只收回数据库仍拥有的历史存储；再度需要证据时应从新的合规快照读取。