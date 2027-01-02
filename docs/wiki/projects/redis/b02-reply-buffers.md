---
project: redis
feature: reply-buffers
page_type: feature
schema_version: 2
refs:
  - path: src/networking.c
    symbols: [addReplyBulkCBuffer, addReplyErrorObject, addReplyLongLong, addReplyArrayLen, addReplyNull]
---

# 回复编码与缓冲

<figure class="wiki-viz" data-viz="redis-b02-reply-buffers" data-kind="flow-chart" data-title="# 回复编码与缓冲"></figure>

## 一句话职责


把命令的结果按 RESP 协议编码成字节，塞进客户端的输出缓冲——先是每个客户端自带的静态缓冲，溢出后再转进一条 `clientReplyBlock` 链表。

Redis 客户端的输出缓冲与 RESP 编码：静态缓冲 c->buf（PROTO_REPLY_CHUNK_BYTES = 16 KB）承接小回复，溢出的部分追加到 c->reply 的 clientReplyBlock 链表；所有 addReply* 先过 _prepareClientToWrite 闸门（脚本/模块客户端、CLOSE_ASAP、REPLY_OFF/SKIP、主库、无连接的假客户端分别跳过），再按 c->resp（2 或 3）把整数/数组/批量串/错误/空值编码成字节写进缓冲，命令实现从不直接碰 socket。

## 先讲个场景

服务端在处理一条命令：它要在客户端的输出缓冲里写上回复。最简单的回复可能只有 `+OK\r\n` 五个字节；也可能是 `GET` 一个大值返回几兆的批量字符串；还可能是 `KEYS` 返回的一个元素数事先不知道的数组。命令实现并不直接写套接字，它调用一组 `addReply*` 函数把回复的 RESP 编码写进客户端的输出缓冲；真正的发送由事件循环的写路径完成。

输出缓冲分两级：`client` 结构体里嵌着一块初始 16 KB 的静态缓冲 `c->buf`，绝大多数回复放得下，写入只是往数组里拷字节、推进一个位置指针；装不下的部分追加到一个链表 `c->reply`，链表的节点是一块块 `clientReplyBlock`。写之前还要过一道闸：这个客户端现在该不该收到回复？脚本或模块内部那些没有 socket 的客户端、被标记「尽快关闭」的、执行了 `CLIENT REPLY OFF` 的、主库连接、加载 AOF 用的假客户端，都不该产生回复——这个判断集中在 `_prepareClientToWrite` 里。编码本身按客户端协商的 RESP 版本分支：二进制安全是默认，RESP3 才有的 map、集合、属性等类型只在协商后使用；整数、数组、批量串、错误、空值这几种最常见形态各有对应的函数。

## 数据结构长什么样


### `clientReplyBlock` 与 `c->reply`

```c
typedef struct clientReplyBlock {
    size_t size, used;
    char buf[];
} clientReplyBlock;
```

每个块是一段「头 + 变长数据区」的连续内存，`size` 是容量、`used` 是已写入的字节数，`buf` 是紧跟其后的数据。它作为值放在 `listNode` 里，挂在 `client` 的 `list *reply` 上。`createClient` 时对链表注册了 `listSetFreeMethod(c->reply, freeClientReplyValue)` 与 `listSetDupMethod(c->reply, dupClientReplyValue)`：释放/复制节点值时有专门的函数。

### 回复计数字段

`client` 里有 `size_t reply_bytes`、`reply_bytes_shared`、`reply_bytes_unshared`：分别表示输出缓冲占用的总字节数、可共享（引用对象）的字节数、不可共享的字节数。`bufpos`（静态缓冲已用）、`sentlen`（静态缓冲已发出的字节数）、`woff` 用于写偏移。软上限达到的时刻记在 `obuf_soft_limit_reached_time`（上限判定在 b03）。

### 等待写入的队列

