---
project: faiss
feature: index-factory
title: index_factory 字符串工厂：一行 DSL 拼出复合索引
page_type: feature
schema_version: 2
refs:
  - path: faiss/index_factory.cpp
    symbols: [index_factory, index_factory_sub, re_match, find_matching_parentheses, parse_VectorTransform, parse_coarse_quantizer, parse_IndexIVF, parse_other_indexes, fix_ivf_fields, parse_nlist, mres_to_int]
  - path: faiss/index_factory.h
    symbols: [index_factory, index_binary_factory]
  - path: faiss/IndexIDMap.h
    symbols: [IndexIDMap, IndexIDMap2]
  - path: faiss/IndexPreTransform.h
    symbols: [IndexPreTransform, prepend_transform]
  - path: faiss/IndexRefine.h
    symbols: [IndexRefine, IndexRefineFlat]
  - path: faiss/impl/FaissAssert.h
    symbols: [FAISS_THROW_FMT, FAISS_THROW_IF_NOT_FMT]
---

# index_factory 字符串工厂：一行 DSL 拼出复合索引

## 先讲个场景

你只有一行配置的空间。配置文件里只能塞一个字符串，不能写 C++ 代码，也不能传一堆结构体字段。你想告诉 faiss：先做 PCA 把 256 维降到 64 维，再用 4096 个粗中心做倒排，每个向量用 16 段乘积量化压成 16 字节，最后再套一层外部 ID 映射。写成 `PCAR64,IVF4096,PQ16,IDMap`，一行就够了。你把它交给 `index_factory(d, desc, metric)`，拿回来一个 `Index*`，`train`、`add`、`search` 三步照旧。

但这一行的拼写顺序不是随便写的。你把 `IDMap` 挪到最前面写成 `IDMap,PCAR64,IVF4096,PQ16`，仍然能构造出同一个对象——因为工厂对 `IDMap` 前后缀都做了匹配。可你把 `IVF4096` 和 `PQ16` 对调成 `PQ16,IVF4096`，就会在解析末尾撞上一条 `could not parse index string` 异常。更隐蔽的是 `IVF4096,PQ16x8`：它能在 x86 上编过，但 `nbits = 8` 让每段子量化器需要 256 个中心，数据量不够时训练阶段才报错，而不是工厂阶段。

最令人困惑的一次是这样的：你写了 `IVF4096k,PQ16`，满心以为 `k` 是笔误，结果工厂老老实实构造出一个 `nlist = 4096 * 1024` 的索引，训练时直接把内存吃光。`parse_nlist` 把尾部的 `k` 当成千倍后缀，`M` 当成百万倍后缀，这不是拼写错误而是语法。

这一页讲的就是这一行字符串是怎么被吃掉的：`index_factory` 把 DSL 当正则匹配链而不是配置对象，按一套写死的优先级逐段剥离前缀，每剥一层就把剩余子串递归交给下一层；维度在预处理变换处被改写，参数在构造期校验，括号里的子串先被递归构造成索引再以 `Index0` 占位符回填。理解这套顺序，才能解释「为什么换顺序就报错」和「错误到底在哪一步抛」。

## 一句话职责

`index_factory` 是 faiss 的字符串到索引构造器：它接收维度 `d`、描述字符串 `description`、度量 `metric` 和 `own_invlists`，通过 `index_factory_sub` 的递归正则分派，把 `IDMap`、`Refine`、`VectorTransform`、括号子索引、IVF、HNSW、PQ、SQ 等前缀逐层翻译成具体的 `Index` 子类对象，并用 `unique_ptr` 交接所有权。

这一句话里最容易被低估的是「逐层」两个字。工厂并不一次性读懂整条描述，而是每剥一层就把剩余子串递归交给下一层；每一层只回答一个问题：我这个前缀在不在当前串的最外层。正因为如此，一条 `PCAR64,IVF4096,PQ16,IDMap` 会先被 IDMap 层看一眼、再被变换层改写维度、最后才落到 IVF 与 PQ 两级构造上。`index_factory` 自己不训练、不入库、不保证参数取值合理，它只保证字符串能被拆开并落到某个构造函数上；把「可构造」误当成「可用」是这一步最常见的误读。

<figure class="wiki-viz" data-viz="faiss-factory-parse-order" data-kind="flow-chart" data-title="index_factory_sub 的判定顺序：IDMap、Refine、PreTransform、括号、基本索引、HNSW、IVF 谁先被剥掉"></figure>

## 机制是什么

### 工厂把字符串当 DSL，而不是配置对象

大多数库的配置入口是结构体或键值对，字段顺序无关紧要。faiss 的工厂入口只有一个 `const char* description`，它是一套小型 DSL：逗号是分段符，前缀字母是操作码，紧跟的数字是参数，括号是嵌套边界。`IVF4096,PQ16` 里的 `IVF` 与 `PQ` 不是两个独立字段，而是两级构造指令——前者决定粗量化器与桶数，后者决定桶内码的形状。

这套 DSL 没有语法树，也没有独立的词法分析阶段。整个「解析」就是 `index_factory_sub` 函数体里一串顺序执行的 `re_match` 调用：每个分支拿整串描述跟一条正则表达式做 `std::regex_match`，命中就把自己那一段消费掉，把剩余子串递归传下去。所谓「优先级」就是代码里的书写顺序，没有声明表、没有注册表、没有可扩展点。想加一种新前缀，只能在 `index_factory.cpp` 里插一段新的 `if`。

### 两类前缀：包装器改造结构，基本索引产生叶子

工厂处理的前缀可以分成两族。第一族是**包装器**：`IDMap`、`IDMap2`、`Refine`、`RFlat`、`RefinePanorama(...)`、`MinMax,`、`MinMaxFP16,`、`IndexPreTransform` 的各种变换前缀。它们共同的特征是自己不持有向量，而是先递归构造一个子索引，再用 `new` 把子索引裹进自己的对象里，并把 `own_fields` 或 `own_refine_index` 置为 `true`。`IDMap` 甚至允许写在前面或后面两种形态——源码注释明说「it turns out it was used both as a prefix and a suffix」。

