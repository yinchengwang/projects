---
project: faiss
feature: independent-quantizer
title: 子空间聚类与独立量化器：IVF 粗量化器的可替换接口
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexIVF.h
    symbols: [Level1Quantizer, quantizer, nlist, quantizer_trains_alone, clustering_index]
  - path: faiss/IndexIVF.cpp
    symbols: [train_q1_impl, add_hnsw_quantizer_links, add_core, search_preassigned]
  - path: faiss/IndexIVFIndependentQuantizer.h
    symbols: [IndexIVFIndependentQuantizer, vt, index_ivf, own_fields]
  - path: faiss/IndexIVFIndependentQuantizer.cpp
    symbols: [VTransformedVectors, SubsampledVectors, train, add, search, reconstruct_n]
  - path: faiss/IndexPQ.h
    symbols: [MultiIndexQuantizer, pq]
  - path: faiss/IndexPQ.cpp
    symbols: [MultiIndexQuantizer, train, search]
  - path: faiss/index_factory.cpp
    symbols: [get_trains_alone, fix_ivf_fields]
---

# 子空间聚类与独立量化器：IVF 粗量化器的可替换接口

## 先讲个场景

你有一批高维向量，维度是 128，但它们其实来自两个不同的语义空间：前半段是图像特征，后半段是文本特征。你按最普通的写法建了一个 `IVF4096,PQ16`，粗量化器是默认的 `IndexFlatL2`——k-means 直接在 128 维原始向量上学 4096 个中心。结果很不理想：真正互为近邻的向量被劈到不同桶里，因为图像相似和文本相似在 128 维里混在一起，欧氏距离最近的中心未必是「语义上该待在一起」的中心。

你想起两个办法。第一个办法是让粗量化器不再是简单的扁平 L2 索引，而是一个 HNSW 图，或者一个把 128 维切成若干子空间、各自聚类再取笛卡尔积的 `MultiIndexQuantizer`——后者能表达组合式的中心，中心数量是 `ksub` 的 `M` 次方，却不用真的存下这么多中心。第二个办法更彻底：让「决定进哪个桶」的量化器跟「桶里存什么」的向量不在同一个空间——量化器在自己的低维空间里聚类，桶里存的却是经过 `VectorTransform` 变换后的另一种表示。

这两个办法在 faiss 里都不是改索引内核，而是**换一个 `Index*` 塞进粗量化器的位置**。这是这一页要讲清楚的核心：`IndexIVF` 把「粗量化」抽象成了一个接口，只要对方是 `Index`、能返回中心编号，倒排结构就照单全收，不关心这些中心是怎么学出来的。

## 一句话职责

`Level1Quantizer` 是 IVF 的第一层量化抽象：它只持有一个 `Index* quantizer` 指针、一个 `nlist` 中心数和一个 `quantizer_trains_alone` 训练开关，把「向量归到哪个桶」外包给任意 `Index` 实现。默认用 `IndexFlatL2` 跑 k-means，但换成 HNSW、`MultiIndexQuantizer`（子空间笛卡尔积聚类），或者用 `IndexIVFIndependentQuantizer` 让量化器与载荷走两条不同通道，倒排列表与扫描代码一行都不用改——**换粗量化器不动倒排结构**，这是这套接口存在的全部意义。

## 机制是什么

### 倒排只认中心编号，不认中心的生产方式

`IndexIVF` 的入库主路径是 `add_core`，它的入参里有一个 `coarse_idx` 数组，每个分量就是这条向量归属的桶号。搜索的对应路径是 `search_preassigned`，它接收 `I`（每条查询探查的桶编号矩阵）和 `D`（对应的粗距离）。这两条路径从来不问「这个编号是怎么算出来的」，只把它当下标用。

于是「算编号」这件事就被干净地切了出去：谁来实现那个 `quantizer`，谁就负责 `train` 出中心、`search` 或 `assign` 出编号。倒排列表这边的契约窄到只有三点——编号落在 `[0, nlist)`、中心数量与 `nlist` 对齐、粗距离可用于排序探查桶。这层窄接口是后面所有替换花样能成立的前提。

