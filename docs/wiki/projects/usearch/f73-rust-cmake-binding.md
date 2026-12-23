---
project: usearch
feature: rust-cmake-binding
title: Rust crate：构建脚本驱动 CMake 的绑定
page_type: feature
schema_version: 2
refs:
  - path: Cargo.toml
    symbols: [features, links]
  - path: build.rs
    symbols: [KNOWN_OPTIONS, Implementation, selected, build_library, watch, sibling_source]
  - path: rust/lib.rs
    symbols: [DenseIndex, GeospatialIndex, SequenceIndex, ShapesIndex, Deferred, On, Key, Arena]
  - path: rust/types.rs
    symbols: [Key, usearch_keys_view_t, usearch_rows_view_t, usearch_matches_view_t, QueryMatches, Matches, Arena, ArenaDescription, Executor, On, Deferred, Blocking, Deferring, Handles]
  - path: rust/dense_index.rs
    symbols: [DenseIndex, DenseVerbs]
  - path: src/CMakeLists.txt
    symbols: [usearch_static]
  - path: src_stub/CMakeLists.txt
    symbols: [usearch_static_stub]
---

# Rust crate：构建脚本驱动 CMake 的绑定

## 先讲个场景

一个 Rust 服务已经用 Cargo 管理依赖，却要把同一个检索引擎交给 C++ 的构建系统编译。假如在 Rust 侧各自枚举浮点、整型、位向量等模板组合，又把编译器参数、图形加速与多版本指令集的选择抄一份，引擎每增一个后端就需要改两个地方。USearch 将编译留给根目录的 `CMakeLists.txt`，让 Rust 构建脚本只描述自己想拿哪种实现，再告诉链接器成品放在哪里。下游可以直接执行普通编译，也可以借用已经安装的静态库跳过原生编译。读者在这里需要辨清三个边界：包管理器的特性控制构建脚本的选择；Rust 模块把动词和输出寿命包装成类型；真正保存向量、维护图和执行搜索的仍是链接进来的库。初学者也常把类型名当成独立算法，读到源码后发现这个 crate 的层次比想象更薄，反而更容易追进原生索引。

## 一句话职责

Rust crate 是 C 接口之上的类型化调用层和构建适配层：Cargo 选择真实引擎、CUDA 引擎或穷举替身中的一种，CMake 产生静态库；Rust 再经接收器、执行器、竞技场和不透明句柄调用它，不重新实现一套近邻图算法。

## 机制是什么

### 构建边界

Rust 文件里有充分的调用声明，不会在编译时顺便把引擎的模板内核重写一遍。打包与链接只要满足契约，就能从 Rust 发起一次原来的 C 调用；一条特性开关对应一个 CMake 目标，比在每个 Rust 模态模块里各做一份条件编译更容易对齐。区别在责任而不是接口多寡：crate 管理 Rust 到 C 的调用与链接，C 的命名请求让多种语言共用入口，具体目标里的模板实例才决定这次运行是图检索还是穷举。

### 参数交给 CMake

构建脚本中的 `KNOWN_OPTIONS`、`Implementation.options` 和具体的源目录并不意味着 Rust 编译 C 文件。它们组成声明，实际编译是 CMake 的工作。特别要注意，未选择实现时并不会删除或关闭所有 CMake 原生选项；脚本显式管理的是一组已知的实现开关，以及数据类型等需要与环境、缓存保持一致的配置。因此不能把“默认引擎”理解成自动获得 CUDA，也不能把替身理解成在图中少建些边。

### 类型化包装

`Cargo.toml` 把 `[lib]` 指向 `rust/lib.rs`，以 `links = "usearch"` 标识所链接的原生库。`[build-dependencies]` 的 `cmake` 只在编译期驱动构建；两个可选 Cargo 特性 `cuda`、`stub` 都默认为空。Rust 模块划分以调用对象为单位：`dense_index` 处理连续向量和稀疏乘积等密集任务，`sequence_index`、`shapes_index`、`geospatial_index` 分别包装序列、形状和地理任务的 C 接口；`types` 提供键、矩阵行视图、计算结果、状态、执行器、竞技场、接收器和延迟调用。`lib.rs` 把有文档的公开名称统一导出，内部 C 名称镜像保留在模块里。因此写 `use usearch::DenseIndex` 得到的是一个拥有句柄的对象，不是 Rust 重新实现的 `DenseIndex` 图类。