第二族是**基本索引**：`Flat`、`LSH`、`ZnLattice`、`SQ8`、`PQ16`、`RaBitQ`、`EDEN`、`HNSW`、`NSG`、`PiPNN`、各种 `IVF` 组合。它们落到 `new IndexXxx(...)` 上，是递归的终止条件。`parse_other_indexes` 处理无逗号的基本类型，`parse_IndexIVF` 处理逗号后半段的码描述，`parse_IndexHNSW` 等处理图索引变体。

### 正则的顺序就是语义优先级

`parse_other_indexes` 里有一条注释极其关键：`IndexSQFastScan (must be checked before IndexScalarQuantizer)`。因为 `sq_fs_pattern` 是 `sq_pattern` 加上 `fs` 后缀的变体，如果先匹配宽松的 `SQ8`，`SQ8fs` 就会被当成普通 `SQ8` 处理，FastScan 分支永远走不到。同样，`parse_IndexIVF` 里 `PQ16+8`（两阶段 IVFPQR）必须排在 `PQ([0-9]+)(x[0-9]+)?(np)?` 之后、而在更宽泛的匹配之前，否则 `+` 会被当成无法识别的尾巴。

这带来一条实用推论：DSL 的「语法」不是一组互斥的产生式，而是**有序的尝试序列**。同一段字符串可能被多条正则部分匹配，先命中哪条由源码行序决定。这也是为什么「换顺序就报错」不能靠查文档解决，只能回到 `index_factory.cpp` 读分支顺序。

### 维度不是常量，会被预处理变换改写

工厂入口参数 `d` 在整个解析过程中会被修改。`IndexPreTransform` 分支里有一段 while 循环：反复用 `([^,]+),(.*)` 取第一段，交给 `parse_VectorTransform` 试；一旦命中，就把 `d` 改成 `vts.back()->d_out`，再继续拆下一段。所以 `PCAR64,IVF4096,PQ16` 在进到 IVF 分支时，`d` 已经是 64 而不是最初的 256。源码注释明确写「should handle this first (even before parentheses) because it changes d」——这是顺序不能调换的硬理由：如果先处理括号里的子索引，子索引会拿到未降维的 `d`。

### 所有权靠 `unique_ptr` 逐级交接

`index_factory_sub` 的返回类型是 `std::unique_ptr<Index>`。包装器分支一律先递归拿到 `unique_ptr`，再由新对象 `.release()` 接管裸指针，同时设置 `own_fields = true`。IVF 分支更谨慎：`parse_IndexIVF` 注释写「we cannot release the quantizer until we know no error happens and destroys the owning index since in this path the index does not own quantizer」——粗量化器先以 `get()` 借给 `IndexIVF` 构造函数，直到确认码描述也能解析、索引对象构造成功，才 `quantizer.release()` 把所有权正式移交。这条顺序保证「解析失败时不泄漏」：异常抛出时 `unique_ptr` 析构，量化器被自动回收。

<figure class="wiki-viz" data-viz="faiss-factory-prefix-matrix" data-kind="matrix-grid" data-title="前缀与可拼索引类型的对应矩阵：Flat、PQ、SQ、HNSW、IVF 各占一格，参数缺失时在哪一格报错"></figure>

## 数据结构长什么样

### 三个小工具函数撑起整个解析

`index_factory.cpp` 的匿名命名空间里藏着三个基础工具，理解它们才能读懂后面所有分支。

`re_match(s, pat, sm)` 只有一行：`return std::regex_match(s, sm, std::regex(pat))`。注意用的是 `regex_match` 而不是 `regex_search`，所以每条模式必须匹配**整段**字符串；这也是为什么匹配 `Flat` 时可以直接写 `description == "Flat"`，而匹配 `IVF4096,PQ16` 时模式必须写成 `IVF([0-9]+[kM]?)(,.+)?` 这种带尾巴的形式。代价是每次调用都现构造一个 `std::regex`，解析一条长描述会重复编译正则上百次——工厂不是热路径，所以没人优化它。

`mres_to_int(mr, deflt, begin)` 负责把 `std::smatch` 里的捕获组转成整数：组为空时返回默认值 `deflt`（通常 `-1`），非空时从 `begin` 位置开始 `std::stoi`。`begin = 1` 是常见写法，用来跳过 `x8` 里的字母 `x`。`std::stoi` 不检查剩余字符，所以 `PQ16abc` 这类串会在后续分支里以「could not parse」收场，而不是在 `stoi` 处抛。

`find_matching_parentheses(s, i0, i1, begin)` 用一个整数栈 `st` 扫字符串：遇到 `(` 记下第一个位置并加一，遇到 `)` 减一，减到零就记下右括号位置返回；如果减到负数抛 `"factory string %s: unbalanced parentheses"`，扫完仍未闭合抛带 `st=%d` 的版本。它只认嵌套深度，不认内容，所以 `Refine(IVF4096,PQ16)` 里的逗号不会被误当成外层分段符。

### 描述字符串的分段结构

一条完整描述在工厂眼里是这样被切开的：

| 片段 | 例子 | 由谁消费 | 副作用 |
|---|---|---|---|
| 包装器前缀/后缀 | `IDMap,`、`Refine(...)`、`MinMax,` | `index_factory_sub` 前几个分支 | 递归构造子索引，设置 `own_fields` |
| 预处理变换 | `PCAR64`、`L2norm`、`OPQ16_64`、`Pad512` | `parse_VectorTransform` | 改写 `d`，收集到 `vts` 向量 |
| 括号子索引 | `(IVF1024,Flat)` | `find_matching_parentheses` + 递归 | 替换成 `Index0`/`Index1` 占位 |
| 粗量化器 | `IVF4096`、`IMI2x8`、`Residual8x8` | `parse_coarse_quantizer` | 写出 `nlist`，构造量化器 |
| 码描述 | `PQ16`、`SQ8`、`Flat`、`PQ16np` | `parse_IndexIVF` | 构造具体 `IndexIVF` 子类 |
| 图索引主体 | `HNSW32`、`NSG64`、`PiPNN64` | `parse_IndexHNSW` 等 | 把 `_` 或 `,` 后的串当码描述 |

