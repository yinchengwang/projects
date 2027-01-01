---
project: postgres
feature: toast-storage-and-compression
page_type: feature
schema_version: 2
refs:
  - path: src/backend/access/heap/heaptoast.c
    symbols: [heap_toast_insert_or_update, heap_toast_delete]
  - path: src/backend/access/common/toast_internals.c
    symbols: [toast_save_datum, toast_compress_datum]
  - path: src/backend/access/common/detoast.c
    symbols: [detoast_attr, detoast_attr_slice]
  - path: src/backend/access/table/toast_helper.c
    symbols: [toast_tuple_try_compression]
  - path: src/backend/access/common/toast_compression.c
    symbols: [pglz_compress_datum]
---

# TOAST 外置与压缩

<figure class="wiki-viz" data-viz="postgres-c08-toast-storage-and-compression" data-kind="flow-chart" data-title="TOAST：大字段的压缩、外置与按需取回"></figure>

## 一句话职责


TOAST 将过大的变长属性压缩或移到关联 toast relation 中分块存放，并在读取时按需重组完整值或所需切片。

`heap_toast_insert_or_update` 决定一行的各列要压缩还是外置，并通过 `toast_save_datum` 把值分片写入 TOAST 表、在主表行里留下外部指针；`detoast_attr` 与 `detoast_attr_slice` 负责按指针取回（全部或一段）。

## 先讲个场景

数据库的一页只有 8KB 左右，而一个字段可以存下非常长的文本或字节串 —— 这些数据显然放不进主表的一页里。可是对写查询的人来说，一列就是「一个值」，读一行就能拿到它，不必关心它是不是真的躺在那一页上。
PostgreSQL 的 TOAST 机制就是做这件事的：在把一行写进主表之前，先看整行会不会太大；如果会，就按每一列的存储策略，把大的变长值**压缩**（压小一些）或者**挪到一张附属表**（TOAST 表）里，主表行里只留一个短短的「外部指针」，上面写着这个值在附属表里的编号、原长、存了多大、用的哪种压缩。读的时候反过来：拿到这个指针就知道去哪张表、按哪个编号把分片取回来、要不要解压，然后透明地交回一个正常的值。
这套机制同时承担着压缩的职责：即使某种数据没有大到必须挪走，只要它的列策略允许，也可以在行内压缩，省下页空间。而它也有代价：拿到一个外部值要访问另一张表、可能要读很多页；所以读取接口提供了「只取其中一段」的切片版本，让 `substr` 或按字节取一部分的巨大字段不必把整个值都读出来。
这一页讲：各列的存储策略、外部指针的结构、TOAST 表如何按块存储、插入与更新时的四轮处理顺序、压缩的收益判断、外置与取回的流程、切片读取、以及旧值何时删除。它不展开普通元组的布局编码（上一页），也不涉及 TOAST 表自己的索引内部结构。

## 数据结构长什么样

### 四种存储策略与压缩方式

每一列有两个属性决定 TOAST 怎么对待它。`attstorage` 是策略：`TYPSTORAGE_PLAIN` 不允许压缩也不允许外置；`TYPSTORAGE_EXTENDED` 允许压缩也允许外置；`TYPSTORAGE_EXTERNAL` 只允许外置、不允许压缩；`TYPSTORAGE_MAIN` 优先压缩，只有压缩后仍放不下才外置。另一个是压缩方法（`attcompression`），值可以是 `pglz` 或 `lz4`，未指定时使用会话的 `default_toast_compression`。普通定长类型（整数、时间戳等）通常是 PLAIN；文本、字节串的默认策略是 EXTENDED；`bytea` 一类有时默认 EXTERNAL（已经压缩的数据再压没有意义）。

### TOAST 表的形状

每张有变长列的表都带一个附属表，它的 OID 记在主关系的目录项里（`reltoastrelid`）。TOAST 表有自己的主索引，结构上是三列：`chunk_id`（外部指针里的值编号）、`chunk_seq`（分片序号，从 0 开始）、`chunk_data`（数据分片）。每片数据的最大长度是 `TOAST_MAX_CHUNK_SIZE`（约 2KB），确保一片能放进一个普通页而且不会大到被再次 TOAST。一个很大的值因此对应 TOAST 表里的连续若干行，按 `(chunk_id, chunk_seq)` 聚合就是它。

### 外部指针（外置值的 varlena 形式）

