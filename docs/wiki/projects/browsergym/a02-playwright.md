---
project: browsergym
feature: playwright
title: 任务参数覆盖与 Playwright 启动
page_type: feature
schema_version: 2
refs:
  - path: browsergym/core/src/browsergym/core/env.py
    symbols: [BrowserEnv, reset, override_property, pw_chromium_kwargs, pw_context_kwargs, resizeable_window, record_video_dir]
  - path: browsergym/core/src/browsergym/core/task.py
    symbols: [AbstractBrowserTask, OpenEndedTask]
  - path: browsergym/core/src/browsergym/core/registration.py
    symbols: [register_task, frozen_partial]
  - path: browsergym/core/src/browsergym/core/__init__.py
    symbols: [_get_global_playwright, _set_global_playwright]
  - path: browsergym/core/src/browsergym/core/chat.py
    symbols: [Chat]
  - path: browsergym/experiments/src/browsergym/experiments/loop.py
    symbols: [EnvArgs, make_env]
---

# 任务参数覆盖与 Playwright 启动

## 先讲个场景

你在跑一份 MiniWoB 基线。MiniWoB 的任务作者把视口定成 332×214，慢放定成 100 毫秒，理由写在注释里：截图会按固定比例放大，这个尺寸配上当时的视觉模型坐标映射最稳。你想做的只有一件小事——把慢放关掉。因为慢放是**每执行一个动作**都垫一段等待，一局几十步，几百局叠起来是几个小时的空转。

最直觉的做法是去改任务类里那一行 `self.slow_mo = 100`。改完你就完了：你的本地基线从此和别人的基线不是同一个环境，"你那一份 MiniWoB" 与上游定义悄悄分叉，而这个分叉不会出现在任何报告里。更糟的是，如果这个任务是注册进 gym 的、`task_kwargs` 被 `frozen_partial` 冻住了，你连改都改不动——它会直接抛一个"非法尝试覆盖冻结参数"的 `ValueError`。

正确的做法是在构造环境时传一个参数：`gym.make(..., slow_mo=0)`。环境侧收到 0，任务侧写着 100，两者都非空，于是产生一条警告日志，然后 0 生效。你要的那几个小时省下来了，警告日志则留下了证据：这一局与任务作者的定义不同，谁看到日志都能追回来。

这一页拆的就是这条链：一个值怎样从 `BrowserEnv.__init__` 的参数，经过 `reset` 里那个三行的闭包，变成 `pw.chromium.launch` 或 `browser.new_context` 的一个关键字实参。中间有两次"谁说了算"的判定、一个全局单例的副作用、以及一个只有两行代码却在两种模式下走向互斥分支的视口开关。看懂之后你会知道哪些参数是"调试旋钮"、哪些是"任务定义"，以及为什么这个项目宁愿每局打一条警告，也不肯在构造期就把覆盖值固化进任务对象。

## 一句话职责

`override_property(task, env, property)` 负责**在环境侧显式值与环境侧 `None` 之间做二选一，把结果交给 Playwright**：环境侧为 `None` 时回退任务侧字段（任务作者的默认值说了算），环境侧非 `None` 时环境值说了算，且只在任务侧也非 `None` 时打一条 `logger.warning` —— 五项浏览器参数（`viewport`、`slow_mo`、`timeout`、`locale`、`timezone_id`）全部经由它，其余启动参数（`headless`、`resizeable_window`、`record_video_dir`、两个 `pw_*_kwargs`）不参与覆盖，直接由环境侧独占。

## 机制是什么

### 它解决什么

三个具体问题，每一个都对应一类真实误用：

1. **任务定义与调试配置必须是两件事**。任务的视口、慢放、超时、地区是**难度的一部分**——WebArena 的站点按地区渲染不同语言，MiniWoB 的坐标点击依赖固定视口比例。把它们的默认值写在任务类里，是让"难度"跟着"任务"走；而调试者想临时放大视口看截图、想关掉慢放跑快一点，是另一类需求，不该污染任务定义。覆盖机制让这两类需求各有自己的位置：任务类写默认值，环境构造参数写临时覆盖。
2. **覆盖必须留痕，不能静默**。一个把 `slow_mo` 从 100 改成 0 的基线，与一个没改的基线，在"分数"上可能完全一样，但在"这一步到底等了多久"上完全不同。静默替换会让两份结果看起来可比而实际不可比。所以覆盖一旦真的盖掉了任务作者写的值，就必须有一条 `logger.warning`，内容里同时带上旧值和新值。
3. **不覆盖时不能有任何代价，也不能有任何日志**。绝大多数实验不传这五项，全部为 `None`。此时覆盖逻辑必须退化成"直接读任务字段"，一条日志都不打——否则每局五条噪声，几万局下来日志文件里全是废话。这就是 `None` 被选作哨兵值的原因：它同时表达"我没意见"和"不需要记录"。

### 它不解决什么

- **不做合并**。`viewport` 是一个整体字典，环境侧传 `{"width": 1600, "height": 900}` 就是整块替换；想只改高度不改宽度，必须自己写全两项。传 `{"width": 1600}` 不会与任务侧的 `{"height": 720}` 合并，而是让后面的 `viewport['height']` 直接抛 `KeyError`。
- **不校验覆盖值是否合法**。`slow_mo=-1`、`viewport={"width": "big"}`、`locale="xx-XX"`（不存在的地区码）都会原样往下传，直到 Playwright 自己抛错。环境侧不做白名单，也不做类型检查。
- **不允许把值"覆盖回空"**。`locale=None` 是"我没意见"，不是"把地区关掉"。想从 `en-US` 退回 Playwright 的默认地区，做不到——`None` 这个哨兵被占用之后，"显式空值"这个语义就没有位置了。
- **不覆盖 `headless`、`resizeable_window`、`record_video_dir`、`pw_chromium_kwargs`、`pw_context_kwargs`、`tags_to_mark`**。这六项在任务基类里没有对应字段，也就没有"两边都非空"的情形，它们是纯环境侧参数，构造时写死，整局不变。
- **不处理进程生命周期**。启动用到的 Playwright 实例是进程级单例，浏览器句柄由 `reset` 建、由 `close` 关；这一页只讲"怎么把参数递给 Playwright"，不讲"什么时候关"，那不是本页的边界。

