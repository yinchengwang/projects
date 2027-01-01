---
project: postgres
feature: wal-reader
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/transam/xlogreader.c
    symbols: [XLogReaderAllocate, XLogReadRecord, XLogReaderFree]
---

# 通用 WAL Reader

<figure class="wiki-viz" data-viz="postgres-b04-wal-reader" data-kind="flow-chart" data-title="通用 WAL 读取器：页读取回调、跨页重组与解码缓冲"></figure>

## 一句话职责


通用 WAL Reader 把按页存储的 WAL 字节流校验、拼接并解码成可供调用方检查的 record 及块数据视图。

`XLogReaderState` 封装页面读取回调、当前 WAL segment、跨页暂存区、record 解码环形缓冲、record 队列和错误状态。调用方提供 `XLogReaderRoutine.page_read` 及 segment open/close 回调后，可从指定 LSN 开始读；Reader 验证页头、record header、长度、前序链接和 CRC，并将 block reference、FPI、main data 解码为 `DecodedXLogRecord`。

## 先讲个场景


一条 WAL 记录不是独立的一个文件，它是 WAL 字节流里的一段：可能跨好几个 8KB 的页，每页开头还有页头；记录本身又是「头 + 块引用 + 数据」的变长格式。想读懂它，需要把这几层都拆开。而需要读懂它的地方不止一个：启动恢复要一条条重放，逻辑解码要从里面抽出事务与元组的变化，`pg_waldump` 要打印它，`pg_rewind` 要找到分歧点。
于是有了 `xlogreader.c` 这一层：给它一个 LSN，它还你一条结构化的记录 —— 头里的字段、每个被引用块的位置与镜像、块数据与主数据分别在哪。它自己不管字节从哪里来：那由一个 `page_read` 回调决定，调用方可以接本地文件、归档目录或者网络流。它也不管这条记录该怎么解释、要不要执行：那是调用方的事。
这一页讲的是这个通用解码器：它的状态结构、页是怎么读的与页头怎么校验、跨页的记录怎么拼起来、解码后的记录长什么样、以及那个「环形解码缓冲 + 超大记录单独分配」的队列设计。启动恢复怎么用它、怎么选起点在 b03；热备的冲突处理在 b05。

## 数据结构长什么样


### `XLogReaderState` 的几组字段

- **回调**：`XLogReaderRoutine routine`（含 `page_read`、`segment_open`、`segment_close` 三个函数指针）与 `void *private_data`；
- **公共参数**：`uint64 system_identifier`（为 0 表示不校验），`void *private_data`；
- **位置**：`ReadRecPtr`、`EndRecPtr`（最近一次返回给调用方的记录的起点与末端）；`DecodeRecPtr`、`NextRecPtr`、`PrevRecPtr`（最近一次解码的起点、末端、上一条的起点）；`record` 指向最近返回的解码记录；
- **解码缓冲**：`decode_buffer`、`decode_buffer_size`、`free_decode_buffer`、`decode_buffer_head`、`decode_buffer_tail`；队列头尾 `decode_queue_head` / `decode_queue_tail`；
- **读页**：`readBuf`、`readLen`、`segcxt`、`seg`、`segoff`、`latestPagePtr`、`latestPageTLI`；
- **跨页拼装**：`readRecordBuf` 与 `readRecordBufSize`；
- **异常**：`abortedRecPtr`、`missingContrecPtr`、`overwrittenRecPtr`；错误信息 `errormsg_buf` 与 `errormsg_deferred`。

### `DecodedXLogRecord`

它是一整条记录解码后的「壳」：`size`（这条解码记录总共占多少字节）、`oversized`（是否在环外单独分配）、`next`（队列链），然后是公共字段 `lsn`、`next_lsn`、`header`（原始 `XLogRecord`）、`record_origin`、`toplevel_xid`、`main_data` 与 `main_data_len`、`max_block_id`，最后是柔性数组 `DecodedBkpBlock blocks[]`。整个结构连同数据占一块连续内存，`main_data` 与各块的 `data` 都指向这块内存内部。

### `DecodedBkpBlock`

