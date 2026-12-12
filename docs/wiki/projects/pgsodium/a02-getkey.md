---
project: pgsodium
feature: getkey
title: getkey 脚本：一次 popen 往返怎么把根密钥搬进内存
page_type: feature
schema_version: 2
refs:
  - path: src/pgsodium.c
    symbols: [_PG_init, getkey_script, popen, getline, hex_decode, sodium_memzero]
  - path: src/pgsodium.h
    symbols: [PG_GETKEY_EXEC, pgsodium_secret_key, pgsodium_derive_helper]
  - path: getkey_scripts/pgsodium_getkey_urandom.sh
    symbols: [KEY_FILE, PGDATA, od]
  - path: getkey_scripts/pgsodium_getkey_gcp.sh
    symbols: [ROOT_KEY_FILE, KEYRING, gcloud]
  - path: Dockerfile
    symbols: [pgsodium_getkey, chmod]
---

# getkey 脚本：一次 popen 往返怎么把根密钥搬进内存

## 先讲个场景

你要给一套已经在跑业务的 PostgreSQL 上透明列加密。安全评审给出的第一条要求是：**根密钥不能出现在数据库里，也不能出现在配置文件里**。于是你写了一小段脚本，让它去 KMS 取回 32 字节、打印成 64 个十六进制字符，然后把它拷到 `$SHAREDIR/extension/pgsodium_getkey`，`chmod +x`，重启。

重启失败了。日志里只有一行：`invalid secret key`。没有长度、没有内容、没有说哪一行不对。

这就是 `getkey` 这条路径的日常。它不复杂——整段代码不到 60 行，主要动作只有四个：探路、起进程、读一行、解码。但它把三件性质完全不同的事缝在了一起：**一个文本协议**（脚本的标准输出必须是恰好 64 个十六进制字符的一行）、**一次进程创建**（`popen` 起 `/bin/sh -c`，脚本在子进程里跑）、**一块受保护内存的分配**（`sodium_malloc`，进程级单例）。缝口上的每个接缝都会失败，而失败消息全都短得让人没法定位。

更麻烦的是这些接缝里有一半**不在 pgsodium 里**：脚本自己怎么取钥、`$PGDATA` 有没有值、脚本的工作目录是哪里、输出末尾有没有换行——这些由运维和 PostgreSQL 的启动流程决定，pgsodium 只负责"读第一行、要求长度 64、解码前 32 字节"。

这一页讲的就是这条缝：`access` 为什么查的是 `X_OK` 而不是 `R_OK`、`popen` 起的子 shell 继承了哪个工作目录、`getline` 读回来的 65 字节里被谁改了哪一字节、`hex_decode` 明明会跳过空白为什么长度检查还算错、以及为什么 `pclose` 的报错里印的是一个你根本没配过的脚本名。看完之后你会明白：**这条路径的健壮性不来自 pgsodium 的检查，而来自"把脚本当成一个必须严格守约的外部程序"这个前提**。

## 一句话职责

`_PG_init` 在预加载期用 `popen(getkey_script, "r")` 起一个子 shell 执行运维提供的取钥脚本，用 `getline` 只读它标准输出的**第一行**，剥掉一个尾换行后要求 `strlen` 恰好 64，再用 `hex_decode` 把 64 个十六进制字符解成 32 字节写进 `sodium_malloc` 分配的 `pgsodium_secret_key` 的 `VARDATA` 位置，最后 `sodium_memzero` 加 `free` 掉那行临时文本；任何一步不成，`ereport(ERROR)` 在预加载期被提升为 `FATAL`，服务器不启动。

## 机制是什么

### 它解决什么

一个具体问题：**根密钥必须由外部提供，但使用方是一个不允许有配置文件的 C 扩展**。

pgsodium 想要的东西很明确：32 字节，进程级，只读，SQL 不可见。问题在于这 32 字节从哪来。写进 `postgresql.conf`？那等于把密钥放进版本库和 `pg_settings`。写进数据目录的文件？那等于让任何能读 `$PGDATA` 的人拿到密钥。硬编码进二进制？那等于所有部署共用一把。

脚本是这三条之外唯一剩下的形状。它把一个**可替换的取钥动作**压缩成一个**文本协议**：标准输出第一行、64 个十六进制字符、退出码 0。协议足够窄，窄到可以用 `head -c 32 /dev/urandom | od | tr` 实现，也可以窄到用 `gcloud kms decrypt` 实现，甚至可以窄到让一台硬件安全模块的 Python SDK 吐出来。pgsodium 不需要知道脚本里是什么，只需要它守约。

这个协议还顺手给了两件东西：

1. **失效是启动期的，不是运行期的**。脚本挂了、路径错了、权限不对，全都发生在 `_PG_init` 里。预加载期没有异常处理器，`ERROR` 被就地提升成 `FATAL`，postmaster 直接退出。所以不存在"服务器起来了但密钥是坏的"这个中间态。
2. **密钥从不经过 PostgreSQL 的配置系统和 SQL 层**。它从子进程的标准输出直接进父进程的堆，再进一块受保护内存，全程不落在任何 PostgreSQL 管理的数据结构里。

### 它不解决什么

- **不验证密钥的质量**。长度对、字符合法，它就收。全部 64 个字符都是 `0` 也能过——那是 32 个零字节的根密钥，之后每个派生密钥都是可预测的。这不是疏漏，而是协议边界：pgsodium 无法区分"随机"与"看起来像随机"。
- **不做持久化、不做一致性检查**。两次启动拿到两把不同的根密钥，pgsodium 不会警告。历史密文解不开时你看到的是 `invalid message`（MAC 校验失败），看起来像数据损坏。保持一致是脚本的责任——`pgsodium_getkey_urandom.sh` 靠"文件已存在就不覆盖"来做到这点。
- **不管脚本用什么解释器**。在 Unix 上 `popen` 一律走 `/bin/sh -c`，`#!/bin/bash` 那一行在这里不起决定作用。用 bash 专有语法（`[[ ]]`、`${VAR:-default}`）的脚本能跑，是因为 `/bin/sh` 在多数发行版上指向 bash 或 dash 的兼容实现，不是因为 shebang 生效了。
- **没有重试、没有超时、没有并发控制**。脚本卡在网络上，postmaster 就卡在那里等，没有超时保护。这是同步设计（见"关键取舍"）。

### 上下游是谁

- **上游**：`pgsodium.getkey_script` 这个 `PGC_POSTMASTER` 级 GUC 决定跑哪个文件；`postgresql.conf` 或命令行 `-c pgsodium.getkey_script=...` 提供值；不配则用 `$SHAREDIR/extension/pgsodium_getkey`。
- **上游之上游**：`process_shared_preload_libraries()` 把 `process_shared_preload_libraries_in_progress` 置真，才让这段代码有机会执行；`ChangeToDataDir()` 在它之前把 postmaster 的工作目录切进数据目录，这决定了子 shell 的 `pwd` 是什么。
- **下游**：`pgsodium_secret_key` 被 `pgsodium_derive_helper` 读走，进而服务 26 处调用点——25 个 `*_by_id` 函数加 `pgsodium_derive` 本身，分布在 `aead.c`（4）、`ipcrypt.c`（8）、`hmac.c`（4）、`secretbox.c`（2）、`hash.c`（2）、`auth.c`（2）、`stream.c`（3）、`derive.c`（1）。
- **不受控的一侧**：`getkey_scripts/` 下的六个示例脚本。它们不参与编译、不进 `DATA`、`make install` 一个都不装。它们只是六份"协议该怎么守"的范本。

