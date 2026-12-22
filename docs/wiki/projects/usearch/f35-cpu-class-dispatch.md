---
project: usearch
feature: cpu-class-dispatch
title: CPU 类分派：变体矩阵与能力掩码
page_type: feature
schema_version: 2
refs:
  - path: src/classes.hpp
    symbols: [cpu_class_t, cpu_class_of, parent_class_of, numkong_capabilities_of, stringzilla_capabilities_of, cpu_ladder_t]
  - path: src/lib.hpp
    symbols: [pick_cpu_ceiling, cpu_ceiling_t, cpu_rung_fits, forkunion_capabilities_of, waiter_for_cpu_class, atomic_ref_for_cpu_class, cache_hints_for_cpu_class, machine_cache_line_bytes]
  - path: src/types.cpp
    symbols: [usearch_cpu_class_name]
  - path: src/dense_index.cuh
    symbols: [pick_cpu_variant, cpu_residency_compiled, make_index]
  - path: src/dense_specializations.cuh
    symbols: [dense_variants_of, dense_class_tables, tables_for, specialized_index]
  - path: src/dense_kits.hpp
    symbols: [quads_kit_of, tiles_kit_of, elementwise_kit_of, rmscast_kit_of, visits_kit_of]
  - path: src/CMakeLists.txt
    symbols: [usearch_cpu_class, usearch_variants, usearch_object_library]
  - path: src/dense/ram_variants_intel_skylake.cpp
    symbols: [dense_class_tables]
---

## 先讲个场景

同一份 USearch 二进制要在一台较老的 Haswell 服务器上启动，又希望在 Genoa 上获得更宽的向量指令。若给每条微指令各写一次分支，调度代码会越来越难改：一条 AVX-512 指令可用，不代表等待原语和原子实现也属于同一代。USearch 把这一组组假设写成 `cpu_class_t` 的类清单，把每类展开成三个库的能力掩码，最后在编译好的变体表里筛选。类名留在配置、诊断和模板代码里；走到运行路径时，决定内核的是位图和静态表。

<p>这也是为什么看一个性能问题要先看“谁选的类”：同一台机器上，上限类的配置、构建时保留的类、机器实测位图，三者任一不同，最终进入的函数表就可能不同。分开追踪这三股输入，才可以回答某个加速片段是不是真的被编译出来、被选中，以及是在哪一步调用的。</p>

<figure class="wiki-viz" data-viz="usearch-f35-class-matrix" data-kind="matrix-grid" data-title="CPU 类矩阵：每一行是一整套硬件与工具链假设"></figure>

## 一句话职责

`cpu_class_t` 是一张手工维护、绝不询问机器的类清单。`numkong_capabilities_of`、`stringzilla_capabilities_of`、`forkunion_capabilities_of` 把每个类翻译成三张能力掩码；`pick_cpu_ceiling` 和 `cpu_rung_fits` 用这些掩码检验机器与二进制是否同时放行，`pick_cpu_variant` 在 `cpu_ladder_t` 上挑第一档同时满足“已编译、fit”且含有该 dtype 的变体表。类、掩码、变体三者各司其职，不是同一个东西的别名。

## 机制是什么

<figure class="wiki-viz" data-viz="usearch-f35-class-layers" data-kind="arch-layers" data-title="类清单、掩码与变体入口的分层"></figure>

### 类枚举是词汇表，不是探测结果

`src/classes.hpp` 开宗明义：CPU 系列是 USearch 自己的词汇，从不与姊妹库的 feature bit 互为别名。每个类把计算能力、等待指令和原子实现捆在一起：例如 Skylake 类同时意味着 AVX2/AVX-512 计算、`x86_pause_t` 等待和标准原子引用，而不是六张独立的问句。选择这种粒度的理由是，高档位依赖一整代微架构的保证，单独问“有没有 AVX-512”会漏掉下一条原子指令或等待策略；而若每个特性各有一套选择代码，分支数会乘起来。

