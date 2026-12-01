---
project: colbert
feature: ivf-clustering
title: IVF 聚类与质心训练
page_type: feature
schema_version: 1
refs:
  - path: colbert/indexing/collection_indexer.py
    symbols: [CollectionIndexer, setup, train, _train_kmeans, compute_faiss_kmeans, _sample_pids, num_partitions, heldout_fraction]
  - path: colbert/indexing/utils.py
    symbols: [optimize_ivf, emb2pid, ivf_lengths]
---
## 一句话职责

在建索引时采样一部分文档词向量训练 K-means 质心，按数据规模自动决定分区数，并把质心→文档倒排（IVF）写成可检索的映射。

## 机制是什么

**ColBERT 把 IVF（倒排文件）聚类放在索引期一次性完成**，而不是查询时现算。`CollectionIndexer`（`collection_indexer.py`，526 行）的 docstring 说得很直白：「Given a collection and config, encode collection into index and stores the index on the disk in chunks」。

它的 `run(shared_lists)` 是一个**四阶段流水线，阶段之间用 `distributed.barrier(self.rank)` 同步**：

1. `setup()` —— 计算并保存整库的 `plan.json`；
2. `train(shared_lists)` —— 从采样 passage 训练质心（只有 `rank == 0` 做）；
3. `index()` —— 把全部 passage 编码成残差并按 chunk 落盘；
4. `finalize()` —— 生成 metadata 与质心→passage 的倒排映射。

**`setup` 自动决定分区数**：`num_partitions = int(2 ** np.floor(np.log2(16 * np.sqrt(num_embeddings_est))))`——**按估计的总 embedding 数开方再乘 16，向下取到 2 的幂**。`num_embeddings_est = num_passages * avg_doclen_est`，而 `avg_doclen_est` 来自采样。

**采样策略写在 `_sample_pids` 的注释里**：「< 100k: 100%, < 1M: 15%, < 10M: 7%, < 100M: 3%, > 100M: 1%」，并注明「15% still means at least 100k」，公式是 `max(100% * min(total, 100k), 15% * min(total, 1M), ...)`。代码用 `typical_doclen = 120` 保持采样与实际 `doc_maxlen` 无关，`sampled_pids = 16 * np.sqrt(typical_doclen * num_passages)`，再 `min(1 + int(...), num_passages)` 后 `random.sample`。

## 怎么实现的

**采样向量先分布式汇总。** `_sample_embeddings` 用 `self.collection.enumerate(rank=self.rank)` 取本地采样的 passage，经 `self.encoder.encode_passages(local_sample)` 得到 `local_sample_embs` 与 doclens。然后通过 `torch.distributed.all_reduce` 汇总 `num_sample_embs`、`avg_doclen_est`、`nonzero_ranks`（只统计有本地样本的 rank），最后 `avg_doclen_est = avg_doclen_est.item() / nonzero_ranks.item()`。本地采样向量以 `torch.save(local_sample_embs.half(), f'sample.{rank}.pt')` 落盘。

**训练质心是 rank 0 专属。** `train` 开头 `if self.rank > 0: return`。`_concatenate_and_split_sample` 遍历所有 rank 的 `sample.{r}.pt`（读后 `os.remove` 删除），拼进 `torch.empty(num_sample_embs, dim, dtype=torch.float16)`，打乱后切出 5% heldout——`heldout_fraction = 0.05`，`heldout_size = int(min(heldout_fraction * sample.size(0), 50_000))`。

**`_train_kmeans(sample, shared_lists)`** 组装 `args_ = [dim, num_partitions, kmeans_niters]`，默认直接 `compute_faiss_kmeans(*args_ + [[[sample]]])`（`do_fork_for_faiss = False`，注释说设为 True 可以用一次额外拷贝换 faiss GPU-0 显存释放）。`compute_faiss_kmeans` 里 `faiss.Kmeans(dim, num_partitions, niter=kmeans_niters, gpu=use_gpu, verbose=True, seed=123)`——**固定随机种子 123**，训练后质心经 `torch.nn.functional.normalize(centroids, dim=-1)` 归一化，GPU 上半精度、CPU 上全精度。

**量化参数从 heldout 学出来。** `_compute_avg_residual` 先用「只有 centroids、没有残差表」的 `ResidualCodec` 把 heldout 压成 codes 再查回质心，算 `heldout_avg_residual = heldout - reconstruct`，逐维取绝对值均值得到 `avg_residual`。再用 `2 ** nbits` 个分位点切 `bucket_cutoffs` / `bucket_weights`（注释 `EVENTAULLY: Compare the above with non-heldout sample` 承认这是近似）。最后 `ResidualCodec(...)` 打包这些参数，`self.saver.save_codec(codec)` 写 `centroids.pt` / `avg_residual.pt` / `buckets.pt`。

**IVF 在 finalize 里构造。** `_build_ivf` 读回所有 chunk 的 codes（`ResidualCodec.Embeddings.load_codes`）按 embedding_offset 拼成一条长向量，`codes = codes.sort()` 后 `ivf, values = codes.indices, codes.values`，`ivf_lengths = torch.bincount(values, minlength=num_partitions)`。此时 ivf 是「质心→embedding id」；`optimize_ivf` 用 `emb2pid`（按 doclens 把每个 embedding id 映射到 passage id）把它转成「质心→passage id」，对每段 `torch.unique` 去重，写 `ivf.pid.pt`。`_update_metadata` 写 `metadata.json`（`num_chunks`/`num_partitions`/`num_embeddings`/`avg_doclen`）。

