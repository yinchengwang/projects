---
project: usearch
feature: tiled-scan-batch-pack
title: 16×16 tiled 扫描引擎与批量打包
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [tiles_ladder, no_tiles_kit_t, bf16_sapphireamx_tiles_kit_t, i8_sapphireamx_tiles_kit_t, f16_graniteamx_tiles_kit_t, bf16_sme_tiles_kit_t, pack_columns_k, stream_rows_k, tile_columns_k]
  - path: include/usearch/dense/ram_index.hpp
    symbols: [tiles_scorer, scan_scorer, scan_block, scan_queries_, scan_rows_, pack_queries_, block_rows_, block_columns_, scan_width, convert_to_distances]
  - path: include/usearch/dense/ram_indexes.hpp
    symbols: [scan_ranked_, scan_rows_, executor.cache_bytes_per_core, traversal_t::scan_k]
  - path: include/usearch/dense/types.hpp
    symbols: [search_config_t, default_expansion_factor]
  - path: src/dense_kits.hpp
    symbols: [tiles_kit_of, quads_kit_of]
---
# 16×16 tiled 扫描引擎与批量打包

## 先讲个场景

一个推荐批次进来三百条查询，要检查内存索引里公开发布的每一个向量。一条一条做精确扫描时，每次都用同一个存储行去配一条查询；做三百遍，存储行被抱着复用点积引擎的循环来回读。换成一批批处理，可以先取出若干查询，把它们打包成矩阵乘法的右操作数或者左操作数，再让一组存储行成片流过引擎，一次拿到这一小段行与整块查询的原始点积。

这样，存储行读进来后参与多个查询，查询也已以引擎偏好的布局放在缓存里。算出的点积并不直接当距离：还需要查询范数、候选范数与 `kernel`，最终由四路换算核归一到 `f32` 分数。这一页讲这种批量精确扫描的两次打磨：哪些状态在打包之前就固定、行怎样从内存流过、为什么缓存配额影响块宽而不只是一句「越大越好」。

<figure class="wiki-viz" data-viz="usearch-tiled-score-grid" data-kind="matrix-grid" data-title="16×16 分数块：打包查询作为列，流式存储行作为行"></figure>

## 一句话职责

`tiles_ladder` 按存储标量和 CPU 能力选出矩阵引擎 kit；`tiles_scorer` 把至多一 pack 的查询转换成该 kit 的原生布局，令 `dots_packed` 给流式行算点积，再用同一组 quads kit 的 `convert_to_distances` 形成按列对应的 `f32` 分数。`scan_scorer` 在没有矩阵 kit 时改用 `quads_scorer`，这两种路径只在块内评分实现上不同。

## 机制是什么

### 为什么矩阵引擎是另一条轴

图游走每次看的是由邻接表给出的随机候选，适合一行查询配四个随机行。精确扫描相反：已知许多查询、每一条都要检查几乎所有存储行，更适合按矩阵块组织。`quads_ladder` 选主循环累加路径，`tiles_ladder` 单独选矩阵能力。引擎不仅能算点积，还负责如何排布操作数；USearch 把这一层留给 NumKong，把打包入口和换算函数留在 `tiles_scorer`。

### 扫描模式和近似图检索不是同一个旋钮

只有 `traversal_t::scan_k` 才让搜索理解成逐行精确评分。批量 `search` 的其他遍历类型仍走图游走，`expansion_factor` 决定图上的搜索广度，而不是在一个矩阵里找邻居。进入精确扫描后也不再拿向量相似度得到的一小撮候选代替所有可见行。矩阵引擎只改变精确评分的组织和速度，不把精确搜索改成 ANN 参数搜索。

### 打包的是查询，流过的是行

打包由 `pack_queries_` 在分配共享暂存资源后完成。存储行则按分块以 `nk::matrix_view` 交给 `tiles_scorer::score`，调用 kits 的 `dots_packed`。输出只是原始点积；拼出最终按查询列排列的距离由后面的四路级换算做。索引行本身依然是行优先存储视图，并不在每次扫描时改写或重新堆放。