类之间是继承关系，而非平级。`parent_class_of` 为每一档指定父类，Skylake 的父类是 Haswell，Genoa 的父类是 Ice Lake，Sapphire Rapids 的父类是 Genoa，Granite 继承 Sapphire，Diamond 继承 Granite；Sierra Forest 不接 AVX-512 这条线，它挂在 Haswell 下，加 `alder`、`sierra`，因此与 Ice Lake、Genoa 是兄弟而不是祖先。Arm 侧以 Graviton2（NEON）为基，`apple_m2_k` 增加点乘能力，`apple_m4_k` 再接 SME，`nvidia_vera_k` 接 NEON FP8；RISC-V 的 `alibaba_c930_k` 挂在 serial 上，接 RVV 向量与位操作扩展；`wasm32_v128_k` 有 128 位 SIMD，`wasm64_extended_k` 在此基础上加宽松 SIMD；IBM Power10 由 serial 接 VSX 和 MMA；`monoversioned_k` 则是构建只编译一档时的“不挑类”档。`src/CMakeLists.txt` 的 `usearch_cpu_class` 行把这些继承关系写成 `OVER` 列表，编译最优档的 flags 就把父档的 flags 与新增的指令集编译域合并。

类清单集中在 `cpu_classes_k`：`cpu_class_of` 把 C 枚举换算回 `cpu_class_t`，对不在清单中的值回落到 serial；`cpu_class_name`（实现见 `src/types.cpp` 的 `usearch_cpu_class_name`）只给名称，供诊断和日志。这些函数都不读取 CPUID，也不访问当前线程模拟器状态。

### 一个类降低为三张掩码

`numkong_capabilities_of(cpu_class_t)` 把类换算成 `nk_capability_t`。它不是查表数组，而是一张 switch 加父值递归：Haswell 得到 `serial | haswell`；Skylake 在 Haswell 基础上再或上 `nk_cap_skylake_k`；Ice Lake、Genoa、Sapphire、Granite、Diamond 各自再做一次父值加新位的或。Sierra 从 Haswell 开始加上 Alder 和 Sierra，因而不会顺带获得 AVX-512 位。`monoversioned_k` 走另一臂，返回 `nk_capabilities_compiled_cpu_mask()`，也就是本次构建实际编译的掩码；只有单一编译目标的构建才会用到它。StringZilla 与 NumKong 的枚举彼此独立，`stringzilla_capabilities_of` 必须用同一套路写出自己的递归；因此两个依赖库可以在枚举值上重合，却不会误读对方位图。

第三张掩码由 `src/lib.hpp` 的 `forkunion_capabilities_of` 给出。测试与构建菜单之外，不维护第三张手写表：编译器先拿 `waiter_of<cpu_class_>::capability_k` 和 `atomic_ref_for_cpu_class<cpu_class_>::template type<util::u32_t>::capabilities_k`，去完 `baseline_hints_k`（PAUSE、YIELD、Zihintpause、Power 优先级空操作这些每一代都给的提示位）后返回。于是等待策略与原子实现的差别以类型形式进入掩码；调用方不需要知道返回位对应的原语类。`cache_hints_for_cpu_class` 另给出类型，缓存降级、预取提示不单独占位，因为它们是提示空间里的操作。

<figure class="wiki-viz" data-viz="usearch-f35-class-match" data-kind="flow-chart" data-title="调用方声明的上限类与机器支持三掩码的匹配"></figure>

`pick_cpu_ceiling` 先探测三套能力：NumKong 的 compute、StringZilla 的 strings、ForkUnion 的 sync。计算或字符串探测失败时就退回其对应串行掩码，不把错误抛到上层。线程的 AMX 权限是另一个条件：若探测位与三个 AMX 类位有交集而 `nk_configure_thread_cpu` 失败，就从 `ceiling.compute` 中清掉 AMX 相关类位。这个函数返回的是 `expected<cpu_ceiling_t>`，包含一个位图结构；它还没有选档。给定 `ceiling_class` 时，三张库掩码各与请求类的对应掩码做按位与，请求类只充当上界。然后 `pick_cpu_ceiling` 会在 `cpu_ladder_t` 上用折叠表达式问一句：是否有任一档 `cpu_class_compiled(rung)` 且 `cpu_rung_fits(rung, ceiling)`？没有就返回 `unsupported_k`。也就是打印或模拟的类在上限处做交集，在选档处做存在性测试；它选的是“能不会超过这一点编译出来的类”集合中的一个代表，而不是反过来把机器能力映射回一个类。

