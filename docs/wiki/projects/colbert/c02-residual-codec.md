---
project: colbert
feature: residual-codec
title: 残差量化编解码
page_type: feature
schema_version: 1
refs:
  - path: colbert/indexing/codecs/residual.py
    symbols: [ResidualCodec, compress, binarize, compress_into_codes, lookup_centroids, decompress, reversed_bit_map]
  - path: colbert/indexing/codecs/residual_embeddings.py
    symbols: [ResidualEmbeddings, load_chunks, load_codes, load_residuals]
---
## 一句话职责

把每个词级向量压成「最近质心 id + 位打包的残差」，并在检索时解压还原，用极小存储近似原始向量。

## 机制是什么

**ColBERTv2 的核心压缩在这里**：一个向量不再直接存 float，而是拆成两部分：

- **code**：最近的 IVF 质心 id（`int32`，一个 embedding 一个）；
- **residual**：原向量减质心的残差，经分桶后按 `nbits` 位打包（默认 `nbits=1`，即每维 1 bit）。

`ResidualCodec`（`codecs/residual.py`，276 行）同时管编码与解码；`ResidualEmbeddings`（`codecs/residual_embeddings.py`，131 行）管压缩结果的容器与分块加载。源码注释明确 `ResidualCodec.Embeddings = ResidualEmbeddings`——**codec 把容器类挂在自己身上**。

**存储收益是数量级的**：`dim=128`、`nbits=1` 时，每 embedding 从 128 个 float（512 字节）压成 4 字节 code + 16 字节 packed residual = 20 字节。`ResidualEmbeddings.__init__` 的断言写死了布局：`codes.size(0) == residuals.size(0)`、`codes.dim() == 1 and residuals.dim() == 2`、`residuals.dtype == torch.uint8`；然后 `codes.to(torch.int32)`。

## 怎么实现的

**压缩 `compress(embs)` 按 1<<18 分批**：每批搬到 GPU（half）后 `compress_into_codes` 算出 codes，再 `lookup_centroids` 查回质心，`residuals_ = batch - centroids_`，最后 `binarize` 压成位并拼回 `ResidualCodec.Embeddings(codes, residuals)`。

**`compress_into_codes` 是一次矩阵乘 + argmax**：`indices = (self.centroids @ batch.T.cuda().half()).max(dim=0).indices`（GPU）/ `.cpu().float()`（CPU），批大小 `bsize = (1 << 29) // self.centroids.size(0)`——**按质心数反推批大小，控制中间矩阵在 2^29 量级**。docstring 里的 TODO：「Fusing the kernels or otherwise avoiding materializing the entire matrix before max(dim=0) seems like it would help here a lot」。

**`binarize` 是量化核心**：

```python
residuals = torch.bucketize(residuals.float(), self.bucket_cutoffs).to(dtype=torch.uint8)
residuals = residuals.unsqueeze(-1).expand(*residuals.size(), self.nbits)
residuals = residuals >> self.arange_bits
residuals = residuals & 1
assert self.dim % 8 == 0
assert self.dim % (self.nbits * 8) == 0
```

**先把每个残差维分到 bucket，再把桶号按位拆开**，最后 `packbits`（GPU 用 C++ 扩展，CPU 用 `np.packbits`）压成字节；输出 reshape 成 `(num_embeddings, dim // 8 * nbits)`。`__init__` 里构造 `reversed_bit_map`（256 项，注释解释「因为 arange_bits 产生的位序与预期 endianness 相反」）与 `decompression_lookup_table`（`product(range(len(bucket_weights)), repeat=keys_per_byte)`，`keys_per_byte = 8 // nbits`）——**两张查表把解压变成纯查表操作**。

**解压 `decompress(compressed_embs)` 按 1<<15 分批**：GPU 上调 `ResidualCodec.decompress_residuals(residuals_, bucket_weights, reversed_bit_map, decompression_lookup_table, codes_, centroids, dim, nbits)` C++ 扩展；CPU 上走 Python 查表：`centroids_ = lookup_centroids(codes_)`、`residuals_ = reversed_bit_map[residuals_.long()]`、`decompression_lookup_table[...]`、`reshape`、`bucket_weights[...]`，最后 `centroids_.add_(residuals_)`。**GPU/CPU 两条解压路径语义一致、实现不同**。

**分块加载 `load_chunks` 支持 mmap**：若 `load_index_with_mmap=True`，断言 `len(chunk_idxs) == 1`（报错信息建议用 `colbert/utils/coalesce.py` 先合并），用 `torch.IntStorage.from_file(filename=codes_path, shared=True, size=...)` 与 `torch.ByteStorage.from_file` 直接映射，并**手工剥掉 320 字节 header**（注释「Trim the header, which is 320 bytes, or 80x 32-byte ints」）。否则逐 chunk `torch.load` 后拷入预分配的 `codes` / `residuals`，`num_embeddings += 512` 作为 stride 访问的 padding。

