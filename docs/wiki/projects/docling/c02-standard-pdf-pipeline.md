---
project: docling
feature: standard-pdf-pipeline
title: 标准 PDF 流水线
page_type: feature
schema_version: 1
refs:
  - path: ./docling/pipeline/standard_pdf_pipeline.py
    symbols: [StandardPdfPipeline, ThreadedQueue, ThreadedPipelineStage, ThreadedItem, ProcessingResult]
---
## 一句话职责

把 PDF 转换做成一条线程安全的多阶段流水线：每页作为 `ThreadedItem` 在有界队列之间流动，预处理 → 布局 → OCR → 布局后处理 → 表格 →（可选表单字段）→ 装配各自在独立工作线程上并行；每次 `execute` 使用自己的队列、线程与 run-id，模型实例则只初始化一次、只读共享。它是 Docling 高吞吐 PDF 转换的核心引擎。

## 机制是什么

文件头部的模块 docstring 直接列出五条设计目标：`Per-run isolation`（每次 execute 用自己的有界队列与线程）、`Deterministic run identifiers`（用内部 run-id 而非 `id()`，因为 GC 后 id 可能复用）、`Explicit back-pressure & shutdown`（生产者阻塞在满队列，close() 向下游传播，不用哨兵）、`Minimal shared state`（重型模型每实例初始化一次，worker 只读）、`Strict typing & clean API usage`。这五条几乎是整个模块的架构说明。

`ThreadedItem` 是阶段间信封：`payload: Page | None`、`run_id: int`（注释「Unique per *execute* call, monotonic across pipeline instance」）、`page_no`、`conv_res`、`error`、`failure`、`is_failed`。`ProcessingResult` 聚合一次运行：`pages`、`failed_pages: list[tuple[int, Exception, ErrorItem | None]]`、`total_expected`，属性 `success_count` / `failure_count` / `is_partial_success`（0 < 成功 < 期望）/ `is_complete_failure`（成功 0 且失败 > 0）。

`ThreadedQueue` 是带 `__slots__` 的有界队列：一个 `deque`、`threading.Lock`、两个 `Condition`（`_not_full` / `_not_empty`）、`_closed` 标志。`put()` 在满时阻塞等待，支持 timeout，关闭后返回 `False`；`get_batch(size, timeout)` 阻塞到至少一项或关闭/超时；`close()` 同时唤醒 `_not_empty` 与 `_not_full`，让下游阶段自然退出——**这就是「不用哨兵」的关闭语义**。

`ThreadedPipelineStage` 是一阶段一线程：持有 `input_queue`、`_outputs`、工作线程、`batch_size`、`batch_timeout`、`shutdown_timeout=15.0`、`postprocess` 回调与共享的 `timed_out_run_ids` 集合。`_run()` 循环 `get_batch()` → `_process_batch()` → `_emit()`，退出时 finally 里把所有输出队列 `close()`。`_process_batch()` 按 run_id 分组以最大化批大小；若该 run 已超时，直接给 item 打 `is_failed` 并附 `FailureCategory.TIMEOUT` 的 ErrorItem 后原样放行；若 payload 为 None 或有 None 混入，也统一标失败；模型返回页数与输入页数不符时抛「Model ... returned wrong number of pages」；异常则按 `STAGE_FAILURE_CATEGORY.get(self.name, UNKNOWN)` 归类（ocr/layout/table/form_field/assemble 都映射到 `INFERENCE_FAILURE`）。

## 怎么实现的