### 句柄实际挑哪个类

句柄构造在 `make_index` 里重新执行 `pick_cpu_ceiling`，再调 `pick_cpu_variant`。后者沿 `cpu_ladder_t` 从新到旧逐档给 lambda 调用一次：若该档的 RAM 或 NVMe 单元已编译且 `cpu_rung_fits(class_, ceiling)` 为真，就向该类的 `dense_class_tables<residency_, class_>::find(dtype)` 询问对应 dtype 的 verbs 表；一旦找到就不再覆盖。若这个 dtype 在该档没有变体（例如旧档才有该量化格式），继续往下，最终靠最底层已编译档或声明必须存在一层兜底。`cpu_residency_compiled` 区分 RAM 与 NVMe：两个后端可能各自编译不同集合。表里没有这一格时 `find` 返回空指针，所以“类编译了”不等于“这类里的每个 dtype 都有变体”。

这里有一条容易被忽略的顺序事实：因为 `cpu_rung_fits` 要求三张掩码同时被类的全部位包含，选出的类不会出现“位图说支持 AVX2 但等待字用了 TPAUSE”这种半开情形。`cpu_rung_fits` 只检查 `(numkong_capabilities_of(rung) & ~ceiling.compute) == 0` 等三个位运算不等式，没有指令名字符串比较，也不需要先查 CPUID 再解析。

### 类落到变体的具体类型

`src/dense_kits.hpp` 里的 `quads_kit_of<dtype, class>`、`tiles_kit_of`、`elementwise_kit_of`、`rmscast_kit_of`、`visits_kit_of` 把 NumKong 类掩码交给 `quads_ladder` 等类阶梯，最后落到具体的 kit 类型；这些 kit 里写着 `step_dimensions`、`load_step`、`reduce_accumulators` 等成员。`src/dense_specializations.cuh` 中的 `dense_variants_of` 和 `dense_class_tables` 把 dtype 与 class 合成为 `ram_indexes`、`nvme_indexes`、`vram_*_indexes` 这些类型，并对每个变体调用 `specialized_index<...>::verbs()`。`src/dense/ram_variants_intel_skylake.cpp` 看得到这种实例化：这一类编译单元只包含一个显式的 `dense_class_tables` 实例。表查询在 `find` 中按 dtype 线性扫描静态数组，返回 `dense_verbs<residency_> const*`；加完类标记 `table.cpu_class = class_` 后，这些表由句柄持有。所以运行期的句柄里没有“当前 CPU 类”作为可变的线程局部值，而是选定时写进 verbs 表的字段和对应函数指针。

### 从编译期类型到运行期函数指针

下面先看 3×3 位图筛选如何决定编译产物，再看选中的类怎样落到不同粒度的实现类型上。类清单的粒度影响三处：函数表以类为单位、kit 以类内的计算子域为单位、而 dtype 又决定每个子域有哪张表。三条线一致，才能把一个硬件假设落到正确的函数指针。

## 怎么实现的

### 构建时哪些档被编进来

`src/CMakeLists.txt` 的 `usearch_cpu_class` 为每个类记录三层定义：父档、该类自己继承的 flags 与新增的编译域 flags、以及本类编译开关。构建会为每个保留的类生成一个单元，如 `src/dense/ram_variants_<class>.cpp`，单元用该类的 flags 编译，并把该类在阶梯里列出的 dtype 打包成表。`USEARCH_MARCH` 决定基线是否上移；单版本（monoversioned）构建只留一档，其余开关为 0。CMake 的 `usearch_variants` 把类单元组织成库或对象列表，便于 dispatch 单元按链接结果调用。由这里推出的边界很清楚：构建时没保留的类就是函数表里的空白，哪怕实际硬件完全支持；而运行探测说支持的位，如果在用户设定的 `ceiling_class` 之外，也不会被选档使用。

