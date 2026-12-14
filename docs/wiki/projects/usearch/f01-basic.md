---
project: usearch
feature: basic
title: 头文件即库：basic 层只依赖标准库
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/basic/ram_index.hpp
    symbols: [ram_index, node_t, scored_node, traversal_context, a_value, a_metric, a_query, a_value_codec, keep_diverse_t, keep_closest_t, columns, unbounded_radius]
  - path: include/usearch/utilities/types.hpp
    symbols: [uuid128_t, u64_t, u32_t, byte_t, status_t, expected, standard_atomic_ref, dummy_waiter_t, dtype_t]
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [growing_buffer, chunked_column, arena_allocator, sorted_buffer, max_heap_dary]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [growing_hash_set, chunked_multimap, keyed_nodes]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [ram_index, scan_scorer, quads_scorer, tiles_scorer]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [highest_kit, f16_serial_quads_kit_t, elementwise_ladder, no_tiles_kit_t]
  - path: include/usearch/dense/types.hpp
    symbols: [nk_dtype_of, quads_ladder, geometry_t]
---

# 头文件即库：basic 层只依赖标准库

## 先讲个场景

你手上有一个只有几百行的 C++ 小工程：几条句子、一组自造的标签、或者一串三维点。你想给它们建一个近似最近邻图索引，按距离把相近的排到前面。第一反应大概是去找一个库，然后面对三个熟悉的麻烦：下载预编译的 `.lib` 或 `.so`、确认编译器和 ABI 版本一致、再往构建脚本里加一串编译选项与宏。要是这个库还绑定了某套特定的数值类型，你还得先把自己的数据拆成定长浮点向量——句子和标签本来就不是向量，这一步从一开始就别扭。

usearch 的 `basic` 层把这三个麻烦一起绕开了。你不需要链接任何预编译库：把 `include/usearch/basic/ram_index.hpp` 连同它下方那几个 `include/usearch/utilities/` 头拖进工程的包含路径，写一个 `#include`，索引模板就长在你的编译单元里。你不需要编译选项来打开某套指令集：这一层的模板只用标准库和仓内 utilities，距离函数由你自己传进去。你也不需要把句子改成浮点数组：`ram_index` 是一个以载荷类型为模板参数的类模板，`std::string`、`std::array<char, 8>`、自造的结构体都能直接作为 `value_type_` 存进节点记录。

这一页讲清楚三件事。「头文件即库」在这份源码里具体长什么样：`#pragma once` 加全模板、全 `inline` 的头，`.cpp` 只服务于预实例化与散装 C ABI，而不在 basic 这一层。basic 层到底吃了哪些头：从 `ram_index.hpp` 顶部那一整段 `#include` 逐个看过去，标准库在左、仓内 utilities 在右，没有第三方的距离库。以及从 basic 往上走到 dense 时多了什么：NumKong 的量化与距离核、ForkUnion 的内存分配、StringZilla 的字符串加速分别落在哪一层、被谁引用。

<figure class="wiki-viz" data-viz="usearch-basic-arch-layers" data-kind="arch-layers" data-title="basic RAM 层到 dense 层的依赖分层：哪一层才引入 NumKong 与 ForkUnion"></figure>

## 一句话职责

`basic::ram_index` 是一个头文件里的图索引类模板：模板参数给出载荷、键、节点 ID 宽度、距离类型、等待器、原子引用模板、分配器与预取提示；索引把任意满足 `a_value` 概念的对象存进分块节点记录，用调用方写的满足 `a_metric` 概念的批量距离函数评分，靠 `keep_diverse_t` / `keep_closest_t` 这类选择器决定邻边，通过 `expected` 与 `status_t` 返回结果和状态。它只 `#include` 标准库头和 `usearch/utilities/` 下五个头，没有任何预编译库、NumKong、ForkUnion 或 StringZilla 依赖；这些外部库从 `dense/` 层才进入视野。

## 机制是什么

### 「头文件即库」在源码里是什么形状

打开 `include/usearch/basic/ram_index.hpp`，第一件事是看到 `#pragma once`——整个文件没有一个需要单独编译的 `.inl` 或同名 `.cpp` 伙伴。类模板、函数模板、概念、常量都在头里定义；需要生成实体函数的地方写成 `inline`（例如 `utilities/types.hpp` 里的 `copy_bytes`）。模板的定义对使用者可见，编译器在实例化点才把它长成本地代码。这就是「拖一个头文件进工程」的字面意思：包含路径对了，模板就能实例化，不存在「找不到库文件」或「库版本不匹配」这一类链接期问题。

