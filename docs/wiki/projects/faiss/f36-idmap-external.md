---
project: faiss
feature: idmap-external
title: IndexIDMap 外部 ID 映射：业务编号与内部行号的两张表
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIDMap.h
    symbols: [IndexIDMapTemplate, index, own_fields, id_map, IndexIDMap2Template, rev_map, IDSelectorTranslated, is_member]
  - path: faiss/IndexIDMap.cpp
    symbols: [add_with_ids_ex, ScopedSelChange, search_ex, range_search, remove_ids, merge_from, reconstruct, construct_rev_map, check_consistency]
  - path: faiss/impl/IDSelector.h
    symbols: [IDSelector, is_member, IDSelectorContextDispatch]
  - path: faiss/index_factory.cpp
    symbols: [index_factory_sub, IDMap2, IDMap]
---

# IndexIDMap 外部 ID 映射：业务编号与内部行号的两张表

## 先讲个场景

你给一家电商做相似商品推荐，商品编号是数据库里的自增主键，例如 10001、10007、10042。你把商品向量灌进 faiss 索引，搜出来的是「第 0 行、第 3 行、第 17 行」这样的内部行号。可你的业务系统根本不认识行号——它要的是商品编号，得拿行号再去查一次映射表。更糟的是，删掉一个商品后，后面的行会往前挪，行号全变了，你维护的「行号→商品编号」对照表立刻失效。

如果换一个更贴近日常的例子：你在做一个以用户 ID 为主键的推荐服务，向量随时可能因为用户注销而被删除、因为重新活跃而被补回。没有 IDMap 时，你每删一次都要把「内部行号→用户 ID」的对照表整体后移一遍，任何漏改都会让某个查询把 A 用户的相似结果算到 B 用户头上。这种错位不会报错，只会安静地把错误结果送进线上——比一次显式失败危险得多。
`IndexIDMap` 把这件事收进索引内部：你用 `add_with_ids` 入库，每个向量都带一个业务编号，索引自己维护一张 `id_map` 数组，第 i 行存第 i 个业务编号。搜索结束前，内部行号被逐个换成业务编号再交还调用方；删除时，选择器和映射表同步压缩，对齐关系不会被破坏。你拿到的结果直接就是商品编号或用户编号，不需要在索引外再建一层随时会过期的对照表。

这一页要讲清楚三件事：`id_map` 按内部行号排布为什么决定了「查表方向」；`add_with_ids` 先送向量再追加编号为什么能保证两张结构对齐；以及 `IDSelectorTranslated` 怎么把用户按业务编号表达的选择条件翻译成内层索引看得懂的行号条件。还要说明 `IndexIDMap2` 比 `IndexIDMap` 多存的那张反向哈希表的用途与代价。

## 一句话职责

`IndexIDMap` 是一个套在内层索引外面的映射壳：它把向量原样交给内层索引存，同时用 `std::vector<idx_t> id_map` 按内部行号顺序记下每个业务编号，搜索返回前把行号换成业务编号，删除、合并、重建时同步维护这张表，让调用方全程只见业务编号、不见内部行号。

## 机制是什么

### 构造期就锁定了「空索引」前提

`IndexIDMapTemplate<IndexT>` 的构造函数只收一个内层索引指针，第一件事就是 `FAISS_THROW_IF_NOT_MSG(index_->ntotal == 0, "index must be empty on input")`。它要求内层索引必须为空，然后才从内层抄 `is_trained`、`metric_type`、`verbose`、`d`，再调 `sync_d(this)`——对浮点索引这个函数是空操作，对二值索引它会校验 `d % 8 == 0` 并写出 `code_size`。

这个前置条件很关键：映射表从空开始按追加顺序增长，只有内层索引的行号也是从 0 开始连续分配，两者才能逐位对齐。若允许内层事先装了向量，`id_map` 就会缺少前面那些行的编号，查表必然错位。

