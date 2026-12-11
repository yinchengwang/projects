---
project: hnswlib
feature: space-interface
title: SpaceInterface 的三函数契约：把距离从图算法里拔出来
page_type: feature
schema_version: 2
refs:
  - path: hnswlib/hnswlib.h
    symbols: [SpaceInterface, DISTFUNC, AlgorithmInterface]
  - path: hnswlib/space_l2.h
    symbols: [L2Space, L2Sqr, L2SqrSIMD16ExtResiduals, L2SpaceI]
  - path: hnswlib/space_ip.h
    symbols: [InnerProductSpace, InnerProductDistance]
  - path: hnswlib/hnswalg.h
    symbols: [HierarchicalNSW, searchKnnNoExceptions, loadIndexNoExceptions, getDataByInternalId, getDataByLabel]
  - path: python_bindings/bindings.cpp
    symbols: [Index, normalize_vector, init_new_index]
---

# SpaceInterface 的三函数契约：把距离从图算法里拔出来

## 先讲个场景

你在给一个商品图片库做相似检索。一开始用欧氏距离，效果还行；后来业务方提了个新需求：图片有类目，跨类目的相似度要打折，同一个作者拍的则要加权。也就是说，距离不再是两条向量之间一个固定的公式，它得先把类目标签和作者信息一起读进去，再算出一个业务认可的分数。

这时候你面临一个选择。要么去改向量检索库的源码，把每一次算距离的地方都换成你的新公式——图怎么连、搜索怎么走、邻居怎么剪枝，这些代码里到处都是距离计算，改一遍等于把整个算法重新实现一次；要么找一条缝，把"怎么算距离"这件事整个交给外面，算法本身只负责"去哪些点上算"。

大多数向量检索库把距离写死在算法内部，你只能从它提供的几个选项里挑。hnswlib 走了另一条路：它把距离抽象成三个函数的组合，你写一个自己的空间对象交给索引，之后建图、插入、搜索、剪枝一路走下来，算法代码一行都不用动。这就是这一页要讲的东西——**它用三个函数把"图的结构"和"距离的定义"切开，切得干净到算法层根本不知道你用的是欧氏距离还是别的什么**。

这条缝看着小，但它决定了你能不能把业务规则塞进检索引擎，也决定了你换距离的时候要不要重新造一辆车。如果你不得不动算法源码，还得担心改动会不会破坏建图时的连边质量、搜索时的提前停止条件，以及持久化格式对不对得上——一次距离替换就变成一次完整回归。

更现实一点的场景是：你先在测试环境用欧氏距离跑通，上线前发现业务方给的标注数据其实更适合余弦相似度。如果距离写死在算法里，这一改会牵出十几处调用点；如果算法只认一个函数指针，你换一个空间对象就够了。**这就是这一页真正要证明的事：一个看起来只是"换个公式"的需求，到底有没有一条干净的缝可以钻。**

## 一句话职责

`SpaceInterface` 规定一个距离空间必须交出三样东西——一条数据的字节数、一个距离函数指针、一个参数指针——让图算法只通过这三个出口算距离，自己不认识任何一个具体空间实现。

## 机制是什么

### 它解决什么

三个具体问题：

1. **算法与距离的编译期解耦**。`HierarchicalNSW` 是模板类，模板参数是距离返回值的类型，而不是空间类型。它只认一个抽象接口，不认 `L2Space` 也不认 `InnerProductSpace`。换距离不需要改图算法的任何一行。
2. **把 SIMD 选择的复杂度关在空间内部**。L2 距离在 128 维走宽向量指令、在 7 维走标量补算，这些分支全部发生在空间构造函数里，最后只交出一个统一签名的函数指针。算法层看到的永远是一个三参数函数，看不到任何一条条件编译。
3. **让非度量的相似度也能塞进同一套图**。内积距离不满足三角不等式，但它照样能装进这个接口——只要距离函数返回一个"越小越近"的标量，算法就照常工作。

