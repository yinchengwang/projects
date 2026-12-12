---
project: kag_master
feature: topic01
title: 三条构图链的组装
page_type: feature
schema_version: 2
refs:
  - path: kag/builder/default_chain.py
    symbols: [DefaultStructuredBuilderChain, DefaultUnstructuredBuilderChain, DomainKnowledgeInjectChain]
  - path: kag/builder/main_builder.py
    symbols: [BuilderMain, get_runner]
  - path: kag/builder/runner.py
    symbols: [BuilderChainRunner, BuilderChainStreamRunner]
  - path: knext/common/base/chain.py
    symbols: [Chain, __rshift__, invoke]
  - path: knext/common/base/component.py
    symbols: [Component, __rshift__]
  - path: kag/common/registry/registrable.py
    symbols: [Registrable, from_config, register, create_kwargs]
---

# 三条构图链的组装

## 先讲个场景

你第一次照着文档写 `kag_config.yaml`。`kag_builder_pipeline` 底下是一棵很普通的嵌套字典：一个 `type` 字段说明这条链是哪一种，下面挂着 `reader`、`splitter`、`extractor`、`writer` 各一段。你改了两个参数，跑 `kag builder`，几百个文件就变成图里的点和边了。

跑通之后你开始动手改，于是撞上一串看起来互不相干的问题。

- 你把 `vectorizer` 整段删掉，重跑，没有报错，也没有任何提示说"少了一个组件"。它是被当成"允许缺省"处理了，还是被默默替换成了空实现？
- 你换成结构化入口，`kag_builder_pipeline` 里写 `type: structured_builder_chain`，然后发现这条链**没有 reader**，第一个组件是 `mapping`。为什么结构化数据不需要读文件？它读文件的活由谁干了？
- 你想注入一份已经建好的外部图谱，文档里提到 `domain_kg_inject`，你照着填进 `type`，得到的是一句 `is not a registered name`。到底哪个字符串才是对的？
- 你想在抽取后加一个自己写的组件。你把类写好、继承 `ExtractorABC`、打上 `@ExtractorABC.register("my_extractor")`，然后在配置里写 `type: my_extractor`——它居然真的接上了。**是谁把它塞到 splitter 和 vectorizer 之间的？** 链条上的顺序从来没人显式写过。

这四个问题的答案在同一个地方：`kag/builder/default_chain.py` 里的三个类，加上 `knext/common/base/` 里那两个 `__rshift__`。`kag/builder/default_chain.py` 全文只有两百多行，三个类加起来不到一百行有效逻辑，但它们是**整个构图阶段的接线板**：每个类用几个字段记住自己的组件，`build()` 用 `>>` 把它们折成一张 DAG，而"哪个组件放进哪个字段"这件事由注册中心按 `__init__` 的类型标注递归完成。

这一页讲的就是这条装配线：三个类各自的组件清单与拼接顺序、`>>` 如何把一个组件变成一个 DAG 节点、`type` 字符串如何选中对应的类、以及最容易被忽略的一个事实——**三条链共享同一套组装语法，却在执行时分成两条完全不同的路**。

## 一句话职责

`DefaultStructuredBuilderChain`、`DefaultUnstructuredBuilderChain`、`DomainKnowledgeInjectChain` 三个类各自用几个构造参数持有自己的组件（结构化：`mapping`/`writer`/可选 `vectorizer`；非结构化：`reader`/`splitter`/`extractor`/`vectorizer`/可选 `post_processor`/`writer`；注入：`external_graph`/`writer`/可选 `vectorizer`），`build()` 用重载过的 `>>` 把非空组件依次串成一张 networkx `DiGraph` 并包成 `Chain` 返回；组件本身则由 `Registrable.from_config` 依据构造参数的类型标注递归实例化，`type` 字符串决定实例化这三个类中的哪一个。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应一段真实的代码：

1. **让"配置"成为唯一的接线来源，而不是代码**。用户可以只改 YAML 就换掉 reader、换掉 splitter、加一个自己的 extractor，不需要碰任何 Python。实现方式是：链的构造参数**全部标注成抽象基类**（`ReaderABC`、`SplitterABC`、`ExtractorABC`……），注册中心看到标注就调 `annotation.from_config(...)`，把配置子树变成具体实例。于是"这条链上有哪些组件"这件事在配置里，"它们怎么连"这件事在 `build()` 里，两件事彻底分开。

2. **用同一条链抽象承载三种数据入口**。结构化数据的入口是一张已经规整的表/字典，不需要 reader 和 splitter；非结构化数据的入口是文件，必须先读再切；已有图谱的入口根本不需要读文件，只需要一个加载器。三条链的组件清单不同，但都是同一个 `KAGBuilderChain` 的子类、都产出 `Chain`、都被同一个 runner 以同样的方式调用。上游（runner、scanner、checkpoint）因此完全不需要知道链的类型。

