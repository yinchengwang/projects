---
project: lancedb
feature: permutation-split-reader
title: "置换与切分读取"
page_type: feature
schema_version: 2
refs:
  - path: python/python/lancedb/permutation.py
    symbols: [PermutationBuilder, Permutation, Permutations, split_random, split_sequential, shuffle, from_tables, select_columns, take_offsets, with_skip, with_take, iter, _rebatch]
  - path: python/src/permutation.rs
    symbols: [PyAsyncPermutationBuilder, PyPermutationReader]
  - path: rust/lancedb/src/dataloader/permutation/builder.rs
    symbols: [build, validate, Splitter]
  - path: rust/lancedb/src/dataloader/permutation/shuffle.rs
    symbols: [Shuffler, ShufflerConfig, shuffle_batch, do_shuffle, in_memory_shuffle]
  - path: rust/lancedb/src/dataloader/permutation/reader.rs
    symbols: [PermutationReader, inner_new, pin_base_table, load_batch, read, get_offset_map, take_offsets]
  - path: python/python/tests/test_permutation.py
    symbols: [test_shuffle_with_seed, test_shuffle_with_clump_size, test_split_random_with_seed, test_iter_keeps_rows_from_short_reader_batches, test_rebatch_regroups_short_and_empty_batches, test_getitem_arrow_format_is_one_row_batch, test_persist_plan_create_overwrite_namespace_and_metadata]
  - path: python/python/lancedb/streaming.py
    symbols: [_build_bounded_permutation]
---

# 置换与切分读取

## 先讲个场景

做对照实验时，同一份候选列表按固定种子生成一个随机子集和行序，另一批配置再改变批次大小或只选某几列。若每次要重新抽样，比较就会夹入数据变化。`PermutationBuilder` 可以把切分、过滤和打乱合成只保存地址的索引计划；`Permutation` 再按其中一条切分读取真实行。这份计划没有复制业务正文，也没有改写原表。换批次大小可以改变一次交出的数组，不能把一条保存计划变成另一种样本顺序。

需要区分两种有界处理：一是在 `PermutationBuilder.shuffle` 里给 `clump_size`，让团块中的相邻行不散到彼此很远；另一个是流式加载器的两阶段读取，用 `_build_bounded_permutation` 构造有明确位移上界的整切分置换。虽然都改善读取局部性，但前者先拼出索引计划，后者不建逐行置换计划，差别值得记住。

<figure class="wiki-viz" data-viz="lancedb-perm-bound-diff" data-kind="state-diff" data-title="两种置换策略下同一批次内容的差异"></figure>

## 一句话职责

`PermutationBuilder` 生成一张地址表 `row_id`、`split_id`，且可选择持久化；`Permutation` 通过已保存的顺序、切分和窗口将行标识还原为实际数据。`PermutationReader` 负责读取和按顺序回填，`_rebatch` 负责整理输出批次；它们不做模型训练，也不把一次置换当作基础表的新版本。

## 机制是什么

### 三个对象，而不是一个“打乱后的列表”

普通表保存业务数据。计划表的列组记录原始行地址和切分归属，也可带用于命名与快照绑定的元信息。`Permutations` 是打开计划后的切分选择入口；`Permutation` 是某切分附上格式、选择、窗口和变换后的一次视图。`get_by_name` 依赖保存的命名映射；序号则用于定位已打开的地址表，持久化后再凭计划快照读出。`Permutation.identity` 无需地址表，按原始存储顺序读；它不支持把任意 split 名称交给 `from_tables` 解引用。计划的生命周期与内存基础表数据生命周期也要分别考虑：计划为地址保留独立版本，但要读真实业务数据时仍需要打开被引用基础表。临时计划如果没有持久化，源句柄释放后不能自己去寻找数据；打开持久计划以后，至少持有对应源版本仍存在且可读。具体来说，计划表只存排列参照；原有业务字段要由被指向且仍可访问的基础表提供。计划能否重放，既取决于种子与规则，也取决于所指向的数据、切分窗口与返回格式是否被保留。

