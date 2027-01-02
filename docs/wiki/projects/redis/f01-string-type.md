---
project: redis
feature: string-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_string.c
    symbols: [setGenericCommand, getGenericCommand, getrangeCommand]
---

# 字符串类型

<figure class="wiki-viz" data-viz="redis-f01-string-type" data-kind="flow-chart" data-title="# 字符串类型"></figure>

## 一句话职责


`src/t_string.c` 把 SET/GET/GETRANGE 这一族字符串命令收敛成三个入口：写入统一走 `setGenericCommand`，读取走 `getGenericCommand`，取子串走 `getrangeCommand`。

字符串命令的语义层在 `src/t_string.c`：写入收拢进带 flags 的 `setGenericCommand`（SET/SETEX/PSETEX/SETNX/GETSET 共享：过期归一化、`GET` 先读、一次查找拿 kvobj 与 `dictEntryLink`、NX/XX/IFEQ/IFNE/IFDEQ/IFDNE 判定、已过期则删键、带 TTL 一律传播成 `PXAT` 绝对毫秒）；读取只有 `getGenericCommand`（nil / WRONGTYPE / bulk）；`getrangeCommand` 对整型编码先 `ll2string`；`incrDecrCommand` 在独享整型对象上原地改 `o->ptr`；`checkStringLength` 以 `proto_max_bulk_len` 为闸门。

## 先讲个场景


先看几条最常见的字符串命令。`SET k v` 写入一个值；`SET k v NX EX 10` 只在键不存在时写并挂一个 10 秒过期；`SETNX k v` 是它不带过期的变体，成功回 1、失败回 0。`GET k` 取值，键不存在回 nil。`GETRANGE k 0 3` 取前四个字节，`SETRANGE k 2 ab` 在偏移 2 处覆盖两个字节，偏移超出长度则中间用零字节填满。`INCR counter` 把值当整数加一，`INCRBYFLOAT` 加小数。`MGET k1 k2 k3` 一次取多个键（类型不符的键回 nil），`MSET k1 v1 k2 v2` 一次写多个，`MSETNX` 在其中任何一个键已存在时整个失败。这些命令的语义各不相同，但写入路径被刻意收进了一个共享函数 `setGenericCommand`：调用方只负责把选项解析成 flags，所有命令共用的「先查、判定、写值、改写传播、回回复」都在那里完成。

先看几条最常见的字符串命令。`SET k v` 写入一个值；`SET k v NX EX 10` 只在键不存在时写并挂一个 10 秒过期；`SETNX k v` 是它不带过期的变体，成功回 1、失败回 0。`GET k` 取值，键不存在回 nil。`GETRANGE k 0 3` 取前四个字节，`SETRANGE k 2 ab` 在偏移 2 处覆盖两个字节，偏移超出长度则中间用零字节填满。`INCR counter` 把值当整数加一，`INCRBYFLOAT` 加小数。`MGET k1 k2 k3` 一次取多个键（类型不符的键回 nil），`MSET k1 v1 k2 v2` 一次写多个，`MSETNX` 在其中任何一个键已存在时整个失败。这些命令的语义各不相同，但写入路径被刻意收进一个共享函数 `setGenericCommand`：调用方只负责把选项解析成 flags，所有命令共用的「先查、判定、写值、改写传播、回回复」都在那里完成。读取路径则只有一个 `getGenericCommand`，SET 的 `GET` 选项、GETDEL、GETSET 都复用它；唯一的例外是 GETRANGE，它要按索引切一段字节，不能直接回 bulk。

## 数据结构长什么样




### 命令入口如何汇聚到两个原语

`src/t_string.c` 是一条平铺命令处理器：每个命令一个 `void xxxCommand(client *c)`。它们共享的只有两类函数：写入侧的 `setGenericCommand(c, flags, key, valref, expire, unit, match_value, ok_reply, abort_reply)` 与读取侧的 `int getGenericCommand(client *c)`（返回 `C_OK` 或 `C_ERR`）。`setGenericCommand` 需要的 `flags` 是一组 `OBJ_` 位：`OBJ_SET_NX (1<<0)`、`OBJ_SET_XX (1<<1)`、`OBJ_EX/PX/EXAT/PXAT`、`OBJ_KEEPTTL`、`OBJ_SET_GET (1<<5)`、`OBJ_PERSIST`，以及条件类的 `OBJ_SET_IFEQ (1<<9)`、`IFNE (1<<10)`、`IFDEQ (1<<11)`、`IFDNE (1<<12)`。选项解析器 `parseExtendedStringArgumentsOrReply(c, start_pos, &args, command_type)` 把 `extendedStringArgs { int flags; int unit; int expire_pos; robj *expire; robj *match_value; }` 填好；`command_type` 区分 `COMMAND_GET / COMMAND_SET / COMMAND_MSETEX`，因为 GET 的选项是 PERSIST/DEL，SET 的选项有 IFEQ 等。`checkStringLength(c, size, append)` 计算 `total = (uint64_t)size + append` 与 `server.proto_max_bulk_len` 比较并检查溢出，`mustObeyClient(c)` 的客户端不受此限。

