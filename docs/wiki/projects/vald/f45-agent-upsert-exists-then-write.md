---
project: vald
feature: agent-upsert-exists-then-write
title: agent Upsert 的先探后写：Exists 返回布尔值，路由、并发与时间戳各自决定结果
page_type: feature
schema_version: 2
refs:
  - path: pkg/agent/core/ngt/handler/grpc/upsert.go
    symbols: [Upsert, StreamUpsert, MultiUpsert]
  - path: pkg/agent/core/ngt/handler/grpc/update.go
    symbols: [Update, updateValidated]
  - path: pkg/agent/core/ngt/handler/grpc/insert.go
    symbols: [Insert, insertValidated, MultiInsert]
  - path: pkg/agent/core/ngt/service/ngt.go
    symbols: [Exists, insert, update, readyForUpdate, UpdateTimestamp, delete]
  - path: pkg/agent/core/ngt/service/ngt_fastpath_test.go
    symbols: [Test_ngt_ValidatedAndPooledSearchByID]
  - path: pkg/agent/internal/memstore/data_manager.go
    symbols: [Exists, GetObject]
  - path: pkg/agent/internal/vqueue/queue.go
    symbols: [PushInsert, PushDelete, GetVectorWithTimestamp, getVector]
  - path: pkg/gateway/lb/handler/grpc/upsert.go
    symbols: [Upsert, MultiUpsert]
  - path: pkg/gateway/lb/handler/grpc/object.go
    symbols: [existsCheck, existsWithID, Exists, GetObject, broadcastFirst, getObjectWithReq]
  - path: pkg/gateway/lb/handler/grpc/validate.go
    symbols: [handleExistsCheckError]
  - path: pkg/gateway/lb/handler/grpc/handler.go
    symbols: [multiWrite]
  - path: pkg/agent/core/faiss/handler/grpc/upsert.go
    symbols: [Upsert, StreamUpsert, MultiUpsert]
---
# agent Upsert 的先探后写：Exists 返回布尔值，路由、并发与时间戳各自决定结果

## 先讲个场景

同一个 uuid 可能先插入一条向量，也可能正在更新旧向量。上游不想分别拼一套 Insert 与 Update，于是调用 Upsert。看 NGT agent 的 `upsert.go`，它没有一次独立的核心“插入或更新”调用，而是先 `_, exists := s.ngt.Exists(id)`，再用这个布尔值在 `updateValidated` 与 `insertValidated` 之间选一条。调用方看到的是一个成功位置，实际可能经过发出删除再插入的更新路径，也可能走普通入队插入。因此“先读后写”不能写成先发 `GetObject` 再拿 NotFound：返回值只有存在性及内部 oid，不取已有向量。LB 网关有自己的 Upsert，严格检查开启时会查询旧对象或做存在性探测；那是另一段机制，不能把它的 NotFound/其他错误分支照搬到 agent。两者都存在时还可能由调用方分别选择入口，所以此页以 agent 为底座，最后对照网关的并发语义：同一个请求最终可能进入新增或替换的处理，两个答案取决于当下视图与并发调度，而不是某个固定“插入或更新”的核心函数。

## 一句话职责

NGT `Upsert` 验证输入后读取 service 的 `Exists`，真值转成 `Update` 型子请求，假值转成 `Insert` 型子请求；两者均绕过严格重复存在检查，保留请求时间戳。它没有事务、没有锁住 uuid 的租约，也没有从探测到写之间保证幂等。

## 机制是什么

### 两种写入是共享流程的包装

单个 agent 的 `Upsert` 先检查维度、空 UUID 与有限浮点值，随后把同一个 `Vector` 与 `Timestamp` 搬给子请求。现有对象走 `updateValidated`，无现有对象走 `insertValidated`，两边都设 `SkipStrictExistCheck: true`。它不是简单的“存在就覆盖”：更新调用会检查重复向量、时间戳、删除旧 oid 再执行新插入的写入路径。因而对已存在且向量相同的 Upsert 可能返回 `AlreadyExists`，这不是从探测器直接吐出的。

