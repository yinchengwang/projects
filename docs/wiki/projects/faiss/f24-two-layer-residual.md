---
project: faiss
feature: two-layer-residual
title: Index2Layer 两级残差编码：粗中心加残差 PQ 的双段码与随机解码
page_type: feature
schema_version: 2
refs:
  - path: faiss/Index2Layer.h
    symbols: [Index2Layer, q1, pq, code_size_1, code_size_2, sa_encode, sa_decode, transfer_to_IVFPQ]
  - path: faiss/Index2Layer.cpp
    symbols: [train, search, transfer_to_IVFPQ, Distance2Level, DistanceXPQ4, Distance2xXPQ4, get_distance_computer, sa_encode, sa_decode, index2layer_sa_encode_bs]
  - path: faiss/IndexIVF.h
    symbols: [Level1Quantizer, train_q1, encode_listno, decode_listno, coarse_code_size]
  - path: faiss/IndexIVF.cpp
    symbols: [train_q1, coarse_code_size, encode_listno]
  - path: faiss/impl/ProductQuantizer.cpp
    symbols: [train, compute_codes, decode, compute_sdc_table]
  - path: faiss/IndexHNSW.cpp
    symbols: [IndexHNSW2Level, flip_to_ivf]
---

# Index2Layer 两级残差编码：粗中心加残差 PQ 的双段码与随机解码

## 先讲个场景

你已经熟悉 IVFPQ：先把向量分到粗聚类桶，再对残差做乘积量化，搜索时只探几个桶，把倒排链里的码查表累加。现在换一个需求——你不想按桶搜索，而是想给**任意一条**向量随时取出它的压缩码、按编号随机解码回近似向量，同时保留「粗中心 + 残差细码本」这套两级分解带来的精度。比如你正在给 HNSW 图挑一个存储后端：图上的节点靠编号随机跳转，每次跳到某个节点都要把它的向量临时还原出来算距离，这跟「按桶顺序扫」完全相反。

`Index2Layer` 就是为这个场景准备的：注释说它是「没有倒排列表的 IndexIVFPQ，码顺序存放」，主要用途是存可随机访问的编码向量。它把每条向量压成一段粗编号加一段 PQ 残差码，两段拼成一个定长码字节串，放在连续的 `codes` 数组里；给定下标 `i`，直接 `codes.data() + i * code_size` 就能定位。更重要的是，它的 `search` 是**没实现的**——调用会抛「not implemented」。它不是一个独立的可搜索索引，而是一个可随机读写的**码容器 + 距离计算器**，通过 `get_distance_computer` 把距离比较能力借给上层（最典型的就是 `IndexHNSW2Level`）。

这一页讲清四件事：两级码怎么加性地合成一个近似向量、第二级为什么必须依赖第一级的粗分配、双段码在内存里怎么排布以及改一级码长要怎么重排、还有只开一级与开两级各自吃掉哪部分误差。读完你会明白为什么它是一个「存储格式」而不是一个「搜索索引」，以及它怎么在同一次训练里把粗码本和残差 PQ 依次训出来。

<figure class="wiki-viz" data-viz="faiss-2layer-code-composition" data-kind="graph-relate" data-title="两级码字到近似向量的合成关系：二级残差码必须依附一级粗中心才能解码"></figure>

## 一句话职责

`Index2Layer` 继承 `IndexFlatCodes`，用 `Level1Quantizer` 训一级粗码本、用 `ProductQuantizer` 训二级残差码本，把「粗编号 + 残差码」拼成定长码顺序存储；它自己不做 `search`，而是靠 `sa_encode` / `sa_decode` 提供随机编解码、靠 `DistanceXPQ4` 等距离计算器在别的索引里参与比较，必要时还能用 `transfer_to_IVFPQ` 把平铺码整份搬进倒排索引。

## 机制是什么

### 两级分解：近似向量等于粗中心加残差重建

