---
project: weaviate
feature: rate-limiter-and-usage-limits
page_type: feature
schema_version: 2
refs:
  - path: usecases/ratelimiter/limiter.go
    symbols: [Limiter, New, TryInc, Dec]
  - path: usecases/traverser/traverser.go
    symbols: [Traverser, NewTraverser]
  - path: usecases/traverser/traverser_get.go
    symbols: [GetClass]
  - path: usecases/usagelimits/manager.go
    symbols: [ObjectCounter, Config, Manager, NewManager, CheckObjects, readLimit]
  - path: adapters/repos/db/usage_limits.go
    symbols: [LocalObjectCount]
  - path: adapters/repos/db/shard_write_put.go
    symbols: [PutObject, putOne, putObjectLSM]
  - path: adapters/repos/db/shard_write_batch_objects.go
    symbols: [PutObjectBatch, putBatch]
  - path: adapters/repos/db/shard_replication.go
    symbols: [preparePutObject, preparePutObjects, checkReplicaObjectCap, capRejection]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [CountAsync]
  - path: usecases/schema/class.go
    symbols: [AddClass]
  - path: usecases/schema/tenant.go
    symbols: [AddTenants]
  - path: usecases/usagelimits/errors.go
    symbols: [LimitName, LimitExceededError, ErrorCode, NewLimitExceededError, AsLimitExceeded]
  - path: adapters/handlers/rest/limit_exceeded_responder.go
    symbols: [newUsageLimitPayload]
  - path: adapters/handlers/grpc/server.go
    symbols: [withStatusCode]
  - path: usecases/config/config_handler.go
    symbols: [UsageLimitsConfig, validateUsageLimitsReplicationLinkage, dynamicIntSet]
  - path: usecases/config/runtimeconfig.go
    symbols: [BuildRegisteredRuntimeConfig]
  - path: adapters/handlers/rest/configure_api.go
    symbols: [configureAPI]
---

# 限流与用量：并发闸门、对象计数配额和入口边界

## 先讲个场景

一个检修知识库刚做完批量导入，夜间又要向几千名值班员开放查询。运维把写库、单条查询、新增租户混在同一张压力测试表里，发现两类失败长得相似，修复办法却不同：夜间查询在某一刻一起返回限流错误，过一会儿有些请求就能再做；导入持续扩容则可能一直碰壁，即使拆成小批也不一定因此扩容成功。运维要让读任务知道何时退避，让写入方知道何时清理数据或扩容，而不是对所有“忙”的提示采用同一种重试。

拿这张表前，先划清两个组件。本仓的限流器是一个进程内的在途请求计数器，没有秒数、令牌桶或租户表；用量限制则读配置阈值，检查对象和集合结构是否超出部署设定。两者都不是账单系统：会话结束、拒绝原因和实际容量要分别观察。以下以源码中的实际挂接点为准，说明为什么相似的两个拒绝应该在两台不同的地方解释。

## 一句话职责

`ratelimiter.Limiter` 给受限入口一个容量有限的在途占位，放行由 `TryInc` 决定，结束由 `Dec` 归还；`Traverser.GetClass` 是它能直接限制的那条查询用例。`usagelimits.Manager.CheckObjects` 在对象写路径读取异步存储计数，比较“已有加本次”与动态上限，并以 `LimitExceededError` 交还拒绝。对象配额由存储层收口，集合、租户和初始分片数的限制在 schema 用例检查；错误由协议层转为含配额标识的响应。限流不扣余额，配额也不安排查询排队。

## 机制是什么

### 反直觉的第一点：限流器没有统计时间窗口

源码只有一个原子整数和一个上限。它看的是此刻已经占位却尚未归还的查询数，不是单位时间内发出了多少次。因此可以把执行很快的查询接续送进来，也可以让一个等待很慢的查询一直占用名额。这里没有可供改变的“窗口长度”，也没有每次请求统一的速率。下图画的是逻辑计数随借用、归还改变，不是某个时钟里的消费记录。

<figure class="wiki-viz" data-viz="f84-rate-inflight-state" data-kind="collection-state" data-title="在途计数如何占位、拒绝和归还"></figure>

