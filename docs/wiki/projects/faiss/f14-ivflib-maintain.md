---
project: faiss
feature: ivflib-maintain
title: IVFlib 维护：列表合并、分裂与重分配的原语
page_type: feature
schema_version: 2
refs:
  - path: faiss/IVFlib.h
    symbols: [check_compatible_for_merge, extract_index_ivf, try_extract_index_ivf, merge_into, search_centroid, search_and_return_centroids, SlidingIndexWindow, get_invlist_range, set_invlist_range]
  - path: faiss/IVFlib.cpp
    symbols: [check_compatible_for_merge, try_extract_index_ivf, merge_into, search_centroid, search_and_return_centroids, SlidingIndexWindow, shift_and_add, get_invlist_range, set_invlist_range]
  - path: faiss/IndexIVF.cpp
    symbols: [check_compatible_for_merge, merge_from, check_compatible_for_merge_expensive_check, replace_invlists]
  - path: faiss/invlists/InvertedLists.cpp
    symbols: [merge_from, permute_invlists, add_entries, resize]
  - path: contrib/clustering.py
    symbols: [reassign_centroids, kmeans, imbalance_factor]
  - path: contrib/ivf_tools.py
    symbols: [replace_ivf_quantizer, permute_invlists, sort_invlists_by_size]
---

# IVFlib 维护：列表合并、分裂与重分配的原语

## 先讲个场景

你半年前用 `IVF4096,Flat` 建了一个库，当时训练集是 20 万条。`nlist = 4096` 是按「每条约 50 条样本」选的。半年后库涨到 2000 万条，你打开 `get_invlist_sizes` 一看，发现最热的桶有 40 万条，最冷的桶只有 12 条——`imbalance_factor` 已经高到 `nprobe = 8` 根本兜不住：真近邻常落在没被探查的冷桶里。

你想做三件事。第一，把那几个只有十几条的冷桶合并掉，省下中心表与桶元数据。第二，把那个 40 万条的热桶拆成四个，让扫描量降下来。第三，干脆把 `nlist` 从 4096 提到 16384，给未来两年留余量。

然后你发现一件尴尬的事：faiss 里没有一个叫 `merge_lists` 或 `split_lists` 的 API。`faiss/IVFlib.h` 里能找到的是 `merge_into`、`get_invlist_range`、`set_invlist_range`、`permute_invlists`、`check_compatible_for_merge` 这一组函数；`contrib/clustering.py` 里有一个 `reassign_centroids`，但它是 k-means 训练时拯救空簇用的，不是给已建好的库做在线维护的。也就是说，**faiss 给的是原语，不是「一键重组」**：合并两个小列表要自己取出两段、重训中心、把新列表集合写回一个更窄的区间；分裂要自己生成更多中心、重新编码；全量重分配要自己建新索引骨架、把旧数据按新分配喂进去。

这一页就把这些原语逐条拆开：`merge_into` 的兼容性检查为什么这么严，`get_invlist_range` / `set_invlist_range` 为什么只搬桶不搬中心，`permute_invlists` 为什么必须同时改量化器，`SlidingIndexWindow` 怎样用 `shift_and_add` 做 FIFO 换片，以及为什么「不重建索引」这句话在意义上的边界在哪里。

## 一句话职责

`faiss::ivflib` 是一组围绕 `IndexIVF` 的维护工具：用 `extract_index_ivf` 从包装索引里掏出 `IndexIVF`，用 `check_compatible_for_merge` 判定两个索引能否合并，用 `merge_into` 把一索引的倒排列表搬进另一索引并清空源，用 `get_invlist_range` / `set_invlist_range` 按编号区间搬运桶，用 `permute_invlists` 同步置换中心与桶，用 `SlidingIndexWindow` 维护一个滑动的索引窗口。它不改变量化器训练方式，只改变「中心编号 ↔ 倒排列表」这组映射的排布。

## 机制是什么

### IVF 维护的本质是改两张表的对应关系

一个 `IndexIVF` 里跟「桶」有关的东西只有两处：粗量化器里 `nlist` 个中心，以及 `invlists` 里 `nlist` 条列表。第 `i` 条列表装的是被分到第 `i` 个中心的向量码与 id。所谓「列表维护」，无论叫合并、分裂还是重分配，落到数据结构上都只有三件事：改中心表、改列表集合、把每条向量按新中心重新编码。faiss 的原语各自只做其中一部分，组合方式留给调用方。

