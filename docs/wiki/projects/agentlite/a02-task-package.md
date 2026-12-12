---
project: agentlite
feature: task-package
title: TaskPackage 的字段契约与默认值陷阱
page_type: feature
schema_version: 2
refs:
  - path: agentlite/commons/TaskPackage.py
    symbols: [TaskPackage]
  - path: agentlite/memory/AgentSTMemory.py
    symbols: [DictAgentSTMemory, add_new_task, get_action_chain, add_act_obs]
  - path: agentlite/agents/BaseAgent.py
    symbols: [BaseAgent, execute, respond, forward]
  - path: agentlite/agents/ManagerAgent.py
    symbols: [create_TP]
  - path: agentlite/agent_prompts/prompt_utils.py
    symbols: [task_chain_format]
  - path: agentlite/logging/terminal_logger.py
    symbols: [AgentLogger, receive_task, end_execute]
---

# TaskPackage 的字段契约与默认值陷阱

## 先讲个场景

你在 agentlite 里写了第一个多 agent 的例子，跑通了。然后你注意到日志里那一行：

```
====search_manager starts execution on TaskPackage 6f6bffdd-1ba8-4f7c-b326-8f409865fef0====
```

`6f6bffdd-...` 是个 uuid，看起来很像「每个任务一个的编号」。于是你顺手做了件很自然的事：想知道是谁派的活，就把创建者传进去。仓库里的示例就是这么写的——

```python
test_task_pack = TaskPackage(instruction=test_task, task_creator="User")
```

不报错，跑得通。可你如果在 `.receive_task` 的钩子里把 `task.creator` 打印出来，会看到**空串**。传了 `"User"`，拿到 `''`。换 `task_executor="Worker"` 也一样。两个关键字像掉进了黑洞。

第二个问题更隐蔽。你想让同一个 agent 连续处理两个任务，于是写了两个 `TaskPackage`，依次交给它。第一次问「Salesforce 是做什么的」，第二次问「Microsoft 是做什么的」。第二次的回答很正常，但如果你在第二次执行中途去翻它的短期记忆，会发现**第一个任务不见了**：整张记忆表只剩一把钥匙，链上只有第二轮的动作。两个任务包明明是两个独立的 Python 对象，`instruction` 也确实不一样，可它们在记忆里挤进了同一个格子里。

第三个问题要等到你读 `str(task)` 的输出才会撞上。任务结束后你打印任务包，看到 `Task Completion:completed`，很好；然后你想知道这个任务多紧急、什么时候创建的——`priority` 和 `timestamp` 不在 `__str__` 里。可字段明明是存在的。你打印 `task.timestamp`，得到一个 `1797085158.0199149` 这样的小数，**不是字符串**，尽管它的类型注解白纸黑字写着 `str`。而且这个数字与你启动程序的时间几乎一样，与你构造任务包的时间毫无关系。

三个现象指向同一处：`agentlite/commons/TaskPackage.py`，全文 18 行：三行导入、一个 `class TaskPackage(BaseModel)` 加八行字段声明、一个 `__str__`。它定义了八个字段，其中七个带默认值。这三个坑全部来自**默认值是怎么算出来的**，以及与 pydantic 的默认行为之间的错位：`str(uuid.uuid4())` 被写在类体里，于是它只在**模块被 import 的那一刻**执行一次，此后所有实例共用同一个字符串；`time.time()` 同理，返回的是 import 时刻的浮点数，而且这个默认值连类型校验都绕过了；`task_creator`/`task_executor` 两个关键字不属于任何字段，被 pydantic 的 `extra="ignore"` 默认策略静默丢弃。

这一页要讲清的就是这八个字段的契约：哪些必须传、哪些框架补、补出来的值到底是「每个实例一份」还是「全进程一份」，以及为什么这份十八行的模型能让经理委派出去的每个子任务都带同一个 `task_id`。a01 已经讲过 `ABCAgent` 的身份与 id，那里只用记住一句：id 想写进任务包，但没写进去。这一页讲任务包自己的故事。

## 一句话职责

`TaskPackage` 用 pydantic 声明了八个字段，只把 `instruction` 设为必填，其余七个给出默认值，从而让调用方可以用一行 `TaskPackage(instruction="...")` 造出一个「状态为 active、答案为空、优先级 5」的任务，交给 agent 的 `__call__` 走完 assign→execute→respond 三步；它不校验状态机、不生成唯一 id、也不拦截拼错的关键字。

## 机制是什么

### 它解决什么

三个具体问题，每个都能指到一行字段声明：

1. **让「一个任务」成为可以在函数之间传的一个值。** 在这套框架里，任务不是一篇文章、也不是一个元组，而是一个有名字的对象：`BaseAgent.__call__(self, task: TaskPackage)` 收它，`assign` 把它塞进短期记忆，`execute` 每轮读它的 `completion` 决定要不要继续，`respond` 读它的 `answer` 决定回什么话。整条主循环的**唯一输入**就是这一个对象，状态也全部挂在它身上——这是它叫「任务包」而不是「任务字符串」的原因。
2. **给七个字段一套「不传也能跑」的初值。** 全仓（含 `example/`、`benchmark/`、`app/`）按 AST 数下来共 **62 处**构造，其中 **59 处只传 `instruction` 一个关键字**，另外 3 处多传了关键字但名字都是错的；没有一处传对过。这套默认值让「我只关心任务文本」成为最低成本的用法，同时预留了 `creator`/`executor`/`priority`/`timestamp`/`task_id` 五个位置，等需要区分的时候再填。
3. **把「任务的进行状态」编码成一个可写的字段而不是返回值。** `completion` 不是从执行函数返回的，而是**被别人写进对象里的**：`forward` 里一旦命中 `Finish` 动作，就把 `task.completion = "completed"` 与 `task.answer = observation` 一起写回。于是 `execute` 的 `while task.completion == "active"` 能在下一轮检查时看到状态变化并退出，`respond` 也能凭同一个字段决定回答案还是回兜底话术。状态是数据的一部分，不是控制流的一部分。

### 它不解决什么

四条边界，都是读这十八行时最容易高估的地方：

- **不保证 `task_id` 唯一。** `task_id: str = str(uuid.uuid4())` 写在类体里，Python 在**定义类的时候**就把这个表达式求值了，得到的字符串成为这个字段的默认值。此后无论你造多少个实例，除非显式传 `task_id=`，拿到的都是**同一个字符串**。实测连续构造 1000 个 `TaskPackage`，`task_id` 的不同取值数是 **1**；`a.task_id is b.task_id` 返回 `True`——两个实例指向同一个 str 对象。
- **不校验默认值。** pydantic 默认 `validate_default=False`，即「你显式传进来的值要过校验，默认值不校验」。所以 `timestamp` 尽管注解是 `str`，实际存的是一个 `float`。这个错位可以被观测到：显式传 `TaskPackage(instruction="x", timestamp=123.4)` 会抛 `ValidationError`（`Input should be a valid string`），而不传却能拿到一个 float。
- **不拦拼错的关键字。** pydantic 的 `extra` 默认是 `ignore`，多出来的关键字被静默丢掉。`task_creator` 与 `task_executor` 都不匹配任何字段名（真实字段是 `creator` 与 `executor`），于是两个值一起消失，字段保持默认空串。**这不是异常被吞了，是压根没进模型。** 证据是 `model_fields_set`：传了这两个关键字的实例，它的已设字段集合仍然只有 `{'instruction'}`。
- **不校验状态取值。** `completion` 是普通 `str`，没有 `Literal`、没有枚举。`TaskPackage(instruction="x", completion="Completed")` 完全合法，但 `execute` 的循环条件是 `== "active"`（区分大小写），所以这个任务一进 `execute` 就**不执行任何一轮**，直接跳到 `respond`，而 `respond` 判断的是 `in ["completed"]`，于是返回兜底话术。一个大小写之差，整个任务被跳过且没有任何报错。

### 上下游是谁

- **上游一**：示例、benchmark、`app/`。AST 扫出 62 处构造，59 处只传 `instruction`；另 3 处多写了一个关键字：`example/simple_manager.py` 与 `example/SearchManager.py` 里的 `task_creator="User"`，以及经理内部委派时的 `task_creator=self.id, task_executor=executor`。**这三处写的都是不存在的字段名**，所以全部无效——连 README 级别的示例都在示范一个不生效的写法。
- **上游二**：`ManagerAgent.create_TP(task_ins, executor)`。它把成员名当 `executor` 入参传进来，然后构造 `TaskPackage(instruction=task_ins, task_creator=self.id, task_executor=executor)`。它的**意图**是把「谁派的」和「派给谁」写进包，实际效果是这两条信息都没落地，包上只多了任务文本。
- **下游一**：`DictAgentSTMemory`。`add_new_task` 用 `task.task_id` 当外层字典的键，`get_action_chain` 与 `add_act_obs` 也用同一个键取值。这是 `task_id` 在整仓里**唯一真正生效**的用法，也正因为默认值不唯一，它是本页最要紧的一条下游影响。
- **下游二**：日志与 prompt。`terminal_logger` 的 `receive_task` 打 `task.task_id` 与 `task.instruction`，`end_execute` 打 `task.completion` 与 `task.answer`；`prompt_utils.task_chain_format` 把 `task.instruction` 拼进 prompt 的第一行；`__str__` 则被 benchmark 的评测脚本直接 `print` 进结果文件。
- **下游三**：`priority` 与 `timestamp` **没有任何读者**。全包 grep 下来，这两个字段只在声明处出现过。它们是被设计预留但从未接线的两个字段——理解这一点很重要，否则会误以为「优先级 5」在调度里起了作用。

<figure class="wiki-viz" data-viz="agentlite-tp-fields" data-kind="struct-layout" data-title="TaskPackage 八个字段：一个必填、七个默认，其中两个默认值不是字面量"></figure>

## 数据结构长什么样

### 八个字段的声明顺序

`TaskPackage` 继承 `pydantic.BaseModel`，没有 `__slots__`、没有 `model_config`、没有 `Field(...)` 包装——全部是裸注解加字面量默认值，只有两行例外。声明顺序按源码原样列出：

| 顺序 | 字段 | 注解 | 默认值写法 | 是否必填 | 实际存进去的类型 |
|---|---|---|---|---|---|
| 1 | `instruction` | `str` | 无 | **是** | `str` |
| 2 | `completion` | `str` | `"active"` | 否 | `str` |
| 3 | `creator` | `str` | `""` | 否 | `str` |
| 4 | `timestamp` | `str` | `time.time()` | 否 | **`float`**（未校验） |
| 5 | `answer` | `str` | `""` | 否 | `str` |
| 6 | `executor` | `str` | `""` | 否 | `str` |
| 7 | `priority` | `int` | `5` | 否 | `int` |
| 8 | `task_id` | `str` | `str(uuid.uuid4())` | 否 | `str`（但全进程同一个值） |