取上界为三，计数从零走到三，三个承载者分别持有一份在途占位。第四个发起者即使还没有做任何检索，也拿不到自己的占位；它不会增加有效计数，也不会在这里排队。某个在途查询结束后，借位归还，下一尝试才可能进入。拒绝与准入之间仍有竞争窗口，所以不要把“已经看到空位”理解为为某个指定请求永久预约。

### 两条路在名称上接近，内存与出口不同

限流器拒绝之后没有数据库记录，也无须等一次刷盘来决定放行；用量上限面对的是已经形成的数据或结构，其计数反映持久存储与 schema。前者坏处是忘记归还占位会占用容量，后者典型出错是计数更新晚于写入检查。两者的返回都必须由调用方处理，但查询限流不等于给对象上了额度，新增对象通过也不保证新增集合必然通过。下一张图把存储快照与本次增量放在一起看。

<figure class="wiki-viz" data-viz="f84-object-vs-checks-plot" data-kind="curve-plot" data-title="一次单条写入与普通读的额度分支对照"></figure>

数据上限设为十，快照为七，批量提出五条，总需求为十二，所以整片拒绝。对照右图，横轴从已计量基线零往前走，未超过上限前，可接受的申请量从十降到九；超过上限后柱子转为红色需求提示，`CheckObjects` 已经不通过。图只用算术剖面，不表示真实时段、读延迟或性能测试结果。若写库过程里还有流量，这个快照也会移动。没有上限时，这条检查被绕过而非变成无穷大。

<figure class="wiki-viz" data-viz="f84-usage-write-fork" data-kind="flow-chart" data-title="一次单条写入与普通读的额度分支对照"></figure>

图沿 `PutObject` 走到对象配额核验，并另列一条普通读分支供对照。满额时单条写入被拒，尚未进入 `putOne`；这约束的是一次写路线，而不是把其他读请求也变成同一笔对象额度。读者应注意两图用的是假定计数，不能拿它们推算某个集群此刻有多少空闲数据。

### 数量上限不提供存储回收和任何组合事务

对象上限不检查一块磁盘是否将满，也不把一条大向量和一条小标量当同样的字节量。一批对象必须全部来自已计量分片；冷分片不被展开来估算真实用量。确实碰到显式上限时，删除或下掉对象使异步计数降低，下一次检查才有空间；调大动态阈值也可能恢复写入，但二者都不是限流器的退避。对带复制的部署，还需要分辨入口、接收准备、复制提交和修复之间的不同责任。

## 数据结构长什么样

### 限流器：两个字段，三个动作足以讲清全貌

`Limiter` 的字段就是 `max int64`、`current int64`。构造器 `New(maxRequests int)` 将调用方传入的并发上限转成 `int64` 并初始化，计数从零开始。`TryInc` 返回是否取得位置，`Dec` 归还位置。它们没有保存租户、查询名称、请求标识或开始时刻：同一个实例上的所有准入者共用这一个集合，不需要按租户为它复制另一份计数。

| 操作 | 乐观计数路径 | 对外含义 |
| --- | --- | --- |
| `TryInc` 的准入路径 | 原子加一后，新值不超过上限 | 调用方取得一个位置，有责任归还 |
| `TryInc` 的拒绝路径 | 原子加一后发现超出，立即原子减一 | 调用方未取得位置，不能再替此次失败归还一份 |
| `Dec` 的正常路径 | 原子减一 | 结束一次已取得的占位，归还后才可被其他人竞争 |
| 无限制 | 上限小于或等于零，两个入口直接越过计数 | 不依赖计数的原子加减，也没有配额对象 |

该集合的本质是有限个在途名额，而非识别租户的身份表。大整数虽然足够表示廉价计数，容量仍是独立配置的；它不代表可以无限收发。通常靠 defer 确保资源路径成对，但这不是类型系统强制，源码中的重复归还讨论正说明调用纪律不可或缺。

### 额度配置：阈值与动态值分开；计数不归管理器私有

`Config` 的两个字段是指针：`ErrorMessage *runtime.DynamicValue[string]` 和 `MaxObjectsCount *runtime.DynamicValue[int]`。指针可以为空，不能把“字段未配置”等同于阈值为零。局部 `readLimit` 将空指针映射为负一；每次 `CheckObjects` 读取非空值，得到动态更新后的阈值，再以 `int64` 比较。配置对象中没有累计写入量或剩余余额缓存。

