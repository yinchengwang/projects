---
project: postgres
feature: wal-rmgr-description
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/rmgrdesc/xactdesc.c
    symbols: [ParseCommitRecord, ParseAbortRecord, ParsePrepareRecord]
  - path: src/backend/access/rmgrdesc/heapdesc.c
    symbols: [heap_desc, heap2_desc, heap_xlog_deserialize_prune_and_freeze]
  - path: src/backend/access/rmgrdesc/xlogdesc.c
    symbols: [xlog_desc, xlog2_desc, get_checksum_state_string]
  - path: src/backend/access/rmgrdesc/nbtdesc.c
    symbols: [btree_desc, btree_identify]
  - path: src/backend/access/rmgrdesc/gindesc.c
    symbols: [gin_desc, gin_identify]
  - path: src/backend/access/rmgrdesc/hashdesc.c
    symbols: [hash_desc, hash_identify]
---

# WAL record 描述器

<figure class="wiki-viz" data-viz="postgres-b16-wal-rmgr-description" data-kind="flow-chart" data-title="WAL record 描述器：identify、desc 与共享的反序列化"></figure>

## 一句话职责


rmgr description 层把 record 的二进制 payload 与 `xl_info` 解码成可读的操作类型和字段文本，供 `pg_waldump` 等诊断工具理解 WAL，但不执行 redo。

WAL record 的公共头只有 rmgr ID、info 位与 payload；具体 payload 的二进制布局由各 rmgr 定义。resource manager vtable 的 `rm_identify(uint8 info)` 不看 record payload，只把 `xl_info` 转成操作名（如 `SPLIT_L`、`COMMIT`）；`rm_desc(StringInfo, XLogReaderState *)` 再从解码后的 record 读取结构体、block data、FPI 标志等字段，追加到输出缓冲区。`pg_waldump` 会借这组回调把 raw WAL 转成可审阅的描述。描述器只读 record buffer，输出文本，不回写 WAL，也不调用 redo apply。

## 先讲个场景


`pg_waldump` 打印出来的一行大概是这样的：「某个堆表的 INSERT，off: 5，flags: 0x00」；或者「一条事务提交记录，COMMIT，xid 是……，子事务有……，要删的文件有……」。这些文字不是硬编码在工具里的：WAL 本身只存了通用的头与一段字节，是各个资源管理器（rmgr）自己知道「我的记录长什么样」。于是每个 rmgr 都提供一组描述回调：`rm_identify` 只看 `xl_info` 给出一个短名字，`rm_desc` 读完整条记录并把细节追加到一个字符串里。
这套回调同时被后端（比如错误消息里打印一条记录）与前端工具（`pg_waldump`）使用。它只读、只输出，不修改任何东西；也不执行重做 —— 重做是另一个回调（`rm_redo`，在 b03）。它的价值在于：当你手上只有 WAL 文件、没有数据库时，它能告诉你这一条记录究竟做了什么。这一页讲描述器的接口约定、几个典型的实现（堆、B 树、事务、XLOG）、以及那份被 redo 与 desc 共用的反序列化代码。分派表本身在 b15。

## 数据结构长什么样


### 接口：`rm_identify` 与 `rm_desc`

`const char *rm_identify(uint8 info)` —— 入参只有一个字节。`void rm_desc(StringInfo buf, XLogReaderState *record)` —— 入参是解码器状态与一个可追加的字符串缓冲。两者都挂在 `RmgrData` 里（见 b15）。注意 `rm_identify` 的注释习惯：各实现都先做 `info & ~XLR_INFO_MASK` 或 `info & XLOG_XXX_OPMASK`，去掉不属于「类型」的位。`rm_desc` 里的 `record` 是已解码的：可以用 `XLogRecGetData(record)` 取主数据指针、`XLogRecGetInfo(record)` 取 info、`XLogRecHasBlockData(record, block_id)` 与 `XLogRecGetBlockData(record, block_id, &len)` 取块附属数据、`XLogRecGetOrigin(record)` 取复制源信息。

### 反序列化的结果：`xl_xact_parsed_commit` 一类结构

`xactdesc.c` 里有三个解析函数，把紧凑的字节流拆成「字段齐全的结构」：`ParseCommitRecord(uint8 info, xl_xact_commit *xlrec, xl_xact_parsed_commit *parsed)`、`ParseAbortRecord(...)`、`ParsePrepareRecord(...)`。结果结构里包含：`xact_time`、`xinfo`、`dbId`、`tsId`、`nsubxacts` 与 `subxacts`、`nrels` 与 `xlocators`、`nstats` 与 `stats`、`nmsgs` 与 `msgs`、`twophase_xid`、`twophase_gid`、`origin_lsn`、`origin_timestamp` 等。这些结构定义在 `xact.h` 里，字段顺序与 WAL 里的段顺序一致。

