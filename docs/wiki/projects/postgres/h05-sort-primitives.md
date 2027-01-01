---
project: postgres
feature: sort-primitives
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/sort/sortsupport.c
    symbols: [PrepareSortSupportFromOrderingOp, FinishSortSupportFunction, comparison_shim]
  - path: src/backend/utils/sort/tuplesort.c
    symbols: [tuplesort_heap_insert, tuplesort_heap_delete_top]
---

# 排序基元

<figure class="wiki-viz" data-viz="postgres-h05-sort-primitives" data-kind="flow-chart" data-title="排序基元"></figure>

## 一句话职责


排序基元提供排序所需的比较器装配与堆维护操作，使上层排序只需按三值比较结果驱动数组排序或归并。

讲排序用的比较基元：SortSupport 的装配（原生 sort support 或 shim 包装旧比较函数）、ApplySortComparator 统一处理 NULL 与方向，以及 tuplesort 的堆上滤/下滤。

## 先讲个场景




排序一个字段，最终都要归到一件事：**比较两个值谁在前**。可是数据库里类型繁多（整数、字符串、日期、数值、数组、自定义类型…），每个类型有自己的比较规则；而且同一个类型还要支持升序与降序、NULL 排在前面还是后面、不同语言的排序规则（collation）。如果让每个排序算法（堆排序、快速排序、归并）都各自处理这些差异，代码会变得极其繁杂、也容易出错。

PostgreSQL 把这些差异收拢到一套「排序基元」里。`sortsupport.c` 负责把一个排序键装配成一个 `SortSupport` 对象：通过排序操作符（`<` 或 `>`）找到它的操作符族（opfamily）与比较类型，优先调用该类型安装的 **sort support 函数**来设置比较器；如果没有安装，就用一个 **shim** 把传统的 btree 比较函数（返回 int 的三值函数）包装成统一接口。方向（`ssup_reverse`）和 NULL 次序（`ssup_nulls_first`）不交给比较函数处理，而是由内联函数 `ApplySortComparator` 统一完成。最后，`tuplesort` 的堆操作（插入、删除堆顶）作为这套约定的使用者，只调 `COMPARETUP`，就能做到对任何类型、任何方向都正确。

本页讲的就是这些基元：SortSupport 的字段与装配、shim 包装、`ApplySortComparator` 的 NULL/方向处理，以及 tuplesort 的堆上滤/下滤。排序算法的主体（qsort、radix、归并）、操作符与操作符类的目录管理、collation 的实现细节不属于本页。

## 数据结构长什么样





### `SortSupport` 携带的全部上下文

`SortSupport` 就是一个指向 `SortSupportData` 的指针。`SortSupportData` 里有：`ssup_cxt`（分配比较器私有数据的内存上下文）、`ssup_collation`（排序规则 OID）与 `ssup_collate_is_c`（是否 C 排序规则）、`ssup_attno`（排序键列号）、`ssup_reverse`（是否 DESC）、`ssup_nulls_first`（NULL 是否在前）、`comparator`（比较函数指针）、`ssup_extra`（比较器私有数据）、`abbreviate`（是否启用缩写键）以及缩写键相关字段（`abbrev_converter`、`abbrev_abort`、`abbrev_full_comparator`、`ssup_abbrev_convert`）等。把这么多信息放在一个结构里，意味着「一次比较所需的全部上下文」随一个指针传递，排序代码不需要知道类型的具体比较逻辑。

### `SortShimExtra`：shim 的私有数据

使用 shim 时，`ssup_extra` 指向一个 `SortShimExtra`：里面有 `FunctionCallInfoData fcinfo`（可复用的函数调用信息）与 `FmgrInfo flinfo`（由 `fmgr_info_cxt` 预先填充的函数查找信息）等。有了它，每次比较只需把两个 `Datum` 写进 `fcinfo` 的参数槽、清 `isnull`、调 `FunctionCallInvoke`，而不必重复做函数查找与调用信息的初始化。若不是 shim 而是原生 sort support，比较函数通常直接访问 `ssup_extra` 指向的类型私有数据（例如 text 的缩写键编码表、数字类型的比较准备）。

