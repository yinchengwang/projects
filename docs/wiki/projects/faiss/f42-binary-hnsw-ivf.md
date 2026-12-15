---
project: faiss
feature: binary-hnsw-ivf
title: 二值图索引与二值倒排：只换距离插槽，骨架照搬浮点版
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexBinary.h
    symbols: [IndexBinary, code_size, d, metric_type, is_trained, ntotal]
  - path: faiss/IndexBinaryHNSW.h
    symbols: [IndexBinaryHNSW, hnsw, storage, own_fields, storage_idx_t, get_distance_computer]
  - path: faiss/impl/binary_hamming/IndexBinaryHNSW_impl.h
    symbols: [FlatHammingDis, with_HammingComputer, DistanceComputer, HammingComputerDefault_tpl]
  - path: faiss/IndexBinaryIVF.h
    symbols: [IndexBinaryIVF, invlists, quantizer, nlist, nprobe, direct_map, BinaryInvertedListScanner, distance_to_code, scan_codes]
  - path: faiss/IndexBinaryIVF.cpp
    symbols: [add_core, search_preassigned, get_InvertedListScanner, invlists, quantizer]
  - path: faiss/utils/hamming.cpp
    symbols: [hammings, hammings_ragged_fixSL, hammings_fixSL, with_simd_level_with_vpopcnt, hamming_batch_size]
  - path: faiss/utils/hamming_distance/hamming_impl.h
    symbols: [hammings_ragged_fixed, hammings_ragged_dispatch, hammings_ragged_var, popcount64]
---

# 二值图索引与二值倒排：只换距离插槽，骨架照搬浮点版

## 先讲个场景

你有 100 万条 simhash 签名，每条 512 位，也就是 64 字节。你想找查询签名的最近邻，"近"的意思是两条位串有多少位不同——数得越少越近。全表扫当然能算，但你既要近似最近邻又要低延迟，于是自然想到两个在浮点向量上屡试不爽的结构：HNSW 分层图和 IVF 倒排表。

问题来了：这两套现成结构能不能直接拿来装位串？答案是"结构能用，距离不能用"。浮点版的图搜索问的是"查询点离这个邻居的欧氏距离是多少"，倒排桶里算的是查询与量化码的距离，这些都是浮点运算；位串要的是异或加数 1 的个数。faiss 的解法不是重写图与倒排，而是把"怎么算两条向量的距离"做成一个可替换的插槽，然后给位串换上一个位运算版本的插槽。于是 IndexBinaryHNSW 内部照样持有一个 HNSW 图对象，分层、邻居剪枝、束搜索一行不改；IndexBinaryIVF 照样持有一张倒排表，按中心分桶、只扫探查列表那一套照旧。变的只是距离。

这一页就讲这个插槽换在哪里、图与倒排里的字节码怎么摆、以及当位宽不是 8 的倍数时尾字节怎么比较才不会读错。读之前最好先看过 f41——那里讲了二值族的公共底座：d 必须是 8 的倍数、code_size 等于 d 除以 8、二值族与浮点族是两棵平行继承树。本页站在那个底座上，专讲两个"带结构"的成员，理解它们如何复用浮点骨架、又在哪里划清与浮点路径的界限。

## 一句话职责

IndexBinaryHNSW 在分层图上用汉明距导航，IndexBinaryIVF 在倒排桶内用汉明距精排；两者复用浮点版同构的图与倒排骨架，只把距离函数插槽换成 HammingComputer 与 BinaryInvertedListScanner 的位运算比较。

## 机制是什么

### 距离是一个可替换的接口插槽，不是写死的表达式

浮点 HNSW 的图搜索反复问"查询点离这个邻居多远"，这个"多远"由 DistanceComputer 接口提供。IndexBinaryHNSW 没有另写一份图遍历，而是让 get_distance_computer() 返回一个实现了 DistanceComputer 的 FlatHammingDis 对象。图内核 hnsw.search(*dis, ...) 从头到尾只调 set_query 与 operator()，根本不知道底层在算欧氏距还是汉明距。这就是"换距离插槽"的物理位置：一个工厂方法返回的接口对象，而不是散落到图算法里的条件分支。