设一级粗量化器把向量 `x` 分配到编号 `key`，对应的粗中心是 `c_key`；残差就是 `r = x − c_key`。二级 `ProductQuantizer` 把 `r` 切成 `M` 段、每段用一个子码本量化，得到 `M` 个半字节或字节编号。解码时反过来：先按 `key` 从粗量化器取回 `c_key`，再按残差码用 `pq.decode` 还原出 `r̂`，最后逐维相加 `x̂ = c_key + r̂`。这就是整个机制的加法骨架——**两级不是串联的两个独立压缩器，而是同一个向量的「主体 + 修正」两部分**。

`DistanceXPQ4::operator()` 把这个加法写得很直白：它取查询指针 `qa`、粗中心行 `l1`、以及 `pq_l2_tab`（就是 `pq.centroids` 的裸指针），循环里算 `diff = qa[j] − (l1[m*4+j] + l2[*code*4+j])`。括号内正是「一级子段中心 + 二级子码本中心」，两项相加才是该子段的重建值，再与查询的对应维求差、平方累加进 `accu`。所以距离比较直接吃这个合成值，不需要先物化整条 `x̂`。

### 第二级为什么不能独立

二级码本训的是**残差** `x − c_key`，不是原始向量 `x`。残差的分布依赖 `key`：分到不同粗中心的向量，其残差围绕不同的零点。脱离 `key` 单独解释二级码，等于丢掉了坐标系原点——同一串残差码配不同粗中心会重建出完全不同的向量。反过来，一级粗中心也只是 `d` 维空间里的一个粗落点，单独用它重建误差很大。两者必须成对读取：先解 `key` 定原点，再解残差码定偏移。这就是清单里那张关系图要表达的卡点——第二级必须依赖第一级的粗分配才能解码，两级不能独立。

这也解释了码的双段顺序为什么重要：解码代码先从码前缀取出 `list_no`，再用后缀调 `pq.decode`，最后把两者相加。顺序反了或者漏读前缀，得到的就是无意义的残差向量。

### 与 IVFPQ 的差别：没有倒排、顺序存放、随机访问

`IndexIVFPQ` 把码按粗中心分进倒排列表，一条码的位置由 `(list_no, offset)` 决定；`Index2Layer` 没有这层结构，所有码按向量编号顺序放在 `IndexFlatCodes::codes` 里。好处是按编号随机存取是 O(1) 的指针运算，坏处是没有「只扫几个桶」的剪枝——它不提供搜索。注释里写得很清楚：这个类主要用于存可随机访问的编码向量，`search` 未实现。

两条路是同源的：`transfer_to_IVFPQ` 能把这里的平铺码整份转成一个空的 `IndexIVFPQ`。它从 `codes.data()` 起，逐条读出前缀 `key`、把后缀交给 `other.invlists->add_entry(key, i, rp)`，最后置 `other.ntotal = ntotal`。所以你可以先在 `Index2Layer` 里随机写码，再一次性转成可倒排搜索的形态——这是两者共享同一套两级编码的直接证据。

### 距离计算器：把比较能力借给上层

`Index2Layer::get_distance_computer` 是它参与检索的入口。它先看粗量化器是不是 `MultiIndexQuantizer`、且 `pq.M` 为偶数、且 `pq.dsub == 4`，满足就返回 `Distance2xXPQ4`；否则看是不是 `IndexFlat` 且 `pq.dsub == 4`，满足就返回 `DistanceXPQ4`；都不满足就退回基类的 `Index::get_distance_computer`。这三个分支都是**构造期的一次性选择**，不是每次查询再判。

`Distance2Level` 是所有距离计算器的公共基类：持有一个 `const Index2Layer& storage`、一个 `2*d` 长度的 `buf`，构造时断言 `storage.pq.dsub == 4` 并把 `pq.centroids` 记为 `pq_l2_tab`。它的 `symmetric_dis` 用 `reconstruct` 把两条向量解到 `buf` 的两半，再调 `fvec_L2sqr` 算精确 L2；`set_query` 只记录指针。子类才覆盖 `operator()` 做快速的非对称比较。

### 与 HNSW 的衔接

