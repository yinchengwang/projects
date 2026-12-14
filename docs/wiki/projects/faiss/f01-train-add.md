---
project: faiss
feature: train-add
title: 索引抽象的三步契约：train、add、search
page_type: feature
schema_version: 2
refs:
  - path: faiss/Index.h
    symbols: [Index, SearchParameters, is_trained, ntotal, metric_type]
  - path: faiss/Index.cpp
    symbols: [add_with_ids, range_search, assign, train]
  - path: faiss/impl/FaissAssert.h
    symbols: [FAISS_THROW_IF_NOT, FAISS_THROW_IF_NOT_MSG, FAISS_THROW_MSG]
  - path: faiss/IndexFlatCodes.cpp
    symbols: [IndexFlatCodes, is_trained, ntotal]
  - path: faiss/IndexIVF.cpp
    symbols: [IndexIVF, add_core, search_preassigned, quantizer, is_trained]
  - path: faiss/impl/HNSW.h
    symbols: [SearchParametersHNSW, efSearch]
---

# 索引抽象的三步契约：train、add、search

## 先讲个场景

你按官方推荐拼了一个 `IVF4096,PQ16` 的索引，`d = 128`，拿到一个 `Index*`。然后你直接把候选向量灌进去——这是你脑子里「建索引」的全部动作——结果程序停在一条你没写完的 `catch` 上：

```
FaissException: Error: 'is_trained' failed
```

于是你乖乖补上一次 `train`，再灌；这次灌进去了，但那批向量在 `search` 里召回的近邻明显不对。你换一个查询向量，又收到另一条错：

```
FaissException: Error: 'is_trained' failed: IVF index is not trained
```

三条疑问一起冒出来。第一，为什么同一件事有两种文案，一条带原因、一条只有表达式名？第二，为什么 `IndexFlatL2` 从头到尾不用 `train`，而 `IVF` 一次不落？第三，也是最要命的一条：如果你在 `train` 之后、`add` 之前改了粗量化器的 `nlist`，`is_trained` 这个布尔还老老实实是 `true`，没有任何一层会替你发现码本和索引参数已经不匹配了。

这三个问题的答案都不在「用哪些 API」这一层，而在 `faiss/Index.h` 那个只有几十行的 `struct Index` 里：它把「训练产生码本、入库消耗码本、查询复用码本」这件事压缩成了一个 `bool is_trained`，然后**把检查的责任全部下放给子类**。基类自己一个检查都不写。这一页讲的就是这份抽象到底承诺了什么、没承诺什么，以及为什么「先 train 再 add 最后 search」是硬约束而不是风格建议。

## 一句话职责

`Index` 是 faiss 唯一的索引抽象：六个字段（`d`、`ntotal`、`verbose`、`is_trained`、`metric_type`、`metric_arg`）加一组虚函数，其中**只有 `add`、`search`、`reset` 是纯虚的**；`train` 是一个函数体为空的虚函数，`add_with_ids`、`range_search`、`reconstruct` 的基类默认实现直接抛 `FaissException`，而 `assign` 的默认实现是真实现（内部调 `search`）。三步契约由 `is_trained` 这个 `bool` 兑现，但真正抛错的是子类里的 `FAISS_THROW_IF_NOT` / `FAISS_THROW_IF_NOT_MSG` 宏调用，基类不设关卡。

## 机制是什么

### 三步顺序的经济学：为什么不能「先 add 后 train」

量化类索引的存储形态不是向量本身，而是**码**。`IndexFlatCodes` 家族存的是 `codes`（`code_size` 定长的字节串），`IndexIVF` 家族存的是倒排表里每条链上的码。码是拿码本对向量做编码的结果：PQ 的码本是 `M × 2^nbits` 个子中心，SQ 的码本是一组分位边界，IVF 的粗量化器是一张 `nlist` 行的中心表。

码本只能从数据里学出来，而学的过程就是 `train`。所以 `add` 在结构上**无法**先于 `train`：没有码本，`sa_encode` 不知道往哪个桶里塞。`search` 同理——PQ 的 ADC 距离表是「查询向量到每个子中心的距离」查表，表本身依赖码本。三步顺序不是接口礼仪，而是数据依赖方向。

### `is_trained` 是一个「码本在不在」的布尔摘要，不是状态机

字段只有一位，语义却要覆盖三种真实处境：完全没训练、训练完了、以及「本来不需要训练」。faiss 把后两种合并成同一个值 `true`。`Index` 的构造函数把 `is_trained` 初始化为 `true`——这个默认值的意图是「**默认这个索引不需要训练**」，而不是「默认已经训练好了」。需要训练的索引必须在自己的构造函数里把它改回 `false`。

`IndexIVF` 的构造函数就是最直接的样板：它不看自己，而是看粗量化器——`is_trained = quantizer_in->is_trained && (quantizer_in->ntotal == nlist_in)`。一个新建的 `IVF4096`，量化器是空的 `IndexFlatL2`，基类构造把它置成 `is_trained = true`，但 `ntotal` 是 0、`nlist` 是 4096，两个条件不成立，于是 IVF 自己是 `false`。这一行把「训练」的定义写清楚了：**不是量化器说自己训练过，而是它肚子里真的装着 `nlist` 个中心**。

