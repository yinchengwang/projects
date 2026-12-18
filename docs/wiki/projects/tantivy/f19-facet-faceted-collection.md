---
project: tantivy
feature: facet-faceted-collection
title: Facet 分面收集：一条查询同时给出每个类别的命中数
page_type: feature
schema_version: 2
refs:
  - path: src/collector/facet_collector.rs
    symbols: [FacetCollector, FacetSegmentCollector, FacetCounts, add_facet, for_segment, collect, harvest, merge_fruits, facet_depth, is_child_facet, compute_collapse_mapping, compress_mapping, top_k]
  - path: src/schema/facet.rs
    symbols: [Facet, FACET_SEP_BYTE, FACET_SEP_CHAR, from_text, from_path, encoded_str, is_prefix_of, to_path, root]
  - path: src/fastfield/facet_reader.rs
    symbols: [FacetReader, facet_ords, facet_dict, facet_from_ord, num_facets]
  - path: src/collector/mod.rs
    symbols: [Collector, requires_scoring, SegmentCollector]
---

# Facet 分面收集：一条查询同时给出每个类别的命中数

## 先讲个场景

打开任何一个电商网站，搜"蓝牙耳机"，左侧栏会列出"品牌：索尼 120 件、 Bose 85 件、 JBL 63 件……"，顶部还有"分类：耳机 200 件、音箱 40 件……"。这些数字不是靠把命中结果全部取回再在应用里数的——真那样做，几十万条命中要全部反序列化，页面会卡死。搜索引擎在扫描命中的那一趟里，就顺手把每条命中所属的类别计了数，扫完直接给出一张"类别 → 命中数"的表。

tantivy 把这件事做成一个收集器 `FacetCollector`。文档用一个字段存形如 `/category/fiction/fantasy` 的层级路径，查询时声明想看哪些根（如 `/category`），收集器就在每一条命中上把它的路径折算成"直接子节点"的计数加一。关键在于"层级"：一本书属于 `/category/fiction/fantasy`，它同时也属于 `/category/fiction` 和 `/category`；用户点开 `/category` 想看的是**直接子节点** fiction 与 biography 的计数，而不是把孙节点 fantasy 再列一遍。这套"子类自动计入父类、但展示只到指定深度"的语义，靠的是路径编码与折叠映射两张表。

这一页要讲清：路径怎么编码成可前缀匹配的字节串、折叠映射怎么把孙节点归到直接子节点、命中时计数数组怎么更新、以及多段结果怎么并成一张全局表。最后会讲分面过滤与查询条件的区别——很多人把两者搞混，写出"过滤后分面数不变"的 bug。

<figure class="wiki-viz" data-viz="tantivy-facet-tree" data-kind="tree-ops" data-title="facet 路径的层级编码与前缀匹配"></figure>

## 一句话职责

`FacetCollector` 在每条命中上读取其 facet  ordinal，按预先算好的折叠映射归到用户声明根的直接子节点并累加计数，段末折算成 `FacetCounts`，跨段把各张计数表按类别相加，全程不打分、只做计数。

## 机制是什么

### 它解决什么

第一，它把"分面统计"与"TopDocs 排序"放进同一趟查询：两者都是 `Collector` 的实现，用户可以 `(TopDocs, FacetCollector)` 组合，一次扫描同时拿到前 10 条与各类别计数。第二，它把层级语义做成编码而非运行时判断——路径用 0 字节分隔，子关系变成"前缀相同且下一个字节是分隔符"，于是 range 扫描能一次定位整棵子树。第三，它让计数内存与文档数脱钩：只按出现的 facet 种类计数，文档可以 millions，类别通常只有几百。

### 它不解决什么

**其一，它不算文档分数。** `requires_scoring()` 返回 false，走 `for_each_no_score` 批量路径，省掉 BM25 计算。

**其二，它不返回文档本身。** Fruit 是 `FacetCounts`——一张类别到计数的映射，没有 DocAddress 列表。