造一个计划时先在 `PermutationBuilder` 选 `split_random`、`split_sequential`、`split_hash`、`split_calculated` 或 `bootstrap_sample`，可选先 `filter`，再 `shuffle`；调用 `execute` 后才拿回可以读取的计划。`persist` 则让执行结果保存到可重新打开的嵌入式目标中。它为来源数据建立逻辑索引，不是物化视图。前序的查询、版本和表写入规则提供了背景，但置换层的命名不要和主表列名、切分名或源版本号混用。

## 数据结构长什么样

原始回填地址列在持久计划中以 `row_id` 出现，写入前由内部 `_rowid` 改名；`split_id` 是每项的归属编号。与正式行 ID 等价的内部地址在原生层由 `ROW_ID`、`SRC_ROW_ID_COL` 做列引用。计划还记录 base version 等元数据，存在分支时记录分支。地址和归属一列接一列描述每项的行位置；不同源版本的行 ID 可能复用数值，不能只搬一个数字而忽略计划版本与来源。真实数据列并不落入 `Shuffler` 索引计划的输出。

`Permutations` 用各自的 `Permutation` 视图保存一个分片；`Permutation` 有 `base_table`、`permutation_table`、`split`、`selection`、`batch_size`、`transform_fn`、`offset`、`limit`、`reader`。其中 reader 是回填过程的底层对象，不是另一份源数据。`PermutationReader` 内部缓存的是偏移到行 ID 的 `HashMap`，由 `Arc<tokio::sync::Mutex<...>>` 保护、有选择性地一次建立；不是把每个样本的向量正文永久装进内存。调用者给出的字段容器可通过 `selection` 映射复用到下一次读取，因此临时视图与共用 reader 是不同层面的轻持有；把选项改回默认也应在新的派生对象上做，不直接修改早已交给他人的视图。若需与原表地址一起校验，可显式读可用行数、计划 schema 与编号区间。读取器检查不代替内容审计：计划共用了行的位置，并不替删除日志、索引覆盖或表权限作决策；这些由基础表本身的有效视图和访问层负责。当业务只想要普通固定快照的原始行，直接使用 `identity` 路径少经过一次指针解析；选择真正改变了选中行时，才需要说明哪些是被抽样、被过滤或被窗口排除。

若干方法要保留“原来选了什么”。例如 `select_columns` 通过 `_with_selection` 复制当前视图并过滤列选择，不能把被省略的列再选回来；没有选中任何列会报错，非源表字段通常会拒绝。`with_skip`、`with_take` 更新边框并重建 reader。浮在对象上的请求参数不改变地址计划，反倒改变哪些位置允许被取。`take_offsets` 结果会经过视图转换，`__getitem__` 还会把单行列表拆成一行；批量接口为了保留所得列表的形状，不先替调用者拆开。对于同一份带名称的计划，`get_by_name` 和 `get_by_index` 只是选择切分视图，并没有重新抽样。多个视图可分别做大或小的截取，底层的本体和归属记录不变；不同视图迭代时不能把每次返回的行当作插入共享状态。应用若只看 `shape`，会丢掉顺序、精确字段类型以及被过滤掉的位置，因此需要复现的检索实验还要保留原计划引用。有些被选中的字段可以保留 Arrow 的缓冲、以零拷贝视图交给后续使用；另有转换需要重建数组。两种方式都让同一计划的读取结果指向同一快照，区别在内存访问与生命周期，而不是产生一份相互独立的数据分割副本。

<figure class="wiki-viz" data-viz="lancedb-perm-index-segments" data-kind="array-segments" data-title="置换索引数组按批次切分的布局"></figure>

## 怎么实现的

### 底层的版本与切分由对象自己记住

`PermutationBuilder` 本身有简单状态：构造器持有原生 builder，可选持久化连接、表名与命名空间；每调用切分、过滤或 shuffle 返回配置中的构建器，执行时才完成读取与写入。原生 `builder.rs` 在 `build` 前取得基础表的版本坐标。远程路径用独立快照句柄，避免 count、投影和扫描分开取得不同最新版；原生句柄也可以用同样约束。然后执行两次计数意义不同的操作：可用数据量按业务过滤条件统计，输出行数还要经过分片策略验证。`bootstrap_sample` 的输出条数由 `num_samples` 决定，不再是输入条数，它只能作为验证后的显式容量交给 shuffler。

