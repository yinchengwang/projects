---
project: vald
feature: generic-reconciler-field-index
title: "泛型协调器与字段索引：List 管一批，Object 管一个，字段键在初始化时建立"
page_type: feature
schema_version: 2
refs:
  - path: internal/k8s/reconciler/base.go
    symbols: [baseReconciler, checkReady, For, Owns, Watches, addFieldIndex, setup]
  - path: internal/k8s/reconciler/list.go
    symbols: [listCore, ListOption, listReconciler, NewListReconciler, WithOnError, WithNamespace, WithLabels, WithFields, WithAddToScheme, WithFieldIndex, WithRequeueDurations, WithMaxConcurrentReconciles, Reconcile, NewReconciler, Watches]
  - path: internal/k8s/reconciler/object.go
    symbols: [objectCore, ObjectOption, objectReconciler, NewObjectReconciler, WithObjectOnError, WithObjectForOptions, WithObjectFieldIndex, WithObjectMaxConcurrentReconciles, Reconcile, NewReconciler, For]
  - path: internal/k8s/resource/client.go
    symbols: [Objectable, ListPtr]
  - path: internal/k8s/resource/object.go
    symbols: [GetObject, ListObjects]
  - path: internal/k8s/reconciler.go
    symbols: [ResourceController, Start]
  - path: internal/k8s/reconciler/reconciler_test.go
    symbols: [TestListReconciler_Metadata, TestListReconciler_Reconcile, TestReconciler_InitFailure, TestObjectReconciler_Metadata, TestObjectReconciler_Reconcile, TestMaxConcurrentReconciles]
---

# 泛型协调器与字段索引

## 先讲个场景

两个控制器都用 Kubernetes 的 watch、工作队列和 Reconcile，却需要不同数据。一个每逢 Pod、Node 或服务发生事件，要让上层按一组过滤条件重新看完整集合；另一个每次只读请求名称、命名空间所指的那份对象。如果为每个资源种类重写控制器注册、类型解码和错误返回，共同步骤就很容易产生细小差异。这层抽象要做的是保留各自的读取范围与接口，同时不把一次事件当成全部工作。

vald 的泛型协调器把一个共同外壳分给两种回调：List 看列表，Object 看单个对象。泛型在构造、Scheme 和回调处保留具体类型；常用的控制选项不重复带类型参数。字段索引也在这层设置，将提取器注册进缓存，让选定的字段选择器可查。它不是另一种数据库索引，也不保证回调或集群写入自动幂等。

## 一句话职责

`internal/k8s/reconciler` 为两类回调安装 Kubernetes 控制器。List 将每次事件收敛到固定请求，再读取与过滤器匹配的列表；Object 用对象请求读取一个目标，返回业务回调的结果。两者共享客户端、Scheme、字段索引、并发请求数和初始化错误处理。

## 机制是什么

<figure class="wiki-viz" data-viz="vald-f89-two" data-kind="arch-layers" data-title="两种协调方式：List 批次回调整个列表，Object 按请求取回一个对象再交给回调"></figure>

对外共同的 `ResourceController` 需要名称、`NewReconciler`，以及 `For`、`Owns`、`Watches` 钩子；另可提供 `MaxConcurrentReconciles`。`internal/k8s` 的统一启动方先按名称建 controller，逐个检查这些钩子是否非空，安装 watch；再取并发配置并 Build 对应的协调器。实际执行由共享 manager 调度，不在泛型包中另建队列。

List 的 `onReconcile(ctx,list)` 只接收上下文和列表，回调中不能直接返回控制器的error。Object 的回调返回 `k8s.Result` 与 error，既有结果又有错误，直接由外壳返回。Object 用 `For` 安装目标 watch，列表类型的 `Watches` 用固定请求处理事件。共同的钩子在基类默认是 nil，有具体类型覆盖后才安装相应源。因此看到 `Owns` 方法存在，不能说两类控制器都配置了它所描述的资源所有权。

## 数据结构长什么样

