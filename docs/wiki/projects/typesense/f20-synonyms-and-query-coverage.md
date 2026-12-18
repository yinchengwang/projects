---
project: typesense
feature: synonyms-and-query-coverage
title: 同义词与查询覆盖：词组哈希成 key、递归展开替代词，覆盖规则再改写查询
page_type: feature
schema_version: 2
refs:
  - path: include/synonym_index.h
    symbols: [synonym_t, SynonymIndex, get_hash, synonym_reduction, add_synonym, remove_synonym, synonym_definitions, synonym_index]
  - path: src/synonym_index.cpp
    symbols: [synonym_reduction_internal, synonym_reduction, add_synonym, remove_synonym]
  - path: src/index.cpp
    symbols: [do_synonym_search, check_for_overrides, process_filter_overrides, q_pos_synonyms]
---

# 同义词与查询覆盖：词组哈希成 key、递归展开替代词，覆盖规则再改写查询

## 先讲个场景

运营在后台配了一条同义词：`iphone` 与 `apple phone` 是一组。用户输入 `iphone 15` 时，希望搜到标题写着 `apple phone 15` 的商品；用户输入 `apple phone 15` 时，也希望搜到写着 `iphone 15` 的商品。听起来像「把每个词换成它的同义词」，但这里藏着一个不能按单词处理的点：`apple phone` 是两个词，而 `iphone` 是一个词。如果按单词替换，把 `apple` 和 `phone` 各自当同义词，那 `apple watch` 也会被错误地扩成 `iphone watch`。所以同义词必须按**词组**匹配——只有连续两个词恰好是 `apple phone` 时才触发，单独出现 `apple` 不算。

另一件常被混在一起的事是「查询覆盖」。运营还可以写一条规则：当查询里出现 `best` 时，只搜 `category:phone` 这个过滤条件，并把 `best` 从查询词里吸收掉；或者把某些商品固定置顶、某些商品屏蔽。用户看到的仍是自己输入的句子，但真正发给倒排索引的词与过滤条件已经被规则改写过。这一页讲清两套机制：同义词怎样把词组变成可查找的键、替换后为什么还要递归、以及覆盖规则怎样在不改用户输入的前提下改写查询。

<figure class="wiki-viz" data-viz="typesense-synonym-hash-graph" data-kind="graph-relate" data-title="SynonymIndex 的词组哈希到同义词条目的映射"></figure>

## 一句话职责

`SynonymIndex` 把每条同义词定义的词组（或 root）用顺序敏感的滚动哈希编成一个 64 位 key，查询时 `synonym_reduction` 在查询词的所有滑动窗口上找匹配并把命中词组替换成组内其它写法，递归到不再变化为止；`do_synonym_search` 把每个替换结果当作一条独立查询跑同一套模糊检索再合并；`check_for_overrides` 则在覆盖规则里吸收匹配到的查询词并改写过滤条件。它不负责给同义词组打分，也不改变原查询的排序权重。

## 机制是什么

### 它解决什么

**第一，解决多词同义词的边界问题。** `apple phone` 必须作为一个整体匹配，不能拆成两个独立词。源码用「词组 token 序列的滚动哈希」做 key，只有连续窗口的哈希与定义里的词组哈希相等才命中；`apple` 单独出现时窗口哈希与 `apple phone` 不同，自然不触发。

**第二，解决链式同义词的传递。** 如果配了 `iphone ↔ apple phone` 与 `apple phone ↔ smartphone`，用户输入 `iphone` 时希望也能扩到 `smartphone`。`synonym_reduction_internal` 每替换一次就把新词序列再喂给自己，用 `processed_syn_hashes` 记录已经处理过的哈希，既让传递成立，又挡住环形定义导致的无限递归。

**第三，解决「扩召回」与「改结果」的分离。** 同义词只是把查询扩成多个变体分别检索，再合并结果，并不改写原查询的评分公式；覆盖规则（override）才做「吸收词 + 改写过滤条件 / 置顶 / 屏蔽」这类强干预。两条路径在 `process_filter_overrides` 附近汇合：注释明确说会先试原始查询、再试同义词变体，直到某条规则匹配。

### 它不解决什么

**其一，不做双向自动对称的持久化展开。** `add_synonym` 只把定义按 `root` 或 `synonyms` 词组哈希登记到 `synonym_index`，查询时由 `synonym_reduction_internal` 在命中窗口上把组内**其它**写法逐个替换（`syn_def_hash == syn_hash` 时跳过自身）。同义词组里谁与谁互通由定义里的写法共同决定，不是把每个词都建成独立入口。

