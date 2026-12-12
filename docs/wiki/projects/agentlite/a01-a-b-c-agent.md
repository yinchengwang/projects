---
project: agentlite
feature: a-b-c-agent
title: ABCAgent 的身份、名字校验与 id 生成
page_type: feature
schema_version: 2
refs:
  - path: agentlite/agents/ABCAgent.py
    symbols: [ABCAgent]
  - path: agentlite/agents/agent_utils.py
    symbols: [name_checking, parse_action]
  - path: agentlite/agents/BaseAgent.py
    symbols: [BaseAgent, __add_st_memory__]
  - path: agentlite/agents/ManagerAgent.py
    symbols: [ManagerAgent, create_TP, agent_match]
  - path: agentlite/memory/AgentSTMemory.py
    symbols: [DictAgentSTMemory]
  - path: agentlite/commons/TaskPackage.py
    symbols: [TaskPackage]
---

# ABCAgent 的身份、名字校验与 id 生成

## 先讲个场景

你给 agentlite 写第一个 agent，照 README 抄下来是这样几行：

```python
class WeatherAgent(BaseAgent):
    def __init__(self, env, llm):
        super().__init__(
            name="WeatherAgent",
            role="Using weather API to get weather information.",
            llm=llm,
            actions=[],
        )
```

跑通了。接着你想加一个负责维基百科检索的同伴，顺手把名字写成 `"Wiki Search Agent"`——多一个空格，可读性更好。这一行会直接炸掉：

```
AssertionError: only one term should be given for the name. No white space.
```

把空格去掉改成 `"WikiSearchAgent"`，一切又正常了。这时候有三个问题会浮上来。第一个是「为什么」：名字里加个空格到底碍着谁了？翻遍 `WeatherAgent` 的调用链，没有任何一处对名字做拆分或分词，看起来完全没必要这么严。第二个是「那换成别的空白呢」：你把名字写成 `"Wiki　SearchAgent"`（中间是全角空格，中文输入法下极容易打出来），**它不报错，顺利建出了对象**——同一个类里，半角空格被拦、全角空格放行，这条边界线画在哪？第三个问题来自另一头：每次启动你都看到日志里打印出 `WeatherAgent_1797035433.5156858` 这样的东西，那串小数是什么？为什么不干脆用 `uuid4()`，或者就叫 `WeatherAgent` 完事？

答案全在 `ABCAgent.__init__` 那十来行里。它做的事极少：**调一次 `name_checking` 断言名字里没有空白，然后按 `name`、`role`、`join_time`、`id` 的顺序写四个属性**，其中 `id` 是把名字和 `time.time()` 用下划线拼起来的一个字符串。但就是这十来行，决定了后面三件事的形态：短期记忆拿什么当自己的标识、经理派活时把谁记成创建者、以及一个 agent 在 prompt 里以什么身份被语言模型看见。

这一页要讲清的就是这条极短的构造函数：那个断言到底拦住了什么又漏掉了什么，`id` 为什么是「名字 + 时间戳」而不是 uuid，以及为什么**同名两个 agent 的 id 会一模一样**——这不是猜测，实测连续两行构造同名 agent，id 完全相同；5000 次同名构造（耗时约 3.2 毫秒）只得到 4 到 6 个不同的 id。看完你会知道给 agent 起名时真正需要遵守的是哪几条纪律，以及哪些纪律代码根本没替你守。

## 一句话职责

`ABCAgent.__init__` 在赋值之前先用 `assert name_checking(name)` 把 `name` 钉成「不含半角空格、换行、制表符的单个词」，然后依次写入 `name`、`role`、`join_time = time.time()` 与 `id = f"{name}_{join_time}"` 四个属性，并把 `__call__` 留成 `NotImplementedError` 交给子类——它不负责唯一性、不负责类型、也不拦实例化，只负责给每个 agent 一个**可读且带出生时刻的程序标识**。

## 机制是什么

### 它解决什么

三个具体问题，每一个都能在代码里指到对应的一行：

