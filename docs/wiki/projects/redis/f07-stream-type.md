---
project: redis
feature: stream-type
page_type: feature
schema_version: 2
refs:
  - path: src/t_stream.c
    symbols: [streamAppendItem, streamIteratorStart, streamIteratorGetID, streamTrim, streamDeleteItem, streamCompareID]
---

# 流类型

<figure class="wiki-viz" data-viz="redis-f07-stream-type" data-kind="flow-chart" data-title="# 流类型"></figure>

## 一句话职责

`src/t_stream.c` 负责流里的**条目本身**：追加条目、按 ID 区间迭代读取、按长度或 ID 下界裁剪、删除单条，以及 ID 的比较与生成语义；底层是「一棵 radix tree，每个节点挂一块 listpack」，listpack 用 master entry 的字段名模板与 ID 差值编码条目。

## 先讲个场景

一个限速/事件日志：`XADD events * model gpt-4 latency 120` 不带具体 ID，于是 `streamNextID` 取当前毫秒并让序号归零，或者在上一条同一毫秒时把上一条的序号加一。返回值 `1700000000000-0` 就是这条的新 ID，同时也是 radix tree 里那块 listpack 的键（master ID）——第一条条目把字段名 `model`、`latency` 写进 master entry，本条的数据只存两个值和一个差值编码的 ID。之后 `XADD events * model gpt-4 latency 135` 字段名与 master 完全相同，于是 flags 里只置一个 `STREAM_ITEM_FLAG_SAMEFIELDS` 位，字段名一段被整段省掉。再往后追加 100 条或凑满 4KB，`streamAppendItem` 判到节点已满就开新节点、写新的 master entry。读取时 `XRANGE events - +` 用 `streamIteratorStart` 把 `-`/`+` 编成 0-0 与 UINT64_MAX，在树里定位到起始节点，然后 `streamIteratorGetID` 在外层走节点、内层按 `lp-count` 或 `lpNext` 走条目，把差值加上 master ID 还原出每条的真实 ID；遇到被 `XDEL` 的行会看见 `DELETED` 标志而跳过它。

`XRANGE events - +` 读出来的每条是 `["1700000000000-0", ["model", "gpt-4", "latency", "120"]]`——ID 与字段值都是从差值编码还原出来的，读的时候要先把 master entry 的字段名取出来、把差值加到 master ID 上。`XREADGROUP GROUP g1 c1 COUNT 10 STREAMS events >` 则把读出来的条目再挂进消费者的待确认列表里：条目本身还在流里，消费者组各自的 `last_id` 推到哪里、哪些 ID 在 PEL 里，构成了「谁读到了哪一条、谁还没确认」的全部状态。删除一条（`XDEL events 1700000000000-0`）只是给 listpack 里的那条打一个墓碑标记，条目并不会立刻消失；`XTRIM events MAXLEN ~ 1000` 才从头部按节点整块地丢。

## 数据结构长什么样

### stream 结构（src/stream.h）

```
typedef struct stream {
    rax *rax;               // 键是 16 字节大端 master ID，值是 listpack 指针
    uint64_t length;        // 当前有效条目数（不含墓碑）
    streamID last_id;       // 最后加入的条目的 ID，删除后不回退
    streamID first_id;      // 第一个非墓碑条目，空流为 0-0
    streamID max_deleted_entry_id;
    uint64_t entries_added; // 历史累计加入数
    size_t alloc_size;
    rax *cgroups;           // 组名 -> streamCG
    rax *cgroups_ref;       // 消息 ID -> 引用它的组列表
    ...
} stream;
typedef struct streamID { uint64_t ms; uint64_t seq; } streamID;
```

`streamNew` 里 `raxNewEx(0, &s->alloc_size, sizeof(streamID))` 把分配计入 `alloc_size`；`cgroups`、`cgroups_ref`、`idmp_producers` 都是 NULL（按需创建，省内存）。`streamID` 两段各 8 字节，`streamEncodeID` 用 `htonu64` 写进 16 字节缓冲：`[ms 大端 8 字节][seq 大端 8 字节]`——**这就是 rax 的键**，于是树的字典序 = ID 数值序。`streamID` 比较由 `streamCompareID` 做（先 ms 后 seq）。

### 一个 listpack 的内部布局

```
+-------+---------+------------+---------+--/--+---------+---------+-+   master entry
| count | deleted | num-fields | field_1 | field_2 | ... | field_N |0|
+-------+---------+------------+---------+--/--+---------+---------+-+
+-----+--------+----------+-------+-------+-/-+-------+-------+--------+  一条条目（非 SAMEFIELDS）
|flags|ms-diff | seq-diff |num-fld|field-1|value-1|...|field-N|value-N| lp-count |
+-----+--------+----------+-------+-------+-/-+-------+-------+--------+
```

`count` 与 `deleted` 分别是有效条目数与已打墓碑的条目数（`count+deleted` 才是这块 listpack 里的条目总数）。条目里的 `ms-diff`、`seq-diff` 是相对 **rax 键（master ID）**的差值，不是相对上一条的。`lp-count` 是条目由几个 listpack 元素组成：`numfields + 3`（flags、ms 差、seq 差），非 SAMEFIELDS 时再加 `numfields + 1`（字段数与各字段名）。master entry 末尾的 `0` 也充当一个 `lp-count=0`，让反向扫描知道到哪里停（`streamIteratorGetID` 反向时读到 `lp_count == 0` 就判定到达 master，去下一个 rax 节点）。条目 flags 只有两位：`STREAM_ITEM_FLAG_DELETED (1<<0)` 与 `STREAM_ITEM_FLAG_SAMEFIELDS (1<<1)`（`STREAM_ITEM_FLAG_NONE` 为 0）。常量：`STREAM_LISTPACK_MAX_PRE_ALLOCATE = 4096`、`STREAM_LISTPACK_MAX_SIZE = (1<<30)`、`STREAMID_STATIC_VECTOR_LEN = 8`；配置 `stream-node-max-bytes` 默认 4096、`stream-node-max-entries` 默认 100（`src/config.c`）。

### 迭代器结构

`streamIterator` 里有 `stream *stream`、`streamID master_id`、`master_fields_count`、`master_fields_start`/`master_fields_ptr`、`entry_flags`、`rev`、`skip_tombstones`、`start_key[2]`/`end_key[2]`（大端 16 字节）、解出的 `start_ms`/`start_seq`/`end_ms`/`end_seq`、`raxIterator ri`、当前 listpack 指针 `lp` 与游标 `lp_ele`、`lp_flags`，以及两个 `LP_INTBUF_SIZE` 的 `field_buf`/`value_buf`（整数编码元素取出的字符串放这里，listpack 里本来没有字符串表示）。


### 为什么 listpack 里要放一个 lp-count

