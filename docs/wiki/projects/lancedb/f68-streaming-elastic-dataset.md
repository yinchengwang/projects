---
project: lancedb
feature: streaming-elastic-dataset
title: "StreamingDataset：弹性可恢复训练加载"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/streaming.py
    symbols: [StreamingDataset, StreamingDataLoader, _resolve_my_splits, _iter_owned, state_dict, load_state_dict, merge_state_dicts, _transform_isolated, _build_bounded_permutation, _TwoPhaseSplitReader, _ConsumerCommitIterator]
  - path: python/python/tests/test_elastic_dataloader.py
    symbols: [test_resumability_elastic_world_size_change, test_resumability_state_dict_is_topology_independent, test_resumability_state_dict_contains_required_keys, test_on_transform_error_fill_preserves_rows_and_positions, test_on_transform_error_skip_uneven_ends_at_last_complete_cycle, test_skip_elastic_det_across_world_sizes, test_merge_state_dicts_combines_nonuniform_consumer_progress, test_streaming_dataloader_commits_only_consumed_worker_batches, test_streaming_dataloader_rejects_drop_last, test_two_phase_pinned_version_survives_concurrent_write]
---

# StreamingDataset：弹性可恢复训练加载

## 先讲个场景

训练脚本用两到四个进程取数据。若直接把表按进程数分段，今天两个进程、明天四个进程，样本归属就变；保存检查点时若拿生产者预取到的行来记进度，训练器可能其实还没收到、或收到后没完成这一步。`StreamingDataset` 把“逻辑样本表”与“谁取哪一段”分开：种子先把样本分到固定切分，再让不同拓扑读取各自的切分窗口。`StreamingDataLoader` 则追踪消费者接过的批次，只有接过的进度才适合交给下一轮。

这解决的是边界内的一致与续接，并不是一切都能在运行中自动伸缩。训练器仍需约定保存位置的时机：全局步边界与单个切分恰好看了一条样本，不是同一时刻。即使支持跨拓扑载入已合并状态，工作进程从旧运行变为新运行时，也要重新建立连接与迭代器，且各类读取顺序与配置须对得上。

<figure class="wiki-viz" data-viz="lancedb-stream-step-layers" data-kind="layer-graph" data-title="全局步到各切分样本的分层映射"></figure>

## 一句话职责

`StreamingDataset` 是 PyTorch `IterableDataset` 的一种实现：先根据 LanceDB 表生成确定的分片或分块读取计划，再在每次 `__iter__` 把所属切分的样本按既定次序交给训练。`StreamingDataLoader` 在父进程接收侧提交进度，以便收集、合并检查点后再以新拓扑继续。弹性不等于在线变更正在运行的训练任务。

## 机制是什么

### 逻辑分账与线程调度分工

在实现术语里，一个 `split` 是逻辑切分，不直接等于进程，也不等于一次返回的批次。`rank` 表示哪个训练进程，`world_size` 表示进程总数；`num_splits` 必须能被进程数整除，还要能被同一进程的 DataLoader 工作进程数继续均分。`num_splits` 默认等于 `world_size`，若明确给定更大值，可令更多逻辑分片由几个工作进程分担。不能误以为每个训练进程永远只对应一份数据，或把 `transform_parallelism` 的线程数接成样本切分数。

默认的一阶段路线先创建带 `split_id` 的求取计划，只从表里取被选中的行。每个逻辑切分有相同数量的行。`read_batch_size` 控制每个切分单次取多少行，默认值是 `64`，而不是全局步的 batch size。它供自适应数据流使用；真正训练所需的样本数量和模型输入形状，仍由 DataLoader 的工作进程、批组装和后续训练程序决定。

## 数据结构长什么样

