---
project: lancedb
feature: compact-small-files
title: compact 合并小文件
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table/optimize.rs
    symbols: [OptimizeAction, CompactionOverrides, OptimizeStats, compact_files_impl, execute_optimize, PrecomputedCompactionPlanner, validate_sq_index_remapping, segment_touches_fragments, oversized_sq_partition, MAX_ARROW_FIXED_SIZE_LIST_CHILD_INDEX, test_parallel_compaction_reserves_fragment_ids_once, test_compact_legacy_vector_index_with_unknown_fragment_coverage, test_compact_with_concurrent_add]
  - path: rust/lancedb/src/table.rs
    symbols: [optimize, compact, compact_async, optimize_full, optimize_full_with_overrides, compact_rte]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [optimize, compact, compact_async]
  - path: rust/lancedb/src/remote/table/optimize.rs
    symbols: [statement, compaction_sql_options, map_optimize_error]
  - path: python/python/lancedb/table.py
    symbols: [compact_files, optimize, compact_async]
---

# compact 合并小文件

## 先讲个场景

一张票据知识库白天不断导入新附件，每次只追加几百行。向量和正文能被搜到，但同样的预览查询却越查越碎：近期数据散在很多只含少量行的分片里。开发者想要一个维护操作，把相邻用途的小分片重写为较大的分片，同时不改动应用看到的记录内容。这里的 `compact` 是这份工作，不是某种查询排序；它也不清扫用户目录里每一个扩展名不认识的普通文件。

关键是分清三个对象：表版本、描述分片位置的 manifest、分片落盘的数据文件。合并不只是将几个目录打成一个压缩包，它要让新版本引用重写后的行，并使原先检查过的索引与新分片对齐。另一个常见误区是把合并与清理旧版本当作同一操作；合并后的新版本会指向新分片，而旧版本可能仍引用旧文件。本篇讨论前一段过程，下一篇再讨论哪些旧对象可以不再保留。

<figure class="wiki-viz" data-viz="lancedb-g70-compact-steps" data-kind="step-machine" data-title="本地 compact：校验计划、重写新分片、替换表数据集引用"></figure>

## 一句话职责

`compact_files_impl` 接收调优参数及可选的索引重映射器，检查表可变、预检可能被重写的索引，然后把订好的计划交给 Lance 的 `compact_files_with_planner`，并将返回的数据集更新到当前本地表对象。`OptimizeAction::Compact` 是这一独立动作的枚举入口；`OptimizeAction::All` 还会接清理和索引维护。远端 `compact` 则生成 `OPTIMIZE … REWRITE DATA`，异步任务句柄用于观察提交结果，不保证提交一返回就已重写完。

## 机制是什么

### 先固定表，再固定计划

本地入口用 `table.dataset.get().await?` 取到数据集并克隆可变副本，不在编译器原生数据库内部存放的原子对象上直接改。它把这份样本交给 `validate_sq_index_remapping`，校验完成后由 `PrecomputedCompactionPlanner` 暂存计划。之后执行器调用同一个 planning 接口时取走已检查的计划，避免预检看一份任务、真正重写又选另一批分片。这个包装不重新猜测哪些文件值得合并；任务筛选和实际压缩执行由 Lance 依赖实现。

因此所说“先预检再提交”并不是要求本仓先手工计算整个合并方案。这里把计划作为可重入的检查点，把 Lance 详细的重写实现保留在依赖边界之外。调用 `compact_files` 的 Python 文档指向 `DatasetOptimizer.compact_files`，输入由绑定层组织；本仓能说明命令、结果统计及自己做的校验，不能从导入的函数名推出某一种行块、编码器或文件大小算法。

### 目标行数不是强制执行后的严格结果

目标行数是规划时倾向达到的分片规模，源行预算、批次大小和读取缓冲另行影响执行。合并可能重写所选分片的一部分或整个分片，也可能因为数据正被并发追加、任务预算不足或索引需要特殊处理而留下工作。端点版本、数据行数、目标与当前状态必须一起观察；只查看 `OptimizeStats` 不能断言全表以后没有小分片。

<figure class="wiki-viz" data-viz="lancedb-g70-compact-scale" data-kind="space-scale" data-title="从多次小追加入手：compact 减少描述项，行数与历史多留一份"></figure>

## 数据结构长什么样

### 输入：哪些是可调的，哪些是协议边界

