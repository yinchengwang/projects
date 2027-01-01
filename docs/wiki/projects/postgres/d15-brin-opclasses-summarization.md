---
project: postgres
feature: brin-opclasses-summarization
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/brin/brin_minmax_multi.c
    symbols: [AssertCheckRanges, AssertCheckExpandedRanges]
  - path: src/backend/access/brin/brin_bloom.c
    symbols: [bloom_init, bloom_add_value]
---

# BRIN 摘要算子类

<figure class="wiki-viz" data-viz="postgres-d15-brin-opclasses-summarization" data-kind="flow-chart" data-title="BRIN 摘要算子类：minmax-multi 与 Bloom"></figure>

## 一句话职责


BRIN 摘要算子类把范围内列值压缩为可快速判定的摘要，并在容量与过滤精度之间控制保守程度。

BRIN 的 minmax-multi 用一组互不相交的区间（及单点）记录一个页范围的值分布，缓冲满时按 opclass 的 distance 合并最近邻区间以维持有界大小；Bloom opclass 用一个按列参数生成位数组的 Bloom 过滤器记录范围里出现过的值，等值查询检查相应的位，任何一位为 0 即可排除整段。两者都只提供保守的候选过滤（无假阴性）。

## 先讲个场景


前面的 BRIN 页说明了一种索引结构：每 128 页一个范围，范围里存一条摘要。最朴素的摘要是 `minmax`：这一段的最小值和最大值。它对「按时间顺序写入」的数据很好用 —— 一段的时间区间很窄。但它有一个致命的弱点：**一个离群值就能毁掉整段**。设想 128 页里绝大部分值在 1 到 100 之间，只混进了一个 -1000000；那么这一段的区间就是 [-1000000, 100]，之后几乎任何查询都会命中这个区间，整段页都要读。数据里只要有几个这样的离群段，BRIN 的过滤就形同虚设。
`minmax-multi` 要解决这个问题：它不把这一段记成一个区间，而是记成**若干个互不相交的区间**（外加若干个孤立的值）。那个 -1000000 单独成为一个小点，主区间仍是 [1, 100]；查询的值只有落在某些区间里才把这一段当候选。区间个数有上限，当新的值让端点太多时，就把相邻最近的区间合并（所以精度是有界存储换来的，但绝不会丢值）。
另一条完全不同的路是 `minmax-bloom`（Bloom opclass）：如果索引的查询都是等值（`=`），那么「这一段有没有可能含有值 v」可以用一个 Bloom 过滤器回答 —— 一段一个位数组，值哈希到位上。查询时看这些位是不是全为 1：有一个是 0 就说明一定没有（排除），全是 1 则只是「可能有」（有假阳性，没有假阴性）。它不存值本身，所以摘要的大小与列的数据类型无关。
这一页讲这两种摘要 opclass：它们的内存结构（`Ranges` 与 `BloomFilter`）、加入值时的更新与压缩、序列化的形式、以及扫描时 `consistent` 如何只做排除。它们都遵守同一条底线：**不能漏**。

## 数据结构长什么样


### `Ranges`：minmax-multi 的内存形态

`Ranges`（`brin_minmax_multi.c` 内部）有四个计数：`nranges`（区间数）、`nsorted`（已按顺序排好的值数）、`nvalues`（端点值的总数）、`maxvalues`（这块缓冲最多装多少个端点值），再加一个 `values[]`（`Datum` 数组，按「区间下界、区间上界、单点…」某种次序存放）。每个区间的两端是两个值，每个单点只占一个值 —— 所以一个大小为 `maxvalues` 的缓冲最多能表示「`maxvalues` 个单点」或「`maxvalues / 2` 个区间」。`maxvalues` 由 opclass 的 `options` 参数（`values_per_range`）与数据类型的字节大小算出，务必让序列化后的端点数装得进一个索引项。

磁盘形态 `SerializedRanges` 是一个 varlena 字节串：开头是类型/计数（区间数、点数）、然后是各个端点的原始字节（按类型的 `typlen` 复制，对 byref 类型是 `datumCopy` 到目标，对 byval 类型直接写 Datum 的字节）。`brin_range_serialize` 与 `brin_range_deserialize` 负责这两个方向的转换。

### 压缩用的 `ExpandedRange`

