---
project: vectordbbench
page_type: overview
display_name: vectordbbench
repo: https://github.com/zilliztech/VectorDBBench
license: MIT
language: Python
stars: 1201
stars_as_of: 2026-11-23
refs:
  - path: vectordb_bench/interface.py
    symbols: [SIGNAL]
  - path: vectordb_bench/models.py
    symbols: [LoadTimeoutError]
  - path: vectordb_bench/backend/assembler.py
    symbols: [FilterNotSupportedError]
  - path: vectordb_bench/backend/task_runner.py
    symbols: [RunningStatus]
---

# vectordbbench

## 一句话职责

vectordbbench 的机制参考页：覆盖它在 7 个机制分组里的 41 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（41 篇 / 7 组）

### A 任务装配与阶段

- [BenchMarkRunner 的基准生命周期](a01-bench-mark-runner.md)
- [TaskConfig 与 CaseConfig 的交叉校验](a02-task-config-case-config.md)
- [CaseType 到 Case 类的分派](a03-case-type-case.md)
- [Assembler 的分组与过滤器准入检查](a04-assembler.md)
- [TaskStage 四阶段与 parse_task_stages](a05-task-stage-parse-task-stages.md)
- [SIGNAL 管道与前端进度回报](a06-s-i-g-n-a-l.md)

### B 数据集、来源与真值

- [BaseDataset 的 size_label 与文件命名](a07-base-dataset-size-label.md)
- [DatasetSource 四种 reader 的选择](a08-dataset-source-reader.md)
- [ParquetDatasetManager.prepare 的文件解析](a09-parquet-dataset-manager-prepare.md)
- [ParquetGroundTruth 的宽度与 query id 校验](a10-parquet-ground-truth-query.md)
- [LAION 大 TopK 的分档真值文件](a11-l-a-i-o-n-top-k.md)
- [过滤条件到 groundtruth 文件名的映射](a12-groundtruth.md)

### C 指标计算与结果

- [Metric 数据类：一组字段装三类用例](a13-metric.md)
- [calc_recall 与 calc_vector_metrics 的集合语义](a14-calc-recall-calc-vector-metrics.md)
- [recall_at 与多档截断](a15-recall-at.md)
- [NDCG / MRR 与 FTS 指标分叉](a16-n-d-c-g-m-r-r.md)
- [conc_qps_list 与最大 QPS](a17-conc-qps-list-q-p-s.md)

### D 索引适配与被测后端

- [DB 枚举与 init_cls 延迟导入](a18-init-cls.md)
- [IndexType / MetricType 的被测对象清单](a19-index-type-metric-type.md)
- [VectorDB 抽象契约：insert/search/optimize](a20-vector-d-b-insert.md)
- [DBCaseConfig.index_param 与 search_param](a21-d-b-case-config-index-param.md)
- [thread_safe 与 copy_for_thread](a22-thread-safe-copy-for-thread.md)
- [payload_profile 与 estimated_bytes_per_query](a23-payload-profile-estimated-bytes-per-query.md)

### E 用例族与云上专项

- [CaseLabel 六类与 run 分派](a24-case-label-run.md)
- [CapacityCase 的无限插入](a25-capacity-case.md)
- [多租户 case 与 tenant_for_id](a26-case-tenant-for-id.md)
- [Cloud Insert 的就绪轮询](b01-cloud-insert.md)
- [Cloud Cold Latency 的冷/温两遍](b02-cloud-cold.md)
- [FTS BM25 case 与过滤器限制](b03-f-t-s-b-m25.md)

### F 执行器与并发装载

- [ConcurrentInsertRunner 的线程池与锁](b04-concurrent-insert-runner.md)
- [ThreadExecutor 与 AsyncExecutor](b05-thread-executor-async-executor.md)
- [部分提交与不可重试错误](b06-topic32.md)
- [RatedMultiThreadingInsertRunner 的按速率提交](b07-rated-multi-threading-insert-runner.md)
- [超时与 kill_proc_tree](b08-kill-proc-tree.md)
- [加载复用键 load_reuse_key](b09-load-reuse-key.md)

### G 延迟、吞吐与结果产物

- [SerialSearchRunner 的逐查询打分](b10-serial-search-runner.md)
- [ground truth 宽度校验与 short groundtruth](b11-ground-truth.md)
- [MultiProcessingSearchRunner 的并发扫描](b12-multi-processing-search-runner.md)
- [HDR Histogram 的延迟聚合](b13-h-d-r-histogram.md)
- [结果 JSON 与敏感字段脱敏](b14-j-s-o-n.md)
- [ResultCollector 按 run_id/db 汇总](b15-result-collector-run-id.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/zilliztech/VectorDBBench`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [vectordbbench 源码仓库](https://github.com/zilliztech/VectorDBBench)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。vectordbbench 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