### 上下游是谁

- **上游**：调用方构造 `BrowserEnv` 时给出的五项实参（评测框架侧由 `EnvArgs.make_env` 组装，手工调试时直接 `gym.make`），以及任务类的 `__init__` 里 `super().__init__(seed)` 之后覆盖的那几个字段。两条来源互不知道对方存在。
- **下游**：`_get_global_playwright()` 返回的进程级 `Playwright` 实例，以及由它派生的 `Browser`、`BrowserContext`、`Page` 三层对象。`override_property` 的输出只在这三层上落地。
- **邻居**：`Chat` 复用了 `headless` 与 `record_video_dir` 两项、外加由 `viewport["height"]` 派生的窗口高度，但它**不**读 `slow_mo`、`timeout`、`locale`、`timezone_id` 中的任何一项——聊天窗口是另一套浏览器，与任务侧的覆盖结果只有"高度"这一个数字的关联。

<figure class="wiki-viz" data-viz="ovr-branch" data-kind="flow-chart" data-title="override_property 的两层判定：env 是不是 None，task 是不是 None"></figure>

## 数据结构长什么样

### 三个来源，一张对应表

同一个名字在三处出现：`BrowserEnv` 的构造参数（存进 `self.xxx`）、任务基类 `AbstractBrowserTask.__init__` 里的字段默认值、以及 Playwright 侧某个具体参数。覆盖链就是把第一处与第二处合成一个值，再送到第三处。

| 名字 | 环境侧初值 | 任务侧默认值 | 最终落在 Playwright 的哪里 | 参与覆盖 |
|---|---|---|---|---|
| `viewport` | `None` | `{"width": 1280, "height": 720}` | `new_context(viewport=…)`；`resizeable_window` 时改走 `launch(args=[--window-size=…])` 与 `no_viewport=True`；另作 `record_video_size` 与 `Chat.chat_size` 高度 | 是 |
| `slow_mo` | `None` | `1000`（毫秒） | `launch(slow_mo=…)` | 是 |
| `timeout` | `None` | `5000`（毫秒） | `context.set_default_timeout(…)`，**不是** `launch` 的参数 | 是 |
| `locale` | `None` | `None` | `new_context(locale=…)` | 是 |
| `timezone_id` | `None` | `None` | `new_context(timezone_id=…)` | 是 |
| `tags_to_mark` | `"standard_html"` | 无此字段 | `_pre_extract(tags_to_mark=…)`，与启动无关 | 否 |
| `headless` | `True` | 无此字段 | `launch(headless=…)` 与 `Chat(headless=…)` | 否 |
| `resizeable_window` | `False` | 无此字段 | 两处互斥分叉：`args` 里的 `--window-size`，与 `new_context` 里的 `no_viewport` | 否 |
| `record_video_dir` | `None` | 无此字段 | `new_context(record_video_dir=…/"task_video")` 与 `Chat(record_video_dir=…)` | 否 |
| `pw_chromium_kwargs` | `{}` | 无此字段 | `**` 展开进 `launch` | 否 |
| `pw_context_kwargs` | `{}` | 无此字段 | `**` 展开进 `new_context` | 否 |

表格往下读有一个直接推论：**只有前五行有"两边"**。后面六行在任务基类里根本没有对应属性，`getattr(task, "headless")` 会抛 `AttributeError`，所以它们不可能走 `override_property`——这不是设计者偷懒，而是"覆盖"这个动作本身要求两个来源同时存在。

### 闭包的形状与那个被遮住的内建名

`override_property` 是定义在 `reset` 内部的嵌套函数，签名是 `(task, env, property)`。三个细节：

第一，它收的是**对象**而不是值。`env` 传的是 `self`，`task` 传的是 `self.task`，函数内部自己做 `getattr`。这意味着调用点上写的是 `override_property(self.task, self, "viewport")`——四次重复的 `self.task` 与 `self`，换来的是函数体里不需要知道具体是哪一项。

第二，第三个参数名叫 `property`，**遮住了 Python 的内建 `property` 装饰器**。在这个函数体内你无法使用内建的 `property`，也无法使用 `@property`。这段代码能跑是因为函数体只做 `getattr` 和 `repr`，但如果有人往这个闭包里加逻辑，第一个坑就是这个。

第三，它返回的是**原对象引用**，不是拷贝。`viewport` 返回的是任务侧那个字典对象本身（覆盖时是环境侧那个对象本身），随后被直接传给 `new_context(viewport=...)` 与 `record_video_size=...`，也直接参与 `Chat` 的 `chat_size` 计算。任务类如果在 `reset` 之后、启动之前改了 `self.viewport` 的内容，环境侧拿到的值会跟着变——因为两边是同一个字典。

### 两个 kwargs 字典与可变默认参数

`__init__` 里三个字典类参数的待遇不一样：

```python
self.task_kwargs = dict(**task_kwargs)
self.pw_chromium_kwargs = pw_chromium_kwargs
self.pw_context_kwargs = pw_context_kwargs
```

`task_kwargs` 被复制了一份（`dict(**task_kwargs)` 得到新字典），另外两个是**直接存引用**。而三者的默认值都是 `{}`——同一个函数默认值对象在模块加载时创建一次，被所有不传该参数的实例共享。于是有一条隐患：`env.pw_chromium_kwargs["channel"] = "chrome"` 这种写法会改到那个共享的默认字典，影响本进程里之后创建的所有 `BrowserEnv`。`task_kwargs` 因为被复制而免疫，另两个没有。这不是本页的核心机制，但它是"覆盖参数"这个话题上最容易踩的一脚。

### 任务参数的另外两半：冻结与可覆盖

`register_task` 把任务参数分成两半，用两个不同的包装器叠起来：

```python
task_entrypoint = frozen_partial(task_class, **task_kwargs)
task_entrypoint = partial(task_entrypoint, **default_task_kwargs)
```

