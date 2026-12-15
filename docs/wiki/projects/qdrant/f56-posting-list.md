---
project: qdrant
feature: posting-list
title: 稀疏倒排 PostingList：词项倒排小表
page_type: feature
schema_version: 2
refs:
  - path: lib/sparse/src/index/posting_list.rs
    symbols: [PostingList, PostingBuilder, PostingListIterator, upsert, propagate_max_next_weight_to_the_left, new_one, contains, delete]
  - path: lib/sparse/src/index/posting_list_common.rs
    symbols: [PostingElementEx, GenericPostingElement, DEFAULT_MAX_NEXT_WEIGHT, PostingListIter]
  - path: lib/sparse/src/index/inverted_index/mod.rs
    symbols: [InvertedIndex, get_batch, posting_list_len_batch]
  - path: lib/sparse/src/index/inverted_index/inverted_index_ram.rs
    symbols: [InvertedIndexRam, postings, get, upsert, remove]
  - path: lib/sparse/src/index/search_context.rs
    symbols: [SearchContext, IndexedPostingListIterator, prune_longest_posting_list]
  - path: lib/segment/src/index/field_index/full_text_index/tokenizers/mod.rs
    symbols: [Tokenizer, StopwordsFilter, tokenize_doc]
---

# 稀疏倒排 PostingList：词项倒排小表

## 先讲个场景

倒排索引是搜索引擎最古老也最有效的一种数据结构：不为「每个文档有哪些词」建表，而是反过来为「每个词出现在哪些文档」建表。用户查「向量 数据库 索引」时，引擎不逐篇文档扫描词表，而是直接打开这三个词各自的小表，把三张表里列出的文档号合并起来打分。qdrant 的稀疏向量检索走的就是这条路——每个非零维度（词项、特征）对应一张 `PostingList`，表里装着所有在该维度上有非零权重的点行号与权重。

qdrant 里的 `PostingList` 不是抽象的「词到文档映射」，而是非常具体的 `Vec<PostingElementEx>`：每个元素含 `record_id`（段内点行号）、`weight`（该点在这一维的权重）、`max_next_weight`（表尾方向余下的最大权重，供剪枝用）。整张表按 `record_id` 严格升序排列，所以查询侧的迭代器能顺序推进或二分跳转，倒排与倒排之间也能按行号归并。所有词项的小表由 `InvertedIndex` 装订起来：`InvertedIndexRam` 是一个按 `DimOffset` 下标的 `Vec<PostingList>`，空维度也占一个空表槽，于是「词项编号→倒排表」变成一次数组下标直达。

这个设计把稀疏检索的核心问题拆成两半：一张表内部怎么存、怎么改、怎么跳（本页），以及多张表怎么一起扫、怎么累分（下一页 SearchContext）。理解这一页要抓住三点：表内为什么必须按 `record_id` 有序、写入怎么维护这个有序性和 `max_next_weight`、以及查询怎么只打开命中词的表而不碰其他词。

<figure class="wiki-viz" data-viz="qdrant-posting-list-elements-layout" data-kind="array-segments" data-title="单个词项 PostingList 分段存放的布局图"></figure>

## 一句话职责

把「某个词项在哪些点出现、权重多少」存成一张按 `record_id` 升序排列的小表，并提供顺序推进、按 id 跳转与权重上界信息，让稀疏查询只打开命中词的表就能算分与剪枝。

## 机制是什么

### 它解决什么

**第一，把查询从「扫所有点」变成「只开命中词的表」。** 稀疏向量几乎每点只有少量非零维，若按点存，查询要遍历所有点才能找出哪些点命中查询词。倒排反过来按维存：查询有 N 个非零维，就只取 N 张表。`InvertedIndex::get_batch` 接收一批 `(UserData, DimOffset)`，按编号取到对应表的迭代器交给回调，`SearchContext` 每次查询只持有命中词的表。一个词表为空就不入上下文——没命中的词完全不产生计算。

