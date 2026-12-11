# -*- coding: utf-8 -*-
"""sqlite-vec 的特性清单与图规划（wiki v2）。

**这份文件与 hnswlib_features.py / faiss_hnsw_features.py 同构但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。sqlite-vec 的主线不是"一张图上的
算法"，而是"SQLite 虚拟表 → 影子表 → 三种可建索引路线"，卡点集中在
回调桥接、字节布局、SQL 约束下推与索引自己的维护闭环上。

源码锚点（实测自 D:\\opensource-repos\\extension\\sqlite-vec）：
  sqlite-vec.c              10,716 行（非空行 9,676）—— 标量函数、vec0 虚拟表、
                              影子表 DDL、解析器、xBestIndex/xFilter/KNN 执行
  sqlite-vec-diskann.c       1,889 行（非空行 1,659）—— DiskANN 节点 blob、LM-Search、
                              RobustPrune、缓冲插入、删除修复（#include 进主文件）
  sqlite-vec-ivf.c           1,445 行（非空行 1,275）—— IVF 影子表、cell 分片、
                              k-means 训练命令、nprobe 扫描与 oversample 重排
  sqlite-vec-rescore.c         687 行（非空行   631）—— 量化粗排表 + 全精度表双写、
                              两阶段 KNN、blob_reopen 精排
  sqlite-vec-ivf-kmeans.c      214 行（非空行   188）—— k-means++ 初始化与 Lloyd 迭代
  以上 5 个核心 .c 合计 14,951 行；SCALE.yml 登记全仓 18,510 行 / 22 文件 /
  T0-微档 / 目标 20–30 页。行数为总行数口径（含空行），非空行另注。

**与另两个 SQLite 向量扩展/索引库的对照（来自 docs/wiki/extension-review.md）**：
  - sqlite-vector（sqliteai）是普通表 BLOB + SIMD 全扫描 + TurboQuant 低比特，
    没有虚拟表、没有影子表、没有预建索引；其 TurboQuant / BFloat16 / qtype /
    "SIMD 全扫描" 一律不属于本清单。
  - faiss 的 RaBitQ / Panorama / Cagra / 2Level 与 hnswlib 的 SpaceInterface /
    pickle 快照 / 删除标记槽位复用也不是 sqlite-vec 的机制。
  - 同构但不同实现的部分：k-means++ 质心初始化、图上的贪婪束搜索、1bit/int8
    量化、alpha 多样性剪枝。骨架可以复用，条目必须重盘。
  - 继承关系：README 声明 sqlite-vec 是 sqlite-vss 的后继，主路线改为 vec0
    虚拟表 + IVF/DiskANN/rescore 可建索引；sqlite-vss 的用法不能直接照搬。

深页判据按设计文档 §3.2：只看"怎么实现的"是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨 sqlite-vec.c + 索引实现文件才能讲清。
DEEP = {
    "vec0 虚拟表的回调骨架：建表解析、影子表声明与生命周期",
    "影子表家族与 rowid 寻址：向量到底存在哪",
    "metadata / auxiliary / partition key：三类非向量列怎么存",
    "chunk 分配与向量落位：从 INSERT 到 blob 写入",
    "删除链路：标失效位、清零、回收整块",
    "三种元素类型与 subtype 契约",
    "JSON 数组与紧凑 BLOB 双入口：解析的失败模式",
    "AVX / NEON 条件编译与按维度分派",
    "从 xBestIndex 到游标：三种查询计划的执行闭环",
    "约束下推：分区键、距离阈值与 rowid in",
    "KNN 分块扫描与两路 top-k 归并",
    "metadata 位图过滤下推",
    "IVF 建表选项与影子表布局",
    "k-means++ 与 Lloyd 迭代：质心怎么算出来",
    "IVF 训练命令族",
    "IVF KNN：质心筛选、cell 扫描与全精度重排",
    "DiskANN 节点 blob 布局与邻居量化",
    "LM-Search：候选表、访问集合与精确确认",
    "RobustPrune 与 alpha 多样性剪枝",
    "DiskANN 删除与陈旧边清理",
    "Rescore：量化粗排表与全精度表双写",
    "Rescore 两阶段 KNN 与 blob_reopen 精排",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 扩展入口与表值函数", [
        ("一次 .load 拿到全部 SQL 入口：扩展初始化与构建指纹",
         "应用只要加载一次扩展，就同时拿到距离函数、向量运算函数、两个虚拟表模块和一份可打印的构建指纹",
         [("arch-layers", "sqlite3_vec_init 一次注册的三层对象",
           "让读者看到 12 个标量函数、vec0 与 vec_each 两个模块、vec_version/vec_debug 两个文本函数都由同一个入口挂进连接，从而理解为什么加载之后不需要单独的初始化 SQL"),
          ("flow-chart", "aFunc 与 aMod 两个静态表的注册循环",
           "让读者看到 sqlite3_create_function_v2 与 sqlite3_create_module_v2 两个循环都在 rc 为 OK 时才继续，从而理解注册中途失败会留下半套函数"),
          ("struct-layout", "SQLITE_VEC_DEBUG_STRING 拼出的构建指纹字段",
           "让读者看到版本、日期、commit 与五个编译期开关串成一条文本，从而理解 vec_debug 为什么能直接回答这个二进制开了哪些索引"),
          ("sequence-diagram", "从 auto_extension 到第一次 CREATE VIRTUAL TABLE 的调用顺序",
           "让读者看到 WASM 与 CLI 走自动扩展钩子、普通宿主走 .load，从而理解两条加载路径最终都落到同一个 sqlite3_vec_init")]),

        ("vec0 虚拟表的回调骨架：建表解析、影子表声明与生命周期",
         "开发者用一条 CREATE VIRTUAL TABLE 声明向量列和选项，SQLite 后续所有查询都由同一套回调接管",
         [("graph-relate", "vec0Module 的 iVersion=3 回调表与 vec0_vtab 字段",
           "让读者看到 xCreate/xBestIndex/xFilter/xUpdate/xRename/xShadowName 都指向具体实现，从而理解哪些回调由 vec0 自己扛、哪些交给 SQLite 默认"),
          ("step-machine", "vec0_init 按 argv 顺序识别五类参数",
           "让读者看到向量列、分区键、主键、辅助列、元数据列、表选项依次尝试解析，从而理解列名写错时为什么先报向量列解析失败"),
          ("state-diff", "CREATE 与 CONNECT 对影子表的不同处理",
           "让读者看到 isCreate 只影响影子表 CREATE、CONNECT 只重建内存结构，从而理解重新打开数据库既不会重建影子表也不会丢数据"),
          ("matrix-grid", "四种索引类型与非向量列的兼容矩阵",
           "让读者看到 FLAT/rescore/IVF/DiskANN 各自是否允许 metadata、partition、auxiliary，从而理解建表时那些不支持错误是硬约束而不是缺陷")]),

        ("vec_each 表值函数：把一个向量拆成多行",
         "分析师可以用 SELECT * FROM vec_each('[...]') 把一个向量逐维展开成 value 与 vector 两列",
         [("arch-layers", "vec_eachModule 与 vec0Module 在同一扩展里的分工",
           "让读者看到 vec_each 只有 xConnect 没有 xCreate 与 xUpdate，从而理解它是只读表值函数而不是可写虚拟表"),
          ("struct-layout", "vec_each_cursor 的四字段游标状态",
           "让读者看到 iRowid、vector_type、vector、dimensions 一起构成展开状态，从而理解一维一行的输出并不保存原始文本"),
          ("step-machine", "vec_eachFilter 从 BLOB 到首行的三步",
           "让读者看到先解析向量、再把 iRowid 置 0、最后交给 xColumn 取值，从而理解空向量为什么在过滤期就 EOF")]),
    ]),

    ("B vec0 存储与影子表", [
        ("影子表家族与 rowid 寻址：向量到底存在哪",
         "开发者可以直接打开数据库查看 _chunks/_rowids/_vector_chunksNN，看懂一行向量是怎样被定位的",
         [("graph-relate", "六类影子表的拥有与指向关系",
           "让读者看到 _rowids 的 chunk_id 与 chunk_offset 指向 _chunks 和 _vector_chunksNN 的槽位，从而理解一行在磁盘上其实分散在多张表里"),
          ("struct-layout", "_chunks 与 _rowids 的列定义与宽度",
           "让读者看到 chunk_id INTEGER PRIMARY KEY AUTOINCREMENT、size、validity BLOB、rowids BLOB 的声明顺序，从而理解定位向量为什么必须同时拿到两个坐标"),
          ("state-diff", "整数主键与文本主键下 _rowids 的 schema 差异",
           "让读者看到 pkIsText 时 id 变成 TEXT UNIQUE NOT NULL，从而理解文本主键仍然要靠 int64 rowid 做槽位偏移"),
          ("array-segments", "_vector_chunksNN 的 vectors BLOB 按 chunk_offset 切成定长段",
           "让读者看到第 i 段从第 i 乘向量字节宽度处开始，从而理解一次 blob 偏移读就能随机取出一个向量"),
          ("flow-chart", "vec0_rowid_from_id 查不到 id 时的 EOF 分支",
           "让读者看到文本主键要先查映射表、失败时点查直接 eof，从而理解查一个不存在的 id 为什么返回空结果而不是报错")]),

        ("metadata / auxiliary / partition key：三类非向量列怎么存",
         "建表时可以附带文本元数据、普通辅助列和分区键，后续查询按它们过滤或分区裁剪",
         [("struct-layout", "三类列的 Vec0*ColumnDefinition 字段",
           "让读者看到 metadata 的 kind 枚举、auxiliary 的 sqlite 类型、partition 的类型各占不同结构，从而理解它们为什么不能共用一套读写函数"),
          ("space-scale", "_metadatachunksNN 的定长 view 区与 _metadatatextNN 的长文本区",
           "让读者看到 VEC0_METADATA_TEXT_VIEW_BUFFER_LENGTH 为 16、DATA_LENGTH 为 12 的分界，从而理解短文本内联、长文本外挂的取舍"),
          ("graph-relate", "partition key 值与 chunk 归属的关系",
           "让读者看到同一分区键的行写进同一个最新 chunk，从而理解 WHERE 分区键不是过滤结果而是缩小扫描范围"),
          ("matrix-grid", "metadata 四种 kind 允许的运算符",
           "让读者看到 boolean 只许 EQ 与 NE、float 不许 IN，从而理解 xBestIndex 里那些拒绝是类型约束而不是遗漏")]),

        ("chunk 分配与向量落位：从 INSERT 到 blob 写入",
         "开发者批量插入几百万行，向量自动被装进固定大小的 chunk，不需要自己管理文件或页",
         [("step-machine", "vec0_new_chunk 的四步分配",
           "让读者看到先取最新 chunk、判满、建 validity 与 rowids 的 zeroblob、再回写 rowids 表，从而理解 chunk 满了以后新行不会挤进旧块"),
          ("state-diff", "插入前后 _chunks.size 与 validity 位图的变化",
           "让读者看到只有当前 chunk 的 size 和对应 bit 被改，从而理解追加是常数时间而不是全表重写"),
          ("struct-layout", "一个 chunk 里 validity、rowids、vectors 三段 blob 的字节排布",
           "让读者看到 validity 按 bit、rowids 按 i64、vectors 按元素宽度对齐，从而理解三种宽度不一致时偏移公式为什么不同"),
          ("cache-hierarchy", "sqlite3_blob_open 从影子表页到内存 baseVectors 的路径",
           "让读者看到查询期整块 blob 被读进连续内存，从而理解 KNN 扫描为什么按 chunk 而不是按行做 I/O")]),

        ("删除链路：标失效位、清零、回收整块",
         "运维可以 DELETE 一行向量，磁盘上不会留下还能被 KNN 扫到的幽灵向量",
         [("step-machine", "vec0Update_Delete 的八步顺序",
           "让读者看到先清 validity、再清 rowids 和 vectors、最后删 _rowids 行并检查整块回收，从而理解任一步失败都会留下不一致的影子表"),
          ("state-diff", "删除前后 validity 位与 rowids 槽的字节",
           "让读者看到只翻转一个 bit 并把一个 i64 写成 0，从而理解标记删除为什么是常数时间"),
          ("flow-chart", "validity bit 未置位时的报错出口",
           "让读者看到删除先读再判、位不为 1 直接返回 SQLITE_ERROR，从而理解重复删除不会静默成功"),
          ("sequence-diagram", "删除时 FLAT、rescore、DiskANN 三类列的三条分支",
           "让读者看到非 FLAT 列跳过 chunk 清理、各自走索引自己的删除路径，从而理解混合索引表为什么不能只走一套清理"),
          ("trace-path", "DeleteChunkIfEmpty 扫描 validity 找全零块的轨迹",
           "让读者看到它逐字节扫到第一个非零就返回，从而理解只有最后一行被删时才会真正 DROP 整块")]),

        ("UPDATE 的校验与禁区：改向量、改元数据、不改主键",
         "开发者可以原地更新向量和元数据，但分区键、主键和已建索引的列会被明确拒绝",
         [("flow-chart", "vec0Update 按 argc 与 argv[0] 分派三种操作",
           "让读者看到 argc 为 1 且非 NULL 走删除、大于 1 且 NULL 走插入、其余走更新，从而理解命令列为什么塞在插入分支里"),
          ("state-diff", "更新向量前后 blob 中同一 offset 的字节",
           "让读者看到只有该 offset 的定长段被覆写，从而理解更新向量不需要搬动 chunk 内其它行"),
          ("matrix-grid", "元素类型与维度两道校验的拒绝矩阵",
           "让读者看到先比 element_type 再比 dimensions，从而理解把 float 写进 bit 列会报类型错而不是维度错"),
          ("graph-relate", "不允许 UPDATE 的四类列：主键、分区键、DiskANN 与 IVF 向量列",
           "让读者看到四类禁区在 vec0Update_Update 里各有独立判断，从而理解索引会 stale 才是拒绝更新的真实原因"),
          ("curve-plot", "维度从 8 增到 8192 时校验开销与 blob 写入量的变化",
           "让读者看到 SQLITE_VEC_VEC0_MAX_DIMENSIONS 上限卡在建表与写入之前，从而理解大维度列为什么在早期就被拦住")]),
    ]),

    ("C 向量类型、距离与标量函数", [
        ("三种元素类型与 subtype 契约",
         "开发者可以用 float32、int8、bit 三种精度存同一维向量，下游函数自动按类型分派",
         [("struct-layout", "VectorElementType 三个枚举值与 subtype 常量",
           "让读者看到 FLOAT32 为 223、BIT 为 224、INT8 为 225 且与 JSON subtype 共用入口，从而理解裸 BLOB 为什么能带出类型信息"),
          ("flow-chart", "vector_from_value 按 subtype 选解析器的分支",
           "让读者看到 subtype 为 0 或 JSON 走 float、BIT 与 INT8 各走专用路径，从而理解 vec_bit 包装后的 BLOB 不会被误当 float"),
          ("state-diff", "同一组数字写成 f32 与 int8 的字节",
           "让读者看到 4 字节浮点与 1 字节有符号整数差 4 倍宽度，从而理解 int8 列为什么能在同样空间里多存向量"),
          ("matrix-grid", "三种类型 × 四种距离的可用组合",
           "让读者看到 bit 只配 hamming、float 与 int8 配 l1/l2/cosine，从而理解距离函数对不兼容类型报错不是功能缺失")]),

        ("JSON 数组与紧凑 BLOB 双入口：解析的失败模式",
         "用户可以粘贴 '[...]' 文本，也可以绑定 pack 后的紧凑 BLOB，两种方式都能插入同一列",
         [("flow-chart", "fvec_from_value 先判 value_type 再分 BLOB 与 TEXT",
           "让读者看到 BLOB 走 memcpy 加 NaN 检查、TEXT 走 strtod 逐项解析，从而理解同一列能接受两种输入格式"),
          ("step-machine", "JSON 数组解析的逐字符推进",
           "让读者看到跳过空白、遇到左方括号、strtod 一项、再跳空白或逗号，从而理解缺逗号写法为什么会被拒"),
          ("state-diff", "合法 BLOB 与长度不能被 4 整除的 BLOB",
           "让读者看到 13 字节 float BLOB 在 memcpy 之前就被拒，从而理解错位向量不会进入距离计算"),
          ("sequence-diagram", "从 SQL 参数到 vector_cleanup 释放的生命周期",
           "让读者看到 BLOB 路径用 noop、JSON 路径用 sqlite3_free，从而理解谁拥有那块内存以及什么时候释放")]),

        ("距离标量函数的按类型分派",
         "分析师可以直接在 SQL 里算 vec_distance_l2/cosine/l1/hamming，不必先建虚拟表",
         [("flow-chart", "vec_distance_cosine 的 switch 与统一清理出口",
           "让读者看到 BIT 分支先写 result_error 再 goto finish 清理两个向量，从而理解错误路径不会漏掉已分配的内存"),
          ("trace-path", "一次 vec_distance_l2(float) 的实际调用链",
           "让读者看到从标量函数到 ensure_vector_match 再到距离内核的完整路径，从而理解标量函数与索引内部共用同一套距离实现"),
          ("state-diff", "cosine 返回 0 与 1 对应的几何关系",
           "让读者看到函数返回 1 减点积除以两范数乘积，从而理解它与常见 cosine similarity 的取值方向相反"),
          ("curve-plot", "维度增加时 AVX 路径启用与否造成的耗时跳变",
           "让读者看到 AVX 只在维度能被 16 整除时启用，从而理解 100 维与 128 维的差距不是线性外推")]),

        ("量化与向量运算函数族",
         "开发者可以在 SQL 里把 float 向量压成 bit 或 int8、做加减切片归一化，再写回表",
         [("step-machine", "vec_quantize_binary 按位 OR 的打包过程",
           "让读者看到每个正数置输出字节的第 i 取模 8 位，从而理解 768 维向量为什么压成 96 字节"),
          ("state-diff", "vec_quantize_int8 量化前后的数值区间",
           "让读者看到 [-1,1] 映射到 [-128,127] 且 NaN 被 clamp 到 127，从而理解量化不是简单乘以 127"),
          ("array-segments", "vec_slice 在原向量上的起止区间",
           "让读者看到切片只复制左闭右开的一段，从而理解结果仍是同 subtype 的紧凑 BLOB"),
          ("graph-relate", "vec_add/sub/slice/normalize/to_json 共用的解析入口",
           "让读者看到所有运算函数先经 vector_from_value 再分派，从而理解自定义 subtype 能被这些函数自动识别")]),

        ("AVX / NEON 条件编译与按维度分派",
         "同一份 C 源码在 x86 上走 AVX、在 ARM 上走 NEON、在其它平台退回标量实现",
         [("flow-chart", "distance_l2_sqr_float 的编译期与运行期双重分叉",
           "让读者看到 NEON 判维度大于 16、AVX 判维度取模 16 为 0、都不满足才走标量，从而理解同一函数在不同机器上路径不同"),
          ("array-segments", "SIMD 路径的主体与尾部残差切分",
           "让读者看到先处理 16 的倍数再补余量，从而理解尾部维度不是丢弃而是补算"),
          ("cache-hierarchy", "标量、NEON、AVX 三条路径的加载宽度",
           "让读者看到每轮循环加载的元素个数不同，从而理解高维距离计算瓶颈在内存带宽而非算力"),
          ("state-diff", "标量求和与 SIMD 横向相加的浮点顺序",
           "让读者看到 SIMD 先把多路部分和放进对齐数组再合并，从而理解同一对向量在两条路径上可能有微小数值差"),
          ("curve-plot", "维度从 7 增到 128 时的路径切换点",
           "让读者看到 NEON 在大于 16、AVX 在取模 16 为 0 处跳变，从而理解基准测试为什么要按维度分组")]),
    ]),

    ("D 查询规划与 KNN 执行", [
        ("从 xBestIndex 到游标：三种查询计划的执行闭环",
         "一条带 MATCH、ORDER BY distance 与 LIMIT 的 SQL 被规划成 KNN，其余落到点查或全扫描",
         [("flow-chart", "xBestIndex 先找 MATCH、再找 rowid 等值、否则全扫描",
           "让读者看到三个判定条件的优先级，从而理解带 MATCH 的查询不会被点查分支抢走"),
          ("struct-layout", "idxStr 的 1 字节 header 加 N 个 4 字节块",
           "让读者看到首字符是查询计划、每块四个字符对应一个 argv，从而理解 xFilter 为什么能只靠 idxStr 反推参数含义"),
          ("sequence-diagram", "SQLite 规划器与 vec0 之间 idxStr、argvIndex、omit 的往返",
           "让读者看到 xBestIndex 写 argvIndex 与 omit、xFilter 按同序读 argv，从而理解被省略的约束不会重复传参"),
          ("step-machine", "vec0Filter 按首字符分派三条执行路径",
           "让读者看到长度校验通过后才 switch 查询计划，从而理解畸形 idxStr 会在进入执行前就被拒"),
          ("state-diff", "同一条 SQL 在 LIMIT 与 k = ? 下的 idxStr 差异",
           "让读者看到两种写法都产出同一个块类型但 argv 来源不同，从而理解为什么二者不能同时出现"),
          ("curve-plot", "estimatedCost 从点查 10 到全扫描 3000000 的量级差",
           "让读者看到三计划给出的代价数量级，从而理解规划器为什么在有 MATCH 时优先选 KNN")]),

        ("约束下推：分区键、距离阈值与 rowid in",
         "开发者可以在 KNN 查询里加 WHERE 分区键、distance 阈值或 rowid in (...)，不必自己先筛一遍",
         [("matrix-grid", "SQLITE_INDEX_CONSTRAINT 到 vec0_idxstr_kind 的映射",
           "让读者看到 MATCH、k、LIMIT、等值、范围约束各落到哪个块类型，从而理解哪些 WHERE 能下推、哪些会直接报错"),
          ("array-segments", "4 字符块内 kind、列号、运算符、填充的字节分工",
           "让读者看到分区约束第二字节是 A 加列号、第三字节是运算符，从而理解 xFilter 怎么反解出列号和比较符"),
          ("flow-chart", "rowid in 必须等 SQLite 3.38 以上才启用",
           "让读者看到编译期宏与运行时 libversion_number 两道门，从而理解老版本上 IN 约束为什么被忽略"),
          ("step-machine", "sqlite3_vtab_in_first/next 收集 rowid 并 qsort",
           "让读者看到收集完再排序，从而理解后续 bsearch 能在 chunk 位图上快速打标"),
          ("trace-path", "一次 distance 小于阈值的约束在 chunk 内逐槽打标",
           "让读者看到每个候选槽算完距离后再按运算符清 bit，从而理解阈值过滤发生在距离计算之后")]),

        ("KNN 分块扫描与两路 top-k 归并",
         "应用可以用 MATCH 查询在百万向量里拿到 k 个最近邻和距离，而不需要先把全表导出来",
         [("cache-hierarchy", "一组 chunk 从影子表页到内存候选表的路径",
           "让读者看到向量 blob 整块读入 baseVectors、validity 单独读，从而理解 I/O 次数按 chunk 而不是按行"),
          ("struct-layout", "chunk_distances、chunk_topk_idxs、bTaken 三块临时内存",
           "让读者看到它们分别按 chunk_size、k、chunk_size 除以 8 字节分配，从而理解一次 KNN 的内存开销怎么估"),
          ("flow-chart", "validity 与 rowid IN 两个位图先 AND 再算距离",
           "让读者看到 bitmap_and_inplace 把两套约束合成一个候选集，从而理解过滤条件不会漏掉已删除槽"),
          ("trace-path", "min_idx 在 chunk 内挑选前 k 个的下标轨迹",
           "让读者看到线性扫描版逐轮找最小并写 bTaken，从而理解候选不足 k 时 k_used 会小于 k"),
          ("array-segments", "merge_sorted_lists 把已排序 top-k 与当前 chunk 前 k 合并",
           "让读者看到两个游标按距离交错取较小者写进输出，从而理解跨 chunk 的全局 top-k 不需要二次排序")]),

        ("metadata 位图过滤下推",
         "分析师可以在 MATCH 查询里同时写 genre = 'film' 与 year > 2020，系统先按元数据位图筛再算距离",
         [("flow-chart", "xBestIndex 把 metadata 约束编成 & 块",
           "让读者看到第二字节是列号、第三字节是运算符，从而理解 IN 与 EQ 在块里用不同枚举"),
          ("step-machine", "vec0_set_metadata_filter_bitmap 逐槽构造 bmMetadata",
           "让读者看到先清空位图、按 kind 比较、再置位，从而理解文本和整数走的是两套比较器"),
          ("state-diff", "过滤前后候选位图 b 的变化",
           "让读者看到 bmMetadata 与 b 做 AND 后原本通过的槽被清 0，从而理解元数据过滤是位置级而不是行级"),
          ("matrix-grid", "metadata kind 与运算符的合法交叉表",
           "让读者看到 boolean 只允许 EQ 与 NE、IN 只允许整数与文本，从而理解错误发生在规划期而不是执行期")]),

        ("隐藏列与游标状态：k、distance、command",
         "开发者可以在 ORDER BY distance、k = ? 与以表名命名的命令列之间切换，控制 KNN 行为",
         [("struct-layout", "vec0_vtab 的隐藏列偏移公式",
           "让读者看到用户列之后依次是 command、distance、k，从而理解列号为什么会随用户列数浮动"),
          ("state-diff", "同一结果集在 KNN 与全扫描下 distance 列的值",
           "让读者看到全扫描和点查都返回 NULL、KNN 返回浮点，从而理解 distance 不是真实存储列"),
          ("flow-chart", "vec0Update 里 FTS5 风格命令的分派",
           "让读者看到命令列文本依次交给 rescore、IVF、DiskANN 处理器、返回 EMPTY 就往下传，从而理解一条命令只被一个索引认领"),
          ("curve-plot", "k 从 1 增到上限 4096 时的 k_used 与内存",
           "让读者看到 k_used 受候选数上限约束，从而理解为什么 k 超限会在 xFilter 期就被拒")]),
    ]),

    ("E IVF 倒排索引", [
        ("IVF 建表选项与影子表布局",
         "开发者可以在向量列上声明 INDEXED BY ivf(nlist=128, nprobe=10, quantizer=int8)，获得可训练的倒排索引",
         [("struct-layout", "Vec0IvfConfig 的四个字段与默认值",
           "让读者看到 nlist 默认 128、nprobe 省略后取 10、quantizer 默认 none、oversample 默认 1，从而理解省略选项时索引仍然可用"),
          ("graph-relate", "_ivf_centroids、_cells、_rowid_map、_vectors 四表的引用关系",
           "让读者看到 cell 按 centroid_id 分组、rowid_map 把用户 rowid 指到 cell_id 加 slot，从而理解删除一个向量为什么要同时动三个表"),
          ("array-segments", "一个 cell 内 validity、rowids、vectors 三段定长 blob",
           "让读者看到 64 个槽固定预分配、n_vectors 记录已用数，从而理解追加为什么不需要搬动整个 blob"),
          ("space-scale", "nlist 个质心与 CELL_MAX_VECTORS=64 的容量比例",
           "让读者看到每个质心可以挂多个 cell，从而理解 cell_id 为什么用自增 rowid 而不是质心编号")]),

        ("k-means++ 与 Lloyd 迭代：质心怎么算出来",
         "运维可以执行 compute-centroids 让系统从已有向量里学出 nlist 个质心",
         [("step-machine", "ivf_kmeans 的初始化、分配、更新三步循环",
           "让读者看到 assignments 变化为 0 时才 break，从而理解 25 轮上限只是保险而不是目标"),
          ("flow-chart", "ivf_kmeans_init_plusplus 按距离平方加权抽下一个质心",
           "让读者看到 total 非正时退回随机、否则按累计阈值选点，从而理解重复向量不会让初始化卡死"),
          ("state-diff", "第 0 轮与第 5 轮质心位置的变化",
           "让读者看到每轮用簇内均值覆盖旧质心，从而理解训练是可复现的迭代而不是一次性随机"),
          ("trace-path", "空簇出现时的最远点重生轨迹",
           "让读者看到 counts 为 0 时扫全部向量找离自己簇心最远的点，从而理解空簇不会被留成死质心")]),

        ("IVF 训练命令族",
         "运维可以用 SQL 命令重训质心、手工设质心、重分配向量、清空训练状态、运行时改 nprobe",
         [("sequence-diagram", "INSERT 命令列到 ivf_handle_command 的分派路径",
           "让读者看到命令先过 rescore 再过 IVF 再过 DiskANN，从而理解 unknown command 错误代表三家都没认领"),
          ("step-machine", "compute-centroids 的 SAVEPOINT、重算、RELEASE 流程",
           "让读者看到失败走 ROLLBACK TO 再 RELEASE，从而理解训练中途失败不会留下半套质心"),
          ("state-diff", "训练前后 _info 里 ivf_trained_N 的值",
           "让读者看到从 0 翻到 1，从而理解插入时走未分配 cell 还是走最近质心由这一行决定"),
          ("flow-chart", "compute-centroids 带 JSON 参数时的解析",
           "让读者看到 nlist、max_iterations、seed 用字符串查找从命令里取，从而理解格式写错会静默落到默认值")]),

        ("IVF KNN：质心筛选、cell 扫描与全精度重排",
         "应用可以用 IVF 索引查 k 近邻，并用 oversample 在量化粗排后换回精度",
         [("layer-graph", "查询向量到 nprobe 质心再到 cell 与槽的三级导航",
           "让读者看到同一个查询先选质心再扫 cell、最后定位槽，从而理解 IVF 不是逐行比较距离"),
          ("collection-state", "IvfCandidate 候选数组在插入与扩容时的内容",
           "让读者看到容量从 1024 起、不够时翻倍，从而理解 collect_k 增大时内存怎么涨"),
          ("trace-path", "一次查询实际扫描了哪些 cell、跳过了哪些质心",
           "让读者看到只有 nprobe 个质心和未分配 cell 进入 SQL 的 IN 列表，从而理解 nprobe 是召回与延迟的主旋钮"),
          ("state-diff", "粗排距离与 oversample 全精度重排后的候选顺序",
           "让读者看到前 k 乘 oversample 个候选被 _ivf_vectors 里的 float 向量重算，从而理解量化误差主要影响边界附近"),
          ("curve-plot", "nprobe 从 1 增到 nlist 时的召回与耗时",
           "让读者看到召回先涨后饱和，从而理解默认 10 是折中值"),
          ("flow-chart", "未训练时退回只扫未分配 cell 的分支",
           "让读者看到 trained 为 0 时直接构造未分配质心条件，从而理解训练前查询仍然可用但退化为暴力扫描")]),
    ]),

    ("F DiskANN 图索引", [
        ("DiskANN 节点 blob 布局与邻居量化",
         "开发者可以在向量列上声明 diskann(neighbor_quantizer=bit, n_neighbors=72)，把图结构存进影子表",
         [("struct-layout", "DiskANN 节点三块 blob 的字段与字节数",
           "让读者看到 validity 按位、neighbor_ids 按 i64、qvecs 按量化宽度，从而理解 72 邻居的节点到底占多少字节"),
          ("array-segments", "qvecs 块按邻居槽切成定长段",
           "让读者看到第 i 段从一个量化向量宽度处开始，从而理解随机访问一个邻居不需要读整块"),
          ("state-diff", "binary 与 int8 两种量化下同一邻居向量的字节",
           "让读者看到 1 bit 每维与 1 byte 每维的 32 倍差，从而理解邻居向量只用于粗排不用于最终距离"),
          ("graph-relate", "_vectors 与 _diskann_nodesNN 的分工",
           "让读者看到全精度向量和邻接表分表存，从而理解搜索时为什么要读两次 blob")]),

        ("LM-Search：候选表、访问集合与精确确认",
         "应用可以在 DiskANN 图里做近似 k 近邻查询，并且不会返回已删节点的陈旧边",
         [("collection-state", "候选表与访问集合在搜索中的实况",
           "让读者看到候选表按距离排序、visited 集合用开放寻址哈希，从而理解同一节点不会被重复展开"),
          ("tree-ops", "从 medoid 沿邻接表扩张的图遍历",
           "让读者看到每轮取最近未访问候选、读它的邻居再入表，从而理解贪婪束搜索停在候选全被访问时"),
          ("sequence-diagram", "每个候选从近似距离到 confirmed 的两次距离计算",
           "让读者看到邻居入表用量化距离、展开时再用全精度向量覆盖，从而理解输出距离是精确的"),
          ("trace-path", "一次搜索访问了哪些节点、跳过了哪些邻居",
           "让读者看到 visited 命中的邻居直接跳过、删掉的邻居读不到向量，从而理解未确认候选不进结果"),
          ("flow-chart", "search_list_size 小于 k 时上提到 k 的分支",
           "让读者看到两处钳制先取配置再保底 k，从而理解小搜索表配大 k 不会返回空结果"),
          ("state-diff", "近似距离被精确距离覆盖后候选表的排序变化",
           "让读者看到同一个 rowid 的距离被更新并重新冒泡，从而理解量化粗排只决定访问顺序")]),

        ("RobustPrune 与 alpha 多样性剪枝",
         "开发者可以让每个节点的邻居指向不同方向，避免所有边挤在同一个局部簇里",
         [("matrix-grid", "候选间距离矩阵与 alpha 判定格",
           "让读者看到 alpha 乘两候选间距离小于等于当前距离时该候选被剔除，从而理解 alpha 大于 1 为什么偏向多样性"),
          ("step-machine", "RobustPrune 按轮选最近再 alpha 剔除的循环",
           "让读者看到每轮只选一个、active 数组逐步清零，从而理解选满 R 个邻居就提前结束"),
          ("graph-relate", "新点邻居与反向边的成对写入",
           "让读者看到先写自己的节点、再逐个给邻居补边，从而理解两次写入缺一会让图不连通"),
          ("flow-chart", "反向边槽未满与已满的两条路径",
           "让读者看到未满直接占空槽、已满只替换更远的 worst，从而理解满槽不一定触发完整 RobustPrune"),
          ("curve-plot", "alpha 从 1.0 增到 1.5 时邻居方向覆盖与召回",
           "让读者看到默认 1.2 是折中点，从而理解过大的 alpha 会牺牲局部精度")]),

        ("缓冲批量插入与 flush",
         "运维可以设置 buffer_threshold，让批量导入先写全精度向量表、攒够一批再一次建图",
         [("step-machine", "diskann_insert 的写向量、入缓冲、计数、flush 四步",
           "让读者看到达到阈值才调用 flush，从而理解小批量导入不会反复重建图"),
          ("graph-relate", "_diskann_bufferNN 与 _diskann_nodesNN 的先后关系",
           "让读者看到缓冲期只有前者有行、flush 后前者清空，从而理解查询在缓冲期仍能命中全精度向量"),
          ("state-diff", "flush 前后缓冲表与邻接表的行数",
           "让读者看到缓冲表归零、节点表增长，从而理解 flush 不是删数据而是搬数据"),
          ("sequence-diagram", "flush 逐行调用 diskann_insert_graph 的顺序",
           "让读者看到边读边插、遇到错误立即 finalize 返回，从而理解中途失败会保留已插入部分")]),

        ("DiskANN 删除与陈旧边清理",
         "运维可以删除一个向量，系统修复它的反向边并清掉其它节点里残留的引用",
         [("step-machine", "diskann_delete 的判缓冲、读邻居、修复、删节点、清陈旧边五步",
           "让读者看到缓冲内的行只删两张表不碰图，从而理解缓冲期删除比图内删除便宜"),
          ("graph-relate", "被删节点的邻居与被补位的候选",
           "让读者看到 repair_reverse_edges 从被删节点的其它邻居里挑一个填空槽，从而理解图不会因为删点而断链"),
          ("trace-path", "scrub_deleted_rowid 全表扫描定位脏节点的轨迹",
           "让读者看到先轻量扫 validity 与 ids 收集 dirty 列表、再逐个完整读写，从而理解为什么要两趟而不是边扫边改"),
          ("state-diff", "清理前后某节点 qvecs 块里的残留量化向量",
           "让读者看到槽被 clear 后 id 写 0、量化向量清零，从而理解删掉的行不会从邻接 blob 里泄露"),
          ("flow-chart", "删到 medoid 时的处理分支",
           "让读者看到 medoid_handle_delete 换入口点，从而理解下一次查询不会从已删节点起步")]),
    ]),

    ("G Rescore、编译与生态", [
        ("Rescore：量化粗排表与全精度表双写",
         "开发者可以声明 INDEXED BY rescore(quantizer=bit, oversample=8)，用 1 bit 向量粗排、全精度向量精排",
         [("graph-relate", "_rescore_chunksNN 与 _rescore_vectorsNN 的双表分工",
           "让读者看到前者按 chunk 存量化、后者按 rowid 存 float，从而理解两阶段查询为什么要两张表"),
          ("struct-layout", "量化 blob 的槽宽与 oversample 配置字段",
           "让读者看到 bit 量化每维 1 bit、oversample 默认 8，从而理解内存与候选数的账怎么算"),
          ("step-machine", "rescore_on_insert 的双写顺序",
           "让读者看到先写量化 blob、再按 rowid 插全精度表，从而理解两步缺一会让精排读不到向量"),
          ("matrix-grid", "rescore 与 metadata、partition 列的不兼容格",
           "让读者看到 vec0_init 明确拒绝二者共存，从而理解混用会报建表错而不是查询错")]),

        ("Rescore 两阶段 KNN 与 blob_reopen 精排",
         "应用可以在量化粗排拿到 k 乘 oversample 个候选后，用全精度距离重新排序取前 k",
         [("flow-chart", "Phase 1 粗排与 Phase 2 精排的分界",
           "让读者看到 vec0_chunks_iter 先产出候选、rescore_knn 再逐候选读 float，从而理解两阶段不是两次独立查询"),
          ("array-segments", "cand_rowids/cand_distances 与 tmp 数组的双缓冲",
           "让读者看到每处理一个 chunk 就归并到 cand 数组，从而理解跨 chunk 候选不用全量重排"),
          ("sequence-diagram", "sqlite3_blob_open 后逐个 blob_reopen 的调用序列",
           "让读者看到只对第一个 rowid open 一次、其余 reopen，从而理解整数主键让精排成为常数时间定位"),
          ("state-diff", "粗排前 k 乘 8 个候选与精排后 k 个结果的次序",
           "让读者看到量化距离被全精度距离整体替换，从而理解 oversample 越大越接近真实 top-k"),
          ("curve-plot", "oversample 从 1 增到 128 时的召回与精排耗时",
           "让读者看到召回先升后饱和、耗时线性上涨，从而理解默认 8 的选择逻辑"),
          ("timeline-gantt", "粗排阶段与精排阶段在时间轴上的占比",
           "让读者看到精排只占少量候选却逐行 I/O，从而理解调 oversample 主要影响第二阶段")]),

        ("一次编译到处运行：条件编译、WASM、绑定与继承关系",
         "开发者可以在 Linux、macOS、Windows、浏览器 WASM 和 Python/Node/Ruby/Go/Rust 里用同一份核心 C",
         [("arch-layers", "从 sqlite-vec.c 到各语言绑定的依赖方向",
           "让读者看到绑定只负责初始化和字节序列化、核心算法不进绑定，从而理解换语言不需要重写索引"),
          ("flow-chart", "SQLITE_VEC_ENABLE_* 与 SQLITE_VERSION_NUMBER 的条件编译网",
           "让读者看到 DISKANN、RESCORE、IVF、AVX、NEON 各有开关、vtab_in 另看版本，从而理解同一源码在不同构建里能力不同"),
          ("graph-relate", "sqlite-vss 到 sqlite-vec 的继承与替换",
           "让读者看到 README 声明为后继、vec0 虚拟表取代旧路线，从而理解不能照搬 sqlite-vss 的使用经验"),
          ("state-diff", "WASM 入口与普通 C 入口的初始化差异",
           "让读者看到 wasm.c 用 auto_extension、CLI 用 core_init，从而理解浏览器里不需要 .load")]),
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