### 它不解决什么

四条明确的边界，每一条都对应真实的使用事故：

- **不负责向量的生命周期**。空间只回答"一条数据多大""参数在哪"，它不持有数据缓冲区。真正的数据存在索引自己 `malloc` 出来的 `data_level0_memory_` 里，按内部编号按下标定位。空间对象被销毁之后，已经抄进索引的函数指针和参数指针仍然在用——所以参数必须活到索引死为止。
- **不负责校验参数指针的语义**。接口只给你一个 `void *`，算法层从不去问它指向什么。L2 空间返回的是成员 `dim_` 的地址，`getDataByLabel` 里直接按 `size_t` 解引用；自定义空间如果塞了个类型不对或者已经出栈的地址，这里就是未定义行为，不会有任何报错。
- **不负责归一化**。cosine 看起来像第三种空间，其实它没有独立的空间类。Python 绑定层把 `cosine` 映射成内积空间加上一个归一化开关，向量在进入图之前先被除以范数。接口本身不知道这件事。
- **不负责距离函数的选择策略**。怎么按维度和 CPU 能力挑函数，是各个空间构造函数的私事。接口只规定函数长什么样，不规定它怎么来。

### 上下游是谁

- **上游**：`hnswlib.h` 定义接口和三样东西的返回类型，`space_l2.h` 与 `space_ip.h` 各自给出一份实现；Python 侧的绑定层根据用户传进来的 `space_name` 决定实例化哪一个。
- **下游**：`hnswalg.h` 的 `HierarchicalNSW` 在构造时把三样东西抄进自己的字段，之后在插入的贪心下降、邻居剪枝、搜索的逐层遍历里反复调用那个函数指针。
- **邻居**：`BruteforceSearch` 也吃同一个接口，所以暴力召回对照可以和目标索引共用一份空间对象。`hnswlib.h` 末尾依次把五个实现头包含进来，空间头又反向包含 `hnswlib.h`，靠 `#pragma once` 把环打破。

<figure class="wiki-viz" data-viz="space-interface-decoupling" data-kind="arch-layers" data-title="算法层与距离层的分界：只靠三个函数指针通信"></figure>

## 数据结构长什么样

接口的定义在 `hnswlib.h`。三个纯虚函数加一个虚析构，字段和返回类型一字不改地列在这里：

```cpp
template <typename MTYPE>
using DISTFUNC = MTYPE(*)(const void *, const void *, const void *);

template<typename MTYPE>
class SpaceInterface {
 public:
    virtual size_t get_data_size() = 0;
    virtual DISTFUNC<MTYPE> get_dist_func() = 0;
    virtual void *get_dist_func_param() = 0;
    virtual ~SpaceInterface() {}
};
```

<figure class="wiki-viz" data-viz="space-interface-methods" data-kind="struct-layout" data-title="SpaceInterface 的三个纯虚出口与 DISTFUNC 签名"></figure>

### 三个出口各自交出什么

`get_data_size()` 返回一条数据的字节数，类型是 `size_t`。L2 和 IP 空间都返回 `dim * sizeof(float)`，也就是维度乘以四；`L2SpaceI` 处理的是无符号字节向量，返回 `dim * sizeof(unsigned char)`，也就是维度本身。这个值不是给距离函数用的，是给索引算内存布局用的：一条元素的总长度等于链表区长度加上数据区长度再加上标签长度，其中数据区长度就是这个返回值。

`get_dist_func()` 返回一个函数指针，类型是 `DISTFUNC<MTYPE>`，展开后是 `MTYPE(*)(const void *, const void *, const void *)`。三个参数全是 `const void *`：第一个是查询向量或当前向量，第二个是候选向量，第三个是参数指针。返回值 `MTYPE` 就是空间模板参数——浮点空间返回 `float`，字节空间返回 `int`。**用 `void *` 而不是 `float *` 是刻意的**：索引只把数据当成一段字节，完全不解释里面的元素类型。