`Manager` 是指向阈值配置的门面，`counter` 字段依赖 `ObjectCounter` 接口，而不是自己维护总计。接口的 `LocalObjectCount(ctx context.Context, namespace string)` 返回本节点统计值。`db.DB` 在绑定处满足接口，实际实现 `LocalObjectCount`；重建管理器时就注入它。管理器创建只保存依赖，阈值不是每次构造时冻结进计数器的快照；被拒绝的错误独立于管理器，由 schema 代码也可通过自由函数构造。

`LimitExceededError` 带有 `Limit`、`Value int64`、`RenderedMessage`。人类可读文本可以通过模板换成别的措辞，但配额种类和阈值是独立字段。`Value` 在字节布局中是一个有符号整数，它与配置值是同一个数量语义，不是一份实时占用报告。空文本时，`Error()` 回退为带种类与阈值的默认句子；非空文本可能与外部模板保持一致，而结构化信息依然在相邻字段。

## 怎么实现的

### 查准入先把拒绝路径做成无副作用

`Traverser.GetClass` 开头就调用 `t.ratelimiter.TryInc()`。若返回假，直接交回速率限制错误，不进入后续引用深度探测、过滤校验、向量距离验证与 `explorer.GetClass`。准入成功立即登记 defer 的 `Dec`，不延到取到数据之后才注册。这意味着获准之后的校验失败或查询失败也要归还；相反，若开头已经失败，就不能因统一清理代码再归还一次原本没拿到的位置。

检查发生在 `GetClass` 中，不代表名字同为 `GetClass` 的每层函数都限流。`Explorer.GetClass` 是被它委托出去的检索执行层；`Traverser` 还有 `traverser_aggregate_test.go` 一类其他调用，不能看到同一个类型就把所有方法都算进一台限流器。这里的限制依附于构造函数并交给具体入口使用，不是全局读锁。通过它之后才做工作，也不保证所有最终发送到分片的请求与进入此方法的请求一一对应：内部展开和后续调用属于独立层。

### `TryInc` 只对越过名额的尝试回滚，胜出者往往要线性化

构造时 `maxRequests` 经转换到 `Limiter.max`。如果 `max <= 0`，调用 `TryInc` 直接返回真，根本不改变 `current`。否则，`atomic.AddInt64(&l.current, 1)` 做一次不可分割的加法，所得 `new` 是这一次加法的结果。例如两个请求都在容量内并行返回，最后到计数为三的那个看见三，另一个较早读取的“二”不改变三已经到达的事实。此时两者都能进入，因为没有别的胜出者跨过门槛。

若结果大于上限，拒绝者立即调用 `atomic.AddInt64(&l.current, -1)`，恢复自己刚加的份额。在并发眼睛里，别人看见的只是某个中间原子值，并不存在外加互斥锁前的一整段修改区间；原子保证的是单个计数操作不丢失彼此的更新，它不是排队秩序。`Dec` 也先检查 `max <= 0`。在启用情形，减去一取得 `new`，若小于零则尝试仅当当前仍等于该负值时，用比较并交换写回零。源码说这种负数本不应出现，除非客户端多归还。别的归还者可能已经修正值，因此比较交换可能失败，并不表示业务查询因此被拒绝。

### 就绪占位和失败回滚在测试里握了手

`limiter_test.go` 的 `TestLimiter` 用三演示连续允许三次、第四次拒绝，归还后名额重新可用。`TestLimiterUnlimited` 用负一显示一千次尝试可以全部通过，之后即使一直调用 `Dec`，下一次 `TryInc` 仍真。非正上限下 `Dec` 不参与清理那条因无限制而没曾累加的天平。并发测试 `TestLimiterConcurrently` 在拿到位置之后才更新受互斥锁保护的在途业务计数，记录至多三十，业务结束后再归还，证明活跃请求数可以得到这个上限的承载。

不应反推并发测试一定无失败：它只断言观察中的业务计数从不超过三十，没有断言一千个发起者里拒绝的数量或速率；拒绝是测试可接受的结果。如果把这组函数接到真实检索，要确保每一条成功借用的路径在退出时真正调用归还，且以这次查询拥有的名额为界。代码没有给请求贴唯一编号的保险单，账户式核对、信号量中断与所有权转移都需要调用方纪律。

### 被限流的是某个委托入口，不是一层租户隔离

