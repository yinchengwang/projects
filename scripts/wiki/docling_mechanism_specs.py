# -*- coding: utf-8 -*-
"""Docling 机制清单（文档理解与结构化）。

盘点范围：`docling/` 下 364 个 py 文件、约 13.1 万行
（`docling/backend` 51497/94、`docling/models` 26138/118、
`docling/datamodel` 16424/35、`docling/utils` 10806/43、
`docling/pipeline` 6777/18、`docling/service_client` 4463/7）。
`tests/`、`docs/`、`packages/` 不建页。

Docling 是「多格式文档 → 结构化文档模型」的转换框架，三条主线：

1. **后端抽象（backend）**：`AbstractDocumentBackend` / `PaginatedDocumentBackend` /
   `DeclarativeDocumentBackend` 把 PDF/DOCX/HTML 等格式解析成统一的页与元素；
2. **模型层（models）**：布局（`BaseLayoutModel`）、表格结构（`BaseTableStructureModel`）、
   OCR（`BaseOcrModel`）各自独立，靠 inference engine 抽象跑在 CPU/GPU 上；
3. **流水线（pipeline）**：`BasePipeline` 定义阶段，`StandardPdfPipeline` 用
   `ThreadedPipelineStage` / `ThreadedQueue` 把页级任务并行化。

**对主核的价值**：**主核的 modalities 层要处理「图/文/表」混合的文档，
Docling 的「结构化中间表示 + 可插拔模型」是同类问题的另一条实现路径**——
**它把「文档结构」提升为一等对象（`DoclingDocument`），而不是让各模态自己解析**。

源码锚点：`docling@main`（`.cache/repos/docling`，由 codeload tarball 解出）。
"""

