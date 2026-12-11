# -*- coding: utf-8 -*-
"""leveldb 的特性清单与图规划（wiki v2）。

**这份文件与 sqlite_vec_features.py / hnswlib_features.py / faiss_hnsw_features.py
同构但条目零复用**：可迁移的只有三条颗粒度判据与 17 类骨架。leveldb 不是
向量索引，而是一套 LSM-tree 存储引擎——主线是"写入先进 WAL 再进 skiplist
memtable → 冻结成 immutable → 落成 SSTable → 后台 compaction 逐层归并"，
卡点集中在 log 分块、InternalKey 排序、版本元数据提交、多版本读和
compaction 的丢弃规则上。17 类骨架照用，特性条目一条都没有从向量项目搬。

源码锚点（实测自 D:\\opensource-repos\\key-value\\leveldb，行数两种口径都记）：
  db/db_impl.cc            1,579 行（非空 1,417）—— Write/Get/恢复/后台调度/
                              MakeRoomForWrite/DoCompactionWork 全部主流程
  db/version_set.cc        1,569 行（非空 1,408）—— Version/VersionSet/Compaction、
                              LogAndApply、PickCompaction、Finalize 打分
  db/repair.cc               451 行（非空   412）—— RepairDB 重建 descriptor
  db/c.cc                    565 行（非空   473）—— C API 的不透明句柄与 errptr
  db/write_batch.cc          150 行（非空   126）—— WriteBatch 12 字节头与变长记录
  db/dbformat.cc / .h        136 / 224 行      —— InternalKey、sequence+type 打包
  db/skiplist.h              380 行（非空   323）—— memtable 的跳表与无锁读
  db/memtable.cc             138 行（非空   120）—— Arena 中的 entry 编码与 Seek
  db/log_writer.cc           111 行（非空    92）—— 32KB 分块与四种 record 类型
  db/log_reader.cc           274 行（非空   239）—— 校验、重同步、损坏跳过
  db/version_edit.cc         258 行（非空   232）—— MANIFEST 记录的 tag 编码
  db/table_cache.cc          120 行（非空   104）—— 表级缓存 miss→Open→Insert
  table/table_builder.cc     280 行（非空   245）—— data/index/meta/footer 顺序写
  table/table.cc             271 行（非空   242）—— footer 解析、bloom 查询、块缓存
  table/block_builder.cc     107 行（非空    94）—— 重启点与前缀压缩
  table/block.cc             293 行（非空   260）—— 重启点数组与二分查找
  table/filter_block.cc      106 行（非空    88）—— 2KB 分段 filter 与偏移数组
  table/format.cc            164 行（非空   148）—— BlockHandle/Footer/CRC trailer
  table/merger.cc            191 行（非空   166）—— MergingIterator 多路归并
  table/two_level_iterator.cc 171 行（非空   146）—— index→data 两级游标
  util/cache.cc              421 行（非空   371）—— LRUHandle/HandleTable/LRUCache
  util/bloom.cc               92 行（非空    75）—— 双哈希 k 次探测
  util/crc32c.cc             380 行（非空   350）—— 表块与 log record 的校验
  以上为核心文件；clone-ready-projects.md / SCALE.yml 登记全仓
  26,014 行 / 125 源码文件 / T0-微档 / 目标 20–30 页。本清单 31 条。

**与前面三个向量项目的对照**：
  - faiss HNSW 的 RaBitQ / Panorama / Cagra / 2Level、hnswlib 的
    SpaceInterface / pickle / 删除标记槽位、sqlite-vec 的 vec0 / IVF /
    DiskANN / rescore 都不是 leveldb 的机制，一条都没搬。
  - 同构可复用的只有图的形状：sqlite-vec 的影子表 blob 分段 ≈ 这里的
    SSTable block / log record 分段（array-segments）；hnswlib 的层图 ≈
    这里的 LSM 七层与跳表多层（layer-graph）；faiss 的候选池 ≈ 这里的
    writers_ 队列与 LRU 两链表（collection-state）；三家的参数取舍 ≈
    这里的 write_buffer_size / bits_per_key / block_size（curve-plot）。
  - LSM 独有、向量项目里没有的：WAL 先行与 log 分块、immutable memtable
    切换、VersionEdit/MANIFEST/CURRENT 元数据链、InternalKey 的
    (user_key, sequence, type) 排序、compaction 的 snapshot 丢弃规则、
    按 key 范围重叠处理、RepairDB 从 SSTable 反推 descriptor。
  - 特别提醒：leveldb 自己有 log/WAL 与 sequence number，这些不是串词；
    但 "MVCC" 这类别的存储引擎术语不在这里使用，按 leveldb 自己的
    Snapshot + sequence 语义讲。

深页判据按设计文档 §3.2：只看"怎么实现的"是否真需要 ≥2,500 字
（跨多文件、多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨三四个文件才能讲清。
DEEP = {
    "一次 Put 先写 log 再进 memtable：WAL 先行",
    "MemTable 的 skiplist + Arena：内存里的有序索引",
    "log record 的 32KB 分块与四种类型",
    "memtable 切换与 L0 写 slowdown / stop",
    "MANIFEST / CURRENT / VersionEdit：版本元数据的持久化",
    "VersionSet / Version 链表与 LogAndApply：一次元数据提交",
    "InternalKey 与 InternalKeyComparator：同 user key 按 sequence 降序",
    "SSTable 文件布局：data / metaindex / index / footer 与 CRC trailer",
    "BlockBuilder 的重启点与前缀压缩",
    "Bloom filter：bits_per_key 与双哈希 k 次探测",
    "Get 全路径：memtable → immutable → TableCache → 逐层 SSTable → bloom 跳过",
    "DBIter：同 user key 多版本折叠与删除标记",
    "PickCompaction 与 level 选择：trivial move 与输入重叠扩展",
    "DoCompactionWork 的丢弃规则：旧版本、base level、删除标记",
    "DB::Open 恢复：读 MANIFEST、重放 log、跳过损坏记录",
    "RepairDB：扫描全部 SSTable 重建 descriptor",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 入口、配置与批量写", [
        ("C++ 与 C 双入口：打开一个持久化有序 map",
         "应用可以用 DB::Open 拿到一个线程安全的持久化键值引擎，C 程序则用 leveldb_open 和手工管理的 errptr 接入同一套实现",
         [("arch-layers", "C++ 公共头、C 包装层与 DBImpl 的依赖方向",
           "让读者看到 DB 接口、leveldb_* 不透明句柄和 DBImpl 三层谁调谁、谁不反向依赖，从而理解换语言绑定不需要重写存储引擎"),
          ("graph-relate", "leveldb_open 到 DBImpl 的句柄解包链",
           "让读者看到每个 leveldb_* 结构体只包一个 rep 指针、iterator 与 snapshot 各自有独立句柄，从而理解 C 侧为什么要分别销毁这些对象"),
          ("flow-chart", "Status 返回码与 errptr 两条错误通路",
           "让读者看到 C++ 侧靠 Status 对象、C 侧靠 errptr 字符串且调用方必须检查，从而理解不检查 errptr 会把失败当成静默成功")]),

        ("Options 旋钮：write_buffer_size / block_size / max_open_files 的取舍",
         "开发者可以在打开数据库时调节内存缓冲、块大小、压缩与文件描述符预算，而不改一行存储引擎代码",
         [("struct-layout", "Options 里行为参数与性能参数的两段字段",
           "让读者看到 create_if_missing / comparator / env 与 write_buffer_size / block_cache / filter_policy 分列，从而理解哪些参数错一次就打不开库、哪些只影响速度"),
          ("curve-plot", "write_buffer_size 从 4MB 增大时的写入吞吐与恢复时长",
           "让读者看到缓冲越大批写越快但重放 log 越久，从而理解 bulk load 之后第一次 Open 会明显变慢"),
          ("space-scale", "block_size 与一个 SSTable 内 data block 的数量",
           "让读者看到 4KB 默认块与更大块如何改变索引项数量，从而理解块大小实际在调索引体积与随机读粒度"),
          ("flow-chart", "filter_policy 为空时 table_builder 跳过 filter block",
           "让读者看到 Rep 构造函数按 filter_policy 是否为 nullptr 决定建不建 FilterBlockBuilder，从而理解没配布隆过滤器就不会多写一段元数据")]),

        ("WriteBatch：12 字节头加变长记录与原子应用",
         "应用可以把多次 Put/Delete 装进一个批次一次提交，同一 key 在批次里的最后写入决定最终值",
         [("struct-layout", "WriteBatch::rep_ 的 8 字节 sequence 加 4 字节 count",
           "让读者看到固定头后面才跟记录、count 写在偏移 8，从而理解 Iterate 为什么先按 kHeader 切头再逐条解"),
          ("array-segments", "rep_ 数据区按 count 切成 kTypeValue / kTypeDeletion 变长段",
           "让读者看到每条记录由 1 字节 tag 加一到两个 varint 前缀字符串组成，从而理解同一批次能混放写和删除"),
          ("step-machine", "Put / Delete 追加时 count 递增与 tag 入列",
           "让读者看到每次追加先 SetCount 再 push tag 和长度前缀串，从而理解 count 与实际记录数不一致会被判为 Corruption"),
          ("flow-chart", "Iterate 遇到未知 tag 或错 count 的失败出口",
           "让读者看到 tag 不在 kTypeValue/kTypeDeletion 时立刻返回 Corruption，从而理解畸形批次不会半途应用到 memtable")]),
    ]),

    ("B 写入主路径", [
        ("一次 Put 先写 log 再进 memtable：WAL 先行",
         "开发者发一次写请求后，即使进程在落 SSTable 前崩溃，重开数据库也能从 log 重放出这次修改",
         [("sequence-diagram", "DBImpl::Write 从取号到 log、memtable、唤醒下一个写者的往返",
           "让读者看到 AddRecord、可选 Sync、InsertInto 三步都在解锁区间内完成且由队首写者独占，从而理解为什么崩溃后只可能丢整个未落盘的批次"),
          ("state-diff", "批次写入前后 log 文件与 memtable 各多出什么",
           "让读者看到 log 追加一条物理记录、memtable 里每个操作各成一条带 sequence 的 entry，从而理解同一批次的两份表示为何必须同序"),
          ("step-machine", "一次 Write 的取号、合并、写 log、插 memtable、递增 LastSequence 五步",
           "让读者看到 SetSequence 在写 log 之前、SetLastSequence 在插入之后，从而理解崩溃重放时不会重复占用同一个序号"),
          ("graph-relate", "Writer、Writers 队列、log::Writer、MemTable 与 VersionSet 的拥有关系",
           "让读者看到写者只经队列拿批次、log 与 memtable 由 DBImpl 独占持有，从而理解并发写为什么不需要给 memtable 单独加锁")]),

        ("Writer 队列与 BuildBatchGroup：并发写合并与 sync 分组",
         "多个并发写者可以合并成一次 log 追加，但声明 sync 的写者不会被塞进非 sync 批次里",
         [("collection-state", "writers_ 双端队列此刻排了谁、队首是谁",
           "让读者看到每个 Writer 带 batch/sync/done 三个字段且只有队首能推进，从而理解后来的写者为什么要 cv.Wait"),
          ("step-machine", "BuildBatchGroup 把相邻批次 Append 到 tmp_batch_ 的过程",
           "让读者看到第一个写者的 batch 被复制进临时批次再逐个追加，从而理解调用方传入的 WriteBatch 不会被中途改写"),
          ("flow-chart", "遇到 sync 写者或超过 1MB 上限时的分组断点",
           "让读者看到 sync 与非 sync 之间强制切断、小写的批上限还要再留 128KB，从而理解大批量写不会被一个慢同步请求拖住"),
          ("curve-plot", "并发写者数量增加时单次 log 追加次数与排队延迟",
           "让读者看到合并让追加次数趋于 1 而队尾等待变长，从而理解吞吐与单请求延迟不是同一个优化目标")]),

        ("MemTable 的 skiplist + Arena：内存里的有序索引",
         "开发者写入的键值在内存里按内部 key 有序排列，点查和范围扫都能走跳表而不排序全表",
         [("layer-graph", "SkipList 的 12 层上限与同一个节点出现在多层",
           "让读者看到每个节点按 RandomHeight 决定塔高、高层是低层的稀疏索引，从而理解 Seek 为何能从高层快速下切"),
          ("struct-layout", "Arena 中一条 entry 的 varint32 长度、内部 key、tag、value 布局",
           "让读者看到 key_size 用 varint 编码、tag 是 sequence 左移 8 位或上 type，从而理解一条 entry 为什么能同时供点查和迭代"),
          ("collection-state", "Arena 分块分配与跳表节点指针此刻的状态",
           "让读者看到节点只在跳表销毁时统一释放、读路径无锁且可并发，从而理解 immutable memtable 能安全地被后台线程读"),
          ("trace-path", "MemTableIterator::Seek 从 head_ 逐层下降的轨迹",
           "让读者看到 FindGreaterOrEqual 在每层比较后下切、最终停在第一个不小于目标的节点，从而理解查找失败时为什么也可能停在同 user key 的旧版本")]),

        ("log record 的 32KB 分块与四种类型",
         "运维可以依赖 log 格式做跨版本恢复：一条大批次被切成 FULL/FIRST/MIDDLE/LAST，reader 逐块重组",
         [("struct-layout", "7 字节 record 头的 checksum、length、type 三段",
           "让读者看到 CRC 覆盖 type 与 payload、长度占 2 字节，从而理解半个头损坏时 reader 为什么整块跳过而不是猜"),
          ("array-segments", "一个 32KB block 内 record 与末尾 zero trailer 的分段",
           "让读者看到只剩不足 7 字节时写零填充、新记录绝不跨进尾部 6 字节，从而理解 trailer 不是浪费而是重同步锚点"),
          ("step-machine", "AddRecord 按 begin/end 选择 FULL、FIRST、MIDDLE、LAST",
           "让读者看到 begin 且 end 才是 FULL、跨块首段是 FIRST、末段是 LAST，从而理解 reader 凭 type 就能判断一条逻辑记录是否完整"),
          ("trace-path", "Reader 遇到损坏 record 后跳到下一块边界重同步",
           "让读者看到 resyncing 会丢弃 MIDDLE 与 LAST 直到遇见 FULL 或 FIRST，从而理解一条坏记录最多损失一个批次而不是污染后续数据")]),

        ("memtable 切换与 L0 写 slowdown / stop",
         "系统在 memtable 写满时自动切换并交给后台落盘，L0 文件堆到阈值时先减速再停写，避免失控",
         [("state-diff", "切换前后 mem_、imm_、logfile_number_ 与 has_imm_ 的变化",
           "让读者看到旧 memtable 转成 imm_、新日志与空 memtable 同时建立，从而理解冻结期间写入仍然连续"),
          ("space-scale", "write_buffer_size 与最多两个内存 buffer 的容量账",
           "让读者看到 mem 与 imm 各占一份预算、L0 文件数另有 4/8/12 三档门槛，从而理解调大缓冲会同时抬高内存和恢复成本"),
          ("flow-chart", "MakeRoomForWrite 的 bg_error、slowdown、等待、切换四条分支",
           "让读者看到 8 个 L0 文件只睡 1ms、12 个才无限等待，从而理解 slowdown 是为了把 CPU 让给 compaction 线程"),
          ("timeline-gantt", "写者等待、imm compaction 与新写继续的时间重叠",
           "让读者看到冻结只挡切换不挡读、后台落盘与新一轮写入并行，从而理解停写阈值为何按文件数而不是按字节数")]),

        ("L0 写暂停与 L1 逐层下推：key 范围重叠怎么处理",
         "开发者可以持续写入任意 key 分布，系统在 compaction 时通过范围重叠判断决定 pushed level，避免把数据推得太深浪费空间",
         [("space-scale", "新 SSTable 的 key 范围与各层已有文件的重叠示意",
           "让读者看到 L0 文件之间普遍相交、L1 起文件在层内不重叠，从而理解重叠判定在两层要用不同算法"),
          ("graph-relate", "PickLevelForMemTableOutput 检查 L0、L1、L2 的推进路径",
           "让读者看到只要 L1 不重叠就尝试推到 L2、但 L2 重叠字节过大会停住，从而理解新表默认最多推到 level 2"),
          ("flow-chart", "overlap 与 overlap 字节超上限时的分支",
           "让读者看到 kMaxMemCompactLevel 卡住上限、下层重叠超过 10 倍目标尺寸就回退，从而理解避免同一 key 空间反复重写"),
          ("state-diff", "同一批数据推到 L0 与推到 L2 后的文件布局",
           "让读者看到推得深则 L0 文件少但下层提前膨胀，从而理解这是写放大与读放大的交换")]),
    ]),

    ("C LSM 骨架与版本元数据", [
        ("LSM 七层与 L0 文件重叠：为什么读要结合所有层",
         "开发者面对的键盘值引擎在数据增长后自动分层，老数据逐层下沉，点查能跳过大部分文件",
         [("layer-graph", "memtable、immutable 与 level-0 到 level-6 的同一个 key 副本",
           "让读者看到同一个 user key 可能同时在多个层各有一份，从而理解读路径必须按从新到旧顺序找"),
          ("space-scale", "各层总字节量按 10 倍量级递增的比例",
           "让读者看到 L1 起每层容量上限比上一层大一个数量级、L0 却按文件数计，从而理解 L0 为什么需要单独的触发规则"),
          ("graph-relate", "L0 文件之间的 key 范围重叠与 L1 之后的文件互不相交",
           "让读者看到 L0 允许任意两个文件范围相交而下层被维护为有序不重叠，从而理解点查为何在 L0 必须扫多个文件"),
          ("cache-hierarchy", "从 memtable、block cache 到磁盘 SSTable 的访问延迟阶梯",
           "让读者看到越新的层越接近内存、越旧的层越依赖缓存命中，从而理解热 key 大多在 memtable 或 L0 就被命中")]),

        ("MANIFEST / CURRENT / VersionEdit：版本元数据的持久化",
         "运维可以在崩溃后靠 CURRENT 指向的 MANIFEST 找回完整的文件清单，而不必扫描整个目录猜哪些表有效",
         [("graph-relate", "CURRENT、MANIFEST、log 与 ldb 文件的指向关系",
           "让读者看到 CURRENT 只是一行 manifest 文件名、manifest 里记着 log 号与各层表号，从而理解恢复先读哪一步"),
          ("struct-layout", "VersionEdit 编码里 tag、level、file number、smallest/largest 的排布",
           "让读者看到 kNewFile、kDeletedFile、kCompactPointer 各用 varint tag 区分，从而理解 manifest 是记录流而不是整表快照"),
          ("step-machine", "LogAndApply 追加 manifest、写 CURRENT、安装新 Version 的顺序",
           "让读者看到记录先 Sync、新 manifest 先在临时名写好再切 CURRENT，从而理解中途崩溃不会让 CURRENT 指向半条记录"),
          ("state-diff", "一次文件增删前后 MANIFEST 内容与 CURRENT 指向",
           "让读者看到 manifest 追加一条 edit 而 CURRENT 通常不变，从而理解版本演进靠 replay 而不是重写整个文件")]),

        ("VersionSet / Version 链表与 LogAndApply：一次元数据提交",
         "开发者可以认为文件集合的变更是原子的：要么整批文件和序号生效，要么一个都不安装",
         [("graph-relate", "dummy_versions_ 环形双向链表与各 Version 的 next/prev",
           "让读者看到所有活版本挂在哨兵节点两侧、迭代器持有引用就不被回收，从而理解长迭代为什么不会读到被删的表"),
          ("collection-state", "一个 Version 的 refs_ 与 files_[7] 此刻装了什么",
           "让读者看到每层是 FileMetaData 指针数组、refs 归零才析构，从而理解 FileMetaData 的 allowed_seeks 可以跨读统计"),
          ("step-machine", "Builder::Apply → SaveTo → Finalize → AppendVersion 四步",
           "让读者看到 edit 在新 Version 上先删后加、Finalize 最后算 compaction 分数，从而理解提交失败时旧 Version 完全不受影响"),
          ("state-diff", "LogAndApply 成功与失败两条路径上的 Version 安装结果",
           "让读者看到写 manifest 失败会删掉临时文件且不挂新 Version，从而理解返回非 OK 后调用方可以安全重试")]),

        ("InternalKey 与 InternalKeyComparator：同 user key 按 sequence 降序",
         "开发者写入同名 key 的多个版本后，读取总能拿到最新一条，因为内部排序把新版本排在前面",
         [("struct-layout", "internal key 的 user_key 字节加低 8 位 type 的 8 字节 tag",
           "让读者看到 sequence 占 tag 的高 56 位、type 占低 8 位，从而理解 kMaxSequenceNumber 为什么留了 8 位空档"),
          ("array-segments", "LookupKey 里 varint32 长度、user key 与 tag 的三段缓冲",
           "让读者看到短 key 直接落在 200 字节栈数组、长 key 才堆分配，从而理解点查路径为何避免一次内存分配"),
          ("matrix-grid", "user key 相同/不同与 sequence 高/低的四种比较结果格",
           "让读者看到 user key 相同则 sequence 大的反而更小、type 只作兜底，从而理解 Seek 为什么天然跳过旧版本"),
          ("trace-path", "按某个 snapshot 的 sequence 构造 LookupKey 后的 Seek 轨迹",
           "让读者看到查找键带上快照序号、落在第一个不晚于该序号的版本，从而理解快照读不需要冻结整棵树"),
          ("state-diff", "同一 user key 两次 Put 后内部 key 的排序位置",
           "让读者看到新 sequence 的条目排到旧条目之前、旧条目只是被遮蔽而非删除，从而理解覆盖写在 compaction 前仍占空间")]),
    ]),

    ("D SSTable 与磁盘格式", [
        ("SSTable 文件布局：data / metaindex / index / footer 与 CRC trailer",
         "运维可以直接打开一个 ldb 文件读懂它的段结构，table 打开时只读 footer 就能定位索引",
         [("space-scale", "一个 SSTable 内 data、meta、metaindex、index、footer 的空间切分",
           "让读者看到 data block 占绝大部分而 footer 固定 48 字节贴末尾，从而理解为什么读表先 seek 到文件尾"),
          ("struct-layout", "Footer 的两个 BlockHandle、padding 与 8 字节 magic",
           "让读者看到 kEncodedLength 固定为 2×20+8、magic 是 0xdb4775248b80fb57，从而理解解析失败时如何判为不是 SSTable"),
          ("array-segments", "BlockHandle 的 offset 与 size 两个 varint64 编码段",
           "让读者看到固定最多 10+10 字节、短偏移只占一字节，从而理解 footer 为什么能定长又可容纳大文件"),
          ("graph-relate", "metaindex 指向 filter block、index 指向每个 data block",
           "让读者看到两类 handle 都从末尾回指文件前部，从而理解索引块与过滤块为何放在数据块之后"),
          ("state-diff", "读一个 block 前后 trailer 的类型字节与 CRC 校验结果",
           "让读者看到 block trailer 是 1 字节压缩类型加 4 字节 CRC、校验覆盖类型本身，从而理解压缩方式被篡改也会被检出")]),

        ("BlockBuilder 的重启点与前缀压缩",
         "开发者只需配置 block_restart_interval，SSTable 就会自动省掉相邻 key 的公共前缀并可二分定位",
         [("array-segments", "data block 内 entry 的 shared/unshared/value_len/delta/value 五段",
           "让读者看到前三个 32 位 varint 描述后两段长度，从而理解变长 key 如何在同一块里紧密排列"),
          ("step-machine", "Add 一个 key 时 shared 计算、counter 到点建重启点的推进",
           "让读者看到 counter 达到 interval 就把当前偏移压入 restarts_ 并清零，从而理解重启点是按 key 数而不是按字节数取"),
          ("matrix-grid", "重启点与普通点的 shared 取值对照格",
           "让读者看到重启点强制 shared 为 0、普通点才复用上次 key 前缀，从而理解二分查找为什么只能从重启点起步"),
          ("trace-path", "Block::Iter 用 restart 数组二分定位目标 key 的轨迹",
           "让读者看到先在重启点间二分、再沿共享前缀逐条解码，从而理解查找成本落在 interval 而不是整块长度"),
          ("curve-plot", "block_restart_interval 增大时压缩率与查找步数的反向变化",
           "让读者看到间隔越大越省前缀但每次二分后要多解几条，从而理解默认 16 是折中值")]),

        ("filter block：按 2KB 偏移分段与末尾偏移数组",
         "读者可以只读取覆盖某个 data block 的那一小段过滤器，而不把整个表的过滤数据读进内存",
         [("array-segments", "filter block 内 filter 0..N、偏移数组与末尾 base_lg 的排布",
           "让读者看到偏移数组在尾部且最后一字节写 11，从而理解 reader 如何从末尾反推出过滤器个数"),
          ("space-scale", "每 2KB 文件偏移对应一个过滤器的分段边界",
           "让读者看到多个相邻 data block 可能共享同一过滤器、空区间只压一个偏移，从而理解过滤器数量不等于块数量"),
          ("trace-path", "KeyMayMatch 用 block_offset 右移 base_lg 找到过滤器的路径",
           "让读者看到先按偏移索引取 start/limit 再交给 policy，从而理解按块定位不需要遍历整个 filter block"),
          ("state-diff", "空过滤器 start 等于 limit 与有效过滤器的判定差异",
           "让读者看到空过滤器直接返回 false、越界则当作可能命中，从而理解缺元数据时宁可多读也不漏读")]),

        ("Bloom filter：bits_per_key 与双哈希 k 次探测",
         "应用配置 NewBloomFilterPolicy(10) 后，点查不存在的 key 时大多能跳过磁盘读，只付约 1% 误判",
         [("struct-layout", "过滤器字节数组与末尾一字节 k 的存储布局",
           "让读者看到位数按 8 向上取整、探测次数写进尾字节，从而理解不同 bits_per_key 生成的表可以共存"),
          ("step-machine", "CreateFilter 用双哈希生成 k 个 bit 位置并置位",
           "让读者看到 h 每轮加一个旋转 delta、小 n 时强制至少 64 位，从而理解重复 key 不会造成高误判"),
          ("curve-plot", "bits_per_key 从 2 增到 24 时误判率与过滤器体积",
           "让读者看到 k 由 bits×0.69 得出且封顶 30，从而理解默认值 10 为何对应约 1% 误判"),
          ("matrix-grid", "k 值与位数组长度组合下的合法探测格",
           "让读者看到 k 大于 30 被当作保留编码并返回可能命中，从而理解新编码不会让老 reader 误判为不存在"),
          ("trace-path", "KeyMayMatch 逐位探测遇到第一个零位就返回 false",
           "让读者看到查询用与写入相同的 h 和 delta 序列，从而理解布隆只会漏掉不存在不会被骗过现有 key")]),

        ("TableCache / LRUCache：打开的表与块怎么被缓存淘汰",
         "开发者设置 max_open_files 后，系统在有限文件描述符下反复打开大量 SSTable 仍能命中缓存",
         [("collection-state", "LRU 链表与 in-use 链表此刻各挂哪些 handle",
           "让读者看到被客户端引用的项不在 LRU 链、Release 归零才回流，从而理解正在读的块不会被淘汰"),
          ("graph-relate", "TableCache、Cache、TableAndFile、Table 的拥有关系",
           "让读者看到缓存值同时持有 RandomAccessFile 与 Table、清理回调一次删三个对象，从而理解淘汰不会留下半开的文件"),
          ("cache-hierarchy", "表对象、data block 与磁盘文件之间的两级缓存",
           "让读者看到表按文件号缓存、块按 cache_id 加 block offset 缓存，从而理解同一张表的不同块可以独立淘汰"),
          ("step-machine", "FindTable miss 后 NewRandomAccessFile、Table::Open、Insert 的推进",
           "让读者看到打开失败不缓存错误结果，从而理解修复文件后下一次读能自动恢复")]),
    ]),

    ("E 读路径与迭代器", [
        ("Get 全路径：memtable → immutable → TableCache → 逐层 SSTable → bloom 跳过",
         "应用调一次 Get 就能拿到最新值，系统按从新到旧的顺序查完内存和每层磁盘表",
         [("trace-path", "一次 Get 实际打开哪些 SSTable、被 bloom 跳过哪些",
           "让读者看到索引块先定位候选 data block、过滤器否决的块不再读，从而理解点查的磁盘 I/O 次数由层数而不是总数据量决定"),
          ("flow-chart", "mem、imm、version 三层查找的分叉与提前返回",
           "让读者看到任一 memtable 命中就停、删除标记也作为命中返回 NotFound，从而理解新写入总是压过旧版本"),
          ("sequence-diagram", "DBImpl::Get 与 Version、TableCache、Table 的调用往返",
           "让读者看到读文件期间 mutex_ 被释放、引用计数保护 mem 与 version，从而理解慢 I/O 不会挡住并发写"),
          ("space-scale", "L0 多文件重叠与 L1 起每层单文件命中时的扫描量",
           "让读者看到 L0 可能要查多个文件、下层靠 FindFile 只落一个，从而理解 L0 文件数直接决定点查开销"),
          ("state-diff", "查到与没查到时 GetStats 与 FileMetaData.allowed_seeks 的变化",
           "让读者看到跨两个文件才记一次 seek 样本并扣减 allowed_seeks，从而理解读放大如何反推 compaction"),
          ("cache-hierarchy", "从 memtable 到 block cache 再到磁盘的访问代价阶梯",
           "让读者看到热块命中缓存就不落盘、冷 key 才付一次随机读，从而理解 fill_cache 对批量扫描的影响")]),

        ("Snapshot 与 sequence：固定序号的一致读",
         "开发者取一个 Snapshot 后反复读取，看到的是取快照那一刻的状态，不受后来写入和删除影响",
         [("collection-state", "SnapshotList 双向环形链表与最老/最新快照",
           "让读者看到快照按取号顺序挂在哨兵节点两侧、oldest 决定 compaction 保留下限，从而理解长期不释放快照会挡住空间回收"),
          ("state-diff", "同一 key 在快照前后两次 Get 返回值",
           "让读者看到 Get 用快照 sequence 构造 LookupKey、跳过更新的版本，从而理解快照不复制数据只是一道读视图"),
          ("graph-relate", "Snapshot、sequence 与各层内部 key 的可见性关系",
           "让读者看到所有层用同一条 sequence 界线筛选、删除标记也带序号，从而理解跨层一致性不需要全局锁"),
          ("timeline-gantt", "快照持有期间后台 compaction 与写入的时间重叠",
           "让读者看到有小快照时 compaction 只能保留旧版本到快照释放，从而理解长事务会推高磁盘占用")]),

        ("MergingIterator：多路 iterator 归并取最小",
         "范围扫描能把 memtable、immutable 与各层 SSTable 当成一条有序流来遍历",
         [("collection-state", "children_ 数组此刻有几路、current_ 指向谁",
           "让读者看到每个子 iterator 被 IteratorWrapper 包装、current_ 只是当前最小的指针，从而理解归并本身不复制数据"),
          ("trace-path", "FindSmallest 逐个比较子 iterator 当前 key 的轨迹",
           "让读者看到当前实现线性扫描而非堆、注释说明子路数很少，从而理解为什么这里不用优先队列"),
          ("step-machine", "Next 后当前子路前进并重新选最小的推进",
           "让读者看到只有 current_ 被 Next、其余子路已经停在更大 key，从而理解归并顺序为什么保持稳定"),
          ("matrix-grid", "正向与反向切换时各子路重定位的操作格",
           "让读者看到反向转正向要对相等 key 的子路再 Next 一次，从而理解双向遍历不会重复吐出同一个内部 key")]),

        ("TwoLevelIterator：index block 定位 data block",
         "遍历一张 SSTable 时系统用索引游标找到块，再切到该块的数据游标，块边界对调用方透明",
         [("graph-relate", "index_iter 与 data_iter 两级游标的委托关系",
           "让读者看到 Valid/key/value 都转发给 data_iter、index_iter 只决定当前块，从而理解上层看到的是单条扁平流"),
          ("step-machine", "InitDataBlock 到 SetDataIterator 再到 SkipEmptyDataBlocks 的推进",
           "让读者看到索引项被解成 BlockHandle 才交给 BlockFunction，从而理解跨块时旧数据游标先被销毁"),
          ("trace-path", "Seek 目标 key 后 index_iter 落在哪个 handle",
           "让读者看到索引块里存的是不小于块内最大 key 的短键，从而理解 Seek 只需一次索引定位"),
          ("state-diff", "切换 data block 前后 index_iter 与 data_iter 的位置",
           "让读者看到索引游标不动、数据游标整体换块，从而理解块缓存的 key 用 index value 的 block offset")]),

        ("DBIter：同 user key 多版本折叠与删除标记",
         "应用用 NewIterator 做范围扫描时只看到每个 key 一条最终结果，旧版本和删除标记不会漏出来",
         [("state-diff", "内部多路流的多个版本与 DBIter 输出的一条用户记录",
           "让读者看到同 user key 的多条内部记录被折叠成一条、删除标记直接不产出，从而理解内部_iterator 与公共_iterator 语义不同"),
          ("flow-chart", "FindNextUserEntry 跳过过期版本与删除标记的分支",
           "让读者看到解析失败不隐藏错误 key、sequence 大于快照的直接跳过，从而理解坏数据不会伪装成正常结果"),
          ("collection-state", "反向遍历时 saved_key_ 与 saved_value_ 的暂存内容",
           "让读者看到反向时内部游标停在前一条而输出靠暂存缓冲，从而理解 Prev 与 Next 不能共用同一套定位"),
          ("sequence-diagram", "DBIter 向 MergingIterator 发 Seek/Next 的调用序列",
           "让读者看到每次用户级前进可能伴随多次内部前进与采样，从而理解读采样为何挂在这一层")]),
    ]),

    ("F Compaction", [
        ("compaction 触发：Finalize 打分、L0 文件数与 seek 采样",
         "系统在写入和读取过程中自动发现该合并的层，不需要运维手工盯着文件大小",
         [("space-scale", "各层当前字节量与 MaxBytesForLevel 上限的对照",
           "让读者看到 L1 起分数按字节比、L0 按文件数比 4，从而理解小文件堆积也会触发 L0 合并"),
          ("flow-chart", "Finalize 逐层算分并选最高层的分支",
           "让读者看到 compaction_score 大于 1 才算需要、seek 样本还能指定具体文件，从而理解读放大同样能触发合并"),
          ("state-diff", "触发前后 compaction_score_ 与 file_to_compact_ 的值",
           "让读者看到打分只是标记、真正调度交给后台线程，从而理解写路径不会同步等待合并"),
          ("curve-plot", "L0 文件数从 4 增到 12 时读放大与写停顿概率",
           "让读者看到 4 触发合并、8 减速、12 停写三个拐点，从而理解这三个常数不是随便取的")]),

        ("PickCompaction 与 level 选择：trivial move 与输入重叠扩展",
         "后台合并会挑最需要整理的层，必要时只把一个文件搬到下一层，避免无谓重写",
         [("tree-ops", "从选定层往下一层挑输入文件并扩展重叠范围",
           "让读者看到先按 compact pointer 或分数选文件、再把下层重叠文件纳入 inputs_[1]，从而理解一次合并覆盖完整 key 区间"),
          ("graph-relate", "inputs_[2] 两组文件与 grandparents_ 的引用",
           "让读者看到祖父母层只用来限制输出跨度、不参与读取，从而理解输出文件为何可能提前切分"),
          ("flow-chart", "IsTrivialMove 成立与不成立的两条路径",
           "让读者看到只有一个输入且下层无重叠时直接改元数据，从而理解这种情况完全不读不写数据"),
          ("state-diff", "trivial move 前后两个层文件列表",
           "让读者看到只做 RemoveFile 加 AddFile、文件大小不变，从而理解合并也可能只是元数据操作"),
          ("space-scale", "输出文件按 max_output_file_size 切成多个 SSTable",
           "让读者看到默认 2MB 目标尺寸与 ShouldStopBefore 一起决定切点，从而理解输出不会无限制增长")]),

        ("DoCompactionWork 的丢弃规则：旧版本、base level、删除标记",
         "合并会在不破坏快照的前提下丢掉被覆盖的版本和无用的删除标记，让磁盘空间真正回收",
         [("flow-chart", "逐 key 判断 drop 的三条分支",
           "让读者看到更老版本、可安全丢弃的删除标记各自命中一条，从而理解为什么不是所有旧记录都能立即删"),
          ("trace-path", "一次合并中每个内部 key 的保留或丢弃轨迹",
           "让读者看到 last_sequence_for_key 随遍历更新、同一 user key 只保留足够新的版本，从而理解排序顺序是丢弃规则的前提"),
          ("state-diff", "合并输入输出条目数与删除标记的变化",
           "让读者看到输出里不再有被遮蔽版本和已到底层的墓碑，从而理解空间回收发生在合并而不是删除调用时"),
          ("matrix-grid", "sequence 与 smallest_snapshot 大小关系的判定格",
           "让读者看到快照之前的版本必须保留、之后才可被新版本覆盖，从而理解长快照会拖住回收"),
          ("timeline-gantt", "长合并过程中 immutable memtable 抢占执行的时段",
           "让读者看到 has_imm_ 为真时临时上锁先做 memtable 落盘，从而理解前台写入不会因为大合并饿死")]),

        ("后台调度与 imm 优先：BGWork 时间线",
         "系统用后台线程做合并，并在收到immutable 时优先处理它，让写路径尽快恢复可用",
         [("timeline-gantt", "写入、imm 落盘、普通合并与时间轴的重叠",
           "让读者看到后台线程先处理 imm 再回普通合并、写入在冻结期继续，从而理解调度优先级直接影响写延迟"),
          ("sequence-diagram", "MaybeScheduleCompaction 到 BGWork、BackgroundCall、SignalAll 的往返",
           "让读者看到调度标志防止重复投递、结束后再检查是否需要续做，从而理解多个触发源不会起一堆并发合并"),
          ("collection-state", "writers_ 等待队列与 background_compaction_scheduled_ 标志",
           "让读者看到等待写者靠 SignalAll 被唤醒、后台任务只有一两个状态，从而理解并发控制集中在 mutex_ 上"),
          ("flow-chart", "已调度、关闭中、有后台错误、无工作四类分支",
           "让读者看到任一错误会进入 bg_error_ 并阻断后续合并，从而理解一次 IO 失败后写操作为何全部返回同一错误")]),
    ]),

    ("G 恢复、修复与运维", [
        ("DB::Open 恢复：读 MANIFEST、重放 log、跳过损坏记录",
         "进程崩溃后再次打开同一目录，系统自动重建内存状态（recovery）并尽量保住崩溃前最后几次写",
         [("step-machine", "Open 到 LockFile、Recover、逐个 RecoverLogFile 的推进",
           "让读者看到先校验目录与文件锁、再从 manifest 的 log 号往上重放，从而理解缺文件会被判为 Corruption 而不是静默跳过"),
          ("sequence-diagram", "DBImpl 与 VersionSet、log::Reader、MemTable 的恢复往返",
           "让读者看到每条 log 记录解成 WriteBatch 再插入内存表，从而理解恢复复用与正常写同一套 InsertInto"),
          ("flow-chart", "损坏 log record 与过长 record 的处理分支",
           "让读者看到 reader 始终校验 checksum、记录过短只报错跳过，从而理解 paranoid_checks 关掉也不是无脑信任数据"),
          ("state-diff", "崩溃瞬间 log、memtable 与 MANIFEST 三者的状态差",
           "让读者看到未落 SSTable 的写只在 log 里、manifest 还停在上一版本，从而理解重放为何从 manifest 的 log 号开始"),
          ("graph-relate", "现有 log 文件、新建 memtable 与 WriteLevel0Table 的关系",
           "让读者看到重放到 write_buffer_size 就先落一张 L0 表再继续，从而理解大 log 恢复期间也会产生新表"),
          ("trace-path", "Reader 遇到坏记录后跳到下一 block 边界的轨迹",
           "让读者看到恢复期按 32KB 边界重同步、只丢坏批次，从而理解一条坏记录不会让整份 log 报废")]),

        ("RepairDB：扫描全部 SSTable 重建 descriptor",
         "当 MANIFEST 彻底损坏时，运维仍可调用 RepairDB 从现有文件反推出一份新的版本描述",
         [("step-machine", "FindFiles、ConvertLogFilesToTables、ExtractMetaData、WriteDescriptor 四步",
           "让读者看到先把 log 转成表再统一扫描、最后从零写 descriptor，从而理解修复是重建而不是修补原文件"),
          ("graph-relate", "旧日志、归档目录、新 SSTable 与新 descriptor 的先后关系",
           "让读者看到转换成功的 log 被 ArchiveFile 挪走、所有表一律挂到 L0，从而理解修复后层级信息会丢失"),
          ("state-diff", "修复前后 MANIFEST 里的 log 号、表清单与 sequence",
           "让读者看到 log 号归零、next-file-number 取最大文件号加一，从而理解修复会重新占用一套元数据"),
          ("flow-chart", "单张表扫描失败仍继续其他表的分支",
           "让读者看到坏表被跳过并记进日志、好表照常纳入新 descriptor，从而理解 RepairDB 的语义是尽力抢救"),
          ("collection-state", "tables_ 里逐表收集的 TableInfo 与 max_sequence",
           "让读者看到每个 TableInfo 带 smallest/largest 与最大序号，从而理解全库最大 sequence 由扫描结果取最大值")]),

        ("Env 抽象层：文件系统、顺序/随机读、锁与后台调度",
         "开发者可以替换 Env 来控制文件读写、限速或做内存文件系统，而存储引擎主体不改",
         [("arch-layers", "Env 接口与 PosixEnv、WindowsEnv、MemEnv 的实现分层",
           "让读者看到 DBImpl 只依赖 Env 抽象、平台差异全在具体实现，从而理解同一份引擎能跨系统编译"),
          ("graph-relate", "Env 产出的顺序文件、随机文件、可写文件、文件锁与 Logger 家族",
           "让读者看到每种文件对象对应不同线程安全约定、锁文件独占实例，从而理解为什么要按用途拆分而不是一个 File 接口"),
          ("flow-chart", "NewAppendableFile 不支持时的回退路径",
           "让读者看到恢复可以退到新建 log、Env 允许报 IsNotSupported，从而理解自定义 Env 不必实现全部能力"),
          ("sequence-diagram", "写路径依次调用 NewWritableFile、Append、Flush、Sync 的顺序",
           "让读者看到 log 每条 record 都 Flush、sync 选项才额外 Sync，从而理解 Env 实现的 Flush 语义会影响持久性")]),

        ("运维接口：GetProperty / ApproximateSizes / CompactRange / DestroyDB",
         "运维可以用属性查询观察各层文件数，用范围压缩手工整理，并在确认后彻底销毁数据库",
         [("graph-relate", "leveldb 前缀下四类 property 的来源",
           "让读者看到 num-files-at-level、stats、sstables 与 approximate-memory-usage 各有数据来源，从而理解哪些是快照哪些是实时统计"),
          ("flow-chart", "CompactRange 全库与指定范围两条路径",
           "让读者看到 begin/end 为空被替换成全库边界、手工合并仍走后台调度，从而理解压缩不是同步阻塞调用"),
          ("space-scale", "ApproximateSizes 按 SSTable 文件字节估算而非用户数据体积",
           "让读者看到压缩过的用户数据返回的磁盘体积更小，从而理解这个接口不能直接当逻辑数据量用"),
          ("state-diff", "DestroyDB 前后目录里 log、ldb、MANIFEST 的有无",
           "让读者看到销毁按文件类型逐个删除且列目录失败可能返回 OK，从而理解调用前必须自行确认目标路径")]),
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
