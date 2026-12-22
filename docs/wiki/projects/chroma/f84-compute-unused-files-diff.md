---
project: chroma
feature: compute-unused-files-diff
title: ComputeUnusedFiles：从相邻版本的段文件差集算出未用块与索引路径
page_type: feature
schema_version: 2
refs:
  - path: rust/garbage_collector/src/operators/compute_unused_files.rs
    symbols: [ComputeUnusedFilesOperator, ComputeUnusedFilesInput, ComputeUnusedFilesOutput, ComputeUnusedFilesError, compute_unused_between_successive_versions, compute_unused_files, s3_files_in_version, run]
  - path: rust/blockstore/src/arrow/provider.rs
    symbols: [RootManager, get_all_block_ids, get_storage_key]
  - path: rust/index/src/hnsw_provider.rs
    symbols: [HnswIndexProvider, format_key, FILES]
  - path: rust/index/src/usearch.rs
    symbols: [USearchIndex, format_storage_key]
  - path: rust/garbage_collector/src/operators/delete_unused_files.rs
    symbols: [DeleteUnusedFilesInput, DeleteUnusedFilesOperator]
---

# ComputeUnusedFiles：从相邻版本的段文件差集算出未用块与索引路径

## 先讲个场景

把两份合拢后的段清单放在一起，元数据旧版还列着块甲、乙，新版只列乙；那么甲的路径不会出现在这一对版本的“新版仍然列出”集合中。`ComputeUnusedFilesOperator` 把这类观察拆成块、块根、直接文件和索引前缀来处理，最后返回两个未用集合。它不要求对象存储已经删掉任何东西，也不给一个版本的每个文件做引用计数。读者可从下游接到的一只 `DeleteUnusedFilesInput { unused_s3_files }` 往前追，就能清楚看到一个 `FilePathSet` 并不是算子返回的两个数组的简单拼接。

选题讲“回收前先算出哪些文件已无版本引用，与 DeleteUnusedFiles 分算与删两步”。**源码确实分开，但不是所有文件的未用性都按同一规则得出。** 清单式排除只对稀疏索引所指的块做相邻版差集；HNSW、USearch 与 Bloom filter 等路径有各自分支，其中一些旧版一命中就直接收，不看新版是否也列出。除此之外，本文件搜索不到构造此算子的生产调用站点，它另有六个测试；不能从六个测试推断它在当前 GC 编排里已经承担某一轮的全部文件清理。

<figure class="wiki-viz" data-viz="chroma-unused-files-collections" data-kind="collection-state" data-title="两个最终未用集合与删除操作者的输入，不是一个可互换的数组"></figure>

## 一句话职责

`ComputeUnusedFilesOperator` 接收一份版本文件中的历史段信息、待删版本列表和保留版本下界，检查最低保留数，对连续版本组的段文件进行路径差集与指定类型的直接归类，返回 `unused_block_ids`、`unused_hnsw_prefixes`；对从它入口验收入口采用的数据形状以及不含所有路径种类的边界，要从实现核而不从名字补全。

## 机制是什么

### 输入验证先发生，未用集合从空向量开始

`new(collection_id, storage, min_versions_to_keep)` 自行创建一个使用 `NopCache` 的 `RootManager`。`collection_id` 存在算子字段里，时间戳留作调试用途；实际块名由 root 中取出的文件及前缀写出，不把小写的集合名字符串直接拼成任意删除路径。`run` 先取 `version_file.version_history`，无历史报 `VersionFileMissingContent`；在后面的 `oldest_version_to_keep` 检查中发现对应历史记录缺失，报 `MissingVersionHistory`。待删数大于历史项数时报 `InvalidInputToOperator`；`u64` 的待删数转 `i64` 时溢出另有 `InvalidInputToOperator`。历史项数减去待删数即剩余版本数，小于 `min_versions_to_keep` 报 `InsufficientVersionsRemaining`。而这样配置会留下额外的版本，是否合理要看这部分调用方假设；算子只按条件报剩余数。