### 堆：`memtuples` 的数组布局

tuplesort 的堆并不是单独的结构 —— 它就是把 `memtuples` 这个元组指针数组当作一个 1-based 的二叉堆：`memtupcount` 是元素数，堆顶是 `memtuples[1]`（`memtuples[0]` 空着不用）。限界排序与最终归并都复用这个数组：归并时它缩小为「每个输入磁带一个槽」（每个槽里存当前该磁带的元组），限界排序时它保存前 N 个候选元组。堆的比较走 `COMPARETUP`：`#define COMPARETUP(state, a, b) ((*(state)->comparetup) (a, b, state))`，最终的比较由变体的 `comparetup` 调 `ApplySortComparator` 完成。

### 缩写键的三个回调

`SortSupportData` 里与缩写键（abbreviated key）有关的是三个函数指针：`abbrev_converter`（把一个 Datum 转成缩写键：通常是一个 32 位整数）、`abbrev_full_comparator`（缩写键相等时退回的完整比较器）、以及 `abbrev_abort`（判断这次排序是否值得继续用缩写键 —— 若输入太相似导致大量缩写键相等，就放弃缩写键改用完整比较，避免反而变慢）。`ssup_abbrev_convert` 是 tuplesort 用的转换入口，`ssup_datum1`/`ssup_datum2` 缓存最近比较的两个值，用于跳过重复转换。并非所有类型都提供缩写键能力 —— 主要是字符串类型（text、bpchar、varchar 等）的 sort support 函数会安装它。可以理解为：缩写键是「比较器的缓存式加速层」，它不改变比较语义，只是让多数比较不必触及完整值。

### 一个比较器的实际样子

以 `text` 类型为例，它的 sort support 函数会安装一个比较器：先看两边的值长度或前缀是否不同，用 `memcmp`（在 C 排序规则下）或 collation 的比较函数比出结果；对于可用的场景，它还会安装 `abbrev_converter` 把字符串的前若干字节与长度编码成一个 32 位缩写键，并设 `abbrev_full_comparator` 为完整比较器。对于整数类型（`int4`），比较器非常简单：直接把两个 `Datum` 解成 int 相减即可。对没有原生 sort support 的类型（一些扩展或旧类型），`comparator` 就是 `comparison_shim`，它通过预建的 fcinfo 调用该类型的 `BTORDER_PROC`。

### 堆的下标运算

tuplesort 的堆用数组 `memtuples` 实现，元素下标从 1 开始。上滤（`tuplesort_heap_insert`）时，新元素放在 `memtuples[n]`，然后令 `i = n`，每次比较它与父节点 `i/2`：若它更小，就把父节点移到 `i` 处、`i` 减半，直到根或不再更小，最后把新元素放在 `i`。下滤（`tuplesort_heap_delete_top` / `tuplesort_heap_replace_top`）时，从堆顶开始，在左右子节点（`2i` 与 `2i+1`）中选较小的那个，若它比当前元素小就把它上移，直到叶节点或满足堆序。两个操作都是 O(log n)，比较全部经由 `COMPARETUP`（最终到 `ApplySortComparator`）。

## 机制是什么




`sortsupport.c` 把 btree opclass 的比较能力装配成 `SortSupport`：优先调用 opfamily 提供的 sort support 函数；若其没有安装比较器，则用 `comparison_shim` 把传统 btree comparator（返回 int 的三值函数）包装成统一的 `comparator(Datum, Datum, SortSupport)`。`SortSupport` 还携带 `ssup_reverse` 与 `ssup_nulls_first`，由内联的 `ApplySortComparator` 统一处理 NULL 次序与降序反转。

`tuplesort.c` 的堆操作是这一契约的消费者：`tuplesort_heap_insert` 通过 `COMPARETUP` 上滤插入，`tuplesort_heap_delete_top` 删除堆顶并下滤，二者共同维护“堆顶始终是当前最小项”的不变式，供限界排序与多路归并使用。它们不负责定义类型序、不处理 NULL 语义，也不实现具体排序算法的主体（数组排序走 `qsort_*`／radix，归并走堆加磁带）。

