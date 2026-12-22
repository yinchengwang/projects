---
project: vald
feature: ngt-cgo-capi-boundary
title: NGT 的 Cgo 边界：Go 的 ngt 管句柄与缓冲，CAPI 管图索引和对象存储
page_type: feature
schema_version: 2
refs:
  - path: internal/core/algorithm/ngt/ngt.go
    symbols: [NGT, ngt, NGTError, NGTGraphStatistics, ngtError, newNGTError, New, Load, gen, setup, loadOptions, create, open, loadObjectSpace, Search, SearchValidated, SearchValidatedInto, search, searchInto, searchSlow, toSearchResultsInto, HasVector, Insert, InsertCommit, BulkInsert, BulkInsertCommit, CreateIndex, SaveIndex, SaveIndexWithPath, saveIndex, Remove, BulkRemove, GetVector, GetVectorInto, newGoError, GetErrorBuffer, PutErrorBuffer, CloseWithoutSaveIndex, Close, GetGraphStatistics, getGraphStatistics, GetProperty, fromCGraphStatistics, errIndexClosed, cgo]
  - path: internal/core/algorithm/ngt/option.go
    symbols: [Option, defaultOptions, WithInMemoryMode, WithIndexPath, WithDimension, WithObjectType, WithErrorBufferLimit]
  - path: internal/core/algorithm/ngt/ngt_test.go
    symbols: [TestNGT_closedIndexGuards, TestNGT_CloseIdempotent, TestNGT_CloseWaitsForInFlightReader, TestNGT_GraphStatisticsWaitsForWriter, TestNGT_SearchLargeRequestedSizeUsesSearchSlow, TestSearch_emptyResultAfterLoadWithStoredData]
  - path: internal/errors/ngt.go
    symbols: [NGTError, NewNGTError]
---
# NGT 的 Cgo 边界：Go 的 ngt 管句柄与缓冲，CAPI 管图索引和对象存储

## 先讲个场景

上层检索拿到一批向量与一个对象编号，调用 NGT 做近邻搜索。对调用者，它只是 Go 方法、切片和错误；底层却是另一套图与对象存储，需要在 C 内存中提供数据并读回多个结果。包装层既要让请求得到校验和结果，又要在调用结束后清除临时对象，保留索引直到明确关闭。先看一个常见的查询场景：它会把 Go 切片地址交给 C，等返回后才重新读取输出。若请求结果较小，可以摘要到栈数组；请求较大，则另用临时结果集。读对象的接口会复制 C 向量，错误对象则应在消息复制后清空并还池。这些对象离开 C 调用的时间不同，安全边界也要分别追踪。只看函数名或只查 Go 引用，都不足以回答何时还能访问一个指针，也不足以解释统计返回为什么可能是空而没有错误。

## 一句话职责

`ngt` 结构体让上层以 `NGT` 接口调图与对象存储；CAPI 的句柄、返回值、错误对象和结果集由 Cgo 包装层持有，并转换为 Go 切片、数值和 error。图、边和对象存储住在 C 库里，Go 侧不直接暴露可随意修改的底层存储。

## 机制是什么

### Cgo 的两条常见轨迹

帮助理解的两条轨迹。**创建和检索：** `New` 调 `gen(false, …)`，`setup` 借错误对象并创建 `NGTProperty`，默认加自定义选项写 C 属性与 Go 字段，`create` 用属性建立图和树，持久模式先存一次，`loadObjectSpace` 随后取得对象区句柄。**结果回流：** `searchInto` 按 size 选 inline 栈缓冲或 `searchSlow`，两条路线都只向调用者交 Go 结果数组，C 临时结果在退出前按所有权清理。

### 外包不替代内部安全

Cgo 调用不会自动检查所有句柄有效性。`ngt` 用 `mu` 的读写锁保护常规索引访问，以独立 `smu` 协调建索引、保存或需要排他窗口的操作；错误对象在单次调用前从池中借用。关闭后 `saveIndex`、`GetVectorInto`、`HasVector`、`GetProperty` 等有显式 `n.index == nil` 或 `n.ospace == nil` 判断并返回 `errIndexClosed`；搜索与移除等路径并不都先检查，须以具体方法和锁为证据，不能把 C 库是否对空句柄检查当 Go 侧保证。

