---
project: usearch
feature: c-abi-contract
title: C ABI：结构体、状态码与完成模式
page_type: feature
schema_version: 2
refs:
  - path: c/usearch/dense_index.h
    symbols: [usearch_dense_index_t, usearch_dense_init_ram_t, usearch_dense_insert_t, usearch_dense_search_t]
  - path: c/usearch/types.h
    symbols: [usearch_status_t, usearch_outcome_t, usearch_completion_t, usearch_outcome_wait, usearch_outcome_status, usearch_executor_t, usearch_arena_t]
  - path: src/lib.hpp
    symbols: [submitted, propagate_pending, propagate_error, end_call, outcome_verbs_t, host_outcome_verbs]
  - path: src/dense_index.cuh
    symbols: [usearch_dense_init_ram, usearch_dense_search]
  - path: python/dense_index.c
    symbols: [DenseIndex_search]
  - path: python/types.c
    symbols: [usearch_py_call_finish, usearch_py_raise_on_outcome, usearch_py_call_open]
  - path: rust/types.rs
    symbols: [Deferred, check, Status]
  - path: javascript/dense_index.c
    symbols: [usearch_js_index_search]
---

# C ABI：结构体、状态码与完成模式

## 先讲个场景

同一个检索引擎需要出现在 Python 服务、Rust 数据管线、Go 在线网关以及浏览器打包的本地工具中。若各语言直接移植图遍历、分片、内核选择与内存管理，同一个语义缺陷就可能要在十几种语言中反复修。团队因此把共享层固定为一组 C 类型和函数。调用方准备一个按动词命名的结构体，把索引句柄、内存域、参数和输出位置填进去；返回值不是搜索命中，而是由调用方给的 `usearch_outcome_t` 对象承载。真正的命中键与分数还是 C 类型，由绑定层再包装成列表、元组、数组视图或异常。此路径不需要 C++ 编译器来调用，但实现库仍需 C++ 引擎来构建。下面落到当前仓的 C99 头、库内提交门和 Python／Rust／JavaScript 适配器，说明“多语言复用”具体是哪一层复用，而不是假定所有绑定今天是同一条源码路径。

## 一句话职责

C ABI 用不透明句柄保存状态，用每次调用的结构体描述输入、输出与选项，用 `usearch_outcome_t` 报告最终状态和静态说明。函数族主要负责提交、执行与完成，不把图计算和语言层异常逻辑放在公共函数签名里。

## 机制是什么

### 句柄不能当 C++ 类指针直接拆

`usearch_dense_index_t` 是指向 `usearch_dense_index_handle_t` 的不透明指针；executor、arena、plan、cursor 和搜索流同理。外部只认识公开 C 类型，句柄内部是哪一种驻留、带哪些模板参数由库内选择。复制一个句柄值只是复制地址，不是创建两个索引；对同一对象做不同销毁、重开或覆盖，不能在未满足生命周期时想当然。语言封装把句柄藏在对象背后，但释放后还保存旧指针值仍会出问题。

### 动词用结构体，名称查找用位置参数

`c/usearch/types.h` 的 Verbs 注释给出一致顺序：头、executor、outcome、completion，然后输入、输出、arena、旋钮、progress 与 telemetry。查询入口 `usearch_dense_search_t` 中 `index`、`executor`、`outcome`、`completion` 在开头，输入是 `count` 与 `queries`，输出是 `matches` 指向的视图和 `arena`，随后包括 `wanted`、`expansion_factor`、`traversal`、`predicate`、`hints`、`progress`、`stats`。空指针、零值常表示省略或缺省，缺失字段用指定初始化保持零值。结构体**没有公共 size 或 version 字段**；注释约定只作源码兼容增长，成员增减需要提主版本，没有拿字段拓展换取未知旧库安全处理的通用机制。

### 结果的对象与内存的归属分开

`usearch_rows_view_t` 以 `data`、`stride`、`columns`、`scalar` 描述批次，输入的行数为调用的 `count`，`stride == 0` 可重复首行；输出由引擎向 arena 写入，并回报打包的形状。`usearch_matches_view_t` 则是 arena 里的指向 `keys`、`scores`、`counts` 和 `columns` 的快照。一个字面返回的指针不能自动变成独立拥有所有数据，修改输入缓冲也不能被误认为改写了索引载荷。每条规范分别管索引的放置、线程的暂存以及本次调用的结果，且指针指向的对象必须活到相应完成阶段。