<figure class="wiki-viz" data-viz="pgsodium-getkey-sequence" data-kind="sequence-diagram" data-title="从 _PG_init 到脚本标准输出的一次 popen 往返：谁在哪个进程里"></figure>

## 数据结构长什么样

只看与取钥有关的六个局部变量、两个文件级变量和三块内存，它们的归属各不相同——这是理解整段代码的关键。

| 名字 | 类型 | 谁分配 | 谁释放 | 存活到哪一刻 |
|---|---|---|---|---|
| `path` | `char *`（指向 `MAXPGPATH` 字节） | `palloc0(MAXPGPATH)` | 从不释放 | 进程生命周期（GUC 的 `boot_val` 指着它） |
| `sharepath` | `char[MAXPGPATH]`（栈上数组） | 栈 | 函数返回时自动 | `_PG_init` 返回之前 |
| `getkey_script` | `static char *` | GUC 机制 | 从不释放 | 进程生命周期 |
| `secret_buf` | `char *` | `getline`（libc `malloc`） | 代码里的 `free` | 从 `getline` 返回到 `sodium_memzero` 之后 |
| `secret_len` | `size_t` | 栈 | — | 函数返回 |
| `char_read` | `size_t` | 栈 | — | 函数返回 |
| `fp` | `FILE *` | `popen` | `pclose` | 从 `popen` 到 `pclose`（失败分支上不关） |
| `pgsodium_secret_key` | `bytea *` | `sodium_malloc` | 从不释放 | 进程生命周期 |

`path` 与 `getkey_script` 常常指向同一块内存（没配 GUC 时，`bootValue` 就是 `path`），但这是巧合不是设计：配了 `postgresql.conf` 之后 `getkey_script` 指向 GUC 自己 `guc_strdup` 出来的副本，`path` 那块 1 KB 就变成了纯粹的垃圾。它不能 `pfree`，因为 GUC 的 `boot_val` 指针还指着它。

`secret_buf` 是这一页唯一有"生命周期终点"的缓冲区。注意它的来源：`getline` 在 `*lineptr == NULL && *n == 0` 时会自己 `malloc`。所以 `char *secret_buf = NULL; size_t secret_len = 0;` 这两行初始化不是风格，是**协议的一部分**——传一个非 NULL 的指针进去就变成"用你的缓冲区，容量是 `*n`"，而 `getline` 在装不下时会 `realloc`，那块内存必须来自 `malloc`，不能来自 `palloc`。

### 文本形态的三次变形

同一个密钥在这条路径上有三种表示，长度分别是 65、64、32：

| 阶段 | 载体 | 字节数 | 说明 |
|---|---|---|---|
| `getline` 返回后 | `secret_buf` | 65（脚本带换行）或 64（不带） | 含尾换行；`char_read` 是这次读到的字节数 |
| 剥换行 + `strlen` 后 | `secret_buf` | 64 | `secret_len` 被重写成 `strlen` 的结果 |
| `hex_decode` 之后 | `pgsodium_secret_key` 的 `VARDATA` | 32 | 64 个十六进制字符 = 32 字节 |

三个数字对应三种计量单位：字节、字符、半字节对。`od -A n -t x1 | tr -d ' \n'` 出来的串**不带尾换行**（`tr` 把换行删了），所以走的是 64 那条路；`gcloud kms decrypt --plaintext-file -` 输出的明文通常带尾换行，走的是 65 那条路。两条路都必须能过，这也是为什么剥换行那一步是"有条件执行"的（`if (secret_buf[char_read - 1] == '\n')`），而不是无条件砍掉最后一个字节。

### 八个失败点与它们的消息

`_PG_init` 里有八处 `ereport(ERROR)`（另有 `sodium_init` 失败时的一处 `elog(ERROR)`，不在取钥路径上），消息长度全都只有一行，但带的信息量差别很大：

| 触发条件 | 消息 | 带 `errdetail`/`errhint` | 消息里印的是哪个路径 |
|---|---|---|---|
| `access` 失败且 `errno == ENOENT` | `The getkey script "%s" does not exists.` | 两个都有 | `getkey_script`（真实值） |
| `access` 失败且 `errno == EACCES` | `Permission denied for the getkey script "%s"` | 都没有 | `getkey_script`（真实值） |
| `access` 失败且其它 `errno` | `Can not access getkey script "%s"` | 都没有 | `getkey_script`（真实值） |
| `popen` 返回 NULL | `%s: could not launch shell command from` | 都没有 | `getkey_script`（真实值） |
| `getline` 返回 -1 | `unable to read secret key` | 都没有 | 不印路径 |
| `strlen != 64` | `invalid secret key` | 都没有 | 不印路径 |
| `pclose != 0` | `%s: could not close shell command` | 都没有 | `PG_GETKEY_EXEC`（编译期常量） |
| `sodium_malloc` 返回 NULL | `%s: sodium_malloc() failed` | 都没有 | `PG_GETKEY_EXEC`（编译期常量） |

最后两行是这张表里唯一值得停下来看的地方：它们印的是宏 `PG_GETKEY_EXEC`，也就是字符串字面量 `"pgsodium_getkey"`，而不是实际执行的 `getkey_script`。**你把脚本配到 `/opt/getkey.sh` 并在那里失败，报错里会印一个叫 `pgsodium_getkey` 的名字**——那个文件可能压根不存在。这两条消息是照着默认路径写的，改配置的人会在这里被误导一次。

`popen` 那条还漏了宾语：`"%s: could not launch shell command from"` 以介词结尾，句子没说完。它想说的应该是 "from <path>"，但 `%s` 已经被 `getkey_script` 用掉了。

<figure class="wiki-viz" data-viz="pgsodium-getkey-exits" data-kind="flow-chart" data-title="八个出口：探路三条、管道两条、长度一条、收尾两条"></figure>

## 怎么实现的

### 第一步：脚本路径来自 GUC，而不是编译期常量

真正被执行的路径是 `getkey_script` 这个变量，它在 `DefineCustomStringVariable("pgsodium.getkey_script", ..., &getkey_script, path, PGC_POSTMASTER, ...)` 这一行之后就等于"配置值或默认值"。`path` 只是 `bootValue`。

这一步的顺序不可交换，但理由和"先定义再读"这种泛泛之谈不同：`DefineCustomStringVariable` 的第五个参数传的是 `path`，而 GUC 机制在这一行**内部**要把 `path` 的副本存成 `boot_val`，同时把占位符里堆着的配置值重放到真变量上。所以这一行返回之后，`getkey_script` 指向的是配置值（如果配了）或 `path` 本身（如果没配）。这行之前的任何读取都拿到 `NULL`。

`PGC_POSTMASTER` 这个级别决定了改动脚本路径必须重启。`SET pgsodium.getkey_script = ...` 会直接报错；`ALTER SYSTEM SET` 加 `pg_reload_conf()` 也不会让 postmaster 重新读它。运维上这意味着"换脚本 = 一次重启"，而重启是这个扩展最贵的动作。