| 结构或入口 | 可核对内容 | 语义 |
|---|---|---|
| `OptimizeAction::Compact` | `CompactionOptions`、可选 `remap_options` | 对本地表选择压缩动作；参数结构由 Lance 再导出，具体默认值不在本仓逐项声明 |
| `CompactionOverrides` | `target_rows_per_fragment`、`max_source_rows`、`io_buffer_size`、`batch_size` 均为可选 | 保留“未指定”和明确指定之间的区别；兼容远端继承与整次任务覆盖 |
| `PrecomputedCompactionPlanner` | 持有 `Mutex<Option<CompactionPlan>>` | 预检的计划只能被消费一次，且取走时必须与传入 dataset 的版本相符 |
| `CompactionMetrics` | 由依赖提供的压缩结果，经 `OptimizeStats.compaction` 返回 | 可从返回项读取增删分片等计数；不是全库总磁盘使用量 |

`CompactionOverrides::into_options` 用默认值起步，只装入四个本次覆盖项。相反，`TryFrom<CompactionOptions>` 先把除这四项之外的默认配置比对回去；调用者若携带其他非默认设置，作为远端不支持错误拒绝，而非悄悄丢弃。`compact` 这个新入口对字段是否存在有独立表达能力，因此适合明确覆盖表级策略；旧枚举从默认值的 `CompactionOptions` 出发，把等于旧默认的片段目标视作未显式指定。

### 输出：返回值描述动作，不是一份重新编码清单

本地 `OptimizeStats` 的 `compaction` 可包含结果，`prune` 在仅 Compact 时留在 `None`。远端旧式 `optimize` 的本地指标类型不便于跨作业持久化，所以它提交后返回一个默认 `CompactionMetrics` 占位，并在说明中将其写为占位统计。后来的 `CompactionResult` 专用于持久任务，含 `more_work`、`partial_commit`、提交与未提交行数、完成百分比、可空增删计数。缺字段不等于零；旧 worker 未报告文件数时不能靠填零冒充实测。

### 表之外的依赖边界

`segment_touches_fragments` 将可能重写的分片集合与索引 segment 对应的 `fragment_bitmap` 比较；没有 bitmap 的旧索引视为覆盖未知，保守纳入检查。若已知 bitmap 不含受影响分片，就可以跳过该 segment；不可打开或类型不匹配的索引由不同代码处理，不能用“只有字段存在”来判断全部环节。有限的 SQ 分区预检遍历这些分片相关的字段，需要先通过表字段和索引打开条件，检查通过才有进入依赖执行的机会。预检不复制执行器的重写算法：它只为已知易失败的物理布局提前开闸或拒绝。这些结构表明：compact 的目标列不只是扫描查询中最常用的几列，很可能还要处理索引引用和特殊向量布局。

## 怎么实现的

### 1. 限定动作，区分本地表与远端提交

Rust 的 `Table::optimize` 分派给具体表实现；原生实现调用 `execute_optimize`，远端 `optimize` 先 `check_mutable`，再只接受带支持参数的 Compact，拒绝自定义重映射器、Prune 与 Index。远端 `compact` 把 `CompactionOverrides` 交给 SQL 语句生成器，需要 SQL 客户端；不能取得 SQL 通道就报不支持，不启用任意推测性替代方式。

绑定层的 `optimize_full_with_overrides` 先检查是不是原生表。若带清理年龄、绝对时间或显式 `delete_unverified=true`，对远端直接拒绝，不先发一个后知后觉会失败的维护任务。普通无清理选项调用可以走仅压缩路径，返回的 prune 字段若出现只是默认空统计。它和 `optimize_full` 的分支不同，后者在远端也会先做参数检查。远端 `OptimizeAction::Prune`、`OptimizeAction::Index` 与普通任务接口不能用；手动清理应使用单独定义的远端入口。

### 2. 枚举出计划时对 SQ 重映射做本地预检

`validate_sq_index_remapping` 先调用 `plan_compaction`。若 `defer_index_remap` 启用、调用方给了自定义重映射器，或者数据集使用稳定行标识，就直接放过原计划。否则，它先收出计划中实际受影响的 fragment ids，再遍历索引 segment；只检查覆盖重叠者，未知覆盖也不能跳过。非向量字段不是 SQ 索引，其他索引类型同样不会被这一函数误判为 SQ。

