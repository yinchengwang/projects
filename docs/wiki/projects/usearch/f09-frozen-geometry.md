---
project: usearch
feature: frozen-geometry
title: 冻结的几何：维度与连通度写进一行
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/types.hpp
    symbols: [geometry_t, dimensions, connectivity, connectivity_t, vector_norms]
  - path: include/usearch/utilities/types.hpp
    symbols: [status_code_t, config_mismatch_k, connectivity_t]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [geometry_, geometry, dimensions, connectivity, stored_row_values, padded_row_values, stores_norms, vet_growth_, memory_usage]
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [chunked_matrix, chunked_column, columns_]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [vector_norms, invoke_dense_norms_, norms]
---

# 冻结的几何：维度与连通度写进一行

## 先讲个场景

你在建一个向量索引，先告诉它「每个向量 768 维、每个节点留 16 个邻居槽」。这串数字看起来只是两个普通参数，但一旦第一批数据写进去，它们就不再是「参数」，而是整块内存的几何形状：向量行按 768 维切分，邻居行按 16 槽切分，范数列按每节点一个值排布，检查点里也按同样的宽度导出。此时若有人偷偷把维度改成 512，旧行会被当成 512 维去解析，剩下 256 个浮点会被误读成下一个节点的开头；若把连通度从 16 改成 32，邻居行宽一夜翻倍，旧的 16 槽行会被当成半行读取，游走顺着错位后的槽跑到根本不存在的节点。

usearch 因此把这两个数钉死在一个很小的结构 `geometry_t` 里：构造时传进来，之后只提供只读访问器，没有任何修改入口（setter）。所有写入路径在落笔之前按它校验，所有寻址路径按它计算，所有校验失败都以 `config_mismatch_k` 返回。这一页就把「两个数值如何变成行的形状」「为什么它们不能在运行时改」「报错为什么能指名是哪一维出问题」讲清楚。

<figure class="wiki-viz" data-viz="usearch-frozen-geometry-layout" data-kind="struct-layout" data-title="geometry_t 字段与共享它的三种列"></figure>

## 一句话职责

`geometry_t` 是稠密索引构造期冻结的几何契约：一个 `dimensions` 说清向量行的标量宽度，一个 `connectivity` 说清邻居行的槽数；它们被 `ram_index` 按值存进 `geometry_`，通过 `dimensions()` / `connectivity()` 只读暴露，在 `stored_row_values` / `padded_row_values` 与 `vet_growth_` 中分别决定行宽和合法性，因而所有插入、查询、增长、加载路径共享同一把尺子。

## 机制是什么

### 它解决什么

**给所有行一把统一的尺子。** 稠密索引里有三种按节点寻址的列：向量列每个节点一行定宽标量，邻居列每个节点一行固定槽数的 ID，范数列每个节点一个（或两个）标量。三列都由 `geometry_` 派生宽度：`stored_row_values` 用 `geometry.dimensions` 算出每行的存储值数，`padded_row_values` 再向上对齐到 kit 的 step；邻居列直接用 `geometry_.connectivity` 作为列宽。因为宽度只从这一处读，写入和读取用的是同一套换算，不会出现「写的时候 768 维、读的时候 512 维」的裂缝。

**把配置错误挡在计算之前。** 构造函数故意不分配内存、不校验几何，把校验集中到第一次增长或加载的 `vet_growth_`：它检查 `dimensions` 非零、能被标量类型的每值维度整除，`connectivity` 是 2 的幂，否则返回 `config_mismatch_k`。插入路径更早一步在 `insert` 入口处比较 `new_vectors.extent(1) != dimensions()`，查询路径在 `search` 类函数入口处比较 `query_vector.size() != geometry_.dimensions`。这些检查都在任何距离计算、任何内存写入之前发生——所以报错能明确「请求与冻结的配置矛盾」，而不是在算到一半时给出错误距离或内存越界。

**让连通度成为结构常量而非运行时变量。** `connectivity_t` 是一个枚举常量集合（如 `connectivity_32_k`），`vet_growth_` 要求它是 2 的幂。2 的幂不仅是合法性约束，还让邻居行的掩码、批量扩展、轮容量都能用位运算闭式计算——`round_capacity(connectivity)` 在连通度与四路批量宽度之间取大者，`non_zero_expansion_factor` 从连通度派生默认扩展宽度。若允许运行时任意改连通度，这些派生量就要每次重算并同步，锁与原子也挡不住正在游走的读线程看到半新半旧的宽度。

### 它不解决什么

