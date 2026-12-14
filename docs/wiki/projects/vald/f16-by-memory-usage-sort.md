---
project: vald
feature: by-memory-usage-sort
title: byMemoryUsage 按内存排序：快照分组的有序契约与 metrics 缺失时的零值语义
page_type: feature
schema_version: 2
refs:
  - path: pkg/discoverer/k8s/service/discover.go
    symbols: [byMemoryUsage, refreshSnapshots, GetPods, GetNodes]
  - path: pkg/discoverer/k8s/service/conversion.go
    symbols: [toPodMetricsMap, toNodeMetricsMap, podsByAppName]
  - path: internal/client/v1/client/discoverer/discover.go
    symbols: [comparePodMemory, compareNodeMemory, discoverAddrs, discoverNodes]
  - path: apis/grpc/v1/payload/payload.pb.go
    symbols: [Info_Memory, Info_Pod, Info_Node]
---

# byMemoryUsage 按内存排序：快照分组的有序契约与 metrics 缺失时的零值语义

## 先讲个场景

运维打开一个面板，想看"哪些 agent 快把内存吃满了"。discoverer 返回的 Pod 列表如果是按名字或创建时间排的，他就得自己在一长串条目里逐条扫 usage 字段；如果列表天然按内存用量升序，最后一个就是最吃紧的那个，第一个就是最空闲的。vald 把这件事做成了快照的不变式：每一种 Pod 分组——按节点的、按命名空间的、按名字的——在写入快照之前都按内存用量排好序。读请求命中一个分组后直接返回拷贝，不必再排一次。同一个比较函数在三个 goroutine、两条读路径和一个客户端侧反复出现，把"有序"变成了从构建到消费贯穿全链路的契约。这一页就讲清楚这个比较函数取的是哪个字段、没有 metrics 时怎么办，以及为什么这个顺序是给运维看热点而不是给负载均衡用。

## 一句话职责

`byMemoryUsage` 是 `cmp.Compare(left.GetMemory().GetUsage(), right.GetMemory().GetUsage())` 的一行比较器：它用 metrics 提供的 `Usage` 而非 spec 里的 `Request` 作键，被 `refreshSnapshots` 的三个并发 goroutine 用于排序三张 Pod 快照，也被 `GetPods` / `GetNodes` 用于响应排序；客户端的 `comparePodMemory` / `compareNodeMemory` 沿用同一键，让跨节点合并后的顺序也有意义。

## 机制是什么

### 排序键只有一个：metrics 的 usage

`Info_Memory` 有三个字段：`Limit`、`Request`、`Usage`。`Limit` 来自 Pod spec 的 limit 或节点的 capacity；`Request` 来自 Pod spec 的 request，或节点用 `capacity - remain` 反推；只有 `Usage` 来自 metrics API 的实测值。`byMemoryUsage` 只比较 `GetUsage()`，完全不看另外两个。这个选择决定了排序的语义：**它反映的是当下真实吃紧程度，而不是声明的资源配额**。一个 request 很小但实际用量很大的 Pod 会被排到后面，一个 request 很大却很闲的 Pod 排在前面——运维想看的正是这种真实热点。

### 有序是快照的发布契约

`refreshSnapshots` 在三个 goroutine 里分别对 `podsByNode`、`podsByNamespace`、`podsByName` 的每个分组调用 `slices.SortFunc(p, byMemoryUsage)`，排完才 `Store` 指针。`GetPods` 在跨多个分组收集响应时再排一次，但命中单个命名分组时直接返回——因为快照已保证有序。这个"写时排一次、读时按需排"的安排把排序成本从每次查询挪到每个 tick 一次。它要求所有地方用同一个比较器，否则快照序与响应序就可能不一致。

### 客户端沿用同一键做跨节点排序

discoverer 客户端的 `discoverNodes` 用 `compareNodeMemory` 给节点列表排序，`discoverAddrs` 对每个节点的 Pod 列表用 `comparePodMemory` 排序，然后按"第 i 个 Pod"跨节点轮转取地址。`comparePodMemory` 与 `compareNodeMemory` 的实现同样是 `cmp.Compare(...GetMemory().GetUsage() ...)`。也就是说，服务端快照排的是每个分组内部的顺序，客户端排的是多个节点合并后的全局顺序，两者用同一把尺子，不会互相打架。