源码自身给了两个证据。`test/header_core.cpp` 只 `#include` 标准库头与 `usearch/basic/ram_index.hpp`、`usearch/basic/ram_indexes.hpp`，`main` 里实际 `reserve`、`insert`、`search`、存取键值、走一遍快照往返；`test/header_only_witness.cpp` 再补上 `utilities` 的几个头和 `geospatial/ram_metric.hpp`，把公开接口几乎全实例化一遍。注释写得很直白：RAM 层只需要标准库和操作系统头，整个 tier 作为独立的 header-only 库交付。编译器见到的是完整的模板定义，链接器见不到任何需要解析的库符号。

仓里的 `.cpp` 并不推翻这件事。`src/` 下那批 `ram_variants_*.cpp`、`nvme_variants_*.cpp` 是给预实例化的引擎准备的散装编译单元，`c/usearch/*.h` 加 `src/` 实现的是版本稳定的 C ABI；`cpp/usearch/*.hpp` 是架在这套 ABI 上的 C++ SDK，让不碰模板的用户不再负担编译期成本。换句话讲，选择权在调用方：要零链接，走 `basic/ram_index.hpp` 的模板；要稳定 ABI，走预编译引擎。本页只讲前一条路。另外，`USEARCH_ARCH_*_` 这类宏和 `uint16_t` 之类的固定宽度整数只是标准库设施与平台识别，不是需要用户打开的第三方编译选项。

### 它解决什么

第一，把「距离」从索引里剥离。`basic::ram_index` 不知道什么叫欧氏距离，它只要求传进来的 `metric_type_` 满足 `a_metric`：`reset` 开一轮评分，`push` 收一个候选并返回 `metric_staging_t`，`drain` 把攒下的候选按半径算分并写回距离数组。评分一轮的编排在 `score_queries` 里：每来一个候选就 `push`， staging 满了就 `drain` 一轮再继续。这段逻辑对浮点向量、字符串编辑距离、汉明距离一视同仁——只要度量自己会算。

第二，把「载荷」留给用户。`a_value` 概念只要求类型可默认构造、可移动赋值、可析构且不抛异常。节点记录 `node_t` 里直接放一个 `value_t value`，配合 `key_t key`、可增长的邻居表和状态字；构造时用 `std::make_obj_using_allocator` 从索引的分配器建值。存字符串不需要先把文本变成数字，存序列不需要固定长度——类型系统替你决定了布局。透明查询由 `a_transparent_metric` 表达：度量类型内部声明 `is_transparent`，查询就可以用 `std::string_view` 去问以 `std::string` 存储的索引，免去构造临时对象。

第三，把「失败」编码进返回值而不是异常。`expected<T>` 把值与 `status_t` 绑在一起，`status_t` 用 `status_code_t` 区分内存不足、参数不匹配、超出设计上限、同步契约被违反等情形；调用方解包时自己判断。`reserve`、`insert`、`search`、`plan_insert`、快照 `save`/`load` 全走这条路。对头文件库来说，这意味着用户不必在工程里统一异常开关或 RTTI 配置。

### 它不解决什么

它不提供 SIMD 距离核。想按 CPU 能力挑最佳距离的 `highest_kit`、`f16_serial_quads_kit_t`、`elementwise_ladder` 全在 `dense/ram_metric.hpp`，那一份才依赖 NumKong；basic 层的距离由用户自己写。它不替用户选向量标量类型或量化等级：`nk_dtype_of`、`quads_ladder` 在 `dense/types.hpp` 里，basic 层连 NumKong 的头文件都不包含。

它不做持久化文件格式的实现。basic 层给出的是五列 `columns`：键、邻居前缀和、邻居 ID、值前缀和、值字节，每列是一个调用方放置的 `std::span`，`view()` 把它们转成只读视图。文件用什么格式、写到哪里，由调用方决定；`utilities/safegraphs_format.hpp` 只是随仓带的一种生产者，`basic/shard_checkpoints.hpp` 里的 `shard_columns`、`save_plan_t`、`load_plan_t` 是围绕检查点的编排，不是 basic RAM 索引自己必需的依赖。

它也不假装自己是多层的 HNSW 游走。`basic/ram_index.hpp` 里没有 `entry_point` 成员，节点记录靠 `state` 字里的 `wired_k` 标志由插入方发布，搜索从图里的种子出发按邻居表游走；把这一层讲成「逐层下降的分层图」是对源码的误读。

### 上下游是谁