listpack 是变长的：每个元素的头部有长度信息（整数编码的宽度也可能不同）。正向读一条目很容易——从 flags 开始，读 flags、两个差值、字段数、字段对，最后一个元素就是 lp-count。但反向遍历（`XREVRANGE`、`XREADGROUP` 的倒序、以及 `streamIteratorGetID` 的 `rev` 分支）要从 listpack 的**最后一个元素**往前找条目起点：如果每条都知道自己占几个元素，就能从末尾的 lp-count 一次跳回本条开头。这就是 `lp-count` 放在每条末尾的原因（master entry 末尾的那个 0 也充当 lp-count=0，读到它就知道该换节点了）。它与编码长度无关，只是一个「步数」计数，在写入时算出来：`numfields + 3`，非 SAMEFIELDS 再 `+ numfields + 1`。

### 配置文件与常量

`stream-node-max-bytes`（默认 4096，0 或超过 `1<<30` 时钳到 `STREAM_LISTPACK_MAX_SIZE`）、`stream-node-max-entries`（默认 100，按「有效 + 已删」计数）。`STREAM_LISTPACK_MAX_PRE_ALLOCATE = 4096`（新 listpack 的预分配上限，避免每次 XADD realloc）；`STREAMID_STATIC_VECTOR_LEN = 8`（命令参数里 ID 数 ≤ 8 时用栈上数组，不 malloc）；`STREAM_ID_STR_LEN = 44`（ID 字符串预分配的缓冲长度）。flags 位：`STREAM_ITEM_FLAG_DELETED (1<<0)`、`STREAM_ITEM_FLAG_SAMEFIELDS (1<<1)`。

### streamDup：复制流的代价

`streamDup` 遍历源 rax 的每个节点，`zmalloc(lp_bytes)` + `memcpy` 整块拷贝 listpack，再把新指针 `raxInsert` 进新树的同名键；然后复制 `length`、`first_id`、`last_id`、`max_deleted_entry_id`、`entries_added`；若有 `cgroups` 则逐组重建（NACK 按 `pel_time_head` 的时间顺序重插，以保持时间链表与 NACK 区的结构；消费者与它们各自的 PEL 也逐个重建，共享的 NACK 指针重新指向新对象）；若 `idmp_producers` 存在则逐个生产者、按插入顺序（链表）复制每个 `idmpEntry` 再 `dictAdd`。所以 COPY / 持久化路径下每个节点都有一份独立的内存。


## 机制是什么


流是 Redis 的**追加日志**类型：条目只能追加到尾部，不能就地修改；每条由若干 field-value 对组成；每条有一个单调递增的 ID。

ID 是两段式的 `<毫秒时间戳>-<序号>`，两段各是一个 uint64。物理上，ID 被当作 **128 位大端整数**编码，这样 radix tree 的字典序就等于 ID 的数值序。流的存储结构是「一棵 radix tree，每个节点挂一个 listpack」：同一节点里的条目共享一个 **master entry**——第一条目的字段名被存成该节点的字段名模板，后续条目若字段名完全相同就只存值（`STREAM_ITEM_FLAG_SAMEFIELDS`）；条目的 ID 也只存相对 master ID 的差值。

消费者组的游标、待确认列表与确认语义在 f08 页；radix tree 本身的实现在 e04 页，本页都不重复。

### 为什么是「radix tree + listpack」

流要同时满足三件事：按 ID 区间顺序读、按 ID 追加时只动尾部、每条条目包含可变数量的 field-value 对。把整个流塞进一个大 listpack 不行（插入/追加大 O(n) 且 size 有上限），全部塞进一个哈希表又丢了顺序。于是分成两级：**外层**是 rax（压缩前缀树），键是 master ID 的 16 字节大端表示，用于「按 ID 定位区间」的 O(log N) 查找与顺序遍历；**内层**每个叶节点是一个 listpack，存一批连续的条目，并把字段名模板（master entry）与 ID 差值放在其中，让一整批同构条目以很小的字节数存下。这与「一个键一个 listpack」的哈希/集合编码的思路相同，只是条目本身多了一层差值编码。

一个 listpack 对应 rax 树里的一个节点，节点本身没有单独的对象，value 直接是 `unsigned char *lp`。`s->rax` 上插入的键是 `streamEncodeID` 写出的 16 字节：`htonu64(ms)` 在前、`htonu64(seq)` 在后——在这个表示下按字节字典序比较等价于按 (ms, seq) 数值比较，正是 rax 需要的有序键。

### 条目与字段的压缩：master entry 与差值

每个 listpack 的头部是一个 master entry：有效条目数、已删条目数、字段数、字段名列表、0。它是**由该 listpack 第一次插入时的条目字段生成的模板**，但那条条目本身并不存在 master entry 里——master 是独立对象，第一条条目仍按常规编码写入（只是它的 flags 必然带 SAMEFIELDS）。后续条目的字段个数相同、逐个字段名长度与 `memcmp` 都相同，就置 `STREAM_ITEM_FLAG_SAMEFIELDS`，字段名与字段数都省略；否则写 `numfields` 与每个字段名。ID 同理：写 `id.ms - master_id.ms` 与 `id.seq - master_id.seq`（这里 master_id 指 rax 键，也就是新开节点时的第一条条目的 ID）。最后是 `lp-count` 字段：`numfields + 3`，非 SAMEFIELDS 时再加 `numfields + 1`，作用叫反向遍历能一次跳回本条的开头（往 `lpPrev` 走 `lp-count` 步就落到上一条的 `lp-count` 上）。

### 本页的范围

消费者组的游标 `streamCG.last_id`、`entries_read`、组与消费者各自的 PEL（rax，键是大端 16 字节 ID，值是共享的 `streamNACK`）、时间有序的双向链表 `pel_time_head/tail` 与 `pel_nack_tail`、`cgroups_ref` 索引等在 f08 页展开；本页只讲到「读取时如何建立 PEL、删除时如何判断引用」。radix tree 本身的实现在 e04 页。

## 怎么实现的


**ID 比较：`streamCompareID(a, b)`。** 先比 `ms`，相等再比 `seq`，全等返回 0。返回 -1/0/1。

**ID 递增：`streamIncrID`。** `seq` 加一；`seq` 已是 `UINT64_MAX` 时 `ms` 加一并把 `seq` 归零；两者都是 `UINT64_MAX` 时回绕到 0-0 并返回 `C_ERR`（注释称这是「the last possible streamID」）。配套的 `streamNextID` 用它生成下一个自动 ID：当前毫秒时间大于 `last_id.ms` 就用当前时间、序号归零；否则沿用 `last_id` 并递增序号——注释写明这样「never go backward」。

**追加：`streamAppendItem(s, argv, numfields, added_id, use_id, seq_given)`。**