### 命令处理器、标志位与解析结构体

`src/t_string.c` 是一条平铺的命令处理器：每个命令一个 `void xxxCommand(client *c)`。它们共享两类函数：写入侧的 `setGenericCommand(c, flags, key, valref, expire, unit, match_value, ok_reply, abort_reply)` 与读取侧的 `int getGenericCommand(client *c)`（返回 `C_OK` 或 `C_ERR`）。`setGenericCommand` 需要的 `flags` 是一组 `OBJ_` 位：`OBJ_SET_NX (1<<0)`、`OBJ_SET_XX (1<<1)`、`OBJ_EX/PX/EXAT/PXAT`、`OBJ_KEEPTTL`、`OBJ_SET_GET (1<<5)`、`OBJ_PERSIST`，以及条件类的 `OBJ_SET_IFEQ (1<<9)`、`IFNE (1<<10)`、`IFDEQ (1<<11)`、`IFDNE (1<<12)`。选项解析器 `parseExtendedStringArgumentsOrReply(c, start_pos, &args, command_type)` 把 `extendedStringArgs { int flags; int unit; int expire_pos; robj *expire; robj *match_value; }` 填好；`command_type` 区分 `COMMAND_GET / COMMAND_SET / COMMAND_MSETEX`（取值 0/1/2），因为 GET 的选项是 PERSIST/DEL，SET 的选项有 IFEQ 等，MSETEX 与 SET 共享条件选项。`expire_pos` 记下 EX/PX 参数在 argv 里的位置，供传播改写定位。条件选项在解析器里同属互斥集合 `cond_mut_excl`：只允许出现其中一个。`ok_reply` 与 `abort_reply` 是两个可选回复对象，为空时分别用 `+OK` 与 nil；SETNX 借此把回复定制成 1 与 0。`checkStringLength(c, size, append)` 计算 `total = (uint64_t)size + append` 与 `server.proto_max_bulk_len` 比较并检查溢出，`mustObeyClient(c)` 的客户端不受此限。

### 值在数据库里以 kvobj 承载，命令按类型访问

数据库里每个键映射到一个 `kvobj`（键值对象）：它带 `type` 字段（`OBJ_STRING` 等）与 `encoding` 字段（`OBJ_ENCODING_RAW` / `OBJ_ENCODING_INT` / `OBJ_ENCODING_EMBSTR` 等），`ptr` 指针指向负载。对字符串类型：`OBJ_ENCODING_INT` 时 `ptr` 是把 `long` 值直接转成 `void *` 存起来的（`createStringObjectFromLongLong` 把整数编码进指针字段，不分配 sds）；`OBJ_ENCODING_RAW` 时 `ptr` 指向一个 sds；`OBJ_ENCODING_EMBSTR` 时 `ptr` 指向内嵌的 sds（对象与内容在同一分配里）。`t_string.c` 的命令并不直接读这些字段，而是通过 `getDecodedObject`、`stringObjectLen`、`tryObjectEncoding`、`dbUnshareStringValueByLink` 等对象层函数间接访问——这正是「语义层 vs 编码层」的分界：编码怎么挑、何时转换、何时共享，全在 object.c 里（d02 页）。命令层关心的只有：这个值是不是字符串（`checkType(c, o, OBJ_STRING)`）、它的字节长度是多少（`stringObjectLen`，对 INT 编码用十进制位数计算）、整数值是多少（`getLongLongFromObjectOrReply`，能解析 int 编码也能解析文本编码的 sds）。

### 命令参数到内部值的转换边界

客户端发来的每条命令参数是 `robj`（`c->argv[i]`），其 `ptr` 在到达 `t_string.c` 时对字符串参数总是指向一个 sds（协议解析层用 `createStringObject` 构造的 RAW 字符串对象）。写入路径在进入 `setGenericCommand` 前先把「值」这个参数交一次 `tryObjectEncoding`：内容能表示为 64 位整数就转 `OBJ_ENCODING_INT`，长度很短（不超过 `OBJ_ENCODING_EMBSTR_SIZE_LIMIT`）就转 `OBJ_ENCODING_EMBSTR`；这样数据库里存储的对象与协议层的对象是同一个，值不会再多一次拷贝。但 `SETRANGE`/`GETRANGE` 这两条按字节访问的命令里，代码不调 `tryObjectEncoding`，而是直接用 `sdslen(c->argv[3]->ptr)` 与 `memcpy`——它们需要的是原始字节流。`SETRANGE` 与 `APPEND` 还需要 `dbUnshareStringValueByLink`：若该值对象正被共享（例如多个键指向同一个对象），先复制一份独占的 sds 对象再改；这是「命令层不直接改一个可能被共享的对象」的显式表现。`stringObjectLen(kv)` 对 INT 编码返回十进制字符数，对 sds 编码返回 `sdslen`，`STRLEN`、`SETRANGE` 等命令返回的长度都来自它。

