---
project: txtai
feature: vectors-training
title: 向量模型与训练适配
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/vectors/base.py
    symbols: [Vectors, batchtransform, dot, quantize]
  - path: src/python/txtai/pipeline/train/hftrainer.py
    symbols: [HFTrainer, peft, lora, quantization]
---
## 一句话职责

`Vectors` 把任意文本/词元模型统一成「文本 → 归一化向量」的接口，串起模型缓存、指令前缀、截断、L2 归一化、1–8 位标量量化与基于 CRC32 校验的断点续建；`HFTrainer` 则把 HuggingFace Trainer 包装成支持量化、LoRA、知识蒸馏与多任务数据整理的训练入口。

## 机制是什么

**`Vectors` 基类 docstring 极简**：`Base class for vector models. Vector models transform input content into numeric vectors.`。构造参数 `(config, scoring, models)` 中 `scoring` 是可选的词权重器、`models` 是跨 Embeddings 实例共享的模型缓存。`self.initialized = "dimensions" in config` 用来区分「配置已初始化」（带 dimensions）与原始配置；`self.qbits = max(min(quantize, 8), 1) if isinstance(quantize, int) and not isinstance(quantize, bool) else None`——**量化位数被钳制在 1–8 且排除 bool**（因为 `bool` 是 `int` 的子类），注释 `# Scalar quantization - supports 1-bit through 8-bit quantization`。

**模型缓存的 key 由「会改变加载结果的设置」构成**：`config = {"path": path, "method": self.config.get("method"), "vectors": self.config.get("vectors", {})}`，`key = json.dumps(config, sort_keys=True, default=str)`；若缓存命中直接返回 `self.models[key]`，否则 `model = self.loadmodel(path)` 并写回缓存。这使同一路径不同 method 的配置不会误共享模型。

**`vectorize()` 的 docstring 把后处理流水线写成四步**：`1. Encode data into vectors using underlying model`、`2. Truncate vectors, if necessary`、`3. Normalize vectors`、`4. Quantize vectors, if necessary`。实际 `vectorize()` 只有两行：`embeddings = self.encode(data, category)` 与 `return self.postprocess(embeddings) if embeddings is not None else embeddings`。`postprocess()` 先检查 `if embeddings.ndim != 2: raise ValueError(f"Expected 2 dimensional vectors, produced {embeddings.ndim} dimensions")`，再依次 `if self.dimensionality and self.dimensionality < embeddings.shape[1]: embeddings = self.truncate(embeddings)`、`embeddings = self.normalize(embeddings)`、`if self.qbits: embeddings = self.quantize(embeddings)`。

**`truncate()` 的注释点明了 Matryoshka 语义**：`This is only useful for models trained to store more important information in earlier dimensions such as Matryoshka Representation Learning (MRL).`，实现 `return embeddings[:, : self.dimensionality]`。`normalize()` 区分矩阵与向量：`if len(embeddings.shape) > 1: embeddings /= np.linalg.norm(embeddings, axis=1)[:, np.newaxis]` 否则 `embeddings /= np.linalg.norm(embeddings)`——原地修改以省内存。

**`quantize()` 是标量量化的完整实现**：`factor = 2 ** (self.qbits - 1)`，`scalars = embeddings * factor`，`scalars = scalars.clip(-factor, factor - 1) + factor`，`scalars = scalars.astype(np.uint8)`，`bits = np.unpackbits(scalars.reshape(-1, 1), axis=1)`，`bits = bits[:, -self.qbits :]`（注释 `# Remove unused bits (i.e. for 3-bit quantization, the leading 5 bits are removed)`），最后 `return np.packbits(bits.reshape(embeddings.shape[0], embeddings.shape[1] * self.qbits), axis=1)`。

**`dot()` 让量化向量与浮点向量共用同一打分接口**：docstring 原文 `Calculates the dot product similarity between queries and documents. This method assumes each of the inputs are normalized. Quantized vectors are scored as 1.0 - (hamming distance / total number of bits), the same as ANN search.`。实现中若 `queries.dtype == np.uint8`，则 `np.unpackbits(...).astype(np.float32) * 2 - 1` 把 bit 映射到 ±1，再 `(0.5 + np.dot(queries, data.T).astype(np.float64) / (2 * queries.shape[1])).tolist()`；否则普通 `np.dot(queries, data.T).tolist()`。

## 怎么实现的

**`batchtransform()` 处理「预计算向量」这条旁路**：先 `documents = [self.prepare(data, category) for _, data, _ in documents]`；若首项是 `np.ndarray` 则 `embeddings = np.array(documents, dtype=np.float32)` 并 `return self.postprocess(embeddings) if embeddings.ndim == 2 else embeddings`。注释写明 `# Single vectors per document get the same truncation, normalization and quantization as encoded data, so precomputed vectors are scored the same way. Other shapes are returned as-is.`——这条旁路保证用户传入预计算向量时评分口径一致。

**`prepare()` 负责指令前缀与分词**：`data = self.tokens(data)`；`category = category if category else "query"`；若 `self.instructions and category in self.instructions and isinstance(data, str)` 则 `data = f"{self.instructions[category]}{data}"`。`tokens()` 在 `self.tokenize` 且输入是 str 时 `data = Tokenizer.tokenize(data)`，若结果是 list 则 `data = " ".join(data)`。