一个被外置的值在主表行里只占一个小结构，它是一个带特定标志的变长头，指向一个 `varatt_external`：`va_rawsize`（未压缩时的长度）、`va_extsize`（存在 TOAST 表里、可能已压缩的长度）、`va_valueid`（值编号，也是 TOAST 表里的 `chunk_id`）、`va_toastrelid`（TOAST 表）、以及压缩方法标识。压缩方式被编码在这个结构的高位里。主表行里它被写作一个「外部」的变长值，因此行头的 `HEAP_HASEXTERNAL` 位被置上，解构时不会去读它的数据区，而只是把它当作一个指针 —— 要实际内容时必须先 detoast。

### 值在内存里的几种形态

一个 varlena 除了普通的 4 字节头形式，还有几种变体：**短头**（1 字节，很短的值）；**外置**（上面那种指针，数据在 TOAST 表）；**行内压缩**（头里带压缩标志，内容是压缩过的字节，解压后才是值）；**间接**（`varatt_indirect`，指向内存中另一处的 varlena，多用于「不做拷贝」地共享，比如某些缓存或元组形成场景）；以及**展开的**（expanded object，某些类型如 `numeric`、`jsonb` 有自己更适合操作的内存表示，与扁平格式之间可来回转换）。`detoast_attr` 要把这些形态都处理成「普通可用的值」。

### `ToastTupleContext`

插入/更新时 TOAST 的工作上下文。它包含：待处理的值数组 `ttc_values` 与空值数组 `ttc_isnull`；旧元组的对应数组 `ttc_oldvalues` 与 `ttc_oldisnull`（更新时才有）；每列的信息数组 `ttc_attr`（类型是 `ToastAttrInfo`，记该列是否可压、旧的外部值是什么、当前的大小等）；被处理的关系；属性个数；以及一组状态标志 `ttc_flags`（如是否有空值、是否有改动、是否用到了外部值）。上下文的初始化 `toast_tuple_init` 会把每列的存储策略、压缩方式与旧值状态都登记好。

## 机制是什么



heap tuple 必须留在目标页可容纳的尺寸内。`heap_toast_insert_or_update` 根据列的 `attstorage` 策略和 `toast_tuple_target` 先尝试压缩，再把适合外置的 varlena 存到 toast relation；主 heap tuple 保留指向 toast table、value ID、原始尺寸和存储尺寸/压缩标记的 external pointer。toast relation 以 value ID、chunk sequence 和 chunk data 保存分片，相关索引支持按 value 定位。

`detoast_attr` 识别 on-disk external、inline compressed、short header、indirect 与 expanded 表示并返回可用 varlena；`detoast_attr_slice` 对普通外置值可只取请求区间，对压缩值则按压缩方法决定取足够前缀还是全部分片。UPDATE/DELETE 时旧 external value 只有在不再被新 tuple 复用后才清除；这里不负责普通 tuple 页布局、descriptor 编码或 VM 可见性位维护。

TOAST 的总体思路是「把大值变成引用」，与文件系统的间接块、或某些语言里的大对象引用是同一类做法。但它多了一个维度：不只是挪走，还可以先压缩，而且不同的列对「优先压缩还是优先挪走」的偏好不同（策略），于是插入时的处理被组织成按优先级排序的几轮循环。另一个要点是它对上层完全透明：主表里那个值仍然是该类型的 varlena，只是带着外置或压缩的标志；读的路径看到标志再去取。

TOAST 的总体思路是「把大值变成引用」，与文件系统的间接块、或某些语言里的大对象引用是同一类做法。但它多了一个维度：不只是挪走，还可以先压缩，而且不同的列对「优先压缩还是优先挪走」的偏好不同（策略），于是插入时的处理被组织成按优先级排序的几轮循环。另一个要点是它对上层完全透明：主表里那个值仍然是该类型的 varlena，只是带着外置或压缩的标志；读的路径看到标志再去取。

为什么按列而不是按整行来决策？因为同一行里既可能有几字节的整数，也可能有几百 KB 的文档；只有变长列才可能被压缩或外置，而且每列的数据量差异很大。按列处理允许「只把最大的那一列挪走」而不是整行另存，这对常见的「很多小列 + 一个大列」的表尤其划算。另外，外置针对的是「值」，与行版本无关：同一行被更新多次，只要大字段没变，新旧版本可以继续引用同一个外部值。

## 怎么实现的



