---
project: weaviate
feature: query-admission-backpressure
title: 查询准入与背压：节点预算、等待队列与过量回拒
page_type: feature
schema_version: 2
refs:
  - path: usecases/queryadmission/limiter.go
    symbols: [Limiter, Config, waiter, ErrOverloaded, New, Admit, grantLocked, releaseLocked, wakeLocked, cancelWaiter, resize, admitted, budgetPool]
  - path: adapters/repos/db/repo.go
    symbols: [DB, queryAdmission]
  - path: adapters/repos/db/init.go
    symbols: [DB]
  - path: adapters/repos/db/shard_read.go
    symbols: [ObjectSearch, ObjectVectorSearch]
  - path: adapters/repos/db/shard_aggregate.go
    symbols: [Aggregate]
  - path: adapters/repos/db/search.go
    symbols: [Query]
  - path: entities/concurrency/budget.go
    symbols: [Budget, Pool, NewBudget, Detach, CtxWithResizableBudget]
  - path: usecases/config/config_handler.go
    symbols: [Config]
  - path: adapters/handlers/graphql/local/get/class_builder_fields.go
    symbols: [classBuilder]
---

# 查询准入与背压：节点预算、等待队列与过量回拒

## 先讲个场景

深夜的检索服务同时收到一批带过滤的全文查询、几张向量召回请求和一次全分片聚合。每条查询在单个分片里都会派出一群工作协程，单看一条请求并不离谱，合在一起却可能让 CPU、堆内存和调度队列同时吃紧。此时只限制每个集合能接多少 HTTP 请求还不够：一个请求可能命中多个分片，同一个节点也可能托管集合的多个分片。

Weaviate 在分片真的开始搜索之前，先向节点级的 `Limiter` 申请一份“协程当量预算”。拿到预算的请求带着这份预算进入倒排扫描、图搜索或聚合；没有余量的请求进入先进先出的等待队列，队列也满了才回 `ErrOverloaded`，接入层再把它翻译成过载响应。它管的是**正在执行、能同时消耗节点的分片工作**，不是在 API 门口无差别地挡下每一条请求。

<figure class="wiki-viz" data-viz="weaviate-admission-gate-branch" data-kind="flow-chart" data-title="分片查询准入：成败分支与调用方释放责任"></figure>

## 一句话职责

`queryadmission.Limiter` 给同一节点上并发的分片查询分配可核销的预算单位，管理有限的等待队列，并向查询上下文注入一份可调大小的 `concurrency.Budget`。`ErrOverloaded` 表示节点预算和队列都在满载；上下文提前结束返回的是 `ctx.Err()`，这两类结果不能混作同一种“过载”。

## 机制是什么

这是一个把**跨查询总量**与**单查询扇出**分开的控制器。Limiter 记录全局 `used`、`inflight`、`waiters`，控制多条查询合起来能拿多少单位；`Budget` 挂在 Go 的请求上下文里，告诉单条查询内部索引和扫描器它这次的预算。跨引用过滤再进入搜索时，同节点、同一上下文中的嵌套调用不重新排队，而是拿到父预算的固定副本。

节点预算不是它的私有开关。`DB` 创建一次 `queryadmission.New`，在 `init.go` 与 `migrator.go` 中把这个指针放进各 `Index.Config.QueryAdmission`。同一节点上不同集合读的是同一本账；不同节点各自有账本。一次请求跨节点时，协调方可以拿着本节点的 grant 去远端节点再次 `Admit`，所以注释明确提醒：远端等待依赖**有限队列、有界重试退避和请求截止时间**，不能靠禁止持 grant 等远端来防死锁。

`QueryAdmissionBudget` 与 `QueryAdmissionMaxQueue` 配置的是预算与队宽，`QueryAdmissionControlDisabled` 对应动态关闭开关。零值走自动设置：预算为 `16 × GOMAXPROCS`，队列为 `10 × GOMAXPROCS`；显式正数使用该数。它是节点限流，不是按用户、租户、集合分别计费，也不等同于副本一致性原子的并发上限。

<figure class="wiki-viz" data-viz="weaviate-admission-window-budget" data-kind="collection-state" data-title="预算账本：已授予单位、在途查询与等待者不是同一个计数"></figure>

### 实现边界与夸大表述的纠正