内层 `frozen_partial` 冻结的键**不允许**在环境创建时再传，`__call__` 里做键集交集，有交集就抛 `ValueError("Illegal attempt to override frozen parameters …")`。外层 `partial` 给的是默认值，环境创建时传同名键会覆盖它（`partial` 的语义：调用时给的关键字优先）。`register_task` 还会校验两半的键没有重叠，重叠时同样抛 `ValueError`。

这条分层与 `override_property` 是**两个不同的覆盖机制**，不要混：`frozen_partial` 管的是"任务构造函数的参数"（比如 `start_url`、`task_id`），`override_property` 管的是"任务对象建好之后的那五个浏览器字段"。前者在任务对象诞生前生效，后者在诞生后生效。

<figure class="wiki-viz" data-viz="ovr-targets" data-kind="struct-layout" data-title="五项覆盖值分别落到 launch、new_context 与 set_default_timeout 的哪个槽位"></figure>

## 怎么实现的

### 第一步：`__init__` 只记参数，五项全部存成 `None`

`BrowserEnv.__init__` 的签名把十七个参数按用途分成三组，注释也很直白：前五项后面都跟着 `# will override the task's xxx`。

`self.viewport = viewport` 到 `self.timezone_id = timezone_id` 是连续五行赋值，中间没有做任何加工。构造函数不读任务对象（因为那时还没有任务对象），也不做默认值填充——这一条很重要：如果 `__init__` 里把 `None` 替换成 `{"width": 1280, "height": 720}` 之类的"合理默认"，覆盖机制就彻底失效了，因为 `None` 这个哨兵被吃掉，任务侧的默认值永远读不到。**五项必须原样保持 `None`，覆盖才有意义**。

构造期唯一的校验是 `assert tags_to_mark in ("all", "standard_html")`，五项浏览器参数一个都不校验。之后按 `use_raw_page_output` 建观察空间、把动作空间设成 `Unicode()`、六个句柄置 `None`——到构造函数结束，仍然没有任何东西被启动。

### 第二步：`reset` 里先建任务，再取五项

顺序不可交换。`reset` 先做清理（上一局的四个对象），然后 `self.task = self.task_entrypoint(seed=seed, **self.task_kwargs)` —— 这一步之后任务对象才存在，`getattr(task, "viewport")` 才有东西可读。所以五项取值必须排在建任务之后。

紧接着是闭包定义，然后是五行取值：

```python
viewport = override_property(self.task, self, "viewport")
slow_mo = override_property(self.task, self, "slow_mo")
timeout = override_property(self.task, self, "timeout")
locale = override_property(self.task, self, "locale")
timezone_id = override_property(self.task, self, "timezone_id")
```

注意这五行拿到的是**局部变量**，不是 `self.viewport` 之类的字段。这是一个刻意的设计：覆盖只在**这一局的启动过程**里生效，环境对象上的 `self.viewport` 始终是构造时传进来的那个值（可能是 `None`）。所以局中访问 `env.viewport` 得到的是"我要不要覆盖"，不是"这一局实际用的视口"。想知道实际值，只能看 `page.viewport_size`——那要等浏览器起来之后。

### 第三步：闭包的三行判定

```python
env_value = getattr(env, property)
task_value = getattr(task, property)
if env_value is None:
    return task_value
else:
    if task_value is not None:
        logger.warning(...)
    return env_value
```

四行代码，三个判断，值得逐条拆。

**第一个判断用 `is None` 而不是 `not env_value`**。这一点决定了 `slow_mo=0` 能不能生效。如果用真值判断，`0` 会被当成"没意见"，于是"把慢放关掉"这件事根本做不到——而关掉慢放恰恰是这个参数最常用的用法。`is None` 让 `0`、`""`、`{}` 都算有效值。`EnvArgs.make_env` 里 `slow_mo` 用的是 `if self.slow_mo is not None`，与这里对齐；但同一段代码里 `viewport` 用的是 `if self.viewport:`（真值判断），所以传空字典会被静默丢掉——两行相邻、判据不同，这是真实的写法不一致。

**第二个判断（`task_value is not None`）决定要不要留痕**。只有当任务侧**也**有一个值时，才说明"你盖掉了任务作者写的东西"，才值得警告。反之，如果任务侧本来就是 `None`（`locale` 与 `timezone_id` 的基类默认值就是 `None`），环境侧传值只是"第一个说话的人开口"，不构成覆盖，一条日志都不打。

**返回值是 `env_value`，且在 `else` 分支里**。这意味着当 `env_value is None` 时函数在第一个分支就 `return` 了，永远走不到警告那行。两个分支互斥，不存在"既回退又警告"的路径。

### 第四步：五项里哪几项几乎总会打警告

把任务基类的默认值代进去，结论很干脆：`viewport`、`slow_mo`、`timeout` 三项的任务侧默认值分别是 `{"width": 1280, "height": 720}`、`1000`、`5000`，**全都不是 `None`**。所以只要环境侧传了这三项中的任何一项，那一次 `reset` 就必定打一条警告。

`locale` 与 `timezone_id` 的基类默认值是 `None`，所以覆盖它们通常静默。但子类会改写这个前提：`AssistantBenchTask` 在 `super().__init__(seed)` 之后写了 `self.locale = "en-US"` 与 `self.timezone_id = "America/New_York"`，于是覆盖 AssistantBench 的这两项**会**打警告，而覆盖 `OpenEndedTask` 的不会。

这就是"五类警告"的实际形状：源码里 `logger.warning` 只出现一次，被参数化成五个属性名，所以一次 `reset` 最多产生五条，且每条的内容里带 `repr` 过的旧值与新值：

```
Overriding the task's slow_mo parameter (100 => 0). This might change the task's behaviour and difficulty.
```

这行文本值得逐字记住：它的措辞不是"配置已更新"，而是"这可能改变任务的行为与难度"。警告的语气与机制的性质是匹配的——这不是一次无害的调参，是一次对任务定义的改写。

### 第五步：警告是每局一次的，不是每次进程一次

