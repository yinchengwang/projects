---
project: usearch
feature: vector-row-layout
title: 向量行布局：补齐行宽与对齐
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/dense/ram_index.hpp
    symbols: [padded_row_values, stored_row_values, ram_index, vector, vector_span_for, prefetch_vector_, padded_row_bytes_]
  - path: include/usearch/utilities/ram_buffers.hpp
    symbols: [chunked_matrix, chunk_schedule]
  - path: include/usearch/utilities/types.hpp
    symbols: [default_alignment_k, round_up_to_multiple]
  - path: include/usearch/dense/ram_metric.hpp
    symbols: [invoke_scores_, step_dimensions, load_step]
  - path: include/usearch/dense/types.hpp
    symbols: [vector_norms]
  - path: src/dense_kits.hpp
    symbols: [quads_kit_of]
---

## 先讲个场景

一个稠密向量的索引里，每个节点的向量都存放在同一块可变大小的缓冲中。设每个节点有 12 个 float，这就是 48 字节；如果直接紧挨着放，第三行的开头落在 96 字节，下一条缓存行从 128 字节开始，一条向量会横跨两条缓存行，还会和邻行共享缓存行。不同线程同时读几个相邻节点时，同一缓存行会在核之间来回复制；而从某个起始地址起每行保持同样的偏移，预取器走下一步也省不了计算。USearch 的做法不是给每行加锁或逐行对齐到缓存行，而是**把一行补齐到内核任务宽度的整数倍**，通常让多出的尾槽填零。理解它改变的是行宽而不是节点语义：`dimensions()` 依旧是逻辑维数，索引里向量行有自己的「存储宽度」和「补齐宽度」，而补齐的长度取决于具体标量类型与内核 kit，不是想当然的缓存行大小。

<figure class="wiki-viz" data-viz="usearch-f37-row-bytes" data-kind="struct-layout" data-title="补齐后一行向量的字节布局与填充区"></figure>

## 一句话职责

`ram_index::stored_row_values` 计算一行按存储标量计的长度：逻辑维除以每个存储值承载的维数后向上取整；`padded_row_values` 再把存储长度向上取整到所选 `quads_kit_t` 的 `step_dimensions` 对应的存储值整数倍。向内，`chunked_matrix` 用这个补齐宽度存放行；向外，保存、拷贝和恢复使用逻辑的 `stored_row_values`，并保证重建补齐区为零。补齐的目的是让加载器能整 `step_dimensions` 地读，不跨到下一行、不满出的尾部可控地读成零。

## 机制是什么

### 三种宽度：逻辑维、存储值与补齐值

`dimensions()` 来自 `geometry_t`，是调用者看到的向量维数。对普通 f32 或 bf16，一个存储值承载一个逻辑维；对 u1x8、i4x2、u4x2 等打包 dtype，一个存储值里装有多个维。`stored_row_values` 的公式是 `divide_round_up(geometry.dimensions, nk::dimensions_per_value<scalar_t>())`，因此最后一位或不足一个标量的维要被包进一个存储值。存储层的最小长度就是这个结果；对 f32、96 维，存 96 个值。

`padded_row_values` 再取 `step_values = quads_kit_t::step_dimensions / nk::dimensions_per_value<scalar_t>()`，把存储值个数向上取到它的整数倍。`padded_row_values` 返回的是值数而非字节数；乘以 `sizeof(scalar_t)` 得到 `padded_row_bytes_()`。`step_dimensions` 是 `quads_kit_t` 的成员，所以这个函数带模板类上下文：同一个索引的 `ram_index<quads_kit_t…>` 类型决定步长，通过不同 CPU 类或不同 dtype 的 kit 实例化时，嵌入式索引类型会有各自的行宽。被测 CPU 档只决定 kit 类型，并不在查询每一行时重算行宽；`padded_rows` 的结果在类型实例化时就固定。

例如对 f32 与 `step_dimensions = 16`，`step_values = 16`：12 维补到 16 个值（64 字节），96 维已整除，保持 96 个值。再看一种低位宽 dtype：若 u1x8 对应的 kit 的 `step_dimensions = 128`，每个存储值承载 8 个维，那么 `step_values = 128 / 8 = 16`；100 个逻辑维的 `stored_row_values = ceil(100 / 8) = 13` 个字节，`round_up_to_multiple(13, 16) = 16` 个字节，于是多出 3 个零字节。最终决定填充的是 `step_dimensions` 与 `dimensions_per_value` 的比值，以及存储宽度对此比值的余数，而不是某个固定的字节数。

