---
project: memcached
feature: text-protocol-dispatch
title: "Memcached 文本协议的分派：一行命令怎么被切成命令字、按长度 sort 出命令号，再落进 switch；未命中的命令去 text_cmd_entries[] 查第二张表"
page_type: feature
schema_version: 2
refs:
  - path: proto_text.c
    symbols: [try_read_command_ascii, process_command_ascii, process_request, text_cmd_entries, process_update_command, process_get_command, process_stat, process_watch_command, process_meta_command, process_mset_command, process_version_command, process_quit_command, conn_set_state, conn_new_cmd, conn_mwrite, conn_closing, out_string, pr, command, cmdlen, text_cmd_entry, CMD_MG, CMD_MS, CMD_ME, CMD_MN, CMD_MA, CMD_MD, CMD_GET, CMD_GETS, CMD_GAT, CMD_GATS, CMD_DELETE, CMD_INCR, CMD_DECR, CMD_TOUCH, CMD_SET, CMD_ADD, CMD_APPEND, CMD_PREPEND, CMD_REPLACE, CMD_CAS, CMD_QUIT, CMD_VERSION, CMD_STATS, CMD_WATCH, PROCESS_REQUEST_OK, PROCESS_REQUEST_CMD_NOT_FOUND, PROCESS_REQUEST_BAD_FORMAT, PROCESS_REQUEST_ERROR]
  - path: proto_parser.c
    symbols: [process_request, mcmc_tokenize, mcmc_token_get, process_arithmetic_cmd, process_delete_cmd, process_touch_cmd, process_mget_cmd, process_mdelete_cmd, process_marithmetic_cmd, _process_request_meta, _process_request_mset, _process_request_gat, _process_request_simple, _process_request_storage, _process_request_key, add_delta, item_get_locked, do_item_unlink, do_item_remove, item_touch, realtime, EXPTIME_TO_POSITIVE_TIME, NON_NUMERIC, EOM, DELTA_ITEM_NOT_FOUND, DELTA_ITEM_CAS_MISMATCH, KEY_MAX_LENGTH, MCP_PARSER_KEY, pout_string]
---

# Memcached 文本协议的分派

<figure class="wiki-viz" data-viz="memcached-f02-text-protocol-dispatch" data-kind="flow-chart" data-title="Memcached 文本协议分派：一行命令从读缓冲到处理函数的路径"></figure>


## 先讲个场景

客户端在一条 TCP 连接上发来一个以 `set` 开头的命令行（行尾是回车加换行，后面跟着一段值字节）。服务端要做的第一件事不是执行它，而是**认出这是哪条命令**：命令字是 `set`，后面三个参数是 flags、过期时间、数据长度。认完之后才决定走「更新路径」还是「读取路径」。

Memcached 的文本协议散在三处：`memcached.c` 里 `try_read_command_ascii` 的注册、`proto_text.c` 里的 `process_command_ascii` 与分派表、`proto_parser.c` 里的 `process_request` 解析与若干 `process_*_cmd`。这一页把「一帧命令从缓冲到函数指针」这条路走一遍。一条连接上可能连着发好几行命令（pipeline），服务端不会等一条写完才读下一条：每次只切一行出来处理，处理完把起点往前挪到下一行，状态机再决定接着读、等数据补全，还是切去写回复。这就是缓冲里的字节是「滞」着被消费的——每次命令行处理完，起点前移、长度减少。

「一行一命令」还有个历史包袋：行尾并不严格要求回车加换行，代码里写着「我本想严格但没做到，得向后兼容」，于是解析时得先自己判断倒数第二个字节是不是回车。

## 一句话职责

- `try_read_command_ascii` 在 `rcurr` 起、`rbytes` 长的读缓冲里找第一个 `\n`，切出一行交给 `process_command_ascii`。
- `process_command_ascii` 先 `process_request` 解析出命令号 `pr.command`，再按命令号做一次 `switch`；`PROCESS_REQUEST_CMD_NOT_FOUND` 时改查 `text_cmd_entries[]` 这张表。
- 每个命令的处理函数（`process_get_command`、`process_update_command` 等）在 `proto_parser.c` 里，负责回包与改状态。

