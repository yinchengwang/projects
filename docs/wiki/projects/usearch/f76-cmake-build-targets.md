---
project: usearch
feature: cmake-build-targets
title: "构建目标：仅头文件、C 接口与预编译库三条路"
page_type: feature
schema_version: 2
refs:
  - path: CMakeLists.txt
    symbols: [usearch_header, usearch_abi, USEARCH_BUILD_LIBRARIES, USEARCH_MULTIVERSIONED, USEARCH_WITH_LINUX_SPDK, USEARCH_WITH_JEMALLOC, USEARCH_INSTALL_HEADER]
  - path: src/CMakeLists.txt
    symbols: [usearch_cpu_class, usearch_monoversioned_capabilities_, usearch_punned, USEARCH_PUNNED_OBJECTS, usearch_static, usearch_shared, usearch_variants]
  - path: cmake/usearch_features.cmake
    symbols: [usearch_members_option, usearch_member, usearch_family]
  - path: cmake/usearch_install.cmake
    symbols: [usearchTargets, usearch_install_sdk_targets_]
  - path: cpp/CMakeLists.txt
    symbols: [usearch_cpp, usearch_test_cpp_stub]
  - path: src_stub/CMakeLists.txt
    symbols: [usearch_shared_stub, usearch_static_stub, OUTPUT_NAME]
---

# 构建目标：仅头文件、C 接口与预编译库三条路

## 先讲个场景

同一条向量查询链路里，桌面查询程序可能直接嵌入 C++ 算法，Python 服务只想加载已经验证的共享库，另有一个最小的 C 集成环境只依靠头文件开始验证。若三者都要手工复制生成规则或分别重编所有指令集，不同语言调到的标量、异步或调度设置很容易漂移。USearch 用同一份 CMake 树导出“算法头文件”“声明这些函数的接口”“已经编译的实现”三种用途，再由绑定层挑自己合适的入口。初学者最容易把“我 include 了一个头文件”理解为“计算都在这个头文件中”；这对某些目标成立，但对 C++ 封装和带显存、存储后端的目标不成立。反过来，带 `INTERFACE` 也不是一个没有二进制保障的宽松概念，目标依赖可能恰好强制链接库。阅读这篇要从目标依赖与构建选项出发，最后才看语言包装提供的便利，不要反过来凭包装名称决定是否需要原生产物。此次说的是 CMake 目标及其相互引用，并非为每个平台承诺同样一组导出库或同样大小的程序。

## 一句话职责

构建把可包含的实现头、调用声明和预编译实现拆开表达，编译器与链接器组合它们。预编译路径通过选中的量化、CPU、GPU 和后端源码编译并在运行时分派，包装再选择使用 C ABI 或 C ABI 之上的 C++ SDK。

## 机制是什么

### 先分清代码放在谁那里

`usearch_header` 引入 `include/` 的算法头，开 `USEARCH_HEADER_ONLY=1`，依赖邻居 NumKong、StringZilla、ForkUnion、SmashTable 和 JSON 组件的头文件使用方式，以及 ABI 类型头。它仍然有链接项目依赖，并非没有原生依赖的单文件库。`usearch_abi` 导入 C 声明目录，使绑定只面对稳定的命名结构体与函数。C++ SDK 的 `usearch_cpp` 也是 `INTERFACE`，却明确链接 `usearch::abi` 和 `usearch::static`，cpp 的公开头还拒绝直接纯头文件宏。这让“安装一组头文件”与“用户可以只依赖头文件得到全部运行行为”成为两个判断。

### 可编译成员是另一条选择轴

真正运行哪些能力，不只由库叫静态还是共享决定。根配置先以密集标量成员表构造选项，形如 `bf16;u1x8;i8;e4m3`；这些被保留的成员进入能力掩码和内核编译集合，选择之外的接口可能报告不支持。序列度量、图形度量与宽、地理关系也有自己的成员选项，空列表可把整个模态留在产物之外。这里的“默认为空”不是截断用户查询的过滤器，也不表示编译器从别处偷偷补齐。用户在部署前就要查配置、可用能力和实际所需的枚举，而不是看到头文件可以解析就以为对应内核已产出。