构建扫描先仅取 `ROW_ID` 等必要列。`split_hash`、`split_calculated` 通过 splitter 的 `project` 才额外取生成归属所需列；反复只拷整张数据表会增加不必要开销。扫描顺序对位置分配重要，能用确定顺序就不必重排；若扫描器无法保证，则按原始行 ID 排序。各分片策略由 `Splitter.apply` 产生对应的 `split_id`，再按计划选择是否执行 shuffle。切分策略可在内部按行或按块给编号，后一步把同切分元素按顺序聚类，原本与切分相邻的块元数据也被保留下来。

原生默认是某个切分的顺序；显式 `split_sequential` 是说按到达顺序依序切分，许多情况它本身并不在每份内部再打乱。`split_hash` 把指定业务列哈希到权重档，提供新增或删除记录后旧行不收归属的用途；权重与 discard_weight 还会影响处理比例。`split_random` 赋值随机、`shuffle` 另外重排；两个人乘积式的“随机”仍由你组合决定。`split_hash` 把指定业务列哈希映射到权重档：同内容的行分配稳定，增加减少其他行不会因它们的前后位置改变旧行归属；权重的范围也可能留一部分给 discard_weight。实现还会考虑哈希空间实际分配和行 ID，不仅索引列权重就足够；全同的键可以改善分组稳定性，却不保证得到比例均匀的切分。过期名称、旧式无命名元数据的计划及不合法切分编号，在读取定位时须按具体错误处理；不要用序号 0 悄悄替换调用者拼错的名称。

### 打乱是显式的批写作与第二次随机，不是单次简单取列

原生 `builder.rs` 将 `ShuffleStrategy::Random` 转为 `ShufflerConfig`；空策略直接把分片流传给下一步。`Shuffler` 属于地址与归属列组成的流，包含 `max_rows_per_file`、seed 和临时目录。`non_crypto_rng` 用 `SmallRng` 做有种子确定性实验；未给种子时取系统随机源。它并非要提供密码学随机性，更不应把随机选定分片内容当访问控制。`shuffle_batch` 先抽取团块顺序，再把团块中的连续行展开为待移动的源偏移；只有 `clump_size == 1` 才让每个位置独立移动。

超过文件上限时进入 `do_shuffle`：它按最大行数准备多个临时 Lance 文件，按随机分配把团块写往这些文件，每批非末批的 `num_rows` 须被团块大小整除，防止内部分裂，流又必须与实际提前给定的 `num_rows` 相等。随后逐个文件依次读回、在内存里对本文件重排。因此“团块”是原位置上的数据小组，持久化层面的文件数和以后读取访问上的局部块不是同一层；一个中间文件内部仍可能重新随机抽取顺序。它需要登记临时目录，读完流以 `finally` 释放，不能只用任务名覆盖错误清理责任。

<figure class="wiki-viz" data-viz="lancedb-perm-shuffle-steps" data-kind="step-machine" data-title="置换生成时按种子逐批次打乱的推进"></figure>

### 输出计划以切分重新收敛

若 shuffle 开启，哪怕原先是顺序分片，也会把流送入临时文件路径；随后以 `SPLIT_ID_COLUMN` 排序，使最终计划的分片候选有确定的连续区域。否则最后那个按文件读回的顺序可能只是临时分配结果。若只做哈希或计算切分而不打乱，也因原先未按切分归拢而需要排序。最终的计划建立为临时 `memory:///` 表或用户指定嵌入式存储的新表，带版本与可选命名元数据。地址表是普通可开表，因此可以把 persisted 的结果当正式资产，按位置不用再叫它原始内存数据。

