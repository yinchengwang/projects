---
project: browsergym
feature: browser-env-reset
title: BrowserEnv 的 reset 与 close 生命周期
page_type: feature
schema_version: 2
refs:
  - path: browsergym/core/src/browsergym/core/env.py
    symbols: [BrowserEnv, reset, close, post_step, _get_obs]
  - path: browsergym/core/src/browsergym/core/task.py
    symbols: [AbstractBrowserTask, OpenEndedTask, setup, teardown]
  - path: browsergym/core/src/browsergym/core/chat.py
    symbols: [Chat, add_message, wait_for_user_message]
  - path: browsergym/core/src/browsergym/core/action/highlevel.py
    symbols: [HighLevelActionSet, to_python_code]
  - path: browsergym/core/src/browsergym/core/constants.py
    symbols: [BROWSERGYM_ID_ATTRIBUTE, EXTRACT_OBS_MAX_TRIES]
---

# BrowserEnv 的 reset 与 close 生命周期

## 先讲个场景

你要跑一次基线：一百个网页任务，三个 agent，每个组合一局，总共三百局。第一晚跑完，机器没崩，但你随手敲了 `ps` 看了一眼，发现前面还挂着几十个 Chromium 进程。`free` 显示内存被吃到换页，第二晚跑到第四十局左右，系统直接把 Python 主进程 OOM 掉了。

事后复盘，问题不在任何一个任务，也不在任何一次动作，而在两行代码上：`reset` 建出来的东西，`close` 有没有一件不落地拆掉。网页任务环境比普通的 Gym 环境重得多——一局不只是几个 numpy 数组，而是一个真实的 Chromium 浏览器进程、一个浏览器上下文、若干个页面，还有一个**独立的、专供聊天窗口使用的第二套浏览器**。这些对象全都握在 Python 进程里，全都不会因为 agent 那一局跑完就自己消失。少关一个上下文，进程就多留一份；`close` 里漏了 chat，每一局漏一个浏览器，三百局就是三百个浏览器。

这件事之所以容易错，是因为 Gymnasium 对环境的约定薄得出奇：它就认三个方法，`reset` 开一局、`step` 走一步、`close` 收尾。它不规定你在 `reset` 里建了什么，也不检查你 `close` 里少关了谁。框架把整个"世界"的生存期管理全部下放给了环境的实现者，而 browsergym 的 `BrowserEnv` 恰好是那种"一局等于一整个浏览器世界"的环境，于是 `reset` 和 `close` 这两个方法就成了整个项目里唯一负责进程与资源生死的两段代码。

这一页要拆的就是这两段，外加夹在中间的 `step`、`post_step` 如何嵌进这条生命周期：`reset` 的清理分支为什么先 `context.close()` 后 `chat.close()`，而 `close()` 里顺序恰好反过来；为什么 `reset` 里几乎每一步都能抛异常，而抛了之后下一个 `reset` 还能收拾干净；为什么 `close()` 会把四个句柄置成 `None`，却偏偏漏掉了 `page` 和 `page_history`。看懂这些，你在写自己的浏览器 agent 环境时就不会在第三百局上踩到同一个坑。

## 一句话职责

`reset(seed)` 负责**拆掉上一局、用 seed 建一个新任务、按"env 覆盖 task"决定五项浏览器参数、启动任务浏览器与聊天浏览器、跑 `task.setup` 拿到目标、把目标灌进聊天窗口、等 DOM 稳定、修正活动页、取出首帧观察**；`close()` 负责**按 task、chat、context、browser 的顺序关闭并把四个句柄置 `None`**——前者是"世界的诞生"，后者是"世界的注销"，两者之间不允许有别人插手资源。

## 机制是什么

### 它解决什么

四个具体问题，每一个都对应一类真实故障：

1. **跨局污染**。同一局里 agent 登录过某个站点、页面写过 localStorage、浏览器留了 cookie，如果下一局复用同一个 `BrowserContext`，新任务一开始就带着上一局的登录态和历史记录——分数会莫名其妙地变高，而且不可复现。`reset` 每次 `pw.chromium.launch` + `browser.new_context`，等于把整个浏览器世界推倒重建，从结构上消灭这类污染，不去做逐项清理。
2. **随机性的唯一来源**。任务的可复现性完全建立在 `seed` 上：`AbstractBrowserTask.__init__` 只收一个 `seed`，用它建一个 `np.random.RandomState(seed)` 挂在 `self.random` 上，任务在 `setup` 里怎么洗牌、怎么抽题全部从这颗种子长出来。同时 `reset` 里紧跟着一句 `self.np_random = None`，把 Gymnasium 侧那条独立的随机流掐掉，避免"环境自己也有一个随机源"这种双头随机。
3. **任务作者的接口最小化**。任务类只需要实现 `setup(page)` 和 `validate(page, chat_messages)` 两个抽象方法，浏览器怎么启动、视口多大、慢放多少、超时多久、地区与语言怎么设，全部由基类的五个默认字段加环境的覆盖逻辑决定。任务作者不需要 import Playwright，也不需要知道有几种浏览器。
4. **交互式调试需要第二个窗口**。聊天窗口必须是**独立浏览器**，不是任务页上的一个浮层。原因是任务页随时可能被导航、被弹窗覆盖、被 `iframe` 撑满，而聊天是"人和 agent 之间的旁白通道"，它必须永远可见、永远可点。这也直接解释了为什么 `close()` 里要关两个浏览器而不是一个。

### 它不解决什么

- **不保证浏览器进程一定被回收**。`BrowserEnv` 没有 `__del__`，也没有 `atexit` 钩子。如果调用方在 `reset` 之后直接让进程退出，Chromium 子进程会变成孤儿，只能等 Playwright 自己的驱动进程超时清理。资源回收的唯一入口是显式调用 `close()`。
- **不负责 `step` 的语义**。`reset` 只保证"开局那一刻"的状态；动作怎么解析、代码怎么执行、奖励怎么算，全在 `step`/`post_step` 与任务子类里。`reset` 不校验任何动作空间约束。
- **不清 `page_history`**。这个字典在 `__init__` 里建一次，`reset` 从不重置它，`close()` 也不碰它。它是唯一一个跨局累积的结构，下一页（活动页追踪）专门讲它的语义，这里只点出这个事实。
- **不处理"半个世界"**。如果 `reset` 在启动浏览器之后就抛了（比如任务 `setup` 里报错），回收责任落到**下一次** `reset` 的清理分支上——那段分支的判据只有一个 `if self.task:`。它对"四个对象都已建成"这种最常见的中断点恰好成立（原因见第二步），但对"任务已建、Chat 还没建"这种更早的中断点不成立。

### 上下游是谁

