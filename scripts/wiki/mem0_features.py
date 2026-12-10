# -*- coding: utf-8 -*-
"""mem0 的特性清单与图规划（wiki v2，阶段 A）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，但条目零复用：
可迁移的只有三条颗粒度判据与 17 类骨架。** mem0 不是数据库引擎，也不是
向量索引实现，而是一个「LLM 驱动的记忆层」：把对话交给语言模型抽取事实，
把事实连同向量、BM25 词形、MD5 摘要与实体链接一起写进可插拔的向量后端，
检索时把语义分、关键词分与实体加权分融合，再交给可选的 reranker 重排。
卡点集中在分阶段写入流水线的八次状态跃迁、三路打分的归一化与门控、
实体候选的冲突消解、作用域身份的防篡改、以及本地 SQLite 历史与通知限流。

源码锚点（实测自 D:\\opensource-repos\\ai-agent\\mem0，canonical；mem0-main
经 Task 1 判定为字节级相同快照，是 alias，不单独盘）：
  mem0/memory/main.py                3,916 行 —— Memory / AsyncMemory 全部入口，
                                       add 的 Phase 0–8、search 的九步打分、CRUD
  mem0/memory/notices.py             1,646 行 —— 远程通知配置、配额限流、首次运行提示
  mem0/memory/storage.py               347 行 —— SQLiteManager 历史表/消息表与迁移
  mem0/memory/telemetry.py             231 行 —— PostHog 采样与事件脱敏
  mem0/memory/utils.py                 284 行 —— JSON 提取、消息解析、代码块剥离
  mem0/utils/entity_extraction.py     772 行 —— spaCy 实体候选生成与冲突消解
  mem0/utils/scoring.py               139 行 —— BM25 sigmoid 归一与加法式打分
  mem0/utils/factory.py               280 行 —— 四类 provider 工厂与配置转换
  mem0/utils/lemmatization.py          41 行 —— BM25 词形还原
  mem0/vector_stores/base.py          104 行 —— 向量后端抽象契约
  mem0/vector_stores/qdrant.py        650 行 —— 稀疏向量、批量查询、BM25 编码器
  mem0/vector_stores/faiss.py         524 行 —— 本地文件型向量后端适配
  mem0/configs/base.py                 81 行 —— MemoryConfig / MemoryItem
  mem0/configs/prompts.py           1,035 行 —— 加法式抽取提示词与日期解析
  mem0/client/main.py               2,312 行 —— MemoryClient / AsyncMemoryClient
  server/main.py                      560+ 行 —— REST 路由、鉴权、配置热更新
  全仓实测 503 文件 / 123,516 行；repo_scale.py --show mem0 判 T2-中档。
  本清单 58 条（区间 42–72），深页 15 条。

**README 声明与源码实测的出入（写在前面，免得照 README 编条目）**：
  - README 宣传「Temporal Reasoning」「graph memory」是**托管平台**的能力；
    OSS SDK 的 Memory/AsyncMemory 里没有任何 graph_store 调用，只保留
    entity_store 通过 linked_memory_ids 建立的记忆关联网络，以及把 Neptune
    图数据库当作一种向量后端适配器。因此清单里不写「图遍历」这种不存在的
    卡点，只写真实存在的实体链接与 Neptune 适配器。
  - README 说 `search` 支持时间参数 `reference_date` / `timestamp`；源码实际
    是 `get_temporal_feature_error_message(...)` 直接抛错，decay 参数同理。
    这两条按「OSS 拒绝路径」成页，不按「已实现特性」成页。
  - README 说 hybrid 是 semantic + BM25 + entity 三路；源码 `_search_vector_store`
    实际先过取 internal_limit = max(limit*4, 60)，再按 max_possible 动态归一。

**与向量/数据库前序项目的对照**：
  - mem0 **不实现** HNSW、IVF、LSM、B+ 树、WAL、freelist、COW 等索引或存储
    算法；它把 qdrant / faiss / pgvector / elasticsearch 等当作黑盒后端，通过
    VectorStoreBase 的九方法契约接入。防串词表据此禁用这些算法词。
  - BM25 / sigmoid / 词形还原不是「向量项目专属词」：mem0 自己实现了
    `lemmatize_for_bm25` 与 `normalize_bm25`，所以它们出现在 CORE 表里，不禁用。
  - SQLite 只承担历史与最近消息持久化，不参与记忆向量的存储；不要把它写成
    「嵌入式数据库引擎」。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "V3 分阶段批量写入流水线",
    "混合检索的三路打分融合",
    "实体候选的生成与冲突消解",
    "实体存储的精确匹配与语义去重",
    "作用域身份的构建与防篡改",
    "元数据过滤算子的翻译与逻辑组合",
    "过期记忆的隐藏与 show_expired",
    "更新的原地重写与身份不可变",
    "删除的实体清理与历史补偿",
    "向量后端工厂与配置契约",
    "Qdrant 后端的稀疏向量与批量查询",
    "同步与异步双实现的对称维护",
    "MemoryClient 的请求组装与参数归一",
    "REST 服务的鉴权与配置热更新",
    "history 表的迁移与批量写入",
    "通知系统的远程配置与配额限流",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 记忆写入与抽取流水线", [
        ("V3 分阶段批量写入流水线",
          "开发者一次 add 一批对话（infer=True 时由 LLM 抽事实，infer=False 时原文直存），系统按八个阶段去重、写后端、回历史；任何阶段失败都不会把未确认的记忆报成成功",
         [("step-machine", "Phase 0 到 Phase 8 的字段推进",
           "让读者看到每一阶段只改一类字段、Phase 6 写入前 records 还是内存对象，从而理解失败时为什么能整体回滚到只存消息"),
          ("sequence-diagram", "Memory.add 到 LLM、向量后端与 SQLite 的往返",
           "让读者看到 LLM 只调用一次、向量 insert 与 history 写入分两段，从而理解为什么抽取失败和写入失败要走不同的错误出口"),
          ("timeline-gantt", "批量嵌入、批内去重与批量落盘的时间重叠",
           "让读者看到 Phase 3 的批嵌入压在 Phase 4 的 CPU 处理之前，从而理解为什么单条降级不会拖垮整批"),
          ("flow-chart", "抽取为空、插入全败与部分成功的三条出口",
           "让读者看到只有 persisted_records 才进历史与返回值，从而理解向量后端拒绝的记录为什么不会出现在结果里")]),

        ("上下文收集与最近消息窗口",
         "抽取前系统先按 session_scope 取最近十条消息，让「他也喜欢咖啡」这种指代能被正确补全",
         [("collection-state", "session_scope 键与 messages 表的当前窗口",
           "让读者看到 Escaped 后的 user=…&agent=… 串作为分区键，从而理解不同会话的最近消息为什么不会串台"),
          ("trace-path", "从 filters 到 _build_session_scope 再到 get_last_messages 的路径",
           "让读者看到排序键是 user_id / agent_id / run_id 的固定顺序，从而理解同一组身份换写法仍命中同一窗口"),
          ("flow-chart", "parse_messages 处理空消息与系统角色的分叉",
           "让读者看到 system 消息在写路径被跳过、在提示词里单独成段，从而理解角色过滤发生在哪一层")]),

        ("已有记忆检索与 UUID 反幻觉映射",
         "抽取前先按同一身份取十条旧记忆，把它们编号成 0/1/2 喂给 LLM，避免模型直接吐出伪造的 UUID",
         [("graph-relate", "真实记忆 id 与提示词序号的一一映射",
           "让读者看到 uuid_mapping 把字符串序号指向真实 mem.id，从而理解 LLM 只输出小整数为什么更安全"),
          ("state-diff", "映射前后的记忆表示差异",
           "让读者看到旧记忆从带 UUID 的对象变成 {id: '0', text: …}，从而理解反幻觉不是校验而是换输入形态"),
          ("step-machine", "检索旧记忆、编号、拼提示词的推进",
           "让读者看到 top_k=10 固定、search 用的是 add 而非 search 动作，从而理解这一步和正式检索的语义不同")]),

        ("加法式抽取提示词与 agent 语境后缀",
         "用户可以用自定义提示词改抽取口径；当只有 agent_id 时系统自动追加一段「站在助手视角」的后缀",
         [("struct-layout", "ADDITIVE_EXTRACTION_PROMPT 的规则段落排布",
            "让读者看到提示词规定只做 ADD、新记忆靠 linked_memory_ids 挂回旧 UUID，从而理解解析端为什么只按 memory 键取数组"),
          ("array-segments", "提示词里 existing / history / new 三段的拼接顺序",
           "让读者看到日期解析、摘要与对话历史各占一段，从而理解截断只作用在长历史上"),
          ("matrix-grid", "user 视角与 agent 视角 × 有无 assistant 消息的四种组合",
           "让读者看到只有 agent_id 且有 assistant 消息才追加后缀，从而理解视角切换不是按角色猜而是按身份判")]),

        ("LLM 响应解析与错误提升",
         "模型返回带代码块或尾随逗号时仍能解析；模型本身 429 或超时则抛 LLMError，不再静默返回空列表",
         [("flow-chart", "remove_code_blocks、json.loads 与 extract_json 的三级分叉",
           "让读者看到 strict=False 失败后才走 extract_json，从而理解容错不是吞掉所有异常"),
          ("state-diff", "静默返回空与抛 LLMError 的调用方表现",
           "让读者看到异常从 catch-all 里被重新抛出，从而理解调用方终于能区分「没抽到」和「模型不可用」"),
          ("sequence-diagram", "generate_response 失败到调用方重试的往返",
           "让读者看到错误带着原始异常链上抛，从而理解 provider 级 fallback 该在哪一层做")]),

        ("批量向量化与逐条降级",
         "一批事实一次 embed_batch 拿向量；后端不支持批插时自动退化为逐条插入，只保留真正成功的记录",
         [("flow-chart", "embed_batch 成功与逐条 embed 降级的两条路径",
           "让读者看到降级的每条都单独记 warning，从而理解一条坏文本不会抹掉整批向量"),
          ("collection-state", "vectors / ids / payloads 三个平行数组的此刻内容",
           "让读者看到三个数组按 records 顺序对齐，从而理解 zip 出来的映射为什么不会错位"),
          ("timeline-gantt", "批插入失败后逐条重试的时间展开",
           "让读者看到逐条重试只发生在批插抛异常之后，从而理解正常路径没有 N 次往返")]),

        ("MD5 去重与批内合并",
         "同一段事实若已在库里、或本批里出现过，就只写一次；摘要存放在 payload.hash 字段里供下次比对",
         [("struct-layout", "payload 里 hash 与 text_lemmatized 的相邻字段",
           "让读者看到 hash 是 md5 十六进制串、lemmatized 另存一段，从而理解去重和 BM25 用的是两份不同派生数据"),
          ("matrix-grid", "库里已存在 × 批内已出现的四种去重格",
           "让读者看到两道检查都命中才跳过，从而理解重复文本不会被写两遍"),
          ("step-machine", "计算 hash、查 existing_hashes、写 seen_hashes 的推进",
           "让读者看到批内哈希先查后写，从而理解同批相邻重复也能被挡住")]),

        ("写入后历史、实体与消息落盘",
         "确认写入的记录才进 history 表、才参与实体链接；原始对话无论抽取是否为空都按会话保存",
         [("arch-layers", "向量后端、SQLite 历史与实体存储三层依赖",
           "让读者看到实体链接失败只记 warning，从而理解它不会把已成功的 ADD 变成失败"),
          ("sequence-diagram", "batch_add_history 到 extract_entities_batch 的调用顺序",
           "让读者看到历史先写、实体后挂，从而理解历史里查得到但实体还没挂上的短暂窗口"),
          ("state-diff", "写入前后 persisted_records 与 messages 表的变化",
           "让读者看到消息表按 session_scope 淘汰到最近十条，从而理解历史与上下文是两套保留策略")]),
    ]),

    ("B 检索与排序", [
        ("混合检索的三路打分融合",
         "开发者一次 search 同时拿到语义相似、BM25 关键词与实体关联三种信号，最终分数按启用的信号数动态归一",
         [("arch-layers", "向量搜索、关键词搜索与实体搜索的分层汇入",
           "让读者看到三路各自产出字典再交给 score_and_rank，从而理解融合发生在后端之上而不是后端内部"),
          ("step-machine", "预处理、嵌入、语义、关键词、实体、打分、格式化的九步",
           "让读者看到每一步只产出一种中间数据，从而理解为什么 explain 能逐项还原分数来源"),
          ("state-diff", "raw_combined 与 combined 的除法前后对比",
           "让读者看到分母从 1.0 随启用信号涨到 2.5，从而理解三路全开时单路高分会被稀释"),
          ("curve-plot", "分母变化对最终分数的压缩曲线",
           "让读者看到启用 BM25 后同一语义分被压低，从而理解阈值门控为什么要放在融合之前")]),

        ("语义检索的过取与门槛",
         "系统先取 limit 四倍且至少六十条候选，再按 threshold 过滤，避免高分候选被前 k 截断",
         [("space-scale", "top_k 与 internal_limit 的取数比例",
           "让读者看到内部池始终不小于六十，从而理解小 top_k 查询也能拿到稳定的融合候选"),
          ("flow-chart", "threshold 门控在融合前还是后的分叉",
           "让读者看到低于阈值的语义分直接跳过、即使关键词分很高也救不回来，从而理解门槛的语义是「语义相关」"),
          ("curve-plot", "threshold 上调对召回与精确率的两条曲线",
           "让读者看到阈值越高候选越少但噪声越低，从而理解默认 0.1 是宽松起点")]),

        ("BM25 词形还原与 sigmoid 归一",
         "关键词侧先把 attending/attends 还原成 attend 再搜，命中分再压到 0–1，和语义分同量纲",
         [("step-machine", "lemmatize_for_bm25 到 normalize_bm25 的处理链",
           "让读者看到 stop 词与标点先被剔除，从而理解关键词索引为什么不会因为冠词而膨胀"),
          ("struct-layout", "sigmoid 公式里 midpoint 与 steepness 的位置",
           "让读者看到 raw_score 先减中点再乘陡度，从而理解高分词为什么被平滑而不是截断"),
          ("array-segments", "词形还原输出里 lemma 与原 -ing 形式的并列",
           "让读者看到 meeting 既存 lemma 又存原词，从而理解名词与动词歧义不会被词形还原抹掉")]),

        ("查询长度自适应的 BM25 参数",
         "短查询用低中点、长查询用高中点，避免长句天然累积高分把短句挤掉",
         [("curve-plot", "查询词数跨档时中点从 5.0 跳到 12.0 的阶梯",
           "让读者看到分档点是 3/6/9/15，从而理解长查询不是连续调参而是分段常量"),
          ("matrix-grid", "词数档位 × steepness 的取值表",
           "让读者看到陡度只在短查询档变化，从而理解长查询靠抬中点而不是靠锐化"),
          ("flow-chart", "get_bm25_params 按 num_terms 选档的分支",
           "让读者看到 lemmatized 参数可直接传入避免二次还原，从而理解调用方已经算过一次就不再重复")]),

        ("实体加权的并行搜索与权重衰减",
         "查询里抽出的实体先在实体库里找，命中的记忆按相似度加分；被很多记忆引用的实体权重会被摊薄",
         [("sequence-diagram", "最多八个实体在四线程池里的并发查询",
           "让读者看到每个 future 独立返回再合并，从而理解一个实体失败不会拖垮整次 boost"),
          ("curve-plot", "linked_memory_ids 数量对 memory_count_weight 的衰减",
           "让读者看到分母是 1 + 0.001*(n-1)^2，从而理解热门实体为什么不会让所有记忆都暴涨"),
          ("collection-state", "memory_boosts 字典里逐记忆取最大值的收拢",
           "让读者看到同一记忆被多个实体命中只留最高分，从而理解加权不是累加")]),

        ("打分分解与 explain 输出",
         "开启 explain 后每条结果附带 semantic_score、bm25_score、entity_boost 与分母，方便排查排序异常",
         [("struct-layout", "score_details 里七个字段的排布",
           "让读者看到 raw_score 与 final_score 同时保留，从而理解线上排序问题能离线复算"),
          ("state-diff", "普通结果与 explain 结果的字段差异",
           "让读者看到只多一个 score_details 键，从而理解 explain 不改变排序本身"),
          ("matrix-grid", "启用信号组合与分母的四格对照",
           "让读者看到语义单独是 1.0、三路全开是 2.5，从而理解分母不是拍脑袋常数")]),

        ("reranker 的二次排序与降级",
         "配置 reranker 后，向量融合的 top_k 会被模型重排；模型报错时退回原顺序而不是让搜索失败",
         [("flow-chart", "rerank 开关、reranker 存在与异常的三道分支",
           "让读者看到异常只记 warning 并保留 original_memories，从而理解重排是增强不是必经路径"),
          ("step-machine", "融合结果到 rerank 再到返回值的推进",
           "让读者看到重排发生在搜索计时之后，从而理解慢查询提示统计的是检索而不是重排"),
          ("sequence-diagram", "search 到 reranker.rerank 的往返",
           "让读者看到 reranker 只拿到 query 与候选列表，从而理解它不知道 filters 与阈值")]),

        ("过期记忆的隐藏与 show_expired",
         "带 expiration_date 的记忆到期后默认从搜索与列表里消失，显式开关才能重新看到",
         [("state-diff", "到期前后 _payload_is_expired 判定与结果可见性",
           "让读者看到比较用的是 UTC 当天日期，从而理解跨时区调用在同一天边界可能不同"),
          ("timeline-gantt", "写入、到期、被过滤三条时间线",
           "让读者看到过期是读取时判定而非后台删除，从而理解数据仍在后端里"),
          ("matrix-grid", "show_expired × 是否过期的四格可见性",
           "让读者看到只有过期且不开开关才隐藏，从而理解历史记录不会因过期而丢")]),
    ]),

    ("C 实体抽取与实体存储", [
        ("实体候选的生成与冲突消解",
         "同一段文本里的专名、引号词、技术标识符与名词短语会生成多个候选，重叠的按优先级只留一个",
         [("step-machine", "NER、标识符、专名、引号、短语五类候选依次入队",
           "让读者看到每类候选带 source 与 priority，从而理解冲突时不是按出现顺序随便留"),
          ("matrix-grid", "候选类型 × 接受/拒绝标签的判定格",
           "让读者看到 DATE / TIME / CARDINAL 被显式拒绝，从而理解时间数字为什么不会变成实体"),
          ("collection-state", "_resolve_candidates 前的候选堆与重叠标记",
           "让读者看到区间重叠的候选先两两比对，从而理解长短语不会和它的子串同时入选"),
          ("flow-chart", "spaCy 不可用时的空列表出口",
           "让读者看到缺模型不抛异常只返回空，从而理解实体增强是可降级能力")]),

        ("spaCy NER 标签的接受与拒绝",
         "人名、组织、地点等标签会进实体库，日期、金额、百分比等被挡在外面",
         [("matrix-grid", "接受标签集与拒绝标签集的两栏对照",
           "让读者看到 ORG 在左、MONEY 在右，从而理解「苹果公司」和「苹果 5 元」待遇不同"),
          ("graph-relate", "标签到 _add_ner_candidates 的调用关系",
           "让读者看到标签过滤发生在候选生成之前，从而理解不需要在下游再做一遍判断"),
          ("struct-layout", "_EntityCandidate 里 confidence 与 priority 的字段",
           "让读者看到两个字段分开存，从而理解置信度与来源优先级可以独立调")]),

        ("通用词与修饰语的过滤规则",
         "user、memory 这类泛称和 solo、first 这类情境修饰语不会单独成为实体；形容词太泛的复合词也会被剥掉",
         [("collection-state", "_GENERIC_HEADS 与 _GENERIC_SINGLE_ENTITY_TERMS 两个集合",
           "让读者看到泛称按词表而非词性过滤，从而理解为什么不能只靠 spaCy 的 PROPN 标签"),
          ("flow-chart", "_strip_generic_ending 与 _lemmatize_compound 的先后",
           "让读者看到先剥尾词再还原词形，从而理解「cool team approach」不会被截成无意义短语"),
          ("state-diff", "过滤前后的候选文本对照",
           "让读者看到只剩有信息量的中心词，从而理解实体库不会被通用词灌满")]),

        ("实体存储的精确匹配与语义去重",
         "同一实体文本先按规范化字符串精确找，找不到再用向量相似度 0.95 兜底，命中就往 linked_memory_ids 追加",
         [("sequence-diagram", "list、search 与 insert 三条后端口令的往返",
           "让读者看到精确匹配走 list、语义匹配才走 search，从而理解常见路径省掉一次向量查询"),
          ("state-diff", "命中前后 linked_memory_ids 数组的变化",
           "让读者看到只有新 memory_id 被追加、其他 payload 不动，从而理解同一实体不会重复建行"),
          ("graph-relate", "实体记录、记忆 id 与会话过滤条件的指向",
           "让读者看到 search_filters 只取三个身份字段，从而理解 actor 不会串进实体归属"),
          ("flow-chart", "精确命中、语义命中与都不命中的三路",
           "让读者看到 0.95 是语义兜底的硬门槛，从而理解相近但不同的实体不会被硬合并")]),

        ("linked_memory_ids 的多对多关联",
         "一个实体可以挂多条记忆，一条记忆也可以挂多个实体；删除记忆时从各实体里把这条 id 摘掉",
         [("graph-relate", "实体节点与记忆节点的多对多连边",
           "让读者看到连边存在实体 payload 的数组里而不是独立表，从而理解为什么没有外键约束"),
          ("collection-state", "单个实体 payload 里的 linked_memory_ids 列表",
           "让读者看到列表是已排序的 id 集合，从而理解批量合并时可以用集合并集"),
          ("tree-ops", "从记忆 id 反查实体再摘边的路径",
           "让读者看到遍历的是实体库的全量 list，从而理解实体很多时这一步成本会上升")]),

        ("批内实体全局去重与批量嵌入",
         "一批记忆抽出的实体先按规范化文本合并，再一次 embed_batch，最后一批搜、一批插",
         [("step-machine", "global_entities 收集、批嵌入、批搜索、批插入的推进",
           "让读者看到嵌入失败的位置用 None 占位而不是丢键，从而理解后续对齐不会错位"),
          ("collection-state", "ordered_keys 与 entity_embeddings 的对齐关系",
           "让读者看到长度不一致时先截断再补 None，从而理解后端返回少向量也不会静默丢实体"),
          ("space-scale", "批内实体数与独立插入次数的对比",
           "让读者看到 N 条记忆的实体被压到一次 insert，从而理解批处理的收益来自去重而非并发")]),

        ("实体清理的失败隔离",
         "删除或更新记忆时实体清理会尽量做，但单条实体的失败只记 debug，主删除路径不会被拖垮",
         [("flow-chart", "实体删除、重新嵌入与更新三条子路径的异常捕获",
           "让读者看到每层异常都被就地吞掉，从而理解失败不会冒泡到调用方"),
          ("state-diff", "清理前后实体 payload 与向量后端的状态",
           "让读者看到列表变空才删行、否则重新 embed 后更新，从而理解空壳实体不会长期残留"),
          ("layer-graph", "主删除路径与实体清理的分层",
           "让读者看到清理挂在 _delete_memory 尾部而非入口，从而理解向量记录已经先删掉")]),
    ]),

    ("D 作用域身份与过滤", [
        ("作用域身份的构建与防篡改",
         "用户、agent、run 三个身份至少一个；调用方塞在 metadata 里的身份键会被丢掉，不能靠传参把记忆写进别人的作用域",
         [("struct-layout", "_IDENTITY_KEYS 与 ENTITY_PARAMS 两个集合的差集",
           "让读者看到 actor_id 只在查询时接受、写入时也从 metadata 剥离，从而理解 actor 不能成为存储身份"),
          ("flow-chart", "_build_filters_and_metadata 里三条身份的校验分叉",
           "让读者看到三个 id 都空时抛 VALIDATION_001，从而理解作用域不是可选项"),
          ("state-diff", "传入 metadata 与落库 base_metadata_template 的差异",
           "让读者看到身份键被重新按参数钉上、其余自由字段保留，从而理解调用方无法越权扩展作用域"),
          ("matrix-grid", "顶层参数 × filters × metadata 三种传法的接受与拒绝",
           "让读者看到 add 收顶层身份而 search/get_all 只认 filters，从而理解参数形态为何不统一")]),

        ("实体 ID 的规范化与空白拒绝",
         "整数 id 会被转成字符串、首尾空格被裁掉，空串或含内部空格的 id 直接拒绝，避免同一身份写出多种键",
         [("step-machine", "强制转 str、strip、空串检查、内部空格检查的推进",
           "让读者看到每一步只改一处，从而理解错误码能精确指出是哪类非法输入"),
          ("flow-chart", "_validate_and_trim_entity_id 的四条出口",
           "让读者看到合法路径才返回 trimmed，从而理解数据库里不会存带空格的 id"),
          ("state-diff", "调用前整数 id 与调用后字符串 id 的类型变化",
           "让读者看到统一在一个校验点完成，从而理解 add/search/delete_all 不会再各自崩在 .strip()")]),

        ("元数据过滤算子的翻译与逻辑组合",
         "调用方可以写 eq/ne/in/gt 等比较、AND/OR/NOT 逻辑和通配符，系统把它翻译成向量后端能懂的过滤字典",
         [("struct-layout", "processed_filters 里 $or 与 $not 列表的排布",
           "让读者看到普通条件合并进根字典、逻辑条件另起数组，从而理解后端只需支持两层和与嵌套"),
          ("tree-ops", "AND、OR、NOT 嵌套条件的展开路径",
           "让读者看到 AND 深合并而 OR 各成一项，从而理解嵌套逻辑不会丢层级"),
          ("matrix-grid", "十一种操作符 × 是否触发高级处理的格",
           "让读者看到 _has_advanced_operators 才启动翻译，从而理解简单等值不付额外成本"),
          ("flow-chart", "不支持的操作符直接抛错的分叉",
           "让读者看到未知算子在翻译期失败而不是静默忽略，从而理解拼错的操作符不会变成空过滤")]),

        ("过期日期的隐藏与 show_expired",
         "带 expiration_date 的记忆到期后默认从搜索与列表里消失，显式开关才能重新看到",
         [("state-diff", "到期前后 _payload_is_expired 判定与结果可见性",
           "让读者看到比较用的是 UTC 当天日期，从而理解跨时区调用在同一天边界可能不同"),
          ("timeline-gantt", "写入、到期、被过滤三条时间线",
           "让读者看到过期是读取时判定而非后台删除，从而理解数据仍在后端里"),
          ("matrix-grid", "show_expired × 是否过期的四格可见性",
           "让读者看到只有过期且不开开关才隐藏，从而理解历史记录不会因过期而丢")]),

        ("时间参数与衰减参数的拒绝路径",
         "OSS SDK 收到 timestamp、reference_date 或 decay 参数时直接抛说明性错误，不假装实现了平台的时间推理",
         [("flow-chart", "各入口对时间参数与 decay 参数的拒绝分支",
           "让读者看到错误文案区分 sync/async 与方法名，从而理解调用方能拿到可操作的提示"),
          ("state-diff", "平台调用与 OSS 调用在相同参数下的返回差异",
           "让读者看到 OSS 是抛错而非返回旧数据，从而理解不会误把无时间语义的结果当成时间推理"),
          ("collection-state", "通知配额里的 temporal/decay 提示计数器",
           "让读者看到提示按七天窗口限流，从而理解重复误用不会刷屏")]),

        ("遥测事件与身份脱敏",
         "每次 add/search 都上报事件，但身份 id 先做 md5、配置里的 api_key 等字段先置空，再送到 PostHog",
         [("struct-layout", "_RUNTIME_FIELDS 允许表与 _SENSITIVE_FIELDS_EXACT 拒绝表",
           "让读者看到 http_auth 被保留而 api_key 被清空，从而理解可序列化对象不会被误删"),
          ("step-machine", "process_telemetry_filters 到 capture_event 的推进",
           "让读者看到 keys 只保留字段名、值换成摘要，从而理解服务端能统计维度却看不到明文 id"),
          ("curve-plot", "采样率从 0.1 调到 1.0 时的事件量与隐私暴露曲线",
           "让读者看到采样率只影响条数不影响脱敏，从而理解调高采样不会泄露身份")]),
    ]),

    ("E 记忆生命周期", [
        ("按 ID 读取与字段提升",
         "get 把向量后端的 payload 拆成核心字段、提升字段与剩余 metadata，调用方不必知道哪些键存在 payload 里",
         [("struct-layout", "MemoryItem 核心字段与 promoted_payload_keys 的分界",
           "让读者看到 data/hash/created_at 进核心、身份键提升、其余进 metadata，从而理解返回结构稳定"),
          ("array-segments", "payload 里核心段、提升段与自由段的切分",
           "让读者看到切分靠键集合而不是位置，从而理解后端新增字段不会破坏解析"),
          ("state-diff", "后端原始 payload 与 get 返回字典的差异",
           "让读者看到没有 score 的 get 路径不输出分数，从而理解单条读取和搜索的返回形态不同")]),

        ("列表查询与输出上限",
         "get_all 按 filters 列记忆，先过取再按 output_limit 截断，默认还能看到隐藏的过期项开关",
         [("space-scale", "top_k、fetch_limit 与 output_limit 三者的关系",
           "让读者看到隐藏过期项时取 max(limit*4, 60)，从而理解过滤后仍能凑够 top_k 条"),
          ("flow-chart", "list 返回单层列表与嵌套列表的兼容分支",
           "让读者看到按首元素类型决定是否拆一层，从而理解不同后端的返回差异被吸收在适配层"),
          ("matrix-grid", "show_expired × 命中过期 × 是否计入上限的四格",
           "让读者看到跳过过期项不消耗 output_limit，从而理解返回值不会被提前截断")]),

        ("更新的原地重写与身份不可变",
         "update 改文本或元数据，向量与 hash 一起重算；身份键即使传进来也被忽略，保留原创建时间",
         [("state-diff", "更新前后 payload 的 hash、updated_at 与 created_at 对比",
           "让读者看到只有 updated_at 前进、created_at 沿用旧值，从而理解历史起点不会被改写"),
          ("step-machine", "取旧记录、算新向量、写后端、记历史、重挂实体的推进",
           "让读者看到 vector_store.update 返回 False 会抛错，从而理解写没写成功有明确信号"),
          ("graph-relate", "旧实体连边到新实体连边的迁移",
           "让读者看到文本变化才触发重挂，从而理解只改 metadata 不会重建实体")]),

        ("删除的实体清理与历史补偿",
         "delete 先取旧记录再删向量，写一条 is_deleted=1 的历史，并把这条记忆从各实体里摘掉",
         [("sequence-diagram", "get、delete、add_history 与实体清理的往返",
           "让读者看到历史先记 is_deleted 再清实体，从而理解审计轨迹始终完整"),
          ("state-diff", "删除前后向量后端、history 表与实体 payload 的三处变化",
           "让读者看到三处都改但只有向量记录真删，从而理解「删除」在 mem0 里是软删除加解引用"),
          ("flow-chart", "记忆不存在时的提前拒绝与实体清理的容错分叉",
           "让读者看到前置 get 为空直接抛错，从而理解不存在的 id 不会产生空历史")]),

        ("批量删除的重复批次保护",
         "delete_all 按身份循环列一百条删一批，遇到完全相同的批次就停，避免后端分页失效时空转",
         [("step-machine", "list、排序 id、逐条删、计数、再 list 的推进",
           "让读者看到每批 id 被排序成元组，从而理解比较的是内容身份而不是分页偏移"),
          ("collection-state", "seen_batches 集合与当前批次的比对",
           "让读者看到重复批次触发 warning 后退出，从而理解坏后端不会让循环永不结束"),
          ("curve-plot", "批大小从 100 提到 1000 时往返次数与单次负载的取舍",
           "让读者看到批越大往返越少但单次更重，从而理解常量 1000 是默认值不是最优值")]),

        ("reset 与资源释放",
         "reset 重建 SQLite 与向量集合并清实体库；close/上下文管理器负责释放连接，避免句柄泄漏",
         [("state-diff", "reset 前后 SQLite 表、向量集合与 entity_store 的状态",
           "让读者看到实体库只有初始化过才重置，从而理解惰性初始化不会制造无谓连接"),
          ("arch-layers", "Memory、SQLiteManager、VectorStoreFactory 与实体库的依赖",
           "让读者看到重置走工厂而不是直接改后端，从而理解不同 provider 的重置语义一致"),
          ("sequence-diagram", "上下文退出到 close 到连接关闭的往返",
           "让读者看到 __exit__ 返回 False 不吞异常，从而理解 with 块里的错误仍会外抛")]),
    ]),

    ("F 后端生态与配置", [
        ("向量后端工厂与配置契约",
         "换一个 provider 只改配置字典，工厂按名字加载类、把配置模型转成构造参数，调用方代码不动",
         [("arch-layers", "MemoryConfig、三类工厂与 VectorStoreBase 的依赖方向",
           "让读者看到 Memory 只认工厂和抽象基类，从而理解新增后端不需要改主流程"),
          ("step-machine", "provider 名到类路径到实例化的推进",
           "让读者看到 model_dump 先把 pydantic 配置摊平成字典，从而理解构造器收到的是普通 kwargs"),
          ("matrix-grid", "支持 provider × 是否支持 keyword_search 的对照格",
           "让读者看到不支持者被警告并降级为纯语义，从而理解混合检索不是所有后端的默认能力"),
          ("graph-relate", "provider_to_class 映射与配置类的对应",
           "让读者看到 LLM 工厂还做 config 类转换而向量工厂不做，从而理解两类配置的演化路径不同")]),

        ("向量后端抽象契约",
         "VectorStoreBase 用十个抽象方法钉住 insert/search/update/list 等语义，并规定分数必须越高越相似",
         [("struct-layout", "抽象基类十个方法的签名与默认实现",
           "让读者看到 keyword_search 与 search_batch 有默认实现，从而理解后端可选增强不必全量实现"),
          ("graph-relate", "子类与契约方法的实现关系",
           "让读者看到 update 返回 False 表示没找到，从而理解主流程能区分更新成功与记录缺失"),
          ("state-diff", "距离分数转换成相似度前后的数值方向",
           "让读者看到余弦距离被换成 1-distance，从而理解上层打分永远按「大即相似」处理")]),

        ("Qdrant 后端的稀疏向量与批量查询",
         "Qdrant 同时支持稠密语义向量与 BM25 稀疏向量，还提供原生批量查询与字段索引",
         [("layer-graph", "稠密向量、稀疏向量与 payload 索引的三层",
           "让读者看到稀疏向量来自 FastEmbed 编码器，从而理解 BM25 不是 qdrant 内建而是外部生成"),
          ("arch-layers", "Qdrant 客户端、集合与主流程的依赖",
            "让读者看到集合已存在时跳过创建、只补 BM25 稀疏槽与 payload 索引，从而理解老集合不会因重建而丢数据"),
          ("flow-chart", "filters 翻译到 FieldCondition 的分支",
           "让读者看到 datetime 范围走专门谓词，从而理解时间条件不会被误当普通字符串"),
          ("sequence-diagram", "search_batch 从主流程到 qdrant 客户端的往返",
           "让读者看到批量接口只遍历 query 列表，从而理解实体批处理能省掉多次网络往返")]),

        ("文件型后端与共享客户端",
         "faiss/qdrant 本地模式各自拼路径存集合文件；实体库复用主库客户端避免 RocksDB 锁冲突，遥测另有独立迁移目录",
          [("space-scale", "主库路径与 migrations_<provider> 遥测路径的分工",
            "让读者看到 faiss 默认落 /tmp/faiss/<collection>、qdrant 默认落 /tmp/qdrant，而 mem0migrations 集合才放在 .mem0/migrations_*，从而理解两类文件不会互相覆盖"),
           ("graph-relate", "主向量库与实体库共享 client 的指向",
            "让读者看到 clone 配置后显式塞回 client，从而理解嵌入式模式不会抢同一把锁"),
          ("state-diff", "共享客户端与新建客户端的锁行为差异",
           "让读者看到不共享会导致 RocksDB lock contention，从而理解这不是性能优化而是正确性修复")]),

        ("LLM / embedding / reranker 配置",
         "三个 provider 族各有独立配置类，LLM 工厂还会用 inspect 判断目标类是否接受 reasoning_effort 再转发",
         [("struct-layout", "LlmConfig 通用字段与 provider 专属字段的排布",
           "让读者看到 api_key 与 max_tokens 在通用层，从而理解切换 provider 不用改调用点"),
          ("flow-chart", "config 为 None / dict / BaseLlmConfig 的三种构造分支",
           "让读者看到 dict 会与 kwargs 合并，从而理解命令行覆盖为什么能生效"),
          ("matrix-grid", "provider × 是否支持 reasoning_effort 的转发格",
           "让读者看到只有接受该参数或 **kwargs 的类才转发，从而理解不会因未知字段炸掉构造器")]),

        ("MemoryConfig 与 MemoryItem 模型",
         "配置用 pydantic 校验，MemoryItem 统一搜索、列表与单条读取的返回形状",
         [("struct-layout", "MemoryConfig 六个顶层字段的声明顺序",
           "让读者看到 history_db_path 默认落在 .mem0/history.db，从而理解本地状态放在用户目录"),
          ("state-diff", "后端裸记录与 MemoryItem 序列化后的字段差异",
           "让读者看到 metadata 是可选字典而 score 只在检索时出现，从而理解同一模型服务多个读路径"),
          ("flow-chart", "配置缺失字段走 default_factory 的分支",
           "让读者看到 vector_store/llm/embedder 各自有工厂，从而理解最小配置也能启动")]),
    ]),

    ("G API 层与低层设施", [

        ("同步与异步双实现的对称维护",
         "Memory 与 AsyncMemory 是两份平行实现，AsyncMemory 用 asyncio.to_thread 把阻塞的嵌入与后端调用挪出事件循环",
         [("state-diff", "同一阶段在同步与异步实现里的代码对照",
           "让读者看到 async 版把 embed 包进 asyncio.to_thread，从而理解阻塞后端不会卡住事件循环"),
          ("arch-layers", "AsyncMemory 到线程池再到后端客户端的层次",
           "让读者看到线程池只包住 I/O 与嵌入、状态机仍留在协程，从而理解并发边界画在哪里"),
          ("timeline-gantt", "多个异步 add 在事件循环与线程池上的重叠",
           "让读者看到同步等待被卸载后多个请求能交错推进，从而理解吞吐提升来自哪里"),
          ("matrix-grid", "八个阶段 × 是否需要 to_thread 的对照格",
           "让读者看到纯 CPU 的 hash 计算不卸载、向量与 LLM 调用才卸载，从而理解不是所有步骤都值得切线程")]),
        ("MemoryClient 的请求组装与参数归一",
          "远程客户端把 add/search/get_all（API 调用）的参数拍平成 HTTP 载荷，同一套逻辑同步与异步各维护一份",
         [("struct-layout", "_prepare_payload 与 _prepare_params 的职责切分",
           "让读者看到身份留在 payload、分页留在 params，从而理解服务端为什么能分开校验"),
          ("state-diff", "同步与异步客户端同一方法的代码对照",
           "让读者看到 async 版只多 await，从而理解双实现必须成对修改"),
          ("sequence-diagram", "MemoryClient.add 到远端 /memories 的往返",
           "让读者看到 api_key 在构造期校验、请求期放进 header，从而理解缺 key 时不会发出无凭证请求")]),

        ("REST 服务的鉴权与配置热更新",
         "server 用 verify_auth / require_admin 分权，配置接口可热更新并校验 provider 是否已打包",
         [("arch-layers", "路由层、鉴权依赖与 Memory 实例的依赖",
           "让读者看到只读路由只挂 verify_auth、写路由挂 require_admin，从而理解普通 key 不能改配置"),
          ("flow-chart", "配置写入前的 provider 校验与敏感字段脱敏",
           "让读者看到 _validate_bundled_providers 先拦未打包 provider，从而理解热更新不会装出不完整实例"),
          ("sequence-diagram", "请求日志中间件到持久化日志的往返",
           "让读者看到 latency 与 auth_type 一起记录，从而理解审计能按调用方分组")]),

        ("history 表的迁移与批量写入",
         "SQLiteManager 启动时先检查旧 history 列，必要时改名、建新表、拷交集、删旧表；所有写入走同一把锁",
         [("step-machine", "检测列、改名、建表、拷贝、丢旧表的推进",
           "让读者看到每步都在一个事务里，从而理解中途失败能回滚到旧表"),
          ("state-diff", "旧 group-chat 列与新十列表的字段差集",
           "让读者看到交集列才被拷贝，从而理解已删除列的数据不会污染新表"),
          ("collection-state", "_lock 保护下的 history 与 messages 两张表",
           "让读者看到所有写都拿同一把锁，从而理解多线程写不会交错进半条记录")]),

        ("最近消息窗口的淘汰",
         "每次保存消息后按 session_scope 把最旧的裁到只剩十条，取用时再按时间正序返回",
         [("array-segments", "messages 表里 session_scope 与 created_at 的列排布",
           "让读者看到淘汰用派生表强制先排序，从而理解 NOT IN 不会误删最新十条"),
          ("state-diff", "保存前后某作用域消息的条数与时间范围",
           "让读者看到多出的旧消息被删、新消息留下，从而理解上下文窗口有上界"),
          ("timeline-gantt", "写入、淘汰与下次抽取读取的时间线",
           "让读者看到读取发生在保存之后，从而理解新对话会进入下一轮抽取上下文")]),

        ("通知系统的远程配置与配额限流",
         "通知文案从远端或内置 JSON 拉取并缓存一小时；每类提示按七天窗与十条上限限流，避免刷屏",
         [("arch-layers", "远端配置、内置配置、缓存与 flag 评估的分层",
           "让读者看到远端失败退回内置，从而理解离线环境也能跑通提示"),
          ("collection-state", "notice_state 里各类提示的滚动窗口计数",
           "让读者看到 first_run / temporal / decay / scale 各有独立键，从而理解一类满额不影响另一类"),
          ("curve-plot", "提示配额上限与用户打扰频率的曲线",
           "让读者看到上限越高提示越密，从而理解默认值是体验折中"),
          ("flow-chart", "首次声明、holdout 与展示的三路分支",
           "让读者看到 holdout 组只记状态不展示，从而理解 A/B 观察不会污染用户")]),

        ("首次运行、规模与慢查询提示",
         "第一次调用、记忆量跨过 2000、搜索慢过 2 秒时各给一次提示，且按方法名与 sync/async 区分",
         [("matrix-grid", "触发条件 × 提示 ID 的对照格",
           "让读者看到 scale 与 performance 是独立 notice_id，从而理解两类提示不会互相挤占配额"),
          ("state-diff", "提示触发前后本地计数器的变化",
           "让读者看到计数器按进程内状态更新，从而理解多进程部署时提示可能各出现一次"),
          ("flow-chart", "temporal 提示优先、scale 次之、慢查询再次的优先顺序",
           "让读者看到 search 里三种提示按 if/elif 排，从而理解一次调用最多展示一条")]),

        ("异常体系与错误码",
         "ValidationError、LLMError、VectorStoreError 等各自携带 error_code、suggestion 与 debug_info",
         [("graph-relate", "MemoryError 基类与子类的继承关系",
           "让读者看到所有子类共享同一个带建议的构造器，从而理解调用方能统一提取建议"),
          ("struct-layout", "异常里 error_code / details / suggestion 的字段顺序",
           "让读者看到 ValidationError 用 VALIDATION_00N 分段，从而理解错误码能按类别聚合"),
          ("state-diff", "原始异常与转成 HTTP 状态码后的表现",
           "让读者看到 REST 层按异常类型映射 4xx/5xx，从而理解配置错误不会伪装成服务故障")]),
    ]),
]

def totals():
    """按页型逐节累加字数：深页 6,800，标准页 4,500。"""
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