`StreamingDataset` 保留 `_num_splits`、`_shuffle_seed`、`_epoch`、`_rank`、`_world_size` 等构造参数，也有 `_rank_splits` 这个本进程拥有的连续全局切分编号区间。分阶段决定读取计划的方式靠 `_block_size` 是否存在：一阶段保留 `_perm_table`，按真实行标识读取；两阶段不建逐行 `_perm_table`，保存排序后的块计划、固定版本和 `_max_shuffle_distance`，读取时构造 `_TwoPhaseSplitReader`。所以“弹性确定性”指同配置边界下的样本序列，而不是所有读取策略都走同样一个置换结构。

`state_dict` 在行模式下主要有 `shuffle_seed`、`num_splits`、`epoch`、`samples_consumed_per_split` 和 `positions_consumed_per_split`。两者用处不同：前者是各分片交出的样本条数，后者是置换或读计划的位置。比如隐藏一条坏样本后，切分多前进一个位置而不多交出一行，于是两者不能互用。内部 `_resume_offset` 是统一的低界，`_resume_samples` 与 `_resume_positions` 为已推进的切分记更精确的值，不认识的切分取保存的低界。它们表明保存的常见结构是对应分片的进度，不是“整表行数减去还剩多少”。

打包模式额外保存 `pack_sequences`、`eos_id`、`pad_id`、`blocks_per_epoch`、`samples_consumed_per_split`、`blocks_emitted_per_split`、`pack_buffers`。每个缓冲里的 `tokens` 和 `starts` 表达还没变成整块的少数文档片段和段起点；整块的定长数组是输出，不应误把全部已产出序列再次塞进状态。读取器另有 `_worker_stats`、_filled_count 和客户端计数组，统计将被消费的量与实际交出的数据分开；生产预取进展不等于消费者继承进度。

<figure class="wiki-viz" data-viz="lancedb-stream-resume-steps" data-kind="step-machine" data-title="从检查点恢复时按切分消费量推进"></figure>

### 四、打包补齐与跨拓扑块选择面对不同边界

`window_blocks`、`max_shuffle_distance` 和 `reshuffle_blocks_per_epoch` 都是需要 `block_size` 的选项，二三阶段不能靠猜测默认互转。`split_strategy`、`shuffle_clump_size` 与两阶段不同组合会给出明确错误。打包要求带分隔和填充编号、一个整数列表列并给出预算，这些对训练输入的要求不因为它是批量张量而减弱。构造器既有验证，但训练配置的跨组件对应还要由脚本保持。

需要额外保护的状态，还作为计划约束出现：构造器验证 `block_size`、`window_blocks > 0`、`max_shuffle_distance > 0`、正数 I/O 和转换并发配置。`_block_size` 大于一后才有二阶段模式，`shuffle_clump_size` 或 `split_strategy` 不可与其叠加。这样配置不是传递过就生效，而是一开始就拒绝可能混用两种状态的组合。固定切分定义、取样计划和训练消费进度必须绑定在同一版本与同一轮次上；种子不同、切分不同或行内容改变时，即使位置数组外形相似，也不应直接交给读器继续。

## 怎么实现的

### 一、读取、转换与主循环的拉驱动关系

`_iter_owned` 首先仅取 `_resolve_my_splits()` 返回的切分。无工作进程信息就使用 rank 段；存在 `get_worker_info()` 时把 rank 段再均分，工作进程编号按连续切片取。`worker_info_override` 用于测试或替代配置，若真实 worker 同时存在只警告优先用覆盖值，不能把它当作可信分布式身份。构造函数仅知道全局拓扑，迭代时才知道自己在这改由哪些工作进程接收。

一阶段对每个切分构造 `Permutation.from_tables` 并读 `split`，选所需列后设定 `Transforms.arrow2arrow`，再设定 `with_skip(start_pos)`。这个 skip 是计划内绝对位置，不是采样时的行偏移。两阶段给 `_TwoPhaseSplitReader` 同样传已存位置，读器只持有本切分的块与自己的块读取函数。之后两条路线汇入同一个拉取循环，I/O 线程池调用置换或两阶段的 `__getitems__`，转换池消费原始批次，已转换但未必已被训练使用的行放入每切分的`cooked` 队列，主循环轮转。一阶段的优化没有把二阶段另写成完全不同的训练接口。