- **上游**：`gym.make` 造出 `BrowserEnv` 实例后，由评测循环（`ExpArgs.run`）负责按 episode 调 `reset`、按 step 调 `step`、在 `finally` 里调 `close`。环境本身不知道自己在被谁驱动。
- **下游**：`Playwright` 的 `Browser`/`BrowserContext`/`Page` 三层对象，以及 `Chat`（自己再起一套同样的三层）。`reset` 是这两套对象**唯一**的创建点。
- **邻居**：`observation` 模块的 `_pre_extract`/`_post_extract` 与 `action.base.execute_python_code` 都由 `_get_obs` 与 `step` 在拥有有效 `page` 的前提下调用；`action.highlevel.HighLevelActionSet` 提供默认的 `action_mapping`，它在模块导入时就被实例化。

<figure class="wiki-viz" data-viz="env-reset-steps" data-kind="step-machine" data-title="reset 从 teardown 旧任务到返回首帧 obs 的推进：每步只建或只关一样东西"></figure>

## 数据结构长什么样

### 六个句柄与一个字典

`BrowserEnv` 在 `__init__` 末尾把它们全部设成空值，这是"构造不碰浏览器"这条纪律的直接体现：

| 字段 | 类型 | `__init__` 初值 | `reset` 之后 | `close` 之后 |
|---|---|---|---|---|
| `self.task` | `AbstractBrowserTask` 子类实例 | `None` | 新任务对象 | `None` |
| `self.browser` | `playwright.sync_api.Browser` | `None` | 新浏览器 | `None` |
| `self.context` | `playwright.sync_api.BrowserContext` | `None` | 新上下文 | `None` |
| `self.page` | `playwright.sync_api.Page` | `None` | `context.new_page()` 的结果 | **仍是那个已关闭的 Page** |
| `self.page_history` | `dict`（Page 作 key，值恒为 `None`） | `{}` | 被 JS 回调追加，**不清空** | **仍是旧字典** |
| `self.chat` | `Chat` | `None` | 新 Chat（内含独立 browser/context/page） | `None` |

注意表格最后两行的加粗：`close()` 只置空四个（`task`、`chat`、`context`、`browser`），`page` 与 `page_history` 原样留着，指向已经死掉的对象。这不是笔误，是 `close` 的四个 `if` 只管四样东西；但它确实意味着"`close` 之后所有句柄都是 `None`"这句话是错的。

还有四个**只在 `reset` 里才存在**的字段：`self.goal_object`、`self.start_time`、`self.last_action`、`self.last_action_error`、`self.infeasible_message_received`。`__init__` 里一个都没建。所以构造完立刻访问 `env.goal_object` 是 `AttributeError`，在 `reset` 之前调 `_get_obs` 也会炸——生命周期的第一道门槛不是 `close`，是"没 `reset` 就没有世界"。

### 任务是唯一需要被继承的接口

`AbstractBrowserTask` 的构造签名只有 `seed` 一个参数，而且它被写死成 `(self, seed: int)`；`viewport`、`slow_mo`、`timeout`、`locale`、`timezone_id` 五项是**实例字段的默认值**，不是构造参数：

```python
def __init__(self, seed: int) -> None:
    self.random = np.random.RandomState(seed)
    self.viewport = {"width": 1280, "height": 720}
    self.slow_mo = 1000   # ms
    self.timeout = 5000   # ms
    self.locale = None
    self.timezone_id = None
```

要改这五项，正确做法是在子类的 `__init__` 里 `super().__init__(seed)` 之后**覆盖字段**，而不是给基类加参数。真正带"任务数据"的构造参数是**子类**的事：`OpenEndedTask.__init__(self, seed, start_url, goal=None)` 才有 `start_url` 与 `goal` 两个字段，`setup` 里 `page.goto(self.start_url, timeout=10000)` 再返回 `(self.goal, {})`。把 `start_url`/`goal` 说成基类字段是这一类页面最容易出的硬错——基类里根本没有它们。

三个抽象/可选方法的契约是：`setup(page)` 返回 `(目标, info)`，`validate(page, chat_messages)` 返回 `(reward, done, user_message, info)`，`teardown()` 默认空实现。`get_task_id` 在基类里直接 `raise NotImplementedError`，子类必须自己给；`OpenEndedTask` 给的是字符串 `"openended"`。

### 观察空间按一个开关分成两套

`__init__` 里唯一的实质分支是 `use_raw_page_output`。为真时观察空间是 11 个键，其中 `page` 槽位放的是 `Anything()`——直接交出活的 `Page` 对象；为假时是 15 个键，`page` 槽位换成了 `screenshot`（`AnyBox`，形状 `(-1, -1, 3)`、`uint8`、RGB）、`dom_object`、`axtree_object`、`extra_element_properties`、`focused_element_bid` 四个结构化字段。

两套空间都保留的键是：`chat_messages`、`goal`（legacy 文本）、`goal_object`（OpenAI 风格的消息列表）、`open_pages_urls`、`open_pages_titles`、`active_page_index`、`url`、`last_action`、`last_action_error`、`elapsed_time`。其中 `active_page_index` 与 `elapsed_time` 的类型都是 `gym.spaces.Box` 而不是整数/浮点，源码里两处 `TODO` 都写着"改类型是 breaking change"。

### 动作空间是一个字符串框

`self.action_space = Unicode()`——browsergym 的动作不是离散枚举，也不是连续向量，而是一段**文本**。默认的 `action_mapping` 是 `HighLevelActionSet().to_python_code`：这个默认参数在**类定义时**（也就是模块导入时）就被求值，意味着整个进程里所有没显式传 `action_mapping` 的 `BrowserEnv` 实例共享同一个 `HighLevelActionSet`，而那个实例的构造过程会 `inspect.getsource` 遍历所有动作函数，拼出一大段 `python_includes`。这份成本只在 import 时付一次，代价是导入 browsergym 会明显变慢，而且 `HighLevelActionSet` 的构造异常会变成导入异常。

<figure class="wiki-viz" data-viz="env-owners" data-kind="graph-relate" data-title="BrowserEnv、任务、Chat 与两套 Playwright 对象的拥有关系"></figure>

## 怎么实现的

### 第一步：`__init__` 只记参数，一个对象都不建

构造函数做三件事：把二十来个参数逐个存到同名 `self.xxx` 上（`task_kwargs` 用 `dict(**task_kwargs)` 复制一份，防止外部后续改动影响环境）、做一次 `assert tags_to_mark in ("all", "standard_html")` 的参数校验、然后按 `use_raw_page_output` 建观察空间、把动作空间设成 `Unicode()`。

`self.task = None`、`self.browser = None`、`self.context = None`、`self.page = None`、`self.page_history = {}`、`self.chat = None` 这六行是紧接着校验之后写的。**构造期绝不 launch 浏览器**这条纪律很有价值：它让 `gym.make` 变成纯粹的元数据操作，评测框架可以放心地先批量造出几百个环境对象而不担心起几百个 Chromium——真正消耗资源的是第一次 `reset`。

