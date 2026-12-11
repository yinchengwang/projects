# -*- coding: utf-8 -*-
r"""lmdb 的特性清单与图规划（wiki v2）。

**这份文件与 leveldb_features.py 同构但条目零复用**：可迁移的只有三条颗粒度
判据与 17 类骨架。lmdb 也是存储引擎，但机制与另一套 LSM 引擎完全相反——
主线是"一个 mmap 文件 + B+ 树 + COW 写事务：读事务从 reader slot 表取 txnid
直接读映射页并零拷贝返回指针；写事务用 mdb_page_touch 把要改的页复制到新页，
dirty list 累积、必要时 spill 到磁盘，提交时先刷数据页、再写两块 meta 之一"。
卡点集中在页内偏移数组的相向生长、COW 后父指针/游标的修正、txnid/workid
水位线、reader slot 与 freelist 页复用的时序、B+ 树游标栈与 DUPSORT 子游标。
17 类骨架照用，另一套引擎的条目一条都没有搬。

源码锚点（实测自 D:\opensource-repos\embedded\lmdb\libraries\liblmdb，行数口径：
Get-Content | Measure-Object -Line，非空行；clone-ready-projects.md / SCALE.yml
登记的全仓口径是 19,825 行 / 26 源码文件 / T0-微档 / 目标 20–30 页，本清单 32 条）：
  mdb.c           11,880 行（非空）——单文件核心实现：页/节点/B+ 树/事务/环境/
                      freelist/spill/meta/copy/在线拷贝/C API 全在里面
  lmdb.h           1,823 行（非空）——公共 API：MDB_env/MDB_txn/MDB_cursor/
                      MDB_val、环境标志、cursor op 枚举、MDB_stat/MDB_envinfo
  midl.c             394 行（非空）——MDB_IDL 的二分/插入/合并，freelist 与
                      dirty/spill 列表的底层容器
  midl.h             176 行（非空）——IDL/ID2L/ID3L 类型与 MDB_IDL_UM_MAX
  mplay.c            537 行（非空）——把 mdb 调用记录重放/调试的命令行工具
  mdb_load.c         526 行（非空）——文本导入、每 100 条一批提交、MDB_APPEND 快路
  mdb_dump.c         325 行（非空）——导出 B+ 树记录与 HEADER 元数据、增量导出 -i
  mdb_stat.c         258 行（非空）——页/深度/条目统计、reader 表、freelist 展开
  mdb_copy.c         101 行（非空）——在线一致性快照拷贝
  mdb_drop.c         143 行（非空）——删除子库的工具
  mtest*.c / mtest_enc*.c / mtest_remap.c
                     共约 1,800 行——事务/嵌套/重映射/加密多场景测试夹具
  chacha8.c/crypto.c/cryptoc.c/module.c
                     共约 413 行——可选加密与校验模块

**与另一套存储引擎 / 三个向量项目的对照**：
  - 那套引擎的 WAL、SSTable、compaction、MANIFEST、bloom、MemTable、WriteBatch、
    log record、InternalKey 排序都不是 lmdb 的机制，一条都没搬。
    faiss 的 RaBitQ/Panorama/Cagra、hnswlib 的 SpaceInterface/pickle、
    sqlite-vec 的 vec0/IVF/DiskANN 同理。
  - 同构可复用的只有图的形状：那套引擎的块句柄分段 ≈ lmdb 的页头/节点分段
    （struct-layout / array-segments）；那套引擎的多层结构 ≈ lmdb 的 B+ 树
    分支/叶子层（tree-ops / layer-graph）；写者队列 ≈ lmdb 的 reader slot 表
    （collection-state）；缓冲大小曲线 ≈ lmdb 的 mapsize 与 reader 水位线
    （curve-plot）。
  - lmdb 独有、别处没有的：mmap 零拷贝读、B+ 树分支页/叶子页与 mp_ptrs 偏移
    数组、mdb_page_touch 的 COW 复制、mt_workid 与 mp_txnid 水位线、reader slot
    表决定 freelist 可复用页、dirty list 的 spill/1-8 批量、双 meta page 选
    txnid 大者、MDB_xcursor 的 DUPSORT 子游标、sub-database 以 F_SUBDATA 节点
    挂在主树里、MDB_RESERVE/MDB_APPEND 直写快路。
  - 特别提醒：lmdb 自己有事务、MVCC、mmap、freelist、overflow page，这些不是串词；
    但不要套用别家的 pd_lower/pd_upper/HeapTuple/XID/VACUUM 术语，页内边界
    这里叫 mp_lower/mp_upper，可见性靠 mp_txnid/workid/reader slot。

深页判据按设计文档 §3.2：只看"怎么实现的"是否真需要 ≥2,500 字
（跨多函数、多次状态跃迁的机制链），不看挂了几张图。
"""

