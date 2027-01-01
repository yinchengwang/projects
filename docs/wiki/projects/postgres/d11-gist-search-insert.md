---
project: postgres
feature: gist-search-insert
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/gist/gist.c
    symbols: [gistinsert]
  - path: src/backend/access/gist/gistproc.c
    symbols: [rt_box_union, box_penalty]
---

# GiST 搜索与插入

<figure class="wiki-viz" data-viz="postgres-d11-gist-search-insert" data-kind="flow-chart" data-title="GiST 搜索与插入：摘要键、penalty 与锁升级"></figure>

## 一句话职责


GiST 通过 opclass 提供的键判定与扩张规则，把新索引项导向合适子树并在扫描时剪除不可能匹配的分支。

GiST 是一棵由 opclass 定义语义的平衡树：内部项的键是其下方项的摘要（union 的结果）。`gistinsert` 通过 `GISTSTATE` 调 opclass 的支持函数，`gistdoinsert` 从根下降，用 `gistchoose` 的 penalty 选孩子（并在需要时更新父项的摘要键），到叶子插入；查询则用 `consistent` 从根向下剪枝，返回 TID 并可能标 recheck。

## 先讲个场景


前面讲过的 B 树、GIN 都有非常具体的结构（有序键的树、倒排的键到 TID）。GiST 是另一种东西：它不是一种特定的索引，而是一个**用来构造各种平衡树的框架**。在 GiST 里，每一个索引节点并不存一个精确的值，而是存一个「概括」（summary）：这个节点以下的全部内容的某种概括。举例来说，给几何的矩形（box）建 GiST 索引时，每个叶子项是一个矩形；每个内部项的键是把其下所有矩形围起来的**最小包围盒**；查询「哪些矩形与某个查询矩形相交」时，从根开始：如果一个子树的包围盒与查询矩形不相交，那么这个子树里不可能有答案，跳过；否则进去继续看。
这种「摘要是其下内容的概括」的思想要求 opclass 提供一组函数：怎么判断一个摘要与查询是否可能相符（consistent）、怎么把多个摘要并成一个更大的（union）、怎么把一个用户值变成索引里的键（compress）与反过来（decompress）、把一个新项插入某个子树要付出多大代价（penalty）、一个满页怎么拆成两半（picksplit）等。GiST 的核心代码只知道「调这些函数」，不知道它们算的是什么。
这一页以几何 box 为例，讲 GiST 的插入与搜索：关键的 `GISTSTATE`、摘要键的形态、内部页上如何用 penalty 选孩子以及父键的更新、下降时的锁升级与重试、扫描一侧的 consistent 与 recheck。页的分裂与 parent downlink 的修复属于页维护，本页只提它与插入的关系，不展开细节。

## 数据结构长什么样


### `GISTSTATE`

每次对某个 GiST 索引进行插入或扫描时，都会用到这个索引的 opclass 所提供的一组函数。`GISTSTATE` 缓存了它们：`consistentFn`（一致函数）、`unionFn`、`compressFn`、`decompressFn`、`penaltyFn`、`picksplitFn`、`equalFn`、`distanceFn`（供最近邻查询），每个是一个 `FmgrInfo`（用于调用）加上该索引对应列的属性信息（`GISTENTRY` 数组所需的 `TupleDesc`、`attnum`、是否是 leaf 等）。`GISTSTATE` 通常在 `gistinsert` 里通过 `IndexInfo->ii_AmCache` 缓存：第一次插入时构建，之后同一索引重复使用。

### `GISTENTRY`

一个值进入 GiST 的世界时被包装成 `GISTENTRY`：`Datum key`（压缩后的值）、`bool leaf`（是不是叶子项）、`page`/`offset`（若这个值来自索引页上的某项）、以及可能保存的原始值（`original`，便于解压或比较）。`compress` 把一个普通 Datum 变成适合存的键（可能转换成更紧凑的类型或格式）；`decompress` 则把键还原成能比较的形式；内部项的键是由 `union` 得到的摘要，不经过 `compress` 的普通路径。同一套 support 函数同时用于叶子与内部项，靠 `leaf` 标志区分该怎么做。

