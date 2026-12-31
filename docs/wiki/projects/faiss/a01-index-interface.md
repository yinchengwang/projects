---
project: faiss
feature: index-interface
title: 索引接口与字符串工厂
page_type: feature
schema_version: 2
refs:
  - path: faiss/Index.h
    symbols: [Index, SearchParameters, MetricType, search, METRIC_L2]
  - path: faiss/index_factory.cpp
    symbols: [index_factory, re_match, find_matching_parentheses]
---

<figure class="wiki-viz" data-viz="faiss-a01-index-interface" data-kind="flow-chart" data-title="Faiss 索引接口与字符串工厂：Index 抽象与 IVF4096,PQ16"></figure>

## 一句话职责
用 Index 抽象类统一「训练 / 添加 / 搜索」三种动作，再用 index_factory 把一行字符串（如 IVF4096,PQ16）装配成任意复合索引。

场景一：index_factory(d, "Flat", L2) —— 直接返回一个平铺索引。

场景二：index_factory(d, "IVF4096,PQ16") —— 解析成 IVF + PQ 的复合索引。

场景三：index_factory(d, "IDMap2,Flat") —— 给子索引套上 ID 映射包装器。

这一页讲三件事：Index 与 SearchParameters（机制）、index_factory 的正则解析（实现）、以及所有权与数值类型的边界（取舍）。

## 先讲个场景
### 为什么用抽象类统一三种动作

faiss 有几十种索引实现（flat、IVF、HNSW、PQ…），若各写各的接口，上层就无法换实现不换调用。Index 只定三件事：train（准备）、add（添加）、search（查询）。子类只管距离与结构。

### 内存契约：紧凑 row-major

x[i*d+j] 是第 i 个向量的第 j 维 —— 所有 Index 实现共享这个布局。它决定了 API 的输入是一段连续 float 内存加维度 d，也决定了内部可直接 reinterpret。

### 场景四：IDMap2 包装

index_factory(d, IDMap2,Flat) —— 解析到 IDMap2 后缀时，递归构造子索引（Flat）并套上 IDMap2 包装器；own_fields 置 true 托管。

### 场景六：二进制索引用另一套工厂

index_binary_factory 用 sscanf 解析（BIVF、BHNSW、BHash、BFlat）—— 与浮点索引的正则解析分开。

### 场景七：用搜索参数做过滤

SearchParameters 的 IDSelector 让搜索只考虑部分 id —— 过滤逻辑由索引族各自决定怎么用它。

### 场景八：训练后再添加

IVF/PQ 这类索引要先 train（拿代表性样本学粗量化器与码本）—— is_trained 为 false 时 add 会抛异常。

### 场景九：索引描述串写错

index_factory 抛 could not parse index string —— 括号不配对则抛 unbalanced parentheses。

## 数据结构长什么样
faiss 把一切索引都收敛到 Index 这个抽象结构上。Index.h 的注释先规定数据布局：矩阵紧凑 row-major，x[i*d+j] 是第 i 个向量的第 j 维 —— 整个库的内存契约。

Index 的字段：int d（维度）、idx_t ntotal（向量数）、bool verbose、bool is_trained、MetricType metric_type、float metric_arg。构造函数把 is_trained 默认 true、metric_type 默认 METRIC_L2。

接口三组：train()（代表性样本上训练，默认空实现）；add()（纯虚，向量隐式获得 ntotal..ntotal+n-1 的标签）；search()（输出 distances 与 labels 两个并行数组）。train_ex/add_ex 接受 NumericType（Float32/Float16/UInt8/Int8），非 Float32 默认抛 unsupported numeric type。

SearchParameters：基类只有 IDSelector* sel（过滤选择器），所有权归调用方；析构是虚函数以支持 dynamic_cast；各索引族可定义自己的参数子类（如 SearchParametersIVF）。

### Index 的六个字段

int d（维度）、idx_t ntotal（向量数）、bool verbose、bool is_trained、MetricType metric_type、float metric_arg —— 构造函数把 is_trained 设 true、metric_type 设 METRIC_L2。

### 三组接口签名