## 机制是什么



字符串是 Redis 最基础的类型，值的内部表示有 raw 与 int 两种编码——编码如何挑选属于对象层（d02 页），本页只讲命令语义层。

写入侧被刻意做成**一个带 flag 的通用入口**。`setGenericCommand` 的注释写明它服务于 SET、SETEX、PSETEX、SETNX、GETSET，行为差异全部由 `flags` 表达，源码里是一组 `OBJ_` 开头的宏：`OBJ_SET_NX`、`OBJ_SET_XX`、`OBJ_EX`、`OBJ_PX`、`OBJ_EXAT`、`OBJ_PXAT`、`OBJ_KEEPTTL`、`OBJ_SET_GET`、`OBJ_PERSIST`，以及条件匹配的 `OBJ_SET_IFEQ`、`OBJ_SET_IFNE`、`OBJ_SET_IFDEQ`、`OBJ_SET_IFDNE`。调用方只负责解析参数并拼好 flags：`setCommand` 走 `parseExtendedStringArgumentsOrReply` 解析后传入，`setnxCommand` 传 `OBJ_SET_NX` 并把成功/失败的回复分别指定为 `shared.cone` 与 `shared.czero`，`setexCommand`/`psetexCommand` 分别传 `OBJ_EX`+`UNIT_SECONDS` 与 `OBJ_PX`+`UNIT_MILLISECONDS`。

读取侧只有一个真正的基础动作：`getGenericCommand`——按键取值、判类型、回 bulk。它同时被 `getCommand` 直接调用，也被 `getdelCommand`、`getsetCommand` 以及写入路径上的 `OBJ_SET_GET` 选项复用。

取子串是独立命令 `getrangeCommand`：它不复用 `getGenericCommand`，因为它需要在拿到值之后按索引切一段。

位操作（SETBIT/GETBIT/BITCOUNT/BITPOS/BITFIELD）不在本页，见 L 组；对象编码的选择与转换也不在本页，见 d02 页。

### 为什么 `SET` 要有一个 flags 入口

`SET` 家族在历史上分化出 SETNX、SETEX、PSETEX、GETSET、SET ... NX/XX/GET/KEEPTTL/EX/PX 等十几种形态，每一种的差别只在「先判断什么条件、带不带过期、要不要回旧值、传播成什么命令」。Redis 现在把这四种行为统一在一个 `flags` 位集上：`setGenericCommand` 顺序执行它们，每一个分支只看自己那一个位。这样做的直接好处是所有变体共享同一份「过期归一化 + 已过期删除 + 传播改写」代码，不会出现某个变体忘了把相对 TTL 改写为绝对时间、或者忘了对已有过期键特殊处理之类的 bug。代价是 flags 位运算的可读性差：要读懂 `SETNX` 做什么，得从 `setnxCommand` 一路追到 `setGenericCommand` 里的 `OBJ_SET_NX` 分支。

### 为什么 `SET` 要有一个 flags 入口

`SET` 家族在历史上分化出 SETNX、SETEX、PSETEX、GETSET、SET ... NX/XX/GET/KEEPTTL/EX/PX 等十几种形态，每一种的差别只在「先判断什么条件、带不带过期、要不要回旧值、传播成什么命令」。Redis 现在把这四种行为统一在一个 `flags` 位集上：`setGenericCommand` 顺序执行它们，每一个分支只看自己那一个位。这样做的直接好处是所有变体共享同一份「过期归一化 + 已过期删除 + 传播改写」代码，不会出现某个变体忘了把相对 TTL 改写为绝对时间、或者忘了对已有过期键特殊处理之类的 bug。代价是 flags 位运算的可读性差：要读懂 `SETNX` 做什么，得从 `setnxCommand` 一路追到 `setGenericCommand` 里的 `OBJ_SET_NX` 分支。另一方面，`GET` 选项把读与写组合在同一条命令里：带 `GET` 时先调 `getGenericCommand` 把旧值吐给客户端，如果键存在但不是字符串，`getGenericCommand` 返回 `C_ERR`，`setGenericCommand` 直接返回——既不改键也不替换值，客户端已经收到了 `WRONGTYPE`。不带 `GET` 时，`SET` 覆盖任何类型的键（字符串、哈希、列表……）都把旧值直接替换掉，不会报类型错误：SET 是「无条件覆盖」，类型只在 GET 选项或只读命令里被检查。

## 怎么实现的



**写入：`setGenericCommand`。** 顺序是有讲究的，源码注释在每一步都标了理由。