`IndexHNSW2Level` 的构造里用 `new Index2Layer(quantizer, nlist, m_pq)` 作为默认存储，注释标明这些快速路径只对默认的 L2 `IndexHNSW2Level + Index2Layer` 组合生效。图搜索每跳到一个节点，就用这个距离计算器算查询到该节点重建向量的距离。反过来，`flip_to_ivf` 能把图索引的存储切成 `IndexIVFPQ`，走倒排路径。于是 `Index2Layer` 在 faiss 里扮演的是「图索引的随机访问存储后端」这一角色——不是独立索引，而是别的索引拿来装码的容器。

## 数据结构长什么样

### Index2Layer 自己加的字段

| 字段 | 来源 | 作用 |
|---|---|---|
| `q1` | `Level1Quantizer` | 一级粗量化器，持有 `quantizer` 与 `nlist` |
| `pq` | `ProductQuantizer` | 二级残差量化器，固定用 `M`、`nbit` 构造 |
| `code_size_1` | `size_t` | 一级码长（字节），由 `nlist` 决定 |
| `code_size_2` | `size_t` | 二级码长，等于 `pq.code_size` |
| `code_size` | 继承自 `IndexFlatCodes` | 等于 `code_size_1 + code_size_2` |

构造函数的初始化列表把 `q1(quantizer, nlist)` 与 `pq(quantizer->d, M, nbit)` 分别建好，随后置 `is_trained = false`。注意二级 `ProductQuantizer` 的维度用的是**粗量化器的维度** `quantizer->d`，与索引 `d` 同源——因为残差与原始向量同维，切段方式也继承 PQ 的常规约定。

### 一级码长 code_size_1 怎么定

构造函数里有一个从 `nbyte = 0` 到 `< 7` 的循环：`if (((size_t)1 << (8 * nbyte)) >= nlist) { code_size_1 = nbyte; break; }`。意思是选最小的字节数，使 256 的 `nbyte` 次方足以表示 `nlist` 个桶号。`nlist <= 256` 时 `code_size_1 = 1`，`nlist <= 65536` 时为 2，依此类推；循环上限 7 意味着最多用 6 字节（`nbyte` 取到 6），对应桶号上限 2^48。这里的编码走 `Level1Quantizer::encode_listno`，而不是自己拼字节——后者由 `coarse_code_size` 决定实际字节数，保证与 IVF 家族一致。

### 双段码的内存布局

每条向量的码是 `code_size_1` 字节粗编号紧接 `code_size_2` 字节残差码，整条长度 `code_size`。`IndexFlatCodes` 把这些码连续排进 `codes`，第 `i` 条的起点是 `codes.data() + i * code_size`。`DistanceXPQ4::operator()` 里的取码动作把这点写得很清楚：`const uint8_t* code = storage.codes.data() + i * storage.code_size;`，先 `memcpy(&key, code, storage.code_size_1)`，再 `code += storage.code_size_1`，此后 `code` 就指向二级码的第一个子编号。改一级码长会改变整个步长，所有旧码都得按新布局重排——这就是清单里那张双段布局图要解决的卡点。

<figure class="wiki-viz" data-viz="faiss-2layer-dual-segments" data-kind="array-segments" data-title="两级码字在存储中的双段布局：粗码一段、细码一段拼接成定长记录"></figure>

### Distance2Level 的参数缓冲

基类 `Distance2Level` 构造时 `buf.resize(2 * d)`，为 `symmetric_dis` 准备两块 `d` 维浮点缓冲：一块放第 `i` 条重建向量，一块放第 `j` 条。它还缓存 `d = storage_.d`，并把 `pq_l2_tab` 指向 `storage.pq.centroids.data()`。子类 `DistanceXPQ4` 再把 `pq_l1_tab` 指向 `IndexFlat` 的 `get_xb()`，也就是粗中心的裸浮点数组——跳一次指针就能拿到任意 `key` 的中心向量，避免逐条 `reconstruct` 的函数调用开销。

### DistanceXPQ4 与 Distance2xXPQ4 的差别