1. **让 agent 有一个能进 prompt、又能被程序引用的名字。** 在 agentlite 里，`name` 不是日志标签，它是**协议的一部分**：`ManagerPromptGen` 会把 `{名字: 角色}` 这个字典塞进 `[Team_Doc]` 段交给语言模型；prompt 的最后一行就停在 `Action:` 上，模型要接着吐出「名字 + 参数」；这段补全被 `parse_action` 用 `^(\w+)\[(.+)\]$` 抠出名字，再拿 `agent_match` 跟 `agent.name` 做 `==` 比较。这条链上任何一环都对名字的字符集有要求——名单里只列这三个字符，是因为这三个是最常见的误输入。
2. **给「同一个 agent」一个跨任务不变的标识。** `BaseAgent` 在装配短期记忆时写 `DictAgentSTMemory(agent_id=self.id)`，`ManagerAgent` 派活时写 `task_creator=self.id`，调用成员时又把 `agent.id` 当 `executor`。这些地方要的是「这个东西是谁」而不是「它叫什么」——`name` 可能重复（你可以建两个都叫 `SearchAgent` 的实例），`id` 至少在意图上应该能区分。
3. **把「出生时刻」变成可追溯信息。** `join_time` 单独存了一份 `time.time()`，`id` 里又把它拼了一遍。这不是冗余：`join_time` 是浮点，可以比较大小、可以算存活时长；`id` 是字符串，可以进日志、进任务包的 `creator` 字段。同一个事实用两种类型各存一份，是因为下游要的东西不一样。

### 它不解决什么

四条边界，都是读这几行时最容易高估它的地方：

- **不保证 id 唯一。** `id` 里没有 `uuid`、没有计数器、没有 pid，只有 `time.time()`。而 `time.time()` 的取值受系统时钟粒度约束——本机 `time.get_clock_info("time").resolution` 报出 **0.015625 秒**，实测两次连续构造同名 agent，`id` 一字不差。把构造放进循环跑 5000 次（耗时约 3.2 毫秒），实测只得到 **4 到 6 个不同的 id**，其余全部撞车。
- **不校验 `name` 的类型。** `name_checking` 的实现是 `if w in name`，它对 `str` 成立，对 `None`、`int` 会抛 `TypeError`（`argument of type 'NoneType' is not iterable`），对 `list` 反而**返回 True**（因为 `" " in ["a"]` 只是成员判断，没命中就返回 `True`）。所以传一个列表进去，断言会通过，`self.name` 就成了一个列表，直到进 prompt 拼字符串时才炸。
- **不拦实例化。** 类名叫 `ABCAgent`，但它**没有继承 `abc.ABC`、也没有 `@abstractmethod`**——它是个普通类，`__call__` 里手写了一句 `raise NotImplementedError`。所以 `ABCAgent("x", "y")` 能顺利建出一个对象，只有你真去调用它的时候才会收到异常。名字里的 "ABC" 是命名习惯，不是语言层面的抽象基类。
- **不管 `name` 之后被改。** `id` 在构造时就把名字烤进去了，此后再也不重算。你写 `agent.name = "NewName"` 之后，`get_name()` 返回新名字，但 `id` 仍然是 `OldName_1797035433.5156858`。这不是 bug，是「id 是出生证明」这个设计的直接后果——但它意味着 **id 不能当作 `name` 的镜像来用**。

### 上下游是谁

- **上游**：调用方（示例、benchmark、你自己的子类）通过 `super().__init__(name=..., role=...)` 传两个字符串进来。`role` **完全不做校验**，可以是空串、可以是一整段话、可以是多行——它只被塞进 prompt 的 `[Role]` 段。
- **下游一**：`BaseAgent.__init__` 在 `super().__init__` 之后**又把 `self.name` 和 `self.role` 各赋了一遍**（值完全相同），但**没有重设 `join_time` 与 `id`**。所以继承链上 `id` 只被写一次，`name`/`role` 被写两次。
- **下游二**：`BaseAgent.__add_st_memory__` 用 `self.id` 造 `DictAgentSTMemory`。注意这个 `agent_id` 进到记忆对象之后**只被赋值、从未被当作字典的键**——记忆的两级字典外层键是 `task.task_id`。也就是说 id 在这里是「存了个名字」，不是「用来索引」。
- **下游三**：`ManagerAgent.create_TP` 把 `self.id` 写成 `TaskPackage` 的 `task_creator`，`forward` 里把 `agent.id` 写成 `task_executor`。这是 id 唯一真正落地到数据结构里的地方。

<figure class="wiki-viz" data-viz="agentlite-abc-fields" data-kind="struct-layout" data-title="ABCAgent 四个实例字段：入参两个、框架补两个，id 由 name 与 join_time 拼出"></figure>

## 数据结构长什么样

### 四个实例字段的赋值顺序

`ABCAgent` 没有 `__slots__`、没有类型注解、没有 pydantic 基类——它是裸的 `object` 子类，字段就是四个实例属性。顺序有意义，因为断言排在最前面：

| 顺序 | 字段 | 类型 | 值的来源 | 是否来自入参 | 之后还会变吗 |
|---|---|---|---|---|---|
| 0（前置） | — | — | `assert name_checking(name)` | 用入参做判定 | 不写任何字段，失败即抛异常 |
| 1 | `name` | `str`（未强制） | 入参 `name` 原样 | 是 | 子类 `BaseAgent` 会重赋同值 |
| 2 | `role` | `str`（未强制） | 入参 `role` 原样 | 是 | 子类 `BaseAgent` 会重赋同值 |
| 3 | `join_time` | `float` | `time.time()` | 否，框架补 | **不会**，全生命周期只写一次 |
| 4 | `id` | `str` | `f"{self.name}_{self.join_time}"` | 否，框架拼 | **不会**，改 `name` 也不跟着变 |

