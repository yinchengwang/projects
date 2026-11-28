---
project: triton-server
feature: cli
title: 启动参数
page_type: feature
schema_version: 1
refs:
  - path: src/command_line_parser.h
    symbols: [TritonServerParameters, TritonParser, ParseException]
  - path: src/command_line_parser.cc
    symbols: [TritonParser, BuildTritonServerOptions, CheckPortCollision]
---
## 一句话职责

把几十个命令行选项与环境变量归一成一个参数结构，再把它翻译成服务器的 C API 选项。

## 机制是什么

**Triton 的参数数量是这批项目里最多的**——**因为它是「平台」而不是「引擎」**。

**参数可以分成七类**：

1. **身份与退出**：`server_id` / `exit_on_error` / `exit_timeout_secs`；
2. **模型仓库**：`model_repository_paths` / `control_mode` / `startup_models` / `repository_poll_secs`；
3. **模型加载**：`model_load_thread_count` / `model_load_retry_count` / `load_gpu_limit`；
4. **严格性**：`strict_model_config` / `strict_readiness` / `min_supported_compute_capability`；
5. **限流**：`rate_limit_mode` / `rate_limit_resources`；
6. **内存池**：`pinned_memory_pool_byte_size` / `cuda_pools`；
7. **可观测性**：`trace` 相关的一堆。

**第二个要点是「C++ 里的『默认值内联在结构体初始化列表里』」**——**这是 C++11 之后的标准做法**，**而且特别适合参数结构**。

**第三个要点是「用 `#ifdef` 裁剪编译期选项」**：

```cpp
#ifdef TRITON_ENABLE_GPU
  double min_supported_compute_capability_{TRITON_MIN_COMPUTE_CAPABILITY};
#else
  double min_supported_compute_capability_{0.0};
#endif  // TRITON_ENABLE_GPU
```

**「没编译 GPU 支持时，这个参数就没意义」**——**编译期就把它固定为 0**。

## 怎么实现的

**`TritonServerParameters` 的字段默认值就是一份「默认行为文档」**：

```cpp
struct TritonServerParameters {
  std::string server_id_{"triton"};
  bool exit_on_error_{true};
  bool strict_model_config_{false};
  bool strict_readiness_{true};
  int32_t exit_timeout_secs_{30};
  ...
  std::string repoagent_dir_{"/opt/tritonserver/repoagents"};
  std::string backend_dir_{"/opt/tritonserver/backends"};
```

**四个默认值值得注意**：

- **`exit_on_error_{true}`**：**模型加载失败就退出**——**「严格」是默认**；
- **`strict_model_config_{false}`**：**但模型配置不严格**——**允许模型目录里没有 `config.pbtxt`，用默认配置**；
- **`strict_readiness_{true}`**：**就绪检查严格**——**所有模型就绪才算就绪**；
- **`exit_timeout_secs_{30}`**：**退出超时 30 秒**。

**「严格模型配置」与「严格就绪」一个假一个真**，**这个组合很有意思**：**模型的配置可以宽松（方便快速部署），但服务的就绪状态必须准确（不能假装就绪）**。**「配置宽松但状态严格」是平台层的合理取舍**。

**模型仓库那一组**：

```cpp
  bool enable_model_namespacing_{false};
  bool enable_peer_access_{true};
  std::set<std::string> model_repository_paths_{};
  TRITONSERVER_ModelControlMode control_mode_{TRITONSERVER_MODEL_CONTROL_NONE};
  std::set<std::string> startup_models_{};
  // Interval, in seconds, when the model repository is polled for changes.
  int32_t repository_poll_secs_{15};
  // Number of threads to use for concurrently loading models
  uint32_t model_load_thread_count_{4};
  uint32_t model_load_retry_count_{0};
  std::map<int, double> load_gpu_limit_;
```

**四个机制**：

1. **`enable_model_namespacing`**：**模型名可以带命名空间**（**`org/model` 这样的层级**）；
2. **`enable_peer_access`**：**允许 GPU 之间直接互访**（**多卡推理必需**）；
3. **`control_mode`**：**模型控制模式**——**NONE（只加载不卸载）/ POLLED（轮询目录）/ EXPLICIT（显式 API 控制）**；
4. **`repository_poll_secs_{15}`**：**轮询间隔 15 秒**——**目录变了就重新加载**。