这张表能直接回答「我要传什么」：**只有 `instruction` 是硬要求**。其余七个都有默认值，模型能建出来。注意第 4 行的错位：注解写 `str`，实存 `float`，而这不是笔误造成的运行时意外——它是「默认值不校验」这条规则的直接后果，稳定可复现。

### 默认值栏里有两行不是字面量

其余六行的默认值都是常量字面量：`"active"`、`""`、`5`。它们被写进类体，之后永远是那几个值，谁读都一样。

第 4 行与第 8 行不同：它们写的是**表达式**，不是值。Python 执行 `class TaskPackage(BaseModel):` 这条语句时，会把类体当一段代码跑一遍，其中 `timestamp: str = time.time()` 这一行会**真的调用一次 `time.time()`**，`task_id: str = str(uuid.uuid4())` 会**真的生成一个 uuid 并转成字符串**。求值结果被存进 `__annotations__` 之外的类属性里，成为「默认值」这个静态数据。

于是语义从「每次构造都取一次时间 / 生成一个 id」变成了「**类定义时取一次，此后所有实例共用**」。实测：在进程启动后记下 `t_start`，import `agentlite.commons` 之后记下 `t_after_import`，则 `TaskPackage.model_fields["timestamp"].default` 正好落在这两个时刻之间；此后再等 50 毫秒构造新实例，`timestamp` 仍是那个数，一字不差。1000 个实例给出 1 个不同的 `timestamp`。

这是本页最核心的一句：**默认值不是「构造时的值」，是「import 时的值」**。想让它每实例一份，唯一写法是 `Field(default_factory=...)`，而这份代码没有用 `Field`。

### 注解写 str、值却是 float 的那一行

`timestamp` 是本页唯一一个「声明与实际不一致」的字段，值得单独看清它的三层表现：

| 观测方式 | 看到什么 | 为什么 |
|---|---|---|
| `TaskPackage(instruction="x").timestamp` | `1797085158.0199149`，类型 `float` | 默认值不校验，原样塞进去 |
| `model_dump()` | 该字段是 `float`，且序列化时会发 warning | pydantic 拿注解 `str` 去序列化一个 float，报 `PydanticSerializationUnexpectedValue` |
| 显式传 `timestamp=123.4` | 抛 `ValidationError`，`Input should be a valid string` | 显式传入的值要过校验 |

三条合起来说明一件事：**这个字段的类型契约只在「你主动传值」的路径上成立**。默认值路径绕过了校验器，所以类型可以背离注解。如果哪天有人写 `task.timestamp[:4]` 想截年份，默认实例上会收到 `TypeError: 'float' object is not subscriptable`——而他会先怀疑自己看错了注解。

顺带记一个容易误判的对比：同样传 `priority="7"`（字符串）能成功，会被 pydantic 转成 `int 7`（因为 `int` 有从字符串解析的宽松转换）；而 `priority=9.6` 会失败（`int` 不接受带小数的 float）。所以「pydantic 会宽松转换」这句话对 `int` 成立、对 `str` 不成立，`str` 字段只接受真正的字符串。

### 谁在读这些字段

八个字段被读取的地方不多，但语义各不相同，混起来就会误判哪个字段是「活」的：

| 读取点 | 读哪个字段 | 用途 | 实际效果 |
|---|---|---|---|
| `DictAgentSTMemory.add_new_task` | `task_id` | 外层字典的键 | **唯一起作用的身份用途**，也是撞车现场 |
| `DictAgentSTMemory.get_action_chain` | `task_id` | 取动作链 | 键相同则取到别人的链 |
| `DictAgentSTMemory.add_act_obs` | `task_id` | 追加动作与观察 | 键不存在则 `KeyError` |
| `BaseAgent.execute` | `completion` | 循环条件 `== "active"` | 状态唯一真正的开关 |
| `BaseAgent.respond` | `completion`、`answer` | 回答案还是回兜底 | 只有 `"completed"` 才回 `answer` |
| `BaseAgent.forward` | 写 `answer`、`completion` | 命中 Finish 时落完成态 | 完成态由动作执行者写 |
| `prompt_utils.task_chain_format` | `instruction` | 拼成 `Task:{...}` 首行 | prompt 里的任务描述 |
| `terminal_logger` | `task_id`、`instruction`、`completion`、`answer` | 四段日志 | 只影响可读性 |
| `ManagerAgent.create_TP` | 写（失败）`creator`、`executor` | 意图标创建者与执行者 | 被 pydantic 忽略，仍是空串 |
| 无 | `priority`、`timestamp` | — | **全仓零读者** |

最后一行值得记住：`priority` 与 `timestamp` 的默认值设计得挺讲究（`5` 与说话时刻），但没人读，所以「优先级」和「创建时间」这两个概念在这套框架里目前只是字段占位。这也是为什么它们的默认值 bug 一直没被发现——没有消费者就不会暴露。

<figure class="wiki-viz" data-viz="agentlite-tp-defaults" data-kind="state-diff" data-title="默认值在类定义时求值一次：两个不同 instruction 的任务包共用同一个 task_id 与 timestamp"></figure>