### 三种训练模式由 `quantizer_trains_alone` 决定

`Level1Quantizer` 里有个 `char quantizer_trains_alone` 字段，取值 0/1/2，写在 `train_q1_impl` 的三条分支里：

- `== 0`：量化器当 k-means 的分配器。内部 `quantizer->reset()` 后用 `Clustering` 迭代，中心最后 `add` 进量化器。这是 `IndexFlatL2` 的默认路径。
- `== 1`：量化器「自己训自己」，把训练集直接喂给 `quantizer->train_ex`，训完用 `FAISS_THROW_IF_NOT_MSG` 校验 `quantizer->ntotal == nlist`。`MultiIndexQuantizer` 与 `ResidualCoarseQuantizer` 走这条。
- `== 2`：先用一个 `IndexFlatL2` 跑 k-means，再把算出的中心 `add` 到量化器；如果量化器本身没训练过，先拿中心表当训练集 `train` 一次。HNSW 这类复杂量化器走这条，因为聚类时不能直接拿它当分配器。

工厂侧有个 `get_trains_alone` 函数，靠 `dynamic_cast` 看粗量化器的真实类型：扁平索引返回 0，`MultiIndexQuantizer` / `ResidualCoarseQuantizer` 返回 1，HNSW 返回 2，其余一律返回 2——注释说得很直白，「复杂索引假定不能当 k-means 索引用」。`fix_ivf_fields` 在构造完 IVF 后把结果写进字段。所以「用哪种训练模式」这件事在字符串工厂里就已经定了，用户不显式指定。

### 子空间聚类：虚拟中心的笛卡尔积

`MultiIndexQuantizer` 是子空间聚类的代表。它的中心不是一张显式的大表，而是一个 `ProductQuantizer pq`：把 d 维切成 M 段，每段独立 k-means 出 `ksub` 个子中心，全部中心集合是这 M 段子中心的笛卡尔积。构造时 `ntotal` 被设成各段 `ksub` 的连乘积——一个虚构的巨大中心数，却只存 `M * ksub * dsub` 个数。训练时它调 `pq.train`，搜索时 `pq.compute_distance_tables` 一次算出查询到每个子中心的距离，再用块搜索找出笛卡尔积里最近的 k 个组合。它的 `add` 和 `reset` 直接标着「will crash at runtime」——因为中心是虚拟的，根本没有可加的实体。这正是它能当粗量化器的原因：IVF 只调用它的 `train` 和 `search`（或 `assign`），从不往里 `add` 向量。

### 独立量化器：量化器与载荷走两条通道

`IndexIVFIndependentQuantizer` 把替换玩到了极致。它自己是一个 `Index`，持有三个指针：`quantizer`（第一通道，喂原始输入向量）、`vt`（`VectorTransform`，把原始向量变换成载荷表示）、`index_ivf`（真正存码的倒排索引，自带第二个量化器）。构造时校验 `vt->d_in == d && vt->d_out == index_ivf->d`——即量化器吃 d 维输入，载荷吃变换后的维度，两者允许不同。

训练顺序是这套机制的关键：`train` 先让 `quantizer` 在自己的空间里学 nlist 个中心；如果有 `vt` 且未训练，再训 `vt`；然后把主量化器的中心 `reconstruct_n` 出来、过一遍 `vt`，塞进 `index_ivf` 自己的量化器（必要时先 `train`）；最后对（可选降采样并变换后的）训练向量做残差编码训练。搜索时 `search` 先用主量化器在原始空间找 nprobe 个桶编号，再把查询过 `vt` 后送进 `search_preassigned`。**主量化器只负责指路，载荷量化器只负责编码，两者靠中心编号对接。**

### 它不解决什么

