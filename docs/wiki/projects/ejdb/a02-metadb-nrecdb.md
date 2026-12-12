---
project: ejdb
feature: metadb-nrecdb
title: metadb / nrecdb 与 c. / i. 元数据键
page_type: feature
schema_version: 2
refs:
  - path: src/ejdb2.c
    symbols: [_jb_db_meta_load, _jb_meta_nrecs_update, _jb_meta_nrecs_removedb, _jb_meta_nrecs_get, _jb_coll_load_indexes_lr, _jb_coll_load_index_lr, _jb_coll_add_meta_lr, ejdb_get_meta]
  - path: src/ejdb2_internal.h
    symbols: [METADB_ID, NUMRECSDB_ID, KEY_PREFIX_COLLMETA, KEY_PREFIX_IDXMETA, struct jbidx, struct jbcoll]
  - path: src/ejdb2.h.in
    symbols: [ejdb_get_meta]
  - path: src/tests/ejdb_test1.c
    symbols: [ejdb_get_meta, rnum]
  - path: src/jbr/jbr.c
    symbols: [ejdb_get_meta, _on_options]
---

# metadb / nrecdb 与 c. / i. 元数据键

## 先讲个场景

你在给一个桌面应用做"数据体检"功能：用户点一下"检查我的库"，你想告诉他——这个文件里有三个集合，`notes` 有 1200 篇、`tags` 有 37 个、`drafts` 是空的；`notes` 上有两个索引，一个在 `/title` 上是唯一索引、一个在 `/created` 上是整数索引。这些信息不能靠扫全表数出来：一个三百万文档的库，数一遍要几秒钟，而体检按钮应该瞬间返回。

所以引擎必须自己记着这些账。但记账的位置、记账的键长什么样，会反过来决定一堆看起来无关的行为：改集合名要不要重算计数、删索引要不要另删一条记录、重启后索引在报告里的顺序会不会变、两个集合的元数据会不会撞键。

ejdb 的做法是把账记在**同一个文件内部的两个保留逻辑库**里：库号 1 叫 metadb，存"有哪些集合、每个集合有哪些索引"的**定义**；库号 2 叫 nrecdb，存"每个逻辑库现在有几条记录"的**计数**。定义用文本键 `c.<dbid>` 与 `i.<coldbid>.<idxdbid>`，计数用数值键（就是 dbid 本身）。两类键、两种库标志、两套排序规则，全都压在一个文件里。

这一页要把这四样东西讲透：两个保留库各自用什么键、键里的数字是哪个库号、值里到底存了哪几个字段、以及"删一个集合"为什么要同时动两个库里的三条键。看明白之后你会知道为什么"改名很便宜、删库很啰嗦"，也会知道为什么用 `ejdb_get_meta` 打印出来的 JSON 里那个 `rnum` 其实**不在文件的元数据里**。

## 一句话职责

`metadb`（`METADB_ID` 为 1，用默认标志打开，键是变长文本）以 `c.<dbid>` 存集合定义、以 `i.<coldbid>.<idxdbid>` 存索引定义；`nrecdb`（`NUMRECSDB_ID` 为 2，用 `IWDB_VNUM64_KEYS` 打开，键是定长 32 位 dbid 再被编成变长数值）以 dbid 为键存一个 64 位增量计数；两者共同的不变量是**跨表连接键永远是库号而不是集合名**，所以改名只改 metadb 里一条值的一段字符串、计数一个字节都不用动。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实的查询或维护需求。

1. **打开数据库时要知道"文件里有什么"，而且必须是 O(集合数) 而不是 O(文档数)**。`_jb_db_meta_load` 只扫 metadb 这一张表，扫到 `c.` 开头的键就装一个集合对象，扫到 `i.` 开头的键直接扔掉——索引是在装集合的过程中另外按前缀定位的。所以打开一个一千两百万文档的库和打开一个空库，耗时差距只来自"集合个数"，与文档数无关。计数则完全跳过遍历：nrecdb 里一个 dbid 一条，取一条就是一次点查。

2. **计数必须能独立于元数据更新**。写入一篇文档要 `+1`，删一篇要 `-1`。如果计数存在集合的元数据 JSON 里，那每次写文档都要把那份 JSON 反序列化、改一个字段、再序列化写回去——一条文档写变成一次元数据重写，写放大立刻翻几倍，而且所有写同一集合的线程都要抢同一份元数据的写锁。把计数搬到另一个库、另一条键上之后，`+1` 就是 `iwkv_put` 带 `IWKV_VAL_INCREMENT` 的一次原地自增，连元数据都不碰。

3. **元数据必须能被人读出来**。`ejdb_get_meta` 是公开 API，HTTP 的 `/options` 和 WebSocket 的 `info` 命令都调它。它输出的 JSON 里有 `version`、`file`、`size`、`collections[]`、每个集合的 `rnum` 与 `indexes[]`，每个索引有 `ptr`、`mode`、`idbf`、`dbid`、`rnum`。这份报告是"当前内存里的真实状态"，不是"文件里那份原始字节"——两者的字段集合并不相同，这一点是本页最容易踩的坑。

### 它不解决什么

四条边界，都容易被误当成"元数据该负责"。

- **不记录集合的创建时间、文档大小、索引大小**。metadb 里的集合定义只有 `name` 与 `id` 两个字段，索引定义只有 `ptr`、`mode`、`idbf`、`dbid` 四个字段。想知道集合占多少页、索引占多少页，得往下问 iwkv 的文件状态（`iwkv_state`），ejdb 不转述。
- **不做键的语义校验**。metadb 是一张通用键值表，谁往里写什么键它都收。`c.3junk` 这种键会被 `strncmp` 判成"以 `c.` 开头"，然后被当成集合元数据去解析，解析失败才报错。前缀判断只比前两个字节，不是解析。
- **不保证库号连续**。集合库号由 `iwkv_new_db` 分配，语义是"当前最大库号加一"；删掉一个集合再新建，新集合拿到更大的号，空洞永远留着。所以 `c.1`、`c.2` 不会出现（1 和 2 被保留库占了），但 `c.7` 之后再创建集合可能直接是 `c.12`。
- **不维护两张表之间的事务性**。`ejdb_remove_collection` 是先删 `c.` 键、再删计数、再逐条删 `i.` 键、最后销毁逻辑库。中间任何一步失败，前面已经删掉的键不会回滚。这不是疏忽，是没有跨库事务可用——iwkv 的 `IWKV_SYNC` 只保证单次写落盘。

### 上下游是谁

- **上游**：`_jb_db_meta_load` 在 `ejdb_open` 里调，负责打开两个保留库并把集合装回内存；`_jb_coll_load_meta_lr` 与 `_jb_coll_load_indexes_lr` 在装单个集合时读 metadb；`ejdb_ensure_index`、`ejdb_remove_index`、`ejdb_remove_collection`、`ejdb_rename_collection` 是写 metadb 的四个入口。
- **下游**：`iwkv_db` 按库号取或建逻辑库（1 与 2 是写死的常量，不需要名字）；`iwkv_put` / `iwkv_del` / `iwkv_get_copy` 承担真正的读写；`iwkv_cursor_*` 提供按前缀定位与全扫。
- **邻居**：`ejdb_get_meta` 不读 metadb，它遍历内存里的 `mcolls` 哈希表现场拼一份 JSON——这份 JSON 与文件里的字节没有逐字段对应关系。

<figure class="wiki-viz" data-viz="ejdb-a02-three-dbs" data-kind="graph-relate" data-title="metadb、nrecdb 与集合库、索引库四者的指向：一条定义键、一条计数键、两个数据库"></figure>

## 数据结构长什么样