两者都是 `Distance2Level` 的子类，差别只在一级怎么取中心。`DistanceXPQ4` 假设粗量化器是 `IndexFlat`，用 `key` 直接索引 `pq_l1_tab + d * key` 拿整条中心，适合「一个粗向量」的场景。它记下 `M = storage.pq.M`，循环 `m` 从 0 到 `M`、内层 `j` 从 0 到 4，假定 `dsub == 4`（这也是构造期断言的前提）。

`Distance2xXPQ4` 假设粗量化器是 `MultiIndexQuantizer`，把 `key` 当成两个子量化器编号拼成的整数：记 `M_2 = pq.M / 2`、`mi_nbits = mi->pq.nbits`，循环 `mi_m` 从 0 到 2，每轮用 `l1_idx = key01 & ((1 << mi_nbits) − 1)` 取低 `mi_nbits` 位当子编号，算完一段后 `key01 >>= mi_nbits` 取下一段。它同时断言 `pq.M % 2 == 0`——因为要把 M 段均分给两个子量化器。两个子类共用同一个二级 `pq_l2_tab`，只是喂给它的一级中心来源不同。

### 编码块大小 index2layer_sa_encode_bs

`Index2Layer.cpp` 里定义了一个文件作用域的全局变量 `index2layer_sa_encode_bs = 32768`，头里用 `FAISS_API extern` 声明。它控制 `sa_encode` 的分块：一次处理超过这个条数就递归切块，避免为超大批次一次性申请巨大的 `assign` 与 `residuals` 临时数组。这是纯性能参数，改它不影响码的内容——每块独立走同一套「分配 + 残差 + PQ 编码 + 重排前缀」流程。

## 怎么实现的

### 第一步：训练一级粗量化器

`Index2Layer::train` 开头在 `verbose` 下打印「training level-1 quantizer N vectors in Dd」，随后调 `q1.train_q1(n, x, verbose, metric_type)`。`train_q1` 是 `Level1Quantizer` 的公共方法，按 `quantizer_trains_alone` 的取值决定是把训练集交给 `quantizer->train`、还是用 `Clustering` 以一种 Index 为分配器跑 k-means。无论哪条路，产物都是 `q1.quantizer` 里的 `nlist` 个粗中心。这一步只建一级，不碰残差。

### 第二步：抽样并计算残差

一级训完后打印「computing residuals」，接着用 `fvecs_maybe_subsample` 按 `pq.cp.max_points_per_centroid * pq.ksub` 的上限对训练集抽样——避免二级 PQ 训练看到一个远超码本规模的点集。返回的可能是新分配的缓冲，所以用 `std::unique_ptr<const float[]> del_x(x_in == x ? nullptr : x)` 做条件释放：只有真发生了抽样才由它负责回收。然后建 `assign(n)` 存粗分配、`residuals(n * d)` 存残差，循环 `i` 先 `q1.quantizer->assign(n, x, assign.data())` 得到每条的 `key`，再 `compute_residual(x + i*d, residuals.data() + i*d, assign[i])` 把 `x − c_key` 写进残差缓冲。

### 第三步：训练二级残差 PQ

打印一行「training Mxksub product quantizer on n vectors in dD」后，把 `pq.verbose = verbose` 传下去，调 `pq.train(n, residuals.data())`。注意喂给二级的是刚才算出的残差数组，不是原始 `x`——这是两级分解成立的关键。PQ 内部按常规流程切段、逐段 k-means，得到 `ksub` 个子中心，进而定下 `code_size`、`dsub` 等派生量。收尾置 `is_trained = true`，训练阶段到此结束。

### 第四步：sa_encode 的两遍写码

`sa_encode` 先断言 `is_trained`，再按 `index2layer_sa_encode_bs` 切块。单块内：用 `q1.quantizer->assign` 得到 `list_nos`，按同样方式算 `residuals`，然后 `pq.compute_codes(residuals.data(), bytes, n)` **先**把二级码写进 `bytes` 的开头位置。接着是一个从 `n-1` 递减到 0 的循环：`memmove(code + code_size_1, bytes + i*code_size_2, code_size_2)` 把该条的二级码往后挪 `code_size_1` 字节腾出前缀位置，再 `q1.encode_listno(list_nos[i], code)` 把粗编号写进前缀。倒序循环是必须的——正序挪会覆盖后面还没处理的条目的二级码。这一「先写后缀、倒序挪位、回填前缀」的三步是整套编码最容易写错的地方。