### 二、外层控制并发所有权，内层提前拉取而消费后记

`_acquire_consumer_iterator` 用锁给当前父数据集登记唯一活跃迭代器租约，包括 owner token 与线程标识。普通迭代和 `StreamingDataLoader` 共用这一个入口；第二个未完成后台迭代会被拒绝，不会悄悄两个读取器同时修改一份保存指针。工作进程的传输模式与普通直取使用不同核查：前者先验证父侧已经保留租约，不占第二次。`_iter` 与 `_iter_owned` 的 finally 清空实时引用并释放租约，生成器未开始或暂未调用 `next` 也要注意这一状态属于何种所有权。

`_fill_io` 在每切分同时统计尚在等待的 I/O `io_pending` 与已落地但待在 `raw_batches` 待转换的批次，总数由 `io_queue_depth` 限住。转换阶段前面另有全局转换槽与可选的 `transform_queue_depth` 控制，后者也计正在执行的批次，防止一个处理中批次外加一条已满行队列又超出预算。只统计某一列就容易在旁路缓存里积压。压力锅式地全部“提前造完再取”并不可靠，消费者慢时应有背压。

每次从 `cooked` 交出前，代码先 `_advance(i)`，把已完成的预取失败浮出来，然后才更新这次的切分进度。因此当前行不会在一个已导致读取失败的并行任务尚未被观察到时被当作成功进度保存。对调用的成功与否也要区分：训练步取值失败可能是数据管线抛错，也可能是用户的更新逻辑抛错；数据管线已经交出过这一行与训练器是否完成这次更新不是同一个确认，后者应通过自己的训练检查点记录。实际写出样本的局部计数与绝对位置均在 `_yield_row` 中更新，内部表不自动写回用户模型。尾段与正常轮次相同要求本轮所有自有切分有行，否则结束；它本身不会由中枢把其他训练进程一起停住。

### 三、跨批计划：周期不同就补、包装不同就续

一阶段默认用 `split_random(fixed=num_splits, seed=shuffle_seed + epoch * _EPOCH_PRIME, clump_size=shuffle_clump_size)`，真实种子来自二者组合。`shuffle=False` 走 `split_sequential`，便于有顺序的验证或调试。实际地为每个切分取行时，独立构建自己的置换访问。跳过坏值是每个切分内的进度差异，不应因为后继轮次重新从 0 起而将绝对位置理解成“已经完整消费的周期数”。

若从保存状态进入 `_iter_owned` 发现多个自有切分的已消费样本数不相等，先构造待补切分的最小堆，以 `max(initial_samples)` 为目标，有序地让落后的切分继续出样本，前移其循环计数，直到都追到该边界才恢复普通轮转。只补自己拥有的 `my_splits`；跨 rank 同步由状态合并或训练协议处理。这样不是把恢复批次一律从最小数字重放：已经交出的行不应为了填平输出而重发。

### 四、错误处理先识别失败的批，再隔离具体行

`_transform_batch` 先对整个 `batch` 调用户 `final_transform`。默认 `"raise"` 只向上抛。可用 `"skip"` 去掉抛异常的行，`"warn"` 为批记录警告，`"fill"` 用 `fill_value` 或 `repair(exc, row_batch)` 取代失败行。可调用策略通过异常对象返回布尔值决定跳过还是继续抛，不能把它和异常处理器混为无差别地吞错。只有批失败后才会重调单行切片以隔离坏行；转换器应当可接受尺寸为一行的输入且行为确定。整批成功时还检查输出行数必须等于当前输入条数，不用丢掉几行又不报错来代替明确的错误策略。

