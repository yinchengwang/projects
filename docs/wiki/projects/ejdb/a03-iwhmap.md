---
project: ejdb
feature: iwhmap
title: 集合按名创建、索引加载与 iwhmap 缓存
page_type: feature
schema_version: 2
refs:
  - path: src/ejdb2.c
    symbols: [_jb_coll_acquire_keeplock2, _jb_coll_acquire_keeplock, _jb_coll_init, _jb_coll_load_meta_lr, _jb_coll_load_indexes_lr, _jb_coll_load_index_lr, _jb_db_meta_load, _mcolls_map_entry_free, ejdb_ensure_collection]
  - path: src/ejdb2_internal.h
    symbols: [struct ejdb, struct jbcoll, struct jbidx, JB_COLL_ACQUIRE_WRITE, JB_COLL_ACQUIRE_EXISTING, METADB_ID, NUMRECSDB_ID, KEY_PREFIX_COLLMETA, KEY_PREFIX_IDXMETA]
  - path: src/ejdb2.h.in
    symbols: [EJDB_COLLECTION_NAME_MAX_LEN, ejdb_ensure_collection]
  - path: src/tests/ejdb_test1.c
    symbols: [ejdb_ensure_collection]
---

# 集合按名创建、索引加载与 iwhmap 缓存

## 先讲个场景

你在自己的程序里用 ejdb 写数据：第一次往 `notes` 这个集合塞文档时，顺口就把集合名传给了 put 接口，你预期它能自动建集合，读回来确实能读到。但你多线程跑一遍才发现更微妙的事：两个线程同时第一次写同一个全新集合名，一个先建了库，另一个本来也想建库——此刻如果实现里写的是「查一下有没有，没有就建」，那两个线程都查到「没有」，于是两个线程各建一个文档库、各自抢着把库号写进元数据。等并发压测跑完，`notes` 引用的库号已经分不清是哪次建的，索引也只挂在其中一份 `jbcoll` 对象上，另一份里的文档虽然写进了文件，却永远不会被查询扫到。

这正是本页的题眼：ejdb 用一个名为 `mcolls` 的内存哈希表（类型是 `struct iwhmap *`，建表函数是 `iwhmap_create_str`）缓存「集合名到 `struct jbcoll` 对象」的映射，所有集合名的解析都必须先走这张表。命中了就直接拿对象；未命中才走建库或拒绝的慢路。慢路的并发正确性不是靠单把大锁硬顶，而是靠「读锁快查 + 写锁二次检查」的经典双重检查模式，外加集合自身的读写锁把后续操作钉住。

另外两个和这张表绑在一起的问题也要讲清：打开数据库时，文件里存的 `c.<dbid>` 与 `i.<coldbid>.<idxdbid>` 两类元数据键怎么变成内存里的 `jbcoll` 与 `jbidx` 对象链；以及第一次往一个新集合写时，从 `iwkv_new_db` 分配库号、把 `name` 与 `id` 写成 binn 元数据、再调用 `_jb_coll_init` 把对象塞进哈希表，中间每一步失败时要回滚什么、留个什么残留。

上一页已经把 metadb 与 nrecdb 的键格式、值字段、计数语义讲透了，本页不重复那些键的字节布局，只讲「键怎么被读成对象、对象怎么进缓存、缓存未命中时怎么建、建失败怎么收尾、锁在每一步是建议还是硬约束」。把这条线读通，读后面讲索引模式位、put 的 handler 钩子和查询管道时，就不会再被「集合到底在哪查、哪锁、哪时刻落盘」这类问题绊住。

## 一句话职责

`mcolls` 是句柄级的一张字符串哈希表（键是集合名、值是 `struct jbcoll *`），每个 API 进口先持句柄读锁查这张表，命中就按读写模式加集合自身锁并返回，未命中才放读锁升级写锁、二次检查后 either 拒绝（只读打开或要求已存在）或新建逻辑库并写 `c.<dbid>` 元数据；打开文件时 `_jb_db_meta_load` 全扫 metadb 的 `c.` 键，对每个集合调 `_jb_coll_init` 与 `_jb_coll_load_meta_lr` 读回 `name`、`id` 并顺带用 `i.<dbid>.` 前缀定位索引元数据，最后 `iwhmap_put` 入表。

## 机制是什么

### 它解决什么

三件事，每件都对应一种很容易写错的并发或恢复场景。

第一，**同一进程内同一集合名只能有一个活对象**。put、get、ensure_index、query、remove_collection 全部要从名字拿到对象。没有这张表，每次操作都得扫 metadb 把 `c.<dbid>` 反序列化一遍才能知道库号，而那份反序列化的结果还会和上一次操作的对象是两个不同的内存副本——`id_seq`、`rnum`、索引链都会各算各的。这张表的作用是把「名字到对象」做成进程内唯一入口，从根上消灭多副本。

第二，**名字解析必须和锁获取绑成一个原子段**。如果查表和加锁分两步走，中间别的线程可能把这个集合删掉、或者另一个线程先把它建出来，导致返回的对象已经失效或根本不是自己以为的那个。`_jb_coll_acquire_keeplock2` 把「查表 + 加集合锁」放在句柄锁的保护下完成，调用方拿到对象时它一定还活着且加了对应的锁——「keplock」这个后缀名已经说穿了设计的意图：拿走、保持锁、返回。

第三，**打开时要把文件里的两类元数据批量还原成内存对象**。文件是持久层，对象是运行时层。`_jb_db_meta_load` 只扫一遍 metadb（跳过全部 `i.` 键），每个 `c.` 键立刻交给 `_jb_coll_init` 完成「建锁、取 name 与 id、按 idbf 打开集合库、读计数、按 `i.<dbid>.` 前缀装回索引链」这一整套还原动作。任意一个集合还原失败，整个打开失败——没有「跳过坏集合继续开」这个分支。

### 它不解决什么

四条边界容易被误当成这张缓存的职责。