### 第二步：默认路径谈不上"默认存在"

```c
get_share_path (my_exec_path, sharepath);
snprintf (path, MAXPGPATH, "%s/extension/%s", sharepath, PG_GETKEY_EXEC);
```

`PG_GETKEY_EXEC` 是 `"pgsodium_getkey"`，**没有后缀**。而仓库里给的脚本叫 `pgsodium_getkey_urandom.sh`、`pgsodium_getkey_gcp.sh`……一个都对不上。Makefile 只有 `DATA = $(wildcard extension/*--*.sql)`，`getkey_scripts/` 整个目录不在任何安装目标里。

所以默认路径是一个"约定位置"：你得自己决定拷哪个脚本、拷成什么名字、给什么权限位。仓库自己的 `Dockerfile` 就是这么做的——`cp` 成 `pgsodium_getkey`、`chmod +x`、再 `cp` 一份到 `/getkey` 供 `psql.sh` 通过 `-c pgsodium.getkey_script=/getkey` 指过去。**"能装好"和"能跑"之间隔着一次手动的 `cp`**。

顺带一个细节：`snprintf` 的返回值没被检查。`sharepath` 加 `/extension/` 加 `pgsodium_getkey` 的长度远小于 `MAXPGPATH`（1024），所以截断不会发生。但如果哪天有人把 `PG_GETKEY_EXEC` 改成一段长路径，这里会静默截断，然后 `access` 的 `ENOENT` 把一个"路径太长"伪装成"文件不存在"。

### 第三步：`access(X_OK)` 比 `popen` 实际需要更严

`access(getkey_script, X_OK)` 查的是"能不能执行"。但 `popen` 实际做的事是 `fork` 一个 `/bin/sh`、让 shell 去执行这个路径。对一个有 shebang 的脚本，`sh` 只需要**读**权限就够了——它自己会按 shebang 找解释器。所以 `X_OK` 是一条比实际需要更严格的检查：一个 `chmod 644` 的脚本可以正常手动跑，但会被 pgsodium 用 `EACCES` 拒掉。

这条检查还漏了一类情况：**路径存在、可执行、但不是脚本**。一个编译出来的二进制、一个目录、一个空文件，`access(X_OK)` 都会通过。目录会在 `popen` 阶段变成 `sh: 0: cannot open ...: Is a directory`，走"读不到"那条；空文件会执行成功但输出为零字节，同样走"读不到"。所以 `X_OK` 只是第一道粗筛，真正的判定发生在"读到 64 个字符"那里。

三条 `errno` 分支里只有 `ENOENT` 带了 `errdetail` 和 `errhint`，因为它是唯一"用户大概率能自己修好"的情况。另外两条只给一句话。而 `errno` 在 `access` 失败后**没有立刻被保存**——三条 `ereport` 之间没有别的系统调用，所以直接读 `errno` 是安全的；但这个安全性依赖于"`ereport` 的宏展开里不调系统调用"这个隐含前提，属实现细节。

### 第四步：`popen` 起的子 shell 继承的是数据目录

这一条最容易误解，也最能解释示例脚本为什么那么写。

`popen(getkey_script, "r")` 的语义是：起一个 `/bin/sh -c <command>` 子进程、把它的标准输出接到一个 `FILE *` 上（glibc 的实现会尽量走 `posix_spawn`，退化成 `fork` + `dup2` + `execl`，但克隆重定向这一套动作是一样的）。子进程继承父进程的**全部**环境，包括工作目录。

而 postmaster 在调 `process_shared_preload_libraries()` 之前已经做过 `ChangeToDataDir()`——`chdir(DataDir)`。所以：

- 子 shell 的 `pwd` 是 **`$PGDATA`**；
- 示例脚本里那句 `HERE=\`pwd\`` 拿到的就是数据目录，于是 `ROOT_KEY_FILE` 默认落到 `$PGDATA/pgsodium_encrypted_root.key`。

这解释了一个看起来很奇怪的设计：`pgsodium_getkey_gcp.sh` 用 `pwd` 而不是 `$PGDATA` 来定位加密密钥文件。它之所以能work，靠的是**另一个仓里另一个函数的调用顺序**（`postmaster.c` 里 `ChangeToDataDir()` 在 `process_shared_preload_libraries()` 之前）。这是跨仓库的隐式契约，读 pgsodium 源码永远看不出来。

同一件事的另一面是 `$PGDATA` 这个环境变量**不是 postmaster 设的**。PostgreSQL 服务端源码里没有任何一处 `setenv("PGDATA", ...)`；`postgres -D /data` 只是把路径存进 `DataDir` 全局变量。设这个环境变量的两处都在前端工具里：`pg_ctl` 的 `-D` 分支（`setenv("PGDATA", pgdata_D, 1)`）和 `initdb`。所以：

- 用 `pg_ctl -D ... start` 启动 → `$PGDATA` 有值，`pgsodium_getkey_urandom.sh` 的 `KEY_FILE=$PGDATA/pgsodium_root.key` 正常；
- 直接在 shell 里 `postgres -D /data` 且环境里没有 `PGDATA` → `$PGDATA` 为空，`KEY_FILE` 变成 `/pgsodium_root.key`，脚本会往**根目录**写文件，通常因为权限失败而 `head` 的输出重定向失败，`cat` 一个不存在的文件，标准输出为空，最终报 `unable to read secret key`；
- 容器里由 entrypoint 设了 `ENV PGDATA=...`（pgsodium 自己的 `Dockerfile` 就有这一行）→ 子进程继承，正常。

**同一个脚本在三种启动方式下行为不同，而错误消息全一样。** 这是这条路径最难查的一类故障。

### 第五步：`getline` 只读第一行，这是协议而不是巧合

`getline(&secret_buf, &secret_len, fp)` 的语义是"读到下一个换行或 EOF"，而不是"读一行"——它会把换行一起放进缓冲区。所以脚本可以输出任意多行，只有第一行被看见，其余留在管道里，随 `pclose` 一起丢弃。

这个选择带来一个不明显的后果：**脚本的其余输出没人读**。管道的内核缓冲区通常只有 64 KB，脚本在前 64 KB 之内可以随便写（写完就返回，数据躺在缓冲区里）；一旦超过，`write` 就会阻塞——而读端只有一个从不开读的 `FILE *`。真正的转折在 `pclose`：它先关掉读端再 `wait` 子进程，于是那个还在阻塞的 `write` 会拿到 `EPIPE`（默认动作是 `SIGPIPE` 杀掉子进程），`pclose` 的返回值就不再是 0。对"输出 64 个字符然后退出"的脚本无影响；对"边解密边把大段 JSON 打到 stdout"的脚本，失败点会跑到 `could not close shell command` 上。

`getline` 的失败返回是 `-1`，但 `char_read` 声明成了 `size_t`。比较 `(char_read = getline(...)) == -1` 里，`-1` 被转换成 `SIZE_MAX` 再比，结果仍然为真——这段代码靠的是 C 的隐式转换规则，而不是"返回值是负数"这个语义。读的时候容易以为这里有个类型 bug，其实没有。