- **上游**：调用方只需要一个 C++23 编译器和标准库。`utilities/types.hpp` 定义了 `f64_t`、`f32_t`、`u64_t`、`u32_t`、`byte_t`、`uuid128_t`、`status_t`、`expected` 与 `standard_atomic_ref` 等基础词汇；`utilities/ram_buffers.hpp` 提供 `growing_buffer`、`chunked_column`、`arena_allocator`，`utilities/ram_tables.hpp` 提供 `chunked_multimap`、`growing_hash_set` 等容器。它们本身也只依赖标准库和彼此。
- **下游**：`sequence::ram_index` 在 `include/usearch/sequence/ram_index.hpp` 里把 StringZilla 的 `sz::string` 作为载荷、把 `std::string_view` 当视图，实例化 basic 的模板；`shapes::ram_index` 用 NumKong 的形状包；`geospatial::ram_index` 用地球定点位置。这些都是「basic 是骨架、模态做实例化」的具体例子。
- **邻居**：`dense::ram_index` 是同一类思路的专用版本——它的 `ram_index` 以 `quads_kit_type_`、`tiles_kit_type_` 等距离核类型为模板参数，`vector_view_t` 是 `nk::vector_view<scalar_t>`，`scan_scorer_t` 从 `scan_scorer` 里取。它与 basic 并列，不由 basic 派生；两者的公共底座是 utilities 里的容器与类型。

## 数据结构长什么样

### `ram_index` 的八个模板参数

```cpp
template <
    typename value_type_,
    typename key_type_ = uuid128_t,
    typename node_id_type_ = u64_t,
    typename distance_type_ = f64_t,
    typename wait_type_ = dummy_waiter_t,
    template <typename> class atomic_ref_template_ = standard_atomic_ref,
    typename allocator_type_ = std::allocator<byte_t>,
    typename cache_hints_type_ = dummy_cache_hints_t>
    requires a_value<value_type_> && (std::same_as<node_id_type_, u32_t> || std::same_as<node_id_type_, u64_t>)
struct ram_index;
```

这张签名表本身就是「头文件即库」的宣言。载荷、键、ID 宽度、距离类型、等待策略、原子引用、分配器、预取提示全部是参数，默认值都不指向任何外部库。`wait_type_` 默认 `dummy_waiter_t`，`atomic_ref_template_` 默认 `standard_atomic_ref`（后者内部用 `std::atomic_ref`），`allocator_type_` 默认 `std::allocator<byte_t>`。约束把载荷限定为不抛的常规值类型，把节点 ID 限定为 `u32_t` 或 `u64_t`。`max_node_count_k` 取三者最小值：ID 类型能表示的上界、`std::size_t` 的上界、以及地址空间能容纳的记录数——一个纯编译期算式。

对照 `dense::ram_index` 的签名就更清楚分工：它开头是 `quads_kit_type_`、`tiles_kit_type_`、`elementwise_kit_type_`、`rmscast_kit_type_`、`visits_kit_type_` 五个距离核类型，`vector_dtype_k` 直接取 `scalar_t::dtype()`，距离类型固定为 `f32_t`。basic 让用户带度量，dense 把度量编译进索引；前者换来零依赖，后者换来性能。

### 节点记录 `node_t`：载荷就住在里面

```cpp
struct node_t {
    inline static constexpr u32_t wired_k = 1;
    inline static constexpr u32_t held_bit_k = 1;
    u32_t state {0};
    value_t value;
    key_t key {};
    neighbors_buffer_t neighbors;

    node_t() = delete;
    explicit node_t(allocator_t const& allocator) noexcept
        : value(std::make_obj_using_allocator<value_t>(allocator)), neighbors(allocator) {}
};
```

这个记录只放四样东西：状态字、值、键、邻居表。值在节点接线（`wire()`）之前写入，发布后不再改动，直到 `clear` 或重新载入；之后变的只有邻居表。`state` 一位表示已发布（`wired_k`），一位表示邻居表正在被某个写者持有（`held_k`），对它的读改写都通过 `atomic_ref_template_` 包装。没有默认构造函数是刻意的——否则邻居表会被默认分配器悄悄初始化，绕开索引自己的分配器。

节点不按单个对象散落，而是按 `chunk_schedule_spanning` 切成块，由 `chunked_column<node_t, ...>` 管理：块一旦分配就不移动，记录只在 `clear` 时回收 ID。这就是「第一次 `reserve` 或插入才分配内存、之后按需成块增长」的由来。键到节点 ID 的映射是 `chunked_multimap<key_t, node_id_t, std::hash<key_t>, ...>`，同一个键可以对应多个节点。

字符串和序列怎么存？答案不是索引把它们序列化成浮点，而是把它们当作 `value_t` 原样放进 `node_t::value`。仓里的 `test/basic/sentences.cpp` 用 `std::string` 存句子、配一个以 `std::string_view` 为透明查询形式的 Levenshtein 度量；`header_only_witness.cpp` 用 `std::array<char, 8>` 存标签。需要落盘时，调用方写一个满足 `a_value_codec` 的编解码器：`storage_requirements` 报告一个值要几字节，`save` 写字节，`load` 读回预构造的记录。编解码器是模板参数，索引本身不认识任何一种文本格式。