它不提供「改几何」的操作：`ram_index` 的 `geometry()` 返回值拷贝，没有名为 `set_geometry` 的入口；共享后的索引只能通过新建索引并用 `reshard` / 拷贝把数据迁过去，而目标索引的几何必须与原索引相等（`reshard` 里 `into->geometry() != geometry_` 直接返回 `config_mismatch_k`）。它也不负责推断几何：构造时传进来的 `dimensions` / `connectivity` 就是事实来源，构造函数不会从第一批向量「猜」一个维度。它不保证几何合法——构造函数明确不校验，非法维度或零范数要到第一次增长才暴露。它也不约束度量选择：`kernel_` 是和几何并列的另一个构造参数，`stores_norms()` 由 kernel 与 kit 决定，几何只负责「行有多宽」，不负责「用什么距离公式」。

### 上下游是谁

- **定义处**：`include/usearch/dense/types.hpp` 的 `geometry_t` 只有两个字段加一个默认 `operator==`，是最小的冻结配置载体。
- **持有处**：`include/usearch/dense/ram_index.hpp` 的 `geometry_` 成员在构造时按值接收；`geometry()` / `dimensions()` / `connectivity()` 是只读出口。
- **派生处**：`stored_row_values` / `padded_row_values` 把维度换成存储值数，`memory_usage` 用 `padded_row_values(geometry_)` 与 `geometry_.connectivity` 估算字节。
- **校验处**：`vet_growth_` 在每次增长/加载前检查几何；`insert` 与 `search` 入口检查入参宽度。
- **消费处**：`chunked_matrix` / `chunked_column` 以冻结的列宽 cover 分块，范数由 `invoke_dense_norms_` / `norms` 按同一几何派生。

## 数据结构长什么样

`geometry_t` 的全部字段如下（定义在 `dense/types.hpp`）：

| 字段 | 类型 | 默认值 | 含义 |
|---|---|---|---|
| `dimensions` | `std::size_t` | 0 | 每个向量的逻辑标量维度 |
| `connectivity` | `connectivity_t` | `{}`（零值） | 每节点的邻居槽数，要求 2 的幂 |

它小到只有两个值，却派生出三种列宽：

- 向量矩阵列宽 = `stored_row_values(geometry)` = `ceil(dimensions / dimensions_per_value<scalar_t>())`，再按 `padded_row_values` 向上取到 kit 的 step 倍数；
- 邻居矩阵列宽 = `geometry.connectivity`，每个槽一个 `node_id_t`，空槽填 `0xFF`；
- 范数列：当 `stores_norms()` 为真时每节点一个 `vector_norms`，其 `sum` / `sumsq` 由 `invoke_dense_norms_` 计算。

```cpp
struct geometry_t {
    std::size_t dimensions = 0;
    connectivity_t connectivity {};
    bool operator==(geometry_t const&) const noexcept = default;
};
```

注意 `operator==` 是默认生成的：检查点加载、reshard、多分片一致性都靠「几何相等」判断两个索引能否互相倒数据，而不是靠指针相等或名字相等。两个索引即使都由同一份配置文件构造，只要字段有一个不同，比较结果就是不等，迁移路径会立刻拒绝。这也解释了为什么几何值要小到可以按值比较——若它含指针或容器，相等语义就要另行定义，一致性判断会复杂得多。

从内存布局看，一个节点在向量列里占 `padded_row_values` 个标量、在邻居列里占 `connectivity` 个 ID、在范数列里占一个 `vector_norms`。三列由同一 `location_t` 定位到各自块的同一偏移，因此「同一个节点的三种数据」在逻辑上对齐，在物理上分居三个块。冻结几何保证这三段的宽度从第一次 cover 到索引销毁都不变，读线程只要拿到节点 ID，就能用同一套换算同时算出三段地址。

### 为什么必须是「构造时冻结」

一层原因是物理布局。所有列按 `location_t` = 「块号 + 块内偏移」寻址，列宽在第一次 `cover` 时写入 `columns_`，之后每个新块按同一宽度分配。若运行中改宽度，旧块的每行仍是老宽度，新块是新宽度，同一条 `locate` 映射会解读出两种布局——这不是加锁能修的，因为宽度已经成为字节的语义。

另一层原因是并发。游走线程在每个节点上读向量行与邻居行，这些读取没有任何修改入口可以协调；把宽度做成不可变值，读线程才能无条件相信 `dimensions()` / `connectivity()` 返回的就是写入时用的那个值。配置不可变，是「读路径无锁」的前提之一。

<figure class="wiki-viz" data-viz="usearch-frozen-geometry-widths" data-kind="state-diff" data-title="连通度调大前后的行宽与内存变化"></figure>

### 维度与「每值维度」的区别