3. **把"可选组件"这件事表达成 `None`，而不是表达成"另一种链"**。`vectorizer`、`post_processor`、`writer` 在三个类里都有 `= None` 默认值；`build()` 里的处理是"非空才串"。这样"有向量无后处理"和"有后处理无向量"都不需要新增类，也不需要写分支枚举——缺省不会在链中间留下断点，因为 `>>` 的第 0 个行为就是"右侧为空则原样返回"。

### 它不解决什么

四条边界，都是读这段代码时最容易高估它的地方：

- **不校验组件的类型是否接得上**。`build()` 里没有任何一处检查"splitter 的输出类型是不是 extractor 的输入类型"。`SplitterABC.output_types` 是 `Chunk`、`ExtractorABC.input_types` 是 `Chunk`，这两个声明存在，但组装过程一次都没读它们。接错了类型只会在运行到那一跳时抛异常，甚至可能静默产出错误形状的数据。真正的类型检查发生在别处：`BuilderComponent.invoke` 里对输入做 `BuilderComponentData` 包装，以及各组件自己的 `_invoke` 实现。

- **不做配置的强校验**。`from_config` 在构造完成后只对**剩余未使用**的参数打一条 `logger.warn`——字段名拼错（比如把 `post_processor` 写成 `postprocessor`）不会失败，那条配置会被 `**kwargs` 吞掉并静默丢弃。链的必填项也只在 Python 层面"缺了就是 `TypeError`"，没有一份 schema 告诉你哪几项可以省。

- **不保证 `build()` 每次被调用**。这一点最反直觉：`DefaultUnstructuredBuilderChain` 自己重写了 `invoke()`，其中**没有调用 `build()`**。也就是说在默认的 runner 路径上，非结构化链的 `>>` 组装代码一次都不会执行；只有结构化链和注入链（它们没重写 `invoke`，走 `KAGBuilderChain.invoke`）才真的"先 build 再执行"。同一个基类，两条路。

- **不负责组件的生命周期与缓存**。每次 `KAGBuilderChain.invoke` 都会重新 `build()` 一次，产出一个新的 `Chain` 与一个新的 `nx.DiGraph`；组件实例本身是复用的（它们挂在链对象上）。流式 runner 更进一步：它在每个 worker 进程的 initializer 里用 `to_config()` 的副本重建整条链，所以**跨进程的链对象是各自独立的一份**，构造期的额外开销（比如 `SchemaClient().load()`）会按进程数重复付。

### 上下游是谁

- **上游**：`BuilderMain.get_runner()` 读出配置里的 `kag_builder_pipeline` 交给 `BuilderChainStreamRunner.from_config(...)`；runner 的 `chain` 参数标注是 `KAGBuilderChain`，注册中心据此调 `KAGBuilderChain.from_config`，再由 `type` 选中三个子类之一。**顺序是硬的**：组件必须先实例化（`__init__` 里要读 `kag_project_config`），链才能在 `build()` 里用到它们。
- **下游**：`build()` 的返回值被 `KAGBuilderChain.invoke` 立刻取用——`chain.dag` 交给 `nx.topological_sort`，然后按前驱聚合输入逐个节点执行。所以 `build()` 返回的必须是一个**有 `.dag` 属性的 `Chain`**，不能是 `Component`；这一点由 `Component.__rshift__` / `Chain.__rshift__` 的返回值保证。
- **邻居**：`BuilderChainRunner`（线程池版本）与 `BuilderChainStreamRunner`（进程池版本）都只依赖 `chain.invoke(...)` 这一个方法，从不碰 `build()`。正因如此，非结构化链"重写 invoke、跳过 build"才有活路——它对 runner 是可替换的。

<figure class="wiki-viz" data-viz="kag-chains-relate" data-kind="graph-relate" data-title="三条链的组件指向：结构化只有 mapping→writer，非结构化是 reader→splitter→extractor→vectorizer→writer，注入链以 external_graph 开头"></figure>

## 数据结构长什么样

### 三个链类的构造参数

三个类都在 `kag/builder/default_chain.py` 里，差别全在"字段清单"和"拼接顺序"这两件事上：

| 类 | 注册名 | 必填参数 | 可选参数 | `build()` 的顺序 |
|---|---|---|---|---|
| `DefaultStructuredBuilderChain` | `structured`、`structured_builder_chain` | `mapping`、`writer` | `vectorizer` | `mapping` → (`vectorizer`) → `writer` |
| `DefaultUnstructuredBuilderChain` | `unstructured`、`unstructured_builder_chain` | `reader` | `splitter`、`extractor`、`vectorizer`、`post_processor`、`writer` | `reader` → `splitter` → (`extractor`) → (`vectorizer`) → (`post_processor`) → (`writer`) |
| `DomainKnowledgeInjectChain` | `domain_kg_inject_chain` | `external_graph`、`writer` | `vectorizer` | `external_graph` → (`vectorizer`) → `writer` |

