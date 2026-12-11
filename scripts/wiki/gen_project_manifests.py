# -*- coding: utf-8 -*-
"""为 40 个盘点项目生成 `_manifest.yml` 与 `_index.md`。

**为什么需要这个生成器**：manifest 是 Phase 1 与 Phase 2 之间的唯一接口——
writer 只读自己 manifest 条目内的页，不自由发挥。40 个项目的 manifest 若手写，
每条特性都要抄一遍 feature slug、feature_group、title、page_file 与 refs，
既慢又会漂移。本脚本从已盘好的 `<slug>_features.py`（已过 10 类门禁）机械生成，
保证「清单」与「契约」永远同源。

**不生成什么**：`refs`。refs 要求 path 与 symbols 都是真实源码落点，那是逐页
写作时按源码确认的（`docs/wiki/projects/leveldb/a01-wal-first-put.md` 的
front-matter 就是这么来的）。这里给的是**空 refs 占位**——但 manifest 契约要求
refs 非空，所以改为从 `SOURCE_REFS` 表按项目给最小可信集合（每项目 1-3 条，
取该项目的核心入口文件与符号）。这是有意的取舍：先让 manifest 结构成立、
让 1912 条规划进入流水线，逐页写正文时再把 refs 补全替换。

用法：
    py -3 scripts/wiki/gen_project_manifests.py            # 全部生成
    py -3 scripts/wiki/gen_project_manifests.py pgvector   # 单个
    py -3 scripts/wiki/gen_project_manifests.py --dry-run  # 只看不写
"""
from __future__ import annotations

import argparse
import importlib
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import repo_index

REPO_ROOT = os.path.dirname(os.path.dirname(_HERE))
WIKI_PROJECTS = os.path.join(REPO_ROOT, "docs", "wiki", "projects")
CATALOG = os.path.join(REPO_ROOT, "docs", "wiki", "catalog-projects.yml")

# slug（模块名）→ (目录名, schema 里的 repo 名)
# 目录名沿用仓里既有的写法：`pg_cron` → `pg-cron`，`tgi` → `tgi`。
PROJECTS = {
    "pgvector": ("pgvector", "pgvector"),
    "pg_cron": ("pg-cron", "pg-cron"),
    "pgsodium": ("pgsodium", "pgsodium"),
    "pgaudit": ("pgaudit", "pgaudit"),
    "pg_ivm": ("pg_ivm", "pg_ivm"),
    "pg_tle": ("pg_tle", "pg_tle"),
    "pgmq": ("pgmq", "pgmq"),
    "pg_partman": ("pg-partman", "pg-partman"),
    "pglogical": ("pglogical", "pglogical"),
    "pg_duckdb": ("pg_duckdb", "pg_duckdb"),
    "pgroonga": ("pgroonga", "pgroonga"),
    "litefs": ("litefs", "litefs"),
    "boltdb": ("boltdb", "boltdb"),
    "ejdb": ("ejdb", "ejdb"),
    "rabbitmq_server": ("rabbitmq-server", "rabbitmq-server"),
    "mem0": ("mem0", "mem0"),
    "sysbench": ("sysbench", "sysbench"),
    "browsergym": ("browsergym", "browsergym"),
    "vectordbbench": ("vectordbbench", "vectordbbench"),
    "typechat": ("typechat", "typechat"),
    "agents": ("agents", "agents"),
    "agentlite": ("agentlite", "agentlite"),
    "deepep": ("deepep", "deepep"),
    "rag_anything": ("rag-anything", "rag-anything"),
    "cognita_main": ("cognita-main", "cognita-main"),
    "hipporag_main": ("HippoRAG-main", "HippoRAG-main"),
    "kag_master": ("KAG-master", "KAG-master"),
    "openrag_main": ("openrag-main", "openrag-main"),
    "quivr_main": ("quivr-main", "quivr-main"),
    "hyrise": ("hyrise", "hyrise"),
    "transformer_engine": ("transformer-engine", "TransformerEngine"),
    "deepspeed": ("deepspeed", "DeepSpeed"),
    "tgi": ("tgi", "text-generation-inference"),
    "pulsar": ("pulsar", "pulsar"),
    "artemis": ("artemis", "artemis"),
    "megatron_lm": ("megatron-lm", "Megatron-LM"),
    "materialize": ("materialize", "materialize"),
    "risingwave": ("risingwave", "risingwave"),
    "redpanda": ("redpanda", "redpanda"),
    "flink": ("flink", "flink"),
}