`merge_into` 是最接近「一键」的一个，但它合并的是**两个结构完全相同的索引**，不是两个列表。它先 `check_compatible_for_merge(index0, index1)`，再用 `extract_index_ivf` 掏出两个 `IndexIVF`，然后调 `ivf0->merge_from(*ivf1, shift_ids ? ivf0->ntotal : 0)`。`add_id` 这个参数决定源 id 要不要整体平移：`shift_ids = true` 时用目标索引当前的 `ntotal` 做偏移，避免两个索引里相同的本地编号撞车；`false` 时原样搬运。最后它把外层索引的 `ntotal` 也同步一遍，因为被包装的 `IndexPreTransform` 自己有一份计数。

### 兼容性检查为什么逐层剥、逐项比

`check_compatible_for_merge` 的第一步是动态转型 `IndexPreTransform`：如果目标带预处理链，源也必须带，且 `chain.size()` 相等、每个 `typeid` 逐个相同——因为预处理改变了向量空间，一条 PCA 链和一条归一化链即使维度相同也不能合并。剥掉包装后，再比 `typeid(index0) == typeid(index1)`、`d`、`metric_type`。如果两者都是 `IndexIVF`，还要往下调 `IndexIVF::check_compatible_for_merge`。

后者查得更细：`d`、`nlist`、双方的 `quantizer->ntotal`、`code_size`、双方 `typeid`，并且要求 `direct_map.no()` 都为真——`DirectMap` 开着时合并没实现，直接抛「merge direct_map not implemented」。还有一个全局开关 `check_compatible_for_merge_expensive_check`，默认为 `true`：打开时它逐中心 `quantizer->reconstruct(i, ...)` 比较两边中心向量是否逐位相等，不相等就抛「coarse quantizers should be the same」。这解释了为什么两个分别训练、恰好 `nlist` 相同的索引合不到一起——**中心表必须真的一样**，而不只是形状一样。

### 提取函数递归穿过五种包装

`try_extract_index_ivf` 是一个递归剥离器：命中 `IndexIVF` 直接返回；否则依次尝试 `IndexPreTransform`、`IndexIDMap`、`IndexIDMap2`、`IndexIVFIndependentQuantizer`、`IndexRefine`，对它们各自的子索引（`index`、`index_ivf`、`base_index`）递归。任何一层都不是这些类型就返回 `nullptr`。`extract_index_ivf` 只是在它外面包了一句 `FAISS_THROW_IF_NOT(ivf)`，把「找不到」变成异常。这份名单就是 IVFlib 支持的包装拓扑——新写的包装类若不在名单里，`merge_into` 会抛错，哪怕它内部确实含一个 IVF。

### 列表区间搬运不碰中心

`get_invlist_range(index, i0, i1)` 先 `extract_index_ivf` 拿到 `IndexIVF`，校验 `0 <= i0 <= i1 <= nlist`，然后 `new ArrayInvertedLists(i1 - i0, src->code_size)`，逐条 `add_entries(i - i0, ...)` 复制 id 与码。注意新桶编号被重映射成从 0 开始，所以返回的对象不能直接塞回原索引的同一区间——`set_invlist_range` 会再做一次偏移写回。这个「取出→序列化→搬到另一台机器→写回」的用途在 `tests/test_transfer_invlists.py` 里有完整例子：源索引分三段导出 `write_InvertedLists` / `read_InvertedLists`，目标索引逐段 `set_invlist_range`，最后搜索结果与源逐位相等。

`set_invlist_range` 的校验更严：除了区间合法，还要求 `src->nlist == i1 - i0` 且 `src->code_size` 与原索引一致。所以要把两个各 1 条的列表「合并」成 1 条，调用方必须自己造出一个 `nlist = 1`、码长相同的新 `ArrayInvertedLists`——**IVFlib 不会替你重新聚类，也不会替你重编码**。这正是「合并不是简单拼接」的出处：真正决定新中心在哪的是你调用的聚类器，IVFlib 只负责把结果装回去。

### 全量重分配的三种层次

