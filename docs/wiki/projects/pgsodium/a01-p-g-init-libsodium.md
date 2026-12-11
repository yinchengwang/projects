---
project: pgsodium
feature: p-g-init-libsodium
title: _PG_init 与 libsodium 初始化：库加载那一刻定了什么
page_type: feature
schema_version: 2
refs:
  - path: src/pgsodium.c
    symbols: [_PG_init, sodium_init, register_label_provider, pgsodium_object_relabel]
  - path: src/pgsodium.h
    symbols: [PG_GETKEY_EXEC, pgsodium_secret_key, pgsodium_derive_helper]
  - path: extension/pgsodium--1.0.0.sql
    symbols: [pgsodium_crypto_secretbox_keygen, pgsodium_randombytes_random]
  - path: extension/pgsodium--3.1.8--3.1.9.sql
    symbols: [pgsodium.enable_event_trigger, trg_mask_update]
  - path: getkey_scripts/pgsodium_getkey_urandom.sh
    symbols: [KEY_FILE, PGDATA]
---

# _PG_init 与 libsodium 初始化：库加载那一刻定了什么

## 先讲个场景

你给一个已经上线的库装 pgsodium，运维只做了两件事：把 `pgsodium` 加进 `shared_preload_libraries`，把一段 64 字符的十六进制根密钥塞进某个脚本。重启之后你连上去执行 `select pgsodium.derive_key(42)`，拿到了一个稳定的子密钥；再执行 `select pgsodium_secret_key`，报错说没有这个列。你可能会想：**根密钥明明在服务器进程里，为什么 SQL 摸不到它？**

这正是 `_PG_init` 这一段代码要立住的边界。pgsodium 不是一个能自己启动的守护进程，也不是一个带配置文件的独立服务，它是**被 PostgreSQL 的库加载器顺手拉起来的一段 C 代码**。它没有"我的启动时刻"这个概念，只有"我被 `dlopen` 进来的那一刻"。所以它必须在这一次调用里把该做的初始化一次做完：初始化 libsodium、注册安全标签提供者、定义两个 GUC、按需去外部脚本取根密钥。做不成就必须让整个服务器起不来——因为一个"半初始化"的密码学扩展比没有它更危险。

这里有个容易忽略的因果链：`_PG_init` 会被调用**不止一次**，而且调用它的进程身份不同。预加载模式下，postmaster 在初始化共享内存之前就把它拉起来；普通会话第一次用到 `$libdir/pgsodium` 里的函数时，后端进程又会在自己的地址空间里把它拉起来一遍。同一段函数体，在两种身份下必须走出两种不同的结果：postmaster 里要把根密钥读进来并定义 `PGC_POSTMASTER` 级别的 GUC，普通后端里这两件事都不能做——前者会让每个连接都去跑一遍取钥脚本，后者会直接报 "cannot create PGC_POSTMASTER variables after startup"。

这一页要讲的就是这 100 行：`sodium_init` 的返回值为什么用 `elog(ERROR)` 而不是返回错误码、`register_label_provider` 挂上去的东西活在哪个内存上下文、`process_shared_preload_libraries_in_progress` 这一个布尔量怎么把函数体劈成两半、`pgsodium.getkey_script` 这个 GUC 为什么必须在使用它之前定义、以及那 68 个字节的缓冲区里到底写了几字节。看懂之后你会明白：**pgsodium 的安全边界不是靠权限系统守住的，是靠"这段代码只在 postmaster 里跑那半段"守住的**。

## 一句话职责

`_PG_init` 在被 PostgreSQL 库加载器调用的那一次里，先无条件完成 `sodium_init()` 与 `register_label_provider("pgsodium", ...)`（失败即 `elog(ERROR)`，在预加载期等价于拒绝启动），再以 `process_shared_preload_libraries_in_progress` 为闸门决定是否继续：只有在预加载期才定义 `pgsodium.enable_event_trigger` 与 `pgsodium.getkey_script` 两个 GUC、通过 `popen` 从外部脚本读回一行 64 字符十六进制串、用 `hex_decode` 写进 `sodium_malloc` 分配的 `pgsodium_secret_key`，并把临时串零化释放。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实事故：

1. **libsodium 必须在任何人碰密码学之前初始化完**。`sodium_init()` 做的事包括选定随机源、初始化内部状态、在支持的平台上做 CPU 特性探测。它返回 -1 表示"这个平台/这份构建不可用"。如果允许它失败后继续跑，后面每一个 `crypto_*` 调用都建立在一个未初始化的库上——随机数可能退化、锁可能没建。pgsodium 的选择是：返回 -1 就 `elog(ERROR, "_PG_init: sodium_init() failed cannot initialize pgsodium")`，在预加载期这条 `ERROR` 会被提升成 `FATAL`，postmaster 直接退出，服务器拒绝启动。**宁可不启动，也不带着一个说不清状态的密码学库跑**。

2. **安全标签提供者必须先于任何 `SECURITY LABEL` 语句存在**。`SECURITY LABEL FOR pgsodium ON COLUMN ...` 这条语句在 PostgreSQL 里的执行路径是：按 provider 名字在 `label_provider_list` 里查，查不到就报 `security label provider "pgsodium" is not loaded`。所以 pgsodium 必须在 DDL 之前就把 `pgsodium_object_relabel` 这个钩子挂进那个全局链表。它挂在**库加载**这一步，不是挂在"扩展被 CREATE 出来"这一步——这意味着即使你还没 `CREATE EXTENSION pgsodium`，只要库被加载过，标签语法校验就已经生效了。

3. **根密钥要在 SQL 拿不到的地方落地**。pgsodium 有很多 `*_by_id` 函数，它们传的不是密钥本身而是 `key_id` 加 8 字节 `context`，由服务器用根密钥现派生。根密钥存在哪？存在一个 `static` 文件作用域之外的全局变量里，类型是 `bytea *`，但**没有任何 SQL 函数把它返回出去**。`pgsodium.h` 里它的声明是 `extern PGDLLEXPORT bytea *pgsodium_secret_key`——导出给同库的其它 `.c` 用，不是给 SQL 用。唯一的出口是 `pgsodium_derive_helper`，它只会把派生结果返回。

### 它不解决什么

四条明确的边界：