<figure class="wiki-viz" data-viz="usearch-cmake-target-matrix" data-kind="matrix-grid" data-title="目标依赖、链接与运行条件的核对表"></figure>

## 数据结构长什么样

| 对象 | 因素或条件 | 不要混同的概念 |
|---|---|---|
| `usearch_header` | 导入 `include/`，`cxx_std_23`，头依赖与 Windows 的 `bcrypt` | 有依赖关系，不能简称“完全无库可链接”。 |
| `usearch_abi` | 仅导入 C 接口目录，指向已有或另行选择的符号实现 | 声明入口不等于已经提供导出体。 |
| `usearch_cpp` | 标准与 `cpp/` 头文件，链接 ABI 和 `usearch_static` | 当前真实归档，不同于较早、只在 SDK 自己的头文件中寻找算法的部署。 |
| `usearch_static` / `usearch_shared` | 吸收 punned 对象和相应依赖；WASI 跳过共享库行 | 静态/动态是链接形态，不与后端驻留对应。 |
| `usearch_punned` 与 variants | 分派入口与按标量、类别或设备选择的对象库 | 外部符号可调用的实现分组，不是可在运行时任意切换库名。 |
| `USEARCH_BUILD_LIBRARIES` | 控制共享与静态库、导出与相关测试的构建选择 | 默认不开，不意味着使用头目标时不需要已生成的链接项目。 |
| `USEARCH_MULTIVERSIONED` / `USEARCH_MARCH` | 前者选择多版本或只编一个编译类，后者限制指令集时使用 | 并非单核只有一个分支就自动适配所有设备。 |
| `DENSE_DTYPES` 等成员列表 | 以 `usearch_members_option` 决定保留的成员、掩码及相关内核 | 成员名不是容量上限，也不等同于实际查询存储枚举。 |
| `usearch_static_stub` | 单独的替身目标和同名的 `OUTPUT_NAME`，放在 `stub` 输出树 | 测试替代实现不等于发行引擎目标。 |

`cmake/usearch_features.cmake` 的 `usearch_member` 记录每个名字、位值和内核家族，再检查保留的位值和家族还必须能在相应单元里找到，构建单元才会随产生。。解析不允许把数量、逗号、未知名字或重复名字含混地当成有效集合；成员选择因而可审计。源码表与测试、bench、复用包之间共享选项只是构建数据编辑入口，不构成运行时可以变更索引的配置。头目标的编译特性与 C 目标纯 C 标准分开，避免纯 C 调用方被迫采用 C++ 选项。`dense_index.hpp` 在预处理阶段整体拒绝 `USEARCH_HEADER_ONLY`。若靠打包器删除这条检查才能让 SDK 与纯头模式一起出现，那就不再是本仓导出目标的契约；替身库还把编译对象和输出目录分开，以保持名称约定的同时避免覆盖真实产物。每个二进制最终携带哪套后端，还取决于后续配置和编译产物。

<figure class="wiki-viz" data-viz="usearch-cmake-target-select" data-kind="flow-chart" data-title="消费入口到原生实现的依赖选择"></figure>

## 怎么实现的

### 目标挂载先声明，不需要时先不构建

顶层先定义 `usearch_header`，用 `target_include_directories` 表达构建时及安装后目录，再按需链接依赖。它为 MSVC 提供读取无 BOM 注释所需的 `/utf-8`。后面的 `add_subdirectory(src EXCLUDE_FROM_ALL)` 没有把全部算法默认纳入任何一次默认构建。`usearch::abi` 只是暴露包括 C 头目录的接口声明。C、C++、测试、工具与语言扩展由各自命令和选项决定是否加入构建图，因而小工程只仅取算法头文件时不会被迫启动所有测试和导出对象。

### 头文件目标确认的是真实资料集