faiss 里「重分配」有三个不同层次的机制，别混为一谈。最轻的是 `contrib/ivf_tools.py` 的 `permute_invlists`：它要求 `perm[new_index] = old_index` 是一个合法置换，调用 `quantizer.permute_entries(perm)` 改中心顺序，再 `invlists.permute_invlists(perm)` 改桶顺序，两处必须同步，否则第 `i` 条列表就装错中心了。`sort_invlists_by_size` 就是它的一个用法：按桶长排序后重排，让热桶编号靠前。这一层不改中心坐标，只换编号。

中间一层是 `replace_ivf_quantizer`：它把粗量化器换成新对象。若新量化器 `ntotal == 0`，它先从旧量化器 `reconstruct_n` 出全部中心，`train` 再 `add`；否则断言 `ntotal == nlist`。随后它把旧对象的 `own_fields` 关掉、转移到新对象，并把新量化器记进 `referenced_objects`。这一层能换「中心怎么算距离」（比如从 flat 换成 HNSW 粗量化器），但不能改 `nlist`。

最重的一层是改 `nlist`。这件事在 faiss 里没有原地 API：`IndexIVF.nlist` 与量化器中心数、`invlists.nlist` 三处必须同时变，而 `replace_invlists` 只校验新桶后端 `il->nlist == nlist`，不会替你造新桶。实际做法只能是新建一个目标 `nlist` 的索引、`train` 出新中心，再用 `contrib/ivf_tools.py` 的 `add_preassigned` 把旧向量按新分配喂回 `add_core`——**不重喂原始数据做不到，但不必重新采集数据**。

### 滑动窗口是另一种「维护」

`SlidingIndexWindow` 解决的是流式场景：索引里始终只保留最近 N 个时间片。构造时它要求底层桶后端是 `ArrayInvertedLists`，记下 `nlist` 与 `sizes[nlist][n_slice]`——每片在每个桶里贡献了多少条。`step(sub_index, remove_oldest)` 有四个分支：既加新片又删旧片时，对每个桶调 `shift_and_add`，先把最旧片的条目 `memmove` 掉，再把新片 `memcpy` 到尾部；只加不删时直接追加并 `n_slice++`；只删不加时 `remove_from_begin` 并 `n_slice--`；两者都不做则抛「nothing to do???」。每一步都同步 `index_ivf->ntotal` 与外层 `index->ntotal`。它不做任何重聚类，纯粹是数组级的 FIFO——所以它要求所有片共享同一套中心。

<figure class="wiki-viz" data-viz="faiss-ivflib-merge-steps" data-kind="step-machine" data-title="合并两个小列表：取区间、重训中心、置换、回写、重编码的推进过程"></figure>

## 数据结构长什么样

### `ivflib` 命名空间里的函数清单

`faiss/IVFlib.h` 把函数收在 `namespace ivflib` 里，开头注释写明「大多数函数既作用于 `IndexIVF`，也作用于嵌在 `IndexPreTransform` 里的 `IndexIVF`」。分组如下：

| 组 | 函数 | 作用 |
|---|---|---|
| 兼容性 | `check_compatible_for_merge` | 剥包装、比类型与维度、下钻到 IVF 内部检查 |
| 提取 | `extract_index_ivf` / `try_extract_index_ivf` | 递归穿过五种包装找 `IndexIVF` |
| 合并 | `merge_into` | 调 `IndexIVF::merge_from`，可选 id 平移 |
| 归属查询 | `search_centroid`、`search_and_return_centroids` | 返回向量 belonged 的桶号，后者把内部编号换回真实 id |
| 窗口 | `SlidingIndexWindow`、`step` | 按时间片 FIFO 替换桶内容 |
| 区间搬运 | `get_invlist_range`、`set_invlist_range` | 按 `[i0, i1)` 导出/导入桶 |
| 搜索包装 | `search_with_parameters`、`range_search_with_parameters`、`search_with_distance_to_code` | 按次传 IVF 参数并回报计算量 |
| 分片 | `shard_ivf_index_centroids`、`DefaultShardingFunction` | 按哈希把中心写到多个索引文件 |

### `merge_into` 的 id 平移语义

```cpp
void merge_into(Index* index0, Index* index1, bool shift_ids) {
    check_compatible_for_merge(index0, index1);
    IndexIVF* ivf0 = extract_index_ivf(index0);
    IndexIVF* ivf1 = extract_index_ivf(index1);
    ivf0->merge_from(*ivf1, shift_ids ? ivf0->ntotal : 0);
    index0->ntotal = ivf0->ntotal;
    index1->ntotal = ivf1->ntotal;
}
```