这套基元的关键设计是**分层**：最底层是各类型自己的比较函数（可能是返回 int 的旧式 btree comparator，也可能是现代 sort support 函数）；往上一层是 shim（把旧式函数适配到统一接口）；再往上是 `ApplySortComparator`（处理 NULL 次序与方向，给出统一的「负数/零/正数」）；最上层是消费者（tuplesort 的堆、qsort 变体、索引构建等）。每一层只做自己该做的事：类型比较函数不懂 NULL 与方向，`ApplySortComparator` 不懂具体类型，消费者不懂类型与 NULL。这样的分层让新增一个类型时只需关心「两个非 NULL 值怎么比」，也保证了升序/降序/NULLS FIRST/LAST 的组合对所有类型行为一致。

这套基元的关键设计是**分层**：最底层是各类型自己的比较函数（可能是返回 int 的旧式 btree comparator，也可能是现代 sort support 函数）；往上一层是 shim（把旧式函数适配到统一接口）；再往上是 `ApplySortComparator`（处理 NULL 次序与方向，给出统一的「负数/零/正数」）；最上层是消费者（tuplesort 的堆、qsort 变体、索引构建等）。每一层只做自己该做的事：类型比较函数不懂 NULL 与方向，`ApplySortComparator` 不懂具体类型，消费者不懂类型与 NULL。这样的分层让新增一个类型时只需关心「两个非 NULL 值怎么比」，也保证了升序/降序/NULLS FIRST/LAST 的组合对所有类型行为一致。

从「谁在生产、谁在消费」看这个约定会更清楚：生产者是 `sortsupport.c` 以及各类型的 sort support 函数，它们负责把 `SortSupport.comparator` 填好；消费者是一切的排序代码（tuplesort 的堆与 qsort 变体、索引构建、聚合去重等），它们只调用 `ApplySortComparator`（或把 `COMPARETUP` 这样封装好）。中间的接口就是「`Datum a, Datum b, SortSupport ssup` 返回 int」。

### 一套约定，多处复用

这套比较约定并不只被 tuplesort 使用：btree 索引的构建、聚合里的去重与分组、merge join 的键比较等，只要需要「按某个排序运算符比较两个值」的地方，都走同一条 SortSupport 装配路径。这让「某个类型在 ORDER BY 里怎么排」与「它在索引里怎么排」保持一致 —— 因为它们用的是同一个操作符族与同一套 sort support。

## 怎么实现的



1. `PrepareSortSupportFromOrderingOp` 用 `get_ordering_op_properties` 从排序操作符取 opfamily、opcintype 与比较类型；`COMPARE_GT` 时置 `ssup_reverse`，随后交给 `FinishSortSupportFunction`。
2. `FinishSortSupportFunction` 查 `BTSORTSUPPORT_PROC`；存在则调用该函数，由 opclass 自行安装 `comparator` 并可选用缩写键能力。若调用后 `comparator` 仍为空，则查 `BTORDER_PROC` 得到传统比较函数并走 shim。
3. `PrepareSortSupportComparisonShim` 在 `ssup_cxt` 上分配 `SortShimExtra`，用 `fmgr_info_cxt` 缓存函数查找信息，一次性初始化可复用 `fcinfo`（2 参数、指定 collation），把 `ssup_extra` 指向它并令 `comparator = comparison_shim`，避免每次比较重复建调用信息。
4. `comparison_shim` 每次比较只写入两个 Datum 参数、重置 `isnull`，随后 `FunctionCallInvoke` 调用旧式比较函数；若返回 NULL 则报错，否则把结果转成 int 返回。因此旧比较函数缺少 NULL 处理不影响使用——NULL 次序已在调用它之前由 `ApplySortComparator` 决定。
5. `ApplySortComparator` 按 `NULLS FIRST/LAST` 直接给出两个 NULL 组合的结果；两侧非 NULL 时才调用 `comparator`，并在非 DESC 列上反转符号，使上层得到统一的“负/零/正”语义。
6. `tuplesort_heap_insert` 在数组尾部放置新元组，沿父链上滤：只要 `COMPARETUP` 表明新项小于父项就下移父项，符合 Knuth 的上滤过程；函数断言数组还有空位，要求调用者事先确保容量。
7. `tuplesort_heap_delete_top` 递减元素数，若堆已空直接返回；否则把最后一个元组 `tuplesort_heap_replace_top` 到堆顶并下滤，选出较小的子节点上升，从而在 O(log n) 内恢复堆序。限界排序收尾时反复调用它把最大项逐个移到数组尾部，最终得到正向有序数组。

