---
project: lmdeploy
feature: api-server
title: API 服务
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/serve/openai/api_server.py
    symbols: [APIServer, ServerContext, ConcurrencyLimitMiddleware]
---

# API 服务

## 一句话职责

把 HTTP 请求接到推理引擎上：管会话、管并发上限、管服务排空，并把这套 OpenAI 兼容的接口层与具体引擎实现隔开。

## 机制是什么

**「HTTP 层」看起来是最不需要解释的一层**，但它承担了几个真实的问题。

**第一个问题是「会话的生命周期」。** **HTTP 是无状态的，而 lmdeploy 的引擎是有状态的**（见 [a01](a01-engine.md) 的 `ADD_SESSION` / `ADD_MESSAGE`）。**所以中间必须有一层「HTTP 请求 ↔ 引擎会话」的映射**。

**第二个问题是「并发上限」。** **如果所有 HTTP 请求都直接打进引擎，引擎的批处理器会被塞满**——**而 GPU 只能同时处理有限的批**。**超出的请求应该在 HTTP 层排队，而不是在引擎里排队**。**理由是：HTTP 层排队可以看到全局的请求数，引擎层只能看到批**。

**第三个问题是「服务排空（draining）」**。**服务重启或下线时，正在跑的请求要跑完，新的请求要拒绝**——**这是任何生产服务的必需能力**。

**第四个问题是「可观测」**。**每个请求要有 trace**——**谁在什么时候调了什么、耗时多少、消耗多少 token**。

**第五个问题是「双引擎的隔离」**。**lmdeploy 有 turbomind 与 pytorch 两套引擎，API 层要能对接任意一套**——**这要求 API 层不依赖任何具体引擎的内部结构**。

## 怎么实现的

**`_TracingFastAPI` 是一个定制的 FastAPI 子类**：

```python
class _TracingFastAPI(FastAPI):
    def build_middleware_stack(self):
```

**它重写了 `build_middleware_stack`**——**这是 FastAPI / Starlette 提供的钩子**，**用来在标准中间件栈里插入自定义的中间件**。**「通过重写钩子而不是改框架源码」是扩展框架的标准做法**。

**`ServerContext` 是「服务端上下文」**：

```python
class ServerContext:
    def __init__(self):
        ...
    @property
    def engine_config(self):
    @property
    def session_manager(self):
    def create_session(self, user_session_id: int | None = None) -> Session:
    def find_session(self, user_session_id: int) -> Session | None:
```

**四个方法的分工**：

- **`engine_config` 与 `session_manager` 是 `@property`**——**「惰性访问」**，**避免在上下文构造时就依赖尚未就绪的组件**。**这在启动顺序有依赖时很重要**；
- **`create_session(user_session_id=None)`**：**「用户会话 ID 可选」**——**不传就自动分配**；
- **`find_session(user_session_id)`**：**「按用户 ID 找会话，找不到返回 None」**——**返回 None 而不是抛异常，说明「找不到」是正常情况**（比如会话已过期）。

**「用 `user_session_id` 作为外部标识」是会话式 API 的关键设计**——**客户端拿着自己的 ID，服务端内部映射到引擎会话**。**这让客户端可以在多次请求间保持上下文，而服务端可以自由地重建引擎会话**。

**`APIServer` 继承 `uvicorn.Server`**：

```python
class APIServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, draining: Event):
```

**「继承 uvicorn 的 Server」而不是「用 uvicorn 跑」**——**这意味着可以定制它的行为**。**`draining: Event` 是一个线程事件**——**「排空」状态由外部（信号处理器）设置，Server 读到它就知道该停止接受新连接**。

**「排空用 `threading.Event`」是正确的**：**它是线程同步原语，而 uvicorn 的信号处理在主线程**——**用 asyncio.Event 反而要在事件循环与信号处理之间搭桥**。

**`ConcurrencyLimitMiddleware` 是一个 HTTP 中间件**：

```python
class ConcurrencyLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app: FastAPI, max_concurrent_requests: int):
```

**「BaseHTTPMiddleware」是 Starlette 的基类**——**它能拦截请求与响应**。**「并发上限放在中间件层」而不是「路由处理函数里」**——**因为中间件是统一的入口，所有路由都受约束**。

**注意一个细节**：`BaseHTTPMiddleware` 在 Starlette 里是**有性能代价的**（它用 `anyio` 的内存流包装请求体，**破坏了流式处理**）。**「中间件层做限流有代价」是所有 HTTP 框架的共同取舍**——**更高效的做法是在连接层限流或用信号量放在路由里**。

**`handle_torchrun` 与 `dummy_get_device_id` 这两个函数很有意思**：

```python
def handle_torchrun():
    ...
def dummy_get_device_id():
    ...
```

**`handle_torchrun` 是「识别 torchrun 启动环境」**——**torchrun 会设置 `RANK` / `WORLD_SIZE` / `LOCAL_RANK` 环境变量**。**lmdeploy 要用它来决定「我这个进程是第几个 worker」**。