## 关键取舍

**源码事实：** `residual.py`（276 行）中 `compress` 批大小 `1 << 18`，`compress_into_codes` 的 `bsize = (1 << 29) // self.centroids.size(0)`，`binarize` 断言 `dim % 8 == 0` 且 `dim % (nbits * 8) == 0`，用 `reversed_bit_map` 处理 endianness；`decompress` 按 `1 << 15` 分批以「avoid large temporary buffers causing OOM」。`residual_embeddings.py`（131 行）的 mmap 分支断言单 chunk，手工剥 320 字节 header。

**架构推论：** 「code + residual 分离」让检索可以**先用质心近似打分、只对幸存者解压残差**——这是两阶段剪枝的物理基础。

**架构推论：** 「位打包 + 查表解压」是**用 CPU 上的表查找换浮点乘法**，把解压成本压到内存访问。

**架构推论：** 「批大小按 2 的幂且按质心数反推」是**控制中间矩阵显存上限**：`1<<29` 是硬预算。

**架构推论：** 「mmap 只允许单 chunk」是**把索引合并的责任交给显式工具**（`coalesce.py`），避免隐式多文件映射的复杂性。

**而有一处主核明显更强：「存储格式的兼容性与校验」。** 主核的页内元数据有 CRC（`common/crc.c`）与明确的字节序约定（页内小端、索引 key 大端）；ColBERT 的 mmap 路径靠「剥掉 320 字节 header」这种硬编码偏移，**没有版本/CRC 校验**——格式一变就会静默读错。

对 agent 工程最直接的价值有五条。其一，**「压缩要服务检索流程」**：code 用于粗排、residual 用于精排。其二，**「查表换计算」**：把解压变成内存访问。其三，**「批大小按硬件预算反推」**：`2^29` 硬上限。其四，**「格式 magic 数字要集中定义」**：320 字节 header 不该散落。其五，**「存储要有版本与校验」**：别靠硬编码偏移。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/indexing/codecs/residual.py` | `ResidualCodec` | 压缩/解压编解码器（276 行） |
| `colbert/indexing/codecs/residual.py` | `compress_into_codes` / `lookup_centroids` | 质心最近邻与查表 |
| `colbert/indexing/codecs/residual.py` | `binarize` / `reversed_bit_map` | 残差分桶与位打包 |
| `colbert/indexing/codecs/residual.py` | `decompress` | GPU C++ 扩展 / CPU 查表解压 |
| `colbert/indexing/codecs/residual_embeddings.py` | `ResidualEmbeddings` / `load_chunks` | 压缩结果容器与 mmap 分块加载 |

## 参考

- [ColBERTv2 论文（arXiv:2112.09118）](https://arxiv.org/abs/2112.09118)
- [ColBERT 源码：colbert/indexing/codecs/residual.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/indexing/codecs/residual.py)
- [NumPy np.packbits 文档](https://numpy.org/doc/stable/reference/generated/numpy.packbits.html)

## 与主核 / AI 的关系

**ColBERT 的残差量化与主核（多模态数据库内核 `engine/db/`）在「如何在有限存储里保留足够信息」这个问题上同构**：ColBERT 用 code + 位打包残差；主核用页面槽位 + 变长偏移、TOAST 与大字段压缩。

**其一，code + residual 对应主核的索引键 + 堆表行。** 质心 id 是紧凑「键」，残差是「细节数据」；主核 B+tree 叶子存 `(key, RID)`，行数据在堆表——**粗定位与细内容分离**。

**其二，位打包对应主核的页面紧凑布局。** `dim//8*nbits` 字节/向量，像主核 4096 字节定长页里塞变长记录——**存储密度优先**。

**其三，查表解压对应主核的字节序编码。** `reversed_bit_map` 与 `decompression_lookup_table` 把解压变成确定性映射，像主核把 key 编成「字节序=数值序」——**编码决定比较/解码语义**。

**其四，mmap 单 chunk 对应主核的显式工具边界。** 要求先用 `coalesce.py` 合并，像主核用明确的工具（`VACUUM FULL`）重组存储——**隐式复杂操作要显式化**。

**其五，分批控制 OOM 对应主核的 buffer pool 逐出。** `1<<15` 分批解压，像主核 buffer pool 按页逐出——**内存有限时分块处理**。

**但有一处主核明显更强：「存储格式要有校验与版本」。** 主核有 `common/crc.c` 的页校验与明确字节序约定；ColBERT 的 mmap 靠硬编码「剥掉 320 字节 header」，**没有 CRC 或版本标记**——格式变更会静默读错。

对 agent 工程最直接的价值有五条。其一，**「压缩服务检索流程」**：粗排用 code、精排用 residual。其二，**「查表换计算」**：解压变内存访问。其三，**「批量按硬件预算反推」**：`2^29` 上限。其四，**「格式常量集中定义」**：320 字节 header 别散落。其五，**「存储加版本与校验」**：别靠硬编码偏移。
