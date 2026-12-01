# -*- coding: utf-8 -*-
"""marker 机制清单（PDF/文档 → 结构化 Markdown）。

盘点范围：`marker/` 包内 128 个 py 文件、约 1.93 万行
（`processors/` 4886/32、`schema/` 2432/41、`scripts/` 2146/6、
`builders/` 2006/6、`providers/` 1467/10、`ocr/` 1249/2、
`renderers/` 1019/6、`services/` 854/8、`config/` 463/4、
`converters/` 390/4）。`tests/` / `benchmarks/` / `examples/` 不建页。

marker 是「多格式文档 → 结构化 Markdown/JSON」转换框架，四条主线：

1. **provider → builder → processor → renderer 四段流水线**：
   `PdfConverter.build_document` 串起 `BaseProvider`（pdftext/pdfium 文本层）、
   `DocumentBuilder` / `LayoutBuilder` / `LineBuilder` / `OcrBuilder` /
   `StructureBuilder`，再跑 `default_processors` 共 27 个处理器，
   最后由 `MarkdownRenderer` / `JSONRenderer` / `ChunkRenderer` 输出；
2. **页级智能路由**：`LineBuilder` 用 `score_text_garble` / `has_non_latin_script`
   判定每页走 `pdftext` 还是 `surya`，`OcrBuilder` 据此做整页 OCR 或单块修补，
   `DocumentBuilder.page_needs_highres` 只为需要的页渲染高清图；
3. **schema 是一棵树**：`Document` → `PageGroup` → `Block`（`BlockId` 寻址），
   `BLOCK_REGISTRY` 把 `BlockTypes` 映射到具体类，渲染时 `assemble_html`
   发出 `<content-ref src='...'>` 占位符，renderer 侧按引用拼装；
4. **配置覆盖与 LLM 注入**：`assign_config` 支持 `ClassName_attr` 类级覆盖，
   `ConfigCrawler` 反射所有 `Annotated` 属性生成 CLI，`resolve_dependencies`
   按构造签名注入 artifact/LLM service，`strings_to_classes` 限制到白名单基类。

源码锚点：`marker@2.2.1`（`.cache/repos/marker`，codeload tarball，无 .git）。
"""

GROUP_ORDER = [
    "A-文档模型与注册",
    "B-输入与后端",
    "C-构建与路由",
    "D-处理器链",
    "E-渲染与配置",
]

