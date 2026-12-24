---
project: lancedb
feature: optimize-maintenance-entry
title: "optimize 统一维护：本地组合合并、清理与索引，远端只提交受支持的合并"
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/table.rs
    symbols: [optimize, compact, compact_async, optimize_full, optimize_full_with_overrides, optimize_prune_before, OptimizeStats, CompactionResult]
  - path: rust/lancedb/src/table/optimize.rs
    symbols: [OptimizeAction, OptimizeStats, CompactionOverrides, CompactionOptions, execute_optimize, compact_files_impl, validate_sq_index_remapping, optimize_indices, cleanup_old_versions]
  - path: rust/lancedb/src/remote/table.rs
    symbols: [optimize, compact, compact_async, check_mutable]
  - path: rust/lancedb/src/remote/table/optimize.rs
    symbols: [statement, compaction_sql_options, map_optimize_error, unsupported_optimize_message, direct_optimize_error_prints_its_diagnostic_once, wrapped_optimize_error_keeps_job_context_and_sql_diagnostic, unrelated_wrapped_sql_errors_pass_through_unchanged]
---

# optimize 统一维护

## 先讲个场景

一份被高频追加和删除的表进入维护窗口。工程师希望合成小文件、清掉过期版本，再把新增行关联到已有索引。Python 或语言绑定常以一个 `optimize()` 管理表的数据，但这个表面简洁的名字不是一个万能 RPC。本地引擎有组合执行路径，远端 `OptimizeAction::All`、`Prune` 和 `Index` 不能照搬；即使本地，各动作也不是一个能把 SQL 删除变回旧版、或保证全程原子的一次表操作。

本页沿 `Table::optimize` 到原生与远端实现，分清选项在哪里承接、维护提交什么时候完成、统计是实际计数还是返回占位。重点是以源码为准的取舍：小文件重写成大片降低元数据组织和读时碎片问题，旧版本清理释放保留空间，索引优化补入未索引数据。正确性由当前表的可见行和快照读决定，健康维护不自动保证结果集与之前相同。

## 一句话职责

`OptimizeAction` 用枚举表达全量、合并、清理旧版本和索引优化；本地 `execute_optimize` 按各自选项直接运行，远端表仅转译受支持的压缩条目为 SQL，返回已受理事实而非真实压缩统计。`Table::compact_async` 才是需要通过 Job 等一份 `CompactionResult` 的异步提交入口。

## 机制是什么

### 统一入口不代表所有部署都能做同一套

<figure class="wiki-viz" data-viz="lancedb-g71-optimize-branches" data-kind="flow-chart" data-title="统一入口分派：本地按动作运行，远端接纳压缩并在不支持处拒绝"></figure>

`OptimizeAction` 有 `All`、`Compact { options, remap_options }`、`Prune { older_than, delete_unverified, error_if_tagged_old_versions }` 和 `Index(options)`，其默认是 `All`。本地 `execute_optimize` 用匹配分支直接调用相应阶段；`Index` 只执行 `optimize_indices`，`Compact` 只执行压缩，不会顺手清理过期版本。命名“全量”指组合本地三种默认操作，并没有承诺包括重新训练所有索引或把所有数据冷热排列得最优。

远端 `optimize` 入口接受 `Compact`，把旧式 `CompactionOptions` 转换为适合新提交的覆写，处理默认目标行数后发给压缩通道；其他三种动作返回 `NotSupported`。本地有 remote 同名 API 不代表具备所有维护能力，某些缺乏 SQL 通道的远端部署在 `Compact` 提交时还会失败。它不会在不能执行请求动作时改做压缩并伪装成调用成功。

### 分段维护让各动作可独立选择

<figure class="wiki-viz" data-viz="lancedb-g71-optimize-options-matrix" data-kind="matrix-grid" data-title="四类维护入口：本地分支、远端分支与参数限制的矩阵"></figure>

本地 `All` 先调用 `compact_files_impl` 的默认压缩，再做以七天为默认窗口的旧版本清理，最后调用索引优化。顺序来自代码而非等待作业完成时观察到的文件名排列。每个阶段会独立提交自己的表版本，不能把一次 `All` 视为合并、清理、索引全部成功或一起回滚的一个事务。若压缩成功而清理因标签限制或 I/O 失败，后续不是自动撤回前段；索引优化也许尚未执行。