### 四个常量与它们的宽度

全部常量都在 `src/ejdb2_internal.h` 里，一共四行：

```c
#define METADB_ID           1
#define NUMRECSDB_ID        2    // DB for number of records per index/collection
#define KEY_PREFIX_COLLMETA "c." // Full key format: c.<coldbid>
#define KEY_PREFIX_IDXMETA  "i." // Full key format: i.<coldbid>.<idxdbid>
```

两个库号是 `1` 与 `2`，两个前缀是两字节的字符串。注释里写的是 `c.<coldbid>`，但写键的代码拼的是**集合自己的 dbid**（`jbc->dbid`），不是"coldbid"这个字面量——`coldbid` 只是历史命名，读代码时以实际传入的变量为准。

前缀的另一个用途是**缓冲区长度**：拼 `c.` 键的缓冲区声明成 `char keybuf[IWNUMBUF_SIZE + sizeof(KEY_PREFIX_COLLMETA)]`，也就是 32 加 3 等于 35 字节；拼 `i.` 键的缓冲区声明成 `char keybuf[sizeof(KEY_PREFIX_IDXMETA) + 1 + 2UL * IWNUMBUF_SIZE]`，也就是 3 加 1 加 64 等于 68 字节。`sizeof` 把字符串结尾的 `\0` 也算进去了，所以这两个缓冲区各自都留了 1 字节余量——拼完键之后还要写一个 NUL，收尾时用。

### c.<dbid> 的值里到底有什么

集合定义的写入点只有两处，两处写的字段**一模一样**，都只有两个：

```c
jbl_set_string(meta, "name", coll);   // 建集合时用的是调用方给的集合名
jbl_set_int64(meta, "id", dbid);      // 刚由 iwkv_new_db 分配出来的库号
```

改名走的是同一套：`ejdb_rename_collection` 新建一个对象，`jbl_set_string(nmeta, "name", new_coll)` 加 `jbl_set_int64(nmeta, "id", jbc->dbid)`，库号原样搬过去，然后 `iwkv_put(db->metadb, &key, &val, IWKV_SYNC)` 覆盖同一个 `c.<dbid>` 键。

所以**磁盘上的集合元数据永远只有 `name` 和 `id` 两个字段**。没有 `rnum`、没有 `indexes`、没有时间戳。这是本页最值得记住的一条：它是后面"为什么 `ejdb_get_meta` 里的 `rnum` 不算文件内容"的全部依据。

装载侧对称地只读这两个字段：`jbl_object_get_str(jbm, "name", &jbc->name)` 与 `jbl_object_get_i64(jbm, "id", &dbid)`，后者校验 `dbid < 1 || dbid > UINT32_MAX` 之后写进 `jbc->dbid`。

### i.<coldbid>.<idxdbid> 的值里的四个字段

索引定义的写入点在 `ejdb_ensure_index` 里，一次拼四个字段：

```c
jbl_set_string(&imeta, "ptr", path);       // 索引的 JSON 路径，形如 /title
jbl_set_int64(&imeta, "mode", idx->mode);  // 唯一位 + 类型位
jbl_set_int64(&imeta, "idbf", idx->idbf);  // 索引库的标志位
jbl_set_int64(&imeta, "dbid", idx->dbid);  // 索引自己的逻辑库号
```

对应的读取点在 `_jb_coll_load_index_lr`：四个字段**只要缺一个就整体判错**，返回 `EJDB_ERROR_INVALID_COLLECTION_INDEX_META`。这个"齐全才算数"的策略很重要——索引元数据缺 `idbf` 会让 `iwkv_db` 用错标志打开索引库，进而让后续所有索引键的比较规则错位，那比直接拒绝装载糟得多。

`ptr` 存的是可读的路径文本。测试里的元数据转储把它打出来就是 `"ptr": "/foo/bar"` 这样的形态，也就是说写进 metadb 的是人能认的 JSON 指针；代码里 `jbl_ptr_serialize(idx->ptr, xstr)` 把它写进字符串缓冲，装载时 `jbl_ptr_alloc(ptr, &idx->ptr)` 再解析回结构体。所以同一份数据有两种用法：当字符串给人看（`ejdb_get_meta` 与 `explain` 日志都这么用），当可比较对象判等——`ejdb_remove_index` 判断"是不是同一个索引"用的就是 `jbl_ptr_cmp(idx->ptr, ptr)`，它比的是路径段而不是原始字节。

`idbf` 是四个标志位的组合：`EJDB_IDX_I64` 映射到 `IWDB_VNUM64_KEYS`、`EJDB_IDX_F64` 映射到 `IWDB_REALNUM_KEYS`，非唯一再加 `IWDB_COMPOUND_KEYS`。这个值必须存进元数据，因为**重开文件时索引库已经存在，`iwkv_db` 要用它校验标志是否与创建时一致**，不一致直接返回 `IWKV_ERROR_INCOMPATIBLE_DB_MODE`。

### nrecdb 的键与值

计数的键只有一个 32 位整数：库号。值只有一个 64 位有符号整数：增量。

```c
dbid = IW_HTOIL(dbid);          // 32 位：归一成内部固定字节序（小端上恒等）
struct iwkv_val key = { .size = sizeof(dbid), .data = &dbid };
delta = IW_HTOILL(delta);       // 64 位，同上
struct iwkv_val val = { .size = sizeof(delta), .data = &delta };
return iwkv_put(db->nrecdb, &key, &val, IWKV_VAL_INCREMENT);
```

三个细节必须拆开说，因为它们经常被合并成一句错话。

第一，**键声明成 4 字节，落盘却不是 4 字节**。nrecdb 是用 `IWDB_VNUM64_KEYS` 打开的，iwkv 在写入前会把 4 字节的数值键重新编成变长数值（小于 `0x80` 是 1 字节，一直到 10 字节）。epoll 那套"键就是 4 字节"的直觉在这里不成立：dbid 为 3 的计数键在文件里占 1 字节。

第二，**`IW_HTOIL` 不是"转网络序"**。这组宏的定义是：只在 `basedefs.h` 里那行 `#if defined(IW_BIGENDIAN) || defined(IW_NET_BIGENDIAN)` 成立时才真的做字节反转，否则原样返回（`IW_HTOIL(num_)` 展开成 `(num_)`）。所以它在主流小端平台上是一次空操作，实际语义是"把主机序归一成内部固定字节序"，让同一份文件跨平台可读。把它读成"网络字节序"会推出"键是大端"的错误结论，而真实路径是"4 字节主机序 → 归一 → 再被编成变长"。这话还有一层：**那 4 个字节一个都不会原样落盘**，它们只是 `_to_effective_key` 的输入。

第三，**`IWKV_VAL_INCREMENT` 让"写"变成"加"**。同一面旗子还顺手关掉互斥的另一面：`iwkv_puth` 里有一句 `if (opflags & IWKV_VAL_INCREMENT) opflags &= ~IWKV_NO_OVERWRITE;`——自增语义下"键已存在"不是错误，是正常路径。所以 `+1` 与 `-1` 都不需要先读后写，一次 `iwkv_put` 就是一次原子增量。

<figure class="wiki-viz" data-viz="ejdb-a02-key-layout" data-kind="struct-layout" data-title="c.、i. 与 nrecdb 三族键的字节构成：文本键逐字节拼、数值键先小端再变长"></figure>

## 怎么实现的

### 第一步：两个保留库用两套标志打开

打开动作在 `_jb_db_meta_load` 的最前面，只有六行：