1. heap 插入/更新准备阶段调用 `heap_toast_insert_or_update`，将候选新旧 tuple 用 TupleDesc 解构成 Datum/null 数组，并初始化 `ToastTupleContext` 与每列大小、storage/compression 及旧 external 引用状态。输入 tuple 不被原地改写；若无属性需变化直接返回原 tuple，否则重建临时 tuple。
2. 计算带 null bitmap/header 的 tuple target 数据长度后，第一轮选最大候选列：EXTENDED 可以尝试 inline 压缩，EXTERNAL 不参与压缩；单个值压后仍超过 target 时可立即外置。第二轮将仍 inline 的 EXTENDED/EXTERNAL 外置；第三轮才尝试压缩 MAIN；最后只有仍超过 MAIN 目标时才外置 MAIN，尽量保留 MAIN 值在行内。
3. `toast_tuple_try_compression` 调用 `toast_compress_datum`，成功时替换 Datum、记录临时内存归属及新大小；失败则标记该列不可压缩，避免后续重复尝试。压缩方法由列 compression 属性或 `default_toast_compression` 选择 PGLZ/LZ4；PGLZ 路径先按策略输入范围拒绝不合适值，再分配上界缓冲并调用 `pglz_compress`。
4. `toast_compress_datum` 不因压缩器报告成功就一律保留结果，还比较实际压缩尺寸是否超过最小节省量，以免 header/alignment padding 抵消压缩。满足条件时在 compressed varlena 元数据记原始尺寸与 compression ID，否则释放压缩副本并报告不可压缩。
5. `toast_save_datum` 打开 toast relation 与索引，准备 external size/raw size/value ID 和 compression ID；需要保留旧 value ID 时先确认来自同一 toast relation，否则生成新 ID。它按 toast chunk 最大尺寸拆分数据，每块插入 toast heap 并更新 ready 索引，最后返回引用该值的 on-disk pointer。
6. `detoast_attr` 对 on-disk pointer 取回全部分片，若其内容压缩则再解压；inline compressed 直接解压，short varlena 扩成常规 header。`detoast_attr_slice` 校验 offset/length 溢出：未压缩外置值直接只取对应 slice；PGLZ 压缩 slice 可根据解压前缀推算足够 compressed bytes，LZ4 当前路径需获取完整压缩内容；解压后复制所需区间。
7. UPDATE 清理 `ToastTupleContext` 时删除被新 tuple 替换的旧 external values；DELETE 将旧 tuple 解构并对 on-disk external pointer 定位 chunk 后逐条 heap delete，speculative 删除则走 abort speculative。TOAST relation 与索引锁保持到事务结束，以便与直接 reindex 操作协调。

实现上有两点值得记。第一，处理过程中「临时分配」的追踪：压缩后的值、外置后放在值数组里的指针都是本次过程中新分配的 Datum，与调用者传入的原始值混在同一个数组里。清理时需要知道哪些该释放，这由每列的属性信息里的标志来区分，避免误释放调用者的内存或漏掉自己的分配。

第二，一切以「重新计算当前长度」为循环条件：每一轮都调用 `heap_compute_data_size` 重新算，而不是靠加减估算。这是因为短头、对齐、压缩后的头部等都会影响长度，估算容易与真实编码不一致。重算虽然多一次遍历，但保证了循环一定在真实放得下时停下来。

实现上有两点值得记。第一，处理过程中「临时分配」的追踪：压缩后的值、外置后放在值数组里的指针都是本次过程中新分配的 Datum，与调用者传入的原始值混在同一个数组里。清理时需要知道哪些该释放，这由每列的属性信息里的标志来区分，避免误释放调用者的内存或漏掉自己的分配。

第二，一切以「重新计算当前长度」为循环条件：每一轮都调用 `heap_compute_data_size` 重新算，而不是靠加减估算。这是因为短头、对齐、压缩后的头部等都会影响长度，估算容易与真实编码不一致。重算虽然多一次遍历，但保证了循环一定在真实放得下时停下来。

还有一点是触发时机：TOAST 的处理发生在行写进堆页之前（插入与更新路径的入口处），而不是页面写入时临时决定。这样主表行里存下来的已经是带外部指针的短行；而 TOAST 表自己的行是另外插入的，并带自己的隔离级别事务号 —— 它们的可见性与主表行大致同步，因为都是同一事务写的。

## 一次操作里数据怎么变

### 插入/更新：heap_toast_insert_or_update