### 普通 add 被显式拒绝

`add` 与 `add_ex` 都被覆写成一个固定报错：`"add does not make sense with IndexIDMap, use add_with_ids"`。这不是偷懒，而是契约——不给编号的入库会让映射表无从填起，静默生成一个错表比直接报错危险得多。要往 IDMap 里加数据，只有 `add_with_ids` 一条路。

`train` 与 `train_dataset` 则原样透传给内层索引，再把 `is_trained` 抄回来。训练阶段不涉及编号，映射表保持为空。

### id_map 是唯一的正向映射

`std::vector<idx_t> id_map` 是这一机制的骨架。它的下标就是内层索引的行号，它的值就是调用方给的业务编号。因为向量和编号都是按同一批、同一顺序追加的，所以「第 i 行」与「id_map[i]」天然对应。这个对应关系让正向查找退化为一次数组下标访问：搜到第 i 行，返回 `id_map[i]`，不需要哈希表。

<figure class="wiki-viz" data-viz="faiss-idmap-layout" data-kind="struct-layout" data-title="id_map 按下标存外部编号：内层第 i 行的业务编号就在 id_map[i]，ntotal 与表长始终相等"></figure>

### 搜索前换选择器、搜索后换标签

搜索分两段。`search_ex` 先处理选择器：如果用户传了 `params->sel`，代码尝试把它 `dynamic_cast` 成 `IDSelectorTranslated`；如果不是，就构造一个栈上的 `this_idtrans`，把用户选择器塞进它的 `sel` 字段，再用 `const_cast` 临时把新的选择器写进 params，交给一个 RAII 对象 `ScopedSelChange` 负责在离开作用域时恢复原值。

`IDSelectorTranslated::is_member(idx_t id)` 的实现只有一行：`return sel->is_member(id_map[id])`。也就是说，内层索引拿一个行号来问「这行能不能要」时，翻译器先查 `id_map` 换成业务编号，再问用户选择器。用户因此可以用业务编号表达过滤条件，而内层索引完全不知道业务编号的存在。

内层 `search_ex` 照常返回行号，随后一个 `#pragma omp parallel for` 把 `n * k` 个标签逐个换掉：`li[i] = (li[i] < 0 || li[i] >= id_map_size) ? -1 : id_map[li[i]]`。行号为负或超出表长就写成 -1，这是 faiss 表示「无结果」的约定。`range_search` 走同一套选择器替换，只是在变长结果集上遍历 `result->lims[result->nq]` 个标签做同样的换算。

### 删除是「内层先删、外层同步压缩」

`remove_ids` 先构造 `IDSelectorTranslated sel2(id_map, &sel)` 交给内层 `index->remove_ids(sel2)`——内层按行号删，翻译器把用户按业务编号表达的选择条件转成行号条件。拿到 `nremove` 后，外层再扫一遍 `id_map`：凡 `sel.is_member(id_map[i])` 为真就跳过，否则把 `id_map[i]` 搬到前面 `j` 的位置并递增 `j`。最后断言 `j == index->ntotal`，`resize(j)`，外层 `ntotal` 也更新成 `j`。这个「先删内层、再压缩映射表」的顺序保证两张结构删完之后仍然逐行对齐。

### IndexIDMap2 多存一张反向表

`IndexIDMap2Template` 继承正向映射，另加 `std::unordered_map<idx_t, idx_t> rev_map`，把业务编号映射到行号。`add_with_ids_ex` 记录 `prev_ntotal`，调完基类追加后，把 `[prev_ntotal, ntotal)` 区间内每个 `id_map[i]` 登记成 `rev_map[id_map[i]] = i`。`construct_rev_map` 则清空整张表从 `id_map` 重建。`check_consistency` 校验三件事：`rev_map.size() == id_map.size()`、`id_map.size() == ntotal`、以及每个 `rev_map.at(id_map[i]) == i`。