### `GISTInsertStack` 与页标志

插入时从根到叶的路径保存在一个「栈」里：每一层记录页缓冲（`buffer`）、页内的位置（`offnum`）、页的 LSN（用于升级锁时的验证）、锁的状态（是否已持有排他锁）、以及从上层过来的某种「到达这个子页所对应的父项」。页的 opaque（`GISTPageOpaque`）里有 `rightlink`（右兄弟块号）、`level`（层级）、`flags`（`F_LEAF`、`F_DELETED`、`F_FOLLOW_RIGHT`、`F_PAGE_INDEX` 等）、`nsn`（节点分裂号，Node Sequence Number）与 `gist_page_id`。`F_FOLLOW_RIGHT` 表示这一页已被分裂，应当跟着 `rightlink` 往右找 —— 并发中的读者或插入者遇到它就右移（类似 B-link 树的 right-link 处理）。`nsn` 则与父项的 LSN 一起，用来判断父页中的 downlink 是否与当前子页的状态一致。

### 索引元组里的键与 TID

GiST 的叶子页里，每一个项是一个索引元组（`IndexTuple`）：它的若干属性是各索引列的键（经过 compress 的形态）、`t_tid` 指向堆行。内部页里的项也是索引元组，但它的属性是**摘要**（union 的结果）：例如几何 box 的内部项是一个包围盒，它概括其下所有叶子项。因为摘要与叶子键的类型、形态可能不同（虽然通常同列同类型），所以 `GISTSTATE` 里为每一个被索引列都准备了 `FmgrInfo`（该列的 support 函数）与该列的属性信息。在比较或合并内部项时，core 会先把索引元组的对应属性 `decompress`（如果需要）成可计算的形式，再调 support 函数；结果再 `compress` 回索引形式写进页。

### `GISTPageOpaque` 的字段

它挂在页的 opaque 位里：`rightlink`（同层右兄弟块号；没有右兄弟时为 `InvalidBlockNumber`）、`level`（层号，叶子为 0；根最大）、`flags`（`F_LEAF`：这是叶子；`F_DELETED`：已删除；`F_FOLLOW_RIGHT`：本页曾被分裂、请跟随右链；`F_PAGE_INDEX`：页有特殊的索引数据等）、`nsn`（Node Sequence Number：一次分裂分配的新编号，用于判断父 downlink 是否与当前子页一致）与 `gist_page_id`（魔数）。在并发分裂的过程中，`F_FOLLOW_RIGHT` 与 `nsn` 的组合（加上父项的 LSN 信息）让读者与插入者能判断「这一页是否已经被分出去了、该去哪一边」。

## 机制是什么



GiST 是可扩展的平衡树访问方法；内部 downlink 保存对其下方项的摘要键，具体键如何一致性判定、合并和计算插入代价由 opclass support procedure 定义。以几何 box 实现为例，父键是覆盖子项的最小包围盒，插入代价是并入新项后面积的增量。

本文聚焦插入路径与几何 support procedure 示例。它不负责定义所有 opclass 的业务语义，也不负责堆元组可见性或 SQL 谓词的最终判定；对于有损摘要，扫描端可能需要回表重检。页拆分及其 parent downlink 修复由页维护路径执行，非本页主要边界。

GiST 把「树的结构」与「键的语义」拆开了：树怎么分层、怎么保持平衡、怎么在父层存摘要 —— 这是核心；而「什么算匹配」「怎么把两个键合成一个摘要」「插入到哪个孩子」—— 这是 opclass。这样同一棵树可以表达 B 树（键是精确的，摘要等于键本身）、R 树（几何矩形）、范围、文本等各种索引。它因此是「可扩展索引」中最灵活的一类，但灵活的代价是：每个操作都要回调用户函数，而且摘要可能导致假阳性（consistent 为真但实际不匹配），需要 recheck。