## 数据结构长什么样

`tiles_scorer` 在编译时持有使用的 `tiles_kit_type_` 和用于换算的 `quads_kit_type_`。运行态成员有 `kernel`、查询 `nk::matrix_view`、查询范数 `query_norms`、打包地址只读指针 `packed` 以及可写的点积矩阵 `dots`。打印式理解时，`packed` 是大小不定的字节区，实际布局和字节数由具体矩阵 kit 定义；`dots` 是每行一个完整 pack 的 `raw_dot_t`，由调用方上下文提供。行任务的原始视图可少于完整 pack，换算时只读有查询的列。

`dots_columns_k` 不代表每行平均有多少个点积，而是该 scorer 为满载 pack 预留的列数，tiles kit 的 `pack_columns_k` 可从 256 到 8 等，不同 kit 并不统一。`step_rows_k` 是每次引擎调用最多读多少行，取 `stream_rows_k`；`step_columns_k` 是块最细粒度所绕回的 tile 列数。这里的 tile 宽度也不等于上次图中的 16 格示意：AMX 与 SME 的若干 kit 为 16，POWER MMA 的列表为 8。示意矩阵选二进制整型与 16 列作例子，用于说明行列与四路换算关系，不暗示所有矩阵引擎都只算十六。

| 结构或函数 | 作用 | 不负责 |
|---|---|---|
| `tiles_scorer::pack` | 一次打包至多一个 pack 的查询视图 | 读写索引存储行 |
| `dots_packed` | 对行任务和打包查询产生原始点积 | 查询排名、过滤或范数换算 |
| `step_distances` | 每任务 `[rows, queries]` 的 `f32` 度量分数 | 保存为索引距离字段 |
| `scan_block` | 按行任务循环调用 `score`，以各列阈值过滤 | 决定使用哪一种 kit |
| `traversal_context_t` | 暂存查询、packs、raw dots、分数及阈值等 | 跨线程共享一把可变评分状态 |

矩阵任务的总点数看得到：`rows × columns`，但实际写出的缓冲行距是 `dots_columns_k`。一个查询块如果填满原生 pack 的列，点积矩阵的完整列都有实际含义；若只打包少量查询，只有单元格对应查询的列参与正式换算，余下预留列不被当作额外查询。`query_norms` 同样只按本组本块的列数取用，不用为每个点积格重复准备范数。共享的 `context.step_distances` 只装当前任务，下一组可以覆盖；不能拿它的旧指针来求和、写排名或当成已发布结果。`scan_rows_` 给结果留的 `step_dots` 在重新用任务评分前由引擎填满原始点积，四列换算只读取本行的有效列，转换出的分数另行写到距离区。因为点积和距离是两块存储，低精度积分的中间数值不因吸收进浮点距离而提前定型；查询与行两边的范数列与这块点积矩阵分开保存。

<figure class="wiki-viz" data-viz="usearch-tiled-batch-branch" data-kind="flow-chart" data-title="批量过窄时，矩阵路径与四路路径的分叉"></figure>

## 怎么实现的

### 梯子在同一张能力掩码上挑矩阵 kit

`tiles_ladder<scalar_,caps_>` 主模板给没有特化的标量用 `no_tiles_kit_t` 和 `false` 的 `has_tiles_k`。需要 `caps_ & nk_cap_cpus_k != 0` 的特化才调用 `highest_kit`。例如 bf16 挑 SME、Sapphire AMX 到 POWER MMA 中当前可用的最高项，f16 走 SME 或 Granite AMX，i8/u8 有 SME 与 Sapphire AMX，POWER 类型另有自己的 MMA 项；同表中放不支持项的无编译占位，让一组声明和掩码保持整齐。`src/dense_kits.hpp` 的 `tiles_kit_of` 把具体存储 dtype 与所选 CPU 的 `numkong_capabilities_of(cpu_class_)` 输入该梯子，与 `quads_kit_of` 并排交给 index 模板。