这个表能直接回答「我要传什么」：**只有 `name` 和 `role` 两个入参**，另外两个由框架补齐，而且补完就冻结。

有一处容易看漏的冗余：`BaseAgent.__init__` 里 `super().__init__(name=name, role=role)` 之后，紧接着又写了 `self.name = name` 与 `self.role = role`。两行赋值的内容与父类完全一样，属于历史拷贝痕迹。它的**唯一实际效果**是把「谁负责写 name」这件事变得暧昧——但因为 `join_time` 与 `id` 没被重写，`id` 的前缀仍然来自父类那次赋值，两次赋值用的是同一个 `name` 入参，所以结果一致。如果哪天有人在这两行之间改了 `name`，`id` 就会与 `name` 脱节。

### name_checking 的三个字符白名单

校验函数一共九行，核心是一个三元列表：

| 被拦字符 | 字面值 | 典型来源 | 实测结果 |
|---|---|---|---|
| 半角空格 | `" "` | 英文输入法 | 拦下，返回 `False` |
| 换行 | `"\n"` | 从 YAML、文本文件里粘名字 | 拦下，返回 `False` |
| 制表符 | `"\t"` | 从表格里复制粘贴 | 拦下，返回 `False` |
| 回车 | `"\r"` | Windows 换行被截半 | **放行** |
| 垂直制表 | `"\v"` | 极少见 | **放行** |
| 全角空格 | `"\u3000"` | 中文输入法空格键 | **放行** |
| 不换行空格 | `"\xa0"` | 从网页复制 | **放行** |

所以「no white space」这句断言消息**只对三个字符成立**。它不是在检查「有没有空白」，而是在检查「有没有这三个具体字符」——用 `w in name` 逐个扫，扫完三个都没命中就 `return True`。这不是笔误，是**刻意收窄**：拦的是「手滑多打一下」这类高频误输入，放行的是「你真有理由要一个不常见的字符」这类低频情况。代价是中文输入法下的全角空格成了最危险的漏网者——它看上去和半角空格几乎一样，人眼分不出，断言也不分。

空字符串 `""` 同样返回 `True`（三个字符都不在里面）。也就是说 `ABCAgent("", "role")` 能建出来，`id` 会是 `_1797035433.5156858`——一个以下划线开头的字符串，`split("_")` 之后第一段是空的。

### id 的字面形态

`id` 是一个 f-string，两段用下划线连接：

```python
self.id = f"{self.name}_{self.join_time}"
```

把它按「哪一段来自哪」拆开：

| 段 | 内容 | 类型转字符串后的形态 | 长度（实测） |
|---|---|---|---|
| 第一段 | `name` 原样 | `WeatherAgent` | 与名字等长 |
| 分隔符 | 一个下划线 | `_` | 1 |
| 第二段 | `join_time` | `1797035433.5156858` | 18（10 位整数 + 点 + 7 位小数） |

第二段是 `float` 的 `repr`，不是 `strftime` 格式化过的时间。这一点有两个直接后果。其一，**小数位数不固定**——`repr` 去掉尾随零，所以恰好落在整秒附近的时刻会短一截，肉眼比较两个 id 的长短没有意义。其二，**它不是人类可读的时间**：要还原成日期得先 `float()` 再喂给 `datetime`，而 `id` 里的下划线分割又不能简单用 `split("_")`——名字自己可能带下划线。

这正是名字里允许下划线带来的后果。`"my_agent"` 这样的名字完全合法（`name_checking` 只看空白），建出来的 id 是 `my_agent_1797035433.5196455`，`split("_")` 得到三段 `['my', 'agent', '1797035433.5196455']`。想从 id 里取回名字，必须用 `rsplit("_", 1)`（从右切一刀），不能从左切。

### 谁在读这四个字段

四个字段被读取的地方不多，但每一处的语义都不同，混起来就会误判 id 的职责：

| 读取点 | 读哪个字段 | 用途 | 实际会发生什么 |
|---|---|---|---|
| `BaseAgent.__add_st_memory__` | `self.id` | 传给 `DictAgentSTMemory(agent_id=...)` | 只存不用，写错也不报错 |
| `ManagerAgent.create_TP` | `self.id` | 作为 `task_creator=` 传给 `TaskPackage` | pydantic 忽略这个关键字，`creator` 仍是空串 |
| `ManagerAgent.forward` | `agent.id` | 作为 `create_TP` 的 `executor` 入参，最终落到 `task_executor=` | 同上，`executor` 仍是空串 |
| `ManagerAgent.agent_match` | `agent.name` | 与模型输出的名字做 `==` 比较 | 成员永远调不到，落进「动作未命中」兜底 |
| `ManagerPromptGen` 的 `[Team_Doc]` 段 | `agent.name` + `agent.role` | 交给语言模型选择委派对象 | 模型选错或选不到人 |
| `AgentLogger` 的每次回调 | `self.name` | 日志前缀 | 只影响可读性 |

