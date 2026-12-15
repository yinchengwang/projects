---
project: faiss
feature: index-binary-family
title: IndexBinary 二值索引家族：一位一维度，距离靠位运算
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexBinary.h
    symbols: [IndexBinary, component_t, distance_t, d, code_size, ntotal, is_trained, metric_type, add, search, range_search, sa_code_size]
  - path: faiss/IndexBinary.cpp
    symbols: [IndexBinary, train, add_with_ids, assign, range_search, search_and_reconstruct, sa_code_size, add_sa_codes]
  - path: faiss/IndexBinaryFlat.cpp
    symbols: [IndexBinaryFlat, xb, add, search, hammings_knn_hc, hammings_knn_mc, range_search, remove_ids, reconstruct]
  - path: faiss/IndexBinaryFromFloat.cpp
    symbols: [IndexBinaryFromFloat, index, own_fields, binary_to_real, add, search]
  - path: faiss/utils/hamming.cpp
    symbols: [fvec2bitvec, binary_to_real, hammings, hammings_knn_hc, hamming_batch_size]
  - path: faiss/IndexBinaryHNSW.h
    symbols: [IndexBinaryHNSW, hnsw, storage, storage_idx_t]
---

# IndexBinary 二值索引家族：一位一维度，距离靠位运算

## 先讲个场景

你的数据不是浮点向量，而是一串位：图像的感知哈希、文本的 simhash、基因的 k-mer 存在性、或者任何「每个特征只有有/无两种状态」的表示。浮点索引完全用不上——把 0/1 塞进 `float` 里，一条 768 位的向量要占 3KB，距离计算还是几百次浮点乘加。你想要的是：一条向量就是一串紧凑的字节，距离就是数一下两条串有多少位不同。

faiss 为此专门开了一整个索引家族，统一挂在 `IndexBinary` 基类下。它不是 `Index` 的子类，而是平行的一套抽象——因为输入类型从 `float*` 变成了 `uint8_t*`，距离类型从 `float` 变成了 `int32_t`，签名里连 `d` 的含义都从「浮点维度」变成「位的个数」。家族里有精确扫描的 `IndexBinaryFlat`、图索引 `IndexBinaryHNSW`、倒排索引 `IndexBinaryIVF`、哈希索引 `IndexBinaryHash`，还有把浮点索引包装成二值视图的 `IndexBinaryFromFloat`。这一页讲整个家族的公共底座：位怎么存、距离怎么算、基类提供了什么、又故意不提供什么。

理解这一层的关键是：`IndexBinary` 要求 `d % 8 == 0`，`code_size = d / 8`，一条向量就是 `code_size` 个连续字节。二值索引省内存不是靠压缩算法，而是靠「一位就是一位」的直接存储——768 位只占 96 字节，比浮点版小 32 倍。距离则统一用汉明距：异或加 popcount，比浮点乘加快得多。

## 一句话职责

`IndexBinary` 是 faiss 二值索引族的抽象基类：它以 `uint8_t` 字节串存向量、`int32_t` 存汉明距离，构造时硬校验 `d % 8 == 0` 并算出 `code_size = d / 8`，只强制 `add`/`search`/`reset` 三个纯虚动作，把范围搜索、删除、重建等设为默认抛异常的可选项。

## 机制是什么

### 平行的一套抽象，不是 `Index` 的子类

`IndexBinary` 自己定义了一套字段与方法，和浮点侧的 `Index` 长得像但不是同一棵继承树。最关键的三处类型差异：向量元素类型 `component_t = uint8_t`，距离类型 `distance_t = int32_t`，`search` 输出的 `distances` 是 `int32_t*` 而不是 `float*`。注释写明「所有查询都是对称的，因为码和向量之间没有区别」——浮点侧有原始向量与量化码的区分，二值侧一条位串既是存储也是查询，没有解码这一步。

这套平行设计的好处是让汉明距离路径完全不混入浮点路径；代价是两套 `Index` 之间不能直接用，需要一个专门的桥接类 `IndexBinaryFromFloat` 把位串暂时还原成 `+1/-1` 的浮点向量再喂给浮点索引。

### 构造期的硬校验：维度必须是 8 的倍数