1. **定 ID。** 给了 `use_id` 且 `seq_given` → 直接采用；给了 `use_id` 但没给序号 → 若 `s->last_id.ms == use_id->ms` 则沿用 `last_id` 并把序号加一（序号已是 `UINT64_MAX` 时 `errno = EDOM` 返回 `C_ERR`），否则直接用 `use_id`；完全没给 → `streamNextID` 自动生成。
2. **单调性闸门。** `streamCompareID(&id, &s->last_id) <= 0` 即 `errno = EDOM` 返回 `C_ERR`。注释指出自动生成的 ID 也可能因为序号溢出而回绕，所以这个检查对自动 ID 同样必要。
3. **体积闸门。** 把 `numfields*2` 个元素的 sds 长度累加成 `totelelen`，超过 `STREAM_LISTPACK_MAX_SIZE` 就 `errno = ERANGE` 返回 `C_ERR`。这个常量在 `src/t_stream.c` 里定义为 `(1<<30)`，注释给的理由是「listpack can only host up to 32bit length strings, and also a total listpack size can't be bigger than 32bit length」。
4. **找尾节点并判是否要开新节点。** `raxSeek("$")` 取最后一个节点。若 `lp_bytes + totelelen >= node_max_bytes` 就开新节点；`node_max_bytes` 取 `server.stream_node_max_bytes`，但若它是 0 或超过 `STREAM_LISTPACK_MAX_SIZE` 会被钳到 `STREAM_LISTPACK_MAX_SIZE`。另外若配了 `server.stream_node_max_entries`，还要数该 listpack 里「有效条目 + 已删条目」，达到上限同样开新节点。两个配置项的默认值在 `src/config.c`：`stream-node-max-bytes` 为 **4096**，`stream-node-max-entries` 为 **100**。
5. **建 master entry（开新节点时）。** listpack 头部依次写：有效条目数 1、已删条目数 0、字段个数、各字段名、末尾的 0 终止符。新 listpack 预分配 `STREAM_LISTPACK_MAX_PRE_ALLOCATE`（`src/t_stream.c` 里定义为 **4096**）字节，若配置的 `stream_node_max_bytes` 更小则取更小的值——注释说这是为了避免每次 XADD 都 realloc。
6. **判字段名是否可复用（追加到已有节点时）。** 若本次字段个数与 master 相同，就逐个比长度并 `memcmp`；全部相同才置 `STREAM_ITEM_FLAG_SAMEFIELDS`。
7. **写条目。** 依次写 flags、ms 差、seq 差、（非 SAMEFIELDS 时）字段个数、字段名与值，最后写 `lp-count`。`lp-count` 的算法写在注释里：等于 `numfields + 3`（flags + ms 差 + seq 差），非 SAMEFIELDS 时再加 `numfields + 1`（字段名段与字段个数）。它的作用是让**反向遍历**能一次跳回本条的开头。
8. **收尾。** `s->length++`、`s->entries_added++`、`s->last_id = id`；`s->length == 1` 时设 `s->first_id = id`。

**迭代：`streamIteratorStart` 与 `streamIteratorGetID`。**

`streamIteratorStart` 把起止 ID 编成 128 位大端 key（`start` 缺省为 0-0，`end` 缺省为 `UINT64_MAX`-`UINT64_MAX`），同时解出本机字节序的 ms/seq 供比较用（注释说是为了「faster comparisons during iteration」）。正向时若给了非零的 `start` 就 `raxSeek("<=", start_key)`，越界则回退到 `"^"`；反向时用 `end_key` 做同样的定位。最后把 `skip_tombstones` 置 1——默认不吐墓碑。

`streamIteratorGetID` 是双层循环：外层按 radix 节点推进（正向 `raxNext`、反向 `raxPrev`），内层在当前 listpack 里逐条推进。读出 flags 后，按「master ID + ms 差 + seq 差」还原出条目 ID；字段数按 `STREAM_ITEM_FLAG_SAMEFIELDS` 决定是从 master 拿还是就地读。正向的放行条件是 `id >= start && id <= end`，反向相反；超出区间返回 0 表示迭代结束。带 `STREAM_ITEM_FLAG_DELETED` 的条目在 `skip_tombstones` 为真时被跳过、不返回。反向遍历靠 `lp-count`：从 listpack 尾部读出当前条目由几个元素组成，往回跳那么多步再退一步，就落到上一条的 `lp-count` 上。

**删除：`streamDeleteItem(s, id)`。** 用 `streamIteratorStart` 把区间设成 `(id, id)` 精确定位，找到后调 `streamIteratorRemoveEntry`。

`streamIteratorRemoveEntry` **并不真的把数据删掉**，而是给该条目的 flags 打上 `STREAM_ITEM_FLAG_DELETED`（墓碑），同时把 master entry 里的「有效条目数」减一、「已删条目数」加一。若这个 listpack 里已经没有有效条目（计数变成 1，即删的是最后一条），就整个节点从 radix tree 里摘掉并释放。最后它用当前 ID 重新起一次迭代器（`streamIteratorStop` + `streamIteratorStart`），修掉被 `lpReplaceInteger` 破坏的游标状态。

**裁剪：`streamTrim(db, s, args, max_deleted_id)`。** 参数由 `streamAddTrimArgs` 描述：策略 `TRIM_STRATEGY_MAXLEN`（按长度）或 `TRIM_STRATEGY_MINID`（按 ID 下界）、`approx_trim`（近似）、`limit`（本次最多删多少条）、`delete_strategy`（`KEEPREF` / `DELREF` / `ACKED`）。

从 radix tree 头部开始逐节点处理。MAXLEN 策略下若 `s->length <= maxlen` 就停；MINID 策略下看该节点最后一条的 ID 是否小于目标 ID，小于则整个节点可删。**整节点删除只在 `KEEPREF` 策略下允许**——源码注释给的理由是「we don't need to check or clean up consumer group references」。删完整节点后 `raxSeek(">=")` 继续往下走。

近似裁剪（`approx` 且 `KEEPREF`）下，整节点删不了就 `break`；但注释特别说明：非 KEEPREF 策略时，即使节点符合删除条件但因为需要检查消费者组引用而不能删，**也应当继续在节点内逐条处理**，不能 break。

节点内逐条处理时，先从 flags 与两个差值还原出条目 ID，再按策略决定是否停止（MAXLEN 看 `s->length <= maxlen`，MINID 看当前 ID 是否已大于等于目标）。已打过墓碑的条目跳过。删除策略在这里起作用：`ACKED` 要求 `streamEntryIsReferenced(s, &currid) == 0` 才允许删——源码注释把「被引用」定义为两种情况：条目的 ID 小于所有消费者组 `last_id` 的最小值（即至少有一个组还没读到它），或者它还挂在某个组的 PEL 里；`DELREF` 会先 `streamCleanupEntryCGroupRefs` 清掉组引用。真正打标记时用 `lpReplaceInteger` 改 flags——源码注释提醒 `lpReplaceInteger` 可能以不同宽度重编码并 realloc listpack，所以要先保存游标与 flags 元素的距离，改完再恢复。