train(idx_t n, const float* x) —— 默认空实现；add(idx_t n, const float* x) —— 纯虚，新向量获得标签 ntotal..ntotal+n-1；search(n, x, k, distances, labels) —— 输出两个并行数组。

### NumericType 与 ex 系列

train_ex / add_ex 接受 NumericType（Float32/Float16/UInt8/Int8）—— 非 Float32 默认抛 unsupported numeric type，让新数值类型必须被每个索引显式支持。

### SearchParameters 的结构

基类只有一个 IDSelector* sel（过滤选择器）—— 所有权归调用方；析构设为虚函数，支持 dynamic_cast 到子类（如 SearchParametersIVF）。

### IDSelector：过滤的接口

SearchParameters 基类的 sel 指向 IDSelector —— 一个「这个 id 要不要包含」的谓词。各索引族用它在搜索时跳过被过滤的向量。

### Index 的派生层次

Index 的子类：IndexFlat（平铺）、IndexIVF 系列（倒排）、IndexHNSW（图）、IndexPQ/IndexScalarQuantizer（量化）、IndexIDMap（包装）—— 组合索引把它们的指针相嵌。

### 组合索引的 own_fields 标志

包装器自己持子索引指针，并带 own_fields 标志说明是否兼职释放子对象 —— index_factory 里设 true 表示托管。

### MetricType 枚举

METRIC_INNER_PRODUCT、METRIC_L2 等 —— 决定距离语义；metric_arg 是额外参数。

### reconstruct 与 reconstruct_n

Index 还能把向量重建出来（reconstruct）—— 量化索引靠码本解码，flat 直接返回原向量。

### idx_t 的类型

idx_t 是 int64_t（64 位向量编号）—— 支持超过 20 亿个向量；ntotal 也是 idx_t。

### 访问内部码的接口

一些索引有访问器暴露内部码与码本 —— 便于导出与精确比较。

### FlatCodes 的码数组

许多量化索引继承 FlatCodes：codes 是一个连续字节数组（每向量固定码长）—— 这也是「紧凑」的延续。

### Index 的 toString

Index 可以描述自己（toString 打印索引类型与参数）—— 日志与调试用，与 index_factory 的描述串互相呼应。

### code_size 与 sa_code_size

FlatCodes 索引有 code_size（每向量码的字节数）—— 内存占用就是 ntotal 乘 code_size。

### remap_ids

IDMap 的映射表是一个 index 数组（i32/i64）—— remap_ids 把旧 id 换新 id。

### get_distance_computer

索引可以给出一个距离计算器（DistanceComputer）—— 单条查询与候选的精确距离。

### is_trained 的读写

is_trained 可以被子类在 train 里置 true —— 上层据此判断能否 add。

### 索引的 d 与 ntotal 校验

ntotal 只增不减（reset 时归零）—— 搜索返回的 labels 里 -1 表示「不足 k 个邻居」。


### verbose 与日志

verbose 打开后索引会在训练、添加、搜索时打印调试日志 —— 诊断慢查询的第一个开关。

## 一次操作里数据怎么变
index_factory(d, description, metric, own_invlists) 是唯一入口，内部 index_factory_sub 用正则逐段解析，把 IVF4096,PQ16 翻成「粗量化器 + 码描述」两级结构。

index_factory_sub 先处理 IDMap2/IDMap 后缀（两种顺序都认），递归给子索引套包装器并设 own_fields=true。随后进入 IVF 分支：comma 切开 → parse_coarse_quantizer 解析前半得到 quantizer、nlist、use_2layer；若 use_2layer 为真，正则 PQ 后跟数字与可选 nbits 解析出 M 与 nbits（缺省 8/1），构造 Index2Layer，quantizer.release() 转移所有权；否则 parse_IndexIVF 解析码描述并 fix_ivf_fields。

re_match 是 std::regex_match 的薄封装；find_matching_parentheses 用计数器找第一对匹配括号，不配对抛 unbalanced parentheses。解析失败统一抛 could not parse index string。

index_factory 本体一行：return index_factory_sub(...).release() —— 把 unique_ptr 转裸指针交给调用方。

### 一次 add 的路径

add(n, x)：x 是 n 行连续的 float（row-major）。实现把这批向量编码（量化/分桶/建图），并把标签分配为 ntotal..ntotal+n-1，最后 ntotal 增长 n。

