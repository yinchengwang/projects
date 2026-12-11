# -*- coding: utf-8 -*-
"""40 个盘点项目的跨项目质量门禁。

**为什么不写进各自的 `test_*_features.py`**：这些断言与具体项目无关，
放进逐项目测试会把同一段代码复制 40 份，新增项目还必须记得补一份。

本文件只有两类断言，处置方式**刻意不同**：

1. **图标题唯一性（硬门禁）**。精度高、误报低：跨特性逐字重复与
   ≥0.88 近似重复基本都是「一条机制拆成两页」的真缺陷。历史上 mem0、
   quivr、megatron、redpanda、flink 都栽在这里，而 `同一特性不重复用同一骨架`
   只管同特性内，跨特性完全没人管。

2. **正文标识符真实性（只报告，不断言）**。工具在 `wiki_plan_symbols`，
   用法见下方 `report_plan_symbols()`。**刻意不设成硬门禁**：把 40 个项目
   全量跑下来会报出 300+ 条「缺口」，其中大部分是假阳性——
     - SQL 函数名字符串（`match_positions`）不进 `.c` 语料
     - 复合名子串（`InsertColumn` 是 `PGrnWALRecordInsertColumnValueBuffer` 的一段）
     - 概念性写法（`camelCase`、`stepN` 是示意占位符）
     - 正常缩写（`BwdArgs`、`FwdArgs`）
   一个满屏红、需要人工逐条甄别的门禁，最终命运是被 `@unittest.skip` 掉。
   所以它保持为**诊断工具**，由实现者在写完清单后主动跑一遍、挑真缺口修。
"""
import importlib
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import repo_index
import wiki_figure_unique as FU
import wiki_plan_symbols as PS

# slug（模块名）→ 源码仓名（repo_index 的目录名）。不同形时才需要列。
SOURCE_REPO = {
    "pg_cron": "pg-cron",
    "pg_partman": "pg-partman",
    "rabbitmq_server": "rabbitmq-server",
    "rag_anything": "rag-anything",
    "cognita_main": "cognita-main",
    "hipporag_main": "HippoRAG-main",
    "kag_master": "KAG-master",
    "openrag_main": "openrag-main",
    "quivr_main": "quivr-main",
    "transformer_engine": "TransformerEngine",
    "deepspeed": "DeepSpeed",
    "megatron_lm": "Megatron-LM",
    "tgi": "text-generation-inference",
}

# 本轮盘点的 40 个项目，按设计文档批次顺序。
PROJECTS = (
    "pgvector", "pg_cron", "pgsodium", "pgaudit",
    "pg_ivm", "pg_tle", "pgmq", "pg_partman",
    "pglogical", "pg_duckdb", "pgroonga", "litefs",
    "boltdb", "ejdb", "rabbitmq_server", "mem0",
    "sysbench", "browsergym", "vectordbbench", "typechat",
    "agents", "agentlite", "deepep",
    "rag_anything", "cognita_main", "hipporag_main", "kag_master",
    "openrag_main", "quivr_main",
    "hyrise", "transformer_engine", "deepspeed", "tgi",
    "pulsar", "artemis", "megatron_lm",
    "materialize", "risingwave", "redpanda", "flink",
)

