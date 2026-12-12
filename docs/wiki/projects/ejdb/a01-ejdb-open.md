---
project: ejdb
feature: ejdb-open
title: 单文件嵌入式引擎与 ejdb_open 生命周期
page_type: feature
schema_version: 2
refs:
  - path: src/ejdb2.c
    symbols: [ejdb_open, _jb_db_meta_load, _jb_db_release, ejdb_close, _jb_wal_lock_interceptor]
  - path: src/ejdb2_internal.h
    symbols: [struct ejdb, METADB_ID, NUMRECSDB_ID, KEY_PREFIX_COLLMETA, ENSURE_OPEN]
  - path: src/ejdb2.h.in
    symbols: [ejdb_opts, ejdb_http, ejdb_open, no_wal, document_buffer_sz]
  - path: src/jbs/jbs.c
    symbols: [no_wal, file_lock_fail_fast, ejdb_close]
  - path: src/tests/ejdb_test5.c
    symbols: [get_ejdb, IWKV_NO_TRIM_ON_CLOSE]
  - path: src/jql/jql.c
    symbols: [jql_init]
---

# 单文件嵌入式引擎与 ejdb_open 生命周期

## 先讲个场景

你在写一个桌面端笔记应用。数据是 JSON 文档：一条笔记有标题、正文、几个标签、一个创建时间。用户可能只有三百条笔记，也可能有三百万条。你想要的存储形态非常朴素——**用户点"新建笔记库"的时候，弹一个文件另存为对话框，用户选一个路径，之后所有数据都长在那个文件里**。拷给别人只要拷这一个文件，备份只要复制一次，删库只要删文件。

这个需求一句话就能说完，但它把一堆选择提前钉死了。你没法让用户去理解"我们的数据目录下有 data 子目录、index 子目录、wal 子目录、还有一个 manifest"；你也没法在用户双击打开某个 `.db` 之后，再问一句"顺便帮我起一个后台服务进程"。你只有一个路径，一次调用，一个句柄，用完之后一个关闭。

同时你还有第二个身份。同一套引擎你还要能做成一个常驻服务：监听 9191 端口，收 HTTP 请求，把 JSON 文档读出来写回去。这时候它是"服务器进程"，不是"嵌入在别人进程里的一段库代码"。这两种身份对持久性的要求不一样——嵌入式的调用方期望"我 `put` 返回了，数据就在盘上"；常驻服务期望"我扛得住重启，但别为了每一条写都去 fsync 拖死吞吐"。同一份代码要同时满足两边。

ejdb 的答案是：**把整个数据库压进一个文件，用一个 `struct ejdb *` 句柄代表"一次打开"，然后让所有东西——元数据、集合、索引、WAL——都挂在这一个句柄和这一个文件下面**。`ejdb_open` 就是那个唯一的入口：传进去一个 `struct ejdb_opts`，里面最要紧的只有 `kv.path` 一个字段；传出来一个句柄。中间发生的事按固定顺序排好，任何一步失败都走同一个清理出口。

这一页要讲的就是这几十行：`ejdb_open` 怎样补齐默认值、怎样把调用方栈上的选项复制成自己的、怎样把 `no_wal` 翻译成 iwkv 认识的开关、怎样打开文件、怎样扫出文件里已有的集合、以及失败时凭什么能保证不留下半初始化的句柄。看懂之后你会明白两件事：为什么"一个文件装多个集合"不靠目录分区而靠库号，以及为什么 `open` 这个布尔标志必须最后才置真。

## 一句话职责

`ejdb_open` 校验 `opts->kv.path` 非空之后，把调用方的 `struct ejdb_opts` 整体复制进堆上的句柄、补齐 `sort_buffer_sz` 与 `document_buffer_sz` 的默认值与下限、初始化句柄级读写锁与集合哈希表，把 `no_wal` 取反成 `kvopts.wal.enabled` 并挂上 WAL 锁拦截器，然后 `iwkv_open` 打开那一个文件，再由 `_jb_db_meta_load` 扫描 metadb 把已有集合逐个装回内存，**全部成功之后**才把 `db->open` 置真、把句柄交给调用方；任一步失败都跳到同一个 `finish` 标签由 `_jb_db_release` 整体释放。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一类真实的集成事故。

1. **部署形态的最小化**。嵌入式数据库最大的卖点不是快，是"没有运维"。一个文件意味着：权限模型是一个文件的权限、备份是一次文件复制、迁移是一次文件拷贝、卸载是删一个文件。ejdb 把这个承诺做到了字面意义上——`struct ejdb` 里没有一个指向目录的字段，只有 `struct iwkv *iwkv` 这个"整个文件"的句柄。所有集合、所有索引都在这一个文件内部的逻辑库里，靠库号区分，不靠路径区分。
2. **同一套代码服务两种部署**。嵌入式调用与常驻服务调用的都是 `ejdb_open`，差别只在 `struct ejdb_opts` 里填了哪些字段：嵌入式只填 `kv.path`，常驻服务再加 `http.enabled`、`http.port`、`http.access_token`。这让"先在应用里内嵌试一下，再拿同一份数据起个服务给别人连"变成改几行初始化代码，而不是换一个存储引擎。
3. **打开失败必须是全有或全无**。打开过程要申请十几样资源：句柄本身、两个 strdup 出来的字符串、一把读写锁、一个哈希表、iwkv 的句柄、metadb 与 nrecdb 两个库句柄、每个集合的 `jbcoll` 与它的读写锁、每个索引的 `jbidx`。这些资源的所有者是层层嵌套的，中途失败若留下半个句柄，调用方拿到一个"看起来能打开、实际一用就崩"的东西，比拿到错误码糟得多。所以这里只有一个出口。

### 它不解决什么

四条边界，都很容易被误解成"应该由 open 负责"。

- **不负责创建集合**。`ejdb_open` 只把文件里**已经存在**的集合装回内存；一个全新的空文件打开后 `mcolls` 就是一张空表。集合是在第一次写入某个名字时才被懒创建的，那条路径在 `_jb_coll_acquire_keeplock2` 里，不在 open 里。所以"open 成功"不代表"我的集合准备好了"。
- **不保证跨进程并发打开**。一个文件同一时刻只能被一个进程打开，第二个进程的 `ejdb_open` 会阻塞在文件锁上（除非 `kv.file_lock_fail_fast` 置真，那它会直接返回一个 errno 类错误）。这不是 open 能绕过的限制，是 iwkv 的文件锁语义。同进程内的多线程则是允许的，靠句柄级和集合级两层读写锁串行化。
- **不做数据修复**。如果文件头损坏、格式版本不认识，open 直接把 iwkv 的错误码返回。ejdb 没有"打开时自动重建"的逻辑，也不尝试猜。
- **不校验 buffer 大小是否合理**。它只做"零则补默认、小于下限则抬到下限"两件事，不检查你填了一个 4GB 的 `sort_buffer_sz` 会不会把内存吃光——那是调用方的账。

### 上下游是谁

- **上游**：应用直接调 `ejdb_open`；`jbs` 这个命令行服务也调它，只是在调之前先把 `no_wal` 设成真、把 `http.enabled` 设成真。
- **下游**：`iwkv_open` 是真正碰文件的那一层，它拿到的是从 `db->opts.kv` 复制出来又被改写过的一份 `struct iwkv_opts`；`_jb_db_meta_load` 在它上面读 metadb 与 nrecdb 两个保留库。
- **邻居**：`ejdb_init` 负责一次性注册错误码命名空间，`ejdb_open` 第一行就调它；`ejdb_close` 是 open 的镜像，负责把 `open` 标志翻回假并走同一个释放函数。

<figure class="wiki-viz" data-viz="ejdb-open-layers" data-kind="arch-layers" data-title="应用、ejdb 句柄、iwkv 与集合库的四层依赖：谁持有谁、哪层不许反向依赖"></figure>

## 数据结构长什么样

### 句柄结构 struct ejdb

`struct ejdb` 只有九个字段，声明在 `src/ejdb2_internal.h` 里，是整个引擎的所有权中心：