同时也要注意 `__init__` 里没有建的那些字段（`goal_object`、`start_time`、`last_action`、`last_action_error`、`infeasible_message_received`）。它们要到 `reset` 的后半段才出现，这构成了"构造完不等于可用"的实际边界。

### 第二步：清理分支——进场后第一件实事是拆上一局

`reset` 的第一行是 `super().reset(seed=seed, *args, **kwargs)`。Gymnasium 的 `Env.reset` 在这里只做一件事：用 `seed` 初始化它自己的 `_np_random` 与 `_np_random_seed`。`*args`/`**kwargs` 原样透传，所以调用方传 `options={...}` 不会报错，但也不会被 browsergym 使用——这个环境的 `reset` 不认任何 options。

接下来是清理分支，四行：

```python
if self.task:
    self.task.teardown()
    self.context.close()
    self.chat.close()
    self.browser.close()
```

三个细节值得逐个说。**第一，判据是 `self.task`，不是 `self.browser`**。用任务对象当"这一局存在过"的标志，是因为任务在 `reset` 里被创建得**早于**任何浏览器对象（见第四步）。只要 `self.task` 为真，就说明 `reset` 至少走到了建任务那一步，后面无论抛在哪，清理分支都会在下次 `reset` 时把 `context`、`chat`、`browser` 一并关掉——前提是它们当时已经被建出来了，否则这四行里的 `self.context.close()` 会在 `None` 上抛 `AttributeError`。这是这段代码的隐含假设：**四个对象要么全建好，要么全没建**。真实情况是它们分四次建成，中间任何一步抛异常，下一次 `reset` 就可能在一个 `None` 上调用方法。

**第二，顺序是 task、context、chat、browser**。`teardown` 排第一，因为任务清理可能还要用页面（把任务自己写进站点存储的数据删掉、把注入的脚本撤掉），此时 `context` 必须还活着。`context.close()` 排在 `chat.close()` 前面，与 `close()` 里的顺序**正好相反**。

**第三，这四行一个 `None` 都不置**。清理完立刻往下重建，所以不需要清空——反正 `self.task` 马上被覆盖，`self.context`、`self.chat`、`self.browser` 也马上被重新赋值。这是"就地重建"风格与"先注销再创建"风格的区别，也是 `reset` 与 `close` 顺序不同的直接原因：`reset` 关心的是"旧对象必须在我建新对象之前释放"，`close` 关心的是"关完要留下一个可以安全重入的状态"。

### 第三步：`super().reset` 之后立刻把 `np_random` 置空

`super().reset(seed=seed)` 刚把种子写进 Gymnasium 的随机数生成器，下一行就是 `self.np_random = None`，注释写着"make sure all randomness is handled by the task"。

这两行连在一起看有点反直觉：刚播种就扔掉？原因在 Gymnasium 的 `np_random` 是个惰性属性——读到 `None` 时它会**新建一个无种子的生成器**。所以这句赋值的真实效果不是"禁止随机"，而是"把刚才播下的种子作废，让环境的随机流不再可复现"。环境的随机性从此只有一条合法来源：`self.task.random`，那颗由 `seed` 建出来的 `RandomState`。任务内部怎么洗牌都从它长出来，评测复现只需要对齐一个 `seed`。

代价是：如果有人在自定义任务里用了 `self.np_random`（Gymnasium 的常规写法），他会拿到一个**每次都不一样**的生成器，而且不会收到任何警告。这一行是给"环境不该有独立随机源"这条设计原则打的补丁，补丁方式略显粗暴。

### 第四步：用 `seed` 建任务，再决定五项浏览器参数

```python
self.task = self.task_entrypoint(seed=seed, **self.task_kwargs)
```

`task_entrypoint` 通常不是裸类，而是 `registration.register_task` 用 `frozen_partial` 包出来的可调用对象（把任务类与固定参数冻结在一起）。`seed` 用关键字传，`task_kwargs` 展开在后面。这一步之后 `self.task` 就为真了，第二步讲的清理判据从此成立。

接着是一个定义在 `reset` 内部的闭包 `override_property(task, env, property)`，逻辑三行：读 `env` 侧同名属性，读 `task` 侧同名属性；`env` 侧是 `None` 就返回 `task` 侧；否则在 `task` 侧也非 `None` 时打一条 `logger.warning`，内容包含"这可能改变任务行为与难度"，然后返回 `env` 侧。

关键在**方向**：`env` 侧的 `None` 表示"我没意见"，非 `None` 表示"我要覆盖"。所以覆盖是显式的、且只有一层——环境不会去合并、也不会去校验覆盖值是否合法。警告只在**两边都非 None**时打，也就是只有"你真的盖掉了任务作者写的东西"才提示；如果任务那一项本来就是 `None`（`locale`、`timezone_id` 的默认值就是 `None`），覆盖不会有任何日志。

五项被这样取出来：`viewport`、`slow_mo`、`timeout`、`locale`、`timezone_id`。注意 `tags_to_mark`、`headless`、`resizeable_window`、`record_video_dir` 这些**不参与覆盖**——它们没有"任务侧"对应字段，纯粹是环境侧参数。

### 第五步：改 Playwright 全局的 test id 属性

```python
pw = _get_global_playwright()
pw.selectors.set_test_id_attribute(BROWSERGYM_ID_ATTRIBUTE)
```

`_get_global_playwright()` 返回的是**进程级单例**，不是每次 `reset` 新建的。所以这句 `set_test_id_attribute` 改的是全局状态：把 Playwright 认的"测试 id 属性"从默认的 `data-testid` 换成 `bid`。这直接决定了 `page.get_by_test_id(...)` 这类选择器认哪个属性，也和下一层"bid 标注"机制咬合——JS 侧把 `bid` 写进 DOM 属性，Playwright 侧把 `bid` 当测试 id 读。

因为它改的是全局单例，同一进程里如果还有别的 Playwright 使用者在用 `data-testid`，会被这次调用影响。这是 `reset` 里唯一一处"副作用跑出了环境边界"的代码，放在 `reset` 而不是 `__init__` 里，意味着只有真的开过一局才会发生。

### 第六步：`launch` 浏览器，参数按 `resizeable_window` 分叉

启动参数是一个列表，里面两项都可能是 `None`，随后被一句列表推导过滤掉：

```python
args = [
    f"--window-size={viewport['width']},{viewport['height']}" if self.resizeable_window else None,
    "--disable-features=OverlayScrollbars,ExtendedOverlayScrollbars",
]
args = [arg for arg in args if arg is not None]
```

