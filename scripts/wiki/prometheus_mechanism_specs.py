# -*- coding: utf-8 -*-
"""Prometheus 机制清单（时序数据库）。

盘点范围：769 个 go 文件、约 41.8 万行
（`tsdb/` 6.3 万、`storage/remote/` 3.1 万、`promql/` 2.7 万、
`web/api/` 2.3 万、`scrape/` 2.2 万、`model/textparse/` 2.1 万、
`promql/parser/` 1.65 万、`tsdb/chunkenc/` 1.45 万、
`model/histogram/` 1.2 万）。

Prometheus 是「拉取式时序数据库 + PromQL 查询引擎」，核心在三条主线：

1. **写入侧（TSDB）**：`Head`（内存头）+ WAL + `XORChunk` 压缩 + `Block` 落盘 +
   `Compactor` 后台压缩，处理乱序样本（OOO）、native histogram；
2. **查询侧（PromQL）**：`Parser` → AST → `Engine.exec`，向量化地执行即时/范围查询；
3. **采集与远端**：`scrapeLoop` 按目标拉取并解析文本协议，
   `storage/remote` 用 `Encode` 把样本发给远端存储。

**对主核的价值**：**主核 `engine/db/` 是 PostgreSQL 风格的 OLTP 内核，
Prometheus 则是「面向时间的、append-only、按 series 组织」的 OLAP 特例**——
**两种存储模型的对照能揭示「索引/压缩/保留策略」的不同取舍**。

源码锚点：`prometheus@99c9656`（`.cache/repos/prometheus`）。
"""

GROUP_ORDER = [
    "A-时序存储头与 WAL",
    "B-块与压缩",
    "C-查询引擎",
    "D-采集与远端",
    "E-数据模型",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-时序存储头与 WAL",
        "feature": "tsdb-head",
        "title": "时序存储头",
        "page_file": "a01-tsdb-head.md",
        "boundary": "负责内存中最近样本的写入与查询；不负责落盘块、不负责查询语法。",
        "refs": [
            {"path": "./tsdb/head.go", "symbols": ["Head", "append"]},
            {"path": "./tsdb/db.go", "symbols": ["DB", "Head", "Open"]},
        ],
    },
    {
        "feature_group": "A-时序存储头与 WAL",
        "feature": "wal",
        "title": "预写日志",
        "page_file": "a02-wal.md",
        "boundary": "负责崩溃恢复与样本回放；不负责压缩、不负责查询。",
        "refs": [
            {"path": "./tsdb/head_wal.go", "symbols": ["WAL", "wal"]},
        ],
    },
    {
        "feature_group": "B-块与压缩",
        "feature": "block",
        "title": "不可变块",
        "page_file": "b01-block.md",
        "boundary": "负责把头部数据冻结成不可变落盘块；不负责内存写入、不负责压缩调度。",
        "refs": [
            {"path": "./tsdb/block.go", "symbols": ["Block", "blockChunkReader"]},
        ],
    },
    {
        "feature_group": "B-块与压缩",
        "feature": "compaction",
        "title": "后台压缩",
        "page_file": "b02-compaction.md",
        "boundary": "负责合并小块、执行保留策略；不负责实时写入、不负责查询解析。",
        "refs": [
            {"path": "./tsdb/compact.go", "symbols": ["Compactor", "compact"]},
        ],
    },
    {
        "feature_group": "C-查询引擎",
        "feature": "xor-chunk",
        "title": "XOR 块编码",
        "page_file": "c01-xor-chunk.md",
        "boundary": "负责浮点样本的时间/值差分压缩；不负责 WAL、不负责查询。",
        "refs": [
            {"path": "./tsdb/chunkenc/xor.go", "symbols": ["XORChunk", "Appender"]},
        ],
    },
    {
        "feature_group": "C-查询引擎",
        "feature": "promql-engine",
        "title": "PromQL 引擎",
        "page_file": "c02-promql-engine.md",
        "boundary": "负责执行已解析的查询 AST；不负责语法解析、不负责采集。",
        "refs": [
            {"path": "./promql/engine.go", "symbols": ["Engine", "exec", "EvalStmt"]},
        ],
    },
    {
        "feature_group": "C-查询引擎",
        "feature": "promql-parser",
        "title": "PromQL 解析器",
        "page_file": "c03-promql-parser.md",
        "boundary": "负责把查询文本解析成 AST；不负责执行、不负责存储。",
        "refs": [
            {"path": "./promql/parser/parse.go", "symbols": ["ParseExpr", "Parser"]},
        ],
    },
    {
        "feature_group": "D-采集与远端",
        "feature": "scrape",
        "title": "拉取采集循环",
        "page_file": "d01-scrape.md",
        "boundary": "负责按目标拉取并解析指标；不负责存储查询、不负责远端写入。",
        "refs": [
            {"path": "./scrape/scrape.go", "symbols": ["scrapeLoop"]},
        ],
    },
    {
        "feature_group": "D-采集与远端",
        "feature": "remote-codec",
        "title": "远端存储编解码",
        "page_file": "d02-remote-codec.md",
        "boundary": "负责样本与远端协议之间的转换；不负责本地存储、不负责采集。",
        "refs": [
            {"path": "./storage/remote/codec.go", "symbols": ["Encode"]},
        ],
    },
    {
        "feature_group": "E-数据模型",
        "feature": "labels-histogram",
        "title": "标签与直方图",
        "page_file": "e01-labels-histogram.md",
        "boundary": "负责序列身份（标签集）与直方图样本的内存表示；不负责查询、不负责 I/O。",
        "refs": [
            {"path": "./model/labels/labels_common.go", "symbols": ["Labels", "Builder"]},
            {"path": "./model/histogram/histogram.go", "symbols": ["Histogram"]},
        ],
    },
]