`server.clients_pending_write`：待写队列（`client->clients_pending_write_node` 是其链表节点）。`_prepareClientToWrite` 里 `putClientInPendingWriteQueue(c)` 把客户端挂上这个队列；`putClientInPendingWriteQueue` 的注释写明它「不安装写 handler」，而是留到 `handleClientsWithPendingWrites` 里统一处理。此外还有 `server.clients_to_close`（异步释放）和 `client->pending_ref_reply_node`（回复中引用了大对象时挂到 `server.clients_with_pending_ref_reply`）。

### 一条回复被分片写入时字节摆在哪

回复编码之后，写进缓冲的并不是一个语义化的回复对象，而是一串已经编好的字节；但在它前面有一个很小的段头，记着这一段的类型与长度。为什么要有段头？因为段有几种不同的来源：有的段是直接拷贝进来的字节片段，有的段是「引用式」的——只记下一个对某个大字符串对象的引用和它的引用计数，真正的字节在写出时才去取。段头让写入路径不重新解析内容就能判断这一段该怎样取出、怎样计入已写字节、怎样在结束后释放引用。静态缓冲里的段紧挨着放，回复链表的每个块里也同样是这样的段序列；两级的区别只在于一块是结构体内的固定区域、另一块是链表节点里的动态区域。

### 与输出缓冲相关的客户端字段

客户端上有几个和输出缓冲相关的计数：一个是当前静态缓冲用到了哪里（已写字节数与已发出字节数分别记）、一个是链表里各块的字节计数合计，还有共享字节与非共享字节的分开计数（引用式段占的字节单列，便于限制共享对象的占用）。此外有一个记录「输出缓冲软上限最早是在什么时候达到的」的时间戳，和一个「待写客户端队列」的链表节点：客户端一旦产生回复且此刻没有待写数据，就会被挂到全局的待写队列上，让睡前钩子能把它找出来写。还有一个「有待发引用的客户端」链表节点，用来在需要对被引用对象做保护性操作时找出这些客户端。

## 机制是什么


Redis 的客户端输出缓冲是**两级**的：

1. **静态缓冲** `c->buf`：客户端结构体里的一块连续内存，初始大小 `PROTO_REPLY_CHUNK_BYTES`（`src/server.h` 里定义为 `16*1024`，即 16KB）。用 `zmalloc_usable` 分配，分配器多给的那部分空间记在 `c->buf_usable_size` 里。
2. **回复链表** `c->reply`：一个 `list`，节点值是 `clientReplyBlock`。静态缓冲装不下的部分追加到这里，新块至少 `PROTO_REPLY_CHUNK_BYTES` 大小。

编码入口是一批 `addReply*` 函数。命令实现只管调这些函数，一个字节都不碰 socket——真正写出去是 b04 的事；缓冲装不下怎么办、要不要断开客户端，是 b03 的事。

本页覆盖五种回复形态：整数（`addReplyLongLong`）、数组（`addReplyArrayLen`）、批量串（`addReplyBulkCBuffer`）、错误（`addReplyErrorObject`）、空值（`addReplyNull`）。

### 为什么缓冲分两级而不是一个动态数组

回复的第一段字节写在固定大小的小缓冲里，意味着绝大多数命令（`+OK`、整数、短字符串）只需一次检查、一次内存拷贝，没有分配与链表遍历；只有真正大的回复（大值、许多元素）才会溢出到链表块，而且块用「尾插、只追加」的方式写到最后一个块——写者只需要记住最后一个块的已用字节。反过来，写 socket 时也从第一个块往下消费：已写完的静态缓冲部分用一个偏移量 `sentlen` 表示，链表块写完就删。这样读写两个方向都能按顺序推进，不需要把整段回复拼成一块。

## 怎么实现的



**写入闸门 `_prepareClientToWrite`。** 所有 `addReply*` 在真正写之前都要过这一关，返回 `C_ERR` 表示这次回复不该产生。它的判断顺序是：