`IndexBinary(d, metric)` 的构造函数只有三行实质代码：`d = static_cast<int>(d_)`、`code_size = static_cast<int>(d_ / 8)`、`metric_type = metric`，最后 `FAISS_THROW_IF_NOT(d_ % 8 == 0)`。这条校验是二值存储的基石：因为一条向量按字节平铺，`d` 不是 8 的倍数就没法整除出完整的字节数。想要 100 位的向量？不行，你必须用 104 位（13 字节），多余的 4 位由调用自己管。

`code_size` 由构造时一次算定，之后所有方法都按它算偏移：`xb[i * code_size]` 是第 i 条向量的起点，`add` 插入 `n * code_size` 个字节，`reconstruct` 拷出 `code_size` 个字节。这就是二值存储紧凑的全部秘密——没有码本、没有量化器、没有元数据，只有字节串。

### 距离是汉明距，不是欧氏距

二值索引的 `distances` 输出是整数，表示两条位串不同位的个数。基类注释特意说明 `range_search` 里距离被转成 `float` 是为了复用 `RangeSearchResult` 结构，但值仍是整数；比较约定是「严格小于 radius」，所以 `radius = 0` 不返回任何结果，`radius = 1` 只返回完全相同的向量。这个约定容易踩坑——浮点侧 `radius=0` 会返回距离为零的精确匹配，二值侧却什么都不返回。

距离计算的内核在 `faiss/utils/hamming.cpp`：`hammings` 用 `with_simd_level_with_vpopcnt` 按 CPU 的 SIMD 等级分派，码长能被 8 整除时走 `hammings_fixSL`，否则走 `hammings_ragged_fixSL`。所谓 popcount 就是数一个字里有多少个 1，异或之后 popcount 就是汉明距。现代 CPU 有专门的 POPCNT 指令，一次能处理 64 位，所以 768 位向量的一次距离计算只需 12 次机器指令。

<figure class="wiki-viz" data-viz="faiss-binary-byte-layout" data-kind="struct-layout" data-title="二值向量按字节平铺的存储布局：d 必须为 8 的倍数，code_size = d/8，行长固定"></figure>

### 家族成员：同一底座，不同检索策略

`IndexBinaryFlat` 存所有位串于连续缓冲 `xb`，查询用 `hammings_knn_hc`（堆路径）或 `hammings_knn_mc`（多路归并路径），是最精确的基准。`IndexBinaryHNSW` 持有一个 `HNSW` 图对象和 `IndexBinary* storage`，图导航算法与浮点 HNSW 同构，只是距离函数换成汉明距。`IndexBinaryIVF` 用倒排列表先粗分桶再桶内比汉明距。`IndexBinaryHash` 走哈希桶。`IndexBinaryFromFloat` 是适配器，把一个浮点 `Index*` 包装成二值接口。

这五个成员共享 `IndexBinary` 基类，只是在 `add`/`search` 上各走各的检索策略。理解家族的关键是「底座相同、插槽不同」：存储类型、距离类型、构造校验由基类统一；具体怎么组织数据、怎么找近邻由子类决定。

<figure class="wiki-viz" data-viz="faiss-binary-family-matrix" data-kind="matrix-grid" data-title="二值索引族五个成员各自的能力矩阵：精确/图/倒排/哈希/适配器的分工"></figure>

## 数据结构长什么样

### `IndexBinary` 的字段

```cpp
struct IndexBinary {
    using component_t = uint8_t;
    using distance_t  = int32_t;
    int d = 0;            // 位的个数
    int code_size = 0;    // 每条向量的字节数 = d / 8
    idx_t ntotal = 0;     // 已入库向量数
    bool verbose = false;
    bool is_trained = true;  // 默认不需要训练
    MetricType metric_type = METRIC_L2;
};
```

| 字段 | 类型 | 默认值 | 语义 |
|---|---|---|---|
| `d` | `int` | 构造参数 | 位的个数，必须被 8 整除 |
| `code_size` | `int` | `d / 8` | 每条向量字节数 |
| `ntotal` | `idx_t` | `0` | 已入库条数 |
| `is_trained` | `bool` | `true` | 默认不需训练，IVF 等子类会改回 false |
| `metric_type` | `MetricType` | `METRIC_L2` | 名义度量，二值侧实际都用汉明距 |

`is_trained` 默认 `true` 与浮点侧 `Index` 一致：绝大多数二值索引不需要训练，少数（如 `IndexBinaryIVF` 的粗量化器）才需要，由子类在自己的构造函数里改回 `false`。基类 `train` 是空实现，什么都不做。

