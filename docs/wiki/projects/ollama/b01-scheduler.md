---
project: ollama
feature: scheduler
title: 调度器
page_type: feature
schema_version: 1
refs:
  - path: server/sched.go
    symbols: [Scheduler, LlmRequest, runnerRef, ByDurationAndName, loadedModel]
---
## 一句话职责

管请求的排队与模型的生命周期：谁在等、哪个模型已加载、显存不够时先卸谁、新的请求该交给哪个 runner。

## 机制是什么

**ollama 的调度问题与 vllm / sglang 完全不同。**

**vllm / sglang 的调度是「把多个请求塞进一个批」**——**批次是核心概念**。

**ollama 的调度是「把请求交给一个个独立的 llama-server 进程」**。**因为每个 runner 是一个独立的 OS 进程，各自有自己的 KV cache 与上下文**。

**所以 ollama 的调度器要解决的核心问题是**：

1. **并发度**：**一个模型要开几个 runner 进程？**（`numParallel`）——**开多了显存不够，开少了排队**；
2. **显存预算**：**能同时装下几个模型？**——**装不下就要先卸载**；
3. **排队策略**：**新请求来了，是等已有 runner 空闲，还是新开一个 runner？**；
4. **模型切换**：**请求的模型没加载，要卸掉别的模型来腾地方吗？**

**这四个问题里，第 2 个（显存预算与驱逐）是最 ollama 的**——**因为「一个进程跑一个模型、显存装不下就得换」是消费级设备上的常态**。

## 怎么实现的

**`Scheduler` 结构在 `server/sched.go`（1853 行）**：

```go
type Scheduler struct {
	pendingReqCh  chan *LlmRequest
	finishedReqCh chan *LlmRequest
	expiredCh     chan *runnerRef
	unloadedCh    chan any

	// loadedMu protects loaded and activeLoading
	loadedMu sync.Mutex

	// activeLoading is the model that we are currently working on loading,
	// including by evicting one or more other models. We can only load
	// one model at a time but new requests to models that already loaded can
	// happen in parallel
	activeLoading llm.LlamaServer
	loaded        map[string]*runnerRef

	loadFn          func(req *LlmRequest, systemInfo ml.SystemInfo, gpus []ml.DeviceInfo, requireFull bool) bool
	newServerFn     func(...) (llm.LlamaServer, error)
	getGpuFn        func(ctx context.Context, runners []ml.FilteredRunnerDiscovery) []ml.DeviceInfo
	getSystemInfoFn func() ml.SystemInfo
	waitForRecovery time.Duration
}
```

**四个通道构成了调度器的骨架**：

- **`pendingReqCh`**：**待处理的请求**；
- **`finishedReqCh`**：**完成的请求**；
- **`expiredCh`**：**超时的 runner**；
- **`unloadedCh`**：**被卸载的 runner**。

**「用通道而不是直接调用」是 Go 特有的优雅之处**——**调度器的主循环是一个 `for { select { case ... } }`，四个通道的事件都能被平等地处理**。**这与 sglang 的 `event_loop_normal` 是同一形态**。

**`loadedMu` 与 `loaded` 的注释值得细读**：

> activeLoading is the model that we are currently working on loading, including by evicting one or more other models. **We can only load one model at a time** but new requests to models that already loaded can happen in parallel

**「同一时刻只能加载一个模型」**——**因为加载是要抢显存的**，**两个模型同时加载会互相超卖显存**。

**但「已加载模型的请求可以并行处理」**——**这个区分很重要**：**加载是排他的（exclusive），推理是并行的（concurrent）**。**这解释了为什么 `loadedMu` 只保护 `loaded` 与 `activeLoading` 两个字段，而不是保护整个调度**。

**「函数注入」是这个结构最值得学的地方**：

```go
loadFn          func(...) bool
newServerFn     func(...) (llm.LlamaServer, error)
getGpuFn        func(...) []ml.DeviceInfo
getSystemInfoFn func() ml.SystemInfo
```

**四个依赖全部是函数字段，而不是接口或具体类型**。**这带来两个好处**：

1. **测试时可以替换成假的**——**不需要真的起进程、不需要真的查 GPU**；
2. **避免了包循环依赖**——**`scheduler` 包不需要 import `llm` 包的实现细节**。

**「用函数字段代替接口」是 Go 里处理「可选依赖」与「打破循环依赖」的轻量手法**。

**`runnerRef` 是「已加载模型的引用」**——**它持有一个 `llama.LlamaServer`（也就是那个进程）加上一些元信息**。

**`ByDurationAndName` 是一个排序函数**——**「按运行时长与名字排序」**。**这个排序规则很关键**：

- **按时长排**：**优先卸载「跑得最久但没人用」的**——**这是 LRU 思路的变体**；
- **按名字排**：**同样条件下按名字排，保证顺序确定**。

**「排序必须确定」这一点在多处出现**——**与 llama.cpp 的分词 tiebreak 是同一原则**。