源码写明 `Shard.ObjectSearch` 只有在 `filters != nil || keywordRanking != nil` 时才过闸，`Shard.ObjectVectorSearch` 和 `Shard.Aggregate` 每次进入即过闸。纯对象列表检索不应被写成所有读请求都必过限流。还有，源码与回归测试都在强调：准入**不是慢查询超时器**，不按某条查询耗时自动踢出；拿不到预算的已等待者由上下文取消唤醒，已获准的慢扫描由查询自身的取消机制处理，权限和以上下文取消并不赋予准入器打断正在执行工作协程的能力。

## 数据结构长什么样

`Limiter` 是可并发使用的结构体。`cfg` 保留原始配置，`capacity` 是正整数总容量，`maxQueue` 是排队条数上限；`mu` 串行化账本变化。`used` 是当前已授予的单位总数，可以小于总容量，也可以因调整预算而变动，但不会为负；`inflight` 统计持有 grant 的顶层申请数——它不以单位和 `used` 相等；`waiters` 是 `list.List`，元素为带 `want` 和 `ready` 的 `waiter`。`ready` 是容量为 1 的 `chan int64`，释放者可在锁内直接交付 grant 而不等接收者苏醒。

每个 waiters 条目不占预算单位，却占据一个队列名额；仅凭 `inflight < capacity` 不能推出一定可以落座。`grantLocked` 在剩余空间 `remaining = capacity - used <= 0` 时返回零。正余量时先取 `remaining/4`，不足 1 补成 1，再以 `want` 封顶。因此同一个账本会在数次申请中把余量从八逐级削到零，直到 `used == capacity` 才撑满。一个 `want` 不是强制一次拿这么多：申请大小会被上限裁剪，0 或负数按 1 处理。队列长度统计的是等待授权的请求对象，超出上限就不会创建下一份 `waiter`。已被回拒的累计数 `shedTotal` 也从零进入，但它属于历史统计，释放额度不会自动把它减少。

申请成功后，`admitted` 为它建 `Budget`，池适配器是 `budgetPool`；上下文同时装入这份预算和一个 `admissionKey` 重入标记。释放器由 `sync.Once` 保护，第一次执行时 `budget.Detach()` 把当时的实际大小冻结并取出，再归还池。`Detach` 同时断开预算与池的引用：之前多拿或让出的单位不能再次借旧预算反向影响账本。超时取消的 waiter 若刚被唤醒，则 `cancelWaiter` 在 `ready` 里取回已授予的 grant 并直接返还。快照返回的是被取消者真正持有、且在交付后从未开始执行的额度；未获准的调用不会拥有整个节点账本。

可以把各结构按所有权分开读：节点上的 `Limiter` 保存预算与队列的长生命周期状态，`waiter` 授权前只待在队列里；成功后被替换为上下文里的 `Budget`，这个预算才知道它当前持有多少单位以及向哪个 `Pool` 调整。`admissionKey` 是同一上下文中重入识别标记，`budgetKey` 指向预算对象，两者存在不同位置：前者防止同一节点重复扣账，后者供查询内部读取工作实际能用的并发行。`inflight` 随顶层 grant 增而增，随 `once.Do` 释放减而减；等待者被移除不改变 `inflight`，直到它真的被授予。由此从类型字段及所有权不易把队列人数、协程预算和实际执行的线程数混作同一个数。

## 怎么实现的

### 1. 先判断旁路，再做锁外可取消性检查

`Admit` 第一步检查接收者为 nil 或动态开关已禁用，命中即返回不改账的上下文与空释放函式。若该上下文原本带 `admissionKey`，仍保留父预算数值但替换成固定副本。接着，对还没有 grant 的调用检查 `ctx.Err()`；已取消的上下文不会被排队，哪怕节点空闲。再检查嵌套标记，这样重入调用既不占第二份账，也不会因只剩最后一份余量而夹杂等待。此后才把申请量下限钳为 1，进入互斥区尝试分配。

关闭限流是**旁路**，不是清账。已在途会释放自己的单位；已挂起的 waiters 不会因为开关翻转而自动被唤醒，仍等正常释放或上下文取消；后续新请求直接旁路不再入队。之后把开关改回启用，也不会凭旧队列自动补发被取消的请求。

### 2. 攒出正确的预算，再把归还和唤醒放一起

`grantLocked` 是满额即挡、不够即缩的降级曲线。初请求拿到一份覆盖自己 `want` 的份额；获准者随预算变化可能调用 `resize`，但扩容只能从账上余钱拿，爆发期不会改动别人已经批准的额度。`releaseLocked` 先减 `used`、再减 `inflight`，然后 `wakeLocked` 从队首反复尝试授予，直到队首拿不到正份额或队伍清空。理论上队首所需单位可小到一，若还有空间它不会单独被卡；没有正空间时才停止。