第一项只在 `resizeable_window` 为真时存在。`--disable-features=OverlayScrollbars,ExtendedOverlayScrollbars` 是常驻的，注释说明了原因：否则截图拍不到滚动条。与它配套的是 `ignore_default_args=["--hide-scrollbars"]`——Playwright 默认会加 `--hide-scrollbars`，browsergym 必须把这个默认参数摘掉，否则上一条白写。

`launch` 的调用把 `headless`、`slow_mo`、`args`、`ignore_default_args` 四个显式参数列全，最后 `**self.pw_chromium_kwargs` 展开。源码注释写着"如果你覆盖了上面任何一个参数会抛异常"——这是 Playwright 自己的行为：同名参数被展开两次会 `TypeError`。所以 `pw_chromium_kwargs` 只能用来补**没被显式列出**的参数，不能用来改 `headless`。这是个容易踩的坑：想在 `pw_chromium_kwargs` 里塞 `headless=False` 调试，会得到一个与浏览器无关的 Python 类型错误。

`slow_mo` 的值来自任务默认的 1000 毫秒。这意味着**每次 Playwright 动作都被强制放慢一秒**，包括 `click`、`fill`、`goto`。调试时很好用，正式评测时它会把总时长乘以一个可观的系数；而它是任务侧默认值，所以想关掉必须从环境侧传 `slow_mo=0` 覆盖，并且会触发那条"改变任务难度"的警告。

### 第七步：`new_context` 与三项收尾

上下文创建时，`resizeable_window` 又分叉了一次，而且分叉方式和 `args` 里那次是互补的：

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

四件事一起看。**视口有两条互斥的通路**：可缩放窗口时 `viewport` 传给浏览器启动参数里的 `--window-size`，上下文侧传 `no_viewport=True` 表示"别锁视口"；不可缩放时反过来，上下文拿 `viewport`，`no_viewport` 传 `None`。所以"环境侧传了 `viewport` 就一定能控制视口大小"这个说法只在默认（不可缩放）模式下成立，`resizeable_window=True` 时会走另一条路，而且那条路用的是**同一个** `viewport` 变量——两条路最终尺寸一致，但机制完全不同。

**录像是按上下文开启的**，目录是 `record_video_dir/task_video`，尺寸也取同一个 `viewport`。这就是为什么新建上下文是不可避免的：录像的生存期绑在 context 上，复用 context 就等于把多局录进同一个文件。

**`locale` 与 `timezone_id` 只能在这里设**，它们是 `new_context` 的参数，设完之后整局不可改；这也解释了为什么这两项要参与 `override_property`——它们属于"任务难度"的一部分（不同地区的站点会渲染不同内容）。

接下来三行收尾：`self.context.set_default_timeout(timeout)` 把默认超时设成任务给的值（默认 5000 毫秒），此后所有没显式传 `timeout` 的 Playwright 调用都用它；`self.context.expose_binding("browsergym_page_activated", lambda source: self._activate_page_from_js(source["page"]))` 把 Python 侧的方法暴露成页面里的全局函数；`self.context.add_init_script(...)` 注入一段脚本，在**每个**新页面的每个 frame 里执行，给 `focus`、`focusin`、`load`、`pageshow`、`mousemove`、`mouseup`、`mousedown`、`wheel`、`keyup`、`keydown`、`input`、`touchstart`、`touchend` 十三个事件挂上同一个 `window.browsergym_page_activated()`，外加一个 `visibilitychange`，只在页面变可见时触发。

`expose_binding` 加 `add_init_script` 这两步是"活动页追踪"的全部基础设施：Playwright 没有"当前活动页"这个概念，browsergym 用浏览器事件自己造了一个。`add_init_script` 的顺序很关键——它在上下文创建后、页面创建前设置，所以**本局之后创建的每一个页面**都会自动带上这套监听，包括任务 `setup` 里用 `new_tab` 打开的标签页。

### 第八步：`Chat` 是第二套浏览器

```python
self.chat = Chat(
    headless=self.headless,
    chat_size=(500, max(viewport["height"], 800)),
    record_video_dir=self.record_video_dir,
)
```

`Chat.__init__` 内部做的事和 `reset` 前半段高度同构：再调一次 `_get_global_playwright()`，再 `pw.chromium.launch` 一次，再 `new_context(no_viewport=True, record_video_dir=.../chat_video, record_video_size=...)`，再 `new_page()`，然后把一个内嵌的聊天室 HTML 用 `set_content` 灌进去。所以**一个 `BrowserEnv` 实例对应两个 Chromium 浏览器进程**，不是一个。

`chat_size` 的高度取 `max(viewport["height"], 800)`：任务视口比 800 矮时聊天窗口仍保底 800，避免聊天记录挤成一条。录像目录是 `record_video_dir/chat_video`，与任务侧的 `task_video` 平级分开——这就是 `info["chat"]["recording_file"]` 那个嵌套字典的由来。

聊天窗口用 `expose_function("send_user_message", ...)` 把 JS 侧的发消息按钮接回 Python，回调里往 `self.chat.messages` 追加一条 `role="user"` 的记录并返回格式化后的时间字符串。整个 Chat 的上下文是独立创建的，**没有** `browsergym_page_activated` 绑定，所以它不会污染 `page_history`。

### 第九步：`new_page` 之后才 `task.setup`

```python
self.page = self.context.new_page()
recording_start_time = time.time()
task_goal, task_info = self.task.setup(page=self.page)
```

三行的顺序有意义。页面必须先建，任务才能拿到 `page` 去导航、去注入、去等元素。`recording_start_time` 夹在中间，是"录像从这一秒开始算"的记账，它在页面创建之后取，比页面创建略晚一点。

`setup` 的返回是二元组：目标与任务自定义 info。**目标可以是 `None`**，这在"开放式任务"里很常见——用户什么都没要求，agent 自己逛。`OpenEndedTask.setup` 返回的是 `(self.goal, {})`，而 `self.goal` 默认就是 `None`。

`setup` 之后 `self.page` 可能已经**不是**活动的那个页面了：任务在 `setup` 里可以点链接开新标签、可以触发弹窗、可以导航到别的域。这正是后面第十一步要做活动页检查的原因。

### 第十步：目标有三种形态，灌进聊天窗口

```python
if task_goal is None:
    self.goal_object = []
elif isinstance(task_goal, str):
    self.goal_object = [{"type": "text", "text": task_goal}]
elif isinstance(task_goal, list):
    self.goal_object = task_goal
else:
    raise ValueError(...)
```

`goal_object` 是唯一的真值，legacy 的 `goal` 字符串是它派生出来的（`_try_to_extract_legacy_goal` 在取观察时现算）。三种形态里 `list` 原样保留不复制——所以任务如果把同一个 list 对象返回两次，环境侧看到的是同一个对象；而 `_get_obs` 里对 `goal_object` 做了 `copy.deepcopy`，观察里那份是快照。