## 数据结构长什么样

### Info_Memory 的三个 getter

`Info_Memory` 的 `GetLimit()`、`GetRequest()`、`GetUsage()` 都是 nil-safe：即使某条消息的 `Memory` 指针为 nil，调用也返回零值而不是 panic。`byMemoryUsage` 因此可以直接写 `left.GetMemory().GetUsage()`，不必为"这个 Pod 没有 metrics"写专门的 nil 分支。**零值语义是这里最关键的细节**：没有 metrics 的 Pod，usage 被当成零参与比较，天然排在最前面（升序）。它不会被误当成"用量为满"，也不会让排序崩溃。

### usage 是怎么填进 Pod 和 Node 的

`toPodMetricsMap` 把 metrics API 的 `PodMetricsList` 转成 `map[string]PodMetrics`，键是 Pod 名，值里的 `Mem` 是所有容器 usage 的平均值——累加每个 `container.Usage.Memory().Value()` 再除以容器数。这意味着一个多容器 Pod 的排序键是容器平均内存，而不是容器总和：两个同样总占用但容器数不同的 Pod 会得到不同的 usage，排在曲线的不同位置。`toNodeMetricsMap` 按节点名索引，`Mem` 直接取 `node.Usage.Memory().Value()`，节点不做容器平均。

`refreshSnapshots` 构造 `Info_Pod` 时，只有 `d.podMetrics.Load(p.Name)` 命中且 `pm.Namespace == "" || pm.Namespace == p.Namespace` 时才把 `pm.Mem` 写进 `GetMemory().Usage`；节点则读 `d.nodeMetrics.Load(nodeName)` 后写 `nm.Mem`。不匹配时不写，usage 保持默认的零值。注意 `Cpu` 与 `Memory` 是两条独立的线：`pm.CPU` 写进 `GetCpu().Usage`，`pm.Mem` 写进 `GetMemory().Usage`，但 `byMemoryUsage` 只看后者。一个 CPU 吃紧但内存很闲的 Pod 在这个排序里会排到前面，因为比较器根本不看 CPU——这是"按内存排序"这个名字的字面含义。

### 为什么只给 Pod metrics 加命名空间校验

`podMetrics` 用裸 Pod 名做键，而 `toPodMetricsMap` 写键时用的是 `pod.GetObjectMeta().GetName()`，不含命名空间。运维若开启全 namespace 发现，不同命名空间里同名的 Pod 会撞到同一个键。于是 `refreshSnapshots` 在挂载时额外比对 `pm.Namespace`，只接受 namespace 为空或与 Pod 自身一致的那条。缺了这道校验，A 命名空间的 Pod 会挂上 B 命名空间的内存用量，排出来的"热点"完全是假数据。注意这道校验只作用于 Pod metrics：Node 是集群级资源，名字天然全局唯一，`toNodeMetricsMap` 以节点名做键不会撞，因此节点挂载 metrics 时不需要类似的命名空间判断。两道门都不产生错误——metrics 缺失只是让 usage 停在零值，服务照常返回 Pod 列表。这种"宽容降级"是服务发现的常态：监控组件短暂不可用不该拖垮拓扑发现，代价是这段时间内所有看起来"零用量"的条目既可能是真闲，也可能是没数据，调用方只能结合外部指标区分。

### 三张表共享元素、不共享切片

`podsByNode`、`podsByNamespace`、`podsByName` 的叶子分组各自 append 出独立切片，但装的是同一批 `*Info_Pod` 指针。三个 goroutine 能同时原地排序，正是因为切片底层数组互不共享；它们只共享只读的元素指针。`slices.SortFunc` 原地重排切片里的指针顺序，不会改动 `Info_Pod` 本身，因此一个 goroutine 的排序不会影响另一个 goroutine 正在排的分组。

<figure class="wiki-viz" data-viz="vald-mem-collection-state" data-kind="collection-state" data-title="排序后列表里内存占用字段的分布"></figure>