每个被引用的块一个：`in_use`；`rlocator`、`forknum`、`blkno`；`prefetch_buffer`；`flags`（原始 `fork_flags`）；镜像相关 `has_image`、`apply_image`、`bkp_image`、`hole_offset`、`hole_length`、`bimg_len`、`bimg_info`；块数据 `has_data`、`data`、`data_len`。`has_image` 与 `apply_image` 是两个不同的布尔：前者表示「有镜像（哪怕只是为了校验）」，后者表示「这个镜像需要被恢复」。b03 里 `XLogReadBufferForRedo` 判断的正是 `apply_image`。

### 三个回调的约定

`page_read(xlogreader, targetPagePtr, reqLen, targetRecPtr, readBuf)` 要读出从 `targetPagePtr` 起至少 `reqLen` 字节并放进 `readBuf`，返回实际字节数（不超过 `XLOG_BLCKSZ`），失败返回负值；它必须把 `seg.ws_tli` 设成实际读到的文件所属的时间线。`segment_open` 负责打开指定段，`segment_close` 关闭它。这个约定把「重试、等待、换来源」全都留给了回调 —— 通用读取器只管读到了之后的校验与解码。

### 解码缓冲的两种形态

`decode_buffer` 默认按需分配，大小 `DEFAULT_DECODE_BUFFER_SIZE`；调用方也可以自己给一块（`XLogReaderSetDecodeBuffer`），或者干脆不设上限（大小为负）。环里的记录不能跨越环尾，所以剩余空间可能被浪费。放不下的合法大记录用 `palloc` 单独分配，`oversized` 为真，消费完再 `pfree`。### 为什么位置有五个

`ReadRecPtr` 与 `EndRecPtr` 是「交给调用方的那条记录」；`DecodeRecPtr`、`NextRecPtr`、`PrevRecPtr` 是「解码器自己的进度」。它们分开，是因为有预取：解码器可能已经往后解了好几条放在队列里，而调用方只消费到其中一条。`NextRecPtr` 是下一条要解码的位置，`PrevRecPtr` 是上一条的起点（用来校验顺序读时的前向链接），`DecodeRecPtr` 为无效表示「还没解过，下一次是随机起点」。这一对「交付位置」与「解码位置」的区分，正是预取能存在的前提。

另外要注意 `EndRecPtr` 同时被用作「下一条要读的位置」：`XLogBeginRead` 把它设成起点，每交付一条就把它推后。所以同一个字段既表示「上一条的末端」又表示「下一条的起点」—— 这是这套接口的历史包袱，看代码时要记得。

### 三种异常位置

`abortedRecPtr` 与 `missingContrecPtr` 是恢复结束时留下的：如果 WAL 的末尾有一条不完整的记录（它的续页没写出来），这两个字段分别记下这条记录的起点与它缺的那一页的位置，供上层生成一条「记录被中止」的说明。`overwrittenRecPtr` 则是在读的过程中发现续页被覆盖时记下的 —— 读取器会从那一页重新开始，而把原来的位置留给上层判断。这三者都是「读到一半发现不对」的合法情形，不算错误。

## 机制是什么



`XLogReaderState` 封装页面读取回调、当前 WAL segment、跨页暂存区、record 解码环形缓冲、record 队列和错误状态。调用方提供 `XLogReaderRoutine.page_read` 及 segment open/close 回调后，可从指定 LSN 开始读；Reader 验证页头、record header、长度、前序链接和 CRC，并将 block reference、FPI、main data 解码为 `DecodedXLogRecord`。

本页只负责通用 reader API、跨页读取和解码，不执行资源管理器 redo、不负责选定恢复点、从归档/流复制取 WAL 或解决热备冲突；这些属于启动恢复与 standby 冲突机制。record 指针指向 Reader 内部缓冲，只有在下一次读取/消费前有效，调用者需要按 API 生命周期访问，不能自行长期保留该指针。

这一层的关键是**三个分离**：数据来源（回调）与解码逻辑分离；读（把记录解进队列）与消费（从队列取）分离；常规记录的环形缓冲与超大记录的单独分配分离。第一个让同一份解码代码能服务恢复、逻辑解码与各种工具；第二个让预取成为可能；第三个让内存有界而功能不受限。

