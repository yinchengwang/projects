---
project: vald
feature: search-into-buffer-stack
title: 寻址搬到调用方缓冲：NGT 搜索的 64 格快路与堆回退
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [stackSearchResultCap, vald_ngt_search_float, searchInto, searchSlow, toSearchResultsInto, SearchValidatedInto, LinearSearchValidatedInto, Search, SearchValidated, LinearSearch]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [coreFastPath, searchResPool, getSearchResBuf, putSearchResBuf, searchWithCore, linearSearchWithCore, SearchValidated, LinearSearchValidated]
  - path: internal/core/algorithm/ngt/ngt_test.go
    symbols: [TestNGT_SearchValidated_And_LinearSearchValidated, TestNGT_SearchLargeRequestedSizeUsesSearchSlow]
  - path: internal/core/algorithm/ngt/ngt_search_bench_test.go
    symbols: [BenchmarkSearch, BenchmarkLinearSearchAndValidated]
---
# 寻址搬到调用方缓冲：NGT 搜索的 64 格快路与堆回退

## 先讲个场景

短查询要返回编号、距离和单项错误。每次另开结果数组，等上层用完再回收，转换结果的临时存储就反复分配并初始化。`searchInto` 接收调用方 `dst`，容量足够便复用并写入。请求额度、实际返回和可写容量是三个独立的数。C 内部先收进临时结果，调用方有多余内存不等于它不必分配。外层的结果池只收有限容量，缓存的是转换后的 Go 切片。

一条短查询要逐项问清：哪个数组用来计算，哪个数组用来输出，哪个可以在此轮用完后交给下一次搜索。这些区间并不重合。判断复用前要先知道本次返回的范围，而不是把旧底层数组的每个格位都当作结果。等上层用完这份范围，再由约定的人清理和回收；检查失败路径时也须这样问。这样才能分清省掉了哪个阶段的内存工作。

## 一句话职责

`searchInto` 统一处理已通过维度检查的图检索或线性检索，把 CAPI 的数值与错误转成 `[]algorithm.SearchResult`；命中数不大于 64 且走内联路径时复用其临时数组，否则交给分配 C 结果集的 `searchSlow`。如果调用者给了容量够的 `dst`，两条路径都可以复用那份结果存储；最外层 agent 的 `searchResPool` 又把这份结果缓冲交给下一次检索。

## 机制是什么

### 三种存储：请求驱动、实际驱动、调用方所有

入口 `Search` 与 `LinearSearch` 检查查询维度，普通入口还检查 `algorithm.HasNaNOrInf`，随后没有外部结果缓冲。带 `Into` 的接口面向已先验输入：`SearchValidatedInto` 和 `LinearSearchValidatedInto` 仍检查维度，但不重查非有限浮点。对应的 `SearchValidated` 和 `LinearSearchValidated` 把 `dst` 传为 nil，因此调用带 `Into` 的接口不保证“零分配”。

调用方缓冲不是 C 图内的存储：它不保存图结构，也不是未来的邻居结果。CAPI 把返回值写入临时的 C 地址；Go 复制到结果元素后才可独立持有。快路在 Capi 内用 `vald_ngt_search_float` 先建立并最后销毁 C 结果集。因此即使 Go 用了调用方可复用 `dst`，也不是全程零拷贝，更不是把 C 结果对象交给 Go 长期持有。

<figure class="wiki-viz" data-viz="vald-searchinto-buffer-segments" data-kind="array-segments" data-title="一份结果的 len/cap：请求额度、返回长度与可写的底层数组"></figure>

### 64 是两块内联数组的固定容量

`vald_ngt_search_float` 的 C 内联包装会给出 `rsize`，先按它检查容量，再看提供的 `out_cap`，后者由搜索层传入 `stackSearchResultCap`。参数声明 `size > 64` 会直接进入 `searchSlow`；小于或等于 64 仍须检查实际返回条数，因为 `size` 是向图求近邻的额度，搜索层并未把“返回条数大于 64 就不可能”写成假设。若已算完快搜索却发现 `rsize > 64`，旧错误容器交还，转 `searchSlow` 再搜，假定保存的调用参数仍适用。这不是补一个尾元素，也不是截断结果。

`stackIDs`、`stackDists` 的类型分别是 `[stackSearchResultCap]C.uint32_t` 与 `[stackSearchResultCap]C.float`。它们在 `searchInto` 的局部作用域内，是固定长度数组，不是 Go 元素堆切片；每个有效下标的值只属于本次转换。若 `rsize` 合法且容量足够，Go 再将这些值填入长度 `rsize` 的 `dst[:rsize]` 或临时新建切片。此处有整数转换、数值构造的复制，不是让 C 指针直接充当 Go 结构地址。栈上的 64 项不会随返回值交给上层长期持有，也不会被下一个查询当作新命中读取。