```c
if (!db->metadb) {
  rc = iwkv_db(db->iwkv, METADB_ID, 0, &db->metadb);
}
if (!db->nrecdb) {
  rc = iwkv_db(db->iwkv, NUMRECSDB_ID, IWDB_VNUM64_KEYS, &db->nrecdb);
}
```

metadb 传 `0`，因为它的键是变长文本，需要按字节比较；nrecdb 传 `IWDB_VNUM64_KEYS`，因为它的键是数值，需要按数值比较。这两种标志在 iwkv 里走完全不同的比较函数分支：文本分支按字节逐位相减，数值分支先把变长编码解回整数再比大小。**标志不是优化选项，是键的编码约定**——传错了不是变慢，是键找不到。

这里还有一个容易被忽略的对称性：`iwkv_db` 的语义是"取这个库号的句柄，没有就建"。所以第一次 `ejdb_open` 一个全新文件时，这两个库就是在这一步被创建出来的；而第二次打开时它们已经存在，`iwkv_db` 会校验传入的标志与库里记着的一致，不一致返回 `IWKV_ERROR_INCOMPATIBLE_DB_MODE`。**标志一旦写进文件头就改不动了**，这也是为什么 `i.` 元数据里必须存 `idbf`：索引库的标志是运行时算出来的，重开时必须从元数据里读回来才能通过这项校验。

两个 `if (!db->metadb)` 判空是为了可重入：`_jb_db_meta_load` 在同一个句柄上被调第二次时不会重复打开。这个判空在正常流程里几乎不会命中，但它让"打开失败后重试"这件事不至于在第二次调用时拿到一个被覆盖的旧句柄。

### 第二步：为什么 c. 与 i. 键按文本降序排列

这一节要回答的是"游标第一步会看到哪个集合"，答案和直觉相反。

iwkv 的比较函数返回值的符号约定是"负数表示存储键比游标键大"。ejdb 用的文本分支最终落到 `IW_CMP2(searched, stored)` 的逐字节相减，符号方向使得**字节值大的排在前面**。于是 metadb 里的物理顺序是**降序字典序**：`i.9.1` 排在 `i.10.1` 前面，`c.9` 排在 `c.10` 前面，所有 `i.` 开头的键都排在所有 `c.` 开头的键前面（因为 `i` 的字节值 0x69 大于 `c` 的 0x63）。

这个方向不是"数值库和文本库统一降序"这种整齐规则，而是各自按自己的比较器降序：数值库（`IWDB_VNUM64_KEYS`）用 `n1 > n2 ? -1 : …` 让数值大的在前，文本库（标志 0）用字节相减让字节大的在前。两者结论同形，机制不同——把"降序"当成 iwkv 的全局性质去推别的库会出错。

这个结论直接决定了两件事。

第一，**`IWKV_CURSOR_BEFORE_FIRST` 加 `IWKV_CURSOR_NEXT` 的扫描是从最大键走到最小键**，也就是从 `i.` 段走到 `c.` 段、在每个段内部从字节大的走到字节小的。所以库号为 3、4、9、10、11、12 的那批集合，`c.` 段里的装载顺序是 `c.9` → `c.4` → `c.3` → `c.12` → `c.11` → `c.10`：一位数与两位数之间按首字符比（`9` > `4` > `3` > `1`），同位数之间才是数值倒序。既不是 dbid 升序，也不是创建顺序。

第二，**索引元数据全部排在集合元数据之前**。这解释了为什么 `_jb_db_meta_load` 的全扫必须"跳过非 `c.` 键"而不是"扫到非 `c.` 键就停"：如果按"遇到第一个 `i.` 就收工"来写，一条集合都装不上——第一个键就是 `i.`。

顺带一个缓冲区层面的细节：拼键用的是 `snprintf(keybuf, sizeof(keybuf), KEY_PREFIX_COLLMETA "%u", dbid)`，返回值被赋给 `key.size`（`size_t`）。正常路径上返回值不会为负，所以"截断"只表现为 `key.size >= sizeof(keybuf)` 这一条判断。但因为 `snprintf` 返回的是"本应写入的长度"，这个判断在截断发生时依然成立，所以它同时兜住了"输出被截断"和"输出刚好填满"两种情况。

### 第三步：装载阶段的全扫与分拣

全扫的代码骨架是"打开在前、循环在中间、归一化在最后"：

```c
rc = iwkv_cursor_open(db->metadb, &cur, IWKV_CURSOR_BEFORE_FIRST, 0);
while (!(rc = iwkv_cursor_to(cur, IWKV_CURSOR_NEXT))) {
  struct iwkv_val key, val;
  RCC(rc, finish, iwkv_cursor_get(cur, &key, &val));
  if (!strncmp(key.data, KEY_PREFIX_COLLMETA, sizeof(KEY_PREFIX_COLLMETA) - 1)) {
    /* 装一个集合 */
  } else {
    iwkv_val_dispose(&val);   // i. 键：只要 val 不要 key，key 在循环末尾统一释放
  }
  iwkv_val_dispose(&key);
}
if (rc == IWKV_ERROR_NOTFOUND) {
  rc = 0;
}
```

分拣规则就是 `strncmp` 比两个字节。命中 `c.` 就把游标给的值当作集合元数据交给 `_jb_coll_init`；不命中就把值释放掉跳过。**索引元数据在这里被完整地跳过了一次**，随后由每个集合自己的 `_jb_coll_load_indexes_lr` 再按前缀单独定位一遍——也就是说 `i.` 键在全扫阶段被碰了两次（一次跳过、一次精确装载），代价是每个集合多一次前缀定位。

`iwkv_cursor_get` 一次同时给你 key 与 val 两份拷贝，两份都要显式 `iwkv_val_dispose`。代码里一共四个释放点：命中且成功（值在 `_jb_coll_init` 之后释放）、命中但失败（值与 key 都释放后跳出口）、未命中（只释放值）、每轮末尾（释放 key）。漏掉任何一个都是一次真实的内存泄漏，因为这两份数据是 iwkv 从页缓存里拷出来的独立副本。

前缀比较这里有一个可以讨论的边界：`strncmp` 只比两个字节，**没有先检查 `key.size >= 2`**。metadb 里的键在正常写入路径上最短也是 `c.3` 这样三个字节，所以这条路径不会触发；但如果有人往 metadb 里塞了一个 1 字节的键（或者文件被外部工具改过），这里就会读到键缓冲区之外。这条不变量是靠写入侧保证的，不是靠读取侧检查的。

### 第四步：i. 键的定位——GE 起点加上 PREV 回溯

单个集合装载索引时用的是"定位 + 回溯"，而不是全扫过滤：

```c
int sz = snprintf(buf, sizeof(buf), KEY_PREFIX_IDXMETA "%u.", jbc->dbid);
rc = iwkv_cursor_open(jbc->db->metadb, &cur, IWKV_CURSOR_GE, &kval);
if (rc == IWKV_ERROR_NOTFOUND) {
  rc = 0;
  goto finish;
}
do {
  iwkv_cursor_key(cur, &key);
  if ((key.size > sz) && !strncmp(buf, key.data, sz)) {
    iwkv_cursor_val(cur, &val);
    rc = _jb_coll_load_index_lr(jbc, &val);
    if (rc) break;
  } else {
    iwkv_val_dispose(&key);
  }
} while (!(rc = iwkv_cursor_to(cur, IWKV_CURSOR_PREV)));
if (rc == IWKV_ERROR_NOTFOUND) {
  rc = 0;
}
```

三个点要拆开看，少一个都会把这段读错。