`wakeLocked` 的授予是**从池里先划账再入信箱**：增加 `used`、增加 `inflight`、移除队列节点、投入 `ready`，全过程在同一把锁下。`ready` 有缓冲避免拿锁的人阻塞在无缓冲通道上。接收者最终拿到这个值才形成可执行 grant；而一旦它在取消与投递竞争中被选为 loser，`cancelWaiter` 会检查信箱并将账还回。空闲时紧固锁并修改一个计数器，故不会出现 waiter 还在队列里、grant 已经交给另一个请求的重复付款。

### 3. 等待与释放，各有逃路

`Admit` 到队尾追加 `waiter`，退出临界区后 `select` 等 `ctx.Done()` 或 `w.ready`。取消分支先移队或回收刚交付的 grant；拿到 grant 分支才调用 `admitted` 将池里的额度变成上下文预算。两个分支都记等待直方图。已取消上下文遇到同时已投递的 grant，由回收路径保护，不是直接丢字让容量永久泄漏。源注释要求成功取得的 release 恰好调一次；它自身用 `sync.Once` 保证重复调用不重复扣账，并归还的是预算**此刻的持有量**，而非最初批准的数值。

### 4. grant 不是固定玩具：预算可以缩也可以涨

`budgetPool.Resize` 把上下文内预算的伸缩请求送回节点账本。`resize` 设下限 1，同一把锁内检查三种情况：缩到比当前少而**没有等待者**时不缩，毕竟释放也没人接，只会拖慢自己；有等待者时先把差额还入账本再唤醒下一批；要增长时只能吸收 `capacity - used` 的空闲额度，不能从不持有 grant 的总数中违规透支；相等则不变。增长自适应地把扩容封在剩余容量里，注释指出在队列非空时，真正空闲的单位往往已经被唤醒分配，所以运行中请求不需要排队等增长。获准后还可通过这份预算演化容纳量，因此归还量不是初始值常量。

### 5. 出了账本，还要握住整个“开销窗口”

`Shard.ObjectSearch` 收到带过滤或关键词排序后，就调用 `QueryAdmission.Admit` 获取上下文，并 `defer release()`。它在从倒排过滤、BM25 排名到返回的整个方法期间持有，而不仅是建位图那一步。`ObjectVectorSearch` 也持有至返回：HNSW/HFresh 和下面的对象赎回会从该预算决定工作规模，注释特别解释不能提前释放，否则刚递给等待者的额度会和仍运行的工作并存。`Shard.Aggregate` 同样覆盖聚合器执行。这样**账里认为正在运行**和**实际仍在消耗预算的工作**才有窗口对应。

### 6. 单条查询的额度沿调用链继续生效

`admitted` 构造的 `Budget` 不是仅供监控的标签。搜索层通过 `concurrency.BudgetFromCtx` 等入口读取它，`NumWorkers` 可以将作业数截到额度，`docid` 扫描器会用 grant 决定 worker 规模；某批工作受限于自己的预算，不需要每条并行的子扫描都变回单独一个顶层请求。`Budget.Resize` 通过池增减，改变的是外包账目和本查询后续读取的值。重入时复制成固定预算，杜绝一个嵌套搜索调用 `ResizeBudget` 就把父查询原本持有的份额悄悄改大或缩小。

### 7. 重入保证与远端等待没有矛盾

`admissionKey` 只表示“这个上下文在这套节点账本里已经持有自己的 grant”。跨引用过滤在查询内部又去访问目标类或目标分片，复用父查询的预算，同一节点不因重入挤掉自己的一席，避免队列饱和时自己等自己。另一方面，一次顶层查询向远端发出分支时可以一边持本地 grant 一边在远端 `Admit`，两份账是不同节点的；远端满载的等待不给本地额度造成释放机会，因此靠本地请求自己取消或远端有界排队结束。不能把“支持嵌套”推广为“任何跨节点组合自动无等待”；源码把远端延迟与本地账本分开说明。

### 8. 错误包装和“一共几条”的可观察性

过载识别走 `errors.Is(err, queryadmission.ErrOverloaded)`，各层错误包装不能把它磨成普通文本。`DB.Query` 将该错误映射为限流状态而非通用服务器错误；GraphQL Get 将它转换为 `enterrors.NewErrRateLimit()`，gRPC 有专门 translator。源码注释把 HTTP 429 与 gRPC `ResourceExhausted` 作为过载契约，但队列回拒与请求被取消、坏的过滤器等不同原因必须区分。