GiST 把「树的结构」与「键的语义」拆开了：树怎么分层、怎么保持平衡、怎么在父层存摘要，这是核心；而「什么算匹配」「怎么把两个键合成一个摘要」「插入到哪个孩子」，这是 opclass。这样同一棵树可以表达 B 树（键是精确的，摘要等于键本身）、R 树（几何矩形）、范围、文本等各种索引。它因此是「可扩展索引」中最灵活的一类，但灵活的代价是：每个操作都要回调用户函数，而且摘要可能导致假阳性（consistent 为真但实际不匹配），需要 recheck。

## 怎么实现的



1. `gistinsert` 通过 `IndexInfo.ii_AmCache` 缓存 `GISTSTATE`，把 SQL 值按列执行压缩函数形成 `IndexTuple`，将堆 TID 写入 tuple 后调用 `gistdoinsert`。
2. `gistdoinsert` 从根开始下降。页面先取共享 buffer lock 并记录 LSN；遇到需更新 downlink 或叶页插入时升级为排他锁，升级期间若 LSN 已变化则重试，避免按过期页面状态写入。
3. 内部页调用 `gistchoose`。它按索引列顺序比较 penalty，较早列优先；某项键需要扩张时由 `gistgetadjusted` 对旧摘要和待插入键调用 union，若 union 改变则回写父 downlink，然后继续向所选子页下降。
4. 几何 box 的 `rt_box_union` 逐坐标取边界极值；`box_penalty` 计算 union box 面积减原 box 面积。通用 GiST 核心不假定 box 格式，只调用已经加载到 `GISTSTATE` 的 support 函数。
5. 到达叶页后，以排他锁调用 tuple 插入路径；空间足够则写页，空间不足则分裂并沿 stack 修复父级 downlink。并发拆分可用 rightlink、`F_FOLLOW_RIGHT` 和 LSN/NSN 检查协调；出错留下的不完整拆分可由后续插入修补。
6. buffer pin 与锁随 stack 生命周期释放；用户定义 support procedure 在临时 memory context 调用，随后 reset，避免每次插入累积其分配。

还有一点值得记：GiST 的「摘要」有一个「越往上越大」的趋势 —— 父项的键是子项的 union，union 可能比每个单独的键都大（例如包围盒变大）。插入一个新键时，路径上的父项的摘要可能都要相应地扩张，这就是为什么插入不仅要走到底，还要逐层更新父项。把这些更新集中处理（如先记下栈、再写回）或逐层在锁下处理，是不同实现的选择；不管哪种，都需要处理「更新时页已改变」（用 LSN 检验）的情形。

关于 why 用 LSN 检验：读页时记下它的 LSN；当你要从共享锁升级为排他锁时，页可能在这期间被别人改过。如果改了，那之前基于旧页内容做的选择（哪个孩子、要不要更新摘要）就可能都过时了 —— 所以验证 LSN 一致后才写，否则重试。这与 B 树下降时用 high key/右链验证的方法类似，但由于 GiST 没有固定顺序，无法像 B 树那样靠范围判断，只能靠页的版本号。

还有一点值得记：GiST 的摘要有一种「越往上越大」的趋势 —— 父项的键是子项的 union，union 可能比每个单独的键都大（例如包围盒变大）。插入一个新键时，路径上的父项的摘要可能都要相应地扩张，这就是为什么插入不仅要走到底，还要逐层更新父项。

关于为什么用 LSN 检验：读页时记下它的 LSN；当你要从共享锁升级为排他锁时，页可能在这期间被别人改过。如果改了，那之前基于旧页内容做的选择（哪个孩子、要不要更新摘要）就可能都过时了 —— 所以验证 LSN 一致后才写，否则重试。这与 B 树下降时用 high key/右链验证的方法类似，但由于 GiST 没有固定顺序，无法像 B 树那样靠范围判断，只能靠页的版本号。