`tiles_ladder` 与 `quads_ladder` 的能力并非等价。平台可以给该标量一个不错的四路核而没有矩阵核，例如 ladder 没有可选矩阵项；也可能有矩阵核但本组查询不够宽。`scan_scorer<no_tiles_kit_t,quads_kit_type_>` 和一般 `scan_scorer` 的两个声明因此把类型决定留给编译器，不做运行时查表。发现 `has_tiles_k` 为假也不报「不支持搜索」，只是选四路评分。

### 一条并行组先固定查询宽度

`ram_indexes::search` 在 `scan_k` 下转入 `scan_ranked_`，委托 `scan_rows_`，算 `width = index_t::scan_width(queries_count, executor.size())`。`scan_width` 把查询数除以实际线程池大小向上取整，再向 `scan_scorer_t::step_columns_k` 向上取整，且不超过查询总数；最后一个组可能不满。若查询总数小于 tile 宽度，无法凑满宽组，四路回退把这块分成可用的首尾评分逻辑即可。若查询足够多，但线程切分留下更窄的尾组，尾组同样可回退，所以「批量够大」不等于每个内部组都会打包。

`scan_rows_` 以组宽切出 `group_queries`，用线程池分给对应 traversal。结果先通过 sink 做分组，`slot.index->scan_` 每个分片进行扫描，再关闭该分片并继续下一片。这说明打包不是让同一变量的原始指针跨线程共享：每个组拥有上下文自身的 packs 区，线程独持评分暂存，组的行只在它自己的可见水位以下。`scan_staged_bytes` 包含导入的行和 packs，外层为 sink 留出暂存；热循环无需再为这些内容分配可变增长的内存。

### 暂存区把行数据、pack 和结果分开

`scan_` 确认 `group.columns` 等于索引维度，先 `reserve_queries(scan_staged_bytes(group.rows))`，再让 `packs = staged_queries.data() + staged_rows_bytes(...)`，即 packs 紧跟在为此组转换后的查询行之后。`scan_queries_` 另以 `reserve_scan(columns, step_rows_k, dots_columns_k)` 准备 raw dots 和分数，在开始时计算每个查询的范数，把每列阈值置为 `f32` 最大值。`pack_queries_` 用块宽算出 pack 步长，调用 scorer 的静态 `packs_bytes` 和 `pack` 写每一份。这里的 packing 只发生在调用开始的准备阶段。

`tiles_scorer::packs_bytes` 向 kit 查询 `pack_size(dots_columns_k, dimensions, &pack_bytes)`，按结果大小向 kit 对齐、再乘份数。因此 pack 不是简单行列转置后的 `D×B×sizeof` 数组，而是原生矩阵布局，可能带 padding。`pack` 把查询原始起始地址、列数、维数、列间距与目的地址交给 kit，返回必须成功；这是内部调用断言，不是向用户报告资源不足的接口。输入的查询为逻辑宽度，不能拿别的维数凑满。每次打包也可以只有剩余查询，因此容器的预留在 pack 宽度而不是实际小尾组。

### 每次引擎调用只接受有限行列

`scan_queries_` 最后交给 `scan_rows_`。后者先确定 `block_columns_`、`blocks`、`pack_stride` 和 `block_rows_`。若提供缓存配额，当前行块内会遍历所有查询块；每个块构造一个 `tiles_scorer`，带它自己的查询视图、范数、到 `packs + block * pack_stride` 的指针和共享点积区。`scan_block` 决定每个引擎任务读多少行，不超过 `step_rows_k`；计算与后续阈值保持同在一个任务内，避免把距离分段带到下一块造成中间读写困难。