`get_dist_func_param()` 返回 `void *`。L2 与 IP 空间都返回 `&dim_`，也就是对象内部那个 `size_t` 成员的地址。索引把这个地址原样存进 `dist_func_param_`，之后每次算距离都把它塞给函数指针的第三个参数，距离函数里再按 `size_t` 读回来。这是一条约定大于类型的通道：接口不检查类型，双方必须自己对齐。

### 虚析构为什么不是第四个纯虚函数

`~SpaceInterface() {}` 有实现体，不是纯虚函数。它的存在只为一件事：允许通过基类指针安全删除派生空间对象。Python 绑定层的 `Index` 析构函数里正是 `delete l2space`，而字段类型是 `SpaceInterface<float> *`——没有这个虚析构，派生类里多出来的 `dim_` 和 `data_size_` 就不会被析构，虽然这两个字段都是平凡类型，但这条口子一旦开了，将来任何带资源的自定义空间都会泄漏。

### 算法侧接住的三样东西

`HierarchicalNSW` 用三个字段接住这三个返回值，`data_size_` 初值为零、`dist_func_param_` 初值为空指针，函数指针没有默认初值：

```cpp
size_t data_size_{0};
DISTFUNC<dist_t> fstdistfunc_;
void *dist_func_param_{nullptr};
```

内部编号到数据的换算只做一次乘法加一次偏移：`data_level0_memory_ + internal_id * size_data_per_element_ + offsetData_`。这里 `offsetData_` 等于链表区长度，标签则放在数据区之后。索引从头到尾不知道向量是浮点还是字节，它只知道"这一段有 `data_size_` 个字节，交给函数指针去解释"。

## 怎么实现的

### 构造时只抄一次

`HierarchicalNSW` 的三参数构造函数里，在设置 M、ef、随机种子之前就做了三行赋值：从传入的空间对象依次取 `get_data_size()`、`get_dist_func()`、`get_dist_func_param()`，存进自己的三个字段。这三行是整个契约的落地点。之后 `size_data_per_element_`、`label_offset_` 这些布局参数才算得出来——**空间必须先接进来，内存布局才能定尺寸**。

<figure class="wiki-viz" data-viz="space-interface-call" data-kind="sequence-diagram" data-title="构造与加载时，三个出口被抄进算法对象的两次时机"></figure>

注意这个构造函数有个容易看漏的兄弟：`HierarchicalNSW(SpaceInterface<dist_t> *s)` 只有一个参数，函数体是空的。它根本不抄那三样东西。真正带 `max_elements`、`M`、`ef_construction` 的那个重载才是可用的入口。

### 加载索引时会再抄一次

`loadIndexNoExceptions` 从输入流读完文件头之后，又调用了同样的三个方法重新填一遍字段。这不是重复劳动：磁盘上的索引不保存函数指针——函数地址跨进程、跨版本都不可靠——只保存维度、元素段长度和标签偏移这些标量。加载时你必须重新提供一个空间对象，索引再把新的函数指针和参数指针接上。**换句话说，空间是运行时注入的依赖，不是被序列化的状态**。

### 搜索热路径上的间接调用

`searchKnnNoExceptions` 第一件事就是算入口点到查询向量的距离：`fstdistfunc_(query_data, getDataByInternalId(enterpoint_node_), dist_func_param_)`。上层逐层贪心下降时，每个候选点都调用一次同样的三参数函数；到了第零层，`searchBaseLayerST` 里对候选堆中的每个点再调一次。插入路径里的 `searchBaseLayer`、`getNeighborsByHeuristic2`、更新路径里的重连，全都是同一个调用形状。

**整个算法层只有一种算距离的方式，就是通过这个函数指针**。没有第二个实现、没有内联展开的公式、没有针对某种度量的特殊分支。这也是为什么换距离真的能做到算法一行不改。

### 距离函数是怎么选出来的