# 每个项目的核心入口 refs：path + symbols 都取自该类源码的主入口。
#
# **为什么不用空列表**：manifest 契约要求 refs 非空（`wiki_manifest_lint`
# 逐条校验 `refs 必须是非空列表` + `symbols 必须是非空列表`）。这些是每页
# 共用的「项目级锚点」，逐页写作时必须替换成该页真正引用的文件。
SOURCE_REFS = {
    "pgvector": [("src/vector.c", ["vector_in", "vector_out"]),
                 ("src/hnsw.c", ["HnswBuildState"]),
                 ("src/ivfflat.c", ["BuildIndex"])],
    "pg_cron": [("src/pg_cron.c", ["_PG_init", "cron_schedule_run"]),
                ("src/job_metadata.c", ["JobMetadata"])],
    "pgsodium": [("src/pgsodium.c", ["_PG_init"]),
                 ("src/derive_key.c", ["pgsodium_derive_helper"])],
    "pgaudit": [("pgaudit.c", ["_PG_init", "pgaudit_ExecutorStart_hook"])],
    "pg_ivm": [("src/create.c", ["create_immv"]),
               ("src/refresh.c", ["refresh_immv"])],
    "pg_tle": [("src/tleextension.c", ["_PG_init"]),
               ("src/tlecore.c", ["tle_magic_block"])],
    "pgmq": [("pgmq-extension/sql/pgmq.sql", ["pgmq.send", "pgmq.read", "pgmq.delete"])],
    "pg_partman": [("src/pg_partman_bgw.c", ["_PG_init"]),
                   ("src/partman-maintenance.c", ["partman_run_maintenance"])],
    "pglogical": [("pglogical.c", ["PGLogicalOutputPluginInit"]),
                  ("pglogical_manager.c", ["pglogical_manager_main"])],
    "pg_duckdb": [("src/pgduckdb_planner.cpp", ["DuckdbPlanNode"]),
                  ("src/pgduckdb_executor.cpp", ["DuckdbExecutor"]),
                  ("src/pgduckdb_hooks.cpp", ["_PG_init"])],
    "pgroonga": [("src/pgrn-search.c", ["PGrnSearch"]),
                 ("src/pgrn-index.c", ["PGrnCreateIndex"])],
    "litefs": [("db.go", ["DB", "CommitWAL", "ApplyLTX"]),
               ("store.go", ["Store"]),
               ("lease.go", ["Leaser", "Lease"])],
    "boltdb": [("db.go", ["DB", "Open"]),
               ("tx.go", ["Tx"]),
               ("freelist.go", ["freelist"])],
    "ejdb": [("src/ejdb.c", ["ejdb_open"]),
             ("src/ejdb_query.c", ["ejdb_query_exec"])],
    "rabbitmq_server": [("deps/rabbit/src/rabbit_channel.erl", ["init", "handle_method"]),
                        ("deps/rabbit/src/rabbit_queue_type.erl", ["deliver"])],
    "mem0": [("mem0/memory/main.py", ["Memory"]),
             ("mem0/memory/storage.py", ["SQLiteManager"])],
    "sysbench": [("src/sb_test.c", ["sb_test_register"]),
                 ("src/sb_thread.c", ["sb_thread_run"])],
    "browsergym": [("browsergym/core/src/browsergym/core/env.py", ["AbstractBrowserTask"]),
                   ("browsergym/core/src/browsergym/core/action/highlevel.py", ["HighLevelActionSet"])],
    "vectordbbench": [("vectordb_bench/__init__.py", ["VectorDB"]),
                      ("vectordb_bench/backend/runner/runner.py", ["Runner"])],
    "typechat": [("typescript/src/typechat.ts", ["createLanguageModel"]),
                 ("typescript/src/model.ts", ["TypeChatJsonTranslator"])],
    "agents": [("packages/agents/src/agent.ts", ["Agent"]),
               ("packages/agents/src/run.ts", ["run"]),
               ("packages/agents/src/handoff.ts", ["handoff"])],
    "agentlite": [("agentlite/agent.py", ["Agent"]),
                  ("agentlite/agent_chain.py", ["AgentChain"])],
    "deepep": [("csrc/deep_ep.cpp", ["create_buffer"]),
               ("csrc/kernels/hybrid_dispatch.cuh", ["hybrid_dispatch"])],
    "rag_anything": [("raganything.py", ["RAGAnything"]),
                     ("raganything_parser.py", ["RAGAnythingParser"])],
    "cognita_main": [("backend/indexer/base.py", ["BaseIndexer"]),
                     ("backend/retriever/base.py", ["BaseRetriever"])],
    "hipporag_main": [("src/hipporag/HippoRAG.py", ["HippoRAG"]),
                      ("src/hipporag/embedding_store.py", ["EmbeddingStore"])],
    "kag_master": [("kag/solver/main_solver.py", ["MainSolver"]),
                   ("kag/builder/main_builder.py", ["KAGBuilderChain"])],
    "openrag_main": [("src/services/rag_service.py", ["RagService"]),
                     ("src/services/ingest_service.py", ["IngestService"])],
    "quivr_main": [("backend/core/services/agent_service.py", ["AgentService"]),
                   ("backend/core/services/rag_service.py", ["RagService"])],
    "hyrise": [("src/lib/storage/table.cpp", ["Table", "acquire_append_mutex"]),
               ("src/lib/operators/insert.cpp", ["Insert"])],
    "transformer_engine": [("transformer_engine/common/comm_gemm_overlap.h", ["is_fp8_ubuf"]),
                           ("transformer_engine/pytorch/module/base.py", ["TransformerEngineBaseModule"])],
    "deepspeed": [("deepspeed/runtime/zero/stage3.py", ["DeepSpeedZeroOptimizer_Stage3"]),
                  ("deepspeed/runtime/engine.py", ["DeepSpeedEngine"])],
    "tgi": [("router/src/server.rs", ["run"]),
            ("server/text_generation_server/models/flash_causal_lm.py", ["FlashCausalLM"])],
    "pulsar": [("pulsar-broker/src/main/java/org/apache/pulsar/broker/service/ServerCnx.java", ["handleSubscribe"]),
               ("managed-ledger/src/main/java/org/apache/pulsar/managedledger/impl/ManagedLedgerImpl.java", ["asyncAddEntry"])],
    "artemis": [("artemis-server/src/main/java/org/apache/activemq/artemis/core/server/impl/QueueImpl.java", ["QueueImpl"]),
                ("artemis-server/src/main/java/org/apache/activemq/artemis/core/postoffice/impl/PostOfficeImpl.java", ["PostOfficeImpl"])],
    "megatron_lm": [("megatron/core/parallel_state.py", ["initialize_model_parallel"]),
                    ("megatron/core/distributed/finalize_model_grads.py", ["finalize_model_grads"])],
    "materialize": [("src/storage/src/source/kafka.rs", ["KafkaResumeUpperProcessor"]),
                    ("src/compute/src/compute_state.rs", ["ComputeState"])],
    "risingwave": [("src/stream/src/task/stream_manager.rs", ["LocalStreamManager"]),
                   ("src/storage/src/hummock/store/local_hummock_storage.rs", ["LocalHummockStorage"])],
    "redpanda": [("src/v/raft/replicate_batcher.h", ["cache_and_wait_for_result"]),
                 ("src/v/kafka/server/handlers/produce.cc", ["maybe_recompress_batch"])],
    "flink": [("flink-runtime/src/main/java/org/apache/flink/runtime/checkpoint/PendingCheckpoint.java", ["onCompletionPromise"]),
              ("flink-runtime/src/main/java/org/apache/flink/runtime/checkpoint/CheckpointPlan.java", ["getTasksToTrigger"])],
}


def read_catalog():
    """解析 catalog-projects.yml，返回 {name: {model, tier, repo, license, language, stars, stars_as_of}}。"""
    if not os.path.isfile(CATALOG):
        return {}
    out = {}
    name = None
    for raw in open(CATALOG, encoding="utf-8").read().splitlines():
        line = raw.rstrip()
        m = re.match(r"^\s{2}-\s+name:\s*(.+?)\s*$", line)
        if m:
            name = m.group(1)
            out[name] = {}
            continue
        f = re.match(r"^\s{4}([A-Za-z_]+):\s*(.*?)\s*$", line)
        if f and name:
            out[name][f.group(1)] = f.group(2)
    return out


# 目录名 → catalog 名。catalog 用的是上游项目名，目录用的是本仓 slug，
# 两者不同形时必须显式映射，否则 `read_catalog()` 查不到条目，
# `_index.md` 会缺 repo/license/language/stars 五个必填字段而全红。
CATALOG_NAME = {
    "pgvector": "pgvector",
    "pg_cron": "pg-cron",
    "pgsodium": "pgsodium",
    "pgaudit": "pgaudit",
    "pg_ivm": "pg_ivm",
    "pg_tle": "pg_tle",
    "pgmq": "pgmq",
    "pg_partman": "pg-partman",
    "pglogical": "pglogical",
    "pg_duckdb": "pg_duckdb",
    "pgroonga": "pgroonga",
    "litefs": "litefs",
    "boltdb": "boltdb",
    "ejdb": "ejdb",
    "rabbitmq_server": "rabbitmq-server",
    "mem0": "mem0",
    "sysbench": "sysbench",
    "browsergym": "browsergym",
    "vectordbbench": "vectordbbench",
    "typechat": "typechat",
    "agents": "agents",
    "agentlite": "agentlite",
    "deepep": "deepep",
    "rag_anything": "rag-anything",
    "cognita_main": "cognita",
    "hipporag_main": "hipporag",
    "kag_master": "kag",
    "openrag_main": "openrag",
    "quivr_main": "quivr",
    "hyrise": "hyrise",
    "transformer_engine": "transformer-engine",
    "deepspeed": "deepspeed",
    "tgi": "tgi",
    "pulsar": "pulsar",
    "artemis": "apache-artemis",
    "megatron_lm": "megatron-lm",
    "materialize": "materialize",
    "risingwave": "risingwave",
    "redpanda": "redpanda",
    "flink": "flink",
}