**`loadedModel` 是「已加载的模型」**——**注意它带锁访问**。

**`waitForRecovery` 是「恢复等待时间」**——**当所有 runner 都失败时，调度器要等一段时间再重试**，**而不是立即空转重试**。**这是「失败后的退避」**。

**`loadedModelsForName` 的注释揭示了一个并发正确性的细节**：

> The models are read-only after resolution, so callers may use them after releasing loadedMu even if a runner unloads in the meantime.

**「模型在解析之后就是只读的，所以调用方可以在释放锁之后继续使用它，即使此时 runner 被卸载了」**。

**这是一个精妙的所有权设计**——**Go 的 `atomic.Pointer`（`runner.model.Load()`）让「取一个快照」与「持有锁」解耦**。**「在锁内取指针、锁外用对象」是 Go 里避免锁竞争的标准手法**。

**`model.ParseName(m.Name).EqualFold(name)` 是「模型名的大小写不敏感比较」**——**用户输入 `Llama3` 与 `llama3` 应该指同一个模型**。

## 关键取舍

**源码事实：** `Scheduler` 在 `server/sched.go`（1853 行），字段含 `pendingReqCh` / `finishedReqCh` / `expiredCh` / `unloadedCh` / `loadedMu` / `activeLoading` / `loaded map[string]*runnerRef` / `loadFn` / `newServerFn` / `getGpuFn` / `getSystemInfoFn` / `waitForRecovery`。

**源码事实：** 注释写「activeLoading is the model that we are currently working on loading, including by evicting one or more other models. We can only load one model at a time but new requests to models that already loaded can happen in parallel」。

**源码事实：** `loadedModelsForName` 注释写「The models are read-only after resolution, so callers may use them after releasing loadedMu even if a runner unloads in the meantime」；用 `runner.model.Load()` 取快照、`model.ParseName(m.Name).EqualFold(name)` 做大小写不敏感比较。

**源码事实：** 存在 `ByDurationAndName` 排序函数与 `waitForRecovery` 退避时长。

**架构推论：** 「加载排他、推理并行」是**「资源获取的粒度决定并发模型」**的具体体现。**数据库里同理**——**「取一个锁（写锁）是排他的，但要读锁（共享锁）可以多个并存」**。**ollama 把「加载模型」当成写锁、「推理」当成读锁**。

**架构推论：** 「函数注入而非接口」在 Go 里的价值是**「打破包循环依赖 + 便于测试」**。**与 vllm 的「构造函数注入 Python callable」是同一手法**——**llama.cpp 用的是「虚函数表」，而 Go 用「函数字段」**，**后者更轻但只能替换行为不能替换整个类型**。

**架构推论：** 「取快照后放锁」揭示了**「锁的保护范围应该尽可能小」**。**如果整个处理过程都持锁，一个慢的模型加载会阻塞所有请求**。**ollama 的做法是「锁内取指针、锁外干活」**——**这与主核的「latch 只保护 latch 本身的读写、不保护临界区」是同一纪律**。

**架构推论：** 「按时长排序驱逐」是 **LRU 的改良**。**纯 LRU 按「最后使用时间」排，纯 FIFO 按「加载时间」排**；**「按运行时长」意味着「一个模型跑了很久就优先被卸」**——**因为「跑得久」往往意味着「体积大、显存占用多、换掉收益大」**。**这是「按资源占用而非仅按时间」的驱逐策略**。

**架构推论：** 「失败后要等 `waitForRecovery`」是**「避免失败风暴」**的纪律。**如果 GPU 被 OOM 杀掉了，立即重试只会再 OOM 一次**——**必须等资源恢复**。**这与主核的「连接失败后要退避重连」是同一类保护**。

**架构推论：** 「模型名大小写不敏感」是**「用户输入的模糊性要在系统内部消化」**的例子。**把模糊性在入口处解决掉，内部就只处理规范形式**。