`dimensions` 是逻辑标量维度，不是存储值个数。对 f32 标量与对 i8 标量来说，768 维占用的存储值数完全不同；`nk::dimensions_per_value<scalar_t>()` 把「逻辑维度」换成「一个存储值装多少维」，`vet_growth_` 要求 `dimensions` 能被这个数整除，否则尾部维度会落在一个只装了一半的值里，kit 的整值加载会把相邻节点的数据卷进来。这就是为什么「维度不匹配」的检查既能指名是哪一维，又能在写入前完成。

## 怎么实现的

### 第一步：按值存进构造参数

`ram_index` 构造函数接收 `geometry_t geometry`，初始化列表里写 `geometry_(geometry)`。它是按值拷贝，调用方之后改自己那份 `geometry_t` 不会影响索引；索引自己也没有提供改写 `geometry_` 的入口。一个 `explicit` 构造函数加上没有默认构造的几何参数，让「先建索引再补几何」这种用法无法编译通过。

### 第二步：只读访问器暴露

`geometry()` 返回 `geometry_t` 值拷贝，`dimensions()` 返回 `geometry_.dimensions`，`connectivity()` 返回 `geometry_.connectivity`。它们都不是引用，调用方拿不到可写的句柄。`kernel()` 同理返回 `kernel_` 值——几何与度量在构造时一起定下。

### 第三步：插入入口的宽度校验

`insert(keys, new_vectors, ...)` 在检查键数量之后、预留遍历缓冲之前，执行 `if (new_vectors.extent(1) != dimensions()) return {{size()}, config_mismatch_k}`。这一步在 `claim` 之前：批次还没有认领任何行、没有触发增长、没有碰邻居表，任何状态都没被污染。返回里带 `size()` 让调用方知道当前可见边界没变。

### 第四步：查询入口的宽度校验

读路径同样在入口比较 `query_vector.size() != geometry_.dimensions`，不一致就返回 `config_mismatch_k`。因为校验在 `search` / `search_typed` 的入口，游走还没开始、metric 还没 `reset`、frontier 还空着，所以错误不会混进「搜索无结果」的语义里——调用方拿到的是明确的配置错误状态。

### 第五步：增长前的几何合法性校验

`vet_growth_()` 检查三件事：`kernel_supported<quads_kit_t>(kernel_)`、`geometry_.dimensions` 非零且能被 `nk::dimensions_per_value<scalar_t>()` 整除、`std::has_single_bit(std::to_underlying(geometry_.connectivity))`。任何一条不满足就返回错误状态，增长循环在 cover 之前退出。构造期不调用它，所以第一次 `reserve` 或 `insert` 才可能报错——这是刻意的延迟，把失败集中在唯一一处。

### 第六步：把维度换成存储宽度

`stored_row_values(geometry)` 用 `divide_round_up(dimensions, dimensions_per_value<scalar_t>())` 得到逻辑存储值数；`padded_row_values(geometry)` 再按 `quads_kit_t::step_dimensions / dimensions_per_value<scalar_t>()` 取最小公倍数式的整步。检查点与拷贝使用逻辑的 `stored_row_values`，实际分块使用对齐后的 `padded_row_values`——两者都从同一个 `dimensions` 派生，因此「逻辑看到多少维」与「物理占多少存储」之间只有一条换算路径。

### 第七步：邻居行宽与空槽终止

`neighbors_.cover(covered_rows, geometry_.connectivity, 0xFF)` 每次增长都按冻结的连通度分配邻居行，用 `0xFF` 填充空槽。对 32 位 ID 来说全 1 就是哨兵 `node_id_unknown_k`，短邻居行的尾部全是哨兵，游走遇到它就知道这一行没有更多邻居，不需要另存邻居计数。连通度因此不只是「最多几个邻居」，还是「行在哪结束」的编码。

### 第八步：派生量全部现算，不另存

`round_capacity(connectivity)`、`non_zero_expansion_factor(config)`、`default_expansion_factor(connectivity())` 都在用时从 `connectivity()` 现算，不缓存成第二份状态。`expansion_factor` 为 0 时表示「默认派生」，用户显式给值才覆盖。这样即便用户调搜索宽度，也只是改这一轮的候选数，不会改图的物理宽度——避免「配置漂移」。

### 第九步：跨索引一致性用相等判断

`reshard` 要求所有目标与源共享几何：`into->kernel_ != kernel_ || into->size() || into->geometry() != geometry_` 任一成立就返回 `config_mismatch_k`。加载路径也检查列的连通度不超过冻结值：`column_connectivity > geometry_.connectivity` 拒绝。这保证「迁移/加载不会把不同宽度的行混进同一个索引」。