### 一次 search 的路径

search(n, x, k, distances, labels)：对每个查询向量找 k 个最近邻 —— distances 与 labels 各是 n*k 的并行数组。距离由具体索引的距离实现给出。

### 一次 index_factory 的解析

解析入口拿 description 字符串，逐段 regex 匹配：先剥 IDMap 后缀 → 看是否 IVF → parse_coarse_quantizer → PQ 或其它码 → 组装索引对象。

### 一次括号配对检查

find_matching_parentheses(s, i0, i1, begin)：计数器 st 扫字符，遇到括号增减；st 归零即找到一对；途中 st<0 或扫完未闭合抛 unbalanced parentheses。

### 一次 train 的必要性

扁平索引不需要训练（is_trained 默认 true），所以 train() 是空实现 —— 调用它什么也不做；而 IVF/PQ 要先 train 才能 add。

### 一次镜像包装（IDMap）

IDMap 包装器把外部 id 映射到内部位置 —— index_factory 解析到 IDMap 时递归构造子索引并 own_fields=true。

### 一次 ntotal 的推进

add 把 ntotal 增加 n —— 之后新加入的向量标签从新的 ntotal 开始。search 返回的 labels 是这些标签。

### 一次 knn 的批量形状

distances 与 labels 的布局是 n 行 k 列（每个查询一行）—— 所以 k 变化时数组大小也跟着变。

### 一次 index_factory 失败

描述串写错（如 IVF 后面什么都没有）→ 抛 could not parse index string；括号没闭合 → unbalanced parentheses。

### 一次 reset 的清空

reset() 清空所有向量（ntotal 归零、结构清空）—— 之后可以重新 add。

### 一次 search 的并行

多查询可以并行（OpenMP）—— 每个查询独立遍历索引结构。

### 一次 range_search

range_search 给定半径，返回所有距离小于半径的候选 —— 结果是一个变长的结果包（RangeSearchResult）。

## 边界与常见误解
Index.h 的职责边界很薄：只声明接口与字段，不做任何距离计算 —— 距离实现各在 flat/ivf/hnsw 等子类。

参数对象生命周期永远不进入索引内部（所有权归调用方）。

旧接口不被替换：train_ex/add_ex 是对旧接口的扩展。

index_binary_factory 走平行的二进制分支（BIVF、BHNSW、BHash、BFlat），用 sscanf 而非正则 —— 浮点与二值 DSL 刻意分开。

- Index 不做距离计算

Index.h 只声明接口与字段 —— 距离的实现（L2/IP）在各子类（flat 系列、ivf、hnsw …），或由 metric_type 驱动。

- 参数对象的所有权

SearchParameters 的字段所有权归调用方 —— 参数对象的生命周期永远不进入索引内部。

- 二进制索引的 DSL 是另一套

index_binary_factory 用 sscanf（BIVF、BHNSW、BHash、BFlat），与浮点索引的正则解析刻意分开。

- 未训练就 add 会抛异常（is_trained 为 false 时）。
- 输入维度不匹配（x 的宽度不等于 d）不检查 —— 由调用方保证。

- add 的 x 不会被索引长期持有（索引自己另存编码/结构）。
- 没有被训练的索引的 is_trained 为 false，add 会检查。

- 多线程：OpenMP 并行时索引的读路径要保证线程安全（只读搜索是）。
- 距离结果是排好序的（按距离升序），labels 与之对应。

- 向量维度（d）是构造时固定的 —— 索引创建后不能改。

## 机制是什么
**faiss 把一切索引都收敛到 `Index` 这个抽象结构上。** `Index.h` 的注释先规定数据布局：矩阵总是紧凑的 row-major，`x[i * d + j]` 是第 i 个向量的第 j 维——**这是整个库的内存契约**，所有 Index 实现共享。

`Index` 持有五个字段：`int d`（维度）、`idx_t ntotal`（向量数）、`bool verbose`、`bool is_trained`、`MetricType metric_type` 与 `float metric_arg`。构造函数把 `is_trained` 默认设为 `true`，`metric_type` 默认 `METRIC_L2`——**「不需要训练的索引开箱即已训练」**。

