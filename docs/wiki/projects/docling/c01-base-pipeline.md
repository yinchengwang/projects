---
project: docling
feature: base-pipeline
title: 流水线基类与阶段
page_type: feature
schema_version: 1
refs:
  - path: ./docling/pipeline/base_pipeline.py
    symbols: [BasePipeline, ConvertPipeline, PaginatedPipeline]
---
## 一句话职责

定义 Docling 转换的生命周期骨架：`BasePipeline.execute()` 固定「构建 → 装配 → 富化 → 定状态 → 卸载」五步，`ConvertPipeline` 挂上图片分类/描述等通用富化模型，`PaginatedPipeline` 再把「逐页初始化 + 阶段链 + 分批 + 超时 + 清理」这一整套分页处理器封装起来。具体 PDF 阶段由子类填，基类只管契约与资源纪律。

## 机制是什么

`BasePipeline.__init__` 接收 `pipeline_options`，维护两个列表：`build_pipe: List[Callable]` 与 `enrichment_pipe: List[GenericEnrichmentModel[Any]]`。它解析 `artifacts_path`：优先用 pipeline_options 里的值，否则用全局 `settings.artifacts_path`；若最终是路径却不是目录，直接抛 `RuntimeError`，错误信息原文是「When defined, it must point to a folder containing all models required by the pipeline」——**模型目录在创建流水线时就校验，不在运行时才发现**。

`execute()` 是模板方法，先构造 `ConversionResult(input=in_doc)`，挂上 progress，然后用 `TimeRecorder(conv_res, "pipeline_total", scope=ProfilingScope.DOCUMENT)` 包住整个流程。顺序是：`phase_started(BUILD)` → `_build_document()`；`phase_started(ASSEMBLE)` → `_assemble_document()`；`phase_started(ENRICH)` → `_enrich_document()`；然后 `_determine_status()`。有一个值得注意的修正：**即使 `_determine_status()` 返回 `SUCCESS`，只要 `conv_res.errors` 非空就改成 `PARTIAL_SUCCESS`**——注释写「never report SUCCESS while conv_res.errors is non-empty」。异常路径统一置 `FAILURE`，根据 `raises_on_error` 决定包装成 `RuntimeError` 还是追加 `ErrorItem(component_type=PIPELINE)`。`finally` 里必定 `_unload(conv_res)` 并把 `conv_res._progress` 换回新的 `ProgressReporter()`，注释解释是「Do not keep the user callback alive (or unpicklable) in the result」。

`_enrich_document()` 有几个硬纪律：若任何 error 的 `category == TIMEOUT` 就直接跳过富化；`_prepare_elements()` 遍历 `conv_res.document.iterate_items()`，对每个元素调 `model.prepare_element()`，非 `None` 才产出；每个模型按 `model.elements_batch_size` 用 `chunkify` 分批，注释要求「Must exhaust!」——因为生成器驱动的富化只有被完全消费才会执行。进度条目数在阶段运行前通过 `_count_processable()` 重新计算，注释说明「a step may depend on the output of an earlier one」。

`ConvertPipeline` 继承基类，在 `__init__` 里装配通用富化模型：`do_picture_classification = pipeline_options.do_picture_classification or pipeline_options.do_chart_extraction`（**图表抽取隐含需要图片分类**）；通过 `get_picture_description_factory(allow_external_plugins=...)` 创建描述模型，创建失败直接抛 `RuntimeError`；`enrichment_pipe` 装入 `DocumentPictureClassifier` 与描述模型。图表抽取的 torch 模型是**懒导入**——注释说明这样 slim/ONNX 安装能在不引入 torch+transformers 的情况下 import `DocumentConverter`。

`PaginatedPipeline` 继承 `ConvertPipeline`，`keep_backend = False`。它先校验 `_backend` 必须是 `PaginatedDocumentBackend`，否则抛 `RuntimeError` 并提示「Please check your format configuration on DocumentConverter」。然后按 `page_range` 造 `Page(page_no=i+1)`，用 `chunkify(conv_res.pages, settings.perf.page_batch_size)` 分批；每批先 `initialize_page()`，再 `_apply_on_pages()` 依次过 `build_pipe` 的每个模型；逐页上报 `page_completed`。每批结束会按开关清 `_image_cache`、卸载 backend、以及在不生成 parsed pages 时 `del p.parsed_page`。超时用累计 `total_elapsed_time` 与 `document_timeout` 比较，超时就追加 `ErrorItem(category=TIMEOUT)`、置 `PARTIAL_SUCCESS` 并 `break`；最后过滤掉 `size is None` 的未初始化页，避免下游断言崩溃。