收入计算的历史会构造 `version_to_segment_info`：针对每条 `CollectionVersionInfo`，复制版本编号并抄其 `segment_info`。若某个段信息为 `None`，这里不把它当空保存，而是 `VersionFileMissingContent`。随后从待删集复制并升序排序；每对相差的两项都委托给 `compute_unused_between_successive_versions`，最后再拿“最后一个待删版本”与“它加一”的版本号做对照。因此处理不只停在被删版本互相挨着的情况，最后被删版本与后代版仍有一笔差异。

### 差集是在一组稀疏索引块文件上做，而非整版 shell 比较

每个版本映射是一个 `CollectionSegmentInfo`，内列 `segment_compaction_info`，每项再有段身份及 `file_paths`。helper 对旧版的每个文件类型与每个路径调用 `s3_files_in_version`。对于记录的 `hnsw_index`、`HNSW_PATH`，成列的前像直接收进 `unused_hnsw_prefixes`；`hnsw_index` 借助 `HnswIndexProvider` 的 `FILES` 四文件键生成前缀，而已经写出文件名的 `HNSW_PATH` 分支取其前缀。USearch 的 raw/quantized centroid 类型取对应 `.bin` 存储键。`USER_ID_BLOOM_FILTER` 的路径直接加入 `unused_s3_files`。其余可用文件类型不再外推，它们作为候选稀疏索引 ID 放进 `old_si_ids`。

新版遍历 `file_paths` 时跳过旧版侧已经专门处理的 HNSW、USearch 两种 centroid 与 Bloom filter 类型，把其余路径作为稀疏索引候选；这不是先算整个文件清单的全集差，再按旧新版同时出现去过滤 HNSW。之后 `s3_files_in_version` 调用 `RootManager::get_all_block_ids`，用 P0 读取并解出块 UUID；`BlockManager::format_key` 再产生块存储键。旧新版各有一组块键，`HashSet::difference` 取旧有序路径集去掉新版已列的部分；共有的键没有被选中。

### 索引分支与直接文件：为什么不能一律减差

`extract_prefix_and_id` 把路径解析为存储前缀与索引 ID；HNSW 的 `format_key` 在 prefix 为空时写 `hnsw/<id>/<file>`，否则在前面加 `prefix/`。`FILES` 给出四个固定文件名，每个旧 HNSW 路径展开成四键；也包括 `HNSW_PATH` 同样解析后形成四键。USearch 的 raw 与 quantized 同样按旧版文件类型构造一个 key，放进同名的 `unused_hnsw_prefixes` 数组。Bloom filter 的旧路径直接进 `unused_s3_files`。读取这些旧版分支与新版跳过特定类型的判断是独立的；上面所说的“不靠新版过滤”特指这些已收分支。新版仍存在这些段记录，并不意味着该旧路径会重新从数组移除。

<figure class="wiki-viz" data-viz="chroma-unused-files-matrix" data-kind="matrix-grid" data-title="看类型与旧新版组合：哪些文件以差集、哪些以直接分支入选"></figure>

### 聚合与使用边界

`compute_unused_between_successive_versions` 返回 `(unused_s3_files, unused_hnsw_prefixes)`，顶层跨每一对的循环把两个 `Vec<String>` `.extend` 到输出。没有全局按路径统一排序，也不在算子末尾调用存储的删除或改名接口。`DeleteUnusedFilesOperator` 接收的是 `FilePathSet`，它的输入与 `num_files_deleted` 结果只表达一批删除路径和相应数量。正确接线要读构建这个输入的代码；在本项目中可以核对该算子的独立实现和单测，不能通过可视化把“列表字段互通”省略。对实际的保留决策，`DeleteUnusedFilesOperator` 的清理模式和存储错误策略同样要另行看。

## 数据结构长什么样

### 输入只装版本历史与比较条件，写在别处的数据才是真正引用

`ComputeUnusedFilesInput` 的三个公开字段分别是共享的版本文件、候选删除编号与最低留存条件。它没有 `VersionGraph` 参数、没有所有分叉邻居的 `version_files` 表，也没有 `file_ref_counts`。`version_history` 装着各版本的 `segment_info`，即便版本列表中只有编号和路径，算子也拆开用一个按版本号找段信息的临时映射，和另一张按版本号查段的列表区分。对缺失的段或根不会用另一版本的资源清单补出来，避免将“版本历史里没写”当成“这里一定没使用文件”。