不保证主量化器与载荷量化器的距离尺度一致——构造函数特意把 `IndexIVFPQ` 的 `use_precomputed_table` 设成 -1，注释写明预计算表用的是粗量化器给的距离，已经和 IVFPQ 不同步。不支持搜索期参数：`search` 开头直接 `FAISS_THROW_IF_MSG(params, "search parameters not supported")`，所以 `nprobe` 只能从 `index_ivf` 成员读，不能靠 `SearchParametersIVF` 临时覆盖。不负责 `vt` 的所有权——`own_fields` 决定析构时删不删，默认 `false`。

<figure class="wiki-viz" data-viz="faiss-indep-quant-interface-matrix" data-kind="matrix-grid" data-title="标准粗量化与可替换量化器的接口对照矩阵：训练模式、中心形态与倒排契约"></figure>

## 数据结构长什么样

### `Level1Quantizer` 的五个字段

```cpp
struct Level1Quantizer {
    Index* quantizer = nullptr;
    size_t nlist = 0;
    char quantizer_trains_alone = 0;
    bool own_fields = false;
    ClusteringParameters cp;
    Index* clustering_index = nullptr;
};
```

| 字段 | 类型 | 默认值 | 作用 |
|---|---|---|---|
| `quantizer` | `Index*` | `nullptr` | 被替换的核心；任意索引，只要能 `train` / `search` / `assign` |
| `nlist` | `size_t` | 0 | 期望中心数；必须与量化器训练出的中心数相等 |
| `quantizer_trains_alone` | `char` | 0 | 0/1/2 三种训练模式开关 |
| `own_fields` | `bool` | `false` | 析构时是否 `delete quantizer` |
| `clustering_index` | `Index*` | `nullptr` | 覆盖聚类用的分配器；为空时用量化器自己 |

`IndexIVFInterface` 继承 `Level1Quantizer`，所以一个 `IndexIVF` 对象里这套字段和 `Index` 那套（`d` / `ntotal` / `is_trained`）并存。真正被 `add_core` / `search_preassigned` 读的只有 `quantizer` 和 `nlist`——这就是窄接口的全部实体。

### 三种量化器形态的对照

| 形态 | 中心是否实体 | `train` 做什么 | 典型 `quantizer_trains_alone` | 能否当 `add_core` 的分配器 |
|---|---|---|---|---|
| `IndexFlatL2` | 是，`ntotal == nlist` | 无（靠 IVF 用 `Clustering` 填入） | 0 | 能 |
| `IndexHNSWFlat` | 是，图节点即中心 | 建图 | 2 | 能 |
| `MultiIndexQuantizer` | 否，笛卡尔积虚拟中心 | `pq.train` 学子中心 | 1 | 能（`search` 返回组合编号） |
| `ResidualCoarseQuantizer` | 是，多层残差中心 | 逐层训练 | 1 | 能 |
| 独立量化器主通道 | 是，在自己的空间 | k-means + `vt` + 载荷编码 | 由内部 `Level1Quantizer` 管 | 经 `assign` 间接产出编号 |

### `IndexIVFIndependentQuantizer` 的三指针结构

```cpp
struct IndexIVFIndependentQuantizer : Index {
    Index* quantizer = nullptr;
    VectorTransform* vt = nullptr;
    IndexIVF* index_ivf = nullptr;
    bool own_fields = false;
};
```

| 指针 | 输入空间 | 在训练中的角色 | 在搜索中的角色 |
|---|---|---|---|
| `quantizer` | 原始 d 维 | 学 nlist 个主中心 | 找 nprobe 个桶编号 |
| `vt` | d → `index_ivf->d` | 变换训练集与中心表 | 变换查询向量 |
| `index_ivf` | 变换后维度 | 训载荷编码器 | 扫桶、算近似距离、出 TopK |

这里有个极易读错的地方：`index_ivf` 自己也有一个 `quantizer`（`Level1Quantizer::quantizer`），那是**第二个**量化器，存的是「过 `vt` 后的主中心」，用来算残差。主 `quantizer`（本结构体的第一个字段）和它不是同一个对象。