- 带 `CLIENT_SCRIPT` 或 `CLIENT_MODULE` 标志 → 直接返回 `C_OK`。源码注释：Lua 客户端根本没有 socket，不装任何 handler。
- 带 `CLIENT_CLOSE_ASAP` → 返回 `C_ERR`。已经决定要关掉了，不必再写。
- 带 `CLIENT_REPLY_OFF` 或 `CLIENT_REPLY_SKIP`（且不是 `CLIENT_PUSHING`）→ 返回 `C_ERR`。这两个标志对应 `CLIENT REPLY OFF` 与 `CLIENT REPLY SKIP`。
- 带 `CLIENT_MASTER` 且没有 `CLIENT_MASTER_FORCE_REPLY` → 返回 `C_ERR`。注释：主库不收回复，除非显式要求。
- `!c->conn` → 返回 `C_ERR`，注释点名这是「加载 AOF 用的假客户端」。
- 最后，若客户端在主线程上且当前没有待发回复，就 `putClientInPendingWriteQueue(c)`——挂进待写队列而不是立刻装可写事件。

**`addReplyLongLong`。** 整数回复。值为 0 时直接用共享对象 `shared.czero`，值为 1 时用 `shared.cone`；其余走 `_prepareClientToWrite` 后调 `_addReplyLongLongWithPrefix(c, ll, ':')`，即输出 `:<数字>\r\n`。

**`addReplyArrayLen`。** 数组长度。先 `serverAssert(length >= 0)`，再过闸门，最后 `_addReplyLongLongMBulk(c, length)`——前缀换成了 `*`，输出 `*<数字>\r\n`。

这两条路径背后共用一段共享头逻辑。`_addReplyLongLongWithPrefix` 的注释写明：`$3\r\n`、`*2\r\n` 这类头部在协议里出现得极其频繁，所以准备了一批共享对象。当数值落在 `OBJ_SHARED_BULKHDR_LEN` 以内（`src/server.h` 定义为 32）且非负时，直接取 `shared.mbulkhdr[ll]` / `shared.bulkhdr[ll]` / `shared.maphdr[ll]` / `shared.sethdr[ll]` 的字节，一个字节都不额外生成；超出范围才用 `ll2string` 现场拼 `"<前缀><数字>\r\n"`。`OBJ_SHARED_HDR_STRLEN` 宏（同一文件）给出这些共享头的实际长度：小于 10 的是 4 字节，否则 5 字节。

**`addReplyNull`。** 空值。RESP2 下发 `$-1\r\n`，RESP3 下发 `_\r\n`——分支依据是 `c->resp`。同一族里 `addReplyNullArray` 在 RESP2 下是 `*-1\r\n`、RESP3 下仍是 `_\r\n`，源码注释解释 RESP3 里已经没有「空数组」这个概念。

**`addReplyBulkCBuffer`。** 批量串。这是本次改动后的一条新路径，注释说明了它的设计意图：把 `"$<len>\r\n"` 头在栈上拼好，把 payload **按引用**交出去（不拷进临时缓冲），然后头、载荷、尾随 CRLF 三段**一次性**成批写入——把原来每调用一次就扫一遍的三趟压成一趟，载荷大小不限。

实现上：先过闸门；栈上开一块 `char hdrbuf[LONG_STR_SIZE + 3]`，注释标注「`$` + 最多 20 位十进制（64 位）+ `\r\n`，`LONG_STR_SIZE` 已经算进了结尾的 NUL」。若 `len < OBJ_SHARED_BULKHDR_LEN`（32），头部直接指向 `shared.bulkhdr[len]->ptr`，`hdr_len` 取 `OBJ_SHARED_HDR_STRLEN(len)`，注释标注「直接指向共享对象，不用拷贝」；否则在栈上用 `ll2string` 手工拼。最后构造 `replySegment seg[3]`，三段分别是头、载荷、`"\r\n"`，交给 `_addReplySegmentsToBufferOrList`。

