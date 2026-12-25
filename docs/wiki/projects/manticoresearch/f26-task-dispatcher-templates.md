---
project: manticoresearch
feature: task-dispatcher-templates
title: "任务派发器：一份原子计数或按纤维切片，模板字符串决定批次边界"
page_type: feature
schema_version: 2
refs:
  - path: src/task_dispatcher.cpp
    symbols: [ConcurrentTaskDispatcher_c, SingleTaskSource_c, RRTaskDispatcher_c, RRTaskSource_c, NullTaskSource_c, MakeTrivial, MakeRoundRobin, Make, ParseTemplate, ParseTemplates, SetGlobalDispatchers, Unify, RenderTemplate, RenderTemplates]
  - path: src/task_dispatcher.h
    symbols: [TaskSource_i, TaskDispatcher_i, Template_t]
  - path: src/gtests/gtests_threadstuff.cpp
    symbols: [TEST, FetchTask, MakeSource, MakeTrivial, MakeRoundRobin]
---

# 任务派发器：一份原子计数或按纤维切片，模板字符串决定批次边界

## 先讲个场景

一次搜索要访问多个本地索引分片。若把每个分片当独立任务派给线程，最直接的做法是让所有工作线程从同一个计数器里取号；分片之间没有共享状态，谁先取到谁就处理。另一种做法是先按线程把编号切好：让第几条工作线只处理第几组号，以便某条分片路径与它所在的工作环境对齐，比如在一份查询环境上先克隆多份上下文，后续每个任务都在固定克隆里运行。

这两种顺序虽然是不同的分配方式，但共享 `TaskSource_i::FetchTask` 的调用协议，由同一个 `Dispatcher::Make` 依据配置选出来。若不先区分“同一条来源上一次返回的任务是否已被消费”，同一条工作线会把同一个号取两次，或把唯一的任务交给一个已经耗尽来源、原本只是来占座的第三条工作线。

## 一句话职责

`ConcurrentTaskDispatcher_c` 用一个 `std::atomic<int32_t>` 递减计数，从 `iJobs - 1` 下取任务号；`RRTaskDispatcher_c` 为每个来源分配固定的纤维号，用 `m_iMySerie * stride + offset + 序号` 算编号，超过并发数的来源得到 `NullTaskSource_c`。`TaskSource_i::FetchTask` 的约定是：传入负号才算请求新任务，传入非负号说明上一次的任务还没被取走，直接返回真且不改变值。模板字符串 `并发/批次` 与两份模板 `基本+伪分片` 决定实际选择哪一种。

## 机制是什么

### 同一个请求协议覆盖两种来源

接口在头文件里把规则写成两行注释：`iTask<0` 才消耗新任务，`iTask>=0` 时 `FetchTask` 原样返回真。两种来源都照此实现，所以工作线可以在一个循环里反复调用而不必自己记账。分派器只负责“给出下一个编号”，不负责执行任务，也不承载每个分片之间的状态；失败与否、并发上限、克隆环境各自属于调用方。

`Make` 按 `bSingle` 先把并发压到 1，再被模板的 `concurrency` 覆盖；若模板的 `batch` 非零才选 `MakeRoundRobin`，否则 `MakeTrivial`。这一层不根据索引数量额外调低并发，也不按批次自动均分；它只在构造时把数字记进对象。`GetConcurrency` 返回的值随后被调用方塞进上下文与线程数，因此同一个模板既决定任务顺序，也决定工作环境的数量。

<figure class="wiki-viz" data-viz="manticore-f26-dispatch-trivial" data-kind="flow-chart" data-title="普通派发器：一个原子从高位递减；来源只在自己消耗之后才取下一个"></figure>

### 一种计数器和两套切片公式

普通派发器的 `SingleTaskSource_c` 持有一个 `m_iMaxJob = iJobs - 1`，任务号由 `m_iMaxJob - iNextTask` 得到，所以首个工作线拿到 0、之后依次递增。`m_iCurrentJob` 初值是 `iJobs - 1`，`fetch_sub` 的返回是递减之前的值。当号数用尽，`fetch_sub` 递减后可能继续变负，调用方据负值停止；返回的已消费值仍可从别的来源再拿到，因为接口约定不清理调用方的变量，只按 `iTask>=0` 判断。

