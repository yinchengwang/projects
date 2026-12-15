---
project: faiss
feature: rowwise-minmax
title: IndexRowwiseMinMax 逐行归一化量化：每条向量自带标尺再入码本
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexRowwiseMinMax.h
    symbols: [IndexRowwiseMinMaxBase, IndexRowwiseMinMaxFP16, IndexRowwiseMinMax, index, own_fields, train_inplace, sa_code_size, sa_encode, sa_decode]
  - path: faiss/IndexRowwiseMinMax.cpp
    symbols: [StorageMinMaxFP16, StorageMinMaxFP32, sa_encode_impl, sa_decode_impl, train_impl, train_inplace_impl, from_floats, to_floats, rowwise_minmax_sa_encode_bs]
  - path: faiss/utils/fp16-inl.h
    symbols: [encode_fp16, decode_fp16]
---

# IndexRowwiseMinMax 逐行归一化量化：每条向量自带标尺再入码本

## 先讲个场景

你有一批图像特征向量，准备用标量量化压成字节码再入库。大多数向量的每个维度都落在 0 到 1 之间，可其中几条向量的某个维度因为传感器异常暴涨到 1 万。训练码本时，这个异常值把量化区间撑得极宽——绝大多数正常值挤在码本最前面的一两个档位里，分辨率被浪费在几乎没人的高值区。结果这几条异常向量把整批向量的量化精度拖垮了。

你当然可以在预处理阶段把每批向量按全局 min-max 拉到 0 到 1，但全局标尺一样会被极值撑大：只要数据里有一条 1 万，所有其他向量就被压缩到 0.0001 附近，照样分不开。`IndexRowwiseMinMax` 换了个思路——不给整批数据定一把尺，而是给每一行（每条向量）单独定标尺：这一行自己的最小值、自己的最大值，把它拉伸到 0 到 1 再送给内层量化器。异常向量只影响自己那一行，不会污染别人。

更妙的是，这把「行标尺」不会被丢掉。编码时 scaler 与 minv 被写在每条码的最前面，解码时先让内层还原出归一化向量，再乘 scaler、加 minv 还原回原始量纲。每条向量自带还原参数，所以逐行归一化可以无损地嵌进一条编码链里，内层量化器根本不需要知道自己被套了一层。这一页讲清这条链怎么走、码长怎么变、以及 fp16 与 fp32 两种参数存储的差别。

## 一句话职责

`IndexRowwiseMinMax` 是一个「向量编解码器」外壳：训练与编码前对每条向量用它自己的 min 与 max 拉伸到 0 到 1，把拉伸系数 scaler 与 minv 写在内层码前面，解码时按同一组系数反拉伸，让逐行归一化对内层量化器完全透明。

## 机制是什么

### 它只是编解码器，不是可直接查询的索引

`IndexRowwiseMinMaxBase` 继承自 `Index`，但它把 `add`、`search`、`reset` 三个方法都实现成固定报错——"add not implemented for this type of index"、"search not implemented for this type of index"。头文件注释写得很明白：这是一个 vector codec index only。它的职责不是自己存向量、自己搜索，而是把「归一化→编码」与「解码→反归一化」这两个动作包成 `sa_encode` / `sa_decode` 接口，供上层组合器（例如 IVF 的码、或者别的量化链）调用。理解这一点很关键：不要试图拿它直接 `add` 数据再 `search`，那一定会抛异常。

### 每行一把尺：min、max 与 scaler

对第 i 条向量，代码扫它全部 d 个维度，用 `std::min` 与 `std::max` 求出 `minv`（初值是 `std::numeric_limits<float>::max()`）与 `maxv`（初值是 `lowest()`），然后 `scaler = maxv - minv`。归一化公式是 `vec_out[j] = (vec_in[j] - minv) * inv_actual_scaler`，其中 `inv_actual_scaler = 1.0f / actual_scaler`。这样每维都落到 0 到 1：最小值变 0，最大值变 1，中间线性插值。

因为标尺是逐行算的，某条向量的量纲异常只会拉伸它自己，不会影响同一批里的其他向量。这正是它相对「全局 min-max 归一化」的核心优势：把异常值的影响隔离在单行内部。

<figure class="wiki-viz" data-viz="faiss-rowwise-scale-steps" data-kind="step-machine" data-title="逐行求 min 与 max 再线性拉伸：每条向量用自己的 scaler 与 minv，逆变换用同一组系数还原"></figure>