### 第五步：sa_decode 的加法重构

`sa_decode` 用 `#pragma omp parallel` 包住整段、`#pragma omp for` 分派向量，每个线程自带一个 `d` 维 `residual` 缓冲。循环里从 `bytes + i*code_size` 取码，先 `q1.decode_listno(code)` 得到 `list_no`，再 `pq.decode(code + code_size_1, xi)` 把二级残差直接解到输出 `xi`，然后 `q1.quantizer->reconstruct(list_no, residual.data())` 取回粗中心，最后一个 `for j` 把 `residual[j]` 加到 `xi[j]` 上。输出缓冲在调用 `pq.decode` 时就已被写入，加法是就地完成的——不需要额外的重建数组。

### 第六步：transfer_to_IVFPQ 的整份搬运

`transfer_to_IVFPQ` 先做三条前置断言：`other.nlist == q1.nlist`、`other.code_size == code_size_2`、`other.ntotal == 0`。注意目标 `code_size` 只比二级码长，因为倒排索引自己会把粗编号当作 list_no 存在倒排结构里，不再占码字节。随后从 `codes.data()` 起逐条走：`memcpy(&key, rp, code_size_1)` 读前缀、`rp += code_size_1`、`other.invlists->add_entry(key, i, rp)` 把后缀挂进对应倒排链、`rp += code_size_2`。循环结束置 `other.ntotal = ntotal`。三条断言把「桶数对不上、码长对不上、目标非空」三类错误挡在搬运之前，避免写坏一半留下残缺索引。

### 第七步：DistanceXPQ4 的非对称快速比较

`DistanceXPQ4::operator()` 一次性完成取码、取一级中心、取二级子中心、累加平方差四件事。它先读前缀 `key`，把 `code` 推到二级码起点；`l1 = pq_l1_tab + d * key` 定位粗中心；`l2 = pq_l2_tab` 指向二级码本表头。之后 `for m` 遍历子量化器、`for j` 遍历子段内 4 维，算 `qa[j] − (l1[m*4+j] + l2[*code*4+j])` 的平方并累加。每轮 `code++`（进到下一个子编号）、`l2 += 256*4`（跳到下一个子码本，因为 `ksub` 为 256）、`qa += 4`（查询推进一个子段）。整条码算完返回 `accu`，就是查询到该向量重建距离的平方。

### 第八步：Distance2xXPQ4 的双子量化器解码

`Distance2xXPQ4` 的构造把 `key` 视作两个 `MultiIndexQuantizer` 子编号的拼接：`M_2 = pq.M / 2`，`mi_nbits = mi->pq.nbits`。`operator()` 里 `key01` 是读出的粗编号整数，外层 `mi_m` 循环两轮，每轮用 `l1_idx = key01 & ((1 << mi_nbits) − 1)` 取低位的子编号，`l1_sub = l1 + M_2 * l1_idx * 4` 定位这一组的一级中心；内层 `m` 从 0 到 `M_2`、`j` 从 0 到 4，同样算「一级 + 二级」的合成值与查询求差。每轮结束 `l1 += (M_2 << mi_nbits) * 4` 跳到下一组、`key01 >>= mi_nbits` 让下一轮取更高的 `mi_nbits` 位。它和 `DistanceXPQ4` 的二级循环完全同构，只是把「一条粗中心」换成「两条拼接的粗中心」。

### 第九步：get_distance_computer 的构造期分派

`get_distance_computer` 按粗量化器类型与 `pq` 的派生量做三路分派。先 `dynamic_cast<MultiIndexQuantizer*>(q1.quantizer)`，若非空且 `pq.M % 2 == 0 && pq.dsub == 4`，返回 `new Distance2xXPQ4(*this)`；否则 `dynamic_cast<IndexFlat*>(q1.quantizer)`，非空且 `pq.dsub == 4` 时返回 `new DistanceXPQ4(*this)`；都不满足就退回 `Index::get_distance_computer()`。注意 `dsub == 4` 是两个快速子类的共同前提——它们的内层循环把一段写成 4 维，只有 `dsub` 为 4 时才成立。这个断言放在构造期，配置不符时立刻退化到通用路径，而不是跑到一半得到错误距离。

