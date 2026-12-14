---
project: vespa
feature: hnsw-index-params
title: HnswIndexParams：图参数声明与默认值继承
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java
    symbols: [HnswIndexParams, DEFAULT_MAX_LINKS_PER_NODE, DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT, Builder, setMaxLinksPerNode, setNeighborsToExploreAtInsert, setMultiThreadedIndexing, overrideFrom, maxLinksPerNode, neighborsToExploreAtInsert, multiThreadedIndexing]
  - path: config-model/src/main/java/com/yahoo/schema/document/Attribute.java
    symbols: [Attribute, hnswIndexParams, setHnswIndexParams, getExportAttributeTypeName]
  - path: config-model/src/main/java/com/yahoo/schema/Index.java
    symbols: [Index, hnswIndexParams, getHnswIndexParams, setHnswIndexParams]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ParsedIndex.java
    symbols: [ParsedIndex, getHnswIndexParams, setHnswIndexParams]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedFields.java
    symbols: [convertIndexSettings, getHnswIndexParams, setHnswIndexParams]
  - path: config-model/src/main/java/com/yahoo/schema/processing/TensorFieldProcessor.java
    symbols: [TensorFieldProcessor, processIndexSettingsForTensorField, validateHnswIndexParametersRequiresIndexing, overrideFrom]
  - path: config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java
    symbols: [AttributeFields, maxlinkspernode, neighborstoexploreatinsert, multithreadedindexing]
  - path: searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h
    symbols: [HnswIndexParams, max_links_per_node, neighbors_to_explore_at_insert, multi_threaded_indexing]
  - path: searchlib/src/vespa/searchlib/attribute/configconverter.cpp
    symbols: [set_hnsw_index_params, maxlinkspernode, neighborstoexploreatinsert, multithreadedindexing]
  - path: searchlib/src/vespa/searchlib/tensor/hnsw_index_config.h
    symbols: [HnswIndexConfig, max_links_at_level_0, max_links_on_inserts, neighbors_to_explore_at_construction]
---

# HnswIndexParams：图参数声明与默认值继承

## 先讲个场景

你在 `.sd` 里给一个张量字段写下 `index` 块，里面只写了 `hnsw: { max-links-per-node: 32 }`；另一个字段的 `hnsw` 块什么都没写，或者干脆没有 `hnsw` 块。部署后，第一个字段建出的近邻图每个节点最多 32 条边，第二个字段用的是 Vespa 的缺省值 16；插入时探索的邻居数分别走各自的设置或缺省 200。把「用户写了什么」翻译成「建图实际用什么」的那份声明对象，就是 Java 侧的 `HnswIndexParams`。它有三个可选字段：`maxLinksPerNode`、`neighborsToExploreAtInsert`、`multiThreadedIndexing`，没写的项在读取时回落到默认值 16 / 200 / true。

这里最容易踩坑的一点是「留空」与「显式设零」在 Java 声明层不是一回事：留空是 `Optional.empty()`，读取时走默认值；显式设值（哪怕是 0）是 `Optional.of(value)`，读取时返回用户给的值。这份 Java 声明还要经过派生翻译、cfg 导出、C++ 侧 `configconverter.cpp` 转换，最后变成 `HnswIndexConfig` 才被真正的 HNSW 索引消费。理解「声明在哪一层、默认在哪一层补、什么时候重发应用包才生效」，是这一页的主线。

<figure class="wiki-viz" data-viz="vespa-hip-struct-layout" data-kind="struct-layout" data-title="三项图参数声明位与默认值的布局"></figure>

## 一句话职责

`HnswIndexParams` 是「张量字段近邻图参数」的 Java 声明对象：用三个 `Optional` 字段承载 max-links-per-node、neighbors-to-explore-at-insert、multi-threaded-indexing 的可选设置，用常量 16 / 200 / true 作为读取时的缺省；经 `overrideFrom` 合并 index 块与字段级设置，`AttributeFields` 导出成 cfg，C++ 侧 `configconverter.cpp` 再转成核内的 `HnswIndexParams` 与 `HnswIndexConfig`。

## 机制是什么

### 它属于声明期，不属于建图内核