**「轮询目录」是 Triton 的模型热更新机制**——**它与 Docker 的 `docker pull` + 重启是两种热更新哲学**。

**`model_load_thread_count_{4}` 与 `model_load_retry_count_{0}`**——**加载失败默认不重试**。**「加载失败要重试」的默认值为 0，说明「默认快速失败」**。

**`load_gpu_limit_` 是「每个 GPU 的显存加载上限（比例）」**——**`std::map<int, double>` 是「设备号 → 比例」**。**这允许「一张卡上给模型分配 80% 显存」**。

**限流那一组**：

```cpp
  // FIXME: Once the rate limiter implementation is complete make
  // EXEC_COUNT the default.
  TRITONSERVER_RateLimitMode rate_limit_mode_{TRITONSERVER_RATE_LIMIT_OFF};
  std::vector<std::tuple<std::string, int, int>> rate_limit_resources_;
```

**「注释写「限流实现还没完成，先把 EXEC_COUNT 设为默认」」——**但代码里仍然是 `OFF`**。**这是一个 FIXME：功能写完了但默认没开**。

**「默认关闭限流」是一个值得注意的默认值**——**平台默认不限制用户，但用户可以打开**。

**内存池那一组**：

```cpp
  int64_t pinned_memory_pool_byte_size_{1 << 28};
  std::list<std::pair<int, uint64_t>> cuda_pools_;
  std::list<std::pair<int, size_t>> cuda_virtual_address_size_;
```

**「`1 << 28` = 256MB 的 pinned 内存」**——**pinned 内存是「页锁定内存」，它不能被换出，所以数据传输更快**。**「预先分配一块 pinned 池」是所有高性能网络服务的标准做法**。

**`cuda_pools_` 是「每个设备的显存池大小」**——**同样是「预先分配、按需复用」**。

**还有一条带 FIXME 的参数**：

```cpp
  // [FIXME] this option is broken after backend separation: this should have
  // controlled backend copy behavior but not properly propagate to backend
  // after separation, need to go through backend config.
  int32_t buffer_manager_thread_count_{0};
```

**「后端分离后这个选项失效了」**——**架构演进留下的痕迹**。**「参数失效后要有明确的 FIXME 说明为什么」是好实践**。

**`TritonParser` 是「解析器类」**——**它有 `Parse` / `Usage` / `FormatUsageMessage` / `BuildTritonServerOptions` / `CheckPortCollision` / `SetupOptionGroups` 等方法**。

**「`CheckPortCollision`」值得注意**——**检查端口是否被占用**。**「两个服务抢同一个端口」是部署时的常见错误**。

**「`SetupOptionGroups`」说明「参数按组组织」**——**帮助信息里分组展示**。

**`ParseException` 是「解析异常」**——**专门的异常类型**。

## 关键取舍

**源码事实：** `src/command_line_parser.h` 定义 `struct TritonServerParameters`（含 `server_id_{"triton"}` / `exit_on_error_{true}` / `strict_model_config_{false}` / `strict_readiness_{true}` / `exit_timeout_secs_{30}` / `min_supported_compute_capability_`（`#ifdef TRITON_ENABLE_GPU`）/ `repoagent_dir_{"/opt/tritonserver/repoagents"}` / `backend_dir_{"/opt/tritonserver/backends"}` / `enable_model_namespacing_{false}` / `enable_peer_access_{true}` / `control_mode_{TRITONSERVER_MODEL_CONTROL_NONE}` / `repository_poll_secs_{15}` / `model_load_thread_count_{4}` / `model_load_retry_count_{0}` / `load_gpu_limit_` / `rate_limit_mode_{TRITONSERVER_RATE_LIMIT_OFF}` / `pinned_memory_pool_byte_size_{1 << 28}` / `cuda_pools_` / `buffer_manager_thread_count_{0}`）、`class TritonParser`（`Parse` / `Usage` / `FormatUsageMessage` / `BuildTritonServerOptions` / `CheckPortCollision` / `SetupOptionGroups` / `ParseRestrictedFeatureOption` / `ParseTraceLevelOption` / `ParseTraceModeOption`）、`class ParseException`；`src/command_line_parser.cc` 2441 行。