`IndexIVFPQ` 在构造函数末尾又显式写了一次 `is_trained = false`；`IndexPQ` 同样。`IndexScalarQuantizer` 则按量化类型分档：`QT_fp16`、`QT_bf16`、`QT_8bit_direct`、`QT_8bit_direct_signed` 这几种不需要学边界，构造时就是 `true`，其余类型是 `false`。

### 检查点全在子类，基类一处都不设

这是这份抽象最容易被读错的地方。`search` 是纯虚函数，基类**没有实现**，所以基类不可能在 `search` 入口放一个 `if (!is_trained) throw`。`add` 同样纯虚。`train` 虽然不是纯虚，但它的函数体是空的：

```cpp
void Index::train(idx_t /*n*/, const float* /*x*/) {
    // does nothing by default
}
```

它**不置 `is_trained`**。置位是每个重写者的责任——`IndexIVF::train` 在训练完粗量化器和编码器之后写 `is_trained = true`，`IndexPQ::train`、`IndexScalarQuantizer::train`、`IndexHNSW::train` 各自在末尾写同一行。换句话说，`is_trained` 的写入点分散在四五个 `.cpp` 里，读取点分散在十几个函数里，中间没有任何强制机制。

### 「报错信息分两类」的原因是两个宏

`faiss/impl/FaissAssert.h` 提供三个抛异常的宏，其中两个是条件式：

- `FAISS_THROW_IF_NOT(X)`：失败时抛 `"Error: '<表达式原文>' failed"`。
- `FAISS_THROW_IF_NOT_MSG(X, MSG)`：失败时抛 `"Error: '<表达式原文>' failed: <MSG>"`。

两者都抛 `FaissException`（`faiss/impl/FaissException.h` 里定义的 `std::exception` 子类，带 `msg` 字段）。所以第一条错误来自 `FAISS_THROW_IF_NOT(is_trained)`，只告诉你哪个表达式没通过；第二条来自 `FAISS_THROW_IF_NOT_MSG(is_trained, "IVF index is not trained")`，多一句人话。`IndexFlatCodes::add` 用的是前者，`IndexIVF::search` 用的是后者——这不是分层设计，而是各写各的历史沉积。

### 它不解决什么

不检查维度。`d` 在构造时定死，传错维度的向量直接越界读，`add` 和 `search` 都不验。不检查 `ntotal` 与 `k` 的关系——`search` 只验 `k > 0`，`k` 大于 `ntotal` 时结果用 `-1` 填满。不保证训练和索引参数的一致性：训练完再改 `nlist`，`is_trained` 仍然是 `true`。不保证线程安全：`IndexPQStats` 的注释明说统计在内部线程下安全、但多线程调 `IndexPQ::search` 不安全。

### 上下游是谁

- **上游**：`index_factory(d, description, metric, own_invlists)` 是字符串入口，解析完还是一句 `return index_factory_sub(...).release()`，产出的就是 `Index*`；它不参与训练，也不代表索引已经可用。
- **下游**：`IndexIDMapTemplate` 直接把被包装的类型当父类（`struct IndexIDMapTemplate : IndexT`），所以它继承的是子类的接口而不是裸 `Index`；`IndexRefine`、`IndexPreTransform`、`IndexShards` 则各自在构造或 `train` 里把 `is_trained` 从成员索引转发上来。
- **邻居**：`SearchParameters` 家族（`SearchParametersIVF`、`SearchParametersPQ`、`SearchParametersHNSW`）挂在 `search` 的最后一个参数上，与训练状态无关。

<figure class="wiki-viz" data-viz="faiss-train-add-layers" data-kind="arch-layers" data-title="Index 基类到四个具体索引族的继承分层：谁重写了 train、谁的 add 第一步就查 is_trained"></figure>

## 数据结构长什么样

### 六个字段与构造默认值

```cpp
struct Index {
    int d;
    idx_t ntotal;
    bool verbose;
    bool is_trained;
    MetricType metric_type;
    float metric_arg;

    virtual void train(idx_t n, const float* x);
    virtual void add(idx_t n, const float* x) = 0;
    virtual void search(idx_t n, const float* x, idx_t k,
                        float* distances, idx_t* labels,
                        const SearchParameters* params = nullptr) const = 0;
    virtual void reset() = 0;
};
```

| 字段 | 类型 | 构造默认值 | 语义 | 谁写它 |
|---|---|---|---|---|
| `d` | `int` | 构造参数 `d_in` | 向量维度，全索引生命周期内不变 | 只写一次 |
| `ntotal` | `idx_t`（`int64_t`） | `0` | 已入库向量数 | 每次 `add` 累加 |
| `verbose` | `bool` | `false` | 打印训练/入库进度 | 调用方 |
| `is_trained` | `bool` | **`true`** | 码本是否可用（或不需要） | 子类构造 + 子类 `train` |
| `metric_type` | `MetricType` | `METRIC_L2` | 距离度量 | 构造参数 |
| `metric_arg` | `float` | `0` | `METRIC_Lp` 的 `p` 等参数 | 调用方 |