### 包裹器家族的字段

`IndexIDMap` 与 `IndexIDMap2` 都定义在 `faiss/IndexIDMap.h`，构造函数只接收一个 `Index*`；工厂把 `own_fields = true` 设上，于是外部 id 数组的生命周期跟着包装器走。`IndexRefine` 与 `IndexRefineFlat` 定义在 `faiss/IndexRefine.h`，前者需要显式的 refine 索引并设置 `own_refine_index = true`，后者传 `nullptr` 让 refine 阶段直接读原始向量。`IndexPreTransform` 定义在 `faiss/IndexPreTransform.h`，工厂先 `new IndexPreTransform(sub_index.get())`，再在逆序的 while 循环里调用 `prepend_transform`，把 `vts` 里的变换一个个塞回链头——逆序是为了让字符串里从左到右的变换顺序在对象里保持从左到右。

### 三张参数映射表

`sq_types` 是一个 `std::map<std::string, ScalarQuantizer::QuantizerType>`，把 `SQ8` 映射到 `QT_8bit`、`SQ4` 到 `QT_4bit`、`SQfp16` 到 `QT_fp16`、`SQ8_direct` 到 `QT_8bit_direct`，还包含 `SQtqmse`、`SQtq` 系列共十余项。`sq_pattern` 是把这些键用 `|` 拼起来的大正则，`sq_fs_pattern` 只取其中支持 FastScan 的五种再拼上 `fs(_[0-9]+)?`。

`aq_search_type` 把 `_Nfloat`、`_Nnone`、`_Nqint8`、`_Nqint4` 等后缀映射到 `AdditiveQuantizer::Search_type_t`；`aq_def_pattern` 与 `aq_norm_pattern` 分别描述加性量化的子空间定义与归一化后缀。`paq_def_pattern` 则是三段数字 `nsplits x Msub x nbit`。这些字符串常量是 DSL 的「词表」，所有分支都通过它们做 matching，所以改一个模式串会同时影响多个索引族。

### 宏控分支不是无条件可用

`parse_coarse_quantizer`、`parse_IndexIVF`、`index_factory_sub` 里都夹着 `#ifdef FAISS_ENABLE_SVS`、`#ifdef FAISS_ENABLE_DISK_IVF` 这样的编译开关。`IVF4096_SVSVamana32` 和 `RaBitQSSD4_128` 这类前缀只有在对应宏打开时才存在；宏关闭时它们落到最后的 `could not parse index string` 异常。字符串写得对但二进制没编对应模块，是最常见的「换环境就跑不起来」原因。

## 怎么实现的

### 第一步：`index_factory` 只是一层薄薄的函数转发

公开入口 `index_factory(int d, const char* description, MetricType metric, bool own_invlists)` 的函数体只有一行：

```cpp
return index_factory_sub(d, description, metric, own_invlists).release();
```

它不做校验、不记日志、不缓存结果。真正的工作全在匿名命名空间里的 `index_factory_sub`，其签名是 `std::unique_ptr<Index> index_factory_sub(int d, std::string description, MetricType metric, bool own_invlists = true)`。注意 `description` 按值传参：每一层递归都会拿到一份独立副本，可以放心地用 `description = sm[sm.size() - 1]` 改写剩余子串，而不影响调用方。全局变量 `index_factory_verbose` 控制是否打印解析轨迹；打开后能在 `parse_VectorTransform`、括号归一化、`parse_IndexHNSW` 等处看到 `begin parse VectorTransforms`、`prepend trans X -> Y`、`after () normalization` 这些行，调 DSL 时非常有用。

### 第二步：IDMap 的前后缀双形态最先被剥掉

`index_factory_sub` 的前两个分支处理 `IDMap2` 和 `IDMap`，每个都写两条正则：`(.+),IDMap2` 与 `IDMap2,(.+)`。这是全函数里唯一显式支持同一操作符前后两种位置的分支。命中后递归构造子索引，`new IndexIDMap2(子索引.release())`，然后设 `own_fields = true` 返回。

这里有个容易被忽略的捕获组约定：两条正则都只有一个捕获组，所以无论前缀形态还是后缀形态，`sm[1].str()` 都是「去掉 IDMap 后的剩余描述」。这解释了为什么 `IDMap,IVF4096,PQ16` 与 `IVF4096,PQ16,IDMap` 殊途同归——两条正则分别命中，但递归参数完全一样。`IDMap2` 排在 `IDMap` 之前也是必要的：模式 `(.+),IDMap` 用 `regex_match` 全串匹配，`IVF4096,PQ16,IDMap2` 的结尾是 `IDMap2` 不是 `IDMap`，所以不会误命中，但把更具体的放前面仍是稳妥的顺序。

### 第三步：Refine 家族按参数形态分三路

`RefinePanorama` 分支匹配 `(.+),RefinePanorama\\((.+)\\)`：第一个捕获组是过滤索引描述，第二个是重排索引描述，两者分别递归构造后交给 `IndexRefinePanorama` 构造函数。

紧随其后的 `RFlat` 分支匹配 `(.+),RFlat` 或 `(.+),Refine\\((.+)\\)`。源码用 `sm.size() == 3` 区分：带括号的 `Refine(...)` 会产生三个捕获组（整体 + 两个子组），走 `new IndexRefine(filter_index.release(), refine_index.release())` 并设 `own_refine_index = true`；`RFlat` 只有一个捕获组，走 `new IndexRefineFlat(filter_index.release(), nullptr)`。两条路最后都设 `index_rf->own_fields = true`。`FAISS_ASSERT(index_rf != nullptr)` 只是防御性断言，两条分支都已赋值。

### 第四步：PreTransform 必须在括号之前处理

这是整个函数里唯一带 while 循环的预处理段：