### 中心数与桶号空间的对齐约束

`IndexIVF` 的桶号来自量化器返回的中心下标，所以量化器的中心数必须等于 `nlist`。三种途径满足它：默认 k-means 直接产出 nlist 个中心；`MultiIndexQuantizer` 用 `ntotal = ∏ ksub` 报出一个虚拟的、可配置成 nlist 的中心数；独立量化器则靠 `train` 里 `quantizer->reconstruct_n(0, nlist, ...)` 显式取 nlist 个中心。构造函数还有一道前置检查——若量化器已训练且 `ntotal != 0`，必须等于 `nlist`，否则 `FAISS_THROW_IF_NOT` 直接拒绝。

### 中心编号如何编码进倒排条目

`Level1Quantizer` 除了持有量化器指针，还提供了 `coarse_code_size`、`encode_listno`、`decode_listno` 三个成员，负责把桶号按字节写进每条码的头部。桶号需要的字节数由 `nlist` 决定（从 `nlist - 1` 不断右移 8 位直到为 0），所以它是一个变长前缀——`nlist` 越大，每条码前面留出的编号字段越宽。这部分完全由 `nlist` 一个参数推导，与量化器的具体类型无关。

正因为桶号编码只依赖 `nlist`，替换量化器时才不需要动存储格式：无论编号来自扁平 k-means、HNSW 节点，还是笛卡尔积组合，最终写进码里的都是一个落在 `[0, nlist)` 的整数，编码宽度、倒排条目布局、扫描时的解码路径全都原样复用。这也是「接口窄」能落到数据结构层面的原因——抽象不只体现在函数调用上，还体现在序列化布局上。

<figure class="wiki-viz" data-viz="faiss-indep-quant-relations" data-kind="graph-relate" data-title="独立量化器到倒排列表的指向关系：两个量化器与 VectorTransform 如何靠中心编号对接"></figure>

## 怎么实现的

### 第一步：`train_q1_impl` 的三路分叉

`train_q1_ex` / `train_q1_encoded` 都只是给 `train_q1_impl` 传不同的数据形态（fp32 / fp16 / 编码后）。真正的分支在 `train_q1_impl` 里：先校验 `quantizer` 非空、codec 维度一致，然后看量化器是否已经「训练过且中心数正好等于 nlist」——若是直接跳过训练；否则按 `quantizer_trains_alone` 进 0/1/2 三路。第 0 路里还夹着 SuperKMeans 与用户自定义 `clustering_index` 两个子分支，并有一串前置拒绝：SuperKMeans 不能配 `clustering_index`、不能配编码数据、只接受 L2 或球面内积。

### 第二步：HNSW 当粗量化器的额外连边

第 0 路末尾有个 `add_hnsw_quantizer_links`：如果量化器是 `IndexHNSWFlat` 且 `level_0_link_samples_per_node > 0`，会额外采样训练向量往 HNSW 的第 0 层补连边。这是为「量化器即检索图」准备的——中心不仅要能算距离，还要在图里可达。这段逻辑说明「量化器接口」并不是完全透明：某些具体量化器会在训练末尾追加自己的动作，但它仍然没有改动 `add_core` 一行代码。

### 第三步：`MultiIndexQuantizer` 的虚拟中心搜索

`MultiIndexQuantizer::train` 调 `pq.train` 后把 `is_trained` 置真、`ntotal` 置成各段 `ksub` 的连乘。`search` 先 `compute_distance_tables` 得到每段每个子中心的距离，再在笛卡尔积上做块搜索（`multi_index_quantizer_search_bs` 控制批大小），返回组合编号。产出的编号天然落在 `[0, ∏ksub)`，只要这个值配成 IVF 的 `nlist`，倒排列表就把它当普通桶号用。这就是子空间聚类替代标准粗量化的完整机制——中心不显式存在，但接口一致。

### 第四步：独立量化器的四段训练

