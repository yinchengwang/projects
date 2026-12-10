# -*- coding: utf-8 -*-
"""HippoRAG-main 的特性清单与图规划（wiki v2，阶段 A）。

**定位与裁决**：Task 1 判定 HippoRAG-main 为 canonical（OSU-NLP-Group/HippoRAG），
本清单用 slug `hipporag_main`。实测档位来自 `repo_scale.py --show HippoRAG-main`：
9,648 行 / 62 个源码文件 → T0-微，目标 20–30 页；本清单 29 条。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\HippoRAG-main，均为逐文件实读）：
  src/hipporag/HippoRAG.py                       2,218 行 —— 索引/删除/检索/PPR/图构建主流程
  src/hipporag/StandardRAG.py                      514 行 —— 无图 DPR 对照基线
  src/hipporag/embedding_store.py                  301 行 —— 三库抽象与 Parquet 后端
  src/hipporag/rerank.py                           126 行 —— DSPyFilter 事实重排
  src/hipporag/utils/config_utils.py               392 行 —— BaseConfig 与启动校验
  src/hipporag/utils/state_utils.py                101 行 —— manifest / provenance 一致性
  src/hipporag/utils/misc_utils.py                 196 行 —— Chunk / QuerySolution / 文本归一
  src/hipporag/utils/llm_utils.py                  397 行 —— JSON 修复、三元组过滤、schema
  src/hipporag/utils/embed_utils.py                 94 行 —— 分块 top-k 同义 KNN
  src/hipporag/information_extraction/openie_openai.py 286 行 —— 在线两阶段抽取
  src/hipporag/information_extraction/openie_vllm_offline.py 101 行 —— 离线批量抽取
  src/hipporag/information_extraction/openie_transformers_offline.py 89 行 —— Transformers 离线
  src/hipporag/llm/openai_gpt.py                   219 行 —— SQLite 响应缓存
  src/hipporag/llm/base.py                         193 行 —— 生成参数归一
  src/hipporag/llm/gateways.py                      68 行 —— 命名网关路由
  src/hipporag/embedding_model/base.py             282 行 —— 指令模式与嵌入缓存
  src/hipporag/prompts/prompt_template_manager.py  201 行 —— 模板动态装载
  src/hipporag/vector_stores/{qdrant,chroma,milvus}_store.py —— 远程/本地后端
  src/hipporag/mcp_server.py                       416 行 —— MCP 工具服务
  src/hipporag/evaluation/{retrieval,qa}_eval.py   178 行 —— Recall@k / EM / F1

**README 与源码的差异（实读核对）**：README 反复强调 HippoRAG 2 是「长期记忆」，
但源码里没有独立 memory 模块——「记忆」落实为 `index_manifest.json` + 图 pickle +
三类 store 的绑定，以及 `save_dir` 下的 OpenIE 状态。配置里还留着
`graph_type` / `skip_graph` / `do_eval_retrieval` 三个字段或文档字符串，
但 `HippoRAG.index()` 与 `retrieve()` 并不读它们（评测由 `gold_docs is not None` 触发），
规划里不为这三个空字段单列特性。

**与同域前序项目的对照（零复用条目）**：
  - 与 rag-anything 不同：那里是文档解析 + 多模态处理器 + 批处理编排；这里核心是
    三元组事实图 + PPR，没有 parser/OS 处理器，也没有 `LightRAG` 依赖层。
  - 与 KAG 不同：那里是 OpenSPG 语义模型、逻辑式规划与 KGWriter；这里是 igraph
    内存图 + MD5 节点 id + 个性化 PageRank，没有 schema 约束与逻辑式执行器。
  - 与 cognita 不同：那里是 Backend/DataIngestionRun/query_controller 的服务编排；
    这里把服务入口收敛到一个 MCPServer，核心算法都在本地 Python 对象里。
  - 与 openrag 不同：那里是 Docling/OpenSearch/LangFlow 组件与连接器；这里只把
    Qdrant/Chroma/Milvus 当作可替换的向量后端，算法不依赖外部检索服务。
  - 与 quivr 不同：那里是部署编排、插件签名和 Weaviate；这里没有插件/部署栈。
  - 与 mem0 不同：mem0 抽「记忆事实」做用户画像；这里抽的是 (主语, 谓语, 宾语)
    三元组，并把它们变成图上带来源计数的边。

**深页判据**：只列真正跨多文件、多次状态跃迁、失败模式多的机制链（13 条），
不看挂几张图。标准页 16 条。

**图规划复核**：所有图卡点均回到上述实读源码逐张核对，详见
`.superpowers/sdd/task-26c-report.md`。
"""
# 深页白名单：跨三四个文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "组件注入与 index_identity 责任绑定",
    "LLM 后端路由与 SQLite 响应缓存",
    "在线 OpenIE 两阶段并发抽取",
    "OpenIE 状态持久化与 producer provenance",
    "事实边：来源计数与有向化",
    "同义边增量 KNN 构建",
    "边元数据合并与重复边清理",
    "index_manifest 配置指纹绑定",
    "delete 的多结构联动清理",
    "prepare_retrieval_objects 对齐校验",
    "双指令查询编码与复用",
    "PPR 图检索与种子加权",
    "IRCoT 迭代检索与分数合并",
}

