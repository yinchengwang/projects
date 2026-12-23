---
project: vald
feature: faiss-search-k-bounds
title: searchK 上界钳制：把客户端给的 k 压到索引规模与 int32 上界以内
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/faiss/service/faiss.go
    symbols: [faiss, Search, searchK, toSearchResponse, Len]
  - path: pkg/agent/core/faiss/service/faiss_test.go
    symbols: [Test_searchK, Test_faiss_Search_capsK, searchKCore]
  - path: internal/core/algorithm/faiss/faiss.go
    symbols: [Search, toSearchResult]
  - path: internal/core/algorithm/faiss/Capi.cpp
    symbols: [faiss_search, faiss_search_ivfpq]
  - path: pkg/agent/core/faiss/handler/grpc/search.go
    symbols: [Search]
  - path: apis/proto/v1/payload/payload.proto
    symbols: [Search, Config]
---
# searchK 上界钳制：把客户端给的 k 压到索引规模与 int32 上界以内

## 先讲个场景

一个调用方在请求配置里填了 `num` 很大的值，比如希望“尽量多返回一些邻居”。Faiss 核心在真正执行近似搜索之前，会按 `k*nq` 一次性分配标签数组与距离数组。如果服务层把客户端给的 `uint32` 原样交给核心，那么一次查询就可能被要求分配上百 GB 的空间，进程还没算出一个近邻就已经被内存耗尽了。另一方面，FAISS 无论如何也返回不了比索引里已有向量更多的邻居，多出来的槽位只会被填成 `-1`，在转换阶段被丢掉。所以“把 k 压到一定上界以内”既不会改变结果，又能挡掉这类问题。顺带一侧，查空库是一个常见冷启动场景：用户刚把服务拉起来，索引里一条数据也没有，客户端照样会发带 k 的查询。如果这时封装层把上界算成零，核心会把请求当作参数错误；封装层给出的不是零，而是一个最小合法值，让核心照常走完流程再把“没有结果”上报。这一页要看的是 Faiss 服务层的 `searchK`：它怎么算这个上界、为什么上界还夹了一个与索引规模无关的固定值、空库时哪条分叉生效、以及同一条路径上 `nprobe` 的默认值在哪一步补上。

## 一句话职责

`searchK` 是 Faiss 服务层的一个纯函数，把客户端的 `k uint32` 与一个规模 `n uint64` 组合成传给核心的 `int`：取两者较小值，对 `n` 先取 `max(n,1)`，最后与 `math.MaxInt32` 再取一次较小值。调用点 `Search` 在把 `nprobe` 的零值抬成 1 之后调用它，然后在核心返回后由 `toSearchResponse` 把内部标签翻译回 UUID。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-faiss-searchk-curve" data-kind="curve-plot" data-title="请求 k 与传给核心的 k：索引规模 n=10 时曲线在 10 处走平"></figure>

这条曲线就是 `min(uint64(k), max(n, 1), math.MaxInt32)` 的画法。横轴是客户端给的 `k`，纵轴是送进核心的值。只要索引非空，曲线先沿对角线上升，到达 `n` 后变成一条水平线：请求 100 个邻居和请求十亿个邻居，对核心来说都是“要 10 个”。原因是核心只对索引里确实存在的邻居给出非负标签，其余槽位在 `toSearchResult` 里遇到第一个负标签就截断。因此从结果角度看，上界取 `n` 是等价的。

第二段平台在 `math.MaxInt32`，它和索引规模无关，是为“索引真的很大”准备的。核心的 `Search(k, nprobe, nq int, xq []float32)` 把 `k` 和 `nq` 都先转成 `C.int` 再调用 `faiss_search`，转换安全的上界就是 32 位有符号整数能表示的最大值。如果索引本身有超过 2^31-1 条向量，而客户端又要求那么多邻居，`n` 这一档不会起作用，固定上界会兜住。

## 数据结构长什么样

理解 `searchK` 先要知道传进来的两个量各自是什么类型、从哪来。客户端的 `k` 取自 gRPC 请求的 `payload.Search_Config.num`，在 proto 里声明为 `uint32` 且带 `gte = 1` 的校验规则；`grpc` 处理器直接把 `req.GetConfig().GetNum()` 转给服务层的 `Search(k, nprobe, nq uint32, xq []float32)`。也就是说，服务层签名的 `k` 在最坏情况下可以接近 `math.MaxUint32`。服务层内部对标量另有约定，见下表。

