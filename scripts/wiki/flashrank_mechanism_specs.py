# -*- coding: utf-8 -*-
"""flashrank 机制清单（codeload tarball，无 git 历史，锚点用 setup.py 版本 0.2.9）。

盘点范围：`flashrank/` 包下 3 个 py 文件（Ranker.py 250 行 / Config.py 21 行 /
`__init__.py` 1 行）+ 仓根 setup.py 30 行，共 4 文件、302 行。图片与 README 不建页。

flashrank 是「超轻量重排库」：不依赖 torch / transformers，只靠 onnxruntime
在 CPU 上跑 cross-encoder，把检索结果在喂给 LLM 前重排一遍。它的全部实现
集中在 `Ranker.py` 一个文件里，机制靠「一个 Ranker 类 + 一张模型表 + 两个推理分支」撑起。

**三个独有机制面**：
- **模型注册表**（`Config.model_file_map`）：7 个模型名映射到 ONNX / GGUF 文件名，
  并用一个 `listwise_rankers` 集合在初始化时把 Ranker 分派到「LLM 后端」或「ONNX 后端」；
- **HF 直下载 + zip 缓存**（`_download_model_files`）：从 huggingface.co 流式拉 zip、
  解压到 cache_dir、删掉 zip，惰性准备、无状态；
- **双路径推理 + 双分数归一化**（`rerank`）：ONNX 分支批量 encode、
  按 logits 形状在 sigmoid（单列）与 softmax（双列）间切换；LLM 分支用 RankGPT
  提示词让模型吐 `[n] > [m]`，再按编号回填。

源码锚点：`flashrank@0.2.9`（`.cache/repos/flashrank`，codeload tarball）。
"""

GROUP_ORDER = [
    "A-请求与入口",
    "B-模型注册与来源",
    "C-缓存与模型准备",
    "D-分词与词表",
    "E-推理路径",
]

MECHANISM_SPECS = [
    # ============ A-请求与入口 ============
    {
        "feature_group": "A-请求与入口",
        "feature": "rerank-request",
        "title": "重排请求数据结构",
        "page_file": "a01-rerank-request.md",
        "boundary": "负责定义 query + passages 的最小请求载体；"
                    "不负责打分、不负责模型管理。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["RerankRequest", "query", "passages"]},
        ],
    },
    {
        "feature_group": "A-请求与入口",
        "feature": "ranker-init",
        "title": "Ranker 初始化与后端分派",
        "page_file": "a02-ranker-init.md",
        "boundary": "负责按模型名把 Ranker 分派到 LLM 或 ONNX 后端并暴露公共入口；"
                    "不负责具体推理、不负责下载。",
        "refs": [
            {"path": "flashrank/__init__.py", "symbols": ["Ranker", "RerankRequest"]},
            {"path": "flashrank/Ranker.py",
             "symbols": ["Ranker", "listwise_rankers", "llm_model", "session"]},
        ],
    },

    # ============ B-模型注册与来源 ============
    {
        "feature_group": "B-模型注册与来源",
        "feature": "model-registry",
        "title": "模型文件注册表",
        "page_file": "b01-model-registry.md",
        "boundary": "负责把模型名映射到权重文件名并选出默认模型；"
                    "不负责下载、不负责推理。",
        "refs": [
            {"path": "flashrank/Config.py",
             "symbols": ["model_file_map", "default_model"]},
        ],
    },
    {
        "feature_group": "B-模型注册与来源",
        "feature": "hf-source",
        "title": "Hugging Face 下载源",
        "page_file": "b02-hf-source.md",
        "boundary": "负责拼出模型 zip 的下载地址并标识 listwise 模型集合；"
                    "不负责注册文件、不负责缓存目录。",
        "refs": [
            {"path": "flashrank/Config.py",
             "symbols": ["hf_endpoint", "model_url", "listwise_rankers"]},
        ],
    },

    # ============ C-缓存与模型准备 ============
    {
        "feature_group": "C-缓存与模型准备",
        "feature": "cache-dir",
        "title": "缓存目录与惰性准备",
        "page_file": "c01-cache-dir.md",
        "boundary": "负责定位 cache_dir/model_dir/model_path 并在缺失时触发下载；"
                    "不负责打分、不负责分词。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["_prepare_model_dir", "cache_dir", "model_dir", "model_path"]},
        ],
    },
    {
        "feature_group": "C-缓存与模型准备",
        "feature": "model-download",
        "title": "流式下载与解压",
        "page_file": "c02-model-download.md",
        "boundary": "负责流式拉取模型 zip、解压到缓存、清理临时包；"
                    "不负责路径规划、不负责推理。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["_download_model_files", "iter_content", "extractall", "raise_for_status"]},
        ],
    },

    # ============ D-分词与词表 ============
    {
        "feature_group": "D-分词与词表",
        "feature": "tokenizer-config",
        "title": "分词器截断与填充配置",
        "page_file": "d01-tokenizer-config.md",
        "boundary": "负责从模型配置装载 tokenizer 并设置截断/填充/特殊 token；"
                    "不负责词表文件、不负责推理。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["_get_tokenizer", "enable_truncation", "enable_padding", "AddedToken"]},
        ],
    },
    {
        "feature_group": "D-分词与词表",
        "feature": "vocab-loading",
        "title": "词表加载与索引重建",
        "page_file": "d02-vocab-loading.md",
        "boundary": "负责从可选 vocab.txt 重建 token 到 id 的双向映射；"
                    "不负责截断/填充策略、不负责模型权重。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["_load_vocab", "vocab_file", "ids_to_tokens"]},
        ],
    },

    # ============ E-推理路径 ============
    {
        "feature_group": "E-推理路径",
        "feature": "pairwise-inference",
        "title": "CrossEncoder 批量推理与分数归一化",
        "page_file": "e01-pairwise-inference.md",
        "boundary": "负责把 (query, passage) 对批量喂给 ONNX 并按 logits 形状归一化打分；"
                    "不负责 LLM listwise、不负责模型准备。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["rerank", "encode_batch", "onnx_input", "use_token_type_ids", "logits", "scores"]},
        ],
    },
    {
        "feature_group": "E-推理路径",
        "feature": "listwise-inference",
        "title": "Listwise LLM 提示词与回填",
        "page_file": "e02-listwise-inference.md",
        "boundary": "负责用 RankGPT 风格提示词让 LLM 输出编号序并回填 passage；"
                    "不负责 ONNX 打分、不负责分词。",
        "refs": [
            {"path": "flashrank/Ranker.py",
             "symbols": ["_get_prefix_prompt", "_get_postfix_prompt", "llm_model",
                         "create_chat_completion", "result_map"]},
        ],
    },
]