### 完成是任务语义，不只是同步／异步标签

`usearch_completion_t` 只列 blocking（0）和 deferred（1）。`usearch_outcome_t` 有两字段：`status` 和 `message`。`usearch_status_t` 从 0 到 17 有 18 个枚举值；除了成功和延迟中，还包括失败、取消与内部矛盾，不是把每个负数当 OS 的 errno。默认 C 初始化通常零值是 `success_k` 和 blocking，库不能把从未提交的空结构当有效请求；要有有效输出槽，在检查最终状态之前也不能把预置 `success` 当作结果出炉的证明。

## 数据结构长什么样

| C 类型 | 字段结构 | ABI 边界上的意义 |
|---|---|---|
| `usearch_dense_init_ram_t` | `index` 输出指针，`outcome`，`metric`、`quantization`、`dimensions`、`connectivity`、`values_per_key`、`ram` | 构造动词不用传入一个已建索引；零值部分由实现推导，呈现的几何与标量须由构建决定 |
| `usearch_dense_search_t` | 首部四个公共字段；查询 `count`、`queries`；结果位置 `matches`、`arena`；后部 `wanted`、`expansion_factor`、`traversal`、`predicate`、`hints`、`progress`、`stats` | 同一个形状给阻塞与延迟传参；`predicate` 是带回调与 `state` 的复合值，`hints` 是指向视图的指针 |
| `usearch_rows_view_t`／`usearch_keys_view_t` | 行视图：`data`、字节 `stride`、元素 `columns`、`scalar`；键视图：`data` 与 `stride` | 借用的数据是普通 C 指针；变宽和零 stride 仅按字段定义，不代表每行是独立分配的对象 |
| `usearch_outcome_t` | `status` 枚举、`message` 字符指针 | 是每个调用者自己拿到的结果槽；失败可附固定文本，成功对应空消息；它不是 C++ 异常对象 |
| `usearch_progress_t` | `callback`、`state`、`steps` | 同一份请求可以关联全局取消和观察；回调的完成次数不同于可观察到的分片／线程执行调度 |
| `usearch_executor_t`／`usearch_arena_t` | 不透明句柄 | 执行器的域决定暂存与设备运行，arena 决定缩放结果的放置与回收；不把二者视作同一种 owned buffer |

`usearch_status_t` 的 18 个成员顺序是：`success`、`deferred`、`out_of_memory`、`shape_mismatch`、`unsupported_layout`、`unknown_kind`、`read_only`、`io`、`device`、`malformed`、`internal`、`overflow`、`uninitialized`、`config_mismatch`、`contended`、`cancelled`、`unsupported`、`invalid_argument`，均带 `usearch_status_` 前缀和 `_k` 后缀。它们的语义由类型头定义，方法注释补充本动词可能出现哪些状态；库函数不是为每次失败都提供一套百变错误字符串。`usearch_status_name` 给出枚举名字，`usearch_status_from_name` 用带长度的 `usearch_bytes_view_t` 做反向检查，不以 C `char*` 隐式结束符为准。

`usearch_dense_search_t` 的各指针可以指向不同的内存域：`stats` 是本次调用的固定大小遥测位置，可置空；`matches` 一般是输出片段的目标地址，初值为空且成功后才写入视图；`progress` 可带调用方状态并可能从多个线程调用；`predicate` 的回调独立于进度返回。结构 A 按值传给动词，但字段 A 内的普通指针仍指向调用方准备的内存；改变 `count`、`queries.columns` 或标量标签，不会改文件、句柄存储或缓冲内存。动词设计把“调用者给的形状”与“记录下来的查询批次”分开，便于语言层使用同一批转换方法，同时把验证的责任留在恰当入口。C 动词返回之后对这些结构的地址保持多久，要看 `completion` 与提交的语言实现，不能把 C 的局部参数对象当成永远可修改的全局请求表。额外的 `usearch_arena_init_t` 也是命名动词的参数结构体：它把 arena 建在 executor 的计算域，并用同样的 `outcome` 报创建失败。读者不能拿 C++ 类的出错／成功返回值推断 C 形式的返回值，这里应沿相应的输出字段和 `completion` 读完成语义。

