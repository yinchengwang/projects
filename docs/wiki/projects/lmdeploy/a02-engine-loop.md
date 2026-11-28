---
project: lmdeploy
feature: engine-loop
title: 引擎循环
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/engine/engine_loop.py
    symbols: [EngineLoop, EngineLoopConfig, RunableEventAsync]
  - path: lmdeploy/pytorch/engine/engine_instance.py
    symbols: [EngineInstance, SharedStore]
---

# 引擎循环

## 一句话职责

驱动推理的批处理循环：什么时候该干活、什么时候该等、每一步做什么——**并让「等」这件事本身不阻塞任何东西**。

## 机制是什么

推理引擎的循环与 Web 服务的循环有一个本质区别：**Web 服务总是有活干（请求排队），推理引擎经常没事干（GPU 空转等请求）。**

**「没事干」时的行为选择就是本组的核心。**

**最笨的实现是 `while True: 睡 10ms; 检查有没有请求`。** 这在延迟上不可接受——**请求到达后最多要等 10ms 才被响应**，而一次推理只要 50ms，**20% 的延迟是白等的**。

**好一点的是「阻塞等待」**——**没有请求时阻塞在队列上，一有请求立刻醒**。**这需要队列支持「等待下一个元素」而不只是「取元素，空则返回」。**

**但纯阻塞等待有个问题：有些工作不是「来请求」触发的。** 比如：

- **投机解码的草稿已经生成好了，等主模型验证**；
- **某个序列需要换入 KV 页**；
- **KV 连接器的异步 I/O 完成了**。

**这些都不是「新请求」，但都需要引擎「醒过来干活」。** **所以引擎需要一个「有事可做」的信号，而不只是「有新请求」的信号。**

**第三个问题是「唤醒的粒度」。** **一次唤醒可能只够处理一件事，但可能有多件事同时可做**——**「我醒了，但我还要再睡吗」的判断要基于「当前是否还有未完成的工作」，而不是「刚才那件事做完没有」。**

## 怎么实现的

**`CounterEvent` 是一个「计数式事件」**：

```python
class CounterEvent(asyncio.Event):

    def __init__(self):
        super().__init__()
        self._counter = 0

    def set(self):
        if self._counter > 0:
            self._counter -= 1
        if self._counter == 0:
            super().set()

    def clear(self):
        if self._counter == 0 and super().is_set():
            super().clear()
        self._counter += 1
```

**语义是「引用计数」**：`clear()` 相当于「增加一个等待者」，`set()` 相当于「减少一个等待者」，**计数归零时才真正触发事件**。

**这解决的是「多次 clear 只触发一次」的问题。** 普通的 `asyncio.Event` 没有计数——**`clear()` 之后 `set()` 就会唤醒所有等待者**，**若此时又来一个等待者，它会错过这次唤醒**。**计数式事件保证「有多少个等待者要唤醒，就要有多少次 set」**。

**`clear()` 里有一个精心的条件判断**：

```python
def clear(self):
    if self._counter == 0 and super().is_set():
        super().clear()
    self._counter += 1
```

**「只有当计数为 0 且事件已置位时才真正清除」**——**这避免了「重复 clear 把已置位的事件清掉」**。**而 `set()` 里「计数为 0 时才 `super().set()`」**——**这避免了「计数还有剩时提前唤醒」**。**「计数与实际置位状态分离」是这类事件的核心设计**。

**`RunableEventAsync` 是「有事可做」的信号**：

```python
class RunableEventAsync:
    """Awaitable async runable event."""

    def __init__(self, scheduler: 'Scheduler', extra_runable_checker: Callable[[], bool] | None = None):
        self.scheduler = scheduler
        self.extra_runable_checker = extra_runable_checker
        self.event = asyncio.Event()

    def has_unfinished(self):
        """Check whether scheduler or engine-local state has runnable work."""
        if self.scheduler.has_unfinished():
            return True
        return self.extra_runable_checker is not None and self.extra_runable_checker()

    async def wait(self):
        """Wait event."""
        await self.event.wait()

    def set(self):
        """Set event."""
        if self.has_unfinished():
            self.event.set()
        else:
            self.event.clear()
```

**`has_unfinished` 是「现在还有活吗」的判断**——**它合并了两个来源**：

- **`scheduler.has_unfinished()`**：调度器侧还有未完成的序列；
- **`extra_runable_checker()`**：**引擎本地状态还有可做的事**。

**「额外检查器」这个设计很关键**——**它让「引擎本地的事」能挂进同一个唤醒信号，而不需要改调度器**。**这是一个「扩展点」：调度器不知道也不需要知道引擎本地有什么，它只提供一个钩子**。

**`set()` 的逻辑是「有活就置位，没活就清除」**：

```python
def set(self):
    if self.has_unfinished():
        self.event.set()
    else:
        self.event.clear()
```