`getline` 失败分支还有一个被漏掉的资源：`fp` 没有被 `pclose`。管道读端、写端的 fd、子进程的僵尸状态全都留给了 `_PG_init` 的退出路径。在预加载期这不重要（`FATAL` 直接 `proc_exit`，内核回收一切），但如果这段代码被搬到一个能继续运行的上下文里，这就是一个每次失败泄漏三个 fd 的洞。

### 第六步：Windows 上那段自带的 `getline` 替身

文件开头有一段 `#ifdef _WIN32`：把 `X_OK` 定义成 4、`access` 定义成 `_access`，再手写一个 `getline`——`malloc(1024)`、`fgets(buffer, 1023, stream)`、`strlen` 当返回值、把长度写回 `*n`。

这段替身和 POSIX 契约有两处不一致，但都恰好无害：

1. **`*n` 的语义反了**。POSIX 的 `getline` 里 `*n` 是"缓冲区容量"，返回后可能被更新成 `realloc` 之后的新容量；这段替身把 `*n` 写成"读到的字节数"。pgsodium 在 `getline` 返回后立刻用 `strlen(secret_buf)` 覆盖 `secret_len`，所以这个不一致从未被观察到。
2. **上限比缓冲区小一截**。`malloc(1024)` 之后调用的是 `fgets(buffer, BUFFERSIZE - 1, stream)`，也就是 `fgets(buffer, 1023, ...)`——而 `fgets` 自己又只读 `n - 1` 个字符，所以实际上限是 **1022 字节**，不是 1024 也不是 1023。一个输出超过 1022 字符的单行脚本在 Windows 上会被截断，长度检查报 `invalid secret key`；在 Unix 上 `getline` 会自动扩容、读到整行、同样报 `invalid secret key`——两条路径的失败表现一致，但原因不同。

真正的差异在别处：这段替身不检查 `malloc` 是否成功，而 `fgets` 返回 NULL 时它会 `free(buffer)` 再返回 -1，走"读不到"那条。也就是说 Windows 上的 `malloc` 失败会被误报成 `unable to read secret key`。

还有一条不在 pgsodium 里、但会改变行为的：Windows 上 `popen` 这个符号根本到不了 CRT。`postgres.h` 会带进 `port.h`，而 `port.h` 在 `WIN32` 分支里 `#undef popen` 之后重新定义了它——`#define popen(a,b) pgwin32_popen(a,b)`，`pclose` 则直接映射成 `_pclose`。`pgwin32_popen` 做的事只有一件：**把整条命令用一对额外的双引号包起来**，再交给 `_popen`（也就是 `cmd.exe /c`）。所以 Windows 上 `getkey_script` 不能带参数、也不能是 `sh -c` 那种复合命令，它必须是一个能直接被 `cmd.exe` 执行的文件名。

这层转发还顺手解释了 `.bat` 示例为什么能跑：`openssl rand -hex 32 > %KEY_FILE%` 写出来的是 CRLF 文件，`type` 原样吐 64 个字符加 CRLF，而 `_popen` 返回的 `FILE *` 处于**文本模式**，CRT 会把 `\r\n` 翻成 `\n`，于是剥 `\n` 之后正好 64。同一个动作在 POSIX 的 `popen` 上没有这层翻译：`\r` 会被留下，`strlen` 变 65，报 `invalid secret key`。**"同一份脚本在 Windows 上能过、在 Linux 上过不了"，根子就在这一层模式差异上。**

### 第七步：剥一个换行，为什么不够

```c
if (secret_buf[char_read - 1] == '\n')
    secret_buf[char_read - 1] = '\0';
secret_len = strlen (secret_buf);
```

三步：看一眼最后一个字节、是 `\n` 就改写成 `\0`、用 `strlen` 重新量。

为什么要重写而不是直接 `secret_len = char_read - 1`？因为 `char_read` 可能不包含换行（脚本最后一行没有换行符时会这样），也可能包含 `\r\n` 两个字节。一次减法算不准，`strlen` 是唯一可靠的量法——前提是串里没有内嵌的 `\0`（有了就更短，长度检查会失败）。

**只剥一个 `\n`，不剥 `\r`。** 这是这条检查最常咬人的地方。如果脚本输出 CRLF：

- `getline` 读到 `\n` 为止，缓冲区里是 64 个十六进制字符加 `\r\n`；
- 尾字节是 `\n`，被改写成 `\0`；
- `strlen` 得到 65（`\r` 还在）；
- `65 != 64`，报 `invalid secret key`。

65 与 64 只差一个不可见字符，消息里没有长度也没有内容，你只能手工跑一遍脚本、`| od -c` 看末尾。pgsodium 自己没有任何地方处理 `\r`；`Dockerfile` 里那句 `sed -i 's/exit//g'` 是在**去掉脚本里的 `exit`**（大概是怕它让 `popen` 提前收尾），而它作用在 `pgsodium_getkey_urandom.sh` 上其实是个空操作——那份脚本里一个 `exit` 都没有，写 `exit 1` 的是 gcp 与 zmk 两个示例。

注意 `char_read - 1` 这个下标本身没有下界检查。`getline` 的返回值为 0 时（`fgets` 替身读到空行会产生这种情形之外的 0 几乎不可能），`char_read - 1` 在 `size_t` 下变成 `SIZE_MAX`，`secret_buf[SIZE_MAX]` 是一次越界读。代码没防，只因为 `getline` 与 `fgets` 的返回值在实际输入下都不可能是 0。

### 第八步：64 这个数字的三重身份

`secret_len != 64` 这一句里，64 是**十六进制字符数**。`hex_decode` 之后它是 32 字节，正好是 `crypto_kdf_KEYBYTES`，也就是 `crypto_kdf_derive_from_key` 需要的根密钥长度。

三个数字必须分清：

- **64**：检查的长度，单位是字节（ASCII 字符），因为输入是十六进制文本；
- **32**：解码后的字节数，单位是 `unsigned char`；
- **68**：`sodium_malloc(crypto_sign_SECRETKEYBYTES + VARHDRSZ)` 分配的字节数。

检查放在解码**之前**，所以长度不对的输入根本不会进入 `hex_decode`。这个顺序是对的：先做便宜的检查，再让可能抛异常的解码函数接手。

### 第九步：`hex_decode` 只在取第一个 nibble 前跳过空白

这是整条路径里唯一一处"两个检查的计数口径不一致"，值得单独拆开看。

PostgreSQL 的 `hex_decode` 在遇到空格、换行、制表符、回车时会**跳过**它们继续处理，不带任何报错——但这段跳过只出现在"取一对 nibble 的第一个"之前：

```c
if (*s == ' ' || *s == '\n' || *s == '\t' || *s == '\r') { s++; continue; }
```

而 pgsodium 的长度检查数的是 `strlen(secret_buf)`，**空白也算一个字符**。两者一叠加，就有一个空洞：一个 **62 个十六进制字符加 2 个空白**的串，`strlen` 是 64，长度检查通过；`hex_decode` 跳过那 2 个空白，只解出 31 字节写进 `VARDATA`。**返回值（写入字节数）被丢弃了**，所以没人发现少了 1 字节。