```c
struct ejdb {
  struct iwkv *iwkv;      // 整个单文件存储的句柄
  struct iwdb *metadb;    // 保留库 1：集合与索引的元数据
  struct iwdb *nrecdb;    // 保留库 2：每个库的记录计数
#ifdef JB_HTTP
  struct jbr *jbr;        // 内嵌 HTTP/WebSocket 服务句柄
#endif
  struct iwhmap   *mcolls;  // 集合名 -> struct jbcoll*
  iwkv_openflags   oflags;  // 打开标志的快照，只读用途
  pthread_rwlock_t rwl;     // 句柄级读写锁
  struct ejdb_opts opts;    // 选项的私有副本
  volatile bool    open;    // 是否已成功打开
};
```

字段顺序不是随手排的，它读起来就是一句所有权声明：先是我打开的那个文件（`iwkv`），再是我在里面固定要用的两个保留库，然后是可选的服务句柄，接着是我在内存里维护的集合表，最后才是标志与选项。`mcolls` 是一个字符串键的哈希表，值是指针，销毁时调 `_mcolls_map_entry_free` 逐个释放集合。

`oflags` 这个字段值得单独说：它不是"我想用什么标志打开"，而是"我实际用什么标志打开了"。它在 `iwkv_open` 返回**之后**才从 `kvopts.oflags` 复制过来，之后全库只读。`ejdb_remove_collection`、`ejdb_rename_collection` 这类写操作进来第一件事就是查它有没有 `IWKV_RDONLY` 位，有就直接返回 `IW_ERROR_READONLY`，连锁都不拿。

`open` 是 `volatile bool`，用 `__sync_bool_compare_and_swap` 原子地翻。`ENSURE_OPEN` 宏在每个 API 入口检查它，没打开就记一条日志并返回 `IW_ERROR_INVALID_STATE`。

### 集合结构 jbcoll 与索引链

集合是懒创建的，但它的结构在打开时就已经被完整地描述了：

```c
typedef struct jbcoll {
  uint32_t      dbid;   // IWKV 里的逻辑库号，打开时从元数据读出
  const char   *name;   // 指向 meta 文档内存，不单独分配
  struct iwdb  *cdb;    // 文档本身所在的库
  struct ejdb  *db;     // 反向指回主句柄
  struct jbl   *meta;   // 元数据 JSON 文档，name 就挂在它里面
  struct jbidx *idx;    // 索引单链表头
  int64_t       rnum;   // 记录数，打开时从 nrecdb 读出
  pthread_rwlock_t rwl; // 集合级读写锁
  int64_t       id_seq; // 当前最大文档 id，打开时由 cdb 首个键得出
} *JBCOLL;
```

三个要点。

第一，`name` 不拥有内存。`_jb_coll_load_meta_lr` 里那句 `jbl_object_get_str(jbm, "name", &jbc->name)` 拿到的指针直接指进 `jbc->meta` 这份 binn 文档的缓冲区。所以**谁销毁 meta，谁就顺带销毁了 name**，两者不能分开释放。这也是改集合名那套代码要先 `iwhmap_rename` 再 `jbl_destroy(&jbc->meta)` 的原因。

第二，`dbid` 是集合在这一个文件里的身份，`name` 只是它的别名。文件里所有集合的文档都放在各自 `dbid` 对应的逻辑库里，元数据键写成 `c.<dbid>`。所以"一个文件装多个集合"不是靠目录，是靠库号。

第三，索引是单链表，`idx->next` 串起来，每个 `struct jbidx` 自己也有一个 `dbid` 和一个独立的库句柄 `idb`。索引元数据键写成 `i.<coldbid>.<idxdbid>`，两级库号都在键里。

### ejdb_opts 的分段

`struct ejdb_opts` 在公开头 `src/ejdb2.h.in` 里，只有五个字段，但它们是两段完全不同性质的东西拼在一起的：

```c
typedef struct ejdb_opts {
  struct iwkv_opts kv;         // 原样传给 iwkv，含 path / oflags / wal 子结构
  struct ejdb_http http;       // 内嵌服务段，默认关闭
  bool     no_wal;             // 取反后覆盖 kv.wal.enabled
  uint32_t sort_buffer_sz;     // 排序缓冲上限，溢出落临时文件
  uint32_t document_buffer_sz; // 查询期文档缓冲初始大小
} EJDB_OPTS;
```

`kv` 这一整段是"透传"的：`memcpy(&kvopts, &db->opts.kv, sizeof(db->opts.kv))` 之后立即被改两个地方——`kvopts.wal.enabled = !db->opts.no_wal` 和两个拦截器字段。除此之外 iwkv 看到的就是调用方填的那份。`http` 段是 ejdb 自己的，iwkv 不认识。后三个字段也是 ejdb 自己的，全部带默认值与下限。

这两个 buffer 字段的宽度是 `uint32_t`，上限约 4GB。默认值与下限都硬编码在 `ejdb_open` 里，不从配置文件读。

### 两个保留库号与两个键前缀

文件内部的库号空间里，1 和 2 被永久占用：

```c
#define METADB_ID           1
#define NUMRECSDB_ID        2
#define KEY_PREFIX_COLLMETA "c."   // 完整键形如 c.<coldbid>
#define KEY_PREFIX_IDXMETA  "i."   // 完整键形如 i.<coldbid>.<idxdbid>
```

`METADB_ID` 用默认标志打开，因为它的键是变长字符串。`NUMRECSDB_ID` 用 `IWDB_VNUM64_KEYS` 打开，因为它的键是定长 64 位整数（网络序的 dbid），值是一个 `IWKV_VAL_INCREMENT` 语义的增量。一个按名字找，一个按库号找，两套寻址方式不能混。

键前缀是给游标扫描用的：打开时在 metadb 上从头扫一遍，只认 `c.` 开头的键，遇到别的（比如 `i.` 开头的索引元数据）就把值释放掉跳过。这样"集合"与"索引"两类元数据共享一个库，靠前缀分开，不需要两个库。

<figure class="wiki-viz" data-viz="ejdb-opts-layout" data-kind="struct-layout" data-title="ejdb_opts 里 kv、http 与两个 buffer 字段的排布，以及 no_wal 覆盖 wal.enabled 的位置"></figure>

## 怎么实现的

### 第零步：ejdb_init 只做一次

`ejdb_open` 的第一行不是校验参数，是 `iwrc rc = ejdb_init(); RCRET(rc);`。这个函数的实现是一个原子的一次性开关：

```c
iwrc ejdb_init() {
  static volatile int jb_initialized = 0;
  if (!__sync_bool_compare_and_swap(&jb_initialized, 0, 1)) {
    return 0;  // initialized already
  }
  iwrc rc = iw_init();
  RCRET(rc);
  rc = jbl_init();
  RCRET(rc);
  rc = jql_init();
  RCRET(rc);
#ifdef JB_HTTP
  rc = jbr_init();
  RCRET(rc);
#endif
  return iwlog_register_ecodefn(_ejdb_ecodefn);
}
```

它做四件事：初始化 iowow 底层、初始化 JSON 文档层、初始化 JQL 查询层（`jql_init` 只注册自己的错误码命名空间）、如果编译进了 HTTP 就初始化服务层，最后把 ejdb 自己的错误码表挂到日志系统上。这些全是进程级的全局状态，做两次会重复注册。

注意那个 CAS 的写法：抢占成功的那个线程才继续往下走，抢不到的立刻返回 0。**但这里有一个真实存在的竞态**——第二个线程返回 0 时，第一个线程可能还没把四步初始化做完。所以严格来说"并发首次调用 `ejdb_init`"是不安全的，正确用法是在进程启动的单线程阶段先显式调一次（README 的 Lifecycle 一节正是这么要求的："Once per process, before any other call"）。`ejdb_open` 里那次调用是给"忘了调"的人兜底的便捷，不是并发安全的保证。

`ejdb_init` 失败时 `RCRET` 直接把错误抛出去，此时还没分配任何资源，`*ejdbp` 保持函数入口写的那个 0。

### 第一步：参数校验只认一个路径

```c
*ejdbp = 0;
int rci;
...
if (!_opts || !_opts->kv.path || !ejdbp) {
  return IW_ERROR_INVALID_ARGS;
}
```

三件事同时在一行里：选项结构不能为空、`kv.path` 不能为空、输出指针不能为空。这里唯一"必需"的配置就是路径——这也是"单文件"这个卖点在 API 层面的体现：除了一个文件路径，别的一切都有默认值。

