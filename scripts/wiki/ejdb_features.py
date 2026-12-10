# -*- coding: utf-8 -*-
"""ejdb 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。ejdb 不是分布式 KV、不是纯内存
索引、也不是向量引擎，而是一个嵌入式 JSON 文档库：文档以 binn 紧凑格式
落在 IOWOW 提供的 iwkv 键有序存储里，集合与索引各自占一个逻辑库，元数据
以 `c.<dbid>` / `i.<coldbid>.<idxdbid>` 存在 metadb；查询用 JQL 四段管道，
索引选择靠 `_jbi_collect_indexes` 的启发式打分，唯一索引与非唯一复合键索引
走两套扫描器，结果可由内存收集器或溢出临时文件排序后交给 visitor。卡点集中在
元数据键格式、put 的 handler 钩子与索引回滚、三种 ikey 构造、prematched 短路、
skip/limit/step 协议、双层读写锁与 WAL 拦截器上。

源码锚点（实测自 D:\\opensource-repos\\document\\ejdb，iwnet 为网络依赖未计入）：
  src/ejdb2.c              2,081 行 —— 打开/集合/put/索引/查询/exit 全链路
  src/ejdb2_internal.h       566 行 —— jbcoll / jbidx / jbexec / jbmidx / jbssc
  src/ejdb2.h.in             747 行 —— 公开选项、索引模式位、错误码模板
  src/jql/jql.c            2,037 行 —— 匹配、apply、投影、占位符
  src/jql/jqp.h              313 行 —— JQL AST 与查询模式位
  src/jbi/jbi_selection.c    465 行 —— 索引候选收集与打分
  src/jbi/jbi_util.c         299 行 —— 三种 ikey 构造与索引键比较
  src/jbi/jbi_uniq_scanner.c 233 行 —— 唯一索引扫描
  src/jbi/jbi_dup_scanner.c  290 行 —— 非唯一复合键扫描
  src/jbi/jbi_sorter_consumer.c 323 行 —— 排序收集与溢出文件
  src/jbi/jbi_consumer.c     133 行 —— 普通结果与 apply/del
  src/jbr/jbr.c            1,163 行 —— HTTP/WebSocket 路由与分块流
  src/jbs/jbs.c             190 行 —— 独立服务进程与参数解析
   以上为核心文件；全仓 59 个源码文件 / 30,723 行，repo_scale 判为 T1-小档。
   README 引用的查询语法文件 `jqp.leg` 未随本仓发布，阶段 B 源码落点应以公开的 `jqp.h` + `jql.c` 为准。

**与同域前序项目的对照**：
  - leveldb 的 WAL 先行 + memtable + 分层文件 + 跨层归并 + 版本元数据链不是
    这里的模型：ejdb 的持久化直接委托 iwkv 的键有序库，自己只管「一本集合
    一个库、一条索引一个库」，没有跨层归并，也没有版本链。
  - lmdb 的 COW 页、freelist、读事务快照不是这里的模型：ejdb 在文档层用
    `jbl` 视图借用 iwkv 取出的缓冲区，靠 pthread_rwlock 控制并发，靠
    `iwkv_puth` 的 before/after 钩子维护索引一致性。
  - vectorchord 的向量索引与 pg 扩展机制完全不涉及；ejdb 只有字符串/整数/
    浮点三种标量索引，且只能为具体 JSON 路径建。
  - 可复用的只有图的形状：键有序游标 ≈ 前序项目的树节点下切（tree-ops），
    binn 二进制布局 ≈ 定长记录布局（struct-layout），WAL 拦截器 ≈ 写前 hook
    的时序（sequence-diagram）。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "单文件嵌入式引擎与 ejdb_open 生命周期",
    "metadb / nrecdb 与 c. / i. 元数据键",
    "binn 紧凑文档与 jbl 借用视图",
    "put 的 handler 钩子与索引联动",
    "patch / apply 的 JSON patch 合并",
    "ejdb_ensure_index 的模式位校验",
    "三种 ikey 构造与类型强制转换",
    "唯一索引冲突与回滚补偿",
    "jqp 语法树与 JQL 四段管道",
    "投影的 include / exclude / join 标记",
    "jbi_selection 的候选收集与选择",
    "唯一索引扫描器的 EQ / IN / 范围路径",
    "非唯一复合键扫描与重复 id 去重",
    "jbi_consumer 的 skip / limit / step 协议",
    "双层读写锁与 WAL 锁拦截器",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 打开、文件与集合元数据", [
        ("单文件嵌入式引擎与 ejdb_open 生命周期",
         "应用只传一个文件路径就能打开数据库；同一进程内多集合共用一个文件，关闭时统一释放 iwkv 与服务器",
         [("arch-layers", "应用、ejdb 句柄、iwkv 与集合库的四层依赖",
           "让读者看到 ejdb 句柄只持有 iwkv 与 metadb、集合库按 dbid 挂在下面，从而理解为什么一个文件能容纳多个集合而不互相污染"),
           ("step-machine", "ejdb_open 从参数补齐到标记 open 的推进",
           "让读者看到先补 sort_buffer_sz / document_buffer_sz 默认值、再 iwkv_open、最后 _jb_db_meta_load 才置 open，从而理解打开失败时资源为何能整体回收"),
           ("struct-layout", "ejdb_opts 中 kv、http 与三个调优字段的排布",
           "让读者看到 no_wal 与 http 段独立存在、两个 buffer 各有下限，从而理解嵌入式调用与独立服务进程为何能共用同一套选项"),
           ("state-diff", "打开成功与失败两条路径上的句柄状态",
           "让读者看到失败走 _jb_db_release 释放 iwhmap / iwkv / rwlock，从而理解复用同一个 ejdb_open 不会留下半初始化的句柄")]),

        ("metadb / nrecdb 与 c. / i. 元数据键",
         "运维 inspect 文件时，能凭键前缀区分集合元数据与索引元数据；每个逻辑库的记录数单独计量",
         [("struct-layout", "METADB_ID / NUMRECSDB_ID 与 c. / i. 前缀的键格式",
           "让读者看到 METADB_ID 为 1、NUMRECSDB_ID 为 2，且 nrecdb 的键是网络序 dbid、值是 IWKV_VAL_INCREMENT 增量，从而理解记录计数为什么按库号而不是按集合名查找"),
           ("array-segments", "i.<coldbid>.<idxdbid> 键的三段切分",
           "让读者看到 coldid 与 idxdbid 用点号拼进一段缓冲区，读取时用 i.<coldbid>. 前缀在 metadb 上按 GE 定位，从而理解一个集合下多个索引为什么不会撞元数据键"),
           ("collection-state", "_jb_db_meta_load 扫描 metadb 时的游标状态",
           "让读者看到只处理以 c. 开头的键、i. 键整条跳过，从而理解加载阶段为什么不会把索引元数据误当成集合"),
           ("graph-relate", "集合库、索引库、nrecdb 三条计数记录的指向",
           "让读者看到 _jb_meta_nrecs_update 同时写集合与索引的计数，从而理解删除文档时两边计数能一起收敛")]),

        ("集合按名创建、索引加载与 iwhmap 缓存",
         "应用第一次写入某个集合名时自动建库；打开时索引元数据从 metadb 恢复，之后同名访问走内存哈希表",
         [("flow-chart", "_jb_coll_acquire_keeplock2 的命中与新建分叉",
           "让读者看到先持读锁查 iwhmap、未命中才放锁升级写锁并二次检查，从而理解两个线程并发建同一集合不会得到两个库"),
           ("sequence-diagram", "建集合时 jbl 元数据与 metadb 的往返",
           "让读者看到先 iwkv_new_db、再写 name/id 到 c.<dbid> 并带 IWKV_SYNC，从而理解崩溃后集合定义仍在文件里"),
           ("state-diff", "新建成功与中途失败时的 jbcoll 所有权",
           "让读者看到失败分支删除刚写的元数据键并销毁 cdb，从而理解半建集合不会留在缓存里")]),

        ("集合删除与逻辑库销毁",
         "应用显式删集合时，集合库与它下面所有索引库一起消失，元数据也同步清掉",
         [("graph-relate", "集合、索引链与元数据键的删除顺序",
           "让读者看到先删 c. 键、再逐条删 i. 键、最后 iwkv_db_destroy，从而理解删集合不会留下孤儿索引库"),
           ("collection-state", "删除前后 iwhmap 中集合条目的变化",
           "让读者看到 jbc->idx 链先逐个 iwkv_db_destroy 再 iwhmap_remove，从而理解后续同名写入会重新建库而不是复用旧句柄"),
           ("flow-chart", "只读打开时的删除拒绝分支",
           "让读者看到 oflags 带 IWKV_RDONLY 就直接返回 IW_ERROR_READONLY，从而理解只读副本不会因为 API 调用改动文件")]),

        ("集合重命名与元数据指针",
         "应用可以给集合改名，集合内部 dbid 与索引不变，只更新对外的名字",
         [("step-machine", "新建 nmeta、写盘、改哈希表的推进",
           "让读者看到先构造新 name + 旧 id 的 jbl、再 IWKV_SYNC 写盘、最后 iwhmap_rename，从而理解中途失败时磁盘与内存仍指向旧名"),
           ("struct-layout", "集合元数据里 name 指针与 jbcoll 的关系",
           "让读者看到 jbc->name 直接指向 nmeta 文档内存、旧 meta 随后销毁，从而理解改名后不能再持有旧 name 指针"),
           ("state-diff", "改名前后 metadb 中同一 dbid 的值",
           "让读者看到键仍是 c.<dbid> 而值里 name 变了，从而理解索引库完全不需要跟着改名")]),

        ("只读打开、文件锁与 WAL 开关",
         "独立服务进程可以拒绝等待锁、默认关 WAL，嵌入式 API 则默认开 WAL",
         [("matrix-grid", "trylock × no_wal × 读写模式的启动组合",
           "让读者看到 jbs 默认 no_wal=true 而 ejdb_opts 默认 false，从而理解同一份代码在服务端与嵌入式下持久化强度不同"),
           ("sequence-diagram", "参数解析到 kvopts.oflags 的传递",
           "让读者看到 -T 设置 file_lock_fail_fast、-w 才把 no_wal 翻回 false，从而理解命令行选项怎样落到 iwkv"),
           ("curve-plot", "WAL 开关与写入延迟、崩溃恢复代价的取舍",
           "让读者看到关掉 WAL 省一次顺序写但恢复窗口变大，从而理解默认值的差异是场景差异而不是 bug")]),
    ]),

    ("B 文档存储与 JSON 表示", [
        ("binn 紧凑文档与 jbl 借用视图",
         "应用把 JSON 交给 put 后，文件里存的是 binn 二进制；读回来时默认只建视图不复制",
         [("struct-layout", "binn 根头与后随键值段的布局",
           "让读者看到 jbl 直接包装 binn 缓冲区、jbl_type 只读根头，从而理解点查为什么不必先反序列化整篇文档"),
           ("layer-graph", "JSON 文本、binn 缓冲、jbl 视图与 jbl_node 树四层",
           "让读者看到视图与树是同一份数据的两种形态，从而理解什么时候会触发 jbl_to_node 的分配"),
           ("state-diff", "get 前后 iwkv_val 所有权的变化",
           "让读者看到 val.data 被挂到 bn.user_data 后本地指针清零，从而理解释放 jbl 时缓冲区只会被释放一次"),
           ("trace-path", "一次 get 从主键到借用视图的路径",
           "让读者看到 iwkv_get 取出 val、jbl_create_from_buf 建视图、on_destroy 接管释放，从而理解读路径没有整篇拷贝")]),

        ("jbl_node 树与延迟转换",
         "只有查询带 apply 或投影时，文档才会转成内存节点树；普通匹配直接在 binn 上遍历",
         [("tree-ops", "binn 深度优先遍历访问到 jbl_node 的路径",
           "让读者看到 _jql_binn_visit 用 binn_iter 逐层下切并把数组下标当键，从而理解路径表达式为什么能同时匹配对象键与数组位"),
           ("state-diff", "纯匹配与带 apply 两条路径上的 doc.node",
           "让读者看到只有 aux->apply / projection 存在时才 jbl_to_node，从而理解只读查询为什么省掉树构建"),
           ("graph-relate", "jbl、jbl_node、iwpool 与 proj 缓存的关系",
           "让读者看到节点树挂在请求 pool 上、投影 join 另用缓存池，从而理解两条生命周期不会互相误释放")]),

        ("put 的 handler 钩子与索引联动",
         "一次 put 同时更新文档库与该集合所有索引；中途某条索引失败会把已经做的改动撤掉",
         [("sequence-diagram", "iwkv_puth 前后回调与索引链的往返",
           "让读者看到 _jb_put_handler 先记下 oldval、_jb_put_handler_after 再遍历 jbc->idx，从而理解为什么索引维护要放在写之后"),
           ("step-machine", "从序列化到索引提交再计数的推进",
           "让读者看到 _jb_jbl_serialize_alloc 后交给 puth、成功后才 _jb_meta_nrecs_update，从而理解计数只在整条链成功时前进"),
           ("flow-chart", "新记录插入失败时的补偿分支",
           "让读者看到按 fail_idx 之前的索引逐条 _jb_idx_record_remove 再删文档键，从而理解唯一索引冲突不会留下半条记录"),
           ("state-diff", "覆盖写前后 oldval 与索引项的变化",
           "让读者看到 oldval 非空时会先构造成 jblprev 再逐索引删旧键，从而理解覆盖不会累积陈旧索引项")]),

        ("id_seq 自增主键与显式 id",
         "应用可以先取 id 再插入，也可以让引擎分配；显式给更大 id 会把自增水位一起推高",
         [("step-machine", "_jb_put_new_lw 取号、写库、推进水位",
           "让读者看到 oid = jbc->id_seq + 1 且只有 puth 成功后才写回 id_seq，从而理解失败分配不会留下空洞水位"),
           ("state-diff", "显式 put 大 id 前后 id_seq 的变化",
           "让读者看到 ejdb_put 在 jbc->id_seq < id 时推进水位，从而理解随后 put_new 不会撞上已用的 id"),
           ("curve-plot", "自增 id 与全表扫描返回顺序的关系",
           "让读者看到集合游标默认从 AFTER_LAST 往回走，从而理解按插入时间倒序是物理布局的结果")]),

        ("get 的视图所有权移交",
         "点查返回的文档借用取出的缓冲区，调用方按约定销毁，不会出现双重释放",
         [("graph-relate", "iwkv_val、binn、jbl 三者所有权交接",
           "让读者看到 bn.user_data 与 on_destroy 一起接管 val.data，从而理解调用方只需 jbl_destroy"),
           ("array-segments", "从 val.data 到 binn 负载的偏移切分",
           "让读者看到 jbl_create_from_buf 只解析根头、负载仍在原缓冲，从而理解大文档点查不产生整篇副本"),
           ("flow-chart", "未找到与找到两条出口的清理分支",
           "让读者看到失败时 iwkv_val_dispose、成功时 val.data 清零，从而理解两条出口的释放责任清晰")]),

        ("patch / apply 的 JSON patch 合并",
         "应用可以只提交要改的字段；merge patch 与 JSON patch 数组都走同一套节点合并",
         [("step-machine", "_jb_patch 从取原文到写回的推进",
           "让读者看到先 iwkv_get、jbl_to_node、jbn_patch_auto、jbl_fill_from_node 再 _jb_put_impl，从而理解为什么 patch 不是原地改字节"),
           ("graph-relate", "补丁树与原文树的节点替换关系",
           "让读者看到 jbn_clone 让每条文档拿到独立补丁树、jbn_patch_auto 挂接节点，从而理解共享补丁不会被一次应用破坏"),
           ("matrix-grid", "对象 patch 与数组 patch 的合法输入格",
           "让读者看到 patchjson 解析成对象或数组、upsert 时只接受对象，从而理解误传标量会被 EJDB_ERROR_PATCH_JSON_NOT_OBJECT 拒绝"),
           ("state-diff", "patch 前后根节点类型与内容",
           "让读者看到 root 最终必须是 OBJECT 或 ARRAY，从而理解空文档不会被 patch 变成裸标量")]),

        ("upsert 零命中插入与 count 聚合",
         "查询没匹配到文档时可以插入一条；只要 count 选项，就只回计数不回文档体",
         [("flow-chart", "ux->cnt 为零时的 upsert 分支",
           "让读者看到只有 jql_has_apply_upsert 且 cnt==0 才走 _jb_exec_upsert_lw，从而理解命中更新与未命中插入共用一次扫描"),
           ("step-machine", "插入后 visitor 与计数的推进",
           "让读者看到非聚合模式还会对插入文档跑一次 visitor 并 ++ux->cnt，从而理解 count 查询不会多传 JSON"),
           ("matrix-grid", "count × apply × visitor 的组合效果",
           "让读者看到 JQP_QRY_AGGREGATE 时跳过 visitor，从而理解为什么 update 可以借 ejdb_count 实现")]),
    ]),

    ("C 索引定义与键构造", [
        ("ejdb_ensure_index 的模式位校验",
         "应用给某个 JSON 路径声明唯一/字符串/整数/浮点索引；非法组合在建索引时就被拒绝",
         [("struct-layout", "ejdb_idx_mode_t 位图与四种合法组合",
           "让读者看到 UNIQUE 为 0x01、STR/I64/F64 分别为 0x04/0x08/0x10，从而理解为什么唯一位可以与类型位叠加"),
           ("flow-chart", "mode 与类型位掩码的校验出口",
           "让读者看到 switch 只允许三选一、否则 EJDB_ERROR_INVALID_INDEX_MODE，从而理解同时指定 STR 与 I64 不会建出歧义索引"),
           ("state-diff", "重复建索引且唯一位不同时的报错",
           "让读者看到路径与类型相同但 mode 不同会返回 EJDB_ERROR_MISMATCHED_INDEX_UNIQUENESS_MODE，从而理解唯一性不能悄悄改")]),

        ("索引 KV 的 VNUM64 / REALNUM / COMPOUND 标志",
         "不同索引类型落到不同键编码的 iwkv 逻辑库，非唯一索引允许一个键对应多条文档引用",
         [("matrix-grid", "索引模式到 idbf 标志的映射格",
           "让读者看到 I64 映到 IWDB_VNUM64_KEYS、F64 映到 IWDB_REALNUM_KEYS、非唯一再叠 IWDB_COMPOUND_KEYS，从而理解建库参数不是随便填的"),
           ("arch-layers", "jbidx 与 iwkv 逻辑库的依赖方向",
           "让读者看到 jbidx 只持有 idbf 与 idb、不关心文档编码，从而理解索引层可以独立于文档层演进"),
           ("collection-state", "一个集合索引链表里的多个 idb",
           "让读者看到新索引挂到 jbc->idx 链头，从而理解匹配阶段为什么要遍历整条链找候选")]),

        ("三种 ikey 构造与类型强制转换",
         "写文档、写查询值、写投影节点走三个不同的 ikey 构造函数，但产出同一种有序键",
         [("struct-layout", "STR / I64 / F64 三种 ikey 的字节布局",
           "让读者看到 STR 直接借用字符串内存、I64 写 8 字节整数、F64 经 iwjson_ftoa 变文本，从而理解索引序就是键字节序"),
           ("matrix-grid", "输入类型与索引类型的值转换格",
           "让读者看到字符串索引遇到 I64/BOOL/F64 会转成文本，从而理解 /[age = \"28\"] 能命中数值 28"),
           ("flow-chart", "节点值不可索引时的空键出口",
           "让读者看到 OBJECT/NULL 等情况把 ikey.size 置零，从而理解跳过索引不等于跳过查询匹配"),
           ("trace-path", "同一数值从文档与从查询到 ikey 的两条路径",
           "让读者看到 jbi_jbl_fill_ikey 与 jbi_jqval_fill_ikey 复用同样的转换规则，从而理解写入与查询能落在同一键上")]),

        ("数组多值索引与 compound 复合键",
         "给 tags 这类数组建索引后，每个元素都会产出一个指向同一文档的索引项",
         [("tree-ops", "数组节点展开成多条 ikey 的路径",
           "让读者看到 _jb_idx_record_add 用 jbl_to_node 后遍历 child，从而理解一次写入为什么会产生多条索引项"),
           ("struct-layout", "ikey 前缀加 compound 后缀的复合键",
           "让读者看到 key.compound = id 被写进键尾部，从而理解一个文档 id 为什么能作为键的一部分参与排序"),
           ("collection-state", "同一 id 在索引库里的多条记录",
           "让读者看到每条数组元素各自 iwkv_put 且 IWKV_NO_OVERWRITE，从而理解重复值不会把前一条索引覆盖掉")]),

        ("唯一索引冲突与回滚补偿",
         "声明唯一的路径重复时写入直接失败，并且不会留下已经插入的索引项",
         [("flow-chart", "KEY_EXISTS 到唯一性错误的分叉",
           "让读者看到非 compound 分支把 IWKV_ERROR_KEY_EXISTS 翻成 EJDB_ERROR_UNIQUE_INDEX_CONSTRAINT_VIOLATED，从而理解错误码为什么对应用可见"),
           ("step-machine", "多索引写入途中失败时的回滚推进",
           "让读者看到 fail_idx 之前的索引逐条移除、再 iwkv_del 文档键，从而理解事务边界落在 puth 的 after 回调里"),
           ("state-diff", "冲突前后索引库与集合库的记录数",
           "让读者看到 delta 只在成功 put 时累加并写回 nrecdb，从而理解失败不会让计数虚高"),
           ("trace-path", "重复值从 jbl 到冲突键的轨迹",
           "让读者看到 IW_SETVNUMBUF64 把 id 编成值、键只由字段值决定，从而理解冲突判定与文档 id 无关")]),

        ("索引删除与元数据清理",
         "应用可以撤掉一个索引；索引库、元数据和记录计数一起回收",
         [("step-machine", "匹配索引、删元数据、销毁库的推进",
           "让读者看到先 jbl_ptr_cmp 找链节点、再删 i. 键、_jb_meta_nrecs_removedb、iwkv_db_destroy，从而理解撤索引没有残留"),
           ("graph-relate", "索引链摘除与 jbcoll 的关系",
           "让读者看到 prev->next 改写后 _jb_idx_release，从而理解后续查询不会再把已删索引当候选"),
           ("state-diff", "撤索引前后 jbidx 链的形态",
           "让读者看到只剩 UNIQUE 位不同的索引也会被识别为同一条，从而理解重复声明不会造成双索引")]),
    ]),

    ("D JQL 查询语言", [
        ("jqp 语法树与 JQL 四段管道",
         "一条查询串按顺序写过滤、修改、投影、选项四段；解析器把它变成可复用的 AST",
         [("arch-layers", "查询文本、jqp_aux、AST 与执行上下文的分层",
           "让读者看到 jql_create2 用 iwpool 装下 aux / q / 节点，从而理解一条查询的所有内存能整体释放"),
           ("array-segments", "四段管道在查询串中的切分",
           "让读者看到 FILTER 后面依次可接 apply/upsert/del、投影、选项，从而理解 | asc /age limit 2 必须写在同一段"),
           ("flow-chart", "集合名来自参数还是第一个 @ 锚点的分叉",
           "让读者看到 coll 为空才读 first_anchor、仍为空返回 JQL_ERROR_NO_COLLECTION，从而理解 HTTP 查询必须自带锚点"),
           ("struct-layout", "jqp_unit 联合体覆盖的节点类型",
           "让读者看到 query / filter / expr / string / projection 共用一个联合体，从而理解 AST 节点能按 type 安全分派")]),

        ("占位符绑定与引用计数",
         "应用可以在查询里写 :name，再用 API 绑定值；同一占位符复用多次也只释放一次",
         [("collection-state", "start_placeholder 链与 jqval 引用计数",
           "让读者看到每个 jqp_string 的 opaque 挂 jqval、refs 随绑定变化，从而理解重复绑定不会泄漏旧值"),
           ("sequence-diagram", "set_i64 / set_regexp 到匹配时的取值往返",
           "让读者看到绑定只存借用指针或带 freefn 的所有权，从而理解调用方何时必须保活字符串"),
           ("state-diff", "jql_reset 前后占位符与匹配缓存状态",
           "让读者看到 reset_placeholders 为真才销毁 jqval、expr->prematched 单独控制，从而理解同一查询能换参数重跑")]),

        ("`*` `**` 路径节点与深度遍历",
         "应用可以只匹配一层字段名，也可以跨任意深度找值；数组下标同时也能被路径命中",
         [("tree-ops", "NODE_ANY 与 NODE_ANYS 在 binn 树上的推进",
           "让读者看到 _jql_match_node_anys 用 start/end 与 last_lvl 控制吃入层数，从而理解 /* 与 /** 的差别是层数不是语法糖"),
           ("trace-path", "数组下标替代键名的轨迹",
           "让读者看到 _jql_binn_visit 在无 key 时用 iwitoa(idx) 交给 visitor，从而理解 /pets/0/name 能落到数组元素"),
           ("matrix-grid", "路径节点与可索引性的对照格",
           "让读者看到含 * / ** 的 filter 会被 _jbi_is_solid_node_expression 判为不可索引，从而理解改用具体路径能走索引")]),

        ("表达式算子与动态类型转换",
         "比较符按文档值在左、查询值在右解释；数字与字符串互转，对象与标量不相等",
         [("matrix-grid", "左右值类型的比较结果矩阵",
           "让读者看到 true = 1、null = 空串而对象对标量返回 UNMATCHED，从而理解混用类型为什么容易踩坑"),
           ("flow-chart", "eq / in / ni / re / 前缀算子的分派",
           "让读者看到 _jql_match_in 与 _jql_match_ni 分别遍历节点和 binn 列表，从而理解两者不能互换"),
           ("curve-plot", "精确匹配与前缀匹配的索引可用性",
           "让读者看到 JQP_OP_EQ 权重高于 JQP_OP_PREFIX，从而理解 explain 里为什么优先选等值索引")]),

        ("and / or / not 与 provisional 状态",
         "否定条件不会在第一个命中处短路；同一对象后面出现的字段仍可能推翻前面的临时匹配",
         [("step-machine", "MFCTX 从 provisional 到 matched 的推进",
           "让读者看到离开当前对象层级时才把 provisional 固化，从而理解 [age != 28] 需要字段存在才有意义"),
           ("state-diff", "含否定与不含否定两种查询的短路差异",
           "让读者看到 q->has_negation 为真时 _jql_match_visitor 不提前 TERMINATE，从而理解否定为什么更贵"),
           ("graph-relate", "expr->state、prematched 与 filter 缓存的指向",
           "让读者看到 state 为 -1 表示该节点已判假、prematched 表示索引已证明命中，从而理解扫描器何时能跳过复核")]),

        ("apply / upsert / del 的修改段",
         "查询可以在匹配后改文档或删文档；补丁树逐文档克隆，避免一次修改污染后续文档",
         [("step-machine", "从匹配到 apply 再写回的推进",
           "让读者看到 jbi_consumer 先 jbl_to_node、再 jql_apply、最后 jb_cursor_set 或 jb_put，从而理解游标场景省掉一次主键查找"),
           ("graph-relate", "共享补丁树与每文档副本的关系",
           "让读者看到 jbn_clone 在 pool 里造副本，从而理解一条查询批量更新不会把补丁节点挂到多棵树"),
           ("flow-chart", "del、apply 与普通读三条出口",
           "让读者看到 JQP_QRY_APPLY_DEL 走 jb_cursor_del / jb_del 而 apply 走写回，从而理解三种模式共用同一 consumer"),
           ("state-diff", "apply 前后文档与索引的一致性",
           "让读者看到写回仍经 jb_put 的 handler，从而理解修改字段也会同步维护索引")]),

        ("投影的 include / exclude / join 标记",
         "应用只取需要的字段，或把引用字段换成另一个集合的文档；缺失路径返回空对象",
         [("tree-ops", "两遍访问标记保留节点的路径",
           "让读者看到第一遍 _jql_proj_visitor 打 PROJ_MARK_KEEP、第二遍 keep visitor 删未标记节点，从而理解 why 排除与包含能叠加"),
           ("graph-relate", "投影引用、集合解析器与缓存的指向",
           "让读者看到 JQP_STR_PROJOIN 命中后走 jb_collection_join_resolver、结果进 iwhmap 缓存，从而理解同 id 引用不会重复取库"),
           ("matrix-grid", "纯投影、带 join、全排除三种结果形态",
           "让读者看到 has_exclude_all_projection 时保留原容器类型，从而理解 all - /pets 得到 {} 而不是空结果"),
           ("state-diff", "未解析 join 在两种投影写法下的差异",
           "让读者看到直接写 /artist<artists 保留原引用、写进字段集则丢字段，从而理解 join 失败不是查询错误")]),
    ]),

    ("E 索引选择与扫描", [
        ("jbi_selection 的候选收集与选择",
         "一条查询只用一个索引；匹配路径与算式的候选先收齐、打分，再挑一个写进 jbmidx",
         [("step-machine", "从候选收集到写入 ctx->midx 的推进",
           "让读者看到 _jbi_collect_indexes 填 fctx、qsort 后 memcpy，从而理解最终只保留 fctx[0]"),
           ("collection-state", "fctx[JB_SOLID_EXPRNUM] 里的候选槽",
           "让读者看到上限 127 且遇到 OR / 否定直接放弃收集，从而理解为什么顶层 or 查询不会走索引"),
           ("flow-chart", "无候选时的全表与 orderby 兜底分叉",
           "让读者看到 snp 为零且 ctx->sorting 为真时才试 _jbi_select_index_for_orderby，从而理解排序可以成为第二条选索引理由"),
           ("graph-relate", "jbidx、jqp_expr 与 jbmidx 的绑定",
           "让读者看到 jbmidx 同时持有 idx / filter / expr1 / expr2 / cursor 操作，从而理解扫描器拿到它就能独立执行")]),

        ("操作符权重与 IN 数组阈值",
         "候选索引按算子优先级排序；IN 列表太大或集合太小时放弃索引改全扫",
         [("struct-layout", "_jbi_idx_expr_op_weight 的权重表",
           "让读者看到 EQ 10、IN 9、orderby 8、PREFIX 6、LT 5，从而理解为什么等值条件总压过范围条件"),
           ("curve-plot", "IN 数组长度与索引收益的交叉点",
           "让读者看到超过 500 或索引记录数小于数组长度乘 200 就跳过，从而理解阈值是按代价而不是语法定的"),
           ("matrix-grid", "上下界表达式与游标方向的组合格",
           "让读者看到 GE 配 PREV、LT 配 NEXT 以及 expr2 交换规则，从而理解范围扫描能同时满足过滤与排序")]),

        ("orderby 兼容与 SORTER 决策",
         "排序子句只有第一条有机会用索引顺序满足；不满足时查询改走内存收集器",
         [("flow-chart", "orderby_num 与 orderby_support 的分叉",
           "让读者看到多于一条排序子句就把 orderby_support 清零，从而理解复合排序为什么一定触发 SORTER"),
           ("step-machine", "desc 位与游标步进的匹配推进",
           "让读者看到 op & 1 决定 desc、再检查 cursor_step 是否需要交换 expr1/expr2，从而理解索引方向能被倒过来用"),
           ("state-diff", "走索引顺序与走 SORTER 的扫描差异",
           "让读者看到 jbi_selection 把 ctx->sorting 翻成 false 或 true，从而理解 explain 中 COLLECTOR 一行的来源")]),

        ("唯一索引扫描器的 EQ / IN / 范围路径",
         "唯一索引一个键只指向一个文档；等值直接取值，范围用游标并按方向步进",
         [("trace-path", "EQ 从 ikey 到 vnum 文档 id 的轨迹",
           "让读者看到 _jbi_consume_eq 用 iwkv_get_copy 后 IW_READVNUMBUF64_2，从而理解唯一索引的值是编码后的 id 而不是文档体"),
           ("sequence-diagram", "IN 列表逐个取值并回调 consumer 的往返",
           "让读者看到 _jbi_consume_in_node 沿 jbl_node 的 next/prev 走并按 step 控节奏，从而理解反向扫描也能复用同一 consumer"),
           ("step-machine", "GT 整数加一后转 GE 的推进",
           "让读者看到 JQP_OP_GT 且 JQVAL_I64 时把 vi64 加一，从而理解开区间为什么能用闭区间游标表达"),
           ("collection-state", "prematched 打开前后的复核次数",
           "让读者看到命中后置 expr1->prematched = true，从而理解后续索引项不必再做 jql_matched")]),

        ("非唯一复合键扫描与重复 id 去重",
         "一个标签值可能对应多篇文档；扫描器按 id 相邻排列并用 prev_id 把重复引用合并",
         [("struct-layout", "复合键中前缀值与尾部 compound id 的排布",
           "让读者看到 jbi_jqval_fill_ikey 后设置 key.compound = INT64_MIN/MAX，从而理解同一值的所有 id 会连续排在一起"),
           ("step-machine", "prev_id 去重与 consumer 回调的推进",
           "让读者看到只有 id != prev_id 才调用 consumer、反向时 prev_id 清零，从而理解一篇文档不会因两个标签被返回两次"),
           ("collection-state", "IN 列表排序后的 jqvarr 缓冲",
           "让读者看到小于 512 字节用 jqvarrbuf、否则堆分配后 qsort，从而理解批量 IN 按索引序访问而不是按书写顺序"),
           ("flow-chart", "前缀匹配额外复核的分支",
           "让读者看到 JQP_OP_PREFIX 时逐项 jbi_node_expr_matched，从而理解前缀索引只能缩小范围不能代替比较")]),

        ("PK / 全表扫描器与 inverse",
         "主键查询直接按 id 取文档；普通查询按集合游标走，inverse 把方向倒过来",
         [("flow-chart", "PK、索引、全表三条扫描器选择",
           "让读者看到 JQP_EXPR_NODE_FLAG_PK 优先于 jbi_selection，从而理解 /=[1,2] 不必碰任何二级索引"),
           ("trace-path", "全表游标从 AFTER_LAST 往回走的轨迹",
           "让读者看到 jbi_full_scanner 用 cursor_init 与 cursor_step 配对移动，从而理解不显式排序时结果是插入倒序"),
           ("state-diff", "inverse 前后游标初值与方向的差异",
           "让读者看到 inverse 同时把 cursor_init 换成 AFTER_LAST 且隐含 noidx，从而理解它和排序子句互斥")]),

        ("explain 日志与 COLLECTOR 标记",
         "应用打开 explain 就能看到选中了哪个索引、用了什么游标起止、最后是否排序",
         [("struct-layout", "MATCHED / SELECTED / COLLECTOR 三段日志格式",
           "让读者看到 _jbi_log_index_rules 依次打印模式、EXPR、INIT、STEP、ORDERBY，从而理解每行都能对回 jbmidx 字段"),
           ("sequence-diagram", "ux->log 从解析到响应头的往返",
           "让读者看到 _on_query 先建 iwxstr、最后 _query_visitor 把它写到分隔线之前，从而理解 explain 与结果共用一条流"),
           ("matrix-grid", "索引命中与 collector 类型的四种组合",
           "让读者看到 INDEX NO + SORTER 与 INDEX SELECTED + PLAIN 各自的含义，从而理解调优该看哪一行")]),
    ]),

    ("F 结果、锁与服务层", [
        ("jbi_consumer 的 skip / limit / step 协议",
         "visitor 可以用 step 控制前进或暂停；skip 与 limit 在同一个 consumer 里统一结算",
         [("step-machine", "匹配后逐个扣减 skip、istep 与 limit 的推进",
           "让读者看到 jbexec 的 ux->skip-- 先于 jql_matched 结果判断、--ux->limit < 1 时写 *step = 0，从而理解分页不会多送一条"),
           ("sequence-diagram", "consumer 与 visitor 之间 step 的往返",
           "让读者看到 visitor 返回 -1 时 do/while 再调一次并重置 istep，从而理解暂停读取能被恢复"),
           ("flow-chart", "cur 非空与按主键回捞的两条取值出口",
           "让读者看到有游标走 iwkv_cursor_copy_val、否则 iwkv_get_copy，从而理解索引扫描能复用游标当前值"),
           ("collection-state", "jblbuf 与 iwpool 在该条文档上的占用",
           "让读者看到 pool 只在 apply / projection 时创建且非 ux->pool 才释放，从而理解外部池与临时池不混淆")]),

        ("jblbuf 扩容与孤儿索引项",
         "文档比初始缓冲大时自动扩容；索引指向的文档不存在时记日志而不是崩掉",
         [("flow-chart", "vsz 超过 jblbufsz 时的 realloc 出口",
           "让读者看到新大小取 MAX(vsz, 旧大小乘二) 后 goto start 重取，从而理解大文档不会截断"),
           ("state-diff", "扩容前后 jblbuf 与 jblbufsz 的变化",
           "让读者看到指针可能换掉而 ctx 内字段同步更新，从而理解借用视图仍指向新缓冲"),
           ("trace-path", "孤儿索引项从 id 到日志的轨迹",
           "让读者看到 iwkv_get_copy 返回 NOTFOUND 时打印集合库号与索引库号，从而理解索引与文档不一致是可诊断的")]),

        ("sorter 内存收集与 refs / docs",
         "需要排序时先把匹配文档连 id 一起收进连续缓冲，再统一比较与回吐",
         [("struct-layout", "docs 缓冲里 id 前缀加文档负载的排布",
           "让读者看到每条记录先写 int64 id、后写 binn 负载，比较时用 r1 + sizeof(uint64_t) 定位，从而理解排序键与文档能一起搬"),
           ("collection-state", "refs 数组、docs_npos 与配额字段",
           "让读者看到 refs 初始按 document_buffer_sz 分配、docs_asz 从 128K 起，从而理解内存预算从哪两个旋钮来"),
           ("flow-chart", "收集阶段与最终排序阶段的边界",
           "让读者看到 id 为零表示扫描结束并转入 _jbi_scan_sorter_do，从而理解 consumer 的尾调用承担了汇总")]),

        ("溢出临时文件与映射读取",
         "结果集超过排序缓冲上限时转存临时文件，排序前再取连续视图；临时文件自动删除",
         [("step-machine", "从内存缓冲切换到溢出文件的推进",
           "让读者看到 rsize 超过 sort_buffer_sz 后 iwfs_exfile_open 以 IWFS_OTMP|IWFS_OUNLINK 建文件、写完再 free docs，从而理解进程退出不留临时文件"),
           ("space-scale", "document_buffer_sz、sort_buffer_sz 与实际结果集的比例",
           "让读者看到 sort_buffer_sz 是硬上限而 document_buffer_sz 只是初始值，从而理解调大哪个参数才能推迟溢出"),
           ("flow-chart", "已溢出与未溢出两条排序路径",
           "让读者看到 ssc->sof_active 决定是否直接对 docs 排序，从而理解 sort_r 的比较器看到的是同一套偏移")]),

        ("多字段排序与比较失败兜底",
         "按多个 JSON 路径排序时，比较器按写入顺序逐字段比；比较出错用长跳转安全退出",
         [("tree-ops", "orderby_ptrs 逐层取值与跳过嵌套的路径",
           "让读者看到 jb_jbl_at 按每个 ptr 取出值、jb_jbl_wrap_buffer 只解析根头，从而理解多字段比较不必建完整树"),
           ("state-diff", "升序与降序时 rv 符号的差异",
           "让读者看到 desc 把比较结果乘 -1，从而理解同一比较器能服务两种方向"),
           ("flow-chart", "比较出错时 longjmp 到 finish 的分支",
           "让读者看到 setjmp(ssc->fatal_jmp) 接住错误并释放资源，从而理解坏文档不会让排序半途泄漏")]),

        ("双层读写锁与 WAL 锁拦截器",
         "数据库级锁管元数据与打开状态，集合级锁管文档；WAL 回调复用同一把库锁",
         [("layer-graph", "库锁、集合锁与 WAL 拦截器的层次",
           "让读者看到 API_WLOCK 与 API_COLL_UNLOCK 分别作用于 db->rwl 和 jbc->rwl，从而理解持锁顺序不能反"),
           ("sequence-diagram", "WAL before / after 回调加解锁的往返",
           "让读者看到 _jb_wal_lock_interceptor 在 before 调 API_WLOCK2、after 调 API_UNLOCK，从而理解 WAL 内部写入也受同一并发控制"),
           ("matrix-grid", "读 API、写 API 与集合操作的锁组合",
           "让读者看到 ejdb_get 只加集合读锁、ejdb_put 加集合写锁，从而理解不同集合的写可以并行"),
           ("flow-chart", "锁获取失败时的错误码出口",
           "让读者看到 pthread 返回非零点经 iwrc_set_errno 变成 IW_ERROR_THREADING_ERRNO，从而理解锁错误不会被吞掉")]),

        ("HTTP / WebSocket 入口与在线备份",
         "独立服务进程提供 REST 与 WS 两种接口，带 token 鉴权；在线备份把当前状态拷到目标文件",
         [("flow-chart", "路径解析、token 校验与 401 / 403 分叉",
           "让读者看到无 token 且 read_anon 只允许读请求、错 token 返回 403，从而理解匿名模式不会误开写权限"),
           ("sequence-diagram", "WebSocket 命令分派到 idx / query / explain 的往返",
           "让读者看到 JBWS_IDX 与 JBWS_NIDX 共用 collection + mode + path 参数解析，从而理解命令表能线性扩展"),
           ("timeline-gantt", "查询 visitor 与分块写线程的时间重叠",
           "让读者看到 _query_chunk_write_next 用互斥量与条件变量等待新块，从而理解慢客户端不会让查询线程无限堆积缓冲"),
           ("state-diff", "在线备份前后 iwkv 状态快照",
           "让读者看到 ejdb_online_backup 直接转交 iwkv_online_backup 并返回时间戳，从而理解备份不经过 ejdb 的文档层")]),
    ]),
]


def totals():
    """按页型逐节累加字数，不取平均。"""
    all_features = [(f, figs) for _, items in GROUPS for f, _, figs in items]
    pages = len(all_features)
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(flist) for _, flist in all_features)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }
