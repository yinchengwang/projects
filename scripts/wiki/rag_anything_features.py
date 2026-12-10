# -*- coding: utf-8 -*-
"""rag-anything 的特性清单与图规划（wiki v2）。

**这份文件与 pgmq_features.py / aerospike_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。rag-anything 不是通用向量库、不是
消息中间件、也不是另一个图数据库，而是「把任意格式文档解析成统一 content_list，
再把纯文本交给 LightRAG、把图像/表格/公式/音频/视频交给专用处理器」的多模态
RAG 摄取与查询管线。所有图/向量/文档状态/知识图谱的持久化都由 LightRAG 提供，
本仓自己实现的是：解析器注册表与格式路由、解析缓存指纹、文本/多模态分离与
页面来源映射、模态描述与实体写入、doc_status 状态同步、图归属与级联删除、
VLM 增强查询、重试熔断与批处理增量清单。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\rag-anything，HKUDS/RAG-Anything）：
  raganything/raganything.py             715 行 —— RAGAnything 门面、初始化锁、处理器装配
  raganything/config.py                  238 行 —— RAGAnythingConfig 环境变量默认值
  raganything/parser.py                 3307 行 —— Parser/MineruParser/DoclingParser/PaddleOCRParser 与注册表
  raganything/parse_options.py            45 行 —— 解析器相关 kwargs 过滤
  raganything/mineru_content.py          460 行 —— content_list_v2 页分组适配
  raganything/omml_extractor.py          704 行 —— DOCX OMML → LaTeX
  raganything/utils.py                  1133 行 —— 块分类、续表合并、页映射、分块跨度重放
  raganything/token_budget.py             98 行 —— 文本/表格 token 预算截断
  raganything/asset_urls.py              101 行 —— 本地媒体路径 → 公网 URL
  raganything/processor.py              1407 行 —— ProcessorMixin 摄取四阶段主链
  raganything/processor_cache.py         322 行 —— 解析缓存指纹与失效
  raganything/processor_status.py        453 行 —— doc_status 同步、文本等待、页码回填
  raganything/processor_multimodal.py    705 行 —— 多模态批处理、回退、块模板与 KG 合并
  raganything/processor_deletion.py      385 行 —— 级联删除与输出目录定位
  raganything/modalprocessors.py        1571 行 —— ContextExtractor 与四类基础模态处理器
  raganything/modalprocessors_audio.py   708 行 —— 三种 ASR 模式与分段合并
  raganything/modalprocessors_video.py   741 行 —— 场景检测、双通道对齐与窗口规划
  raganything/modal_ownership.py         179 行 —— 模态 chunk_id、图索引回补与 caption 恢复
  raganything/query.py                  1085 行 —— aquery/VLM 增强查询/引用抽取
  raganything/callbacks.py               315 行 —— 回调事件与指标
  raganything/resilience.py              359 行 —— retry/async_retry/CircuitBreaker
  raganything/batch.py                   469 行 —— BatchMixin
  raganything/batch_parser.py            704 行 —— 增量清单、文件签名与批处理
  raganything/prompt.py                   330 行 —— PromptRegistry 与英文模板
  raganything/prompt_manager.py          169 行 —— 提示词语言注册与切换
  raganything/enhanced_markdown.py       569 行 —— Markdown → PDF 后端选择
  全仓实测 23,572 行 / 37 源文件（repo_scale.py --show rag-anything），T0-微档。

**与同域前序项目的对照**：
  - LightRAG 是底座而非本仓机制：StorageNameSpace / BaseGraphStorage / QueryParam /
    extract_entities 由 LightRAG 提供，本仓只调用 doc_status、text_chunks、
    chunk_entity_relation_graph 与 aquery；不宣称实现向量索引或图存储算法。
  - mem0 的 AsyncMemory / MemoryItem / entity_store / score_and_rank 是「对话事实
    记忆 + 加性排序」，这里是「文档模态抓取 + 图谱落库 + 查询时 VLM 重读」，不是一套东西。
  - HippoRAG 的 Personalized PageRank / OpenIE、KAG 的 LogicForm、GraphRAG 的
    community report、RAGFlow 的 ChatPipelineService、cognita / openrag / quivr 的
    专属类名一个都不借用；本仓的图谱由 LightRAG 的 merge_nodes_and_edges 构建。
  - faiss / hnswlib / sqlite-vec 等向量项目的 HNSW / IVF / vec0 是算法与索引名，
    这里 chunks_vdb / entities_vdb 只是 LightRAG 的向量存储接口调用。
  - 可复用的只有图的形状：pgmq 的 read 租约状态图 ≈ 这里 doc_status 的跃迁
    （step-machine）；aerospike 的分层图 ≈ 这里门面→mixin→处理器→LightRAG 的依赖
    （arch-layers）；leveldb 的写缓冲 ≈ 这里 batch 的逐项回退（collection-state）。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "RAGAnything 门面与初始化锁",
    "解析器注册表与 Bring-Your-Own-Parser",
    "MinerU 命令执行、版本诊断与临时目录",
    "文本/多模态分离与页面区间映射",
    "process_document_complete 的四阶段编排",
    "解析缓存指纹与失效判定",
    "doc_status 状态同步与文本处理等待",
    "多模态批处理与逐个回退",
    "描述 JSON 的鲁棒解析与降级",
    "音频多 ASR 模式与分段合并",
    "视频场景检测、双通道对齐与窗口规划",
    "模态 chunk_id 与实体落库",
    "图合并的文档索引回补",
    "级联删除与 legacy caption 恢复",
    "VLM 增强查询的图片替换",
    "批量解析的增量清单与原子写",
    "重试与熔断的状态机",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 入口、配置与提示词", [
        ("RAGAnything 门面与初始化锁",
         "应用只构造一个 RAGAnything，传入模型函数与配置就能处理文档；并发调用不会各自初始化出半套 LightRAG 存储",
         [("arch-layers", "门面、三个 Mixin 与 LightRAG 的依赖层",
           "让读者看到 RAGAnything 继承 QueryMixin/ProcessorMixin/BatchMixin 而存储全在 lightrag 字段里，从而理解本仓是编排层而不是存储引擎"),
          ("step-machine", "_initialization_lock 下的检查→建实例→建缓存→装处理器的推进",
           "让读者看到 parser 安装检查失败时直接返回 error 而成功后才设置 _parser_installation_checked，从而理解初始化不是一次性的布尔开关"),
          ("state-diff", "预置 lightrag 与自建 lightrag 两条初始化路径",
           "让读者看到前者只读 _storages_status 后补缓存，后者必须先校验 llm_model_func/embedding_func，从而理解两种入口的失败点不同"),
          ("flow-chart", "close 对运行中事件循环与 atexit 的分叉",
           "让读者看到有 running loop 就 create_task、没有就 asyncio.run，从而理解关闭路径不会在解释器退出时抛 no current event loop")]),

        ("RAGAnythingConfig 与环境变量默认值",
         "配置对象在实例化时才读环境变量；工作目录、解析器、模态开关和上下文窗口都有可追踪的默认来源",
         [("struct-layout", "RAGAnythingConfig 字段的分组排布",
           "让读者看到 working_dir/parser/enable_*_processing 用 default_factory 而非常量，从而理解 env 覆盖发生在实例化时"),
          ("matrix-grid", "三类模态开关与默认值的对照格",
           "让读者看到 image/table/equation 默认 True 而 audio/video 默认 False，从而理解重依赖模态是显式开启的"),
          ("state-diff", "get_config_info 对可调用对象与敏感参数的过滤",
           "让读者看到 llm_model_func 与 llm_model_kwargs 被排除，从而理解诊断输出不会泄漏模型配置")]),

        ("模态处理器注册与可选依赖门控",
         "启用音频/视频前先探测依赖，缺依赖时自动降级到通用处理器而不是让导入期就崩",
         [("flow-chart", "audio_deps_available 按 local/online/custom 的分支",
           "让读者看到 online 直接返回 True、custom 检查 callable、local 才 find_spec faster_whisper，从而理解不同 ASR 模式的依赖边界"),
          ("matrix-grid", "五种模态处理器与 caption 函数的对应格",
           "让读者看到 image/video 用 vision_model_func 而 table/equation/audio 用 llm_model_func，从而理解模态决定调哪个模型"),
          ("collection-state", "modal_processors 字典的最终键集合",
           "让读者看到 generic 总是作为 fallback 存在，从而理解未知模态不会无处可去")]),

        ("提示词语言切换与实例级覆盖",
         "应用可整体切换中/繁中提示词，也可只改当前实例的某条模板而不污染其他 RAG 实例",
         [("graph-relate", "全局 PROMPTS、语言模板与 _instance_prompts 的指向",
           "让读者看到实例用 ChainMap(custom, base) 而全局 set_prompt_language 换字典条目，从而理解实例覆盖与全局切换互不覆盖"),
          ("step-machine", "validate_custom_prompts→ChainMap→update_prompts 的推进",
           "让读者看到校验在写 _custom_prompts 之前，从而理解坏模板不会进入处理器"),
          ("flow-chart", "_lazy_load_language 对 zh/zh-tw 的懒加载分支",
           "让读者看到未注册语言只有 lazy load 命中才通过，从而理解新增语言必须先 register_prompt_language")]),
    ]),

    ("B 解析与格式路由", [
        ("解析器注册表与 Bring-Your-Own-Parser",
         "用户可以注册自己的 Parser 子类，内置 MinerU/Docling/PaddleOCR 三套解析器名不可覆盖，卸载与列举走同一套规范化逻辑",
         [("arch-layers", "Parser 基类、内置三实现与 _CUSTOM_PARSERS 的依赖",
           "让读者看到 register_parser 只接受 Parser 子类且拒绝 mineru/docling/paddleocr，从而理解扩展点不会顶掉内置实现"),
          ("flow-chart", "get_parser 对内置名与自定义名的分派",
           "让读者看到先查内置再查 _CUSTOM_PARSERS，从而理解同名冲突在注册期就被拦住"),
          ("state-diff", "register 前后 list_parsers 的映射差异",
           "让读者看到只多一条 name→ClassName，从而理解注册表不持有实例状态"),
          ("trace-path", "自定义 parse_document 到统一 content_list 的轨迹",
           "让读者看到外部解析器只需返回块列表，从而理解下游分离逻辑对解析器无感")]),

        ("扩展名路由、URL 下载与媒体直通",
         "同一个 process_file 入口按后缀分派 PDF/图片/Office/HTML/音频/视频；远端 URL 先落盘，媒体文件不进文档解析器",
         [("flow-chart", "parse_document 按后缀的路由树",
           "让读者看到 HTML 只交给有 parse_html 的 Docling、图片不支持时回退 MinerU，从而理解回退不是无条件套用"),
          ("trace-path", "_download_file 从 URL 到临时路径的轨迹",
           "让读者看到下载后的路径再走正常后缀判断，从而理解远端文件与本地文件共用一条管线"),
          ("struct-layout", "媒体直通 content item 的字段布局",
           "让读者看到 audio/video 项只有 type、{kind}_path、{kind}_caption、page_idx 与 media_sha256，从而理解下游处理器拿到的输入契约"),
          ("state-diff", "替换音频文件前后 doc_id 的变化",
           "让读者看到 media_sha256 参与内容指纹，从而理解同名文件换内容会被当成新文档")]),

        ("MinerU 命令执行、版本诊断与临时目录",
         "面对不同 MinerU 版本与后端，解析器能解释失败原因、安全处理 Windows 路径并清理临时目录",
         [("step-machine", "准备路径→跑命令→找输出→读文件→清理的推进",
           "让读者看到 _prepare_mineru_paths 先哈希不安全路径再复制输出树，从而理解老版本 MinerU 的路径限制被隔离在一处"),
          ("flow-chart", "_describe_mineru_version_failure 的诊断分叉",
           "让读者看到版本探测失败与不受支持版本走不同提示，从而理解错误信息不是把 stderr 原样抛出"),
          ("space-scale", "image 预处理与临时输出目录的占用",
           "让读者看到超大图会被缩放后再交给 MinerU，从而理解解析成本在入口就被约束"),
          ("state-diff", "成功与失败后临时目录的存在性",
           "让读者看到 _cleanup_mineru_temp_dir 只在 finally 里调用，从而理解失败不会留下半截目录")]),

        ("content_list_v2 页分组适配",
         "新版 MinerU 的「按页分组」输出被摊平成 RAG-Anything 的块列表，版面噪声默认剔除",
         [("array-segments", "payload 的 page→block 两层结构摊平",
           "让读者看到外层 enumerate 的 page_idx 写入每个块，从而理解页码来源不需要解析器再猜"),
          ("flow-chart", "include_layout_blocks 对页眉页脚的取舍",
           "让读者看到默认 False 时 layout 类型被过滤，从而理解版面 artifact 不进正文"),
          ("state-diff", "v2 输入与契约输出的结构差异",
           "让读者看到 list[list[dict]] 变成 list[dict] 且空列表直接报错，从而理解适配器不会静默产出空文档")]),
    ]),

    ("C 内容规整与块切分", [
        ("文本/多模态分离与页面区间映射",
         "一次解析结果被拆成纯文本、模态块与逐块字符区间；后续回填页码时用的是 LightRAG 真正切分过的文本坐标",
         [("array-segments", "text_content 与 page_intervals 的对齐",
           "让读者看到每段文本记录 (start, end, page_idx) 且 page_idx 非 int 时为 None，从而理解无页码块不会被硬塞一个默认值"),
          ("step-machine", "sanitize→定位→重放的推进",
           "让读者看到 build_sanitized_page_map 用前向游标定位重复文本，从而理解页脚重复出现不会都映射到第一次"),
          ("trace-path", "replay_chunk_spans 对切分跨度的重放",
           "让读者看到跨度按原始区间重建而不是重新匹配字符串，从而理解分块边界变化后仍能对上页码"),
          ("flow-chart", "heading_chain 对图片 _section_path 的影响",
           "让读者看到标题级别随块更新且只给 image 写 _section_path，从而理解上下文提示有明确的写入范围")]),

        ("续表合并与表格正文规范化",
         "跨页被拆开的表格能按表头/行签名合并回一张，模型看到的是完整 row 而不是碎片",
         [("state-diff", "合并前后 content_list 中表格块的数量",
           "让读者看到多张续表收敛为一条 table item，从而理解表格问答不必跨块拼接"),
          ("flow-chart", "_try_merge_markdown_tables 与 _try_merge_html_tables 的分支",
           "让读者看到先按分隔符行识别 Markdown 再按行签名识别 HTML，从而理解两种来源共用同一合并入口"),
          ("struct-layout", "table_body 与 table_img_paths 的字段关系",
           "让读者看到正文与图片路径同处一条 item，从而理解表格描述既能读文本也能读图")]),

        ("OMML 公式抽取与 LaTeX 转换",
         "DOCX 里的 OMML 公式被遍历成 LaTeX 并回填到 content_list，公式不再是图片黑盒",
         [("tree-ops", "_convert 按 omath/f/rad/nary 节点的下切路径",
           "让读者看到分式、上下标与根式各有专门处理函数，从而理解公式语义来自结构而不是 OCR"),
          ("graph-relate", "enrich_content_list_with_docx_equations 的回填指向",
           "让读者看到抽取结果按位置写回块列表，从而理解公式与正文顺序保持一致"),
          ("state-diff", "转换前后 equation 块的 text 与 format",
           "让读者看到 LaTeX 文本与原始 OMML 共存，从而理解下游能按格式选择展示方式")]),

        ("token 预算截断与完整行保留",
         "长表格在送模型前按 token 预算裁剪，但只整行删除，不会出现半行或被切断的 HTML 标签",
         [("step-machine", "truncate_table 对 HTML/Markdown/纯文本的三次分支",
           "让读者看到先识别单表与表头行再进入 _fit_rows，从而理解预算裁剪不破坏表格结构"),
          ("matrix-grid", "预算、行数与省略标记的取舍格",
           "让读者看到预算不足时二分最多保留行数而 marker 恒定，从而理解输出不会悄悄丢掉表头"),
          ("curve-plot", "预算增大时保留行数与截断标记的变化",
           "让读者看到行数单调增而 marker 在阈值处消失，从而理解预算是唯一的调节旋钮")]),
    ]),

    ("D 摄取主链与状态", [
        ("process_document_complete 的四阶段编排",
         "调用一次就完成解析、文本插入、多模态处理与状态收尾；任一阶段失败都会把失败原因写回 doc_status",
         [("step-machine", "parse→separate→text_insert→multimodal 的推进",
           "让读者看到每步只推进 stage 变量一处且 doc_id 在解析后确定，从而理解中途失败能定位到具体阶段"),
          ("sequence-diagram", "RAGAnything→LightRAG→专用处理器→图谱的往返",
           "让读者看到文本走 ainsert 而模态块走 process_multimodal_content，从而理解两条路径最终汇入同一 doc_status"),
          ("flow-chart", "纯文本文档与纯模态文档的占位状态分叉",
           "让读者看到没有文本时才预注册 HANDLING 记录，从而理解预注册不会把正常文本插入误判为重复"),
          ("state-diff", "异常路径上 stage 与 error_msg 的写入",
           "让读者看到 _upsert_doc_status 用 FAILED 覆盖且 on_document_error 带 stage，从而理解可观测性不靠猜日志")]),

        ("解析缓存指纹与失效判定",
         "同一文件同一解析配置直接复用缓存；文件内容、相关参数、媒体文件或解析产物任一变化都会强制重解析",
         [("struct-layout", "cache_key 输入字段的声明顺序",
           "让读者看到绝对路径、mtime、sha256、parser、parse_method 与相关 kwargs 一起进 md5，从而理解缓存身份不是只看文件名"),
          ("flow-chart", "_get_cached_result 的四道失效检查",
           "让读者看到先比 mtime 再比 parse_config 再验媒体文件与输出目录，从而理解陈旧缓存会分阶段被拒"),
          ("collection-state", "parse_cache 与 _parsed_output_locations 的集合",
           "让读者看到两处分别存解析产物与输出目录映射，从而理解删除时能按 doc_id 找回磁盘位置"),
          ("state-diff", "命中与未命中时 doc_id 的来源",
           "让读者看到命中直接取缓存 doc_id、未命中由内容哈希生成，从而理解同一内容跨路径得到同一 id")]),

        ("doc_status 状态同步与文本处理等待",
         "在插入文本后轮询 LightRAG 的处理状态，退避等待并把多模态完成标记写进同一个状态记录",
         [("step-machine", "_wait_for_text_processing 的 PENDING→PROCESSED 推进",
           "让读者看到 busy 时指数退避到 2 秒、pipeline 取消时直接抛错，从而理解等待不是无限 sleep"),
          ("state-diff", "文本完成前后 doc_status 的字段差异",
           "让读者看到 chunks_list 与 track_id 由 LightRAG 写入、multimodal_processed 由本仓写入，从而理解两边状态各有归属"),
          ("flow-chart", "_get_multimodal_processed_flag 对旧状态的兼容分支",
           "让读者看到独立 KV 与 doc_status 内字段两条读取路径，从而理解升级后旧记录仍可判定"),
          ("sequence-diagram", "merge 后 _mark_multimodal_processing_complete 的往返",
           "让读者看到先写 KV 再更新 doc_status，从而理解完成标记有双份持久化")]),

        ("多模态批处理与逐个回退",
         "模态块优先整批提取实体；任一项失败就退回逐项处理，并把失败项汇总成一个可诊断的异常",
         [("flow-chart", "批量失败后 skip_kg_for 的回退分叉",
           "让读者看到 KG 模式为 skip 时设置哨兵再走 individual，从而理解回退不会重复建图"),
          ("collection-state", "all_chunk_results 与 multimodal_chunk_ids 的累积",
           "让读者看到每项成功后追加 chunk id 并推进 next_order，从而理解顺序与文档中的块次序一致"),
          ("state-diff", "批量成功与逐项回退后的 doc_status",
           "让读者看到两条路径都会 _mark_multimodal_processing_complete，从而理解完成语义一致而失败计数不同"),
          ("trace-path", "单个失败项被 continue 跳过的轨迹",
           "让读者看到 failed_count 累加但循环继续，从而理解一个坏图不会拖垮整篇文档")]),

        ("文本插入与 track_id 追踪",
         "文本以 content-based doc_id 插入 LightRAG，track_id 用来确认这次插入的产物确实落库",
         [("sequence-diagram", "insert_text_content→track_id→chunks_list 的往返",
           "让读者看到 track_id 回传后仅用于 page 标注的一致性检查，从而理解它不参与文本分块本身"),
          ("struct-layout", "文本 chunk 行里的 full_doc_id 与 chunk_order_index",
           "让读者看到这两个字段与模态 chunk 写法一致，从而理解两类 chunk 共用下游查询契约"),
          ("flow-chart", "track_id 不匹配时跳过页码标注的分支",
           "让读者看到 _annotate_text_chunk_pages 直接 return，从而理解旧 track 不会被新插入覆盖")]),
    ]),

    ("E 模态描述生成", [
        ("ContextExtractor 上下文窗口",
         "描述一张图时把周边文字作为提示；支持按页、按块与按 token 三种窗口，并按类型过滤",
         [("matrix-grid", "page/chunk/token 三种 context_mode 的取样格",
           "让读者看到 page 模式用 page_idx±context_window、chunk 模式用 index 窗口，从而理解窗口语义随模式变化"),
          ("struct-layout", "ContextConfig 字段的默认值排布",
           "让读者看到 context_window=1、max_context_tokens=2000、include_headers/captions 默认 True，从而理解默认提示既不空也不爆"),
          ("flow-chart", "extract_context 对 list/dict/str 的分派",
           "让读者看到显式 content_format 优先于自动探测，从而理解调用方能固定来源语义"),
          ("state-diff", "截断前后上下文 token 数的变化",
           "让读者看到 _truncate_context 用 tokenizer 精确计数，从而理解预算不是按字符估算")]),

        ("描述 JSON 的鲁棒解析与降级",
         "视觉/语言模型偶尔返回带引号错误或嵌在散文里的 JSON，解析器按阶段修复，实在不行再用正则抽字段",
         [("step-machine", "_robust_json_parse 的候选→清理→修复→抽取推进",
           "让读者看到每一步都返回新候选而不是就地改写，从而理解失败不会污染原始响应"),
          ("flow-chart", "_progressive_quote_fix 与 _extract_fields_with_regex 的降级分叉",
           "让读者看到字段抽取是最后一步而不是首选，从而理解正常 JSON 不会走正则猜测"),
          ("trace-path", "一条坏响应穿过各修复函数的轨迹",
           "让读者看到 _fix_json_escapes 与 _basic_json_cleanup 各自处理不同错误，从而理解修复是按错误类型分层"),
          ("state-diff", "修复前后 entity_name/description 的存在性",
           "让读者看到兜底只保证关键字段而非完整结构，从而理解下游仍有缺失字段的默认处理")]),

        ("图像模态描述与 base64 编码",
         "图片先做格式校验与大小限制，再编码成 base64 交给视觉模型，返回结构化实体与摘要",
         [("flow-chart", "validate_image_file 的格式与 50MB 上限分支",
           "让读者看到坏文件在编码前就被拒，从而理解模型调用不会被无效图片占用"),
          ("struct-layout", "_encode_image_to_base64 的输出前缀与媒体类型",
           "让读者看到编码前先用文件头签名校验、返回的是纯 base64 字符串，从而理解非图片内容不会被送进视觉请求"),
          ("sequence-diagram", "image item→vision model→entity_info 的往返",
           "让读者看到 caption 与 entity 一次返回，从而理解图像只调用一次模型")]),

        ("音频多 ASR 模式与分段合并",
         "同一段录音可走本地 faster-whisper、在线转录 API 或用户自定义函数；时间戳段落按 token 预算分组",
         [("matrix-grid", "local/online/custom 三种 ASR 模式的对照",
           "让读者看到自定义函数存在时 effective_asr_mode 被改为 custom，从而理解显式配置不会被调用方悄悄覆盖"),
          ("step-machine", "转写→归一化 segments→按 token 分段的推进",
           "让读者看到 _group_segments_by_tokens 保持时间顺序，从而理解合并后的段仍可定位回原音频"),
          ("struct-layout", "segment 字典的 start/end/text 字段",
           "让读者看到时间戳与文本同段存储，从而理解 chunk 正文能带出可检索的时间信息"),
          ("flow-chart", "transcribe 与 atranscribe 的同步/异步分派",
           "让读者看到异步路径走 asyncio.to_thread，从而理解阻塞式 ASR 不会卡住事件循环")]),

        ("视频场景检测、双通道对齐与窗口规划",
         "长视频先切场景、抽关键帧与音轨，再把视觉描述与语音片段按时间对齐，最后受场景数与 token 双重预算约束",
         [("arch-layers", "SceneDetect/OpenCV/VLM/ASR 四层来源",
           "让读者看到视觉与语音分别产出 segments 再 _merge_channels，从而理解双通道不是简单拼接文本"),
          ("timeline-gantt", "场景区间与语音片段在时间轴上的重叠",
           "让读者看到落在场景外的语音变成 audio-only 行，从而理解开头/中间/结尾的空白语音都不丢"),
          ("step-machine", "_plan_windows 按 max_scenes 与预算切窗的推进",
           "让读者看到超预算时先切窗再按 max_windows 重分配，从而理解窗口数有硬上限但不丢场景"),
          ("curve-plot", "窗口数与每窗 token 的取舍曲线",
           "让读者看到 max_windows 调小迫使每窗更长，从而理解上限与模型预算是一对约束")]),
    ]),

    ("F 图、归属与删除", [
        ("模态 chunk_id 与实体落库",
         "每个模态描述生成独立 chunk，chunk_id 绑定 doc_id，实体与关系写入 LightRAG 的图与向量存储",
         [("struct-layout", "chunk_data 的 token/content/full_doc_id/modal_* 字段",
           "让读者看到模态实体名、类型与摘要直接写进 chunk 行，从而理解删除时能按 modal_entity_name 找回归属"),
          ("graph-relate", "text_chunks、chunks_vdb 与 chunk_entity_relation_graph 的写入指向",
           "让读者看到同一 chunk_id 同时进文本存储与向量存储，从而理解检索与图实体共享同一来源 id"),
          ("flow-chart", "batch_mode 对实体提取路径的分支",
           "让读者看到批模式跳过逐条 LLM 调用，从而理解大规模文档的成本控制点"),
          ("state-diff", "doc_id 为空时 chunk_id 回退到自生成 id 的差异",
           "让读者看到老调用仍可用 chunk_id 当 doc id，从而理解向后兼容不靠改调用方")]),

        ("图合并的文档索引回补",
         "LightRAG 合并图时会覆盖文档索引，本仓用增量捕获器在合并后把实体名与关系对补回，避免删文档时误删共享实体",
         [("sequence-diagram", "merge→_IndexDelta→append_doc_index 的往返",
           "让读者看到 full_entities/full_relations 被替换成捕获器，从而理解原始合并逻辑不必修改"),
          ("collection-state", "entity_names 与 relation_pairs 的去重集合",
           "让读者看到 relation_pairs 按 tuple 去重、其他字段按值去重，从而理解重复合并不会产生重复索引"),
          ("state-diff", "合并前后 full_entities 记录的变化",
           "让读者看到 count 字段随去重后集合更新，从而理解它被下游当作真实数量"),
          ("graph-relate", "graph_lock 与 workspace 命名空间的关系",
           "让读者看到锁键是 workspace:GraphDB 或 GraphDB，从而理解多工作区并发合并互不干扰")]),

        ("级联删除与 legacy caption 恢复",
         "删除文档先让 LightRAG 清图/向量/KV，再清本仓状态与磁盘产物；旧格式写入的 caption 归属在删除前先重建",
         [("step-machine", "解析目录定位→核心删除→状态清理→媒体清理的推进",
           "让读者看到核心删除失败就早返回，从而理解不会留下图已删而状态还在的半截状态"),
          ("trace-path", "_resolve_parsed_output_dirs_for_deletion 的四级回退",
           "让读者看到内存位置→doc_status metadata→parse_cache→旧绝对路径依次尝试，从而理解升级前后的文档都能找到产物"),
          ("flow-chart", "legacy caption 共享 chunk id 时的拒绝分支",
           "让读者看到跨文档共享旧 id 直接报错要求重建，从而理解删除不会误伤别人的实体"),
          ("state-diff", "删除前后 entity_chunks 与 entities_vdb 的内容",
           "让读者看到存活 caption 被重放并受 source_ids_limit_method 约束，从而理解共享实体不会因一方删除而失去来源")]),
    ]),

    ("G 查询", [
        ("aquery 模式、回调与多模态上下文",
         "纯文本查询走 LightRAG 的多种模式，回调包裹开始/结束/错误事件，可选返回带引用的多模态上下文",
         [("matrix-grid", "local/global/hybrid/naive/mix/bypass 的模式格",
           "让读者看到模式直接透传给查询参数对象，从而理解本仓不重实现检索算法"),
          ("sequence-diagram", "_run_with_query_callbacks 包裹 aquery 的往返",
           "让读者看到异常也触发 on_query_error，从而理解监控不会漏掉失败查询"),
          ("state-diff", "return_multimodal_context 开关的返回结构",
           "让读者看到只有开启时才额外取 only_need_prompt 的引用上下文，从而理解默认路径没有二次查询")]),

        ("VLM 增强查询的图片替换",
         "检索到的上下文里若有图片路径，就替换成 base64 图片连同问题一起发给视觉模型，并保留可追溯的图片清单",
         [("step-machine", "取原始 prompt→提路径→建消息→调 VLM 的推进",
           "让读者看到只取 prompt 不生成答案，从而理解最终答案来自 VLM 而不是 LightRAG"),
          ("flow-chart", "没有可用图片时回退普通查询的分支",
           "让读者看到 prepared_images 为空就重新创建查询参数，从而理解增强是可选而不是必经"),
          ("struct-layout", "_PreparedVisionImage 的字段布局",
           "让读者看到图片数据与来源路径同处一条记录，从而理解返回时能给出 vision_input_images"),
          ("trace-path", "_process_image_paths_for_vlm 对安全目录的检查轨迹",
           "让读者看到超出允许目录的路径被跳过，从而理解提示注入不会借图片路径读任意文件")]),

        ("多模态查询内容增强与引用抽取",
         "查询时可附上图片/表格/公式，系统先让对应处理器生成描述再拼进问题；回答里的引用标记可被解析回结构",
         [("array-segments", "base_query 与各模态描述的拼接段",
           "让读者看到每段带 Related <type> content 前缀，从而理解模型能区分问题与附加材料"),
          ("flow-chart", "无专用处理器时退化为字符串截断的分支",
           "让读者看到 basic_desc 只取前 200 字符，从而理解未知模态仍有可消费的描述"),
          ("state-diff", "抽取前后引用标记与 MultimodalCitation 的对应",
           "让读者看到文本标记变成结构化字典，从而理解前端能直接渲染来源")]),
    ]),

    ("H 工程护栏与产物", [
        ("批量解析的增量清单与原子写",
         "批量处理把文件签名写进 manifest，下一轮跳过未变化文件；清单用同目录临时文件原子替换",
         [("struct-layout", "manifest 的 version/updated_at/files 布局",
           "让读者看到每个文件记录 path/size/mtime_ns/md5，从而理解变更判定不依赖解析内容"),
          ("step-machine", "tempfile.mkstemp→写 JSON→replace 的推进",
           "让读者看到临时文件带唯一前缀且同目录，从而理解并发批次不会互相覆盖半写文件"),
          ("flow-chart", "_filter_incremental_files 的 changed/skipped 分叉",
           "让读者看到文件消失时按 changed 处理，从而理解单个缺失文件不会中止整批"),
          ("state-diff", "配置签名变化前后 manifest 的判定差异",
           "让读者看到 parse_method 或额外参数变化使全部文件重跑，从而理解配置变更不会复用旧解析产物")]),

        ("回调事件与指标汇总",
         "解析、插入、模态、查询、批处理各阶段都能挂回调；MetricsCallback 汇总耗时与失败数",
         [("collection-state", "CallbackManager 的回调集合与事件日志",
           "让读者看到 register/unregister 操作同一列表且 enable_event_log 单独控制记录，从而理解观测与业务逻辑解耦"),
          ("step-machine", "dispatch 按事件名逐个回调的推进",
           "让读者看到异常回调不影响其他监听器，从而理解一个坏观察者不会拖垮摄取"),
          ("matrix-grid", "ProcessingEvent 名称与来源阶段的对照格",
           "让读者看到 on_parse_start 与 on_parse_error 成对出现，从而理解每个阶段都有成败两种事件")]),

        ("重试与熔断的状态机",
         "上游模型调用失败按指数退避重试；连续失败打开熔断器，半开状态只允许一次探针避免雪崩",
         [("step-machine", "closed→open→half-open→closed 的推进",
           "让读者看到 failure_threshold 与 reset_timeout 共同决定跃迁，从而理解熔断不是固定时间窗"),
          ("collection-state", "_generation 与 _trial_in_flight 的并发控制",
           "让读者看到旧代次的迟到的结果被丢弃，从而理解恢复后的探针不会被上一轮结果误判"),
          ("flow-chart", "_acquire_permission 对 open/half-open/closed 的分支",
           "让读者看到半开只放一个 token，从而理解恢复期不会瞬间打满上游"),
          ("curve-plot", "重试次数与等待时间的指数曲线",
           "让读者看到退避按倍数增长，从而理解重试既给恢复机会又不无限放大流量")]),

        ("Markdown 转 PDF 后端选择",
         "增强 Markdown 能按环境选 WeasyPrint 或 Pandoc；相对资源只在允许的目录内加载",
         [("flow-chart", "auto 后端按 _get_recommended_backend 的分叉",
           "让读者看到缺依赖时降级到可用后端而不是直接失败，从而理解导出在最小环境也能工作"),
          ("graph-relate", "base_url、_restricted_url_fetcher 与资源路径的指向",
           "让读者看到只放行 data URI 与指定目录，从而理解渲染远程 Markdown 不会任意读本地文件"),
          ("matrix-grid", "weasyprint/pandoc/pandoc_system 的能力对照",
           "让读者看到相对资源支持仅 WeasyPrint 具备，从而理解后端选择影响的是资源解析而非正文")]),
    ]),
]


def totals():
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }


if __name__ == "__main__":
    print(totals())