`*ejdbp = 0` 写在函数第一行，在 `ejdb_init` 之前。这个顺序有讲究：如果 `ejdb_init` 失败提前返回，调用方的句柄变量已经被写成 0，不会拿到上一次的野值。**"失败时输出参数必须是可判定的空值"这条纪律，代价是每个 `return` 之前都不能忘**；这里的做法是把它放在最前面，后面所有分支就都覆盖到了。

注意校验是在 `ejdb_init` **之后**做的。也就是说即使参数非法，进程级的初始化也已经发生过了。这不算浪费——`ejdb_init` 本来就是迟早要做的。

### 第二步：calloc 出来的句柄与 memcpy 进来的选项

```c
struct ejdb *db = calloc(1, sizeof(*db));
if (!db) {
  return iwrc_set_errno(IW_ERROR_ALLOC, errno);
}
memcpy(&db->opts, _opts, sizeof(db->opts));
```

`calloc` 而不是 `malloc`：九个字段全部先归零，`iwkv`、`metadb`、`nrecdb`、`jbr`、`mcolls` 都是空指针，`open` 是假。这让后面的失败路径可以放心地按"有就释放"处理，不需要额外的"是否初始化过"标志。释放函数 `_jb_db_release` 里那几个 `if (db->mcolls)`、`if (db->iwkv)` 判断，靠的就是这里清零这个前提。

`memcpy` 而不是持有指针：调用方的 `struct ejdb_opts` 通常就声明在 `main` 的栈上（所有 example 和测试都是这么写的），函数返回后它可能立刻失效。所以 open 必须拿走一份完整副本。这也解释了为什么公开头里明确写着"opts 可以栈分配、`ejdb_open` 之后即可释放"。

有一个直接后果容易被忽略：**改调用方那份 opts 不会影响已打开的库**。你打开之后再改 `opts.kv.wal.savepoint_timeout_sec`，句柄里那份纹丝不动。选项是快照语义，不是引用语义。

### 第三步：两个 buffer 的默认值与下限

```c
if (!db->opts.sort_buffer_sz) {
  db->opts.sort_buffer_sz = 16 * 1024 * 1024;
}
if (db->opts.sort_buffer_sz < 1024 * 1024) {
  db->opts.sort_buffer_sz = 1024 * 1024;
}
if (!db->opts.document_buffer_sz) {
  db->opts.document_buffer_sz = 64 * 1024;
}
if (db->opts.document_buffer_sz < 16 * 1024) {
  db->opts.document_buffer_sz = 16 * 1024;
}
```

四行判断，两条规则，各作用于一个字段：**零表示"我没意见，用默认值"，非零但太小表示"我要小的，但不许小到没法用"**。

`sort_buffer_sz` 默认 16MB、下限 1MB。它是排序阶段的内存上限，超过就落一个临时文件做外部排序。这个值小一点不会错，只会慢——外部排序要写盘再读回来。默认给 16MB 是因为典型数据集能全部装下，一次排序不用碰磁盘。

`document_buffer_sz` 默认 64KB、下限 16KB。它是查询期装单个文档的缓冲初始大小。注释里写的是"Preferable average size of document"——填你的平均文档大小最合适，填小了会反复扩容，填大了浪费每个查询上下文一份。

两个下限都不是为了正确性，是为了防止"填了 1 字节"这种把性能砸穿地心的配置。注意判断顺序：先判零再判下限，所以填 0（未初始化结构体的默认值）走默认值，不会先被下限抬成 1MB。

### 第四步：strdup 的两个字符串与它们的释放点

`struct ejdb_http` 里有两个 `const char *`：监听地址 `bind` 和访问令牌 `access_token`。这两个都来自调用方，都要复制：

```c
struct ejdb_http *http = &db->opts.http;
if (http->bind) {
  http->bind = strdup(http->bind);
  if (!http->bind) {
    free(db);
    return iwrc_set_errno(IW_ERROR_ALLOC, errno);
  }
}
if (http->access_token) {
  http->access_token = strdup(http->access_token);
  if (!http->access_token) {
    free((void*) http->bind), free(db);
    return iwrc_set_errno(IW_ERROR_ALLOC, errno);
  }
  http->access_token_len = strlen(http->access_token);
}
```

注意 `access_token_len` 是**在这里**算出来的，不是调用方填的。调用方只管给字符串，长度由 open 保证一致。jbs 里那个手动 `env.opts.http.access_token_len = strlen(...)` 是冗余但无害的，因为 open 会重算。

两条失败路径的清理不对称：第一个失败只 `free(db)`，第二个失败要 `free(bind)` 再 `free(db)`。这两处**没有**走 `finish` 标签，因为此时读写锁和 iwkv 都还没建，`_jb_db_release` 里的 `pthread_rwlock_destroy` 会对一把未初始化的锁动手——那是未定义行为。所以这里只能手写释放。**这是整个函数里唯一两处不走统一出口的地方**，代价是重复，收益是不在未初始化对象上调用析构。

这两个字符串的最终归宿在 `_jb_db_release` 里：`free((void*) http->bind)` 与 `free((void*) http->access_token)`，都在 `free(db)` 之前。

### 第五步：句柄级读写锁与 PREFER_READER

```c
pthread_rwlockattr_t attr;
pthread_rwlockattr_init(&attr);
#if defined __linux__ && (defined __USE_UNIX98 || defined __USE_XOPEN2K)
pthread_rwlockattr_setkind_np(&attr, PTHREAD_RWLOCK_PREFER_READER_NP);
#endif
rci = pthread_rwlock_init(&db->rwl, &attr);
pthread_rwlockattr_destroy(&attr);
if (rci) {
  rc = iwrc_set_errno(IW_ERROR_THREADING_ERRNO, rci);
  free((void*) http->bind), free((void*) http->access_token), free(db);
  return rc;
}
```

Linux 上显式设了 reader 优先。默认的 `PTHREAD_RWLOCK_PREFER_WRITER_NONRECURSIVE_NP` 会让读者在写者等待时排队，一个高频写的负载下读请求会被饿着；reader 优先反过来，写者可能被饿。这个库里读远多于写（查询是主场景），所以选 reader 优先。

失败路径同样手写释放，而且是三个 `free` 连发——和上一步一样的原因，`_jb_db_release` 这时还不能用（`iwkv` 是空的，它自己会判，但 `pthread_rwlock_destroy` 不判）。

这把锁的粒度是**句柄级**，保护的是 `mcolls` 这张表本身。真正操作某个集合要再拿集合自己的锁，那就是 `API_COLL_UNLOCK` 里先解集合锁再解句柄锁的两级结构。

### 第六步：mcolls 哈希表与它的 entry free 回调

```c
RCB(finish, db->mcolls = iwhmap_create_str(_mcolls_map_entry_free));
```

`iwhmap_create_str` 建一张字符串键的哈希表，第二个参数是"销毁时怎么释放值"的回调。`_mcolls_map_entry_free` 只有一行有效代码：

```c
static void _mcolls_map_entry_free(void *key, void *val) {
  if (val) {
    _jb_coll_release(val);
  }
}
```

它把每个集合的释放工作委托给 `_jb_coll_release`：销毁 meta 文档、沿 `idx->next` 链逐个 `_jb_idx_release`、销毁集合锁、释放 `jbcoll` 本身。**这条链是"关闭数据库时不漏一个集合"的全部实现**——`_jb_db_release` 只需要 `iwhmap_destroy(db->mcolls)` 一句，所有集合跟着表一起走。

`RCB` 宏的语义是"如果赋值表达式返回空，置 `IW_ERROR_ALLOC` 并跳到 `finish`"。此时 `iwkv` 还是空、读写锁已建好，`_jb_db_release` 能正确处理：`mcolls` 为空跳过、`iwkv` 为空跳过、`rwl` 已建好正常销毁。**从这里开始，所有失败路径都能走统一出口**，前面那三段手写 `free` 是仅有的例外。

### 第七步：kvopts 的改写：wal.enabled 与拦截器