`shift_ids` 传 `true` 时，偏移量是**合并前**的 `ivf0->ntotal`——因为 `merge_from` 是先把 id 写完再改这个计数。传 `false` 时偏移为零，两个索引里各自的第 0 号向量会撞成同一个 id。`merge_from` 内部先 `check_compatible_for_merge`，再 `invlists->merge_from(other->invlists, add_id)`，最后 `ntotal += other->ntotal; other->ntotal = 0`——**源索引被就地清空，不是复制**。这一点在调用前必须确认：合并完 `index1` 还挂着原来的桶对象，只是每条列表都被 `resize(i, 0)` 清成了空。

### `InvertedLists::merge_from` 的逐桶搬运

```cpp
void InvertedLists::merge_from(InvertedLists* oivf, size_t add_id) {
#pragma omp parallel for
    for (idx_t i = 0; i < (idx_t)nlist; i++) {
        size_t list_size = oivf->list_size(i);
        ScopedIds ids(oivf, i);
        if (add_id == 0) {
            add_entries(i, list_size, ids.get(), ScopedCodes(oivf, i).get());
        } else {
            std::vector<idx_t> new_ids(list_size);
            for (size_t j = 0; j < list_size; j++) new_ids[j] = ids[j] + add_id;
            add_entries(i, list_size, new_ids.data(), ScopedCodes(oivf, i).get());
        }
        oivf->resize(i, 0);
    }
}
```

`ScopedIds` 与 `ScopedCodes` 是 RAII 视图，屏蔽了不同桶后端（内存数组、mmap、分层组合）取指针的差异。搬运是**按桶号一一对应**的：源的第 `i` 条列表直接追加到目标的第 `i` 条列表，不做任何重新分配。这正是兼容性检查要求中心表逐位相等的原因——若中心不同，同样编号的桶装的就不是同一类向量，合并后查询必然错。

### `get_invlist_range` 的编号重映射

导出的 `ArrayInvertedLists` 有 `nlist = i1 - i0`，第 `i` 条桶来自原索引第 `i0 + i` 条。因此 `set_invlist_range(index, i0, i1, src)` 里有个 `add_entries(i0 + i, ...)` 式的偏移写回，而不是直接覆盖前 `i1 - i0` 条。这个重映射让导出的桶对象可以独立序列化、在不同进程间传输，代价是调用方必须记住目标区间才能装回去。

### `SlidingIndexWindow::sizes` 的二维账本

`sizes` 是 `std::vector<std::vector<size_t>>`，外层长度 `nlist`，内层长度 `n_slice`。`sizes[i][j]` 是第 `j` 个时间片在第 `i` 个桶里的条目数。`step` 删旧片时用 `sizesi[0]` 决定 `memmove` 掉多少条，随后把后面各片记账整体前移一格：`sizesi[j] = sizesi[j+1] - amount_to_remove`，末位写回当前桶长。这份账本让「删最旧片」不需要扫描桶内容去数——`amount_to_remove` 直接可读。

### 重分配相关的 contrib 符号

| 符号 | 位置 | 在维护里的角色 |
|---|---|---|
| `imbalance_factor` | `contrib/clustering.py` | 量化桶长分布的不均衡度，用来决定要不要维护 |
| `reassign_centroids` | `contrib/clustering.py` | 训练期把塌缩成空簇的中心按 `1/1024` 微扰拆成两个 |
| `kmeans` | `contrib/clustering.py` | 纯 Python k-means，`reassign_centroids` 在每轮后被调用 |
| `replace_ivf_quantizer` | `contrib/ivf_tools.py` | 换粗量化器对象，不换 `nlist` |
| `permute_invlists` | `contrib/ivf_tools.py` | 中心置换与桶置换成对执行 |
| `sort_invlists_by_size` | `contrib/ivf_tools.py` | 用 `permute_invlists` 把热桶排到前面 |
| `add_preassigned` | `contrib/ivf_tools.py` | 按给定分配号调 `add_core`，用于重建时回填 |

<figure class="wiki-viz" data-viz="faiss-ivflib-split-segments" data-kind="array-segments" data-title="分裂前后倒排分段边界：一个桶切成两个、边界处编号整体搬移"></figure>

## 怎么实现的

### 第一步：先判定两个索引能不能合并

