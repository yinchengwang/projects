---
project: nebula
feature: query-execution
title: 查询引擎的实例执行与会话管理
page_type: feature
schema_version: 1
refs:
  - path: src/graph/service/QueryEngine.cpp
    symbols: [QueryEngine, execute, PlannersRegister, ServerBasedSchemaManager]
  - path: src/graph/service/QueryInstance.cpp
    symbols: [QueryInstance, execute, validateAndOptimize, findBestPlan]
  - path: src/graph/session/GraphSessionManager.cpp
    symbols: [GraphSessionManager, createSession, findSession, reclaimExpiredSessions]
  - path: src/interface/graph.thrift
    symbols: [AuthResponse, ExecutionResponse, GraphService]
---

## 一句话职责

把 graph.thrift 的查询请求包装成带 session 的 QueryContext，经解析、校验、优化后由 Scheduler 异步驱动执行器，并把结果与错误回填到 ExecutionResponse。

## 机制是什么

**graphd 的服务入口在 `QueryEngine`**。`src/graph/service/QueryEngine.cpp` 的 `QueryEngine::init` 负责初始化全局组件：从 `FLAGS_meta_server_addrs` 连接 metad，创建 `ServerBasedSchemaManager` 与 `ServerBasedIndexManager` 供 planner 查询 schema，调用 `PlannersRegister::registerPlanners()` 注册所有 planner，装配 `RuleSet::DefaultRules()`、`QueryRules0()`、`QueryRules()` 三组优化规则，并启动内存监控线程。`QueryEngine::execute(RequestContextPtr rctx)` 是每条请求的入口：它构造 `QueryContext`（持有 request context、schema/index manager、optimizer），然后交给 `QueryInstance`。

**`QueryInstance` 是一次查询的生命周期宿主**。构造函数接收 `unique_ptr<QueryContext>` 与 `Optimizer*`，创建 `AsyncMsgNotifyBasedScheduler`，并调用 `session()->addQuery(qctx_.get())` 把当前查询登记到 session——这样 `KILL QUERY` 与超时回收才有句柄。`QueryInstance::execute` 的完整流程是：`validateAndOptimize()` → `explainOrContinue()` → `scheduler_->schedule()`，返回一个 folly Future；成功走 `onFinish()`，失败走 `onError()`，并分别捕获 `ExecutionError`、`std::exception` 与未知异常。**整条链是异步的，graphd 线程不会被单个慢查询阻塞**。

**`validateAndOptimize` 把三级 IR 串起来**。`src/graph/service/QueryInstance.cpp` 中它先调 `GQLParser(qctx()).parse(rctx->query())` 得到 `Sentence` 树，统计句子数并上报 `kNumSentences` 指标；再调 `Validator::validate(sentence_.get(), qctx())` 做语义校验；最后 `findBestPlan()` 调优化器产生执行计划，并记录 `kOptimizerLatencyUs`。源码注释明确说明：**优化器错误不直接返回给用户，因为错误信息通常难以理解，只记日志**。EXPLAIN 语句在 `explainOrContinue()` 阶段截断，直接把计划描述写入响应。

**Session 是 graphd 唯一的有状态对象**。`src/graph/session/GraphSessionManager.cpp` 管理 `ClientSession` 的创建、查找与回收：`createSession` 在 metad 注册会话，`findSession` 先查本地缓存 `findSessionFromCache`，未命中时 `findSessionFromMetad` 拉取；`reclaimExpiredSessions` 周期性回收空闲超时会话，`updateSessionsToMeta` 把使用量同步回 metad。`src/graph/session/ClientSession.cpp` 用 `folly::RWSpinLock` 保护查询集合，`addQuery` / `deleteQuery` / `markQueryKilled` 支持查询级取消。`src/interface/graph.thrift` 定义 `AuthResponse`（认证结果）与 `ExecutionResponse`（查询结果），`GraphService` 是 thrift 服务名。

## 怎么实现的

**请求到结果的完整链路**：客户端通过 `GraphService` 的 `execute` 方法发送查询文本与 session id → `QueryEngine::execute` 构造 `RequestContext`（含 query、session、response）与 `QueryContext` → `QueryInstance` 登记查询到 session → `validateAndOptimize` 依次完成解析、校验、优化 → Scheduler 把 `PlanNode` 树转成 `Executor` 并调度 → 执行器通过 `StorageClient` 访问 storaged → 结果经 `fillRespData` 写入 `ExecutionResponse`。`onFinish` 从 session 移除查询并回调 thrift 层发送响应。

**异常与资源边界是显式的**：`QueryInstance::execute` 的 `try/catch` 捕获 `std::bad_alloc` 并转成 `Status::GraphMemoryExceeded`（错误码 `E_GRAPH_MEMORY_EXCEEDED`），这是 graphd 的内存护栏；`Executor::checkMemoryWatermark` 在执行器层面再次检查水位。`QueryEngine::setupMemoryMonitorThread` 周期检查进程内存，高水位时拒绝新查询。**两层护栏防止一条大查询拖垮整个 graphd**。

