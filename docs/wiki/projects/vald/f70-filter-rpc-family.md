---
project: vald
feature: filter-rpc-family
title: "filter 网关的 RPC 家族：对象入口先向量化，普通入口过滤既有向量，出口距离改写另算"
page_type: feature
schema_version: 2
refs:
  - path: pkg/gateway/filter/handler/grpc/handler.go
    symbols: [server, Search, SearchByID, LinearSearch, LinearSearchByID, SearchObject, LinearSearchObject, GetObject, StreamSearch, MultiSearch, MultiInsert, Flush, Remove, RemoveByTimestamp, Exists]
  - path: pkg/gateway/filter/handler/grpc/option.go
    symbols: [defaultOptions, WithStreamConcurrency, WithIngressFilterClient, WithEgressFilterClient, WithValdClient]
  - path: pkg/gateway/filter/handler/rest/handler.go
    symbols: [Handler, Search, MultiSearchObject, Flush]
  - path: pkg/gateway/filter/usecase/vald.go
    symbols: [sortedUnique, New, Start, Stop, PostStop, PreStop]
---

# filter 网关的 RPC 家族

## 先讲个场景

用户已经把文本变成向量，也有调用方只提供原始对象。filter 网关的服务声明并不允许调用方随便给一个对象却猜出该走哪种方法。普通 `Search` 接收向量并按需执行查询前的滤镜，`SearchObject` 要先把对象换成向量，然后调用该实例的 `Search`。插入和更新也有两种形式：一类给向量，一类要先生成向量。最后，检索结果的距离可以在离开网关闭环前由出口服务替换。

“带 Object 的方法都不做滤镜”和“全部流式接口都不会返回单条错误”都是误解。对象入口在向量化之后复用本层的写或查操作，可能再经过滤；流式接口遇到一条业务错误时把状态放进流回复，同时回传该回调的 err，供流处理器处理，而批量方法会发成多个工作项再收集错误。这三种协议不能对一个具体请求是否进入有方向依赖的过滤链，应看执行到的 helper 与参数，而不是列举名字猜。

## 一句话职责

filter 网关实现 `vald.ServerWithFilter`，按方法编排普通 LB 调用、入口向量过滤、出口改写与 optionally 的对象向量化；一个 RPC 可有一元、Multi、Stream 三种形态，内部沿该方法调用对应的业务入口，而不是用通用数据形态探测选择算法或过滤器。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f70-arch-layers" data-kind="arch-layers" data-title="filter 网关的三条出站依赖：gateway client、ingress、egress，以及各自的调用位置"></figure>

装配时 `pkg/gateway/filter/usecase` 创建三条不同的出站客户端。`client.New` 收 LB 地址，`handler.WithValdClient` 保存它；`ingress.New` 用于 `GenVector` 与向量改写，`egress.New` 用于 `FilterDistance` 与返回向量后处理。三者各自的地址选项、底层 gRPC 客户端和 idle 窗口也不能混作一个地址池。入口现存代码额外把 ingress 的客户端配置地址、`Vectorizer` 和各向量过滤配置合并并排序去重，egress 则将它的客户端配置与 `DistanceFilters`、`ObjectFilters` 合并去重；底层地址表与具体请求还叠加的动态目标并不相同。

`handler.New` 的默认选项也重要：`WithStreamConcurrency(runtime.GOMAXPROCS(-1) * 10)` 定义并发上限的默认值，`WithStreamConcurrency` 只有参数大于一时才覆盖；`WithErrGroup` 只接受非 nil。注入三个客户端的 `WithIngressFilterClient`、`WithEgressFilterClient`、`WithValdClient` 也是非 nil 才设置，不会用缺省客户端顶掉原来的对象。`server` 持有一个注入的 `egress`，用于回复距离和向量；业务数据返还是以调用现场拿到的结果为主，不能把 `s` 当成保存查询的会话。

## 数据结构长什么样

`handler.go` 的 `server` 注册一个带过滤的 Vald 服务，持有 `ingress`、`egress`、`gateway` 与一个 `eg` 错误组。`streamConcurrency` 是整数，既用来创建流处理器，又用来创建多条 RPC 内部的 `NewBoundedFanOut`，因此它不只限制每一条最终 RPC，也限制一批处理任务同时在途的数量。`Vectorizer` 是对象→向量默认地址，具体 RPC 的默认滤镜名单分为 `SearchFilters`、`InsertFilters`、`UpdateFilters`、`UpsertFilters`、`DistanceFilters` 和 `ObjectFilters`；以名字相近而互换字段会绕过应生效的集合。

业务方法的入参/返回形态随 RPC 变化。查询向量用 `Search_Request`，返回 `Search_Response`，里面 `Results` 以 `Object_Distance` 表示；按 ID 的查询用 `Search_IDRequest`。对象检索用 `Search_ObjectRequest`，传入 `Object`、`Vectorizer` 与 `Config`。对象插入是 `Object_Location`，流插入则是 `Object_StreamLocation`；多条方法常用的既有分配是给 `Object_Locations` 的 `Locations` 按请求数组长度预分配。搜索的 Multi 返回各条 `Search_Responses`，流搜索用 `Search_StreamResponse`，其分支为 `Status` 或 `Response`。这些返回值是不同 protobuf 消息，不是所有业务错误都依赖同一层 code/text 字段。

处理入口在用途上是两层：gRPC `server` 有具体方法，REST 包里的 `Handler` 又有一组对应的方法名。REST 被创建后调用传给它的 `vald.ServerWithFilter`，所以对支持的方法，两个入口可到同一个业务方法。不过两者的现有接口覆盖面并不由一张全排列保证：REST `Handler` 列了一些 Object 和 Multi 方法，不包括全部 gRPC 流方法。观察方式、路由层错误编码与底层 gRPC 包装也不能因共用函数而当成完全一样。

<figure class="wiki-viz" data-viz="vald-f70-rpc-matrix" data-kind="matrix-grid" data-title="实际 RPC 的索引表：普通路径、Object 路径和出口处理分别命名"></figure>

`streamConcurrency` 同时是流式单个回调和 Multi 工作项的上限，并不改动底层 gRPC 自己的网络配置。默认由 `GOMAXPROCS(-1)` 乘十产生，调用方可以指定另一个大于一的值；一或非正数不覆盖已有值。这是服务配置的并发预算，不能据这个数反推实际活跃请求数量。

过滤的目标字段、向量字段与回复数组都是按 RPC 定义的强类型协议内容。即便两个请求同样携带一组浮点数，它们也分别放在 `Filter_Target` 配置、待改写向量、待检索向量或返回向量的不同层级里；本层能够把同一种任务复用，并不意味着把所有方法都序列化成同一个外壳。熟悉这一步，才能从字段看出某项是在描述检索对象、检索约束还是返回距离。

失败的调用与成功条目装在不同位置。错误路径的 `status.WrapWith*` 给出可观测码和详情，`ResourceInfo`、`RequestInfo` 等信息由错误框架使用；流中的 `Status` 是 protobuf 回复的一支。REST 请求还会经过 REST 的解析和编码。这几种结构可以指向同一次业务失败，却不是同一份内存对象，也不是同一个物理消息格式。

## 怎么实现的

### 普通查询：先改向量，再改结果

`Search` 先记录方法名和 span，再调 `filterSearchVector`，然后安排归还入口目标，若前面的 filter 返回 err 就退出。下一次是 `s.gateway.Search(ctx, req)`；只有 LB 正常返回，才执行 `s.filterSearchDistances`。因此一次 Search 可以经过默认或本次的 `SearchFilters`、LB，再经过 `DistanceFilters` / `EgressFilters`。不要把“先处理请求”当成处理完请求就不用处理结果；结果距离改写另外一组输入。

`LinearSearch` 保持相同的位置关系，但调用 gateway 的线性搜索选择。`SearchByID` 不调用 `filterSearchVector`，先由 LB 返回，再用结果距离 helper。它源码不是 GetObject → Search 的两段查询，也不是另一种召回质量的推断；这里调用哪个 gateway 方法，才是这个代理层明确选中的搜索路径。`LinearSearchByID` 也类似，改走 gateway 的线性 ByID 方法。普通搜索 Filter 的实际目标都要结合这次 helper 的条件，不为没有注入过滤地址的单独调用承诺隐式默认滤镜。

`filterSearchVector` 对真实查询执行 `c.FilterVector(ctx, &payload.Object_Vector{Vector: req.GetVector()})`，拿到向量再写回 req 的向量字段。它不是每次都调向量化。前端过滤器目标可以配置也可请求指定，多地址按顺序 `Do`，前站成功结果会被下一站继续处理；漏掉中间错误或另开广播取第一条结果，都与客户端源码不同。更高层的 RPC 除非自己重新构造了请求，否则按方法源码复用此 helper 的条件与引用责任。

### 对象查询与写入：先拆对象，再调用本层业务入口

`SearchObject` 先取 `s.vectorizerAddr(req.GetVectorizer())`，没有可用地址则返回 InvalidArgument；经 `ingress.Target` 和 defer `Release`，再调 `c.GenVector(ctx, &payload.Object_Blob{Object: req.GetObject()})`。生成的向量不足以给它任取一个 ID，正常查找只有这一份向量与原 `Config` 被装进新 `Search_Request`，然后 `return s.Search(ctx, ...)`。后者还有一次 Search 自身的入口过滤条件判定和被调用的出口处理。因此“先向量化后立即交给 LB”只是结果上可能只发生这两步的一种具体配置，对源码行为不能省略重新经过 Search 方法的可能性。

`InsertObject` 也先向量化，再新的 `Insert_Request`：其中向量对象带 `Vector` 与 `Id: req.GetObject().GetId()`，另有 `Config`。`UpdateObject` 与 `UpsertObject` 相应新构造 `Update_Request`、`Upsert_Request` 并调各自的普通方法。所以 Object 版本的写入配置除了 Vectorizer，也可能携带普通 Insert、Update 或 Upsert 判定的 Filters 选项。对象服务地址缺失、Target 失败、GenVector 自身失败分别返回不同包装；即使 GenVector 成功，也不能提前保证随后的普通写入口一定成功。对象层不代替 LB 决定一条记录是否严格存在、是否插入、是更新还是 upsert。

`SearchByID` 的专门工具和 Search 的普通入口相邻排列，但读源码的方法选择是直接的。`SearchByID` 调 `s.gateway.SearchByID`，并不复用 `GetObject`。`GetObject` 在成功拿到向量后，根据 `GetFilters().Targets` 与 `ObjectFilters` 选择 egress 的 `FilterVector`。查找端点与按查询向量搜索是不同 RPC 族，即使两者回报里都带距离，也不能把其中一个改画成调用另一个。

### 删除、flush、exists 与未过滤操作

`Remove` 把请求交给 `s.gateway.Remove`，不调向量化或入口改写。出现错误时，有个显式的“连接未找到”分支被包成 Internal；其他错误经 `status.ParseError` 解析并记 span，最后才返回。`StreamRemove` 的单条失败会把观测状态映射到流里面的 `Status`，传给上下层。这种已显式处理的错误范围，与那种直接 `return s.gateway.Exists` 的轻量入口不同，不能把某一方法的连接错误规则用作全服务的保证。

`Exists` 直接转发验证请求；`Flush` 也只返回 `s.gateway.Flush`，请求和回复依照 Flush 自己的 API。`RemoveByTimestamp` 则也有对错误状态解析的路径。它们都是网关暴露界面的组成部分，服务端的端到端流程和结束时的错误规则需要分开检查，不能把每个直接转发都当作做了相同处理。

### Multi 批量：原位置分配、工作项并发、错误汇总

<figure class="wiki-viz" data-viz="vald-f70-stream-vs-multi" data-kind="flow-chart" data-title="单条、多条与双向流：多槽结果和流内回复是不同协议"></figure>

