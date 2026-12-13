---
project: agentlite
feature: base-agent
title: BaseAgent 的装配顺序与依赖注入
page_type: feature
schema_version: 2
refs:
  - path: agentlite/agents/BaseAgent.py
    symbols: [BaseAgent, __add_st_memory__, __add_inner_actions__]
  - path: agentlite/agents/ABCAgent.py
    symbols: [ABCAgent]
  - path: agentlite/agent_prompts/BasePrompt.py
    symbols: [BasePromptGen]
  - path: agentlite/memory/AgentSTMemory.py
    symbols: [DictAgentSTMemory, AgentSTMemory]
  - path: agentlite/actions/__init__.py
    symbols: [ThinkAct, FinishAct, PlanAct]
  - path: agentlite/logging/__init__.py
    symbols: [DefaultLogger]
---

# BaseAgent 的装配顺序与依赖注入

## 先讲个场景

你照着示例建第一个 agent，构造参数写了六个：名字、角色、llm、动作列表、约束、推理类型。跑起来了。然后你想做三件很自然的事，每一件都撞墙。

第一件：换短期记忆。你手写了一个带上限的记忆类，想塞给 agent，于是在构造时多传一个关键字。构造不报错，agent 也照常跑——可你往自定义记忆里加的断点永远不触发，任务记忆实际还是框架默认的那份。你传进去的东西去了哪？答案是被 `**kwargs` 吞了：`BaseAgent.__init__` 的签名末尾挂着一个 `**kwargs`，里面什么都接、什么都不用。

第二件：改步数上限。主循环最多跑几轮，是由 `max_exec_steps` 控制的，你想改成 5，于是同样在构造时传了个同名关键字。依然静默无效，下一次 `execute` 还是跑到框架写死的 20。

第三件最吓人。你连着建了两个 agent，第一个用默认的 `reasoning_type="react"`，第二个想用 `"act"`（只要 Finish，不要 Think）。结果第二个 agent 的动作空间里仍然有 Think。换一个从没建过的名字、换一个全新的进程，第一次构造是对的，第二次就错了——因为 `actions` 的默认值是一个列表对象，`__add_inner_actions__` 用 `+=` 往它身上追加动作，追加的结果留在函数默认上，下一个实例直接继承了上一个的遗产。

三个现象都指向同一个构造函数：`BaseAgent.__init__`。它做的事其实很机械——调父类、存入参、补三个框架自己生成的依赖（prompt 生成器、短期记忆、内置动作）、最后按 `reasoning_type` 把内置动作拼进动作列表。这一页要讲清的就是这个装配过程：哪些依赖是调用方给的、哪些是框架在构造里现造的、现造的顺序为什么是提示词生成器在前、内置动作在后，以及那两处共享状态（函数默认列表与模块级日志单例）到底在什么时候开始串扰。a01 已经讲过父类 `ABCAgent` 怎么生成身份，本页只在装配开始处提一句，不重复。

## 一句话职责

`BaseAgent.__init__` 先调 `ABCAgent` 的构造拿到身份，再把调用方传入的 `llm`、`actions`、约束与指令原样存下，随后依次现造 `BasePromptGen`（提示词生成器）、`DictAgentSTMemory`（短期记忆），最后按 `reasoning_type` 把框架内置的 `ThinkAct`、`PlanAct`、`FinishAct` 追加进动作列表并去重——它不校验任何依赖是否可用，不接管的构造参数一律被 `**kwargs` 静默吞掉。

## 机制是什么

### 它解决什么

三个具体问题，每个都能指到 `__init__` 里的具体一行：

1. **让 agent 在构造结束时就「能跑」，而不是先建个空壳再逐个补依赖。** 一次构造走完，实例上该有的字段全齐了：身份四个、模型一个、动作列表一份带内置动作、提示词生成器、短期记忆、日志器、步数上限、任务池。调用方拿到对象就能直接 `agent(task)`，不需要再调任何初始化方法。装配顺序被写死在构造函数里，就是为了保证「构造返回即可用」这条不变式。
2. **把「可替换的依赖」和「框架固定的依赖」分开。** `llm` 与 `logger` 是入参，调用方想换就换；`prompt_gen` 用固定的 `BasePromptGen`、短期记忆用固定的 `DictAgentSTMemory`，框架现造，不接受入参。换句话说，这套设计只在两个点上留了注入孔：模型后端和日志落点。提示词拼装和记忆结构是框架自己的地盘，子类要想改，前者得换整个生成器类，后者得在构造之后再调一次装配方法（见下）。
3. **让动作空间 = 调用方动作 + 内置动作 自动合成。** 调用方只需要给出自己的工具动作，`Think`、`Plan`、`Finish` 这三个内省动作由框架按 `reasoning_type` 补齐。选 `react`，框架加 `ThinkAct` 与 `FinishAct`；选 `act`，只加 `FinishAct`；选 `planact`，加 `PlanAct` 与 `FinishAct`；选 `planreact`，三个全加。没有 `Finish` 的动作空间不可能完成任务，所以框架保证：只要推理类型合法，结束动作一定在里面。

### 它不解决什么

四条边界，都是这个构造函数最容易被高估的地方：

- **不校验注入的依赖。** `llm` 传 `None`、传一个整数、传任何没有 `run` 方法的对象，构造全都成功。错误被推迟到第一次真正调用 `llm_layer` 时才爆发（`'NoneType' object has no attribute 'run'`）。日志器同理，它在构造里只是被存下来，直到主循环触发第一个日志钩子才会用到。换句话说，构造成功只证明「参数接下了」，不证明「依赖能用」。
- **不接管未知参数。** 签名末尾的 `**kwargs` 接下所有额外关键字然后丢弃。想传 `short_term_memory=`、`max_exec_steps=`、任何自定义配置都不会生效，也不会报错。最危险的不是「没生效」，是「你以为生效了」——调试时去查自己的对象为什么没被用上，会先怀疑自己的类写错了。
- **不隔离共享对象。** `actions` 参数的默认值是一个字面量列表，Python 只在函数定义时建它一次，此后每次省略该参数的构造都拿到同一个列表对象。`__add_inner_actions__` 用 `+=` 往这份列表上追加内置动作，等于把上一个 agent 的动作写进了所有后继实例的起点。实测：在同一进程里先建 `reasoning_type="react"` 的 agent，再建 `"act"` 的 agent，后者的动作空间是 `['Think', 'Finish']`，而不是应有的 `['Finish']`；再建一个推理类型写错的，后者动作空间非但不是空的，反而是 `['Think', 'Finish']`——污染已经扩散三代。日志器的默认值是模块导入时建好的单例 `DefaultLogger`，所有走默认路径的 agent 共享同一个日志器对象，关掉一个等于关掉所有。
- **去重只按对象身份，不按动作名。** `__add_inner_actions__` 最后做 `list(set(self.actions))`，`set` 里的元素是动作对象本身，哈希按对象算。所以你自己写了一个名字也是 `Finish` 的动作放进列表，框架内置的 `FinishAct` 和你的 `Finish` 会同时留下。之后 `forward` 派发时会把每个都调用一遍，后一个的返回值覆盖前一个，任务答案以最后一个为准，中间还多花了一次调用。实测：两个同名 `Finish` 动作，`forward` 两个都执行，`task.answer` 存的是最后一个的观察。

### 上下游是谁

- **上游**：调用方传七个参数进来——必传的 `name`、`role`、`llm`，可选的 `actions`、`constraint`、`instruction`、`reasoning_type`、`logger`。其中 `constraint` 与 `instruction` 有框架给的默认文本，来自 `DEFAULT_PROMPT` 字典；`reasoning_type` 默认 `"react"`。
- **下游一**：`ABCAgent.__init__`（父类）。装配第一步是 `super().__init__(name=name, role=role)`，拿到 `name`、`role`、`join_time`、`id` 四个字段，然后子类又把 `name` 与 `role` 原样重赋一遍（a01 已提过这处冗余，这里只需记住：`join_time` 与 `id` 全程只写一次）。
- **下游二**：`BasePromptGen`。装配时用 `self.role`、`self.constraint`、`self.instruction` 三个已存下的值现造一份提示词生成器。它持有这三个字符串的副本，之后改 agent 上的约束不会传导到生成器上。
- **下游三**：`DictAgentSTMemory`。由 `__add_st_memory__` 现造，构造参数只有一个 `agent_id=self.id`。注意它只存不用，记忆字典的外层键是 `task.task_id`（a02 已讲透），`agent_id` 在这里只是个【存名字】的字段。
- **下游四**：内置动作单例。`ThinkAct`、`PlanAct`、`FinishAct` 是 `agentlite/actions/__init__.py` 在包导入时建好的三个全局对象，所有 agent 共享同一批。拼进来的是这些现成对象，不是新建的副本。

<figure class="wiki-viz" data-viz="agentlite-base-layers" data-kind="arch-layers" data-title="BaseAgent 装配后的五层依赖：调用方、Agent 本体、提示词、记忆、模型与日志"></figure>

## 数据结构长什么样

### 构造结束时实例上有什么

`BaseAgent` 没有 `__slots__`、没有类型注解约束，字段就是 `__init__` 一行行写上去的属性。按写入顺序列全，一共十四项：