**其二，不改变原查询的候选集。** `synonym_reduction` 的 `results` 只收集替换后的变体；原始查询由调用方单独搜索，`q_synonyms` 里不包含原词序列。所以同义词只做「额外再搜几遍」，不会让原查询消失。

**其三，不负责分词策略本身。** `synonym_t::parse` 与 `get_hash` 都依赖 `Tokenizer(synonym, true)` 的分词结果；分词不同，哈希就不同。中文是否按字切、大小写与分隔符怎么处理，都由上游 tokenizer 决定，同义词层只认 token 序列。

**其四，不保证规则与同义词的先后覆盖所有组合。** `process_filter_overrides` 对静态过滤规则按「先原始查询、再同义词变体」的顺序尝试，命中第一条就返回；它不是把所有规则与所有变体的笛卡尔积都试一遍。

### 上下游是谁

上游是集合级 API：用户通过 synonyms 接口写入 `synonym_t`，`Collection` 调用 `SynonymIndex::add_synonym` 同时更新内存里的 `synonym_definitions` / `synonym_index` 与 Store 里的 `$CY_<collection>_<id>` 键。查询侧 `Index::search` 在拿到查询词后调 `synonym_index->synonym_reduction(q_include_tokens, q_synonyms)` 得到变体列表，再在 `do_synonym_search` 里对每个变体调 `fuzzy_search_fields`，结果并入 `all_result_ids`。覆盖规则侧 `process_filter_overrides` 调 `check_for_overrides` 吸收匹配词并改写 `filter_by`。

## 数据结构长什么样

### synonym_t：一条同义词定义

`synonym_t` 有三个字段：`std::string id`（定义主键）、`std::vector<std::string> root`（可选根词组，空表示没有单独 root）、`std::vector<std::vector<std::string>> synonyms`（若干条词组写法，每条是已分词的 token 数组）。注意 `synonyms` 是二维向量：外层是「几种写法」，内层是「这种写法由哪几个词组成」。`parse` 把 JSON 里的每个字符串用 `Tokenizer(synonym, true)` 切成 token 数组，因此 `"apple phone"` 存成 `["apple","phone"]` 两个 token，而不是一个带空格的字符串。`to_view_json` 则把 token 数组用空格拼回去展示给用户。

### SynonymIndex：两张稀疏哈希表

`SynonymIndex` 的核心是两张 `spp::sparse_hash_map`：

| 字段 | 类型 | 键 | 值 | 作用 |
|---|---|---|---|---|
| `synonym_definitions` | `sparse_hash_map<string, synonym_t>` | 定义 id | 完整定义 | 按 id 取定义、删除、列举 |
| `synonym_index` | `sparse_hash_map<uint64_t, vector<string>>` | 词组哈希 | 定义 id 列表 | 查询时按词组快速定位定义 |
| `store` | `Store*` | `$CY_<collection>_<id>` | JSON | 持久化到磁盘 |
| `mutex` | `shared_mutex` | — | — | 读共享、写独占 |

为什么 `synonym_index` 的值是 `vector<string>` 而不是单个 id：多条同义词定义可以包含同一个词组，例如 `{iphone, apple phone}` 与 `{apple phone, smartphone}` 都登记了 `apple phone` 的哈希，查询命中这个哈希时必须把两条定义都展开。

### get_hash：顺序敏感的滚动哈希

`synonym_t::get_hash(tokens)` 从 `hash = 1` 开始，对每个 token 用 `StringUtils::hash_wy` 算出 64 位哈希，第一个直接赋值，之后用 `hash_combine(hash, token_hash)` 合并。这是顺序敏感的：`["apple","phone"]` 与 `["phone","apple"]` 的哈希不同，因此 `apple phone` 不会匹配 `phone apple`。`synonym_reduction_internal` 在查询侧用完全相同的公式计算每个窗口的 `syn_hash`，两边必须逐字节同源，否则永远查不到。

### 查询侧的两个容器

`q_pos_synonyms` 的类型是 `std::vector<std::vector<token_t>>`：每个元素是一条替换后的完整查询词序列（带位置、前缀标记等）。`syn_orig_num_tokens` 记录原始查询的词数，传给 `fuzzy_search_fields` 用于计算评分时的词数基准。`processed_syn_hashes` 是 `std::set<uint64_t>`，在一次 `synonym_reduction` 调用内共享，记录已处理过的词组哈希与组成词的哈希。