`IndexIVFIndependentQuantizer::train` 严格分四段：主量化器训练 → `vt` 训练 → 中心搬运 → 载荷编码训练。中心搬运段先 `reconstruct_n` 取主中心，过 `vt`，再把它们加进 `index_ivf->quantizer`（若未训练先训）。载荷段用 `SubsampledVectors` 做可选降采样（上限 `train_encoder_num_vectors()`），再用 `VTransformedVectors` 变换，最后按 `by_residual` 分叉：残差模式用主量化器 `assign` 出编号、用载荷量化器算残差，再 `train_encoder`；非残差模式直接在变换后的向量上训。收尾把 `index_ivf->is_trained` 和自己的 `is_trained` 都置真。

### 第五步：入库与搜索的编号对接

`add` 先用主 `quantizer->search(n, x, 1, ...)` 找每个向量最贴近的一个主中心，得到 `I`；再把原始向量过 `vt` 得到 `tv.x`；最后 `index_ivf->add_core(n, tv.x, nullptr, I.data())`——**桶编号来自主通道，码来自变换通道**。`search` 同理：主量化器在原始空间找 nprobe 个编号进 `I` 和 `D`，查询过 `vt` 后进 `search_preassigned(n, tv.x, k, I.data(), D.data(), ...)`。两个通道只在「编号」这一个整数上汇合。

### 第六步：工厂自动挑选训练模式

用户写 `IVF4096,IMI2x8` 这类字符串时，`index_factory` 造出粗量化器后调 `fix_ivf_fields`，后者用 `get_trains_alone` 的 `dynamic_cast` 链判断类型、写进 `quantizer_trains_alone`。所以「子空间聚类用模式 1、HNSW 用模式 2、扁平用模式 0」是工厂替用户决定的。手工构造 `IndexIVF` 时这个字段不会自动设，得自己填。

<figure class="wiki-viz" data-viz="faiss-indep-quant-state-diff" data-kind="state-diff" data-title="换粗量化器前后中心分布与列表长短的差异：负载均衡如何随量化器改变"></figure>

## 一次操作里数据怎么变

拿一个 `d = 128` 的独立量化器场景看一次完整训练与入库，只盯四个量：主量化器中心数、载荷量化器中心数、桶号来源、`is_trained`。

| 步 | 动作 | 主量化器 `ntotal` | 载荷量化器 `ntotal` | 桶号来自 | `is_trained` |
|---|---|---|---|---|---|
| 0 | 构造完成 | 0 | 0 | — | `false` |
| 1 | 主量化器 k-means 出 4096 中心 | 4096 | 0 | — | `false` |
| 2 | `vt` 训练完成 | 4096 | 0 | — | `false` |
| 3 | 中心过 `vt` 加入载荷量化器 | 4096 | 4096 | — | `false` |
| 4 | 载荷编码器训练完、置位 | 4096 | 4096 | — | `true` |
| 5 | `add` 一批向量 | 4096 | 4096 | 主量化器 `search` 的 `I` | `true` |
| 6 | `search` 一批查询 | 4096 | 4096 | 主量化器 `search` 的 `I`/`D` | `true` |

第 3 步是这套机制最特别的一笔：主中心被变换后**复制**了一份进载荷量化器，于是一个 IVF 对象里两份「中心表」并存。它们维度不同、用途不同，但编号一一对应——主量化器返回桶号 7，载荷量化器也把桶 7 当成「中心 7 的残差空间」。对应关系靠的是训练时那份搬运，而不是运行时校验。换句话说，两份中心表的一致性是一次性的：训练结束那一刻对齐，之后再没有任何机制去复查它们是否仍然匹配。如果你在训练后手动改了主量化器的中心，`index_ivf` 那份不会跟着变，倒排仍然按旧编号解码，结果会静默地错下去。这种「训练期对齐、运行期不复查」的约定在 faiss 里相当常见，也属于替换量化器时必须知道的隐性前提。

### 换量化器到底改变了什么