`config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java`（76 行）是纯 Java 值对象，位于 schema 的 `document` 包，紧挨着 `Attribute`。它只描述「用户想要什么参数」，不建图、不做搜索。真正的图由 C++ `HnswIndex` 建，参数是 `HnswIndexConfig` 里的 `_max_links_at_level_0`、`_max_links_on_inserts`、`_neighbors_to_explore_at_construction` 等。两个同名类分处两端：Java 侧带 `Optional` 与默认值，C++ 侧是已经确定的 `uint32_t` 与 `bool`。这条分层说明：参数值在 Java 侧可以是「未指定」，到了 C++ 侧必须是确定值——默认值的补齐发生在中间某一层，而不是内核。

### 三个 Optional 与三个默认值

Java 类有 `private final Optional<Integer> maxLinksPerNode`、`neighborsToExploreAtInsert` 与 `Optional<Boolean> multiThreadedIndexing`。两个常量是 `DEFAULT_MAX_LINKS_PER_NODE = 16` 与 `DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT = 200`。读取方法用 `orElse` 补默认：`maxLinksPerNode()` 返回 `maxLinksPerNode.orElse(DEFAULT_MAX_LINKS_PER_NODE)`，`neighborsToExploreAtInsert()` 返回 `neighborsToExploreAtInsert.orElse(DEFAULT_NEIGHBORS_TO_EXPLORE_AT_INSERT)`，`multiThreadedIndexing()` 返回 `multiThreadedIndexing.orElse(true)`。注意多线程的默认值是 true，源码没有为它定义常量，而是直接写在 `orElse(true)` 里。第三个参数与前两个并列，都是「可选声明、缺省补值」的同一种形态。

### 两个构造入口与一个 Builder

类有两个公开构造器：无参构造器把三个 Optional 全部设为 empty；另一个构造器接收三个 Optional 原样存入。此外有静态嵌套类 `Builder`，它用三个初始为 empty 的 Optional 字段和三个 setter 收集值，`build()` 调上面的 Optional 构造器。在仓内，Builder 主要服务于解析层——解析 `.sd` 时先累积用户写了哪些项，最后 build 成对象。两个构造器加一个 Builder，让「全默认」「部分指定」「从解析结果构造」三种场景都能表达。

### overrideFrom 是「谁覆盖谁」的核心

`overrideFrom(Optional<HnswIndexParams> other)` 是最值得单独理解的方法。它先判 `if (!other.isPresent()) return this;`——对方没值就原样返回自己；否则取 `rhs = other.get()`，返回一个新对象，三个字段分别是 `rhs.maxLinksPerNode.or(() -> maxLinksPerNode)`、`rhs.neighborsToExploreAtInsert.or(() -> neighborsToExploreAtInsert)`、`rhs.multiThreadedIndexing.or(() -> multiThreadedIndexing)`。语义是：**other 里写了的项覆盖自己，没写的项回落到自己**。这是「默认值继承」的实现——自己可以是全默认的新对象，other 是用户在 index 块里写的部分设置，合并后得到「用户设置优先、其余默认」的最终声明。

### 挂在 Index 与 Attribute 两处

`Index` 类有 `private Optional<HnswIndexParams> hnswIndexParams = Optional.empty()`，通过 `getHnswIndexParams()` / `setHnswIndexParams(params)` 读写；`Attribute` 类也有同名字段与 `hnswIndexParams()` / `setHnswIndexParams(params)`。`Index` 承载 `.sd` 中 `index` 块里的 hnsw 设置，`Attribute` 承载最终字段的属性配置。解析期 `ConvertParsedFields.convertIndexSettings` 把 `ParsedIndex.getHnswIndexParams()` 里的内容 `ifPresent` 地写进 `Index`；处理期 `TensorFieldProcessor` 再把 `Index` 的设置合并进 `Attribute`。两处同名对象构成「声明落点 → 属性落点」的传递链。

<figure class="wiki-viz" data-viz="vespa-hip-state-diff" data-kind="state-diff" data-title="设了参数与留空时生效值的对比"></figure>

### 默认值不在内核补

需要特别强调：C++ 侧 `searchcommon/attribute/hnsw_index_params.h` 里的 `HnswIndexParams` 构造器接收确定的 `uint32_t max_links_per_node_in`、`neighbors_to_explore_at_insert_in`、`DistanceMetric`、`bool multi_threaded_indexing_in`，没有 Optional，也没有 16 / 200 常量。这说明数值的缺省补齐在 Java 声明层就完成了（`orElse`），CFG 里存的一定是确定值。若某条路径跳过了 Java 层的补值，C++ 侧不会替它补——它会拿到调用方给的确定数字。这是「默认值来源于声明层」的直接证据。