| 量 | 类型 | 来源 | 进入钳制前的可能范围 |
| --- | --- | --- | --- |
| `k` | `uint32` | 调用方的 `Search` 参数，gRPC 路径取自 `config.num` | 0（绕过 proto 校验直接调用）到 `math.MaxUint32` |
| `n`（索引侧） | 调用点先算出 `max(f.Len(), atomic.LoadUint64(&f.icnt))` 传作 `uint64` | `Len()` 是 `f.kvs.Len()`，`icnt` 是插入计数 | 0 到 `math.MaxUint64`，实际上是一条原子读与一段长度读 |
| `n`（函数参数） | `uint64` | 即上一个量的值 | 同上 |
| 结果 | `int` | 核心 `Search` 的第 1 个参数 | 1 到 `math.MaxInt32`（`k=0` 时是 0） |

注意 `n` 不是直接传原始长度：调用点取 `f.Len()` 与原子计数器 `icnt` 的较大者。`Len()` 返回 `kvs.Len()`，也就是映射里现存的对象数；`icnt` 是已分配过的插入编号计数，它在重放删除队列、清掉映射之后不会倒回；只有加载或初始化终于成功后，`load` 末尾与 `initFaiss` 等路径会经 `resetTrainState` 把它清零并重新开始。两者在这个调用点被放在一起取较大值，是因为删除会先让映射变小，而核心里的标签不会立刻回收，计数器至少记着上一次分配到了哪里。这个更大值作为上界只会偏保守：它比实际需要的大时钳制不生效，落在请求 k 与真实条数之间时也不会改变“核心能给出多少条”。有一个细节值得留意：由于单个查询在核心侧只产生一批标签，而服务侧把每个内部标签映射回 UUID 时还要再查一次 `kvs`，所以上界与映射当前大小之间的微妙差额只影响“多算几个空槽”，不会影响最终哪些结果出现、以什么顺序出现。

再看查询侧的数组。`xq []float32` 是压平的查询矩阵，长度必须是 `nq*dimension`；核心在分配标签与距离前先核验这一点并检查其中没有 NaN 或 Inf。`I` 与 `D` 各是 `k*nq` 个元素，前者是内部标签（转换前是 `int64`），后者是距离（`float32`）。`k` 由 `searchK` 封顶，`nq` 与 `nprobe` 在服务层没有进一步限制，三者都由同一个 `uint32` 窄化成 `int` 后传给 C。这就是为什么写边界说明时必须把“钳制 k”与“钳制全部整数参数”分开：函数只对第一项负责，其余两项在现有处理器路径上是调用方给的小值。查询结果数组里第 i 个查询的槽位范围是 `[i*k,(i+1)*k)`，所以截断标签时按的是单个查询内首个负标签的位置，而不是把整张表粗粗裁短；这部分在 `toSearchResult` 里对一个已展开的列表完成。

## 怎么实现的

### 钳制函数的三个输入

`searchK` 只有一行：`int(min(uint64(k), max(n, 1), math.MaxInt32))`。第一个 `max(n, 1)` 用 `uint64` 的 `n` 与无类型常量 1 求较大值，保证上界至少是 1。第二个 `min` 是三参数取最小，`k` 先被扩成 `uint64` 再与另外两个比较。最后的 `int(...)` 在 64 位平台上能装下 `math.MaxInt32`，不会溢出。把 `int` 转回去有意义：核心接口的 `Search` 参数就是 `int`。

### 为什么索引为空时上界是 1 而不是 0

当 `f.Len()` 与 `icnt` 都是 0，`max(n, 1)` 让上界变成 1。客户端无论给多大的 k，核心收到的都是 1。这看似让空库查询“向核心要 1 个近邻”，实际是让核心走完一次正常的参数检查：核心 `Search` 在 `k <= 0 || nq <= 0 || len(xq) == 0` 时直接返回参数错误，如果上界取 0 会把一次正常请求变成错误。取 1 后核心照常执行并对空索引返回空结果，服务层 `Search` 在 `errors.Is(err, errors.ErrSearchResultEmptyButNoDataStored) && f.Len() == 0` 时返回 `nil, nil`，到处理器层被映射为 `NotFound`。测试 `Test_searchK` 的用例 `empty index still searches with k=1` 覆盖了这一格。

<figure class="wiki-viz" data-viz="vald-faiss-searchk-branch" data-kind="flow-chart" data-title="两条分叉：索引为空按 1 算，其余按规模算，最后都被 int32 封顶"></figure>

### k 为 0 时不会被抬成 1