## 怎么实现的

### 第一步：类体在 import 那一刻就执行完了

Python 的类体是一段普通代码，`class TaskPackage(BaseModel):` 这一条语句执行时，缩进块里的每一行都会跑一次。绑定到名字上的东西有两种命运：

```python
completion: str = "active"          # 值：常量，永不重算
timestamp: str = time.time()        # 表达式：此刻求值，结果当常量
task_id: str = str(uuid.uuid4())    # 表达式：此刻求值，结果当常量
```

三行在「求值时机」上是同一件事：都在类定义时算一次。区别只在求值结果的形态——`"active"` 每次看都一样，`time.time()` 与 `uuid4()` 则把「那一刻」固化进了类属性。

用一个最小复现可以把这条规律单独验证：给一个自增计数器包一层函数，把它写在普通类的类体里当默认值；构造两个实例后打印计数器，它等于 **1** 而不是 2。这条规律与 pydantic 无关，是 Python 的类体语义。

### 第二步：pydantic 只校验传进来的值

pydantic v2 的默认策略是 `validate_default=False`：字段有默认值时，校验器**不跑**。所以 `timestamp` 的 `str` 校验只对显式入参生效。

也有对比项可以确认 pydantic 并非什么都不管：如果默认值写成可变容器（`items: list = []`），pydantic v2 会**逐实例深拷贝**那份默认值，两个实例的 `items` 不是同一个对象——这条经典陷阱在 pydantic 模型里是被挡住的。但它挡不住「求值一次」这一种：`str` 是不可变的，深拷贝一个字符串等于拷贝引用，`a.task_id is b.task_id` 依然是 `True`。

换句话说，**这套代码撞上的不是「可变默认值」那个老陷阱，而是它的孪生形态：默认值被算成了一个常量**。要修只能改成 `Field(default_factory=lambda: str(uuid.uuid4()))`，让「生成」发生在每次构造里，而不是类定义里。

### 第三步：str(uuid.uuid4()) 是一个常量

`uuid.uuid4()` 本身确实是随机的——每次调用都给新值。问题在于它被调用了几次：一次。`str()` 只是把这个唯一的值转成字符串。所以类上存的不是「生成 id 的方法」，而是「某一个 id」。

实测：连续构造 1000 个 `TaskPackage`，收集 `task_id` 去重，得到 **1** 个值；同时 `timestamp` 的不同取值数也是 **1**。改造成 `default_factory` 之后，同样两次构造就得到 2 个不同 `task_id`——这说明修复点确实在「求值时机」，不在 uuid 本身。

顺带一个容易走的歪路：`timestamp` 就算换成 `default_factory=lambda: str(time.time())`，也不保证每实例不同。实测连续两次构造得到的字符串完全相同，因为本机 `time.time()` 的分辨率远粗于构造间隔（与 a01 里 id 撞车是同一个原因）；等 20 毫秒再构造才变。所以「时间戳当唯一键」这个想法在这里从一开始就不成立。

### 第四步：这个常量被拿去当记忆字典的键

`DictAgentSTMemory` 的结构是两级字典：外层键是任务 id，内层存两样东西——任务包本身与动作链列表。

```python
self.memory[task.task_id] = {MEMORY_TASK_KEY: task, MEMORY_ACT_OBS_KEY: []}
```

`add_new_task`、`get_action_chain`、`add_act_obs` 三个方法全部用 `task.task_id` 索引。这本来是最合理的设计：一个 agent 的短期记忆里可能同时挂着多个任务，靠任务 id 分开。

但当所有任务包的 `task_id` 是同一个常量时，两级字典退化成一级——**外层永远只有一把钥匙**。第一次 `add_new_task` 建格子，第二次 `add_new_task` 用同一个键再写一遍，把第一个任务包和它的空动作链一起覆盖掉。

### 第五步：第二次 add_new_task 把第一次覆盖掉

覆盖的后果分两种，都很具体：

- **任务包被换掉。** 第二次写进去的字典里，`task` 是第二个任务包。实测：先 `add_new_task(任务A)` 再 `add_new_task(任务B)`，`len(memory)` 是 **1**，且 `memory[键]["task"].instruction` 是 `任务B`。任务 A 的对象还活着（调用方手里有引用），但它已经不在记忆里了。
- **动作链被清空。** 覆盖时 `MEMORY_ACT_OBS_KEY` 被重置成新的空列表，所以第一轮积累的动作与观察全部丢失。实测：给 A 记一条动作后，A 的链长度是 1；再 `add_new_task(B)`，A 的链长度变回 **0**，因为 A 与 B 取到的是同一个格子。

这解释了一个真实的调试困境：单轮任务一切正常（只有一次 `add_new_task`），多轮连续任务则在第二轮丢掉第一轮的上下文，表现为「agent 忘了刚才做过什么」，而不是报错。

还有一条边界：`add_act_obs` 在 `add_new_task` 之前调用会直接 `KeyError`，因为键还不存在。正常路径不会这样（`assign` 一定先于 `execute`），但如果有人手动往记忆里塞动作，就会撞上。

### 第六步：task_creator 撞上 extra="ignore"

`ManagerAgent.create_TP` 的构造语句是：

```python
TaskPackage(instruction=task_ins, task_creator=self.id, task_executor=executor)
```