## 怎么实现的

### 第一步：一行比较器

`byMemoryUsage` 的完整实现就是 `return cmp.Compare(left.GetMemory().GetUsage(), right.GetMemory().GetUsage())`。`cmp.Compare` 返回负数、零、正数，正好满足 `slices.SortFunc` 对比较函数的要求。它是值比较而非地址比较，也不含任何状态，因此可以被任意多个 goroutine 同时调用。函数名虽叫"按内存排序"，但比较的粒度是"按内存用量升序"——理解这一点，才知道为什么最大值在列表末尾而不是开头。

### 第二步：三个 goroutine 的并发排序

`refreshSnapshots` 填完四张表后，用 `sync.WaitGroup` 加三个 `d.eg.Go(safety.RecoverFunc(...))` 并发排序。第一个 goroutine 遍历 `podsByNode` 的 node → namespace → name 三层分组，对 `len(p) > 1` 的切片调 `byMemoryUsage`；同时给 Pod 引用但没被 watch 到的节点补一个只有名字的 `Info_Node`，并把 `Pods` 字段补成非 nil。第二个遍历 `podsByNamespace`，第三个遍历 `podsByName`。每个 goroutine 结束前 `Store` 自己那张表，主流程 `wg.Wait()` 等全部完成。`len(p) > 1` 的判断省掉了对单元素切片调用排序的无用功。

### 第三步：读请求什么时候再排

`GetPods` 的单命名分组分支直接 `return pods, nil`，不排序；跨分组收集分支在末尾对响应切片调 `slices.SortFunc(pods.Pods, byMemoryUsage)`。`GetNodes` 对节点响应用内联比较器 `cmp.Compare(left.GetMemory().GetUsage(), right.GetMemory().GetUsage())`，逻辑与 `byMemoryUsage` 同构但作用对象是节点。响应排序影响的是拷贝切片，不影响共享快照——这是能安全在热路径排序的前提。

### 第四步：metrics 挂载的两道门

`refreshSnapshots` 里 `pm, ok := d.podMetrics.Load(p.Name)` 是第一道门：metrics 还没 reconcile 到，usage 保持零。`ok && (pm.Namespace == "" || pm.Namespace == p.Namespace)` 是第二道门：同名不同命名空间的 metrics 不被挂上。两道门都不报错，只是不写 usage——这是有意的宽容：服务发现不能因为 metrics 组件短暂缺失就拒绝返回 Pod。排序照常进行，只是键失去了区分度。

<figure class="wiki-viz" data-viz="vald-mem-drop-flow" data-kind="flow-chart" data-title="metrics 缺失与命名空间不匹配时的丢弃分叉"></figure>

### 第五步：客户端的跨节点轮转

`discoverAddrs` 先遍历所有节点，对每个节点的 `GetPods().GetPods()` 调 `slices.SortFunc(..., comparePodMemory)`，并记下 `maxPodLen`。然后外层 `for i := 0; i < maxPodLen; i++`，内层遍历节点取第 i 个 Pod 的 IP 拼地址。因为每个节点的 Pod 都按 usage 升序，第 i 个在不同节点上代表相同的热点排名。**这个顺序服务的是"看热点"**：第 0 个是最闲的，最后一个是最吃紧的；把它直接当负载均衡顺序会适得其反——所有节点的最闲 Pod 先被连一轮，热点反而是最后才碰到。

<figure class="wiki-viz" data-viz="vald-mem-curve" data-kind="curve-plot" data-title="内存占用分布与排序位置的关系曲线"></figure>

### 第六步：没有 metrics 时为什么"顺序不变"

所有 Pod 的 usage 都是零时，比较器对任意一对都返回零。`slices.SortFunc` 不是稳定排序，源码不保证相等键元素的原始顺序被严格保留；但就排序键而言，零值不携带任何信息，结果列表在"按用量看"这个维度上没有差别——都是同一档。这一点值得说清：不要把它理解成"稳定排序保持了原序"，而应理解成"没有 metrics 就没有热点可排，零值只是让所有这些 Pod 落在同一档"。真正需要严格保序的场景不能用这个比较器来推断。