MECHANISM_SPECS = [
    {
        "feature_group": "A-文档模型与注册",
        "feature": "document-tree",
        "title": "文档树与块寻址",
        "page_file": "a01-document-tree.md",
        "boundary": "负责定义 Document/PageGroup/Block/TextLine 的树结构与 BlockId 寻址；"
                    "不负责解析输入、不负责渲染。",
        "refs": [
            {"path": "marker/schema/document.py",
             "symbols": ["Document", "DocumentOutput", "get_page", "get_next_block", "contained_blocks"]},
            {"path": "marker/schema/blocks/base.py",
             "symbols": ["Block", "BlockId", "structure_index", "block_type"]},
            {"path": "marker/schema/text/line.py",
             "symbols": ["Line", "strip_trailing_hyphens"]},
        ],
    },
    {
        "feature_group": "A-文档模型与注册",
        "feature": "block-registry",
        "title": "块类型注册与标签映射",
        "page_file": "a02-block-registry.md",
        "boundary": "负责 BlockTypes 枚举到具体 Block 类的注册表与布局标签映射；"
                    "不负责块内容生成、不负责输出格式。",
        "refs": [
            {"path": "marker/schema/registry.py",
             "symbols": ["BLOCK_REGISTRY", "register_block_class", "get_block_class"]},
            {"path": "marker/schema/labels.py",
             "symbols": ["SURYA_LABEL_TO_BLOCK_TYPE", "surya_label_to_block_type", "block_type_to_surya_label"]},
        ],
    },

    {
        "feature_group": "B-输入与后端",
        "feature": "provider-registry",
        "title": "格式后端选择",
        "page_file": "b01-provider-registry.md",
        "boundary": "负责按内容/扩展名选择 PDF/图片/HTML/Office 后端；"
                    "不负责文本抽取算法、不负责页面构建。",
        "refs": [
            {"path": "marker/providers/registry.py",
             "symbols": ["provider_from_filepath", "provider_from_ext", "DOCTYPE_MATCHERS"]},
            {"path": "marker/providers/__init__.py",
             "symbols": ["BaseProvider", "ProviderOutput", "ProviderPageLines"]},
        ],
    },
    {
        "feature_group": "B-输入与后端",
        "feature": "pdf-provider",
        "title": "PDF 文本层与坏 OCR 检测",
        "page_file": "b02-pdf-provider.md",
        "boundary": "负责 pdftext/pdfium 文本层抽取与坏文本启发式判定；"
                    "不负责 OCR 识别、不负责块合并。",
        "refs": [
            {"path": "marker/providers/pdf.py",
             "symbols": ["PdfProvider", "pdftext_extraction", "detect_bad_ocr", "check_page", "check_line_spans"]},
        ],
    },

    {
        "feature_group": "C-构建与路由",
        "feature": "conversion-pipeline",
        "title": "转换管线与依赖注入",
        "page_file": "c01-conversion-pipeline.md",
        "boundary": "负责组装 provider/builder/processor/renderer 并注入依赖；"
                    "不负责单个处理器算法、不负责格式输出细节。",
        "refs": [
            {"path": "marker/converters/pdf.py",
             "symbols": ["PdfConverter", "build_document", "default_processors", "override_map"]},
            {"path": "marker/converters/__init__.py",
             "symbols": ["BaseConverter", "resolve_dependencies", "initialize_processors"]},
        ],
    },
    {
        "feature_group": "C-构建与路由",
        "feature": "builder-routing",
        "title": "布局构建与 OCR 路由",
        "page_file": "c02-builder-routing.md",
        "boundary": "负责页级布局检测、文本层/OCR 路由与高清图按需渲染；"
                    "不负责文本层抽取、不负责 LLM 精修。",
        "refs": [
            {"path": "marker/builders/document.py",
             "symbols": ["DocumentBuilder", "page_needs_highres", "render_highres", "highres_block_types"]},
            {"path": "marker/builders/layout.py",
             "symbols": ["LayoutBuilder", "surya_layout", "expand_layout_blocks", "add_blocks_to_pages"]},
            {"path": "marker/builders/line.py",
             "symbols": ["LineBuilder", "score_text_garble", "has_non_latin_script", "flag_bad_blocks"]},
            {"path": "marker/builders/ocr.py",
             "symbols": ["OcrBuilder", "replace_page_structure", "clean_html", "ocr_flagged_blocks"]},
            {"path": "marker/builders/structure.py",
             "symbols": ["StructureBuilder", "group_caption_blocks", "split_list_groups"]},
        ],
    },

    {
        "feature_group": "D-处理器链",
        "feature": "text-cleanup",
        "title": "文本与行合并清理",
        "page_file": "d01-text-cleanup.md",
        "boundary": "负责跨栏/跨页文本续接与行合并；"
                    "不负责表格、不负责 OCR 识别。",
        "refs": [
            {"path": "marker/processors/__init__.py",
             "symbols": ["BaseProcessor", "block_types"]},
            {"path": "marker/processors/text.py",
             "symbols": ["TextProcessor", "column_gap_ratio", "ignored_block_types"]},
            {"path": "marker/processors/line_merge.py",
             "symbols": ["LineMergeProcessor", "merge_lines", "intersection_pct_threshold"]},
        ],
    },
    {
        "feature_group": "D-处理器链",
        "feature": "table-equation",
        "title": "表格重建与公式处理",
        "page_file": "d02-table-equation.md",
        "boundary": "负责数字表格的启发式重建与 OCR 兜底、公式块处理；"
                    "不负责文本合并、不负责 LLM 精修。",
        "refs": [
            {"path": "marker/processors/table.py",
             "symbols": ["TableProcessor", "reconstruct_digital_table", "run_ocr_fallback", "clean_table_html", "table_stats"]},
            {"path": "marker/processors/equation.py",
             "symbols": ["EquationProcessor", "block_types"]},
        ],
    },

    {
        "feature_group": "E-渲染与配置",
        "feature": "llm-processors",
        "title": "LLM 处理器与服务抽象",
        "page_file": "e01-llm-processors.md",
        "boundary": "负责用 LLM 精修复杂块、统一服务接口与并发调度；"
                    "不负责布局识别、不负责输出格式转换。",
        "refs": [
            {"path": "marker/processors/llm/__init__.py",
             "symbols": ["BaseLLMProcessor", "BaseLLMSimpleBlockProcessor", "normalize_block_json", "handle_rewrites"]},
            {"path": "marker/processors/llm/llm_meta.py",
             "symbols": ["LLMSimpleBlockMetaProcessor", "get_response"]},
            {"path": "marker/services/__init__.py",
             "symbols": ["BaseService", "img_to_base64"]},
            {"path": "marker/services/gemini.py",
             "symbols": ["BaseGeminiService", "_get_retry_delay", "GoogleGeminiService"]},
        ],
    },
    {
        "feature_group": "E-渲染与配置",
        "feature": "render-config",
        "title": "多格式渲染与配置覆盖",
        "page_file": "e02-render-config.md",
        "boundary": "负责 content-ref 拼装输出 Markdown/JSON/HTML/Chunk 与配置反射/覆盖；"
                    "不负责文档构建、不负责 OCR 路由。",
        "refs": [
            {"path": "marker/renderers/__init__.py",
             "symbols": ["BaseRenderer", "CONTENT_REF_RE", "_splice_block_html", "generate_document_metadata"]},
            {"path": "marker/renderers/markdown.py",
             "symbols": ["MarkdownRenderer", "Markdownify", "convert_table", "cleanup_text"]},
            {"path": "marker/renderers/json.py",
             "symbols": ["JSONRenderer", "JSONBlockOutput", "extract_json"]},
            {"path": "marker/renderers/chunk.py",
             "symbols": ["ChunkRenderer", "json_to_chunks", "collect_images"]},
            {"path": "marker/util.py",
             "symbols": ["assign_config", "strings_to_classes", "matrix_intersection_area"]},
            {"path": "marker/config/crawler.py",
             "symbols": ["ConfigCrawler", "_gather_super_annotations", "class_config_map"]},
            {"path": "marker/config/parser.py",
             "symbols": ["ConfigParser", "generate_config_dict", "get_renderer"]},
        ],
    },
]