`is_trained` 的默认值是 `true` 而不是 `false`，这一点必须背下来：它意味着「**忘了重写构造函数**」的索引会宣称自己能 `add`，然后在编码那一步读到空码本。所有需要训练的族都必须主动改回 `false`。

### 纯虚与默认实现的分界

| 成员 | 基类形态 | 基类行为 | 典型覆盖者 |
|---|---|---|---|
| `add` | 纯虚 `= 0` | 无 | `IndexFlatCodes`、`IndexIVF`、`IndexHNSW` |
| `search` | 纯虚 `= 0` | 无 | 每个具体索引必写 |
| `reset` | 纯虚 `= 0` | 无 | `IndexFlatCodes`、`IndexIVF` |
| `train` | 虚，有函数体 | **空实现**，不置 `is_trained` | `IndexIVF`、`IndexPQ`、`IndexScalarQuantizer`、`IndexHNSW` |
| `add_with_ids` | 虚，有函数体 | 抛「not implemented for this type of index」 | `IndexIVF`、`IndexIDMapTemplate` |
| `range_search` | 虚，有函数体 | 抛「range search not implemented」 | `IndexFlatCodes`、`IndexIVF` |
| `reconstruct` | 虚，有函数体 | 抛「reconstruct not implemented for this type of index」 | `IndexFlatCodes`、`IndexIVF` |
| `assign` | 虚，有函数体 | **真实现**：分配 `n*k` 的 `distances` 再调 `search` | CPU 侧无人重写；`GpuIndex` 有一份 |

表里最容易记错的两行是 `train` 与 `assign`：前者是空壳而非纯虚，后者有实现而非抛异常。真正会无条件抛 `FaissException` 的只有 `add_with_ids`、`range_search`、`reconstruct`、`remove_ids`、`search_subset`、`search1`、`merge_from`、`sa_encode` 这一批「可选项」。

### `SearchParameters` 的所有权纪律

基类只有两个成员：`IDSelector* sel` 与一个虚析构函数，注释写明 `Ownership of the object fields is always to the caller`。虚析构是为了 `dynamic_cast`——子类在 `search` 里把 `const SearchParameters*` 转成自己的类型，转失败就抛「params have incorrect type」。

| 子类 | 声明位置 | 新增字段 |
|---|---|---|
| `SearchParametersIVF` | `faiss/IndexIVF.h` | `nprobe`、`max_codes`、`max_lists_num`、`ensure_topk_full`、`max_empty_result_buckets`、`sel_after_distance`、`quantizer_params`、`inverted_list_context` |
| `SearchParametersPQ` | `faiss/IndexPQ.h` | `search_type`、`polysemous_ht` |
| `SearchParametersHNSW` | `faiss/impl/HNSW.h` | `efSearch`、`check_relative_distance`、`bounded_queue` |
| `IndexRefineSearchParameters` | `faiss/IndexRefine.h` | `k_factor`、`base_index_params` |

`search` 的签名是 `const SearchParameters* params = nullptr`，为 `nullptr` 时子类一律回落到自己的成员变量（`this->nprobe`、`this->efSearch`）。这是一条重要纪律：**参数对象不进入索引内部存储**，调用方负责它的生命周期，索引只在这一次调用期间读它。同一个索引可以被两个线程用两组不同参数并发查，只要参数对象各自在栈上。

### `IndexFlatCodes` 的存储骨架

```cpp
struct IndexFlatCodes : Index {
    size_t code_size;
    MaybeOwnedVector<uint8_t> codes;
};
```

`code_size` 是每个码的字节数，`codes` 是 `ntotal * code_size` 的连续缓冲。`IndexFlat` 构造时把它设成 `sizeof(float) * d`——即码就是原始向量本身，所以它不需要训练。`IndexPQ` 设成 `pq.code_size`，`IndexScalarQuantizer` 设成 `sq.code_size`，这两者需要码本。

`code_size` 与 `d` 的关系直接决定「这个索引要不要求训练」：`code_size == sizeof(float) * d` 意味着无损存原向量，编码是恒等映射，没有可学的东西，`is_trained` 就该是 `true`；`code_size < sizeof(float) * d` 意味着有损压缩，压缩器必须先从数据里学出参数，于是 `is_trained` 初值必须是 `false`。`IndexPQ` 的 `code_size` 是 `M` 字节（`nbits = 8` 时），`IndexScalarQuantizer` 的 8 位模式是 `d` 字节——都比 `4 * d` 小，都得训练。

`codes` 的类型是 `MaybeOwnedVector<uint8_t>` 而不是裸指针，是为了支持 mmap 场景：序列化读入时可以让它指向映射到磁盘的页，而不是复制一份。这个细节与训练状态无关，但它解释了为什么 `add` 里的写入是 `codes.resize((ntotal + n) * code_size)` 而不是「先算容量再 push_back」——连续缓冲一旦扩容，原有码的位置必须原样保留，且新码的起点就是旧的 `ntotal * code_size`。

### `IndexIVF` 的两层结构与 `is_trained` 的推导源

`IndexIVF` 的声明是 `struct IndexIVF : Index, IndexIVFInterface`，`IndexIVFInterface` 又继承 `Level1Quantizer`。所以一个 `IndexIVF` 对象里同时存在两套「索引参数」：`Index` 那一套（`d`、`ntotal`、`is_trained`），和 `Level1Quantizer` 那一套（`quantizer` 指针、`nlist`、`cp` 聚类参数）。