`ConfigureAPI` 用 `MaximumConcurrentGetRequests` 构造 `Traverser`，再由 `NewTraverser` 将值交给 `ratelimiter.New(maxGetRequests)`。此处没有租户参数。进入 `GetClass` 的请求即使携带不同的主体、集合或过滤条件，在共享此实例时仍争抢同一 `current`。要理解多租户查询的公平性，需要看清哪个运行实例持有这个 `Traverser`，而不是假定每条请求的租户标签会自动分桶。

请求失败的协议形状也不是限流器模型的一部分。`GetClass` 的注释解释这一刻 GraphQL 没有其他合适的错误状态结构，因此以 `enterrors.NewErrRateLimit()` 返回让上层表达。计数器不置状态码、不附加重试时间或剩下的名额。所以本页不能用某一种 HTTP 或 gRPC 状态统称所有限流拒绝。某路径最终怎样呈现，还要在适配层有返回映射才能确定。

### 开启对象限额时先解决“谁数、数哪里”

`LocalObjectCount` 先在索引锁保护下复制符合条件的索引引用，再释放锁去逐索引计数，避免把遍历工作变成整段索引写锁持有。外层是非空 `namespace` 时匹配完整索引名提取的命名空间，否则可在同一本地范围内把所有索引纳入。随后每个已加载的 shard 沿 `ForEachLoadedShard` 迭代。在读取某个分片前还会对该名字拿分片创建锁，检验从索引表按名取到的是否仍非空，防止迭代之后有并发停用偏了计数。

`Shard.ObjectCountAsync` 取得 `helpers.ObjectsBucketLSM` 对应桶，用 `b.CountAsync()` 给出一个可转成 `int64` 的整数；没有对象桶时返回零。桶的 `CountAsync` 是磁盘分段的计数路径，不加入内存表里尚未写完新状态的在途内容。因此按磁盘已经刷出的观测来描述更稳妥，它也不是用来给账单定终值的精确对象清单。若干统计异常会令整体返回错误；单分片读取失败的局部路径有告警并跳过这个分片，读接口错误和特定失败跳过并不相同。

`CheckObjects` 首先宽恕真正的空管理器：接收者为空直接返回无错误；随后调用 `readLimit`，把空阈值表达成无上限，负值也直接放行。到需要计数时才识别“配置存在但未绑定统计器”的装配错误。随后解析类名的命名空间，等统计器返回已有量，执行 `current+n > cap` 判断。等于上限不拒绝，超过才拒绝，插入量单位是对象条数而非字节数。计数接口的错误包装成 `usagelimits: counting objects`；它不能被冒称已核实达到额度，也不是可据某种限流退避规则无条件重试的计数拒绝。

### 单条与批量在同一存储门面以不同粒度拒绝

`Shard.PutObject` 先更新写入活动，拒绝只读目标，再调用 `CheckObjects`，传入一个对象和当前 `Config.ClassName`。配额错误在这里直接交还，后面 UUID 二进制解析、向量检查、LSM 写入与索引更新都没达到。`putOne` 与复制层的提交任务是更底下的执行路径；把调用盲目搬去那里并不能替代这里的入口门面。这里检查发生在进入写入逻辑之前，刷新前仍可被并行写入竞争穿过。

`PutObjectBatch` 同样先检只读，然后在既不是复制修复、也不是变更日志回放的情况下调用 `CheckObjects`，传入的对象数就是 `len(objects)`。预计超出时把同一个配额错误复制成对应长度的错误数组后返回，不发生部分成功拼装。`PutObjectBatch` 检查一个批次；按索引分区以后，各存储分片看到的只是自己一片的输入，所以一条客户端大请求可能得到按分片临界值各不相同的批量结果，不能把每个入口都能整批拒绝推广为跨分片原子性。放行后调用 `putBatch`，方可按同步或异步配置进入批量存储组织。

特殊两条路径由上下文种类决定：`fromReplicaRepair`、`fromChangeLogReplay` 的批量绕过这次对象门检，它们复制集群已经接收的东西，不应因本节点临时计数而阻断。这个例外针对批量条件；不能给任意请求加相应标记来模拟调大阈值。放行也不意味着对象永久保存在一个分片上，更新、替换和删除会改变后续观测计数。