<figure class="wiki-viz" data-viz="vald-ngt-arch-layers" data-kind="arch-layers" data-title="三层 NGT：切片请求、Go 包装、CAPI 对象所有物"></figure>

## 数据结构长什么样

### 一个 `ngt` 中，Go 配置与 C 句柄并存

`ngt` 有 `idxPath string`、`inMemory bool`、`bulkInsertChunkSize int`、`dimension C.int32_t`、`objectType objectType`、`radius`、`epsilon`、`poolSize`、`cnt atomic.Uint64`。C 侧可见句柄字段为 `prop C.NGTProperty`、`index C.NGTIndex`、`ospace C.NGTObjectSpace`；“线程池”实际是 `epool sync.Pool[*ngtError]`，借出的 `NGTError` 才是 C 错误对象，不是 NGT 建图线程池。结构还有 `ces uint64`、`eps atomic.Int64`、`epl uint64`、`group singleflight.Group[*GraphStatistics]`、`mu *sync.RWMutex`、`smu *sync.Mutex`。`ngtError` 含 `err C.NGTError` 与 `destroyed atomic.Bool`。错误池持有创建出来的错误对象，索引和属性各有自己的关闭方式，不能混为一类。

```text
Go 调用方：[]float32 / 结果 []algorithm.SearchResult / error / NGT
                 │
       internal/core/algorithm/ngt：ngt{prop,index,ospace,mu,smu,epool,…}
                 │ Cgo + C.vald_ngt_search_float / C.ngt_get_graph_statistics
       libngt：NGTIndex 的图、树、对象存储；错误缓冲和临时结果集
```

| 读点时 | Go 字段 | CAPI 句柄 | 用途 |
| --- | --- | --- | --- |
| 预校验与检索参数 | `dimension`、`objectType`、`radius`、`epsilon` | `index` 是检索图 | 输入检查与图检索同时使用两种状态 |
| 读取对象 | `dimension`、`objectType` | `ospace` 是对象区 | 取得后复制到 Go 数组或复用缓冲 |
| 保存磁盘 | `idxPath`、`inMemory` | `index` | 保存是否实际调用 CAPI 由 Go 模式判断 |
| 释放资源 | `smu` 与 `mu` 的持锁状态 | `index`、`prop`、`ospace` | C 索引关闭后把关联句柄一起清零 |

### 接口范围比单个搜索操作大

### `NGT` 接口不只做搜索

声明还包括 `BulkInsert`、`BulkInsertCommit`、`CreateAndSaveIndex`、`Remove`、`BulkRemove`、`GetVector`、`GetVectorInto`、`GetGraphStatistics`、`GetProperty` 与两种关闭方法。签名随职责不同：`GetGraphStatistics` 和 Search 带 context；Insert 返回 `(uint,error)` 对象 ID，BulkInsert 返回 `([]uint, []error)`；SaveIndexWithPath 多一个路径参数，内存模式的保存包装直接返回 nil。返回 []algorithm.SearchResult 的查询方法还区分 `SearchValidated` 与接受可复用返回切片的 `SearchValidatedInto`。`NGT` 是 C 包装接口，不是 agent 的 `service.NGT`；后者处理 UUID、队列和图外映射，两条接口不在同一层。C 接口提供的是对象编号，而不是校验副本的文档编号。

从这张表看，索引句柄的 `NGTIndex`、`NGTObjectSpace` 与被借出的错误容器承担不同责任。池交给某次调用一个可写错误缓冲；图与对象区伴索引到关闭；`mu` 和 `smu` 协调读写者与排他窗口。理解这个结构要先看生命周期，而不是把全部指针套用同一把锁。

### 构造失败和成功各走哪条清理路线

`gen` 的局部命名返回值 `err` 被 defer 检查，创建途中失败时调用 `n.Close()`。属性在 `setup` 返回后被 `defer C.ngt_destroy_property(n.prop)` 安排到函数退出，因而新建或加载共用这一份回收路径。打开索引的数据从 `open` 到 `loadObjectSpace` 分几步获取，若中途失败，已取得句柄会由 Close 与守卫处理，而不是继续允许调用核心。统计或对象区指针不可用时方法按现有 guard 报错，维持句柄及持有锁的边界。这里没有“任意一个 CAPI 调用失败后，所有字段都自动回滚”的通用机制；哪些前置字段已定、哪些整理动作能执行，要逐项看构造顺序。