**其三，它不支持"祖先与后代同时声明"。** `add_facet` 对新加入的路径与已有路径两两检查 `is_prefix_of`，若是祖先或后代关系就 panic，并给出明确消息。想同时看两层得用两个独立的 `FacetCollector`。

**其四，它不是过滤器。** 它只统计命中文档的分面分布，不会把某些类别的文档从结果里剔除；过滤由 Query 层负责。

### 上下游是谁

上游是 schema 里用 `add_facet_field` 声明的字段，以及用户构造 `FacetCollector::for_field("facet")` 后调 `add_facet("/category")` 声明关注根。段内靠 `FacetReader` 从 fast field 读每条文档的 facet ordinal 列表，`facet_dict()` 提供 ordinal 到编码字节的字典。下游是 `FacetCounts`，用户调 `get("/category")` 拿直接子节点迭代器，或 `top_k("/category", 10)` 取计数最高的 10 个子类别。

<figure class="wiki-viz" data-viz="tantivy-facet-count" data-kind="collection-state" data-title="FacetCollector 按分面路径累计的计数表"></figure>

## 数据结构长什么样

分面涉及三张核心结构：`Facet` 的编码字节、段收集器的计数数组与折叠映射、段间合并后的 `FacetCounts`。宽度按 64 位平台口径。

**`Facet` 编码格式。** `Facet` 内部只有一个 `String` 字段（24 字节），存的是**已编码**的路径：开头斜杠不存，层级分隔符是 `\0`（`FACET_SEP_BYTE = 0u8`，`FACET_SEP_CHAR = '\0'`）。文本 `/category/fiction/fantasy` 经 `from_text` 解析后变成字节串 `category\0fiction\0fantasy`。为什么用 0 字节：UTF-8 里 0 不会出现在正常字符中，因此它既是合法字节又天然可作为分隔；于是"是某个前缀的子节点"等价于"字节前缀相同且紧接着是 0"，而所有同前缀的编码在字典序里连续排布，子树的查找变成一次 range 扫描。路径段里若含 `/` 要用反斜杠转义，`from_text` 的状态机在 `Idle`/`Escaped` 间切换。

| 方法 | 输入示例 | 产出编码 | 作用 |
|---|---|---|---|
| `from_text` | `/category/fiction` | `category\0fiction` | 从用户文本解析，首个 `/` 丢弃 |
| `from_path` | `["a","b"]` | `a\0b` | 从路径段数组直接拼，不做转义 |
| `root()` | — | 空字符串 | 根 facet，编码为空，`is_root()` 判空 |
| `is_prefix_of` | `/a` vs `/a\0b` | true | 严格后代判断：`other` 更长、`starts_with(self)` 且下一个字节是 0 |

**段收集器 `FacetSegmentCollector` 的字段：**

| 字段 | 类型 | 宽度 | 为什么 |
|---|---|---:|---|
| `reader` | `FacetReader` | 一个 StrColumn | 读每条文档的 facet ordinal 列表 |
| `counts` | `Vec<u64>` | 24 字节向量 | 长度=唯一折叠类别数，每个计数 8 字节 |
| `compressed_collapse_mapping` | `Vec<usize>` | 24 字节向量 | facet_ord → 折叠 id，把大稀疏映射压成紧凑下标 |
| `unique_facet_ords` | `Vec<(u64, usize)>` | 24 字节向量 | 折叠 id → (原始 ord, 深度)，用于反查类别名 |

`FacetCollector` 本体只有 `field_name: String`（24 字节）与 `facets: BTreeSet<Facet>`（24 字节），很轻；`FacetCounts` 是 `BTreeMap<Facet, u64>`（24 字节），键有序便于 range 查询。