三点值得注意。

**第一，注册名有两个字符串的类，`type` 写哪个都行**。`DefaultStructuredBuilderChain` 上叠了两个 `@KAGBuilderChain.register(...)`，一个短名 `structured`、一个长名 `structured_builder_chain`；非结构化同理。但 `DomainKnowledgeInjectChain` **只有一个注册名** `domain_kg_inject_chain`——文档里常见的 `domain_kg_inject` 并不会命中，`from_config` 会走到 `resolve_class_name` 的失败分支并抛 `ConfigurationError`，提示这个字符串"不是已注册的名字"。

**第二，只有 `reader` 是真正意义上的必填**。非结构化链把 `splitter`、`extractor`、`writer` 全给了 `= None` 默认值，`build()` 里全是"非空才串"。所以一条只有 reader 的链在**构造**层面是合法的：`build()` 会返回 `Chain(dag=单节点图)`。这不是"半成品"，而是一种被允许的最小形态。

**第三，`extractor` 的类型是 `Union[ExtractorABC, List[ExtractorABC]]`**。传一个列表时，`chain >> [ext_a, ext_b]` 会让 `__rshift__` 里的"右侧是列表就逐个建 DAG 再合并"分支生效，结果是**两个 extractor 并列成为上一跳的后继**（扇出），下一跳再汇合（扇入）。所以"多抽取器并行"这件事不需要新类，传列表就行——但这条能力只在 `build()` 产出的 DAG 上成立。

### `>>` 把组件折成 DAG，而不是折成列表

`>>` 的实现在两个类里各有一份，因为它们要处理的左侧对象不同：

| 左侧 | 实现位置 | 右侧是 Component 时 | 右侧是 None 时 |
|---|---|---|---|
| `Component`（如一个 reader 实例） | `knext/common/base/component.py` | 新建 `DiGraph`，加 `self`、加 `o`、加边，返回 `Chain(dag)` | `return self`（还是那个组件，**不是链**） |
| `Chain`（已有 DAG 的中间产物） | `knext/common/base/chain.py` | 复制 `self.dag`，从所有出度为 0 的节点连边到 `o`，返回 `Chain(dag)` | `return self`（仍是 `Chain`）；但传 `[None]` 这种"非空列表里含空值"时，循环里 `o.dag` 会抛 `AttributeError` |

`Component.__rshift__` 是"起手"：第一次拼接必须由它把左侧的裸组件变成一张图。`Chain.__rshift__` 是"续接"：从第二跳开始，左侧已经是 `Chain`，它复制一份现有 DAG 再加边——**注意是复制，不是原地改**。这意味着每条中间链对象都是不可变的，`build()` 里的每一行 `chain = chain >> x` 都在丢弃上一条链、留下一张新图。

还有一个细节决定了"顺序由谁决定"：`Chain.__rshift__` 在连边之前会先求 `end_nodes`（出度为 0 的节点），再把这些节点全部指向 `o`。所以**新组件的接入点始终是"当前图的叶子"**，而不是"数组的末尾"——这两者在列表形态下是一回事，在已经扇出的图里就不是了：两个并列的 extractor 都是叶子，于是下一跳的 `vectorizer` 会同时收到两支的边。

### 注册名就是配置里的 `type`

`Registrable._registry` 是一个"基类 → {名字: (子类, 构造器名)}"的字典。`KAGBuilderChain.register("structured")` 做三件事：把 `DefaultStructuredBuilderChain` 记进 `_registry[KAGBuilderChain]["structured"]`；如果带 `as_default=True` 就同时把基类的 `default_implementation` 设成这个名字；以及——这一件最容易漏看——**用 `autoargs` 把子类的 `__init__` 包了一层**。

`autoargs` 的作用是：在 `__init__` 的函数体执行**之前**，先把实参按参数名 `setattr` 到 `self` 上。所以 `DefaultStructuredBuilderChain.__init__` 里那三行 `self.mapping = mapping` 在语义上是冗余的，但 `to_config()` 依赖的正是这些属性：它遍历 `__constructor_called__.keywords`，逐个 `getattr(self, k)` 取值再递归转回配置。`autoargs` 保证了即使某个 `__init__` 忘了赋值，属性也在。

<figure class="wiki-viz" data-viz="kag-chains-optional-matrix" data-kind="matrix-grid" data-title="可选组件的四种组合：有向量无后处理、有后处理无向量都能装配，矩阵里每一格是一条真实可构造的链形态"></figure>

## 怎么实现的

