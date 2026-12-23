---
project: usearch
feature: shared-binding-contract
title: 多语言绑定的同一份契约
page_type: feature
schema_version: 2
refs:
  - path: c/usearch/usearch.h
    symbols: [UNUM_USEARCH_H]
  - path: c/usearch/types.h
    symbols: [usearch_bytes_view_t, usearch_key_t]
  - path: c/usearch/dense_index.h
    symbols: [usearch_dense_insert, usearch_dense_search, usearch_dense_index_t]
  - path: src/lib.hpp
    symbols: [outcome_verbs_t, propagate_pending]
  - path: cpp/usearch/usearch.hpp
    symbols: [dense_index_t, geospatial_index_t, shapes_index_t, sequence_index_t]
  - path: rust/lib.rs
    symbols: [DenseIndex, GeospatialIndex, SequenceIndex, ShapesIndex]
  - path: golang/dense_index.go
    symbols: [DenseIndex, DenseIndexOn, DenseIndexDeferredOn, Insert]
  - path: java/cloud/unum/usearch/DenseIndex.java
    symbols: [DenseIndex, insert]
  - path: swift/DenseIndex.swift
    symbols: [DenseIndex, insert]
  - path: zig/usearch.zig
    symbols: [DenseIndex, dense]
  - path: javascript/dense_index.c
    symbols: [usearch_js_index_insert, usearch_js_finish_nothing]
  - path: python/dense_index.c
    symbols: [DenseIndex_insert, usearch_dense_insert]
  - path: python/types.c
    symbols: [receiver_verbs, On_getattro]
  - path: src/CMakeLists.txt
    symbols: [usearch_static]
---

# 多语言绑定的同一份契约

## 先讲个场景

同一团队让 Rust 采集、Python 标注、Java 网关和 C++ 工具检索相同向量。若每种语言各写一套距离和过滤规则，结果差异就很难解释，同一键对应的分数也没有统一说法。USearch 用 C 的命名请求、不透明句柄和状态槽承担共同契约，各语言负责把本地的键、行和错误送过边界。一个引擎因此可被多个应用共用，但每种语言的等待方式、输出寿命和能力范围仍要靠自己的源码说明。初学者容易把“四个名字相同的东西”当成四份自动等价的实现，其实应先分清真实共享的是调用约定，而不是对象布局、运行时或所有行为细节。如果要在同一个服务中同时调用两种语言，还需要分别安排句柄和输出存储的寿命，避免一边的后台调用仍在读取、另一边已经以为用完可以回收。

## 一句话职责

共享层定义键、行、竞技场、状态与动词的二进制调用约定；各语言保存原生对象的归属并翻译输入输出。相同动词尽量绑定到相同 C 入口，但语法、错误通道、暴露范围和完成能力由语言层分别决定。

## 机制是什么

### 从接口头而不是语言分出四套协议

`c/usearch/usearch.h` 将类型、密集、序列、形状、地理五个子接口汇在一起。例如密集模块的 `usearch_dense_insert` 接受指向命名请求的指针，其中包含索引、执行器、状态槽、完成策略、键列、行视图和配置。函数没有构造一个语言专属的图，而是把同一批数值参数送进库里的具体引擎。包装层可能转换数值类型、把数组变成视图，或在把请求发出前检查形状；这些准备动作与图内建边、距离计算分开。

### 交叉结果也要翻译

成功不只是一枚数字：有的操作只报状态，有的把键与距离的容量矩阵写到输出槽，另一些把值、已写行数、计划或句柄暴露给调用者。包装必须解释哪一条状态意味着可以读、输出存哪、在哪里拥有内存。语言可以返回元组、异常、结果类型、对象或继续持有结果的句柄。跨语言层可以统一逻辑含义，却不能消除数组归谁管、借用的缓冲还能用多久、发生失败时对象是否仍可操作的差异。

<figure class="wiki-viz" data-viz="usearch-bindings-modalities" data-kind="matrix-grid" data-title="检出绑定与四模态的实际覆盖"></figure>

## 数据结构长什么样

