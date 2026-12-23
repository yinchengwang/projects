---
project: usearch
feature: io-queue-variant
title: io_queue_variant：同一套读请求，不同的运输工具
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/nvme_device.hpp
    symbols: [io_queue_variant, an_io_queue, default_io_queue, io_transport_t, io_request_t, io_completion_t, io_wait_t, io_queue_config_t, blocking_files_queue]
---

# io_queue_variant：同一套读请求，不同的运输工具

## 先讲个场景

同一份只读向量图要在两种机器上打开：一台是装了新系统的服务器，希望一次把几十个块读交给设备，等有空再收结果；另一台是老内核的开发机，既没有现代异步接口，也可能被容器禁止创建队列。如果图游走的每一行都写着“调用哪个系统接口”，那么换机器就要重写游走。这个库把换法留在入口：上层仍是登记介质、放入读请求、提交、收取完成；下层由队列机制完成运输。这页讨论的是队列的接口与材料如何切分，不把调度线程和图的打分规则塞进同一个容器。

对系统调用来说，同步和异步的差别本来就在调用边界：前者在返回时已经知道读了多少字节，后者先给出一次受理的凭据，结果到达后才知道。把它们都包成字节读函数，会把异步硬变成等待；只统一“读”而保留两种结果归还方式，又会把两种成本漏给上层。这里的办法是让所有队列都用同一套阶段和同一种回执，代价是上层必须遵守缓冲在途不能复用的约定。

## 一句话职责

`io_queue_variant` 以一个模板类型擦除所选队列的具体类型，把配置、暂存切分、介质登记、请求入队、提交和完成轮询转发给当前选中的队列；`an_io_queue` 约束这个接口，`nvme_executor` 把一份队列服务变成每个线程各持一份的服务。

## 机制是什么

### 统一的是排队阶段，不是系统调用

`io_queue_variant` 封装的是 `std::variant<queue_types_...>`。它不是在运行时临时加载插件，也不是为每个平台写一套公开查询接口；编译时知道自己有哪些候选，运行时的选择结果就是 variant 的当前分支。公开的 `open`、`reserve`、`register_media`、`enqueue_read`、`submit`、`poll_completions` 和 `buffer` 都通过 `std::visit` 到达同一个名字的成员。图游走只借到这样的队列，不需要知道 `linux_uring_ring_t`、`io_submit` 或 `PopIoRingCompletion`。

一个队列背后可以是一批同类的并发读，也可以只是一个阻塞调用。阻塞实现仍先接纳请求；真正的读放在 `submit` 中，而且它不使用传进来的等待模式，逐条读完再叠出回执。因此，队列接口提供的是一种可切换的完成时序，而不是保证每次 `submit` 都异步返回。

### 配置描述诉求，队列负责拒绝

`io_queue_config_t` 的 `transport` 默认是 `automatic_k`，默认深度为零，不是“没有队列”；具体的自动选择由端口在打开前沿用或计算深度。`io_queue_vet_` 拒绝零深度，以及非自动模式中点名另一种运输工具的配置。配置另有缓冲登记和轮询选项，但它们只对相应实现有意义，不承诺每个队列都支持同样的功能。媒体对象包含自己的块对齐信息，请求的偏移和长度仍由调用方按那个粒度备好。

## 数据结构长什么样

`io_request_t` 声明了五个字段：`offset` 和 `context` 各占一个 64 位字；`u32_t length` 与 `io_medium_id_t medium` 合在第二个字，两个 `u32_t` 类型的 `buffer` 和剩余对齐字段补成第四个字。静态断言要求结构恰为四个 64 位字且可平凡拷贝。`io_completion_t` 声明 `u32_t buffer`、`i32_t result`、`u64_t context`，它们排成两个字，同样是可平凡拷贝的视图。调用方给出的是偏移与长度，不是暂存地址。

`io_completion_t` 把 `result` 写成传输字节数或负的错误号，把 `context` 原样带回。它没有提供“完成的是哪一跳”的专用字段，游走可以把自己的编号放进 `context`，而这个队列只用 `buffer` 定位哪个在途请求已归还。`io_buffers` 的 `reserve(count, bytes)` 从同一段对齐内存切出等步长缓冲；`buffer(id)` 返回基址加编号乘步长。各实现持有的暂存通常都是它，而不是每个请求各自新分配。`blocking_files_queue` 的成员还包括请求的 `pending_`、`completions_`，以及按介质编号选取的 `descriptors_`；Linux AIO 有控制块、指针数组和事件数组，被内核复制的请求描述与用户态回执队列要分清。io_uring 的文件队列有注册缓冲和按缓冲编号保存的上下文表，在完成里从缓冲号取回原凭据。