**`index()` 是「流式落盘 + 断点续建」的枢纽**：`vectorsid = self.vectorsid() if checkpoint else None`，`vectorsid()` 用 `uuid.uuid5(uuid.NAMESPACE_DNS, json.dumps(config, sort_keys=True))` 生成确定性 UUID，选择字段为 `["path", "method", "tokenizer", "maxlength", "tokenize", "instructions", "dimensionality", "quantize"]`。`with self.spool(checkpoint, vectorsid) as output, self.checksumspool(checkpoint, vectorsid) as checksums:` 打开向量临时文件与校验和文件；按 `batchsize=500` 累积文档，凑满就 `uids, dimensions = self.batch(batch, output, checksums, recovery)`。`vectors()` 随后 `embeddings = np.memmap(buffer, dtype=dtype, shape=(len(ids), dimensions), mode="w+")` 逐批读回，并在无 checkpoint 时 `os.remove(stream)`。

**校验和设计得很细**：`checksum()` 的 docstring 解释「同一 id 在不同运行可能携带不同内容，所以只比 id 不够」，用 `zlib.crc32` 对 `[ids, data]` 的 JSON 表示取校验和（注释 `# a fast CRC32 is used in place of a cryptographic hash`），对数值 ndarray 则用 `{"dtype": x.dtype.str, "shape": x.shape, "crc32": zlib.crc32(np.ascontiguousarray(x))}` 处理非连续视图。`batch()` 里 `checksum = self.checksum(...) if recovery is not None else None`，`embeddings = recovery(checksum) if recovery else None`，`embeddings = self.vectorize(prepared, "data") if embeddings is None else embeddings`，并且**只在向量完整写入后才 `checksums.write(checksum + "\n")`**，注释 `# so a checksum is never found without a matching batch on a later recovery attempt`。`checksumspool()` 的 docstring 还说明校验和文件单独存放是为了向后兼容老 checkpoint。

**训练侧 `HFTrainer` 是 473 行的重型包装**。顶部条件导入 `peft` 与 `BitsAndBytesConfig`，缺失则 `PEFT = False`；`__call__` 中 `if (quantize or lora) and not PEFT: raise ImportError('PEFT is not available - install "pipeline" extra to enable')`。流程是 `transformers.set_seed(args.seed)` → `self.load(base, maxlength)` → 默认 pad token → `self.prepare(task, train, tokenizer, columns, maxlength, stride, prefix, merge, args)` → 并行分词 → `self.model(...)` → `self.peft(task, lora, model)` → 选 `DistillationTrainer` 或普通 `Trainer` → `trainer.train(resume_from_checkpoint=checkpoint)` → 可选 `trainer.evaluate()` → 按 `args.should_save` 保存 → `return (model.eval(), tokenizer)`。

**量化/LoRA/蒸馏三个适配点**：`quantization(quantize)` 在 `quantize is True` 时展开为 `{"load_in_4bit": True, "bnb_4bit_use_double_quant": True, "bnb_4bit_quant_type": "nf4", "bnb_4bit_compute_dtype": "bfloat16"}`，且 `quantization = quantization if torch.cuda.is_available() else None`；`peft()` 用 `prepare_model_for_kbit_training(model)` + `get_peft_model(model, config)` + `print_trainable_parameters()`；`lora()` 在 `lora is True` 时默认 `{"r": 16, "lora_alpha": 8, "target_modules": "all-linear", "lora_dropout": 0.05, "bias": "none"}`，`loratask()` 把六种任务映射到 `TaskType.CAUSAL_LM`/`FEATURE_EXTRACTION`/`QUESTION_ANS`/`SEQ_2_SEQ_LM`/`SEQ_CLS`。`DistillationTrainer.compute_loss()` 混合 hard label 交叉熵与教师 logits 的 KL 散度：`loss = (1.0 - self.alpha) * lossce + self.alpha * losskd`，其中 losskd 乘 `self.temperature**2`，默认 `distillation=(1.0, 0.5)`。

## 关键取舍

**源码事实：** `src/python/txtai/vectors/base.py`（579 行）中 `qbits` 的表达式为 `max(min(quantize, 8), 1) if isinstance(quantize, int) and not isinstance(quantize, bool) else None`；`postprocess()` 顺序为截断 → `normalize()` → `quantize()`，`normalize()` 对矩阵用 `embeddings /= np.linalg.norm(embeddings, axis=1)[:, np.newaxis]`；`truncate()` 的 docstring 引用 `Matryoshka Representation Learning (MRL)`；`dot()` 的注释原文 `Quantized vectors are scored as 1.0 - (hamming distance / total number of bits), the same as ANN search.`；`checksum()` 的 docstring 写明 `matching ids alone isn't enough, since the same id can carry different content across runs`。`src/python/txtai/pipeline/train/hftrainer.py`（473 行）中 4-bit 默认配置为 `{"load_in_4bit": True, "bnb_4bit_use_double_quant": True, "bnb_4bit_quant_type": "nf4", "bnb_4bit_compute_dtype": "bfloat16"}`，LoRA 默认 `{"r": 16, "lora_alpha": 8, "target_modules": "all-linear", "lora_dropout": 0.05, "bias": "none"}`，蒸馏损失为 `loss = (1.0 - self.alpha) * lossce + self.alpha * losskd`。