| 归属 | 字段 | 谁在训练时改它 |
|---|---|---|
| `Index` | `is_trained` | `IndexIVF::train` 末尾 |
| `Level1Quantizer` | `quantizer->ntotal` | `train_q1` 内部的 `quantizer->add(nlist, ...)` |
| `Level1Quantizer` | `quantizer->is_trained` | `train_q1` 内部 |
| `IndexIVF` 自身 | `code_size` | 构造时按编码器类型定 |
| `IndexIVF` 自身 | `by_residual` | 构造时定，训练时决定 `train_encoder` 传原向量还是残差 |

这张表解释了一个反复出现的困惑：**为什么改 `quantizer` 能影响训练判定，改 `nlist` 却不能**。因为 `IndexIVF::is_trained` 的初值表达式只读量化器的两个字段，`nlist` 只在那一刻参与比较；之后 `nlist` 再变，已经算完的布尔不会跟着变。

### `SearchParameters` 家族与索引族的一一对应

参数子类的划分不是按索引名，而是按**搜索预算的来源**：`SearchParametersIVF` 管「扫几条链、最多看多少码」，`SearchParametersPQ` 管「用哪种 PQ 搜索模式、多义阈值多少」，`SearchParametersHNSW` 管「efSearch 多宽」。`IndexRefineSearchParameters` 是个例外，它管的是「用 `k_factor` 倍的候选做重排」。

这些字段全都不进索引，所以同一份索引可以被并发地用不同预算查。但它们也全都不参与训练状态判定——**训练状态与查询预算是两个完全正交的维度**，混在一起想就会以为「调大 `nprobe` 能让未训练的索引可查」。

<figure class="wiki-viz" data-viz="faiss-train-add-sequence" data-kind="sequence-diagram" data-title="train、add、search 三阶段的调用时序：is_trained 在哪一步被写、在哪一步被查"></figure>

## 怎么实现的

### 第一步：构造函数就是 `is_trained` 的第一现场

`Index` 的构造函数初始化列表里 `is_trained(true)` 是唯一一处「默认可用」的声明。所有需要训练的索引族都要在自己的构造函数里推翻它，写法各不相同：

- `IndexIVF` 写表达式：`is_trained = quantizer_in->is_trained && (static_cast<size_t>(quantizer_in->ntotal) == nlist_in);`
- `IndexIVFPQ`、`IndexPQ` 写常量 `false`。
- `IndexScalarQuantizer` 写四选一：`is_trained = qtype == QT_fp16 || qtype == QT_8bit_direct || qtype == QT_bf16 || qtype == QT_8bit_direct_signed;`

`IndexIVF` 那一行是整个机制里信息量最大的：它把「训练」定义为**粗量化器里恰好装着 `nlist` 个中心**。所以你可以不调 `train`、而是手动往量化器里 `add` 恰好 `nlist` 个中心，然后自己把 `is_trained` 置 `true`——机制上完全可行，因为从来没人检查这个 `bool` 是怎么变成 `true` 的。

### 第二步：`train` 的默认实现什么都不做

`Index::train` 的函数体只有一行注释。这个设计的好处是「不需要训练的索引不用写空重写」，坏处是「忘记重写的索引也不会报错」——它会带着 `is_trained` 的初值 `true` 继续跑，然后在编码时读到空码本。这也是为什么 `IndexHNSW::train` 要显式写：

```cpp
void IndexHNSW::train(idx_t n, const float* x) {
    // hnsw structure does not require training
    storage->train(n, x);
    is_trained = true;
}
```

HNSW 图结构本身不需要训练，但它肚子里的 `storage`（可能是 `IndexPQ`、`IndexScalarQuantizer`）需要，所以它转发一次再把结果宣告成 `true`。

### 第三步：`IndexIVF::train` 是两段式

`IndexIVF::train` 先调 `train_q1(n, x, verbose, metric_type)` 训粗量化器（内部是 k-means，训完把中心 `add` 进量化器并把 `quantizer->is_trained` 置 `true`），然后按 `by_residual` 分叉：残差编码模式先用量化器算出每个训练向量的分配号、再算残差，最后 `train_encoder(n, residuals, assign)`；非残差模式直接 `train_encoder(n, tv.x, nullptr)`。收尾只有一行 `is_trained = true`。

这一行的位置很关键：它**在编码器训练之后**。粗量化器训完但编码器没训完的中间态里，`is_trained` 仍然是 `false`——这是全流程里唯一的「部分就绪」保护，靠的是顺序而不是额外状态。

### 第四步：`add` 的守卫不在 `add_with_ids`，在 `add_core`

`IndexIVF::add` 只有一行：`add_with_ids(n, x, nullptr)`。`add_with_ids` 做了三件事——查 `quantizer` 非空、查 `invlists` 非空、调 `quantizer->assign` 算出 `coarse_idx`——然后进 `add_core`。`is_trained` 的检查在 `add_core` 函数体开头（`FAISS_THROW_IF_NOT(coarse_idx)` 之后）：