## 怎么实现的

`get_expected_page_nos(conv_res)` 是一个小函数但决定了整条流水线的页数：它取 `conv_res.input.limits.page_range` 的起止页，返回 `range(max(1, start_page), min(conv_res.input.page_count, end_page) + 1)`——**请求范围与真实页数的交集**，并把起始页至少夹到 1。

`_build_document()` 之前还有一个容易被忽略的辅助：`_concatenate_page_documents(page_documents)` 把每页生成的 `DoclingDocument` 用 `DoclingDocument.concatenate()` 合成一份，再重建页号映射 `page_no_map`——因为拼接后的内部页号是从 1 连续的，而请求可能只取了第 5 到 10 页。它遍历 `document.iterate_items(traverse_pictures=True, included_content_layers=set(ContentLayer))`，把每个 `DocItem.prov` 的 `page_no` 以及 `KeyValueItem` / `FormItem.graph.cells` 里的 provenance 页号都改回请求页号。这是「逐页处理再合并」路径里最容易出错的一环：**页号必须既能对上原始 PDF，又能在拼接文档里连续**。

资源释放被集中到两个静态方法。`_release_page_resources(page)` 在 backend 存在时调 `unload()` 并置 `None`，清 `_image_cache`，把 `parsed_page` 置 `None`；`PaginatedPipeline._unload(conv_res)` 对每页和输入级 backend 都做同样的事。`BasePipeline.execute()` 的 `finally` 无条件调 `_unload()`，因此**即使转换中途抛异常，backend 也不会泄漏**。

`_enrich_document()` 的实现细节值得细看。它用 `TimeRecorder(conv_res, "doc_enrich", scope=ProfilingScope.DOCUMENT)` 计时；对每个 `model in self.enrichment_pipe` 先读 `model.progress_step`，用 `ENRICHMENT_STEP_LABELS.get(step, type(model).__name__)` 得到进度标签；总数通过 `_count_processable()` 现算——`sum(1 for element, _level in conv_res.document.iterate_items() if model.is_processable(doc=..., element=...))`。注释解释「Counted right before the step runs: a step may depend on the output of an earlier one」——比如图表抽取依赖前一步的图片分类结果，所以不能在流水线启动时一次性统计。然后 `chunkify(_prepare_elements(...), model.elements_batch_size)` 分批，对每批执行 `for element in model(doc=conv_res.document, element_batch=element_batch): pass`，注释「Must exhaust!」说明生成器必须被完全迭代才会真正执行；若 `completed_items < total_items`，最后补一次 `progress.enrichment_progress(step, label, total_items, total_items)`，因为「prepare 失败的元素」（例如无图可裁）不会出现在批次里。

`PaginatedPipeline._build_document()` 的批次循环是另一段密集逻辑。它先按 `page_range` 造 `Page(page_no=i+1)`，然后 `for page_batch in chunkify(conv_res.pages, settings.perf.page_batch_size)`：第一步 `init_pages = map(functools.partial(self.initialize_page, conv_res), page_batch)` 是惰性的；第二步 `pipeline_pages = self._apply_on_pages(conv_res, init_pages)` 把 `build_pipe` 里每个模型串起来；第三步 `for p in pipeline_pages` 才是真正驱动——`page_completed()` 上报成功与否的判据是 `p._backend is not None and p._backend.is_valid()`。每页之后按 `keep_images` / `keep_backend` 开关清缓存与卸载，若 pipeline options 是 `PdfPipelineOptions` 且 `generate_parsed_pages=False`，还会 `del p.parsed_page`。超时用 `total_elapsed_time` 累加每批耗时，超过 `document_timeout` 就构造 `ErrorItem(category=FailureCategory.TIMEOUT)`、置 `PARTIAL_SUCCESS` 并 `break`。循环结束后 `fail_unfinished_pages()` 把所有未完成的页标记失败，再过滤 `page.size is None` 的页，防止下游断言崩溃。