`OptimizeAction::Compact` 使用旧压缩结构时，默认目标没有显式指定信息。语言绑定的远端合并包装可以保留该信息，记录要替换默认目标的需求；这不等于更改远端表的长期策略，除非服务另行保存设置。非默认选项和自定义重映射器由各自的实现边界处理，已移除的元数据不应让旧服务器误认为应用用默认值。索引优化在接续后续新增数据，不等同重新训练，特别是 IVF 聚类中心固定时，批量新数据分布远离旧簇可能使召回质量下降。恰当的频率来自数据量、更新分布、索引和读性能的测量，不是固定成只有后台写完才运行。

## 数据结构长什么样

### 入口入参和统计对象

<figure class="wiki-viz" data-viz="lancedb-g71-optimize-structs-diff" data-kind="state-diff" data-title="返回的压缩统计、清理统计与异步执行报告的区别"></figure>

`OptimizeAction::All` 没有额外自身字段，使用具体实现自己的默认值。`Compact` 带较传统的 `CompactionOptions` 与可选的 `Arc<dyn IndexRemapperOptions>` 索引重映射实现。`CompactionOverrides` 提供仅四个可选的调参字段，用于语言绑定或 `Table::compact` 对远端作业保留显式目标；`io_buffer_size` 单位为字节，`target_rows_per_fragment` 以行计，都是普通数值而不是可用来声明无限资源上限的锁。`max_source_rows` 是压缩的一个任务可接纳的源行预算，`batch_size` 控制处理批，不能把四个数互相当作实现规模。

`OptimizeStats` 反馈中只有 `compaction: Option<CompactionMetrics>` 与 `prune: Option<RemovalStats>`，索引动作没有独立可读的字段。本地 `All` 通常两项均为 Some，但合并统计不一定包括随后的索引阶段；单独索引动作成功可以返回两项 None，不能推断为维护没有发生。涉及清理的失败与另一段已成功要靠调用步骤/对象观察，不能从汇总 Option 得到中间各阶段的完整审计。

`CompactionResult` 是远端持久 Job 的独立返回结构，区别于 `OptimizeStats` 的旧占位接口。`more_work` 表示已完成有限计划但仍有后续可做；`partial_commit` 报告有的计划组没提交；`rows_succeeded` 与 `rows_failed` 是已提交和未提交的计划活行数，`completion_percentage` 是 0 到 100 的计划行比例。`files_added`、`files_removed` 包括删除文件，`fragments_added`、`fragments_removed` 则是分片计数，旧工作者没回报都是 None；这些字段服务于这次压缩，不是预热字节量、索引召回或每条记录被更新次数。

### 选择的指标会不会使用默认值

传统 `CompactionOptions` 的 `target_rows_per_fragment` 是直接数字，没有 presence 位；远端转换先将它设为 defaults 的同值再去掉，以免把一个不知道调用者是否指定的默认值误当成显式覆盖表策略。真正要发送默认行目标时可以用 `Table::compact(CompactionOverrides)`，它保留 `Option` 存在性。其余四个字段也从校验时区分有无：`None` 在远端继承表自身调参、部署或内置默认；`Some(0)` 对行目标、源行预算和 batch 是非法的，I/O buffer 的 0 却是允许的，表示停用基于字节的 I/O 背压，不是把输入取消读。

`CleanupOptions` 与清理旧版本相关的保留时间、标签保留行为在专用清理路径详述。这里统一动作中的 `Prune` 默认 `older_than` 七天，`delete_unverified` 未指定交给引擎规则，`error_if_tagged_old_versions` 默认或未指定按 false 保留标签而过期条目，不停止流程；若指定要求报错，须接受这使得 `All` 可能在清理阶段提前失败。对旧版本清理不能用“已经被删”证明后台删除仍在进行的任务已完成或物理字节已回收。

## 怎么实现的

### 原生压缩：先验证计划，再交给 Lance

