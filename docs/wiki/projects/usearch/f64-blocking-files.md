---
project: usearch
feature: blocking-files
title: 阻塞文件工具：偏移寻址与内存映射两种读法
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/blocking_files.hpp
    symbols: [seekable_file_t, mapped_file_t, file_view_t, file_span_t, copy_bytes, column_source_t, copy_entries, replace_file_durably, open_native_file, write_native_file, read_native_file]
  - path: include/usearch/dense/shard_checkpoints.hpp
    symbols: [shard_load_plan, part_column_sources_t]
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_write_index]
---

# 阻塞文件工具：偏移寻址与内存映射两种读法

## 先讲个场景

一份 SafeGraphs 检查点有几十吉字节。团队希望把同一批字节用于两件事：一是整文件保存或加载，写一个部件；二是装载时让多个线程按列把行拷进内存索引，或者把整个文件整体上传到显卡。自然想到两个特别简单的写法：整份文件读进来再切片，或者全部用可寻址的读取接口。前者要求把大文件先放进内存；后者在已经映射的文件上一次只读几兆一页，还要再经过系统调用。

`blocking_files.hpp` 给出的答案是把字节看成两种“窗口”：一种是文件描述符上加一个字节区间，读一行就要向系统要；一种把整个文件变成进程地址空间里的一段内存，取出行号和列宽就能算地址。两者用同一个 `bytes_view_t`、`bytes_span_t` 表达“内容”，用同一个 `copy_bytes` 在文件和内存之间搬。这一页讲清这套原语到底做了什么，以及它为什么还没有满足“所有大文件都该映射”这句口号。

## 一句话职责

`seekable_file_t` 把平台的文件句柄包成可带基址、可设上界的字节文件，`file_view_t`／`file_span_t` 是它的只读／可写区间，`copy_bytes` 两个重载把文件区间和宿主内存互相拷贝；`mapped_file_t` 把整个文件变成一段可直接索引的内存，Linux/Windows 是真正的映射，WASI 和裸块设备的某些写入是退化成匿名内存加按块写回。所有接口都阻塞调用线程直到内核完成，不经过 io_uring，也不使用 `O_DIRECT` 作为默认读法。

## 机制是什么

### 阻塞的是线程，不是“整次请求同步返回”

文件头注释把这里和 NVMe 引擎区分得很直接：NVMe 队列把请求排进去就返回凭据，什么时候有结果再收；阻塞工具发一个 `pread`、`pwrite` 或 `ReadFile`，线程就停在那里直到内核交付结果。它的调用面是为整份检查点、整份数据集设计的，所以不需要每线程每条队列的提交与完成结构，也不需要 `O_DIRECT` 对齐约束，能在更多平台上编译运行。这也解释了线程模型：两个线程各自调用 `read_at` 不靠共享队列协调，Windows 上用每线程一个 `OVERLAPPED` 事件，Unix 上靠各自阻塞在位置读系统调用里。

### 两种视图是同一内容的两个投影

`bytes_view_t` 不管背后是什么，只要拿到一块连续地址和长度就能按列取行。偏移视图 `file_view_t` 自己不含数据，持有 `seekable_file_t const* file` 以及 `begin`、`end` 两个绝对字节偏移，`subspan` 只做加减和越界检查；映射视图 `mapped_file_t` 持有 `data_`、`bytes_`，`view()` 直接把二者交给 span。于是格式解析、列切片这类代码写一次就够：给它 `bytes_view_t`，它不知道也不关心背后是一块映射还是调用者缓冲区。装载计划里正是这样用：`part_column_sources_t` 的每一列都带一份映射出来的 `mapped`，以及可选的直读 `direct`。

### 写读两方向都是 `copy_bytes`

`copy_bytes(file_span_t destination, bytes_view_t source)` 把内存写进文件的指定区间，`copy_bytes(bytes_span_t destination, file_view_t source)` 反向把文件区间读进内存。两个重载先比长度，再做文件指针与空视图检查，最后交给 `write_at`／`read_at`。长度不等时分别返回 `config_mismatch_k` 和 `malformed_k`；某个非空视野却没有文件时返回 `uninitialized_k`；读到文件尾不够所需字节时返回 `io_k`。这是“按范围读写”的统一门面，不是两套各自为政的接口。