### 探测返回 bool 和 oid，不能把“探不到”当 RPC NotFound

`ngt.Exists` 在 `IsFlushing` 时只 Debug 记一条该数据将被清理，返回 `0,false`。其他时候调用 `memstore.Exists(n.kvs, n.vq, uuid)`：先查插入队列及删除队列时间戳，再查 kvs 与删除队列。它没有错误返回，`!ok` 同时覆盖真实不存在、旧对象已被更高时间戳删除、清场前后或并发插入完成等情况。Upsert 把 false 交给 `insertValidated`，这就是清单所谓“取不到才走插入”的源码含义：命中布尔值假分支，不是某次 Get 返回某个状态。

### 网关检查不是 agent 检查的同义词

客户端经 LB 的 `Upsert` 有另一条选择。`SkipStrictExistCheck` 为 false 时，调用 `s.GetObject` 再判错误或空响应；`NotFound` 可以设为插入，空 `oerr` 但空结果也会解析失败。有对象且它与新向量按 `conv.F32stos` 表示相同，会包装 `AlreadyExists`。`SkipStrictExistCheck` 为 true 时改走 `existsCheck`，有错交 `handleExistsCheckError` 分类，结果为假才选插入。两者都只是写前探测，不能阻住探测之后的竞态。

<figure class="wiki-viz" data-viz="vald-upsert-probe-fork" data-kind="flow-chart" data-title="两个 Upsert 入口的“先探后写”：agent 布尔判断，网关按请求配置选择探测"></figure>

## 数据结构长什么样

### agent 路由只认一个存在的值

`payload.Upsert_Request` 带 `Vector` 与 `Config`。`Vector` 中是 id、向量及可带时间戳的字段，`Config` 保留 `Timestamp` 和过滤器等选项；agent 实际构造的 `payload.Update_Request`、`payload.Insert_Request` 在 `Config` 内另写 `Timestamp` 和 `SkipStrictExistCheck: true`。`service.NGT` 的 `Exists(uuid string) (oid uint32, ok bool)` 让 oid 有值，但 handler 忽略 oid，未从 oid 读取旧向量。

### 队列里的向量与 oid 各承担什么字段

`vqueue.GetVectorWithTimestamp(uuid)` 返回 `(vec []float32, its, dts int64, exists bool)`，其中 `its` 与 `dts` 分别表示队列里的插入、删除时间戳；kvs 的 `Get(uuid)` 返回 `(oid uint32, timestamp int64, ok bool)`。两者合在一起才能看一个 ID 是否仍被视图认可。

```text
agent Upsert 的输入值到分支
  id, newVec, ts, Filters
  Exists(id) → (oid uint32, ok bool)      // oid 此处丢弃
  真 → Update_Request{Vector, Config{ts, SkipStrictExistCheck: true}}
  假 → Insert_Request{Vector, Config{ts, SkipStrictExistCheck: true}}
  两分支共享的是新的输入值；旧向量没有在这个路由中取出

memstore.Exists 的时间戳作用
  its,dts = 队列中的插入、删除时间戳
  its,dts,队列有向量 为真 → 认存在，不继续查 kvs
  没查到，或只有删除时间戳 → 查 kvs 的 oid,kts
  没命中 kvs 或 dts > its → 视为无存在；其余认存在
```

### 队列与索引内存不是同一份状态

`vqueue` 保存有待提交的插入与删除，`kvs.BidiMap` 把已经处理过的 uuid 与 oid 互相映射，NGT 的 core 持有图与向量对象。新插入先 push 到队列，插入视图可读它，但 kvs 尚未为其指一个 oid，所以“有向量可检索”不等于“已有 kvs 映射”。`Exists` 与 `GetObject` 由同一 `memstore` 组合视图查，可先读较新的队列插入值。rbuf、oid 或时间戳组成的视图适合定位，旧值与未提交新值不能混行。

为服务对象查询旧与新的队列和映射。

### 探测结果不保留为写入凭据