FlatHammingDis 内部持有一个 HammingComputer 与一条指向存储位串的指针。构造时按 code_size 用 with_HammingComputer 分派：4、8、16、20、32、64 字节各有专用比较器类型，其余长度落到 HammingComputerDefault。set_query 把查询位串塞进比较器，operator()(i) 返回 hamming 值。一次比较就是"异或再数 1 的个数"，没有一次浮点乘加。

### 图骨架与浮点 HNSW 同构

IndexBinaryHNSW 的核心成员只有三个：按值持有的 hnsw 图结构、一个 IndexBinary* 类型的顺序存储 storage、以及标明是否拥有存储的 own_fields 标志。图的分层概率、随机层数、邻居剪枝、束搜索全部复用 impl/HNSW.h 的同一套实现。差异集中到两处：一是距离来自上面的插槽；二是搜索时把输出缓冲当 float 用、最后再转回 int32_t——因为 HeapBlockResultHandler 这套结果处理类是按 float 距离写的，二值侧借用它，把整数距离塞进 float 缓冲再写回整数数组。这个细节说明复用深入到了什么程度：连 Top-K 结果堆都是共用的，二值侧只是借道。

### 倒排骨架：桶里装的是字节码

IndexBinaryIVF 持有 InvertedLists* invlists、IndexBinary* quantizer、nlist、nprobe 和 DirectMap direct_map，字段布局与浮点 IndexIVF 几乎逐项对应。add_core 先用 quantizer->assign 算出每条向量属于哪个桶，再调用 invlists->add_entry(list_no, id, xi) 把 code_size 个字节整块塞进桶。这里的 xi 是原始位串——字节码，不是 PQ 量化码。倒排条目同样是"(id, 码)"二元组，桶之间靠偏移切分，与浮点 IVF 的存储形态同构，区别只在码的内容与比较函数。

查询侧同样复用骨架：先 quantizer->search 找到 nprobe 个最近中心，再 invlists->prefetch_lists 预取桶，然后逐桶扫描。桶内比较交给 BinaryInvertedListScanner，它是浮点侧 InvertedListScanner 的二值对应物，接口方法包括 set_query、set_list、distance_to_code 与 scan_codes。骨架一样，插槽不同。

### 尾字节：工具层宽容，索引层严格

faiss 的工具函数支持位宽不是 8 的倍数：fvec2bitvec 用 nj 等于"i+8 不超过 d 就取 8，否则取 d-i"的写法只写有效位，高位留零。而 hammings 顶层按 ncodes 对 8 取余分叉：能整除时走 hammings_fixSL 按 64 位字循环；不能整除时走 hammings_ragged_fixSL，后者用 memcpy 只读 REM 个尾字节，其余高位用零补齐再数 1，避免越过位串末尾读到相邻向量的字节。要记住一个关键区别：IndexBinary 构造函数硬性要求 d 能被 8 整除，所以"尾字节"路径主要出现在工具函数层与直接调用 hammings 的场景；索引层把不对齐挡在入口，两条路径服务的对象不同。

<figure class="wiki-viz" data-viz="faiss-binary-hnsw-hamming-relate" data-kind="graph-relate" data-title="二值图与倒排到汉明距离的调用关系：HNSW 走 DistanceComputer，IVF 走 BinaryInvertedListScanner"></figure>

## 数据结构长什么样

### IndexBinaryHNSW 的字段

```cpp
struct IndexBinaryHNSW : IndexBinary {
    using storage_idx_t = HNSW::storage_idx_t;
    HNSW hnsw;                       // 分层图，按值持有
    bool own_fields = false;         // 是否拥有 storage
    IndexBinary* storage = nullptr;  // 顺序存储位串
    bool init_level0 = true;         // 底层图是否初始化
    bool keep_max_size_level0 = false;
    int level_0_link_samples_per_node = 3;
};
```

三个构造重载分别对应三种用法：默认构造只把 is_trained 设为 true；传 d 的构造自己 new 一个 IndexBinaryFlat 当 storage 并置 own_fields 为 true；传 storage 指针的构造借用一个已有存储、own_fields 为 false，析构时不会删除它。own_fields 这一个布尔决定了"谁释放存储"，与浮点 IndexHNSW 的约定完全一致。

### IndexBinaryIVF 的字段

```cpp
struct IndexBinaryIVF : IndexBinary {
    InvertedLists* invlists = nullptr;  // 倒排桶数组
    size_t nprobe = 1;
    size_t max_codes = 0;
    bool use_heap = true;
    DirectMap direct_map;               // id -> (list_no, offset)
    IndexBinary* quantizer = nullptr;   // 粗量化器，也是二值索引
    size_t nlist = 0;
    ClusteringParameters cp;
};
```