### 第十步：内存账也按几何派生

`memory_usage()` 用 `padded_row_values(geometry_) * sizeof(scalar_t)` 算向量字节、用 `geometry_.connectivity * sizeof(node_id_t)` 算邻居字节，`stores_norms()` 决定是否把范数列算进去。于是「几何改了内存会怎样」不需要另写一套记账公式——宽度、槽数、范数与记账共享同一份 `geometry_`。

### 第十一步：为什么报错能指名是哪一维

因为校验分两层：入口上的 `extent(1) != dimensions()` 能直接说「给的向量是 X 维、索引要 Y 维」；增长前的 `vet_growth_` 能区分「维度为零」「维度不是每值维度的整数倍」「连通度不是 2 的幂」三种非法配置。错误不是距离数值异常，也不是段错误，而是有明确名字的 `config_mismatch_k`。这就是为什么「校验发生在写入前」直接决定了报错的可诊断性。

<figure class="wiki-viz" data-viz="usearch-frozen-geometry-check-flow" data-kind="flow-chart" data-title="维度不匹配在插入与增长两条路径上的拦截分叉"></figure>

## 一次操作里数据怎么变

以「构造一个 768 维、连通度 16 的索引，然后插入一批 512 维向量」为例：

| 步 | 状态 | 发生了什么 |
|---|---|---|
| 0 | `geometry_ = {768, 16}`，无块 | 构造完成，零分配、未校验 |
| 1 | 调用 `insert(keys, vectors512, ...)` | 先检查 `keys.size()` 与批大小相等，通过 |
| 2 | `new_vectors.extent(1)=512`，`dimensions()=768` | `512 != 768` 成立，返回 `{size(), config_mismatch_k}` |
| 3 | 索引状态 | `last_allocated_id_` 未动、块目录未变、无邻居被接线、metric 未评分 |

整条路径上没有任何内存写入——校验发生在 `reserve_traversal` 与 `claim` 之前。若换成插入一批 768 维向量，则入口通过、`claim` 认领行、`vet_growth_` 校验维度与连通度合法、`cover` 按 `padded_row_values({768,16})` 和 16 槽邻居宽分配新块，向量与邻居才真正落盘。

再看一次查询。若调用方拿 512 维的查询向量去搜这个 768 维索引，`search` 入口同样在 frontier 初始化之前返回 `config_mismatch_k`：metric 没有 `reset`，没有候选被评分，结果缓冲 untouched。也就是说「配置不匹配」与「搜索没有命中」是两条完全不同的返回路径，上层可以据此区分「代码传错参数」和「数据里确实没有近邻」，而不是从空结果里猜原因。

### 若几何本身写错

构造 `{dimensions=0, connectivity=16}` 时没有报错；第一次插入 0 维向量的入口检查可能通过（两边都是 0），但 `vet_growth_` 发现 `!geometry_.dimensions` 立即返回 `config_mismatch_k`，增长循环退出，没有块被 cover。错误被推迟到第一次增长，但仍在任何写入之前。

反过来，当插入成功、行被 cover 之后，`geometry_` 的这两个数就不再参与换算之外的任何动作：游走时 `vector_for(location)` 用列宽取行首指针，`norm_for(location)` 取范数，`neighbors_` 的第 `offset` 行按 16 槽解读。这三处读取没有任何互斥保护——它们之所以安全，恰恰因为几何不可变。整批事务发布后，读者看到的每一行都按同一几何排列——整节描述的终点就是：几何从未被改写，只是被反复用来解释字节。

### 若连通度写成 15

插入维度正确的向量时，入口检查通过；`vet_growth_` 发现 `!std::has_single_bit(15)` 返回 `config_mismatch_k`。连通度不是 2 的幂，掩码与批量派生都不成立，因此宁可拒绝也不让半合法的图被建出来。

## 关键取舍

**两个数值 vs 一整套配置对象。** `geometry_t` 只放维度与连通度，度量、缓存、同步契约都是并列参数。好处是几何足够小，可以按值传递、按值比较、在检查点里只存两个整数；代价是「几何」和「度量」的匹配（如 dot 核是否补偿）要靠 `kernel_` 与 `stores_norms()` 另算，不能从几何本身看出全貌。

**构造期零校验 vs 构造即拒绝。** 构造函数不调 `vet_growth_`，让建索引对象几乎零成本、失败集中到第一次增长；代价是写错几何的索引在构造后看似正常，直到第一次插入才报错。选择后者会让构造更「严格」，但把 kernel 与 kit 的兼容性也塞进构造，会让每个构造点都变重。

