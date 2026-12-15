---
project: vespa
feature: hnsw-index-config
title: HnswIndexConfig：核内图配置的五项字段
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_config.h
    symbols: [HnswIndexConfig, max_links_at_level_0, max_links_on_inserts, neighbors_to_explore_at_construction, min_size_before_two_phase, heuristic_select_neighbors]
  - path: searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp
    symbols: [DefaultNearestNeighborIndexFactory, HnswIndexConfig, max_links_per_node, neighbors_to_explore_at_insert]
  - path: searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h
    symbols: [HnswIndexParams, max_links_per_node, neighbors_to_explore_at_insert, distance_metric, multi_threaded_indexing]
  - path: config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java
    symbols: [HnswIndexParams, DEFAULT_MAX_LINKS_PER_NODE, DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT, maxLinksPerNode, neighborsToExploreAtInsert, multiThreadedIndexing]
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, maxlinkspernode, neighborstoexploreatinsert, multithreadedindexing]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp
    symbols: [max_links_for_level, select_neighbors, prepare_add_document, internal_prepare_add_node, shrink_if_needed]
---

# HnswIndexConfig：核内图配置的五项字段

## 先讲个场景

你在 `.sd` 里给一个张量字段声明 HNSW 索引，写 `hnsw` 块时只填了 `max-links-per-node` 和 `neighbors-to-explore-at-insert` 两个数字，其余都没动。喂数据、查询都正常，但你并不清楚这两个数字到了 C++ 核里变成了什么。答案是它们没有原样传下去：Java 侧声明的两个参数经过派生配置、属性配置、转换函数几跳之后，被 C++ 的工厂重新装配成一个 `HnswIndexConfig` 对象，而这个对象一共只有五个字段——两个连边上界、一个探索数、一个门槛、一个布尔开关。其中两个字段（`min_size_before_two_phase` 与 `heuristic_select_neighbors`）根本不是用户在 schema 里写的，而是工厂写死的 10000 与 true。换句话说，schema 里能看到的参数与核里真正生效的配置不是一一对应关系：用户写的参数先汇成一份配置对象，再喂给建图流程，路径只有一条，查询期没有任何入口能改它。这一页讲清这五个字段在哪定义、各自控制建图的哪一步、以及它们怎么从 Java 声明走到 C++ 核。

## 一句话职责

`HnswIndexConfig` 是 C++ 核内一份不可变的小配置：五个字段分别定死第 0 层连边上界、其余层连边上界、建图探索数、两阶段写入门槛与启发式选边开关，由 `DefaultNearestNeighborIndexFactory` 一次性装配后交给 `HnswIndex`，建图期间只读不改。

## 机制是什么

### 五个字段定义在一个类里

`hnsw_index_config.h` 里的 `HnswIndexConfig` 是一个纯数据类：私有五个字段，公有构造函数一次全部初始化，五个 getter 只读返回。没有 setter，没有默认值参数，没有配置文件加载——要造一个配置对象就必须把五个值都给出来。五个字段是：`_max_links_at_level_0`、`_max_links_on_inserts`、`_neighbors_to_explore_at_construction`、`_min_size_before_two_phase`、`_heuristic_select_neighbors`。前四个是 `uint32_t`，最后一个是 `bool`。这种"字段少、构造期全给齐、之后不可变"的形态，决定了它在建图里的角色是一份固定契约，而不是可调的运行参数。

### 两个连边上界分管不同层

`max_links_at_level_0` 与 `max_links_on_inserts` 不是重复配置。`HnswIndex::max_links_for_level(level)` 的实现是一行三元表达式：`(level == 0) ? _cfg.max_links_at_level_0() : _cfg.max_links_on_inserts()`。第 0 层用一个上界、更高层用另一个，因为第 0 层是搜索入口，通常允许更多连边以提高召回；更高层只负责快速下降，度数可以小一些。工厂装配时把用户写的 `max_links_per_node`（记作 m）映射成 `m * 2` 给第 0 层、`m` 给其他层——于是 schema 里一个数字在核里变成两个相关但不同的值，倍数关系是硬编码的。