- **不做名字规范化**。集合名就是原样字符串。大小写、空白、Unicode 归一化都没有任何处理，前后空格算不同的集合名（长度上限 `EJDB_COLLECTION_NAME_MAX_LEN` 为 255，在入口处直接拒绝过长名字）。哈希表用的是字符串精确匹配语义。
- **不做对象有效期之外的回收**。哈希表本身不设容量上限、不淘汰。集合只增不减，直到 `ejdb_remove_collection` 显式删除或句柄关闭时 `_jb_db_release` 一次性 `iwhmap_destroy`。长期跑着、集合数量只增的进程，内存里会一直累积 `jbcoll` 对象，但每个对象本身很小（几个指针加索引链），这不是主要的内存压力来源。
- **不跨进程共享缓存**。`mcolls` 是进程内存结构，多个进程打开同一文件时各有一份。进程间靠的是 iwkv 的文件锁与 WAL，不是靠这张表做任何协调。
- **不存文档内容**。哈希表的值是 `jbcoll` 元对象，它持有的是文档库句柄 `cdb`、元数据文档 `meta`、索引链和计数，从来不持有文档字节。文档永远在 iwkv 里，缓存对象只是文档库的内存门面。

### 上下游是谁

- **上游调用方**：几乎所有公开 API 的第一步都调 `_jb_coll_acquire_keeplock` 或 `_jb_coll_acquire_keeplock2`——`ejdb_put`、`ejdb_get`、`ejdb_del`、`ejdb_patch`、查询执行、索引增删都从这里拿集合。`ejdb_ensure_collection` 是其中最薄的一个：它就是「调一下 acquire 再解锁」的公开别名，给调用方一个「确保这个集合存在」的显式入口。
- **下游存储**：`iwkv_new_db` 分配库号并建文档逻辑库，`iwkv_put` 写 `c.<dbid>` 元数据键，`iwkv_db` 按库号和标志重新打开已存在的库，`iwkv_cursor_*` 在打开时扫 metadb、在装载索引时做前缀定位。
- **内部邻居**：`_jb_coll_init` 是唯一的入表点，`_jb_coll_release` 是唯一的出表回收点，`_jb_db_release` 在句柄关闭时批量销毁整张表。删除集合走的是另一条路（先删元数据键、再摘表），本页只提它对缓存的影响，不展开删除顺序，那是下一页的事。

<figure class="wiki-viz" data-viz="ejdb-a03-acquire-flow" data-kind="flow-chart" data-title="_jb_coll_acquire_keeplock2 的命中与新建分叉：先持读锁查 iwhmap、未命中才放锁升级写锁并二次检查"></figure>

## 数据结构长什么样

### 句柄里 mcolls 字段的位置

`struct ejdb` 的字段排布在 `src/ejdb2_internal.h` 里，`mcolls` 就夹在两个保留库指针和运行状态之间：`iwkv`、`metadb`、`nrecdb`、`struct iwhmap *mcolls`、`oflags`、`rwl`、`opts`、`open`。这个位置本身就说明了它的层级：它和 `metadb`、`nrecdb` 是同一层的手柄级状态，打开之后就存在，关闭时统一释放。它不是集合级字段（那在 `jbcoll` 里），也不是全局变量——每个句柄有自己的一张表，两个句柄打开同一文件时互不共享任何内存结构。

建表动作在 `ejdb_open` 的中段，一行：`db->mcolls = iwhmap_create_str(_mcolls_map_entry_free)`。`iwhmap_create_str` 是 iowow 的字符串键哈希表构造（键按 C 字符串语义比较和哈希），第二个实参是值释放回调 `_mcolls_map_entry_free`：表销毁时对每个条目的值调一次，它内部只是转调 `_jb_coll_release`。注意它只释放值、不释放键——键字符串根本不归这张表所有，后面会看到键指针指向的是 `jbc->meta` 文档内部那块内存，所以释放逻辑必须只碰值，这是后面「name 指针的归属」那节的伏笔。

### jbcoll 字段与哈希表键的绑定方式

`struct jbcoll` 的字段是：`dbid`、`name`、`cdb`、`db`、`meta`、`idx` 链、`rnum`、集合读写锁 `rwl`、`id_seq`。其中最关键的两个是 `name` 与 `meta`，而它们的关系必须说清，因为整张哈希表的键就是靠它们存活的。

`meta` 是一个 `struct jbl *`，指向一份 binn 对象文档，里面只有 `name` 与 `id` 两个字段。`name` 是一个 `const char *`，指向 `meta` 文档缓冲区内部 `name` 那段字符串存储区域——它不是单独 `strdup` 出来的独立字符串。`_jb_coll_load_meta_lr` 里那句注释把这点写死了：「The collection name points into the `jbc->meta` document memory」。后果是：只要 `meta` 活着，`name` 指针就有效；`meta` 被销毁，`name` 立刻变成悬空指针。反过来，哈希表的键直接用 `(void*) jbc->name` 这份指针入表，所以表的键生命周期完全绑在 `meta` 上。`_jb_coll_release` 里只调 `jbl_destroy(&jbc->meta)` 而不单独释放 `name`，就是因为这两个指针是同一块内存的两个视图。

`dbid` 是从 `meta` 里读出来的 `id` 字段，写入 `jbc->dbid` 之后立刻用它去调 `iwkv_db(..., IWDB_VNUM64_KEYS, &jbc->cdb)` 打开文档库。`rnum` 从 nrecdb 读回来并冗余在内存里。`id_seq` 在装载时扫一遍集合库取第一个键作为自增水位（库里没有键时保持 0），这是上页讲过的计数之外的另一处状态恢复，本页只提它在装载阶段被回填，不展开自增语义。

### jbidx 子对象的还原形态

`struct jbidx` 是索引的内存节点，字段是 `next`、`rnum`、`jbc` 回指所属集合、`ptr`（解析后的 JSON 路径对象）、`idb`（索引逻辑库句柄）、`dbid`、`mode`、`idbf`。它挂在所属 `jbcoll` 的 `idx` 单链表上，头插追加。