**不可变 vs 可重配。** 冻结几何让所有字节语义稳定、读路径无锁；代价是换维度只能建新索引再迁数据。对图索引来说，邻居 ID 的稳定性比配置灵活性更重要——可重配的邻居宽度会让正在游走的线程看到错位的行。

**逻辑维度 vs 对齐存储值。** 对外报 `dimensions()` 是逻辑标量维度，对内 cover 用 `padded_row_values` 对齐后的宽度；两者分工让量化收益（少存字节）与计算效率（整步加载）同时成立，代价是两处宽度需要靠同一个函数派生，不能各写各的。

## 边界与常见误解

**误解一：以为 `geometry_t` 只是一个普通配置，可以中途改。** 不是。`ram_index` 按值存 `geometry_`，只读访问器返回拷贝，没有修改入口；行宽一旦 cover 就写进物理布局，改宽度会让旧行错位。

**误解二：以为维度就是存储值个数。** 不是。`dimensions` 是逻辑标量维度，`nk::dimensions_per_value<scalar_t>()` 才把它换成每值的维度数；`stored_row_values` / `padded_row_values` 再做换算。直接把维度当字节宽会在量化标量上出错。

**误解三：以为构造时就会拒绝非法几何。** 不是。构造函数明确零分配、零校验；`vet_growth_` 在第一次增长/加载时才检查维度非零、可整除与连通度为 2 的幂，失败也是 `config_mismatch_k`。

**误解四：以为连通度只影响「最多连几条边」。** 不止。`connectivity` 还是邻居行的列宽、空槽终止符的位置、扩展宽度的派生源；它不是可随意调的运行时旋钮。

**误解五：以为查询维度不匹配会返回空结果。** 不会。`search` 类入口用 `config_mismatch_k` 显式拒绝，错误不会伪装成「没找到」。

**误解六：以为两个索引几何相同就能直接混用数据。** 还要看 `kernel_` 与 `stores_norms()` 是否一致；`reshard` 同时检查 kernel、大小与几何，加载路径还检查列宽不超过冻结值。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `include/usearch/dense/types.hpp` | `geometry_t` / `dimensions` / `connectivity` | 两个字段的冻结配置载体 |
| `include/usearch/dense/types.hpp` | `connectivity_t` / `vector_norms` | 连通度常量与范数结构 |
| `include/usearch/utilities/types.hpp` | `status_code_t` / `config_mismatch_k` | 配置不匹配的错误状态 |
| `include/usearch/dense/ram_index.hpp` | `geometry_` / `geometry` / `dimensions` / `connectivity` | 构造期按值存储与只读出口 |
| `include/usearch/dense/ram_index.hpp` | `stored_row_values` / `padded_row_values` / `memory_usage` | 维度到存储宽度的换算与记账 |
| `include/usearch/dense/ram_index.hpp` | `vet_growth_` | 增长前几何合法性集中校验 |
| `include/usearch/utilities/ram_buffers.hpp` | `chunked_matrix` / `chunked_column` / `columns_` | 冻结列宽的块存储 |
| `include/usearch/dense/ram_metric.hpp` | `invoke_dense_norms_` / `norms` | 按几何派生的范数计算 |

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`dense/types.hpp` 的 `geometry_t`，`dense/ram_index.hpp` 的 `vet_growth_` / `stored_row_values`。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：写度量与构建索引的官方示例，说明几何在构造时给定。
- [C++ 默认比较运算符参考](https://en.cppreference.com/w/cpp/language/default_comparisons)：`geometry_t` 的 `operator==` 如何按字段逐值比较。
- [NumKong 张量库](https://github.com/unum-cloud/numkong)：`dimensions_per_value` 与 `nk_reduce_moments` 的定义处。

## 与主核 / AI 的关系

主核的页布局、槽位宽度与记录格式同样是构造期冻结的契约。对照这一页，五条工程启示：

1. **把布局常量收进一个不可变值对象。** 维度与连通度只有放在一起、按值传递、只读暴露，才能保证写入与读取用同一把尺子。
2. **校验要在写入之前、错误要有名字。** 入口比较与增长前 `vet_growth_` 把配置错误挡在计算外，`config_mismatch_k` 让调用方能区分「参数错」与「没找到」。
3. **派生量不要另存。** 行宽、轮容量、内存账都从 `geometry_` 现算，避免第二份状态漂移。
4. **逻辑宽度与物理宽度分工。** 对外报逻辑维度、对内用对齐存储值，兼顾量化收益与加载效率。
5. **并发读的前提是不可变配置。** 只有当布局宽度不会被中途改写，读路径才可以无锁地相信每次访问到的都是同一份几何。
