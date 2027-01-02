---
project: redis
feature: rax-radix-tree
page_type: feature
schema_version: 2
refs:
  - path: src/rax.c
    symbols: [raxInsert, raxFind, raxSeek, raxNext, raxNew]
---

# 压缩前缀树

<figure class="wiki-viz" data-viz="redis-e04-rax-radix-tree" data-kind="flow-chart" data-title="# 压缩前缀树"></figure>

## 一句话职责

rax 是 Redis 用的基数树：它把字节串按公共前缀压成一条边，于是查找只走键长那么多步，同时保留了**字典序**——能按字节比较做前驱 / 后继定位，这是哈希表给不了的。

## 先讲个场景

rax 是一棵**压缩前缀树**：键按字节拆开，走树时一个字节一层，共享同一前缀的键共用同一段路径。为了不浪费节点，连续的「只有一个孩子」的节点会被压成一条边——边上存一整段字节串（比如 "ANNIBALE"），而不是七个各含一个字节的节点。它的节点里**存的不是节点自己的内容，而是它到孩子的边上的那些字节**：普通节点有一个字节数组（其孩子每条边的首字节，按升序排）和同样数量的子指针。插入一个和已有前缀部分重合的新键，往往要把压缩节点拆开，在新分叉处放入一个普通节点；插在离结尾差几个字节的位置还要把尾部改造成新键的叶子。除了压缩，它还有一条针对**定长键**（如 stream 消息 ID 这种固定长度的二进制串）的优化：既然所有键一样长，最深那一层的「节点」不必真的存在，值指针直接放在上一层的子指针槽里，每个键省掉一个节点分配。遍历则靠迭代器：它自带一个键缓冲区（前一百多字节放在结构体内部的静态数组里）、一个祖先栈，可以按 `raxSeek` 做有序定位——给出一个查询串和比较符（大于等于、小于、精确、最小、最大等），再用 `raxNext` 顺序前进。

## 数据结构长什么样



### raxNode 的三种变体

`raxNode` 的头是一个位域（`uint32_t`）：`iskey:1`（这个节点代表一个键）、`isnull:1`（关联值是 NULL 不存）、`iscompr:1`（压缩节点）、`size:29`（子节点数或压缩串长度，上限 `RAX_NODE_MAX_SIZE = (1<<29)-1`）。随后是 `data` 区。

- 普通节点（`iscompr=0`）：先是 `size` 个边字符（升序），然后是 `size` 个子节点指针；若 `iskey && !isnull`，末尾再跟一个值指针。
- 压缩节点（`iscompr=1`）：`size` 个字节的压缩串，然后是一个**子节点指针**（指向链末端那个真实节点），同样可选值指针。串中间的那些「中间节点」不存在，遍历时只是把 `i` 推进 `size`。
- 根节点 `head` 与所有节点相同结构，初始为一个 `size=0` 的空节点。

`struct rax`：`head`、`numele`（键数）、`numnodes`（节点数）、`alloc_size`（可选的内存统计指针）、`keyFixedLen`（0 表示变长键，否则所有键须恰为该长度）、`metadata[]`（可选的调用方元数据柔性数组）。

### 一个包含三条键的 rax 树形

键 "a"、"ab"、"abc" 都在树里（每个都是键、各带一个值）。根的普通节点边字符只有 'a'，它在 `size=1` 的普通节点里，孩子指针指向的节点既 `iskey` 又带一个子边 'b'（压缩节点，边长 1，或普通节点 1 个孩子），再往下到 'c' 后孩子为空。每个 `iskey` 节点末尾有值指针（数据区大小随 `isnull` 与是否有值变化）。若只插 "abc" 没有 "a"/"ab"：根是普通节点边 'a'，孩子是一个压缩节点，`iscompr=1`、`size=2`、`data` 为 "bc"，它的唯一子指针指向末尾那个 `iskey` 的空节点——"b"、"c" 两个中间节点都不存在。对比之下若键共享很长前缀（如 "prefix1"…"prefix9"），共享部分只存一次：根下是一个压缩节点 "prefix"，其后才按 '1'…'9' 分叉成普通节点。