- **不负责脚本本身的正确性**。`_PG_init` 只检查三件事：脚本存在且可执行（`access(path, X_OK)`）、能 `popen` 起来、`getline` 读回的第一行去掉尾换行后长度恰好是 64。脚本取回来的密钥是不是真的随机、是不是被换过、是不是和上次一致，它一概不管。用 `pgsodium_getkey_urandom.sh` 意味着每次重建数据目录就会换一把新根密钥，历史密文全部解不开——这是脚本的语义，不是扩展的语义。
- **不做持久化，也不做缓存**。根密钥只活在内存里。postmaster 重启就重新跑一遍脚本，中间没有任何磁盘副本（除非你的脚本自己写文件，示例脚本确实往 `$PGDATA/pgsodium_root.key` 写）。这既是安全设计也是运维负担：**备份数据目录等于备份了根密钥**。
- **不校验 `hex_decode` 的输入字符**。`hex_decode` 在遇到非十六进制字符时会 `ereport(ERROR)`（`invalid hexadecimal digit`），这条错误同样发生在 `_PG_init` 里、同样被提升成 `FATAL`。但 pgsodium 自己没写任何字符检查——它把这件事完全委托给了 PostgreSQL 的解码函数。所以"长度对但内容乱"的输入，报出来的是 PostgreSQL 的错误消息，不是 pgsodium 的。
- **不保证非预加载路径有多安全**。不放进 `shared_preload_libraries` 时，`_PG_init` 走到预加载判断就 `return` 了：`sodium_init` 做了、标签提供者挂了，但两个 GUC 没定义、根密钥没读。此时所有 `*_by_id` 函数都会在 `pgsodium_derive_helper` 的第一行 `ERRORIF(pgsodium_secret_key == NULL, ...)` 上失败。**这是有意的降级，不是 bug**，但错误消息出现在调用时而不是启动时，很容易被误读成"扩展装坏了"。

### 上下游是谁

- **上游**：PostgreSQL 的 `internal_load_library`（在 `dfmgr.c` 里）负责 `dlopen`、校验 `PG_MODULE_MAGIC`、再用 `dlsym` 找到 `_PG_init` 并调用。预加载模式下调用者是 postmaster，调用点在 `process_shared_preload_libraries()` 里，它先把 `process_shared_preload_libraries_in_progress` 置真、加载完再置假。
- **下游**：`sodium_init` 之后的整个 libsodium；`register_label_provider` 之后的 `SECURITY LABEL` 校验；`DefineCustomStringVariable` 之后的 `pgsodium.getkey_script`；`pgsodium_secret_key` 之后的 `pgsodium_derive_helper` 与全部 `*_by_id` 系列。
- **邻居**：`getkey_scripts/` 下的示例脚本是**运维侧**的产物，编译期不参与、`make install` 也不会装到默认路径（Makefile 的 `DATA` 只收 `extension/*--*.sql`）。默认路径 `$SHAREDIR/extension/pgsodium_getkey` 与这些脚本之间没有任何自动连接，把脚本拷过去是部署动作。

<figure class="wiki-viz" data-viz="pgsodium-init-steps" data-kind="step-machine" data-title="从 dlopen 到密钥落地的九步推进：哪几步在预加载期才走"></figure>

## 数据结构长什么样

### 三个文件级变量

`src/pgsodium.c` 在 `PG_MODULE_MAGIC` 之后紧跟三行声明，它们决定了整个扩展的状态面：

| 声明 | 链接性 | 初值 | 谁写 | 谁读 |
|---|---|---|---|---|
| `bytea *pgsodium_secret_key` | 全局（`pgsodium.h` 里 `extern`） | `NULL`（BSS 归零） | `_PG_init` 末尾 | `pgsodium_derive_helper` |
| `static char *getkey_script` | 文件内静态 | `NULL` | `DefineCustomStringVariable` 的 GUC 机制 | `_PG_init` 自己 |
| `static bool enable_event_trigger` | 文件内静态 | `true` | 同上 | 没有 C 侧读者 |

第三行值得单独说：`enable_event_trigger` 在 C 里**只被定义、从不被读**。SQL 侧的 `trg_mask_update()` 用的是 `current_setting('pgsodium.enable_event_trigger')`，也就是走 GUC 的文本表示，而不是这个变量。变量存在的唯一理由是 `DefineCustomBoolVariable` 需要一个存储地址（第一个参数是名字，第四个参数是 `&enable_event_trigger`）。**它是一根"因为 API 要求"而存在的桩**，别在 C 代码里找它的使用点。

### pgsodium_secret_key 的 68 个字节

这块内存是这一页唯一的结构体级对象，但它的布局只用了三分之一：

```
+----------------+------------------------------------------+------------------+
| 4 字节 varlena 头 | 32 字节根密钥（hex_decode 写入）        | 32 字节从未写入   |
+----------------+------------------------------------------+------------------+
  ^ 没有 SET_VARSIZE   ^ crypto_kdf_KEYBYTES = 32            ^ crypto_sign_SECRETKEYBYTES - 32
```

分配语句是 `sodium_malloc(crypto_sign_SECRETKEYBYTES + VARHDRSZ)`。`crypto_sign_SECRETKEYBYTES` 是 64，`VARHDRSZ` 是 4，所以一共 68 字节。而 `hex_decode(secret_buf, secret_len, VARDATA(pgsodium_secret_key))` 写进去的是 `secret_len / 2 = 32` 字节。**后 32 字节从头到尾没有人写过**，它保留着 `sodium_malloc` 的填充值 `0xdb`——libsodium 的文档明确写了这层填充是"为了帮开发者抓到未初始化数据的使用"，pgsodium 这里恰好就是那个"用了未初始化数据却没被抓到"的例子（因为它从不读那 32 字节）。

还有一条顺序约束常被忽略：**`sodium_malloc` 要求 `sodium_init()` 已经调用过**（libsodium 文档写明"must be called before using any of the guarded heap allocation functions"）。所以第二步那句 `sodium_init` 不只是"打开密码学"，它同时解锁了第十一步的分配能力——把它挪到后面，`sodium_malloc` 的行为就不再被保证。

两个细节都是可验证的：

1. **4 字节头从来没有被 `SET_VARSIZE` 写过**。整个文件里搜不到 `SET_VARSIZE`。这在别的地方是 bug（长度头是垃圾，任何 `VARSIZE` 都会读到垃圾），在这里不炸，因为**唯一消费者只用 `VARDATA` 这个加 4 字节偏移的宏**，从不读长度：`PGSODIUM_UCHARDATA(bytea)` 展开成 `(unsigned char *)VARDATA(...)`，而 `crypto_kdf_derive_from_key` 只拿指针加 32 字节长度。这是一个"依赖调用方约定"的隐式契约，不是自洽的值。
2. **分配用 64 而只填 32**。长度检查要求 64 个十六进制字符，解出来正好 32 字节 = `crypto_kdf_KEYBYTES`，也就是 KDF 需要的根密钥长度。用 `crypto_sign_SECRETKEYBYTES` 这个常量来算大小，读起来像是从签名密钥那段代码抄过来的——它比实际需要多一倍，但不会写溢出。

### getline 的三件套与它的所有权

读脚本用的是 `getline(&secret_buf, &secret_len, fp)`。三个变量的初始值都是"空"：`secret_buf = NULL`、`secret_len = 0`、`char_read` 未初始化。这是 POSIX `getline` 的契约——**传 NULL 加 0 表示"你自己分配"**，函数会 `malloc` 一块、把长度写回 `secret_len`、返回实际读到的字节数（含换行）。所以：

- `secret_buf` 的所有权在 `getline` 之后归调用方，这也是为什么末尾必须 `free(secret_buf)`；
- 它是一块 **libc 堆**内存，不是 `palloc` 出来的——不能对它用 `pfree`；
- 返回值类型是 `ssize_t`，赋给 `size_t char_read`，所以"返回 -1"变成了 `SIZE_MAX`，代码里 `== -1` 的比较仍然成立（`-1` 在这里被转成 `size_t` 的 `SIZE_MAX` 再比）。这个细节在 Windows 的替代实现里被原样保留。