# (分组, [(特性, 用户能做什么, [(骨架, 图标题, 解决的卡点), ...]), ...])
GROUPS = [

    ("A 配置、装配与组件生命周期", [
        ("BaseConfig 单一配置与启动期校验",
         "开发者只填一个 BaseConfig 就能起步；写错 openie_mode 或把 Azure 部署名填在没有 endpoint 的地方，构造期就报错而不是等到联网才失败",
         [("struct-layout", "BaseConfig 按用途分段的字段排布",
           "让读者看到 llm/embedding/graph/retrieval/QA 五段字段共居一个 dataclass，从而理解为什么一处 validate 能拦住所有下游组件"),
          ("flow-chart", "validate 中互相依赖的参数校验分支",
           "让读者看到 azure_chat_deployment 必须先有 azure_endpoint、damping 必须落在 0 与 1 之间，从而理解错误为什么在构造期而不是推理期暴露"),
          ("curve-plot", "passage_node_weight 与 damping 的检索取舍",
           "让读者看到段落种子权重抬高会更偏向稠密检索、damping 抬高会更依赖图结构，从而理解这两个默认值为何不是越大越好")]),

        ("组件注入与 index_identity 责任绑定",
         "高级用户可以注入自己的嵌入模型、抽取 LLM 和预处理器；系统要求同时给出 index_identity，避免别人复用不兼容的旧索引",
         [("graph-relate", "注入组件、index_identity 与持有标记的指向",
           "让读者看到注入 extraction_llm/qa_llm 时把 _owns_llm_model 置 False、注入 embedding_model 时把 _owns_embedding_model 置 False 且必须显式给 identity，从而理解 close 时为什么不会误关用户对象"),
          ("state-diff", "缺 identity 被拒与带 identity 放行的两种构造",
           "让读者看到 injected_index_producer 为真而 index_identity 为空时直接 ValueError，从而理解责任绑定是硬门禁而不是日志提示"),
          ("sequence-diagram", "__init__ 中模型、图、三库与 manifest 的构造顺序",
           "让读者看到 graph 先于三个 embedding store、manifest 最后校验，从而理解中途失败时 close 能按已有资源逐个释放"),
          ("collection-state", "manifest components 里记录的四类生产者身份",
           "让读者看到 embedding_model / extraction_llm / text_preprocessor / explicit_identity 四项并列，从而理解复用索引时到底在比对什么")]),

        ("LLM 后端路由与 SQLite 响应缓存",
         "同一段 OpenIE prompt 可以打官方 OpenAI、Azure、命名网关或自建兼容端点；相同请求第二次调用直接走本地缓存，不重复计费",
         [("arch-layers", "BaseLLM、CacheOpenAI、gateways 与配置层的依赖",
           "让读者看到 infer 上的装饰器与具体客户端分开，从而理解换后端不需要改 OpenIE 的调用点"),
          ("struct-layout", "cache key_data 里参与哈希的字段",
           "让读者看到 messages、生成参数、_cache_schema、_provider_class 与 endpoint 都进 SHA256，从而理解换个端点不会误命中旧回答"),
          ("flow-chart", "缓存命中、未命中与 store=True 三条出口",
           "让读者看到 store 为真时绕过 SQLite 直接调用，从而理解为何调试请求不会污染持久化缓存"),
          ("state-diff", "命中前后 SQLite 表行与 cache_hit 标记",
           "让读者看到命中时只返回已存 message 与 metadata 并把 cache_hit 置 True，从而理解进度条里的计费 token 为什么归零")]),

        ("嵌入模型 provider 路由与指令模式",
         "模型名或显式 provider 决定用哪个嵌入实现；同一条查询可根据模型能力共用一条向量或分成事实向量与段落向量",
         [("flow-chart", "_get_embedding_model_class 的名字前缀分支",
           "让读者看到 Transformers/、VLLM/、GritLM、NV-Embed-v2、text-embedding 各走一条分支，从而理解自定义端点为何落到 OpenAI 兼容实现"),
          ("matrix-grid", "query_instruction_mode 与三类查询用途的对照格",
           "让读者看到 ignored/shared/distinct 三种模式对 query_to_fact 与 query_to_passage 的处理差异，从而理解一条向量何时可以复用"),
          ("space-scale", "共享向量编码一次再写进两个字典的存储关系",
           "让读者看到同一 embedding 被挂到 triple 与 passage 两个键下，从而理解省掉一次调用不会丢失检索语义")]),
    ]),

    ("B 语料预处理与 OpenIE 知识抽取", [
        ("文本预处理与 Chunk 溯源",
         "用户既可以传裸字符串，也可以传带 source_id 的 Chunk；检索回来的段落仍带着原始来源，删除时能按来源批量定位",
         [("struct-layout", "Chunk 的 content、source_id 与 metadata 三段",
           "让读者看到 frozen dataclass 把来源与正文绑在一起，从而理解后续 delete 为什么能反查到原始文档"),
          ("flow-chart", "preprocess 对 str 与 Chunk 两种输入的分派",
           "让读者看到字符串被包成无来源 Chunk、其他类型直接 TypeError，从而理解非法输入为什么不会悄悄变成空索引"),
          ("graph-relate", "chunk_metadata、source_id 与 MCP 删除入口的指向",
           "让读者看到 metadata 先写入 chunk_metadata.json 再由删除工具按 source_id 匹配，从而理解来源信息为什么要持久化")]),

        ("在线 OpenIE 两阶段并发抽取",
         "一批新文档先并发抽命名实体，再把实体清单喂给第二次并发调用抽三元组；任何一段失败整批拒绝进入图",
         [("sequence-diagram", "NER 线程池到三元组线程池的两趟往返",
           "让读者看到两趟 ThreadPoolExecutor 之间存在 as_completed 汇合点，从而理解三元组提取为何必须等实体清单齐备"),
          ("timeline-gantt", "NER 批次与 triple 批次在时间轴上的串行",
           "让读者看到两个线程池先后占满 max_workers 个槽，从而理解调大并发为什么只缩短单趟而不重叠两趟"),
          ("collection-state", "ner_results_list 收集时的计费与命中计数",
           "让读者看到 cache_hit 的条目不累加 billable token，从而理解进度条里 logical 与 billable 两套计数为何不同"),
          ("flow-chart", "失败 chunk 触发整批 RuntimeError 的出口",
           "让读者看到只要有一条 metadata 带 error 就抛出 chunk id 列表，从而理解残缺实体不会流进图构建")]),

        ("离线 OpenIE 的批量推理路径",
         "没有 OpenAI 额度时可以用本地 vLLM 或 Transformers 跑批量抽取，先产出状态文件，再切回在线模式建图",
         [("matrix-grid", "online、offline 与 Transformers-offline 三种模式",
           "让读者看到离线模式把 embedding_model 置空且最后抛 RuntimeError 提示重建，从而理解离线为何是两阶段流程"),
          ("step-machine", "pre_openie 到再次 index 的状态推进",
           "让读者看到离线跑完只落 openie_state，图仍未构建，从而理解必须二次调用 index 才能进入可检索状态"),
          ("state-diff", "在线与离线产物在 llm_model 归属上的差异",
           "让读者看到离线路径下 llm_model 取注入的 extraction_llm 或 qa_llm 且 _owns_llm_model 为 False，从而理解 close 不会释放外部传入的模型")]),

        ("损坏 JSON 修复与三元组过滤",
         "模型输出被 token 上限截断或混入代码块时，系统尽量补齐括号再解析；长度不合法或重复的三元组在入库前就被剔除",
         [("step-machine", "find_unclosed 到倒序补括号的修复流程",
           "让读者看到未闭合的方括号按打开顺序反向补回，从而理解字符串里的大括号不会被误当成结构括号"),
          ("flow-chart", "_extract_ner_from_response 的对象与裸数组双路径",
           "让读者看到对象形态失败后回退解析纯字符串数组，从而理解不同指令跟随风格的模型都能接入"),
          ("matrix-grid", "filter_invalid_triples 的合法与丢弃格",
           "让读者看到长度不等于三的项与重复项同时被筛掉，从而理解图里为什么不会出现畸形边")]),

        ("OpenIE 状态持久化与 producer provenance",
         "抽取结果写到带锁的临时文件再原子替换；文件里同时记录模型、端点、提示 schema 与文本预处理器身份，换生产者就不能接着增量写",
         [("struct-layout", "openie_dict 的 docs、统计与 provenance 字段",
           "让读者看到平均实体字数与 producer 一起落盘，从而理解状态文件既是数据也是身份凭据"),
          ("step-machine", "FileLock、tmp、os.replace 与清理的推进",
           "让读者看到写入先落 .tmp 再原子替换，从而理解并发索引不会读到半截 JSON"),
          ("state-diff", "producer 变更前后增量写入的许可差异",
           "让读者看到 offline→online 的相位切换被特判放行、其他变更直接抛错，从而理解哪些迁移是安全的"),
          ("graph-relate", "state identity、producer 与 manifest 的指向",
           "让读者看到同一份 identity 同时写进 OpenIE 状态与 index_manifest，从而理解两处校验为什么必须在同一配置下才通过")]),
    ]),

    ("C 三类嵌入库与图的构建", [
        ("三类嵌入库与 MD5 hash ID",
         "段落、实体、事实各有独立向量库；同一段文本经带前缀的 MD5 变成稳定 id，跨库不会串号",
         [("arch-layers", "chunk、entity、fact 三个 store 与 igraph 的分层",
           "让读者看到三库分别喂给图节点与事实打分，从而理解为什么删除必须同时动三个地方"),
          ("struct-layout", "hash_id 由 namespace 前缀加 MD5 拼成",
           "让读者看到 chunk-/entity-/fact- 前缀不同但内容相同仍产生不同 id，从而理解同名文本跨库不冲突"),
          ("matrix-grid", "namespace 与 id 前缀的对应关系",
           "让读者看到 chunk/entity/fact 三个命名空间各有固定前缀，从而理解通路节点与短语节点为何能共存")]),

        ("事实边：来源计数与有向化",
         "每条三元组在两个实体间建边，并记录它来自哪些段落；同一事实被多篇文档提到时权重按来源累加",
         [("graph-relate", "三元组主语宾语到实体节点的连边",
           "让读者看到主语与宾语先各自 hash 成 entity- key 再连线，从而理解谓词为何不占节点而只存在事实文本里"),
          ("struct-layout", "_fact_edge_source_counts 的段落到次数映射",
           "让读者看到计数按 chunk_key 累计而不是简单加一，从而理解删除单篇文档后权重如何回退"),
          ("state-diff", "有向图与无向图下的边集合差异",
           "让读者看到有向时生成正反两条、无向时只留排序后一条，从而理解 is_directed_graph 切换会改变物理边数"),
          ("flow-chart", "chunk 已在图中时跳过事实边的分支",
           "让读者看到 current_graph_nodes 命中就跳过该 chunk 的贡献，从而理解重复索引同一篇不会把权重翻倍")]),

        ("段落边与实体到段落反查",
         "段落节点只连向它抽出的实体；系统同时维护实体到段落集合的反查表，供 PPR 阶段摊薄过度常见的实体",
         [("graph-relate", "段落节点到短语节点的连接",
           "让读者看到边按 passage key 与 entity key 建立，从而理解图里为什么有两种不同身份的节点"),
          ("collection-state", "ent_node_to_chunk_ids 此刻的反查集合",
           "让读者看到每个实体键挂着一个段落集合，从而理解高频实体在打分时为何要除以出现次数"),
          ("trace-path", "从段落键走到实体键再回到原文的轨迹",
           "让读者看到边权重固定为一且来源只记一个 chunk，从而理解段落边不参与来源计数合并")]),

        ("同义边增量 KNN 构建",
         "只有新插入的实体会作为查询去全库找近邻，相似度过阈值才建同义边；阈值和 top-k 直接决定图的连通程度",
         [("flow-chart", "_pending_synonymy_entity_ids 有值与无值的分支",
           "让读者看到增量更新只拿新实体做 query、全量时才拿全库，从而理解重建图与增量图的代价差异"),
          ("space-scale", "query 批与 key 批的切分比例",
           "让读者看到 query_batch_size 与 key_batch_size 分别控制两侧显存占用，从而理解大语料为什么不能一次算完相似度矩阵"),
          ("curve-plot", "相似度阈值与同义边数量、误连概率的取舍",
           "让读者看到阈值降低边数上升但误连也上升，从而理解默认值 0.8 不是随便填的"),
          ("step-machine", "top-k 候选到阈值过滤再到权重写入的推进",
           "让读者看到 sim_edge 用 max 合并旧分数而不是覆盖，从而理解多次增量不会抹掉更强的同义信号")]),

        ("边元数据合并与重复边清理",
         "一次索引会同时收到事实、段落、同义三类贡献；系统按逻辑端点合并它们，并把历史上的重复物理边删掉",
         [("struct-layout", "边的 weight、edge_kind 与三类来源字段",
           "让读者看到七个属性按固定名字写进 igraph，从而理解读图时为什么能分辨一条边来自哪种机制"),
          ("graph-relate", "逻辑端点与物理端点的对应",
           "让读者看到无向图用排序后的键做 canonical_edge，从而理解反向边不会变成第二条物理边"),
          ("state-diff", "合并前后来源计数与权重的差异",
           "让读者看到同来源取 max、不同来源取并集，从而理解重复索引不会虚增来源次数"),
          ("flow-chart", "来源校验失败与段落来源冲突的拒绝分支",
           "让读者看到 passage_source 两值不同直接抛错，从而理解相互矛盾的溯源不会被静默选一个")]),
    ]),

    ("D 索引状态一致性与删除", [
        ("图 pickle 原子写与 schema 标记",
         "图写到临时文件再替换正式文件，并在图属性上打 schema 版本；老版本图缺标记时拒绝继续增量索引",
         [("step-machine", "临时文件、写 pickle、替换与清理的推进",
           "让读者看到锁内完成替换后才把 _graph_state_available 置真，从而理解中途失败不会留下可用假象"),
          ("state-diff", "带标记与缺标记两张图的差异",
           "让读者看到只有 hipporag_edge_schema 等于 1 的图才被认为可增量，从而理解老图必须显式重建"),
          ("flow-chart", "initialize_graph 加载与新建的分叉",
           "让读者看到 force_index_from_scratch 为真时跳过读取旧 pickle，从而理解强制重建为什么不会误载旧图")]),

        ("index_manifest 配置指纹绑定",
         "索引目录里有一份 manifest，把模型、归一化方式、后端端点、命名空间和组件类钉在一起；配置一变就要求换新目录",
         [("struct-layout", "manifest 的 schema_version、embedding 与 components 段",
           "让读者看到 rag_type 区分 hipporag 与 standard，从而理解两种索引为何不能混用同一 save_dir"),
          ("graph-relate", "embedding identity 到端点指纹与命名空间指纹的指向",
           "让读者看到 qdrant/chroma/milvus 各自把 endpoint 或 namespace 哈希进指纹，从而理解同模型不同库也不会误复用"),
          ("flow-chart", "manifest 存在、不匹配与旧状态三条出口",
           "让读者看到只有 allow_empty_rewrite 且无派生状态时才允许空重写，从而理解强制重建不会掩盖脏索引"),
          ("state-diff", "一致与不一致配置下构造结果的差异",
           "让读者看到不一致时抛 StateConsistencyError 并 close 已建资源，从而理解失败构造不会泄漏连接")]),

        ("force_* 标志与旧状态拒绝",
         "两个 force 开关分别授权重抽 OpenIE 和重建图；已有实体/事实或图时，重抽开关被拒绝，避免只换一半状态",
         [("matrix-grid", "两个 force 开关 × 四类已有状态的准入格",
           "让读者看到有实体或事实时 force_openie_from_scratch 被拒，从而理解哪些组合必须换目录而不是加开关"),
          ("flow-chart", "index 入口的三道一致性检查",
           "让读者看到 schema、force 冲突、图缺失三道检查依次命中，从而理解错误信息为什么指向具体修复动作"),
          ("state-diff", "拒绝前后 ready_to_retrieve 与磁盘状态",
           "让读者看到抛错发生在写入之前且检索位未翻转，从而理解失败索引不会污染上一次可用状态")]),

        ("delete 的多结构联动清理",
         "删除一篇文档要同时撤掉 OpenIE 行、三类向量、图节点和边上的来源计数；仍被其他文档引用的实体与事实保留",
         [("sequence-diagram", "从请求到四层存储与图的删除往返",
           "让读者看到先准备检索对象再算待删 id，最后一次性 save 图，从而理解删除为何不是单点操作"),
          ("flow-chart", "remove_sources_from_mapping 判定是否真的无人引用",
           "让读者看到集合差为空才返回 True 并进入删除列表，从而理解共享事实不会被误删"),
          ("graph-relate", "chunk、triple、entity 与 edge 来源的反查链",
           "让读者看到边按 fact_source_counts 过滤、无剩余且无同义分才删边，从而理解图不会留下悬空权重"),
          ("state-diff", "删除前后权重与 edge_kind 的变化",
           "让读者看到权重改成 max(剩余事实和, 同义分) 且 edge_kind 复合标注，从而理解删除不是简单减一")]),

        ("prepare_retrieval_objects 对齐校验",
         "首次检索前把三类 store 的 id、图顶点、OpenIE 段落 id 对齐成同一套索引；任何一边缺失都直接拒绝服务",
         [("flow-chart", "节点数、顶点名、段落集合四类校验分支",
           "让读者看到 store 数不等于图顶点数就抛错，从而理解半截索引不会被当成完整索引用"),
          ("struct-layout", "node_name_to_vertex_idx 与三组节点下标数组",
           "让读者看到实体下标与段落下标分别按 store 顺序建，从而理解 PPR 结果如何映射回文档"),
          ("collection-state", "三个 store 的 id 列表与图顶点名集合",
           "让读者看到两个集合必须完全相等才放行，从而理解重复或漏掉的 chunk 都能被检出"),
          ("state-diff", "校验通过前后 ready_to_retrieve 的翻转",
           "让读者看到只有全部通过才把标志置真，从而理解后续 retrieve 不再重复加载")]),
    ]),

    ("E 检索、重排与迭代推理", [
        ("双指令查询编码与复用",
         "同一条问题按用途可编码成事实向量或段落向量；模型只支持一套指令时，系统编码一次再共享给两条通路",
         [("matrix-grid", "指令模式 × 事实/段落查询的编码格",
           "让读者看到 distinct 模式分别带 query_to_fact 与 query_to_passage 指令，从而理解为什么同问题会有两条向量"),
          ("flow-chart", "shared 与 distinct 两种模式的分支",
           "让读者看到非 distinct 模式先查已有向量再决定是否编码，从而理解重复检索同一问题不会重复调用模型"),
          ("sequence-diagram", "编码、写缓存、打分三者的调用顺序",
           "让读者看到 get_query_embeddings 在循环外统一执行，从而理解批检索不会逐条重复编码"),
          ("state-diff", "复用前后 query_to_embedding 两个字典的差异",
           "让读者看到共享模式下同一向量同时占据 triple 与 passage 键，从而理解省调用不等于丢语义")]),

        ("事实打分与 min-max 归一化",
         "问题向量和全部事实向量做点积后线性归一化；关掉事实链接开关时直接返回空数组，省掉整趟计算",
         [("curve-plot", "归一化前后分数分布的拉伸",
           "让读者看到 min_max_normalize 把最差事实压到零、最好压到一，从而理解后续阈值与排序为什么跨查询可比"),
          ("flow-chart", "linking_top_k 小于等于零的短路出口",
           "让读者看到关掉链接就直接返回空数组，从而理解 DPR 模式根本不进入事实通路"),
          ("array-segments", "fact_embeddings 矩阵与打分向量的对应",
           "让读者看到一行向量对应一个 fact_node_keys 中的事实 id，从而理解分数下标为什么能直接回查事实文本")]),

        ("DSPyFilter 事实重排",
         "候选三元组先按向量分数取前 k，再交给 LLM 按提示模板过滤；模型回吐的事实用近似字符串匹配回原候选",
         [("sequence-diagram", "候选、提示、推理、解析到回填的往返",
           "让读者看到输出用 difflib 近似匹配回候选列表，从而理解 LLM 改写措辞后仍能找到原始事实"),
          ("struct-layout", "one_input_template 与 one_output_template 的字段块",
           "让读者看到 question 与 fact_before_filter 两个占位块，从而理解提示与解析为什么共用同一套字段名"),
          ("flow-chart", "JSON 解析失败与近似匹配失败的出口",
           "让读者看到解析异常只打印错误并返回空列表，从而理解单个坏回答不会让整次检索崩溃")]),

        ("PPR 图检索与种子加权",
         "选中的事实给实体节点加权，稠密检索给段落节点加权，两组合成重启向量跑个性化 PageRank，段落得分排序后就是文档排序",
         [("arch-layers", "事实通路与段落通路汇入 PPR 的两层结构",
           "让读者看到 phrase_weights 与 passage_weights 相加才成 node_weights，从而理解图检索不是纯向量检索"),
          ("struct-layout", "phrase、passage 与 number_of_occurs 三个数组",
           "让读者看到每个图顶点在三个数组里同一下标，从而理解实体出现次数如何摊薄权重"),
          ("step-machine", "累加、截断到 top-k、调用 prpack 的推进",
           "让读者看到 get_top_k_weights 把未选实体清零后再跑 PPR，从而理解 linking_top_k 控制的到底是哪一层"),
          ("curve-plot", "damping 变化对图传播与重启的取舍",
           "让读者看到 damping 升高更依赖邻接传播、降低更贴近种子分布，从而理解默认值 0.5 的平衡点")]),

        ("DPR 回退与结果构建",
         "重排后一条事实都没留下时退回纯稠密段落检索；排序后的下标再换成文档正文、分数和来源元数据",
         [("flow-chart", "top_k_facts 为空与不为空的两条出口",
           "让读者看到空事实直接调用 dense_passage_retrieval，从而理解长尾问题为什么仍有结果"),
          ("trace-path", "sorted_doc_ids 到 passage_node_keys 再到正文的轨迹",
           "让读者看到下标先换成 passage key 再取行，从而理解图节点顺序与最终文档顺序的映射点"),
          ("collection-state", "QuerySolution 里的 docs、scores 与 graph_seeds",
           "让读者看到种子事实只在图通路时写入，从而理解回退路径为什么没有 graph_seeds")]),

        ("IRCoT 迭代检索与分数合并",
         "先检索一轮，让 LLM 基于当前证据写一条思考，再用思考检索；每轮分数取历史最大值，出现答案标记就提前停",
         [("step-machine", "检索、推理、再检索的单步推进",
           "让读者看到 thought 既是提示输入又是下一轮查询，从而理解迭代为什么能跨段落累积证据"),
          ("timeline-gantt", "多轮检索与一次答案生成的时间重叠",
           "让读者看到每轮 retrieve 串行执行、QA 只在最后跑一次，从而理解 max_qa_steps 主要花在检索上"),
          ("state-diff", "合并前后 merged_doc_scores 的变化",
           "让读者看到同一文档取 max 而不是求和，从而理解反复出现不会被人为抬高权重"),
          ("flow-chart", "答案标记触发早停的分支",
           "让读者看到 thought 里出现 So the answer is 就 break，从而理解迭代不是固定跑满步数")]),
    ]),

    ("F 服务化、评测与对照基线", [
        ("QA 生成与答案抽取",
         "检索到的段落拼成 Wikipedia Title 提示，按数据集挑模板交给 LLM；返回文本里 Answer: 之后的部分被当成最终答案",
         [("sequence-diagram", "提示拼装、批量推理与答案切分的往返",
           "让读者看到 qa_llm.infer 一次处理整批消息、再按索引切回 QuerySolution，从而理解批量与单条结果如何对应"),
          ("flow-chart", "数据集模板缺失时回退 musique 模板",
           "让读者看到 is_template_name_valid 为假就记录 warning，从而理解新数据集不写模板也能跑通"),
          ("struct-layout", "QuerySolution 的 answer 与 doc_metadata 字段",
           "让读者看到 doc_metadata 与 docs 按同一顺序拼接，从而理解引用来源为什么能跟正文一一对上")]),

        ("检索/QA 评测指标",
         "给了 gold_docs 或 gold_answers 就顺带算 Recall@k、ExactMatch 与 F1；多标准答案取最大值再对全部问题平均",
         [("matrix-grid", "Recall@k 在 k_list 各档的交集格",
           "让读者看到每个 k 都用前 k 个文档与 gold 集合求交，从而理解 recall 分母始终是 gold 的数量"),
          ("step-machine", "normalize_answer 到 Counter 交集再到 F1 的推进",
           "让读者看到先做词频交集再算 precision 与 recall，从而理解重复词不会被重复计分"),
          ("collection-state", "pooled 与 example 两份结果容器",
           "让读者看到汇总字典与逐例列表同时返回，从而理解调试单题与汇报均值用不同结构")]),

        ("MCP 工具服务与只读模式",
         "启动一个 MCP 服务就能让外部代理检索、问答、索引、删除；只读开关直接不注册写工具，长任务在单工作线程上串行",
         [("arch-layers", "MCPServer、HippoRAGService 与 HippoRAG 的分层",
           "让读者看到工具函数只调用 service.run，从而理解慢索引不会堵住事件循环"),
          ("collection-state", "单工作线程的执行器队列",
           "让读者看到 max_workers 固定为一且预热任务排在前面，从而理解 HippoRAG 非线程安全为何仍可服务多会话"),
          ("matrix-grid", "五个工具与只读模式的可见性格",
           "让读者看到 read_only 为真时不注册 index 与 delete，从而理解权限边界是在注册期而非调用期生效")]),

        ("StandardRAG 对照基线",
         "同一套配置可以切到没有知识图的对照实现，只保留段落向量与稠密检索，用来证明图机制带来的增益",
         [("arch-layers", "StandardRAG 与 HippoRAG 共享和缺失的组件",
           "让读者看到对照类没有 OpenIE、三库和 rerank，从而理解两者差异集中在图构建与 PPR"),
          ("state-diff", "两边 index 与 retrieve 路径的差异",
           "让读者看到对照的 index 只插段落、检索只走点积排序，从而理解基线不是同一套代码的配置分支"),
          ("graph-relate", "manifest 里 rag_type=standard 的绑定",
           "让读者看到对照用更短的 manifest 结构，从而理解两类索引即使同目录也不能互换")]),
    ]),
]


def totals():
    """按页型累计数：标准页 4,500 字，深页 6,800 字。"""
    rows = [(f, figs) for _, items in GROUPS for f, _, figs in items]
    pages = len(rows)
    deep = sum(1 for f, _ in rows if f in DEEP)
    std = pages - deep
    figs = sum(len(fs) for _, fs in rows)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }
