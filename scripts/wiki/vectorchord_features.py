# -*- coding: utf-8 -*-
"""vectorchord 的特性清单与图规划（wiki v2）。

**这份文件与 sqlite_vec_features.py / faiss_hnsw_features.py 同构但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。vectorchord 是 PostgreSQL 扩展，
宿主是 PG（pgrx/Rust FFI），主线是「两套索引访问方法 → RaBitQ 层次树 /
Vamana 磁盘图 → 磁盘 tape/页布局 → 量化与稀疏内核」，卡点集中在
PG 扩展注册、磁盘页上的元组布局、跨层导航与 IO 预取上。

源码锚点（实测自 D:\\opensource-repos\\extension\\vectorchord；行数含空行）：
  src/lib.rs                        67 行 —— pg_module_magic、_pg_init、预加载门槛、
                                      IS_MAIN 线程局部、pgrx FFI 边界、mimalloc
  src/index/gucs.rs                528 行 —— vchordrq/vchordg 全部 GUC 与 IO 枚举分派
  src/index/vchordg/am/mod.rs       456 行 —— vchordg 的 IndexAmRoutine 全套回调
  src/index/vchordg/am/am_build.rs  662 行 —— vchordg 构建、并行建索引、进度上报
  src/index/vchordrq/am/am_build.rs 1734 行 —— vchordrq 六种构建阶段、抽样、外部构建
  src/index/storage.rs              667 行 —— PostgresPage<BLCKSZ>、页尾 opaque、预取
  src/index/fetcher.rs              246 行 —— HeapFetcher、索引键到表元组的回取
  crates/vchordg/src/tuples.rs      708 行 —— MetaTuple/VertexTuple 头与双数组布局
  crates/vchordg/src/insert.rs      391 行 —— Vamana 图插入、接边与版本
  crates/vchordg/src/search.rs      138 行 —— 从 start 出发的束搜索与 ef 提前停
  crates/vchordg/src/prune.rs        72 行 —— robust_prune 的 alpha 多样性剪枝
  crates/vchordrq/src/tuples.rs    1380 行 —— Meta/H1/Jump/Frozen/Appendable 九类元组
  crates/vchordrq/src/build.rs      150 行 —— tape 家族与层次树的落盘顺序
  crates/vchordrq/src/search.rs     380 行 —— probes 分层剪枝与下界
  crates/vector/src/svect.rs        436 行 —— 稀疏向量 indexes/values 双数组内核
  crates/vector/src/rabitq4.rs      351 行 —— 4-bit packed_code 与四个标量
  crates/vector/src/rabitq8.rs      340 行 —— 8-bit 对应实现
  crates/simd/src/floating_f32.rs  1964 行 —— SIMD 分派与稀疏距离内核
  crates/simd/src/quantize.rs      303 行 —— AVX512/v3/v4 量化与尾部残差
  src/sql/finalize.sql              521 行 —— 类型、运算符、opclass、访问方法 DDL
  README.md 声明兼容 pgvector 类型与语法；repo_scale 实测 39,377 行 / 152 文件 /
  T1-小档 / 目标 30–45 页。

**与 pgvector / sqlite-vec / faiss 的对照（docs/wiki/extension-review.md + 源码）**：
  - pgvector 同为 PG 向量扩展，提供 vector/halfvec 稠密类型与 IVFFlat/HNSW。
    vectorchord 直接依赖 pgvector 的类型表示（README："depends on pgvector"），
    另加 rabitq4/rabitq8 低比特类型、vchordrq（RaBitQ + 层次 K-means 的磁盘树）
    与 vchordg（Vamana 风格的磁盘图）；三者的 opclass 并列注册，不是 pgvector 的分叉。
  - sqlite-vec 的 vec0 虚拟表、影子表、xBestIndex、IVF、rescore 一律不属于本清单；
    DiskANN 在此指 vectorchord 自己的 vchordg 磁盘图，不是 sqlite-vec 的索引实现。
  - faiss 的 Panorama/Cagra/MinimaxHeap 不属于本清单。RaBitQ 在 vectorchord 里是
    源码验证过的核心类型（crates/rabitq + rabitq4/rabitq8 + README 引用论文），
    与 faiss 的同名变体区分；这里只写 vectorchord 自己的 4/8-bit 实现。
  - 稀疏向量在 crates/vector/src/svect.rs 与 SIMD 稀疏距离内核里真实存在，
    但 src/ 的 PG 类型/opclass 尚未接线（tests 里标注 sparse/f16 未实现）——
    本清单把它定位成「内核级能力 + 倒排关系」，不虚构一个已暴露的 PG 稀疏类型。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字
（跨多文件、多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨 crate 与 src 才能讲清。
DEEP = {
    "_pg_init 的预加载门槛：扩展如何挂进 PostgreSQL",
    "两套索引访问方法的注册：vchordrq 与 vchordg 的 IndexAmRoutine",
    "shell type 到完整类型：bootstrap 与 finalize 两段式 DDL",
    "VertexTuple：量化码与邻居指针的双数组",
    "从 start 出发的图搜索：Candidates、Visited 与 ef 提前停",
    "robust_prune 的 alpha 多样性剪枝",
    "插入一个点：拆向量、落页、接边、换入口",
    "删除与维护修复：payload 置空、断边重建与孤儿回收",
    "vchordrq 索引的 tape 家族与磁盘布局",
    "MetaTuple：树高、残差开关与全局入口",
    "层次 K-means：抽样、粗质心与分层划分",
    "H1 tape 的粗距离下界与 probes 剪枝",
    "Jump / Directory / Frozen / Appendable 四段向量区",
    "构建阶段机：Default、Internal、External、Build、Inserting、Compacting",
    "外部构建：从表读 id、vector 与 parent 还原层次树",
    "ORDER BY 到 KNN：amrescan 与 amgettuple 的执行闭环",
    "rerank_in_heap 两条精排路径：索引内与表内",
    "并行建索引：Leader、共享内存与条件变量",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A PG 扩展入口与 SQL 契约", [
        ("_pg_init 的预加载门槛：扩展如何挂进 PostgreSQL",
         "DBA 必须把 vchord 放进 shared_preload_libraries 并重启，之后 CREATE EXTENSION 才能拿到两套索引方法；Rust FFI 边界由此进入 PG",
         [("arch-layers", "lib.rs 一次初始化挂起的三层对象",
           "让读者看到 GUC、索引访问方法、查询采样 worker 都由同一个 _pg_init 触发，从而理解为什么漏配预加载会让建索引静默失败"),
          ("flow-chart", "process_shared_preload_libraries_in_progress 的硬门槛",
           "让读者看到非预加载进程直接 error 而不是降级，从而理解普通 backend 里 CREATE EXTENSION 报错的真实原因"),
          ("struct-layout", "pg_module_magic 与 IS_MAIN 线程局部的边界",
           "让读者看到模块名、版本 CStr 与主线程标记在同一入口建立，从而理解哪些 GUC 读取必须断言 is_main"),
          ("sequence-diagram", "从 postmaster 预加载到第一个 _vchordrq_amhandler 调用",
           "让读者看到初始化顺序是先 GUC 再 AM 再采样钩子，从而理解插件加载顺序不能反过来"),
          ("state-diff", "C-unwind 与 pg_guard 包裹前后的 FFI 边界",
           "让读者看到每个 extern 回调都被 pg_guard 包住且 panic=unwind，从而理解 Rust 异常为什么不会穿进 PG 的 C 栈")]),

        ("两套索引访问方法的注册：vchordrq 与 vchordg 的 IndexAmRoutine",
         "开发者可以在同一张表上分别 CREATE INDEX USING vchordrq 或 USING vchordg，走两条完全不同的索引实现",
         [("struct-layout", "IndexAmRoutine 常量里被填上的回调槽",
           "让读者看到 ambuild/aminsert/ambulkdelete/ambeginscan 等槽位逐个落位，从而理解一条 CREATE INDEX 分别调到哪段 Rust"),
          ("graph-relate", "两个 AM handler 与同一套 GUC、存储层的指向关系",
           "让读者看到两套 AM 共享 PostgresPage 与 prefetcher 却各自分派，从而理解改动存储层为什么会影响两种索引"),
          ("matrix-grid", "两套 AM 开启的 amcanorderbyop、amoptionalkey、并行构建能力",
           "让读者看到 vchordg 在 pg17 以后声明 amcanbuildparallel、vchordrq 不声明，从而理解规划器为何给出不同路径"),
          ("flow-chart", "amcostestimate 在 enable_scan=off 时的 disable_cost 出口",
           "让读者看到关闭扫描时直接把代价顶到 disable_cost，从而理解关掉索引后查询为何退回表内精确扫描")]),

        ("shell type 到完整类型：bootstrap 与 finalize 两段式 DDL",
         "DBA 执行 CREATE EXTENSION 时会先建出占位类型再补齐输入输出函数，升级脚本也能在同一张图上复用",
         [("step-machine", "bootstrap.sql 六个 shell type 的创建顺序",
           "让读者看到 sphere_vector、sphere_halfvec、rabitq8、rabitq4 先于复合类型出现，从而理解 finalize 里互相引用不会报类型不存在"),
          ("state-diff", "shell type 与 finalize 后完整类型定义的差别",
           "让读者看到同一名字从空壳变成带 STORAGE=external 的完整类型，从而理解扩展脚本为什么要分两趟"),
          ("struct-layout", "CREATE TYPE rabitq8 挂上的五个回调",
           "让读者看到 INPUT/OUTPUT/TYPMOD_IN/RECEIVE/SEND 各行指向具体 C 符号，从而理解文本输入与二进制协议共用一套字节检查"),
          ("sequence-diagram", "CREATE EXTENSION 读取 sql/install 版本文件的路径",
           "让读者看到 shell、finalize、升级脚本按版本串起来执行，从而理解跨版本升级不会丢失已有列的类型")]),

        ("rabitq4/rabitq8 原生类型的 varlena 布局",
         "开发者可以把量化后的向量直接存进表列，用一半或四分之一的空间换可控的召回损失",
         [("struct-layout", "Rabitq4Header 的 varlena、dim 与四个标量",
           "让读者看到 4 字节头之后依次是 dim、unused、sum_of_x2、norm_of_lattice、sum_of_code、sum_of_abs_x，从而理解距离估算为何不用解包就能起步"),
          ("array-segments", "packed_code 按每维半字节切成定长段",
           "让读者看到 dim.div_ceil(2) 决定尾段长度、奇数维高位必须清零，从而理解 768 维向量为什么正好压成 384 字节"),
          ("state-diff", "同一向量写成 vector、rabitq8 与 rabitq4 的字节数",
           "让读者看到 f32、1 字节码、半字节码三档宽度，从而理解 README 的 6 倍/26 倍存储差距从哪里来"),
          ("curve-plot", "比特宽度从 32 降到 4 时的存储与召回",
           "让读者看到码宽下降换来空间收益但误差上界抬升，从而理解 rabitq8 被推荐为默认折中点")]),

        ("距离运算符族与 sphere 复合类型",
         "分析师可以写 <->、<#>、<=> 做向量距离，也可用 <<->> 配合 sphere(center, radius) 做范围搜索",
         [("graph-relate", "四种距离运算符到三种向量类型的交叉",
           "让读者看到每个运算符在 vector、halfvec、rabitq8、rabitq4 上各注册一次，从而理解同一条 SQL 如何按列类型分派"),
          ("struct-layout", "sphere_rabitq4 的 center 与 radius 两字段",
           "让读者看到复合类型把中心向量和半径装进一行，从而理解搜索策略 2 为什么能拿到一个可判定的半径"),
          ("matrix-grid", "运算符与 opfamily 策略号的对应格",
           "让读者看到策略 1 是排序、策略 2 是搜索、策略 3 是 MaxSim，从而理解 amrescan 为什么按 strategy 拆参数"),
          ("flow-chart", "COMMUTATOR 声明与参数左右调换时的分派",
           "让读者看到每个运算符都声明自己为 COMMUTATOR，从而理解把常量写在左边时规划器仍能找到同一实现")]),

        ("类型映射与 opfamily/opclass 分派：vector、halfvec、rabitq 乘距离",
         "开发者建索引时写 vector_l2_ops 或 rabitq4_maxsim_ops，扩展会把类型与距离组合折叠成具体 Rust 单态实现",
         [("matrix-grid", "向量类型乘距离类别的 opclass 全集",
           "让读者看到 vchordrq 与 vchordg 各自提供 l2/ip/cosine 加 maxsim 四组族，从而理解选错 opclass 会在建索引期就报错"),
          ("graph-relate", "opfamily 到 VectorKind 与 DistanceKind 的映射",
           "让读者看到 opclass 解析后落到四个 (kind, distance) 组合，从而理解 dispatch 里为什么能穷举所有单态分支"),
          ("flow-chart", "dispatch 中 match 未命中时的失败",
           "让读者看到每个入口都用 match 穷举组合且无通配分支，从而理解新增类型必须同步改所有 dispatch 点"),
          ("trace-path", "一条 ORDER BY 语句从 opclass 到算子的实际路径",
           "让读者看到 support 函数返回标签后由 opfamily 决定输入转换器，从而理解 support 函数不是装饰而是分派依据")]),
    ]),

    ("B vchordg：DiskANN 风格的 Vamana 磁盘图索引", [
        ("vchordg 的三页骨架与 MetaTuple 头",
         "开发者 CREATE INDEX USING vchordg 后，索引文件第 0 页就装好了 DiskANN 风格 Vamana 图的入口与所有建图参数",
         [("struct-layout", "MetaTupleHeader 的字段偏移与 OptionPointer",
           "让读者看到 version、dim、bits、m、alpha_s/e、ef_construction、start、skip 排成 repr(C, align(8))，从而理解为什么头部后面能直接跟变长段"),
          ("space-scale", "0 号元数据页、1 号顶点页与 2 号向量页的分工",
           "让读者看到 build 只 extend 三页就把骨架立起来，从而理解空索引也已经能接受第一次插入"),
          ("graph-relate", "start 指针、顶点元组与向量元组三者的指向",
           "让读者看到 MetaTuple 的 start 指向某顶点、顶点再指向拆开的向量片，从而理解一次图游走要读几类页"),
          ("state-diff", "建库时 start=NONE 与首次插入后的 start 变化",
           "让读者看到第一个点写入时才把入口从 NONE 换成实际指针，从而理解空图查询为什么直接返回空结果")]),

        ("VertexTuple：量化码与邻居指针的双数组",
         "开发者可以在一个顶点元组里同时拿到粗排序用的量化码、表元组载荷和邻居页内偏移",
         [("array-segments", "elements 段与 pointers 段的两段偏移",
           "让读者看到 elements_s/e 与 pointers_s/e 各自圈定一段变长区，从而理解随机取一个邻居不需要解码整个顶点"),
          ("struct-layout", "metadata[3]、payload 与指针的字段排布",
           "让读者看到 metadata 是三个 f32、payload 是 Option<NonZero<u64>>，从而理解删除只需把 payload 变成 None"),
          ("state-diff", "量化码打包前后 elements 区的字节数",
           "让读者看到 bits=2 时 pack_code 把码压到每维两位，从而理解粗排距离为什么能在缓存内算完"),
          ("graph-relate", "VertexTuple 指针到 VectorTuple 的一对多关系",
           "让读者看到 split 后多个向量片各自有指针、右片还带 neighbours 数组，从而理解一次读顶点为什么要多次页访问")]),

        ("从 start 出发的图搜索：Candidates、Visited 与 ef 提前停",
         "应用可以用 ORDER BY 距离 LIMIT k 在磁盘图上拿到近似最近邻，并且不会重复展开同一节点",
         [("trace-path", "一次搜索实际展开的节点与跳过的邻居",
           "让读者看到 visited 命中的邻居直接跳过、断链读不到字节就 continue，从而理解结果为什么可能少于 k"),
          ("collection-state", "Candidates 优先队列与 Results 堆的此刻内容",
           "让读者看到候选按距离排序、结果堆只留 ef 个，从而理解 ef_search 主要影响内存与召回而不是磁盘页数"),
          ("flow-chart", "peek_ef_th 判定提前终止的分支",
           "让读者看到第 ef 好的距离已优于当前候选就 break，从而理解调大 ef 为何能提召回但拉长查询"),
          ("curve-plot", "ef_search 从 1 增到 65535 时的召回与延迟",
           "让读者看到召回先涨后饱和、延迟近似线性，从而理解默认 64 是折中点"),
          ("sequence-diagram", "候选从量化粗排到精确距离确认的两次读",
           "让读者看到入队用量化码、出队用向量片精算，从而理解输出距离是精确的而不是量化近似")]),

        ("m、alpha、bits 与 ef_construction：建图参数怎么选",
         "DBA 可以用 TOML 形式的 options 调出更密或更省的图，而不需要改代码",
         [("curve-plot", "m 从 1 增到 512 时的图密度与单页字节",
           "让读者看到邻居数组随 m 线性增长，从而理解 m=32 默认值是在内存和跳转能力之间取平衡"),
          ("matrix-grid", "alpha 序列必须升序且包含 1.0 的校验格",
           "让读者看到 validate_alpha 拒绝乱序、越界和缺 1.0，从而理解为什么配置项写错在建索引期就失败"),
          ("step-machine", "默认 alpha=[1.0,1.2] 的两轮剪枝推进",
           "让读者看到第一轮按 1.0 选满就跳过第二轮，从而理解多值 alpha 只在向量方向分散时才起作用"),
          ("flow-chart", "距离类别不是 L2S 时强制 alpha=1.0 的分支",
           "让读者看到非 L2S 距离收到 warning 并忽略其他 alpha，从而理解多样性剪枝只对平方距离有严格意义")]),

        ("robust_prune 的 alpha 多样性剪枝",
         "开发者可以让每个顶点的邻居指向不同方向，而不是全挤在同一个局部簇里",
         [("matrix-grid", "候选两两距离与 alpha 判定格",
           "让读者看到 dis_u 小于 alpha 乘已选邻居距离时才收下，从而理解 alpha 大于 1 为什么偏向多样性"),
          ("step-machine", "每轮选最近再剔除的循环",
           "让读者看到 result 选满 m 个就 break、剩余 trace 留给下一轮 alpha，从而理解多轮剪枝是有序而非随机"),
          ("graph-relate", "新点出边与邻居反向边的成对写入",
           "让读者看到插入和维护都沿 pointers 与 neighbours 双向更新，从而理解单边写入会让图不连通"),
          ("flow-chart", "剪枝不足 m 个时直接补齐截断的兜底",
           "让读者看到所有 alpha 轮完还不够就用 trace 补足并 truncate，从而理解稀疏区域为什么仍能凑满度")]),

        ("插入一个点：拆向量、落页、接边、换入口",
         "应用插入一行向量后，图立即能搜到它，且旧入口点不会被新点静默覆盖",
         [("step-machine", "insert 的拆向量、写顶点、写向量片、接边四步",
           "让读者看到先写 vector tuple 再写 vertex tuple 再回填 pointers，从而理解中途失败会留下无指针的残片"),
          ("state-diff", "插入前后 MetaTuple.start 与 skip 的变化",
           "让读者看到只有首点把 start 从 NONE 换掉、skip 取新页号最大值，从而理解并发插入靠 skip 减少扫描范围"),
          ("graph-relate", "新点顶点与候选邻居的双向边",
           "让读者看到 neighbours 写在新点的右向量片、反向边写回邻居，从而理解两边缺一会让搜索走进死路"),
          ("sequence-diagram", "从 aminsert 到 dispatch::insert 的跨层调用",
           "让读者看到 PG 回调先算 ctid 键再分派类型，从而理解表元组位置怎样变成图里的 payload")]),

        ("删除与维护修复：payload 置空、断边重建与孤儿回收",
         "运维对表做一次清理后，已删除向量不再被搜索命中，图里残留的断边也被重新接上",
         [("step-machine", "bulkdelete 沿顶点链逐页置空 payload 的步骤",
           "让读者看到回调判定为真就把 Option<NonZero<u64>> 写成 None，从而理解删除是标记而不是原地擦除"),
          ("trace-path", "maintain 收集断边候选的遍历轨迹",
           "让读者看到沿 link 链读顶点、跳过 payload 为空者、把它的邻居收进 extend，从而理解修复为什么要两趟"),
          ("state-diff", "修复前后某顶点 neighbours 数组的差别",
           "让读者看到重新 prune 后旧邻居被更近的候选替换，从而理解删除不会让图逐步退化成随机边"),
          ("graph-relate", "reachable_set 与向量页孤儿的对应",
           "让读者看到仍可达的指针集合用来判断哪些向量片可 free，从而理解回收不会误删还被边引用的向量"),
          ("flow-chart", "version 冲突时放弃本次更新的分支",
           "让读者看到 update 返回非 Ok(false) 就跳出循环，从而理解并发维护不会把半套邻居写回去")]),
    ]),

    ("C vchordrq：RaBitQ 与层次 K-means 的磁盘树", [
        ("vchordrq 索引的 tape 家族与磁盘布局",
         "开发者建一个 vchordrq 索引后，元数据、质心、向量、空闲页分别落在不同的 tape 链上，由 PG 扩展自己管理磁盘布局",
         [("array-segments", "一条 tape 由 next 与 skip 串起的页链",
           "让读者看到 TapeWriter 在页满时 extend 新页并写 next，从而理解跨页元组为什么能按页号加偏移定位"),
          ("space-scale", "meta、freepages、centroids、vectors 四类 tape 的比例",
           "让读者看到 degree_of_parallelism 决定向量 tape 条数，从而理解并行插入为什么不会抢同一个写入头"),
          ("graph-relate", "MetaTuple 到各 tape 首部的指向",
           "让读者看到 meta 里存着 centroids_first、vectors_first、freepages_first，从而理解一次查询从哪里起步"),
          ("struct-layout", "Opaque 中 next 与 skip 两个 u32 的页尾布局",
           "让读者看到页尾 opaque 只占 8 字节且放在 pd_special 处，从而理解页内可用空间与扩展元数据如何共存")]),

        ("MetaTuple：树高、残差开关与全局入口",
         "开发者可以从第 0 页一眼读出索引用了几层质心、是否启用残差量化、精排是否在表内完成",
         [("struct-layout", "MetaTupleHeader 的 dim、height_of_root 与两个 Bool",
           "让读者看到 is_residual 与 rerank_in_heap 各占一个 Bool、后面跟 padding，从而理解老索引升级时版本号必须匹配"),
          ("tree-ops", "cells 数组如何描述每层质心个数",
           "让读者看到每层 cells 数递减且根层为 1，从而理解 probes 数组长度为什么要等于树高减一"),
          ("state-diff", "残差量化开与关时 root 状态的两个分支",
           "让读者看到关闭时直接以 ZERO 距离和 root 质心起步，从而理解快速路径为什么能少读一次质心"),
          ("array-segments", "cells、vectors_first、centroid_prefetch 三段变长区",
           "让读者看到三段各自有 _s/_e 偏移并按 ALIGN 补齐，从而理解元元组增大时头部字段位置不变")]),

        ("层次 K-means：抽样、粗质心与分层划分",
         "运维可以用 hierarchical 算法在亿级向量上学出层次质心，而不把全量样本塞进内存",
         [("step-machine", "粗采样、粗 K-means、分组、分组内 K-means 的流程",
           "让读者看到先按 isqrt(c) 乘 256 抽粗样本再分组，从而理解层次算法为什么比单次 Lloyd 省内存"),
          ("collection-state", "粗质心 Square 与 offsets 分段的当前内容",
           "让读者看到每组质心在最终数组里占一段连续 offset，从而理解 prefect_index 为什么能直接返回全局编号"),
          ("tree-ops", "两棵索引树的跳转：粗质心先选组再组内选点",
           "让读者看到 index 闭包先用粗质心定位组再调子索引，从而理解分层导航只比较少量粗质心"),
          ("curve-plot", "COARSE_SAMPLING_FACTOR=256 与迭代轮数的取舍",
           "让读者看到粗采样倍率越大初始化越准但越慢，从而理解默认 10 轮迭代只是精度与构建时间的折中")]),

        ("从表抽样到降维旋转：采样因子与 kmeans_dimension",
         "DBA 可以设置 sampling_factor 与 kmeans_dimension，让 1B 向量的树在有限内存机器上建出来",
         [("flow-chart", "采样因子与最大样本数的双重截断",
           "让读者看到样本数达到 max_number_of_samples 就跳出扫描，从而理解调大采样因子为何只增内存不增扫描次数"),
          ("array-segments", "降维后样本被 truncate 到 sample_dim 的切分",
           "让读者看到高维样本只保留前 sample_dim 维，从而理解降维为什么能压住构建期内存"),
          ("curve-plot", "采样因子 1 到 1024 时的质心质量与内存",
           "让读者看到召回随样本数上升后饱和、内存线性增长，从而理解默认 256 是成本敏感场景的折中"),
          ("trace-path", "降维阶段 rotate 再累加到 sum 的实际路径",
           "让读者看到样本先经 rabitq::rotate 再按分组 id 累加，从而理解旋转是可逆预处理而不是丢弃维度")]),

        ("H1 tape 的粗距离下界与 probes 剪枝",
         "应用可以用 probes 与 epsilon 控制每层看多少候选，用更少 IO 换可接受的召回",
         [("trace-path", "一次查询在各层实际展开的质心分支",
           "让读者看到 partial_scan 为真时才 take(probes) 个最优候选，从而理解 probes 是逐层漏斗而不是全局上限"),
          ("tree-ops", "从 root 质心逐层下探到 H1 叶链",
           "让读者看到每层读一条 H1 tape 再进入下一层，从而理解树高直接决定查询的最小读页次数"),
          ("curve-plot", "epsilon 从 0 增到 4 时的下界松紧与召回",
           "让读者看到下界是 rough 减 err 乘 epsilon，从而理解 epsilon 越大越保守、剪掉的分枝越少"),
          ("flow-chart", "非残差且全扫时的 fast path 分支",
           "让读者看到 partial_scan 与 is_residual 都为假时构造空 accessor，从而理解全扫层为什么不必算距离"),
          ("collection-state", "BinaryHeap 缓存与候选链表的此刻内容",
           "让读者看到堆顶距离比候选下界更优才继续精算，从而理解缓存命中如何减少重复的质心读取")]),

        ("Jump / Directory / Frozen / Appendable 四段向量区",
         "开发者可以理解为什么新插入的向量先进可追加段、清理后才被冻结成定长段",
         [("array-segments", "FrozenTuple 里 metadata、delta、payload 的 32 路分段",
           "让读者看到每个 FrozenTuple 一次装 32 个向量及其 prefetch 数组，从而理解顺序扫描为什么按 32 路批量推进"),
          ("struct-layout", "AppendableTuple 的元数据四元组与 head",
           "让读者看到 code 的四个标量、delta、payload、prefetch 与 head 一起落盘，从而理解新向量无需重排整段"),
          ("state-diff", "冻结前后同一批向量的元组形态",
           "让读者看到 Frozen 段按 32 路紧凑排列、Appendable 段逐条追加，从而理解冻结是空间换随机写入能力"),
          ("cache-hierarchy", "Directory 页到 Frozen 与 Appendable 两条读取路径",
           "让读者看到先读目录再决定扫哪段，从而理解顺序预取为什么能隐藏磁盘延迟")]),

        ("degree_of_parallelism：并行 tape 与插入选择",
         "DBA 可以把向量分散到多条 tape，让并发写入和顺序扫描互不争用同一个页头",
         [("space-scale", "32 条向量 tape 在索引文件里的并行铺开",
           "让读者看到 build 为每条 tape 单独 extend 首页，从而理解并发插入如何按 chooser 分摊到不同写入头"),
          ("collection-state", "InsertChooser 选中的当前 tape 与游标",
           "让读者看到 chooser.choose 返回下标后再取 vectors_first，从而理解批量导入能打散热点页"),
          ("flow-chart", "rerank_in_heap 开启时跳过写向量 tape 的分支",
           "让读者看到插表精排模式下 vectors 返回空键，从而理解向量只从表侧读取时索引为何更小"),
          ("timeline-gantt", "多个 worker 写不同 tape 的时间重叠",
           "让读者看到各 worker 在自己的 tape 上追加，从而理解并行构建不需要跨 worker 的页级锁")]),

        ("构建阶段机：Default、Internal、External、Build、Inserting、Compacting",
         "运维可以在 pg_stat_progress_create_index 里看到构建走到哪一步，失败后知道停在哪一阶段",
         [("step-machine", "BuildPhaseCode 六阶段的状态推进",
           "让读者看到每个阶段用 high 16 位编码、InternalBuild 另有 0..102 子进度，从而理解进度条为何能显示百分比"),
          ("state-diff", "InternalBuild 子阶段 0 与 100 的上报值",
           "让读者看到 phase 编码乘 4 后加 1 上报，从而理解 K-means 迭代如何映射成 PG 进度参数"),
          ("timeline-gantt", "抽样、训练、落树、插元组、压缩的时间占比",
           "让读者看到 Inserting 与 Compacting 排在树构建之后，从而理解索引在构建完成前不能服务查询"),
          ("flow-chart", "三种 BuildSource 的分派入口",
           "让读者看到 Default/Internal/External 各自走 make_*_build，从而理解外部树的校验责任在调用方")]),

        ("外部构建：从表读 id、vector 与 parent 还原层次树",
         "高级用户可以用外部工具先算好质心树，再让 PostgreSQL 直接吃这张表建索引",
         [("graph-relate", "id、vector、parent 三列还原出的父子关系",
           "让读者看到每行用 parent 指向父质心并校验父存在，从而理解外部表必须构成一棵合法树"),
          ("tree-ops", "dfs_for_heights 的环检测与等高检查",
           "让读者看到 DFS 遇到回访就报 cycle、不同深度就报 two heights，从而理解非法输入在建索引期就被拒"),
          ("flow-chart", "两棵树根与零根的两条报错路径",
           "让读者看到遇到第二个根或一个根都没有都直接 error，从而理解外部构建不接受森林"),
          ("sequence-diagram", "从 CREATE INDEX 到读取外部表的调用顺序",
           "让读者看到先解析 schema 再逐行校验再交给 dispatch::build，从而理解外部构建不经过表抽样")]),
    ]),

    ("D 查询执行、精排与过滤", [
        ("ORDER BY 到 KNN：amrescan 与 amgettuple 的执行闭环",
         "分析师写一条 SELECT ORDER BY 距离 LIMIT，扩展把它变成一次索引扫描并逐条吐出表元组位置",
         [("sequence-diagram", "规划器、AM 回调与 scanner 的往返",
           "让读者看到 amrescan 收 orderByData、amgettuple 每次取一个 key，从而理解 LIMIT 如何提前结束扫描"),
          ("flow-chart", "无 WHERE 且无 ORDER BY 时的报错",
           "让读者看到两个计数都为 0 就直接 error，从而理解纯索引全扫为什么被明确禁止"),
          ("struct-layout", "Scanner 里 LazyCell 与 bumpalo 的分工",
           "让读者看到 scanning 引用 bump 且必须先 drop，从而理解生命周期注释不是可删的装饰"),
          ("state-diff", "一次 amgettuple 前后 xs_heaptid 与 recheck 的值",
           "让读者看到 key 被还原成 ctid 且 recheck 由索引给出，从而理解表侧重查由谁触发")]),

        ("rerank_in_heap 两条精排路径：索引内与表内",
         "开发者可以选在索引内读全精度向量精排，或回表读原向量，用不同成本换同一份精确距离",
         [("flow-chart", "how() 读 rerank_in_heap 后选择哪条 Reranker",
           "让读者看到 MetaTuple 的开关决定 rerank_index 还是 rerank_heap，从而理解建索引时选项为何不可运行时切换"),
          ("cache-hierarchy", "索引内精排与回表精排的 IO 层级差别",
           "让读者看到前者读向量 tape、后者走 HeapFetcher，从而理解表内精排为什么更慢却更省索引空间"),
          ("state-diff", "粗排距离被精排距离替换后的堆顶",
           "让读者看到同一 payload 的距离被新值重算并重新入堆，从而理解粗排只决定访问顺序"),
          ("curve-plot", "候选数增加时两条路径的延迟交叉点",
           "让读者看到候选少时索引内更快、候选多时回表更省内存，从而理解 rerank_in_table 的适用边界")]),

        ("probes 与 epsilon：召回和延迟的主旋钮",
         "DBA 可以用 GUC 或索引 reloption 调 probes 和 epsilon，在延迟预算内换召回",
         [("curve-plot", "probes 从空串增到 65535 时的召回与耗时",
           "让读者看到召回先升后饱和、耗时持续增长，从而理解默认空串代表全扫的保守策略"),
          ("trace-path", "一次查询每层实际选了几个质心",
           "让读者看到解析后的 probes 向量长度必须等于树高减一，从而理解配错长度为何直接 panic"),
          ("flow-chart", "GUC 来源为 PGC_S_DEFAULT 时回退 reloption",
           "让读者看到只有显式 SET 才覆盖建索引选项，从而理解会话级调参与表级默认值怎么叠加"),
          ("collection-state", "epsilon 作用下被剪掉与保留的候选数",
           "让读者看到下界大于堆顶的候选不再精算，从而理解 epsilon 实质是误差容忍度")]),

        ("范围查询与 sphere 类型：<<->> 的搜索策略",
         "分析师可以用 sphere(halfvec, radius) 写范围条件，只拿半径内的近邻而不是固定 k 个",
         [("graph-relate", "sphere 复合值与搜索策略 2 的绑定",
           "让读者看到 opclass 把策略 2 声明为 FOR SEARCH，从而理解规划器如何把 WHERE 变成索引扫描键"),
          ("flow-chart", "半径条件与排序条件同时存在时的执行",
           "让读者看到 builder 分别收 orderbys 与 spheres，从而理解范围过滤发生在候选产出阶段"),
          ("trace-path", "一次带半径的查询跳过了哪些远候选",
           "让读者看到超出半径的候选不进入结果，从而理解范围搜索的结果数不固定"),
          ("matrix-grid", "四种向量类型与 sphere 各变体的配对",
           "让读者看到每类向量都有自己的 sphere_x 复合类型，从而理解混用中心向量类型会报错")]),

        ("MaxSim 多向量检索：@# 运算符与 maxsim_search",
         "开发者可以对多向量列做 late-interaction 检索，用 @# 得到逐片最大相似度的总和",
         [("graph-relate", "查询向量数组与文档向量数组的两两关系",
           "让读者看到输入是一组向量而不是一个，从而理解 MaxSim 与单向量 KNN 的输入契约不同"),
          ("tree-ops", "maxsim_search 在层次树上的遍历",
           "让读者看到每个查询片都要下探树再合并分数，从而理解多向量查询成本随片数增长"),
          ("collection-state", "PackedRefMut8 候选槽里的累加状态",
           "让读者看到每槽装 8 路影子状态，从而理解 MaxSim 精排为什么用另一套打包结构"),
          ("curve-plot", "查询片数增加时的延迟与召回",
           "让读者看到延迟近似线性上升、召回取决于片间覆盖，从而理解 maxsim_refine 旋钮的意义")]),

        ("prefilter：把过滤条件下推到候选序列",
         "分析师可以在 KNN 上加普通 WHERE 条件，扩展先把不满足条件的候选跳过再算距离",
         [("flow-chart", "prefilter 开启时的 Filter 包装位置",
           "让读者看到 filter 包在 prefetcher 序列外，从而理解过滤先于距离计算而不是事后剔除"),
          ("trace-path", "一次被条件跳过的候选轨迹",
           "让读者看到 peek 不满足谓词就 next 丢弃，从而理解过滤不命中时仍要读页"),
          ("state-diff", "过滤前后候选序列的内容差别",
           "让读者看到被拒候选从队列消失而计数不补，从而理解 top-k 必须从剩余候选里取"),
          ("collection-state", "Filter 内部 sequence 与谓词的当前状态",
           "让读者看到谓词是可变闭包并保序消费，从而理解复杂 WHERE 必须能写成纯函数")]),
    ]),

    ("E 量化、SIMD 与稀疏向量内核", [
        ("RaBitQ4：4-bit packed_code 与四个标量",
         "开发者可以把 768 维 float 向量存成 384 字节列，同时保留距离估计所需的四个标量",
         [("struct-layout", "Rabitq4Borrowed 的五个字段",
           "让读者看到 dim、sum_of_x2、norm_of_lattice、sum_of_code、sum_of_abs_x 与 packed_code 并列，从而理解估算公式的输入从哪来"),
          ("array-segments", "packed_code 按半字节拼接的段",
           "让读者看到每两维共享一个字节、奇数维高位必须为零，从而理解 new_checked 为什么要查尾字节"),
          ("state-diff", "量化前后同一向量的数值与字节数",
           "让读者看到浮点被压成 4-bit 码但保留四个统计量，从而理解有误差上界的近似距离怎么成立"),
          ("curve-plot", "dim 从 96 增到 768 时的码长与误差",
           "让读者看到码长按 dim/2 增长而误差上界由位宽决定，从而理解维度越高越需要残差量化")]),

        ("RaBitQ8：8-bit 类型与精度取舍",
         "开发者可以选 8-bit 量化，在比 4-bit 多一倍的存储下把召回损失压到 1% 以内",
         [("struct-layout", "Rabitq8Header 与四标量布局",
           "让读者看到头里同样保留四个标量但码宽变为每维一字节，从而理解两种类型共用同一距离实现"),
          ("state-diff", "同一向量在 rabitq4 与 rabitq8 下的字节",
           "让读者看到 packed_code 从 dim/2 变成 dim 字节，从而理解 README 里小于 1% 召回损失的代价"),
          ("curve-plot", "码宽 4 与 8 的召回差距",
           "让读者看到 8-bit 曲线贴近全精度、4-bit 更省空间，从而理解默认推荐两者的不同场景"),
          ("matrix-grid", "rabitq4/rabitq8 与 l2/ip/cosine/maxsim 的组合格",
           "让读者看到两种码宽都能挂四种 opfamily，从而理解切换量化类型不需要改 SQL")]),

        ("SIMD 分派：target_cpu 的 v3/v4 与尾部残差",
         "同一份 Rust 源码在支持 AVX512 的机器上走快路径，在老 CPU 上自动退回通用实现",
         [("flow-chart", "is_cpu_detected 判定与回退分支",
           "让读者看到每个 target_cpu 函数先检测特性再决定走专用路径，从而理解新机器不需要重新编译"),
          ("array-segments", "主体 16 路循环与尾部 mask 残差",
           "让读者看到主循环按 16 元素推进、尾部用 bzhi 掩码补算，从而理解维度不是 16 倍数时为何不丢维度"),
          ("cache-hierarchy", "f32、f16、bit 三条路径的加载宽度",
           "让读者看到每轮加载的元素个数不同，从而理解瓶颈在内存带宽还是算力"),
          ("curve-plot", "维度跨过 16 的倍数时的路径跳变",
           "让读者看到快路径只在整除时启用，从而理解基准测试为什么要按维度分组")]),

        ("稀疏向量 SVect：indexes 与 values 双数组",
         "开发者可以用非零下标和值两个数组表示高维稀疏向量，避免为海量零值付出存储",
         [("array-segments", "indexes 数组与 values 数组的定长配对",
           "让读者看到第 i 个下标对应第 i 个值且下标严格递增，从而理解随机取一个非零项不需要扫全维"),
          ("struct-layout", "dim、indexes、values 三个字段的拥有关系",
           "让读者看到 dim 上限 1048575 且 values 不允许零值，从而理解构造器为什么要逐项校验"),
          ("graph-relate", "稀疏向量与稠密向量在 opclass 中的关系",
           "让读者看到稀疏内核位于 vector crate 而 PG 类型接线仍标注未完成，从而理解当前可用的边界在哪"),
          ("state-diff", "同一向量稠密表示与稀疏表示的字节",
           "让读者看到零维不再占空间、下标本身要 4 字节，从而理解什么稀疏度才划算")]),

        ("稀疏距离内核：reduce_sum_of_xy_sparse 与 reduce_sum_of_d2_sparse",
         "开发者可以在两个稀疏向量上直接算内积与平方距离，不必先展开成稠密数组",
         [("trace-path", "两个下标数组归并求交的实际扫描轨迹",
           "让读者看到只有下标相等时才累加乘积，从而理解复杂度随非零个数而非维度增长"),
          ("flow-chart", "左右游标推进与结束的分支",
           "让读者看到较小下标一侧先前进，从而理解严格递增约束为什么是正确性的前提"),
          ("collection-state", "累加器与双游标的当前状态",
           "让读者看到两个游标与一个累加和构成全部状态，从而理解内核为什么不需要额外堆内存"),
          ("curve-plot", "非零个数增加时的内积耗时",
           "让读者看到耗时随 nnz 增长而稠密实现不随 nnz 变化，从而理解稀疏内核的收益区间")]),

        ("quantize_to_rabitq4/8 与 dequantize：SQL 侧的量化往返",
         "开发者可以在 SQL 里把 vector 或 halfvec 列量化成低比特类型，再反解回浮点列检查误差",
         [("sequence-diagram", "从 SQL 函数到 Rust Input/Output 的调用链",
           "让读者看到先解引用外部存储、校验、打包再返回 varlena，从而理解超长列也能直接量化"),
          ("state-diff", "量化再反解后元素的数值偏差",
           "让读者看到反解值围绕原值波动而非相等，从而理解量化列不能做精确等值比较"),
          ("flow-chart", "维度不匹配时的拒绝分支",
           "让读者看到输入输出都先查 dim 与字节数，从而理解错位向量在进入距离内核前就被拦住"),
          ("curve-plot", "不同位宽往返后的误差分布",
           "让读者看到 8-bit 分布更窄、4-bit 尾部更厚，从而理解按业务容错选类型的依据")]),
    ]),

    ("F 磁盘页、预取与 IO 层级", [
        ("PostgresPage：定长页尾 opaque 与槽位分配",
         "开发者可以理解扩展怎样把自定义元组塞进 PostgreSQL 索引页，同时保留页头与行指针数组",
         [("struct-layout", "PageHeaderData、内容区与页尾 Opaque 的三段",
           "让读者看到扩展把 opaque 放在 pd_special 处并断言等于页尾，从而理解自定义元数据不占用普通元组空间"),
          ("space-scale", "8KB 页里头、槽位、元组与 opaque 的比例",
           "让读者看到内容区从 BLCKSZ 减去页头推导，从而理解大元组为什么一页只能放一条"),
          ("state-diff", " alloc 前后的槽位数组与元组区",
           "让读者看到 PageAddItemExtended 返回非零槽号、页内两条边界相向移动，从而理解旧槽号为何仍有效"),
          ("flow-chart", "页满时 TapeWriter.tape_move 的分支",
           "让读者看到 alloc 返回 None 就 extend 新页并写 next，从而理解一次元组写入最多跨一页")]),

        ("Prefetcher：WINDOW_SIZE 与三种预取序列",
         "开发者可以调 io_search/io_rerank，让顺序读走 read_stream 或 prefetch_buffer 来隐藏磁盘延迟",
         [("collection-state", "预取窗口里此刻排队的页号",
           "让读者看到窗口固定 32 个槽、消费一个补一个，从而理解预取深度不会随候选数无限增长"),
          ("cache-hierarchy", "页从磁盘到共享缓冲再到 Rust 切片的层级",
           "让读者看到 read guard 在迭代中一直持有，从而理解为什么要按窗口而不是按全量持锁"),
          ("sequence-diagram", "scanner 向 prefetcher 请求下一批 guard 的顺序",
           "让读者看到先 next_if 比较距离再真正取页，从而理解比较可以在 IO 之前筛掉候选"),
          ("curve-plot", "窗口从 1 增到更大时的延迟与内存",
           "让读者看到延迟先降后饱和、内存随窗口增长，从而理解 WINDOW_SIZE=32 是实测折中")]),

        ("read_buffer、prefetch_buffer 与 read_stream 的版本分叉",
         "DBA 在 PG14–16 与 PG17–18 上看到不同的默认 IO 模式，但可以用 GUC 覆盖",
         [("flow-chart", "PostgresIo 枚举到 Plain/Simple/Stream 的映射",
           "让读者看到 read_buffer 映射 Plain、prefetch_buffer 映射 Simple，从而理解同名 GUC 在不同版本语义不同"),
          ("matrix-grid", "两种索引乘三个 PG 版本段的默认值格",
           "让读者看到 pg17 以后默认改成 ReadStream，从而理解升级 PG 后执行计划为何变化"),
          ("timeline-gantt", "顺序预取与精排读在时间轴上的重叠",
           "让读者看到预取阶段与计算阶段交叠，从而理解 Stream 模式为什么能压低端到端延迟"),
          ("cache-hierarchy", "三种模式各自触发的 PG 层调用",
           "让读者看到 Stream 走 read_stream 而其他模式走 buffer，从而理解回滚到老版本不会缺符号")]),

        ("vchordrq_prewarm 与 vchordg_prewarm：把索引页提前读进缓冲",
         "运维可以在重启后先做一次预热，避免前几百个查询把页从磁盘慢慢拉回来",
         [("tree-ops", "按 height 逐层展开的预热遍历",
           "让读者看到 prewarm_max_height 截断了向下深度，从而理解只热顶层与热全树的区别"),
          ("trace-path", "一次预热实际访问了哪些 tape 页",
           "让读者看到沿目录与 H1 tape 逐层展开，从而理解预热返回的行数为什么是节点数而非向量数"),
          ("collection-state", "预热过程中 state 列表的内容",
           "让读者看到每层把 first 收集进状态再进入下一层，从而理解内存占用只和层宽有关"),
          ("sequence-diagram", "SQL 函数、类型校验与 dispatch 的调用顺序",
           "让读者看到先查 relam 确认是自家索引再调 prewarm，从而理解对普通索引调用会明确报错")]),
    ]),

    ("G 运维、观测与生态边界", [
        ("并行建索引：Leader、共享内存与条件变量",
         "DBA 可以在大表上让多个 worker 并行扫表建图，并看到统一的进度汇总",
         [("timeline-gantt", "leader 启动 worker 与等待完成的时间轴",
           "让读者看到 worker_done 条件变量等待发生在全部插入之后，从而理解进度汇总为何要等最后一个 worker"),
          ("sequence-diagram", "EnterParallelMode 到 DestroyParallelContext 的往返",
           "让读者看到 DSM 里放共享状态、表扫描描述与缓存配置，从而理解 worker 为什么能复用同一份索引选项"),
          ("collection-state", "共享内存里的 mutex、condvar 与计数",
           "让读者看到 workers_done 与 indtuples 被自旋锁保护，从而理解并发更新进度不会撕裂"),
          ("flow-chart", "并行不可用时的顺序构建回退",
           "让读者看到 plan_create_index_workers 返回 0 就走 sequential_build，从而理解小表不会白付并行开销")]),

        ("查询采样与召回评估：vchordrq_evaluate_query_recall",
         "开发者可以给一条 SQL 直接算近似结果的召回率，判断当前 probes 是否够用",
         [("flow-chart", "近似查询与精确查询两次执行的分支",
           "让读者看到 exact_search 时关掉扫描、否则临时放大 probes 和 epsilon，从而理解 ground truth 从哪里来"),
          ("trace-path", "TID 数组求交得到命中数的过程",
           "让读者看到用 INTERSECT 统计交集再除精确结果数，从而理解召回是集合级而不是距离级指标"),
          ("state-diff", "调整 probes 前后 recall 值的变化",
           "让读者看到同一条 SQL 的近似集合扩大后交集增加，从而理解调参效果可被量化"),
          ("curve-plot", "probes 与 recall、耗时的三角关系",
           "让读者看到召回曲线逼近 1 时耗时仍在涨，从而理解该函数是调参闭环的最后一环")]),

        ("sampled_values 与 sampled_queries：把采样数据取出来",
         "运维可以读出扩展在构建期记录的样例向量与查询，离线复现召回问题",
         [("sequence-diagram", "SQL 包装函数到 recorder.dump 的路径",
           "让读者看到 plpgsql 先连 pg_extension 找到 schema 再调 C 函数，从而理解扩展装在非默认 schema 时仍能工作"),
          ("struct-layout", "sampled_queries 返回的六列结果结构",
           "让读者看到 schema、index、table、column、operator、value 六列并列，从而理解一条采样查询如何定位到列与操作符"),
          ("graph-relate", "采样记录与索引、表、列三者的关系",
           "让读者看到查询元数据用 pg_index 与系统目录关联得到，从而理解删除列后采样会变成孤儿"),
          ("trace-path", "GUC 采样率开关到 worker 写入的路径",
           "让读者看到只有 query_sampling_enable 且命中 rate 才记录，从而理解默认关闭时函数返回空集")]),

        ("后台 worker 与 recorder：采样率、记录数与内存边界",
         "DBA 可以用 vchordrq.query_sampling_* 三个 GUC 控制记录量，避免采样把内存吃满",
         [("arch-layers", "hook、worker、types 三层的关系",
           "让读者看到 hook 拦执行、worker 落记录、types 定义结构，从而理解关闭采样后哪一层最先短路"),
          ("timeline-gantt", "查询执行与采样写入在时间轴上的叠加",
           "让读者看到采样发生在查询返回之后，从而理解开启采样为什么主要拖慢后台而不是前台"),
          ("collection-state", "max_records 上限下的记录缓冲",
           "让读者看到缓冲达到上限就停止追加，从而理解调大 max_records 才会线性增内存"),
          ("flow-chart", "Suset 上下文对谁能改 GUC 的限制",
           "让读者看到 query_sampling_* 只能在 SUSET 上下文设置，从而理解普通用户为何改不了采样率")]),

        ("与 pgvector 的兼容与差异：类型、索引与量化三层",
         "开发者可以把原本用 pgvector 的表和 SQL 直接迁到 vectorchord，并按需换上低比特类型与磁盘索引；Rust 扩展通过 FFI 复用 pgvector 的类型",
         [("matrix-grid", "pgvector 与 vectorchord 在类型、索引、量化上的对照格",
           "让读者看到 vector/halfvec 共用、rabitq4/8 新增、索引方法改为两种，从而理解迁移时哪些 DDL 不必改"),
          ("graph-relate", "依赖 pgvector 类型表示的关系",
           "让读者看到 vectorchord 直接读取 pgvector 的向量二进制布局，从而理解卸载 pgvector 会破坏已有列"),
          ("state-diff", "同一张表迁移前后的索引定义",
           "让读者看到只换 USING 与 opclass、列类型可保留，从而理解灰度切换可以逐索引进行"),
          ("arch-layers", "扩展层与 PG 主核的职责分界",
           "让读者看到索引页、回调与量化都在扩展内，从而理解本清单不涉及主核页格式与日志实现")]),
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
        print(f"  {name:<28}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
