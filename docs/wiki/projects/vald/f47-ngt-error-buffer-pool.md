---
project: vald
feature: ngt-error-buffer-pool
title: NGT 错误对象池：借用、读出并清空，再归还
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [ngtError, newNGTError, ngt, close, setup, newGoError, GetErrorBuffer, PutErrorBuffer, open, create, searchInto, toSearchResultsInto, getGraphStatistics, GetProperty]
  - path: internal/core/algorithm/ngt/option.go
    symbols: [DefaultErrorBufferLimit, WithErrorBufferLimit, WithEpsilonForCreation]
  - path: internal/core/algorithm/ngt/option_test.go
    symbols: [TestWithEpsilonForCreation_failureDoesNotRepoolErrorBuffer]
  - path: internal/core/algorithm/ngt/ngt_test.go
    symbols: [TestNGT_CloseIdempotent, TestNGT_GraphStatisticsWaitsForWriter]
---
# NGT 错误对象池：借用、读出并清空，再归还

## 先讲个场景

假设 agent 正在用一个 NGT 图做小批量查询。某次检索调用返回成功，但错误对象里还留有文本。这时是不是该让请求失败？又假设客户端主动取消查询，包装层遇到取消后还拿这份错误对象做什么？下面的 `ngt` 是底层封装，不是 agent 服务，二者不要当成同一个对象。图索引可能长期存在，但一次 CAPI 调用需要单独可写的错误容器。短查询频繁进入 Go 包装层，若每次都为“可能根本没有错误”的调用创建、销毁 C 对象，容器自身的生命周期也会产生开销。封装从 `sync.Pool` 借用外壳，在成功、失败、取消和逐条结果转换等路径上各自确定归还时间。理解这个机制，先别问池里能攒多少；先问哪条返回路径有责任交还错误对象。调用成功并不表示这层管理已经结束。

## 一句话职责

`epool` 给同一个 `ngt` 实例借用和归还 `*ngtError`。这个 Go 外壳持有一个 `C.NGTError` 句柄。CAPI 把诊断写进对象，Go 读出字符串并清空内容；池复用 C 对象，消息仍转换成本次 Go error。

## 机制是什么

### 两次借用之间，只复用容器，不复用一次调用的失败状态

`GetErrorBuffer` 调 `epool.Get()` 取回一个 `*ngtError`；取不到就调用 `newNGTError`，由 `C.ngt_create_error_object()` 建一个，并设置 Go 终结器。成功调用之后放入池。下一次借到的是 C 错误容器，不意味着此前没有错，也不代表 C 自动清空了旧文本。

`newGoError` 独立负责读出并归还：先将 C 错误文本复制成 Go 字符串，清 C 侧错误文本，再 `PutErrorBuffer`；空字符串最终返回 nil。不能看到 `newGoError` 的返回值为 nil 就再还一次，它已经把错误对象送回去了。也不是所有非 nil 的 Go error 都对应非空的 C 诊断：在搜索没找到符合条件的记录时，可能没有 C 错误文本，返回的却是 `errors.ErrSearchResultEmptyButNoDataStored` 或 `ErrEmptySearchResult`。

<figure class="wiki-viz" data-viz="vald-ngt-error-pool-layers" data-kind="cache-hierarchy" data-title="错误对象的三层流转：Go 外壳、sync.Pool 与 C 错误容器"></figure>

### 上限不等于借用限制

一个 `ngt` 自带 `epool`，不同实例的错误对象由各自的池管理。池下游是 C 分配，上层是某个请求的局部指针，不共享 C 错误容器给并发调用。调用路径可以先后持有多个 `*ngtError`：慢路径逐条转换结果，某个坏槽位转成 Go error 后，就归还当前容器，再借一个空容器继续读取。这里的“新”是逻辑执行权转移，不是每次读取必然调用 C 分配器。这个实现没有把 `epl` 或 `eps` 作为 `Get`、`Put` 的条件；不能把默认的十当作并发借用数的闸门。已有的 `WithErrorBufferLimit` 会拒绝零并给 `n.epl` 赋值，但就这份 `ngt.go` 而言，它不参与错误对象的获取、放置或销毁。改动语义前必须一起核对全部调用者和测试，不能直接寄望设置数值获得限流效果。

## 数据结构长什么样