### raxNode 的位域与分配

`raxNode` 的头部是一个 32 位字：低 3 位三个标志，余下 29 位为 `size`（`RAX_NODE_MAX_SIZE = (1<<29)-1`）。节点一次分配为一个连续块，大小由 `raxNodeCurrentLength` 算出：4 字节头 + `size` 字节边标签 + `size` 个子指针 + （`iskey && !isnull` 时）一个值指针。增删边时 `raxNodeRealloc` 调整分配大小并同步更新 `rax->alloc_size`（若调用方提供了该指针）。定长模式下 `keyFixedLen` 使 `raxSlotsAreValues(rax, depth)` 在深度 `keyFixedLen-1` 层为真：那一层节点的「子指针槽」里直接放值，不再指向 `raxNode`，遍历迭代器用 `leaf_slot_idx >= 0` 表示自己停在这种「虚拟叶子」上。

### 迭代器里的两个小栈

`raxStack` 是一个 `void**` 指针、`items`（当前条目数）、`maxitems`（容量）以及内建的 `static_items[RAX_STACK_STATIC_ITEMS]`（32 个指针位）；`stack` 默认指向 `static_items`，超过 32 层时改指向堆上的一组指针。它用来记录查找路径上的祖先节点（每个祖先加上进入它的边字符位置），这样从任意一个叶子往上「回到上一个分叉」时不必依赖递归调用栈。`raxIterator` 另有 `key_static_string[RAX_ITER_STATIC_LEN]`（128 字节）：当前键的长度在 128 之内时，键直接存在 `it->key` 指向的这块内建缓冲里，更长才切换到堆上分配的 `key_max` 容量；`key_len` 是当前键长。`flags` 中 `RAX_ITER_JUST_SEEKED` 表示刚定位完成、第一次 `raxNext` 应先返回当前元素；`RAX_ITER_EOF` 表示走到末尾；`RAX_ITER_SAFE` 表示安全迭代，允许遍历中修改树（更慢）。

## 机制是什么


`src/rax.h` 的注释用一张 ASCII 图把结构讲清楚了：一个节点的 `data` 段里放的是**边上的字节**，不是节点本身的内容。普通节点（非压缩）是 `[abc][a-ptr][b-ptr][c-ptr](value-ptr?)`——三个字节是三条出边的首字节，后面跟同样数量的子节点指针。压缩节点（`iscompr = 1`）是 `[xyz][z-ptr](value-ptr?)`——它代表 `x → y → z` 三个单子节点被合并成的链，只有最后一个 `z` 节点真实存在并被指针引用。

压缩的目的写在注释里：单子节点链越少越好，节点越少则指针越少、内存越小、查找越快。反过来，插入一个与现有前缀部分重合的键时，必须把压缩节点**拆开**（node splitting），源码注释用 "ANNIBALE" 举例列出了四种拆分情形。

节点头是 `raxNode`：`iskey:1`、`isnull:1`、`iscompr:1` 三个标志位，`size:29` 存子节点数或压缩串长度。`size` 用 29 位是因为 `RAX_NODE_MAX_SIZE` 是 `(1<<29)-1`。节点末尾可选地带一个值指针。

**固定长度键的叶子内联。** `raxNewEx` 的 `keyFixedLen` 参数大于 0 时表示「所有键长度都固定为这个值」，此时**叶子节点被省掉**：值指针直接存在父节点的子指针槽里，深度到 `keyFixedLen - 1` 的节点变成「叶子父节点」，其槽里放的是值而不是子节点指针。注释说这是「a very common case in Redis so this implementation is very useful」——每个键省一次 `raxNode` 分配。

**迭代器。** `raxIterator` 里有一份 `key_static_string[128]`（`RAX_ITER_STATIC_LEN`），当前键直接放在迭代器里；另有一份 `raxStack`，`RAX_STACK_STATIC_ITEMS` 是 32——前 32 层祖先走静态数组，不额外分配。栈的存在是因为节点没有 parent 指针（注释说这是为了省空间）。