轮转派发器的每个来源在构造时固定纤维号与批次。`m_iStride = iFibers * iBatch`、`m_iOffset = iFiber * iBatch`，任务号是“第几轮 × 步长 + 偏移 + 轮内序号”。某个来源在 `m_iJobInSerie` 达到批次数后回到 0 并进入下一轮，直到算出的编号不小于 `iJobs` 才返回假。它不是把整表对并发取模，也不是全局固定顺序；谁先创建来源，谁就得到当前递增的纤维号。

## 数据结构长什么样

### 派发器对象只有几个整数，来源各自持有游标

`Make` 在 `bSingle` 为真时先令 `iDefaultConcurrency = 1`；否则，若模板的 `concurrency` 非零则用它覆盖，否则保留调用方给的默认并发。落到构造函数后，`CalcConcurrency` 在 `iConcurrency` 为零时依次尝试 `GetEffectiveDistThreads()` 和 `Threads::NThreads()`，所以最终并发数不一定是调用方传进来的那个数。

### 模板在调用点被合并后才进入派发器

调用点一般先取全局基本模板，再用查询自身模板覆盖，然后才调 `Dispatcher::Make`。以本地搜索为例，`GetEffectiveBaseDispatcherTemplate()` 返回的 `Template_t` 先被 `Unify(tDispatch, m_dNQueries.First().m_tMainDispatcher)` 补上查询给出的并发与批次，`Make(iNumLocals, m_dNQueries.First().m_iConcurrency, tDispatch, dCtx.IsSingle())` 再据单线程与模板决定最终对象；随后 `LimitConcurrency(pDispatcher->GetConcurrency())` 把并发写回上下文。若查询没有提供并发数字，`Make` 中的 `tWhat.concurrency` 仍为零，最终并发走向 `GetEffectiveDistThreads()` 或 `Threads::NThreads()`。因此模板字段并不都来自同一来源：全局提供一个基线，查询可局部覆盖，单线程标志可以再把它压成一。

| 对象 | 持有的字段 | 本页要区分的含义 |
|---|---|---|
| `Template_t` | `concurrency`、`batch`，默认均为 0 | 0 表示“用默认并发”，但批为 0 时表示“不要轮转，退回普通派发”。 |
| `ConcurrentTaskDispatcher_c` | `m_iJobs`、`m_iConcurrency`、原子整数 `m_iCurrentJob` | 原子是唯一共享状态；`m_iJobs` 只在首个来源里用来把递减值翻成正序编号。 |
| `SingleTaskSource_c` | 父引用与 `m_iMaxJob` | 不保存游标，游标在调用方的 `iTask` 变量里；消耗后由原子推进。 |
| `RRTaskDispatcher_c` | `m_iJobs`、`m_iConcurrency`、`m_iBatch`、原子 `m_iNextFiber` | 原子只负责分配纤维号，取尽后返回空来源。 |
| `RRTaskSource_c` | `jobs`、`batch`、`stride`、`offset`、纤维是否有效、轮次与轮内序号 | 编号全部由算术得出，不再读共享原子。 |

模板与派发器对象的生命周期不同：`ParseTemplates` 把全局两份留在文件作用域的静态变量里，`Make` 每次调用都新建一个派发器；来源则由 `MakeSource` 在工作协程里逐个创建。`Make` 不缓存派发器，也不复用来源；同一份模板连续调用两次会得到两个各自持有计数的对象，它们的编号会从头开始，而不会接续上一次的对象。

`ParseTemplate` 把一个字符串按 `'/'` 切成两段，不足部分补空串；空串、单个 `0` 或 `*` 都解析成 0，其余交给 `atoi`。`ParseTemplates` 先把整串剥掉一层单引号，再按 `'+'` 切分两份；结果不足两份同样补空。`MANTICORE_THREADS_EX` 在静态初始化时被读一次，`SetGlobalDispatchers` 可以再覆盖它，`GetGlobalBaseDispatcherTemplate` 与 `GetGlobalPseudoShardingDispatcherTemplate` 各自返回第一、第二份。

`atoi` 只取十进制前缀，像 `12abc` 这样的字符串会被读成 12，符号与空白按 C 库规则处理；`ParseTemplate` 本身不校验负数或超出并发数的值，这些数值只是被记录下来。模板以空串或 `*` 出现时两字段为 0，因此 `Make` 的 `tWhat.batch` 为假会落到 `MakeTrivial`，而 `concurrency` 为 0 的后果由 `CalcConcurrency` 决定，不是由 `ParseTemplate` 决定。