`ngtError` 的结构只有两个字段：`err C.NGTError` 是 CAPI 错误句柄，`destroyed atomic.Bool` 是该外壳“是否已销毁”的原子标志。同一个 `ngt` 中还并列着 `epool sync.Pool[*ngtError]`、`eps atomic.Int64` 与 `epl uint64`。`epool` 存的是 Go 外壳指针，不是知识条目、向量或 C 指针的字节数组；所有权与销毁的差别后文会再说明，不能把外壳字段 `destroyed` 当成 `sync.Pool` 自己记录的一个全局标志。每个新壳里的标志由 `newNGTError` 显式设为 false，随后才安排 `runtime.SetFinalizer`。

这里的“限制”只是一个普通数值字段，与缓存结构分开保存；真正直接参与取放的是 `epool`。所以阅读这组结构时，应沿着`GetErrorBuffer` 与 `PutErrorBuffer` 找池，沿着 `newNGTError` 和 `close` 找创建与销毁，再去搜索有没有别的分支读取 `epl` 或 `eps`。本次追踪没有这样的借还判定；选项赋值并不能凭空演变成同步原语。

| 位置 | 记的是什么 | 何时改变 |
| --- | --- | --- |
| `ngtError.err` | 一个 `C.NGTError` 句柄 | 创建 C 对象时建立；归还时不清指针或把它置 NULL |
| `ngtError.destroyed` | 该外壳是否已完成销毁标记 | `newNGTError` 设 false；`close` 原子比较交换后设 true |
| `epool` | 由 `sync.Pool` 管理的可用外壳 | `GetErrorBuffer` 借出，`PutErrorBuffer` 归还；别的 API 也可能使池内容被回收 |
| `eps` / `epl` | 有符号池计数、限制字段 | `epl` 在创建时按选项赋值；这两个字段并不参与本次展示的借还控制流 |

对应的删除动作不在普通归还函数里。`PutErrorBuffer` 只是 `epool.Put(ne)`。`close` 则做 `destroyed.CompareAndSwap(false, true)`，只有比较交换成功才调用一次 `C.ngt_destroy_error_object(n.err)`。因此两个清理入口可能先后碰同一个外壳，但没有这一层 CAS 保护普通 Put；不能从 `close` 的幂等性推导普通归还也安全。处于销毁状态的对象不应再参与合法借用。

这里还有一个容易漏掉的边界：`GetErrorBuffer` 不检查取出条目的 `destroyed`。调用方的责任不是无条件对借到的对象 `defer ne.close()`，而是沿该路径明确所有权的交接。普通还池只把 `*ngtError` 交给池；`close` 则是对同一外壳的显式销毁，池并不保证替代这次销毁。能用这张结构图确认的只有所有权和销毁标志，不是池内部的分片或内存布局。

取回的 `ngtError` 没有记录上次返回失败还是成功的标志。`searchInto` 的 `ok`、`rsize`、`badIdx`、`nobj` 都是本次调用的局部返回变量，读错误后的 Go 错误另行构造。正常归还的外壳在新建时设 `destroyed=false`，`Get` 不将它改为 true，重用不依赖一个按上次成败判定的条件。这里只复用对象，不保持请求结果。

<figure class="wiki-viz" data-viz="vald-ngt-error-pool-machine" data-kind="step-machine" data-title="同一个指针可以还池，也可以被 close 终结；判重不是 Get 的前置检查"></figure>

## 怎么实现的

### 构造期先造池，自动化路径把借出关系闭合成对

`setup` 把 `epool` 初始化为 `sync.Pool[*ngtError]{New: newNGTError}`，然后借出一个错误对象并创建属性。属性创建返回空句柄时，调 `newGoError` 形成 `ErrCreateProperty`，该函数负责归还。仅成功分支走到最后一个 `PutErrorBuffer`；它没有在本处统一 `defer` 还一次，因为失败路径已经从 `newGoError` 转交了所有权。

再看 `open`：借错误容器、打开索引，若打开返回空句柄，立即转成 Go 错误；如果索引已取得但读取属性失败，也由 `newGoError` 消费一个错误容器；最后读取维度为负一同样如此。全部成功的末行才用 `PutErrorBuffer` 放回。`create` 也在失败分支使用同一读错误协议。这些短路径证明了两件事：错误对象的角色不是保存索引句柄，它的归属也不能用“建图期间的全局错误”来描述；实际哪条分支转移了它，需要读相应分支的代码。