- 这一页只讲“从读缓冲到处理函数”这一戟，不讲各命令的存储语义（那属于 item 与协议处理两页）。
- 分派的输入是一个（指针，长度）对，输出是对连接状态的修改与一条回包。

## 机制是什么

### 读一行：try_read_command_ascii

函数在 `proto_text.c`：`rbytes == 0` 直接 `return 0`。`memchr(c->rcurr, '\n', c->rbytes)` 找到行尾；找不到时有个特例：若 `rbytes > 2048`，它会忽略前导空格后检查是否以 `get ` / `gets ` 开头——不是就把连接置成 `conn_closing`（注释：这一定是多键读取，否则该断开）。若是多键读，还会 `rbuf_switch_to_malloc` 把读写缓冲换成 malloc 出来的大缓冲。找到 `\n` 之后：`cont = el + 1`，记 `last_cmd_time = current_time`，调用 `process_command_ascii(c, c->rcurr, cont - c->rcurr)`，再把 `rbytes` 减去这一行的长度、`rcurr` 前移。

### 认命令：process_request

它在 `proto_parser.c`。流程是：命令长度不足 4（两个字符 + `\r\n`）直接返回 -1；剥掉行尾——倒数第二个字节是 `\r` 则 `endlen = cmdlen - 2`，否则 `endlen = cmdlen - 1`（注释承认「我本想严格要求 `\r\n` 但从来没做到，得向后兼容」）；`memchr(command, ' ', endlen)` 找到第一个空格，`cl` 就是命令字的长度。

`switch (cl)` 按命令字长度分档：**2 个字符**全是 `m` 开头的元命令（`mg`/`ms`/`md`/`mn`/`ma`/`me`），**3 个字符**是 `get`/`gat`/`set`/`add`/`cas`，**4 个字符**是 `gets`/`incr`/`decr`/`gats`/`quit`，**5 个字符**是 `touch`/`stats`/`watch`，**6 个**是 `delete`/`append`，**7 个**是 `replace`/`prepend`/`version`。每个分支给 `cmd` 赋一个 `CMD_*` 常量并调用对应的 `_process_request_*` 解析参数。

### 分派：process_command_ascii

它先 `mcp_parser_t pr = {0}`、`resp_start(c)`，然后 `int ret = process_request(&pr, command, cmdlen)`。`ret == PROCESS_REQUEST_OK` 就进大 `switch (pr.command)`：`CMD_GET` 走 `process_get_command(c, t, &pr, storage_get_item, _NO_CAS, _NO_TOUCH)`，`CMD_SET` 走 `process_update_command(c, &pr, resp, NREAD_SET, false)`，`CMD_MS` 走 `process_mset_command`，`CMD_STATS` 走 `process_stat`，`CMD_QUIT` 走 `process_quit_command`……

### 为什么「等一行」而不是「等一帧」

文本协议的命令行本身就是完整的一条命令头，而值字节是另外一段。考虑到读缓冲里可能只到了半行，最简单的做法是先找到换行符：找不到就等，找到了就把这一行当作一条命令框交出去。要带值的命令 —— `set` 这一类 —— 命令行里只有一个数字当长度，那时再让连接状态机读掉剩下的字节。

所以「原地切行」是这个协议的基础作法：不把整个请求读成一个 buffer 再解析，而是按需从这个流式缓冲里一段一段地取出来。

### 主循环与函数指针

连接对象上有一个字段 `try_read_command`，类型是函数指针。连接初始化时按协议类型给它赋值：文本协议是 `try_read_command_ascii`，二进制协议是 `try_read_command_binary`，协商协议是 `try_read_command_negotiate`，还有 UDP 与代理各一个。状态机每轮都只调这个指针，不关心具体是哪种协议 —— 这就是“同一个状态机跑多种协议”的做法。