队列集合的 `allocator_t` 取首个备选队列的分配器，静态断言要求所有成员的分配器一致。`medium_t` 由 `distinct_media_` 将成员介质收集为不同的类型：全一样就一个类型，否则是 variant。如果只有一支，`any_io_queue` 直接把它物化，不用外层 variant；多支时才物化 `io_queue_variant`。`default_io_queue` 用真实顺序组合内核文件队列、可选设备直通与末尾的阻塞队列，选的是外壳，不把能编译当作设备可用。

为了分清暂存与共享材料，还要看两个小包装。`io_buffers_cut_t` 只记上次切的缓冲个数与单个字节数；执行器连 `reserve_buffers` 的成败一起记，切失败就留下零，而不是还以为上次的等步长持有。`media_list_key_t` 则把一份介质清单的随机身份与交换时代号放在一起；环式队列据它认自己文件表和当前清单是否一致，阻塞实现不必把描述符真正送进内核，也同样可以使用这套协调。最重要的区别是：`io_request_t` 不知道地址，缓冲编号不是入队就永久独一无二；`io_completion_t` 也不必携带总长度，调用方本来就知道当时请求要了多少，回执只给传输数和失败位置。借用后的读份额与归还顺序，正是这些编号能被反复使用的条件。

<figure class="wiki-viz" data-viz="usearch-f61-arch-layers" data-kind="arch-layers" data-title="上层借同一个队列接口，下层替换设备怎样被驱动"></figure>

## 怎么实现的

### 概念约束先固定调用形状

`an_io_queue` 用 `requires` 检查六个操作：`reserve`、`register_media`、`enqueue_read`、`submit` 返回 `status_t`，`poll_completions` 返回计数，`buffer` 返回可修改的 `std::byte*`；这些操作都不抛异常。这里的“统一接口”没有虚表，也没有一套强制相同的内部状态，而是把方法名字和返回类型写成约束。`io_queue_variant` 的每个包装函数只做一次访问转发，不把请求重编码成自己的格式。不同后端可以保存不同类型的状态，只要出手的形状一样。给新队列交付前要满足这两层，光有名字相同不够。

### 默认表按编译能力拼，而不是运行时窥探

`c/usearch/types.h` 给 io_uring、Linux AIO 和 Windows I/O Rings 设平台开关：Linux 默认编 io_uring，Linux AIO 还看 `<linux/aio_abi.h>`；Windows I/O Rings 看 `<ioringapi.h>`；SPDK 默认是零，由构建显式打开。平台不符却打开开关会在头文件直接编译失败。`default_io_queue` 只在编译成功时将这些类加入候选：顺序是 NVMe 直通、普通 io_uring、Linux AIO、SPDK、Windows I/O Rings、阻塞。SPDK 位于 Windows 项之前是源文件实际次序；真正自动模式又把它和 NVMe 直通排除。所以“支持开机就会选中”与“在集合里可以点名”不是同一个表，不能只拿枚举顺序当能力判断。

<figure class="wiki-viz" data-viz="usearch-f61-matrix-grid" data-kind="matrix-grid" data-title="编译开关决定队列是否存在，设备细节决定能否打开"></figure>

### open_ 只选一层，只有自动模式才继续

`io_queue_variant::open` 调递归的 `open_<0>`。`opens_` 在点名的运输工具上只接受完全相等；自动模式则接受除两种 NVMe 专用队列外的内核文件队列。先过这一步，才给 variant 的当前槽重新安置一个队列并传 `config`。结果若是 `io_k` 且配置是自动，递归到下一个候选；其他失败立即返回。因此零深度是 `invalid_argument_k` 而不是继续试；点名 `linux_spdk_k` 时不会去找阻塞读代替。集合耗尽返回 `unsupported_k`；内存不足等其他返回同样保留。调用方若最终拿到成功，可读 `transport()` 查是哪支打开，而不是猜实际做了哪个系统调用。

### 线程决定共享单位，不是队列集合决定