对 `IvfSq`、`IvfHnswSq`，预检查找各分区向量数，并用 `checked_mul(dimension)` 比较 Arrow 的定长列表子数组索引上限 `u32::MAX`；乘法溢出也视为超限。若某分区的元素数会压过上限，它给出分区向量数、维度、具体索引名和 segment 的 UUID，并提示改用默认 IVF 分区或足够的分区数量。这个路径不是说 compact 把量化向量重新训练一遍。源码注释指出，Arrow 的固定尺寸列表 take 核在该分区上无法完成重映射，才会在这里提前拒绝。

索引预检也无法仅凭名称判坏就提前报错：无法成功打开的某些 segment 会记录 debug 信息并被默认重映射处理成不可用，而不进入后面的 SQ 核。若已有 bitmap 明确不含受影响分片，或没有 bitmap 而本来是别的类型，则不会走同一分支。这是对不同索引语法的处理，不是任意损坏的 SQ 都可一并成功修复的保证。

### 3. 预检和重写只采纳一次计划

如果重映射可以延迟、稳定行标识已经开启，或者有自定义策略，预检提前返回整个计划而不比较 SQ 分区。这样执行器里的默认任务安排不会与专家指定的算法发生冲突。通过本地校验的计划交给 `PrecomputedCompactionPlanner::new`，执行器的 `plan` 调用用锁并 `take`；第二次取同一个 plan 就会得到已消费错误，不会重复安排同一组可写任务。

包装器还核对计划读版本与数据集版本。它不拿过期的计划去压缩新 commit 的表。因为原生实现对 dataset 做了克隆，更新是 `table.dataset.update(dataset)`，最终把依赖执行后的结果交给表对象，而非只把一个 metrics 数值写回并丢掉新状态。实际重写依赖读取活的源行、删除标记或其他辅助层、创建新的分片并安全提交，本仓不复制这套内核实现。

### 4. 同时保护那些会被默认重映射忽略的索引

数据压缩让旧分片被替换，引用旧片段行或向量索引条目必须更新，或者由新的执行版本正确解释。索引 remapper 的默认行为包括在无法打开旧索引时将其视为不可用并丢弃；源码在预检中指出，这种处理会绕开 take 路径的 SQ 错误。有限尺寸检查先在会引起危险的压缩开始前返回显式错误，pipeline 还可能保留原有映射与执行选择，因此恢复办法是重新以合理分区建索引，再压缩，不是在错误发生后盲跑很多次。

压缩并不是完整重新训练流程。`OptimizeAction::Index` 是把未入索引的行加入已有结构，文档说明它通常不移动 IVF 聚类或调整训练出来的模型；而 compact 关注分片重写，两者可以配合但并非相同机制。开启 `defer_index_remap` 或自带重映射策略，需要调用方对索引覆盖有相应理解；源码只说明条件分支，不认为这对所有远端服务都开放。

### 5. 原生动作的组合顺序由本仓决定

`execute_optimize` 显式分别处理枚举。`All` 先以默认压缩参数调用 `compact_files_impl`，再以七天阈值调用 `cleanup_old_versions`，最后调用 `optimize_indices`；它不把这三次写成一个不可分割的提交。前一步成功后的状态留在本地表，后一步失败时已经完成的压缩不是凭空撤销。调用者要查看返回值或错误，并按自己的任务分层重试。

`Compact` 分支只跑第一次，返回的统计中压缩有值，清理没有运行。`Prune` 分支调用可指定阈值的清理，`Index` 分支单独调用索引优化。对原生表绑定层提供的综合 `optimize`，crate 文档给出累积约十万修改行或超过二十次修改操作的粗略触发提醒；它不是引擎自动强制的阈值。仅持续读的原生表未产生许多新小文件时，不需要为每页访问自动触发一次压缩。

### 6. 远端参数以 SQL 表达，不偷换默认值

`remote/table/optimize.rs` 的 `statement` 对表名作 SQL 标识引用，如有分支则将其作为参数项，再输出 `OPTIMIZE <table> REWRITE DATA WITH (...)`。`compaction_sql_options` 检查 `target_rows_per_fragment`、`max_source_rows`、`batch_size` 的显式零，返回 `InvalidInput`；`io_buffer_size` 不等于正数限制，显式零可表达关闭按字节的读前反压。它们不能解释为整作业内存上限，I/O 与独立阶段仍可能有机会并发。

支持的字段包括源行预算。文档明说预算接纳整任务，当前企业服务在不能容纳第一个有用任务时，worker planning 报出需要多少活行以及源分片数；旧服务器可能不重写而先结束成功，这是版本差异而非本地条件判断。对省略的字段，服务依次继承表策略及部署或内建默认。显式选项只影响本次作业，不持久更新正在运行的策略。源目标、源预算和批次都是正数，只有检查命中的特定非法参数返错，并非每个负整数都被单独列出。

