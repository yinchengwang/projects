---
project: qdrant
feature: vacuum-optimizer-reclaim-deleted-rows
title: VacuumOptimizer 清删点：压缩重建如何归还死行空间
page_type: feature
schema_version: 2
refs:
  - path: lib/shard/src/optimizers/vacuum_optimizer.rs
    symbols: [VacuumOptimizer, littered_ratio_segment, littered_vectors_index_ratio, plan_optimizations]
  - path: lib/collection/src/optimizers_builder.rs
    symbols: [OptimizersConfig, build_optimizers, optimizer_thresholds]
  - path: lib/shard/src/optimizers/config.rs
    symbols: [DEFAULT_DELETED_THRESHOLD, DEFAULT_VACUUM_MIN_VECTOR_NUMBER, SegmentOptimizerConfig]
  - path: lib/shard/src/optimize.rs
    symbols: [execute_optimization, build_new_segment, finish_optimization, check_segments_size]
  - path: lib/segment/src/id_tracker/mod.rs
    symbols: [MergedPointId, for_each_unique_point]
  - path: lib/segment/src/segment_constructor/segment_builder.rs
    symbols: [SegmentBuilder, update, build]
  - path: lib/segment/src/segment_constructor/batched_reader.rs
    symbols: [PointData, merge_from]
  - path: lib/segment/src/segment_constructor/segment_constructor_base/vector_storage.rs
    symbols: [open_vector_storage]
  - path: lib/segment/src/segment/entry.rs
    symbols: [drop_data]
  - path: lib/shard/src/segment_holder/mod.rs
    symbols: [register_segment_drop, register_post_flush_action]
  - path: lib/shard/src/segment_holder/flush.rs
    symbols: [flush_all_up_to, FlushMode]
  - path: lib/shard/src/proxy_segment/mod.rs
    symbols: [ProxySegment, pending_changes]
---

# VacuumOptimizer 清删点：压缩重建如何归还死行空间

## 先讲个场景

一个已建图的段原本有一万行。业务删掉八千行后，查询不再命中这些点，但它所在的向量文件仍然是那份大小；下次写入同一外部 ID，也往往是投到另一处新行。读能绕过软删标记，存储不能靠这个标记原地缩短一个写入位置。删得越多，联想、搬移和刷盘就越容易继续拖着一堆不参与搜索的字节。

清理的选择不是每次删点立刻整体压缩。只删几行，重写全部活向量、属性、图与辅助结构的成本往往超过留下的邮件空间。当累积的无效量足够大，再把这个段的**活内容**做成一份新的紧凑表示，让旧表示退场。`VacuumOptimizer` 负责提出这个任务，复用优化器通用执行框架，而不是请求执行器逐条释放旧数组槽。它可能从不带图的小段命中，也可能被一张已有图的段选中；策划环节只需要决定值不值得整体整理，真正改写数据的动作在后台释放出来资源后才执行。

## 一句话职责

`VacuumOptimizer` 按段级删除比和索引级删除比检查是否值得清删点；选中单段后，通用优化器复制仍有效的内容、构建新段，再通过代理与本段加入的删点对账，让旧段在安全后退场。

## 机制是什么

### 真空整理不等于一次删除请求

正常删除让一个旧点不再作为有效结果；整理只处理那些已经失效的旧行。新段不是把原段逐槽清零，而是重新装入活跃点：新段里正常状态下不需要保留数十个已删偏移。复用的搜索与更新接口仍存在，因此“活点零软删”是为了表达这份新段干净，不是说后续写入和删除会立刻重写物理文件。

### 它不是段数均衡器，也不是只修某一类图

`MergeOptimizer` 关注段数与大小，`IndexingOptimizer` 关注缺少图或放置阈值，而 `VacuumOptimizer` 可以由一个段自己达到门槛。它无差别检查 `deleted_point_count / total_point_count` 与已索引命名向量的删除比，哪边最严重就采用哪边的比值排序。没有图索引、或者删除数未过向量门槛时，点级条件仍可能命中；所以真空整理不等于必须重新建 HNSW。

### 软删还会影响图和存储结构，而不仅是一行可见性