`nvme_executor` 组合了 `ram_executor` 的线程池、各有暂存区和一次调用独占的 `claim_t`。`acquire` 在自己每个线程上分配队列并调用 `open_queue_`，这样单发布者的 ring 看到的是拥有它的那一线程。自动模式在零号线程先定，再把选出的运输工具用于其他线程；注释和实现都防止一半线程走 ring、一半回落到阻塞。`grow_queue_depth_to` 只增不减，且要求没有在途请求；扩容先把全部队列关掉，再全体打开，因为环与固定内存共同消耗 memlock 限额。若重开失败，保留深度记为零，不要向后续调用报一个没完整兑现的上限。

### 指令先排队，提交才是跨界动作

现有执行器把一整批读填入每个队列。上游 `nvme_walks.hpp` 先以 `nvme_covering_read` 生成块对齐请求，再把 `io_request_t` 按缓冲编号编入队列。`enqueue_read` 通常检查容量、已登记介质和能由有符号回执报出的最大长度，然后存下控制描述。SPDK 队列明显不同：它的 `enqueue_read` 已在 `spdk_nvme_ns_cmd_read` 下发命令，`submit` 主要处理完成。io_uring 也需承认真实要求：请求先写入提交区域，并不意味着设备已开始读。理解统一的六个阶段时，不能把名字“入队”错当成对所有后端都没有副作用的写入。

### submit 有两种等待，而回执总能分批取

`io_wait_t::nonblocking_k` 要求提交后不睡眠；`blocking_k` 允许等至少一条完成，但若此时没有任何在途读就不必等。AIO 用 `io_getevents` 的 minimum 只在一项上区分睡眠，然后再收集已经返回的事件；io_uring 在进入提交路径时区分等待并收回环头，可以一次返回多个 CQE，但账号不对说“全部”。阻塞实现的 `submit(io_wait_t)` 不读这个参数，循环调用原生读，读完所有已接纳项，符合“没有在途项就不必等”的最低要求。poll 的结果长度由调用方 `std::span` 定，收多少由实现决定。对 AIO、io_uring 和 Windows 来说，仍在设备或内核中工作的请求可能没进回执数组；因此空 poll 不等于已经无事。

### 不把缓冲地址写进请求，靠登记去找

环式实现把缓冲编号放进提交项，内核看到的是原生地址或偏移。Windows 队列在 `reserve` 内存重分配时重新登记整个区域，编号选择通过 `buffer` 算到基址；`request_contexts_` 保留原凭据。Linux 环以固定缓冲和文件表减少登记；已登记文件表可用清单的 `media_list_key_t` 复认，避免同一表重复送内核。`nvme_executor::register_media` 对所有线程转发。换介质清单时执行器可以留着上一份清单打开的文件；头注释说清其寿命与复用限制。**提交受理凭据和完成回执不是一回事**：受理时返回 `status_t`，表示当时安排请求的状态；业务传输结果还在后面的 `result` 里。

<figure class="wiki-viz" data-viz="usearch-f61-flow-chart" data-kind="flow-chart" data-title="自动模式才逐级试探，点名的运输方式直接给出成败"></figure>

### 同一个字节读，三种延迟账

阻塞版在一次 `submit` 内将已接纳项顺序执行，线程要等原生调用，入队不会提前拉取。并行由多个线程、多条队列构造，而不是这一条队列神奇地变成并发。io_uring 与 I/O Rings 不必在每一次提交上挂住已有工作，但一个队列仍可能暂时看不到完成。Linux 原生 AIO 在系统调用上提交和回收，接口类似，并不等于 io_uring 的注册文件或固定缓冲能力。用户态 SPDK 把 NVMe 命令交给自己的请求完成路径，仍必须遵守块对齐和传送结果约定，不能把它当绕过所有介质语义的捷径。文件是否真的用无缓冲读，由介质路径决定；`config` 不能替它消除操作系统缓存。

### 深度是上限，不是同时干活的数量

各实现容量安排不同。阻塞版用 `pending_.size() + completions_.size() == queue_depth_` 拒绝接纳，一个请求从进入到被 poll 出来一直占一个位置；AIO 把待提交、在飞、已收却未领的回执一起算；SPDK 队列直接数 `outstanding_`，这个计数在回执被领走后下降。三者的共同承诺是“从接纳到被取走，总数有界”，但不是每时每刻恰好有同样多设备操作实在执行。回执数组容量满时 poll 可能返回得比实际完成少，不要据此把还没有写的槽当结果。游走以有限的回执循环收走自己的请求，遵守借出与归还协议，才能安全重切暂存。

### 错误收尾也是后端的责任