<figure class="wiki-viz" data-viz="vald-f89-typing" data-kind="struct-layout" data-title="泛型约束让回调使用具体类型：Objectable 和 ListPtr 约束指针，具体资源仍需 Scheme"></figure>

Object 的 `T` 是值类型，`PT` 是满足 `resource.Objectable[T]` 的对象指针；List 的 `L` 是列表值类型，`PL` 满足 `resource.ListPtr[L]`。`PT(new(T))`、`PL(new(L))` 可以生成空对象或列表，客户端会把结果解进实例。约束使回调拿到可直接读名字、读字段的具体类型，同时这些资源还须出现在 Scheme 中。只凭 Go 类型存在不能推断服务端认识它。

`listCore` 与 `objectCore` 都嵌有非泛型的 `baseReconciler`。公共部分包括 manager、client、字段名到提取器的映射、名称、并发数、初始化错误。ListOption 和 ObjectOption 分别操作对应外壳，调用方不必在每项选择上重写类型参数。列表的过滤条件、错误和定时回排存在 listCore；Object 有 For 选项、错误回调和一个处理对象的方法。名称、并发数、字段索引在共同部分，命名虽有 List 或 Object前缀，入口都登记同一个形状的索引。

字段索引的提取器是 `func(o k8s.Object) []string`，映射存的是字段名与函数。它不会给解出的每个业务对象添一个本地字段，也不修改字段值；返回多个字符串表示一个对象可以为多个键做缓存匹配。对于任意自定义字段，能写入提取器也不等于客户端就一定能用同一作用域字段路径筛选，需要 Scheme、可索引对象和控制器缓存的字段规则共同允许。

### 初始化失败和运行失败处于不同位置

`NewReconciler` 返回的是接口，不能像普通构造函数那样直接回传错误。无manager、无法创建客户端、Scheme登记失败或索引失败，都会先记录在实例之中。用户此后通过生成协调器的Reconcile返回错误，在此之前并不保证控制器已经可用。`MaxConcurrentReconciles` 也能由可选接口提供，它的数字只有在开始装配时被读到并设置；不能把函数的可读值与实际Builder已经使用这项值混为一谈。

索引是老板的缓存关联，设置字段提取器不改变业务的读取条件。列表用字段selector向Kubernetes查询，而对象Get始终按请求的Name/Namespace寻址。要给对象使用字段过滤，可以在取得对象后由业务判断，或处理相应Watch和List入口；不能在Object回调中只写一个ListOption期待它自动生效。另一个区别是List回调的error无法返回，它的NotFound策略针对List读本身而非业务处理中的暂存丢失；遇到业务错误需要业务自己记录、重试或决定下一步，不能凭笼统的成功返回证明全部处理完。

## 怎么实现的

### 两个协调器的入口与返回值

<figure class="wiki-viz" data-viz="vald-f89-list" data-kind="flow-chart" data-title="List 的 Reconcile：检查初始化，读取过滤列表；成功、NotFound 和一般读取失败分别处理"></figure>

List 的 `Reconcile` 忽略 Request 中的对象名。它在 `checkReady` 成功后，用 ListObjects 读取全匹配集合，传给它配置的命名空间、标签、字段等 ListOption。读到的对象通过回调交给业务；再次运行只看该次查询结果，不以队列里某一个事件的对象当整列表。同一批事件被队列合并后，只对应这个固定请求，并不按事件逐个打开业务对象。

读取失败时，若配置了 onError 就先调用它。NotFound 无论是否配置了 onError，最终返回配置的 notFoundRequeue 和 nil error；默认一秒。其它 List 错误的 errorRequeue 默认一百毫秒；如果有正数，它记错后返回 RequeueAfter 与 nil，不把错误再交给 runtime 作一般失败分支。若允许当时为零，就返回错误让控制器运行时安排。这里默认数来自构造的初值，WithRequeueDurations 对非正 notFound、onError 不覆盖，success 可设为零关闭成功定时。回调没有 error 返回值，因此 Retry 也不按业务失败自动分类。

<figure class="wiki-viz" data-viz="vald-f89-object" data-kind="flow-chart" data-title="Object 的 Reconcile：按请求 Get 另一个读取，回调可以返回结果；NotFound 不调用回调"></figure>