向量图中的旧链接、索引存储与向量文件并不会在一次正常删点时全部重排。即使它们的空间占比各有不同，真正可复制的语义对象是“活着的点与它的数据”，不是某一页中空缺的字节。`SegmentBuilder::update` 就是这层过滤与写入的边界：它按外部 ID 挑出版本最新的副本，丢掉被标为 dele 的赢家，在同一批里按需要重排和加密编码。旧的行是否被抛弃只看它没有进入新段，`drop_data` 直到安全退场才处理旧目录。

## 数据结构长什么样

- `VacuumOptimizer` 保存配置 `deleted_threshold: f64`、`min_vectors_number: usize`，以及 `thresholds_config`、`segments_path`、`temp_path`、`segment_optimizer_config`、`hnsw_global_config`。它不持有私有点表；规划时读取集合里的当前段，输出的是 `OptimizationPlanner` 的批次。
- 点级统计来自 ID 追踪器而不是物理向量数组长度。`total_point_count`、`available_point_count`、`deleted_point_count` 把总量、仍可用的记录、软删记录分开；不同追踪器用映射结构体现同一统计，`total` 不是给每个向量维度都再加一遍，也不是字节数。
- `MergedPointId` 是合并时挑点的一条候选，带 `external_id`、`tracker_index`、源 `internal_id`、`version` 和 `is_deleted`。外部 ID 稳定识别记录，源内部偏移是它在某一份段里的位置，版本用于去掉较旧副本。到新段写一条时，外部 ID 不变，内部偏移可以重来。
- `SegmentBuilder` 的目标是一个独立的 ID 追踪器、负载存储与多套 `vector_data`。其中 `internal_range_start` 到 `internal_range_end` 是这一批预留的新行界；各向量存储的 `merge_from` 必须写入同一个区间，否则直接报错，防止某种向量的偏移与 ID 映射行错位。
- `SegmentConfig` 的生物配置决定新段有多少份存储：`VectorStorageType::Mmap` 走非追加的只读表示；`ChunkedMmap` 走可追加、分块的向量存储。`GraphInline` 是另一种内联路径，并不等于普通删除后原文件就内联压缩。新配置与原段可能保持索引、量化与数据类型策略；真空不是把这些策略强行关掉。
- 代理的 `ProxySegment` 仍保留 `wrapped_segment`、`deleted_mask` 和带独立日志层的 `pending_changes`。被整理源不接继续写，但代理仍要把新删除与后到的数据交出去；只有新段装配好并追平这些变更才能顶替它。
- `PointData`（`batched_reader.rs`）的 `ordering: u64` 不是点版本。前者为可选租户字段的按组排布提供顺序，后者决定同外部 ID 谁有资格存续。`segment_index` 是归并前的源序号，与 `MergedPointId.tracker_index` 指同一集合中不同来源的关系。它们别与 `internal_id`、`version`、`external_id` 混作一条账。
- 思考磁盘回收要分开三笔账：每行固定向量维度的存储大小、索引图和其他附属部件的为每行成本、以及整份文件的映射或分区粒度。清理减少的是被重建目标不再携带的旧内容；它不承诺把映射页头、目录项或所有索引辅助数清零到精确的大小乘行数。曲线画有效负载占比，不虚构源码没有给出的压缩倍率。
- 延迟发布不是为了把旧目录“临时移到垃圾桶”。它是存活对象的生命周期：`register_segment_drop` 要保留读取旧副本、WAL 前像的需求，直到后续刷盘能确认新的副本。落实动作的函数是 `register_post_flush_action`，这解释了为何索引用新段可见不等于目录一定已删。

## 怎么实现的

### 1. 两把尺子：点级与索引级各有自己的分母

`littered_ratio_segment` 用 `deleted_point_count / total_point_count` 算点级比例，同时要求总点至少达到 `min_vectors_number`。稳定点的分母包括原行和软删行，所以删除一个点保持分母、压低分子；再以未删同 ID 新插的行替换旧点，可能增加行而非只因“总活数”变化就让新数据变好。该检查使用浮点数，并用严格 `>`，刚好等于配置门槛不会命中。常量 `DEFAULT_DELETED_THRESHOLD` 是 **0.2**，`DEFAULT_VACUUM_MIN_VECTOR_NUMBER` 是 **1000**；这只是创建优化器时的默认值，配置可改，浮点门槛校验在零到一之间。