`execute_optimize` 在本机分支里直接调用 `compact_files_impl`；它先通过 `ensure_mutable` 检查表可变更，复制持有的 dataset，记录跟踪事件，再取 `plan_compaction` 产生计划。为安全地在默认方式下重映射某些标量量化索引，`validate_sq_index_remapping` 对计划的受影响片与索引段交集检查：若开启了延迟重映射、使用自定义重映射器或已有稳定行标识，就不把这一预检当作必须；否则找可打开且关联的 SQ 或 IVF-SQ 向量段，读取各分区的向量数量。若分区大小乘向量维度超过 Arrow 的固定大小列表子数组索引上界，就拒绝压缩，并提示用默认 IVF 划分或多分区控制每区。它不擅自丢索引把压缩报成功；这是针对不能完成安全默认重映射的预检，未打开或无法检查的索引也不等于验证了其所有路径一定用该 take kernel。

得到计划后，`PrecomputedCompactionPlanner` 由其计划接口一次性交出，若重复消费会失败。`compact_files_with_planner` 执行压缩并给 dataset 更新；`table.dataset.update(dataset)` 才把这个句柄提交结果写回其持有状态。此处是最初创建的一个局部 dataset，不是复制到另一个库的独立表。清理与索引优化路径也克隆或更新相应 dataset；不要因多处代码都叫 update 就把一次复合操作当不可分的逻辑事务。

### 本地索引优化：补入训练后的索引模型

`optimize_indices` 先检查可变更，再对 clone 的 dataset 调用 `dataset.optimize_indices(options)` 写回新的 dataset。它是本地嵌入式表支持的优化路径，`OptimizeOptions::with_num_threads` 控制计算阶段并行，要求大于零；不是整个进程的 CPU 上限，I/O 与独立阶段仍可能并行。新近追加而尚未索引的行本来可经向量检索的索引数据与非索引数据并行扫描找到；若它们积累起来，维护应把它们追加到既有索引，不必为了每次新增都全量训练。

索引的模型不变是省掉重建训练代价的来源，也是长期性能取舍：IVF 例子里优化将行分配到现有簇，不会移动簇中心或增加簇数；若后续分布变化需要改变模型，应使用与原索引重建相关的路径，而不是把 Index 调用等同于最优召回。`All` 中的索引阶段没有额外把调用方指定并发值带入，默认参数由它自己的调用位置决定。

### 本地清理也会回收伴随文件

`cleanup_old_versions` 在旧版本清理后调用 `freshness::prune_sidecars`，用默认 `delete_unverified=false`（除非调用者传了明确 true 才用其值）处理不可达的输入签名伴随。该伴随位于 Lance 通常版本清理目录之外的 `_computed`，所以普通旧版本删除的成功统计不自动等价于伴随文件全部已经处理；这个额外步骤在代码内有明确位置。旧计算列保留策略与这个清理有关，本页只说明接线与统计边界，不把 `RemovalStats` 当成伴随删除的报告。

`All` 一次含三项本地默认工作，运维若只看旧接口返回的 stats，应将成功与否逐阶段观察。并非所有异常都表示没有写入：压缩可能已经提交自己的版本，而后续 Prune 的策略拒绝或索引失败。重新调用全流程前要确定哪些步骤要重做，不能声称幂等即自动跳过已成功的成本。

### 远端参数翻译与不丢约束

远程 `optimize` 要求表可变更，仅允许 `Compact` 且没有自定义 remap 策略。它用 `CompactionOverrides::try_from(CompactionOptions)`，删除调用时 legacy 无法感知的已默认片段目标，对能成构的四个字段再交给 `compact`。该路径构造 `OPTIMIZE <table> REWRITE DATA`，有分支时把分支名放到 `WITH (...)`；SQL 标识随引用规则处理。四个选项只在 `Some` 时发出：行目标、源行预算和批大小显式零都会被报非法，`io_buffer_size` 的零是合法的关闭背压，工具不会把这种语义混同成没指定。