节点内的条目全被删掉就把整个节点移除；否则更新 master entry 的有效/已删计数。**这里留着一处明确的未完成项**：源码写的是 `if (entries + marked_deleted > 10 && marked_deleted > entries/2) { /* TODO: perform a garbage collection. */ }`——也就是说「墓碑过多时回收空间」这条路径**当前没有实现**。

收尾时若 `s->length == 0` 则把 `first_id` 归零，否则若确实删过东西就用 `streamGetEdgeID(s, 1, 1, &s->first_id)` 重新取首个非墓碑 ID。两个包装函数 `streamTrimByLength` 与 `streamTrimByID` 只负责填参数：近似模式下 `limit` 取 `100 * server.stream_node_max_entries`，精确模式下取 0（不限量）。

### streamAppendItem 逐段

1. **定 ID**（`use_id`、`seq_given`）：都给了 → `id = *use_id`；只给了 `use_id` → 若 `s->last_id.ms == use_id->ms` 且 `last_id.seq == UINT64_MAX` 则 `errno = EDOM` 返回 `C_ERR`，否则 `id = last_id; id.seq++`；都没给 → `streamNextID(&s->last_id, &id)`。后者在 `commandTimeSnapshot() > last_id.ms` 时取当前毫秒、seq 0，否则沿用 `last_id` 并 `streamIncrID`。
2. **单调性**：`streamCompareID(&id, &s->last_id) <= 0` → `errno = EDOM`、`C_ERR`。注释：自动生成的 ID 也可能因序号溢出而回绕，检查对自动 ID 同样必要。
3. **体积**：`totelelen = Σ sdslen(argv[i]->ptr)`（`i < numfields*2`）；`totelelen > STREAM_LISTPACK_MAX_SIZE` → `errno = ERANGE`、`C_ERR`（注释：listpack 只能存 32 位长度的字符串，总大小也受 32 位限制）。
4. **找尾节点 / 开新节点**：`raxSeek(&ri, "$", NULL, 0)` 取最后一个节点；`lp_bytes + totelelen >= node_max_bytes`（`node_max_bytes` 取 `stream_node_max_bytes`，为 0 或 > 1<<30 时钳到 `STREAM_LISTPACK_MAX_SIZE`）或有效+已删计数 `count >= stream_node_max_entries` → `new_node = 1`；此时 `lp = lpShrinkToFit(lp)`、调整 `alloc_size`、若指针变了 `raxIteratorSetData`，并把局部 `lp` 置 NULL。
5. **新节点**：`master_id = id`；`streamEncodeID(rax_key, &id)`；`prealloc = 4096`（若 `stream_node_max_bytes` 更小取它）；`lpNew(prealloc)`；依次 `lpAppendInteger(1)`、`lpAppendInteger(0)`、`lpAppendInteger(numfields)`、每个 `argv[i*2]`（字段名）、`lpAppendInteger(0)`；`raxInsert(s->rax, rax_key, 16, lp, NULL)`；`flags |= STREAM_ITEM_FLAG_SAMEFIELDS`。
6. **已有节点**：`lp_bytes` 已算；`count = lpGetInteger(lpFirst(lp))`；`lp = lpReplaceInteger(lp, &lp_ele, count+1)`（更新有效数，可能 realloc，同步 `alloc_size`）；跳过 `deleted` 与 `num-fields` 两个元素；若 `numfields == master_fields_count` 则逐个字段比 `sdslen` 与 `memcmp`，全部相同才置 `flags |= STREAM_ITEM_FLAG_SAMEFIELDS`。
7. **写条目**：`lpAppendInteger(flags)`、`lpAppendInteger(id.ms - master_id.ms)`、`lpAppendInteger(id.seq - master_id.seq)`；非 SAMEFIELDS 时 `lpAppendInteger(numfields)`；对每对，非 SAMEFIELDS 时 `lpAppend(field)`，总是 `lpAppend(value)`；最后 `lpAppendInteger(lp_count)`（`numfields + 3`，非 SAMEFIELDS 再 `+ numfields + 1`）。`lpAppend` 可能 realloc，所以指针变了就 `raxInsert` 更新 value。
8. **收尾**：`s->length++`、`entries_added` 加一（不超 LLONG_MAX）、`s->last_id = id`、`if (s->length == 1) s->first_id = id`、写 `*added_id`。

### 命令层：xaddCommand 的其余细节

`streamParseAddOrTrimArgsOrReply(c, &parsed_args, 1)` 解析选项并返回 ID 参数的位置；`field_pos = idpos + 1`；arity 检查；显式 `0-0` 提前拒绝；`streamTypeLookupWriteOrCreate(c, c->argv[1], parsed_args.no_mkstream)`（键不存在且 NOMKSTREAM → 走 null reply；否则创建流）。调用 `streamAppendItem` 失败时：`errno == EDOM` 回「The ID specified in XADD is equal or smaller than the target stream top item」，否则回「Elements are too large to be stored」。成功后回 `createStreamIDString`（`sdsnewlen(SDS_NOINIT, 44)` + `sdscatfmt("%U-%U")` 预分配）；`notifyKeyspaceEvent(NOTIFY_STREAM,"xadd",...)`；`server.dirty++`；带 MAXLEN/MINID 则 `streamTrim` 并（若删了）通知 `xtrim`；近似模式改写成确定参数；`updateKeysizesHist`；`keyModified`；若 ID 不是显式完整的就把 ID 参数改写成实际值（AOF/复制）；`signalKeyAsReady(c->db, c->argv[1], OBJ_STREAM)`。XADD 还带 IDMP：`IDMPAUTO pid` 或 `IDMP pid iid` 时在写入前查 `idmpFindProducer`/`idmpLookupAndReply`，重复的 IID 直接回旧的 ID 而不追加；写入成功后才 `idmpInsertEntry`；失败时释放占位 entry（注释：a rejected XADD does not leave an empty producer behind）。

### 迭代器的前向与反向

`streamIteratorStart` 前半把 start/end 编成 16 字节大端（默认 0-0 与全 F），再用 `htonu64` 解回本机序存到 `start_ms/seq`、`end_ms/seq`；正向时若 `start` 非零就 `raxSeek("<=", start_key)`，越界回退 `"^"`；反向用 `end_key` 做同样定位，越界回退 `"$"`。完成后把 `lp`、`lp_ele` 置 NULL、`rev`、`skip_tombstones = 1`。