`littered_vectors_index_ratio` 是另一把尺。它只看真的具有索引的向量，因为未建图向量鲜有用同一方式从这个比例筛出的意义。每个索引的 `indexed_vector_count` 与存储的 `available_vector_count` 相减，得到所索引行中被删活用的一个估计；只有空索引才直接回退零。该差值和比例要同时达到最低条件：**这里的 `min_vectors_number` 要求的是删除个数的下界，不是索引总量下界**。多个命名向量给出各自比例，取其最大值。注释里明确指出这是估计：某些存储或延迟状态未必把删除统计反映得同点级一样精确，不能当作精确磁盘审计。

### 2. 同一段，选更严重的估计来排队

`plan_optimizations` 把点级与索引级结果串起来，取较大的那个。若都不满足，失败的不是排序操作，而是这个段没有输出；它不会为低比例产生“未命中的计划项”。若至少一个有效，把 `(segment_id, worst_ratio)` 放进候选，按降序排，再对每个候选调用 `planner.plan(vec![segment_id])`。这就是单段顺序：每个清理批次只包含自己，不把另一张低删除率的段揪来一起分担成本。

`build_optimizers` 把 `OptimizersConfig.deleted_threshold` 和 `vacuum_min_vector_number` 传给真空策略。API 名称是 `vacuum_min_vector_number`；对点级它是总点的下界，而对索引级它是删除量的下界，不要仅凭字段名把两个分母混成一个。`max_optimization_threads` 则限定同一分片并发优化任务，设零可以禁止触发；单个任务仍需与调度器取得的 CPU/IO 资源协作，不是配了线程数就一定随即清完。

### 3. 从原段取活点，不依赖原偏移为零

`for_each_unique_point` 把多个源追踪器的点映射按外部 ID 做有序归并；未见过的脏中断写入会因为没有版本而被跳过。同 ID 取版本较大的；最后检查获胜者 `is_deleted`，墓碑不交给回调。因此即使最初只选了一段，原段里同 ID 新版本被标删，也不会因为“只复制原段”就偷偷把它写活。该函数能合多段，单段也是它的输入之一；它只挑来源候选，负载与向量的过滤则在后续各自完成。

对于单段清理，`points_to_insert` 以派生的而不是继承的行号合成序列；若段有租户字段的 `defragment_keys`，给每条带对应哈希值，按排序键将同租户相邻，便于查询读取时控制工作集。没配租户键，就不凭空宣称按向量相似度排布；任何符合条件的重排都要与新内部映射相符。新的 ID 追踪器写外部 ID 对应的映射与版本，负载从旧段逐点取来放回映射后的位置。缺失的向量与负载不会靠“把旧行直接指向新行”拼装，而是重新写入目标部件。

### 4. `merge_from` 要让一切观众看同一套行号

`update` 在碰到向量名集合不一致时采取不同处理。若某个来源里有的向量名已从当前集合配置删除，则目标可以丢掉它；若它可能来自创建命名向量的竞争，仍属实时 schema 未知或新增，则返回可重试的 `Cancelled`，不做破坏性裁剪。对每个目标存储先装好来源参考与 `old_indices`，再用 `merge_from` 复制。该过程检验返回的内部区间与 ID 预留区间一致。图或其他向量结构必须在同一份新映射下装配；如果让属性顺序和向量顺序错位，查询会用 A 的外部 ID 去评 B 的向量，即使两边都还是有效点也不能接受。

写入通常是活向量、量化、图和归并工作量的大多数。实际新存储、编码类型与距离由集合配置决定，单句“换了 float32”是错的：从 `open_vector_storage` 可看到同一逻辑存储有不同的 datatype 及内存或映射选择。`SegmentBuilder::build` 把量化和新旧索引数据衔接后重整成自己的文件，再统一发布。即使不能归零所有物理扩展量，删除行不再被复制就是回收的主要来源。

### 5. 删除旧文件，不代表构建时没那份旧数据