```c
struct iwkv_opts kvopts;
memcpy(&kvopts, &db->opts.kv, sizeof(db->opts.kv));
kvopts.wal.enabled = !db->opts.no_wal;
kvopts.wal.wal_lock_interceptor = _jb_wal_lock_interceptor;
kvopts.wal.wal_lock_interceptor_opaque = db;
```

这三行是 ejdb 与 iwkv 之间唯一的"翻译层"。

第一行是一次完整复制——**用局部变量而不是直接改 `db->opts.kv`**，因为 `db->opts` 是"调用方要的"，`kvopts` 是"实际传给 iwkv 的"，两者要能分开看。复制之后 `db->opts.kv.wal.enabled` 保持原样，iwkv 拿到的是被改写过的那份。

第二行是语义取反：公开选项是"不要 WAL"（`no_wal`，默认假），iwkv 的选项是"要 WAL"（`wal.enabled`，默认真）。为什么要反着命名？因为 `no_wal` 的默认值必须让零初始化的结构体得到"安全"的行为——一个用 `memset` 清零或漏填字段的调用方，应该得到有 WAL 的、崩溃安全的库，而不是一个关掉了 WAL 的库。**默认值的安全方向决定了布尔量的极性**，这是这一行存在的全部理由。

第三、四行挂上 WAL 锁拦截器：

```c
static iwrc _jb_wal_lock_interceptor(bool before, void *op) {
  int rci;
  iwrc rc = 0;
  struct ejdb *db = op;
  assert(db);
  if (before) {
    API_WLOCK2(db, rci);
  } else {
    API_UNLOCK(db, rci, rc);
  }
  return rc;
}
```

iwkv 在做 WAL 检查点的时候会回调它，让上层在检查点前后各拿一次句柄写锁。`opaque` 就是 `db` 本身，所以拦截器不需要额外的上下文结构。为什么要这么做：检查点会移动文件里的数据，此时任何持有集合锁正在读写文档的线程都可能看到不一致的状态，所以要在检查点窗口内把整个句柄的写锁拿住，把所有读写挡在外面。注意这里用的是 `API_WLOCK2`（不带 `ENSURE_OPEN` 检查的版本）——检查点可能发生在关闭过程的尾声，那时 `open` 已经是假了，用带检查的宏会被误判成错误。

### 第八步：iwkv_open 真正打开那个文件

```c
RCC(rc, finish, iwkv_open(&kvopts, &db->iwkv));
```

这是整个函数里唯一真正碰磁盘文件的一行。它之前的所有步骤都是内存操作，它之后的所有步骤都建立在"文件的句柄已经有效"这个前提上。

`RCC` 宏把 `iwkv_open` 的返回值赋给 `rc` 并在非零时跳到 `finish`。此时 `db->iwkv` 可能是空，也可能被 iwkv 填成一个部分初始化的句柄——不管哪种，`_jb_db_release` 里那句 `if (db->iwkv) { IWRC(iwkv_close(&db->iwkv), rc); }` 都能安全处理，`IWRC` 宏的语义是"执行表达式，保留第一个错误，其余只记日志"。

打开失败的原因在这一层之外是看不到的：文件被另一个进程锁着（阻塞或按 `file_lock_fail_fast` 直接失败）、路径所在目录不存在、权限不够、文件头损坏、格式版本不认识。ejdb 不解释这些，原样返回 iwkv 的错误码。

### 第九步：oflags 快照之后才敢读元数据

```c
db->oflags = kvopts.oflags;
RCC(rc, finish, _jb_db_meta_load(db));
```

这个顺序是刻意的：**先快照标志，再读元数据**。

原因很实在：`_jb_db_meta_load` 会 `iwkv_db` 打开两个保留库，如果底层是只读打开，`iwkv_db` 依然能成功（库已存在），后面的失败判断要靠 `oflags`。更关键的是这个字段是"这次打开到底带了哪些位"的唯一记录——`kvopts` 是个栈上局部变量，函数返回就没了；`db->opts.kv.oflags` 是调用方要的那份，可能与实际生效的不完全一样（比如 iwkv 内部可能会补位）。所以要在 `iwkv_open` 之后立刻从**实际传给 iwkv 的那份**复制出来。

`IWKV_RDONLY`、`IWKV_TRUNC`、`IWKV_NO_TRIM_ON_CLOSE` 这三个位后续都被读过：前者决定写操作是否直接拒绝，后两者只影响 iwkv 的行为，ejdb 不关心，但因为一起快照了所以顺带也在。

### 第十步：_jb_db_meta_load 扫 metadb

这是打开路径里最长的一段：

```c
static iwrc _jb_db_meta_load(struct ejdb *db) {
  iwrc rc = 0;
  if (!db->metadb) {
    rc = iwkv_db(db->iwkv, METADB_ID, 0, &db->metadb);
    RCRET(rc);
  }
  if (!db->nrecdb) {
    rc = iwkv_db(db->iwkv, NUMRECSDB_ID, IWDB_VNUM64_KEYS, &db->nrecdb);
    RCRET(rc);
  }
  ...
}
```

两个保留库都用 `iwkv_db` 按**库号**取句柄，而不是 `iwkv_new_db` 分配新号——1 和 2 是写死的常量，不需要名字。`iwkv_db` 的语义是"取这个库号的句柄，没有就建"：上游实现里查 `iwkv->dbs` 命中就返回、未命中就调 `_db_create_lw` 按给定号新建。这正是"全新的空文件第一次 `ejdb_open` 也能成功"的前提。`if (!db->metadb)` 那两个判空则是为了重复调用时不会二次打开。

一条只在这种写死库号的设计里才出现的边界：**只读打开时 `iwkv_db` 遇到不存在的库会直接失败**。上游那一段在新建之前先查 `if (iwkv->oflags & IWKV_RDONLY) return IW_ERROR_READONLY;`，因为它没法在只读文件上凭空造一个库。所以"用一个只读选项打开一个从未写过的空文件"必然失败，而不是拿到一个空数据库——`_jb_db_meta_load` 这一步就是失败点。

顺带对照一下：集合的库号走的是另一条路。`_jb_coll_acquire_keeplock2` 懒创建集合时调 `iwkv_new_db`，而 `iwkv_new_db` 的实现是遍历 `iwkv->dbs` 取当前最大库号再加一。所以集合库号是**顺序分配、不复用**的：删掉一个集合再新建，新集合会拿到一个更大的号，而不是补上空洞。

注意两者用的标志不同：`metadb` 传 0，因为它的键是变长字符串（`c.<dbid>`、`i.<coldbid>.<idxdbid>`）；`nrecdb` 传 `IWDB_VNUM64_KEYS`，因为它的键是定长 64 位整数（网络序的 dbid）。一个按名字排序、一个按数值排序，两套寻址方式不能混用。

然后是游标扫描：

```c
rc = iwkv_cursor_open(db->metadb, &cur, IWKV_CURSOR_BEFORE_FIRST, 0);
RCRET(rc);
while (!(rc = iwkv_cursor_to(cur, IWKV_CURSOR_NEXT))) {
  struct iwkv_val key, val;
  RCC(rc, finish, iwkv_cursor_get(cur, &key, &val));
  if (!strncmp(key.data, KEY_PREFIX_COLLMETA, sizeof(KEY_PREFIX_COLLMETA) - 1)) {
    struct jbcoll *jbc = calloc(1, sizeof(*jbc));
    ...
    jbc->db = db;
    rc = _jb_coll_init(jbc, &val);
    iwkv_val_dispose(&val);
    if (rc) { _jb_coll_release(jbc); iwkv_val_dispose(&key); goto finish; }
  } else {
    iwkv_val_dispose(&val);
  }
  iwkv_val_dispose(&key);
}
if (rc == IWKV_ERROR_NOTFOUND) {
  rc = 0;
}
```

四个细节值得看。

**第一，`BEFORE_FIRST` 加循环 `NEXT` 而不是 `FIRST` 加 `do-while`**。前者的写法让"空库"这个情况自然落到 `iwkv_cursor_to` 返回 `NOTFOUND`，循环体一次都不进，最后那个 `if` 把 `NOTFOUND` 归一成 0。如果用 `do-while`，第一次 `to` 失败时循环体还没进，逻辑会更绕。

