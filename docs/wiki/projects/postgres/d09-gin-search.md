---
project: postgres
feature: gin-search
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/gin/ginget.c
    symbols: [gingetbitmap]
---

# GIN 搜索

<figure class="wiki-viz" data-viz="postgres-d09-gin-search" data-kind="flow-chart" data-title="GIN 搜索：查询键、TID 流的三值组合与位图结果"></figure>

## 一句话职责


GIN 搜索将查询键组合匹配到倒排项集合，并把候选 heap TID 以 bitmap 形式交给执行器。

`gingetbitmap` 是 GIN 的扫描入口：先用 `ginNewScanKey` 把查询变成若干 `GinScanKey`（每个谓词含若干 `GinScanEntry` 和一个 consistent 函数），再 `scanPendingInsert` 扫 pending list、`startScan` 与 `scanGetItem` 在主索引上对每个条目的 TID 流求满足谓词的 TID，最后把精确 TID 或 lossy 页加入 `TIDBitmap` 并返回。

## 先讲个场景



用 GIN 做一个「包含」查询时，比如一张表有一列是标签数组，要查包含标签 1 和 2 的行，SQL 大概写 `tags @> ARRAY[1, 2]`，并在这个列上建了 GIN 索引。执行器把这个条件交给 GIN：GIN 把它翻译成「查键 1 与查键 2，取它们的交集」。它先去索引里分别找到键 1 与键 2 对应的 TID 列表，然后求交集，得到一组堆行位置。执行器再拿这些位置去堆表里读行、判可见性、检查原始条件。
麻烦的地方有几个。第一，GIN 不能像 B 树那样「一项一项地返回」：一个条件可能被表示成多个键的组合（有的键是「与」，有的是「或」，甚至有否定），要得到满足组合的那个 TID，需要对几个按 TID 排序的流做集合运算 —— 这不是「给我下一个 TID」那样简单的游标接口能表达的。所以 GIN 的索引访问方法只实现了位图接口：一次把候选 TID 都放进一个位图。第二，结果可能不是精确的：对某些 opclass 的某些条件，索引只能告诉「这一块页里可能有一行满足」，不知道该行的偏移 —— 这样的结果以「lossy 页」的形式加入位图，堆扫描时要把整页读进来逐行检查。第三，索引里除了主结构还有 pending list（上一节），查询也得查它；而且先查哪个有讲究。
这一页讲 GIN 的搜索：查询条件如何被翻译成扫描键与组合函数、每个键如何对应一个按 TID 排序的流、如何在这些流上求满足谓词的 TID、pending list 与主索引的先后、以及结果如何进入位图（含 lossy 与 recheck）。

## 数据结构长什么样



### 三层：扫描、谓词、条目

最外层 `GinScanOpaque`（挂在 `scan->opaque` 上）：本次扫描的全部状态，里面有 `scanKeys[]`（每个查询谓词一个 `GinScanKey`）、用于 pending list 扫描的临时状态（`pendScanEntry`、已见到的 TID 等），以及一些标志（`isVoidRes` 表示查询不可满足）。中层 `GinScanKeyData`：一个谓词。它有 `scanEntry[]`（这个谓词涉及的各键）与 `nentries`、`nuserentries`（真正来自用户查询的那部分条目数，其它是内部合成的）；`requiredEntries` 与 `additionalEntries` 两组（consistent 函数要求「至少一个 required 条目被满足，此谓词才可能成立」，additional 是那些为了判定而需要但其自身不足以满足谓词的条目）；`entryRes[]`（每个条目当前的三值结果）；`boolConsistentFn` 与 `triConsistentFn`（二值与三值的组合函数，由 opclass 提供）；`consistentFmgrInfo` 等函数的调用信息；`query`与 `queryValues`、`queryCategories`、`extra_data`（opclass 的 consistent 函数需要的查询参数）；`strategy`、`searchMode`、`attnum`（哪个列）、`excludeOnly` 等。最内层 `GinScanEntryData`：一条要查的键。它有键值（`queryKey`）、类别（`GIN_CAT_NORM_KEY` 普通键、`GIN_CAT_NULL_KEY`、`GIN_CAT_EMPTY_QUERY` 等特殊条目）、比较函数与操作符类的信息、当前的迭代状态（是否还在读 pending、`buffer`、`reduceMe`、`predictNumber` 等）、`match` 相关字段（用于把 pending 里匹配的 TID 作为它的附加来源）。