以 L2 空间为例。构造函数先把 `fstdistfunc_` 设为标量版本的 `L2Sqr`，然后在编译时开启了向量化宏的前提下，依次判断：维度能被十六整除就用十六路宽向量版本，能被四整除就用四路版本，大于十六就用十六路加尾部补算，大于四就用四路加尾部补算，都不满足就留在标量版本。IP 空间的判据完全同构，只是函数换成内积距离系列。

这里有一个规划时没料到的细节：`L2SqrSIMD16Ext` 本身是个静态函数指针变量，初值指向 SSE 版本，构造函数再按 CPU 探测结果把它改指向 AVX 或 AVX512 版本。也就是说选择发生在两层——**编译期决定有哪些候选、运行期决定用哪一个**，最后交出去的仍然只是一个指针。

<figure class="wiki-viz" data-viz="space-interface-dispatch" data-kind="flow-chart" data-title="距离函数分派路径：L2、IP、cosine 与自定义空间"></figure>

### cosine 为什么没有独立空间类

Python 绑定层里 `space_name == "cosine"` 走的是 `new InnerProductSpace(dim)`，同时把 `normalize` 标志置为真。之后插入和查询的向量都会经过 `normalize_vector`：先累加各分量平方，再乘以 `1.0f / (sqrtf(norm) + 1e-30f)`。除以范数之后，两个单位向量的内积距离等价于夹角余弦距离。**接口层面余弦和内积是同一个空间类，差别全在进图之前那一步预处理上**。

## 一次操作里数据怎么变

拿一次 `knn_query` 走完，看三样东西在什么时候被读到：

| 步 | 动作 | `fstdistfunc_` | `dist_func_param_` | `data_size_` |
|---|---|---|---|---|
| 0 | 空间对象构造完成 | 指向选中的距离函数 | 指向空间的 `dim_` 成员 | `dim * 4` |
| 1 | 索引构造，抄入三个出口 | 同上，换成索引字段持有 | 同上，换成索引字段持有 | 同上，换成索引字段持有 |
| 2 | 从磁盘加载 | 重新从新空间取一次 | 重新从新空间取一次 | 重新从新空间取一次 |
| 3 | 算入口点距离 | 被调用一次 | 作为参数传入 | 未参与 |
| 4 | 逐层贪心，遍历邻居表 | 每个候选调一次 | 每次都传入 | 未参与 |
| 5 | 第零层束搜索 | 每个候选调一次 | 每次都传入 | 未参与 |
| 6 | `getDataByLabel` 取回向量 | 未参与 | 按 `size_t` 解引用取维度 | 未参与 |

**关键观察：`data_size_` 在建图时定一次就不再动，函数指针和参数指针在构造和加载时各抄一次，之后只读**。整条搜索路径上改动的只有候选堆、访问标记和结果队列，距离层完全是只读的。这个只读性质很重要：多个线程同时搜索时可以共用同一个索引对象，函数指针和参数指针只读，不会互相踩写，真正需要按线程隔离的只是访问标记池。

### 一次 addPoint 又怎么走

插入路径和搜索路径共用同一批出口。新点先按随机层数从最高层贪心下降，每层对每个邻居调用 `fstdistfunc_`；到了第零层用候选堆挑够邻居，再走启发式剪枝——剪枝时比较的是两个邻居之间的距离，用的还是同一个函数指针。换句话说，一次插入里"点到查询的距离"和"点跟点的距离"走的是同一条分派路径，没有为建图单独准备一套度量。

### 为什么顺序不能反过来

必须先从空间取到 `data_size_`，才能算 `size_data_per_element_`，才能 `malloc` 主数据数组。反过来先分配内存再问空间要尺寸，分配出来的段长就是错的，之后每一次 `memcpy` 都会写错位置。**"先问清楚一条多大，再按这个尺寸铺开内存"是这条链上不可颠倒的一步**。

同理，参数指针必须在索引还活着的时候一直有效。`get_dist_func_param()` 返回的是空间对象成员的地址；如果把维度存在一个栈上临时变量里并返回它的地址，函数一返回地址就失效，后续搜索读到的可能是任何值——而且不会报错，只会得到莫名其妙的结果。