### 填充不是缓存行对齐

<figure class="wiki-viz" data-viz="usearch-f37-padding-scale" data-kind="space-scale" data-title="补齐浪费的字节与 kit 任务宽度的对比"></figure>

一种自然的误解是：每行按缓存行补齐，如 64 字节。实际公式里没有 `default_alignment_k` 或硬件缓存行。`default_alignment_k`（`USEARCH_DEFAULT_ALIGNMENT`，可从 64 到 256，视体系结构而定）参与另两件事：`object_prefetcher` 按 `line_bytes` 分段触发提示，以及从 `ram_index` 的 `prefetch_vector_` 到整块的缓存提示流。它用于提示地址和内存块的对齐，不会改写 `padded_row_values`。`chunked_matrix::cover_` 中的分配只是 `allocator_.allocate(values)`，其中 `values = nodes_in(chunk) * columns_`；标准分配器给出按 `max_align_t` 的对齐，自定义 allocator 可给更强保证，但代码没有在这一处对每个 chunk 起始地址强制 64 字节或 128 字节。行内对齐由 `load_step` 对地址的要求和 `step_vector` 的宽度共同约束；芯片的 256 或 512 位加载通常要求基址加偏移是整 task 的倍数。

真正让整步读取成立的，恰好是 `padded_row_values` 的整倍性和分配基址的足够对齐：候选地址由行首加上 `passed_dimensions / dims_per_value` 得到。从行首的偏移零开始按 `step_dimensions` 读，最后一格不会越过本行；尾部剩下的逻辑维由 `tail_dimensions` 控制，用 `load_tail` 读，只读有效部分，并不把填充区整步当作有效数据。零填充还有第二个作用：某些通用加载路径若读到尾部，零乘查询不影响部分和；原始流程明确走尾加载，填充主要保证整步路径和任何整行视图都有合法长度的缓冲区。

### 同一行车还有范数

`vector_norms` 与向量行并列，却不在同一行槽内：`norms_` 是 `chunked_column<vector_norms_t, chunk_schedule_t, max_node_count_k, vectors_allocator_type_>`，而 `vectors_` 是使用 `chunked_matrix` 的行列。范数每节点一个，含 `sum` 与 `sumsq`，只在有补偿的 kit 或需要范数的度量调用时存储并推导。范数列不拥有补齐值；`prefetch_vector_` 对范数是精确的 `sizeof(vector_norms_t)`。这区分了「按节节点对齐的数值行」和「每节点一个的元数据」，也解释了为何 `padded_row_bytes_()` 只在计算向量索引块和扫描分批时出现。

## 数据结构长什么样

核心结构是 `include/usearch/utilities/ram_buffers.hpp` 里的 `chunked_matrix`，以及提供位置映射的 `chunk_schedule`。每行的值数由 `columns_` 固定为 `padded_row_values`；chunk 内第 `offset` 行的地址是 `rows + location.offset * columns_`。`columns_` 在一份 `chunked_matrix` 第一次被 `cover` 或 `cover_uninitialized` 覆盖时确定，之后所有匹配位置都按这个列宽解释。一个节点的 `location_t` 不是简单线性下标：它是 `(chunk, offset)`，由 `chunk_schedule_t::locate(node)` 给出。没有统一的可索引大数组，`chunks_` 是一个定长指针数组，每个指针指向 `schedule_t::nodes_in(chunk)` 行乘 `columns_` 个 `value_t` 的块；所以行宽是「块里的步长」，而不是全索引唯一数组的行步长。

`chunked_matrix<value_type_, schedule_type_, max_nodes_, allocator_type_, atomic_ref_template_>` 的 `value_type_` 对向量是 `scalar_t`（如 `nk::f32_t`）；约束 `std::is_trivially_copyable_v` 表明行是按字节移动、原地写入而非构造对象。构造句柄时 `cover_uninitialized` 只分配不填充；随后调用方按 `bind_part` 一类的逻辑填入有效区和尾部零。空块在 `chunks_` 中为 null，`chunk(i)` 返回空视图；`capacity()` 从 chunk 0 起数连续已发布的指针，再由 `nodes_before(count)` 得行数。发布是 `cover_` 中对指针槽的 compare_exchange：先分配、再 prepare，再发布 release；并发分配输掉的一方释放自己的副本。因此读者看到的块已经含零或数据，看不见一半构造的 chunk。