调用不是由对象自己隐式拥有线程池：`on(&executor)` 或 `deferred(&executor)` 把索引和执行器放在接收器里，动词转成带执行者、outcome 和完成策略的 C 请求。结果既包含状态，也可能包含借自竞技场的行。`DenseVerbs` 以 `Blocking` 或 `Deferring` 类型参数选择返回物，把同一动词放在不同完成方式下使用。延迟对象第一次被等待或轮询才提交；真正返回的 safety 与输出生命周期由 Rust 包装保证，不是构建系统负责。

### 不替你包办的环境

使用者还需要分清目的地和宿主机。构建目标的操作系统、编译环境与指令集由编译配置传入，磁盘上的工作目录不等于目标设备。Windows 链接规则和类 Unix 的 C++ 运行库分支不同，不能把某个平台的链接成功理解为可在任意架构上直接运行。替身也有它的并发实现和固定接口，但并不承担真实索引的构建成本和排序性能；它用于核对调用协议、参数和交付形状，不应当变成生产默认值。

### trait 只决定交付方式

动词的组成与完成方式分开：句柄解法把原参数翻成命名结构，完成类型决定立即等待还是在稍后读取固定状态槽。因此同一份底层搜索不会被分成两个版本来写。普通方法若明确使用调用线程并改变索引，仍然直接走阻塞接口，不会因为函数名相同就获得异步。安全的借用能消除弯曲指针的常态风险，底层的执行器独占、结果有效期和对输出槽的访问仍然存在；类型允许编译不意味着可以不问执行器有没有被占用。

## 数据结构长什么样

| Rust 对象 | 字段与内存关系 | 不能误读的地方 |
|---|---|---|
| `Key` | 单字段元组结构，`[u8; 16]`，采用 `#[repr(transparent)]` | 它是一个完整的十六进制键空间。`Key::from(42u64)` 把整数放在低八字节；不是只有 `u64` 的窄联合体，也没有另一个“整数或 UUID”的分支。 |
| `usearch_keys_view_t` | `data` 是指向键的裸指针，`stride` 是步长 | 它借外部键数组，不拥有键。`of` 接受 `&[Key]`；步长可以表达非紧密的键列。 |
| `usearch_rows_view_t` | `data`、`stride`、`columns`、`scalar` | 输入可从外部内存斜跨，也可以以另一种标量解释读入。行视图描述解释和排布，不自动复制矩阵。 |
| `usearch_matches_view_t` | `keys`、`scores`、`counts` 指针及每查询 `columns` | 输出是定宽容量的槽位；实际写了多少由每个查询的 `counts` 给出。 |
| `QueryMatches<'matches>` | `keys: &'matches [Key]`、`distances: &'matches [Distance]` | 这是修剪后的一查询视图；键与分数位置配对，返回 debt 到输出所有者的寿命。 |
| `Matches<'arena>` | 持有竞技场引用以及结果视图、查询计数 | 读行前检查查询边界和 host 可读性；这里的安全视图不是脱离竞技场永远有效的向量。 |
| `Arena<'executor>` | 原生竞技场句柄、缓存的 `ArenaDescription`、借执行器与竞技场之间关系的 `PhantomData`。`Matches` 中的字段为只读。 | 这个包装借用执行器。每次分配类型化竞技场时保存 residency、设备与 host 访问能力，读结果时不必猜内存在哪。 |
| `DenseIndex`、`Deferred` 等 | 索引保存 `usearch_dense_index_t`；延迟对象内联结果槽、实参、被管理的普通输入和阶段标记 | 句柄或待决对象并不把整个图、结果数组、error 字符串或英语文档字符串变成长寿命 Rust 所有物。 |

这里的字段表突出**所有权与约束**，并非两边结构体的逐字节布局表。Rust 声明镜像的字段顺序和 C 侧逐字段对应，但不能据此假定函数签名、结构体成员或数据库文件格式全部是同一回事。行视图可能借用用户矩阵、也可以包装 `rows` 解析成的矩阵视图；如果接受拥有型的矩阵，则本体归输入容器，不抬高竞技场结果的借用关系。`Rows` 所在输入可能借用用户切片，矩阵也有借用视图；`Arena` 的输出只在完成后的有效期里读，别把 `QueryMatches` 的借用切片看作独有的内存。若是 GPU 竞技场，跳过 host 可读性检查也是错的；`Matches::query` 等访问器会先检查 host 可访问，再按查询范围截取。

### 链接后仍需遵守有效期

