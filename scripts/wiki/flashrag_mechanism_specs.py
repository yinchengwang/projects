# -*- coding: utf-8 -*-
"""FlashRAG 机制清单（RAG 研究工具包）。

盘点范围：`flashrag/` 下 86 个 py 文件、约 2.36 万行
（`flashrag/prompt` 4602/6、`flashrag/refiner` 3525/5、`flashrag/pipeline` 3099/8、
`flashrag/retriever` 2582/7、`flashrag/generator` 1623/7、`flashrag/evaluator` 1149/5、
`flashrag/config` 与 `flashrag/utils` 各若干）。
`webui/`、`examples/`、`tests/` 不建页。

FlashRAG 是「RAG 研究的最小可组合工具包」，三条主线：

1. **配置驱动**：`Config` 从 YAML 读入，`utils.py` 的 `get_*` 工厂按配置实例化组件；
2. **组件化**：retriever / refiner / generator / evaluator 各自独立，接口统一；
3. **研究导向**：`BasicPipeline` / `SequentialPipeline` / `ConditionalPipeline` /
   `AdaptivePipeline` 覆盖论文里的不同 RAG 变体，`metrics.py` 提供论文指标。

**对主核的价值**：**主核的向量索引与全文检索是「引擎能力」，
FlashRAG 的 retriever/refiner 是「上层策略」**——**两者的分界线
（哪些下推到存储、哪些留在应用）是值得对照的问题**。

源码锚点：`flashrag@main`（`.cache/repos/flashrag`，由 codeload tarball 解出）。
"""

GROUP_ORDER = [
    "A-配置与装配",
    "B-检索与精炼",
    "C-生成与提示",
    "D-数据集与评测",
    "E-流水线",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-配置与装配",
        "feature": "config",
        "title": "配置对象",
        "page_file": "a01-config.md",
        "boundary": "负责 YAML 配置的读入与属性化访问；"
                    "不负责组件实例化、不负责流水线。",
        "refs": [
            {"path": "./flashrag/config/config.py", "symbols": ["Config"]},
        ],
    },
    {
        "feature_group": "A-配置与装配",
        "feature": "factory",
        "title": "组件工厂",
        "page_file": "a02-factory.md",
        "boundary": "负责按配置实例化检索器/生成器/裁判等组件；"
                    "不负责配置解析、不负责具体组件实现。",
        "refs": [
            {"path": "./flashrag/utils/utils.py",
             "symbols": ["get_dataset", "get_generator", "get_retriever",
                         "get_reranker", "get_judger"]},
        ],
    },

    # ============ B-检索与精炼 ============
    {
        "feature_group": "B-检索与精炼",
        "feature": "retriever",
        "title": "检索器家族",
        "page_file": "b01-retriever.md",
        "boundary": "负责 BM25/稠密/多模态检索的统一接口与实现；"
                    "不负责精炼、不负责生成。",
        "refs": [
            {"path": "./flashrag/retriever/retriever.py",
             "symbols": ["BaseRetriever", "BaseTextRetriever", "BM25Retriever",
                         "DenseRetriever", "MultiModalRetriever"]},
        ],
    },
    {
        "feature_group": "B-检索与精炼",
        "feature": "refiner",
        "title": "精炼器家族",
        "page_file": "b02-refiner.md",
        "boundary": "负责对检索结果做重排/压缩/过滤；"
                    "不负责首轮检索、不负责生成。",
        "refs": [
            {"path": "./flashrag/refiner/refiner.py",
             "symbols": ["BaseRefiner", "LLMLinguaRefiner", "SelectiveContextRefiner",
                         "ExtractiveRefiner", "AbstractiveRecompRefiner"]},
        ],
    },

    # ============ C-生成与提示 ============
    {
        "feature_group": "C-生成与提示",
        "feature": "generator",
        "title": "生成器与推理后端",
        "page_file": "c01-generator.md",
        "boundary": "负责把提示与上下文送给 LLM 并取回结果；"
                    "不负责检索、不负责提示模板拼装。",
        "refs": [
            {"path": "./flashrag/generator/generator.py",
             "symbols": ["BaseGenerator", "EncoderDecoderGenerator", "VLLMGenerator",
                         "HFCausalLMGenerator", "FastChatGenerator"]},
        ],
    },
    {
        "feature_group": "C-生成与提示",
        "feature": "prompt",
        "title": "提示模板",
        "page_file": "c02-prompt.md",
        "boundary": "负责把问题与证据拼装成提示文本；"
                    "不负责生成调用、不负责检索。",
        "refs": [
            {"path": "./flashrag/prompt/base_prompt.py", "symbols": ["PromptTemplate"]},
        ],
    },

    # ============ D-数据集与评测 ============
    {
        "feature_group": "D-数据集与评测",
        "feature": "dataset",
        "title": "数据集与样本",
        "page_file": "d01-dataset.md",
        "boundary": "负责把研究数据集读成统一的样本结构；"
                    "不负责检索索引、不负责评测指标。",
        "refs": [
            {"path": "./flashrag/dataset/dataset.py", "symbols": ["Item", "Dataset"]},
        ],
    },
    {
        "feature_group": "D-数据集与评测",
        "feature": "evaluator",
        "title": "评测指标与执行器",
        "page_file": "d02-evaluator.md",
        "boundary": "负责检索与生成的指标计算与汇总；"
                    "不负责数据集装载、不负责流水线。",
        "refs": [
            {"path": "./flashrag/evaluator/metrics.py",
             "symbols": ["BaseMetric", "F1_Score", "Recall_Score", "Precision_Score",
                         "ExactMatch"]},
            {"path": "./flashrag/evaluator/evaluator.py", "symbols": ["Evaluator"]},
        ],
    },

    # ============ E-流水线 ============
    {
        "feature_group": "E-流水线",
        "feature": "pipeline",
        "title": "流水线家族",
        "page_file": "e01-pipeline.md",
        "boundary": "负责把组件串成一次完整的 RAG 流程（顺序/条件/自适应）；"
                    "不负责单组件实现、不负责评测。",
        "refs": [
            {"path": "./flashrag/pipeline/pipeline.py",
             "symbols": ["BasicPipeline", "SequentialPipeline",
                         "ConditionalPipeline", "AdaptivePipeline"]},
        ],
    },
    {
        "feature_group": "E-流水线",
        "feature": "retriever-utils",
        "title": "检索辅助工具",
        "page_file": "e02-retriever-utils.md",
        "boundary": "负责检索器的向量加载、池化与中文判定等辅助函数；"
                    "不负责检索器主体、不负责流水线。",
        "refs": [
            {"path": "./flashrag/retriever/utils.py",
             "symbols": ["convert_numpy", "judge_zh", "load_model", "pooling"]},
        ],
    },
]