### 7. 远端提交、实际作业和具体错误是不同层

`RemoteTable::optimize` 接受 legacy `CompactionOptions`，转换为 `CompactionOverrides` 后提交；`compact_async` 则携带四字段并按任务接受结果返回 `Job<CompactionResult>`。二者都可能提交 SQL 改写，但 `wait` 的处理不同：旧式返回允许先回，任务对象等待到实际改写结果，并复用通用作业 API 查看进度或取消。客户端超时或丢弃句柄不等于已通知服务端停止，已受理的压缩仍可能产生提交。

`map_optimize_error` 只对构造过的操作匹配明确的服务端 `InvalidArgument` 解析或未知选项拒绝；从底层任务失败里找源错误并保留相应查询请求标识。它会报告升级服务器或参数不受支持，而不是默默减掉某个请求字段再提交。认证失败或无关传输错误不做这种归因。带错误值的任务统计不仿造，旧 worker 没有回报的文件数保持缺省。并发、取消与读旧版本等运行条件仍需按远端协议观察，本地执行器升级校验不自动替代服务端的作业管理。

### 8. 验证压缩会怎样改动可见结果

`test_optimize_compact_simple` 先给表的行数做了前后断言，再检查筛出的所有值。这里 rows 的条数和每个值都存在，说明一个小计数对得上不足以证明行没丢；源码用数据校验补齐。`test_compact_with_concurrent_add` 在另一个句柄并发追加时执行合并，并检查随后维护后的分片有序及第二次压缩能读取总数；它约束的是并发状态下不能错误覆盖新追加数据。

`test_parallel_compaction_reserves_fragment_ids_once` 用 64 个碎片和行目标 20 安排 32 个重写任务，并先建 B-tree 索引以便旧行地址需要重映射。它核对 64 去了 32 个新碎片、总行数保持 640、版本只增加二：一次用于预留 fragment id，另一次是重写提交；这不是每个任务自增两个版本的示例。另一个测试刻意用旧向量索引缺少 fragment bitmap 布局，确认合并后依然能按稳定位置读取行；它不能理解为所有未知覆盖的索引都会自动修复。本地实现与作业合规性应以这些具体断言为准。

## 一次操作里数据怎么变

以四份各 100,000 活行的输入分片作为账面示意。只针对这些分片的两个规划任务，目标 200,000 行，若均成功写新数据并提交，结果可有两份各 200,000 行的新分片来承载这些活行。T 是择取输入容量时的目标，不是分片大小上限，也不是保证 Reader 立刻看到的性能数字。若删除过行或并发写入重叠，原分片里另有删除掩码或新片段，总数据行和计划内的活行数须分别观察。

manifest 从引用旧四个分片转到重写后的分片及暂留的其他引用。后台先打开新数据写入；在提交前，其他读者仍按自己的版本读取旧对象。重写后有回滚或失败时，并非所有新增对象自动成为可读记录。提交之后重新打开表、发现新版本，才由匹配的索引和引用路由看到新路径；旧版本所依赖的旧数据尚在，所以磁盘用量不能只看新版本行数。最终淘汰这些历史版本是 prune 的职责。

远端与原生最终都更新可见数据布局，但调用状态不同：本地调用在返回后可使用当前表的指标；远端 `compact_async` 的提交回报只保证作业受理，仍需 `wait` 或按作业 id 查询结果。返回值里的 `more_work` 应触发另一次受限规划，不应被解释为一次压缩永远完成全表。成功只改写了部分被选择的分片时，没有被纳入任务的近日数据仍可能留着小碎片，后续排程应读取新版本重新计划。

共享快照或按版本发现的查询可能需要重新加载才能观察到维护后的版本。另一些持有特定旧版本的读句柄只为了读取当时的那份数据，并不断言新版本一定出现相同路径。只有在其所选快照被清理之后，原本能够继续寻址的条件才可能消失；维护前若已有未完成消费，至少要确保该版本不会被另一路清理抢先删除。这个并发边界独立于压缩是否把新数据写得更大，也独立于一个查询返回时是否恰好打开了新版本。

<figure class="wiki-viz" data-viz="lancedb-g70-compact-budget" data-kind="flow-chart" data-title="源行预算不能容纳首个任务时，当前服务拒绝而不是保证重写"></figure>