## 关键取舍

### 取舍一：为什么用三个函数而不是一个完整的空间对象

代价是接口表达能力受限：算法只能问"多长、怎么算、参数在哪"，没法问"帮我预处理一下查询向量""帮我按批次优化一下"。任何需要额外状态的机制都得自己找地方塞——cosine 的归一化就只好落到绑定层。

换成传整个空间对象会怎样：算法层和具体空间类型之间产生编译期依赖，`HierarchicalNSW` 不再是只认返回值类型的模板，换一个距离就要重新实例化一整份图代码。三个函数换来的解耦比那点表达能力值钱得多。

### 取舍二：为什么参数是 `void *` 而不是模板参数

代价是彻底放弃类型安全。参数指针指向什么、怎么解释，全靠距离函数和空间实现私下约定；`getDataByLabel` 里那句按 `size_t` 的解引用就是一处硬编码约定。写错类型不会有编译错误，只会在运行时读到垃圾。

换成带类型的参数会怎样：接口得再加一个模板参数，或者把参数塞进一个变体类型里。前者会让算法模板参数爆炸，后者要付出运行时的类型分派开销。**这里选的是"把检查成本推给写空间的人，换来算法侧的零开销"**。

### 取舍三：为什么函数指针在构造时抄一次，而不是每次调用都问空间

代价是空间对象必须在索引的整个生命周期内存活，而且构造之后修改空间的参数不会再影响索引——你必须重建索引或者重新加载。Python 绑定层的析构顺序是先删空间再删算法对象，其实依赖的是"函数指针已经抄走、调用时不再访问空间对象"这个事实。

换成每次调用都通过空间对象取函数会怎样：算法层要一直持有空间指针，多一次间接寻址，而且空间对象 premature 析构会变成悬空指针崩溃。**抄一次让算法彻底和空间对象解绑，代价是"空间必须活得够久"这条纪律只能靠约定维护**。

### 取舍四：为什么距离返回值用模板参数而不是固定 `float`

代价是模板实例化变多，代码体积上涨；字节向量空间返回 `int`，和浮点空间是两份不同的 `HierarchicalNSW` 实例。

换成固定 `float` 会怎样：整数量化向量的距离都要先转成浮点，丢失整数累加的精确性和速度。**用模板参数让 `L2SpaceI` 这类整数距离空间也能直接接进来，代价是编译产物变大**。

## 边界与常见误解

**误解一：以为 `SpaceInterface` 有四个纯虚函数。** 实际只有三个：`get_data_size`、`get_dist_func`、`get_dist_func_param` 是纯虚的，第四个 `~SpaceInterface` 带空实现不是纯虚。这一条看着学究，但如果你照着"四个纯虚"去写一个自定义空间，就会以为必须重写析构函数，或者更糟——以为不重写就编译不过。

**误解二：以为销毁空间对象会让已建好的索引失效。** 不会。构造时三个出口的值已经被抄进索引自己的字段，之后算法调用的是那三个副本，不再访问空间对象。真正会出事的是参数指针指向的内存被释放：空间对象自己析构掉并不可怕，可怕的是它曾经把栈上临时变量的地址交出去过。

**误解三：以为 cosine 是第三种空间，有独立的 `CosineSpace` 类。** 没有。`space_name == "cosine"` 实例化的是 `InnerProductSpace`，再配一个归一化开关。你在源码里搜不到 `CosineSpace`，因为余弦这件事发生在进图之前的向量预处理里，不在距离接口里。

**误解四：以为加载索引会把距离函数一起读回来。** 不会。文件头里没有函数指针，只有标量。`loadIndexNoExceptions` 要求你重新传一个空间对象进去，再从它身上取三样东西。如果你加载时传了一个维度和建索引时不同的空间，函数照样跑，结果全错，而且没有校验。