接口分三组：`train()` 在代表性样本上训练（默认空实现）；`add()` 是纯虚函数，注释明确「向量隐式获得 `ntotal .. ntotal+n-1` 的标签」；`search()` 输出 `distances` 与 `labels` 两个并行数组。此外还有 `train_ex` / `add_ex` 用于 `NumericType`（Float32/Float16/UInt8/Int8），非 Float32 默认抛 `"unsupported numeric type"`——**新接口是对旧接口的扩展，不是替换**。

**第二个抽象是 `SearchParameters`**：基类只有一个 `IDSelector* sel`，注释写「Ownership of the object fields is always to the caller」；析构函数故意写成虚函数「make sure we can dynamic_cast this」。**这让每个索引族可以定义自己的参数子类**（如 `SearchParametersIVF`），并把过滤选择器统一放在基类。

**第三个机制面是字符串工厂** `index_factory.cpp`。文件开头自嘲「Lots of regex parsing code」。`index_factory(d, description, metric, own_invlists)` 是唯一入口，内部 `index_factory_sub` 用正则逐段解析，把 `IVF4096,PQ16` 这样的描述翻译成「粗量化器 + 码描述」两级结构，**让复合索引的构造从 C++ 调用变成一行配置**。

## 怎么实现的
**`Index.h` 的职责边界很薄**：它只声明接口与字段，不做任何距离计算。`SearchParameters` 的注释强调调用方持有字段所有权——**参数对象生命周期永远不进入索引内部**。`Index::train_ex` 只处理 Float32，其余抛异常；`Index::add_ex` 同理。这种「窄入口 + 显式错误」让新数值类型必须被每个索引显式支持。

**`index_factory.cpp` 的解析是分层递归的。** `re_match(s, pat, sm)` 是 `std::regex_match` 的薄封装；`find_matching_parentheses(s, i0, i1, begin)` 用计数器 `st` 找第一对匹配的括号，遇到 `st < 0` 抛 `"unbalanced parentheses"`，扫完仍未闭合抛带 `st` 的错误——**这是「字符串 DSL 的括号语法必须有精确报错」**。

`index_factory_sub` 的主体先处理 `IDMap2` / `IDMap` 后缀（正则 `"(.+),IDMap2"` 与 `"IDMap2,(.+)"` 两种顺序都认），递归给子索引套上包装器并设 `own_fields = true`。随后进入 IVF 分支：先用 `comma = description.find(',')` 切开，`parse_coarse_quantizer` 解析前半得到 `quantizer`、同时回填 `nlist` 与 `use_2layer`；若 `use_2layer` 为真，正则 `"PQ([0-9]+)(x[0-9]+)?"` 解析出 `M` 与 `nbits`（缺省 8/1），构造 `Index2Layer`，`quantizer.release()` 把所有权转移。否则 `parse_IndexIVF` 解析逗号后的码描述，返回 `fix_ivf_fields(index_ivf)` 做最终字段修正。解析失败统一抛 `"could not parse index string %s"`。

**`index_factory` 本体只有一行**：`return index_factory_sub(...).release();`——**工厂把 `unique_ptr` 转成裸指针交给调用方**，所有权纪律在接口层一次说清。`index_binary_factory` 走平行的二进制分支（`BIVF%d_HNSW%d`、`BHNSW%d`、`BHash%dx%d`、`BFlat`），用 `sscanf` 而非正则——**浮点索引与二值索引的 DSL 实现刻意分开**。

## 关键取舍
**源码事实：** `faiss/Index.h`（441 行）定义 `struct Index`，字段 `d` / `ntotal` / `is_trained` / `metric_type`，`add()` 为纯虚，`train_ex` / `add_ex` 仅接受 `Float32`；`SearchParameters` 只有 `IDSelector* sel` 且注释「Ownership of the object fields is always to the caller」。`faiss/index_factory.cpp`（1407 行）的 `find_matching_parentheses` 在 `st < 0` 时抛 `"unbalanced parentheses"`，`index_factory_sub` 用 `re_match` 识别 `IDMap` 包装、用 `find(',')` 切 IVF 两级描述，`index_factory` 一行 `index_factory_sub(...).release()`。