`cpu_class_t` 的枚举值保证 serial 为 1、`monoversioned_k` 为 2；类在阶梯中的尝试顺序另由 `cpu_ladder_t` 和父类关系写出，按高档在前、串行垫底。`cpu_class_of` 对不在 `cpu_classes_k` 中的整数回落到 serial；它和读取 CPUID 是两回事，这个回落不提供任何运行时信息。

`cpu_ceiling_t` 只有三个字段：NumKong 的 `compute`，StringZilla 的 `strings`，ForkUnion 的 `sync`；每个都是相应库自带的不透明位图类型，不跨库混用。`cpu_rung_fits` 用三个按位与取补得零的判断检查它们。`forkunion_capabilities_of` 的值来自两类类型参数：等待类由 `waiter_for_cpu_class<t>` 特化，`waiter_of<t>` 给它一个短名；原子引用由 `atomic_ref_for_cpu_class<t>` 的 `type` 决定。每一组特化外面都还包着 ForkUnion 的编译开关（例如 x86 的 PAUSE、TPAUSE、CMPCCXADD，Arm 的 YIELD、WFE、RCpc 与 LSE，RISC-V 的 WRS 与 Zacas，WebAssembly 的 wait）。因此同一份代码在不同构建宏下，`forkunion_capabilities_of` 的结果可以不同；未启用某个原语类特化时，类型落到 `standard_yield_t` 或 `standard_atomic_ref`，位图随之变化。缓存提示类型 `cache_hints_for_cpu_class` 则只为 x86 类选带 demote 的 `x86_cache_hints_t`，为 Arm 类选带预取提示的 `arm64_prefetch_cache_hints_t`，它不进入这三张掩码。

掩码是编译期常量，不依赖实际 CPU；这让 `pick_cpu_variant` 里的 fold 和 `tables_for` 递归可以在编译期展开代码路径。类表只在运行时被链接，各变体的函数与数据类型仍是模板常量。与逐微特性询问相比，编译成本更多花在变体数上：每个类单元都对启用的 dtype 变体做一次表实例化，由 `tables_for` 把每个 `dtype` 的 verbs 填到数组；如果禁用了某个 dtype，`tables_count` 会让数组只按实际存在的表定长。源码以 `static_assert(tables_count<...> != 0)` 防止构造出一张“登记了类却一个 dtype 都没有”的空表，这也是新加类时编译期能直接发现的错误之一。

### 选档的代码骨架

把前面的条件拼起来，`pick_cpu_variant` 对 `cpu_ladder<classes_...>` 的每一个类模板实参执行同一个 lambda：先判断 `cpu_residency_compiled<residency_>(class_)`，确认该后端是否有这一档的编译单元；再判断 `!picked && cpu_rung_fits(class_, ceiling)`。`picked` 初值为空，第一次查到的表成为最终答案，后续档不会再覆盖。查到的表必须藏在 `if constexpr` 下，未编译的类不调用 `find`；这使不可用的表根本不被链接到调用位置。每个类单元通过 `dense_class_tables` 的 `find` 按 dtype 线性扫描 `tables_k`，通常表小，创建句柄时只查一次，线性比维护静态哈希便宜。

### `cpu_class_compiled` 与实际编译门

`cpu_class_compiled` 读的是 `USEARCH_TARGET_<CLASS>` 对应的常量；CMake 为每个类生成同名编译定义，选中该类时取 1。`cpu_residency_compiled` 又对 NVMe 使用 `nvme_class_compiled`，它可以在 RAM 与 NVMe 单元间得出不同结果：NVMe 的类单元可向父档继承，因此多一个开关上可用而另一个不可用的类并非巧合。`pick_cpu_variant` 按阶梯每一档传入 lambda，若某档未编译或 fit 为假就继续；读到静态表以后才把 `table.cpu_class = class_` 写入表并返回。`cpu_class_compiled` 的真和 `cpu_rung_fits` 的真只是必要条件，dtype 是否有该变体另由 `find` 的结果决定。

### 为什么三张掩码和类清单不合并