灌进聊天窗口分两步。先塞一条固定招呼语：`chat.add_message(role="assistant", msg="Hi! I am your UI assistant, I can perform web tasks for you. What can I help you with?")`。再遍历 `goal_object`，按 `message["type"]` 分派：`text` 走 `role="user"`；`image_url` 先把 `{"url": ...}` 这种字典形态拆出字符串，再走 `role="user_image"`；其他类型直接 `ValueError`。

这两步的顺序决定了聊天记录的第一条永远是 assistant 的招呼语，而不是用户的目标——这直接影响 `_wait_for_user_message` 的判断（它看的是 `self.chat.messages[-1]["role"] == "assistant"`，如果目标只有文本，最后一条是 user，不会等；如果目标为空列表，最后一条就是这个招呼语）。

### 第十一步：等 DOM、修活动页、清四个"上一局残留"

```python
self._wait_dom_loaded()
self._active_page_check()
self.start_time = time.time()
self.last_action = ""
self.last_action_error = ""
self.infeasible_message_received = False
self._wait_for_user_message()
obs = self._get_obs()
```

`_wait_dom_loaded` 遍历 `self.context.pages` 里的每一个页面，对页面本身和它的每一个 frame 调 `wait_for_load_state("domcontentloaded", timeout=3000)`，全部包在 `try/except playwright.sync_api.Error: pass` 里。两件事要注意：超时是**硬编码的 3000 毫秒**，与环境侧那个可覆盖的 `timeout` 无关；异常被完全吞掉，所以"页面永远加载不完"的代价是每个页面每个 frame 各等三秒，然后继续往下走。

`_active_page_check` 干三件事：如果一个页面都没有（全被关了），新建一个并 `logger.warning`；如果当前 `self.page` 已经关闭或不在 `context.pages` 里，从 `page_history` 尾部往前弹，直到找到活页；最后两道断言——活动页必须属于本上下文、必须没关闭，否则 `RuntimeError`。

然后是四个字段的初始化。`start_time` 是 `elapsed_time` 的基准；`last_action`/`last_action_error` 是观察里两个字符串键的来源；`infeasible_message_received` 是终止信号的累积位，`reset` 必须把它清零，否则上一局发过的 infeasible 会让新一局第一步就被判 terminated。

`_wait_for_user_message` 只有在"最后一条是 assistant 且 `wait_for_user_message` 开关为真"时才阻塞。它内部先 `page.evaluate("USER_MESSAGE_RECEIVED = false;")` 清标志，再 `wait_for_function("USER_MESSAGE_RECEIVED", polling=100, timeout=0)`——`timeout=0` 表示**无限等**，这是一个人工介入点，会一直挂到用户真的在聊天框里敲字。

### 第十二步：取首帧观察与录像信息

`_get_obs()` 是所有观察提取的唯一入口，它的第一段是重试循环：`for retries_left in reversed(range(EXTRACT_OBS_MAX_TRIES))` 给出 `4,3,2,1,0` 五个值，`_pre_extract(..., lenient=(retries_left == 0))` 只在最后一次放宽。`try` 块里连做五次提取（DOM 快照、合并后的 AXTree、聚焦元素 bid、缩放系数、额外属性），异常被捕获后检查消息里是否含六种"页面正在变"的特征串之一（`Frame was detached`、`Frame with the given frameId is not found`、`Execution context was destroyed`、`Frame has been detached`、`Cannot mark a child frame without a bid`、`Cannot read properties of undefined`）；命中且还有重试次数，就 `_post_extract(self.page)` 清掉临时 ARIA 属性、睡 0.5 秒、继续。

循环正常退出后还有一次 `_post_extract(self.page)`，然后是那个 15 键的观察字典。注意两个容易被忽略的点：**异常路径上没有统一的 `finally`**——最后一次（`retries_left == 0`）失败走的是 `raise e`，直接跳过循环外那次 `_post_extract`，页面上会留下没清干净的临时属性；**重试次数是 5，但注释里的口径是"尝试 5 次"**，实际语义是"第一次尝试加上四次重试"。

`reset` 的最后一段是 `info`：先放 `info["task_info"] = task_info`（`setup` 的第二个返回值），再在 `record_video_dir` 为真时补三项——`recording_start_time`、`recording_file`（`str(self.page.video.path())`）、以及嵌套的 `info["chat"]`（聊天窗口的开始时间与文件路径）。这里存的是**预期路径**：录像文件要等上下文关闭才落定，`reset` 时刻只是把将来可用的位置记下来。最后 `return obs, info`，一个二元的 Gymnasium reset 返回。

<figure class="wiki-viz" data-viz="env-reset-sequence" data-kind="sequence-diagram" data-title="reset 中 task.setup、Chat、goal 消息与 _get_obs 的往返"></figure>

### 第十三步：`close` 的四步与顺序理由

```python
if self.task:
    self.task.teardown()
    self.task = None
if self.chat:
    self.chat.close()
    self.chat = None
if self.context:
    self.context.close()
    self.context = None
if self.browser:
    self.browser.close()
    self.browser = None
```

四段结构完全相同：判空、关闭、置 `None`。**先置 `None` 再关是错的**，因为关闭本身可能抛异常——现在的写法保证"关失败但句柄已置空"这种状态不会出现（异常会在赋值之前抛出，句柄仍是原值，可以再试一次）。

顺序是 task、chat、context、browser，与 `reset` 清理分支里"task、context、chat、browser"相比，中间两个换了位。为什么 `close` 把 `chat` 排在 `context` 前面？因为 `chat.close()` 内部是 `self.context.close()` 加 `self.browser.close()`，它操作的是**自己的**那套对象，与任务侧的 `context` 毫无关系——两个顺序在功能上等价，差别只在异常时哪个先抛。真正有硬约束的是两端：`task.teardown()` 必须最先（它可能还要用页面），`browser.close()` 必须最后（关浏览器会连带关掉它下面所有上下文，先关浏览器再关上下文会让后者抛"目标已关闭"）。

`close()` 可重入：第二次调用时四个句柄都是 `None`，四个 `if` 全部跳过，什么都不做。但它**不幂等于 `reset` 之前的状态**——`page` 与 `page_history` 没被清，`observation_space`/`action_space` 还在，`task` 没了但 `goal_object` 之类的字段还在。一个"关过的环境"和"刚构造的环境"在字段层面并不相同。

### 第十四步：`step` 与 `post_step` 嵌在生命周期的哪一段

`step` 的骨架是：写 `self.last_action`，调 `pre_step()` 拿到 info 与两个闭包（`send_message_to_user`、`report_infeasible_instructions`），把动作字符串过一遍 `action_mapping` 变成 Python 代码，调 `execute_python_code(code, self.page, ...)` 执行，异常写进 `self.last_action_error` 并尝试从消息里正则抠出超时毫秒数填进 `info["action_exec_timeout"]`，最后 `return self.post_step(info)`。