调用者把候选的新行（以及更新时的旧行）交给它。它先断言这是普通表或物化视图（TOAST 表自己绝不能被 TOAST），然后 `heap_deform_tuple` 把新旧行解构成值数组与空值数组。初始化 `ToastTupleContext`：登记每列的存储策略、压缩方式、旧值。注意输入行不会被原地改动。

先算出这一行的长度上限：`toast_tuple_target`（关系选项，默认 2KB）减去行头与可能存在的空值位图所占的长度，得到数据区最多允许多少。然后是一个「直到放得下」的多轮循环。

**第一轮**：当数据区仍超过上限时，用 `toast_tuple_find_biggest_attribute(&ttc, true, false)` 找当前最大的、属于 EXTENDED（可压）或 EXTERNAL（不压）的列。若它是 EXTENDED，就 `toast_tuple_try_compression` 尝试行内压缩；若是 EXTERNAL，就把它标记为不可压（以后各轮不再对它考虑压缩）。如果这一列在压缩之后**单独**仍然超过上限，而且这张表有 TOAST 表，就立刻外置它 —— 注释解释这是为了「一个大字段加几个小字段」的常见情况，避免为这个不可能行内放下的值徒劳地压缩其他列。

**第二轮**：若仍超，找目前仍行内、策略是 EXTENDED 或 EXTERNAL 的最大列，`toast_tuple_externalize` 把它搬走。没有 TOAST 表就跳过。

**第三轮**：对 MAIN 列尝试压缩（较大的先压）。

**第四轮**：把目标上限放宽到 `TOAST_TUPLE_TARGET_MAIN`（比默认目标大），若仍超才把 MAIN 列外置 —— 让「希望留在行内」的列尽可能留在主表。

每轮循环的条件都是重新 `heap_compute_data_size` 算出的当前数据区长度是否超过上限。处理完如果 `TOAST_NEEDS_CHANGE` 标志被置上（确实动了某些列），则重建一个新元组：算新的头部长度（行头加可能的新位图并对齐）、数据区长度、总长；分配、拷贝旧行的行头并修正属性数与 `t_hoff`；再用 `heap_fill_tuple` 把改过的值数组填回去。返回新元组；没有改动则直接返回输入的那个。

### 压缩：toast_tuple_try_compression 与 toast_compress_datum

`toast_tuple_try_compression(&ttc, attno)` 调 `toast_compress_datum(value, cmethod)`。压缩方法来自列属性或默认设置。PGLZ 路径先检查输入长度是否值得尝试，再分配一个足够大的上界缓冲、调用 `pglz_compress`；LZ4 路径同理。压缩器报告成功后，函数并不直接接受结果：它还要比较压缩成果是否真的带来「最小节省量」—— 压缩后的值会多一个头，还可能有对齐填充，若净省的空间不够，就释放压缩副本并报告「不可压缩」。这个结论被记进该列的 `ToastAttrInfo`（`TOASTCOL_INCOMPRESSIBLE`），同一行后续轮次不会再试；成功时则把值数组里的 Datum 换成新的压缩 varlena，并记下这是临时分配的内存，清理时释放。

### 外置：toast_save_datum

`toast_tuple_externalize` 对某一列调 `toast_save_datum`。它打开 TOAST 表与它的索引，准备一个值编号（若这一列的值没变、旧的外部值来自同一个 TOAST 表，则可复用旧编号，这样新旧两个行版本共享同一份数据；否则生成一个新的编号）；准备包含原始长度与压缩方式的信息。然后把数据（可能是压缩后的）从某个位置开始按 `TOAST_MAX_CHUNK_SIZE` 切成片，一片一片地插入 TOAST 表 —— 每片的 `chunk_id` 是值编号、`chunk_seq` 是序号 —— 并同步更新索引里的条目。写完返回主表行里要放的那个外部指针 varlena。值数组相应的元素被换成它。

### 清理：旧的外部值

处理完后 `toast_tuple_cleanup` 遍历各列：被替换掉的旧外部值（旧的 Datum 是外置指针，而新的不再是同一个值编号），如果它们不再被新行的某一列引用，就调用 `toast_delete_datum` 把它的分片全删掉；临时分配的值也在这里释放。`heap_toast_delete` 用于整行删除：它把旧行解构成值数组，对每个是外部指针的列做同样的事（区分普通删除与 speculative 删除的接口）。

### 取回：detoast_attr 与 detoast_attr_slice