### 文件组织

`src/backend/access/rmgrdesc/` 下每个 rmgr 一个文件：`heapdesc.c`（heap 与 heap2）、`nbtdesc.c`（btree）、`gindesc.c`、`hashdesc.c`、`xactdesc.c`、`xlogdesc.c`、`mxactdesc.c`、`standbydesc.c` 等，加上公共的 `rmgrdesc_utils.c`。同一目录的 `README` 说明了输出格式的约定：键值对风格、顶层不加花括号、数组先给个数、尽量按记录里的字段顺序输出、同名键在同一层要唯一。它特别声明：这不是 API 规范，也不是交换格式，目前只有 heapam 与 nbtree 的描述例程完全遵循这些约定。### 输出缓冲：`StringInfo`

所有描述函数都往一个 `StringInfo buf` 里追加：它是一段可增长的内存，带 `data` 指针、`len` 已用长度、`maxlen` 容量，以及 `cursor`（用于解析时暂存位置）。`appendStringInfo(buf, fmt, ...)` 像 `printf` 一样格式化后追加；`appendStringInfoString` 追加一段现成的字符串。描述函数之间靠它传递「已经拼好的部分」—— 比如 `xact_desc_commit` 先拼基本信息，再调用子函数把子事务、待删文件、失效消息等追加到同一个缓冲里。这也是为什么 `rm_desc` 的返回类型是 `void`：结果全在 buf 里。

### 结构体与 WAL 格式的对应

每个描述函数里都会把主数据强转成某个 `xl_*` 结构体，这些结构体定义在各自 rmgr 的头文件（如 `heapam_xlog.h`、`nbtxlog.h`、`xact.h`）里，与写记录时用的是同一份定义。它们有的是定长头（如 `xl_heap_insert` 只有 `offnum` 与 `flags`），有的带柔性数组或后面跟着变长数据（如 `xl_xact_subxacts` 的 `subxacts[]`）。读变长部分时有两种办法：从结构体里的计数字段算出长度；或者按标志位决定这一段存不存在。两种办法在代码里都能看到，取决于该记录的设计。

### 几个共享的格式化工具

`rmgrdesc_utils.c` 提供 `array_desc(buf, array, elem_size, count, elem_desc, data)`：打印一个数组，每个元素交给 `elem_desc` 回调去格式化（它接收元素指针与一个 `data` 参数）。配好的回调有 `offset_elem_desc`（打印一个 `OffsetNumber`）、`redirect_elem_desc`（一对 offset，用箭头连起来）、`oid_elem_desc`（打印一个 OID）。另有 `infobits_desc`（把 `infobits_set` 的标志位展开成名字）、`standby_desc_invalidations`（打印一组失效消息）等，它们放在各 rmgr 自己的头里，但被多处共用。

## 机制是什么



WAL record 的公共头只有 rmgr ID、info 位与 payload；具体 payload 的二进制布局由各 rmgr 定义。resource manager vtable 的 `rm_identify(uint8 info)` 不看 record payload，只把 `xl_info` 转成操作名（如 `SPLIT_L`、`COMMIT`）；`rm_desc(StringInfo, XLogReaderState *)` 再从解码后的 record 读取结构体、block data、FPI 标志等字段，追加到输出缓冲区。`pg_waldump` 会借这组回调把 raw WAL 转成可审阅的描述。描述器只读 record buffer，输出文本，不回写 WAL，也不调用 redo apply。

本机制边界是**record 识别与描述**。`xactdesc.c` 的 `ParseCommitRecord` / `ParseAbortRecord` / `ParsePrepareRecord` 是共享的反序列化辅助：按 `xinfo` flags 顺序解释可选字段并填入 parsed 结构，供 backend redo 与 frontend `pg_waldump` 共用；各 `*_desc` 再把识别出的字段格式化为字符串。它不负责 rmgr vtable 如何注册、如何分派（b15），也不负责 record 写入时如何组装 payload（b01），更不负责 redo 将页面改成什么状态（b03）。

所有 rmgr 的描述函数通常由统一的 `RmgrTable` 指针调用，实际通用调用方对描述函数的 `StringInfo` 追加结果与 identifier 文本做组合；工具层提供 record/block 的通用摘要。各 rmgr 描述器独立按自己的 payload schema 解释数据，因此跨版本兼容和格式正确性依赖对应源码与 WAL 格式保持同步；未知 `xl_info` 分支通常不追加细节，而不是尝试“猜”结构体。