### 结构体背后的查询数据与返回值

搜索用 `C.NGTObjectDistances` 表示临时结果句柄，返回给上层的 `[]algorithm.SearchResult` 是带 ID、距离及可选 Error 的 Go 条目。对象区取回的向量值来自 NGT 存储，原指针不得跨过释放窗口继续用。统计又分 `NGTGraphStatistics` 与 Go `GraphStatistics`，直方图在 Go 侧各有切片长度。三类响应都由同一层翻译，但它们的 C 所有权与返回后的可变性不相同。

### 单次请求中哪些字段会被联读

预校验读取 `dimension`、`objectType`；图查询还从 `radius`、`epsilon` 取得默认参数，把大小作为 C 查询调用参数。保存读取 `idxPath` 和 `inMemory` 决定要不要发 CAPI 保存调用。读对象用 `ospace`，写检索图用 `index`。关闭持有 `smu`、`mu` 并清空这些句柄。以上字段不是每步全部读取，例如统计使用 `ces` 限定边大小，构造期属性则装在 `prop`。字段同名时也要注意范围：`dimension` 在 Go 与属性都有，读出 C 的索引维度时要同步写回 Go。

### 从入口预约的资源与从出口释放的资源

错误对象在执行前从 `epool` 获取，结束后在失败、成功等路径各自还池。关闭索引时图句柄、对象区和属性句柄一起被置空，这里并没有同步销毁它们各自过去的内容到 Go 内存。搜索的 `NGTObjectDistances` 是单次临时对象，转换成 `[]algorithm.SearchResult` 后才交给调用者；临时对象销毁与 Go 值不再有关联。读对象取回指针可能指向对象区或一组独立 C 字节，前一类要趁锁复制，后一类还要释放分配。统计的 C 对象有 valid 标记，只有无错误时才能读并 free；与之不同，Go 统计中几个直方图切片只拥有读回的内容。

<figure class="wiki-viz" data-viz="vald-ngt-struct-layout" data-kind="struct-layout" data-title="ngt 结构体：句柄、参数、借出错误对象的池和并发对象"></figure>

## 怎么实现的

### 启动链：先创建属性，再确定加载或新建

`gen` 先给 `n` 分配并建立 `mu`、`smu` 和 `group`，错误清理用 defer 调 `n.Close`。`setup` 把 `epool` 的工厂设定为 `newNGTError`，`gen` 调用 `setup` 初始化 `epool` 的工厂并创建属性。属性句柄为空时，它把借出错误对象得到的消息包成 `ErrCreateProperty` 返回；成功还池，随后 `gen` 才安排属性销毁。`loadOptions` 依次应用默认选项和传入选项，把反射方式包装的关键选项错误返回，普通选项问题则告警或调试记录。选项回调里也可能向 C 属性设置失败、再借错误对象读消息；这种失败与打开索引后读维度失败发生在不同阶段。

### 选项把同一参数写进两个地方

`WithDimension` 先验证范围，再向 `n.prop` 设维度；如果调用 C 设置失败，用 `newNGTError` 对 C 消息分层包装；成功后把 `n.dimension` 同步写为 C.int32_t。`WithObjectType` 对 Uint8、HalfFloat 等调用不同 `ngt_set_property_object_type_*`。默认构造顺序还包括 index path、搜索半径、epsilon、poolSize、creation/search edge size、float 对象类型、L2、BulkInsert 块大小和错误池限制。一些只在 C 属性内部生效，一些 Go 层也直接使用。默认 dimension 取算法最小维度而最终值可由调用者覆盖；NGT 路径、属性、对象区域之间连接靠构造。

### 新建和打开：共享 `gen`，使用不同 C 句柄入口