`override_property` 定义在 `reset` 内部，五行取值也在 `reset` 内部，因此**每开一局都会重新判一次、重新打一次**。三百局评测里传了 `slow_mo=0`，日志里就是三百条同样的话。

这不是 bug，但它是运维层面的真实噪声。想压掉只能靠 logging 配置（按模块或按消息去重），代码里没有任何"只警告一次"的机制。反过来说，这也保证了日志与局数一一对应：看到三百条就是三百局，不会因为去重而漏掉计数。

### 第六步：`_get_global_playwright` 是启动的入口，也是单例

拿到五项之后，第一件事不是启动浏览器，是取 Playwright 实例：

```python
pw = _get_global_playwright()
pw.selectors.set_test_id_attribute(BROWSERGYM_ID_ATTRIBUTE)
```

`_get_global_playwright` 在包级 `__init__` 里，逻辑是"有就返回、没有就 `sync_playwright().start()` 并存进模块级全局 `_PLAYWRIGHT`"。所以整个进程里只有一个 Playwright 驱动器进程，无论你建多少个 `BrowserEnv`、跑多少局。

这个单例带来两个后果。好的一面：启动开销只在第一次 `reset` 付一次，之后每次只是 `chromium.launch`。需要注意的一面：所有环境共享同一个驱动进程，而驱动进程本身**在整份代码里没有任何 `stop()`**——`_set_global_playwright` 是唯一的写入口，`_get_global_playwright` 是唯一的读入口，没有任何地方调 `pw.stop()`。所以浏览器关掉之后，驱动器进程会活到 Python 主进程退出。

### 第七步：`set_test_id_attribute` 改的是全局选择器配置

`BROWSERGYM_ID_ATTRIBUTE` 的值是字符串 `"bid"`，注释写着 Playwright 的默认是 `"data-testid"`。这一行把 Playwright 认的"测试 id 属性"从 `data-testid` 换成 `bid`。

关键在于它挂在 `pw.selectors` 上，而这个 `pw` 是**进程级单例**。所以这不是"给这一局设一个属性"，而是"改这个进程里 Playwright 的全局行为"。同一进程里如果有别的代码在用 `page.get_by_test_id(...)` 并期望它读 `data-testid`，会被这一行悄悄改掉语义——它读的变成 `bid` 了。

这一行放在 `reset` 而不是 `__init__`，意味着只有真的开过一局才会发生；但也意味着它会在**每一局**重复执行（幂等，重复设置同一个值无害）。这是整条启动链里唯一一处副作用跑出了环境边界。

### 第八步：`args` 列表的构造与那次 `None` 过滤

启动参数的构造用了"先塞 `None` 再过滤"的写法：

```python
args = [
    f"--window-size={viewport['width']},{viewport['height']}" if self.resizeable_window else None,
    "--disable-features=OverlayScrollbars,ExtendedOverlayScrollbars",
]
args = [arg for arg in args if arg is not None]
```

第一个元素是条件表达式，`resizeable_window` 为假时是 `None`；第二个元素常驻，注释说明原因是"否则截图看不到滚动条"。随后那次列表推导把 `None` 摘掉，最终 `args` 的长度是 1 或 2。

两个注意点。**第一，`viewport['width']` 的读取没有保护**：如果任务子类把 `viewport` 设成 `None`（基类不会，但子类可以），`resizeable_window=True` 时这里会抛 `TypeError: 'NoneType' object is not subscriptable`，而且抛在浏览器启动之前，此时 `self.task` 已建、`self.browser` 还是 `None`——正好落在"半个世界"那个状态里。**第二，这条 `--window-size` 用的宽度与后面 `new_context` 用的是同一个 `viewport` 字典**，两条通路互斥但共享数据源，所以尺寸上不会打架，只是生效的机制完全不同。

`--disable-features=OverlayScrollbars,ExtendedOverlayScrollbars` 与后面的 `ignore_default_args=["--hide-scrollbars"]` 是一对：Playwright 默认会给 Chromium 加 `--hide-scrollbars`，browsergym 必须把这个默认参数摘掉，再自己关掉覆盖式滚动条，截图里才看得见滚动条。这两处任缺一个，另一处就白写。

### 第九步：`launch` 的四个显式参数与 `**pw_chromium_kwargs`

```python
self.browser = pw.chromium.launch(
    headless=self.headless,
    slow_mo=slow_mo,
    args=args,
    ignore_default_args=["--hide-scrollbars"],
    **self.pw_chromium_kwargs,
)
```

五个位置上四个是显式关键字，`slow_mo` 就是第三步算出来的那个值（可能来自任务侧的 1000，也可能来自环境侧的 0）。源码注释在这里写了一句"will raise an Exception if above args are overriden"——这是准确的：`**` 展开如果带上同名键，Python 在函数调用层就抛 `TypeError: got multiple values for keyword argument 'headless'`，与浏览器一点关系都没有。

所以 `pw_chromium_kwargs` 的合法用途只有"补上没被列出的参数"：`channel`、`executable_path`、`proxy`、`downloads_path`、`devtools`。想在里面覆盖 `headless` 或 `slow_mo`，得到的错误信息完全不指向真实原因——这是本页最容易误导人的一处。

`headless` 在这里的语义还要多说一句：它不参与覆盖，但它**影响视口**——无头模式下没有真实窗口的边框与标题栏，可视区尺寸与有头模式不同。这就是构造函数 docstring 里对 `headless` 的那句提示与五项覆盖参数的提示措辞相似的原因：它们都"可能改变任务行为与难度"，只是 `headless` 连"两边"都没有。

### 第十步：`new_context` 里的四项落点与一处视口分叉

```python
self.context = self.browser.new_context(
    no_viewport=True if self.resizeable_window else None,
    viewport=viewport if not self.resizeable_window else None,
    record_video_dir=Path(self.record_video_dir) / "task_video" if self.record_video_dir else None,
    record_video_size=viewport,
    locale=locale,
    timezone_id=timezone_id,
    **self.pw_context_kwargs,
)
```

五项覆盖参数里有三项落在这一行：`viewport`、`locale`、`timezone_id`。