**为什么需要"折叠映射"这张中间表。** 文档里一个 facet 可以有任意深度，如 `/category/fiction/fantasy`；用户只声明了 `/category`，期望看到的是直接子节点 fiction 与 biography。于是每个 facet ord 都要被映射到"它属于哪个直接子节点"——这个映射叫 collapse mapping。它原本是长度等于字典 term 数的 `Vec<(u64, usize)>`，按 ord 存 `(祖先 ord, 深度)`；`compress_mapping` 把连续的相同值压成"压缩下标数组 + 唯一值数组"，因为同子树的 ord 在字典里连续排列，压缩后空间从 O(term 数) 降到实际需要的唯一折叠类别数。

**`Hit` 结构（用于 top_k）：** 两个字段 `count: u64` 与 `facet: &Facet`（8 + 8 字节）。它的 `Ord` 按 count 反向排序、count 相同按 facet 字典序，配合 `BinaryHeap` 选出计数最高的 k 个子类别——与 TopDocs 的堆是同一种思路，但对象是类别而非文档。

**为什么计数字段用 `u64` 而折叠映射用 `usize`。** `counts` 里每一项是一个类别在当前段被命中的文档数，最大值等于段内文档总数，用 `u64` 是为了在段合并与跨段相加时不溢出；`compressed_collapse_mapping` 与 `unique_facet_ords` 存的是数组下标，宽度随平台指针走（64 位平台 8 字节），只在本段生命周期内有效，不参与跨段累加。`FacetCounts` 的键是编码后的 `Facet`（内部一个 `String`，24 字节）而不是 ordinal，正因为跨段相加时只有字节串名字是稳定的——同一类别在两个段里的 ordinal 可能完全不同。

<figure class="wiki-viz" data-viz="tantivy-facet-depth" data-kind="flow-chart" data-title="按声明深度截断路径的分支"></figure>

## 怎么实现的

### for_segment：先算折叠映射，再开计数数组

`FacetCollector::for_segment` 在每段开始时做三件事：取该段的 `FacetReader`，用它算 `compute_collapse_mapping(facet_dict, &self.facets)`，再把映射压成 `compressed_collapse_mapping` 与 `unique_facet_ords`，最后按唯一折叠类别数开一个 `vec![0u64; len]` 的计数数组。注意这三件事都是段级的——facet ordinal 是段内编号，跨段不可直接用，所以每段都得重算一次映射，这正是分面收集不能把段级结果直接相加、必须先折算成 `FacetCounts`（按类别名而非 ord）的原因。

### compute_collapse_mapping：按字典序扫出子树归属

`compute_collapse_mapping` 先把所有项填成哨兵 `(u64::MAX, 0)`，再从 facet 字典建一个 `range().into_stream()` 顺序扫描。`compute_collapse_mapping_one` 对用户声明的每个 facet 字节串做：比较当前 term 与目标前缀，`Ordering::Less|Equal` 时继续前进，`Greater` 时若 `is_child_facet` 不成立说明已越过整棵子树，直接返回；否则取 term 在目标前缀之后的后缀，用第一个 0 字节截出直接子节点名，记住它的 term_ord 作为折叠目标，并把当前 term 的 ord 写成 `(祖先 ord, 深度)`。`is_child_facet` 的判据就是"以父字节串开头，且父非空时父长度那个字节恰好是 0"——这正是层级前缀匹配的物理实现。

### facet_depth：用 0 字节个数算深度

`facet_depth(bytes)` 对空字节串返回 0，否则统计 0 字节的个数再加 1。`/category/fiction` 编码成 `category\0fiction`，含 1 个 0，深度 2。这个深度在 `harvest()` 时用来决定截断：取折叠类别名的编码字节，按 `nth(facet_depth)` 找第 depth 个 0 字节的位置并 `truncate`，于是 `/category/fiction/fantasy` 被裁成 `/category/fiction`——展示只到用户声明的那一层。

### collect：每条命中只更新自己路径上的计数