**架构推论：** 「抽象基类只放字段与虚函数」让 `IndexFlat` / `IndexIVF` / `IndexHNSW` 可以完全异构地实现，而调用方只认一套接口。

**架构推论：** 「参数对象是独立类型 + 动态转换」是可扩展的旋钮通道，但代价是调用方必须知道每个索引的参数子类——**类型安全与易用性的折中**。

**架构推论：** 「字符串 DSL」把索引配置变成一行文本，便于实验与持久化；但正则解析没有 AST，错误信息只能是抛异常文本。

**架构推论：** 「unique_ptr 转裸指针」让所有权转移显式，却把释放责任完全交给调用方——C API 与 Python 绑定必须自己补一层 RAII。

**而有一处主核明显更强：「配置来源与索引状态要能被查询」。** faiss 的工厂字符串构造完索引后不保留原始描述，`is_trained` 只是一个布尔位；主核有 `pg_settings.source`（配置来自哪）、`pg_index.indisvalid`（索引是否可用），能回答「这个索引为什么长这样、现在能不能用」。

对 agent 工程最直接的价值有五条。其一，**接口要薄到只表达本质动作**：训练/添加/搜索三类动作足够撑起整个库。其二，**参数对象与主体对象分离**：旋钮可扩展且不污染核心。其三，**所有权在接口层一次说清**：`release()` 比隐式约定可靠。其四，**DSL 要有精确报错**：括号不平衡要指出位置与原因。其五，**配置要可回读**：agent 的索引配置必须可持久化、可审计。

## 源码落点
| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/Index.h` | `Index` | 统一索引抽象（441 行） |
| `faiss/Index.h` | `SearchParameters` | 搜索参数基类 + 选择器 |
| `faiss/Index.h` | `MetricType` | 距离度量枚举 |
| `faiss/index_factory.cpp` | `index_factory` | 字符串工厂唯一入口 |
| `faiss/index_factory.cpp` | `find_matching_parentheses` | DSL 括号配对检查 |

## 参考
- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss 源码：Index.h](https://github.com/facebookresearch/faiss/blob/main/faiss/Index.h)
- [faiss Wiki：Index 与工厂](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系
faiss 的 `Index` 抽象与主核（多模态数据库内核 `engine/db/`）在「**用一层薄接口统一多种存储/检索实现**」这个问题上同构——主核用 `IndexAmRoutine` 做同样的事。

**「Index 基类只声明接口」对应主核的 `index_am.h` / `vector_am.h`：访问方法以函数指针表的形式暴露能力**，上层执行器不关心底层是 B+tree、HNSW 还是向量暴力扫描。faiss 用 C++ 虚函数实现同一分层，两者本质相同。

**「SearchParameters 独立对象」对应主核的 `pg_settings.source` 式旋钮**：参数与主体分离，主核把配置来源写进系统视图，faiss 则通过 `dynamic_cast` 到具体参数子类——**可查询性上主核更强**。

**「index_factory 的字符串 DSL」对应主核的 `CREATE INDEX ... USING hnsw (...) WITH (m=16)`**：都是把索引结构参数化。主核把参数存进 `pg_class` / `pg_index` 系统表并可通过 catalog 查询；faiss 解析完即丢掉原始字符串——**「配置要能回读」是 faiss 的差距**。

**「new/explicit ownership」对应主核的 latch/lock 成对纪律**：主核要求每个入口成对 `latch_lock()` / `latch_unlock()`，faiss 用 `release()` 转移所有权，都是把生命周期责任显式化。

**「二进制索引与浮点索引分开工厂」对应主核的模态隔离纪律**：`engine/db/src/modalities/` 各模态之间禁止互相 include，faiss 的 `index_binary_factory` 与 `index_factory` 也刻意分成两条解析路径。

对 agent 工程最直接的价值有五条。其一，**接口要薄**：只定义训练/添加/搜索三类动作。其二，**参数对象分离**：旋钮可扩展。其三，**所有权显式**：`release()` 优于隐式约定。其四，**DSL 报错要精确**：括号不平衡要指出原因。其五，**配置要可回读**：agent 的索引配置必须持久化、可审计。