Limiter 注册六组指标：`query_admission_used_budget`、`query_admission_inflight`、`query_admission_waiting` 三个即时量；`query_admission_shed_total` 回拒累计；`query_admission_grant_size`、`query_admission_wait_duration_seconds` 两张分布图。等待和授予会计在同一临界区更新以便对账。调度是否有效，要把额度余量与等待、回拒、等待耗时一起看，单看一个高峰不能断言是限流造成。

### 9. 阈值该定在什么地方：源码不给普适拐点

清单想用“阈值放宽、延迟陡升拐点”的图讲动机，但源码没有某个关闭负载实验表能证明固定拐点。预算的默认值来自 CPU 并行度的倍数，而工作耗 CPU、内存、图搜索与 IO 的比例随数据而变。多出的预算有时能提高吞吐，承载不下时则让争用、额外排队和尾部等待更糟。更负责的读法是把预算读到 CPU 与内存拐点附近，观察回拒率和等待持续时间，然后由运行特征调参；而不是把此页的示意曲线当作 Weaviate 的实测基准。

<figure class="wiki-viz" data-viz="weaviate-admission-wait-bend" data-kind="curve-plot" data-title="示意而非基准：预算放宽、排队等待与吞吐未必一同上涨"></figure>

## 一次操作里数据怎么变

假设容量 8、队列上限 2，第一条顶层查询的 `want` 是 2。这里以 `grantLocked` 的真实算式走：第一次 `remaining/4 = 2`，授予 2，账上变成 `used=2, inflight=1`；第二条查询来见余量 6，先算 6/4=1，故只能拿到 1，变成 `used=3, inflight=2`；之后每次余量允许时至少授 1，直到 `used=8, inflight=7` 处真正满载。下行归还是反应：若这条只持 1 的查询返回，`used` 从 8 变 7，`inflight` 从 7 变 6，随后队首一个等待者收到 1 单位，`used` 复原 8，而该等待者移出队列，使 `inflight` 回到 7、等待数少一。额度和在途数都可以没变，但它们描述的是不同的集合。

若队列已有 2 个，而新的请求拿到锁发现没有额度，此时不推入第三个；`shedTotal` 加一，错误 `ErrOverloaded` 返回。如果请求在队首因取消而退出，没收到 grant 就只移除一个节点；若恰好已收到容量，`cancelWaiter` 取回通道里的数值后调用 `releaseLocked`，减掉对应账目并尝试真的唤醒余下的人。若运行时一次缩小持有 4 的请求的预算到 2，又有等待者，余额增加 2 并唤醒它们的两份或其他可行分配；没有等待者时额度不缩。最后顶层 release 归还当前值，例如已被缩为 2 就还 2；固定副本的内部调用不收第二笔。

| 时点 | `used` / `inflight` / 等待条数 | 账本解释 |
|---|---|---|
| A 首次获准，want 2 | 2 / 1 / 0 | 剩余八只取四分之一；A 是真获准的顶层申请 |
| B 申请 want 2 | 3 / 2 / 0 | 剩六，只授一单位；再补四位小申请才达到满额 |
| 队列已有两条，J 到达 | 8 / 7 / 2 | 先确认无正余量，再因队宽顶到 2 回拒；不偷减已有账号额度 |
| J 被拒之后 | 8 / 7 / 2，shedTotal +1 | 拒绝计数和队列长度是两回事 |
| 某持有者回调 resize 缩小且队列不空 | `used` 减少差额，`inflight` 不变 | 腾出的单位授出时等待减、`inflight` 增；额度与申请数并非同步等幅 |
| 持一的申请正常返回 | `used` 先减一，再唤醒队首，净 `used` 不变、`inflight` 也回到原值 | 等待者可能只得到一单位，而一个被满额挡下的普通申请在这里只是退出；这是可复现的“归还→授权”而对账目数量误看为没变化 |

## 关键取舍

| 选择 | 好处 | 必须承担的边界 |
|---|---|---|
| 按分片调用授权，而不是只在 HTTP 入口计数 | 一条查询多分片、多个内部阶段的实际开销能被量出来 | 一次请求可在节点上多次过账，回捡属于某个分片而非整条请求 |
| 预算以剩余量的四分之一递减、最低一单位 | 早来者有权重，已批准者不被抢，饱和前仍留小额度进展 | 额度不等于等速调度；队列头部要等小额度逐次返还 |
| 有界 FIFO、无独立显式超时参数 | 不增加后台协程，取消谁由 caller 上下文决定 | 队列满直接回拒；等待时间由上层 deadline 与到达压力共同决定 |
| 归档的数可与上下文预算分开 | 缩预算时可给等在门口的人腾位，而不只是在 release 时才能唤醒 | resize 和 release 都须经同一把互斥锁保证核算正确 |
| 同节点重入绕过，跨节点不绕过 | 消除同账本递归自锁，同时不假装掌握远端资源 | 跨节点同时申请时仍承受等待延迟和请求最后期限约束 |
| 运行开关直接旁路，不清在途 | 紧急降级不需要等队列慢慢排空 | 关闭后不会立即取消旧队列成员，恢复前后预算语义不自动抹除 |