`streamIteratorGetID` 外层按节点推进（`si->lp == NULL || si->lp_ele == NULL` 时 `raxNext`/`raxPrev`）：进入新节点时 `streamDecodeID(si->ri.key, &si->master_id)`、读 master entry 的 `master_fields_count` 与 `master_fields_start`；正向跳过 `master_fields_count` 个字段名落到第一条；反向从 `lpLast(lp)` 开始（末尾 0）。内层：正向 `lpNext` 跳过上一条的 `lp-count`；反向读 `lp_count = lpGetInteger(lp_ele)`，为 0 说明到了 master entry，`si->lp = NULL` 换节点；否则 `while (lp_count--) lpPrev`。然后 `flags = lpGetInteger(lp_flags)`，`id = master_id; id.ms += delta; id.seq += delta`；`numfields = flags & SAMEFIELDS ? master_counts : lpGetInteger(...)`。放行条件：正向 `(id >= start) && (!skip || !DELETED)`，且超出 `end` 立即 `return 0`；反向对称（`id <= end`、超出下界则返回 0）。不满足放行时正向跳过 `numfields`（SAMEFIELDS）或 `2*numfields` 个元素，反向往回走 4（或 5，非 SAMEFIELDS）步回到上一条的 `lp-count`。`streamIteratorGetField` 用 `entry_flags & SAMEFIELDS` 决定字段名从 master 区还是就地取；整数编码的字段经 `lpGet` 拿到临时缓冲（`field_buf`/`value_buf`），所以指针只在下一次调用前有效。

### 删除与裁剪中的「引用」判定

`streamLinkCGroupToEntry(s, cg, key)`：`cgroups_ref` 是 rax，键 16 字节 ID，value 是 `list`（元素是 `streamCG *`）；已有列表就 `listAddNodeTail(cglist, cg)` 并返回该 `listNode *` 存进 NACK 的 `cgroup_ref_node`；没有就 `listCreate` + `raxInsertAt`（注释：`raxFindLink` 把停下的位置暂存，`raxInsertAt` 直接提交而不用再走一遍树）。`streamUnlinkEntryFromCGroupRef(s, na, key)` 在 `XACK`/组删除时调用：找到列表、`listDelNode(cglist, na->cgroup_ref_node)`，列表为空就 `raxRemove` + `listRelease`。`streamCleanupEntryCGroupRefs(db, s, id)`：遍历该 ID 的组列表，对每个组 `raxFind(group->pel, ...)` 拿 NACK，`pelListUnlink(group, nack)`、`raxRemove(group->pel)`、消费者的 PEL 也 `raxRemove`，然后 `streamFreeNACK`；最后 `raxRemove(s->cgroups_ref)` 与 `listRelease(cglist)`。

`streamEntryIsReferenced(s, id)`：没有组就 0；`min_cgroup_last_id` 缓存失效时遍历所有组取最小 `last_id`（`min_cgroup_last_id_valid` 位在 `streamUpdateCGroupLastId` 里当旧值与最小值相等或新 ID 更小时清零）；若 `min_cgroup_last_id < id`（有组还没读到它）→ 被引用返回 1；否则查 `cgroups_ref` 是否含该 ID。`streamTrim` 里 ACKED 只删 `streamEntryIsReferenced == 0` 的；DELREF 先清引用；KEEPREF 什么也不管（连整节点删除都允许，注释：不需要检查或清理组引用）。

### 其他命令落点

- `xrangeGenericCommand(c, rev)`：`start`（rev 时是 argv[3]）与 `end` 用 `streamParseIntervalIDOrReply` 解析，`(` 开区间；开区间的 start 要 `streamIncrID`、end 要 `streamDecrID`（失败报 invalid start/end ID）；`COUNT` 缺省 -1（后面换成 0 表示不限，`count == 0` 显式回 `nullarray`，`count < 0` 置 0）；查键或移类型错误；`streamReplyWithRange(c, s, &args)`（`min_idle_time = -1`）。
- `streamReplyWithRange` 在带组且 `min_idle_time != -1` 时先遍历 `group->pel_time_head` 起的时间链表（记录 `tail = group->pel_time_tail` 作为上界防死循环）：idle 不够就 break；命中的 PEL 条目回 `[id, fields, idle, delivery_count]`、若 NACK 的 consumer 不是当前消费者则把 NACK 从旧消费者的 PEL 挪到新消费者名下、`delivery_count++`（到 LLONG_MAX 不再加）、`pelListUpdate` 移到时间链尾、更新 `consumer->active_time`；有 `spi` 则传播成 XCLAIM。
- `xref`/`XREADGROUP` 新建 PEL 的逻辑见「一次操作」。`XACK` 见上。`XCLAIM`/`XAUTOCLAIM` 在 f08。
- `xtrimCommand`：解析参数、查键、调 `streamTrim`、近似参数改写、`dirty`。
- `streamValidateListpackIntegrity(lp, size, deep)` 在 RDB 加载时校验 listpack 结构（引用 e04/g01）。

## 一次操作里数据怎么变

### 一次 XADD 到已满节点：开新节点并写 master entry

设 `stream-node-max-bytes = 4096`、`stream-node-max-entries = 100`。尾部 listpack 当前 `lp_bytes = 4096 + 20`、有 100 条有效条目。客户端发 `XADD events * model gpt-4 latency 150`：

1. `xaddCommand`：`streamParseAddOrTrimArgsOrReply` 解析出 ID 是 `*`（`id_given = 0`）；参数必须是至少一对 field-value 且成对；`streamTypeLookupWriteOrCreate` 找到键；检查 `last_id` 不是 `UINT64_MAX-UINT64_MAX`。
2. `streamAppendItem(s, argv, 2, &id, NULL, 0)`：`streamNextID(&s->last_id, &id)` → 当前毫秒大于 last_id.ms 则 `id = (now, 0)`，否则 `id = last_id` 并把 seq 加一。`streamCompareID(&id, &last_id) <= 0` 为假（通过单调性闸门）。`totelelen = |"model"|+|"gpt-4"|+|"latency"|+3 = 17`，不超 `1<<30`。
3. `raxSeek(&ri, "$", NULL, 0)` 取到尾节点：`lp` 非空，`lp_bytes` 与 `totelelen` 之和 `>= node_max_bytes`（或 `count = 100 >= max_entries`）→ `new_node = 1`。此时先 `lp = lpShrinkToFit(lp)` 把旧 listpack 的预分配收回到实际大小（`alloc_size` 同步调整），并把新指针写回 `ri.data`；然后把局部 `lp` 置 NULL，进入「建新节点」分支。
4. 新节点：`master_id = id`；`streamEncodeID(rax_key, &id)`；`prealloc = min(4096, stream_node_max_bytes)`；`lp = lpNew(prealloc)`；写入 master entry：整数 1（有效数）、0（已删数）、2（字段数）、`"model"`、`"latency"`、整数 0 终止符。`flags |= STREAM_ITEM_FLAG_SAMEFIELDS`（第一条条目与 master 字段必然相同）；`raxInsert(s->rax, rax_key, 16, lp, NULL)` 把新 listpack 挂到树上。
5. 写条目：`lpAppendInteger(flags)`、`lpAppendInteger(ID.ms - master_id.ms)`（这里是 0）、`lpAppendInteger(ID.seq - master_id.seq)`（0），因为 SAMEFIELDS 跳过字段数与字段名，直接写两个值 `"gpt-4"`、`"150"`，最后写 `lp_count = numfields(2) + 3 = 5`。
6. 收尾：`s->length++`、`s->entries_added++`（不超 LLONG_MAX 时）、`s->last_id = id`；`length` 变 1 才更新 `first_id`（这里不是）。
7. 回到 `xaddCommand`：`createStreamIDString(&id)` 格式化 `ms-seq` 回给客户端；`notifyKeyspaceEvent(NOTIFY_STREAM, "xadd", ...)`；`server.dirty++`；无 trim 参数；`updateKeysizesHist`；若 ID 是自动生成或只给了 `<ms>-*`，把参数改写成实际 ID 以便 AOF/复制回放（注释：rewriting the ID argument with the one actually generated）；`signalKeyAsReady` 唤醒阻塞的客户端。