### 字段宽度与所有权

`synonym_t` 里 `id` 是一个 `std::string`（32 字节对象头，堆上存字符），`root` 与 `synonyms` 都是 `std::vector`（各 24 字节），实际 token 字符串另行分配。`synonym_index` 的值是 `std::vector<std::string>` 而不是 `std::vector<const synonym_t*>`：查询时先按 id 去 `synonym_definitions` 取定义，避免定义被删除后倒排里留下悬垂指针。两张表都受 `mutable std::shared_mutex mutex` 保护——`get_synonyms` / `get_synonym` 用 `shared_lock` 允许并发读，`add_synonym` / `remove_synonym` 用 `unique_lock` 独占写，所以查询热路径不会被写入阻塞，但写定义会短暂挡住所有查询。

`synonym_reduction_internal` 的递归参数里，`start_window_size` 与 `start_index_pos` 决定下一层从哪继续：进入递归时传的是当前 `window_len` 与 `start_index`，因此替换后的新词组仍会从同一位置、同一窗口宽度继续被检查，能发现「替换后恰好拼出另一个同义词」的情况。`results` 是输出参数，调用方每次新建一个空 `vector<vector<string>>` 传入，`q_synonyms` 里的每个元素都是完整的、可独立执行的查询词序列，而不是「原查询 + 补丁」的增量描述。

<figure class="wiki-viz" data-viz="typesense-synonym-reduction-steps" data-kind="step-machine" data-title="synonym_reduction_internal 的递归替换"></figure>

## 怎么实现的

### 第一步：解析定义并按词组哈希登记

`add_synonym` 先检查 `synonym_definitions` 里是否已有同 id，有就先 `remove_synonym` 做 upsert。然后在写锁下写入 `synonym_definitions[id] = synonym`。登记索引时分两种情况：若 `synonym.root` 非空，只把 `root` 的哈希登记一次；否则对 `synonym.synonyms` 里的**每一条**词组各算一次哈希，把 id 压进对应列表。这个分支说明 root 是「唯一入口词组」，而 synonyms 是「互为同义词的多条写法」——配了 root 时只有 root 能被查询命中，其它写法是替换目标；不配 root 时每条写法都能作为入口。

### 第二步：落盘与删除

写锁释放后，`store->insert(get_synonym_key(collection_name, id), synonym.to_json().dump())` 把定义存进 Store，键前缀是 `COLLECTION_SYNONYM_PREFIX`（`"$CY"`）。失败返回 500。`remove_synonym` 反向执行：先 `store->remove`，再按 root 或每条 synonyms 的哈希从 `synonym_index` 里 `erase`，最后删 `synonym_definitions`。注意 `erase(hash)` 是整键删除——如果两条定义共享同一个词组哈希，删除其中一条会把共享的哈希项一并删掉，这是源码当前实现的边界，新增定义后需要重新登记。

### 第三步：synonym_reduction 的入口与空定义短路

`synonym_reduction(tokens, results)` 先判 `synonym_definitions.empty()`，没有同义词直接返回空结果。否则建一个空的 `processed_syn_hashes`，以 `start_window_size = tokens.size()`、`start_index_pos = 0` 调 `synonym_reduction_internal`。从最大窗口开始往下试，保证优先匹配最长的词组（例如 `apple phone` 优先于单独匹配 `apple`）。

### 第四步：滑动窗口算哈希并查表

`synonym_reduction_internal` 外层 `window_len` 从 `start_window_size` 递减到 1，内层 `start_index` 从 `start_index_pos` 递增到窗口末尾不越界。对每个窗口逐 token 算 `syn_hash`（第一个 token 赋值、后续 `hash_combine`），同时收集每个 token 的哈希 `syn_hashes`。然后 `synonym_index.find(syn_hash)`：找不到或 `processed_syn_hashes` 已含该哈希就跳过。

### 第五步：替换词组并跳过自身

命中后对 `syn_ids` 里的每条定义、每条 `syn_def_tokens` 写法，构造 `new_tokens = 前缀 + 该写法 + 后缀`。同时算 `syn_def_hash`：如果等于当前窗口哈希 `syn_hash`，说明这条写法就是命中的写法本身，`continue` 跳过（否则会自己替换自己、无限循环）。否则把 `syn_def_hash`、`syn_hash`、两种写法的各 token 哈希全部塞进 `processed_syn_hashes`，置 `recursed = true`，递归调用 `synonym_reduction_internal(new_tokens, window_len, start_index, ...)`。