### 两份独立的容量合同

1. **请求容量 `size`：** 向图请求多少近邻。负值在 `searchInto` 入口钳为零；它不按任意 `dst` 容量裁剪。线性检索不套用默认 epsilon 和 radius，图检索在这两个参数为零时改用 `n.epsilon`、`n.radius`。
2. **内联出参容量 `out_cap`：** 传给 `vald_ngt_search_float` 的值恒为 64。C 若见总结果数超过该值，就销毁结果集并保留总数，不逐下标填写临时数组；此返回值驱动 Go 的慢路回退。
3. **Go 结果容量 `cap(dst)`：** 决定是否复用 `dst`；不限制 C 搜索结果，也不决定调用成功与否。若够大，从同一个底层数组截出长度 `rsize`；不够，就 `make` 新切片。旧 `dst` 的内容不当作可追加数据。

## 数据结构长什么样

`[stackSearchResultCap]C.uint32_t` 的格位保存对象编号，`[stackSearchResultCap]C.float` 的格位保存该编号的距离；它们是两个相互对齐的数组，不把对象 ID 和距离交错放成一条记录。入参 `dst []algorithm.SearchResult` 的三元组分别是指向元素数组的指针、可读到的长度与可占用的容量。`make` 出来的 Go 结果元素含 `ID uint32`、`Distance float32` 和 `Error error`。ID 是 NGT 对象编号，不是上层文档 UUID。`Error` 是 Go 接口值，既不直接是 C 错误对象，也不占用上面两个 C 数值数组的位置。

这里用示意容量说明切片与实际结果的关系。`SearchResult` 是含接口字段的 Go 值，数组字节布局、大小及可能的接口间接引用，和 C 传入输出的两块数值数组不是同一份数据，不能按同一内存排布读取。容量与长度都在切片头里，由 Go 管理，并不是 C 对象内的计数字段。返回后 Go 的切片长度决定可见元素，其底层数组容量决定下一次调用可以写到哪里；旧缓冲里可访问但与本次长度无关的格位，不应当作有效答案。

| 数据位置 | 初始容量及长度 | 搜索返回 `rsize` 后 | 谁可持有 |
| --- | --- | --- | --- |
| `stackIDs` / `stackDists` | 各有 64 个格位，当前快搜索只读前 `rsize` 格 | 由 C 结果写号与写距离，Go 逐个转成元素 | 只在调用期间；不会成为你可能收起的返回值 |
| `dst`，例如容量 4、长度 0 | `len=0,cap=4`，调用者给的只是可用底层数组 | 本轮结果长度 3 时得到 `dst[:3]`，写第 4 格无意义，旧内容被逐项覆盖 | 调用方继续持有，应等本次返回值不再使用后才再次覆盖 |
| `rsize` 为 3、`cap(dst)` 为 2 | 容量不足，不复用原 `dst` | 新开长度 3 的结果；返回的新数组独立，旧数组未被写满 | 新结果归本轮返回值，旧缓存位置不被强行扩展 |
| 慢路内的 `C.NGTObjectDistances` | C 侧临时结果对象 | 保存这次 C 查询的命中数；辅助函数逐条取值并复制 | C 包装层负责销毁；Go 结果不持有它的生命周期 |

一个细节是 `dst[:total]` 只要求容量足够，不要求 `len(dst)` 初始已大于零；`dst[:0]` 也可以作为复用起点。`Clear` 在 agent 归还缓存前做，但 C 层 `searchInto` 自己不会先扫一遍 `dst` 清零。当本轮只写前 `rsize` 个元素时，不能把“返回切片长度变短”解释成“所有旧位置的大数组已经由 C 清零”。同理，旧数组末尾没有进入 `result` 的元素不属于本次可见结果。

<figure class="wiki-viz" data-viz="vald-searchinto-result-state" data-kind="state-diff" data-title="复用缓冲前后：前 rs 格被本轮覆盖，长度随返回改变"></figure>

## 怎么实现的

### 入口怎么决定用栈数组、慢路和调用方切片

