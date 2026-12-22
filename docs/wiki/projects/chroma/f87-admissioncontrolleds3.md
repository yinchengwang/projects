---
project: chroma
feature: admissioncontrolleds3
title: AdmissionControlledS3Storage：在对象读写入口限额、合并读，而不是在业务层推迟任务
page_type: feature
schema_version: 2
refs:
  - path: rust/storage/src/admissioncontrolleds3.rs
    symbols: [AdmissionControlledS3Storage, ACStorageProvider, RateLimitPolicy, CountBasedPolicy, StorageRequestPriority, PriorityHolder, InflightRequest, InflightRequestContext, InflightRequestCleanupGuard]
  - path: rust/storage/src/config.rs
    symbols: [AdmissionControlledS3StorageConfig, CountBasedPolicyConfig, RateLimitingConfig]
---

# AdmissionControlledS3Storage：在对象读写入口限额、合并读，而不是在业务层推迟任务

## 先讲个场景

合拢会把新数据写入对象后再发布版本，召回端随时可能读回某个索引文件。多个工作请求可能恰好读取同一个不可变文件，另一个时刻又有许多上传同时推进。若每条业务调用都自行创建 S3 客户端和并发策略，就会重复管理连接、等待和取消；请求相同的字节也会被各取一次。`Storage` 的统一入口里有一个准入包装器，把这些控制放到真正调用底层存储的那一端。

这里多做两件事：读同一组键时尝试共用一个在途取数，写入及读取分别经过计数型许可。重要的反复之处是它叫 count-based，不是用读取字节数除带宽得睡眠时间，也没有按业务租户分配独立配额。它通过同步信号量限制执行权限，较少地压制同时开始的上层任务；通过原子锁和通知，协调共享消费者。下面用默认配置和短读取路径解释哪些行为确实存在，哪些能力需要上层或不在此实现中补齐。

<figure class="wiki-viz" data-viz="chroma-admission-control-pools" data-kind="array-segments" data-title="不是字节切片：同步信号量每个槽的容量、租借与优先级比较"></figure>

## 一句话职责

`AdmissionControlledS3Storage` 包装 S3 或 GCS 风格 provider，在多个读和写上经 `RateLimitPolicy` 取得许可；普通读通过 `outstanding_read_requests` 表按组合键合并正在进行的取数，把同一结果与 ETag 投递到多个消费者的 sender。它保留底层存储的错误和业务结果，不是事务库、分布式配额中心，也不是全方法的统一节流器。

## 机制是什么

### 权限点到底在入口的哪一层

`Storage` 的 `AdmissionControlledS3` 分支委托到这个包装器。S3 `Storage` 方法可先选具体调用类型，包装器实际却不必原样重做所有底层函数。例如 `RateLimitPolicy::enter` 的受理、计数和等待发生在 `AdmissionControlledS3Storage` 自己的 `read`、`put_bytes` 等路径中。多数底层 S3/GCS 客户端在它之下，不会反过来参与新建每层独立的计数池。使用准入包装器可以减少业务代码知道 token 和对象的对应规则，但调用者仍需选择 `GetOptions.priority` 和 `requires_strong_consistency` 这类参数，明白缺省值所走的分支。

`ACStorageProvider` 的分支是 `S3(Box<S3Storage>)` 与 `Object(Box<ObjectStorage>)`。包装器保存 `storage`、`rate_limiter`、读请求表及指标，另有一个实例级的 `spawn_fetches` 开关。`RateLimitPolicy` 目前是 `CountBasedPolicy` 的枚举样子。图三把“发起等许可”“共享取得的结果”和“真正取得授权的操作”分开，避免把一次业务调用里的所有步骤都算成许可持有期间。图四展示究竟是哪些层保存状态，不能用物理上存在算法来声称底层存储组件已内嵌配额。

<figure class="wiki-viz" data-viz="chroma-admission-control-layers" data-kind="layer-graph" data-title="同一包装器的执行业务线：读取表、限额、深度的 provider 以及取消边界"></figure>

### 计数不是吞吐量：逐槽容量和跨级借用

