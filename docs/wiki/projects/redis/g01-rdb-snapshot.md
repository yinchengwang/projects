---
project: redis
feature: rdb-snapshot
page_type: feature
schema_version: 2
refs:
  - path: src/rdb.c
    symbols: [rdbSave, rdbLoad]
---

# RDB 快照格式与落盘

<figure class="wiki-viz" data-viz="redis-g01-rdb-snapshot" data-kind="flow-chart" data-title="# RDB 快照格式与落盘"></figure>

## 一句话职责

`rdbSave` 把整个数据集在某一时刻序列化成一份自描述的二进制快照并原子地替换到磁盘上，`rdbLoad` 把这样一份快照读回内存、还原成数据集。

## 先讲个场景

一次 `BGSAVE`：父进程 `redisFork(CHILD_TYPE_RDB)`，子进程拿到一份写时复制的内存视图，在 `rdbSave` 里先 `startSaving`，再把数据写到 `temp-<pid>.rdb`：开头 `REDIS0017` 九个字节，接着几条 AUX（`redis-ver`、`redis-bits`、`ctime`、`used-mem`），`SELECTDB 0` 与 `RESIZEDB` 两个数字，然后逐键写「类型字节 + 键 + 值」——一个字符串键就是类型字节 `0` 加整数编码或长度加字节；一个 10 万成员的有序集合写 `RDB_TYPE_ZSET_2`，元素数之后从**大到小**逐个写成员与 8 字节二进制 double 分值。全部写完写 `EOF`（`255`）与 8 字节 CRC64，`fflush`/`fsync`/`fclose` 之后 `rename` 覆盖目标文件、`fsync` 目录，父进程收到子进程退出码后 `server.dirty = 0`、`lastsave = now`。

读回来的路径正好相反，逐字节把 opcode 流解回去：读到 `SELECTDB` 切库、`RESIZEDB` 拿到键数与过期数（稍后 `dbExpand`）、`AUX` 里 `redis-ver`/`ctime`/`used-mem` 只打日志或记下来的元信息；遇到一个键就先把属性 opcode（`EXPIRETIME_MS`、`IDLE`、`FREQ`）累积成「给下一个键用的修饰」，再读类型字节决定是整数特殊编码、LZF 压缩还是原始字节；全部键读完读到 `EOF`，再用 `rdbLoadLen` 那样的大端 8 字节读 CRC64，跟 `rdb->cksum` 对比。如果这份快照的 `ZSET_2` 在内存里读回来是个大的有序集合，写盘时是 B+ 树逐成员写，读回后按阈值收敛成 btree；读回一个小的 listpack 则整块还原。

## 数据结构长什么样

### 文件的三层结构

```
[9 字节]  REDIS0017
[AUX]     opcode 250 + 两个字符串（redis-ver / redis-bits / ctime / used-mem / aof-base ...）
...
[SELECTDB]  opcode 254 + 库号（rdbSaveLen 长度编码）
[RESIZEDB]  opcode 251 + 键数 + 过期键数（两个长度）
  [键1]    [可选 EXPIRETIME_MS 252 + 毫秒] [可选 IDLE 248 + 秒] [可选 FREQ 249 + 1 字节] [可选 KEY_NOEVICT 241] [TYPE][KEY][VALUE]
  [键2]    ...
...
[EOF]       opcode 255
[8 字节]    CRC64（校验关闭时写 0）
```

`TYPE` 是一个字节：对象类型在 0..；控制指令在 241..255（`KEY_NOEVICT 241`、`HASH_TEMPLATE 242`、`KEY_META 243`、`SLOT_INFO 244`、`FUNCTION2 245`、`FUNCTION_PRE_GA 246`、`MODULE_AUX 247`、`IDLE 248`、`FREQ 249`、`AUX 250`、`RESIZEDB 251`、`EXPIRETIME_MS 252`、`EXPIRETIME 253`、`SELECTDB 254`、`EOF 255`）。属性 opcode（过期、IDLE、FREQ、NO-EVICT、KEY_META）不产生数据，只修饰**下一个**键；读侧用变量累积它们，遇到类型字节才落地并重置。

### 长度与字符串的编码

长度层 `rdbSaveLen` 看大小选形态：`< 1<<6` 一个字节（高两位 `00`，低六位长度）；`< 1<<14` 两个字节（高两位 `01`）；`≤ UINT32_MAX` `0x80` 后跟 4 字节大端；更大 `0x81` 后跟 8 字节大端。高两位为 `11`（`RDB_ENCVAL = 3`）时不跟长度，低六位是「特殊编码」：`RDB_ENC_INT8 = 0`、`RDB_ENC_INT16 = 1`、`RDB_ENC_INT32 = 2`、`RDB_ENC_LZF = 3`。字符串层 `rdbSaveRawString`：≤11 字节先试整数编码（int8 2 字节 / int16 3 字节 / int32 5 字节）；`rdb_compression` 打开且 >20 字节时试 LZF 压缩；都不行就 `[rdbSaveLen(len)][原始字节]`。`rdbSaveStringObject` 对 `OBJ_ENCODING_INT` 对象直接 `rdbSaveLongLongAsStringObject`（已经在内存里是整数就不解码再编码）。

### 类型字节与内存编码

`rdbSaveObjectType` 是映射表：字符串 → `RDB_TYPE_STRING`；列表（quicklist 与 listpack）→ `RDB_TYPE_LIST_QUICKLIST_2`；集合按编码 intset / 普通 SET / `SET_METADATA`（带成员过期）/ listpack / `SET_LISTPACK_EX`；有序集合 listpack → `ZSET_LISTPACK`，**skiplist 与 btree 都写 `ZSET_2`**；哈希按编码 listpack / listpack_ex / 普通 / `HASH_METADATA` / 模板四种；流固定 `RDB_TYPE_STREAM_LISTPACKS_5`；模块 `RDB_TYPE_MODULE_2`。落到文件的字节与内存编码并非一一对应：`ZSET_2` 后面的数据决定是跳表还是 B+ 树，load 时统一走 `zsetConvertAfterBulkInsert` 收敛编码（小集合成 listpack，大集合成 btree）。


### 为什么要有「给下一个键的属性」这种写法

RDB 里过期时间、LRU 空闲秒数、LFU 频率、NO-EVICT 标记、模块元数据都是**键级属性**，它们不是键的一部分，而是先于键写出的一串 opcode。这样设计的好处是：新属性可以随时追加成新的 opcode，旧版本的读程序遇到不认识的属性 opcode 会按「未知类型」报错（属性是必须认识的），而 AUX 字段契约负责「必须忽略」的兼容性。写侧 `rdbSaveKeyValuePair` 的顺序固定为：过期 → LRU → LFU → NO-EVICT → 模块元数据 → 类型 → 键 → 值；读侧遇到属性 opcode 只设置局部变量（`expiretime`、`lru_idle`、`lfu_freq`、`kvSpec`），遇到真正的类型字节才 `rdbLoadObject` 并把键加入库，然后把这些局部变量重置、进入下一条。

### 流对象在 RDB 里的形态

流的序列化不是逐条条目写，而是`rdbSaveLen(raxSize(s->rax))` 之后逐块写「16 字节大端的 master ID（rax 键）+ listpack 整个 blob」，然后 `rdbSaveLen(s->length)`、`last_id.ms/seq`、`first_id.ms/seq`、`max_deleted_entry_id.ms/seq`、`entries_added` 各用 `rdbSaveLen`，再写组数、每组（组名、`last_id`、`entries_read`、`rdbSaveStreamPEL(cg->pel, 1)`、消费者及其 PEL 只写 ID、NACK 区的计数与 ID）；末尾还有 IDMP 配置（`idmp_duration`、`idmp_max_entries`、条目、`iids_added`、`iids_duplicates`）。加载时先读 listpack 块并用 `streamValidateListpackIntegrity(lp, lp_size, deep)` 校验，再重建条目的 master entry 与模板。流是唯一把整个 radix tree 的块原样写出的类型——因为 rax 的分块本身就是按 ID 有序的，重建时按 `rdbSaveRawString` 读回每块的 key 再插进新树即可。

### 三种长度形态的数据举例