`tiles_scorer::score` 在激发 `dots_packed` 前传的是 `rows` 和 `columns`，而传给 stride 的点积缓冲按预留的 pack 列数跨行。不满一次 pack 的组也执行引擎，随后分四列读取时只需在 `first < columns` 范围内取。`rows` 极短的任务若任何一组查询非空，仍会触发一次完整的矩阵调用；批量自值下，这类小任务未必低成本，和下面讨论的摊薄问题相呼应。

### 行先过矩阵，再做四路的度量换算

引擎写完的每个任务行点积由 `tiles_scorer` 逐行扫描。`row_norms` 若非空，取该行的 `sumsq`；空时按零值参与，这在不需要范数的内积等路径可行。对每四点一组的查询列，先把对应的查询 `sumsq` 放入 `quad<dot_result_t>`，重复最后一个有效位置填满剩余通道。把这一行和这些列的点积视图转换为 quads kit 的 `finalized_vec_t`，交给 `convert_to_distances`，保留原始点积作为矩阵产物，转换得到四元 `f32` 分数。只 `memcpy` 有效 `lanes` 个距离到 `step_distances[row, first]` 对应的列。

这里把位型或浮点数的点积按 kit 期望的容器视作四个原始结果，然后换算器依据同一个 kernel 选择角距、欧氏、位型对应路径或内积距离。因此一块矩阵分数与四路扫描在度量表示和范数取用上一致。源码承诺「像 walk 一样评分」是在这个共同收尾的意义上；不同内核归约顺序等细节仍需用浮点容差验证，不能只从代码推导所有输入的逐位相等。

查询矩阵的列间距由视图保留，打包不会删改维度。组较大的最后一 pack 可以小于 `pack_columns_k`，但每个任务的行缓冲宽度要能装下最满的一 pack；读取 `step_distances` 的循环受实际 `columns` 限制。因此不能把 `dots_columns_k` 当作“本组只算这么少查询”，它管理的是可复用缓冲，而非召回预算。

<figure class="wiki-viz" data-viz="usearch-tiled-batch-amortization" data-kind="curve-plot" data-title="批量大小与每查询平均成本的示意曲线"></figure>

### 缓存配额把 pack 和行流绑在同一个内存流量中

`search` 入口遇到 `cache_bytes == 0` 时从 `executor.cache_bytes_per_core()` 取默认值。其他分层调用可能传入零给内部函数，此时 `block_rows_` 返回零，代表该 chunk 整段流过一次，而 `tiles_scorer::block_columns` 仍只给一块至多 `pack_columns_k` 的查询。非零时 `block_columns` 等于 `min(pack_columns_k, columns)`：矩阵 pack 自己选大小，不是每多麦克罗秒换个 pack，更不是以 CPU 缓存容量平均切成千个小 pack。

`block_rows_` 计算存储行一块可用多少，舍去与 pack 同行共享的预算后至少能取一个任务。按 `padded_row_bytes_` 用填充后的物理行步长，不是用逻辑向量长度。`block_columns` 及 `pack_queries_` 会把这个配额用于块和 pack 准备；在行循环里，同一个 `cache_bytes` 还接到 `step_rows_k`、行任务和暂存尺寸。所有内存是每线程上下文的工作集，不是把多个并发组的 packs 相加后仍宣称能在同一核心的一级缓存放下。

### 行视图必须保留逻辑宽度与填充间距

`scan_rows_` 取当前 chunk 的行块，先取物理 `vectors_[location]` 的 padding 列数，将它组成 `padded`，另以逻辑 `columns = dimensions()` 和同样的两层 byte stride 建 shape_storage。`stored` 指向该物理数据，但只见真实维度。这样 kit 可沿对齐好的行距加载，而范数、点积矩阵的 `columns` 和筛选阈值都只对应真实明细。`block_rows_` 用 `padded_row_bytes_` 预算，也说明为什么缓存公式与逻辑尺寸不能混写。