### 常量向量走零值分支

若 `actual_scaler == 0`——也就是这一行所有维度取值完全相同（minv 等于 maxv）——除法没有意义。代码走专门分支：把这一行所有输出维度直接写成 0，不做除法。解码时这组 0 再乘 scaler（0）、加 minv，还原回那个常数值。这条分支让「常量向量」这种边界情况不会触发除零，也保证编解码可逆。

### 系数先存再读回：为了和量化精度对齐

这里有一个容易忽略却很重要的细节。代码先 `minmax[i].from_floats(scaler, minv)` 把系数存进 `StorageMinMaxT`，紧接着又 `minmax[i].to_floats(actual_scaler, actual_minv)` 把它们读回来，再用**读回的**值去做归一化。为什么要绕这一圈？因为 fp16 版本会把 float 精度的 scaler 与 minv 舍入成半精度，存进去的值和原值不完全相等。如果编码时用原值归一化、解码时用舍入后的值反归一化，中间就有一个不一致的误差。先存再读回，保证归一化用的标尺和最终写在码里的标尺是同一组数值——这个误差被彻底消掉。

### fp16 与 fp32 两个变体

`StorageMinMaxFP16` 用两个 `uint16_t` 存 scaler 与 minv，`from_floats` 调 `encode_fp16`、`to_floats` 调 `decode_fp16`，每条码多 2×2=4 字节。`StorageMinMaxFP32` 用两个 `float` 直接存，每条码多 2×4=8 字节。头文件注释明确写了这个代价：fp16 版每向量多 4 字节，fp32 版多 8 字节。fp16 省一半空间，代价是系数精度有限；fp32 精度足，代价是码长多 4 字节。两个变体共用同一套 `sa_encode_impl` / `sa_decode_impl` 模板实现，差别只在 `StorageMinMaxT` 这个类型参数。

## 数据结构长什么样

### 一条码 = 系数头 + 内层码

`sa_code_size()` 的返回值揭示了一条码的布局：`index->sa_code_size() + 2 * sizeof(uint16_t)`（fp16）或 `index->sa_code_size() + 2 * sizeof(float)`（fp32）。也就是说，每条记录的开头是 scaler 与 minv 两个系数（紧跟、无 padding，因为结构只是两个同类型字段），后面才是内层量化器产出的码。头文件的格式注释写得很直白：`[scaler][minv][subindex::sa_encode() output]`。

<figure class="wiki-viz" data-viz="faiss-rowwise-code-layout" data-kind="array-segments" data-title="逐行参数与量化码并列：每条记录开头是 scaler 与 minv，后面跟内层码，解码时靠头部还原量纲"></figure>

### 编码后的搬移：memmove 腾出头部空间

内层 `sub_index->sa_encode(n, tmp.data(), bytes)` 先把 n 条归一化向量编成**旧码长** `old_code_size` 的码，紧凑地写在 bytes 里。随后代码按 i 从 n-1 倒序往前，对每条记录做一次 `std::memmove`：把 `bytes + i * old_code_size` 处的旧码搬到 `bytes + i * new_code_size + (new_code_size - old_code_size)`，也就是往后挪一个系数头的宽度。倒序是为了避免后面的搬移覆盖还没处理的前面记录。腾出头部后，再把 `minmax[i]` 直接写进 `bytes + i * new_code_size`，完成「系数头 + 内层码」的拼装。

### 解码时的反向搬移

`sa_decode_impl` 做对称操作：先按 i 正序把每条记录里偏移 `i * new_code_size + (new_code_size - old_code_size)` 处的内层码 `std::memcpy` 到一个紧凑的 tmp 缓冲，再让 `sub_index->sa_decode(n, tmp.data(), x)` 一次性还原成归一化向量，最后逐条乘 scaler、加 minv：`vec[j] = vec[j] * scaler + minv`。tmp 缓冲只分配 `min(chunk_size, n_input) * old_code_size` 字节，因为内层只吃紧凑排列的旧码。

### 分块处理的两个旋钮

编码与解码都不是一次性处理全部数据，而是分块：`rowwise_minmax_sa_encode_bs` 与 `rowwise_minmax_sa_decode_bs` 两个全局 int 默认值都是 16384。`while (n_left > 0)` 每轮取 `n = min(n_left, chunk_size)`，处理完 `x += n * d`、`bytes += n * new_code_size`、`n_left -= n`。分块的意义是限制临时缓冲 `tmp` 与 `minmax` 的大小——批量很大时不必为整批数据分配一块 n*d 的 float 缓冲。