消费者编出结果，并不意味着对应的 Rust 输出可以当成持久的表。`Matches::query` 先检查输出所在位置能否读，若要读，再由查询编号切出结果的行区间。它不取得竞技场的再分配权，调用者不能一边借用结果，一边把同一个竞技场交给第二个调用。设备侧的结果也不因为已经“计算完成”就自动能读主机切片，这一区别已经在输出的描述里保留了。

## 怎么实现的

`build.rs` 的 `Implementation` 把 Cargo 特性、CMake 目标、相对于构建树的位置、库名和应监听的源目录放在一起。`ENGINE` 对应 `static` 和 `usearch_static`；`ENGINE_CUDA` 沿用目标及归档名，改选 `cuda`；`STUB` 开启 `USEARCH_BUILD_STUB`，构建 `usearch_static_stub`，输出目录是 `stub`，但 `library` 仍是 `usearch_static`。Cargo 特性集合不表达互斥，`selected` 读出已打开的两个特性，数量为一就返回所选实现，为零返回引擎，为二连同各自名字一起报错。

CMake 由 `build_library` 调用。脚本选择 `RelWithDebInfo`、关闭 `USEARCH_INSTALL`、指定构建目标，把 `KNOWN_OPTIONS` 中未选择的实现选项显式置为关闭。若找不到兄弟 crate 对外报告的树，也在这里报错，而不是交给 FetchContent 下载一套可能与 Rust 依赖不同的源码。`watch` 递归发出变更指示；数据类型、度量列表和 CUDA 架构等设置还与环境变量及 CMake 缓存比对，避免跳过配置留下旧值。WASI 有额外的工具链、SIMD 和三链条件；这是 CMake 负责的编译规则，不在 Rust 重写。

常规 CMake 输出从原生构建树落下后，脚本追加链接搜索和静态库链接指令，并按目标操作系统报告 C++ 运行库。`USEARCH_LIBRARY_DIR` 指定目录时直接消费现成归档，仍需要与实际目标一致的库。`DOCS_RS` 提前返回只供文档构建，不应被误当成拿到了可链接引擎。`DOCS_RS`、预编译目录、构建目标、反射到 Rust API 的编译函数和真实搜索函数不是同一层；本页不会把它们混为编译器的内置保证。

## 一次操作里数据怎么变

以构建一个使用真实 RAM 索引的 Rust crate 为时间线：Cargo 收集被启用的特性和依赖，调用 `build.rs`。脚本选实现，若没有外部归档便以 crate 根为 CMake 源目录；CMake 把所选实例化编译到构建树，返回归档位置。`rustc` 编译包装与调用代码，链接器寻找 `usearch_static`，由 Rust 侧安全接口包住相应 C 符号。所以这里的“替换实现”不是说 Rust 类型变了，而是同一链接名找到不同目录下的库。若借助 `USEARCH_LIBRARY_DIR` 提供归档，编译脚本就少走本次 CMake 构建，使用的仍是所选库名和系统链接规则。

运行阶段再分两条：`DenseIndex::init_ram` 填入 C 句柄，`on` 保留索引、执行器借引用；阻塞动词把请求和输出槽暂借给库，完成时固化结果和错误状态，再借回竞技场读结果。`deferred` 的 `Deferred` 拥有输入并把待决实参放在固定地址，返回时计算不一定已完成；等待或第一次轮询才交出去。`Handles` 只是把原生索引和 executor 复制给动词，不从两个指针重新构造所有权。外层借用、Pin 和生命周期限制不能让不合规的 C 扩展原地变成免费；应显式遵守读取作用域。

一次操作的实际推进可按所有权区分。提交前，Rust 把输入行、键和竞技场引用登记在动词里；例如密集插入的 `DenseInsert::arguments` 将键切成 `usearch_keys_view_t`，将行按批量整理后放进 `usearch_dense_insert_t`，再做 C 调用。阻塞时结果和状态留待 `finish` 解释；延迟时位置固定的 `Deferred` 先把本地方案提交，随后由等待或轮询取回状态。只有成功且调用真正结束后，标签化的 `DenseVectors` 或 `Matches` 才可以作为该次调用的结果去读。失败不是把半张表交给调用者重试，而是通过状态返回；可恢复的方案类动词另以拥有的输入与计划描述这一关系。插入若已完成，原来的 Rust 调用栈早已返回也是正常的：完成改变原生图和结果槽，不意味着对那次已经借出的外部输入还持有无限期承诺。

## 关键取舍