```cpp
FAISS_THROW_IF_NOT(coarse_idx);
FAISS_THROW_IF_NOT(is_trained);
direct_map.check_can_add(xids);
```

所以「未训练直接 add」这条路上，粗分配**已经跑完**才被拒。对未训练的 IVF，粗量化器是空索引，这一步什么也分不出来；它白跑一趟，但不会崩。而 `IndexFlatCodes::add` 的写法不同，守卫在第一行：

```cpp
void IndexFlatCodes::add(idx_t n, const float* x) {
    FAISS_THROW_IF_NOT(is_trained);
    if (n == 0) { return; }
    codes.resize((ntotal + n) * code_size);
    sa_encode(n, x, codes.data() + (ntotal * code_size));
    ntotal += n;
}
```

这一版是「先验后干」的正统写法：先查训练状态，再扩容、再编码、最后累加 `ntotal`。`n == 0` 的短路放在守卫之后，意味着即使塞零个向量也要先过训练检查。

### 第五步：`search` 的守卫是各写各的

因为 `search` 是纯虚，每个具体索引都在自己的入口重新写一遍检查，措辞与顺序都不统一：

- `IndexIVF::search`：`k > 0` → `quantizer` 非空 → `is_trained`（带 MSG）→ `invlists` 非空 → `dynamic_cast` 参数。
- `IndexIVF::search_preassigned`：`k > 0` → `is_trained`（带 MSG）→ `invlists` 非空。
- `IndexPQ::search`：`k > 0` → `is_trained`（不带 MSG）。
- `IndexScalarQuantizer::search`：先取 `params->sel`，再 `k > 0` → `is_trained` → 度量类型白名单。
- `IndexHNSW::search`：只查 `k > 0`，随后把活交给 `hnsw_search`，后者只查 `storage` 非空——**同样不查 `is_trained`**。
- `IndexFlatCodes::search` 与 `IndexFlat::search`：**完全不查 `is_trained`**，只查 `k > 0`。

最后两条是有意的：`IndexFlatCodes::search` 是家族里的通用实现（解码后算距离），而它的家族成员 `IndexPQ`、`IndexScalarQuantizer` 都自己重写了 `search` 并加了守卫；`IndexHNSW::search` 则把训练状态的把关完全推给了 `storage`——图搜索本身只读 `hnsw.levels` 与邻居表，只要图建起来了就能走，而图只在 `add` 时生长。所以 HNSW 这一族的实际保护点是 `IndexHNSW::add` 里那句 `FAISS_THROW_IF_NOT(is_trained)`：**没训练过就进不了向量，也就建不出图**。基类这一版之所以敢不查，是因为走这条路的 flat 索引永远 `is_trained == true`——它把正确性寄托在「走这条路的索引都不需要训练」上。

### 第六步：两种宏，两种文案

`FaissAssert.h` 里 `FAISS_THROW_IF_NOT(X)` 展开成 `FAISS_THROW_FMT("Error: '%s' failed", #X)`，`FAISS_THROW_IF_NOT_MSG(X, MSG)` 先取反再走 `FAISS_THROW_IF_MSG`，格式化串变成 `"Error: '%s' failed: " MSG`。两者最终都 `throw faiss::FaissException(...)`，并顺带把 `__PRETTY_FUNCTION__`、`__FILE__`、`__LINE__` 一起塞进构造函数——所以 `what()` 里除了文案还有函数名与位置，`msg` 字段里只有文案。

`FaissException` 本身是空的：一个 `std::string msg` 加两个构造函数加 `what()`。没有错误码、没有分类枚举，上层想区分「未训练」与「参数类型错」只能去匹配字符串。这是 faiss 的 C++ 接口留给绑定层的一道活。

### 第七步：`assign` 不是纯虚，它是 `search` 的糖

```cpp
void Index::assign(idx_t n, const float* x, idx_t* labels, idx_t k) const {
    std::vector<float> distances(n * k);
    search(n, x, k, distances.data(), labels);
}
```

它只关心标签，所以自造一块距离缓冲把 `search` 的 `distances` 参数喂掉。这条实现有两个直接后果：其一，`assign` 的失败模式与 `search` 完全一致（子类 `search` 的守卫就是 `assign` 的守卫）；其二，它按 `n * k` 分配临时缓冲，`n` 很大时这块内存是实打实的开销，所以对内存敏感的路径会绕过 `assign` 直接调 `search`。在整个 CPU 侧，没有第二个索引重写过 `assign`；唯一的例外是 GPU 侧的 `GpuIndex`，它把标签搬运挪到了显存里。

### 第八步：所谓「三步契约」，实际是「三步 + 一票可选项」

必须实现的是三个纯虚：`add`、`search`、`reset`。`train` 有默认空实现，所以严格说它「可以不实现」。`add_with_ids`、`range_search`、`reconstruct`、`remove_ids`、`search_subset`、`sa_encode`、`merge_from` 全部有默认实现——一律抛异常。这套设计让「最小可用索引」只需要写三个函数，代价是「这个索引不支持某能力」只能在运行时以字符串异常暴露，编译期无能为力。