`fill` 保持原位置，`deepcopy(self._fill_value)` 避免可变占位对象在多个坏行之间互相改动；`repair` 每次拿到的只有失败行对应的一个切片。行仍存于相同位置、分片仍有相同长度，因而正常边界和非负位移的弹性规则可保留；前提是转换失败与修复自身确定。`skip` 后，各分片可能以不同速度消耗原位置，某个自有分片先没行便终止该 rank 的整轮，不会用一个全局补零万能替代。于是两个 rank 的总步数可能不同，实际使用 `all_reduce` 之类同步通信时要自己约定截止，更不能把 `"warn"` 名为仅记警告说成没有任何跳过。

<figure class="wiki-viz" data-viz="lancedb-stream-badrow-fork" data-kind="flow-chart" data-title="坏行在跳过与填充两种策略下的分叉"></figure>

### 五、构造器验证与打包预算的协同

`_TwoPhaseSplitReader` 把本切分的多块按自然顺序拼成一个稠密的行排名空间。`counts` 决定怎样排列出整切分行对应的块内位置与块位；`_build_bounded_permutation(total_rows, max_shuffle_distance, seed)` 将排名空间分成至多该距离的连续块，每块独立随机，以保证位移严格小于界限。注释直接说明行可以越过原来块的范围。再对 `sigma` 求逆，得到按输出位置取排名的 `order`，丢弃 `skip` 前的部分。此结构只保存较窄的块位与本地偏移数组，而不是总排成一个稠密的“应该读几号文件”的清单。

一次 `__getitems__` 从需要的块聚集列数据，最后 `take(inverse)` 排出请求次序。`_advance_served_prefix` 只推进所有调用共有的已交前缀，一个并发稍后的调用先抵达时，不能把前面尚未交出者仍需的块驱逐。后台预取受每读器 `prefetch_depth` 控制；到已经过最后使用位置的块，可以释放缓存，下一次先看已到达或等待中的块，再为紧邻需要的块排新读取。这一机制替代“每个请求单独寻道”的粗放说法，但原计划定位数组、已预取但未消费的块和后台任务依旧开支。调整窗口也要注意，默认 `max_shuffle_distance` 是从窗口大小推导的，显式覆写允许两参数分离。

块大小按**过滤后的可见行数**布局，最后块可小于整块；每个切分会拿到等量部分，块边界处可以切成部分切片。当全满块少于 `num_splits` 会在构造期报错，不用大量空块假装足够分片。二阶段抓取构造时观察版本，并在独立句柄上钉住；默认分支可保证旧版本能隔离之后写入。非默认分支与设有 RTE 写规格的表被显式拒绝，因为钉版本不能正确覆盖其传出行的可见性，不能把“看到了表对象”当作已经涵盖全部已确认写。

### 六、二阶段读取以块为单位做近似置换

`StreamingDataLoader.__init__` 要求传 `StreamingDataset`，并拒绝覆盖 `__iter__` 的子类、`persistent_workers=True`、`drop_last=True` 以及 `in_order=False`。这不是出于对普通 DataLoader 习惯的评价，而是精确的每批结构：工作进程把预取批次附上状态，父进程 `_ConsumerCommitIterator.__next__` 取回并只在交还训练代码时提交给数据集，同时保留不完整轮次或错误后的归属问题。`_CheckpointCollate` 把状态附在整理后的数据旁；整理或底层迭代异常可标记检查点失效，不能继续用旧的有效状态快照冒充批次。

在行模式多工作进程下，保存和加载要求本 rank 所分片均到达同一逻辑步边界。打包总是要求块输出等量。初始的快照和续读也检查这些边界，不能从半个逻辑步启动多个工作进程再假定能拼接连续样本。`StreamingDataLoader` 自己建立父侧租约，工作线程只使用传回的适配数据；`__iter__` 的退出与释放也是一个范围。普通 DataLoader 的多工作进程快照被禁止；单进程直接迭代一般从已交出样本处取得状态，但训练调试器仍不能把 SGD 更新成功与数据读取位置默认当成同一已提交状态。

### 读完与提前结束的处理