1. **归一化过期时间。** 若带了过期参数，先调 `getExpireMillisecondsOrReply`：它把参数解析成绝对毫秒时间戳——EX/PX 是相对 TTL，要加上 `commandTimeSnapshot()`；EXAT/PXAT 本身即绝对时间。单位是秒时先乘 1000。溢出用 `add_overflow_ll` 检出，非法值回错误。
2. **GET 选项先读。** `flags` 带 `OBJ_SET_GET` 时先调 `getGenericCommand(c)` 把旧值吐给客户端，失败（类型不符）直接返回。
3. **一次查找拿到值与链接。** 用 `lookupKeyWriteWithLink` 同时得到当前 kvobj 与 `dictEntryLink`，`found` 即键是否存在。
4. **NX/XX 前置判定。** 键已存在且要求 NX，或键不存在且要求 XX/IFEQ/IFDEQ，都走 abort 分支：不带 GET 时回 `abort_reply ? abort_reply : shared.null[c->resp]`。注意 XX 与 IFEQ/IFDEQ 要求键**必须存在**，而 NX 要求键**必须不存在**。
5. **条件匹配。** 存在且带 IFEQ/IFNE 时用 `sdscmp` 比较解码后的字符串；带 IFDEQ/IFDNE 时先 `validateHexDigest` 校验参数是十六进制摘要，再与 `stringDigest(current)` 的结果比较。源码注释特别指出这一步要复用第 3 步拿到的 kvobj——再查一次可能触发 rehash 让 `link` 失效。
6. **过期时刻已到时不写键。** `checkAlreadyExpired(milliseconds)` 为真时：键存在就 `dbDelete` 并把命令改写成 DEL/UNLINK 传播出去、发 `del` 键空间通知、`server.dirty++`；`server.stat_expiredkeys++`；最后仍然回 OK。注释解释了双重口径：统计上当作「插入后又过期」，但对模块的键空间通知要如实反映「删了旧键、没有插入新键」。
7. **真正写入。** `setKeyByLink` 落值；若带过期则 `dbRefreshLink` 刷新链接后再 `setExpireByLink`（注释说明这一步可能重分配对象，所以必须刷新）。随后 `incrRefCount(*valref)` 把引用计数从 1 提到 2——注释写明客户端的 `c->argv` 仍持有一份引用，`call()` 结束时会 `decrRefCount`。
8. **传播改写。** 带 EX/PX/EXAT 时，命令会被传播成 `SET key value PXAT <绝对毫秒>`。源码注释区分了两条路径：若命令恰好就是 `SET key value EX/PX/EXAT ttl`（`c->cmd->proc == setCommand && c->argc == 5`），只原地改写第 3、4 个参数；否则整条命令用 `rewriteClientCommandVector` 重写，把 NX/XX/GET 等额外选项一并剥掉。
9. **剥掉 GET。** 若用了 GET 选项且没有过期（有过期时整条命令已经重写过），遍历参数把每个 `GET` 参数置空，因为副本侧不需要旧值。

**读取：`getGenericCommand`。** `lookupKeyReadOrReply(c, c->argv[1], shared.null[c->resp])`：键不存在时回 nil 并返回 `C_OK`——**不存在不是错误**。存在则 `checkType(c, o, OBJ_STRING)` 判类型，不是字符串回 WRONGTYPE。最后 `addReplyBulk(c, o)`。

**取子串：`getrangeCommand`。** 先把 start/end 解析成整数，再 `lookupKeyReadOrReply(..., shared.emptybulk)` 取值并判类型。取值方式分两路：若 `o->encoding == OBJ_ENCODING_INT`，说明这个值是整型编码、底层没有 sds 字符串，只能用 `ll2string` 格式化到 32 字节的栈缓冲 `llbuf`；否则直接取 `o->ptr` 与 `sdslen`。随后做索引归一化：start 与 end 都为负且 start > end 时直接回空串；负的 start 换算成 `strlen+start`，负的 end 换算成 `strlen+end`；仍为负则夹到 0；`end >= strlen` 则夹到 `strlen-1`。最后判断 `start > end` 或串长为 0 就回空串，否则用 `addReplyBulkCBuffer` 直接回 `str+start` 起 `end-start+1` 字节。

### 过期参数如何变成绝对毫秒、传播怎样改写

`getExpireMillisecondsOrReply(c, expire, relative_ttl, unit, &milliseconds)`：先用 `getLongLongFromObjectOrReply` 把参数解析为 `long long`；`*milliseconds <= 0` 或（单位为秒且 `*milliseconds > LLONG_MAX/1000`）时报错返回；单位为秒时 `*= 1000`；`relative_ttl` 为真时 `add_overflow_ll(*milliseconds, commandTimeSnapshot(), milliseconds)` 把当前时间（来自 `commandTimeSnapshot()`，一个固定的快照而非实时钟）加进来，溢出则报 `addReplyErrorExpireTime`。传播改写发生在写库之后：若标志不是 `PXAT`，新建一个由 `milliseconds` 生成的字符串对象 `milliseconds_obj`；若 `c->cmd->proc == setCommand && c->argc == 5`，就用 `rewriteClientCommandArgument(c, 3, shared.pxat)` 与第 4 个参数替换；否则 `rewriteClientCommandVector(c, 5, shared.set, key, *valref, shared.pxat, milliseconds_obj)` 重写整条命令；随后 `decrRefCount(milliseconds_obj)`。最后发过期键空间通知 `notifyKeyspaceEvent(NOTIFY_GENERIC, "expire", key, db->id)`。

### 条件匹配与过期参数的细节

条件匹配放在 NX/XX 判定之后：`if (found && (flags & (OBJ_SET_IFEQ | OBJ_SET_IFNE | OBJ_SET_IFDEQ | OBJ_SET_IFDNE)))` 先 `checkType(c, current, OBJ_STRING)`，然后分两路。比较值的路：`robj *current_decoded = getDecodedObject(current)` 把整型编码的值解成字符串对象，`sdscmp(current_decoded->ptr, match_value->ptr) == 0`（IFEQ）或 `!= 0`（IFNE），`decrRefCount(current_decoded)` 释放临时对象。比较摘要的路：先 `validateHexDigest(c, match_value->ptr)` 校验参数，再 `sds current_digest = stringDigest(current)` 计算当前值的摘要，与参数的十六进制文本用 `strcasecmp` 比较，`sdsfree(current_digest)`。条件不满足时和 NX/XX 失败一样走 abort 回复，同样在没带 GET 时才回。过期参数：`getExpireMillisecondsOrReply` 先用 `getLongLongFromObjectOrReply` 解析，`*milliseconds <= 0` 报错；单位为秒且 `*milliseconds > LLONG_MAX / 1000` 也报错；秒单位乘 1000；`relative_ttl` 为真（EX 或 PX）时 `add_overflow_ll(*milliseconds, commandTimeSnapshot(), milliseconds)` 加上命令时间快照，溢出报错。写入完成后因为 `setKeyByLink` 触发了键空间通知，链接可能已变化，注释要求先 `dbRefreshLink(c->db, key->ptr, &link, *valref)` 再 `*valref = setExpireByLink(c, c->db, key->ptr, milliseconds, link)`——此行返回值用于更新 valref，因为设过期可能重分配对象。

## 一次操作里数据怎么变



### 一次 SET k v NX 在键已存在时的路径

客户端发送 `SET k v NX`：`setCommand` 调 `parseExtendedStringArgumentsOrReply(c, 3, &args, COMMAND_SET)`，`args.flags` 里置上 `OBJ_SET_NX`；`tryObjectEncoding(c->argv[2])` 把值对象按内容尝试转成整型/紧凑编码；进入 `setGenericCommand(c, OBJ_SET_NX, argv[1], &argv[2], NULL, UNIT_SECONDS, NULL, NULL, NULL)`。没有 expire，跳过过期归一化；没有 `OBJ_SET_GET`，不吐旧值。`current = lookupKeyWriteWithLink(c->db, key, &link)` 找到（或没找到）键，`found` 记下。`(flags & OBJ_SET_NX && found)` 为真 → `addReply(c, abort_reply ? abort_reply : shared.null[c->resp])`：NULL abort_reply 所以客户端收到 RESP 的 `$-1`/`_`（nil），函数返回。没有写键、没有 `dirty++`、没有键空间通知、没有改写传播命令。换成 `SETNX k v` 时同样的分支走 `abort_reply = shared.czero`，客户端会收到整数 `:0`；成功时 `ok_reply = shared.cone` 收到 `:1`。若键不存在，`found == 0`，条件通过：`setkey_flags` 带 `SETKEY_DOESNT_EXIST` 且没有 expire 所以不设 `SETKEY_KEEPTTL`；`setKeyByLink` 把值写进数据库（触发 `set` 键空间通知），`incrRefCount(*valref)` 从 1 提到 2 让 `c->argv` 与数据库各持一份，`server.dirty++`；最后 `addReply(c, shared.ok)` 回 `+OK`。

### 一次 SET k v NX 在键已存在时的路径

客户端发送 `SET k v NX`：`setCommand` 调 `parseExtendedStringArgumentsOrReply(c, 3, &args, COMMAND_SET)`，`args.flags` 里置上 `OBJ_SET_NX`；`tryObjectEncoding(c->argv[2])` 把值对象按内容尝试转成整型/紧凑编码；进入 `setGenericCommand(c, OBJ_SET_NX, argv[1], &argv[2], NULL, UNIT_SECONDS, NULL, NULL, NULL)`。没有 expire，跳过过期归一化；没有 `OBJ_SET_GET`，不吐旧值。`current = lookupKeyWriteWithLink(c->db, key, &link)` 找到（或没找到）键，`found` 记下。`(flags & OBJ_SET_NX && found)` 为真 → `addReply(c, abort_reply ? abort_reply : shared.null[c->resp])`：NULL abort_reply 所以客户端收到 RESP 的 `$-1`/`_`（nil），函数返回。没有写键、没有 dirty++、没有键空间通知、没有改写传播命令。换成 `SETNX k v` 时同样的分支走 `abort_reply = shared.czero`，客户端会收到整数 `:0`；成功时 `ok_reply = shared.cone` 收到 `:1`。若键不存在，`found == 0`，条件通过：`setkey_flags` 带 `SETKEY_DOESNT_EXIST` 且没有 expire 所以不设 `SETKEY_KEEPTTL`；`setKeyByLink` 把值写进数据库（触发 `set` 键空间通知），`incrRefCount(*valref)` 从 1 提到 2 让 `c->argv` 与数据库各持一份，`server.dirty++`；最后 `addReply(c, shared.ok)` 回 `+OK`。若带 `EX 10`，则先算出绝对毫秒，写完后 `dbRefreshLink`、`setExpireByLink` 设过期并把 `*valref` 更新为可能重分配后的对象，再把命令改写成 `SET k v PXAT <绝对毫秒>` 传播。