### 多写副本有个更早的准备门，还有一次有理由的例外

集群写准备不是等 commit 后才考虑额度。`Shard.preparePutObject` 先解析对象标识，调用 `checkReplicaObjectCap(ctx, 1)`，成功才把实际写入工作登记进复制任务表；`preparePutObjects` 则在登记批量任务前用批量长度检查。准备与提交间的时序很重要：准备时未超过，提交前可因其他成功写占去余额；这里不是预扣配额，不能理解成把全部准备请求永久保留出这么多位置。

`checkReplicaObjectCap` 的类名来自索引。若 `CheckObjects` 通过就照常准备，拒绝时还要看复制状态机的移动目标：若该节点是正在迁入此 shard 的 `MOVE` 目标，则放行这一层的限额拒绝。源码解释在一致性等级 `ONE` 下，源端可能已经单独提交，而迁移完成后会移除源，提前拒目标可能造成可接受的写丢失。文档指出这一豁免持续到移动达到已就绪阶段，不能把它描述成一切修复操作或任何迁移节点都无条件绕过。

`capRejection` 用 `AsLimitExceeded` 从错误链识别配额错误，将带结构化正文的 `replicaerrors.Error` 以 `StatusUsageLimitExceeded` 交回。其他错误走冲突类回传。它把本地与远端副本准备分支的信封对齐，但这不等于本地副本与远端副本拥有同一份对象点数：每个节点仍观察自己加载的分片。用量限制设计文档对部署范围和跨副本边界有专门说明，尤其不能据此推导任意副本数量和一致性等级下都严格不越界。

### schema 限制不是对象管理器每次代查

`UsageLimitsConfig` 把对象、租户、初始分片三阈值，与单独存放的集合上限区分开。`BuildRegisteredRuntimeConfig` 把已有 `DynamicValue` 引用挂到运行时可覆盖字段，让更新的值到达同一消费者。环境变量初始化和运行覆盖都不必重建对象存储或限流实例。`validateUsageLimitsReplicationLinkage` 在非命名空间集群存在对象、租户或分片配置时要求最大复制因子为一；集合上限被明确排除，它不是这里新增联动的一部分。命名空间启用时这个校验直接返回。

`AddClass` 在解析并应用命名空间分片覆盖以后读取 shard 上限。它拿到的 `DesiredCount` 与上限比较，超过就返回 `LimitShards`；多租户类按需分配租户分片，分片覆盖后用于检查的初始期望计数为零，所以这里的检查不等价于每个后续租户都会再经该检查。集合上限另有检查：非默认情况下本地 schema 可先拒绝，预制分片状态还承担提交前检查；文档明确前者可因本地落后而错过，权威检查在提交 filter。不能只看局部读取成功就断定多个并发创建一定不越过。

`AddTenants` 在真正创建租户的入口检查 `MaxTenantsPerCollection`。先得到现有的租户列表，能仅通过“现有数量加本次输入”判断时快速拒绝；否则对本次名字做增量计数，已存在名字不重复消耗，再次提交现有名字哪怕是自动建租户的路径，也不应凭空占新配额。最终总数超过阈值就返回 `LimitTenants`，此处拦截先于把新增租户请求交给 schema 管理器。后续修改已有实例配置也不重新套这个创建上限；它不是租户总存储量、活动分片加载数或全局对象去重账本的替代。

### 拒绝的报文稳定字段独立于文案与入口

`NewLimitExceededError` 把调用者传来的阈值和种类装入错误，再调 `RenderTemplate` 生成文案。模板的 `{limit}` 替换资源类型，`{value}` 替换配置阈值，空模板回退到 `"{limit} count limit of {value} reached for this instance."`。REST 的 `newUsageLimitPayload` 返回带 `ErrorCode`、`Limit`、`Value`、`Message` 的结构：对象写入、批量、集合与租户创建分别由自己的处理函数转成带此正文的 429；并非每种请求的同一数字码都意味着同一类失败。gRPC 的 `withStatusCode` 识别错误链中的用量错误，再映射为 `ResourceExhausted`，在结构化详情中带原因、域与元数据。文本可以随部署变化，稳定错误码与限额字段才是给程序分支用的东西。

## 一次操作里数据怎么变