<figure class="wiki-viz" data-viz="faiss-train-add-guard" data-kind="flow-chart" data-title="未训练直接 add 与未训练直接 search 的拒绝分叉：两层守卫分别在哪一行拦下、报哪一条文案"></figure>

## 一次操作里数据怎么变

拿一个新建的 `IndexIVFFlat`（`d = 128`、`nlist = 64`、粗量化器是空的 `IndexFlatL2`），走一次完整的三步，只看四个数：`is_trained`、`ntotal`、`quantizer->ntotal`、倒排表条目总数。

| 步 | 动作 | `is_trained` | `ntotal` | `quantizer->ntotal` | 倒排条目 |
|---|---|---|---|---|---|
| 0 | 构造完成 | `false` | 0 | 0 | 0 |
| 1 | `train(1024, x)` 开始 | `false` | 0 | 0 | 0 |
| 2 | `train_q1` 跑完 k-means，中心入量化器 | `false` | 0 | 64 | 0 |
| 3 | `train` 收尾置位 | **`true`** | 0 | 64 | 0 |
| 4 | `add(1000, x)`：`quantizer->assign` 出分配号 | `true` | 0 | 64 | 0 |
| 5 | `add_core` 逐条编码入链 | `true` | **1000** | 64 | **1000** |
| 6 | `search(1, q, 10)` 读 `nprobe` 条链 | `true` | 1000 | 64 | 1000 |

第 2、3 步之间的那段窗口值得单独看：粗量化器已经装满了 64 个中心，但 `IndexIVF` 自己的 `is_trained` 还是 `false`。如果这时有人抢跑 `add`，`quantizer->assign` 能正常工作（中心都在），但 `add_core` 的第一道 `is_trained` 守卫会拦下——**索引宁可拒绝一次能算的调用，也不让「半训练」状态漏进库**。这是用顺序换来的保护，`is_trained` 没有第三种取值来表达「部分就绪」。

第 0 步到第 1 步之间还有一个易忽略的细节：`train_q1` 内部的 `train_q1_impl` 在 `quantizer_trains_alone == 0`（默认）那一支里会先 `quantizer->reset()`，所以重复 `train` 会把旧中心清掉重建，`quantizer->ntotal` 在训练过程中一度回到 0。另两个分支不走这条：`== 1` 是把训练集直接转给量化器，`== 2` 是先用 flat 索引跑 k-means 再把中心塞进量化器。另一个后果更隐蔽：如果训练在 `train_encoder` 阶段抛异常，此时粗量化器已经训好（`quantizer->is_trained` 为 `true`、`ntotal` 等于 `nlist`），而 `IndexIVF` 自己的 `is_trained` 因为还没走到最后一行仍是 `false`。所以「训练失败后直接 `add`」会被 `add_core` 拦下，但报的是训练检查那条，不是量化器为空那条——排障时容易误判成「训练根本没跑」。

### 三个被拒的时刻，各自停在哪一行

把上表里第 3 步之前的三次抢跑分别试一遍，可以看到三种不同的停点：

| 抢跑动作 | 拦它的函数 | 拦它的语句 | 此时已经发生的副作用 |
|---|---|---|---|
| 第 1 步前 `add` | `IndexIVF::add_core` | `FAISS_THROW_IF_NOT(is_trained)` | `quantizer->assign` 已在空量化器上跑完一遍，什么也没分出 |
| 第 2 步后 `add` | `IndexIVF::add_core` | 同一条 | `assign` 这次真算出了 64 个中心下的分配号，但一个码都没写进链 |
| 第 3 步后 `search` | `IndexIVF::search` | `FAISS_THROW_IF_NOT_MSG(is_trained, "IVF index is not trained")` | `k > 0` 与 `quantizer` 非空两道检查已过 |

第一行的「副作用」是最值得记的：`IndexIVF::add_with_ids` 里的 `quantizer->assign` 发生在 `is_trained` 检查之前，所以未训练时 `add` 会白算一遍分配号——`n` 很大时这是一笔真实开销，而且结果被立刻丢弃。第三行则说明 `search` 的检查顺序是「先验 `k`、再验量化器、最后验训练」，所以 `k = 0` 时报的是 `k > 0` 失败，跟训练状态无关。

### `ntotal` 的写入点只有一处，但语义有两套

`IndexFlatCodes::add` 里 `ntotal += n`；`IndexIVF::add_core` 末尾也是 `ntotal += n`；`IndexHNSW::add` 更绕一点——它先让 `storage->add` 推进子索引的 `ntotal`，再 `ntotal = storage->ntotal`，即**直接从子索引抄**。三种写法得到同一个不变式：`ntotal` 等于「成功进入存储的向量数」。

但 `IndexIDMapTemplate` 打破了这个不变式：它的 `add_with_ids_ex` 先调 `index->add_ex`，再把 `n` 个外部 id 推进 `id_map`，最后 `this->ntotal = index->ntotal`——即 **`ntotal` 与 `is_trained` 都是子索引的镜像，不是自己的工作计数**。它的 `reset` 同样先 `index->reset()` 再 `this->is_trained = index->is_trained`。所以对 `IndexIDMap` 来说，问「我训练好了吗」本质是在问「我被包的那个索引训练好了吗」，而 `train` 也只有一行转发。