`locale` 与 `timezone_id` 最好理解：它们只在这里出现一次，设完之后整局不可改。它们是"任务难度"的一部分——不同地区的站点会渲染不同语言与不同货币格式，所以它们要参与覆盖、也值得一条警告。

`viewport` 的落点则分叉了，而且分叉出的两条路是**互斥**的：

- `resizeable_window=False`（默认）：`new_context` 收到 `viewport=viewport`、`no_viewport=None`。此时视口被上下文锁死成这个尺寸。
- `resizeable_window=True`：`new_context` 收到 `viewport=None`、`no_viewport=True`。此时"锁视口"被关掉，真正决定初始尺寸的是 `launch` 那条 `--window-size=宽,高`。

两条路用的是同一个 `viewport` 变量，所以最终尺寸一致，但机制完全不同：一条是上下文级锁，一条是窗口级参数。这也解释了一个容易被误判的现象——`resizeable_window=True` 时视口可以被用户拖动改变，而 `record_video_size` 仍然取那个固定的 `viewport`，于是录像尺寸与真实可视区可能不一致。

`record_video_dir` 是纯环境侧参数，但它在这里参与了一件事：目录被拼成 `Path(self.record_video_dir) / "task_video"`。`Chat` 那边拼的是 `"chat_video"`，两个子目录平级分开——这就是 `info["chat"]["recording_file"]` 那个嵌套字典的由来。注意 `Path(...)` 的拼接发生在 `reset` 里，所以同一个 `record_video_dir` 传两次会覆盖同一批文件。

`**self.pw_context_kwargs` 排最后，规则与 `launch` 那边完全一样：撞名即 `TypeError`。`EnvArgs.make_env` 里把 `storage_state` 塞进这个字典（`extra_kwargs["pw_context_kwargs"] = {"storage_state": self.storage_state}`），这是它的典型用法——用一个没被显式列出的 Playwright 参数注入登录态。

### 第十一步：`timeout` 为什么单独一行，而不是塞进 `new_context`

```python
self.context.set_default_timeout(timeout)
```

`timeout` 是五项里唯一**不作为构造参数**出现的一项。`browser.new_context` 没有 `timeout` 这个参数（它的超时家族是 `timeout` 之外的东西），默认超时是上下文对象上的一个**可写状态**，只能通过 `set_default_timeout` 设置。

这一行的影响面比想象中大：它设的是**这个上下文**的默认超时，此后所有没显式传 `timeout` 的 Playwright 调用都用它——`click`、`fill`、`goto`、`wait_for_selector` 全部算在内。所以把环境侧的 `timeout` 从 5000 调到 30000，不是"多等 25 秒"，而是"整局所有等待的天花板都抬到 30 秒"。一个本该在 5 秒内失败的 `click`，现在会卡满 30 秒才报错；一局十步全卡，就是五分钟。

反过来说，任务作者把 `timeout` 定成 10000（WebArena 就是），也是同样的逻辑：站点慢，需要更长的等待天花板。这也解释了为什么它必须参与覆盖——它是难度的一部分。

注意 `set_default_timeout` 也不在 `**pw_context_kwargs` 能覆盖的范围里（它在 `new_context` 返回之后才调），所以想改超时，唯一的入口就是这五项覆盖。

### 第十二步：`Chat` 只继承两个环境侧参数加一个派生数字

```python
self.chat = Chat(
    headless=self.headless,
    chat_size=(500, max(viewport["height"], 800)),
    record_video_dir=self.record_video_dir,
)
```

三个参数，没有一个来自 `override_property` 的输出，全是环境侧字段——但 `chat_size` 的高度用了覆盖后的 `viewport["height"]`，取 `max(..., 800)` 保底。

这带来一个直接后果：**`locale`、`timezone_id`、`slow_mo`、`timeout` 四项对聊天窗口完全无效**。`Chat.__init__` 里 `pw.chromium.launch(headless=headless, args=[f"--window-size={chat_size[0]},{chat_size[1]}"])` 与 `new_context(no_viewport=True, record_video_dir=..., record_video_size=...)` 都没有地区、时区、默认超时。所以给任务设了 `locale="de-DE"`，聊天窗口仍然是 Playwright 默认地区；任务页的慢放是 0，聊天页的交互也不受影响。两套浏览器各自独立，覆盖只作用于其中一套。

`Chat` 的窗口尺寸走 `--window-size` 且上下文用 `no_viewport=True`，这与任务侧的 `resizeable_window=True` 分支是同一套写法——差别在于聊天窗口永远走这条路，没有分叉。

### 第十三步：`EnvArgs.make_env` 在这条链上的位置

评测框架不直接调 `BrowserEnv`，它先造 `EnvArgs`，再由 `make_env` 组装关键字：

```python
if self.record_video:
    extra_kwargs["record_video_dir"] = exp_dir
if self.viewport:
    extra_kwargs["viewport"] = self.viewport
if self.slow_mo is not None:
    extra_kwargs["slow_mo"] = self.slow_mo
if self.storage_state:
    extra_kwargs["pw_context_kwargs"] = {"storage_state": self.storage_state}
```

然后 `gym.make(..., **extra_kwargs)`。三个观察：

**第一，`EnvArgs` 只有 `viewport` 与 `slow_mo` 两个覆盖口**，没有 `timeout`、`locale`、`timezone_id` 的字段。也就是说走评测框架这条路，五项覆盖里你只能用上两项；想调另外三项，必须绕开 `EnvArgs` 直接构造 `BrowserEnv`。这是"框架层暴露面小于环境层"的一个实例。

**第二，`if self.viewport:` 与 `if self.slow_mo is not None:` 判据不一致**。`slow_mo=0` 能穿过（`0 is not None` 为真），而 `viewport={}` 会被丢掉（空字典为假）。前者是有意的（关慢放是常见需求），后者大概是无意的，但结果相反：一个"想用空视口"的调用会被静默忽略。

**第三，`pw_context_kwargs` 在这里是整块替换，不是合并**。设了 `storage_state` 就把这个字典整个赋成 `{"storage_state": ...}`，如果调用方本来还想通过别的路径往里塞键，会被这一行盖掉。