```cpp
std::vector<std::unique_ptr<VectorTransform>> vts;
VectorTransform* vt = nullptr;
while (re_match(description, "([^,]+),(.*)", sm) &&
       (vt = parse_VectorTransform(sm[1], d))) {
    description = sm[sm.size() - 1];
    vts.emplace_back(vt);
    d = vts.back()->d_out;
}
```

`([^,]+),(.*)` 每次取逗号前的第一段试变换，命中就把剩余段写回 `description`，把变换对象存进 `vts`，并把 `d` 更新为 `d_out`。`PCA(W?)(R?)([0-9]+)` 里 `W` 表示 whitening、`R` 表示旋转；`L2[nN]orm` 生成 `NormalizationTransform(d, 2.0)`；`RR([0-9]+)?` 生成 `RandomRotationMatrix`；`HR(k?)([0-9]+)?` 生成 `HadamardRotation`；`ITQ([0-9]+)?` 生成 `ITQTransform`；`OPQ([0-9]+)(_[0-9]+)?` 生成 `OPQMatrix`；`Pad([0-9]+)` 生成 `RemapDimensionsTransform(d, std::max(d_out, d), false)`。

循环结束后如果 `vts` 非空，就用更新后的 `d` 递归解析剩余描述得到 `sub_index`，再 `new IndexPreTransform(sub_index.get())` 包起来、`own_fields = true`、`sub_index.release()`，最后逆序 `prepend_transform`。源码注释「even before parentheses because it changes d」是这条顺序的唯一理由：括号里的子索引必须用变换后的维度构造，否则 `PQ16` 会按原始维度切分子空间。

### 第五步：括号归一化把嵌套压平成 `Index0`/`Index1`

处理完变换后，函数进入括号循环：

```cpp
int begin = 0;
while (description.find('(', begin) != std::string::npos) {
    int i0, i1;
    find_matching_parentheses(description, i0, i1, begin);
    std::string sub_description = description.substr(i0 + 1, i1 - i0 - 1);
    size_t no = parenthesis_indexes.size();
    parenthesis_indexes.push_back(
            index_factory_sub(d, sub_description, metric));
    description = description.substr(0, i0 + 1) + "Index" +
                  std::to_string(no) + description.substr(i1);
    begin = i1 + 1;
}
```

每一对括号里的子串被递归构造成一个 `Index`，存进 `parenthesis_indexes`；原串里的 `(...)` 被替换成 `Index0`、`Index1` 这样的占位符。`begin = i1 + 1` 让下一轮从右括号之后继续扫，所以多个括号按从左到右编号。这一步让后续的 `parse_coarse_quantizer` 能写死一条 `IVF([0-9]+[kM]?)\\(Index([0-9])\\)` 模式，把 `IVF4096(Index0)` 解释成「用第 0 个括号索引当粗量化器」，并 `FAISS_ASSERT` 编号在范围内，再 `parenthesis_indexes[no].release()` 取出所有权。

括号不匹配的错误在 `find_matching_parentheses` 里抛，文案分两种：`unbalanced parentheses`（右括号多于左括号）和 `unbalanced parentheses st=%d`（扫到结尾还留着未闭合的左括号，`st` 是剩余深度）。这是 DSL 语法错误的第一个抛点，早于任何参数校验。

<figure class="wiki-viz" data-viz="faiss-factory-peel" data-kind="step-machine" data-title="IVF4096,PQ16 被逐段剥离的推进过程：每剥一层剩余子串交给下一层工厂"></figure>

### 第六步：`parse_other_indexes` 吞掉所有无逗号基本类型

归一化后的描述先送给 `parse_other_indexes`，它用一串 `re_match` 顺序尝试：`description == "Flat"` 直接 `new IndexFlat(d, metric)`；`FlatL2Panorama([0-9]+)(_[0-9]+)?` 与 `FlatIPPanorama` 各自校验度量类型后构造 Panorama 变体；`LSH([0-9]*)(r?)(t?)` 要求 `METRIC_L2`，三个捕获组分别控制位数、是否旋转、是否训练阈值；`ZnLattice([0-9]+)x([0-9]+)_([0-9]+)` 构造 `IndexLattice`。

接下来是量化器：`sq_fs_pattern` 先于 `sq_pattern` 匹配，命中 `IndexSQFastScan`；普通 `SQ` 命中 `IndexScalarQuantizer`；`PQ([0-9]+)(x[0-9]+)?(np)?` 构造 `IndexPQ` 并按 `np` 后缀决定 `do_polysemous_training`；`PQ([0-9]+)x4fs(_[0-9]+)?` 构造 `IndexPQFastScan`。加性量化家族用拼出来的模式串匹配 `RCQ`、`RQ`、`LSCQ`、`LSQ`、`PRQ`、`PLSQ` 以及各自的 `x4fs` 变体。最后是 `RaBitQ`、`EDEN`、`RaBitQfs`。全部落空时返回 `nullptr`，把机会让给后面的图索引分支。

### 第七步：图索引用两个分隔符兼容历史写法

`parse_other_indexes` 返回空后，依次尝试 `HNSW([0-9]*)([,_].*)?`、`NSG([0-9]*)([,_].*)?`、`PiPNN([0-9]*)([,_].*)?` 三条模式。源码注释写「it was unclear in the old version that the separator was a `,` so we support both `_` and `,`」——`HNSW32_Flat` 与 `HNSW32,Flat` 等价。数字缺省时分别取默认 `M = 32`、`R = 32`、`R = 64`（都通过 `mres_to_int` 传默认值实现）。

第二个捕获组 `[,_].*` 的首字符是分隔符，`code_string = sm[2].str().substr(1)` 把它去掉；空串是 `Flat` 的同义词。随后调用 `parse_IndexHNSW(code_string, d, metric, hnsw_M)` 等函数解析码描述，若返回空则 `FAISS_THROW_IF_NOT_FMT` 抛 `could not parse HNSW code description %s in %s`。`SVS` 分支夹在 `#ifdef FAISS_ENABLE_SVS` 里，模式 `SVS((?:Flat|Vamana|IVF).*)`，交给 `parse_IndexSVS`。