本页只讲树的形状与查找 / 插入 / 迭代接口。哈希表的遍历在 e02，stream 的命令语义在 F 组。

### 压缩与定长内联

普通前缀树每个字节一个节点，键共享前缀时省下的只是重复部分，但单链上的每个节点仍各自带指针与头部，开销不小。rax 把「只有一个孩子的链」压成一个节点：节点里既存边标签（整段字节）又存唯一的子指针。查询顺着这条边逐字节比较，边走边消耗键的字节。这使节点数量与大前缀的共享度相关，内存显著减少、遍历步数减少（一条长边一步走完）。代价是插入要分裂压缩节点、删除要合并回压缩——实现复杂度高。定长键优化（`keyFixedLen`）更进一步：既然所有键同长，最后一层可以不存在，值放在上一层的槽里；注释称这是「Redis 里非常常见的情形」。遍历所用的祖先栈与键缓冲都预置了小的静态容量（`RAX_STACK_STATIC_ITEMS`=32、`RAX_ITER_STATIC_LEN`=128），避免常见短键在迭代时分配。

## 怎么实现的


**创建：`raxNew` → `raxNewEx(0, NULL, 0)`。** `raxNewEx(metaSize, alloc_size, keyFixedLen)` 的动作：断言 `keyFixedLen <= RAX_NODE_MAX_SIZE`；分配 `sizeof(*rax) + metaSize`（`metadata[]` 是给调用方挂自定义元数据用的柔性数组）；`numele = 0`、`numnodes = 1`；`head = raxNewNode(rax, 0, 0)` 建一个空的根节点。`alloc_size` 非空时，rax 会把自身占用的字节累加到这个指针上——这是给调用方做内存记账用的。

**查找：`raxFind` → `raxFindLink` → `raxLowWalk`。** `raxFind(rax, s, len, value)` 只做一件事：调 `raxFindLink(rax, s, len, value, &link)`，返回 1 表示找到（并把关联值写进 `value`），返回 0 表示没找到。

`raxFindLink` 除了返回「找到 / 没找到」，还返回一条 `raxNodeLink`——**停在哪里、该往哪个父槽写**。`src/rax.h` 把这个契约写得很清楚：「raxFindLink() produces a link. raxInsertAt() consumes it.」以及失效约定：「They become stale on ANY intervening rax mutation. Callers MUST commit (or discard) immediately after the find; do not interleave other rax calls on the same tree, do not retain across yield points.」

**插入：`raxInsert` = 一次查找 + 一次提交。** `raxInsert(rax, s, len, data, old)` 先调 `raxFindLink`（`value` 传 NULL）拿到 link，再调 `raxInsertAt` 提交。返回值语义是：**0 表示键已存在、值被覆盖**（旧值通过 `old` 出参带回），**1 表示新插入**。源码注释写明「Overwriting insert. One walk via raxFindLink, then commit at the recorded position.」——只走一遍树，不做「先查后插」的两遍遍历。另有 `raxTryInsert` 提供非覆盖语义：若键已存在则不动它，把旧值通过 `old` 返回并返回 0。

`raxInsertAt` 的分支顺序：

1. 若 `link->splitpos == RAX_LEAF_PARENT_STOP`（固定长度键、查找正好停在叶子父节点），直接覆盖那个内联槽，返回 0（已存在，被覆盖）。
2. 若走完了整个键（`consumed == len`）且当前节点不是压缩节点的中段：给节点 `raxReallocForData` 腾出值指针的空间；节点本来就是键就覆盖并返回 0；否则把它标成键（`raxSetData`）、`numele++`、返回 1。
3. 若停在压缩节点中间，必须先**分裂**：源码注释以 "ANNIBALE" 为例列了四种情形（插入 "ANNIENTARE"、"ANNIBALI"、"AGO" 等），共同点是「all the cases require the insertion of a non compressed node with exactly two children」，只有最后一种情形是单纯拆分压缩节点。
4. 否则在普通节点上加子节点，继续主插入循环：若当前节点没有子节点且剩余键长大于 1，就建成压缩节点把剩余后缀整段塞进去；否则逐字节加普通子节点。