`CountBasedPolicy::new(max_allowed_outstanding, bandwidth_allocation)` 为 `bandwidth_allocation` 中每一个权重建立一个 `tokio::sync::Semaphore`，给该槽的许可数为 `(max_allowed_outstanding as f32 * allocation).ceil() as usize`。配置默认 `max_concurrent_requests = 30`，`bandwidth_allocation = [0.7, 0.3]`，逐项乘后向上取整是 21 和 9。所以展示中合计可以是 51 个可用格，而非把 30 当作 kit 两个槽之和；源码没有在这个构造函数再缩一次总预算。`bandwidth_allocation` 的名字指 priorities 的配置方式，不是实时统计 I/O 字节后重新分配。权重也不应由读者自行假定可任取负数或任意项数，代码建立每个带权许可时并未对所有配置值加显式校验。

`StorageRequestPriority::P0 = 0` 是默认优先，`P1 = 1` 是较低优先；`lowest()` 返回 P1。`CountBasedPolicy::acquire` 每次先读当前 `PriorityHolder` 的优先级，然后在 semaphore 数组 `current_priority..=lowest` 的范围中逐级 `try_acquire`。该数组按优先级索引，`lowest` 也受数组长度减一约束。P1 请求没有较低槽可借，P0 请求在本级无空时能尝试许可更低的槽。高优先级只是先看高槽，而不是某个线程、租户或客户端被永久钉在独立配额上。

若每级都没有立即借到许可，则进入等待。对于来自 in-flight map 的普通读，等待被包在 `tokio::select!`：一边是广播 receiver 的升级/关闭提示，一边是当前槽的异步 `acquire`。收到提示后回循环重新读优先级与重新尝试槽位，不因为广播到达便获得许可。广播落后可记警告并重新尝试；关闭则将本地 receiver 清成空，之后沿没有通知的方式等待许可。无 receiver 的路径直接在本级拿许可。已拿的 token 不会因优先级将来变化而再迁移，返回值是 `SemaphorePermit<'_>`；它延长到持有者的 future 结束或被取消。选高优先级的查询更早有机会拿到高槽，但不是公平调度器的硬保证，也不是发出业务调用的时间顺序。

### 优先级怎样记住被多个消费者共同关心的取数

`PriorityHolder` 存两个 `Arc<AtomicUsize>` 计数。持有者从初始 `StorageRequestPriority` 调用 `add_priority`；读取各等每级时执行对应的 `remove_priority`，并用返回值判断是否从不再有该优先级持有者变成空。`InflightRequestContext` 包含 priority holder、可选的 priority upgrade broadcast sender 和一个 `finished` 原子标记。`maybe_update_priority` 在互斥锁内增加一次要求；若新的请求优先级比之前高，发给广播只为让 receiver 回循环重查。本地等级变化不是改写底层 S3 请求的 HTTP 优先级头，也没有给排队中的 future 重新编对象编号。一次合并中多个消费者的读取要求累积，消费者清理时只能移除自己那一份。

`InflightRequest` 把 context 与一组 `oneshot::Sender` 放在一起。它临时接管一组读请求 Notifications：取数完成时一次向下游多个消费者送出同一个 `Arc<dyn Any + Send + Sync>` 及可空的 ETag 数组。结果装成已处理的 `FetchReturn`，不再套一个单对象的专属结果类型；由泛型参数和闭包决定转换后怎么消费。`InflightRequestCleanupGuard` 在终止或取消时移除自己的表项，关闭尚未被消费者接收的请通道，并清理优先级引用。此处的取消和带成功结果的完成是不同性质的状态，不是跨节点的 failover。


## 数据结构长什么样

### 包装器的表和容量绑定同一份限额对象

`AdmissionControlledS3Storage` 的 `outstanding_read_requests` 是 `Arc<std::sync::Mutex<HashMap<String, InflightRequest>>>`，键是 `keys.join("|")` 的合并结果，而不是每条单独记录一个 S3 response。它的读表只能短时间持有，锁 guard 应在 `.await` 前退出；函数内特意用块范围限定，否则 future 的 Send 会被破坏。读表、限额器、指标各自分开，metrics 是 `AdmissionControlledS3StorageMetrics`；不是权重表与数据段共处一个连续数组。