多花一张哈希表换来的是 `reconstruct`：基类 `IndexIDMap` 没有重建能力，而 `IndexIDMap2::reconstruct(key, recons)` 先 `rev_map.at(key)` 拿到行号，再调 `index->reconstruct(行号, recons)`，找不到就抛 `key ... not found`。代价是删除：基类删除后映射表压缩、行号变了，`rev_map` 全部失效，所以 `IndexIDMap2::remove_ids` 只能在基类删除完之后 `construct_rev_map()` 全量重建——源码注释直接写了「This is quite inefficient」。

## 数据结构长什么样

### 两个模板与四个别名

头文件里真正实现的是两个模板类：`IndexIDMapTemplate<IndexT>` 和继承它的 `IndexIDMap2Template<IndexT>`。模板参数 `IndexT` 既可以是浮点 `Index` 也可以是二值 `IndexBinary`，于是有四个别名：`IndexIDMap`、`IndexBinaryIDMap`、`IndexIDMap2`、`IndexBinaryIDMap2`。工厂字符串里的 `IDMap` 与 `IDMap2` 分别对应前两个和第三个别名。

<figure class="wiki-viz" data-viz="faiss-idmap-add-steps" data-kind="step-machine" data-title="带编号入库的推进：先把向量送内层，再把每个业务编号追加到 id_map 尾部，最后同步 ntotal"></figure>

### 成员逐项对照

| 成员 | 类型 | 作用 |
|---|---|---|
| `index` | `IndexT*` | 被包装的内层索引，真正存向量与码 |
| `own_fields` | `bool` | 析构时是否 delete 内层索引，默认 false |
| `id_map` | `std::vector<idx_t>` | 正向映射，下标是行号、值是业务编号 |
| `rev_map` | `std::unordered_map<idx_t, idx_t>` | 仅 IDMap2 有，业务编号到行号的反向表 |
| 继承字段 | `d` / `metric_type` / `is_trained` / `ntotal` | 从内层索引抄来或同步 |
| `verbose` | `bool` | 从内层索引抄来，透传日志偏好 |

### 正向表是数组，反向表是哈希表

这个选择不是随意的。正向查找发生在每次搜索的收尾，访问模式是「按行号顺序遍历 n×k 个标签」，数组的下标访问又快又能被 OpenMP 并行；反向查找只在 `reconstruct` 按业务编号定位时出现，是随机单点查询，哈希表更合适。两张表的访问频率差异决定了它们的数据结构差异。

### 编号的取值没有约束

`add_with_ids` 不校验业务编号是否重复、是否有序、是否为负。编号可以是任意 `idx_t`，可以重复，也可以跳跃。代价是 `IndexIDMap2` 的 `rev_map` 在编号重复时只能保留最后一个行号，`check_consistency` 会因此失败——重复编号场景下不该用 IDMap2 做重建。`remove_ids` 的压缩逻辑按 `sel.is_member(业务编号)` 判断，若编号重复，会一次删掉所有同号行。

### 与内层索引内存的关系

IDMap 自己只多存一份 `id_map`，每行 8 字节（`idx_t` 默认 64 位）。内层索引该怎么存还怎么存，PQ 码、SQ 码、原始向量都不受影响。`IndexIDMap2` 再多一份哈希表，开销与行数成正比且常数更大。所以映射壳的额外内存是线性的、可预估的——这比在业务侧维护一套外部对照表更省事，因为生命周期跟索引绑定，不会出现「索引删了、表还在」的孤儿数据。

### 工厂里的包裹位置

`index_factory_sub` 里 `IDMap2` 与 `IDMap` 的判断同时匹配前缀和后缀两种写法：`"(.+),IDMap2"` 与 `"IDMap2,(.+)"` 都命中，取 `sm[1]` 作为内层描述递归构造，然后 `new IndexIDMap2(...)` 并把 `own_fields` 置 true。也就是说 `IVF4096,PQ16,IDMap` 和 `IDMap,IVF4096,PQ16` 造出的是同一种结构。调用方不必纠结包裹顺序，工厂统一把 IDMap 放在最外层。