镜像带来一个可观测的后果：往 `IndexIDMap` 上 `add_with_ids` 时，`id_map.push_back` 与 `ntotal` 同步之间没有原子性，而 `FAISS_THROW_IF_NOT(index->ntotal >= this->ntotal)` 这句只出现在接收 `gpu::Dataset` 的那个重载里——普通 `add_with_ids` 路径上没有任何保证 `id_map.size() == ntotal` 的检查。`IndexIDMap2` 额外维护的 `rev_map` 才有 `FAISS_THROW_IF_NOT(rev_map.size() == this->id_map.size())` 这样的自洽检查。

## 关键取舍

### 取舍一：`is_trained` 默认 `true`，而不是默认 `false`

如果默认 `false`，那么 `IndexFlat`、`IndexFlatIP`、`IndexFlatL2` 这些不需要训练的索引全都要在构造函数里写一行 `is_trained = true`，而忘了写就变成「永远训练不出来」（除非有人调一次空 `train`，它又什么都不做）。默认 `true` 把忘了写的一侧变成「以为能 add 然后编码失败」。

反过来说，同样是「默认不需要训练」的 `IndexLSH`，它的构造函数写的是 `is_trained = !train_thresholds_in`——只有当调用方显式要求学阈值时才需要训练。这说明「不需要训练」不是一个族级属性，而是构造函数当场决定的事。

faiss 选择让「不需要训练的索引」是绝大多数、让它们零成本，代价是「需要训练的索引」必须主动声明`false`，且声明漏了以后错误发生在编码而非入口。**用「默认可用」换掉了「默认安全」**，因为索引族里 flat 类占大头。

### 取舍二：一个 `bool` 而不是三态

真实状态至少有三档：未训练、部分训练（粗量化器好了、编码器没好）、训练完成。faiss 只有两档。好处是读取点极其便宜（一次布尔判断，无锁无原子），坏处是「部分训练」这个状态不可表达——它被压缩进了「函数执行顺序」这一隐式契约里：`IndexIVF::train` 里 `is_trained = true` 必须在 `train_encoder` 之后。

要表达三态就得引入状态机、在每个读取点 switch、并处理旧索引的兼容。**用「靠执行顺序保证」换掉了「状态显式化」**，代价是任何一次 `train` 内部的重构都可能悄悄移动这条边界。

### 取舍三：检查下放子类，基类零检查

如果把检查提进基类，纯虚的 `search` 就不能是纯虚了（要有函数体做检查再调一个 `search_impl`），`add` 同理。这会改动每一个既有索引的类定义，是接口语义层面的破坏。

现在拿到的是：检查散落在十几个函数开头，措辞两套、顺序各异，`IndexFlatCodes::search` 干脆不查。**用「每个子类自己的守卫」换掉了「一处统一关卡」**，代价是「索引是否检查训练状态」变成了一件要逐个去读的事——你不能从基类推断任何索引的行为。

### 取舍四：可选项用「默认抛异常」而不是纯虚

`add_with_ids`、`range_search`、`reconstruct` 如果做成纯虚，每个索引（含 40 多个）都必须写一份，哪怕内容是「我不支持」。默认实现抛异常让「不支持」成为免费能力，也让新索引能增量补齐。

代价是错误推迟到运行时，且类型系统不再告诉你「这个索引能不能 `range_search`」。想让编译器帮忙的调用方只能自己去查文档或 `dynamic_cast`。

## 边界与常见误解

**误解一：以为 `Index::train` 的默认实现会把 `is_trained` 置 `true`。** 它的函数体只有一行注释 `does nothing by default`，一个字段都不改。`is_trained` 变成 `true` 有两条路：构造函数里给初值，或子类重写的 `train` 末尾显式赋值。默认 `train` 两条路都不走。

**误解二：以为 `add`、`search`、`train`、`reconstruct` 是四个纯虚函数。** 纯虚只有三个：`add`、`search`、`reset`。`train` 是空实现，`reconstruct` 的默认实现抛 `FaissException`。把 `train` 当纯虚会让「不需要训练的索引要不要写空重写」这个问题凭空出现——答案是它本来就不用写。

**误解三：以为 `assign` 的默认实现会抛异常。** 它有真实现：分配 `n * k` 的 `distances`，再调 `search`。所以 `assign` 的可用性完全由子类 `search` 决定，它自己不设限制。

**误解四：以为基类会在 `search` 入口拦未训练。** `search` 是纯虚，基类没有实现体，物理上没有位置放检查。所有 `is_trained` 守卫都在子类里，且不是每个子类都写——`IndexFlatCodes::search` 与 `IndexFlat::search` 都不查。

**误解五：以为所有「未训练就调用」都会得到同一条错误。** 至少两种：`FAISS_THROW_IF_NOT(is_trained)` 给 `Error: 'is_trained' failed`；`FAISS_THROW_IF_NOT_MSG(is_trained, "IVF index is not trained")` 给带后缀的版本。还有第三种——`IndexIVF::add_with_ids` 会因为 `quantizer` 为 `nullptr` 先抛「IVF quantizer must not be null」，根本没走到训练检查。