同一组测试里还有 `k=0 stays 0 (rejected by core)`。`min(0, ...)` 是 0，函数不把客户端给的 0 修正成 1。这样“下界兜底”与“上界兜底”就分开了：`nprobe` 的零值在调用点被抬成 1，而 `k` 的零值留给核心判成非法参数。`Search` 的调用顺序是：先检查 `f.IsIndexing()`，再补 `nprobe`，最后才计算并调用核心。若索引正在建，无论 k 多大都先返回 `errors.ErrCreateIndexingIsInProgress`，不会走到钳制。

### nprobe 的默认值补在调用点

`nprobe` 为零时在 `Search` 内被设为 1。这个值随后按 `int(nprobe)` 直接送给核心，没有另外的上界钳制，也还没有按 `nlist` 截断。核心 `faiss_search_ivfpq` 每次调用构造独立的 `faiss::SearchParametersIVF`，设置 `params.nprobe = nprobe` 再执行搜索，因此这里传下的值是一次查询的聚类桶探测数。它与 k 不是一回事：k 决定取多少个近邻，nprobe 决定为了找这些近邻要扫过多少个倒排桶。`nprobe=0` 若不补，就要靠 FAISS 自己解释零值，服务层选择自己给出一。

### 核心侧如何验证上界确实有用

核心 `Search` 拿到 `k` 后，第一件事是生成 `I := make([]int64, k*nq)` 与 `D := make([]float32, k*nq)`，在持有读锁前就分配好。`k*nq` 是内存开销的真正来源：它同时随 k 与批量查询数 `nq` 增长。服务层 `Search` 目前由各个单查询处理器以 `nq=1` 调用，但核心的签名允许 `nq>1`，钳制对两者都只作用于乘积的第一个因子。

<figure class="wiki-viz" data-viz="vald-faiss-searchk-grid" data-kind="matrix-grid" data-title="分配量 = k × nq；k 由 searchK 钳出，nprobe=0 在进核心前变成 1"></figure>

### 测试里的替身说明了预期

`Test_faiss_Search_capsK` 用一个记录收到的 k 的 `searchKCore` 替身，`f.icnt` 设为 3、`fmap` 与三条 `kvs` 记录对应，然后以 `math.MaxUint32` 作为 k 调 `f.Search`。断言有两条：核心收到的 k 等于 `[3]`，返回的 UUID 是三条记录全量。`Test_searchK` 是一个纯函数表驱动测试，还额外覆盖了 `k` 等于 `n` 时保持不变以及 `n` 为 `math.MaxUint64` 时封顶到 `math.MaxInt32` 两种情形。替身 `searchKCore` 嵌入 `stubCore` 并只重写 `Search`，结果最多给 `min(k, n)` 条，正好模拟了“核心不会返回比索引更多的邻居”。

### 被钳掉的部分在返回路径上如何消失

上界取 `n` 的合理性最终落在 `toSearchResult` 上。核心的 `faiss_search_ivfpq` 调用 `faiss::IndexIVFPQ::search(nq, xq, k, D, I, &params)`，对找不到的近邻写负标签（通常为 -1）。`toSearchResult` 先取 `n := min(k, len(I), len(D))`，然后在遍历中一旦遇到 `I[i] < 0` 就把 `n` 截到 `i` 并跳出，只为前 `n` 个结果构造 `algorithm.SearchResult`。所以即便 `n` 略大于实际向量数，多出的槽位也会被这一段截断，不会把负标签转成 `uint32(I[i])` 之后误当成真实对象。

### 一个值的两次用途要分清

核心的 `Search` 把 `k` 用来分配、也用来决定结果条数上限；服务层 `toSearchResponse` 只遍历核心返回的切片，不再按客户端原始 `k` 截断。客户端要的条数超过索引规模时，最终响应里就是全部可返回的条目。如果以后有人想对核心加法外限制，比如“不管索引多大，单次最多返回 1000 条”，那会改变返回结果，它不再等价于 `searchK` 所做的保守上界。

## 一次操作里数据怎么变