**第一，`GE` 的落点是"不小于前缀的键里键值最小的那一个"，不是扫描方向上遇到的第一条。** iwkv 的定位用二分查插入位置，然后 `*oidx = idx ? idx - 1 : idx` 往回退一格。因为表是降序的（下标越小键越大），回退一格就停在"不小于前缀的最小键"上——也就是前缀区间的**末端**（降序排列里，末端是物理上的最后一行）。由于前缀本身通常不是一条真实键（`i.3.` 后面必须还跟索引库号），实际落点就是"严格大于前缀的最小键"。用具体键说：前缀 `i.3.` 比任何 `i.3.X` 都小（共同前缀相同、它更短），又比任何 `i.2.X` 都大，所以候选集就是全部 `i.3.*`，取其中文本最小者——索引库号是 4、5、6 时是 `i.3.4`；若库号是 4、5、10，则 `i.3.10` 比 `i.3.4` 小，落点是 `i.3.10`。

**第二，正因为落点落在区间的一端，后面必须配 `PREV` 反向走完整个区间。** `PREV` 在降序表里朝键值更大的方向移动，也就是按文本升序推进；从落点（本集合索引键里文本最小的那个）出发，正好把该集合的所有索引键逐个走完。走出区间后会遇到别的集合的索引键（例如 `i.4.1`，它的第二个数字是 4，比 3 大所以排在 `i.3.*` 之前），前缀不匹配，释放后继续走，直到游标返回 `IWKV_ERROR_NOTFOUND` 才停。**它靠"前缀过滤 + 走到尽头痛"收敛，不是靠"前缀不匹配就停"**——后者会漏掉"中间夹了别的集合的键"这种情况，也会漏掉"落点之后还有本集合的键"这种情况。

**第三，`GE` 打开游标这一步自己也可能返回 `IWKV_ERROR_NOTFOUND`**，代码把这一步单独归一成 0 并直接跳到出口。触发条件只有一个：metadb 是**空库**——iwkv 定位时下潜到的块带 `SBLK_DB` 标志（库尾块），此时它直接判 `NOTFOUND`，而不是"落在某个位置"。只要 metadb 里有一条键，这一步就不会失败：最坏也只是落到一个前缀不匹配的键上，交给循环体过滤。`goto finish` 之后 `iwkv_cursor_close(&cur)` 拿到的是空指针，而这个函数对空指针是安全的（`!curp || !*curp` 直接返回 0），所以提前跳出不会漏关。

**第四，`GE` 在"前缀比所有键都大"时会被钳到序首。** 二分结束时 `idx` 是"第一个小于 searched 的位置"；如果所有键都小于 searched，`idx` 就是 0，而 `*oidx = idx ? idx - 1 : idx` 里的三元表达式此时取 0，于是游标落在**第一条键**（也就是最大的那个键）上，它其实小于前缀。所以循环体第一轮就前缀不匹配，释放后 `PREV` 朝键值更大的方向走，一步就撞到 `NOTFOUND`。这也是"前缀过滤必须在循环体里逐轮做"而不能假定的原因：`GE` 的落点只保证"尽量接近"，不保证"满足前缀"，也不保证方向正确。

`(key.size > sz)` 这个判断比"前缀匹配"更严：它要求键**严格长于** `i.<dbid>.`，也就是后面必须至少还有一个字符（索引库号）。只有 `i.3.` 这个键本身会被排除——它不该存在，但万一存在也不该被当成索引去解析。

### 第五步：单个索引元数据怎么变回 jbidx

`_jb_coll_load_index_lr` 是"一段 binn 字节 → 一个 `struct jbidx` 节点"的全部代码，顺序是固定的：

1. `calloc` 一个 `struct jbidx`；
2. `jbl_init_from_buf(&imeta, mval->data, mval->size, true)` 把那一段字节包成栈上的 `jbl`；
3. 四个字段一次性取齐，缺任一返回 `EJDB_ERROR_INVALID_COLLECTION_INDEX_META`；
4. 把 `mode`、`idbf`、`dbid` 三个整数写进节点；
5. `jbl_ptr_alloc(ptr, &idx->ptr)` 把路径还原成可比较对象；
6. `iwkv_db(jbc->db->iwkv, idx->dbid, idx->idbf, &idx->idb)` 拿到索引库句柄；
7. `idx->rnum = _jb_meta_nrecs_get(jbc->db, idx->dbid)` 从 nrecdb 取计数；
8. `idx->next = jbc->idx; jbc->idx = idx;` 挂到集合的索引链头。

第六步是关键：`iwkv_db` 会用 `idx->idbf` 去校验索引库的标志。如果元数据里的 `idbf` 与库实际创建时的标志不一致，这里直接失败，**整个 `ejdb_open` 失败**。反过来说，`idbf` 存错一个位就等于让文件打不开，所以它不是"提示信息"而是"打开文件所必需的输入"。

第七步顺带回答了一个常见疑问：索引的 `rnum` 是从哪来的？答案是 nrecdb，**不是**元数据里那个同名字段。`_jb_coll_load_index_lr` 根本不读 `"rnum"`。元数据里确实也有一个 `rnum`，但它由 `_jb_idx_add_meta_lr` 在拼"给外面看的 JSON 报告"时写进**内存中的那份对象**，不是写进文件的。两条路径共用一个字段名、但走的是两条完全不同的通道——这是本页第二个容易踩的坑。

第八步的头插顺序也有后果。链是头插的，所以"最后装进来的索引排在最前"；而装载顺序（见上一节）是键的降序字典序从下边界往上，也就是文本升序。两个方向叠加之后，**索引链的物理顺序等于键的降序字典序**。在当前会话里新建索引也是头插，所以"链顺序 = 创建顺序倒序"。两者在库号位数相同时一致（4、5、6 三个索引两种算法都给 6、5、4），一旦库号跨过十位就分岔：先建 `i.3.9` 再建 `i.3.10`，当前会话里链是 `10, 9`，重开之后链变成 `9, 10`（因为 `i.3.9` 的文本更大，排在前面）。`ejdb_get_meta` 输出的 `indexes` 数组就是按链顺序拼的，所以**同一份文件在不同时刻打印出来的索引顺序可以不同**。测试里之所以没暴露这一点，是因为它用的索引库号都是个位数。

### 第六步：建集合时写 c. 键的顺序与回滚

`_jb_coll_acquire_keeplock2` 的新建分支顺序很讲究，因为中间每一步都可能失败：

```c
RCC(rc, create_finish, iwkv_new_db(db->iwkv, IWDB_VNUM64_KEYS, &dbid, &cdb));
/* 建 jbl：name + id */
RCC(rc, create_finish, _jb_jbl_serialize_alloc(meta, &val.data, &val.size));
key.size = snprintf(keybuf, sizeof(keybuf), KEY_PREFIX_COLLMETA "%u", dbid);
rc = iwkv_put(db->metadb, &key, &val, IWKV_SYNC);
RCGO(rc, create_finish);
```

`iwkv_new_db` 先分配库号并建出文档库，再写元数据键。这个顺序不能反：键里要拼库号，没有库号就拼不出键。代价是失败时要多清一样东西——`create_finish` 里除了 `free(val.data)`、`jbl_destroy(&meta)`，还有 `iwkv_db_destroy(&cdb)`，把刚建出来的空库销毁掉。

`iwkv_put` 这里带 `IWKV_SYNC`，而索引元数据的写入**不带**。这个不对称是有意的：集合定义是"这个库存在过"的唯一证据，丢了它整个集合的文档就变成孤儿；索引定义丢了只是索引要重建（数据还在文档库和索引库里），而且 `ejdb_ensure_index` 本来就会对全表回填一次。**用一次 fsync 换"集合不会凭空消失"，用省一次 fsync 换"索引可以重建"**。