**`dummy_get_device_id` 是一个「假实现」**——**「在拿不到设备号时返回一个默认值」**。**这通常发生在「CPU 模式」或「测试模式」**——**用一个假值让上层逻辑继续走**，**而不是抛异常**。**「提供可用的降级路径」比「明确失败」更适合这类基础设施函数**。

**`register_to_proxy(context)` 是「向代理注册」**——**在多实例部署里，实例要把自己注册到一个代理/服务发现上**，**代理才知道要把流量分给谁**。**这与 [f02](f02-dp-controller.md) 里 sglang 的「bootstrap server 做配对」是同一类机制**。

**`set_parsers(context, ...)` 是「设置响应解析器」**——**把 [f02](f02-response-parser.md) 的解析器实例挂到上下文里**。

**`create_lifespan_handler(backend_config, ...)` 是「FastAPI 的 lifespan 钩子」**——**FastAPI 有「启动时 / 关闭时」两个回调点**，**用来建引擎、拆引擎**。

**`serve(model_path, ...)` 是「一键启动」的入口**——**它把上面所有东西组装起来**。

**`is_engine_sleeping()` 是一个模块级函数**——**「引擎是否处于睡眠状态」**（见 [a01](a01-engine.md) 的 `_SLEEPING_TAGS`）。**这是「引擎可以被休眠」这个运维能力的查询入口**。

## 关键取舍

**源码事实：** `_TracingFastAPI(FastAPI)` 重写 `build_middleware_stack`。

**源码事实：** `ServerContext` 提供 `engine_config` / `session_manager` 两个 `@property`，以及 `create_session(user_session_id=None)` 与 `find_session(user_session_id)`（返回 `Session | None`）。

**源码事实：** `APIServer(uvicorn.Server)` 的 `__init__(self, config: uvicorn.Config, draining: Event)`。

**源码事实：** `ConcurrencyLimitMiddleware(BaseHTTPMiddleware)`，`__init__(self, app: FastAPI, max_concurrent_requests: int)`。

**源码事实：** 模块级函数含 `handle_torchrun()` / `dummy_get_device_id()` / `register_to_proxy(context)` / `set_parsers(context, ...)` / `create_lifespan_handler(backend_config, ...)` / `serve(model_path, ...)` / `is_engine_sleeping()`。

**架构推论：** 「会话映射层」是**「无状态协议与有状态引擎之间的必要中介」**。**HTTP 天生无状态、引擎天生有状态**——**要么客户端每次重发全部上下文（浪费 prefill、破坏前缀缓存），要么服务端维护会话**。**lmdeploy 选了后者**，**这与 sglang 的 `SessionParams`、vllm 的会话管理是同一趋势**。**代价是「服务端要管会话的过期与清理」**。

**架构推论：** 「并发上限在 HTTP 层而不是引擎层」体现**「能看见全局的地方就该在那里限流」**。**引擎层的批是动态的，HTTP 层能看到「总共有多少请求在等」**。**在错误层次限流，会出现「引擎被塞满但 HTTP 层显示正常」**。

**架构推论：** 「排空用线程 Event」是**「同步原语要与信号的执行上下文匹配」**的具体体现。**uvicorn 的信号处理器在主线程，事件循环在另一个上下文**——**跨上下文用 `threading.Event` 比强行搭 asyncio 的桥简单可靠**。

**架构推论：** 「`dummy_get_device_id` 提供假值而不是抛异常」是**「基础设施函数的可用性优先」**。**这类函数在启动早期、测试环境、CPU 模式下都会被调用**，**抛异常会让这些场景完全跑不起来**。**代价是「设备号错了要靠别处发现」**。

**架构推论：** 「重写 `build_middleware_stack` 而不是改框架」是**「用钩子而非修改」**的扩展原则。**这让框架升级不会冲突**——**代价是「钩子的行为随框架版本变化」，需要跟进**。

**架构推论：** 「`find_session` 返回 None 而不是抛异常」区分了**「正常的未命中」与「真正的错误」**。**会话查找失败是业务常态（会话过期、客户端重启），不是异常**。