Object 的 Get 失败，NotFound 时返回空 Result、nil，不调用 onError 或 onReconcile。**客户端里的 NotFound 与此回调中的“没找到所需字段”是两层。** 后者应由回调自选普通错误、结果或其它处理，不会因出现字段不存在便等同于这一 NotFound 分支。普通读取错误调用 onError（如果有）后仍返回错误，本类型没有把它直接转换为固定重排的设置。读取后 GVK 可由 Scheme 恢复，回调可返回 Requeue、RequeueAfter、任一项中的错误，外壳不再把它们覆盖成统一成功定时。

`WithObjectForOptions` 只追加非 nil 的 builder ForOptions，可以限制 watch 的范围。Object的 watch 按具体对象成为多个请求，若设并发多，多个对象可由多个 worker 进入，单对象多次事件也要由工作队列处理；回调仍须自己处理多个对象对共享状态的争用。List 的事件都成一个固定请求，queue 可合并，但多个控制器或请求在共享 manager 上仍会同时运行。列表回调中再启动不等待的后台任务，不能因此声称得到一次事务性的批处理。

### 索引、Scheme与失败的表面

<figure class="wiki-viz" data-viz="vald-f89-index" data-kind="step-machine" data-title="字段索引在 setup 登记：提取器、对象类型与初始化错误记录"></figure>

`addFieldIndex(field,indexer)` 忽略空字段或 nil 提取器，先初始化 map 再以字段名写入。同一个字段名在 option 序列里后写的提取器可替换前者。之后统一启动方 Build 控制器时调用 NewReconciler，再由它调 `setup(ctx,mgr,addToScheme,indexOn)`，有 manager 时才创建或复用 client，注册 Scheme，再对每个字段调用 `GetFieldIndexer().IndexField(ctx,indexOn,field,indexer)`。List 可以指定 addToScheme；这种情况下由所给函数代替该函数内的默认 client-go 注册步骤，不是注册后同时无条件再注册一套。Object 传默认。

List 的 WithFields 把字段选择器加入实际 ListOptions；它没有替调用者把这些过滤器再套到其它操作，也没有在读取结果上自行重新计算提取器，因此fields中的字段名不直接触发索引创建；注册后把选择器交给实际List调用才是列表过滤。对象类型也应使用对应的Scheme索引，字段提取器不会替你解码其它种类。若索引注册返回错误，setup 记 initErr 并停止后续字段；Reconcile 经 checkReady 先返回原因，不进入读取业务。

### 事件怎样转为请求

<figure class="wiki-viz" data-viz="vald-f89-events" data-kind="matrix-grid" data-title="事件到请求：安装不同 watch，List 固定请求合并触发，Object 用对象身份驱动读取"></figure>

List 的 `Watches` 取一个 `reconcile.Request{Name:r.name}`，用 `EnqueueRequestsFromMapFunc` 把每个事件映射到同一个请求。Reconcile 不拿它查对象，所以请求名只是队列中的一个批处理标识，不是被处理Pod的名字。统一 Start 遇到非空source会给它配事件源；如 Watches自己未给 handler，外层才以对象请求处理器补默认，本 List 已有固定请求。

Object 的 `For` 返回新建的 `PT(new(T))` 与配置选项。统一 Start加载这个 For，并仍检查 Owns、Watches，所以某控制器可以同时在几类资源上安装一些关联源。共享 manager 的队列负责去重与调度；关联事件仍需按各自请求读取，调度不承诺多个回调不会看到中间状态。并发数选项值是给 controller 的请求，非正保留运行时默认，并非所有 List 类型默认多线程。

### 两种接口并不共享的回调义务

Object 能返回 Result，因此 `TestObjectReconciler_Reconcile` 的 fake 测试把自定义 `Requeue:true`和 `RequeueAfter:3s` 直接送回，成功读、NotFound 和读取异常另行断言。List 的成功回排只由一个配置值决定，其错误路径和控制层分类也在 List 方法中；把 Object 的做法套到 List，会写错接口。两个测试都关注任务入站、回调结果、错误和边界，并不把“回调被调用过”当作业务写入成功或读到了可用资源。