**第二，让多表归并天然对齐。** 表内 `record_id` 升序，多个词表迭代器的「头部最小 id」就是下一个可能同时命中多词的点。`SearchContext` 反复取各表头部的最小值作为批次起点，多条倒排落在同一个 `record_id` 的分会在同一批分数数组里叠加——这正是「同点多词命中天然合并」的根源，前提是每张表都有序。

**第三，为跳过不可能的候选提供上界。** `PostingElementEx` 比普通元素多存一个 `max_next_weight`：从本元素往后（含本元素）所有权重的最大值。查询侧拿它乘查询权重，得到「这张表接下来最多能贡献多少分」；若这个值还进不了当前 TopK，就把迭代器跳到下一个词表还有更小 id 的位置，整段跳过而不逐条打分。这个剪枝靠的是 `max_next_weight` 的正确维护。

### 它不解决什么

- **不在这一层累分。** `PostingList` 只管存、增删、跳转、迭代，把元素逐个吐给调用方；分数累加在 `SearchContext` 里完成。
- **不做权重归一化或 IDF 变换。** 词权变换由查询侧的 Modifier 决定（后续页），表里的 `weight` 就是写入时该维的原始值。
- **不按权重排序。** 表严格按 `record_id` 排，权重只用于打分与剪枝上界，不决定表内顺序。
- **不负责词项编号到词的映射。** 全局词项编号 `DimId` 到段内局部编号 `DimOffset` 由 `IndicesTracker` 完成（见 f55）；`InvertedIndexRam` 拿到的是已经重映射过的连续偏移。
- **不提供撤销与事务。** 写入直接改表，崩溃恢复靠上层的 WAL 与优化器换段，不是倒排表自己的责任。

### 上下游是谁

- **类型层**：`lib/sparse/src/index/posting_list_common.rs` 定义 `PostingElement`、`PostingElementEx`、`GenericPostingElement<W>` 与 `PostingListIter` trait，以及常量 `DEFAULT_MAX_NEXT_WEIGHT`（负无穷）。
- **表实现层**：`lib/sparse/src/index/posting_list.rs` 的 `PostingList`、`PostingBuilder`、`PostingListIterator`、`upsert`、`delete` 与 `propagate_max_next_weight_to_the_left`。
- **装订层**：`lib/sparse/src/index/inverted_index/mod.rs` 的 `InvertedIndex` trait 暴露 `get_batch`、`posting_list_len_batch`；`inverted_index_ram.rs` 的 `InvertedIndexRam` 用 `Vec<PostingList>` 实现。
- **消费层**：`SearchContext::new` 用 `get_batch` 取命中词的迭代器，`IndexedPostingListIterator` 把表迭代器与查询下标、查询权重绑在一起。
- **文本侧对照**：全文索引的 Tokenizer 用 `StopwordsFilter` 过滤停用词后再 `register_token` 进倒排桶——停用词不建表，正是「热门词表太长」的一种工程回应。

<figure class="wiki-viz" data-viz="qdrant-posting-list-term-to-table" data-kind="graph-relate" data-title="查询词项到对应 PostingList 的指向关系图"></figure>

## 数据结构长什么样

### PostingElementEx：一个表元素三份数据

`PostingElement` 是最朴素的元素：只有 `record_id: PointOffsetType`（u32 行号）与 `weight: DimWeight`（f32 权重），`#[repr(C)]`。`PostingElementEx` 多一个 `max_next_weight: DimWeight`，同样 `#[repr(C)]`，并派生 `FromBytes`、`IntoBytes`、`Immutable`、`KnownLayout`——说明它是落盘布局的一部分，能按字节安全读写。构造函数 `new(record_id, weight)` 把 `max_next_weight` 初始化为 `DEFAULT_MAX_NEXT_WEIGHT`（`f32::NEG_INFINITY`），插入或建表时再由传播逻辑回填。普通迭代器吐出元素时，通过 `From<PostingElementEx> for PostingElement` 丢掉 `max_next_weight`，只保留调用方需要的两列。

### PostingList：连续一段元素