| 顺序 | 字段 | 来源 | 类型 | 备注 |
|---|---|---|---|---|
| 1 | `name` | 父类构造写入；子类紧接着重赋同值 | `str` | a01 详解过 |
| 2 | `role` | 同上 | `str` | 同上 |
| 3 | `join_time` | 父类构造，框架补 | `float` | 只写一次 |
| 4 | `id` | 父类构造，框架拼 | `str` | 只写一次 |
| 5 | `llm` | 入参 `llm` 原样 | `BaseLLM`（未校验） | 可为任意对象 |
| 6 | `actions` | 入参 `actions`，随后被追加与去重改写 | `list` | 见下一小节的共享问题 |
| 7 | `max_exec_steps` | 框架写死 `20` | `int` | 无入参可改 |
| 8 | `task_pool` | 框架现造空列表 | `list` | 每次 `assign` 追加一个任务 |
| 9 | `constraint` | 入参，默认取 `DEFAULT_PROMPT["constraint"]` | `str` | 原样存下 |
| 10 | `instruction` | 入参，默认取 `DEFAULT_PROMPT["agent_instruction"]` | `str` | 原样存下 |
| 11 | `reasoning_type` | 入参，默认 `"react"` | `str` | 拼错也不报错 |
| 12 | `prompt_gen` | 框架现造 `BasePromptGen` | 生成器对象 | 持有上面三个字符串的副本 |
| 13 | `logger` | 入参，默认是模块级单例 `DefaultLogger` | 日志器对象 | 默认全实例共享 |
| 14 | `short_term_memory` | 框架现造 `DictAgentSTMemory` | 记忆对象 | `agent_id=self.id` |

这张表能直接回答「构造完我能动什么」：入参六项在构造时落位，框架补的四项（`max_exec_steps`、`task_pool`、`prompt_gen`、`short_term_memory`）在构造时生成。注意第 12 项是一个只在构造里赋值一次的对象——`prompt_gen` 的三个构造参数是第 2、9、10 项的当前值，构造之后两边再无关联：改 `agent.constraint` 不会改提示词，改提示词生成器里的字段也不会反向同步。

### prompt_gen 拿到的是副本，不是引用

装配阶段写的是：

```python
self.prompt_gen = BasePromptGen(
    agent_role=self.role,
    constraint=self.constraint,
    instruction=self.instruction,
)
```

`BasePromptGen` 的构造把这三个值存进自己的同名字段。字符串在 Python 里是不可变对象，这一步没有任何别名关系可言：生成器持有的是「构造那一刻的三个字符串对象引用」，agent 之后把 `self.constraint` 改成新字符串，生成器里仍然是旧的。所以「构造后再调 setter 改约束」这条路在本页这套结构里走不通——要改提示行为，只能换一个新的 `prompt_gen`，或者直接改生成器对象自己的字段。

这也是 `ManagerAgent` 的做法：它先走完 `BaseAgent` 的装配、拿到一份 `BasePromptGen`，然后紧接着把 `self.prompt_gen` 整个换成 `ManagerPromptGen`。替换是整对象替换，不是改字段——旧生成器被丢弃，不参与任务。

### actions 这个列表的所有权

第 6 项是最值得单独看的一行。装配写的是 `self.actions = actions`，没有拷贝。于是「谁拥有这个列表」分两种情况：

- **调用方传了列表**：agent 的 `actions` 与调用方的变量指向同一个列表对象。随后 `__add_inner_actions__` 用 `+=` 往这个列表上追加内置动作，调用方的列表跟着变长——实测传一个只含自己单个动作的列表进去，构造返回后调用方那个列表已经多了两个内置动作，总长度从 1 变 3。最后 `list(set(...))` 生成一份新列表赋回 `self.actions`，到这一步 agent 与调用方的列表才脱钩。
- **调用方没传**：`actions` 是函数签名上的默认值 `[]`，这个列表对象在模块加载时就建好了，进程生命周期内唯一一份。`+=` 同样往它身上追加，只是「调用方」换成了函数对象本身，于是污染会留给下一次构造。

去重那一步 `self.actions = list(set(self.actions))` 做的是：把列表转成集合（按对象身份去重）、再转回列表。它顺带产生两个副作用。其一，顺序被打乱——集合迭代顺序不保证等于插入顺序，实测同一组动作两次构造，返回顺序不一样。其二，它只去掉「同一个对象出现两次」，去掉不了「两个不同对象、同一个动作名」。把同一个自己写的动作对象传两遍（`actions=[x, x]`），去重后只剩一份；把两个都叫 `Finish` 但不是同一个对象的动作传进去，两个都留。

### 谁在持有谁

