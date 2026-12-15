---
project: faiss
feature: clone-index
title: clone_index 深拷贝索引：动态类型分派、内层件递归与所有权重建
page_type: feature
schema_version: 2
refs:
  - path: faiss/clone_index.h
    symbols: [clone_index, Cloner, clone_Quantizer, clone_binary_index]
  - path: faiss/clone_index.cpp
    symbols: [TRYCLONE, clone_Index, clone_IndexIVF, clone_InvertedLists, reset_AdditiveQuantizerIndex]
  - path: faiss/IndexIVF.h
    symbols: [IndexIVF, invlists, own_invlists, quantizer]
  - path: faiss/IndexIDMap.h
    symbols: [IndexIDMap, IndexIDMap2, IndexIDMapTemplate]
  - path: faiss/IndexRefine.h
    symbols: [IndexRefine, IndexRefineFlat, base_index, refine_index]
  - path: faiss/impl/FaissAssert.h
    symbols: [FAISS_THROW_MSG, FAISS_THROW_FMT, FAISS_THROW_IF_NOT_FMT]
---

# clone_index 深拷贝索引：动态类型分派、内层件递归与所有权重建

## 先讲个场景

你有一个训好的 `IndexIVFPQ`，想拿它做快照：一份继续在线写，另一份冻结起来跑离线评测。很自然地写 `Index* snapshot = new IndexIVFPQ(*orig)`——用拷贝构造。编译通过，跑起来也像没问题，直到你往 `orig` 里 `add` 一批新向量，再去查 `snapshot`，发现它的搜索结果也变了。更糟的是程序退出时两次析构同一块内存，直接 double free。

原因藏在 `IndexIVFPQ` 的内部：它有一个 `quantizer` 指针、一个 `invlists` 指针，拷贝构造只是把这两个指针的值复制过来——两份索引指向同一个粗量化器、同一组倒排表。这叫浅拷贝。faiss 为此提供的正解是 `clone_index(orig)`：它不是简单调用拷贝构造，而是先用 `dynamic_cast` 认出索引的动态类型、调对应类型的拷贝构造得到外壳，再**逐个重建内部指针指向的对象**——量化器递归 clone、倒排表 clone、预变换链上每个 `VectorTransform` 逐个 clone。做完之后，两份索引除了数值相同，内存上毫无瓜葛。

但 `clone_index` 并不是万能的：它是「不支持就抛异常」而非「能拷就拷」。碰到一个没登记在分派链里的索引类型，`clone_Index` 尾部直接 `FAISS_THROW_FMT("clone not supported for this Index type %s", typeid(*index).name())`。这一页讲清这份分派链长什么样、哪些类型在链上、内层件怎么递归、`own_fields`/`own_invlists` 为什么必须在 clone 后重新置位，以及浅拷贝到底会在哪里咬你。

## 一句话职责

`clone_index(index)` 通过 `Cloner` 用一串 `dynamic_cast`/`TRYCLONE` 按「最具体到最一般」的顺序识别索引动态类型，调其拷贝构造得到外壳，再递归 clone `quantizer`、`invlists`、`storage`、`chain` 等内部指针并重建 `own_fields`/`own_invlists`/`aq` 等所有权与别名关系，产出一份数值相同但内存完全独立的索引；未知类型以异常拒绝。

## 机制是什么

### 为什么需要独立的一层，而不是拷贝构造

faiss 的索引是组合结构。`IndexIVF` 持 `quantizer`（粗量化器）与 `invlists`（倒排表）两个指针；`IndexPreTransform` 持一个内层 `index` 和一条 `chain`（预处理变换列表）；`IndexHNSW` 持图结构 `hnsw`（按值）与 `storage`（向量存储，按指针）；`IndexRefine` 持 `base_index` 与可选的 `refine_index`。默认拷贝构造会原样复制指针值，让两个对象共享这些子对象。对「快照」「多线程各持一份」「分发到别的进程」这类用途，共享是灾难：一边改另一边跟着变，且析构时会重复释放。