## 关键取舍

**源码事实：** `collection_indexer.py`（526 行）中 `run` 用四次 `distributed.barrier(self.rank)`；`setup` 的分区公式是 `int(2 ** np.floor(np.log2(16 * np.sqrt(self.num_embeddings_est))))`；`_sample_pids` 注释列出 100%/15%/7%/3%/1% 的分档，`typical_doclen = 120`；`heldout_fraction = 0.05`、`heldout_size` 上限 50_000；`compute_faiss_kmeans` 用 `seed=123`；`_build_ivf` 里 TODO 讨论「每 250M embedding 一个小 IVF」以省内存。

**架构推论：** 「按 sqrt(N) 决定分区数」是**让倒排列表长度随数据规模次线性增长**：N 增大时质心数只按 sqrt 增长。

**架构推论：** 「采样与训练分离、rank 0 专属」是**把分布式同步点压缩到四个 barrier**：避免所有 rank 各自训练质心导致不一致。

**架构推论：** 「5% heldout 学量化参数」是**用留出集避免量化参数过拟合训练集**，代价是少 5% 的质心训练数据。

**架构推论：** 「emb2pid 把 embedding 级 IVF 转成 passage 级 IVF」是**把检索粒度对齐到返回单元**：候选生成拿到的直接是 passage id。

**而有一处主核明显更强：「索引构建的进度与状态要能查询」。** 主核有 `pg_index.indisvalid`（索引是否可用）与 `VACUUM FULL` 的进度可见性；ColBERT 的 `plan.json` / `metadata.json` 只记录静态参数，`setup` 的 `_try_load_plan` 里还留着 `TODO: Verify config matches`——**断点续建时配置是否匹配没有真正校验**。

对 agent 工程最直接的价值有五条。其一，**「分区数随数据规模自适应」**：用 sqrt 规则而非拍脑袋常数。其二，**「分布式同步点要显式」**：barrier 划分流水线阶段。其三，**「量化参数用留出集学」**：避免自拟合。其四，**「倒排粒度对齐返回单元」**：embedding → passage 的映射。其五，**「断点续建要校验配置一致性」**：`TODO: Verify config matches` 不能一直是 TODO。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `colbert/indexing/collection_indexer.py` | `CollectionIndexer` / `run` | 四阶段索引流水线（526 行） |
| `colbert/indexing/collection_indexer.py` | `setup` / `num_partitions` | 采样与分区数决策 |
| `colbert/indexing/collection_indexer.py` | `_train_kmeans` / `compute_faiss_kmeans` | faiss K-means 质心训练 |
| `colbert/indexing/collection_indexer.py` | `_sample_pids` / `heldout_fraction` | 分级采样与留出集 |
| `colbert/indexing/utils.py` | `optimize_ivf` / `emb2pid` / `ivf_lengths` | embedding→passage 倒排转换 |

## 参考

- [ColBERTv2 论文（arXiv:2112.09118）](https://arxiv.org/abs/2112.09118)
- [ColBERT 源码：colbert/indexing/collection_indexer.py](https://github.com/stanford-futuredata/ColBERT/blob/main/colbert/indexing/collection_indexer.py)
- [Faiss K-means 文档](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)

## 与主核 / AI 的关系

**ColBERT 的 IVF 聚类与主核（多模态数据库内核 `engine/db/`）在「如何为大量数据建可检索的辅助结构」这个问题上同构**：ColBERT 用 K-means 质心 + 倒排；主核用 B+tree / HNSW / BM25 段。

**其一，质心分区对应主核的 B+tree 页面分裂。** `num_partitions` 按 sqrt(N) 自适应，像主核按页容量分裂索引节点——**结构化随数据量增长**。

**其二，采样训练对应主核的统计信息收集。** `_sample_pids` 分级采样，像主核对表做 ANALYZE 采样估算分布——**用样本近似全局**。

**其三，四阶段 barrier 对应主核的 WAL 顺序约束。** `run` 里四个 `distributed.barrier` 划分阶段，像主核「任何修改先 wal_append 再改页」的横切纪律——**阶段顺序不可乱**。

**其四，IVF 对应主核的索引键→RID。** `emb2pid` 把质心→embedding 转成质心→passage，像主核 B+tree 叶子存 `(key, RID)`——**索引指向行，不存行**。

**其五，质心归一化对应主核的 key 字节序编码。** `normalize(centroids, dim=-1)` 让内积等价于余弦，像主核把 key 编成「字节序=数值序」以保证 memcmp 正确——**编码方式决定比较语义**。

**但有一处主核明显更强：「索引构建状态要可查询、配置要校验」。** 主核有 `pg_index.indisvalid` 与 catalog 记录索引是否可用；ColBERT 的 `_try_load_plan` 注释 `TODO: Verify config matches` 说明断点续建时配置是否一致还没校验，**可能用旧 plan 配新配置静默出错**。

对 agent 工程最直接的价值有五条。其一，**「分区数随规模自适应」**：sqrt 规则。其二，**「分布式同步点显式化」**：barrier 划分阶段。其三，**「留出集学量化参数」**：避免自拟合。其四，**「倒排对齐返回单元」**：embedding→passage。其五，**「续建校验配置一致性」**：别让 TODO 长期挂着。