把装配后的引用关系画清楚，只需要三句：agent 持有 `llm`、`actions`、`prompt_gen`、`short_term_memory`、`logger` 五个外部对象；`prompt_gen` 与 `short_term_memory` 是 agent 在构造里现造的，对外没有第二个持有者（除非调用方事后自己去够它的属性）；`actions` 里装的是调用方给的动作对象加三个全局的内置单例。换句话说，构造结束后能跨实例串扰的只有两个地方：共享的内置单例（无状态，串了也没事）和那个默认列表（有污染，串了就错）。

<figure class="wiki-viz" data-viz="agentlite-base-holdings" data-kind="graph-relate" data-title="agent 持有五个外部对象：两个入参、两个现造、一个模块级日志单例"></figure>

## 怎么实现的

### 第一步：先调父类，再重赋名字

```python
super().__init__(name=name, role=role)
self.name = name
self.role = role
```

父类构造负责写四个身份字段并做名字校验，然后子类把 `name` 与 `role` 再写一遍。重复赋值没有逻辑作用，唯一实际的意义是：这四行之后，实例有了名字和角色，后续装配才能用 `self.role` 去造提示词生成器、用 `self.id` 去造短期记忆。顺序不能换——提示词生成器要用 `self.role`，它必须在父类构造之后。

### 第二步：存入参，补写死项

接下来是一串裸赋值：`self.llm = llm`、`self.actions = actions`、`self.max_exec_steps = 20`、`self.task_pool = []`、`self.constraint = constraint`、`self.instruction = instruction`、`self.reasoning_type = reasoning_type`。

值得单独看的是 `max_exec_steps` 与 `task_pool`：前者是框架写死的 20，后者是本次构造现造的空列表。两者的区别在于污染面——局部现造的列表每次都新建，天然隔离；写死的魔法数没有入参可调，想改只能构造后手动改属性，改了也只影响这一个实例。

这一步不做任何校验，`actions` 传字符串也能存下，直到 `__add_inner_actions__` 里对它做 `+=` 时才可能因为字符串不能被追加而抛错。错误的发生位置与错误的原因完全不在一处。

### 第三步：现造提示词生成器

```python
self.prompt_gen = BasePromptGen(
    agent_role=self.role,
    constraint=self.constraint,
    instruction=self.instruction,
)
```

用的是刚存下的三个字段，所以生成器里的角色、约束、指令与 agent 上的完全一致——在这一刻。之后两者分家（见数据结构一节）。生成器类固定为 `BasePromptGen`，没有入参可换；`ManagerAgent` 在父类装配完之后整体替换这一个字段，替换的时机证明了这个字段在普通 agent 里其实就是个可换插槽，只是框架没有给构造参数层面的入口。

### 第四步：装记忆，允许事后替换

装配调用的是私有的 `__add_st_memory__`，它不带参数时现造一份 `DictAgentSTMemory(agent_id=self.id)`。这个方法本身带一个可选参数 `short_term_memory`：传了就用传进来的，不传就现造。但构造阶段只以无参形式调用它，自定义记忆进不来构造参数——只能在构造之后，调用这个（名字带双下划线却因为尾部也有双下划线而不被名称改写）的方法替换掉现造的那一份。

这个「事后替换」入口的存在，说明作者预留了换记忆实现的意图，只是没有把它接进构造签名。于是就有了先讲个场景里那个「传了 `short_term_memory=` 却被吞掉」的现象：参数名是对的，位置是错的。

### 第五步：按推理类型追加内置动作

`__add_inner_actions__` 是整页最长的一段逻辑，做的就一件事：看 `reasoning_type` 是哪个字符串，往 `self.actions` 后面追加对应的内置单例。四个合法取值对应四组追加：

| `reasoning_type` | 追加的内置动作 |
|---|---|
| `"react"` | `ThinkAct`、`FinishAct` |
| `"act"` | `FinishAct` |
| `"planact"` | `PlanAct`、`FinishAct` |
| `"planreact"` | `PlanAct`、`ThinkAct`、`FinishAct` |

注意追加的是 `agentlite/actions/__init__.py` 里建好的三个全局对象本身。每个 agent 的动作列表里装的都是同一批对象。它们无状态（调用只返回固定字符串），共享不会改变行为；危险的是承载它们的那个列表被复用。

### 第六步：非法推理类型只警告，而且警告是假的

推理类型不在四个合法值里时走 `else` 分支，里面写了两句 `Warning("...")`。这是一个把例外类当函数调用的写法——`Warning` 是异常类，构造一个异常对象然后丢弃，不会往标准错误输出打任何东西，也不会进 `warnings` 体系。实测用 `warnings.catch_warnings` 捕获非法构造的输出，捕获条数是 0。