这个空洞有明确的形状，不是"随便塞空白都行"。`hex_decode` 的主循环是"跳空白 → 取 `v1` → 取 `v2` → 写一字节"，**只在取 `v1` 之前跳空白，取 `v2` 之前不跳**。所以：

- 空白落在**一对 nibble 的交界处**（例如整个串前面、或者每两个字符之间）会被跳过，剩下的十六进制字符数仍是偶数 → 静默少解若干字节；
- 空白落在**一对 nibble 的内部**（比如 `63 个十六进制字符 + 1 个尾空格`，此时第 63 个字符是某一对的 `v1`、空格被当成 `v2`）→ 报 `invalid hexadecimal digit: " "`；
- 十六进制字符总数是奇数（`1 个前导空格 + 63 个字符`，跳掉空格后剩 63 个）→ 报 `invalid hexadecimal data: odd number of digits`。

也就是说 **62 个十六进制字符加 2 个前导空格** 这种输入能一路走到 `hex_decode` 成功返回 31，而 63 字符加 1 个空格则在解码阶段就报错了。同一句"长度是 64"底下藏着三种完全不同的结局。

后果不是崩溃，而是更隐蔽的东西：`pgsodium_secret_key` 的 `VARDATA` 里只有前 31 字节是真密钥，**第 32 字节留在分配时的填充上**。`pgsodium_derive_helper` 调 `crypto_kdf_derive_from_key` 时传的长度是固定的 32（`subkey_size` 由调用方给），所以它会把那个填充字节当成密钥的一部分读进去。结果是一把**确定但错误**的根密钥：同一份坏脚本每次启动都得到同一把坏密钥，历史密文照样能解开，你不会发现任何异常，直到某天换了个脚本、那个字节变了，所有密文一起失效。

`hex_decode` 的另外两条错误路径也会在预加载期变成 `FATAL`：

- `invalid hexadecimal digit: "%s"`——遇到非十六进制字符（大小写都接受，`hexlookup` 表覆盖 `0-9a-fA-F`）；
- `invalid hexadecimal data: odd number of digits`——跳过空白后剩下的十六进制字符数是奇数。长度检查限定的是 `strlen` = 64，而空白会被跳过，所以**这条在 pgsodium 这条路径上是能触发的**：一个前导空格加 63 个十六进制字符，`strlen` 是 64、检查通过，解码时跳掉空格、剩 63 个字符（奇数），报这一条。

### 第十步：`pclose` 排在长度检查之后

代码里的顺序是：`getline` → 剥换行 → 长度检查 → `pclose` → `sodium_malloc` → `hex_decode`。

`pclose` 的位置有实际后果。它返回的是子进程的终止状态（在 Unix 上是 `wait` 状态的编码，正常退出为 0）。如果脚本吐出 64 个正确字符但**退出码不为 0**，那么长度检查先过，然后 `pclose` 报 `could not close shell command`。反过来，如果脚本什么都没吐就 `exit 1`，`getline` 先失败，报 `unable to read secret key`，`pclose` 根本不会执行。

这意味着：**"脚本失败了"这个事实在你的日志里表现为两种不同的消息，取决于它失败前有没有输出。** 一个在最后一行 `echo $KEY; exit 1` 的脚本会让你看到 `could not close shell command`，一个在取钥中途 `exit 1` 的脚本会让你看到 `unable to read secret key`。

还有一条容易忽略：`pclose` 会**等待**子进程结束。所以脚本如果 fork 了一个后台进程并让它的 stdout 继续指向这个管道，`pclose` 会一直等到那个后台进程也关掉写端。这是 `popen`/`pclose` 的经典行为，不是 pgsodium 的 bug，但会让"取钥脚本把日志 tee 到一个后台进程"这种写法把服务器启动卡死。

脚本写到 **stderr** 的内容不会被 pgsodium 读走，而是直接落到 postmaster 的 stderr，也就是服务器日志。这一点很重要：`pgsodium_getkey_gcp.sh` 在找不到密钥文件时会往 stderr 打一大段带操作步骤的帮助文本，然后 `exit 1`。你在 `invalid secret key` / `unable to read secret key` 旁边**是能看到那段帮助的**——只是它不在错误消息里，而在日志的前几行。

### 第十一步：写进去的只有 32 字节，位置是 `VARDATA`

```c
pgsodium_secret_key = sodium_malloc (crypto_sign_SECRETKEYBYTES + VARHDRSZ);
if (pgsodium_secret_key == NULL) { ereport(ERROR, ...); proc_exit (1); }
hex_decode (secret_buf, secret_len, VARDATA (pgsodium_secret_key));
```

分配 68 字节，写入口是 `VARDATA`（跳过 4 字节 varlena 头），写入 32 字节。头部从来没被 `SET_VARSIZE` 写过，这一点在 `_PG_init` 那一页已经拆过，这里只强调它对**本条路径**的意义：`hex_decode` 的目标地址是一个裸的 `+4` 偏移，而不是一个 `bytea` 值。所以 `hex_decode` 完全不知道自己在往什么结构里写，它只按"给我一个能装 32 字节的指针"这个契约行事。

`VARDATA` 这个宏在 PostgreSQL 里展开成 `(char *) VARDATA_ANY(...)` 的等价形式，前提是那个 varlena 是**未压缩、未短头**的 4 字节头形态。`_pgsodium_zalloc_bytea` 那种自己 `SET_VARSIZE` 的路径走的是同一种形态，所以两边一致。如果哪天有人把这块内存改成 short varlena（1 字节头），`VARDATA` 的偏移会变成 1，`hex_decode` 就会从第 2 个字节开始写，把密钥整体错开 3 字节——而且不会报错。

`sodium_malloc` 失败这条分支几乎不可能触发（68 字节），但它被写出来了，说明作者把"分配失败"也当成了一等公民。这条消息同样印 `PG_GETKEY_EXEC` 而不是真实路径。

### 第十二步：`sodium_memzero` 覆盖的窗口有多大

```c
sodium_memzero (secret_buf, secret_len);
free (secret_buf);
elog (LOG, "pgsodium primary server secret key loaded");
```

此时 `secret_len` 已经是 64（`strlen` 的结果），所以零化的是那 64 个十六进制字符。而 `getline` 分配的缓冲区可能比 64 大——`getline` 会为整行扩容，容量通常是最接近的 2 的幂或它内部的增长策略。**超出 `secret_len` 的那部分没有被零化**，如果脚本输出过长（比如前面有一大段日志），那段的尾部会留着。

用 `sodium_memzero` 而不是 `memset` 的理由是编译器优化：`memset` 之后紧跟 `free`，编译器完全可以把这次写当成"不可观察"而删掉。libsodium 的实现用一个编译器无法证明无效的写法强制保留。这里的关键是**零化和 `free` 的顺序**：先零化再释放。反过来的话，那块内存已经还给分配器，零化它是在写不属于你的内存。

清完之后，真正的副本在 `sodium_malloc` 那块内存里，它本来就不该被清。所以 `sodium_memzero` 针对的窗口很窄：**明文十六进制串在 libc 堆上多待的那几十微秒**。它不防 core dump、不防 swap——那要靠进程加固，README 里明确说了这是超出 pgsodium 范围的攻击面。

### 第十三步：成功信号只有一行 `elog(LOG)`

