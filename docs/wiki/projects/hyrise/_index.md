---
project: hyrise
page_type: overview
display_name: hyrise
repo: https://github.com/hyrise/hyrise
license: MIT
language: C++
stars: 871
stars_as_of: 2026-11-29
refs:
  - path: src/lib/storage/table.hpp
    symbols: [TableStatistics]
  - path: src/lib/storage/mvcc_data.hpp
    symbols: [MvccData]
  - path: src/lib/storage/value_segment.hpp
    symbols: [ValueSegment]
  - path: src/lib/storage/dictionary_segment.hpp
    symbols: [BaseCompressedVector]
---

# hyrise

## 一句话职责

hyrise 的机制参考页：覆盖它在 8 个机制分组里的 43 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（43 篇 / 8 组）

### A 表、Chunk 与列存布局

- [Table 的水平切分与 chunk 容器](a01-table-chunk.md)
- [Chunk 的段容器与 DEFAULT_SIZE 预算](a02-chunk-d-e-f-a-u-l-t--s-i-z-e.md)
- [ValueSegment 的值与 NULL 分离](a03-value-segment-n-u-l-l.md)
- [ReferenceSegment 的位置列表间接层](a04-reference-segment.md)
- [get_chunk 的空指针与物理删除](a05-get-chunk.md)

### B 段编码与压缩

- [EncodingType 与数据类型支持矩阵](a06-encoding-type.md)
- [DictionaryEncoder 的字典与 NULL 值 id](a07-dictionary-encoder-n-u-l-l.md)
- [FixedWidthInteger 与 BitPacking 向量压缩](a08-fixed-width-integer-bit-packing.md)
- [FrameOfReference 的分块最小值与 offset](a09-frame-of-reference-offset.md)
- [RunLength 的三个向量与 end_positions](a10-run-length-end-positions.md)
- [FixedStringDictionary 定长字符串字典](a11-fixed-string-dictionary.md)
- [LZ4 预训练字典与分块压缩](a12-l-z4.md)

### C 编码调度与压缩任务

- [ChunkEncoder 的 re-encode 与 early-exit](a13-chunk-encoder-encode.md)
- [auto_select_chunk_encoding_spec 的类型推导](a14-auto-select-chunk-encoding-spec.md)
- [ChunkCompressionTask 后台编码](a15-chunk-compression-task.md)
- [Chunk 迁移到 NUMA 内存资源](a16-chunk-n-u-m-a.md)

### D MVCC 与事务

- [MvccData 的 begin/end/tid 三向量](a17-mvcc-data-begin.md)
- [TransactionManager 的快照分配与提交顺序](a18-transaction-manager.md)
- [TransactionPhase 的六态与冲突回滚](a19-transaction-phase.md)
- [Validate 的可见性布尔式](a20-validate.md)
- [Validate 的整 chunk 快捷路径](a21-validate-chunk.md)
- [Insert 的两阶段行分配与数据写入](a22-insert.md)
- [Delete 的 CAS tid 加锁与提交](a23-delete-c-a-s.md)

### E 算子与执行引擎

- [TableScan 的 impl 选择与无损转型](a24-table-scan-impl.md)
- [字典段扫描的上下界与早停](a25-topic25.md)
- [有序段扫描的二分与 NULL 裁剪](a26-n-u-l-l.md)
- [PosList 的 single-chunk 快捷与共享](b01-pos-list-single.md)
- [IndexScan 与 PartialHashIndex 的哈希索引](b02-index-scan-partial-hash-index.md)
- [算子按 chunk 起 JobTask 的阈值](b03-chunk-job-task.md)

### F 优化器

- [Optimizer 的规则链与 LQP 校验](b04-optimizer-l-q-p.md)
- [ChunkPruningRule 的谓词裁剪链](b05-chunk-pruning-rule.md)
- [多谓词链的 ChunkID 交集](b06-chunk-i-d.md)
- [IndexScanRule 的阈值判定](b07-index-scan-rule.md)
- [非相关子查询的动态裁剪](b08-topic34.md)

### G 调度与 SQL 管线

- [NodeQueueScheduler 的每核队列与 work stealing](b09-node-queue-scheduler-work.md)
- [任务分组与组数自适应](b10-topic36.md)
- [TaskQueue 的优先级与 steal 回退](b11-task-queue-steal.md)
- [SQLPipelineStatement 的 parse 到执行](b12-s-q-l-pipeline-statement-parse.md)
- [LQP 与 PQP 计划缓存](b13-l-q-p-p-q-p.md)

### H 清理、约束与统计

- [MvccDeletePlugin 的两段式清理](b14-mvcc-delete-plugin.md)
- [软约束与 UCC 发现插件](b15-u-c-c.md)
- [TableStatistics 与基数估计](b16-table-statistics.md)
- [CSV 导入与类型转换](b17-c-s-v.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/hyrise/hyrise`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [hyrise 源码仓库](https://github.com/hyrise/hyrise)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。hyrise 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