对 agent 工程最直接的价值有五条。其一，**「会话映射层」**：agent 的 HTTP 接口普遍无状态，而 agent 的上下文有状态，**必须有这层中介**。其二，**「并发上限放在能看到全局的地方」**：agent 的限流若放在下游，会出现「上游显示正常、下游已过载」。其三，**「排空能力是生产必需」**：agent 服务重启前必须能拒绝新请求、等旧请求跑完。其四，**「正常未命中不是异常」**：agent 的会话查找失败应返回空而不是报错。其五，**「同步原语要与执行上下文匹配」**：agent 的信号处理与事件循环之间要用线程 Event 而不是硬搭桥。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/serve/openai/api_server.py` | `APIServer` | 基于 uvicorn 的服务主体 |
| `lmdeploy/serve/openai/api_server.py` | `ServerContext` | 服务端上下文（配置 / 会话管理） |
| `lmdeploy/serve/openai/api_server.py` | `ServerContext.create_session` | 创建或复用会话 |
| `lmdeploy/serve/openai/api_server.py` | `ServerContext.find_session` | 按用户 ID 查会话 |
| `lmdeploy/serve/openai/api_server.py` | `ConcurrencyLimitMiddleware` | 并发上限中间件 |
| `lmdeploy/serve/openai/api_server.py` | `_TracingFastAPI` | 注入追踪中间件的 FastAPI 子类 |
| `lmdeploy/serve/openai/api_server.py` | `handle_torchrun` | 识别 torchrun 启动环境 |
| `lmdeploy/serve/openai/api_server.py` | `register_to_proxy` | 向代理注册本实例 |
| `lmdeploy/serve/openai/api_server.py` | `create_lifespan_handler` | FastAPI 启停钩子 |
| `lmdeploy/serve/openai/api_server.py` | `is_engine_sleeping` | 查询引擎是否休眠 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/serve/openai/api_server.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/serve/openai/api_server.py)
- [FastAPI 文档：中间件与 lifespan](https://fastapi.tiangolo.com/advanced/middleware/)
- [Uvicorn 文档：部署与服务器](https://www.uvicorn.org/deployment/)

## 与主核 / AI 的关系

lmdeploy 的 API 服务与主核（多模态数据库内核）在「**协议层与引擎层的边界**」这个问题上同构，但两者的边界画在完全不同的地方——**这个差异恰好照出��类系统的服务模型**。

**PostgreSQL 的「协议层」是 frontend/backend 进程对，C 的协议实现与存储引擎几乎完全解耦。** **一个客户端可以用不同的协议（简单查询 / 扩展查询 / 二进制）连同一个数据库，而存储引擎完全不知道自己被用什么协议访问**。**lmdeploy 的 `serve/openai/` 与 `pytorch/` / `turbomind/` 的分离是同一形态**。

**但 PostgreSQL 有三套协议而 lmdeploy 只有一套——这反映了两者的生态压力不同。** **PG 要接各种老客户端、GUI 工具、不同语言的驱动**；**推理服务的客户端生态高度集中在 OpenAI 协议上**（因为 OpenAI 事实上定义了这个领域的接口标准）。**「协议的统一程度由生态的集中度决定」**。

**「会话映射层」在 PostgreSQL 里有精确对应：会话与后端进程。** **PG 的一个客户端连接对应一个 backend 进程**，**会话状态（`SET` 参数、临时表、事务状态）活在这个进程里**。**HTTP 请求与引擎会话的映射，是同一个模式在无状态协议下的复刻**。

**「并发上限在 HTTP 层」在 PG 里对应「`max_connections` 与连接池」**。**PG 的连接数上限在服务端入口检查**（`ProcessStartupPacket` 里拒绝超限连接），**而不是在执行器里**——**理由与 lmdeploy 完全一致：服务端入口能看到全局**。

**「排空能力」在 PG 里对应「优雅关闭（smart shutdown vs fast shutdown）」**。**PG 的 `pg_ctl stop -m smart` 会等所有会话结束**；**`-m fast` 会终止活跃连接**。**lmdeploy 的 `draining` Event 是同一语义的简化版**——**「停止接受新请求，但让在跑���跑完」**。

**「`dummy_get_device_id` 提供假值」在 PG 里对应「某些配置项在启动早期拿不到时的默认值」**。**PG 的 `postmaster` 启动分很多阶段**，**某些配置要到特定阶段才确定**，**在此之前的查询用一个合理的默认值**。**「分阶段启动 + 阶段性默认值」是所有复杂守护进程的通用模式**。

**但有一处主核明显更成熟，值得借鉴。** **PG 的 `postmaster` 会 fork 出 `postmaster.opts` 记录启动参数**，**这样重启时能用同一套参数**；**还会用共享内存里的状态位记录「某个后端正在干什么」**，**以便崩溃后清理**。**lmdeploy 的 API 层没有对应的「崩溃后状态回收」机制**——**因为它的状态全在 GPU 进程里，进程挂了就没了**。

**一个更根本的差别：PG 的会话状态是「可持久化」的，推理的会话状态是「易失」的」。** **PG 的临时表在进程重启后会消失，但普通表不会**；**推理引擎的会话上下文在引擎重启后全部消失**——**所以推理服务必须容忍「会话丢失」，而数据库不能**。**「会话状态的持久性等级决定了 API 的错误语义」**。

对 agent 工程最直接的价值有五条。其一，**「会话映射层」**：agent 的 HTTP 接口普遍无状态，而 agent 的上下文有状态，必须有这层中介。其二，**「并发上限放在能看到全局的地方」**：agent 的限流若放在下游，会出现「上游显示正常、下游已过载」。其三，**「排空能力是生产必需」**：agent 服务重启前必须能拒绝新请求、等旧请求跑完。其四，**「正常未命中不是异常」**：agent 的会话查找失败应返回空而不是报错。其五，**「会话状态的持久性等级决定 API 的错误语义」**：agent 若上下文易失，**API 契约必须允许「会话失效」这一种错误**。