**定位：`raxSeek(it, op, ele, len)`。** 操作符是一段字符串，函数按首字符分派：`>` 是大于、`>=` 是大于等于、`<` 是小于、`<=` 是小于等于、`=` 是精确匹配、`^` 是最小键、`$` 是最大键。源码注释写明识别方式：`op[0] == '>'` 看 `op[1] == '='` 决定是否带等号。

流程上：`^` 被翻译成 `raxSeek(it, ">=", NULL, 0)`——注释解释「Seeking the first key greater or equal to the empty string is equivalent to seeking the smaller key available.」；`$` 则从根一路走最右孩子（`raxSeekGreatest`）。其余操作符先做一次 `raxLowWalk` 定位到停点，再根据 `gt` / `lt` 决定往哪个方向走一步（`raxIteratorNextStep` 或 `raxIteratorPrevStep`）。

中途匹配有一个容易漏掉的细节，源码用 "f" / "foobar" 举例说明：若键集合是 `"f" = 1` 与 `"foobar" = 2`，那么 `seek("< foo")` 会停在压缩节点 "oobar" 的中间，但**这个节点本身就是答案 "f"**——所以这种情况不再往回走。源码注释：「if we stopped in the middle of a compressed node with perfect match, and the condition is to seek a key '<' than the specified one, then if this node is a key it already represents our match.」

**前进：`raxNext(it)`。** 它调 `raxIteratorNextStep(it, 0)`；返回 0 时区分两种情况——步进本身失败（内存不足）时置 `errno = ENOMEM`，走到末尾时置 `RAX_ITER_EOF` 并把 `errno` 清零。`raxPrev` 完全对称。

**真实 caller。**

- **stream 是 rax 最大的使用方。** `src/stream.h` 里 `stream` 结构有 `rax *rax`（注释「The radix tree holding the stream.」）、`rax *cgroups`、`rax *cgroups_ref`（消息 ID 到消费组的索引）、`rax *idmp_producers`；`streamCG` 有 `rax *pel`（该组的待确认消息列表）与 `rax *consumers`；`streamConsumer` 也有自己的 `rax *pel`。消息 ID 是定长二进制，所以这里天然吃到固定长度叶子内联的优化。
- **客户端追踪。** `src/tracking.c` 的 `TrackingTable` 与 `PrefixTable` 都是 rax——前者按被追踪的键建索引，后者按前缀建索引；`src/server.h` 里客户端的 `client_tracking_prefixes` 也是 rax。追踪失效消息需要按前缀做范围查找，哈希表做不到。
- **ACL。** `src/acl.c` 的 `Users` 是 rax（`src/server.h` 里声明为 `extern rax *Users`），另外还有一个 `commandId` rax 把命令名映射到命令 ID。
- **其他 rax。** `src/server.h` 的 `errors`（错误表）、`clients_index`（按客户端 ID 索引活跃客户端）、`clients_timeout_table`（阻塞客户端超时表）、`replication.c` 的 `blocks_index`（复制积压缓冲的块索引）、`src/ebuckets.c` 用 `raxNewEx(sizeof(uint64_t), NULL, EB_KEY_SIZE)` 建固定长度键的 rax 来索引集群异步迁移的桶、`src/module.c` 的 `RM_GetServerInfo` 用 rax 存放 INFO 的键值对。

**真实调用形态。** 全仓 `raxSeek` 的操作符分布是：`^` 73 次（取最小键后全量前向遍历）、`>=` 11 次、`$` 8 次、`<=` 4 次、`=` 1 次、`>` 1 次。也就是说**绝大多数用法是「从头到尾扫一遍」**，只有少数场景真的用到了有序定位。

**退化与回退路径。**