## 数据结构长什么样

`seekable_file_t` 只有三个字段：平台句柄 `descriptor_`（Windows 是 `HANDLE`，其他平台是 `int`），`byte_base_` 表示偏移零落在文件的哪个字节，`byte_limit_` 是可选上界（零表示到介质末尾）。打开时把地址字符串解析成位置、基址和上界，位置按需补上终止符交给 `open_native_file`；所有读写都用 `byte_base_ + offset` 作为真正的文件位置。`read_at`／`write_at` 要求完整搬运，短读短写都汇报失败，内部由 `read_native_file`／`write_native_file` 循环补齐，Windows 每次系统调用最多一 GiB。

`file_view_t` 与 `file_span_t` 结构对称，三个字段都是 `file`、`begin`、`end`，唯一区别是前者持 `const*`、后者持可变指针；`file_span_t::view()` 把写区间降成只读视图。`mapped_file_t` 的字段更多，按平台不同：Windows 保存 `file_handle_`、`mapping_handle_`；Unix 保存 `descriptor_`、`byte_base_` 和 `staged_bytes_`；WASI 保存一个 `seekable_file_t`。公共部分只有 `data_`、`bytes_` 和 `access_`，所以读者从 `view()`／`span()` 拿到的是同一形状。

装载时的 `column_source_t` 把两件事放在一起：的引用是一个三元组加字段组合：持有哪个文件对象、区间从第几个字节开始、到第几个字节为止，拿到后只能做长度检查和取子区间，真正的字节仍躺在文件里。映射寻址的引用则是一个机器地址加长度，寻址成本只是加法。两种表示都很小，能直接放进装载任务或列描述符，不被序列化到磁盘；它们引用的对象生命周期决定字节是否仍然有效。`mapped_file_t` 不可拷贝、只可移动，移动时把地址和句柄一并换走，避免两份对象各解一次映射。它用 `data_` 是否为空表达是否持有映射，`span()` 在只读映射上返回空写入视图，而 `view()` 总是可读。读者若只拿到一个 `bytes_view_t`，就无法分辨它该用偏移还是用解引用访问，这正是统一列读取代码的基础。

装载时的 `column_source_t` 把两件事放在一起：`bytes_view_t mapped` 是真要读的字节（来自映射，或调用者给的缓冲区），`file_view_t direct` 是同一列在无缓冲重开文件里的位置。`copy_entries` 据此可以把页对齐的整页直接用 `copy_bytes` 从裸盘读到目标页面，其余前后零头仍用 `memcpy` 从映射取。这是同一份数据在两个坐标里的表示，而不是两份备份。

把生命周期也算进结构里更容易看清这套设计：`file_view_t` 不拥有文件，只要它指向的对象还活着，区间就仍然是从同一文件读出的同一批字节；`mapped_file_t` 拥有映射和句柄，析构时整段地址空间失效，此前交给调用者的 `bytes_view_t` 也随之失效。`column_source_t` 里的映射和直读两个字段同样只是引用，真正的数据由装载计划里的映射表和直读表持有。明白谁拥有、谁借用，就能解释为什么装载计划要先把头校验一遍再并发发任务：校验读的是映射而不是某个悬空的视图。

## 怎么实现的

### 打开文件：先归一成位置和基址

`seekable_file_t::open` 先 `parse_file_address` 拆地址，再把位置拷成 C 字符串，按访问模式调 `open_`；`open_terminated` 省去这层只接受纯路径。打开时的访问模式有细节：对**非只读**且名称不指向普通文件或空位的路径（即裸块设备），强制用 `exclusive_read_write_k`，独占打开以免文件系统或其他写者共用；带基址的非只读打开则退成普通读写；缓冲区策略始终是 `buffered_k`。默认的开缓冲路径意味着位置读写仍然经过页缓存，这和后面讨论的“直读重开”是两回事。

### 长度和截断：基址是文件的真实坐标