### 第十步：search 的显式拒绝

`Index2Layer::search` 的方法体只有一个 `FAISS_THROW_MSG("not implemented")`，所有参数都被注释成未使用。这是一条刻意的设计边界：它不假装能搜索。调用方若把 `Index2Layer` 当普通 Index 用，会在第一次 `search` 时得到明确异常，而不是静默返回错误结果。真正要搜索，得走 `IndexHNSW2Level` 的图路径，或者先 `transfer_to_IVFPQ` 转成倒排索引。这个拒绝与 f01 讲的 train/add/search 三步契约形成有趣对照——这里是「三步里只有前两步可用，第三步被显式摘掉」。

### 第十一步：与 IndexHNSW2Level 的配合

`IndexHNSW2Level` 的存储默认就是 `new Index2Layer(quantizer, nlist, m_pq)`，图节点编号直接对应 `Index2Layer` 的码编号。`IndexHNSW.cpp` 里有一段注释专门说明快速搜索路径只对默认的 L2 `IndexHNSW2Level + Index2Layer` 组合生效，因为只有这个组合满足 `dsub == 4` 等前提、能拿到上面两个快速距离计算器。当存储被换成别的类型，那些路径就不命中，退回通用比较。反过来，`flip_to_ivf` 把图索引的存储切成 `IndexIVFPQ`，让同一批两级码改走倒排扫描——这就是 `transfer_to_IVFPQ` 在真实调用点上的用途。

### 第十二步：从训练到比较的完整闭环

把前面串起来：`train` 先训粗中心、算残差、训二级 PQ、置 `is_trained` → `sa_encode` 对每条向量分配粗编号、算残差、写二级码、倒序挪位回填粗编号 → 码按编号顺序落在 `codes` → `get_distance_computer` 在构造期按粗量化器类型选一个快速比较器 → 上层索引按编号取码、解前缀和后缀、加性合成近似向量、与查询求距。整条链上「粗中心 + 残差」的加法关系始终不变，变的只是「谁来驱动这次比较」——这也是它作为存储后端而非搜索索引的本质。

<figure class="wiki-viz" data-viz="faiss-2layer-error-split" data-kind="state-diff" data-title="只开一级与两级都开时的误差差异：二级专管残差尾巴"></figure>

## 一次操作里数据怎么变

拿 `d = 128`、`nlist = 256`、`M = 16`、`nbit = 8`、`code_size_1 = 1`、`code_size_2 = 16`、一条向量 `x` 走完整编解码。

| 步 | 动作 | 数据形态 | 关键状态 |
|---|---|---|---|
| 0 | 构造 | — | `q1` 持有 256 桶，`pq` 按 128 维切 16 段，`is_trained=false` |
| 1 | `train(n, x)` | fp32 | 粗中心训好，残差数组生成，二级 PQ 训好 |
| 2 | `assign` | `list_nos[i] = key` | 粗编号确定 |
| 3 | `compute_codes` | 16 字节残差码 | 二级码先写在 `bytes` 开头 |
| 4 | 倒序 `memmove` + `encode_listno` | 17 字节双段码 | 前缀是粗编号，后缀是残差码 |
| 5 | `sa_decode` | fp32 | `x̂ = c_key + r̂`，`r̂` 由 `pq.decode` 原地写入 |
| 6 | `DistanceXPQ4::operator()` | 标量距离 | 直接用 `c_key` 与二级子中心的和求距 |

第 3、4 步是编码的关键：`pq.compute_codes` 写出的二级码长度是 `code_size_2 = 16`，而最终每条码长 `code_size = 17`。如果不倒序挪位，正序 `memmove` 会把第 `i+1` 条还没处理的二级码覆盖掉——这是实现里最容易踩的坑。第 5 步的加法是就地完成的，`pq.decode` 先把残差写进 `xi`，`reconstruct` 把粗中心写进 `residual`，再逐维相加。