### 一次游走的工作区：`traversal_context`

```cpp
template <typename node_id_type_ = u64_t, typename distance_type_ = f64_t,
          typename context_allocator_type_ = ...>
struct traversal_context {
    using results_array_t = sorted_buffer<scored_node, ...>;        // 最近优先
    using frontier_queue_t = max_heap_dary<8, scored_node, ...>;    // 最远优先
    using visited_set_t = growing_hash_set<node_id_type_, ...>;
    results_array_t results;
    frontier_queue_t frontier;
    visited_set_t visited;
    ...
};
```

每个线程自带一个 `traversal_context`，它的容器放在调用方给的分配器上（可以是每线程 arena），不跨调用存活。`scored_node<node_id_type_, distance_type_>` 只含节点 ID 和距离，两个比较器分别给结果队列（近的在前）和前沿堆（远的在前）排序。`results` 是最终近邻，`frontier` 是待扩展的候选，`visited` 去重，`selected_neighbors` 收集一轮选出的邻边。插入时用 `keep_diverse_t` 按多样性剪枝、或用 `keep_closest_t` 留最近的，两者都是按调用传入的值，不是构造时定死的策略。

### 快照的五列

`columns` 是五个 `std::span`：键、邻居前缀和、邻居 ID、值前缀和、值字节。前缀和列都有 `nodes + 1` 项从零开始，节点 `i` 拥有第 `i` 到第 `i+1` 项之间的切片。`columns_extents_t` 只有三个尺寸：`nodes`、`neighbors`、`value_bytes`。`columns_extents(codec)` 先量，`save(columns, codec)` 按量好的切片写，`load(columns.view(), codec)` 读回。五列由调用方放置在任何连续内存里，索引只认跨度，不认文件。

<figure class="wiki-viz" data-viz="usearch-basic-matrix-grid" data-kind="matrix-grid" data-title="各层头文件与外部依赖的对应矩阵：NumKong、ForkUnion、StringZilla 各落在哪一格"></figure>

## 怎么实现的

### 第一步：从 include 行读出依赖清单

`basic/ram_index.hpp` 顶部十四行标准库 include 是：`<cassert>`、`<cstddef>`、`<cstdint>`、`<cstring>`、`<array>`、`<bit>`、`<concepts>`、`<limits>`、`<memory>`、`<mutex>`、`<shared_mutex>`、`<span>`、`<type_traits>`、`<utility>`。紧接着是五个仓内头：`usearch/utilities/types.hpp`、`usearch/utilities/sanitizers.hpp`、`usearch/utilities/ram_buffers.hpp`、`usearch/utilities/ram_sorts.hpp`、`usearch/utilities/ram_tables.hpp`。逐字核过：这里没有 `<atomic>`——`std::atomic_ref` 被收在 `utilities/types.hpp` 里；没有 `<vector>`、没有 `<string>`，更没有 `<numkong/...>`、`<forkunion/...>` 或 `<stringzilla/...>`。

`utilities/types.hpp` 自己再带 `<cassert>`、`<cstddef>`、`<cstdint>`、`<cstring>`、`<array>`、`<atomic>`、`<bit>`、`<compare>`、`<concepts>`、`<functional>`、`<limits>`、`<optional>`、`<span>`、`<string_view>`、`<type_traits>`、`<utility>`，以及仓内 `usearch/types.h` 与 `usearch/utilities/sanitizers.hpp`。`usearch/types.h` 是 C ABI 头，只定义状态码、平台标识与固定宽度整数一类词汇；它不要求链接。把这条链核对完，「basic 层只依赖标准库与 utilities」就不是口号，而是一份能逐行点名的清单。

### 第二步：概念把度量与载荷的契约写在模板参数上

`a_value<value_type_>` 要求不抛的默认构造、移动赋值与析构；`a_metric<metric_type_, value_type_, distance_type_>` 在它之上要求 `reset(value)`、`push(value) -> metric_staging_t`、`drain(span, radius)` 三个操作都不抛。`a_query` 允许查询类型与存储类型相同，或者度量声明 `is_transparent` 后接受别的查询形式；`a_view_batched_metric` 再进一步要求 `query_view(value)` 把存储值转成视图。这四个概念把「用户自己写距离函数」这件事变成编译期可检查的契约——写错了在实例化处报错，而不是运行到一半才发现。

`metric_staging_t` 只有两个值：`refused_k` 表示这一轮暂存满了，调用方应该先 `drain`；`staged_k` 表示候选已暂存。这个返回类型让度量自己掌握批量大小：昂贵距离可以一次攒几十个候选再算，廉价距离可以来一个算一个。`unbounded_radius<distance_t>()` 在有无穷大的类型上返回无穷大，否则返回最大值，用于「每个距离都要精确」的场景。