### 探索数控制建图时的搜索宽度

`neighbors_to_explore_at_construction` 在建图时传给 `search_layer`：`internal_prepare_add_node` 每层调 `search_layer(stats, *df, _cfg.neighbors_to_explore_at_construction(), 0.0, false, best_neighbors, search_level, nullptr)`。这个参数决定插入时在当前层沿图走多宽、收集多少候选，再交给 `select_neighbors` 剪到连边上界。它对应 Java 侧的 `neighborsToExploreAtInsert`，默认 200。注意名字里的"construction"：它只在建图（插入）时用，查询时的探索宽度是另一套参数，不在这个类里。

### 两阶段门槛决定写入路径

`min_size_before_two_phase` 决定"图还很小"时的特殊处理。`prepare_add_document` 读 `active_nodes`，小于这个门槛就返回 `PreparedFirstAddDoc`，让 `complete_add_document` 直接退回 `add_document`——注释写明"the first documents added will do all work in write thread to ensure they are linked together"。过了门槛才走 prepare/complete 两阶段，让读线程在读守卫下安全并发。工厂给它写死 10000，schema 里没有对应项。

### 启发式开关决定怎么选邻居

`heuristic_select_neighbors` 是最后一个字段，一个布尔。`select_neighbors` 里若它为真就走 `select_neighbors_heuristic`——按距离排序后逐个检查"是否已有更近的邻居遮挡了它"，用遮挡规则挑出空间上分散的邻居；为假则走 `select_neighbors_simple`——纯按距离排序取前 max_links 个。工厂写死 `true`，所以默认建图一定走启发式。这个开关同样不暴露在 schema 里。

### 它不解决什么

`HnswIndexConfig` 不控制查询期行为——探索宽度、过滤、排序都在别处。它也不做校验：五个值由工厂算出来，类本身不检查合法性，写 0 或负数（转成无符号）会怎样它不管。它更不负责持久化成独立配置对象——它随索引一起构造，保存的是图结构而非这份配置。`HnswIndexExplorer` 只把其中三项（两个连边上界与探索数）暴露到状态接口里，两阶段门槛与启发式开关并不对外可见，这说明它们被视为内部实现细节。

<figure class="wiki-viz" data-viz="vespa-hnsw-cfg-five-fields" data-kind="struct-layout" data-title="HnswIndexConfig 五个字段的定义布局"></figure>

## 数据结构长什么样

### 类定义逐字看

`hnsw_index_config.h` 全文只有 36 行。命名空间 `search::tensor` 下，类私有区依次是四个 `uint32_t` 与一个 `bool`；公有构造函数接收五个同名带 `_in` 后缀的参数，初始化列表逐一对号入座；五个 getter 各返回一行。没有虚表、没有基类、没有友元。`HnswIndex` 把它作为成员 `_cfg` 持有，在 `hnsw_index.h` 里与其他成员（图、向量访问、距离工厂、层数生成器、id 映射）并列。`_cfg` 是值成员而非指针，生命周期完全随索引对象。

### 工厂怎么装配这五个值

`DefaultNearestNeighborIndexFactory::make` 接收 `search::attribute::HnswIndexParams& params`，先取 `uint32_t m = params.max_links_per_node()`，然后一行造出配置：`HnswIndexConfig cfg(m * 2, m, params.neighbors_to_explore_at_insert(), 10000, true);`。五个实参按顺序对应五个字段：第 0 层上界是 m 的两倍、其他层是 m、探索数直接取参数、两阶段门槛是字面量 10000、启发式开关是字面量 true。接着按 `multi_vector_index` 布尔值选 `HnswIndex<MULTI>` 或 `HnswIndex<SINGLE>` 实例化，把 cfg 传进构造函数。一个 cfg 对象同时喂给两型中的一型，装配路径不分叉。