`default_task_kwargs` 那条路径（`extra_kwargs["task_kwargs"]`）走的是 `partial` 的覆盖，与五项浏览器参数完全无关——它改的是任务构造参数，不是任务字段。

<figure class="wiki-viz" data-viz="launch-matrix" data-kind="matrix-grid" data-title="resizeable_window 与 record_video_dir 的四格组合，以及每格里 launch 与 new_context 各收到什么"></figure>

## 一次操作里数据怎么变

拿一次具体的开局走完：任务是一个 MiniWoB 子类（`viewport` 332×214、`slow_mo` 100、`timeout` 5000，`locale` 与 `timezone_id` 未改写所以是 `None`），环境侧传 `viewport={"width": 1600, "height": 900}`、`slow_mo=0`、`timeout=30000`、`locale="de-DE"`、`timezone_id="Europe/Berlin"`，`resizeable_window=False`、`record_video_dir=None`。

| 步 | 发生了什么 | `viewport` | `slow_mo` | `timeout` | `locale` | 警告数 |
|---|---|---|---|---|---|---|
| 0 | 构造 `BrowserEnv`，五项存成传入值 | `{1600,900}` | `0` | `30000` | `"de-DE"` | 0 |
| 1 | `reset` 建任务，任务 `__init__` 写入自己的默认值 | 任务侧 `{332,214}` | 任务侧 `100` | 任务侧 `5000` | 任务侧 `None` | 0 |
| 2 | `override_property(…, "viewport")` | **`{1600,900}` 生效** | — | — | — | **1** |
| 3 | `override_property(…, "slow_mo")` | — | **`0` 生效** | — | — | **2** |
| 4 | `override_property(…, "timeout")` | — | — | **`30000` 生效** | — | **3** |
| 5 | `override_property(…, "locale")` | — | — | — | **`"de-DE"` 生效，静默** | 3 |
| 6 | `override_property(…, "timezone_id")` | — | — | — | — | 3（同样静默） |
| 7 | `pw.chromium.launch(headless, slow_mo=0, args=[…])` | — | 落地 | — | — | 3 |
| 8 | `new_context(viewport={1600,900}, locale="de-DE", timezone_id="Europe/Berlin")` | 落地 | — | — | 落地 | 3 |
| 9 | `set_default_timeout(30000)` | — | — | 落地 | — | 3 |
| 10 | `Chat(chat_size=(500, max(900, 800)))` | 高度派生 | — | — | — | 3 |

这张表要横着读，也要竖着读。横着读是"一个值走了几站"：`slow_mo` 从 `__init__` 的参数到 `launch` 的关键字只隔了两次赋值和一次 `getattr`，中间没有类型转换、没有单位换算（毫秒进、毫秒出）。竖着读是"每一站谁被填上了"：第 1 步之前，环境侧的五行与任务侧的五行各自独立、互不知晓；第 6 步结束时，五个局部变量全部有值，环境的 `self.xxx` 一个都没变。所以"覆盖"这件事在数据层面的真实含义不是"改了一个字段"，而是"算出了五个局部变量"。

三处值得盯住。

**第 2 到第 4 步各产生一条警告，第 5、6 步不产生**。原因就是第四步讲的"任务侧是不是 `None`"。同样是"覆盖成功"，`viewport` 有日志、`locale` 没有，差别不在覆盖本身，而在任务作者有没有为那一项写下默认值。

**第 7 步的 `args` 只有一项**。因为是 `resizeable_window=False`，`--window-size` 那个条件表达式给的是 `None`，被过滤掉了；`args` 里只剩 `--disable-features=...`。视口的真正落点在第八步的 `new_context`。如果把 `resizeable_window` 翻成 `True`，第 7 步的 `args` 变成两项、第 8 步的 `viewport` 变成 `None` 且 `no_viewport=True`，两条路互换。

**第 10 步的高度是派生的**。`chat_size` 的第二项是 `max(viewport["height"], 800)`，覆盖后的 900 大于保底的 800，所以聊天窗口高度是 900；如果覆盖值是 `{"width": 1600, "height": 600}`，聊天窗口仍是 800。这说明"覆盖视口"会连带影响聊天窗口的高度，但只在一个方向上（高于 800 才跟）。

### 如果任务侧那一项是 `None`，同一张表长什么样

把任务换成一个不改 `locale` 的普通任务，其余不变：第 5、6 步的判定走的是同一个分支（`env_value` 非 `None` 所以用环境值），但 `task_value is None` 让警告那行被跳过。表里的"警告数"从第 5 步起就不再增长。

这条差异的实用价值在于**读日志**：如果你看到 `locale` 的覆盖警告，说明这个任务类自己定义过地区，你确实改动了它的难度；如果没看到，说明你只是第一次给这个任务指定地区。同一个参数、同一次覆盖，语义强度不同。

## 关键取舍

### 取舍一：用 `None` 当"我没意见"的哨兵，而不是加一个开关

放弃的是"显式空值"这个语义。`locale=None` 无法表达"把地区关掉、用 Playwright 默认"，因为它已经被占用来表达"不覆盖"。想要那个语义，只能用别的手段（比如传一个 Playwright 也认的默认值，或者干脆改任务类）。

换来的是调用侧的极简：想覆盖就传值，不想覆盖就不传（默认就是 `None`），不需要 `use_defaults=True` 之类的布尔开关，也不需要区分"传了 `None`"与"没传"——在 Python 的函数签名里这两件事本来就没法区分（除非用哨兵对象或 `**kwargs`）。**这是用一次语义让位，换掉一整类调用方的样板代码**。

### 取舍二：覆盖只做整值替换，不做字段级合并

放弃的是"只改一项"的能力。视口是一个 `{"width", "height"}` 字典，想只调宽度必须把高度也写全；写一半会让后面的 `viewport['height']` 抛 `KeyError`，而且抛在 `launch` 之前——此时 `self.task` 已建、`self.browser` 还是 `None`。

