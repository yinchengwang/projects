---
project: infinity
feature: device-quantization
title: 设备选择与量化配置
page_type: feature
schema_version: 1
refs:
  - path: libs/infinity_emb/infinity_emb/args.py
    symbols: [EngineArgs, update_loading_strategy, from_env]
  - path: libs/infinity_emb/infinity_emb/inference/loading_strategy.py
    symbols: [get_loading_strategy, get_loading_strategy_torch, _validate_availale_device_ids]
  - path: libs/infinity_emb/infinity_emb/transformer/quantization/interface.py
    symbols: [quant_interface, quant_embedding_decorator, _create_statistics_embedding]
---
## 一句话职责

把用户给的 device / dtype / 多设备 ID 归一成可执行的加载策略，并把模型权重量化与输出向量量化接到统一接口上。

## 机制是什么

**`EngineArgs`（`args.py`）是 `@dataclass(frozen=True)`**——docstring 列出每个字段与默认值：`model_name_or_path` 默认 `MANAGER.model_id[0]`、`batch_size` 默认 32、`device` 默认 `Device.auto`、`dtype` 默认 `Dtype.auto`、`embedding_dtype` 默认 float32、`bettertransformer=True`、`model_warmup=True` 等。**大部分默认值来自 `MANAGER`（`env.py` 的环境变量管理器）**，让 CLI / 环境变量与 Python API 共享同一套配置来源。

**`__post_init__` 做配置归一化**：把字符串转成枚举（`InferenceEngine[self.engine]` / `Device[self.device]` / `Dtype[self.dtype]` / `PoolingMethod[...]` / `EmbeddingDtype[...]`）；`served_model_name` 为空时用 `"/".join(self.model_name_or_path.split("/")[-2:])` 生成；`vector_disk_cache_path` 若是 bool，则按 `f"{self.engine}_{model_name_or_path.replace('/','_')}"` 生成路径。最后若装了 pydantic，用 `EngineArgsPydantic(**self.__dict__)` 做一次校验，**其 `__post_init__` 被覆写成 pass 以避免无限递归**。`_loading_strategy` 为空时调 `update_loading_strategy()`。

**`get_loading_strategy_torch`（`loading_strategy.py`）是设备/精度自动选择的核心**：

- `Device.auto` 时按 `cuda → npu → mps → xla → cpu` 顺序探测（注释「mix with device_id」）；
- `cuda` / `npu` / `mps` / `xla` 用 `_validate_availale_device_ids` 校验每个 desired id，不在可用列表就抛带「Available devices: ...」的 `ValueError`；
- **`cpu` 分支注释「spawn multiple processes on CPU. This is useful for debugging, but not for performance」，`autodevice_string = ["cpu"] * max(len(args.device_id), 1)`**；
- dtype auto：CUDA 上按 `torch.cuda.is_bf16_supported()` 选 bf16 / fp16，其他设备 float32；
- 量化 dtype：`int8 → torch.int8`、`fp8 → torch.float8_e5m2`、浮点加载类型 → `None`。

**量化分两层**：`quant_interface(model, dtype, device)` 对模型权重量化（CPU int8 走 `torch.quantization.quantize_dynamic`，CUDA int8 走 `quantize(model, mode=...)` + `convert_for_runtime()`，fp8 走 `float8_experimental` 的 `swap_linear_with_float8_linear`，其他组合抛「Quantization is not supported on ...」）；`quant_embedding_decorator()` 对输出向量量化（float32 直通、int8/uint8 走校准范围 + `quantize_embeddings`，binary/ubinary 用 bitpacking）。

## 怎么实现的

**`_create_statistics_embedding(model, percentile=100)` 用 `@cache` 缓存校准统计**：从 `MANAGER.calibration_dataset_url` 下载语料（缓存路径含 `md5(url).hexdigest()`），按 batch=8 编码，断言 `percentile > 50 and percentile <= 100`，返回 `np.percentile(embeddings, [100 - percentile, percentile], axis=0)` 作为量化范围。 **`_internal_skip_quanitzation=True` 是一个显式 hack**——注释「to avoid infinite recursion」，让校准时 `encode_post` 不再次触发量化。

**`quant_embedding_decorator` 的 wrapper** 先 `skip_quanitzation = kwargs.pop("_internal_skip_quanitzation", False)`，再 `embeddings = func(self, *args, **kwargs)`，若 `self.embedding_dtype == EmbeddingDtype.float32 or skip_quanitzation` 直接返回；int8/uint8 取校准范围，其余 `calibration_ranges = None`；最后 `quantize_embeddings(embeddings, precision=self.embedding_dtype.value, ranges=calibration_ranges)`。

**`from_env()` 用 `zip_longest` 把 `MANAGER` 的多个列表（model_id / batch_size / device / dtype...）拉成一组 `EngineArgs`**——**这就是「一条命令部署多个模型」的配置来源**：每个位置对应一个引擎。