**`addReplyErrorObject`。** 错误回复。它要求传入的对象**以 `-ERRORCODE` 开头、以 `\r\n` 结尾**（注释原文：「Unlike addReplyErrorSds and others alike which rely on addReplyErrorLength」）。实现只有两步：先 `addReply(c, err)` 把整段协议字节写进输出缓冲，再 `afterErrorReply(c, err->ptr, sdslen(err->ptr)-2, 0)`——长度减 2 是为了忽略尾部那对 `\r\n`，后处理这一步做统计与日志。

`afterErrorReply` 里有一处分流值得注意：模块客户端（`CLIENT_MODULE`）的错误不会被立即统计，而是塞进 `c->deferred_reply_errors` 链表，注释解释了两类模块调用者的差别——`RM_Call` 的错误并不返回给客户端所以不该计数，而 `RM_ReplyWithError` 的错误之后会被主线程并入真实客户端。普通客户端则走 `server.stat_total_error_replies++` 与 `incrementErrorCount`（按错误码前缀分类，前缀搜索范围限制在 32 字符内）。

底层还有 `addReplyErrorLength`：若传入串不是以 `-` 开头就自动补 `-ERR `，然后补 `\r\n`。`addReplyProto` 则是更底层的入口——只过闸门再 `_addReplyToBufferOrList`。

**批量写入的落点 `_addReplySegmentsToBufferOrList`。** 它做四件事：

1. `CLIENT_CLOSE_AFTER_REPLY` 直接返回。
2. 副本客户端特判：`unlikely(clientTypeIsSlave(c))` 时用 `logInvalidUseAndFreeClientAsync` 断开。注释写明理由：复制链路只用来传数据不产生回复，「这是检查命令是否产生了回复的最简单方式」。
3. 累加 `c->net_output_bytes_curr_cmd`，并调 `reqresSaveClientReplyOffset(c)`（注释说这是幂等的）。
4. **push 消息延后**：若客户端带 `CLIENT_PUSHING`、且它就是 `server.current_client`、且正在执行的命令不是「以 push 作回复」的命令（`cmdHasPushAsReply`），那么这些字节被写进 `server.pending_push_messages` 而不是直接进回复缓冲。注释解释：PUBLISH 到自己订阅的通道时，push 消息要排在命令回复之后（`multi-exec` 期间尤其重要）。注释还指出 `SUBSCRIBE` 命令族是例外——它们本身就是 push 作回复。

最后逐段写入：先 `_addReplyPayloadToBuffer(c, s, len, PLAIN_REPLY)`，写不下的尾部再 `_addReplyPayloadToList(c, c->reply, s + reply_len, len - reply_len, PLAIN_REPLY)`。函数上方的注释说明了「隐式溢出」的语义：一旦某段溢进链表，后续段就整体路由到链表，顺序不变。

**两级缓冲的落点。** `_addReplyPayloadToBuffer` 只在 `c->reply` 链表为空时才写静态缓冲（注释：链表里已经有东西就不能再往静态缓冲里塞），否则直接返回 0，让调用方把数据交给链表。`_addReplyPayloadToList` 先尝试追加到链表尾节点 `clientReplyBlock`：尾节点是编码缓冲且放得下就追加，放不下就新建；尾节点不是编码缓冲而新数据需要编码，就不能追加（注释：「tail is non-encoded but new payload needs encoding, can't append」）。新建节点时按 `zmalloc_usable` 分配，**至少** `PROTO_REPLY_CHUNK_BYTES`（16KB）大小，并把分配器的内部碎片算进 `tail->size`。新节点建好后 `c->reply_bytes += tail->size`，并立刻调 `closeClientOnOutputBufferLimitReached(c, 1)`——这是写入侧唯一的超限检查点。

### 延迟长度的回填