描述器这一层做的是「schema 的解释」：同一条记录对重做来说是「把这一页改成那样」，对描述器来说则是「按这个结构体把字段读出来、拼成文字」。两者共享同一个前提 —— 记录的格式由 rmgr 定义 —— 但目的不同：redo 要改变数据，desc 只要说明它。把两者分开（不同回调）的好处是：打印不需要一个可用的数据库（前端工具也能用），重做也不需要构造任何字符串。

为什么描述器要放在后端源码目录里、却能给前端工具用？因为前端工具（`pg_waldump`）会把同一份解码代码与描述函数编译进去。为了做到这一点，这些函数不能依赖后端的全局状态（如共享内存、当前事务、内存上下文里的钩子），只能使用传入的 `XLogReaderState` 与 `StringInfo`。`heap_xlog_deserialize_prune_and_freeze` 的注释就明确说：它放在 `heapdesc.c` 里，是为了让 `heap2_redo` 与 `heap2_desc` 共用，而后者被 `pg_waldump` 使用。这是「同一份解释代码服务多个程序」的做法。

从用户的视角看，`pg_waldump` 的输出分两部分：通用的部分（记录位置、长度、事务号、资源管理器与类型名、块引用的通用信息）与 rmgr 特有的部分（`rm_desc` 追加的细节）。前者由工具统一处理，后者才是每个 rmgr 的 `rm_desc` 负责的 —— 所以并不是所有信息都塞进 `rm_desc`。

## 怎么实现的



1. **先基于 info 字节识别类型。** 各 `*_identify` 对 `info & ~XLR_INFO_MASK` 做 switch，映射到稳定的英文短标签。比如 `btree_identify` 将 insert leaf/upper/meta/post、split、dedup、vacuum 等类型映射为对应字符串；`gin_identify` 与 `hash_identify` 也各自只看自己的 opcode 域。匹配不到的类型返回 `NULL`，不尝试从 payload 推断。
2. **再按 rmgr 格式解读 main data。** `heap_desc` 从 `XLogRecGetData(record)` 取 heap 主数据，先剥出 info mask，再从对应 `xl_heap_*` 结构读 offset、xmax、flags 等字段。`xlog_desc` 对 checkpoint、parameter change、end-of-recovery 等不同 record 解析不同结构，checkpoint 会输出 redo LSN、timeline、WAL level、next XID/epoch、commit timestamp xid 范围与 checksum state。
3. **需要时解析 block data。** 描述器通过 `XLogRecHasBlockData` / `XLogRecGetBlockData` 读取附加块 payload；heap prune record 的 freeze plans、redirect/dead/unused offset 数组是变长序列，`heap_xlog_deserialize_prune_and_freeze` 按 flags 顺序逐个消费游标并返回数组切片，`heap2_desc` 再把计数与数组内容格式化。`btree_desc` 的 vacuum/delete 同样把 block payload 交给 `delvacuum_desc` 解释 offset 与 posting TID 更新列表。
4. **结构体对齐不可假设。** `ParseCommitRecord` 一类 xact parser 根据 `xl_xact_xinfo.xinfo` 有条件地移动 `data` 指针，依次解释 db/tablespace、subxid、relfile locator、stats、invalidation、2PC 和 replication origin 等段；origin 字段前注释明确说此处不保证对齐，所以先 `memcpy` 到局部结构，再逐字段读取。prepare parser 则根据长度字段和 `MAXALIGN` 在 buffer 中定位 GID、subxids、relation locators、stats、messages。
5. **格式化的是人读信息，不是规范化对象。** `xact_desc` 调 parser 后将时间、父/子 XID、关系路径、stats 与 replication origin 输出到 `StringInfo`；`heap_desc` 输出 infobits 组合；`xlog_desc` 把 checksum enum 映成 `on` / `off` / `inprogress-*`；GIN recompress leaf 描述器会按 action 类型跳过插入段或 TID 数组，并对未知 action 输出未知值后停止解析该压缩数据段。
6. **特殊记录可以没有细节。** XLOG FPI 等分支明确留空，因为 record block image 与通用 block ref 足以表达，或 rmgr 主 payload 没有附加字段；`pg_waldump` 的通用 block ref 另由 `XLogRecGetBlockRefInfo` 处理，而不是所有信息塞进 rm_desc。