## 怎么实现的

### 两份模板的来源不同，合并规则只补不抹

实际取派发器的调用点大多用 `GetEffectiveBaseDispatcherTemplate()` 与“当前上下文是否单线程”共同决定，另一份模板用于伪分片。`Unify` 的语义是：若新模板的 `concurrency` 非零就覆盖基模板，`batch` 非零也覆盖；为零时不改。这与 `ParseTemplate` 把 `0` 解释成“使用默认”一致——它不能表达“明确设为 0”的相反命令，只能表达“不指定”。

`RenderTemplate` 在两项都非零时输出 `并发/批次`，只有并发时输出并发数字，只有批次时输出 `/批次`。`RenderTemplates` 拼接两份：两份都非空时输出 `第一+第二`，否则省略空的一侧，若第二份非空再加前导 `+`。这两个函数只做字符串还原，不在中间验证语义；一个能被 `ParseTemplate` 读回的字符串，其数字序列在往返后仍然相等，但含空格的写法要在解析前被切分逻辑识别。

<figure class="wiki-viz" data-viz="manticore-f26-dispatch-rr" data-kind="state-diff" data-title="三个纤维批次二：来源固定纤维号，轮次与轮内序号各自推进"></figure>

### 纤维号不是任务号，来源的耗尽才是停止条件

`RRTaskDispatcher_c::MakeSource` 用 `fetch_add` 取纤维号；若取到的值不小于并发数，就返回一个永远“仅当传入非负时才为真”的 `NullTaskSource_c`。这意味着实际工作线可以多建几个来源，多出来的都是空来源。`RRTaskSource_c` 在取到编号后就推进内部 `m_iJobInSerie`，下一轮重新从 `0` 计数；每次调用只验证算术编号是否越界，不查别的来源是否已取过它。

普通派发器的来源在轮次上没有内部状态，仅靠原子推进。`Make` 选择普通分支时，`TaskSource_i` 永远可以创建任意多个，即使超过 `GetConcurrency`；测试 `Dispatcher.Trivial` 用它验证第四个来源仍能取到编号，而三者原本已经拿走了 2、3、4。这条性质不说明执行侧会真的开四个工位，只说明来源对象本身没有限制。

## 一次操作里数据怎么变

取 `MakeRoundRobin(8, 2, 3)`：共 8 个任务、2 个纤维、每批 3 个。首个来源的纤维号为 0、`offset=0`、`stride=6`。首次调用传入 -1，得 `0`；再传入 0，仍返回真且值不变；传入 -1 得 `1`。此时创建第二来源，纤维号 1、`offset=3`，下次调用得 `3`，接着得 `4`；再创建第三来源便得到空源（因为并发数为 2），传入任何非负数仍返回真，传入 -1 返回假。

若继续首个来源，第三次得到 `2`，轮内序号已满 3，下一次它得到 `6`（第 1 轮），再下一次越界 `iJobs=8` 后返回假；第二来源在完成 `5` 之后也被编号上限挡住。这与测试里的编号 `0,1,3,4,5` 及“第三条来源为空”一致。注意测试先让首个来源拿过 `0` 与 `1`，才创建第二条来源，所以第二条来源的起点是 3 而不是 0；纤维号按创建顺序分配，与任务号无关。

换成分派 `MakeTrivial(6, 3)`：首个来源拿 0、又拿 0、再拿 1，第二来源拿 2，第三拿 3，第四来源仍拿 4，首个来源随后拿 5，之后传入 -1 的第三次就失败。这里虽声明并发 3，第四个来源照样领到号，说明并发只在执行侧生效。

在上面两组里，`iJobs` 为 6 的普通派发器把 `m_iCurrentJob` 从 5 递减到 -1；有 6 个任务，但原子值被读走 6 次后下一轮 `fetch_sub` 已返回负数并让某一来源停止。这个负值本身不是任务号，也不写入任何业务对象；它只是“已经取尽”的信号。

调用点不会直接让每个来源自己猜停；它先把 `iJob` 置成 -1 表示“还没消费”，调用一次 `FetchTask` 若失败就提前返回，避免在空队列上继续建上下文与排序器。这个前置判断与后面的循环共用同一个来源：`FetchTask` 在传入已消费的非负值时仍返回真，因此循环里再次调用不会重复推进原子。把这一前置检查说成“先发一个任务”是不对的，它只是发现派发已取尽就退出。