`map_optimize_error` 处理特别为构造出的 SQL 识别的兼容性诊断。直接 SQL 或 JobFailed 包装内的 SQL，只有可能是兼容性问题的明确 InvalidArgument 且为旧语法不识别 REWRITE 一类的解析错误才转成 NotSupported，保留服务原诊断和请求、作业上下文。识别 `unknown optimize option` 时提示版本不支持请求选项且不会移除或重投；并不吞运行期业务、权限、连接问题。保留原始词能帮助用户确认是协议不兼容，而不是文件损坏。

### 等待不同目标的两种远端接口

旧 `optimize` 和 `compact` 提交后等待的，是 SQL 作业提交结果；`compact` 的注释和测试说明它获取终态后只为旧 `OptimizeStats` 补一个默认 `CompactionMetrics` 占位，返回的并非实际又读写多少数据。底层 Job 携带的真实完成观测并不会因为这个默认数字而产生。若用户需要知道进度、有限任务是否留有余量或哪些片段未被提交，应保留 `compact_async` 返回的 Job，通过它的 `wait` 得到 `CompactionResult`，能用 `Connection::open_job` 按 ID 找回。缺结果负载是错误，旧 worker 少给出文件数才可为 None；不是替它编成零。

`compact_async` 经已建立的 Flight SQL 客户端发 SQL 请求，提交 `OPTIMIZE ... REWRITE DATA` 与 options，然后把结果作为 `JobReceipt::Compact` 接收；返回之后是通过独立 Job 等待任务生命周期，不把提交时的响应当作任务已经完成。若作业等待超时或者句柄被丢弃，后台既可能继续也可能确实失败，它们都不是自动取消的回执；取消不能反转已提交压缩。旧 `optimize` 使用一页占位结果，不能自动拿它当作专门 Job 的有限计划进度。

### 顺手改写统一包装的远端行为

在语言绑定使用的 `optimize_full_with_overrides` 或 `optimize_full` 上，远端带 `older_than`、`before_timestamp` 或明确 `delete_unverified=true` 的请求在调用压缩之前就报不支持，避免效果是压缩已提交然后又告诉用户 pruning 未执行。若没有这些要求，则只做本地受支持的压缩，返回的 prune 是默认空统计，不代表服务器已真正清理旧版本。对 native 表，这会再执行清理及索引优化；`before_timestamp` 有对应专门入口，不被当作相对时长直接换算或悄然丢弃。

普通 `optimize(All)` 的远端行为与之区别：它在远程实现对枚举直接拒绝，不把整个 All 先变成压缩。调用者若在跨部署共享脚本要维护本地日历作业，应明确选择Compact和已知其完成语义的接口，而非统一拿零占位统计决定旧版能否再恢复。

## 一次操作里数据怎么变

典型计划中有要合并的小片，也有仅被保留的旧版本和尚未关联已有索引的新行。先看需要保留哪些时点版本，再跑本地 `All`。合并从最初 dataset 生成计划并写出重组结果的片；先提交的压缩新版本写入该结果，但原片是否物理删除与压缩不同。移除已过期并符合回收条件的对象，但保留受标签和时间规则保护的分片。最后索引优化把需要支持的新增数据加入既有索引，除非库中的算法明确重新训练，否则原有中心不因这个阶段被优化换掉。

若只看合并完成前的某表句柄，它可能仍指向压缩前版本，不能把只在自己句柄的新 dataset 写入和所有读者已经看到它混为一谈。一次操作引入的多个新版本各有其表版本。删除某旧行后虽然当前结果不再包含它，清理并不等价于数据从旧版本立即抹掉；若当初分布于若干小片的数据并不多，常跑也会形成维护读取和验证成本。

远端变更以 `Compact` 提交为例，不指定覆盖时服务沿用本表/部署默认。它收到 SQL 后可能接纳一个异步压缩任务，旧 `compact` 返回的优化统计为占位；请求失败在远端明确不支持语法或选项时，将错误归为兼容性并保留诊断，不会有另一次隐式重提。跟进 `compact_async` 的 Job 后，若终态报告 `more_work=true`、部分组成功、某些新文件数未知，应按有限批的结果记录。实际下一步可能运行另一项任务，不把更多可做的工作当这次已全部完成，也不能将其他没完成的计划活行混入本次成功数。看源表更新时也不应该靠这些成功字节猜它到底变了哪些行。