`detoast_attr(varlena)` 拿到一个可能只是「指针」的值，返回一个完整的、普通的、可直接访问的 varlena。它按指针里的标志分支：外置的值调 `toast_fetch_datum` —— 按值编号用索引取出所有分片，按序号拼起来；如果外部指针标着压缩，再解压。行内压缩的直接解压。短头的扩展为常规头。间接的解引用。已经是展开对象的按其表示返回或展平。`detoast_attr_slice(varlena, sliceoffset, slicelength, ...)` 是切片版：传偏移与长度，只取那一段。它先检查偏移与长度的溢出；如果值是未压缩的外置值，只从 TOAST 表里取覆盖这个区间的那几个分片（通过 `toast_fetch_datum_slice`）；如果值是压缩的（无论是外置还是行内），PGLZ 可以根据「解压到所需位置需要多少前缀」来估算需要取多少压缩字节，LZ4 目前的做法是取出全部压缩内容再解压，然后切出所请求的区间。

### 读取的另一个注意

解构（上一页的 `heap_deform_tuple`）遇到外置值只给出一个指针，不会自动取回内容。只有真正需要值的代码（类型输入函数、`substr`、比较、输出函数等）才调 `detoast_attr`，所以只选择而不查看大字段的查询不会付出取回它的代价。

## 边界与常见误解

- 以为 TOAST 只是把值搬到别的表：不够，它还按四档策略决定何时压缩、何时外置，以及处理的先后顺序。
- 以为阈值是页大小：不是。目标是 `toast_tuple_target`（默认约 2KB），远小于一页，给页留出放多行的余地。
- 以为 EXTENDED 只是「压缩」：它既能压缩也能外置；EXTERNAL 只能外置不能压缩；MAIN 先压后搬且搬时放宽阈值。
- 以为压缩总会做：不会。压后净省不足就放弃并标记该列不可压；EXTERNAL 与 PLAIN 列从不参与行内压缩。
- 以为一个字段外置后存成一行：不是。它按约 2KB 切成多行，每行一片，由 `(chunk_id, chunk_seq)` 标识。
- 以为 TOAST 表也会被 TOAST：不会，它被排除在外，否则会无限递归。
- 以为外部值的编号一定新建：更新时若这一列的值没变，可复用旧编号（需来自同一 TOAST 表），新旧版本共享同一份数据。
- 以为更新时旧的外部值一定被删：只有新行不再引用它时才删；删除整行时才删掉它全部的外部值。
- 以为 detoast 返回的内存与原来那个指针相同：不是，取回与解压会分配新的内存，返回的是当前上下文的拷贝。
- 以为切片读取对任何压缩格式都能只取部分：不是。未压缩的外置值可以只取所需分片，PGLZ 可行，而 LZ4 目前需要取回全部压缩内容再解压。
- 以为读取一行就会顺便取回所有大字段：不会。解构只给指针，真正用到值时才会取回。
- 以为 PLAIN 的大值也能外置：不能。它既不压缩也不外置，若行因此放不下会插入失败。

## 关键取舍


- 源码事实：压缩与外置顺序区分 EXTENDED、EXTERNAL、MAIN；MAIN 仅在前面策略仍无法满足目标时才外置。架构推论：优先保持 MAIN 列行内可快速读取，代价是个别 tuple 可能要更激进处理其他列；若所有列一视同仁外置，行更小但常见值访问会增加 TOAST I/O。
- 源码事实：PGLZ/LZ4 压缩成功后仍有严格净尺寸复核，压缩结果不足以抵消头部及对齐开销就释放。架构推论：避免把无收益压缩标记带入读取路径；若只相信压缩器返回值，会增加存储尺寸或解压成本而没有空间收益。
- 源码事实：TOAST 值用序列号分块，完整读取重建全部 chunk，而 slice 读取可只取所需范围；压缩 PGLZ slice可按所需前缀估算数据量，LZ4 当前实现取全体压缩内容。架构推论：未压缩值和可前缀解压格式获得较低随机读取 I/O，复杂压缩格式以较简单安全的全量获取作为代价；为任意位置随机切片设计独立块压缩会增加元数据与 chunk 管理复杂度。
- 源码事实：TOAST 删除从旧 tuple 的 external pointer 找到 value ID，并删关联 chunk；更新路径通过旧 external 标记判断是否需要清理。架构推论：引用随 heap 版本/事务生命周期协调，避免新版本仍引用时过早删除；若新旧版本无共享判定就直接删，会破坏仍需该 toast 值的 tuple。