**第二，`sizeof(KEY_PREFIX_COLLMETA) - 1`**。宏是 `"c."`，长度 2，减 1 得到不含终止符的长度。`strncmp` 比 2 个字节，所以键 `"c.7"` 命中、键 `"i.7.3"` 不命中。这就是"一个 metadb 里混着两类元数据"的分拣规则。

**第三，非 `c.` 前缀的值也要 `iwkv_val_dispose(&val)`**。游标给你的 `key` 与 `val` 都是需要显式释放的（可能是从页缓存里拷出来的副本），漏一个就是一次泄漏。代码里四个 `iwkv_val_dispose` 调用点分别对应：命中且成功（val 在 `_jb_coll_init` 之后）、命中但失败（val 同样已释，额外补 key）、未命中（只有 val）、以及每轮末尾的 key。

**第四，`_jb_coll_release(jbc)` 而不是直接 `free(jbc)`**。`_jb_coll_init` 内部会初始化集合锁、创建 meta 文档、装载索引链，任何一步失败都可能在 `jbc` 里留下东西。走 `_jb_coll_release` 才能保证锁被销毁、已经建好的索引节点被释放。

### 第十一步：单个集合的初始化链

`_jb_coll_init` 是"把一个集合从元数据字节变成可用对象"的完整流程：

```c
pthread_rwlock_init(&jbc->rwl, &attr);
if (meta) {
  rc = jbl_create_from_buf(&jbc->meta, meta->data, meta->size, false);
  RCRET(rc);
}
if (!jbc->meta) {
  iwlog_error("Collection %s seems to be initialized", jbc->name);
  return IW_ERROR_INVALID_STATE;
}
rc = _jb_coll_load_meta_lr(jbc);
RCRET(rc);
rc = iwhmap_put(jbc->db->mcolls, (void*) jbc->name, jbc);
RCRET(rc);
```

先建锁，再把元数据字节包成 binn 文档，再装载元数据字段，最后才挂进哈希表。

**锁必须最先建**，因为后面任何一步失败都会走 `_jb_coll_release`，而那个函数无条件 `pthread_rwlock_destroy(&jbc->rwl)`。同理，`_jb_coll_release` 里还有一句 `if (jbc->meta) jbl_destroy(&jbc->meta)`，所以 meta 字段也必须在失败之前先归零（`calloc` 保证了这点）。

这个函数有**两种调用形态**，别看漏：从 `_jb_db_meta_load` 进来时传的是游标给的 `&val`，由它负责创建 meta 文档；从 `_jb_coll_acquire_keeplock2` 的懒创建路径进来时传的是 0，因为那条路径已经先`jbc->meta = meta` 把文档建好了。所以那句 `if (jbc->meta)` 的兜底分支实际上只在"两种形态都没给 meta"这种不该发生的组合下才会命中，它的日志文案（"Collection %s seems to be initialized"）也就是为这种内部误用准备的。

**"最后才挂进哈希表"这个顺序是关键**：`iwhmap_put` 是唯一让这个集合对其它线程可见的动作。挂进去之前的任何失败都不会在 `mcolls` 里留下一个半初始化的条目，也就不会出现"另一个线程拿到一个没有 cdb 的集合"。

`_jb_coll_load_meta_lr` 接着做五件事：从 `"name"` 拿名字指针、从 `"id"` 拿 dbid（校验范围 1 到 `UINT32_MAX`）、用 dbid 打开文档库 `cdb`（`IWDB_VNUM64_KEYS`，因为文档 id 是整数）、从 nrecdb 拿记录数、装载索引链、最后用 `cdb` 的游标拿第一个键作为 `id_seq`。

```c
rc = iwkv_cursor_open(jbc->cdb, &cur, IWKV_CURSOR_BEFORE_FIRST, 0);
RCRET(rc);
rc = iwkv_cursor_to(cur, IWKV_CURSOR_NEXT);
if (rc) {
  if (rc == IWKV_ERROR_NOTFOUND) { rc = 0; }
} else {
  iwkv_cursor_copy_key(cur, &jbc->id_seq, sizeof(jbc->id_seq), &sz, 0);
}
```

`IWDB_VNUM64_KEYS` 的键是 64 位整数，用 iowow 的变长数值编码存。游标以 `BEFORE_FIRST` 打开、向后走一步，读到的**那一个键**就直接写进 `id_seq`——打开一个集合只看一个键，一条文档都不遍历。

这个"一步到位"的写法依赖一个强前提：**数字库的键是按数值降序排的，所以游标第一步就是最大的 id**。这个前提由 iowow 的比较函数直接给出：`_cmp_keys_prefix` 在 `IWDB_VNUM64_KEYS` 分支里解出两个整数后返回 `n1 > n2 ? -1 : n1 < n2 ? 1 : 0`，也就是"数值大的排在前面"。

它还被下游反向约束住：`_jb_put_new_lw` 分配新 id 的方式是 `int64_t oid = jbc->id_seq + 1`，如果打开时读到的不是最大值，重启之后第一次 `ejdb_put_new` 就会生成一个已存在的 id 并覆盖掉那条文档。**所以"打开时读首键"和"分配时加一"是同一个不变量的两端**，改任何一端都会让重启后的 id 分配出错。

顺带一个容易看漏的地方：`_jb_coll_load_indexes_lr` 的游标用法和 metadb 全扫不同。它先用 `IWKV_CURSOR_GE` 定位到 `i.<coldbid>.` 这个前缀，然后在循环里**只处理前缀匹配的键，不匹配的键释放掉继续走**，一直走到游标返回 `NOTFOUND` 才停：

```c
int sz = snprintf(buf, sizeof(buf), KEY_PREFIX_IDXMETA "%u.", jbc->dbid);
rc = iwkv_cursor_open(jbc->db->metadb, &cur, IWKV_CURSOR_GE, &kval);
do {
  iwkv_cursor_key(cur, &key);
  if ((key.size > sz) && !strncmp(buf, key.data, sz)) {
    iwkv_cursor_val(cur, &val);
    rc = _jb_coll_load_index_lr(jbc, &val);
    ...
  } else {
    iwkv_val_dispose(&key);
  }
} while (!(rc = iwkv_cursor_to(cur, IWKV_CURSOR_PREV)));
```

它**不是"扫到前缀不匹配就停"，而是靠前缀过滤 + 走到尽头痛**。`GE` 起点是为了跳到 `c.` 开头的集合元数据之后，省掉一段无用遍历；循环体内每一轮都重新比对前缀，不匹配就释放掉继续走，直到 `iwkv_cursor_to` 返回 `NOTFOUND`。索引数量通常远小于集合数量，所以这个笨办法的代价可以接受。

这里有个绝对不能照字面推理的地方：**iwkv 的排序不是朴素的字节序**。`_cmp_keys_prefix` 在 `IWDB_VNUM64_KEYS` 分支里返回 `n1 > n2 ? -1 : n1 < n2 ? 1 : 0`，也就是数值大的判为更小——这些比较函数的符号约定是 iwkv 自己的内部约定，和"升序/降序"这种直觉词对不上。所以读这段代码时，"GE 之后用 PREV"到底覆盖哪些键，只能信它自己的测试，不能靠对 `GE`/`PREV` 的字面理解倒推。本文只陈述能直接看到的三件事：起点用 `GE`、循环体逐轮比对前缀、退出条件是 `NOTFOUND`。

### 第十二步：http 段与 blocking 的两段式启动

`_jb_db_meta_load` 返回之后，如果 `http.enabled` 为真，先补一个 `max_body_size`：

```c
if (db->opts.http.enabled) {
  if (!db->opts.http.max_body_size) {
    db->opts.http.max_body_size = 64UL * 1024 * 1024;
  } else if (db->opts.http.max_body_size < 512UL * 1024) {
    db->opts.http.max_body_size = 512UL * 1024;
  }
}
```

规则和两个 buffer 完全同构：零补默认 64MB、小于 512KB 抬到 512KB。但**它只在 http 开启时才补**，与前面两个字段无条件补不同——那两个是查询期总要用的，这个只有起服务时才用得上。

然后服务的启动被拆成了两段，中间隔着 `finish`：