另外，搜索一侧返回的 `recheck` 不是错误而是一个明确的提示：这个匹配只基于摘要。对几何而言，有些 opclass 的叶子项本身就是精确的（box 存的就是矩形），这时可能不需要 recheck；而内部摘要（包围盒）必然是近似的。

## 一次操作里数据怎么变


### 插入：gistinsert

`gistinsert(rel, values, isnull, heap_t_ctid, heapRel, checkUnique, indexUnchanged, indexInfo)`：从 `indexInfo->ii_AmCache` 取得（没有就构建并缓存）这个索引的 `GISTSTATE`；对每个被索引列的值调 `compress`（若 opclass 提供了）把它变成索引中的键的形态；把各列组成一个索引元组（`index_form_tuple` 或 GiST 自己的元组构造，把堆 TID 放进 `t_tid`）；调用 `gistdoinsert(rel, itup, freespace, giststate, heapRel, ...)`。

### 下降：从根到叶

`gistdoinsert` 从根页开始（根页号从元页/上次记录取？GiST 的根由 `GIST_ROOT_BLKNO`（块 0）是元页还是根？—— 实际是读元页拿根，或使用首块信息）。对当前页：

1. 先以共享模式读这个页（`ReadBuffer` 拿到 pin，`LockBuffer(buffer, GIST_SHARE)`）。检查页的标志与 NSN 等，如果它是「跟随右链」的页（`F_FOLLOW_RIGHT`），就释放并跳到 `rightlink`（并发分裂的后果）。
2. 若当前页不是叶子：
   - 调 `gistchoose(rel, page, itup, giststate)`，它对页上每个子项计算 `penalty`：把新元组的键（解压后）与子项的键（解压后）用 opclass 的 `penalty` 函数比较，得到「如果走这个子项，摘要会扩大多少」。`gistchoose` 按索引列逐列比较这些 penalty：第一列小的胜，第一列相等才看第二列，以此类推 —— 也就是列有优先级，不是把各列加分求和。如果所有列的 penalty 都相同，它用一个小随机决定「保留原来的候选还是换成新的」，以打散相同键的子项、避免它们都堆在一侧。
   - 选好子项后，检查把新元组并入这个子项后它的摘要是否要变：`gistgetadjusted(rel, oldtup, addtup, giststate)` 调 `union` 把旧的摘要与新的键合并，若结果与旧的**不相等**（`equal`），就要更新这一页的 downlink（把页上该项的键改成新摘要）。这时需要排他锁：若当前只持有共享锁，先释放共享锁、取排他锁，并检查页的 LSN 是否还是记录的那个值 —— 变了说明别人改过，放弃重试；没变则用 `gistreplace` 更新该项，并记录这次写入的 LSN。
   - 然后进入子页继续（把当前项的 buffer 读出来，带上指向子页的 downlink 信息入栈）。
3. 到了叶子页：同样先共享锁；要插入需要排他锁 → 升级并按 LSN 验证。调 `gistinserttuple` / `gistplacetopage`：如果页有足够空间，把新元组放进页（在返回的 `offset` 处），记录 WAL（`XLOG_GIST_INSERT_LEAF`），设 LSN、标脏；如果放不下，就走分裂路径。

### 分裂与父 downlink 修复（概述）

页满时 `gistSplit` 调 opclass 的 `picksplit` 把页上的项分成两组，生成新的右页与分裂后的两组摘要键；新右页挂在原来页的右边（`rightlink` 链接），并把原页标上 `F_FOLLOW_RIGHT` 直到父页更新完毕；同时记录新的 NSN。然后把「新右页的摘要键 + 块号」插进父页，父页也可能满而继续分裂；根若分裂则新建一个根。插入期间栈里保存了到各父页的路径，用它来完成这些更新。如果中间需要等待、或者有并发插入，可能需要按新的页状态重做某一部分。这部分属于页维护路径，本页不展开。

### 用户定义的函数与内存上下文：一个容易忽略的细节