`create` 构造 `C.CString(n.idxPath)`，在 smu 下借错误对象。非内存模式用 `ngt_create_graph_and_tree(path,n.prop,ne.err)`；零返回即读错误。随后会立刻 `ngt_save_index` 落初始化文件，内存模式用 `ngt_create_graph_and_tree_in_memory`，只检查返回句柄。`open` 先用 `file.Exists` 确认持久索引路径，再按路径赋 `n.index = C.ngt_open_index(path,ne.err)`，之后由 `ngt_get_property(index,n.prop,ne.err)` 读回索引属性并更新 `n.dimension`；值 `-1` 表示读取失败，会转成 Go 错误。因此加载阶段获取维度的来源是文件中的索引。`gen` 的公共尾段 `loadObjectSpace` 调 `ngt_get_object_space(n.index,ne.err)`，这个句柄不拥有整个图，只指向对象区。

### 构造中途退出也依赖分步资源

`gen` 用延迟清理，在选项或其他步骤失败时调用 `n.Close`。属性由单独 `defer C.ngt_destroy_property(n.prop)` 在退出时归还；若创建属性就失败，后面的测试不会访问未取得的值。对象区是索引句柄成立后才取得的，因此清理不能盲目假定三者同时有效。`loadOptions` 对关键选项失败会返回，其他选项的失败按照可忽略规则记录；真正从选项中写进 C 属性的错误不靠调用者重试。这些构造顺序告诉我们初始化成为可用实例以前，哪些释放动作可以执行。

### Go 浮点数组的持有与插入路径

`Insert` 先比较 `len(vec)` 与 `n.dimension`，用 `algorithm.HasNaNOrInf` 拒绝非有限浮点，失败在进入 CAPI 前就返回。之后创建 `runtime.Pinner`，只有在长度非零时 `Pin(&vec[0])`，锁定底层数组并取得 C 浮点地址 `cvec`。写锁 `n.mu.Lock` 护住 `ngt_insert_index_as_float`，返回零的对象 id 视为错误；成功则把错误对象还池、递增 `cnt`。解锁并取消 Pin，再返回。对象 id 是底层内部标识，UUID 到 oid 的映射在 agent 的另一层。`InsertCommit` 再顺序调用 `CreateIndex`、`SaveIndex`，某步失败时前一步产生的状态可能保留。

### 搜索热点和溢出时保持两条返回路线

这里首先看尺寸、数值和输出缓冲怎样配合，再进入跨语言调用。`searchInto` 把请求 size 下限归零；非 linear 模式若显式给出零半径或零 epsilon，才补默认值。请求大小超过 `stackSearchResultCap` 即转 `searchSlow`。否则 Go 用 `stackIDs`、`stackDists` 作为两个固定容量的栈数组，调用 `vald_ngt_search_float`。这个 inline 函数先初始化总数、对象数、失败位置等输出，再创建临时结果集，按 linear 参数调用对应搜索。C 函数读回结果后销毁结果集；如果给出的数目超过容量，Go 再接 `searchSlow`，不把容量误当返回上限。

<figure class="wiki-viz" data-viz="vald-ngt-error-branches" data-kind="flow-chart" data-title="NGT 边界的分叉：C 调用、错误对象、结果集和关闭状态各有条件"></figure>

### C 结果为零、局部失败与 Go 空结果

`searchInto` 如果 C 返回 false，先 `newGoError(ne)` 返回。结果大小零时也先看错误字符串；无 C 错误而 `nobj == 0`，返回 `ErrSearchResultEmptyButNoDataStored`；否则 `ErrEmptySearchResult`。结果非零则 Go 侧检查 `ctx.Err`。inline 函数已把小结果的总数、id 与 dist 放在栈缓冲里，Go 据此判是否需要回退至 `searchSlow` 再转换到结果切片。当 `badIdx >= 0`，它把该索引对应的 C 错误对象文本取出，存入相应 `SearchResult.Error`；其余项正常取值。这种逐项错误与整个 search 返回 false 不是同一种返回形状，inline 路径中先对 C 返回的记录做数值读取，读完后再销毁结果集。`searchSlow` 的 `toSearchResultsInto` 使用类似方式处理结果条目，从 C 结果状态中读总数并逐项检查 id 与 distance 是否同时为零。

### 慢查询的可释放结果集