过滤器在计划建立时就选择可见的业务行。额度的分红不能因此少算：如果比例造成大小失误，某些策略可能不会均匀覆盖；训练中若要求等长片段的读取，就要用能整除的固定切分，或改由其他包装另做。`split_sequential` 的 ratios 或 counts 一样可给出不等长，`Permutation` 本身能读；不能把 `StreamingDataset` 的固定大小要求强加给本层的全部用途。`bootstrap_sample` 可在范围内抽到重复项，置换的核心是不丢失位置，而非每个样本都唯一或每源行只能出现一次。

### 两个终点：地址有基础版本，重开还依赖连接坐标

`PermutationBuilder.persist` 把计划存到嵌入式连接，基础表即便来自远端也能作为计划来源；把计划写到企业目的地则报告未实现。同一个持久化计划经过 `execute` 之后，可以交 `Permutation.from_tables(base, plan, split)`。表外部的 `open_table` 也可以打开 plan；从 `Permutation.persist` 切到覆盖模式以后，旧读者若已经打开原表目标，仍能读它手里的旧快照。`from_tables` 对持久化计划在读命名元数据之前先钉住当时的 plan snapshot，之后用 `pickle` 恢复不应因名字现在指向新计划而漂移。

地址表里的 `base_version` 是原生读器 `pin_base_table` 的版本线索；如果有分支也同步取元数据，不默认“主分支版本号相同就同内容”。读到旧计划缺少版本键时仍可打开，但此时不自动得到版本钉住的保证；应以新版本创建为可靠路径。一个原生 `inner_new` 还验证出所需两列、统计此 split 的行数；对显式 split 没行会拒绝，不假装合格的零行训练切分。选择 `identity` 或旧计划使用的情况要分开。

### 两种按批访问：逐段迭代与局部回填

原生 `read` 对 `Permutation` 的主要迭代是：查选定的地址表行，按 `split_id` 筛、把传入窗口的 offset/limit 下推，只输出列顺序规范的 `row_id`；若没有地址表，就从基础表取出有序原始标识并按窗口选择。`row_ids_to_batches` 把地址流逐批交给 `load_batch`。后者对批内 ID 去重并以行 ID 条件查询基础表，查询不保证回传同序，因此核对标识再按期望的 `desired_idx_order` 恢复次序；已排序则走快路径，不另复制再排序。是否显式请求 `_rowid` 经由 `has_row_id` 决定，内部为回填加入的系统列在使用者选择没有它时再丢掉，不污染业务输出。

`take_offsets` 则允许调用者传入任意局部位置。地址表路径锁定 `get_offset_map`，一次性把该分片及其窗口的偏移映射为行标识集合，缓存后按 `offsets.iter()` 映射回 ID 列表。相同位置多次出现时 `load_batch` 只查所需唯一 ID，再复制回指定顺序，故“唯一 ID 数目”和“返回行数”不是一回事。取出批次经过既有转换，所以结果显示所选格式。无须计划的 identity 路径直接对源行偏移加窗口起点，并调用 `preserve_order()`；它没有地址表版本的平移逻辑，也没有把临时替换的位置基址当作绝对存储地址。进入任一分支前窗口范围都有验证；没有缓存条目同样不应退化为返回一个空占位行。

### 打包整理与读取层是不同的职责

`iter` 先对 reader 读出的各批调用 transform。默认 `__iter__` 用 `batch_size` 加 `skip_last_batch=True`，所以不返回不够该大小的尾批；`iter(batch_size, skip_last_batch=False)` 显式保留尾批。`_rebatch` 会合并跨原始批面的余量拼满整批，仅保留剩余尾段；不是让每个源 RecordBatch 直接变成输出列表，即使单次 reader 恰落在短批上也可以合并。拼到 Arrow 的列总字节过大时，单个批次不能成立时会明确报大小问题，而非任意切掉列或静默多批。

对于 `arrow` 格式，`__getitem__` 返回大小为 1 的批次，而 `__getitems__` 可交多个结果；它与 `read` 交出的单位也不是同一层。转成 pandas 或 numpy 可能复制或提升混合数值列类型，`torch`、`torch_dict` 在布局允许时不复制而有些单列转换取列并 stack。`map` 累积变换；要避免把 Arrow 表示和转换后统计的量混同。读取结果仍需要原模型用的形状，因此 batch 参数不是保证输出恰为一幅图像的某种 ImageDecoder 设置。