压缩时要把 `Ranges` 临时展开成 `ExpandedRange` 数组（`fill_expanded_ranges`）：每个元素是一个区间，带 `left` 与 `right` 两个端点值、以及端点是否「可延展」的标记（一个由多少个原值合并而来的计数 `count`）。`sort_expanded_ranges` 按边界排序，`merge_overlapping_ranges` 合并重叠或紧邻的区间。然后 `build_distances` 用 opclass 提供的 `distance` 函数计算每对相邻区间之间「间隙」的距离；`reduce_expanded_ranges` 挑出距离最小的那些间隙合并掉，直到区间数回到容量之内。`store_expanded_ranges` 把结果写回 `Ranges`。断言函数 `AssertCheckRanges` 与 `AssertCheckExpandedRanges` 在调试构里检查数组有序、边界符合「下界 <= 上界」、区间互不重叠。

### `BloomFilter`：位数组

`BloomFilter` 是一个 varlena：前面有若干字段记录总位数 `m`、哈希数 `k`，随后是 `m / 8` 字节的位数组。它的大小完全由 `nvalues`（预计每个范围的不同值数）与 `false_positive_rate` 两个参数决定 —— 由标准的 Bloom 公式：`m = -n ln p / (ln 2)^2`、`k = (m/n) ln 2`（源码里按位与字节向上取整）。因为不存值本身，所以不论列是 `uuid` 还是 `text`，filter 都是一样的位数组。`bloom_init` 在首次插入非 NULL 值时「懒」地分配并清零。

假的位位置由两个 32 位哈希 `h1`、`h2` 派生：第 `i` 位 = `(h1 + i * h2) % m`，`i` 从 0 到 `k - 1`（源码里用一个固定种子的双哈希）。源哈希来自该列 opclass 的 `hash` procedure（把 Datum 变成 `uint32`）。这样只需两个哈希就能得到 k 个位。

### `BrinValues` 里的标志

两种摘要都放在通用的 `BrinValues` 里：`bv_values` 是每列值的数组；`bv_hasnulls` 表示这一段里出现过 NULL；`bv_allnulls` 表示全是 NULL；`bv_placeholder` 表示尚未汇总。对 Bloom 而言 `bv_values[0]` 是那个 `BloomFilter` 的 Datum；对 minmax-multi 而言 `bv_values` 是一个 `Datum` 指向 `SerializedRanges`。读摘要时先看这些标志，再决定是否要反序列化解码。

## 机制是什么



minmax-multi 将范围表示为多个互不重叠区间及单点值，离群值可独立记录，不必把整个 min/max 区间拉宽；达到容量时可合并相近区间，扩大局部覆盖但仍不漏掉原值。`AssertCheckRanges` 与 `AssertCheckExpandedRanges` 在断言构建中验证数组顺序、区间边界和不重叠约束。

Bloom 算子类为每范围维护 Bloom filter：原值先由类型 hash procedure 转成 uint32，再用两个种子哈希派生多个位位置；查询等值项检测所有相应位。Bloom 的阳性可能是假阳性，因此只支持保守候选过滤，不负责精确相等判定。两种摘要都不负责堆行可见性和最终 SQL 条件检查。

BRIN 摘要是「值的粗略集合」：它回答的是「这一段里可能有哪些值」，而不是「这一段的精确内容」。因此摘要的正确性标准只有一个方向 —— **必须包含所有真实值**，允许包含多余的值。minmax-multi 通过把值放进区间或点来做到「包含」；合并区间只会让它更大。Bloom 通过把每个值应有的位全置 1 来做到「包含」；查询时缺任何一位即可排除。两种摘要都是单调变宽的，不会因插入而变窄。

BRIN 摘要是「值的粗略集合」：它回答的是「这一段里可能有哪些值」，而不是「这一段的精确内容」。因此摘要的正确性标准只有一个方向 —— **必须包含所有真实值**，允许包含多余的值。minmax-multi 通过把值放进区间或点来做到「包含」；合并区间只会让它更大。Bloom 则通过把每个值对应的位全置 1 来做到「包含」；查询时缺任何一位即可排除。两种摘要都只朝「更宽」的方向变化，不会因插入而变窄。

理解这一点之后，它们的行为就不难推：为什么 minmax-multi 合并区间不会丢数据、为什么 Bloom 只会有假阳性、为什么 Bloom 不能用于范围条件、为什么两种摘要在「不知道」时都选择保留候选。

## 怎么实现的