### `IndexBinaryFlat` 的存储骨架

```cpp
struct IndexBinaryFlat : IndexBinary {
    std::vector<uint8_t> xb;   // ntotal * code_size 字节
    bool use_heap = true;
    int query_batch_size = ...;
};
```

`xb` 是一个扁平的 `uint8_t` 数组，第 i 条向量占 `xb[i * code_size .. (i+1) * code_size - 1]`。`add` 只有两行：`xb.insert(xb.end(), x, x + n * code_size)` 然后 `ntotal += n`。没有码本、没有分配、没有线程——这是全扫描索引的极简存储。

### 位与字节的映射

`fvec2bitvec` 揭示了位序：每 8 个浮点分量装一个字节，`x[i+j] >= 0` 时把 `mask = 1 << j` 并入字节，然后 `mask <<= 1`。所以分量 0 落在最低位、分量 7 落在最高位。`binary_to_real` 是逆过程，把每个位还原成 `+1`（位为 1）或 `-1`（位为 0）——注意是 ±1 而不是 0/1，这个约定贯穿整个二值族。

当 `d` 不是 8 的倍数时（虽然 `IndexBinary` 禁止，但工具函数本身支持），`fvec2bitvec` 用 `nj = i + 8 <= d ? 8 : d - i` 只写有效位，高位留零。工具层的这种宽容与索引层的硬校验是两回事：索引要求整齐字节串，工具函数可以处理尾巴。

### `IndexBinary` 与 `Index` 的字段对照

把两套基类的字段并排放，差异一眼可见：

| 维度 | `Index`（浮点） | `IndexBinary`（二值） |
|---|---|---|
| 向量元素 | `float` | `uint8_t`（`component_t`） |
| 距离类型 | `float` | `int32_t`（`distance_t`） |
| `d` 的含义 | 浮点维度 | 位的个数 |
| 每条大小 | 通常不固定（看编码） | `d / 8` 字节，构造期定死 |
| `search` 输出 | `float* distances` | `int32_t* distances` |
| `is_trained` 默认 | `true` | `true` |
| `metric_type` | 参与距离计算 | 名义字段，汉明路径不用 |

两行默认值相同不是巧合——两个基类都用「默认不需要训练」作为出发点，把需要训练的子类（浮点侧的 `IndexIVF`、二值侧的 `IndexBinaryIVF`）推到自己的构造函数里改回 `false`。但 `metric_type` 的命运完全不同：浮点侧它决定 L2/内积/余弦，二值侧它只是从体系里沿用的标签，真正算距离的是汉明函数。读二值索引代码时看到 `METRIC_L2` 不要以为在用欧氏距。

### `IndexBinaryFlat` 的 `use_heap` 与 `query_batch_size`

`search` 把查询按 `query_batch_size` 分批，是为了控制临时内存。每批要么建 `int_maxheap_array_t`（`use_heap = true`），要么走多路归并（`use_heap = false`）。堆路径适合 k 小、库大的常规场景；归并路径在某些 k 较大或数据分布特殊时更快。两条路都接受 `IDSelector* sel` 做子集过滤——这个参数从 `params->sel` 取，二值侧的 `SearchParameters` 家族远没有浮点侧那么丰富，主要就带一个选择器。

`hammings_knn_hc` 的 `ordered=true` 保证输出按距离升序，省去调用方自己排序。`hamming_batch_size = 65536` 是库侧的分批常量：一次只把 65536 条候选的中间距离放进内存，避免大库扫描时爆内存——这不是算法要求，而是工程上的内存保护。

<figure class="wiki-viz" data-viz="faiss-binary-space-diff" data-kind="state-diff" data-title="同一维度下浮点向量与二值码的内存占用对照：768 维从 3KB 压到 96 字节"></figure>

## 怎么实现的

### `IndexBinary` 基类：三个纯虚，一批默认拒绝

基类强制子类实现 `add`、`search`、`reset` 三个纯虚函数。其余方法要么有默认实现，要么默认抛异常：

- `train` 是空实现（不需要训练是默认情形）。
- `assign` 有真实现：分配 `n*k` 的 `int` 距离缓冲，再调 `search`——与浮点侧 `Index::assign` 完全同构。
- `add_with_ids`、`remove_ids`、`reconstruct`、`merge_from`、`check_compatible_for_merge` 默认抛「not implemented」，子类按需重写。
- `range_search` 默认抛「range search not implemented」，`IndexBinaryFlat` 重写了它。
- `search_and_reconstruct` 有真实现：先 `search`，再对每个结果 `reconstruct`，标签为 `-1`（不足 k 时的填充）时用 `memset(reconstructed, -1, code_size)` 填成全 1 字节。