| 语言或包装层 | 插入所用表达 | 原生结果如何离开调用 | 所有权线索 |
|---|---|---|---|
| C | 键指针与步长，行数据、标量、列数等描述 | 指向调用者给出的 `usearch_outcome_t` 和输出结构的指针 | 调用者提供句柄生命周期、输入及结果内存；不是每个函数都返回一个打包结构。 |
| C++ SDK | `keys: std::span<usearch_key_t const>` 与 `rows_view<element_type_>` | 阻塞时为状态或键值对 `expected`，延迟时为 `deferred` | `owner` 独自释放句柄，求值结果窗口与竞技场相联。此处不新增一套跨语言 ABI。 |
| Rust | 密集插入的键切片与行参数，按输入类型交给完成层 | 阻塞直接把结果交回；延迟返回 `Deferred`，等待或轮询后取回 | 键是十六字节透明包装；异步输入必须满足拥有型约束，结果是竞技场借用。 |
| Python | 通过原生 `DenseIndex_insert` 包装调用者传入的键与矩阵；`On_getattro` 按索引类型与实际接收器选择方法表 | 返回值或抛出的语言异常承载结果；调用对象另有轮询协议 | 解释器对象、转换输出与 C 缓冲区各有保留责任。类型桩能描述形状，但不能代替对象仍然存活。 |
| JavaScript | `denseInsert` 把键与向量交给 `crossing` 得到行描述，再有类型数组过原生边界 | TypedArray / 行缓冲回到包装层成为返回对象，延迟结果可另行等待 | 缓冲区、行内存与原生索引的成员关系不能在垃圾回收推测中混同。 |
| Go | `DenseIndexOn.Insert(keys []Key, vectors RowsView, config *DenseInsertConfig)` 返回错误；延迟接收器返回 `Deferred` 和提交错误 | `block`、`submitted` 等适配路径把最终状态转成 Go 错误/结果 | 接收器维持底层索引与执行器关系；不用把句柄当作自动释放的 Go 对象。 |
| Java | 同步 `insert(Key[] keys, RowsView vectors)` 或带 `DenseInsertConfig` 的重载 | 对外是 `void`，框架按状态抛 `USearchException`；`block` 先交由调用描述 | 传入数组和行在本侧转换为原生接口要的内存，索引的终结与显式生命周期应区分。 |
| Swift | 方法 `insert(keys: [Key], vectors: RowsView, config: DenseInsertConfig = ...)` | 方法 `throws(USearchError)`，错误从统一结果入口返回 | 数组、行记录只是 Swift 侧形态；原生长寿命句柄由封装管理。 |
| Zig | 包入口将 `DenseIndex` 等密集类型从 `dense` 重出，声明以 C 接口为基础 | 不同动词按接收器声明走直接或延迟，错误/结果遵守包内的原生映射 | 没看到的模态不得按同名字段猜出来。当前包还保留与所有模态有关的编译能力查询。 |

这些描述是不同入口的读法，不是不同生成器的编码清单。不少语言的执行器可以传给接收器，一个关键字看起来普通的 `.on(executor)` 方法未必产生同一个语言对象：Go 返回带特定接收器类型的值与错误，Java 的嵌套接收器有自己的同步或异步方法集；Rust 的 `On` 还区分 `Blocking` 与 `Deferring`。数参数个数不是唯一差别，它们的表示层决定哪些错误能够先在本地返回。

输出同样不代表引擎把结果复制成宿主原生容器。原生 key、distance 与计数可能从完成状态引出来；像 Rust 的 `Matches` 可以把引用和 view 关联起来，而跨运行时的键数组、错误对象或借出缓冲由绑定规则另行维护。另一语言可以出现同一概念名，却不保证它的内存生命周期有标准 C++/Rust 那样的编译时约束。输出字段名与输入容器只建立解释关系，不能凭漂亮接口更名去推断写入一定集中在哪个层。

## 怎么实现的

### 各层的位置