**架构推论：** 「默认值内联在结构体初始化列表」是**「让默认行为一眼可见」**的做法。**主核的多模态内核若要有一堆可调参数，这个写法值得照搬**。

**架构推论：** 「配置宽松但状态严格」是**「平台层的成熟度体现」**。**「模型可以没有配置文件」降低了门槛，**但**「服务必须准确报告就绪状态」保证了可靠性**。**主核若提供「多模态解析的可选配置」，也应采用这个组合**。

**架构推论：** 「轮询目录实现热更新」是**「文件系统即 API」的取舍**。**它不需要额外的控制通道，运维只需 `mv` 一个目录**；**代价是「最多延迟 15 秒」且「轮询本身有成本」**。**这与 Kubernetes 的「ConfigMap 变更事件」是两种热更新机制**。

**架构推论：** 「加载失败默认不重试」是**「快速失败优于无限重试」**。**但 `model_load_retry_count` 存在说明「用户可以要重试」**。

**架构推论：** 「预先分配 pinned 内存池与 CUDA 池」是**「把不可预测的运行时分配变成可预测的启动期分配」**。**这与主核的「buffer pool 固定大小」是同一思路**——**「用确定的池换确定的延迟」**。

**架构推论：** 「参数失效后留 FIXME 说明原因」是**「技术债要显式记录」**。**这比静默留着或直接删掉都好**——**删掉会破坏兼容性，留下要说明**。

**架构推论：** 「限流默认关闭且带 FIXME」暴露了**「平台的功能默认值要谨慎」**。**限流默认开会让简单部署失败，默认关又可能让用户被淹没**。