通用优化器先挂代理与活动写通道，再离线复制活点。完成后追平代理期间收到的删除与数据更新，再在写锁下补齐最后的差分、刷新段、保存版本、替换。迟到的署理删除可能恰好命中一个新段里刚搬过去的活点：最终追平和运行期更新在这种情况把它从新段中隐式略去。如果只是取消代理而不回退，旧段仍然挖出删行副本，形成双份可见。因此不能把“旧段已经软删”当作“活点可选择不必追平”的许可。

建造完成后，新段进入活动集合，旧段的回收进入延迟机制。优化时虽然顺序关闭了写入但仍可能有一个并发的序列在更改内存，物理旧段上可能既有删除过渡，也有先前搬到追加段的 CoW 内容。日志重放需要旧文件作为前像，因此 `register_segment_drop` 以代理持久版本设置确认上界。`flush_all_up_to` 根据持久水位与待处理动作决定何时可确认，动作准备完毕才真正回收旧数据。整理不是绕过其他段刷盘依赖的一条特权路径。

### 6. 磁盘先过容量检查，执行后仍要按错误路径处理

`check_segments_size` 累加输入目录实际占用，按源大小的两倍做粗估并检查 `temp_path` 的可用空间；它走 `fits_on_disk` 的物理余量，不是用更新配额阈值拒绝压缩。整理需要健康落盘空间才能清旧文件，不能把空出旧段的大小从**尚未删除的那份文件**中提前扣掉用来捞当前构建。目录体积读取失败时记录警告后继续尝试，这与明确测得空间不足不同；后台仍可能因真实写盘失败退出，但不代表数据已经白白删除。

初步检查通过不保证每一步成功。`build` 之后追平、刷盘或写版本出错，会进入通用恢复路径；已经取消的孤立新目录会被清理，代理还必须先把最后的删除传回旧段并恢复可见状态。如果最终替换已发生，错误返回并不意味着旧段仍是活动真相；它尤其不能把名字当作可任意回退的开关。实际排障要区分失败点，而不只看任务是否最后返回红色。

## 一次操作里数据怎么变

假设一张已经不含图的小段有十行物理记录，其中删掉八行，改同一外部 ID 则在原行与新增行之间建立版本顺序。门槛检查以 ID 追踪器的有效点与总行计数为准；下面的示意只讲有效行选择和新旧空间，不保证每一种物理存储文件的字节一一对应。

1. **仍未达清理门槛**：删除已有行，`available_point_count` 降到五行以下，但 `total_point_count` 不会跟着下降。之前已经满的行里留下被索引绕开的数据；`littered_ratio_segment` 仍可能返回 None，后台不会仅因删除事件就马上安排真空。读者也不能从查询结果推断磁盘已删多少。
2. **到阈值后选一张单段**：假设达到八删二留，选段策略给出 `vacuum` 的计划。执行后这个段在集合位置先被代理包住；新删某点加到代理，旧包装段的读视图不允许把这个操作倒回去修改它。新的无关写入去另一活动追加段或候选创建出的写段。
3. **新段以重新分配的位置写出活内容**：`update` 只为二条活的点写入目标行，崩溃时若原行未入选，也与“这个点被删”承担同一个选择结果。新段没有把两张空位照抄到目标；量化、图与属性等目标部件仍按目标配置生成。旧目录和可能的新目录并存，这段显存占用未必立刻下降。
4. **追平和新段可见**：复制结束后把代理变化应用新段，收尾刷盘并选好包含最新操作的位置。`swap_new` 在短锁中换活动位置，代理下线，旧文件的数据释放延后到确认水位覆盖新段；在这个过程发生前，一次崩溃要能按已持久标记和日志继续，不会让待删点复活。
5. **真正释放后再看大小**：旧段在 data drop 中清理自己的目录，新段保留两个活点，其有效比例接近满分；临时或追加写段的文件以及图、量化与元数据决定磁盘余量，而不是只看活点数乘向量长度。新写入可以再让有效密度下降，因此图示的干净状态是重建刚公布的快照，不是永远不增加废行的承诺。

<figure class="wiki-viz" data-viz="qdrant-vacuum-repack-steps" data-kind="step-machine" data-title="清理一次删点：只搬有效行，旧行等待安全释放"></figure>

## 关键取舍