JavaScript 的原生函数先写 Node-API 描述，包装层解释对象和TypedArray；Java 使用链接器与内存布局来调原生函数；Python 有扩展类型和槽位表。它们不是都先写出同一 C 结构体副本才调用。共享入口的名字相同，方法可能仍要自己组装字段、分配外存的缓冲或提前拒绝形状。是否有中间缓冲应按模块实现判断，不能把“进入 C”都当成一次拷贝。

<figure class="wiki-viz" data-viz="usearch-bindings-c-graph" data-kind="graph-relate" data-title="语言适配面与共享 C 调用入口"></figure>

### 同一插入动词的映射

同一次键与向量插入，Rust 在 `DenseInsert::arguments` 中把键转为步长视图并按配置填入 C 请求；C++ 的 `dense_index::insert` 则先核对键数与行数，若不等就在本地产生形状错误。Go 的 `DenseIndexDeferredOn.Insert` 分配待决对象并把完成策略交给内部通道。JavaScript 的 `denseInsert` 先归一化键与行，再转交可选的同步或延迟策略。调用形式变化，背后仍是把“相关键与行”送到索引、再决定怎样交付完成信息。这些不同入口并不要求各语言能逐一重编原生库；一份静态或共享实现可被多种语言消费，具体加载机制要按各自构建说明。

<figure class="wiki-viz" data-viz="usearch-bindings-insert-diff" data-kind="state-diff" data-title="同一次密集向量批插入的宿主写法对照"></figure>

## 一次操作里数据怎么变

发出插入前，逻辑上有一组键和一矩阵行。宿主把接口认识的标量、列数和步长整理出来；有的语言先检查关键计数或构造动态对象，有的封装成固定请求结构。进入原生层时，决定接受或拒绝的参数已经确定。若尚未跨过去就发现形状错误，本侧可能生成一个带错误状态的终态调用，而不把它留在待决；若进入原生层，则仍按库返回的状态解释。成功需要进一步解释结果，空状态不一定意味着操作未发生，失败更不能被当作服务可以无条件重试。例如 JavaScript 的一个键可以广播到多行，而其他宿主各有自己的方法约定，不能只拿此例推定所有模态与实现的可重复调用规则。

若一轮插入写成延迟调用，宿主必须在按约定把工作交给执行器后保留依赖。包装器可能把部分输入转成拥有型缓冲区，也可能通过库约定只读借用调用方的输入，因而不能据别的语言的规则推断谁替谁复制。Rust 的按拥有值接收与 C++ 的命名视图具有不同表达；Java/Swift 的异常、Rust 的结果类型和 Go 的 `error` 也不意味着状态终结后对象就自动回到可写或可重试。要核对的是完成信号、输出视图、失败时的可见状态和保护输入的作用域，而不是在穿过语言边界时换掉了语义。

### 谁把名字映射到请求

CPython 密集模块的接收器不能靠一个固定类型对象涵盖所有索引。`On_getattro` 先取得被包装索引的实际类型，再从 `receiver_verbs` 选表；`On` 与 `DeferredOn` 分别查各自的方法表。因此即便宿主都写 `insert`，具体对象查到的普通函数、阻塞方法或提交方法仍可能不同。JavaScript 的 `usearch_js_index_insert` 则在原生函数里按顺序解析执行器、完成策略、行、步长等领域字段，待决与阻塞的交付由调用记录和答案路径协同；它不是只在类型定义里换一个返回标注。

### 进入前做哪一些检查

JavaScript 原生插入在调用 C 前数键并核对：键数必须一行一键，也可用一个键广播给多行；单个键广播时步长为零。包装层已归一化过这个形状，桥接层仍防守自己的原生入口。C++ 的 `insert` 在表项数不匹配或 `maxsim` 的行不能整除成查询组时，通过带状态的结果包装返回形状错误；延迟接收器也要让被拒绝的调用成为具有终态的对象。并非所有对形状的检查都在同一门，判断失败发生的位置时应结合具体语言实现。

## 关键取舍