### 一次 INCR 在原位改值

设键 `counter` 当前值是整型编码的 41（`o->refcount == 1`、`o->encoding == OBJ_ENCODING_INT`）。`INCR counter` → `incrCommand` → `incrDecrCommand(c, 1)`：`lookupKeyWriteWithLink` 找到 `o`，`checkType(c, o, OBJ_STRING)` 通过，`getLongLongFromObjectOrReply(c, o, &value, NULL)` 把值取成 41。溢出检查通过，`value = 41 + 1 = 42`。因为 `o && o->refcount == 1 && o->encoding == OBJ_ENCODING_INT && 42 >= LONG_MIN && 42 <= LONG_MAX`，走 `new = o; o->ptr = (void*)((long)value)`——**不分配任何新对象**，只是把 `ptr` 字段换成新整数。`updateKeysizesHist(c->db, OBJ_STRING, sdigits10(oldvalue), sdigits10(value))` 把「键值尺寸直方图」从 2 位改到 2 位（41→42 位数没变）。若值是从 99 加到 100，直方图从 2 位移到 3 位；若 `o->refcount > 1`（多个键指向同一个共享对象）或 `o` 不存在，则 `createStringObjectFromLongLongForValue(value)` 新建对象，存在则 `dbReplaceValueWithLink`、不存在则 `dbAddByLink`。随后 `addReplyLongLongFromStr(c, new)`、`keyModified`、`notifyKeyspaceEvent(NOTIFY_STRING, "incrby", key, db->id)`、`dirty++`。客户端收到整数 42。下一次 `INCR` 同样原地改 `o->ptr` 为 43。整个命令没有 sds 的分配与释放，只有一次整数换算和一次指针赋值，这是字符串类型上最便宜的写路径。

## 边界与常见误解

1. **「GET 一个不存在的键是错误」——不是。** `lookupKeyReadOrReply(c, key, shared.null[c->resp])`：键不存在时回 nil 并返回 `C_OK`；`GETDEL` 也会在此时直接返回，不尝试删除。
2. **「GET 遇到非字符串键回 nil」——不是。** `getGenericCommand` 在键存在时 `checkType(c, o, OBJ_STRING)`，类型不符会回 `WRONGTYPE` 错误；只有 `MGET` 对非字符串键回 nil（它用 `o->type != OBJ_STRING` 判断后 `addReplyNull`）。
3. **「SET 带已过去的过期时间会写入再等删除」——不是。** `checkAlreadyExpired(milliseconds)` 为真时：不写键；若键已存在则 `dbDelete` 并把命令改写成 `DEL`/`UNLINK` 传播、发 `del` 通知、`server.dirty++`；`server.stat_expiredkeys++`；仍向客户端回 `OK`。键不存在时只加过期计数、回 OK。
4. **「带相对 TTL 的 SET 传播原始命令」——不是。** 带 `EX/PX/EXAT` 时一律传播成 `SET key value PXAT <绝对毫秒>`（已是 `PXAT` 时不改写）；若命令恰好是 `SET key value EX/PX/EXAT ttl` 且 `c->argc == 5`，原地替换第 3、4 个参数，否则 `rewriteClientCommandVector` 重写成 5 个参数，把 `NX/XX/GET` 等额外选项一并剥掉。
5. **「SET ... GET 会传播 GET」——不会。** 用了 `GET` 又没有过期选项时，`setGenericCommand` 末尾会把每个 `GET` 参数置为 NULL（`rewriteClientCommandArgument(c, j, NULL)`）；有过期选项时整条命令已经重写过，同样不会带 GET。
6. **「IFDEQ 的摘要参数随便填」——不是。** 比较前先 `validateHexDigest(c, match_value->ptr)` 校验参数是十六进制摘要，否则直接回错误返回。
7. **「NX 和 IFXX 可以同时给」——不行。** 解析器里 `cond_mut_excl` 把 NX/XX/IFEQ/IFNE/IFDEQ/IFDNE 放在同一个互斥集合里，只能选一个（其他选项重复出现则按语法错误处理）。
8. **「INCR 总是能成功」——不是。** `incrDecrCommand` 在相加前检查 `long long` 溢出（`incr<0 && old<0 && incr < LLONG_MIN-old` 或对称的正向条件），溢出回 `increment or decrement would overflow`；`DECRBY` 还要单独检查 `incr == LLONG_MIN` 时取负溢出。
9. **「INCRBYFLOAT 可以让结果变成 NaN 或 Infinity」——不是。** 结果为 `isnan/isinf` 时报 `increment would produce NaN or Infinity` 并返回，不写库。
10. **「SETRANGE 的 offset 任意大都会分配」——不是。** 先在 `checkStringLength` 里用 `offset + value_len` 与 `server.proto_max_bulk_len` 比较（并且检查溢出），超限回 `string exceeds maximum allowed size (proto-max-bulk-len)`；否则才 `sdsgrowzero` 补零。
11. **「SETRANGE 落在字符串尾部之外是错误」——不会。** 键存在时 `newLen = max(oldLen, offset + value_len)`，`sdsgrowzero(kv->ptr, offset+value_len)` 把中间用零字节填满，再 `memcpy`；回 `newLen`。键不存在且 `value_len == 0` 时回 0，不创建键。
12. **「APPEND 对已存在的键可以直接在 argv 上改」——不行。** 命令参数可能是共享对象，`dbUnshareStringValueByLink` 先保证独占，才 `sdscatlen`；键不存在时 `tryObjectEncoding` 后 `dbAddByLink` 并回 `stringObjectLen`。