`submit` 的 `status_t` 失败可以伴随整条队列进入错误收尾。AIO 销毁上下文后尝试重新建立上下文；若重建不成，后续读会失败，而不制造“有空间可以继续”。io_uring 的 `abandon_` 收掉尚未抽完的工作后再释放，Windows 提交失败时也会排空环再丢弃，避免线程以为请求不存在而重用还在写的缓冲。单读失败可以只是 `io_completion_t.result` 为负，调度与更高层据此识别。不要只在 `submit` 上检查错误，也不要从单个错误回执推断所有队列永久不可用；队列状态、轮询回执和调用方策略各有位置。

### 单支队列的零开销与集合的迭代代价

`any_io_queue` 的一支情况消除一层 `std::visit`，但不会改变被选队列是否内部循环。`io_queue_variant` 构造默认在索引零处放置一个成员，打开时再改变当前索引；这不是所选队列的永久硬件身份。一次调用成功后才把打开配置里的运输类别更新为实际输出，后续扩深度从这里延续，不能拿最初请求的自动值当结果。变体本身是在编译期声明已知除集，不是把新文件系统、压缩或加密格式塞进来的扩展点。

## 一次操作里数据怎么变

一次普通异步读，先由 `reserve` 划出对齐区，编号零对应一个零偏移的缓冲。`register_media` 给介质对象编号，队列保存描述符或者它的注册表。`enqueue_read` 把偏移、长度、介质和缓冲编号放入请求：此时只改变待提交或驱动侧在飞记录，用户缓冲还没有被数据覆盖。`submit(nonblocking_k)` 把该批请求交出去，可能同时带回已完成的回执，也可能失败返回；成功返回本身并不给这次传输的字节数。调用方读取 `poll_completions` 返回的每一条，确认 `buffer` 和 `context`，再以 `buffer(id)` 取字节。只有该请求已有完成回执，这一缓冲才可以重写、释放或换作别用。此时设备队列的在途账减回，调用方可以立即给下一个请求接着使用。

现在把实现换为阻塞版，开头一样调用同一个 `enqueue_read`，但数据并未到缓冲，只进 `pending_`。到 `submit(nonblocking_k)` 仍会顺序调 `read_native_file` 并已把每个完成叠到 `completions_`；这个“非阻塞”模式阻止不了原生读本身挂住线程，只是让队列不另外睡一轮等回执。随后 poll 只把已经有的回执交给调用方，并腾出容量。它适合统一调用代码，不适合用这一模式冒充零延迟并行。再换成异步版，缓冲归还总发生在成功回收回执之后；用更高并发收入，需要更多暂存和在途槽位，这些都由上层在多份队列和同一线程的工作安排中付账。

若把同一个缓冲交给的另一笔读得到完成，而前一笔还没有回执，就出现了交叠覆盖：就算两次都成功，上层也不能知道最后读到的是哪次内容。队列并不替调用方追踪业务还剩几跳待读；所以“这条读成功”不是唯一的回收理由，“这个缓冲的所有在途读已结束”才是。批量查询中，多行同时有暂存，一条回执往往只腾出一个编号；若一直无人取走早已完成的回执，库会占满深度、enqueue 返回溢出。空闲的线程仍需按回调流程推进轮询，把内存名额换回来。换成跳页式或内联页缓存也不能改变借用协议，因为它只在缓冲内改字节，不改变缓冲仍然借给设备这一事实。

<figure class="wiki-viz" data-viz="usearch-f61-state-diff" data-kind="state-diff" data-title="阻塞版顺序读入回执队列，异步版让设备先干活"></figure>

## 关键取舍

| 选择 | 得到的性质 | 付的代价 |
|---|---|---|
| 变体转发 + 约束 | 每层保持自己的资源模型，调用处共用名字 | 一套编译出的设备路径增加代码分支和类型检查 |
| 请求只编缓冲编号 | 可拷贝请求与固定登记缓冲接得上 | 在途期间不能重切、重分配该区 |
| 自动只收内核队列 | 禁止容器、旧系统时还能读到文件 | 不自动启用特权通道；点名专用路径不帮你回退 |
| 一个线程一份队列 | ring 的提交线程清楚、没有跨线程抢占 | 深度和缓冲按线程复制，不是全局池 |
| 每次可重算形状 | 不为一个特殊批永久吞着内存 | 增长环与登记要额外关闭/重开，分配要有正确寿命 |

推荐把队列适配器限定在真正与设备交互的边界。把查询缓存、图邻接数组、算子调度一起泛化进来，会让平台分支污染上层。也不建议为了让阻塞读放进去而新写一条无用的异步通道；它可以是自动模式最后的客观兜底，但调用方应知道自己是否在用几条并发线程补偿它。