`clone_index` 的职责就是把这些指针指向的子对象全部深复制一遍，同时保留每个索引族特有的字段语义。它不是某个索引的成员函数，而是一个独立的自由函数——因为 faiss 的 `Index` 基类没有虚拷贝构造，无法在不知道动态类型的情况下完成正确复制。

### `TRYCLONE` 宏：一行一次动态类型试探

整个分派的地基是这个宏：

```cpp
#define TRYCLONE(classname, obj)                       \
    if (const classname* clo##classname =              \
                 dynamic_cast<const classname*>(obj)) { \
        return new classname(*clo##classname);         \
    } else
```

它做三件事：`dynamic_cast` 试探动态类型；命中就调该类型的拷贝构造 `new classname(*...)`；不命中就接上 `else`，让下一个 `TRYCLONE` 继续试。一串 `TRYCLONE` 展开是一个 `if ... else if ... else` 链，最后一个 `else` 里抛异常。宏注释写得很清楚：「assumes there is a copy constructor ready. Always try from most specific to most general」——**顺序必须从最具体到最一般**，因为派生类也是基类的实例，`dynamic_cast<IndexFlat*>` 对 `IndexFlatL2` 会成功，若先试基类就会把 `IndexFlatL2` 错拷成 `IndexFlat`。

### 分派是按族分层展开的

`clone_Index` 不是一条长长的平铺链，而是分成若干族函数：`clone_IndexIVF`、`clone_IndexHNSW`、`clone_IndexNSG`、`clone_IndexRefine`、`clone_IndexIDMap`、`clone_IndexRowwiseMinMax`、`clone_AdditiveQuantizerIndex` 等。主函数先用一串 `TRYCLONE` 处理独立类型（`IndexPQ`、`IndexLSH`、`IndexFlat1D`、`IndexFlatL2`、`IndexFlatIP`、`IndexLattice`、`IndexPQFastScan`、`IndexEDEN`、`IndexScalarQuantizer`、`IndexRaBitQ`、`MultiIndexQuantizer`），然后按 `dynamic_cast` 到族基类分派到族函数，族函数内部再用 `TRYCLONE` 识别该族的具体子类。这种「先分族、再分具体类」的两级结构，让每个族可以独立维护自己的类型清单。

### 内层件的递归重建

外壳复制完只是第一步。`Cloner::clone_Index` 在识别到组合索引后，会逐个重建它持有的指针：

| 索引族 | 需要重建的内层件 | 重建方式 |
|---|---|---|
| `IndexIVF` | `quantizer`、`invlists` | `clone_Index(ivf->quantizer)`、`clone_InvertedLists(ivf->invlists)` |
| `IndexPreTransform` | `index`、`chain` 各变换 | `clone_Index(ipt->index)`，逐个 `clone_VectorTransform` |
| `IndexIDMap` | `index` | `clone_Index(idmap->index)` |
| `IndexHNSW` | `storage` | `Cloner::clone_Index(ihnsw->storage)`，注释「make sure we don't get a GPU index here」 |
| `IndexNSG` | `final_graph`、`storage` | `make_shared<Graph>(*old_graph)`、`clone_Index` |
| `IndexRefine` | `base_index`、可选 `refine_index` | 各自 `clone_Index` |
| `Index2Layer` | `q1.quantizer` | `clone_Index(i2l->q1.quantizer)` |

这就是「深拷贝」的实质：递归发生在每一个持有子索引的对象上，直到遇到叶子索引（如 `IndexFlatL2`）为止。叶子索引的拷贝构造足够，因为它们不持有指向别处的指针。

### 所有权标志的重建

复制指针之后还必须重建所有权，否则 clone 出来的对象不知道自己该不该释放这些子对象。`IndexIVF` 分支里，`clone_IndexIVF` 只负责外壳，主函数继续：若 `ivf->invlists == nullptr` 就把 clone 的也置空，否则 `res->invlists = clone_InvertedLists(ivf->invlists); res->own_invlists = true;`，并 `res->own_fields = true`、`res->quantizer = clone_Index(ivf->quantizer)`。`IndexPreTransform`、`IndexIDMap`、`IndexHNSW` 等分支同样把 `own_fields = true` 写上——**clone 出来的内层件总是归 clone 自己所有**，因为它们全是新分配的。这一步是深拷贝安全的关键：只复制指针而不置 `own_fields`，新对象析构时不会释放子对象（泄漏）；反过来若错误地共享但又置了 `own_fields = true`，就会 double free。