### 它不是查询参数

`HnswIndexParams` 描述的是建图时的结构参数（每个节点多少条边、插入时探索多少邻居、是否多线程建图），不是查询时的探索深度。查询期的探索由 `targetHits`、`efSearch` 一类参数控制，属于清单里的另一项特性。把两者混在一起会得出错误结论——比如以为改 `max-links-per-node` 能立刻改变线上查询的召回。实际上改这份声明需要重新部署应用包、重建图索引才会生效，这就是第三张图要讲的关系。

## 数据结构长什么样

### Java 侧对象

把三个字段摊开看，结构如下：

| 字段 | 类型 | 缺省 | 读取方法 |
|---|---|---|---|
| `maxLinksPerNode` | `Optional<Integer>` | 16 | `maxLinksPerNode()` → `orElse(16)` |
| `neighborsToExploreAtInsert` | `Optional<Integer>` | 200 | `neighborsToExploreAtInsert()` → `orElse(200)` |
| `multiThreadedIndexing` | `Optional<Boolean>` | true | `multiThreadedIndexing()` → `orElse(true)` |

构造器与 Builder 都不做范围校验——`setMaxLinksPerNode(int value)` 只是 `Optional.of(value)`，负数或零会被原样接受，直到后续处理期或内核用到时才有意义。这是「声明对象只负责承载、不负责校验」的典型形态：校验职责在 `TensorFieldProcessor` 与派生阶段，而不是值对象自身。

### Builder 的三个 setter

`Builder.setMaxLinksPerNode(int)`、`setNeighborsToExploreAtInsert(int)`、`setMultiThreadedIndexing(boolean)` 各自把对应 Optional 设为 `Optional.of(value)`。`build()` 返回 `new HnswIndexParams(maxLinksPerNode, neighborsToExploreAtInsert, multiThreadedIndexing)`。由于 setter 只覆盖自己那一字段，用户只写 `max-links-per-node` 时，另两个仍是 empty，读取时走默认。这是「部分声明」得以表达的关键：Builder 不会替用户把没写的项填成默认值。

### overrideFrom 的合并规则

把合并规则写成表格更清楚。设 lhs 是自己、rhs 是 other：

| lhs | rhs | 合并结果 |
|---|---|---|
| empty | empty | empty → 读取走 lhs 默认 |
| empty | of(v) | of(v) → rhs 覆盖 |
| of(u) | empty | of(u) → lhs 保留 |
| of(u) | of(v) | of(v) → rhs 覆盖 |

`Optional.or(Supplier)` 的语义正是「有值取自己，无值才调用 supplier」——所以 rhs 优先，lhs 兜底。`HnswIndexParamsTestCase` 用多组断言验证了这条规则：全空时读到 16/200/true，只设一项时其余回落，设多项时各自生效，override 后 rhs 覆盖。这组测试是「默认值继承」承诺的可执行规格。

### CFG 与 C++ 侧结构

`AttributeFields.getConfig` 里有一段专门处理 hnsw：若 `attribute.hnswIndexParams().isPresent()`，就建 `AttributesConfig.Attribute.Index.Builder`，写 `ib.hnsw.enabled(true)`、`maxlinkspernode(params.maxLinksPerNode())`、`neighborstoexploreatinsert(params.neighborsToExploreAtInsert())`、`multithreadedindexing(params.multiThreadedIndexing())`，再 `aaB.index(ib)`。注意这里调用的是无 `s` 的读取方法，值已经是确定数字。C++ 侧 `configconverter.cpp` 读 `cfg.index.hnsw.*` 三个字段，在 `hnsw.enabled` 为真时构造 `search::attribute::HnswIndexParams(maxlinkspernode, neighborstoexploreatinsert, dm, multithreadedindexing)`。这条链把 Java 的 Optional 声明一路变成 C++ 的确定参数。

### HnswIndexConfig 的五个字段

C++ `hnsw_index_config.h` 的 `HnswIndexConfig` 有 `_max_links_at_level_0`、`_max_links_on_inserts`、`_neighbors_to_explore_at_construction`、`_min_size_before_two_phase`、`_heuristic_select_neighbors` 五个字段。前三个对应 Java 的 maxLinksPerNode 与 neighborsToExploreAtInsert（其中 maxLinksPerNode 会拆成第 0 层与普通插入两个上限），后两个是内核侧额外的建图策略。`HnswIndex::max_links_for_level` 在 level 0 返回 `max_links_at_level_0`，其余层返回 `max_links_on_inserts`。这说明一个 Java 参数在内核里会按需展开成更细的层次上限——声明层与内核层不是一一对应。