一个 batch 的逻辑形状也被固定。`usearch_dense_search_t::count` 是查询条数；`wanted` 是每条想取得的邻居上限。库把能取回的每个查询的键／距离整齐放于 arena，另给每行真实个数；`columns` 可能小于 `wanted`。score 语义按动词而定，最近邻搜索与线性代数乘积并非同一数值单位。也因为这个边界，绑定层不能只把 `matches->keys` 当成普通定长队列，需要读 `counts[i]` 再解码对应键，并把未写的位置排除在结果外。二进制状态一致、输出行数与分配预算一致，是消费端拿到合法视图的前提。

## 怎么实现的

### 共享入口：C++ 编译器把 C 头编译成库

`c/README.md` 说明调用端拥有 C99 编译器即可，库需 C++23 工具链；总头 `usearch.h` 同时包含 `types.h`、`dense_index.h`、`sequence_index.h`、`shapes_index.h`、`geospatial_index.h`。`src/dense_index.cpp` 很短，核心是包含 `src/dense_index.cuh` 的转换单位；`src/dense_index.cuh` 的 `USEARCH_EXPORT void usearch_dense_search(...)` 在库内把 ABI 调用变成对具体驻留搜索的调用。统一导出的签名没有模板类型参数，因此不必把 C++ 的类名字、模板实例或标准库容器作为 C 调用者必须实现的 ABI；虽然受支持构建的实现在内部使用大量模板，调用者只需准备公开的 C 结构体。符号的可见性和平台链接方式由这一相同宏收敛。语言层可以做额外的数组转换、错误映射与结果物化，不能因此推断整个索引算法在每一种语言都被重写；这属于共享二进制接口，而不是要求不同语言编译出的 C++ ABI 可以互换。`USEARCH_EXPORT` 在 Windows 分享库由 `USEARCH_EXPORTING`／`USEARCH_SHARED` 分别标导出或导入，在 GCC／Clang 可将符号保留为默认可见。添加一个语言适配器可以调用相同库，不必重现不同指令集下走图算法。

详见 `usearch_dense_insert_t` 与 `usearch_dense_init_ram` 等构造，不把一次调用的输入数量和批量查询混成一个全局参数。

对输入与设备的合法配置，`retry` 不能代替正确尺寸，只应在系统契约允许的同一次提交被拒的场合使用。

### 更高层的调用与硬件能力各有入口

语言适配器不是把 C 字段自动填成安全对象。`python/lib.h` 的 `usearch_py_call_t` 另有答案构造、arena 原对象、世代和 held 引用，JavaScript 的 N-API 包装也保留相似的输出与句柄登记。需要额外选项时才走进阶动词；例如 `usearch_dense_search_t` 内的 `stats` 是可选遥测，`hints` 可以省略，设置这些指针不使搜索从一个老实况变为另一个格式。`usearch_dense_dtypes_compiled` 返回版本编译能力；用库内 API 检验时不要用同一项测试的语义错误推断它一定由编译缺失造成。设备运行时、可分配量、请求选项是否驻留支持与数据几何是否一致，是检查不同关系的层。

### 退出与收束：完成一个动词不等于取消更早调用

正常 deferred 路径的工作体返回时，`end_call` 递降增高的计数并归还 claim，随后才发布最终状态；这与语言线程的“排队、开始、任务函数返回”并非同一个时间点。即使某工作体本身调用另一个同步内核或启用了后半段，C 调用者也只能从 `outcome` 的 final 判断全套动作是否完成。对外调用者还须在之后用 `usearch_executor_drain` 等专用收束，或用明确的 wait 保证所需行为；发布成功不把试图提前删除 executor 的危险行为合法化。`contended_k` 也不是损坏：不同的调用配置和适当的重试、调度选择，能分开资源忙与参数错。

如果这次工作体在 final 前失败，失败由结果槽携带而不是使所有等待者无限停在待决上；无论状态如何，调用者只能在终态下认作已回收。回调、进度、生命周期与结果位置都通过同一个 ABI 结构可见，使 Python、Rust、Go 等语言可以把错误按自己的习惯携带，但不能因此误以为各语言会在异常展开时替 C 释放输入。

### 一次 C 门：先填延后状态，再由封装提交

`submitted<verb_>` 位于 `src/lib.hpp`，是延迟调用及阻塞调用共用的第一段。参数没有 executor，或在 executor 的工作体内已经重入同一动词时，走调用方现场执行路径。有 executor 时先用 `take_claim` 独占它；已经持有者立即得到 `contended_k` 而不是排队。它还查 arena 与命名对象的当前占用，然后等前一条委派调用尾段，设置当前调用的 outcome、进度计数与已持有引用。`propagate_pending` 在真正计算前写 `deferred_k`，避免计算过快结束反而被一次较晚的 pending 写覆盖。