一个「长度 10 的字符串」在文件里是：字符串长度用 `rdbSaveLen(10)` 写成单字节 `0x0A`（高两位 `00`，低六位 10），紧跟那 10 个字节；一个 `-200` 的整数则不需要长度，直接 `(RDB_ENCVAL<<6)|RDB_ENC_INT16`（首字节 `0xC1`）加 2 字节小端；一个 100000 字节的不可压缩字符串写 `RDB_64BITLEN` 字节 `0x81` + 8 字节大端 `0x00000000000186A0`。读侧 `rdbLoadLenByRef` 用一个 switch 去识别这些形态，`rdbLoadLen` 遇到读不到就回 `RDB_LENERR`。


## 机制是什么


RDB 是 Redis 的全量快照格式，文件内容是一条 opcode 流：开头 9 字节是魔数 `REDIS` 加四位版本号（`src/rdb.h` 里 `RDB_VERSION` 定义为 17，因此实际写出的是 `REDIS0017`），中间是若干「单字节 opcode + 变长参数」，结尾是一个 EOF opcode 与 8 字节的 CRC64 校验和。

格式叠了三层，缺一层就读不懂：

- **opcode 层**——`rdbSaveType` 写一个字节，`rdbLoadType` 读一个字节。同一个字节空间既表示对象类型（字符串、列表、集合……），也表示控制指令（选库、写过期时间、EOF 等）。
- **长度层**——`rdbSaveLen` 把长度压成 6 位、14 位、32 位、64 位四种形态，读侧按首字节高两位判形态：6 位以下占 1 字节，14 位以下占 2 字节，32 位以内占 1+4 字节，更大占 1+8 字节。
- **字符串层**——`rdbSaveRawString` 决定一段字节是按整数编码存、按 LZF 压缩存，还是按「长度 + 原始字节」原样存。

落盘不是直接写目标文件。`rdbSave` 先写 `temp-<pid>.rdb`，成功后再 `rename` 到目标路径，最后 fsync 目录；源码注释写明理由是「Use RENAME to make sure the DB file is changed atomically only if the generate DB file is ok」。目标路径上于是要么是上一份完整快照，要么是这一份完整快照，不会留下半截文件。

读回路径分四层：`rdbLoad` → `rdbLoadWithEmptyFunc` → `rdbLoadRio` → `rdbLoadRioWithLoadingCtx` → `rdbLoadRioWithLoadingCtxInternal`，最后一层才是逐 opcode 解析的循环。

本页只讲快照本身的序列化与反序列化。写命令的追加日志是 AOF（g02），把快照传给副本的传输协议属于复制（h01）。

### 为什么 RDB 是「opcode 流」而不是定长记录

Redis 的键值结构在内存里编码变化多（字符串可能是整数编码、列表可能是 listpack 或 quicklist、集合有五种编码……），而落盘格式需要能被旧版本的服务器部分读懂、又能给新类型留扩展位。于是格式设计成一个单字节的 opcode + 变长参数流：opcode 同时表示「对象类型」与「控制指令」（选库、过期时间、EOF 等），参数用自描述的四种长度编码与字符串编码，未知 opcode/AUX 字段按契约忽略或报错。读侧就是 `while (1) { type = rdbLoadType(); switch/if 处理控制 opcode; 否则 读键 + 读值 + 入库; }` 的主循环。`rdbSaveLen` 把长度压成六/十四/三十二/六十四位四种形态（首字节高两位判形态）；`rdbSaveRawString` 把一段字节压成「整数特殊编码 / LZF 压缩 / 长度 + 原始字节」三选一。三层叠在一起，读侧从外到内逐层解。

### 原子替换与 CoW

`rdbSave` 不是直接覆盖目标文件：先写 `temp-<pid>.rdb`，成功 `fflush`/`fsync`/`fclose` 后才 `rename`，然后 `fsyncFileDir` 目录项。失败时 `unlink` 临时文件——目标路径上要么是旧的完整快照，要么是新的完整快照。后台保存用 `redisFork(CHILD_TYPE_RDB)`：子进程拿写时复制的内存视图，把正在被修改的页隔离出去；父进程在子进程读写期间继续服务。子进程里为了减低 CoW 压力，`rdbSaveDb` 在换槽时对上一步写完的槽调用 `dismissDictBucketsMemory`，单键写出字节数超过 `server.page_size/2` 时对刚写完的对象调用 `dismissObject`（释放引用、让页在父进程写时不必复制）。进度上报「每 1024 个键才取一次时钟，每秒才 `sendChildInfo`」。

### 读回时的编码收敛

加载不是把字节原样拷回内存：类型字节只指定「这是一种有序集合」之类，具体用哪种内存编码由数据量与阈值决定。例如 `ZSET_2` 读回时候选是老的跳表表示，`zsetConvertAfterBulkInsert` 结束后把能装进 listpack（成员数与成员长度都在阈值内）的转成 listpack，否则转成 B+ 树（`OBJ_ENCODING_BTREE`）；哈希模板在加载时重建字段名模板，看到 `RDB_OPCODE_HASH_TEMPLATE` 记录就停止做「加载时转换」；流的 listpack 块逐块 `streamValidateListpackIntegrity` 校验（deep 模式逐元素校验）后再重建 rax。

### RDBFLAGS 与加载模式

- `RDBFLAGS_NONE`：普通保存。
- `RDBFLAGS_AOF_PREAMBLE`：本文件作为 AOF 前导（`aof-base` AUX 位为真）——过期键**不**跳过。
- `RDBFLAGS_FEED_REPL`：加载时把过期键的删除喂给复制流。
- `RDBFLAGS_ALLOW_DUP`：允许重复键覆盖（DEBUG RELOAD）。
- `RDBFLAGS_KEEP_CACHE`：不回收文件页缓存。
加载侧 `RDBFLAGS_SWAP` 之类的标志影响对象类型解析（`rdbResolveKeyType`），`rdbCheckMode` 让 `redis-check-rdb` 跳过模块实际加载只做校验。复制用它给从节点发快照（`rdbSaveRioWithEOFMark` 加 `$EOF:<40 字节随机 hex>

` 前缀与同后缀的结束标记，供无盘复制判断载荷边界）。

## 怎么实现的


**写出侧的外壳。** `rdbSave` 先 `startSaving(rdbflags)`（给模块发持久化开始事件），把临时文件名拼成 `temp-<pid>.rdb`，调 `rdbSaveInternal`；失败则 `stopSaving(0)` 并返回 `C_ERR`。成功后才 `rename`，再 `fsyncFileDir`；两步都成功后把 `server.dirty` 清零、`server.lastsave` 记为当前时间、`server.lastbgsave_status` 记 `C_OK`，最后 `stopSaving(1)`。

`rdbSaveInternal` 负责真正的文件操作：`fopen` 打开临时文件（失败时打日志并带上当前工作目录），`rioInitWithFile` 建 rio；若配置项 `rdb-save-incremental-fsync` 打开（默认打开），用 `rioSetAutoSync` 按 `REDIS_AUTOSYNC_BYTES` 边写边 sync——`src/server.h` 里这个常量是 `1024*1024*4`，注释写「Sync file every 4MB」——并在不带 `RDBFLAGS_KEEP_CACHE` 时打开 `rioSetReclaimCache`。`rdbSaveRio` 成功后依次 `fflush`、`fsync(fileno(fp))`、`reclaimFilePageCache`、`fclose`。任何一步出错都走 `werr`：打日志、`fclose`、`unlink` 掉这个临时文件，避免残留半截文件。

**快照主体。** `rdbSaveRio` 的顺序是：写 9 字节魔数 → `rdbSaveInfoAuxFields` → 模块的 BEFORE_RDB 辅助数据 → 函数库 → 哈希模板注册表 → 逐库 `rdbSaveDb` → 模块的 AFTER_RDB 辅助数据 → EOF opcode → 8 字节 CRC64（`server.rdb_checksum` 关闭时不更新校验和，写出去的校验和是 0，读侧据此跳过检查）。末尾打一条日志报「BGSAVE done, %ld keys saved, %llu keys skipped, %zu bytes written.」。`req` 上的 `SLAVE_REQ_RDB_EXCLUDE_DATA` 与 `SLAVE_REQ_RDB_EXCLUDE_FUNCTIONS` 两个标志可以整段跳过数据与函数库。

**AUX 字段。** `rdbSaveInfoAuxFields` 写的是「快照生成时的环境信息」：`redis-ver`（版本号）、`redis-bits`（指针宽度，64 或 32）、`ctime`（生成时刻）、`used-mem`（当时的 `zmalloc_used_memory()`）；`rsi` 非空时再加 `repl-stream-db`、`repl-id`、`repl-offset`；再加一个 `aof-base`（本文件是否作为 AOF 前导）；集群模式下还有 `cluster-asm-task`。