### 第一步：配置里的 `type` 决定实例化哪个类

`BuilderMain.get_runner()` 只做一件事：把 `self.config["kag_builder_pipeline"]` 交给 `BuilderChainStreamRunner.from_config(...)`。runner 的构造参数里有两个关键标注——`scanner: ScannerABC` 和 `chain: KAGBuilderChain`。`create_kwargs` 看到标注后调 `construct_arg`，而 `construct_arg` 的第一条判断是 `hasattr(annotation, "from_config")`；`KAGBuilderChain` 继承自 `Registrable`，所以命中，于是执行 `KAGBuilderChain.from_config(config)`。

`from_config` 里第一步是 `choice = params.pop("type", default_choice)`。`KAGBuilderChain` 自己没有 `default_implementation`（三个子类里没有一个带 `as_default=True`），所以 `default_choice` 是 `None`；缺 `type` 时 `choice` 也是 `None`，代码会走 `if choice is None: subclass, constructor_name = cls, None` —— **退化成实例化基类本身**。而 `build` 在 `BuilderChainABC` 上是 `abstractmethod`、`KAGBuilderChain` 没有实现它，于是这一步直接以 `TypeError`（不能实例化抽象类）失败。失败得很早，但错误信息里不会出现"你少了 type"这句话。

选到子类之后，`from_config` 递归调 `retyped_subclass.from_config(params, constructor_to_call=subclass, ...)`，`constructor_to_inspect` 变成子类的 `__init__`，接着把剩余的字典交给 `create_kwargs`。

### 第二步：`create_kwargs` 按类型标注递归装配子组件

这是整套机制里最不显眼、但承重最大的一段。`create_kwargs` 用 `extract_parameters` 拿到构造函数的形参表，对每个形参调 `pop_and_construct_arg`：从配置树里 `pop` 掉同名键，取出值，再根据**类型标注**决定怎么处理。

- 标注是 `ReaderABC`、`SplitterABC`、`ExtractorABC` 这类"自己有 `from_config`"的类 → `annotation.from_config(...)`，配置子树变成一个具体组件；
- 标注是 `int`、`bool`、`str`、`float` → 走对应的标量铸造；
- 标注是 `Union[ExtractorABC, List[ExtractorABC]]` → 依次尝试每个分支，抛异常就换下一个，全失败才报错；
- 标注是 `List[SomeABC]` → 逐元素 `from_config`；
- 形参是 `**kwargs` → 把"所有还没被 pop 掉的残余配置"整包塞进去。

于是"谁被放进哪个字段"完全由**配置里的键名 + 构造函数里的参数名**这一对相等关系决定，与 YAML 的书写顺序无关。你写 `reader` 在前还是 `writer` 在前，装出来的对象一样。

`pop` 这个动作有个副作用值得知道：`actual_params` 是被就地修改的。构造结束后，`from_config` 会检查 `len(params) > 0`，非空就打 `logger.warn("These params are not used for constructing ...")`。这条 **warn 而不是 error** 的选择，是"配置拼错会静默丢字段"这个坑的直接来源。

### 第三步：`build()` 用 `>>` 折出 DAG

三个 `build()` 的骨架是同一个模式：起手式拼接 + 若干条"非空才接"。结构化链最短：

```python
if self.vectorizer:
    chain = self.mapping >> self.vectorizer >> self.writer
else:
    chain = self.mapping >> self.writer
return chain
```

这里有个 Python 求值顺序的细节：`a >> b >> c` 等价于 `(a >> b) >> c`。第一次 `mapping >> vectorizer` 走的是 `Component.__rshift__`（`mapping` 是裸组件，左侧没有 `.dag`），返回一个 `Chain`；第二次 `Chain >> writer` 走的是 `Chain.__rshift__`，复制已有图再加边。**所以"起手式必须是组件"不是风格问题，是 `Component.__rshift__` 与 `Chain.__rshift__` 分工的必然结果**——左侧永远是"还没成图的组件"或"已经成图的链"，没有第三种。

### 第四步：可选组件逐段追加，缺省不留断点

非结构化链把上面那个模式展开成了五段：

```python
chain = self.reader >> self.splitter
if self.extractor:
    chain = chain >> self.extractor
if self.vectorizer:
    chain = chain >> self.vectorizer
if self.post_processor:
    chain = chain >> self.post_processor
if self.writer:
    chain = chain >> self.writer
return chain
```

第一行是**无条件的**，这也是这一节最值得看的一处。`splitter` 默认是 `None`，那一行仍然会执行。为什么不会留下断点？因为 `Component.__rshift__` 的第一行是 `if not other: return self`——右操作数为 `None` 时直接原样返回左侧的**组件**（注意：不是 `Chain`）。于是 `chain` 这个名字在这一刻指的是 `self.reader`，一个裸组件；下一段 `chain >> self.extractor` 又落回 `Component.__rshift__`，从头建图，`reader → extractor` 一条边。缺省被"跳过"了，而跳过之后的图仍然是完整的。