`usearch_header` 的依赖里不只有算术内核。ForkUnion 还提供 C++ 头与归档部分，SmashTable、yyjson 也进入作为算法头所需的资料，Windows 上额外需要系统加密提供随机身份来源。它与源码目录上下文的 `usearch_engine_` 配合，共享建树时手工指向的子树。安装的包没法访问源码树内未导出的组件，所以相关构建目标和导出集合要保留对依赖描述。这解释了为什么“纯头文件输出”不意味着根本无须目标库，只意味着消费的是内联实例，而不是某个加上 C 符号再动态加载的入口。C++ SDK 不是这个目标的子集，因为它有另一个代码入口和明确的链接要求。

### 多版本分派来自编译时保留的单元

src 先以 `usearch_cpu_class` 定义若干类别及其父类，能力和标志按字段汇合。多版本选择会保留编译可用的类，为每个类构建相应单元，再给分派源码写入门控，调用处不会假定机器一定有上界。单版本选择只保留受限制的编译类，收集已确认的能力并为它设置标志，不把其他类的运行时表暗暗当作存在。这两个选项主要减少或展开运行时分派空间，不是改变已选量化协议。配置还区分 WebAssembly 所属工具链宏与原生探针；能力未证实或对象构造未包含的情况，最终行为由所设门控和接口错误返回约束。

### 单元满足哪些条件才被加入

`usearch_variants` 在多版本 CPU 情况下逐类找最相近的受支持祖先，以复用相应通用单元，一个类可能被多个分派语境使用。它把最终保留类或父类传入对象库，并依据实际选择填写分派用的宏。不同模态在 NVMe 上支持集比普通 RAM 窄，若一个类只有无效的位或访存算术，不会仅因普通 CPU 类存在就获得该行。设备实现与主机实现是具名表及单元的同源描述，不可只拿存在头文件证据或一份显存单元来反向证明本轮发布的 CPU 库也有它。各处选集最终影响 link 里的实际目标列表。

### 引擎对象、归档与共享对象的作用不同

分派对象 `usearch_punned` 与后端对象经统一的可传递对象列表收集。静态库把目标对象直接并入归档，以便被 C 接口引用但没被内部某些调用者引用的符号不会被链接器丢弃；它还吸收 yyjson、ForkUnion 相关归档对象，使下游不必猜漏掉的传递依赖。共享库则链接那些对象目标、继承链接依赖，通常有隐藏可见性并通过导出约定只公开需要的 C 接口，选中平台另有导出符号选项。二者都能为多个绑定服务，但哪个供某个额外包采用须看它的目标文字，不能仅仅根据 .dll、.so 或 .a 的外观猜语言能调用哪些。

### 选择的多版本束不限制所有驻留

密集节点可以按 CPU 类构建 RAM 和 NVMe 版本；如果配置了图形后端且成员保留不为空，又可为每类配套设备对象。其它模态根据工厂或引擎行、成员表和平台条件加入构建。无成员的模态不产生连串空对象。这种逐行生成降低依赖与发行体积，因为消费者需要的是指定能力、可对应的确切实现。构建核能拿到的 `USEARCH_PUNNED_LIBRARIES` 是对本轮选择的结果；源码有写某类后端函数的证据并不会使未选后端可用。普通内存与显存、NVMe 的真正可达性，要在分派后的目标与发布能力上共同确认。

### C++ 封装的边界由 CMake 强制

`usearch_cpp` 只向消费者给出 C++ 头文件路径、标准要求与必要链接项。它提供包装层的命名请求便利而不携带另一套算法生成器。smoke test 的替身分支仅链接 `usearch::abi` 和 `usearch_static_stub`，故意不挂真实引擎，以便 SDK 头如果擅自包含引擎内部文件就在这层失败。替身被安排到独立输出目录并在安装时独占子目录；它的库名与同平台引擎输出一致，用来观察排列库路径带来的差异，不能被包装成发布了另一套索引内核。比较测试的正确性也不能只看符号名字相同。