## 一次操作里数据怎么变

集群里 `agent` 应用有四个 Pod：两个带正常 metrics（usage 分别是 200Mi、300Mi），一个没有 metrics，一个带着来自另一个命名空间的同名 metrics（900Mi，不该被挂上）。节点侧另有 `node-a`、`node-b` 两个节点，各自带着 agent 的若干 Pod。下面按一次完整周期看 usage 字段与顺序怎么变。

1. **watch 汇聚**：`podMetrics` reconciler 把 metrics 列表转成 `map[string]PodMetrics`，其中那条错误的 900Mi 也以裸 Pod 名存了进去；`pods` reconciler 把四个 Pod 转成 `Pod` 领域结构，按 `app` 标签归到 `agent` 组，`nodes` reconciler 同步填好两个节点。这一步只改内部 `sync.Map`，对外快照不变。

2. **快照构建**：`refreshSnapshots` 遍历 `d.nodes` 构造 `Info_Node`，`nodeMetrics` 命中则把 `nm.Mem` 写进 `GetMemory().Usage`。遍历 `d.pods` 构造四个 `Info_Pod`：`Cpu.Limit`/`Memory.Limit` 来自 Pod spec，`Request` 同样来自 spec（节点则用 `capacity - remain` 反推）；两个正常的 Pod 把 200Mi、300Mi 写进 `GetMemory().Usage`，没 metrics 的那个 usage 保持零，namespace 不符的那个虽然 `Load` 命中但被校验挡住，usage 也保持零。`Limit` / `Request` 不参与排序，它们只决定面板上显示的配额。

3. **排序**：三个 goroutine 各自对 `podsByNode`、`podsByNamespace`、`podsByName` 的分组调 `slices.SortFunc(p, byMemoryUsage)`。比较器对每对 Pod 取 `GetMemory().GetUsage()` 比较——两个零值并列最前，接着 200Mi、300Mi。那条本该是 900Mi 的假数据没有挂载，因此没有出现在"热点"位置。三个分组的切片各自独立，并发原地排序不会互相踩；排完 `wg.Wait()`，三个 `Store` 发布新快照。

4. **读请求**：`GetPods` 只给 `name=agent` 时命中单个分组，直接返回 `responsePod` 拷贝的有序列表，不再排序。运维在面板上看到最后一条是 300Mi——真正的热点；开头两条是零值（真闲或没数据，面板无法区分）。若他改用 `GetNodes`，节点响应也按 `cmp.Compare(GetMemory().GetUsage())` 排好，最吃紧的节点在末尾。

5. **客户端**：discoverer 客户端 `discoverNodes` 拿到节点列表后用 `compareNodeMemory` 再排一遍，`discoverAddrs` 对每个节点的 Pod 用 `comparePodMemory` 排序并记下 `maxPodLen`，然后按 `for i := 0; i < maxPodLen; i++` 跨节点取第 i 个 Pod 的 IP。每个节点的第 i 个代表相同的热点排名，这让轮转的索引含义一致；但它不是负载均衡权重——第 0 个是最闲的，热点在末尾。

6. **metrics 恢复**：下一 tick 若 metrics 组件恢复、namespace 也对齐，第四个 Pod 的 900Mi 被真正挂上，重新排序后它取代 300Mi 出现在热点位置。可见性延迟最多一个 tick——这正是周期全量快照模型的代价，换来了构建期间读请求零阻塞。

## 关键取舍

**Usage 而非 Request。** Request 表达的是声明的配额，稳定但可能严重偏离实际；Usage 是实测值，能反映热点但依赖 metrics 组件可用。选 usage 让列表具备运维价值，代价是 metrics 缺失时排序键退化为零——这时列表"看起来正常"但丢了区分度，容易被误读。

**升序而非降序。** `cmp.Compare(left, right)` 给出升序，最吃紧的排在末尾。对按位置读取的程序而言，末尾才是热点；这符合"分布曲线从左到右递增"的直觉，也和客户端按第 i 个轮转的索引语义一致。若改成降序，所有依赖索引位置的逻辑都得反过来。

