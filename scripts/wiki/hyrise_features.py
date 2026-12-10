# -*- coding: utf-8 -*-
"""hyrise 的特性清单与图规划（wiki v2）。

**这份文件与 pgmq_features.py / aerospike_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。hyrise 不是磁盘 B 树数据库，也不是
LSM 存储引擎，更不是 Postgres 的扩展：它是**列式内存数据库**——一张 Table 被
水平切成 Chunk，Chunk 里每列是一个 Segment；Segment 可以是未编码的 ValueSegment，
也可以是 Dictionary / RunLength / FrameOfReference / FixedStringDictionary / LZ4
编码段；编码段的属性向量再走 FixedWidthInteger 或 BitPacking 的 null suppression。
写路径靠 MvccData 的 begin_cid/end_cid/tid 三向量 + CommitID 快照做多版本，
读路径靠 Validate 算子按快照过滤；SQL 经 SQLPipelineStatement 走 parse→LQP→
规则链→PQP，算子按 chunk 切 JobTask 交给每核一个队列的调度器，空闲 worker 会
work steal。卡点集中在「65535 的 chunk 预算」「字典的 NULL 值 id」「压缩向量
的位宽」「Insert 先保留行再写数据的两阶段」「Validate 的可见性布尔式」和
「裁剪链的交集」这些真实代码细节上。

源码锚点（实测自 D:\\opensource-repos\\columnar\\hyrise，repo_scale.py --show hyrise = 99,027 行 / 762 文件，T1-小）：
  src/lib/storage/table.hpp                          307 行 —— Table 字段、concurrent_vector、软约束
  src/lib/storage/chunk.hpp / chunk.cpp              220 / 361 行 —— 段容器、DEFAULT_SIZE、immutable、清理 id
  src/lib/storage/mvcc_data.hpp                       63 行 —— begin/end/tid 三向量与 max_begin_cid
  src/lib/storage/value_segment.hpp                   92 行 —— values + optional null_values
  src/lib/storage/dictionary_segment.hpp              93 行 —— dictionary + compressed attribute vector
  src/lib/storage/reference_segment.hpp               50 行 — 共享 pos_list 的间接层
  src/lib/storage/pos_lists/row_id_pos_list.hpp      145 行 — single-chunk 快捷
  src/lib/storage/encoding_type.hpp                   82 行 — 六种 EncodingType 与支持类型表
  src/lib/storage/dictionary_segment/dictionary_encoder.hpp 113 行 — 字典构建与 NULL value id
  src/lib/storage/frame_of_reference_segment/frame_of_reference_encoder.hpp 125 行 — 分块最小值
  src/lib/storage/run_length_segment/run_length_encoder.hpp 68 行 — values/nulls/end_positions
  src/lib/storage/lz4_segment/lz4_encoder.hpp        420 行 — 预训练字典与 16KB 块
  src/lib/storage/vector_compression/vector_compression.hpp 49 行 — 两种向量压缩
  src/lib/storage/vector_compression/base_compressed_vector.hpp 140 行 — 解压器/迭代器四件套
  src/lib/storage/chunk_encoder.cpp                  220 行 — re-encode 与 early-exit
  src/lib/tasks/chunk_compression_task.cpp            49 行 — 后台编码任务
  src/lib/concurrency/transaction_manager.hpp        106 行 — snapshot_commit_id 与活跃快照集合
  src/lib/concurrency/transaction_context.hpp        217 行 — 六种 TransactionPhase
  src/lib/operators/validate.cpp                     314 行 — 可见性判定与整 chunk 快捷
  src/lib/operators/insert.cpp                       307 行 — 两阶段插入与 commit/rollback 记录
  src/lib/operators/delete.cpp                       192 行 — CAS tid 加锁
  src/lib/operators/table_scan.cpp                   458 行 — impl 选择与 JobTask 阈值
  src/lib/operators/table_scan/column_vs_value_table_scan_impl.cpp 274 行 — 字典早停
  src/lib/operators/table_scan/sorted_segment_search.hpp 341 行 — 有序段二分
  src/lib/optimizer/optimizer.cpp                    358 行 — 规则链与 LQP 校验
  src/lib/optimizer/strategy/chunk_pruning_rule.cpp  308 行 — 谓词裁剪链与交集
  src/lib/optimizer/strategy/index_scan_rule.cpp     117 行 — 索引扫描阈值
  src/lib/scheduler/node_queue_scheduler.hpp         174 行 — 每核队列、work steal、分组
  src/lib/scheduler/task_queue.cpp                    88 行 — 优先级队列与 steal 回退
  src/lib/sql/sql_pipeline_statement.cpp             400 行 — parse/LQP/PQP/执行
  src/plugins/mvcc_delete_plugin.cpp                 201 行 — 逻辑删除 + 物理删除两段式

**与同域前序项目的对照**：
  - postgres 内核不是这里的模型：hyrise 自己实现 MVCC，但用的是 begin_cid/end_cid/
    tid 三个 pmr_vector 与 CommitID 快照，没有 HeapTuple、VACUUM、pd_lower/pd_upper、
    pg_class 或 XID；主核的 MVCC 删除插件是两段式 chunk 清理，不是 postgres 的 vacuum。
  - leveldb 的 LSM / SSTable / compaction / MANIFEST / VersionEdit / MemTable 一个都不用：
    hyrise 是内存列存，段编码是一次性的不可变编码，后台任务叫 ChunkCompressionTask，
    不是 LSM 的 compaction；没有 WAL、MemTable 或 VersionEdit。
  - pg_duckdb 只是把 DuckDB 嵌进 Postgres，不实现列段、编码或自己的执行引擎；
    rabbitmq/pulsar 的队列与 broker 也不是这里的模型。可复用的只有图的形状。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
跨多文件、多次状态跃迁、失败模式多的机制链才进 DEEP。
"""
DEEP = {
    "Table 的水平切分与 chunk 容器",
    "Chunk 的段容器与 DEFAULT_SIZE 预算",
    "ValueSegment 的值与 NULL 分离",
    "ReferenceSegment 的位置列表间接层",
    "EncodingType 与数据类型支持矩阵",
    "DictionaryEncoder 的字典与 NULL 值 id",
    "FixedWidthInteger 与 BitPacking 向量压缩",
    "FrameOfReference 的分块最小值与 offset",
    "RunLength 的三个向量与 end_positions",
    "LZ4 预训练字典与分块压缩",
    "ChunkEncoder 的 re-encode 与 early-exit",
    "auto_select_chunk_encoding_spec 的类型推导",
    "MvccData 的 begin/end/tid 三向量",
    "TransactionManager 的快照分配与提交顺序",
    "TransactionPhase 的六态与冲突回滚",
    "Validate 的可见性布尔式",
    "Validate 的整 chunk 快捷路径",
    "Insert 的两阶段行分配与数据写入",
    "Delete 的 CAS tid 加锁与提交",
    "TableScan 的 impl 选择与无损转型",
    "字典段扫描的上下界与早停",
    "有序段扫描的二分与 NULL 裁剪",
    "PosList 的 single-chunk 快捷与共享",
    "IndexScan 与 PartialHashIndex 的哈希索引",
    "Optimizer 的规则链与 LQP 校验",
    "ChunkPruningRule 的谓词裁剪链",
    "IndexScanRule 的阈值判定",
    "非相关子查询的动态裁剪",
    "NodeQueueScheduler 的每核队列与 work stealing",
    "任务分组与组数自适应",
    "SQLPipelineStatement 的 parse 到执行",
    "MvccDeletePlugin 的两段式清理",
    "软约束与 UCC 发现插件",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 表、Chunk 与列存布局", [
        ("Table 的水平切分与 chunk 容器",
         "开发者建一张表就得到一个 Table：它按行水平切成若干 Chunk，每列在每个 Chunk 里是一个段，行数据按列而不是按行摆",
         [("struct-layout", "Table 的字段声明顺序与 concurrent_vector",
           "让读者看到 _column_definitions、_type、_target_chunk_size 之后才是 tbb::concurrent_vector 的 _chunks，从而理解表元数据与行数据为什么分开存"),
          ("graph-relate", "Table 到 Chunk 到 Segment 的拥有关系",
           "让读者看到 append_chunk 把 Segments 装进 Chunk、Chunk 再进 _chunks，从而理解列存的层级是三层而不是二维矩阵"),
          ("space-scale", "target_chunk_size 与最后一个_chunk 的占用",
           "让读者看到预分配的 ValueSegment 容量由 target_chunk_size 决定，从而理解为什么插入前要先预留行")]),

        ("Chunk 的段容器与 DEFAULT_SIZE 预算",
         "读者能理解为什么一个 Chunk 默认 65535 行、为什么 NULL 要占掉一个值 id 的额度",
         [("struct-layout", "Chunk 的段向量、索引向量与原子标志位",
           "让读者看到 _segments、_mvcc_data、_indexes 与 _is_mutable/_reached_target_size 排在一起，从而理解编码替换与可变性是两种独立状态"),
          ("space-scale", "65535 行与 uint16 字典宽度的预算",
           "让读者看到 DEFAULT_SIZE=65535 且最后偏移留给 NULL，从而理解 100000 会把字典值 id 顶到 32 位"),
          ("matrix-grid", "mutable × reached_target_size 的四种组合",
           "让读者看到只有 reached_target_size 为真且 pending_inserts 归零才进 try_set_immutable，从而理解何时能编码压缩")]),

        ("ValueSegment 的值与 NULL 分离",
         "未编码段把值放一个向量、把 NULL 标记放另一个可选向量；插入时两个向量分开维护",
         [("struct-layout", "ValueSegment 的 _values 与 optional null_values",
           "让读者看到 _null_values 是 optional 且由 _null_value_modification_mutex 保护，从而理解无 NULL 列不付位图开销"),
          ("array-segments", "一行在值向量与 NULL 向量里的两个偏移",
           "让读者看到同一个 chunk_offset 同时索引 _values 和 _null_values，从而理解 set_null_value 不用移动值数据"),
          ("state-diff", "set_null_value 前后两个向量的差异",
           "让读者看到只有 null 位向量变化、值向量保留默认构造值，从而理解 NULL 不是塞进值向量的哨兵")]),

        ("ReferenceSegment 的位置列表间接层",
         "算子不搬数据：输出只带一个 RowID 列表，所有列共享同一份位置列表指向真正的段",
         [("graph-relate", "ReferenceSegment 到 referenced_table 与 pos_list 的指向",
           "让读者看到 _referenced_table、_referenced_column_id 与 _pos_list 三个成员，从而理解多列共享位置列表为什么省内存"),
          ("struct-layout", "ReferenceSegment 的三个成员布局",
           "让读者看到 shared_ptr 持有表、ColumnID 指明列、pos_list 指明行，从而理解引用段自身不存值"),
          ("flow-chart", "segments_share_table_and_positions 的校验分叉",
           "让读者看到 Delete 和 Validate 只查第一个段的位置列表，从而理解为什么要先断言所有段共享同一份位置列表")]),

        ("get_chunk 的空指针与物理删除",
         "读路径拿到 nullptr 时知道这是被 MvccDeletePlugin 物理删掉的 chunk，交给 GetTable 过滤",
         [("flow-chart", "get_chunk 返回 nullptr 后的处理分支",
           "让读者看到注释指明只有 GetTable 负责过滤 nullptr，从而理解其他算子为什么可以直接 Assert 非空"),
          ("trace-path", "从表扫描到 remove_chunk 的轨迹",
           "让读者看到物理删除只在 cleanup_commit_id 设置后进行，从而理解逻辑删除与物理删除不是一步")]),
    ]),

    ("B 段编码与压缩", [
        ("EncodingType 与数据类型支持矩阵",
         "开发者能按列类型选择编码：字符串只能字典或 LZ4，FrameOfReference 只收 int32",
         [("matrix-grid", "六种编码 × 支持数据类型的格子",
           "让读者看到 SUPPORTED_DATA_TYPES_FOR_ENCODING_TYPE 把 FrameOfReference 限制到 int32_t、FixedStringDictionary 限制到 pmr_string，从而理解模板实例化为什么要收窄"),
          ("struct-layout", "SegmentEncodingSpec 的两个字段",
           "让读者看到 encoding_type 加可选 vector_compression_type，从而理解段编码与向量压缩是两层决策"),
          ("flow-chart", "encoding_supports_data_type 的判定分叉",
           "让读者看到 hana::contains 在编译期查表，从而理解非法组合在编译期就失败")]),

        ("DictionaryEncoder 的字典与 NULL 值 id",
         "字典段把值去重排序后存字典，属性向量只存值 id；NULL 被编码成字典大小那个 id",
         [("step-machine", "dense_values→排序去重→属性向量→压缩的推进",
           "让读者看到先收集非 NULL 值、再 sort+unique、再 lower_bound 回填 id，从而理解字典构建为什么分四步"),
          ("struct-layout", "字典、属性向量与 NULL 值 id 的布局",
           "让读者看到 null_value_id 等于 dictionary->size()，从而理解为什么属性向量需要多一位宽"),
          ("state-diff", "编码前后同一行的值表示",
           "让读者看到原值被换成 ValueID、NULL 换成 null_value_id，从而理解谓词比较为什么可以走整数比较")]),

        ("FixedWidthInteger 与 BitPacking 向量压缩",
         "属性向量还能再压：按最大值选固定字节宽或按位打包，点查用解压器、扫描用迭代器",
         [("struct-layout", "压缩向量的四件套：编码器/向量/迭代器/解压器",
           "让读者看到 BaseCompressedVector 同时提供 create_decompressor 与 begin/end，从而理解点查与顺序扫为什么走不同入口"),
          ("space-scale", "固定宽度与位打包的空间占用对比",
           "让读者看到 FixedWidthIntegerVector 按字节对齐而 BitPackingVector 按最大值的位数打包，从而理解后者压缩率更好的代价"),
          ("curve-plot", "max_value 增大时两种压缩的取舍",
           "让读者看到位宽随最大值跳档、压缩率随之变化，从而理解 compress_vector 为什么吃 UncompressedVectorInfo::max_value")]),

        ("FrameOfReference 的分块最小值与 offset",
         "int32 列被切成块，每块记一个最小值，块内只存相对偏移再压缩",
         [("array-segments", "block_minima 与压缩 offset 的分段布局",
           "让读者看到每 BLOCK_SIZE 个值产生一个最小值、offset_values 连续存放，从而理解解压时要按块取回基准"),
          ("struct-layout", "FrameOfReferenceSegment 的三个成员",
           "让读者看到 block_minima、null_values 与 compressed_offset_values 分离，从而理解 NULL 不参与 min/max"),
          ("matrix-grid", "NULL 值与 min/max 计算的交互",
           "让读者看到 NULL 被写成 0 且被替换为 min_value，从而理解为什么 offset 不会溢出 uint32_t")]),

        ("RunLength 的三个向量与 end_positions",
         "重复值列只存每次游程的值、NULL 标记与结束位置，游程内更新 end_positions 而不新增值",
         [("array-segments", "values、null_values、end_positions 的三向量布局",
           "让读者看到相同值只 push 一次、end_positions->back() 被反复覆盖，从而理解游程编码为什么只用三个向量"),
          ("state-diff", "游程内追加一行前后 end_positions 的变化",
           "让读者看到只有末尾位置前进、值向量不动，从而理解 RLE 的追加是常数空间"),
          ("trace-path", "按 chunk_offset 定位游程的查找轨迹",
           "让读者看到 determine_linear_search_offset_distance_threshold 由平均游程长度决定线性/二分切换，从而理解点查不是一律二分")]),

        ("FixedStringDictionary 定长字符串字典",
         "字符串列可以走字典编码，字典本身是一整块定长字符数组而不是指针数组",
         [("struct-layout", "FixedStringVector 的 _chars 与 _string_length",
           "让读者看到 _chars 是连续 pmr_vector<char>、每个 FixedString 靠长度切片，从而理解随机访问不需要解引用指针"),
          ("space-scale", "变长字符串与定长字典的空间对比",
           "让读者看到 max_string_length 决定每条记录占用，从而理解长字符串会推高整体内存"),
          ("graph-relate", "DictionaryEncoder 到 FixedStringDictionarySegment 的分派",
           "让读者看到 encoding==FixedStringDictionary 时改走 FixedStringVector，从而理解同一编码器模板为何有两种输出")]),

        ("LZ4 预训练字典与分块压缩",
         "大字符串段按 16KB 分块压缩，先用 zstd 训练字典，让每个块都能独立解压",
         [("arch-layers", "LZ4 段、块、字典与解压器的分层",
           "让读者看到字典是预训练而非流式累积，从而理解点查只需解压目标块"),
          ("step-machine", "训练字典→分块压缩→记录 last_block_size 的推进",
           "让读者看到 input_size 超过 BLOCK_SIZE 才训练字典，从而理解单块段为什么跳过训练"),
          ("curve-plot", "输入小于 20KB 时训练失败与压缩率的关系",
           "让读者看到数据不足时退化为独立压缩，从而理解这是压缩率而非正确性的取舍"),
          ("flow-chart", "是否有字典的两条压缩分支",
           "让读者看到有字典时块可独立解压、无字典时块独立但比率差，从而理解点查仍然可行")]),
    ]),

    ("C 编码调度与压缩任务", [
        ("ChunkEncoder 的 re-encode 与 early-exit",
         "同一段可以被重新编码：若目标 spec 与当前一致就直接返回，否则走编码器或解编码回 ValueSegment",
         [("flow-chart", "spec 相等与 vector_compression 缺省的两条早退",
           "让读者看到 current_segment_encoding_spec==encoding_spec 时不重编码，从而理解幂等调用不会重复分配"),
          ("state-diff", "Unencoded 重编码前后的段类型",
           "让读者看到 AnySegmentIterable 被手工倒回 ValueSegment，从而理解解编码不是原样恢复"),
          ("step-machine", "replace_segment 原子替换的推进",
           "让读者看到只编码不可变 chunk 且逐个列 replace_segment，从而理解并发读者看到的是旧段或新段")]),

        ("auto_select_chunk_encoding_spec 的类型推导",
         "不知道该用什么编码时，按列数据类型和是否唯一交给自动选择器",
         [("matrix-grid", "数据类型 × unique_columns 的编码选择格",
           "让读者看到 unique_columns(table) 的结果喂给 auto_select_chunk_encoding_spec，从而理解唯一列避免了字典编码"),
          ("flow-chart", "字符串与 int32 的分派分支",
           "让读者看到类型决定可用编码集合，从而理解自动选择不会越界"),
          ("collection-state", "chunk_encoding_spec 按列展开的集合",
           "让读者看到每列一条 SegmentEncodingSpec，从而理解规格与列数必须一一对齐")]),

        ("ChunkCompressionTask 后台编码",
         "最后一个插入者提交后把压缩扔到后台任务，事务不必等编码完成",
         [("sequence-diagram", "deregister_insert→schedule→encode_chunk 的往返",
           "让读者看到任务是在 deregister_insert 归零后才 schedule，从而理解并发插入不会编码半满的段"),
          ("step-machine", "任务里取 spec→检查不可变→逐 chunk 编码的推进",
           "让读者看到任务会跳过已物理删除的 chunk，从而理解清理与压缩并发时不会崩"),
          ("timeline-gantt", "事务提交与后台编码的时间重叠",
           "让读者看到编码在事务返回后继续，从而理解读事务不会阻塞在编码上")]),

        ("Chunk 迁移到 NUMA 内存资源",
         "运维可以把一个 chunk 的段拷到另一个内存节点，带索引则直接拒绝",
         [("graph-relate", "migrate 到新 MemoryResource 的指向",
           "让读者看到新 Segments 用目标 allocator 构造，从而理解迁移后的段归属新节点"),
          ("trace-path", "逐段 copy_using_memory_resource 的轨迹",
           "让读者看到每个段各自拷贝，从而理解迁移不是移动整块内存"),
          ("state-diff", "迁移前后索引集合的差异",
           "让读者看到有索引时直接 Fail，从而理解这不是通用搬迁而是受限操作")]),
    ]),

    ("D MVCC 与事务", [
        ("MvccData 的 begin/end/tid 三向量",
         "每行多出三列隐藏信息：何时插入、何时删除、被谁锁住；向量预分配避免并发扩容",
         [("struct-layout", "begin_cids、end_cids、tids 的并列布局",
           "让读者看到三个 pmr_vector<CopyableAtomic<...>> 与 max_begin_cid/max_end_cid，从而理解可见性判定只需三次下标访问"),
          ("state-diff", "插入提交前后同一 offset 的三元组",
           "让读者看到 begin_cid 从 MAX 变成 commit id、tid 清零，从而理解提交是一次可见性翻转"),
          ("matrix-grid", "tid、begin_cid、end_cid 的组合语义",
           "让读者看到 tid 非零代表未提交锁、end_cid 非 MAX 代表已删除，从而理解冲突检测比较的是 tid")]),

        ("TransactionManager 的快照分配与提交顺序",
         "单例事务管理器发单调递增的事务 id 与快照 commit id，并保证按 id 顺序提交",
         [("sequence-diagram", "new_transaction_context 到 commit 的往返",
           "让读者看到快照 commit id 在 Begin 时复制、提交 commit context 时才推进 last_commit_id，从而理解长事务看到的是旧视图"),
          ("collection-state", "active_snapshot_commit_ids 多重集",
           "让读者看到 get_lowest_active_snapshot_commit_id 取最小快照，从而理解物理删除为什么要等最老事务"),
          ("step-machine", "_try_increment_last_commit_id 的推进",
           "让读者看到只有前序提交都完成才前进，从而理解提交顺序不是完成顺序")]),

        ("TransactionPhase 的六态与冲突回滚",
         "事务从 Active 走到 Committed，冲突时进 Conflicted 并回滚；用户回滚与冲突回滚是两种不同终态",
         [("step-machine", "Active→Committing→Committed 的推进",
           "让读者看到 _prepare_commit 先分配 commit id 再让算子提交记录，从而理解 commit id 是所有行共用的"),
          ("state-diff", "用户回滚与冲突回滚的状态差异",
           "让读者看到 RolledBackByUser 算成功而 RolledBackAfterConflict 算失败，从而理解客户端消息为什么不同"),
          ("flow-chart", "算子失败时的分支",
           "让读者看到 execute 抛异常先 _mark_as_failed，从而理解析构时不会抛出掩盖原异常的二次错误")]),

        ("Validate 的可见性布尔式",
         "可见性被压成一个布尔表达式：快照小于 end_cid，且 begin_cid 与 tid 的比较结果异或",
         [("flow-chart", "is_row_visible 的两项判定分叉",
           "让读者看到 snapshot_commit_id < end_cid 且 ((snapshot >= begin) != (row_tid == our_tid))，从而理解自己插入与别人插入为什么用异或区分"),
          ("matrix-grid", "own_insert 与 past_insert 的真值表",
           "让读者看到四种 tid/begin 组合下哪些行可见，从而理解编译器优化不了的表达式为何手写"),
          ("state-diff", "同一行在两个快照下的可见性",
           "让读者看到快照推进后 past_insert 变真，从而理解读视图由快照而不是当前时间决定")]),

        ("Validate 的整 chunk 快捷路径",
         "不可变且全部提交的 chunk 可以整块复用一个 pos_list，不必逐行查 MVCC",
         [("flow-chart", "_is_entire_chunk_visible 的五个条件",
           "让读者看到 !is_mutable、snapshot>=max_begin_cid、invalid_row_count==0 且无 in-flight delete，从而理解快捷不是随便跳过"),
          ("trace-path", "参考段单 chunk 与多 chunk 的两条路径",
           "让读者看到单 chunk 时直接复用 pos_list、多 chunk 时先算 entirely_visible_chunks 位图，从而理解慢路径为什么还要缓存"),
          ("graph-relate", "Validate 输出指向原表的引用段",
           "让读者看到输出是 TableType::References 的新 Chunk，从而理解过滤不复制值")]),

        ("Insert 的两阶段行分配与数据写入",
         "插入先在锁内保留行并写 tid，再在锁外写值；提交才把 begin_cid 落到 commit id",
         [("step-machine", "保留行→写 tid→扩容段→写值→提交 的推进",
           "让读者看到 acquire_append_mutex 只覆盖第一阶段，从而理解锁持有时间为什么短"),
          ("timeline-gantt", "多个插入并发时的段 resize 重叠",
           "让读者看到反向列顺序 resize 且第一列最后，从而理解新行数何时对外可见"),
          ("state-diff", "提交与回滚时三向量的不同终态",
           "让读者看到提交写 begin_cid、回滚只清 tid 并增加 invalid_row_count，从而理解回滚行不会短暂可见")]),

        ("Delete 的 CAS tid 加锁与提交",
         "删除先把 tid 从 0 CAS 到自己的事务 id；冲突就回滚，提交才写 end_cid",
         [("sequence-diagram", "校验→CAS→提交 end_cid 的往返",
           "让读者看到只有 compare_exchange_tid 成功才继续，从而理解两个事务删同一行必然有一个失败"),
          ("state-diff", "自己插入的行被删除时 tid 的特殊值",
           "让读者看到 tid 被设成 INVALID_TRANSACTION_ID 而不是清零，从而理解本事务也看不到自己删的行"),
          ("flow-chart", "CAS 失败后的两条分支",
           "让读者看到 tid 等于自己是安全路径、否则 _mark_as_failed，从而理解冲突判定不靠重试")]),
    ]),

    ("E 算子与执行引擎", [
        ("TableScan 的 impl 选择与无损转型",
         "同一条 WHERE 会按谓词形状选不同扫描实现；类型不一致时用无损转换而不是硬转",
         [("flow-chart", "create_impl 的谓词形状分派",
           "让读者看到 BinaryPredicate、IsNull、Between 与兜底 ExpressionEvaluator 的分支，从而理解快路径只在形状匹配时生效"),
          ("matrix-grid", "列表达式 × 值的四种扫描实现格",
           "让读者看到 ColumnVsValue、ColumnVsColumn、ColumnLike 与 ColumnIsNull 各占一格，从而理解哪一格会落到慢路径"),
          ("trace-path", "无关联子查询先被解析的轨迹",
           "让读者看到 _resolve_uncorrelated_subqueries 把子查询换成 ValueExpression，从而理解为何能继续走专用实现")]),

        ("字典段扫描的上下界与早停",
         "字典段上先对字典求 lower_bound/upper_bound，再比较 ValueID；全匹配和零匹配都能整块跳过",
         [("tree-ops", "lower_bound 到 search_value_id 的下切路径",
           "让读者看到 _get_search_value_id 按谓词条件选 lower_bound 或 upper_bound，从而理解整数比较如何替代字符串比较"),
          ("matrix-grid", "谓词 × search_value_id 的早停矩阵",
           "让读者看到 _value_matches_all 与 _value_matches_none 各自的条件，从而理解何时 num_chunks_with_early_out 增加"),
          ("state-diff", "NULL 值 id 与谓词比较的差异",
           "让读者看到 Equals/LessThan 用 <false> 模式跳过 NULL 检查，从而理解 NULL 不会误命中")]),

        ("有序段扫描的二分与 NULL 裁剪",
         "带 sort_mode 的段可以先裁掉 NULL 区间，再用 lower_bound/upper_bound 找边界",
         [("tree-ops", "有序段上的 lower/upper bound 下切",
           "让读者看到 _get_first_bound 与 _get_last_bound 对升降序分别处理，从而理解同一套代码覆盖四种排序"),
          ("trace-path", "NULL 区间裁剪后扫描的轨迹",
           "让读者看到 nullable 时先用 lower_bound 缩 _begin/_end，从而理解全 NULL 段为什么直接 early out"),
          ("curve-plot", "谓词选择率与二分收益的关系",
           "让读者看到高选择率时二分省下比较次数，从而理解 num_chunks_with_binary_search 指标的含义")]),

        ("PosList 的 single-chunk 快捷与共享",
         "多列输出共享同一份位置列表；若所有 RowID 落在同一 chunk，只存偏移不存 ChunkID",
         [("struct-layout", "RowIDPosList 私有继承 pmr_vector<RowID>",
           "让读者看到 _references_single_chunk 标志与 Vector 成员，从而理解快捷只是标志位而不是另一套容器"),
          ("graph-relate", "多个 ReferenceSegment 指向同一 pos_list 的图",
           "让读者看到 out_segments 用同一个 filtered_pos_list 构造，从而理解投影列不重复存位置"),
          ("state-diff", "guarantee_single_chunk 前后的访问路径",
           "让读者看到 common_chunk_id 被缓存、之后只取 chunk_offset，从而理解间接层被省掉")]),

        ("IndexScan 与 PartialHashIndex 的哈希索引",
         "表索引是哈希结构，只对 Equals/NotEquals 有效；并发访问和增删用 shared_mutex 保护",
         [("graph-relate", "索引到 ColumnID 与已索引 chunk 集合的指向",
           "让读者看到 get_indexed_chunk_ids 返回 tsl::sparse_set，从而理解索引覆盖的是部分不可变 chunk"),
          ("step-machine", "range_equals_with_iterators 到构造匹配行的推进",
           "让读者看到 IndexScan 把迭代器范围 append 到 matches，从而理解索引查的是位置不是值"),
          ("matrix-grid", "Equals/NotEquals 与其他谓词的可用性格",
           "让读者看到哈希索引只支持等值语义，从而理解范围条件为什么回退到 TableScan")]),

        ("算子按 chunk 起 JobTask 的阈值",
         "小 chunk 直接同步扫，大 chunk 才包装成 JobTask；阈值固定为 500 行",
         [("timeline-gantt", "同步扫描与任务扫描的时间重叠",
           "让读者看到小于 JOB_SPAWN_THRESHOLD 直接调用 lambda，从而理解小表不会被调度开销淹没"),
          ("flow-chart", "chunk 大小是否达到 500 的分叉",
           "让读者看到阈值是 ChunkOffset{500} 而非可配参数，从而理解这是经验值"),
          ("collection-state", "jobs 向量与 output_chunks 的集合",
           "让读者看到任务共享 output_mutex 保护输出，从而理解并发写输出不会互相覆盖")]),
    ]),

    ("F 优化器", [
        ("Optimizer 的规则链与 LQP 校验",
         "优化器按顺序跑二十多条规则，跑完前后校验 LQP 节点归属与列表达式有效性",
         [("step-machine", "规则链逐条 apply 的推进",
           "让读者看到每条规则在 _apply_to_plan_without_subqueries 上原地改 LQP，从而理解规则顺序会影响结果"),
          ("arch-layers", "SQL 翻译、规则层与 PQP 翻译的分层",
           "让读者看到规则只操作 LQP、LQPTranslator 才生成 PQP，从而理解逻辑与物理计划不混在一起"),
          ("flow-chart", "validate_lqp 失败的三类断言",
           "让读者看到 outputs 归属、列表达式过期与输入个数三类检查，从而理解规则写错时会早失败")]),

        ("ChunkPruningRule 的谓词裁剪链",
         "优化器从 StoredTableNode 向上找谓词链，算出每条链能裁掉哪些 chunk",
         [("graph-relate", "谓词链从表节点向上的生长",
           "让读者看到 visit_lqp_upwards 只在 Alias/Sort/Projection/Validate 上继续，从而理解 Join 之后链为什么截断"),
          ("tree-ops", "多输出节点上的递归分叉",
           "让读者看到 outputs().size()>1 时递归继续每条分支，从而理解 OR 分支不会误合并"),
          ("collection-state", "pruned_chunk_id_sets 的集合快照",
           "让读者看到每条链贡献一个 std::set<ChunkID>，从而理解后续要求交集")]),

        ("多谓词链的 ChunkID 交集",
         "只有所有谓词链都判定可裁的 chunk 才真正排除，避免 OR 条件裁掉应返回的行",
         [("matrix-grid", "两条链 × chunk 的裁剪格",
           "让读者看到只有两条链都标记为可裁才进入结果，从而理解 AND 与 OR 的语义差异"),
          ("trace-path", "set_intersection 的推进轨迹",
           "让读者看到 _intersect_chunk_ids 逐集合求交且空集提前返回，从而理解复杂度随链数线性"),
          ("state-diff", "交集前后 StoredTableNode 的 pruned_chunk_ids",
           "让读者看到只写一次且断言原本为空，从而理解重复优化不会叠加裁剪")]),

        ("IndexScanRule 的阈值判定",
         "只有选择率低于 1% 且表超过 1000 行、谓词是等值时才把扫描改成 IndexScan",
         [("flow-chart", "is_index_scan_applicable 的五道门",
           "让读者看到单列索引、单谓词、等值、行数与选择率逐道判定，从而理解哈希索引不会用在范围谓词上"),
          ("curve-plot", "选择率与行数阈值的取舍",
           "让读者看到 selectivity 与 0.01 的边界，从而理解小表为什么宁愿全扫"),
          ("matrix-grid", "等值/非等值与单列/多列索引的适用格",
           "让读者看到多列索引与 NotEquals 之外的条件都不适用，从而理解规则为何保守")]),

        ("非相关子查询的动态裁剪",
         "运行时才知道值的子查询谓词不能在优化期裁 chunk，但可以标记为执行期可裁剪",
         [("sequence-diagram", "优化期标记到执行期裁剪的往返",
           "让读者看到 set_prunable_subquery_predicates 把谓词挂到 StoredTableNode，从而理解值未在优化期求出也能裁剪"),
          ("graph-relate", "谓词出现在所有链才被收集的判定",
           "让读者看到 occurrence_count==chain_count 才加入，从而理解 OR 分支不能裁"),
          ("flow-chart", "相关与非相关子查询的分叉",
           "让读者看到 is_correlated() 为真就跳过，从而理解相关子查询每行的值不同")]),
    ]),

    ("G 调度与 SQL 管线", [
        ("NodeQueueScheduler 的每核队列与 work stealing",
         "每个 NUMA 节点一个 TaskQueue、每个核一个 worker；本地队列空了就去别的节点偷任务",
         [("arch-layers", "拓扑、节点队列与 worker 的分层",
           "让读者看到每个 node 拥有 TaskQueue、每个 CPU thread 绑定一个 worker，从而理解 NUMA 本地性从哪来"),
          ("collection-state", "本地队列与远端队列此刻的任务",
           "让读者看到 steal 会检查 is_stealable 并把不可偷的任务推回，从而理解偷取不会破坏依赖"),
          ("trace-path", "worker 从空本地队列到远端偷取的轨迹",
           "让读者看到找不到任务就睡在本节点信号量上，从而理解空闲线程不会忙等")]),

        ("任务分组与组数自适应",
         "大量小任务会被分组串成依赖链，组数按队列压力和核数在线性区间内调整",
         [("tree-ops", "任务被串成 group_count 条依赖链",
           "让读者看到 _group_tasks 用 round robin 分配，从而理解老 chunk 与新 chunk 不会集中到一条链"),
          ("space-scale", "组数在 0.1×核数与 2×核数之间的缩放",
           "让读者看到 NUM_GROUPS_MIN_FACTOR/MAX_FACTOR 与 MIN_GROUP_COUNT，从而理解小机器也至少 8 组"),
          ("curve-plot", "队列负载与组数的反向关系",
           "让读者看到负载越高组数越少，从而理解高负载时优先降低队列竞争")]),

        ("TaskQueue 的优先级与 steal 回退",
         "队列按优先级分层，pull 从高到低试，steal 遇到不可偷任务就放回原队列",
         [("collection-state", "多级优先队列的快照",
           "让读者看到 _queues 按 priority 索引且 estimate_load 用 2 的幂加权，从而理解高优先级任务为何更贵"),
          ("flow-chart", "steal 命中不可偷任务的回退分支",
           "让读者看到先 push 回队列再 signal，从而理解任务不会因偷取失败而丢失"),
          ("sequence-diagram", "push→semaphore→pull 的往返",
           "让读者看到 try_mark_as_enqueued 失败就静默返回，从而理解重复入队幂等")]),

        ("SQLPipelineStatement 的 parse 到执行",
         "一条 SQL 被懒解析成 LQP、优化后翻成 PQP，再按事务上下文执行并回收指标",
         [("step-machine", "parse→translate→optimize→translate→execute 的推进",
           "让读者看到每个 getter 都先判缓存再计算，从而理解多次调用不会重复解析"),
          ("layer-graph", "SQL 文本、解析树、LQP、PQP 四层表示",
           "让读者看到同一查询在四层各有副本，从而理解优化只动 LQP 层"),
          ("trace-path", "缓存命中时跳过的阶段",
           "让读者看到 lqp_cache 与 pqp_cache 命中后的短路，从而理解慢查询为什么第二次更快"),
          ("state-diff", "自动提交与显式事务的上下文差异",
           "让读者看到 use_mvcc 与 set_transaction_context 的约束，从而理解 autocommit 由语句自己创建上下文")]),

        ("LQP 与 PQP 计划缓存",
         "同一条 SQL 的优化后逻辑计划和物理计划都可以缓存复用",
         [("cache-hierarchy", "SQL 字符串到 LQP/PQP 缓存的层级",
           "让读者看到两个缓存以 _sql_string 为键，从而理解参数化字符串不同会导致不同缓存项"),
          ("state-diff", "首次执行与缓存命中的路径差异",
           "让读者看到命中时跳过 translator 与 optimizer，从而理解缓存命中不重新优化"),
          ("matrix-grid", "LQP 命中而 PQP 未命中的组合",
           "让读者看到两个缓存独立，从而理解只命中一层时仍需走剩余翻译")]),
    ]),

    ("H 清理、约束与统计", [
        ("MvccDeletePlugin 的两段式清理",
         "先逻辑删除把有效行重插到表尾并记 cleanup_commit_id，再等最老快照过去才物理删 chunk",
         [("step-machine", "扫描→逻辑删除→入队→物理删除的推进",
           "让读者看到两个 PausableLoopThread 各跑一段，从而理解清理不阻塞查询"),
          ("timeline-gantt", "逻辑删除与物理删除的时间间隔",
           "让读者看到 lowest_snapshot_commit_id 追上 cleanup_commit_id 才删除，从而理解长事务会延后释放内存"),
          ("flow-chart", "失效比例与最后提交时间两道门槛",
           "让读者看到 DELETE_THRESHOLD_PERCENTAGE_INVALIDATED_ROWS 与 DELETE_THRESHOLD_LAST_COMMIT 都要满足，从而理解热 chunk 不会被选中")]),

        ("软约束与 UCC 发现插件",
         "表上的 key/order/foreign key 约束是 soft 的：只供优化器推理，不强制校验",
         [("matrix-grid", "约束类型与是否强制执行的格子",
           "让读者看到 add_soft_key_constraint 只登记不校验，从而理解约束建错也不会拒绝写入"),
          ("trace-path", "UCC 插件扫描列并登记约束的轨迹",
           "让读者看到插件从唯一值发现候选 key，从而理解优化器拿到的是推断结果"),
          ("graph-relate", "外键约束在两张表上的双向登记",
           "让读者看到 referenced_foreign_key_constraints 存在主表侧，从而理解包含依赖为什么挂在主键表节点上")]),

        ("TableStatistics 与基数估计",
         "表可以挂统计对象，代价估算器用它估计行数，索引规则与连接顺序都吃这个结果",
         [("graph-relate", "Table 到 TableStatistics 到代价估算的指向",
           "让读者看到 set_table_statistics 由表持有、优化器读取，从而理解统计是表级而不是算子级"),
          ("curve-plot", "估计行数与索引选择率阈值的关系",
           "让读者看到 row_count_table 跨过 1000 才有资格用索引，从而理解统计误差会改变计划"),
          ("collection-state", "列统计与 chunk 裁剪统计的集合",
           "让读者看到 chunk_indexes_statistics 与 table_indexes_statistics 分开存，从而理解索引粒度不同")]),

        ("CSV 导入与类型转换",
         "导入器读 CSV 元信息与列类型，按分隔符切字段再转成 AllTypeVariant 写进段",
         [("flow-chart", "元信息键存在与缺省的覆盖分支",
           "让读者看到 assign_if_exists 只在 JSON 含该键时覆盖、否则保留 ParseConfig 默认分隔符，从而理解部分元信息文件为什么仍可解析"),
          ("array-segments", "一行 CSV 字段到列向量的转置布局",
           "让读者看到逐字段转换后再按列写入，从而理解行式输入怎样变成列存"),
          ("state-diff", "文本字段转换为类型值前后的差异",
           "让读者看到字符串被转成强类型值，从而理解类型不符会在转换期报错")]),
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