`ivflib::check_compatible_for_merge` 用 `dynamic_cast<const IndexPreTransform*>` 探包装。若两边都带变换链，逐项比 `typeid`；若只有一边带，抛「both indexes should be pretransforms」。剥完包装后比 `typeid`、`d`、`metric_type`，再对 IVF 下钻。下钻那一步的 `FAISS_THROW_IF_NOT_MSG` 带文案，排障时能直接看出是 `nlist` 不同、`code_size` 不同、中心数不同、`direct_map` 开着，还是中心向量不同。**这些检查全在合并前完成**，没有「边搬边发现不兼容」的中间态。

### 第二步：`merge_into` 只做转发与计数同步

它自己不碰桶，三次调用完成全部工作：检查、提取、转发。提取函数支持五种包装，所以一个 `IndexPreTransform(IndexIDMap(IndexIVF))` 也能被合并——但外层 `ntotal` 必须手动同步，因为 `IndexIVF::merge_from` 只改它自己那个 `ntotal`。这就是 `index0->ntotal = ivf0->ntotal` 两行的来由。

### 第三步：底层逐桶搬运并清空源

`InvertedLists::merge_from` 用 OpenMP 按桶并行。`add_id` 为零走零拷贝路径：直接把 `ScopedCodes(oivf, i).get()` 交给 `add_entries`。非零时逐条构造 `new_ids`，码不变、id 平移。循环末尾的 `oivf->resize(i, 0)` 是源被清空的时刻——所以 `merge_into` 语义是「移动」而不是「复制」。

### 第四步：区间导出与导入

`get_invlist_range` 先校验区间，然后 `new ArrayInvertedLists(i1 - i0, src->code_size)`，逐桶复制。`set_invlist_range` 校验 `src->nlist == i1 - i0` 与码长，再写回目标区间。这两函数**不更新 `ntotal`**——导出是只读拷贝，导入只替换桶内容；调用方若替换了不同长度的桶，需要自己修正计数。

### 第五步：置换中心与桶必须成对

`contrib/ivf_tools.py` 的 `permute_invlists` 先 `quantizer.permute_entries(perm)`，再 `invlists.permute_invlists(perm)`。`perm` 满足 `old_index = perm[new_index]`，且用 `np.bincount` 校验它是个真置换。任何一处漏改，第 `i` 条列表就会对应到第 `perm[i]` 个中心——查询结果会系统性偏移。这一层的代价是 O(nlist) 的中心重排加 O(总条目数) 的桶重排，但它不需要重编码：码没变，只是编号换了。

### 第六步：换量化器不换结构

`replace_ivf_quantizer` 处理所有权：新量化器为空时从旧量化器 `reconstruct_n()` 出全部中心，先 `train` 再 `add`；非空时直接断言 `ntotal == index_ivf.nlist`。接着它把 `own_fields` 从旧对象转给新对象，并把新对象塞进 `referenced_objects` 防止 SWIG 层提前回收。这个函数改的是「中心如何算距离」（例如换成 HNSW 粗量化器加速 `quantizer->search`），中心坐标本身不变。

### 第七步：真正改 `nlist` 要重建骨架

`IndexIVF` 的 `nlist` 同时是量化器中心数、`invlists.nlist`、搜索时中心表的长度。`replace_invlists` 只校验新桶后端 `il->nlist == nlist`，不会帮你改 `nlist`。所以扩容必须新建索引，`train` 出新中心，再用 `add_preassigned` 把旧向量按新分配回填。这一步要重编码（PQ/SQ 码本来依赖 `nlist` 与 `by_residual`），但**不需要重新采集数据**。

### 第八步：训练期的空簇重分配是另一回事

`contrib/clustering.py` 的 `reassign_centroids` 在每轮 k-means 后找 `hassign == 0` 的空中心，按 `hassign - 1` 作为概率挑出要拆的非空中心，用 `fac[::2] += 1/1024`、`fac[1::2] -= 1/1024` 把它微扰成两个，并把样本数对半分。它只在 `kmeans` 训练循环里生效，不接触已入库的 `invlists`。把它当成「库变大后的列表合并」是误读。

### 第九步：滑动窗口用 `shift_and_add` 换片

`shift_and_add` 是模板函数，对 `std::vector<T>` 与 `MaybeOwnedVector<T>` 各有一份。它先 `memmove` 掉旧片占用的前缀，再 `resize` 到新长度，最后 `memcpy` 新片进尾部。`step` 里对每个桶执行同一套动作，同时按新片长度更新 `ntotal`。四个分支共用一个收尾：`index->ntotal = index_ivf->ntotal`，保证外层计数不漂。