# 深页白名单：机制链长、失败模式多、必须跨多个函数才能讲清。
DEEP = {
    "读事务零拷贝：MDB_val 直接指向 mmap 页内数据",
    "mdb_page_touch：COW 把旧页复制到新页并改父指针",
    "COW 页的 txnid 与 workid：mp_txnid 水位线决定谁可写",
    "写事务提交：freelist_save → page_flush → sync → meta 交替写",
    "reader slot 表与 txnid 水位：谁在挡着页复用",
    "freelist 与页复用：freeDB 的按事务 IDL 记录",
    "dirty page 列表与 spill：从 1/8 批量刷到 mt_spill_pgs",
    "mdb_page_split：叶页分裂、根分裂与分离键上推",
    "mdb_rebalance 与 mdb_page_merge：删除后的再平衡",
    "游标栈 mc_pg[32]：一次 seek 在 B+ 树上的下降轨迹",
    "MDB_DUPSORT：xcursor 子游标与 sub-page / sub-DB 两种表示",
    "命名数据库：F_SUBDATA 节点挂在主树里的一文件多棵树",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 环境与文件布局", [
        ("mdb_env_create / mdb_env_open：一个目录就是一个数据库",
         "应用可以用两个 API 拿到一个嵌入式事务型 KV 环境，数据文件与锁文件就落在指定目录下",
         [("arch-layers", "公共头 lmdb.h、mdb.c 单文件实现与工具层的依赖方向",
           "让读者看到 mdb_env_* 公共 API、mdb.c 内部函数与 mdb_stat/mdb_dump 工具三层谁调谁、工具只走公共头，从而理解换工具不需要碰核心实现"),
          ("graph-relate", "MDB_env 持有的数据文件、锁文件、两块 meta 与 mmap 指针",
           "让读者看到 me_fd/me_lfd/me_mfd 与 me_map/me_txns 各管一份资源，从而理解为什么删除锁文件会让 reader 水位失效而数据还在"),
          ("flow-chart", "mdb_env_open 的文件创建、读 meta、映射与建锁分支",
           "让读者看到不存在时先按 mm_psize 初始化、存在时只映射已提交页，从而理解打开一个空库和一个跑了很久的库走的是两条路")]),

        ("数据文件的前两页：两块 meta page 与页号起点",
         "运维可以直接按页号理解一个 .mdb 文件：页 0 和页 1 是 meta，之后才是 B+ 树和 freelist 页",
         [("space-scale", "一个数据文件里 meta、B+ 树页与 overflow 页的空间切分",
           "让读者看到第 0、1 页固定给 meta、其余页按 md_root/mp_pgno 寻址，从而理解为什么页号可以直接当磁盘偏移用"),
          ("struct-layout", "MDB_meta 的 magic、version、mm_mapsize、mm_dbs、mm_last_pg、mm_txnid 字段",
           "让读者看到两个 MDB_db 槽分别是 freeDB 与主库、页大小藏在 mm_dbs[FREE_DBI].md_pad 里，从而理解读 meta 就能恢复整棵树的根"),
          ("state-diff", "崩溃前 meta0 与 meta1 的 mm_txnid 谁新谁旧",
           "让读者看到一次提交只写 (txnid 按奇偶) 那一块、另一块保留上一版本，从而理解断电后总要选 txnid 大的那块")]),

        ("锁文件：mmap 的 reader slot 表与互斥锁位置",
         "多个进程可以打开同一个环境并共享读事务表，锁文件而不是数据文件承载 reader 槽位",
         [("struct-layout", "MDB_txninfo 的 mtb_txnid、mtb_numreaders 与 mti_readers 数组",
           "让读者看到 reader 槽按 cacheline 对齐、每个槽存 pid/tid/txnid，从而理解为什么读写锁和读事务表必须放在同一块映射里"),
          ("graph-relate", "锁文件、数据文件、me_txns 与 me_map 的两条映射关系",
           "让读者看到锁文件映射出 mti_readers、数据文件映射出整棵 B+ 树，从而理解关掉一个不会动另一个的内容"),
          ("matrix-grid", "MDB_NOLOCK / MDB_RDONLY 与 reader slot、文件锁的四种组合",
           "让读者看到 NOLOCK 时没有 slot 表、RDONLY 时只读映射，从而理解哪些标志组合下多进程并发是不安全的")]),

        ("MDB_FIXEDMAP / MDB_NOSUBDIR / MDB_NOLOCK / MDB_RDONLY：打开标志怎么选",
         "开发者可以用标志控制固定映射地址、单文件路径、是否加锁和是否只读，从而适配不同部署",
         [("matrix-grid", "四个打开标志两两组合下的映射、锁与文件布局结果",
           "让读者看到 RDONLY 会清掉 WRITEMAP、NOLOCK 会取消锁文件路径，从而理解哪些组合是互斥或无声失效的"),
          ("struct-layout", "CHANGEABLE 与 CHANGELESS 两组标志的位域分段",
           "让读者看到 NOSYNC/NOMETASYNC/MAPASYNC 可运行时改、FIXEDMAP/NOLOCK 只能在 open 前定，从而理解 mdb_env_set_flags 为什么会拒绝某些位"),
          ("flow-chart", "mdb_env_open2 遇到 meta 页损坏或旧版本时的分支",
           "让读者看到前两页 magic/version 不匹配就新建或报错、前一快照标志会翻到另一块 meta，从而理解打开阶段就能挡住格式不兼容的文件")]),

        ("命名数据库：F_SUBDATA 节点挂在主树里的一文件多棵树",
         "应用可以在一个文件里开多个命名 sub-database，每棵树有自己的根页、深度和比较函数而共享同一份映射",
         [("graph-relate", "freeDB、主库与命名子库通过 F_SUBDATA 节点挂接的指向关系",
           "让读者看到命名库是主树叶子里的 F_SUBDATA 节点、节点数据是完整 MDB_db，从而理解一个文件为什么能装多棵树而不需多个文件"),
          ("tree-ops", "mdb_dbi_open 按名字在主树里下降找到子库根页的走法",
           "让读者看到 open 先在主树 mdb_page_search 再读 NODEDATA 得到 md_root，从而理解第二次打开同名库为什么是常数级定位"),
          ("struct-layout", "MDB_db 的 md_root/md_depth/md_entries 字段在节点数据区的排布",
           "让读者看到子库描述符直接塞进叶子节点的 data 区、md_flags 带 MDB_VALID，从而理解 dbi 句柄只是数组下标而非对象"),
          ("matrix-grid", "主库与命名库在 DUPSORT、INTEGERKEY 标志上的相容格",
           "让读者看到主库开 DUPSORT 时不能开命名库、子库标志在打开时校验，从而理解标志冲突返回 MDB_INCOMPATIBLE 的原因")]),
    ]),

    ("B 读路径与页内布局", [
        ("读事务零拷贝：MDB_val 直接指向 mmap 页内数据",
         "应用调 mdb_get 拿到的是映射页里的原始指针，读大 value 时不需要把它复制出来",
         [("cache-hierarchy", "B+ 树页在磁盘、页缓存与进程地址空间的同一份字节",
           "让读者看到 mdb_page_get 返回 me_map + me_psize * pgno 的指针、没有 memcpy，从而理解读路径快在那一步以及指针为何只在事务内有效"),
          ("array-segments", "叶子页里 mp_ptrs 偏移数组、MDB_node 头、key 与 value 的四段布局",
           "让读者看到 MP_PTRS 从页头往下长、NODEKEY/NODEDATA 从页尾往上排，从而理解 mdb_get 为什么能直接把 NODEDATA 的地址交给调用方"),
          ("state-diff", "读事务存续期间 COW 写提交前后同一 MDB_val 的指向",
           "让读者看到旧事务仍指向旧页、新事务的树根已换页，从而理解零拷贝读与并发写能同时成立的前提"),
          ("flow-chart", "mdb_get 内部先 mdb_cursor_set 再 MDB_GET_KEY 的路径",
           "让读者看到 mdb_get 只是栈上游标 + SET 的包装、未命中返回 MDB_NOTFOUND，从而理解点查与游标定位共享同一套下降逻辑")]),

        ("MDB_page 页头：mp_flags、mp_lower、mp_upper、mp_pages 的字节账",
         "读者可以直接读懂页头字段，知道当前页是分支页还是叶子页、还剩多少空间",
         [("struct-layout", "MDB_page_header 的 pgno/txnid/pad/flags 与 lower/upper 联合字段",
           "让读者看到 lower/upper 与 pb_pages 共用同一 4 字节联合、页头不含动态数据，从而理解页头宽度如何决定每页有效容量"),
          ("space-scale", "16KB 页内页头、偏移数组、节点区、空闲区与尾部的比例",
           "让读者看到 PAGEHDRSZ 固定而 NUMKEYS 由 lower 反推、SIZELEFT=upper-lower，从而理解小 key 也会被 2 字节偏移占用"),
          ("array-segments", "mp_ptrs[i] 指向的 MDB_node 如何按 EVEN(ksize) 对齐 value",
           "让读者看到 NODEDATA 从 mn_data + EVEN(mn_ksize) 起算、指针数组只存相对偏移，从而理解页内节点为什么能做二分查找"),
          ("matrix-grid", "P_BRANCH/P_LEAF/P_OVERFLOW/P_LEAF2/P_SUBP 标志组合的合法格",
           "让读者看到 LEAF2 与 DUPFIXED 绑定、SUBP 与 DUPDATA 绑定，从而理解非法组合会被 IS_LEAF/IS_BRANCH 判为损坏")]),

        ("溢出页：F_BIGDATA 节点与连续 ovpages 的读取",
         "应用可以写入远大于一页的 value，读取时 mdb_node_read 会把指针直接指到溢出页的数据区",
         [("struct-layout", "叶子节点里的 F_BIGDATA 与 MDB_ovpage 的 pgno/pages 字段",
           "让读者看到节点只存 ovpage 描述符而真实数据搬到连续页，从而理解为什么大 value 仍只占一个节点槽"),
          ("space-scale", "一个 N 页溢出记录的首页头与后续页如何连续占用页号",
           "让读者看到 OVPAGES 按 (PAGEHDRSZ-1+size)/psize 加一算页数，从而理解调大 value 会一次吃掉多个页号"),
          ("trace-path", "mdb_node_read 遇到 F_BIGDATA 后跳到 ovp.op_pgno 的取址路径",
           "让读者看到 MDB_PAGE_GET 按起始页号取到溢出页、mv_data 指向 METADATA(omp)，从而理解大 value 读也不是一次 memcpy"),
          ("state-diff", "删除溢出记录前后该页号段回到 freelist 的变化",
           "让读者看到 mdb_ovpage_free 把整段页号追加到 mt_free_pgs，从而理解大 value 删除并不会立刻把文件截短")]),

        ("mdb_cursor_get 的操作枚举：FIRST/LAST/NEXT/PREV/SET/SET_RANGE/GET_BOTH",
         "应用可以用同一个游标做定位、顺序扫、反向扫和按 key+data 精确找，而不重复实现 B+ 树导航",
         [("trace-path", "一次 MDB_SET_RANGE 在分支页与叶子页上的实际下降轨迹",
           "让读者看到每层用 mdb_node_search 二分、分支页从索引 1 起、叶子页从 0 起，从而理解找不到精确 key 时停在哪个后继"),
          ("step-machine", "MDB_NEXT 跨过叶子页末尾后 mdb_cursor_sibling 上弹的推进",
           "让读者看到先弹到父分支再把 ki 加一换到右兄弟、根无兄弟就 C_EOF，从而理解顺序扫不需要回到根重走"),
          ("matrix-grid", "MDB_SET/SET_RANGE/GET_BOTH/GET_BOTH_RANGE 对 DUPSORT 库的要求格",
           "让读者看到 GET_BOTH 在 mc_xcursor 为空时直接 MDB_INCOMPATIBLE，从而理解为什么某些操作只在排序重复库上合法"),
          ("collection-state", "游标栈此刻压了哪些页、mc_ki 各层停在哪个索引",
           "让读者看到 mc_snum/mc_top 与 mc_pg[32]/mc_ki[32] 一一对应，从而理解游标定位本身就是一条根到叶的路径")]),

        ("游标栈 mc_pg[32]：一次 seek 在 B+ 树上的下降轨迹",
         "开发者可以复用一个游标反复 seek 到任意 key，系统在 B+ 树上压栈定位而不重建路径",
         [("layer-graph", "同一个分隔键在分支页与叶子页各出现一层的副本",
           "让读者看到分支节点只存分隔键与子页号、叶子节点才存完整键值，从而理解 B+ 树为何把边界键复制到上层"),
          ("trace-path", "mdb_page_search_root 逐层二分并 mdb_cursor_push 的实际轨迹",
           "让读者看到每层 mdb_node_search 返回位置后 MDB_PAGE_GET 取子页、直到 IS_LEAF 才停，从而理解 seek 成本等于树高"),
          ("collection-state", "下降到叶子时 mc_pg[] 与 mc_ki[] 的整栈快照",
           "让读者看到每层都留着一个 (页指针, 索引) 对、mc_top 指向栈顶，从而理解 NEXT/PREV 为何能不回根就换兄弟"),
          ("matrix-grid", "分支页从索引 1 起、叶子页从索引 0 起的搜索下界格",
           "让读者看到 mdb_node_search 用 low 取 0 或 1、高为 nkeys-1，从而理解分支页首位隐式指针为何不参与比较")]),
    ]),

    ("C B+ 树写操作", [
        ("mdb_node_add：页内插入节点与 mp_lower/mp_upper 相向移动",
         "写事务插入一个键值时，节点按有序位置落进页内，页头两个边界同时朝中间移动",
         [("space-scale", "插入一个节点前后页内 low/high 两条边界各动多少",
           "让读者看到 lower 增加一个 2 字节偏移、upper 减少整个 node_size，从而理解空间是两头夹出来的而不是整体平移"),
          ("step-machine", "mdb_node_add 的四步：算 room、挪 MP_PTRS、写节点、改两个边界",
           "让读者看到 room 等于 SIZELEFT 减一个偏移项且先判、插入后再写 mn_ksize/mn_flags，从而理解失败时页不会被改坏"),
          ("state-diff", "插入前后页头与 MP_PTRS 区 changes 的并排对照",
           "让读者看到只多了一个偏移项、旧节点字节一个没动，从而理解页内插入为什么是 O(n) 搬指针而不是搬数据"),
          ("flow-chart", "room 不够时走 LEAF2 快路、overflow 或 goto full 的分叉",
           "让读者看到 LEAF2 直接 memmove、大 value 先建 P_OVERFLOW 页、其余交给 mdb_page_split，从而理解什么时候会触发分裂")]),

        ("mdb_page_split：叶页分裂、根分裂与分离键上推",
         "插入导致页满时，系统自动把节点分成两页并把分隔键推到父分支页，调用方不需要手动重平衡",
         [("tree-ops", "一次叶页分裂中左页、右兄弟与父分支页的指针重接",
           "让读者看到 mdb_page_new 建右兄弟、SETPGNO 改父节点、必要时新建根使 md_depth 加一，从而理解树高是怎么长出来的"),
          ("step-machine", "分裂时 split_indx 选择、节点搬移与 MDB_APPEND 快路",
           "让读者看到 APPEND 时 split_indx 取新插入位置且 sepkey 直接取新 key，从而理解顺序导入为什么能省掉一次二分"),
          ("state-diff", "分裂前后父页与左右叶页的节点分布",
           "让读者看到旧页保留左半、新页接右半、父页多一个分支节点，从而理解 COW 下一次分裂会同时脏三页"),
          ("flow-chart", "根分裂与非根分裂的两条路径",
           "让读者看到 mc_top 为零时先建新根并把旧栈整体右移，从而理解根页没有父指针时为什么要特殊处理")]),

        ("mdb_rebalance 与 mdb_page_merge：删除后的再平衡",
         "应用删除键值后，系统按填充率阈值把空页并回兄弟或收缩树高，避免留下半空页",
         [("flow-chart", "mdb_rebalance 先判 FILL_THRESHOLD 再选兄弟合并的分支",
           "让读者看到分支页按 minkeys 为 2、叶页按 25% 填充线判断，从而理解为什么叶子页和分支页的收缩条件不同"),
          ("tree-ops", "mdb_page_merge 把源页节点搬进目标页并让父页少一个分支",
           "让读者看到 mdb_page_touch 先 COW 目标页、再逐节点 mdb_node_add，从而理解合并同样走写时复制"),
          ("state-diff", "删除一个 key 前后目标页、源页与父页的页数变化",
           "让读者看到源页变 loose、父页少一个节点、树可能降一层，从而理解删除不会立刻 truncate 数据文件"),
          ("matrix-grid", "根页/非根页 × 空/非空 的收缩动作格",
           "让读者看到根节点只剩一个分支时直接 collapse、完全空时 md_root 置为无效，从而理解最后一条记录删掉后的收尾")]),

        ("mdb_put / mdb_del：插入、覆盖与 MDB_NOOVERWRITE 的返回值",
         "应用可以用 MDB_NOOVERWRITE 做条件插入、用 mdb_del 删除指定 key 或 DUPSORT 下的一条 data",
         [("flow-chart", "_mdb_cursor_put 在已存在 key 时的覆盖/拒绝/追加重复分支",
           "让读者看到 MDB_CURRENT、MDB_NODUPDATA、MDB_NOOVERWRITE 各自改变哪条分支，从而理解为什么返回码能区分没写和写了同值"),
          ("step-machine", "一次 mdb_put 从定位、touch、node_add 到可能 split 的推进",
           "让读者看到先 mdb_page_search 带 MODIFY 再 touch，最后 update_key 处理分隔键变化，从而理解写路径为何必须持有游标栈"),
          ("state-diff", "覆盖一个 value 前后新旧页与旧页去向",
           "让读者看到 COW 后旧页进 mt_free_pgs、新页进 dirty_list，从而理解覆盖写并不会原地改旧快照"),
          ("trace-path", "MDB_DEL 在 DUPSORT 库里落到 xcursor 再回主游标的路径",
           "让读者看到 mdb_del0 先删子 DB 的一条 data、子库空了才删主 key，从而理解按 data 删除与按 key 删除不是同一条路")]),

        ("MDB_DUPSORT：xcursor 子游标与 sub-page / sub-DB 两种表示",
         "应用可以为同一个 key 存多个 duplicate data，并用 GET_BOTH、NEXT_DUP 等操作逐条定位其中一条",
         [("struct-layout", "F_DUPDATA 与 F_SUBDATA 组合下节点 data 区的两种内容",
           "让读者看到只有 F_DUPDATA 时 data 是 P_SUBP 子页、加上 F_SUBDATA 才是完整子库描述符，从而理解小重复集与大重复集为何走不同表示"),
          ("tree-ops", "主游标与 MDB_xcursor.mx_cursor 的两级下降关系",
           "让读者看到主游标停在叶子 key、xcursor 再在子页或子库里定位 data，从而理解一次 GET_BOTH 为什么要走两棵树"),
          ("trace-path", "mdb_cursor_next 遇到 F_DUPDATA 时先进 xcursor 的推进轨迹",
           "让读者看到 NEXT_DUP 只在子游标里走、子游标结束才回主游标换 key，从而理解重复值遍历不会把同一个 key 吐两遍"),
          ("matrix-grid", "DUPSORT/DUPFIXED/INTEGERDUP 与 P_LEAF2 的合法组合格",
           "让读者看到 DUPFIXED 才用 LEAF2 页、INTEGERDUP 要配排序比较器，从而理解比较函数错配会让重复值顺序错乱")]),
    ]),

    ("D 事务、COW 与并发", [
        ("mdb_txn_begin：读写事务拿到的 txnid 与 reader 槽位",
         "应用可以用一个句柄开启只读或写事务，读事务无锁地取快照、写事务拿全局写锁串行化",
         [("sequence-diagram", "mdb_txn_begin 从选 meta、取 reader 槽到拿写锁的往返",
           "让读者看到读事务只需读 mti_txnid、写事务要锁 me_wmutex 并 txnid 加一，从而理解为什么多读并行、单写串行"),
          ("state-diff", "同一时刻多个读事务与一个写事务的 mt_txnid 差异",
           "让读者看到读事务各自固定一个已提交 txnid、写事务拿到下一个，从而理解读事务看不到未提交修改"),
          ("flow-chart", "RDONLY / 嵌套 / 普通写事务三条初始化分支",
           "让读者看到写事务才分配 dirty_list 与 mt_free_pgs、只读子事务共享父的，从而理解内存开销差异"),
          ("collection-state", "reader 表此刻哪几个槽被 pid/tid 占用、txnid 各是多少",
           "让读者看到槽位按 pid 非零判活、mr_txnid 为特殊值表示未发布，从而理解 mdb_reader_check 清理的是哪类槽")]),

        ("mdb_page_touch：COW 把旧页复制到新页并改父指针",
         "写事务修改一页时不会原地改，而是分配新页复制内容、把父节点的页号改成新值",
         [("step-machine", "mdb_page_touch 的判可写、分配、复制、改父指针五步",
           "让读者看到 IS_MUTABLE 为假就 mdb_page_alloc、旧页号进 mt_free_pgs、父节点 SETPGNO，从而理解 COW 的完整因果链"),
          ("state-diff", "touch 前后同一页号、mp_txnid 与父节点 pgno 的对照",
           "让读者看到新页 mp_txnid 等于 workid、旧页仍留在映射里不变，从而理解旧读事务为何还能安全读"),
          ("graph-relate", "旧页、新页、父页、游标栈与 dirty_list 的指向关系",
           "让读者看到写事务的游标 mc_pg 顶被换成 np、同库其他游标也被 Adjust，从而理解漏调一个游标会读到旧页"),
          ("matrix-grid", "干净页/祖先脏页/spill 页/WRITEMAP 页四种 touch 分支",
           "让读者看到 IS_DIRTY_NW 决定是否 mdb_page_unspill、祖先脏页要再 malloc 一份，从而理解嵌套事务下的页归属")]),

        ("COW 页的 txnid 与 workid：mp_txnid 水位线决定谁可写",
         "读者可以依据页上的 mp_txnid 与事务的 mt_txnid/mt_workid 判断这页是否属于自己的快照、是否可改",
         [("struct-layout", "mp_txnid 低位作为标志位、mt_workid 步长 MDB_PGTXNID_STEP 的位布局",
           "让读者看到非 WRITEMAP 下 workid 比 txnid 高 4 位、低位留给标志，从而理解脏页和已 spill 页怎么区分"),
          ("matrix-grid", "mp_txnid 与 txn.mt_txnid/mt_workid 三种比较判定格",
           "让读者看到 IS_MUTABLE/IS_DIRTY_NW/IS_WRITABLE 分别对应可读、脏、可写，从而理解 COW 的判定不是复制而是比较水位"),
          ("state-diff", "写事务提交后旧页与新页 mp_txnid 的固定化差异",
           "让读者看到 mdb_page_flush 把工作 ID 改成提交 txnid，从而理解下次打开时页为什么不再可写"),
          ("timeline-gantt", "多个读事务、一个写事务与页 txnid 时间线的重叠",
           "让读者看到旧读事务钉在老 txnid、写事务推进水位、新读事务读到新页，从而理解多版本共存不靠锁而是靠水位")]),

        ("写事务提交：freelist_save → page_flush → sync → meta 交替写",
         "应用调 mdb_txn_commit 后，所有改动要么作为一个快照落盘，要么整笔失败不留下半提交",
         [("step-machine", "_mdb_txn_commit 的七个阶段顺序",
           "让读者看到先递归提交子事务、再保存 freelist、刷脏页、sync、写 meta、释放 reader 槽，从而理解中途失败点分别留下什么"),
          ("state-diff", "提交前后 dirty_list、mt_free_pgs、两块 meta 与锁文件 txnid",
           "让读者看到 meta 只在最后一步切换、其余步骤失败都可重试，从而理解提交的顺序就是崩溃安全性的来源"),
          ("sequence-diagram", "提交期间 MDB_env、MDB_txn、meta page 与 sync 的往返",
           "让读者看到 NOSYNC 时跳过 msync、NOMETASYNC 时 meta 走另一个 fd，从而理解持久性选项实际改的是哪一步"),
          ("flow-chart", "空提交、PREPARE、带父事务三种提交路径的分叉",
           "让读者看到只读事务直接 done、PREPARE 停在写 meta 之前，从而理解两阶段提交在 lmdb 里的落点")]),

        ("reader slot 表与 txnid 水位：谁在挡着页复用",
         "长事务不释放时，系统不会把仍被它看到的页交给新写事务复用，从而避免读到被覆盖的数据",
         [("collection-state", "reader slot 表此刻 pid、txnid 与 me_pgoldest 的值",
           "让读者看到 mdb_find_oldest 遍历所有活 reader 取最小 txnid，从而理解单个长时间读事务会拖住整个库的页回收"),
          ("timeline-gantt", "长读事务、写事务与 freelist 复用窗口的时间重叠",
           "让读者看到只有 reader 释放后 oldest 才前移、之前 freeDB 记录不可消费，从而理解磁盘占用为什么跟着慢读者涨"),
          ("space-scale", "被 oldest 卡住的空闲页数与可复用页数的比例",
           "让读者看到 me_pglast 只能推进到 oldest 之前，从而理解映射满并不一定是数据真的满了"),
          ("flow-chart", "mdb_reader_check 判定 stale reader 并清零槽位的分支",
           "让读者看到 pid 已不存在才清槽、清完重新列出还活着的 reader，从而理解进程崩溃留下的槽怎么回收")]),

        ("freelist 与页复用：freeDB 的按事务 IDL 记录",
         "写事务释放的旧页会按 txnid 记进 freeDB，之后的新写事务再按水位把它们取回来用",
         [("array-segments", "freeDB 里一条 key 为 txnid、data 为 MDB_IDL 页号数组的记录布局",
           "让读者看到 IDL 头是计数、后面是降序页号，从而理解 mdb_midl_search 为什么能在列表里二分定位"),
          ("space-scale", "freeDB 页、B+ 树页与未触及页在文件里的占比",
           "让读者看到 freelist 自己也是一棵 B+ 树、页号按事务分批，从而理解统计工具为什么能展开每批页数"),
          ("step-machine", "mdb_freelist_save 把 mt_free_pgs 写成一条记录的推进",
           "让读者看到先删已消费的旧记录、再 Put 本事务 IDL、必要时循环重试，从而理解保存本身也会脏页"),
          ("state-diff", "页从 dirty 到 mt_free_pgs、freeDB、me_pghead 再重新分配的四个状态",
           "让读者看到每步由哪个函数推进、页号始终没离开文件，从而理解复用与截断是两件不同的事")]),

        ("dirty page 列表与 spill：从 1/8 批量刷到 mt_spill_pgs",
         "大事务写了很多页时，系统先把一部分脏页刷回文件并记录到 spill 列表，避免事务内存爆掉",
         [("collection-state", "dirty_list、mt_spill_pgs 与 mt_dirty_room 此刻的内容",
           "让读者看到 dirty_list 是 MDB_ID2L、spill 用 MDB_IDL 且低位标记删除，从而理解两个列表为什么要分开维护"),
          ("step-machine", "mdb_page_spill 选 1/8 脏页、跳过 KEEP 页并落盘的推进",
           "让读者看到 need 至少取上限的八分之一、P_KEEP/P_LOOSE 页跳过、末段从尾往前刷，从而理解 spill 是折中而非全清"),
          ("state-diff", "spill 前后该页的 mp_txnid、dirty_list 与 spill_pgs 变化",
           "让读者看到页数据已落盘但事务仍能看到它、再次写走 mdb_page_unspill，从而理解 spill 不等于提交"),
          ("flow-chart", "嵌套事务里父已 spill 的页不能再被子 spill 的检查",
           "让读者看到沿 mt_parent 链查 spill_pgs、命中就打 P_KEEP，从而理解子事务 abort 为什么不会污染父数据")]),

        ("MDB_TXN_FULL 与 dirty room：一次事务能写多少页",
         "开发者可以预期超大批量写会在事务满时失败而不是无限吃内存，并把批次拆开重试",
         [("space-scale", "MDB_IDL_UM_MAX 上限与一次事务可脏页数的账",
           "让读者看到 mt_dirty_room 从上限递减、spill 只回收八分之一，从而理解错误是在哪一步被触发"),
          ("curve-plot", "批次大小增大时事务成功率与 spill 次数的此消彼长",
           "让读者看到小批次不 spill 但提交次数多、大批次触发 spill 和错误返回，从而理解 mdb_load 为什么选 100"),
          ("flow-chart", "put 前预估需要页数、room 不足时 spill 或返回 TXN_FULL 的分支",
           "让读者看到 nospill 标志直接跳过 spill、估算按树高和 key/data 大小，从而理解为什么估算偏小仍可能失败"),
          ("state-diff", "spill 成功与 TXN_FULL 失败两条路径上 dirty_list 的残留",
           "让读者看到失败后 mt_flags 带 MDB_TXN_ERROR、事务只能 abort，从而理解不能继续复用同一个句柄")]),

        ("MDB_NOTLS：reader 槽位绑事务而不是绑线程",
         "多线程服务可以让一个线程开读事务、另一个线程提交或关闭它，而不必受 TLS 槽位约束",
         [("collection-state", "默认 TLS 模式与 NOTLS 模式下槽位归属的对照",
           "让读者看到默认 pthread_getspecific 取槽、NOTLS 直接挂在 mt_u.reader，从而理解跨线程使用事务时槽位是谁的"),
          ("state-diff", "事务结束前后槽位 mr_pid/mr_txnid 的复位差异",
           "让读者看到结束标志只在 NOTLS 时释放槽、TLS 模式槽位留给同线程复用，从而理解两种模式的清理成本不同"),
          ("timeline-gantt", "NOTLS 下跨线程开启、提交与释放 reader 槽的时序",
           "让读者看到槽位随事务走而不随线程栈走，从而理解线程销毁不会自动清掉未结束事务"),
          ("flow-chart", "槽位状态为已占用时 mdb_txn_renew0 返回 MDB_BAD_RSLOT 的分支",
           "让读者看到 pid 不匹配或 txnid 不是特殊值就拒绝，从而理解 renew 一个未 reset 的事务为什么失败")]),

        ("嵌套事务：workid 递增与子事务提交合并回父事务",
         "应用可以在一个写事务里开子事务，子事务失败只回滚自己、成功才把脏页与空闲页并回父事务",
         [("tree-ops", "父事务与只读/写子事务的 mt_parent/mt_child 链",
           "让读者看到子写事务拿父 last_workid 加步长、只读子事务共享父 dirty_list，从而理解两种子事务的隔离程度不同"),
          ("step-machine", "_mdb_txn_commit 中子事务把 dirty_list、free_pgs、DB 表合并回父的步骤",
           "让读者看到先 append freelist、再合并游标和 mt_dbs、最后把 spill/dirty 交叉去重，从而理解嵌套提交不是直接落盘"),
          ("state-diff", "子事务 abort 与 commit 两条路径上父事务的可见状态",
           "让读者看到 abort 只丢子事务自己的页、commit 才改父的根指针，从而理解回滚的粒度"),
          ("matrix-grid", "父写/子写、父写/子只读、子含孙事务的相容格",
           "让读者看到 HAS_CHILD 会 BLOCKED 掉大多数操作，从而理解为什么父在子活跃时不能自己写")]),
    ]),

    ("E 崩溃安全与运维", [
        ("双 meta page 提交：写 mm_txnid 大的那块、崩溃后选新的",
         "进程或机器崩溃后重新打开，系统自动选 txnid 更大的 meta 页恢复最后一个一致快照",
         [("state-diff", "两块 meta 在连续两次提交中的交替写入位置",
           "让读者看到第 N 次写奇偶对应的那块、另一块保留 N 减一，从而理解任意时刻至少有一块完整可恢复"),
          ("flow-chart", "mdb_env_write_meta 写普通 fd 还是 sync fd 的分支",
           "让读者看到 NOSYNC/NOMETASYNC 改走 me_fd、MS_ASYNC 与 MS_SYNC 又分一层，从而理解持久性标志实际作用点"),
          ("trace-path", "mdb_env_pick_meta 按 mm_txnid 比较选新页的轨迹",
           "让读者看到前一快照标志会反转选择、相等时按索引兜底，从而理解打开时读的是哪一棵树"),
          ("timeline-gantt", "刷数据页、sync、写 meta 三步的时间线与崩溃窗口",
           "让读者看到 meta 写入前崩溃只会丢本次事务、meta 写坏还有另一块，从而理解提交点为什么定义在 meta 切换")]),

        ("mdb_env_set_mapsize 与 MDB_MAP_FULL：预留地址空间的上限",
         "运维可以在打开前调大 mapsize，让数据库在地址空间内继续增长而不必搬文件",
         [("space-scale", "mapsize、me_maxpg 与当前 mm_last_pg 三段空间账",
           "让读者看到 me_maxpg 等于 mapsize 除以 psize、分配越过就报 MAP_FULL，从而理解磁盘还有空间不等于还能写"),
          ("curve-plot", "mapsize 增大时可用页数与页表映射开销的变化",
           "让读者看到预留越大可写越久、但映射初始化成本上升，从而理解默认值为什么偏保守"),
          ("state-diff", "调大 mapsize 前后 me_mapsize、mm_mapsize 与 meta 的持久化时机",
           "让读者看到增大值要等下一次 mdb_env_write_meta 才写进 meta，从而理解崩溃后配置可能回到旧值"),
          ("flow-chart", "mdb_page_alloc 越过 me_maxpg 时返回 MAP_FULL 的出口",
           "让读者看到分配路径只有这一处硬上限、freeDB 先被扫完才走到它，从而理解该错误如何排查")]),

        ("mdb_env_sync：把映射页刷到磁盘的时机",
         "应用可以在检查点或批量加载后显式调用 mdb_env_sync，把已写页立即持久化",
         [("cache-hierarchy", "mmap 脏页、OS 页缓存与磁盘文件之间的三层",
           "让读者看到 msync 只覆盖从零到 numpgs 乘 psize 的范围，从而理解未提交页不会被这次调用写出"),
          ("flow-chart", "force、NOSYNC、MAPASYNC 与 WRITEMAP 四种条件下的 flush 分支",
           "让读者看到 NOSYNC 被 force 覆盖、MAPASYNC 用 MS_ASYNC，从而理解显式 sync 什么时候真的同步"),
          ("state-diff", "sync 前后 OS 页缓存与磁盘文件的差异",
           "让读者看到映射里数据早已改过、只有 sync 才落盘，从而理解零拷贝写与持久性的分离"),
          ("sequence-diagram", "mdb_txn_commit 调用 mdb_env_sync0 的往返",
           "让读者看到非 NOSYNC 提交会顺带 sync、RDONLY 环境直接跳过，从而理解何时还需要手工调用")]),

        ("mdb_stat / mdb_env_info：页数、树深与条目数的观测面",
         "运维可以用 mdb_stat 看到分支页/叶子页/溢出页数、树高与条目数，用 mdb_env_info 看到映射与 reader 情况",
         [("struct-layout", "MDB_stat 与 MDB_envinfo 两组字段的来源",
           "让读者看到 ms_ 前缀来自 MDB_db、me_ 前缀来自 MDB_meta 与环境，从而理解哪些是快照统计、哪些是实时配置"),
          ("tree-ops", "md_depth、md_branch_pages、md_leaf_pages 与树形状的关系",
           "让读者看到树高和页数直接存在 meta 的 MDB_db 里、不用遍历整棵树，从而理解统计为什么是常数时间"),
          ("collection-state", "mdb_stat 展示的 reader 槽位与 freelist 批次",
           "让读者看到相关开关列槽并展开每条 freeDB 记录，从而理解运维怎么定位卡住的旧读者"),
          ("flow-chart", "mdb_stat.c 先只读 env 再开只读 txn 的阶段划分",
           "让读者看到 env 级信息不需要 txn、库级统计要开 RDONLY 事务，从而理解哪些统计能看到一致性视图")]),

        ("mdb_dump / mdb_load：文本格式的导出与批量导入",
         "运维可以把一个库导成带 HEADER 的文本、再导入到另一个库，包括子库与 DUPSORT 标志",
         [("graph-relate", "mdb_dump 的 HEADER 元数据与 DATA 记录之间的关系",
           "让读者看到 VERSION/format/mapsize/flags 先写、记录按游标顺序后写，从而理解导入端为什么能重建同样的库"),
          ("step-machine", "mdb_load 读一行 key、一行 data、批量 commit 的推进",
           "让读者看到每 100 条提交一次并在全库模式翻页到下一个子库，从而理解导入失败会丢多少"),
          ("state-diff", "DUPSORT 标志在导出头与导入 mdb_dbi_open 参数上的对应",
           "让读者看到 duplicates 开关会变成 MDB_DUPSORT，从而理解标志不一致时数据为何看起来少了一列"),
          ("trace-path", "mdb_dump 按 txnid 增量导出时按 mp_txnid 过滤页的轨迹",
           "让读者看到 mdb_env_incr_dumpfd 逐个 meta/page 比 txnid，从而理解增量导出为什么只覆盖变化页")]),

        ("mdb_env_copy / mdb_env_copyfd2：在线一致性快照",
         "运维可以在不停止写入的情况下复制出一个可用的数据库快照，用于备份或迁移",
         [("cache-hierarchy", "拷贝线程读取 mmap 页与写入目标 fd 的层级",
           "让读者看到 copy 用只读事务固定快照、按页读到用户缓冲再 write，从而理解源库继续写不影响这份副本"),
          ("sequence-diagram", "mdb_env_copyfd1 起线程、开只读事务、逐页写的往返",
           "让读者看到子线程自己开 txn 而不是共享调用方事务，从而理解长拷贝不会阻塞 writer"),
          ("state-diff", "拷贝过程中源库又提交后副本与源库的 txnid 差异",
           "让读者看到副本停在开始那一刻的 meta，从而理解恢复时得到的是时间点快照"),
          ("flow-chart", "copy2 选择 copythr/copyfd0/copyfd1 的分支",
           "让读者看到平台与 RDONLY 决定走哪条实现，从而理解某些环境下拷贝为什么是单线程")]),

        ("midl.c 的 IDL/ID2L：页号集合的容器",
         "读者可以理解 freelist、dirty_list、spill_pgs 共用的底层有序数组为什么都是同一套操作",
         [("array-segments", "MDB_IDL 头计数与后续页号数组的布局",
           "让读者看到 ids 首元素是长度、后面是升序页号，从而理解 mdb_midl_search 的二分边界"),
          ("trace-path", "mdb_midl_search 在列表里二分定位一个页号的轨迹",
           "让读者看到未命中返回第一个更大的位置，从而理解插入时如何保持有序"),
          ("state-diff", "mdb_midl_xmerge 合并前后两个 IDL 的元素变化",
           "让读者看到源列表被并入目标且去重，从而理解 freeDB 多批记录能合成一份 me_pghead"),
          ("collection-state", "MDB_ID2L 同时存 mid 与 mptr 的双数组状态",
           "让读者看到脏页列表既记页号又记内存指针，从而理解 mdb_page_get 为什么能从 dirty_list 直接返回新页")]),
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
        print(f"  {name:<20}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