`PostingList` 只包一个字段 `elements: Vec<PostingElementEx>`。一张表对应一个词项：同一个词在哪些点出现，就把那些 `(record_id, weight)` 依次塞进这个向量，按行号升序。`new_one(record_id, weight)` 是单元素表的快捷构造；`Default` 给出空表。`InvertedIndexRam` 里 `postings: Vec<PostingList>` 按 `DimOffset` 编号，空维度也留一个空表——这让 `get_batch` 能用数组下标直达，代价是词表稀疏时有一段空槽。

### PostingBuilder：离线建表时一次排好

`PostingBuilder::add` 只是把元素追加进 `Vec`，`build` 做三件事：先 `sort_unstable_by_key(|e| e.record_id)` 按行号升序排；debug 构建下用 `array_windows` 检查相邻元素是否重复行号，重复直接 `panic!("Duplicate id … in posting list")`；然后从表尾向前扫，给每个元素算 `max_next_weight = max(后继的 max_next_weight, 后继的 weight)`。表尾元素的上界自然是负无穷。这三步把「无序输入」变成「有序且带正确剪枝上界」的可查表。

### PostingListIterator：带跳转能力的游标

`PostingListIterator` 持 `elements: &[PostingElementEx]` 与 `current_index: usize`。`peek` 返回当前元素但不推进，`advance` 前进一步，`len_to_end` 报告剩余长度，`last_id` 给出表尾行号。`skip_to(id)` 在当前位置到表尾的切片上做二分查找：命中就停在相等元素并返回它；没命中就停在第一个大于 id 的位置并返回 `None`——这让查询侧能直接跳到某个批次的起点，而不逐条走过中间所有行。`skip_to_end` 把游标推到表尾。`for_each_till_id` 从当前位置顺序遍历到 id（含），对每个元素回调，是批次累分的热路径。

### 一张表在册子里的位置

把视角拉回整册：`InvertedIndexRam` 的 `postings` 是一维数组，第 i 个槽就是 `DimOffset=i` 的那张表。表内元素三列宽度为 `record_id`(u32)、`weight`(f32)、`max_next_weight`(f32)，其中前两列是真实数据，第三列是加速结构。空槽是一张 `elements` 为空的 `PostingList`，它照样占一个数组下标，只是遍历时不会产出任何元素。这种「密集编号 + 空表占位」的布局，让「词项编号→表」不需要哈希表查找，代价是编号范围很稀时留下一串空槽。

### max_next_weight 的传播不变量

`propagate_max_next_weight_to_the_left(up_to_index)` 从 `up_to_index` 起向左更新：以该元素的 `max(max_next_weight, weight)` 为起点，逐个元素写入，并把起点与当前元素的 `weight` 取大后继续左移；一旦遇到某元素的 `max_next_weight` 已经等于要写的值，就提前返回——因为更左侧的元素按同一递推式已经正确。这条不变量让删除、插入后的修复通常是局部的，不必每次扫完整张可能百万级长度的表。

<figure class="wiki-viz" data-viz="qdrant-posting-list-hot-cold-state" data-kind="collection-state" data-title="热门词与冷门词表此刻长度状态对比图"></figure>

## 怎么实现的

### 第一步：建表从 add 到 build

表可以两条路建成。批量建表走 `PostingBuilder`：逐条 `add(record_id, weight)`，最后 `build()` 一次性排序、去重检查、从尾向前算上界。增量建表走 `PostingList::new_one` 建单元素表，或 `PostingList::default()` 起空表后反复 `upsert`。测试 `test_upsert_matches_builder` 验证了两种路径对同一组元素产出完全相同的表（连 `max_next_weight` 都一致）——这是段加载与在线上传能混用的前提：加载走 builder 复原，上传走 upsert 生长，结果必须可互换。

### 第二步：upsert 的三条分支