`searchSlow` 用 `ngt_create_empty_results`，失败读错误；其搜索函数参数略有不同，返回一个 `C.bool`。它用读写锁的读侧锁住 NGT 索引，向量非空时先 `Pin(&vec[0])`。线性分支用 `ngt_linear_search_index_as_float`，近似分支用 `ngt_search_index_as_float`，两者的参数集合不完全一样。搜索结束后先解锁，再对非空向量调用 `p.Unpin()`。若 ret 是 `ErrorCode`，先 `ngt_destroy_results(results)` 再映射 Go 错误；成功则 `toSearchResultsInto`，随后同样销毁结果集。返回值保持独立的 Go 切片，C 的结果对象在函数退场前清理。与 inline 栈缓冲函数相比，它有额外结果分配和逐项 C 读回，但能处理请求结果不受固定栈容量约束的情形；是否改走它取决于请求的 size，而不是图里有多少条匹配。

### 图统计：建好 C 结构之后给 Go 值并销毁原结构体

`GetGraphStatistics` 调 `getGraphStatistics(ctx,m,10)`，经 `group.Do` 合并同键请求，成功结果可以共享返回值，失败的调用则按 `cnt` 限制再试，统计未就绪错误不再重试。worker 先拿 `smu`，阻止建索引或保存介入，再持 `mu.RLock` 执行 `ngt_get_graph_statistics(index,mode,n.ces,ne.err)`。模式 `NormalStatistics` 传 `'-'`，`AdditionalStatistics` 传 `'a'`。安全包装捕捉 panic，两个锁在作用域退出时释放。锁覆盖整个 C 调用和读回前的阶段，然后才释放图的读锁；`smu` 则在 deferred 解锁时归还。C 返回后先 `newGoError`，如果错误对象里有消息，直接返回，**不能访问或 free** 可能未初始化的 C 统计对象。无错误才用 `defer ngt_free_graph_statistics(&cstats)` 处理统计对象。`!cstats.valid` 时返回 nil stats 和 nil err；有效才 `fromCGraphStatistics`。转换后 `IndegreeCount`、`OutdegreeHistogram`、`IndegreeHistogram` 三个切片各有来自 C 统计对象的长度，Go 逐个拷贝对应数值，因此后续销毁 C 对象不会清空 Go 统计。调用方得到的图表数据已是 Go 值，分析方还应检查 `Valid`，不用把空对象当作空图的证明。

这一段中统计的上下文管理、输出所有权和错误检查顺序可以对照保存来读。`saveIndex` 在进入 C 调用前先把 Go 路径转成 `C.CString`，在持久模式下用 `defer C.free` 释放这段字符串内存；随后持 smu 与图的读锁，若句柄未取得则提前报关闭，否则调用 `ngt_save_index`。保存成功还回错误对象，返回错误时则读错误消息。两种资源名字里都有指针，但路径字符的释放是 Go 包装生命周期，保存结果和图的长生命周期不是同一回事。

`CreateIndex` 也先持 smu，再持 mu 写锁调用 `ngt_create_index`；如果传入的 poolSize 为零，Go 层会选择该结构的 poolSize。它的成功标记、错误容器及原子状态计数更新只说明本次构建调用返回，外部仍可能按调用约定安排其它控制动作。重入与并发由锁、上层调度和 C 状态约束，并非只靠一个 `bool` 结果就能判断。`ctx` 用于 singleflight 协作与取消等待，源码没有把它传入 C 遍历；取消待遇与已开始的统计调用是两件事。

### 移除、读取向量：复制边界与 C 所有权

`Remove` 在 write lock 下调 `ngt_remove_index(index,id,ne.err)`，以 ErrorCode 判断，成功才 `cnt.Add(^uint64(0))`；这只是计数器，不代表所有更高层映射都清完。`GetVectorInto` 对 Float 对象用 `ngt_get_object_as_float` 取得存储指针，必须在读锁仍持有时复制到 Go 元数据池或新数组，因为在锁释放以后另一个 Remove 可以回收 C 对象。HalfFloat 用 `ngt_get_allocated_object_as_float` 得独立分配的副本，复制后在 C.free；Uint8 在锁下遍历值把它转为 `float32` 填到 Go 切片。三型共用 `allocVec` 决定复用 dst 或分配，但各自的所有权不同。`HasVector` 按对象类型映射三种 CAPI 探测，如果 C 返回 nil，对照对象类型走 `newGoError`：返回信息是非空 `NGTError`，空字符串则是 nil。存在时还池并返回 true。半精度探测路径得到单独分配指针时，也是在对应的成功分支调用释放动作。这里不必把 `ngt_get_object_as_float` 的指针复制成新向量，因为接口只报告是否存在；比较 `GetVectorInto` 就能看出同一对象区可以用不同 CAPI 消费，不必复制就能回答的问题比取回内容便宜。