**这与普通的「set 就置位」相反**——**它是一个「同步到实际状态」的操作**。**这解决了「唤醒的粒度」问题**：**处理完一件事后调用 `set()`，如果还有别的事要���，事件保持置位，下一轮立即继续；没有就清除，下一轮阻塞等待**。

**「处理完之后重新判断」是这类循环的正确写法**——**如果只在「有请求到达」时置位，就会漏掉「处理完发现还能继续处理」的情况**。

**`build_runable_event` 是一个工厂函数**——**看起来多余（可以直接构造），但它给「未来可能有别的构造方式」留了位置**。

**`EngineLoopConfig` 的 docstring 说明了它存在的理由**：

```python
@dataclass
class EngineLoopConfig:
    """Engine loop config.

    This config is added for Dependency Injection
    """
```

**「这个配置是为了依赖注入而加的」**——**一句直白的自述**。**配置对象存在的唯一理由就是「要被传下去」**。

**配置字段说明了引擎循环要处理什么**：

```python
role: EngineRole
num_speculative_tokens: int | None = None
enable_metrics: bool = False
enable_transfer_obj_ref: bool = False
```

- **`role`**：**引擎在分布式里的角色**（比如是不是 draft worker）；
- **`num_speculative_tokens`**：**投机解码的 draft 数量**——**角色与 draft 数量的组合决定了这个循环的行为**（主模型循环 vs draft 循环完全不同）；
- **`enable_transfer_obj_ref`**：**「转移对象引用」**——**这是分布式下的一个优化：把 Python 对象的引用直接传过去，而不是深拷贝**。

**`from_engine(engine)` 是「从引擎造配置」的工厂**——**它还处理了「投机解码配置为 None」的分支**。

**`EngineInstance` 与 `SharedStore` 是「引擎实例」与「共享存储」**——**「共享存储」说明引擎实例之间要交换数据**（比如 draft 模型与主模型之间要传 KV）。

## 关键取舍

**源码事实：** `CounterEvent(asyncio.Event)` 维护 `_counter`；`set()` 在计数为 0 时才 `super().set()`；`clear()` 在「计数为 0 且事件已置位」时才 `super().clear()`，然后计数加一。

**源码事实：** `RunableEventAsync` 持有 `scheduler` 与可选 `extra_runable_checker`；`has_unfinished()` 合并两者；`set()` 在有未完成工作时 `event.set()`，否则 `event.clear()`。

**源码事实：** `EngineLoopConfig` 的 docstring 写「This config is added for Dependency Injection」；字段含 `role` / `num_speculative_tokens` / `enable_metrics` / `enable_transfer_obj_ref`；`from_engine(engine)` 静态方法。

**源码事实：** `engine_instance.py` 定义 `EngineInstance` 与 `SharedStore`。

**架构推论：** 「计数式事件」解决的是**「多等待者不漏唤醒」**。**普通 asyncio.Event 在「先 set 后有人 wait」时没问题，但在「clear 之后有多个等待者」时会漏**——**计数保证「N 个等待者需要 N 次 set」**。**这是把「事件」升级为「信号量」**。

**架构推论：** 「`set()` 是同步到实际状态而非单向置位」是**这类循环最容易被写错的地方**。**单向置位会导致「处理完最后一件活之后，事件仍置位，循环空转」或「还有活没做完就阻塞了」**。**「每次处理完都重新判断」是一个额外的调用，但换来了正确的唤醒粒度**。

**架构推论：** 「额外检查器钩子」是**「不改核心就能扩展」**的典范。**调度器不需要知道「引擎本地有草稿要验证」「有 I/O 要完成」这些事**——**它只提供接口，具体判断由引擎填进去**。**代价是「唤醒条件的完整定义分散在两处」**，**读代码时要同时看两处才知道什么时候会醒**。

**架构推论：** 「`role` + `num_speculative_tokens` 决定循环行为」说明**投机解码把「一个循环」变成了「两个循环」**。**draft 循环的目标是「尽快产出 draft」，主循环的目标是「验证并推进」**——**两者的调度目标不同，所以必须是不同的代码路径，而不是同一个循环加个开关**。

**架构推论：** 「转移对象引用」是**「分布式里传数据的最优化」**。**默认做法是深拷贝（安全但慢），传引用是快的但要求两端共享同一个进程空间或某种引用传递机制**。**这是一个「用安全性换性能」的开关**，**默认关闭是对的**。