读取器对调用方做了一组承诺，理解这些承诺就知道它为什么这样设计。第一，**读到的每一条记录都经过完整校验**：页头、记录头、长度、CRC 都验过，校验失败的输入不会被当成成功记录交出去。第二，**顺序读时链条必须连续**：下一条的 `xl_prev` 必须指向上一条的起点；随机起读时放弃这条校验，因为上一个记录可能根本不在读者手里。第三，**返回的指针只在下次取记录前有效**：记录放在内部缓冲里，下次读会释放。第四，**错误是延迟报告的**：已经解出的好记录会先被交付，错误在队列空了之后才交给调用方。这四条合起来，使得调用方只需关心「拿到记录就处理、拿到错误就停下」，而不用管缓冲区怎么复用。

另一个值得理解的设计是「随机起点」与「顺序读」的区别。`XLogBeginRead` 之后第一次读，`DecodeRecPtr` 是无效的，这时读的位置是调用方指定的，可能是一个页的中间，也可能不是任何记录的起点；读取器会用 `XRecOffIsValid` 之类的检查判断这个偏移是不是合法，但无法验证前序链。之后每读成功一条，`DecodeRecPtr` 就被设上，接下来的读都是顺序的。启动恢复、逻辑解码都从某个 checkpoint 或 LSN 随机起读，然后顺序走 —— 正是这个模式。

## 怎么实现的



1. `XLogReaderAllocate` 分配状态、单页 read buffer、错误缓冲及初始 record 暂存区，复制调用方回调；若分配失败返回 NULL。解码缓冲可以之后通过 `XLogReaderSetDecodeBuffer` 外部提供，否则读前按需创建默认环形缓冲。
2. `XLogBeginRead` 清理已解码队列并设置 `NextRecPtr` 起点，不立即执行 I/O；`XLogReadRecord` 在无队列项时以阻塞模式触发 read-ahead，再交由 `XLogNextRecord` 消费队首。
3. 解码先让 `ReadPageInternal` 读取目标页和页头，核验页地址、timeline、magic/version 等；从头部取得长度后检查格式上限。若 record 超出本页，复制已有片段到 `readRecordBuf`，逐页跳过页头、检查 continuation 标记并拼成完整记录。
4. `ValidXLogRecordHeader` / `ValidXLogRecord` 验证结构字段及 CRC；合法数据经 `DecodeXLogRecord` 分解 block header、FPI、块数据和主数据。较大但合法 record 可以走独立 oversized 分配；错误则保存在 reader 状态并通过 `errormsg` 暴露，不把坏输入交给调用者当成功记录。
5. `XLogReleasePreviousRecord` 在消费下一条前释放队首记录占用空间：普通解码项推进环形缓冲 head，oversized 项单独释放。顺序读时检查 xl_prev；随机起读允许不验证前序链，避免把未读的前一个记录当作必要输入。
6. 调用方结束时执行 `XLogReaderFree`，关闭已打开 segment、清理解码队列和自有缓冲、错误信息及状态对象；回调使用的 private data 仍由提供者管理。

`ReadPageInternal` 是「取一页」的唯一入口。它先检查 `readBuf` 里缓存的页是否正好是请求的那一页、且长度够 —— 够就直接返回，不做任何 I/O。不够时它算出段号与段内偏移；若需要换段，就调 `routine.segment_open`。实际的字节读由 `WALRead` 完成，它通过同一组回调完成，并把读到的实际时间线写回 `seg.ws_tli`。读完之后调 `XLogReaderValidatePageHeader` 做页头校验。

页头校验逐项检查：`xlp_magic` 必须等于 `XLOG_PAGE_MAGIC`；`xlp_info` 不允许有未定义的位；带 `XLP_LONG_HEADER` 的页要核对 `xlp_sysid`（若设置了 `system_identifier`）、`xlp_seg_size`、`xlp_xlog_blcksz` 与读取器期望一致，而段内偏移为零的页必须带长页头；`xlp_pageaddr` 必须等于请求的页地址；`xlp_tli` 要与期望的时间线相同；`xlp_rem_len` 只允许出现在带续页标志的页上，且不能为零。任何一项不符都会在 `errormsg_buf` 里留下可读的说明（含段文件名与 LSN）。