`upsert(posting_element)` 先看表尾：`None` 直接压入；表尾 `record_id` 小于新元素就直接追加并向左传播上界——这是顺序上传的快速路径，避开对百万级表做二分。其余情况在整表上 `binary_search_by_key` 找插入点：`Ok(found)` 表示同 id 已存在，权重相同就不动，不同就改权重并向左传播（结构未变，只改权重）；`Err(insert_index)` 表示新 id，`elements.insert` 把右侧元素整体右移，再向左传播上界。三种收尾都归结到同一个传播函数，保证不变量不被破坏。

### 第三步：max_next_weight 向左传播

传播从改动位置开始：`starting_element = elements[up_to_index]`，`max_next_weight = max(starting.max_next_weight, starting.weight)`；然后倒序遍历更左侧元素：若它的 `max_next_weight` 已经等于当前值直接返回；否则写入当前值，并把当前值与它的 `weight` 取大继续左移。测试 `test_upsert_append_stops_propagating_early` 展示了提前退出：原表 `[1:1.0, 2:9.0, 3:2.0]`，追加 `4:0.5` 时，新权重 0.5 小于元素 2 已有的上界 2.0，传播到第 2 位就停，前两位不动——这把一个本该 O(n) 的操作截成常数级。

### 第四步：delete 局部修补

`delete(record_id)` 二分找到元素后 `remove`，表尾元素的上界重置为负无穷；若删除位置左边还有元素，从该位置向左传播；若删的是末尾则从新表尾向左传播。测试 `test_random_delete` 用随机数据反复对比「建表后删除」与「直接建不含该元素的表」：行号与权重序列必须完全一致，`max_next_weight` 允许被删后版本偏大但不得偏小——偏大只会让剪枝保守（少跳一些），偏小则会错误跳过本该打分的候选，破坏正确性。

### 第五步：InvertedIndex 把词表装订成册

`InvertedIndexRam` 的 `postings` 按 `DimOffset` 连续编号，空维度放空表。`get_batch(ids, arena, callback)` 对每个 `(UserData, DimOffset)` 调 `get(id)` 拿到 `&PostingList`，再 `.iter()` 包装成 `PostingListIterator` 交给回调。`SearchContext::new` 正是在这里把查询下标与查询权重绑进 `IndexedPostingListIterator`：只对非空表（`peek()` 与 `last_id()` 都有值）建迭代器，同时收集所有表的首行号最小值与末行号最大值作为扫描范围。空表不入上下文，查询完全不碰它们。

### 第六步：迭代器在查询中怎么被用

`SearchContext::search` 反复取所有表迭代器的头部最小 id 作为批次起点，以 `start_batch_id + ADVANCE_BATCH_SIZE` 与全局最大行号中的较小者为批次终点；`advance_batch` 对每张表调 `for_each_till_id(batch_last_id, ...)`，把落在本批的行号映射到局部数组下标累加权重乘查询权重。表迭代器的 `peek` 让调用方在不推进的情况下看到下一行，`skip_to` 用于剪枝时整段跳过，`len_to_end` 用于判断表是否耗尽、以及挑最长的表放到队首做剪枝。

### 第七步：剪枝靠 max_next_weight

当 TopK 已有足够候选，`SearchContext` 把最长的表换到队首，调 `prune_longest_posting_list(min_score)`：看队首表当前元素，若其余表的最小头部 id 比它大，说明这段行号只有这张表命中，可以单独判断——取 `max(weight, max_next_weight) × query_weight`，若不超过当前门槛，就把迭代器 `skip_to(其余表的最小头部 id)`（有明确下一段时）或直接 `skip_to_end`（队首是唯一表时）。预条件 `reliable_max_next_weight()` 为 `true` 才允许剪枝；压缩表迭代器返回 `false`，因此压缩路径自动关闭剪枝——这是正确性优先于速度的取舍。负查询权重也禁用剪枝，因为两个负数相乘的上界无法用最大权重估计。

### 第八步：文本侧的停用词对照

全文索引的 Tokenizer 在 `tokenize` 阶段用 `StopwordsFilter` 过滤停用词，注释明确说明「搜索侧不应用停用词过滤，若想搜到停用词就要保持索引侧一致」。停用词不进倒排桶，等于从源头不让超长表出现——这与稀疏侧「热门词表太长」是同一个问题的两种工程回答：一边靠 `max_next_weight` 跳过长表的低价值段，一边直接不建停用词表。