### Java 侧的三个参数与两个默认值

`config-model/.../HnswIndexParams.java` 声明三个 `Optional` 字段：`maxLinksPerNode`、`neighborsToExploreAtInsert`、`multiThreadedIndexing`。两个常量 `DEFAULT_MAX_LINKS_PER_NODE = 16` 与 `DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT = 200` 是用户不填时的回落值；`multiThreadedIndexing` 默认 true。getter `maxLinksPerNode()`/`neighborsToExploreAtInsert()` 用 `orElse` 取默认值，`multiThreadedIndexing()` 用 `orElse(true)`。`overrideFrom` 负责用另一份参数覆盖当前值——只在对应 Optional 有值时才替换。这里的"多线程索引"参数在 C++ 侧的 `HnswIndexConfig` 里没有对应字段：它走的是属性配置那条线，不进这五个字段。

### 从 Java 到 C++ 的传递链

Java 侧 `AttributeFields` 把 HNSW 参数写进派生配置：`ib.hnsw.maxlinkspernode(params.maxLinksPerNode())` 与 `ib.hnsw.neighborstoexploreatinsert(params.neighborsToExploreAtInsert())`，还有 `ib.hnsw.multithreadedindexing(...)`。C++ 侧 `configconverter.cpp` 从属性配置里读出这些字段，构造 `search::attribute::HnswIndexParams(cfg.index.hnsw.maxlinkspernode, cfg.index.hnsw.neighborstoexploreatinsert, dm, cfg.index.hnsw.multithreadedindexing)`——这个类除两个整数外还带 `DistanceMetric` 与多线程标志，共四项。工厂再从它取两个整数，补上两个硬编码值，凑成核内的五项配置。链条是：schema → Java HnswIndexParams → 派生配置 → 属性配置 → C++ HnswIndexParams → HnswIndexConfig → HnswIndex，一条直线，没有旁路。

### 核内核参数类与核内图配置类的区别

要区分两个同名类：`search::attribute::HnswIndexParams` 有四字段（两个整数、距离度量、多线程标志），是"属性层参数"；`search::tensor::HnswIndexConfig` 有五字段，是"图核配置"。前者从配置文件来，后者由工厂装配。工厂是两者之间的转换点：它丢掉了距离度量（拿去另造距离函数工厂了）与多线程标志（不进图核），把 m 拆成两个上界，补上两个硬编码值。理解这个转换，就不会把 schema 里写的参数误当成核里字段的数量与名字。两个类名字相似却分属不同命名空间，读代码时要先看头文件路径再谈字段，否则很容易把四字段与五字段混为一谈。

<figure class="wiki-viz" data-viz="vespa-hnsw-cfg-param-pipeline" data-kind="graph-relate" data-title="Java 图参数到核内配置再到建图流程的传递关系"></figure>

## 怎么实现的

### 工厂是唯一的装配点

`DefaultNearestNeighborIndexFactory::make` 是全仓唯一造 `HnswIndexConfig` 的生产位置（测试代码除外）。它接收四个外部输入：向量访问器、向量维度、是否多向量索引、单元格类型，加上属性层的 `HnswIndexParams` 与可选的量化参数。装配配置只用 `params` 一项——`HnswIndexConfig cfg(m * 2, m, params.neighbors_to_explore_at_insert(), 10000, true)`——其余输入拿去造距离函数工厂与层数生成器。这个分工说明：图配置只关心"建图的形状与门槛"，距离算法与层数分布是另外两条装配线。

### m 的两倍数是怎么来的

`uint32_t m = params.max_links_per_node()` 里的 m 在核里被用成两个值：`m * 2` 给第 0 层、`m` 给其他层。这与 `max_links_for_level` 的三元表达式配套——上层稀疏、底层密。用户写 `max-links-per-node: 16`，默认 m=16，核里第 0 层最多 32 条边、其他层最多 16 条。倍数 2 是工厂里的字面量，不是配置项。要改这个比例就得改 C++ 代码，schema 里没有对应旋钮。