Windows 下没有 `getline`，文件开头有一段 `#ifdef _WIN32` 的替代实现：`malloc(1024)` 后用 `fgets(buffer, 1023, stream)` 读一行、`strlen` 当返回值。它同时把 `X_OK` 定义成 4、把 `access` 定义成 `_access`。**这段替代实现不参与 Unix 构建**，但它解释了为什么 `secret_buf` 只被假设"能装下 64 字符"——两个实现的上限分别是 1023 与 `getline` 的自动扩容。

### 标签提供者节点挂在哪个上下文

`register_label_provider` 在 PostgreSQL 侧做的事只有五步：`MemoryContextSwitchTo(TopMemoryContext)`、`palloc_object(LabelProvider)`、`pstrdup` 名字、存 hook 指针、`lappend` 到静态链表 `label_provider_list`，最后切回原上下文。三个后果：

1. 节点活在 **TopMemoryContext**，任何查询级的内存重置都清不掉它——这是对的，标签校验要在整个进程生命周期内有效。
2. 名字被 `pstrdup` 复制了一份。所以 pgsodium 传进去的字面量 `"pgsodium"` 不需要常驻，虽然它本来就在 `.rodata` 里。
3. 链表是**追加**语义，没有去重。同一个进程里调用两次就会有两个 `pgsodium` 提供者节点，之后 `SECURITY LABEL FOR pgsodium` 的查找会命中第一个，而"有多个提供者时必须指定名字"的那条检查看的是链表长度。实际不会发生，因为库加载器在 `internal_load_library` 开头就按文件名与 inode 两层比对，已经加载过的库直接返回、不会再调 `_PG_init`。

<figure class="wiki-viz" data-viz="pgsodium-init-layers" data-kind="arch-layers" data-title="SQL 函数、C 扩展与 libsodium 的三层：哪一层负责什么、哪条边不存在"></figure>

## 怎么实现的

### 第一步：PG_MODULE_MAGIC 先把 ABI 对上

库的最外层是一行 `PG_MODULE_MAGIC;` 加一个 `PG_FUNCTION_INFO_V1` 的声明集合。`PG_MODULE_MAGIC` 展开成一个 `Pg_magic_func`，返回一个装满 ABI 常量的 `Pg_magic_struct`：`PG_VERSION_NUM / 100`、`FUNC_MAX_ARGS`、`INDEX_MAX_KEYS`、`NAMEDATALEN`、`FLOAT8PASSBYVAL`。

库加载器拿到句柄后**第一件事**就是 `dlsym(PG_MAGIC_FUNCTION_NAME_STRING)`，然后逐字段比对。对不上就 `dlclose` 加报错，`_PG_init` 根本不会被调用。所以"pgsodium 与大版本不匹配"这类事故的现场是 `incompatible library` 或者 `missing magic block`，不是段错误——**这一层校验的价值就在于把"二进制不兼容"从崩溃降级成一条可读的错误**。

`PG_FUNCTION_INFO_V1` 是另一件事：它为每个 SQL 可见函数生成一个 `pg_finfo_<name>` 记录，里面写着调用约定。`fetch_finfo_record` 会读它，读到 `V1` 才允许这个函数被 `LANGUAGE C` 调用。它和初始化无关，但两者共用"库加载"这一个时机。

### 第二步：sodium_init 是函数体的第一句

`_PG_init` 第一件事就是 `if (sodium_init() == -1)`。它前面没有任何判断——不判进程身份、不判是否预加载、不判扩展有没有被 `CREATE`。这是有意的：**任何一次库加载都必须有一份初始化好的 libsodium**，普通后端也一样，因为它照样会调用 `crypto_*`。

失败分支的写法值得细看：

```c
if (sodium_init () == -1)
{
    elog (ERROR,
        "_PG_init: sodium_init() failed cannot initialize pgsodium");
    return;
}
```

那个 `return` 是死代码。`elog(ERROR)` 走 `errfinish`，`errfinish` 不返回——它 `longjmp` 到最近的 `PG_exception_stack`。而在预加载期这个栈是空的，`errstart` 里那条判断会把 `ERROR` 提升成 `FATAL`，进程直接 `proc_exit`。所以这两行只有第一行会执行，`return` 是作者写顺手留下的。

为什么用 `elog` 而不是返回错误码？因为 `_PG_init` 的签名是 `void _PG_init(void)`，它**没有返回通道**。库加载器调用它时不检查任何返回值，加载成功与否只由"函数是否正常返回"决定。这意味着错误只能通过异常机制上报，而异常在预加载期必然变成致命错误。**这不是风格选择，是接口逼出来的唯一出路**。

### 第三步：register_label_provider 紧跟着挂上

第二件事是 `register_label_provider("pgsodium", pgsodium_object_relabel)`。它在预加载判断**之前**，所以两种身份下都会执行。

顺序上必须紧跟 `sodium_init` 而不能反过来：`pgsodium_object_relabel` 本身不调 libsodium（它只做 `pg_strncasecmp` 前缀比较和 `ereport`），但把"挂标签钩子"放在"库可用"之后是一条不需要理由的纪律——如果将来钩子里要加密码学校验，顺序已经是对的。

这个钩子的签名是 `void (*)(const ObjectAddress *, const char *)`。它拿到的 `seclabel` 为 `NULL` 时立即 `return`（表示"这条标签被删掉了"，不需要校验），否则按 `object->classId` 分派：`RelationRelationId` 且 `objectSubId == 0` 是表、只收以 `DECRYPT WITH VIEW` 开头的标签；`RelationRelationId` 且 `objectSubId != 0` 是列、只收 `ENCRYPT WITH`；`AuthIdRelationId` 是角色、只收 `ACCESS`；其它 classId 一律 `ERRCODE_FEATURE_NOT_SUPPORTED`。**它只比前缀，不比全文**——`pg_strncasecmp(seclabel, "ENCRYPT WITH", 12)` 在 12 字节处停下，后面那串 `KEY ID ... VIEW ...` 交给 SQL 侧的正则去解析。

### 第四步：预加载判断是整个函数的岔路口

```c
// we're done if not preloaded
if (!process_shared_preload_libraries_in_progress)
    return;
```

这一个布尔量把函数体劈成两半，也把"库被加载"和"服务器正在启动"这两个事件区分开。它的生命周期在 `miscinit.c` 里只有三行：

```c
process_shared_preload_libraries_in_progress = true;
load_libraries(shared_preload_libraries_string, "shared_preload_libraries", false);
process_shared_preload_libraries_in_progress = false;
```

也就是"**只在 `load_libraries` 这一层调用栈内为真**"。所以：