support procedure 是 opclass 实现的代码，它可能用 `palloc` 分配内存（例如构造 `GISTENTRY` 或中间结果）。GiST 核心在调用这些函数前会切换到自己的临时内存上下文，调用之后把它 `MemoryContextReset` —— 因为插入一页可能调这些函数多次（每次比较 penalty、每次判断摘要是否变化），不清理就会在事务内不断积累直到用尽内存。

### 搜索

`gistgettuple`/`gistgetbitmap`：从根下降。对每个子项（叶子或内部），调 `consistent`（带着查询参数与 `GISTENTRY`）看它是否「可能匹配」：对内部项，回答的是「这个子树里是否可能有匹配」；对叶子项，是「这一项是否可能匹配」。可能就让它在搜索结果里（对于叶子，还要再看查询是否需要 recheck），否则跳过。`recheck` 为真表示索引的判定基于摘要，只能保证「可能」，最终还要回表按原始条件复验。若 opclass 提供了 `distance`，扫描还可以按距离从小到大返回（最近邻），这用的是另一条路径（优先队列 + 剪枝）。

## 边界与常见误解


- 以为 GiST 是一种具体的索引结构：它是框架，树里存什么、怎么合并、怎么选孩子都由 opclass 的 support 函数定义；核心只调它们。
- 以为内部项的键是精确值：不是，是摘要（例如最小包围盒），可能包含其实不满足条件的项 —— 所以 consistent 为真只是「可能」，要 recheck。
- 以为插入时只改叶子页：不止，父项的摘要也可能要扩张（union 之后与原来不同），必须写回。
- 以为下降过程一直持有排他锁：不是，先共享锁，只在需要改时升级，且升级后要验证 LSN 没变。
- 以为选孩子的依据是 penalty 的和：不是，按列逐列比较（列有优先级）。
- 以为 penalty 相同的子项会永远选第一个：不是，会在相同之间用随机决定，把相同键打散。
- 以为遇到并发分裂会出错：不会，页上的 `F_FOLLOW_RIGHT` 与 `rightlink` 让你右移，`nsn` 用来判断状态。
- 以为用户的 support 函数可以随便分配内存：核心会在调用后 reset 临时上下文；若写得好，这些函数应把结果分配在调用者给的内存里。
- 以为 GiST 只能做范围/相交查询：opclass 可以定义任意语义（含距离、包含、文本相似度等），只要给出相应的函数。
- 以为内层与叶层的比较函数不同：由同一个 support procedure 处理，用 `leaf` 标志区分。

## 关键取舍



- 源码事实：每一索引列 penalty 按定义顺序优先级逐列比较，而不是简单求和。这样允许 opclass 表达列优先次序；替代的加权和会使后列变化抵消更重要的前列代价，语义不再一致。
- 源码事实：相同 penalty 时使用伪随机选择是否保留当前候选。`gistchoose` 注释指出一直固定旧候选有利缓存局部性，但可能让相似键集中在分裂后的一侧、浪费另一页空间；完全均匀分流则牺牲局部性。
- 源码事实：页下降先共享锁，确定要更新时再换排他锁，并以 LSN 重验。相较从根到叶全程排他锁，这减少只读路径阻塞；代价是需要处理重试和并发拆分的 rightlink/NSN 交互。

- **摘要（可能假阳性）+ recheck**：结构通用、索引紧凑；代价是结果需要回表复核。
- **插入代价用 opclass 的 penalty、按列优先级**：语义由 opclass 定；代价是核心要逐列比较，且要处理列间优先级。
- **共享锁下降、需要时升级并验证 LSN**：减少排他锁的阻塞；代价是重试路径复杂。
- **`F_FOLLOW_RIGHT` 与 `rightlink`**：允许并发分裂时读者右移；代价是读路径与插入路径都要处理这种页。
- **随机打散相同的 penalty**：让子项分布更均衡；代价是选择不再是纯确定性的（调试/复现稍难）。
- **临时上下文里调用用户函数并 reset**：防止用户代码的内存累积；代价是用户函数不能把结果长期分配在临时上下文里。