分支里还调了一次 `__check_action__(FinishAct.action_name)` 检查结束动作在不在。这个检查的结果只被传给了第二句假的 `Warning`，没有赋值、没有分支、没有抛错。所以哪怕动作空间里根本没有 `Finish`，构造照样成功，agent 会一直跑到 20 步上限然后返回兜底话术，表现为「答不出话」而不是「配置错了」。合法性检查被写成了一个没有出口的死代码。

### 第七步：去重收口，列表换手

四条追加路径最后都执行同一行：`self.actions = list(set(self.actions))`。语义是按对象身份去重并生成新列表。执行完这一行，agent 拥有一份自己独占的列表，调用方传进来的那个列表停留在「已被追加过内置动作、但尚未去重」的状态。此后往调用方列表里加动作不再影响 agent，反之亦然。

但注意污染发生在去重之前：`+=` 直接改的是入参列表（或函数默认列表）本身。去重生成的新列表只隔离了当前实例，改不掉源头那份列表上已经被写进去的内容。下一次构造如果还用同一份默认列表，就会把上次追加的东西再追加一遍——这就是场景里「第二代继承了第一代的 Think」的来源。进程越久，默认列表里的残留越多。

### 第八步：`**kwargs` 在哪儿收口

签名是 `(name, role, llm, actions=[], constraint=..., instruction=..., reasoning_type="react", logger=DefaultLogger, **kwargs)`。多出来的关键字全部落进 `kwargs`，函数体从头到尾没有读过它——构造完即销毁。也就是说，七个具名参数之外的一切配置（哪怕写的是真实成员名，比如 `short_term_memory`）都会被无声丢弃。这是 «不校验» 之外更彻底的一层：不是校验放宽，而是通道不存在。

`ManagerAgent` 也沿用了同样的 `**kwargs` 尾巴，并同样不读它。它比 `BaseAgent` 多两个装配动作——存 `team` 列表、用 `ManagerPromptGen` 替换提示词生成器——但这两个也不走 `kwargs`，一个是具名参数 `TeamAgents`，一个是写死在函数体里的替换。想给经理传额外配置，同样会石沉大海。

### 小结：装配维持的三条不变式

1. **构造返回时依赖齐备**：提示词生成器、短期记忆、动作列表（带内置动作）全部就位，对象可直接调用。
2. **框架现造的两个对象与 agent 一一对应**：`prompt_gen` 与 `short_term_memory` 在构造时新建、不与别的实例共享；后续替换只能靠事后调用装配方法或直写属性。
3. **入参依赖只存不校**：`llm` 与 `logger` 传什么存什么，可用性留到运行时才验证；未具名参数进 `kwargs` 后消失。

三条里第一条靠顺序保证，第二条靠「现造」保证，第三条是「什么都不做」的直接后果——本页大部分坑都出在第三条和动作列表的共享上。

<figure class="wiki-viz" data-viz="agentlite-base-init-steps" data-kind="step-machine" data-title="__init__ 的装配推进：父类构造之后，提示词生成器与记忆在前，内置动作追加在最后"></figure>

## 一次操作里数据怎么变

### 一次 react 构造的完整轨迹

假设调用方写 `BaseAgent(name="Weather", role="查天气", llm=我的模型, actions=[我的搜索动作], reasoning_type="react")`，其余走默认：

| 步 | 动作 | 实例上多了什么 | `actions` 指向 | 这一刻的动作名清单 |
|---|---|---|---|---|
| 0 | 起点：类已导入，签名默认已建 | 无实例 | 函数默认列表（空） | — |
| 1 | `super().__init__` 写身份四字段 | `name`/`role`/`join_time`/`id` | 未赋值 | — |
| 2 | 重赋 `name`/`role`（同值） | 同上 | 未赋值 | — |
| 3 | 存 `llm`、`actions`（别名） | `llm`、入参列表的引用 | 调用方列表 | `[搜索]` |
| 4 | 写 `max_exec_steps=20`、`task_pool=[]` | 两项框架补 | 同左 | `[搜索]` |
| 5 | 存 `constraint`/`instruction`/`reasoning_type` | 三项入参效果 | 同左 | `[搜索]` |
| 6 | 现造 `BasePromptGen` | `prompt_gen` | 同左 | `[搜索]` |
| 7 | 存 `logger`（默认单例） | `logger` | 同左 | `[搜索]` |
| 8 | `__add_st_memory__` 现造记忆 | `short_term_memory` | 同左 | `[搜索]` |
| 9 | `__add_inner_actions__` 按 `react` 追加 | 列表被原地加长两个 | **仍是调用方的列表** | `[搜索, Think, Finish]` |
| 10 | `list(set(...))` 去重换手 | — | 一份**新建**列表 | `[搜索, Think, Finish]`（顺序不定） |

第 9 步与第 10 步是全页最要紧的一对。第 9 步里 `+=` 改的是调用方的列表本身，所以构造一返回，调用方手里那个列表就已经多了 Think 与 Finish——如果你之后把这个列表再传给第二个 agent，第二个 agent 一上来就带着这两个动作（好在去重能按住同对象重复）。第 10 步之后两个列表脱钩，但第 9 步的修改已经落盘，收不回来。若这次省略了 `actions` 参数，第 9 步改的就不是调用方列表，而是函数默认列表本身，于是污染会直接传给进程里下一个省略该参数的构造。

### 同进程第二次构造：默认列表怎么串

| 构造 | 传入 `reasoning_type` | 传 `actions` 吗 | 实际拿到的动作清单 | 与意图的差 |
|---|---|---|---|---|
| 第一次 | `"react"` | 否 | `[Think, Finish]` | 符合意图 |
| 第二次 | `"act"` | 否 | `[Think, Finish]` | **多了不应有的 Think** |
| 第三次 | 任意非法值 | 否 | `[Think, Finish]` | **非但没空，还带 Think** |

机制在上文第 9 步那里：第一次构造把 `ThinkAct`、`FinishAct` 追加进默认列表，去重后 agent 拿到的是新列表，但默认列表里那两个对象留了下来。第二次构造的 `self.actions` 一开始就指向这同一份已经被污染的列表，追加 `FinishAct` 后列表是 `[Think, Finish, Finish]`，去重按对象身份去掉一个重复的 `FinishAct`，剩 `[Think, Finish]`。第三次构造推理类型非法、什么都不追加，默认列表原样传给它。而第四次之后，默认列表上 `[Think, Finish, Finish]` 里多出来的那个 `Finish` 也已被去重时脱钩留在列表上了吗——实测三次构造后默认列表是 `[Think, Finish, Finish]`，污染会累积。

### 显式传列表时的另一面

显式传列表能免疫上面这条污染链（源头换成了调用方自己的列表，不再是进程唯一的默认），但代价是调用方的列表会在构造时被原地追加：

| 时点 | 调用方列表内容 | agent 的 `actions` |
|---|---|---|
| 构造前 | `[搜索]` | （未建） |
| 第 9 步追加中 | `[搜索, Think, Finish]` | 仍与左同指一物 |
| 第 10 步去重后 | `[搜索, Think, Finish]`（不再变化） | 新列表，内容相同 |

也就是说，每次用同一个列表变量构造新 agent，调用方列表都会再被追加一遍内置动作；若再传它给下一个 agent，去重能挡住同对象的重复，顺序则每代都重新打乱一次。想真正隔离，每次构造就得传一份新的列表字面量——框架没提供这个帮助，签名默认值恰恰在把人往反方向推（省略参数就共享）。

### 事后替换依赖：两个正经入口

装配留了两个「构造之后还能换」的口子，值得记清：

- `agent.__add_st_memory__(我的记忆)` 把 `short_term_memory` 换掉。方法名尾部同为双下划线，所以不发生名称改写，可以从类外直接调。替换之后，`assign`、`get_action_chain`、`add_act_obs` 走的都是新记忆，原来那份里的任务记录不会迁移。
- 直写 `agent.prompt_gen = 我的生成器`。`ManagerAgent` 正是用这招把 `BasePromptGen` 换成 `ManagerPromptGen` 的。替换发生在构造尾声，下一次 `__next_act__` 取到的就是新生成器。

这两个入口都绕开了构造参数层：`short_term_memory=` 在构造里只会落进被丢弃的 `kwargs`。知道区别在哪，调试「我的记忆类为什么没被调用」就不会再绕远路。

## 关键取舍

### 取舍一：依赖走构造参数注入，不走服务定位器

`llm` 与 `logger` 都是构造参数，实例的其余依赖现造。这意味着换模型或换日志落点只需在建对象时换参数，主循环代码一行不改——`llm_layer` 只调 `self.llm.run(prompt)`，日志钩子只认 `self.logger` 的方法名，接口的稳定性换来了替换的廉价。

代价是注入点只有两个。提示词生成器与短期记忆没有构造参数入口，子类（哪怕是框架自己的 `ManagerAgent`）要替换它们都得在构造之后再动一次属性——`ManagerAgent` 先拿到 `BasePromptGen` 再整体丢弃，就是这笔成本的活例：先建一个用不上的对象，再换掉。走服务定位器（全局注册表按名取依赖）能让替换点统一，但代价是「这个 agent 实际在用哪份依赖」要运行时去查表，还容易出现两个 agent 互相覆盖注册的串扰。**用「两处显式注入、其余现造」换「替换点少而明确」**，这是这个小框架的现实选择；它的副作用是第三条不变式里那些「参数对、位置错」的静默失效。

### 取舍二：框架默认补全依赖，不额外加一层工厂

提示词生成器与短期记忆由构造函数自己现造，调用方拿到的默认界面就是「传七个参数、拿到一个能跑的 agent」。没有工厂类、没有构建器、没有配置对象。若改成工厂模式（`make_agent(name=..., llm=..., memory=...)`），替换点会变多、校验可以前置、默认列表的问题也可以在工厂里用拷贝解决。

代价是工厂的那层间接性：间接一层就多一层文档要维护、多一处「参数在工厂语义里叫什么」要对齐。**用「构造即装配」换「少一层抽象」**，在 1815 行的研究框架里是合理的；但也把「现造对象的替换要等构造完」这个别扭时刻留给了使用者。

### 取舍三：`actions` 默认值为可变列表，装配时原地追加

用 `actions: List[BaseAction] = []` 图的是签名简洁，`__add_inner_actions__` 里 `self.actions += [...]` 图的是追加直观。代价已经实测过：默认列表成为进程级共享状态，第二代实例继承第一代的内置动作，非法推理类型还能继承到本不该有的 `Think`；显式传入的列表也会被原地改长，调用方会看到自己的列表悄悄变了内容。

换成 `actions=None` 然后在函数体里 `self.actions = list(actions or [])` 会怎样：每次构造都拿一份自己的列表，污染链断掉，调用方列表也不被动。代价仅是签名上多一个判空分支。**图省事的默认值，换来了一个进程内才会显形的多代污染 bug**——它平时的表现（单实例、显式传列表）全是正常的，只有「同进程多次省略参数构造」才暴露，这类 bug 最难被示例覆盖到，因为示例往往一次进程只建一两个 agent。用 `None` 哨兵的写法在这个位置几乎无代价，是标准修法。

### 取舍四：推理类型拼错只 `Warning()` 一下，不硬失败

用字符串常量表示推理类型，四个合法值靠约定。对拼错的容忍策略是：构造两个异常对象然后丢弃，什么都不发生。好处是配置写错字不会立刻崩程序，坏处是错误被推迟到运行阶段、表现为莫名其妙的「跑满 20 步然后回兜底话术」，而这两句假警告留下的唯一痕迹就是源码里那两行没被执行的构造。

换成直接抛 `ValueError` 会怎样：拼错立刻在构造处炸，报错信息能点名错值。代价是「将来新增推理类型」时老代码会先于新逻辑报错（但新增取值本来就要改这段分支）。**用「静默放行」换「不打断构造」**，在策略模式这类「错值意味着分支走错」的地方通常是亏的——检查代码明明写了一半（连 `__check_action__` 都调了），却没把结果用上，等于花了检查的成本、没拿到检查的收益。

## 边界与常见误解

**误解一：以为构造参数 `short_term_memory` 能注入自定义记忆。** 实际该参数不存在于签名里，传了只会落进 `**kwargs` 被丢弃，框架仍装配 `DictAgentSTMemory`。正确替换点是构造之后的 `agent.__add_st_memory__(我的记忆)`。实测：`BaseAgent(..., short_term_memory=自定义对象)` 构造成功，实例的记忆类型仍是默认实现，与传入对象无关。

**误解二：以为 `actions` 的默认空列表每次构造都是新的。** 实际 Python 函数默认值只在定义时建一次。实测同一进程里先建 `reasoning_type="react"`、再建 `"act"`，第二个 agent 的动作清单带 `Think`；默认列表在三次构造后已累积成三个元素。显式传列表同样会被原地追加，调用方列表在构造后变长。

**误解三：以为 `list(set(actions))` 会按动作名去重。** 实际集合按对象身份（哈希）去重。两个不同的对象只要动作名相同都会留下，之后 `forward` 会把它们都调用一次、结果以最后一个为准。实测：塞两个名字都是 `Finish` 的不同动作对象，`forward` 两个都执行，`task.answer` 存第二个的观察。同一个对象传两遍则只留一个。

**误解四：以为 `reasoning_type` 拼错会抛错或至少打警告。** 实际非法值走 `else` 分支，两句 `Warning("...")` 只是构造了异常对象就丢弃，既不输出也不进警告系统；紧跟的结束动作存在性检查结果也没有被使用。实测用警告捕获跑非法推理类型构造，捕获条数为 0，动作空间则保持传入内容原样（或继承污染后的默认）。

**误解五：以为不传 `logger` 让每个 agent 各有一份默认日志器。** 实际默认值 `DefaultLogger` 是 `agentlite/logging/__init__.py` 在模块导入时建好的单个 `AgentLogger` 实例，签名在定义时把它定格为默认值——所有走默认路径的 agent 共享同一个日志器对象，在其中一个上面打开调试开关，另一个也会跟着输出调试日志。

**误解六：以为 `max_exec_steps` 能通过构造参数改。** 实际它在函数体里写死为 20，且不在签名里；传 `max_exec_steps=` 只会进被丢弃的 `kwargs`。想改步数只能构造后直写属性 `agent.max_exec_steps = 5`，实测直写有效，因为主循环每轮都读这个属性。

**误解七：以为改了 `agent.constraint`，提示词就跟着变。** 实际 `prompt_gen` 在装配时从 agent 读了三个字符串存进自己体内，两边再无关联。构造后改为新字符串，生成器仍按旧值拼装。要改提示行为，得换生成器或直接改生成器对象的字段。

**误解八：以为 `llm` 传错会在构造时被拦。** 实际构造只存不用，传 `None` 也成功。错误到首次 `llm_layer` 调用才以 `AttributeError` 爆炸，与构造相隔一整步，调试时容易误以为是推理阶段的问题。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `agentlite/agents/BaseAgent.py` | `BaseAgent` | 全页主角：`__init__` 的装配顺序与默认参数 |
| `agentlite/agents/BaseAgent.py` | `__add_st_memory__` | 现造短期记忆；可构造后传入自定义实现 |
| `agentlite/agents/BaseAgent.py` | `__add_inner_actions__` | 按推理类型追加内置动作并去重 |
| `agentlite/agents/ABCAgent.py` | `ABCAgent` | 父类构造：身份四字段在装配开始处写好 |
| `agentlite/agent_prompts/BasePrompt.py` | `BasePromptGen` | 装配时现造的提示词生成器类型 |
| `agentlite/memory/AgentSTMemory.py` | `DictAgentSTMemory` | 默认短期记忆实现，装配时用 `agent_id` 现造 |
| `agentlite/memory/AgentSTMemory.py` | `AgentSTMemory` | 短期记忆的抽象基类，自定义实现要继承它 |
| `agentlite/actions/__init__.py` | `ThinkAct` | 框架内置思考动作单例，追加来源 |
| `agentlite/actions/__init__.py` | `PlanAct` | 框架内置规划动作单例，追加来源 |
| `agentlite/actions/__init__.py` | `FinishAct` | 框架内置结束动作单例，追加来源 |
| `agentlite/logging/__init__.py` | `DefaultLogger` | 模块级日志器单例，构造默认值的来源 |

## 参考

- [AgentLite 官方仓库](https://github.com/SalesforceAIResearch/AgentLite)：本文所有符号的出处，`agentlite/agents/BaseAgent.py` 的 `__init__` 与两个装配方法是页面主线。
- [Python 文档：函数定义与默认参数](https://docs.python.org/3/reference/compound_stmts.html#function-definitions)：默认值在函数定义时求值一次并存活整个进程，是本文「默认列表跨实例污染」的依据。
- [Python 文档：warnings 模块与异常类](https://docs.python.org/3/library/exceptions.html)：异常类与警告函数的区分，说明 `Warning("...")` 为何既不输出也不抛错。
- [Python 文档：集合的哈希与去重](https://docs.python.org/3/library/stdtypes.html#set)：`set` 按对象哈希去重、迭代顺序不保证插入顺序，是本文「去重只按身份」的依据。

## 与主核 / AI 的关系

主核的依赖装配是显式的：一个上下文里注册什么、用什么工厂创建什么，都有类型与生命周期约束，替换实现要过同一层接口。`BaseAgent` 的装配则是一份顺序写死的清单——参数存下、生成器现造、记忆现造、内置动作追加，去重收口。能替换的点只有 llm 与日志器走构造参数，生成器与记忆要等构造完再直写属性。

三条可以带走的工程启示：

1. **装配函数的顺序就是依赖图。** 先身份、再参数、后拼内置动作，这个顺序决定了谁能引用谁：提示词生成器能读到角色，记忆能读到身份，内置动作拼在最后。倒序任意一步都会拿到未赋值属性。
2. **函数默认值是共享状态，要当字段建模。** 默认列表与默认单例不是「无副作用的占位」，它们是进程级对象。用前面两个「不做校验」的开关兜底时，这类共享最容易被漏掉。
3. **「检查了但不用结果」是最贵的假安全。** 结束动作存在性写了一半就停，比完全不写更误导人——读代码的人会以为系统保证了某个不变式。检查的每个结果，要么变成异常，要么变成可观测的分支后果。
