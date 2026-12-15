---
project: typesense
feature: filter-bitmap-id-intersection
title: filter 条件求交：把范围、等值、地理条件统一成有序 ID 集再逐次收窄
page_type: feature
schema_version: 2
refs:
  - path: src/index.cpp
    symbols: [do_filtering, do_filtering_with_lock, curate_filtered_ids, process_curated_ids, float_to_in64_t]
  - path: src/num_tree.cpp
    symbols: [range_inclusive_search, search, insert, lower_bound]
  - path: include/num_tree.h
    symbols: [num_tree_t, int64map, range_inclusive_search]
  - path: include/field.h
    symbols: [filter, extract_num_comparator, validate_numerical_filter_value, RANGE_INCLUSIVE]
  - path: include/array_utils.h
    symbols: [ArrayUtils, and_scalar, or_scalar, exclude_scalar]
  - path: src/collection.cpp
    symbols: [get_filter_ids, parse_filter_query]
---

# filter 条件求交：把范围、等值、地理条件统一成有序 ID 集再逐次收窄

## 先讲个场景

一个商品搜索页同时挂着三个筛选条件：价格在一百到五百之间、品牌是苹果、有货。用户在界面上每勾一个框，都期待结果变少而不是变多——这是最朴素的 AND 语义。引擎要回答的问题是：这三件事分别由三套完全不同的机制负责，价格是数值范围、品牌是字符串词项、有货是布尔值，它们各自算出来的命中集合形态也完全不一样，怎么把它们合成「同时满足三个条件」的那一份文档列表。

Typesense 的答案不是逐文档扫一遍 JSON 再判断三个条件，而是把每个条件先变成一个「文档内部编号」（seq_id）的有序集合，然后做集合求交。数值范围从 `num_tree` 的有序映射扫描出一串 ID，字符串品牌从 ART 叶子挂的 posting 列表求交出一串 ID，布尔值从另一棵 `num_tree` 取等值的 ID。三条来源各异的 ID 流，最终都归一成同一种东西——一段升序排列的 `uint32_t` 数组——再由 `ArrayUtils::and_scalar` 反复求交。这一页要讲清的就是这条「先归一、再求交」的流水线：为什么必须统一表示，每一类条件怎么产出那串 ID，以及 `filter_ids` 这个缓冲如何在多个条件之间被一次次收窄。

顺带澄清一个用词：这里的「位图」是宽泛说法。源码里真正用的不是按位压缩的 bitset，而是有序的 32 位整数数组加二分/归并集合运算——`ArrayUtils::and_scalar`、`or_scalar`、`exclude_scalar`。理解这一点很重要，否则会去找源码里并不存在的位图结构。

## 一句话职责

`Index::do_filtering` 遍历每个 `filter` 条件，按字段类型从 `num_tree`、ART posting 或地理索引算出该条件命中的 seq_id 集合，逐条与 `filter_ids` 缓冲做 `and_scalar` 求交，最终留下同时满足所有条件的升序 ID 数组交给后续检索阶段。它把「怎么算一个条件」与「怎么合并多个条件」两件事拆开：前者按类型可以有完全不同的实现，后者永远只是一步线性归并。从调用方看，它原地改写一对 `uint32_t*` 与长度引用，用空指针表示「没有任何文档满足全部条件」，下游据此短路，不再做打分与候选收集。

## 机制是什么

### 两类条件，两种产出路径

过滤条件的产出方式按字段类型分成两条完全不同的路径。数值、浮点、布尔字段走 `num_tree`：它内部是一棵以 `int64_t` 值为键、以 ID 列表为值的有序映射 `int64map`，等值查找用一次 `find`，范围查找用 `lower_bound` 定位起点再沿键顺序迭代。字符串字段走 ART：先把过滤值分词，每个词在 `search_index` 的 ART 树里 `art_search` 找到叶子，叶子挂着的 posting 列表再求交，最后还要用 `get_exact_matches` 把「包含全部词」收紧成「值完全相等」。地理字段又自成一派，先用 S2 区域词项索引做近似筛选，再逐个点做精确 `Contains` 判定。

### 为什么必须先统一成同一种表示