打开时还原单个索引的函数是 `_jb_coll_load_index_lr`：一段 `i.<coldbid>.<idxdbid>` 键对应的 binn 值进来（`ptr`、`mode`、`idbf`、`dbid` 四个字段），它 `calloc` 一个 `jbidx`、把四个字段取齐（缺任意一个返回 `EJDB_ERROR_INVALID_COLLECTION_INDEX_META`）、把路径字符串用 `jbl_ptr_alloc` 解析成可比较对象、用存下来的 `idbf` 调 `iwkv_db` 打开索引库（标志对不上直接让整个打开失败）、从 nrecdb 取计数、头插进链。注意这里没有入哈希表的动作，索引从来不进 `mcolls`——`mcolls` 只按集合名索引集合，索引靠链遍历找，这是后面选索引那页的事。

### acquire 模式位与忙标志

`_jb_coll_acquire_keeplock2` 的第四个参数 `acm` 是两个位的或：`JB_COLL_ACQUIRE_WRITE` 为 `0x01`，决定拿到集合后加写锁还是读锁；`JB_COLL_ACQUIRE_EXISTING` 为 `0x02`，决定未命中时是拒绝还是新建。两个位正交组合：写且必须已存在（`ejdb_put`、`ejdb_del` 走这条）、读且必须已存在（普通 `ejdb_get` 与 join 解析走这条）、写且可新建（首次写入新集合走这条）、读且可新建（`ejdb_ensure_collection` 走这条）。薄包装 `_jb_coll_acquire_keeplock` 只接受布尔参数 `wl`，映射成 `JB_COLL_ACQUIRE_WRITE` 或 0，是给不需要「必须存在」语义的老调用点用的。

锁的层次有三层：句柄级读写锁 `db->rwl`、集合级读写锁 `jbc->rwl`，以及函数内部临时持有句柄读锁期间调用方还没有集合锁的时间窗。约束是「先有句柄锁、再有集合锁，永远这个顺序」，反过来会和 `_jb_db_release` 的销毁顺序冲突。`API_RLOCK` 与 `API_WLOCK` 宏还顺带做了 `ENSURE_OPEN` 检查，句柄没打开时直接返回 `IW_ERROR_INVALID_STATE`。

<figure class="wiki-viz" data-viz="ejdb-a03-create-sequence" data-kind="sequence-diagram" data-title="建集合时 jbl 元数据与 metadb 的往返：先 iwkv_new_db、再写 name/id 到 c.<dbid> 并带 IWKV_SYNC"></figure>

## 怎么实现的

### 第一步：打开时先建表，再装载，最后才标记 open

`ejdb_open` 的顺序是「补默认值 → 初始化句柄锁 → `iwhmap_create_str` 建 `mcolls` → `iwkv_open` → `_jb_db_meta_load` 装载 → 置 `open = true`」。`mcolls` 必须在装载之前建好，因为装载本身就要往表里 `iwhmap_put`。反过来如果装载失败走 `finish` 出口，`_jb_db_release` 会对已经部分填了的表调 `iwhmap_destroy`，靠 `_mcolls_map_entry_free` 把已入表的集合逐个释放；句柄指针还没交出去，调用方看不到半初始化状态。

注意 `mcolls` 的创建用的是 `RCB` 宏：失败就跳出口。`iwhmap_create_str` 返回空指针时走的是分配失败路径，句柄的 `mcolls` 字段保持 `0`，后续 `_jb_db_release` 里有 `if (db->mcolls)` 判空，不会二次解引用。

### 第二步：_jb_db_meta_load 的全扫与分拣

装载分两层。外层 `_jb_db_meta_load` 在 metadb 上全扫：先用 `IWKV_CURSOR_BEFORE_FIRST` 开游标、循环 `NEXT`，逐条读键值。分拣规则只有一条前缀比对：键以 `c.` 开头就装集合，不以 `c.` 开头就释放值跳过。命中 `c.` 后 `calloc` 一个空 `jbcoll`、把 `db` 回指填好、把值交给 `_jb_coll_init`，成功则继续扫下一条，失败则释放这个 `jbcoll`、释放键值并整段失败退出。

这一层不读任何 `i.` 键——所有索引元数据在这里被完整地跳过一次。这不是浪费：全扫的目的是「枚举集合」，而每个集合的索引要等集合对象建好之后按自己的前缀单独定位（省得在全扫里维护「当前正在装哪个集合、它的索引键出现没有」这种状态机）。代价是每个 `i.` 键在打开时被触碰两次（一次跳过、一次精确装载），收益是控制流简单、无状态可错。metadb 的物理顺序是降序字典序（上一页已讲透），所以全扫会先碰到全部 `i.` 键再碰到 `c.` 键——这正是「遇到非 `c.` 就停」写错时一条集合都装不上的原因，代码因此用的是「逐条判断、非 `c.` 跳过」，而不是「扫到第一条非 `c.` 收工」。

### 第三步：_jb_coll_init 的四段还原

`_jb_coll_init(jbc, meta_val)` 是每个集合的还原流水线，分四段，顺序写死：

1. **建集合锁**：`pthread_rwlock_init` 初始化 `jbc->rwl`，在 Linux 上还设 `PTHREAD_RWLOCK_PREFER_READER_NP` 属性。这把锁在对象整个生命周期里都存在，销毁时在 `_jb_coll_release` 里 `pthread_rwlock_destroy`。
2. **挂元数据文档**：如果入参 `meta_val` 非空（打开装载路径），用 `jbl_create_from_buf` 把那段字节包成 `jbc->meta`；如果入参为空（新建路径），`meta` 应该已经在外面建好直接挂在 `jbc->meta` 上。挂完立刻检查 `if (!jbc->meta)`，重复初始化返回 `IW_ERROR_INVALID_STATE`。
3. **调 `_jb_coll_load_meta_lr` 还原字段**：从 `meta` 里取 `name`（空名或缺失返回 `EJDB_ERROR_INVALID_COLLECTION_META`）、取 `id`（小于 1 或大于 `UINT32_MAX` 同样返回这个错误）、用 `IWDB_VNUM64_KEYS` 打开文档库 `cdb`、从 nrecdb 取 `rnum`、调 `_jb_coll_load_indexes_lr` 装索引链、最后开一个集合库游标取第一个键回填 `id_seq`（空库时保持 0）。
4. **入哈希表**：`iwhmap_put(db->mcolls, (void*) jbc->name, jbc)`。注意键是 `jbc->name` 这份指向 `meta` 内部的指针，不拷贝。到这一步为止，这个集合在进程内可见；前面三段无论哪段失败，对象都不进表，第四段失败时同样不进表（入表本身就是最后一步）。

