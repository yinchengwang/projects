# -*- coding: utf-8 -*-
r"""项目 slug → 门禁用的源码根。

**为什么需要这一层**：`wiki_refs` 的契约是「refs 里的 path 必须落在 `--repo-root`
之内」，`../x` 一律硬失败（`wiki_refs.py` 模块文档第 15 行写死的）。绝大多数项目
一个项目对一个仓，直接 `repo_index.path_for(repo)` 就够。

但**跨仓项目**真的存在：`agents` 这一页同时讲 `microsoft/agents` 的
`AgentApplication` 与 OpenAI `swarm` 的 `Agent` 原语——两条 refs 分属两个仓，
任何单一仓做根都会让另一边的 path 报「不存在」。这类项目只能把根提到两仓的
**共同父目录**（`D:\opensource-repos\ai-agent`），refs 写成 `agents/...` 与
`swarm/...`。

**为什么要显式列表而不是自动推断**：自动往上找共同祖先会一路退到
`D:\opensource-repos`，那样几乎所有 path 校验都会变成「在整个源码盘里找一个
同名文件」，松到失去意义。跨仓是例外，就该逐条登记。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import repo_index

# slug → 用哪个 repo_index 名字做根。
# 只登记「与项目名不同」的情况。
ROOT_OVERRIDE = {
    # 目录名与仓名不同形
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

# slug → 提到该仓的**父目录**做根（跨仓项目的唯一出路）。
#
# `repo_index.path_for` 只认仓库，不认分类目录——`ai-agent` 是分类目录，
# 传进去返回 None。所以这里由「某个已登记仓的父目录」现算，而不是硬编码盘符
# 路径：源码盘换位置时自动跟随。
PARENT_OF = {
    # agents 页同时引用 microsoft/agents 与 openai/swarm
    "agents": "agents",
}


def root_for(slug, default_repo=None):
    """返回该 slug 的门禁源码根（`Path` 或 None）。

    `default_repo` 是项目数据文件里声明的仓名；不给就按 slug 猜。
    """
    if slug in PARENT_OF:
        inner = repo_index.path_for(PARENT_OF[slug])
        return inner.parent if inner else None
    name = ROOT_OVERRIDE.get(slug) or default_repo or slug
    return repo_index.path_for(name)