1. minmax-multi 的内存态 `Ranges` 维护 `nranges/nsorted/nvalues/maxvalues` 与 `values[]`；磁盘 `SerializedRanges` 保存类型、区间/点计数和边界值。单点只占一个 Datum，一般区间占 min/max 两个边界。
2. 新值加入前先执行 `ensure_free_space_in_buffer`，必要时去重；仍满时将区间展开成 `ExpandedRange`，按边界排序合并重叠，再用 opclass distance procedure 计算相邻间隙，保留较大 gap、合并较近区间以压缩容量。
3. 写盘序列化前把边界值控制在目标容量内，并按数据类型长度和 byval/byref 规则复制；`AssertCheckRanges` 检查 Range 数组，`AssertCheckExpandedRanges` 检查扩展表示的边界顺序和非重叠性质。
4. Bloom 的 `bloom_init` 根据预计 distinct 数和 false-positive rate 计算 bit 数、字节数及哈希数，分配 varlena `BloomFilter` 并清零位图；超出单页预算的过滤器直接报错。
5. `bloom_add_value` 在首个非 NULL 值到来时初始化 filter，之后调用 opclass hash procedure 得到 uint32，再用两个固定种子的 hash 派生若干 bit；仅在某个位从 0 变 1 时标记摘要已更新。
6. 查询一致性函数对每个 equality scan key 重算 hash 和位集合，只要一个位为 0 即排除范围；全为 1 则保留候选范围，实际匹配仍需 heap recheck。多个同配置 filter 的 union 用逐字节 OR 合并。

实现上有两个值得注意的模式。一是「懒整理」：minmax-multi 在插入时只要缓冲有空间就简单地加入端点，只有在满了才做展开-排序-合并的整理；Bloom 的 filter 只在第一个非 NULL 值到来时才分配。二是「按代价裁剪」：minmax-multi 的合并优先级由 opclass 的距离函数决定，所以同一种端点数组在不同类型（整数、浮点、时间）上有不同的取舍。稠密数据里整数差小的区间容易先合并，稀疏数据里大的间隙会被保留 —— 这正是「让摘要尽量保留有信息量的边界」的思路。

实现上有两个值得注意的模式。一是「懒整理」：minmax-multi 在插入时只要缓冲有空间就简单地把端点并入，只有在满了才做展开、排序、合并的整理；Bloom 的过滤器只在第一个非 NULL 值到来时才分配并清零。二是「按代价裁剪」：minmax-multi 的合并优先级由 opclass 的距离函数决定，所以同一套端点数组在不同类型（整数、浮点、时间）上有不同的取舍 —— 距离小的间隙先合并，距离大的间隙尽量保留。这样摘要里留下的边界正是差别最明显的地方。

另外，之所以 minmax-multi 要做到「按区间排序、合并、留最大间隙」这般复杂，是因为它的存储是有上限的（`values_per_range` 个端点）：它必须在有限的端点数下，尽可能把「值分布中的空洞」表达出来。而 Bloom 走的是另一条路：不表达分布，只回答「有没有」—— 于是它不需要排序与合并，只要位数组足够长足以压住假阳性即可。两者的复杂之处各不相同：一个在几何/区间，一个在概率/位。

## 一次操作里数据怎么变


### 插入：给 minmax-multi 加一个值

opclass 的 `add_value` 收到一个值（Datum）与一个 `BrinValues`。它先把摘要反序列化成 `Ranges`（`brin_range_deserialize`），然后调用 `range_add_value`：先 `ensure_free_space_in_buffer` 确认缓冲有没有空间（其中包含对值去重与「值已在某区间里就不必再写」的快速路径），有空间就按位置把值并入 —— 值落在某区间内不做任何事；紧邻区间则把该区间放宽；落在两个区间之间则作为一个单点加入。若缓冲已满（`nvalues == maxvalues`），就执行压缩：`fill_expanded_ranges` → `sort_expanded_ranges` → `merge_overlapping_ranges` → `build_distances` → `reduce_expanded_ranges`（丢弃距离最小的间隙，把区间合并到容量内）→ `store_expanded_ranges`，之后再加值。最后 `brin_range_serialize` 写回摘要。返回值表示摘要是否有变化 —— 没有变化时 `brininsert` 不必写盘。

### 插入：给 Bloom 加一个值

`bloom_add_value` 先在 `bv_allnulls` 的情形下（第一次有非 NULL 值）初始化 filter：`bloom_init` 分配位数组并清零。然后调该列 opclass 的 `hash` procedure 得到 `h1`，再用固定的第二个种子得到 `h2`；对 `i = 0..k-1` 算出位位置，把位上为 0 的置 1。若至少有一个位从 0 变 1，说明摘要确实变了（返回 true）；若所有位本来都是 1，这次插入不改变摘要。