换来的是判定逻辑只有三行。如果支持合并，就得回答一串问题：字典怎么递归？列表要不要合并？`None` 在子字段里是"删掉这一项"还是"用任务侧的值"？每一个问题都会往 `override_property` 里塞分支，而它现在的全部价值就是"能一眼看完"。**在一个只服务五项参数的机制上加通用合并，是拿可读性换一个几乎没人需要的灵活性**。

### 取舍三：警告而不是异常

放弃的是"强制纠错"。覆盖一个任务作者明确定义过的 `slow_mo`，可能让一份基线不可比，但环境不会拦你，只会打一行 `logger.warning`。如果 logging 没配 `WARNING` 级别以上，这行甚至会消失。

换来的是调试不被打断。这五项参数的存在意义就是"临时调一下看看"——如果 `gym.make(..., slow_mo=0)` 直接抛"你正在改变任务难度"，那调参这件事就没法做了。警告的位置是精心选的：它不阻止你，但它出现在日志里，让"这一局与默认不同"成为一个可检索的事实。**这是"默认放行 + 留痕"而不是"默认拒绝"**，判断依据是这五项参数的合法用途本来就是调试。

### 取舍四：把 `pw_*_kwargs` 排在显式参数之后

放弃的是"用逃生舱覆盖一切"的能力。`headless`、`slow_mo`、`args`、`ignore_default_args` 四个已经被显式写在 `launch` 调用里，`viewport`、`no_viewport`、`record_video_*`、`locale`、`timezone_id` 五个已经写在 `new_context` 里，从两个 kwargs 字典里传同名键会得到一个 Python 层的 `TypeError`。

换来的是"哪些参数是 browsergym 自己管的"这件事在语法上就是明确的。如果反过来让 `**kwargs` 排在前面（技术上做不到，`**` 只能在最后），或者先合并字典再展开，那么 `headless` 就有了两个来源、`viewport` 有了两个来源，覆盖链会立刻退化成三层不确定。**这条取舍的实质是把"扩展点"与"契约面"用语言机制隔开**：逃生舱只能加新参数，不能改已有参数。

### 取舍五：五项参数在 `reset` 里算，不在 `__init__` 里算

放弃的是"构造后就能读到生效值"。`env.viewport` 永远是构造时传的那个（可能是 `None`），想知道这一局实际用了什么，得等浏览器起来后读 `page.viewport_size`，或者从日志里反推。

换来的是"任务对象可以晚于环境对象存在"。`__init__` 时还没有任务，`getattr(task, "viewport")` 无从谈起；只有把取值推到 `reset` 里、推到"任务已建"之后，覆盖链才成立。顺带的好处是每局都重新判一次——如果任务类在 `setup` 之外动态改了 `self.viewport`（少见但允许），下一局会读到新值。**这是"参数解析必须发生在两个来源都存在之后"这条约束的直接结果**，不是可以随便挪的写法。

## 边界与常见误解

**误解一：以为 `timeout` 会传给 `launch` 或 `new_context`。** 它两个都不进。`timeout` 的唯一落点是 `context.set_default_timeout(timeout)`，设的是上下文对象的默认超时状态。所以它不能被 `pw_context_kwargs` 覆盖（那一行在 `new_context` 返回之后才执行），也不影响已创建页面的已有超时。派生后果是：调大它抬的是**整局所有 Playwright 等待**的天花板，不是某一次调用的上限。

**误解二：以为环境侧传 `None` 等于"把这一项设成空"。** `None` 是"我没意见"，会回退到任务侧的值。想用环境侧把 `locale` 关回 Playwright 默认，做不到——哨兵已经被占用。同理 `viewport=None` 不会给出"没有视口"，而是拿到任务侧的 1280×720。

**误解三：以为覆盖警告每次进程只打一次。** `override_property` 定义在 `reset` 内部，每局都重新判定、重新 `logger.warning`。三百局传了 `slow_mo=0` 就是三百条。想去重只能靠 logging 配置，代码里没有任何一次性机制。

**误解四：以为 `pw_chromium_kwargs` 能改 `headless`。** 不能。`headless`、`slow_mo`、`args`、`ignore_default_args` 已经显式写在 `launch` 调用里，再从 `**self.pw_chromium_kwargs` 展开同名键，得到的是 `TypeError: got multiple values for keyword argument`，错误信息完全不指向浏览器，也不指向覆盖机制。`pw_context_kwargs` 同理，撞的是 `viewport`、`no_viewport`、`record_video_dir`、`record_video_size`、`locale`、`timezone_id` 六项。

**误解五：以为 `env.viewport` 是这一局生效的视口。** 它只是"要不要覆盖"的输入。`reset` 里算出来的值是局部变量，用完就丢；`self.viewport` 从头到尾没被改写。要拿生效值，只能在浏览器起来之后读 `page.viewport_size`（`resizeable_window=True` 时它可能返回 `None`，那时得读 `window.innerWidth`）。

**误解六：以为五项覆盖对所有任务类都同样"有声音"。** `viewport`、`slow_mo`、`timeout` 因为基类默认值非 `None`，覆盖必打警告；`locale`、`timezone_id` 默认是 `None`，覆盖静默——除非子类改写过它们（`AssistantBenchTask` 写了 `en-US` 与 `America/New_York`，那两个就会响）。判据是"任务侧是不是 `None`"，不是"环境侧是不是传了值"。

**误解七：以为 `resizeable_window` 只是一个窗口装饰开关。** 它把 `viewport` 的落点整体搬到另一条路上：`args` 里加 `--window-size`、`new_context` 里 `viewport` 传 `None` 且 `no_viewport=True`。此时视口可以被用户拖动改变，而 `record_video_size` 仍然取固定的 `viewport`，两者可能不一致。另外 `viewport` 若被任务子类设成 `None`，`args` 那次下标读取会在启动前抛 `TypeError`。

**误解八：以为走 `EnvArgs` 能覆盖全部五项。** `EnvArgs` 只有 `viewport` 与 `slow_mo` 两个字段，另外三项连字段都没有。想在评测框架里改 `timeout`、`locale`、`timezone_id`，只能绕开 `make_env` 直接构造 `BrowserEnv`，或者走 `task_kwargs` 去改任务侧的默认值——后者改的是"任务定义"，会与"环境覆盖"完全不同的语义。