把这份映射关系再展开一层会更清楚：Java 侧只有一个 `maxLinksPerNode` 数字，到了 `HnswIndexConfig` 变成 `_max_links_at_level_0` 与 `_max_links_on_inserts` 两个值。社区标准 HNSW 里第 0 层的连边上限通常是普通层的两倍（因为第 0 层承担更多的局部连通职责），Vespa 把这两个上限都做成可独立设置的核内字段，但声明层只暴露一个旋钮。`neighborsToExploreAtInsert` 则对应 `_neighbors_to_explore_at_construction`——它控制插入一个新节点时探索多少候选再挑选邻居，直接影响建图质量与建图耗时。`_min_size_before_two_phase` 与 `_heuristic_select_neighbors` 没有对应的 Java 声明，由核内策略决定。这张映射表说明：从声明到内核不是简单的值拷贝，而是带了一些「一个声明展开成多个内部量」的翻译。

<figure class="wiki-viz" data-viz="vespa-hip-graph-relate" data-kind="graph-relate" data-title="Java声明到C++图配置的传递关系"></figure>

## 怎么实现的

### 第一步：解析 .sd 的 hnsw 块

解析期 `ParsedIndex` 持有 `Optional<HnswIndexParams> hnswParams`，通过 `getHnswIndexParams()` 暴露、`setHnswIndexParams(params)` 写入。javacc 文法解析 `index` 块里的 hnsw 子块时，用 Builder 收集用户写了的项——只写 `max-links-per-node` 时，只有 builder 的对应 Optional 被设，另两个保持 empty。`ConvertParsedFields.convertIndexSettings` 拿到 `ParsedIndex` 后，`parsed.getHnswIndexParams().ifPresent(hnswIndexParams -> index.setHnswIndexParams(hnswIndexParams))` 把这份「部分声明」原样挂到 `Index` 对象上。这里没有任何默认值补齐——补值留给读取时。

### 第二步：TensorFieldProcessor 做合并与校验

`TensorFieldProcessor.processIndexSettingsForTensorField` 在字段有 indexing 且是支持 HNSW 的张量类型时接手。它先检查 `validate && !field.doesAttributing()` 时抛「A tensor that has an index must also be an attribute」；然后取 `field.getIndex(field.getName())`，造一个全默认的 `new HnswIndexParams()`，若 index 不为空就 `params = params.overrideFrom(index.getHnswIndexParams())`，最后 `field.getAttribute().setHnswIndexParams(params)`。这正是 overrideFrom 的用武之地：lhs 是全默认对象，rhs 是用户在 index 块里写的部分设置；合并后用户写的项覆盖默认、没写的项保留默认。另有 `validateHnswIndexParametersRequiresIndexing` 检查「声明了 hnsw 参数却没有在 indexing 里写 index」时 fail，防止参数声明了却不生效。

### 第三步：Attribute 持有最终声明

`Attribute` 的 `hnswIndexParams` 字段经 `setHnswIndexParams(params)` 被设为第二步合并后的对象。此时它里面三个 Optional 仍是「用户写了就是 of、没写就是 empty」的形态——overrideFrom 并没有把 empty 填成默认值，只是让 empty 的项来自那个全默认的 lhs（而 lhs 的 empty 仍是 empty）。真正补值发生在第三步之后的读取：`AttributeFields.getConfig` 调 `params.maxLinksPerNode()` 等无 s 方法，这些方法内部 `orElse` 才把 16/200/true 填进去。这解释了为什么「留空」与「显式设零」不同：留空走 `orElse` 得 16，显式设 0 走 `Optional.of(0)` 得 0。

### 第四步：导出到 attributes.cfg

`AttributeFields.getConfig` 在 hnsw 参数存在时写四条 cfg：`enabled=true`、`maxlinkspernode`、`neighborstoexploreatinsert`、`multithreadedindexing`。cfg 是部署产物，落进应用包的配置里；内容由 Java 声明决定，在部署时生成。若用户后续只改 `.sd` 里的数字但不重新部署，cfg 不会变、节点仍用旧参数——这是「改参数要重发应用包」的技术根据：参数在部署期固化进 cfg，不在查询期读取。