### 行尾的两种写法

什么时候前半字节为空而后半字节是换行符：代码里 `cmdlen < 4` 也走不到……行尾判断只异常地检查倒数第二个字节是不是回车，不是就当作不带回车的行；所以两种写法都被接受，而命令字的长度取自空格位置与行尾之间的差。

## 数据结构长什么样

### 两个「命令」不是一回事

| 层 | 名称 | 值 |
|---|---|---|
| 协议面 | 字符串 `"set"`、`"get"`、`"mg"` | ASCII |
| 内部 | 枚举 `CMD_SET`、`CMD_GET`、`CMD_MG` | 整数，供 switch |

`process_request` 的职责就是把左边的字符串翻成右边的枚举，并把参数解析进 `mcp_parser_t`（字段 `request`、`reqlen`、`keytoken`、`klen`、`vlen`、`command`、`cmd_type`、`tok`）。

### 分派表的第二张表

`static const struct text_cmd_entry text_cmd_entries[]` 在 `proto_text.c` 里定义，每一项是 `{名字, 处理函数}`，以 `{NULL, NULL}` 结尾。按指定下标初始化的数组，条目有 `shutdown`、`slabs`、`cache_memlimit`、`flush_all`、`lru_crawler`、`verbosity`、`lru`，条件编译下还有 `debugtime`/`debugitem`/`misbehave`/`extstore`/`refresh_certs`。`proto_text.c` 里查找时逐个 `strlen(e->s) == len && strncmp(e->s, cm, len) == 0`，相等就调用 `e->func(c, &pr)`。

### 返回值枚举

`process_request` 有三种结果：`PROCESS_REQUEST_OK`（进 switch）、`PROCESS_REQUEST_CMD_NOT_FOUND`（去查表，查不到回 `ERROR`）、`PROCESS_REQUEST_BAD_FORMAT` 与 `PROCESS_REQUEST_ERROR`（回 `CLIENT_ERROR bad command line format`；后者还会 `conn_set_state(c, conn_mwrite)` 并设 `close_after_write`）。

### mcp_parser_t 的字段

`mcp_parser_t` 由 `process_command_ascii` 在栈上初始化（`mcp_parser_t pr = {0}`），传指针给 `process_request`，再传给各 `process_*_cmd`。字段包括 `request`/`reqlen`（整行）、`keytoken`（键在第几个 token）、`klen`、`vlen`、`command`、`cmd_type`、`tok`（切分结果）。验证：`process_arithmetic_cmd` 读 `pr->klen` 与 `MCP_PARSER_KEY(pr)`，`_process_request_gat` 从 `tok` 里取第 3 个 token。

### 命令类型也有归类

`process_request` 里还能看到 `type` 变量：`CMD_TYPE_GENERIC`、`CMD_TYPE_GET`、`CMD_TYPE_META`、`CMD_TYPE_STORAGE` 等。它给「同一类命令」归类，后续处理可以按类而不是按单个命令号走——`process_get_command` 的四个调用点（get/gets/gat/gats）就是靠两个布尔参数区分，而不是各写一份。

### text_cmd_entries[] 的形状

数组元素 `struct text_cmd_entry { const char *s; void (*func)(conn *, mcp_parser_t *); }`，下标用 `[text_cmd_shutdown]` 这种带名字的枚举。最后一项 `{NULL, NULL}` 是哨兵，循环 `for (int x = 0; text_cmd_entries[x].s; x++)` 靠它停。

### 一个具体行的 token 长相

以 `get k1 k2` 为例：`mcmc_tokenize` 切出三个 token（命令 + 两个键），`pr->keytoken = 1` 表示键从第 1 个 token 起；`mget` 时 `tok.ntokens` 会比 1 大很多，这正是多键读取能一次返回多条的原因。命令字号与 token 数的组合，就是 `process_request` 返回 OK 之后处理函数最关心的两样东西。