chunk 边界限制了 `rows_count`，行块循环在外层，查询块循环在内层。若文件或内存片段的 chunk 边界剩的小块不足一步，该块作为独立 `scan_block` 输入；内部 `step_rows` 再截断到 `block_rows`。候选节点编号为起点行加任务内的行偏移，不包含额外依赖矩阵输出排序的重编号。换算每条分数只改变该节点在本查询列上的贡献，不写界外槽。

<figure class="wiki-viz" data-viz="usearch-tiled-pack-cache" data-kind="cache-hierarchy" data-title="打包块、流式行与缓存配额的容量关系"></figure>

## 一次操作里数据怎么变

下面是一个完整批次按块走的示意。原始查询从调用方输入；选 300 条查询、两线程与某 kit 的 tile 宽 16 作例子。这只是可算宽度的演示，不是某个平台的基准。

1. `scan_width(300,2)` 把每条线程的份额 150 向 16 取整为 160，最后组为 140。每线程各取一个 `group_queries`；接着 `reserve_queries` 与 `reserve_scan` 为它们的 packs、raw dots 和距离槽定容量。
2. `scan_queries_` 先计算查询范数，对 160 列各给单独阈值；`pack_queries_` 按选出的至多 `pack_columns_k` 的块宽打包。小的尾批可能只装剩余一部分列，原生 pack 内部还会有布局 padding。
3. `scan_rows_` 遍历可见行 chunk，其中每个内存行块和每个 pack 块相交；从存储取一个 `padded` 行视图，再由逻辑宽度形成 `stored`。字节间距不变，但输出分数不会把 padding 分量当查询。
4. `scan_block` 取不超过 `stream_rows_k` 的一个任务，调 `tiles_scorer::score`。矩阵引擎把流式行与预打包查询组合写成原始点积，每个任务取得行的点积矩阵仍保持在共用的 `dots` 缓冲。
5. 换算器逐行把点积分成四列或更少，将同列位置的查询平方和、对应行平方和送进 `convert_to_distances`。它写 `step_distances` 的对应列，不提前覆盖后面的查询列。
6. `scan_block` 看 `distances[column] < thresholds[column]`，满足就调用 `keep`，传入列的真列索引和该行节点。新的阈值供同列后续行比较，最小的分数留在排名里。若另有过滤判定，可以按节点筛选：只有被准入的行才进阈值处理，不能把过滤后的行硬硬塞进 pack 的输出格。
7. 换下一行任务、下一查询块和分片，直到该组看到所有快照内公开行。某条查询的新阈值只更新该列，其他查询自己的阈值不受它干扰；过滤节点必须先于阈值判定。合并结果是各查询的 key、score 与命中数，最后由 sink 关闭该组。扫描不通过删改向量或邻接完成工作，输入的 pack 也只读。打包后的查询数不变，变化的只是同一批存储行在连续任务中被重复读取、被矩阵核使用的方式。

<figure class="wiki-viz" data-viz="usearch-tiled-scan-state" data-kind="state-diff" data-title="从查询和行块到列阈值的小批次状态变化"></figure>

## 关键取舍

**按批量摊薄入口的工作。** 一次 pack 可被多行任务与多个查询块复用；同样一批查询越多，打包准备越容易被摊薄。但流式行要做真实算术、部次换算和阈值选择，每查询成本不会随批量无限掉到零；示意曲线只是形状。**读取内核对行流、写入 packs 与每个块输出时的变动，才是判断成本的实边界。**

**小批量回退是工程控制。** 几乎所有矩阵实现都有固定的启动与取行准备，一个致命短板的小批若仍用完整矩阵核，可能比少而直接的向量核增开销。代码的 kit 存在性、块列粒度与上限把这部分交给编译期类型和运行时分组；不是说所有 API 调用都必须达到 16。**一个线程拿到末组几十查时，不必为了凑宽凑上重复查询。**