### 三值逻辑

`GinTernaryValue` 有三个值：`GIN_TRUE`、`GIN_FALSE`、`GIN_MAYBE`。`entryRes` 数组里每个条目对当前 TID 的状态是三值的：条目是「这个键对应的 TID 流」中的一个位置，对于某个 TID，该条目可能确定「这个 TID 含有这个键」（真）、确定「不含」（假），或目前还无法确定（可能需要再往后读）。consistent 函数以条目状态为输入，返回这个谓词是否成立的三值结果。用三元而不是布尔的原因就在于 `MAYBE` 的存在：当条目的流是稀疏的（比如还没读到那个 TID 就可能被跳过），对某个具体 TID 无法立刻断定「不包含」，得通过推进迭代来确认。`requiredEntries` / `additionalEntries` 的划分与三值配合，使 `keyGetItem` 能在「先假定不满足、不断推进直到能确定」的循环中尽快结束。

### 条目里的「匹配状态」与迭代位置

`GinScanEntryData` 里除了键值与类别，还有迭代所需的东西：`buffer`（当前读的页）、`offset`（页内位置）、`curItem`（当前流里的 TID）、`predictNumber`（这个条目大约会给出多少 TID，用于规划先推进哪个）、`reduceMe`（这个条目已经不影响判定，可以跳过读取）、`isFinished`（这个条目的流已耗尽）。对于从 pending list 匹配到的 TID，条目还会带一个临时的匹配集合（`match` 相关字段）：来源既不在 entry tree 也不在 posting tree，而是前面扫 pending 时记下来的。所有这些字段只属于一次 `amgetbitmap` 调用中的某个条目；条目之间不共享。

### 位图（`TIDBitmap`）里的两种条目

GIN 的结果最终写进执行器提供的 `TIDBitmap`。它在概念上装的是「若干 TID」与「若干整页（lossy）」。对精确的 TID，`tbm_add_tuples(tbm, &tid, 1, recheck)` 把位加入；若带着 recheck 标记，这个位同时标上「需要重检」。对 lossy 的结果，`tbm_add_page(tbm, blkno)` 把整页标为「有候选」。之后位图堆扫描据「精确位」「lossy 页」两种条目分别处理：对精确位直接调可见性判断与重检，对 lossy 页则要读整页、对每一行检查（因为不知道是哪几行）。

### 特殊条目

除了普通键，`GinScanEntry` 还可能是具有特殊类别（`GinNullCategory`）的条目：`GIN_CAT_NORM_KEY`（查具体某个键值）、`GIN_CAT_EMPTY_QUERY`（表示「空查询」这一特殊值，如空数组；用于「必须有键存在」这类语义）、以及 NULL 相关的类别（`GIN_CAT_NULL_KEY` 等等，取决于 opclass 的 NULL 处理）。这些条目在迭代时不需要读 posting：它们的「TID 流」是整个堆表的 TID 全集（或某种简单集合），由 `entryGetItem` 中的特殊分支处理。

## 机制是什么



GIN 查询把 operator class 产生的查询键映射到 entry tree，按查询语义组合各键对应的 posting TID；必要时返回 recheck 标志，表示索引匹配是候选而非 heap 行最终满足条件的证明。`gingetbitmap` 是 bitmap AM 扫描接口，最终将精确 TID 或 lossy page 加入 `TIDBitmap`。

GIN 不提供逐 tuple 的 `amgettuple` 路径，因为查询可能重复访问同一 TID，且 entry/posting 组合与 pending list 需要集合式处理。搜索必须先读 pending list，再读主索引：清理可能把条目从 pending list 移到主结构，若顺序相反可能在两次读取之间漏项。heap 可见性与 lossy 条件的最终复核由执行器/table-AM 完成。