`GetOptions` 的结构把 `priority`（默认 P0）、`requires_strong_consistency` 和 `request_parallelism` 分开；`DeleteOptions` 只有 priority。包装器的 `delete` 透传底层，没有像读那样用读表或先取许可。`PutOptions` 有 mode、priority、cmek；具体写路径只把 priority 传给 `PriorityHolder`。`put_bytes` 的小对象和分块是一次写操作里不同的许可寿命，不能假设存在一个“阶段状态杜勒斯数组”。图中的“许可格”是同步计数的可观察占位，非按文件字节分配的内存区。

### 批读的返回结构与共享读的结果结构

`BatchFetchResult` 是 `Result<(Arc<Vec<u8>>, Option<ETag>), StorageError>`。`get_with_e_tag_internal` 可以让给定 keys 的单项读取结果按输入顺序组成一批，再交给可拥有所有权的 `fetch_fn` 消费。成功内容被克隆为多个 `Arc` 引用，错误也保留按 key 的位置；ETag 有值与否分开返回。统一结果函数若加工某返回种类失败，错误会从当前执行路径向外返回，不能被强行补成成功空值。这样的数据结构没有合并不同租户的原始字节：它共享的是当前 VM/进程构造的取数结果，且只在仍占着同一个 in-flight 记录时可达。不同键组成的 `composite_key` 被当成一个业务批的标识，不是对象内容的哈希，也不是跨节点的协调键。

批量读取以 `fetch_batch` 为入口；单键的 `fetch` 和 `get_with_e_tag` 通过只处理首项的 closure 复用。返回里的 `None` ETag 与错误不是一个东西；一个批有强一致性选项时，先走另一条内部强一致函数。该函数的每个键 `read` 独立，没有上面用锁插入 in-flight 表的步骤；因此不能从通常的合并形状推断强一致选项也会合并同键读。

### 计费用 bit 槽与字节切片完全不同

`CountBasedPolicy.remaining_tokens` 存多个 semaphore，计数器是“可并发许可”数，并非文件大小；单个许可期限由 `enter` 的 RAII/permit 给出。宏大的 read 可能只拿一枚请求 token，由分片循环再逐片申请，因此不同存储操作的许可数分别对应读 key、读 range 或写 part。`outstanding_read_requests` 这些 Metric 的计数器也会增减；其命名中有 read/write waiting for token，但不会选择哪个 future 真正取得 token。等待者可能因为广播、取消或原始函数错误返回而没有发生那次底层请求，所以观察数和最终吞吐之间不存在固定的推导公式。

## 怎么实现的

### 查重表的检查和插入只有一个持有者

普通的 `get_with_e_tag_internal` 先判断 `requires_strong_consistency`，为真时逐键走独立 read，全部等完仍由共用 `execute_batch_fetch` 转换结果。普通情况构造 composite key，然后进入最多两次的取数尝试。这里统计的是 caller 的取数尝试，不等于两次完整对象 GET；已有在途记录时，调用只加入等待。它先锁住读表，查看是否有同键在途请求；若已有则只追加新 sender，记优先级与合并，随后释放锁并等自己的 oneshot receiver。新建分支也准备 receiver、优先级 context 和 guard，在仍持锁时插入表项。已有记录里多个消费者的回收和新建都在同一张表上协调，避免把不同次请求误当成同一批。

当调用者提前丢弃了自己的等待 future，保护对象会清理。表项里没发的结果被丢弃时 oneshot 关闭；仍想接收的 waiter 得到 Closed。此时若另一个等待者抛出给调用者的是 Generic，包装包有机会让读重跑一次，而不是立刻把它当对象业务不存在。`finished` 固定标记以及 Drop 时防同优先级重复清理，避免重复发通知或让退出路径误操作。这里的特别处理没有给业务写入自动重试语义；恶意或重复的副本由上层处理。

### 真正发起读：独立任务、调用者取消与异步释放

新建取数的那段 async future 为所有 keys 构造检查调用，读各自 `parallel_read` 或 `read`，再用 `join_all` 等待全到。它不把查询结果变成另一套业务逻辑，而是把结果加工交给 `execute_batch_fetch`，同时将各项 ETag 依原位置带出。之后在锁内移除 composite 表项，`complete()` 以及让 cleanup guard 完成；最后把结果送到该次 in-flight 的各个 `oneshot::Sender`。一个 sender 已被丢弃时不停止已准备的同一份结果投递，投给剩余消费者。