**误解五：以为 `get_dist_func_param()` 返回的是可选参数，可以传空指针。** 不可以。L2 和 IP 的距离函数第一件事就是 `*((size_t *) qty_ptr)`，空指针会直接崩溃。接口没有任何"参数可为空"的暗示，三个出口都必须给出有效值。

**误解六：以为换距离只要换一个函数指针就行。** 还要保证新函数遵守"越小越近"的语义，并且返回值的量级和算法内部的比较逻辑相容。内积距离之所以写成 `1.0f - InnerProduct(...)`，就是为了让相似度转成距离；直接把内积原值交出去，图会朝着内积最小的方向连边，检索结果完全反了。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `hnswlib/hnswlib.h` | `DISTFUNC` | 三参数函数指针类型，距离函数的统一签名 |
| `hnswlib/hnswlib.h` | `SpaceInterface` | 三个纯虚出口与虚析构的接口定义 |
| `hnswlib/space_l2.h` | `L2Space` | L2 空间：按维度与 CPU 能力选距离函数，返回 `&dim_` |
| `hnswlib/space_l2.h` | `L2Sqr` | 标量 L2 距离，尾部补算路径 |
| `hnswlib/space_l2.h` | `L2SqrSIMD16ExtResiduals` | 十六路向量部分加标量尾部的组合函数 |
| `hnswlib/space_ip.h` | `InnerProductSpace` | 内积空间，与 L2 共享同一套维度判据 |
| `hnswlib/space_ip.h` | `InnerProductDistance` | 把内积转成距离：`1.0f - InnerProduct(...)` |
| `hnswlib/hnswalg.h` | `HierarchicalNSW` | 构造时抄入三个出口，字段 `fstdistfunc_` 等 |
| `hnswlib/hnswalg.h` | `searchKnnNoExceptions` | 搜索热路径上的间接调用点 |
| `hnswlib/hnswalg.h` | `loadIndexNoExceptions` | 加载时重新绑定三个出口 |
| `hnswlib/hnswalg.h` | `getDataByInternalId` | 内部编号到数据字节的换算 |
| `hnswlib/hnswalg.h` | `getDataByLabel` | 解引用 `dist_func_param_` 取维度 |
| `python_bindings/bindings.cpp` | `Index` | 按 `space_name` 实例化空间并设置归一化标志 |
| `python_bindings/bindings.cpp` | `normalize_vector` | cosine 的范数归一化实现 |

## 参考

- [hnswlib 官方仓库](https://github.com/nmslib/hnswlib)
- [HNSW 论文：Efficient and robust approximate nearest neighbor search using Hierarchical Navigable Small World graphs](https://arxiv.org/abs/1603.09320)
- [hnswlib README：空间与距离说明](https://github.com/nmslib/hnswlib/blob/master/README.md)

## 与主核 / AI 的关系

主核的向量索引目前用固定的欧氏距离，没有这层抽象。对照这一页，给 agent 五条工程启示：

1. **把"算什么"和"去哪算"分开时，先定最小契约。** 三个函数够了就别给第四个。接口越窄，换实现的成本越低——这对 agent 自动生成替代实现尤其重要，契约越短越不容易写错。
2. **函数指针是跨模块注入的最轻形式，但它不检查类型。** agent 生成这类代码时必须同时生成"参数指针必须活到对象死亡"的注释，否则下一个维护者会把局部变量的地址交出去。
3. **运行时注入的依赖不会进序列化文件。** 加载时必须重新注入，这一点要在 API 签名里显式表达，不能让它变成调用者的隐性知识。
4. **看起来是三种距离，其实可能是两种机制加一个开关。** cosine 没有独立类这件事说明：盘点机制要按代码里的真实落点，不要按用户嘴里的名词。
5. **选完函数之后只留一个调用点，是让替换变得安全的前提。** 如果算法里有七八处直接算距离的地方，再好的接口也挡不住有人漏改一处——agent 做重构时应该先数调用点，再谈抽象。