### 探索数在建图每层复用

`internal_prepare_add_node` 的循环从入口层一路下降到新节点的层，每层调一次 `search_layer`，每次都传同一个 `_cfg.neighbors_to_explore_at_construction()`。也就是说探索数是"每层候选宽度"而不是"整个插入的总预算"。搜完之后 `select_neighbors(best_neighbors.peek(), _cfg.max_links_on_inserts())` 用另一个字段把候选剪到连边上界——注意这里无论当前层是不是 0，剪枝都传 `max_links_on_inserts`，而不是 `max_links_at_level_0`。第 0 层的大上界只在 `shrink_if_needed` 里通过 `max_links_for_level(level)` 生效：当某个节点已有边超过该层上界时才用对应值剪。`max_links_on_inserts` 控制新连出去的边数，`max_links_at_level_0` 控制后续收缩时的目标度数，两者作用时机不同。

### 两阶段门槛处理冷启动

图还很小时直接写线程内连边，是为了避免早期节点互不连通——注释把这层意图写得很清楚。`prepare_add_document` 返回 `PreparedFirstAddDoc` 后，`complete_add_document` 认出它（dynamic_cast 失败或 docid 不符）就 `add_document(docid)` 走单阶段。这里有个细节：只有活跃节点数超过 `1.25 * min_size_before_two_phase` 之后，收到无效 prepare_result 才会打 warning——冷启动阶段不打，属于预期行为。10000 这个门槛意味着前一万次插入都走单阶段，之后才切两阶段。

### 启发式选边的两条路径

`select_neighbors` 是分发点：布尔为真走 `select_neighbors_heuristic`，为假走 `select_neighbors_simple`。后者把候选按距离排序、取前 max_links 个，剩下进 unused；前者把候选压进最近堆，逐个检查 `have_closer_distance(candidate, result.used)`——若已选邻居里有更近的，就丢弃当前候选，否则收下；收满 max_links 后剩余全进 unused。启发式的目标是让选出的邻居在空间上分散而非挤成一团，代价是每次选择都要算距离比较。工厂写死 true，所以默认路径一定是启发式；想关掉只能改 C++。

### 没有 setter 意味着查询期改不了

`HnswIndexConfig` 没有 setter，也没有从运行状态重新构造的入口；`HnswIndex` 把 `_cfg` 作为 const 语义的值成员持有，构造后只读。工厂造 cfg 的时机是索引创建时，之后所有建图方法都从 `_cfg` 读值。查询路径（`find_top_k` 等）根本不接触 `_cfg`——它们用各自的探索参数。因此不存在"在查询请求里带一个参数改变图结构"的途径：图参数在建图期一次性定死，改 schema 后要重新建图才生效。

### 状态接口只暴露三项

`HnswIndexExplorer` 的 `get_state` 把 `max_links_at_level_0`、`max_links_on_inserts`、`neighbors_to_explore_at_construction` 写进状态对象，另加入口节点与上次 flush 时长。两阶段门槛与启发式开关没有出现在状态里。这不是遗漏，而是把这两项当作内部实现细节——运维想知道图长什么样，看三个连边/探索参数就够了；门槛与开关是建图算法的选择，不对外承诺稳定。读状态接口时不要以为"没暴露的字段就不存在"，它们仍在 `_cfg` 里生效。

### 显式实例化覆盖两型

`hnsw_index.cpp` 末尾有 `HnswIndex<SINGLE>` 与 `HnswIndex<MULTI>` 两个显式实例化，同一份 `_cfg` 装配代码对两型都成立。`HnswIndexConfig` 本身不是模板，两型共享同一个类定义——图配置不区分单向量还是多向量，选型只影响节点类与映射类。换句话说，schema 里同一段 `hnsw` 块，无论字段是稠密单向量还是多子空间张量，落到核里都是同一份五字段配置。