## 怎么实现的

### 构造把内层索引接成一条委托链

`IndexIDMapTemplate(IndexT* index_)` 的初始化列表把指针存进 `index`，随后要求 `index_->ntotal == 0`，再把 `is_trained`、`metric_type`、`verbose`、`d` 从内层抄过来。`sync_d(this)` 对浮点索引什么都不做，对二值索引校验维度能被 8 整除并写 `code_size`。析构函数按 `own_fields` 决定是否 delete 内层索引；工厂路径把它置成 true，手工构造时默认为 false，意味着「借来的索引不负责释放」。

### add_with_ids 的两段写顺序

`add_with_ids_ex` 的实现只有四行核心代码：先 `index->add_ex(n, x, numeric_type)` 把向量写进内层，再 `for (i = 0; i < n; i++) id_map.push_back(xids[i])` 把编号追加到映射表尾部，最后 `this->ntotal = index->ntotal`。顺序不能反过来：内层先分配行号，映射表再按同样的顺序追加，两者自然对齐。`add_with_ids` 的浮点版本只是把 `x` 转成 `void*` 并算出 `NumericType::Float32`，然后转调 `add_with_ids_ex`。

### Dataset 版本按增量补编号

`add_with_ids(const gpu::Dataset& dataset, const idx_t* xids)` 处理一个特殊情形：CAGRA 这类索引可能在 `train_dataset(dataset)` 阶段就把图建好、向量装进去了。所以它先 `index->add_dataset(dataset)`，断言 `index->ntotal >= this->ntotal`，然后只循环 `index->ntotal - this->ntotal` 次补编号——已经装进去但还没登记的行也一并补上。这样即使内层提前建好了图，映射表也不会漏项。

### add_sa_codes 把编号从内层路径里摘出来

`sa_code_size()` 直接返回 `index->sa_code_size()`，因为 IDMap 不改编码格式。`add_sa_codes(n, codes, xids)` 调内层时传的第四个参数是 `nullptr`——注释明确写着「ids 不传给子索引，它们留在 id_map 里」。随后照常 `push_back` 编号并同步 `ntotal`。这条路径让「按独立编码接口批量灌入」也能带上业务编号，同时不让内层索引误把编号当数据解析。

### search_ex 的选择器替换是一段 RAII

`search_ex` 开头声明栈上的 `IDSelectorTranslated this_idtrans(this->id_map, nullptr)` 与 `ScopedSelChange sel_change`。若调用方传了自定义选择器且不是 `IDSelectorTranslated`，就 `const_cast` 掉 params 的常量性，把 `this_idtrans.sel` 指向用户选择器，再让 `sel_change.set` 临时改写 `params->sel`。`ScopedSelChange` 的析构函数会把 `params->sel` 还原成 `old_sel`。这段设计让一次搜索期间内层看到的是翻译器，搜索结束调用方的选择器指针原封不动——临时改写不会泄漏到下一次调用。

这里 `const_cast` 看似危险，但作用范围被 RAII 严格限制：从 `sel_change.set` 到函数返回。若用户本来就传了 `IDSelectorTranslated`，代码不做任何改写，直接复用用户自己的翻译器。

### 标签换算在并行块里完成

内层搜索返回后，`const idx_t id_map_size = id_map.size()` 先取表长，然后 `#pragma omp parallel for` 遍历 `n * k` 个标签。换算条件是 `li[i] < 0 || li[i] >= id_map_size`，命中就写 -1，否则写 `id_map[li[i]]`。这里的表长是只读的，并行读数组安全；-1 的处理与 faiss 其他索引「搜不满补 -1」的约定一致。换算后调用方拿到的就是业务编号，其中 -1 表示「这个槽位没有结果」。

### range_search 换算变长结果