### 查询：minmax-multi 的 `consistent`

`minmax_multi_consistent` 拿到一列的查询条件（`StrategyNumber`，`<`、`<=`、`=`、`>=`、`>` 等）与摘要。它反序列化成 `Ranges`，然后对区间数组做判断：
- `=`：二分/线性查找该值是否落在某个区间（或等于某个单点）里。若不在任何区间里 → 这一段的这一列不可能有匹配 → 返回 false（排除）。
- `<`：若最左区间的下界都不小于查询值 → 所有区间都在查询值右侧 → 排除；否则候选。
- `>=`、`>`、`<=` 同理，看最右/最左的边界。
- 处理边界时注意区间端点的「开/闭」性质（`range_contains_value` 用 opclass 的比较函数判断）。
只要不能证明排除，就返回 true（可能匹配）。若 opclass 无法判断（例如缺少可用的比较函数），会回退到保守。

### 查询：Bloom 的 `consistent`

`bloom_consistent` 只处理等值键（`=` 或某些 opclass 的等值成员）。对每个等值查询键：`bloom_get_bits` 用查询键的值（经 opclass 的 `hash` procedure）算出 `k` 个位位置；若有一个位在 filter 中是 0 → 返回 false（排除这一段）；若 k 个位全为 1 → 该键「可能」，返回 true。如果摘要还是空的（`allnulls`）就按 NULL 语义判定。Bloom 不支持范围条件：遇到不等值操作符时不会排除（保持保守）。

### 合并：`union` 与反序列化

`union` 用于把两个摘要合成一个（汇总时合并两段、或合并 build 的结果）：minmax-multi 把两个 `Ranges` 的所有区间合并、排序、再按容量裁剪（同上那套 `ExpandedRange` 的路径）；Bloom 则把两个 filter 的位数组逐字节做 OR（要求两者的 `m` 与 `k` 相同 —— 它们由同一组参数与 `nvalues` 生成，尺寸一致）。

## 边界与常见误解


- 以为 minmax-multi 的区间不相交就代表「值一定只在这些区间里」：对**已收录的**值确实如此；但摘要只是「范围」不是「精确集合」，区间内可能根本没有那个值。
- 以为压缩（合并区间）会丢掉数据：不会，合并只是把两个区间放宽成一个大区间，被收录的端点值仍然被它包含。代价是过滤变弱。
- 以为 Bloom 会漏掉值：不会（在 filter 正确构建、未溢出前提下）；它只会假阳性，不会假阴性。
- 以为 Bloom 能用于范围查询（`<`、`>`）：不能，Bloom 只回答「某个值在不在集合里」，不能回答「有没有比 x 小的」。不等值条件下它不排除。
- 以为 Bloom 的 filter 超过一页可以截断使用：源码不截断，而是报错 —— 截断会让一些本该为 1 的位丢失，造成假阴性。
- 以为 Bloom 摘要越小越好：位数越少假阳性越高（候选越多），但更省空间；参数是「假阳率 ↔ 尺寸」的权衡。
- 以为 minmax-multi 的 distance 是某个固定的度量：距离由 opclass 的 distance procedure 给出（不同类型不同，如整数差、浮点差），它是合并优先级，不影响正确性。
- 以为 `AssertCheckRanges` 这些断言会改变行为：它们只在断言构建（`USE_ASSERT_CHECKING`）里验证数据结构的不变量，是调试用的。

## 关键取舍


- 源码事实：minmax-multi 用多个区间承受比单一 min/max 更高的摘要状态成本，以减少离群值扩大整个范围导致的误扫描；容量不足时按距离贪心合并近邻，牺牲区间间隙精度来保证有界存储。distance 只是 opclass 提供的度量，合并不改变摘要正确性。
- 源码事实：Bloom 存 hash 而非原始类型值，并用双哈希派生多位置，避免每个值存储完整类型数据及多次独立昂贵 hash；代价是哈希碰撞与 Bloom 假阳性带来额外候选扫描，不能当精确 membership 结果。
- 源码事实：Bloom filter 大小受单页容量检查约束，参数倾向在尺寸与目标假阳率间取舍；更低假阳率需要更多 bits，可能让索引 tuple 无法装入页。把超限 filter 静默截断会破坏无假阴性保证，因此采用错误而非有损截断。

