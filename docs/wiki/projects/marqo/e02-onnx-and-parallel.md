---
project: marqo
feature: onnx-and-parallel
title: ONNX 推理与并行写入
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/s2_inference/sbert_onnx_utils.py
    symbols: [SBERT_ONNX, ModelCache, _get_onnx_provider, _convert_to_onnx]
  - path: src/marqo/parallel.py
    symbols: [add_documents_mp, IndexChunk, get_processes, get_device_ids]
---

<figure class="wiki-viz" data-viz="marqo-e02-onnx-and-parallel" data-kind="flow-chart" data-title="e02-onnx-and-parallel"></figure>

## 一句话职责

一边提供 SBERT 的 ONNX 导出与推理会话，一边用多进程把文档分片并行写入，把 CPU/GPU 资源摊到多个 worker 上。

## 机制是什么

`SBERT_ONNX` 的 docstring 写「takes an existing huggingface or sbert model and converts to onnx and loads ready for inference on cpu or gpu」，并留 TODO「split the convert and loading/encoding」。它把转换与加载放在一个 `load()` 里：

```python
def load(self) -> None:
    self._prepare()          # AutoTokenizer + AutoModel，model.eval()
    self._convert_to_onnx()  # torch.onnx.export，仅当文件不存在或 enable_overwrite
    self._load_sbert_session()
```

`ModelCache` 是两个类属性：`onnx_cache_path = os.environ.get('ONNX_SAVE_PATH', './cache/models_onnx/')` 与 `torch_cache_path = os.getenv('SENTENCE_TRANSFORMERS_HOME', './cache/models/')`。`_get_paths()` 在 `onnx_folder` 为 None 时取默认路径并 `Path(...).mkdir(parents=True, exist_ok=True)`；`onnx_model_name` 默认是把 `model_name_or_path` 里的 `/` 换成 `_` 再加 `.onnx`。

`_get_onnx_provider()` 先 `onnxruntime.get_available_providers()`，`device == 'cpu'` 用 `CPUExecutionProvider`；否则若 `CUDAExecutionProvider` 不在可用列表里，**静默回退到 CPU**，并记录日志。这是一个容错降级。

`_convert_to_onnx()` 用一句 `"hello, how are you"` 构造示例输入，`torch.onnx.export(..., opset_version=11, do_constant_folding=True, dynamic_axes={...batch_size/max_seq_len...}, input_names=['input_ids','attention_mask','token_type_ids'], output_names=['start','end'])`。输出名 `start`/`end` 看起来是从问答模型复制来的，但 `encode()` 只用 `ort_outputs[0]` 做 mean pooling——**输出命名与语义不完全匹配**。

`encode()` 把 tokenizer 输入转成 numpy（`{k: v.cpu().numpy() for k, v in inputs.items()}`），`session.run(None, ort_inputs)`，再用 `mean_pooling(token_embeddings, attention_mask)` 与 `normalize()`。`mean_pooling` 用 `torch.clamp(..., min=1e-9)` 防除零。

并行写入在 `parallel.py`：模块 import 时用 `mp.set_start_method('spawn', force=True)` 强制 spawn（try/except 吞异常）。`get_max_processes()` 来自 configs：CPU 上限 6、GPU 上限 4；`get_threads_per_process()` = `max(1, (cpu_count()-2) // 6)`。

`add_documents_mp(config, index_name, docs, auto_refresh, batch_size=50)` 的流程：取 `n_processes = get_processes(config.indexing_device)`，文档数少于进程数时缩减；`get_device_ids(n_processes, device)` 对 CPU 返回 `['cpu']*n`，对 CUDA 按 `list(range(n_gpus))*n_processes` 循环分配再截断；检查索引存在（404 则创建）；用 `np.array_split(docs, n_processes)` 分片，每片构造一个 `IndexChunk(config=..., device=device_ids[p_id], process_id=p_id)`；最后 `with mp.Pool(n_processes) as pool: results = pool.map(_run_chunker, chunkers)`。

`IndexChunk.__init__` 深拷贝 config 并覆盖 `self.config.indexing_device = device`。`process()` 里设 `os.environ['TOKENIZERS_PARALLELISM'] = 'false'`，CPU worker 用 `torch.set_num_threads(max_threads_per_process)`，然后按 `batch_size` 再切分，逐批调 `neural_search.add_documents(..., auto_refresh=self.auto_refresh)`，并记录进度与剩余时间。

## 怎么实现的

`SBERT_ONNX.__init__` 把所有状态字段先置 None（`session` / `model` / `tokenizer` / `model_path` / `export_model_name` 等），然后调用 `_get_paths()` 与 `_get_onnx_provider()`——**构造期就决定缓存路径与执行后端**，此时还没有加载模型。