`_jb_coll_load_meta_lr` 里有一个容易漏看的对称细节：`id` 的合法范围是 `[1, UINT32_MAX]`，而 1 与 2 恰好是保留库号。范围检查拦不住它们，真正拦住它们的是后面 `iwkv_db(..., IWDB_VNUM64_KEYS, ...)` 对库 1（标志 0 建的）做的标志校验——返回 `IWKV_ERROR_INCOMPATIBLE_DB_MODE`，整个打开失败。上一页已经讲过这条错误码的区分，这里只提醒：装集合时的失败点有一个是「标志不对」，它和「元数据格式不对」长得完全不同。

### 第四步：_jb_coll_load_indexes_lr 的 GE 定位

装单个集合的索引走「前缀定位」而不是全扫过滤。代码拼出形如 `i.<dbid>.` 的前缀缓冲（长度 `sz`，带溢出检查 `sz >= sizeof(buf)` 返回 `IW_ERROR_OVERFLOW`），用 `IWKV_CURSOR_GE` 以这个前缀开游标。GE 在降序表里的落点是「不小于前缀的键里键值最小的那个」，也就是该集合索引区间的一端；随后用 `PREV` 朝键值更大的方向回溯，逐条判断 `key.size > sz && !strncmp(buf, key.data, sz)`——严格长于前缀（后面至少还有索引库号数字）且前缀匹配才当作本集合的索引，取出值交给 `_jb_coll_load_index_lr`。

收敛条件是「走到 `IWKV_ERROR_NOTFOUND` 为止」，不是「前缀不匹配就停」：回溯途中会碰到别的集合的索引键（例如装库号 3 的集合时回溯到 `i.4.1`），前缀不匹配就释放键继续走，直到游标穷尽。两个 `NOTFOUND` 归一化点也值得记：GE 开游标本身返回 `NOTFOUND`（metadb 是空库时定位落到库尾块）直接置 0 跳出口；回溯走到尽头返回 `NOTFOUND` 同样置 0。索引装载的失败（字段缺失、标志不符、内存不足）则通过 `RCBREAK` 立刻中断，整条链不保留。

索引链是头插的，所以装载顺序与链上顺序互为逆序：物理上按文本升序走到的索引，最后在链上排在最后。上一页已经从 `ejdb_get_meta` 输出顺序的角度讲过这个后果，这里只补一句：当前会话里新建索引也是头插，所以「链序 = 创建倒序」在单次会话内成立，跨重开时库号跨十位会分岔。

### 第五步：acquire 的快路——持读锁查表

`_jb_coll_acquire_keeplock2` 进来先做参数校验：集合名为空、首字符为 NUL、或长度超过 `EJDB_COLLECTION_NAME_MAX_LEN`（255）任意一条命中就返回 `EJDB_ERROR_INVALID_COLLECTION_NAME`，此刻还没碰任何锁。这一步挡掉的是「超长名字拼键溢出」和「空名查表」两类坏输入。

校验通过后 `API_RLOCK` 拿句柄读锁（顺带 `ENSURE_OPEN`），然后 `iwhmap_get(db->mcolls, coll)` 查表。命中时按 `wl` 加集合读锁或写锁，成功则把对象写进出参 `*jbcp` 并返回（此刻句柄读锁保持持有，调用方解锁时走 `API_COLL_UNLOCK` 一并释放两把锁）。加锁失败（`pthread_rwlock_*lock` 返回非零）转成 `IW_ERROR_THREADING_ERRNO` 走 `finish` 出口并释放句柄锁错误 `rc` 非零时走 `finish` 统一释放句柄锁。

快路的意义是：绝大多数操作命中的都是已存在的集合，它们全程只拿句柄读锁、永不升级写锁，多个线程可以同时在快路上查表、再按各自需要的集合锁粒度并行工作。句柄读锁在这里真实的作用不是「保护表不被改」——表在读锁下可以被别的线程的写锁路径改吗？不可以，写锁路径拿的是写锁，和读锁互斥，所以快路查表确实是在表不变的前提下做的。但它也确实只是「读锁」，因为建集合是少数派事件，不值得每次操作都拿写锁。

### 第六步：acquire 的慢路——放读锁、升写锁、二次检查

未命中时函数先 `pthread_rwlock_unlock(&db->rwl)` 释放读锁，然后做两个前置判断：句柄是只读打开（`db->oflags & IWKV_RDONLY`）或调用方要求已存在（`acm & JB_COLL_ACQUIRE_EXISTING`），任意一条成立就直接返回 `IW_ERROR_NOT_EXISTS`。注意此刻已经没有任何锁在手上了，直接返回是安全的——它不碰表、也不碰文件。

两个判断都不成立才 `API_WLOCK` 拿句柄写锁，然后**再查一遍表**（`iwhmap_get` 第二次）。这就是双重检查的第二重：如果两个线程同时第一次写同一新集合，线程 A 在快路未命中、走完慢路建库入表之后，线程 B 在慢路二次检查时必然命中 A 入表的那个对象，于是 B 直接加集合锁返回、不会再建第二个库。没有这一查，并发建库就会得到两个 `jbcoll`、两份元数据互相覆盖，文档写进哪一份全看时序。

二次命中和快路命中的处理完全一样：加集合锁、写出参、返回。二次也未命中，才进入真正的建库段。需要强调的是：句柄写锁覆盖了整个建库段（`iwkv_new_db`、写元数据、`_jb_coll_init`、入表），所以建库期间没有任何其他线程能查表或新建别的集合——别的集合名的建库也被串行化了。这是这段代码的代价，也是它最简单的正确性证明：简单到不需要论证「第二个线程会不会插进来」。