### 错误对象生命周期：池归还、字符串复制和清理

`newNGTError` 创建 `ngt_create_error_object` 结果，`destroyed` 为零，并设 `runtime.SetFinalizer` 在回收时 `close()`；`close` 通过 CompareAndSwap 保证实际 C 销毁最多一次。`GetErrorBuffer` 先从池拿，缺则创建；`PutErrorBuffer` 是归还。`newGoError` 调用 `C.GoString(ngt_get_error_string(ne.err))` 把文本复制成 Go 字符串，然后 `ngt_clear_error_string` 清错误容器，归还缓冲；非空文本生成 `errors.NewNGTError`。因此返回 Go 错误时，C 缓冲可以再次用于别的调用，Go 的字符串不会悬空；错误的空文本返回 nil 可用来判断 C 是否真的报错。CAPI 每次借还都有明确路径，不能靠 Go GC 自动清掉错误消息；对象池与单次调用各自保管的是引用，不是把同一个 C 错误对象分给并发线程。

### 关闭锁序和句柄状态

`Close` 对未初始化两把锁的 `new(ngt)` 直接返回；否则先锁 `smu` 再锁 `mu`，等待在途搜索、插入和移除完成。`n.index != nil` 时调 `ngt_close_index`，再把 `index`、`prop`、`ospace` 一起清零。后续 nil guard 在持有锁时检查句柄。`CloseWithoutSaveIndex` 只是调用它；C 的 close 不保存索引。`Close` 的锁序避免在途 C 读写使用已经释放的对象。调用返回后，不允许把旧句柄继续交给新的 C 调用。

### 版本适配由这一层承担

`ngt.go` 的多行 C 预处理声明包含 `<NGT/Capi.h>` 和本地 `vald_ngt_search_float`，Cgo 的 LDFLAGS 引用 `-lngt`；上层服务的方法没有直接拼 C 返回字段，Go 结果由这一层填。`NGTGraphStatistics` 的字段名和 NGT 版本绑定，`ngt_set_property_object_type_*` 也由 Go 选项引用。因此换 NGT API 时应先改 C 类型映射、C 辅助函数、返回值或参数的实参约定；上层的 `NGT` 接口对象是适配后的使用边界。Cgo 声明影响构建，本页没作编译或运行验证，只按可见源码说明边界。

### 可由测试读出的不变量

`ngt_test.go` 的 `TestNGT_closedIndexGuards` 覆盖关闭后保存、读向量等受 guard 路径的 `errIndexClosed`；`TestNGT_CloseIdempotent` 检查重复 Close 和无初始化对象；`TestNGT_CloseWaitsForInFlightReader` 用持有读锁和释放后再返回验证等待；`TestNGT_GraphStatisticsWaitsForWriter` 检查统计不能越过写锁；`TestNGT_SearchLargeRequestedSizeUsesSearchSlow` 验证大请求结果的慢路径。`TestSearch_emptyResultAfterLoadWithStoredData` 区分装载后的空搜索结果。这些测试检验的边界并不全是一个原理：CAPI 所有权（结果释放、错误对象）、Go 锁调度和接口返回约定各自应分开。

## 一次操作里数据怎么变

以 `New(WithDimension(4), WithIndexPath(dir))` 新建浮点索引为例：`gen` 由属性生成句柄，选项将默认和自定义配置中的维度写入 C 属性及 `n.dimension`。走 `create` 分支时，非内存模式把初始索引写到磁盘，然后对象区句柄存入 `n.ospace`。`Insert` 成功会返回大于零的对象 id、递增 `cnt` 并归还借用的错误对象；图的重建由后面的 `CreateIndex` 单独触发。若错误对象中有 C 消息，`newGoError` 会复制文本，清空并归还容器，Go 错误随后与 C 缓冲分离。