`MultiSearch` 先用请求数量创建 `Search_Responses{Responses: make(...)}`。遍历 `reqs.GetRequests()`，把 index 与具体 query 交给 `eg.Go(safety.RecoverFunc(...))`，由 `NewBoundedFanOut(ctx, s.streamConcurrency)` 调度，工作函数调用单项 `s.Search`。成功就写 `res.Responses[idx] = r`，保留输入顺序；失败的槽不写正常结果，错误被包装后放进共享 `errList`，`mu` 防止多个 fan-out 任务同时 append。它尽量继续处理其余任务；源码的 `return nil` 让子项失败不相当于把整个工作池按 fail-fast 立刻取消。`eg.Wait()` 的额外 err 也会追加，`errors.Join` 后与结果一同返回。

`MultiSearchObject` 会对失败再包装成 NotFound，即使内部可能是 filter 的 InvalidArgument、Unavailable 或 Internal；这是调用时具体业务方法的包装差异。对应插入、更新与 upsert 的 MultiObject 也有自己的错误文案与槽位结果类型，源码中甚至有些沿用 Insert 文案。不能据通用“批量会报整体失败”推成 success 列表一定为空：它通常仍返回长度为输入长度的容器，某些索引已经回填、某些为 nil，另带错误。分派仍在某项真的执行后才写入成功位置，并非一次请求把全部写操作提交到同一个事务。

### 双向流：每消息一个状态分支

`StreamSearch`、`StreamSearchByID`、`StreamLinearSearch`、`StreamLinearSearchByID` 等使用 `grpc.BidirectionalStream`，传入当前 ctx、stream 与 `s.streamConcurrency`。每个读到的输入调用本类常规一元方法。正常回复使用 Search 流响应的 `Response`；该次调用返回非 nil err 时，从 `status.FromError` 取出状态，回传一个 `Status` 分支，并将 err 赋给回调的第二个返回值。这个错误细节和返回动作都在流响应之中，不是批量消息里另一个全局 code。每条输入还有独立的子 span，方法自身若需要 tracing 也照常执行。

对象流入口也以同样方式把当前对象请求交给 `SearchObject`、`InsertObject` 等。回复的载荷是 `Object_StreamLocation` 的 `Location` 或 `Status`，与同步对象 Location 不同；流搜索的回复包 `Search_StreamResponse`。`BidirectionalStream` 与相同并发上限让流和 Multi 共享一对一层的限额设定，至于底层如何调度读写、终态、背压，是别的传输层职责，本页不把它们写成所有循环都同步逐一处理。流内单独错误由流请求处理器产生 `Status` 与 err；`Multi` 则是并发后组路由集合，错误可能在 `errs` 中并含多个项。

### 装配、启停与错误边界

`usecase.New` 要求的必要条件是 LB 的 `cfg.Client.Addrs` 非空。入口与出口客户端自身的地址集合通过组合配置和排序去重形成：`sortedUnique` 使用 `slices.Sort` 与 `slices.Compact`，输入为空则返回 nil。空的生成列表并不被此工厂改成指向 LB 的默认共享地址；handler 的请求级目标和 client 内已有 `addrs` 分类仍需要分别判断。因此可用调用并非只要进程启动就能假定一定存在滤镜服务。装配记录还通过选项设置各 RPC 的默认组，如 `WithSearchFilterTargets` 接收配置的切片，不用进池名单替代每个方法的生效列表。

`Start` 给三条出站连接的存活另起 `context.WithCancel(context.WithoutCancel(ctx))`。入口服务器停机后，`Stop` 先让服务器关停并执行处理中请求的清理、关闭可观测性；客户端到 `PostStop` 才停止。PostStop 调用的顺序是普通 `client.Stop`、`ingress.Stop`、`egress.Stop`，错误用 `errors.Join` 返回，最后调用本地的 cancel。这种分阶段不代表入口业务可以绕过各 RPC 的 ctx；它是在服务关停阶段保留出站依赖，允许已进入处理的请求继续完成必要的调用路径。实际结束前，若启动任一出站客户端失败，代码会取消 cctx、关闭返回通道并直接回错误；静态图不能当作每个启动错误都会自动补完所有客户端清理的证明。