<figure class="wiki-viz" data-viz="faiss-clone-graph-relate" data-kind="graph-relate" data-title="原索引与克隆体各自独立的量化器、倒排表与存储：两棵结构各持自己的数组"></figure>

## 数据结构长什么样

### `Cloner`：三个虚方法的可扩展分派器

`faiss/clone_index.h` 声明的接口很小：

```cpp
struct Cloner {
    virtual VectorTransform* clone_VectorTransform(const VectorTransform*);
    virtual Index* clone_Index(const Index*);
    virtual IndexIVF* clone_IndexIVF(const IndexIVF*);
    virtual ~Cloner() {}
};
```

`clone_index(const Index*)` 是自由函数，函数体只有两行：构造一个 `Cloner cl; return cl.clone_Index(index);`。类存在的意义是「useful to override classes with other cloning functions」——GPU 克隆器等场景可以继承 `Cloner` 并重写某几个方法，把索引拷到不同设备上。默认实现里三个方法都是虚的，分派逻辑写在 `clone_index.cpp` 的成员函数里。

### `IndexIVF` 的两个指针与三个所有者标志

```cpp
struct IndexIVF : Index, IndexIVFInterface {
    Index* quantizer;
    InvertedLists* invlists;
    bool own_invlists;
    bool own_fields;   // 来自 Level1Quantizer，管 quantizer
};
```

`quantizer` 指粗量化器，`invlists` 指倒排表容器。`clone_Index` 对这两者分别递归 clone，然后置 `own_invlists = true`、`own_fields = true`。理解这两个标志的含义很重要：它们表示「这个索引负责 delete 这个指针」。原索引可能 `own_fields = false`（量化器由外部持有），但 clone 出来的一律 `true`——因为 clone 分配的新对象没有外部所有者。

`invlists` 的 clone 由匿名命名空间里的 `clone_InvertedLists` 处理，它只认两种具体类型：

```cpp
InvertedLists* clone_InvertedLists(const InvertedLists* invlists) {
    if (auto* ails = dynamic_cast<const ArrayInvertedLists*>(invlists))
        return new ArrayInvertedLists(*ails);
    if (auto* bils = dynamic_cast<const BlockInvertedLists*>(invlists)) {
        auto* bils2 = new BlockInvertedLists(*bils);
        if (bils->packer) bils2->packer = bils->packer->clone();
        return bils2;
    }
    FAISS_THROW_FMT("clone not supported for this type of inverted lists %s",
                    typeid(*invlists).name());
}
```

`ArrayInvertedLists` 直接拷贝构造；`BlockInvertedLists` 还要额外 clone `packer`（码打包器）——这是倒排表里唯一需要二次递归的子对象。其他类型（如 `OnDiskInvertedLists`）不在支持列表里，直接抛异常。这是 `IO_FLAG_MMAP` 加载的索引无法 clone 的直接原因。

### `IndexHNSW` 与 `IndexNSG` 的内层结构

`IndexHNSW` 把图 `hnsw` 按值持有、把向量 `storage` 按指针持有。clone 时外壳的拷贝构造会复制 `hnsw`（图结构本身是值语义，复制即可），然后 `res->storage = Cloner::clone_Index(ihnsw->storage)` 重建存储。注释「make sure we don't get a GPU index here」提示：GPU 索引的 storage 不能走这条 CPU 分派链，所以要用 `Cloner::clone_Index` 显式走可重写的虚方法，给 GPU 克隆器留出口。

`IndexNSG` 更进一步：`nsg.final_graph` 是 `shared_ptr<Graph>`，拷贝构造只会共享这个指针，所以 clone 里显式 `new_graph = std::make_shared<nsg::Graph<int>>(*old_graph)` 复制一份新图，再递归 clone `storage`。