`memstore.Exists` 先由 `vq.GetVectorWithTimestamp` 取 `(vec,its,dts,ok)`，当传入队列的有效真值成立，会返回队列中的 oid 变量，通常为尚未映射的零值，调用者不据此假定已成图；如果尚未成立，才进一步查 `kv.Get(uuid)`。若找到映射且 delete 队列时间戳不高于其插入时间戳，就认其有效；真值为假则当前视图查不到。kvs 指向的是已处理过的该 ID，与“此刻有一条更晚的插入正在等待处理”并不冲突。`GetObject` 又从队列或 core 取实际向量，服务 Upsert 的探测却没有调用它，旧 oid 不会被带入 handler。`Exists` 观测后可能转瞬过期，不会锁住图谱、映射表或队列。清场分支只写一条 Debug 消息即返回 false；后面 Upsert 已决定走插入，并非没有该 ID 的必然证明。

`Exists` 与 `GetObject` 由同一 `memstore` 组合视图查，可先读较新的队列插入值。存在性函数返回的 `oid` 与向量检索用的对象编号不是同一个数据面：编号标识已提交入图的对象，而查询探测现阶段只判断该 UUID 是否应该被当作存在。不同时间戳回答了新旧或有删待办时的可见性。这个视图适合定位，旧值、队列里的新值与尚未映射的 oid 不能混行。

### 网关探测还带解析类型和纠错方式

LB 的 `existsWithID` 通过 `broadcastFirst` 向可调用节点发出一元 `Exists`，成功标准是返回值里的 id 非空；没有成功的空布尔时，`existsCheck` 返回 `(false,nil)`。出错时 `spanErrorCode` 对取消、超时、连接缺失和已有状态有不同归因；`handleExistsCheckError` 只有其中连接缺失、取消、超时三支直接返回错误，其他错误可以返回 nil，上层再依据布尔值决定。这一层没有携带旧向量，与 `getObjectWithReq` 的 `GetObject` 路径各自负责不同响应。多副本查找存在哪个目标，不决定后续更新是否只打一个或补写全部。

<figure class="wiki-viz" data-viz="vald-upsert-state-diff" data-kind="state-diff" data-title="Insert 与 Update 的落点：两条路径都先推队列，已处理图与 kvs 暂不变"></figure>

## 怎么实现的

### 单个 agent 的校验和子请求装载

`Upsert` 进入后起 span，检查 `validateVectorDimension`、`validateUUID`、`validateVectorValue`，三步任一错误已在公共校验中包装；它不会在提前失败后再探测。`Insert` 自己的一元方法只做维度和非有限值检查，不带公共 UUID 检查；而 `updateValidated` 的底层带 UUID 与维度条件，这个非对称对 Upsert 包装很重要。Upsert 跳过 `insertValidated` 的前两层验证，是因为没有进入公开 `Insert`，直接调用其内部函数；发生在该内部函数的错误由 Upsert 读已有状态包装。

### 更新分支沿用 Update 的删除再插入顺序

`UpdateWithTime` 把时间传给私有 `update`。其首先若 `t == math.MaxInt64` 则报 `ErrInvalidTimestamp`，因为后面要把插入时间加一，防止溢出后才落下删除。`readyForUpdate` 先看 UUID 非空、维度相等，再用 `memstore.GetObject` 取旧向量和时间戳。若 `conv.F32stos(newVec)` 与 `conv.F32stos(oldVec)` 文本或长度不同则证明向量有变；真值下，如果 `ots < t` 调用 `UpdateTimestamp(uuid, t, false)`，最终仍返回 `ErrUUIDAlreadyExists`，表示没有更新需要被应用。即使时间戳上调，也不等于写入了一条新向量；Upsert 的 handler 把此错误转 `AlreadyExists`，而不是无提示成功。

### 更新走的是两段队列，不是原地改

向量不同时，`update` 调 `delete(uuid, t, true)`，再 `t++` 调 `insert(uuid, vec, t+1, false)`。内部 delete 先结合 kvs 与插入队列看存在性，通过后只 push 删除队列；内部 insert 验证参数后 push 插入队列。`kvs` 不在这里直接修改，core 不动。`CreateIndex` 在删除阶段处理删除，之后插入阶段处理插入，具体由时间戳选最终哪一项生效，旧 oid 被删除或后置清理。故成功 `Update` 没有承诺立即持久化或立即变成可搜索的新版本，读稿要看后续调度。`UpdateTimestamp` 在新向量未变时可能对映射时间至少做一步；它和加入队列是两种改变。