实现里的几个要点。**shim 的预建调用信息**：`PrepareSortSupportComparisonShim` 用 `fmgr_info_cxt` 在 `ssup_cxt` 里缓存函数查找结果，并在 `SortShimExtra` 里一次性初始化好 `fcinfo`（参数个数、collation），之后每次比较只写参数、调 `FunctionCallInvoke`，避免重复注册调用的开销。**符号反转**：反向排序时，直接对比较值取反即可，无需调用不同的排序函数或让比较器知道方向。**堆的容量约定**：`tuplesort_heap_insert` 假设数组还有空位（会有断言），由调用者（归并或限界排序逻辑）负责在插入前准备好空间。**缩写键**：对于字符串等类型，sort support 可以启用「缩写键」把长字符串压成一个可比较的短整数，比较时先比缩写键、相等时才比较完整值 —— 这属于原生 sort support 函数的高级能力，`ApplySortComparator` 仍按其返回的统一语义使用。

实现里的几个要点。**shim 的预建调用信息**：`PrepareSortSupportComparisonShim` 用 `fmgr_info_cxt` 在 `ssup_cxt` 里缓存函数查找结果，并在 `SortShimExtra` 里一次性初始化好 `fcinfo`（参数个数、collation），之后每次比较只写参数、调 `FunctionCallInvoke`，避免重复注册调用的开销。**符号反转**：反向排序时，直接对比较值取反即可，无需调用不同的排序函数或让比较器知道方向。**堆的容量约定**：`tuplesort_heap_insert` 假设数组还有空位（会有断言），由调用者（归并或限界排序逻辑）负责在插入前准备好空间。**缩写键**：对于字符串等类型，sort support 可以启用「缩写键」把长字符串压成一个可比较的短整数，比较时先比缩写键、相等时才比较完整值 —— 这属于原生 sort support 函数的高级能力，`ApplySortComparator` 仍按其返回的统一语义使用。

实现上还值得留意 `PrepareSortSupportFromIndexRel`：除了用排序操作符的入口，也可以用「某个 btree 索引的某一列」来准备 SortSupport（建索引时用）。另外，`ApplySortSupport` 是另一种「直接比较两个 Datum」的入口（不需要元组），供 datum 排序（`tuplesort_begin_datum`）等地方使用。这些入口最终都落到同一个 `comparator` 与同一套 `ApplySortComparator` 规则上，保证语义一致。

## 一次操作里数据怎么变




以 `ORDER BY name DESC NULLS FIRST` 的一次排序过程为例。

建立排序状态时，`tuplesort_begin_heap` 对每个排序键调用 `PrepareSortSupportFromOrderingOp`：它通过该列的排序操作符 OID 查出操作符族（opfamily）与比较类型（opcintype），根据操作符是 `>` 还是 `<` 决定 `ssup_reverse`（这里是 DESC，所以置 true），并根据排序键的 `nulls_first` 设置 `ssup_nulls_first`；然后 `FinishSortSupportFunction` 先查该操作符族是否提供 btree 的 sort support 过程 —— 对于 `text` 它有，就调用它，由 text 的实现安装自己的 `comparator`（还会设置缩写键能力）；对于没有安装 sort support 的类型，就退回到传统比较函数并用 `comparison_shim` 包装（此时 `ssup_extra` 指向预建好的 `SortShimExtra`）。