`elog (LOG, "pgsodium primary server secret key loaded")` 是整条路径唯一的成功输出。它是固定字符串，不含密钥，落在服务器日志里。

这一行的重要性在于**它是唯一能把"成功"与"没跑到"区分开的证据**。没有它，你能观察到的只有"`*_by_id` 函数能用了"——而那可能是别的进程读到了密钥、也可能是你压根没走到这条路径。运维排查"根密钥到底读没读到"时，能查的就是这一行。

日志级别选 `LOG` 而不是 `DEBUG1`：`LOG` 不受 `log_min_messages` 默认值（`WARNING`）压制，一定会进日志；`DEBUG1` 需要显式打开才可见。对一个每次启动只打一次的消息，`LOG` 是正确的级别。

### 第十四步：为什么错误没有 `errcode`

八处 `ereport(ERROR)` **全都没有调 `errcode()`**。PostgreSQL 的 `errstart` 在 `elevel >= ERROR` 时会把 `sqlerrcode` 默认设成 `ERRCODE_INTERNAL_ERROR`（也就是 `XX000`）。

在预加载期这没有区别——`ERROR` 被提升成 `FATAL`，SQLSTATE 不会出现在任何客户端。但它意味着：**如果这段代码将来在能捕获异常的上下文里被调用**，客户端看到的会是 `XX000`，而不是一个能查文档的错误码。`ERRCODE_INVALID_PARAMETER_VALUE`（`22023`）或 `ERRCODE_CONFIG_FILE_ERROR` 会更合适，但作者没写。

顺带对比一下：同一个文件里 `pgsodium_object_relabel` 的四处 `ereport` **都**带了 `errcode`（`ERRCODE_INVALID_NAME` 与 `ERRCODE_FEATURE_NOT_SUPPORTED`）。所以这不是"作者不知道有这个宏"，而是"这段代码写的时候没考虑被捕获"。

<figure class="wiki-viz" data-viz="pgsodium-getkey-ownership" data-kind="state-diff" data-title="读回前后两块内存的归属：libc 堆上的一行文本 vs 受保护堆里的 32 字节"></figure>

## 一次操作里数据怎么变

拿一次真实路径走完：`shared_preload_libraries = 'pgsodium'`，`pgsodium.getkey_script` 没配（走默认路径），运维把 `pgsodium_getkey_urandom.sh` 拷成 `$SHAREDIR/extension/pgsodium_getkey` 并 `chmod +x`，`$PGDATA` 已由 `pg_ctl -D` 设好、密钥文件还不存在。

| 步 | 动作 | `secret_buf` | `secret_len` / `char_read` | `pgsodium_secret_key` | 外部世界 |
|---|---|---|---|---|---|
| 0 | 起点 | 未分配 | 未初始化 | NULL | `$PGDATA/pgsodium_root.key` 不存在 |
| 1 | `DefineCustomStringVariable` 返回，`getkey_script` 指向 `path` | 未分配 | — | NULL | 同上 |
| 2 | `access(script, X_OK)` 返回 0 | 未分配 | — | NULL | 同上 |
| 3 | `popen` 成功：`fork` + `/bin/sh -c`，子 shell 的 `pwd` = 数据目录 | 未分配 | — | NULL | 子进程开始跑脚本 |
| 4 | 脚本开头：`$KEY_FILE` 不存在，走生成分支 | 未分配 | — | NULL | `head -c 32 /dev/urandom \| od \| tr > $KEY_FILE` 创建文件 |
| 5 | 脚本 `cat $KEY_FILE`：输出 64 字符、**不带**尾换行 | 未分配 | — | NULL | 管道里 64 字节 |
| 6 | `getline` 返回：`malloc` 一块、读满整行 | 64 字节 + NUL（libc 堆） | `secret_len=64`，`char_read=64` | NULL | 管道读端还有 0 字节 |
| 7 | 尾字节是 `'0'`..`'9a-f'`，不是 `\n`，**不剥** | 不变 | 不变 | NULL | — |
| 8 | `strlen` 得 64，长度检查通过 | 不变 | `secret_len` 重写为 64 | NULL | — |
| 9 | `pclose` 返回 0：子进程已退出、管道关闭 | 不变 | 不变 | NULL | 密钥文件留在盘上 |
| 10 | `sodium_malloc(68)` 成功 | 不变 | 不变 | 68 字节（受保护堆） | — |
| 11 | `hex_decode` 写 `VARDATA`：32 字节 | 不变 | 不变 | 偏移 4–35 是根密钥 | — |
| 12 | `sodium_memzero(secret_buf, 64)` | 前 64 字节归零 | 不变 | 不变 | — |
| 13 | `free(secret_buf)` | 已释放 | 不变 | 不变 | — |
| 14 | `elog(LOG, ...)`，`_PG_init` 返回 | 悬空 | 不变 | 同上 | 日志多一行 |

压成四句话：

**第一到第五步是"外部世界在动"**，pgsodium 只看得到一个文件路径和一个管道。子 shell 的工作目录、`$PGDATA` 有没有值、脚本决定"生成还是读盘"，全在这一段发生，而 pgsodium 对此一无所知。

**第六到第八步是文本协议的三个判定**：读到没有、要不要剥换行、长度是不是 64。三步的失败消息分别是 `unable to read secret key`、无（剥换行不会失败）、`invalid secret key`。

**第九步是唯一一次"对子进程负责"**：`pclose` 回收状态并等待退出。它在长度检查之后，所以"脚本吐对了但退出码非零"和"脚本压根没吐"会走到两条不同的消息上。

**第十到第十三步是唯一写密钥的地方**，而写的目标不是 `secret_buf`、是另一块内存。`secret_buf` 从头到尾只是运输工具，运完就被零化释放。

### 为什么脚本的输出协议不设计成 base64 或原始二进制

三个选项都试过：原始 32 字节二进制最简单，但 `getline` 是按行读的，二进制里几乎必然出现 `\n`（32 字节里出现 0x0A 的概率约 12%），而且内嵌 `\0` 会让 `strlen` 提前截断。base64 是文本、也没有换行问题（除非每 76 字符折行），但 32 字节的 base64 是 44 个字符，包含 `+` `/` `=`，不同脚本工具的换行策略差异更大。

十六进制是这三者里"最不容易被工具链改坏"的：64 个字符全在 `[0-9a-f]`，没有特殊字符、不会被 shell 转义、不会被 JSON 转义、`tr` 与 `od` 与 `openssl rand -hex` 全都能一条命令产出。代价是长度翻倍（64 字符传 32 字节），以及多了一层"字符数 vs 字节数"的换算——这一页大半的坑都从这层换算来。

### 为什么只读第一行而不是读完整个输出

读完整个输出需要处理"多大算够"这个问题。`getline` 的自动扩容没有上限，一个死循环输出的脚本会把 postmaster 的内存吃光。只读一行把上界压成"一行有多长"——而一行的长度由 `getline` 的扩容策略决定，在 Windows 替身里还被硬编码成 1023 字节。

只读第一行还有一个隐性好处：**协议变简单**。"标准输出第一行是密钥"比"标准输出的全部内容是密钥"更容易写对——脚本可以往后面打日志、打诊断，只要保证第一行干净。反过来说，一个把 `aws`/`gcloud` 的诊断打到 stdout 的脚本会破坏这个假设：只要诊断出现在密钥之前，第一行就不是密钥；出现在之后则被完全忽略。所以正确写法一律是把诊断转到 stderr。