### 一次 XDEL 与一次 XTRIM

`XDEL events 1700000000000-0`：`xdelCommand` 先 `lookupKeyWriteOrReply(czero)`（键不存在回 0），把所有 ID 用 `streamParseStrictIDOrReply` 解析（数组在 8 个以内用栈上的 `static_ids`）；然后 `streamDeleteItem(s, &id)` → `streamIteratorStart(&si, s, id, id, 0)` 只定位这一个 ID → `GetID` 命中 → `streamIteratorRemoveEntry(&si, &myid)`：把条目的 flags 或上 `STREAM_ITEM_FLAG_DELETED`（`lpReplaceInteger` 可能改变宽度并 realloc，所以此前先记录游标相对偏移，改完复原），master entry 的 `count` 减 1、`deleted` 加 1；若原来 `count == 1`（删的是最后一条有效条目）则整块 `lpFree` + `raxRemove` 把这个节点摘掉。最后用当前 ID 重起一次迭代器。回到命令层：若删了 `first_id` 对应的条目则 `streamGetEdgeID(s,1,1,&s->first_id)` 重新求首个非墓碑 ID；删空了 `first_id` 归零；`dirty += deleted`；通知 `xdel`；回 1。

`XTRIM events MAXLEN ~ 1000`：`streamParseAddOrTrimArgsOrReply(c, &parsed_args, 0)` 解析出 `trim_strategy = TRIM_STRATEGY_MAXLEN`、`approx_trim = 1`、默认 `limit = 100 * stream_node_max_entries`；`streamTrim(c->db, s, &parsed_args, NULL)`：从 rax 头开始逐节点，若 `s->length <= maxlen` 停；节点能否整删看 `s->length - entries >= maxlen`；`KEEPREF` 才允许整块删（注释：不需要检查或清理消费者组引用），删完 `raxSeek(">=")` 继续；不能整删且 `approx && KEEPREF` 就 break，否则进入节点内逐条处理（还原 ID、看长度条件、跳过墓碑、按 ACKED/DELREF 决定能不能删、打标记），有效条目全删光就移除节点，否则更新 `count`/`deleted`（GC 仍是 TODO）。收尾：`length == 0` 则 `first_id = 0-0`，否则 `streamGetEdgeID(s,1,1,&first_id)`。回到 `xtrimCommand`：删了东西就通知 `xtrim`；**近似参数被改写成实际结果**（`streamRewriteApproxSpecifier` 把 `~` 换成 `=`，`streamRewriteTrimArgument` 把 MAXLEN 的参数换成当前 `s->length`，MINID 的参数换成 `max_deleted_id + 1` 或 `first_id`），这样副本与 AOF 回放时结果确定；`dirty += deleted`；回删除数。

### 一次 XREADGROUP 的读取：走向

`XREADGROUP GROUP g1 c1 COUNT 10 STREAMS events >`：`xreadCommand` 解析 GROUP、COUNT、STREAMS 与各键的 ID 后，对每组调用 `streamReplyWithRange(c, s, &args)`：`streamIteratorStart(&si, s, start, end, rev)`（start 是组的 `last_id` 加一等价物，实际由参数 `>` 映射而来），循环 `while (streamIteratorGetID(&si, &id, &numfields))`：先把 `group->last_id` 推进到 `id`（`streamUpdateCGroupLastId`，顺带维护 `entries_read` 与 `min_cgroup_last_id` 缓存），然后回 `[id, [field, value, ...]]`；如果没有 `NOACK`，`streamCreateNACK(s, consumer, &id)` 建一个待确认条目并用 `raxTryInsert(group->pel, buf, 16, nack, NULL)` 插入组的 PEL——若该 ID 已在 PEL 里（比如 `XGROUP SETID` 把游标改了回去），则复用那条 NACK、把它从旧消费者的 PEL 摘下来挂到新消费者名下、`delivery_count` 置 1、`pelListUpdate` 把它移到时间链尾；新 NACK 则插入消费者自己的 PEL、`streamLinkCGroupToEntry(s, group, buf)` 在 `cgroups_ref` 里登记「这个 ID 被这个组引用」、`pelListInsertAtTail` 挂到时间链尾。`consumer->active_time` 更新；若有 `spi` 则把这段增量改写成 `XCLAIM` 传播。读完 `arraylen` 条或用尽返回数组。确认走 `XACK`：在组 PEL 里 `raxFind` → `pelListUnlink` → 从组和消费者的 PEL 各 `raxRemove` → `streamDestroyNACK`（内部 `streamUnlinkEntryFromCGroupRef` 从 `cgroups_ref` 摘掉这个组的引用，列表空了就 `raxRemove`）。`XCLAIM` 则是从组 PEL 找到 NACK、转移 consumer 指针、更新 `delivery_time` 并 `pelListUpdate` 移到时间链尾。

## 边界与常见误解