## 关键取舍

- **普通派发器共享一个原子。** 实现简单，任意多个来源可以并发领取，顺序由原子仲裁。代价是编号顺序不稳定，且来源数量不受并发数约束；需要按分片固定归属时，它给不了这种保证。
- **轮转派发器放弃共享状态，改用纯算术。** 每个来源只推进自己的轮次与序号，不需要原子判断是否越界；因此额外的来源会稳定得到空结果，不争抢其他纤维的编号。代价是批次一旦选错，不同来源获得的任务排列随之改变，模板语义就是协议的一部分。
- **模板用 0 表示“未指定”，而不是“关闭”。** 这使省略、写 `0`、写 `*` 都落在同一行为；合并 `Unify` 与渲染 `RenderTemplates` 都依赖这一约定。代价是无法通过模板显式要求零并发或零批次的“禁用”状态，只能选择回退到默认。

## 边界与常见误解

- **`FetchTask` 返回真不等于取到了新号。** 传入的变量若是非负值，函数按注释约定原样保留，所以同一来源连续两次能返回同一个号；只有当调用方自己重置为 -1 后续请求才是“下一个”。把返回值当成“本次一定推进”会在轮转与普通两种派发器上都读错。
- **普通派发器的 `GetConcurrency` 不限制来源数量。** 测试 `Dispatcher.Trivial` 在预期并发 3 的情况下建了 4 个来源并拿到编号；并发数用于设置执行侧线程或上下文，不是 `MakeSource` 的前置校验。轮转派发器则相反，超过并发的来源必得空源。
- **模板不保证负载均衡，只保证编号分配规则。** 轮转公式让每个纤维拿到一批连续号，但这批号对应的任务各需多少时间，由执行者而非派发器决定；批次为 1 时的 `1,4,7…` 与批次为 3 时的 `1-3,10-12…` 只是分配序，不是运行时间表。源码给出的顺序示例也只属于 `FetchTask` 的返回序列。
- **两份模板不是“基本一份、伪分片一份”就自动串行执行。** `ParseTemplates` 只把两者存在一对字段里；调用点取哪一份、是否合并到基本模板，取决于具体执行路径。派发器本身不认识“伪分片”，它只看到一个 `Template_t`；把两字段的存在当成两阶段调度会读进不存在的语义。

## 源码落点

- [派发接口与模板注释](/D:/opensource-repos/search/manticoresearch/src/task_dispatcher.h#L22-L95)：`FetchTask` 的两条返回约定，以及 `并发/批次`、`基本+伪分片` 的书写示例。
- [两种派发器与来源实现](/D:/opensource-repos/search/manticoresearch/src/task_dispatcher.cpp#L26-L235)：原子递减、空来源、轮转公式与工厂选择。
- [模板解析、全局模板与渲染](/D:/opensource-repos/search/manticoresearch/src/task_dispatcher.cpp#L237-L333)：空串与 `*` 解析为零、剥引号与 `'+'` 切分、`Unify` 与往返输出。
- [派发器单元测试](/D:/opensource-repos/search/manticoresearch/src/gtests/gtests_threadstuff.cpp#L581-L724)：普通派发器第四个来源可取号，以及轮转批次 3 的编号与空来源。

## 参考

- [Manticore 的派发器实现](https://github.com/manticoresoftware/manticoresearch/blob/master/src/task_dispatcher.cpp)：本页依据的源码位置，未在本机构建或运行该测试二进制。
- [Manticore 线程与模板说明](https://manual.manticoresearch.com/Server_settings/Searchd#threads)：`threads` 与并发模板的对外描述；本页只用本地实现交叉核对，不引用未核实的性能结论。

## 与主核 / AI 的关系

把检索拆成多个分片并行时，派发器只回答“第几条工作线做哪几个号”，不回答“分片之间结果如何合并、失败如何补偿”。若模型上下文依赖某次检索的完整结果，必须分别核对派发后的实际执行与合并，而不能把编号顺序当作结果顺序。模板里的并发与批次也不等于检索质量参数：它不改变分词、过滤或评分，只在同一份任务清单上改变谁先开始。