最后一步 `_jb_coll_init(jbc, 0)` 如果失败，会执行 `iwkv_del(db->metadb, &key, IWKV_SYNC)` 把刚写的元数据删掉，再销毁文档库。这是"写键在前、初始化在后"的顺序带来的补偿逻辑：键已经落盘了，初始化失败就必须把键删掉，否则下次打开会看到一个装不起来的集合，整个库打不开。

### 第七步：建索引时写 i. 键

`ejdb_ensure_index` 的顺序与建集合同构，但多了"先算标志再建库"这一步：

1. 校验 `mode` 的类型位只能是 STR / I64 / F64 三者之一，否则 `EJDB_ERROR_INVALID_INDEX_MODE`；
2. 遍历 `jbc->idx` 链，按 `(mode & ~EJDB_IDX_UNIQUE)` 与 `jbl_ptr_cmp` 判重——路径与类型都一样就算同一个索引，此时只有唯一位不同才报 `EJDB_ERROR_MISMATCHED_INDEX_UNIQUENESS_MODE`；
3. 按 `mode` 算出 `idx->idbf`；
4. `iwkv_new_db(db->iwkv, idx->idbf, &idx->dbid, &idx->idb)` 建索引库；
5. `_jb_idx_fill(idx)` 扫一遍集合文档库，把已有的文档全部回填进新索引；
6. 拼 `i.<集合库号>.<索引库号>` 写 metadb，opflags 传 0；
7. 头插进 `jbc->idx`。

第五步是一次**全集合扫描**，这是"后建索引"的固有代价：给一个已经有一百万文档的集合加索引，就要读一百万条文档、为每条产出若干索引项。它发生在写元数据之前，所以回填失败时文件里不会留下一个"存在但没有内容"的索引定义。

判重的那个表达式值得单独看一眼：`(idx->mode & ~EJDB_IDX_UNIQUE) == (mode & ~EJDB_IDX_UNIQUE)` 把唯一位抹掉再比，所以"同一路径的 STR 非唯一索引"和"同一路径的 STR 唯一索引"会被认成同一个索引，然后因为 `idx->mode != mode` 报唯一性模式不匹配。**唯一性不能悄悄改**，只能先删再建。

### 第八步：计数的写入路径

所有计数写入都收口到两个内联函数，`_jb_meta_nrecs_update` 与 `_jb_meta_nrecs_removedb`。前者带 `IWKV_VAL_INCREMENT`，后者是一次 `iwkv_del`。

调用点一共六处，可以按"加、减、清"分成三组：

- **加一**：`_jb_put_handler_after` 里 `if (!prev) { _jb_meta_nrecs_update(jbc->db, jbc->dbid, 1); jbc->rnum += 1; }`。注意条件 `!prev`——只有"这条 id 之前不存在"（纯新增）才加一，覆盖写不加。
- **减一**：`ejdb_del`、`jb_del`、`jb_cursor_del` 三条删除路径各一句 `_jb_meta_nrecs_update(jbc->db, jbc->dbid, -1)`，紧跟在 `iwkv_del` 或 `iwkv_cursor_del` 成功之后。
- **清空**：`ejdb_remove_index` 里 `_jb_meta_nrecs_removedb(db, idx->dbid)`；`ejdb_remove_collection` 里先 `_jb_meta_nrecs_removedb(db, jbc->dbid)`，再对每个索引 `_jb_meta_nrecs_removedb(db, idx->dbid)`。

索引计数走的是同一个函数、同一个库，只是键换成了索引自己的 dbid：

```c
if (delta && !_jb_meta_nrecs_update(idx->jbc->db, idx->dbid, delta)) {
  idx->rnum += delta;
}
```

这里有一个不对称值得记住：**索引的 `rnum` 只在计数写成功时才在内存里前进**（`!` 判的是返回值 0），而集合的 `rnum` 在 `jbc->rnum += 1` / `-= 1` 时完全不看返回值。也就是说计数写失败时，索引的内存计数与磁盘计数会一起停在旧值（一致但偏小），集合的内存计数会前进而磁盘计数停在旧值（不一致）。这不是设计上的优雅，是两处代码写法的历史差异；读代码时值得知道它们的语义并不相同。

### 第九步：计数读取与"没有记录等于零"

读计数只有一条路径：

```c
uint64_t ret = 0;
iwkv_get_copy(db->nrecdb, &key, &ret, sizeof(ret), &vsz);
if (vsz == sizeof(ret)) {
  ret = IW_ITOHLL(ret);
}
return (int64_t) ret;
```

三个要点。

**返回值被忽略。** `iwkv_get_copy` 找不到键时返回 `IWKV_ERROR_NOTFOUND` 并把 `vsz` 置 0，而这里根本没看返回值——直接靠 `vsz == sizeof(ret)` 判断"读到了 8 字节"。所以**计数键不存在时读回 0**，不是错误。这条语义让"新集合第一次读计数"变成自然路径，不需要特判。

**`IW_ITOHLL` 是反方向的同一件事。** 写入时 `IW_HTOILL` 把主机序归一到内部固定字节序，读取时 `IW_ITOHLL` 还原回主机序。在 x86 上两个都是恒等展开（宏体就是 `(num_)`），这套宏存在的意义是让文件格式与平台无关——而这份"平台无关"只覆盖这 8 个字节，`IWDB_VNUM64_KEYS` 那层变长编码才是键最终的样子。

**`vsz` 不等于 8 就当 0。** 如果这条键被外部工具写成了一个 4 字节值，读回 0 而不是"尽力解释"。4 字节分支其实存在于自增路径里（`_num2lebuf` 支持 4 与 8），但 ejdb 只写 8 字节，所以读取侧只认 8。

### 第十步：删除路径上两个表的同步

删集合是这一页最"啰嗦"的一段，因为它要动三个地方：metadb 的一条 `c.` 键、metadb 的若干条 `i.` 键、nrecdb 的若干条计数键，外加销毁若干个逻辑库。

```c
key.size = snprintf(keybuf, sizeof(keybuf), KEY_PREFIX_COLLMETA "%u", jbc->dbid);
RCC(rc, finish, iwkv_del(jbc->db->metadb, &key, IWKV_SYNC));
_jb_meta_nrecs_removedb(db, jbc->dbid);
for (idx = jbc->idx; idx; idx = idx->next) {
  key.size = snprintf(keybuf, sizeof(keybuf), KEY_PREFIX_IDXMETA "%u" "." "%u", jbc->dbid, idx->dbid);
  RCC(rc, finish, iwkv_del(jbc->db->metadb, &key, 0));
  _jb_meta_nrecs_removedb(db, idx->dbid);
}
/* 逐个 iwkv_db_destroy(&idx->idb)，再 iwkv_db_destroy(&jbc->cdb)，最后 iwhmap_remove */
```

顺序的含义很清楚：**先把"定义"删掉，再把"计数"删掉，最后才销毁数据**。如果反过来先销毁库再删键，中间崩溃会留下"元数据指向一个不存在的库"的状态，下次打开时 `iwkv_db(…, jbc->dbid, IWDB_VNUM64_KEYS, …)` 会试着把那个库重建出来（`iwkv_db` 的语义是"没有就建"），于是你得到一个空集合加上一条过期元数据——比干脆打不开更难诊断。

计数器删除用的是 `_jb_meta_nrecs_removedb` 而不是 `_jb_meta_nrecs_update(…, -nrecs)`，因为**计数键的存在本身就表示"这个库还有记录"**。直接删键，比写一个 0 更干净：以后如果有别的地方读到一个不存在的库号，拿到的是 0 而不是一个残留的零值。