## 一次操作里数据怎么变

<figure class="wiki-viz" data-viz="vald-f70-rpc-family-trace" data-kind="trace-path" data-title="对象搜索一次的实际路径：生成向量、回本层 Search、进 LB、再看要不要改距离"></figure>

一个对象查询带着原始字节进入 `SearchObject`。开始时没有新查询向量，ingress 仅被该对象站选中。`GenVector` 返回向量后，代码创建 `Search_Request` 并转发到本层的 `Search`。这个查询的 `Config` 没有任何删除；本层再次看入口目标，若该路径有 FilterVector 配置就还会借入口地址并更新向量。成功以后它带着最终进入 LB 的向量离开本层调用，LB 返回的结果再被出口按需用 `FilterDistance` 替换。

这条路径上入口 `Release` 不保证发生在生成向量后立刻完成：SearchObject 自身的目标引用需要保持到最后一次返回，Search 内部也有另一次目标借用并各自清理。对象流接口拉到某一条请求时，其处理回调也会经过对象查询和同一套返回。批量或流只改变外层调用调度、回包的槽与错误，不应把 `SearchObject` 内部的嵌套调用画成跨这些类型自动重试或提交事务。

更新/写入的对象路径以新请求把向量和 ID 组合，交给普通写方法后，状态迁转、是否已有副本以及时间戳保护属于 LB/agent；本页只确认 filter 的进入、过滤和返回位置。`GetObject` 的成功输出则是 `Object_Vector`，在写到回复前可以再被 `FilterVector` 处理。与 `SearchObject` 相反，这条路径是先 LB 得到对象，再由意图上位于后段的 egress 服务做向量变换。API 名一侧沾“Object”并不直接说明它在 query 前还是之后。

一次成功的整条流程意味着一项业务操作已经完成，随后向量列表就有了新值；不意味着每一步服务健康、结果区域的顺序或异常后的整个网络状态都已保证。若后段失败，前面得到的新向量仍已经送去 LB，因此事实是至少到达了该网关，不能承诺过滤结果或召回永远不变。读这张追踪图时要区分请求数据在传播、引用在归还与结果在回传三件事。

## 关键取舍

- **把对象到向量的转换留在网关，把 ANN 与分布式写入留给 LB/agent。** 容量、模型、存储可以独立替换，多层都能使用同样的业务请求。代价是接入层多了一跳，且普通向量入口与对象入口的过滤触发点必须分别理解。
- **一条语义有同步、并发批量和流几种交付形式。** 单条易用，批量并行并原位对应结果，双向流一次连接内可异步往返多个查询。它们应对不同调用模式，不表示结果合并、筛选幂等、重试保证都相同；每一层需要为失败的位置和完成状态负责。
- **按 RPC 作用域配置对象后处理和默认过滤器。** Search 的入口、结果和对象返回后处理并未被强制堆进同一个 `FilterVector` 开关。这给各阶段可独立裁量，但任何未指定配置的实例都可能只做转发，服务启动也不可能保证三层关系自动成立。
- **控制默认并发外还要直接转发能力。** 并发批量和流不是把所有方法与过滤链都包在同一层里；Exists、Flush、Remove 等直接方法仍有明确用途。网关负责选择对应入口，不从源码承诺它为新算法、新执行保证或未安装的协议做代替。

## 边界与常见误解