块与块之间没有状态依赖：每条向量的 scaler 与 minv 只由自己那一行决定，不需要跨样本统计。这意味着分块不改变任何数值结果，只改变峰值内存；同一个向量无论落在哪一块、块里还有谁，编码出来的码都完全一样。这个性质让逐行归一化天然可分块、可并行，也便于流式处理——数据可以一批批喂进来，不必一次拿到全集。

### 字段尺寸一览

系数头的尺寸取决于所选变体。fp16 版 `sa_code_size() = index->sa_code_size() + 2 * sizeof(uint16_t)`，每条多 4 字节；fp32 版 `= index->sa_code_size() + 2 * sizeof(float)`，每条多 8 字节。`StorageMinMaxFP16` 里 scaler 与 minv 各是 `uint16_t`，`StorageMinMaxFP32` 里各是 `float`。内层码长由被包装的索引决定，外壳原样加上去。

### 训练的两条路：拷贝版与原地版

`train_impl` 分配 `std::vector<float> tmp(n * d)`，把输入逐行归一化后写进 tmp，再 `sub_index->train(n, tmp.data())`。输入 `x` 是 const，完全不改调用方数据。`train_inplace_impl` 则是给愿意牺牲输入数据的人准备的：它在原 `x` 上先归一化、训练、再把 `x` 逐行 `vec[j] * scaler + minv` 缩放回去——训练完输入数据数值上恢复原样，但中间过程确实改写了调用方的内存。头文件注释说，调用哪个函数由用户自己决定；原地版省掉一份 n*d 的拷贝，代价是训练期间输入不可被别人并发读。

## 怎么实现的

### 构造抄维度与度量、默认不托管内层

`IndexRowwiseMinMaxBase(Index* index_in)` 的初始化列表是 `Index(index_in->d, index_in->metric_type), index{index_in}, own_fields{false}`。默认构造把 `index` 置空、`own_fields` 置 false。析构里 `if (own_fields) delete index`。工厂或调用方若希望外壳负责释放内层，就自己把 `own_fields` 置 true；默认路径下内层索引的生命周期仍归调用方。

### 归一的数值流程（编码路径）

`sa_encode_impl<StorageMinMaxT>` 里，每条向量的处理顺序是：求 minv 与 maxv → 算 scaler → `from_floats(scaler, minv)` 存系数 → `to_floats(actual_scaler, actual_minv)` 读回 → 若 actual_scaler 为 0 则全写 0，否则按 `(vec_in[j] - actual_minv) * (1.0f / actual_scaler)` 写到 tmp → 循环结束调用 `sub_index->sa_encode` → 倒序 memmove 腾头部 → 写系数头。整个过程在 chunk 循环里，每轮重新分配 tmp 与 minmax 缓冲。

### 归一的数值流程（训练路径）

`train_impl` 与编码路径几乎逐字相同，只是没有 memmove 与系数写入：求 min/max、存读系数、归一化到 tmp，最后 `sub_index->train(n, tmp.data())`。系数在训练路径里只用来归一化训练样本，不写进任何码——它们属于每条具体向量，训练阶段只需要让内层看到统一量纲的样本。`train_inplace_impl` 多一个 `std::vector<StorageMinMaxT> minmax(n)` 保存整批系数（因为训练后要把原数据缩放回去，不能只留 chunk 级的），训练前后各一个 `#pragma omp parallel for` 做归一化与反归一化。

### 反归一化只做乘加

解码的最后一步对每条向量、每个维度做 `vec[j] = vec[j] * scaler + minv`。内层解码出来的值是 0 到 1 区间的近似值（量化有损），乘加之后回到原始量纲。注意误差也被同步放大：如果内层把 0.5 量化成 0.51，scaler 是 10000，反归一化后误差就是 100——逐行归一化不改变内层量化的相对误差，只是把它映射回原来的尺度。

### fp16 系数的一致性保证

`StorageMinMaxFP16::from_floats` 把 scaler 与 minv 分别过 `encode_fp16` 变成 `uint16_t`，`to_floats` 过 `decode_fp16` 变回 float。fp16 的尾数只有 10 位，scaler 若为 10000 这样的大值，舍入误差可能不小。但正因为编码与解码两侧都用 `to_floats` 读回的同一组值，归一化与反归一化使用的标尺严格一致，量化器看到的是它该看到的数据，不会因为系数舍入而引入额外的系统性偏差。