**架构推论：** 「截断→归一化→量化」的固定顺序保证预计算向量与编码向量同口径评分（`batchtransform()` 的 ndarray 旁路也走 `postprocess()`），避免「用户传向量时分数不可比」这类隐蔽 bug。

**架构推论：** 「CRC32 而非密码学哈希」明确表示校验和只做变更检测而非安全用途，并在写入顺序上保证「checksum 永不以无对应向量形式出现」——这是断点续建正确的关键不变量。

**架构推论：** 「bool 被显式排除在量化位数之外」说明作者知道 Python `bool` 是 `int` 子类这种陷阱，配置校验做在了赋值处而非使用处。

**架构推论：** 「量化 dot 用 unpackbits ×2−1 映射到 ±1」把汉明距离线性化成点积，让同一套 ANN 搜索代码同时服务浮点与量化向量；代价是量化不可逆、精度有上限。

**而有一处主核明显更强：** 主核 `engine/db/` 的向量存储是页式落盘且带 checksum：`vindex.c` 的 `vix_hdr_write` 写索引头时 `page_set_checksum(fr->data)`，`db.h` 注释明确「索引是 checkpoint 式的（不写日志）：正常关闭时自动 flush，崩溃后靠重建」，并有 `db_vec_flush` / `db_vec_reindex` / `db_vec_page_reads`。txtai 的 checkpoint 用临时文件 + CRC32，正确性依赖「先写向量再写校验和」的约定，但没有页级 checksum、没有 WAL、也没有「读了多少向量页」的观测——训练中断后的恢复只能靠文件级重放，粒度比主核的页级恢复粗得多。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/vectors/base.py` | `Vectors` | 向量模型基类（579 行） |
| `src/python/txtai/vectors/base.py` | `batchtransform` / `dot` | 批量变换与统一打分 |
| `src/python/txtai/vectors/base.py` | `quantize` / `truncate` / `normalize` | 后处理三件套 |
| `src/python/txtai/vectors/base.py` | `checksum` / `vectorsid` / `batch` | CRC32 断点续建 |
| `src/python/txtai/pipeline/train/hftrainer.py` | `HFTrainer` | HF 训练包装（473 行） |
| `src/python/txtai/pipeline/train/hftrainer.py` | `quantization` / `peft` / `lora` | 4-bit / LoRA 适配 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [HuggingFace PEFT 文档](https://huggingface.co/docs/peft/index)
- [Matryoshka Representation Learning（arXiv:2205.13147）](https://arxiv.org/abs/2205.13147)

## 与主核 / AI 的关系

txtai 的向量/训练层与主核的向量模态处理同一个对象的不同阶段：txtai 负责「模型 → 向量 → 归一化/量化 → 临时 spool」，主核负责「向量 → HNSW 索引 → 页式存储 → 恢复」。主核 `engine/db/src/modalities/vector/` 有 `hnsw.c`、`vindex.c`、`vstore.c`、`vector_am.c`，`vindex.c` 写索引头时 `page_set_checksum(fr->data)`，`db.h` 规定维度是存储身份、只能建一次，`db_vec_flush` / `db_vec_reindex` 负责落盘与重建，`db_vec_knn_exact` 作为 ANN 的对照基准。

**逐项对照：** `Vectors.quantize` 产出 uint8 位包，对应主核尚未提供的量化向量支持（主核 `db_vec_insert` 接收 `const float *vec`）；`Vectors.normalize` 的 L2 归一化对应 HNSW 用内积代替余弦的前提（`HNSW.index` 里 `metric = "ip"`）；`dot()` 的位映射打分对应主核 `db_vec_knn` / `db_vec_knn_exact` 双路径——主核用页读数证明「ANN 少读了」，txtai 没有这种对照观测；`vectorsid()` 的确定性 UUID 对应主核「维度是存储身份」的静态校验，前者哈希配置、后者直接拒绝维度不匹配；`checksum()` 的 CRC32 对应主核页级 checksum + WAL 的恢复粒度。`HFTrainer` 的量化/LoRA/蒸馏在主核没有对等物——那是训练时能力，不是数据库内核职责。

对 agent 工程最直接的五条启示。其一，**后处理顺序要固定且对所有入口一致**（编码与预计算向量都过 `postprocess`），否则评分不可比；其二，**断点续建要有「先数据后校验」的写入不变量**，并检查变更检测是否覆盖了内容而不只是 id；其三，**量化打分可转成点积**以复用同一搜索路径；其四，**配置校验要在赋值处处理语言陷阱**（bool 是 int 子类）；其五，**持久化要有页/记录级 checksum 与恢复路径**——agent 的向量库若只用文件级 checkpoint，应借鉴主核 `db_vec_flush` / `db_vec_reindex` / 页 checksum 的组合，让中断恢复有明确边界。