### 第七步：建库段——先建库、再写键、最后初始化

建库段在持有句柄写锁的前提下依次做五件事，每件事的失败出口都由 `create_finish` 标签统一回滚：

1. `iwkv_new_db(db->iwkv, IWDB_VNUM64_KEYS, &dbid, &cdb)`：分配新库号并建出空文档库。集合库一律用 `IWDB_VNUM64_KEYS`，与装载时打开 `cdb` 的标志严格对称，用错标志会在重开时被 `iwkv_db` 的标志校验拦下。
2. `calloc` 一个空 `jbcoll`，失败直接跳回滚（此时 `cdb` 已建，回滚里会销毁它）。
3. `jbl_create_empty_object(&meta)` 建空 binn 对象，`jbl_set_string(meta, "name", coll)` 与 `jbl_set_int64(meta, "id", dbid)` 填两个字段。注意这里的 `coll` 是调用方传进来的原始字符串，`name` 字段存的就它，入表键将来取的也是从这份文档里读出来的那份字符串（值相同、指针不同）。
4. `_jb_jbl_serialize_alloc` 把文档序列化成字节缓冲，拼 `c.<dbid>` 键（带 `snprintf` 截断检查，溢出返回 `IW_ERROR_OVERFLOW`），`iwkv_put(db->metadb, &key, &val, IWKV_SYNC)` 同步落盘。
5. 把 `meta`、`db` 挂到 `jbcoll` 上，调 `_jb_coll_init(jbc, 0)`（入参为空表示元数据文档已在 `jbc->meta` 里，不需再从字节包一遍）。`_jb_coll_init` 会把这个集合走完第四段（读 name 与 id、按库号再打开一次文档库、读计数、装索引链——新建集合的索引链此刻是空的）、最后入表。

第 5 步有个容易错过的点：`_jb_coll_init` 内部会再次调 `iwkv_db` 打开刚建好的文档库（库已存在，走的是校验路径不是新建路径）。这不是重复劳动，是装载与新建共用同一条还原流水线的必然结果——代价是多一次句柄获取，收益是两条路径的语义自动保持一致，任何一处字段顺序的改动都同时惠及两边。

`_jb_coll_init` 失败时（最可能的现实诱因是内存不足或锁初始化失败）代码在 `create_finish` 之前先执行 `iwkv_del(db->metadb, &key, IWKV_SYNC)` 把第 4 步刚写的 `c.<dbid>` 删掉。这一删很关键：键已经落盘了，初始化失败就必须把键删掉，否则下次打开会看到一条装不起来的集合元数据，整个打开失败（`_jb_db_meta_load` 的任何一个集合失败都整段退出）。

### 第八步：create_finish 的回滚清单

`create_finish` 标签在 `rc != 0` 时做四件事：释放序列化缓冲 `val.data`、销毁 `meta` 文档、销毁新建的 `cdb`、把 `jbc->meta` 置 0（注明 `// meta was cleared`，避免 `_jb_coll_release` 二次销毁同一份文档）后释放 `jbcoll` 本身（连带销毁它刚建的集合锁）。成功时则按 `wl` 给新集合加对应的集合锁、写出参 `*jbcp`。

还有两个边角要拆开说：

- **第 2 步 `calloc` 失败时 `cdb` 已经建了**，回滚里 `iwkv_db_destroy(&cdb)` 把空库销毁掉，库号随之回收——下次建库可能拿到同一个库号（`iwkv_new_db` 的语义是「当前最大加一」类分配，具体看 iwkv 实现）。这一步失败在正常机器上几乎不会发生，但代码对它的处理是完整的。
- **`_jb_coll_init` 本身可能已经入表成功才失败**吗？不会。`_jb_coll_init` 的入表是最后一行，它前面的失败都发生在入表之前；入表那行的 `iwhmap_put` 失败时对象没有进表。所以回滚不需要再处理「从表里摘下来」——这一点和删集合时要 `iwhmap_remove` 完全不同，删路径要摘表是因为对象已经在表里活过。

`finish` 标签还有一个收尾细节：`rc` 非零时无条件 `pthread_rwlock_unlock(&db->rwl)`。因为快路命中成功和慢路成功都保持着句柄锁（调用方负责解锁），而只有失败时才需要在这里释放——成功路径的锁所有权随出参一起交给了调用方。

### 第九步：ensure_collection 的薄封装与锁的交还约定

`ejdb_ensure_collection(db, coll)` 的实现只有三行：以读模式调 `_jb_coll_acquire_keeplock` 拿到对象（注意是读模式加集合读锁），立刻 `API_COLL_UNLOCK` 解锁两把锁，返回 acquire 的结果。它的语义是「确保集合存在」：命中快路只多一次查表，未命中走慢路建库，已存在则什么都不做。

为什么用 acquire 而不直接查表？因为查表和建库是不可分割的一步——先查、没有再建，在两个线程「先查后建」的间隙里会建出两个库。`ensure_collection` 借用 acquire 的句柄写锁段把这一步做成原子的，调用方不需要自己去协调「查和建之间」的窗口。API 层面对它的定位是给管理面（比如建表脚本、测试夹具、迁移工具）在真正写数据之前先把集合占位，免得第一笔写入时才发现名字写错——建集合本身只写一条元数据键，无文档副作用，失败也只是返回错误码。

解锁约定值得完整说一遍，因为这是后面每一页都要用到的肌肉记忆：凡是经 acquire 出来的对象，调用方用完必须先解集合锁再解句柄锁（`API_COLL_UNLOCK` 宏的展开就是这个顺序），顺序反过来会破坏「句柄锁保护表结构、集合锁保护集合内容」的层次。`ensure_collection` 自己就是标准示范：拿对象 → 调 `API_COLL_UNLOCK(jbc, rci, rc)` → 返回。

<figure class="wiki-viz" data-viz="ejdb-a03-open-load-state" data-kind="state-diff" data-title="新建成功与中途失败时的 jbcoll 所有权：失败分支删除刚写的元数据键并销毁 cdb"></figure>