<figure class="wiki-viz" data-viz="faiss-ivflib-maintain-fork" data-kind="flow-chart" data-title="列表大小判定分叉：过小合并、过大分裂、中间不动三条维护出口"></figure>

## 一次操作里数据怎么变

拿一个 `IVF4,Flat`、`d = 8` 的小索引看两次维护。初始 4 个中心 `c0..c3`，桶长分别是 `[4, 3, 900, 5]`，`ntotal = 912`。

| 步 | 动作 | 中心数 | 桶长 | `ntotal` |
|---|---|---|---|---|
| 0 | 初始 | 4 | `[4, 3, 900, 5]` | 912 |
| 1 | 判定 0、1、3 过小，2 过大 | 4 | 不变 | 912 |
| 2 | `get_invlist_range(index, 0, 2)` 导出两桶 | 4 | 不变 | 912 |
| 3 | 对导出样本重训，得到 1 个新中心 | 4 | 不变 | 912 |
| 4 | 构造 `nlist = 1` 的 `ArrayInvertedLists` 并 `set_invlist_range(index, 0, 1, ...)` | 4 | `[6, 0, 900, 5]` | 912 |
| 5 | 把热桶 2 重训成 4 个中心并回填 | 7 | `[6, 0, 300, 300, 300, 5, 0]` | 912 |
| 6 | `permute_invlists` 按长度排序 | 7 | `[300, 300, 300, 6, 5, 0, 0]` | 912 |

几个细节值得盯住。第 2 步导出的是拷贝，原索引的桶没变；第 4 步写回区间 `[0,1)` 时，原来第 1 号桶留下的 3 条样本已经被包含在新桶里，而它自身不会被自动清空——调用方必须把 1 号桶也置空或一并纳入重排，否则会出现重复。第 5 步的「7 个中心」意味着量化器与 `invlists` 都扩容了，这一步不是 `set_invlist_range` 能做的：区间导入要求 `src->nlist == i1 - i0`，目标索引本身仍是 4 桶，装不下 4 个新桶。

第 6 步的置换不动任何码，只把桶编号和中心编号一起换位置。它必须由 `quantizer.permute_entries` 与 `invlists.permute_invlists` 成对完成；只做后者会让热桶立刻错配到冷中心的编号上。

这里还有一个容易被忽略的计数陷阱：`get_invlist_range` 与 `set_invlist_range` 都不碰 `ntotal`。第 2 步导出是只读拷贝，原索引一个条目没少；第 4 步写回时新桶装的是 6 条（原来 0 号桶的 4 条加 1 号桶的 3 条去重后），但索引的 `ntotal` 仍是 912——如果直接把 1 号桶也清空，真实条目数会掉到 909，与计数字面值不符。调用方必须在「合并掉一个桶」时自己把 `ntotal` 减去被丢掉的重复条目数，否则后续 `add` 的 id 平移量、`search` 的结果数都会跟着漂。这也解释了为什么 faiss 宁可只给原语也不给「一键合并」：条目数、中心数、桶数三者的一致性是调用方的责任，工具库无法替你判断去重后到底剩几条。

再对比一次 `merge_into`：两个各 4 桶、`ntotal` 为 912 与 388 的索引合并后，目标 `ntotal = 1300`，源 `ntotal = 0`，每个桶追加了源对应桶的全部条目。`shift_ids = true` 时源 id 整体加 912。整个过程没有重编码、没有重训中心——因为两索引的中心表被检查为逐位相同，码可以直接拼接。

这条对比划出了维护成本的边界：合并两个中心表相同的索引是 O(条目数) 的指针级搬运，连聚类都不用跑；而合并两个中心表不同的小桶，走的是「导出→重训→重编码→回写」的重建路径，代价高一个量级。判断该走哪条路，先看 `check_compatible_for_merge` 能不能过——能过就走 `merge_into`，过不了就说明你必须自己承担重编码。

### `search_and_return_centroids` 怎样把内部编号换回真实 id