**逐库与逐键。** `rdbSaveDb` 先写 `RDB_OPCODE_SELECTDB` 与库号，再写 `RDB_OPCODE_RESIZEDB` 与「键数、过期键数」两个长度（读侧据此预分配，避免无用的 rehash），空库直接返回 0 不写任何东西。然后用 kvstore 迭代器逐键写；集群模式下换槽时额外写 `RDB_OPCODE_SLOT_INFO`（槽号 + 该槽键数 + 该槽过期数）。正在被槽位迁移清理的槽（`isSlotInTrimJob`）整个跳过并计入 `skipped` 计数。子进程里为了压写时复制：换槽时对上一个槽调 `dismissDictBucketsMemory`，单键写出字节数超过 `server.page_size/2` 时对刚写完的对象调 `dismissObject`。进度上报是「每 1024 个键查一次时钟，每秒才发一次 `sendChildInfo`」，源码注释说明这是为了避免每次迭代都调 `mstime()`。

**键值对。** `rdbSaveKeyValuePair` 的字段顺序是：有过期时间就写 `RDB_OPCODE_EXPIRETIME_MS` 加毫秒时间戳；淘汰策略带 LRU 标志时写 `RDB_OPCODE_IDLE` 加空闲秒数（`estimateObjectIdleTime` 估算后再除以 1000，注释说「Using seconds is enough and requires less space」）；带 LFU 标志时写 `RDB_OPCODE_FREQ` 加 1 字节频率（`LFUDecrAndReturn`，注释解释频率是对数刻度所以 0–255 一个字节够用，且不存减半时间，因为载入时重置一次对频率影响不大）；键被标记 NO-EVICT 时写 `RDB_OPCODE_KEY_NOEVICT`；模块元数据位非零时写模块元数据；最后才是「类型字节 + 键 + 值」。

**类型字节按编码选。** `rdbSaveObjectType` 是「内部编码 → 文件格式」的那张映射表：字符串写 `RDB_TYPE_STRING`；列表的 quicklist 与 listpack 都写 `RDB_TYPE_LIST_QUICKLIST_2`；集合按编码写 intset、普通 set、带成员过期的 `RDB_TYPE_SET_METADATA`、listpack、listpack_ex；有序集合的 listpack 与 skiplist/btree 分别写 `RDB_TYPE_ZSET_LISTPACK` 与 `RDB_TYPE_ZSET_2`；哈希按编码写 listpack、listpack_ex、普通 hash、带字段过期的 `RDB_TYPE_HASH_METADATA`、模板 hash 的四种形态；流固定写 `RDB_TYPE_STREAM_LISTPACKS_5`；模块值写 `RDB_TYPE_MODULE_2`。落到文件里的类型字节与当下的内存编码并非一一对应——同一类对象的不同编码可能共用同一个类型字节，具体形态由类型字节后面的数据决定。

**值的分支。** `rdbSaveObject` 按 `o->type` 分派，各分支再按 `o->encoding` 分派：

- 字符串交给 `rdbSaveStringObject`：已经是整数编码就直接写整数，不解码再编码一遍。
- 列表：quicklist 写成「元素总数 + 每个节点的容器类型 + 节点内容」，节点内容若已压缩就写 LZF blob；listpack 编码则伪装成一个只有单节点的 quicklist（写元素数 1、`QUICKLIST_NODE_CONTAINER_PACKED`、listpack 原始字节）。
- 集合：哈希表编码先看有没有成员级过期——有就写最早的过期时刻，再用「相对该时刻的 TTL + 1」表示每个成员；整数集合与 listpack 直接写原始 blob；listpack_ex 先写最早过期时刻再写 blob。
- 有序集合：listpack 直接写 blob；skiplist 分支从**大到小**写出，源码注释给的理由是「the next loaded element will always be the smaller, so adding to the skiplist will always immediately stop at the head, making the insertion O(1) instead of O(log(N))」（源码注释同时说明 skiplist 只是临时编码，键空间里的有序集合是 listpack 或 btree）；btree 分支先写元素数再逐个写成员与分值（分值用二进制 double）。
- 哈希：模板编码在普通 RDB 里写紧凑引用形态（`TMPL_ARRAY` 是「模板 id + 各字段值」，`TMPL_LP` 是原始 listpack blob，模板 id 就是 blob 里的第一个条目）；在 DUMP/RESTORE 载荷里写自包含形态——字段名单独编码，字段名是塞进一个 listpack 还是逐个写出，由模板能否塞进 listpack 决定；listpack 编码直接写 blob（带字段过期时先写最早过期时刻）；哈希表编码有字段过期就写 `RDB_TYPE_HASH_METADATA` 布局（每个字段前加一个 TTL），否则写普通布局。
- 流：写出 rax 里的全部 listpack（键 + blob），再加元素总数、最后一个条目 ID、第一个条目 ID、最大墓碑 ID、`entries_added`；然后是消费者组数量、每组的组名、last_id、`entries_read`、全局 PEL、消费者列表、NACK 区（NACK 条目数 + 各 NACK ID）；最后是 IDMP 的时长、最大条目数、条目列表与两个累计计数。
- 模块值：先写模块类型 id，再调模块自己的 `rdb_save`，最后写 `RDB_MODULE_OPCODE_EOF` 结束标记。

**字符串的三种存法。** `rdbSaveRawString` 先试整数编码（长度不超过 11 字节时才有意义），失败后若 `server.rdb_compression` 打开且长度大于 20 就试 LZF 压缩——源码注释说「under 20 bytes it's unable to compress even aaaaaaaaaaaaaaaaaa so skip it」——压缩不划算才退回原样存储。

**读回的外壳。** `rdbLoad` 是 `rdbLoadWithEmptyFunc` 的薄封装（`emptyDbFunc` 传 NULL）。`rdbLoadWithEmptyFunc` 打开文件，`errno == ENOENT` 时返回 `RDB_NOT_EXIST`（不是错误，只是「没有快照」）；用 `fstat` 取真实大小，`loadingSetFlags` 打开载入状态并初始化进度，`emptyDbFunc` 若非空则先清空现有数据集，`loadingFireEvent` 通知模块。rio 的初始化分两种：拿到真实大小时用 `rioInitWithFileLoad`（注释说它需要真实文件大小才知道尾部校验和从哪里开始），`fstat` 失败才退回普通 `rioInitWithFile`。有 `HAVE_FADVISE` 时额外 `posix_fadvise(..., POSIX_FADV_SEQUENTIAL)`，让内核用更大的预读窗口。随后 `rdbLoadRio`；失败时再调一次 `emptyDbFunc` 清掉半截数据，最后 `stopLoading`。

**头部校验。** 先读 9 字节，`memcmp` 比 `"REDIS"`，然后 `atoi(buf+5)` 取版本号；版本号不在 1 到 `RDB_VERSION` 之间就打日志「Can't handle RDB format version %d」并返回 `C_ERR`。

**opcode 循环。** 主循环每次读一个类型字节，再按类型分派：

- `EXPIRETIME`（秒）与 `EXPIRETIME_MS`（毫秒）先记下过期时间再 `continue` 读下一个 opcode；`FREQ` 读 1 字节频率；`IDLE` 读一个长度当空闲时间；`KEY_NOEVICT` 只置一个标志位。
- `EOF` 跳出循环。
- `SELECTDB` 切库；库号超出 `server.dbnum` 时打「FATAL: Data file was created with a Redis server configured to handle more than %d databases. Exiting」并 `exit(1)`。
- `RESIZEDB` 记下键数与过期数，等下一个键真正读入前调 `dbExpand` 与 `dbExpandExpires` 预分配；集群模式下 `SLOT_INFO` 则按槽调 `kvstoreDictExpand`。槽号越界会走 `rdbReportCorruptRDB`——源码注释解释了原因：槽号直接当 kvstore 的下标，畸形 RDB 能给出越界值导致数组越界访问。
- `AUX` 读出键值两个字符串后按名字分派：`repl-stream-db` / `repl-id` / `repl-offset` 填进 `rsi`；`redis-ver`、`ctime`、`used-mem`、`aof-preamble`、`aof-base`、`cluster-asm-task` 各有各的处理；`lua` 字段被明确忽略（注释写「Won't load the script back in memory anymore」）；不认识的名字按 AUX 字段契约忽略并打一条 DEBUG 日志。
- `MODULE_AUX` 找模块类型并调它的 `aux_load`；找不到模块或模块不支持 AUX 时打日志并 `exit(1)`。
- `FUNCTION_PRE_GA` 直接报「Pre-release function format not supported.」并退出；`FUNCTION2` 交给 `rdbFunctionLoad`；`HASH_TEMPLATE` 交给 `rdbLoadHashTemplate`。