### 替换旧向量不会挪动旧 oid 原地写

`Insert` 路径的 `InsertWithConfig` 接收真值，服务 `insert` 中 validation 为 false，不再报 `ErrUUIDAlreadyExists`，只 push 插入队列。插入队列的 push 是内部并可被时间戳拒绝；成功之后 `InsertWithConfig` 返回 nil，但响应在本函数中写为 nil err，而不是一个持续的更新锁。随后真正在图上处理时，core.Insert 返回一个新的 object id，再更新 kvs 与反向映射。若已有旧 oid 尚在，取代它的早期插入阶段可以移除旧对象，明确保留新映射。这也解释了表面“这次分支是插入”，底层并不一定以空对象开始。

### 两条写入分支都保留输入时间

Upsert 调下层时保留 `req.GetConfig().GetTimestamp()`，创建子请求有 `SkipStrictExistCheck: true`。`InsertWithTime` 自身传入 skip 为 false，随后 `InsertWithConfig` 的 validation 为 `!skipStrictExistCheck`，变成根本不查存在；`UpdateWithTime` 同样不做严格存在前置检查，但 `readyForUpdate` 和 delete 内部仍会查旧对象并在缺失时报错。时间戳为零且走 Insert 路径，服务侧填入当前时间；队列 push 也具备零值填充。更新路径私有 `update` 不把零自动换为当前值，其底层 `GetObject` 的“时间戳”是否相等会直接用于 `readyForUpdate`，所以相同向量时会有不同结果。不能把所有子写入统一描述为同一种默认时间戳。

### 探测真之后仍可能失败

在 Upsert 的同一次调用里，`Exists` 算出 true 以后，并发删除、清场或另外一个写就可能使更新失败。更新显式 `delete(..., true)` 或 `readyForUpdate` 可报 `ErrObjectIDNotFound`；Upsert 中没有把 NotFound 再改成插入的去向。上面提到的 `t == MaxInt64` 会在更新前报 `InvalidArgument`。如果广播、网关复制或存储写入改变原因，需另看外层错误处理。路由只选一次，不能通过重复探测在同一调用里自愈。

### 探测假之后不是“插入一定成功”

入队前 push 对时间戳有过滤，已有删除条目的时间戳若新于本次，调用者虽拿到了 nil 返回，后续也不会应用。Upsert 核心层还会与其它 UUID、映射和刷新同时处理。如果另一个正在开始建索引，扫描与映射更新可能产生改写顺序上的胜负选择；若过程被中途取消，已经应用的某一半不能由 Upsert 事务回滚。它是对导出的写入口设计，而不是隔离级别契约。列表里“每次必插入一条新对象”的说法不足以描述队列层语义。

### Update 拒绝与 Insert 接受同一已存值

`readyForUpdate` 未发现差异时返回 `ErrUUIDAlreadyExists`，但会尝试将 kvs 时间戳向前推。若先前路径通过 `UpdateTimestamp` 报错，Upsert 也会继续上报该错误。若更新走的是新向量，`insert` 中 validation 为 false，不会因为已存在而拒绝；旧 item 删除处理后再插。两者各自的成功状态可能不同。相似的新旧向量字符串在 `F32stos` 比较时等价，不意味着可以跳过数值表示细节；是否差异由这个辅助转换及长度判断决定。错误 `AlreadyExists` 不是网络级自动阻塞检测。

<figure class="wiki-viz" data-viz="vald-upsert-stream-sequence" data-kind="sequence-diagram" data-title="一处探测、两类落点：代理 Upsert 到 NGT 的时序"></figure>

## 一次操作里数据怎么变