- **不支持的操作符直接失败。** `raxSeek` 的分派里没有匹配项时置 `errno = 0` 并返回 0——调用方必须检查返回值，不能假定它一定成功。
- **空树的 seek 是「成功但无元素」。** `it->rt->numele == 0` 时函数置 `RAX_ITER_EOF` 并返回 1——返回 1 不代表有元素，调用方还要看迭代器是否处于 EOF 状态。
- **查找时的内存不足。** `raxLowWalk` 若在压栈时分配失败，栈的 `oom` 标志会被置上；`raxSeek` 检查 `it->stack.oom` 后返回 0。
- **插入中途 OOM 的回滚。** `raxInsertAt` 有一条 `oom:` 标签：源码注释写明「This code path handles out of memory after part of the sub-tree was already modified. Set the node as a key, and then remove it. However we do that only if the node is a terminal node, otherwise if the OOM happened reallocating a node in the middle, we don't need to free anything.」——回滚只在停点是终端节点时做，中途失败则不释放（因为没有独立分配）。
- **link 的失效是最容易踩的坑。** `raxFindLink` 产出的 `stopnode` 与 `parentlink` 是**树内部指针**，任何一次 rax 变更都会让它们失效。源码的头文件与函数注释都反复强调「commit (or discard) immediately after the find」，并且「a second commit on the same link is undefined」。
- **随机遍历的分布是已知偏差。** `raxRandomWalk` 的注释写明「NOTE: if you use this function to generate random elements from the radix tree, expect a disappointing distribution. A random walk produces good random elements if the tree is not sparse, however in the case of a radix tree certain keys will be reported much more often than others.」——基数树上的随机游走**不是均匀采样**。

### `raxLowWalk` 怎么比较

压缩节点：`for (j = 0; j < h->size && i < len; j++, i++) if (v[j] != s[i]) break;` 如果 `j == h->size` 则整段压缩串匹配，继续走唯一的子指针；否则停在中间，`j` 就是 `splitpos`。普通节点：孩子按字节升序存；函数先比较最后一个孩子的边字符——顺序插入时几乎总是命中最后一个，所以这个快速路径划算；否则用 `memchr` 在整个边字符数组里找，找不到就停，`j = size`。`raxFind` 返回 1 的条件：`i == len`（输入耗尽）且循环停在节点开头（非压缩节点，或压缩节点的 `splitpos == 0`）且 `h->iskey`。`raxInsertAt` 覆盖已存在键时先 `raxGetData` 取旧值，再 `raxSetData` 写新值；`raxSetData` 在 `data == NULL` 时只置 `isnull`（不分配值指针的空间），否则确保末尾有值指针槽并 `memcpy` 存放。压缩节点的分裂见 `ANNIBALE` 的四种情形 + 一种（插在节点中段但无失配）；主插入循环里，加子节点可能把普通节点升级成压缩节点（若它是唯一孩子且剩余键还长）、反之有两条出边。`raxSeek` 先用 `raxLowWalk` 定位停在的节点与分叉位置，然后按 `gt`/`lt` 方向调用 `raxIteratorNextStep`/`raxIteratorPrevStep`；若失配位置在压缩节点内，根据失配的两个字节大小决定往该子树的最大键还是上一级继续。`raxNext` 调 `Step(it, 0)`，成功时清 `errno`，`it->flags` 含 `RAX_ITER_EOF` 时置 `errno=0` 返回 0。

## 一次操作里数据怎么变


### 一次 raxInsert 的完整路径