## 关键取舍



**源码事实：** 写入路径用 `lookupKeyWriteWithLink` 一次拿到值与链接，注释明确说明是为了避免二次查找触发 rehash 使 `link` 失效。**源码事实：** 过期时刻已到的 SET 不写键而是删键，并把命令改写成 DEL/UNLINK 传播。**源码事实：** 带相对 TTL 的 SET 一律传播为 `PXAT` 绝对时间戳。**源码事实：** GETRANGE 对整型编码的值必须先 `ll2string` 转成可寻址的字节序列。**源码事实：** `checkStringLength` 用 `server.proto_max_bulk_len` 作为写入长度的闸门，超限报 "string exceeds maximum allowed size (proto-max-bulk-len)"。

**架构推论：** 把 SET 全家族的语义收敛进一个带 flag 的函数，省掉了每个变体各写一遍「NX/XX 判定 + 过期处理 + 传播改写」的三份副本；代价是 flags 位运算的可读性下降，新人很难从 `setGenericCommand` 看出 SETNX 与 SET 的差别在哪几行。**架构推论：** 传播统一改写成绝对时间戳，可以让副本与 AOF 重放不依赖各自的时钟，规避 TTL 漂移；代价是持久化流里丢掉了原始的相对 TTL 形态（语义等价但可读性变差）。**架构推论：** GETRANGE 不拷贝子串、直接引用底层缓冲区回复，省一次内存分配与拷贝；代价是回复内容在对象被修改前必须保持有效——这靠 Redis 单线程语义兜底，多线程引擎必须改成拷贝。**架构推论：** 把「过期时刻已到」定义为「删除而非写入」，让键空间通知如实反映磁盘上发生的事，代价是统计口径与通知口径需要分开维护。

### 写路径的「一次查找」约束

`lookupKeyWriteWithLink` 同时返回 kvobj 与 `dictEntryLink`。注释说明为什么后续的 IFEQ 比较、`setKeyByLink` 必须复用这个 kvobj 与链接：再查一次就可能触发 rehash 步骤，使 `link` 失效。于是「先查后改」的每一步都拿着同一个链接——写值的 `setKeyByLink(c, c->db, key, valref, setkey_flags, &link)`、刷新链接的 `dbRefreshLink`。同时 `setKeyByLink` 会触发键空间通知，之后必须重新 `dbRefreshLink` 才能调用 `setExpireByLink`——因为后者可能重新分配对象（注释：`setExpireByLink may reallocate the object`，需要把 `*valref` 更新为新对象）。这一串约束是哈希表 rehash 与键空间埋点交互后的产物。

### 传播为什么统一成绝对时间戳

带相对 TTL 的写入传播为 `SET key value PXAT <绝对毫秒>`，让副本与 AOF 重放都不依赖各自机器的时钟与命令到达时间；代价是持久化流里看不到原始的 `EX 10` 形态。带 GET 的写入在传播里把 GET 剥掉是因为副本不需要获取旧值——它只关心结果状态。

### 一次查找的约束与已过期 SET 的双重口径

`lookupKeyWriteWithLink` 同时返回 kvobj 与 `dictEntryLink`。注释说明为什么后续的 IFEQ 比较、`setKeyByLink` 必须复用这个 kvobj 与链接：再查一次就可能触发 rehash 步骤，使 `link` 失效。于是「先查后改」的每一步都拿着同一个链接：写值的 `setKeyByLink(c, c->db, key, valref, setkey_flags, &link)`、刷新链接的 `dbRefreshLink`。`setKeyByLink` 会触发键空间通知，之后必须重新 `dbRefreshLink` 才能调用 `setExpireByLink`——后者可能重新分配对象，需要把 `*valref` 更新为新对象。

### 已过期 SET 的两种口径