构造时校验 d 与 quantizer 的 d 相等，并把 is_trained 推导为"quantizer 已训练且 quantizer->ntotal 等于 nlist"。这一行与浮点 IndexIVF 的判据一字不差——训练状态依旧只看粗量化器肚子里有没有 nlist 个中心。cp.niter 默认设为 10，训练用到的聚类参数也照搬浮点侧。

### 两个插槽接口的对照

| 插槽 | 归属 | 关键方法 | 服务的结构 |
|---|---|---|---|
| `DistanceComputer` | IndexBinaryHNSW | `set_query`、`operator()(i)`、`symmetric_dis(i,j)` | 分层图逐点导航 |
| `BinaryInvertedListScanner` | IndexBinaryIVF | `set_query`、`set_list`、`distance_to_code`、`scan_codes` | 倒排桶内批量扫描 |

两者都是"当前查询 + 批量比较"的形态，都把查询与候选分开：先 set_query 固定查询，再对一个或一批候选算距。区别在使用场景——图搜索是一条一条邻居地走，所以 DistanceComputer 提供单点 operator()；倒排扫描是一次读一整条桶，所以 scanner 提供 scan_codes 批量接口。二值侧这两个接口的方法名与浮点侧同名，代码因此可以共用大量模板逻辑。

### 字节码在倒排桶里的布局

倒排表的每个桶存一串条目，每条条目由 id 与 code_size 字节的位串组成。以 512 位签名、code_size 等于 64 为例，一个装了 1000 条的桶大约占 1000 乘以"(8 字节 id + 64 字节码)"。DirectMap 再存一份 id 到"(list_no, offset)"的映射，支持按 id 重构。字节码整块连续，不按位展开——一个字节就是 8 个维度，索引层不解释每一位的语义。这与浮点 IVF 里每条存量化码的形态同构，只是码的内容从量化字节换成了原始位串。

### init_level0 与 keep_max_size_level0 两个开关

图索引另有两个不常见但真实存在的字段，都是为了与 GPU 侧协作。init_level0 默认为 true，表示建图时初始化第零层；设为 false 时底层图不建边，这个模式供 GpuIndexBinaryCagra::copyTo 使用——它把已经建好的底层 k 近邻图整份拷进来，不需要索引再建一遍。keep_max_size_level0 默认为 false，设为 true 时第零层每个节点的邻居都填满到上限 2 乘 M，目的是造一张完整底层图，供 GpuIndexBinaryCagra::copyFrom 反向拷出。这两个开关说明二值图索引不仅要能自己建图，还要能当 GPU 建图结果的容器，字段因此比纯 CPU 版本多。

### 三个构造重载各管一种所有权

默认构造只把 is_trained 置 true，图与存储都是空的，适合反序列化时先造对象再填字段。传 d 与 M 的构造自己 new 一个 IndexBinaryFlat 当 storage，own_fields 置 true，析构时负责释放。传 storage 指针的构造借用外部存储，own_fields 为 false，析构不碰它。这套"拥有与否"的三态约定与浮点 IndexHNSW 完全一致，是序列化能先建空对象再逐字段回填的前提——构造函数必须无参可用，字段全部留到读入时填。

<figure class="wiki-viz" data-viz="faiss-binary-ivf-code-segments" data-kind="array-segments" data-title="二值倒排桶内字节码分段布局：id 与 code_size 字节交替，桶间靠偏移切分"></figure>

## 怎么实现的

### 第一步：工厂按码长选比较器

IndexBinaryHNSW::get_distance_computer() 走一个分派：call with_simd_level_with_vpopcnt，再在选出的 SIMD 等级里调 make_binary_hnsw_distance_computer_fixSL，后者用 with_HammingComputer 按 code_size 选择 HammingComputer 类型。4 字节用 HammingComputer4（一个 uint32_t），8 字节用 HammingComputer8（一个 uint64_t），16/20/32/64 字节各有专用类型，其余落到 HammingComputerDefault（记 quotient8 与 remainder8）。选型的意义在于把码长变成编译期常量：常见长度的异或与 popcount 被编译器展开成一串寄存器操作，循环里没有分支。

### 第二步：FlatHammingDis 把查询塞进比较器