`range_search` 的选择器替换与 `search_ex` 完全同构。内层返回后，它遍历到 `result->lims[result->nq]`——这是变长结果集所有查询的结果总数——逐个把 `result->labels[i]` 换成业务编号。数量上限来自 `lims` 的前缀和，而不是 `n*k`，这一点必须和 `search` 区分开。

### remove_ids 的两阶段压缩

`remove_ids` 先把用户选择器包成 `IDSelectorTranslated sel2(id_map, &sel)` 交给内层删除。内层删除时会按行号重排剩余向量，返回的 `nremove` 是实际删掉的数量。外层随后用原用户选择器（不是翻译器）判断每个 `id_map[i]` 对应的业务编号是否该删，把留下的搬到前缀位置。`FAISS_ASSERT(j == index->ntotal)` 是一道自查：若内层实际留下的行数与外层压缩后的编号数不一致，说明对齐被破坏，直接断言失败而不是静默返回错数据。

### merge_from 把编号按偏移平移

`check_compatible_for_merge` 先把对方 `dynamic_cast` 成同模板类型，再把内层索引做兼容性检查。`merge_from` 先 `index->merge_from(*other->index)` 合并内层，然后遍历对方的整个 `id_map`，把每个编号加 `add_id` 后 push 到自己的表尾，接着 `other->id_map.resize(0)`、两边 `ntotal` 分别更新。编号整体平移 `add_id`，这是分片合并时避免业务编号撞车的标准做法。

### IDMap2 的反向表维护

`IndexIDMap2Template::add_with_ids_ex` 先记录 `prev_ntotal` 再调基类，基类追加完后，新编号落在 `[prev_ntotal, ntotal)`，逐项写 `rev_map[id_map[i]] = i`。`dataset` 版本与 `add_sa_codes` 版本同理。`merge_from` 先调基类，再用同样的区间补反向表，最后清空对方的 `rev_map`。`reconstruct` 用 `rev_map.at(key)` 找行号，`std::out_of_range` 被 catch 后抛 faiss 自己的「key not found」异常，让错误带上业务编号而不是一个哈希表异常。

<figure class="wiki-viz" data-viz="faiss-idmap-lookup-fork" data-kind="flow-chart" data-title="正向查表与反向查表的分叉：搜索按行号查 id_map 得业务编号，重建按业务编号查 rev_map 得行号，删除把两边选择条件互相翻译"></figure>

### reset 清空两张结构

`reset()` 依次 `index->reset()`、`id_map.clear()`、`ntotal = 0`、`is_trained = index->is_trained`。注意 `is_trained` 被保留——重置只清数据不清训练状态，这与 faiss 其他索引的 `reset` 语义一致。对 IDMap2，`IndexIDMapTemplate::remove_ids` 之外还需要重建 `rev_map`；`reset` 本身没有覆写，但因为 `id_map` 清空了，`rev_map` 若不重建会留下陈旧条目——这一点在使用时要留意，`reset` 后应重新构造反向表或重新入库。

### 组合中的包裹顺序

因为工厂同时接受前后缀写法，IDMap 总是套在最外层。若内层是 `IndexPreTransform`，查询先过变换链、再搜内层、最后由 IDMap 把行号换成业务编号；若内层是 `IndexIVF`，标签换算发生在 IVF 返回之后。任何把 IDMap 放在中间、让别的外层包装再改标签的组合，都会让业务编号被二次解释——组合时要保证 IDMap 是最后一个处理标签的环节。

## 一次操作里数据怎么变

假设业务编号是 10001、10007、10042，内层是一个空的 IndexFlatL2。

构造 `IndexIDMap(flat)`：`flat->ntotal == 0` 通过，外壳抄下 `d=128`、`metric_type=METRIC_L2`、`is_trained=true`，`id_map` 为空，`own_fields=false`。