对 agent 工程最直接的价值有五条。其一，**「有事可做 ≠ 有新请求」**：agent 的引擎在「工具调用完成」「外部事件到达」时也要醒，**不能只等用户消息**。其二，**「处理完重新判断」**：agent 的事件循环不能只在「收到事件」时置位。其三，**「计数式事件避免漏唤醒」**：agent 的多个等待者（多个会话等同一个调度器）不能漏。其四，**「扩展点用钩子」**：agent 的引擎本地状态（工具结果、记忆更新）应该能挂进统一唤醒信号。其五，**「角色决定循环形态」**：agent 的主循环与「后台摘要循环」应该是两套代码而不是一个开关。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/engine_loop.py` | `EngineLoop` | 引擎批处理循环 |
| `lmdeploy/pytorch/engine/engine_loop.py` | `EngineLoopConfig` | 循环配置（依赖注入用） |
| `lmdeploy/pytorch/engine/engine_loop.py` | `RunableEventAsync` | 「有事可做」的可等待信号 |
| `lmdeploy/pytorch/engine/engine_loop.py` | `RunableEventAsync.has_unfinished` | 合并调度器与引擎本地的可做判断 |
| `lmdeploy/pytorch/engine/engine_loop.py` | `CounterEvent` | 计数式事件（多等待者不漏唤醒） |
| `lmdeploy/pytorch/engine/engine_loop.py` | `EngineLoopConfig.from_engine` | 从引擎造配置 |
| `lmdeploy/pytorch/engine/engine_instance.py` | `EngineInstance` | 引擎实例 |
| `lmdeploy/pytorch/engine/engine_instance.py` | `SharedStore` | 实例间共享存储 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/engine/engine_loop.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/engine_loop.py)
- [Python 文档：asyncio.Event](https://docs.python.org/3/library/asyncio-sync.html#asyncio.Event)
- [lmdeploy 文档：引擎与调度](https://lmdeploy.readthedocs.io/en/latest/index.html)

## 与主核 / AI 的关系

lmdeploy 的引擎循环与主核（多模态数据库内核）的 **PostgreSQL 后端主循环** 在「**没有活干时怎么办**」这个问题上同构，而两者的答案差异正好照出了两种系统的气质。

**「空闲等待」在数据库里是 `WaitEvent`，在推理引擎里是 `RunableEventAsync`。** PostgreSQL 的后端进程在无事可做时睡在 latch 上，**被唤醒的条件是「有人要访问我保护的共享结构」**——**这是一个「有人来找我」的信号**。lmdeploy 的 `RunableEventAsync` 的唤醒条件是「我自己有活可做」——**这是一个「我有事要做」的信号**。

**「谁被唤醒」的方向相反，所以复杂度分布也相反。** PostgreSQL 的后端是**被动**的——**它不决定自己该干什么，是别人（另一个后端、或者检查点进程）来唤醒它**；lmdeploy 的引擎是**主动**的——**它自己判断「我还有没有未完成的工作」，自己决定要不要继续**。

**这个差别导致了一组具体的机制差异**：

- **PostgreSQL 需要 latch 队列（`WaitEvent` + `WaitEventSet`）**——**因为唤醒方是别人**，所以要有「登记等待意图」的机制；
- **lmdeploy 需要 `has_unfinished()` 这样的自我判断**——**因为唤醒方是自己**，所以每次处理完都要重新问一遍。

**「计数式事件 vs 单次事件」的差异则来自「等待者数量」。** PostgreSQL 的 latch 等待通常是**一个后端等一个 latch**，所以单次唤醒就够；**lmdeploy 的 `CounterEvent` 要处理「多个等待者」**——**因为引擎循环与若干个后台协程（I/O 完成回调、投机解码等待）可能同时在等**。**「等待者数量」决定事件要不要计数**。

**「额外检查器钩子」在数据库里对应「后台进程的唤醒源」。** PostgreSQL 的 `bgwriter`（后台写进程）由 `BgwriterStart` 唤醒，checkpointer 也有自己的触发源——**每个后台进程有自己的一组「该醒了」的条件**。**lmdeploy 的 `extra_runable_checker` 是同一个思路的轻量版**——**用一个钩子把引擎本地的条件并进统一信号，而不必让调度器知道细节**。

**「role 决定循环形态」在数据库里对应「进程类型决定主循环」。** PostgreSQL 的后台进程各有各的主循环（checkpointer、walwriter、bgwriter、autovacuum）——**它们不是同一个循环加开关，而是不同的代码**。**lmdeploy 的 `role` + `num_speculative_tokens` 决定循环行为，是完全同构的判断**。

**「空闲自检」两边都有。** 主核在空闲期做 checkpoint、页整理、统计更新（见 vllm/sglang 那组页里的 `on_idle` 对照）；lmdeploy 在 `has_unfinished()` 为假时阻塞。**差别是数据库的空闲维护是「主动做」，推理引擎的空闲是「被动等」**——**因为推理引擎的 GPU 在空闲时没有可维护的东西（模型权重是静态的）**。

对 agent 工程最直接的价值有五条。其一，**「有事可做 ≠ 有新请求」**：agent 的引擎在工具调用完成、外部事件到达时也要醒。其二，**「处理完重新判断」**：agent 的事件循环不能只在收到事件时置位。其三，**「计数式事件避免漏唤醒」**：agent 的多个会话等同一个调度器时不能漏。其四，**「扩展点用钩子」**：agent 的引擎本地状态（工具结果、记忆更新）应挂进统一唤醒信号。其五，**「角色决定循环形态」**：agent 的主循环与后台摘要循环应该是两套代码而不是一个开关。