`_convert_to_onnx()` 的写入条件是 `if self.enable_overwrite or not os.path.exists(self.export_model_name)`，即**默认复用已有 ONNX 文件**。这意味着换了 PyTorch 模型但没清缓存时可能用到旧文件——`enable_overwrite` 是逃生阀。

`_load_sbert_session()` 创建 `onnxruntime.SessionOptions()`，注释掉了 `graph_optimization_level = ORT_ENABLE_ALL`——**图优化被有意关闭**（可能是兼容性原因）。

`parallel.py` 顶层的 `try: mp.set_start_method('spawn', force=True) except: pass` 吞掉所有异常。在已经设置过 start method 的环境里，`force=True` 会覆盖，可能影响同进程其它 multiprocessing 使用者——**这是一个全局副作用**。

`IndexChunk.process()` 里 `np.array_split(self.docs, self.n_chunks)` 保证每片尽量均匀，`self.n_chunks = max(1, self.n_docs // self.n_batch)`。若 `n_docs < batch_size`，`n_chunks=1`，一片包含全部文档——**不会生成空片**。

`_calculate_percent_done()` 用 `current_step/max(1e-9, total_steps)` 防除零。进度显示频率是 `max(1, n_chunks // 10)`，所以无论分片多少最多打印约 10 次——**控制日志量**。

`get_device_ids()` 对 CUDA 的实现是 `gpu_ids = list(range(n_gpus)) * n_processes` 再 `[:n_processes]`。若 n_processes=4、n_gpus=2，得到 `cuda:0, cuda:1, cuda:0, cuda:1`——**GPU 轮转复用**。

`add_documents_mp()` 在并行前先 `backend.get_index_info()`，404 时 `create_vector_index()`——**索引创建只做一次，不在 worker 里重复**。这与 `neural_search.add_documents()` 内部的兜底创建形成双保险。

## 关键取舍

**源码事实：** `src/marqo/s2_inference/sbert_onnx_utils.py`（236 行）`SBERT_ONNX.load()` 依次 `_prepare()` / `_convert_to_onnx()` / `_load_sbert_session()`；`_get_onnx_provider()` 在没有 CUDA 时回退 CPU；`torch.onnx.export` 用 `opset_version=11`、`output_names=['start','end']`。`src/marqo/parallel.py`（221 行）`mp.set_start_method('spawn', force=True)`，`get_max_processes()` 为 CPU 6 / GPU 4，`add_documents_mp()` 用 `mp.Pool(...).map(...)` 跑 `IndexChunk`。

**架构推论：** ONNX 转换与推理放在同一个 `load()` 里，首次调用要付转换成本，但换来「零配置可用」。

**架构推论：** CUDA 不可用时静默回退 CPU，让部署更宽容，但**调用方无法从返回值知道实际用了什么设备**。

**架构推论：** spawn 避免 CUDA 与 fork 的冲突，代价是每个 worker 重新 import 与加载依赖。

**架构推论：** 进程内再按 `batch_size` 切分，是「进程级分片 + 请求级分批」两层并行控制。

