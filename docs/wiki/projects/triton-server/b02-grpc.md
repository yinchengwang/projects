---
project: triton-server
feature: grpc
title: gRPC 前端
page_type: feature
schema_version: 1
refs:
  - path: src/grpc/grpc_server.h
    symbols: [Server, Create, Options, SslOptions, KeepAliveOptions]
  - path: src/grpc/grpc_server.cc
    symbols: [Server, SharedMemoryManager, TraceManager]
---
## 一句话职责

接住 gRPC 推理请求，并提供比 HTTP 更细的连接控制：SSL、keepalive、优雅停机。

## 机制是什么

**Triton 同时提供 HTTP 与 gRPC 两套前端**，**它们共享同一个核心**（`TRITONSERVER_Server`），**各自持有自己的共享内存管理器与追踪管理器引用**。

**gRPC 前端比 HTTP 前端多出来的能力集中在「连接管理」**：

1. **SSL/TLS**：**证书、私钥、CA 的配置**；
2. **KeepAlive**：**心跳间隔、空闲超时、keepalive 探测**；
3. **优雅停机的两阶段**：**「停止接受新连接」与「等待已有连接关闭」是分开的两个操作**。

**第三点是「两阶段停机」**——**这是所有长连接服务的标准做法**：

- **`DisableNewConnections()`**：**不再接受新连接**；
- **`WaitForConnectionsToClose(exit_timeout_secs, service_name)`**：**等已有的连接自然结束**；
- **`GracefulStop(exit_timeout_secs, service_name)`**：**把上面两步合起来做**。

**「先关门再等客」比「直接关门」优雅**——**在途请求不会被打断**。

## 怎么实现的

**`Server` 类的公开接口就是这套能力清单**：

```cpp
class Server {
 public:
  static TRITONSERVER_Error* Create(
      const std::shared_ptr<TRITONSERVER_Server>& tritonserver,
      triton::server::TraceManager* trace_manager,
      const std::shared_ptr<SharedMemoryManager>& shm_manager,
      const Options& server_options, std::unique_ptr<Server>* server);

  TRITONSERVER_Error* Start();
  TRITONSERVER_Error* GracefulStop(
      uint32_t* exit_timeout_secs = nullptr,
      const std::string& service_name = "gRPC");
  TRITONSERVER_Error* Stop();
  TRITONSERVER_Error* DisableNewConnections();
  TRITONSERVER_Error* WaitForConnectionsToClose(
      uint32_t* exit_timeout_secs, const std::string& service_name);
```

**「`service_name` 参数带默认值 `"gRPC"`」**——**这个参数会出现在错误消息里**，**让用户知道是哪个服务出的问题**。**「错误消息要指明来源」**。

**「`exit_timeout_secs` 是输出参数（`uint32_t*`）」**——**它既是输入（期望的超时）又是输出（实际用了多久）**。**这个双用途有点微妙，但很实用**——**调用方既设置了它，又能从它读回实际值**。

**`Options` 是「服务器选项」**——**它聚合了三个子配置**：

- **`SocketOptions`**：**socket 层**（**端口、地址、复用**）；
- **`SslOptions`**：**TLS**（**证书、私钥、CA、客户端验证**）；
- **`KeepAliveOptions`**：**心跳**。

**三个 `Get*Options` 静态方法各自从「选项 map」里解析出一类配置**：

```cpp
  static TRITONSERVER_Error* GetSocketOptions(
      SocketOptions& options, UnorderedMapType& options_map);
  static TRITONSERVER_Error* GetSslOptions(
      SslOptions& options, UnorderedMapType& options_map);
  static TRITONSERVER_Error* GetKeepAliveOptions(
      KeepAliveOptions& options, UnorderedMapType& options_map);
```

**「每个配置域一个解析函数」是好的组织方式**——**每个函数短、易测、职责单一**。

**`UnorderedMapType` 是「选项字典」**——**从命令行参数或配置文件来的键值对**。**用 `unordered_map` 而不是 `map` 说明「不关心顺序」**。