设树里已有键 "foobar"（路径上有压缩节点）。`raxInsert(rax, "foot", 4, data, &old)`：先 `raxFindLink(rax, "foot", 4, NULL, &link)` 走 `raxLowWalk`—— `h` 从 `head` 开始，第一字节 'f' 在普通节点的边字符里找到，下降；下一个节点是压缩节点，逐字节比较它的边串与剩余输入，到第 j 字节不同（或输入先结束）时停：`link.stopnode` 是该压缩节点，`link.consumed = i` 是已消耗的输入字节，`link.splitpos = j` 是压缩串内的分叉位置。`raxInsertAt(rax, "foot", 4, data, &old, &link)`：`consumed < len` 且停在压缩节点中间，于是按 `ANNIBALE` 样例的做法分裂——保存原压缩节点唯一孩子指针，建一个普通的分叉节点（其一个孩子是原压缩串在分叉处的那一字符，另一孩子是新键的相应字符）；若 `splitpos > 0` 还需把原压缩节点截到 prefix 长度并让它指向分叉节点，并可能建一个 postfix 节点挂住旧子树。随后以分叉节点为新键一侧继续主循环：剩余 "oot" 部分逐字节加普通子节点或（没有子节点时）建成压缩节点。最后该键所在节点 `iskey=1`，值写入节点末尾的 `value-ptr` 槽，`numele++`，返回 1（新插入）。若 \“foot\” 本来就在树里：`consumed == len`、节点不是压缩中段且已是键——走覆盖分支，`*old` 得到旧值、`raxSetData` 写入新值、返回 0。

### 一次固定长度键的查找

设 `raxNewEx(meta, NULL, keyFixedLen=8)` 建了一棵固定 8 字节键的树（stream 的 ID 就是这样）。插入 `8 字节 ID` 之后：从根开始，`raxLowWalk` 每下降一层 `i` 加一（压缩节点里一次加整段长度）；当 `i` 首次等于 `keyFixedLen - 1` 时 `raxSlotsAreValues(rax, i)` 为真——下一层本应是一个叶子节点，但叶子内联了。函数在此停下：记 `link->stopnode = h`、`consumed = i`（=keyFixedLen-1）、`splitpos = RAX_LEAF_PARENT_STOP`、`leafSlot = h->iscompr ? 0 : j`（压缩父节点只有一个槽、普通父节点是对应的边下标），并把 `*value` 设为 `raxLeafParentReadSlot(h, leafSlot)`，返回 1。`raxInsertAt` 提交时，第一个判断就是 `splitpos == RAX_LEAF_PARENT_STOP`：把旧值经 `old` 带回、`raxLeafParentWriteSlot(h, leafSlot, data)` 写入、返回 0（已存在被覆盖）——不必分配任何节点。若这次键的某字节在边字符里找不到，走的是普通失配路径（不对槽做操作）。对于同一个树再插入一个全新的 8 字节 ID，`raxLowWalk` 会在某一层失配；`raxInsertAt` 继续主插入循环，到叶子父那一层（通过 `raxAddSlot` / `raxCompressNodeWithValue`）把值放进新的槽里——这种路径下「值」是作为新槽的内容产生的，不会出现 `raxNode` 其实体。

## 边界与常见误解

1. **「`raxFindLink` 返回的 link 可以留着以后用」——不行。** 注释写明 `stopnode` 与 `parentlink` 是树内的内部指针，任何 rax 变更后失效；必须在查完立刻提交或丢弃，不能在这之间调用别的 rax 函数，也不能跨出让点保存。
2. **「`raxInsert` 遇到已有键会报错」——不会。** 它覆盖旧值并返回 0（旧值经 `old` 带出）；想保留旧值要用 `raxTryInsert`，它在键已存在时不改值、返回 0。
3. **「压缩节点中间存的是节点」——不是。** 中间节点不存在：压缩串 `size` 字节加一个指向末端的子指针；查找中途匹配失败时要在这个位置分裂节点。
4. **「`raxFind` 返回 1 只要走完了键」——还要节点是键。** `raxLowWalk` 返回 1 的条件是：完全消耗输入（或定长叶子命中）、干净停在节点开头（压缩节点不能停在中段）、且 `iskey` 为真。
5. **「定长键的树也有叶子节点」——没有。** `keyFixedLen > 0` 时第 `keyFixedLen-1` 层节点的槽里放的是值（`leaf_slot_idx >= 0`），`raxLowWalk` 在此停下并直接读槽；长度不符的插入是程序错误。
6. **「`raxSeek` 只有精确查找」——不是。** 支持 `>`、`>=`、`<`、`<=`、`=`、`^`（最小键）、`$`（最大键）；`^` 等价于对空串做 `>=`，`$` 一路取最右孩子。
7. **「`raxNext` 返回 0 表示出错」——不一定。** 返回 0 时看 `errno`：`RAX_ITER_EOF` 时 `errno` 被清零，步进因 OOM 失败时置 `ENOMEM`。`RAX_ITER_JUST_SEEKED` 标志让刚定位后的第一次 `raxNext` 先返回当前元素。