注意这张表里 `name` 与 `id` 的分工是**干净的**：所有「给人看、给模型看、需要精确匹配」的地方用 `name`，所有「记一笔这是谁」的地方用 `id`。没有任何一处拿 `id` 做字典键或做 `==` 比较。这解释了为什么 id 撞车在功能上不会立刻炸——它在当前代码里**没有被当作唯一键使用过**，甚至连被写进任务包这一步都被 pydantic 挡掉了（详见下一节第六步）。

## 怎么实现的

### 第一步：断言排在所有赋值之前

`__init__` 的第一条可执行语句就是断言，`self.name = name` 在它后面。顺序是硬的：如果先赋值再断言，那么断言失败时对象已经建了一半，异常栈里会看到一个半成品实例；现在这样，失败就什么也没建出来。

```python
assert name_checking(name), "only one term should be given for the name. No white space."
self.name = name
```

断言消息是给人读的规约：「一个名字只能是一个词，不许有空白」。它没说「不许有全角空格」，所以真实契约比消息窄——这也是后面「边界与常见误解」里最要紧的一条。

### 第二步：name_checking 是三次子串判断

校验函数本身没有正则、没有 `str.isspace()`、没有 `strip()` 比较：

```python
def name_checking(name: str):
    white_space = [" ", "\n", "\t"]
    for w in white_space:
        if w in name:
            return False
    return True
```

用 `in` 而不是 `name.strip() != name`，用白名单列表而不是 `any(c.isspace() for c in name)`，这是一个明确的取舍：**白名单可以精确到「哪三个字符」，而 `isspace()` 会一口气拦下二十多个 Unicode 空白**。作者选白名单，等于宣布「只防手滑，不防 Unicode」。

函数名是 `name_checking`，返回值是 `bool`，但它同时承担了「校验」与「查询」两种语义。这在调用侧看不出来（只有 `ABCAgent` 一处调用它），但对想复用它的人来说是个坑：它对非字符串输入的行为完全取决于 `in` 运算符，而不是取决于它自己的意图。

### 第三步：join_time 取的是挂钟时间

```python
self.join_time = time.time()
```

`time.time()` 返回的是「从 epoch 起的秒数」，浮点。它的三个特性直接决定了 id 的性质：

- **分辨率有限**。本机 `time.get_clock_info("time").resolution` 报出 `0.015625`，而实测连续调用要隔约 1 毫秒才前进一格——两个口径不同，但都远比 `repr` 显示的七位小数粗。同一个粒度窗口内连续调用，返回值完全相同。
- **可能回退**。挂钟会被 NTP 校正、会被手动改时区设置影响，所以 `join_time` 不保证单调递增——用它排序不如用构造顺序。
- **跨进程可比**。它是绝对时间，所以两个进程里建的 agent，`join_time` 能直接比大小。这是选它而不是 `time.monotonic()` 的理由：`monotonic` 只在单进程内有意义，而 agentlite 的 id 要进任务包、进日志、可能被别的进程读。

### 第四步：f-string 把两个值拼成一个标识

拼接本身没有技巧，值得说的是它**没有做的事**：没做转义、没做哈希、没做长度限制、没做冲突检测。名字里有什么字符，id 里就有什么字符（只多一个下划线和一串数字）。

所以 id 的字符集是 `name` 的字符集加 `[_0-9.]`。名字里带全角空格，id 里就带全角空格；名字里带下划线，id 的分段就歧义。这个「原样透传」让 id 在日志里极度可读（一眼看出是哪个 agent、什么时候建的），代价是它不是一个「安全的键」——放进文件名、URL、SQL 里都可能出问题。

### 第五步：BaseAgent 继承时又写了一遍 name 与 role

`BaseAgent.__init__` 的写法是：

```python
super().__init__(name=name, role=role)
self.name = name
self.role = role
```

两行重复赋值。它们不影响 `id`（因为 `id` 和 `join_time` 只在父类写一次），但会掩盖一个事实：**继承链上真正需要父类的是那两行 `join_time` 与 `id` 的赋值**。任何绕过 `super().__init__` 直接写 `self.name` 的子类，都会造出一个没有 `id` 属性的对象——然后在 `__add_st_memory__` 那一步收到 `AttributeError`。