若用 `Load` 打开旧索引，`open` 先取得 `ngt_open_index` 句柄，再通过 `ngt_get_property` 读回实际维度。索引打开失败不会把无效句柄写入字段；若取得属性后又失败，defer 的 `n.Close` 按已取得的句柄清理资源。失败清理与正常关闭使用同样的空句柄判断，成功路径则继续 `loadObjectSpace` 取得对象区。加载已有数据不调用 `Insert`，所以 Go 的 `cnt` 不与磁盘上的对象总数自动相等。

读取路径也有同样的所有权区别。`GetVectorInto` 的 Float、HalfFloat、Uint8 三型分别通过不同的 CAPI 取得存储向量：Float 的返回指针可以直接读，但必须趁持锁时复制出来；HalfFloat 得到新分配的 C 内存，复制后再 `C.free`；Uint8 被逐个转为浮点值。三者最后都返回由 Go 管理的数组，原 C 指针不逃逸到返回路径。`HasVector` 只查对象存在性，不需要复制整个向量，其查询入口同样是 `n.ospace`。

错误对象在单次调用开始前借出，到 `newGoError` 读出文本、清空字符串并归还，或在成功路径直接归还。它不在错误Go值的生命周期内继续存在；Go 错误转为普通字符串后可保留。搜索的 C 结果对象则在返回前销毁，对象区向量在 copy 后脱钩。三件事的清理时间不同：有的是调用边界、有的是函数退场、有的是索引关闭。理解这些先后，排查 slice 是否仍与 C 内存共享以及统计结果是否会随图变化，就不必依赖猜测。

`GetGraphStatistics` 会把 C 的直方图转为 Go 切片，转换前持有图读锁并安装 C 统计对象释放，转换结果在函数返回后也不再依赖那块 C 数据。这不妨碍另一轮图写入让未来的统计发生变化：这里的生命周期和快照读取是两个不同话题。当时借用的 C 错误对象由 `newGoError` 清空并归还池，Go 错误中的消息已是独立字节序列，不再指向 C 缓冲。

请求 k=200 时，`searchInto` 的 size 超过 `stackSearchResultCap`，直接进入 `searchSlow`，用 `ngt_create_empty_results` 得到 `C.NGTObjectDistances`。Pin 使输入数组在 C 调用阶段不移动；读完 C 数据，`toSearchResultsInto` 按结果大小使用传入的 `dst` 或新分配的 []algorithm.SearchResult 赋值，随后调用 `ngt_destroy_results(results)`。C 的临时结果集销毁后，调用者持有的是独立 Go 数组。若 Go 调用者通过 `GetVectorInto` 复用 dst，它也是在锁保护期间复制对象区内容。

<figure class="wiki-viz" data-viz="vald-ngt-search-through-cgo" data-kind="trace-path" data-title="浮点搜索跨过包装层：准备、C 调用、复制和释放的先后"></figure>

## 关键取舍

- 封装让类型层简单，但边界很多。Go 接口让上层不懂 `NGTIndex` 底层指针，错误对象、图索引和对象区各有不同的初始化与清理；小 query 的固定数组省去一次堆分配，大 query 则另用结果集，以便转换大结果。
- 锁按 C 访问需求分配：搜索共享读锁但在调用期间使用 Pin 固定输入地址，构建和保存互斥，图统计读侧也排除插入、移除。C 调用依旧要在调用期间确保指针在内存中，Pin 和 Go 锁解决的不是同一个问题。
- 复制是安全的边界选择。Float 对象区从 C 取回时紧贴读锁，HalfFloat 在 C 分配后复制再释放，Uint8 转为 float32；这防止 C 内存寿命传到 Go，但带来复制成本。没有直接公开这块可修改的 unsafe 切片。
- 错误消息先转为 Go 字符串并由调用方持有；C 缓冲经清空与还池后，可以供另一请求使用，不应保留并修改旧缓冲的地址。统计结构只有在 C 未报错时才须安装释放动作，废止次数与对象所有权各自遵守 CAPI 约定。

## 边界与常见误解