### 第五步：C++ 侧转换

`configconverter.cpp` 读 cfg，在 `cfg.index.hnsw.enabled` 为真时构造 `search::attribute::HnswIndexParams(maxlinkspernode, neighborstoexploreatinsert, dm, multithreadedindexing)` 并 `set_hnsw_index_params(...)`。这个 C++ 类把值存进 `_max_links_per_node`、`_neighbors_to_explore_at_insert`、`_distance_metric`、`_multi_threaded_indexing`，提供同名 getter 与 `operator==`（四字段全等才相等）。注意 C++ 侧多了一个 `_distance_metric` 字段——它来自属性配置的另一个维度，与距离度量声明绑在一起，Java 侧这份参数对象本身不含度量。

### 第六步：工厂构造内核索引

`DefaultNearestNeighborIndexFactory::make` 接收 `const search::attribute::HnswIndexParams& params` 与量化参数，是「实例化生产 HNSW 索引」的工厂入口。它把 C++ HnswIndexParams 转成核内 `HnswIndexConfig`，后者驱动建图：`HnswIndex::max_links_for_level` 在第 0 层用 `max_links_at_level_0`，其余层用 `max_links_on_inserts`；插入时用 `neighbors_to_explore_at_construction` 探索候选。多线程开关决定是否并发建图。至此，用户在 `.sd` 里写的一个数字走完了从声明到内核的完整旅程。

### 第七步：默认值的继承全链

把默认值的来源串起来：Java `orElse(16/200/true)` 是唯一补默认的地方；`overrideFrom` 负责让「用户部分声明 + 全默认」合成最终声明；CFG 存确定数字；C++ 直接消费确定数字，不补默认。所以若某条路径绕过了 Java 层（例如测试里直接构造 C++ HnswIndexParams），就必须自己给全所有参数——C++ 构造器不会替你补 16/200。这是理解「不同字段可以用不同图参数」的基础：每个字段走自己的声明与合并，互不共享默认值决议结果。

回看七步，`HnswIndexParams` 的机制可以概括为：用三个 Optional 承载可选声明，用 `orElse` 在读取时补默认，用 `overrideFrom` 让用户的部分设置覆盖全默认，导出成 CFG 后再由 C++ 转成确定参数驱动建图。留空与显式设零的区别贯穿全链——这是这份声明对象最容易被忽略、也最容易出错的一点。

## 一次操作里数据怎么变

拿两个字段走一遍。字段 A 写 `index { hnsw: { max-links-per-node: 32 } }`；字段 B 的 index 块没有 hnsw 子块。

字段 A：解析期 `ParsedIndex` 的 Builder 只设 `maxLinksPerNode = Optional.of(32)`，另两个 empty；`ConvertParsedFields` 把这份对象挂到 `Index`。`TensorFieldProcessor` 造全默认 lhs，用 `overrideFrom(index.getHnswIndexParams())` 合并：结果 `maxLinksPerNode = of(32)`、`neighborsToExploreAtInsert = empty`、`multiThreadedIndexing = empty`，写进 `Attribute`。`AttributeFields.getConfig` 读取时 `maxLinksPerNode()` → 32，`neighborsToExploreAtInsert()` → `orElse(200)` = 200，`multiThreadedIndexing()` → `orElse(true)` = true。CFG 写 32/200/true。也就是说，字段 A 最终建出的图每个节点最多 32 条边、插入时探索 200 个邻居、多线程建图开着——前一个是用户显式写的，后两个是默认补的，CFG 里看不出这个区别，只有 Java 声明层知道。

字段 B：`ParsedIndex` 的 hnswParams 为 empty，`ConvertParsedFields` 的 `ifPresent` 不触发，`Index` 的 hnswIndexParams 保持 empty。`TensorFieldProcessor` 造全默认 lhs，`overrideFrom(empty)` 直接返回 lhs（三个 Optional 全 empty），写进 `Attribute`。`AttributeFields.getConfig` 读取时三个方法都走 `orElse`，得 16/200/true。CFG 写 16/200/true。两个字段的 CFG 因此不同——这正是「不同字段可以用不同图参数」的落点：即使两个字段用的是同一个张量类型、同一套距离度量，建出的图结构也可以不同，因为图参数是在字段级声明、字段级合并的。