**`RestrictedFeatures` 出现在第二个 `Create` 重载里**——**与 HTTP 前端一致**（见 [b01](b01-http.md)）。

**私有构造函数 + 静态 `Create`** 是**「工厂模式」**——**因为构造过程可能失败（返回错误），而 C++ 构造函数不能返回错误**。**这是 C++ 里处理「构造可能失败」的标准手法**。

## 关键取舍

**源码事实：** `src/grpc/grpc_server.h` 定义 `class Server`（两个 `Create` 重载；公开方法 `Start` / `GracefulStop(uint32_t* exit_timeout_secs = nullptr, const std::string& service_name = "gRPC")` / `Stop` / `DisableNewConnections` / `WaitForConnectionsToClose(uint32_t*, const std::string&)`；私有静态 `GetSocketOptions` / `GetSslOptions` / `GetKeepAliveOptions`）、`struct SocketOptions` / `struct SslOptions` / `struct KeepAliveOptions` / `struct Options`；`src/grpc/grpc_server.cc` 引用 `Server` / `SharedMemoryManager` / `TraceManager`。

**架构推论：** 「两阶段停机」是**「长连接服务的必要礼仪」**。**这与 PostgreSQL 的 smart shutdown 完全同构**——**先拒绝新连接，等已有会话结束，超时才强制**。**主核若提供网络接口，这个两阶段停机是必需的**。

**架构推论：** 「工厂 + 私有构造」是**「C++ 里处理『构造可能失败』的标准手法」**。**主核是 C 语言，**没有构造函数，**所以它用「返回错误码的 init 函数」**——**同一问题的两种语言解法**。

**架构推论：** 「每个配置域一个解析函数」是**「配置解析要可单测」**。**三个短函数各自测自己的域，**比一个三百行的大函数好测得多**。

**架构推论：** 「`service_name` 进错误消息」是**「多服务共处时要能区分来源」**。**Triton 同时跑 HTTP 与 gRPC，**出错时用户要知道是哪个**。

**架构推论：** 「`exit_timeout_secs` 兼作输入输出」是**「一个参数承担两个相关职责」**的实用取舍，**代价是语义不够纯**。

**而有一处主核明显更成熟：「TLS 配置要能表达证书轮转」。** **Triton 的 `SslOptions` 在启动时解析一次**；**生产环境的证书要定期轮转**——**「启动时读一次的证书」是运维上的隐患**。**PostgreSQL 的 `ssl_cert_file` 同样在启动时读，**但 PG 社区有明确的「reload」讨论**——**两边都还有改进空间**。