**session 的双重存储**：本地缓存加速热路径，metad 保存权威状态以支持跨 graphd 的会话恢复与配额统计。`GraphSessionManager::fastNowInMicroSec` 提供微秒级时间戳，`ClientSession::charge()` 更新权限与空间信息，`idleSeconds()` 判断是否超时。`reclaimExpiredSessions` 在后台线程里清理，避免请求路径上的锁竞争。

**stats 与 profiling 贯穿始终**：`QueryInstance` 上报句子数、优化耗时、慢查询；`ExecutionContext` 收集每个执行器的 `ProfilingStats`；`EXPLAIN ANALYZE` 把这些数据随 `PlanDescription` 返回。**可观测性不是外挂，而是执行流程的一部分**。

## 关键取舍

**源码事实：** `src/graph/service/QueryInstance.cpp` 的 `execute()` 依次调用 `validateAndOptimize()`、`explainOrContinue()`、`scheduler_->schedule()`，并用 folly `.thenValue` / `.thenError` 处理结果；`validateAndOptimize()` 调 `GQLParser(qctx()).parse`、`Validator::validate` 与 `findBestPlan()`，上报 `kNumSentences` 与 `kOptimizerLatencyUs`；构造函数创建 `AsyncMsgNotifyBasedScheduler` 并 `addQuery`。`QueryEngine.cpp` 的 `init()` 创建 `ServerBasedSchemaManager` / `ServerBasedIndexManager` 并注册 planner 与规则集。`GraphSessionManager.cpp` 有 `createSession`、`findSessionFromCache`、`findSessionFromMetad`、`reclaimExpiredSessions`、`updateSessionsToMeta`。

**架构推论：** 「graphd 无状态 + session 外置 metad」让任意 graphd 节点都能服务同一会话，代价是每次请求要多一次本地缓存查找或远程拉取——**用少量状态换取弹性扩缩**。

**架构推论：** 「查询登记到 session」让 KILL QUERY 与超时回收有统一句柄，避免执行中的查询成为孤儿——**生命周期归属必须在入口处确定**。

**架构推论：** 「优化器错误不外泄」说明 IR 层错误与用户可读错误是两套语言；agent 系统同样需要把内部异常翻译成用户可行动的建议。

**架构推论：** 「两层内存护栏」说明长驻服务必须同时有请求级与进程级保护，单一层面不足以防 cascading failure。

**而有一处主核明显更强：** 主核 `engine/db/` 的事务与 catalog 绑定在同一连接上，会话状态、事务边界与执行上下文共享一个结构；NebulaGraph 的 session 在 graphd、schema 在 metad、数据分片在 storaged，一条查询横跨三个组件，任何一处超时都要靠错误码与重试拼接。对 agent 工程而言，**「上下文放在哪里」直接决定回滚与重试的复杂度**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/graph/service/QueryEngine.cpp` | `QueryEngine` / `execute` | 请求入口与全局组件装配 |
| `src/graph/service/QueryEngine.cpp` | `PlannersRegister` / `ServerBasedSchemaManager` | planner 注册与 schema 访问 |
| `src/graph/service/QueryInstance.cpp` | `QueryInstance` / `validateAndOptimize` | 单次查询的解析校验优化链 |
| `src/graph/session/GraphSessionManager.cpp` | `GraphSessionManager` / `createSession` / `reclaimExpiredSessions` | 会话生命周期 |
| `src/interface/graph.thrift` | `AuthResponse` / `ExecutionResponse` / `GraphService` | 查询层协议结构 |

## 参考

- [NebulaGraph 官方仓库](https://github.com/vesoft-inc/nebula)
- [NebulaGraph 查询服务文档](https://docs.nebula-graph.io/master/5.deployment/1.compile/1.source-compile-with-docker/)
- [Apache Thrift 官方文档](https://thrift.apache.org/docs/)

## 与主核 / AI 的关系

主核 `engine/db/` 把连接、事务与执行上下文集中在一次会话内；NebulaGraph 用异步 Future 与外置 session 换取吞吐与弹性。

**第一，异步链是 agent 编排的原型。** `QueryInstance::execute` 的 `thenValue` / `thenError` 明确区分成功、业务错误与系统异常；agent 的多步工具调用同样需要为每一步定义这三类出口，而不是统一吞成一个字符串。

**第二，session 是长期运行的上下文锚点。** `addQuery` 让查询可被取消，`reclaimExpiredSessions` 让空闲会话自动回收；agent 的长会话也需要显式的查询登记与空闲回收，否则会话泄漏会累积内存。

**第三，schema 与数据分离要靠缓存弥合。** `ServerBasedSchemaManager` 把 metad 的 schema 缓存到 graphd；agent 读工具定义与权限配置时也需要类似的缓存与失效策略。

**第四，可观测性要内建。** `kNumSentences`、`kOptimizerLatencyUs`、`ProfilingStats` 让每条查询可诊断；agent 的每次工具调用也应记录输入、耗时与错误类型。

**第五，主核的事务上下文更集中。** 主核一次连接内的 xid 与 catalog 版本天然一致，NebulaGraph 要靠跨组件协议追平；agent 若把上下文拆到多个服务，必须为版本对齐设计显式协议。