并发方面，描述函数只在调用方提供的已解码 record 上同步读内存，没有共享可变状态、LWLock 或等待者；生命周期由调用者持有 record buffer。错误边界来自结构字段本身：格式不匹配会出现错误描述或越界风险，所以 parser 必须跟 WAL schema 共同维护，而不是用 heuristics 宽容猜测。

1. **先基于 info 字节识别类型。** 各 `*_identify` 对 `info & ~XLR_INFO_MASK` 做 switch，映射到稳定的英文短标签。比如 `btree_identify` 将 insert leaf/upper/meta/post、split、dedup、vacuum 等类型映射为对应字符串；`gin_identify` 与 `hash_identify` 也各自只看自己的 opcode 域。匹配不到的类型返回 `NULL`，不尝试从 payload 推断。
2. **再按 rmgr 格式解读 main data。** `heap_desc` 从 `XLogRecGetData(record)` 取 heap 主数据，先剥出 info mask，再从对应 `xl_heap_*` 结构读 offset、xmax、flags 等字段。`xlog_desc` 对 checkpoint、parameter change、end-of-recovery 等不同 record 解析不同结构，checkpoint 会输出 redo LSN、timeline、WAL level、next XID/epoch、commit timestamp xid 范围与 checksum state。
3. **需要时解析 block data。** 描述器通过 `XLogRecHasBlockData` / `XLogRecGetBlockData` 读取附加块 payload；heap prune record 的 freeze plans、redirect/dead/unused offset 数组是变长序列，`heap_xlog_deserialize_prune_and_freeze` 按 flags 顺序逐个消费游标并返回数组切片，`heap2_desc` 再把计数与数组内容格式化。`btree_desc` 的 vacuum/delete 同样把 block payload 交给 `delvacuum_desc` 解释 offset 与 posting TID 更新列表。
4. **结构体对齐不可假设。** `ParseCommitRecord` 一类 xact parser 根据 `xl_xact_xinfo.xinfo` 有条件地移动 `data` 指针，依次解释 db/tablespace、subxid、relfile locator、stats、invalidation、2PC 和 replication origin 等段；origin 字段前注释明确说此处不保证对齐，所以先 `memcpy` 到局部结构，再逐字段读取。prepare parser 则根据长度字段和 `MAXALIGN` 在 buffer 中定位 GID、subxids、relation locators、stats、messages。
5. **格式化的是人读信息，不是规范化对象。** `xact_desc` 调 parser 后将时间、父/子 XID、关系路径、stats 与 replication origin 输出到 `StringInfo`；`heap_desc` 输出 infobits 组合；`xlog_desc` 把 checksum enum 映成 `on` / `off` / `inprogress-*`；GIN recompress leaf 描述器会按 action 类型跳过插入段或 TID 数组，并对未知 action 输出未知值后停止解析该压缩数据段。
6. **特殊记录可以没有细节。** XLOG FPI 等分支明确留空，因为 record block image 与通用 block ref 足以表达，或 rmgr 主 payload 没有附加字段；`pg_waldump` 的通用 block ref 另由 `XLogRecGetBlockRefInfo` 处理，而不是所有信息塞进 rm_desc。

并发方面，描述函数只在调用方提供的已解码 record 上同步读内存，没有共享可变状态、LWLock 或等待者；生命周期由调用者持有 record buffer。错误边界来自结构字段本身：格式不匹配会出现错误描述或越界风险，所以 parser 必须跟 WAL schema 共同维护，而不是用 heuristics 宽容猜测。

再补一点关于 `rm_identify` 的返回值的用途。它在 `pg_waldump` 的输出里充当「类型名」那一列，也被 `XLogRecord` 的调试输出与错误消息使用。它返回 `NULL` 表示「这个 info 值我不认识」；调用方通常会把 NULL 换成一个占位字符串。与之相对，`rm_desc` 对不认识的类型什么都不追加（或追加一个表示未知的短词）—— 两者的共同点是都不去猜。

最后是关于「谁调用它」。后端里有一处 `xlog_outdesc` / `xlog_outrec` 之类的调试函数会调用 `rm_desc`；但更常见的调用者是 `pg_waldump` 与 `pg_waldump --stats` 这类工具。`pg_waldump` 在解析参数后按段读 WAL，对每条记录先调 `XLogRecGetRmid` / `XLogRecGetInfo` 拿标识，再 `GetRmgr(...).rm_desc(...)`，把结果与通用信息一起打印出来。

## 一次操作里数据怎么变


### 一次 `xact_desc` 的调用