只保留一份 CMake 实例化规则，减少模板清单、ISA 标志与 CUDA 配置的漂移，代价是 Rust 构建要满足其前置条件，并读取 CMake 的状态。关闭安装以及固定 `RelWithDebInfo` 也是为了贴合静态链接与普通调试，不意味着另为 Cargo 发布一套调试协议。stub 是接口验证与快速测试手段，不是压测结论。顶层使用最直接的是四个模态类；但 `lib.rs` 的公开导出只覆盖本批源码列出的部分动词和结果为名的封装，不把每个 C 能力都当成已自动跨出 Rust 边界；具体可用函数看类型和 trait。

## 边界与常见误解

- **键不是任选分支的联合体。** 清单里把 `Key` 描述成联合体，但源码是透明包装的 `[u8;16]`；同理，行视图描述输入与输出，实际是否借用外部内存要看各自的 view 与所有者。
- **默认不等于另有一个 `static` 特性。** `static` 在 `Implementation` 表示引擎且是默认目标，Cargo feature 名却只有可选的后端与替身。Cargo 会合并依赖图的特性，不能靠各调用者一致关闭。
- **返回句柄不等于正在后台执行。** `deferred(&executor)` 的 `Deferred` 在首次轮询或等待时提交，而且标有 `must_use`。某些 executor 可以现场完成，所以不保证“返回就转后台线程”。已提交的待决对象丢弃时会等待，未提交的直接丢弃不会执行。
- **替身不保证和真实引擎使用相同模板实例。** 替身源码即使含工程工具头，也不等于它经过真实搜索内核的每种标量模板实例。安装与 `DOCS_RS` 情形不提供一个已链接的普通运行库。对于 `Arena`，包装析构才触发原生释放；需要持续使用导出物时不能默认“失去一个 Rust 变量就回收了全部底层内存”。

## 源码落点

构建入口与约束见 [Cargo 清单](D:/opensource-repos/vector/usearch/Cargo.toml#L19-L60) 与 [构建脚本](D:/opensource-repos/vector/usearch/build.rs#L24-L88)。实例化与库名以 [引擎目标](D:/opensource-repos/vector/usearch/src/CMakeLists.txt#L1042-L1057)、[替身目标](D:/opensource-repos/vector/usearch/src_stub/CMakeLists.txt#L23-L57) 和 [替身公共实现](D:/opensource-repos/vector/usearch/src_stub/lib.hpp#L8-L20) 为准。公开模块见 [crate 根](D:/opensource-repos/vector/usearch/rust/lib.rs#L31-L86)；字段、接收器与延迟状态见 [types](D:/opensource-repos/vector/usearch/rust/types.rs#L731-L859)；密集动词与会话见 [dense_index](D:/opensource-repos/vector/usearch/rust/dense_index.rs#L1743-L1778)。

## 参考

- [USearch 上游的 Rust 绑定文档](https://github.com/unum-cloud/usearch/blob/main/rust/README.md) 用来寻找背景说明；版本与本页不合时，以检出的结构和构建脚本为准。
- [USearch 上游 Cargo 清单](https://github.com/unum-cloud/usearch/blob/main/Cargo.toml) 中的 crate 元数据与特性说明，与本仓 [Rust 侧构建入口](D:/opensource-repos/vector/usearch/build.rs) 的 `selected`、`build_library` 结合阅读。
- [USearch 仓库的类型声明目录](https://github.com/unum-cloud/usearch/tree/main/rust) 便于翻到 `types.rs` 与各模态模块。

## 与主核 / AI 的关系

AI 应用需要把向量和过滤条件放进已有 Rust 服务时，这里的 Cargo 清单、同步接收器和借用结果连接了宿主语言与底层引擎；算法仍在原生索引内核。替身虽可缩短绑定验证路径，却不代表真实近邻图构建成本或召回取舍；两者都能通过接口检查，不能由一个 crate 的编译通过推出不同实现的行为数值完全相同。

<figure class="wiki-viz" data-viz="usearch-rust-binding-layers" data-kind="arch-layers" data-title="Rust 模块、构建脚本与链接的引擎"></figure>

<figure class="wiki-viz" data-viz="usearch-rust-key-storage" data-kind="struct-layout" data-title="Rust 键、行视图与竞技场"></figure>

<figure class="wiki-viz" data-viz="usearch-rust-selection-flow" data-kind="flow-chart" data-title="特性选定引擎或替身的互斥分支"></figure>