选一个已经在图里、kvs 有旧 oid 的 uuid `a`，旧向量 `[1,0]`、旧时间 `10`，请求新向量 `[0,1]`、时间 `20`。用 agent Upsert 的路径，先 `Exists("a")` 查看 kvs 与队列合成视图，得到 `(旧oid,true)`；handler 丢弃旧 oid，不读取旧向量。然后转入 `updateValidated`，`UpdateWithTime` 接收时间 20，`readyForUpdate` 取 `[1,0]`、`10`，向量不同所以放行。`delete("a",20,true)` 验证可见、kvs 或插入队列里存在后，把带新时间戳的删除需求推入删除队列；`insert("a",[0,1],21,false)` 推带 21 的插入需求。此调用结束成功条件下，kvs 仍常指向旧对象，图上仍可能查得旧向量；同时 Delete Queue 中有 20，Insert Queue 中有 21。只有 Type 一次建索引运行同时处理这两种请求，才能在删除 phase 去掉旧 oid、在插入 phase 加入新 oid 并改绑定。保存磁盘则是另一个步骤。

再看一个代理，已知 kvs 有 `b`，旧向量 `[2,0]`、时间 `30`，请求新向量 `[1,1]`、时间 `40`。LB 的 `Upsert` 从 `GetObject` 收到实际旧值用于对比，新值不同后进入 `bool shouldInsert=false`。即使配置 multip 副本，LB 的底层 `Update` 分支会把更新发往副本，再按配置执行部分失败或补写，可能一次出现多个 subcall。它让调用者了解为何开销不仅一句存在查询。Agent 端不再把旧向量重新拉来比较吗？不是：它自己的 `updateValidated` 仍会在 `readyForUpdate` 中做旧值比较，所以没有因为网关绕过而免掉数据检查和替换步骤。

最后，假设待写 `c` 从未出现过。Agent Upsert 的 `Exists` 同时查队列与 kvs 后 false，转 Insert 子请求，保真假值只作本次选择；`InsertWithConfig` 跳过严格重查并 push 入 Insert Queue，新队列条目可在真正提交前被读取视图看到。若期间另一次写入使 `c` 已经存在，后续再次 upsert 就不会继续走原来假分支。若调用方直接发 LB Upsert，配置决定先 `GetObject` 还是 `existsCheck`，`existsCheck` 内部经 `broadcastFirst` 至少向目标 agent 探一次，遇到 NotFound 或成功条件改变可能改变路由。这些只是调用时观测，形同一个函数中的先读后写，不提供跨调用的互斥保护，也不存在写掌握全程的锁。

## 关键取舍

- **Boolean 存在性避免路由再携带旧向量。** `Exists` 比强制 `GetObject` 轻，但多调用者需自担竞态，也不能用其 false 区分空库、待删、清场状态。Upsert 不通过一个返回值从更新路径回退到插入。
- **两套写法由共用上下文与位置不同组成。** 上游可少维护一个接口，但实际是两套紧耦合的内部验证，部分分支复用 Insert/Update 的状态语义并不同。`Update` 的同类向量拒绝、时间戳越界和找不到对象对 Upsert 也可见。
- **网关探测配置把语义差异暴露在接口前。** 关闭 skip 时为已存对象做相同表示检查；打开 skip 时转向存在性探测，也可跳过严格重复校验，保留过滤器和更新集群平衡配置。它不是用于取消一切校验，空 UUID、维度、非有限值仍然挡请求。
- **更新代价是旧图对象 + 新图对象的双阶段写入。** 不原地改旧向量可复用到删除、时间戳和清理机制，也带来并发取胜、等待建索引、探测落后的复杂度。不能在客户端把成功返回等同于一条原子 CAS 成功。

## 边界与常见误解