- **压缩/外置的优先级按列策略**：EXTENDED 先压再搬、MAIN 尽量不搬；代价是某些行在放下之前要经过几轮处理。
- **阈值远小于页大小**：给一页留出放多行的余地（也让 HOT 更新有空间）；代价是更多值被外置，读它们要访问 TOAST 表。
- **分片存（约 2KB 一片）**：任意大的值都能存，切片读取只需取部分片；代价是取回整个值要按索引扫出多行并拼接。
- **压缩要求净收益**：避免「压了反而没省」；代价是多一次长度比较，并要维护不可压的标记。
- **可复用旧的值编号**：更新时未变的大字段不重复写；代价是要判断新旧值是否同一外部值、是否同一 TOAST 表。
- **透明但对读取有代价**：调用者不用关心，但要记住取回要显式 detoast，且可能触发 I/O。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/access/heap/heaptoast.c` | `heap_toast_insert_or_update` | 按存储策略压缩/外置变长列，并在需要变化时重建候选 heap tuple。 |
| `src/backend/access/heap/heaptoast.c` | `heap_toast_delete` | 解构旧 heap tuple 并为其 external 字段启动 toast 值回收。 |
| `src/backend/access/common/toast_internals.c` | `toast_save_datum` | 生成或复用 value ID、把 payload 切块写入 toast heap/index 并构造 external pointer。 |
| `src/backend/access/common/toast_internals.c` | `toast_compress_datum` | 按指定/default compression method 压缩，并过滤实际节省不足的结果。 |
| `src/backend/access/common/detoast.c` | `detoast_attr` | 将 external、compressed、short、indirect 或 expanded 表示展开成调用方可用值。 |
| `src/backend/access/common/detoast.c` | `detoast_attr_slice` | 对 external/compressed 值按请求区间恢复数据，避免未压缩外置值全量读取。 |
| `src/backend/access/table/toast_helper.c` | `toast_tuple_try_compression` | 管理单列压缩成功后的替换、内存释放标记和失败后的跳过标志。 |
| `src/backend/access/common/toast_compression.c` | `pglz_compress_datum` | 应用 PGLZ 输入尺寸范围和压缩策略，将结果编码成 compressed varlena。 |

- `src/backend/access/heap/heaptoast.c`：`heap_toast_insert_or_update` 与 `heap_toast_delete` 的入口。
- `src/include/access/toast_helper.h`：`ToastTupleContext` 与 `ToastAttrInfo` 的定义及辅助函数声明。
- `src/backend/access/common/detoast.c`：`detoast_attr`、`detoast_attr_slice`、`toast_fetch_datum`、`toast_fetch_datum_slice`。
- `src/backend/access/common/toast_compression.c`：压缩方法的注册与切换。

## 与主核 / AI 的关系


主核存在独立对象存储与模态数据管理，但没有 PostgreSQL varlena 外置、toast chunk relation 或 PGLZ/LZ4 tuple 压缩的直接对应。可借鉴“主记录保留外部 payload 引用、按需取片”的思路；不应把 TOAST 当作主核 blob/向量对象存储实现。

TOAST 展示了「透明的大对象存储」在数据库里的完整形态：外置表示（指针）、按内容分片（chunk）、按需取回与解压、引用计数式的删除判断（有没有版本还在用）、以及性能优化（切片、未变值复用编号）。其中值得借鉴的模式是：把一个「对用户是一个值」的东西，在内部变成「可能有多处表示、需要时再组装」的对象。

## 参考


- [PostgreSQL 文档：TOAST](https://www.postgresql.org/docs/current/storage-toast.html) —— 说明大字段压缩与外置存储、指针和切片访问。
- [PostgreSQL 官方源码：heap TOAST 流程](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heaptoast.c) —— 支撑 tuple 尺寸处理与压缩/外置的分阶段策略。

- [PostgreSQL 官方文档：TOAST](https://www.postgresql.org/docs/current/storage-toast.html)
- [PostgreSQL 源码：heaptoast.c](https://github.com/postgres/postgres/blob/master/src/backend/access/heap/heaptoast.c)
- [PostgreSQL 源码：detoast.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/detoast.c)
- [PostgreSQL 源码：toast_internals.c](https://github.com/postgres/postgres/blob/master/src/backend/access/common/toast_internals.c)