`chunk_schedule<min_log2_, max_log2_>` 由 `ram_index` 的 `chunk_schedule_t = chunk_schedule<10, 23>` 实例化：首块 2 的 10 次方即 1,024 行，之后每次翻倍，到 2 的 23 次方即 8,388,608 行的上限。每块的步长是 `nodes_in(chunk)`，乘前文的 `columns_` 得它的值数。行宽固定后，大块并不改变元组间距离，只改变有多少行挤在一起。向量的 `buffers_` 地址通过 `chunks_` 定位，而逻辑上的第 `n` 个节点可能已经加到第 `chunk` 块里，公式对每个块同样成立。

`geometry_t` 保存逻辑维数、连通度等；`stored_row_values` 与 `padded_row_values` 都是其静态计算。`vector_span_for(location)` 给出的 `vector_span_t` 长度是 `vectors_.columns() * nk::dimensions_per_value<scalar_t>()`，也就是把补齐后的存储宽度换回逻辑维；这说明调用方若只用 `vector(node)` 的视图，看到的维度是补齐之后的维度而不是 geometry 的原始维度。使用长度时要以需要方为准：扫描或距离核拿的是逻辑长度，`prefetch_vector_` 却是按整列 `columns_ * sizeof(scalar_t)` 预取。

`ram_index` 的 `vectors_` 是 `chunked_matrix<scalar_t, chunk_schedule_t, max_node_count_k, vectors_allocator_type_>`，范数 `norms_` 是 `chunked_column<vector_norms_t, chunk_schedule_t, max_node_count_k, vectors_allocator_type_>`；两者共用同一个增长时间表，但不共用行布局。`keyed_` 把节点的键另存在列里，键是调用者身份，与向量几何没有列宽关系。`prefetch_vector_`、`vector(node)` 和 `create_next_chunk` 是三个读取者：前者只需地址与整列字节数，中者是向量视图，后者要决定给每个 chunk 分配多少值。每次查询不构造新的行宽，也不从已发布块里反推列数，而是调用类型级静态函数。

在范数一侧还有可选项：`stores_norms()` 决定是否真的为节点保留范数。为 false 时，这个构建仍可能把 `norms_` 作为成员存在，但 `cover` 不分配范数，`norm_for` 直接返回全零对象；调用方把它当作“无需范数”的 kit 来用。即使需要，范数数组每个节点两个值，`sum` 和 `sumsq` 的 dtype 跟随 `dot_result_t`，并非补齐行。这个设计使得更换量化或向量标量后，范数列不会因为行宽改变而失效，向量行宽也只和 `quads_kit_t::step_dimensions` 有关。

## 怎么实现的

### 一行的计算与取地址

`stored_row_values` 是 `divide_round_up(dimensions, nk::dimensions_per_value<scalar_t>())`，其中除法发生在逻辑维与每个值代表的维数之间，而不是字节数之间。`padded_row_values` 再套 `round_up_to_multiple(stored, quads_kit_t::step_dimensions / dims_per_value)`。助手函数 `round_up_to_multiple(value, multiple)` 来自 `utilities/types.hpp`，用 `divide_round_up(value, multiple) * multiple` 算——哪怕商为整数也原样返回，所以维度已是整倍数时零填充。两者没有缓存字段；它们是编译期已知几何结构上的纯函数，每次要求地址宽时按需计算，开销极小。

`chunked_matrix` 的模板 `value_t`、`schedule_t`、`max_nodes_`、`allocator_t` 与 `atomic_ref_template_` 决定块指针的数组大小和内存来源。`locate` 负责从节点线性号转块号和块内偏移；查询视图由 `vector_for(node)` 先定位，再取块内该偏移的行首。`vector_span_for` 的列数乘每值承载维数，不是直接返回 `geometry.dimensions`：对打包标量，这是把存储槽数翻译为可寻址的维数。对于类型为 f32 的标量，`dimensions_per_value == 1`，所以栈上的观察几乎等价于列值数。但对 `u1x8` 这样的打包类型，一个字节存 8 维，行的值数远小于维数；`step_dimensions` 128 对应 `step_values = 16` 个存储值，一行多补到 16 的倍数，这种换算才是补齐公式中必须除 `dimensions_per_value` 的原因。

### 创建、填充与尾部