在默认 blocking 或被调用线程可以立即收拢的情况下，`verb_` 在当前栈调用，`end_call` 收尾。在 deferred 且为 caller-exclusive executor 时，`arguments_type_& copy` 把这个结构体复制进 `held_call_t` 的 variant，向线程零（以及其分叉工作）委派；线程执行副本、写记录、结束时再释放。所有权的定义是：复制的是**结构体字段**，它指向的缓冲、索引和 arena 仍归调用者，必须等到最终状态才可释放或修改。对于 caller-inclusive RAM、非委托的单线程池以及 VRAM 路径，deferred 可以当场同步执行到 final；这里没有写进一个硬件无关的“延迟永远马上返回且在后台跑”的契约。

### 两个结束路径：body 在何处结束，状态只在哪里发布

C API 动词通常返回 `void`。调用体先保存一个可靠的 `call_outcome_t`，完成阶段 `end_call` 依次减少命名调用计数、清理调用参数标记、释放 claim，用 `propagate_error` 写说明，再以 release 发布最终状态。`propagate_error` 成功时 `message` 置空，否则优先使用引擎的规则字样，没有则选 `usearch_status_name`。固定说明是字符串字面量或静态名字，不投递可让调用者随意 `free` 的动态字符串。

outcome 装载/轮询通过 `host_outcome_verbs` 查 CPU class 选出的那行函数表。普通读取用 acquire 的 `usearch_outcome_status`；`usearch_outcome_wait` 在 `deferred_k` 上调用相应的等待器，等到非待决再看其 status。WebAssembly 的等待器与普通地址监视的实现条件并不相同；代码以运行时目标选择，调用者只使用 C 的两个入口。查 `outcome->status` 的普通非原子字段只适合没有并发读写时；跨线程检查最终状态应走观察 API，避免语言不支持对异语言内存做原子 load 而猜测。

### Python 的接收器选择 completion，结构体由一层转译

`python/lib.h` 的 `usearch_py_receiver_t` 把 `origin`／`index` 对象、executor 和 `completion` 绑定在一起。`usearch_py_receiver_from_object` 按 `DeferredOnType` 选择 deferred，`On` 给它建 blocking 的 executor 绑带；一般索引在自己的调用线程直接运行。`python/dense_index.c` 的 `DenseIndex_search` 从参数造查询矩阵、谓词、进展回调与目标，再以聚合初始化填 `usearch_dense_search_t`，把具体键／数组类型解码交给库，`Py_BEGIN_ALLOW_THREADS` 围住 C 提交，之后交给 `usearch_py_call_finish` 决定直接解码结果或返回 `Deferred`。许多对入参的检查先由 Python 层做，因此 Python 定义抛的异常和实际跨 ABI 位置不一定一一对应；在本版本，它用 `status_errors` 按 C 状态选择异常类，例如 `OutOfMemoryError` 还有 `MemoryError` 基类，`.status` 保存枚举。

`usearch_py_call_open` 在 deferred 时把 `usearch_py_call_t` 放于 Python `Deferred` 对象内，而不是短命栈上；阻塞情况下就用栈对象。它持有 arena、缓冲、索引、executor 与原对象，直到状态 final；`deferred_answer` 让一条线程读 C 结果、构造 Python 答案并缓存，再允许多次读取或重抛。该解释器层也保留了 `status` 的轻量检查、`wait()` 的线程阻塞和协程 await，所以绑定不会为了模拟异步而给每个索引再创建一套不同的 C ABI。

### Rust 是当前手写的 C 类型镜像，不是编译期整库绑定

`rust/dense_index.rs` 中已经有 `#[repr(C)]` 的 `usearch_dense_search_t` 与 `extern "C"` 声明，`DenseVerbs::arguments` 填同一个字段形状；`rust/types.rs` 定义 `Status`、`Deferred` 与 `check(outcome)`。`Deferred` 中的 C 调用槽和 `Verb` 放在 `UnsafeCell` 中，状态分为 `Unsubmitted`／`Submitted`／`Answered`，提交时把参数结构与延后完成值写进被固定的位置；result 转换保留最终状态和消息；绑定在状态仍为 `Deferred` 时阻止把它当作成功。Rust 安全层需要防止请求已经被库读、但 Rust 栈已搬走或输入提前 drop，不能把 C 的“结构体复制了”误解为 Rust 引用的 data 不再需要被固定。这里的引用生命周期和特定字段指针，是语言层封装自己承担的责任。