**缓存配额是一项协调资源。** 为行流选出小块能让其和 pack 集中于缓存，块宽太大时更多行与这个工作集竞争。USearch 没在 `tiles_scorer` 写死 16 与 256 的乘积断言，而是让 kits 声明能力常数，外层用 cache 配额、行大小、当前位置算任务。没有传入配额时采用执行器报告的 `cache_bytes_per_core()`，调用方可配置该项。

**多个线程各有各的流。** 查询组切分让不同线程避免同时改同一个阈值。并发读取同一行向量不要求加锁，临时 packs、dots 与分数却是各组各有的。把缓存容量写成所有线程总量，或让不同行任务写同一个 scorer.dots 而没有调度隔离，是和编译期复用完全不同的并发问题。

## 边界与常见误解

- **「16×16」是示意而非全局 API 常量。** `tiles_scorer` 的去向取决于矩阵 kit；AMX 的 16 列图和 POWER 的 8 列 kit 都实际存在。文章标题用 16 描述典型分块形状，精确查询应按 `tile_columns_k`、`step_rows_k` 读代码。
- **不是要求用户安装某种特定加速器才能精确搜索。** 没有矩阵能力就是四路核；矩阵路径是加速，不是功能开关。即使真有矩阵能力，查询块不够宽或元数据与输入不合法，也不该无条件走 pack。已确认维数不符可能被支路拦为错误；上下文暂存不足则以预留失败返回，打包调用本身只做内部断言，不会把它当成可任意溢出写入的承诺。
- **不是图游走的默认控件。** 打开加速能力 ≠ 把游走改成扫描。只有配置 `traversal_t::scan_k` 才进入这一路，它读取全部可见行；不要让 `expansion_factor` 的搜索广度与 batched pack 宽度混为一谈。
- **不是近似召回或所有度量的逐位浮点等同。** 精确扫描机指的是无图剪枝/量化抛弃。换矩阵 ISA 可以改变浮点加法次序，应做数值测试；不能把机制一致写成任何数据在硬件上的格式都有位相同。
- **不把 pack 宽度当成服务器内存要求。** `pack_columns_k` 是单 pack 的查询上限，多个批会分 pack/分块；rows 外还有 raw dots 与阈值暂存。是否放得进核缓存取决于 `cache_bytes` 及内核，不取决于标题里的格子数。

## 源码落点

1. `include/usearch/dense/ram_metric.hpp`：`tiles_ladder`、各矩阵 kit、`pack_columns_k`/`tile_columns_k`/`stream_rows_k`，以及矩阵入口所用 quads kit 的 `convert_to_distances`。
2. `include/usearch/dense/ram_index.hpp`：`tiles_scorer`、`scan_scorer`、`scan_block`、`scan_queries_`、`scan_rows_`、`pack_queries_`、`block_rows_`、`scan_width`。
3. `include/usearch/dense/ram_indexes.hpp`：`scan_ranked_`、`scan_rows_` 的分组与 `traversal_t::scan_k` 分派。
4. `src/dense_kits.hpp`：`tiles_kit_of` 如何从能力掩码选 kit；`include/usearch/dense/types.hpp` 的 `search_config_t` 中 traverse 与缓存配置。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`tiles_scorer`、**批量**精确扫描、行任务与缓存配额。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：矩阵引擎的 `pack_size`、`pack`、`dots_packed` 和底层 ISA 内核。
- [Usearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：CPU 构建目标与距离查询用法总览。

## 与主核 / AI 的关系

AI 批处理检索要同时归类很多图片或文本时，查询既是很多行，也会反复穿过同一索引；批量精确扫描就相当于有界内存查询算子。本仓主核的查询执行会把多条查询的读取、计算和结果汇总分开组织，但不应把矩阵打包误当持久存储或事务提交：这里的 packs 是每线程临时缓冲。生产调参应同时看单查询延迟、吞吐、水位下可见数据和新查询批次大小，而非只开一个硬件标志就期待全部批次占便宜。