## 关键取舍

### 取舍一：把取钥做成外部脚本，而不是内置 KMS 客户端

放弃的是"开箱即用"。装上扩展、配一个 GUC、重启，这套流程在根密钥这一步断掉了——你必须先写一个脚本、拷到某个位置、给执行位、保证它能读到凭据。而且这个脚本的接口是一个**没有版本、没有 schema、没有校验和**的文本协议，写错了只能靠服务器启动失败来发现。

换来的是**密钥来源的无限可替换性**。仓库里六个示例脚本覆盖了 `/dev/urandom`、AWS KMS、GCP KMS、Doppler、Zymkey HSM 五种来源，而这五种实现没有一个字节进了 C 代码。如果要给 pgsodium 内置 KMS 客户端，每加一个后端就要加一个链接依赖、一个凭据读取路径、一次版本兼容处理。**把"从哪拿"这件事推给一个可执行文件，换来的是 C 代码里零密钥管理逻辑**。这条边界也让审计变简单：要确认"根密钥不会被写进日志"，只需要看那 60 行 C。

### 取舍二：同步 `popen`，用启动延迟换确定性

放弃的是启动时间的可预测性。`pgsodium_getkey_aws.sh` 要发一次网络请求；`popen` 加上 `pclose` 意味着 postmaster 会**阻塞**到脚本退出。DNS 超时、凭据过期、KMS 限流，全都表现为"数据库启动卡住不动"，而且在日志里看不到任何进度——`pclose` 之前没有任何输出。

换来的是**没有"服务器已在监听但根密钥还没到"的窗口**。异步取钥需要一把锁、一个"密钥未就绪"的状态、以及所有 `*_by_id` 函数在这段时间里的失败语义。同步阻塞把这个状态机整个删掉了：要么启动完成且密钥就位，要么根本没启动。**用一段可观测的启动延迟，换掉一个不可观测的运行期状态**。

### 取舍三：把"读取脚本输出"这件事的容错做到最小

放弃的是诊断质量。八个失败点里七个只有一句话、两个还印错了路径名；长度检查不告诉你是 63 还是 65；`hex_decode` 的失败会原样抛 PostgreSQL 的 `invalid hexadecimal digit`，那条消息里的 `%s` 是出错的**那个字符**而不是整个串。

换来的是代码短到可以逐行审计。整段 `_PG_init` 的取钥部分不到 60 行，没有任何辅助函数、没有回退路径、没有"尽力而为"的分支。对一个只在启动期跑一次、失败就必须拒绝启动的路径来说，**可审计性比诊断友好度更重要**——因为诊断可以在运维侧用"手工跑一遍脚本"补上，而一段复杂的容错逻辑没法在事故现场被简化。

顺带一个诚实的评价：`PG_GETKEY_EXEC` 那两处印错路径，不是取舍，是 bug。改起来只要把宏换成 `getkey_script`，没有代价。把它写进"取舍"是因为它确实存在，而不是因为它是设计。

### 取舍四：64 字符的长度检查放在解码之前

放弃的是"一次检查覆盖两件事"。长度检查只看字符数，字符合法性交给 `hex_decode`，而 `hex_decode` 又会跳过空白——两者的口径不完全覆盖，于是留下第九步那个"63 字符 + 1 空格"的空洞。

换来的是**错误消息来自正确的那一层**。长度不对是 pgsodium 的协议违规，报 `invalid secret key`；字符不对是十六进制格式问题，报 PostgreSQL 的 `invalid hexadecimal digit`。如果 pgsodium 自己写一遍字符检查，它需要维护一张十六进制字符表，并且在 PostgreSQL 换实现时保持同步。**把"字符合法性"完全委托给 PostgreSQL，代价是接受它的空白宽容**。

## 边界与常见误解

**误解一：以为脚本会在 `$SHAREDIR` 或某个固定目录里被执行。** 不会。`popen` 起的 `/bin/sh -c` 继承的是 **postmaster 的工作目录**，而 postmaster 在预加载之前已经 `chdir` 到数据目录。所以脚本里的相对路径是相对 `$PGDATA` 的，`pwd` 也返回 `$PGDATA`。这解释了三件事：为什么 gcp/aws/zmk 示例用 `HERE=\`pwd\`` 就能定位到数据目录；为什么脚本不能假设自己在脚本目录里跑；为什么在一个"数据目录不可写"的部署里，往 `pwd` 写文件的脚本会失败。

**误解二：以为 `$PGDATA` 一定是设好的。** 服务端源码里没有任何一处设置 `PGDATA` 环境变量——`postgres -D /data` 只把路径存进全局变量 `DataDir`。设它的是 `pg_ctl` 的 `-D` 分支，以及容器镜像里的 `ENV PGDATA=...`。所以直接 `postgres -D /data` 启动（不经 `pg_ctl`、环境里也没有 `PGDATA`）时，`pgsodium_getkey_urandom.sh` 的 `KEY_FILE=$PGDATA/pgsodium_root.key` 会变成 `/pgsodium_root.key`，脚本往根目录写、失败、`cat` 不存在的文件、输出空，最终你看到 `unable to read secret key`。**同一个脚本，三种启动方式，三种结果，一条错误消息。**

**误解三：以为 `#!` 起作用。** 不起。`popen` 一律用 `/bin/sh -c`，所以严格说 shebang 只是一行注释。脚本能跑 bash 专有语法，是因为 `/bin/sh` 在目标系统上指向的实现恰好支持它，不是因为 shebang 生效。要在别的发行版上复现你的成功，得确认 `sh` 的实现一致——或者干脆只用 POSIX 语法。

**误解四：以为 `access(X_OK)` 保证了脚本能跑。** 只保证了"有执行位"。它会放行目录、二进制、空文件。真正的判定发生在读到 64 个字符那一步。反过来，它会把 `chmod 644` 的脚本误杀——那种脚本用 `sh script.sh` 明明能跑。这条检查是"粗筛 + 宁可错杀"，不是"确认可执行"。

**误解五：以为脚本的报错信息会出现在 `ereport` 里。** 不会。pgsodium 只读脚本的 **stdout 第一行**，stderr 原样落到 postmaster 的 stderr（即服务器日志）。所以 `pgsodium_getkey_gcp.sh` 那一大段帮助文本你能看到，但它出现在错误消息的**前面几行**，不在消息体里。排查时先把日志往前翻几十行。

**误解六：以为长度 64 就意味着"密钥是 64 字节"。** 64 是十六进制**字符**数，解码后是 32 字节。而 `hex_decode` 只在取每对的第一个 nibble 之前跳过空白，所以"64 个字符"不等于"64 个十六进制数字"：两个前导空格加 62 个数字也能过长度检查，然后只解出 31 字节，第 32 字节留在分配的填充里被当成密钥的一部分。**长度检查数的是字符，解码数的是半字节对，两个口径对不上**。