但同一个宽容度并不对称：`invoke()` 里 `splitter` 是**硬用**的——`for chunk in reader_output: splitter_output.extend(self.splitter.invoke(chunk, ...))`，`None.invoke` 会抛 `AttributeError`。所以"splitter 可省"只在 `build()` 成立，在 `invoke()` 不成立。

### 第五步：DAG 按拓扑序推进，每个节点内并行

结构化链与注入链没重写 `invoke`，用的是 `KAGBuilderChain.invoke`：先 `chain = self.build(file_path=file_path, **kwargs)`，再取 `chain.dag`，`list(nx.topological_sort(dag))`，然后顺序遍历这批节点。对每个节点，先把所有前驱的输出 `extend` 成一个输入列表；没有前驱的节点拿到的是 `[file_path]`——这个形参名是历史遗留，runner 实际传进来的是 **scanner 产出的 item**（结构化场景下是 dict），不是路径。拿到输入后 `execute_node` 起一个 `ThreadPoolExecutor(max_workers)`，把列表里的每个元素并发喂给同一个节点，再把结果摊平。

所以并行度有两层：**节点之间是串行**（严格按拓扑序，一个节点跑完才轮到下一个），**节点内部是并行**（一个节点对它收到的 N 个输入并发处理）。这个结构决定了吞吐的天花板在前者：`extractor` 一慢，后面的 `vectorizer` 就得等它全部跑完。

### 第六步：非结构化链另有一条不走 DAG 的 `invoke`

`DefaultUnstructuredBuilderChain.invoke` 是一段完全独立的实现，形态与第五步不同：`reader` 与 `splitter` 显式、串行地调用；切出来的 chunk 先按 `processed_chunk_keys` 过滤（去重/断点续跑），再对剩下的一批 chunk 起**一个**线程池，每个 chunk 内部按 `[extractor, vectorizer, post_processor, writer]` 这个**写死的列表**顺序走完，`None` 的节点 `continue` 跳过。

这条路径与 `build()` 产出的 DAG 在语义上等价，但实现上毫无关系：它不读 `dag`，也不看 `_last`，组件顺序来自那个硬编码列表而不是 `>>` 的连接关系。**你如果自定义了一个类、想让它在非结构化链里"插到 vectorizer 前面"，只能靠这个列表的顺序，而不是靠你写 `>>` 的顺序**。两个地方各有一份顺序真相，这是这套设计里最需要小心的重复。

<figure class="wiki-viz" data-viz="kag-chains-build-steps" data-kind="step-machine" data-title="build() 的逐段追加：起手 reader 与 splitter 无条件相接，再按 extractor/vectorizer/post_processor/writer 是否为空逐段接上"></figure>

## 一次操作里数据怎么变

拿一条真实的最小非结构化链走一遍：配置文件里 `type: unstructured_builder_chain`，配了 `md_reader`、`outline_splitter`、`schema_free_extractor`、`kg_writer`，**没配 vectorizer 也没配 post_processor**。

| 步 | 动作 | 手上是什么 | 关键字段 / 结果 |
|---|---|---|---|
| 1 | `BuilderMain.get_runner()` | 配置 dict | 取 `kag_builder_pipeline` |
| 2 | `BuilderChainStreamRunner.from_config(...)` | runner 实例 | `type: stream` 命中 `BuilderChainStreamRunner` |
| 3 | `create_kwargs` 处理 `chain` 形参 | 配置子树 | 标注是 `KAGBuilderChain`，转调 `KAGBuilderChain.from_config` |
| 4 | `from_config` pop 掉 `type` | 字符串 | `unstructured_builder_chain` → `DefaultUnstructuredBuilderChain` |
| 5 | 递归装配四个组件 | 四个实例 | `reader`/`splitter`/`extractor`/`writer` 各自 `from_config` |
| 6 | `vectorizer`、`post_processor` 缺省 | `None`、`None` | 沿用默认值，`create_kwargs` 里"等于默认值就不传" |
| 7 | `autoargs` 先 setattr | 六个属性落位 | `self.reader` 等，`__init__` 体尚未执行 |
| 8 | 进进程池，`_init_worker` | 每个 worker | `chain.to_config()` 的副本再 `from_config` 一次 |
| 9 | `process_chain.invoke(data, ...)` | 命中重写的 `invoke` | **`build()` 不执行**，DAG 不存在 |
| 10 | `reader.invoke(input_data, key=...)` | `List[Chunk]` | key 是 `generate_hash_id(input_data)` |
| 11 | 逐 chunk `splitter.invoke(chunk, key=chunk.hash_key)` | 更多 `Chunk` | splitter 的 `inherit_input_key` 是 False |
| 12 | 按 `processed_chunk_keys` 过滤 | 待处理 chunk 子集 | 跳过的计入 `Checkpointed` |
| 13 | 每 chunk 走 `[extractor, vectorizer, post_processor, writer]` | `SubGraph` 链 | `None` 的两个 `continue` 跳过 |
| 14 | 结果包成 `BuilderComponentData` | 带 `hash_key` 的对象 | `suffix` 取 `type(self).__name__` |
| 15 | runner 收 `chain_output` | 统计 dict | 只数 `SubGraph` 的 nodes/edges 写 checkpoint |