`length()` 调 `native_file_capacity`，再减去基址，得到从基址起的可用字节。`truncate(bytes)` 先把目标长度加到基址上，Windows 用 `SetFilePointerEx` 加 `SetEndOfFile`，Unix 对块设备用 `ioctl` 读设备容量，容量够就成功、不够返回 `overflow_k`，普通文件才走 `ftruncate`；任何超过 `byte_limit_` 的请求都直接返回 `overflow_k`。这意味着“文件大小”在这套接口里始终是相对某个基址的量，与第一张图里的绝对偏移一起构成定位所需的全部信息。

### 平台自有传输：一次写全，失败有语义

`write_native_file` 在 Windows 上把请求切成不超过一 GiB 的块，写在 `OVERLAPPED` 的偏移字段里，线程等待自己的事件。磁盘写满映射成 `-ENOSPC`，其他失败映射成 `-EIO`，实际移动零字节也算失败。Unix 侧的平台包装直接调用位置写并允许内核报告短写；`seekable_file_t::write_at` 只接受“搬够全部字节”的结果，所以短写在这里表现为 `io_k` 而不是反复重试的不确定结果。读方向的包装也类似，文件提前结束就返回 `io_k`。

### 映射的打开：读映射与写映射是两条路

`mapped_file_t::read` 只用只读方式重新打开并量长度，空文件直接返回 `malformed_k`，否则把句柄接管进映射对象，再按基址调用 `CreateFileMappingA` 加 `MapViewOfFile`，或 `mmap` 的只读共享映射。`write` 路径不同：它用截断式创建（不存在时新建、存在时清空）、把文件设成请求的字节数，然后按权限建可写映射。Windows 用 `PAGE_READWRITE`；Linux 等平台会先探测目标是不是需要 O_DIRECT 的块设备，再看基址是否与设备块大小对齐。若两者都成立，就改用一块匿名映射暂存，并把长度向上取整到整块，因为裸盘没有空洞，共享映射会在第一次写之前把每个页先读进来。

### 同步：把设备语义集中到一处

`sync()` 把写入结果落地并释放映射。Windows 先对写过的视图调 `FlushViewOfFile`，再 `FlushFileBuffers` 刷句柄，两者都成功才算成功；再调用 `unmap_`。有匿名暂存的 Linux 设备路径不调 `msync`，而是 `write_staged_` 把向上取整后的整块用位置写发出，随后刷设备；其余写映射走 `msync` 加 `flush_native_file`。只读映射不会刷盘，只做解映射。析构函数 `unmap_` 不会把错误报出来，因此需要知道结果的调用者必须显式调 `sync()`。这个分工在第二、第三张图里会看到：映射写要经过页缓存或匿名暂存，而偏移写没有多出来的视图脏页。

### 从映射重开直读文件

`open_direct()` 是为了让多线程扫描时绕开页缓存的镜像：Windows 用 `ReOpenFile` 以无缓冲标志重开，Unix 用 `/dev/fd/` 路径重新打开并请求 `unbuffered_k`。它返回一个独立的 `seekable_file_t`，并要求重开出来的文件总长度恰好等于映射长度，否则返回空，因为映射若短于文件，偏移就会全部错位。WASI 与不支持直开的情形返回空对象。Windows 的 `request_bytes()` 返回零，Unix 由 `device_request_bytes_` 探测设备单次请求上限。

### 装载计划如何两条路一起走

`shard_load_plan::open` 先把清单和所有部件头校验完，再对每个映射调 `open_direct()`，结果做成和映射平行的一张 `directs_` 表。每个装载任务把部件列切成 `column_source_t`；`load(task, staging)` 不走第一步的 `load(task)` 那条全拷路径，而是用 `copy_entries` 按页对齐把整页直接从设备读写，把零头从映射 `memcpy`。键列需要一个页对齐的暂存区来放重开的直读结果，计划为每个线程预留 `staging_bytes()`。如果设备不接受直读或对齐不满足，`copy_entries` 会退回到整段从映射拷贝。所以映射和偏移在这里是同一任务的两种供数方式，调用者不需要选择，由计划按平台能力决定。