**误解七：以为 `invalid secret key` 是"密钥内容不合法"。** 它只表示 `strlen` 不等于 64。覆盖"脚本没输出"（其实那条走 `unable to read secret key`）、"输出多了个 `\r`"、"输出了一大段日志"、"输出被人加了引号"这几种情况。消息里既没有长度也没有内容，`strlen` 的结果没有被打印。

**误解八：以为改了 `pgsodium.getkey_script` 就能换脚本。** 能，但要重启。这个 GUC 是 `PGC_POSTMASTER` 级，`SET` 会报错，`pg_reload_conf()` 不会让 postmaster 重读。而重启是这个扩展最贵的动作——它是一次全实例中断。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/pgsodium.c` | `_PG_init` | 取钥全流程的宿主函数：GUC、探路、`popen`、`getline`、长度检查、解码、零化 |
| `src/pgsodium.c` | `getkey_script` | 文件级静态指针，`DefineCustomStringVariable` 写入，实际被执行的路径 |
| `src/pgsodium.c` | `popen` | `fork` + `/bin/sh -c`，子 shell 继承 postmaster 的工作目录（数据目录） |
| `src/pgsodium.c` | `getline` | 读标准输出第一行，自分配缓冲区，所有权转移给调用方；Windows 下有 1023 字节的替身实现 |
| `src/pgsodium.c` | `hex_decode` | 把 64 个十六进制字符解成 32 字节写进 `VARDATA`；会跳过空白，返回值被丢弃 |
| `src/pgsodium.c` | `sodium_memzero` | 运输完成后零化那 64 个字符，随后 `free` |
| `src/pgsodium.h` | `PG_GETKEY_EXEC` | 宏定义 `"pgsodium_getkey"`，拼默认路径；`pclose` 与 `sodium_malloc` 的报错错误地印它 |
| `src/pgsodium.h` | `pgsodium_secret_key` | `extern PGDLLEXPORT bytea *`，取钥的终点、派生的起点 |
| `src/pgsodium.h` | `pgsodium_derive_helper` | 唯一消费者：`ERRORIF` 空密钥后用它调 `crypto_kdf_derive_from_key`，共 26 处调用点 |
| `getkey_scripts/pgsodium_getkey_urandom.sh` | `KEY_FILE` | 用 `$PGDATA` 定位密钥文件；文件存在就不覆盖，这是"重启后密文还能解开"的唯一保证 |
| `getkey_scripts/pgsodium_getkey_urandom.sh` | `PGDATA` | 依赖一个 postmaster 自身不设置、由 `pg_ctl -D` 或容器 `ENV` 提供的环境变量 |
| `getkey_scripts/pgsodium_getkey_urandom.sh` | `od` | `od -A n -t x1 \| tr -d ' \n'` 产出 64 字符且不带尾换行，走"不剥换行"那条路径 |
| `getkey_scripts/pgsodium_getkey_gcp.sh` | `ROOT_KEY_FILE` | 默认 `$HERE/pgsodium_encrypted_root.key`，`HERE` 来自 `pwd`，即数据目录 |
| `getkey_scripts/pgsodium_getkey_gcp.sh` | `KEYRING` | 云侧钥匙串名，说明脚本侧承担了全部凭据与密钥环管理 |
| `getkey_scripts/pgsodium_getkey_gcp.sh` | `gcloud` | 用外部 CLI 解密，报错与帮助文本走 stderr，落到服务器日志 |
| `Dockerfile` | `pgsodium_getkey` | 把 `.sh` 拷成无后缀的约定名，补上"默认路径不存在"那一步 |
| `Dockerfile` | `chmod` | 补执行位，正是 `access(..., X_OK)` 要查的东西 |

## 参考

- [pgsodium 官方仓库](https://github.com/michelp/pgsodium)：`src/pgsodium.c` 的 `_PG_init` 与本页逐条对应，六个示例脚本在 `getkey_scripts/` 下。
- [pgsodium README 的 Server Key Management 一节](https://github.com/michelp/pgsodium#server-key-management)：`shared_preload_libraries`、`pgsodium.getkey_script`、以及"根密钥 SQL 不可访问"三条说法的上游原文。
- [libsodium 文档：受保护内存](https://doc.libsodium.org/memory_management)：`sodium_malloc` 的守卫页与 `sodium_memzero` 不被优化掉的语义，对应本文第十一、十二步。
- [libsodium 文档：密钥派生](https://doc.libsodium.org/key_derivation)：`crypto_kdf_KEYBYTES` 为 32、`context` 必须 8 字节，解释"64 个十六进制字符 = 32 字节根密钥"的换算。
- [PostgreSQL 文档：shared_preload_libraries](https://www.postgresql.org/docs/current/runtime-config-client.html#RUNTIME-CONFIG-CLIENT-PRELOAD)：预加载时机，以及"库在每个后端各加载一次"的说明。
- [POSIX `getline` 规范](https://pubs.opengroup.org/onlinepubs/9699919799/functions/getline.html)：`*lineptr` 与 `*n` 的契约，解释 Windows 替身为什么把 `*n` 的语义写反了却无害。
- [PostgreSQL 源码 `encode.c` 的 `hex_decode`](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/encode.c)：跳过空格/换行/制表符/回车的那四行，以及两条 `invalid hexadecimal` 错误消息。

## 与主核 / AI 的关系

这一页的机制对"让 agent 写插件或取密流程"有直接参考价值，五条：

1. **任何"读外部命令输出"的协议，都要把"输出格式"写成一个可机械检查的契约。** pgsodium 只查了长度，于是"63 字符 + 1 空格"通过了。补齐的做法不是多加几个 `if`，而是在协议里写明"只允许 `[0-9a-f]`、不允许空白、不允许多行"，并让检查与解码共用同一套计数口径。**检查和解码用两套口径，是这类漏洞最常见的来源。**

2. **子进程继承的隐式状态要显式化。** 工作目录、环境变量、文件描述符、信号掩码，全都会被继承。pgsodium 依赖了"工作目录是数据目录"这个事实（三个示例脚本用了 `pwd`），却没有任何注释说明这个依赖。让 agent 生成这类代码时，要它把"我假设了什么继承状态"写进注释，否则换一个启动路径就崩。

3. **同步调用外部程序时，"超时"必须由调用方提供。** `popen` 没有超时参数，`pclose` 会一直等。一段 60 行的 C 代码加上一次网络请求，就能让整个数据库实例启动不起来。如果目标系统允许，应该用 `timeout` 命令包一层，或者在脚本里自己设超时。

4. **报错消息里的标识符要用运行时值，不要用编译期常量。** `pclose` 失败时印的是宏 `PG_GETKEY_EXEC` 而不是 `getkey_script`，于是配置了自定义脚本的人会在日志里找一个不存在的文件名。这是一个用"复制粘贴上一行"就能造出来的 bug，也是一个用"报错里提到的每个名字都必须是运行时值"这条规则就能防住的 bug。

5. **"成功"要有可观测的信号，"失败"要有可区分的出口。** 这里成功有一行 `elog(LOG)`，失败有八个不同消息——但其中七个不告诉你是哪里错。对一个只在启动期跑一次的路径，这已经是可接受的权衡；但对 agent 生成的、会被反复调用的代码，必须把"每条失败路径都能从消息定位到分支"当成硬要求，否则故障排查的成本会随分支数指数上升。