## 一次操作里数据怎么变

场景：句柄里已经有 `notes`（库号 3）与 `tags`（库号 4）两个集合，`notes` 上有一个 `/title` 唯一索引（索引库号 5）。应用线程第一次往全新集合 `drafts` 写文档，紧接着另一个线程也第一次写 `drafts`。下面把这两次 acquire 的每一步状态摊开。

### 第一次写 drafts：走完慢路

| 步 | 动作 | 句柄锁 | mcolls 哈希表 | metadb | 新集合对象 |
|---|---|---|---|---|---|
| 0 | 起点 | 无人持有 | `notes→jbc3`、`tags→jbc4` | `c.3`、`c.4`、`i.3.5` | 不存在 |
| 1 | `API_RLOCK` + `iwhmap_get(drafts)` | 读锁 | 未命中 | 未动 | 尚无 |
| 2 | 放读锁 → 检查 `IWKV_RDONLY` 与 `EXISTING` | 无锁 | 未动 | 未动 | 尚无 |
| 3 | `API_WLOCK` + 二次 `iwhmap_get` | 写锁 | 仍未命中 | 未动 | 尚无 |
| 4 | `iwkv_new_db` | 写锁 | 未动 | 未动 | `cdb` 已建（库号 6），`jbc` 已 `calloc` |
| 5 | 建 `meta`（name=drafts, id=6）→ 序列化 → `iwkv_put(c.6, IWKV_SYNC)` | 写锁 | 未动 | 多一条 `c.6` | `meta` 已挂到 `jbc->meta` |
| 6 | `_jb_coll_init(jbc, 0)`：建锁、读 name/id、开 `cdb`、读计数（0）、装索引（空）、`iwhmap_put` | 写锁 | 多一条 `drafts→jbc6` | 未动 | 对象完整入表 |
| 7 | 加集合写锁（`wl` 为真）→ 返回 | 写锁+集合写锁 | 三条 | 三条 | 交给调用方写文档 |

第七步之后句柄写锁和集合写锁都归调用方（put 操作）。put 结束时 `API_COLL_UNLOCK` 先解集合锁、再解句柄锁——句柄锁的释放点在 put 的收尾里，不在本页的 acquire 里。

### 第二次写 drafts：命中快路或二次命中

第二个线程在第一步时点上会出现两种情况，取决于时序：

- **若它在第一线程建库时就已经在 `iwhmap_get` 快路里等读锁**：第一线程持有写锁期间这个线程被阻塞在 `API_RLOCK`；第一线程释放锁后它拿到读锁、查表命中 `drafts→jbc6`，直接走快路返回，不进慢路。
- **若它在第一线程建库之后才启动 acquire**：同样读锁查表命中，走快路返回。

还有第三种时序是双重检查真正为之存在的：两个线程**同时**在快路未命中、同时走到慢路。线程 A 拿到句柄写锁建库入表、返回并释放句柄锁；线程 B 拿到句柄写锁后做二次 `iwhmap_get`——这次查到了，B 直接加集合锁返回。没有这一次二次检查，B 会再建一遍库，得到库号 7 的第二个 `jbcoll` 覆盖 `c.7` 的键，`drafts` 这个名字在表里指向其中一份、文档却可能写进另一份的 `cdb` 里——从此这个集合的数据被劈成两半，一半永远查不到。

### 打开装载时同一张表的长法

换场景：进程重启，重新 `ejdb_open` 同一个文件。表从空开始长：

| 步 | 动作 | mcolls | 备注 |
|---|---|---|---|
| 0 | `iwhmap_create_str` 建空表 | 空 | 还没装任何集合 |
| 1 | `_jb_db_meta_load` 开 `BEFORE_FIRST` 游标 | 空 | 先碰到全部 `i.` 键，逐条跳过 |
| 2 | 碰到 `c.4`（tags）：`_jb_coll_init` 还原并入表 | `tags→jbc4` | 入表时已顺带装完 tags 的索引链 |
| 3 | 碰到 `c.3`（notes）：同上 | 两条 | notes 的 `/title` 索引在自己的步里按 `i.3.` 前缀装回 |
| 4 | 碰到 `c.6`（drafts）：同上 | 三条 | `drafts` 的 `rnum` 从 nrecdb 读到当时的值 |
| 5 | 全扫结束，`db->open = true` | 三条 | 此后所有 acquire 都走快路 |

注意第 2、3 步的顺序是文件物理顺序决定的（降序字典序），不是库号序也不是创建序。`ejdb_get_meta` 的 `collections` 数组正是按这张表的迭代顺序拼的，也就是哈希序——上一页已经讲过它不稳定，本页只补一句：它的不稳定源头就是这张表迭代时只保证「曾经入表过」，不保证任何顺序。

### 失败时状态怎么变

假设第一步建 `drafts` 时在第 6 步的 `_jb_coll_init` 里失败（比如内存不足导致 `_jb_coll_load_meta_lr` 里的 `iwkv_db` 返回错误）：`create_finish` 分支先 `iwkv_del(metadb, c.6, IWKV_SYNC)` 把第 5 步写的元数据删掉，再销毁 `cdb` 释放空库，销毁 `meta`、释放 `jbcoll`（连带销毁它刚建的集合锁），最后释放句柄写锁并返回错误码。此时 `mcolls` 没有 `drafts` 条目，metadb 没有 `c.6`，库 6 被销毁——文件里没有任何残留。下一次再写 `drafts` 会走一遍全新慢路，可能拿到同一个库号 6 重新建。如果失败发生在第 4 步的 `iwkv_new_db` 之后、`calloc` 之前（第 2 步那种），`create_finish` 只销毁 `cdb` 和释放空的序列化缓冲，同样不留残留。

## 关键取舍

### 取舍一：双重检查换掉一把大写锁，只为常见的读多写少