`xact_desc(StringInfo buf, XLogReaderState *record)`：`rec = XLogRecGetData(record)`；`info = XLogRecGetInfo(record) & XLOG_XACT_OPMASK`。若 `info` 是 `XLOG_XACT_COMMIT` 或 `XLOG_XACT_COMMIT_PREPARED`，把 `rec` 当作 `xl_xact_commit *`，调 `xact_desc_commit(buf, XLogRecGetInfo(record), xlrec, XLogRecGetOrigin(record))`；回滚分支类似；`XLOG_XACT_PREPARE` 调 `xact_desc_prepare`；`XLOG_XACT_ASSIGNMENT` 先 `appendStringInfo(buf, "xtop %u: ", xlrec->xtop)` 再 `xact_desc_assignment`；`XLOG_XACT_INVALIDATIONS` 调 `standby_desc_invalidations(buf, xlrec->nmsgs, xlrec->msgs, InvalidOid, InvalidOid, false)`。注释说明 ASSIGNMENT 分支故意忽略 WAL 记录自己的 xid，因为关心的是发出这条记录的顶层事务号与它报告的那些 xid。

### `ParseCommitRecord` 逐段往前走

`char *data = ((char *) xlrec) + MinSizeOfXactCommit`。先 `memset(parsed, 0, sizeof(*parsed))`，`parsed->xact_time = xlrec->xact_time`。若 `info & XLOG_XACT_HAS_INFO`：把 `data` 当 `xl_xact_xinfo *`，取 `xinfo`，`data += sizeof(xl_xact_xinfo)`。然后依次：若 `xinfo & XACT_XINFO_HAS_DBINFO` → 读 `xl_xact_dbinfo`（`dbId`、`tsId`）；`HAS_SUBXACTS` → 读 `xl_xact_subxacts` 的 `nsubxacts` 与 `subxacts`，`data += MinSizeOfXactSubxacts + n * sizeof(TransactionId)`；`HAS_RELFILELOCATORS` → 读 `nrels` 与 `xlocators`，跳过 `MinSizeOfXactRelfileLocators + nrels * sizeof(RelFileLocator)`；`HAS_DROPPED_STATS` → `nitems` 与 `items`；`HAS_INVALS` → `nmsgs` 与 `msgs`；`HAS_TWOPHASE` → `xl_xact_twophase` 的 xid，若还有 `HAS_GID` 就 `strlcpy` 出 GID 并跳过字符串；最后 `HAS_ORIGIN` → 先把 `xl_xact_origin` `memcpy` 到栈上（注释：「此后不保证对齐」），取 `origin_lsn` 与 `origin_timestamp`。

`ParsePrepareRecord` 不同：它的主体是 `xl_xact_prepare`，后面的子事务、关系、统计、消息等靠头部里的长度字段与 `MAXALIGN` 逐段定位（GID 是变长字符串）。

### 一次 `heap2_desc` 的 PRUNE 分支

若 `info` 是三个 PRUNE 之一：`xlrec = (xl_heap_prune *) rec`。若 `xlrec->flags & XLHP_HAS_CONFLICT_HORIZON`，从 `rec + SizeOfHeapPrune` 处 `memcpy` 出一个 `TransactionId` 并打印。再打印 `isCatalogRel`；若 `XLHP_VM_ALL_VISIBLE` 就拼出 `vm_flags`（可能带 `ALL_FROZEN`）。若块 0 有块数据：`cursor = XLogRecGetBlockData(record, 0, &datalen)`，调 `heap_xlog_deserialize_prune_and_freeze(cursor, xlrec->flags, &nplans, &plans, &frz_offsets, &nredirected, &redirected, &ndead, &nowdead, &nunused, &nowunused)`。这个函数按 `flags` 依次从游标里切出：`xlhp_freeze_plans`（`nplans` 与 `plans` 数组）、`xlhp_prune_items` 的 redirect 对（每个目标两个 `OffsetNumber`）、dead 的 offset 数组、unused 的 offset 数组；剩下的 `frz_offsets` 就是冻结偏移数组。随后用 `array_desc(buf, plans, sizeof(xlhp_freeze_plan), nplans, &plan_elem_desc, &frz_offsets)` 打印计划，redirected / dead / unused 也各用 `array_desc`。

### 一次 `xlog_desc` 的 checkpoint 分支