它传了三个关键字，其中后两个在当前模型里**不存在同名同形的字段**——真实字段是 `creator` 与 `executor`，没有 `task_` 前缀。pydantic 默认 `extra="ignore"`，遇到未知关键字不会报错、不会警告，直接丢掉。

于是每次经理委派给成员的任务包，`creator` 与 `executor` 都是空串。这条链上的每一环都「看起来在工作」：`create_TP` 返回了一个合法对象、成员正常执行、回答正常返回。只有当你真去读 `task.creator` 想追溯「这活是谁派的」时，才会拿到空串。

要让它变成硬错误只需一行配置：`model_config = ConfigDict(extra="forbid")`。实测改完之后，同样的构造会抛 `ValidationError`，错误信息直接点名 `task_creator`。这是一个「静默失败 vs 立刻失败」的开关，代价是所有写错关键字的地方都会立刻红——包括仓库自带的两个示例。

### 第七步：completion 是一个自由字符串

`completion` 的注解是 `str`，没有 `Literal["active", "completed"]`、没有枚举、没有一个校验器。所以它能装下任何字符串，包括 `"Completed"`、`"done"`、`""`。

这带来一个不对称：**写入侧完全自由，读取侧精确比较**。`execute` 的判断是 `task.completion == "active"`，`respond` 的判断是 `task.completion in ["completed"]`。两处都是字面量比较，大小写敏感。所以 `completion="Completed"` 的任务：

- 进 `execute` 时循环条件立刻为假，**一轮都不执行**；
- 进 `respond` 时 `in ["completed"]` 为假，返回 `DEFAULT_PROMPT["not_completed"]`，也就是那句 "I cannot help with that. Please be more specific."。

用户看到的是「agent 拒绝了这个任务」，实际是「状态字符串的大小写不匹配，框架把任务当成非活动态跳过了」。这类错误最难查，因为它长得像语义问题。

### 第八步：完成态由 forward 写，不由调用方写

调用方是不写 `completion` 的——示例里唯一传的额外关键字是被丢弃的那个 `task_creator`。完成态来自动作执行路径：`BaseAgent.forward` 在动作空间里匹配到 `Finish` 时，一次写两个字段。

```python
if agent_act.name == FinishAct.action_name:
    task.answer = observation
    task.completion = "completed"
```

`answer` 与 `completion` 是同一处写的，这保证了「完成必有答案」：不会出现 `completed` 但 `answer` 还空着的状态。反过来，`answer` 为空就一定是没完成。`ManagerAgent.forward` 里的同款代码只出现在内层动作分支，成员委派分支**不写**父任务的状态——成员干完活只把字符串返回给经理，经理自己那一轮是否完成，取决于经理自己有没有调 `Finish`。

这条设计也让任务包变成「一次性的可变状态容器」：同一个对象从 `active` 走到 `completed`，走完之后不能复用（再把 `completion` 改回 `active` 也不会重跑已完成的历史，动作链还堆在那里）。

### 小结：四个不变式

把八步合起来，这十八行维持了四条不变式：

1. **`instruction` 必须能被 pydantic 认成字符串**——`None` 与 `123` 都抛 `ValidationError`。
2. **`task_id` 在同一个进程里恒等于类定义时的那个 uuid**——由「类体只执行一次」保证，除非显式传值。
3. **`creator`/`executor` 恒为空串**——由 `extra="ignore"` 加错误的关键字名共同保证，除非有人直接赋值。
4. **`answer` 与 `completion` 要么同时被 `forward` 写成完成态，要么都不变**——由同一处两行赋值保证。

四条都被「不做」界定得很清楚：不校验状态机、不保证唯一、不拦错字、不管赋值。

<figure class="wiki-viz" data-viz="agentlite-tp-create-tp" data-kind="flow-chart" data-title="create_TP 三个关键字的分叉：instruction 落地，两个 task_ 前缀的关键字被 extra=ignore 丢掉"></figure>

## 一次操作里数据怎么变

### 一次经理委派的完整轨迹

假设经理 `Mgr_1` 要派活给成员 `Worker_1`，任务文本是「查一下 Salesforce 的股价」。成员用默认的 `react` 推理类型，一轮 `Think` 之后调 `Finish`。

| 步 | 动作 | `instruction` | `completion` | `creator` | `executor` | `answer` | `task_id` |
|---|---|---|---|---|---|---|---|
| 0 | `create_TP` 被调用，参数备好 | 文本在栈上 | — | — | — | — | — |
| 1 | `TaskPackage(...)` 三个关键字进入 pydantic | 文本 | 默认 `active` | 关键字名不匹配，丢 | 关键字名不匹配，丢 | 默认 `""` | 默认（常量 uuid） |
| 2 | 构造返回，`creator`/`executor` 为空串 | 文本 | `active` | `""` | `""` | `""` | 常量 uuid |
| 3 | `agent(new_task_package)` → `logger.receive_task` | 同上 | 同上 | 同上 | 同上 | 同上 | 同上（进日志） |
| 4 | `assign` → `add_new_task` | 同上 | 同上 | 同上 | 同上 | 同上 | 成为记忆的键 |
| 5 | `execute` 第一轮，`completion == "active"` 为真 | 同上 | 同上 | 同上 | 同上 | 同上 | 同上 |
| 6 | 模型吐出 `Think[...]`，`forward` 匹配到 `ThinkAct` | 同上 | 同上 | 同上 | 同上 | 同上 | 同上 |
| 7 | `Finish` 命中，`forward` 写两行 | 同上 | **`completed`** | 同上 | 同上 | **观察文本** | 同上 |
| 8 | 循环条件变假，`execute` 退出 | 同上 | `completed` | 同上 | 同上 | 观察文本 | 同上 |
| 9 | `respond`：`in ["completed"]` 为真，返回 `answer` | 同上 | `completed` | `""` | `""` | 观察文本 | 同上 |

四点值得留意。

**第一，第 1 步是整页的焦点。** 三个关键字里只有一个真正进了模型；另外两个连「被校验失败」的资格都没有，因为它们不构成字段。`model_fields_set` 会是 `{'instruction'}`——这比读源码更能确认发生了什么。

**第二，第 4 步把常量 uuid 变成了字典键。** 从这一刻起，这个任务包在记忆里的地址就固定了。同一个 agent 收到第二个任务包时，用的还是同一把钥匙。

**第三，第 7 步是唯一会写 `answer` 与 `completion` 的地方。** 调用方、日志、prompt 都不写。所以「任务完成了吗」这个问题的答案是「`Finish` 动作被执行了吗」。

**第四，第 9 步之后对象就废了。** `completion` 停在 `completed`，动作链留着。要再跑一次，得重新构造——而重新构造出来的 `task_id` 又是同一个常量，于是它还是会撞进同一把钥匙里。

### 同进程里的第二个任务包

这是最能暴露默认值陷阱的一段。用同一份代码跑两次委派：

| 观测项 | 第一次委派后 | 第二次委派后 | 说明 |
|---|---|---|---|
| `t1.task_id == t2.task_id` | — | `True` | 两个常量，本来就相等 |
| 记忆里的键数量 | 1 | **1** | 没有新增格子 |
| 键下存的任务 | 任务一 | **任务二** | 第一个任务包被覆盖 |
| 任务一的动作链长度 | 若干 | **0** | 链被重置成新空列表 |
| 任务二的动作链长度 | — | 从头开始 | 只含第二轮的动作 |
| 任何报错或警告 | 无 | **无** | 静默失效 |

第三行与第四行是同一个事件的两种表现。`add_new_task` 的写法是「赋值」，不是「合并」，所以同键第二次写入等于重建。这也是为什么单轮任务从不暴露问题：它只写一次。

把这个现象放到多 agent 场景里会更刺眼：每个成员 agent 各有一份自己的 `DictAgentSTMemory`，所以**跨 agent 不会串**（A 的记忆和 B 的记忆是两个字典）；但**同一个 agent 跨轮必串**（同一个字典里只有一把钥匙）。若经理先后把两个子任务派给同一个成员，第二次派活会把第一次的上下文从记忆里抹掉——而 prompt 里的历史正好来自这份记忆，于是模型「忘了」上一轮做过什么。

### 实例赋值绕过校验

攻击面还有一条：pydantic 默认 `validate_assignment=False`，构造之后的赋值完全不校验。

```python
a = TaskPackage(instruction="x")
a.completion = 123      # 成功，字段变成 int
a.priority = "high"     # 成功，字段变成 str
a.task_id = 99          # 成功，字段变成 int
```

三行都不报错。这与构造时的严格形成对照：`TaskPackage(instruction="x", completion=None)` 会抛 `ValidationError`，但 `a.completion = None` 不会。所以「pydantic 帮我守住了类型」这句话只对构造那一瞬间成立。

打开 `validate_assignment=True` 之后，`a.priority = "high"` 会立刻抛 `ValidationError`；`extra="forbid"` 则负责拦住拼错的关键字。这两个开关组合起来，才能把这份模型从「宽松的数据袋」变成「有契约的对象」——代价是所有现有写法都要重新过一遍。

<figure class="wiki-viz" data-viz="agentlite-tp-memory-key" data-kind="trace-path" data-title="两个任务包在记忆里的轨迹：同一条键，第一次建格、第二次覆盖"></figure>

## 关键取舍

### 取舍一：默认值写成表达式，不写 Field(default_factory)

代价已经在上面量过了：**`task_id` 全进程唯一到一个值，`timestamp` 固定在 import 时刻**。这两个字段的存在意义（区分任务、标记创建时间）完全失效，而且失效得毫无征兆——对象建出来了、程序跑起来了、日志里还印着一个 uuid 让人以为它是唯一的。

换成 `Field(default_factory=lambda: str(uuid.uuid4()))` 会怎样：每个实例拿到自己的 id，记忆的两级字典真正生效，多轮任务不再互相覆盖。代价是每个实例多一次 `uuid4()` 调用（实测在 1000 实例量级下开销可忽略），以及代码从「一行默认值」变成「一行 Field 包装」。**用一次函数调用换掉一个静默的数据覆盖 bug**，这个交换在任何尺度上都是划算的——但前提是作者知道有这回事。

### 取舍二：pydantic 的宽松默认，不用严格模型配置

这份模型没写 `model_config`，于是同时继承了三条宽松策略：`extra="ignore"`（未知关键字静默丢弃）、`validate_assignment=False`（赋值不校验）、`validate_default=False`（默认值不校验）。三条各自都省了一行代码，合起来的代价是三类错误全部静默：

- 拼错字段名 → 值消失（`task_creator` 就是活例）；
- 事后赋错类型 → 字段变成 int/str 混装；
- 默认值与注解不符 → `timestamp` 是 float 而注解是 str。

换成严格配置会怎样：错误立刻可见，调试成本从「翻记忆找为什么上下文丢了」变成「读一行 ValidationError」。代价是**存量代码会成片红**——`example/simple_manager.py` 与 `example/SearchManager.py` 里的 `task_creator="User"` 立刻抛异常，需要一起改。**用「所有错误静默」换「示例代码不用改」**，这在库的早期是常见的取舍，但在有五十多处调用的项目里，它意味着错误会一直藏到用户去找。

### 取舍三：状态用裸字符串，不用枚举

`completion` 是 `str`，取值靠约定（`"active"` / `"completed"`）。好处是零成本、可随意扩展、日志里直接可读；代价是大小写错误、拼写错误都不会被拦住，而且错法有两种不同的表现：写成 `"Completed"` 会让任务一轮不跑，写成 `"complete"` 也一样，写成 `"active "`（多一个空格）会让循环永不为假——如果 `Finish` 也恰好没命中，任务会跑满 20 步上限。

换成 `Literal["active", "completed"]` 会怎样：状态字面量在构造时就被校验，拼错立刻抛错。代价是三处比较都要改、第三方扩展自定义状态时会撞墙。**用「状态机在类型层面不可见」换掉「状态字段可以随便扩展」**，这对一个希望被当作库来用的框架是个合理方向，但对「用户要能塞自己的状态」这类需求就太紧。

### 取舍四：把任务状态挂在对象上，不用返回值传递

`completion` 与 `answer` 是**被写进对象**的，不是 `forward` 返回的。好处是 `execute` 的循环能直接读一个字段，`respond` 也能读同一个字段，状态只有一份真相；日志钩子、记忆模块都能顺手拿到同一个对象。代价是任务包变成了可变对象，而且生命周期与调用链耦合：谁都可以在任意时刻改它（`validate_assignment=False` 甚至允许改成 int），没有任何机制保证「只有 `forward` 能写完成态」。

换成返回值方案（`execute` 返回 `(completion, answer)` 元组）会怎样：状态流转更显式、更不可篡改，但每个消费方（日志、记忆、调用方）都得把元组一路传下去，而且 `respond(task)` 这种签名会退化。**用「对象可变、写入方不受约束」换「一条调用链只传一个参数」**，这是这套框架整体风格的一部分——它到处都在用「可变对象当共享状态」。

## 边界与常见误解

**误解一：以为 `task_creator` 和 `task_executor` 是有效关键字。** 实际两个名字都不存在，真实字段是 `creator` 与 `executor`。pydantic 默认 `extra="ignore"` 会把它们静默丢掉，构造不报错、字段保持空串，`model_fields_set` 里只剩 `{'instruction'}`。仓库自带的两个示例（`example/simple_manager.py` 与 `example/SearchManager.py`）都在用这个错误写法，所以「照示例抄」恰恰是踩坑的最短路径。

**误解二：以为每个 `TaskPackage` 有自己的 `task_id`。** 实际 `str(uuid.uuid4())` 写在类体里，只在模块 import 时求值一次。实测 1000 个实例只得到 1 个不同 `task_id`，且 `a.task_id is b.task_id` 为 `True`。日志里那个 uuid 看着像唯一编号，其实是全进程共享的常量。

**误解三：以为 `timestamp` 是字符串。** 注解写 `str`，实际默认值是 `float`（例如 `1797085158.0199149`）。原因是 pydantic 默认不校验默认值；显式传 `timestamp=123.4` 反而会抛 `ValidationError`。想拿它做字符串操作（切片、`startswith`）会在默认实例上直接 `TypeError`。

**误解四：以为默认值在每次构造时重新计算。** 实际它们在**类定义那一刻**算完就固定了。不只是 uuid：把它们换成 `default_factory` 之后 `task_id` 能每实例不同，但 `timestamp` 仍可能相同——因为 `time.time()` 的分辨率（与 a01 里 id 撞车同一个原因）粗于连续两次构造的间隔，实测要隔约 20 毫秒才变。

**误解五：以为 pydantic 会挡住「可变默认值」的经典陷阱。** 它确实会：`items: list = []` 在 pydantic v2 里是逐实例深拷贝的，两个实例的 list 不是同一个对象。但它挡不住本页这种「不可变类型的求值一次」——`str` 深拷贝等于拷贝引用，所以 `task_id is task_id` 依然为真。两类陷阱长得像、修法完全不同。

**误解六：以为 `completion` 只可能是 `active` 或 `completed`。** 实际它是自由字符串，`TaskPackage(instruction="x", completion="Completed")` 完全合法。而 `execute` 用 `== "active"`（大小写敏感）判断，所以这个任务**一轮都不执行**；`respond` 用 `in ["completed"]` 判断，于是返回兜底话术 "I cannot help with that."。用户看到的是拒绝，实际是大小写不匹配。

**误解七：以为 pydantic 模型在构造后仍然受类型保护。** 实际 `validate_assignment` 默认关闭，`a.completion = 123`、`a.priority = "high"`、`a.task_id = 99` 全部成功且不报错。类型校验只发生在构造那一瞬间；之后这个对象就是个普通可变数据袋。

**误解八：以为 `priority` 与 `timestamp` 在调度里起作用。** 实际全仓 grep 下来，这两个字段只在声明处出现，没有任何读取点。所谓「优先级 5」不会影响 `execute` 的步数上限，`timestamp` 也不会进日志或 prompt。它们是被预留但未接线的字段。

**误解九：以为 `__str__` 会输出全部字段。** 实际它只输出 `task_id`、`instruction`、`creator`、`completion`、`answer`、`executor` 六个，**漏掉了 `priority` 与 `timestamp`**。benchmark 的评测脚本直接把 `{task}` 打进结果文件，所以这两项信息在那份结果里永久缺失。

**误解十：以为 `add_act_obs` 可以独立调用。** 实际它第一句就是 `self.memory[task.task_id][...]`，键不存在时直接 `KeyError`。所以「先记动作、后登记任务」这个顺序会炸；正确路径必须是 `assign`（内部 `add_new_task`）先建格子。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `agentlite/commons/TaskPackage.py` | `TaskPackage` | 全页主角：八字段声明、两个非字面量默认值、`__str__` 漏字段 |
| `agentlite/memory/AgentSTMemory.py` | `DictAgentSTMemory` | 两级字典结构，外层键就是 `task_id` |
| `agentlite/memory/AgentSTMemory.py` | `add_new_task` | 用 `task_id` 建格；同键第二次调用等于覆盖 |
| `agentlite/memory/AgentSTMemory.py` | `get_action_chain` | 用同一个键取链，撞车时取到别人的链 |
| `agentlite/memory/AgentSTMemory.py` | `add_act_obs` | 键不存在则 `KeyError` |
| `agentlite/agents/BaseAgent.py` | `BaseAgent` | 主循环三个方法都围绕任务包的状态字段 |
| `agentlite/agents/BaseAgent.py` | `execute` | `while completion == "active"` 是状态唯一开关 |
| `agentlite/agents/BaseAgent.py` | `respond` | `completion in ["completed"]` 决定回答案还是兜底 |
| `agentlite/agents/BaseAgent.py` | `forward` | 唯一写 `answer` 与 `completion` 的地方 |
| `agentlite/agents/ManagerAgent.py` | `create_TP` | 传错关键字名的现场：意图标创建者与执行者 |
| `agentlite/agent_prompts/prompt_utils.py` | `task_chain_format` | prompt 首行 `Task:{instruction}` 的来源 |
| `agentlite/logging/terminal_logger.py` | `AgentLogger` | 打印 `task_id`/`instruction`/`completion`/`answer` 四段 |
| `agentlite/logging/terminal_logger.py` | `receive_task` | 任务进入 agent 时的第一条日志 |
| `agentlite/logging/terminal_logger.py` | `end_execute` | 任务结束时打完成态与答案 |

## 参考

- [AgentLite 官方仓库](https://github.com/SalesforceAIResearch/AgentLite)：本文所有符号的出处，`agentlite/commons/TaskPackage.py` 覆盖八个字段的全部声明。
- [Pydantic 文档：字段与默认值](https://docs.pydantic.dev/latest/concepts/fields/)：讲清 `default` 与 `default_factory` 的区别，是本文「默认值求值一次」与「改成 factory 才能每实例一份」的依据。
- [Pydantic 文档：模型配置](https://docs.pydantic.dev/latest/api/config/)：`extra`、`validate_assignment`、`validate_default` 三个开关的默认值与语义，对应本文「三条宽松策略」的取舍分析。
- [Python 文档：uuid](https://docs.python.org/3/library/uuid.html)：`uuid4()` 每次调用生成新的随机 UUID，说明本文的撞车不是随机性不足，而是调用次数只有一次。
- [Python 文档：time.time()](https://docs.python.org/3/library/time.html#time.time)：返回 epoch 起的浮点秒数、分辨率取决于系统时钟，是「换 default_factory 也不能保证 timestamp 每实例不同」的依据。

## 与主核 / AI 的关系

主核的「任务」是显式的、由存储层担保的：一条记录、一个由索引或序列保证唯一的 id、状态迁移由事务与约束守住。`TaskPackage` 的 `task_id` 则完全相反——它是模块导入时随机出来的一个常量，既没有唯一性保证，也没有真假校验，甚至连类型注解都在默认值路径上被绕过。

四条可以带走的工程启示：

1. **类体里的函数调用是一次性求值，不是「每次构造都跑」。** 这条规则决定了 uuid、时间戳、随机数、`os.getpid()` 这类「看着像每次都变」的默认值全部失效。默认值要动态，必须走 `default_factory`，或者干脆在 `__init__` 里写。
2. **「能构造出来」不等于「契约成立」。** 对于一个默认 `extra="ignore"` 的模型，拼错字段名是最廉价的失败方式——它不报错、不警告、不留下任何痕迹，只在几天后表现为「某个字段一直是空的」。`extra="forbid"` 是一行成本的保险。
3. **默认值不校验会制造「注解骗人」的字段。** 注解是给人看也给人信的，一旦默认值路径绕过校验器，`str` 字段就能存 float。要么打开 `validate_default`，要么别在默认值里写非注解类型的表达式。
4. **一个字段若无人读取，它的 bug 就不会被发现。** `priority` 与 `timestamp` 零读者，所以它们的问题一直没暴露；`task_id` 有读者（记忆的键），所以它的问题会在多轮任务里显形。读代码时先分清「声明了的字段」与「生效的字段」，才不会误判系统的实际保证。