一个常被忽略的细节是多线程下的偏移状态。`seekable_file_t` 自己只保存句柄与基址，不保存“当前文件位置”；每次读写的偏移都在调用参数里给出。Windows 上 `read_native_file` 和 `write_native_file` 每次调用都新建一个 `OVERLAPPED` 结构，把 `offset` 的低三十二位和高三十二位填进去，并把它绑定到每线程自己的那枚事件上，多个线程共享一个文件对象也不会互相挪动偏移。Unix 上用 `pread`、`pwrite` 这类位置化调用达到同样效果。视图和内存两块都不保护；`file_view_t` 只是一个指针加两个整数，访问同一个映射区的并发写不会被这里串行化，那属于上层职责。线程安全的只是文件句柄可同时被多个线程定位读写这件底层事实。

## 一次操作里数据怎么变

以一次“从检查点装载到内存索引”为例。开始前，部件文件在磁盘上，清单被读成映射，各部件映射也都打开，此时映射里没有全部驻留的子页，直读表只有句柄。装载任务拿到一个行区间后，`copy_entries` 先算该区间在文件中的起止偏移，把它们向所在内存页的边界对齐，得到一段整页范围；如果目标缓冲区在这段范围上的起始地址也页对齐，就把这段范围经 `copy_bytes` 交给无缓冲的文件读，数据从设备直接落进目标；否则或直读失败，就只用映射做一次内存拷贝。到了任务结束，直读出来的行已经在目标索引的列里，映射里的那部分字节可能根本未被访问。这样一次装载既没有把整个文件读进堆内存，也没有在页缓存里留下全量副本。

再看一次“保存整份索引”。`safegraphs_write_index` 先算所需字节数，调 `mapped_file_t::write` 建一个正好那么大的可写映射，把整个索引写入这个内存视图并 `sync()`。写期间修改的是映射页：在文件系统上，这些页会变成页缓存的脏页，磁盘写发生在内核回写时；在裸块设备上则写进匿名暂存，再由 `write_staged_` 按块直写。整个过程中没有偏移写路径介入，文件从创建到同步一直由映射对象拥有。

反过来，如果只保存一张布局很小的写，例如一个清单，则走偏移路径。`replace_file_durably` 打开同级 `.tmp` 作为新的文件对象，写入完整 JSON，逐层检查写满、刷新、关闭的结果，然后用一次改名把它放到目标名字上，再同步父目录。这里没有映射对象参与，文件名切换前后数据在磁盘上的字节都是完整的那个版本。这也说明两条写路径适用场景的差别：大块且一次成形的列和图适合映射写；需要读旧内容再改动一部分、或交给多个写任务按位置补写的布局，适合偏移写。

如果装载中某列没有开启直读，`copy_entries` 仍可用：`column_source_t` 的 `direct` 为空，整页分支不可用，函数回到从映射拷贝的路径，调用者只会看到一次内存搬运和最终成功。对于要求从设备绕过页缓存的路径，则结果取决于 `open_direct()` 是否返回有效文件，以及目标缓冲是否对齐；同一次装载里不同部件可以一个走直读、一个走映射，计划不要求它们一致。

<figure class="wiki-viz" data-viz="usearch-f64-layout" data-kind="struct-layout" data-title="区间对象、映射对象与列来源：绝对偏移和基址各放在哪"></figure>

<figure class="wiki-viz" data-viz="usearch-f64-flow" data-kind="flow-chart" data-title="一次搬运走哪条路：长度、对齐与直读能力决定分支"></figure>

<figure class="wiki-viz" data-viz="usearch-f64-state" data-kind="state-diff" data-title="写入落到哪一层：共享映射的脏页、裸盘的匿名暂存与位置写"></figure>

## 关键取舍

| 操作 | 适合用的形式 | 代价 |
|---|---|---|
| 整份保存，文件大小已知 | `mapped_file_t::write` 加 `sync()` | 脏页或匿名暂存占内存，不宜用于超大型检查点 |
| 布局规划、小清单、需要绝对定位 | `file_span_t` 加 `copy_bytes` | 每次写走系统调用，但无整文件缓存代价 |
| 多线程按行扫描大部件 | 映射加 `open_direct` 的整页直读 | 需按页对齐、零头仍从映射取、可能的短读视为失败 |
| 小的会打补丁的文件 | `replace_file_durably` | 每次写新文件并替换名字，见下一页 |