- **“SearchObject 只会生成向量后直接 RPC 到 LB”不成立。** 它调本层 `Search`，后者先读入口目标，成功取回向量后才 `gateway.Search`，返回后再按需改距离。每个阶段是否生效取决于实际配置与 helper。
- **“SearchByID 先 GetObject 后 Search”不成立。** 在 filter handler 的 `SearchByID` 源码中直接调 `s.gateway.SearchByID`，然后可能走入口距离改写。对象取回、普通查询与其他搜索算法在方法选择上不能靠名字的关联推断。
- **“所有 FilterVector 目标都是广播取首个结果”不成立。** 多地址向量改写客户端按顺序执行并把每个成功结果作为下一站输入。通用客户端的 `RoundRobin` 也不同于批量方法的按请求扇出，前者选择单个调用去向，后者并行处理多个业务项。
- **“写入 Multi 方法返回 err 就保证所有槽的写操作都没有发生”不成立。** 工作项各自运行，成功槽已按原索引填值；这里只给请求级观察，底层 Agent 的索引/write 语义需要另看，并可能有部分成功。
- **“流内错误就不会有服务层错误”不成立。** 单项业务错误会在回复的 `Status` 里给出状态，并把同一回调错误退回；传输的流结束、关流错误或未封装成该结构的错误则需另判。它不是普通 batch 的 `errs`，不能将未实现的 REST 流入口补成同一张表。
- **“REST 暴露与 gRPC 完全同一张流程表从而也一定全联经过所有滤镜”不成立。** REST 的 Handler 是较窄的方法集，内部可以复用到服务器实现，但未出现在 REST 接口的流方法以及具体解析/编码不能凭同方法名就假定等价。多组可以强关联，不等于完整覆盖和画面一致。
- **“每层发起后都会把滤镜目标直接关掉，或 Stop 让所有进行中的 RPC 自动结束”不成立。** 绑定的归还、池定时断连、客户端连接关闭和服务关停之间还有时间和资源所有权。Start 用独立上下文维持出站，关闭顺序是 Stop 先处理服务器与观测，PostStop 才停止客户端。
- **“Flush、Exists 之类也有入口向量化和双端过滤证词”不成立。** 它们的方法只把普通 LB 操作或错误路径处理接上，不能因它们属于 filter 网关接口，就假定每个成员都会使用所有默认过滤器。

## 源码落点

| 路径与符号 | 关注点 |
| --- | --- |
| `pkg/gateway/filter/handler/grpc/handler.go` 的 `SearchObject`、`InsertObject`、`UpdateObject`、`UpsertObject` | 对象先经 GenVector 构造具体下游请求 |
| 同文件 `Search`、`SearchByID`、`LinearSearch`、`LinearSearchByID` | 入口过滤点及出口改写的调用安排不同 |
| 同文件 `MultiSearch`、`StreamSearch`、`GetObject`、`Flush`、`Exists` | 工作项并发、流回复、返回向量和直接转发 |
| `pkg/gateway/filter/handler/grpc/option.go` 的 `defaultOptions`、`WithStreamConcurrency` | 出错统计由外层处理，不能提前把最终发出请求数量当成调用次数。 |
| `pkg/gateway/filter/handler/rest/handler.go` 的 `Handler`、`Search` | REST 较窄的逐方法接口与转发 |
| `pkg/gateway/filter/usecase/vald.go` 的 `sortedUnique`、`Start`、`Stop`、`PostStop` | 配置地址去重、默认处理同时给出未通过托管的并发和可注入客户端，普通底层传输与 RPC 的具体调用点分属不同层。 |

## 参考

- [filter gRPC handler](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/handler/grpc/handler.go)
- [filter gRPC options](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/handler/grpc/option.go)
- [filter REST handler](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/handler/rest/handler.go)
- [filter usecase](https://github.com/vdaas/vald/blob/master/pkg/gateway/filter/usecase/vald.go)

## 与主核 / AI 的关系

在一个面向嵌入模型、重排模型和向量库的系统里，最常见的适配层职责是把已知形态的请求编译成下游请求，再把回包编译为业务读取的答案。对象→向量转换、查询向量改写、结果标度转换并不发生在同一站；分配并发与位置、保留流中单条错误，则让接入层能在一致语义下服务不同客户端。主核与检索算子的职责没有因此被抹掉：vald 的 filter 只选择并编排调用，团队要另行验证下游实际算法与业务质量。这是部署这类网关时应保存的边界。