这也是为什么 `ManagerAgent` 必须老老实实 `super().__init__(...)` 再补自己的 `team` 与 `prompt_gen`：不调父类就拿不到 id。

### 第六步：id 的三个消费点都只写不读

说「三个消费点」其实不太准确——`agent_id`、`creator`、`executor` 三处都是**把 id 写进某个字段**，没有任何一处拿它反过来查东西。

- `DictAgentSTMemory` 收到 `agent_id` 后存成属性，之后 `add_new_task` 用 `task.task_id` 当外层键、`get_action_chain` 也用 `task.task_id` 取。**`agent_id` 全程没参与索引。**
- `TaskPackage(instruction=..., task_creator=self.id, task_executor=executor)`。这里还有个额外事实：`TaskPackage` 是 pydantic 模型，字段名是 `creator` 与 `executor`，而 `create_TP` 传的关键字是 `task_creator` 与 `task_executor`——**两个关键字都不匹配任何字段，会被 pydantic 静默忽略**（实测传 `TaskPackage(instruction="x", task_creator="C", task_executor="E")` 后，`creator` 与 `executor` 都是 `''`）。这是 id 在本仓里最接近「落地」的地方，而它连落地都没成功。（这属于任务包的字段契约，本页只需要记住「id 在这里被期望写进去」这个意图。）

这条观察对理解设计意图很重要：id 目前是一个**预留的区分手段**——作者想到了「同名 agent 需要区分」，把字段铺到位了，但消费侧还没接上。

### 第七步：id 一旦生成就不再重算

`id` 与 `join_time` 都只在构造时写一次。之后无论 `name` 怎么改、`role` 怎么改，`id` 都停在原地。

这带来一个好处和一个坏处。好处是 id 稳定：任何拿到 id 的地方（日志、任务包、记忆对象）都不用担心它中途变脸。坏处是 id **可能与当前状态不一致**——两个都改过名字的 agent 可能共享一个 id 前缀，而两个本同名的 agent 因为构造时刻不同而 id 不同。

代码里没有任何 setter、没有 property、没有 `__setattr__` 钩子来维持这个不变式，所以「id 不跟着改」是靠「没人去改它」这个约定维持的，不是靠机制。

### 第八步：python -O 会把这道闸整个拆掉

`assert` 是语句级断言，Python 在 `-O` 优化模式下**直接不生成这条语句的字节码**。实测：`py -3 -O -c "assert False, 'boom'; print('assert skipped')"` 会打印 `assert skipped` 并正常退出，而同一个脚本不带 `-O` 会抛 `AssertionError: boom`。

也就是说，**用 `python -O` 跑 agentlite，`name_checking` 根本不会被调用**。名字里带空格、带换行、带制表符都能顺利建出 agent，id 的前缀里就会带上空格。这条路径没有任何其他守卫兜底——`parse_action` 的正则会在之后默默匹配失败，`agent_match` 会默默返回 `False`，最后表现为「模型调不到这个成员」而不是「你名字写错了」。

用 `assert` 做参数校验在 Python 里是很常见的写法，但它把「校验强度」和「启动参数」绑在了一起。对库代码来说这是一个需要明写的边界。

### 小结：十来行代码，三个不变式

把上面八步合起来看，`ABCAgent.__init__` 维持了三个不变式：

1. **名字里没有那三个白名单字符**——由断言保证，且只在非 `-O` 模式下保证。
2. **id 的前缀等于构造时的名字**——由「只写一次」保证，改名字之后就失效。
3. **join_time 是 id 的第二段，且两者同源**——由同一个 f-string 保证，`id.endswith(str(join_time))` 恒为真。

三个不变式都被「不做」界定得很清楚：不保证唯一、不保证类型、不保证后续一致。

<figure class="wiki-viz" data-viz="agentlite-name-branches" data-kind="flow-chart" data-title="name_checking 的三个字符判定：命中即失败，三个都不命中就放行（含全角空格这条漏网路径）"></figure>

## 一次操作里数据怎么变

拿一次最普通的构造走完，`name = "WeatherAgent"`、`role` 是一句说明。