直觉上可以只留一张主表：每个类一个编号，用来同时当枚举和位图。USearch 没有这样做：能力掩码来自三个不同库，每个库的位定义在各自仓库里维护，合并成 USearch 私有位就得持续手工同步。类是多维组合：Skylake 要 Haswell 的父档再加 AVX-512 组，Sierra 要 Haswell 加 Alder 与 Sierra，Apple M4 要 Apple M2 加 SME，同时等待与原子归 ForkUnion 判断。把类直接展开成某一家的位会丢掉另两家的约束；三家掩码分别保持原形再在 `cpu_rung_fits` 汇合，任何一家位图变化时只需改它自己的 `*_capabilities_of` 分支。类在这三层之外，保留“组合成为一档”的语义：同一个类的三张掩码必须然后同时被接受，不能把不同类的各张掩码混搭出来，否则会出现等待字与计算位不属同一微架构代际的伪能力。

## 数据结构长什么样

### 位图与动词表：内存里的东西

`cpu_ceiling_t` 就是三张位图，每张代表一个依赖库自己的能力域，合计没有额外字段。它与 `nk_capability_t`、`sz_capability_t`、`fu::capabilities_t` 一起串成 `cpu_rung_fits` 的三个按位关系：类掩码中的任何一位都不应超出 ceiling 对应的那张图。因为 ceiling 是可复制的小值，传入 `pick_cpu_variant` 时按值传递不会触发分配；它也不随线程遍历每一跳而改变。真正持有运行时结构的是 verbs 表：每个表项把 dtype、各动词的函数指针（如 search、insert 等）收在一起，另有 `cpu_class` 这个枚举成员，记录是由哪一档生成的。

类本身的“数据结构”不在内存里，而在模板：`quads_kit_of<dtype, class>` 是一个别名，它的展开来自 `quads_ladder<scalar, caps>::kit_t`。`quads_ladder` 的具体化把 candidate kit 列表交给 `highest_kit<caps_, floor_, head_, tail_...>`，后者按 `std::conditional_t` 在编译期选择第一个 `kit_compiled<head_>` 且与 `caps_` 有交集的 kit，否则递归到下一个。这里的 `caps_` 正是类掩码，`floor_` 通常是 serial kit。`highest_kit` 的挑法与运行期 `pick_cpu_variant` 的挑法看起来相像，但发生时间不同：前者决定 `ram_index` 内部 `quads_kit_t` 的具体类型，后者决定整个索引类型的函数表又是哪一个。类同时出现在两处时，它们取同样的掩码，因而不会出现索引类型与嵌套 kit 使用不同档的错位。

### 编译期递归到运行期函数的边界

`highest_kit` 的递归由模板不展开为运行时循环：每个 `head_` 的 `compiled_k` 与 `capability_k` 都是 `static constexpr`，停止条件在编译时完成。因此 `dtype` 与 `class_` 一旦确定，类单元的代码里只会留下一组具体 kit 的调用。这种写法还保证上一层不需要显式判断某个变体是否存在；不存在时退回 `floor_`，而 `floor_` 的 kit 总会编进。与运行期选档相反，`highest_kit` 不会返回空，它返回某个类型；二者的失败语义据此区别：类型选择静默落到最低档，函数表选择在无表时给出 `unsupported_k`。

再看 `tables_for` 的曲折。它在 `tables_for<residency_, class_>(dense_ladder_dtypes_t{})` 上做展开：对类阶梯表列出的每个 dtype，先实例化 `dense_variants_of<residency_, dtype_, class_>::type`，即 `ram_indexes<...>` 或 `nvme_indexes<...>` 等具体类型；再调用 `specialized_index<...>::verbs()`，其中包含按各类 kit 配置出的所有 verbs。只有 `tables_count` 所测得的那些表才进入数组，因为 `dense_class_tables` 无论某些 dtype 是否被这个构建启用，都要给出稳定长度。表项构造后，对 RAM 和 NVMe 还写入 `cpu_class`；GPU 类的表项则写 `gpu_class`。之后运行时 `find` 只按 dtype 扫描这张局部静态数组，不重新计算类的掩码。

### 句柄持有什么：从类型选择到函数指针