# 正文里允许出现、但不属于「本仓源码标识符」的词。
#
# 两类：通用技术缩写与协议名；图骨架名与项目外产品名（对照对象，非本仓符号）。
GLOBAL_ALLOW = frozenset({
    # 通用缩写
    "API", "SQL", "JSON", "HTTP", "HTTPS", "TCP", "UDP", "RPC", "GRPC",
    "CPU", "GPU", "RAM", "SSD", "NVMe", "NVM", "DMA", "TLB", "NUMA",
    "URL", "URI", "UUID", "TTL", "CRC", "SHA", "MD5", "AES", "RSA",
    "UTF", "ASCII", "YAML", "TOML", "CSV", "XML", "HTML", "CSS", "DOM",
    "ARN", "AWS", "GCP", "S3", "GCS", "ID", "IDs", "IO", "OS", "VM",
    "LRU", "LFU", "FIFO", "LIFO", "MVCC", "WAL", "FSM", "OOM",
    "DFS", "BFS", "LSN", "XID", "TID", "PID", "FUSE", "CRDT", "RAFT",
    "JVM", "JIT", "AOT", "LLVM", "SIMD", "FPGA", "RDMA", "NVSHMEM",
    "FP8", "FP16", "BF16", "FP32", "FP64", "INT8", "INT4", "NF4",
    "KV", "MoE", "FFN", "MLP", "LLM", "RAG", "SFT", "RLHF", "DPO",
    "ZSTD", "GZIP", "LZ4", "SNAPPY", "BROTLI", "XXH", "CRC32",
    "YCSB", "TPCC", "TPCH", "QPS", "TPS", "P99", "P50", "P95",
    # 图骨架名（与 wiki_schema.VIZ_KINDS 同名，出现在正文里是分类标签）
    "struct-layout", "array-segments", "space-scale", "matrix-grid",
    "graph-relate", "tree-ops", "layer-graph", "arch-layers",
    "cache-hierarchy", "step-machine", "state-diff", "flow-chart",
    "trace-path", "sequence-diagram", "timeline-gantt",
    "collection-state", "curve-plot",
    # 外部门户/产品/标准名（作为对照对象出现）
    "Kafka", "Pulsar", "RabbitMQ", "Artemis", "RocksDB", "LevelDB",
    "SQLite", "PostgreSQL", "MySQL", "Redis", "Memcached", "LMDB",
    "Aerospike", "MongoDB", "Elasticsearch", "OpenSearch", "DuckDB",
    "ClickHouse", "Flink", "Spark", "Beam", "Hadoop", "HBase",
    "Kubernetes", "Docker", "Consul", "Etcd", "ZooKeeper",
    "PyTorch", "TensorFlow", "JAX", "CUDA", "cuDNN", "NCCL", "MPI",
    "HuggingFace", "Transformers", "vLLM", "SGLang", "DeepSpeed",
    "Megatron", "FAISS", "HNSW", "IVF", "DiskANN", "ScaNN", "Annoy",
    "Playwright", "Selenium", "Puppeteer", "OpenAI", "Anthropic",
    "LangChain", "LlamaIndex", "LightRAG", "GraphRAG", "HippoRAG",
    "RAGFlow", "Quivr", "OpenRAG", "Cognita", "mem0",
    # 示意占位符（正文里明确标注为「示意」的写法）
    "camelCase", "snake_case", "stepN", "ClassName", "PythonClass",
})


def _load(slug):
    return importlib.import_module(slug + "_features")


def report_plan_symbols(slugs=PROJECTS, verbose=True):
    """诊断：跑 40 个项目的正文标识符审计，返回 {slug: [缺口]}。

    **不是门禁**，供实现者写完清单后主动调用。用法：
        py -3 -c "import test_all_plans_quality as T; T.report_plan_symbols()"
    """
    report = {}
    for slug in slugs:
        repo = SOURCE_REPO.get(slug, slug)
        root = repo_index.path_for(repo)
        if not root or not os.path.isdir(str(root)):
            continue
        module = _load(slug)
        missing = PS.audit(module, str(root), allowlist=GLOBAL_ALLOW)
        if missing:
            report[slug] = missing
            if verbose:
                print(f"{slug}: {len(missing)} 条待人工甄别")
                print(f"    {missing}")
    if verbose:
        total = sum(len(v) for v in report.values())
        print(f"-- 共 {total} 条，涉及 {len(report)} 个项目；逐条判断是真臆造还是假阳性")
    return report


class TestFigureTitleUnique(unittest.TestCase):
    """跨特性图标题不得逐字重复，也不得只换一个虚词就复用。"""

    def test_没有跨特性的逐字重复标题(self):
        failures = []
        for slug in PROJECTS:
            module = _load(slug)
            for feature_a, title, feature_b in FU.exact_duplicates(module):
                failures.append(f"{slug}: 「{title}」同时出现在「{feature_a}」与「{feature_b}」")
        self.assertEqual(failures, [], "图标题跨特性逐字重复：\n" + "\n".join(failures))

    def test_没有跨特性的近似重复标题(self):
        failures = []
        for slug in PROJECTS:
            module = _load(slug)
            for feature_a, title_a, feature_b, title_b, score in FU.near_duplicates(module):
                failures.append(
                    f"{slug} ({score}): 「{feature_a}」的「{title_a}」"
                    f" ≈ 「{feature_b}」的「{title_b}」"
                )
        self.assertEqual(failures, [], "图标题跨特性近似重复：\n" + "\n".join(failures))


if __name__ == "__main__":
    unittest.main()
