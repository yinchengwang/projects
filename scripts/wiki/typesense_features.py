# -*- coding: utf-8 -*-
"""typesense 的特性清单与图规划。

源码锚点（实测自 D:\\opensource-repos\\search\\typesense）：
  include/art.h                  247 行 —— ART：四档节点、art_leaf、token_leaf、fuzzy 搜索声明
  src/art.cpp                  1,533 行 —— ART 插入/删除/模糊搜索/数值区间搜索的实现
  include/index.h                854 行 —— Index：倒排、facets、过滤、排序、同义词、覆盖的所有入口
  src/index.cpp                4,553 行 —— 建索引与查询主流程，前缀/模糊/相邻/geo/分组的编排
  src/collection.cpp           2,557 行 —— Collection：schema、文档增删改、高亮、pinned hits、curation
  src/core_api.cpp             1,348 行 —— REST 路由表、批量导入导出、多搜索、异步响应
  src/collection_manager.cpp     982 行 —— 集合/别名/preset 管理、do_search 参数校验
  src/posting_list.cpp         1,178 行 —— block 分段倒排、iterator、compact 化
  src/id_list.cpp                482 行 —— 过滤用的 block 分段 ID 列表
  src/raft_server.cpp            632 行 —— braft 状态机、快照、选主与读路由
  src/batched_indexer.cpp        331 行 —— 写请求入队、分片持久化、skip index
  include/store.h                294 行 —— RocksDB 封装、merge operator、增量日志
  src/http_server.cpp            846 行 —— h2o 事件循环、deferred 响应、路由注册
  src/tokenizer.cpp              238 行 —— 多 locale 分词、分隔符与符号策略
  src/match_score.cpp 附近的 include/match_score.h 221 行 —— 位置/邻近度打分
  include/topster.h              251 行 —— 固定容量的 Top-K 收集器
  src/adi_tree.cpp               223 行 —— 自适应植入树，用于 search 建议排序
  SCALE.yml 登记：86,112 行 / 97 文件 / T1-小 / 目标 30–45 页

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字
（跨多文件、多次状态跃迁、失败模式多的机制链），**不看挂了几张图**。
"""