1. **`upsert.go` 没调用 `GetObject`。** NGT agent handler 调 `s.ngt.Exists(id)` 并丢弃 oid；service 里 `Exists` 调 `memstore.Exists`，只执行 bool 分支。LB 网关的严格存在检查与它来源不同，两个函数的名称相近，不能混同。
2. **`Exists` 没有 NotFound 错误和其他错误的返回分叉。** 它只有 `(uint32,bool)`，service 在 flushing 时记录 Debug 仍返回 false。Upsert handler 唯一的路由分叉是 `if exists`；没有某个 `GetObject` 的 NotFound 让另一个错误透传，否则执行 Insert 的代码。网关 `GetObject` 的 NotFound 与状态错误匹配才是那份另一路径。
3. **时间戳在插入分支传 `SkipStrictExistCheck: true` 也不保证记录进入图。** `vqueue.PushInsert` 对已有更高删除时间会丢弃请求，但公开入队可能返回 nil。调用方需要借助时间戳语义与后续应用结果判断，不要从一次 RPC 成功推断每次都会新增已处理对象。
4. **“更新也 push 插入队列”不是“更新就是原位插入”。** `update` 对存在对象做 `readyForUpdate` 后推 Delete，再以时间戳加一推 Insert。已有对象替换时底层会移除旧 oid，kvs 重绑新 oid，而非覆盖 C 图里的旧项。
5. **探测和写之间有窗口，不提供原子性。** 两个并发 Upsert 都可以先看到 false，或同看 true 后进入更新；回退处理看删除阶段的时间戳与并发制衡，没有一个覆盖整个或多 UUID 请求的事务。网关的 MultiUpsert 分发到单项 `multiWrite` 多路执行，本身也不是原子批。
6. **清单称存在性校验开关，指请求里的 skip 配置。** Upsert 构造子配置时会再设 `SkipStrictExistCheck: true`，校验整个 input 不等于这项开关一值贯穿。FAISS 的同名 agent handler 返回实现层 Unimplemented，不能从 NGT 行为推它。

## 源码落点

- `pkg/agent/core/ngt/handler/grpc/upsert.go`：`Upsert`、`StreamUpsert`、`MultiUpsert`，分别逐项探测、将 Update/Insert 请求分组并按原 ids 返回。
- `pkg/agent/core/ngt/service/ngt.go`：`Exists`、`insert`、`insertMultiple`、`update`、`readyForUpdate`、`UpdateTimestamp`、`delete`，以及 `CreateIndex` 中消费双队列。
- `pkg/agent/internal/memstore/data_manager.go`：`Exists` 与 `GetObject` 的双队列/kvs 合成视图。
- `pkg/agent/internal/vqueue/queue.go`：`PushInsert`、`PushDelete`、`GetVectorWithTimestamp` 与 `getVector`。
- `pkg/gateway/lb/handler/grpc/upsert.go`、`object.go`、`validate.go`、`handler.go`：`Upsert`、`GetObject`、`existsWithID`、`handleExistsCheckError`、`multiWrite`。
- `pkg/agent/core/faiss/handler/grpc/upsert.go`：同名 Upsert/StreamUpsert/MultiUpsert 返回 `UnimplementedUpsertServer`。

## 参考

- [Vald 源码仓库](https://github.com/vdaas/vald)：`pkg/agent/core/ngt/handler/grpc/upsert.go`、`pkg/agent/internal/vqueue/queue.go`、`pkg/gateway/lb/handler/grpc/upsert.go`。
- [gRPC Go 状态码](https://grpc.io/docs/guides/status-codes/)：读取本页 `AlreadyExists`、`NotFound` 与取消、定时器超时的复用；它们仍是 handler 的显式赋值。
- 同项目：[新者胜时间戳](f36-newest-wins-timestamp.md)再到 [双队列写入](f35-vqueue-dual-queue.md)解释探测视图与排队差异，[建索引两阶段](f39-create-index-two-phases.md) 说明这两条队列何时影响图。

## 与主核 / AI 的关系

Upsert 是 API 适配的组合动作，不是 NGT 图引擎内部的 upsert 算法。AI 应用把一个文档的新 embedding 按稳定文档 ID 写入时可使用它，但请求成功只说明该次写链接受了某条路径，不等于所有副本当前都返回相同版本。内容流和重新索引若并发，应根据时间戳与副本一致性处理落后项，不依赖一次次探测来做唯一裁决。对去掉重复检查的调用同样需要自己的文档版本策略，否则可能只触发同向量 `AlreadyExists` 或旧版本竞态，而不是得到可预测的最新文档。