这套「可选能力默认抛异常」的设计与浮点侧一致，好处是新子类可以增量补齐能力，代价是「这个索引支不支持某操作」只能在运行时发现。

### `IndexBinaryFlat::add`：两行搞定入库

`add` 直接 `xb.insert(xb.end(), x, x + n * code_size)` 再 `ntotal += n`。这里没有任何训练检查——`IndexBinaryFlat` 永远 `is_trained = true`，因为精确扫描不需要码本。`remove_ids` 用一个紧凑化循环：遍历所有 `ntotal` 条，把不需要删除的往前搬（`memmove`），最后 `xb.resize(ntotal * code_size)` 收缩。这是典型的「原地压缩」写法，不需要额外的空闲链表。

`reconstruct` 只做一次 `memcpy`——因为存的就是原始位串，没有编码损失。这一点和量化索引完全不同：PQ/SQ 的 reconstruct 是近似还原，二值 Flat 的 reconstruct 是精确拷贝。

### `IndexBinaryFlat::search`：堆路径与归并路径

`search` 按 `query_batch_size` 把查询分批，每批根据 `use_heap` 分两条路：`use_heap = true` 时建 `int_maxheap_array_t res`，调 `hammings_knn_hc` 用最大堆维护 Top-K；否则调 `hammings_knn_mc` 走多路归并。两条路的入参里都有 `sel`（从 `params->sel` 取出的 `IDSelector*`），支持按 ID 子集过滤。

`hammings_knn_hc` 的 `ordered=true` 表示结果按距离升序排列。它内部按 `hamming_batch_size = 65536` 分批，避免一次性分配巨大中间矩阵——这是大库扫描时的内存保护。`range_search` 走 `hamming_range_search`，按半径过滤而非取 Top-K。

### `IndexBinaryFromFloat`：二值与浮点的桥

这个适配器持有一个 `Index* index` 与 `own_fields` 标志。构造时 `is_trained = index_->is_trained`、`ntotal = index_->ntotal`，把状态从被包装索引镜像过来。`add` 按 32768 条一批，先用 `binary_to_real` 把位串还原成 `+1/-1` 的浮点向量，再调 `index->add`。`ntotal = index->ntotal` 同样从子索引抄。

`search` 第一行就拒绝非空 `params`——和 `IndexLSH` 一样不支持查询预算参数。它的存在说明二值族与浮点族是两个世界：想用浮点索引查二值数据，必须先把位「升维」成 ±1 浮点向量，代价是内存回到浮点级。这条桥主要用在需要复用复杂浮点索引（如 IVF）的场景，不是为了省内存。

### `IndexBinaryHNSW`：图结构复用，距离函数换插槽

`IndexBinaryHNSW` 持有一个 `HNSW hnsw` 图对象和一个 `IndexBinary* storage`。图的分层、邻居连接、束搜索算法与浮点 `IndexHNSW` 共享同一套 `impl/HNSW.h` 实现，区别只在比较函数换成汉明距。头文件注释还提到两个特殊配置：`GpuIndexBinaryCagra` 相关的 `own_fields`，以及 `add_level_0_links_from_sample` 用于构建完整底层图。这说明二值 HNSW 不是另写一份图算法，而是把图内核当成可复用组件，换掉距离插槽。

## 一次操作里数据怎么变

拿 `d = 768`（96 字节/条）、`IndexBinaryFlat` 入库 1000 条、查 Top-10 走一遍：

| 步骤 | 动作 | `ntotal` | `xb` 大小 | 说明 |
|---|---|---|---|---|
| 0 | 构造 | 0 | 0 字节 | `code_size = 768/8 = 96` |
| 1 | `add(1000, x)` | 1000 | 96000 字节 | 一次 insert 拷入 96000 字节 |
| 2 | `search(1, q, 10)` | 1000 | 只读 | 查询签名 96 字节 |
| 3 | `hammings_knn_hc` 扫 1000 条 | 1000 | 只读 | 1000 次 96 字节汉明距 + 堆维护 |
| 4 | 输出 10 个 `int32_t` 距离 | 1000 | 只读 | 整数，不是浮点 |