- 预加载模式：postmaster 在 `process_shared_preload_libraries()` 里为真，`_PG_init` 走完整个函数体；
- 非预加载模式：普通后端第一次解析 `$libdir/pgsodium` 时，这里是假，`_PG_init` 在挂完标签提供者之后就返回；
- 混合情况：库已经预加载过，普通后端再 `dlopen` 同一个文件时加载器直接返回已有句柄，**`_PG_init` 根本不会再跑**。所以"预加载过的库里，后端进程的 `pgsodium_secret_key` 是不是也有值"这个问题，答案是：在 Unix 上靠 `fork` 继承（postmaster 读进内存的全局变量跟着子进程一起复制），在 Windows 上靠 `EXEC_BACKEND`——子进程 `exec` 之后不继承任何状态，于是 `launch_backend.c` 会明确再调一次 `process_shared_preload_libraries()`，"Reload any libraries that were preloaded by the postmaster"。这一次调用同样把标志置真，`_PG_init` 于是在每个 Windows 后端里重跑一遍完整流程，包括再 `popen` 一次取钥脚本。**同一段代码在两种平台上跑出的次数不一样，这是 `EXEC_BACKEND` 的直接后果**。

### 第五步：两个 GUC 为什么只能写在这个位置

`DefineCustomBoolVariable` 与 `DefineCustomStringVariable` 都在预加载判断之后。位置不是随便排的，有两层原因：

第一层是硬约束。`pgsodium.getkey_script` 的 context 是 `PGC_POSTMASTER`，而 `guc.c` 在创建自定义变量时会检查：`if (context == PGC_POSTMASTER && !process_shared_preload_libraries_in_progress) elog(FATAL, "cannot create PGC_POSTMASTER variables after startup")`。把它写在 `return` 之后，非预加载路径永远不会碰到它；写在 `return` 之前，普通后端的第一次函数调用就会撞上这条 `FATAL`。

第二层是取值时序。`DefineCustomStringVariable` 的第五个参数是 `bootValue`，这里传的是刚算出来的默认路径 `path`。但如果你在 `postgresql.conf` 里写了 `pgsodium.getkey_script = '/opt/getkey.sh'`，那么在这行 `DefineCustom*` 执行之前，PostgreSQL 只认识一个同名的**占位符**（`GUC_CUSTOM_PLACEHOLDER`）——配置文件解析时它是个未定义变量，值被存进占位符里等着。`define_custom_variable` 在真正注册时会查这个占位符，`reapply_stacked_values` 把占位符里的值（以及它身上叠着的 reset/set 栈）按原顺序重放一遍到真变量上。**所以 `getkey_script` 指针在 `DefineCustomStringVariable` 返回之后就已经是配置值了**，紧接着的 `access(getkey_script, X_OK)` 读到的就是 `postgresql.conf` 里的路径，不是那个算出来的默认值。

这个时序如果搞反——先 `access(path)` 再定义 GUC——那么配了 `pgsodium.getkey_script` 的用户会看到"默认路径不存在"的报错，而他的配置明明是对的。**这一行顺序，是"配置文件里的值什么时候能看见"的全部答案**。

### 第六步：默认路径怎么算出来，以及它为什么常常不存在

```c
path = (char *) palloc0 (MAXPGPATH);
get_share_path (my_exec_path, sharepath);
snprintf (path, MAXPGPATH, "%s/extension/%s", sharepath, PG_GETKEY_EXEC);
```

`get_share_path` 从 `my_exec_path`（`postgres` 可执行文件的绝对路径）推出 `$SHAREDIR`，拼上 `/extension/`，再拼 `PG_GETKEY_EXEC`——这个宏在 `pgsodium.h` 里定义为 `"pgsodium_getkey"`，**没有后缀**。所以默认路径是 `$SHAREDIR/extension/pgsodium_getkey`，而仓库里给出的脚本叫 `pgsodium_getkey_urandom.sh`、`pgsodium_getkey.bat`，一个都对不上。

再加上 Makefile 只有 `DATA = $(wildcard extension/*--*.sql)`，`make install` 只会把 SQL 脚本装进 `$SHAREDIR/extension/`，`getkey_scripts/` 目录整个不参与安装。**结论：默认路径在全新的安装上几乎必然不存在**，`access` 返回 -1、`errno` 是 `ENOENT`，于是你会看到那条专门为此写的提示：`errdetail("The getkey script fetches the primary server secret key.")` 加 `errhint("You might want to create it and/or set \"pgsodium.getkey_script\" to the correct path.")`。

`palloc0` 与 `MAXPGPATH`（1024）也各有一个后果。用 `palloc0` 而不是 `palloc`，是为了让 `snprintf` 万一截断时后面是干净的零字节；用 `MAXPGPATH` 定长，是因为 `get_share_path` 的产出本身受这个常量约束。而 `path` **从不被 `pfree`**——因为 GUC 把它当 `boot_val` 存着，释放了就是悬空指针。这是有意的一小块不回收，量级是 1 KB。

### 第七步：access 的三条出口

```c
if (access (getkey_script, X_OK) == -1)
{
    if (errno == ENOENT)  ereport(ERROR, ... errdetail(...) ... errhint(...));
    else if (errno == EACCES) ereport(ERROR, ... "Permission denied ...");
    else ereport(ERROR, ... "Can not access ...");
    proc_exit (1);
}
```

三条出口按 `errno` 分流，只有 `ENOENT` 那条带了 `errdetail` 与 `errhint`，因为它是唯一"用户大概率能自己修好"的情况。另外两条只给一句话：`EACCES` 是权限位问题，其余（比如路径中间某个目录不存在、路径过长）归到 `Can not access`。

注意这里检查的是 `X_OK` 而不是 `R_OK`：脚本要被执行，光可读不够。而 `popen` 实际调的是 `/bin/sh -c`，所以严格说 `X_OK` 对脚本文件本身并非必需（`sh script.sh` 只要能读就行）——这个检查比实际需要更严，代价是"可读但不可执行"的脚本会被拒。这是一条**宁可错杀**的检查。

`proc_exit(1)` 在这里同样是死代码：三条 `ereport(ERROR)` 都发生在预加载期，都会被提升成 `FATAL`，而 `FATAL` 自己就会走 `proc_exit`。

<figure class="wiki-viz" data-viz="pgsodium-init-exits" data-kind="flow-chart" data-title="预加载与非预加载两条出口，以及取钥阶段的四条失败路径"></figure>

### 第八步：popen 与 getline 的一次往返

`popen(getkey_script, "r")` 起一个子 shell、把脚本的标准输出接到一个 `FILE *` 上。失败（返回 NULL）说明 fork 或管道建立不起来，报 `could not launch shell command from` 后退出。

然后 `getline(&secret_buf, &secret_len, fp)` 读**第一行**。这里的关键是"只读一行"：脚本可以吐很多东西，pgsodium 只要第一行。示例脚本 `pgsodium_getkey_urandom.sh` 正好只 `cat` 一个文件，`pgsodium_getkey.bat` 也只 `type` 一个文件——它们和这个读取方式是对齐的。

失败（返回 -1）报 `unable to read secret key`。这个分支覆盖了"脚本什么都没输出"与"脚本崩了"两种情况，它们在这里不可区分。

读完之后还有个容易被跳过的动作：`pclose(fp) != 0` 也要报错。`pclose` 的返回值是子进程的退出状态，非 0 意味着脚本以非零码退出。但注意顺序——**`pclose` 在长度检查之后**。也就是说如果脚本吐出 64 个字符然后以退出码 1 结束，你会先过长度检查、再在 `pclose` 上失败。这个顺序不影响正确性（两种都会失败），但影响你看到的错误消息。