### 快搜索在锁外读诊断，空答案还要查对象数

`searchInto` 在进入搜索前借错误容器，将 `ne.err` 随其它搜索参数交给 `vald_ngt_search_float`。C 调用的返回值先用 `ok` 接住，Go 锁的释放先于这个结果处理。`ok` 为假就调用 `newGoError` 并返回；C 返回成功但 `rsize` 不大于零时，先看 `newGoError` 是否带来真正报告的错误，此后用 `nobj` 判断是不是库内没有对象，而不是从本进程 `cnt` 猜。无对象返回 `ErrSearchResultEmptyButNoDataStored`，有对象却空结果返回 `ErrEmptySearchResult`；在这些报错分支里，错误容器已经通过读错误这条路交回，不能再为其空诊断追加一个归还。

到了 `ctx.Err()`，快路径先还池再返回上下文错误。如果 `rsize` 是具体结果数，但仍超过固定栈数组容量，先还旧容器的借用权，再进入 `searchSlow` 借新的。快路径有坏条目标记时，用 `result[int(badIdx)].Error = n.newGoError(ne)` 给该条目带 Go 错误；它不像失败总返回那样整次返回 nil，结果切片仍保留。正常返回前再还容器，尤其在搜索成功、没有坏条目时，不能因为请求成功就跳过这一步。本节的“新借用”发生在 Go 池接口前，不表明每次都会再分配 C 对象。

### 逐条取结果时，错误容器的持有者会变化

慢搜索的 C 结果集和错误容器是两种独立资源。`searchSlow` 创建临时 `results`，失败路径销毁结果集后才读错误；转换完成后也销毁结果集，但容器是否已经还池由 `toSearchResultsInto` 接管。后一个函数在每轮读取一个 C 结果：ID 和距离都为数值零时，把它视为需要诊断的结果，用 `newGoError(ne)` 将当前容器消费成该条 Go error。随后必须再 `GetErrorBuffer`，准备读取下一条。

如果下一条正常，这个重新借来的容器只用于当前读取，不给前面的结果追加错误。转换最后再还当前这个仍在使用的容器。这里有两个容易混淆的“零”：计数器字段 `n.cnt` 可能没有记载 Load 恢复的对象数，空结果的分支另行询问 C 图的对象数；结果里 ID 和距离同时为零则是转换路径识别坏结果的条件。不要把二者合并成“距离为零的结果一定坏”。

### 错误链上何时清、何时还、何时由调用者另加错误

`newGoError` 的每个责任顺序可写作：`C.GoString` 取文本，`C.ngt_clear_error_string` 清文本，`PutErrorBuffer` 还容器；非空再构造 `errors.NewNGTError`。它没有在还池后继续用这个 C 容器访问某一项结果。调用者并不把 `ok` 与空诊断视为同一个信号：空结果分支要看是否真得到了错误消息。开发者排查一次 Go error 时，应当保留“读错误时 C 未给消息，仍可能因为空结果或坏条目补出 error”这条可能路径。

通过测试才能确认这里防的是什么。`TestWithEpsilonForCreation_failureDoesNotRepoolErrorBuffer` 的注释记着一个旧缺陷：选项先经 `newGoError` 把诊断转成 Go error，后面又执行还池，导致已取消该处借用权的管道被再提交，池计数漂移。现在 `WithEpsilonForCreation` 在失败分支直接包上 `ErrFailedToSetEpsilonForCreation` 后返回，成功分支才 `PutErrorBuffer`。测试把 `obj` 的空 `prop` 用作失败入口，比较失败后的 `eps` 和调用前相同。它是针对重复提交的回归测试，不意味着演示例子里被 `eps` 管辖，也不是 C 分配器正确地容忍重复释放的保证。

### 普通还池与一次销毁必须分开理解