`iwkv_del` 的 opflags 也不一致：`c.` 键带 `IWKV_SYNC`，`i.` 键不带。这与写入侧的不对称对齐——集合定义的存在性是硬要求，索引定义的丢失可以靠 `ejdb_ensure_index` 重建。

删索引是同一模式的缩小版：删 `i.` 键、删计数、从链上摘掉节点、`iwkv_db_destroy(&idx->idb)`。它不碰 `c.` 键，也不碰别的索引。

### 第十一步：改名只动一个键的一段值

`ejdb_rename_collection` 是这一页里最便宜的操作，也是最能说明"用库号做连接键"这个决定价值的地方：

```c
jbl_set_string(nmeta, "name", new_coll);
jbl_set_int64(nmeta, "id", jbc->dbid);         // 库号原样搬
_iwkv_put(db->metadb, &key, &val, IWKV_SYNC);  // 键还是 c.<jbc->dbid>
iwhmap_rename(db->mcolls, coll, (void*) new_name);
jbc->name = new_name;
jbl_destroy(&jbc->meta);
jbc->meta = nmeta;
```

键一个字节都没变，变的只是值里 `name` 那个字符串。所以：nrecdb 不用动（键是库号）、索引的 `i.` 键不用动（键里也是库号）、文档库不用动（库号没变）、WAL 只需要追加一条记录。

这里有一处必须小心的地方：`new_name` 指向 `nmeta` 这份文档的内存，而旧的 `jbc->name` 指向旧 `meta` 的内存。代码在 `iwhmap_rename` 之后把 `jbc->name` 换成 `new_name`、`jbc->meta` 换成 `nmeta`、再 `jbl_destroy` 旧的——**顺序反了就是 use-after-free**，因为 `jbc->name` 是旧文档里的一个内嵌指针（`jbl_object_get_str` 拿到的地址指向文档缓冲区内部，不是独立分配）。这也解释了为什么 `_jb_coll_release` 里只需要 `jbl_destroy(&jbc->meta)`，不需要单独释放 `name`。

改名的失败窗口也值得看一眼：`iwkv_put` 成功但 `iwhmap_rename` 失败时，磁盘上已经是新名字、内存里还是旧名字。代码没有回滚磁盘，所以下一次打开会看到新名字，而当前进程继续用旧名字——这是这段代码里唯一的不一致窗口，正常情况下 `iwhmap_rename` 只会因为内存不足失败。

### 第十二步：对外报告走的是另一条路

`ejdb_get_meta` 不读 metadb。它拿句柄级读锁，然后遍历内存里的 `mcolls` 哈希表，为每个集合调 `_jb_coll_add_meta_lr` 现场拼一个对象：

```c
jbl_set_string(jbl, "version", ejdb_version_full());
jbl_set_string(jbl, "file", sfsm.exfile.file.opts.path);
jbl_set_int64(jbl, "size", (int64_t) sfsm.exfile.fsize);
/* collections[]: name, dbid, rnum, indexes[]: ptr, mode, idbf, dbid, rnum */
```

三个字段来自文件状态（`iwkv_state`），其余全部来自内存。报告用的键名还和文件里不完全一样：文件里集合的库号字段叫 `id`，报告里叫 `dbid`；报告里的 `rnum` 文件里根本没有。由此产生三条容易被当成"文件内容"的误解：

- `rnum` 是 `jbc->rnum` 这个内存字段，它的真值在 nrecdb 里，但它此刻的值来自"打开时读到的计数 + 本次会话的增减"，与会话期间的失败可能已经偏了（见第八步的不对称）。
- `indexes` 数组的顺序是 `jbc->idx` 链的顺序，也就是创建倒序或键的降序字典序（见第五步），不是 dbid 升序。
- `collections` 数组的顺序是 `iwhmap` 的遍历顺序，也就是哈希序，既不是 dbid 序也不是名字序。

同一份文件用 `ejdb_get_meta` 在不同进程里打出来的 JSON，除了这三个数组的顺序可能不同之外，`file` 与 `size` 也会随文件增长变化。**它是诊断视图，不是序列化格式**——想拿它当备份清单用，得先接受它不稳定。

<figure class="wiki-viz" data-viz="ejdb-a02-meta-scan" data-kind="collection-state" data-title="metadb 里并存的两类键按真实降序排列：全扫怎么分拣、GE 加 PREV 怎么只捞一个集合的索引"></figure>

<figure class="wiki-viz" data-viz="ejdb-a02-nrecs-flow" data-kind="step-machine" data-title="一次 put_new 到计数落盘的推进：文档键、索引键、计数键各自在哪一步动"></figure>

## 一次操作里数据怎么变

场景：文件里已有集合 `notes`（库号 3，1200 篇，最大 id 1207）与 `tags`（库号 4，37 篇），`notes` 上有一个 `/title` 的唯一索引（索引库号 5）。现在往 `notes` 里新增一篇文档，id 由引擎分配为 1208。

| 步 | 动作 | metadb | nrecdb | 集合库 / 索引库 |
|---|---|---|---|---|
| 0 | 起点 | `c.3`（name=notes,id=3）、`c.4`、`i.3.5` | 键 3 → 1200、键 4 → 37、键 5 → 1200 | 库 3、库 4、库 5 各有内容 |
| 1 | `_jb_put_new_lw` 取号 | 未动 | 未动 | 内存里 `id_seq` = 1208 |
| 2 | `iwkv_puth` 写文档键 | 未动 | 未动 | 库 3 多一条 1208 |
| 3 | `_jb_put_handler_after` 遍历索引 | 未动 | 未动 | 库 5 多一条 `/title` 键 |
| 4 | 索引计数 +1 | 未动 | 键 5：1200 → 1201 | `idx->rnum` = 1201 |
| 5 | 集合计数 +1（`!prev` 成立） | 未动 | 键 3：1200 → 1201 | `jbc->rnum` = 1201 |
| 6 | 返回 id | 未动 | 未动 | 未动 |

四点值得留意。

**第一，一次新增只动 nrecdb 的两条键，metadb 一个字节都不写。** 这就是"计数搬到另一个库"的收益：写文档的路径上没有元数据重写，也没有元数据序列化。

**第二，两个计数的更新有先后，且失败语义不同。** 索引计数在索引项写入之后立即更新，集合计数在整条索引链跑完之后更新。如果某条索引写到一半失败，`fail_idx` 之前的索引项会被逐个删掉、文档键也会被删掉，此时索引计数与集合计数都还没前进——回滚是干净的。这正是把"计数 +1"放在最后一行的原因。

**第三，覆盖写不加计数。** 同样的场景若 id 换成已存在的 1207，则第 4、5 步都不发生（`prev` 非空），两个计数都不动。这也意味着"用 `ejdb_put` 反复覆盖同一条 id"不会把计数累加成一堆假数字。

**第四，`IWKV_SYNC` 没有出现在这条路径上。** 文档键、索引键、计数键的写入 opflags 都是 0 或 `IWKV_NO_OVERWRITE`，落盘时机交给 WAL 的 savepoint 超时。只有元数据写入（建集合、改名、删集合）才带 `IWKV_SYNC`。**持久性等级是按"丢了能不能重建"分的，不是按"重要不重要"分的。**

### 同一条链上的另外三种操作

| 操作 | metadb | nrecdb | 备注 |
|---|---|---|---|
| 删文档 | 未动 | 被删文档所属集合键 -1 | 三条删除路径共用同一句 |
| 删索引 | 删 `i.3.5` | 删键 5 | 摘链、销毁库 5 |
| 删集合 | 删 `c.4` 与它下面所有 `i.4.*` | 删键 4 与所有索引键 | 最后销毁库 4 与索引库 |
| 改名 | 覆盖 `c.3` 的值（键不变） | 完全未动 | 只改 `name` 一段字符串 |