这三条路径的产物形态各不相同：范围扫描吐出一个临时 vector，字符串求交吐出一个 newly-allocated 数组，布尔补集来自 `exclude_scalar` 的输出。如果让下游检索阶段分别理解每一种形态，代码会爆炸成条件类型的笛卡尔积。`do_filtering` 的做法是在每个条件算完后，无论来源如何，都归一成「`uint32_t* result_ids` 加 `size_t result_ids_len`」这一对值，再统一进入求交分支。这个归一动作是整个过滤子系统的枢纽：它把「怎么算一个条件」与「怎么合并多个条件」两件事彻底解耦，前者可以按类型各自复杂，后者只需要一个 `and_scalar`。

### AND 语义等价于逐次求交

多个条件之间的 AND 不是一次性构造一个复合表达式，而是折叠：`filter_ids` 从第一个条件的完整集合开始，之后每来一个条件就把它与当前集合求交，交集就地覆盖旧缓冲。集合论上，A∩B∩C 与 (((A∩B)∩C) 等价，所以逐次求交在结果上完全等价于一次性求多个集合的交。这个折叠结构还带来一个副作用友好的性质：任何一步交集为空，后面的条件就无需再算——这正是 `enable_short_circuit` 参数存在的意义。

<figure class="wiki-viz" data-viz="typesense-filter-cond-merge" data-kind="graph-relate" data-title="num_tree 范围结果与 ART 精确结果如何汇入同一个 filter_ids 交集"></figure>

## 数据结构长什么样

### filter 条件：字段名、值列表与比较器三元组

一个过滤条件在 `include/field.h` 里是 `struct filter`，只有三个成员：`field_name` 字符串、`values` 字符串数组、`comparators` 枚举数组。`values` 与 `comparators` 一一对应——一个字段可以同时带多个条件，比如 `price:>100` 与 `price:<500` 会拆成两个值、两个比较器。比较器类型是 `NUM_COMPARATOR` 枚举，取值包括 `EQUALS`、`NOT_EQUALS`、`LESS_THAN`、`LESS_THAN_EQUALS`、`GREATER_THAN`、`GREATER_THAN_EQUALS` 与 `RANGE_INCLUSIVE`。`filter::extract_num_comparator` 负责从用户写的字符串里解析出这个枚举：先按两字符操作符 `<=`、`>=` 判断，再按单字符 `<`、`>`，最后才看是否含 `..` 区间符——顺序不能反，否则 `>=` 会被 `<` 抢先匹配。

### num_tree：值到 ID 集的有序映射

`num_tree_t` 的核心成员是 `int64map`，一个以 `int64_t` 为键的有序映射，值是经过压缩的 ID 列表（`ids_t`）。有序是它区别于普通哈希表的关键：`lower_bound(value)` 能直接跳到第一个不小于目标值的键，范围扫描只需从这个迭代器一路走到上界，不必遍历全部键。整数直接 `stol` 存进去；浮点要先经 `Index::float_to_in64_t` 做保序编码——把浮点位模式拷进 `int32_t`，负数再做一次异或翻转，这样编码后的整数大小顺序与浮点大小顺序一致，才能复用同一套有序比较。布尔值最简单，直接编成 0 或 1。

### ArrayUtils 的三个集合原语

`include/array_utils.h` 的 `ArrayUtils` 提供三个静态方法，全部要求输入是升序数组：`and_scalar` 求交、`or_scalar` 求并、`exclude_scalar` 求差（从 src 中排除 filter 里的元素）。它们都返回输出数组的长度，并通过传出参数交回新分配的数组。`and_scalar` 是双指针归并：两个升序数组各持一个游标，相等就写入输出并同时前进，不等就推进较小的一侧。因为是归并而非「对 A 每个元素去 B 里二分」，复杂度是线性的 O(lenA+lenB)——这是「有序表示」换来的直接好处。

### filter_ids 缓冲：贯穿始终的那一对值

`filter_ids` 是一个 `uint32_t*&` 引用加 `uint32_t& filter_ids_length` 长度，由调用方持有、由 `do_filtering` 原地改写。它有三种状态：初始为 `nullptr`/0，表示还没有任何条件产出集合；中间为某条件的完整命中集；末尾为所有条件求交后的最终集。函数结束前如果发现长度为 0，会把指针 `delete` 掉并重新置回 `nullptr`——用「空指针」而不是「零长度数组」表示空结果，这样下游只需要判一次空就能短路。

### curated 结果与 seq_ids：两条旁路输入

除了常规条件，过滤还要处理置顶（curated）文档。`process_curated_ids` 从 override 的 `included_ids` 取出置顶 seq_id，按位置排成 `included_ids_map`；`filter_curated_hits` 开关决定置顶文档是否也要受过滤约束——打开时先与 `filter_ids` 求交，关掉时置顶文档直接绕过过滤。`curate_filtered_ids` 则反过来，从 `filter_ids` 里排除置顶文档和被排除词项关联的 ID，避免同一篇文档既算置顶又算普通命中。当没有过滤条件时，它还负责从 `seq_ids`（全库有效 ID 的压缩列表）uncompress 出全集作为起点。

<figure class="wiki-viz" data-viz="typesense-filter-ids-buffer" data-kind="collection-state" data-title="filter_ids 缓冲在多个条件间被 and_scalar 逐次收窄的状态"></figure>

## 怎么实现的

### do_filtering 的循环骨架

`do_filtering` 的主体是一个对 `filters` 数组的 `for` 循环，循环变量 `i` 同时承担「是否是第一个条件」的判断。每个条件先做三件事：识别特殊字段、检查是否有对应索引、按字段类型分派到具体的产出逻辑。产出统一落到局部变量 `result_ids`/`result_ids_len`。循环末尾是那个关键的合并分支：`i == 0` 时直接把 `result_ids` 赋给 `filter_ids`（第一个条件不需要求交）；`i > 0` 时调用 `ArrayUtils::and_scalar(filter_ids, filter_ids_length, result_ids, result_ids_len, &filtered_results)`，随后 `delete` 掉左右两个旧数组，把交集装回 `filter_ids`。这个 i 分支把「初始化缓冲」与「收窄缓冲」两种语义压在同一个循环里，是整个函数最核心的十行代码。

### id 字段的特殊路径

字段名为 `id` 的条件走一条完全独立的短路分支，因为它操作的是用户可见的字符串 id 而非内部字段索引。代码遍历 `values`，对每个 id 字符串 `std::stoul` 转成整数，全部塞进 `result_ids`，然后 `std::sort` 排序——注意这一步保证有序，否则合并时 `and_scalar` 的前提就被破坏。之后同样按 `i == 0` 决定是直接赋值还是求交，再 `continue` 跳过后续所有类型分派。这条路径没有 `num_tree` 也没有 ART，纯粹是字符串 id 到 seq_id 的直接映射。

### 索引存在性检查

进入类型分派前，代码先检查 `search_index`、`numerical_index`、`geopoint_index` 三个映射里是否有这个字段名。三者都没有就 `continue` 跳过该条件——一个没有建索引的字段无法被过滤，这是全内存索引设计下的硬性前提。跳过而不是报错，意味着对未索引字段的过滤等价于「不加这个约束」，这是源码的实际行为，理解时要注意与「过滤掉全部」区分开。

### 整数与浮点：范围查找的有序扫描

整数分支遍历 `values`，对每个值 `std::stol` 后判断比较器：若当前是 `RANGE_INCLUSIVE` 且后面还有一个值，就取下一个值作为区间上界，调用 `num_tree->range_inclusive_search(value, range_end_value, ...)`，并把索引 `fi` 额外加一跳过上界那个值；否则走单值 `num_tree->search(comparator, value, ...)`。浮点分支结构完全相同，只是每个值先经过 `float_to_in64_t` 编码。`range_inclusive_search` 内部先 `int64map.lower_bound(start)` 定位起点，然后 `while` 循环一路走到键大于 `end` 为止，把途经每个键的压缩 ID 列表 uncompress 出来累加到 vector；累加完用 `gfx::timsort` 排序，再用 `or_scalar` 并回已有的 `*ids`。这里必须先排序再并，因为 `or_scalar` 要求两个输入都有序。

<figure class="wiki-viz" data-viz="typesense-filter-range-scan" data-kind="tree-ops" data-title="range_inclusive_search 沿 int64map 有序键扫描并 uncompress ID 列表"></figure>

### 布尔：NOT_EQUALS 的补集构造

布尔分支把值编成 0 或 1。遇到 `NOT_EQUALS` 时不能直接从 `num_tree` 取「不等于」的键——有序映射擅长的是「等于某个键」或「某个范围」，不擅长「除某个键以外的全部」。代码的做法是先用 `num_tree->search(EQUALS, bool_int64, ...)` 取出要排除的那一组 ID，再从 `seq_ids->uncompress()` 拿到全库 ID，用 `ArrayUtils::exclude_scalar` 做差集得到补集，最后 `or_scalar` 并回 `result_ids`。这是一次「以全集减子集」的间接构造，代价是必须展开整个 `seq_ids`，但换来了比较器语义的统一。

### 地理：近似筛选加精确判定的两阶段

地理分支先解析过滤值。`x, y, radius, unit` 四段且末段不是浮点，说明是圆形范围：半径按 km 乘一千、按 mi 乘 1609.34，转成弧度后构造 `S2Cap`；末段是浮点则按多边形处理，用顶点构造 `S2Loop` 并 `Normalize` 保证逆时针。接着用 `S2RegionTermIndexer` 的 `GetQueryTerms` 拿到覆盖该区域的词项，逐个去 `geopoint_index` 查倒排，把候选 ID 汇总。源码注释明确写着这批候选只是「approximately within query radius」，所以还有第二阶段：单 geo 字段从 `sort_index` 取出打包坐标、`unpack_lat_lng` 解出点，`query_region->Contains` 逐个精判；geo 数组字段则从 `geo_array_index` 取任意一点命中即可。精确集再用 `or_scalar` 并回 `result_ids`。

### 字符串：分词、posting 求交与精确匹配

字符串分支最复杂。它先对过滤值用 `Tokenizer` 分词——一个值里可能有多个词，注释举例 `country: South Africa` 必须当成 AND。每个词 `art_search` 找叶子，收集到 `posting_lists`。若要求的词数多于实际找到的叶子数且比较器不是 `NOT_EQUALS`，说明不可能全部命中，`continue` 跳过。否则 `posting_t::intersect(posting_lists, result_id_vec)` 把各词的 posting 求交，得到「包含全部词」的文档。若比较器是 `EQUALS` 或 `NOT_EQUALS`，还要再过一道 `posting_t::get_exact_matches`，把「包含词」收紧成「字段值恰好等于过滤值」——这是数组字段与整值相等的关键区分。

### NOT_EQUALS 的尾部约定与全库兜底

字符串 `NOT_EQUALS` 分支有一个重要约定：上游保证它排在 filters 列表末尾。代码注释写明这一点，因为 `NOT_EQUALS` 需要从「已有结果或全库」里排除命中集——如果它不在末尾，后续条件又会把刚排除的文档重新加回来。`ids` 为空时，若 `filter_ids` 已有值就复用它，否则 `seq_ids->uncompress()` 展开全库。用 `exclude_scalar` 得到差集后替换 `ids`。正因为依赖这个顺序约定，解析器在构造 filters 时会把 NOT_EQUALS 条件挪到最后。

### 空结果的归零处理

循环结束后有一段统一的收尾：若 `filter_ids_length == 0`，`delete` 掉 `filter_ids` 并置为 `nullptr`。这一步把「交集为空」编码成空指针，让下游 `run_search` 可以在 `do_filtering` 之后立刻判空并提前返回——源码里确实有这样的短路：`if(!filters.empty() && filter_ids_length == 0)` 就直接结束检索。这个约定贯穿整个读路径，是过滤阶段与检索阶段之间的隐式协议。

### do_filtering_with_lock 的只读包装

`do_filtering_with_lock` 是给只读场景的包装：它拿一把 `shared_lock`（共享锁），然后直接调用 `do_filtering(..., false)`。共享锁允许多个读并发，因为过滤只读取索引不修改。`enable_short_circuit` 传 false，是因为独立过滤调用（如导出的 `get_filter_ids`）需要完整结果，不能提前停。`Collection::get_filter_ids` 就是走这条路径，为导出、删除等按条件选文档的操作提供 ID 集合。

### 短路参数 enable_short_circuit

`enable_short_circuit` 参数在 `run_search` 路径里被用来控制「交集一旦为空是否立即退出循环」。虽然当前版本的循环体没有在每个条件后立刻 break，但这个参数作为契约存在，把「检索求快」与「导出求全」两种需求分开表达。理解它的正确方式不是去找它在哪里 break，而是认识到过滤被设计成两种可切换的策略入口——这正是同一个 `do_filtering` 既要服务在线检索、又要服务批量导出的原因。

### 从过滤缓冲到置顶处理的衔接

`do_filtering` 产出的 `filter_ids` 不会直接成为最终结果。回到 `run_search`，它先调用 `process_curated_ids`，把置顶文档按 `filter_curated_hits` 开关决定是否用 `and_scalar` 与过滤集求交；再调 `curate_filtered_ids`，从过滤集里排除置顶与被排除词项。只有经过这两步，`filter_ids` 才作为「普通候选的准入集合」传给分词检索、Topster 收集等后续阶段。把这三步分开，是为了让置顶逻辑可以独立于过滤逻辑演进——这也是 `filter_curated_hits` 能作为一个独立开关存在的前提。

## 一次操作里数据怎么变

把折叠过程落到一条具体查询上，最能看清缓冲是怎么一步步缩小的。设集合里有文档 seq_id 1 到 1000，查询条件是 `price:[100..500] && brand:apple && in_stock:true`。

### 起点：缓冲为空

进入 `do_filtering` 时 `filter_ids` 是 `nullptr`、`filter_ids_length` 是 0。三个条件已经由 `filter::parse_filter_query` 解析成三条 `filter`，比较器分别是 `RANGE_INCLUSIVE`、`EQUALS`、`EQUALS`。此时缓冲里什么都没有，等待第一个条件填充。

### 第一步：价格区间填充缓冲

i=0，整数分支走 `num_tree->range_inclusive_search(100, 500, ...)`。假设 `int64map` 里 100 到 500 之间的键对应 ID 共 300 个，timsort 排序后得到升序数组。因为 i==0，直接赋值给 `filter_ids`，长度变成 300。此刻缓冲表示「价格满足条件的 300 篇」。

### 第二步：品牌条件求交

i=1，字符串分支把 `apple` 分词成一词，`art_search` 找到叶子，`posting_t::intersect` 得到包含该词且整值相等的 ID，假设 120 个且都已升序。进入合并分支，i>0 成立，`and_scalar` 对 300 个价格 ID 与 120 个品牌 ID 做归并求交，假设交集 80 个。旧的 300 长数组与 120 长数组都被 `delete`，`filter_ids` 换成 80 长的交集。此刻缓冲表示「价格与品牌同时满足的 80 篇」。

### 第三步：布尔条件再求交

i=2，布尔分支把 `true` 编成 1，`num_tree->search(EQUALS, 1, ...)` 取出有货的 ID，假设 500 个。再次 `and_scalar`，80 与 500 的交集假设 60 个。缓冲缩到 60。三个条件折叠完毕，`filter_ids_length` 为 60，非空，不做归零。

### 第四步：交给置顶与检索阶段

回到 `run_search`，`process_curated_ids` 检查 override 里有没有置顶文档。假设 `filter_curated_hits` 打开且有一篇置顶文档 seq_id=7 不在 60 个交集里，它会被 `and_scalar` 从置顶列表里剔除；`curate_filtered_ids` 再从 60 个里排除置顶已占用的 ID。最终普通候选集进入分词检索，与文本命中集合并打分。如果三个条件里任意一步交集为空，`filter_ids` 归零，`run_search` 提前返回空结果，不再做打分。

### 反向观察：若把条件顺序换掉

把库存条件挪到第一位，缓冲先装 500 个有货文档，品牌求交得到约 60 篇，价格再求交仍是同一批 60 篇。结果完全相同，但中间缓冲的峰值从 300 变成 500——`and_scalar` 的线性归并代价随之变化。这说明逐次求交的等价性只保证最终集合，不保证中间开销；把选择性最强的条件放前面能减小后续每一步的数组长度，这是查询优化器可以做的重排空间，而当前版本的 `do_filtering` 严格按用户给定顺序折叠。

## 关键取舍

**有序数组求交换来了线性合并，代价是每步都要分配新数组。** `and_scalar` 的双指针归并就地把复杂度压到 O(lenA+lenB)，但每次求交都 `new` 一个新数组并 `delete` 两个旧数组。这与位图方案形成对照：位图求交是逐字节与运算、零分配，但在 ID 稀疏的千万级集合里内存占用高。Typesense 选数组，是因为它的 ID 通常稠密且集合在求交后迅速变小。

**范围走有序映射扫描换来了免全表比较，代价是范围大时要展开很多键。** `num_tree` 的 `lower_bound` 让范围查找从起点直接开始，但上界很大时会把沿途每个键的 ID 列表都 uncompress 一遍并累加。这是「用键的有序性换比较次数」的典型取舍：窄范围极快，宽范围退化成接近全量展开。

**统一成 ID 数组换来了条件解耦，代价是丢失了条件的来源信息。** 一旦归一成 `uint32_t*`，下游就不知道这批 ID 是价格算出来的还是品牌算出来的。这简化了合并逻辑，但也意味着无法做「按条件加权」这类需要来源语义的操作——过滤在这一版设计里纯粹是二值的准入判定，不带分数。

**字符串精确匹配额外过一遍 get_exact_matches，换来了值相等的语义正确，代价是两次 posting 扫描。** 先从 posting 求交得到「包含全部词」，再逐文档确认「整值相等」。对数组字段尤其必要，因为「包含 apple 这个词」与「某个数组元素恰好是 apple」不是一回事。

## 边界与常见误解

1. **误解：「filter 用的是位图。」** 源码里没有 bitset 结构，真正用的是升序 `uint32_t` 数组加 `ArrayUtils::and_scalar` 归并求交。只有理解「有序」这个前提，才能解释为什么合并是线性的。

2. **误解：「布尔的 NOT_EQUALS 是从 num_tree 直接取不等于的键。」** 有序映射做不到这一点。代码是先取等值集，再从 `seq_ids` 展开全库做 `exclude_scalar` 差集。

3. **误解：「多个条件是逐个文档判断所有条件。」** 实际是每个条件各自产出完整 ID 集，再折叠求交。这是集合运算，不是逐文档扫描 JSON。

4. **误解：「字符串过滤 value:apple 只要文档含 apple 词就算命中。」** `EQUALS` 比较器还要过 `get_exact_matches`，对数组字段是「某个元素整值相等」，比「包含词」更严格。

5. **误解：「浮点过滤直接用原始浮点值查 num_tree。」** 必须先经 `float_to_in64_t` 保序编码，否则浮点位模式的大小顺序与整数顺序不一致，范围查找会错。

6. **误解：「地理过滤用 S2 词项查出来就是精确结果。」** 源码注释明确说那是近似候选，还要用 `query_region->Contains` 逐个精判；geo 数组字段只要有任意一个点命中即可。

7. **误解：「置顶文档一定绕过过滤。」** 只有 `filter_curated_hits` 关闭时才绕过；打开时置顶集要先与 `filter_ids` 求交，不匹配的置顶文档会被剔除。

8. **误解：「交集为空时用零长度数组表示。」** 函数会把指针 `delete` 并置回 `nullptr`，下游靠判空指针短路，而不是靠长度为零。

## 源码落点

过滤主逻辑在 `src/index.cpp` 的 `Index::do_filtering`（条件循环、类型分派、逐次求交与空结果归零）与 `Index::do_filtering_with_lock`（共享锁只读包装）。有序扫描在 `src/num_tree.cpp` 的 `num_tree_t::range_inclusive_search` 与 `num_tree_t::search`，保序编码在同文件调用方所在的 `Index::float_to_in64_t`。条件结构 `filter`、`extract_num_comparator` 与 `NUM_COMPARATOR` 枚举在 `include/field.h`，集合原语在 `include/array_utils.h` 的 `ArrayUtils`。置顶衔接在 `src/index.cpp` 的 `process_curated_ids` 与 `curate_filtered_ids`，条件解析入口在 `src/collection.cpp` 的 `get_filter_ids` 与 `parse_filter_query`。

## 参考

- [Typesense 官方文档：过滤](https://typesense.org/docs/guide/filtering.html)
- [Typesense GitHub 源码：do_filtering 与 num_tree](https://github.com/typesense/typesense/blob/master/src/index.cpp)
- [S2 Geometry 库：区域覆盖与 Contains 判定](http://s2geometry.io/devguide/s2region.html)

## 与主核 / AI 的关系

过滤的「先归一、再求交」是一个很值得 AI 检索场景借鉴的模式。知识库检索常常同时要按权限、时间、标签、数值范围多路约束，如果每一路约束都让下游理解一种专属形态，系统很快会变成条件类型的笛卡尔积。Typesense 的做法是先把所有约束压成同一种准入集合，再用一个统一的集合运算折叠——这让下游只面对「一个有序 ID 数组」，复杂度被隔离在过滤阶段内部。对 agent 的启示是：**多路召回或多路约束的融合，应该先定义统一货币，再谈融合算法**；没有共同表示，融合逻辑会随来源数量线性膨胀。

另一方面，这里用有序数组而非位图，提醒我们在「集合大小动态变化」的场景里要重新评估数据结构。位图在稠密全集上求交极快，但当每一轮求交都大幅缩小集合时，稀疏有序数组的分配开销可以接受，且内存与集合大小成正比。对 agent 的启示是：**别看到「过滤求交」就条件反射选位图**，先看集合是稠密还是稀疏、是稳定还是逐轮收缩，再决定用 bitset 还是有序数组。Typesense 的 ID 在过滤后急剧变小，这是它选数组而不是位图的根本原因。