### 第三步：度量编排在 score_queries 里，不在索引里

`score_queries` 有两个重载。普通度量走逐查询逐轮：对每个查询反复 `reset`，连续 `push` 直到返回 `refused_k` 或扫完，再 `drain` 一段距离数组。满足 `a_batched_metric` 的度量走一条合并路径：`open_queries` 先把所有查询交给 `reset`，然后所有候选一轮 `push`，按所有阈值里最宽的那个 `drain` 一次。两条路径的返回都是「实际扫到第几个节点」，让上层知道度量是否中途拒收。索引只负责调它，不知道距离是怎么算出来的。

### 第四步：插入先保障，再搬值，再发布

`insert` 是全有或全无的：整批的容量与工作区先在 `claim_` 里拿到，才允许第一个值被移动进去。`plan_insert` 把一批拆给多线程：计划者认领、覆盖并分配整个 ID 区间，每个线程用自己的 `traversal_context` 经计划插入一个互不相交的片段，最后 `finish` 一次性发布。节点 ID 从零连续分配，全 1 的 ID 是哨兵 `missing_k`；分配上限 `max_node_count_k` 把哨兵排除在外。发布靠 `node_t::wire()` 的一次 release 写，其他批次的游走靠 `wired()` 的 acquire 读提前接纳已经接线的节点——没有全局的 entry point 表，也没有分层的下降过程。

### 第五步：搜索把结果留在上下文里

`search` 的重载接受 `search_config_t`、可选的 `fold`、度量和上下文；结果计数与状态包在 `expected<search_result_t>` 里，实际近邻按距离升序留在 `context.results`。`search_if` 用关系谓词替代距离阈值，`scan` 做穷举兜底。`fold` 概念让一次游走把每轮评分的候选 ID 与距离交给调用方折叠，默认折成最近邻，也可以折成别的聚合。同步合同由 `insert` / `search` 的首个模板参数给出：`concurrent_k` 允许任意读写并发，`immutable_k` 宣称无写者，`exclusive_k` 宣称独占并把锁编译掉；违反宣称会得到 `contended_k` 状态而不是静默错值。

### 第六步：从 basic 到 dense，多了哪几样东西

跨到 `dense/ram_index.hpp`，include 行里多出 `<forkunion/atomics.hpp>`、`<forkunion/types.hpp>`、`<numkong/tensor.hpp>`，再往下是仓内 `dense/types.hpp` 与 `dense/ram_metric.hpp`。后者的 include 行直接是 `<numkong/numkong.h>`、`<numkong/types.hpp>`、`<numkong/vector.hpp>`；`dense/types.hpp` 引入 `<numkong/tensor.hpp>` 并提供 `nk_dtype_of`，把仓内 `dtype_t` 映射到 NumKong 的 `nk_dtype_t`。这三步把距离核与张量视图接进索引：dense 的 `vector_view_t` 是 `nk::vector_view<scalar_t>`，`scalar_t` 来自 `quads_kit_type_`，扫描评分器 `scan_scorer_t` 由 `scan_scorer` 依 tiles kit 与 quads kit 特化出来。

ForkUnion 的角色不在距离，而在内存与并发：仓内 `utilities/ram_device.hpp` 引入 `<forkunion/forkunion.h>`、`<forkunion/types.hpp>`、`<forkunion/allocators.hpp>`、`<forkunion/locks.hpp>`，定义 `forkunion_allocator_t` 与执行器用的 arena。NVMe 与 VRAM 的分块、预取、等待器都从这里拿零件。StringZilla 更专一：`include/usearch/sequence/ram_index.hpp` 引入 `<stringzilla/string.hpp>`，用 `sz::string` 存序列、用 `std::string_view` 做视图；`sequence/vram_apple_index.hpp` 还引入 `<stringzilla/metal.h>` 与 `<stringzilla/ngrams/metal.h>` 拼出 GPU 核。dense 目录内没有 StringZilla 的 include——它不是「dense 的加速库」，而是 sequence 模态的载荷库。

### 第七步：NumKong 的位置，以及 simsimd 的痕迹