## 关键取舍


**源码事实：** 边上的字节存在父节点里，压缩节点把单子节点链合并成一段字符串。**源码事实：** 查找沿键的字节逐层下降，代价是键长。**源码事实：** 固定长度键可以省掉叶子节点，值直接内联在父节点的子指针槽里。**源码事实：** `raxInsert` 是「一次查找 + 一次提交」，返回 0 表示覆盖了旧值。**源码事实：** `raxSeek` 支持 `>`、`>=`、`<`、`<=`、`=`、`^`、`$` 七种操作符。**源码事实：** `raxFindLink` 产出的 link 在任何变更后即失效。**源码事实：** 随机游走在 rax 上分布不均。

**架构推论：** 用压缩换空间与查找步数，代价是**插入要能拆分节点**——代码复杂度显著高于哈希表，而拆分规则（源码里四种情形的图解）是最容易写错的地方。**架构推论：** 把「查找」与「插入」合成一次遍历（`raxFindLink` + `raxInsertAt`）省掉一整趟树遍历，代价是引入了「link 在提交前不得失效」这条脆弱契约——任何在两次调用之间插入其他操作的代码都会踩到未定义行为。**架构推论：** 固定长度键的叶子内联说明 Redis 里**定长二进制键是主流**（stream 消息 ID、集群桶键），针对这一形态做特化比追求通用性划算；代价是同一个 rax 实现里要同时维护压缩节点、普通节点、内联叶子三种形态，遍历代码到处要做 `raxSlotsAreValues` 判断。**架构推论：** 随机遍历分布不均这个「已知缺陷被写在注释里」的做法值得学——它把限制变成契约的一部分，而不是留作隐藏行为。主核若要做向量索引，同样要在「精确查找」与「近似最近邻」之间做选择：rax 只能做前者；ANN 类索引（hnsw 等）只能做后者且分布有偏，主核若把两者混在一个接口里，必须把这条差异暴露给调用方。AI 侧若用 Redis 的 rax 存「按前缀组织的文档块」，可以利用 `>=` / `<=` 做范围定位；但若用 `raxRandomWalk` 抽样做重算，会因为分布偏斜而反复命中少数几个前缀。

### 一次查找 + 一次提交的脆弱契约

`raxInsert` 为了「只走一遍树」把插入拆成 `raxFindLink`（走一遍产出 `raxNodeLink`）与 `raxInsertAt`（在记录的位置提交）。这省掉了「先 `raxFind` 再插入时再走一遍」的重复遍历，但引入一条约束：link 里的 `stopnode`、`parentlink` 是指向树内部的指针，树一有改动就失效，必须在查到后立即提交；提交本身还可能 realloc 节点、加槽并更新父指针。调用方若在两者之间做了别的 rax 操作（比如插入别的键）就会踩到垃圾指针——源码注释把这条写得很醒目，并在调试构建里用 `debugAssert(raxLinkStillValid(...))` 复走一遍核对。

## 源码落点


| 路径 | 符号 | 作用 |
|---|---|---|
| `src/rax.c` | `raxNew` | 创建空基数树，根节点无子节点，可选开启固定长度键的叶子内联 |
| `src/rax.c` | `raxFind` | 精确查找：沿键字节下行，返回是否命中并回填关联值 |
| `src/rax.c` | `raxInsert` | 覆盖式插入：先查找定位、再在记录的位置提交，返回 0 表示覆盖了旧键 |
| `src/rax.c` | `raxSeek` | 按比较操作符把迭代器定位到指定位置，支持大于等于、小于等于、首尾等七种语义 |
| `src/rax.c` | `raxNext` | 迭代器前进：走到下一个键，末尾时置 EOF 并与内存不足区分 |