如果只是还池，程序不经过 `close`，但还需要处理 Go 外壳不再被引用后的清理。`newNGTError` 创建对象时设置终结器，`ne.close` 用 `destroyed.CompareAndSwap(false, true)` 决定谁做真正的 C 销毁。这个方式保护的是同一外壳可能遇到多个销毁调用的场景；前一次销毁已成功，下一次 CAS 见到的不是 false。`TestNGT_CloseIdempotent` 则关注图的 `Close` 幂等性：重复关闭图，并检查索引与对象区句柄已空；这个测试不验证 `ngtError.close` 的 CAS，两者管理不同资源。

还需要记住图的 `Close` 获取 `smu`、`mu`，`TestNGT_CloseWaitsForInFlightReader` 验证读锁持有者释放前不会返回。`TestNGT_GraphStatisticsWaitsForWriter` 也说明统计路径需要等写者让出锁。这些测试保护各自的索引访问关系；不可以用“正在检索”推导出“错误容器要到 Close 才释放”。单个错误容器的归还与图的所有权周期无关，取消、空结果和正常数据都要各自处理。

### 冷池到复用：一个简化的分配账本

设同一实例执行四种调用：短搜索成功、短搜索返回空结果、短搜索失败、构造时首次借出。在这些调用发生后都有了可复用条目的理想路径，下一轮彼此串行且每次都归还，能够复用各自容器；对于接下来需要容器的新调用，预期新增 C 创建可以为零。这是基于生命周期推导的条件账本，不是标准库内部计数或生产压测数据。保持 `M` 个容器可以按空闲归还再借出，若在同一时点额外需要 `M+1` 个互相不重叠的可写容器，这笔增量必须补出一个独立 C 对象；稳态时多路并发会改变所需容器数量，不能把一轮里的同样调用次数当成固定硬件缓存命中。

这只是最简化的“条目可复用”账本：`sync.Pool` 可以按运行时策略丢弃池中的对象，实际 C 分配次数可能高于上述模型的预测。这层机制可以减少容器创建和销毁的次数，不保证零分配，也不是测得的吞吐倍数。若要画真实曲线，需要按环境采样 C 创建对象的次数并区分冷启动与稳态，不能把示意线当作基准。

<figure class="wiki-viz" data-viz="vald-ngt-error-pool-budget" data-kind="curve-plot" data-title="冷池到复用：两种固定借还模型的 C 创建累计账"></figure>

## 一次操作里数据怎么变

以下用一个简化的检索返回值追踪，不指定底层检索到哪几个邻居。先假设池里可取到壳 `A(destroyed=false)`，其 C 句柄在调用前有此前留下的旧文本 `old`。执行 `ne := n.GetErrorBuffer()`，这次不再调用创建器，租出的只是 A 的临时使用权。`ne.err` 传给 C。C 正常搜索时，新诊断可以是空；这份 Go 包装代码没有为旧文本另加一次清空，不能把“返回成功”和“容器文本必为空”视为等价。若返回成功仍读到非空诊断，`newGoError` 会把它作为本次 Go error 返回。正常结果赋值时 ID 与距离是本次转换的数值，不混入池中的历史诊断。

然后销毁 C 临时结果集，结果切片留下可返给上层。表中缓存字段是逻辑可见状态，不是 `sync.Pool` 的公开列表。

| 阶段 | Go 侧错误容器归还状态 | C 结果与调用结果 |
| --- | --- | --- |
| 借出前 | `epool` 表观有 A，A 的旧消息可被取出 | 尚无本次结果 |
| 借出后调用前 | A 在本次借方的局部变量中，不再属于池中可用项 | 搜索参数与 A 的 C 句柄待传 |
| 调用返回及判定 | 在 `ok`、空结果、取消、阈值转入慢路径处分别处理归还；失败由 `newGoError` 清 A 后还 | 若成为返回切片，结果从头填充，不是向旧切片尾追加 |
| 逐条转换与收尾 | 需要新诊断就交出旧壳，再借一个空容器；最终留下的当前壳在末尾还池 | 已经附着到某条结果的 Go error 独立于可还池的外壳；C 结果集在返回前销毁 |

这个顺序解释了取消和 C 错误为什么能安全返回：读上下文错误之前已经先把容器放回；遇到坏结果时单独保存 Go 错误文本，不必让结果切片继续指向那个以后会被共用的 C 容器。也解释了不能拿 `nil` error 反向证明没有调用池：一次完全正常的查询依旧借还。

## 关键取舍