1. **「流条目可以被 XADD 覆盖/原地修改」——不能。** 条目只能追加到尾部；唯一的「改」是 `XDEL` 给它打墓碑、`XTRIM` 删头部的条目。要改值只能删了再追加（新 ID）。
2. **「XADD 的显式 ID 比最后一条小会被接受」——不会。** `streamCompareID(&id, &s->last_id) <= 0` 就 `errno = EDOM` 返回 `C_ERR`，命令回「The ID specified in XADD is equal or smaller than the target stream top item」。自动生成的 ID 也可能因序号溢出而回绕，所以这个检查对自动 ID 同样必要。
3. **「给定 `1700000000000-*` 会复用序号 0」——不是。** 只有 ms 没给 seq 时：若 `last_id.ms == use_id->ms` 就沿用 `last_id` 并把序号加一（溢出 `EDOM`），否则直接用 `use_id`（序号 0）。
4. **「`0-0` 可以追加」——不行。** `xaddCommand` 在查找键之前就拒绝显式 `0-0`（「The ID specified in XADD must be greater than 0-0」），避免创建空流后失败留下空键。
5. **「条目 ID 存的是它自己的 16 字节」——不是。** listpack 里存相对 master ID 的两个差值（ms 差、seq 差）；真实 ID 是 master ID 加上这两个差值（`streamIteratorGetID` 里 `*id = si->master_id; id->ms += delta; id->seq += delta`）。
6. **「每个条目都存字段名」——不一定。** 字段个数与 master 相同且逐个 `memcmp` 相同就置 `STREAM_ITEM_FLAG_SAMEFIELDS`，字段名整段省略；否则写 `numfields` 和字段名。比较用 `int64_t e_len` 与 `sdslen(field)` 比长度再 `memcmp`。
7. **「XDEL 会释放空间」——不会。** 它只给条目打 `DELETED` 标志并把 master entry 的 `deleted` 计数加一、`count` 减一；`s->length` 减一。只有整块 listpack 里没有有效条目时才 `lpFree` + `raxRemove`。源码有 TODO 说墓碑占比高时应做 GC，但没实现。
8. **「`XLEN` 包含墓碑」——不包含。** `xlenCommand` 直接回 `s->length`（有效条目数）；`entries_added` 才是历史累计数。
9. **「`first_id` 就是树里第一个节点」——不是。** 它是第一个**非墓碑**条目的 ID；`streamTrim`/`xdelCommand` 在删掉首条目或删空后用 `streamGetEdgeID(s, 1, 1, &s->first_id)` 重新计算（skip_tombstones = 1），空流归 0-0。
10. **「XADD 的字段数可以任意」——必须至少一对且成对。** `xaddCommand` 用 `(c->argc - field_pos) < 2 || ((c->argc - field_pos) % 2) == 1` 判 arity。
11. **「~ 近似裁剪删得比要求的少是 bug」——按设计如此。** 近似模式在 KEEPREF 策略下整节点删不了就停；实际删除量取决于是不是整块节点能删。非 KEEPREF 时（ACKED/DELREF）即使近似也要继续在节点内逐条走，因为需要检查或清理组引用。
12. **「XTRIM 传播给副本的就是客户端写的 `~`」——会被改写。** `streamRewriteApproxSpecifier` 把 `~` 换成 `=`，`streamRewriteTrimArgument` 把 MAXLEN 换成当前 `s->length`，MINID 换成 `max_deleted_id + 1`（没删任何东西时用 `first_id`），使回放确定。
13. **「空流的字符串键还在」——流不会因为删空被删键。** `XDEL`/`XTRIM` 删光条目后键仍存在（`XLEN` 为 0、`XINFO STREAM` 仍能查），与删空后键保留的语义一致。
14. **「迭代器能跨修改保留」——不建议。** `streamIteratorRemoveEntry` 会重起迭代器；`lpReplaceInteger` 可能 realloc listpack；源文件注释说 `GetField` 返回的指针只在下一次迭代器调用前有效（假设期间没人改流）。
15. **「返回值 / 键名里有 `-` 就是非法 ID」——不是。** ID 解析先找第一个 `-` 切 ms 与 seq（`streamGenericParseIDOrReply`），`-` 与 `+` 单独是 0-0 与 UINT64_MAX（区间查询），`(` 前缀表示开区间。

## 关键取舍


**源码事实：** 条目的 ID 用相对 master ID 的差值编码，字段名与 master 完全相同时整个字段名段被省略。**源码事实：** 删除是打墓碑标记而不是真删；只有当一个 listpack 里再无有效条目时才整个节点释放。**源码事实：** 墓碑占比过半且总量超过 10 时本应做垃圾回收，但源码里是 TODO，尚未实现。**源码事实：** 裁剪有精确与近似两种模式，近似模式只按 radix 节点整块删。**源码事实：** 三种删除策略直接决定要不要连带处理消费者组引用。**源码事实：** `max_deleted_id` 允许是墓碑——注释写明「that doesn't matter, since no live entry lies between it and the last one actually deleted」。

**架构推论：** delta 编码加字段名模板，把「同构日志」的压缩率做到极致；代价是解码强依赖 master entry，master 一旦损坏整个节点都读不出来，所以才有 `streamValidateListpackIntegrity` 这类完整性校验。**架构推论：** 墓碑删除把「O(n) 数组搬移」换成「O(1) 打标记」，代价是需要额外的回收机制和一个「首个有效 ID」的重算；Redis 至今没实现那段 GC，说明墓碑回收是这类结构的长期负债。**架构推论：** 按 radix 节点为单位的近似裁剪，让 XTRIM 的成本与**节点数**相关而不是条目数相关，适合高频小批量裁剪；代价是裁剪精度变粗（近似模式下可能删得比要求的少，或留下比要求的多）。**架构推论：** ID 用「客户端毫秒时间 + 序号」两段式，天然适配「按时间排序 + 同毫秒内有序」；但它依赖客户端时钟，时钟回拨就会触发 `EDOM`，这正是追加路径上必须做单调性检查的原因。**架构推论：** 三种删除策略把「裁剪」与「消费者组语义」耦合在一起（`ACKED` 要查引用、`DELREF` 要清引用），代价是流的裁剪逻辑无法独立于组机制演进。

### 为什么用差值 + 模板而不是通用的 map 编码

通用 map/list 编码对每个条目都要重复字段名；事件流这类数据字段名固定、值很小。把字段名提到 master entry 做模板、把 ID 做成相对 master 的差值，每条 2 个字段的条目可以省掉两个字段名字符串和 16 字节完整的 ID，只剩 delta 整数（通常 1 字节 7 位编码）与 lp-count 一个额外整数。代价是：解码必须依赖 master entry（「master 一旦损坏整个节点都读不出来」），所以有 `streamValidateListpackIntegrity` 这样的独立校验；且 lp-count 必须与元素数严格一致，反向遍历的步数完全靠它。

### 删除是打墓碑而不是搬移

listpack 是变长编码的数组：真删要移动后面所有元素并重写每个条目的 lp-count 偏移。打墓碑是 O(1) 的：只改一个 flags 整数（`lpReplaceInteger`）并调整 master entry 两个计数。代价是空间不回收、迭代要跳过墓碑、以及需要一个「首个非墓碑 ID」的重算（`first_id` 维护成本）和 GC 机制——而源码里那段 GC 是 TODO（`entries + marked_deleted > 10 && marked_deleted > entries/2` 时「应当」做但没做）。只有整块 listpack 已无有效条目时才释放。

### 裁剪以节点为单位

近似裁剪在 KEEPREF 策略下只整块删节点，成本与节点数而不是条目数成正比；代价是删得「约等于」要求（可能少删或多留）。非 KEEPREF（ACKED/DELREF）时要检查或清理组引用，不能整块删，于是节点内逐条走。因为结果依赖运行时的组状态，传播给副本/AOF 的 XTRIM 参数必须改写成确定值（`streamRewriteTrimArgument`），否则回放结果不一致。

### 时钟与 ID