此外，`Reconcile` 的 Context 由调用方提供，读可能取消或超时。字段索引注册用 NewReconciler的ctx，后续列表读用Reconcile的ctx，作用不同；不同Kind可以安装多个源，但每次回调使用自身收到的对象和上下文。

### 缓存字段键与业务字段的区别

在对象身上建立字段索引之前，业务应先确定哪条字段是可选的语义边界。比如按标签或命名空间筛选时，对应条件可以由Kubernetes的元数据规则处理；自定义路径则还要有索引提取函数、正确的资源种类和已创建缓存。索引返回多个值时可从多个筛选键找到同一对象，但重复的运行调用、缓存更新与业务对象的持久内容，不是由这些字符串数组本身协调的。也无需把整个索引表放进回收或修改字段的常规逻辑，它只回答匹配，不能代替对象更新。

## 一次操作里数据怎么变

实际操作可建成两条可对照的观察：

1. **List重新看集合。** 建立带字段索引的List协调器后，启动时注册缓存索引；一次事件只映射到固定请求，Reconcile重新查匹配列表，把结果交给回调。新增或删除符合过滤条件的对象，不需要改固定请求名；业务回调中的数据库更新、索引修改和失败处理不在这个外壳自动完成。
2. **Object依请求看目标。** 存在且可读时，外层的调用把对象交给回调，并接纳其RequeueAfter或error。对象随后被删除，旧请求再次执行时会拿到NotFound，得到空结果且不调onError；若仍有事件入队，也要等读取步骤确认对象状态。OnError此时只观察一般读错，不能用来替代业务结果。
3. **不是所有错误走同一出口。** 若初始化Scheme或索引登记失败，读取之前就会返回initErr。恢复应等初始化配置修正并由受管理的生命周期重新建立，而不是靠NotFound、OnError或对固定请求重排来自动消除。若只是列表过滤结果少，也应先查种类、提取器、键和注册是否匹配，还要检查读取时资源、目标是否仍存在和这次查询的实际集合，不能直接说它从未存在。

### 把三条路径放回一次控制器运行中

List是读取过滤条件匹配的集合，Object是读取请求所指定的一个实例。两者都只报告这次取得的结果，不持有对下一次读的新承诺，也不自动执行多个不同资源间的共同更新。能从前述操作中观察的事实包括请求是否被接纳、读是否成功、回调拿到了哪些内容，以及后续由谁决定重试。若某项具体写入已经发生，还需单独核对外部存储的真实值。对于List即使重复事件在队列中已合并，重新读时也可能有新的对象；对于Object即使传入的请求相同，若此前实例已被删除，可能在下一次Get遇NotFound。判断恢复或一致性，不能只看一次回调启动或一条结果消息。

## 关键取舍

- **一套公共装配支持两种一次处理的范围。** List让事件波次合成一次批查询，便于全量概览；Object按身份驱动一个业务回调。代价是前者丢下单个Request中非固定身份，后者不能自动汇总其它对象。选择应依据需要读的数据与要返回的处理结果。
- **类型在边界约束，控制选项不要处处泛型。** 用PT(new(T))与PL(new(L))获得类型，普通共享结构携带索引、配置和入口结果。构造时少写重复类型名，但回调仍需正确Scheme和合法约束；反射、泛型和元数据不会替你验证业务。
- **索引与过滤器合作，先完成初始化再提供服务。** 字段可以多个键，查询使用缓存中的对应索引。成本是索引必须和维护及 Schema相符，错误管理必须可见，有些字段预期只对筛选有意义而非新增领域字段。
- **按类型处理不同错误和返回值。** Object保留一般错误和回调Result，List有固定的成功和失败重排。调用方和运维能看到各自的反馈，但不能把List的吞错转排解释成业务一定完成，更不能把NotFound的忽略理解成业务删除已处理。

## 边界与常见误解