`ValidXLogRecordHeader` 检查记录头自身：总长不小于 `SizeOfXLogRecord`、不超过 `XLogRecordMaxSize`、对齐合法；若在顺序读，还要校验 `xl_prev` 等于上一条的起点。`ValidXLogRecord` 再做整体校验：总长与实际拼出的长度一致、CRC 与重新计算的一致。校验通过之后 `DecodeXLogRecord` 把块头、块数据头、镜像、块数据与主数据依次解出来，填进 `DecodedXLogRecord` 与它的 `blocks[]`；镜像若是压缩的，这里还要解压。

最后是队列管理：`XLogReleasePreviousRecord` 在每次 `XLogNextRecord` 的开头被调，把上一条记录占的空间还回去 —— 普通记录只推进环的 head，`oversized` 的则 `pfree`。`XLogReaderFree` 关闭已打开的段、释放解码缓冲与错误信息、释放状态对象；回调自己的私有数据不归它管。

解码这一步本身不复杂：`DecodeXLogRecord` 从记录头之后开始，按 `id` 字节逐段读 —— 先是各块的 `XLogRecordBlockHeader`（含可选的镜像头），再是数据头，最后是块数据与主数据。它把块号与 `blocks[]` 的下标对应起来，把镜像指针指向记录内存里对应位置，把块数据与主数据指针也指好；遇到压缩镜像时在这里解压。这个函数不分配额外内存（除了解压的临时空间），所有指针都落在同一条连续记录里 —— 这正是 `DecodedXLogRecord` 的注释强调的。

还有几处边界值得一提。`ReadPageInternal` 的缓存判断不只是看页地址是否相同，还要看 `readLen` 是否够本次请求的长度；同一个页可能先被要求读 40 字节、后被要求读整页，这时必须再读一次。跨页重组时，若发现记录头本身跨了页，`gotheader` 为假，读取器会先做一次「总长在合法范围内」的粗检，等拼够头再正式校验；在校验通过之前不会为了一个可能虚假的巨大长度去扩容 `readRecordBuf`。

`XLogReaderHasQueuedRecordOrError` 用于判断「队列里还有没有东西可交付」；`XLogReadRecord` 先看它，没有才去阻塞地读。如果调用方用的是非阻塞的 `XLogReadAhead`，那么「没有」可能只是「暂时没有」，返回值会区分是空间不足（`XLREAD_WOULDBLOCK`）还是真到了末尾（`XLREAD_FAIL`）。

## 一次操作里数据怎么变


### 从「给一个 LSN」到「拿到一条记录」

`XLogBeginRead` 把 `NextRecPtr` 与 `EndRecPtr` 设为调用方给的起点，清空队列，并把 `DecodeRecPtr` 置为无效 —— 这一步不读任何东西。第一次 `XLogReadRecord` 时发现队列空，就阻塞地 `XLogReadAhead`。`XLogDecodeNextRecord` 看到 `DecodeRecPtr` 无效，就把 `randAccess` 置真：这是随机起点，**不校验** `xl_prev`。随后算 `targetPagePtr = RecPtr - RecPtr % XLOG_BLCKSZ`，调 `ReadPageInternal` 至少读到够放一个记录头。

页头读进来后，`XLogPageHeaderSize` 根据 `XLP_LONG_HEADER` 决定跳过多少字节；若起点正好在页首，就跳过页头，并且这里如果页上标着 `XLP_FIRST_IS_CONTRECORD` 却是从页头之后开始读，就报「contrecord is requested」。然后取 `xl_tot_len`。

### 不跨页的那条路径

若整条记录都在本页内，`ReadPageInternal` 再把剩余部分读进来，`ValidXLogRecord` 校验整条（含 CRC），然后解码、放进队列。`DecodeRecPtr` 设为这条的起点，`NextRecPtr` 设为它的末端（`RecPtr + MAXALIGN(total_len)` 之类的对齐位置）。

### 跨页时怎么拼

若 `total_len > len`（本页余下的字节数），进入重组路径：先把本页余下部分拷到 `readRecordBuf`，记下 `gotlen`。然后循环：`targetPagePtr += XLOG_BLCKSZ`，先只读下一页的页头；若页头带 `XLP_FIRST_IS_OVERWRITE_CONTRECORD`，说明原本的续页被另一条记录覆盖了，于是记下 `overwrittenRecPtr`、把 `RecPtr` 改到这一页并 `goto restart` 重来。否则检查 `XLP_FIRST_IS_CONTRECORD` 必须为真，且 `xlp_rem_len` 必须等于 `total_len - gotlen`（否则报 invalid contrecord length）。然后读这一页，从页头之后拷 `min(rem_len, 页剩余)` 字节追加到缓冲。