# 深页白名单：机制链长、失败模式多、必须跨多文件才能讲清。
DEEP = {
    "自适应基数树的四档节点升级",
    "art_fuzzy_search 的编辑距离剪枝",
    "倒排 posting_list 的 block 分段与压缩",
    "Token 候选枚举与 next_suggestion",
    "score_results 的位置与邻近度打分",
    "一次 search 请求的多阶段流水线",
    "filter 位图与 ID 列表交集",
    "facet 计数与分桶",
    "schema 推断与脏值强转",
    "批量写请求的排队与持久化",
    "Raft 状态机与快照恢复",
    "集合元数据与别名/preset 的持久化",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [
    ("A 自适应基数树与词条索引", [
        ("自适应基数树的四档节点升级",
         "开发者可以让一个 token=>文档 的索引随词条数量从四个孩子平滑长到 256 个孩子，内存不随最大扇出浪费",
         [("struct-layout", "NODE4/16/48/256 四种节点的字段排布",
           "让读者看到四档节点各自的孩子数组与 key 字节的排布差异，从而理解为什么小节点按数组扫、大节点按索引跳"),
           ("state-diff", "子节点从第 4 个涨到第 5 个时的节点换型",
           "让读者看到 add_child4 满后分配 NODE16 并复制头部，从而理解升级为什么要保留 max_score 等聚合字段"),
           ("step-machine", "一次 insert 沿最长公共前缀下降到叶子的路径",
           "让读者看到 check_prefix 与 recursively 插入交替推进，从而理解路径压缩为什么能省掉单孩子链"),
           ("graph-relate", "art_leaf 里 token、values、max_score 三块的指向",
           "让读者看到叶子尾部跟一个变长的 posting 指针、以及候选 token_leaf 如何带着 root_len 和 typo 数，从而理解 ART 为什么既能查词又能带到倒排列表")]),

        ("art_fuzzy_search 的编辑距离剪枝",
         "搜索者输入带错字的词仍能命中正确文档，且代价随允许错别字个数受控而不是全表扫描",
         [("matrix-grid", "两行 DP 矩阵随查询字符推进的格子变化",
           "让读者看到 min_cost 与 max_cost 如何把矩阵中大部分格子判为越界，从而理解剪枝为什么发生在遍历之前"),
           ("flow-chart", "fuzzy_search_state 的插入/删除/替换/匹配四条分支",
           "让读者看到状态机枚举 edit operation 的条件，从而理解 Levenshtein 距离在树上是怎么逐字符累加的"),
           ("tree-ops", "从根到叶的递归里哪些分支被 max_score 剪掉",
           "让读者看到子树 max_score 小于当前阈值就整枝跳过，从而理解聚合分数为什么能减少递归次数"),
           ("state-diff", "prefix=true 与 prefix=false 时同一查询的命中集合",
           "让读者看到前缀模式只算到词尾的代价、非前缀要求结尾也对齐，从而理解「输一半就出结果」的边界在哪")]),

        ("ART 上的精确查找与四路范围搜索",
         "用户可以对数字/日期字段做大于小于与区间过滤，不必把所有数字转成字符串再比对",
         [("arch-layers", "art_search 与 art_int32/64/float_search 的分层",
           "让读者看到四种 comparator 共用同一棵字节树，从而理解数字比较为什么能复用字符串索引结构"),
           ("struct-layout", "数字被编码成有序字节串后的关键位",
           "让读者看到 int 编码保持字典序与数值序一致，从而理解范围扫描为什么可以直接走前缀"),
           ("tree-ops", "range_inclusive_search 在树中沿边界走的路径",
           "让读者看到先找下界叶子再 sibling 扫描到上界，从而理解区间查询为什么只访问相关子树"),
           ("state-diff", "同一 int64 值走 art_search 与 art_int64_search 的结果",
           "让读者看到两路返回同一叶子集合但比较语义不同，从而理解精确与范围过滤不能混用")]),

        ("写 suggest 用的自适应植入树",
         "搜索框可以在用户还没输完时给出按历史查询频次排序的建议词",
         [("tree-ops", "adi_tree_t::index 把一条历史查询拆成前缀链",
           "让读者看到每个前缀节点累计 rank，从而理解建议为什么按加权频次而不是字典序排"),
           ("step-machine", "rank_aggregate 沿键逐字符累加权重的过程",
           "让读者看到每层的 rank 如何传播到叶子，从而理解热门查询为什么能压过冷门长尾"),
           ("flow-chart", "adi_node_t 找不到的分支与 remove 的收缩",
           "让读者看到删除后空节点被回收，从而理解长期运行下建议树不会无限膨胀"),
           ("state-diff", "插入一条高权重查询前后 suggest 列表顺序",
           "让读者看到同一前缀下的建议次序发生变化，从而理解 rank 是排序依据而非展示细节")]),
    ]),

    ("B 倒排列表与集合运算", [
        ("倒排 posting_list 的 block 分段与压缩",
         "运维可以在百万文档下把每个词的文档编号列表压成小块，既能追加也不至于每次插入搬动整条链表",
         [("array-segments", "block_t 的文档 ID 数组与 offset 索引",
           "让读者看到每个 block 存定长 ID 数组和偏移表，从而理解追加新 ID 为什么只动尾部块"),
           ("state-diff", "compact_posting_list_t 与展开 posting_list_t 的字节对照",
           "让读者看到压缩格式丢掉 block 元数据、只留 ID 与偏移，从而理解冷数据为什么能省内存"),
           ("step-machine", "upsert 一个文档 ID 及其词偏移时的块内搬移",
           "让读者看到 insert_and_shift_offset_index 同时挪 ID 与 offset，从而理解词位置为什么不会错位"),
           ("flow-chart", "contains_atleast_one 在压缩/展开两种表示上的分叉",
           "让读者看到两条路径都能判交，从而理解热词与冷词共用同一查询接口")]),

        ("block_intersector 的并行交集",
         "搜索服务可以让多个词组的大列表求交并行化，而不是在单线程里逐个文档比对",
         [("matrix-grid", "按线程切分后的 posting_list 迭代器区间",
           "让读者看到 split_lists 把列表切成 concurrency 份，从而理解各线程为什么能独立扫自己的区段"),
           ("timeline-gantt", "四个 worker 同时推进各自迭代器的时间轴",
           "让读者看到线程只在边界处需要合并，从而理解长列表求交为什么能接近线性加速"),
           ("flow-chart", "intersect 的边界切换与聚合分支",
           "让读者看到局部结果写完后才进入汇总，从而理解并发求交不会重复计数"),
           ("state-diff", "单线程与四线程求交得到的 ID 集合",
           "让读者看到两者结果一致只是路径不同，从而理解并行化不改变语义")]),

        ("or_iterator 的多词并集",
         "用户查询多个同义词时，引擎能把多组倒排列表按 ID 归并成一份去重的候选集",
         [("graph-relate", "多个 posting_list iterator 汇入 or_iterator_t",
           "让读者看到 or_iterator 持有子迭代器数组，从而理解并集为什么要先排序再归并"),
           ("step-machine", "advance_smallest 选出最小 ID 的一轮",
           "让读者看到只有最小 ID 的子迭代器被推进，从而理解归并为什么不会漏掉重复 ID"),
           ("collection-state", "take_id 产出去重后的结果缓冲",
           "让读者看到相同 ID 只进一次结果集，从而理解 OR 语义为什么不是简单拼接"),
           ("state-diff", "intersect 与 or_iterator 对同一组列表的结果差异",
           "让读者看到交集取共同 ID、并集取所有 ID，从而理解词组查询里 AND/OR 的实现分界")]),

        ("过滤用的 id_list_t 分段",
         "用户加一个 filter 条件时，引擎用同样分段的 ID 列表做集合预算，不必为每次过滤重建索引",
         [("struct-layout", "id_list_t::block_t 与 posting_list block 的字段差异",
           "让读者看到过滤列表不带词偏移，从而理解为什么它比倒排列表更轻"),
           ("step-machine", "advance_non_largest 推进多个过滤迭代器",
           "让读者看到每次只推进不是最大的那个 ID，从而理解交集收敛为什么避免重复比较"),
           ("trace-path", "三个过滤条件求交时各迭代器的推进轨迹",
           "让读者看到最短列表先被消耗完就提前结束，从而理解过滤顺序为什么影响延迟"),
           ("state-diff", "compact_id_list_t 与 id_list_t 的互补关系",
           "让读者看到压缩格式用于批量加载、展开格式用于增量更新，从而理解持久化与查询为何分两套")]),

        ("Topster 固定容量收集与排序",
         "搜索者只想要前 20 条结果，引擎可以在整个扫描过程中只保留固定容量的候选而不是全量排序",
         [("struct-layout", "Topster 的 KV 数组与 MAX_SIZE 字段",
           "让读者看到数组按容量预分配、size 只增到上限，从而理解 Top-K 内存为什么与候选总数无关"),
           ("step-machine", "add 一个新候选时的插入与淘汰",
           "让读者看到新分数更差就直接丢弃、更好才挤掉最差，从而理解固定容量怎么保持 Top-K"),
           ("flow-chart", "distinct 分组模式下的去重键判定",
           "让读者看到 getDistinctKeyAt 参与比较，从而理解 group_by 为什么在排序阶段就生效"),
           ("state-diff", "同一批候选在 Topster 内外排序的结果",
           "让读者看到收集阶段只留前 K、最终排序只排这 K 个，从而理解两阶段排序各自的责任")]),
    ]),

    ("C 分词与索引写入", [
        ("多 locale 分词与分隔符策略",
         "开发者可以为中文、日文、西里尔文配置不同分词规则，让同一个查询在不同语言下切词正确",
         [("flow-chart", "Tokenizer::next 按 stream_mode 切分字符",
           "让读者看到 ASCII、CJK、西里尔走不同分支，从而理解 locale 参数为什么影响召回"),
           ("state-diff", "开启/关闭 japanese_localizer 后同一句日文的分词",
           "让读者看到片假名长音是否被并入词，从而理解日文召回差异来自哪里"),
           ("struct-layout", "symbols_to_index 与 token_separators 两张字符表",
           "让读者看到哪些符号保留在词内、哪些被当边界，从而理解邮箱和连字符字段需要分别配置"),
           ("step-machine", "一次 tokenize 返回 token 与 start/end 下标",
           "让读者看到位置信息随 token 一起产出，从而理解高亮与邻近度打分为什么依赖这一步")]),

        ("schema 推断与脏值强转",
         "接入方可以先不写字段类型让引擎自动识别，也可以在类型不匹配时选择丢弃或强转",
         [("flow-chart", "field 类型判定树的 auto/string/int32/float 分支",
           "让读者看到 is_auto 与 is_string 等谓词的先后顺序，从而理解「123」为什么可能进数字索引"),
           ("sequence-diagram", "validate_index_in_memory 到 coerce_* 的强转链",
           "让读者看到每种目标类型走各自的 coerce 函数，从而理解脏值处理为什么是逐字段决策"),
           ("state-diff", "dirty_values=drop 与 coerce 时同一条脏文档的下场",
           "让读者看到前者跳过索引、后者改写后入库，从而理解数据丢失与数据变形的取舍"),
           ("matrix-grid", "字段类型 × 可索引方式的允许矩阵",
           "让读者看到 facet/sort/infix 各自支持哪些类型，从而理解为什么 geopoint 不能直接当 facet")]),

        ("索引写入的字段分派",
         "写入一条 JSON 文档时，引擎会把字符串送进 ART、数字送进 num_tree、地理点送进 geo 索引",
         [("arch-layers", "index_field_in_memory 到各子索引的调用分层",
           "让读者看到不同 field 谓词决定目标索引，从而理解一份文档为什么要写多处数据结构"),
           ("graph-relate", "seq_id 作为 ART 叶子、num_tree、store 的共同键",
           "让读者看到三种索引都指向同一个 seq_id，从而理解删除为什么要按 seq_id 级联"),
           ("step-machine", "iterate_and_index_numerical_field 的数值索引过程",
           "让读者看到 int 与 float 分别编码进 num_tree，从而理解范围过滤为什么能走有序树"),
           ("state-diff", "新增一个字段前后 _get_search_index 的内容",
           "让读者看到新字段的 ART 被建立，从而理解 alter schema 为什么触发重建")]),

        ("删除与重建的文档搬移",
         "运维可以删掉一个文档或一个字段，引擎会把旧文档从所有索引里撤掉而不是留下幽灵结果",
         [("step-machine", "remove 从 ART、num_tree、geo、store 的逐步撤销",
           "让读者看到每条索引按 seq_id 删除，从而理解漏删一处会造成什么搜索异常"),
           ("state-diff", "remove_if_found 前后 seq_id 到 doc_id 的映射",
           "让读者看到映射被清理、seq_id 可能复用，从而理解文档 ID 为什么不能直接当数组下标"),
           ("flow-chart", "scrub_reindex_doc 的 alter 重建分支",
           "让读者看到旧文档与新文档同时存在时如何选择，从而理解 schema 变更期间查询不会读半成品"),
           ("trace-path", "一次字段删除在 geo_array_index 中的清理轨迹",
           "让读者看到 geopoint 数组字段单独按 seq_id 删除，从而理解数组类型为什么需要额外索引")]),
    ]),

    ("D 查询编排与相关性", [
        ("一次 search 请求的多阶段流水线",
         "搜索者发一个带 q/filter/facet/sort 的 URL，引擎按固定顺序完成分词、候选、过滤、打分和分页",
         [("flow-chart", "run_search 从 tokenize 到 Topster 的阶段划分",
           "让读者看到 exact/prefix/fuzzy/infix 各阶段依次贡献候选，从而理解为什么有一个总开关控制耗时"),
           ("sequence-diagram", "Collection::search 到 Index::run_search 的调用链",
           "让读者看到参数在 manager、collection、index 三层间变换形态，从而理解每层的职责边界"),
           ("collection-state", "各阶段候选汇入 Topster 的累积过程",
           "让读者看到前序阶段的结果作为后续阶段的 excluded_ids，从而理解同一文档为什么不会被重复计分"),
           ("trace-path", "一份带 typo 的查询在 exact→prefix→fuzzy 三段的轨迹",
           "让读者看到只有 fuzzy 段产生新候选，从而理解精确命中为什么优先展示")]),

        ("Token 候选枚举与 next_suggestion",
         "引擎能在一次查询里枚举多个可能的纠错组合，再按 cost 从低到高逐个尝试",
         [("tree-ops", "token_candidates_vec 中每个 token 的候选叶子树",
           "让读者看到每个 token 各自维护一个候选数组，从而理解多词纠错为什么是笛卡尔积而非单链"),
           ("step-machine", "next_suggestion 选出最小 cost 组合",
           "让读者看到状态向量逐维递增、总 cost 随之变化，从而理解「先试便宜的」怎么实现"),
           ("flow-chart", "find_across_fields 的跨字段聚合分支",
           "让读者看到候选先按字段再合并，从而理解多字段搜索为什么不会把同一次匹配算作多个文档"),
           ("state-diff", "两轮 suggestion 的 token 组合与总 cost",
           "让读者看到第二轮换了一个更贵的纠错，从而理解穷举顺序怎么影响首屏结果")]),

        ("score_results 的位置与邻近度打分",
         "搜索结果能把「词出现得早、词彼此靠近、静态权重高」的文档排在前面",
         [("array-segments", "token_positions_t 中每个词的偏移数组",
           "让读者看到每个命中词带一组位置，从而理解邻近度计算为什么需要完整位置序列"),
           ("step-machine", "get_match_score 的滑动窗口扫描",
           "让读者看到窗口在每个词的位置上滑动、累计距离分，从而理解「相邻词加分」的具体算法"),
           ("state-diff", "两份命中集合在偏移相同/不同时的分数",
           "让读者看到只有位置分布不同也会换序，从而理解文本相关性不是简单计数"),
           ("matrix-grid", "匹配词数 × 邻近度 × 静态分 的合成分解",
           "让读者看到三路分数如何加权，从而理解 default_sorting_field 为什么能干预文本排序")]),

        ("filter 位图与 ID 列表交集",
         "用户可以用多个等值/范围条件收窄结果，引擎用集合运算而不是逐文档扫描 JSON",
         [("graph-relate", "num_tree 范围结果与 ART 精确结果的汇合",
           "让读者看到两类条件产出不同的 ID 集合，从而理解 filter 求值为什么必须先统一表示"),
           ("tree-ops", "范围过滤在 num_tree 上的有序扫描路径",
           "让读者看到 range_inclusive_search 沿 key 顺序迭代，从而理解范围条件为什么比全表比较快"),
           ("collection-state", "do_filtering 维护的 filter_ids 缓冲",
           "让读者看到缓冲在多个条件间被反复收窄，从而理解 AND 语义为什么等价于逐次求交"),
           ("state-diff", "filter_curated_hits 开关前后的 curated 结果",
           "让读者看到置位时 curated 先于过滤，从而理解置顶结果是否会绕过 filter")]),

        ("facet 计数与分桶",
         "电商搜索里用户想看每个品牌有多少命中，引擎能在一次扫描里同时算出所有分面计数",
         [("struct-layout", "facet_count_t 的 count 与 highlighted 字段",
           "让读者看到计数与展示值分开存，从而理解 facet 查询为什么能返回带高亮的命中"),
           ("step-machine", "compute_facet_stats 对每条命中累加计数",
           "让读者看到按 field 哈希定位桶再自增，从而理解一次扫描为什么能产出所有 facet"),
           ("flow-chart", "facet_query_t 带 typo 时的二次模糊查找",
           "让读者看到 facet 值也走 ART 模糊搜索，从而理解「品牌名打错也能聚合」的实现路径"),
           ("matrix-grid", "group_by_fields 与 facet 的交叉计数",
           "让读者看到分组键与分面键交叉成二维表，从而理解 group_limit 为什么在 facet 前生效")]),

        ("地理点过滤与距离排序",
         "用户搜索附近店铺时，引擎用 geo 哨兵值和距离编码把二维位置压进可排序的整数",
         [("struct-layout", "geopoint 被编码为经纬度交错整数",
           "让读者看到位交错让相近点数值也相近，从而理解一维排序为什么能近似二维邻近"),
           ("space-scale", "geo_sentinel_value 与真实距离值的区间",
           "让读者看到哨兵值先把命中筛出来再精排，从而理解距离排序为什么分两阶段"),
           ("step-machine", "exclude_radius 与 geo_precision 的换算",
           "让读者看到半径字符串被转成米数与精度，从而理解排序表达式里的参数从哪来"),
           ("state-diff", "geo_array 字段与单 geo 字段的过滤结果",
           "让读者看到数组字段额外查 geo_array_index 精确判定，从而理解近似排序为什么需要精确兜底")]),

        ("同义词与查询覆盖",
         "运营可以把 iphone 和 apple phone 配成同义词，让用户输入任一个都能命中另一组文档",
         [("graph-relate", "SynonymIndex 的词组哈希到同义词条目的映射",
           "让读者看到词组被哈希成一个 key，从而理解多词同义词为什么不能按单词展开"),
           ("step-machine", "synonym_reduction_internal 的递归替换",
           "让读者看到替换后的词组继续参与 reduction，从而理解链式同义词会不会无限展开"),
           ("flow-chart", "check_for_overrides 的 exact/包含匹配分支",
           "让读者看到查询被 curate 成新词再搜索，从而理解置顶/屏蔽为什么能改写用户原始 query"),
           ("state-diff", "同义词开启前后一次查询的候选集",
           "让读者看到多了另一组文档的 ID，从而理解同义词是扩召回而不是改排序")]),

        ("高亮与 pinned/drop 结果编排",
         "运营可以把指定文档钉在搜索结果前三，同时把某些结果从首屏移除",
         [("step-machine", "parse_pinned_hits 把位置键映射到文档 ID",
           "让读者看到位置编号解析成 map，从而理解一个位置为什么能钉多篇"),
           ("collection-state", "curated_topster 与常规 Topster 的合并",
           "让读者看到置顶集先占位、其余结果填剩余槽，从而理解 pinned 为什么不影响后续排序"),
           ("flow-chart", "highlight_text 对 infix 与全字段的分叉",
           "让读者看到不同字段走不同高亮策略，从而理解子串命中为什么也能被标出"),
           ("state-diff", "drop_hits 生效前后的最终列表",
           "让读者看到被屏蔽文档从结果消失，从而理解它和 filter 的区别在于作用阶段")]),
    ]),

    ("E REST API 与批量写入", [
        ("REST 路由表与请求分发",
         "Web 应用可以直接用 HTTP 调 collections/documents/search，不必嵌入客户端库",
         [("arch-layers", "h2o 事件循环到 core_api 处理函数的分层",
           "让读者看到 route_hash 把 URL 映射到 handler，从而理解新增端点为什么要两边注册"),
           ("matrix-grid", "HTTP 动词 × 路径 到 handler 的映射矩阵",
           "让读者看到 GET/POST/PATCH/DELETE 各自的落点，从而理解同一路径为什么能有多种操作"),
           ("sequence-diagram", "一次 GET search 从 accept 到 stream_response",
           "让读者看到请求在异步链条上传递，从而理解长查询为什么不会阻塞 h2o 线程"),
           ("flow-chart", "handle_authentication 在分发前的位置",
           "让读者看到鉴权先于业务 handler，从而理解无 key 请求为什么拿不到任何数据")]),

        ("批量写请求的排队与持久化",
         "导入十万条文档时，API 先把写请求落盘再异步建索引，避免高峰把内存索引拖垮",
         [("sequence-diagram", "post_import_documents 到 BatchedIndexer::enqueue 的链路",
           "让读者看到请求被切成 chunk 后入队，从而理解导入为什么返回的是「已接受」而非「已可搜」"),
           ("struct-layout", "req_res_t 的 chunk 计数与 prev_req_body",
           "让读者看到请求状态和未完成 JSON 片段与 queued_writes 计数一起存，从而理解半条文档为什么能跨 chunk 拼接"),
           ("timeline-gantt", "多个队列与 worker 线程的时间轴",
           "让读者看到每个队列独立推进、can_wait 才阻塞，从而理解写入吞吐怎么随线程数扩展"),
           ("flow-chart", "skip_index 设置前后的坏日志重放",
           "让读者看到出错的 raft 日志被跳过，从而理解一次坏写为什么不会让节点反复崩溃")]),

        ("RocksDB Store 的封装与增量日志",
         "节点重启后能从磁盘恢复所有文档和集合元数据，不必重新导入",
         [("struct-layout", "store.h 中 key 编码与 UInt64AddOperator",
           "让读者看到 seq 号用 merge operator 累加，从而理解并发计数为什么不需要读改写"),
           ("flow-chart", "get_updates_since 的起点与上限判定",
           "让读者看到从给定 seq 开始扫描到 max_updates，从而理解复制追赶为什么有界"),
           ("sequence-diagram", "create_check_point 到 snapshot 路径的落盘",
           "让读者看到 checkpoint 复用 RocksDB 一致性视图，从而理解快照为什么不影响在线写入"),
           ("state-diff", "reload 前后 store 中文档键的内容",
           "让读者看到 clear_state_dir 时旧数据被丢弃，从而理解恢复为什么要区分快照与空库")]),

        ("Raft 状态机与快照恢复",
         "多节点部署时写请求只在 leader 提交，follower 通过 apply 日志保持索引一致",
         [("arch-layers", "braft Node、ReplicationState、BatchedIndexer 的层次",
           "让读者看到状态机只接收日志、索引在下游完成，从而理解共识层与搜索层为什么解耦"),
           ("sequence-diagram", "写请求从 leader write 到 follower on_apply",
           "让读者看到 request 被序列化进日志再反序列化回放，从而理解 follower 为什么不直接执行 HTTP"),
           ("step-machine", "on_snapshot_save 写快照文件的步骤",
           "让读者看到先 flush store 再写元数据，从而理解快照为什么能作为恢复基线"),
           ("flow-chart", "read 判定 leader 与 follower 的分流",
           "让读者看到 follower 只能读、写要转发 leader，从而理解读写路由与一致性边界")]),

        ("API Key 与集合级鉴权",
         "管理员可以给不同应用发只读 key，由 AuthManager 限制它只能访问某些集合",
         [("struct-layout", "api_key_t 的 actions 与 collections 字段",
           "让读者看到 key 同时带动作白名单和集合白名单，从而理解作用域是怎么表达的"),
           ("flow-chart", "auth_against_key 的逐 action 匹配",
           "让读者看到先查 action 再查 collection，从而理解越权请求在哪一步被拒"),
           ("sequence-diagram", "authenticate_parse_params 把权限注入 req_params",
           "让读者看到 scoped key 被展开成参数，从而理解下游 handler 为什么不用再次鉴权"),
           ("state-diff", "search-only key 与 admin key 对同一请求的结果",
           "让读者看到前者只能读、后者能写，从而理解最小权限怎么配置")]),

        ("集合元数据与别名/preset 的持久化",
         "开发者可以用 alias 指向新集合做无缝切换，把一组搜索参数存成 preset 复用",
         [("graph-relate", "collection 名、symlink key、preset key 的命名空间",
           "让读者看到三类元数据共用 Store 但 key 前缀不同，从而理解为什么不会互相覆盖"),
           ("step-machine", "upsert_symlink 写别名并解析到集合",
           "让读者看到别名先写元数据、查询时再 resolve，从而理解切换为什么不需要改客户端"),
           ("state-diff", "alias 切换前后的查询落点",
           "让读者看到同一 alias 指向不同 collection，从而理解零停机迁移的实现"),
           ("flow-chart", "create_collection 的字段校验与默认排序字段检查",
           "让读者看到先校验字段类型再写元数据，从而理解坏 schema 为什么不会进入运行态")]),
    ]),

    ("F 配置、指标与运维", [
        ("配置单例与启动参数",
         "运维可以通过文件或命令行设置数据目录、监听端口、主从关系和健康延迟阈值",
         [("struct-layout", "Config 单例的字段分组",
           "让读者看到数据目录、网络、SSL、日志参数聚在一起，从而理解配置为什么集中在一处读取"),
           ("flow-chart", "cmdline.h 解析参数覆盖配置文件的顺序",
           "让读者看到命令行值最后生效，从而理解容器里为什么能用环境变量覆盖默认配置"),
           ("state-diff", "healthy_read_lag 阈值调整前后的健康判定",
           "让读者看到同一个复制延迟在两种阈值下结论不同，从而理解告警灵敏度怎么调"),
           ("graph-relate", "Config 被 CollectionManager/Raft/HttpServer 读取的方向",
           "让读者看到多个模块从同一单例取值，从而理解改配置为什么要重启才全量生效")]),

        ("系统指标与应用指标",
         "运维可以用 /metrics 看内存、请求延迟和写入队列长度，定位搜索变慢的原因",
         [("struct-layout", "system_metrics 与 app_metrics 各自的计数项",
           "让读者看到 CPU/内存/请求数分两张表，从而理解两类指标的采集频率为何不同"),
           ("space-scale", "索引内存占进程内存的比例视图",
           "让读者看到 ART、posting、num_tree 各占多少，从而理解 max_memory_ratio 阈值怎么定"),
           ("flow-chart", "get_metrics_json 的采集与序列化",
           "让读者看到先取快照再序列化，从而理解指标读取为什么不会阻塞写路径"),
           ("curve-plot", "写入队列长度与滞后时间的变化",
           "让读者看到导入期间队列上涨、停止后回落，从而理解积压与延迟的关系")]),

        ("慢请求日志与搜索超时",
         "开发者可以设置 slow request 阈值，把超过阈值的查询单独记录用于优化",
         [("flow-chart", "exectime 计时与 log_slow_requests_time_ms 比较",
           "让读者看到计时跨越整个搜索流程，从而理解慢日志为什么不会漏掉某个阶段"),
           ("sequence-diagram", "耗时统计从 Index 冒泡到 HTTP 响应的路径",
           "让读者看到耗时字段被塞进响应，从而理解客户端为什么能看到 took 值"),
           ("state-diff", "开启与关闭 slow log 时同一查询的日志输出",
           "让读者看到只有超阈值才落盘，从而理解高频查询不会被日志拖慢"),
           ("curve-plot", "search_cutoff_ms 与 P99 延迟的关系",
           "让读者看到超时截断压低长尾，从而理解结果不完整是可接受的代价")]),

        ("快照与导出导入",
         "运维可以用 /snapshot 触发全量备份，也可以用 export/import 在集群间搬数据",
         [("step-machine", "post_snapshot 触发 do_snapshot 的步骤",
           "让读者看到先暂停写入再建检查点，从而理解快照为什么是某一时刻的一致视图"),
           ("sequence-diagram", "get_export_documents 分页扫描 store",
           "让读者看到按 seq 游标分批读出，从而理解大集合导出为什么不会撑爆内存"),
           ("state-diff", "导入前后 seq_id 计数器的值",
           "让读者看到导入更新计数器，从而理解新写入为什么不会覆盖导入文档"),
           ("flow-chart", "post_vote 触发选主的分支",
           "让读者看到强制投票只在成员变更时使用，从而理解误用会导致短暂不可用")]),
    ]),
]


def totals():
    pages = figs = deep = 0
    for _g, items in GROUPS:
        for feat, _cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    std = pages - deep
    return dict(pages=pages, figs=figs, deep=deep, std=std,
                words=deep * 6800 + std * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