ID 的毫秒部分来自 `commandTimeSnapshot()`，依赖服务器的时钟；时钟回拨不会让新 ID 倒退（`streamNextID` 沿用旧 ms 并把序号加一），所以同一毫秒集中写入时序号会增长，甚至可以跨越很大范围。显式指定小 ID 或序号溢出的显式 ID 会 `EDOM` 被拒。多台服务器写同一个流时各自时钟不可比——流本身不解决跨机排序，需要单一权威分配 ID。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/t_stream.c` | `streamCompareID` | ID 比较：先比毫秒部分再比序号部分 |
| `src/t_stream.c` | `streamAppendItem` | 追加条目：生成并校验 ID、查体积闸门、判断是否开新 radix 节点、建 master entry、delta 编码写条目 |
| `src/t_stream.c` | `streamIteratorStart` | 迭代器初始化：起止 ID 编成大端 key、在 radix tree 上定位起始节点、设定墓碑策略 |
| `src/t_stream.c` | `streamIteratorGetID` | 迭代取下一条：还原 delta 编码的 ID 与字段数、按方向做区间判定、跳过墓碑 |
| `src/t_stream.c` | `streamTrim` | 裁剪：MAXLEN/MINID 两种策略、整节点删除与节点内逐条删除、三种删除策略与消费者组引用的处理 |
| `src/t_stream.c` | `streamDeleteItem` | 删除单条：精确定位后交给迭代器打墓碑标记 |

### 符号与文件对应

- `src/t_stream.c`：`streamNew`、`freeStream`、`streamDup`、`streamIncrID`、`streamDecrID`、`streamNextID`、`streamEncodeID`、`streamDecodeID`、`streamCompareID`、`streamGetEdgeID`、`streamAppendItem`、`streamTrim`、`streamTrimByLength`、`streamTrimByID`、`streamParseAddOrTrimArgsOrReply`、`streamParseAckDelArgsOrReply`、`streamGenericParseIDOrReply`、`streamParseID`/`streamParseStrictIDOrReply`、`streamParseIntervalIDOrReply`、`streamIteratorStart`、`streamIteratorGetID`、`streamIteratorGetField`、`streamIteratorRemoveEntry`、`streamIteratorStop`、`streamEntryExists`、`streamDeleteItem`、`streamIteratorGetID`、`streamLastValidID`、`createStreamIDString`、`streamIDEqZero`、`streamRangeHasTombstones`、`streamReplyWithRange`、`streamReplyWithRangeFromConsumerPEL`、`streamRewriteApproxSpecifier`、`streamRewriteTrimArgument`、`streamLinkCGroupToEntry`、`streamUnlinkEntryFromCGroupRef`、`streamCleanupEntryCGroupRefs`、`streamEntryIsReferenced`、`streamCreateNACK`、`streamFreeNACK`、`streamDestroyNACK`、`streamCreateCG`、`streamFreeCG`、`streamCreateConsumer`、`streamLookupConsumer`、`streamLookupCG`、`streamValidateListpackIntegrity`。
- 命令：`xaddCommand`、`xrangeCommand`/`xrangeGenericCommand`、`xrevrangeCommand`、`xlenCommand`、`xreadCommand`、`xdelCommand`、`xdelexCommand`、`xtrimCommand`、`xgroupCommand`、`xsetidCommand`、`xackCommand`、`xnackCommand`、`xpendingCommand`、`xclaimCommand`、`xautoclaimCommand`、`xinfoCommand`、`xinfoReplyWithStreamInfo`、`xreadGroupCommand`（在 xreadCommand 里）。
- `src/stream.h`：`streamID`、`idmpEntry`/`idmpProducer`、`stream`、`streamIterator`、`streamCG`、`streamConsumer`、`streamNACK`、`streamPropInfo`、`streamReplyRangeArgs`、`STREAM_DISTRIB_NEVER_COUNTED`。
- 其他：`src/rdb.c` 加载流（逐块 listpack 用 `streamValidateListpackIntegrity` 校验，NACK 用 `streamCreateNACK` + `streamLinkCGroupToEntry`）；`src/rax.c`（树）。配置：`stream-node-max-bytes`（默认 4096）、`stream-node-max-entries`（默认 100），`stream-idmp-duration`/`stream-idmp-maxsize` 属于幂等 ID 支持。

## 参考


- [Redis 源码：t_stream.c](https://github.com/redis/redis/blob/unstable/src/t_stream.c)
- [Redis 文档：流数据类型](https://redis.io/docs/latest/develop/data-types/streams/)
- [Redis 命令：XADD](https://redis.io/docs/latest/commands/xadd/)
- [Redis 命令：XRANGE](https://redis.io/docs/latest/commands/xrange/)

- [Redis 源码：src/t_stream.c（流类型实现）](https://github.com/redis/redis/blob/unstable/src/t_stream.c)
- [Redis 源码：src/stream.h（stream / streamID / 消费者组结构）](https://github.com/redis/redis/blob/unstable/src/stream.h)
- [Redis 文档：流数据类型](https://redis.io/docs/latest/develop/data-types/streams/)
- [Redis 命令文档：XADD / XRANGE / XTRIM](https://redis.io/docs/latest/commands/xadd/)
- [Redis 命令文档：XREADGROUP / XACK](https://redis.io/docs/latest/commands/xreadgroup/)
- [Redis 命令文档：XDEL / XTRIM / XLEN](https://redis.io/docs/latest/commands/xdel/)
- [Redis 配置：stream-node-max-bytes / stream-node-max-entries](https://redis.io/docs/latest/operate/oss_and_stack/management/config-file/)

## 与主核 / AI 的关系

流是 Redis 里唯一为「多消费者分摊 + 至少一次投递」设计的类型，主核若要做任务队列或事件溯源日志，这套结构值得整体借鉴：**追加只写不读改、ID 单调、消费者组各自维护投递水位与待确认列表**。其中「delta 编码 + 字段名模板」这一层是存储优化的典范——同构日志（字段名固定）的压缩率极高，AI 侧的推理事件流（每条都是 `request_id / model / latency_ms / status`）正好是同构日志的典型形态。

墓碑删除与未实现的 GC 是主核必须避免的坑：主核的多写者引擎没法像 Redis 那样靠单线程顺序推进来保证「墓碑数不会失控」，一旦墓碑占比高，随机读要跳过大量墓碑就会变成性能悬崖。主核要么一开始就用「标记删除 + 后台 compaction」并把 compaction 做成真正实现的路径，要么在页式存储里直接做行删除。

ID 依赖客户端时钟这一点对 AI 侧尤其要小心：多台推理机同时写同一个流时，各自的时钟不一致会导致 ID 回退并触发 `EDOM` 错误，追加直接失败。Redis 提供的解法是让序号在同毫秒内兜底，但跨机的毫秒部分仍然不可比——主核若做分布式日志，ID 分配必须由单一权威点（类似 Raft 的序号分配）产生，不能沿用「客户端时钟 + 本地序号」。