### 第九步：剥换行，然后长度必须恰好 64

```c
if (secret_buf[char_read - 1] == '\n')
    secret_buf[char_read - 1] = '\0';
secret_len = strlen (secret_buf);
if (secret_len != 64) { ereport(ERROR, errmsg("invalid secret key")); proc_exit (1); }
```

三步的顺序是"剥一个字节 → 重新量长度 → 判等 64"。为什么用 `strlen` 而不是 `char_read - 1`？因为 `getline` 的返回值可能包含换行，也可能不包含（脚本最后一行没有换行符时），一次减法算不准。`strlen` 是唯一可靠的量法，前提是串里没有内嵌的 `\0`。

这里有一个真实风险：**只剥一个 `\n`**。如果脚本输出的是 CRLF（Windows 的 `type`、某些跨平台脚本、被 `unix2dos` 处理过的文件都会这样），那么剥掉 `\n` 之后串尾还留着一个 `\r`，`strlen` 得到 65，长度检查失败、报 `invalid secret key`。而 65 与 64 只差一个不可见字符，错误消息里又没有任何提示——这是这条检查最容易误导人的地方。

64 这个数字不是随便定的：64 个十六进制字符 = 32 字节 = `crypto_kdf_KEYBYTES`，正是 `crypto_kdf_derive_from_key` 需要的根密钥长度。检查放在 `hex_decode` **之前**，所以非 64 长度的输入根本不会进入解码；而长度对、字符错的输入会由 `hex_decode` 报 `invalid hexadecimal digit`。

### 第十步：hex_decode 只写前 32 字节

```c
pgsodium_secret_key = sodium_malloc (crypto_sign_SECRETKEYBYTES + VARHDRSZ);
if (pgsodium_secret_key == NULL) { ereport(ERROR, ...); proc_exit (1); }
hex_decode (secret_buf, secret_len, VARDATA (pgsodium_secret_key));
```

三件事：

1. **用 `sodium_malloc` 而不是 `palloc`**。`sodium_malloc` 分配的是 libsodium 的"受守卫堆"内存：分配区紧贴页边界结束、紧随其后是一个守卫页（越过末尾立即崩），返回指针之前先放一段金丝雀、若平台支持再加一个守卫页；`mlock` 也会被尝试调用以降低被换出的概率，但文档明确说它可能失败或退化成空操作而不影响返回。代价是它不属于 PostgreSQL 的内存上下文，`pfree` 与内存上下文重置都管不了它——所以这块内存**永远不会被释放**，生命周期就是进程的生命周期。对一个 postmaster 级的单例来说这是正确的取舍。
2. **`VARDATA` 是唯一被用到的偏移**。`hex_decode` 把 32 字节写进 `VARDATA(pgsodium_secret_key)`，也就是跳过 4 字节头之后的位置。这 4 字节头从头到尾没被 `SET_VARSIZE` 写过（见"数据结构"一节），但因为所有读者都只用 `VARDATA` 与固定长度 32，这个"半成品 varlena"从不被当 varlena 解析。
3. **分配 68 只填 32**。`crypto_sign_SECRETKEYBYTES` 是 64、`crypto_kdf_KEYBYTES` 是 32，多出来的 32 字节是纯余量。它不会写溢出（`hex_decode` 只写 32），但也确实是浪费——不影响正确性，只是读代码时容易误以为根密钥是 64 字节。

### 第十一步：零化临时串，密钥进受保护堆

```c
sodium_memzero (secret_buf, secret_len);
free (secret_buf);
elog (LOG, "pgsodium primary server secret key loaded");
```

`sodium_memzero` 是这一段的重点：普通 `memset` 会被编译器优化掉（"这块内存马上就要 `free` 了，写它没有可观察效果"），而 `sodium_memzero` 用一个不会被优化掉的实现强制清零。清的是 `secret_len` 个字节，也就是那 64 个十六进制字符本身。

但要说清它**没有**覆盖什么：`getline` 分配的缓冲区可能比 64 大（`getline` 会为整行扩容），零化的只是前 `secret_len` 字节；而 `hex_decode` 解出来的 32 字节已经写进 `pgsodium_secret_key`，那份是长期保留的。**零化针对的是"明文十六进制串在堆上多待了一会儿"这个窗口**，不是"清除所有副本"。真正的副本在 `sodium_malloc` 那块受保护内存里，它本来就不该被清。

最后的 `elog(LOG, ...)` 是整段唯一的成功信号。它落在服务器日志里，内容是固定字符串、不含密钥。运维排查"根密钥到底读没读到"时，能看的就只有这一行——**没有它，你无法从外部区分"读到了但没打日志"与"根本没跑完"**。

### 第十二步：为什么 ERROR 在预加载期等于拒绝启动

整段代码里 `elog(ERROR)` 与 `ereport(ERROR)` 出现了十几次，每次后面还跟一个 `proc_exit(1)`。要理解这个组合，得看 `errstart` 里那条提升规则：

```c
if (elevel == ERROR)
{
    if (PG_exception_stack == NULL || ExitOnAnyError || proc_exit_inprogress)
        elevel = FATAL;
}
```

`PG_exception_stack` 是"当前进程有没有人接得住这个错误"。postmaster 在跑 `process_shared_preload_libraries()` 时，栈里没有异常处理器——它没有 `PG_TRY`，也没有 back-end 那一层 `sigsetjmp`。于是 `ERROR` 被就地提升成 `FATAL`：报错消息写进日志、`proc_exit` 被调用、postmaster 退出、服务器起不来。

**这就是"初始化失败直接拒绝启动"的全部实现**。它不需要一句显式的 `exit(1)`，靠的是"在错误要被抛出时，没有任何人接住它"。反过来说，如果这段代码跑在普通后端里（比如非预加载路径下的 `sodium_init` 失败），那些 `ERROR` 会被后端主循环的异常栈接住、变成一条返回给客户端的错误——同一个 `elog(ERROR)`，在两种身份下的后果完全不同。

那句 `proc_exit(1)` 则是**为"万一被接住"准备的兜底**：如果将来有人把 `_PG_init` 包进 `PG_TRY`（比如测试代码），`ERROR` 就会正常抛到调用方，`proc_exit` 才第一次真正执行。现在的代码里它永远走不到，但它把"必须退出"这个意图写在了明面上。

## 一次操作里数据怎么变

拿一次真实启动走完：`shared_preload_libraries = 'pgsodium'`，`pgsodium.getkey_script` 没配（走默认路径），运维已经把 `pgsodium_getkey_urandom.sh` 拷成 `$SHAREDIR/extension/pgsodium_getkey` 并 `chmod +x`。