### JavaScript 同样调用 N-API 原生模块，C 字段仍然存在

`javascript/dense_index.c` 的 `usearch_js_index_search` 读取 `executor` 与 completion，建 C 搜索结构，给 `search.queries`、`wanted`、`expansion_factor`、`traversal`、`stats` 等位置赋值，再调用 `usearch_dense_search`。TypeScript 的 `Deferred` 包装从 `status()` 开始轮询，先经过 `setImmediate`，下一阶段约一毫秒定时器，再在 final 时处理结果；`wait()` 是另一个可能卡住事件线程的选择。C++ SDK 在 `cpp/usearch/types.hpp` 以 `deferred` 对象封装结果槽和输出对象，析构 `usearch_outcome_wait`；其 `resubmit` 在重写同一槽前等待旧调用结束，某些析构行为不应被复制到 C 的其他资源。这些都是各语言自己选择的完成工具，C 接口只提供统一的 `outcome` 和 executor。

### 从状态码回到语言错误，不要丢掉身份

C 层把资源、输入、设备、数据表示与执行器争用的失败区分为状态，语言层还可以先用同一语义词拒绝入参。Python `status_errors` 有逐状态专属类，异常 `.status` 支持区分 `ContendedError` 和 `InvalidArgumentError`；JavaScript 的 `USearchError.code`、Rust `Error::status` 与 Go 的错误／状态接口也保留故障身份。把它们全部压缩为一个字符串，会让重试 `contended_k` 与重建文件 `malformed_k` 混为一类；不是所有失败的恢复策略相同。`cancelled_k` 应和明确进度取消联系起来，内部缺陷的 `internal_k` 也不是另一条可以靠加参数消除的普通争用。某些枚举能出现在库外；一个绑定可能在调用前产生相同语义的状态，不能因为当前实现某条分支未返回它，就断言该码不可能从整套项目来。

### 两个辅助接口：词表和编译能力

`usearch_status_from_name` 是带长度返回值的解析接口；`usearch_status_name` 提供可读拼写。其他类型也有名字映射，比如密集度量化由 `usearch_dense_dtypes_compiled` 的位掩码报告，供驱动或语言中先检查支持性。`USEARCH_BUILD_STUB` 可编译一个同名的暴力检索替身，`c/README.md` 明确它不是完整能力表：默认真实构建裁剪掉标量和模态时，仍须按能力接口与每动词文档区分“本构建没有”和“本调用请求非法”。库调用的兼容性与某功能的可选支持是两个独立维度。

### 一次搜索怎样落回语言的结果物

C dense search 先检查 expansion factor 和 queries 的列形状，将提示、谓词及进展控制等转成内部类型。`submitted` 之后，具体动词用 arena 分配 `counts`、键和分数，按可用驻留调度分块并填写输出对象；空查询数、零 wanted 或空索引可能无需真的走图，但最终的 `matches` 和状态仍由其成功分支约定。语言一侧只有在 final 后、错误为空时才把结果对象交回，并且其视图寿命受 arena 复用影响。Python 的 `Deferred` 或 JavaScript `CompiledDeferred` 若是提前丢，也须在库完成之前保留相关内存引用；`FinalizationRegistry` 不是对 C 内存的生命周期检查。语言工具能等待不等于被释放的内存会再等回。

最终状态已公布，仍需清楚库在当前调用退回后才预留给稍后的同步操作，并非回滚。

### 从声明走向可链接的调用

库 C API 的版本宏 `USEARCH_VERSION_MAJOR`／`USEARCH_VERSION_MINOR`／`USEARCH_VERSION_PATCH` 在 `types.h` 给出，源码校验是 ABI 库自身的版本，不等同于把每一种语言包版本用作类型契约。在 `c/README.md` 中，`USEARCH_BUILD_LIBRARIES` 生成静态与共享库，`USEARCH_INSTALL` 还可带 C++ 包装、CMake 包及 pkg-config 文件；`c/usearch/usearch.h` 到全部头，调用方应从有版本的包名与链接选项导入，不靠文件名猜静态布局。正式二进制、提前编译增加的量化特性、以及 `USEARCH_BUILD_STUB` 的替身，由 `usearch_dense_dtypes_compiled` 及各模态编译查询辨认。