对 agent 工程最直接的价值有五条。其一，**「加载排他、推理并行」**：agent 的模型加载（冷启动）与推理要分开看待。其二，**「函数注入打破循环依赖」**：agent 的模块依赖该用注入而非直连。其三，**「锁内取指针、锁外干活」**：agent 的锁保护范围要尽可能小。其四，**「按资源占用驱逐」**：agent 的实例池淘汰应优先卸「占资源多且闲置」的。其五，**「失败后要退避」**：agent 的模型加载失败不能立即重试。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/sched.go` | `Scheduler` | 调度器主体 |
| `server/sched.go` | `Scheduler.pendingReqCh` | 待处理请求通道 |
| `server/sched.go` | `Scheduler.finishedReqCh` | 完成请求通道 |
| `server/sched.go` | `Scheduler.expiredCh` / `unloadedCh` | 超时与卸载事件通道 |
| `server/sched.go` | `Scheduler.loadedMu` / `loaded` | 已加载模型表与锁 |
| `server/sched.go` | `Scheduler.activeLoading` | 正在加载（排他）的模型 |
| `server/sched.go` | `Scheduler.loadFn` / `newServerFn` | 函数注入的加载与建进程依赖 |
| `server/sched.go` | `Scheduler.getGpuFn` / `getSystemInfoFn` | 函数注入的硬件探测依赖 |
| `server/sched.go` | `Scheduler.waitForRecovery` | 失败后的恢复等待时长 |
| `server/sched.go` | `LlmRequest` | 一次推理请求 |
| `server/sched.go` | `runnerRef` | 已加载 runner 的引用 |
| `server/sched.go` | `ByDurationAndName` | 驱逐排序（时长 + 名字） |
| `server/sched.go` | `loadedModelsForName` | 按名取已加载模型（快照语义） |

## 参考

- [ollama 源码仓库](https://github.com/ollama/ollama)
- [ollama 源码：server/sched.go](https://github.com/ollama/ollama/blob/main/server/sched.go)
- [ollama 文档：并发与调度](https://github.com/ollama/ollama/blob/main/docs/faq.md)
- [llama.cpp 源码仓库](https://github.com/ggml-org/llama.cpp)

## 与主核 / AI 的关系

ollama 的调度器与主核（多模态数据库内核）在「**有限的显存/内存下，谁该被留下、谁该被送走**」这个问题上高度同构——**而且这个对照能照出两类系统的心智模型差异**。

**「加载排他、推理并行」在主核里对应「写锁排他、读锁共享」。** **PostgreSQL 的 `SELECT ... FOR SHARE` 可以多个事务并存，`FOR UPDATE` 排他**——**这正是 ollama「加载一个模型要独占显存、推理可以并发」的结构性对应**。**「资源获取的粒度决定并发模型」在两边是同一条规律**。

**「按运行时长与名字排序驱逐」在主核里有精确对应：PostgreSQL 的 buffer 替换策略。** **PG 的 `clock` 策略基于「访问频率」估算代价，「LRU」基于访问时间，「FIFO」基于加载顺序**——**而 ollama 的 `ByDurationAndName` 实际上是「FIFO + 名字 tiebreak」的变体**。

**这个对照很有价值：数据库发展了几十年才从纯 LRU 演化出考虑「访问频率」的策略，而 ollama 直接选了「时长 + 名字」**。**原因很实在：数据库的 buffer 里每页大小相近（8KB），而 ollama 的模型大小差几个数量级**——**「一个 70B 模型占的显存等于几百个 7B 模型」，按「资源占用」驱逐远优于按「时间」驱逐**。

**「失败后要等 `waitForRecovery`」在主核里对应「连接失败后的退避重连」。** **PostgreSQL 客户端库的 `connect_timeout` 与重试退避是同一纪律**——**「资源还没恢复时立即重试只会加剧拥塞」**。**ollama 的场景更极端：GPU 已经被 OOM 占满了，立刻重试只是再 OOM 一次**。

**「锁内取指针、锁外干活」在主核里有完全同构的纪律。** **PostgreSQL 的 buffer 查找会先在 partition lock 下确认「这个页还在 buffer 里」，然后释放锁再去读它的内容**——**因为「读页内容」可能很慢，不该占着锁**。**ollama 的 `runner.model.Load()` 是同一手法**。

**「函数注入打破循环依赖」在主核里对应「C 的函数指针表」。** **PostgreSQL 的 `TableAm` 是一组函数指针，`scheduler` 可以调用 `tableam` 的任意实现而不依赖具体实现**——**这与 Go 的函数字段是同一个机制在不同语言里的表达**。

**但有一处主核明显更复杂：「驱逐要考虑「谁还在用」。** **PostgreSQL 的 buffer 有 `usage_count` 与 `refcount`——**「refcount > 0 表示有人 pin 着，不能动」**；**而 ollama 的 `runnerRef` 驱逐时是否检查「有没有请求正在用这个 runner」？** **从结构上看，**`expiredCh` 与 `unloadedCh` 是异步事件**，**说明驱逐决策与请求处理是解耦的**——**「这个 runner 上还有没有在跑的请求」这个问题必然在别处回答**。**「驱逐要检查在途使用」是两边都必需但实现细节不同的能力**。

**「大小写不敏感的名字比较」在主核里对应「对象名的大小写折叠」。** **PostgreSQL 的未加引号的标识符会被折叠成小写**——**「用户输入的模糊性在入口处消化」**。**ollama 的模型名比较是同一思路**。

对 agent 工程最直接的价值有五条。其一，**「加载排他、推理并行」**：agent 的模型加载与推理要分开看待。其二，**「函数注入打破循环依赖」**：agent 的模块依赖该用注入而非直连。其三，**「锁内取指针、锁外干活」**：agent 的锁保护范围要尽可能小。其四，**「按资源占用驱逐」**：agent 的实例池淘汰应优先卸「占资源多且闲置」的。其五，**「失败后要退避」**：agent 的模型加载失败不能立即重试。