<figure class="wiki-viz" data-viz="vespa-hnsw-cfg-two-phase-fork" data-kind="flow-chart" data-title="两阶段门槛未到与已到时的建图路径分叉"></figure>

## 一次操作里数据怎么变

拿一次喂数据走全程，看五个字段分别在哪些点被读到。为便于对照，假定用户写了 `max-links-per-node: 16` 且 `neighbors-to-explore-at-insert` 留默认值，于是工厂装配出的五元组是 `(32, 16, 200, 10000, true)`——字段名虽长，读起来就是"第 0 层 32、其他层 16、每层探 200、一万条前单阶段、启发式开"。下面每一步都标出具体读到哪个字段，读者可以据此把配置值与建图动作一一对应。

1. **装配**：索引构造时工厂取 m=16，造出 `(32, 16, 200, 10000, true)` 五元组，交给 `HnswIndex`。此刻五个值固定，之后不再变。距离度量与多线程标志留在属性层，没有进来。
2. **判门槛**：`prepare_add_document` 读 `active_nodes`（假设 5000），小于 10000，返回 `PreparedFirstAddDoc`；`complete_add_document` 走 `add_document` 单阶段，写线程内连边。这里只用到第 4 个字段。
3. **探索候选**：过了门槛后的一次插入，`internal_prepare_add_node` 每层以 200 为宽度调 `search_layer`，收集候选。这里用到第 3 个字段。
4. **剪枝选边**：`select_neighbors` 因第 5 个字段为真走启发式，把候选剪到 16 条（非第 0 层）；若某节点旧边超过上界，`shrink_if_needed` 用 `max_links_for_level(level)` 得到 32（第 0 层）或 16（其他层）再剪一次。这里用到第 1、2、5 个字段。
5. **收尾**：`active_nodes` 涨到 10000 以后，新插入都走 prepare/complete 两阶段，门槛字段不再改变路径。查询路径从头到尾没读 `_cfg`。

五个字段各管一段：门槛决定走哪条写入路径，探索数决定候选宽度，两个上界决定连边密度，布尔决定选边算法。它们互不影响，也不在运行时互相改写。把这个视角换成删除也成立：`remove_node` 读的完全是图结构与映射，根本不碰 `_cfg`——配置只管建图，不管删除与查询。若有人问"为什么调参数后老数据没变化"，答案就在这里：老图已经按旧配置建好，新配置只影响此后新建的索引，不会回溯重连已有节点。

### 一次完整插入里字段的读写时序

把上面五步再压成一条时间线：构造期写一次 `_cfg` → 每次插入先读 `min_size_before_two_phase` 判路径 → 若走两阶段则每层读 `neighbors_to_explore_at_construction` 搜候选 → 读 `max_links_on_inserts` 与 `heuristic_select_neighbors` 剪枝 → 若已有边超限则按层读 `max_links_for_level`（第 0 层取 `max_links_at_level_0`、其余取 `max_links_on_inserts`）再剪一次。五个字段的读取点完全落在建图路径上，没有一处出现在搜索路径。这条时序也解释了为什么 `HnswIndexExplorer` 只暴露三项——运维看的是建图结果，而不是整份配置。

## 关键取舍

**五个字段换一张固定的建图契约。** 字段少且不可变，建图代码不用处理"配置中途被改"的并发问题；代价是想调某个内部行为（比如两阶段门槛或启发式开关）必须改 C++ 代码并重新编译，schema 层没有旋钮。

**一个 m 拆成两个上界。** 用户只写一个 `max-links-per-node`，工厂按 2:1 拆成第 0 层与其他层的上界，省去用户理解层次的负担；代价是比例写死，无法按场景调。

**硬编码门槛换冷启动连通性。** 10000 之前一律单阶段写线程连边，保证早期图连通；代价是前一万次插入不能享受两阶段并发，且这个数字不随数据规模调整。

