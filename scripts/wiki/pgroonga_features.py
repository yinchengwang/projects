# -*- coding: utf-8 -*-
"""pgroonga 的特性清单与图规划（wiki v2）。

**档位以 repo_scale.py 实测为准**：33,834 行 / 100 文件 → T1-小（目标 30–45 页）。
task-12-brief.md 里写的「T0-微 / 20–32」是笔误，主智能体已裁决按 repo_scale
的权威口径执行，门禁特性数区间取 T1 宽度 28–46。

**与同域前序项目的对照（条目零复用）**：
  - pg（内核盘点）讲的是 postmaster、缓冲池、堆页 pd_lower/pd_upper、HeapTuple、
    MVCC、Vacuum 与 XID 快照。pgroonga 不是内核，它是一个 PG 扩展：通过
    `pgroonga_handler` 把索引访问方法挂进 PG，通过 reloption 解析索引选项，
    数据落在 Groonga 自己的数据库里。本清单不碰内核页布局与元组可见性，
    那些内核专属词在门禁里被禁。
  - pgroonga 确实有自己的 WAL（`src/pgrn-wal.c`，3,412 行）和自定义资源管理器
    （rmgr id 138），还有 crash safer、standby maintainer、WAL applier 三个独立
    后台 worker。这是「扩展自己的重做日志」，不是 PG 内核 WAL 的 LSN/检查点链；
    两者只有「先写日志后生效」这一条原则相似，字段、状态机与恢复入口都不同。
  - pg 的其他扩展（pgvector/pgmq/pg_ivm 等）做的是向量、队列、增量视图；
    pgroonga 做的是全文检索：词典（patricia trie / double array trie / hash
    table）、tokenizer/normalizer/token filter、Groonga query 语法、score 收集。
  - 与向量项目（faiss/hnswlib/sqlite-vec/vectorchord）的边界：pgroonga 有 semantic
    search 与 `pgroonga_language_model_vectorize`，但向量列由 Groonga 管理，
    没有 HNSW/IVF/DiskANN/RaBitQ 这些索引算法；词典是 trie 与 hash，不是图索引。
    这些向量项目专属词在门禁里被禁。
  - README 只有「make PostgreSQL fast full text search platform for all languages」
    一句功能声明；本清单每条机制都在 src/ 里找到了对应实现（handler、Create、
    Insert、Search、WAL、tokenize 等），没有只读 README 猜功能。

源码锚点（实测自 D:\\opensource-repos\\extension\\pgroonga，行数用 Get-Content 实测）：
  src/pgroonga.c                         8,446 行（文件末行号 9,598）—— handler / amapi、
    Create、Insert、BuildCallback、ScanOpaque、Search、Sort、Score、CostEstimate
  src/pgrn-wal.c                         3,412 行（末行号 3,834）—— WAL 记录与 apply 函数族
  src/pgrn-jsonb.c                       1,881 行（末行号 2,104）—— JSONB 三表与搜索条件
  src/pgrn-wal-custom.h                  1,165 行 —— rmgr id 138 与 PGRN_WAL_RECORD_* 常量
  src/pgrn-options.c                     1,158 行 —— reloption 解析与 lexicon 类型
  src/pgroonga-wal-resource-manager.c    1,076 行 —— 启动期 redo 分派
  src/pgroonga-crash-safer.c               979 行（末行号 1,110）—— 重建/刷盘 worker
  src/pgrn-custom-scan.c                   915 行（末行号 1,020）—— CustomScan/Path/Exec 三套方法
  src/pgrn-groonga.c                       793 行 —— Groonga 上下文与对象工具
  src/pgrn-result-converter.c              637 行 —— 结果集转 tuple/JSONB
  src/pgrn-sequential-search.c             625 行（末行号 693）—— 顺序搜索缓存与清理
  src/pgrn-query-expand.c                  537 行（末行号 613）—— PostgreSQL 同义词扩展器
  src/pgroonga-standby-maintainer.c        493 行 —— standby 上重放 WAL 的 worker
  src/pgrn-crash-safer-statuses.h          405 行 —— 共享哈希表条目与版本兼容
  src/pgrn-tokenize.c                      388 行（末行号 437）—— tokenize 与 PGrnToken
  src/pgrn-highlight-html.c                303 行 —— 高亮与 XXH3 词哈希
  src/pgrn-groonga-tuple-is-alive.c        261 行 —— ctid 存活性判定
  src/pgrn-create.c                        260 行 —— 表/列/词典创建工具
  src/pgroonga-wal-applier.c               200 行 —— WAL applier worker
  src/pgrn-alias.c                         155 行 —— Aliases 表与 real_name
  src/pgrn-index-status.c                  154 行 —— max_record_size / wal_applied_position
  src/pgrn-row-level-security.c            122 行（末行号 141）—— RLS 表达式上下文定位
   以上为核心文件；src/ 下 .c/.h 约 96 个文件。仓库另有 sql/ 下大量测试夹具
   （不计入行数），SCALE.yml 登记全仓 33,834 行。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单把跨多文件、多次状态跃迁、失败模式多的 13 条列入 DEEP：索引装配与构建、
扫描/条件/score/custom-scan 链、tokenize、JSONB 三表与条件构建、WAL 写入与 redo、
crash safer 与共享状态。其余 29 条为标准页。

README 只有一句「make PostgreSQL fast full text search platform for all languages」；
其「所有语言」声明在源码里的落点是 reloption 可配的 tokenizer/normalizer/token filter
与词典类型（hash/patricia trie/double array trie），不是一套写死的英文分词器。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "索引创建：sources 表与词典的装配",
    "索引构建回调与批量插入",
    "索引扫描与 PGrnScanOpaque 生命周期",
    "搜索条件到 Groonga 表达式的构建",
    "score 收集与 pgroonga_score",
    "custom scan 计划与执行",
    "pgroonga_tokenize 分词器",
    "JSONB 索引的三表结构",
    "JSONB 值插入与分类型词典",
    "WAL 写入与批量插入记录",
    "WAL 自定义资源管理器与启动期 redo",
    "crash safer 后台 worker",
    "crash safer 共享状态表与版本兼容",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 扩展入口与索引方法", [
        ("pgroonga_handler 与索引访问方法注册",
         "用户用 CREATE INDEX USING pgroonga 建索引；扩展把 amapi 回调注册进 PG，让优化器和执行器按索引方式调用",
         [("arch-layers", "PG 扩展层、索引访问方法层与 Groonga 层的依赖",
           "让读者看到 handler 只暴露 amapi 回调、Groonga 对象由 pgrn-groonga 管理，从而理解换 PG 版本不需要改检索核心"),
          ("struct-layout", "PGrnScanOpaqueData 里搜索对象与 score 访问器的字段段",
           "让读者看到 searched、sorted、ctidAccessor 与 scoreAccessor 同在一个结构，从而理解一次扫描的状态都挂在 opaque 上"),
          ("flow-chart", "_PG_init 注册 GUC、hook 与资源管理器是否启用的分叉",
           "让读者看到 WAL 与资源管理器按 PGRN_SUPPORT_* 编译开关走不同分支，从而理解同一份源码能适配多种 PG 版本")]),

        ("索引创建：sources 表与词典的装配",
         "用户建索引时系统先建一张 sources 表存原始列，再按列用途建词典和索引列；JSONB 列走另一套三表结构",
         [("step-machine", "PGrnCreate 从复用检测到 sources/词典/索引列落位的推进",
           "让读者看到先按 relNumber 检查旧 sourcesTable 并清理，再逐列判定用途，从而理解同事务 CREATE+TRUNCATE 不会串数据"),
          ("layer-graph", "sources 表、词典、索引列与原始元组四层",
           "让读者看到原始列先进 sources 表、索引列以词典 ID 为键，从而理解检索命中后还要靠 ctid 回表"),
          ("graph-relate", "PGrnIsForFullTextSearch/Regexp/Prefix/Semantic 与列角色的指向",
           "让读者看到同一列可同时命中多个用途判定，从而理解选项组合会被解析成多个索引列"),
          ("state-diff", "创建前后 Groonga 侧对象集合的差异",
           "让读者看到多出 sourcesTable、词典与 data 列，从而理解 CREATE INDEX 的副作用在 Groonga 库里")]),

        ("索引构建回调与批量插入",
         "用户建完索引后能直接用；系统扫堆表逐行喂给 PGrnBuildCallback，批量模式把多行合并成一条 WAL 记录",
         [("sequence-diagram", "table_index_build_scan 逐行回调 PGrnBuildCallback 的往返",
           "让读者看到每行都切到 bs->memoryContext 再重置，从而理解构建期内存不会随表行数线性涨"),
          ("timeline-gantt", "批量插入、WAL 开始/结束与刷盘的时间窗口",
           "让读者看到 bulkInsertWALData 在扫表前开启、扫完后 Finish，从而理解批量记录覆盖整个构建阶段"),
          ("state-diff", "PGrnBuildStateData 在构建前后的字段变化",
           "让读者看到 maxRecordSize 与 nIndexedTuples 递增而 walRoleKeep 不变，从而理解记录大小统计只影响后续列宽"),
          ("space-scale", "maxRecordSize 与词典/索引列宽度的容量关系",
           "让读者看到最大记录尺寸驱动列重建，从而理解为什么构建期要逐行统计大小")]),

        ("行写入与列值转换",
         "用户 INSERT/UPDATE 一行，扩展把 PG Datum 转成 Groonga 值并写入列；类型不匹配时按元素逐个 cast",
         [("flow-chart", "PGrnInsertColumn 中 domain 相同与不同的转换分支",
           "让读者看到 domain 相同时直接用 rawValue、不同时按 vector/uvector/标量三条路 cast，从而理解向量列与文本列走的是不同路径"),
          ("trace-path", "Datum 经 PGrnConvertFromData 到 grn_obj_set_value 的轨迹",
           "让读者看到值先按 PG 类型转成 rawValue 再按列 range 转换，从而理解类型映射发生在两处而不是一次"),
          ("state-diff", "一次覆盖写前后 sources 列值与 WAL 记录的差异",
           "让读者看到 value 被替换同时追加 WALInsertColumn，从而理解 Groonga 与 WAL 必须同步更新")]),

        ("策略号与操作符族映射",
         "用户写 %%、@@、&@~、@~ 等操作符，优化器按策略号选索引扫描；V2 操作符与新语法共存",
         [("matrix-grid", "策略号 1–18 与 SQL 操作符及判定函数的对照格",
           "让读者看到 PGrnMatchStrategyNumber 与 PGrnMatchStrategyV2Number 是两个不同入口，从而理解老语法与新语法不能混用同一判定"),
          ("struct-layout", "pgroonga.h 中策略号宏与 V2 段的排布",
           "让读者看到 12 以后整段留给 V2 操作符，从而理解新增语法为什么不动 1–11 的旧编号"),
          ("graph-relate", "策略号、PGrnIsXxxIndex 判定与 Create 阶段列角色的关系",
           "让读者看到建索引时按判定建列、查询时按策略号用列，从而理解两边判定必须一致")]),

        ("索引选项与词典类型",
         "用户用 WITH (tokenizer=..., lexicon_type=...) 指定分词和词典形式；系统把选项字符串解析成 Groonga 对象",
         [("struct-layout", "PGrnOptions 里 tokenizer/normalizer/plugins/model 的偏移字段",
           "让读者看到变长字符串以偏移量而非指针存放，从而理解 reloption 能整体拷贝"),
          ("matrix-grid", "hash_table / patricia_trie / double_array_trie 三种词典的适用格",
           "让读者看到 trie 支持前缀而 hash 不支持，从而理解 prefix 搜索为什么对词典类型有要求"),
          ("flow-chart", "PGrnResolveOptionValues 按 use case 填默认值的分支",
           "让读者看到全文/regexp/prefix/semantic 各有默认 tokenizer，从而理解不写选项也能按操作符选对分词")]),

        ("max_record_size 与记录大小更新",
         "用户在超大文本列上建索引时系统按文本/varchar/数组列统计是否需要更新最大记录尺寸；构建完成后据此调整列宽，避免后续写入截断",
         [("curve-plot", "记录长度分布与 PGRN_INDEX_ONLY_SCAN_THRESHOLD_SIZE 的临界点",
           "让读者看到超过约 90% 索引大小上限才更新记录尺寸，从而理解短文本列根本不触发这一步"),
          ("state-diff", "更新前后 sources 列宽与已写记录的关系",
           "让读者看到列重建后旧记录需要按新宽解释，从而理解为什么要先扫完再改宽"),
          ("space-scale", "maxRecordSize 与索引列内存占用的比例",
           "让读者看到列宽乘记录数就是主开销，从而理解放宽上限的代价")]),
    ]),

    ("B 查询语法与条件构建", [
        ("match 操作符与 pgroonga_match_text",
         "用户用 %% 或 &@ 做全文匹配；函数形式 pgroonga_match_text 还能带 scorer 参数控制打分",
         [("flow-chart", "match 目标为 text / text[] / varchar 的函数派发分支",
           "让读者看到同名族按 PG 类型落到不同 PG_FUNCTION_INFO_V1 入口，从而理解 SQL 重载不需要改检索核心"),
          ("trace-path", "字符串经 grn_expr 解析到词典命中的轨迹",
           "让读者看到查询词先在词典里查 ID 再取倒排，从而理解 match 不是逐行扫描"),
          ("matrix-grid", "match / match_in / match_contain / match_term 的语义格",
           "让读者看到 in 与 contain 改变的是条件组合方向，从而理解选错函数会得到不同结果集")]),

        ("query 语法与 pgroonga_query_text",
         "用户用 @@ 或 &? 写 Groonga query（OR、NOT、短语、列限定）；系统把它解析成表达式再检索",
         [("tree-ops", "查询串解析成 GRN_OP_OR/AND/MINUS 操作树的路径",
           "让读者看到列限定符在语法层变成 GET_VALUE 节点，从而理解为什么列不存在会在解析期报错"),
          ("graph-relate", "query 语法节点与 sources 列/索引列的指向",
           "让读者看到语法里的列名必须对应已建索引列，从而理解选项与查询串是配套的"),
          ("state-diff", "解析成功与语法错误时表达式对象的差异",
           "让读者看到失败时表达式未产出、PGrnCheck 抛错，从而理解坏查询不会进入扫描")]),

        ("regexp 搜索与规范化",
         "用户用 @~ 做正则检索；系统用 regexp 专用 normalizer 处理模式串，再交给 Groonga regexp 算子",
         [("flow-chart", "regexp 与 match 走不同 normalizer 的分叉",
           "让读者看到 PGrnResolveOptionValues 按 use case 取正则规范化器，从而理解同一个词在两种搜索下可能不同"),
          ("struct-layout", "regexp 搜索选项与 query 选项的字段段",
           "让读者看到 normalizer 与 normalizers 分开存，从而理解多规范化器覆盖与单规范化器不冲突"),
          ("trace-path", "模式串到 Groonga regexp 表达式的轨迹",
           "让读者看到模式不先做分词，从而理解正则检索命中的是字符序列而不是词")]),

        ("prefix 与 prefix_rk 搜索",
         "用户用 &^ 做前缀检索，用 &^~ 做前缀 + 相似度的排名检索；后者在词典上挂 prefix_rk_search 子过滤器再按相似度排序",
         [("array-segments", "前缀键在词典中的字节序列与长度段",
           "让读者看到前缀检索按 key 前缀扫描词典，从而理解 patricia_trie 才有这个能力"),
          ("curve-plot", "前缀长度与候选集大小、命中率的变化",
           "让读者看到前缀越短候选越多，从而理解长前缀为什么更快"),
          ("matrix-grid", "prefix / prefix_rk / prefix_in / not_prefix 的对照格",
           "让读者看到 rk 变体多一步相似度计算，从而理解它更慢但排序更好"),
          ("tree-ops", "PGrnSearchBuildConditionPrefixRK 挂子过滤器的路径",
           "让读者看到先构造 prefix_rk_search(_key, ...) 串再以 sub_filter 调用，从而理解 rk 排序靠 Groonga 内置函数而不是建新词典")]),

        ("similar/semantic 搜索与向量列",
         "用户用 &~? 或 semantic 选项做相似检索；系统把文本向量化后存进索引列，检索时按 GRN_OP_SIMILAR 比较距离",
         [("layer-graph", "原始文本、向量列与相似度表达式的三层",
           "让读者看到向量作为 Groonga 列存进 sources 表，从而理解相似检索仍走索引扫描路径"),
          ("space-scale", "向量维度与单条记录大小的容量账",
           "让读者看到向量列随维度线性增大，从而理解 maxRecordSize 会被语义列抬高"),
          ("flow-chart", "semantic 选项下 passage/query 前缀的分支",
           "让读者看到段落与查询用不同前缀，从而理解检索文本与待查文本在向量化时分开处理")]),

        ("script 条件与表达式构建",
         "用户用 &` 写 Groonga script 做自定义检索；系统把脚本作为表达式挂进搜索条件",
         [("tree-ops", "script 串解析成表达式树并挂到搜索条件的路径",
           "让读者看到脚本函数与内建算子共用表达式节点，从而理解自定义脚本可以混用普通条件"),
          ("sequence-diagram", "PGrnSearchBuildConditionScript 到 Groonga 执行器再回结果的往返",
           "让读者看到脚本在 Groonga 侧执行、PG 只收结果，从而理解脚本不能访问 PG 私有内存"),
          ("graph-relate", "script 表达式、scoreAccesser 与结果表的引用",
           "让读者看到脚本结果仍写回 searched 表，从而理解 score 收集对脚本一视同仁")]),

        ("condition 条件树与函数下推",
         "用户用 pgroonga_condition 构造条件再传给匹配函数；系统把条件树变成可下推的检索条件",
         [("arch-layers", "SQL 函数层、条件层与搜索层的分层",
           "让读者看到 condition 只是条件的构造与传递，从而理解它不改变底层检索路径"),
          ("tree-ops", "条件节点从 SQL 参数到 Groonga expression 的展开",
           "让读者看到每个子条件追加一个 op 节点，从而理解嵌套条件可以复用同一构建器"),
          ("flow-chart", "条件为空、为常量与为子查询的分支",
           "让读者看到空条件直接走全文检索，从而理解可选条件不会强制构造空表达式")]),
    ]),

    ("C 扫描、排序与打分", [
        ("索引扫描与 PGrnScanOpaque 生命周期",
         "用户执行 WHERE 检索时系统建一个扫描不透明对象，持有词典、游标、排序结果与 ctid 访问器；扫描结束统一释放",
         [("struct-layout", "PGrnScanOpaqueData 中 searched/sorted/indexCursor 的字段布局",
           "让读者看到游标与结果表并列存放，从而理解重扫时哪些对象需要重建、哪些可以复用"),
          ("state-diff", "Init 与 Reinit 前后搜索对象的差异",
           "让读者看到 Reinit 只清结果表与游标、保留 sources 表，从而理解重扫不必重建整张来源表"),
          ("collection-state", "PGrnScanOpaques 链表里在途扫描的集合",
           "让读者看到每个 opaque 挂在全局 dlist 上，从而理解 score 收集能跨函数找到对应扫描"),
          ("trace-path", "从 IndexScanDesc 到 ctidAccessor 取回一行的轨迹",
           "让读者看到先由 cursor 取记录 ID 再按 accessor 取 ctid，从而理解回表不需要再查词典")]),

        ("搜索条件到 Groonga 表达式的构建",
         "系统把 PG 的 ScanKey 转成 Groonga expression：LIKE 转成前缀/相似算子，IN 转成 OR，query 转成语法树",
         [("tree-ops", "PGrnSearchBuildCondition 到具体 Condition 构建函数的派发树",
           "让读者看到先按 strategy 分派再按条件类型细化，从而理解新增操作符只需加一个构建分支"),
          ("trace-path", "一个 LIKE 条件变成 LikeMatch 表达式的轨迹",
           "让读者看到 LIKE 的锚定位置决定用前缀还是包含算子，从而理解前导通配符会退化"),
          ("graph-relate", "ScanKey、PGrnSearchData 与 Groonga expression 的引用",
           "让读者看到 expression 挂在 searchData 上，从而理解条件构建结果随扫描一起释放"),
          ("flow-chart", "条件构建失败与成功的两条出口",
           "让读者看到 PGrnCheck 报错时表达式不进入搜索，从而理解坏条件不会污染结果集")]),

        ("排序与 range search 边界",
         "用户对结果 ORDER BY 或做范围查询时，系统用 min/max border value 限定游标区间，避免全量排序",
         [("curve-plot", "border value 收紧时扫描量与延迟的变化",
           "让读者看到边界越紧游标越短，从而理解范围条件为什么能减少排序成本"),
          ("step-machine", "PGrnFillBorder 从扫描键填入 min/max 边界的推进",
           "让读者看到只有 PGrnIsMeaningfullMaxBorderValue 与 PGrnIsMeaningfullMinBorderValue 判定为真才填，从而理解 NULL 边界不会被当成有效区间"),
          ("state-diff", "设置边界前后 tableCursor 的枚举范围差异",
           "让读者看到游标只在区间内移动，从而理解范围查询不会扫完整张表")]),

        ("score 收集与 pgroonga_score",
         "用户在 SELECT 里调 pgroonga_score 拿匹配得分；系统从扫描对象里按主键或 ctid 反查搜索结果并累加",
         [("trace-path", "score 从 searched 表经 scoreAccessor 回到 SQL 的轨迹",
           "让读者看到先按 grn_id 查 searched 再取 score，从而理解不在搜索结果里的行返回 0"),
          ("layer-graph", "SQL 行、sources 记录与搜索结果表三层",
           "让读者看到同一行可能对应多条搜索记录，从而理解多列主键时为什么要把分数加起来"),
          ("sequence-diagram", "pgroonga_score_row 到 PGrnCollectScore 再回 Datum 的往返",
           "让读者看到每次调用都遍历全局扫描链表，从而理解多个索引同时搜索时分数会叠加"),
          ("matrix-grid", "单列主键、多列主键与 ctid 三种收集路径的对照格",
           "让读者看到三条路径分别用倒排游标、表达式选择与 unpack，从而理解主键形态决定收集方式")]),

        ("custom scan 计划与执行",
         "优化器开启 custom scan 后把索引扫描换成 PGroongaScan 节点，一次节点同时完成检索与排序",
         [("arch-layers", "planner hook、CustomPath、CustomScan 与 CustomExec 四层",
           "让读者看到 PGrnSetRelPathlistHook 只负责加路径、执行由 PGrnExecuteMethods 负责，从而理解计划与执行可独立开关"),
          ("step-machine", "从 PlanCustomPath 到 CreateCustomScanState 再到 Exec 的推进",
           "让读者看到 scanKeySources 在计划期收集、执行期才构建表达式，从而理解参数化路径能被子计划重参数化"),
          ("sequence-diagram", "PGrnExecCustomScan 按游标取行直到耗尽的往返",
           "让读者看到每次 Exec 只取一行、游标状态留在 state 里，从而理解 custom scan 不需要重跑搜索")]),

        ("并行扫描与 DSM 初始化",
         "用户在大表上做检索时系统把扫描状态放进 DSM，让并行 worker 共享同一个 Groonga 搜索结果",
         [("sequence-diagram", "leader 估算 DSM、初始化共享区、worker 挂载的往返",
           "让读者看到 worker 从 shm_toc 取坐标，从而理解并行 worker 不重新执行条件构建"),
          ("collection-state", "PGrnParallelScanAcquire 保护的 scanning 标志当前占用",
           "让读者看到 mutex 内检查 scanning，从而理解两个 worker 不会同时推进同一游标"),
          ("space-scale", "DSM 大小与搜索结果集、行槽的容量关系",
           "让读者看到 EstimateDSMCustomScan 决定共享区上限，从而理解结果过大时并行会退化")]),

        ("sequential search 函数族",
         "用户调用 pgroonga_match_text 等函数走顺序扫描路径；系统按 (indexOID, 属性, 表达式) 缓存 Groonga 临时对象",
         [("collection-state", "grn_hash data 中按 datum key 缓存的搜索对象",
           "让读者看到 key 含 indexOID/attributeIndex/type，从而理解不同列不会共用同一表达式"),
          ("curve-plot", "执行次数达到 vacuumFrequency 时缓存清理的触发点",
           "让读者看到每 100 次清一次未用 datum，从而理解长期连接不会无限累积临时表"),
          ("flow-chart", "useIndex 为真与假时表达式构建的分叉",
           "让读者看到假路径只用临时表做全扫描，从而理解同一函数能在无索引列上工作")]),
    ]),

    ("D 分词、规范化与关键词工具", [
        ("pgroonga_tokenize 分词器",
         "用户调 pgroonga_tokenize 看一句话会被切成哪些词、位置和元数据；系统会临时切换 tokenizer/normalizer",
         [("sequence-diagram", "options 数组解析到 token cursor 再产出 JSON 数组的往返",
           "让读者看到先按名值对设置 lexicon 的模块再开游标，从而理解传错参数名会在生成 token 前就报错"),
          ("struct-layout", "PGrnToken 里 id/value/position/sourceOffset/metadata 的字段段",
           "让读者看到每个 token 同时带位置与源偏移，从而理解高亮能定位回原字符串"),
          ("array-segments", "token JSON 中 value/position/force_prefix_search 与可选段的分段",
           "让读者看到 source location 与 metadata 按存在性追加，从而理解短 token 不输出空字段")]),

        ("pgroonga_normalize 与 normalizer 设置",
         "用户调 pgroonga_normalize 观察规范化结果；系统用临时词典套上指定 normalizer 后输出文本",
         [("flow-chart", "normalizers 为空、单值与多值的分支",
           "让读者看到空值直接返回原文，从而理解不传规范器不是错误而是恒等变换"),
          ("state-diff", "设置 normalizer 前后 lexicon 上 info 的差异",
           "让读者看到 grn_obj_set_info 改写词典属性，从而理解设置会影响后续同一词典上的所有调用"),
          ("graph-relate", "normalize 词典、tokenize 词典与索引词典的关系",
           "让读者看到三个词典各自独立，从而理解临时规范不会改动已建索引")]),

        ("query_expand 同义词扩展",
         "用户建一张同义词表并在查询里用 pgroonga_query_expand；系统把命中的同义词拼成 OR 表达式交给 Groonga",
         [("sequence-diagram", "Groonga 扩展器回调进 PG 查同义词表再拼 OR 串的往返",
           "让读者看到扩展器在 Groonga 求值期间回调 PG，从而理解同义词表用的是 PG 快照而不是 Groonga 自己的数据"),
          ("tree-ops", "同义词数组展开成 (a) OR (b) 表达式的路径",
           "让读者看到文本与数组两种 synonyms 类型走不同展开，从而理解列类型影响表达式形状"),
          ("state-diff", "扩展前后查询串的差异",
           "让读者看到原词被包进括号并追加 OR 分支，从而理解同义词扩展改变的是查询而不是文档")]),

        ("query_extract_keywords 与 keywords 表",
         "用户从一段查询里抽取关键词；系统用临时表与表达式解析查询串，把关键片断写成 jsonb 数组",
         [("collection-state", "临时表 text 列与表达式对象的当前状态",
           "让读者看到两者在初始化时建好、析构时关闭，从而理解重复调用不会泄漏 Groonga 对象"),
          ("trace-path", "查询串到 expression 再到关键词数组的轨迹",
           "让读者看到表达式按 query 语法解析，从而理解抽取结果与 @@ 查询用同一套语法"),
          ("flow-chart", "空查询与非空查询的分支",
           "让读者看到空串直接返回空数组，从而理解不需要构造表达式")]),

        ("query_escape、command_escape 与 escape 系列",
         "用户要把不可信文本拼进查询或命令；系统按查询语法或 Groonga 命令语法分别转义",
         [("matrix-grid", "escape_string/boolean/int/float/timestamp 的对照格",
           "让读者看到标量类型各有专用入口，从而理解命令值不会因文本化而丢失类型"),
          ("trace-path", "输入串经 grn_expr_syntax_escape_query 到输出 text 的轨迹",
           "让读者看到转义只改特殊字符、不改语义，从而理解转义后的查询仍能匹配原词"),
          ("state-diff", "转义前后关键符号的差异",
           "让读者看到空格与括号被加引号，从而理解未转义输入会改变查询结构")]),

        ("highlight_html、snippet_html 与 match_positions",
         "用户要在结果里高亮命中词或取摘要；系统按关键词表算位置，再输出带标签的 HTML",
         [("array-segments", "positions 数组中 byte 与 character 两种偏移段",
           "让读者看到字节位置与字符位置分别计算，从而理解多字节语言不能混用两种位置"),
          ("curve-plot", "摘要长度与截断边缘命中率的变化",
           "让读者看到窗口太窄会漏掉命中词，从而理解摘要宽度要按命中密度选"),
          ("graph-relate", "keywords 表、highlighter 与 XXH3 词哈希的关系",
           "让读者看到缓存键用 XXH3 哈希，从而理解同一组关键词能复用高亮状态")]),
    ]),

    ("E JSONB 全文检索", [
        ("JSONB 索引的三表结构",
         "用户在 jsonb 列上建 pgroonga 索引；系统建 paths/types/values 三张表，把文档拆成路径、类型和值分别索引",
         [("layer-graph", "原始 jsonb、paths/types/values 表与搜索表的四层",
           "让读者看到路径与值分开存，从而理解按字段检索不必扫整篇文档"),
          ("struct-layout", "PGrnJSONBCreateData 里三个表指针与列集合的排布",
           "让读者看到创建数据聚合三个表，从而理解三表必须同建同删"),
          ("graph-relate", "路径 ID、类型 ID 与值 ID 的互相引用",
           "让读者看到值行指向路径与类型，从而理解条件能同时约束字段和值类型")]),

        ("JSONB 值插入与分类型词典",
         "用户插入或更新 jsonb 文档；系统遍历 JsonbIterator，把 string/number/boolean 分别写进各自的词典",
         [("sequence-diagram", "JsonbIterator 事件到三表写入再追加 WAL 的往返",
           "让读者看到每个 WJB_* 事件驱动一次写，从而理解深层嵌套会放大写入次数"),
          ("matrix-grid", "jbvString/jbvNumeric/jbvBool/jbvArray 与词典的对照格",
           "让读者看到不同类型进不同 lexicon，从而理解类型条件能走索引而不是过滤"),
          ("array-segments", "pathIDs、tokenStack 与 valueKey 在插入缓冲中的分段",
           "让读者看到路径 ID 栈随迭代退栈，从而理解嵌套结构的路径能逐层还原")]),

        ("JSONB 搜索条件构建",
         "用户用 @> 或 jsonb 路径条件检索；系统把路径与值条件转成对三表的表达式，再取回匹配文档",
         [("tree-ops", "路径条件与值条件合并成表达式树的路径",
           "让读者看到路径先定位 ID 再约束值，从而理解路径不存在时不会误命中同值字段"),
          ("trace-path", "条件从 SQL 到 values 表再到原始文档的轨迹",
           "让读者看到先查值行再回文档，从而理解 jsonb 检索不是整篇文本匹配"),
          ("flow-chart", "全文用途与结构化用途的分支",
           "让读者看到 isForFullTextSearchOnly 决定建不建类型词典，从而理解选项改变可用查询类型")]),

        ("match_script_jsonb 与 JSONB 函数族",
         "用户在 jsonb 上写更自由的 match/query/script 表达式；四个函数入口共用同一套三表结构",
         [("arch-layers", "四个 SQL 入口、表达式层与三表检索层的依赖",
           "让读者看到函数层只做参数包装，从而理解新增 jsonb 函数不必改表结构"),
          ("state-diff", "match_jsonb 与 script_jsonb 产出的表达式差异",
           "让读者看到 script 走完整 Groonga 脚本、match 走词查找，从而理解两者能力不同"),
          ("matrix-grid", "match/query/script/match_script 的入口对照格",
           "让读者看到四个函数对应不同语法，从而理解选错函数会改变匹配语义")]),
    ]),

    ("F WAL、crash safer 与恢复", [
        ("WAL 写入与批量插入记录",
         "用户写入被扩展记录进自己的 WAL；崩溃后可用函数重放，批量构建时多条写合并成一条记录",
         [("step-machine", "PGrnWALStart 到 InsertStart/InsertKey/InsertColumn 再到 Finish 的推进",
           "让读者看到每段都有成对的 Finish，从而理解中途失败能 Abort 掉不完整记录"),
          ("timeline-gantt", "前台写入、WAL 追加与批量刷盘的时间重叠",
           "让读者看到 bulkInsertWALData 跨整个构建期，从而理解批量模式降低的是记录数不是总字节"),
          ("struct-layout", "PGRN_WAL_ACTION_* 与 msgpack 字段段的布局",
           "让读者看到动作枚举在记录头、值在载荷，从而理解重放时先分派动作再解字段")]),

        ("WAL 自定义资源管理器与启动期 redo",
         "系统用 rmgr id 138 把 Groonga 变更写进 PG 的 WAL 流；启动恢复时由资源管理器在 startup 进程重放",
         [("arch-layers", "PG 恢复框架、自定义 rmgr 与 Groonga 数据库的依赖",
           "让读者看到启动进程用 GRN_WAL_ROLE_PRIMARY 打开库，从而理解 crash safer 必须让位"),
          ("array-segments", "PGRN_WAL_RECORD_* 类型码段与负载布局",
           "让读者看到 0x10–0x90 分段编码不同动作，从而理解老记录能被按码分派"),
          ("sequence-diagram", "rmgr redo 回调到具体记录类型处理再回 PG 的往返",
           "让读者看到 PGrnWRMRedoData 同时带 walRecord 与 db，从而理解 redo 不依赖运行期全局上下文"),
          ("state-diff", "仅启用 WAL 与仅启用资源管理器的差异",
           "让读者看到 PGrnWALResourceManagerIsOnlyEnabled 决定谁负责恢复，从而理解两套机制不会重复重放")]),

        ("crash safer 后台 worker",
         "数据库崩溃后系统用后台 worker 重建 Groonga 库并重索引；刷新按 naptime 周期触发，重索引中断可续做",
         [("timeline-gantt", "写进程登记、worker 刷盘与重索引的时间线",
           "让读者看到 nUsingProcesses 归零才发信号，从而理解活跃写入期间不会刷盘"),
          ("step-machine", "从标记 reindexing 文件到重建库再到清标记的推进",
           "让读者看到标记文件先 fsync 再删库，从而理解再次崩溃后仍能识别未完成重索引"),
          ("sequence-diagram", "写进程请求 flush 与 worker 回执的往返",
           "让读者看到 preparePID 与 pid 分开记录，从而理解准备阶段和执行阶段可分别超时")]),

        ("crash safer 共享状态表与版本兼容",
         "新旧扩展可热升级共存；共享哈希表按版本字段决定是否读写新增成员，锁为空时退回旧布局行为",
         [("struct-layout", "pgrn_crash_safer_statuses_entry 的 pid/preparePID/flushing/计数段",
           "让读者看到新成员 flushStartFailed 放在最后，从而理解老进程读表不会越界"),
          ("state-diff", "版本 0 与版本 1 下同一条目的可读字段差异",
           "让读者看到版本低于 1 时不碰新成员，从而理解热升级不会被新字段破坏"),
          ("matrix-grid", "use/release/start/stop 与锁模式的对照格",
           "让读者看到读用 LW_SHARED、写用 LW_EXCLUSIVE，从而理解并发写进程能安全累加计数"),
          ("flow-chart", "锁不可用时返回 NULL 并跳过新字段的分支",
           "让读者看到老进程没有锁也能继续，从而理解混版本部署不会卡死")]),

        ("standby maintainer 与 wal applier",
         "用户在备机上也能查到同步后的索引；standby worker 拉 WAL，applier worker 按库并行应用",
         [("arch-layers", "主机写 WAL、备机 maintainer 与 applier 的分层",
           "让读者看到两个 worker 各自有独立库名与 naptime，从而理解拉与应用可以分速"),
          ("timeline-gantt", "主机写入、备机拉取与应用的时间重叠",
           "让读者看到备机按周期追平，从而理解查询看到的是稍旧但有界的索引"),
          ("sequence-diagram", "maintainer 发现新位置到 applier 完成应用的往返",
           "让读者看到每库最多 MaxParallelWALAppliersPerDB 个 applier，从而理解多库进度互不影响")]),

        ("WAL SQL 函数族",
         "运维可以手工 apply 某个索引或全部 WAL、查状态、截断或设置已应用位置；函数族覆盖单索引与全局两种粒度",
         [("flow-chart", "apply/status/truncate/set_applied_position 四类函数分支",
           "让读者看到单索引与 All 版本共用同一引擎、只差目标集合，从而理解手工恢复不会另起一套逻辑"),
          ("collection-state", "IndexStatuses 表里各索引的 wal_applied_position 快照",
           "让读者看到位置按索引记录，从而理解跨索引重放进度不会互相覆盖"),
          ("state-diff", "apply 前后 applied position 与 Groonga 数据 states 的差异",
           "让读者看到位置前移且数据可见，从而理解重复 apply 是幂等的")]),
    ]),

    ("G 运维、诊断与权限", [
        ("pgroonga_vacuum 与未用表清理",
         "运维调 pgroonga_vacuum 回收被删除索引留下的 Groonga 表；系统按索引存在性判断哪些表已无主",
         [("flow-chart", "PGrnRemoveUnusedTable 判断保留与删除的分支",
           "让读者看到先查 alias 与索引状态再删，从而理解重建中的索引不会被误清"),
          ("state-diff", "清理前后 Groonga 库中表集合的差异",
           "让读者看到只少了无主表，从而理解 vacuum 不碰活跃索引数据"),
          ("collection-state", "一次清理中已扫描与待删除的表引用集合",
           "让读者看到引用先收集再统一释放，从而理解清理中途报错不会留下半删状态")]),

        ("可写性开关 pgroonga_is_writable/set_writable",
         "运维把扩展切成只读以避免恢复期写入；开关存在 Groonga config 里，按数据库生效",
         [("state-diff", "KEY 设置前后 grn_config 中 pgroonga_writable 的差异",
           "让读者看到只读时写入 false 值、可写时删键，从而理解默认值不需要显式存储"),
          ("flow-chart", "写路径上检查可写性的分支",
           "让读者看到不可写时直接拒绝，从而理解恢复期不会污染 Groonga 库"),
          ("graph-relate", "config 键、PGrnIsWritable 与各写入入口的关系",
           "让读者看到所有写入口共用一个检查，从而理解开关没有旁路")]),

        ("行级安全 RLS 检查",
         "用户在开了 RLS 的表上建 pgroonga 索引；系统检查 RLS 状态并在表达式上下文里定位当前函数调用",
         [("trace-path", "从 PlanState 找到含当前 fcinfo 的表达式上下文的轨迹",
           "让读者看到递归下切 inner/outer/Append 子计划，从而理解嵌套计划里的条件也能识别"),
          ("tree-ops", "EEOP_FUNCEXPR 步骤与 fcinfo 匹配的路径",
           "让读者看到按 fcinfo_data 比对，从而理解同名函数在不同位置不会误匹配"),
          ("flow-chart", "RLS 启用与未启用时的分支",
           "让读者看到 PGrnCheckRLSEnabled 只记录状态，从而理解扩展不改变 PG 的 RLS 策略")]),

        ("list_broken_indexes 与 physical_table_names",
         "运维列出结构损坏的索引，或把分区索引的逻辑名映射到物理表名；两者都走系统目录扫描",
         [("matrix-grid", "broken 判定与锁/列缺失原因的对照格",
           "让读者看到 grn_obj_is_locked 与空列分别计数，从而理解诊断信息能区分故障类型"),
          ("flow-chart", "普通索引与分区索引的物理名展开分支",
           "让读者看到分区索引按 relkind 展开子表，从而理解逻辑名与物理名不是一对一"),
          ("graph-relate", "逻辑索引、分区子索引与 Groonga 物理表的指向",
           "让读者看到参数前缀决定物理表名，从而理解改名后需要同步前缀")]),

        ("alias 与 index status",
         "用户重建索引时旧物理表通过 alias 指向新名；系统同时记录最大记录尺寸和 WAL 应用位置",
         [("graph-relate", "Aliases 表 real_name 列与 Groonga 实际表的关系",
           "让读者看到 config 里指定 alias.column，从而理解旧名查询如何落到新表"),
          ("struct-layout", "IndexStatuses 表 max_record_size 与 wal_applied_position 列段",
           "让读者看到两个状态同表不同列，从而理解索引元数据能一次读出"),
          ("state-diff", "索引重建前后别名指向与状态行的差异",
           "让读者看到别名换指而状态保留，从而理解重建不丢 WAL 进度")]),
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