对长度未知的聚合（数组、映射、集合），`addReplyDeferredLen(c)` 在输出缓冲里先写一个占位（一个空节点/零长度）；后续 `addReply*` 追加元素；最后 `setDeferredArrayLen(c, node, length)`（或 `setDeferredMapLen`/`setDeferredSetLen`/`setDeferredAggregateLen`）把占位处的长度改写成真正的长度。实现上占位放在输出缓冲的当前位置，回填时读出元素数并就地写入，不移动已写入的字节。`setDeferredReply(c, node, s, length)` 则是把某个延迟回复直接设置为给定的字节串（用于「内容已知但长度未知」的场合）。`addReplyDeferredLen`/`setDeferred*Len` 在 RESP2 与 RESP3 下分别写 `*<n>` 与 `%<n>`/`~<n>` 等前缀。

### 写出缓冲时两级的顺序

写一个客户端的待发回复时，先看静态缓冲中尚未发出的部分，从已发出偏移处往套接字写；若这一批写完，就把静态缓冲的两个位置计数都归零，因为这里的字节已经全部交付。接着沿回复链表从头依次取块写，每写完一块就把对应的链表节点删掉并释放；若某一刻套接字再次写不动，为这个客户端注册可写事件回调，等它可写时从这里继续。正常的顺序保证：静态缓冲里的内容总是早于链表里的内容被写；同一个客户端上多条命令的回复按产生顺序排进这两级缓冲，写出去也保持同样的顺序。

## 一次操作里数据怎么变


### 一条 `GET key` 的回复从命令代码到输出缓冲

假设 `c->resp == 2`，值是一个 10 字节的字符串 `"0123456789"`。

1. 命令实现调用 `addReplyBulk(c, obj)`（或 `addReplyBulkCBuffer(c, p, 10)`）。
2. 入口先 `_prepareClientToWrite(c)`：不是脚本/模块客户端、未标 `CLIENT_CLOSE_ASAP`、未静音、不是主库、有 `conn` → 返回 `C_OK`；若主线程且当前无待发回复，调 `putClientInPendingWriteQueue(c)` 把 `c` 挂进待写队列。
3. 编码：写入 `"$10\r\n"`（`cliWriteResp[0]='$'`，`ll2string` 转长度，`\r\n`），再写 10 字节内容，再写 `"\r\n"`。每段都经 `addReplyProto` → `_addReplyToBufferOrList` → `tryAddPayload` 尝试放进 `c->buf[c->bufpos]`：放得下就拷进去、`bufpos` 前进（`sizeof(payloadHeader) + len` 的检查）；放不下就 `_addReplyPayloadToList` 在 `c->reply` 尾部找当前块追加或新建一个 `clientReplyBlock` 并 `listAddNodeTail`。
4. `c->reply_bytes` 等计数随之增加。命令返回；`call` 继续做统计与传播。
5. 本轮事件循环回到 `beforeSleep` → `handleClientsWithPendingWrites()`：对队列里的客户端调 `writeToClient(c, 0)`，先把 `c->buf[0..bufpos)` 写到 socket，再按链表顺序写各块；若写不完，为它安装写 handler（`sendReplyToClient`），下次套接字可写时继续写。
6. 写完后：静态缓冲计数复位（`bufpos`/`sentlen` 归零），链表节点被逐个删除释放。`c->reply_bytes` 归零。

### 数组回复的占位、追加与回填

以一次返回未知元素个数的键列表为例。命令实现先调用一个「延迟长度」的追加函数：它在缓冲的当前末尾写入一段占位，记下这个占位在缓冲中的位置并把它作为句柄返回。随后每扫描到一个键，就调用一次追加批量串的函数写进它的编码；这些字节可能落在静态缓冲里，也可能因为太大落到链表的当前块里。元素全部写完后，命令实现拿这个句柄调用聚合长度的回填函数，把占位处改成真正的元素数量。如果元素很多、占位与结尾分处静态缓冲与多个链表块也不影响回填：占位就是一个带固定宽度前缀的记录，回填按前缀宽度重新写出长度再挪动后续若干字节，所以它能跨过块边界正确处理。最终读出去的字节是一段完整的协议编码。