源码自身还保留了边界：映射写的整份文件不会在任何一次保存中都能避免页缓存；把偏移写改为映射写只是换了“谁做脏页”。因此不能把阻塞文件工具简单等同于“大文件专用”，它同时服务小文件替换和大部件装载。

## 边界与常见误解

- **阻塞工具是 io_uring 的简化版。** 它不用 `O_DIRECT`，也不排入队列；它面向整份检查点，而 NVMe 引擎面向逐次查询。两者算不上同一件事的两种实现。
- **映射写一定直接把字节送到设备。** 普通文件上的写映射把整份文件放进页缓存，真正写盘在 `sync()`；这样才能省去一次拷贝，却带来整文件规模的脏内存。
- **`mmap` 在 Linux 上一定真的映射了文件。** 目标若是需要 O_DIRECT 的裸块设备且基址对齐，`write` 用的是匿名映射，`sync()` 再按块直写，和文件系统共享映射不是一条路。
- **偏移视图和映射视图的偏移含义相同。** `file_view_t` 的 `begin`、`end` 是相对文件基址的绝对字节位置，`mapped_file_t` 的基址已经在映射时体现在 `data_` 里；换算时不能把视图偏移直接加在映射指针上。
- **直读文件短读会自动重试成成功。** `copy_entries` 在没有对齐或直读失败时退回映射拷贝；但真正走了页直读且读到短字节时，结果按 `io_k` 返回，不会重试成一个不确定的大小。
- **映射对象析构会报告落盘失败。** 只有显式 `sync()` 才把 `msync`、`FlushViewOfFile` 或暂存写回的结果交给调用者。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/utilities/blocking_files.hpp` | `seekable_file_t` / `open_native_file` / `read_native_file` / `write_native_file` | 平台文件原语与位置读写 |
| `include/usearch/utilities/blocking_files.hpp` | `file_view_t` / `file_span_t` / `copy_bytes` | 文件切片与双向拷贝 |
| `include/usearch/utilities/blocking_files.hpp` | `mapped_file_t` / `open_direct` / `sync` / `write_staged_` | 映射读写与设备暂存 |
| `include/usearch/utilities/blocking_files.hpp` | `column_source_t` / `copy_entries` | 整页直读与映射拷贝的组合 |
| `include/usearch/dense/shard_checkpoints.hpp` | `shard_load_plan` / `part_column_sources_t` | 装载计划中的双来源列 |
| `include/usearch/utilities/safegraphs_format.hpp` | `safegraphs_write_index` | 整文件映射写保存 |

## 参考

- [USearch](https://github.com/unum-cloud/usearch)：`utilities/blocking_files.hpp` 是全部原语；`dense/shard_checkpoints.hpp` 展示装载时如何同时使用映射与直读；`utilities/safegraphs_format.hpp` 展示整份保存如何只用映射写。
- 关联页：[f56 shard_layouts](f56-shard-layouts.md) 讲部件文件的布局，[f57 save_commit_point](f57-save-commit-point.md) 讲保存的提交点，[f58 load_plan](f58-load-plan.md) 讲装载计划。
- [io_uring 入口](https://man7.org/linux/man-pages/man2/io_uring_enter.2.html)：与这里的阻塞原语相对照。

## 与主核 / AI 的关系

向量库在节点规模上去以后，装载与检查点是比查询更常暴露在存储路径上的操作。主核用这套工具把“保存一份大检查点”和“从检查点把行搬进索引”变成对连续内存视图的操作，避免在内存里再复制一份全量部件。AI 服务的重建和扩容依赖这些语义：映射读能立刻开始，不需要整份读完才开始搜；偏移写能定时过一遍元数据而不用为整份图付出缓存代价。正确使用它们的前提是分清映射、直读、偏移三层各自的失败语义。