两个版本的根被分先后读取，读到列表时才会知道有哪些块，查不到新根会直接返回失败，而不是当成新版块集为空。即便第一对已算出局部差集，这一固定流程也不在单对结束时就发送删除。失败来自读写或解码时不意味着先前已对存储发送什么删除命令，因为这里始终只有读取；只是候选路径无法可靠地给出。下面状态图中的向量列出本类资源，两个输出字段的数据在计算内确定，给外部清理前还需其他模块负责确定所需上下文。

若版本历史有 4 到 6、候选删 5、6 且最小保留数 1，实际有三条历史，算出留一；候选列表只含 5、6，所以最后一对是 6 对照它加一，而不是把保留的第一个版号当固定对照。门槛检查的是总数，本例通过；编号是否与历史相邻也别直接假定，这是代码刻意加一的处理。图中状态条使用无编号空隙的版本 1、2、3，便于把每一对路径值讲清，不能据此说真实系统一定一一连续编号。

### 字符串键在结果里代表三种不同层次

`unused_block_ids` 的最后项是经 `BlockManager::format_key(prefix, &id)` 展开的块路径；`unused_hnsw_prefixes` 最后项既可以是经 `HnswIndexProvider::format_key` 加四文件名拼成的完整对象键，也可以是经 `USearchIndex::format_storage_key` 拼成的 `.bin` 键。它们和中间层的 UUID 或前缀不是同一粒度。源码没有把这两种字符串再构造成反序列化的 `Uuid` 结构放在输出上；构造删除输入时若需要判断是不是块，要在文件集合的构造阶段正确路由，不能把后一个数组的全部键假装成块 UUID。

### 版本的编号列表和算子自己的输出数组不相干

输入的 `VersionListForCollection` 的列表里只有要删的版本编号，这是数据请求，不是算子内部判定后生成的动作表。输出上的 `Vec<String>` 在 `run` 入口从空向量开始，每层 helper 返回两组 `Vec`，上层再追加，签名的泛型参数里带各自错误类型。一次版本对能同时向两个列表提供条目；仅仅看输出数组的长度，既得不到各类型的独立计数，也不能重构这个列表由哪次读取生成。真正的 `FilePathSet` 还在这一阶段之后，把块前缀和 block UUID、以及其它字符串路径分成两路存储。这一点决定原型的中间集合与后续待删文件的类型边界。

### 输出是数据快照，没把清理模式藏在里面

`cleanup_mode` 是 `DeleteUnusedFilesOperator` 的字段，不存在于本算子的实例。`min_versions_to_keep` 则仅在本算子与输入比较。输出的两个列表可以分别交给别处，但传给 DeleteUnusedFiles 的入口要准确写成 `unused_s3_files` 字段；到新的所有权之后，是否是 DryRunV2、Rename 或 DeleteV2 才会影响外部对象。本页用分别的集合、差集表与状态条表示这些边界，全部只描摹数据，不给当前采样的存储大小、对象字节数或执行延迟编造数值。

具体字段和算法加总后的状态变化：

<figure class="wiki-viz" data-viz="chroma-unused-files-steps" data-kind="step-machine" data-title="连续版本对照里输出两个向量如何增长，以及消费者只拿走哪一路"></figure>

## 怎么实现的

### 读取段文件时有类型分派也有根展开

`compute_unused_between_successive_versions` 的旧、新段信息从输入映射中取，缺任何一边都返回 `VersionFileMissingContent(版本号)`。旧版段扫描按 `file_paths` 的类型分派；`FILES` 和 `IndexUuid` 用来拼 HNSW 的四路文件键，校验失败的路径通过 `InvalidUuid` 带出原路径。简单路径类型可以直接入结果，不必先找 root。同一版本有多个段或同一路径重复出现时，代码没有在分派前全局去重：vector 可能包含重复键，HNSW 四路展开仍对各旧路径分别执行；只有最后块路径的 `HashSet::difference` 消除重复。这里的结构不等于稳定按每一类只保留一条的归档表。