假设索引里有 10 条向量，客户端请求 `k=100`、`nprobe=0`、`nq=1`。进入 `Faiss.Search` 时 `f.IsIndexing()` 为假；`nprobe==0` 被改成 1。调用点计算 `n = max(f.Len(), atomic.LoadUint64(&f.icnt))`，例如两者都是 10，则 `n=10`。`searchK(100, 10)` 走到 `min(uint64(100), max(10,1), math.MaxInt32)`，结果是 10。核心 `Search(10, 1, 1, xq)` 检查参数、确认 `len(xq) == 1*dimension`、确认没有 NaN/Inf 后，分配 `I` 与 `D` 各 10 个元素而非 100 个，持读锁调用 `faiss_search`。如果索引里只有 7 个非负标签，`I[7..9]` 为 -1，`toSearchResult` 在 `i=7` 处截断并返回 7 条。`toSearchResponse` 通过 `kvs.GetInverse` 把 7 个内部 ID 翻回 UUID，响应里就是 7 条结果。整个过程客户端只看到 7 条，内核中也没有留下 100 个槽位的痕迹。

如果此时索引是空的：`f.Len()` 为 0、`icnt` 为 0（`resetTrainState` 在 `load` 后把 `icnt` 清零），`n=0`，`searchK(100, 0)` 得 1。核心分配 1 个槽位，FAISS 返回空结果或带错误码，核心按 `ErrorCode` 返回 `failed to faiss_search` 一类的错误；服务层 `Search` 检查到 `ErrSearchResultEmptyButNoDataStored` 且 `f.Len()==0` 时归为 `nil, nil`，处理器层把它映射成 `NotFound`。这条路径同样没有异常分配。

若客户端给 `k=0`：`searchK(0, 10)` 得 0，核心 `Search` 第一句检查就返回 `invalid k or no query vectors`。服务层把该错误按普通错误记录为 cgo error 后上抛，处理器映射成内部错误。这条和 `nprobe=0` 被自动补 1 的处理并不对称，调用方应把它视为非法参数而不是被钳制。

再看同样的库，但查询向量本身有问题：维度不等于索引维度、或含有 NaN/Inf。这两种情况不在 `searchK` 的管辖范围，服务层 `Search` 先把它们交给核心做参数检查，核心返回 `ErrIncompatibleDimensionSize` 或 `ErrNaNOrInfVector`，包装后的 `Search` 在拿到结果前就已经失败；`nprobe` 的补一与 `searchK` 的调用都没有机会影响它们的走向。所以修改 k 的大小不会把非法查询“修好”，钳制只在参数本身合法、只是条数要得过多的时候起作用。查询向量若通过检查，结果仍由内部标签映射决定：`toSearchResponse` 对每条非负标签调用 `kvs.GetInverse`，映射不到的标签只留下一条警告日志并从结果里消失，不会被当作错误上报，因此结果条数可能少于 k，也可能少于非负标签个数。

把三个场景的数值放在一起对照，就更容易记住每一步改动的是哪个量。索引有十条向量时，请求 k 分别为 5、10、100，送进核心的值分别是 5、10、10；请求把 k 设为 0 时送进核心的是 0；索引为空时，请求 k 无论是 0、100 还是 `math.MaxUint32`，先经过 `max(n,1)` 与 `min` 的组合，得到的结果分别是 0、1、1。可见空库并不会把所有负数或零都变成一，只有上界被抬到一，而 `k` 本身的零点仍然原样穿过取小运算。测试 `Test_searchK` 的表正是按这些边界值写的：小于等于索引规模时保持不变，超过时按索引规模封顶，空索引给一，零保持零，索引规模取 `math.MaxUint64` 时停在 `math.MaxInt32`。在阅读或修改这段代码时，把这张小表当作规格比只读那一行函数更稳妥，尤其是以后有人想调整常数时，先确认每一格是否还成立。

## 关键取舍

- **用上界换精确性。** `n` 取 `max(kvs.Len(), icnt)`，在删除与建索引的中途它可能高估现存的向量数，钳制因此有时不生效；删除后、下一轮生成索引表达式或驱逐之前，它也可能高于实际的已加入向量数，但本函数不会把 k 钳到比 `k` 和 `math.MaxInt32` 更小。这里依赖的是“上界不小于真实条数；若更小则仍不改变 FAISS 能返回的邻居集合”这一判断，而不是对 `ntotal` 的精确读取。
- **不把客户端 k 当可信范围。** 服务层在核心分配之前完成钳制，避免把 `uint32` 到 `int`、再到 `C.int` 的窄化风险外包给更下一层。
- **固定上界是语言互操作要求，不是搜索策略。** `math.MaxInt32` 那一档源于 `C.int` 的宽度；在向量数不超过 `MaxInt32` 的常见部署里它从不生效。
- **`k` 与 `nprobe` 处理不同。** `nprobe` 零值补一，是“不指定就用最小代价探一个桶”；`k` 零值拒收，是“没要结果就不是有效查询”。