### 命令字的长度分档表

| 命令字长度 | 命令 | 解析函数 |
|---|---|---|
| 2 | mg / ms / md / mn / ma / me | `_process_request_meta` 或 `_process_request_mset` |
| 3 | get / gat / set / add / cas | `_process_request_simple` / `_process_request_gat` / `_process_request_storage` |
| 4 | gets / incr / decr / gats / quit | 同上 |
| 5 | touch / stats / watch | `_process_request_simple` 或直接 `mcmc_tokenize` |
| 6 | delete / append | 各自剶一个 |
| 7 | replace / prepend / version | 各自剶一个 |

### 返回值枚举的四个值

`PROCESS_REQUEST_OK`：进入按命令号分派的大 switch。`PROCESS_REQUEST_CMD_NOT_FOUND`：命令词没被认出，改查 `text_cmd_entries[]`。`PROCESS_REQUEST_BAD_FORMAT`：回 `CLIENT_ERROR bad command line format`，连接可继续用。`PROCESS_REQUEST_ERROR`：回同样的话，但还会 `conn_set_state(c, conn_mwrite)` 并设 `close_after_write`——写完就关。

### 一行命令在堆上的一份状态

命令解析时的临时状态全在 `mcp_parser_t` 里，它是栈上的变量（`mcp_parser_t pr = {0}`）；好处是一个连接不需要为每条命令分配一块解析状态，什么时候都是一份。不好处是解析结果不能跨命令保留，下一行命令重新切一遍 token。

### 命令字拆分的输入位置

从一行里拆出命令字的位置双对比看：摹一种是“先切字符串”（开销一次分配），这里是“按位置读”（零分配）。`process_request` 得到的是 `command` 指针与 `cmdlen`，后续所有 `_process_request_*` 都只读指针不复制字节串。

### 回包对象在哪里

`process_command_ascii` 调 `resp_start(c)` 准备一个 `mc_resp`；这个对象装在连接上。各命令处理函数拿的是同一个 `resp` 指针，回包文本也在它里累积 —— 多键读能把多条响应拼在一次写里，靠的就是这个共享的回包对象。

## 怎么实现的

### 未命中分支怎么走

`process_command_ascii` 里那段 `else if (ret == PROCESS_REQUEST_CMD_NOT_FOUND)`：先把命令的第一个 token 取出来（`mcmc_token_get(pr.request, &pr.tok, 0, &len)`），然后在 `text_cmd_entries[]` 上线性查找；找到就调 `e->func(c, &pr)` 直接返回。还有一个特殊判断：若第二个 token 以 `HTTP/` 开头，就把连接关掉并记 `close_reason = ERROR_CLOSE`——这是为了挡掉 HTTP 客户端误连。

### 返回值决定连接状态

每条 `switch` 分支处理完都会调用 `conn_set_state(c, conn_new_cmd)` 或让它回到写状态。例如 `CMD_MG` 会看 `resp->io_pending`：有挂起 I/O 就 `conn_resp_suspend(c, resp)`，否则 `conn_new_cmd`。`CMD_MN` 回一行 `MN` 并把状态设成 `conn_mwrite`（注释说 mn 强制立即回写刷新）。**读命令之后的状态迁移，是这套协议能流水线处理的关键**。

### 解析函数的写法

`_process_request_meta` 与 `_process_request_simple` 都调 `mcmc_tokenize` 把整行切成 token；`_process_request_mset` 额外取出第 3 个 token 当数据长度（`mcmc_token_get_32`），检查 `vlen < 0 || vlen > (INT_MAX - 2)` 后 `vlen += 2`——加 2 是因为值后面还要跟 `\r\n`。`_process_request_gat` 同样先 `mcmc_tokenize(pr->request, pr->reqlen, &pr->tok, 255)`。

### 命令实现的三个例子