对 agent 工程最直接的价值有五条。其一，**「两阶段停机」**：agent 的长连接服务要先关门再等客。其二，**「工厂 + 私有构造处理『构造可能失败』」**：agent 的资源初始化要能返回错误。其三，**「每个配置域一个解析函数」**：agent 的配置解析要可单测。其四，**「错误消息要指明来源」**：agent 的多服务部署要能区分错误来自谁。其五，**「TLS 证书轮转是运维隐患」**：agent ���生产部署要考虑证书更新路径。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/grpc/grpc_server.h` | `Server` | gRPC 服务（两个 `Create` 重载） |
| `src/grpc/grpc_server.h` | `Server::Start` / `Stop` | 启动与停止 |
| `src/grpc/grpc_server.h` | `Server::GracefulStop` | 优雅停机（默认 `service_name = "gRPC"`） |
| `src/grpc/grpc_server.h` | `Server::DisableNewConnections` | 停止接受新连接 |
| `src/grpc/grpc_server.h` | `Server::WaitForConnectionsToClose` | 等待已有连接结束 |
| `src/grpc/grpc_server.h` | `Options` / `SocketOptions` / `SslOptions` / `KeepAliveOptions` | 三类连接配置 |
| `src/grpc/grpc_server.h` | `GetSocketOptions` / `GetSslOptions` / `GetKeepAliveOptions` | 按域解析选项 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/grpc/grpc_server.h](https://github.com/triton-inference-server/server/blob/main/src/grpc/grpc_server.h)
- [Triton 文档：gRPC API](https://github.com/triton-inference-server/server/blob/main/docs/protocol/extension_grpc_api.md)
- [gRPC 官方文档](https://grpc.io/docs/what-is-grpc/core-concepts/)

## 与主核 / AI 的关系

Triton 的 gRPC 前端与主核（多模态数据库内核）的**连接管理与停机机制**在「**长连接服务怎么优雅地退出**」这个问题上几乎完全同构——**而且 PG 在这个领域比 Triton 走得远得多**。

**「两阶段停机」在主核里有教科书级对应：PostgreSQL 的 shutdown 模式。** **PG 有三种停机模式**：

- **`smart`**：**等所有会话自己结束**才停；
- **`fast`**：**终止活跃会话，回滚未完成事务**；
- **`immediate`**：**立即中止所有进程**，**不保证数据一致性**（**需要崩溃恢复**）。

**这个分级比 Triton 的「优雅 / 停止」两档更细**。**「分级的退出策略」是主核值得推广到 agent 服务的做法**——**「等多久」「能不能中断在途事务」「要不要保证一致性」是三个独立的问题**。

**「`DisableNewConnections` 先于 `WaitForConnectionsToClose`」在主核里有精确对应：PG 的 `postmaster` 在关停时先停止接受新连接。** **PG 的实现里 `PostmasterStateMachine()` 有 `PM_WAIT_BACKENDS` 状态**，**先让 backend 退出，再清理共享内存**。

**「工厂 + 私有构造」在主核里有精确对应：主核的 `db_open` 系列函数。** **C 语言没有构造函数，**所以主核用「返回错误码的 init 函数」**：*`db_open(...)` 返回 `DB_E_*` 错误码*。**同一问题的两种语言解法**——**C++ 用构造失败 + 工厂，**C 用返回值。

**「每个配置域一个解析函数」在主核里有精确对应：主核的 `engine/db/` 里按层分文件的解析逻辑。** **主核的纪律是「新文件不超过 800 行」**，**这强制把长逻辑拆成多个短函数**。**Triton 用「一个函数一个配置域」达到同样效果**。

**「`service_name` 进错误消息」在主核里有精确对应：主核的 `DB_E_*` 错误码分层。** **主核的内部错误码是 `E_<层>_<序号>`**（**如 `E_STORAGE_003`**）——**「错误要能看出来自哪一层」**。**Triton 的 `service_name` 是同一目的的轻量版**。

**「TLS 证书轮转」这个运维问题在主核里也有，而且 PG 给出了部分答案。** **PG 的 `ssl_cert_file` 在启动时读入内存**，**但 PG 社区长期讨论「支持证书热重载」**——**至今未完全实现**。**这说明「启动时读一次的证书」是行业通病**。

**而主核在这一点上有一个 Triton 没有的优势：「PG 有专门的配置重载信号 `SIGHUP`」。** **它能重载 `postgresql.conf` 的大部分参数**（**但不含证书、不含 `shared_buffers`**）。**「哪些能热改、哪些不能」被显式区分**——**这比「一启动就固定」要清晰**。

**对 agent 服务的直接启示**：**agent 若要提供网络接口，**「TLS 证书 + 运行时配置 + 资源池」三类参数的热更新能力要分别设计**——**资源池不能热改，证书应该能热改，配置最容易热改**。

**「`exit_timeout_secs` 兼作输入输出」在主核里有精确对应：PG 的 `pg_ctl stop -t <秒>` 与 `timeout` 参数。** **PG 的 `pg_ctl` 会等 PostgreSQL 退出，超时就强杀**——**「用户给的是期望超时，实际耗时是另一个数」**。

对 agent 工程最直接的价值有五条。其一，**「退出策略要分级」**：agent 的停机要区分「等在途跑完」与「强行中断」与「放弃一致性」。其二，**「两阶段停机」**：agent 的长连接服务要先关门再等客。其三，**「配置域拆分让解析可单测」**：agent 的配置解析要按域拆开。其四，**「TLS 证书轮转是运维隐患」**：agent 的生产部署要考虑证书更新路径。其五，**「哪些参数能热改要显式区分」**：agent 的配置重载要说明边界。
