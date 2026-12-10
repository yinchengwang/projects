# -*- coding: utf-8 -*-
"""boltdb 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。boltdb 不是 leveldb 那样的 LSM 引擎，
也不是 aerospike 那样的分布式 KV；它是一个纯 Go 写的单文件、单级 B+ 树 KV：
整棵树就是 mmap 到内存的一片页数组，写走 COW（改节点先分配新页、旧页进
freelist），提交时先把脏节点 spill 成页、再把 freelist 写成一页、最后切换
meta。卡点集中在页头位域、inode 与 page 元素的双态、cursor 的栈、freelist
的 pending 延迟回收、meta 双 slot 的崩溃回退、以及 rebalance/spill 的节点重排。

源码锚点（实测自 D:\\opensource-repos\\embedded\\boltdb，共 24 个 .go 文件）：
  db.go                 880 行（实测 1037 行）—— Open/init/mmap/allocate/grow/meta/Options
  tx.go                 588 行（实测 686 行）—— Begin/Commit/Rollback/write/writeMeta/Check
  node.go               516 行（实测 604 行）—— node/read/write/split/spill/rebalance
  bucket.go             656 行（实测 777 行）—— bucket/CreateBucket/inlineable/spill/Stats
  cursor.go             347 行（实测 400 行）—— Cursor/seek/search/nsearch/node/elemRef
  freelist.go           217 行（实测 252 行）—— ids/pending/cache/allocate/release/read/write
  page.go               165 行（实测 197 行）—— page 头/四种 flag/元素定位/mergepgids
  errors.go              54 行（实测 71 行）—— 开放错误与事务错误分类
  bolt_unix.go           77 行（实测 89 行）—— flock/mmap/madvise 的 Unix 实现
  bolt_windows.go       122 行（实测 144 行）—— 独立 lock 文件与 LockFileEx
  以上为核心文件；repo_scale.py --show boltdb 登记 6,281 行 / 24 文件 /
  T0-微档 / 目标 20–30 页。本清单取 28 条（在 brief 给的 20–32 区间内）。

**与同域前序项目的对照**：
  - LMDB 那套以 mdb_ 前缀暴露的 B+ 树 API 与这里的 Go 类型不是一套东西：
    这里没有环境句柄、没有 DBI 句柄、没有 cursor 的 C 结构体；只有 DB、Bucket、
    Tx、Cursor 四个 Go 类型和 mmap 上的 []byte。两边都讲 COW / freelist / B+ 树，
    但字段名、函数调用和失败模式完全不同，不能按那边的名词套这里。
  - leveldb 的 WAL、memtable、SSTable、compaction、MANIFEST、VersionEdit 一个都没有。
    boltdb 没有预写日志：页就是数据，meta 页是唯一的提交点；也没有分层归并，
    旧页直接进 freelist 等待复用。这里"写 freelist 页"不是"写 manifest"。
  - aerospike 的分区 / 复制 / fabric / XDR 与单机 boltdb 无关；memcached 的
    slab class / LRU crawler 也与这里的按页分配 + 完全不驱逐无关。
  - `freelist` 是 boltdb 自己的核心机制（ids + pending + cache 三段状态），
    不是禁用词；`B+ 树` / `COW` / `mmap` 也是这里自己的机制。
  - README / doc.go 说"设计基于 LMDB"，源码实际是独立实现：doc.go 只有一句
    致谢，真正的页布局、事务顺序、freelist 状态机都在上面七个 .go 文件里。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单 10 个深页都是跨两到五个文件、经历多次状态跃迁且失败模式成串的机制链
（Commit 顺序、spill、rebalance、freelist 状态、meta 回退、cursor 搜索、
mmap 增长、Batch 重试等）；其余 18 条即使挂 4 张图也按标准页算。
"""
# 深页白名单：跨多文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "meta 双 slot：validate 回退与 txid 奇偶写",
    "B+ 树搜索：cursor 的栈式 search",
    "节点 spill：先子后父、分裂与写回父节点",
    "节点 rebalance：25% 阈值、兄弟合并与根坍缩",
    "Commit 五步顺序：rebalance、spill、freelist、write、writeMeta",
    "freelist 的 ids / pending / cache 三段状态",
    "freelist.write 的 0xFFFF 溢出编码与崩溃恢复",
    "allocate：freelist 优先、高水位推进与 mmap",
    "内联 bucket 与 maxInlineBucketSize 的判定",
    "Batch 合并提交与 trySolo 重试",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 文件布局与页头", [
        ("四页初始化与文件布局",
         "开发者第一次 Open 一个空文件就能直接用，boltdb 会自己写好两个 meta 页、一个空 freelist 页和一个空叶页",
         [("space-scale", "init 写出的四页在文件里的固定位置",
           "让读者看到页 0/1 是 meta、页 2 是 freelist、页 3 是根叶、pgid 从 4 起，从而理解为什么空库也要占四页"),
          ("step-machine", "Open 判空、init、mmap、读 freelist 的推进",
           "让读者看到 init 里先写四个页再 fdatasync、Open 随后才 db.freelist.read，从而理解启动顺序不能颠倒"),
          ("struct-layout", "buf := pageSize*4 里四个页的排布",
           "让读者看到四个页写在同一块缓冲里一次 writeAt 落盘，从而理解初始化不是四次独立写"),
          ("state-diff", "空文件与初始化后文件的页头差异",
           "让读者看到只有四个页从零变成带 flags 与 id，从而理解第一次打开前后为何不需要崩溃恢复")]),

        ("page 头与四种标志位",
         "运维可以用 Tx.Page 看到每页是 branch、leaf、meta 还是 free；这些类型都由同一个 page 头的 flags 决定",
         [("struct-layout", "page 头 id/flags/count/overflow/ptr 的字节布局",
           "让读者看到 pageHeaderSize 由 unsafe.Offsetof(ptr) 算出、头和元素区共享一页，从而理解元素为什么从 ptr 开始排"),
           ("matrix-grid", "branchPageFlag/leafPageFlag/metaPageFlag/freelistPageFlag 的四种取值",
           "让读者看到 0x01/0x02/0x04/0x10 是位标志而不是枚举序号，从而理解 typ() 先判 branch 再判 leaf 的顺序"),
           ("trace-path", "typ() 从 flags 到可读类型的判定轨迹",
           "让读者看到 unknown<xx> 兜底分支对所有未知位都返回字符串，从而理解坏页不会被误认成合法类型")]),

        ("leafPageElement：key 与 value 的定位",
         "开发者 Put 的任意长度 key/value 都落在同一张叶页里，靠 pos/ksize/vsize 三个偏移切开",
         [("array-segments", "叶页元素头与 key/value 数据区的连续排布",
           "让读者看到 pos 是相对元素头的偏移、value 紧接 key 之后，从而理解变长值不需要额外间接层"),
           ("struct-layout", "leafPageElement 的 flags/pos/ksize/vsize 四字段",
           "让读者看到 flags 的 bucketLeafFlag 位与 ksize/vsize 同处一个 16 字节头，从而理解 bucket 与普通值共用元素结构"),
           ("trace-path", "key() 与 value() 从 unsafe.Pointer 切出切片的路径",
           "让读者看到 value 起点是 pos+ksize、长度是 vsize，从而理解零拷贝读为何只在事务内有效"),
           ("state-diff", "一次 Put 前后叶页元素头的变化",
           "让读者看到 inode 被 node.write 重写成新元素、旧页整体让出，从而理解 COW 下不会原地改元素头")]),

        ("branchPageElement：子节点指针的定位",
         "读代码的人能看清分支页只存 key 和 pgid，不存 value；一个 pgid 就是一个子页号",
         [("struct-layout", "branchPageElement 的 pos/ksize/pgid 三字段",
           "让读者看到分支元素没有 vsize、pgid 是 uint64，从而理解分支页只承担路由不承担数据"),
          ("array-segments", "分支页头之后的元素区与 key 数据区",
           "让读者看到 write() 先把 b 推到元素区之后再逐项写 key，从而理解 pos 为什么是每元素独立记录的"),
          ("graph-relate", "分支元素 pgid 到子页的指向关系",
           "让读者看到每个 pgid 指向一个 branch 或 leaf 页，从而理解 B+ 树的高层只做导航")]),

        ("meta 双 slot：validate 回退与 txid 奇偶写",
         "系统崩溃在提交中途也能重新打开：两个 meta 页互为备份，validate 失败的那一页会被跳过",
         [("struct-layout", "meta 的 magic/version/pageSize/flags/root/freelist/pgid/txid/checksum",
           "让读者看到校验和覆盖到 checksum 字段之前的全部字节，从而理解 sum64 为什么按 Offsetof 截断"),
           ("state-diff", "相邻两次提交中 meta 页的交替写入",
           "让读者看到 write() 用 txid%2 选页号、root/freelist/pgid 都是新值，从而理解两页不会同时被覆盖"),
           ("flow-chart", "meta() 选高 txid、校验失败回退到另一页的分支",
           "让读者看到只有高 txid 页 validate 失败才退到低 txid 页，从而理解半写提交能回到上一个一致点"),
           ("timeline-gantt", "writeMeta 写页与 fdatasync 的时间线",
           "让读者看到 fsync 紧跟在 meta 页 writeAt 之后，从而理解数据页先落的顺序为什么保证可恢复")]),
    ]),

    ("B B+ 树与节点", [
        ("node 的内存形态与 inode",
         "写事务把页反序列化成 node，索引项变成可改的 inode；Put/Delete 只改内存，直到 Commit 才落页",
         [("struct-layout", "node 的 bucket/isLeaf/inodes/children/parent/pgid 字段",
           "让读者看到 node 同时持有父指针和孩子数组，从而理解 spill 后为何能自底向上回写"),
          ("state-diff", "page 元素与内存 inode 的字段对应",
           "让读者看到 leaf 元素的 flags/ksize/vsize 被拆成 inode 的 flags/key/value，从而理解读与写的两种表示"),
          ("collection-state", "Bucket.nodes 缓存里已物化与未物化的 pgid",
           "让读者看到 node() 先查缓存再读页，从而理解同一页在一次事务里只反序列化一次"),
          ("trace-path", "node.read 从 page 到 inodes 的装载路径",
           "让读者看到首条 key 被存进 n.key 以备回写父节点，从而理解分裂后父元素键的来源")]),

        ("B+ 树搜索：cursor 的栈式 search",
         "Get 与 Seek 都从根节点二分下切，一路把每层的 elemRef 压栈；同一套代码能走 mmap 页和内存节点",
         [("tree-ops", "search 从根到叶的下切路径",
           "让读者看到每层只取一个 index 压进 stack，从而理解点查的代价等于树高"),
           ("layer-graph", "elemRef 同时持有 page 与 node 的双态表示",
           "让读者看到 pageNode 决定走 searchPage 还是 searchNode，从而理解写事务里读到的是脏节点而不是旧页"),
           ("trace-path", "searchNode 的 sort.Search 与 exact 修正轨迹",
           "让读者看到 sort.Search 取首个不小于目标的项且 exact 只标相等，从而理解非精确命中时 index 回退一格选前驱分支"),
           ("flow-chart", "search 按 isLeaf 与 node 是否物化分派的两条出口",
           "让读者看到 n != nil 时走 searchNode、否则走 searchPage，从而理解脏节点与 mmap 页共用同一栈但两套查找")]),

        ("节点分裂：FillPercent 与 splitIndex",
         "插入大 key 后节点太长时按 50% 装填率切开；append 负载可以调高 FillPercent 换更少的分裂",
         [("tree-ops", "splitTwo 把 inodes 切成 n 与 next 的过程",
           "让读者看到 splitIndex 返回的下标同时切分两个节点，从而理解新节点为什么自动成为兄弟"),
           ("curve-plot", "FillPercent 从 0.1 到 1.0 时页数与空间利用率的取舍",
           "让读者看到 minFillPercent/maxFillPercent 夹住阈值，从而理解随机写与追加写该选不同值"),
           ("step-machine", "sizeLessThan 判满、算 threshold、找 splitIndex 的推进",
           "让读者看到只有 inodes 数超过 minKeysPerPage*2 才切，从而理解小节点不会被无谓分裂"),
           ("state-diff", "分裂前后父节点 inodes 的变化",
           "让读者看到 parent.put 插入新 pgid 与首 key，从而理解分裂必须回写父层才算完成")]),

        ("节点 spill：先子后父、分裂与写回父节点",
         "Commit 把脏节点写成新页；孩子先落页拿到 pgid，父节点才能把指针写进自己的分支元素",
         [("step-machine", "spill 递归孩子、split、free 旧页、allocate 新页的推进",
           "让读者看到 node.pgid>0 时先 free 再置 0、再分配新页，从而理解 COW 下旧页何时可进 pending"),
           ("tree-ops", "自底向上 spill 的调用顺序",
           "让读者看到 sort.Sort(children) 后再逐个 spill，从而理解分裂产生的新兄弟也会被覆盖到"),
           ("graph-relate", "节点新 pgid、父 inodes 与 tx.pages 的指向",
           "让读者看到 allocate 返回的页同时进 tx.pages 和父元素，从而理解写回与页缓存是同一次动作"),
           ("flow-chart", "根节点分裂后新建父根并再次 spill 的分支",
           "让读者看到 n.parent.pgid==0 时递归 spill 父节点，从而理解树高增加也需要一次 COW")]),

        ("节点 rebalance：25% 阈值、兄弟合并与根坍缩",
         "删除很多 key 后 Commit 会先 rebalance，把过空的节点并进兄弟，根只剩一个孩子时直接坍缩",
         [("tree-ops", "unbalanced 节点选择左/右兄弟的规则",
           "让读者看到 childIndex(n)==0 才取 nextSibling，从而理解合并方向为什么由位置决定"),
           ("space-scale", "pageSize/4 阈值与节点 size 的对照",
           "让读者看到 size 超过阈值且 key 够多就直接返回，从而理解 rebalance 不是每次删除都做"),
           ("state-diff", "合并前后父节点与两个兄弟的 inodes",
           "让读者看到一方 inodes 被追加、另一方 parent.del 并从缓存删除，从而理解只有一个节点存活"),
           ("step-machine", "根坍缩：把唯一孩子的 inodes 提到根并 free 孩子的推进",
           "让读者看到根是 branch 且只有一个 inode 时才坍缩，从而理解树高只减不增地跟着数据收缩")]),
    ]),

    ("C 事务与 COW", [
        ("Begin 的锁顺序与快照",
         "多个 View 可以并发，Update 只有一个；每个事务拿到的是 meta 与 root bucket 的私有拷贝",
         [("sequence-diagram", "beginTx 拿 metalock 再拿 mmaplock.RLock 的往返",
           "让读者看到读事务在 metalock 内 init 再释放，从而理解它看到的 meta 不会是写事务改到一半的值"),
          ("state-diff", "beginRWTx 里 meta.txid 加一、db.rwtx 指向新事务",
           "让读者看到只写事务才建 pages map 并递增 txid，从而理解读事务不会推进版本"),
          ("graph-relate", "DB.txs 列表、rwtx 指针与活跃事务的关系",
           "让读者看到读事务按 txid 留在 txs 里、写事务单独挂在 rwtx，从而理解页回收只看最小读 txid"),
          ("flow-chart", "ReadOnly 模式下 beginRWTx 直接拒绝的分支",
           "让读者看到 ErrDatabaseReadOnly 在拿写锁之前返回，从而理解只读库不会因为写请求阻塞")]),

        ("Commit 五步顺序：rebalance、spill、freelist、write、writeMeta",
         "一次 Update 的落盘顺序固定：先重整树，再写脏页，再写 freelist，最后切 meta；任一步失败都整体回滚",
         [("step-machine", "Commit 从 rebalance 到 writeMeta 的五步推进",
           "让读者看到 tx.meta.root.root 在 spill 后立即更新、freelist 新页先写再改 meta，从而理解中间态不会指向不存在的页"),
           ("flow-chart", "allocate/write/writeMeta 任一步失败调用 rollback 的分支",
           "让读者看到每个错误出口都走 tx.rollback，从而理解失败事务不会留下半份脏页"),
           ("sequence-diagram", "脏页 writeAt、fdatasync 与 meta writeAt 的先后",
           "让读者看到两处 fdatasync 分别在写页和写 meta 之后，从而理解先数据后元数据的提交协议"),
           ("state-diff", "提交前后 meta.root/freelist/pgid/txid 四项变化",
           "让读者看到只有 meta 切换才算提交点，从而理解旧页在数据写完后仍不可复用")]),

        ("Rollback 与 pending 回收",
         "函数返回错误或 panic 时整笔事务作废；它占过的页从 pending 里删掉，不进可用 freelist",
         [("step-machine", "rollback 先 freelist.rollback 再 reload 的推进",
           "让读者看到删 pending 后按磁盘上的 freelist 页重建，从而理解回滚后的可用页集合回到提交点"),
          ("state-diff", "回滚前后 freelist.cache 与 pending 的变化",
           "让读者看到 rollback 删 cache 里的 id、reload 恢复可用 ids，从而理解同一页不会被误标记为已释放"),
          ("flow-chart", "Update 的 defer 兜底与显式 Rollback 两条出口",
           "让读者看到 managed 标志防止回调自己 commit/rollback，从而理解托管事务只有一条结束路径")]),

        ("长读事务与页回收延迟",
         "打开一个 View 忘了关，数据库文件会持续增长：写事务不能回收仍被最老读事务引用的页",
         [("timeline-gantt", "长读事务跨越多个写事务时的时间轴",
           "让读者看到 minid 取自最老读事务的 txid，从而理解文件增长不是写多了而是旧页不能复用"),
          ("collection-state", "db.txs 里按 txid 排序的活跃读事务",
           "让读者看到 beginRWTx 遍历 txs 求最小 txid，从而理解关闭读事务是回收的触发条件"),
          ("curve-plot", "读事务存活时长与数据库文件体积的关系",
           "让读者看到文件随读事务时长线性上扬，从而理解 InitialMmapSize 只是缓解而不是根治")]),

        ("脏页写回：write 与 writeMeta 的 fsync 顺序",
         "Commit 先把 tx.pages 按 pgid 排序写盘再 fsync，然后才写 meta；大页按 maxAllocSize 分块写",
         [("flow-chart", "write 按 overflow+1 计算页大小并分块写出的分支",
           "让读者看到 sz 被 maxAllocSize-1 截断后循环推进 offset，从而理解超大 value 不会一次写爆缓冲"),
          ("step-machine", "排序页、写块、fdatasync、回收页池的推进",
           "让读者看到只有 overflow==0 的页清零后回 pagePool，从而理解溢出页为什么直接丢弃"),
          ("state-diff", "NoSync 开启前后的 fsync 次数差异",
           "让读者看到 IgnoreNoSync 为真时忽略 NoSync，从而理解 OpenBSD 上不能靠 NoSync 加速")]),
    ]),

    ("D freelist 与空间管理", [
        ("freelist 的 ids / pending / cache 三段状态",
         "被覆盖的页不会立刻能再用：先按 txid 挂在 pending，等到没有更老的读事务才并入 ids",
         [("collection-state", "ids、pending[txid] 与 cache 三份集合的当前内容",
           "让读者看到 cache 同时覆盖 ids 和 pending，从而理解 freed() 对两者都返回 true"),
          ("sequence-diagram", "free 写 pending、release 搬 ids、rollback 删 pending 的往返",
           "让读者看到 release 只搬 tid<=txid 的桶，从而理解按最老读事务推进即可安全复用"),
          ("state-diff", "release 前后 ids、pending 与 cache 的差异",
           "让读者看到搬移时 cache 不清、ids 做有序 merge，从而理解重复释放能被 cache 拦住"),
          ("flow-chart", "free 遇到 p.id<=1 或 cache 已命中时 panic 的分支",
           "让读者看到页 0/1 被显式禁止释放，从而理解 meta 页不会被 COW 误回收")]),

        ("freelist.allocate 的连续块查找",
         "申请多页节点时 allocator 在空闲 ids 里找一段连续 pgid；找不到就返回 0 让上层走高水位扩展",
         [("tree-ops", "遍历 ids 维护 initial/previd 找连续段的路径",
           "让读者看到 id-previd!=1 时重置 initial，从而理解只对物理相邻页才算一个块"),
           ("space-scale", "空闲 ids 中散布的单页与连续区块",
           "让读者看到 (id-initial)+1==n 才命中，从而理解碎片化会让大节点不得不扩展文件"),
           ("state-diff", "分配成功后 ids 与 cache 的删除项",
           "让读者看到命中头部走切片截断、中间走 copy 压缩，从而理解分配后 cache 也要逐项清")]),

        ("freelist.write 的 0xFFFF 溢出编码与崩溃恢复",
         "空闲页超过 64K 时 count 字段塞不下，第一个 pgid 槽改存总数；崩溃后 pending 页自动变成可用页",
         [("struct-layout", "freelist 页头 count 与 pgid 数组的两种编码",
           "让读者看到 count==0xFFFF 时首元素存 lenids、后续才放 id，从而理解读端要按同一约定跳过首槽"),
          ("state-diff", "少于 0xFFFF 与超过 0xFFFF 两种写法的字节差异",
           "让读者看到 write 在溢出时先把第一个元素写成 pgid(lenids)，从而理解 size() 也必须先 n++"),
          ("flow-chart", "read 对 count==0xFFFF 与正常 count 的分叉",
           "让读者看到 idx 从 1 起再 copy，从而理解超过 64K 的空闲表也能完整读回"),
          ("timeline-gantt", "崩溃前 pending 页与重启后 reload 的时间线",
           "让读者看到注释明确说 pending 在崩溃后都变 free，从而理解不需要 redo 日志")]),

        ("allocate：freelist 优先、高水位推进与 mmap",
         "写事务要新页时先问 freelist，拿不到就从 meta.pgid 高水位往后切；文件不够大就先扩 mmap",
         [("flow-chart", "allocate 先 freelist 再高水位的两条出口",
           "让读者看到 p.id=freelist.allocate(count) 返回 0 才走 rwtx.meta.pgid，从而理解复用优先于扩展"),
          ("step-machine", "算 minsz、mmap、推进 pgid 的推进",
           "让读者看到 mmap 成功后才 meta.pgid+=count，从而理解失败时高水位不会白涨"),
          ("space-scale", "datasz/filesz/meta.pgid 三条尺寸线的关系",
           "让读者看到 minsz 按 (pgid+count+1)*pageSize 算，从而理解预留一页的边界"),
          ("collection-state", "pagePool 里可复用的一页缓冲与新建的多页缓冲",
           "让读者看到 count==1 走 sync.Pool、否则 make，从而理解小页分配为什么能少一次 GC")]),

        ("页池与溢出页的分配",
         "一个 value 超过一页时会分配连续多页并把 overflow 记进页头；写回后单页缓冲清零回池",
         [("struct-layout", "page.overflow = count-1 与连续页的布局",
           "让读者看到 allocate 把 count-1 写进 overflow 字段，从而理解读端用 overflow+1 算物理页数"),
          ("array-segments", "大 value 跨页时的页头与数据段",
           "让读者看到第一页头带 overflow、后续页由偏移连续排开，从而理解大 key 只记一次长度"),
          ("state-diff", "写回前后页池与溢出页的归属",
           "让读者看到 overflow!=0 的页不回池，从而理解大页不进入小页复用路径")]),
    ]),

    ("E bucket 与游标", [
        ("根 bucket 与嵌套 bucket",
         "Bucket 是命名的 key 空间；根 bucket 的 key 指向子 bucket，子 bucket 可以再嵌一层",
         [("graph-relate", "meta.root、根 bucket 与子 bucket 的拥有关系",
           "让读者看到 meta.root 只是一个 bucket{root:pgid}，从而理解整个库就是一个根 bucket"),
          ("tree-ops", "Bucket 用 cursor.seek 定位子 bucket 的下切路径",
           "让读者看到只有 flags 带 bucketLeafFlag 才 openBucket，从而理解同名普通 key 不会被当成桶"),
          ("state-diff", "CreateBucket 前后父叶页元素的变化",
           "让读者看到新值是 bucketHeaderSize+node.size() 的字节串并带 bucketLeafFlag，从而理解子桶以值形态存父页")]),

        ("内联 bucket 与 maxInlineBucketSize 的判定",
         "很小的子 bucket 不占独立页，整个叶页塞进父 bucket 的值里；一旦有子桶或超过页 1/4 就转为普通桶",
         [("struct-layout", "bucket 头之后紧跟的伪 page 布局",
           "让读者看到 root==0 时 page 落在 value[bucketHeaderSize:]，从而理解内联桶没有自己的 pgid"),
          ("flow-chart", "inlineable 依次检查单叶、无子桶、size 上限的分支",
           "让读者看到任一条件不满足就走 spill 独立落页，从而理解内联不是按 key 数而是按字节数"),
          ("space-scale", "pageSize/4 阈值与三种桶体积的对照",
           "让读者看到阈值来自 maxInlineBucketSize，从而理解调页面大小会改变内联行为"),
          ("state-diff", "内联桶升级为普通桶前后的 root 与父值",
           "让读者看到 CreateBucket 后 b.page=nil、下一次 spill 才生成 pgid，从而理解升级发生在提交期")]),

        ("Cursor 的 First/Last/Next/Prev",
         "游标按 key 顺序遍历；Prev 往栈上退、Next 往栈下切，跨页时靠 elemRef 栈记住来路",
         [("tree-ops", "First 沿最左孩子下切、Next 跨页回退的路径",
           "让读者看到 next() 在 index 到末尾时把栈截回 i+1，从而理解跨页迭代不需要父指针"),
           ("collection-state", "一次遍历中 stack 内 elemRef 的压栈快照",
           "让读者看到每层只存 page/node/index 三字段，从而理解游标状态能随事务结束一起丢弃"),
           ("flow-chart", "Prev 逐层减 index 与空栈返回 nil 的分支",
           "让读者看到到头时 len(stack)==0 返回 nil，从而理解反向遍历的终止条件"),
           ("trace-path", "keyValue 从栈顶元素取 key/value 的路径",
           "让读者看到 node 非 nil 走 inode、否则走 leafPageElement，从而理解读写两种页形态共用游标")]),

        ("Cursor 的 Seek 与 nsearch 边界",
         "Seek 落到大于等于目标 key 的第一项；命中分支页时 index 回退一格，落空时再 c.next() 补位",
         [("tree-ops", "search 与 nsearch 在叶层用 sort.Search 定位",
           "让读者看到 nsearch 用 bytes.Compare!=-1 取首个不小于目标的项，从而理解没有精确 key 时返回后继"),
          ("state-diff", "Seek 落空前后 stack 顶层 index 的差异",
           "让读者看到 index>=count() 时再走一次 next，从而理解尾部越界不会返回脏数据"),
          ("flow-chart", "bucketLeafFlag 命中时 value 置 nil 的分支",
           "让读者看到游标把子桶呈现为 nil 值，从而理解 ForEach 不把桶头当成普通记录")]),

        ("cursor 写路径：node() 具体化与失效语义",
         "Put/Delete/Cursor.Delete 都靠 c.node() 把栈顶叶页物化成 node；改动后旧游标位置不再可靠",
         [("trace-path", "c.node() 从栈顶 stack[0] 逐层 childAt 下切的路径",
           "让读者看到根是 page 时先 bucket.node 物化，从而理解写路径不需要修改 mmap 只读区"),
          ("state-diff", "Put 前后 inode 与叶页元素的差异",
           "让读者看到 c.node().put 只改内存 inode，从而理解提交前 mmap 上的页仍是旧版本"),
          ("flow-chart", "Cursor.Delete 遇 bucketLeafFlag 返回 ErrIncompatibleValue 的分支",
           "让读者看到删除前先 keyValue 取 flags，从而理解桶不能被当普通 key 删掉"),
          ("arch-layers", "Bucket/Tx/page/node 四层的依赖方向",
           "让读者看到 Bucket 同时持有 tx、node 缓存与内联 page，从而理解改动只落在 node 缓存、游标失效是调用方必须自己重置的契约")]),
    ]),

    ("F 批次提交与可靠性", [
        ("Batch 合并提交与 trySolo 重试",
         "多个 goroutine 的 Batch 调用会合成一次 Update；其中一个回调报错就把它摘出去单独重跑",
         [("collection-state", "db.batch.calls 队列在满与未满时的状态",
           "让读者看到 MaxBatchSize 与 timer 双重触发，从而理解批量不是固定等到延迟到期"),
           ("step-machine", "trigger→run→Update→摘除失败项→trySolo 的推进",
           "让读者看到 failIdx 命中后把该项换成 trySolo 发给调用方，从而理解回调方才知道要重试"),
           ("sequence-diagram", "多个调用方与 batch.run 之间的 errCh 往返",
           "让读者看到每个 call 都有自己的 err 通道，从而理解一个失败不会污染其他调用的结果"),
           ("flow-chart", "safelyCall 把 panic 转成 error 的分叉",
           "让读者看到 recover 后返回 panicked 错误，从而理解一个坏回调不会拖垮整批")]),

        ("Check 一致性检查",
         "StrictMode 下每次提交后跑 Check；它扫空闲表、可达页与每个 bucket，报重释放、重复引用和不可达页",
         [("flow-chart", "check 扫 freed、reachable、checkBucket 的三路分叉",
           "让读者看到先 copyall 建 freed 再递归标记 reachable，从而理解三类错误能一次报全"),
          ("collection-state", "freed 与 reachable 两张表的构建过程",
           "让读者看到 meta0/meta1 与 freelist 页先置 reachable，从而理解根集合为什么是这三页"),
          ("graph-relate", "checkBucket 递归子桶与 forEachPage 的关系",
           "让读者看到 inline bucket 被跳过、普通桶按页遍历，从而理解内联桶不需要页级校验")]),

        ("Options：NoSync、StrictMode、NoGrowSync 与只读",
         "开发者可以关掉 fsync 加速批量导入、开 StrictMode 在每次提交后校验、或把库以只读方式打开",
         [("matrix-grid", "四个开关对 fsync、校验、扩展与写事务的影响格",
           "让读者看到 NoSync 只省两次 fdatasync、ReadOnly 在 Begin 前就拦住写，从而理解各开关作用点不同"),
          ("flow-chart", "grow 里 NoGrowSync 与 Windows 平台的分叉",
           "让读者看到 Windows 跳过 Truncate 只记 filesz，从而理解同一开关在不同平台语义不同"),
          ("state-diff", "StrictMode 开与不开时 Commit 的步骤差异",
           "让读者看到多出一次 Check 与 panic 出口，从而理解这是调试开关而不是生产默认")]),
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