**键的处理。** 读到真正的键类型后先 `rdbResolveKeyType`，再以 `RDB_LOAD_SDS` 读出键（直接拿 sds 而不是包装成对象），值交给 `rdbLoadObject`。值读失败时区分两种错误：`RDB_LOAD_ERR_EMPTY_KEY` 说明是空键，源码注释说这是历史 bug（引用了 issue 8453）留下的，所以选择静默丢弃继续加载，前 10 条会打一条 NOTICE；其他错误直接走文件尾错误分支。

**过期键在载入时的处理。** 只有一个很窄的条件会丢弃已过期的键：本机是主库（`iAmMaster()`）、文件不是 AOF 前导（`!(rdbflags & RDBFLAGS_AOF_PREAMBLE)`）、且 `expiretime` 已经小于当前时间。源码注释解释了为什么不普遍丢弃：从主库收到的 RDB 里过期由主库负责，副本自己再过期一次会让主副本不一致；base 文件是 RDB 格式的 AOF 时也要把键全加载，因为增量 AOF 的日志假定键空间状态精确匹配。另外在 `RDBFLAGS_FEED_REPL` 下，丢弃的动作会同时用 `replicationFeedSlaves` 把 DEL/UNLINK 推进复制积压。

**重复键。** 默认直接 `serverPanic("Duplicated key found in RDB file")`。只有 `RDBFLAGS_ALLOW_DUP` 时才先 `dbSyncDelete` 再插入——源码注释说这个标志是给 `DEBUG RELOAD` 的特殊模式用的。

**载入后的收尾。** 键插进 db 后还要补三件事：带字段或成员过期的哈希与集合注册进 `subexpires`；流注册给 IDMP 生产者做基于 cron 的过期；`objectSetLRUOrLFU` 恢复 LRU/LFU 计数。循环结束后，版本号不小于 5 才校验 CRC64；写文件时关掉校验的话文件里的校验和是 0，读侧打一条 NOTICE 后跳过；不匹配则打「Wrong RDB checksum expected: (%llx) but got (%llx). Aborting now.」并报损坏。读到文件尾之前意外结束走文件尾错误分支：打「Short read or OOM loading DB. Unrecoverable error, aborting now.」并调 `rdbReportReadError`——注释说这个函数在多数情况下会让 Redis 退出，但从 socket 读全量同步时只报错让调用方重试。

**长时间载入不阻塞服务。** `rdbLoadProgressCallback` 挂在 rio 的读回调上，每读到 `server.loading_process_events_interval_bytes` 的整数倍就更新进度、调 `processEventsWhileBlocked` 回一次事件循环，并在处于全量同步传输态时给主库发一个换行保活。

**退化路径与真实调用方。** 目标文件不存在时 `rdbLoad` 返回 `RDB_NOT_EXIST` 而不是报错——`src/server.c` 的启动装配据此走「AOF 或空库」的分支；文件存在但内容坏了则返回 `C_ERR`，启动路径直接 `exit(1)`。`src/rdb.c` 的 `saveCommand` 是 `rdbSave` 的同步调用方，`bgsaveCommand` 与 `src/server.c` 的定时触发走的是 `rdbSaveBackground`（fork 子进程，父进程只记 `rdb_save_time_start` 与 `rdb_child_type`）。`src/debug.c` 的 `DEBUG RELOAD` 是先 `rdbSave` 再 `rdbLoad` 的调试入口，AOF 打开时它还会补一次 `flushAppendOnlyFile(1)`。`src/db.c` 的 `flushAllDataAndResetRDB`（FLUSHALL/FLUSHDB）在数据被清空之后、且配置了保存点时，会同步补一次 `rdbSave`，把磁盘上的快照重写成与已清空的数据集一致。`src/module.c` 的模块接口也能通过 `rdbLoad` 载入文件。

**磁盘无盘同步。** 复制全量同步走的是 `rdbSaveToSlavesSockets` 与 `rdbSaveRioWithEOFMark`：后者在 RDB 内容前面加一段 `$EOF:` 加 40 字节随机十六进制加换行，后面加同样那 40 字节十六进制（`RDB_EOF_MARK_SIZE` 在 `src/server.h` 里定义为 40），接收方靠尾部这串标记判断载荷何时结束而无需解析内容。这属于复制的传输协议，本页不展开。

### 写出的逐步路径

**长度与字符串。** `rdbSaveLen(rio, uint64_t len)`：`len < (1<<6)` 写 `(len & 0xFF) | (RDB_6BITLEN << 6)` 一字节；`< (1<<14)` 写两字节 `((len>>8)&0x3F) | (RDB_14BITLEN<<6)` 与 `len & 0xFF`；`≤ UINT32_MAX` 写 `RDB_32BITLEN` 字节 + `htonl(len)`；否则 `RDB_64BITLEN` + `htonu64(len)`。`rdbSaveRawString`：`len ≤ 11` 时 `rdbTryIntegerEncoding` 返回 >0 就直接写那段特殊编码；`server.rdb_compression && len > 20` 时 `rdbSaveLzfStringObject` 返回 >0 就写压缩形态（0 表示压不动继续）；否则 `rdbSaveLen(len)` + `rdbWriteRaw(s, len)`。`rdbEncodeInteger(value, enc)`：`[-128,127]` → `enc[0] = (RDB_ENCVAL<<6)|RDB_ENC_INT8` 加 1 字节；16 位 3 字节；32 位 5 字节；否则返回 0。

**外壳。** `rdbSave(req, filename, rsi, rdbflags)`：`startSaving(rdbflags)`；`snprintf(tmpfile, "temp-%d.rdb", getpid())`；`rdbSaveInternal` 失败 → `stopSaving(0)` 回 `C_ERR`；成功 → `rename(tmpfile, filename)`（失败 `unlink(tmpfile)` + `stopSaving(0)`）；`fsyncFileDir(filename)`；`server.dirty = 0`；`server.lastsave = time(NULL)`；`server.lastbgsave_status = C_OK`；`stopSaving(1)`。`rdbSaveInternal`：`fopen(filename,"w")`（失败打日志带 getcwd）；`rioInitWithFile`；`rdb_save_incremental_fsync` 为真时 `rioSetAutoSync(&rdb, REDIS_AUTOSYNC_BYTES)` 并与非 KEEP_CACHE 时 `rioSetReclaimCache(&rdb,1)`；`rdbSaveRio` 成功后 `fflush`、`fsync(fileno(fp))`、`reclaimFilePageCache`、`fclose`；任一步失败 `werr` 打日志、`fclose`、`unlink`。

**rdbSaveRio 的次序。** `server.rdb_checksum` 时设置 `rdb->update_cksum = rioGenericUpdateChecksum`；`snprintf(magic, "REDIS%04d", RDB_VERSION)` + `rdbWriteRaw(rdb, magic, 9)`；`rdbSaveInfoAuxFields(rdb, rdbflags, rsi)`；`SLAVE_REQ_RDB_EXCLUDE_DATA` 未设时 `rdbSaveModulesAux(REDISMODULE_AUX_BEFORE_RDB)`；`SLAVE_REQ_RDB_EXCLUDE_FUNCTIONS` 未设时 `rdbSaveFunctions`；未 EXCLUDE_DATA 时 `rdbSaveHashTemplates`；`for (j = 0; j < server.dbnum; j++) rdbSaveDb(rdb, j, ...)`（非集群子进程时 `dismissKvstoreBucketsMemory(server.db[j].keys)`）；未 EXCLUDE_DATA 时 `rdbSaveModulesAux(AFTER_RDB)`；`rdbSaveType(rdb, RDB_OPCODE_EOF)`；`cksum = rdb->cksum; memrev64ifbe(&cksum); rioWrite(rdb, &cksum, 8)`；`serverLog(... "BGSAVE done, %ld keys saved, %llu keys skipped, %zu bytes written.")`。

**rdbSaveDb。** `db_size = kvstoreSize(db->keys)`；为 0 直接 `return 0`。写 `RDB_OPCODE_SELECTDB` + `rdbSaveLen(dbid)`；`RDB_OPCODE_RESIZEDB` + `rdbSaveLen(db_size)` + `rdbSaveLen(expires_size)`。`kvstoreIteratorInit` + `kvstoreIteratorEnablePrefetch`；循环 `kvstoreIteratorNext`：集群且槽变化时写 `SLOT_INFO` + 槽号 + 槽键数 + 槽过期数（并 `dismissDictBucketsMemory` 上一个槽）；`isSlotInTrimJob(curr_slot)` 的槽跳过计 `skipped++`；`expire = kvobjGetExpire(kv)`；`rdbSaveKeyValuePair(rdb, &key, kv, expire, dbid)`；`dump_size > server.page_size/2` 时 `dismissObject`；`((*key_counter)++ & 1023) == 0` 时取时钟、距上次 ≥1000ms 才 `sendChildInfo`。

**rdbSaveKeyValuePair。** `expiretime != -1` → `EXPIRETIME_MS` + `rdbSaveMillisecondTime(expiretime)`；`maxmemory_policy` 含 LRU 标志 → `IDLE` + `rdbSaveLen(estimateObjectIdleTime(val)/1000)`；含 LFU → `FREQ` + 1 字节 `LFUDecrAndReturn(val)`；`blessIsNoEvict(val)` → `KEY_NOEVICT`；`getModuleMetaBits(val->metabits)` → `rdbSaveKeyMetadata`；然后 `rdbSaveObjectType` + `rdbSaveStringObject(key)` + `rdbSaveObject(val, key, dbid)`。

**按类型的值。** 字符串 `rdbSaveStringObject`；列表 quicklist：`rdbSaveLen(ql->len)` 然后每节点 `rdbSaveLen(container)` +（压缩的 `rdbSaveLzfBlob`，否则 `rdbSaveRawString(node->entry, node->sz)`）；listpack：假 quicklist 单节点 `rdbSaveLen(1)` + `rdbSaveLen(QUICKLIST_NODE_CONTAINER_PACKED)` + `rdbSaveRawString(lp, lpBytes)`。集合 HT：`minExpire = setTypeGetMinExpire(o,1)` 有效时先 `rdbSaveMillisecondTime(minExpire)`，`rdbSaveLen(dictSize)`，逐成员（有过期时先 `rdbSaveLen(ttl)`，`ttl = expiry == INVALID ? 0 : expiry - minExpire + 1`）再成员字符串；intset / listpack 直接写 blob。有序集合：listpack 直接 `rdbSaveRawString(o->ptr, lpBytes)`；skiplist `rdbSaveLen(zsl->length)` 后从 `zsl->tail` 用 `backward` 倒序，`rdbSaveRawString(ele)` + `rdbSaveBinaryDoubleValue(zn->score)`；btree `rdbSaveLen(zbtreeLength)` 后 `zbtreeIteratorStart(o->ptr, 1, &iter)` 逆序 `Next` 写成员 + 二进制 double。哈希：模板的普通 RDB 写 `RDB_TYPE_HASH_TMPL_LP_REF`/`_ARRAY_REF`（blob 或 `rdbSaveLen(tmpl->id)` + 逐值）、DUMP 载荷写 `_LP`/`_ARRAY` 自包含（`fields_lp` 标志 + 字段名单块/逐名 + 值）；listpack(listpack_ex) 先（LP_EX）`rdbSaveMillisecondTime(minExpire)` 再 blob；HT 或 `HASH_METADATA`（逐字段 `rdbSaveMillisecondTime(expiry)` + 字段 + 值）。流：`rdbSaveLen(raxSize)` 后每块 `rdbSaveRawString(rax 键 16 字节)` + `rdbSaveRawString(lp, lpBytes)`；`rdbSaveLen(s->length)`；`last_id.ms/seq`、`first_id.ms/seq`、`max_deleted_entry_id.ms/seq`、`entries_added` 各 `rdbSaveLen`；`num_cgroups`；每组：组名、`last_id`、`entries_read`、`rdbSaveStreamPEL(cg->pel, 1)`（raxSize + 每条：16 字节原始 key + `rdbSaveMillisecondTime(delivery_time)` + `rdbSaveLen(delivery_count)`）、`rdbSaveStreamConsumers`（消费者名、seen/active time、消费者 PEL 的 `rdbSaveStreamPEL(consumer->pel, 0)` 只写 ID）、然后 `pelListNackedCount` 与被 NACK 的 ID 区；再写 IDMP 字段（duration、max_entries、条目、iids_added、iids_duplicates）。模块：`rdbSaveLen(mt->entity.id)` + `mt->rdb_save(&io, value)` + `rdbSaveLen(RDB_MODULE_OPCODE_EOF)`。

### 读回路径

`rdbLoad(filename, rsi, rdbflags)` → `rdbLoadWithEmptyFunc`（打开文件、建 rio、`rdbLoadRio`）→ `rdbLoadRio` → `rdbLoadRioWithLoadingCtx`（建 `rdbLoadingCtx{dbarray=server.db, functions_lib_ctx=current}`，负责加载时模板注册表的释放）→ `rdbLoadRioWithLoadingCtxInternal`：`rioRead(buf, 9)`；`memcmp(buf,"REDIS",5)`；`atoi(buf+5)` 版本；`while(1)` 中处理 opcode（EXPIRETIME 秒→毫秒、EXPIRETIME_MS、FREQ、IDLE、KEY_NOEVICT、SELECTDB（`dbid >= server.dbnum` 直接 fail）、RESIZEDB（记 db_size/expires_size、`should_expand_db = 1`）、SLOT_INFO（`slot_id >= kvstoreNumDicts(db->keys)` 报 corrupt，`kvstoreDictExpand` 两个字典）、AUX（两个字符串，按名处理）、MODULE_AUX（`moduleTypeLookupModuleByID` 未知 → `exit(1)`）、FUNCTION2、HASH_TEMPLATE、EOF）；`should_expand_db` 时 `dbExpand`/`dbExpandExpires`；`rdbResolveKeyType`；读键 `rdbGenericLoadStringObject(RDB_LOAD_SDS)`；`rdbLoadObject(type, rdb, key, db->id, rdbver, &error)`；`EMPTY_KEY` → 跳过；主节点 + 非 AOF 前导 + 过期 → `server.rdb_last_load_keys_expired++`（FEED_REPL 时把 DEL 喂复制流，注释说那时还没有副本）；否则 `dbAddRDBLoad`、`server.rdb_last_load_keys_loaded++`、重复键按 ALLOW_DUP 覆盖或 panic、子键过期登记 `estoreAdd(db->subexpires, ...)`、流 `streamKeyLoaded`、`objectSetLRUOrLFU(val, lfu_freq, lru_idle, lru_clock, 1000)`、`moduleNotifyKeyspaceEvent(NOTIFY_LOADED, "loaded", ...)`、`sdsfree(key)`；每轮末尾重置 `expiretime/lfu_freq/lru_idle/kvSpec`。EOF 之后 `rdbver >= 5`：读 8 字节 `cksum`；`rdb_checksum && !loading_skip_checksum && !skip_checksum_validation` 时比较，`cksum == 0` 记 no check，不符 `rdbReportCorruptRDB("RDB CRC error")`。

### rdbLoadObject 与各类型

`rdbLoadObject` 按 `type` 分支读值；流：先 `rdbLoadLen` 得 listpack 数，逐块读 key（16 字节）与 blob，`streamValidateListpackIntegrity(lp, lp_size, deep_integrity_validation)` 不过就报 corrupt；再读 `length`、`last_id`、`first_id`、`max_deleted_entry_id`、`entries_added`、组数与每组（组名、last_id、entries_read、全局 PEL 的 `rdbLoadStreamPEL` 建 NACK、消费者与各自 PEL 用 `streamCreateNACK` + `streamLinkCGroupToEntry` 重建共享指针与 cgroups_ref）。哈希模板：`rdbLoadHashTemplate` 载入模板注册表；`TMPL_*_REF` 用模板 id 查表；`HASH_METADATA` 读最早过期时刻与每个字段的 TTL。集合与有序集合类似：读元素数、逐元素，或读一个 blob 直接作为 listpack/intset。`RDB_TYPE_MODULE_2` 走模块的 `rdb_load`；未知模块且非 check 模式 `exit(1)`。