`chunked_matrix::cover(nodes, columns, fill)` 会为前 `nodes` 行需要但缺少的 chunk 分配 `nodes_in(chunk) * columns` 个值，并用 `prepare` 把整块 `memset(fill)`；默认 fill 为 0。`cover_uninitialized` 则分配后不写，让调用方负责每个值的第一次写入。`create_next_chunk` 在追加新节点时调用的是 `vectors_.cover(covered_rows, padded_row_values(geometry_))`，所以每次扩容自动在尾槽先写 0；而在载入和导入路径上 `cover_uninitialized(loaded_rows, padded_row_values(geometry_))` 的命令之后，填充由装载逻辑负责。两种路径必须都把有效区写满并清零尾槽，才能随后的整 task 加载读到定义良好的零。

如果从 `save` 或 `columns` 的流进入，保存的矩阵列宽是 `stored_row_values(geometry)` 而不是 `padded_row_values`。例如 `save` 使用 `stored_row_values(geometry_) * sizeof(scalar_t)` 作为副本的一行字节数，`points` 保存在一个形状为 `[nodes, stored_values]` 的矩阵里；导出时每行仅拷贝有效部分。导入则做相反方向的展开：用 `padded_row_values` 给 `vectors_` 开空间，把 `stored_bytes` 的内容拷进每行的开头，并把 `padded_bytes - stored_bytes` 的尾部清零或从 section 的 revoke 读取，再根据加载的数据结构填满。这个分界保证了外部文件格式不会因本机 kit 宽度变化，同一份检查点可以在另一个 CPU 上按新 kit 的补齐宽度重新排布，而无需携带本版私有 padding。

### 读取与写入并不总用同一个宽度

<figure class="wiki-viz" data-viz="usearch-f37-padding-conflict" data-kind="state-diff" data-title="补齐与紧排时一次扫描的行命中和缓存行占用差异"></figure>

`ram_index` 中多个地方拿 `padded_row_bytes_()`：`scan_hubs_for` 之类的块容量估算、`prefetch_vector_` 的整行预取、以及在 `scan` 里计算每个任务用于行读取的字节数。`row_bytes` 在 `scan_` 里按 padded 算，扫描成片读整 task。与此同时，`save`、`connectivity` 读取、节点向量导出都用 `stored_row_bytes`；`vector(node)` 返回的 `vector_view_t` 的维数来自 chunk 列，这在打包类型上不等于逻辑长度，故许多调用点结合 `geometry.dimensions` 使用。两套宽度并不矛盾：padded 是物理 chunk 的列宽，stored 是逻辑数据契约。调用方拿到的是哪个视图，要由它来源判断；距离核的 `query.size()` 和 `candidate.size()` 控制实际参与点积的维数，`total_dimensions` 取前者而不是 chunk 列宽。

### 搬移、重分片与零尾

`ram_reshard` 或索引的 reorder 会把行从旧 chunk 搬到新 chunk；拷贝的字节数是 `padded_row_values(geometry) * sizeof(scalar_t)`，包括尾部，因此目标行一开始就带好原有零尾。个别路径只拷贝 `stored_row_bytes` 后单独补零。`scan` 的输出也使用 padded 宽度的行缓冲，随后交给 tile 或 quad 内核；`block_columns` 的估算使用每行实际字节数，这个字节数包含 padding，所以扫描对缓存容量的估计可能比纯有效数据的字节数保守。若为了省内存而试图把 padded 压回 stored，就必须让所有整 task 读取改为按任务处理而不读尾槽，否则跨行读到邻行的数据；USearch 选择维持最小侵入的整块宽度，避免在每条性能关键路径上添加 `tail` 边界。

## 一次操作里数据怎么变

取一个简化的 f32 实例：逻辑维 12，所选 kit 的 `step_dimensions = 16`，于是 `stored_row_values = 12`、`padded_row_values = 16`，每行 16 个 f32 即 64 字节。`create_next_chunk` 为新 chunk 分配 `nodes_in(chunk) × 16` 个 float，并先把整块清零；每个新行的前 12 个槽随后写入有效向量，后 4 个槽保持 0。`vector(node)` 给出指向该行首个 float 的视图；查询只有 12 个逻辑维，`invoke_scores_` 里的 `total_dimensions = 12`、`tail_dimensions = 12 % 16 = 12`，走 `load_tail` 路径而不是主循环，填充区不参与点积。补齐宽度在这个例子里主要给整行预取和后续可能以更大步长的 kit 预留边界。