| 步 | 动作 | `name` | `role` | `join_time` | `id` | 对外可见效果 |
|---|---|---|---|---|---|---|
| 0 | 起点：类定义已加载 | — | — | — | — | 无实例 |
| 1 | 调 `__init__("WeatherAgent", role)` | 参数在栈上 | 参数在栈上 | 未求值 | 未求值 | 无 |
| 2 | `name_checking("WeatherAgent")`：扫 `" "` 未命中 | 同上 | 同上 | 同上 | 同上 | 无 |
| 3 | 扫 `"\n"` 未命中 | 同上 | 同上 | 同上 | 同上 | 无 |
| 4 | 扫 `"\t"` 未命中 → 返回 `True` | 同上 | 同上 | 同上 | 同上 | 无 |
| 5 | 断言通过，`self.name = name` | `"WeatherAgent"` | 未赋值 | 未求值 | 未求值 | 实例已有 `name` |
| 6 | `self.role = role` | 同左 | 那句话 | 未求值 | 未求值 | 实例已有 `name`/`role` |
| 7 | `self.join_time = time.time()` | 同左 | 同左 | `1797035433.5156858` | 未求值 | **挂钟读了一次** |
| 8 | `self.id = f"{name}_{join_time}"` | 同左 | 同左 | 同左 | `WeatherAgent_1797035433.5156858` | 四个字段齐了 |
| 9 | 回到 `BaseAgent`，重赋 `name`/`role` | 同值 | 同值 | **不变** | **不变** | 结果无差异 |
| 10 | `__add_st_memory__`：`DictAgentSTMemory(agent_id=self.id)` | 同左 | 同左 | 同左 | 同左 | 记忆对象里存下 id |
| 11 | `__add_inner_actions__` 拼内置动作 | 同左 | 同左 | 同左 | 同左 | 与身份无关 |

四点值得留意。

**第一，第 7 步之前实例只有两个字段。** 如果 `time.time()` 抛异常（比如被 mock 成会失败），你会得到一个有 `name`/`role`、没有 `join_time`/`id` 的半成品对象——但它不会被 `return` 出去，因为异常会把构造打断，调用方拿到的是异常而不是对象。

**第二，第 9 步两次赋值但没有副作用。** `self.name` 与 `self.role` 被写第二遍，写入的值与第一遍完全相同。真正被带过来的东西是 `join_time` 与 `id`。

**第三，第 10 步把 id 交给了记忆对象，但记忆不用它。** `DictAgentSTMemory` 的两级字典外层键是任务 id，`agent_id` 只是一个被存下来的字符串。所以这里传什么值，行为都一样——传 `"whatever"` 和传真 id 在功能上没有区别。

**第四，从第 8 步之后，这四个字段的命运就分岔了。** `name` 与 `role` 会被子类继续改写、会被 prompt 读、会被模型看见；`join_time` 与 `id` 谁也不碰，一直待着。

### 同名两次构造，id 到底撞不撞

这是最容易被「时间戳」三个字骗过去的地方。直觉是「时间戳精确到微秒，不可能撞」，实测不是：

| 构造次数 | 名字 | 得到的**不同** id 数 | 说明 |
|---|---|---|---|
| 2 次（连续两行） | `WeatherAgent` | **1** | 两行的间隔远小于时钟粒度，`time.time()` 返回同一个值 |
| 5000 次（循环，约 3.2 毫秒） | `dup` | **4 到 6** | 重复 10 轮实测，最少 4 个、最多 6 个 |
| 5000 次（每次之间插入 I/O） | `dup` | 视间隔而定 | 只有跨过粒度边界才会产生新 id |

第二行是关键：**撞 id 不是偶发事故，是这个实现的常态**。只要两次构造落在同一个时钟粒度里，`join_time` 就一模一样，f-string 拼出来的 id 也就一模一样，因为 `name` 也一样。

那为什么实际用起来没觉得有问题？因为当前代码里 id 从没被当作唯一键：记忆的键是 `task_id`，成员匹配靠 `name`，`creator`/`executor` 那两个关键字又被 pydantic 忽略了。**撞车被三层「没人真用它」挡住了**。

### 改名字之后 id 不动

构造完 `ABCAgent("before", "r")` 之后，把 `agent.name` 改成 `"after"`：`get_name()` 返回 `"after"`，`agent.id` 仍然是 `before_1797035433.5156858`。

这个行为可以一句话验证：`agent.id == old_id` 为 `True`。它不是 bug，因为 id 的定位是「出生证明」而不是「当前名片」。但它意味着三件事：

- 不能靠 id 反推当前名字；
- 不能靠名字反推 id（同一名字可能有多个 id）；
- 想让「名字与 id 前缀一致」这条不变式继续成立，就必须把 name 当成只读字段——而代码没这么要求。

<figure class="wiki-viz" data-viz="agentlite-abc-construct" data-kind="state-diff" data-title="构造前后：入参两个字段、框架补两个字段，以及两次同名构造后 id 完全相同"></figure>

## 关键取舍

### 取舍一：id 用「名字 + 时间戳」，不用 uuid

代价很直接：**同名 agent 在同一时钟粒度内构造会撞 id**，实测 5000 次只得到 4 到 6 个不同值。而且 id 不是定长的——它随名字长度变化，也随浮点 repr 的小数位数变化（整秒附近短一截）。