一次 `make_index` 的返回值是 verbs 表指针；`make_dense_handle` 随后把该表包成 `punned_dense_index` 并调用变体自己的建造函数。后者实际执行的是 `ram_index` 或对应零拷贝索引的构造，入口看到的是与 `cpu_class` 绑定的实现类型；`cpu_class` 本身通过 verbs 的字段可以让内部或测试观察。最终句柄不保留“所有候选类”的数组，也不在查询时遍历 `cpu_rung_fits`；它只保留选中的一张表和一个实例。原 CPU 类位图在 `pick_cpu_variant` 返回时已经用完，但在测试和声明上限的代码里，仍可以根据实际档回答某台机器和某份二进制到底如何取舍。

## 一次操作里数据怎么变

### 建句柄：探测值不会来回改

一次 `make_index` 中的顺序是：`pick_cpu_ceiling(ram.cpu_class_ceiling)` 输出一个 `cpu_ceiling_t` 值（compute、strings、sync 三张位图，加探测或推导得到的等待、原子和缓存提示信息）；接着 `pick_cpu_variant<residency_>(cpu_ladder_t {}, dtype, ceiling)` 只读这个值，把每档检查结果累积成“找到的第一个非空表”；若最终仍为空就返回 `usearch_status_unsupported_k`，不再回调探测函数。成功的入口返回 verbs 表（含所选档的 `cpu_class`）以及该索引打开的句柄；`make_dense_handle` 由 verbs 建句柄并完成后续放置、选项等步骤。这个过程中没有哪一步把“我可以运行 Genoa”写回一个全局当前类别；同一个进程的两个句柄完全可以持有不同上限与不同类表。

### 一次查询：复用所选函数表

<figure class="wiki-viz" data-viz="usearch-f35-class-timeline" data-kind="timeline-gantt" data-title="一次调用在变体入口切换的时间轴"></figure>

查询进入句柄后，先取已保存的 verbs 表，再从表里取 `search` 或 `insert` 的函数指针执行。变体入口自身不认识调用方传来的类，也不会在遍历的每个节点前重新调用 `pick_cpu_ceiling` 或 `cpu_rung_fits`。这就是“类分派只在句柄构建和函数表入口发生”的实际含义。不过要留意，`cpu_rung_fits` 等函数是 `constexpr`/内联的小辅助，测试与基准也可以直接拿不同的 `cpu_ceiling_t` 去问问题；这不等于正式搜索过程中会有这些检查。

### 档位不匹配时以什么为准

若上层给一个比机器能力高的 `cpu_class_ceiling`，其结果是被机器三张掩码截断后的交集；选档在截断后的位图上做，因此不会越出机器能力。但 `cpu_class_ceiling` 也可能让原本较高的机器能力降到一个旧类上。若实际机器支持某个类而同一次机器探测失败，相关掩码会回退为对应串行掩码。与这些正常匹配不同，若构建没有编译任何满足 ceiling 的档，`pick_cpu_ceiling` 返回 `unsupported_k`；`make_index` 在 `pick_cpu_variant` 找不到任何可用变体表时也返回 `unsupported_k`，不创建句柄。因此“句柄成功”表示有一部分表能用于该 dtype，读取其中 `cpu_class` 才是此次按上限打磨后的结果。

## 关键取舍

选择类而不是逐位问询，是把一份容易写错的“硬件知识”集中到少数枚举和特化里，用编译期的父档继承减少重复。代价是新增一个类通常要顺着三处走：类枚举和 `parent_class_of`、各库的掩码递归分支、等待／原子／缓存类特化；漏掉任何一处，掩码就会错误地放行或退回。用位掩码做筛选则使“已编译”“机器支持”“用户上限”三种独立条件可以在一个布尔式里合并。源码在 `src/classes.hpp` 的注释里也解释了为什么不为单条指令建档：若两个类只差一个 microbenchmark 上未必稳定的特性，阶梯会多一档却没有可感知收益；代码选择把可观察的代际聚合为一类。

选择把上限检验与存在性检验分开也很有价值：`pick_cpu_ceiling` 只需要回答“是否存在”某些编译档，`pick_cpu_variant` 才按 dtype 查表并处理空槽。这样 `cpu_ceiling_t` 可以不含“某个 dtype 有没有变体”的额外知识，调用的表又只需在已知类与 dtype 时有结果。代价是存在性检验通过的类不代表每种 dtype 都可创建，读代码时必须同时看这个 dtype 的阶梯表，不能只看 `cpu_class_compiled`。