### 从一个 root 到块名，中间要化解的失败

`compute_unused_files` 先生成两版的 `Vec<String>` 存储路径，再各自转为 `HashSet`，用 `older_set.difference(&newer_set).cloned().collect()` 产出差集。`s3_files_in_version` 逐个稀疏索引解析 UUID，调用 `root_manager.get_all_block_ids` 读根，随 `BlockManager::format_key` 和前缀展开成块路径；根读取异常用 `FailedToFetchBlockIDs` 上返。一个根里面若出现重复块 ID，最后仍会由集合消除。对测试覆盖的旧根与新根，只把旧版中未在新版列出的键放进 `unused_block_ids`；新版独有的键不入这个差集。Bloom filter 的独立测试则证明旧 `USER_ID_BLOOM_FILTER` 的路径不经块差集也能加进另一个列表，新过滤器键不随旧过滤器一并加入。

### 最后一版也有后继，边界别写错

对 `versions.windows(2)` 的遍历完成后，代码采用 `*versions.last().unwrap() + 1` 当另一方实际对照。源码注释说得直接：下一个高版本号不必然是 `oldest_version_to_keep`；例如受最低保留数门槛影响的例子是保留 4，删 1 和 2，比较最后一对用 2 对 3。因此只是把候选相邻对做差还不够，版本最后的终点对也要纳入。该 `+1` 是对照索引，不是发布下一版的操作，也不会凭这一行把文件写回历史。输入同样在开头检查“剩余版本数量”的门槛，但没有先从旧版实时读取所有操作者的最新状态。

### 两路输出与一个调用者的责任

`Operator` 的 `get_type()` 返回 `OperatorType::Other`；`s3_files_in_version` 要读取根，并不表示将计算输出直接交给 `Storage::delete`。`run` 返回两个向量，是否发给文件清理任务、如何重构块路径，由别处的调用关系决定。在本文件和整个源码树的该符号搜索中，能核到实现及其单测；不能凭这个输出类型自动承诺当前 GC 编排已承担某轮全部清理。

## 一次操作里数据怎么变

设版本历史有 1、2、3，待删 1、2，最小保留数 1。验证后动作表保留 1，两个输出向量为空。第一个相邻对 1→2 的旧稀疏索引块为 `{c,d}`，新版归一化块为 `{c,e}`；实际差集是 `{d}`，路径化后成为两条 `Vec<String>` 的项，每条都是独立块路径，不是一个文件的两部分。旧版如果另有 Bloom filter `bf0`，它进入 `unused_s3_files`；新版 `bf1` 不通过与旧版比文件名来决定删除。若这一段有旧 HNSW，每个前缀所用四个文件名成为四条字符串；USearch 的 raw/quantized 按类型给各自一条键。不同条数加的是各分支结果，不是每个版本一律产生四路径。

第二对 2→3 的集合块为旧 `{f}`、新 `{g}`，差集是 `{f}`，拼接后仍是块列表中的一个额外路径。两个输出字段存的是该次调用计算的路径名数组，并未在存储对象的根或块中删除任何字节。若某对两版块值完全相同，差集为空；若根缺失或二进制无法解析，这次计算返回错误，不会把已有旧版列表改为“肯定可删”。最小版本不足而报错时仍不会走输出逻辑，`InsufficientVersionsRemaining` 是入口门，不是算完一个差集才补救的标记。

若消费者只从结果取 `unused_s3_files` 并构建 `FilePathSet`，路径 `bf0` 走普通字符串，属于其 `other` 容器；块路径由旧/新块 ID 和 prefix 生成，可按块部分放进 `blocks`。删除算子拿到的字段叫 `unused_s3_files`，并不表示它读的是同一类原始局部输出。它内部的 dry run、软改名和实际删除依赖清理模式；输入路径型值与对象是否已被改名或删除可分两件事验证。两版本文件、若干根读取、相互数学差集、拼装存储键的顺序，不等于删除成功的关键路径；编写删除是否成功依赖另外的算子回执。想让一次结果作为审计，须记下这一次局部差分的版本输入和传给清理者的字段，不应把图中内存里的字符串清单称作对象存储里已释放的空间。