FlatHammingDis 持有 code_size、指向 xb 数据的指针 b 与一个 HammingComputer。set_query 把查询位串的指针强转成 uint8_t 后交给 hc.set；operator()(i) 返回 hc.hamming(b + i * code_size)；symmetric_dis(i, j) 则临时造一个 HammingComputerDefault 比较两条存储向量。注意 set_query 收的是 float 指针——这是为了复用 DistanceComputer 的签名，二值侧把它 cast 回字节指针，指针指向的是查询位串那块内存，不做任何浮点解释。

### 第三步：图搜索只认接口，不认距离种类

IndexBinaryHNSW::search 先建 HeapBlockResultHandler，把 int32_t 距离缓冲按 float 用；并行区里每条查询创建一个 VisitedTable 与一个 DistanceComputer；dis->set_query 后调 hnsw.search(*dis, nullptr, res, *vt, params_in)。图内核只通过接口算距，因此图算法对这个距离是汉明距一无所知。搜索结束把 float 缓冲里的值写回 int32_t 距离数组。传 nullptr 作为 index 参数是给 Panorama 变体留的槽位，在普通二值 HNSW 里用不到。

### 第四步：add_core 把位串整块入桶

IndexBinaryIVF::add_core 开头三道守卫：查 is_trained、查 invlists 非空、direct_map.check_can_add。随后 quantizer->assign 批量算出每条向量的桶号；若调用方已给 precomputed_idx 就跳过这一步。接着逐条走：桶号非负就 invlists->add_entry(list_no, id, xi) 写入位串并拿到 offset，再 direct_map.add_single_id 记下映射；桶号为负则只在 direct_map 里记一个空条目。整条路径不解码、不重排位序，位串原样落盘。

### 第五步：为桶内比较造扫描器

get_InvertedListScanner 同样走 SIMD 分派，调 make_binary_ivf_scanner_fixSL(code_size, store_pairs)。扫描器在 search_preassigned 里被复用：对每条查询先 set_query，再对每个探查桶 set_list，然后 scan_codes 扫整桶。扫描器内部用与 FlatHammingDis 同源的 HammingComputer 逐条算距，但包了一层最大堆维护——scan_codes 的注释明确"堆顶是唯一门槛，距离小于堆顶才接纳并替换"。store_pairs 为真时标签位置存的是"(list_no, offset)"打包值而非业务 id，供后续重排使用。

### 第六步：三条桶扫描路径

search_preassigned 按两个布尔分三路：per_invlist_search 为真走 search_knn_hamming_per_invlist_fixSL，逐个桶独立扫描；否则 use_heap 为真走 search_knn_hamming_heap，用最大堆维护全局 Top-K；两者都false走 search_knn_hamming_count_fixSL，用计数法替代堆。三条路共用同一个 scanner 接口，只是候选汇聚方式不同。这条分叉与浮点 IVF 的"堆路径/计数路径"如出一辙，再次印证骨架复用。

### 第七步：对齐与不对齐两条比较路

hammings 顶层按 ncodes 对 8 取余分叉。对齐路 hammings_fixSL 把位串当 uint64_t 数组逐字异或再 popcount。不对齐路 hammings_ragged_fixSL 先按 ncodes 对 8 取余选 REM，再按 ncodes 除以 8 的值选 NW；hammings_ragged_fixed 用 memcpy 读 NW 个整字和 REM 个尾字节，尾字节所在字的高位天然为零，popcount 不会把填充位算进去。短码把 NW 变成编译期常量可换来约两倍速度，长码则交给 hammings_ragged_var 在运行时循环。

<figure class="wiki-viz" data-viz="faiss-binary-tail-byte-fork" data-kind="flow-chart" data-title="位宽不是 8 倍数时的尾字节处理分叉：对齐走 fixSL，不对齐走 ragged，只比有效位"></figure>

## 一次操作里数据怎么变

### 一次图插入

以 512 位签名、IndexBinaryHNSW(M=32) 为例，逐帧看几个数的变化：

| 步 | 动作 | ntotal | storage.xb 长度 | 图状态 |
|---|---|---|---|---|
| 0 | 构造完成 | 0 | 0 字节 | 空图，entry_point 未定 |
| 1 | add 第一批 1000 条位串 | 1000 | 64000 字节 | 逐条插入，入口点确定 |
| 2 | 每条沿层贪心下降 | 1000 | 只读 | 用 FlatHammingDis 算汉明距 |
| 3 | 选邻居并剪枝补反向边 | 1000 | 只读 | 各层邻居表增长，度数有上限 |
| 4 | 第二批 add 500 条 | 1500 | 96000 字节 | 图增量扩大，不重建 |

