# -*- coding: utf-8 -*-
"""pgvector 的特性清单与图规划（wiki v2）。

**这份文件与 vectorchord_features.py / faiss_hnsw_features.py / pg_features.py
同域但零条目复用**：可迁移的只有三条颗粒度判据与 17 类骨架。pgvector 不是
向量库的 C++ 内核、不是 PG 内核的存储层，也不是另一个带自研量化索引的 PG
扩展——它是「把向量当作一等 SQL 类型 + 用 PG 索引 API 接入两种近似最近邻
索引」的薄而深的扩展：四种 varlena 值类型（vector/halfvec/sparsevec/bit）、
六类距离函数、两套索引访问方法（ivfflat 的倒排列表 + hnsw 的分层图），
外加 SIMD 分派、二进制量化、迭代扫描与并行构建。卡点集中在 varlena 头与
维度、opclass 的 ORDER BY 注册、采样与 k-means、list 页链、图节点的多堆
TID 与相对指针、scan 锁与迭代续扫、vacuum 的图修复上。

源码锚点（实测自 D:\\opensource-repos\\extension\\pgvector，HEAD 5ffa949 = v1.0.0）：
  src/vector.c         1,272 行 —— 类型 I/O、距离算子、算术与聚合
  src/halfvec.c        1,229 行 —— 半精度类型的全套对应函数
  src/sparsevec.c      1,154 行 —— 稀疏类型的解析、校验与转换
  src/bitvec.c            70 行 —— bit 类型的 Hamming/Jaccard SQL 入口
  src/bitutils.c         306 行 —— bit 距离的标量/AVX512/SVE 实现与分派
  src/halfutils.c        605 行 —— half 距离的标量/F16C/SVE2 实现与分派
  src/vecutils.c          76 行 —— float 距离的 target_clones 实现
  src/sparseutils.c      147 行 —— 稀疏距离的双指针归并
  src/hnsw.h             591 行 —— HnswElement / 元页 / 元组 / GUC 声明
  src/hnsw.c             605 行 —— 索引 AM、代价估算、opclass 校验
  src/hnswbuild.c      1,241 行 —— 两阶段建图、并行构建、刷盘
  src/hnswinsert.c       857 行 —— 磁盘插入、重复节点、连接更新
  src/hnswscan.c         353 行 —— 分层搜索入口与迭代 gettuple
  src/hnswutils.c      1,741 行 —— 相对指针、候选堆、邻居选择
  src/hnswvacuum.c       988 行 —— 堆 TID 清理与图修复
  src/ivfflat.h          424 行 —— 元页/ListInfo/扫描状态声明
  src/ivfflat.c          537 行 —— 索引 AM、GUC、opclass 校验
  src/ivfbuild.c       1,134 行 —— 采样、排序、装页与并行
  src/ivfinsert.c        217 行 —— list 选择与插入页推进
  src/ivfkmeans.c        544 行 —— kmeans++ 与 Elkan 上下界迭代
  src/ivfscan.c          752 行 —— list 距离堆、二元堆与 tuplesort
  src/ivfutils.c         489 行 —— 元页/页链/list 更新工具
  src/ivfvacuum.c        202 行 —— 批量删除与 insertPage 回收
  sql/vector.sql       1,217 行 —— 类型、算子、opclass 的全部 SQL 声明
  src/*.c/.h 共 31 文件 / 13,295 行；sql 43 文件 / 1,614 行。
  repo_scale.py --show pgvector 登记 16,034 行 / 31 文件 / T0-微档。

**与同域前序项目的对照（源码 + README）**：
  - vectorchord 依赖 pgvector 的类型表示，但自带 vchordg / vchordrq 与低比特
    量化索引；pgvector 只提供 vector/halfvec/sparsevec/bit 与 ivfflat/hnsw，
    没有 Vamana 风格磁盘图，也不把量化向量类型注册成独立 opclass。
  - faiss / hnswlib 的 HNSW 是 C++ 独立内核，有自己的堆与访问表；pgvector
    的图节点直接落在 PG 缓冲页上，用 heaptids 数组和相对指针解决多版本与
    共享内存重映射，不是同一套实现。
  - pg_features.py 盘的是 PG 内核（页、事物、WAL、vacuum 的通用机制）；
    这里只借 PG 的索引 API 与缓冲管理器，opclass 注册与 GUC 是扩展侧的。
  - sqlite-vec / sqlite-vector 的向量是 sqlite 虚表列；这里是 PG 的 varlena
    类型 + index AM，KNN 只能走 ORDER BY <-> LIMIT，不是虚拟表查询。
  README 声明的两点已在源码核对：1.0 起 HNSW 迭代扫描默认开启
  （hnsw_iterative_scan 枚举 + GetScanItems 的 discarded 堆）；README 说
  halfvec 上限 4,000 维、binary quantization 可到 64,000 维，源码常量是
  HALFVEC_MAX_DIM 16000 / HNSW_MAX_DIM 2000，README 的「索引维度」限制来自
  opclass 与量化表达式，不是类型上限——正文按源码常量写，不照抄 README。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
D2/D3/D4/D5/D6 与 F1 跨多文件、多次状态跃迁、失败模式多，列深页；
C3/C4/C5 的采样-迭代-装页链同理；B5 的聚合状态与 F5 的 KNN 路径也算深页。
"""

# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "聚合状态：float8 数组上的 accum/combine/avg",
    "Elkan k-means：kmeans++ 初始化与上下界剪枝",
    "ivfflat 构建：采样、排序与按 list 装页",
    "probes 选择与最近 list 的最大堆",
    "相对指针：共享内存构建时的地址重映射",
    "hnsw 建图两阶段：内存图与落盘图",
    "HnswSearchLayer：候选堆、visited 与邻居剪枝",
    "迭代扫描：discarded 堆续扫与严格顺序",
    "hnsw 清理：堆 TID 回收与图修复",
    "hnsw 并行构建：共享图与完成信号",
    "KNN ORDER BY 从 SQL 到索引扫描的路径",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 向量值类型与磁盘表示", [
        ("vector：varlena 头加维度加 float 数组的可变长存储",
         "开发者 declare vector(3) 列时，数据以变长结构落盘：头部记维数，后面紧跟 float 数组，toast 时由 PG 统一处理",
         [("struct-layout", "Vector 的 vl_len_/dim/unused/x 四段排布",
           "让读者看到 VECTOR_SIZE 从 offsetof(Vector, x) 起算、把 4 乘 dim 加进 varlena 头，从而理解为什么取数必须先 detoast 再读 x"),
          ("space-scale", "VECTOR_MAX_DIM=16000 时单条向量占多少字节",
           "让读者看到 16000 个 float 加 8 字节头正好压在 varlena 上限内，从而理解列宽上限不是随意写的"),
          ("array-segments", "文本 '[1,2,3]' 到 InitVector 缓冲的切分",
           "让读者看到 vector_in 先扫 '['、用 strtof 推进 stringEnd、逐元素写 x[dim]，从而理解括号和逗号在哪里被消费"),
          ("state-diff", "typmod 不符时 vector() 只校验不拷贝",
           "让读者看到 vector() 只调 CheckExpectedDim 就返回原指针，从而理解显式转换和改类型的代价差在哪")]),

        ("vector_in 的文本解析与最短十进制输出",
         "开发者写 '[1,2,3]' 能入库、查出来还能保持最短十进制字符串，坏输入在入口就被拒绝而不是读出 NaN",
         [("flow-chart", "vector_in 遇到方括号、逗号与非法字符的分叉",
           "让读者看到起始非 '['、空串、逗号后非数字、尾随垃圾各是一条 ereport 出口，从而理解输入校验为何要在 strtof 前后各做一次"),
          ("trace-path", "strtof 与 stringEnd 推进每个元素的轨迹",
           "让读者看到 pt 每次被改成 stringEnd、CheckElement 卡住 NaN/Inf，从而理解一次解析为什么不会吞掉下一个元素"),
          ("state-diff", "ERANGE 与 CheckElement 拒绝的输入差异",
           "让读者看到越界值先报 out of range、NaN 再报 not allowed，从而理解两类错误码为什么不合并")]),

        ("halfvec：半精度位型与编译期分派开关",
         "开发者用 halfvec(1536) 把向量表压到一半，索引仍走同一套距离语义，编译器在目标平台上选更快的实现",
         [("struct-layout", "HalfVector 的 vl_len_/dim/unused/half x[] 布局",
           "让读者看到 half 可能是 _Float16 或 uint16、HALFVEC_SIZE 用 sizeof(half) 算长度，从而理解同一源码在两种 ABI 下的字节差异"),
          ("matrix-grid", "F16C_SUPPORT/FLT16_SUPPORT/HALFVEC_DISPATCH 的编译格",
           "让读者看到编译器按 __F16C__ 与 __FLT16_MAX__ 二选一、x86 再叠一层函数指针分派，从而理解头文件的条件编译不是冗余"),
          ("space-scale", "同维度 halfvec 与 vector 的内存占用比",
           "让读者看到 HALFVEC_MAX_DIM 与 VECTOR_MAX_DIM 同为 16000 但每维 2 字节对 4 字节，从而理解半精度换的是工作集不是上限")]),

        ("sparsevec：indices 在前 values 在后的紧凑布局",
         "开发者存高维稀疏向量时只付非零元素的空间，维度可以上到十亿而 nnz 仍限一万六",
         [("struct-layout", "SparseVector 头四个 int32 与 indices 段",
           "让读者看到 dim/nnz/unused 各占 4 字节、indices 是柔性数组首元素，从而理解二进制格式为什么要求下标 0 起且升序"),
          ("array-segments", "SPARSEVEC_VALUES 用 nnz 乘 4 跳过 indices",
           "让读者看到 values 指针由 offsetof 加 nnz 乘 sizeof(int32) 算出，从而理解浮点值段不需要单独存储偏移"),
          ("matrix-grid", "CheckNnz/CheckIndex/CheckElement 三道校验格",
           "让读者看到 nnz 超上限、下标越界或逆序、值为零各占一格，从而理解二进制表示为何禁止显式零值")]),

        ("稀疏距离的双指针归并",
         "开发者对两个 sparsevec 做 L2/内积/余弦/L1 时，引擎按升序下标一次扫过而不是展开成稠密数组",
         [("trace-path", "SparsevecL2SquaredDistance 中 bpos 的单调推进",
           "让读者看到 ai 大于 bi 时把 bpos 推到 j+1、相等时只累加差值平方，从而理解重复下标不会造成漏算"),
          ("flow-chart", "ai 与 bi 相等、大于、小于三条累加分支",
           "让读者看到大于时只累 b 的平方、尾部再补 b 的剩余项，从而理解稀疏 L2 不需要按维度遍历"),
          ("collection-state", "一次归并里两侧游标与剩余段的当前状态",
           "让读者看到 a 侧每走一步 b 侧最多回头 0 次，从而理解复杂度是 nnz 之和而不是维度乘积")]),
    ]),

    ("B 距离函数、算子与 SQL 接入", [
        ("四种稠密距离函数与 target_clones 分派",
         "开发者用 <-> <#> <=> <+> 做 KNN，底层浮点循环由编译器生成多份 ISA 版本供运行时挑选",
         [("graph-relate", "SQL 距离函数到 vecutils 实心函数的调用链",
           "让读者看到 l2_distance 调 VectorL2SquaredDistance、cosine_distance 调 VectorCosineSimilarity，从而理解算子只是薄包装"),
          ("matrix-grid", "四个算子符号到距离函数的映射格",
           "让读者看到 <-> 对 L2、<#> 对负内积、<=> 对余弦、<+> 对 L1，从而理解为什么同一列能注册多个 opclass"),
          ("curve-plot", "维度增长时余弦与 L2 的相对开销曲线",
           "让读者看到余弦多算两次平方和、L2 只算一次差平方，从而理解归一化步骤在宽向量上才显出代价")]),

        ("向量算子与 btree 比较：先比值再比维度",
         "开发者可以对 vector 列建 btree、做 < 和 = 比较，比较顺序和 PG 数组保持一致",
         [("trace-path", "vector_cmp_internal 先逐维比较再比 dim 的轨迹",
           "让读者看到 Min(a->dim,b->dim) 只走公共前缀、值全等才比维度，从而理解 [1,2] 与 [1,2,0] 的不等关系"),
          ("matrix-grid", "六个比较算子落到 vector_cmp 结果的格",
           "让读者看到 lt/le/eq/ne/ge/gt 都共用同一个内部比较，从而理解新增比较算子不需要新算法"),
          ("flow-chart", "比较循环里小于、大于与走完前缀的分叉",
           "让读者看到一旦某维分出大小就立即返回，从而理解前缀相同的长向量不会做无谓的全维扫描")]),

        ("opclass：把距离算子注册成可排序的索引访问方法",
         "开发者写 USING hnsw 或 USING ivfflat 时，PG 靠 opclass 知道哪个算子配哪个支持函数",
         [("graph-relate", "CREATE OPERATOR CLASS 到 OPERATOR 1 FOR ORDER BY float_ops 的注册链",
           "让读者看到 OPERATOR 1 绑定 <-> 并声明 float_ops 排序族，从而理解 KNN 为什么只能走 ORDER BY 而非 WHERE"),
          ("matrix-grid", "l2/ip/cosine/l1 四种 opclass 在两种 AM 下的函数组合",
           "让读者看到 ivfflat 的 ip/cosine 多登记 norm 与 spherical 函数而 hnsw 只需 1 到 2 个，从而理解两种索引的训练差异"),
          ("flow-chart", "hnswvalidate 检查支撑函数编号与签名的分支",
           "让读者看到缺省的 NORM/TYPE_INFO 被放过、其余缺号直接判失败，从而理解自定义 opclass 的准入条件")]),

        ("负内积与 spherical 距离：为何用 ASC 排序",
         "开发者想按内积排序时写 <#> 得到的是负值，乘回 -1 才是相似度；余弦用 1 减去距离",
         [("state-diff", "inner_product 与 vector_negative_inner_product 的符号翻转",
           "让读者看到后者只在前者结果前加负号，从而理解索引 ASC 扫描如何模拟最大内积"),
          ("curve-plot", "内积正负与 ASC 返回顺序的对应曲线",
           "让读者看到内积越大负内积越小、越先被返回，从而理解排序方向不是写反了"),
          ("trace-path", "vector_spherical_distance 的钳制与 acos 轨迹",
           "让读者看到先把点积夹到 [-1,1] 再除以 M_PI，从而理解精度误差不会让 acos 变成 NaN")]),

        ("聚合状态：float8 数组上的 accum/combine/avg",
         "开发者对向量列做 avg 或 sum 时，引擎用 [计数, 各维和] 的 float8 数组做状态并可跨并行 worker 合并",
         [("struct-layout", "float8 状态数组 [n, x1, ..., xd] 的布局",
           "让读者看到 STATE_DIMS 取数组长度减一、statevalues[0] 存计数，从而理解状态为何比向量多一格"),
          ("step-machine", "vector_accum 追加一条向量后 n 与各维和的推进",
           "让读者看到新数组时 dim 取新值、否则先 CheckExpectedDim 再逐维相加，从而理解维度不一致在累加期就报错"),
          ("flow-chart", "vector_combine 的四个维度分支",
           "让读者看到两边空、仅一边空、两边同维三条路径各有不同状态来源，从而理解并行合并不是简单相加"),
          ("state-diff", "溢出检查前后 float8 和的变化",
           "让读者看到 isinf 触发 float_overflow_error、avg 用 n 去除，从而理解空集合返回 NULL 而不是零向量")]),
    ]),

    ("C IVFFlat 倒排索引", [
        ("ivfflat 元页与 list 页的磁盘布局",
         "开发者建 ivfflat 索引后，元页记维数与列表数，列表页挂中心向量，条目页用 nextblkno 串成链表",
         [("struct-layout", "IvfflatMetaPageData 与 IvfflatPageOpaqueData 字段",
           "让读者看到 magicNumber/version/dimensions/lists 都排在元页内容区，从而理解读索引第一步必须先校验版本"),
          ("space-scale", "IVFFLAT_MAX_LISTS=32768 时的列表页预算",
           "让读者看到每个 list 至少占一个列表项和一个起始页，从而理解 lists 不是越大越好"),
          ("graph-relate", "元页、列表页与条目页之间的 nextblkno 链",
           "让读者看到 IvfflatListData 用 startPage/insertPage 指到链表两端，从而理解顺序扫描为何从 HEAD_BLKNO 起步")]),

        ("蓄水池采样：与 ANALYZE 相同的取样逻辑",
         "开发者建索引时不必全表训练，引擎按块抽样并用蓄水池保留固定数量样本",
         [("step-machine", "SampleRows 到 AddSample 再到 reservoir_get_next_S 的推进",
           "让读者看到 rowstoskip 为 -1 时才初始化跳过数、样本满后按随机 k 替换，从而理解采样不会偏向表头"),
          ("trace-path", "BlockSampler_Next 与 rowstoskip 的轨迹",
           "让读者看到抽样块由 pg_prng 决定、每块内仍扫整页，从而理解样本覆盖与表物理顺序无关"),
          ("matrix-grid", "lists 乘 50 与 10000 下限的样本数取值格",
           "让读者看到小表样本被 maxTuples 夹住、大表按 lists 放大，从而理解为什么会提示 low recall")]),

        ("Elkan k-means：kmeans++ 初始化与上下界剪枝",
         "开发者建索引时的聚类不是朴素迭代，引擎用 kmeans++ 选初始中心、用上下界跳过大部分距离计算",
         [("step-machine", "500 次迭代里 lowerBound 与 upperBound 的推进",
           "让读者看到每轮先算半中心距、再按剪枝条件更新上下界、最后收紧新中心距离，从而理解收敛判据是 changes 为零"),
          ("matrix-grid", "upperBound 与 s[c(x)]、lowerBound 的剪枝判定格",
           "让读者看到四条跳过条件各挡掉一部分样本，从而理解 Elkan 为什么比逐点重算快"),
          ("graph-relate", "samples、centers、closestCenters 与 lowerBound 的指向",
           "让读者看到 lowerBound 按 j 乘 numCenters 加 k 索引、closestCenters 每样本一格，从而理解内存预算为何随样本数平方涨"),
          ("curve-plot", "迭代轮数与距离计算量的下降曲线",
           "让读者看到 bound 收紧后被跳过的样本越来越多，从而理解训练成本集中在前几轮")]),

        ("ivfflat 构建：采样、排序与按 list 装页",
         "开发者 CREATE INDEX 时引擎先把每行归到最近中心，再按 list 聚簇写页，向量列与堆 TID 一起进排序",
         [("flow-chart", "InitBuildState 校验 varbit、维度与内存的分支",
           "让读者看到 varbit 列被直接拒绝、无 typmod 报缺维度、超上限给 halfvec 提示，从而理解建索引失败发生在哪一关"),
          ("array-segments", "sortdesc 的 list、tid、vector 三列虚拟元组",
           "让读者看到 AddTupleToSort 先找 closestCenter 再填槽，从而理解排序键为什么是 list 而不是距离"),
          ("step-machine", "InsertTuples 逐 list 写 startPage 与 insertPage 的推进",
           "让读者看到每个 list 申请新缓冲、页满时追加、结束后回写 ListInfo，从而理解扫描时怎样只碰被探测的列表"),
          ("state-diff", "并行与串行构建下 centers 的来源差异",
           "让读者看到并行时中心经共享内存广播、串行时留在私有上下文，从而理解两种路径的索引内容一致")]),

        ("probes 选择与最近 list 的最大堆",
         "开发者调 ivfflat.probes 时，引擎只扫最近的若干列表并用二元堆维护候选距离",
         [("collection-state", "listsHeap 中 maxProbes 个最近 list 的当前状态",
           "让读者看到堆里始终留距离最小的列表、最远者被替换，从而理解 probes 直接决定扫描页数"),
          ("tree-ops", "pairingheap 里最远 list 的替换路径",
           "让读者看到新中心更近时先 remove_first 再 add，从而理解堆大小为什么能保持常量"),
          ("flow-chart", "GetScanLists 里 scanlist 复用与 maxDistance 更新",
           "让读者看到前 probes 个直接入堆、之后只有更近才替换，从而理解 list 页链本身无需重排"),
          ("curve-plot", "probes 增加时召回率与扫描页数的取舍",
           "让读者看到曲线在列表数平方根附近出现拐点，从而理解默认值 -1 的来源")]),
    ]),

    ("D HNSW 分层图索引", [
        ("HnswElement 与 10 个 heaptids 的图节点布局",
         "开发者向表插入重复向量时，同一个图节点能挂最多 10 个堆 TID，更新不必重建整张图",
         [("struct-layout", "HnswElementData 的 next/heaptids/level/deleted/version/neighbors",
           "让读者看到 HNSW_HEAPTIDS 是编译期常量、deleted 与 version 各占一字节，从而理解节点状态为何可以原地翻转"),
          ("space-scale", "HNSW_MAX_SIZE 页面预算与节点元组大小",
           "让读者看到元素元组和邻居元组尽量放同页、否则记录 neighborPage，从而理解大向量为什么会多一次页读"),
          ("graph-relate", "element 到 neighbors 到 NeighborArray.items 的指向",
           "让读者看到 HnswGetNeighbors 按层取数组、越层直接报错，从而理解分层邻居不是扁平数组")]),

        ("相对指针：共享内存构建时的地址重映射",
         "开发者并行建 HNSW 索引时，同一块共享内存在各 worker 里映射地址不同，图指针必须存偏移而不是绝对地址",
         [("state-diff", "base 为空与 base 等于 hnswarea 时同一字段的差异",
           "让读者看到 HnswPtrAccess 在私有内存直接取 ptr、共享内存走 relptr_access，从而理解同一套建图代码能跑两种模式"),
          ("flow-chart", "HnswPtrIsNull 与 relptr 空值判定的分支",
           "让读者看到空指针在两种模式下分别用 ptr==NULL 与 relptr_is_null 判断，从而理解混入两种指针会静默出错"),
          ("trace-path", "元素指针从相对偏移还原到 worker 地址的轨迹",
           "让读者看到 base 由 buildstate->hnswarea 提供、每个 worker 独立映射，从而理解跨进程传递图为什么不需要重定位")]),

        ("hnsw 建图两阶段：内存图与落盘图",
         "开发者建索引时若 maintenance_work_mem 够大就一次在内存建完图再刷盘，不够则先刷一部分再逐条插入",
         [("timeline-gantt", "内存阶段、FlushPages、磁盘插入与预写日志阶段的时间重叠",
           "让读者看到图填满内存时切换阶段、最后统一扫描写日志，从而理解构建时间与内存预算的交换"),
          ("step-machine", "FindDuplicateInMemory 到 AddElementInMemory 再到 UpdateNeighborsInMemory 的推进",
           "让读者看到重复向量只追加 TID、新元素挂进链表头、邻居反向链接同步更新，从而理解图连通性在刷盘前已确定"),
          ("state-diff", "FlushPages 前后 graphCtx 与磁盘元组的变化",
           "让读者看到内存图被重置、磁盘上多出元素页与邻居页，从而理解刷盘后再插只能走 UpdateGraphOnDisk"),
          ("flow-chart", "内存不足与图已完成两条出口",
           "让读者看到 flushed 标志决定后续 insert 是否转成 building 模式，从而理解同一函数被构建与运行时复用")]),

        ("HnswSearchLayer：候选堆、visited 与邻居剪枝",
         "开发者做 KNN 查询时，引擎从元页入口逐层下降，在第 0 层用 ef_search 大小的候选集换召回",
         [("collection-state", "w 列表与 discarded 堆此刻装了什么",
           "让读者看到最近候选与丢弃候选分属两个容器，从而理解迭代扫描为何能从丢弃集续上"),
          ("tree-ops", "逐层下降时从入口点到第 0 层的下切路径",
           "让读者看到每层 ef 取 1、只有第 0 层用 ef_search，从而理解高层只是粗定位"),
          ("flow-chart", "CheckElementCloser 与 SelectNeighbors 的剪枝分支",
           "让读者看到 closer 集合先占满、再按距离与多样性替换，从而理解邻居数上限 m 不是硬截断"),
          ("trace-path", "一次查询从 HnswGetEntryPoint 到第 0 层候选的轨迹",
           "让读者看到入口从元页读取、每层返回的新入口传入下层，从而理解读元页为什么在搜索最前面")]),

        ("迭代扫描：discarded 堆续扫与严格顺序",
         "开发者开启 hnsw.iterative_scan 后，一次不满足 LIMIT 的查询能接着上次丢弃的候选继续，而不是截断结果",
         [("state-diff", "strict、relaxed 与 off 三种模式返回候选的差异",
           "让读者看到 strict 用 previousDistance 挡住乱序、relaxed 允许近似顺序，从而理解召回与顺序保证的取舍"),
          ("sequence-diagram", "hnswgettuple 到 ResumeScanItems 再到 HnswSearchLayer 的往返",
           "让读者看到首轮结果耗尽后从 discarded 取一批作新入口、续扫期间靠共享锁挡住并发删除，从而理解续扫不是重新求一次图搜索"),
          ("flow-chart", "达到 maxScanTuples 或 maxMemory 时的分流",
           "让读者看到超限时不续扫而是倒出剩余候选，从而理解 work_mem 乘数直接约束单次扫描上限")]),

        ("hnsw 清理：堆 TID 回收与图修复",
         "开发者删行或 vacuum 后，引擎先摘掉元素上的无效堆 TID，再把指向已删节点的邻居重新连好",
         [("step-machine", "RemoveHeapTids 到 deleting 哈希再到 RepairGraph 的推进",
           "让读者看到删除列表先收集、再判定哪些邻居需要更新，从而理解两遍扫描为什么必须分开"),
          ("state-diff", "修复前后邻居元组 indextids 的变化",
           "让读者看到失效 TID 被新邻居替换、空槽被压紧，从而理解图不会随删除逐次退化"),
          ("flow-chart", "NeedsUpdated 的删除邻居与第 0 层未满判定",
           "让读者看到命中删除集合或末位无效都会触发修复，从而理解插入失败留下的空槽也会被这次清理补上")]),
    ]),

    ("E 量化、半精度与 CPU 分派", [
        ("binary_quantize：符号位压成 bit 向量",
         "开发者对宽向量做二值量化后，每维只剩一个符号位，索引体积骤降但只能做粗排",
         [("array-segments", "每 8 个 float 压成 1 字节的位序",
           "让读者看到第 7 到 0 位对应 8 个维度、主循环按 i 加 8 推进，从而理解 bit 向量的位序与维度一一对应"),
          ("matrix-grid", "维度不是 8 倍数时尾部位的处理格",
           "让读者看到尾部循环只置高位对应的 bit、其余保持零，从而理解短尾不会污染前一个字节"),
          ("flow-chart", "binary_quantize 主循环与尾部循环的分叉",
           "让读者看到 count 取 dim 除 8 再乘 8，从而理解为什么量化结果按 VarBit 而不是 bytea 返回")]),

        ("bit 距离：Hamming 与 Jaccard 的 CPU 分派",
         "开发者用 <~> 和 <%> 对 bit 向量做距离，运行时按 CPU 能力选 popcount 或标量路径",
         [("step-machine", "BitvecInit 把函数指针指向默认、Avx512 或 Sve 实现的推进",
           "让读者看到初始化只做一次选择、之后 SQL 调用走同一函数指针，从而理解热路径上没有条件分支"),
          ("matrix-grid", "AVX512VPOPCNTDQ 与 SVE 可用性的组合格",
           "让读者看到 XSAVE、ZMM 寄存器与特性位三项全过才选向量路径，从而理解老 CPU 为何自动退回标量"),
          ("curve-plot", "位宽增长时 popcount 路径与标量路径的吞吐差",
           "让读者看到向量路径在长 bit 向量上拉开差距，从而理解量化配合宽向量的意义")]),

        ("halfvec 距离：F16C 与 SVE2 函数指针分派",
         "开发者用半精度列做 KNN 时，距离计算在支持的 CPU 上走 F16C 或 SVE2，否则退回标量",
         [("step-machine", "HalfvecInit 选择 Default、F16c 与 Sve2 实现的推进",
           "让读者看到四个函数指针被统一替换、不支持的平台保留默认实现，从而理解结果精度在两条路径上一致"),
          ("flow-chart", "SupportsCpuFeature 的 XSAVE 与 XMM/YMM 检查链",
           "让读者看到先看 OSXSAVE、再查 _xgetbv 寄存器位、最后查特性位，从而理解缺任一项都不能执行 F16C"),
          ("graph-relate", "SQL 函数到 halfvec_* 再到距离函数指针的调用",
           "让读者看到 halfvec_l2_distance 只做参数校验、真正的循环在函数指针里，从而理解分派对 SQL 层透明")]),

        ("target_clones：一份 float 距离源码生成多 ISA 版本",
         "开发者在 x86-64-v3/v4 机器上跑稠密距离时，编译器生成的多个克隆由 glibc 自动挑选",
         [("arch-layers", "编译器属性层与 vecutils.c 实心函数层的依赖方向",
           "让读者看到 VECTOR_TARGET_CLONES 只贴在四个函数定义上、不侵入调用方，从而理解加 ISA 不需要改索引代码"),
          ("state-diff", "default、x86-64-v3 与 avx512f 三份克隆的同一份源码",
           "让读者看到源码只有一份循环、产物是多份机器码，从而理解维护成本为何没有随 ISA 数增长"),
          ("curve-plot", "维度增加时三份克隆的相对收益",
           "让读者看到宽向量上向量化克隆优势放大，从而理解短向量不必为分派付出额外代价")]),
    ]),

    ("F 构建维护、规划器与 KNN 执行", [
        ("hnsw 并行构建：共享图与完成信号",
         "开发者调大 maintenance_work_mem 建大索引时，多个 worker 共享同一块图并靠条件变量通知完成",
         [("collection-state", "HnswShared 里的 nparticipantsdone 与 workersdonecv",
           "让读者看到完成计数与条件变量并存、mutex 保护可变字段，从而理解 leader 怎样知道所有 worker 收工"),
          ("sequence-diagram", "leader 到 worker 再到 leader 的参与与收尾往返",
           "让读者看到共享段先初始化、worker 各自扫描并插入、结束递增计数唤醒 leader，从而理解进度汇总不需要逐条回传"),
          ("space-scale", "hnswarea 与每 worker 私有 HnswBuildState 的地址划分",
           "让读者看到整块图在共享区、状态在各进程私有区，从而理解相对指针在这里为何不可省")]),

        ("ivfflat 并行构建：共享排序与中心广播",
         "开发者并行建 ivfflat 索引时，worker 只拿共享的中心与排序状态，各自把元组送到 tuplesort",
         [("collection-state", "IvfflatShared 与 Sharedsort 中的可变状态",
           "让读者看到 reltuples 与 nparticipantsdone 都由 mutex 保护，从而理解并行阶段统计为何需要汇总"),
          ("sequence-diagram", "leader 广播 centers 与 worker 排序的往返",
           "让读者看到中心经共享内存传给每个 worker、排序结果再汇总写页，从而理解训练只需做一次"),
          ("state-diff", "并行与串行构建下元组来源的差异",
           "让读者看到两种路径都经 AddTupleToSort、只是扫描分片不同，从而理解最终索引布局一致")]),

        ("GUC 与 reloption：probes、ef_construction 和列表数",
         "开发者用 SET ivfflat.probes 或 SET hnsw.ef_search 调查询行为，用 WITH (ef_construction=) 调建图候选宽度，用 WITH (lists=) 调列表数",
         [("graph-relate", "DefineCustomIntVariable 到全局变量的绑定",
           "让读者看到 GUC 名与 C 全局变量一一对应、作用域是 PGC_USERSET，从而理解会话级调整为何立即生效"),
          ("matrix-grid", "probes 默认值 -1 与显式正数的取值格",
           "让读者看到 -1 被翻译成列表数平方根、0 被 CheckProbes 拒绝，从而理解默认值不是魔数"),
          ("flow-chart", "IvfflatCheckProbes 拒绝零值与其他 GUC 的校验分支",
           "让读者看到只有 0 被单独挡掉、上限等于列表数，从而理解误配不会让查询直接走全表")]),

        ("代价估算：两种索引被规划器采用的门槛",
         "开发者写了 ORDER BY <-> LIMIT 却发现 planner 不选索引时，代价函数已提前判了不可行",
         [("flow-chart", "没有 orderby 或预计取全表时返回无穷大的分支",
           "让读者看到 indexorderbys 为空与 tuple_fraction 小于等于零各是一条拒绝路，从而理解索引为什么不会替代顺序扫描"),
          ("curve-plot", "tuples 增长时 hnsw ratio 与 ivfflat ratio 的变化",
           "让读者看到 hnsw 按对数层估算、ivfflat 直接按 probes 除 lists，从而理解两种索引的启动代价差异"),
          ("state-diff", "启用与禁用索引时 disabled_nodes 与 cost 的差异",
           "让读者看到新版本用 disabled_nodes 而非无穷大来表示排除，从而理解读旧文档会得出错误结论")]),

        ("KNN ORDER BY 从 SQL 到索引扫描的路径",
         "开发者写 SELECT ... ORDER BY embedding <-> '[1,2,3]' LIMIT 5，引擎把排序键交给索引而非排完序再过滤",
         [("sequence-diagram", "ORDER BY 到落盘扫描回调再到 xs_heaptid 的往返",
           "让读者看到扫描键经过 beginscan/rescan/gettuple、每次只回一个堆 TID，从而理解 LIMIT 为什么能提前终止"),
          ("flow-chart", "IsMVCCSnapshot 与 orderByData 为空的拒绝分支",
           "让读者看到非 MVCC 快照直接报错、无排序键也报错，从而理解索引不能维持 pin 的约束"),
          ("trace-path", "从 opclass FUNCTION 1 到 distfunc 的调用轨迹",
           "让读者看到 ivfflat 用 procinfo 取函数、hnsw 用 HnswInitSupport 填 FmgrInfo，从而理解自定义类型接入的最小契约")]),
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
    std = pages - deep
    return dict(pages=pages, figs=figs, deep=deep, std=std,
                words=deep * 6800 + std * 4500)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<20}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