把同一个训练集分别用 `IndexFlatL2` 和 `MultiIndexQuantizer` 当粗量化器，列表长度分布会明显不同：扁平 k-means 倾向于造出大小相近的球状桶；笛卡尔积中心因为是组合式的，某些组合中心会吸引远多于其他的向量，长尾更重。列表长短直接决定 `nprobe` 扫描时的实际工作量——桶越大，扫得越慢。所以量化器的选择不只是「召回高不高」，还直接落到「每条列表多长、扫描极值多大」这个负载均衡问题上。

### 一个被刻意关掉的加速

独立量化器构造时若发现 `index_ivf` 是 `IndexIVFPQ`，会把 `use_precomputed_table` 设成 -1。原因是 IVFPQ 的预计算表用的是「粗量化器给的距离」，而在独立量化器里粗距离来自另一个空间的表，两者对不上，用预计算表会算错。这是接口替换带来的真实代价：**换了量化器，依赖粗距离的加速就得关掉**。

## 关键取舍

### 取舍一：接口窄到只剩编号

`add_core` / `search_preassigned` 只吃桶号和粗距离，不碰量化器内部。好处是替换成本几乎为零——HNSW、PQ 笛卡尔积、独立量化器都能塞进来。代价是这层接口对「距离尺度一致性」没有任何保证，独立量化器只能靠手动关掉预计算表来兜底。把检查留给具体实现，是 faiss 一贯的做法。

### 取舍二：虚拟中心省内存，牺牲可解释性

`MultiIndexQuantizer` 用笛卡尔积把中心数从「存一张 nlist 行大表」压成「存 M 段子中心」，内存优势巨大。代价是中心不可枚举、不可单独 `add`、不能当普通索引用（`add` / `reset` 直接崩），而且 `ntotal` 是个连乘出来的虚数。它更像一个「能算距离的编号生成器」，而非真正的索引。

### 取舍三：三条训练模式 vs 一个统一入口

`quantizer_trains_alone` 用 0/1/2 编码三种训练路径，比强行统一成一个接口简单得多，也让工厂能用一个 `dynamic_cast` 链自动选模式。代价是这是个 `char` 而不是枚举，语义只能靠注释和工厂的约定；手工构造时填错值不会在编译期被发现，只会在训练时以「nlist not consistent with quantizer size」之类的运行时错误暴露。

### 取舍四：两份中心表换来空间解耦

独立量化器维护主量化器和载荷量化器两份中心，代码与内存都更复杂。换来的是「决定分桶的空间」和「存码的空间」可以完全不同——图像特征聚类、文本特征编码这类异构场景才有解。**用双倍中心表换跨空间检索能力**，这是标准 IVF 做不到的。

## 边界与常见误解

**误解一：以为换粗量化器要改 `add_core` / `search_preassigned`。** 不用。这两条路径只吃 `coarse_idx` / `I` / `D`，编号从哪来它们不关心。这正是接口抽象的价值。

**误解二：以为 `MultiIndexQuantizer` 存了 nlist 个中心。** 没有。它只存 M 段子中心（`M * ksub * dsub` 个数），`ntotal` 是各段 `ksub` 的连乘，是笛卡尔积的虚拟规模。`add` 和 `reset` 在这类上会直接崩，因为根本没有实体向量可加。

**误解三：以为 `quantizer_trains_alone == 1` 是「不训练」。** 恰恰相反，它是「量化器自己训自己」——训练集直接喂 `quantizer->train_ex`，训完必须校验 `ntotal == nlist`。三个取值的语义分别是「当 k-means 分配器」「自己训自己」「先 flat 聚类再搬运中心」，没有一个是「跳过训练」。

**误解四：以为独立量化器里只有一个量化器。** 有两个：结构体自己的 `quantizer`（吃原始输入、指路），和 `index_ivf` 内部的 `Level1Quantizer::quantizer`（吃过 `vt` 的中心、算残差）。训练时前者把中心 `reconstruct_n` 出来过 `vt` 喂给后者。