**零值宽容而非报错。** metrics 缺失或 namespace 不匹配都不返回错误，只是不写 usage。这让服务发现在监控组件故障时仍然可用，代价是调用方无法从响应里区分"真的用了零"和"没有数据"——这个信息只能靠外部指标补齐。

**排序前置。** 在三个 goroutine 里排一次，读侧单分组分支零排序。代价是快照构建多花一点 CPU，换来高频查询路径的轻量。

## 边界与常见误解

- **以为排序键是 Pod 声明的 request，其实是 metrics 的 usage**：`byMemoryUsage` 只看 `GetMemory().GetUsage()`，`Limit` 与 `Request` 不参与比较。一个 request 很大但很闲的 Pod 会排在前面。
- **以为没有 metrics 时会保持原来的顺序，其实零值让所有这类 Pod 落在同一档**：`slices.SortFunc` 不保证稳定，不能从这个比较器推断相等键元素的原始次序。真正需要稳定保序的场景不能使用这个比较器。
- **以为这个比较器只用于快照构建，其实读路径与客户端都在用**：`refreshSnapshots` 的三个 goroutine、`GetPods` 的跨分组收集、客户端的 `comparePodMemory` / `compareNodeMemory` 都用同一个 usage 键，才让快照序、响应序与跨节点序保持一致。若某处改用别的比较器，数据看似正常但语义已经漂移。
- **以为升序列表的第一条是最吃紧的，其实最后一条才是**：`cmp.Compare` 给出升序，最大值在末尾；运维面板若按第一条展示热点就完全反了。
- **以为全 namespace 发现下 metrics 按 Pod 名挂载不会串数据，其实会撞键**：`podMetrics` 以裸 Pod 名为键，源码用 namespace 校验挡住同名不同命名空间的 usage，否则热点是假的。
- **以为这个顺序可以直接拿去做负载均衡，其实它服务的是热点观察**：客户端按第 i 个跨节点轮转是为了让索引含义一致，不是把排在最前的当首选连接。
- **以为并发给三张表排序会互相踩，其实叶子切片互不共享底层数组**：原地排序只重排指针位置，共享的 `*Info_Pod` 元素本身不被改写。

## 源码落点

比较器在 `pkg/discoverer/k8s/service/discover.go` 的 `byMemoryUsage`；三路并发排序与 metrics 挂载在同文件的 `refreshSnapshots`；读侧排序在 `GetPods`、`GetNodes`。metrics 到领域模型的转换在 `pkg/discoverer/k8s/service/conversion.go` 的 `toPodMetricsMap`、`toNodeMetricsMap`。客户端同键比较与跨节点轮转在 `internal/client/v1/client/discoverer/discover.go` 的 `comparePodMemory`、`compareNodeMemory`、`discoverAddrs`、`discoverNodes`。消息字段在 `apis/grpc/v1/payload/payload.pb.go` 的 `Info_Memory`、`Info_Pod`、`Info_Node`。

## 参考

- [Vald 官方文档：Discoverer 与 metrics](https://vald.vdaas.org/docs/)
- [Vald GitHub 源码仓库](https://github.com/vdaas/vald)
- [Go slices.SortFunc 文档](https://pkg.go.dev/slices#SortFunc)

## 与主核 / AI 的关系

这一页讲的是"把排序变成数据契约"：一个一行比较器在构建、读取、客户端三个环节被复用，让"按内存升序"成为快照的固有属性而非某个接口的局部行为。对 AI 工程而言，这种把序关系前置到数据发布阶段的做法，可以直接用在模型版本列表、特征热度表、检索候选池等场景——读侧省掉重复排序，也避免了不同调用方各写一套比较器导致语义漂移。与主核在"索引状态可见性"问题上是同构的：主核把索引状态做成可查询的版本，vald 把排序做成可依赖的不变式。差别在于 vald 的契约靠代码约定和单一比较器维持，没有像主核那样提供查询面来验证"这份数据到底按什么排的"——这也是它轻量但可观测性较弱的一面。