换成 `uuid.uuid4()` 会怎样：唯一性彻底解决，但日志里再也读不出「这是哪个 agent、什么时候建的」，排查多 agent 协作的问题时只能反查一张表。**用一个能撞但不撞车的可读标识，换掉一个必然唯一但不可读的随机串**，这是 agentlite 的选择——它显然更看重「人能看懂日志」这件事，至于唯一性，留到真需要的时候再补。

### 取舍二：用 `assert` 做入参校验，不用 `raise ValueError`

代价是**校验强度受启动参数影响**：`python -O` 下断言整条消失，非法名字畅通无阻。而且 assert 的语义定位是「内部不变式」而不是「用户输入校验」，用它拦用户输入等于借了一个不该借的工具。

换成 `if not name_checking(name): raise ValueError(...)` 会怎样：非法名字在任何运行模式下都被拦，代价是多一次分支判断（可以忽略），以及失去 `assert` 那种「这条语句是给开发者的注释」的味道。**agentlite 选了短写法**，把「名字必须是一个词」当成了开发者约定而不是运行时契约。

### 取舍三：白名单三个字符，不用 `str.isspace()`

代价是**全角空格、不换行空格、回车、垂直制表都能混进名字**，而它们在外观上与半角空格几乎无法区分。中文用户撞上的概率不低——中文输入法的空格键打出来的就是全角空格。

换成 `if any(ch.isspace() for ch in name): return False` 会怎样：所有 Unicode 空白一网打尽，包括全角空格与 `\xa0`，代价是「名字里能不能用一个特殊空白」这件事彻底没得商量——虽然现实中没人需要。**用「可能漏掉怪字符」换「绝不会误拦」，** 这个方向在参数校验里通常是反的，这里之所以能接受，是因为下游还有 `parse_action` 的正则兜底（名字必须能被 `\w+` 匹配）。

### 取舍四：name 与 id 分工，name 面向模型、id 面向记录

代价是**两套标识必须靠人维持一致**：名字改了 id 不改、id 撞了名字也救不了、两处都可能被下游读到而语义不同。而且这个分工在代码里只是约定——`agent_match` 用 `name` 比较是硬编码的选择，没有类型系统拦住你误用 id。

换成只留一个字段（要么只有 name，要么只有 id）会怎样：只有 name 的话，同名 agent 无法区分，日志里两个 `SearchAgent` 混在一起；只有 id 的话，prompt 里塞一长串 `SearchAgent_1797035433.5156858`，模型既难记也容易写错。**用两个字段各管一头，代价是必须记住「哪头用哪个」。**

## 边界与常见误解

**误解一：以为名字里真的不能有空白。** 实际只拦半角空格、换行、制表符三个字符。全角空格 `\u3000`、不换行空格 `\xa0`、回车 `\r`、垂直制表 `\v` 全部放行，实测 `name_checking("a　b")` 返回 `True`。中文输入法下的空格键打出来的正是全角空格——所以「我明明看到有空格，它却没报错」是预期行为，不是你的幻觉。

**误解二：以为 `id` 是唯一的。** 实际它只是 `name` 加一个受系统时钟粒度约束的浮点时间戳。同一个粒度窗口内构造的同名 agent，id 一字不差——实测连续两行构造就给出一模一样的 id，5000 次循环只产出 4 到 6 个不同值。当前之所以没出问题，是因为没有一处拿 id 当唯一键用。

**误解三：以为 `ABCAgent` 是抽象基类。** 实际它是普通类，没有继承 `abc.ABC`，没有 `@abstractmethod`，`__call__` 里手写 `raise NotImplementedError`。`ABCAgent("x", "y")` 能顺利实例化，只有调用时才抛异常——所以「忘了实现 `__call__`」这个错误会推迟到第一次调用才暴露。

**误解四：以为 `assert` 一定会执行。** 实际 `python -O` 会把它整条抹掉，`name_checking` 不会被调用。实测用 `py -3 -O` 跑同一段构造代码，`ABCAgent("Wiki Search Agent", "r")` 直接建出来了，`id` 就是 `'Wiki Search Agent_1797037486.2516665'`；不带 `-O` 的同一脚本则抛 `AssertionError`。

**误解五：以为 `name` 必须是字符串。** 实际 `name_checking` 的实现是 `if w in name`，行为完全由 `in` 决定：传 `None` 或整数抛 `TypeError`（错误信息是「`argument of type 'NoneType' is not iterable`」，不是那句「no white space」），传列表反而返回 `True`（`" " in ["a"]` 只是成员判断，没命中就当通过）。

**误解六：以为 `id` 里的下划线可以用来分隔名字。** 实际名字本身允许下划线（`name_checking` 不管它），`my_agent` 建出来的 id 是 `my_agent_1797035433.5196455`，`split("_")` 得到三段。想从 id 里取回名字与时间，只能用 `rsplit("_", 1)`。