### 第八步：MinMax 包裹器用字符串前缀判断，不走正则

`description.compare(0, 7, "MinMax,") == 0` 与 `compare(0, 11, "MinMaxFP16,") == 0` 两个分支用朴素的字符串前缀比较而不是 `re_match`。它们先找到第一个逗号，把逗号后的子串递归构造成子索引，再 `new IndexRowwiseMinMax(...)` 或 `new IndexRowwiseMinMaxFP16(...)` 并设 `own_fields = true`。这两个分支排在 HNSW 之后、IVF 之前，因为 `MinMax,Flat` 这类串不会被前面的基本索引分支命中。

### 第九步：IVF 被拆成粗量化器与码描述两段

IVF 分支先找第一个逗号：`size_t comma = description.find(',')`，`coarse_string` 是逗号前的部分。它把 `description.substr(0, comma)`、`d`、`metric`、`parenthesis_indexes`、`nlist`、`use_2layer` 一起交给 `parse_coarse_quantizer`。这个函数自己也用一串 `re_match`：

- `IVF([0-9]+[kM]?)`：`nlist = parse_nlist(...)`，量化器是 `new IndexFlat(d, mt)`。
- `IMI2x([0-9]+)`：`nlist = 1 << (2 * nbit)`，量化器是 `MultiIndexQuantizer(d, 2, nbit)`，并用 `FAISS_THROW_IF_NOT_MSG` 拒绝非 `METRIC_L2`。
- `IVF([0-9]+[kM]?)_HNSW([0-9]*)`、`_NSG([0-9]+)`、`_PiPNN([0-9]*)`：分别构造 `IndexHNSWFlat`、`IndexNSGFlat`、`IndexPiPNNFlat` 作为粗量化器。
- `IVF([0-9]+[kM]?)\\(Index([0-9])\\)`：取回第 `no` 个括号索引。
- `Residual([0-9]+)x([0-9]+)` 与 `Residual([0-9]+)`：都设 `use_2layer = true`，前者 `nlist = 1 << (M * nbit)`，后者 `nlist = mres_to_int(...)`，量化器分别是 `MultiIndexQuantizer` 与 `IndexFlatL2`，都要求 `METRIC_L2`。

`parse_nlist` 只认两个后缀：尾部 `k` 弹出后乘 1024，尾部 `M` 弹出后乘 1048576，然后 `std::stoi`。所以 `IVF4096k` 得到 `nlist = 4194304`，这就是场景里内存被吃光的原因。

### 第十步：`use_2layer` 走 Index2Layer，其余走 parse_IndexIVF

只有 `comma != std::string::npos && quantizer.get()` 才进入第二段：`code_description = description.substr(comma + 1)`。这一步的守卫很关键——逗号不存在说明整串是一个无逗号基本类型（早已被 `parse_other_indexes` 处理），量化器为空说明粗量化器段无法识别（`parse_coarse_quantizer` 返回 `nullptr`），两种情形都不该进入 IVF 构造。

若 `use_2layer` 为真，工厂要求码描述匹配 `PQ([0-9]+)(x[0-9]+)?`，`M = sm[1]`、`nbit = sm[2]` 缺省 8，然后 `new Index2Layer(quantizer.get(), nlist, M, nbit)`，`quantizer.release()`，并设置 `q1.own_fields = true` 与 `q1.quantizer_trains_alone = get_trains_alone(q1.quantizer)`。若模式不匹配，抛 `could not parse 2 layer code description %s in %s`。`Residual8x8,PQ16` 是典型例子：两层量化器先把 256 维压成 2^64 个桶的稀疏空间，再在桶内用 PQ16 编码，工厂只负责把这串参数翻译进 `Index2Layer` 的构造函数，不评估 `nlist` 是否现实。

否则调用 `parse_IndexIVF(code_description, quantizer, nlist, metric, own_invlists)`。它按 `Flat`、`FlatDedup`、`FlatPanorama(...)`、`ivf_sq_fs_pattern`、`sq_pattern`、`PQ([0-9]+)(x[0-9]+)?(np)?`、`PQ([0-9]+)\\+([0-9]+)`、`PQ([0-9]+)x4fs(r?)(_[0-9]+)?`、加性量化家族、`(ITQ|PCA|PCAR)([0-9]+)?,SH(...)`、`RaBitQSSD`、`RaBitQ`、`EDEN`、`RaBitQfs` 的顺序尝试，构造对应的 `IndexIVF` 子类。`IVFPQR` 明确要求 `METRIC_L2`，否则抛 `IVFPQR not implemented for inner product search`； spectral hash 分支的 `period` 缺省是 `-1e10`，注释解释这相当于简单阈值化。全部落空返回 `nullptr`，外层抛 `could not parse code description %s in %s`。

### 第十一步：`fix_ivf_fields` 收尾三件事

IVF 构造成功后还要经过 `fix_ivf_fields`：把 `quantizer_trains_alone` 设为 `get_trains_alone(index_ivf->quantizer)`，把 `cp.spherical` 设为 `metric_type == METRIC_INNER_PRODUCT`，把 `own_fields = true`。这三行决定了训练阶段粗量化器怎么被喂数据，是工厂最容易被忽略的副作用：同一段 `IVF4096,Flat`，换一个粗量化器前缀，`quantizer_trains_alone` 就从 0 变成 2。

`get_trains_alone` 的判断完全靠 `dynamic_cast`：`IndexFlat` 返回 0，表示聚类时直接用原向量训 k-means；`MultiIndexQuantizer` 与 `ResidualCoarseQuantizer` 返回 1，表示量化器本身就是多级的、只需量化而不用再聚类；`IndexHNSWFlat` 返回 2，`#ifdef FAISS_ENABLE_SVS` 下的 `IndexSVSVamana` 也返回 2；其余一切「复杂索引」落到默认的 2，注释写得很直白——we assume they can't be used as a kmeans index。这条默认分支意味着，用户往 `IVF4096(Index0)` 里塞一个自定义粗量化器时，工厂会保守地把它当「不能直接当 k-means 分配器」处理，训练路径与 `Flat` 粗量化器完全不同，而字符串本身一个字都没变。`cp.spherical` 那一行则把度量类型 baked 进聚类参数：内积时把质心当球面上的方向做归一，L2 时不动。这是工厂里少数几处「度量类型影响索引内部字段」的地方，其余分支只是把 `metric` 透传给构造函数。