构造时 new 一个 IndexBinaryFlat 当 storage，is_trained 置 true——图结构不需要训练，所以 add 前不必调 train。add 时先把位串追加进 storage 的 xb，再交给 hnsw 增量建图：从入口点按层贪心下降，沿途用 get_distance_computer 算汉明距找候选，选邻居、按遮蔽规则剪枝、补反向边。ntotal 与 storage 的 ntotal 始终保持一致。整个过程与浮点 IndexHNSW 的插入流程一一对应，唯一变化是算距那条线走的是位运算；结果堆也共用 HeapBlockResultHandler，只是把整数距离借道 float 缓冲，最后写回 int32_t 数组。

### 一次倒排查询

新建 IndexBinaryIVF 时 quantizer 为空、is_trained 为 false。训练阶段聚类出 nlist 个二值中心塞进 quantizer，add_core 后每个桶里是若干"(id, 64 字节码)"条目。查询时按下面的顺序推进：

| 步 | 动作 | 涉及的字段 |
|---|---|---|
| 0 | quantizer->search 找 nprobe 个最近中心 | quantizer, nprobe |
| 1 | invlists->prefetch_lists 预取这些桶 | invlists |
| 2 | 每桶 set_list 后 scan_codes 逐条算距 | scanner, code_size |
| 3 | 最大堆维护全局 Top-K | distances, labels |
| 4 | store_pairs 时解包 (list_no,offset) 取回位串 | reconstruct_from_offset |

buckets 扫描时堆顶是唯一门槛：某条位串的汉明距小于堆顶才被接纳并替换，否则直接丢弃。若 store_pairs 打开，输出标签是打包的桶号与偏移，配合 reconstruct_from_offset 可以直接取回原始位串而不依赖 direct_map；若关闭，则输出业务 id，需要 direct_map 反查。两条路线的取舍与浮点 IVF 完全相同——打包值省掉映射表，业务 id 省掉解包步骤。

### 两种距离比较在数据上的一致性

值得单独确认一件事：图搜索里算出的汉明距与倒排扫描里算出的汉明距是同一个整数语义，都来自异或后数 1 的个数。图路径经 FlatHammingDis 的 operator()，倒排路径经 scanner 的 distance_to_code，底层最终都归约到 HammingComputer 的 hamming 或 popcount 循环。因此同一个查询在同一批位串上，两条结构返回的距离值可以直接比较、可以混合排序，不需要单位换算。这一点看似理所当然，却是"两个结构共享同一距离插槽"设计的直接结果：如果各自实现一套比较，整数含义稍有偏差（比如一个把填充位算进去、一个不算），上层就无从对账。faiss 把比较收敛到同一族比较器，等于给二值侧的距离定了统一度量衡。

## 关键取舍

### 取舍一：复用骨架，只换插槽，换来了极小的新增代码

图算法与倒排存储一行不改，新增的只有工厂方法、两个接口实现和 SIMD 分派。这让二值侧自动继承浮点侧所有优化（如 visitation table、预取、approx top-k）。代价是二值侧必须迁就浮点接口：DistanceComputer 的 set_query 收 float 指针、结果堆按 float 排，二值侧只能强转指针、借道 float 缓冲，类型上不够干净。

### 取舍二：索引层严格对齐，工具层宽容处理尾巴

IndexBinary 构造函数硬性要求 d % 8 == 0，把位级跨字节的麻烦挡在入口；而 fvec2bitvec 与 hammings 工具层支持不对齐输入，用 memcpy 只读有效尾字节。这样索引内部偏移全是整数除法、实现简单，同时工具函数还能服务其他调用方。代价是调用方必须自己把 100 位补齐到 104 位，多余的位由人约定、索引不帮忙屏蔽。

### 取舍三：按码长编译期分派换速度，代价是代码膨胀

with_HammingComputer 为 4/8/16/20/32/64 各写一份专用比较器，还有通用兜底；SIMD 再乘上多个等级。这份"类型矩阵"让常见码长的内层循环没有分支、可被内联，但维护成本高——新增一种码长要补多个特化。faiss 用代码量换查询延迟，这是它一贯的取舍。