排序过程中，每一次比较两个元组（比如堆的操作里调 `COMPARETUP`）都通过变体的 `comparetup_heap` 逐列调用 `ApplySortComparator`。它先检查 NULL：若一方的列为 NULL，就直接根据 `ssup_nulls_first` 返回正或负，根本不会调用 `comparator`；若两侧都非 NULL，就调 `ssup->comparator` 得到原始比较结果；若该列是 DESC（`ssup_reverse`），就把结果符号反转，从而让「负数表示前者应排在前」的约定对整个排序算法都成立。若这一列返回非零，比较结束；返回零则比较下一列。这个结果被堆用来决定上滤还是下滤，被 qsort 用来决定交换。

在堆里：新元组到达时（限界排序未满 N 时也是插入），`tuplesort_heap_insert` 把它放到数组末尾，然后沿父链上滤，只要它比父节点「小」（按排序约定即应排在前面）就把父节点下移。要删除堆顶时 `tuplesort_heap_delete_top` 把数组最后一个元组换到堆顶并下滤，直到堆序恢复。限界排序最后反复 delete-top，把得到的最大项移出堆、放到数组尾部 —— 于是数组变成正向有序的结果。

多说一点关于**方向反转**的效果：若某一列是 DESC，`ApplySortComparator` 在调 comparator 得到原始结果后把符号取反，于是「原本 A > B 返回 +1」变成「-1」，即在上层看来 A 应排在 B 前面 —— 这样上层消费者（堆、qsort）完全不必知道某列是升序还是降序，它们只遵循「负数表示前者小、应在前」的统一约定。前几列的值为 NULL 时，比较在该列就结束（根据 nulls_first 返回正或负），不再看后面的列。

## 边界与常见误解




- **误解：比较函数必须自己处理 NULL。** 不需要。`ApplySortComparator` 在调用比较函数之前就把 NULL 的四种组合处理完了；比较函数只会收到两个非 NULL 的值。
- **误解：比较函数需要知道 DESC 与 NULLS FIRST。** 不需要。方向由 `ssup_reverse` 在 `ApplySortComparator` 里通过反转符号实现，NULL 次序由 `ssup_nulls_first` 决定。把这两件事集中在一处，可以避免每个类型的比较函数各自实现导致的不一致。
- **误解：所有类型都必须提供原生的 sort support 函数才能排序。** 不是。没有安装 sort support 的类型会退回到传统 btree 比较函数，由 `comparison_shim` 包装成统一的 `comparator` 接口；shim 复用预建的 `fcinfo`，不会每次比较都重建调用信息。
- **误解：堆排完就得到一个有序数组。** 堆只保证堆顶是最小项；要得到全序需要反复 delete-top（这正是堆排序与限界排序收尾做的事）。
- **边界**：本页只讲 SortSupport 的装配、统一比较入口以及 tuplesort 的堆操作。排序算法的主体（内存里的 qsort 变体、radix、归并）在 tuplesort 那一页；操作符与操作符族的目录管理、collation 的比较规则也另有其页。
- **误解：`ApplySortComparator` 与 `comparator` 是同一个东西。** 不是：前者是统一的入口（处理 NULL 与方向），后者是类型自己的函数（只比较两个非 NULL 的值）。调用者应当总用 `ApplySortComparator`，只有在明确已处理 NULL 时才直接调 comparator。

## 关键取舍


- **源码事实：**只有 opfamily 未安装 sort support comparator 时才退回到 shim 包装传统比较函数；shim 复用同一个 `fcinfo` 而不是每次构造。**架构推论：**以一层间接调用换取所有 opclass 都能参与排序，复用调用信息可降低每次比较的固定开销；若要求所有类型都必须提供原生 sortsupport，就得改造大量既有 opclass。
- **源码事实：**`ApplySortComparator` 在调用 comparator 前处理 NULL 与 reverse，注释明确指出 reverse 由它负责。**架构推论：**把方向与 NULL 次序集中到一处，避免每个比较函数重复实现；若下推到各 opclass，任何遗漏都会造成排序方向错误且难以统一排查。
- **源码事实：**堆操作以索引运算实现上滤/下滤，注释标注对应 Knuth 5.2.3 过程；限界排序依靠反复 delete-top 把堆转成有序数组。**架构推论：**堆路径只保留 M 个候选元组即可维持前 K 结果，内存随 K 而非输入规模增长；改用全量排序则内存与输入规模成正比。