一次 `add_with_ids(3, x, {10001,10007,10042})`：`flat->add_ex(3, x, ...)` 先把三条向量写进 flat，行号 0、1、2；随后 `id_map` 依次 push 10001、10007、10042；外层 `ntotal` 变成 3。此时内存里两张表对齐：行号 0→10001，1→10007，2→10042。

一次 `search(q, 2)`：flat 返回行号 `[1, 0]` 与对应距离。若调用方传了「只保留编号大于 10005」的选择器，`IDSelectorTranslated::is_member(1)` 先查 `id_map[1]=10007` 再判断通过；`is_member(0)` 查得 10001 被拦下。最终标签换算把 `[1, 0]` 变成 `[10007, 10001]`。若只有一条结果，第二个槽位保持 -1。

一次 `remove_ids(选 10007)`：翻译器把「10007」转成行号 1，内层删除行 1，剩余向量行号重排为 0（原 10001）、1（原 10042）；外层扫 `id_map`，丢弃 10007，把 10001、10042 搬到前缀，`resize(2)`，`ntotal=2`。对齐关系恢复。

一次 `reconstruct(10042)`（用 IDMap2）：`rev_map.at(10042)` 得到行号 1，内层重建第 1 行向量返回。若传一个没入库的编号，`rev_map.at` 抛 `out_of_range`，被转成「key not found」。这一步与搜索方向相反：搜索拿行号查正向数组，重建拿业务编号查反向哈希，两条路各用一张表，互不干扰。

整个流程里最关键的不变量只有一条：`id_map[i]` 永远描述内层第 i 行。入库顺序、删除压缩、合并平移都是围绕这条不变量设计的。只要它在每一步之后都成立，上层看到的就始终是干净的业务编号，映射细节被完整封在壳内。

### 删除后行号重排为什么必须同步

内层删除把后面的向量往前挪，行号语义变了。若只删内层不动 `id_map`，映射表还按旧行号排，搜索返回的标签会被换成错误编号。两阶段压缩正是为了避免这种静默错位：`FAISS_ASSERT(j == index->ntotal)` 把对齐当成不变量来守。

### 自定义选择器的生命周期

`ScopedSelChange` 只在 `search_ex` / `range_search` 期间改写 params。若调用方把同一个 `SearchParameters` 对象复用给下一次不带 IDMap 的搜索，原选择器已经还原，不会残留翻译器。这个细节让「同一个参数对象跨索引复用」成为可能，代价是一次栈上 RAII 对象与一次 `const_cast`。

### 空结果与越界标签

标签换算的 -1 与「越界」共用同一个分支：`li[i] >= id_map_size` 也被写成 -1。这意味着若内层索引因为某种原因返回了超出映射表范围的行号（例如映射表漏登记），调用方看到的是「无结果」而不是一个野编号。这是一种保守的失败方式——不会返回错数据，但也不会告诉你哪里错了。

## 关键取舍

**用数组换正向查找的速度与确定性。** 每次搜索收尾要换算 n×k 个标签，数组下标访问最便宜，而且访问模式规则、可被 OpenMP 并行。代价是删除必须线性压缩映射表，但删除本就是低频操作，这个取舍划算。

**反向表只在需要重建时才值得付钱。** `IndexIDMap` 不存反向表，省内存、增删简单；`IndexIDMap2` 多一份哈希换 `reconstruct` 能力，但删除后必须全量重建反向表。是否用 IDMap2，取决于业务是否需要根据业务编号取回原向量。

**构造期要求空索引，换来对齐的不变量。** 若允许内层预装数据，映射表就无法从 0 开始逐行登记。拒绝非空输入把「对齐」从运行时巧合变成构造期契约。

**选择器翻译用 RAII 改写 params，而不是让用户改调用方式。** 代价是一段 `const_cast` 与类型擦除的复杂代码，收益是用户继续用原来的 `IDSelector` 接口、按业务编号表达条件，无须知道 IDMap 的存在。