**`post_step` 在 `try` 之外**。这个位置决定了错误边界：动作执行期间的异常被吞进 `last_action_error`（agent 有机会看到并自我纠正），而 `post_step` 内部的异常会直接冒泡给调用方。在 `reset` 之前调用 `step`，`self.page` 是 `None`，`execute_python_code` 会失败并被记录，但 `post_step` 里的 `self.context.cookies()` 会在 `None` 上抛——所以那个 `try` 保护不了"没开局就走路"。

`post_step` 自己是一串时间戳加三段工作：睡 `pre_observation_delay`（默认 0.5 秒，等自动补全菜单这类延迟出现的元素）并调一次 `self.context.cookies()` 把 Playwright 栈上待处理的回调逼出来，然后 `_wait_dom_loaded()`；`validate=True` 时依次做 `_active_page_check()`、`_wait_for_user_message()`、`_task_validate()`；最后 `_get_obs()`。终止信号是 `terminated = done or (self.terminate_on_infeasible and self.infeasible_message_received)`，`truncated` 恒为 `False`。

`_task_validate` 里有一段"页面保护"：调 `task.validate` 前后各记一份 `self.page` 与 `self.page_history.copy()`，如果校验过程中活动页或历史被改了，就把两份备份写回去并打一条 debug 日志。原因是校验器可能为了找证据去翻别的页面，而这次翻页不该影响 agent 的下一步观察。注意它备份的是**引用**（`self.page`）和**浅拷贝的字典**，不是页面状态。

<figure class="wiki-viz" data-viz="env-close-diff" data-kind="state-diff" data-title="close 前后 task/chat/context/browser 四个句柄的变化，以及没变的 page 与 page_history"></figure>

## 一次操作里数据怎么变

拿一次最普通的开局走完：进程里已经有一个跑过一局的 `BrowserEnv`，`record_video_dir` 为空，`resizeable_window=False`，任务用 `OpenEndedTask`（`start_url` 指向一个本地页面，`goal` 是 `None`），环境侧五项覆盖参数全为 `None`。

| 步 | 动作 | `task` | `browser` | `context` | `page` | `page_history` | `chat` |
|---|---|---|---|---|---|---|---|
| 0 | 起点（上一局还在） | 旧任务 | 旧浏览器 | 旧上下文 | 旧页面 | 若干旧键 | 旧 Chat |
| 1 | `super().reset(seed)` | 旧任务 | 旧浏览器 | 旧上下文 | 旧页面 | 不变 | 旧 Chat |
| 2 | `np_random = None` | 旧任务 | 旧浏览器 | 旧上下文 | 旧页面 | 不变 | 旧 Chat |
| 3 | `teardown` + 关 context/chat/browser | 旧任务（已 teardown） | 已关闭 | 已关闭 | 已关闭 | 不变 | 已关闭 |
| 4 | `task_entrypoint(seed=...)` | **新任务** | 已关闭 | 已关闭 | 已关闭 | 不变 | 已关闭 |
| 5 | 取五项参数（全取任务值） | 新任务 | 已关闭 | 已关闭 | 已关闭 | 不变 | 已关闭 |
| 6 | `pw.chromium.launch` | 新任务 | **新浏览器** | 已关闭 | 已关闭 | 不变 | 已关闭 |
| 7 | `new_context` + 绑事件 + init script | 新任务 | 新浏览器 | **新上下文** | 已关闭 | 不变 | 已关闭 |
| 8 | `Chat(...)` | 新任务 | 新浏览器 | 新上下文 | 已关闭 | 不变 | **新 Chat** |
| 9 | `context.new_page()` | 新任务 | 新浏览器 | 新上下文 | **新页面** | 不变 | 新 Chat |
| 10 | `task.setup(page)` | 新任务 | 新浏览器 | 新上下文 | 新页面（可能已被 setup 换掉） | JS 回调开始追加 | 新 Chat |
| 11 | 招呼语 + goal 灌进 chat | 新任务 | 新浏览器 | 新上下文 | 新页面 | 追加 | 新 Chat（含消息） |
| 12 | `_wait_dom_loaded` + `_active_page_check` | 新任务 | 新浏览器 | 新上下文 | 修正后的活动页 | 可能被弹旧键 | 新 Chat |
| 13 | 三个字段清零 + `_get_obs` | 新任务 | 新浏览器 | 新上下文 | 活动页 | 追加 | 新 Chat |

三个位置值得盯住。**第 3 步到第 6 步之间，环境处于"世界已被拆掉、新世界还没建"的空窗期**，此时四个句柄里三个指向已关闭对象、`task` 指向一个已 `teardown` 的旧任务；这段时间里任何外部回调（比如维修线程读 `env.page`）都会拿到死对象。**第 10 步是唯一可能换页的一步**——活动页在 `setup` 里被任务改掉，而 `self.page` 还指着旧的那个，直到第 12 步才被 `_active_page_check` 修正。**第 12 步 `page_history` 可能"变短"**：如果 `self.page` 已经被关掉，那个 while 循环会把它从历史里弹出去。

### 为什么 `close` 的顺序是 task、chat、context、browser

两端有硬约束，中间两个可以换。头必须最前：`task.teardown()` 是任务唯一能碰页面的机会，之后所有页面都会随上下文一起消失。尾必须最后：`browser.close()` 会连带关闭它下面所有上下文，先把浏览器关了再关上下文，后者就无事可做甚至抛错。

中间那两个之所以无所谓，是因为 `Chat` 自带一套 `browser`+`context`，与任务侧的两层对象**完全不相交**。它们唯一的共同点是 `headless` 与录像根目录两个值——都是构造参数，关了之后没有共享状态需要维护。

### 为什么 `reset` 的清理分支把 `context` 放在 `chat` 前面

同样因为两套对象不相交，所以这个顺序**没有语义理由**，只有写法上的偶然性。真正值得记住的是它与 `close()` 不一致这个事实本身——两个方法操作同一组四个对象，却写成了不同的顺序，说明这段代码里不存在"正确顺序"这种约束，只存在两端的两条硬约束。读代码时不要从顺序差异里推测出并不存在的因果。

## 关键取舍

### 取舍一：每局重新 `launch` 浏览器，而不是复用上下文

放弃的是启动开销。一次 Chromium 冷启动加上 `new_context`，在普通开发机上要几百毫秒到一秒；如果任务本身很短（比如 MiniWoB 那种一屏就完的小游戏），启动成本可能超过任务执行成本。三百局评测里，这部分是纯浪费。

换来的是隔离与可复现。cookie、localStorage、sessionStorage、缓存、Service Worker、录像文件全部随上下文销毁；任务不需要写任何清理代码就能保证"下一局从干净状态开始"。**这是典型的用固定开销买掉一整类不确定性**：如果改成复用 context，每个任务作者都得自己写清理逻辑，而漏清一个 `localStorage` 键就足以让某一局的分数偏高且无法解释。