再看显式设零的对照。字段 C 写 `hnsw: { max-links-per-node: 0 }`：Builder 设 `Optional.of(0)`，合并后仍是 `of(0)`，读取时 `orElse(16)` 因为 Optional 有值而不触发，返回 0。CFG 写 0/200/true。字段 C 与字段 B 的区别不在「有没有设」而在「设的是不是 empty」——留空得 16，显式设 0 得 0。虽然 0 条边在建图时可能有别的语义问题，但至少声明层如实反映了用户的意图，而不是偷偷回落到默认。这也意味着排查配置问题时不能只看 CFG 里的数字：同为 16，可能是「用户显式写了 16」，也可能是「用户没写、默认补的 16」——要回到 `.sd` 源文件才能区分。

把三个字段放在一起看，合并规则的实际效果就完整了：overrideFrom 决定「哪些项来自用户、哪些项兜底默认」，orElse 决定「兜底时填什么数字」，两者分工明确。字段 A 是部分声明的代表，字段 B 是全默认代表，字段 C 是显式设零代表——三者覆盖了「留空 vs 设值」的全部组合。

若用户然后在运行时想把字段 A 的 max-links-per-node 从 32 改成 64：只改查询请求是做不到的——参数不出现在查询路径上。必须改 `.sd`、重新部署，让 `AttributeFields.getConfig` 重新生成 CFG、节点重新加载配置、重建 HNSW 图，新的 64 才生效。这份声明经派生变成核内配置的完整路径，见第三张图。

## 关键取舍

**Optional 承载 vs 直接默认值。** 三个字段用 `Optional` 而非直接填默认值，让「用户没写」与「用户写了默认值」在声明层可区分。代价是每个读取点都要调 `orElse`，且默认值分散在三个 getter 里（多线程的 true 甚至没有常量）。好处是 `overrideFrom` 能用 `or` 表达「谁覆盖谁」，部分声明的合成变得极其简洁。

**声明层补值 vs 内核层补值。** 默认值在 Java `orElse` 补，CFG 与 C++ 侧都是确定值。这让内核逻辑简单（不必处理 unspecified），代价是绕过 Java 层直接构造 C++ 参数时必须自己给全值。这是「分层清晰但边界要守」的取舍。

**Index 与 Attribute 双落点。** 参数先在 `Index`（.sd 的 index 块）落地，再经处理器合并进 `Attribute`（字段属性配置）。这让「index 块设置」与「属性最终配置」各有归属，代价是多了一步 `overrideFrom` 合并与一处「必须写 index 才生效」的校验——声明了 hnsw 参数却忘了写 index 的字段会被 `TensorFieldProcessor` 拦下。

## 边界与常见误解