### 加性量化器的别名修复：`aq` 指针

`IndexIVFAdditiveQuantizer` 家族有个特殊问题：它们有一个 `aq` 成员，指向同一个对象里的 `lsq`/`rq`/`prq` 等量化器——这是**对象内部别名**。拷贝构造后，`aq` 仍指向原对象的那个子对象，而不是 clone 里的对应子对象。`reset_AdditiveQuantizerIndex` 用 18 个 `dynamic_cast` 分支修复这个别名：例如 `IndexIVFLocalSearchQuantizerFastScan` 把 `r1->aq = &r1->lsq`，`IndexIVFProductLocalSearchQuantizer` 则先 `clone_ProductQuantizers(r3->plsq.quantizers)` 逐个 clone 子量化器，再把 `aq` 指向 clone 里的 `plsq`。没有这一步，clone 的加性量化索引会引用原对象的码本，改一边影响另一边——深拷贝的语义在这里被别名悄悄破坏，需要专门的修复函数兜住。

| 结构 | 拷贝构造的行为 | clone 后需要修复什么 |
|---|---|---|
| `IndexFlatL2` | 复制 `codes` 向量 | 无需修复，叶子 |
| `IndexIVFPQ` | 复制指针 | `quantizer`、`invlists`、`own_fields`、`own_invlists` |
| `IndexPreTransform` | 复制指针与向量 | `index`、逐个 `chain[i]`、`own_fields` |
| `IndexHNSW` | 复制图值、指针 | `storage`、`own_fields` |
| `IndexNSG` | 共享图指针 | `final_graph` 深复制、`storage` |
| `IndexIVFAdditiveQuantizer` | 复制指针与内部别名 | `aq` 指向 clone 内的量化器 |

### Quantizer 与二值索引的旁支

`clone_Quantizer` 是另一条平行分派链，用 `TRYCLONE` 处理 `ResidualQuantizer`、`LocalSearchQuantizer`、`ProductQuantizer`、`ScalarQuantizer` 四种，尾部 `FAISS_THROW_MSG("Did not recognize quantizer to clone")`。`clone_binary_index` 则处理二值索引：认 `IndexBinaryFlat`（直接拷贝构造）、`IndexBinaryIVF`（递归 clone 量化器与倒排表）、`IndexBinaryHNSW`（递归 clone storage），尾部抛「cannot clone this type of index」。它们与 `clone_index` 共用 `clone_InvertedLists`，但分派链各自独立。

## 怎么实现的

### 第一步：入口只做一件事

`clone_index` 构造一个 `Cloner` 就转交给 `clone_Index`。这个薄入口的意义在于所有逻辑都在虚方法里，子类可以重写。`Cloner` 的默认虚析构允许通过基类指针安全删除。

### 第二步：`TRYCLONE` 链按顺序试探

`Cloner::clone_Index` 先跑独立类型的 `TRYCLONE` 链，注意顺序：`IndexPQ` 与 `IndexLSH` 在最前，接着 `IndexFlat1D`、`IndexFlatL2`、`IndexFlatL2Panorama`、`IndexFlatIP`、`IndexFlat`。把更具体的 `IndexFlat1D` 放在 `IndexFlat` 前面，正是「从最具体到最一般」纪律的体现——`IndexFlat1D` 是 `IndexFlat` 的子类，反了就会丢失 1D 特化信息。

### 第三步：族分派与内层递归

独立类型都没命中后，函数用 `if (const IndexIVF* ivf = dynamic_cast<const IndexIVF*>(index))` 进入 IVF 分支：先 `IndexIVF* res = clone_IndexIVF(ivf)` 拿到外壳，再重建 `invlists`（空则置空，否则 `clone_InvertedLists` 并置 `own_invlists = true`）、置 `own_fields = true`、递归 `res->quantizer = clone_Index(ivf->quantizer)`。若结果是加性量化器，还要 `reset_AdditiveQuantizerIndex(res)` 修别名。其他族分支结构相同：拿到外壳 → 重建内层 → 置所有权标志。