GIN 把「查什么」和「结果怎么表达」分开了：查询条件由 opclass 翻译成一组键与一个组合规则，而结果永远是「候选堆行位置」的集合（位图）。原因在于「同时含 a 与 b」这种查询本质上是集合运算 —— 各键的 TID 列表求交；结果不是某个键按顺序遍历的自然产物，也没有「下一个」这个概念。用位图来装结果，既可以去重（多条路径得到同一 TID 没有关系），也可以带上「整页可能」这种粗粒度的结果。索引的职责到候选为止，剩下的是堆表的事。

GIN 把「查什么」和「结果怎么表达」分开了：查询条件由 opclass 翻译成一组键与一个组合规则，而结果永远是「候选堆行位置」的集合（位图）。原因在于「同时含 a 与 b」这种查询本质上是集合运算 —— 各键的 TID 列表求交；结果不是某个键按顺序遍历的自然产物，也没有「下一个」这个概念。用位图来装结果，既可以去重（多条路径得到同一 TID 没有关系），也可以带上「整页可能」这种粗粒度的结果。索引的职责到候选为止，剩下的是堆表的事。

与 B 树的扫描对比：B 树的扫描是「沿一个有序流走」，每次调用给出下一个 TID；GIN 的查询是「对若干个有序流做集合运算，要的是最后的结果集合」。所以前者适合逐项接口（`amgettuple`），后者只能一次算完整个集合。

## 怎么实现的



1. `gingetbitmap` 取得 `GinScanOpaque`，清理旧的 scan key 状态并调用 `ginNewScanKey`，将查询表达式转换为 GIN 搜索键及必要的组合树；不可满足的空查询直接返回 0。
2. 先调用 `scanPendingInsert` 遍历 pending list，并把符合查询的 TID 加入 bitmap。若并发 cleanup 同时将同一条目移入主索引，之后可能再次访问到同一 TID，但 bitmap 重复置位安全。
3. 随后 `startScan` 初始化主索引搜索，按键约束遍历 entry/posting 结构，通过 `scanGetItem` 逐步求得满足查询组合条件的候选 TID。
4. 每个结果带有 `recheck` 信息：精确结果以 tuple TID 加入 bitmap；如果索引结构只能确定某 heap page 上存在候选，则以 lossy page 形式加入，并要求 heap 阶段重检。
5. 统计返回候选数并结束。`TIDBitmap` 合并不同查询键带来的 TID，重复位不会重复产生 heap tuple；executor 再按 snapshot 与原始 qual 做可见性/条件检查。

关于 pending list 扫描与主索引扫描如何衔接：扫描 pending 时，各条目会把匹配到的 TID 收集起来（在内存中的 `match` 字段里）；等开始主索引扫描时，条目迭代（`entryGetItem`）会同时产出「来自 pending 的匹配」与「来自主索引 posting 的 TID」两种来源，把它们按 TID 顺序合并。这保证了「同一个条目既考虑主索引又考虑 pending」的语义与先扫 pending 的顺序。

另外，GIN 的扫描里有一些性能上的细节：每个条目可以预「估计」它贡献的 TID 数量（`predictNumber` 之类的字段），以此决定在求交时先从哪个条目开始推进；也有些条目可以被标成「不再影响判定」（`reduceMe`）从而跳过读取。这些优化不改变语义，只是让按最少代价找到下一个满足项的循环更快。

再说明几个实现上的细节。第一，`scanGetItem` 每次被调用时带着一个 `advancePast`（上次返回的 TID），它要找的是比它更大的下一个满足项。这说明整个求值是按 TID 递增地推进的：任何一个条目都有「当前 TID」，要推进的总是那些还没到候选值的条目，直到所有条目都对齐到同一块/同一偏移附近，再判断。第二，`matchPartialInPendingList` 对 pending 页的处理是「部分匹配」：一页的记录里可能只有一部分键与本条目有关，它把这些键的 TID 取出并记下。第三，当某个键的 posting 以 posting tree 形式存储时，读取是沿着这棵树的叶页链顺序进行的（`scanPostingTree`），一页一页往前，不必每次重新从根找 —— 因为 TID 也是递增的。