`info` 是 `XLOG_CHECKPOINT_SHUTDOWN` 或 `XLOG_CHECKPOINT_ONLINE` 时，把 `rec` 当作 `CheckPoint *`，打印 `redo`、`ThisTimeLineID`、`PrevTimeLineID`、`fullPageWrites`、`wal_level`（经 `get_wal_level_string`）、`logicalDecodingEnabled`、`nextXid`（以 epoch:xid 形式）、`nextOid`、`nextMulti`、`nextMultiOffset`、`oldestXid` 与它所在库、`oldestMulti` 与所在库、提交时间戳的 oldest/newest、`oldestActiveXid`、`dataChecksumState`（经 `get_checksum_state_string` 变成 on / off / inprogress-on / inprogress-off）。`xlog2_desc` 更简单：只有 `XLOG2_CHECKSUMS` 一种，打印新的校验状态。### 一个完整的例子：`btree_desc` 的 SPLIT 与 VACUUM

`btree_desc` 的开头与其它 desc 一样：`rec = XLogRecGetData(record)`、`info = XLogRecGetInfo(record) & ~XLR_INFO_MASK`，然后 `switch (info)`。`XLOG_BTREE_SPLIT_L` / `SPLIT_R` 把 `rec` 当作 `xl_btree_split *`，打印 `level`、`firstrightoff`、`newitemoff`、`postingoff` 四个字段。`XLOG_BTREE_VACUUM` 打印 `ndeleted` 与 `nupdated`，若 `XLogRecHasBlockData(record, 0)` 为真，再取块 0 的块数据调 `delvacuum_desc(buf, block_data, ndeleted, nupdated)` —— 被删与被更新的 offset 列表存在块数据里，不在主数据里。`XLOG_BTREE_DELETE` 除了打印 `snapshotConflictHorizon`、`ndeleted`、`nupdated`、`isCatalogRel` 之外，也同样调 `delvacuum_desc`。`XLOG_BTREE_META_CLEANUP` 则相反：它的 `xl_btree_metadata` 整个来自块 0 的块数据（`XLogRecGetBlockData(record, 0, NULL)`），主数据里没有。这两个例子说明：描述器必须知道「这条记录的哪个部分被放在主数据里、哪个部分被放在块数据里」。

### 解析一个变长记录：`ParsePrepareRecord` 的两种办法

提交记录靠 `xinfo` 标志位决定有哪些段；准备记录（`XLOG_XACT_PREPARE`）的主体是一个 `xl_xact_prepare`，其中的 `total_len` 与各段长度字段一起描述了后面的布局。解析时先读头部，再按 `MAXALIGN` 对齐把 GID、子事务数组、关系定位符数组、统计项、失效消息依次切出来。两种办法（标志位 / 长度字段）各有适用：标志位适合「段是可选的、每段有固定头」，长度字段适合「段是变长字符串或数组、需要按偏移定位」。

## 边界与常见误解


- 以为描述器会重放记录：不会。它只读已解码的内存、写字符串缓冲；修改数据页的是 `rm_redo`。
- 以为 `rm_identify` 需要看 payload：不需要，它只看 `xl_info` 的那几位；所以它能给出名字，但给不出细节。
- 以为不同 rmgr 的 `xl_info` 数值有统一含义：没有。各 rmgr 有自己的 opmask 与取值表，先按 `xl_rmid` 分派之后才轮到 `xl_info`。
- 以为 `rm_desc` 的输出是稳定接口：README 明说不是 API 规范也不是交换格式；只有堆与 B 树的例程目前遵循那份约定。
- 以为主数据与块数据是一回事：不是。`XLogRecGetData` 取主数据；块数据要用 `XLogRecGetBlockData(record, block_id, &len)` 取，且可能不存在。
- 以为结构体可以随便强转读取：`ParseCommitRecord` 的注释明确警告某段之后不保证对齐，所以 origin 字段先 `memcpy` 到栈上。
- 以为描述器与 redo 各写一份解析逻辑：事务记录的解析是共享的（`ParseCommitRecord` 等），堆的 PRUNE 解包也是共享的（`heap_xlog_deserialize_prune_and_freeze`），这样两边的解释不会漂移。
- 以为未知的 `xl_info` 会报错：各 `*_identify` 对不认识的类型返回 NULL；`*_desc` 的分支通常什么都不输出 —— 它们不尝试猜结构体。
- 以为 `XLogRecGetInfo` 直接给类型：它给的是原始的 info 字节；调用方必须自己去掉 `XLR_INFO_MASK` 或用 opmask。

## 关键取舍