### DUMP/RESTORE 与校验模式

`rdbSaveObjectType` 用 `rdbIsDumpPayload(rdb)`（`RIO_FLAG_DUMP_PAYLOAD` 或 rdb 为 NULL，后者是 DEBUG OBJECT 报告大小的路径）决定哈希模板写 REF 还是自包含。DUMP 载荷 = 类型字节 + 值 + 2 字节小端 RDB 版本 + 8 字节 CRC64；RESTORE 校验版本不高于当前 `RDB_VERSION` 与 CRC 后用 `rdbLoadObject` 还原（`rdbCheckMode` 下跳过模块实际加载）。`rdbSaveToFile` 是「直接用给定文件名、不更新指标」的变体（rdbSave 但不写临时文件）；`rdbSaveRioWithEOFMark` 给无盘复制加 `$EOF:<40 字节 hex>\r\n` 前后缀。

## 一次操作里数据怎么变

### 一次从零到 `REDIS0017` 的写出

设有两个键：`s` 是字符串 `"42"`，`z` 是 listpack 编码的有序集合 `{a:1, b:2}`（分值整数，能 `double2ll`）。`rdbSave`：

1. `rdbSaveRio`：`snprintf(magic, "REDIS%04d", RDB_VERSION)` → `REDIS0017`；`rdbWriteRaw(rdb, magic, 9)`；`rdb->update_cksum = rioGenericUpdateChecksum`（`server.rdb_checksum` 打开）。9 个字节的 CRC 被算进去。
2. `rdbSaveInfoAuxFields`：`redis-ver`（`REDIS_VERSION`）、`redis-bits`（`sizeof(void*)==8 ? 64 : 32`）、`ctime`（`time(NULL)`）、`used-mem`（`zmalloc_used_memory()`），每条都是 `AUX opcode(250)` + `rdbSaveRawString(key)` + `rdbSaveRawString(val)`；`aof-base` 位、集群时的 `cluster-asm-task`、`rsi` 非空时的 `repl-stream-db`/`repl-id`/`repl-offset`。
3. 逐库：`rdbSaveDb(rdb, 0, ...)`：`db_size = kvstoreSize(db->keys)` 非零 → `rdbSaveType(RDB_OPCODE_SELECTDB)` 一个字节 + `rdbSaveLen(0)`（6 位长度，一个字节 0）；`rdbSaveType(RDB_OPCODE_RESIZEDB)` + `rdbSaveLen(db_size=2)` + `rdbSaveLen(expires_size=0)`。
4. 第一个键 `s`：`kvstoreIteratorNext` 得到 `kv`，`expire = kvobjGetExpire(kv)` 为 -1（无过期）→ 不写 EXPIRETIME；`maxmemory_policy` 非 LRU/LFU 则也不写 IDLE/FREQ。`rdbSaveObjectType` 对 `OBJ_STRING` 写一个字节 `0`；`rdbSaveStringObject(rdb, key)` 写键名 `"s"`：长度 1 的 6 位长度编码（一个字节 `0x01`）+ `'s'`；`rdbSaveObject` 对字符串值：`o->encoding` 若已是 `OBJ_ENCODING_INT`（`"42"` 是共享整数的可能性大）走 `rdbSaveLongLongAsStringObject(42)` → `rdbEncodeInteger(42, buf)` 命中 int8 → 写 `(RDB_ENCVAL<<6)|RDB_ENC_INT8` 一字节 + `42` 一字节——**整个值只有两个字节**。若是普通 SDS，则 `rdbSaveRawString`：`len <= 11` 先 `rdbTryIntegerEncoding`，成功同样写成 int8/int16/int32 的一小段；否则 `[rdbSaveLen(len)][bytes]`。
5. 第二个键 `z`：`rdbSaveObjectType` 对 listpack 写 `RDB_TYPE_ZSET_LISTPACK` 一个字节；键 `"z"` 两个字节；`rdbSaveObject` 的 `OBJ_ZSET` 分支：`rdbSaveRawString(rdb, o->ptr, lpBytes(o->ptr))` —— listpack 整块按字符串写（它的内容本身就是自描述的，读侧可以直接当 blob 还原，不必逐元素）。若是 `OBJ_ENCODING_BTREE`：写 `rdbSaveLen(zbtreeLength)`，然后 `zbtreeIteratorStart(o->ptr, 1, &iter)` 逆序 `zbtreeIteratorNext(..., reverse=1, &ele, &len, &score)`，每步 `rdbSaveRawString(ele, len)` + `rdbSaveBinaryDoubleValue(score)`（8 字节小端 double）。
6. 写完所有键，`rdbSaveType(rdb, RDB_OPCODE_EOF)` 一个字节 `255`；`cksum = rdb->cksum; memrev64ifbe(&cksum); rioWrite(rdb, &cksum, 8)`；`serverLog(LL_NOTICE, "BGSAVE done, %ld keys saved, %llu keys skipped, %zu bytes written.")`。
7. `rdbSaveInternal` 的 `fflush(fp)`、`fsync(fileno(fp))`、`reclaimFilePageCache`、`fclose(fp)` 之后 `rdbSave` 才 `rename(tmpfile, filename)`，再 `fsyncFileDir(filename)`，然后 `server.dirty = 0`、`server.lastsave = time(NULL)`、`server.lastbgsave_status = C_OK`、`stopSaving(1)`。

### 一次读回并验校验和

`rdbLoadRioWithLoadingCtxInternal`：`rioRead(rdb, buf, 9)` 读魔数，`memcmp(buf, "REDIS", 5)` 通过，`rdbver = atoi(buf+5)` = 17（≤ `RDB_VERSION`）。循环：读 type 得到 `0`（`RDB_TYPE_STRING`）→ 不是控制 opcode → `rdbLoadObject(type=0, rdb, key, 0, 17, &error)` 读值；`rdbGenericLoadStringObject` 第一个字节高两位 `11` 说明是特殊编码，低六位 `RDB_ENC_INT8` → `rdbLoadIntegerObject` 读下一个字节得到 42 → 键 `s` 的值为字符串对象 `"42"`。再读 `RDB_TYPE_ZSET_LISTPACK`：`rdbGenericLoadStringObject(RDB_LOAD_SDS)` / plain 读回 listpack 整块；`dbAddRDBLoad(db, key, &val, &spec)` 加入库。遇到 `type == RDB_OPCODE_EOF` 跳出循环；`rioRead(rdb, &cksum, 8)`，`cksum` 与 `rdb->cksum` 比较相等则继续；最后日志 `Done loading RDB, keys loaded: N, keys expired: M.`。


### 一次对失配 CRC 的拒绝

若文件在写完之后被截断或某个字节被翻转：读到的 `EOF` 位置变了（可能读成未知 opcode，`rdbResolveKeyType` 失败 → `goto eoferr`），或者恰好 `EOF` 还在但 `cksum != expected`。前者走 `eoferr`：日志「Short read or OOM loading DB. Unrecoverable error, aborting now.」并通过 `rdbReportReadError("Unexpected EOF reading RDB file")` 报错；后者日志「Wrong RDB checksum expected: (%llx) but got (%llx). Aborting now.」并 `rdbReportCorruptRDB("RDB CRC error")` 返回 `C_ERR`。若这份文件是后台保存生成的，加载失败不会半途把库暴露给客户端：`rdbLoad` 由启动路径或复制路径决定如何回退（比如复制重连），而主流程的加载函数只负责返回 `C_ERR`。

### 一次把 5 条过期属性都写出来

设 `maxmemory-policy allkeys-lru`（LRU 标志）、`rsi` 为空，键 `k` 的 `expire = 1700000123456`（毫秒），估算空闲 30 秒，对象带模块元数据且被标 NO-EVICT。`rdbSaveKeyValuePair(rdb, &k, val, 1700000123456, 0)`：