对 agent 工程最直接的价值有五条。其一，**「默认值内联在结构体里」**：agent 的配置结构应让默认行为一眼可见。其二，**「配置宽松但状态严格」**：agent 的可选配置要宽松，但就绪与健康状态必须准确。其三，**「预先分配内存池」**：agent 的推理服务要有固定的池以保证延迟稳定。其四，**「技术债要显式记录」**：agent 的失效参数要留 FIXME 说明原因。其五，**「快速失败优于无限重试」**：agent 的模型加载失败默认不重试，但要允许配置。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/command_line_parser.h` | `TritonServerParameters` | 全部启动参数与默认值 |
| `src/command_line_parser.h` | `TritonParser` | 解析器类（Parse / Usage / BuildTritonServerOptions） |
| `src/command_line_parser.h` | `ParseException` | 参数解析异常 |
| `src/command_line_parser.cc` | `TritonParser::Parse` | 解析入口 |
| `src/command_line_parser.cc` | `TritonParser::BuildTritonServerOptions` | 参数 → C API 选项 |
| `src/command_line_parser.cc` | `TritonParser::CheckPortCollision` | 端口占用检查 |
| `src/command_line_parser.cc` | `TritonParser::SetupOptionGroups` | 参数分组（用于帮助信息） |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/command_line_parser.h](https://github.com/triton-inference-server/server/blob/main/src/command_line_parser.h)
- [Triton 文档：模型仓库与配置](https://github.com/triton-inference-server/server/blob/main/docs/model_repository.md)
- [Triton 文档：启动参数](https://github.com/triton-inference-server/server/blob/main/docs/architecture.md)

## 与主核 / AI 的关系

Triton 的启动参数层与主核（多模态数据库内核）的**配置与启动体系**在「**一个服务要启动，它需要知道哪些事、这些事的默认值是什么**」这个问题上同构——**而 Triton 在这批项目里是「参数最多」的一个，这恰好照出了主核最需要想清楚的一件事**。

**「默认值内联在结构体初始化列表」在主核里有精确对应：PostgreSQL 的 `postgresql.conf` 默认值与 `pg_settings` 的 `boot_val` 列。** **PG 的每个参数都有三个值**——**`boot_val`（编译/安装时的默认值）、`reset_val`（`RESET` 后的值）、`pending_restart`（改了但没生效）**。**Triton 的内联默认值是 PG 的简化版**——**只有一档**。

**这个对照点出一个重要事实：主核的参数体系比 Triton 完整。** **PG 能区分「默认值」与「当前值」，TGI 不能**（见上一轮 TGI 那篇的讨论）。**「配置系统成熟度」的三个台阶**：**只有默认值 → 有默认值与当前值 → 有默认值、当前值、来源与生效时机**。

**「配置宽松但状态严格」在主核里有极其精确的对应：PostgreSQL 的 `config.pbtxt` 与 `pg_isready`。** **PG 的 `postgresql.conf` 里很多参数可以「猜」（缺项用默认值），但 `pg_isready` 的返回码必须准确**（**`PGRES_PING_OK` / `PGRES_PING_NO_RESPONSE` / `PGRES_PING_REJECT`**）。**「配置可以宽松，探测必须准确」是同一条纪律**。

**「轮询目录实现模型热更新」在主核里有非常有意思的对照：PostgreSQL 的 `pg_reload_conf()` 与 `SIGHUP`。** **PG 的配置热更新靠信号，**而**Triton 的模型热更新靠轮询目录**。**两条路的差别**：**信号是「立即、精确、但只能改内存里的东西」；轮询是「延迟、最多 15 秒、但能发现磁盘上的任意变化」**。

**主核的多模态场景若要支持「模型热替换」，这两个方案都可用**——**「模型文件在磁盘上」天然适合轮询，「运行时参数」天然适合信号**。

**「预先分配 pinned 内存池与 CUDA 池」在主核里有教科书级对应：PostgreSQL 的 `shared_buffers`。** **PG 在启动时分配一块固定大小的共享内存**，**之后所有 backend 都从里面取页**。**Triton 的 `pinned_memory_pool_byte_size_{1 << 28}` 与 `cuda_pools_` 是同一形态**——**「把不可预测的运行时分配变成可预测的启动期分配」**。

**「加载失败默认不重试，但可配置」在主核里有精确对应：PostgreSQL 的 `wal_init_fail_after` 与恢复策略。** **PG 启动时 WAL 恢复失败会重试（受 `recovery_init_sync_method` 影响），但恢复点之后的重试有上限**。**「失败重试的策略要可配置」**。

**「参数失效后留 FIXME」在主核里有对照：主核的 `engine/db/` 里的迁移脚本与 `docs/MODALITIES.md` 的 `M<层>-<序号>` 坑编号。** **主核用编号坑位记录每个已知问题**——**「技术债要显式且可检索」**。**Triton 用 FIXME 注释，PG 用 issue，**主核用编号文档**——**三种形态，同一纪律**。

**「限流默认关闭且带 FIXME」在主核里有精确对应：PostgreSQL 的 `max_connections` 与 `superuser_reserved_connections`。** **PG 默认 `max_connections = 100`，而且要留出若干给超级用户**——**「留出余量」**。**Triton 的限流默认关，则是另一种取舍**。

**而有一处主核明显更强：「参数有编译期裁剪」。** **PG 的 `BLCKSZ` / `MAXALIGN` / `NAMEDATALEN` 是编译期常量**，**且 `#ifdef` 裁掉不需要的代码路径**（**如 `USE_LARGE_PAGES`**）。**Triton 的 `#ifdef TRITON_ENABLE_GPU` 是同一手法**——**主核的多模态内核若要按编译选项裁剪，也该照此做**。

对 agent 工程最直接的价值有五条。其一，**「默认值内联在结构体里」**：agent 的配置结构应让默认行为一眼可见。其二，**「配置宽松但状态严格」**：agent 的可选配置要宽松，但就绪与健康状态必须准确。其三，**「预先分配内存池」**：agent 的推理服务要有固定的池以保证延迟稳定。其四，**「配置系统要能区分默认值与当前值」**：agent 的排障需要这个能力。其五，**「技术债要显式且可检索」**：agent 的失效参数要留明确记录。