`process_arithmetic_cmd`（incr/decr）：检查键长、用 `mcmc_token_get_u64` 取 delta，再调 `add_delta`；返回 `NON_NUMERIC` 回「cannot increment or decrement non-numeric value」、`EOM` 回「out of memory」、`DELTA_ITEM_NOT_FOUND` 记 miss 并回 `NOT_FOUND`。`process_delete_cmd` 用 `item_get_locked(key, nkey, t, DONT_UPDATE, &hv)` 找条目，找到就 `do_item_unlink` + `STORAGE_delete` + `do_item_remove` 并回 `DELETED`，找不到记 `delete_misses` 回 `NOT_FOUND`，最后 `item_unlock(hv)`。`process_touch_cmd` 先用 `realtime(EXPTIME_TO_POSITIVE_TIME(exptime_int))` 换算过期时间，再 `item_touch`，回 `TOUCHED` 或 `NOT_FOUND`。

### 命令变量 `cl` 的来源

`process_request` 开头先把行尾算出来（`endlen`）；然后 `memchr(command, ' ', endlen)` —— 注意搜索范围是 `endlen`，不包含行尾；找到空格就用它的位置当“命令字长度”，找不到（单词命令如 `quit`）就把整行长度当作它。于是 `switch (cl)` 既能区分一词命令与带参数命令，也能让 `get` 与 `gets` 落到不同分档。

### 类型对不对要看参数解析的返回询

分档只属于命令字，参数在之后解析：`_process_request_storage`、`_process_request_simple`、`_process_request_gat`、`_process_request_mset` 这些函数把它们的返回值写给 `ret`；任何一个失败都会让 `process_request` 提前返回 `PROCESS_REQUEST_BAD_FORMAT` 之类。这就是“先认命令、再认参数、后分派”的三步，任一步出错都不进分派。

### 并发与不共享状态

解析用的 `mcp_parser_t` 在栈上，不属于连接对象；本地变量 `cmd`、`type`、`ret` 都在函数作用域内。悄处都是不共享的。唯一共享的是 `c`（连接）与 `t`（线程局部）。

### 一个具体例子：get 与 gets 的拆分

两者只差一个字母，但在 `process_request` 里落到不同的两个 `case`（3 个字符与 4 个字符）。分派时却走同一个函数 `process_get_command`，区别在两个布尔参数：`_NO_CAS` 与 `_DO_CAS`、`_NO_TOUCH` 与 `_DO_TOUCH`。也就是说这四种变体（get / gets / gat / gats）都只是同一个函数的不同参数组合。

### 改状态的位置在哪边

命令处理函数里改状态的发生在两个地方：一是处理函数内部（如 `process_update_command` 能 `conn_set_state(c, conn_nread)`）；二是 `process_command_ascii` 的每个 `case` 末尾（如 `CMD_MN` 设 `conn_mwrite`）。两处都在修改同一个连接状态字段，这是为什么“同一条命令的状态可能被两处改动”。

### 还有一层：`process_update_cmd_start`

`process_update_command` 开头调 `process_update_cmd_start(c->thread, pr, resp, comm, handle_cas)`；这类 `_start` 函数里才是真正去找既有项目、判存在与否、按 comm 分配新旧条目的地方。本页按“分派层”为界，不展开这一层。

## 一次操作里数据怎么变

### 一次 set 的往返

1. `try_read_command_ascii` 找到行尾，切出一行，`rcurr` 前移、`rbytes` 减掉；
2. `process_request` 认出 `set` → `CMD_SET`，`_process_request_storage` 把键、flags、exptime、数据长度解析进 `pr`；
3. `process_command_ascii` 里 `CMD_SET` → `process_update_command(c, &pr, resp, NREAD_SET, false)`；
4. 这条函数的返回决定连接状态：若还要读数据就进 `conn_nread` 等剩下的 `vlen` 字节；读完再进写状态回 `STORED`。

### 一次 mg 的往返