1. `expiretime != -1` → `rdbSaveType(RDB_OPCODE_EXPIRETIME_MS)` 写 `0xFC`，`rdbSaveMillisecondTime(rdb, 1700000123456)` 写一个 8 字节小端有符号数（`memrev64ifbe`，RDB 版本 ≥ 9 才做字节序转换）。
2. `savelru` → `idletime = estimateObjectIdleTime(val) / 1000 = 30`；`rdbSaveType(RDB_OPCODE_IDLE)` 写 `0xF8`，`rdbSaveLen(30)` 写单字节 `0x1E`。
3. `savelfu` 为假，不写 FREQ。
4. `blessIsNoEvict(val)` → `rdbSaveType(RDB_OPCODE_KEY_NOEVICT)` 写 `0xF1`（241）。
5. `getModuleMetaBits(val->metabits)` 非零 → `rdbSaveKeyMetadata(rdb, key, val, dbid)`。
6. `rdbSaveObjectType(rdb, val)` 写值类型字节；`rdbSaveStringObject(rdb, key)` 写键（`"k"`：长度 1 的 6 位编码 `0x01` + `k`）；`rdbSaveObject(rdb, val, key, dbid)` 写值。

读完这 6 步后，读者在循环里重置 `expiretime = -1`、`lfu_freq = -1`、`lru_idle = -1`、`kvSpecInit(&spec)`，下一条 RDB 字节就是一个新键的类型或新的控制 opcode。读侧在 `rdbLoadRioWithLoadingCtxInternal` 里每遇到 `EXPIRETIME_MS` 就 `continue`（回去读下一个 type），所以属性累积和键的落地完全由「读到类型字节」这条分界线决定。


## 边界与常见误解

1. **「RDB 是逐键一条命令的日志」——不是。** 它是某时刻的全量快照：一条 opcode 流，每个键写「[属性 opcode] + 类型字节 + 键 + 值」，没有增量语义。AOF 才是逐命令日志。
2. **「魔数是 `REDIS0009` 这种固定 9 字节」——前 5 字节固定 `REDIS`，后 4 字节是版本号。** 本分支 `RDB_VERSION` 是 17，所以写 `REDIS0017`；读侧 `atoi(buf+5)` 校验 `1 ≤ rdbver ≤ RDB_VERSION`。
3. **「长度总是 1 字节」——有四种形态。** 6 位（1 字节）、14 位（2 字节）、32 位（1+4）、64 位（1+8）；首字节高两位 `11` 时不是长度而是特殊编码（整数 int8/int16/int32 或 LZF）。
4. **「字符串都按原样 + 长度存」——不是。** `rdbSaveRawString` 先试整数编码（≤11 字节能解析成整数的）、再试 LZF（>20 字节且开了压缩），都不行才 `[len][bytes]`；`rdbSaveStringObject` 对 `OBJ_ENCODING_INT` 对象还直接走整数编码路径，不解码成字符串。
5. **「listpack 编码的有序集合在文件里逐元素写」——不是。** `ZSET_LISTPACK` 是整个 listpack 的原始 blob 作为一个字符串写。而 skiplist 与 B+ 树写 `RDB_TYPE_ZSET_2`：元素数 + 逐个成员 + 8 字节二进制 double，且从大到小写（注释：加载时下一个总是更小，插跳表头 O(1)）。
6. **「跳过过期键是读回的通用规则」——有条件。** 只有 `iAmMaster()` 且不是 AOF 前导（`RDBFLAGS_AOF_PREAMBLE` 未设）且 `expiretime < now` 才跳过；副本与 AOF 基础快照要保留全部键，注释解释主库的快照必须原样反映到副本。跳过时计 `server.rdb_last_load_keys_expired++`。
7. **「校验和总是校验」——不一定。** `server.rdb_checksum` 关闭时写出的校验和是 0，读侧见 0 记一条「saved with checksum disabled: no check performed」并跳过校验；`server.loading_skip_checksum` 或 `server.skip_checksum_validation` 也会跳过；版本 < 5 不读校验和。不符时 `rdbReportCorruptRDB("RDB CRC error")`。
8. **「重复键读回会报错」——默认是 `serverPanic("Duplicated key found in RDB file")`；只有 `RDBFLAGS_ALLOW_DUP`（DEBUG RELOAD 类）才允许先删旧再插。** 空键（旧版本 bug 留下的 `error == RDB_LOAD_ERR_EMPTY_KEY`）反而被静默丢弃继续加载。
9. **「AUX 字段都是必须认识的」——不是。** 源码注释：Implementations of RDB loading are required to skip AUX fields they don't understand。读侧对未知 AUX 只打 debug 日志后忽略。
10. **「类型字节 = 内存编码」——不是一一对应。** `rdbSaveObjectType` 只看 type 与 encoding 挑一个类型字节，skiplist 与 btree 共用 `RDB_TYPE_ZSET_2`、quicklist 与 listpack 共用 `LIST_QUICKLIST_2`；具体形态由后续数据决定，读侧还要在加载后做编码收敛。
11. **「AI 名字不在 RDB 里」—** 哈希模板在普通 RDB 里写紧凑 REF 形态（模板 id + 各值），只有 DUMP 载荷与 AOF 才写自包含的字段名。
12. **「RDB 直接写到目标文件」——先写 `temp-<pid>.rdb`，成功后 `rename` 再 `fsyncFileDir`。** 失败时 `unlink` 临时文件，目标文件保持上一份完整快照。
13. **「RDB 里 UINT64_MAX 可以作为某个计数字段」——不能直接当长度。** `rdbLoadLen` 返回 `RDB_LENERR`（也是 UINT64_MAX）表示错误，所以像 `insert_idx` 这类可能取 UINT64_MAX 的字段改用「0/1 标志 + 值」表示（见数组类型的保存代码）。

## 关键取舍


**源码事实：** 快照替换是「临时文件 + rename + fsync 目录」三步，rename 是原子的，因此目标文件不会出现半截内容。**源码事实：** 写快照默认 fork 子进程（`rdbSaveBackground` 用 `redisFork(CHILD_TYPE_RDB)`），父进程靠 `dismissDictBucketsMemory` 与 `dismissObject` 主动归还内存来压低写时复制的放大。**源码事实：** 格式分 opcode、长度、字符串三层，每层各自压缩。**源码事实：** AUX 字段有向前兼容契约：不认识的字段必须跳过而不是报错。**源码事实：** 版本号被限制在 1 到 17 之间，超出范围直接拒绝加载；CRC64 只在版本不小于 5 时才校验。**源码事实：** 重复键默认 panic，只有 `DEBUG RELOAD` 用的 `RDBFLAGS_ALLOW_DUP` 才放行。**源码事实：** 载入时丢弃过期键的条件被限定在「本机是主库且文件不是 AOF 前导」。**源码事实：** skiplist 编码的有序集合故意反序写出，把载入时的插入复杂度从 O(log N) 压到 O(1)。**源码事实：** 写入时按当下配置决定要不要带 LRU/LFU 信息，带了才恢复，否则恢复出来的对象淘汰起点是错的。**源码事实：** 类型字节与内存编码不是一一对应，读侧会按当前配置重新选择内存编码——写哈希表编码的集合用 `RDB_TYPE_SET`，读回来时若元素数不超过当前的 `set_max_intset_entries` 就建成整数集合。

**架构推论：** 反序写出 skiplist 是用「文件里元素的顺序」换「载入时的插入成本」，代价是文件不再是分值的自然顺序，依赖顺序的外部工具读这个文件会看到倒序。**架构推论：** 用 fork + 写时复制而不是「复制一份数据集再写盘」，把快照的内存成本从 O(数据集) 降到 O(被写时触碰的页)，代价是写盘期间父进程仍在服务，写时复制带来的额外内存峰值无法完全消除。**架构推论：** 格式按「内部编码」分支写出、读回时又按当前配置重建编码，使文件格式与运行时状态之间多了一层松耦合：同一份 RDB 在不同配置下恢复出的内存布局可能不同。**架构推论：** 把「丢弃过期键」限定为主库专属，是把副本的一致性责任完全推给主库；代价是主库自身在载入路径上多了一份判定逻辑，且副本重启后必须等主库再次传播删除才能收敛。**架构推论：** 遇到重复键直接 panic 而不覆盖，是把「快照文件损坏」当成不可恢复的启动期错误；代价是运维无法自动救回，只能换文件重启动。主核若做快照恢复，更常见的做法是保留最后一份并让恢复失败可回退，而不是让整库不可用。

### 为什么「类型字节 + 键 + 值」而不是为每种类型设独立区段

流式写出、流式读回：读侧只看当前字节，不需要预先知道所有类型或建立全表索引。代价是同一类对象多种内存编码要收敛到少量类型字节（`ZSET_2` 同时代表 skiplist 与 btree；`LIST_QUICKLIST_2` 同时代表 quicklist 与 listpack），加载时再按数据量/阈值重选编码。另一个代价是版本演进：新类型/新 opcode 只能追加，旧版本遇到未知 opcode 要么忽略（AUX）要么报错；所以才有 `RDB_VERSION = 17` 这种随类型增加而上升的版本号。