先以对象限额为例。令上限为十，某节点当前已计量对象为七，单分片准备接受五条新对象。单条接口每次传入一，批量接口则一次传入五。`Manager.CheckObjects` 读动态阈值，从统计接口取回七，比较得到十二大于十，返回对象类别的额度错误。调用侧包成可识别响应；已计量数并未因这一次提议而变成十二，失败的提议也没有进入队列等着腾出位置。这里没有先写一条再算额度，所以不能用响应号数来还原“已存了多少”。

如果一次批量只提交三条，比较为九小于十，这次门检通过。后续成功落在内存表还不一定马上让下次异步快照变成十；已计量七的内容是统计边界，而非无论是否采用异步计数都必然可当作真实内容规模的精确保证。若此后在刷新前大批量并行通过检查，已经批准的请求可以一起落到存储，这属于检查与提交分离造成的可观察过冲。新数据刷成磁盘分段后，后续读取往往能看到增长；回收被删除或覆盖计数时也按桶所反映的对象条数变化，而不是按成功响应计数或客户端提交字节数变化。

对一种单分片批量，整批错误可以预先重复到每个输入位置，客户端不能把整片已拒绝当成内部写成功。若底层已有异步刷新，下一次写入看到的基线可不同；若用户改了模板，这一操作返回的新渲染只是文案改变，阈值字段才是配置比较结果。单独调整阈值不会回收对象、重置数据或替旧请求归还限流占位。另一端，查询在入口取得占位，内部校验或搜索抛出错误时 `defer` 仍然执行归还。若归还晚于一次外部调用，而调用对方已经超时，这个位置在被放弃前仍占着窗口；关闭一次慢查询和让限额计数变低是不同的治理动作。

## 关键取舍

**把并发控制变成两个整数字段。** 收益是没有频道、计时器或专门清理协程，拒绝可立即决定，归还一条路径也容易理解；代价是等待者必须自己退避，慢请求或忘记归还都会持续压缩其他有效工作。计数器不记录执行时间与请求来源，所以争抢公平和租户份额分配也无法从它自动推理出来。令牌桶会用额外的时间与额度状态换来持续节流，而这里的实现并不包含那部分。

**让对象门检靠近所有写入的收口处。** 对象限制并不在简单用例层强制，复制准备再补一次，因此真正写库的入口路径不会被遗漏；这样也比把计数放进管理器、每次写入改余额更容易保持单一事实来源。另一方面，入口与写入本身回去读一个异步值不是同一把锁保护的原子预算，阈值附近会有并发越界，且并非每个节点共享同样的对象视图。设计者显然选了热路径上较轻的校验，而非可串行化的全局账户。

**把文案变化留给配置，把种类留给响应。** 用时允许运维改提示，但调用方有稳定的机器可读代码，避免只匹配消息。与此同时错误处理仍分散在 REST、gRPC、副本准备和 GraphQL 这些出口，这解释了为什么“同一额度”可能被环境包装成不同路径的状态格式。理解一个拒绝要把核心门面和出口一起读，而不是只凭 `429` 或者“limit”一词认领同一实现。

## 边界与常见误解

- **是按租户限速的令牌桶吗？** 不是。`Limiter` 没有租户映射，也无数秒或窗口状态，`GetClass` 对其做的是共享在途并发准入。清单把限流概括为“按租户限请求速率”，源码并不支持。图中计数只表达占用名额；不能理解为某个时钟里的扣减记录。
- **阈值提高一定让延迟和拒收同步变化吗？** 清单若把它描述成源码里的性能拐点，并把图放在速率上限与延迟的关系上，则这页把它改成对象配额的算术示意。源码没有用该图校准延迟；预算提得更大可能增加并发任务，却不足以从两个整数推算实测响应时间或唯一雪崩点。
- **配额用满就是拒写而所有读都无条件放行吗？** 不是。对象配额确实由单条及批量入口检查，普通检索前不比对象用量；但查询有自己的并发拒绝和其他执行约束，集合、租户、初始分片的创建也会被拒。对象检查在存储分片门面，不是全链路最早的一层，复制准备和 schema 分别有自己的时序，不能声称所有拒绝都在最初入口。
- **未配置阈值就是零余额，或者一定通过吗？** 不是。空或负值是绕过对象门，空管理器也直接放行；有配置却未绑定统计器反而报错。检查通过仍可能被后续存储错误阻止，计数接口失败也可导致写入拒绝。只凭 `CheckObjects` 返回无错不能断定请求最终成功。
- **回复的阈值和实时物体数量相同吗？** 不是。`LimitExceededError.Value` 是配置阈值；实时基线与待写增量都没有成为错误中的当前点数。异步桶计数、冷分片跳过、批量按分片和复制移动例外，都是不能用响应简单反推体积的原因。对象配额也不等于存储字节预算、每日流量、账单金额或总磁盘剩余。