另外，GIN 的扫描里有一些性能上的细节：每个条目可以预「估计」它贡献的 TID 数量（`predictNumber` 之类的字段），以此决定在求交时先从哪个条目开始推进；也有些条目可以被标成「不再影响判定」（`reduceMe`）从而跳过读取。这些优化不改变语义，只是让按最少代价找到下一个满足项的循环更快。

## 一次操作里数据怎么变



### 开始：构造键

`gingetbitmap(scan, tbm)` 先 `ginFreeScanKeys(so)`（清理上一次残留的键状态）再 `ginNewScanKey(scan)`：对每个扫描键调用索引的 `extractQuery`（由 opclass 提供），把查询表达式变成一组「查询键」（比如数组 `@> ARRAY[1,2]` 变成键 1、键 2），并给出这些键的组合方式（一个 `consistent` 函数）与是否需要 recheck 的标志。为每个键创建一个 `GinScanEntry`：保存键值、类别（NULL 或普通）、该列的 `attnum`。对每个谓词创建一个 `GinScanKey`，把它的条目分成 required 与 additional 两组。如果 opclass 说这个查询根本不可能满足（例如对一个空数组的 `@>`），就设置 `isVoidRes` 并直接返回 0。

### 先扫 pending list

`scanPendingInsert(scan, tbm, &ntids)`：按页锁协议逐页遍历 pending list（从上一次记账的 head 到 tail）。对页里的每条记录（一个键 + 一个 TID）：把键和每个 scan key 的条目比较（`matchPartialInPendingList` 会对一页里的记录按条目做匹配），若这个键正是某条目要查的，就把该 TID 记进该条目的「已匹配」临时集合（在内存里）。每处理一段（或一页）之后，对每个谓词用这些匹配结果去求 consistent，满足则把这个 TID 加入 `TIDBitmap` 并计数。注意源码注释解释了顺序：必须**先**扫 pending 再扫主索引。因为如果反过来，一个并发的清理（把 pending 的条目搬进主索引）可能恰好在我们扫完主索引之后、扫 pending 之前发生 —— 这样那个条目就既不在我们扫过的主索引里、也不在我们正要扫的 pending 里，会被漏掉；而按 pending→主索引的顺序，最坏是一个条目被访问两次（先 pending 后主索引），位图重复设置一位是安全的。

### 主索引：迭代与组合

`scanPendingInsert` 之后 `startScan(scan)`：对每个条目，在 entry tree 中找到它的键（或处理特殊条目），建立它的迭代器（可能要定位到 posting list 或 posting tree，读其第一块）。然后：

```
iptr = 最小 TID
loop:
    if not scanGetItem(scan, iptr, &iptr, &recheck): break
    if iptr 是 lossy page: tbm_add_page(tbm, blkno)
    else: tbm_add_tuples(tbm, &iptr, 1, recheck)
    ntids++
```

`scanGetItem(scan, advancePast, &iptr, &recheck)` 是核心：从 `advancePast` 之后的第一个 TID 开始，找下一个满足所有谓词的。它的实现是在各条目的 TID 流上做归并（merge）：每个条目提供一个「当前的 TID」（`entryGetItem` 让一个条目前进到下一个 TID），然后对每个谓词，把当前各条目的 `entryRes`（这个 TID 是否在该条目的流里：真、假，还是不确定）交给 `triConsistentFn`。若所有谓词都为真而确定，就返回这个 TID；若有「假」的谓词，则这个 TID 不满足，需要推进（可能是让那些「没有命中」的条目前进，或者把该 TID 提高到下一个可能匹配的位置）。若只有「不确定」（MAYBE），就要多读一些（比如条目跳到下一个 TID，看看是不是越过当前候选）来判断。`keyGetItem` 是一个谓词的「取下一个满足它的 TID」：它维护这个谓词当前的候选 TID，用 consistent 判断；不满足则前进，满足则返回；三值得到 MAYBE 时同样要循环（这个循环有对条目「匹配状态」的更新）。