若记录头本身跨了页，头要等拼够了才能校验 —— 但在此之前先对 `xl_tot_len` 做一次「不小于头、不大于上限」的粗检，防止把垃圾字节当成巨大的长度。头部校验通过之后才可能为它扩容 `readRecordBuf`（先保存已有的一两页、重新分配、拷回）。直到 `gotlen >= total_len`，`ValidXLogRecord` 校 CRC，`DecodeXLogRecord` 把块与数据解出来。

### 消费与释放

`XLogNextRecord` 每次被调时先 `XLogReleasePreviousRecord`：普通记录把环的 head 推进到它的末端；`oversized` 的则 `pfree`。然后把队头设为当前 `record`，更新 `ReadRecPtr` / `EndRecPtr`。因此调用方拿到的指针只在下一次取记录之前有效 —— 这条约束就写在函数的注释里。### 页内的续页检查

有一种看起来矛盾的情况：一条记录明明还有剩，下一页却标着「我是某条记录的续页」而请求从页头之后开始读 —— 读取器对此的报错是「contrecord is requested」。意思是：调用方想读的位置落在了一个续页的正文开头，可那里并不是任何记录的起点。同理，若从页首开始读而该页不是续页，却在上文进入了重组路径，就会在检查 `XLP_FIRST_IS_CONTRECORD` 时失败。这两个检查一个在开头、一个在拼接中，合起来保证「从哪儿开始读」和「页上说这是什么」必须自洽。

## 边界与常见误解


- 以为 `XLogReadRecord` 返回的就是解码后的结构：它返回的是 `DecodedXLogRecord` 里那个原始 `XLogRecord` 头的指针；解码结果要通过 `XLogRecGetData` / `XLogRecGetBlockTag` 等访问器从 `xlogreader->record` 上取。
- 以为拿到的记录指针可以长期保存：它指向内部缓冲，下一次 `XLogReadRecord` / `XLogNextRecord` 之后就失效。
- 以为随机起点也校验 `xl_prev`：不校验。只有顺序读（`DecodeRecPtr` 有效）时才检查前一条链。
- 以为坏记录会立刻报错中断：错误先记在 `errormsg_buf` 里（`errormsg_deferred`），队列里已经解出的好记录会先被交付，错误在队列空了之后才暴露。
- 以为 `has_image` 就一定要恢复镜像：还有一个 `apply_image`；只有后者为真才恢复。
- 以为跨页的记录一定是拼接的：只有 `total_len > len` 才走重组；页内完整的记录直接校验。
- 以为 `xlp_rem_len` 可以随便：它必须等于「总长减已拼长度」，否则就报 invalid contrecord length。
- 以为读取器会自己找下一个有效记录：`XLogFindNextRecord` 是单独的接口；普通的读遇到坏页就报错，不会跳过。
- 以为解码缓冲越大越好：它是有界的环，满了就让非阻塞的预取返回「阻塞」，超大记录另有出口。
- 以为每页开头都一样大：段首页带长页头（多出系统标识、段大小、块大小三个字段），其他页是短页头；跳过的字节数要按标志位算。

## 关键取舍


- **页面读取由调用方回调注入（源码事实）**：Reader 只定义页读取契约，不绑定本地、archive 或 stream 来源；代价是调用方必须保证回调满足所需字节数、timeline 与错误语义。将所有来源硬编码进 Reader 会令通用工具与启动恢复职责耦合。
- **顺序模式校验前序链接，随机起点不强制（源码事实）**：`XLogDecodeNextRecord` 根据是否已连续解码决定 `randAccess`，并据此决定验证 `xl_prev`。随机定位若强求前序完整读取，会破坏从 checkpoint/任意记录起点进入的用法；代价是随机模式本身不能用该链接验证读前链连续性。
- **环形 decode buffer 加 oversized 独立分配（源码事实）**：常见记录可在有界环形区中被预取和消费，空间紧张时非阻塞 read-ahead 返回 WOULD BLOCK；不能容纳的合法大记录可走单独分配。若所有记录永远堆入队列，内存会随未消费的预读数据增长；若只设固定小 buffer，则合法大记录无法读。