在本仓这一版里，`numkong/` 是一个 git submodule 挂载点，`.gitmodules` 把它指向 `https://github.com/ashvardanian/NumKong`，`cmake/usearch_siblings.cmake` 把它钉在 8.0.0-rc.1 对应的提交；`forkunion/`、`stringzilla/`、`smashtable/` 同样是 sibling，分别钉在各自提交。头文件侧以 `<numkong/...>` 形式引用，`dense/ram_metric.hpp`、`dense/types.hpp`、`geospatial/ram_metric.hpp`、`shapes/ram_metric.hpp` 及各 VRAM 索引都在用它的张量、cast、距离核与设备源码。`include/usearch/README.md` 把这些 sibling 一次列清：`basic/ram_index.hpp` 与 `basic/ram_indexes.hpp` 加上 utilities 是 header-only 目标 `usearch::header`，其余层才需要同时提供 NumKong、ForkUnion、StringZilla、SmashTable。

关于老一代 SIMD 库：在本仓源码里检索 `simsimd`，命中数是零——`.gitmodules`、CMake、头文件、测试、文档里都没有它。能看到的迁移痕迹只有「现在写的是 NumKong」这一事实：距离 kit 的命名、include 路径、CMake sibling 名单都指向 NumKong，而没有旧的兼容层或改名注释。所以正确的说法是「这一版的距离核由内嵌 sibling NumKong 提供，仓里找不到 simsimd 的引用」，不要写「simsimd 还在某处做后备」。

<figure class="wiki-viz" data-viz="usearch-basic-flow-chart" data-kind="flow-chart" data-title="引入 basic 头文件后编译单元的展开顺序：include 逐个落地、模板只在调用点实例化"></figure>

## 一次操作里数据怎么变

拿最小例子走一遍：索引类型是 `basic::ram_index<std::array<char, 8>, util::u64_t, util::u32_t>`，载荷是 8 字节标签，键是 `u64_t`，节点 ID 是 32 位，距离类型用默认 `f64_t`，度量是调用方手写的汉明距离对象。

| 步 | 动作 | 索引内部发生什么 | 返回值 / 可见状态 |
|---|---|---|---|
| 0 | 写 `#include <usearch/basic/ram_index.hpp>` 并编译 | 预处理器展开 `#pragma once` 保护的头与五个 utilities 头；模板定义进入编译单元，尚无实例 | 编译单元里只有模板定义，没有库符号 |
| 1 | 声明 `narrow_index_t index;` | 构造一个空索引：分配器、等待器、原子引用模板都是默认型，容器还没分配 | `size() == 0`，`capacity() == 0` |
| 2 | `index.reserve(16)` | `claim_` 按块调度预留容量，块内节点记录从索引分配器用 `make_obj_using_allocator` 构造 | `expected<std::size_t>`，容量至少 16 |
| 3 | `index.insert(tags, keys, metric, ids, context)` | 整批容量与上下文先保障；逐片段定位键、写入 `node_t::value` 与 `key`；按度量选边填 `neighbors`；最后 `wire()` 发布 | `expected<insert_result_t>`，`size()` 增长 |
| 4 | `index.search(query, config, metric, context)` | 从种子游走：每轮 `reset`→`push`→`drain`，`frontier` 扩展、`visited` 去重、`results` 保留最近邻 | `expected<search_result_t>`，近邻升序留在 `context.results` |
| 5 | `index.key_of(node_id)` / `index.value_of(node_id)` | 在分块列里按节点 ID 定位记录，返回键或值的引用 | `expected<key_t>` / `expected<value_t const&>` |
| 6 | `columns_extents(codec)` → `save(columns, codec)` | 量五列尺寸，调用方放置跨度，codec 把每个值写进自己的切片；搜索仍可并发跑 | 状态成功，五列被填满 |
| 7 | `load(columns.view(), codec)` 到一个空索引 | 先 `reserve`，再逐记录 `codec.load` 到预构造的 `value`，最后一次性发布整批 | 新索引可继续搜索，键与度数一致 |

### 第 0 步为什么没有链接动作

编译器看到 `expected`、`a_value`、`status_t` 这些定义时不会生成目标代码；只有遇到第 2、3、4 步的具体实例化时，才把 `reserve`、`insert`、`search` 的模板体按当前类型参数生成出来。`test/header_only_witness.cpp` 的做法正是把窄 ID 与宽 UUID 两种实例化都跑一遍，用 existence 当断言：能编译、能插入、能搜到，就证明这一层不需要任何外部库。第 3 步的 `metric` 对象是调用方传进去的，索引不拥有它；同一个索引可以用与建图时不同的度量查询。

### 第 3 步与第 6 步的边界

插入时搬进节点的是原始 `value_t`，不是它的字节；快照时才通过 codec 把值编码进 `columns.values` 的切片。这就是「字符串与序列这类任意载荷也能直接存」的准确含义：内存里是对象，落盘时是字节，两者由用户写的 codec 连接。basic 层不内置任何字符串或向量的编码格式，所以引入 basic 头不会顺带引入 StringZilla。

## 关键取舍

### 取舍一：模板换掉 ABI