（实际实现里 `scanGetItem` 与 `keyGetItem` 的结构是围绕「一个当前 TID 在所有条目上的状态」反复求值、推进最落后的流，直到所有谓词都确定满足；若任一谓词确定不满足就提高候选。`recheck` 输出表示这个 TID 的匹配不是确定的，上层要把原始条件再验一遍。）

### 单个条目怎么取下一个 TID

`entryGetItem(ginstate, entry, advancePast)`：返回条目流中大于 `advancePast` 的下一个 TID。数据来源有三种：
- **posting list**：页内的压缩列表（按 TID 差值或变长整数编码），从中解码出下一个 TID。
- **posting tree**：另外一棵树，按 TID 排；`scanPostingTree` 按顺序读它的叶子页；一页读完就沿着页链或树结构前进。
- **特殊条目**：如 `GIN_CAT_EMPTY_QUERY`（空查询）与 NULL 类；这类条目代表「所有 TID」的集合（或某种简单规则），不需要真的从 posting 里读。
- **pending 匹配**：如果在此前扫 pending 时这个条目匹配到了 TID（`entry->match` 保存了几条最近的匹配），则也要把这些 TID 并入它的流 —— 因为它们还没进主索引。`matchPartialInPendingList` 正是用于从 pending 页中筛出匹配某个条目的 TID。

返回的 TID 可能被 `reduceMe` 之类的优化提前推进（如果这个条目已经对判定不起作用，可以把它标记为「可跳过」）。

## 边界与常见误解



- 以为 GIN 能逐行返回匹配的行：不能。它只实现位图接口；结果是一批候选 TID。
- 以为结果都精确到行：不一定。有些结果以「整页都可能」的 lossy 页形式给出，需要回表逐行重检。
- 以为 GIN 返回的行一定满足查询条件：不一定。`recheck` 标记表示索引的匹配只是候选，必须回表重验原始条件。
- 以为 GIN 会判断 MVCC 可见性：不会。它只给 TID，可见性由位图堆扫描读行后判断。
- 以为先扫主索引再扫 pending 也一样：不一样。那样在并发清理时可能漏项；正确顺序是先 pending 后主索引。
- 以为同一个 TID 被重复加入位图会出错：不会。位图是集合，重复设置同一位是幂等的 —— 这也正是 GIN 不能做逐行游标的原因之一。
- 以为 pending list 是按 key 排好的：不是，它是按插入顺序的线性列表；扫描时要逐条比对。
- 以为 `GIN_MAYBE` 是一个错误或异常：不是，是三值逻辑中的「还不能确定」，需要推进迭代来消解。
- 以为条目的 TID 流只有一个来源：不止。主索引的 posting（list 或 tree）与 pending 中的匹配都要合并进来。
- 以为`excludeOnly` 谓词本身能独立找到结果：不能。它不能枚举所有匹配，只能用来过滤其它谓词给出的 TID。
- 以为 GIN 索引能单独处理所有条件：有些 opclass 的某些操作符需要 recheck；一般规划器也会把索引作为「过滤候选」与原始条件配合使用。

## 关键取舍


- **源码事实：**实现按 pending list 后主索引的顺序扫描，允许相同 TID 被重复加入 bitmap；注释明确反序可能漏掉并发 cleanup 转移的项。**架构推论：**接受重复集合操作换取无遗漏的并发一致性；若先扫主索引后扫 pending，清理若恰在中间移动条目就会使该项既不在已扫主结构、也不在后扫 pending list。
- **源码事实：**GIN 扫描只提供 bitmap 输出；结果可标记 recheck，bitmap 还允许使用整页 lossy 表示。**架构推论：**集合式结果便于合并多键 posting list 并控制内存，但牺牲直接按索引序逐项返回的接口；若要求精确逐 TID 与顺序游标，复杂的键交集和 pending list 处理成本将落在 AM 上。
- **源码事实：**扫描返回的是候选 TID/页面而不是 heap tuple，最终由上层访问 heap。**架构推论：**索引逻辑与 MVCC 可见性相互解耦，允许 bitmap 扫描联合多个索引；代价是 heap 读取和 recheck 不能省略。