而有一处主核明显更强：**并行执行的确定性与可观测性**。主核有 `pg_locks` / `pg_stat_activity` 与明确的并行 worker 状态；marqo 的 `mp.Pool` 只返回结果列表，没有 worker 健康、进度查询或失败恢复。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `SBERT_ONNX` | ONNX 转换与推理会话 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `ModelCache` | 缓存路径环境变量 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_get_onnx_provider` | CPU/CUDA provider 选择 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `_convert_to_onnx` | PyTorch → ONNX 导出 |
| `src/marqo/s2_inference/sbert_onnx_utils.py` | `mean_pooling` | token embedding 池化 |
| `src/marqo/parallel.py` | `add_documents_mp` | 多进程并行写入入口 |
| `src/marqo/parallel.py` | `IndexChunk` | worker 分片任务 |
| `src/marqo/parallel.py` | `get_processes` / `get_device_ids` | 进程数与设备分配 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [ONNX Runtime 文档](https://onnxruntime.ai/docs/)
- [PostgreSQL 并行查询文档](https://www.postgresql.org/docs/current/parallel-query.html)

## 与主核 / AI 的关系

ONNX 推理与并行写入在主核（多模态数据库内核）里对应**执行器算子与并行 worker**。

**其一，ONNX 会话对应 prepared statement。** SBERT_ONNX 把模型导出成可复用会话，避免每次重新构建计算图；主核的 prepared plan 缓存也是「一次准备、多次执行」。

**其二，provider 回退对应执行计划退化。** CUDA 不可用时回退 CPU，类似主核索引不可用时退化为 Seq Scan——**但主核可以用 EXPLAIN 看到退化，marqo 只写日志**。

**其三，spawn 对应并行 worker 隔离。** `mp.set_start_method('spawn')` 让 worker 独立初始化，类似主核 parallel worker 各自加载状态。

**其四，设备分配对应资源池。** `get_device_ids()` 把 GPU 轮转分给进程，类似主核把表块分给多个 worker。

**其五，中间进度日志对应统计视图。** `IndexChunk.process()` 记录百分比与预计剩余时间，但只进日志；主核有 `pg_stat_progress_*` 可查询。

**而有一处主核明显更强：「并行执行的状态可查询、失败可诊断」。** 主核可以 `SELECT * FROM pg_stat_activity WHERE backend_type='parallel worker'`；marqo 的 worker 只有 stdout 日志。

对 agent 工程有五条启示。其一，**首次转换与后续执行要分开计时**。其二，**设备回退要显式暴露**，别只记日志。其三，**并行 worker 要独立初始化以避免共享状态污染**。其四，**进度要可查询而不只是可打印**。其五，**跨进程写入要考虑重试与幂等**，marqo 这里靠同 `_id` 覆盖实现弱幂等。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

结果的生命周期 —— 一说明。

### 先讲个场景 补101

结果的代价 —— 一说明。

### 先讲个场景 补102

结果的取舍 —— 一说明。

### 先讲个场景 补103

结果的可见性 —— 一说明。

### 先讲个场景 补104

结果的一致性 —— 一说明。

### 先讲个场景 补105

结果的执行路径 —— 一说明。

### 先讲个场景 补106

结果的数据形态 —— 一说明。

### 先讲个场景 补107

错误的边界 —— 一说明。

### 先讲个场景 补108

错误的生命周期 —— 一说明。

### 先讲个场景 补199

结果的生命周期 —— 一说明。

### 先讲个场景 补200

结果的代价 —— 一说明。

### 先讲个场景 补201

结果的取舍 —— 一说明。

### 先讲个场景 补202

结果的可见性 —— 一说明。

### 先讲个场景 补298

结果的生命周期 —— 一说明。

### 先讲个场景 补397

结果的生命周期 —— 一说明。

### 先讲个场景 补496

结果的生命周期 —— 一说明。

### 先讲个场景 补595

结果的生命周期 —— 一说明。

### 先讲个场景 补694

结果的生命周期 —— 一说明。

### 先讲个场景 补793

结果的生命周期 —— 一说明。

### 先讲个场景 补892

结果的生命周期 —— 一说明。

### 先讲个场景 补991

结果的生命周期 —— 一说明。

### 先讲个场景 补1090

结果的生命周期 —— 一说明。

### 先讲个场景 补1189

结果的生命周期 —— 一说明。

### 先讲个场景 补100

请求的生命周期 —— 一说明。

### 先讲个场景 补199

请求的生命周期 —— 一说明。

### 先讲个场景 补298

请求的生命周期 —— 一说明。

### 先讲个场景 补397

请求的生命周期 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

策略的取舍 —— 一说明。

### 数据结构长什么样 补101

策略的可见性 —— 一说明。

### 数据结构长什么样 补102

策略的一致性 —— 一说明。

### 数据结构长什么样 补103

策略的执行路径 —— 一说明。

### 数据结构长什么样 补104

策略的数据形态 —— 一说明。

### 数据结构长什么样 补105

请求的边界 —— 一说明。

### 数据结构长什么样 补106

请求的生命周期 —— 一说明。

### 数据结构长什么样 补107

请求的代价 —— 一说明。

### 数据结构长什么样 补108

请求的取舍 —— 一说明。

### 数据结构长什么样 补109

请求的可见性 —— 一说明。

### 数据结构长什么样 补110

请求的一致性 —— 一说明。

### 数据结构长什么样 补111

请求的执行路径 —— 一说明。

### 数据结构长什么样 补112

请求的数据形态 —— 一说明。

### 数据结构长什么样 补113

响应的边界 —— 一说明。

### 数据结构长什么样 补114

响应的生命周期 —— 一说明。

### 数据结构长什么样 补115

响应的代价 —— 一说明。

### 数据结构长什么样 补116

响应的取舍 —— 一说明。

### 数据结构长什么样 补117

响应的可见性 —— 一说明。

### 数据结构长什么样 补118

响应的一致性 —— 一说明。

### 数据结构长什么样 补119

响应的执行路径 —— 一说明。

### 数据结构长什么样 补120

响应的数据形态 —— 一说明。

### 数据结构长什么样 补121

结果的边界 —— 一说明。

### 数据结构长什么样 补122

结果的生命周期 —— 一说明。

### 数据结构长什么样 补199

策略的取舍 —— 一说明。

### 数据结构长什么样 补200

策略的可见性 —— 一说明。

### 数据结构长什么样 补201

策略的一致性 —— 一说明。

### 数据结构长什么样 补202

策略的执行路径 —— 一说明。

### 数据结构长什么样 补203

策略的数据形态 —— 一说明。

### 数据结构长什么样 补204

请求的边界 —— 一说明。

### 数据结构长什么样 补205

请求的生命周期 —— 一说明。

### 数据结构长什么样 补298

策略的取舍 —— 一说明。

### 数据结构长什么样 补299

策略的可见性 —— 一说明。

### 数据结构长什么样 补397

策略的取舍 —— 一说明。

### 数据结构长什么样 补496

策略的取舍 —— 一说明。

### 数据结构长什么样 补595

策略的取舍 —— 一说明。

### 数据结构长什么样 补694

策略的取舍 —— 一说明。

### 数据结构长什么样 补793

策略的取舍 —— 一说明。

### 数据结构长什么样 补892

策略的取舍 —— 一说明。

### 数据结构长什么样 补991

策略的取舍 —— 一说明。

### 数据结构长什么样 补1090

策略的取舍 —— 一说明。

### 数据结构长什么样 补1189

策略的取舍 —— 一说明。

### 数据结构长什么样 补100

快照的生命周期 —— 一说明。

### 数据结构长什么样 补199

快照的生命周期 —— 一说明。

### 数据结构长什么样 补298

快照的生命周期 —— 一说明。

### 数据结构长什么样 补397

快照的生命周期 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

请求的数据形态 —— 一说明。

### 一次操作里数据怎么变 补101

响应的边界 —— 一说明。

### 一次操作里数据怎么变 补102

响应的生命周期 —— 一说明。

### 一次操作里数据怎么变 补103

响应的代价 —— 一说明。

### 一次操作里数据怎么变 补104

响应的取舍 —— 一说明。

### 一次操作里数据怎么变 补105

响应的可见性 —— 一说明。

### 一次操作里数据怎么变 补106

响应的一致性 —— 一说明。

### 一次操作里数据怎么变 补107

响应的执行路径 —— 一说明。

### 一次操作里数据怎么变 补108

响应的数据形态 —— 一说明。

### 一次操作里数据怎么变 补109

结果的边界 —— 一说明。

### 一次操作里数据怎么变 补110

结果的生命周期 —— 一说明。

### 一次操作里数据怎么变 补111

结果的代价 —— 一说明。

### 一次操作里数据怎么变 补112

结果的取舍 —— 一说明。

### 一次操作里数据怎么变 补113

结果的可见性 —— 一说明。

### 一次操作里数据怎么变 补114

结果的一致性 —— 一说明。

### 一次操作里数据怎么变 补115

结果的执行路径 —— 一说明。

### 一次操作里数据怎么变 补116

结果的数据形态 —— 一说明。

### 一次操作里数据怎么变 补117

错误的边界 —— 一说明。

### 一次操作里数据怎么变 补118

错误的生命周期 —— 一说明。

### 一次操作里数据怎么变 补199

请求的数据形态 —— 一说明。

### 一次操作里数据怎么变 补200

响应的边界 —— 一说明。

### 一次操作里数据怎么变 补201

响应的生命周期 —— 一说明。

### 一次操作里数据怎么变 补202

响应的代价 —— 一说明。

### 一次操作里数据怎么变 补298

请求的数据形态 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种路由的取舍：要分场景看。

- 不是只有一种路由的可见性：要分场景看。

- 不是只有一种路由的一致性：要分场景看。

- 不是只有一种路由的执行路径：要分场景看。

- 不是只有一种路由的数据形态：要分场景看。

- 不是只有一种编码的边界：要分场景看。

- 不是只有一种编码的生命周期：要分场景看。

- 不是只有一种编码的代价：要分场景看。

- 不是只有一种编码的取舍：要分场景看。

- 不是只有一种编码的可见性：要分场景看。

- 不是只有一种编码的一致性：要分场景看。

- 不是只有一种路由的取舍：要分场景看。

- 不是只有一种路由的可见性：要分场景看。

- 不是只有一种路由的一致性：要分场景看。

- 不是只有一种路由的执行路径：要分场景看。

- 不是只有一种路由的取舍：要分场景看。

- 不是只有一种路由的取舍：要分场景看。