删集合那一行的顺序是"先 `c.` 后计数后 `i.` 后销毁库"，与第十步的代码顺序一致。把它和"删索引"对比可以看出设计的一致性：**定义键先删、计数键跟着删、数据最后销毁**，任何一个中间失败都不会留下"元数据指向不存在数据"的组合。

## 关键取舍

### 取舍一：计数存在独立库，代价是两张表可能不一致

收益是写路径上零元数据重写、`+1` 是一次原地自增。代价是"集合有多少条"这个事实被存在两个地方：nrecdb 里的持久计数，和 `jbc->rnum` 里的内存副本。任何一处写失败都会让两者分岔，而引擎不做对账——`_jb_meta_nrecs_update` 的返回值在集合路径上被完全忽略。

换成"每次打开时扫全表数一遍"会怎样：打开耗时从 O(集合数) 变成 O(文档数)，一个三百万文档的库要几十秒。**用"计数可能与实际差几条"换掉"打开时全表扫描"，代价是计数只能当统计量用，不能当事务性约束**——所以 ejdb 里没有任何"根据 rnum 做分页或截断"的逻辑。

### 取舍二：跨表连接键用库号，代价是库号泄漏到人面前

`c.3` 这个键里的 3 是库号，`i.3.5` 里的两个数字都是库号，nrecdb 的键也是库号。这带来改名与删库的极简实现，代价是**所有对外可见的东西都带着库号**：`ejdb_get_meta` 的输出里有 `dbid`，`explain` 日志里有 `STR|3 /lastName` 这样的模式串，索引库号也直接出现在元数据里。

换成用集合名做键会怎样：改名要重写所有 `i.<coll>.<idx>` 键（每条一次写、每条一次删），而且"两个集合同名"这件事必须在键层面处理（要么禁止、要么加后缀）。**用"库号泄漏"换掉"改名要批量重写键"，代价是所有人类可读的输出里都多一个需要解释的数字。**

### 取舍三：metadb 用一张表混装两类元数据，代价是每次都要前缀过滤

`c.` 与 `i.` 在同一个库里，靠两字节前缀区分。收益是打开时只需要遍历一张表、索引元数据的位置与集合元数据在同一个有序空间里（所以 `GE i.<dbid>.` 能直接跳到该集合的索引区间）。代价是每个读路径上都要写前缀判断，而且判断只能靠 `strncmp` 而不是"键的类型"。

换成两个库（metadb 放集合、idxdb 放索引）会怎样：打开时少一次前缀比对，但索引定位要按 `i.<coldbid>.` 在另一个库里做一次前缀扫描，`iwkv_db` 多一个保留库号，且"删除集合时要清两个库"变成跨库操作——而现在只需要在同一个库里删多条键。**用"每轮多一次两字节比较"换掉"第三个保留库和跨库清理"，代价是键的语义完全依赖字符串前缀约定。**

### 取舍四：索引元数据不 fsync，代价是可能丢索引定义

`ejdb_ensure_index` 写 `i.` 键用的是 opflags 0，而建集合写 `c.` 键用 `IWKV_SYNC`。收益是建索引不用等一次 fsync（回填阶段已经足够慢，再叠一次刷盘没必要）。代价是掉电后可能出现"索引库里有数据、metadb 里没有索引定义"的状态——此时索引库变成孤儿库，库号被占用但没有任何元数据指向它，后续查询也不会用它。

换成两者都 fsync 会怎样：建索引在回填完之后多一次同步写，代价不大，但会掩盖一个设计事实——**索引定义是可重建的，集合定义不是**。`ejdb_ensure_index` 对已存在的文档会全表回填，所以"重新声明一次索引"就能把定义补回来；而集合定义丢了，文档库就变成没有名字的孤儿库，只能靠人工猜库号。**用"索引可以丢"换掉"每次建索引都刷盘"，代价是崩溃恢复后需要一次人工核对。**

### 取舍五：删除不做事务，代价是中间态可见

删集合是"删元数据键 → 删计数键 → 删索引键 → 销毁库"四段串行，每段之间都可能失败。收益是不需要跨库事务（iwkv 没有这个能力），每段都是幂等的单键操作。代价是崩溃可能留下"`c.` 已删、库还在"或"`c.` 还在、库已删"的中间态。

第二种中间态其实更常见也更麻烦：`c.` 还在而文档库已被销毁时，下次打开 `_jb_coll_load_meta_lr` 里那句 `iwkv_db(…, jbc->dbid, IWDB_VNUM64_KEYS, …)` 会因为"库不存在就建"的语义把空库重建出来。于是你得到一个 0 篇文档、定义还在的集合——数据确实没了，但引擎不报错。**用"可能留下空壳集合"换掉"删除需要事务"，代价是删库不是原子的，而引擎选择让它在失败时"看起来正常"而不是"打不开"。**

## 边界与常见误解

**误解一：以为 nrecdb 的键是网络字节序的 4 字节 dbid。** 不是。代码里 `dbid = IW_HTOIL(dbid)` 之后把 4 字节缓冲交给 iwkv，而 `IW_HTOIL` 只在小端平台上是空操作、在 `IW_BIGENDIAN` 构建里才做反转——它的实际语义是"归一成内部固定字节序"，不是"转网络序"。更关键的是 nrecdb 用 `IWDB_VNUM64_KEYS` 打开，iwkv 在写入前会把这个 4 字节数值**重新编成变长数值**，所以 dbid 为 3 的计数键在文件里只占 1 字节。把它想成"固定 4 字节大端"会同时错在字节序、宽度和编码三层。

**误解二：以为 `c.<dbid>` 的值里存着 `rnum`。** 不是。写入侧只有 `jbl_set_string(meta, "name", …)` 与 `jbl_set_int64(meta, "id", …)` 两次调用，改名路径同样只写这两个字段。你在 `ejdb_get_meta` 输出里看到的 `rnum` 是 `jbc->rnum` 这个内存字段，真值在 nrecdb 里，报告时现拼。同理，索引元数据里那个 `rnum` 由 `_jb_idx_add_meta_lr` 写进内存对象，装载侧 `_jb_coll_load_index_lr` 根本不读它——它一定是从 nrecdb 取的。

**误解三：以为计数按集合名索引。** 不是，按库号。证据是 `_jb_meta_nrecs_update` 的第二个参数是 `dbid`，调用点传的是 `jbc->dbid` 或 `idx->dbid`，从不传名字。直接后果就是改名极其便宜：`c.3` 这个键不变，nrecdb 的键 3 不变，变的只是值里那个字符串。反过来说，如果哪天有人手工把 `c.3` 的值里的 `id` 改成 4，计数不会跟着搬家——重启后这个集合会去读键 4 的计数，拿到的是 `tags` 的条数。

**误解四：以为集合按 dbid 升序装载。** 不是。metadb 的物理顺序是键的降序字典序，`c.9` 排在 `c.10` 前面，`i.` 段整体排在 `c.` 段前面。全扫用 `BEFORE_FIRST` 加 `NEXT`，所以从 `i.` 段走到 `c.` 段、每段内部从文本大的走到文本小的。这个顺序只有在库里全是两位数 dbid 时才和数值序一致，所以"看着像升序"是个位数集合造成的巧合。