### 第六步：递归与结果收集

递归返回后继续尝试同一窗口的其它写法。全部循环结束后，若 `!recursed && !processed_syn_hashes.empty()`，把当前 `tokens` 压进 `results`——也就是说，只有「已经替换过且不能再替换」的词序列才作为变体输出。若 `recursed` 为真，说明子递归已经处理了这条路径，当前层不重复输出。若整个查询没有任何匹配，`processed_syn_hashes` 为空，同样不输出任何变体。这个条件保证了 `results` 里只有真正发生过同义词替换的完整查询。

### 第七步：do_synonym_search 把每个变体当独立查询

`Index::search` 里先对原始查询词调 `synonym_reduction` 填 `q_pos_synonyms`；若为空则不同义词搜索。非空时 `do_synonym_search` 遍历 `q_pos_synonyms`，对每个变体清空 `query_hashes`，调 `fuzzy_search_fields`——与原始查询走同一套模糊搜索、过滤、排序与收集器，只是查询词序列不同，并把 `syn_orig_num_tokens` 传进去作为评分基准。结果累加到 `all_result_ids` / `actual_topster`，最后 `collate_included_ids` 把 curated 的 included_ids 合并进来。这解释了「同义词是扩召回」：原查询的结果还在，变体只往候选池里加文档。

### 第八步：check_for_overrides 吸收匹配词

覆盖规则侧 `resolve_override` 处理占位符时，对每个字段调 `check_for_overrides`。它从 `window_len = tokens.size()` 递减、`start_index` 递增，构造 `window_tokens`（最后一个 token 标 `is_prefix=true`），先调 `search_field` 拿近似结果，再用 `posting_t::get_exact_matches` 把结果收窄到精确匹配。若 `exact_strt_size != 0`，把命中的窗口词从 `tokens` 里移除、记进 `absorbed_tokens` 与 `field_absorbed_tokens`，返回 true。`slide_window` 为 false 时只试最大窗口一次，对应「后续字段必须精确匹配」的规则语义。

### 第九步：规则改写过滤条件与移除词

`process_filter_overrides` 遍历每条 override：静态规则调 `static_filter_query_eval` 把规则里的 `filter_by` 合进本次查询的 filters，若规则带 `remove_matched_tokens`，再按规则查询词集合从 `query_tokens` 里删掉匹配词。动态查询规则则拆出占位符，先调 `resolve_override` 算出各字段吸收的词，把 `{field}` 占位符用吸收词拼出的字符串替换进 `filter_by_clause`。两条分支都只在规则真正匹配时生效，未匹配则继续试下一条。

<figure class="wiki-viz" data-viz="typesense-override-branch-flow" data-kind="flow-chart" data-title="check_for_overrides 的 exact/包含匹配分支"></figure>

## 一次操作里数据怎么变

设集合配了两条定义：`s1 = {root: ["iphone"], synonyms: [["iphone"], ["apple","phone"]]}` 与 `s2 = {synonyms: [["apple","phone"], ["smartphone"]]}`，没有 root。`add_synonym` 后 `synonym_index` 里有 `hash(["iphone"]) → [s1]`、`hash(["apple","phone"]) → [s1, s2]`、`hash(["smartphone"]) → [s2]`。

用户输入 `iphone 15`，分词后 `tokens = ["iphone","15"]`，`syn_orig_num_tokens = 2`。

| 步 | 窗口 | 动作 | 变化 |
|---|---|---|---|
| 1 | `["iphone","15"]`（len=2） | 算哈希查表 | 未命中 |
| 2 | `["iphone"]`（start=0,len=1） | 命中 `s1` | 写法 `["iphone"]` 哈希相同跳过；写法 `["apple","phone"]` 替换成 `["apple","phone","15"]` |
| 3 | 递归 `["apple","phone","15"]` | len=2 窗口 `["apple","phone"]` 命中 `s1`、`s2` | `s1` 的 `iphone` 写法替换回 `["iphone","15"]` 但哈希已处理跳过；`s2` 的 `["smartphone"]` 替换成 `["smartphone","15"]` |
| 4 | 递归 `["smartphone","15"]` | 窗口 `["smartphone"]` 命中 `s2` | `apple phone` 写法替换成 `["apple","phone","15"]`，哈希已处理，不再展开 |
| 5 | 收集 | `!recursed` 的分支输出 | `results = [["apple","phone","15"], ["smartphone","15"]]` |