`expire && checkAlreadyExpired(milliseconds)` 时，源码注释写明了两种观察角度的差别：**从统计角度看**，相当于「插入（可能是覆盖）了一个新键然后立刻过期」——所以 `server.stat_expiredkeys++` 并照常回 OK；**从键空间通知的角度看**，要如实反映实际发生的事——删掉旧键、没有插入新键——所以键存在时 `dbDelete`、`keyModified`、发 `del` 通知、`dirty++`，并把命令改写成 `DEL`/`UNLINK` 传播给副本。这一分支是「SET 带绝对过期时间已经过去」这一边界情况的专门处理：否则键会在写入后立刻被过期删除，对模块和副本都不好解释。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_string.c` | `setGenericCommand` | SET 全家族的写入入口：过期归一化、NX/XX 与条件匹配、过期时刻的删除语义、写入与传播改写 |
| `src/t_string.c` | `getGenericCommand` | 读取入口：按键取值、类型检查、回 bulk；键不存在回 nil 且不算错误 |
| `src/t_string.c` | `getrangeCommand` | 取子串：索引归一化、整型编码的字节化、直接引用底层缓冲区回复 |

### 符号与文件对应

- `src/t_string.c`：`checkStringLength`（26）、`setGenericCommand`（87）、`getExpireMillisecondsOrReply`（250）、`parseExtendedStringArgumentsOrReply`（302）、`setCommand`（436）、`setnxCommand`（447）、`setexCommand`（452）、`psetexCommand`（457）、`getGenericCommand`（462）、`getCommand`（476）、`getexCommand`（500）、`getdelCommand`（558）、`getsetCommand`（569）、`setrangeCommand`（581）、`getrangeCommand`（651）、`prefetchKeysBatch`（698）、`mgetCommand`（718）、`msetGenericCommand`（757）、`msetCommand`（814）、`msetnxCommand`（818）、`msetexCommand`（822）、`incrDecrCommand`（914）、`incrbyCommand`（962）、`decrbyCommand`（969）、`incrbyfloatCommand`（981）、`appendCommand`（1382）、`strlenCommand`（1425）、`lcsCommand`（1433）。
- 标志宏：`OBJ_SET_NX/XX/EX/PX/EXAT/PXAT/KEEPTTL/GET/PERSIST/IFEQ/IFNE/IFDEQ/IFDNE`（60-73）。
- 命令表：`src/commands/string-set.json`、`string-get.json`、`string-incr.json`、`string-mget.json`、`string-mset.json`、`string-getrange.json`、`string-setrange.json`、`string-append.json`、`string-getex.json`、`string-getdel.json`。

## 参考



- [Redis 源码：t_string.c](https://github.com/redis/redis/blob/unstable/src/t_string.c)
- [Redis 文档：字符串数据类型](https://redis.io/docs/latest/develop/data-types/strings/)
- [Redis 命令：SET](https://redis.io/docs/latest/commands/set/)
- [Redis 命令：GETRANGE](https://redis.io/docs/latest/commands/getrange/)

- [Redis 源码：src/t_string.c（字符串命令实现）](https://github.com/redis/redis/blob/unstable/src/t_string.c)
- [Redis 命令文档：SET](https://redis.io/docs/latest/commands/set/)
- [Redis 命令文档：GET / GETRANGE / SETRANGE / APPEND](https://redis.io/docs/latest/commands/get/)
- [Redis 命令文档：INCR 与 INCRBYFLOAT](https://redis.io/docs/latest/commands/incr/)

- [Redis 源码：src/t_string.c（字符串命令实现）](https://github.com/redis/redis/blob/unstable/src/t_string.c)
- [Redis 命令文档：SET](https://redis.io/docs/latest/commands/set/)
- [Redis 命令文档：GET / GETRANGE / SETRANGE / APPEND](https://redis.io/docs/latest/commands/get/)
- [Redis 命令文档：INCR 与 INCRBYFLOAT](https://redis.io/docs/latest/commands/incr/)

## 与主核 / AI 的关系

「一族命令收敛成一个带 flag 的入口」这个做法主核可以直接借鉴：主核的多模态写入算子往往也有「覆盖/仅当不存在/仅当存在/带条件」几种变体，若各写一份，很容易出现某个变体漏掉条件判定或漏掉传播改写。Redis 这里的做法是让**唯一的写入点**负责条件、过期与传播三条不变量。

绝对时间戳传播对主核同样重要：主核是多写者引擎，副本若按各自时钟算 TTL 必然漂移，Redis 用「传播时把相对时间换成绝对时间戳」消除了这个偏差。

AI 侧常把 embedding 当字符串塞进 Redis，这时有两个坑要避开：一是整型编码（值能表示成整数时会切换到 int 编码），GETRANGE 会先 `ll2string` 还原，这是本分支的真实行为；二是 Redis 的字符串是**字节串**不是文本，多字节 UTF-8 的下标语义与字节下标一致，按「字符数」切片的直觉在这里不成立。