### 符号与文件对应

- `src/rax.h`：`raxNode`、`struct rax`、`raxStack`、`raxIterator`、`raxNodeLink`、`RAX_NODE_MAX_SIZE`、`RAX_STACK_STATIC_ITEMS`、`RAX_ITER_STATIC_LEN`、`RAX_ITER_JUST_SEEKED`/`RAX_ITER_EOF`/`RAX_ITER_SAFE`、`RAX_LEAF_PARENT_STOP`。
- `src/rax.c`：`raxNewEx`（209）、`raxNewNode`（182）、`raxFind`（1362）、`raxFindLink`、`raxLowWalk`（725）、`raxInsert`（1337）、`raxTryInsert`（1348）、`raxInsertAt`（845）、`raxSeek`（2160）、`raxNext`（2348）、`raxPrev`、`raxIteratorNextStep`、`raxIteratorPrevStep`、`raxSplit`、`raxCompressNode`、`raxAddChild`、`raxRemove`（1460）、`raxStart`/`raxStop`。
- 使用方：`src/stream.h`/`stream.c`（消息 ID）、`src/tracking.c`（`TrackingTable`/`PrefixTable`）、`src/acl.c`（`Users`、`commandId`）、`src/server.h`（`errors`、`clients_index`、`clients_timeout_table`）、`src/replication.c`（`blocks_index`）、`src/ebuckets.c`、`src/module.c`。

## 参考


- [Redis 源码：rax.c](https://github.com/redis/redis/blob/unstable/src/rax.c)
- [Redis 源码：rax.h](https://github.com/redis/redis/blob/unstable/src/rax.h)
- [Redis 文档：数据类型（Stream）](https://redis.io/docs/latest/develop/data-types/streams/)

- [Redis 源码：src/rax.h（节点布局、迭代器与 link 契约）](https://github.com/redis/redis/blob/unstable/src/rax.h)
- [Redis 源码：src/rax.c（raxLowWalk / raxInsertAt / raxSeek）](https://github.com/redis/redis/blob/unstable/src/rax.c)
- [Redis 文档：stream 内部使用 rax 的结构说明（见 stream 相关命令文档）](https://redis.io/docs/latest/commands/xadd/)

## 与主核 / AI 的关系

rax 对主核的直接用途是**有序的定长键索引**：主核的多模态表若需要「按主键范围扫描」或「按前缀定位」，基数树比 B 树更省一层间接，且查找代价直接与键长成正比。值得抄的是**「定长键特化」**这条思路——主核的记录 ID、向量 ID、文档哈希往往都是定长二进制，为它们单独做一条「值内联到父节点槽位」的路径，能省下每个键一次节点分配，在亿级条目下这是可观的差异。

另一条值得带走的是 `raxFindLink` / `raxInsertAt` 这种**「一次遍历完成查找与插入」**的写法：主核若用 B 树做索引，同样的「先定位再插入」合并能把两次树高降为一次。代价是那条脆弱契约——主核是多写者引擎，**定位与插入之间极可能被另一个写者插入**，因此这条契约在并发下必须重新设计成「持锁完成整个 find+insert」或「用带回滚日志的乐观插入」，不能照抄 Redis 的「调用方保证中间不插入」。

不可照搬的是**「用压缩节点换内存」在并发下的代价**：拆分压缩节点意味着要原地改动多个父指针，在主核的行锁粒度下这会与「只锁一行」的假设冲突；主核更适合用不可变节点 + copy-on-write 的树结构。

AI 侧要注意：rax **只能做精确匹配**，不能做相似度检索。若 AI 侧把 embedding 塞进 Redis 期待「近似查找」，用 rax 只会得到精确命中的那一条；近似最近邻必须交给专门的 ANN 索引，而这类索引普遍存在分布偏斜与召回 / 延迟的取舍。