若改用维数 20、同一设置，`stored` 为 20、`padded` 为 32 个 f32，每行 128 字节，补 12 个零槽。若换成 u8x8 标量且 `step_dimensions=16`，`dims_per_value=8`，`step_values=2`；100 维的 `stored=ceil(100/8)=13`，`padded=round_up_to_multiple(13,2)=14` 个字节，只有 1 个字节尾部零。100 维全 1 时，有效的 12 个字节装满 8 位，第 13 个字节只有高 4 位对应有效维、低 4 位为 0；因此存储级别的有效长度和填充长度是两层概念。

一次性节点插入会在这个行缓冲里写入完整逻辑向量：`vector(node)` 取到 chunk 内的行首，输入的有效字节覆盖前 `stored_row_bytes` 段，尾部保持进入 chunk 时的零；插入后发布该行使其对其他线程可见。若发生扩容，`create_next_chunk` 对新的 chunk 用 `cover` 分配并以零初始化，既有 chunk 不动，故已有的行宽与尾步长不会因扩容改变。若节点被删除，该行在 chunk 列表中的位置仍保留或由回收机制供后续复用，复用时同样按 `padded_row_bytes` 重新清零，防止旧的尾部残留被下一次整 task 读见。

再走保存：索引当前 `nodes=N`，`save` 写 `N × stored_row_bytes` 的矩阵；若为同一索引再加载，`import` 的预处理先在 `vectors_` 中 `cover_uninitialized(N, padded_row_values)`，再按 `stored_bytes` 写每行开头、按填充差写入 0，最后发布 chunk。`standalone` 恢复时 chunk 0 可能被挤出不同地址，但行宽仍由目标 kit 计算，所以加载到另一台 CPU 的机器上，原有文件会展开为新 kit 的宽度，文件的 shape 不变。执行一次 reorder：旧行和新行的 `padded_row_bytes` 相同，`memcpy` 整个行包括其尾部，结果与逐字段复制等价。

`prefetch_vector_` 按 `vectors_[location]` 的起始地址和 `columns_ * sizeof(scalar_t)` 这一整行范围进行预取；`object_prefetcher::hint_` 以 `line_bytes` 步进，从该地址开始每行线发提示，直到覆盖 padded 行。若硬件行大于存储量，预取可能先取进请求行剩余地址，也可能取到邻行共享的缓存行，这是提示而非数据正确性，源码的补齐目标不是杜绝此现象。`prefetch_neighbors_` 同样按 `neighbors_.columns() * sizeof(node_id_t)`，与向量行无关。

## 关键取舍

补齐有明确的成本：每个 chunk 的 `nodes_in(chunk) × (padded − stored) × sizeof(scalar_t)` 是可计算的额外内存；维度越是接近一个整步数的下一倍以下，浪费越大。12 个 f32 情况多出 33% 的行空间，20 个多出 32%。但常见的 128、256、384 维多是 kit 步长的整数倍，几乎零浪费；打包标量每值含多个维，浪费以存储值计，常只多一两个字节。它换取的是 `load_step` 不需要判断是否越过行尾、每个偏移是整步数、类级 `dimensions_per_value` 在编译期确定，不需要运行时 `tail` 在每一步检查。

`chunked_matrix` 的空间填充到整步长与申请对齐到缓存行也是两个独立取舍。要真给每行做缓存行对齐，就要让 `columns_` 基于 `default_alignment_k / sizeof(scalar_t)` 取整并保证 chunk 基址对齐，那会让小维向量付出更多空间，也会把行宽和分配器耦合。USearch 没这么做：行宽只跟 kit `step_dimensions` 走，`prefetcher` 仅读 `default_alignment_k` 的步进；把缓存行为交给预取和硬件，而不是靠布局声明硬保证。对于跨线程共享同一个缓存行的伪共享，代码没有为每行加独立锁或填充到 64 的隔离；它依赖 chunk 发布、原子邻居表与内存序。

把范数放在独立 `chunked_column` 而不是拷平进向量尾部是另一个选择。若复用 vector row 的尾槽，能省一次指针跳转，但会让 `vector` 视图的布局依赖度量（需要不需要 norms）；被一次性为所有索引编译的模板就要在每行后面携带可变宽度的范数，并改变 `step_dimensions` 与读取代码。分列保持 `vector_row` 宽度只由 kit 步长与 dtype 决定，范数有无是运行时 `stores_norms()` 决定的是否写入。代价是每行两次指针跳、两处分配可能不在同一页；`prefetch_vector_` 把两者都预取以部分抵消。

## 边界与常见误解