`FacetSegmentCollector::collect(doc, _)` 遍历 `reader.facet_ords(doc)` 给出的每个 facet ord，用 `compressed_collapse_mapping[ord]` 找到折叠 id，然后 `counts[collapsed_ord] += 1`。这里有个细节：用 `previous_collapsed_ord` 记录上一条，若同一文档的两个 facet 折叠到同一个 id 就只加一次——因为一个文档可能被标了 `/category/fiction/fantasy` 与 `/category/fiction/horror`，两者都归到 fiction，但文档只该计一次。这一行 `u64::from(collapsed_ord != previous_collapsed_ord)` 就是去重的关键。整个过程不打分、不取正文，只是一次数组下标寻址加加法——这就是分面能与 TopDocs 同趟完成的原因。

### harvest：把段内计数折算成类别名

`harvest()` 遍历 `counts`，跳过计数为 0 的项，对每项取 `unique_facet_ords[collapsed_ord]` 得到 `(facet_ord, depth)`。若 `facet_ord == u64::MAX`（哨兵，说明该 ord 未映射到任何声明根，比如文档恰好有用户声明的那个精确 facet 而非后代），跳过——源码注释特别说明了不跳过会让 `ord_to_term` 解析到最后一项、产生来自无关分支的伪 facet。然后用 `facet_dict.ord_to_term` 把 ord 还原成编码字节，按深度截断，`Facet::from_encoded` 转成 `Facet` 后塞进 `BTreeMap<Facet, u64>`。至此段级结果按类别名索引，可以跨段合并了。

### merge_fruits：按类别名相加

`FacetCollector::merge_fruits` 遍历各段的 `FacetCounts`，把每个 `(facet, count)` 累加进一张全局 `BTreeMap`。因为键是 `Facet` 而非段内 ord，同名类别天然对齐——这与 TopDocs 归并前要把 DocId 换成 DocAddress 是同一种"跨段归一化"思路。

### get 与 top_k：range 查询与堆选择

`FacetCounts::get(facet_from)` 用 `BTreeMap::range` 做半开区间：下界是 `Excluded(facet)`，上界对根是 `Unbounded`、否则是 `facet.encoded_str() + '\u{1}'` 构出的"刚好大于所有后代"的键，再 `Excluded`。于是 `/category` 直接返回它的所有后代，不会包含 `/category` 自身。`top_k(facet, k)` 在 `get` 的迭代器上维护一个容量 k 的 `BinaryHeap<Hit>`，先填满，之后只有 `count > lowest_count` 才用 `peek_mut` 替换堆顶，最后 `into_sorted_vec` 按计数降序返回。

## 一次操作里数据怎么变

以 4 篇文档、声明根 `/category` 为例，看状态每步只改一处：

| 步 | 动作 | 折叠映射 | counts 数组 | 本步只改什么 |
|---|---|---|---|---|
| 1 | `for_segment` 算映射 | fantasy→fiction(0), sci-fi→fiction(0), horror→fiction(0), biography→biography(1) | [0, 0] | 建立映射与空数组 |
| 2 | 命中文档 A（fantasy + fiction） | 不变 | [1, 0] | fiction 加 1（去重后一次） |
| 3 | 命中文档 B（sci-fi） | 不变 | [2, 0] | fiction 加 1 |
| 4 | 命中文档 C（horror + biography） | 不变 | [3, 1] | fiction 与 biography 各加 1 |
| 5 | 命中文档 D（被 Query 过滤掉） | 不变 | 不变 | 分面收集器根本看不到它 |
| 6 | `harvest` 折算成类别名 | 不变 | 不变 | 产出 {fiction:3, biography:1} |

为什么是这个顺序：折叠映射必须在任何命中到来前算好，否则 `collect` 无法把 ord 归到直接子节点。反过来若边收集边算映射，每条命中都要扫字典，复杂度从 O(命中数) 退化成 O(命中数 × 类别数)。