## 边界与常见误解


1. **「命令实现直接写 socket」——不是。** 它们只调 `addReply*` 往输出缓冲追加编码后的字节；真正写 socket 是事件写路径（`writeToClient` 等）的事。
2. **「回复先写静态缓冲、满了才用链表」——是。** `c->buf` 16 KB 固定；放不下的部分追加到 `c->reply` 的块链表；块按需扩容（每块至少 `PROTO_REPLY_CHUNK_BYTES`）。
3. **「每个 `addReply*` 都会产生回复」——不一定。** 先过 `_prepareClientToWrite`：`CLIENT_CLOSE_ASAP`、`CLIENT_REPLY_OFF`/`SKIP`（非 `PUSHING`）、主库（无强制标志）、无连接的假客户端都返回 `C_ERR`，不写任何字节。
4. **「脚本/模块客户端也被检查」——它们直接放行。** `CLIENT_SCRIPT | CLIENT_MODULE` 在闸门第一行就返回 `C_OK`，因为这类客户端根本没有 socket。
5. **「数组长度一定先知道」——可以延迟回填。** `addReplyDeferredLen` 先占位、`setDeferredArrayLen`/`setDeferredMapLen`/`setDeferredSetLen`/`setDeferredReply` 在元素写完后回填长度或内容。
6. **「输出缓冲没有上限」——上限在 b03。** `client-output-buffer-limit` 的判定不在本页：本页只是两级缓冲与编码入口；超限时是断开、还是截断，由输出缓冲上限规则决定。

7. **「每条回复的编码字节一定整段连续存放」——不一定。** 它们可能横跨静态缓冲与多个链表块、也可能互相共享同一块来复用写线程读；读取时按缓冲顺序拼出即可。
8. **「回复字节数和对象大小相同」——不一定。** 引用式段只记对象引用并单列共享字节数；协议前缀与结尾等也计入网络输出字节数，所以输出缓冲的字节计数与对象本身的大小并不是同一个东西。

## 关键取舍


**源码事实：** 输出缓冲分两级，静态缓冲初始 16KB（`PROTO_REPLY_CHUNK_BYTES`），溢出后转进链表，新链表块同样至少 16KB。**源码事实：** 长度头在数值小于 `OBJ_SHARED_BULKHDR_LEN`（32）时直接复用共享对象，一个字节都不生成。**源码事实：** `addReplyBulkCBuffer` 用三段式 `replySegment` 一次成批写入，payload 按引用传递不拷贝。**源码事实：** 静态缓冲只在链表为空时使用；一旦数据进了链表，静态缓冲就不再接收新数据。**源码事实：** 输出缓冲超限检查发生在**新建链表块**的时刻（`_addReplyPayloadToList`）以及编码引用写入的时刻（`_addBulkStrRefToBuffer`），不是在每次追加时。

**架构推论：** 「编码」与「发送」彻底分离，使命令实现完全不知道 socket 的存在，回复路径因此可以在未来换成别的传输而不动命令代码。**架构推论：** 共享长度头 + 按引用 payload，是「少生成字节」与「少拷贝字节」两个方向上的优化：前者省的是栈上 `ll2string` 的开销，后者省的是把大 value 复制进缓冲的内存带宽。**架构推论：** 静态缓冲优先、链表兜底，让绝大多数小回复一次分配都不需要额外 malloc；代价是一旦越过阈值就会额外分配 16KB 的块，短期内存占用可能反而变大。**架构推论：** 超限检查放在「新建块」而不是「每次追加」，是因为追加路径在热路径上、必须足够快；代价是单个大块在写入过程中可能已经超限，等下一块才被发现。

### 固定 16 KB 的静态缓冲 vs 纯动态缓冲