这个函数先 `quantizer->search(n, x, nprobe, cent_dis, cent_nos)` 选出探查桶，再 `search_preassigned(..., store_pairs=true)`。结果标签此时是打包过的内部编号：用 `lo_listno(label)` 取桶号、`lo_offset(label)` 取桶内偏移，然后把 `label` 覆写成 `invlists->get_single_id(list_no, list_index)`，同时把桶号写进 `result_centroid_ids`。也就是说，**搜索默认返回的是库内部编号，不是你 add 时给的 id**——要拿到原始 id 得经过这一步解码，或者用 `IndexIDMap` 包一层。维护前后如果桶编号变过，这一步的输出也会跟着变。

## 关键取舍

**移动语义 vs 复制语义。** `merge_from` 把源桶 `resize(i, 0)` 清空，省内存、省一次深拷贝，代价是调用方不能再拿源索引做对照。想要保留源就得先 `clone_index`，而 clone 对大索引是一笔实打实的开销。

**兼容性严 vs 松。** `check_compatible_for_merge_expensive_check` 默认逐中心 `reconstruct` 比较，能挡住「nlist 相同但中心不同」这类隐蔽错误，代价是 O(nlist × d) 的额外工作。关掉它只比形状，合并会成功但查询全错。

**区间搬运 vs 整体置换。** `get/set_invlist_range` 适合跨机器搬运与局部替换，`permute_invlists` 适合本地重排。前者要自己造 `ArrayInvertedLists` 并保证码长，后者要求严格置换且必须成对更新量化器。

**换量化器 vs 改 `nlist`。** `replace_ivf_quantizer` 只换对象、不动结构，便宜但能力有限；改 `nlist` 必须重建骨架并重编码，昂贵但才能真正改变容量。把这两件事混为一谈，是维护代码里最常见的错误来源。

## 边界与常见误解

**误解一：以为 faiss 有 `merge_lists` / `split_lists` 一键 API。** `faiss/IVFlib.h` 里没有这两个函数。能用的是 `merge_into`（索引级合并）、`get/set_invlist_range`（桶级搬运）与 `permute_invlists`（编号置换）；「合并两个小列表后重算中心」必须由调用方自己组合原语并负责重训与重编码。

**误解二：以为 `merge_from` 是复制。** 它在每个桶末尾调 `oivf->resize(i, 0)`，源索引被就地清空。合并完拿源索引再查会得到零结果。

**误解三：以为两个 `nlist` 相同、`d` 相同的索引就能合并。** 还要 `code_size` 相同、`quantizer->ntotal` 相同、`typeid` 相同、`direct_map` 都关闭，且默认开关打开时中心向量逐位相等；`IndexPreTransform` 的变换链类型也要逐个匹配。

**误解四：以为 `get_invlist_range` 导出的桶可以直接写回原区间。** 导出时桶编号被重映射成从 0 开始；`set_invlist_range` 会加 `i0` 偏移写回。导出对象里的编号不等于原索引里的编号。

**误解五：以为 `replace_ivf_quantizer` 能把 `nlist` 从 4096 改成 16384。** 它要求新量化器 `ntotal == nlist`，只换距离计算方式。改 `nlist` 得新建索引、重训中心、用 `add_preassigned` 回填——不重喂数据做不到，但没有「原地改一个字段」这条路。

**误解六：以为 `reassign_centroids` 是在线维护函数。** 它位于 `contrib/clustering.py`，只在 `kmeans` 训练循环里处理塌缩的空簇，用 `1/1024` 微扰拆中心，完全不接触已入库的 `invlists`。

**误解七：以为 `SlidingIndexWindow` 会重聚类。** 它只做 FIFO 数组搬移：`shift_and_add` 用 `memmove` + `memcpy`，所有片共享同一套中心。若数据分布随时间漂移，滑动窗口不会自动适应。