- **摘要（可能假阳性）+ recheck**：结构通用、索引紧凑；代价是结果需要回表复核。
- **插入代价用 opclass 的 penalty、按列优先级**：语义由 opclass 定；代价是核心要逐列比较，且要处理列间优先级。
- **共享锁下降、需要时升级并验证 LSN**：减少排他锁的阻塞；代价是重试路径复杂。
- **`F_FOLLOW_RIGHT` 与 `rightlink`**：允许并发分裂时读者右移；代价是读路径与插入路径都要处理这种页。
- **随机打散相同的 penalty**：让子项分布更均衡；代价是选择不再是纯确定性的（调试/复现稍难）。
- **临时上下文里调用用户函数并 reset**：防止用户代码的内存累积；代价是用户函数不能把结果长期分配在临时上下文里。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/gist/gist.c` | `gistinsert` | 构建索引 tuple 并把插入交给树下降工作例程 |
| `src/backend/access/gist/gistproc.c` | `rt_box_union` | 生成两 box 的包围 union，作为几何摘要扩张基础 |
| `src/backend/access/gist/gistproc.c` | `box_penalty` | 计算 box 扩张面积代价，供几何 GiST 的选择逻辑使用 |

- `src/backend/access/gist/gist.c`：`gistinsert`、`gistdoinsert`、`gistchoose`、`gistgetadjusted`、`gistinserttuple`。
- `src/backend/access/gist/gistproc.c`：几何类型的 opclass 与 `rt_box_union`、`box_penalty` 等。
- `src/include/access/gist_private.h`：`GISTSTATE`、`GISTENTRY`、`GISTInsertStack`、`GISTPageOpaque` 与页标志。
- `src/backend/access/gist/gistscan.c`：扫描一侧的 `gistgettuple`、`gistgetbitmap` 与最近邻搜索。

- `src/backend/access/gist/gist.c`：`gistinsert`、`gistdoinsert`、`gistchoose`、`gistgetadjusted`、`gistinserttuple`。
- `src/backend/access/gist/gistproc.c`：几何类型的 opclass 与 `rt_box_union`、`box_penalty` 等。
- `src/include/access/gist_private.h`：`GISTSTATE`、`GISTInsertStack`、`GISTPageOpaque` 与页标志。
- `src/include/access/gist.h`：`GISTENTRY` 与 support 函数的调用约定。
- `src/backend/access/gist/gistscan.c`：扫描一侧的 `gistgettuple`、`gistgetbitmap` 与最近邻搜索。
- `src/backend/access/gist/gistutil.c`：页的初始化、`gistPageGetFreeSpace`、`gistcheckpage` 与元页相关辅助。

## 参考


- [PostgreSQL 文档：GiST 索引](https://www.postgresql.org/docs/current/gist.html) —— 说明 GiST 的可扩展索引框架与 opclass 支持函数。
- [PostgreSQL 官方源码：GiST 插入](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gist.c) —— 支撑插入下降、锁升级及父键更新流程。

- [PostgreSQL 官方文档：GiST 索引](https://www.postgresql.org/docs/current/gist.html)
- [PostgreSQL 官方文档：GiST 索引的扩展（support functions）](https://www.postgresql.org/docs/current/gist-extensibility.html)
- [PostgreSQL 源码：gist.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gist.c)
- [PostgreSQL 源码：gistproc.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gist/gistproc.c)

## 与主核 / AI 的关系


暂无直接对应。GiST 的“摘要键、代价引导、保守剪枝”可作为主核索引设计参照，但其 opclass 契约和并发树维护并非通用查询执行器。

GiST 是「算法骨架与语义分离」的典型：核心是一个不需要知道键含义的平衡树，键怎么合成摘要、怎么算代价，全由外部函数决定。这种设计带来两个后果：一是同一框架可以模拟许多索引（B 树、R 树、范围等），二是「摘要」必然引入假阳性（要 recheck），因为不同键可以概括成相同的摘要。对任何「把数据概括成摘要以加速查找」的系统，这两条都是基本的取舍。