**误解七：以为 `join_time` 与 `id` 会在子类里被重算。** 实际 `BaseAgent` 只重赋了 `name` 与 `role`（值还完全一样），`join_time` 与 `id` 在整条继承链上只写一次。所以 `ManagerAgent` 的 id 也来自最顶层那次赋值，`super().__init__` 一被绕过，对象就没有 id。

**误解八：以为 `agent_id` 是短期记忆的键。** 实际 `DictAgentSTMemory` 只把 `agent_id` 存成属性，两级字典的外层键是 `task.task_id`。`add_new_task` 与 `get_action_chain` 都只看任务 id——所以传什么 agent_id 进去，记忆的行为都不会变。

**误解九：以为名字只要能过断言就能被经理调用。** 实际成员调用还要求名字能被 `parse_action` 的 `^(\w+)\[(.+)\]$` 匹配。`Agent-1`、`my.agent` 这类带连字符或点号的名字能过 `name_checking`，却匹配不上这条正则，表现是成员永远调不到，而不是报错。带下划线与中文的名字没问题（`\w` 都吃）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `agentlite/agents/ABCAgent.py` | `ABCAgent` | 全页主角：一次断言 + 四个字段的赋值顺序 |
| `agentlite/agents/agent_utils.py` | `name_checking` | 三个字符的白名单扫描，返回 bool |
| `agentlite/agents/agent_utils.py` | `parse_action` | 名字的第二道约束：必须能被 `\w+` 匹配 |
| `agentlite/agents/BaseAgent.py` | `BaseAgent` | 继承时重赋 name/role、不重设 id |
| `agentlite/agents/BaseAgent.py` | `__add_st_memory__` | 把 `self.id` 交给短期记忆，成为 `agent_id` |
| `agentlite/agents/ManagerAgent.py` | `ManagerAgent` | 继承链上第三个消费者：team 与 prompt_gen |
| `agentlite/agents/ManagerAgent.py` | `create_TP` | 期望把 `self.id` 写进任务包创建者 |
| `agentlite/agents/ManagerAgent.py` | `agent_match` | 用 `name` 而不是 `id` 做成员匹配 |
| `agentlite/memory/AgentSTMemory.py` | `DictAgentSTMemory` | 收下 `agent_id` 但不用它做键 |
| `agentlite/commons/TaskPackage.py` | `TaskPackage` | `creator`/`executor` 两个字段的落点 |

## 参考

- [AgentLite 官方仓库](https://github.com/SalesforceAIResearch/AgentLite)：本文所有符号的出处，`agentlite/agents/ABCAgent.py` 与 `agentlite/agents/agent_utils.py` 覆盖了整条构造与校验路径。
- [Python 文档：time.time()](https://docs.python.org/3/library/time.html#time.time)：返回 epoch 起的浮点秒数，明确说明分辨率取决于系统时钟、且可能被系统时间调整影响——本文「时钟粒度导致 id 撞车」的依据。
- [Python 语言参考：assert 语句](https://docs.python.org/3/reference/simple_stmts.html#the-assert-statement)：明确写了「在优化模式下不生成断言代码」，这是本文「`-O` 会拆掉名字校验」的依据。
- [Python 文档：re 模块的正则语法](https://docs.python.org/3/library/re.html)：`\w` 匹配 Unicode 词字符（含下划线与汉字），解释了为什么带连字符的名字过不了 `parse_action`。

## 与主核 / AI 的关系

主核的「身份」是显式的、由存储层担保的：一个表、一行记录、一个自增 id，唯一性由索引强制，改名与改 id 是两件事。`ABCAgent` 的 id 则完全是**约定式**的——没有唯一索引、没有冲突检测、没有持久化，撞了也只影响日志可读性。

四条可以带走的工程启示：

1. **「标识」这个字段要写清它是给谁看的。** `name` 给模型和日志看，`id` 给记录看——想清楚这件事，就不会有人拿 id 去做 `==` 比较，也不会有人往 prompt 里塞时间戳。
2. **用 `assert` 校验用户输入，等于把契约的强度交给启动参数。** 库代码里凡是「错了就一定要拦住」的检查，都不该用 assert。
3. **白名单式校验要列出漏网项。** 拦了三个字符就该知道另外四个没拦；把「放行」当默认值时，中文全角空格这类「看起来一样」的字符必然成为头号 bug 来源。
4. **一个字段没被任何地方读，就说明它对下游还没生效。** `agent_id` 存进记忆却不参与索引、`task_creator` 传进去被 pydantic 忽略——这两处都是「意图已画、接线未通」，读代码时把它们和真正生效的路径分开，才不会误判系统的实际保证。