### 第四步：预处理链的逐元素 clone

`IndexPreTransform` 分支手工复制六个基类字段（`d`、`ntotal`、`is_trained`、`metric_type`、`metric_arg`，以及通过构造设置的其他字段），然后 `res->index = clone_Index(ipt->index)`，再用 `for (size_t i = 0; i < ipt->chain.size(); i++) res->chain.push_back(clone_VectorTransform(ipt->chain[i]))` 逐个复制预处理变换。这里没有用拷贝构造，因为 `chain` 里存的是 `VectorTransform*` 指针，逐个 clone 才能深复制。

### 第五步：失败模式是抛异常，不是返回空

每个分派链的尾部都是异常：`clone_Index` 抛「clone not supported for this Index type %s」，`clone_IndexIVF` 抛「clone not supported for this type of IndexIVF」，`clone_VectorTransform` 抛「clone not supported for this type of VectorTransform」，`clone_InvertedLists` 抛「clone not supported for this type of inverted lists」。消息里带 `typeid(...).name()`，调用方能知道具体是哪个未登记类型。函数末尾的 `return nullptr` 是不可达的兜底——异常已经抛出。

### 第六步：GPU 克隆的扩展点

GPU 侧有 `GpuCloner`（`faiss/gpu/GpuCloner.h`），继承 `Cloner` 并重写分派方法，把索引拷到显存。这正是 `IndexHNSW` 分支调用 `Cloner::clone_Index` 而非自由函数的原因：重写后，`storage` 的 clone 会被路由到 GPU 实现，避免把 CPU 索引混进 GPU 容器。默认 `Cloner` 用在 CPU 上，扩展器用在跨设备场景。

<figure class="wiki-viz" data-viz="faiss-clone-recursive-steps" data-kind="step-machine" data-title="递归克隆 IndexIVFPQ 的六个推进步骤：外壳、倒排表、量化器、所有权、别名修复"></figure>

## 一次操作里数据怎么变

拿一个 `IndexIVFPQ`（内含 `IndexFlatL2` 粗量化器、`ArrayInvertedLists` 倒排表）看 clone 前后四个量的变化：`quantizer` 指针、`invlists` 指针、`own_fields`、对原索引 add 后的召回。

| 时刻 | 动作 | `quantizer` 指针 | `invlists` 指针 | `own_fields` | 改原索引影响 clone？ |
|---|---|---|---|---|---|
| 0 | clone 前 | A | IA | 原值 | — |
| 1 | `new IndexIVFPQ(*orig)`（浅拷贝） | A（同一个） | IA（同一个） | 复制原值 | 是 |
| 2 | `clone_index(orig)` 外壳 | 尚未重建 | 尚未重建 | 尚未置位 | — |
| 3 | 递归 clone 内层 | B（新） | IB（新） | 置 `true` | 否 |
| 4 | 向 `orig` add 新向量 | B 不变 | IB 不变 | — | 否 |

### 第 1 步为什么是坑

浅拷贝把两个指针原样复制，`snapshot->quantizer == orig->quantizer`、`snapshot->invlists == orig->invlists`。此时往 `orig` add 新向量，倒排表 IA 被改写，`snapshot` 搜索时读的是同一份 IA——它的结果悄悄跟着变了。更隐蔽的是析构：`orig` 与 `snapshot` 都认为自己拥有这些指针（若原索引 `own_fields = true`），第一次析构释放 IA，第二次对已释放地址再 delete，触发 double free。

### 两次 clone 的嵌套关系

若对 clone 出来的索引再次 `clone_index`，会再走一遍完整分派链：外壳用 `new classname(*clo##classname)` 从第二份对象拷出第三份，内层 `quantizer` 与 `invlists` 又各自递归 clone 一遍，得到三份互不相干的结构。递归的终止条件是叶子索引——`IndexFlatL2` 这样的类型不持有指向别处的指针，`TRYCLONE` 命中后调一次拷贝构造就返回，不再向下递归。所以 clone 的时间与内存成本正比于「组合树里指针节点的个数」，而非向量总量；向量数据则被完整复制一份（`IndexFlat` 的 `codes`、`ArrayInvertedLists` 的 `ids`/`codes`）。对百 GB 级索引，clone 的成本主要在向量数据的拷贝上。