## 关键取舍

- **重写换用更大分片，接受控制台工作量与临时占用。** 小分片减少单次读取相邻的数量，也减少每片必须打开、定位的元数据层；代价是维护期间要读取旧数据并写出新数据。小数据时收益未必值得每日重写，应结合实际扫描、索引与更新频率。
- **保持旧版本可供解释，新数据不必原地覆盖。** 以追加新分片、产生新 manifest 提交来提供稳定读取。压缩可能在一个操作内产生不止一个版本，尤其是并行任务先预留 fragment id 再进入重写；逻辑上的一个调用不能换算为版本号加一。
- **保守检查索引，宁可先拒绝可疑重映射。** SQ 某分区如果超过 Arrow 取核支持的范围，提前指出索引名和分区大小，比在合并进行到深度之后出现失败更容易定位。它保护路径，却增加预检字段和部分索引遍历；并非占位宣称完成了全部查询或内存安全验证。
- **本地统一方便，远端默认继承方便。** 本仓为原生表编排完整的压缩、清理和索引；远端只把支持的任务参数作为本次覆盖提交，费用与后台行为仍由服务定义。远端成功受理可能早于实际压缩，调用者不能因统计暂时占位就断言没有工作。

## 边界与常见误解

**“默认 `optimize()` 就是把所有小文件都合并，合并完的版本会立刻回收旧文件。”** 首先，远端全操作及本地枚举的语义不同，且不同的发射路径都不代表必然完成全部工作；其次本地 `All` 是分开的压缩、清理、索引三个调用，历史磁盘空间不会因为合并成功自动归还。压缩生成新版本也不等于清理旧版本。

**“源行预算就是压缩后输出的每片上限，没有适配第一个任务也没有副作用。”** 预算用于准入整项源任务。当前企业服务在首个有用任务也过不了预算时会明确失败，旧端可能空跑；目标行数也不严格限制已有较大片段在第一轮被碰到的全部行数。客户端 `io_buffer_size` 是读前缓冲及背压设定，不是整个进程的硬内存上限。

**“统计中的增删分片数就是文件系统实际释放的字节数，missing 就等于 0。”** `OptimizeStats` 区分压缩指标与清理指标，而远端 `CompactionResult` 甚至可缺少统计字段；文件或分片增删计数针对重写动作，旧版与索引残留仍影响存储。只看提交成功无法拍照确认净减少。

**“稳定行标识一开就无需检查索引，旧索引覆盖未知也能被跳过。”** 开启稳定标识会跳过这个特定 SQ 分区预检，但调用方仍要确保索引适合当前表、以及 remap 路径有保障。未知覆盖反而按受影响处理；普通索引失配，最后仍由执行器失败或应用自定义策略，不变成所有新旧索引的兼容保证。

## 源码落点

- [optimize.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/optimize.rs#L125-L238)：SQ 预检与覆盖参数；[L506-L572](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/optimize.rs#L506-L572) 本地压缩和动作分发；[L849-L907](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table/optimize.rs#L849-L907) 并行预留版本测试。
- [table.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L2222-L2324)、[本地绑定入口](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/table.rs#L2379-L2428)：调用接口及压缩与清理边界。
- [远端提交模块](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table/optimize.rs#L7-L55)、[远端实现](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/table.rs#L4485-L4541)：SQL 参数与作业句柄；[Python 契约](/D:/opensource-repos/vector/lancedb/python/python/lancedb/table.py#L3414-L3577)。

## 参考

- [Lance 仓库](https://github.com/lance-format/lance)：`CompactionPlan`、`CompactionPlanner`、`compact_files_with_planner` 等由依赖定义；其任务选择、逐块重写与编码方式不在本篇展开的范围。
- [PostgreSQL VACUUM 文档](https://www.postgresql.org/docs/current/sql-vacuum.html)：本仓 `OptimizeAction` 注释采用这个类比；真正并发和保留行为以 LanceDB 的接口及服务为准。

## 与主核 / AI 的关系

AI 检索不是只对一次全表扫描逐行读，而是反复查少量向量候选。每日追加后是否将控制面碎片整理成适合扫描的结构，会改变稳定查询成本，但不会改写现有向量含义，也不重新训练嵌入。应用应在维护计划下保留查询所需的稳定快照，不能同步假定压缩提交时所有远程句柄立即更新；要获得变化必须按版本重新定位。大对象和附件读句柄承接的正是上一页的定位问题，而它们的快照存续又与下一页清理相连。