## 关键取舍

**先遍历生成局部差集再合并，不让每版各删。** 待删版内对按编号递进，既可发现连续版之间不再列出的块，也能把多少版本都合计进同一个返回列表。代价是每对两边都可能读取根，集合集合按运算规则反复拷贝、扩展；不是单次全库单遍扫描，也没有以根读取缓存的大小控制进度。

**按资源类分路而不是统一 textual prefix。** 块需要从 root 找 UUID，看出实际键需要前缀；HNSW 的文件组合和 USearch 的两种文件名不能直接用一个块差算法。单一算法容易漏掉不列在稀疏索引根中的文件；不同分支则意味着某类路径可能出现在新版快照却仍被旧版规则显式选中。准确表达限定在代码实际的门与类型。

**将清理写操作留在别的算子。** 计算不改变存储或版本目录，天然便于单测路径集合。但输出全集并不会自动进入所有消费路径；调用者要明确用哪个字段，且在正式删除前保证对象及版本状态的一致条件。读者应该把本文件的局部保证和大流程图中的多步协作分别验证。

## 边界与常见误解

- **差集的“无引用”范围窄。** 这里比较两个相邻版本中的列路径，部分索引直接按旧版分支收；不能扩展为对所有版本、全部分支集合的全局可达性分析。HNSW/quantized 路径需看它所在分支而不是大范围使文件失去可访问性。
- **输出不是删除审计的完整记录。** 算子没有为每个路径写固定的时间戳、租户、清理模式或执行回执，返回值只有两个字符串向量。删除操作者的无返回条目计数也不是每个对象均删除成功证明；审计应另看发送输入、存储或改名结果与错误日志。
- **最小保留是数量检查，不是选择器。** `versions_to_delete` 是调用者传入的；这些代码不根据版本年龄决定哪些是 Delete。`oldest_version_to_keep` 是输入名，但最后一对使用 `last+1`，并无条件用输入值补齐所有相邻关系。
- **没有构造它的生产编排不等于死代码。** 该算子自身导出并被六个单测覆盖，能作为独立算子调用；但本文件核不到它的生产装配，不应硬编成现有 `GarbageCollectorOrchestrator` 某个必过阶段。反过来也不能因命名相似，把 Output 的整个类型说成 DeleteUnusedFilesInput。

## 源码落点

- `rust/garbage_collector/src/operators/compute_unused_files.rs` 的 `compute_unused_between_successive_versions`（54–195 行）、`compute_unused_files`、`s3_files_in_version`（200–274 行）、`Operator::run`（278–375 行）；测试 `test_bloom_filter_files_marked_unused_in_older_version` 和 `test_run_operator`（633–800 行）。
- `rust/blockstore/src/arrow/provider.rs` 的 `RootManager::get_all_block_ids` 与 `format_key`：根读取跟存储键的构造分别位于抽象对象与实际键字符串处。
- `rust/index/src/hnsw_provider.rs` 的 `FILES`、`format_key`，以及 `rust/index/src/usearch.rs` 的 `format_storage_key`：索引分支的文件名。
- `rust/garbage_collector/src/operators/delete_unused_files.rs` 的 `DeleteUnusedFilesInput` 与 `DeleteUnusedFilesOperator::run`：下游输入形状与实际删除的边界。

## 参考

- [ComputeUnusedFilesOperator 实现](https://github.com/chroma-core/chroma/blob/main/rust/garbage_collector/src/operators/compute_unused_files.rs)
- [Arrow 块存储的根管理器](https://github.com/chroma-core/chroma/blob/main/rust/blockstore/src/arrow/provider.rs)

## 与主核 / AI 的关系

向量数据库里的更新不是原地覆盖一段文字：每轮合拢可能换出块、索引和过滤器文件，保留一定版本后再回收。这个算子示范如何在白盒存储里依靠路径与块根清单判断差异，而不依赖向量检索分数。它和更通用的文件引用计数相互补充但不是同一个实现；AI 应用更新嵌入时，存储节约需要小心这些区分，尤其不能让某个类型没走差集就误认它没有用户。