- **源码事实：**只有 opfamily 未安装 sort support comparator 时才退回到 shim 包装传统比较函数；shim 复用同一个 `fcinfo` 而不是每次构造。**架构推论：**以一层间接调用换取所有 opclass 都能参与排序，复用调用信息降低了每次比较的固定开销；若要求所有类型都必须提供原生 sortsupport，就要改造大量既有 opclass。
- **源码事实：**`ApplySortComparator` 在调用 comparator 前处理 NULL 与 reverse。**架构推论：**把方向与 NULL 次序集中到一处，避免每个比较函数重复实现；若下推到各 opclass，任何遗漏都会造成排序方向错误且难以统一排查。
- **源码事实：**堆操作以索引运算实现上滤/下滤。**架构推论：**限界排序只保留 M 个候选元组即可维持前 K 结果，内存随 K 而非输入规模增长；改用全量排序则内存与输入规模成正比。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/sort/sortsupport.c` | `PrepareSortSupportFromOrderingOp` | 由排序操作符解析 opfamily 并设置 reverse 与比较器。 |
| `src/backend/utils/sort/sortsupport.c` | `FinishSortSupportFunction` | 优先使用 opclass sortsupport，缺失时退回传统比较函数。 |
| `src/backend/utils/sort/sortsupport.c` | `comparison_shim` | 复用 fcinfo 调用旧式比较函数并转换为 int 结果。 |
| `src/backend/utils/sort/tuplesort.c` | `tuplesort_heap_insert` | 上滤插入新元组并维持堆顶最小不变式。 |
| `src/backend/utils/sort/tuplesort.c` | `tuplesort_heap_delete_top` | 移除堆顶并下滤恢复堆序，支撑限界排序与归并。 |

- `src/backend/utils/sort/sortsupport.c`：`PrepareSortSupportFromOrderingOp`、`PrepareSortSupportFromIndexRel`、`FinishSortSupportFunction`、`PrepareSortSupportComparisonShim`、`comparison_shim`、`ApplySortSupport`。
- `src/include/utils/sortsupport.h`：`SortSupportData`、`ApplySortComparator`（内联函数）。
- `src/backend/utils/sort/tuplesort.c`：`tuplesort_heap_insert`、`tuplesort_heap_delete_top`、`tuplesort_heap_replace_top`、`tuplesort_heap_siftup` 与 `COMPARETUP` 宏。
- `src/backend/utils/sort/tuplesortvariants.c`：`comparetup_heap` 等变体比较函数。

## 参考


- [PostgreSQL 文档：操作符类与排序支持](https://www.postgresql.org/docs/current/indexes-opclass.html) —— 说明 opclass 中排序相关支持函数的角色。
- [PostgreSQL 官方源码：排序支持装配](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/sortsupport.c) —— 对照 sortsupport 查找与 shim 回退路径。

- [PostgreSQL 源码：sortsupport.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/sortsupport.c)
- [PostgreSQL 源码：sortsupport.h](https://github.com/postgres/postgres/blob/master/src/include/utils/sortsupport.h)
- [PostgreSQL 源码：tuplesort.c](https://github.com/postgres/postgres/blob/master/src/backend/utils/sort/tuplesort.c)

## 与主核 / AI 的关系


暂无直接对应。可借鉴“统一三值比较契约 + 方向/NULL 集中处理”的做法；主核实现时需自行定义类型序与比较器回退策略。

「把类型相关的比较与类型无关的排序逻辑分开」是数据库排序的关键抽象。SortSupport 的装配（原生或 shim）让所有操作符类都能参与排序，`ApplySortComparator` 把方向与 NULL 语义集中到一处，堆操作则只依赖「比大小」这一约定。对自研内核的启发是：定义排序接口时，把比较函数约定为「只比两个非 NULL 值、返回三值」，其余（空值、方向、排序规则）交给统一的包装层处理 —— 这样新增数据类型与新增排序场的成本都最小。