**把 `identify` 与 `desc` 分开，而不是一次返回完整描述结构。** `identify` 只依赖 `xl_info`，可独立给出类别名；`desc` 需要完整 `XLogReaderState` 与 payload。放弃的是「一个调用就得到完整、强类型 record 对象」的接口，代价是调用者需组合两个结果；换来的是轻量识别可以在无需解码 payload 时使用，也使 rmgr vtable 固定为两个清晰回调。替代方案需要为所有 rmgr 建统一 tagged union，而每类 record 字段差异很大。

**解析结果直接格式化到 `StringInfo`，不再构建跨 rmgr 通用 AST。** 输出面向诊断，人类可读字符串足够，避免多一次分配与 schema 层；代价是文本格式没有强类型保证，消费者不能把它当稳定的机器协议。真实调用者是 `pg_waldump`：它以 identify 标签和描述文本输出 WAL inspection；redo 代码并不消费这些字符串。

**只由 rmgr 专属 parser 解释变长数据，不尝试通用猜测。** `ParseCommitRecord` 根据 `xinfo` flag 顺序推进 payload 指针，heap prune helper 依据 flags 逐段反序列化；错误布局不是“能尽量读出多少是多少”的场景。放弃的是跨版本的宽松猜解能力，换来明确的字段边界与较低的误读风险。代价是 WAL schema 改变时描述器必须同步更新；如 origin payload 未对齐，源码的 `memcpy` 临时副本就是具体安全处理。

**块引用与 main-data 描述分工，而非把所有信息重复打印。** `XLogRecGetBlockRefInfo` 独立处理每个 block tag、fork、块号、FPI 长度；rm_desc 只补充 rmgr 语义。放弃的是单一描述字符串自给自足，换来通用工具一次实现、所有 rmgr 共享的 block 格式。真实 caller 是 `pg_waldump` 的 record 输出路径，它可按 pretty/detailed 参数选择通用 blkref 展示；rmgr 描述器不负责此布局。