## 边界与常见误解

- **`add` 会直接报错，不是静默忽略编号。** 必须用 `add_with_ids`。这是刻意设计的硬约束，防止映射表出现空洞。
- **业务编号可以重复，但 IDMap2 的反向表只记最后一行。** 重复编号下 `check_consistency` 会失败，`reconstruct` 只能取到最后一个。需要唯一编号时请在上游保证。
- **`remove_ids` 会一次删光所有同号行。** 判断条件是 `sel.is_member(id_map[i])`，编号重复时所有匹配行都会被压缩掉。
- **`reset` 不清训练状态，但 IDMap2 的反向表会陈旧。** 重置只清 `id_map` 和 `ntotal`，反向表需要重建或重新入库后才可靠。
- **标签 -1 同时表示「没搜到」和「行号越界」。** 映射表漏登记时不会报错，只会把结果写成 -1。排查空结果时别只怀疑召回，也要核对入库是否完整。
- **IDMap 必须是最外层标签处理器。** 若外面再套一个会改写标签的包装器，业务编号会被二次解释。工厂的前后缀写法都把 IDMap 放在最外层，正是这个原因。
- **`own_fields` 默认是 false。** 手工构造时内层索引的释放责任归调用方；工厂路径会把它置 true。混用两种构造方式时别假设所有权。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexIDMap.h` | `IndexIDMapTemplate` | 正向映射壳主体：index / id_map / add_with_ids 接口 |
| `faiss/IndexIDMap.h` | `IndexIDMap2Template` | 带 rev_map 的子类，提供 reconstruct |
| `faiss/IndexIDMap.h` | `IDSelectorTranslated` | 把业务编号条件翻译成行号条件 |
| `faiss/IndexIDMap.cpp` | `add_with_ids_ex` | 先送向量、再追加编号、同步 ntotal |
| `faiss/IndexIDMap.cpp` | `search_ex` / `range_search` | 搜索后换算标签，处理 -1 与越界 |
| `faiss/IndexIDMap.cpp` | `remove_ids` | 内层先删、外层线性压缩 id_map |
| `faiss/IndexIDMap.cpp` | `reconstruct` / `check_consistency` | IDMap2 反向重建与双向表一致性校验 |
| `faiss/index_factory.cpp` | `index_factory_sub` | IDMap / IDMap2 前后缀包裹解析 |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki：Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [IndexIDMap 头文件（上游）](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexIDMap.h)
- [faiss C++ API 文档](https://faiss.ai/cpp_api/file/IndexIDMap_8h.html)

## 与主核 / AI 的关系

**与主核的关系**：`id_map` 对应主核里「行号（TID）到业务主键」的二级索引——堆里按 TID 定位，业务侧按主键引用，删除后 TID 重排同样需要同步映射。区别在于主核把这种映射做成可查询的系统目录与外键约束，faiss 把它塞进一个 C++ 对象的 `std::vector`，外部看不到拓扑，也没有约束检查。`IDSelectorTranslated` 的「按业务编号过滤、翻译成内部行号」对应主核执行器把用户谓词下推到索引扫描，只是 faiss 的翻译是一次数组查表，主核走的是表达式求值。

**与 AI 工程的关系**：其一，检索系统返回给上层的必须是业务标识，不能把内部行号泄漏到 API 边界——IDMap 把这件事变成索引的一种能力而不是业务侧的胶水代码。其二，任何「内部编号↔外部编号」的双表结构都要明确保持对齐的不变量，并用断言守住，删除路径是最容易破坏对齐的地方。其三，是否存反向表取决于是否需要按外部编号回取数据，这是典型的「用内存换能力」决策，应当显式而非默认。其四，组合器之间的标签处理顺序必须定义清楚，否则一个包装器的输出会成为另一个包装器的错误输入。其五，失败要保守：越界标签写成 -1 而不是返回野编号，宁可少给结果也不给错结果。