```c
#ifdef JB_HTTP
  if (db->opts.http.enabled && !db->opts.http.blocking) {
    RCC(rc, finish, jbr_start(db, &db->opts, &db->jbr));
  }
#endif

finish:
  if (rc) {
    _jb_db_release(&db);
  } else {
    db->open = true;
    *ejdbp = db;
#ifdef JB_HTTP
    if (db->opts.http.enabled && db->opts.http.blocking) {
      rc = jbr_start(db, &db->opts, &db->jbr);
    }
#endif
  }
  return rc;
```

非阻塞模式（`blocking = false`）在 `finish` **之前**启动，失败就走统一释放。阻塞模式（`blocking = true`，jbs 用的就是这个）在 `finish` **之后**启动——因为它要接管当前线程跑服务循环，只有服务停了才返回，所以必须先把句柄交给调用方、把 `open` 置真，否则服务循环里回调进来的 API 全都会被 `ENSURE_OPEN` 挡掉。

这个拆分的代价是一个不对称：**阻塞模式下 `jbr_start` 失败时，函数返回非零错误码，但 `*ejdbp` 已经被赋成非空、`db->open` 已经是真，句柄没有被释放**。调用方如果只看返回码就退出，这个句柄和文件锁就漏了。这是这段代码里唯一一处"返回值与现实不一致"的地方，正常关库路径下不会触发（服务能起来就说明参数没问题），但写代码时值得知道。

### 第十三步：finish 标签与 open 标志的位置

`finish` 这个标签下的六行是整页的核心：

```c
finish:
  if (rc) {
    _jb_db_release(&db);
  } else {
    db->open = true;
    *ejdbp = db;
  }
  return rc;
```

三件事按顺序发生：判断成败、成功则置真并交付、返回错误码。

**为什么 `db->open = true` 必须在 `*ejdbp = db` 之前**：调用方拿到指针的那一刻就可能把它丢给另一个线程用。如果 `open` 还是假，那个线程的所有调用都会撞上 `ENSURE_OPEN` 返回 `IW_ERROR_INVALID_STATE`。先置真再交付，指针一旦可见就是可用的。

**为什么失败路径不需要手动置 `*ejdbp = 0`**：函数入口已经置过了，`_jb_db_release` 里又会 `*dbp = 0` 一次（它拿到的是 `&db`，不是 `ejdbp`）。所以调用方看到的是入口那次的 0，从头到尾没有被污染。

**为什么 `_jb_db_release` 接受的是 `struct ejdb **` 而不是 `struct ejdb *`**：因为它要在释放之后把指针清成空。这是 C 里表达"这个指针失效了"的唯一办法。`ejdb_close` 拿到的也是 `struct ejdb **`，同一个函数服务两条路径。

`_jb_db_release` 内部顺序是：先 `*dbp = 0`（立刻让指针失效，防止重入）、停服务、销毁集合表、关 iwkv、销毁读写锁、释放两个字符串、释放句柄。**先置空再干活**这个顺序让"释放过程中有人拿着这个指针"变成不可能——它已经拿不到了。

### 第十四步：ejdb_close 的 CAS 与释放顺序

```c
iwrc ejdb_close(struct ejdb **ejdbp) {
  if (!ejdbp || !*ejdbp) {
    return IW_ERROR_INVALID_ARGS;
  }
  struct ejdb *db = *ejdbp;
  if (!__sync_bool_compare_and_swap(&db->open, 1, 0)) {
    iwlog_error2("Database is closed already");
    return IW_ERROR_INVALID_STATE;
  }
  iwrc rc = _jb_db_release(ejdbp);
  return rc;
}
```

关闭用一个原子比较交换把 `open` 从 1 翻成 0，抢不到就说明别人已经关过了（或者从来没打开）。这是双重关闭的防线：两个线程同时调 `ejdb_close`，只有一个能进 `_jb_db_release`，另一个拿到 `IW_ERROR_INVALID_STATE` 而不是在已释放的内存上跑。

**但这条防线只防"同时"，不防"之后"**。CAS 成功之后 `_jb_db_release` 里立刻 `free(db)`，此时第三个线程如果正好在做 `ENSURE_OPEN` 检查，它读的是一个已释放的 `open` 字段——这是 use-after-free，不是逻辑错误。所以公开头的警告写得很直白："请确保所有应用线程在 `ejdb_close` 之前停止调用 ejdb 与 iowow 的 API"。**句柄的生命周期由调用方保证，库只保证不重复释放**。

`_jb_db_release` 里 `iwkv_close` 的调用用了 `IWRC` 而不是 `RCC`：关闭过程中的错误不中断后续清理，只保留第一个错误往上报。这很关键——如果 `iwkv_close` 失败就返回，读写锁和句柄本身都不会被释放，泄漏比错误码更麻烦。清理路径的原则是**尽力做完，报第一个错**。

<figure class="wiki-viz" data-viz="ejdb-open-steps" data-kind="step-machine" data-title="ejdb_open 从参数补齐到标记 open 的推进：每步改哪个字段、失败落在哪个出口"></figure>

## 一次操作里数据怎么变

拿一次具体的打开走完。场景：磁盘上已经有一个 `notes.db`，里面有两个集合 `notes`（dbid 3）与 `tags`（dbid 4），`notes` 里有 1200 条文档、最大 id 是 1207；调用方在栈上填了一个只含 `kv.path = "notes.db"` 的选项结构（其余字段全零）。

| 步 | 动作 | 句柄字段 | 文件 | 集合表 `mcolls` |
|---|---|---|---|---|
| 0 | 起点 | 不存在 | `notes.db` 已有内容 | 不存在 |
| 1 | `ejdb_init` | 未分配 | 未动 | 未分配 |
| 2 | 校验 `kv.path` 非空 | 未分配 | 未动 | 未分配 |
| 3 | `calloc` 句柄 | 九字段全零 | 未动 | 空指针 |
| 4 | `memcpy` 选项 | `opts` = 调用方那份 | 未动 | 空指针 |
| 5 | 补 buffer 默认值 | `opts.sort_buffer_sz` = 16MB、`opts.document_buffer_sz` = 64KB | 未动 | 空指针 |
| 6 | 建读写锁 | `rwl` 有效 | 未动 | 空指针 |
| 7 | 建哈希表 | `mcolls` 有效 | 未动 | 空表 |
| 8 | `iwkv_open` | `iwkv` 有效 | 文件被本进程锁住 | 空表 |
| 9 | 快照 oflags | `oflags` = 实际生效的标志 | 未动 | 空表 |
| 10 | 打开两个保留库 | `metadb`、`nrecdb` 有效 | 无写入（只打开既有库） | 空表 |
| 11 | 扫出 `c.3` | `mcolls` 里加 `notes`，`cdb` 有效，`rnum` = 1200，`id_seq` = 1207 | 未动 | 1 条 |
| 12 | 扫出 `c.4` | 再加 `tags`，索引链挂好 | 未动 | 2 条 |
| 13 | `db->open = true` | `open` 为真 | 未动 | 2 条 |
| 14 | `*ejdbp = db` | 调用方拿到指针 | 未动 | 2 条 |

四点值得留意。

**第一，第 3 步到第 9 步之间文件一个字节都没写。** 真正碰盘的只有 `iwkv_open`（建立映射与锁）与两个 `iwkv_db`（打开既有库）。打开一个几千条记录的库不会因为数据多而变慢——因为记录数来自 nrecdb 的一个计数器，最大 id 来自文档库的首键，两者都是 O(1) 读。

**第二，第 8 步到第 9 步之间是唯一一段"文件已打开、句柄还没标志"的窗口。** 此时 `db->iwkv` 有效但 `db->oflags` 还是零。这个窗口里没有任何代码读 `oflags`，所以安全；但顺序不能反，反了就会有人拿零去判断只读。

**第三，第 11、12 步的顺序由键的排序决定，不是由集合名决定。** `c.3` 排在 `c.4` 前面，所以 `tags` 先被装进来（哪怕 `notes` 是更早创建的）。集合在哈希表里的物理顺序无关紧要，因为查找靠名字哈希。

**第四，第 13 步是唯一一次写 `open`。** 它之前所有失败都走 `_jb_db_release`，那个函数会看到 `open` 还是假，不影响它干活（它不检查这个字段）。`ejdb_close` 里那句 CAS 依赖的正是"只有成功路径会把它置真"，所以一个失败的 `ejdb_open` 结果永远不可能是"可关闭的"。