`CMD_MG` → `process_mget_cmd(t, &pr, resp, storage_get_item)`；它可能挂起 I/O（`resp->io_pending`）并 `conn_resp_suspend`，否则回 `conn_new_cmd`。这解释了为什么元读能异步：处理函数只负责发起，回写由状态机在后面做。

### 一行读错会怎样

命令字认不出（`cmd == -1`）：`_process_request_unknown(pr)` 后返回 `PROCESS_REQUEST_CMD_NOT_FOUND`，去查表也查不到就 `out_string(c, "ERROR")`，连接仍然可用。解析失败（`PROCESS_REQUEST_BAD_FORMAT`）回 `CLIENT_ERROR bad command line format`；`PROCESS_REQUEST_ERROR` 除了回同样的话还会关连接。这三条路径的区别是「可继续、可继续但回错、回错后关闭」。

### 读进一行后的三种走法

命令行处理完之后，`process_command_ascii` 不返回结果而是直接改连接状态：普通命令回 `conn_new_cmd`（接着读下一行）；要写回复的进 `conn_mwrite`；出错的进 `conn_closing`。这三个状态分别对应「继续读」「写完再读」「收尾」，状态机每轮就按这个状态做一件事。

### 一条 set 的回包怎么出来

`process_update_command` 调 `process_update_cmd_start` 拿到一个 `item`；再把 `c->item = it`、`c->ritem = ITEM_data(it)`、`c->rlbytes = it->nbytes`、`c->cmd = comm` 各放进连接状态，然后 `conn_set_state(c, conn_nread)`。连接下一步就是把值字节读进 `c->ritem` 指向的位置。读完之后回包在这里按 `ret` 分出四种：`STORED` / `EXISTS` / `NOT_FOUND` / `NOT_STORED`，默认走 `SERVER_ERROR Unhandled storage type.`。最后 `item_remove(c->item)` 把这份引用还回去。

不能立即拿到 item 时（比如内存不足乎抜不出块），函数走 `conn_swallow` 和 `c->sbytes = pr->vlen`：不回错误而是**先把值字节吞掉**，再回错。这一手是因为协议上读请求和读数据两步，不吞掉会把值当成下一条命令解释。

### 一条 delete 的两个结果

`process_delete_cmd` 里 `item_get_locked` 拿到就记 `delete_hits`，拿不到就记 `delete_misses`；两者回的都是确定答案（`DELETED` / `NOT_FOUND`），不会造成下一步状态差异：都回到 `conn_new_cmd`。这一点与写命令不同——写命令要等值字节到齐才能回。

### 一条命令从开始到结束的四步

1. `try_read_command_ascii` 找到 `
`，切出一行，把 `rcurr` 指到下一行开头、`rbytes` 减少；
2. `process_command_ascii` 调 `process_request` 得到命令号与参数；
3. 按 `pr.command` 调对应处理函数；
4. 处理函数改状态：写命令可能进 `conn_nread`，读命令可能挂起 I/O，完之后回 `conn_new_cmd` 或 `conn_mwrite`。

每一步都只动一个字节范围：第一步动读缓冲的起点，第二步读参数，第三步改 item，第四步改连接状态。把四步连起来就是一条命令的完整路径。

## 关键取舍

- **按长度 switch 而不是查表**：比较次数少、无内存分配；代价是新加命令要同时改 switch 与枚举。
- **两段式分派（switch + text_cmd_entries[]）**：常走的命令走 switch（编译期跳转表），少数运维命令放表里；代价是「命令存在哪里」有两处，加命令得知道去哪边。
- **零拷贝切行**：process_command_ascii 直接拿到指向 c->rcurr 的指针；代价是命令解析必须原地（parse in place），处理函数不能假定这块内存比当前行活得更久。
- **行尾宽松**：只认换行符 LF，
 可有可无；代价是解析里多了「倒数第二字节是不是回车」的判断与历史注释。

