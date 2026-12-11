# -*- coding: utf-8 -*-
"""sqlite-vector 的特性清单与图规划（wiki v2）。

**这份文件与 sqlite_vec_features.py 同构但条目零复用**：可迁移的只有三条颗粒度
判据与 17 类骨架。sqlite-vector 的主线不是"虚拟表 + 可建索引"，而是
"普通表 BLOB → 零预建索引 → 运行时 SIMD 全扫描 → 可选的量化 / TurboQuant 低比特表示"，
卡点集中在 BLOB 编码契约、距离分派、SIMD 能力探测、量化表示与查表打分上。

源码锚点（实测自 D:\\opensource-repos\\extension\\sqlite-vector）：
  sqlite-vector.c     4,074 行（非空 3,462）—— 全部 SQL 函数注册、vector_init、
                        选项解析、JSON/BLOB 编码、TurboQuant 码本与旋转、量化重建、
                        表值扫描的 xConnect/查询规划回调/xFilter/xNext、Top-K 堆
  sqlite-vector.h        36 行（非空    27）—— SQLITE_VECTOR_VERSION 与唯一导出入口
                        sqlite3_vector_init
  distance-cpu.c        994 行（非空   821）—— CPU 兜底内核、CPUID/XgetBV 能力探测、
                        init_distance_functions 阶梯分派、单一 Turbo LUT 实现
  distance-cpu.h        139 行（非空   123）—— vector_type / vector_qtype /
                        vector_distance 三个枚举与 float16/bfloat16 位转换
  distance-avx2.c     1,048 行（非空   854）—— x86 AVX2 距离内核
  distance-avx512.c   1,027 行（非空   815）—— x86 AVX-512 距离内核
  distance-sse2.c     1,140 行（非空   902）—— x86 SSE2 距离内核
  distance-neon.c     1,251 行（非空 1,042）—— ARM NEON 距离内核
  distance-rvv.c      1,038 行（非空   809）—— RISC-V RVV 距离内核
  六个 distance-*.h 合计 88 行（非空 72）—— 各后端 init 入口声明
  以上 src/ 自写 C/H 合计 10,837 行（非空 8,925），总行数口径（含空行）。
  SCALE.yml 登记的 289,541 行是全仓口径，含 vendored 的 libs/sqlite3.c
  （约 28 万行 amalgamation）与 libs/fp16/，本清单一律不计入特性。

**与 sqlite-vec 的对照（来自 docs/wiki/extension-review.md，已按源码复核）**：
  - sqlite-vec（asg017）是 vec0 虚拟表 + 影子表 + IVF/DiskANN/rescore 可建索引；
    其 vec0 / 影子表 / chunk+validity / xBestIndex 约束下推 / k-means 质心 /
    RobustPrune / blob_reopen 精排一律不属于本清单。
  - sqlite-vector（sqliteai）把向量存进**普通表 BLOB**，不建虚拟表、不预建索引；
    查询走 vector_full_scan / vector_quantize_scan 表值函数的 SIMD 全扫描，
    可选 vector_quantize 生成普通表形式的量化表示，TurboQuant 2/3/4bit 用
    scale + packed codes 加 SIMD 查表打分，不重建向量。
  - 同构但实现不同的部分：距离枚举/分派、按 CPU 能力的条件编译、1bit/8bit 量化、
    k 近邻 Top-K、跨平台绑定。骨架可以复用，条目必须重盘。
  - 源码事实补充：`vector_distance` 是 C 层枚举类型（distance-cpu.h），
    **不是**注册的 SQL 函数；距离的 SQL 暴露方式是表值扫描的 `distance` 输出列
    （VECTOR_COLUMN_DISTANCE）。清单按源码写，不按二手描述写。

深页判据按设计文档 §3.2：只看"怎么实现的"是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨多个函数甚至多个文件才能讲清。
DEEP = {
    "一次加载拿到全部 SQL 入口：幂等探测、注册顺序与元数据表",
    "vector_init：把普通表的一列声明成向量",
    "key=value 选项串：宽容解析、明确拒绝与默认值",
    "vector_as_* 家族：JSON 文本与裸 blob 两个入口",
    "六种元素类型与字节宽度：float16、bfloat16、int8、uint8、1bit",
    "rowid 与 WITHOUT ROWID：整数主键怎么进扫描 SQL",
    "六种距离与别名归一：L2、COSINE、DOT、HAMMING 等",
    "dispatch_distance_table：二维函数指针表与边界检查",
    "六套 SIMD 内核：按 CPU 能力阶梯分派",
    "vector_quantize：从原始向量生成量化表示",
    "UINT8 / INT8 的 scale、offset 与 AUTO 选择",
    "max_memory=30MB 与分批写量化表",
    "量化结果的跨连接共享、表命名与替换",
    "preload / cleanup / memory：引用计数与并发扫描",
    "qtype=TURBO 与 qbits=2/3/4 的合法组合",
    "旋转码本：splitmix64、boundaries 与 centroids",
    "低比特行格式：scale + packed codes，不重建向量",
    "查询端 LUT：query_lut 与 norm_lut",
    "TurboQuant 按距离打分：DOT、COSINE、L2、SQUARED_L2",
    "vector_full_scan 精确扫描与 Top-K 堆",
    "表值函数的双模式：top-k 与 streaming",
    "一次编译到处运行：平台矩阵、WASM 与条件编译",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 扩展入口与列声明", [
        ("一次加载拿到全部 SQL 入口：幂等探测、注册顺序与元数据表",
         "应用只要加载一次扩展，就同时拿到向量函数、两个表值扫描模块和一份可打印的版本号与后端名",
         [("arch-layers", "sqlite3_vector_init 一次注册的三层 SQL 对象",
           "让读者看到 14 个标量函数、vector_full_scan 与 vector_quantize_scan 两组表值模块、_sqliteai_vector 元数据表都由同一个入口挂进连接，从而理解为什么加载之后不需要额外的初始化语句"),
           ("flow-chart", "SELECT vector_version() 的幂等探测分支",
            "让读者看到入口先试执行一次版本查询、成功就直接返回，从而理解重复加载不会把同一连接的函数表注册两遍"),
           ("state-diff", "创建函数与创建模块失败时的清理差异",
            "让读者看到 ctx 挂在 vector_version 的析构器上、其余注册失败走 cleanup 不重复释放，从而理解注册中途失败为什么不会留下双重释放"),
           ("struct-layout", "_sqliteai_vector 元数据表的四列结构",
            "让读者看到 tblname、colname、key、value 组成复合主键，从而理解每个表列的维度、量化类型与 scale 为什么能跨连接持久化")]),

        ("vector_init：把普通表的一列声明成向量",
         "开发者可以对一张已经存在的普通表调用 vector_init，声明类型、维度和距离，之后这一列就能被扫描",
         [("flow-chart", "sqlite_sanity_check 的表、列、BLOB 三道门",
           "让读者看到先查表存在、再查列存在、最后查列亲和类型是 BLOB，从而理解把向量列声明成 TEXT 会在初始化期就被拒"),
           ("struct-layout", "vector_options 的七个字段与默认值",
            "让读者看到 FLOAT32、L2、30MB、AUTO 量化、qbits=4 由 vector_options_init 一次填好，从而理解省略选项时为什么仍有一套完整可用的配置"),
           ("state-diff", "重复 vector_init 时维度、类型、归一化标志的一致性检查",
            "让读者看到三个字段任一不一致就报错、全都一致就直接返回，从而理解重复初始化是幂等的而不是覆盖旧配置"),
           ("sequence-diagram", "从 vector_init 到 vector_context_add 的调用顺序",
            "让读者看到解析选项、校验必填、查已有表、再写入 vector_context 的顺序，从而理解表列上下文为什么必须在任何扫描之前建立")]),

        ("key=value 选项串：宽容解析、明确拒绝与默认值",
         "用户可以写 dimension=768,type=FLOAT32,distance=COSINE,normalized=1 这样一串选项，写错的片段不会污染其它选项",
         [("step-machine", "parse_keyvalue_string 的逐字符推进",
           "让读者看到跳过空白、取等号左边的键、取逗号左边的值、再推进到下一对，从而理解缺等号的片段为什么被跳过而不是报错"),
           ("graph-relate", "键名到 vector_keyvalue_callback 各分支的分派",
           "让读者看到 type、dimension、normalized、max_memory、qtype、qbits、distance 共用同一个回调，从而理解未知键被静默忽略是有意的兼容策略"),
           ("state-diff", "合法 64MB 与非法 64 megabytes 的 max_memory 解析",
           "让读者看到 human_to_number 只认 KB/MB/GB 后缀、非法值直接返回错误，从而理解内存预算写错不会退化成默认 30MB"),
           ("curve-plot", "维度从 1 增到 MAX_VECTOR_DIMENSION 时的溢出边界",
           "让读者看到 strtol 先留在 long 里做范围检查再转成 int，从而理解超大维度为什么在解析期就被拦住而不是在量化时整数溢出")]),
    ]),

    ("B 普通表 blob 与向量编码", [
        ("普通表 blob：零虚拟表、零预建索引的存储契约",
         "开发者用一条 CREATE TABLE 加一个 blob 列就能存向量，不需要建索引、不需要等待预处理，插入后立即可查",
         [("struct-layout", "六种存储类型的每维字节宽度",
           "让读者看到 FLOAT32 为 4、FLOAT16 与 BFLOAT16 为 2、INT8 与 UINT8 为 1、1BIT 按位打包，从而理解同一批向量在不同类型下的磁盘体积差"),
           ("graph-relate", "用户表、量化表与元数据表的三表分工",
            "让读者看到原始向量留在用户普通表、量化表示进 vector0_* 普通表、列配置进 _sqliteai_vector，从而理解查询期读的是哪一份数据"),
           ("space-scale", "一百万条 768 维向量在各类型下的空间占比",
            "让读者看到 FLOAT32 约 3GB、INT8 约 740MB、1BIT 约 99MB，从而理解零预建索引方案为什么仍然要靠类型选择控制体积"),
           ("flow-chart", "rowid 与 WITHOUT ROWID 表的定位分叉",
            "让读者看到 sqlite_table_is_without_rowid 决定用 rowid 还是真实整数主键列名，从而理解扫描 SQL 为什么能同时支持两种表形态")]),

        ("vector_as_* 家族：JSON 文本与裸 blob 两个入口",
         "用户既可以 INSERT 一个 '[0.1,0.2,0.3]' 文本，也可以绑定已经打包好的 blob，两条路都写进同一列",
         [("flow-chart", "vector_as_type 按目标类型选解析器",
           "让读者看到六个 vector_as_* 函数都转进同一个 vector_as_type，从而理解 JSON 输入才做真实转换、blob 输入按原样信任"),
           ("step-machine", "vector_from_json 的逐字符解析",
           "让读者看到跳过空白、要求左方括号、strtod 取一个数、再遇到逗号或右括号，从而理解缺逗号的写法为什么明确报错"),
           ("state-diff", "JSON 路径与 blob 路径的校验强度差异",
            "让读者看到 JSON 分支逐元素做类型范围检查、blob 分支只按字节数信任调用方，从而理解绑定裸 blob 时错位数据会一直流到距离内核"),
           ("graph-relate", "vector_as_f32/f16/bf16/i8/u8/bit 共用的转换入口",
            "让读者看到六个标量函数只差一个类型参数，从而理解新增一种存储类型时不需要复制整套解析逻辑")]),

        ("六种元素类型与字节宽度：float16、bfloat16、int8、uint8、1bit",
         "开发者可以按内存预算和精度要求在 float16、bfloat16、int8、uint8、1bit 之间切换，SQL 写法不变",
         [("matrix-grid", "六种类型 × 六种距离的可用组合",
           "让读者看到 1BIT 只走 Hamming、其余五种类型支持 L2/L1/Cosine/Dot，从而理解 distance_is_supported 的拒绝是类型契约而不是遗漏"),
           ("struct-layout", "float16 与 bfloat16 的 16 位布局",
           "让读者看到 bfloat16 直接取 float32 的高 16 位、float16 走 fp16 转换，从而理解两者同为 2 字节却不能互换解释"),
           ("state-diff", "同一组数字写成 f32、f16、bf16、i8 的字节",
            "让读者看到四种类型分别为 4、2、2、1 字节每维，从而理解切换类型不需要改查询逻辑只需要改写入函数"),
           ("space-scale", "768 维下六种类型的单行字节数",
            "让读者看到 1BIT 只需 96 字节而 FLOAT32 需要 3072 字节，从而理解边缘设备上的类型选择直接决定能否驻留内存")]),

        ("JSON 数值范围校验与 BIT 位打包",
         "用户写超范围的数值会拿到明确错误，写 1bit 向量时每八个维度被打包进一个字节",
         [("flow-chart", "按目标类型分派的范围检查分支",
           "让读者看到 UINT8 拒绝小于 0 或大于 255、INT8 拒绝超出 [-128,127]、float16 走转换函数，从而理解越界值不会静默截断"),
           ("step-machine", "1BIT 的八个维度打包成一个字节",
           "让读者看到每读一个数就置输出字节的对应位、每八个元素推进一个字节，从而理解 768 维向量为什么压成 96 字节"),
           ("state-diff", "合法浮点向量与元素个数超过容量的 JSON",
           "让读者看到容量按逗号数估算、写入前用同一个 capacity 做边界检查，从而理解超长数组为什么不会写穿缓冲区"),
           ("curve-plot", "逗号数估算容量与 malloc64 上限的关系",
           "让读者看到字节数用 uint64 计算并交给 malloc64，从而理解接近 2GB 的输入为什么得到干净的内存错误而不是整数回绕")]),

        ("rowid 与 WITHOUT ROWID：整数主键怎么进扫描 SQL",
         "运维既可以对普通 rowid 表建向量列，也可以对 WITHOUT ROWID 表建向量列，只要它有唯一的整数主键",
         [("flow-chart", "sqlite_get_int_prikey_column 的复合主键拒绝分支",
           "让读者看到逐个 PK 列检查 INTEGER 亲和类型、多于一行就返回 NULL，从而理解复合主键为什么不能代替 rowid 定位向量"),
           ("graph-relate", "pk_name 指向 rowid 或真实主键列",
            "让读者看到 t_ctx->pk_name 被扫描 SQL 的 SELECT 列表引用，从而理解查询结果里的 id 到底来自哪一列"),
           ("state-diff", "两种主键形态下动态生成的 SELECT 语句",
           "让读者看到同一张用户表在两种主键下 SELECT 的第一个列名不同，从而理解扫描结果能稳定返回 rowid 的原因"),
           ("struct-layout", "元数据表里的主键名与选项持久化行",
           "让读者看到 tblname、colname、key、value 四列如何记录每个列的扫描主键，从而理解新连接为什么能接上已有表")]),
    ]),

    ("C 距离契约与 SIMD 分派", [
        ("六种距离与别名归一：L2、COSINE、DOT、HAMMING 等",
         "分析师可以在 vector_init 里写 distance=COSINE，也可以用 EUCLIDEAN、INNER、MANHATTAN 这些别名，语义一致",
         [("flow-chart", "distance_name_to_type 的别名归一分支",
           "让读者看到 EUCLIDEAN 落到 L2、INNER 落到 DOT、MANHATTAN 落到 L1，从而理解不同写法为什么得到同一个距离核"),
           ("matrix-grid", "六种距离 × 六种存储类型的支持矩阵",
           "让读者看到 HAMMING 只给 1BIT、其余距离拒绝 1BIT，从而理解建表期报的距离不支持错误是硬约束"),
           ("state-diff", "COSINE 与 DOT 返回值的方向差异",
           "让读者看到 DOT 内核返回负点积而 COSINE 返回 1 减点积，从而理解读 distance 列时为什么不能照搬相似度直觉"),
           ("graph-relate", "距离名、枚举值与分派表三者的对应",
            "让读者看到字符串先变 VECTOR_DISTANCE_* 枚举、再作为 dispatch_distance_table 的第一维下标，从而理解改名一次就能贯通全链路")]),

        ("dispatch_distance_table：二维函数指针表与边界检查",
         "开发者换距离或换存储类型时不需要动 SQL，运行时会自动落到对应的距离函数，遇到不支持的组合会得到错误而不是崩溃",
         [("array-segments", "距离 × 类型的二维函数指针表",
           "让读者看到第一维是距离枚举、第二维是类型枚举、每格是一个 distance_function_t，从而理解内核替换为什么只改一格"),
           ("flow-chart", "vector_lookup_distance_function 的越界返回 NULL",
           "让读者看到先检查两个枚举都在范围内、再取表项，从而理解分派表的空洞会变成 SQL 错误而不是段错误"),
           ("trace-path", "一次距离计算实际访问的函数指针路径",
           "让读者看到从扫描循环到查表再到具体内核的完整路径，从而理解为什么 profiling 只看到一个间接调用")]),

        ("normalized=1：FLOAT32 余弦的 1+dot 捷径",
         "用户如果知道自己的 embedding 已经是单位长度，可以声明 normalized=1，让全精度余弦扫描少算三分之二的算术",
         [("state-diff", "完整余弦与 1+dot 的计算步骤对比",
           "让读者看到捷径直接用 DOT 内核并加 1、省掉两个范数累加，从而理解声明成立时结果完全一致而不是近似"),
           ("step-machine", "查询向量在每次扫描前归一化一次",
           "让读者看到全精度分支复制查询向量、算范数、就地缩放后再进循环，从而理解捷径对查询向量没有额外要求"),
           ("matrix-grid", "全精度与量化路径对 normalized 的可用性",
           "让读者看到 vector_use_normalized_cosine 在 quantized 为真时直接返回假，从而理解量化索引里的整数向量范数不为 1"),
           ("curve-plot", "维度增加时捷径省下的算术比例",
           "让读者看到两个范数累加随维度线性增长，从而理解高维余弦扫描为什么值得用一句声明换掉这部分开销")]),

        ("六套 SIMD 内核：按 CPU 能力阶梯分派",
         "同一份二进制在 x86 上优先用 AVX512、AVX2、SSE2，在 ARM 上用 NEON，在 RISC-V 上用 RVV，其它情况退回 CPU 标量内核",
         [("arch-layers", "六套内核与统一分派层的依赖关系",
           "让读者看到 distance-cpu.c 只通过 init_* 入口装填同一张 dispatch_distance_table，从而理解扫描代码不需要知道自己跑在哪种 CPU 上"),
           ("flow-chart", "x86 平台的 avx512→avx2→sse2 阶梯",
           "让读者看到每个后端先由 cpu_supports_* 判能力、再由 init_* 返回是否真的编译进本构建，从而理解未启用 ISA 的构建不会误选标量兜底"),
           ("graph-relate", "cpu_supports_* 与 init_distance_functions_* 的配对",
           "让读者看到能力探测与内核安装成对出现、后端名由 distance_backend_name 报告，从而理解 vector_backend() 为什么能解释当前路径"),
           ("cache-hierarchy", "不同后端每轮加载的元素个数",
           "让读者看到标量、SSE2、AVX2、AVX512 的宽度逐档翻倍，从而理解高维距离计算瓶颈落在内存带宽而非指令数"),
           ("state-diff", "标量累加与 SIMD 横向相加的浮点顺序",
           "让读者看到不同后端的多路累加器合并顺序不同，从而理解同一对向量在不同机器上可能有极小的数值差"),
           ("struct-layout", "AVX512 探测用到的 CPUID leaf 7 EBX 位",
           "让读者看到 AVX512F、BW、VL、DQ 四个位与 OSXSAVE、XCR0 的对应关系，从而理解硬件标称支持仍可能被系统拦下")]),
    ]),

    ("D 量化表示与内存预算", [
        ("vector_quantize：从原始向量生成量化表示",
         "运维在插完数据后执行一条 vector_quantize，系统就把原始向量压成供快速扫描读取的量化表",
         [("step-machine", "vector_rebuild_quantization 的三步流水线",
           "让读者看到先全表扫 min/max、再算 scale 与 offset、最后逐行量化写入，从而理解量化必须扫描两次数据而不是一次"),
           ("graph-relate", "用户表、量化表与表上下文的写入关系",
            "让读者看到量化结果写进 vector0_* 表、参数写回 table_context，从而理解查询期读的不是用户原始列"),
           ("state-diff", "单条记录量化前后的字节",
           "让读者看到原始 FLOAT32 的 3072 字节变成行号加量化载荷，从而理解量化表的体积为什么能下降一个数量级"),
           ("flow-chart", "未调用 vector_init 就量化的错误出口",
           "让读者看到先按表名列名查 table_context、查不到直接报错，从而理解量化前必须先声明列配置")]),

        ("UINT8 / INT8 的 scale、offset 与 AUTO 选择",
         "用户可以省略 qtype 让系统按数据是否含负数自动选 8bit 方案，也可以显式指定 INT8 用于余弦距离",
         [("flow-chart", "contains_negative 决定 AUTO 的分支",
           "让读者看到全表扫描时一旦遇到负值就选 INT8、否则选 UINT8，从而理解同一份数据重跑量化会得到同一个方案"),
           ("state-diff", "UINT8 非对称与 INT8 对称的量化公式",
           "让读者看到 UINT8 用 min_val 做 offset、INT8 用 abs_max 做 scale，从而理解两者的数值区间和偏移方式不同"),
           ("curve-plot", "UINT8 与 INT8 在 L2 和 COSINE 下的召回差异",
           "让读者看到 UINT8 的平移会破坏余弦夹角而 L2 能抵消共同平移，从而理解余弦场景为什么必须显式选 INT8"),
           ("struct-layout", "scale 与 offset 在元数据表里的持久化",
           "让读者看到 OPTION_KEY_QUANTSCALE 与 QUANTOFFSET 两个键，从而理解新连接为什么能复现同一套量化参数")]),

        ("1BIT 量化与 Hamming 强制",
         "用户可以用 qtype=1BIT 把向量压到每维一位，用极小的索引做第一遍粗筛，再在 SQL 里对候选做精排",
         [("step-machine", "quantize_binary 按位打包的过程",
           "让读者看到每个维度的符号位写进输出字节的第 i 取模 8 位，从而理解 768 维向量为什么压成 96 字节"),
           ("matrix-grid", "源类型 × 量化类型的允许组合",
           "让读者看到 FLOAT32/FLOAT16/BFLOAT16/INT8/UINT8 都能转 1BIT、BIT 列只能保持 1BIT，从而理解无效组合为什么在建索引期被拒"),
           ("state-diff", "AUTO 在 BIT 列上的旧行为与新行为",
           "让读者看到旧版本会把 1BIT 记成 UINT8 并留下未初始化字节、新版本强制恒等 1BIT，从而理解空表量化为什么也需要校验类型"),
           ("space-scale", "FLOAT32 原向量与 1BIT 索引的体积比",
           "让读者看到同一百万行数据从约 3GB 降到约 99MB，从而理解 1BIT 为什么定位成过滤器而不是最终答案")]),

        ("max_memory=30MB 与分批写量化表",
         "运维可以在只有几十 MB 内存的边缘设备上量化百万向量，系统按预算把量化结果分批写进表里",
         [("space-scale", "30MB 预算能容纳多少条量化记录",
           "让读者看到 max_vectors 等于预算除以每行字节数，从而理解预算如何直接决定批次大小"),
           ("step-machine", "分批计算、写盘、复位的四步",
           "让读者看到攒满一批就序列化并清空缓冲区、最后处理余量，从而理解量化内存占用与总数据量无关"),
           ("struct-layout", "vector0_* 表的 rowid1、rowid2、counter、data 四列",
           "让读者看到每批记录只存行号区间、条数和一整块 blob，从而理解扫描为什么按批次而不是按行读"),
           ("flow-chart", "max_memory=0 的含义分支",
           "让读者看到 0 表示按实际行数一次性分配而不是拒绝参数，从而理解这个曾经无法表达的取值现在有明确语义")]),

        ("量化结果的跨连接共享、表命名与替换",
         "用户在连接 A 做完量化后，连接 B 只要声明同一个表列就能直接扫描，不必重新量化一遍",
         [("graph-relate", "表名、列名到量化表名的拼装关系",
           "让读者看到 generate_quant_table_name 用 vector0_ 前缀拼出普通表名，从而理解量化表为什么可以直接在 sqlite_master 里看到"),
           ("sequence-diagram", "连接 B 从 vector_init 到量化扫描的调用顺序",
           "让读者看到初始化时从元数据表反序列化 qtype、qbits、scale、offset，从而理解新连接如何继承已有量化配置"),
           ("state-diff", "数据变化后重跑 vector_quantize 的前后",
           "让读者看到旧量化表被替换、已 preload 的索引被自动重装，从而理解重建不会让扫描读到过期向量"),
           ("flow-chart", "连接 B 忘记 vector_init 时的错误出口",
           "让读者看到查不到 table_context 就提示先初始化，从而理解共享的是磁盘表示而不是每个连接各存一份内存配置")]),

        ("preload / cleanup / memory：引用计数与并发扫描",
         "用户可以在启动时把量化表预装进内存拿到数倍加速，也可以在内存紧张时让扫描直接流式读盘",
         [("collection-state", "preload_index 的 refcount 变化",
           "让读者看到 acquire 增加引用、release 减少引用、归零才真正释放，从而理解扫描途中替换索引不会踩到已释放内存"),
           ("sequence-diagram", "从 acquire 到逐块扫描再到 release 的调用序列",
           "让读者看到每个扫描先借一份引用、结束时归还，从而理解流式游标跨多次 xNext 仍能安全持有缓冲区"),
           ("state-diff", "preload 与非 preload 两次扫描的读取路径",
           "让读者看到前者直接走内存缓冲区、后者按批次读量化表 blob，从而理解 30MB 预算下慢速路径慢在哪里"),
           ("flow-chart", "counter 与 blob 字节数不一致的 CORRUPT 分支",
           "让读者看到先用 counter 乘每行步长和 blob 长度比较，从而理解被写坏的量化表会明确报错而不是越界读"),
           ("space-scale", "vector_quantize_memory 估算的驻留内存",
           "让读者看到估算值按行数乘每行字节数累加，从而理解预装前就能判断设备是否装得下")]),
    ]),

    ("E TurboQuant 低比特", [
        ("qtype=TURBO 与 qbits=2/3/4 的合法组合",
         "用户写 qtype=TURBO,qbits=4 或简写 TURBO2，就能用 2 到 4 比特的标量码加一个 scale 存每条向量",
         [("flow-chart", "quant_name_to_type 与 qbits 的归一分支",
           "让读者看到 TURBO2/3/4 都归到 VECTOR_QUANT_TURBO 并写入对应位宽，从而理解简写与显式 qbits 是同一条路径"),
           ("matrix-grid", "qbits × 距离的合法组合",
           "让读者看到 TurboQuant 只接受 DOT、COSINE、L2、SQUARED_L2，拒绝 HAMMING 与 L1，从而理解非法组合在建索引期就被拒"),
           ("state-diff", "2、3、4bit 单条记录的字节",
           "让读者看到每行是行号加一个 scale 加打包码、码长随 qbits 增长，从而理解位宽直接决定索引体积"),
           ("curve-plot", "位宽从 2 增到 4 时的内存与召回取舍",
           "让读者看到内存上升而召回先陡升后趋缓，从而理解 4bit 是默认推荐、2bit 只适合内存极紧的场景")]),

        ("旋转码本：splitmix64、boundaries 与 centroids",
         "用户理解 TurboQuant 为什么先把向量旋转再按码本分桶，才能解释同样的 2bit 在不同数据上召回差别很大",
         [("step-machine", "归一化、旋转、分桶、打包四步",
           "让读者看到量化前先做归一化和确定性旋转、再按区间找码字，从而理解原始坐标上的分桶为什么效果差"),
           ("struct-layout", "table_context 里的 turbo_plan 与码本缓存字段",
           "让读者看到 turbo_plan、boundaries[15]、centroids[16] 随 table_context 保存，从而理解换维度或位宽必须重建缓存"),
           ("state-diff", "旋转前后坐标的能量分布",
           "让读者看到旋转把能量摊平到各维，从而理解低比特码本为什么能对高维向量保持可用精度"),
           ("graph-relate", "plan、codebook 与 table 三者的依赖",
           "让读者看到 ensure_turbo_plan 与 ensure_turbo_codebook 分别检查维度与位宽，从而理解两者缺一都会导致缓存重建"),
           ("space-scale", "2/3/4bit 码本的大小",
           "让读者看到边界数与质心数随码字个数 4、8、16 增长，从而理解码本本身很小、开销主要在向量码上")]),

        ("低比特行格式：scale + packed codes，不重建向量",
         "用户扫描 TurboQuant 索引时，每行只取一个 scale 和一串打包码，用查表直接打分而不把向量还原成浮点数",
         [("struct-layout", "TurboQuant 单行的三段字节布局",
           "让读者看到 int64 行号、float scale、packed codes 依次排列，从而理解按行号取候选只是一次偏移计算"),
           ("step-machine", "按 total_stride 逐行推进的扫描",
           "让读者看到每轮从当前行解出 scale 与 packed 指针、算完距离再进下一行，从而理解扫描不需要解压整张表"),
           ("state-diff", "COSINE 与 L2 下 scale 的取值差异",
           "让读者看到前者记 1/inner、后者记 norm/inner，从而理解同一个打包码为什么能同时支撑两种距离"),
           ("cache-hierarchy", "preload 内存块与磁盘分块两条读取路径",
           "让读者看到两种情况都落到同一套逐行打包格式，从而理解加速来自减少 I/O 而不是改变打分算法")]),

        ("查询端 LUT：query_lut 与 norm_lut",
         "用户发起一次 TurboQuant 查询时，系统先按查询向量建两张查找表，之后每一行只需一次查表 gather",
         [("array-segments", "LUT 按维度一半分行的结构",
           "让读者看到每行的区间对应一对坐标、行内按码字排列，从而理解一次距离计算要做多少次表查找"),
           ("flow-chart", "按距离类型决定建哪些 LUT",
           "让读者看到 DOT/COSINE 只建 query_lut、L2/SQUARED_L2 还要建 norm_lut，从而理解不同距离公式的预处理量不同"),
           ("trace-path", "一次 4bit 查询的 gather 轨迹",
           "让读者看到每个打包码查一次表、累加进距离，从而理解 TurboQuant 扫描是查表受限而不是算术受限"),
           ("state-diff", "query_lut 与 norm_lut 行数不一致时的 CORRUPT",
           "让读者看到建表后先比较两者行数、不一致直接判损坏，从而理解错配的码本不会产生看似合理的错误距离")]),

        ("TurboQuant 按距离打分：DOT、COSINE、L2、SQUARED_L2",
         "用户在 TurboQuant 索引上切换四种距离，扫描用对应的打分公式，k 近邻结果保持同样语义",
         [("flow-chart", "vTurboRunPackedRows 的三路分支",
           "让读者看到 DOT/COSINE 走 query_lut 点积、L2 类再叠加 norm_lut、其余退回标量路径，从而理解四条距离为什么共用一套循环"),
           ("state-diff", "DOT 取负与 COSINE 一减点积的差别",
           "让读者看到同一份 gather 结果按距离类型变号或平移，从而理解距离列的值域为什么随距离而变"),
           ("curve-plot", "L2 用 double 累加降低误差",
           "让读者看到平方距离把 qnorm、scale 平方和 norm 三项用双精度合并，从而理解低比特量化下的误差主要来自码本而非累加"),
           ("collection-state", "打分过程中的 Top-K 候选池",
           "让读者看到每次算完距离才比较当前最差候选，从而理解候选不足 k 时用无穷大占位的影响")]),

        ("单一 LUT 后端：跨 CPU 结果一致",
         "用户在 x86、ARM 或 RISC-V 上查 TurboQuant 索引得到相同的距离，不会因为 SIMD 后端不同而结果有细微偏差",
         [("graph-relate", "vector_backend 与 vector_turboquant_backend 的区别",
           "让读者看到前者报距离核后端、后者报查表后端，从而理解 TurboQuant 扫描为什么不再随 SIMD 档位切分实现"),
           ("arch-layers", "Turbo 查表实现独立于六套距离内核",
           "让读者看到六个 distance-*.c 都指向同一份 CPU 查表函数，从而理解新增 SIMD 后端不需要复制量化打分代码"),
           ("state-diff", "旧分后端版本与单一版本的相对误差",
           "让读者看到旧版 float 累加差约 1.5e-4、新版统一实现，从而理解一致性为什么比再快一点更重要"),
           ("curve-plot", "NEON 缺少 gather 指令的约束",
           "让读者看到逐码字查表已接近每周期一次加载，从而理解为什么向量化查表反而没有收益")]),
    ]),

    ("F 表值函数的扫描执行", [
        ("vector_full_scan 精确扫描与 Top-K 堆",
         "分析师可以在百万向量里直接取 k 个最近邻做基线对照，不必先建任何索引或预处理",
         [("collection-state", "Top-K 堆在扫描中的实况",
           "让读者看到距离数组保持一个小顶堆、根是当前最差候选，从而理解为什么能只用一个数判断新候选是否入选"),
           ("step-machine", "逐行替换 worst 并下筛",
           "让读者看到先写根再 sift down、堆大小始终是 k，从而理解一次扫描的内存与 k 成正比而与总行数无关"),
           ("state-diff", "堆排序前后 rowids 与 distance 数组",
           "让读者看到原地排序后结果按距离升序、尾部保留无穷大占位，从而理解返回的 k 个结果为什么已经排好序"),
           ("flow-chart", "k 小于等于零时的空结果分支",
           "让读者看到参数校验后直接置空结果集而不是返回错误码，从而理解 LIMIT 0 风格的查询为什么不会失败"),
           ("curve-plot", "k 增大时的内存与扫描耗时",
           "让读者看到数组分配按 k 线性增长、比较次数也随 k 变化，从而理解大 k 为什么需要上限保护")]),

        ("表值函数的双模式：top-k 与 streaming",
         "用户可以传四个参数拿到已排序的 top-k，也可以省掉 k 让结果逐行产出，再用 SQL 的 WHERE 和 LIMIT 自己筛选",
         [("struct-layout", "表值函数声明的六个列",
           "让读者看到 tbl、vector、k、memidx 是隐藏列、id 与 distance 是输出列，从而理解参数为什么伪装成约束传给查询规划回调的实现"),
           ("state-diff", "三参数与四参数调用的差异",
           "让读者看到第四个参数是否受约束决定 top-k 标志，从而理解省略 k 时为什么不会误用堆排序"),
           ("sequence-diagram", "SELECT 到 xFilter 再到逐行 xNext 的往返",
           "让读者看到 streaming 分支只准备游标、每行由 xNext 现算距离，从而理解 SQL 过滤条件为什么能和相似度同时生效"),
           ("flow-chart", "orderByConsumed 的声明边界",
           "让读者看到只在 ORDER BY distance 升序时声明已排序，从而理解错误的声明会让 SQLite 丢掉必要的排序步骤"),
           ("graph-relate", "SELF JOIN 拿回原表其它列的关系",
           "让读者看到扫描只返回 rowid 与 distance、原表列靠连接取回，从而理解表值函数为什么故意只输出两列"),
            ("timeline-gantt", "top-k 一次性扫描与 streaming 逐行产出的时间轴",
            "让读者看到 top-k 模式把全部扫描和排序压在第一次过滤调用里、streaming 模式把计算摊到每次取下一行，从而理解为什么大结果集下 streaming 首行延迟更低但总耗时更长")]),

        ("可行动的错误面：未 init、未量化、类型不匹配",
         "用户写错调用顺序或传错类型时，会拿到指明下一步该做什么的错误信息，而不是空结果或崩溃",
         [("matrix-grid", "错误码与触发条件的对照",
           "让读者看到表不存在、列非 BLOB、未量化、维度不符各自对应哪条消息，从而理解错误信息为什么能指向具体修复动作"),
           ("flow-chart", "vCursorFilterCommon 的参数校验顺序",
           "让读者看到先判参数个数、再逐项判类型、最后查表上下文，从而理解错误优先级的安排"),
           ("state-diff", "JSON 查询向量与 blob 查询向量的维度校验",
           "让读者看到 JSON 分支在解析时校验、blob 分支按字节数校验，从而理解两条入口都能挡住维度错位"),
           ("graph-relate", "错误从表值函数传到 SQLite 的路径",
           "让读者看到 sqlite_vtab_set_error 写入 zErrMsg 后由 sqlite3_step 暴露给应用，从而理解调用方为什么能看到可读消息")]),
    ]),

    ("G 跨平台与生态", [
        ("一次编译到处运行：平台矩阵、WASM 与条件编译",
         "开发者可以在 Linux、macOS、Windows、Android、iOS 和浏览器 WASM 里用同一份核心 C 源码",
         [("arch-layers", "从核心 C 到各平台产物的依赖方向",
           "让读者看到 Makefile 只按平台切换编译器与链接参数、核心算法不进平台层，从而理解换平台不需要改距离代码"),
           ("flow-chart", "CPU 宏与 WASM 宏的条件编译网",
           "让读者看到 AVX2、AVX512、NEON、RVV、SQLITE_WASM_EXTRA_INIT 各自守卫对应代码，从而理解同一源码在不同构建里能力不同"),
           ("state-diff", "WASM 入口与普通 C 入口的初始化差异",
           "让读者看到 WASM 构建自带 strcasestr 并关掉互斥锁，从而理解浏览器里不需要 sqlite3_load_extension"),
           ("graph-relate", "各平台SDK 与核心扩展的调用关系",
           "让读者看到 Swift 包、Gradle 依赖、PyPI 包都只是加载动态库，从而理解版本一致性由核心库的 version 函数保证")]),

        ("多语言包分发：Swift、Gradle、PyPI 与 Flutter",
         "应用开发者可以直接用 pip、Gradle、Swift Package 或 Flutter 插件拿到已经编译好的扩展，不必自己编译 C",
         [("graph-relate", "四个包与同一份核心扩展的关系",
           "让读者看到四个包只负责分发二进制和暴露加载入口，从而理解换语言学习成本几乎为零"),
           ("state-diff", "Swift 需要显式打开扩展加载与普通 CLI 的差异",
           "让读者看到 Swift 示例要 enable_load_extension、CLI 用 .load，从而理解移动端加载路径为什么多一步"),
           ("sequence-diagram", "从 pip install 到第一次扫描的调用顺序",
           "让读者看到安装、加载、vector_version 自检、vector_init 依次发生，从而理解包安装成功后仍需初始化列")]),

        ("SQLite AI 栈中的位置：Cloud、sync 与 columnar",
         "SQLite Cloud、sqlite-sync 与 sqlite-columnar 用户可以判断自己的同步、列存分析和托管需求该由哪个产品承担，而不是指望向量扩展独自完成",
         [("arch-layers", "向量扩展在数据层与 AI 层中的位置",
           "让读者看到 vector 负责库内检索、sync 负责离线冲突合并、columnar 负责分析，从而理解职责边界不会互相替代"),
           ("graph-relate", "SQLite Cloud 与本地扩展的托管关系",
           "让读者看到托管版把认证、同步和多区域打包进来，从而理解什么时候该从自管切到托管"),
           ("matrix-grid", "四类需求与各产品能力的对照",
           "让读者看到本地检索、跨设备同步、列式分析、托管部署各自落在哪个项目，从而理解选型不会把 sqlite-vector 当成全能组件")]),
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