### 两个变体的接口分派

`IndexRowwiseMinMaxFP16` 与 `IndexRowwiseMinMax` 各自实现 `sa_code_size`、`sa_encode`、`sa_decode`、`train`、`train_inplace`，方法体都是一行：分别用 `StorageMinMaxFP16` 或 `StorageMinMaxFP32` 作模板参数转调那五个 `*_impl` 函数。派生类之间没有继承关系，都直接继承 `IndexRowwiseMinMaxBase`；选择哪个变体就是选择系数精度与每条码多 4 字节还是 8 字节的代价。

### 不能重置、不能搜索

`reset()` 抛 "reset not implemented for this type of index"，`add` 与 `search` 同理。这不是遗漏，而是定位使然：作为编解码器，它没有自己的向量存储，无法「重置」也无法「搜索」。要清空数据得清空内层索引，要搜索得通过把它作为码器的上层索引。把这个边界记清楚，能省掉很多「为什么一调就抛异常」的困惑。

<figure class="wiki-viz" data-viz="faiss-rowwise-error-diff" data-kind="state-diff" data-title="全局标尺与逐行标尺对异常向量的误差：全局被极值撑大挤压正常值，逐行把影响隔离在本行"></figure>

## 一次操作里数据怎么变

假设一批 3 条二维向量：A=[1,2]、B=[2,3]、C=[10,10000]，内层是一个每维 256 档的标量量化器。

先说全局 min-max 会怎样：整批的最小是 1、最大是 10000，scaler 是 9999。A 的三个维度归一化后约 [0, 0.0001]，B 约 [0.0001, 0.0002]，全挤在最低档附近，A 与 B 几乎无法区分。C 的第二维独占最高档，把整批的分辨率都吃掉了。

逐行归一化则完全不同。A 自己的 min=1、max=2，scaler=1，归一化成 [0, 1]；B 自己的 min=2、max=3，同样归一化成 [0, 1]；C 自己的 min=10、max=10000，scaler=9990，归一化成 [0, 1]。三条向量都均匀铺满 0 到 1，量化器对每条都用满 256 档分辨率。C 的异常只留在它自己的 scaler 里，没有挤压 A 与 B。

训练阶段：三条向量逐行归一化后送进标量量化器训练，内层看到的是三条都规规矩矩铺在 [0,1] 的样本，码本分布在 0 到 1 之间，而不是被 C 拉到 10000。输入 `x` 不被改动（走 `train_impl` 拷贝版）。

编码阶段:`sa_encode` 逐条算系数。A 的 scaler=1、minv=1，写成系数头 [1, 1]（fp16 存），归一化向量 [0, 1] 交给内层编码成 2 字节码；C 的 scaler=9990、minv=10，写 [9990, 10]，归一化向量 [0, 1] 同样编成 2 字节码。每条记录的最终布局是「4 字节系数头 + 2 字节内层码」= 6 字节（fp16 版）。

解码阶段：先按记录头取出内层码，让内层解出 [0, 1] 附近的近似值，再乘加还原。A 还原成约 [1, 2]，C 还原成约 [10, 10000]。两条向量的量纲各自恢复，互不影响。

### 为什么系数要写进码里而不是存在别处

如果不写进码，解码时就没有 scaler 与 minv，无法把 [0,1] 还原回原始尺度——信息丢了。存在索引级的一个全局数组也不行，因为标尺是逐条的，条数会随增删变化，跟着码走是最自然的选择：每条记录自包含，可以单独搬运、单独解码，不依赖外部表。

### 分块对结果的可见影响

编码按 16384 条一块，块与块之间没有任何状态依赖——每条向量只用自己那一行的 min/max。所以分块不改变结果，只改变峰值内存。这一点和那些需要跨样本统计的归一化（例如全局均值）不同，逐行归一化天然可分块、可并行。

## 关键取舍

**逐行隔离异常，但丢掉了行间的幅度可比性。** 归一化后每条向量的尺度都被抹平成 0 到 1，A 与 C 在归一化空间里长得一模一样。若你的距离度量依赖原始幅度（例如 A 的值普遍很小、C 普遍很大，这种幅度差异本身是信号），逐行归一化会把这个信号抹掉。它适合「形状相似、幅度无关」的场景。