## 关键取舍

- **共享入口，换工具一致调用。** 本地 `All` 管理窗口可组合压缩、过期清理和索引追索；要分别调参仍用对应变体。代价是不同动作内在要求、失败和版本提交不同，远端包装与旧 stats 更有限，不能把本地套用成远程所有步骤。
- **默认压缩、续接模型，换较小训练开销。** 把行添加进已训练索引比重新训练快，但能减少的全量重训通常不等于能修复旧模型漂移。数据分布显著变化后仍应选择重建，使得维护收益与召回要求协调；残留未索引小批可读取，不一定立即要维护。
- **保留旧版本换时间旅行，清理换空间。** 旧版本与标签时点能追踪源，清理会限制之后查回它们。清理、压缩和索引各自有对象和失败边界，不用零占位当节省字节或执行完整性的凭据；远端则保留参数、识别能力边界后走显式 Job。

## 边界与常见误解

- **“`optimize(All)` 在所有后端都会一起做三步。”** 远端用输入层 `OptimizeAction::All` 明确返回不支持，绑定便利入口也只有特定条件下只做压缩。本地三个阶段的先后实现也没有共同事务或回滚，多处非空统计不一定涵盖全部阶段。
- **“远端 `optimize` 或 `compact` 成功带有的统计数字是真实字节、压缩执行完的证明。”** 先区分它是受理或旧占位；要观测实际结果保留 `compact_async` 的 Job，读取完成后的 `CompactionResult`。缺失报告为 None 不能虚构；有限计划有余量也可能仍然成功。
- **“索引优化会给整个索引换更好的模型，I/O buffer 设置就是总内存上限。”** 默认索引优化只是给已训练模型补成员，不改变 IVF 的簇中心；要模型适配新分布仍须重建。I/O 读前预算是按字节控背压，零可关，但不是整进程内存或 CPU 总上限。
- **“有成功统计就代表所有读取者都看到新版本，旧版清理异常没有提交过数据。”** 各个动作有各自提交，阶段可能先前已完成而后续失败；读者句柄与作业完成在不同层。纯检索不频繁写的表不必高频压缩，也不应该为了把清理程序跑过而硬删除仍被标签保护或任务保留的版本。

## 源码落点

- `rust/lancedb/src/table.rs`：`optimize`、`compact`、`compact_async`、本地绑定与远端适配相关的 `optimize_full`、`optimize_full_with_overrides`、`optimize_prune_before`。
- `rust/lancedb/src/table/optimize.rs`：`OptimizeAction`、`OptimizeStats`、`CompactionOverrides`、`execute_optimize`、`compact_files_impl`、`validate_sq_index_remapping`、`optimize_indices`、`cleanup_old_versions`。
- `rust/lancedb/src/remote/table.rs`：`optimize`、`compact`、`compact_async` 的能力检查、SQL 提交与 Job 回执。
- `rust/lancedb/src/remote/table/optimize.rs`：`statement`、`compaction_sql_options` 和 `map_optimize_error` 的参数及错误边界。

## 参考

- [LanceDB optimize 公共入口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table.rs)：各维护动作、作业与捷径包装。
- [LanceDB 本地优化实现](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/table/optimize.rs)：压缩时序、SQ 索引预检、清理与优化选项。
- [LanceDB 远端压缩 SQL 语句](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table/optimize.rs)：翻译覆盖参数与识别不兼容诊断。
- [LanceDB 远端维护接口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/remote/table.rs)：区分旧占位返回、异步 Job 与不支持操作。

## 与主核 / AI 的关系

频繁为 AI 索引追加新文档会形成新片与未索引行；定期把小块合并、补入检索索引可降低读取的碎片开销，让在线召回在所支持扫描路径下继续见到新内容。维护不生成新的向量语义、不向模型重训一般，也不能凭低开销或成功清理直接证明查询变量一定带来更好效果。各阶段是否完成以及表版本如何变化应分别观察。，以免发生旧资料回归或服务实例配置不匹配时误判。