1. **用重建成本换空间，用门槛抑制过度整理。** 在低删除比例时重建是浪费；高比例时用少量有效数据组成紧凑文件，优势更明显。两个比例、最少点数与索引删除数各控制一类输入，不是一条简单分数钩。
2. **用单段顺序控制干扰面，而不是一张总任务省所有成本。** 只替这张段分配对象，没必要联动删除很低的其他段；代价是每张段都要分别做一次。索引优化与合并计划可以占用不同的集合段，同一轮规划会避免重复使用已被取走的段。
3. **先读活内容再切新段，留下可回退的保护。** 代价是磁盘上要同时容纳旧段、新文件和增量，清理这个动作本身也需要空间，不应把它看成只做负分配的免费释放。
4. **统计近似值只是筛选器。** 点级分母、索引删除和稀疏真占用未必相等；只按阈值自动命中，或只凭某个部件回收就宣称整库缩小，都忽略了不同数据结构与压缩方式。实际收益可以用目标目录和存储占用验证，不能从示意比例外推通用倍数。

## 边界与常见误解

- **不是删除超过一半才触发。** 删除比的默认阈值是 0.2，最低总点 1000；达到是严格大于。示例 80% 是为图清楚展示出大量不可用旧行，不是触发线。用配置覆盖后门槛依实际参数。
- **不是索引比例的分子和点级相同。** 索引侧要求 `deleted_from_index >= min_vectors_number`，点侧统计的是总点；它先看已有索引的向量，再分别比较、取最大值。某存储的删除统计可能只是估算，无法代替完整一致性判断。
- **不是真空后所有段都“没有删除标记”。** 只压新段选择的源内容；期间代理的变化还会继续追平，另一张段、后续新写与新删不一起重置。延迟点、异步追加的活跃副本与新图的不同状态还会影响读的可见性。
- **不是磁盘在 delete 请求返回时马上回收旧行。** 正常 delete 更新记录版本与可见性，空间归还多在安全发布之后发生。与旧段共用页缓存、映射或其他持有者时，也要等它们释放再考虑返给文件系统；检查 `drop_data` 与记录水位，不能把 README 的 `vacuum` 当同步 API。

## 源码落点

- `lib/shard/src/optimizers/vacuum_optimizer.rs`：两种比例、阈值与计划排序。
- `lib/collection/src/optimizers_builder.rs` 与 `lib/shard/src/optimizers/config.rs`：配置入口、线程限制与默认值。
- `lib/segment/src/id_tracker/mod.rs`：`MergedPointId`、版本选择和删除赢家过滤。
- `lib/segment/src/segment_constructor/segment_builder.rs`：重新排布、复制、量化改建与最终发布准备。
- `lib/shard/src/optimize.rs`：磁盘检查、代理追平、发布与调用方错误恢复。
- `lib/shard/src/segment_holder/flush.rs` 与 `segment_holder/mod.rs`：延迟回收的确认水位、刷盘依赖与 `drop_data`。
- `lib/segment/src/segment_constructor/segment_constructor_base/vector_storage.rs`：具体新结构如何由配置打开。

## 参考

- [Qdrant：优化器配置](https://qdrant.tech/documentation/guides/optimize/)
- [Qdrant 源代码](https://github.com/qdrant/qdrant)：`VacuumOptimizer` 决定*什么时候整理*，`SegmentBuilder` 决定*留下什么并重编到哪儿*，二者共同完成空间回收。

## 与主核 / AI 的关系

知识库常见的删版本、重导入或撤销文档，都可能留下不再相关的旧向量。主核仍然保留版本与一致性，不会因为删了文档就忘记如何恢复已确认的其它写。应用可以在检索层过滤到无结果，存储清删点用另一套自动整理机制改善成本。训练模型不会因维护而更新，检索语料是否真的被删除仍由业务与一致性路径保证，不能把后台重构当成权限控制，也不能把残留软删位当作仍应当召回的证据。

<figure class="wiki-viz" data-viz="qdrant-vacuum-density-curve" data-kind="curve-plot" data-title="删除比例与重建成本：示意阈值以上活点压得更紧"></figure>

<figure class="wiki-viz" data-viz="qdrant-vacuum-ledger-diff" data-kind="state-diff" data-title="一段旧行到新行：哪些字节随有效内容迁走"></figure>