**误解八：以为 `search` 返回的就是 add 时的 id。** 未经 `IndexIDMap` 包装时标签是打包的内部编号；`search_and_return_centroids` 要用 `lo_listno` / `lo_offset` 拆包再 `get_single_id` 换成真实 id。维护后编号变了，这一步的语义也要重新确认。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `faiss/IVFlib.h` | `check_compatible_for_merge` | 合并前的兼容性检查声明 |
| `faiss/IVFlib.h` | `extract_index_ivf` | 递归剥离五种包装找 IVF |
| `faiss/IVFlib.h` | `merge_into` | 索引级合并入口，`shift_ids` 语义 |
| `faiss/IVFlib.h` | `SlidingIndexWindow` | 滑动窗口结构与 `sizes` 账本 |
| `faiss/IVFlib.h` | `get_invlist_range` | 按编号区间导出桶 |
| `faiss/IVFlib.h` | `set_invlist_range` | 按编号区间写回桶 |
| `faiss/IVFlib.cpp` | `merge_into` | 检查→提取→转发→同步计数的四步 |
| `faiss/IVFlib.cpp` | `try_extract_index_ivf` | 对 `IndexPreTransform` 等五种包装递归 |
| `faiss/IVFlib.cpp` | `search_centroid` | 先过变换链，再 `quantizer->assign` |
| `faiss/IVFlib.cpp` | `search_and_return_centroids` | `lo_listno` / `lo_offset` 拆包换回真实 id |
| `faiss/IVFlib.cpp` | `shift_and_add` | 滑动窗口的 `memmove` + `memcpy` 换片 |
| `faiss/IndexIVF.cpp` | `check_compatible_for_merge` | 下钻检查：`nlist`、`code_size`、`direct_map`、中心逐位比 |
| `faiss/IndexIVF.cpp` | `check_compatible_for_merge_expensive_check` | 默认打开的逐中心 reconstruct 校验开关 |
| `faiss/IndexIVF.cpp` | `merge_from` | 转发到 `invlists->merge_from`，累加计数并清空源 |
| `faiss/IndexIVF.cpp` | `replace_invlists` | 替换桶后端，校验 `nlist` 与 `code_size` |
| `faiss/invlists/InvertedLists.cpp` | `merge_from` | 逐桶 OpenMP 搬运，`ScopedIds` / `ScopedCodes` |
| `faiss/invlists/InvertedLists.cpp` | `permute_invlists` | 数组化桶数组的置换实现 |
| `faiss/invlists/InvertedLists.cpp` | `resize` | 清空源桶的实际动作 |
| `contrib/clustering.py` | `reassign_centroids` | 训练期空簇微扰拆分 |
| `contrib/clustering.py` | `imbalance_factor` | 桶长不均衡度的度量 |
| `contrib/ivf_tools.py` | `replace_ivf_quantizer` | 换粗量化器、处理 `own_fields` |
| `contrib/ivf_tools.py` | `permute_invlists` | 中心与桶成对置换 |
| `contrib/ivf_tools.py` | `add_preassigned` | 按分配号调 `add_core` 回填 |

## 参考

- [faiss 官方仓库](https://github.com/facebookresearch/faiss)：`IVFlib.h` / `IVFlib.cpp`、`IndexIVF::merge_from`、`InvertedLists::merge_from` 的出处。
- [faiss contrib 工具集](https://github.com/facebookresearch/faiss/tree/main/faiss/contrib)：`ivf_tools.py` 与 `clustering.py` 的 `replace_ivf_quantizer`、`permute_invlists`、`reassign_centroids`。
- [faiss wiki: FAQ 与 IVF 调参](https://github.com/facebookresearch/faiss/wiki/Faq)：`nlist`、`nprobe` 与桶长分布的关系。
- [faiss C++ API 文档](https://faiss.ai/cpp_api/struct/structfaiss_1_1Index.html)：`merge_from` / `check_compatible_for_merge` 的接口约定。

## 与主核 / AI 的关系

主核的索引被明确当作派生结构：数据变了就 `reindex`，不写索引日志。IVFlib 走的是另一条路——它保留码、只改编号与中心，把「维护」变成一组可组合的原语。对 AI 工程，五条启示：

1. **工具库给原语，策略留给调用方。** IVFlib 不替你决定何时合并、合并到几个中心；把策略写进工具库会固化假设，把原语暴露出来则能适配不同分布。
2. **兼容性检查要在动手前做完。** `check_compatible_for_merge` 先检查再搬，且逐位比中心。任何「边改边发现不兼容」的设计都会留下半更新状态。
3. **移动语义要写进名字或文档。** `merge_from` 清空源这件事不看注释很容易踩；API 语义里「谁还拥有数据」必须显式。
4. **成对更新的两处状态必须一起换。** 中心编号与桶编号、`own_fields` 与 `referenced_objects` 都是成对状态；只改一半会产生静默错误，比抛异常更难查。
5. **重编码与重排要分清代价。** `permute_invlists` 只换编号，`add_preassigned` 才重编码。给 agent 设计索引维护能力时，把这两档成本分开暴露，才能让它在大库上做出可解释的选择。