`searchInto` 把负的请求 size 设为零，只在非线性模式套图默认值；再判断 `size > stackSearchResultCap`，超过就不创建本地数组，也不调用只收 64 项的 C 内联函数。`searchSlow` 仍以原始参数走 `ngt_search_index_as_float` 或 `ngt_linear_search_index_as_float`，先 `ngt_create_empty_results`，随后向结果集填数据。失败返回 `ErrorCode` 时先 `ngt_destroy_results`，再读 Go 错误；若调用成功，`toSearchResultsInto` 复制 C 结果后杀死结果集。慢路是 C 的结构化结果对象，不是 Go 大栈数组。Cgo 边界上 `searchSlow` 还用 `runtime.Pinner` 固定非空查询向量，搜索返回后 `Unpin`；这保护 C 读取期间向量的地址，不是保证调用方结果缓冲可并发使用。

若 size 小，`searchInto` 才建立这两个固定数组。非空向量用 `&vec[0]` 给出 `cvec` 地址，长度为零时保留空指针。拿到读锁 `mu.RLock` 后调用单一 C 内联包装：它先清本次 `out_total`、`out_nobj` 和失败位置，按 linear 决定执行线性检索还是图检索。结果集创建后才调用搜索，最后读取总数。它为小结果逐项读 `NGTObjectDistance` 到出参数组，并且在判断总长度前就销毁临时集。

### out_cap 不足不是调用失败，也不只是少抄几个

内联包装在总结果数大于入参 `out_cap` 时销毁临时结果，返回 true，`out_total` 保留计数；调用者不能假定出参数组已填入可用的结果，必须走回退。Go 解锁后处理零返回：先让 `newGoError` 决定是不是有实际 C 错误，再按 `nobj` 查是否有对象。没有可返回条数且已经交回旧错误对象，就不在本处再交一遍。`ctx.Err()` 是一道早退条件，上下文已取消时不填返回切片。

如果 `rsize` 是正数且超 64，Go 归还这次借用的错误容器，再以同样参数和 `dst` 交给 `searchSlow`。两条路线按结果条数选实现，不是“截断到 64 条就算成功”。锁只罩住 C 查询调用，Go 解锁后才判断是否回退；期间其他写者可以进入。原快路已完成的那次查询结果按它的总数处理，不能从这次实际返回长度推导并发索引的所有后续状态。

### Go 元素的具体填充与逐条错误

栈路既可能把 ID 和距离零值识别为坏条目的下标 `badIdx`，也可能在总返回贴满但合法时直接写每项；它进入 Go 的元素构造时，先将正常值写为 `algorithm.SearchResult{ID: uint32(stackIDs[i]), Distance: float32(stackDists[i]), Error: nil}`。`badIdx >= 0` 时，只将那个下标改为经 `newGoError` 产出的错误，**不再把新 Go 错误赋给 nil 后继续读旧 C 对象**。它返回切片和 nil 的总错误。注意返回多个结果中的一条可以携带该条错误，不代表其他条一定有效，也不代表 wrapper 没有看到失败。

慢路 `toSearchResultsInto` 先 `ngt_get_result_size`，用 `ErrSearchResultEmptyButNoDataStored` 与 `ErrEmptySearchResult` 区分无对象和检索为空；上下文错误在构造输出前返回。容量足够时从 `dst[:rsize]` 写，否则 `make`。它逐项调用 `ngt_get_result`：编号与距离都为零时，该项得到 Go error，并申请新容器准备读取下一条；正常条目则为 nil error。最后还掉当前容器。外层在转换成功或失败后都销毁 C 结果集。对于重复出现的坏条目，不同次取值各自可能留下 Go 诊断；错误容器回收与 `SearchResult` 缓存是两条资源线。

### 谁写返回数据、谁拥有结果与谁清旧值

`vald_ngt_search_float` 的循环负责把 C 的数字读回两个原生数组并标记失败位置；后面的 `for i := range result` 负责把数字构造为 Go 元素。前者清出参计数与坏下标，后者覆盖返回切片内的字段。`dst` 若原来是长度 3 的旧结果、容量有 10，本轮返回 `total=2` 时只截出长度 2；数组里的第三项不在返回视图内。`len(dst)>0` 且容量够也可使用，在 C 包装层 `searchInto` 并未要求调用前清零。

错误容器的交还、结果集的销毁和外层结果缓冲的入池各有责任。试运行时若室里池能取到一条容量 10 的切片，这里的预置不影响算法：JIT 取 `dst=b[:0]`，Core 里若 rsize=2 且结果可复用，返回的是同一底层数组的前两项切片。Agent 用出入参把这两项翻译成响应当，才在自己不再用切片之后 `putSearchResBuf`。如果取不到缓存则 `get` 返回 nil，新数组由本地分配这一轮；结果同样正确。

### agent 的外层池：覆盖窄路径、设上限并把旧错误清掉