GROUP_ORDER = [
    "A-后端与文档模型",
    "B-模型层",
    "C-流水线",
    "D-转换入口",
    "E-分块与导出",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-后端与文档模型",
        "feature": "backend",
        "title": "后端抽象与分页协议",
        "page_file": "a01-backend.md",
        "boundary": "负责定义格式后端的三种形态（抽象/分页/声明式）；"
                    "不负责具体格式解析、不负责模型推理。",
        "refs": [
            {"path": "./docling/backend/abstract_backend.py",
             "symbols": ["AbstractDocumentBackend", "PaginatedDocumentBackend",
                         "DeclarativeDocumentBackend"]},
            {"path": "./docling/backend/docling_parse_backend.py",
             "symbols": ["DoclingParseDocumentBackend", "ThreadedDoclingParseDocumentBackend",
                         "ThreadedDoclingParsePageBackend"]},
        ],
    },
    {
        "feature_group": "A-后端与文档模型",
        "feature": "docling-document",
        "title": "结构化文档模型",
        "page_file": "a02-docling-document.md",
        "boundary": "负责定义 DoclingDocument 与 ConversionResult 的数据结构与保存格式；"
                    "不负责解析、不负责分块。",
        "refs": [
            {"path": "./docling/datamodel/document.py",
             "symbols": ["DoclingDocument", "ConversionResult", "ConversionAssets",
                         "DocumentFormat", "DoclingVersion"]},
            {"path": "./docling/datamodel/base_models.py",
             "symbols": ["ConversionStatus", "InputFormat", "OutputFormat", "Page"]},
        ],
    },

    # ============ B-模型层 ============
    {
        "feature_group": "B-模型层",
        "feature": "layout-model",
        "title": "布局与表格模型接口",
        "page_file": "b01-layout-model.md",
        "boundary": "负责定义布局与表格结构的模型接口与后处理；"
                    "不负责 OCR、不负责流水线调度。",
        "refs": [
            {"path": "./docling/models/base_layout_model.py", "symbols": ["BaseLayoutModel"]},
            {"path": "./docling/models/base_table_model.py", "symbols": ["BaseTableStructureModel"]},
        ],
    },
    {
        "feature_group": "B-模型层",
        "feature": "ocr-model",
        "title": "OCR 模型与单元格合并",
        "page_file": "b02-ocr-model.md",
        "boundary": "负责 OCR 模型接口与表格单元格合并优先级；"
                    "不负责布局检测、不负责文档保存。",
        "refs": [
            {"path": "./docling/models/base_ocr_model.py",
             "symbols": ["BaseOcrModel", "_MergeCellsPriority"]},
            {"path": "./docling/models/base_model.py",
             "symbols": ["BaseModelWithOptions", "BasePageModel", "BaseVlmModel",
                         "BaseVlmPageModel", "GenericEnrichmentModel"]},
        ],
    },

    # ============ C-流水线 ============
    {
        "feature_group": "C-流水线",
        "feature": "base-pipeline",
        "title": "流水线基类与阶段",
        "page_file": "c01-base-pipeline.md",
        "boundary": "负责定义转换/分页流水线的阶段契约；"
                    "不负责具体 PDF 阶段实现、不负责模型调用。",
        "refs": [
            {"path": "./docling/pipeline/base_pipeline.py",
             "symbols": ["BasePipeline", "ConvertPipeline", "PaginatedPipeline"]},
        ],
    },
    {
        "feature_group": "C-流水线",
        "feature": "standard-pdf-pipeline",
        "title": "标准 PDF 流水线",
        "page_file": "c02-standard-pdf-pipeline.md",
        "boundary": "负责 PDF 的页级预处理与多阶段并行执行；"
                    "不负责模型内部推理、不负责格式分派。",
        "refs": [
            {"path": "./docling/pipeline/standard_pdf_pipeline.py",
             "symbols": ["StandardPdfPipeline", "ThreadedQueue", "ThreadedPipelineStage",
                         "ThreadedItem", "ProcessingResult"]},
        ],
    },

    # ============ D-转换入口 ============
    {
        "feature_group": "D-转换入口",
        "feature": "converter",
        "title": "文档转换器与格式选项",
        "page_file": "d01-converter.md",
        "boundary": "负责按扩展名/格式分派后端并统一转换入口；"
                    "不负责流水线内部、不负责分块。",
        "refs": [
            {"path": "./docling/document_converter.py",
             "symbols": ["DocumentConverter", "FormatOption", "WordFormatOption",
                         "ExcelFormatOption", "CsvFormatOption", "BoxNoteFormatOption"]},
        ],
    },
    {
        "feature_group": "D-转换入口",
        "feature": "extraction",
        "title": "抽取与输入校验",
        "page_file": "d02-extraction.md",
        "boundary": "负责输入文档的接受/拒绝判定与抽取选项；"
                    "不负责后续转换阶段、不负责模型。",
        "refs": [
            {"path": "./docling/datamodel/document.py",
             "symbols": ["InputRejection", "InputDocument", "_DocumentConversionInput",
                         "_filename_from_source", "_classify_source_error"]},
        ],
    },

    # ============ E-分块与导出 ============
    {
        "feature_group": "E-分块与导出",
        "feature": "chunking",
        "title": "分块选项与层级分块",
        "page_file": "e01-chunking.md",
        "boundary": "负责分块策略的类型与选项定义；"
                    "不负责模型推理、不负责流水线。",
        "refs": [
            {"path": "./docling/datamodel/service/chunking.py",
             "symbols": ["ChunkingExportOptions", "ChunkerType", "BaseChunkerOptions",
                         "HierarchicalChunkerOptions", "HybridChunkerOptions"]},
        ],
    },
    {
        "feature_group": "E-分块与导出",
        "feature": "document-io",
        "title": "文档保存与加载",
        "page_file": "e02-document-io.md",
        "boundary": "负责 DoclingDocument 的序列化/反序列化与错误状态判定；"
                    "不负责转换、不负责分块。",
        "refs": [
            {"path": "./docling/datamodel/document.py",
             "symbols": ["save", "load", "has_errors", "has_inference_errors",
                         "has_parse_errors", "create_invalid"]},
        ],
    },
]