- **minmax-minmax**：只存两个端点，最省；代价是一个离群值能把区间拉得很大。
- **minmax-multi 的区间数有上限**：抵抗离群值、过滤更准；代价是摘要更大、更新要做合并。
- **按距离合并而非按区间长度**：保留「信息量大的间隙」；代价是合并优先级依赖 opclass 的距离度量。
- **Bloom 不存值**：摘要大小与数据类型和值的大小无关；代价是只支持等值且有假阳性。
- **Bloom 的位数按参数算**：可调的空间/假阳性权衡；代价是参数选错（预计不同值数太少）会过早出现大量假阳性甚至超出大小。
- **尺寸超页直接报错**：保证正确性；代价是用户可能要降低 `values_per_range` 或失败率参数才能建得出来。

## 源码落点



| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/brin/brin_minmax_multi.c` | `AssertCheckRanges` | 在断言构建中校验内存摘要区间与单点数组的不变量 |
| `src/backend/access/brin/brin_minmax_multi.c` | `AssertCheckExpandedRanges` | 校验压缩/合并过程中展开区间的边界有效及相邻不重叠 |
| `src/backend/access/brin/brin_bloom.c` | `bloom_init` | 按 distinct 估计和目标假阳率创建并校验 filter 大小 |
| `src/backend/access/brin/brin_bloom.c` | `bloom_add_value` | hash 新值并把派生位写入范围 Bloom 摘要 |

- `src/backend/access/brin/brin_minmax_multi.c`：`range_add_value`、`ensure_free_space_in_buffer`、`compactify_ranges`、`reduce_expanded_ranges`、`build_distances`、`brin_range_serialize`、`brin_range_deserialize`、`AssertCheckRanges`、`AssertCheckExpandedRanges`、`brin_minmax_multi_consistent`、`brin_minmax_multi_union`、`brin_minmax_multi_distance_*`。
- `src/backend/access/brin/brin_bloom.c`：`bloom_init`、`bloom_add_value`、`bloom_consistent`、`bloom_union`。
- `src/include/access/brin_internal.h`：`BrinDesc`、`BrinValues`、`BrinOpcInfo` 等。

- `src/backend/access/brin/brin_minmax_multi.c`：`range_add_value`、`ensure_free_space_in_buffer`、`compactify_ranges`、`reduce_expanded_ranges`、`build_distances`、`brin_range_serialize`、`brin_range_deserialize`、`AssertCheckRanges`、`AssertCheckExpandedRanges`、`brin_minmax_multi_consistent`、`brin_minmax_multi_union`。
- `src/backend/access/brin/brin_bloom.c`：`bloom_init`、`bloom_add_value`、`bloom_consistent`、`bloom_union`。
- `src/include/access/brin_internal.h`：`BrinDesc`、`BrinValues`、`BrinOpcInfo` 的定义。

## 参考


- [PostgreSQL 文档：BRIN 索引与算子类](https://www.postgresql.org/docs/current/brin.html) —— 说明 BRIN 摘要由 opclass 定义，并用于范围级过滤。
- [PostgreSQL 官方源码：BRIN minmax-multi](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_minmax_multi.c) —— 支撑多区间表示、边界校验和压缩取舍。
- [PostgreSQL 官方源码：BRIN Bloom](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_bloom.c) —— 支撑哈希、位图初始化及 Bloom 摘要插入。

- [PostgreSQL 官方文档：BRIN 内置操作符类](https://www.postgresql.org/docs/current/brin-builtin-opclasses.html)
- [PostgreSQL 源码：brin_minmax_multi.c](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_minmax_multi.c)
- [PostgreSQL 源码：brin_bloom.c](https://github.com/postgres/postgres/blob/master/src/backend/access/brin/brin_bloom.c)

## 与主核 / AI 的关系


暂无直接对应。minmax-multi 与 Bloom 可作为主核摘要索引的设计样例，但必须保留无假阴性约束与最终精确过滤职责。

minmax-multi 与 Bloom 是「有损摘要」的两个经典实例：前者用多个区间保精度、满时按代价合并，后者用哈希位数组做集合包含的近似判断。它们体现的取舍 —— 摘要的存储上限如何决定过滤精度、合并策略如何影响误报、以及「只允许假阳性绝不允许假阴性」这条底线 —— 在近似检索（向量索引的量化/剪枝、布隆过滤去重）中同样存在。