### 同一维度的空间账

| 表示 | 单条大小（768 维） | 相对倍数 |
|---|---|---|
| `float[768]` | 3072 字节 | 32× |
| `uint8_t[96]`（二值） | 96 字节 | 1× |
| `float[768]` 经 `IndexBinaryFromFloat` 包装 | 3072 字节 | 32× |

第三行是陷阱：用 `IndexBinaryFromFloat` 并没有省内存，因为 `binary_to_real` 把位又摊成了 ±1 浮点。真正省内存的是 `IndexBinaryFlat`/`IndexBinaryHNSW`/`IndexBinaryIVF` 这些直接存位串的成员。

### 汉明距的一个具体例子

取两条 8 位向量 `10110010` 与 `10010011`：

| 字节 | 值 | 异或 | popcount |
|---|---|---|---|
| byte0 | `10110010` ⊕ `10010011` | `00100001` | 2 |

两条向量有 2 位不同，汉明距为 2。这个计算对 96 字节的向量要做 12 次（每次 8 字节），全部是异或加 popcount，没有一次浮点运算。若两条位串完全相同，异或结果全 0，popcount 得 0——这就是 `radius=1` 才能召回精确匹配的原因：`radius=0` 要求「距离严格小于 0」，没有任何位串满足。

### `search_and_reconstruct` 的填充约定

基类提供的 `search_and_reconstruct` 有一段容易忽略的分支：`search` 之后遍历 `n*k` 个结果，若 `labels[ij] < 0` 就把对应的重建缓冲 `memset` 成 `-1` 字节（全 1），否则才调 `reconstruct(key, ...)`。为什么是 `-1` 而不是 `0`？因为不足 k 时的填充标签就是 `-1`，用全 1 字节填充让调用方能一眼分辨「这是填充位」，不会把它误当成一个真实的位串。这一约定只在 `search_and_reconstruct` 里生效，普通的 `reconstruct` 传入非法 key 时由各子类自己抛异常。

### 入库后的字节内容

`add` 拷进 `xb` 的是原始 `uint8_t` 字节，索引不解释其内容——它不知道哪一位代表哪个特征，也不做归一化、不做校验。所有语义都在调用方把浮点向量二值化的那一刻确定。这意味着同一个 `IndexBinaryFlat` 可以存图像哈希、文本哈希或任何别的位串，索引层完全不关心。这种「字节透明」是二值族能通用于多种特征的根本原因，也意味着二值化质量完全由上游决定——索引不会替你修正一个有偏的哈希函数。

## 关键取舍

**取舍一：一位一维度，换掉浮点精度。** 二值表示把每个特征压成 0/1，丢掉了幅值信息，换来 32 倍内存节省和位运算加速。这只有在「有/无」本身就是完整语义（哈希、存在性、符号）时才划算；连续幅值重要的场景不该硬二值化。

**取舍二：`d % 8 == 0` 的硬校验。** 按字节平铺要求维度整除 8，代价是不能存任意位数的向量（100 位必须凑成 104 位）。换来的是偏移计算全是整数除法、没有位级跨字节的麻烦。工具函数层虽然支持尾巴，索引层拒绝——把复杂度挡在入口。

**取舍三：平行继承树而非复用 `Index`。** 单开 `IndexBinary` 让距离类型、输入类型彻底独立，避免浮点路径污染；代价是两套接口不能互换，需要 `IndexBinaryFromFloat` 桥接，且 `Index` 上的组合件（IDMap、Refine、PreTransform）不能直接用在这套体系上。

**取舍四：三个纯虚 + 可选抛异常。** 最小可用二值索引只需写 `add`/`search`/`reset`，`range_search`/`reconstruct`/`remove_ids` 按需补。好处是增量实现，代价是能力发现推迟到运行时——`IndexBinaryFlat` 的 `remove_ids` 实现了，但很多其他成员没有。

## 边界与常见误解

**误解一：以为 `IndexBinary` 是 `Index` 的子类。** 不是，它是平行的独立基类，输入是 `uint8_t*`、距离是 `int32_t`。不能把 `Index*` 直接当 `IndexBinary*` 用，反之亦然。

**误解二：以为二值向量维度可以是任意整数。** 构造函数硬校验 `d % 8 == 0`。100 位会直接抛异常，必须补到 104 位。多余的位由调用方自己约定，索引不帮你屏蔽。