## 边界与常见误解

- 第一，类不是按单条指令分的。Haswell 与 Skylake 都有自己的等待和原子特化；Sierra 不是“更旧的 Skylake”，而是来自另一支硬件路线的独立档。它从 Haswell 继承，而不是从 Genoa 或 Ice Lake 继承，所以按其掩码筛选时不能假定任何 AVX-512 位的存在。

- 第二，运行时并不会“挑最接近的类名”。`pick_cpu_ceiling` 接受客户端给的类作为上限，得到的是三张掩码，不是所选类；真正的类由 `pick_cpu_variant` 从已编译且 fits 的范围里选。把上限当作“强制使用的实现”，会把两种情况记反：机器较旧时会降到较低档；构建缺少时可能直接建不出句柄。

- 第三，三张掩码要同时满足；只看 NumKong 的 compute 位可能误以为某档可选，而 `cpu_rung_fits` 还会检查 strings 和 sync。第四，清单里列出的类并不是每一档都一定在构建中，CMake 开关能让一档彻底缺席；反过来，CMake 开了某类而其 CPU 支持位缺失时，`pick_cpu_ceiling` 会把该位过滤掉，结果由不符合它位的可用档取代，只有完全找不到可用档才返回 unsupported。第五，`monoversioned_k` 不是“机器型号”，而是构建模式；它的掩码来自编译产出。第六，一个类表只对这个构建的 dtype 阶梯负责；若某 dtype 的高档表为空而父档有，`pick_cpu_variant` 会继续找下去，最终 `cpu_class` 未必是位图上最高可运行的类。

## 源码落点

1. `src/classes.hpp`：`cpu_class_t`、`cpu_classes_k`、`cpu_class_of`、`cpu_class_name`、`parent_class_of`、三张能力掩码的 `*_capabilities_of` 与类编译门；`src/lib.hpp` 定义 `cpu_ceiling_t`、`pick_cpu_ceiling` 及每类的等待、原子、缓存提示特化。
2. `src/dense_index.cuh`：`cpu_residency_compiled`、`pick_cpu_variant`、`make_index`，说明句柄何时何地用哪张嵌套能力掩码去筛变体表。
3. `src/dense_specializations.cuh` 与 `src/dense_kits.hpp`：`dense_variants_of`、`dense_class_tables`、`tables_for` 把 `cpu_class_t` 变成具体索引实现的表；`quads_kit_of` 等别名把掩码降到 kit。
4. `src/CMakeLists.txt` 的 `usearch_cpu_class`、`usearch_variants`，以及 `src/dense/ram_variants_intel_skylake.cpp` 等生成的类单元文件。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`src/classes.hpp`、`src/lib.hpp`、`src/dense_index.cuh`、`src/CMakeLists.txt`。
- [USearch README](https://github.com/unum-cloud/usearch/blob/main/README.md)：构建选项与 CPU 目标配置。
- [NumKong 张量库](https://github.com/ashvardanian/NumKong)：`nk_capability_t` 位定义与 pad；[StringZilla 字符串库](https://github.com/ashvardanian/StringZilla)：`sz_capability_t` 位定义与版本次序；[ForkUnion 同步原语库](https://github.com/ashvardanian/ForkUnion)：等待、原子原语与其能力位。

## 与主核 / AI 的关系

CPU 类分派是“把平台差异关在选表那一刻”的例子。对 AI 检索服务，索引句柄相当于一次能力协商的结果：只要句柄建好，后续查询按同一档内核执行，运营上可在服务启动日志中记录所选类的 `cpu_class` 与三张掩码来源，而不是在下游反复猜测为何同一台主机在不同租户上限下表现不同。对其他在线核也可以借用这种划分：配置输入给上限，环境探测给事实，编译产出给可用清单，三者不混。测试与性能对比尤其需要显式指定上限类，避免让测试机器替产品选择内核，再把偶然选中的变体当作固定基线去找回归。更长远地看，模型推理里的算子选择、量化格式路径和线程同步原语都可以像这里一样保留组合关系；不要为了少写几行 switch 就把几个独立能力域的掩码压成一个位图。