**误解五：以为 `i.` 键的定位是"扫到前缀不匹配就停"。** 不是。`GE` 在降序表里落在"不小于前缀的键中最小的那个"，也就是该集合索引区间的下边界；然后配 `PREV` 朝键值更大的方向回溯，把整个区间走完，靠前缀过滤跳过夹在中间的别的集合的键，一直走到 `NOTFOUND` 才收工。另外 `iwkv_cursor_open(…, IWKV_CURSOR_GE, …)` 自己也可能返回 `NOTFOUND`（例如 metadb 是空的），代码把这一步单独归一成 0 并直接跳到出口——所以这段有两个 `NOTFOUND` 归一化，不是一个。

**误解六：以为计数键缺失会报错。** 不会。`_jb_meta_nrecs_get` 忽略 `iwkv_get_copy` 的返回值，只靠 `vsz == sizeof(ret)` 判断读没读到 8 字节，读不到就返回 0。这条语义让"新集合第一次读计数"不需要特判。反过来它也有一个坑：计数键存在但值不是 8 字节时同样读回 0，不会报"格式不对"。

**误解七：以为 `ejdb_get_meta` 打印的就是文件里的元数据。** 不是，它是内存视图：`collections` 按 `iwhmap` 哈希序、`indexes` 按 `jbc->idx` 链序（创建倒序或键的降序字典序，跨十位库号时两者会不一致）、`rnum` 是内存计数。想确认文件里到底写了什么，得直接看 metadb 的 `c.` / `i.` 键值——那里只有 `name`/`id` 与 `ptr`/`mode`/`idbf`/`dbid`。

**误解八：以为删集合的顺序可以随便排。** 不行。代码是"先删 `c.`（带 `IWKV_SYNC`）→ 再删计数 → 再删 `i.` → 最后销毁逻辑库"。反过来先销毁库会留下"元数据指向不存在的库"，而 `iwkv_db` 的语义是"没有就建"，于是下次打开会凭空重建一个空库——数据没了但引擎不报错，是最难诊断的一种残留。

**误解九：以为 `id` 字段的范围校验能拦住 1 和 2。** 不能。`_jb_coll_load_meta_lr` 只校验 `dbid < 1 || dbid > UINT32_MAX`，1 与 2 都在合法区间里。如果元数据里真的出现 `id = 1`，装载时会走到 `iwkv_db(db->iwkv, 1, IWDB_VNUM64_KEYS, &jbc->cdb)`，而库 1 当初是用标志 0 打开的，于是返回 `IWKV_ERROR_INCOMPATIBLE_DB_MODE`，整个 `ejdb_open` 失败。**它是被标志校验拦下的，不是被范围校验拦下的**——两者的错误码不同，排查时看错误码能直接分辨。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/ejdb2_internal.h` | `METADB_ID` | 保留库号 1，默认标志，键是变长文本 |
| `src/ejdb2_internal.h` | `NUMRECSDB_ID` | 保留库号 2，`IWDB_VNUM64_KEYS`，键是数值 dbid |
| `src/ejdb2_internal.h` | `KEY_PREFIX_COLLMETA` | `"c."`，拼集合元数据键、也是全扫时的分拣依据 |
| `src/ejdb2_internal.h` | `KEY_PREFIX_IDXMETA` | `"i."`，拼索引元数据键、也是 GE 定位的前缀源 |
| `src/ejdb2_internal.h` | `struct jbidx` | 索引节点：`ptr`、`mode`、`idbf`、`dbid`、`idb`、`rnum`、`next` |
| `src/ejdb2_internal.h` | `struct jbcoll` | 集合对象：`dbid`、`name`、`cdb`、`meta`、`idx` 链、`rnum`、`id_seq` |
| `src/ejdb2.c` | `_jb_db_meta_load` | 打开两个保留库，全扫 metadb 按 `c.` 前缀装集合 |
| `src/ejdb2.c` | `_jb_coll_load_indexes_lr` | 用 `i.<dbid>.` 前缀做 `GE` 定位，再按 `PREV` 回溯装载索引 |
| `src/ejdb2.c` | `_jb_coll_load_index_lr` | 四个字段取齐、还原 `ptr`、按 `idbf` 打开索引库、从 nrecdb 取计数 |
| `src/ejdb2.c` | `_jb_meta_nrecs_update` | 带 `IWKV_VAL_INCREMENT` 的计数增量写 |
| `src/ejdb2.c` | `_jb_meta_nrecs_get` | 读 8 字节计数，读不到返回 0 |
| `src/ejdb2.c` | `_jb_meta_nrecs_removedb` | 删计数键，用于删索引与删集合 |
| `src/ejdb2.c` | `_jb_coll_add_meta_lr` | 拼对外报告的集合对象（含现算的 `rnum` 与 `indexes` 数组） |
| `src/ejdb2.c` | `ejdb_get_meta` | 遍历 `mcolls` 现场生成诊断 JSON |
| `src/ejdb2.h.in` | `ejdb_get_meta` | 公开契约：`version`、`file`、`size`、`collections` |
| `src/jbr/jbr.c` | `_on_options` | HTTP `/options` 路由把 `ejdb_get_meta` 的输出直接回给客户端 |
| `src/tests/ejdb_test1.c` | `rnum` | 重开文件后校验 `/collections/1/rnum` 仍是从 nrecdb 读回来的值 |

## 参考

- [EJDB2 官方仓库](https://github.com/Softmotions/ejdb)：`src/ejdb2.c` 与 `src/ejdb2_internal.h` 覆盖了本文全部符号。
- [EJDB2 README 的 Storage maintenance 一节](https://github.com/Softmotions/ejdb/blob/master/README.md)：`ejdb_get_meta` 的输出字段与示例，注意它描述的是诊断视图。
- [IOWOW 存储引擎](https://github.com/Softmotions/iowow)：`IWDB_VNUM64_KEYS`、`IWKV_VAL_INCREMENT`、变长数值编码与 `iwkv_db` 的标志校验都在这一层。
- [iowow 的 iwkv 公共头](https://github.com/Softmotions/iowow/blob/master/src/kv/iwkv.h)：`IWKV_CURSOR_GE` 等游标操作与 `IWDB_*` 标志位的权威定义。

## 与主核 / AI 的关系

主核的元数据是"一个 catalog 表 + 若干系统视图"，键是字符串名字、值是行；ejdb 的元数据是"两个保留 KV 库 + 前缀约定"，键是名字或库号、值是 binn 文档。对照这一页，四条工程启示：

1. **"人读的视图"与"盘上的格式"要分开设计，并且明确哪一个是契约。** `ejdb_get_meta` 的输出字段比文件里多（多了 `rnum`、`version`、`file`、`size`、`indexes` 数组），顺序还不稳定。它是给人看的诊断视图，不是序列化格式。给 agent 设计元数据接口时，如果把"报告"当成"存储格式"写进文档，后来者会照着它去解析文件，然后在第一个多出来的字段上翻车。
2. **计数这类高频小更新应该有自己的物理位置。** 把 `+1` 塞进集合的元数据文档里，会让每次文档写入都重写一遍元数据。分离出来的代价是"两处可能不一致"，收益是写路径上零元数据重写。判据是"更新频率差两个数量级的东西不该共享同一个存储单元"。
3. **跨表连接键要选不可变的那个。** 库号不可变、集合名可变，所以键全用库号，改名变成改一个字符串。选名字做键的系统，改名会退化成一次批量重写。给 agent 写 schema 时，"用哪个字段做外键"的正确判据是"它会不会被用户改"。
4. **删除顺序就是崩溃恢复策略。** 先删定义、再删计数、最后销毁数据，任何中间失败都只留下"能被识别为可重建"的状态（空壳集合），而不是"打不开"。反过来的顺序会制造"元数据指向被 `iwkv_db` 自动重建的空库"这种静默数据丢失。写删除逻辑时，"哪一步先做"这个问题的答案应该是"崩溃在哪一步都还能诊断"。