三点值得留意。

**第一，第 9 步是这一页的分水岭。** 同一份配置如果换成 `type: structured_builder_chain`，第 9 步会走基类的 `invoke`，于是第 9.5 步会多出一次 `build()`：`mapping >> writer`（无 vectorizer 时）产出一张只有两个节点、一条边的图，然后 `topological_sort` 得到 `[mapping, writer]`，`mapping` 作为零前驱节点拿到 `[file_path]`。两条链在第 9 步之后就没有共同的执行逻辑了。

**第二，第 6 步的"缺省"不是"传了 None"，而是"根本没传"。** `create_kwargs` 里有一条 `if constructed_arg is not param.default: kwargs[param_name] = constructed_arg`——构造出来的值等于形参默认值时，这个 kwarg 会被**省略**，让 Python 自己填默认值。所以缺省的 `vectorizer` 在 `__init__` 里是 `None`，不是某个空实现的 `VectorizerABC`。这一点决定了 `build()` 里 `if self.vectorizer:` 判的是"用户配了没有"，而不是"功能开没开"。

**第三，第 11 步的 key 在换。** reader 与 splitter 的 `inherit_input_key` 都是 `False`，`BuilderComponent.invoke` 因此在输出时把 `output_key` 置 `None`，`BuilderComponentData` 会退回去用 `get_object_hash_key`——有 `hash_key` 属性就用它（`Chunk` 有），否则 `generate_hash_id`。这就是为什么 checkpoint 的粒度落在 chunk 上：同一份文档重跑时，已经抽过的 chunk 能靠 key 命中而跳过。

### 为什么"组装"必须发生在构造期，而不是执行期

如果链的组件在第一次 `invoke` 时才按配置去找，那么每处理一份文档都要重新解析一次配置、重新 `SchemaClient().load()` 一次。现在的位置是：配置文件 → 对象树（一次）→ DAG（每次 `invoke` 一次，但只涉及几个节点和几条边）→ 执行。**"贵的东西"（连服务、读 schema、起 LLM 客户端）放在构造期，"便宜的东西"（拼图）放在执行期**，代价是结构化链每次 `invoke` 都会新建一个 `Chain` 对象——一个几个节点的 `DiGraph`，相对于一次抽取的耗时可以忽略。

### 为什么三个类不复用一个"通用链"

看起来一个类就够了：把所有组件都做成可选，`build()` 里按顺序接上，`reader` 和 `mapping` 二选一起手。但那样会得到一个**允许非法组合**的类：`mapping` 和 `reader` 同时配、或者都不配，都是"能构造出来但跑不通"的状态。拆成三个类的收益就在这里：每个类的必填参数（`mapping`、`reader`、`external_graph`）就是它的入口声明，缺了会在构造期以 `TypeError` 直接失败，而不是在跑到一半时才发现没有起点。代价是三份几乎相同的 `build()` 代码，以及每加一种入口就要加一个类。

## 关键取舍

### 取舍一：靠类型标注装配，而不是靠显式注册表映射

代价是"配置里能写什么"这件事变得**隐式**：一个字段合不合法，要去看那个类的 `__init__` 签名，而没有一份统一的配置 schema 可以查。文档里漏写一个参数名，用户写错了只会拿到一句 `logger.warn`。

换成显式映射（一张 `{"reader": ReaderABC, "splitter": SplitterABC, ...}` 的表，手动分发）会怎样：多一份必须与构造函数同步维护的映射，加一个参数要改两处，而且失去了"标注成 `Union[ExtractorABC, List[ExtractorABC]]` 就自动支持列表"这类免费能力。**用"签名即 schema"换掉一张手工映射表**，代价是把可读性押在了类型标注上——而 Python 的类型标注在运行时是可以被忽略的，所以这套机制对"忘了写标注"这件事零容忍：漏标注的参数不会 `from_config`，配置子字典会被原样当 dict 传进去。

### 取舍二：可选组件用 `None` 表示，而不是用"空实现"