把索引做成头文件模板，调用方得到零链接依赖、按载荷类型定制的布局、以及编译期内嵌距离函数；代价是模板定义进了每个使用者的编译单元，编译时间变长，且没有跨语言的稳定 ABI。usearch 同时提供 `c/usearch/*.h` 的 C ABI 和预实例化引擎，正是把「不需要 ABI 的人」和「需要 ABI 的人」分开。选 basic 头就是选前者。

### 取舍二：用户写度量换掉内置距离核

`a_metric` 契约让任意载荷可评分，字符串编辑距离、汉明距离、三维点距离都能进同一个图骨架；代价是用户必须自己保证度量正确、不抛、并且满足 staging 语义，编译器只检查形状不检查数学。dense 层走反方向：把 NumKong 的核绑定成模板参数，牺牲通用性换每轮评分的确定性性能。两条路在同一个仓里并存，不互相包裹。

### 取舍三：概念与 `expected` 换掉运行时多态

载荷、度量、分配器都是模板参数，失败走 `status_t`，没有虚表和 `dynamic_cast`；代价是错误信息是编译期的一大段概念不满足提示，或运行期一个状态码，而不是可读的异常文本。对零依赖的小工程，这个交换划算：不需要异常处理配置，也不需要 RTTI。

### 取舍四：五列快照换掉私有文件格式

`columns` 全由调用方放置，索引只认识跨度和前缀和；代价是用户必须自己管理五块内存的生命周期和写盘顺序，basic 层不提供「一句话保存到文件」。换来的是任意格式都能用——`basic/README.md` 甚至演示了一个自建 `graph.odd` 格式。文件格式的自由度是设计目标，不是遗漏。

## 边界与常见误解

**误解一：以为 basic 层也依赖 NumKong。** 逐行看过 `basic/ram_index.hpp` 的 include 段：标准库加五个 utilities 头，没有 `<numkong/...>`。NumKong 从 `dense/ram_metric.hpp`、`dense/types.hpp` 和模态层才进来；`include/usearch/README.md` 把这条分界线写成了「RAM 层需要标准库，其余层才需要 sibling」。

**误解二：以为仓里还留着 simsimd 作为后备距离库。** 全仓检索 `simsimd` 零命中。距离 kit 现在写作 `f16_serial_quads_kit_t`、`bf16_serial_quads_kit_t` 一类名字，include 是 `<numkong/numkong.h>`，CMake sibling 名单里也只有 NumKong、ForkUnion、StringZilla、SmashTable。

**误解三：以为 `basic::ram_index` 是多层 HNSW，有 entry point 逐层下降。** `basic/ram_index.hpp` 里没有 `entry_point` 成员，`node_t` 用 `state` 的 `wired_k` 位由插入方发布；`traversal_context` 只有结果、前沿堆和访问集。把游走画成分层下降是错误类比。

**误解四：以为 `index_dense.hpp`、`index_sparse.hpp`、`index_plugins.hpp`、`casts.hpp` 是这一版的入口头。** 在这份 3.0.0-rc.1 源码树里，`include/usearch/` 下只有 `basic/`、`dense/`、`geospatial/`、`sequence/`、`shapes/`、`utilities/` 六个子目录；basic 的入口是 `basic/ram_index.hpp`，没有那些旧名字。

**误解五：以为「头文件即库」意味着整个 usearch 都能零依赖、零编译。** 只有 RAM 层的 basic tier 是纯标准库；NVMe、VRAM、dense 与各模态需要 NumKong、ForkUnion、StringZilla、SmashTable 这些 sibling。要全程零链接就用 `usearch::header` 那一条路，要引擎能力就得按 CMake 把 sibling 一起带上。

**误解六：以为字符串载荷必须先转成浮点向量。** `ram_index` 的第一个模板参数就是载荷类型，`std::string`、`std::array<char, 8>` 都能直接存；`test/basic/sentences.cpp` 用的透明查询让 `std::string_view` 直接问 `std::string` 索引。落盘时由 codec 决定字节编码，不是由索引决定。

**误解七：以为 StringZilla 是 dense 层的加速库。** dense 目录内没有 StringZilla 的 include；它出现在 `sequence/ram_index.hpp` 和 `sequence/vram_apple_index.hpp` 里，服务的是字符串序列模态。把它画成「dense 的字符串加速」会弄错依赖方向。