### 取舍二：五项参数用"env 覆盖 task"，而不是塞进任务构造参数

放弃的是参数来源的单一性。同一项配置（比如 `viewport`）现在有两个可能的值来源，读代码时必须同时看 `BrowserEnv.__init__` 的实参和任务类的字段默认值，才能确定最终值。而且覆盖是"全有或全无"——想改视口宽度却保持高度，只能自己传一个完整字典。

换来的是任务作者的接口稳定。基类的 `__init__` 只有 `seed` 一个参数，所有浏览器参数都是可被子类覆盖的字段，评测者想临时调视口、慢放、超时、地区，只需要在构造 `BrowserEnv` 时传参，**不需要改任务类，也不需要知道任务类长什么样**。这条设计把"调试配置"和"任务定义"彻底分开，代价是把"最终生效值"的推导分散到了两个地方，并且只在那条 `logger.warning` 里提示"你正在改变难度"。

### 取舍三：`seed` 只给任务，环境自己的随机流作废

放弃的是 Gymnasium 的属性约定。写惯了 Gym 环境的人会自然地用 `self.np_random`，在这里拿到的是一个每次都不同的生成器。没有任何机制阻止你这么写，也没有任何测试会失败，只会在复现时发现分数对不上。

换来的是"复现只需要对齐一个数字"。随机性只有一处入口：任务的 `RandomState`。评测框架记录 `seed` 就够了，不需要再记录环境侧的随机状态。这个取舍在"可复现性"是核心需求的评测场景里是划算的，但它把一条隐性约束留在了注释里，而不是写进类型或断言。

### 取舍四：`close` 的幂等靠"置 None + 判空"，不靠状态机

放弃的是对"关到一半失败"的表达能力。如果 `chat.close()` 抛了异常，`self.chat` 仍是那个对象，`self.context` 和 `self.browser` 还没关；调用方重试 `close()` 会从 `chat` 那一行重新开始，这通常是对的，但如果 `chat.close()` 每次都抛，后两个就永远关不掉。

换来的是四段可以逐行读懂的代码，没有枚举状态、没有转换表、没有"是否已关闭"的布尔标记。对这种只有四个字段的对象，状态机是过度设计；真正的风险（`chat.close()` 稳定失败）在 Playwright 侧也很罕见。**这是一个"用可读性换极端场景下的完备性"的选择**，判断依据是：这里的资源只有四个，而每个的关闭操作本身已经是幂等的。

### 取舍五：`Chat` 单独一套浏览器，不复用任务侧

放弃的是一个浏览器进程的内存与启动成本。两套 Chromium 意味着至少双倍的内存占用、双倍的冷启动时间，以及"两个窗口谁在前"这类窗口管理问题（`headless=True` 时不可见，但非 headless 调试时很明显）。

换来的是聊天窗口在任务页失控时仍然可用。任务页可以被导航到任意站点、可以被全屏 `iframe` 覆盖、可以被弹窗遮挡，而聊天窗口在另一个浏览器里，永远能点、永远能读。同时它天然满足"聊天不参与任务页的 bid 标注与截图"这条要求——两套上下文之间没有任何共享的 DOM。**用一份固定开销买掉"任务页状态影响旁白通道"这个整类问题**。

## 边界与常见误解

**误解一：以为 `AbstractBrowserTask.__init__` 收 `start_url` 和 `goal`。** 实际基类的签名只有 `(self, seed: int)`，里面只建 `RandomState` 加五个浏览器默认字段。`start_url` 与 `goal` 是**子类** `OpenEndedTask` 的字段，它的构造签名是 `(self, seed, start_url, goal=None)`，`setup` 里拿 `start_url` 去 `goto`、把 `goal` 当作返回值。写自定义任务时按基类签名实现 `__init__(self, seed, **kwargs)` 并自己存任务数据，通过 `task_kwargs` 传进来，不要指望基类替你接住任何业务参数。

**误解二：以为 `close()` 之后所有句柄都是 `None`。** `close()` 只把 `task`、`chat`、`context`、`browser` 四个置空。`self.page` 仍然指着那个已关闭的 `Page`，`self.page_history` 仍然是那个装着旧页面的字典。这两个字段既没被关闭也没被清空——`page` 会随 `context.close()` 一起死掉，`page_history` 则是纯粹的内存残留。所以"`close` 之后还能读 `env.page.url`"这种代码不会立刻报 `AttributeError`，而是会在 Playwright 侧抛一个更难懂的"目标已关闭"。

**误解三：以为 `reset` 会重置 `page_history`。** 它不会。`page_history` 只在 `__init__` 里建一次，`reset` 里既不 `clear()` 也不重新赋值。所以跨 episode 它会持续增长，每一局新开的活动页都追加在后面。`_active_page_check` 的 while 循环会在活动页关闭时从尾部往前弹，所以功能上不会选到死页（弹到活页为止），但那个字典本身是不收敛的。长时间跑评测时这是一处真实的内存增长点，而且它不体现在任何观察字段里。

**误解四：以为 `reset` 里的清理分支与 `close()` 等效。** 三处不同：顺序不同（`context` 与 `chat` 互换）；`reset` 分支不置 `None`（马上要重建，没必要）；判据不同（`reset` 分支只看 `self.task`，`close()` 四个各自判空）。最后这条差异会在一个具体场景里咬人：如果 `reset` 在 `launch` 之后、`new_context` 或 `Chat` 构造之前抛了异常，此时 `self.task` 为真、`self.context` 或 `self.chat` 还是 `None`，下一次 `reset` 会进清理分支，然后在那个 `None` 上调用 `.close()`——`AttributeError`，把真正的失败信息盖掉。`close()` 在同样状态下反而是安全的，因为它逐项判空。

**误解五：以为 `task.setup` 在页面创建之前跑。** 顺序是 `new_page()` 之后才 `setup(page=self.page)`。对应地，`setup` 可以任意改页面状态，包括开新标签、关掉当前页、导航到别的域——所以 `reset` 在 `setup` 之后必须做一次 `_active_page_check()`，把 `self.page` 修正回真正活动的那个。任何"`setup` 之后 `self.page` 仍是 `new_page()` 返回的那个"的假设都不成立。

**误解六：以为 `_get_obs` 失败时一定会清理临时 ARIA 属性。** 只有"还有重试次数"的那几次失败会调 `_post_extract(self.page)`；最后一次（`retries_left == 0`）失败走 `raise e`，跳过循环外那次统一清理。于是页面上会留下 `browsergym_id_` 前缀的临时属性，而异常已经冒到调用方。这一点在调试时很有用：如果你在报错后手动看页面源码，看到的可能是被污染过的 DOM，而不是原始页面。