| 步 | 动作 | `sodium_init` 状态 | `label_provider_list` | `getkey_script` | `pgsodium_secret_key` |
|---|---|---|---|---|---|
| 0 | 起点：postmaster 刚起，还没读 `shared_preload_libraries` | 未调用 | 空 | 未注册 | NULL（BSS） |
| 1 | `process_shared_preload_libraries` 把标志置真，`dlopen` 成功，magic 校验通过 | 未调用 | 空 | 未注册 | NULL |
| 2 | `sodium_init()` 返回 0 | 已初始化 | 空 | 未注册 | NULL |
| 3 | `register_label_provider("pgsodium", hook)` | 已初始化 | 1 个节点（TopMemoryContext） | 未注册 | NULL |
| 4 | 判预加载为真，继续 | 已初始化 | 1 个节点 | 未注册 | NULL |
| 5 | `DefineCustomBoolVariable("pgsodium.enable_event_trigger", ..., true, PGC_USERSET)` | 已初始化 | 1 个节点 | 未注册 | NULL |
| 6 | `get_share_path` + `snprintf` 得到 `path`，`DefineCustomStringVariable(..., path, PGC_POSTMASTER)` | 已初始化 | 1 个节点 | `path`（1024 字节 `palloc0`） | NULL |
| 7 | `access(script, X_OK)` 返回 0 | 已初始化 | 1 个节点 | 同 6 | NULL |
| 8 | `popen` 成功，`getline` 读回 65 字节（64 字符 + `\n`） | 已初始化 | 1 个节点 | 同 6 | NULL |
| 9 | 剥 `\n`，`strlen` 得 64，长度检查通过 | 已初始化 | 1 个节点 | 同 6 | NULL |
| 10 | `pclose` 返回 0 | 已初始化 | 1 个节点 | 同 6 | NULL |
| 11 | `sodium_malloc(68)` 成功 | 已初始化 | 1 个节点 | 同 6 | 68 字节，全为 `0xdb` 填充 |
| 12 | `hex_decode` 写 `VARDATA`：前 32 字节变成根密钥 | 已初始化 | 1 个节点 | 同 6 | 偏移 4–35 已填，其余仍是 `0xdb` |
| 13 | `sodium_memzero(secret_buf, 64)` + `free` | 已初始化 | 1 个节点 | 同 6 | 同上 |
| 14 | `elog(LOG, "primary server secret key loaded")`，标志置假，加载结束 | 已初始化 | 1 个节点 | 同 6 | 同上 |

把这张表压成四句话：

**第一步到第三步没有一个字节是可选的**，`sodium_init` 失败就整个进程没了，所以"起点"那一行的 NULL 值在失败路径上永远停在 NULL。

**第四步到第六步是"身份判定 + 注册"**，这三步之后 GUC 已经完整可用（`SHOW pgsodium.getkey_script` 从此刻起就能返回配置值），而 `pgsodium_secret_key` 仍然是 NULL——**GUC 可见性与密钥可用性是两个独立的里程碑**，中间隔着第六步到第十二步那一整段 I/O。

**第七步到第十步全是"和外部世界打交道"**，三次失败机会（`access`、`popen`+`getline`、`pclose`）分别对应"文件不对"、"进程起不来或没输出"、"脚本自己失败了"。这一段是唯一有阻塞的地方——取钥脚本慢，服务器启动就慢。

**第十一步到第十二步是唯一写密钥的两步**，而且写的不是整块：4 字节头不写、后 32 字节不写，只有中间那 32 字节有用。

<figure class="wiki-viz" data-viz="pgsodium-init-key-bytes" data-kind="struct-layout" data-title="pgsodium_secret_key 的 68 字节：4 字节未写的头、32 字节根密钥、32 字节余量"></figure>

### 为什么标签提供者注册在预加载判断之前

因为"能不能校验标签"与"有没有根密钥"是两件独立的事。一个不预加载 pgsodium 的库照样可以贴 `SECURITY LABEL FOR pgsodium ON COLUMN ...`（会失败，因为需要 key），但更重要的是：**校验标签语法这件事本身不需要密钥**。把它放进预加载分支，会导致非预加载部署里所有 `SECURITY LABEL` 都报 `provider is not loaded`，而正确的错误应该是"标签内容不合法"或"缺少密钥"——这两种错误给运维的指引完全不同。

反过来，把根密钥读取放进预加载分支，是因为**每个后端都去跑一遍取钥脚本是不可接受的**：假设每秒新建 10 个连接，脚本是 `head -c 32 /dev/urandom`，那就是每秒 10 次 fork + 磁盘 I/O，而且每次拿到的密钥必须一致（示例脚本靠"文件已存在就不覆盖"来保证），逻辑上很脆。**一次读取、全体继承**是这个设计的基本假设。

### 为什么 GUC 定义必须在 access 之前

因为 `getkey_script` 这个指针的值来自 GUC 机制，而不是来自 `path` 这个局部变量。`path` 只是 `bootValue`（默认值）。如果配置里写了别的路径，`DefineCustomStringVariable` 返回后 `getkey_script` 指向的是配置值；如果不定义就直接 `access(getkey_script)`，读到的是 `NULL`——`access(NULL, X_OK)` 的行为是未定义的，大概率 `EFAULT`，落到 `Can not access getkey script ""` 那条分支上，消息里还是空路径。

所以那三行的顺序是"算默认值 → 定义 GUC（此刻配置值灌进来）→ 用 GUC 的值去探路"，中间任何一步提前或推后都会读错值。

### 为什么非预加载路径不报错

这是最容易被误读的一处。非预加载时 `_PG_init` 静默 `return`，不 `ereport`、不 `elog`、不打任何提示。理由是这个状态**完全合法**：README 明确写着 server managed keys 是可选的，不预加载就自己管密钥，用那些接受显式 `bytea key` 参数的函数即可。

代价是延迟暴露：用户配了 `*_by_id` 系列函数却忘了预加载，错误会在第一次调用时由 `pgsodium_derive_helper` 的 `ERRORIF(pgsodium_secret_key == NULL, "%s: pgsodium_derive: no server secret key defined.")` 报出来。`ERRORIF` 宏把 `__func__` 当作 `%s` 的实参拼进消息，所以 `__func__` 是 `pgsodium_derive_helper`、而消息正文里又手写了 `pgsodium_derive:`——最终看到的是 `pgsodium_derive_helper: pgsodium_derive: no server secret key defined.`，**两个近似的名字挤在一行里，是宏格式加固定前缀的结果，不是打错了**。

## 关键取舍

### 取舍一：初始化失败就让服务器起不来，而不是降级成"扩展不可用"

放弃的是可用性：一份权限位配错的取钥脚本，能让整个 PostgreSQL 实例起不来——不是 pgsodium 不可用，是**所有数据库都不可用**。这个代价很重，生产环境上这意味着一次错误的 `chmod` 就是一次全站故障。

换来的是**不存在"半初始化的密码学扩展"这个状态**。如果允许降级，你会得到一个 `sodium_init` 成功但根密钥为 NULL 的进程：`*_by_id` 全挂、`SECURITY LABEL` 能贴但掩码视图建不出来、部分函数能用部分不能用。这种状态的诊断成本远高于"服务器根本没起来"。**把不确定性挡在启动阶段，是密码学组件里最划算的一笔交易**——起不来至少是明确的。

### 取舍二：根密钥只活在内存里，不落盘、不做备份