1. **“ngt 结构体里的线程池是图构建线程池”不对。** 代码里的 `epool` 是 `sync.Pool[*ngtError]`，限制 `epl` 是错误缓冲池状态；图属性中的线程池字段通过 `NGTProperty` 交给 C，不存在把 Go worker pool 当 NGT 建图选项的依据。
2. **“所有 CAPI 调用都先检查空句柄”不对。** 保存、向量读取、属性与 HasVector 等路径有具体 guard；搜索、移除等路径可能把句柄直接传 C。关闭行为取决于具体方法、锁与 C 库处理，不能假设一个统一 wrapper。
3. **“结果为空就等于 C 返回错误”不对。** `nobj == 0` 且 C 无错误时搜索返回 `ErrSearchResultEmptyButNoDataStored`，与服务层的忽略条件关联；普通每项错误可以由 `badIdx` 填入单独结果元素的 Error 字段，而整次调用仍会带非 nil 数组。
4. **“拿到 C 指针后可以收藏做异步读取”不成立。** `GetVectorInto` 在写锁能回收存储前完成复制；HalfFloat 的临时指针需要 `C.free`；搜索临时结果集在转换步骤当下已复制到 Go 值后销毁。超出这种所有权窗口的 unsafe 指针不受 Go GC 管理。
5. **“统计遍历能被 context 直接中断”不成立。** context 用于 singleflight 协调与取消等待，但源码只是通过 `n.mu.RLock` 进入 C 调用，没有传递 context 给 C 遍历。统计返回的 Go 直方图已独立于随后销毁的 C 统计对象；`cstats.valid` 不是一个 C 错误字符串，它可以为假而没有 Go 错误返回。
6. **“同一个 NGT 安装即可随便升到新底层”被过简。** 新版替换 CAPI 名称、尺寸或生命周期时，这一层的 Cgo 调用与转换必须同步修复；上层能保住 Go 接口形态并不等于二进制/ABI兼容。


## 源码落点

- `internal/core/algorithm/ngt/ngt.go`：`NGT`、`ngt`、`ngtError`；`gen`/`setup`/`create`/`open`/`loadObjectSpace`，`Insert`/`Search`/`searchInto`/`searchSlow`、`toSearchResultsInto`、`GetVectorInto`、`newGoError`、`GetGraphStatistics`、`Close`。
- `internal/core/algorithm/ngt/option.go`：`Option`、`defaultOptions`、`WithDimension`、`WithObjectType`、`WithIndexPath` 与其它类型选项。
- `internal/core/algorithm/ngt/ngt_test.go`：`TestNGT_closedIndexGuards`、`TestNGT_CloseIdempotent`、`TestNGT_CloseWaitsForInFlightReader`、`TestNGT_GraphStatisticsWaitsForWriter` 等。
- `internal/errors/ngt.go`：`NGTError`、`NewNGTError`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`internal/core/algorithm/ngt/ngt.go` 的 Cgo 声明与 Go 转换、`option.go` 默认值和选项实现。
- [NGT 项目](https://github.com/yahoojapan/NGT)：底层图索引与 CAPI。版本的具体 ABI、函数签名与所有权以构建时所用 header 和库为准。
- [Go 文档：Cgo 与 runtime.Pinner](https://pkg.go.dev/cmd/cgo)：跨语言指针、分配与内存存活约定；本页描述的是 Vald 包装层选择的不变量。
- 同项目：[agent 搜索错误分类](f44-agent-grpc-search-error-mapping.md) 与 [Flush 与索引重建](f42-flush-and-regenerate.md)，分别看更高层状态和句柄替换。

## 与主核 / AI 的关系

这里的封装让近邻图引擎变成进程内的普通 Go 对象，Vald 的 agent、KVS 映射、刷新、索引管理和存储各有自己的层次；`ngt` 不负责 uuid 与副本一致性，也不替上层选择内存或磁盘策略。AI 检索服务看到 Go 切片、距离与错误，性能代价可能来自 C 图遍历、临时结果集分配、Go 到 C 复制、持锁等待等不同位置，不能仅根据 CAPI 名称归因。学读这个边界的方法是追着所有权走：谁能借错误对象、谁释放结果、谁能复制向量、哪个句柄与锁对应。搞清这些再谈参数调优或换底层版本，才不会用 unsafe 引用换来内存错误与难定位的竞态。