共享 C 层降低重复实现而不是删除所有语言差异。基本内存类型、显式执行器、状态槽让有限绑定的导入导出更可控；CPU/CUDA 或替身实现仍由构建选择，跨语言并不能绕过预编译运行库。综合接口比每层写完整算法更容易核对字段与错误码，但需要同步文档、语言惯用封装和边界测试。Python、Rust、Go 与 Java 采用不同的类型化办法，优点是尊重宿主错误通道，代价是很难只按动词名比较能力。

## 边界与常见误解

- **不是九种绑定各有四种索引。** 清单图把矩阵标题概括得过于整齐；当前 Zig 根文件明确只绑定密集模态。其他语言根层甚至可用编译能力查询报告各模态信息，也不能据此推定有未绑定的对象和动词。
- **不是只依赖一个 C 文件的拼接。** Rust 默认仍由 CMake 产生真实引擎；某种包装用 C 源文件、Node-API 或其他桥接，不代表其运行时换掉了图索引内核。
- **同一个动词未必同一种交付。** Java 普通插入是抛异常的同步接口；Rust 有 `Deferred` 类型；C++ 的 `deferred` 需要通过 `wait`、状态轮询或调度器等待。任何语言都不能只凭名字就假定自动排队或同一种异步调度。
- **相同符号不保证每个平台同等编译能力。** C 头存在某个模块和并列动词，不等于当前发布的构建带所有标量、关系或设备后端；同样，形状校验在宿主层出现也不保证别的语言在进入原生前检查相同内容。例如 Python 的接收器名是同名的 `insert`，在 `types.c` 要通过 `On_getattro` 查实际索引类型；Zig 的编译能力查询可以包含尚未绑定的模态，不能替代检查那个包的索引类型与方法。

## 源码落点

统一入口先读 [C 接口入口头](D:/opensource-repos/vector/usearch/c/usearch/usearch.h) 和 [密集模块的请求及函数声明](D:/opensource-repos/vector/usearch/c/usearch/dense_index.h)。Rust [根模块](D:/opensource-repos/vector/usearch/rust/lib.rs)与 [C++ 总入口](D:/opensource-repos/vector/usearch/cpp/usearch/usearch.hpp)对应四种模态；检查覆盖范围时不要漏掉 [Zig 根文件](D:/opensource-repos/vector/usearch/zig/usearch.zig)的密集绑定说明，以及 [Java 的插入方法](D:/opensource-repos/vector/usearch/java/cloud/unum/usearch/DenseIndex.java#L2170-L2194)、[Go 延迟插入](D:/opensource-repos/vector/usearch/golang/dense_index.go#L1083-L1095)、[Swift 插入](D:/opensource-repos/vector/usearch/swift/DenseIndex.swift#L1602-L1608)。JavaScript 的映射见 [原生调用模块](D:/opensource-repos/vector/usearch/javascript/dense_index.c) 与 [包装层字段定义](D:/opensource-repos/vector/usearch/javascript/types.ts)。

## 参考

- [USearch 上游绑定总说明](https://github.com/unum-cloud/usearch#readme) 适合立项时浏览能力和安装入口，方式与当前实现不准时以检出树为准。
- [USearch C 接口目录](https://github.com/unum-cloud/usearch/tree/main/c/usearch) 的命名请求、结果槽与函数说明，是定位跨语言动词的共同起点。
- [USearch 上游 SDK 目录](https://github.com/unum-cloud/usearch/tree/main/cpp/usearch) 中的 C++ 类型化封装；语言边界如何表示及其他后端可用性应分别核对。

## 与主核 / AI 的关系

训练流水线常以 Python 吐出向量，推理服务或用 Rust 或 Go，在离线工具中再以 C++ 观察。共享接口限制的是调用描述与可观测契约，使距离、过滤与轨迹等概念能够共用而不被迫演化成九套算法。但同样值得分辨调用层简化与数值保证：例如输入标量可转换而索引存储量化已冻结；多语言能调用，不保证所有平台、所有完成模式及所有输出在任意设备的原生内存里都可立即读。AI 服务更要把输出拷贝回自己的结构，或继续持有竞技场，视宿主需要处理。