## 一次操作里数据怎么变

先在 C 调用方的栈上放零初始化 outcomes 和参数结构体。索引已初始化并完成预留，executor 中有可用线程，arena 由其创建、且不指向待复算的输入区域。搜索将 `index`、`executor`、`outcome`、`count`、`queries`、`matches`、`arena`、`wanted` 填好，剩余不需要的字段保持零值。`usearch_dense_search` 收到结构体地址。库认识的结构体首部字段内有完成方式与一个 outcome 指针。函数开始时不立即把调用方看到的 `outcome.status` 当 final，若已经进入可提交段，会先写 `deferred_k`，清空上一轮的 message。

若选 blocking，调用提交路径等当前占有者空出 executor，掌管所给的 arena，生成回溯结果对象，再使实际搜索体完成。它的输入仍必须保持有效过本次函数执行；如果这个搜索走 VRAM，该动词仍可能为了等待 DMA 而阻塞主机，不能仅因函数是同步的就断定设备计算不是批量推进的。搜索结束以 release 发布状态和消息，调用方随后检查状态后才读例如 `matches->keys`。输出指针的 arena 已登记为写入源；下一次占用它可能清掉旧视图的地址与数据，不论旧数值是否碰巧相同。

若选 deferred 并具备委派条件，则在调用提交后可能立刻走回语言，outcome 已经是 `deferred_k` 的“尚不可当结果用”标记。`held_call_t` 持有参数复制和引用计数，工作体在 executor 线程运行；新的一次操作如果尝试占用同一个 executor，会看到 `contended_k` 而不是被悄悄排在这条后面。语言层 `Deferred.status` 可观察到待决；等待只负责等最终写入，不替工作线程运行计算。不同的 executor 可以各自持有一条挂起的调用，调用者用状态轮询进行轮转。等最终状态为 `success` 后再按正确 stride、标量和长度解结果；若为失败或取消，不应拿未完整写的匹配来猜数。

若以 blocking 或就地完成路径返回，观察者可从最终状态直接判断报错或就读结果；若同次 C 调用通过委派返回待决，则在最终状态之前仅能用 result 标志与协议判断它尚未可读。`deferred_k` 在这个 ABI 中明确是唯一非终态；不要把所有非零值都当“仍需等待”，例如资源不足和争用已经结束本次调用，重调时应重新构造结果的目的位置并考虑前次资源的生命周期。外层调度器若并发保留多个任务，要分别给出独立维持有效的调用槽，而不是复用同一个待返回结构。

在生产者已从 C 返回到另一线程的并发场景，outcome 的最终发布和可见性不能由一次随意读 `outcome.status` 给出。`usearch_outcome_status` 的 acquire 与写侧 release 配对，授权调用者读其输出。观测到自己调用的 outcome 从来不是进度回调的正确做法：进度回调还在函数体内，调用在它返回前就不可能因它自身而被发布 final，等待它是等待自己。若回调内又对同一 executor 发起 blocking 调用也很可能观测到争用。不要通过递归等待同一个非重入对象隐藏自己。这些区分防止把 C 接口误写成在任何位置都能 `wait(self)` 的通用任务对象。

<figure class="wiki-viz" data-viz="usearch-f69-layer-map" data-kind="arch-layers" data-title="各语言绑定、C ABI 与模板库之间的层次"></figure>

<figure class="wiki-viz" data-viz="usearch-f69-struct-layout" data-kind="struct-layout" data-title="初始化结构体与查询请求结构体的公共头部与字段布局"></figure>

<figure class="wiki-viz" data-viz="usearch-f69-status-matrix" data-kind="matrix-grid" data-title="十八个 C 状态码与典型失败情形"></figure>

<figure class="wiki-viz" data-viz="usearch-f69-completion-flow" data-kind="flow-chart" data-title="阻塞完成与延后完成的两条返回路径"></figure>

## 关键取舍