### 为什么整数/LZF 压缩与 4 级长度

大多数键名很短、值往往是整数或短字符串：`rdbSaveLen` 的 6 位形态让 ≤63 的长度只占 1 字节；`rdbSaveRawString` 的整数特殊编码让「42」只占 2 字节（`ENC_INT8` + 值），而「长度 2 + 两个字节」要 3 字节。LZF 只对 >20 字节试压缩：注释说 20 字节以下连重复字符都压不动。`double2ll` 成功就用 `ll2string`、否则 `fpconv_dtoa`；`rdbSaveBinaryDoubleValue` 成 8 字节小端（RDB 8 起沿用 IEEE754 binary64）。

### 原子性、CoW 与局部细节

- **原子性**：写临时文件 + fsync 文件 + `rename` + fsync 目录。`rename` 替换目录项是原子操作，失败时旧文件仍在。之所以还要 `fsyncFileDir`：确保目录项本身持久化，否则掉电后可能指向旧文件或找不到新文件。
- **CoW（写时复制）**：fork 出来的子进程共享父进程的内存页；父进程随后写某个页时才复制。子进程保存期间尽快释放自己的页引用（写完一个槽、写完一个对象后就 `dismiss*`）可以减少 CoW 的复制量；代价是子进程的页表要不断变更。incremental fsync（每 4MB sync 一次）把一次巨大的 fsync 推迟到中段、降低最后的停顿时长，代价是每 4MB 一次系统调用与 `reclaimFilePageCache` 让读盘时要从磁盘重新读。
- **过期键不在加载时删除**：主节点 + RDB 时跳过已经过期的键，但副本与 AOF 基础快照要保留（否则副本上的过期键会先于主节点的 DEL 消失，导致主从不一致）。
- **Lru/LFU 元数据**：只存 `delivery_time`/频率低精度版本（IDLE 秒、FREQ 1 字节）——省空间且对淘汰决策影响不大。
- **DEBUG/DUMP**：`rdbIsDumpPayload` 让同一套序列化代码服务整库快照与单值 DUMP 两种用途，区别只在哈希模板（REF vs 自包含）。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/rdb.c` | `rdbSave` | 快照落盘的入口：临时文件、原子改名、目录 fsync 与保存后的记账 |
| `src/rdb.c` | `rdbLoad` | 快照读回的入口：打开文件、载入期状态管理、解析循环与失败清理 |

### 符号与文件对应

- `src/rdb.c`：`rdbSaveType`、`rdbLoadType`、`rdbSaveLen`、`rdbLoadLenByRef`、`rdbLoadLen`、`rdbEncodeInteger`、`rdbTryIntegerEncoding`、`rdbSaveRawString`、`rdbSaveStringObject`、`rdbSaveLongLongAsStringObject`、`rdbSaveLzfStringObject`、`rdbGenericLoadStringObject`、`rdbLoadStringObject`、`rdbLoadEncodedStringObject`、`rdbLoadIntegerObject`、`rdbSaveDoubleValue`、`rdbLoadDoubleValue`、`rdbSaveBinaryDoubleValue`、`rdbLoadBinaryDoubleValue`、`rdbSaveObjectType`、`rdbLoadObjectType`、`rdbIsObjectType`、`rdbSaveStreamPEL`、`rdbSaveStreamConsumers`、`rdbSaveStreamIdmpEntries`、`rdbSaveObject`、`rdbSaveKeyValuePair`、`rdbSaveAuxField`、`rdbSaveInfoAuxFields`、`rdbSaveDb`、`rdbSaveRio`、`rdbSaveRioWithEOFMark`、`rdbSaveInternal`、`rdbSaveToFile`、`rdbSave`、`rdbSaveBackground`、`rdbLoadRioWithLoadingCtxInternal`、`rdbLoadRioWithLoadingCtx`、`rdbLoadRio`、`rdbLoad`、`rdbLoadObject`、`rdbResolveKeyType`、`rdbLoadHashTemplate`、`rdbFunctionLoad`、`rdbSaveModulesAux`、`rdbSaveFunctions`、`rdbSaveHashTemplates`；哈希模板的保存/加载：`hashTypeGetTemplate`、`rdbSaveHashTemplates`、`rdbLoadTemplateCtxFree`、`rdbLoadTemplateCtxRecord`。
- `src/rdb.h`：`RDB_VERSION`（17）、长度编码常量 `RDB_6BITLEN`/`RDB_14BITLEN`/`RDB_32BITLEN`/`RDB_64BITLEN`/`RDB_ENCVAL`；特殊编码 `RDB_ENC_INT8/INT16/INT32/LZF`；opcode `RDB_OPCODE_*`；类型 `RDB_TYPE_*`（`STRING`、`LIST_QUICKLIST_2`、`SET_INTSET`、`SET_LISTPACK`、`SET_METADATA`、`ZSET_LISTPACK`、`ZSET_2`、`HASH_LISTPACK`、`HASH_METADATA`、`HASH_TMPL_*`、`STREAM_LISTPACKS_5`、`MODULE_2` 等）。
- 相关：`src/server.h` 的 `RDBFLAGS_*`、`REDIS_AUTOSYNC_BYTES`（4MB）；`src/rio.c`（`rioWrite`/`rioRead`/`update_cksum` 钩子）；`src/cluster.c`/`asmDumpActiveImportTask`（`cluster-asm-task` AUX）；`src/t_stream.c` 的 `streamValidateListpackIntegrity`（加载时校验流块）；`src/t_zset.c` 的 `zsetConvertAfterBulkInsert`（加载后编码收敛）。

## 参考


- [Redis 源码：rdb.c](https://github.com/redis/redis/blob/unstable/src/rdb.c) —— 快照格式的写出与读回实现。
- [Redis 源码：rdb.h](https://github.com/redis/redis/blob/unstable/src/rdb.h) —— opcode、类型字节与版本号常量的定义。
- [Redis 文档：持久化](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) —— RDB 与 AOF 两种持久化方式的定位与取舍。
- [Redis 命令：BGSAVE](https://redis.io/docs/latest/commands/bgsave/) —— 触发后台快照的命令语义。
- [Redis 命令：SAVE](https://redis.io/docs/latest/commands/save/) —— 同步快照的命令语义。

- [Redis 源码：src/rdb.c（RDB 序列化与反序列化）](https://github.com/redis/redis/blob/unstable/src/rdb.c)
- [Redis 源码：src/rdb.h（类型字节与 opcode 常量）](https://github.com/redis/redis/blob/unstable/src/rdb.h)
- [Redis 文档：持久化 / RDB 快照](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)
- [Redis 命令文档：SAVE / BGSAVE / LASTSAVE](https://redis.io/docs/latest/commands/save/)
- [Redis 命令文档：DUMP / RESTORE](https://redis.io/docs/latest/commands/dump/)

## 与主核 / AI 的关系

Redis 这套快照机制里最值得主核借的是「先写临时文件、再原子改名」这一层：主核的多模态对象（尤其是大向量段）在序列化时同样需要一份「要么完整要么不存在」的落地物，否则崩溃后恢复出来的库可能带着半截段。需要注意的是 Redis 的快照是「某一时刻」的一致切面，靠的是 fork 出的子进程看到父进程冻结后的内存视图；主核是多写者引擎，没有等价的内存快照机制，就得靠 WAL 加事务边界自己切出这个一致点——这正是主核把持久化做成 WAL 而不是全量快照的原因。

「按内部编码分别写出、读回时按当前配置重新选择内存编码」这套思路对主核的直接价值有限：主核的向量段与元数据布局跟 Redis 的 listpack、intset 没有对应物，抄这套分支只会把主核自己的存储格式耦合到运行时配置上。

AI 侧若用 Redis 承担推理结果缓存，RDB 快照决定的是「缓存能不能扛过一次重启」：快照文件越大，fork 的写时复制峰值与落盘耗时越高，`rdb-save-incremental-fsync` 打开时还会在每写满 4MB 就 sync 一次，把刷盘成本摊进快照过程。纯缓存场景通常更愿意让上层在重启后重建而不是靠快照恢复，这时关掉 AOF 与 RDB、把预算留给内存反而更划算。