放弃的是"重启后密文还能解开"这件事的自动保证。pgsodium 自己一个字节都不持久化，所以数据目录的备份里没有根密钥；换一台机器恢复数据，如果取钥脚本给出的是新随机密钥，历史密文全部解不开，而且**不会报错**——解密会用错误的密钥算 MAC，得到 `invalid message`，看起来像数据损坏。

换来的是**磁盘上没有明文根密钥**这个性质。密钥在 `sodium_malloc` 的受守卫堆里（末尾守卫页立即崩、前面有金丝雀、`mlock` 尽力而为），进程崩溃时内容随进程消失；它不进 WAL、不进表、不进备份。示例脚本把密钥写进 `$PGDATA/pgsodium_root.key` 是**运维的选择**，不是扩展的要求——这一步等于把责任交回给了部署方：你要么自己备份那个文件，要么用 KMS 类脚本让密钥永远不落本地盘。**"扩展不碰密钥的持久化"这条边界，让安全模型可以被清晰地画出来**。

### 取舍三：`popen` 同步执行脚本，而不是异步或缓存

放弃的是启动时间的可预测性。脚本里如果写了一个网络请求（AWS KMS、GCP KMS、Doppler 那几个示例都是），postmaster 就要等那个请求返回才继续启动。网络慢、凭据过期、DNS 超时，全都表现为"数据库启动卡住"。

换来的是**根密钥在服务器开始服务之前一定就位**。异步取钥意味着存在一个"服务器已在监听但根密钥还没到"的窗口，那段时间里任何 `*_by_id` 调用都会失败——而且失败得不确定。同步阻塞把这个问题消灭在启动期：要么启动完成且密钥就位，要么根本没启动。**用一段可观测的启动延迟，换掉一个不可观测的运行期竞态**。

### 取舍四：用 `crypto_sign_SECRETKEYBYTES` 分配 68 字节而只用 32

放弃的是"内存用量精确"。每个进程多占 36 字节（32 字节余量加 4 字节头），量级可以忽略，但它让代码读起来有一个说不通的数字：为什么是签名密钥的长度？

换来的是……实话说，这里没有换到明显的好处。它更像是从签名密钥那段代码复制过来时没改常量。真正需要的是 `crypto_kdf_KEYBYTES` 加 `VARHDRSZ`，也就是 36 字节。**这条取舍的诚实结论是：它是历史遗留，不是设计**。写在这里是因为读者一定会疑惑，而把它说成"预留扩展空间"是在编理由——代码里没有任何地方读那 32 字节。

## 边界与常见误解

**误解一：以为 `pgsodium_secret_key` 是一个合法的 `bytea` 值。** 它是一个 `bytea *` 类型的指针，但**长度头从来没被 `SET_VARSIZE` 写过**——整个 `pgsodium.c` 里没有一处 `SET_VARSIZE`。任何对它调用 `VARSIZE` / `VARSIZE_ANY` 的代码都会读到 `sodium_malloc` 留下的填充字节，得到一个荒谬的长度。它之所以能工作，是因为唯一的消费者 `pgsodium_derive_helper` 只用 `PGSODIUM_UCHARDATA`（也就是 `VARDATA`）取数据指针、并显式传 32 字节长度。**类型是 `bytea *`，用法是"带 4 字节前置偏移的裸缓冲区"**，这两件事不一样。

**误解二：以为 `_PG_init` 只会被调用一次。** 在 Unix 上，预加载时 postmaster 调一次，之后 `fork` 出来的后端继承全局变量、不再调用；某个后端如果不是从 postmaster 继承（比如 `session_preload_libraries` 或第一次解析 `$libdir/pgsodium`），会在自己的进程里调第二次。在 Windows 上（`EXEC_BACKEND`），**每个后端 `exec` 之后都不继承任何状态**，`launch_backend.c` 会显式再跑一遍 `process_shared_preload_libraries()`，于是 `_PG_init` 在每个后端里都完整执行一次——包括重新 `popen` 一次取钥脚本。所以"启动时读一次密钥"这句话在 Windows 上不成立。这个差异不是 pgsodium 造成的，是两种进程模型的直接后果。

**误解三：以为 `elog(ERROR)` 之后那行 `return` / `proc_exit(1)` 有用。** 它们在预加载路径上都是死代码。`elog(ERROR)` 走 `errfinish`，不返回；而在 postmaster 里 `PG_exception_stack` 为空，`errstart` 会把 `ERROR` 提升成 `FATAL`，`FATAL` 自己就调到 `proc_exit`。这些行只在一个场景下有意义：有人把 `_PG_init` 包进 `PG_TRY`，让 `ERROR` 变成可捕获的——那时的 `proc_exit` 才第一次执行。**读这段代码时不要以为存在"ERROR 被接住然后继续往下走"的路径**。

**误解四：以为配了 `pgsodium.getkey_script` 就一定会用它。** 会用它，但前提是 pgsodium 在预加载期被加载。这个 GUC 的 context 是 `PGC_POSTMASTER`，`SetConfigOption` 对它只在启动阶段生效；而且 `DefineCustomStringVariable` 只在预加载分支里执行，非预加载时这个变量**根本没被注册过**——你在 `postgresql.conf` 里写它，PostgreSQL 只会把它当成一个自定义占位符存着，`SHOW pgsodium.getkey_script` 会返回那个文本值，但 pgsodium 从来不会去读它。**"能 SHOW 出来"不等于"被实现了"**，这是自定义 GUC 的通用陷阱。

**误解五：以为默认路径会被 `make install` 装好。** 不会。Makefile 只写了 `DATA = $(wildcard extension/*--*.sql)`，`getkey_scripts/` 目录不在 `DATA` 里、也不在 `EXTRA_CLEAN` 之类的安装目标里。默认路径 `$SHAREDIR/extension/pgsodium_getkey` 是一个**约定位置**，把脚本放到那里是部署步骤，不是安装步骤。而且这个默认名**没有后缀**，仓库里给的却是 `.sh` 和 `.bat`——直接 `cp getkey_scripts/pgsodium_getkey_urandom.sh $SHAREDIR/extension/pgsodium_getkey` 才对得上。

**误解六：以为长度检查 64 就是"密钥 64 字节"。** 64 是**十六进制字符数**，`hex_decode` 之后是 32 字节，正好是 `crypto_kdf_KEYBYTES`。而分配给它的缓冲区是 `crypto_sign_SECRETKEYBYTES + VARHDRSZ` = 68 字节，其中只有中间 32 字节被写。三个数字（64 字符 / 32 字节 / 68 字节缓冲）互不相同，混起来就会得出"根密钥是 64 字节"或"缓冲区刚好装满"这类错误结论。

**误解七：以为取钥失败的错误消息能告诉你是哪里错了。** 只有 `access` 那三条出口带细节（`ENOENT` 有 `errdetail` 与 `errhint`，`EACCES` 只说 permission denied）；`popen`、`getline`、长度检查、`pclose` 四条都只有一句话：`could not launch shell command from`、`unable to read secret key`、`invalid secret key`、`could not close shell command`。其中 `invalid secret key` 尤其含糊——它同时覆盖"长度不是 64"、"多了个 `\r`"、"脚本输出了别的东西"三种情况，而错误消息里没有长度、没有内容。**排查这一段只能靠手工跑一遍脚本看输出**。