**`get_loading_strategy(args)` 是分派器**：`torch` / `ctranslate2` 走 `get_loading_strategy_torch`，其他引擎返回 `LoadingStrategy(device_mapping=["not-specified"], loading_dtype=None, quantization_dtype=None)`——**ONNX / Neuron 的 provider 选择在各自适配器里做**（见 B02）。

## 关键取舍

**源码事实：** `libs/infinity_emb/infinity_emb/args.py`（186 行）`EngineArgs` 是 `@dataclass(frozen=True)`，`__post_init__` 做字符串→枚举转换、`served_model_name` 兜底、`vector_disk_cache_path` 的 bool 展开，装了 pydantic 时 `EngineArgsPydantic(**self.__dict__)` 校验（其 `__post_init__` 覆写为 pass 避免递归），`update_loading_strategy`、`from_env` 用 `zip_longest` 拉多模型配置；`loading_strategy.py`（121 行）`get_loading_strategy_torch` 按 `cuda→npu→mps→xla→cpu` 探测、`_validate_availale_device_ids`、CPU 分支注释「useful for debugging, but not for performance」、bf16/fp16/int8/fp8 选择；`quantization/interface.py`（154 行）`quant_interface`、`quant_embedding_decorator`（`_internal_skip_quanitzation` 注释「avoid infinite recursion」）、`_create_statistics_embedding`（`md5(url)` 缓存、`percentile > 50` 断言）。

**架构推论：** 「frozen dataclass + `__post_init__` 归一化」让配置对象不可变且总是合法——**「配置一旦构造就是真相」**。
**架构推论：** 「自动设备探测有固定优先级」让部署可预测，但 GPU 之外（CPU 多进程）明确标注不适合性能——**「降级路径要诚实标注」**。
**架构推论：** 「量化分权重量化与向量量化两层」让精度选择覆盖存储与传输两端——**「量化要分层」**。
**架构推论：** 「校准语料用 md5(url) 缓存」把网络依赖变成一次性——**「外部依赖要可缓存」**。

而有一处主核明显更强：**infinity 的 `EngineArgs` 是启动期静态配置，运行时无法查询「当前生效的是哪条 dtype/设备策略、是否来自环境变量」**。**主核 `pg_settings.source` 明确区分 default / config file / environment / ALTER SYSTEM / session，`EXPLAIN ANALYZE` 能验证执行是否按预期——infinity 缺这层来源追踪**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/infinity_emb/infinity_emb/args.py` | `EngineArgs` | 冻结配置对象与归一化 |
| `libs/infinity_emb/infinity_emb/args.py` | `update_loading_strategy` / `from_env` | 策略注入与多模型配置 |
| `libs/infinity_emb/infinity_emb/inference/loading_strategy.py` | `get_loading_strategy` / `get_loading_strategy_torch` | 设备与 dtype 自动选择 |
| `libs/infinity_emb/infinity_emb/inference/loading_strategy.py` | `_validate_availale_device_ids` | 设备 ID 校验 |
| `libs/infinity_emb/infinity_emb/transformer/quantization/interface.py` | `quant_interface` | 权重量化 |
| `libs/infinity_emb/infinity_emb/transformer/quantization/interface.py` | `quant_embedding_decorator` / `_create_statistics_embedding` | 输出量化与校准 |

## 参考

- [infinity 源码仓库](https://github.com/michaelfeil/infinity)
- [PyTorch 动态量化文档](https://pytorch.org/docs/stable/quantization.html)
- [Hugging Face Optimum 量化文档](https://huggingface.co/docs/optimum/concept_guides/quantization)
- [PostgreSQL `pg_settings.source` 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

设备与量化配置与主核（多模态数据库内核 `engine/db/`）在「**如何把部署意图变成可执行策略**」上同构。

**「frozen dataclass + 归一化」对应主核的配置解析与 `pg_settings.source`。** 两者都把原始输入转成规范值；**「配置一旦构造就是真相」**。
**「设备自动探测」对应主核的 `postgresql.conf` 默认值。** 未指定时按探测结果选择——**「默认值要可预测」**。
**「权重量化 + 输出量化」对应主核的 TOAST 与索引压缩。** 前者压缩存储，后者压缩传输/索引——**「压缩要分层」**。
**「校准语料缓存」对应主核的 `VACUUM ANALYZE` 统计。** 都把采样统计持久化供后续决策——**「统计要可复用」**。
**「缺配置来源追踪」对应主核的 `pg_settings.source`。** 主核能回答参数来自哪里，infinity 只能看到最终值——**这是明确差距**。

对 agent 工程最直接的价值有五条。其一，**「配置对象不可变」**：agent 的配置构造后冻结。其二，**「自动探测有优先级」**：agent 的能力选择要可预测。其三，**「降级路径诚实标注」**：agent 的 fallback 要说明代价。其四，**「压缩/量化分层」**：agent 的存储与传输各自优化。其五，**「配置来源可追踪」**：agent 要能回答「这个策略哪儿来的」。