### 构建开关作用于哪一层

成员列表控制实际编译的内核族，多版本与 CPU 下限选生成哪些类别；这些是容量与实现范围。JeMalloc 在 CMake 中控制相关链接，其实源码同时把工具程序和共享库纳入相应 JeMalloc 链接分支。Linux SPDK 通过包配置寻找需要的组件，配置目标时添加定义及静态传递依赖；缺失必要条件会在配置阶段报错。替身仍只承诺已有符号的替换，不会因同是 CMake 目标就继承所有真实存储后端。CPU、GPU、工具及若干语言扩展仍有独立入口，只有核对本轮打开的列表才能知目标在构建树里出现的原因。

### 分叉还会发生在工具链与安装步骤

WASI 的注释指出其 libc++ 归档非位置独立，故配置只安排静态目标；构建树保留默认导出选项与安装目标集合不同，`USEARCH_INSTALL_HEADER` 才将引擎树加入相关导出。安装规则会安装 C 与 C++ 头目录、库或接口目标、包配置，绑定通过安装后的目标查找依赖。预览组件、工具与替身另有安排。因此同一台机器能配置成功，不直接证明安装后能被另一语言直接发现；同时存在多个引擎类源码也不代表客户端已经获得所有共享库。目标名称、目录、输出文件和安装时的别名需要在构建说明分开核对。

<figure class="wiki-viz" data-viz="usearch-cmake-switches" data-kind="struct-layout" data-title="编译选项与其改变对象的对应关系"></figure>

<figure class="wiki-viz" data-viz="usearch-cmake-work-timeline" data-kind="timeline-gantt" data-title="仅头文件与预编译消费的构建分工"></figure>

### 为什么静态和共享库共享内核源仍需不同审查

把部分符号声明在裸 C 头文件里，并不意味着链接时所有实现会被相似地保留。C 入口之外还有内部分派、量化内核与依赖的静态归档，归档的按需链接可能漏掉听起来可有可无的对象。对象库将所有后端按职责放置，再让两种包装吸收它们，使模式选择不只影响文件形式。这些库结构也解释了原生诊断要检查最终链接对象的差异：预编译目标可能漏出某个声明能力不支持，编译器错误来自对缺模块的调用，替代实现错误来自语义不一致。三者应各自有可复现证据，不能靠一次成功编译颠倒。

## 一次操作里数据怎么变

构造消费产物时，头的存在性先确定可编译哪些声明。走 `usearch::header` 的 C++ 源从引入算法定义开始，在这个翻译单元实例化相应函数并请求依赖的内联实现；它没把一份随时重写的表直接交给另一个已编译库。走 C 的系统只要命名声明，链接时需要实现方能最终解析符号。SDK 的 `usearch::cpp` 还要把标准 C++ 的输入整理为这些命名请求，并带齐 `usearch_static` 和 ABI 路径。

生成预编译库时，选项先决定保留哪些成员与设备单元；构建阶段把该类带相应标志的对象编译成实例或束。各模块的变体结果和分派对象进入 punned 汇总，再根据目标类型由链接器组成归档或共享对象。最后用户把已经形成的符号作为一个贡献加入自己的程序。不同脚本可能在同一原生库上继续包一层；此时发布符号与调用端的版本、头文件所期待的能力未必相等，问题不会因为扩展名是 `.so` 自动消失。

当在服务端运行时更换可用硬件，预编译的多版本可以走其可用门控表；单版本只按选定类别编译，并不含为任意机器准备的完整矩阵。即使多版本库存在，所选量化未编译或图形设备未装入时也会从具体调用得到限制。安装时还会决定是否安装导出状态的引擎头，这只是包的内容更改，不会因为移交安装目录就把已有目标的链接需求删去。核对产物应从编译选项到链接依赖一直到测试访问范围，而非只比较文件大小。对使用方还应记录它链接了哪个原生实体和哪份附带配置，这样移植时才能判断风险来自算术能力、存储依赖还是错误的调用层。