最终 `q_pos_synonyms` 有两条变体，`do_synonym_search` 分别跑一遍检索，连同原始 `iphone 15` 的结果一起并入候选池。注意变体里不含原始 `["iphone","15"]`——原始查询是调用方另外搜的。

<figure class="wiki-viz" data-viz="typesense-synonym-candidates-diff" data-kind="state-diff" data-title="同义词开启前后一次查询的候选集"></figure>

如果 `processed_syn_hashes` 不去重，第 3 步里 `s1` 的 `iphone` 写法会把 `[apple,phone,15]` 又替换回 `[iphone,15]`，再命中 `s1` 继续换出去，形成无限递归；`s1` 与 `s2` 共享 `apple phone` 词组时，两条定义还会互相触发。源码在递归前把 `syn_hash`、`syn_def_hash` 与两种写法的各 token 哈希都塞进集合，下一次窗口算出相同哈希时直接跳过，于是「链式传递」与「环形终止」用同一份集合同时解决。另外注意第 1 步 len=2 的窗口未命中是正常的：`synonym_index` 的 key 是整段词组哈希，`[iphone,15]` 不是任何定义的写法，只有缩到 len=1 的 `[iphone]` 才匹配 `s1` 的 root。

再看覆盖规则：规则 `query: "best", filter_by: "category:phone", remove_matched_tokens: true`。用户输入 `best iphone`。`process_filter_overrides` 先对原始查询试 `static_filter_query_eval`：规则词 `best` 与查询词匹配，返回 true；因为 `remove_matched_tokens` 为真，按规则词集合删掉 `best`，`query_tokens` 变成 `["iphone"]`，同时 filters 里追加 `category:phone`。随后同义词展开仍基于剩下的 `["iphone"]` 进行，所以最终是「在 phone 类目里搜 iphone 及其同义词」。如果先删词再匹配同义词，顺序没有影响；但如果规则本身依赖被同义词替换过的词，源码的注释说明会先试原始查询、再试变体。

把两次改写叠起来看：用户输入的 `best iphone` 先被覆盖规则吸收掉 `best` 并注入类目过滤，再对剩下的 `iphone` 做同义词展开得到 `apple phone` 与 `smartphone` 两条变体，最终三条查询（原词加两条变体）都在 `category:phone` 过滤条件下检索，结果合并去重后由同一个收集器按原有评分排序返回。全程用户看到的输入没有被修改，变的是发给倒排索引的词序列与过滤条件。

## 关键取舍

### 取舍一：用顺序敏感哈希而非逐词展开

把多词同义词按整段 token 序列哈希，换来的是「只有连续词组完全匹配才触发」的精确边界；代价是词序不同就不匹配（`phone apple` 不触发），且哈希冲突理论存在但用 64 位 `hash_wy` 组合后概率极低。换成按单词分别建同义词表，实现更简单，但 `apple watch` 会被错误地扩成 `iphone watch`——召回扩大却引入大量误匹配，这在电商搜索里比漏召回更难接受。

### 取舍二：递归展开 + 已处理哈希集合

递归让链式同义词能传递到传递闭包，`processed_syn_hashes` 防止环形定义死循环；代价是定义复杂时变体数量可能指数膨胀（每个可替换窗口 × 每条写法）。源码没有在展开阶段设上限，靠查询词数与定义规模自然约束。换成只展开一层，最坏情况可控但链式定义失效；换成展开时去重所有中间序列，则需要保存完整序列集合，内存更大。

### 取舍三：变体分别检索再合并，而不是把变体塞进同一查询

`do_synonym_search` 对每个变体完整跑一遍 `fuzzy_search_fields`，保证每个变体的评分、排序、过滤语义与原查询完全一致；代价是查询成本乘以变体数。换成把同义词词项以 OR 形式塞进一次查询，只需一趟扫描，但评分会把不同变体的命中混在一起、难以区分「原词命中」与「同义词命中」的权重，也会让 typo 预算与词数基准失真。

### 取舍四：覆盖规则先试原查询再试变体

`process_filter_overrides` 的注释明确了这个顺序：原始查询优先，命中即返回；只有原查询没命中规则才继续试同义词变体。好处是规则语义稳定、不会被同义词意外触发；代价是「用户输入 A、A 的同义词 B 命中规则」这种情况要等原查询不匹配才会走到 B。反过来先试变体，则同义词可能悄悄改变过滤条件，更难排查。