### 第十二步：类模板与二进制工厂是两条平行线

`index_factory_sub` 只服务浮点索引。`index_binary_factory(d, description, own_invlists)` 是另一条独立入口：它自己处理 `IDMap2`/`IDMap` 包裹（同样前后缀双形态），然后落到二进制索引分支，不经过 `index_factory_sub`，也不认识 `PQ`、`SQ` 这些浮点前缀。把 `PQ16` 传给 `index_binary_factory` 会在它自己的兜底处抛错，而不是在浮点工厂的 `could not parse index string` 处。两条函数共享 `re_match` 风格与 `own_fields` 约定，但解析链彼此隔离——这是理解「为什么二进制索引 DSL 词表小得多」的关键。

另一个容易被忽略的边界是 `description` 的编码与空白。所有正则都不跳过空白，`"IVF4096, PQ16"`（逗号后带空格）里的 `" PQ16"` 前导空格会让 `PQ` 模式落空，最终抛 `could not parse code description`。工厂不 trim、不 normalize，字符串必须与模式逐字对齐。这条纪律和上一条一起说明：这个 DSL 是「写给人看的正则输入」，不是容错的配置文件解析器。

### 第十三步：三类错误落在三个不同时刻

把错误按时机分，能解释大部分「为什么改了个数字就崩」的困惑。

**解析期错误**由 `re_match` 全盘落空触发：`find_matching_parentheses` 的两种括号不平衡、IVF 两段中 `FAISS_THROW_IF_NOT_FMT` 的 `could not parse code description`、函数末尾兜底的 `could not parse index string %s`。它们都发生在构造任何索引之前（或量化器已构造但尚未被接纳时），异常文案里带着原始描述串，最容易定位。

**构造期错误**来自具体索引的构造函数：维度与子空间数不匹配（例如 `PQ16` 要求 `d % 16 == 0`，不满足时 `ProductQuantizer::set_derived_values` 抛）、`nlist` 过大、`nbits` 超出量化器支持范围。工厂只负责把数字解析出来，不做取值校验。

**训练期错误**来自 `train`：码本训练样本不足、聚类不收敛。`IVFPQR` 与 `IMI2x` 的内积不兼容在构造期就被拒，但 `IVF4096k,PQ16` 这种「规模爆炸」组合解析与构造都成功，只在训练时把内存吃光。工厂的契约到此为止：**保证可拆解，不保证可运行**。区分这三类错误，是调试工厂字符串时唯一可靠的思路——先看异常文案里有没有原始描述串，有则是解析期，没有再看是构造期参数还是训练期数据。

把十三步连起来看，`index_factory_sub` 的本质是一个「按顺序尝试、命中即递归、全落空则抛错」的解析器。它没有任何一处试图理解整条描述的全局语义：每一步只回答「当前最外层是不是我」，把剩余部分交给下一层。这种局部性正是它能用不到三百行覆盖二十多个索引族的原因，也是它的边界——全局一致性（维度是否够分、桶数是否过量、度量是否兼容）只能落在构造期与训练期，由更了解具体索引的对象来把关。读懂这一点，就能解释为什么这一页既要把分支顺序背熟，又不能指望工厂替你拦住所有错误。

<figure class="wiki-viz" data-viz="faiss-factory-error-stages" data-kind="state-diff" data-title="维度不匹配与参数越界的两种报错差异：解析末尾、构造期、训练期三个失败窗口"></figure>

## 一次操作里数据怎么变

以 `d = 256`、`description = "PCAR64,IVF4096,PQ16,IDMap"`、`metric = METRIC_L2` 为例，跟踪每次递归时 `description` 与 `d` 的变化。表里只记关键状态，不记临时变量。

| 步 | 进入分支 | 当前 `description` | 当前 `d` | 产生的对象 |
|---|---|---|---|---|
| 0 | `index_factory` | `PCAR64,IVF4096,PQ16,IDMap` | 256 | — |
| 1 | IDMap 后缀命中 | `PCAR64,IVF4096,PQ16` | 256 | 暂记 `IDMap` 包裹 |
| 2 | PreTransform while 命中 `PCAR64` | `IVF4096,PQ16` | **64** | `PCAMatrix(256,64,0,true)` 入 `vts` |
| 3 | 括号循环 | `IVF4096,PQ16` | 64 | 无括号，`parenthesis_indexes` 为空 |
| 4 | `parse_other_indexes` | `IVF4096,PQ16` | 64 | 返回 `nullptr` |
| 5 | HNSW/NSG/PiPNN | 同上 | 64 | 均不匹配 |
| 6 | IVF 粗量化器段 | `IVF4096` → `nlist=4096` | 64 | `IndexFlat(64, L2)` |
| 7 | IVF 码描述段 | `PQ16` | 64 | `IndexIVFPQ(64, quantizer, 4096, 16, 8, L2)` |
| 8 | `fix_ivf_fields` | — | 64 | `quantizer_trains_alone=0`、`cp.spherical=false`、`own_fields=true` |
| 9 | PreTransform 收尾 | — | 64 | `IndexPreTransform(IVFPQ)`，`prepend_transform(PCAMatrix)` |
| 10 | IDMap 收尾 | — | 64 | `IndexIDMap(IndexPreTransform)`，`own_fields=true` |

第 2 步是整张表里唯一改写 `d` 的地方。如果把它挪到第 5 步之后，`PQ16` 会以 `d = 256` 构造，`dsub = 16`，恰好整除；表面看不出错，但 PCA 输出只有 64 维，`add` 时 `PCAMatrix` 把 256 维输入变成 64 维，下游 `IndexPQ` 按 16 维子空间切 64 维数据，码长与训练时的假定不一致——这类错误在构造期完全静默。