## 一次操作里数据怎么变

从一张已写入若干行的基础表开始。构造 builder 只记录意图，尚未把源业务行搬到计划中。调用了具体的 split、可选过滤与 shuffle 后调用 `execute`：源查询先拿到固定快照和过滤后的可见标识，生成 `row_id` 和 `split_id`。有 shuffle 时，索引项及它们的团块由 shuffler 分到暂存输出位置；按归属编号做最终排序后，分组的地址以普通表状态写入计划。原表的业务行并未被重写，读计划时只对应 D 行取回数据，不是把全量业务数据装进临时置换。

打开计划之后 `get_by_name`、`get_by_index` 只是换 selected split。`select_columns` 缩减向底层问的列；`with_skip` 与 `with_take` 重建有效窗口，`__len__` 和后续 offset 相应改变。输入批次按变换要求被索引后取到源行，`load_batch` 可能重排源回传的数组；之后 `_rebatch` 填补跨批不足、丢弃或交出指定的尾批。若把前一项已完成的结果称为一次操作，直到这一步才确认实际数据交付；把没有写完的原始查询批次当完整数组是不合适的。综合看，这项机制不是对最终特征做压缩，能淘汰的只是无关列的读取；所选特征仍应当在固定来源版本上用相同格式测量。

要定位一条同一实验样本，同时交代数据快照、计划条目、split 名或索引、所选格式和窗口；只有批大小变化并不会改选区，但如果跳过记录因而失去它的尾批，实验看到的覆盖范围就变了。持久计划覆盖写入时，旧读者仍能延续自己的引用；新打开的读者看到另一张计划，于是它也会查到另一份编号、甚至另一源版本所对应的记录。三种差异必须在实验记录里区分，才能非等价时不用“同一个 seed”误判重复成功。

因此，如果两套训练都自报 `split_id=0`，而读取器持有的计划版本不同，评测表就不能默认已经对齐。先核对计划及基础表坐标，再核对过滤、选择与窗口，最后比较样本的稳定身份。若需要强审计，可在工具结果外保存计划版本和样本身份线；真实组件里的地址是定位用的，不是模型保证语义的特征。

## 关键取舍

- **计划层把样本组织得轻，读取过程中的运算更重。** 只保存地址与归属，重新选择切分不需要把列值重写一遍；代价是在底层把 ID 查回行并恢复顺序，乱序可能变额外访问。`take_offsets` 的索引映射建一次后缓存，在常读路径可省重复查找，却要承担首个调用时的完整映射建立和大分片缓存占用。
- **团块换到局部性，也缩小了打乱空间。** clump_size 越大，原相邻行越倾向一起被搬到计划里，整个序列仍可能分配到远处；不能把它称为任意两条记录的最大位移。`clump_size` 只控制计划中相邻团块的置换单位，原生读回时的批次切片与后续 map 或 collate 仍可能重新组合它们，效果要按路径辨认。两阶段加载器有另一套有界置换边界，前者不适合作为后者的完全等价替代来做严格对照实验。过滤、切分和随机取样引起的是不同成分的变化：过滤不会改写原行身份，却会改变哪些行可被抽中；只在随机顺序上比较时最好保留相同过滤器的结果，而在考察数据清洗影响时则要明确报告覆盖变化。
- **精确可复现需要保存参照而不是只记得“随机”。** 低成本取样策略互通，但应比较整个配置。`execute` 前的 seed、是否 shuffle、clump、split 和过滤规则一起影响计划；只存 seed 不足以在参数不同或源已变后重建。持久计划为共享提供明确地址参照，源更新与计划覆盖又是两个独立版本事件，不能把后者视作已使前者也变成新数据。