## 边界与常见误解

**误解一：以为二值 HNSW 是另写了一套图算法。** 不是。它按值持有一个 HNSW 对象，分层、剪枝、束搜索全复用 impl/HNSW.h；变的只是 distance computer 插槽。

**误解二：以为 IndexBinaryIVF 的桶里存的是 PQ 量化码。** 存的是原始位串字节，code_size 等于 d/8，不像 PQ 那样有码本与子空间编码。

**误解三：以为 d 可以是任意整数。** IndexBinary 构造函数硬性校验 d % 8 == 0，100 位会被直接拒绝，必须补到 104 位；尾字节比较路径是工具层的宽容，不是索引层的承诺。

**误解四：以为 hammings 的 ragged 路径会把尾字节填充位算进距离。** 不会。hammings_ragged_fixed 用 memcpy 只拷 REM 个有效字节，高位为零，popcount 只数有效位。

**误解五：以为 indexBinaryIVF 的 quantizer 是浮点索引。** 它是 IndexBinary*，粗量化与桶内比较都走汉明距；整个二值 IVF 没有一处浮点距离计算。

**误解六：以为 store_pairs 输出的标签就是业务 id。** 打开时标签槽里存的是"(list_no, offset)"打包值，要走 reconstruct_from_offset 才拿到位串；业务 id 需 direct_map 才能取到。

**误解七：以为二值 HNSW 的 add 前必须先调 train。** 不需要。图结构本身不需要训练，IndexBinaryHNSW 的构造函数就把 is_trained 置 true；train 只是转发给 storage（通常是 IndexBinaryFlat，也无需训练）再置一次 true。这与浮点 IndexHNSW 的约定一致。

**误解八：以为 init_level0=false 的索引还能正常增量建图。** 不能。这个开关专供 GPU 侧把建好的底层图拷进来；关掉它时底层不建边，搜索会停在没有出边的"汇点"上，除非配合 add_level_0_links_from_sample 补链。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IndexBinary.h` | `IndexBinary` | 二值族基类，d 与 code_size 的对齐约束 |
| `faiss/IndexBinaryHNSW.h` | `IndexBinaryHNSW` | 图结构、顺序存储与 own_fields 的持有关系 |
| `faiss/impl/binary_hamming/IndexBinaryHNSW_impl.h` | `FlatHammingDis` | 把汉明比较装进 DistanceComputer 插槽 |
| `faiss/IndexBinaryIVF.h` | `BinaryInvertedListScanner` | 桶内批量汉明扫描的接口 |
| `faiss/IndexBinaryIVF.cpp` | `add_core` | 算桶号、写字节码、登记 DirectMap |
| `faiss/utils/hamming.cpp` | `hammings` | 对齐与不对齐两条汉明比较路径的分叉 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IndexBinaryHNSW` 与 `IndexBinaryIVF` 的实现，以及 `hamming` 工具族，本页所有符号的出处。
- [faiss wiki: Binary vectors](https://github.com/facebookresearch/faiss/wiki/Binary-vectors)：二值索引的官方使用说明与选型建议。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：分层可导航小世界图的建图与搜索原理。

## 与主核 / AI 的关系

对 agent 与系统设计有五条可迁移的启示：

1. **把可替换的计算抽象成接口插槽。** 图算法只依赖 DistanceComputer，换距离不动结构。让 agent 的可插拔组件面向窄接口编程，新增一种度量不必改写调用链。

2. **复用骨架能自动继承别人的优化。** 二值侧借用了浮点侧的 visitation table、预取与结果堆。设计新模块时优先复用成熟骨架，只替换真正不同的那一层。

3. **约束前置，复杂度挡在入口。** d 必须被 8 整除把位级跨字节问题挡在构造期，内部偏移全是整数除法。把校验前移能换掉整个内部实现的复杂度。

4. **类型不干净处要显式注释。** 指针强转与 float 缓冲借道都是为了复用接口，必须写清楚为什么。让 agent 生成这类代码时，应要求它标注"这里的强转是安全的，因为……"。

5. **不可信输入要有边界检查。** 反序列化时的 nlist 循环限制与 d/code_size 校验，说明二进制格式按不可信输入对待。给 agent 设计持久化格式时，校验和与范围检查应当内建而非事后补。