**误解八：以为标签提供者注册要看 `CREATE EXTENSION`。** 不看。`register_label_provider` 在 `_PG_init` 里、在预加载判断之前，所以只要库被加载过（哪怕只是因为某个会话调用了 `$libdir/pgsodium` 里的函数），`pgsodium` 这个 provider 就已经在 `label_provider_list` 里了。这意味着 `SECURITY LABEL FOR pgsodium ON COLUMN ...` 的语法校验**在扩展 SQL 脚本执行之前就已经生效**——校验通过不代表扩展装好了，只代表语法对。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgsodium.c` | `_PG_init` | 全部初始化流程：sodium_init、挂标签钩子、判预加载、两个 GUC、取钥、落密钥 |
| `src/pgsodium.c` | `sodium_init` | 第一句无条件调用，返回 -1 即 `elog(ERROR)`，预加载期等价拒绝启动 |
| `src/pgsodium.c` | `register_label_provider` | 把 `pgsodium_object_relabel` 挂进 TopMemoryContext 的 provider 链表 |
| `src/pgsodium.c` | `pgsodium_object_relabel` | 按 classId 与 objectSubId 分派表/列/角色，只比 `pg_strncasecmp` 前缀 |
| `src/pgsodium.c` | `pgsodium_secret_key` | 全局 `bytea *`，`sodium_malloc` 分配 68 字节，只写前 32 字节密钥 |
| `src/pgsodium.h` | `PG_GETKEY_EXEC` | 宏定义为 `"pgsodium_getkey"`，拼出默认脚本路径的后半段 |
| `src/pgsodium.h` | `pgsodium_secret_key` | `extern PGDLLEXPORT` 声明，供同库其它 `.c` 读取 |
| `src/pgsodium.h` | `pgsodium_derive_helper` | 唯一消费根密钥的函数，`ERRORIF` 检查空密钥后调 KDF |
| `extension/pgsodium--1.0.0.sql` | `pgsodium_randombytes_random` | `AS '$libdir/pgsodium', '...'` 绑定方式，说明 SQL 层只做符号名映射 |
| `extension/pgsodium--1.0.0.sql` | `pgsodium_crypto_secretbox_keygen` | 同上，C 入口按 `PG_FUNCTION_INFO_V1` 暴露，算法全在 libsodium |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `pgsodium.enable_event_trigger` | SQL 侧通过 `current_setting` 读这个 GUC，C 变量本身无人读 |
| `extension/pgsodium--3.1.8--3.1.9.sql` | `trg_mask_update` | 事件触发器函数，`current_setting(...) <> 'on'` 时跳过掩码重建 |
| `getkey_scripts/pgsodium_getkey_urandom.sh` | `KEY_FILE` | 示例脚本把根密钥持久化到 `$PGDATA/pgsodium_root.key` |
| `getkey_scripts/pgsodium_getkey_urandom.sh` | `PGDATA` | 脚本用数据目录定位密钥文件，说明持久化责任在部署方 |

## 参考

- [pgsodium 官方仓库](https://github.com/michelp/pgsodium)：本文所有符号的出处，`src/pgsodium.c` 的 `_PG_init` 覆盖了整条初始化路径。
- [pgsodium README 的 Server Key Management 一节](https://github.com/michelp/pgsodium#server-key-management)：`shared_preload_libraries`、`pgsodium.getkey_script` 与"根密钥 SQL 不可见"三条说法的上游原文，与本文的 `process_shared_preload_libraries_in_progress` 判断逐条对得上。
- [libsodium 文档：密钥派生](https://doc.libsodium.org/key_derivation)：`crypto_kdf_KEYBYTES` 为 32、`context` 必须 8 字节、单根密钥可派生 2 的 64 次方个子密钥的上游说明，解释本文"64 个十六进制字符 = 32 字节"的换算。
- [libsodium 文档：受保护内存](https://doc.libsodium.org/memory_management)：`sodium_malloc` 的守卫页、金丝雀与 `0xdb` 填充，以及"必须先 `sodium_init`"这条前置条件；`sodium_memzero` 不被优化掉的语义。对应本文第十步与第十一步。
- [PostgreSQL 文档：shared_preload_libraries](https://www.postgresql.org/docs/current/runtime-config-client.html#RUNTIME-CONFIG-CLIENT-PRELOAD)：预加载的时机与"库在每个后端各加载一次"的说明，对应本文第四步与误解二。
- [PostgreSQL 源码 seclabel.c](https://github.com/postgres/postgres/blob/master/src/backend/commands/seclabel.c)：`register_label_provider` 与 `label_provider_list` 的实现，解释本文第三步的 TopMemoryContext 归属。

## 与主核 / AI 的关系

主核的扩展加载目前只有"注册函数指针"这一步，没有"加载期做 I/O"的设计。对照这一页，五条工程启示：

1. **初始化里的"两次身份"要靠一个显式标志，不要靠猜。** `process_shared_preload_libraries_in_progress` 是一个由宿主提供、只在特定调用栈内为真的布尔量，pgsodium 用它把"启动期"与"运行期"劈开。让 agent 写插件初始化时，如果它开始猜"我现在是不是在启动阶段"（比如检查某个全局指针是否为空），那就是该引入显式标志的信号——猜出来的判据一定会在某个平台或某个调用路径上失效。

2. **没有返回通道时，异常就是唯一的上报方式，而它在启动期等于致命。** `void _PG_init(void)` 决定了错误只能抛，抛出去没人接就等于退出。这类代码里所有 `return` / `proc_exit` 都是死的，agent 生成这类代码时容易把它们写成"优雅降级"的样子，实际一行都不执行——**读别人的初始化代码时，先把"哪些行真的会执行"标出来**。

3. **默认值要在使用它之前注册，否则配置值看不见。** `DefineCustomStringVariable` 那一行把配置值灌进指针，`access` 必须排在它后面。这是一条通用的顺序约束：任何一个"有默认值、可被外部覆盖"的参数，读它之前必须完成注册。给 agent 定这类流程时，顺序要写进规格，不能只说"读配置"。

4. **安全边界要落在"哪段代码在哪个进程里跑"，不是落在权限表上。** 根密钥 SQL 不可见，靠的不是 `REVOKE`，而是"这个全局变量没有被任何 SQL 函数导出"。这类边界在代码 review 时极难发现（没有权限语句可查），只能靠"谁读了这个变量"来确认。**让 agent 审查安全边界时，要问"这个值有没有一条通往 SQL 的路径"，而不是"有没有 GRANT"**。

5. **同一段初始化在两种平台上的执行次数可以不同。** Unix 的 `fork` 让全局变量被继承，Windows 的 `EXEC_BACKEND` 让每个后端重跑一遍，于是"启动时读一次"变成了"每个连接读一次"。任何带 I/O 或带副作用的初始化，都必须假设"它可能被调用多次"，并且做到幂等——pgsodium 这里其实不幂等（每跑一次就 `sodium_malloc` 一块新的、旧的泄漏），只是因为进程模型让它恰好不会重复跑。**这是"侥幸正确"，不是"设计正确"，agent 复制这种模式时要补上幂等判断**。
