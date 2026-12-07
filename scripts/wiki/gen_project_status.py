# -*- coding: utf-8 -*-
"""从 catalog 与候选审阅矩阵生成项目状态账本。

账本只记录「项目到哪一步、下一步做什么」，不重复 catalog 的 stars/license
等元数据。已完成的四个项目直接登记为 indexed，其余 catalog 条目为 planned，
审阅矩阵里的 118 个候选同样是 planned 并标注待取 metadata。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECTS_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from wiki_catalog import parse_catalog

CATALOG_PATH = PROJECTS_ROOT / "docs" / "wiki" / "catalog-projects.yml"
REVIEW_PATH = PROJECTS_ROOT / "docs" / "wiki" / "project-catalog-review.md"
STATUS_PATH = PROJECTS_ROOT / "docs" / "wiki" / "wiki-project-status.yml"

# 已完成 RAG 入库的项目：wiki 目录 slug → 下一动作。
INDEXED_PROJECTS = {
    "postgres": "保持 CI 与 RAG 增量复核",
    "redis": "阶段 0B 入 wiki-rag 后复核引用回源",
    "sqlite": "阶段 0B 入 wiki-rag 后复核引用回源",
    "mysql-server": "阶段 0B 入 wiki-rag 后复核引用回源",
}

# 已完成机制 wiki 但尚未入 RAG 的项目：wiki 目录 slug → 下一动作。
GATES_PASS_PROJECTS = {
    "langgraph": "待阶段 0B 扩展后入 wiki-rag",
    "autogen": "待阶段 0B 扩展后入 wiki-rag",
    "crewai": "待阶段 0B 扩展后入 wiki-rag",
    "metagpt": "待阶段 0B 扩展后入 wiki-rag",
    "openai-agents": "待阶段 0B 扩展后入 wiki-rag",
    "pydantic-ai": "待阶段 0B 扩展后入 wiki-rag",
    "smolagents": "待阶段 0B 扩展后入 wiki-rag",
    "mcp-python-sdk": "待阶段 0B 扩展后入 wiki-rag",
    "browser-use": "待阶段 0B 扩展后入 wiki-rag",
    "openhands": "待阶段 0B 扩展后入 wiki-rag",
    "goose": "待阶段 0B 扩展后入 wiki-rag",
    "open-interpreter": "待阶段 0B 扩展后入 wiki-rag",
    "langchain": "待阶段 0B 扩展后入 wiki-rag",
    "llama-index": "待阶段 0B 扩展后入 wiki-rag",
    "haystack": "待阶段 0B 扩展后入 wiki-rag",
    "lightrag": "待阶段 0B 扩展后入 wiki-rag",
    "graphrag": "待阶段 0B 扩展后入 wiki-rag",
    "ragas": "待阶段 0B 扩展后入 wiki-rag",
    "ragflow": "待阶段 0B 扩展后入 wiki-rag",
    "dify": "待阶段 0B 扩展后入 wiki-rag",
    "vllm": "待阶段 0B 扩展后入 wiki-rag",
    "sglang": "待阶段 0B 扩展后入 wiki-rag",
    "lmdeploy": "待阶段 0B 扩展后入 wiki-rag",
    "llama.cpp": "待阶段 0B 扩展后入 wiki-rag",
    "ollama": "待阶段 0B 扩展后入 wiki-rag",
    "tgi": "待阶段 0B 扩展后入 wiki-rag",
    "triton-server": "待阶段 0B 扩展后入 wiki-rag",
    "deepspeed": "待阶段 0B 扩展后入 wiki-rag",
    "megatron-lm": "待阶段 0B 扩展后入 wiki-rag",
    "transformer-engine": "待阶段 0B 扩展后入 wiki-rag",
    "llama-factory": "待阶段 0B 扩展后入 wiki-rag",
    "kotaemon": "待阶段 0B 扩展后入 wiki-rag",
    "private-gpt": "待阶段 0B 扩展后入 wiki-rag",
    "r2r": "待阶段 0B 扩展后入 wiki-rag",
    "qanything": "待阶段 0B 扩展后入 wiki-rag",
    "verba": "待阶段 0B 扩展后入 wiki-rag",
    "open-webui": "待阶段 0B 扩展后入 wiki-rag",
    "anythingllm": "待阶段 0B 扩展后入 wiki-rag",
    "fastgpt": "待阶段 0B 扩展后入 wiki-rag",
    "faiss": "待阶段 0B 扩展后入 wiki-rag",
    "tigerbeetle": "待阶段 0B 扩展后入 wiki-rag",
    "rocksdb": "待阶段 0B 扩展后入 wiki-rag",
    "duckdb": "待阶段 0B 扩展后入 wiki-rag",
    "clickhouse": "待阶段 0B 扩展后入 wiki-rag",
    "milvus": "待阶段 0B 扩展后入 wiki-rag",
    "onyx": "待阶段 0B 扩展后入 wiki-rag",
    "prometheus": "待阶段 0B 扩展后入 wiki-rag",
    "txtai": "待阶段 0B 扩展后入 wiki-rag",
    "docling": "待阶段 0B 扩展后入 wiki-rag",
    "graphiti": "待阶段 0B 扩展后入 wiki-rag",
    "flashrag": "待阶段 0B 扩展后入 wiki-rag",
    "mem0": "待阶段 0B 扩展后入 wiki-rag",
    "swe-agent": "待阶段 0B 扩展后入 wiki-rag",
    "agno": "待阶段 0B 扩展后入 wiki-rag",
    "flashrank": "待阶段 0B 扩展后入 wiki-rag",
    "ragatouille": "待阶段 0B 扩展后入 wiki-rag",
    "infinity": "待阶段 0B 扩展后入 wiki-rag",
    "marker": "待阶段 0B 扩展后入 wiki-rag",
    "colbert": "待阶段 0B 扩展后入 wiki-rag",
    "pyserini": "待阶段 0B 扩展后入 wiki-rag",
    "vanna": "待阶段 0B 扩展后入 wiki-rag",
    "camel": "待阶段 0B 扩展后入 wiki-rag",
    "ag2": "待阶段 0B 扩展后入 wiki-rag",
    "chroma": "待阶段 0B 扩展后入 wiki-rag",
    "qdrant": "待阶段 0B 扩展后入 wiki-rag",
    "weaviate": "待阶段 0B 扩展后入 wiki-rag",
    "lancedb": "待阶段 0B 扩展后入 wiki-rag",
    "marqo": "待阶段 0B 扩展后入 wiki-rag",
    "usearch": "待阶段 0B 扩展后入 wiki-rag",
    "diskann": "待阶段 0B 扩展后入 wiki-rag",
    "vald": "待阶段 0B 扩展后入 wiki-rag",
    "vespa": "待阶段 0B 扩展后入 wiki-rag",
    "dgraph": "待阶段 0B 扩展后入 wiki-rag",
    "nebula": "待阶段 0B 扩展后入 wiki-rag",
    "janusgraph": "待阶段 0B 扩展后入 wiki-rag",
    "memgraph": "待阶段 0B 扩展后入 wiki-rag",
    "kuzu": "待阶段 0B 扩展后入 wiki-rag",
    "neo4j": "待阶段 0B 扩展后入 wiki-rag",
    "arangodb": "待阶段 0B 扩展后入 wiki-rag",
    "typedb": "待阶段 0B 扩展后入 wiki-rag",
    "orientdb": "待阶段 0B 扩展后入 wiki-rag",
    "terminusdb": "待阶段 0B 扩展后入 wiki-rag",
    "tantivy": "待阶段 0B 扩展后入 wiki-rag",
    "bleve": "待阶段 0B 扩展后入 wiki-rag",
    "meilisearch": "待阶段 0B 扩展后入 wiki-rag",
    "elasticsearch": "待阶段 0B 扩展后入 wiki-rag",
    "typesense": "待阶段 0B 扩展后入 wiki-rag",
    "sonic": "待阶段 0B 扩展后入 wiki-rag",
    "opensearch": "待阶段 0B 扩展后入 wiki-rag",
    "solr": "待阶段 0B 扩展后入 wiki-rag",
    "quickwit": "待阶段 0B 扩展后入 wiki-rag",
    "manticoresearch": "待阶段 0B 扩展后入 wiki-rag",
    "greptimedb": "待阶段 0B 扩展后入 wiki-rag",
    "timescaledb": "待阶段 0B 扩展后入 wiki-rag",
    "victoriametrics": "待阶段 0B 扩展后入 wiki-rag",
    "influxdb": "待阶段 0B 扩展后入 wiki-rag",
    "iotdb": "待阶段 0B 扩展后入 wiki-rag",
    "questdb": "待阶段 0B 扩展后入 wiki-rag",
    "zookeeper": "待阶段 0B 扩展后入 wiki-rag",
    "m3": "待阶段 0B 扩展后入 wiki-rag",
    "openobserve": "待阶段 0B 扩展后入 wiki-rag",
    "tdengine": "待阶段 0B 扩展后入 wiki-rag",
    "kafka": "待阶段 0B 扩展后入 wiki-rag",
    "nats": "待阶段 0B 扩展后入 wiki-rag",
    "bookkeeper": "待阶段 0B 扩展后入 wiki-rag",
}

WIKI_ROOT = PROJECTS_ROOT / "docs" / "wiki" / "projects"

# catalog 名与 wiki 目录名不同时，把 catalog 名登记为别名，供 ingest 与 CI 反查。
def _aliases_for(name, slug):
    return [name] if name != slug else []


# catalog 名与 wiki 目录名不一致且无法靠后缀规则推出的显式映射。
WIKI_DIR_ALIASES = {
    "sqlite3": "sqlite",
    "mysql": "mysql-server",
    "haystack-ai": "haystack",
}


def _wiki_dir_for(name):
    """catalog 名 → 实际 wiki 目录 slug；没有可用 wiki 目录时返回 None。"""
    candidates = [WIKI_DIR_ALIASES.get(name), name, name + "-server"]
    for slug in candidates:
        if slug and (WIKI_ROOT / slug / "_manifest.yml").is_file():
            return slug
    # catalog 用了带 -server 的名字、wiki 目录用了裸名（或反之）时兜一层。
    stripped = name[:-7] if name.endswith("-server") else None
    if stripped and (WIKI_ROOT / stripped / "_manifest.yml").is_file():
        return stripped
    return None


def build_entries():
    catalog = parse_catalog(CATALOG_PATH.read_text(encoding="utf-8"))

    entries = []
    for item in catalog:
        name = item["name"]
        # 状态由磁盘上的 wiki 目录事实推出，不靠手写清单断言「完成」。
        slug = _wiki_dir_for(name) or name
        if slug in INDEXED_PROJECTS:
            state, next_action = "indexed", INDEXED_PROJECTS[slug]
        elif slug in GATES_PASS_PROJECTS:
            state, next_action = "gates-pass", GATES_PASS_PROJECTS[slug]
        else:
            next_action, state = "待源码盘点与机制 wiki 生产", "planned"
        entries.append({
            "slug": slug,
            "repo": item["repo"],
            "state": state,
            "next_action": next_action,
            "aliases": _aliases_for(name, slug),
            "_model": item["model"],
        })

    # 候选矩阵已于 2026-11-29 并入 catalog（118 条全部入册），因此账本只按
    # catalog 逐条生成；再按候选追加会造成 slug/repo 重复。
    return entries


def dump_status(entries):
    lines = ["projects:"]
    for entry in sorted(entries, key=lambda e: (_model_rank(e["_model"]), e["slug"])):
        lines.append("  - slug: %s" % entry["slug"])
        lines.append("    model: %s" % entry["_model"])
        lines.append("    repo: %s" % entry["repo"])
        lines.append("    state: %s" % entry["state"])
        lines.append("    next_action: %s" % entry["next_action"])
        if entry["aliases"]:
            lines.append("    aliases: [%s]" % ", ".join(entry["aliases"]))
    return "\n".join(lines) + "\n"


def _model_rank(model):
    return (model.startswith("ai/"), model)


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成项目状态账本")
    parser.add_argument("--status", type=Path, default=STATUS_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    entries = build_entries()
    text = dump_status(entries)
    if args.dry_run:
        print(text)
        return 0
    args.status.write_text(text, encoding="utf-8", newline="\n")
    print("已写账本条目:", len(entries), "→", args.status)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