### 一张表从建到查的完整链路

写入时，点 42 在词项「索引」这维权重为 0.8 → `IndicesTracker` 把全局词项编号映射成段内 `DimOffset=7` → `InvertedIndexRam::upsert` 定位 `postings[7]` → `PostingList::upsert` 把 `(42, 0.8)` 插入有序位置并向左传播上界 → 段保存时整册倒排落盘。查询时，查询向量在 `DimOffset=7` 上权重 1.2 → `get_batch` 取出这张表的迭代器 → `SearchContext` 把 `(query_weight=1.2, iterator)` 绑成 `IndexedPostingListIterator` → 批次扫到行号 42 时累加 `0.8 × 1.2 = 0.96` 到分数数组下标对应位置 → TopK 判定是否收下。

### 第九步：contains 的双判定与落盘等价

`PostingList::contains(record_id)` 先做一次快速否定：`elements.last().is_some_and(|last| last.record_id >= record_id)`——若表尾行号都小于目标，直接返回 false，不进二分；否则才在整表上 `binary_search_by_key`。这条快路径对「判断最新写入的点是否已索引」很有用，因为新点通常行号最大。`InvertedIndexRam::contains(id, vector)` 更进一步：只查向量第一个维度所在表的 `contains`，注释解释依据是「一个被索引的向量必然出现在它所有维度的表里，空向量永远不被索引」——用一维代表全维，省掉逐维查表。这也说明表内 `contains` 的正确性依赖「同 id 在各维表要么都在、要么都不在」的不变量，而这个不变量由写入侧 `upsert` 同时更新所有维来保证。

### 第十步：迭代器的硬件计量契约

`PostingListIter` trait 里有两个容易被忽略的方法：`element_size()` 与 `set_vector_io_read_unit()`。普通表迭代器的 `element_size()` 返回 `size_of::<DimWeight>()`（4 字节），`set_vector_io_read_unit` 是空操作——注释写明「总在 RAM，没有 VectorIoRead 计数需要缩放」。这两个方法是为压缩表迭代器对称设计的：`SearchContext::search` 开头用 `len_to_end() × element_size()` 估算每张表要遍历的字节数并记入 CPU 指标，压缩表则按自己的元素宽度与 IO 单位计量。普通表通过「返回权重宽度、IO 缩放为空」把自己接进同一套计量框架，上层无需区分存储形态。

### 第十一步：reliable_max_next_weight 的下游影响

`PostingListIterator` 的 `reliable_max_next_weight()` 返回 `true`，这是普通表相对压缩表的关键优势。下游 `SearchContext::new` 把它与「查询权重全非负」相与得到 `use_pruning`；`search` 主循环里只有 `use_pruning` 为真且 TopK 已满时才调用 `prune_longest_posting_list`。换句话说，表内那个额外的 f32 字段（25% 空间开销）换来的就是这条跳过整段低价值候选的路径。删除后上界允许偏大（保守）但不允许偏小（危险），正是为了保护这条依赖——偏大只让剪枝少跳一些，偏小会错误跳过本该进 TopK 的点。

### 第十二步：len_to_end 的两个用途

`PostingListIterator::len_to_end()` 返回 `elements.len() - current_index`，在 `SearchContext` 里承担两个角色。一是剪枝前的排序：`promote_longest_posting_lists_to_the_front()` 用 `max_by` 按 `len_to_end()` 找剩余元素最多的表换到队首，因为长表的可跳段最长、剪枝收益最大。二是批次后的存活判断：`retain(|p| p.len_to_end() != 0)` 把吐完的表移除，让后续 `next_min_id` 只看还活着的表。一个朴素的「剩余长度」方法同时服务于剪枝排序与收敛判断，是这张表迭代接口设计得紧凑的体现。

### 第十三步：skip_to_end 与批次收尾