“每次都传一个参数结构体”增加准备步骤，但命名结构体容许以后参数位置变化，也不会让几十个参数的顺序在一个多语言影子 ABI 中变成字典键的负担。代价是 C 没有 Rust、Python 那样成熟的借用检查，只有值复制保证，指针存活、不得与输入复用 arena、跨线程只能用观察 API 是调用方的硬约束。`contended_k` 的立即返回让执行器在一时刻有清晰的唯一占用者，调用方要处理重试而不是靠阻塞自动隐藏；真正等待时，可用明确的 wait／drain 或语言层调度。把增长中的输出放入 arena 避免返回数量不定的 malloc 数组，代价是一次成功调用可使之前视图失效，多组结果需要分别的 arena。未来 ABI 增长没有公共 size 字节保护，因此指望它能和旧动态库任意混配并不成立。

## 边界与常见误解

- **“所有返回 void 的 C 函数不报告失败。”** 它们在显式 `usearch_outcome_t*` 的状态和消息中报错。它不是唯一调用的返回值；结果用指针输出，函数自身和完成状态需分开读。
- **“deferred 肯定换到另一线程后马上返回。”** 当前 `submitted` 对其他可即时执行的路径照样到 final；观察 `deferred_k` 才是合法判据。没有 executor 时即使自己填 deferred，也按调用线程最终返回，不是另一个后台执行。
- **“结构体的副本被搬走了，所以输入可以释放。”** 只有结构体字段随提交复制；输入数据、回调状态、arena、句柄所依据对象均需保持。Rust 的 pin、Python 的引用和 JS 的注册对象是具体语言如何保证，不能靠 C 指针复制得到同样保障。
- **“十八个是只有十八种失败的穷尽表。”** 前两个是成功与待决，还剩十六个失败或中断状态。具体调用并不能全数返回，某一状态还可由绑定本地产生；同一个 `cancelled_k` 也没有给出统一的“数据已撤”承诺，需回原动词的取消点与原子性契约。
- **“高层的 async 是 C 层的另一条搜索实现。”** Python 的 `on`／`deferred(on)` 与 C 的 completion 选择相连；C++, JavaScript 的 `Deferred.then` 采用轮询宿主的 Future 友好包装。本页是当前仓的架构，不保证外部十二种语言今天全部打包在同一二进制，也不假定老版本使用的 `usearch_init_options_t`、`usearch_error_t` 等旧接口不能假设仍兼容。

## 源码落点

| 源码路径 | 符号 | 对应职责 |
|---|---|---|
| `c/usearch/types.h` | `usearch_status_t`、`usearch_outcome_t`、`usearch_completion_t`、`usearch_outcome_status`、`usearch_outcome_wait` | 词表、状态槽、完成与观察 API |
| `c/usearch/dense_index.h` | `usearch_dense_index_t`、`usearch_dense_init_ram_t`、`usearch_dense_search_t` | 不透明句柄与参数声明 |
| `src/lib.hpp` | `submitted`、`propagate_pending`、`propagate_error`、`end_call` | 执行器提交、延后参数复制、状态发布与回收 |
| `src/dense_index.cuh` | `usearch_dense_init_ram`、`usearch_dense_search`、`usearch_outcome_status`、`usearch_outcome_wait` | 索引动词与状态入口的导出实现 |
| `python/dense_index.c`、`python/types.c` | `DenseIndex_search`、`usearch_py_call_finish`、`usearch_py_raise_on_outcome` | Python 的调用槽与 C 状态异常化 |
| `rust/types.rs`、`javascript/types.ts` | `Deferred`、`check`、`usearch_js_index_search` | 绑定层保持生命周期并承载结果的例子 |

## 参考

- 本仓 `c/README.md` 与 `c/usearch/types.h` 的 Verbs、Asynchrony、Memory 和 Shapes 节。
- [Golang C ABI 适配器](https://github.com/unum-cloud/usearch/blob/main/golang/shim.c) 与同仓的 Python／Rust／JavaScript 绑定，用来比较跨语言传递回调时谁负责保留引用。
- [USearch 仓库](https://github.com/unum-cloud/usearch) 中的 C Header、C++ SDK 与各语言绑定；以当前树为准，不把这些绑定数量或能力当成所有发行版相同。

## 与主核 / AI 的关系

模型推理的向量索引往往在 Python 内调 GPU 内核、在 Go 处理在线路由、在 Rust 管理文件。ABI 边界上的三个约束直接关系到应用：结果是一个有寿命的视图，错误是一个保留语义的状态，延迟完成不应意味着可以释放输入。它们比实现动态加载的具体语言更稳定，也为遥操作、批处理与远端向量服务提供契约。把这些约束映射为语言异常码、异步等待与内存登记，可以让引擎增强时无需为每个上层重新维护图走法。
