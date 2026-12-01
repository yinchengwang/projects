---
project: marker
feature: llm-processors
title: LLM 处理器与服务抽象
page_type: feature
schema_version: 1
refs:
  - path: marker/processors/llm/__init__.py
    symbols: [BaseLLMProcessor, BaseLLMSimpleBlockProcessor, normalize_block_json, handle_rewrites]
  - path: marker/processors/llm/llm_meta.py
    symbols: [LLMSimpleBlockMetaProcessor, get_response]
  - path: marker/services/__init__.py
    symbols: [BaseService, img_to_base64]
  - path: marker/services/gemini.py
    symbols: [BaseGeminiService, _get_retry_delay, GoogleGeminiService]
---
## 一句话职责

用统一的服务抽象把 LLM 精修接入文档树，并把多个「简单块改写」处理器合并成一个共享线程池的批量任务，带重试、token 计量与错误降级。

## 机制是什么

`processors/llm/__init__.py`（206 行）定义了三层 LLM 处理器：

- `BaseLLMProcessor`（继承 `BaseProcessor`）：`max_concurrency=3`、`image_expansion_ratio=0.01`、`use_llm=False`。`__init__(llm_service, config)` 在 `not use_llm` 时直接把 `llm_service` 置 None 并返回——**不开 LLM 就不持有服务引用**。
- `BaseLLMComplexBlockProcessor`：用于「复杂逻辑」的块改写，`__call__` 先查 `use_llm and llm_service`，再 `rewrite_blocks`；整段包在 `try/except` 里，`logger.warning` 后不中断主流程。
- `BaseLLMSimpleBlockProcessor`：用于「单块改写」，构造器只有 `config`（不需要 service，因为由 meta 处理器统一调度）；`inference_blocks` 遍历页与块收集 `{"page", "block"}`；`block_prompts` / `rewrite_block` 是抽象方法。

`services/__init__.py`（55 行）定义 `BaseService`：`timeout=30`、`max_retries=2`、`retry_wait_time=3`、`max_output_tokens=None`；`img_to_base64` 把 PIL 图转 WEBP 再 base64；`format_image_for_llm` 把单图/图列表归一，调子类 `process_images`；`__init__` 用 `verify_config_keys(self)` 强制 API key 等必填项已填（`Annotated` 且值为 None 的属性会触发 assert）。

## 怎么实现的

**`normalize_block_json` 把块信息喂给 LLM。** 它把 bbox 按页宽高归一到 0–1000 区间（`block_bbox[0]/page_width*1000` 之类），输出 `{"id", "block_type", "bbox", "html": json_to_html(block.render(document))}`。`handle_rewrites` 反过来把 LLM 返回的 `blocks`（每项是 JSON 字符串）解析，按 `id` 拆出 `page_id/block_type/block_id`、构造 `BlockId`、找块、把 `html` 写回——解析异常只 `logger.debug` 后 continue，**不让一个坏响应炸掉整批**。

**`BaseLLMComplexBlockProcessor.rewrite_blocks` 用线程池并发。** 它先统计 `total_blocks = sum(len(page.contained_blocks(document, self.block_types)) for page in document.pages)`，0 个就直接返回；然后 `ThreadPoolExecutor(max_workers=self.max_concurrency)` 把所有 `(document, page, block)` 提交，`as_completed` 收结果并 `future.result()` 抛异常。

**`LLMSimpleBlockMetaProcessor`（`llm_meta.py`，73 行）是批量调度器。** 它被 `BaseConverter.initialize_processors` 插入 processor 链，持有 `processor_lst`。`__call__` 先统计所有处理器的 `inference_blocks` 总数做 tqdm total，然后为每个处理器的每个 prompt 提交 `executor.submit(self.get_response, prompt)`，`futures_map[future]` 记下 `processor_idx` 与 `prompt_data`。收结果时调对应处理器的 `processor(result, prompt_data, document)` 完成写回。`get_response` 就是 `llm_service(prompt, image, block, schema)`——**所有简单 LLM 处理器共用同一个 service 实例与并发池**。

**`BaseGeminiService`（`services/gemini.py`，166 行）展示具体服务实现。** `__call__` 用 `temperature=0`、`response_schema=response_schema`、`response_mime_type="application/json"`，可选 `max_output_tokens` 与 `thinking_config=types.ThinkingConfig(thinking_budget=...)`。重试逻辑：APIError 且 code 在 `[429,443,503]` 时 `wait_time = self._get_retry_delay(e) or tries * self.retry_wait_time`，`_get_retry_delay` 从错误 details 里找 `@type` 以 `RetryInfo` 结尾的条目、解析 `retryDelay`（如 "5s"）；JSONDecodeError 时把 temperature 升到 0.2「try and get a different response」。成功后从 `responses.usage_metadata.total_token_count` 读 token 数，调 `block.update_metadata(llm_tokens_used=..., llm_request_count=1)`——这就是 `BlockMetadata` 里那几个计数字段的来源。

## 关键取舍