第 9 步的 `prepend_transform` 是逆序弹出的：`vts` 里先存先出的变换，while 循环从尾部 `pop_back`，所以字符串里写 `PCA64,OPQ8_64,IVF4096` 时，链头顺序仍是 PCA → OPQ → IVF，与书写顺序一致。

所有权在这十步里也有一条清晰的主线。第 1 步的 `IDMap` 把整个子索引 `.release()` 后抱进自己；第 7 步的 IVF 先从 `unique_ptr` 借出 `get()`，等码描述也确认可解析、对象构造完成，才把量化器正式移交；第 9 步的 `IndexPreTransform` 又重复一次「先 get、再 release」。这些写法看似繁复，实则都服务于同一个目标：异常发生时，`unique_ptr` 的析构能自动回收尚未被接纳的对象，工厂不会留下半构造的索引或悬空的量化器。理解这条主线，比记住每个分支的 `.release()` 位置更重要——它解释了为什么工厂宁可多写几行间接，也不愿让裸指针在错误路径上失控。

最后，表里的 `d` 与 `nlist` 是两条独立的线索：`d` 在预处理变换处被改写，之后一路传给括号子索引、粗量化器和码描述；`nlist` 只在粗量化器段被写出一次，之后作为构造参数固化进 `IndexIVF`。前者是流动的，后者是定格的。把这两条线混起来，就会误以为 `PCAR64` 会改变桶数，或者误以为 `IVF4096k` 会改变向量维度——工厂里没有任何机制做这两件事。

### 改一个数字，分别在哪一步失败

把 `IVF4096,PQ16` 改成三种坏写法，失败点各不相同：

| 坏写法 | 失败分支 | 异常文案 |
|---|---|---|
| `IVF4096,PQ` | `parse_IndexIVF` 全盘落空 | `could not parse code description PQ in IVF4096,PQ` |
| `IVF4096,PQ16,` | 码描述 `PQ16,` 不匹配任何模式 | `could not parse code description PQ16, in IVF4096,PQ16,` |
| `IVF4096(,PQ16` | `find_matching_parentheses` | `factory string ...: unbalanced parentheses st=1` |
| `IMI2x8,PQ16` 配内积 | `parse_coarse_quantizer` 的 `FAISS_THROW_IF_NOT_MSG` | `MultiIndex not implemented for inner prod search` |
| `IVF4,PQ17` 且 `d = 64` | 构造期 `ProductQuantizer` | 维度不能被子空间数整除的断言 |

把这张表读穿，能看到一条贯穿全文的规律：工厂的错误是「分层」的，而不是「统一」的。解析期的错误总带原始描述串，因为抛出点在 `index_factory.cpp` 里，手里正好有 `description`；构造期的错误来自 `ProductQuantizer`、`IndexPQ` 这些下游类，它们不知道自己是被字符串拼出来的，只会按自己的维度与子空间契约报错；训练期的错误则来自 k-means 与数据量，离工厂更远。调用方若把三类错误当成一类去处理，就会在「改字符串」「调参数」「换数据」之间来回试错。

还有一个容易被忽略的细节：`own_invlists = false` 时，倒排表的所有权不由索引持有，但上述所有解析步骤完全不变。`own_invlists` 只是透传给 `parse_IndexIVF` 并最终写进 `IndexIVF` 构造函数，影响的是生命周期，不是语法。同理，`index_factory_verbose` 打开后打印的 `begin parse VectorTransforms`、`after () normalization`、`parsing HNSW string` 等行，只改变可观测性，不改变任何分支的命中结果。把「调试开关」与「语义参数」分开看，是读懂这份工厂的最后一课。

## 关键取舍

### 取舍一：正则顺序即语义，不做语法树

faiss 没有给 DSL 建 AST，也没有优先级表，而是把优先级编码成 `if` 的书写顺序。好处是解析逻辑不到 300 行就能覆盖二十多个索引族，新增前缀只需插一段 `re_match`；坏处是语法不可查询、不可扩展，插件无法注册新前缀，读者必须按顺序读源码才能知道 `IVF4096,PQ16` 到底走哪条路。星号、问号这类正则元字符在描述串里也不能随便用——它们会被当成模式语法。

### 取舍二：包裹器前后缀双支持

`IDMap` 同时匹配 `(.+),IDMap` 和 `IDMap,(.+)`，牺牲了两行代码换来写法自由。代价是同样的对象有两种描述，序列化成字符串时无法唯一还原原始写法；而且两个捕获组编号约定必须严格一致，否则前后缀会解析出不同的剩余串。源码注释把这件事归因于历史用法「it turns out it was used both as a prefix and a suffix」——这是兼容优先于整洁的典型案例。

### 取舍三：`unique_ptr` 交接，但关键处先借后转

工厂全程用 `unique_ptr` 管理所有权，包装器分支直接 `.release()` 交给新对象；IVF 分支却先用 `quantizer.get()` 借出裸指针，等码描述也确认可解析、索引对象构造完成后才 `release()`。这不是风格的摇摆，而是异常安全的需要：如果先 release 再解析码描述，码描述解析失败时量化器就无人回收。用「先借后转」把失败窗口压到零，代价是代码多一层间接。

### 取舍四：编译宏决定 DSL 的可用词表

`FAISS_ENABLE_SVS`、`FAISS_ENABLE_DISK_IVF` 等宏用 `#ifdef` 直接裁剪分支。同一个字符串在带 SVS 的构建里成功，在不带的构建里报 `could not parse index string`。这让二进制能力成为 DSL 语法的一部分——用户查文档时看到的前缀不一定在自己的构建里存在。faiss 选择把它留给用户自行核对，而不是在解析时给出「该前缀需要重新编译」的友好提示。

## 边界与常见误解