- **页面读取由调用方回调注入（源码事实）**：Reader 只定义页读取契约，不绑定本地、archive 或 stream 来源；代价是调用方必须保证回调满足所需字节数、timeline 与错误语义。将所有来源硬编码进 Reader 会令通用工具与启动恢复职责耦合。
- **顺序模式校验前序链接，随机起点不强制（源码事实）**：`XLogDecodeNextRecord` 根据是否已连续解码决定 `randAccess`，并据此决定验证 `xl_prev`。随机定位若强求前序完整读取，会破坏从 checkpoint/任意记录起点进入的用法；代价是随机模式本身不能用该链接验证读前链连续性。
- **环形 decode buffer 加 oversized 独立分配（源码事实）**：常见记录可在有界环形区中被预取和消费，空间紧张时非阻塞 read-ahead 返回 WOULD BLOCK；不能容纳的合法大记录可走单独分配。若所有记录永远堆入队列，内存会随未消费的预读数据增长；若只设固定小 buffer，则合法大记录无法读。
- **读取与消费分成两个调用**：`XLogReadAhead` 只解不交付，`XLogNextRecord` 只交付不解。多一次函数调用的代价，换来可预取与可限流。
- **错误延迟报告**：错误先记在状态里、等队列中的好记录交付完再报。好处是调用方不会因为一条坏记录丢掉前面已经读到的；代价是调用方必须检查 `errormsg` 才能知道读到哪出了问题。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/transam/xlogreader.c` | `XLogReaderAllocate` | 创建状态、页缓冲、segment 上下文与错误/record 缓冲 |
| `src/backend/access/transam/xlogreader.c` | `XLogReadRecord` | 以阻塞读模式消费/返回下一条解码后的 WAL record |
| `src/backend/access/transam/xlogreader.c` | `XLogReaderFree` | 关闭 segment 并释放队列、缓冲和 reader 状态 |

| `src/backend/access/transam/xlogreader.c` | `ReadPageInternal` | 取一页（带缓存）并校验页头 |
| `src/backend/access/transam/xlogreader.c` | `XLogDecodeNextRecord` | 读长度、跨页重组、校验并解码 |
| `src/backend/access/transam/xlogreader.c` | `XLogNextRecord` | 释放上一条并交付队头 |
| `src/backend/access/transam/xlogreader.c` | `XLogReadRecordAlloc` | 环形解码缓冲与超大记录分配 |
| `src/include/access/xlogreader.h` | `DecodedXLogRecord` | 解码后的记录结构 |

## 与主核 / AI 的关系


暂无直接对应。主核日志解码若存在，可以借鉴输入回调与 record 生命周期分离；不能把 reader 解码等同于 redo 执行或恢复状态机。

把一个「读字节流并解码」的能力与「字节从哪来」分开，是几乎所有日志系统都会做的第一步。它让同一套校验与解析逻辑既服务恢复，也服务复制与工具，并且让每一种来源都能自己实现重试与等待。对任何要写解析器的人，这个「回调注入 + 有界环形缓冲 + 超大另算」的组合都是值得借鉴的模板。

## 参考


- [PostgreSQL 官方源码：通用 WAL Reader](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogreader.c) —— 支撑跨页拼接、校验、解码队列及生命周期。
- [PostgreSQL 官方源码：xlogreader.h](https://github.com/postgres/postgres/blob/master/src/include/access/xlogreader.h) —— 支撑回调契约、reader 状态和 decoded record 数据结构。
- [PostgreSQL 文档：WAL 简介](https://www.postgresql.org/docs/current/wal-intro.html) —— 支撑 WAL record 与恢复读取的上下文。

- [PostgreSQL 官方文档：预写式日志（WAL）](https://www.postgresql.org/docs/current/wal.html)
- [PostgreSQL 源码：xlogreader.c](https://github.com/postgres/postgres/blob/master/src/backend/access/transam/xlogreader.c)
- [PostgreSQL 源码：xlogreader.h](https://github.com/postgres/postgres/blob/master/src/include/access/xlogreader.h)
- [PostgreSQL 源码：pg_waldump.c](https://github.com/postgres/postgres/blob/master/src/bin/pg_waldump/pg_waldump.c)