借还配对和由读错误函数承接所有权，换来用法稳定、调用者不容易忘清 C 错误。代价是所有异常分支都得重新检查，比如一个函数失败直接返回，另一函数已经从 `newGoError` 拿走了容器还继续执行旧指针，后者能够发生比忘记一次 Put 更严重的并发复用问题。实际这份实现把“会转成 Go 错误的函数如何交接容器”写进代码和注释，而不是仅在调度层加一把锁防止一切误用。

是否每次 `Get` 都检查 `destroyed` 并在池尾限长，这是另一个设计选择。当前做法把普通归还与销毁放到不同责任里，线程安全靠容器独占和 C 销毁的 CAS；没有把 `epl` 变成背压。少一层固定长度等待可以不让拿错误容器的行为成为新的抢锁点，但这不构成当前没有额外等待的证明，因为索引路径本身还有锁。如果以后想实现限制，必须一并确定池丢弃、GC 终结、销毁标记与合法行动的允许顺序，不能只把 `if epl ...` 条件塞进归还函数。

## 边界与常见误解

**不是借用限流。** 清单把这一能力概括为复用错误缓冲，用途成立，但默认值和 `WithErrorBufferLimit` 都不是借用限流的证据。当前没有从这个上限拒绝借用、限制并发或通知调用者等待的代码。

**不是重复释放安全网。** `destroyed` 的 CAS 防重复销毁，正常 Put 没有该检查，池也不验证入参是否仍是它的所有者。`TestWithEpsilonForCreation_failureDoesNotRepoolErrorBuffer` 只覆盖构造选项的重复提交缺陷。

**不是搜索结果的池，也不存放向量。** 结果集在 `searchSlow` 退出或快路径辅助函数完成提取时销毁；搜索数据的复用是 `dst`，错误对象仅承载 C 诊断消息。`ErrSearchResultEmptyButNoDataStored` 和 `ErrEmptySearchResult` 区分库内无对象和检索为空，不能笼统说遇空结果都借到一个空字符串错误后返回。

**不是希望池替代所有权证明。** 还池与销毁各有动作，`destroyed` 标志并不把普通 Put 变成一个可反复提交的幂等调用。不要从 `sync.Pool` 线程安全推导错误对象能并发共用；它保证的是安全地发布与取得条目，不替某次 CAPI 写诊断提供一个共享、无保护的缓冲区。

## 源码落点

- [ngt.go 的创建、终结器与 CAS 销毁](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L344-L359>)，以及[设置池并创建属性](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L669-L678>)。
- [快慢搜索的借用、归还、结果与结果集](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L815-L976>)，以及[逐条转换及再借](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L1021-L1065>)。
- [读、清、还与池的 Get/Put](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go#L1400-L1426>)，以及[失败不重还和上限字段](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/option.go#L332-L354>)。
- 回归：[option_test.go 的失败条目](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/option_test.go#L1696-L1709>)；生命周期：[ngt_test.go 的三条用例](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt_test.go#L5128-L5205>)。

## 参考

[NGT 封装源码](</D:/opensource-repos/vector/vald/internal/core/algorithm/ngt/ngt.go>) 是本次事实的主证。关于 Go 的 `sync.Pool` 的回收保障，本页以 [Go 官方 sync.Pool 文档](<https://pkg.go.dev/sync#Pool>) 为准。本文的分配绘图仅是条件模型，不是实际性能测量。
- [Go `runtime.SetFinalizer`](<https://pkg.go.dev/runtime#SetFinalizer>)：`newNGTError` 的析构入口所用 API；终结器到达时机不是同步归还步骤。
- [vdaas/vald 源码仓库](<https://github.com/vdaas/vald>)：对照 Go 包装代码与 Cgo 边界变更。

## 与主核 / AI 的关系

这套池只包住 CAPI 错误诊断，不是向量核、索引持久化层，也不是 AI 推理缓存。对主核，价值在高频小操作不频繁让错误对象自身的生命周期侵入调度逻辑；不要把它的复用故事扩大成业务向量缓存。对 AI 检索服务，反复对候选集做 ANN 试探可能产生许多短调用，但每个查询的实际调用链、失败处理和池复用程度需要单独量。让诊断成为 Go error 再清 C 文本，也提示服务端记录错误时应复制信息而不是保留一次 C 错误指针。