## 边界与常见误解

- **清单里的 `Cint` 说法只对了这一层。** `searchK` 封顶 `math.MaxInt32` 是为了保证 `core.Search` 里的 `C.int(k)` 转换不回绕，测试也验证了这一格。但它不保证 `k*nq` 不溢出、也不钳制 `nprobe` 与 `nq` 的 `int` 转换；这些量要以各自的下游实现为准。
- **只挡分配量，不是逐调用配额。** 钳制后的 k、nq、nprobe 都是未按内存额度实施限制的，一个高维、nq 大或者 nprobe 接近 nlist 的请求仍可能很贵。它防的是“客户端给个天文数字的 k”，不是全部查询成本。
- **空库按 1 算不等于空库查到 1 条。** 上界 1 只是让参数合法并进入核心；空索引返回空结果，服务层会把它归一成 `nil, nil`，处理器再映射成 `NotFound`。
- **不是所有路径都调用 `searchK`。** 核心 `Search` 只检查 `k`、`nq` 为正和维度，不限制 `k` 的大小；所以上界是服务层 `Faiss.Search` 的约定。绕过服务层直连核心的调用不会得到这项保护。
- **上界钳制不负责过滤、最小结果数或超时。** 请求配置里的 `min_num`、`timeout`、`radius`、`ingress_filters` 等字段在 gRPC 的 `Search` 处理器里都只是原样带着，Faiss 服务层的 `Search` 只接收 `k`、`nprobe`、`nq`、`xq`，并不看这些字段；其中 `min_num` 由处理器在核心返回后拿来比较实际结果条数，其余字段的分工要看各自所在的层。把 `k` 压下来也不会改变“找到的邻居够不够”的判断，返回结果最后由处理器包装成响应。
- **改动上界会改变行为的方向要先想清。** 把上界降到比索引规模更小，就会让大 k 的请求真的少返回结果；取索引规模而不是一个更小的常数，正是为了让“压 k”看起来只像一次省内存的优化。若要限制单次结果条数，应作为独立策略考虑，而不是顺手改 `searchK`。

## 源码落点

| 路径与符号 | 对应动作 |
| --- | --- |
| `pkg/agent/core/faiss/service/faiss.go`：`searchK`、`Search` | 上界计算、`nprobe` 补零、建索引中拒绝、空索引归一 |
| `pkg/agent/core/faiss/service/faiss.go`：`faiss`、`toSearchResponse`、`Len` | 服务结构体、在线结果逆映射为 UUID、映射长度 |
| `pkg/agent/core/faiss/service/faiss_test.go`：`Test_searchK`、`Test_faiss_Search_capsK`、`searchKCore` | 表驱动上界用例、经服务层验证核心收到被钳的 k |
| `internal/core/algorithm/faiss/faiss.go`：`Search`、`toSearchResult` | 按 k*nq 预分配、参数校验、负标签处截断 |
| `internal/core/algorithm/faiss/Capi.cpp`：`faiss_search_ivfpq` | 按调用设置 `SearchParametersIVF.nprobe` 并调用原生搜索 |
| `pkg/agent/core/faiss/handler/grpc/search.go`：`Search` | 把 `config.num`、`config.nprobe` 交给服务层并映射错误 |

## 参考

- [Faiss 服务的 Search 与 searchK](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss.go)
- [searchK 的单元测试与替身](https://github.com/vdaas/vald/blob/master/pkg/agent/core/faiss/service/faiss_test.go)
- [Faiss 核心算法的 Search 与结果转换](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/faiss.go)
- [C API 中的 faiss_search 实现](https://github.com/vdaas/vald/blob/master/internal/core/algorithm/faiss/Capi.cpp)

## 与主核 / AI 的关系

对向量检索服务来说，一次查询的参数由调用方控制，而底层库的一次按请求的预分配完全由这些参数决定，在边界处把明显不合理的大值压下来，是把单次请求的失败限制在调用方身上而不是放大成全进程的故障。这一页强调的是边界处的保守：宁可让上界宽松一些也不改变任何一条结果，宁可多分配几个注定会被截断的槽位也不在服务层重复计算精确的索引大小。对 RAG 应用而言，k 与 nprobe 的可解释性是调优的依据：k 大而索引小不会多返回结果，nprobe 小则召回受限于扫过的桶数；需要更宽的候选集时应提高 nprobe 或调整索引结构，而不是把 k 填得离谱。这一页只讲 Faiss 服务层的参数定界，与具体模型或语料无关。