固定大小缓冲让写者路径上「放得下」的检查非常简单（`bufpos + len <= usable_size`），命中时不需要任何分配与函数调用链；不命中时干脆全走链表，短修改也不会让静态缓冲反复重新分配。代价是一部分内存（16 KB）几乎被每个连接预留：空闲连接也占着这块，所以连接数多时这些缓冲占了内存的大头，见 `c->buf_usable_size` 与客户端内存统计。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/networking.c` | `addReplyLongLong` | 整数回复：0/1 走共享对象，其余输出 `:<数字>\r\n` |
| `src/networking.c` | `addReplyArrayLen` | 数组回复：断言长度非负后输出 `*<数字>\r\n`，小数值复用共享头对象 |
| `src/networking.c` | `addReplyBulkCBuffer` | 批量串回复：栈上拼长度头或复用共享头，载荷按引用三段成批写入 |
| `src/networking.c` | `addReplyErrorObject` | 错误回复：写出整段 `-CODE ...\r\n`，再走错误统计与日志后处理 |
| `src/networking.c` | `addReplyNull` | 空值回复：RESP2 发 `$-1\r\n`，RESP3 发 `_\r\n` |

### 符号与文件对应

- `src/networking.c`：`_prepareClientToWrite`、`prepareClientToWrite`、`addReply`、`addReplyProto`、`addReplyBulkCBuffer`、`addReplyBulk`、`addReplyLongLong`、`addReplyArrayLen`、`addReplyErrorObject`、`addReplyNull`、`addReplyDeferredLen`、`setDeferredArrayLen`、`setDeferredReply`、`tryAddPayload`、`_addReplyToBufferOrList`、`putClientInPendingWriteQueue`、`writeToClient`、`sendReplyToClient`。
- `src/server.h`：`PROTO_REPLY_CHUNK_BYTES`、`clientReplyBlock`、`client` 的 `buf`/`bufpos`/`reply`/`reply_bytes` 等字段、`clients_pending_write`、`CLIENT_REPLY_OFF`/`CLIENT_REPLY_SKIP`/`CLIENT_PUSHING`。

## 参考


- [Redis 源码：networking.c](https://github.com/redis/redis/blob/unstable/src/networking.c) —— 回复编码与输出缓冲的完整实现。
- [Redis 源码：server.h](https://github.com/redis/redis/blob/unstable/src/server.h) —— `PROTO_REPLY_CHUNK_BYTES`、`OBJ_SHARED_BULKHDR_LEN` 等缓冲与共享头常量。
- [Redis 文档：RESP 协议规范](https://redis.io/docs/latest/develop/reference/protocol-spec/) —— 各种回复类型在线路上的确切字节形态。
- [Redis 文档：内存优化](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/memory-optimization/) —— 输出缓冲占用与客户端内存的关系。

- [Redis 源码：src/networking.c（回复编码与输出缓冲）](https://github.com/redis/redis/blob/unstable/src/networking.c)
- [Redis 协议规范 RESP2/RESP3](https://redis.io/docs/latest/develop/reference/protocol-spec/)
- [Redis 文档：客户端输出缓冲限制](https://redis.io/docs/latest/develop/reference/clients/)

## 与主核 / AI 的关系

「命令实现只管调 `addReply*`、完全不碰连接」这条分层，主核可以直接借鉴：查询结果编码与传输解耦后，同一套算子既能服务协议客户端，也能服务内部调用。但 Redis 的两级缓冲是为**固定协议 + 固定连接模型**设计的，主核若要支持流式返回（如 AI 的逐 token 输出），静态缓冲加链表的模型不足以表达「还不知道总长度的长结果」，需要换成真正的流式/分块响应通道。共享头对象这类「小值免分配」的优化在主核收益有限，因为主核的返回值多是行集或二进制大对象；主核更该关注的是大对象是否被整块物化——Redis 的 `addReplyBulkCBuffer` 至少保证了载荷只拷一次。
