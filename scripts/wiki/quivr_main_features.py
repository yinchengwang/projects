# -*- coding: utf-8 -*-
"""quivr-main 的特性清单与图规划（wiki v2，阶段 A）。

**这份文件与 pgmq_features.py / aerospike_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。quivr-main 不是聊天机器人、不是
通用 RAG 教程里的「切块+向量库+prompt」三步曲，而是「持续到达的内容引擎」：
HTTP API 先落 Postgres + 对象存储（Receipt 与不可变 Version、Manifest、Part、
Blob），后台 worker 走插件协议做归一化、切分/嵌入、检索与订阅评估；Weaviate
投影只是可重建视图，路由按 corpus 指向逻辑 generation，重建切流以 Operation
记录；配置/连接器/插件以 Pipeline Plan 版本化，api 与 worker 不重启即可跟随。
README 说「没有自己的 UI、Quivr 2 保持 /v0 兼容」，源码里确实只有 cmd/quivr
单一二进制 + generated transport + quivr-search 演示应用；README 说「搜索结果
指回精确段落、文档与版本」，源码里由 Hydrated/Candidate/version_id 与签名缩略图
落地。卡点集中在：Version/Receipt 的状态跃迁、Manifest 结构校验、归一化与
切分嵌入的插件往返、四轮检索协议的成本/降级守卫、命名向量空间与模型迁移、
投影代际与重建切流、工作队列租约、订阅评估幂等、变更日志游标与可见性。

源码锚点（实测自 D:\\opensource-repos\\ai-rag\\quivr-main，262,053 行 / 885 文件，
repo_scale.py --show quivr-main 为 T3-大档）：
  internal/content/content.go               1,892 行 —— Accept/Withdraw/Lookup 与 Version 模型
  internal/content/searchable.go            1,731 行 —— Hydrated/Candidate/搜索投影读取
  internal/content/plugin.go                   一段化/Embedding 数据结构与 StableID
  internal/retrieval/plugin.go               1,959 行 —— 四轮检索协议、搜索链与降级
  internal/retrieval/retrieval.go              570 行 —— Request/Result/Route 与接口
  internal/retrieval/rebuild.go                866 行 —— Operation 重建与原子切流
  internal/retrieval/query_vectors.go          434 行 —— 查询向量 LRU 与失败记忆
  internal/retrieval/space_snapshots.go        139 行 —— 覆盖率异步快照与退避
  internal/plugins/manifest.go                 853 行 —— 插件 manifest 校验与 Issue
  internal/plugins/registry/registry.go        673 行 —— 注册、激活、draining、rollback
  internal/plugins/registry/plan.go            691 行 —— Pipeline Plan 解析
  internal/normalization/normalization.go      617 行 —— 归一化重试/隔离状态机
  internal/processing/processing.go            245 行 —— baseline 与 enrichment 编排
  internal/processing/plugin.go                528 行 —— IngestionDescriptor/Paged 派生
  internal/orchestration/temporal/dispatch.go  295 行 —— Temporal intent 分道与租约
  internal/connectors/acquire.go               749 行 —— 采集 checkpoint/credits/预算
  internal/uploads/uploads.go                  短会话状态机与 Blob 校验
  internal/adapters/postgres/backfill.go     1,150 行 —— 回填/重建的游标与覆盖
  internal/adapters/postgres/evaluation.go     948 行 —— FanOut/checkpoint/Match 提交
  internal/adapters/postgres/quarantine.go     722 行 —— 隔离筛选与重处理
  internal/adapters/postgres/changes.go        397 行 —— 变更日志起始快照与游标
  internal/adapters/weaviate/projection.go   1,962 行 —— 命名向量、collection、租户
  internal/adapters/weaviate/item.go         2,381 行 —— passage 选择、BM25、keyword 属性
  internal/adapters/weaviate/modality_gap.go   810 行 —— 跨模态质心校正
  internal/adapters/weaviate/visibility.go     216 行 —— 源策略/ACL 过滤器编译
  internal/monitoring/monitoring.go            669 行 —— Saved Query/Subscription 版本
  internal/monitoring/batch.go                 763 行 —— Subscription 评估有界并发
  internal/signals/signals.go                  654 行 —— 事件聚类与关系分类
  internal/online/mcp.go                       308 行 —— MCP profile 与工具目录
  internal/online/apply_reconcile.go           532 行 —— 声明式 apply 与重放日志
  internal/visibility/visibility.go            100 行 —— 不透明 principals 与 grant
  internal/changes/changes.go                  499 行 —— Event/Window/游标加密
  internal/audit/audit.go                      事件与事务内审计
  migrations/011_projection_rebuilds.sql       路由表与 operations 表
  migrations/20261007T0550Z_work_queues.sql    live/bulk 双队列与租约
  cmd/quivr/                                   单一二进制（api/worker/migrate/mcp/...）

**与同域前序项目的对照**：
  - 其他 RAG 项目各自是不同机制：rag-anything 走文档解析+知识图谱；
    cognita-main 走 RAG 评估/组件配置；HippoRAG-main 走图检索与个性化 PageRank；
    KAG-master 走知识图谱与 LLM 联合推理；openrag-main 走混合检索/索引服务；
    mem0-main 走记忆抽取与更新。quivr-main 的「图」只在 signals 的事件聚类中
    以 neighbor 关系出现，不是知识图谱；「记忆」只有 Saved Query/Subscription
    的不可变版本，没有用户画像记忆。清单里禁那些项目的专属符号是防串。
  - 它不是向量算法库：HNSW/IVF/RaBitQ 是 Weaviate 的物理索引配置，引擎只声明
    向量空间、距离、量化与 rescore 参数并算命名向量哈希，不实现索引算法。
  - 它不是消息 broker：workqueue 是 Temporal intent 分道 + Postgres outbox
    租约，不是 exchange/topic/partition；change journal 是公开事件流，不是日志压缩存储。
  - 深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "Receipt 的幂等接受与 Withdraw 围栏",
    "Version 不可变发布与 Publication 原子事务",
    "Manifest 的结构校验与 Blob 来源验证",
    "路由 Blob 的归一化状态机与隔离回退",
    "切分嵌入的插件派生与 Embedding Artifact 复用",
    "四轮检索协议的候选服务与重排守卫",
    "检索 profile 的预算、降级与搜索链记账",
    "查询向量的共享 LRU 与故障去重",
    "投影代际路由与重建原子切流",
    "回填的游标、覆盖与暂停围栏",
    "插件 manifest 校验与 Issue 定位",
    "Pipeline Plan 的解析与角色分配",
    "插件注册生命周期与版本回滚",
    "Temporal intent 分道、租约与重复启动",
    "订阅评估的 FanOut、幂等 Match 与 Delivery",
    "变更日志、游标过期与并行起点",
    "采集 checkpoint 与幂等收敛",
    "连接器签名重放防护",
    "事件聚类与语言条件阈值",
    "5-gram 包含度与引语排除",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 内容模型与不可变发布", [
        ("Corpus、Record 与 Version 的三层身份",
         "应用把同一条新闻的更正作为新版本提交；Corpus 划定访问与检索边界，Record 保持身份稳定，Version 不可变",
         [("graph-relate", "Corpus→Record→Version→Part 的拥有关系",
           "让读者看到 Source 的 corpus_id/namespace/record_key 三元组定位 Record、current_version_id 指向当前 Version、Part 挂在 Version 的 Manifest 下，从而理解更正为什么是新 Version 而不是覆盖"),
          ("struct-layout", "Command 的 idempotency_key 与不可变字段布局",
           "让读者看到 Key/Source/Revision/Position/Content/Manifest/Companions/Extensions/Provenance 的字段顺序与 json 标签，从而理解哪些字段参与身份、哪些只是引擎元数据"),
          ("state-diff", "更正前后 Record 的 current_version_id 与 Version 集合",
           "让读者看到旧 Version 仍在、current_version_id 改指新 id，从而理解历史可读取与「回退也是新版本」并不是矛盾")]),

        ("Receipt 的幂等接受与 Withdraw 围栏",
         "重复提交同一 idempotency_key 得到同一个 Receipt；Withdraw 先围栏 Record 身份，之后普通提交会得到终态冲突",
         [("step-machine", "Accept→校验→Submissions.Accept→Received 的推进",
           "让读者看到 accept 先清 ConnectorInstanceID、校验 ACL/Provenance/文本，再落 Submission，最后只对 new revision 调 Received，从而理解确认发生在持久化之后"),
          ("matrix-grid", "Receipt 四种 outcome 的对照格",
           "让读者看到 created/duplicate/withdrawal_applied/conflict 分别对应什么输入，从而理解重复请求不会被当成新版本"),
          ("state-diff", "Withdraw 前后 Record.Withdrawn 与 CurrentVersionID",
           "让读者看到围栏只是打标记并保留历史，从而理解撤稿立刻退出检索但不抹去身份"),
          ("flow-chart", "reveal=false 时清空 RecordID/VersionID 的分支",
           "让读者看到没有 content:read 权限的调用方拿不到内部 id，从而理解最小权限不是靠视图伪造")]),

        ("Version 不可变发布与 Publication 原子事务",
         "后台把接受后的 Work 一次性发布为规范化文本、Manifest blob、Part 与派生对象；任一步失败整批回滚",
         [("sequence-diagram", "Work→Blobs.Put→Materialization.Publish 的往返",
           "让读者看到 Publication 持有 Normalized/Manifest/Parts/BlobParts/Derivatives，并由同一事务写入，从而理解搜索投影重放不会看到半篇文档"),
          ("collection-state", "一次 Publication 携带的 blob 与派生对象集合",
           "让读者看到 BlobParts 与 Derivatives 同版本记录，从而理解重建时无需重跑归一化"),
          ("state-diff", "发布前后 record_versions 的 availability 与 processing 字段",
           "让读者看到 searchable 与 current 分开推进，从而理解渐进富化不改变 Version 身份")]),

        ("Manifest 的结构校验与 Blob 来源验证",
         "显式 Manifest 带层级 Part 与 Relation；引擎用 JSON Schema 之外的语义规则拒绝环、重复键、伪造来源",
         [("tree-ops", "CheckManifest 的父链环检测下切路径",
           "让读者看到 seen[parent.Key] 命中就报 parent cycle、未知父键立即拒绝，从而理解层级结构不会形成死循环"),
          ("flow-chart", "text/blob/manifest 三种 Content.Kind 的校验分叉",
           "让读者看到 blob 需要同组织 VerifiedBlob、manifest 需要 validateSourceBlobIDs，从而理解内联文本路径不能伪造来源"),
          ("struct-layout", "Part 的 Key/ParentKey/Role/Content/Extensions 布局",
           "让读者看到 Part 以 Key 唯一、ParentKey 至多一个、Content 为 Text，从而理解多模态 Part 可以挂在同一 Manifest"),
          ("state-diff", "boundedManifestStructure 剥掉文本前后的大小",
           "让读者看到结构 JSON 单独限 64 KiB、文本另行限长，从而理解大正文不会挤占结构预算")]),

        ("Companion Blob 与 Upload Session 的可信边界",
         "上传会话只授予精确字节的传输权；确认后得到可复用 Blob id，伴随 Blob 的 companion 参与 Version 身份",
         [("state-diff", "Upload Session 从 created 到 verified 的状态跃迁",
           "让读者看到 read-after-write 校验通过才写 BlobID，从而理解 Transfer URL 本身不是内容身份"),
          ("matrix-grid", "source 与 companion 附件的角色/数量约束格",
           "让读者看到第一个附件必须 key/role 都是 source、其余最多 MaxCompanions 个且 role=companion，从而理解批量附件不会冒充主文档"),
          ("flow-chart", "verifyCompanions 对重复键/父键/扩展的拒绝",
           "让读者看到 companion 必须 blob 且无父无扩展，从而理解只有归一化器能发布带结构的 Part")]),

        ("Lookup 批量水化与 BlobCache 并发",
         "一次查多条记录时按同样权限与可见性水化，冷 blob 并发读取，被拒的记录不读 blob",
         [("timeline-gantt", "lookup 的 Record/Version/blob 三段并发时间轴",
           "让读者看到 lookupReadConcurrency=64 与 lookupRelationConcurrency=8 分治，从而理解批量读不会打爆对象存储连接池"),
          ("flow-chart", "记录被拒时跳过 blob 与 Relation 解析的分支",
           "让读者看到 scope 检查失败直接填 Err，从而理解越权条目连正文都不会触碰"),
          ("trace-path", "一次 50 条 lookup 的冷 blob 读取轨迹",
           "让读者看到只读当前可见 Version 的文本 blob，从而理解缓存命中不改变授权路径")]),
    ]),

    ("B 插件协议与流水线计划", [
        ("插件 manifest 校验与 Issue 定位",
         "插件用 quivr-plugin.yaml 声明身份、兼容范围、贡献与限制；引擎按 JSON Pointer 给出每一处拒绝原因",
         [("flow-chart", "协议 schema 校验到 leafIssues 的分叉",
           "让读者看到 validateAgainst 把 ValidationError 拆成逐叶 Issue，从而理解插件作者能按路径修 manifest"),
          ("struct-layout", "Manifest 的 ID/Compatibility/Contributions/Secrets/Requires 布局",
           "让读者看到 Compatibility 与 API 版本独立、Contributions 分类型，从而理解引擎不会把插件版本当引擎版本"),
          ("matrix-grid", "Issue Code 与触发条件的对照格",
           "让读者看到 incompatible_engine/incompatible_plugin_api/foreign_namespace/foreign_space 各自命中哪类声明，从而理解兼容性拒绝不是笼统报错"),
          ("state-diff", "默认值填入前后的 limit 字段",
           "让读者看到 DefaultMaxSegments/DefaultMaxBatchSize 等由引擎补齐，从而理解插件省略字段也有确定边界")]),

        ("Pin 的静态装载与端点熔断",
         "启动配置 pin 住 manifest 文件与端点，不联系插件也能启动；端点失败由共享熔断器隔离",
         [("step-machine", "PinConfig→Pin→API 的静态解析推进",
           "让读者看到 ManifestDigest 覆盖 Source 原始字节、Endpoint 与 Configuration 分离，从而理解 unreachable 插件不阻塞启动"),
          ("matrix-grid", "required/optional 路由与 text/* 的允许格",
           "让读者看到 optional 仅准许内置文本路径能处理的类型，从而理解回退不会吞掉 PDF"),
          ("state-diff", "Pin 的 apiOnce 前后 API 实例",
           "让读者看到 API 只按需构造一次，从而理解并发检索不会反复握手")]),

        ("Pipeline Plan 的解析与角色分配",
         "一次激活生成不可变 Plan，把每个角色映射到一个注册；api 与 worker 按 Plan 执行而不重启",
         [("graph-relate", "roles→registrations→PinSet 的依赖",
           "让读者看到 Resolve 先排序去重注册 id、再用 canonicalRoles 补 IngestionDerivation，从而理解计划解析是确定性的"),
          ("step-machine", "Resolve→resolveMembers→ConfigureIngestion→扩展注册的推进",
           "让读者看到任何一步 Issue 都聚合成 ErrConflict，从而理解半解析的计划不会被采用"),
          ("collection-state", "PinSet 中当前生效的插件角色集合",
           "让读者看到 NewPinSet 校验贡献唯一，从而理解同一角色不会被两个插件争抢")]),

        ("插件注册生命周期与版本回滚",
         "注册经 Contract Runner 校验后激活；被新 Plan 排除的注册进入 draining，旧 Plan 可回滚",
         [("step-machine", "registered→validated→active→draining→inactive 的推进",
           "让读者看到只有 checked 注册能激活、draining 等旧工作与订阅排空，从而理解 Live 快照整组替换让切流不需要停机"),
          ("state-diff", "回滚前后 active plan 与 registration 状态",
           "让读者看到 rollback 记录新 Plan 而非恢复旧行，从而理解审计历史连续"),
          ("flow-chart", "ErrNotValidated/ErrUnreachable/ErrNoPreviousPlan 的拒绝分支",
           "让读者看到未认证或未回答 discovery 的插件不能成为回滚目标，从而理解回滚不是盲切")]),

        ("插件贡献的类型与能力协商",
         "贡献按 connector/normalizer/enricher/projector/retriever 分类，告警规则另算；能力以命名版本解耦",
         [("matrix-grid", "贡献类型 × 引擎调用点的能力格",
           "让读者看到 ReservedContributions 预留但被 API 0.3 拒绝，从而理解实验字段不会悄悄生效"),
          ("graph-relate", "Capability、Contribution、Requirement 的指向",
           "让读者看到 Requirement 只声明版本范围而不绑定插件身份，从而理解依赖解耦"),
          ("state-diff", "插件 API 版本与引擎版本独立演进",
           "让读者看到 minor 版本只加不减、引擎保留旧 minor 兼容，从而理解升级不必同步所有插件")]),

        ("在线 apply 的声明式对账与重放日志",
         "quivr apply 用 public HTTP API 声明 corpora/connectors/registrations，本地 journal 记录已接受变更",
         [("step-machine", "读声明→校验 schema→差异→调用→写 journal 的推进",
           "让读者看到 refuse 会标记 unsupported 且仍记录原因，从而理解部分失败可恢复而不是静默跳过"),
          ("struct-layout", "journalFile 中 idempotency key 与资源身份的字段",
           "让读者看到重放靠 key 收敛、不靠时间戳，从而理解重复 apply 不会创建第二份资源"),
          ("flow-chart", "兼容新旧激活客户端的接口探测分支",
           "让读者看到 activateApply 先探测 WithBody 再退回 legacy，从而理解 API 增字段不破坏老客户端")]),
    ]),

    ("C 归一化、切分与检索管线", [
        ("路由 Blob 的归一化状态机与隔离回退",
         "PDF 等 Blob 先在接受后由外部 normalizer 产出 Manifest，失败按可重试/终态分类，终态进隔离或文本回退",
         [("step-machine", "Sign→Invoke→Validate→SaveNormalized/RecordConflict 的推进",
           "让读者看到引用签名有效期带 referenceMargin、输出用引擎 manifest 规则校验，从而理解重跑归一化收敛到同一 Version"),
          ("matrix-grid", "unavailable/retryable/terminal/invalid 的处置格",
           "让读者看到 unavailability 无限重试且不隔离、retryable 计次到预算、invalid 直接失败，从而理解外部抖动不会污染内容"),
          ("state-diff", "optional 路由回退前后 Version 的 processing 状态",
           "让读者看到只有 text/* 能落到内置文本路径，从而理解 PDF 失败不会静默变成空文档"),
          ("flow-chart", "MaxAttemptsCap 与 declared retry 的取小分支",
           "让读者看到引擎上限压过插件自报预算，从而理解单个坏插件不会无限占 worker")]),

        ("切分嵌入的插件派生与 Embedding Artifact 复用",
         "引擎不自己切块或嵌入：pinned ingestion 插件返回 segment 与向量，Segmentation id 与 artifact 落库供重建复用",
         [("graph-relate", "Version→Segmentation→EmbeddingData→Generation 的依赖",
           "让读者看到 StableID 把 org/version/recipe 压成分割 id、recipe 含模型与设置，从而理解换模型产生新分割而非覆盖"),
          ("struct-layout", "SegmentInput 的 Start/End/Temporal/Modality/Region 布局",
           "让读者看到文本段用码点偏移、Blob 段用 Region 与 Temporal 锚点，从而理解多模态段不伪造文本偏移"),
          ("collection-state", "已存储的分段与向量工件集合",
           "让读者看到 Deriver 先查已有 artifact 再决定是否调插件，从而理解加固不重复付费"),
          ("state-diff", "同 owner 换 recipe 前后的 lexical 与 enrichment 状态",
           "让读者看到词法基线保留、enrichment 等重建，从而理解同模型升级不会让文档短暂不可搜")]),

        ("渐进富化的两阶段与超时围栏",
         "Version 先拿到基线即可搜关键词，再异步补向量；连续三次超时会 blocked 而不是无限重试",
         [("step-machine", "baseline_ready→retrieval_ready→enrichment 的推进",
           "让读者看到 LexicalEnricher 只在 Stage-2 运行，从而理解 Phase-2 不阻塞首次可搜"),
          ("curve-plot", "插件超时次数与 enrichment 阻塞门槛",
           "让读者看到 EnrichmentTimeoutBudget=3、unavailable 不计次，从而理解瞬时故障与能力缺失被区分"),
          ("flow-chart", "ErrSpaceUnowned 与 recipeMismatch 的分支",
           "让读者看到 served space 无 pinned owner 就拒绝，从而理解换插件不会让旧向量被错误模型解释")]),

        ("Lexical 分析与字段索引",
         "字段可指名 folded/french_light 分析器；分析副本写进索引，规范文本与向量不变",
         [("state-diff", "分析前后字段文本与属性名",
           "让读者看到 Property 后缀参与存储索引、fold 拆连字与全角字符，从而理解查询与索引用同一变换"),
          ("matrix-grid", "字段 × 分析器的属性映射格",
           "让读者看到 analyzedProperty=itemProperty+'_'+a.Property，从而理解多分析器字段不会互相覆盖"),
          ("flow-chart", "Lookup 未知分析器的拒绝分支",
           "让读者看到配置写错名字就拒绝建属性，从而理解索引属性不会无声丢失")]),

        ("四轮检索协议的候选服务与重排守卫",
         "search 每轮把候选交给 pinned retrieval 插件，插件只能为自己服务过的候选打分；最多三轮",
         [("sequence-diagram", "Round→serve candidates→Round→ranking 的往返",
           "让读者看到 RetrievalSession 记录 served 集合、Ranker.Round 返回未判定响应，从而理解插件不能凭空造命中"),
          ("state-diff", "候选服务前后的 served 集合与 final ranking",
           "让读者看到 final ranking 必须是 served 子集，从而理解越权段落不会从插件漏出"),
          ("flow-chart", "rounds 上限与 recheckServed 的失败分支",
           "让读者看到超过三轮或权限变化返回 ErrPluginInvalid/重查失败，从而理解插件错误被当不可用而非正确答案"),
          ("timeline-gantt", "控制面读取与插件往返的时间重叠",
           "让读者看到 maxControlPlaneReads=4 且读错误取消高索引，从而理解并发路由读仍保留最低索引错误")]),

        ("检索 profile 的预算、降级与搜索链记账",
         "profile 声明 latency/cost 预算与 deadline；预算不足或未声明的 profile 回退默认，Result 标注 degraded",
         [("collection-state", "searchChain 的 profiles/cost/visibleCandidates 快照",
           "让读者看到 chain.addProfile 与 snapshotUsage 分离paidCalls 与成本，从而理解嵌套 profile 不双计"),
          ("curve-plot", "剩余 deadline 与重排调用/降级门槛的取舍",
           "让读者看到 DefaultMinRerankBudget=250ms 以下不调外部 rerank，从而理解慢路径不拖垮快请求"),
          ("flow-chart", "DisableProfileFallback 与 fallback_on_error 的分支",
           "让读者看到配置可关回退、默认 profile 相同就不回退，从而理解降级不会掩盖配置意图"),
          ("matrix-grid", "Degradation 原因与触发条件格",
           "让读者看到 vectors_unavailable/reranker_budget_exceeded/reranker_unavailable 分列，从而理解降级可解释")]),

        ("查询向量的共享 LRU 与故障去重",
         "同一服务的检索共享 QueryVectorCache；命中不取锁，失败按 key 记忆并抖动冷却",
         [("struct-layout", "queryFlight 的 done/cancel/waiters/vector 布局",
           "让读者看到并发同 key 共享一次编码、abandoned 后取消不算故障，从而理解重试风暴不会打爆编码器"),
          ("state-diff", "命中前后 LRU 的 referenced 位与位置",
           "让读者看到 second-chance LRU 只置位、淘汰时回到队头一次，从而理解热点向量不会被偶发扫描清掉"),
          ("curve-plot", "失败记忆 TTL 与抖动对重试压力的影响",
           "让读者看到 queryVectorFailureTTL=1s ±20% 抖动且最多 1024 key，从而理解故障期有上界而非无限排队"),
          ("space-scale", "32768 条与 96MiB 双预算的占用",
           "让读者看到 entry 估算 384 字节参与限额，从而理解内存上限不是只数条目")]),

        ("跨语料混合检索与路由级排序融合",
         "一次搜 16 个 corpus；hybrid 合并 BM25 与向量，按路由保留 rank 或跨路由融合",
         [("matrix-grid", "corpus × 检索模式的命中格",
           "让读者看到 semantic 缺 served space 直接拒绝、hybrid 缺向量降级 lexical，从而理解混合不是静默丢腿"),
          ("graph-relate", "Route→Generation→SearchSpace→Owner 的依赖",
           "让读者看到 served/evaluation 角色与 owner 绑定，从而理解查询向量来自文档同一模型"),
          ("flow-chart", "EvaluationPlugin 选择单一空间的分支",
           "让读者看到显式评估插件时只保留被选空间并改标 served，从而理解评估不会污染正常路由")]),

        ("多模态查询与区域标签过滤",
         "图片 Blob 可作为查询；region label 可包含/排除，视觉腿可按标注框跳过局部裁片",
         [("struct-layout", "SearchQuery.Modality/BlobID 与 RegionLabels 字段",
           "让读者看到图片查询走已验证 Blob 且 owner 声明 image query，从而理解任意上传图片不会直接当向量"),
          ("matrix-grid", "RegionLabels/ExcludeRegionLabels 的包含/排除格",
           "让读者看到空字符串选无标签段、旧 generation 拒绝该过滤，从而理解索引升级需求可见"),
          ("flow-chart", "不支持图查询时 ErrUnsupported 的分支",
           "让读者看到 profile 不声明 multimodal 就拒绝图片，从而理解老插件协议不会收到新字段")]),
    ]),

    ("D 投影、向量空间与重建", [
        ("向量空间注册、served/evaluation 与 promotion",
         "每个空间声明维度、距离、模型与 owner；一个 owner 只服务一个空间，评估空间索引但不回答搜索",
         [("graph-relate", "Owner→VectorSpace→Generation→Served 角色的指向",
           "让读者看到 Space Promotion 同时改 registry 与每个携带它的 generation，从而理解切换是代际级而非全局默认值"),
          ("state-diff", "promotion 前后 served 与 evaluation 空间",
           "让读者看到旧 served 空间保留为 evaluation，从而理解再次 promote 可以回退"),
          ("matrix-grid", "served/evaluation × 是否回答搜索的格",
           "让读者看到只有 served 参与正常查询、evaluation 只在显式评估请求中出现，检索空间由 owner 与模型定，从而理解 A/B 比较不污染线上")]),

        ("命名向量哈希与物理 collection 私有化",
         "逻辑 generation 共享物理 collection；每个空间的向量名由 space key 与索引设置哈希派生",
         [("struct-layout", "VectorName 的 s_+hash 组成与 legacyVector",
           "让读者看到 v2 哈希包含 Quantization/RescoreLimit、runtime 设置不入哈希，从而理解索引参数变化要新向量名"),
          ("state-diff", "SpacesProjected 前后的命名向量",
           "让读者看到旧代沿用 semantic_text_v1、新代用 s_ 前缀，从而理解一次查询可跨代"),
          ("graph-relate", "generation→tenant→collection 的分层",
           "让读者看到 tenantContext 带 org/corpus/generation，从而理解多组织共享物理集合但逻辑隔离")]),

        ("投影发布、seeded 对象与批量合并",
         "Publish/PublishEmbeddings 先写不可变锚点再写向量；item-keyword 代直接写最终对象并去重重放",
         [("step-machine", "seed→embedding→replay 的推进",
           "让读者看到 PublishDocuments 判定同批重复段改走 reconcile，从而理解并发写不会留下两个最终对象"),
          ("collection-state", "documentPlan 的 segments/itemID/objects 集合",
           "让读者看到每文档每段一个 enriched 快照加 item anchor，从而理解 passage 与 item 分数的来源"),
          ("matrix-grid", "fresh/replayed/legacy 三类文档的发布路径",
           "让读者看到 exact replay 原地验证、其他状态走旧路径，从而理解重放幂等但要校验")]),

        ("投影代际路由与重建原子切流",
         "rebuild Operation 建目标代、复用已存 artifact 补覆盖，验证通过后在同一事务装路由并标记成功",
         [("step-machine", "BeginRebuild→Candidates→Cover→Activate 的推进",
           "让读者看到 rankAgainstRoute 先剔除已被路由压过的 operation，从而理解旧重建不会覆盖新配置"),
          ("state-diff", "Activate 前后 corpus_projection_routes.generation_id",
           "让读者看到路由是逻辑指针而物理集合不变，从而理解切流无需搬数据"),
          ("flow-chart", "rebuildGapSQL 的缺失投影/缺失向量分叉",
           "让读者看到同一个谓词既列工作又验激活，从而理解工作范围与验收标准不会漂移"),
          ("timeline-gantt", "旧代服务与新建代覆盖的时间重叠",
           "让读者看到新代验证期间线上继续走旧路由，从而理解重建对用户透明")]),

        ("回填的游标、覆盖与暂停围栏",
         "backfill 按 Operation 记录进度；每一步都检查 still running，暂停/取消在下一个 Version 停住",
         [("step-machine", "BeginBackfill→CarryBackfillSpaces→Candidates→Cover→Complete 的推进",
           "让读者看到 CarryBackfillSpaces 只第一次计数范围，从而理解新到达文档由 live 路径补齐"),
          ("state-diff", "回填前后 generation 的 Spaces 与 coverage",
           "让读者看到目标空间加到 routed generation，从而理解回填后向量对正常查询可见"),
          ("flow-chart", "ErrNotRunning 的围栏分支",
           "让读者看到每个写操作先查 Operation 状态，从而理解取消不是等当前批次跑完才生效"),
          ("trace-path", "独立 owner 的 evaluation 回填轨迹",
           "让读者看到 CoverBackfillEvaluation 原子写 projection/vector/checkpoint，从而理解评估 owner 不覆盖线上空间")]),

        ("工作队列双通道与租约",
         "live 与 bulk 分列 workqueue 的 outbox/batch 两条通道；领取靠 lease 与 attempt token，快照由 advisory lock 选举刷新",
         [("matrix-grid", "live/bulk × receipt/batch 的队列表格",
           "让读者看到两条路径表和索引分离，从而理解批量导入不阻塞实时到达"),
          ("step-machine", "claim→token→lease→complete 的推进",
           "让读者看到 queue_document_attempt_tokens 全局唯一，从而理解重复执行会互相 fencing"),
          ("collection-state", "队列积压观测的单行快照",
           "让读者看到过期行不计活跃工作，从而理解多副本读到的积压一致")]),

        ("Weaviate passage 选择与段内 BM25",
         "top item 深扫、tail item 浅扫；短样板段被信息密度门槛压低，段内 BM25 给长度下限",
         [("space-scale", "top/head/tail 的 passage 扫描预算",
           "让读者看到 passagesPerTopItem=16 与 tail=4、maxItemPassages=2400，从而理解召回与延迟如何分档"),
          ("matrix-grid", "段长度/词数与 substantive 门槛格",
           "让读者看到 minSubstantiveTerms=8/minSubstantiveRunes=40，从而理解 header/footer 不会靠长度归一化作弊"),
          ("flow-chart", "缺失 passage 的并发补齐分支",
           "让读者看到 missingPassageConcurrency=8，从而理解缺段补齐不会拖慢主路径")]),

        ("跨模态质心校正",
         "开启后按 (space,corpus,generation) 采样质心，用一阶项修正图像与文本的余弦分差",
         [("flow-chart", "first_order/off 模式的分支",
           "让读者看到默认 off、beta 上限 2，从而理解这是 opt-in 而不是隐式改变排序"),
          ("space-scale", "采样量/缓存条目与内存预算",
           "让读者看到 maxCentroidEntries=4096、sample 默认 4096 上限 65536，从而理解质心估计有成本上界"),
          ("state-diff", "校正前后的相似度表达式",
           "让读者看到 s'=cos - beta*<q_hat,mu_c>，从而理解修正的是系统偏差而非文本相关性")]),

        ("可见性过滤器编译与 ACL 覆盖",
         "代理读把 principals 编进索引过滤；source 策略与 record_acl 可双向覆盖，撤销后再查即失效",
         [("flow-chart", "compileVisibility 的允许/拒绝/覆盖分叉",
           "让读者看到 allowed 多于 denied 时用排除列表、否则用 containsAny，从而理解过滤器规模随策略形态变化"),
          ("struct-layout", "recordAcl 与 recordAclRestricted 属性布局",
           "让读者看到布尔标记让旧对象（无 ACL 标记）被包含，从而理解升级不需要回填历史对象"),
          ("state-diff", "策略变更前后的当前性与过滤器",
           "让读者看到 Current 检查 revision 让本地快照失效，从而理解策略收紧会立刻影响在途搜索")]),

        ("facets、元数据与统计的单一快照",
         "facets 在一个只读快照里按字段计数；元数据索引与记录总量用迁移可演进的 SQL 计划",
         [("flow-chart", "CountFacets 自建事务与复用调用方事务的分叉",
           "让读者看到 planner 设置只在自建事务里生效，从而理解不会污染调用方会话"),
          ("matrix-grid", "facet 字段与桶值类型格",
           "让读者看到数组按文档计数而非成员计数，从而理解多值字段的计数语义"),
          ("space-scale", "below 采样门槛与记录 id 哈希",
           "让读者看到 id 是哈希才能用 below 做均匀抽样，从而理解大数据量下 facets 有界")]),
    ]),

    ("E 调度、运维与可观测", [
        ("Temporal intent 分道、租约与重复启动",
         "receipts/operations/connectors 各走独立 lane；claim 满批立刻再取，start 与 ack/retry 有独立超时",
         [("timeline-gantt", "多条 lane 的 poll 周期与 start 重叠",
           "让读者看到 connector 500ms 与 ingestion 200ms 互不阻塞，从而理解慢连接器不拖住收据"),
          ("step-machine", "Claim→Start→Complete/Retry 的推进",
           "让读者看到 dispatchAttempt 与 dispatchSettle 分离，从而理解耗满 attempt 的 start 仍能确认"),
          ("state-diff", "重复 start 前后的 workflow id 与 ack",
           "让读者看到 start/duplicate 协议由调度器拥有，从而理解崩溃恢复不会起两个工作流"),
          ("flow-chart", "满批提前再 claim 的分支",
           "让读者看到 full 时跳过 ticker，从而理解积压按启动速度排空")]),

        ("隔离筛选、reprocess 估算与重跑围栏",
         "隔离中的 Version 可按 corpus/plugin/code/时间窗筛选；重处理先算规模，执行受 Operation 状态围栏",
         [("trace-path", "stuckSQL 从 record_versions 到 receipts 的轨迹",
           "让读者看到只挑 desired_version_id 且未撤稿的 Version，从而理解历史被替代的隔离不再阻塞"),
          ("collection-state", "ReprocessEstimate 的 stages/codes 桶",
           "让读者看到按 stage 与 error_code 分组计数，从而理解运维能看清失败类型"),
          ("state-diff", "重处理前后 quarantine 标记与 searchable",
           "让读者看到成功重跑才恢复可用性，从而理解失败不会假装发布"),
          ("flow-chart", "legacyQuarantineMessage 的兼容分支",
           "让读者看到无结构化原因的旧行回退到 code+固定文案，从而理解升级不丢诊断")]),

        ("purge、tombstone 与 legal hold",
         "撤稿是立即可见的墓碑；物理清理走有法律保留（legal hold）与恢复宽限期的候选筛选",
         [("state-diff", "Tombstone 前后检索/监控/投递的可见性",
           "让读者看到身份与历史保留、只退出可用性，从而理解撤稿不是删除"),
          ("flow-chart", "Purge Candidate 的 legal hold 与宽限分支",
           "让读者看到有 canonical 引用或法律保留就不入候选，从而理解清理不会误删正在用的 blob"),
          ("matrix-grid", "lifecycle state × 存储 provider class 的格",
           "让读者看到逻辑状态独立于 S3 class，从而理解换后端不改变治理语义")]),

        ("Saved Query 与 Subscription 的不可变版本",
         "保存查询与订阅各自有稳定身份和不可变版本；编辑发新版本，删除是逻辑删除且不可恢复",
         [("graph-relate", "Subscription→Version→SavedQueryVersion→Evaluator 的指向",
           "让读者看到 Version 固定 query/profle/temporal 与 evaluator，从而理解再评估按旧定义复现"),
          ("state-diff", "编辑前后 Subscription.Current 与 PinnedCorpusIDs",
           "让读者看到所有历史版本的 corpus 都留在授权集合里，从而理解旧 Match 仍可读"),
          ("flow-chart", "SubscriptionDeleted/SavedQueryInUse 的拒绝分支",
           "让读者看到被未删除订阅引用的查询不能删除，从而理解引用完整性由版本图保证")]),

        ("订阅评估的 FanOut、幂等 Match 与 Delivery",
         "变更日志按 checkpoint 扇出到订阅；同一 Version×订阅版本只产一个 Match，外部投递按 attempt 记录",
         [("step-machine", "FanOut→dispatchStep→evaluator→commitMatch 的推进",
           "让读者看到 checkpoint 与 intent 同事务推进，从而理解崩溃重放收敛到同一 Match 身份"),
          ("matrix-grid", "match/no_match/not_ready 与证据边界格",
           "让读者看到 match 必须带 evidence 且 part key 必须存在，从而理解插件不能引用不存在的段落"),
          ("state-diff", "Delivery 与 Delivery Attempt 的关系",
           "让读者看到逻辑投递稳定、transport 可重复，从而理解 webhook 至少一次语义"),
          ("timeline-gantt", "有界 worker 与 Match committer 的重叠",
           "让读者看到 maxConcurrentCalls=4、defaultWorkers=8，从而理解评估吞吐与外部调用成本平衡")]),

        ("变更日志、游标过期与并行起点",
         "公开变更流按组织稳定排序；游标加密且绑定 scope，快照起点锁住 prune 边界",
         [("struct-layout", "Event 的 Position/Type/ResourceKind/References 布局",
           "让读者看到 Monitoring.References 只带引用不带权限，从而理解 webhook 与事件不泄漏正文"),
          ("flow-chart", "cursor invalid/scope/expired 的判定分叉",
           "让读者看到 scope-bound 加密游标与 prune 水位共同决定过期，从而理解客户端必须显式 resync"),
          ("sequence-diagram", "StartChanges 锁 prune→snapshot→登记起点的往返",
           "让读者看到并行模式登记 pg_snapshot 与 ceiling，从而理解新订阅不扫描历史但也不漏并发提交"),
          ("state-diff", "并行/legacy 两种 resume 状态",
           "让读者看到 StartID 只短期存在，从而理解游标跨过起点后无需再带快照")]),

        ("审计事件与敏感命令的事务内记录",
         "敏感动作和拒绝都被记录；命令写与审计事件同事务，只读估算不会落审计",
         [("sequence-diagram", "WithTargetRecorder→命令→审计事件的往返",
           "让读者看到目标 id 在响应脱敏前被捕获，从而理解审计有 id 但没有命令正文"),
          ("flow-chart", "ErrReadOnly 跳过审计的分支",
           "让读者看到 estimate 类调用不写事件，从而理解预览不会产生敏感历史"),
          ("struct-layout", "Event 的 Actor/ActorID/Detail 字段",
           "让读者看到 128-bit actor_id 与旧 actor 兼容、Detail 带 route/plan/status，从而理解审计查询可跨升级")]),

        ("可见性 principals 与最小权限",
         "委托读用不透明 typed principals；Normalize 排序去重并限长，grant 精确到 public/restricted",
         [("struct-layout", "principal 的 kind:id 结构与长度上限",
           "让读者看到 kind≤32/id≤128/最多 64 个且按字节限 8192，从而理解 header 不会无限膨胀"),
          ("matrix-grid", "public/restricted grant × principals 的授权格",
           "让读者看到 restricted 必须 intersect allowed，从而理解越权读取在入口就被拒"),
          ("flow-chart", "content:read 缺失时清空 Receipt id 的分支",
           "让读者看到 reveal 由 scope 决定，从而理解最小权限贯彻到返回体而非仅路由")]),

        ("在线命令、MCP 与退出码协议",
         "quivr search/records/apply/mcp 只走公开 HTTP API；退出码分类让脚本可统一处理失败",
         [("matrix-grid", "退出码 0/1/2/3/4/5/130 的语义格",
           "让读者看到 401/403→3、400/404/409/422→4、5xx→5，从而理解脚本按类处理而不解析文案"),
          ("collection-state", "MCP profile 与工具目录集合",
           "让读者看到 read/ingest profile 各挂不同工具，从而理解 agent 权限由 API key 与 profile 双重限制"),
          ("flow-chart", "stdin 关闭后等待在途请求的分支",
           "让读者看到 MCP 最多再等一分钟，从而理解客户端断开不会截断已收请求"),
          ("trace-path", "一次 search 工具调用到 generated client 的轨迹",
           "让读者看到工具只经 public API、不碰 Postgres/Temporal，从而理解远程安装无需共享内部配置")]),

        ("本地栈、契约测试与发布门禁",
         "README 指向 make dev/check/verify；仓库内 conformance 套件与 plugin-contract 夹具验证协议边界",
         [("arch-layers", "cmd/internal/contracts/sdks/plugins 的依赖层",
           "让读者看到 internal 只依赖公共契约与适配器、插件独立进程，从而理解替换插件不需要改引擎"),
          ("collection-state", "conformance suites 的用例集合",
           "让读者看到 accepted-invalid-request/bad-checksum/incompatible-range 等夹具，从而理解协议拒绝路径有真实测试"),
          ("flow-chart", "make check 与 make verify 的两级门禁分支",
           "让读者看到 check 不需要 Docker、verify 跑隔离栈，从而理解本地快速反馈与端到端分层")]),
    ]),

    ("F HTTP 契约与数据治理", [
        ("HTTP v0 契约与 generated transport",
         "OpenAPI 是唯一契约；Go client 与 transport 由代码生成，API 层只做解码与授权",
         [("arch-layers", "contracts/http/v0→generated transport→httpapi 的分层",
           "让读者看到 client 与 server 共享同一 contract，从而理解在线命令不会偷偷用内部接口"),
          ("struct-layout", "decodeIngestCommand 的批次/附件/来源字段",
           "让读者看到解析把 multipart 与 JSON 统一成 Command，从而理解 blob 与 inline text 共用一条接受路径"),
          ("state-diff", "请求解码前后的 idempotency key 与 ACL",
           "让读者看到客户端不能声明 normalization provenance，从而理解引擎元数据不可伪造")]),

        ("API key 权限、Corpus scope 与动作表",
         "每个服务动作对应一个 Action；key 的权限与 corpus 范围共同决定是否允许",
         [("matrix-grid", "Action × 所需 permission 的授权格",
           "让读者看到 content.accept 与 plugins:admin 分层，从而理解演示应用拿不到管理面"),
          ("graph-relate", "Scope→Corpora→Records 的检查链",
           "让读者看到 scope.Contains 与 CorpusID 双重检查，从而理解跨 corpus 读取不会绕过"),
          ("flow-chart", "拒绝时 publicerr 到 HTTP 状态码的映射",
           "让读者看到 forbidden/not_found/conflict 各自映射，从而理解客户端能按类处理")]),

        ("Corpus 生命周期、归档与统计",
         "语料可创建/改名/归档；统计与 facets 从当前 eligible 版本计算，不把已撤稿的算进去",
         [("state-diff", "归档前后 Corpus 的可搜范围",
           "让读者看到归档保留数据但退出默认检索，从而理解归档不是删除"),
          ("collection-state", "CorpusStats 的当前版本/总量/时间桶",
           "让读者看到统计基于 record_totals 迁移后的可演进视图，从而理解大规模计数不扫全表"),
          ("flow-chart", "CountRecords 与 Records 的 filter 一致性分支",
           "让读者看到同一谓词同时用于列表和总数，从而理解分页不会与计数漂移")]),

        ("操作控制面：重建/回填/取消/暂停",
         "长任务用 Operation 记录身份、状态、counters 与 errors；技术重试保持 id，重新执行生成新链接",
         [("state-diff", "rerun 前后 Operation id 与 previous_operation_id",
           "让读者看到 terminal 后重跑产生新 Operation 并链接旧 id，从而理解历史可追溯"),
          ("step-machine", "queued→running→cancel_requested→canceled 的推进",
           "让读者看到围栏在每个 Version 边界检查，从而理解取消不会等到整个批次结束"),
          ("matrix-grid", "rebuild/backfill/reprocess × 可暂停/可重跑的格",
           "让读者看到不同 kind 的可用控制不同，从而理解控制面不会给出无效操作")]),

        ("对象存储与 Blob 去重边界",
         "Blob 身份与去重范围不跨组织；一个 blob 可被多个 Part 引用但不共享 provenance",
         [("graph-relate", "Organization→Blob→Part→Version 的所有权",
           "让读者看到 VerifiedBlob 带组织上下文、Part 只存引用，从而理解跨组织复用不会泄漏业务语境"),
          ("matrix-grid", "同 blob/不同 provenance 的引用格",
           "让读者看到同一 sha256 在不同 Part 有不同 role/extensions，从而理解内容寻址不等于语义相同"),
          ("state-diff", "presign 与 confirm 前后的 session/blob 状态",
           "让读者看到只有 read-after-write 通过才保存 Blob，从而理解传输权不等于持久身份")]),

        ("文档与演示应用的边界",
         "docs-site 是网站源、quivr-search 是基于公开 API 的演示；引擎本身不绑定 UI",
         [("arch-layers", "docs/docs-site/quivr-search/client 的边界",
           "让读者看到 docs 与可运行服务分离、search 演示只经公开 API，从而理解替换前端不需改引擎"),
          ("graph-relate", "README→CONTEXT→docs/adr 的文档指向",
           "让读者看到领域词汇与 ADR 单独成文，从而理解术语冲突有裁决处"),
          ("state-diff", "README 声明与源码实现的核对",
           "让读者看到「无 UI」「结果可引到版本」「2.x 兼容」都在源码有落点，从而理解二手描述不是唯一依据")]),
    ]),

    ("G 采集连接器与来源治理", [
        ("连接器实例的来源命名空间绑定",
         "连接器实例绑定一个 corpus 与一个 source namespace；换连接器或改配置都不改变历史记录的来源身份",
         [("graph-relate", "ConnectorInstance→Corpus→SourceNamespace 的归属",
           "让读者看到实例只绑一个 corpus 与一个 namespace、KeyPrefix 保留命令家族，从而理解客户端无法冒充连接器身份"),
          ("state-diff", "替换连接器前后记录 Key 的稳定性",
           "让读者看到 Source Key 跨连接器替换仍相同，从而理解采集去重不依赖具体实例"),
          ("matrix-grid", "实例 × 命名空间的采集边界格",
           "让读者看到两个实例共用 namespace 时记录键空间重叠，从而理解配置约束的意义")]),

        ("采集 checkpoint 与幂等收敛",
         "采集进度存 connector 定义的 checkpoint，只在前面页被持久接受后推进；崩溃重取收敛到同一批 Receipt",
         [("step-machine", "加载 Target→取页→提交→推进 checkpoint 的推进",
           "让读者看到 Checkpoint 只在页接受后写入、HasReceipt 先跳过旧修订，从而理解重放不会重复下载"),
          ("state-diff", "崩溃前后 checkpoint 与 Receipt 身份",
           "让读者看到重取同一页命中同一 idempotency key，从而理解收敛靠 key 不靠时间戳"),
          ("flow-chart", "KeyPrefix 拒绝客户端预占的分支",
           "让读者看到 IsConnectorKey 命中就由保留路径处理，从而理解外部无法伪造连接器收据"),
          ("trace-path", "一次 acquisition run 的分页轨迹",
           "让读者看到 ReadsToday 在 run 开始时快照，从而理解用量统计不被后续页漂移")]),

        ("采集页数、附件预算与软时限",
         "单次采集限定页数、附件字节预算和软时限；跨过预算的页完成后停下，下一轮继续",
         [("space-scale", "MaxPages/AttachmentBudget/SoftRunLimit 的预算切分",
           "让读者看到 DefaultMaxPages=10、附件 200MiB、软时限 2 分钟，从而理解大源文件不会占死 worker"),
          ("flow-chart", "跨过预算后停在当前页的分支",
           "让读者看到越过预算的页仍被提交，从而理解进度不丢但会分批完成"),
          ("matrix-grid", "页 × 附件数量的预算格",
           "让读者看到 MaxSubmissionConcurrency=32 与单附件 25MiB 上限，从而理解并发与体积双约束")]),

        ("连接器凭据的只写存放与轮换",
         "连接器的密钥只写加密保存，替换生成新版本；API 永不返回或记录凭据值",
         [("state-diff", "轮换前后 CredentialVersion 与可见性",
           "让读者看到只增加版本、旧值不可读，从而理解轮换不泄漏历史 secret"),
          ("flow-chart", "读取路径拒绝返回 secret 的分支",
           "让读者看到 descriptor 只带凭据引用，从而理解日志与响应都不会回显"),
          ("struct-layout", "CredentialVersion 的 expiry 与版本字段",
           "让读者看到可选过期与替换版本并存，从而理解到期与主动轮换可分别处理")]),

        ("连接器健康：沉默与拒绝访问的分野",
         "健康状态区分源确实没发新内容与源拒绝访问；凭据将过期与禁用各自可诊断",
         [("matrix-grid", "active/silent/access_error/credential_expiring/disabled 的格",
           "让读者看到沉默与访问错误分列，从而理解运维不会把权限丢失误当作无更新"),
          ("state-diff", "凭据更换前后的健康分类",
           "让读者看到 expiring 状态在轮换后清除，从而理解健康是已提交评估而非实时探测"),
          ("flow-chart", "禁用态不请求的分支",
           "让读者看到 disabled 实例跳过采集，从而理解停用不会被 health 误报")]),

        ("连接器用量按 UTC 日计数",
         "按资源计费的源按 UTC 日统计读取量，给出当前与前一日，避免把连接器限速误当配额",
         [("space-scale", "当日与前一日计数的窗口",
           "让读者看到 ReadsToday 与昨日并列，从而理解跨日边界不会把流量算错天"),
          ("matrix-grid", "计费源 × 是否上报 using 的格",
           "让读者看到只有 source 声明按资源计费才上报，从而理解估算不是真实账单"),
          ("state-diff", "run 前后用量的增量",
           "让读者看到用量随实际读取增长而非随 Receipt 数，从而理解失败重试不会虚增")]),

        ("连接器签名重放防护",
         "push 路由可要求 provider 签名头与时间戳头；引擎按窗口登记指纹，重复投递不再触发新工作",
         [("flow-chart", "signature/window 校验与重放拒绝的分支",
           "让读者看到 Header 与 TimestampHeader 必须不同且窗口 1–86400 秒，从而理解旧请求不能无限重放"),
          ("struct-layout", "Signature 的 Header/TimestampHeader/WindowSeconds 布局",
           "让读者看到签名头不得是 hop-by-hop 或 authorization，从而理解转发链不会篡改校验材料"),
          ("collection-state", "ReplayStore 中已登记的指纹集合",
           "让读者看到所有指纹在一个实例下原子保留，从而理解并发同事件只收敛一次")]),

        ("push webhook 路由与签名回调",
         "支持推送的源生成公开 webhook 地址；声明签名 receive 路由的源改为显式回调地址",
         [("graph-relate", "Connector→APIRoute→WebhookURL→receive 的指向",
           "让读者看到自定义签名路由不再给通用 webhook 地址，从而理解回调端点不会错配"),
          ("state-diff", "声明/未声明签名路由时的回调地址",
           "让读者看到 receive POST signature 走专用路径，从而理解新旧连接器兼容"),
          ("flow-chart", "无公开 URL 时返回空地址的分支",
           "让读者看到部署未配置 public URL 就不暴露回调，从而理解误配置不会生成不可用地址")]),

        ("连接器暂停、恢复与 run 请求",
         "运维可暂停/恢复实例或请求一次采集；暂停态下排队请求按规定处理",
         [("step-machine", "active→paused→active 与 run 请求的推进",
           "让读者看到暂停只影响新采集、在途工作按围栏收尾，从而理解运维操作不会撕裂正在写的页"),
          ("matrix-grid", "暂停/恢复/请求 run 的权限格",
           "让读者看到 connectors.pause 与 connectors.request.run 分开授权，从而理解读角色不能触发采集"),
          ("state-diff", "run 请求前后队列与 checkpoint",
           "让读者看到请求登记持久、checkpoint 不被重置，从而理解手动触发不重复历史数据")]),

        ("来源路由与推送保护围栏",
         "source ingestion routes 与 push protection 决定某来源可否继续推送；受保护记录不会被 webhook 覆盖",
         [("matrix-grid", "source route × push protection 的允许格",
           "让读者看到受保护记录拒绝自动覆盖，从而理解推送来源不能越权改权威内容"),
          ("flow-chart", "保护命中时的拒绝分支",
           "让读者看到拒绝产生诊断而非静默丢弃，从而理解运维可见拒绝原因"),
          ("state-diff", "保护规则变更前后的可接受来源集合",
           "让读者看到规则版本化、历史接收不追溯，从而理解策略收紧只影响新推送")]),

        ("附件上传授权与 Blob 承诺",
         "采集器先取得上传授权再确认字节；同身份已验证的 Blob 直接复用，不重复上传",
         [("sequence-diagram", "Grant→Transfer→Confirm→Blob 的往返",
           "让读者看到 Grant 命中已验证会话就返回 Blob，从而理解重复附件不产生新对象"),
          ("state-diff", "上传前后会话状态与 BlobID",
           "让读者看到只有 Confirm 后才得到持久 ID，从而理解半成品不会进 Manifest"),
          ("space-scale", "单附件 25MiB 与 run 预算的关系",
           "让读者看到附件预算跨页累计，从而理解多附件页面仍受总量约束")]),

        ("采集页提交并发与进度回报",
         "一页内的条目并发提交但受限；Progress 回报是否含条目、读取数与诊断",
         [("timeline-gantt", "MaxSubmissionConcurrency 下的条目提交重叠",
           "让读者看到并发上限 32 且进度按页提交，从而理解单页不会无限占用连接池"),
          ("struct-layout", "Progress 的 Checkpoint/Items/Reads/Diagnostics 布局",
           "让读者看到 Items 与 Reads 分列，从而理解「读了但没验收」能被识别"),
          ("flow-chart", "无条目页是否推进 checkpoint 的分支",
           "让读者看到空页同样回报进度，从而理解沉默源不会卡在原地")]),
    ]),

    ("H 信号与持续检索", [
        ("事件聚类与语言条件阈值",
         "新记录与窗口内邻居比余弦相似度，名字/数字锚重叠加权；达到语言条件阈值才并入事件",
         [("flow-chart", "best neighbor 与阈值的分叉",
           "让读者看到没有邻居达标就开新事件且 id 用自己的 id，从而理解首次报道不会被硬塞进旧事件"),
          ("state-diff", "聚类前后 EventId 与 Relation",
           "让读者看到并入事件只改归属不改原文，从而理解聚类是可重算的事实"),
          ("curve-plot", "锚重叠加权对阈值的影响",
           "让读者看到名字/数字一致放宽语言门槛，从而理解同日多语言报道能合并"),
          ("matrix-grid", "语言 × 阈值的条件格",
           "让读者看到不同语言用不同门槛，从而理解短语言文本不被系统性排除")]),

        ("5-gram 包含度与引语排除",
         "转发判定用标题与正文的词 5-gram 包含度；默认剥掉引语片段，避免两家转载同一句话被误判转发",
         [("struct-layout", "shingles 的 FNV-1a 哈希与去重布局",
           "让读者看到 5-gram 哈希固定不随机、短文本退化为单 shingle，从而理解跨运行集合可比"),
          ("state-diff", "剥引语前后的 shingle 集合",
           "让读者看到引语被 quoteMarks 排除，从而理解引用同一声明不等于转发稿件"),
          ("flow-chart", "句子级覆盖触发 rewritten_relay 的分支",
           "让读者看到改写判定要求双方都有 SentenceEmbeddings，从而理解缺向量时不猜关系"),
          ("trace-path", "一次 relay 判定的哈希轨迹",
           "让读者看到 foldTokens 先做 NFKD 与连字折叠，从而理解跨写法转载仍可比")]),

        ("关系分类：转发、改写与独立佐证",
         "同一事件的后续记录被标为 update/verbatim relay/rewritten relay/independent corroboration 等",
         [("matrix-grid", "关系类型 × 触发条件的格",
           "让读者看到 same_emitter_repost 不计佐证、independent 才计，从而理解多家转载不会虚增可信度"),
          ("state-diff", "同一 emitter 再发布与另一 emitter 转载的关系差异",
           "让读者看到 emitter 身份决定 update/repost 而非文本相似，从而理解来源身份是独立信号"),
          ("flow-chart", "缺 SentenceEmbeddings 时不判 rewritten 的分支",
           "让读者看到改写关系需要双向句子覆盖，从而理解不会凭字面重合推断改写")]),

        ("句向量方向覆盖与改写判定",
         "按句拆分的 embedding 做方向性覆盖；一条记录的多数句子在另一条中有近似对应才算改写",
         [("graph-relate", "record→sentence embedding→coverage 的指向",
           "让读者看到句子可任意顺序但同维度，从而理解比较不依赖切句顺序"),
          ("space-scale", "句子数量与覆盖比例的门槛",
           "让读者看到多数句子有对应才算 rewritten，从而理解少量重合不误判"),
          ("state-diff", "有/无句向量时的关系集合",
           "让读者看到无句向量时 rewritten 不可达，从而理解能力缺口显式而非静默")]),

        ("槽位差异：数字与日期的区间对齐",
         "抽取数量与日期的近似区间，按掩码上下文对齐两文，报告值不相交的槽位差异而不判对错",
         [("state-diff", "两文数字槽位对齐后的区间",
           "让读者看到「12」对「41」区间不交、而「多于20」对「23」相交，从而理解近似词避免误报"),
          ("struct-layout", "Slot 的 Kind/Value/Interval/Span 布局",
           "让读者看到每个槽位带精确字节跨度与闭区间，从而理解报告能指回原文"),
          ("flow-chart", "DD/MM 与 MM/DD 无法区分时跳过的分支",
           "让读者看到只有 ISO 与 DD.MM.YYYY 可解析，从而理解歧义日期不被硬判"),
          ("matrix-grid", "exact/lower/upper/range/approximate 的区间格",
           "让读者看到每类词映射到不同区间，从而理解比较语义有统一规则")]),

        ("来源归因抽取",
         "列出文本中「据 X」「X 说」等直接引语与报道来源；只说文本声称谁说，不判来源真伪",
         [("trace-path", "多语言归因触发词的匹配轨迹",
           "让读者看到英语/法语/德语/阿拉伯语触发词并列，从而理解跨语料不漏常见报道动词"),
          ("state-diff", "归因抽取前后的 Report.Attributions",
           "让读者看到归因附在记录报告上，从而理解下游能引用来源而不做信任判断"),
          ("flow-chart", "无法确定说话者时不出结果的分支",
           "让读者看到抽取只给文本明示来源，从而理解不会从上下文臆测")]),

        ("结构性新闻噪声分类",
         "用结构特征给编辑噪声分类，区分正文与样板/推销内容；分类器是纯 CPU 确定性规则",
         [("matrix-grid", "结构特征 × 噪声类别格",
           "让读者看到长度、标点、样板词等特征分列，从而理解判断可解释"),
          ("state-diff", "过滤前后进入聚类的记录集合",
           "让读者看到噪声只降权不删除，从而理解历史仍可回溯"),
          ("flow-chart", "非新闻体裁跳过的分支",
           "让读者看到分类器只作用于声明的新闻源，从而理解通用文档不被误判")]),

        ("可选 framing 与 SignalReport 信封",
         "framer 调分类端点给措辞基调；失败或关闭时回退纯 CPU 报告，对外是版本化 JSON",
         [("sequence-diagram", "Evaluate→Framer→BuildReport 的往返",
           "让读者看到共享前缀请求一次分类多个信号，从而理解额外调用成本有界"),
          ("state-diff", "framing 开/关时的 SignalReport",
           "让读者看到回退只少基调字段、结构一致，从而理解下游解析不需分支"),
          ("struct-layout", "SignalReport 的版本与信号字段",
           "让读者看到信封带版本、事件与关系，从而理解未来字段演进兼容")]),

        ("Saved Query 向量与查询归一化",
         "保存查询可附带查询向量；表达式、语料范围、profile 与时间策略固定在版本里，重复评估一致",
         [("struct-layout", "Definition 的 Expression/CorpusIDs/RetrievalProfile/TemporalPolicy",
           "让读者看到定义整体不可变、向量单独保存，从而理解模型升级要新版本"),
          ("state-diff", "保存/重放同一查询的向量来源",
           "让读者看到重放复用 QueryVectors 而非重新编码，从而理解评估可复现"),
          ("flow-chart", "profile 不被部署支持时拒绝的分支",
           "让读者看到 Saved Query 固定 profile 且 Serves 校验，从而理解评估不会悄悄换排序")]),

        ("订阅预览与匹配证据边界",
         "订阅创建前可预览某查询的匹配；插件证据受 4096 字、100 part key、16KiB details 限制",
         [("matrix-grid", "证据字段 × 上限格",
           "让读者看到 explanation/part_keys/details 各自上限，从而理解插件不能塞入任意大对象"),
          ("flow-chart", "CheckSubscriptionOutput 逐项拒绝的分支",
           "让读者看到 part key 必须来自请求、match 必须有 evidence，从而理解证据不可捏造"),
          ("state-diff", "预览与正式评估的 Match 身份",
           "让读者看到预览不产持久 Match，从而理解试跑不污染变更流")]),

        ("评估器迁移与退休",
         "订阅可迁移到另一个 evaluator 版本；旧评估可退休，历史 Match 仍可读",
         [("step-machine", "pin evaluator→migrate→retire 的推进",
           "让读者看到迁移产生新的订阅版本而非改旧版本，从而理解历史可复现"),
          ("state-diff", "迁移前后 SubscriptionVersion.Evaluator",
           "让读者看到 evaluator 以 plugin@version 标识，从而理解同名插件不同版本可共存"),
          ("flow-chart", "退休仍被订阅引用时拒绝的分支",
           "让读者看到引用存在就不能退休，从而理解评估历史不断链")]),

        ("MCP catalogue 与读/ingest 双 profile",
         "quivr mcp 按 profile 暴露工具；每个工具只经公开 API，API key 决定可达 corpus",
         [("collection-state", "read/ingest profile 的工具集合",
           "让读者看到 read 只有 list/search/read，ingest 才加 ingest_text，从而理解 agent 权限最小化"),
          ("flow-chart", "工具错误返回给 agent 而非退进程的分支",
           "让读者看到失败作为 tool error 带 public code，从而理解 agent 能自行处理"),
          ("state-diff", "工具声明与注册后注解的差异",
           "让读者看到 catalogue 的 MCPTool 只声明 Profiles 与 ReadOnly，注册时由 newMCPServer 补上 DestructiveHint 与 OpenWorldHint，从而理解 agent 看到的能力边界出自同一份数据"),
          ("trace-path", "MCPToolsFor 按 profile 过滤工具的轨迹",
           "让读者看到 MCPToolsFor 只收 Profiles 含当前 profile 的工具、再由 LookupMCPProfile 传入 Instructions，从而理解 agent 看到的工具集与工作流由 profile 决定而可达范围仍由 API key 决定")]),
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