注意第 5 步：被 Query 过滤掉的文档不会进入 `collect`——分面计数天然只统计"满足查询条件的文档"。这正是下一个误解的关键。

再展开看折叠映射在 `for_segment` 里到底怎么建立。`compute_collapse_mapping` 先给长度等于字典 term 数的数组全部填上哨兵 `(u64::MAX, 0)`，再用 `range().into_stream()` 顺序扫字典。对用户声明的每个根（这里是 `/category`，编码为 `category`），`compute_collapse_mapping_one` 比较当前 term 与目标前缀：`Less` 或 `Equal` 就继续往前，`Greater` 时若 `is_child_facet` 不成立说明已经越过整棵子树、直接返回；否则截出目标前缀之后的后缀，用第一个 0 字节切出直接子节点名，把该子节点的 term_ord 记为折叠目标，并把当前 term 的 ord 写成 `(祖先 ord, 深度)`。扫完以后，每个属于 `/category` 子树的 ord 都指向它的一级子类；不属于任何声明根的 ord 保持哨兵，`harvest` 会跳过它。

`compress_mapping` 随后把这张稀疏的「ord → 折叠目标」表压成两份：`compressed_collapse_mapping`（每个 ord 一个紧凑下标）与 `unique_facet_ords`（下标 → `(原始 ord, 深度)`）。之所以能压，是因为同子树的 ord 在字典序里连续排列，映射值成段重复；压完计数数组长度等于唯一折叠类别数，而不是字典 term 数。于是 `collect` 的热路径只剩两步：`compressed_collapse_mapping[ord]` 取下标、`counts[id] += 1`，不需要哈希也不需要比较字符串。

如果把顺序反过来——先 `collect` 再算折叠映射——每条命中都要现场判断它属于哪个声明根，复杂度从 O(命中数) 变成 O(命中数 × 类别数)；如果省略 `previous_collapsed_ord` 去重，一篇同时标了 `/category/fiction/fantasy` 与 `/category/fiction/horror` 的文档会把 fiction 计两次。最后 `harvest` 必须发生在段末：只有段内扫描结束后计数数组才稳定，此时把每个非零下标的 ord 还原成字节串、按 `facet_depth` 截到声明深度、转成 `Facet` 写进 `BTreeMap`，跨段合并才能按名字对齐。

## 关键取舍

### 取舍1：为什么编码用 0 字节而不是直接存字符串路径

0 字节编码让子树变成字典序上的连续区间，一次 range 扫描就能遍历整棵子树；若存原始字符串则要靠 prefix 比较逐项筛。代价是路径必须转义（含 `/` 要用反斜杠）、编码不可逆读、调试时看到的字节串不直观。换成原始路径字符串，前缀匹配要从头比每个字节，且"下一个字节是分隔符"的判断要特殊处理——在千万级 term 的字典上这笔开销不可接受。

### 取舍2：为什么只返回直接子节点而不是整棵子树

用户要的是"一级类别的分布"，直接子节点语义让结果简洁、可控；返回整棵子树会让 fantasy/horror/sci-fi 混在 fiction 里，UI 无法分层展示。代价是用户想看两层时必须再建一个声明 `/category/fiction` 的收集器，并禁止同时声明祖先与后代。换成"返回所有后代"，单次调用信息更全但 UI 要自己做聚合，且计数会重复计（父与子都算一次），语义更容易出错。

### 取舍3：为什么每段重算折叠映射而不是全局算一次

facet ordinal 是段内编号，同一 ord 在不同段指不同类别，折叠映射天然不能跨段复用。代价是段数多时映射计算重复 N 次。换成全局字典编号，要在段合并时重排所有 ord，反而更贵——段级重算是不可变段架构下的自然选择。

### 取舍4：为什么 `counts` 是 Vec 而不是 HashMap

折叠类别在映射建立后编号连续（0..unique_len），用 Vec 按下标寻址是 O(1) 且缓存友好；HashMap 要哈希、处理冲突。代价是映射建立前要多一步压缩。因为每条命中都要更新计数，把热点路径做成数组寻址比任何哈希都值得。

## 边界与常见误解

**误解1：以为声明 `/category` 会列出所有后代（fiction、fantasy、horror……）。** 实际只返回**直接子节点** fiction 与 biography；`harvest` 按 `facet_depth` 把更深路径截断到一层。想看孙层级要另建一个声明 `/category/fiction` 的收集器。

**误解2：以为可以同时 `add_facet("/category")` 和 `add_facet("/category/fiction")`。** 实际 `add_facet` 两两检查 `is_prefix_of`，祖先/后代关系会直接 panic。这是为了避免同一文档在两层各计一次导致语义混乱。

**误解3：以为分面过滤与查询过滤是一回事。** 实际 `FacetCollector` 只统计命中文档的分布，不排除任何文档；要按类别筛结果得用专门的 facet 查询条件。两者叠加时，先由查询条件决定哪些文档进入 `collect`，分面数才随之变化。

**误解4：以为一条文档被标了两个同父子类（fantasy + horror）会把 fiction 计两次。** 实际 `previous_collapsed_ord` 去重保证同一文档对同一折叠类别只加一次。

**误解5：以为 facet ordinal 可以跨段相加。** 实际 ordinal 是段内编号，必须先在 `harvest` 折算成 `Facet` 名，`merge_fruits` 按名字相加才正确。

**误解6：以为 `Facet::root()` 是所有 facet 的前缀。** 实际 `is_prefix_of` 明确让根对自身返回 false（长度检查先拦截），但对任何非空后代返回 true——这是 `get("/")` 能遍历全部类别的正确性基础。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/schema/facet.rs` | `Facet` / `FACET_SEP_BYTE` | 层级路径的 0 字节编码与前缀判断 |
| `src/collector/facet_collector.rs` | `FacetCollector` | 用户声明根、段级折叠映射与跨段归并 |
| `src/collector/facet_collector.rs` | `compute_collapse_mapping` | 把孙节点归到直接子节点的字典扫描 |
| `src/collector/facet_collector.rs` | `collect` | 每条命中按折叠 id 累加计数并去重 |
| `src/fastfield/facet_reader.rs` | `FacetReader` | 读每条文档的 facet ordinal 列表 |
| `src/collector/count_collector.rs` | `Count` | 同为 `requires_scoring=false` 的收集器对照 |

## 参考

- [tantivy 源码：facet_collector.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/collector/facet_collector.rs)
- [tantivy 源码：schema/facet.rs](https://github.com/quickwit-oss/tantivy/blob/main/src/schema/facet.rs)
- [tantivy 官方文档：FacetCollector](https://docs.rs/tantivy/latest/tantivy/collector/struct.FacetCollector.html)
- [Wikipedia：Faceted search](https://en.wikipedia.org/wiki/Faceted_search)

## 与主核 / AI 的关系

主核 `engine/db/` 的分组聚合（GROUP BY）走"扫描命中 → 按分组键累加 → 输出分组表"，与 tantivy 的分面收集在语义上同构，但主核的分组键是普通列值、层次要靠多列或递归表达；tantivy 把层次编进一个字节串，让子树变成连续区间，一次扫描就能按层级折叠。两者都体现了"把限制/聚合下推到扫描趟内"的原则，而不是先取回全部结果再处理。

对 agent 工程有三点启示：其一，**把层级编码进键**能让树查询变成区间扫描，省掉逐层递归——这对任何要按目录/分类聚合的 agent 都适用；其二，**计数去重要在累加处做**（`previous_collapsed_ord`），否则同一实体多标签会被重复统计，这是分面类 bug 的高发点；其三，**分面与过滤要分清**——统计分布和筛选结果是两个正交操作，混在一起会写出"过滤后计数不变"的错误，agent 在设计查询管线时应把它们建成独立阶段。