重新打开时需要注意，Python 的 `_is_persisted_plan` 依据表属于可重开的 Lance 表而非内存 URI 来判断；持久计划在 `from_tables` 时先取快照，按稳定名重开以后，用它识别切分名和版本坐标。原生读器若发现以该计划创建的旧版本键才绑定基础表，缺少键的计划仍保留向后兼容，不会凭种子反算原来版本。跨进程保存一份结果是计划层承诺的地址快照，模型训练如果把“加载时最新表”误混为一份共享快照，仍然会失效。 `execute` 前的 seed、是否 shuffle、clump、split 和过滤规则一起影响计划；只存 seed 不足以在参数不同或源已变后重建。持久计划为共享提供明确地址参照，源更新与计划覆盖又是两个独立版本事件，不能把后者视作已使前者也变成新数据。

## 边界与常见误解

- **索引不一定是实际行内容的连续数组。** 未持久化计划的临时存储保持对基础表的引用，表内容不会整体复制；但计划建立仍要把地址流组表并（需要时）写临时存储，不能说构建完全不占用空间。最终计划是实际 Lance 表，地址盘的顺序也不能仅由一个 shuffle 调用确定，还有按 split 的归组。
- **固定种子不等于外部输入完全无影响。** `split_hash`、派生规律和不同后端/版本下来源顺序，以及是否覆盖过计划，都影响计划组成；`bootstrap_sample` 甚至可重复抽到同一行。若只想保存重放，先保存计划，不把它当行身份唯一约束。测试用的同 seed 比较还要有意义地固定表与输入的切分组合。
- **与流式弹性各有自己的处理范围。** `StreamingDataset` 两阶段可处理随机位移有界的支持结构，仍要保持每切分等量、完整块门槛和版本与 RTE 约束。本页 `Permutation` 提供过滤后的多种非等长切分，不要求对所有切分做再均衡。
- **保序读取不代表没有去重步骤。** 原生先拿唯一 ID 查询、再按请求恢复副本；业务查重不是这个过程的语义。摘要或展示里的位置标签应保留重复，不能从简单 `set` 重算毁掉取样频率。读输出往往会在末尾舍去残批，批长可变不等于原图样可从这批中按任意索引重建。

## 源码落点

- [Python 计划、切片和格式视图](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/permutation.py)：`PermutationBuilder`、`Permutation`、`Permutations`、`from_tables`、`with_skip`。
- [原生构建与随机化](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/dataloader/permutation/builder.rs)、[批打乱与临时写回](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/dataloader/permutation/shuffle.rs)：`build`、`Shuffler.shuffle`、`shuffle_batch`。
- [原生回填与窗口](https://github.com/lancedb/lancedb/blob/main/rust/lancedb/src/dataloader/permutation/reader.rs)：`take_offsets`、`load_batch`、`pin_base_table`。
- [rebatch 与批形状](https://github.com/lancedb/lancedb/blob/main/python/python/tests/test_permutation.py)、[流式有界置换](https://github.com/lancedb/lancedb/blob/main/python/python/lancedb/streaming.py)。

## 参考

- [PyTorch：Dataset 与 DataLoader 协议](https://docs.pytorch.org/docs/stable/data.html#map-style-datasets)：理解按位置取样与一次交付的样本列表不是同一个约束。
- [Apache Arrow：Buffer 与数组布局](https://arrow.apache.org/docs/format/Columnar.html)：切片可能共享缓冲、批大小与列值也需检查。
- [流式训练的弹性与检查点](f68-streaming-elastic-dataset.md)、[查询结果与延迟元数据](f63-query-result-metadata.md)、[版本与时间旅行](a02-version-time-travel.md)。

## 与主核 / AI 的关系

做模型评估时，保存训练、验证切分的计划可避免每次重开表重新分组带来的实验漂移；检索所返回的同批查询、候选与相应来源版本仍要由应用另行保存。检索系统可以共享同一份选中模型评测数据的快照，但不要把一个含有训练样本的置换视图当成训练与验证已隔离的证明。向量召回只说明候选距离，随机置换保证的是地址与选定序列的组织，二者都不替代权限边界与评估协议。