**误解一：以为 `index_factory` 会校验参数。** 它只校验字符串能否拆开。`IVF4096k` 的千倍后缀、`nbits = 8` 的子中心数、`nlist` 与训练样本量的比例，全都留给构造期和训练期。

**误解二：以为 `IDMap` 只能写后缀。** 源码显式支持 `IDMap,xxx` 和 `xxx,IDMap` 两种形态，`IDMap2` 同理。但 `Refine` 只支持后缀形态加括号参数，不支持 `Refine,xxx`。

**误解三：以为逗号总是分段符。** 括号内的逗号由 `find_matching_parentheses` 保护，`Refine(IVF4096,PQ16)` 里的逗号不会割裂外层描述；HNSW/NSG/PiPNN 甚至同时接受 `_` 和 `,` 作为分隔符。

**误解四：以为 `k` 和 `M` 后缀是笔误。** `parse_nlist` 把它们当倍数：`k` = 1024，`M` = 1048576。`IVF4096k` 是合法的，只是几乎一定超出你的训练预算。

**误解五：以为 `d` 全程不变。** `parse_VectorTransform` 每命中一个变换就把 `d` 改成 `d_out`，所以括号子索引和 IVF 码描述拿到的都是变换后的维度。这也是 PreTransform 必须最先处理的原因。

**误解六：以为 `flat` 和 `Flat` 等价。** 模式是大小写敏感的：`description == "Flat"` 只认大写 F；`L2[nN]orm` 只接受 `L2norm` 与 `L2Norm` 两种写法。

**误解七：以为 `own_invlists` 影响解析。** 它只是透传给 `parse_IndexIVF` 并最终写进 `IndexIVF` 的构造函数，决定倒排表是否由索引自己持有，与字符串怎么拆无关。

**误解八：以为 `index_binary_factory` 共用同一套解析器。** 它是独立函数，只处理 `IDMap2`/`IDMap` 包裹和二进制索引分支，不经过 `index_factory_sub`，也不认识 `PQ`、`SQ` 这些浮点索引前缀。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/index_factory.cpp` | `index_factory` | 公开入口，一行转发到 `index_factory_sub` |
| `faiss/index_factory.cpp` | `index_factory_sub` | 递归分派主体，全部顺序分支都在此 |
| `faiss/index_factory.cpp` | `re_match` | `std::regex_match` 包装，决定全串匹配语义 |
| `faiss/index_factory.cpp` | `find_matching_parentheses` | 括号配对与两种不平衡异常 |
| `faiss/index_factory.cpp` | `parse_VectorTransform` | PCA/L2norm/RR/HR/ITQ/OPQ/Pad 前缀到变换对象 |
| `faiss/index_factory.cpp` | `parse_coarse_quantizer` | IVF 粗量化器段，写出 `nlist` 与 `use_2layer` |
| `faiss/index_factory.cpp` | `parse_IndexIVF` | IVF 码描述段到具体 `IndexIVF` 子类 |
| `faiss/index_factory.cpp` | `parse_other_indexes` | 无逗号基本索引的顺序匹配 |
| `faiss/index_factory.cpp` | `fix_ivf_fields` | 收尾设置训练方式、球形标志与所有权 |
| `faiss/index_factory.cpp` | `parse_nlist`、`mres_to_int` | k/M 倍数解析与捕获组转整数 |
| `faiss/index_factory.h` | `index_factory`、`index_binary_factory` | 两个公开工厂的声明 |
| `faiss/IndexIDMap.h` | `IndexIDMap`、`IndexIDMap2` | 外部 ID 包裹器 |
| `faiss/IndexPreTransform.h` | `IndexPreTransform`、`prepend_transform` | 变换链包裹与逆序插入 |
| `faiss/IndexRefine.h` | `IndexRefine`、`IndexRefineFlat` | 两阶段重排包裹器 |
| `faiss/impl/FaissAssert.h` | `FAISS_THROW_FMT`、`FAISS_THROW_IF_NOT_FMT` | 解析期两种异常文案的生成宏 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`index_factory.cpp` 与 `index_factory.h` 的原文，本页所有符号与分支顺序的出处。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：官方给出的索引描述串示例与选型顺序。
- [faiss C++ API: index_factory](https://faiss.ai/cpp_api/file/index__factory_8h.html)：公开函数签名与 `own_invlists` 参数的语义说明。
- [faiss Python 测试：test_factory.py](https://github.com/facebookresearch/faiss/blob/main/tests/test_factory.py)：各种描述串的正例与异常用例，验证 DSL 行为的最直接材料。

## 与主核 / AI 的关系

主核（`engine/db/`）把索引配置做成结构化目录与可查询的系统视图，faiss 把它压成一行字符串。两种路线各有代价，对 AI 工程有五条直接启示：

1. **紧凑 DSL 适合传递，不适合审计。** `IVF4096,PQ16` 一行就能写进配置文件，但「这个索引为什么是这个形状」无法从字符串里读出来。给 agent 传配置时，DSL 是高效载体；给系统留审计轨迹时，应同时落一份展开后的结构化描述。

2. **顺序敏感的协议必须显式文档化。** 工厂的优先级藏在 `if` 行序里，换顺序就换语义。若让 agent 自动生成这类字符串，应提供校验器或规范化函数，把「合法但含义不同」的写法收敛掉。

3. **解析与校验分层是对的。** 工厂只保证可拆解，构造期校验维度，训练期校验数据充分性。把三层错误混成一层会让调用方无法决定该改字符串、改参数还是改数据。agent 的错误恢复策略也依赖这层分离。

4. **变换改写维度是隐式副作用。** `PCAR64` 悄悄把 `d` 从 256 改成 64，后续所有解析都基于新值。任何会改变后续语义的预处理都应当显式记录在产物元数据里，否则排查时无法还原构造现场。

5. **可组合性的代价是不可枚举。** 二十多个前缀可以任意拼，但只有一部分组合在语义上合法（`IMI2x8` 配内积、IVFPQR 配内积都会在构造期被拒）。让 agent 探索组合空间时，需要一份「已验证组合清单」作护栏，而不是放任它自由拼接。