每次操作都拿句柄写锁会怎样：所有集合的 acquire 全部串行化，不同集合之间的写操作也互相等待，吞吐直接塌一半以上。`_jb_coll_acquire_keeplock2` 用「读锁快路 + 写锁慢路 + 二次检查」把绝大多数 acquire 降级成读锁操作，代价是慢路代码完整地复制了一遍「查表、加集合锁」的逻辑（快路与二次命中各一份），以及需要论证「放读锁再升写锁的窗口不会出事」——论证的支点是二次检查那一查。

放弃的替代方案是「快路不查表、写锁全程持有」：正确性简单，但多集合并发场景下每一次 get 都要排队等写锁。代码选择的是「多写一份重复逻辑，换掉每操作一次写锁的等待」。**用重复代码换并发度，是这段函数的核心决策。**

### 取舍二：入表键用指向 meta 内部的指针，代价是名字生命周期绑死元数据文档

`iwhmap_put` 的键直接传 `jbc->name` 指针，不拷贝字符串。收益是零分配、零拷贝，而且改名时只需要换表里的键指针（`iwhmap_rename` 加 `jbc->name` 赋值），不需要重新分配字符串。代价是 `name` 的生命周期从「独立字符串」退化成「`meta` 文档的内部视图」：任何改 `meta` 所有权的地方（改名、释放、失败回滚）都必须把顺序写对，反了就是 use-after-free。改名路径的顺序（先 `iwhmap_rename`、再 `jbc->name = new_name`、再销毁旧 `meta`）正是为这条约束服务的。另一个代价是调用方传进来的 `coll` 字符串与表里存的键不是同一块内存——新建路径里 `meta` 里存的是副本，入表用的是副本里的指针，调用方传进来的原件随时可以释放，互不影响。

### 取舍三：_jb_coll_init 共用装载与新建两条路径，代价是新建多一次开库

打开装载和首次新建最终都汇流到 `_jb_coll_init`：新建路径调它时 `meta` 已经建好，它还要走一遍「读 name 与 id、按库号打开 `cdb`、读计数、空索引链」——其中「按库号打开 `cdb`」在新建场景里是对刚 `iwkv_new_db` 出来的库再调一次 `iwkv_db` 走校验路径，是一次冗余的句柄获取。放弃这个复用、给新建路径写一套精简的初始化，需要维护两份字段顺序和失败处理，任何一处改动都要改两遍。**用一次多余的开库调用，换掉「两条路径语义分叉」的长期风险**——新建和装载的差别只剩「meta 从哪来」，其余全部同构。

### 取舍四：建库全程持句柄写锁，代价是建一个集合时别的集合也被卡住

建库段不分阶段释放句柄写锁：`iwkv_new_db` 到入表之间，任何其他 acquire（包括对已有集合的快路查表）都要等这把写锁。新建集合是低频事件（进程生命周期里至多几次到几十次），这个代价可以接受；放开它就意味着要给「半建集合在表里可见吗」「建库中的集合被别的线程查到时等还是报错」写一整套状态机。代码选的是「串行化建库、用短暂的全局阻塞换状态简单」。与取舍一合起来就是完整的并发图景：常见路径是读锁快路（取舍一的收益），罕见路径是写锁慢路全程串行（取舍四的代价），频次分布替这个取舍做了背书。

## 边界与常见误解

**误解一：以为两个线程首次写同一集合会建出两个库。** 不会。快路两次查表之间虽然放了读锁，但慢路在写锁下有第二次 `iwhmap_get`：第一个线程建库入表之后，第二个线程在慢路里二次检查必然命中，复用已有对象。双重检查的第二查就是为这件事存在的——如果只有前置的「只读或已存在」两个判断、没有二次查表，并发建库才真的会重复建。

**误解二：以为 acquire 命中后拿到的是裸对象、锁自己再加。** 不是。acquire 的语义是「返回时两把锁都已在手」：句柄锁（读或写）在快路/二次命中时持有、慢路新建成功时尚在写锁状态，集合锁在函数尾按 `wl` 加好。用完必须先解集合锁再解句柄锁（`API_COLL_UNLOCK`），反过来解会破坏锁的层次不变量。把 acquire 当成普通查表函数、拿了对象自己加锁，等于在中间窗口里裸奔——表随时可能被别的线程改。

**误解三：以为 `mcolls` 的键是外部传入的集合名字符串。** 不是。新建路径里，表键用的是 `jbc->name`，它指向 `meta` 文档内部那段 `name` 字符串存储，而不是调用方传进来的 `coll` 参数（那份只是被 `jbl_set_string` 抄进了文档）。装载路径同样如此：键指针是从文件字节包成的 `meta` 里取出来的。直接结果是：调用方传进来的 `coll` 缓冲随时可以释放、改写，不影响表；但反过来，`meta` 文档一旦被销毁、或改名时换了 `jbc->name`，原来的键指针立刻失效甚至变成悬空指针——改名的那几行顺序一字不能错。

**误解四：以为打开时索引元数据在 `_jb_db_meta_load` 全扫里顺带装好。** 不是。全扫只分拣 `c.` 键，每个集合的索引是在 `_jb_coll_init` 调 `_jb_coll_load_indexes_lr` 时按 `i.<dbid>.` 前缀另外定位装载的——索引键在打开时被碰两次（全扫时跳过一次、装载时读一次）。把全扫理解成「一趟全装完」会推导出「索引装载失败不影响集合装载」，而实际上装载任意一个索引失败都会让整个打开失败，集合链不保留。

**误解五：以为 `ejdb_ensure_collection` 是「查一下有没有、没有就建」的普通两步操作。** 不是两步，是 acquire 的一步原子操作。它走的是 `_jb_coll_acquire_keeplock(db, coll, false, ...)` 再解锁——「查不查得到、建不建库」全过程在句柄锁的保护段里完成，两个线程同时 ensure 同一个新名字也不会建出两个库。自己在外面写「先 get 试探、失败再 put 建库」是两步操作，在并发下必出重复建库——这正是 acquire 封装存在的理由。