- 补齐宽度不是逻辑维度。`geometry_t.dimensions` 是有效数据长度，`stored_row_values` 是实际存储位置数（打包 dtype 下更小），`padded_row_values` 是块的列宽；`vector(node).size()` 或 `vector_span_for` 在内存里能占用的长度不等于逻辑有效数据。把 `dimensions()` 改成 padded 数值或把 `padded` 当“向量有这么多维”会导致测试返回距离的维度不一致。

- 默认对齐不是每行的长度。标准库分配的 `allocator_.allocate` 没有把每个 chunk 对齐到 64 字节以上；没有证据的机器上不应假设行首在 `default_alignment_k` 的倍数。`load_step` 可以处理对齐要求，但对更严格对齐是否成立依赖基址、标量类型与指令要求，不应把“补齐步长”误说成“保证缓存行对齐”。

- 填充的值必须是零。若 `cover_uninitialized` 后调用方只写了 `stored_row_values` 的有效字节而没有清尾，整 task 路径会把旧缓冲区的垃圾与查询的尾值相乘；尾路径按理只读 tail，但任何走整步的路径都会读进来。按字节展开时 `stored_row_bytes` 与 `padded_row_bytes` 都乘以 sizeof(scalar)，不能把值数直接当字节数（对 bf16 或 u1x8 区别很大）。

- 外部接口不携带 padding。`save` 和 `columns` 的逻辑矩阵行宽是 stored，不是 padded。持久化后在不同 kit 的机器加载，补出来的列数和尾零内容随该机器变化；若按预分配字节直接 mmap 并当作 padded 尺寸则可造成重复数据或错位。

- 行宽在类型上定死，在运行时不会因为“内存吃紧”自动缩小。 `padded_row_values` 使用 `quads_kit_t::step_dimensions`，想降精度、降维度或换量化类型会换实例化，而同一实例的 `columns_` 由第一次 `cover` 锁定。寄存住向量别用旧的 row_len 去理解另一个显式传给 `columns` 的算法参数；函数里 `columns` 可以是任意矩阵尺寸，不一定是 `ram_index` 的 padded 行宽。

## 源码落点

1. `include/usearch/dense/ram_index.hpp`：`stored_row_values`、`padded_row_values`、`padded_row_bytes_()`、向量 `vector(node)` 与 `vector_for`、`vector_span_for`、`prefetch_vector_`，以及 `create_next_chunk` / `save` / 导入时所用的不同宽度。
2. `include/usearch/utilities/ram_buffers.hpp`：`chunked_matrix` 的 `cover`、`cover_uninitialized`、`cover_` 与释放回收；`chunked_column` 的范数列布局；`chunk_schedule` 的块的规模与 `locate`。
3. `include/usearch/dense/ram_metric.hpp`：`invoke_scores_` 中对 `total_dimensions`、`tail_dimensions`、`step_dimensions` 与 `load_step`/`load_tail` 的使用；`step_dimensions` 由 kit 提供。
4. `include/usearch/utilities/types.hpp` 的 `default_alignment_k`；`include/usearch/dense/types.hpp` 的 `vector_norms`；`src/dense_kits.hpp` 的 `quads_kit_of` 把 dtype 与掩码降到具体 kit。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/dense/ram_index.hpp` 的行的宽度和读写路径、`include/usearch/utilities/ram_buffers.hpp` 的 `chunked_matrix`、`ram_metric.hpp` 的任务步长。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：保存、加载与向量标量的说明。
- [NumKong](https://github.com/ashvardanian/NumKong)：`dimensions_per_value` 与各 dtype 的 load、dot、finalize 原语；[ForkUnion](https://github.com/ashvardanian/ForkUnion)：预取与内存提示。

## 与主核 / AI 的关系

向量的行布局是检索系统内存效率的决定因素之一：AI 服务常用 128、256、512 维 embedding，按 kit 步长补齐后，通常恰好是整倍数或只浪费少量槽，同时可以把 SIMD 加载和索引存盘做成同一套不跨行的算法。做量化（1 bit、4 bit）时，真正的维度膨胀被压成每个存储值承载多个维，补齐按“存储值”而不是“逻辑维”算，才不会在检查点大小上误算。主核或独立检索库也可以采用同一思路：物理行的宽度与逻辑数据形状分开，持久格式记录逻辑形状，执行期按当前硬件 kit 铺开缓冲；但要像这里一样明确持久化的 stored 宽度、运行时 padded 宽度和尾槽清零各自在哪一步发生，否则跨机器加载时最容易被错位或不一致的读数绊住。