- **只提供位图接口，没有逐项接口**：集合运算和 pending 重复访问的语义都适合位图；代价是上层必须走位图堆扫描那套（不能像 B 树那样直接得到有序输出）。
- **候选 + recheck / lossy 页**：索引可以更紧凑、更多条件能用；代价是堆扫描要多一些重检工作。
- **先 pending 后主索引**：并发清理下不漏项；代价是同一 TID 可能被访问两次。
- **三值逻辑与 required/additional 分组**：用较少的读取确定谓词成立与否；代价是状态机器复杂。
- **条目的流可以来自 posting list、posting tree、pending 匹配与特殊条目**：统一成「按 TID 上升」的流即可组合；代价是每种来源的实现各有细节。
- **结果必需经过 TIDBitmap**：去重、支持多个 GIN 索引一起用；代价是内存取决于候选数量（可能溢出为 lossy）。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/gin/ginget.c` | `gingetbitmap` | 初始化查询键，按 pending-first 顺序扫描，并写入精确或 lossy TIDBitmap。 |

- `src/backend/access/gin/ginget.c`：`gingetbitmap`、`ginNewScanKey`、`scanPendingInsert`、`startScan`、`scanGetItem`、`keyGetItem`、`entryGetItem`、`scanPostingTree`、`matchPartialInPendingList`。
- `src/include/access/gin_private.h`：`GinScanOpaqueData`、`GinScanKeyData`、`GinScanEntryData`、`GinTernaryValue` 与相关宏。
- `src/backend/access/gin/ginutil.c` 与 `ginentrypage.c`：entry tree 的查找（`ginFindLeafPage` 等）。
- `src/backend/access/gin/ginscan.c`：扫描键与条目的初始化（`ginNewScanKey` 的具体实现位置）。

- `src/backend/access/gin/ginget.c`：`gingetbitmap`、`ginNewScanKey`、`scanPendingInsert`、`startScan`、`scanGetItem`、`keyGetItem`、`entryGetItem`、`scanPostingTree`、`matchPartialInPendingList`。
- `src/include/access/gin_private.h`：`GinScanOpaqueData`、`GinScanKeyData`、`GinScanEntryData`、`GinTernaryValue` 与相关宏。
- `src/backend/access/gin/ginscan.c`：`ginNewScanKey` 与扫描键/条目的初始化。
- `src/backend/access/gin/ginentrypage.c`：`ginFindLeafPage` 等 entry tree 的页查找。

## 参考



- [PostgreSQL 文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html) —— 介绍 GIN 倒排搜索、查询一致性与 recheck 语义。
- [PostgreSQL 官方源码：GIN bitmap 搜索](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginget.c) —— 对照 pending list 优先扫描与 TIDBitmap 输出。

- [PostgreSQL 官方文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html)
- [PostgreSQL 源码：ginget.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginget.c)
- [PostgreSQL 源码：gin_private.h](https://github.com/postgres/postgres/blob/master/src/include/access/gin_private.h)
- [PostgreSQL 源码：ginscan.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginscan.c)

- [PostgreSQL 官方文档：GIN 索引](https://www.postgresql.org/docs/current/gin.html)
- [PostgreSQL 源码：ginget.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginget.c)
- [PostgreSQL 源码：gin_private.h](https://github.com/postgres/postgres/blob/master/src/include/access/gin_private.h)
- [PostgreSQL 源码：ginscan.c](https://github.com/postgres/postgres/blob/master/src/backend/access/gin/ginscan.c)

## 与主核 / AI 的关系


暂无直接对应。可借鉴 bitmap 将多个候选集合合并后再访问 heap 的执行接口；主核需自行定义 lossy 结果的重检与快照可见性协议。

GIN 的搜索是「把查询变成对多个有序流的集合运算」：因为要的是交集而不是某个流的顺序遍历，最终用位图而不是逐行游标来表达结果。这个设计里两个可迁移的点是：其一，把「结果可能不精确」当成一等公民（lossy、recheck），让索引可以做更便宜的事而把精确检查留给上层；其二，面对并发搬迁（pending → 主索引）时，选一个「允许重复访问但不允许漏」的顺序 —— 用幂等来换取不必加更多锁。