## 边界与常见误解

**误解一：以为同义词是逐词替换。** 实际 key 是连续 token 序列的滚动哈希，`apple phone` 只有作为相邻两词出现才命中；单独出现 `apple` 不会触发这条定义。`synonym_t::parse` 也是先分词再按 token 数组存。

**误解二：以为同义词会修改原查询。** 实际 `synonym_reduction` 只输出替换后的变体到 `results`，原始词序列由调用方单独搜索；`q_pos_synonyms` 不含原序列。所以原查询的结果不会因同义词而减少。

**误解三：以为配了 root 后组内每条写法都能作为查询入口。** `add_synonym` 里 `root` 非空时只登记 `root` 的哈希，其它写法只在命中 root 后被替换出去；只有 `root` 为空时才把每条 synonyms 都登记为入口。

**误解四：以为环形同义词会无限递归。** `processed_syn_hashes` 在递归前把当前窗口、目标写法以及两者的各 token 哈希都加入集合，再次遇到同一哈希直接跳过；`syn_def_hash == syn_hash` 也显式跳过自身。没有这层保护，`a ↔ b` 会无限互替。

**误解五：以为 `check_for_overrides` 只做前缀匹配。** 它从最长窗口往下滑，先 `search_field` 拿候选再用 `get_exact_matches` 收窄到精确匹配；`is_prefix` 只标在窗口最后一个 token 上。只有 `slide_window` 为真时才滑动，后续字段被要求精确匹配。

**误解六：以为删除一条同义词定义只影响它自己。** `remove_synonym` 对每个词组哈希执行 `synonym_index.erase(hash)` 整键删除；若两条定义共享同一个词组哈希，共享项会被一并删掉。这是源码当前的边界，需要共享词组时应重新登记剩余定义。

**误解七：以为同义词能改变排序。** `do_synonym_search` 把变体结果并入同一候选池后由统一的收集器排序；同义词只增加候选，不改变评分公式，也不给同义词命中额外加权。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/synonym_index.h` | `synonym_t` / `get_hash` | 定义结构、词组哈希公式 |
| `include/synonym_index.h` | `SynonymIndex` / `synonym_definitions` / `synonym_index` | 两张哈希表与读写锁 |
| `src/synonym_index.cpp` | `synonym_reduction_internal` / `synonym_reduction` | 滑动窗口匹配、递归替换、变体收集 |
| `src/synonym_index.cpp` | `add_synonym` / `remove_synonym` | 定义登记、root/synonyms 分支与落盘 |
| `src/index.cpp` | `do_synonym_search` / `q_pos_synonyms` | 变体分别检索并合并结果 |
| `src/index.cpp` | `check_for_overrides` | 覆盖规则吸收匹配词、精确收窄 |
| `src/index.cpp` | `process_filter_overrides` | 规则改写过滤条件、移除匹配词 |

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/synonym_index.cpp` 与 `src/index.cpp` 的实现出处。
- [Typesense 同义词文档](https://typesense.org/docs/latest/api/synonyms.html)：定义结构与 API 语义。
- [Typesense 覆盖规则文档](https://typesense.org/docs/latest/api/curation.html)：`rule.query`、`filter_by`、`remove_matched_tokens` 的用户侧说明。
- [WyHash 哈希算法](https://github.com/wangyi-fudan/wyhash)：`hash_wy` 的算法背景。

## 与主核 / AI 的关系

主核的全文检索若要做同义词扩展，可以直接借用这套「词组哈希 + 递归展开 + 变体分别检索」的结构：把同义词定义按分词后的 token 序列哈希存表，查询时在所有滑动窗口上匹配，替换结果递归展开并用已处理集合防环，最后把变体当作独立查询合并结果。关键工程启示有三条：其一，**多词映射必须以词组为单位**，否则会放大误召回；其二，**递归展开要带 visited 集合**，定义是用户写的，环形配置迟早出现；其三，**「扩召回」与「改结果」分开建模**——同义词只加候选，置顶/屏蔽/过滤改写走独立覆盖规则，出问题时能分清是哪一层造成的。

对 AI 工程而言，这套机制对应「查询改写」与「检索策略」的边界：同义词是低风险召回扩展，覆盖规则是高影响的结果编排，两者都应显式可审计（谁改了查询、改成了什么），而不是藏在评分公式里。把 `q_pos_synonyms` 这样的中间变体暴露成可观测输出，是让 agent 能解释「为什么搜到了这条」的基础。