`coreFastPath` 接口声明 `SearchValidatedInto`、`LinearSearchValidatedInto`、`HasVector`。`searchWithCore` 仅在 `validated` 为真且核心实现此接口时调用 `getSearchResBuf`；常规 `Search` 只走 `n.core.Search`。线性 `linearSearchWithCore` 同样在 validated 且接口可用时调用自己的 validated 核心函数。`getSearchResBuf` 的 `b[:0]` 给结果切片空长度、原容量；没有条目则返回 nil；`pooled` 要在核心成功返回以后才置真。错误提前返回时不拿错误的切片去入池。

成功转换成 `toSearchResponse` 后，这两个函数按 `pooled` 决定 `putSearchResBuf(sr)`。它遇到 nil 或容量大于 1024 就丢弃，不放进 pool；容量恰等 1024 仍可进入。它用 `clear(sr)` 清当前结果长度内的 Error 引用或其它字段，再入池 `sr[:0]`，防旧片里保留的 Go error 继续被池持有。它不截掉容量，也不对整个底层数组超过 `len` 的潜在元素逐个清零。该 1024 是**外层缓存入池准入值**，不同于内层栈快路的 64；两个都不是 C 命中条数上限。

`toSearchResponse` 完成后才还池，调用方不会在下一次搜索开始后继续读同一份可变结果。若 `err != nil`，`searchWithCore` 提前返回，不会将本次结果归还缓存；该切片仍须被垃圾回收，只是不保留给这个池。外层 `clear` 与内核局部固定数组的管理范围也不同，前者发生在借出者归还时，后者不会被上层可见结果保留。

<figure class="wiki-viz" data-viz="vald-searchinto-branch-flow" data-kind="flow-chart" data-title="一次带 dst 的搜索：先看请求额度，再看命中条数，最后看结果容量"></figure>

### 整个请求链的资源账

单次请求可能同时涉及临时 C 结果集、栈上两块数值数组、Go 输出元素和外层缓存。对只在六十四项以内的请求，省的是内核的额外大数组分配，不代表消除全部结果集分配；C 仍要搜索，跨语言调用仍在。如果本地缓冲容量也够，还省去另开输出切片。因此应说“减少这一段的分配”，而非“无需临时内存”。

> `ngt_search_bench_test.go` 里有 `BenchmarkSearch` 对 k=10、100 的普通与 validated 调用作对照，以及 `BenchmarkLinearSearchAndValidated` 的搜索与向量读写。该文件说明项目对这些路径做过基准，但不是本页给出的分配次数或吞吐数字；没有在本文运行或引用具体加速比。

## 一次操作里数据怎么变

一个现成数组能装五条，不是本次图搜索的额度，也不是它保证返回的条数。下表用最小例子核对它如何被改写。假设无需回退，函数返回三个对象。`dst` 长度零、容量五，数组残留旧编号、距离与空错误，这些不是本轮结果。`stackIDs` 与 `stackDists` 另由本次快调用新建，不参与后备数组的布局。输出构造时只写前三个槽位，第五位不进返回切片。结果可见范围先被声明，然后才轮到上层加工响应。

| 观测点 | 有效结果的范围与内容 | 临时结果 | 作用 |
| --- | --- | --- | --- |
| 借出等待转换 | 尚未构造输出，长度仍为零 | C 已从本次搜索读出三个编号、距离 | 旧值不妨碍复用 |
| 开始填充结果 | 覆盖下标零、一、二 | 三个数值已写到局部数组 | 三、四仍为旧值 |
| 正常返回 | 长度三，前三项是本次编号、距离、空错误 | C 查询成功，临时集销毁 | 只读长度内的三项答案 |
| 响应完成、入池 | 清理返回长度内的三个元素，池中有同底层数组的空切片 | 响应已另行构造，不依赖后续复用 | 容量保持五，长度归零 |

容量不足另开长度三的切片，原数组不接新结果，容量不变。如果慢路读到一个坏条目，只该项携带独立的 Go 错误，查询不因此自动失败，外层仍可构造响应。核心若返回总体错误，外层经 `handleCoreSearchErr` 返回，不调用 `putSearchResBuf`。慢路已交回的错误容器不得再写，离开某个函数不等于内存仍可安全使用。C 结果集销毁和 Go 结果切片归还池也是两项动作：前者每个慢路查询都做，后者要等本地构造响应后、在成功分支收尾。保留上一轮编号到再次搜索以后，必须提前另作复制。