是否 `tokio::task::spawn` 由一个布尔决定，默认 `false`。为真时独立任务在第一次 send 后仍可继续工作，直到其取数、格式转换、map 清理与发通知完成；丢弃上游等待并不等于已经取消该任务。为假时 task 被直接 `await`，丢 caller 可能把整条 future 一并中止。源码的注释指出曾直接放开 spawn 数量，可能增长 runtime 队列，因此默认沿等待调用方路径；准入计数本身不负责自动让这种任务数持有到有界范围。spawned 也不等于 `spawn_blocking`，目标仍是异步任务，图在这里只表示控制权与取消命运。

### 写时别把业务大小当成 token 数量

`put_stream` 先建优先级持有者，再等一次 `enter`，在同一次 await 外层把 permit 保持在函数作用域；流读取/上传由同一调用受到这个许可保护。`put_file` 用 `tokio::fs::read` 读取，后续转成 bytes 再走 `put_bytes`，该路径对文件尤其会给到期许可。本地文件写、非 S3 provider 的 Not supported 是一项能力限制而非限流错误；包装器的 Object 分支在 `put_stream` 明确返 `NotImplemented`，却可在 put_bytes 路径接受 Object provider。

`put_bytes` 小对象求 `oneshot_put` 前 `enter` 一次，许可保持到上传返回。普通 multipart 分支交给 `rate_limited_multipart_upload`：AWS 先准备 upload ID，后为每个部件 future 调用 `enter`；GCS 风格先取 multipart upload handle，再逐个部件拿许可。两者都把并发部件集交给 `buffer_unordered`；落地阶段完成提交另在 permit 范围外，失败路径的中止与后台需要结合各自底层实现。这里并不存在按 bytes 大小扣去若干 token 的公式；一个上传大块里并发通信的部件要单独取得可执行权限，初步建传输句柄本身也不等于已经获得后续每一片的许可。


## 一次操作里数据怎么变

以一次普通同键 `get_with_e_tag` 为例。初态是读表没有该 composite key，内部原子计数可能已有别请求。第一人进范围块锁表发现无项，插入含 oneshot sender 的 InflightRequest，退出锁，尚未拿令牌，更不能说一次上游读取已经发生。进入 `read` 等待 `enter` 给的 permit；获许可后真实调用 provider 取 bytes 与可选 ETag，仍把结果送回已安排的收尾。若另一名普通调用者的同键查询在持有中段到，读表命中且把新 sender 加入现有项，仅等自己的 receiver；它没有再次取同一个对象字节。等所有需要的键出现或错误返回后，结果所有引用再逐项交付。

优先级的变更只影响已经锁住表并读到 holder 的这次合取。低优先级旧消费者落库，高优先级来的队列后添一项，高请求能触发通知并换到更有利的槽；等待中 future 永远在重查，但不把原先借来的 permit 按新级别改写。假设原读只得到令牌后正做远端响应，小头和三份实际读或写都会被允许分别经过自己的令牌点；全流程的实际并发可能不是一位业务请求占一个槽。即使并发预算看似“许可数够”，真正服务端的速率、超连接或错误仍会限制它，限流不是完成时延的公式。

完整操作返回时，先移除复合读表项与唤醒等待者，真正 provider 的响应已存在。若等待者取消，收到 closed 的 one-shot 调用可以重跑一次，随后返回结果或 Generic；这里不会自动改写未提交的业务版本。若 `spawn_fetches = false` 且取消发生在 remote 读未完，任务提前退出，还没发出的请求未达的环节就不会被代其执行完。图五把命中、错过、强一致绕过表、取消和关闭再试分开，用节点来追踪哪一种实际经过；它与图二单次取数许可示意不是两套实现。

<figure class="wiki-viz" data-viz="chroma-admission-control-trace" data-kind="trace-path" data-title="普通合取、强一致读、取消和第二次尝试走到的点各不相同"></figure>

## 关键取舍

在存储入口排队的好处是需求集中且无需业务代码逐一用 semaphore 包住 I/O，每个底层执行者能够以同一套许可和统计看问题。代价是业务要把三份选项传完整：等待还是强一致、高还是低优先、是否要求并行读取。封装不挑选业务意义，也不把限流遥测当性能真相。把强一致读排除在合取之外是本实现的路径选择，不是它总保证更强一致性；读回值可比性仍由后端和选项支持决定。