### 失败路径上数据怎么变

同一场景，让 `iwkv_open` 因为文件被另一个进程占着而失败（没有设 `file_lock_fail_fast`，会一直等；这里假设拿到了超时错误）：

| 步 | 动作 | 结果 |
|---|---|---|
| 3–7 | 句柄、选项、锁、哈希表都已建好 | 全部有效 |
| 8 | `iwkv_open` 返回错误 | `db->iwkv` 仍为空 |
| — | `RCC` 跳到 `finish` | `rc` 非零 |
| 8a | `_jb_db_release(&db)` | 停服务（空，跳过）、销毁空哈希表、跳过 iwkv、销毁锁、释放两个字符串、`free(db)` |
| 8b | 返回 `rc` | `*ejdbp` 保持入口写的 0 |

对比成功路径，唯一没做的是"置 open 并交付"。**没有"部分打开"这种状态存在**：要么调用方拿到一个全部字段有效的句柄，要么拿到 0 和一个错误码。

三种典型失败各自的落点：

- **`kv.path` 为空**：在第 2 步就返回，连句柄都没分配，是最轻的失败。
- **`strdup` 失败**：在第 4 步，手写 `free` 之后返回，因为此时锁还没建。
- **`mcolls` 创建失败**：在第 6 步之后，走 `finish`，`_jb_db_release` 能正常处理（锁已建、表为空）。
- **`_jb_db_meta_load` 里某个集合的元数据坏了**：在第 11 或 12 步，已经装进来的集合会跟着哈希表一起被销毁，坏的那个走 `_jb_coll_release` 单独清掉。

<figure class="wiki-viz" data-viz="ejdb-open-state-diff" data-kind="state-diff" data-title="打开成功与打开失败两条路径上的句柄状态：哪个字段被填、哪个被整体释放"></figure>

## 关键取舍

### 取舍一：只支持"一个进程打开一个文件"，不做多进程共享

代价很直接：两个进程想同时读同一个库是做不到的，第二个会被文件锁挡住（默认阻塞等待，设了 `file_lock_fail_fast` 就直接失败）。想做读写分离、想在两个服务之间共享一份数据，用不了这个引擎。

换成多进程共享会怎样：需要一套跨进程的锁管理器、一套缓存一致性协议、一套崩溃时的锁回收机制。那是另一个量级的工作量，而且会毁掉"拷一个文件就能跑"这个卖点——因为多进程共享必然要引入额外的协调文件或共享内存段。**用"根本不支持"换掉整套分布式协调，代价是把并发模型限定在单进程内**。

### 取舍二：默认开 WAL，把持久性做成默认安全而不是默认快

`no_wal` 的默认值是假，所以 `wal.enabled` 默认是真。代价是每次写多一次 WAL 追加，写吞吐比关掉 WAL 低，文件也比纯数据大（WAL 段在检查点之前不会被回收）。

反过来（默认关 WAL）会让"用 `memset` 清零结构体的调用方"自动得到一个崩溃不安全的库——**默认值必须朝安全的方向倒**，哪怕代价是性能。这也是为什么 `jbs` 这个服务端要显式把 `no_wal` 设成真：它面对的是"长期运行 + 允许重启时丢最后几条"的场景，而嵌入式调用方面对的是"我说写完了就必须在盘上"的场景。**同一个默认值不可能同时服务两边，所以 ejdb 选择让库默认安全、让服务端自己承担变快的责任**。

### 取舍三：集合懒创建，open 不预先建任何东西

代价是"open 成功"和"数据可用"之间还有一次隐式的建库动作，而且这次动作发生在第一次写入的时候——一个只读的场景如果集合不存在，会拿到 `IW_ERROR_NOT_EXISTS` 而不是一个空集合。

换成 open 时预建集合会怎样：调用方必须提前声明所有集合名，而 ejdb 的设计是"名字出现在第一次写入里就是集合定义"。预建需要一套额外的配置结构，而且"打开一个已有库时该建哪些集合"这个问题根本没有答案。**用"第一次写才建"换掉一整个配置面，代价是集合的存在性变成了运行时概念而不是启动时概念。**

### 取舍四：选项是快照，不支持运行时改

`memcpy` 拿走副本之后，改调用方那份不再有任何效果。代价是"调整 sort buffer 大小"这类操作必须关库重开，没有 `ejdb_set_option` 这样的接口。

换成持有指针或提供 setter 会怎样：`sort_buffer_sz` 影响的是查询执行期的内存分配策略，运行中改它意味着正在跑查询的那些线程会看到前后不一致的值；`kv.path` 更是绝对不能改的。提供 setter 就得为每个字段单独定义"能不能改、什么时候生效"，那是一份比整个 `ejdb_open` 还长的规格。**用"打开时的配置不可变"换掉这份规格，代价是所有调参都要重启。**

### 取舍五：失败清理只有一个出口，代价是三个手写例外

`finish` 标签加 `_jb_db_release` 覆盖了绝大部分失败路径，但前面那三段（`bind` strdup 失败、`access_token` strdup 失败、读写锁初始化失败）必须手写 `free`，因为 `_jb_db_release` 会在未初始化的锁上调用 `pthread_rwlock_destroy`。

换成为"每个阶段记一个已初始化标志"会怎样：结构体多三个布尔字段，`_jb_db_release` 里每个字段的释放都要先查标志。**用三处重复换掉三个状态标志，代价是那三处的释放顺序必须靠人记住**——改这段代码时最容易犯的错就是在锁创建之前就 `goto finish`。

## 边界与常见误解

**误解一：以为 `ejdb_open` 会创建集合。** 不会。它只把文件里已有的 `c.` 元数据装回内存，全新的空文件打开后 `mcolls` 是空表。集合在第一次写入某个名字时由 `_jb_coll_acquire_keeplock2` 懒创建，那条路径会 `iwkv_new_db` 拿一个新库号、写 `c.<dbid>` 元数据并带 `IWKV_SYNC`。**所以"open 成功"只保证文件可读写，不保证任何业务对象存在**；只读场景下一个不存在的集合会返回 `IW_ERROR_NOT_EXISTS`，而不是一个空结果集。

**误解二：以为一个文件装多个集合是靠子目录或分区。** 不是。所有集合的文档都放在同一个文件里，靠**库号**（`dbid`）区分：集合元数据键是 `c.<dbid>`，索引元数据键是 `i.<coldbid>.<idxdbid>`，文档本身在 `dbid` 对应的逻辑库里。所以"给集合改名"根本不动物理布局——`ejdb_rename_collection` 只改 `c.<dbid>` 那个键的值里的 `name` 字段，库号不变。同理，"删集合"删的是库号和它的元数据键，不是删一段连续的文件区域。

**误解三：以为 `no_wal = true` 是"关掉日志所以更快"这么简单。** 它确实省掉每次写的 WAL 追加，但代价是**崩溃恢复窗口变大**：没有 WAL 时，一次写要靠 iwkv 自己的页级持久性保证，进程被杀时最后若干次写可能只剩一半。这个开关不是性能旋钮，是持久性等级选择器。而且它的默认值（假）必须让零初始化结构体得到安全行为——把 `no_wal` 的默认值改成真会让所有"忘了填这个字段"的调用方悄悄降级。

**误解四：以为 `struct ejdb_opts` 要在堆上分配并一直活着。** 不用。`ejdb_open` 一进来就 `memcpy` 拿走完整副本，函数返回后调用方可以立刻释放它（栈上的自动变量自然出栈即可）。反过来说，**打开之后改调用方那份不会影响已打开的库**——`sort_buffer_sz`、`no_wal`、`http.port` 全都是快照语义，想换值只有关库重开。

**误解五：以为 `db->open` 只是个装饰标志。** 它是可见性闸门。`ENSURE_OPEN` 宏在每个 API 入口查它，`ejdb_close` 用原子 CAS 把它从 1 翻成 0。`ejdb_open` 里"先置真再交付指针"的顺序不是风格问题：反过来的话，调用方拿到指针立刻交给另一个线程，那个线程的所有调用都会撞上 `IW_ERROR_INVALID_STATE`，哪怕库实际上已经就绪。