代价是每一处用到组件的地方都要写 `if x:` 或 `if node is None: continue`。`build()` 里五段、`invoke()` 里一个 `continue`、`run_extract` 的循环里还有一次——**同一份"可能没有"的认知被表在了三个地方**，任何一处漏写就是一个 `AttributeError`。

换成空实现（一个 `NullVectorizer` 什么都不做，只是透传）会怎样：所有 `if` 都能删掉，链的形状恒定。但代价更大——`build()` 里"用户配了没有"这个信息就消失了，`to_config()` 回写配置时会多出一堆用户从没写过的组件，配置的双向一致性被破坏；而且每个抽象基类都要多维护一个空实现类。**用几个 `if` 换掉 N 个空实现类**，在这个规模下是划算的。

### 取舍三：非结构化链重写 `invoke`，而不是复用 DAG 执行器

代价是两套执行语义并存：`build()` 拼出的顺序和 `invoke()` 里那个硬编码列表必须**人工保持同步**，改一处忘一处就会出现"图画的和跑的不一样"。这也是这一页花了一节去讲它的原因。

换成统一走 DAG 会怎样：非结构化链需要的能力——按 chunk 过滤、对 chunk 级并行、把 `processed_chunk_keys` 一路透传进组件——在通用 DAG 执行器里都没有位置。要么给 `KAGBuilderChain.invoke` 加一堆特判，要么把"chunk 级并行"这个非结构化独有的语义硬塞进"节点级并行"。**用一份重复的顺序列表换掉一个被特判污染的通用执行器**，选择的是"局部重复、全局干净"。

## 边界与常见误解

**误解一：以为注入链的 `type` 是 `domain_kg_inject`。** 实际只有 `domain_kg_inject_chain` 一个注册名，没有短别名。写成 `domain_kg_inject` 会在 `resolve_class_name` 里被判为"未注册的名字"，报错信息还会建议你检查 `--include-package`，把排查方向带偏。

**误解二：以为 `build()` 一定会被执行。** 非结构化链自己重写了 `invoke()`，其中没有 `build()` 调用。默认 runner 走的就是这个重写版本，所以对 `unstructured_builder_chain` 而言，`reader >> splitter >> ...` 那几行代码**一次都不会跑**；它只在有人显式调 `KAGBuilderChain.invoke` 时才生效。

**误解三：以为 `reader >> None` 会得到一条链。** 实际 `Component.__rshift__` 在右操作数为空时 `return self`，返回的是**那个组件本身**。所以如果 `splitter`、`extractor`、`vectorizer`、`post_processor`、`writer` 全部缺省，`build()` 的返回值就是一个 `ReaderABC` 实例而不是 `Chain`，随后 `KAGBuilderChain.invoke` 里的 `chain.dag` 会 `AttributeError`。只要还剩任意一个可选组件接在 `reader` 之后，返回值就又是 `Chain` 了——这条缺口的触发条件是"整条链只有 reader"。

**误解四：以为 `>>` 连接的是列表。** 实际每次有效拼接都返回一个**新的 `Chain`**，其 `.dag` 是复制旧图后加边得到的（右操作数为空时是个例外，那时原样返回左侧、不产生新对象）。所以 `build()` 里 `chain = chain >> x` 不是在往一个数组里 push，而是在替换整张图；也因此"顺序"来自图的连边关系，而不是来自代码书写的先后。

**误解五：以为配置里写错字段名会报错。** 实际只会得到一条 `logger.warn("These params are not used for constructing ...")`。拼错的键会被 `**kwargs` 接收（`BuilderComponent.__init__` 带 `**kwargs`），然后落在 `self.kwargs` 里再也不被使用；缺一个必填项才会以 `TypeError` 失败。

**误解六：以为 `Chain.__rshift__` 里"右侧也是 Chain"的分支能用。** 读代码会看到 `elif isinstance(o, Chain)` 里老老实实算出了 `combined_dag` 并加了边，但那个变量**没有被 `append` 进 `dag_list`**，`nx.compose_all(dag_list)` 自然也不包含它——实际效果是"右侧的链被整个丢掉"。三个 `build()` 都只拼接组件，所以这条死分支不会在默认路径上暴露。

**误解七：以为 `node._last` 能标记"最后一个组件"。** `Runnable` 上定义的是 `_last = False` 这个类属性，而 `Component.__rshift__` 在空右侧分支里写的是 `self.last = True`（**没有下划线**）。两个名字对不上，所以 `Chain.__rshift__` 里那两处 `node._last` 永远读到 `False`，实际起作用的只有 `out_degree == 0`。