### 只开一级与开两级的误差对照

只保留一级粗中心时，重建值是 `c_key`：256 个中心覆盖整个数据集，每条向量与所属中心之间的偏差可能很大，误差主要在「桶内离散度」。加上二级残差 PQ 后，这部分偏差被 16 个子码本逐段细化，误差降到「残差在子空间内的量化误差」。两级拆分工很清晰：一级吃掉向量在粗聚类层面上的主体位置，二级专管剩下的残差尾巴。清单里那张误差差异图就是把这两种状态并排，让「第二级在管什么」一眼可见。

### 一级码长改变时的连锁

`code_size_1` 由 `nlist` 推导：`nlist` 从 256 涨到 65536，`code_size_1` 从 1 变 2，每条码从 17 字节变 18 字节，`codes` 数组的总长度和每条记录的步长都跟着变。旧码若不按新布局重排，解码会把残差码的第一个字节误当成粗编号高字节。所以改 `nlist` 必须重新训练并重新 `sa_encode`，不能原地改字段。

### 通过率与可观测性

这一页讲的类没有搜索统计——它不扫库、不维护 TopK。可观测性来自 `verbose` 开关：训练三段各打一行、`sa_encode` 分块时打进度。要评估两级质量，得在调用方比较 `symmetric_dis` 与真实距离，或先把码 `transfer_to_IVFPQ` 后用倒排搜索算召回。这是「存储后端」角色的必然结果：它只负责把码和距离算对，不负责报告检索效果。

## 关键取舍

### 取舍一：随机访问换掉搜索剪枝

用顺序平铺码换来了 O(1) 按编号取码，代价是没有倒排桶、不能 `search`。`Index2Layer` 适合做图索引或精排阶段的存储后端，不适合直接当召回索引。需要搜索就 `transfer_to_IVFPQ` 转成倒排形态——这是一次性、全量的搬运，不是运行时切换。

### 取舍二：两级分解换精度，付出双份训练

粗中心 + 残差 PQ 比单级 PQ 更准，因为残差的方差通常小于原向量。代价是训练两段：`train_q1` 跑一遍聚类，`pq.train` 再跑一遍残差聚类，且中间要算一次全量残差并可能抽样。数据量小时这段开销未必划算。

### 取舍三：快速距离计算器限定 dsub=4

`DistanceXPQ4` 与 `Distance2xXPQ4` 的内层循环把子段写死为 4 维，所以断言 `pq.dsub == 4`。不满足时退回 `Index::get_distance_computer` 的通用路径，功能正确但更慢。要吃到快速路径，得按 `d = M * 4` 配参数——这是构造期就要决定的约束。

### 取舍四：不自己管粗编号编码，复用 Level1Quantizer

`encode_listno` / `decode_listno` / `coarse_code_size` 都在 `Level1Quantizer` 里，和 IVF 家族共用。好处是码前缀格式统一、`transfer_to_IVFPQ` 才能无缝对接；代价是一级码长的推导逻辑分散在两处——`Index2Layer` 构造函数自己算 `code_size_1`，而实际编码宽度由 `coarse_code_size` 决定，改这块要两处一起动。

## 边界与常见误解

**误解一：以为 `Index2Layer` 能直接 `search`。** 不能。`search` 的方法体只有 `FAISS_THROW_MSG("not implemented")`。它是码容器，搜索要靠 `IndexHNSW2Level` 或先转成 `IndexIVFPQ`。

**误解二：以为二级码能脱离一级单独解码。** 不能。二级 `ProductQuantizer` 训的是 `x − c_key`，残差的坐标系是粗中心定的。必须先 `decode_listno` 取 `list_no`、`reconstruct` 取回粗中心，再 `pq.decode` 加残差。

**误解三：以为 `code_size_1` 随便取个固定值就行。** 它由 `nlist` 用最小字节数循环推出，且要与 `Level1Quantizer::coarse_code_size` 一致。改 `nlist` 会改 `code_size`，旧码必须重新生成。

**误解四：以为 `sa_encode` 可以先写前缀再写后缀。** 实际是先 `pq.compute_codes` 把二级码写在 `bytes` 开头，再倒序 `memmove` 往后挪、回填前缀。正序挪会覆盖尚未处理的条目。

**误解五：以为 `transfer_to_IVFPQ` 会把两级码都搬过去。** 不会。目标 `code_size` 只等于 `code_size_2`；粗编号变成倒排链的 `list_no`，不再占码字节。三条前置断言保证搬运前桶数与码长匹配、目标为空。

**误解六：以为任意 `dsub` 都能走快速距离计算器。** 两个快速子类的构造都断言 `storage.pq.dsub == 4`，内层循环按 4 维写死。不满足就退回 `Index::get_distance_computer`，别误以为所有的 `Index2Layer` 都走快速路径。

**误解七：以为 `Distance2xXPQ4` 把 `key` 当单个中心编号。** 它把 `key` 当两个 `MultiIndexQuantizer` 子编号的拼接：低位 `mi_nbits` 位是第一个子编号，右移后是第二个。只有粗量化器是 `MultiIndexQuantizer` 且 `pq.M` 为偶数时才走这条。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/Index2Layer.h` | `Index2Layer` | 两级码容器的字段与接口声明 |
| `faiss/Index2Layer.cpp` | `train` | 一级训练、残差计算、二级训练的三段式 |
| `faiss/Index2Layer.cpp` | `sa_encode` | 先写二级码再倒序回填前缀的编码流程 |
| `faiss/Index2Layer.cpp` | `sa_decode` | 粗中心加残差的加法重构 |
| `faiss/Index2Layer.cpp` | `DistanceXPQ4` | 快速非对称距离比较的单中心路径 |
| `faiss/Index2Layer.cpp` | `Distance2xXPQ4` | 双子量化器拼接中心的比较路径 |
| `faiss/IndexIVF.cpp` | `coarse_code_size` | 粗编号编码宽度，与一级码长对齐 |
| `faiss/IndexHNSW.cpp` | `IndexHNSW2Level` | 以 `Index2Layer` 为默认存储的图索引 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`Index2Layer` 与 `IndexHNSW2Level` 的定义、实现与序列化格式出处。
- [Product Quantization 原始论文（Jégou et al.）](https://hal.inria.fr/inria-00548536)：子空间量化与残差编码的理论基础。
- [HNSW 原始论文（Malkov & Yashunin）](https://arxiv.org/abs/1603.09320)：图索引为何需要按编号随机访问节点向量。

## 与主核 / AI 的关系

主核的向量检索把图索引当可从数据重建的派生结构，`Index2Layer` 则把两级码当可随机读写的容器——两者在「索引与数据分离到什么程度」上形成对照。五条工程启示：

1. **容器与检索要分家。** `Index2Layer` 只管码的存与解，`search` 显式抛未实现。给 agent 设计存储组件时，把「能存能取」和「能搜」分开，比做一个假装全能的类更安全——误用会在第一调用处暴露。

2. **分解要带坐标系。** 二级残差码必须配一级粗中心才有意义。给 agent 设计分层压缩或分层缓存时，要让下层的解释显式依赖上层的上下文，别把可独立解码当成默认假设。

3. **写码顺序是正确性的一部分。** 倒序 `memmove` 回填前缀这一步，正序写就会静默损坏数据。给 agent 生成内存布局代码时，凡是「先写后缀再挪位」的模式，都要把循环方向当硬约束写进注释和测试。

4. **约束前置到构造期。** `dsub == 4` 的断言、桶数/码长/空目标的搬运前置检查，都在做操作前完成。给 agent 写库时，把不支持的配置在入口拒绝，比中途产出错误结果更可靠。

5. **同一份码可换执行路径。** `transfer_to_IVFPQ` 让平铺码整份转成倒排形态，图索引也能 `flip_to_ivf`。给 agent 设计索引系统时，保留「存储不变、执行路径可切」的出口，能把召回与随机访问两种需求放在同一份数据上。