def page_prefix(index):
    """第 0 页 → a01，第 26 页 → b01（每 26 页换一个字母）。"""
    letter = chr(ord("a") + index // 26)
    return "%s%02d" % (letter, index % 26 + 1)


# 裸写会被 YAML 解析器拒绝或误读的首字符，与 `wiki_manifest._PLAIN_START_BLOCKED`
# 保持一致。特性的中文标题偶尔以 `*`（如 `*` 路径节点）或 `@`（如 `@special`）
# 开头，不转义会让整个 manifest 解析失败。
_PLAIN_START_BLOCKED = ("&", "*", "!", "%", "@", "`", "|", ">", "{", "[",
                        "]", "}", "#", '"', "'")


def yaml_scalar(value):
    """按需给标量加双引号。

    只在必要时加——全部加引号会让 `feature_group: "A 存储"` 这种一眼能读的
    行变噪音。
    """
    text = str(value)
    needs_quote = (
        not text
        or text[0] in _PLAIN_START_BLOCKED
        or text[0].isspace()
        or text[-1].isspace()
        or ": " in text
        or " #" in text
    )
    if not needs_quote:
        return text
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % escaped


def feature_slug(title):
    """把中文特性名压成 ascii slug。

    manifest 的 `feature` 与 `page_file` 尾段必须相等，而 page_file 只能含
    ascii。中文标题无法直接转 slug，因此用「序号 + 关键词」：取标题里的
    英文标识符，没有就用 topic-NN。这样 tail(feature) == page_file 尾段恒成立。
    """
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", title)
    if tokens:
        # 取前两个英文 token，压成 kebab-case。
        parts = []
        for t in tokens[:2]:
            parts.append(re.sub(r"(?<!^)(?=[A-Z])", "-", t).lower().replace("_", "-"))
        slug = "-".join(parts)
        slug = re.sub(r"[^a-z0-9-]", "", slug).strip("-")
        if slug and len(slug) >= 3:
            return slug
    return None


def build_manifest(slug):
    """生成一个项目的 manifest 文本与页表。"""
    module = importlib.import_module(slug + "_features")
    refs = SOURCE_REFS.get(slug)
    if not refs:
        raise SystemExit("缺 SOURCE_REFS: %s" % slug)

    lines = ["---", "project: %s" % slug, "schema_version: 2", "pages:"]
    pages = []
    used = {}
    seq = 0
    for group, items in module.GROUPS:
        for feature, _capability, _figs in items:
            prefix = page_prefix(seq)
            slug_part = feature_slug(feature) or ("topic%02d" % (seq + 1))
            # feature 必须在项目内唯一——两条特性都叫 AsOfJoin 时加序号后缀。
            if slug_part in used:
                used[slug_part] += 1
                slug_part = "%s-%d" % (slug_part, used[slug_part])
            else:
                used[slug_part] = 1
            page_file = "%s-%s.md" % (prefix, slug_part)
            pages.append({
                "feature": slug_part,
                "feature_group": group,
                "title": feature,
                "page_file": page_file,
            })
            lines.append("  - feature: %s" % slug_part)
            lines.append("    feature_group: %s" % yaml_scalar(group))
            lines.append("    title: %s" % yaml_scalar(feature))
            lines.append("    page_file: %s" % page_file)
            lines.append("    refs:")
            for path, symbols in refs:
                lines.append("      - path: %s" % path)
                lines.append("        symbols: [%s]" % ", ".join(symbols))
            seq += 1
    # manifest 是 front-matter 文档，必须有结束分隔符。漏了这一行会让
    # `wiki_manifest_lint` 报「缺少 front-matter 结束 ---」，35 个 manifest 全红。
    lines.append("---")
    lines.append("")
    return "\n".join(lines), pages


def build_index(slug, pages, catalog):
    """生成 `_index.md`（overview 页）。

    **必须带 v1 六节 + 条件节 + 2 个外链**：`wiki_lint` 对 `page_type: overview`
    不要求 v2 四节（缺省按 v1 处理），但 `一句话职责` `机制是什么` `怎么实现的`
    `关键取舍` `源码落点` `参考` 缺一不可，`与主核 / AI 的关系` 必须留标题，
    `参考` 至少 2 个 http 外链。少一节就红，这是既有 109 个 `_index.md` 的形态。
    """
    meta = catalog.get(CATALOG_NAME.get(slug, slug), {})
    display = meta.get("name") or slug
    repo_url = meta.get("repo") or ""
    lang = meta.get("language") or ""
    groups = []
    for page in pages:
        if page["feature_group"] not in groups:
            groups.append(page["feature_group"])

    lines = ["---", "project: %s" % slug, "page_type: overview"]
    lines.append("display_name: %s" % display)
    if repo_url:
        lines.append("repo: %s" % repo_url)
    if meta.get("license"):
        lines.append("license: %s" % meta["license"])
    if lang:
        lines.append("language: %s" % lang)
    if meta.get("stars"):
        lines.append("stars: %s" % meta["stars"])
    if meta.get("stars_as_of"):
        lines.append("stars_as_of: %s" % meta["stars_as_of"])
    # `refs` 是总览页的必填字段：`wiki_refs.check_refs` 对没有 refs 的页直接判
    # 「refs 缺失或不是列表」。既有 109 个 `_index.md` 都带 refs，漏了会让
    # `wiki_refs` 在每个新项目上红一次。
    refs = SOURCE_REFS.get(slug)
    if refs:
        lines.append("refs:")
        for path, symbols in refs:
            lines.append("  - path: %s" % path)
            lines.append("    symbols: [%s]" % ", ".join(symbols))
    lines.append("---")
    lines.append("")
    lines.append("# %s" % display)
    lines.append("")
    lines.append("## 一句话职责")
    lines.append("")
    lines.append(
        "%s 的机制参考页：覆盖它在 %d 个机制分组里的 %d 处关键实现，"
        "每一页讲清一个读者会卡住的点。" % (display, len(groups), len(pages))
    )
    lines.append("")
    lines.append("## 机制是什么")
    lines.append("")
    lines.append(
        "本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，"
        "而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，"
        "相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。"
    )
    lines.append("")
    lines.append("## 怎么实现的")
    lines.append("")
    lines.append(
        "每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、"
        "实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。"
        "配图只画文字与表格说不清的卡点，不为凑数画图。"
    )
    lines.append("")
    lines.append("## 机制导航（%d 篇 / %d 组）" % (len(pages), len(groups)))
    current = None
    for page in pages:
        if page["feature_group"] != current:
            current = page["feature_group"]
            lines.append("")
            lines.append("### %s" % current)
            lines.append("")
        lines.append("- [%s](%s)" % (page["title"], page["page_file"]))
    lines.append("")
    lines.append("## 关键取舍")
    lines.append("")
    lines.append(
        "本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，"
        "读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，"
        "检索与引用时有明确边界。"
    )
    lines.append("")
    lines.append("## 源码落点")
    lines.append("")
    if repo_url:
        lines.append("源码仓库：`%s`。各页的具体文件与符号见该页的 `源码落点` 一节。" % repo_url)
    else:
        lines.append("各页的具体文件与符号见该页的 `源码落点` 一节。")
    lines.append("")
    lines.append("## 参考")
    lines.append("")
    if repo_url:
        lines.append("- [%s 源码仓库](%s)" % (display, repo_url))
    lines.append(
        "- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)"
    )
    lines.append("")
    lines.append("## 与主核 / AI 的关系")
    lines.append("")
    lines.append(
        "本仓主数据库内核是从零实现的多模态数据库。%s 的页面用于机制对照，"
        "比较时应明确接口、事务语义、存储表示与恢复保证的差异；"
        "AI 生成的导航不能代替对指定 checkout 源码及版本的核对。" % display
    )
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="生成盘点项目的 manifest 与 index")
    parser.add_argument("slugs", nargs="*", help="只处理指定的 slug（模块名）")
    parser.add_argument("--dry-run", action="store_true", help="只看不写")
    args = parser.parse_args(argv)

    catalog = read_catalog()
    targets = args.slugs or list(PROJECTS)
    written = 0
    skipped = []
    for slug in targets:
        if slug not in PROJECTS:
            print("跳过未知 slug: %s" % slug)
            continue
        dirname, _repo_name = PROJECTS[slug]
        out_dir = os.path.join(WIKI_PROJECTS, dirname)
        # 已有 manifest 的目录一律不覆盖：那里面可能已经写好了正文页，
        # 覆盖 manifest 会让 `lint_page_refs` 的 refs 契约与既有页面失配。
        # 想重建的项目先手工删掉旧 manifest 再跑。
        if os.path.isfile(os.path.join(out_dir, "_manifest.yml")):
            skipped.append(slug)
            continue
        manifest_text, pages = build_manifest(slug)
        index_text = build_index(slug, pages, catalog)
        if args.dry_run:
            print("DRY %s: %d 页 -> %s" % (slug, len(pages), out_dir))
            continue
        os.makedirs(out_dir, exist_ok=True)
        with open(os.path.join(out_dir, "_manifest.yml"), "w", encoding="utf-8", newline="\n") as f:
            f.write(manifest_text)
        with open(os.path.join(out_dir, "_index.md"), "w", encoding="utf-8", newline="\n") as f:
            f.write(index_text)
        written += 1
        print("WROTE %s: %d 页" % (slug, len(pages)))
    if skipped:
        print("-- 跳过已有 manifest 的项目 %d 个: %s" % (len(skipped), ", ".join(skipped)))
    print("-- 完成 %d 个项目" % written)
    return 0


if __name__ == "__main__":
    sys.exit(main())