- **把命令号存在枚举里而不是字符串里**：分派层只认整数，拉开了“解析”与“执行”两个词汇；代价是解析层与执行层要同时知道这套枚举。
- **行尾不严格**：可以接受早年客户端，也让测试工具容易写；代价是解析器要多一次回车判断，且“什么算一行”随协议馆而异。
- **一个状态机跑多协议**：`try_read_command` 函数指针让文本与二进制共用同一个连接状态机；代价是状态机必须甸弃协议细节，径由各协议自己的函数处理。

## 边界与常见误解

- **以为 try_read_command_ascii 返回 1 就代表处理成功**：返回 1 只表示「切走了一行」；处理是否成功由回复决定。找不到行尾返回 0；超长且非多键读返回 1 并关连接。
- **以为命令字必须是小写**：case 2 里 cm[0] == 'm' 只认小写 m；大小写敏感。
- **以为 process_request 返回 OK 就代表参数都合法**：参数解析可能返回 bad format 或 error，处理函数里还有二次检查（如 nkey > KEY_MAX_LENGTH）。
- **以为 text_cmd_entries[] 里也有 get/set**：那些走 switch；表里是 slabs、flush_all、lru 这类运维/管理命令。
- **以为解析函数会拷贝命令行**：它接的是指向连接读缓冲的指针，原地切分，没有中间字符串；所以任何延迟使用那个指针的代码都会指到被覆盖的内存。
- **以为行长没有上限**：命令行超过 2KB 还没动到行尾时，只有以 get / gets 开头的多键读拥有转 malloc 缓冲的特权，其他都被断开。

- **以为 `mcp_parser_t` 会拿到命令的拷贝**：`pr.request` 指向的是连接读缓冲里的原字节，没有拷贝；任何把这个指针存起来延迟使用的代码都是错的。
- **以为命令行处理是同步的**：读命令可能挂起 I/O（`resp->io_pending`）并把连接暂停；写命令还要等值字节读完。回包是在后续状态里发的，不是在处理函数返回前发。
- **以为未命中命令会直接断开连接**：只回 `ERROR`，连接还能继续用；真正断开的是 HTTP 客户端误连（第二个 token 以 `HTTP/` 开头）与超长非多键读。
- **以为 `conn_set_state` 只在处理函数里调**：`process_command_ascii` 也在调，而且每条分支都有一个；状态机的走向由这些调用定。

## 源码落点

- proto_text.c：try_read_command_ascii（约 357 行）、process_command_ascii（1529 行）、text_cmd_entries[]（1507 行）、process_stat（514 行）、process_update_command（764 行）、process_get_command（429 行）、process_watch_command（961 行）。
- proto_parser.c：process_request（163 行）、process_arithmetic_cmd（856 行）、process_delete_cmd（900 行）、process_touch_cmd（945 行）、process_mget_cmd（984 行）、process_mdelete_cmd（1525 行）、process_marithmetic_cmd（1660 行）。
- memcached.c：c->try_read_command = try_read_command_ascii;（747 行附近）与各协议类型的选择。

## 参考

- [Memcached 源码仓库](https://github.com/memcached/memcached)：proto_text.c、proto_parser.c、memcached.c，本页全部符号的出处。
- [Memcached 协议文档](https://github.com/memcached/memcached/blob/master/doc/protocol.txt)：文本协议命令的语义原文。

## 与主核 / AI 的关系

「一帧一行、原地切分、按长度 switch」这套文本协议解析的写法，适合用在一个低延迟的本地缓存或调试接口上：解析成本与命令字长度成正比，没有哈希与分配。另一个值得借的是**返回码与连接状态的分离**：解析函数只管给结果枚举，连接状态机的迁移放在调用方统一处理。主核若要提供文本控制面（类似 redis-cli 那种），可以照这两层拆。

另一个可以带走的细节是「命令字按长度分档」这一手：它把常见命令的分支集压到两三个里面，比对整个命令表逐条比较快得多。对 AI agent 而言，这个技巧适用于「工具名与参数都是固定形式的受控协议」，不适用于自由形式的模型输出。