### 第 3 步的四处写入缺一不可

`clone_Index` 的 IVF 分支对 clone 结果做了四次关键写入：`res->invlists = clone_InvertedLists(...)`（新的倒排表）、`res->own_invlists = true`（负责释放它）、`res->own_fields = true`（负责释放量化器）、`res->quantizer = clone_Index(ivf->quantizer)`（新的量化器）。少写任何一处都不安全：少了前一个指针重建就是浅拷贝；少了后一个标志位就泄漏或 double free。

### 一次失败的 clone

假设 `invlists` 是 `OnDiskInvertedLists`（mmap 加载的索引），`clone_InvertedLists` 里两个 `dynamic_cast` 都不命中，直接 `FAISS_THROW_FMT` 抛异常。此时外壳 `res` 已经分配但没人接住——`clone_Index` 的路径上没有 `unique_ptr` 包住 `res`，异常抛出时外壳泄漏。这是实现的一个真实边界：中途失败的资源释放没有 RAII 保护。所以 clone 只有在类型受支持时才安全，异常路径会留下泄漏。

### 加性量化器的第二次修复

对 `IndexIVFProductLocalSearchQuantizer`，第 3 步之后 `res->aq` 仍指向原对象的 `plsq`。`reset_AdditiveQuantizerIndex(res)` 用 `dynamic_cast`（`TRYCAST` 宏）识别具体类型，然后 `clone_ProductQuantizers(r3->plsq.quantizers)` 把每个子量化器也 clone 一份，最后 `r3->aq = &r3->plsq`。这一步之后 clone 内部的别名才真正自洽——否则搜索用的码本还是原对象的。

<figure class="wiki-viz" data-viz="faiss-clone-state-diff" data-kind="state-diff" data-title="浅拷贝与深拷贝在指针共享、写入连带影响、所有权标志与析构行为上的四项差异"></figure>

## 关键取舍

### 取舍一：`dynamic_cast` 链 vs 虚函数虚拷贝

理想设计是给 `Index` 加一个虚 `clone()` 方法，每个子类自己实现，调用方无需知道类型。faiss 没这么做，而是用外部 `dynamic_cast` 链。代价是每加一个新索引类型都要记得在 `clone_index.cpp` 里登记，忘了就抛异常；收益是**核心索引类不需要知道自己能被 clone**，保持了 `Index` 接口的精简，且 GPU 克隆器等扩展可以完全在类外实现。

### 取舍二：从最具体到最一般的顺序纪律

`TRYCLONE` 链必须把派生类放在基类前。这是 `dynamic_cast` 语义的必然要求，但把正确性寄托在编写顺序上——插错位置不会编译报错，只会静默丢失类型信息（把 `IndexFlatL2` 拷成 `IndexFlat`，d 与 metric 都在但类型退化）。**用人工纪律换掉了编译器可检查的正确性**，这也是自审时要特别核对的地方。

### 取舍三：不支持就抛异常，而非尽力而为

`clone_index` 对每个未登记类型都抛异常，没有一个「退化成拷贝构造」的兜底。这保证了 clone 的结果要么完全独立、要么根本不返回，不会出现「看起来成功实则共享」的半吊子状态。代价是兼容性差：新增索引类型若忘记登记，用户只能在运行时收到异常消息。

### 取舍四：异常路径没有 RAII

`clone_Index` 的族分支先 `new` 出 `res` 外壳，再递归 clone 内层，中途抛异常时外壳没人释放。用 `unique_ptr` 托管 `res` 可以消除泄漏。faiss 选择不这么做，大概是历史演进的结果——这份代码覆盖几十个索引族，改动面大。**用实现复杂度换来了与既有拷贝构造的兼容**，代价是失败路径的资源泄漏。