`_determine_status()` 最后做一次页级体检：若状态仍是 `PENDING` / `STARTED` 就升为 `SUCCESS`（保留已有的 `PARTIAL_SUCCESS`），然后逐页检查 `page._backend is None or not page._backend.is_valid()`，有的话追加 `ErrorItem(component_type=DOCUMENT_BACKEND, category=BACKEND_FAILURE, error_message="Page failed to parse.")` 并把状态降为 `PARTIAL_SUCCESS`。这样「某一页解析失败」不会让整份结果被当成完全成功。

## 关键取舍

**源码事实：** `base_pipeline.py`（498 行）中 `execute()` 的注释原文「A document that completed but recorded errors is not a clean success: never report SUCCESS while conv_res.errors is non-empty」；`__init__` 里 artifacts 校验错误原文「When defined, it must point to a folder containing all models required by the pipeline」；`_enrich_document()` 对生成器循环写「# Must exhaust!」；`PaginatedPipeline._build_document()` 的错误信息是「The selected backend ... is not a paginated backend. Can not convert this with a paginated PDF pipeline. Please check your format configuration on DocumentConverter.」；超时后过滤「Filter out uninitialized pages (those with size=None) that may remain after timeout or processing failures」。

**架构推论：** `execute()` 是严格的模板方法——子类只能填 `_build_document` / `_assemble_document` / `_determine_status` / `initialize_page`，不能改顺序。这让「错误状态不能被误报成功」成为全局不变量。

**架构推论：** `ConvertPipeline` 的富化模型是**按能力装配**而非按格式分支：所有后端共享图片分类/描述/图表抽取入口，避免每个格式各写一套。

**架构推论：** `chunkify` + 「Must exhaust!」揭示了 Docling 的阶段是惰性生成器——**不消费就等于没执行**，这类隐式契约必须靠注释守住了。

**架构推论：** 超时不是抛异常，而是结构化 `ErrorItem` + `PARTIAL_SUCCESS` + 清理未初始化页——**把失败变成可交付的部分结果**，适合长文档批处理。

**而有一处主核明显更强：** 主核的事务有明确的原子边界与回滚（WAL + MVCC），超时可以整体 abort 且不留下半成品；Docling 的 `PARTIAL_SUCCESS` 会把部分页交付出去，调用方必须自己判断「部分结果是否可接受」，没有事务级的一致性保证。

对 agent 工程的启示有五条。其一，**生命周期要固定成模板方法**：构建、装配、富化、定状态、清理顺序不应由子类改。其二，**有多个错误就必须降级状态**：别让「完成了但有错」被报成成功。其三，**惰性生成器必须被消费**：agent 的流式步骤要显式 drain。其四，**超时要产出结构化错误而非裸异常**：便于上层分类重试。其五，**回调不要留在结果对象里**：避免不可序列化对象污染持久化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/pipeline/base_pipeline.py` | `BasePipeline` | 五步生命周期模板 + 错误状态不变量 |
| `docling/pipeline/base_pipeline.py` | `ConvertPipeline` | 通用富化模型装配 + torch 懒导入 |
| `docling/pipeline/base_pipeline.py` | `PaginatedPipeline` | 分页批次循环、超时与资源清理 |
| `docling/pipeline/base_pipeline.py` | `get_expected_page_nos` | 页范围裁剪 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [流水线基类源码](https://github.com/docling-project/docling/blob/main/docling/pipeline/base_pipeline.py)
- [PostgreSQL WAL 文档](https://www.postgresql.org/docs/current/wal-intro.html)
- [PostgreSQL 事务隔离文档](https://www.postgresql.org/docs/current/transaction-iso.html)

## 与主核 / AI 的关系

流水线基类对应主核的 **执行器入口**：`execute()` 像一条 SQL 语句从 parse、plan 到 execute 的固定流程，`build_pipe` / `enrichment_pipe` 像算子链。但主核用 WAL + MVCC 保证「要么全成、要么全不成」，Docling 用 `PARTIAL_SUCCESS` 交付半成品。

**而有一处主核明显更强：** `EXPLAIN ANALYZE` 能暴露每个算子的实际行数与耗时；Docling 只有 `TimeRecorder` 的总耗时，没有阶段级可查询的执行统计。

对 agent 的启示：其一，**生命周期固定成模板**；其二，**有错即降级状态**；其三，**惰性步骤要显式消费**；其四，**超时结构化**；其五，**结果对象保持可序列化**。