**误解八：以为 forkunion 只是线程池。** 它确实提供线程池与拓扑，但 basic 之外的内存层也靠它：`utilities/ram_device.hpp` 里的 `forkunion_allocator_t`、各 NVMe/VRAM 头里的 `fu::standard_atomic_ref`，都从 ForkUnion 来。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/basic/ram_index.hpp` | `ram_index` | 八参数类模板，零外部依赖的图索引骨架 |
| `include/usearch/basic/ram_index.hpp` | `node_t` | 状态字、载荷、键、邻居表；发布靠 `wired_k` |
| `include/usearch/basic/ram_index.hpp` | `scored_node` | 节点 ID 加距离，结果队列与前沿堆的元素 |
| `include/usearch/basic/ram_index.hpp` | `traversal_context` | 每线程工作区：`results`、`frontier`、`visited` |
| `include/usearch/basic/ram_index.hpp` | `a_value` / `a_metric` / `a_query` / `a_value_codec` | 载荷、度量、查询、编解码的编译期契约 |
| `include/usearch/basic/ram_index.hpp` | `keep_diverse_t` / `keep_closest_t` | 按调用传入的邻边选择策略 |
| `include/usearch/basic/ram_index.hpp` | `columns` / `columns_extents_t` | 五列快照与三个尺寸 |
| `include/usearch/basic/ram_index.hpp` | `unbounded_radius` / `metric_staging_t` | 「全精确」半径与度量暂存返回值 |
| `include/usearch/utilities/types.hpp` | `uuid128_t` / `u64_t` / `u32_t` / `byte_t` | 键、ID、字节的基础类型词汇 |
| `include/usearch/utilities/types.hpp` | `status_t` / `expected` / `standard_atomic_ref` | 状态返回、值与状态捆绑、默认原子引用 |
| `include/usearch/utilities/ram_buffers.hpp` | `growing_buffer` / `chunked_column` / `arena_allocator` | 节点分块、邻居缓冲与暂存分配 |
| `include/usearch/utilities/ram_tables.hpp` | `chunked_multimap` / `growing_hash_set` | 键映射与访问去重 |
| `include/usearch/dense/ram_index.hpp` | `ram_index` / `scan_scorer_t` | 以距离核为模板参数的专用索引 |
| `include/usearch/dense/ram_metric.hpp` | `highest_kit` / `elementwise_ladder` | 按 CPU 能力挑 NumKong 距离核 |
| `include/usearch/dense/types.hpp` | `nk_dtype_of` / `quads_ladder` | 仓内标量到 NumKong 类型的映射 |
| `include/usearch/sequence/ram_index.hpp` | `codec_t` / `view_t` | StringZilla 字符串载荷的编解码与 `std::string_view` 视图 |
| `test/header_core.cpp` | 头文件见证 | 只含 basic 头即可编译运行的证据 |
| `include/usearch/README.md` | 层边界说明 | 哪个目标是纯 header-only、哪个需要 sibling |

## 参考

- [USearch 官方仓库](https://github.com/unum-cloud/USearch)：`include/usearch/basic/ram_index.hpp`、utilities 与各模态头的出处；版本标签对应 3.0.0-rc.1。
- [USearch 模板指南：include/usearch/README.md](https://github.com/unum-cloud/USearch)：header-only 目标 `usearch::header`、sibling 依赖清单、度量与索引用法的原始说明。
- [NumKong 官方仓库](https://github.com/ashvardanian/NumKong)：dense 与各模态层使用的距离核、张量与量化库，本仓以 submodule 形式内嵌。
- [ForkUnion 官方仓库](https://github.com/ashvardanian/ForkUnion)：`fu::standard_atomic_ref`、`forkunion_allocator_t` 与执行器零件的来源。

## 与主核 / AI 的关系

主核的索引层通常用固定向量类型和预编译库，换一种距离或载荷就要改内核接口；对照 basic 层，五条工程启示值得记下：

1. **依赖边界要能逐行点名。** basic 的 include 段可以一条条念出来，纯标准库这一点才可验证。给 agent 写库时，应当要求把「这一层允许 include 什么」写成清单，而不是只在 README 里写「轻量」。
2. **把变化维度做成模板参数，而不是配置项。** 载荷、键、ID 宽度、分配器都是类型参数；选错了在编译期挡住。运行时开关做不到这一点，而 agent 生成的代码最容易把本该编译期确定的东西做成字符串配置。
3. **契约要显式成概念。** `a_value`、`a_metric`、`a_query` 把「什么算合法输入」写进模板约束，实例化处就报错。让 agent 写模板库时，概念比注释可靠。
4. **失败用可判别的返回值，不靠异常约定。** `expected` 与 `status_t` 让调用方必须面对失败，也让头文件库不依赖异常开关。跨语言绑定场景下，这一点尤其重要。
5. **零依赖与能力不是一条轴线上的两端。** basic 选零依赖换通用，dense 选外部核换性能，C ABI 换稳定跨语言——三条路并存。给 agent 设计库时，不要默认「更高层必然包含更低层」；这里的 basic 与 dense 是并列的两种取舍。