**误解八：以为 `extractor` 只能是单个。** 它的标注是 `Union[ExtractorABC, List[ExtractorABC]]`，传列表会在 `build()` 里形成扇出再扇入的图。但 `DefaultUnstructuredBuilderChain.invoke` 的 `run_extract` 是直接对 `self.extractor` 调 `execute_node`，列表没有 `.invoke`，所以**列表形态只对走 DAG 的路径有效**。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `kag/builder/default_chain.py` | `DefaultStructuredBuilderChain` | 结构化链：`mapping` 起手，`vectorizer` 可选，`writer` 收尾 |
| `kag/builder/default_chain.py` | `DefaultUnstructuredBuilderChain` | 非结构化链：`reader >> splitter` 起手，三段可选，另有一份重写的 `invoke` |
| `kag/builder/default_chain.py` | `DomainKnowledgeInjectChain` | 注入链：`external_graph` 起手，注册名只有 `domain_kg_inject_chain` |
| `kag/builder/main_builder.py` | `BuilderMain` | 读 `kag_builder_pipeline`，交给 runner |
| `kag/builder/main_builder.py` | `get_runner` | `BuilderChainStreamRunner.from_config` 的唯一入口 |
| `kag/builder/runner.py` | `BuilderChainRunner` | 线程池版 runner，只依赖 `chain.invoke` |
| `kag/builder/runner.py` | `BuilderChainStreamRunner` | 进程池版 runner，在 worker initializer 里重建链 |
| `knext/common/base/chain.py` | `Chain` | 持有 `dag`，`invoke` 按拓扑序推进 |
| `knext/common/base/chain.py` | `__rshift__` | 续接：复制旧图、从叶子连边、返回新 `Chain` |
| `knext/common/base/component.py` | `Component` | 裸组件的起手式拼接，空右侧返回自身 |
| `kag/common/registry/registrable.py` | `Registrable` | 注册表与 `to_config` 的双向转换 |
| `kag/common/registry/registrable.py` | `from_config` | pop `type` 选类，逐参数递归装配 |
| `kag/common/registry/registrable.py` | `create_kwargs` | 按类型标注决定每个参数怎么构造 |
| `kag/common/registry/registrable.py` | `register` | 写入 `_registry`，并用 `autoargs` 包 `__init__` |

## 参考

- [KAG 官方仓库](https://github.com/OpenSPG/KAG)：本文所有符号的出处，`kag/builder/default_chain.py` 与 `kag/builder/runner.py` 覆盖了整条装配链。
- [networkx DiGraph 文档](https://networkx.org/documentation/stable/reference/classes/digraph.html)：`topological_sort`、`compose_all`、`out_degree` 与 `predecessors` 的语义，是理解 `>>` 如何把组件折成图的前提。
- [OpenSPG 项目主页](https://github.com/OpenSPG/openspg)：KAG 的图存储与 schema 服务端，`SchemaClient`、`GraphClient` 与 `KGWriter` 的目标系统。
- [Python 数据模型：运算符重载](https://docs.python.org/3/reference/datamodel.html#emulating-numeric-types)：`__rshift__` 的调用约定与 `a >> b >> c` 的左结合求值顺序。

## 与主核 / AI 的关系

主核的构图层同样是"配置 → 组件树 → DAG"，但有两点不同：组件连接有显式的拓扑校验，且每种链只有一个执行入口。对照这一页，五条工程启示：

1. **"配置即 schema"能省下一张映射表，但会把校验推迟到运行时。** `create_kwargs` 靠类型标注递归装配，代价是拼错的键只换来一句 warn。给 agent 设计插件式装配时，如果选这条路，就必须把"未使用的键"从 warn 升级成 error，否则配置会慢慢烂掉。
2. **顺序只能有一份真相。** 非结构化链的 `build()` 与 `invoke()` 各存了一份组件顺序，这是本页最危险的一处重复。凡是"声明式配置 + 命令式执行"并存的地方，都要问一句"这两份顺序会不会漂移"，答案如果是"会"，就值得把执行也改成读同一份结构。
3. **可选组件的"没有"要能被下游区分。** `None` 与"空实现"是两个不同语义：前者是"用户没配"，后者是"配了但不做事"。选 `None` 就必须在每个使用点写判空，选空实现就必须保证 `to_config` 不把它写回配置。混用会让"这条链到底启用了什么"变得不可回答。
4. **两个重载的 `>>` 要明确"谁是起手"。** `Component.__rshift__` 建图、`Chain.__rshift__` 续图，分工清晰；但空右侧时一个返回组件、一个访问 `.dag` 抛异常，说明"空值语义"没有统一。设计链式 API 时，空值行为必须两端一致，否则"缺省"会在某个组合下变成崩溃。
5. **让上游只依赖一个方法。** 两个 runner 都只调 `chain.invoke(...)`，从不碰 `build()`，这才让"非结构化链重写 invoke"成为可能。把一个抽象收敛成单一入口，换来的正是实现方可以走完全不同的内部路径。