**启发式默认开。** 选边优先空间分散而非纯距离最近，召回质量更好；代价是每次剪枝都要做距离遮挡比较，建图 CPU 开销更高。想退回简单排序只能在编译期改工厂。

## 边界与常见误解

- **以为五个字段都来自 schema，其实只有三项有用户来源**：两个连边上界与探索数来自 Java 参数，两阶段门槛 10000 与启发式 true 是工厂写死的字面量。
- **以为 `max-links-per-node: 16` 在核里就是 16，其实第 0 层是 32**：工厂把 m 乘 2 给第 0 层，只有更高层才是 m。
- **以为探索数控制查询宽度，其实它只用于建图**：字段名是 `neighbors_to_explore_at_construction`，查询期的探索宽度在别处。
- **以为 `max_links_on_inserts` 与 `max_links_at_level_0` 在每层都同时用，其实时机不同**：新连边剪枝用前者，已有边超限时 `shrink_if_needed` 才按层取对应上界。
- **以为 `multiThreadedIndexing` 进了 `HnswIndexConfig`，其实没有**：它是属性层参数的第四项，不在这五个字段里，图配置不携带它。
- **以为状态接口能看到全部配置，其实只暴露三项**：两阶段门槛与启发式开关不在 `HnswIndexExplorer` 的状态对象里。
- **以为改了 schema 参数查询时就生效，其实要重建图**：配置只在索引构造时装配一次，查询路径不读 `_cfg`。
- **以为状态接口里的三个数字就是完整配置，其实它只是子集**：`HnswIndexExplorer` 不暴露门槛与开关，但那两项仍在建图时生效。
- **以为 `HnswIndexConfig` 有默认值可以只填一部分，其实构造函数要求五项全给**：没有任何 getter 之外的入口，连测试代码想造一个配置也要把五个值写全。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/tensor/hnsw_index_config.h` | `HnswIndexConfig` | 五字段定义、构造函数与五个 getter |
| `searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp` | `DefaultNearestNeighborIndexFactory` | 唯一的装配点，m 拆两半、补两个硬编码值 |
| `searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h` | `HnswIndexParams` | 属性层四字段参数（含距离度量与多线程标志） |
| `config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java` | `DEFAULT_MAX_LINKS_PER_NODE`、`DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT` | Java 侧默认值 16 与 200 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `maxlinkspernode`、`neighborstoexploreatinsert` | Java 参数写入派生配置 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index.cpp` | `max_links_for_level`、`select_neighbors`、`prepare_add_document` | 五字段在建图各步骤的读点 |

## 参考

- [Vespa 源码：hnsw_index_config.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/hnsw_index_config.h)：核内五字段配置的原始定义。
- [Vespa 源码：default_nearest_neighbor_index_factory.cpp](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/tensor/default_nearest_neighbor_index_factory.cpp)：工厂装配配置的唯一位置。
- [Vespa 文档：近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)：schema 里 hnsw 块的参数写法与默认值说明。
- [HNSW 原始论文（arXiv:1603.09320）](https://arxiv.org/abs/1603.09320)：连边上界与探索宽度在分层图算法中的角色。

## 与主核 / AI 的关系

主核里的配置对象往往直接对应一段用户声明，Vespa 的 `HnswIndexConfig` 却在工厂里做了一次"重新解释"：用户的一个 m 被拆成两个层次化上界，另外两个字段干脆是硬编码。这一页给出三条对 AI 应用可迁移的判断：其一，schema 参数与核内配置不必一一对应，读源码时要跟着工厂走一遍才知道真实生效值；其二，没有 setter 的小配置对象把"建图期固定"变成类型级保证，比靠约定"不要中途改"更可靠；其三，给 agent 生成索引配置时，要提醒它改 `max-links-per-node` 只影响连边密度，不会改变两阶段门槛或选边算法——那两项在编译期就定死了，改了必须重新编译并重建索引。