`skip_to_end()` 把 `current_index` 直接设成 `elements.len()`。它有两个调用点：`skip_to` 找不到目标且已越过表尾时把游标推到底；以及剪枝时判断「队首是唯一表且贡献上界不够」后整表跳过。之后 `len_to_end()` 变 0，该表在下一轮 `retain` 里被移除。这个「一次性推到底」让剪枝不必逐元素推进——跳过的代价是 O(1)，而不是 O(被跳过的行数)，这正是长表剪枝能省下大量计算的原因。

### 第十四步：两条建表路径的等价测试

`test_upsert_matches_builder` 用一个随机循环把三条路径产出对齐：同一组 `(id, weight)` 分别走 `PostingBuilder::build`（全量排序）、按升序逐条 `upsert`、以及打乱顺序逐条 `upsert`，断言三张 `PostingList` 完全相等，连 `max_next_weight` 都一致；还额外测试「先整体加 1.0 再改回原值」的覆盖路径最终也收敛到同一张表。这个测试不是形式主义：段加载走 builder、在线上传走 upsert，若两条路径结果有差异，换段后同一查询会返回不同分数——等价性是「读取路径无需知道表是怎么来的」的前提，也是整套增量写入正确性的地基。

### 第十五步：build 的 debug 去重与发布构建的差别

`PostingBuilder::build` 的重复行号检查包在 `#[cfg(debug_assertions)]` 里：debug 构建用 `array_windows()` 找相邻相等 id，`panic!("Duplicate id {} in posting list")`；发布构建则完全跳过这段，不检查。这与 f55 里 `SparseVector::new` 的 `validate` 不同——后者是运行期校验，写入时无论 debug 还是 release 都拒绝重复下标。倒排表之所以敢只靠 debug 断言，是因为它的输入来自已经过 `IndicesTracker` 重映射、且每个点只写一次的段内行号：同一 id 在同一维表里出现两次，只可能是写入逻辑出错，属于开发期就该暴露的 bug，而非用户数据能触发的情况。发布构建省掉这笔 O(n) 检查，把信任放在上游约束上。

### 第十六步：upsert 表尾快速路径的缓存收益

`upsert` 的第一个分支不只是省一次二分：源码注释点明，百万级元素的表里二分要走访 `log2(len)` 条缓存行，而顺序上传时新点行号总在表尾，直接 `elements.last()` 比较后 `push` 只碰一条缓存行。追加后再调一次 `propagate_max_next_weight_to_the_left(len-1)` 向左更新上界，但这条传播遇到「已持有目标值」的元素就提前返回——若追加的权重被右侧已有更大权重支配，传播几乎立刻停。两处优化叠加，让「顺序写入百万点」这条最常见路径接近 O(1)，而中间插入的慢路径只在乱序写入时才付代价。

### 第十七步：skip_to 的 Ok 与 Err 两种落点

`PostingListIterator::skip_to(id)` 在当前位置到表尾的切片上二分：`Ok(found_offset)` 表示找到了相等行号，`current_index += found_offset` 后返回该元素的克隆；`Err(insert_index)` 表示没找到，`current_index += insert_index` 后返回 `None`，游标停在第一个大于 id 的元素上。这两种落点对调用方都关键：`SearchContext::advance_batch` 靠它把每张表推进到批次起点附近，靠 `for_each_till_id` 把落在本批的元素全吐出来；`prune_longest_posting_list` 靠它把长表直接跳到「其余表的最小头部 id」。若 `Err` 时游标停在小于 id 的元素上，批次就会重复累加；源码用二分插入点精确落在下一个更大元素，避免了这个陷阱。

## 一次操作里数据怎么变

### 一条顺序上传

点行号 1、2、5、3、8、10... 依次带权重进来，每次 `upsert` 前先看表尾：行号递增时直接 `push`，只向左传播上界。表始终保持 `[1,2,3,5,8,10,...]` 的升序，且每个元素的 `max_next_weight` 从表尾负无穷向左递推正确。这正是 `test_upsert_matches_builder` 中「ascending ids, which is what an upload does」的场景——顺序写是最廉价的路径。