## 边界与常见误解

**误解一：以为 `clone_index` 调用的是各索引的拷贝构造就完事。** 外壳确实用拷贝构造，但所有指针型内层件（`quantizer`、`invlists`、`storage`、`chain`、`aq`）都要额外递归处理。只做外壳就是浅拷贝。

**误解二：以为 `clone` 出来的索引一定共享原索引的码本以省内存。** 恰恰相反，`clone_index` 的全部意义就是让两份索引内存独立。想省内存应该用 `IndexRefine` 之类的组合或只读共享，而不是 clone。

**误解三：以为所有索引类型都能 clone。** 分派链只覆盖登记过的类型。`OnDiskInvertedLists` 就不在 `clone_InvertedLists` 的支持列表里，`GPU` 索引也不能走 CPU 的 `Cloner`（除非用 `GpuCloner`）。未知类型抛异常，不返回空指针。

**误解四：以为拷完指针就够了，`own_fields` 无所谓。** `own_fields`/`own_invlists` 决定析构时谁释放子对象。clone 分配的新内层件必须把标志置 `true`，否则泄漏；若误共享却置 `true`，则 double free。

**误解五：以为加性量化器的 `aq` 指针在拷贝构造后自动正确。** `aq` 是指向对象内部量化器的别名，拷贝构造只复制指针值。必须靠 `reset_AdditiveQuantizerIndex` 用 `dynamic_cast` 逐个修复，否则 clone 仍引用原对象码本。

**误解六：以为 `clone_index` 中途失败会清理已分配资源。** 族分支用裸指针 `new` 外壳，递归中途抛异常时外壳泄漏。失败路径不保证资源回收。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/clone_index.h` | `clone_index` / `Cloner` | 自由函数入口与可扩展的三方法分派器 |
| `faiss/clone_index.cpp` | `TRYCLONE` | 从最具体到最一般的动态类型试探宏 |
| `faiss/clone_index.cpp` | `clone_Index` | 主分派链：独立类型 + 族分派 + 内层递归 |
| `faiss/clone_index.cpp` | `clone_InvertedLists` | 倒排表深拷贝，只认 Array/Block 两种 |
| `faiss/clone_index.cpp` | `reset_AdditiveQuantizerIndex` | 修复加性量化器 clone 后的 `aq` 内部别名 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`clone_index.cpp` 与 `clone_index.h` 的源码出处。
- [faiss C++ API: Index](https://faiss.ai/cpp_api/struct/structfaiss_1_1Index.html)：`Index` 抽象与各索引族的成员说明。
- [cppreference: dynamic_cast](https://en.cppreference.com/w/cpp/language/dynamic_cast)：`TRYCLONE` 依赖的运行时类型识别语义。

## 与主核 / AI 的关系

主核在做索引快照、多线程分发、跨进程共享时都需要一份「数值相同、内存无关」的副本，faiss 的 `clone_index` 给出几个可对照的工程点：

1. **组合对象的深拷贝必须显式列出所有指针字段。** 靠默认拷贝构造一定会漏。给 agent 生成克隆逻辑时，要把「哪些字段是指针/所有权」做成清单逐项处理，而不是指望编译器。

2. **内部别名是最容易被忽略的坑。** 加性量化器的 `aq` 指向对象内部另一个成员，拷贝后必须修复指向。这类「对象内自引用」在自动生成代码时尤其容易漏，需要专门的校验。

3. **所有权标志与指针要一起复制。** 只复制指针不复制 `own_fields`/`own_invlists` 会导致泄漏或 double free。把「谁拥有谁」当成一等公民，和指针一起维护。

4. **不支持就明确拒绝，好过静默退化。** 每条分派链尾部抛异常，保证返回的对象一定是完全合法的。让 agent 写兼容层时，宁可抛「不支持类型 X」，也不要返回一个半正确的对象。

5. **失败路径的资源回收需要 RAII。** 裸 `new` + 中途抛异常会泄漏。关键分配路径用智能指针托管，能把异常安全变成默认属性而非手动纪律。