**误解六：以为 `ejdb_close` 能防止所有并发误用。** 它防的只是"两个线程同时关"。CAS 抢到之后 `_jb_db_release` 立刻 `free(db)`，此时第三个线程如果正在做 `ENSURE_OPEN` 检查，读的是已释放内存——这是 use-after-free，不是能被返回码拦住的错误。**库只保证不重复释放，句柄的生存期必须由调用方用外部同步保证**，这也是公开头那句警告的准确含义。

**误解七：以为 `iwkv_open` 失败时 `db->iwkv` 一定是空的。** 不一定。iwkv 可能填了一个部分初始化的句柄再返回错误。`_jb_db_release` 里 `if (db->iwkv)` 加 `IWRC(iwkv_close(&db->iwkv), rc)` 的组合能同时处理"空"与"半初始化"两种情况，因为 `iwkv_close` 自己知道怎么清一个半初始化的句柄。**这就是为什么释放函数用 `if` 判空而不是靠调用点保证传空**。

**误解八：以为 `jbs` 和嵌入式调用的默认持久性一样。** 不一样，而且差得很远。`jbs` 在 `main` 里就把 `env.opts.no_wal` 设成真，命令行 `-w` 才把它翻回假——也就是说**服务端默认关 WAL，嵌入式 API 默认开 WAL**。这不是 bug，是两种部署面对的场景不同：常驻服务允许重启时丢最后几条（它还有上层重试），嵌入式调用方通常没有这层保护。对照阅读 `jbs.c` 的 `env.opts.no_wal = true` 与 `ejdb2.h.in` 里 `no_wal` 注释的 "Default: false"，两句话说的不是同一个默认值。

**误解九：以为打开一个库的耗时与数据量成正比。** 不成正比。打开时唯一与数据相关的工作是每个集合扫一次文档库的首键（拿 `id_seq`），记录数从 nrecdb 的计数器读，一条记录都不遍历。所以一个有 1200 条文档的库和一个有 120 万条文档的库，打开时间是同一量级——真正随集合数量线性增长的是 `mcolls` 里装了多少个 `jbcoll`，每个集合要建一把锁、包一份元数据文档、装它自己的索引链。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/ejdb2.c` | `ejdb_open` | 校验、补默认值、建锁与哈希表、改写 kvopts、调 iwkv、装载元数据、置 open |
| `src/ejdb2.c` | `ejdb_init` | 进程级一次性初始化，注册四层错误码命名空间 |
| `src/ejdb2.c` | `_jb_db_meta_load` | 打开 metadb 与 nrecdb，游标扫 `c.` 前缀装回所有集合 |
| `src/ejdb2.c` | `_jb_coll_init` | 建集合锁、包元数据文档、装载字段、挂进 `mcolls` |
| `src/ejdb2.c` | `_jb_coll_load_meta_lr` | 读 name/id、打开文档库、取记录数、装索引链、读首键得 `id_seq` |
| `src/ejdb2.c` | `_jb_coll_load_indexes_lr` | 用 `i.<dbid>.` 前缀在 metadb 上定位并按前缀过滤索引元数据 |
| `src/ejdb2.c` | `_jb_db_release` | 统一释放出口：先置空指针，再停服务、毁表、关 iwkv、毁锁、释放字符串 |
| `src/ejdb2.c` | `ejdb_close` | 原子 CAS 翻 `open`，抢不到返回 `IW_ERROR_INVALID_STATE` |
| `src/ejdb2.c` | `_jb_wal_lock_interceptor` | 检查点前后各拿一次句柄写锁，挡住并发读写 |
| `src/ejdb2_internal.h` | `struct ejdb` | 九字段所有权中心：iwkv、两个保留库、mcolls、oflags、rwl、opts、open |
| `src/ejdb2_internal.h` | `jbcoll` | 集合对象：dbid、name 指针、cdb、meta、idx 链、rnum、id_seq |
| `src/ejdb2_internal.h` | `METADB_ID` | 保留库号 1，键是变长字符串 |
| `src/ejdb2_internal.h` | `NUMRECSDB_ID` | 保留库号 2，键是网络序 dbid，值是增量 |
| `src/ejdb2_internal.h` | `KEY_PREFIX_COLLMETA` | `"c."`，打开时用它把集合元数据与索引元数据分开 |
| `src/ejdb2_internal.h` | `ENSURE_OPEN` | 每个 API 入口的 open 检查，未打开返回 `IW_ERROR_INVALID_STATE` |
| `src/ejdb2.h.in` | `ejdb_opts` | 公开选项：kv 透传段、http 段、no_wal、两个 buffer 字段 |
| `src/ejdb2.h.in` | `ejdb_http` | 内嵌服务段，含 bind、access_token、blocking、max_body_size |
| `src/ejdb2.h.in` | `ejdb_open` | 公开契约声明，注释写明"一个进程同一时刻只能打开一次" |
| `src/jbs/jbs.c` | `no_wal` | 服务端默认把它设真，`-w` 才翻回假 |
| `src/jbs/jbs.c` | `file_lock_fail_fast` | `-T` 选项落到 iwkv，让第二个进程直接失败而不是等待 |
| `src/tests/ejdb_test5.c` | `get_ejdb` | 完整选项示例：WAL 超时、两个 buffer、`IWKV_NO_TRIM_ON_CLOSE` |
| `src/jql/jql.c` | `jql_init` | 查询层的一次性初始化，由 `ejdb_init` 串起来 |

## 参考

- [EJDB2 官方仓库](https://github.com/Softmotions/ejdb)：本文所有符号的出处，`src/ejdb2.c` 与 `src/ejdb2_internal.h` 覆盖了整条打开路径。
- [EJDB2 README 的 Lifecycle 与 Open options 两节](https://github.com/Softmotions/ejdb/blob/master/README.md)：`ejdb_opts` 各字段的权威说明，含"一个进程只能打开一次"与只读打开的用法。
- [IOWOW 存储引擎](https://github.com/Softmotions/iowow)：`iwkv_open`、`iwkv_db`、WAL 与文件锁的实现所在，本文把这一层当黑盒，细节在上游。
- [EJDB2 内嵌 HTTP/WebSocket 服务说明](https://github.com/Softmotions/ejdb/blob/master/src/jbr/README.md)：`http` 段各字段与 `blocking` 两种启动模式的完整语义。

## 与主核 / AI 的关系

主核的打开路径目前是"从配置解析出一个目录，再按目录布局打开一堆文件"，没有"一个文件装全部"的形态。对照这一页，五条工程启示：

1. **"只有一个必需参数"是一种设计承诺，不是简化。** `ejdb_open` 只强制 `kv.path`，其余全带默认值与下限。这直接决定了它的部署形态可以是一个文件。给 agent 设计初始化接口时，每多加一个必需参数，就多一条"用户必须理解的概念"——必需参数的数量应该等于"系统无法替你决定的东西"的数量。
2. **默认值必须朝安全方向倒，哪怕代价是性能。** `no_wal` 默认假（即 WAL 默认开）就是为了让漏填字段的调用方仍然安全。这条纪律对 agent 生成代码尤其重要：它很容易给一个布尔开关挑"看起来更快的那个"当默认值，而默认值的正确判据是"零值是否安全"，不是"性能是否更好"。
3. **失败清理要收敛到单一出口，例外必须显式。** `finish` 加 `_jb_db_release` 覆盖了八成失败路径，剩下三处手写 `free` 是因为不能在未初始化对象上调用析构。给 agent 写资源管理代码时，要求它把"哪些清理不能走统一出口、为什么"写进注释，否则后来者在锁创建之前加一句 `goto finish` 就会踩空。
4. **可见性标志要先置真再交付指针。** `db->open = true` 在 `*ejdbp = db` 之前，这个顺序是并发正确性的一部分。任何"发布一个对象给其它线程"的代码都有同样的要求：对象必须已经完整可用，才允许它的地址被第二条线程看到。
5. **同一份代码服务两种部署时，默认值要按调用方分。** 库默认安全（WAL 开），服务端自己改成快（WAL 关）。如果一个模块的默认值同时被两种场景使用，正确做法是在上层显式覆盖，而不是把库的默认值调成"折中"——折中值对两边都不对。