`spawn_fetches` 让改选取消策略变成配置取舍。独立任务可以让已经开始的共享取数不受一个消费者取消影响，却可能积压等待 runtime 执行的任务；false 不留下这个额外未受上游取消影响的任务，但是否真的使用独立任务由该开关决定。对已经有多人共享的语义，需要兼顾 future 的完成检查、优先级增减和持锁边界；这是用一些局部协调代价换取字节读取去重。按优先级槽召回只是提升高优先级争用机会，而非严格保证低请求永不先通过。字节配额有完成时延之外的收益，但不等于按对象或按租户精确带宽账本。

## 边界与常见误解

- **不是桶、租户或全集群的刚性上限。** 每个包装器实例有自身 semaphore；多副本与底层重试不在该许可变量里自动汇总。默认两项的 21 加 9 也不是全体消费者按总和 30 才执行；每槽按优先级共享，超出默认总配重的代码或其它操作要先看实现。调度仅改变 admission 时机，不保证绝对顺序。
- **不是按字节控制的流量整形。** 每个请求占的是有限 concurrent permit，下一组读取分片或写入分片另挣授权，没有持续把已读写字节数除以速率再睡的算法。`bandwidth_allocation` 是槽权，不能如字面宣传成实时网络带宽分配；1 个入口许可下也可以有若干硬件并行读取在其内部。服务端还会自己的限流，仍要检查访问权限、错误码、超时和请求重试，不能把本开关当绝对保护。
- **合取键不是存内容与身份共同决定。** `keys.join("|")` 未标明转义方案；不同构造的批或者键中含分隔符，不要在缺少约定时主观假定不会碰键。普通批读是多对象合并，强一致读及写不借同一次结果；错误不结成一份所有 waiter 都可任意改写的响应。取消时尤其别断言远端效果已经回滚。
- **不是每个函数都按同一套规则限流。** `delete` 与 `delete_many` 透传，`copy` 明确不经 AC，`confirm_same` 是对底层 head 的透传代理。Bulk 删除不能从外层一次成功得到一条 oplog 结论。图三改流写有不同 issue；Object 的 `put_stream` 未实现，S3 才可走这套包装器方法。`spawn_fetches=true` 也不保证请求启动后可强制取消，更不是跨节点的任务恢复保证。

## 源码落点

- [准入包装器的实际实现](<D:/opensource-repos/vector/chroma/rust/storage/src/admissioncontrolleds3.rs>)：`AdmissionControlledS3Storage`、`RateLimitPolicy::enter`、`CountBasedPolicy::acquire`、`get_with_e_tag_internal`、`strongly_consistent_get_with_e_tag`、`parallel_read` 以及写入口。适合具体核对 `PriorityHolder` 的增删、广播条件和 `InflightRequestCleanupGuard::drop` 的清理边界。
- [限流配置](<D:/opensource-repos/vector/chroma/rust/storage/src/config.rs>)：`CountBasedPolicyConfig` 的默认 30 与两项权重、`GetOptions` 中相关开关及 `AdmissionControlledS3StorageConfig.spawn_fetches` 默认值。这里的说明不是扩容与调优建议。

## 参考

- [Chroma 的准入包装器源码](<https://github.com/chroma-core/chroma/blob/main/rust/storage/src/admissioncontrolleds3.rs>)：`AdmissionControlledS3Storage`、`InflightRequest` 与 priority 计数；以实际函数与类型为准，不以配置术语替代实现。
- [底层存储与准入接入](<https://github.com/chroma-core/chroma/blob/main/rust/storage/src/lib.rs>)：`Storage` 的变体路由与 `Storage::get` 的读取逻辑； `confirm_same` 是否豁免还需带着具体方法读，不把所有 read 一概并入同一条路径。

## 与主核 / AI 的关系

主核在本地事务与缓冲管理里安排读写，面向向量数据的系统还要通过外部对象存储统筹并发搬运。准入包装器利用暂存读表和限额来限制真正的存取时刻，减少相同字节被多消费者分别取走，同时保留业务层的进度。它不决定模型表示、训练参数或召回质量，也不替上层生成最终版本声明。借鉴时，应将并发许可、纠错策略与存储数据的准确版本分开；可调限流只能减轻争用，不能通过它宣称主核已有分布式调度或被限流的检索结果一定更准确。