- **误解一：`HnswIndexParams` 是 C++ 建图内核。** 不是。它是 Java 声明对象，位于 config-model；真正的图由 C++ `HnswIndex` 与 `HnswIndexConfig` 建，两者同名但不同类。
- **误解二：留空与显式设零等价。** 不等价。留空是 `Optional.empty()`，读取走 `orElse` 得 16/200/true；显式设零是 `Optional.of(0)`，读取返回 0。
- **误解三：多线程建图的默认值是 false。** 不是。`multiThreadedIndexing()` 返回 `multiThreadedIndexing.orElse(true)`，缺省是 true；C++ 侧构造器默认的 `multi_threaded_indexing_in = false` 是另一个类、另一条路径，不要混用。
- **误解四：`overrideFrom` 让 lhs 覆盖 rhs。** 相反。它用 `rhs.xxx.or(() -> lhs.xxx)`，rhs（other）优先，lhs 兜底。
- **误解五：默认值在 C++ 侧补。** 不在。C++ `HnswIndexParams` 只有确定值构造器，没有 16/200 常量；补值只发生在 Java getter 的 `orElse`。
- **误解六：maxLinksPerNode 在内核里只对应一个字段。** 不对。`HnswIndexConfig` 把它展开成 `_max_links_at_level_0` 与 `_max_links_on_inserts` 两个上限，第 0 层与普通插入层数不同。
- **误解七：这份参数控制查询探索深度。** 不控制。它是建图参数；查询期的探索深度由 targetHits / efSearch 一类查询参数控制，属于另一项特性。
- **误解八：改了 .sd 里的参数，查询立刻生效。** 不会。参数在部署期导出成 cfg、固化为 C++ 确定值，必须重新部署并重建图索引才生效。
- **误解九：只写 hnsw 参数不写 index 也能生效。** 不能。`validateHnswIndexParametersRequiresIndexing` 会 fail，提示「A tensor that specifies hnsw index parameters must also specify 'index' in 'indexing'」。
- **误解十：Builder 会替没写的项填默认值。** 不会。Builder 的字段初始为 empty，setter 只覆盖自己那一项，没写的保持 empty 直到读取时 `orElse`。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java` | `HnswIndexParams`、`DEFAULT_MAX_LINKS_PER_NODE`、`Builder`、`overrideFrom`、`orElse` | 三个 Optional、默认值与合并规则 |
| `config-model/src/main/java/com/yahoo/schema/document/Attribute.java` | `Attribute`、`hnswIndexParams`、`setHnswIndexParams` | 属性侧持有最终声明 |
| `config-model/src/main/java/com/yahoo/schema/Index.java` | `Index`、`getHnswIndexParams`、`setHnswIndexParams` | index 块侧持有解析声明 |
| `config-model/src/main/java/com/yahoo/schema/parser/ParsedIndex.java` | `ParsedIndex`、`getHnswIndexParams` | 解析期的可选声明载体 |
| `config-model/src/main/java/com/yahoo/schema/parser/ConvertParsedFields.java` | `convertIndexSettings`、`setHnswIndexParams` | 把解析声明挂到 Index |
| `config-model/src/main/java/com/yahoo/schema/processing/TensorFieldProcessor.java` | `processIndexSettingsForTensorField`、`overrideFrom`、`validateHnswIndexParametersRequiresIndexing` | 合并与「必须有 index」校验 |
| `config-model/src/main/java/com/yahoo/schema/derived/AttributeFields.java` | `maxlinkspernode`、`neighborstoexploreatinsert`、`multithreadedindexing` | 导出 cfg |
| `searchlib/src/vespa/searchcommon/attribute/hnsw_index_params.h` | `HnswIndexParams`、`max_links_per_node`、`multi_threaded_indexing` | C++ 侧确定值参数 |
| `searchlib/src/vespa/searchlib/attribute/configconverter.cpp` | `set_hnsw_index_params`、`maxlinkspernode` | cfg 到 C++ 参数转换 |
| `searchlib/src/vespa/searchlib/tensor/hnsw_index_config.h` | `HnswIndexConfig`、`max_links_at_level_0`、`neighbors_to_explore_at_construction` | 核内建图配置 |

## 参考

- [Vespa 官方文档：HNSW 索引参数](https://docs.vespa.ai/en/reference/schema-reference.html#hnsw)
- [Vespa 源码仓库：HnswIndexParams.java](https://github.com/vespa-engine/vespa/blob/master/config-model/src/main/java/com/yahoo/schema/document/HnswIndexParams.java)
- [Vespa 官方文档：近似最近邻搜索](https://docs.vespa.ai/en/nearest-neighbor-search.html)

## 与主核 / AI 的关系

**与主核的关系**：`HnswIndexParams` 对应主核里索引构建选项的声明——`CREATE INDEX ... WITH (...)` 一类参数从 DDL 到 catalog 再到索引构建器。`Optional` + `orElse` 的做法相当于主核里「默认值在选项解析层补齐、执行层只接受确定值」的纪律。主核值得坚持的是把这些默认值与覆盖关系做成可查询元数据（`pg_settings.source` 式的「这个值从哪来」），Vespa 这里只能通过读 `overrideFrom` 源码推断「用户写了什么、默认补了什么」——部署产物 cfg 里只有确定值，来源信息已经丢失。

**与 AI 工程的关系**：给 agent 生成检索 schema 时，图参数是最容易被误配的一类：只写一个参数时其余回落默认、显式设零与留空不同、声明了参数却忘了写 index 会部署失败。`HnswIndexParams` 给出三条可迁移的纪律：其一，用 Optional 表达「用户是否声明」，让默认值决议集中在一处；其二，用 `or(supplier)` 表达覆盖关系，让部分设置与默认值合成简洁可测；其三，把「声明了参数但缺少前置条件」的检查前移到部署期。给 LLM 生成配置时，同样应该在落库前回答「这个字段最终用哪套图参数、哪些是用户写的、哪些是默认补的」，而不是等图建好后才发现参数没生效。