## 边界与常见误解

- **“四种接口就能在所有 Unix 上无缝切换。”** 四种是清单标题的概括；源码已有更多具体实现：Linux AIO、io_uring 对文件与命名空间直通是分开的队列，另有用户态 SPDK；Windows 的 I/O Rings 单独一个；阻塞版共用一套 POSIX/Windows 原生读实现。平台与 SDK 决定能不能编，内核版本、宿主允许的 setup 和块设备对齐决定能不能打开。
- **“自动会选最快的，也一定选 io_uring。”** 默认是内核队列中首个允许的候选，能否初始化决定结果。显式给 `linux_spdk_k` 时驱动没有环境可能返回 `uninitialized_k`，自动没有 SDK 的全部设备队列仍可打开阻塞读。程序需调查日志或 `transport()` 确认实际结果，不能只从编出来推速度。
- **“异步队列保证主机不等待。”** `io_wait_t` 的 nonblocking 不是禁止内核在 `submit` 内推进完成，也不是保证有完成立即可见。阻塞实现故意在 `submit` 等完；其他实现仍可能有必要的驱动处理、注册和队列改大的成本。同时，`blocking_k` 是等待至少一个回执的选项，没保证等到全部已发请求。
- **“有 `submit` 失败就等于所有在飞缓冲可以立刻复用。”** 要看具体队列的失败收尾和协议。错误可能清空或排空全部工作，也可能只让当前读返回负值；游走与执行器以完成回收作为一般归还凭据，不能从传出状态码跳过归还义务。
- **“登记了固定缓冲，换个运输工具就自动好用。”** SPDK 与文件队列有各自的介质类型和登记要求；Windows 注册的是自己的区域和偏移，也不代表与 Linux SQE 通用。配置有共用的名字，能力并非在所有设备上被完整模拟。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `include/usearch/utilities/nvme_device.hpp` | `io_request_t` / `io_completion_t` / `io_queue_config_t` / `io_wait_t` | 请求、完成、配置和等待语义 |
| `include/usearch/utilities/nvme_device.hpp` | `an_io_queue` / `io_queue_variant` / `any_io_queue` / `open_` | 约束、可编译候选的转发与自动选择 |
| `include/usearch/utilities/nvme_device.hpp` | `blocking_files_queue` / `linux_aio_files_queue` / `windows_ioring_files_queue` / `linux_spdk_queue` | 入队、提交、回执与失败收尾 |
| `include/usearch/utilities/nvme_device.hpp` | `default_io_queue` / `nvme_executor` / `grow_queue_depth_to` | 默认集合、每线程队列和扩深度 |
| `c/usearch/types.h` | `USEARCH_WITH_LINUX_URING` / `USEARCH_WITH_LINUX_AIO` / `USEARCH_WITH_WINDOWS_IORING` / `USEARCH_WITH_LINUX_SPDK` | 平台设施开关 |

## 参考

- [USearch](https://github.com/unum-cloud/usearch)：`nvme_device.hpp` 的队列约束与各运输实现；平台开关在 `types.h`。文中对清单的纠偏以这两个文件为准。
- [io_uring 手册](https://man7.org/linux/man-pages/man2/io_uring_enter.2.html)、[Linux AIO 手册](https://man7.org/linux/man-pages/man2/io_submit.2.html)、[Windows I/O Rings](https://learn.microsoft.com/windows/win32/api/ioringapi/)、[SPDK NVMe](https://spdk.io/doc/nvme.html)。
- 关联页：[f60 nvme_index](f60-nvme-index.md) 请求从哪来；[f62 存储游走](f62-storage-walk.md) 发请求与收完成的循环。

## 与主核 / AI 的关系

在主核里，介质之间的差异通常被池、描述符和等待事件隔开，上层只处理页或块；这里的队列集合是同一种边界：把系统接口与设备语义压下，上层保留自己的访问模式。对 AI 检索，能用同一批图读请求跑在内核文件、原生设备或用户态驱动上，才能把同一份只读快照部署到不同服务器而不改变召回过程。不要让上层用 `poll_completions` 返回值统计 QPS 或假设队列有共同硬件频率；它只报告本次取走的完成。真正比较两条部署路径，应在固定图的块大小、查询批和队列深度下测等待、吞吐与回收成本，而不要把编出的可选项数量当成性能承诺。