## 关键取舍

纯头文件在源分发、裁剪及编译器能内联之处带好处，代价是每次编译都要展开较广的依赖和实例，并且目标已经固定编译能力，不是运行时随意换 ISA。预编译加深了构建配置复杂度，但不同语言可以共享同一份验证过的原生产物，发布也能准确设置量化、设备和存储能力。替身让接口与绑定快速获得语义反馈，代价是它不提供真实图、性能或设备行为，依赖测试要明确它替换的是哪一层。能选得越细，缺库、缺能力、选错分配器、构建产物和查询模型不一致就越需要显式验证；隐藏这些选择通常只是把它们留给链接器或最终用户才发现。

## 边界与常见误解

- **纯头文件目标不是完全零依赖，也不是 C++ SDK。** `usearch_header` 链接算法头依赖和平台库；`usearch_cpp` 是另一个链接静态实现的包装目标并拒绝纯头文件宏。
- **预编译库并不只服务 GPU 和磁盘。** 密集 RAM、其它模态与设备、CPU 内存路径都有实际生成条目。是否可用应从本轮保留的成员和单元确认，而不是看“预编译”这个词。
- **默认不开 `USEARCH_BUILD_LIBRARIES`，不是说 CMake 一跑就永远没有静态库。** 配置会把基础组件先加入构建图；可执行与否由用户点名目标和顶层选择共同确定，导出包的安装目标集合也依赖此选项。
- **替身库与同一个名称的真实引擎不可在同次链接里任取。** 替代实现放在独立路径，针对特定 ABI；用真实索引的建边、持久化或吞吐证明它，会高估替身的覆盖范围。
- **构建开关不都是独立可忽略的格式位。** 成员列表会改变设备内核、支持掩码与错误；SPDK 是配置阶段找到所需包后的链接开关；JeMalloc 和工具链、图的加入范围也不由某一个选项统一控制。

## 源码落点

从 [根目标与选项](D:/opensource-repos/vector/usearch/CMakeLists.txt#L22-L83) 读默认值与能力选择，配合 [纯头文件与安装开关](D:/opensource-repos/vector/usearch/CMakeLists.txt#L128-L158)。实现的组织见 [src 构建的类别、变体与 punned 对象](D:/opensource-repos/vector/usearch/src/CMakeLists.txt#L634-L804)、[变体表与归档共享组合](D:/opensource-repos/vector/usearch/src/CMakeLists.txt#L880-L886) 及 [静态及共享目标](D:/opensource-repos/vector/usearch/src/CMakeLists.txt#L1002-L1100)。成员验证见 [成员选项](D:/opensource-repos/vector/usearch/cmake/usearch_features.cmake#L46-L110)；封装与替身的边界分别见 [C++ 包装目标](D:/opensource-repos/vector/usearch/cpp/CMakeLists.txt#L1-L33) 与 [替身目标](D:/opensource-repos/vector/usearch/src_stub/CMakeLists.txt#L23-L67)。

## 参考

- [USearch 上游 CMake 根配置](https://github.com/unum-cloud/usearch/blob/main/CMakeLists.txt) 传递选项与目标定义，部署时应与自己的编译配置对照。
- [USearch 上游 C 接口目录](https://github.com/unum-cloud/usearch/tree/main/c/usearch) 可查看跨语言调用的声明，不代替核对投射目标的标准和链接库。
- [NumKong 上游](https://github.com/ashvardanian/NumKong) 提供核能力与硬件分派相关组件的上游入口。

## 与主核 / AI 的关系

AI 服务常要求训练端导出的类型、应用所表达的查询标量与最终部署真正保留的计算核一致。将头文件、C 调用面和已经编译的图引擎分开看，可以让特定模型投影、量化裁剪和应用语言适配有各自的发布边界。对照发货选集能够避免把主机上有的硬件能力或测试替身集成误认为用户侧全部可得。这里讨论的是编译和链接契约，不意味着已经测过吞吐、精度或某个平台上的并发语义。
