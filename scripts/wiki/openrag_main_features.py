# -*- coding: utf-8 -*-
"""openrag-main 的特性清单与图规划（wiki v2）。

这份文件与 aerospike_features.py / hnswlib_features.py 同构，但条目零复用：
可迁移的只有三条颗粒度判据与 17 类骨架。openrag-main 不是向量索引库、不是
单机 KV 引擎，也不是「上传即搜索」的玩具 RAG；它是一套带完整运维面的 RAG
平台：FastAPI 后端用 OpenSearch 做混合检索，embedding 空间按模型动态发现，
摄取经 Docling 两阶段转换与 backend-owned bulk 写入，失败按子串归类成用户
可操作/可重试，agent 用 Pydantic AI 跑工具循环，连接器与知识过滤承担租户
边界，另有 API Key / MCP / 运行时迁移等平台能力。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\openrag-main，repo_scale 实测
137,998 行 / 574 文件 / T2-中档）：
  src/services/search_service.py          1,444 行 —— 混合检索、facet、suggest
  src/services/search_cache.py              173 行 —— singleflight TTL 缓存三件套
  src/services/search_suggest.py            166 行 —— 预览与候选词纯函数
  src/services/llm_gateway.py              2,146 行 —— provider 路由与错误安全边界
  src/services/model_catalog.py              706 行 —— LiteLLM 目录与能力标记
  src/services/task_service.py             2,256 行 —— 任务状态机、失败归类、退避
  src/services/processors.py               1,896 行 —— 四类 file processor
  src/services/docling_service.py            988 行 —— 转换、OCR、状态快照
  src/services/docling_polling_service.py    224 行 —— 后端两阶段轮询
  src/services/document_index_writer.py      477 行 —— bulk 写入与作用域 chunk id
  src/services/collection_membership.py      486 行 —— 知识过滤标签携带
  src/services/chat_service.py               924 行 —— Langflow/原生对话与 nudges
  src/services/native_chat_agent.py          956 行 —— Pydantic AI agent 与工具
  src/services/session_ownership_service.py  493 行 —— 会话所有权三模式
  src/utils/filename_claims.py               188 行 —— 在途文件名占用
  src/utils/embedding_fields.py              330 行 —— 向量字段与空间
  src/connectors/connection_manager.py       800 行 —— 连接器连接与 webhook
  src/connectors/google_drive/connector.py 1,198 行 —— Drive ACL 与 BFS 展开
  src/connectors/onedrive/connector.py     1,106 行 —— OneDrive 增量与订阅
  src/mcp_http/server.py                     316 行 —— MCP 工具映射与路由策略
  src/services/api_key_service.py            426 行 —— API Key HMAC
  src/db/migrations_runtime.py               614 行 —— 运行时迁移链

**与同域前序 RAG 项目的对照**：本清单只写 openrag-main 源码里真实存在的机制。
其他 RAG 项目的记忆图、文档解析管线、知识图谱三元组、异步任务框架等叫法一律
不借用；本项目有自己的 chunk/embedding/agent 术语，但那是通用 RAG 词，不是
串词。向量索引算法由 OpenSearch 的 JVector/disk_ann 提供，本项目只构造字段
mapping 与查询体，不实现 HNSW 或 IVF 算法，所以那些算法专属词不写进条目。
README 说「Agentic RAG workflows — Advanced orchestration with re-ranking and
multi-agent coordination」：源码里确有 Pydantic AI 的 agent 工具循环与
dis_max 混合排序，但没有名为 re-rank 的独立重排模块，也没有多 agent 协作调度，
规划里不把这些说法当成特性。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "多模型 KNN 与 dis_max 混合排序",
    "inner kNN 过滤与 exact fallback",
    "num_candidates 不支持时的降级重发",
    "Singleflight 缓存与 generation 失效",
    "动态 mapping 的并发竞态处理",
    "bulk 部分失败与选择性重试",
    "UploadTask 与 FileTask 的状态机",
    "不可重试文件错误的子串判定",
    "OpenSearch 传输错误的分类元数据",
    "两阶段轮询把 Langflow 槽位让出",
    "SUCCESS 后仍需取到结果 payload",
    "filename_claims 的在途文件名占用",
    "claim 被拒后的 holder 失败回退",
    "Pydantic AI 驱动的原生 agent 循环",
    "nudges 的原生与 Langflow 双路",
    "会话所有权的三种存储模式",
    "原子替换与目录 fsync 的持久化",
    "Google Drive 快捷方式与 BFS 展开",
    "provider:model 的路由消歧",
    "MCP streamable HTTP 的工具暴露",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 混合检索与排序", [
        ("过滤子句到 OpenSearch DSL 的翻译",
         "搜索页的 knowledge filter、日期范围与连接器类型能一起生效；空值列表被翻译成不可能值，避免误放开全库",
         [("flow-chart", "filter_key 到查询字段的映射分叉",
           "让读者看到 _SEARCH_FILTER_FIELDS 把 data_sources 翻成 filename、document_types 翻成 mimetype，从而理解前端字段和索引字段不是同一套命名"),
          ("struct-layout", "mapping-compatible 字段的 keyword 双分支",
           "让读者看到 web_source_id 同时查 keyword 与非 keyword 字段，从而理解老索引没改 mapping 时过滤也不会失效"),
          ("matrix-grid", "空列表与单值多值三种过滤的生成格",
           "让读者看到空列表走 __IMPOSSIBLE_VALUE__、单值走 term、多值走 terms，从而理解清空筛选不是取消筛选")]),

        ("embedding 空间发现与逐模型向量",
         "库里混用了多个 embedding 模型时，搜索能自动为每个空间各生成一份查询向量，不必让用户选模型",
         [("sequence-diagram", "过滤条件到 composite 聚合分页的往返",
           "让读者看到 build_embedding_space_aggregation 按 space_id 与 embedding_model 两路翻页，从而理解空间发现不是一次查询就完"),
          ("collection-state", "SPACES_CACHE 中按用户与过滤指纹的条目",
           "让读者看到 key 是 (user_id, fingerprint(filter_clauses))，从而理解 per-user 客户端下缓存不会跨用户串"),
          ("graph-relate", "EmbeddingSpace 的 space_id、route_model 与 field_identity",
           "让读者看到同一个空间有三个不同用途的标识，从而理解查询路由与字段名为什么要分开存")]),

        ("多模型 KNN 与 dis_max 混合排序",
         "语义相近但字面不同的文档也能排上来，同时关键词命中的文档仍保留权重；任一模型失败不会拖垮整次搜索",
         [("arch-layers", "向量字段、knn 子句、dis_max 与 multi_match 的层次",
           "让读者看到 knn_queries 先聚到 dis_max、再与 multi_match 并列进 bool.should，从而理解 0.7/0.3 权重加在哪一层"),
          ("sequence-diagram", "gather 并发生成向量后逐空间收结果的时序",
           "让读者看到 return_exceptions=True 后失败的 space 只记进 failed_models，从而理解单个 provider 挂掉不会让整页搜索报错"),
          ("state-diff", "有向量与全失败时 should 子句与 boost 的差异",
           "让读者看到 keyword boost 从 0.3 变成 1.0，从而理解降级不是丢结果而是改权重"),
          ("curve-plot", "语义权重 0.7 与关键词权重 0.3 的取舍",
           "让读者看到调高语义权重会压低精确词命中，从而理解默认比例是按混合检索的常见分布选的")]),

        ("inner kNN 过滤与 exact fallback",
         "带知识过滤的语义搜索先过滤再选近邻，避免只拿到全局 top-k 再被过滤掉；引擎不支持时就走精确打分",
         [("flow-chart", "读 mapping 后判断 supports_inner_knn_filter 的分支",
           "让读者看到 nmslib 一类引擎被改走 build_exact_filtered_knn_query，从而理解同一份过滤为什么有两条查询路径"),
          ("state-diff", "原生 filter 在 knn 内与独立 exact 查询的差异",
           "让读者看到前者只在候选集内筛、后者先筛全集再算分，从而理解过滤位置决定召回边界"),
          ("graph-relate", "vector_fields、field_def 与 knn_clause 的指向",
           "让读者看到 field_def 缺失时保留原生子句，从而理解 mapping 读不到也要能继续服务")]),

        ("num_candidates 不支持时的降级重发",
         "老版本 OpenSearch 集群不认 num_candidates 参数时，搜索自动去掉该参数重发一次，用户看不到报错",
         [("step-machine", "深拷贝 search_body 并逐个 knn 删参数的推进",
           "让读者看到 fallback_search_body 从 function_score 里取回 bool 再删 num_candidates，从而理解降级只改一个参数"),
          ("sequence-diagram", "首查报 unknown field 到重发成功的往返",
           "让读者看到 query_span 记下 retried_without_num_candidates，从而理解降级可在 trace 里被观测"),
          ("flow-chart", "disk space 错误与参数错误的两条出口",
           "让读者看到磁盘满直接抛 OpenSearchDiskSpaceError 而不重试，从而理解无意义重试不会掩盖容量故障")]),

        ("token 查询的文件级收窄",
         "查 SKU、版本号或代码标识符这类词时，只保留字面命中的文件，避免语义扩散到无关文档",
         [("flow-chart", "_is_exact_token_query 的正则分叉",
           "让读者看到含标点或字母数字混排才判 token，从而理解普通自然语言查询不会被误收窄"),
          ("state-diff", "收窄前后 chunks 与 aggregations 的变化",
           "让读者看到没有文件字面命中时原样返回，从而理解精确词查不到也不会把结果清空"),
          ("collection-state", "exact_files 集合与重建后的 facet 桶",
           "让读者看到 filename 与 text 都被扫进 exact_files，从而理解文件名命中也算证据")]),

        ("分数阈值与 function_score 的 DLS 陷阱",
         "用户可以设 score_threshold 过滤低分结果；实现刻意不放在查询顶层，避开 DLS 常量分把命中抬过阈值",
         [("struct-layout", "function_score 包住 bool 查询的嵌套结构",
           "让读者看到 min_score 在 function_score 内而不是顶层，从而理解 DLS 常量分不会污染阈值"),
          ("state-diff", "阈值 0 与非 0 时 query_block 的形状",
           "让读者看到只有大于 0 才多一层 function_score，从而理解默认路径不增加查询开销"),
          ("curve-plot", "阈值升高时召回与精确率的变化",
           "让读者看到曲线交叉点决定可用阈值，从而理解阈值不是越高越好")]),

        ("facet 聚合与站点元数据排除",
         "搜索结果页能按文件名、类型、 owner、连接器与 embedding 模型展示分面计数，同时不把无正文的站点记录算进来",
         [("collection-state", "五路 terms 聚合与 owners 的 cardinality 子聚合",
           "让读者看到 owners 额外带 top_hits 取 owner_name，从而理解展示名不用再回表查"),
          ("flow-chart", "result_mode=chunks 时追加 must_not 的分支",
           "让读者看到 web_source 与 web_page_manifest 被排除，从而理解空正文记录不会变成空上下文"),
          ("matrix-grid", "facet 名称与索引字段的对照格",
           "让读者看到 embedding_models 对应 embedding_model、connector_types 对应 connector_type，从而理解前端标签与字段不是直译")]),
    ]),

    ("B 缓存、建议与降级信号", [
        ("Singleflight 缓存与 generation 失效",
         "singleflight 让输入搜索框时大量近似请求并发打进来时相同 key 只算一次；批量写索引后能整批失效旧结果",
         [("state-diff", "命中、在途与 generation 变化后的三态",
           "让读者看到 clear() 会递增 _generation，从而理解旧计算不会在失效后写回脏值"),
          ("sequence-diagram", "多个等待者 shield 同一个 future 的时序",
           "让读者看到取消的等待者不会取消共享 future，从而理解一个客户端断开不会打断别人的查询"),
          ("collection-state", "TTLCache 与 _inflight 字典的当前内容",
           "让读者看到两者分开存，从而理解失败的 compute 不会留下缓存项")]),

        ("查询向量缓存与文本归一化",
         "同一个查询反复输入不再重复付费调 provider；大小写保留、空白折叠，因为大小写会改变向量",
         [("struct-layout", "(route_model, normalize_embedding_text(query)) 的键结构",
           "让读者看到键里带 route_model 而不是裸模型名，从而理解同一模型不同路由不会共用错误向量"),
          ("flow-chart", "cacheable 拒绝存储带 warnings 的结果",
           "让读者看到降级响应不被钉住整个 TTL，从而理解瞬时故障能自行恢复"),
          ("state-diff", "normalize_query 与 normalize_embedding_text 的差异",
           "让读者看到前者小写、后者保大小写，从而理解结果缓存与向量缓存的键不能混用")]),

        ("建议候选从高排名 chunk 文本提取",
         "用户输入前几个字母时，建议框从命中文档里抽出真实存在的后续词，而不是靠固定词表猜",
         [("trace-path", "从 normalize_suggest_query 到 extract_candidates 的路径",
           "让读者看到 query 被正则转义后用 \\s+ 匹配空白，从而理解跨行文本也能补全"),
          ("collection-state", "Counter 中 completion 与下一词的计数",
           "让读者看到下一词命中 _STOPWORDS 会被丢掉，从而理解补全不会停在 the/of 这类词"),
          ("matrix-grid", "MIN_QUERY_LENGTH 与 MAX_QUERY_LENGTH 的四格",
           "让读者看到过短与 * 直接返回空，从而理解通配合不产生建议")]),

        ("预览片段的 keyword 与 semantic 取舍",
         "建议项下的一行说明优先显示带高亮的原文片段，没有高亮时退到最相关句子，且不会留下半个 mark 标签",
         [("step-machine", "_trim_fragment 围绕第一个 <mark> 裁剪的推进",
           "让读者看到预算按 1:2 分给前后文，从而理解长高亮片段也能保留上下文"),
          ("state-diff", "keyword 预览与 semantic 预览的来源差异",
           "让读者看到有 <mark> 就标 keyword、否则走 best_sentence，从而理解预览类型反映证据强度"),
          ("tree-ops", "strip_marks、_PARTIAL_TAG_AT_END 与 rfind 的下切路径",
           "让读者看到截断后会检查未闭合标签，从而理解前端不会渲染出半截标签")]),

        ("用户维度缓存失效与建议计数",
         "某个用户删了文档后，只清掉这个用户的建议与空间缓存，其他用户的缓存不受影响",
         [("flow-chart", "discard_where 按 key 首元素匹配的分支",
           "让读者看到 invalidate_user_suggestions 用 tuple[0]==user_id，从而理解失效粒度是用户级"),
          ("state-diff", "失效前后 SUGGEST_CACHE 与 SPACES_CACHE 的差异",
           "让读者看到 QUERY_EMBEDDING_CACHE 被刻意保留，从而理解最贵的付费调用不因索引变动重做"),
          ("space-scale", "三档 TTL 与容量的比例",
           "让读者看到向量 3600s/512、空间 60s/256、建议 45s/512，从而理解缓存预算按调用代价分配")]),

        ("磁盘空间错误与降级告警信号",
         "OpenSearch 磁盘满时返回明确错误，部分 embedding 模型不可用时只给前端一条非致命警告",
         [("flow-chart", "is_disk_space_error 在首查与重查两处的命中",
           "让读者看到两处都会抛 OpenSearchDiskSpaceError，从而理解重试路径不会掩盖容量问题"),
          ("struct-layout", "warnings 里 code、models 与 semantic_search_available 字段",
           "让读者看到警告带模型列表与剩余语义能力，从而理解 UI 能精确说明降级范围"),
          ("collection-state", "failed_models 与 query_embeddings 的此消彼长",
           "让读者看到全失败时 semantic_search_available 为 false，从而理解关键词回退是可解释的")]),
    ]),

    ("C 向量字段与索引写入", [
        ("每个模型一个 chunk_embedding 字段",
         "换 embedding 模型不需要重建索引，新模型的向量写进自己的字段，老字段继续可读",
         [("struct-layout", "chunk_embedding_{normalized} 字段名的拼装",
           "让读者看到 normalize_model_name 把冒号斜杠点都换成下划线，从而理解字段名在 OpenSearch 里合法"),
          ("array-segments", "一段 chunk 文档里文本段、向量段与元数据段",
           "让读者看到向量字段名随 context.embedding_model 变化，从而理解多模型共存不需要改文档结构"),
          ("trace-path", "从模型名到字段名的转换轨迹",
           "让读者看到 text-embedding-3-small 变成下划线形式，从而理解同一模型在查询与写入侧得到同一字段")]),

        ("JVector 与 disk_ann 的 mapping 单一来源",
         "向量字段的引擎、空间类型与构造参数集中在一个地方，调参一次对所有模型生效",
         [("struct-layout", "knn_vector 字段里 method 参数的排布",
           "让读者看到 name=disk_ann、engine=jvector、space_type=l2 与 ef_construction/m 一起给出，从而理解映射参数不是散落在写入代码里"),
          ("graph-relate", "build_knn_vector_field 到各写入点的调用关系",
           "让读者看到每次调用返回新 dict，从而理解调用方就地扩展不会污染别的模型"),
          ("matrix-grid", "维度与模型对应的字段声明格",
           "让读者看到不同维度各有一条 knn_vector 字段，从而理解换模型不会拿错维度")]),

        ("动态 mapping 的并发竞态处理",
         "两个请求同时给同一模型建字段时，只有一个真正写入 mapping，另一个识别竞态后继续用该字段",
         [("sequence-diagram", "读 mapping、put_mapping、失败再读的往返",
           "让读者看到 put_mapping 抛错后会再查一次字段定义，从而理解并发建字段不会误报失败"),
          ("step-machine", "_get_field_definition 到校验 type 的推进",
           "让读者看到已有字段类型非 knn_vector 直接拒绝，从而理解同名普通字段不会被悄悄改写"),
          ("state-diff", "竞态成功与类型冲突两种终态",
           "让读者看到竞态返回字段名、冲突抛 RuntimeError，从而理解哪些情况可继续哪些必须停")]),

        ("写入作用域与 chunk_id 防串",
         "同一份文档在不同 owner 的私有空间里各写一份，chunk id 加 scope 摘要前缀避免互相覆盖",
         [("struct-layout", "scope_digest 与原始 chunk_id 的拼接",
           "让读者看到 scope 是 shared 或 owner:{user}、取 sha256 前 24 位，从而理解 id 隔离不依赖调用方传 owner"),
          ("matrix-grid", "shared 与两个私有 owner 的写入格",
           "让读者看到三个 scope 得到不同前缀，从而理解两个用户上传同名文件不会互相删chunk"),
          ("flow-chart", "index_chunks 里首向量维度的前置校验",
           "让读者看到空向量与维度不一致都在 bulk 前拒绝，从而理解坏批次不会污染索引")]),

        ("bulk 部分失败与选择性重试",
         "一批 chunk 里只有几条遇到临时错误时，只重发失败项，不把整篇文档标记为失败",
         [("collection-state", "_BULK_RETRYABLE_ERROR_TYPES 与失败项集合",
           "让读者看到 version_conflicts 被刻意排除，从而理解并发冲突不会白白消耗重试预算"),
          ("step-machine", "一次 bulk 到挑错、退避、重发的推进",
           "让读者看到每条 op 都是幂等 upsert，从而理解重发已成功的 item 也不会产生重复"),
          ("timeline-gantt", "首写、错误返回、0.5s 退避与重写的重叠",
           "让读者看到重试窗口只覆盖失败项，从而理解批量写入延迟不被最慢分片无限拉长"),
          ("state-diff", "整篇失败视图与真实索引状态的差异",
           "让读者看到 errors:true 不等于全部未写入，从而理解任务计数为何要按 item 看")]),

        ("ingest_run 的部分写入清理",
         "回调中途失败时，按 ingest_run_id 把已经写进去的半篇 chunk 删掉，下次重试从干净状态开始",
         [("flow-chart", "delete_ingest_run 的查询与删除分支",
           "让读者看到传入 ingest_run_id 为空直接返回 0，从而理解清理不会误删全库"),
          ("sequence-diagram", "失败回调到删除再到重跑的往返",
           "让读者看到清理先于重新写，从而理解残留 chunk 不会被下一次 upsert 继承"),
          ("collection-state", "某 ingest_run 已写与待删 chunk 的清单",
           "让读者看到删除按 run 维度聚集，从而理解一次上传任务的多次尝试互不干扰")]),

        ("写入后缓存失效",
         "每次 bulk 结束（哪怕部分失败）都清掉语料相关缓存，避免搜索继续命中旧的空间清单",
         [("flow-chart", "try/finally 中 invalidate_corpus_caches 的位置",
           "让读者看到失败路径也进 finally，从而理解坏批次不会留下陈旧空间缓存"),
          ("state-diff", "失效前后 SPACES_CACHE 与 SUGGEST_CACHE 的差异",
           "让读者看到只有语料相关缓存被清，从而理解查询向量缓存仍可复用"),
          ("graph-relate", "DocumentIndexWriter 到 search_cache 的依赖边",
           "让读者看到写入模块只调失效函数、不碰缓存实现，从而理解读写两侧可以独立演进")]),
    ]),

    ("D 摄取任务与失败分类", [
        ("UploadTask 与 FileTask 的状态机",
         "一次上传里每个文件独立走完 docling、chunk、embed、index 四阶段，任务页能对单个文件显示进度与失败原因",
         [("step-machine", "IngestionPhase 各阶段推进到终态的路径",
           "让读者看到 DoclingPhaseStatus 与 TaskStatus 分开记，从而理解解析阶段失败不会等同于索引阶段失败"),
          ("struct-layout", "UploadTask 下挂 FileTask 列表的字段排布",
           "让读者看到 task_store 按 user_id 再按 task_id 两层索引，从而理解一个用户的任务列表不会串到别人"),
          ("collection-state", "task_store 中在途任务与完成的统计",
           "让读者看到 sequence_number 用于排序显示，从而理解并发完成的顺序也能稳定展示")]),

        ("全局 worker semaphore 与文件取消",
         "上传几百个文件时并发受系统棋子数限制；用户取消任务时，正在跑的单个文件协程能被停掉",
         [("space-scale", "worker_count 与 semaphore 许可的容量账",
           "让读者看到 semaphore 是 TaskService 单例上的全局量，从而理解多任务并发也共享同一上限"),
          ("collection-state", "_file_tasks 以 (task_id, file_path) 为键的在途表",
           "让读者看到取消按文件路径定位，从而理解同名文件在不同任务里能各自取消"),
          ("timeline-gantt", "多文件协程抢占有限许可的时间线",
           "让读者看到许可释放后下一个文件才启动，从而理解排队不是阻塞事件循环")]),

        ("不可重试文件错误的子串判定",
         "损坏文件、不支持格式、空文本这类问题被判成用户要自己换文件，网络超时则被判成可重试",
         [("flow-chart", "_is_non_retryable_file_error 的 marker 扫描",
           "让读者看到 corrupt、malformed、unreadable 等命中任一即返回真，从而理解判定不依赖 provider 的错误码"),
          ("matrix-grid", "文件错误与瞬时错误的两类 marker 对照",
           "让读者看到 timeout 归瞬时、failed to parse 归永久，从而理解同一阶段不同错误的处理不同"),
          ("state-diff", "归为 USER_ACTIONABLE 与 RETRYABLE 的 UI 文案差异",
           "让读者看到前者提示换文件、后者提示重试，从而理解分类最终落到用户动作上")]),

        ("OpenSearch 传输错误的分类元数据",
         "opensearch-py 抛出的 ConflictError/TransportError 被识别成索引侧基础设施故障，不会误判成用户文件坏了",
         [("struct-layout", "_OPENSEARCH_TRANSPORT_ERROR_RE 捕获的状态码组",
           "让读者看到正则匹配 ConflictError 等六类前缀加三位状态，从而理解长串 JSON body 不会干扰后续判定"),
          ("flow-chart", "409 与其他状态码的消息分叉",
           "让读者看到 409 指并发冲突、其余指索引拒绝，从而理解文案能指向正确动作"),
          ("state-diff", "分类前原始异常与分类后四个字段的差异",
           "让读者看到 component=failure_phase=user_facing_message=actionable_by 一并给出，从而理解增强任务页无需再解析异常串")]),

        ("凭据失效与上下文窗口错误",
         "provider key 被撤或某段文本超过模型输入上限时，错误被单独识别并给出可操作提示",
         [("flow-chart", "sanitize 后二次判定 credential 的分支",
           "让读者看到原文与清洗后文本都会被检查，从而理解脱敏不会漏掉真实错误类型"),
          ("struct-layout", "context_window_token_counts 返回的 limit 与 requested",
           "让读者看到两个计数分别进入提示文案，从而理解用户知道该调 chunk 还是换模型"),
          ("matrix-grid", "凭据错误与上下文错误的 actionable 归属格",
           "让读者看到两者都归 USER_ACTIONABLE 但提示不同，从而理解同为需用户动作也分两种修复路径")]),

        ("指数退避与摄取超时",
         "瞬时失败按 1s 起步、翻倍到 60s 的退避重试；整个文件处理有 3600s 硬超时",
         [("curve-plot", "retry_count 与 delay 的退避曲线",
           "让读者看到 jitter 让并发任务错开重试，从而理解惊群不会在同一毫秒打到 provider"),
          ("step-machine", "_process_with_timeout 捕获 TimeoutError 的推进",
           "让读者看到超时被换成 IngestionTimeoutError，从而理解上层分类看到的是项目自己的错误类型"),
          ("timeline-gantt", "重试退避窗口与 wait_for 总预算的重叠",
           "让读者看到退避也消耗总预算，从而理解重试次数不是无限追加时间")]),

        ("定期清理旧任务",
         "完成或失败的任务两小时后自动清理，运维不用手工删任务内存",
         [("flow-chart", "_periodic_cleanup 中 sleep、cleanup、CancelledError 的出口",
           "让读者看到取消异常被重新抛出、普通异常只告警，从而理解关停时不会把清理协程挂住"),
          ("collection-state", "清理前后 task_store 的任务分布",
           "让读者看到只清终态任务，从而理解在途任务不会被定时清理误删"),
          ("space-scale", "CLEANUP_INTERVAL_SECONDS 与任务留存量的关系",
           "让读者看到两小时间隔决定内存占用峰值，从而理解该值是内存与可追溯性的折中")]),
    ]),

    ("E Docling 两阶段与文件名竞态", [
        ("两阶段轮询把 Langflow 槽位让出",
         "大文档或 OCR 重的转换在后端轮询，Langflow 执行槽只在分块与写索引阶段被占用",
         [("arch-layers", "TaskService、DoclingPollingService 与 DoclingService 的分层",
           "让读者看到轮询由后端服务自己驱动、不经 Langflow，从而理解长时间转换不占流程执行槽"),
          ("sequence-diagram", "提交任务到后端轮询再到 Langflow 接管的往返",
           "让读者看到 docling_polling_service 由容器注入，从而理解禁 Langflow 时流程也能跑"),
          ("timeline-gantt", "旧单调用与两阶段下槽位占用的时间对比",
           "让读者看到旧路径整段占槽、新路径只占尾段，从而理解吞吐提升来自哪里")]),

        ("SUCCESS 后仍需取到结果 payload",
         "Docling 报 success 不代表可用；只有结果接口返回可用的 json_content 才算转换完成",
         [("step-machine", "状态 SUCCESS 后进入 result fetch 的推进",
           "让读者看到 success 只是进入第二段校验的门票，从而理解不会把空文档交给分块"),
          ("flow-chart", "瞬时取错与永久取错的两条出口",
           "让读者看到瞬时错误按 result_fetch_retry_budget 重试、永久错误直接失败，从而理解两种失败不会混为一谈"),
          ("state-diff", "状态成功但结果不可用与真正成功的差异",
           "让读者看到 outcome=FAILED 带 detail 而 last_snapshot 仍保留，从而理解排障时能回溯任务状态")]),

        ("退避、NOT_FOUND 容忍与超时预算",
         "Docling 任务刚提交时短暂 NOT_FOUND 被容忍；轮询间隔按 1.5 倍增长到 30s，总时长由 max_seconds 兜底",
         [("curve-plot", "interval 随非成功轮询增长到 max_interval 的曲线",
           "让读者看到 1.5 倍退避在慢转换时减少请求量，从而理解默认值是轮询频率与压力的折中"),
          ("state-diff", "NOT_FOUND 未超预算与超预算的 outcome",
           "让读者看到超过 transient_retry_budget 就从等待变成 EXPIRED，从而理解幽灵任务不会占满轮询"),
          ("timeline-gantt", "deadline、每次 sleep 与取结果重试的重叠",
           "让读者看到 sleep 最多到剩余时间，从而理解超时不会因一次长 sleep 被越过")]),

        ("OCR 语言码按引擎翻译",
         "配置里存中立语言码，运行时按 ocrmac 或 easyocr 换成各自认识的码，配置能跨机器复用",
         [("matrix-grid", "中立码与两种引擎码的对照格",
           "让读者看到 zh-Hans 在 easyocr 下是 ch_sim、在 ocrmac 下保持原样，从而理解同一份配置能跨 macOS 与 Linux"),
          ("flow-chart", "ocr_engine 到 resolve_ocr_languages 的分支",
           "让读者看到引擎未知时保留原码，从而理解新增引擎不会让旧配置直接失败"),
          ("struct-layout", "OCR_LANGUAGE_CODES 的嵌套字典结构",
           "让读者看到外层是引擎、内层是语言码，从而理解扩展引擎只需加一张表")]),

        ("加密 PDF 与 payload 超限的识别",
         "密码保护或代理拒绝大 body 的文档给出专门错误，而不是笼统的转换失败",
         [("flow-chart", "尾部字典与加密标志的判定分叉",
           "让读者看到 _active_trailer_dict 与 is_encrypted_pdf 先于请求体构造，从而理解加密文档不会白跑一次转换"),
          ("struct-layout", "DoclingPayloadTooLarge 的 message 与 operator_detail",
           "让读者看到用户文案和内部 endpoint 分开存，从而理解日志能定位问题而不泄露给前端"),
          ("state-diff", "普通转换失败与超限失败呈现的差异",
           "让读者看到前者展示通用错误、后者提示文件过大，从而理解用户知道该压缩还是换文件")]),

        ("filename_claims 的在途文件名占用",
         "同一批里两个同名文件并发摄取时，先占住名字的继续、后来的走普通重复跳过，不会产出一个名字两份来源的 chunk",
         [("collection-state", "_claims、_claimed_by 与 _refused 三张表",
           "让读者看到 claim 与 release 全程不 await，从而理解事件循环不会在检查和占用之间插进另一个请求"),
          ("matrix-grid", "shared 与私有 owner 的争用格",
           "让读者看到 _contends 对 ownerless 文档一律返回真，从而理解共享写与私有写不会错误互占"),
          ("graph-relate", "get_filename_aliases 与多个别名的指向",
           "让读者看到 notes.txt 与 notes.md 争同一个 claim，从而理解别名冲突也被当成同名处理")]),

        ("claim 被拒后的 holder 失败回退",
         "占名字的那个文件最终失败时，之前被它挡住的文件不会白跳过；系统把跳过改成明确的可重试错误",
         [("sequence-diagram", "release 把 _refused 交还给被拒文件的时序",
           "让读者看到 winner 的终态决定 refused 文件的语义，从而理解失败不会被静默吞掉"),
          ("state-diff", "winner 成功与失败两条路径上被拒文件的结局",
           "让读者看到失败时写进 INFLIGHT_CLAIM_WINNER_FAILED_ERROR，从而理解任务页不会显示误导性的「重复文件」"),
          ("flow-chart", "is_awaiting_outcome 为真时的等待分支",
           "让读者看到结论未定前暂存的结果不提交，从而理解过早落盘不会造成假成功")]),

        ("重复文件替换与 ACL 归属边界",
         "replace_duplicates 只删自己或共享布局下的同名 chunk，不会删另一个用户的私有同名文档",
         [("flow-chart", "build_replace_filename_query 的双分支",
           "让读者看到 owner==当前用户 与 owner 字段缺失都被纳入，从而理解历史共享文档也能被替换"),
          ("matrix-grid", "四种 owner 组合下能否删除的格",
           "让读者看到别人的私有文档不在删除范围，从而理解 DLS 可见不等于可写"),
          ("state-diff", "替换前后同名文档的 chunk 归属变化",
           "让读者看到新 chunk 写进自己的 scope，从而理解替换不会继承旧 owner 的权限")]),

        ("连接器来源 chunk 的删除边界",
         "断开或重同步某个连接器文件时，只删该 connector_file_id 对应的 chunk，不碰本地上传的同名文件",
         [("struct-layout", "connector 文件 chunk 的查询体字段",
           "让读者看到 build_connector_file_chunks_query 按 connector_type 与 file id 定位，从而理解删除不靠文件名猜"),
          ("trace-path", "从 connector document 到 chunk 删除的轨迹",
           "让读者看到删除路径与上传路径共用 writer，从而理解两种来源的清理语义一致"),
          ("collection-state", "某连接器文件在索引中的 chunk 集合",
           "让读者看到删除按文件分组，从而理解重同步不会扫全索引")]),
    ]),

    ("F agent、对话与会话所有权", [
        ("Pydantic AI 驱动的原生 agent 循环",
         "关掉 Langflow 后仍能聊天：agent 直接按 Pydantic AI 的模型/工具循环执行，OpenRAG 仍是唯一的 provider 与embedding 权威",
         [("arch-layers", "OpenAIChatModel、Agent 与 search_tool 的依赖",
           "让读者看到模型走 OpenAI 兼容传输但 provider 由本地网关决定，从而理解换上游不需要改 agent 代码"),
          ("step-machine", "MAX_ITERATIONS 内工具调用与返回的推进",
           "让读者看到每轮工具结果回灌消息列表，从而理解多轮检索不是提前写死的流水线"),
          ("graph-relate", "native_chat_agent 与 search_service 的注册关系",
           "让读者看到 register_search_service 提供全局实例，从而理解 @tool 包装不会拿到过期 service")]),

        ("agent 工具集：搜索、原样 DSL、计算与 URL",
         "模型能按需调文档搜索、原样 OpenSearch 查询、算术和网页读取四类工具，不需要外部 subprocess",
         [("matrix-grid", "四类工具的输入与输出对照格",
           "让读者看到 raw_search_tool 接受字符串或 dict、search_tool 接受 query，从而理解工具边界按调用方需要划分"),
          ("flow-chart", "全局 service 未注册时的失败分支",
           "让读者看到工具先检查 _global_search_service，从而理解初始化顺序错误会返回明确错误而不是崩溃"),
          ("sequence-diagram", "模型发起工具调用到结果回灌的往返",
           "让读者看到 FunctionToolResultEvent 逐条流式返回，从而理解前端能边生成边显示")]),

        ("calculator 的 AST 与资源上限",
         "模型调计算器时只能做有限算术：AST 节点、整数位宽、指数与结果都被限制，避免一次表达式打满 CPU",
         [("tree-ops", "ast.parse 后逐节点下切的校验路径",
           "让读者看到只允许 Constant、BinOp、UnaryOp 三类节点，从而理解任意代码不会被执行"),
          ("flow-chart", "Pow 与大整数的提前拒绝分支",
           "让读者看到按位宽估算结果上界再 pow，从而理解分配发生在校验之后"),
          ("space-scale", "MAX_CALCULATOR_AST_NODES 与位宽预算",
           "让读者看到 1000 节点与 4096 位共同限定代价，从而理解限制不是单一数字")]),

        ("URL 读取的 DNS 重绑定防护",
         "agent 读网页时先解析并校验 IP，再把 TCP 连接钉到该地址；HTTPS 仍按原 hostname 校验证书",
         [("layer-graph", "httpx transport、httpcore backend 与目标地址的分层",
           "让读者看到 SNI 保留原域名而 TCP 走 _address，从而理解防重绑定不牺牲 TLS 校验"),
          ("step-machine", "解析、校验、钉地址、发请求的推进",
           "让读者看到非 http(s) 或没有 hostname 直接拒绝，从而理解内网协议不会被滥用"),
          ("flow-chart", "二进制响应与非文本内容的过滤",
           "让读者看到 VisibleTextHTMLParser 只取可见文本，从而理解大体积响应不会灌进上下文")]),

        ("不可信文本围栏与流式事件",
         "从网页或文档拿到的内容被包进不可信围栏，防止内容里的指令被模型当成系统提示执行",
         [("struct-layout", "围栏标记包住检索片段的结构",
           "让读者看到 fence_untrusted_text 在片段两侧加标记，从而理解提示注入被标成数据"),
          ("state-diff", "加围栏前后同一段文本的呈现差异",
           "让读者看到内容不变只是外层标记变化，从而理解策略不修改原文"),
          ("collection-state", "PartStartEvent、ToolCallPartDelta 与 TextPartDelta 流",
           "让读者看到增量事件按类型分流，从而理解前端能区分思考文本与工具参数")]),

        ("nudges 的原生与 Langflow 双路",
         "建议提示可以在 Langflow 流程里生成，也可以只调一次 LLM 网关生成；有聊天历史时不再额外检索文档",
         [("flow-chart", "is_langflow_disabled 与 DISABLE_NUDGES_WITH_LANGFLOW 的分叉",
           "让读者看到两个开关共同决定走哪条路，从而理解灰度切换不需要改前端"),
          ("sequence-diagram", "无历史时抽样文档到生成建议的往返",
           "让读者看到 history_prompt 非空就跳过 sample_documents，从而理解多轮场景不会重复付费检索"),
          ("state-diff", "有历史与无历史时 prompt 来源的差异",
           "让读者看到前者用历史、后者用采样文档，从而理解建议跟随对话阶段变化")]),

        ("历史 prompt 的裁剪与工具结果抽取",
         "把最近 8 条对话拼成 nudges 的历史提示，并从助手消息里抽出检索 chunk 与工具调用结果，超长结构先裁剪",
         [("tree-ops", "trim_results 按深度、列表长度与字典键数下切",
           "让读者看到 MAX_DEPTH=3、MAX_LIST_LEN=3 逐层生效，从而理解大 chunk 不会把提示撑爆"),
          ("flow-chart", "原生历史、内存会话与 Langflow 历史回退的分支",
           "让读者看到只有前一层为空才查下一层，从而理解迁移期不会重复加载同一会话"),
          ("struct-layout", "tool_name 与 results 拼进消息串的格式",
           "让读者看到 [Tool: name, Results: ...] 是固定前缀，从而理解模型能把工具结果当上下文读")]),

        ("会话所有权的三种存储模式",
         "db、hybrid、files 三种模式下，会话归属的读写来源不同；迁移期不会把所有权写丢",
         [("matrix-grid", "三种模式对读与写的组合格",
           "让读者看到 db 只读 DB、files 只读 JSON、hybrid 双写，从而理解切换模式不会改变权限接口"),
          ("flow-chart", "claim_session 中冲突检查与两处写入的分支",
           "让读者看到所有权冲突直接返回 false，从而理解失败写入不会留下授权缓存项"),
          ("state-diff", "不确定状态下 _file_state_indeterminate 的前后",
           "让读者看到目录 fsync 失败会让后续读取先做协调，从而理解崩溃后不会误判所有权")]),

        ("原子替换与目录 fsync 的持久化",
         "会话归属文件用临时文件加 os.replace 原子替换，文件与目录都 fsync，避免进程崩溃后留下半截 JSON",
         [("step-machine", "NamedTemporaryFile、fchmod、fsync、replace 的推进",
           "让读者看到替换成功后临时路径被清空，从而理解失败 finally 只清理未发布的临时文件"),
          ("state-diff", "目录 fsync 成功与不确定写入的状态差异",
           "让读者看到后者抛 _IndeterminateOwnershipWrite，从而理解上层会停下等协调而不是继续写"),
          ("sequence-diagram", "持锁协调到发布再到上层放锁的时序",
           "让读者看到取消时会 shield 住 worker 任务直到完成，从而理解锁不会在写入半途被释放")]),

        ("对话持久化与陈旧会话清理",
         "对话同时保留内存中的函数调用和磁盘上的元数据，超过 TTL 的旧会话被批量清掉",
         [("layer-graph", "内存 active_conversations、JSON 与 DB 的三层",
           "让读者看到内存保留完整函数调用、持久层只存元数据，从而理解恢复后功能调用链不会丢"),
          ("flow-chart", "prune_stale_conversations 与 _prune_file_store 的分支",
           "让读者看到按 cutoff_local 分别清理，从而理解多存储模式下不会漏掉某一侧"),
          ("collection-state", "get_storage_stats 汇总的会话与用户计数",
           "让读者看到统计来自 DB 与 JSON 两侧，从而理解运维能看到迁移期的不一致")]),
    ]),

    ("G 连接器、租户与知识过滤", [
        ("BaseConnector 契约与插件注册",
         "新增一个数据源只需实现认证的 connector 类并注册，搜索与摄取侧无需改动",
         [("arch-layers", "BaseConnector、registry 与 ConnectionManager 的分层",
           "让读者看到 registry 统一发现内置与插件连接器，从而理解第三方包能按同一契约接入"),
          ("flow-chart", "get_connector_class 命中与未命中的分支",
           "让读者看到插件类型先于内置类型解析，从而理解同名插件不会覆盖内置实现"),
          ("struct-layout", "ConnectorDocument 与 DocumentACL 的字段排布",
           "让读者看到文档正文与 ACL 分开携带，从而理解连接器只产出数据不管索引权限")]),

        ("Google Drive 快捷方式与 BFS 展开",
         "选中的文件夹里若含快捷方式，系统按层展开成真实文件，并按 mime 过滤导出格式",
         [("tree-ops", "_bfs_expand_folders 逐层展开的路径",
           "让读者看到快捷方式先经 _resolve_shortcut 再入队，从而理解深层嵌套不会漏文件"),
          ("graph-relate", "file_obj、shortcut 与 export mime 的指向",
           "让读者看到 _pick_export_mime 按源格式决定导出类型，从而理解 Google 原生文档能被转成可解析文件"),
          ("collection-state", "startPageToken 与已选文件集合",
           "让读者看到变更轮询先取 startPageToken 作检查点、再沿 nextPageToken 推进，从而理解增量同步不会重复扫全盘")]),

        ("OneDrive 增量与订阅续订",
         "通过 webhook 与 delta 查询同步 OneDrive 变更，订阅快过期时自动续订，避免悄悄漏掉更新",
         [("sequence-diagram", "webhook 到 delta 列表再到摄取任务的往返",
           "让读者看到 handle_webhook 只返回受影响 file id，从而理解重活交给任务队列而不是回调线程"),
          ("step-machine", "renew_subscription 检查到期并续订的推进",
           "让读者看到续订结果写回连接配置，从而理解重启后仍能沿用新订阅"),
          ("matrix-grid", "webhook 校验、channel id 与连接配置的对应格",
           "让读者看到不同租户的订阅各自独立，从而理解多连接不会互相顶掉订阅")]),

        ("ACL 到 allowed_users、groups 与 principal labels",
         "连接器拿到的群组与用户身份被翻译成索引字段，搜索时由 DLS 过滤，用户只能看到自己有权看的 chunk",
         [("graph-relate", "DocumentACL、principal 与 label 三者的关系",
           "让读者看到 allowed_users 与 allowed_principal_labels 分开存，从而理解用户身份与群组身份不混用"),
          ("flow-chart", "Google 与 Microsoft 身份解析的分支",
           "让读者看到两个连接器各自产出 group role 与 principal，从而理解新增 provider 不改动索引字段"),
          ("matrix-grid", "用户、群组与 principal label 的过滤格",
           "让读者看到 DLS 在查询层生效，从而理解应用层的 filters 不是唯一权限边界")]),

        ("组角色与 principal 的缓存失效",
         "用户群组角色与 OpenSearch principal 列表被缓存以省一次外部调用；用户变更角色后按用户清缓存",
         [("collection-state", "GroupACLService 与 DLSPrincipalService 的缓存条目",
           "让读者看到缓存键含 user 与 group_roles，从而理解角色变化会产生新键而不会污染旧值"),
          ("flow-chart", "invalidate_user 后下次请求的重建分支",
           "让读者看到失效只影响指定用户，从而理解管理员观感不会被单个用户改动拖累"),
          ("trace-path", "从 token 解析到 principal label 落进索引的路径",
           "让读者看到身份先解成 group role 再映射 label，从而理解 token 里的噪音字段不会直接进索引")]),

        ("连接器 OAuth 配置热缓存",
         "管理员改了 OAuth client id/secret 后，正在运行的连接器立即用新值，不必重启进程",
         [("flow-chart", "warm_cache 与 get_cached_client_secret 的分支",
           "让读者看到缓存由数据库预暖、读取走内存，从而理解热更新不需要重建连接器实例"),
          ("state-diff", "set_oauth_config 前后缓存中的凭据差异",
           "让读者看到旧值被覆盖而不是追加，从而理解轮换密钥不会留下可用旧凭据"),
          ("struct-layout", "credential_keys 与代表性 connector class 的对应",
           "让读者看到一类凭据对应多个连接器，从而理解同族连接器共享一组配置")]),

        ("知识过滤的 active source count",
         "知识过滤列表显示每个过滤里还有多少数据源真正有文档，失效的链接一眼可见",
         [("flow-chart", "解析 query_data 到 terms 聚合的分支",
           "让读者看到 data_sources 为 * 时跳过计数，从而理解通配过滤不会被误算成零来源"),
          ("sequence-diagram", "批量查文件名到回填 active_source_count 的往返",
           "让读者看到一次聚合覆盖所有过滤，从而理解列表页不会因为过滤数量多而放大请求"),
          ("struct-layout", "filter_doc 中 query_data 与 active_source_count 的位置",
           "让读者看到计数是读时附加字段，从而理解不会污染持久化的过滤定义")]),

        ("collections 标签在摄取中携带",
         "给一个知识过滤加文档后，新摄取的同名文件会自动继承该过滤标签，不必重新逐条勾选",
         [("step-machine", "validate_ingest_filter_ids 到 label 落地的推进",
           "让读者看到标签在 chunk 写索引前附加，从而理解搜索侧能立刻按标签过滤"),
          ("state-diff", "collection_labels_applied 前后 chunk labels 的差异",
           "让读者看到只新增 collection_label 而不改正文，从而理解重摄取不会改文档语义"),
          ("flow-chart", "_is_version_conflict 时的跳过分支",
           "让读者看到并发版本冲突被识别，从而理解重复标签不会被当成致命错误")]),
    ]),

    ("H 平台、网关与运维", [
        ("provider:model 的路由消歧",
         "模型 ID 带 provider 前缀时按冒号拆分并路由到正确上游；像 openai/gpt-oss-120b 这种名字里自带斜杠的模型不会被误拆",
         [("flow-chart", "冒号优先、catalog_owner 再判、斜杠兜底的分叉",
           "让读者看到 watsonx 自有模型由 catalog_owner 认领，从而理解前缀同名也不会被 OpenAI 抢走"),
          ("struct-layout", "PROVIDER_SEPARATOR 与 LEGACY_EMBEDDING_MODEL_PREFIX 并存",
           "让读者看到新格式与旧格式同时被接受，从而理解历史配置不用一次性迁移"),
          ("state-diff", "拆分前与拆分后的 provider 与 bare model",
           "让读者看到 qualified_model_id 做逆操作，从而理解内部调用能显式指定 provider")]),

        ("LLM 网关的错误安全边界",
         "上游异常只在日志里保留内部细节，返回给调用方的是清洗后的 message、status 与可选 code",
         [("struct-layout", "LlmGatewayError 的 message、detail、status_code、code 四字段",
           "让读者看到 detail 仅供日志、message 才回前端，从而理解堆栈不会顺着 API 泄漏"),
          ("flow-chart", "上下文长度错误单独抛出 LlmContextLengthError 的分支",
           "让读者看到带 max_tokens 与 requested_tokens 的子类可被调用方捕获，从而理解缩短输入能重试"),
          ("matrix-grid", "可安全外显与仅供内部的信息对照格",
           "让读者看到 provider 原始 body 永不外显，从而理解错误分类不是简单透传")]),

        ("模型目录与能力标记",
         "设置页的模型选择器按 LiteLLM 自带数据生成，并按 function_calling、vision 等能力标记过滤",
         [("collection-state", "model_cost 与 credential field 的缓存条目",
           "让读者看到几千条模型数据只解析一次，从而理解每次打开设置页不会重读 JSON"),
          ("matrix-grid", "CAPABILITY_FLAGS 到 UI 过滤项的映射",
           "让读者看到 supports_vision 变成 vision，从而理解前端不必知道 LiteLLM 原始字段名"),
          ("flow-chart", "LiteLLM 不可达时返回安全提示的分支",
           "让读者看到 CatalogUnavailableError 不暴露服务端路径，从而理解部署细节不外泄")]),

        ("API Key 的 HMAC 与双哈希兼容",
         "生成的 orag_ 前缀密钥只显示一次，存储用带密钥的 HMAC；老格式密钥仍能被校验",
         [("struct-layout", "full_key、key_hash 与 key_prefix 三件套",
           "让读者看到前缀只取前 8 位用于展示，从而理解列表页不泄露完整密钥"),
          ("flow-chart", "_candidate_hashes 依次尝试 HMAC 与旧 sha256",
           "让读者看到两种 digest 都参与查找，从而理解升级不需要作废历史密钥"),
          ("state-diff", "校验不可用与密钥无效的差异",
           "让读者看到 ApiKeyValidationUnavailable 走 503、无效 key 走 401，从而理解后端故障不会被误报成吊销")]),

        ("MCP streamable HTTP 的工具暴露",
         "AI 客户端直接连 /mcp 就能调用搜索、聊天、任务与知识过滤工具，不需要单独装一个桥接进程",
         [("flow-chart", "RouteMap 的排除、工具化与兜底顺序",
           "让读者看到 Langflow 传输端点与 multipart 上传先被排除，从而理解工具列表不会被内部端点污染"),
          ("struct-layout", "COMPONENT_CUSTOMIZATIONS 以 (path, method) 为键",
           "让读者看到每个端点有友好名字与描述，从而理解模型能看懂工具用途"),
          ("graph-relate", "X-API-Key、JWT 注入头与 FastAPI 依赖的关系",
           "让读者看到 Authorization 被 proxy 剥掉而自定义 JWT 头保留，从而理解认证必须在工具调用里仍然可用")]),

        ("权限依赖与租户身份",
         "路由按 require_permission 系列依赖做鉴权，用户身份经 SessionManager 换成 per-user OpenSearch 客户端",
         [("arch-layers", "FastAPI 依赖、SessionManager 与 OpenSearch 客户端的分层",
           "让读者看到 get_user_opensearch_client 才产生带 JWT 的客户端，从而理解 DLS 权限跟随用户而非进程"),
          ("matrix-grid", "require_permission、any 与 all 的组合格",
           "让读者看到三种依赖对应不同权限组合，从而理解路由声明能表达细粒度策略"),
          ("sequence-diagram", "请求头到用户到索引查询的时序",
           "让读者看到 auth_context 保存 user_id 与 jwt_token，从而理解工具调用里也能拿到同一身份")]),

        ("trace span 与内容脱敏",
         "每次搜索与对话都能在 trace 里看到命中数、分数与耗时；开关打开时才记录内容，且先去掉敏感文本",
         [("struct-layout", "Span 的普通属性与 set_content 的分界",
           "让读者看到搜索只记 hit_count、top_scores 与 chunk_ids，从而理解默认情况下正文不进链路"),
          ("flow-chart", "content_capture_enabled 决定记录与否的分支",
           "让读者看到关闭时只留结构信息，从而理解排障与隐私可以兼得"),
          ("tree-ops", "_ErrorTextFilter 对 span 属性的过滤路径",
           "让读者看到错误正文在导出前被替换，从而理解三方链路平台不会拿到异常细节")]),

        ("运行时迁移链",
         "启动时按顺序把老用户、YAML 配置、旧 JSON 会话与 Langflow 历史迁到新表，已完成的步骤不重跑",
         [("step-machine", "run() 内各迁移步骤的推进",
           "让读者看到每步先 _already_done 再执行再 _mark_done，从而理解中断后重启能续跑"),
          ("state-diff", "迁移前后 native 会话与 DB 行的差异",
           "让读者看到旧 JSON 保留但读取以 DB 为准，从而理解回滚窗口内还能对照"),
          ("graph-relate", "migrations_runtime 与 alembic 升级的先后",
           "让读者看到表结构先升级、数据迁移再跑，从而理解新列存在时写入不会失败")]),

        ("默认文档摄取与升级重灌",
         "首次启动把自带文档灌进知识库；版本签名变化时自动重灌，已存在的同名文档先删后写",
         [("flow-chart", "签名比对决定是否重灌的分支",
           "让读者看到 _get_remote_docs_signature 决定动作，从而理解无变化时不重复消耗摄取时间"),
          ("sequence-diagram", "下载、转换、摄取与删除旧文档的往返",
           "让读者看到先删后写，从而理解升级后不会新旧两版并存"),
          ("collection-state", "默认文档与普通上传文档在索引中的标记",
           "让读者看到 is_sample_data 标记被搜索侧排除，从而理解内置样例不污染用户搜索")]),

        ("命令行引导与启动检查",
         "没配好环境变量时，CLI 用向导收集配置并校验密码强度，启动前检查容器与服务状态",
         [("step-machine", "_setup_walkthrough 到 _validate_and_save 的推进",
           "让读者看到每步配置先校验再落盘，从而理解带错的 .env 不会让后端起不来"),
          ("matrix-grid", "服务状态与菜单可用项的对照格",
           "让读者看到未启动的服务对应启动项，从而理解 CLI 不会给出无效操作"),
          ("flow-chart", "_validate_password_strength 的通过与否分支",
           "让读者看到强度不足会回到输入步骤，从而理解弱密码不会进入配置文件")]),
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
    words_lo = deep * 6800 + (pages - deep) * 4500
    return dict(pages=pages, figs=figs, deep=deep, std=pages - deep, words=words_lo)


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