<figure class="wiki-viz" data-viz="vald-searchinto-entry-matrix" data-kind="matrix-grid" data-title="size 与 rsize 的独立门控：先分派，再确认实际容量"></figure>

## 关键取舍

**用内联固定数组换掉大量临时结果空间。** 64 项是默认的小结果阈值，局部数组无须每次由 C 结果集以外的 Go 分配提供内存；代价是两个数组与较小 C 结果 Cgo 包装，以及一旦实际结果数超过它就必须重搜。这个额外查询成本可知于源码门槛，不应把它说成零工作量的迁移。这个阈值固定不是按内存用量调节的优化开关。

**引入显式缓冲时，让调用者承担停止使用旧结果的责任。** `Into` 不承诺不分配；空间够时复用 `dst` 底层数组，并返回实际可见范围。提前交给下一次搜索可能造成覆写，即使两次搜索来自同一个正常工作的单实例。Go 的内存安全不会自动消除你自己制造的同数组数据竞争。

**外层只做有限的结果缓存。** 它不是自己的结果快照。`searchResPool` 跳过超过 1024 容量的数组，防止巨大历史数组在常规结果池中留驻；同池条目仍可能被 runtime 回收。`clear` 在当前长度以内避免旧 error 等引用滞留；不以释放整块向量存储为目标。层间区别很重要：core 的 `stackSearchResultCap` 控制 C 快路径输入，`1024` 控制 agent 触及哪种 Go 缓存。

## 边界与常见误解

1. **“容量不足就把 rsize 截成 k”。** 错。C 内联包装见总结果数超过 `out_cap`，只报告计数就返回成功，不把已填部分当答案；Go 转入 `searchSlow`。`size` 是请求额度，不是可写容量，容量不足的 `dst` 只会换新切片，不会截断正确结果。
2. **“超过 64 就直接申请 C 结果集；前面的快路和 dst 都无关”。** 需要分成 size>64 的入口与 rsize>64 的回退。前者不建立本地数组，后者先得到内联包装报告的总数，再转入慢路。两条路的 C 结果集都是临时分配、显式销毁；Go 池的容量准入值与局部数组是不同控制点。
3. **“复用了 `dst`，就不必再清旧数据”。** 不。内核不要求 dst 长度为零，也不清整个旧缓冲；外层在归还缓存时 `clear(sr)`。复用时旧数组的可能范围受到本轮覆写，旧切片别继续并读。
4. **“一条结果 ID 与距离都为零，说明上层没有对象”。** 零命中要看 `nobj` 或结果集计数；个别结果的两值都为零则构造带 Go error 的条目。C 返回的对象数要按 NGT 实际对象状态解释，不能拿本进程只记本进程操作的 `cnt` 代替。
5. **“只要 validated 就自动用池”。** 直接 core 包装的 `SearchValidated` 拿 `dst=nil`；agent `SearchValidated` 再通过类型断言调用 `coreFastPath`。只验证外层函数名不能推出实际分支。

## 源码落点

- [ngt.go：C 搜索与结果集包装](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L24-L76>)、[六十四格及调用分流](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L807-L915>)、[慢路与转换](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L917-L1066>)。
- [agent：结果池与快路](</D:/opensource-repos/vector/vald/pkg/agent/core/ngt/service/ngt.go#L1014-L1071>)、[线性入口](</D:/opensource-repos/vector/vald/pkg/agent/core/ngt/service/ngt.go#L1152-L1183>)。
- [validate 对照与前置测试](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_test.go#L5220-L5288>)、[大请求走慢路测试](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_test.go#L5378-L5419>)、[搜索基准](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_search_bench_test.go#L25-L130>)。

## 参考

- [vdaas/vald 仓库](<https://github.com/vdaas/vald>)：NGT 包装与结果缓存。
- [Go 切片段](<https://go.dev/ref/spec#Slice_expressions>)：长度、容量与共享底层数组。
- [Go `clear`](<https://pkg.go.dev/builtin#clear>)：切片清理到当前长度。
- [Go `sync.Pool`](<https://pkg.go.dev/sync#Pool>)：安全发布条目与不保证保留。

## 与主核 / AI 的关系

主核的数据流动分析在这里要区分图搜索、对象写入和结果转交：这次优化处理的是搜索结果素材的分配与复制，不改变邻居图的组织。AI 服务经常先取数量有限的小邻居候选，再精排；是否能走结果池、是否验证过输入、如何打包响应需要按管线协议看。若业务需要很多候选，直接请求大额度会落到慢路，不应误读为请求超过阈值就必须截短返回。长期持有哪个数组、何时清和谁清，都应由调用合同确定。
