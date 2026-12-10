# -*- coding: utf-8 -*-
"""cognita-main 的特性清单与图规划（wiki v2，阶段 A）。

**这份文件与 aerospike_features.py / mem0_features.py 同构，但条目零复用：
可迁移的只有三条颗粒度判据与 17 类骨架。** cognita 不是数据库内核，也不是
向量索引实现，而是一套把 RAG 拆成可替换组件的编排框架：模型网关统一四类
模型的注册与缓存，加载器把本地目录 / 网站 / TrueFoundry 数据目录变成带
FQN 与 hash 的批次，解析器把文件切成带来源元数据的 Document，索引作业用
状态机驱动增量 upsert，元数据与向量分别落到 Prisma 和 Qdrant，查询侧由
查询控制器装配四种 retriever 后走 LCEL 链生成答案。卡点集中在配置派生、
快照比对、解析器优先级、状态跃迁、先加后删的去重、检索器嵌套与流式输出。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\cognita-main，canonical）：
  backend/settings.py                          78 行 —— Settings 校验与派生字段
  backend/constants.py                         41 行 —— FQN_SEPARATOR / 元数据键 / DataSourceType
  backend/types.py                            535 行 —— DataPoint / Collection / 请求 DTO
  backend/utils.py                            141 行 —— flatten / run_in_executor / 进程池
  backend/modules/model_gateway/model_gateway.py 350 行 —— 四类模型注册与四个 Cache
  backend/modules/model_gateway/reranker_svc.py 91 行 —— Infinity /rerank 与 relevance_score
  backend/modules/model_gateway/audio_processing_svc.py 52 行 —— faster-whisper 流式转写
  backend/modules/dataloaders/loader.py        136 行 —— LOADER_REGISTRY 与批次契约
  backend/modules/dataloaders/local_dir_loader.py 93 行 —— copytree 与 lstat hash
  backend/modules/dataloaders/web_loader.py    149 行 —— sitemap 与 ETag/Last-Modified
  backend/modules/dataloaders/truefoundry_loader.py 117 行 —— FQN 下载与解压
  backend/modules/parsers/parser.py            142 行 —— PARSER_REGISTRY 与 MD5 缓存键
  backend/modules/parsers/unstructured_io.py    97 行 —— 远程切块与 Retry
  backend/modules/parsers/multi_modal_parser.py 168 行 —— PDF 页面渲染与 VLM 调用
  backend/modules/parsers/audio_parser.py      111 行 —— 转写拼接后二次切块
  backend/modules/parsers/video_parser.py      160 行 —— 音画双路汇总
  backend/modules/parsers/web_parser.py        190 行 —— AsyncWebCrawler 与 final_parser
  backend/indexer/indexer.py                   342 行 —— 同步、批次摄取与清理
  backend/indexer/argument_parser.py            72 行 —— job 入口参数
  backend/modules/metadata_store/base.py       213 行 —— BaseMetadataStore 与注册表
  backend/modules/metadata_store/prisma_store.py 365 行 —— Prisma 关联与事务删除
  backend/modules/vector_db/base.py             97 行 —— BaseVectorDB 抽象契约
  backend/modules/vector_db/__init__.py         22 行 —— SUPPORTED_VECTOR_DBS 工厂
  backend/modules/vector_db/qdrant.py          389 行 —— 集合创建、upsert、scroll、delete
  backend/modules/vector_db/mongo.py           360 行 —— Atlas 搜索索引与轮询
  backend/modules/vector_db/milvus.py          258 行 —— schema / FLAT 索引
  backend/modules/vector_db/singlestore.py     296 行 —— SQL 注入防护与 VECTOR 列
  backend/modules/vector_db/weaviate.py        148 行 —— class 名大小写与聚合
  backend/modules/query_controllers/base.py    218 行 —— 四种 retriever 装配与 SSE
  backend/modules/query_controllers/types.py   148 行 —— search_type 校验与 filter 转换
  backend/modules/query_controllers/example/controller.py 153 行 —— LCEL 链
  backend/modules/query_controllers/multimodal/controller.py 140 行 —— image_b64 汇总
  backend/server/app.py                        120 行 —— lifespan、进程池、异常处理
  backend/server/decorators.py                 269 行 —— query_controller 路由改写
  backend/server/routers/collection.py         158 行 —— collection 与 run 状态 API
  backend/migration/qdrant_migration.py        204 行 —— 跨环境迁移入口
  backend/migration/utils.py                   149 行 —— 自定义分片拒绝与配置重建
  repo_scale.py --show cognita-main 实测 10,011 行 / 93 文件 → T0-微（目标 20–30 页）。
  本清单 28 条，深页 8 条。

**README 声明与源码实测的出入（写在前面，免得照 README 编条目）**：
  - README 说「支持 Qdrant 和 SingleStore」；实际 backend/modules/vector_db/
    __init__.py 的 SUPPORTED_VECTOR_DBS 只注册了 qdrant，mongo / weaviate /
    singlestore 三类适配器都在文件里但被注释掉。清单按「源码只启用 Qdrant、
    其余是未接线适配器」写，不写「四种向量库开箱可用」。
  - README 说「支持 GraphDB / RAG Evaluation / 对话式 chatbot」列在未来规划；
    源码里没有图数据库查询、评测循环或对话历史管理，不编造成品特性。
  - README 说「Query Decompostion」；源码实际是 LangChain 的 MultiQueryRetriever，
    由 retriever_name="multi-query" 选择，不是自研的查询分解算法。
  - README 说「incremental indexing 默认开启」；源码 DataIngestionMode 默认
    INCREMENTAL，但 FULL 模式会额外删除旧向量，两种路径的失败出口不同。

**与 mem0 / rag-anything / HippoRAG / KAG / openrag / quivr 的对照**：
  - cognita 没有记忆抽取、实体图、BM25 融合或记忆作用域；它是把外部组件
    接进固定管线的框架，检索算法来自 LangChain，向量算法来自 Qdrant。
  - 核心可迁移概念只有「配置→加载→切块→索引→检索→生成」这条流水线，
    但这些同名阶段在其他 RAG 项目里实现完全不同，条目与图卡点一律按
    cognita 的真实字段（data_point_fqn、_data_point_hash、previous_snapshot、
    ingestion run 状态串、search_kwargs）写，不互相抄。
  - Qdrant / Prisma / LangChain / Infinity 是合法接入的组件，不在禁用表；
    HNSW / LSM / B+ 树 / COW 等底层算法 cognita 不实现，禁用。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "模型网关的四类模型注册与缓存",
    "加载器的快照过滤与批次产出",
    "ingestion run 状态机与失败出口",
    "多模态解析器的 PDF 到 VLM 流水线",
    "视频解析器的音画双路汇总",
    "Prisma 元数据存储的关联与事务",
    "Qdrant 增量 upsert 的先加后删",
    "四种检索器的装配与嵌套",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 配置与模型网关", [
        ("Settings 的环境校验与派生配置",
         "运维用环境变量启动服务；少填 MODELS_CONFIG_PATH 或非本地模式漏掉 ML_REPO_NAME 时，进程直接拒绝启动而不是带半套配置运行",
         [("struct-layout", "Settings 字段的分类排布",
           "让读者看到路径、元数据存储、向量库、模型配置与若干开关分别落在哪些字段，从而理解为什么模型配置路径是唯一必填的外部文件入口"),
          ("flow-chart", "_validate_values 的三条校验出口",
           "让读者看到缺配置路径、TFY_HOST 派生与本地模式豁免各自走一条分支，从而理解为什么报错发生在进程启动前而不是首次请求时"),
          ("state-diff", "设置 TFY_HOST 前后 LLM 网关地址的变化",
           "让读者看到 TFY_LLM_GATEWAY_URL 由 host 拼出、已有显式值不被覆盖，从而理解派生配置不会悄悄改掉手工指定值")]),

        ("模型网关的四类模型注册与缓存",
         "开发者在 YAML 里写 provider 与模型 ID，运行时按「provider/model」名字取 embedder、LLM、reranker 或音频服务，重复取用同一实例",
         [("array-segments", "model_providers 段与四类模型 ID 列表",
           "让读者看到同一 provider 下 embedding_model_ids / llm_model_ids / reranking_model_ids / audio_model_ids 分段声明，从而理解一个供应商如何同时贡献四种能力"),
          ("graph-relate", "provider_name 到模型全名再到 provider 配置的映射",
           "让读者看到 model_name_to_provider_config 用「provider/model」串做键、四类列表只存 ModelConfig，从而理解取实例时怎样找回 base_url 和 api_key"),
          ("collection-state", "四个 Cache 在启动后的占用状态",
           "让读者看到 embedder/llm/reranker/audio 各有独立 Cache 且上限为 MAX_CACHE_SIZE，从而理解一类模型被挤出不会连带清掉另一类"),
          ("flow-chart", "取实例时未注册与缺 API key 的两条拒绝路径",
           "让读者看到先查 model_name_to_provider_config 再取环境变量，从而理解配置错误在调用点就报出而不是变成网络层异常")]),

        ("模型实例的键设计与参数隔离",
         "同一个 LLM 用不同 temperature 或 streaming 开关会得到不同实例；reranker 的 top_k 也参与缓存键，避免参数串味",
         [("struct-layout", "LLM 与 reranker 的缓存键字段",
           "让读者看到 LLM 用 (model_config.name, stream) 二元组、reranker 用 (model_name, top_k)，从而理解同名模型不同参数为什么不会共用实例"),
          ("state-diff", "stream 从 False 改为 True 前后的缓存命中",
           "让读者看到只有键变化才新建 ChatOpenAI、模型名与 base_url 不变，从而理解流式开关不会改变模型本身"),
          ("curve-plot", "缓存上限与重复取实例的创建开销",
           "让读者看到实例数逼近上限后旧条目被淘汰、创建次数回升，从而理解缓存上限是内存与初始化代价的折中")]),

        ("reranker 的 Infinity 请求与相关性落回",
         "查询侧把候选文档交给远程 rerank 服务，按 relevance_score 降序取前 top_k，并把分数写回文档元数据供前端展示",
         [("sequence-diagram", "compress_documents 到 /rerank 再回文档的往返",
           "让读者看到请求体只带 query 与 documents 文本、return_documents 为 False，从而理解重排服务只回序号和分数而不回文档正文"),
          ("state-diff", "重排前后文档顺序与 relevance_score 字段",
           "让读者看到文档对象没变、只是 metadata 多了分数且顺序重排，从而理解这一步不产生新的文本"),
          ("curve-plot", "top_k 取值与返回文档数、尾延迟的取舍",
           "让读者看到 top_k 增大先提升覆盖率再主要增加延迟，从而理解为什么 top_k 要按 prompt 容量而不是按候选总数选")]),
    ]),

    ("B 数据源与加载", [
        ("DataSource FQN 与三类命名空间",
         "用户在 UI 里建的数据源被统一成 type::uri 形式；同名文件在不同数据源里不会互相覆盖",
         [("struct-layout", "BaseDataSource.fqn 的拼接结构",
           "让读者看到 FQN_SEPARATOR 固定为双冒号、type 与 uri 各占一段，从而理解本地目录与网站 URL 为什么能放进同一张表"),
          ("graph-relate", "DataSource、AssociatedDataSources 与 Collection 的指向",
           "让读者看到集合用 data_source_fqn 字符串引用数据源、又把解析配置挂在同一条关联上，从而理解一个集合能组合多个来源"),
          ("matrix-grid", "localdir / web / truefoundry 与URI形态的对照",
           "让读者看到 localdir 是路径、web 是 http 地址、truefoundry 是 data-dir FQN，从而理解为什么校验按类型分派")]),

        ("加载器注册表与 TrueFoundry 条件注册",
         "框架按数据源 type 找加载器；没配 TFY_API_KEY 时 truefoundry 类型根本不进注册表，而不是注册后运行时失败",
         [("collection-state", "LOADER_REGISTRY 的当前键集合",
           "让读者看到 localdir 与 web 总是存在、truefoundry 只在有 API key 时加入，从而理解注册时机就是能力开关"),
          ("flow-chart", "get_loader_for_data_source 找到与找不到的分叉",
           "让读者看到未注册类型直接抛 ValueError、不返回默认加载器，从而理解拼错 type 不会静默读空目录"),
          ("state-diff", "配置 API key 前后可用加载器列表的差异",
           "让读者看到差异只有一条注册表项、已有加载器不受影响，从而理解这个开关是增量式的")]),

        ("加载器的快照过滤与批次产出",
         "增量索引时系统拿上一轮 hash 表逐条比对：没变的文件被跳过，变化的按 batch_size 成批交给索引作业，失败批次单独记账",
         [("step-machine", "load_filtered_data 的过滤与产出推进",
           "让读者看到先算 data_point_fqn 再比 previous_snapshot、最后凑满批次才 yield，从而理解跳过判定发生在下载和解析之前"),
          ("state-diff", "同一文件改动前后 hash 与是否入选的差异",
           "让读者看到本地路径用 lstat 字符串、TrueFoundry 用「体积:updated_at」作 hash，从而理解不同来源的变更判定口径不同"),
          ("trace-path", "从 data_point_fqn 到 chunk 元数据键的轨迹",
           "让读者看到 _data_point_fqn 与 _data_point_hash 一路透传到向量库，从而理解检索回来后能反查源文件"),
          ("timeline-gantt", "拷贝、过滤、批次 yield 与摄取的时间重叠",
           "让读者看到迭代器按批次推进、摄取是 async for 消费，从而理解大目录不会一次性堆满内存")]),

        ("Web 加载器的 sitemap 与变更探测",
         "给一个网站地址即可抓取；开启 use_sitemap 时从 sitemap.xml 枚举页面，否则用 ETag 或 Last-Modified 判断页面是否更新",
         [("tree-ops", "sitemap XML 中 loc 与 lastmod 的兄弟节点关系",
           "让读者看到 lastmod 来自 loc 的下一个兄弟节点、缺失时回退到 HEAD 请求，从而理解站点不写 lastmod 也能做增量"),
          ("flow-chart", "ETag、Last-Modified 与今天日期的回退链",
           "让读者看到三者依次兜底、命中快照就 continue，从而理解无缓存头的站点最坏情况会每天重抓"),
          ("state-diff", "页面更新前后 content_hash 与是否入选的差异",
           "让读者看到 URL 作 data_point_uri、hash 换成新 ETag，从而理解网页集合的增量键是 URL 而不是临时文件名")]),

        ("批次迭代器与临时目录边界",
         "加载阶段把文件先落到临时目录再逐批吐出；索引端用 TemporaryDirectory 包住整个同步，退出时留不下半成品",
         [("sequence-diagram", "loader 到索引作业再到解析器的批次往返",
           "让读者看到 load_filtered_data 是异步生成器、ingest_data_points 逐批消费，从而理解内存占用由 batch_size 而不是文件总数决定"),
          ("space-scale", "batch_size 与临时目录中文件数的关系",
           "让读者看到 copytree 先整目录落下、再按批次切片，从而理解 temp 目录峰值不等于单批大小"),
          ("collection-state", "一次同步里 failed_data_point_fqns 的累积",
           "让读者看到失败 FQN 单独收集并在批次结束后统一写错误，从而理解 raise_error_on_failure=False 仍会留下完整失败清单")]),
    ]),

    ("C 解析与切块", [
        ("解析器注册表与扩展名优先级",
         "同一扩展名可注册多个解析器；集合没指定就用注册顺序里的第一个，指定了名字则按名字精确取",
         [("matrix-grid", "扩展名与解析器名称的命中格",
           "让读者看到 PARSER_REGISTRY_EXTENSIONS 是列表而 PARSER_REGISTRY 是字典，从而理解默认选择与显式选择走的是两条路径"),
          ("graph-relate", "register_parser 同时写入两张表的指向",
           "让读者看到注册时既写名字表又按 supported_file_extensions 写扩展名表，从而理解新增解析器不需要改调用方"),
          ("flow-chart", "无解析器、未指定配置与指定未知名字的三条出口",
           "让读者看到缺扩展名返回 None、未知名字抛 ValueError，从而理解跳过文件与配置错误是两种不同语义")]),

        ("UnstructuredIoParser 的远程切块与重试",
         "把文件 POST 到 unstructured 服务，用 by_title 策略切成不超过 max_chunk_size 的块；429 与 5xx 由 Retry 自动退避",
         [("sequence-diagram", "本地文件到 /general/v0/general 再回 Document 的往返",
           "让读者看到请求体带 strategy、languages 与 chunking_strategy，从而理解切块策略在服务侧而不在 cognita 本地"),
          ("struct-layout", "Retry 的 total、backoff_factor 与状态列表",
           "让读者看到 429/500/502/503/504 才重试且只允许 POST，从而理解网络抖动与永久错误不会被同等对待"),
          ("state-diff", "切块前后文本长度与 metadata 来源",
           "让读者看到 page_content 来自 payload.text、metadata 直接取服务返回值，从而理解页码等信息不是本地算出来的")]),

        ("多模态解析器的 PDF 到 VLM 流水线",
         "给 PDF 或图片配一个视觉模型，系统逐页渲染成 base64、按 30 页一组并发调用 VLM，只保留有文本的结果",
         [("step-machine", "get_chunks 从取页到生成 Document 的推进",
           "让读者看到每页先渲染成 PNG 再 encode、gather 后才过滤 contains_text，从而理解空回应页不会变成空文档"),
          ("array-segments", "HumanMessage.content 中 text 与 image_url 的排布",
           "让读者看到提示词在数组首位、图片以 data:image/jpeg;base64 附后，从而理解视觉模型拿到的是图文混合消息"),
          ("trace-path", "page_number 从渲染到 _create_document 的轨迹",
           "让读者看到页码由 page.number+1 生成又写进 metadata，从而理解引用能定位回原 PDF 的哪一页"),
          ("timeline-gantt", "分组并发调用与组间 sleep 的时间线",
           "让读者看到同组 30 页并发、组间强制等待 5 秒，从而理解限流是按组而不是按页控制")]),

        ("音频解析的流式转写与二次切块",
         "音频先送到 faster-whisper 服务拿流式 JSON 行，拼接成全文后再交给 UnstructuredIoParser 按字符数切块",
         [("sequence-diagram", "文件流到 /v1/audio/transcriptions 再回文本行的往返",
           "让读者看到响应按行 yield 且要剥掉 data: 前缀，从而理解转写是流式的而不是等整段返回"),
          ("state-diff", "转写行解析前后与临时 txt 的生命周期",
           "让读者看到每行取 JSON 的 text 字段、写入临时文件后切块再删除，从而理解临时文件不进集合"),
          ("flow-chart", "JSON 解码失败与缺 text 键的两条错误出口",
           "让读者看到两种异常都直接上抛、不降级为空文本，从而理解坏响应不会悄悄产出空文档")]),

        ("视频解析器的音画双路汇总",
         "一个视频同时按 fps 抽帧交给视觉模型、抽音轨交给音频模型，两路结果拼成同一份文档列表",
         [("layer-graph", "视频、帧序列、音轨与两类解析器的分层",
           "让读者看到帧与音频共用同一临时目录但走不同解析器，从而理解两条支路的失败互不影响"),
          ("timeline-gantt", "抽帧、VLM 识别、抽音频与转写的时间重叠",
           "让读者看到帧先逐张处理再抽音频，从而理解 total_frames 截断只缩短视觉支路"),
          ("collection-state", "parsed_video_text 与 audio_text 的合并结果",
           "让读者看到最终返回是两段列表直接相加，从而理解视频没有独立的跨模态融合步骤")]),
    ]),

    ("D 索引作业与元数据", [
        ("ingestion run 状态机与失败出口",
         "每次索引都有独立 run 记录；取快照、摄取、清理各有成功与失败状态，任何一步失败都留下可查询的终态",
         [("step-machine", "INITIALIZED 到 COMPLETED 的状态推进",
           "让读者看到每个阶段开始与结束各更新一次 status，从而理解 API 查到的状态是作业真实进度而不是估计值"),
          ("flow-chart", "快照失败、摄取失败与清理失败的三条分支",
           "让读者看到失败前先写 FAILED 再抛异常，从而理解 run 记录不会因为进程退出而停在中间态"),
          ("state-diff", "成功与失败两条路径的终态差异",
           "让读者看到成功落到 COMPLETED、失败落到 FETCHING_EXISTING_VECTORS_FAILED 等具体状态，从而理解失败诊断要结合末次 status 与 errors 字段一起看")]),

        ("全量与增量：旧向量快照的获取与清理",
         "索引前先列出向量库里该来源的旧向量做 fqn→hash 映射；FULL 模式结束后把整批旧向量删掉，INCREMENTAL 只跳过未变项",
         [("sequence-diagram", "list_data_point_vectors 到清理的往返",
           "让读者看到快照在摄取之前取、清理在摄取之后做，从而理解 FULL 模式不会把刚写入的新向量当旧向量删"),
          ("matrix-grid", "模式与「跳过 / 覆盖 / 删除」的组合格",
           "让读者看到 INCREMENTAL 只跳过同 hash、FULL 在末尾删旧集，从而理解两种模式的清理责任不同"),
          ("timeline-gantt", "取快照、摄取与清理的时间顺序",
           "让读者看到清理独占最后一个阶段，从而理解中途失败会留下新旧并存的临时状态")]),

        ("批次切块与 chunk 元数据注入",
         "每个切块在写入向量库前被补上源文件标识：_data_point_fqn、_data_point_hash、路径与数据源 FQN",
         [("struct-layout", "enrich_chunk_with_data_point_metadata 写入的四类元数据键",
           "让读者看到数据源 FQN 用下划线开头而其余用常量键，从而理解检索过滤与展示各用哪一字段"),
          ("array-segments", "切块列表到 documents_to_be_upserted 的拼接",
           "让读者看到一批多个文件的切块被 extend 到同一列表，从而理解 upsert 粒度是批而不是文件"),
          ("state-diff", "注入前与注入后 chunk.metadata 的差异",
           "让读者看到 page_content 不变、只增加来源字段，从而理解引用溯源不需要重新解析文件")]),

        ("Prisma 元数据存储的关联与事务",
         "集合、数据源、摄取 run 与 RAG 应用存在 Postgres；关联数据源时批量查再整体写回 JSON，删除集合可用事务连 run 一起清",
         [("graph-relate", "Collection 与 associated_data_sources 的拥有关系",
           "让读者看到关联字典以 data_source_fqn 为键、值里同时放解析配置和数据源实体，从而理解集合是组合而非外键关联"),
          ("step-machine", "批量查数据源、合并字典、写回的推进",
           "让读者看到先 find_many 再逐条构造 AssociatedDataSources，从而理解未找到来源会在写回前就报错"),
          ("state-diff", "include_runs 开关下的删除范围差异",
           "让读者看到事务内先删 ingestionruns 再删 collection，从而理解关闭开关会留下孤立 run 记录"),
          ("flow-chart", "删除数据源时仍被集合引用的拒绝分支",
           "让读者看到先遍历全部集合再决定是否删除，从而理解这个保护发生在元数据层而不是数据库外键")]),

        ("本地进程池与远程作业双路径",
         "本地模式在进程池里跑索引作业；部署模式用 JOB_FQN 触发远程 job，缺配置时请求直接失败",
         [("flow-chart", "run_as_job 与 settings.LOCAL 的分叉",
           "让读者看到两者任一成立就走不同分支，从而理解本地调试不会误触发远程部署"),
          ("sequence-diagram", "API 到进程池或 trigger_job 的往返",
           "让读者看到进程池路径忽略 future、远程路径只传五个参数，从而理解两条路径的失败可见性不同"),
          ("timeline-gantt", "提交、作业执行与 run 状态更新在时间上的重叠",
           "让读者看到 run 先落库再提交作业，从而理解状态页能在作业启动前就查到记录")]),
    ]),

    ("E 向量库适配", [
        ("BaseVectorDB 契约与 provider 工厂",
         "新增向量库只需实现八方法契约并注册到 SUPPORTED_VECTOR_DBS；调用方只认配置里的 provider 字符串",
         [("arch-layers", "服务、工厂、BaseVectorDB 与外部向量库的分层",
           "让读者看到服务层只拿 VECTOR_STORE_CLIENT、不 import 具体客户端，从而理解换后端不需要改路由代码"),
          ("matrix-grid", "已注册与源码存在但未接线的后端对照",
           "让读者看到只有 qdrant 在 SUPPORTED_VECTOR_DBS 里、mongo/weaviate/singlestore 被注释，从而理解 README 的能力声明要按注册表读"),
          ("flow-chart", "未知 provider 的拒绝分支",
           "让读者看到工厂用 ValueError 而不是回退默认，从而理解拼错 provider 会在启动时暴露")]),

        ("Qdrant 集合创建与 payload 索引",
         "建集合时先嵌一段样本文本拿到维度，再按 COSINE 距离建向量并给 _data_point_fqn 建 KEYWORD 索引",
         [("struct-layout", "VectorParams 的 size、distance 与 on_disk 字段",
           "让读者看到维度来自样本文本而不是配置文件、on_disk 打开，从而理解换嵌入模型必须重建集合"),
          ("flow-chart", "本地路径与远程 URL 的客户端构造分支",
           "让读者看到 local 用固定目录、远程从 URL 解析端口并套 QdrantClientConfig，从而理解地址配置错误的报错位置"),
          ("space-scale", "向量维度、副本数与磁盘占用的关系",
           "让读者看到 replication_factor 固定为 3、向量放在磁盘，从而理解容量规划要乘副本数")]),

        ("Qdrant 增量 upsert 的先加后删",
         "增量写入时先用 scroll 找出同 fqn 的旧点 ID，再 add_documents 写新点，最后按 ID 批量删除旧点",
         [("sequence-diagram", "scroll 旧点、add_documents、delete 的往返",
           "让读者看到先收集旧 ID 再写入、最后才删，从而理解中途失败会留下旧点而不是丢失内容"),
          ("collection-state", "record_ids_to_be_upserted 的分批删除状态",
           "让读者看到旧 ID 按 BATCH_SIZE 切片删、每片独立调用，从而理解大集合不会一次构造超长请求"),
          ("state-diff", "upsert 前后同 fqn 点集合的差异",
           "让读者看到新点写入后再删旧点，同一 fqn 短暂存在两份，从而理解查询侧需要按 hash 判断新旧"),
          ("trace-path", "从 _data_point_fqn 到 MatchAny 过滤条件的轨迹",
           "让读者看到 scroll 用 metadata 路径加 MatchAny 而不是向量距离，从而理解这一步只按来源标识找旧点")]),

        ("Qdrant 集合迁移与自定义分片拒绝",
         "运维可以把一个集合从一套 Qdrant 迁到另一套；同实例同名时自动改名，配置与 payload 索引先重建再搬数据",
         [("flow-chart", "同源同名、跨源已存在与 overwrite 的分支",
           "让读者看到三种情形分别改名、拒绝与覆盖，从而理解误操作不会静默覆盖目标集合"),
          ("state-diff", "迁移前后集合配置字段的对照",
           "让读者看到向量配置、副本数、wal 与量化配置逐项复制，从而理解遗漏任何一项都会让目标集合行为不同"),
          ("sequence-diagram", "源客户端 scroll 到目标客户端 upload_points 的往返",
           "让读者看到每批带 wait=True 上传、末尾再比 count，从而理解数量不一致时只是告警而不是自动回滚")]),
    ]),

    ("F 查询检索与服务端", [
        ("查询控制器装饰器与动态路由",
         "开发者写一个类加 @query_controller 与 @post，框架把它变成 /retrievers/... 的 FastAPI 路由并在启动时挂到 app",
         [("arch-layers", "装饰器、注册表、FastAPI app 的层次",
           "让读者看到路由生成与 app.include_router 分两步，从而理解控制器文件被 import 是注册的前提"),
          ("graph-relate", "tag、prefix 与方法路径的拼接关系",
           "让读者看到 /retrievers/ 前缀加 tag 再加方法 __path__，从而理解为什么 basic-rag 的 answer 挂在特定路径"),
          ("flow-chart", "类方法与 HTTP 方法标记的筛选分支",
           "让读者看到只有带 method 属性的函数才进路由，从而理解普通辅助方法不会意外暴露成 API")]),

        ("retriever 配置的 pydantic 校验分支",
         "请求里的 search_type 决定必需的 search_kwargs：similarity 要 k、mmr 要 k 与 fetch_k、阈值模式要 score_threshold",
         [("matrix-grid", "三种 search_type 与必需参数的对照格",
           "让读者看到缺参会在 model_validator 里 assert 失败，从而理解错误在请求解析期而不是检索期报出"),
          ("flow-chart", "retriever_name 决定配置子类的分支",
           "让读者看到四种名字分别落到四个配置类，从而理解多查询与压缩组合能叠加参数"),
          ("struct-layout", "filter 到 QdrantFilter 的转换位置",
           "让读者看到 filter 在校验后被 model_validate 成 QdrantFilter，从而理解过滤语法由向量库决定")]),

        ("四种检索器的装配与嵌套",
         "框架可装配基础向量检索、上下文压缩、多查询以及两者叠加四种 retriever，后两者会再调用模型网关",
         [("tree-ops", "retriever_name 到具体 retriever 树的展开",
           "让读者看到 contextual-compression-multi-query 以压缩检索器为 base_retriever，从而理解嵌套顺序决定了先改写还是先重排"),
          ("graph-relate", "retriever、compressor 与 LLM 的引用关系",
           "让读者看到压缩器来自 reranker、改写器来自 LLM，从而理解一个检索请求可能触发两次模型调用"),
          ("state-diff", "基础检索与叠加检索的候选集差异",
           "让读者看到压缩器把 top_k 之外的候选裁掉，从而理解召回数与最终上下文数不是同一个量")]),

        ("LCEL 链与流式 SSE 输出",
         "查询控制器把检索、可选联网补充、prompt、LLM 与输出解析串成一条链；stream=true 时按事件流回传答案与文档",
         [("step-machine", "RunnableParallel 到 prompt 再到 LLM 的推进",
           "让读者看到 context 与 question 并行产出、internet_search 插在最前，从而理解联网内容如何进入同一上下文"),
          ("flow-chart", "stream 开关分流到 SSE 与普通 JSON 的分支",
           "让读者看到两条路径走不同的序列化函数、公共链相同，从而理解流式不会改变答案内容"),
          ("trace-path", "一次流式回答中 Docs 与 Answer 事件的顺序",
           "让读者看到 context 事件先于答案块、末尾补 end 事件，从而理解客户端何时能停止等待")]),

        ("多模态问答的生成路径",
         "多模态控制器把检索文档里的 image_b64 挑出来，连同问题组成图文消息交给视觉模型，文档里的图片字段随即被移除",
         [("collection-state", "images_set 与文档元数据的变化",
           "让读者看到图片先入集合再从 doc.metadata 弹出，从而理解返回给前端的文档不会夹带大段 base64"),
          ("array-segments", "HumanMessage 中文本与多张图片的排布",
           "让读者看到文本段在首、每张图各占一个 image_url 段，从而理解视觉模型如何同时 seeing 多页"),
          ("flow-chart", "有联网结果与无联网结果两条提示词分支",
           "让读者看到联网摘要被追加成 Context 段、默认提示词只在格式化失败时兜底，从而理解提示词来源可追溯")]),

        ("进程池健康检查与自动重启",
         "服务启动时按 PROCESS_POOL_WORKERS 建 spawn 进程池，后台每 5 秒投递一个空任务探活，失联就关池重建",
         [("timeline-gantt", "探活任务与正常索引作业的时间线",
           "让读者看到探活与索引共用同一池、失败才触发重启，从而理解健康检查会占用一个执行槽"),
          ("state-diff", "重启前后 process_pool 对象与健康检查任务",
           "让读者看到旧池 shutdown(wait=True) 后再建新池、检查任务不变，从而理解在途作业不会被静默丢弃"),
          ("flow-chart", "探活成功与异常两条路径",
           "让读者看到异常才调 restart_pool、正常路径只 sleep，从而理解日志里的失败不是每次都会重启")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    return dict(pages=pages, figs=figs, deep=deep,
                std=pages - deep, words=deep * 6800 + (pages - deep) * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<24}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