- **identify 与 desc 分开**：identify 只看一个字节，desc 才需要整条记录；调用者可以把两者组合。代价是接口有两个回调，而不是一个返回完整对象的函数。
- **不建立统一的对象模型**：每个 rmgr 自己定义结构体、自己打印。代价是输出风格不完全一致（README 承认只有堆与 B 树完全遵循约定）；收益是新增 rmgr 不需要改动公共代码。
- **解析代码在 redo 与 desc 之间共享**：事务的 `Parse*Record`、堆的 prune 解包都是同一份。代价是这些函数必须既能用于后端也能用于前端（不能用后端专属的全局状态）。
- **按 flags 逐段推进游标**：变长字段只存「存在的那些」，省空间；代价是解析必须严格按生产者写下的顺序，任何一边的改动都要两边同步。
- **未知类型不猜**：identify 返回 NULL、desc 不输出；宁可少说，也不把一段字节当成错误的结构体去读。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/rmgrdesc/xactdesc.c` | `ParseCommitRecord` | 依 commit record 的 `xinfo` 位逐段定位可选字段，把原始变长 payload 转成 `xl_xact_parsed_commit` 视图，供 formatter 与 redo 共用 |
| `src/backend/access/rmgrdesc/xactdesc.c` | `ParseAbortRecord` | 按 abort record 的实际布局提取子 XID、关系、统计信息、2PC 与 origin 字段；未对齐的 origin 先复制到本地结构 |
| `src/backend/access/rmgrdesc/xactdesc.c` | `ParsePrepareRecord` | 用 prepare record 的长度/计数字段和 `MAXALIGN` 计算 GID、子 XID、关系及消息数组的边界 |
| `src/backend/access/rmgrdesc/heapdesc.c` | `heap_desc` | 识别 heap 主 record 的 insert/delete/update/lock/truncate 等类型并输出关键 tuple offset、xmax、flags 与 invalidation 元数据 |
| `src/backend/access/rmgrdesc/heapdesc.c` | `heap2_desc` | 描述 heap2 的 prune/freeze、多行插入、锁更新、新 CID 等 record，并在 prune 时展示反序列化的变长页内动作 |
| `src/backend/access/rmgrdesc/heapdesc.c` | `heap_xlog_deserialize_prune_and_freeze` | 按 `XLHP_HAS_*` flags 消费 prune payload，切出 freeze plan、redirect、dead、unused 数组给 formatter 和 redo 共用 |
| `src/backend/access/rmgrdesc/xlogdesc.c` | `xlog_desc` | 将 checkpoint、parameter-change、end-of-recovery 等核心 WAL 记录的结构化字段转换成可读文本 |
| `src/backend/access/rmgrdesc/xlogdesc.c` | `xlog2_desc` | 把第二类 XLOG opcode 的 checksum 状态 payload 转成状态字符串 |
| `src/backend/access/rmgrdesc/xlogdesc.c` | `get_checksum_state_string` | 把 checksum 状态枚举映为 `on`、`off`、`inprogress-on/off`；四个 `PG_DATA_CHECKSUM_*` 之外的值会先撞上 `Assert(false)`，所以断言构建下是中止而不是返回字符串，非断言构建才落到 `return "?"` |
| `src/backend/access/rmgrdesc/nbtdesc.c` | `btree_desc` | 描述 B-tree split、insert、dedup、vacuum、unlink、reuse 等 record 的结构字段，必要时拆 block data 的 offset/TID 列表 |
| `src/backend/access/rmgrdesc/nbtdesc.c` | `btree_identify` | 把 B-tree 的 info opcode 映为 pg_waldump 展示的类型名，不读取 payload |
| `src/backend/access/rmgrdesc/gindesc.c` | `gin_desc` | 输出 GIN 插入、split、vacuum、列表页等 record 的 flags/子页信息，并按压缩 segment action 解释变长叶页载荷 |
| `src/backend/access/rmgrdesc/gindesc.c` | `gin_identify` | 把 GIN info opcode 映为操作类别字符串，未识别的 opcode 返回 NULL |
| `src/backend/access/rmgrdesc/hashdesc.c` | `hash_desc` | 解读 hash 索引初始化、插入、split、squeeze、delete 与 vacuum record 的具体参数 |
| `src/backend/access/rmgrdesc/hashdesc.c` | `hash_identify` | 把 hash info opcode 映为类型名，与 payload formatter 分离 |

| `src/backend/access/rmgrdesc/xactdesc.c` | `ParseCommitRecord` | 按 xinfo 逐段切出提交记录的字段 |
| `src/backend/access/rmgrdesc/xactdesc.c` | `xact_desc` | 事务类记录的描述入口 |
| `src/backend/access/rmgrdesc/heapdesc.c` | `heap_desc` / `heap2_desc` | 堆记录的描述；heap2 含 PRUNE 的变长数组 |
| `src/backend/access/rmgrdesc/heapdesc.c` | `heap_xlog_deserialize_prune_and_freeze` | 按 flags 拆 PRUNE 块数据（redo 共用） |
| `src/backend/access/rmgrdesc/nbtdesc.c` | `btree_desc` / `btree_identify` | B 树记录的描述与识别 |
| `src/backend/access/rmgrdesc/xlogdesc.c` | `xlog_desc` | checkpoint、参数变更等记录的描述 |
| `src/backend/access/rmgrdesc/rmgrdesc_utils.c` | `array_desc` | 数组与元素回调的通用打印 |
| `src/backend/access/rmgrdesc/README` | — | 描述输出的格式约定 |

## 参考



- [PostgreSQL 官方源码：xactdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/xactdesc.c) —— commit/abort/prepare record 的公共解析与描述
- [PostgreSQL 官方源码：heapdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/heapdesc.c) —— heap/heap2 record 与 prune payload 反序列化
- [PostgreSQL 文档：`pg_waldump`](https://www.postgresql.org/docs/current/pgwaldump.html) —— 使用 WAL record 的识别和人类可读描述进行离线检查

- [PostgreSQL 官方文档：pg_waldump](https://www.postgresql.org/docs/current/app-pgwaldump.html)
- [PostgreSQL 源码：rmgrdesc 目录的 README](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/README)
- [PostgreSQL 源码：xactdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/xactdesc.c)
- [PostgreSQL 源码：heapdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/heapdesc.c)

- [PostgreSQL 源码：nbtdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/nbtdesc.c)
- [PostgreSQL 源码：rmgrdesc_utils.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/rmgrdesc_utils.c)
- [PostgreSQL 源码：xlogdesc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/rmgrdesc/xlogdesc.c)
- [PostgreSQL 官方文档：WAL 内部结构（开发者）](https://www.postgresql.org/docs/current/wal-internals.html)

## 与主核 / AI 的关系


暂无直接对应。

这里体现了一个常见的取舍：要不要为「同一份数据的多种用途」建立一个统一的中间表示？PostgreSQL 的选择是不建 —— 重做直接按结构体读，描述也直接按结构体读，两边共享的只是最底层的反序列化函数。这种做法的好处是零抽象开销、每处都能精确控制；代价是每加一个字段都要改多处，靠的是纪律（与 WAL 格式同步）而不是类型系统。