**误解三：以为 `range_search` 的 `radius=0` 会返回精确匹配。** 二值侧约定严格小于：`radius=0` 什么都不返回，`radius=1` 才返回完全相同的向量。这与浮点侧语义相反。

**误解四：以为 `IndexBinaryFromFloat` 省内存。** 不省。它把位串用 `binary_to_real` 摊成 ±1 浮点向量再喂给浮点索引，内存回到 `4*d` 字节。省内存的只有直接存位串的成员。

**误解五：以为 `metric_type = METRIC_L2` 意味着用欧氏距离。** 二值族实际用汉明距。`metric_type` 字段是从基类沿用下来的名义值，在汉明路径里不参与计算——别被它误导。

**误解六：以为解码能还原原始浮点向量。** 二值族里没有「原始浮点向量」的概念——输入就是位串。`binary_to_real` 还原的是 ±1，不是原来的连续值。

**误解七：以为 `IndexBinaryFlat` 的 `metric_type` 会切换距离算法。** 不会。所有二值索引都用汉明距，`metric_type` 只是从基类继承的名义字段。把 `metric_type` 设成 `METRIC_INNER_PRODUCT` 不会改变任何检索结果。

**误解八：以为 `IndexBinaryIVF` 和浮点 `IndexIVF` 共享同一份倒排表代码。** 不共享。两者分属 `IndexBinary` 与 `Index` 两棵继承树，倒排存储虽然同构（都是链表数组），但一个存字节码、一个存量化码，比较函数也不同，是各自实现的两套类。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexBinary.h` | `IndexBinary` | 二值族抽象基类与类型别名 |
| `faiss/IndexBinary.cpp` | `IndexBinary` | 构造校验 `d % 8 == 0`，`code_size = d/8` |
| `faiss/IndexBinary.cpp` | `assign` | 默认实现：分配 int 距离后调 search |
| `faiss/IndexBinary.cpp` | `search_and_reconstruct` | search 后逐条 reconstruct，-1 标签填全 1 |
| `faiss/IndexBinaryFlat.cpp` | `IndexBinaryFlat` | 连续字节缓冲 `xb` 的全扫描索引 |
| `faiss/IndexBinaryFlat.cpp` | `hammings_knn_hc` | 堆路径的汉明 Top-K |
| `faiss/IndexBinaryFromFloat.cpp` | `IndexBinaryFromFloat` | 位串 ↔ 浮点索引的桥接适配器 |
| `faiss/utils/hamming.cpp` | `binary_to_real` | 位还原成 ±1 浮点 |
| `faiss/IndexBinaryHNSW.h` | `IndexBinaryHNSW` | 图结构复用、距离换汉明的二值图索引 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexBinary` 家族与 `hamming` 工具的原始实现，本页所有符号的出处。
- [faiss wiki: Binary vectors](https://github.com/facebookresearch/faiss/wiki/Binary-vectors)：二值索引的官方使用说明与族成员选型。
- [Hamming distance 说明（Wikipedia）](https://en.wikipedia.org/wiki/Hamming_distance)：汉明距的定义与位运算实现背景。

## 与主核 / AI 的关系

主核的向量检索以浮点为主，二值族提供了「数据本身就是位」时的一条高效旁路。对 agent 设计有五条启示：

1. **类型系统分岔要明确。** 二值族单开继承树而不是硬塞进 `Index`，让类型差异在接口层就显形。给 agent 设计 API 时，输入/输出类型不同的两条路径不该靠运行时分支混在一条接口里。
2. **入口校验挡住复杂度。** `d % 8 == 0` 把位级跨字节的麻烦挡在构造期，内部偏移全是整数除法。把约束前移能换掉整个内部实现的复杂度。
3. **「兼容」不等于「免费」。** `IndexBinaryFromFloat` 让二值与浮点互通，但把省下的内存又还回去了。适配器解决的是可用性，不是性能——别把桥接当成优化。
4. **同名参数的语义可能相反。** `radius=0` 在二值侧返回空、浮点侧返回精确匹配。复用参数名时若语义变了，必须在文档与测试里显式标注。
5. **位运算优化有前提。** 汉明距快是因为有 POPCNT 指令和定长字节串；一旦数据需要先二值化或还原成浮点，这部分收益会被预处理吃掉。优化要算全链路的账，不是只看内核。