**误解九：以为 `set_test_id_attribute` 是这一局私有的设置。** 它改的是 `pw.selectors` 上的全局配置，而 `pw` 是进程级单例。同一进程里的其他 Playwright 使用者会跟着变。同时注意这份代码里没有任何 `pw.stop()`，驱动器进程活到主进程退出。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.__init__` | 五项参数原样存成 `None`（保持哨兵），`task_kwargs` 复制、两个 kwargs 存引用 |
| `browsergym/core/src/browsergym/core/env.py` | `reset` | 建任务、定义闭包、五行取值、起全局 Playwright、launch、new_context、set_default_timeout |
| `browsergym/core/src/browsergym/core/env.py` | `override_property` | 三行判定：`env` 为 `None` 回退 `task`，两边都非 `None` 才 `logger.warning` |
| `browsergym/core/src/browsergym/core/env.py` | `resizeable_window` | 视口两条互斥通路的开关，同时决定 `args` 与 `no_viewport` |
| `browsergym/core/src/browsergym/core/env.py` | `record_video_dir` | 拼成 `task_video` 子目录传给上下文，原值另传给 `Chat` |
| `browsergym/core/src/browsergym/core/env.py` | `pw_chromium_kwargs` | 展开进 `launch`，撞显式参数即 `TypeError` |
| `browsergym/core/src/browsergym/core/env.py` | `pw_context_kwargs` | 展开进 `new_context`，承载 `storage_state` 这类额外参数 |
| `browsergym/core/src/browsergym/core/task.py` | `AbstractBrowserTask` | 五项字段的默认值：`viewport` 1280×720、`slow_mo` 1000、`timeout` 5000、`locale` 与 `timezone_id` 为 `None` |
| `browsergym/core/src/browsergym/core/task.py` | `OpenEndedTask` | 子类构造签名带 `start_url`/`goal`，但不改写五项字段 |
| `browsergym/core/src/browsergym/core/registration.py` | `register_task` | 冻结参数与默认参数分成两半，并校验两者键不重叠 |
| `browsergym/core/src/browsergym/core/registration.py` | `frozen_partial` | 冻结键在环境创建时被传即抛 `ValueError` |
| `browsergym/core/src/browsergym/core/__init__.py` | `_get_global_playwright` | 惰性启动进程级 Playwright 单例，是启动链的唯一入口 |
| `browsergym/core/src/browsergym/core/__init__.py` | `_set_global_playwright` | 全局单例的唯一写入口，代码里没有对应的 `stop` |
| `browsergym/core/src/browsergym/core/chat.py` | `Chat` | 只继承 `headless` 与 `record_video_dir`，外加由 `viewport` 高度派生的窗口高度 |
| `browsergym/experiments/src/browsergym/experiments/loop.py` | `EnvArgs` | 只有 `viewport` 与 `slow_mo` 两个覆盖字段，判据一真一假不同 |
| `browsergym/experiments/src/browsergym/experiments/loop.py` | `make_env` | 把 `EnvArgs` 组装成 `gym.make` 的关键字，`pw_context_kwargs` 整块替换 |

## 参考

- [BrowserGym 官方仓库](https://github.com/ServiceNow/BrowserGym)：`browsergym/core/src/browsergym/core/env.py` 的 `reset` 与 `override_property` 是本页全部结论的出处，`task.py` 提供五项默认值。
- [Playwright Python 的 Browser 类](https://playwright.dev/python/docs/api/class-browser)：`launch` 接受的 `headless`、`slow_mo`、`args`、`ignore_default_args` 各参数语义，以及"重复关键字会抛错"这一层 Python 行为的前提。
- [Playwright Python 的 BrowserContext 类](https://playwright.dev/python/docs/api/class-browsercontext)：`new_context` 的 `viewport`/`no_viewport`/`record_video_size`/`locale`/`timezone_id` 各项，以及 `set_default_timeout` 的作用范围。
- [Playwright Python 的 Selectors 类](https://playwright.dev/python/docs/api/class-selectors)：`set_test_id_attribute` 的全局语义，对应本页第七步那次"副作用跑出环境边界"。

## 与主核 / AI 的关系

主核里没有"浏览器"，但有同构的问题：一份配置有几个来源、谁覆盖谁、覆盖了要不要留痕。对照这一页，五条工程启示：

1. **"没意见"必须有专门的表示，不能借用"空值"。** 这里用 `None`，代价是失去了"显式设为空"的表达力。凡是设计多来源配置的地方，都要先回答"三层来源里，中间那层怎么表示弃权"，再回答其余问题。用空字符串、用 `0`、用缺键当弃权，都会在某个具体值上咬人——`slow_mo=0` 就是那个具体值。
2. **覆盖的留痕条件应该由"被覆盖方是否表过态"决定，而不是"是否发生了覆盖"。** 这里的判据是 `task_value is not None`：只有任务作者写过默认值，才值得警告。把判据写成"环境侧传了值就警告"，会让正常用法淹没在日志里。
3. **可变的默认参数要么复制要么禁用。** 同一个类里 `task_kwargs` 被 `dict(**task_kwargs)` 复制、`pw_chromium_kwargs` 被直接存引用，而三者的默认值都是同一个共享 `{}`。这种不一致不会立刻出错，但它是"改了一个实例、影响了所有实例"这类 bug 的标准来源。
4. **扩展点与契约面要用语言机制隔开，而不是靠文档。** `**kwargs` 排在显式参数之后，让"改已有参数"在语法层就失败，比在文档里写"请勿覆盖 headless"可靠得多。主核里凡是"预留的额外参数字典"，都该问一句：撞名时会发生什么。
5. **进程级单例上的写操作要当作全局副作用对待。** `set_test_id_attribute` 只有一行，改动却是整个进程的。凡是"单例 + setter"的组合，都值得在调用点上留一句注释说明它跑出了谁的边界——这里那句注释写在 `reset` 里，是对的。