**源码事实：** `marker/processors/llm/__init__.py`（206 行）`BaseLLMProcessor` 的 `max_concurrency=3`、`image_expansion_ratio=0.01`、`use_llm=False`，`__init__` 在 `not use_llm` 时 `self.llm_service = None; return`。`normalize_block_json` 把 bbox 归一到 0–1000 并 `json_to_html(block.render(document))`；`handle_rewrites` 解析失败只 `logger.debug` 后 continue。`BaseLLMComplexBlockProcessor.rewrite_blocks` 用 `ThreadPoolExecutor(max_workers=self.max_concurrency)` + `as_completed`，`future.result()` 抛异常。`marker/processors/llm/llm_meta.py`（73 行）`LLMSimpleBlockMetaProcessor` 用 `futures_map[future] = {"processor_idx": i, "prompt_data": prompt}` 关联结果，`get_response` 调 `self.llm_service(prompt, image, block, schema)`。`marker/services/__init__.py`（55 行）`BaseService` 的 `verify_config_keys` 强制 `Annotated` 必填项。`marker/services/gemini.py`（166 行）`__call__` 用 `temperature=0` / `response_mime_type="application/json"`，APIError 429/443/503 重试，`_get_retry_delay` 解析 `RetryInfo` 的 `retryDelay`，JSONDecodeError 把 temperature 升到 0.2，成功后 `block.update_metadata(llm_tokens_used=..., llm_request_count=1)`。

**架构推论：** 「不开 LLM 就不持有服务引用」让 LLM 路线成为纯增量选项，不污染确定性路径。

**架构推论：** meta 处理器把多个简单处理器的请求合并到一个线程池，减少服务实例的重复创建，但让 processor 链的顺序语义变弱（结果回调顺序取决于完成顺序）。

**架构推论：** token 计量写回 `BlockMetadata`，是「LLM 成本要能归因到块」的设计——同一个 `BlockMetadata.merge`（`schema/blocks/base.py`）能把子块的 token 汇总到页。

**而有一处主核明显更强：「重试与成本要能被外部观测和限制」。** marker 的重试次数/等待是服务内部字段，日志打完就过；主核有 `pg_stat_activity.wait_event_type` 式的等待事件视图与 `EXPLAIN ANALYZE` 的实际耗时，能回答「现在在等什么、花了多少」。

对 agent 工程最直接的价值有五条。其一，**昂贵能力默认关闭**。其二，**批量请求共享并发池**。其三，**坏响应不能炸掉整批**。其四，**成本要能归因到最小单元**。其五，**重试与成本要能被外部观测**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/processors/llm/__init__.py` | `BaseLLMProcessor` | LLM 处理器基类（206 行） |
| `marker/processors/llm/__init__.py` | `normalize_block_json` / `handle_rewrites` | 块 ↔ LLM JSON 转换 |
| `marker/processors/llm/__init__.py` | `BaseLLMSimpleBlockProcessor` | 单块改写基类 |
| `marker/processors/llm/llm_meta.py` | `LLMSimpleBlockMetaProcessor` | 共享并发池批量调度（73 行） |
| `marker/services/__init__.py` | `BaseService` / `img_to_base64` | 服务抽象与图片编码（55 行） |
| `marker/services/gemini.py` | `BaseGeminiService` / `_get_retry_delay` | 重试与 token 计量（166 行） |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/processors/llm/__init__.py](https://github.com/datalab-to/marker/blob/main/marker/processors/llm/__init__.py)
- [marker 源码：marker/services/gemini.py](https://github.com/datalab-to/marker/blob/main/marker/services/gemini.py)
- [Google Gemini API 文档](https://ai.google.dev/gemini-api/docs)

## 与主核 / AI 的关系

LLM 精修的「共享服务 + 并发池 + 成本计量」与主核（多模态数据库内核）在**「把昂贵资源的使用收敛到一个可控入口」**上同构。

**「`max_concurrency=3` 线程池」对应主核的连接池与 `pg_locks`。** PG 用锁与连接数限制并发；marker 用 `ThreadPoolExecutor(max_workers=3)` 限制同时打LLM 的请求数，都是「并发要有上限，否则打爆服务」。

**「`update_metadata(llm_tokens_used=...)`」对应主核 `pg_stat_activity.wait_event_type` 与 `EXPLAIN ANALYZE`。** 都是「把运行时成本记到具体单元」——marker 记到块，主核记到会话/执行节点。

**「`verify_config_keys` 强制 API key」对应主核的 `DB_E_INVAL` 与 `pg_settings.source`。** 启动前校验必填配置，避免跑到一半才发现没 key；配置的来源与必填性要可查。

**「`handle_rewrites` 坏响应跳过」对应主核 `DB_E_CORRUPT` 恢复。** 单条坏数据不能让整批失败——PG 恢复时跳过坏页/坏 WAL 记录，marker 跳过坏 LLM 响应。

对 agent 工程的启示：其一，**昂贵能力默认关闭**；其二，**批量请求共享并发池**；其三，**坏响应不能炸掉整批**；其四，**成本要能归因到最小单元**；其五，**重试与成本要能被外部观测**。