## 源码落点

| 源码位置 | 入口或符号 | 阅读用途 |
| --- | --- | --- |
| `usecases/ratelimiter/limiter.go` | `New`、`TryInc`、`Dec` | 并发计数、原子回滚、无上限和负数防护 |
| `usecases/traverser/traverser_get.go` | `GetClass` | 先取位置再工作，退出归还和拒绝出口 |
| `usecases/usagelimits/manager.go` | `Config`、`CheckObjects`、`readLimit` | 对象上限、命名空间作用域、动态读值 |
| `adapters/repos/db/usage_limits.go` | `LocalObjectCount` | 局部索引汇总、加载分片过滤和分片异常 |
| `adapters/repos/db/shard_write_put.go` | `PutObject` | 单条对象落盘的额度门 |
| `adapters/repos/db/shard_write_batch_objects.go` | `PutObjectBatch` | 批量计数、整体拒绝和复制例外 |
| `adapters/repos/db/shard_replication.go` | `checkReplicaObjectCap`、`capRejection` | 写准备门、迁移目标例外、副本结构化返回 |
| `usecases/schema/class.go` | `AddClass` | 集合及初始分片配额的创建路径 |
| `usecases/schema/tenant.go` | `AddTenants` | 新租户申请与提前返回的计数 |
| `usecases/usagelimits/errors.go` | `LimitExceededError`、`AsLimitExceeded` | 结构化阈值、稳定错误码与错误链判断 |
| `adapters/handlers/rest/limit_exceeded_responder.go` | `newUsageLimitPayload` | 用量错误到生成响应正文 |
| `adapters/handlers/grpc/server.go` | `withStatusCode` | 用量错误到结构化 gRPC 状态 |

本页讲述源码中实际可追的机制；在上述函数里，`TryInc` 的计数与 `CheckObjects` 的判定是核心。结构化错误与适配代码负责把已作出的同意或拒绝传到客户端，不应从中倒推出尚未存在的令牌桶或共享数据库余额。

## 参考

- [限流器实现](https://github.com/weaviate/weaviate/blob/main/usecases/ratelimiter/limiter.go) 与 [对应测试](https://github.com/weaviate/weaviate/blob/main/usecases/ratelimiter/limiter_test.go)：先看原子增减，再对照并发时到底断言了什么。
- [用量限制设计说明](https://github.com/weaviate/weaviate/blob/main/docs/usage_limits.md)：阈值入口、支持范围、计数源、批次与副本限制的已知例外。
- [Traverser 构造与调用](https://github.com/weaviate/weaviate/blob/main/usecases/traverser/traverser_get.go)：对照配置中的最大并发查询数如何变成在途占位。
- [Go 语言 context 文档](https://pkg.go.dev/context)：用于理解取消与请求期限，不把它们当作原子并发计数器的替代品。

## 与主核 / AI 的关系

对向量数据库而言，查询吞吐与写入空间是两条不同成本曲线。一个压力测试客户端只盯超时和重试次数，容易把本页两类拒绝误当成同样的拥塞；分析检索体验时必须区分活性名额是否被占满、对象增长是否越过部署配额。若一个智能助手自动修库，遇到查询限流应控制为客户端的并发和退避，遇到对象配额则应报告资源种类、阈值及需要清理或调整的配置，不能反复用批次重试来绕过拒绝。

与存储核芯的其他章节相连时，本页看到的是准入与额度，不是向量距离、索引精度或副本一致性协议本身。异步计数和副本准备的例外让小额度门槛能落在热路径上，但那是局部效率的取舍。把这些可见范围、非计费性质以及尚未被强制统一的出口如实分享给下游，才能避免智能决策把某个节点的观察值错当成整个集群的共享预算，也避免比较不同数据库时误以为名字相同的限流器必然采用相同算法。