### 一次中间插入

已有 `[1:1.0, 3:3.0, 5:5.0]`，插入 `4:4.0`：表尾 5 > 4 走二分，`Err(3)` 找到插入位，`insert` 把 5 右移，表变 `[1,3,4,5]`，然后从新元素左侧向左传播——测试断言前四个元素的上界都变成 5.0，因为 4.0 之后最大权重仍是 5.0。若插入的权重更大（如 `4:6.0`），上界会变 6.0 并一路传播到表头。

### 一次权重覆盖

已有 `[1:1.0, 2:2.0, 3:3.0]`，`upsert(2, 4.0)`：二分 `Ok(1)` 命中同 id，权重从 2.0 改为 4.0，结构未变。测试 `test_upsert_update` 断言元素 1 的上界从 3.0 变 4.0（因为右边出现了更大的权重），而元素 2 自身的上界仍是 3.0（它右边只有 3.0）——注意 `max_next_weight` 表示「严格在后面的最大权重」，不含自身，所以查询侧取 `max(weight, max_next_weight)` 才覆盖全部余下元素。

### 一次删除后的修补

随机测试反复做「建表 → 删一个 id」与「建不含该 id 的表」对比：行号序列与权重序列必须一致；上界允许偏大但不得偏小。偏大意味着剪枝更保守（少跳一些候选，结果不变），偏小会错误跳过——这条不对称的容错是理解为什么删除后只要求「上界不偏小」的关键。

### 一次查询的批次推进

查询有词项 A、B、C 三张表，头部行号分别是 5、7、9：`next_min_id` 取 5 作为批次起点，批次终点取 `5 + 10000`（ADVANCE_BATCH_SIZE）与全局最大行号中较小者。`advance_batch` 把三张表中落在 `[5, end]` 的元素全部累加进同一分数数组；批次结束 `retain` 掉耗尽的表，重新取最小头部 id 作为下一批起点。若某批后只剩 B 一张表，`process_last_posting_list` 走单表快路径，不再维护分数数组，直接逐元素判门槛入 TopK。

### 一次剪枝跳过

TopK 门槛升到 4.0，最长表 A 当前元素行号 20、权重 0.5、`max_next_weight=3.0`，查询权重 2.0，其余表下一最小行号 50。行号 20..49 只有 A 命中，A 能贡献的最大分是 `3.0 × 2.0 = 6.0`——仍可能超过 4.0，不能剪。若门槛升到 7.0，`6.0 <= 7.0`，A 的迭代器直接 `skip_to(50)`，整段 20..49 不打分。这个判断依赖 `max_next_weight` 的正确性；压缩表不提供可靠上界，自动关闭这条路径。

## 关键取舍

**按 record_id 排序 vs 按权重排序。** 表必须按行号升序，才能让多表归并对齐批次、让 `skip_to` 用二分跳转；权重顺序对查询没用。代价是插入中间行号要整体右移，不如追加便宜——源码用「表尾快速路径 + 二分插入慢路径」把顺序上传的常见情形优化到 O(1) 追加。

**每元素多存一个 max_next_weight vs 剪枝时现算。** 每个元素多一个 f32（25% 空间开销）换来可跳过整段低价值候选的能力；对热门词的长表，这通常省下大量打分。删除后上界只保证不偏小、允许偏大，进一步降低维护成本。

**空维度也留表槽 vs 稀疏字典。** `Vec<PostingList>` 按连续 `DimOffset` 下标，空维度留空表，取表是数组下标直达；代价是词表分布的尾部可能有空槽。这与 `IndicesTracker` 把全局稀疏 id 重映射成连续偏移是配套的——重映射已经把「稀疏」压缩到连续编号空间。

**builder 全量重建 vs upsert 增量维护。** 两条路径并存且结果等价：加载快照走 builder（一次排序算上界），在线上传走 upsert（逐条维护）。用测试钉死等价性，换段时读取路径无需区分表是怎么来的。