**误解七：以为 `action_mapping=None` 表示"没有动作空间"。** 恰恰相反，它表示"动作字符串本身就是可执行的 Python 代码"。`step` 里的分支是 `if self.action_mapping: code = self.action_mapping(action) else: code = action`——`None` 时直接拿原文去 `execute_python_code`，不经过任何解析。这是给"自己生成完整脚本"的 agent 准备的通路，`action_space` 仍然是那个 `Unicode()`，什么都没变。

**误解八：以为环境侧传了 `viewport` 就一定能控制视口。** 默认模式下确实如此（`viewport` 传给 `new_context`）。但 `resizeable_window=True` 时，`new_context` 收到的是 `no_viewport=True`，真正生效的是浏览器启动参数里的 `--window-size=宽,高`。同一个变量走了两条互斥的通路，而两条通路里 `record_video_size` 都还是取 `viewport`——所以录像尺寸和实际视口在可缩放模式下可能不一致（窗口可以被用户拖动改变大小，录像尺寸却是固定的）。

**误解九：以为 `pw_chromium_kwargs` 可以覆盖任何启动参数。** 不能。`headless`、`slow_mo`、`args`、`ignore_default_args` 四个已经被显式列在 `launch` 调用里，再用 `**self.pw_chromium_kwargs` 展开同名键会得到一个 Python 层的 `TypeError`，与浏览器无关。`pw_chromium_kwargs` 的合法用途只有补上没被列出的参数（比如 `channel`、`executable_path`、代理配置）。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.__init__` | 只存参数、建两套空间、六个句柄置空，不碰浏览器 |
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.reset` | 拆旧局、建任务、五项覆盖、起两套浏览器、`setup`、灌目标、等 DOM、修活动页、取首帧 |
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.close` | 按 task、chat、context、browser 四段关闭并置 `None`，可重入 |
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.step` | 动作映射、执行、异常记账，`post_step` 在 `try` 之外 |
| `browsergym/core/src/browsergym/core/env.py` | `BrowserEnv.post_step` | 时间戳、延迟、等加载、校验、取观察、合成终止信号 |
| `browsergym/core/src/browsergym/core/env.py` | `_get_obs` | 五次尝试、六种可重试错误、`_pre_extract`/`_post_extract` 配对 |
| `browsergym/core/src/browsergym/core/env.py` | `_active_page_check` | 零页面重开、关页回退、两道 `RuntimeError` 断言 |
| `browsergym/core/src/browsergym/core/env.py` | `_wait_dom_loaded` | 逐页逐 frame 等 `domcontentloaded`，硬编码 3000 毫秒并吞异常 |
| `browsergym/core/src/browsergym/core/env.py` | `_task_validate` | 备份活动页与历史，校验后被改动则写回 |
| `browsergym/core/src/browsergym/core/task.py` | `AbstractBrowserTask.__init__` | 只收 `seed`，建 `RandomState` 加五项浏览器默认字段 |
| `browsergym/core/src/browsergym/core/task.py` | `OpenEndedTask.__init__` | 唯一带 `start_url` 与 `goal` 的构造签名，`setup` 做 `goto` |
| `browsergym/core/src/browsergym/core/task.py` | `teardown` | 基类空实现，是 `reset`/`close` 里第一个被调用的钩子 |
| `browsergym/core/src/browsergym/core/chat.py` | `Chat.__init__` | 第二套 `launch`+`new_context`+`new_page`，灌内嵌聊天室 HTML |
| `browsergym/core/src/browsergym/core/chat.py` | `Chat.close` | 只关自己的 context 与 browser，与任务侧对象不相交 |
| `browsergym/core/src/browsergym/core/action/highlevel.py` | `HighLevelActionSet` | 默认 `action_mapping` 的宿主，在模块导入时被实例化 |
| `browsergym/core/src/browsergym/core/action/highlevel.py` | `to_python_code` | `step` 里把动作字符串转成可执行源码的那一步 |
| `browsergym/core/src/browsergym/core/constants.py` | `BROWSERGYM_ID_ATTRIBUTE` | `bid`，`reset` 用它改 Playwright 的全局 test id 属性 |
| `browsergym/core/src/browsergym/core/constants.py` | `EXTRACT_OBS_MAX_TRIES` | 5，`_get_obs` 的尝试次数上限 |

## 参考

- [BrowserGym 官方仓库](https://github.com/ServiceNow/BrowserGym)：本文所有符号的出处，`browsergym/core/src/browsergym/core/` 下的 `env.py`、`task.py`、`chat.py` 三个文件覆盖了整条生命周期。
- [Gymnasium 环境 API 文档](https://gymnasium.farama.org/api/env/)：`reset`/`step`/`close` 三方法的官方语义，以及 `np_random` 的惰性行为与 `seeding.np_random` 的用法，本文第三步的结论直接依赖它。
- [Playwright Python 的 Browser 类](https://playwright.dev/python/docs/api/class-browser)：`launch` 的参数、`ignore_default_args` 的语义、`close` 对子上下文的连带效果。
- [Playwright Python 的 BrowserContext 类](https://playwright.dev/python/docs/api/class-browsercontext)：`new_context` 的 `viewport`/`no_viewport`/`record_video_dir`/`locale`/`timezone_id` 各项，以及 `expose_binding` 与 `add_init_script` 的执行时机。

## 与主核 / AI 的关系

主核里没有"一局"这个概念，但有同构的问题：一个连接、一个事务、一个后台线程的生命周期由谁负责。对照这一页，五条工程启示：

1. **"创建点"和"销毁点"必须各只有一个。** 这里的浏览器只在 `reset` 建、只在 `close` 关，中间没有任何别的地方碰这两件事。主核里如果一个资源能在三个函数里被创建，那它一定会在某个路径上被漏关。
2. **清理的判据要用"最早创建的那个对象"。** `if self.task:` 之所以够用，纯粹是因为任务被创建得比任何浏览器都早。这是一个可迁移的模式：选定生命周期里最先出现、最后消失的那个句柄当"这一局存在过"的标志，而不是去逐个判空。
3. **异常路径的回收责任要显式指定。** 这里指定给了"下一次 `reset` 的清理分支"，代价是那个分支必须在 `None` 上安全。如果不想承担这个代价，就得用 `try/finally` 把回收写在当期。
4. **两个互不相交的资源集合，关闭顺序可以随便排；有依赖的两端，顺序是硬约束。** 分清哪些顺序是语义、哪些顺序只是写法，能省掉大量"这个先后是不是有深意"的误读。
5. **跨局累积的结构要么显式清，要么在文档里点明。** `page_history` 是这一页里唯一一个没被清的结构，而它不体现在任何观察字段上——这种"看不见的增长"最容易被 agent 生成的清理代码漏掉。给 agent 写资源规格时，务必把"哪些字段跨局保留"单列一条。