**误解六：以为未命中慢路一定会新建。** 不会。未命中后先判两个拒绝条件：句柄只读打开（`IWKV_RDONLY`）或调用方带了 `JB_COLL_ACQUIRE_EXISTING`（要求集合必须已存在），任意一个成立就直接返回 `IW_ERROR_NOT_EXISTS`，连句柄写锁都不拿。`ejdb_put` 这类「写但必须已存在」走的是这个出口；普通 get 的未命中慢路根本不该出现——它在快路未命中时就会在这一步被拒绝，不会落到建库段。

**误解七：以为建库失败时文件里会留一条没写完的元数据。** 不会留，但理由不是「写了个事务」。建库失败回滚在 `create_finish` 里显式 `iwkv_del(metadb, c.<dbid>, IWKV_SYNC)` 把刚写的那条元数据删掉，再销毁空库和内存对象。第 4 步写的 `c.<dbid>` 与回滚删的 `c.<dbid>` 用的是同一个键缓冲（`keybuf`），所以回滚精准对应那一次写。半建状态在文件里不存在，残留的只有已分配后被销毁的库号——下次建库可能复用这个库号，但内容从零开始，不会有脏数据。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/ejdb2.c` | `_jb_coll_acquire_keeplock2` | 入口：快路读锁查表、慢路放锁升级写锁、二次检查、新建分支 |
| `src/ejdb2.c` | `_jb_coll_acquire_keeplock` | 薄包装：布尔 `wl` 映射为 `JB_COLL_ACQUIRE_WRITE` |
| `src/ejdb2.c` | `_jb_coll_init` | 四段还原流水线：建锁、挂 meta、调装载、入表 |
| `src/ejdb2.c` | `_jb_coll_load_meta_lr` | 从 meta 取 `name`/`id`、开 `cdb`、读计数、装索引、回填 `id_seq` |
| `src/ejdb2.c` | `_jb_coll_load_indexes_lr` | `i.<dbid>.` 前缀 GE 定位加 PREV 回溯 |
| `src/ejdb2.c` | `_jb_coll_load_index_lr` | 四字段取齐、`jbl_ptr_alloc` 还原路径、按 `idbf` 开索引库、头插 |
| `src/ejdb2.c` | `_jb_db_meta_load` | 全扫 metadb 按 `c.` 分拣、逐集合 `_jb_coll_init` |
| `src/ejdb2.c` | `_mcolls_map_entry_free` | 表销毁回调：转调 `_jb_coll_release` 只释放值 |
| `src/ejdb2.c` | `ejdb_ensure_collection` | 公开别名：读模式 acquire 后立即解锁 |
| `src/ejdb2_internal.h` | `struct ejdb` | 句柄字段 `mcolls` 的位置 |
| `src/ejdb2_internal.h` | `struct jbcoll` | 集合对象：`dbid`、`name`、`cdb`、`meta`、`idx`、`rnum`、`rwl`、`id_seq` |
| `src/ejdb2_internal.h` | `struct jbidx` | 索引节点：`ptr`、`mode`、`idbf`、`dbid`、`idb`、`rnum`、`jbc`、`next` |
| `src/ejdb2_internal.h` | `JB_COLL_ACQUIRE_WRITE` | acquire 模式位 `0x01`：加集合写锁 |
| `src/ejdb2_internal.h` | `JB_COLL_ACQUIRE_EXISTING` | acquire 模式位 `0x02`：未命中直接拒绝 |
| `src/ejdb2.h.in` | `EJDB_COLLECTION_NAME_MAX_LEN` | 集合名长度上限 255 |
| `src/ejdb2.h.in` | `ejdb_ensure_collection` | 公开契约声明 |
| `src/tests/ejdb_test1.c` | `ejdb_ensure_collection` | 测试里调用公开别名建集合 |

## 参考

- [EJDB2 官方仓库](https://github.com/Softmotions/ejdb)：`src/ejdb2.c` 与 `src/ejdb2_internal.h` 覆盖了本文全部符号。
- [IOWOW 存储引擎](https://github.com/Softmotions/iowow)：`iwhmap` 哈希表与 `iwkv` 的 `IWKV_CURSOR_GE` 游标、`IWDB_VNUM64_KEYS` 标志都在这一层。
- [iowow 的 iwhmap 公共头](https://github.com/Softmotions/iowow/blob/master/src/iwhmap.h)：`iwhmap_create_str`、`iwhmap_get`、`iwhmap_put` 等字符串键哈希表 API 的权威定义。

## 与主核 / AI 的关系

主核的集合（表）解析是 catalog 表加系统视图：名字是字符串、每次解析都要查表、所有权在 catalog 行上；ejdb 的集合解析是进程内的一张字符串哈希表加「取对象即取锁」协议。这里有四条值得带走的对照：

1. **「查表」与「取锁」永远不要分两步。** ejdb 的 `_jb_coll_acquire_keeplock2` 把查表和加锁绑在一个句柄锁段里完成，慢路靠二次检查收口；任何「先查一下在不在、再加锁用」的两步写法，在并发下都有一个别人插进来的窗口。给 agent 设计工具注册表或会话表时，查与锁必须在同一个临界区里。
2. **缓存的键要指着值内部活着的东西，就要把所有权写在脸上。** `mcolls` 的键直指 `meta` 文档内部字符串，零拷贝换来的是「meta 一死、键就悬空」的隐形约束，靠注释和改名路径里小心的三行顺序维持。设计缓存时，键是独立副本还是借用视图，必须在类型或命名上说清，不能靠读代码时悟。
3. **「确保存在」是一个原子操作，不是「查 + 建」脚本。** `ejdb_ensure_collection` 借 acquire 的写锁段把 ensure 做成原子的；调用方自己拼的两步版在并发下必重复建。任何「ensure」型 API 都应该在实现方原子化，而不是推给调用方拼。
4. **两种初始化路径的统一点要显式。** 打开装载与首次新建共用 `_jb_coll_init`，差异只剩「meta 从哪来」。共用流水线自动保证两条路径字段顺序、失败语义一致，代价是一次冗余开库。设计双路径初始化（恢复与新建）时，先找汇流点，再谈优化——汇流点就是正确性证明的支点。