**多存几个字节换量化精度。** 每条码多 4 字节（fp16）或 8 字节（fp32）。内层码长越短，这部分开销占比越大——若内层用 PQ 每向量只 8 字节，fp32 版系数就占了与内层相当的开销。选 fp16 还是 fp32，要看系数精度是否关键。

**原地训练省内存，但改调用方数据。** `train_inplace` 免掉一份 n*d 拷贝，代价是训练期间输入被改写、不可并发读。数据敏感或并发场景用 `train_impl`。

**先存再读回系数，消除 fp16 舍入的系统偏差。** 多两次转换调用，换来编解码两侧标尺严格一致——这是正确性优先于微小性能开销的选择。

## 边界与常见误解

- **它不是可查询索引。** `add`、`search`、`reset` 全部抛异常。要当索引用得先找能承载 `sa_encode` / `sa_decode` 的上层结构。
- **常量向量（scaler=0）编码成全零。** 解码时乘 0 加 minv，还原回那个常数值。别把全零码误认为「没编码」。
- **逐行归一化抹掉行间幅度差异。** 若幅度是有效信号，这层包装会伤害召回——它只隔离异常，不保留量纲。
- **fp16 版系数有精度上限。** scaler 过大时半精度舍入明显，但编解码两侧用同一组舍入后的值，不会引入额外系统偏差。
- **重复编号式的数据无关，但重复值向量要小心。** 全常量行走零分支；若一行里 min 与 max 相等仅因浮点精度，结果仍是可逆的。
- **训练与编码用的系数都来自各自行。** 训练系数不写码、编码系数写码；两者算法相同但用途不同，别以为训练阶段会把系数存进索引。
- **`own_fields` 默认 false。** 默认构造或传指针构造时，内层索引的释放归调用方；要外壳托管得显式置 true。
- **分块不改变结果。** 每条向量只用自己那一行统计，块边界与块内邻居都不影响码值；若发现分块前后结果不同，说明误用了跨样本统计的预处理。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexRowwiseMinMax.h` | `IndexRowwiseMinMaxBase` | 编解码器基类：持有内层 index、三个方法抛未实现 |
| `faiss/IndexRowwiseMinMax.h` | `IndexRowwiseMinMaxFP16` / `IndexRowwiseMinMax` | 两种系数精度的派生类 |
| `faiss/IndexRowwiseMinMax.cpp` | `sa_encode_impl` | 逐行归一化、内层编码、memmove 腾出系数头 |
| `faiss/IndexRowwiseMinMax.cpp` | `sa_decode_impl` | 拆出内层码、内层解码、乘加反归一化 |
| `faiss/IndexRowwiseMinMax.cpp` | `train_impl` / `train_inplace_impl` | 拷贝版与原地版训练 |
| `faiss/IndexRowwiseMinMax.cpp` | `StorageMinMaxFP16` / `StorageMinMaxFP32` | 两种系数的存读结构 |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki：Faiss indexes](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [IndexRowwiseMinMax 头文件（上游）](https://github.com/facebookresearch/faiss/blob/main/faiss/IndexRowwiseMinMax.h)
- [标量量化与归一化讨论（GitHub Issues）](https://github.com/facebookresearch/faiss/issues)

## 与主核 / AI 的关系

**与主核的关系**：逐行 min-max 对应主核里「按行归一化后再写入定长列」的预处理步骤——把不同量纲的行拉到统一值域，让后续定长编码用满每一位。区别在于主核的列式存储保留 fp32 原值、归一化是可查询的变换表达式，faiss 把系数直接塞进每条码的头部，外部看不到、也不可单独查询。这种「系数跟着记录走」的做法省掉一张外部参数表，但也让记录格式与变换强耦合。

**与 AI 工程的关系**：其一，归一化向量的标尺选择决定了量化精度被谁吃掉——全局标尺会被异常值撑大，逐行标尺把影响隔离在本行。其二，任何有损变换都要保证「变换用的参数」和「逆变换用的参数」严格一致，fp16 舍入这种细节必须用「先存再读回」来消偏差。其三，编解码器与可查询索引是两种角色，接口边界要清楚，不然调用方会拿它直接查。其四，增量式、逐条自包含的编码记录（系数头跟着码走）天然可搬运、可分块、可并行，这是大规模向量管道值得借鉴的形态。其五，预处理抹掉的信息（这里是被归一化的幅度）要明确告诉调用方，否则「相似」的语义会被悄悄改变。
