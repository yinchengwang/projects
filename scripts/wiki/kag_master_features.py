# -*- coding: utf-8 -*-
"""KAG-master 的特性清单与图规划（wiki v2）。

**这份文件与 pgmq_features.py / rag_anything_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。KAG-master 不是另一个向量库、不是
消息中间件、也不是「切块→向量→拼接答案」的朴素 RAG，而是「把文档抽成 SPO
三元组写进图数据库，把用户问题编译成逻辑形式，再按 DAG 调检索组件」的
知识图谱增强问答框架。本仓自己实现的是：SPG 构图链与运行器、outline 树切分、
NER→标准化→三元组→知识单元的抽取、SPG 对齐合并、占位符批量向量化、
逻辑形式解析、实体链接与 PageRank 检索、KAGFlow DAG 执行、加权合并与摘要、
索引族、图/搜索 API 抽象、检查点与注册装配。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\KAG-master，93,675 行 / 560 文件，
repo_scale.py --show KAG-master 判 T1-小档）：
  kag/builder/default_chain.py                 197 行 —— 结构化/非结构化/领域注入三条构图链
  kag/builder/runner.py                        424 行 —— BuilderChainRunner 与 StreamRunner
  kag/builder/component/splitter/outline_splitter.py 902 行 —— outline 树、重叠对齐与规则回退
  kag/builder/component/extractor/schema_free_extractor.py 501 行 —— NER/标准化/三元组/表格分支
  kag/builder/component/extractor/schema_constraint_extractor.py 529 行 —— schema 约束下的实体事件抽取
  kag/builder/component/extractor/knowledge_unit_extractor.py 610 行 —— 知识单元装配
  kag/builder/component/extractor/atomic_query_extractor.py 150 行 —— 原子查询与 sourceChunk 边
  kag/builder/component/aligner/spg_aligner.py 141 行 —— SPG 记录合并与图转换
  kag/builder/component/vectorizer/batch_vectorizer.py 447 行 —— 占位符与批量向量化
  kag/builder/component/writer/kg_writer.py    187 行 —— 命名空间、属性标准化与写图
  kag/common/parser/logic_node_parser.py       591 行 —— GetSPONode/MathNode/DeduceNode 解析
  kag/common/tools/algorithm_tool/graph_retriever/entity_linking.py 272 行 —— 实体链接
  kag/common/tools/algorithm_tool/chunk_retriever/ppr_chunk_retriever.py 294 行 —— PageRank 检索
  kag/common/tools/algorithm_tool/kag_retrieve_output_merger.py 138 行 —— RRF/加权融合
  kag/solver/executor/retriever/kag_hybrid_retrieval_executor.py 416 行 —— 优先级分组检索
  kag/solver/executor/retriever/local_knowledge_base/kag_retriever/kag_flow.py 287 行 —— DAG 构建
  kag/solver/executor/retriever/local_knowledge_base/kag_retriever/kag_component/kag_merger.py 162 行 —— 加权合并
  kag/indexer/kag_index_manager.py             694 行 —— 索引族与检索器配置
  kag/common/graphstore/memory_graph.py        554 行 —— 进程内图与检查点加载
  kag/common/registry/registrable.py           796 行 —— 注册、配置展开与延迟构造

**与同域前序项目的对照**：
  - rag-anything 的 content_list、模态处理器与 LightRAG 底座不是这里的模型；KAG
    自己完成 SPO 抽取与逻辑形式执行，不调用那些文档解析/图存储接口。
  - cognita / openrag / quivr 的索引服务、连接器与会话所有权不是这里的模型；
    KAG 的索引族是 IndexManager 生成抽取器与检索器配置，不是外部搜索平台。
  - HippoRAG 的 OpenIE 与个性化 PageRank 不是这里的模型；KAG 在图上调用
    calculate_pagerank_scores 给 chunk 打分，起点由实体链接给出，算法不在本仓。
  - mem0 的对话事实记忆与加性排序不是这里的模型；KAG 的 MemoryGraph 是
    进程内 igraph 图缓存，服务于一次检索的邻域扩展与传播。
  - 向量项目（faiss/hnswlib/sqlite-vec/vectorchord）的索引算法不在这里；
    KAG 只构造字段与调用向量化/搜索 API，不实现索引结构。
  - 可复用的只有图的形状：pgmq 的读租约状态图 ≈ 这里 checkpointer 的幂等写入
    （step-machine）；aerospike 的分层图 ≈ 这里门面→链→组件→图库（arch-layers）；
    leveldb 的写缓冲 ≈ 这里占位符批（collection-state）。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "BuilderChainRunner 的并行推进与检查点",
    "BuilderChainStreamRunner 的进程池与跨进程重建链",
    "Registrable 的注册表与配置展开",
    "OutlineSplitter 的轮廓树构建",
    "outline 对齐的分批重叠与规则回退",
    "SchemaFreeExtractor 的 NER→标准化→三元组",
    "KnowledgeUnitSchemaFreeExtractor 的知识单元装配",
    "SPGAligner 的属性合并与图转换",
    "EmbeddingVectorManager 的占位符批",
    "GetSPONode 与逻辑形式解析",
    "EntityLinking 的多路召回与类型重排",
    "PprChunkRetriever 的图传播与文本兜底",
    "KAGFlow 的 DAG 构建与逐层执行",
    "KagMerger 的加权归一化与摘要",
    "KAGHybridRetrievalExecutor 的优先级分组",
    "KAGStaticPlanner 的改写与终结判定",
    "do_qa_pipeline 的知识库与检索器装配",
    "MemoryGraph 的单例与检查点加载",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 构图链与运行调度", [
        ("三条构图链的组装",
         "开发者配置一条 structured/unstructured/domain_kg_inject 链，系统把 reader、splitter、extractor、vectorizer、writer 用 >> 串成可调用对象",
         [("graph-relate", "三条 KAGBuilderChain 的组件指向",
           "让读者看到结构化链只有 mapping→writer、非结构化链有 reader→splitter→extractor→vectorizer→writer、注入链以 external_graph 开头，从而理解同一链抽象承载三种数据入口"),
          ("step-machine", "unstructured 链按开关逐段追加的推进",
           "让读者看到 build() 先接 reader>>splitter 再按 extractor/vectorizer/post_processor/writer 是否为空逐段接上，从而理解配置缺省不会在链中间留下断点"),
          ("matrix-grid", "可选组件是否存在与链形态的对照格",
           "让读者看到 vectorizer 与 post_processor 各自独立可选，从而理解「有向量无后处理」和「有后处理无向量」都能装配")]),

        ("BuilderChainRunner 的并行推进与检查点",
         "运维一次构图可并发处理多条记录，每条链内部再开线程跑 chunk，成功的记录写入检查点以便重跑时跳过",
         [("arch-layers", "scanner→runner→chain→组件→图库的依赖",
           "让读者看到 runner 只管并发与检查点、chain 只管组件顺序，从而理解重跑策略与抽取逻辑可以各自演进"),
          ("timeline-gantt", "两条链与链内线程的时间重叠",
           "让读者看到外层 ThreadPoolExecutor 提交 num_chains 条链、每条链内 run_extract 再提交 chunk 任务，从而理解两层并发的粒度不同"),
          ("step-machine", "一条记录从 item_id 到 checkpointer 的推进",
           "让读者看到先 generate_hash_id_and_abstract 再提交、成功后统计 nodes/edges/subgraphs 写 ckpt，从而理解失败记录不会污染检查点"),
          ("state-diff", "重跑前后 futures 与已处理集合的差异",
           "让读者看到同步路径的 exists 判断被注释、异步路径才真正跳过已处理项，从而理解两条路径的恢复语义并不一致")]),

        ("BuilderChainStreamRunner 的进程池与跨进程重建链",
         "流式数据持续到达时，系统用进程池边接收边处理，并把已提交的 chunk 键传给子进程做增量过滤",
         [("arch-layers", "主进程生成器、进程池与子进程全局链的边界",
           "让读者看到每个 worker 在 _init_worker 里用 chain_config 重建 process_chain，从而理解主进程的链对象不会被跨进程共享"),
          ("step-machine", "register_path→from_config→invoke 的推进",
           "让读者看到 import_modules_from_path 先注册自定义模块、再从配置构造链，从而理解用户自定义组件在子进程里也能解析"),
          ("collection-state", "futures_map 中在途任务的集合",
           "让读者看到每个 future 映射 submitted 序号与 item_id/abstract，从而理解完成顺序与提交顺序解耦"),
          ("state-diff", "processed_chunks 键传入前后的 chunk 过滤差异",
           "让读者看到 stream 路径把 keys() 传给子进程的 invoke，从而理解已写入的 chunk 不会在后续批次里重复抽取")]),

        ("扫描器与数据源抽象",
         "用户可以换 CSV、目录、ODPS 等扫描器，runner 只消费 generate() 产出的记录与 size()",
         [("graph-relate", "ScannerABC 与各类扫描器的实现指向",
           "让读者看到 csv/dataset/directory/json/odps/sls/yuque 扫描器都实现同一个 generate 接口，从而理解切换数据源不需要改构图链"),
          ("struct-layout", "sharding_info 中 rank 与 world_size 的字段",
           "让读者看到 runner 把扫描器的 rank/world_size 传给 checkpointer，从而理解分片位点与检查点文件一一对应"),
          ("flow-chart", "不同格式进入不同 reader 的分叉",
           "让读者看到 dict/docx/markdown/mix/pdf/txt reader 各自实现解析，从而理解扫描只负责取记录而 reader 才负责转文本")]),

        ("Registrable 的注册表与配置展开",
         "框架按 type 字符串从注册表构造组件，构造时按类型注解递归展开嵌套配置，并支持延迟构造；KAGConfigAccessor 提供全局配置入口",
         [("arch-layers", "注册装饰器、注册表、from_config 与类型展开的分层",
           "让读者看到 register 只是登记类、from_config 才做参数解析，从而理解配置文件里的 type 字符串如何变成活对象"),
          ("step-machine", "register→from_config→create_kwargs→构造的推进",
           "让读者看到先按 type 查类、再按签名匹配参数、最后递归构造嵌套值，从而理解少传参数时错误定位到具体字段"),
          ("state-diff", "直接构造与 Lazy 延迟构造的差别",
           "让读者看到 Lazy 把参数包装后推迟到取值时才构造，从而理解循环依赖的配置不会在展开阶段提前实例化"),
          ("flow-chart", "参数不在签名且不接 **kwargs 的分支",
           "让读者看到 can_accept_arg/can_construct_from_config 逐层判断，从而理解多余配置是报错而不是静默丢弃")]),
    ]),

    ("B 文档切分与轮廓", [
        ("OutlineSplitter 的轮廓树构建",
         "长文档先让模型抽 outline，再按层级拼成目录树，父子节点按 level 栈关系挂接并记录原文跨度",
         [("tree-ops", "build_catalog_tree 用栈回退父节点",
           "让读者看到栈顶 level 大于等于当前 level 时不断 pop，从而理解同级标题不会错挂成兄弟的子节点"),
          ("struct-layout", "outline 节点的 title/content/children/start/end 字段",
           "让读者看到节点同时保存内容与 sd_content 给出的起止位置，从而理解后续切块能回到原文定位"),
          ("step-machine", "一条 outline 入栈与挂接的推进",
           "让读者看到先找父节点、再 append 到 children、最后压栈，从而理解标题层级变化只影响下一次挂接"),
          ("state-diff", "合并前父子两份 content 与合并后的差异",
           "让读者看到子节点内容短于 chunk_size 时并入父节点并把孙节点上移，从而理解过短的节不会单独成块")]),

        ("outline 对齐的分批重叠与规则回退",
         "模型对分批给出的 level 不一致时，用上一批尾部 30% 作为交叉区对齐，模型失败则回退到规则对齐",
         [("array-segments", "max_length 切批与 30% 交叉区",
           "让读者看到 align_outlines 按字符串长度凑批、后续批次带 last_aligned 尾部重叠，从而理解跨批的层级判断有上下文"),
          ("step-machine", "首批对齐→保留交叉→逐批推进",
           "让读者看到每批只 extend 非交叉部分的 aligned_batch，从而理解同一标题不会被输出两次"),
          ("flow-chart", "单条 outline 超长时无法入批的分支",
           "让读者看到 current_batch 为空就强制放 remaining_outlines[0]，从而理解对齐循环不会因为一条超长标题卡死"),
          ("state-diff", "LLM 对齐失败前后走 _rule_based_align 的差异",
           "让读者看到 except 里返回 _rule_based_align，从而理解外部模型抖动不会让切分整体失败")]),

        ("outline 切块与原文跨度重放",
         "得到对齐后的 outline 后，系统把原文按标题跨度切成 Chunk，并把分块结果写回模型结果",
         [("trace-path", "从 outline 的 start/end 到原文片段的轨迹",
           "让读者看到 sep_by_outline_with_outline_tree 用 sd_content 定位而不是重新匹配文本，从而理解标题重复也能切对位置"),
          ("collection-state", "chunk 列表按 outline 树聚合的集合",
           "让读者看到 outline_chunk 把多个原始 chunk 的内容拼成 content 再切，从而理解跨 reader 块的同一节会合并"),
          ("matrix-grid", "chunk_size 阈值与是否继续合并的判定格",
           "让读者看到 simpify 只在 content_length+parent_content_length 不超阈值时合并，从而理解长节保持独立")]),

        ("多格式 Reader 与 chunk 数据模型",
         "txt/pdf/docx/markdown/dict 等 reader 把外部文件变成统一 Chunk，携带 name/content/hash_key 等字段",
         [("struct-layout", "Chunk 的 name/content/type/hash_key 布局",
           "让读者看到 reader 输出统一 Chunk 且 chunk.hash_key 来自 generate_hash_id，从而理解后续检查点以同一键追踪"),
          ("arch-layers", "reader 抽象与各格式实现的依赖",
           "让读者看到 mix_reader 只做格式分派、具体解析落在各 reader，从而理解新增格式不触碰 runner"),
          ("flow-chart", "按文件扩展名选择 reader 的分叉",
           "让读者看到 dict/docx/markdown/pdf/txt 各自入口，从而理解误传格式会在 reader 层而非构图链层报错")]),
    ]),

    ("C 知识抽取与对齐", [
        ("SchemaFreeExtractor 的 NER→标准化→三元组",
         "无 schema 约束的抽取器把文本依次喂给 ner/std/triple 提示，输出 SubGraph，外部图谱可补充实体",
         [("step-machine", "NER→标准化→三元组→子图的推进",
           "让读者看到 ner_result 与 external_graph.ner 合并去重后再进标准化，从而理解同名实体只保留一次"),
          ("state-diff", "外部实体进入前后的 category/description 差异",
           "让读者看到 get_stand_schema 把 Location 映射为 GeoLocation、schema 缺失则落到 Others，从而理解自由类型如何收敛到项目类型"),
          ("matrix-grid", "三份 prompt 与三段抽取的对应格",
           "让读者看到 ner_prompt/std_prompt/triple_prompt 各自独立可替换，从而理解领域提示可以只换其中一段"),
          ("flow-chart", "表格 chunk 走 table_extractor 的分支",
           "让读者看到 output_indices 同时声明 spo_graph_index 与 chunk_index，从而理解表格不会绕过抽取直接落库")]),

        ("SchemaConstraintExtractor 的 schema 约束抽取",
         "有 schema 时抽取器从项目 schema 继承实体/事件类型与属性，关系与事件提示替换自由三元组提示",
         [("graph-relate", "SchemaClient 到类型/属性约束的指向",
           "让读者看到 spg_type.properties 决定哪些属性进边、哪些留节点，从而理解约束类型不是靠提示词口头承诺"),
          ("struct-layout", "SPGRecord 的 name/category/properties 字段",
           "让读者看到约束抽取要求 name 与 category 都存在且 name 是字符串，从而理解缺类型记录会被 early continue 丢掉"),
          ("matrix-grid", "自由抽取与约束抽取的能力对照",
           "让读者看到前者用 triple_prompt、后者用 relation_prompt+event_prompt，从而理解两种模式产出同一 SubGraph 形态")]),

        ("KnowledgeUnitSchemaFreeExtractor 的知识单元装配",
         "系统把三元组中的实体组成知识单元节点，再把单元与核心实体、语义概念用边连起来，保证检索时成组出现",
         [("tree-ops", "triple_to_knowledge_unit 的归并路径",
           "让读者看到同一 knowledge_unit_name 复用已有 value、不同名字新建，从而理解一条三元组不会拆散一个单元"),
          ("graph-relate", "知识单元节点、核心实体与语义概念的边",
           "让读者看到 assemble_knowledge_unit 同时 add_node SemanticConcept 与 add_edge 回核心实体，从而理解单元既有属性也有归属"),
          ("state-diff", "装配前后 entities 与 union_entities 的集合",
           "让读者看到 union_entities = entities + knowledge_unit_nodes 才送进三元组抽取，从而理解单元本身也参与后续关系抽取"),
          ("collection-state", "dedup 集合与 extra_ner_result 的取舍",
           "让读者看到外部图谱实体先入 dedup、模型实体同名则跳过，从而理解两种来源不会产出重复节点")]),

        ("SPGAligner 的属性合并与图转换",
         "同一实体的多份 SPGRecord 按 spg_type_name#name 合并，多值属性并集、单值覆盖，再按 schema 把引用属性转成边",
         [("step-machine", "key 构造→记录合并→类型判定→图构造的推进",
           "让读者看到合并键是 type#name 而不是单独 name，从而理解同名不同类型不会被误并"),
          ("struct-layout", "约束属性 multiValue 与非基本类型的分列",
           "让读者看到 object_type_name 不在 BASIC_TYPES 或带 MultiValue 约束时走逗号拼接去重，从而理解属性保留方式由 schema 决定"),
          ("state-diff", "from_spg_record 前后引用属性的位置",
           "让读者看到引用型属性被 pop 并变成 add_edge，从而理解节点上只留基本类型属性"),
          ("flow-chart", "prop 在 schema 中不存在的分支",
           "让读者看到 prop 为空就 continue，从而理解脏属性不会触发 KeyError")]),

        ("原子查询抽取与 sourceChunk 边",
         "每个 chunk 让模型生成若干可独立回答的原子问，节点挂 AtomicQuery 标签并用 sourceChunk 指回原文块",
         [("graph-relate", "AtomicQuery 节点到 sourceChunk 的指向",
           "让读者看到 add_edge 的 p 固定为 sourceChunk、o_id 是 chunk.id，从而理解检索到原子问后能回到原文"),
          ("struct-layout", "atomic_id 的 chunk.id_问题拼接",
           "让读者看到节点 id 由 chunk.id 与问题文本拼成，从而理解同一问题在不同 chunk 下是可区分的"),
          ("flow-chart", "文本块与表格块选 CHUNK_TYPE/TABLE_TYPE 的分支",
           "让读者看到 input.type 决定 o_label，从而理解表格来源的原子问不会标成普通 chunk"),
          ("state-diff", "抽取失败前后的子图节点数",
           "让读者看到 except 把 atomic_queries 置空但 subgraph.id 仍设为 chunk.id，从而理解失败块仍占位且不产生假边")]),

        ("表格抽取与上下文提示",
         "表格 chunk 交给专用抽取器，用 table_context 与行列摘要提示把表头和单元格变成可读文本",
         [("struct-layout", "表格上下文提示的字段",
           "让读者看到 table_context_prompt 与 table_row_col_summary_prompt 分开配置、extract_type 可取 chunk/row_col/row_col_cell_graph，从而理解表头解释与行图抽取可各自选路"),
          ("step-machine", "markdown→read_html→DataFrame→摘要的推进",
           "让读者看到 _table_extractor 先把 markdown 表格转 HTML 再 pd.read_html 成 DataFrame、最后 to_markdown 送模型做行列摘要，从而理解表格结构由库解析而不是靠模型猜列边界"),
          ("graph-relate", "table_extractor 与 schema_free 的装配",
           "让读者看到 SchemaFreeExtractor 在构造时 from_config 出 table_extractor，从而理解表格分支不是另一条独立链")]),
    ]),

    ("D 向量化、写入与检查点", [
        ("EmbeddingVectorManager 的占位符批",
         "子图属性里的待向量化文本先换成占位符，按文本去重后批量调用向量模型，再把向量回填到原属性",
         [("collection-state", "dense 与 sparse 占位符列表",
           "让读者看到两个列表分别收集 get_dense_placeholder/get_sparse_placeholder，从而理解稠密与稀疏字段不会混批"),
          ("step-machine", "占位→文本去重→分批→replace 的推进",
           "让读者看到 _get_dense_text_batch 以 property_value 为键聚合再调 vectorize，从而理解重复文本只算一次"),
          ("state-diff", "replace 前后 properties 的键集合",
           "让读者看到 replace 同时写回 property_key 与 vector_field，从而理解原文与向量在同一属性字典里共存"),
          ("flow-chart", "disable_generation 命中时跳过字段的分支",
           "让读者看到 disable_prop_key = label.property_key 在冻结集合里就 continue，从而理解指定字段不会被重复向量化"),
          ("curve-plot", "batch_size 与请求次数/单次负载的取舍",
           "让读者看到 batch_size=32 把文本切成若干批，从而理解调大减少请求数但抬高单次内存")]),

        ("KGWriter 的命名空间与属性标准化",
         "writer 在写图前给节点/边标签加项目命名空间，并把非字符串属性序列化成 JSON 字符串",
         [("struct-layout", "AlterOperationEnum 的 UPSERT/DELETE 取值",
           "让读者看到枚举只有两个操作值，从而理解 writer 不承载复杂版本语义"),
          ("state-diff", "standarlize_graph 前后 label 与属性类型",
           "让读者看到 label 补前缀、非字符串属性 json.dumps，从而理解图库侧只看到字符串属性"),
          ("flow-chart", "delete 开关决定调用哪种操作",
           "让读者看到 self.delete 为真直接走 DELETE 且不做标准化，从而理解删除路径不会改写图内容")]),

        ("写入检查点与幂等",
         "每个输入键先查 checkpointer，命中就跳过写入；写入完成后只记录键而不记 embedding，避免占用磁盘",
         [("step-machine", "input_key→exists→_invoke→write 的推进",
           "让读者看到命中 exists 直接返回空列表，从而理解重跑不会重复写同一子图"),
          ("state-diff", "写入值与实际 ckpt 值的差异",
           "让读者看到 checkpointer 里存的是 input_key 而不是 output，从而理解恢复时只能跳过而非回放向量"),
          ("struct-layout", "TxtCheckPointer 的 JSON 行格式",
           "让读者看到每行是 {\"id\": key, \"value\": value} 并以追加方式打开，从而理解崩溃后最多重复最后一行")]),

        ("检查点后端与位点管理",
         "文本检查点与 diskcache 检查点共用同一接口，按 rank/world_size 分片，支持 keys/exists/size",
         [("arch-layers", "CheckPointer 抽象与 txt/diskcache 实现",
           "让读者看到 TxtCheckPointer 注册为 txt、内存图用 diskcache，从而理解同一套接口服务两种恢复粒度"),
          ("matrix-grid", "exists/read/write/keys 的能力格",
           "让读者看到 txt 实现全部四个方法，从而理解 runner 的跳过逻辑不依赖具体后端"),
          ("state-diff", "open 前后 _ckpt 字典的内容",
           "让读者看到 open 逐行 json.loads 填字典、writer 用追加模式，从而理解进程重启后位点从文件重建")]),
    ]),

    ("E 逻辑形式与检索工具", [
        ("GetSPONode 与逻辑形式解析",
         "系统把自然语言计划解析成 get_spo(s,p,o) 逻辑节点，属性条件挂到 value_list，供检索器按 SPO 从知识图谱取回子图",
         [("struct-layout", "GetSPONode 的 s/p/o/op/sub_query 字段",
           "让读者看到 parse_node 用正则切出前三段作为 s/p/o，从而理解顺序错位的计划会在解析期被拒"),
          ("tree-ops", "parse_node_value 把 a.value 挂到对应节点",
           "让读者看到 key 以 s/p/o 开头决定挂到哪个 SPOBase，从而理解属性过滤不会写到错误的主体上"),
          ("state-diff", "解析前后 args 与 lf_node_res 的差异",
           "让读者看到 GetSPONodeData 同时带 sub_question/chunks/spo，从而理解一个逻辑节点承载问题与结果两份状态"),
          ("matrix-grid", "GetSPONode/MathNode/DeduceNode/SearchNode 的算子格",
           "让读者看到各节点注册不同 operator 且各自 parse_node，从而理解计划语言是多种节点而非单一模板")]),

        ("EntityLinking 的多路召回与类型重排",
         "实体链接把问题里的实体名先在指定类型下做向量检索，空结果回退到 Entity，再用类型语义相似度重排并过滤排除类型",
         [("flow-chart", "指定类型→Entity→文本检索的回退链",
           "让读者看到 typed_nodes 为空再搜 Entity、仍为空才 search_text，从而理解冷门实体仍有兜底路径"),
          ("matrix-grid", "语义类型完全匹配/缺失/相似的得分格",
           "让读者看到完全相等取 node['score']、缺失取 0.3 倍、相似低于 0.6 记 0.3，从而理解类型一致性如何进入排序"),
          ("step-machine", "向量化→search_vector→rerank→cut top_k 的推进",
           "让读者看到 query_type 非 entity 时 recall_topk 抬到 10，从而理解宽类型需要更大候选池"),
          ("state-diff", "filter_target_types 前后候选集合",
           "让读者看到 exclude_types 里的标签被剔除，从而理解 chunk 节点不会混进实体候选")]),

        ("PprChunkRetriever 的图传播与文本兜底",
         "先把链接到的实体作为起点在图上算 chunk 的 PageRank，再按 id 取回文档块，最后用文本匹配补足一个结果",
         [("graph-relate", "起点实体到 chunk 分数的传播",
           "让读者看到 calculate_pagerank_scores 以 biz_id 组织 start_node_set，从而理解传播方向是实体→文档块"),
          ("collection-state", "get_all_docs_by_id 的命中集合",
           "让读者看到 limit_doc_ids 先按 top_k 截断、doc_maps 并发填充，从而理解取回阶段不会把全量分数都拉回"),
          ("state-diff", "图命中与文本补位后的匹配列表",
           "让读者看到文本命中且 id 不在 hits_docs 时 pop 掉最后一个再追加，从而理解补位保持 top_k 长度不膨胀"),
          ("flow-chart", "起点为空或图API异常的分支",
           "让读者看到 start_nodes 为空直接返回空 scores、异常被日志记录，从而理解图服务失败不会阻断检索")]),

        ("RCRetrieverOnOpenSPG 的薄封装",
         "文档块检索器把调用委托给向量块检索器，并把输出打上自己的 retriever_method 供报告聚合",
         [("arch-layers", "rc 检索器、向量块检索器与搜索 API 的分层",
           "让读者看到 rc 只做委托与打标、真正检索在 vector_chunk_retriever，从而理解同类检索器可以共享实现"),
          ("state-diff", "委托前后 RetrieverOutput 的 retriever_method",
           "让读者看到成功后改写 retriever_method、异常时构造带 err_msg 的输出，从而理解报告能区分失败来源"),
          ("flow-chart", "异常时返回错误输出的分支",
           "让读者看到 except 记日志并构造 RetrieverOutput，从而理解单个检索器失败不会拖垮整批")]),

        ("KAGRetrieverOutputMerger 的 RRF 与归一化",
         "多路检索结果按 rrf 或 min-max 归一化后按 chunk_id 累加分数，图和块分别合并成单一输出",
         [("flow-chart", "merge_method 选择归一化函数的分支",
           "让读者看到 weightd 走 min_max_normalize、其余走 rrf_normalize，从而理解配置字符串决定融合语义"),
          ("state-diff", "归一化前后 chunk.score 的尺度",
           "让读者看到 rrf 用 1/(idx+1)、min-max 把分数压到 0..1，从而理解跨检索器的分数才可比"),
          ("tree-ops", "chunk_merge 按 id 累加再排序的路径",
           "让读者看到 merged 以 chunk_id 聚合分数、chunk_map 保留首份正文，从而理解同一块被多路命中时只留一份内容"),
          ("graph-relate", "多路 graphs 合并到单一 KgGraph",
           "让读者看到 invoke 对每个 output.graphs 调 merge_kg_graph，从而理解图证据不会随路数翻倍")]),

        ("图 API 与搜索 API 的抽象层",
         "图读写、向量检索与文本检索都通过抽象接口调用，具体实现按配置注入，便于替换后端",
         [("arch-layers", "GraphApiABC/SearchApiABC 与实现的依赖",
           "让读者看到 entity_linking 与 ppr 都只持有接口实例，从而理解换存储实现不改检索算法"),
          ("matrix-grid", "图操作与搜索操作的能力对照",
           "让读者看到写图、查属性、算 PageRank 在图侧，向量与文本召回在搜索侧，从而理解职责边界清晰"),
          ("flow-chart", "未注入实现时 from_config 取值",
           "让读者看到 code 里用默认 open_spg 实现兜底，从而理解配置文件缺省仍能构造组件")]),
    ]),

    ("F 查询编排与服务", [
        ("KAGFlow 的 DAG 构建与逐层执行",
         "flow 字符串被解析成有向无环图，执行时每次取前驱已完成的一层并发跑，前驱带 break 标志就短路后继",
         [("graph-relate", "flow_str 分号分段与箭头展开成边",
           "让读者看到 parse_flow 按 ';' 分路径、按 '->' 连边，从而理解一条 flow_str 能描述多条并行分支"),
          ("step-machine", "拓扑序→当前层→提交→移除的推进",
           "让读者看到 current_level 只取前驱都不在 remaining_nodes 的节点，从而理解同一层内不存在隐式依赖"),
          ("flow-chart", "前驱 is_break 且后继是 KagLogicalFormComponent 的分支",
           "让读者看到后继直接继承 result 并置 break_flag，从而理解提前得到答案时不再跑后续检索"),
          ("state-diff", "执行前后 node_task_map 的结果变化",
           "让读者看到每个 future 完成后写回 result 并从 remaining_nodes 移除，从而理解同层节点互不覆盖")]),

        ("KagMerger 的加权归一化与摘要",
         "上游各组件的 chunk 分数先各自归一化再按 alpha 融合，取 top_k 后若无块则用图的 SPO 生成摘要",
         [("array-segments", "多组件 chunk_scores 的拼接",
           "让读者看到每个组件的 chunk 先转成 id→score 字典，从而理解融合粒度是块 id 而不是组件顺序"),
          ("step-machine", "weightd_merge→排序→截断→摘要的推进",
           "让读者看到 merged_docs 逐轮与下一组件融合、最后按 top_k 截断，从而理解组件越多不会让结果数越界"),
          ("state-diff", "有块与无块时的 formatted_docs 来源",
           "让读者看到 formatted_docs 为空时改用 get_all_spo 的字符串，从而理解没检索到文本仍能给出图证据摘要"),
          ("flow-chart", "summary 已存在时跳过生成的分支",
           "让读者看到 get_fl_node_result().summary 非空就不调用模型，从而理解重试不会重复花钱")]),

        ("KAGHybridRetrievalExecutor 的优先级分组",
         "执行器按 retriever.priority 分组，组内并发、组间串行，任一组拿到图/块/文档即提前结束并可选摘要；这是 KAG 的混合检索编排",
         [("collection-state", "priority_groups 的分组快照",
           "让读者看到未声明 priority 的检索器默认落到 1，从而理解缺省配置仍 participates in 第一轮"),
          ("step-machine", "分组→组内并发→融合→判定 break 的推进",
           "让读者看到 sorted_priorities 从小到大逐组执行，从而理解高优先级组的结果能挡住低优先级组"),
          ("flow-chart", "有 SPO/chunks/docs 时 break 的判定",
           "让读者看到只要 merged 输出含任一证据就退出循环，从而理解不需要跑完全部检索器"),
          ("state-diff", "with_llm_select 开关前后的上下文集合",
           "让读者看到 context_select 失败回退到前 10 个块，从而理解模型抽上下文失败不会让摘要无输入")]),

        ("KAGStaticPlanner 的改写与终结判定",
         "规划器用模型生成任务列表，遇到 {{n.output}} 占位符时把父任务结果喂给改写提示，并对无效答案做终结判定",
         [("graph-relate", "父任务 id 到 query/output 的映射",
           "让读者看到 format_context 用 parent_task.id 作键，从而理解占位符能精确指到某个前驱结果"),
          ("flow-chart", "check_require_rewrite 命中占位符的分支",
           "让读者看到正则匹配双花括号包裹的数字点 output 命中才触发 query_rewrite，从而理解普通问题不会多花一次模型调用"),
          ("state-diff", "改写前后 task.arguments 的内容",
           "让读者看到改写把 context 一起送进 rewrite_prompt，从而理解后续任务拿到的是已解析的具体问题而不是模板"),
          ("matrix-grid", "finish_judger 的 Yes/No 判定格",
           "让读者看到回答含无效语义时返回 False、其余返回 True 的二值出口，从而理解迭代规划不会把「我不知道」当最终答案")]),

        ("do_qa_pipeline 的知识库与检索器装配",
         "一次问答先按 kb_project_ids 找到配置，再为每个 index_list 构造 IndexManager 生成检索器配置，最后选自定义或默认管线",
         [("flow-chart", "use_pipeline 决定只用 chunk_index 的分叉",
           "让读者看到 default_pipeline 把 index_list 强制改成 chunk_index，从而理解简化模式不会偷偷跑图检索"),
          ("step-machine", "kb→index_manager→retriever_configs→pipeline 的推进",
           "让读者看到 build_retriever_config 把 llm 与向量配置分别注入，从而理解每个检索器拿到的是自己知识库的模型"),
          ("graph-relate", "kb_project_id 与 task_id 拼接的关联",
           "让读者看到 kb_task_project_id = f\"{task_id}_{kb_project_id}\"，从而理解多知识库配置互不覆盖"),
          ("state-diff", "自检命中与未命中时的管线选择",
           "让读者看到 self_cognition 返回真值就直接当答案，从而理解元问题不会进入正常检索链")]),

        ("报告器与结构化统计",
         "执行器把每个检索器的开始/结束、块数与 digest 写成 reporter 报告行，runner 把节点数/边数/子图数写进检查点",
         [("sequence-diagram", "检索器开始→子结果→报告行的往返",
           "让读者看到 report_content 与 add_report_line 分别记录开始和结束，从而理解前端能按 tag 对齐时间线"),
          ("struct-layout", "graph_stat 统计字段",
           "让读者看到 num_nodes/num_edges/num_subgraphs 三个整数一起写 ckpt，从而理解图表渲染只需读检查点"),
          ("matrix-grid", "digest 成功与失败的描述格",
           "让读者看到 kag_merger_digest 与 _failed 后缀区分有块无块，从而理解运维能按描述过滤失败任务")]),

        ("MCP 工具服务器与异步任务",
         "服务层把问答暴露为接口，异步任务管理器跟踪长任务状态，MCP 工具把外部能力挂到执行器",
         [("arch-layers", "server→solver→pipeline→executor 的层次",
           "让读者看到 KagMcpServer 暴露 qa-pipeline/kb-retrieve 工具、main_server.py 只做 HTTP 路由、真正逻辑在 do_qa_pipeline，从而理解接口层不承载业务状态"),
          ("step-machine", "任务入队→running→completed→TTL 过期的推进",
           "让读者看到 AsyncTaskManager 把结果放进 TTLCache、worker 先写 running 再执行并改 completed，从而理解长问答的状态查询与结果淘汰走同一 cache"),
          ("graph-relate", "McpExecutor 到 MCPClient 的调用指向",
           "让读者看到 executor 先 download_data 再持有 MCPClient、client 用 stdio_client 连外部工具，从而理解工具实现替换不影响规划器")]),
    ]),

    ("G 图存储与索引族", [
        ("MemoryGraph 的单例与检查点加载",
         "进程内图按 ckpt_dir 单例复用，优先读图快照，否则从检查点逐节点逐边重建并按 chunk 标签分集合",
         [("arch-layers", "namespace/ckpt_dir/vectorizer 与后端图的分层",
           "让读者看到 __new__ 以 ckpt_dir 为键缓存实例并加 _lock，从而理解同目录的并发调用不会建两张图"),
          ("step-machine", "读快照→遍历节点→遍历边→补属性的推进",
           "让读者看到 from_ckpt 先扫一遍键建 name2id、再扫一遍键建边，从而理解两端节点缺失的边会被跳过"),
          ("state-diff", "有图文件与无图文件时的初始化差异",
           "让读者看到有快照走 ig.Graph.Read、无快照走空图加 diskcache 加载，从而理解冷启动与热启动路径分开"),
          ("collection-state", "chunk_ids 与 entity_ids 的集合划分",
           "让读者看到 label 等于 namespace.CHUNK_TYPE 才进 chunk_ids，从而理解传播起点可以只选实体")]),

        ("索引族与检索器配置生成",
         "不同 IndexManager 注册自己的名字、成本、适用场景，并为同一索引产出抽取器与多个检索器的配置",
         [("graph-relate", "KAGIndexManager 与各索引实现的注册指向",
           "让读者看到 atomic_query_index/chunk_index 各自注册并覆写 build_*_config，从而理解新增索引不改问答主流程"),
          ("struct-layout", "get_meta 返回的字段布局",
           "让读者看到 meta 同时带 extractor/retriever 配置与 index_cost/retrieval_method，从而理解前端能展示选型依据"),
          ("array-segments", "一个索引的多检索器配置段",
           "让读者看到 AtomicIndexManager 返回原子问/向量/文本三段检索器配置，从而理解融合发生在更上层"),
          ("matrix-grid", "索引类型与抽取器类型的对照格",
           "让读者看到 atomic_query_index 配 atomic_query_extractor、chunk_index 配 naive_rag_extractor，从而理解索引与构图入口成对")]),

        ("子图与检索结果的数据模型",
         "SubGraph 承载节点和边，RetrieverOutput 汇聚 chunks/graphs/docs/summary，ChunkData 带分数与来源",
         [("struct-layout", "SubGraph 的 nodes/edges/id 字段",
           "让读者看到 add_node/add_edge 以 s_id/p/o_id 五元组落边，从而理解图库写入只需 to_dict"),
          ("state-diff", "RetrieverOutput 合并前后的字段",
           "让读者看到 merger 只覆盖 chunks/graphs 而保留 retriever_method，从而理解报告仍能追溯融合器"),
          ("graph-relate", "ChunkData 到 chunk_id 与 graph 节点的双向引用",
           "让读者看到 ppr 用 biz_id 取节点属性并把 chunk_id 写回，从而理解块正文与图节点可以互查"),
          ("flow-chart", "BuilderComponentData 拆包与透传 hash_key 的分支",
           "让读者看到 writer 根据 inherit_input_key 决定输出键，从而理解检查点键能在链上继承")]),

        ("服务配置与占位符解析",
         "管线 yaml 中以 {placeholder} 引用模型配置，加载时按名字查并给 llm/vectorizer 关掉 enable_check",
         [("struct-layout", "占位符字符串与替换映射",
           "让读者看到 get_all_placeholders 递归收集花括号项、replace_placeholders 逐层回填，从而理解嵌套配置也能替换"),
          ("flow-chart", "placeholder 找不到时的兜底键",
           "让读者看到名字含 llm 或 vectorizer 会退到同名配置，从而理解精简配置不必重复写每个模型"),
          ("state-diff", "开启与关闭 enable_check 的行为差异",
           "让读者看到替换时强制 enable_check=False，从而理解管线内部模型不再触发外挂检查"),
          ("matrix-grid", "自定义管线与默认管线选择的格",
           "让读者看到 qa_config 里存在同名 use_pipeline 就用它，否则回退 solver_pipeline，从而理解项目能覆盖缺省行为")]),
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