`merge_state_dicts` 校验配置一致：行模式同 `shuffle_seed`、`num_splits`、`epoch`；打包或两阶段还按适用项对照各自配置。自定义 `split_strategy` 的计划指纹额外检查，因为它不能仅靠公共种子查明是否生成同一个映射；固定的内置随机或顺序路线不用物理 `row_id` 指纹，避免 compaction 后本可继续的状态被误拒。行模式按各列取最大，恢复自有切分精确边界并抬高低界；打包以每切分已输出的 `blocks_emitted_per_split` 与所在状态的消费量作字典序选择来源，增量保留其缓冲。必须由所有旧 rank 组成列表后把同一合并结果分给所有新 rank，而非逐对合并或把只有本地看到的状态当成全局真值。

<figure class="wiki-viz" data-viz="lancedb-stream-read-curve" data-kind="curve-plot" data-title="切分数增加时单切分样本量与读取开销的曲线"></figure>

## 一次操作里数据怎么变

设想六个进程运行到全局步边界，已经各保存了同一配置对应的状态。每名 rank 对自己的分片有精确已交样本数与计划位置，别的分片可能只是保守低界。先把六份列表送入 `merge_state_dicts`：样本数、位置分别沿切分轴取最大；不是累加每份进度，也不是取其中一个 rank 的数组。随后每名新进程得到相同的合并状态并 `load_state_dict`。新拓扑若把切分重组给不同数量进程，读器只看自己新拥有的分片区间；它仍以全部切分数量生成计划，只有 `_resolve_my_splits` 的归属范围变了。

`load_state_dict` 若是行模式且某自有切分进度落后，先补交该分片还未取的样本到最慢尚未追平的轮次边界。已有位置的入口以 skip 定位，不从置换头重读旧位置；建立的四条流水队列及其计数器各随本地新迭代重置，但恢复位置来源不变。样本进入 `raw_batches` 时仍仅是被取出的数据，processed `cooked` 也尚未默认被训练消费。直到转换成功且消费者接收，该切分才核对预取失败并提交进度；保存的数据来自这个阶段，不用生产者已经发出的行数。最后若设定的 `blocks_per_epoch` 到达，即便源剩余还被消耗为一整块，两阶段或打包也有各自的节拍限制，不能超过规定预算还给下一轮。

最终皆以各进程的同值合并状态发布新的迭代计划。当前 rank 若已耗尽，在本地 `finally` 中清空实时队列引用，并在两阶段模式关闭专用读器及其 I/O 执行器；不能让上一轮的后台读取继续影响继续训练所需的下一次迭代，需要新对象时在租约释放后建立。`skip` 使样本数与位置失配，落后的切分也可能提前枯竭，最后交出的全轮与拓扑变化有关。因此策略选择影响训练所见的样本内容、外边界与状态结构，而不仅是日志。若要求所有坏值在生成逻辑切分前就排除，可以先加合适的 SQL `filter`；需要保留坏行分布做统计时，应由训练方另收记录。

## 关键取舍

- **碎片足够均匀才便于断定逻辑步。** 采用不同大小的切分规则或盲目把 `ratios`/`counts` 交由自定义 `split_strategy` 会在初始化验证被拒；轮转假设不想交叉重复，正靠所有切分一样长。为不均匀调出内部特例会改动确定性承诺，不应当用改几个 job 参数蒙过去。
- **更宽的读取窗口会换到更多局部性。** `block_size` 把二阶段的置换对象限制在占用切分的相邻区域内；随机覆盖与读取局部性要一起权衡，`window_blocks`、`max_shuffle_distance` 保持活动或预取块会增内存与定位计划成本。没有实际分片 worker、并行度很低时两阶段本来还可能更慢，文档并不保证所有规模都快于逐行置换。必须使用 `block_size` 时还应关注配置从构造、pickle 到重开表时的延续；连接工厂、内存表及钉版本检查共同影响能否安全续读。
- **消费者的准确点比生产者靠前更有价值。** `StreamingDataLoader` 附加状态，承受限制（不支持持久 worker 与丢尾）换来续训不返工、不跳过预取后没有真正交给训练的样本。异步训练可以在多个 rank 边缘不同步，但不能指望它自动替同步集合通信决定何时收工。

## 边界与常见误解

- **弹性协调要看训练循环，不只是数据脚本。** 状态合并会处理历史拓扑留下的各切分位置，不意味着当前迭变有全局重启广播或在线重分账；旧 rank 的进度要真正汇齐，新 rank 之间还要在同一步停与起。相同数据与计划下的一小步样本集合、完整线程读取过程、模型梯度是否同步是三种检查。
- **跳过不同于把坏行留在表里再均匀切分后处理。** 以 `on_transform_error="skip"` 丢弃的条目可能集中在几份切分，局部耗尽后的和另外 rank 的完整轮次数可差很多。不能因世界大小改变后某一小步的索引集合看似相同，就断言所有同步训练不会等待；`"warn"` 行为和抛弃路径仍须协调。用 `on_bad_vectors` 清洗属于上游入表策略，也不是 `StreamingDataset` 内置 transform 异常处理。
- **打包不是对一行文本做分词。** 配置要求一整列整数列表，并与 `transform`、`split_strategy`、`shuffle_clump_size` 等不适合组合的选项分开。它独立在占用切分内形成长度固定块，尾部用 `pad_id` 补齐；`doc_ids` 的有关边界和 `input_ids == pad_id` 掩码应由训练端正确处理。不能把填充块拿去和真实完成的文本混账。
- **当前、历史版本与检查点不是一个可无限回滚的全局快照。** 两阶段钉住的是构造时可见版本并且对有明确不支持情形的分支拒绝；排队跨 epoch 与恢复也不由普通统一 `checkpoint` 调用保证，需要组件参与。训练状态若丢失、转换随机或合并了不同全局步的 rank 状态，加载配置正确也不会自动把训练质量修复。

## 源码落点

- [数据集、读取器与合并](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/streaming.py)：`StreamingDataset`、`_iter_owned`、`_TwoPhaseSplitReader`、`merge_state_dicts`、`StreamingDataLoader`。
- [消费端与恢复行为测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_elastic_dataloader.py)：`test_resumability_elastic_world_size_change`、`test_streaming_dataloader_commits_only_consumed_worker_batches`、`test_merge_state_dicts_combines_nonuniform_consumer_progress`。
- [转换、坏行与二阶段测试](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_elastic_dataloader.py)：`test_on_transform_error_fill_preserves_rows_and_positions`、`test_on_transform_error_skip_uneven_ends_at_last_complete_cycle`、`test_two_phase_pinned_version_survives_concurrent_write`。
- [单进程和数据装载接口背景](f61-async-connection-sync-wrapper.md)、[版本与时间旅行](a02-version-time-travel.md)。

## 参考

- [PyTorch：IterableDataset 与 DataLoader](https://docs.pytorch.org/docs/stable/data.html#iterable-style-datasets)：在多工作进程中，样本数量受各 worker 读取方式影响；该实现用切分均分与检查点约定补充边界。
- [PyTorch：保存与加载训练检查点](https://docs.pytorch.org/docs/stable/notes/serialization.html)：模型参数、优化器与数据位置应由训练协调者分别安排。
- [LanceDB 训练与数据加载文档](https://docs.lancedb.com/training/quick-start)：使用概览与接口示例；具体行为、限制以本源码为准。

## 与主核 / AI 的关系

为向量检索模型的微调构建流式训练时，表里的每个样本仍属于训练所读的固定版本；检索主库不在加载时自行混入后来写入。数据选择与归一化应可重复：可记录数据计划、模型权重、优化器与学习率位置，分别处理数据删除造成的序列偏移和训练本身的失败。新增执行器时，换切分数或训练并行只改变读写分工，不能拿新任务的一步样本表去覆盖旧检查点的确切语义。