**误解五：以为独立量化器支持 `SearchParametersIVF`。** 不支持。`search` 第一行就 `FAISS_THROW_IF_MSG(params, "search parameters not supported")`，`nprobe` 只能读 `index_ivf->nprobe`。这一族牺牲了运行时参数灵活性。

**误解六：以为换量化器后所有加速都还在。** 不一定。独立量化器构造时会把 `IndexIVFPQ` 的 `use_precomputed_table` 强制设 -1，因为预计算表依赖的粗距离与新量化器的距离不同步。替换接口的成本往往藏在这些细节里。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexIVF.h` | `Level1Quantizer` | 粗量化器抽象：quantizer / nlist / quantizer_trains_alone |
| `faiss/IndexIVF.h` | `clustering_index` | 可覆盖的聚类分配器 |
| `faiss/IndexIVF.cpp` | `train_q1_impl` | 0/1/2 三路训练分叉与前置拒绝 |
| `faiss/IndexIVF.cpp` | `add_hnsw_quantizer_links` | HNSW 量化器的第 0 层补连边 |
| `faiss/IndexIVF.cpp` | `add_core` / `search_preassigned` | 只认中心编号的倒排路径 |
| `faiss/IndexIVFIndependentQuantizer.h` | `IndexIVFIndependentQuantizer` | 三指针 + own_fields 结构 |
| `faiss/IndexIVFIndependentQuantizer.cpp` | `VTransformedVectors` / `SubsampledVectors` | 变换与降采样辅助视图 |
| `faiss/IndexIVFIndependentQuantizer.cpp` | `train` / `add` / `search` | 四段训练与双通道对接 |
| `faiss/IndexPQ.h` | `MultiIndexQuantizer` | 虚拟中心的笛卡尔积量化器 |
| `faiss/IndexPQ.cpp` | `MultiIndexQuantizer` | `pq.train` 与虚拟中心搜索 |
| `faiss/index_factory.cpp` | `get_trains_alone` / `fix_ivf_fields` | 工厂按类型自动选训练模式 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`Level1Quantizer`、`MultiIndexQuantizer`、`IndexIVFIndependentQuantizer` 的定义与实现出处。
- [faiss wiki: Guidelines to choose an index](https://github.com/facebookresearch/faiss/wiki/Guidelines-to-choose-an-index)：粗量化器与倒排索引的选型依据。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：子空间量化与笛卡尔积中心的理论基础。

## 与主核 / AI 的关系

主核的索引层把「分区策略」做成了可插拔的目录对象，这一点和 faiss 把粗量化器抽象成 `Index*` 接口高度同构。五条工程启示：

1. **接口越窄，替换越便宜。** faiss 的倒排只认中心编号，所以换量化器几乎零成本。给 agent 设计可替换组件时，先问「下游真正依赖这个组件的哪几个字段」，把接口砍到只剩那些——依赖越少，生态越容易长出来。

2. **虚拟资源要显式标记不可变性。** `MultiIndexQuantizer` 的 `ntotal` 是算出来的虚数、`add` 会崩，这类「看起来像索引但不能当索引用」的对象最容易误用。系统应当对这类资源标出能力位，而不是靠运行时崩溃告诉调用方。

3. **同一抽象里的模式开关要用枚举，不要用裸 `char`。** `quantizer_trains_alone` 的 0/1/2 只有注释能解释，手工构造填错无从校验。给 agent 生成配置时，模式这种东西应当是可枚举、可校验的类型，让错误停在构造期。

4. **换实现要排查隐性耦合。** 独立量化器换量化器后必须手动关掉预计算表，因为表依赖的粗距离已经不同步。解耦从来不是免费的——替换一个组件时，凡依赖它内部量的优化都要逐个复查。

5. **双通道要在唯一的汇合点上校验。** 独立量化器靠「中心编号」这一个整数把原始空间与变换空间接起来，对应性全靠训练时的中心搬运保证，运行时没有校验。当两个子系统只靠一个标识符对接时，要在对接点做一次显式的一致性检查，而不是假设训练阶段永远正确。