- **“List和Object都是由事件得到Reconcile，所以调用程序在每种情形下能收到同样的返回或调用同一回调次数”不成立。** List是固定请求并读全列表，回调接收 slice 无error返回值；Object按请求读一件并返回用户给的Result/error。同波次事件可以合并，不代表全局仅调用一次，也没有顺序或对象间原子性。
- **“List的Request名字也是Pod名，可以只读该对象；Object读失败也都会自动长期重排”不成立。** List忽略此身份并实际List，ObjectNotFound返回空而不重排、不调用onError；普通Get错误返回给运行时，且在设置时触发onError。应检查实际List和Object入口及其返回。
- **“在option中提供WithFields会直接把字段索引自动建好，或WithFieldIndex会过滤查询”不成立。** WithFieldIndex设置缓存键，WithFields设置List选择器。提取器是否与选择器一致、字段范围能否使用，需实际Scheme与缓存配置；字段输出多键也不是追加到对象字段值。
- **“注册字段索引是某次Reconcile顺便完成的，失败只影响空结果”不成立。** setup在NewReconciler时注册，错误记在initErr；Reconcile先checkReady返回。IndexField的ctx和查询的ctx不同，启动参数错误与单对象NotFound不在同一层。
- **“Object的回调返回RequeueAfter是外壳自动添加，List也能返回任意Result”不成立。** Object外壳直接返回回调项，List结果由success/错误配置决定且回调没error返回。测试中List能通过onError观察错误，不等于它自动令上游检测到失败或可任意重试。
- **“设并发数就是故意同时处理同一个对象，或字段索引回调执行于并发Update”不成立。** MaxConcurrentReconciles影响请求工作者并发；队列及控制器会控制事件到任务的分发，业务外部修改和冲突仍可能存在。索引提取器是索引构造逻辑，不等同资源更新事务。
- **“回调已跑或结果 nil 就说明写入永久成功”不成立。** Object的业务返回由回调定义，List没有保证性错误字段。下一步需要由控制器或资源所有者安排，请求重入不代表已达到一致状态。底层读写可能失败或竞态，幂等与恢复要由具体控制器实现。

## 源码落点

| 路径与符号 | 重点 |
| --- | --- |
| `internal/k8s/reconciler/list.go` 的 `listCore`、`NewListReconciler`、`ListOption`、`Watches` | 列表回调、选项、返回和固定请求 |
| `internal/k8s/reconciler/object.go` 的 `objectCore`、`NewObjectReconciler`、`ObjectOption`、`Reconcile`、`For` | 类型化对象读取、回调和事件源 |
| `internal/k8s/reconciler/base.go` 的 `baseReconciler`、`addFieldIndex`、`setup` | Manager、Scheme、索引和initErr |
| `internal/k8s/resource/client.go` 的 `Objectable`、`ListPtr`，另见 `internal/k8s/reconciler.go` | 泛型约束与统一启动的接口 |
| `internal/k8s/reconciler/reconciler_test.go` 的 `TestListReconciler_Metadata`、`TestReconciler_InitFailure` | 元数据、钩子与初始化失败的源码例 |

## 参考

- [泛型协调器公共初始化与钩子](https://github.com/vdaas/vald/blob/master/internal/k8s/reconciler/base.go)
- [List协调器及过滤和索引选项](https://github.com/vdaas/vald/blob/master/internal/k8s/reconciler/list.go)
- [Object协调器、对象读取与回调](https://github.com/vdaas/vald/blob/master/internal/k8s/reconciler/object.go)
- [Kubernetes控制器的统一装配](https://github.com/vdaas/vald/blob/master/internal/k8s/reconciler.go)

## 与主核 / AI 的关系

模型实验、索引作业或服务发布可能由 Kubernetes 事件触发，但一个事件本身不是可以照搬的执行清单。这里可以迁移的是两个简单的建模选择：按身份读取一个任务，或按一次过滤观察一组对象，再把具体处理写在回调里；字段索引只是加速缓存匹配。模型精度、向量召回和实验结论不因控制器收到事件而自动成立，模型任务也应另行处理重试、幂等、取消与失败结果。跨组件设计时，应把这套协调机制的职责留在正确的层。