**可靠上界 vs 压缩率。** 普通表提供 `reliable_max_next_weight() = true`，可以做剪枝；压缩表返回 `false`，搜索时少一层优化但省更多内存。这是下一页压缩倒排必须接受的代价。

## 边界与常见误解

- **以为 `PostingList` 里存的是点的外部 id。** 不是。存的是段内行号 `PointOffsetType`（u32），外部 id 到行号的映射由 `IdTracker` 负责。
- **以为一张表按权重排序。** 不是。严格按 `record_id` 升序；权重只参与打分与 `max_next_weight` 上界。
- **以为 `max_next_weight` 包含元素自身。** 不包含。它是「严格在后面的最大权重」，所以查询侧取 `max(weight, max_next_weight)`。
- **以为一次 upsert 总是 O(1)。** 只有追加到表尾才是快速路径；插到中间要二分定位并整体右移，百万级表上这是最贵的操作。
- **以为删除会把上界修正得一模一样。** 不会。测试允许删除后上界偏大（剪枝更保守），只要求不偏小（否则会错误跳过候选）。
- **以为空维度没有表。** `InvertedIndexRam` 里空维度也有一个空 `PostingList` 槽，只是 `SearchContext::new` 不会为它建迭代器。
- **以为剪枝对所有表都开着。** 不是。压缩表迭代器的 `reliable_max_next_weight()` 返回 `false`，负查询权重也会禁用剪枝——上界不可靠时宁可不跳。
- **以为停用词在搜索时才过滤。** Tokenizer 的注释明确说搜索侧不应用停用词过滤；停用词在索引侧就不进倒排桶，两侧语义必须一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `lib/sparse/src/index/posting_list.rs` | `PostingList` / `PostingBuilder` / `PostingListIterator` / `upsert` / `propagate_max_next_weight_to_the_left` | 表结构、建表、游标与增删维护 |
| `lib/sparse/src/index/posting_list_common.rs` | `PostingElementEx` / `DEFAULT_MAX_NEXT_WEIGHT` / `PostingListIter` | 元素布局、上界初值与迭代器契约 |
| `lib/sparse/src/index/inverted_index/mod.rs` | `InvertedIndex` / `get_batch` / `posting_list_len_batch` | 词项到表的装订接口 |
| `lib/sparse/src/index/inverted_index/inverted_index_ram.rs` | `InvertedIndexRam` / `postings` / `get` | 按 `DimOffset` 下标的 `Vec<PostingList>` |
| `lib/sparse/src/index/search_context.rs` | `SearchContext` / `IndexedPostingListIterator` / `prune_longest_posting_list` | 表的消费方：批次扫描与上界剪枝 |
| `lib/segment/src/index/field_index/full_text_index/tokenizers/mod.rs` | `Tokenizer` / `StopwordsFilter` | 文本侧停用词不建表的对照 |

## 参考

- [Qdrant 源码仓库](https://github.com/qdrant/qdrant)：`lib/sparse/src/index/posting_list.rs` 的直接出处。
- [倒排索引原理](https://en.wikipedia.org/wiki/Inverted_index)：词项到文档映射的经典背景。
- [Qdrant 稀疏向量文档](https://qdrant.tech/documentation/concepts/vectors/#sparse-vectors)：用户侧稀疏向量如何映射到倒排检索。

## 与主核 / AI 的关系

主核（`engine/db/`）若要为 agent 的词项检索加倒排能力，这一页给出四条可迁移经验。

1. **倒排表按文档行号排序，不按权重。** 多表归并才能对齐批次，`skip_to` 才能用二分跳转；权重只用于打分与上界。
2. **给每个元素存一个后缀权重上界，让长表可跳。** 多花 25% 空间换来跳过整段低价值候选，对热门词收益远大于成本。
3. **增量与全量两条建表路径必须结果等价。** 用测试钉死 `upsert` 与 `PostingBuilder` 输出一致，换段与在线写才能共用同一套读取逻辑。
4. **上界不可靠时宁可不剪枝。** 压缩表与负权重都关闭剪枝——正确性优先于速度，是这条机制最重要的边界。