**误解六：以为 `is_trained == true` 就代表索引可用。** 它只代表「码本在位」。训练完再改 `nlist`、训练完再换度量类型、训练完再往量化器里多塞中心，都不会让它变回 `false`。`merge_from` 与序列化读入也不看它。

**误解七：以为 `train` 只能调一次。** 可以反复调：`IndexIVF::train` 走 `train_q1` 时会先 `quantizer->reset()`，旧中心被清掉重建。但重复训练会把 `quantizer->ntotal` 短暂归零，此时若有并发 `add`，会看到「`is_trained` 为真、量化器空」的窗口。

**误解八：以为 `reset()` 会把索引退回未训练状态。** 它不会。`IndexFlatCodes::reset` 只清 `codes` 并把 `ntotal` 归零；`IndexIVF::reset` 只清 `direct_map`、`invlists` 和 `ntotal`。两者**都不碰 `is_trained`**。所以 `reset` 之后再 `add` 不需要重新训练——码本还在，只是数据空了。这个语义是对的（码本来自训练集而不是库内容），但它意味着 `reset` 不是「回到出厂状态」，要回到未训练只能重建对象。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/Index.h` | `Index` | 六个字段与全部虚函数声明；`is_trained` 构造初值 `true` |
| `faiss/Index.h` | `SearchParameters` | 只有 `sel` 与虚析构的参数基类 |
| `faiss/Index.cpp` | `train` | 空实现，不置 `is_trained` |
| `faiss/Index.cpp` | `add_with_ids` | 默认抛「not implemented for this type of index」 |
| `faiss/Index.cpp` | `range_search` | 默认抛「range search not implemented」 |
| `faiss/Index.cpp` | `assign` | 真实现：分配 `distances` 后调 `search` |
| `faiss/impl/FaissAssert.h` | `FAISS_THROW_IF_NOT` | 生成不带原因的「Error: 'X' failed」 |
| `faiss/impl/FaissAssert.h` | `FAISS_THROW_IF_NOT_MSG` | 生成带原因的第二种文案 |
| `faiss/IndexFlatCodes.cpp` | `IndexFlatCodes` | `add` 第一行即 `FAISS_THROW_IF_NOT(is_trained)` |
| `faiss/IndexIVF.cpp` | `IndexIVF` | 构造函数按量化器状态推导 `is_trained` |
| `faiss/IndexIVF.cpp` | `add_core` | `is_trained` 守卫的实际位置（在粗分配之后） |
| `faiss/IndexIVF.cpp` | `search_preassigned` | 第二处带 MSG 的训练检查 |
| `faiss/IndexIVF.cpp` | `quantizer` | 粗量化器；其 `ntotal == nlist` 是训练完成的判据 |
| `faiss/impl/HNSW.h` | `SearchParametersHNSW` | 第三个参数子类，`efSearch` 字段 |
| `faiss/impl/HNSW.h` | `efSearch` | 查询期预算，与训练状态无关 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`Index` 抽象、各索引族的 `train`/`add`/`search` 实现，本页所有符号的出处。
- [faiss C++ API: faiss::Index](https://faiss.ai/cpp_api/struct/structfaiss_1_1Index.html)：`Index` 结构体的完整成员列表与每个虚函数的契约说明。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：哪些索引需要训练、哪些不需要，以及 `IVF`、`PQ`、`HNSW` 的选型依据。
- [faiss wiki: Lower memory footprint](https://github.com/facebookresearch/faiss/wiki/Lower-memory-footprint)：量化索引为什么必须先训练再入库，码本与码的存储关系。

## 与主核 / AI 的关系

主核的索引层同样有「先建、再灌、后查」三段，但把状态显式建了出来：建索引有独立的状态字段与可查询的元数据，而不是一个 `bool` 加约定。对照这一页，五条工程启示：

1. **默认值即契约。** `is_trained` 默认 `true` 决定了「忘了写构造函数」的索引会以「可用」面貌出现。给 agent 设计带状态的接口时，默认值应该朝「安全失败」一侧倒——宁可让不需要训练的实现多写一行，也不要让需要训练的实现悄悄宣称就绪。

2. **可选的检查等于没有检查。** `is_trained` 的读取点分散在十几个函数里、写入点分散在四五个 `.cpp` 里，`IndexFlatCodes::search` 干脆不读。凡是「每个实现自己记得查」的约束，最终都会有一半实现不查。要让 agent 生成这类代码，就得把检查放进不可绕过的调用路径（模板方法、装饰器、统一入口）。

3. **只有两档的状态会藏起第三档。** 「粗量化器好了、编码器没好」这个中间态真实存在，却只能靠 `train` 内部语句顺序保证。凡是靠顺序保证的东西，重构一次就丢。三档以上的状态应当有名字。

4. **错误信息是接口的一部分。** 两套宏导致同一语义两种文案，上层想区分只能匹配字符串。给 agent 写库时，错误类型应当可判别（错误码或异常子类），而不是拼在一句话里。

5. **「不支持」应当是编译期的事，不是运行时字符串。** 默认抛异常让 40 多个索引免于写空实现，但把「这个索引能不能 `range_search`」推到了运行期。若接口允许，用 `if constexpr`、概念约束或能力查询把这件事提前，会让调用方少踩一类坑。