限流收益来自**提前阻止新工作演化成内存和 CPU 洪水**，代价是拒绝请求；慢请求仍可能占据已授予的额度，准入不会自动重置它。grant 约束的是获准工作的预算，不是抢占式调度器提供的硬实时令牌。

## 边界与常见误解

- **只是慢查询熔断器？** 不是：没有按执行时延单独驱逐的机制；有挂起队列、单查预算、事件型拒绝和 caller 取消。预算已授予还会全程持有，真正慢的工作不是提交前就能预判。
- **每个 HTTP 请求只占一个名额？** 不是：`Admit` 核准的是预算单位，服务在单分片入口分别申请并持有一份。`inflight` 是 grant 数，不是业务查询的端到端计数。
- **队列满就不会排队？** 不全对：超出队宽的新请求直接拒绝；已在队列内的请求可等到 grant 或取消；获得 grant 也不保证完成时间。`MaxQueue` 不提供单次等待上限。
- **默认 16 倍是固定并发值？** 不是：`16 * GOMAXPROCS` 是自动容量，不同机器不同，且核是预算单位不是精确线程上限。调度器为了隐藏 IO 或内存阻塞可能愿意超额，但这种余量由数据与负载决定。
- **纯对象检索也必然过闸？** 不：本页已经核对当前源码入口，`ObjectSearch` 只在有过滤或关键词排序时申请 grant；无过滤无 BM25 的单对象读不被当作同一种 fan-out 路径。
- **关闭后立即中止所有查询？** 不：只旁路新调用；已经授权的仍持有预算，直到返回或自己取消。队列中的等待者只靠正常释放或取消退出，这会使管理界面读数短暂不那么“干净”。

## 源码落点

| 路径与符号 | 承担的机制 |
|---|---|
| `usecases/queryadmission/limiter.go` 的 `New` / `Config` | 默认容量、队宽、动态禁用、注册指标 |
| 同文件的 `Admit` / `grantLocked` / `wakeLocked` | 预算方程、排队、先划账再投递、拒绝 |
| 同文件的 `cancelWaiter` / `admitted` / `resize` | 取消回收、幂等归还、池与预算双向调整 |
| `entities/concurrency/budget.go` 的 `Budget` / `Pool` | 上下文预算、拆池与 `Detach` 所有权 |
| `adapters/repos/db/repo.go` 的 `DB` 与 `init.go` | 单节点构造和只共享引用，不每集合新开账 |
| `shard_read.go` / `shard_aggregate.go` | 三处入口何时申请、持有多久 |
| `adapters/repos/db/search.go` 的 `Query` | 过载错误到限流响应的翻译 |
| `adapters/handlers/graphql/local/get/class_builder_fields.go` | GraphQL 返回限流语义而非一般内部错误 |

## 参考

- [Weaviate 仓库](https://github.com/weaviate/weaviate)
- [Go 语言 context 文档](https://pkg.go.dev/context)
- 本文以源码注释和实现为准；负载曲线是机制示意，不是源码附带的实验数据。

## 与主核 / AI 的关系

传统连接池控制的是连接占用，执行器并发限制控制的是执行槽；Weaviate 的节点预算从分片搜索入口延伸到这个分片的内部协程。对 AI 检索服务，它让一群昂贵查询共享有限预算，不会仅按 HTTP 请求数低估一次多向量查询的开销；但同一节点对全部获准用户共用一本账，不提供租户公平份额，也不把跨节点 RAG 流程自动合并成一次授权。

主核可借鉴三点：**grant 的持有窗口覆盖实际工作**、**预算与队列分别记账**、**同上下文重入不重复收费**。面向多租户的应用仍要在业务侧增加租户配额、请求截止时间、取消传播与成本明细。跨进程调用时还须核对：等待远端时继续持有本地额度，是否会让双方互相占住；请求取消能否传到正在等待的节点。当前均一池模型不能直接当作成本或公平调度的完整实现。