`StandardPdfPipeline.__init__` 里 `_run_seq = itertools.count(1)` 生成单调 run-id；`_idle_model_threads` 复用线程池——注释给出原因「PyTorch never frees per-thread state when a thread exits (#2788)」。`_init_models()` 一次创建所有重型模型：`PagePreprocessingModel`（其 `detect_broken_text_layer` 由 `do_ocr` 与 `replace_broken_text_layer` 共同决定）、OCR 工厂、`layout_model`（其 `requires_layout_postprocessing` 被读出来构造 `LayoutPostprocessingModel(run_postprocessor=...)`）、`PdfFormFieldModel`、`table_model`、`PageAssembleModel`、`ReadingOrderModel`、`HeadingHierarchyModel`、`ScriptPositionModel`。可选富化里 `code_formula_opts = options.model_copy(update=...)`，注释说明复制是为了不改 `pipeline_options` 的 hash——「would change its hash and break pipeline caching (#3109)」。

`_create_run_ctx()` 装配阶段与队列连线，注释写得很清楚：`preprocess.add_output_queue(layout.input_queue)  # PDF parsing`，`layout → ocr`，`ocr → layout_postprocess`，`layout_postprocess → table`；若 `extract_form_fields` 打开，则 `table → form_field → assemble`，否则 `table → assemble`；`assemble → output_q`。注意这个顺序里 **OCR 在布局之后**，因为布局区域决定 OCR 输入；`assemble` 阶段还挂了 `postprocess=self._release_page_resources`，在咽下结果时释放页资源。

`_build_document()` 是生产者-消费者结构。它先得到 `run_id`，若 `heading_hierarchy_options.use_bookmarks` 则趁 backend 还打开时取 `get_document_outline()`；建好所有 `Page` 后启动各阶段，再起一个 `PageProducer-{run_id}` 线程遍历 `iter_pdf_page_backends()`，把 backend 挂到页、`get_size()`、然后 `first_stage.input_queue.put(ThreadedItem(...))`；`finally` 里关闭第一阶段输入队列。主线程循环 `output_queue.get_batch(32, timeout=0.05)`，按 run-id 过滤并累计成功/失败；超时则 `timed_out_run_ids.add(run_id)`、`first_stage.input_queue.close()`、`backend.cancel()` 并立即 break，随后把缺失页标成 TIMEOUT 失败。`finally` 停止所有阶段、归还线程池、关闭输出队列、`producer_thread.join(shutdown_timeout)`，若仍活着就记录「will be abandoned」警告——模块 docstring 也承认被 abandon 的线程可能仍持有 `pypdfium2_lock`。

`_assemble_document()` 汇总各页 `assembled.elements/headers/body`，把剩余预算 `conv_res._conversion_deadline - time.monotonic()` 交给 `ReadingOrderModel`，再依次跑 heading hierarchy 与 script position；置信度用 `np.nanmean` 聚合 layout/ocr/table，但 parse score 用 `np.nanquantile(..., q=0.1)`，注释说「parse score should relate to worst 10% of pages」。最后 `_add_failed_pages_to_document()` 把失败页以 `Size(width=0, height=0)` 补进 `document.pages`，保证导出时分页符数量正确。

## 关键取舍

**源码事实：** 模块 docstring 原文「pages are tracked with an internal *run-id* instead of relying on :pyfunc:`id`, which may clash after garbage collection」、`queue *close()* propagates downstream so stages terminate deterministically without sentinels`；`_borrow_model_threads()` 注释「PyTorch never frees per-thread state when a thread exits (#2788)」；`_init_models()` 里 `model_copy` 注释「would change its hash and break pipeline caching (#3109)」；`_build_document()` docstring 承认「that thread will be abandoned after a brief wait... potentially holding resources (e.g., pypdfium2_lock)」；`parse_score` 用 `q=0.1`，注释「parse score should relate to worst 10% of pages」。

**架构推论：** run-id + 队列关闭构成一套**没有哨兵值的流结束协议**，避免「哨兵与真实数据混淆」这类经典错误。

**架构推论：** 线程池按阶段复用是对 PyTorch 线程局部状态的妥协——**性能与资源泄漏之间的现实折中**，并明确写在注释里。

**架构推论：** 阶段间用有界队列形成天然反压，慢阶段会阻塞上游而不是无限堆积内存——这是流处理系统的核心纪律。

**架构推论：** parse 分数取最差 10% 分位，说明 Docling 认为** worst-case 比平均值更能代表文档可用性**；这与 `PARTIAL_SUCCESS` 的诚实状态机是一致的价值观。

**而有一处主核明显更强：** 主核的并行 Hash Join 有 `work_mem` 上限、分区溢写与 `EXPLAIN ANALYZE` 的实际行数；Docling 的有界队列只限制在途 item 数，模型内部显存/内存没有统一预算，超时后甚至会 abandon 仍持有锁的线程——没有事务级清理保证。

对 agent 工程的启示有五条。其一，**并发流水线要有 run-id 而非对象 id**：避免 GC 后标识复用。其二，**用队列关闭传播终止**：比哨兵更不容易出错。其三，**有界队列即反压**：agent 的多工具并发也要限制在途任务。其四，**昂贵模型实例要复用但状态只读**：共享可变状态是并发 bug 之源。其五，**超时要能取消并标记剩余任务**：`timed_out_run_ids` 的模式可直接借鉴。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/pipeline/standard_pdf_pipeline.py` | `StandardPdfPipeline` | 多线程 PDF 流水线主类 |
| `docling/pipeline/standard_pdf_pipeline.py` | `ThreadedItem` | 阶段间信封（run-id / 页码 / 失败标记） |
| `docling/pipeline/standard_pdf_pipeline.py` | `ThreadedQueue` | 有界队列 + close 传播 |
| `docling/pipeline/standard_pdf_pipeline.py` | `ThreadedPipelineStage` | 单阶段工作线程与批处理 |
| `docling/pipeline/standard_pdf_pipeline.py` | `ProcessingResult` | 成功/失败页聚合 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [标准 PDF 流水线源码](https://github.com/docling-project/docling/blob/main/docling/pipeline/standard_pdf_pipeline.py)
- [Python threading 文档](https://docs.python.org/3/library/threading.html)
- [PostgreSQL 并行查询文档](https://www.postgresql.org/docs/current/parallel-query.html)

## 与主核 / AI 的关系

这条流水线对应主核的 **并行执行器 + buffer pool 管理**：有界队列像 pin 计数限制在途页，`postprocess` 释放资源像 unpin，run-id 像 transaction id。主核的 `pg_stat_activity.wait_event_type` 能显示每个 backend 等在哪；Docling 只有日志里的 `PIPELINE_PROFILING`，没有可查询视图。

**而有一处主核明显更强：** MVCC 让并行 worker 的失败可整体回滚；Docling 超时后 abandon 线程，可能留下持有 `pypdfium2_lock` 的僵尸。

对 agent 的启示：其一，**给并发任务单调 run-id**；其二，**队列关闭代替哨兵**；其三，**反压保护内存**；其四，**昂贵资源复用但只读共享**；其五，**超时要标记并取消剩余任务**。
