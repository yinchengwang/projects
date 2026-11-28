---
project: triton-server
feature: common
title: 公共定义
page_type: feature
schema_version: 1
refs:
  - path: src/common.h
    symbols: [RETURN_IF_ERR, RETURN_MSG_IF_ERR, GOTO_IF_ERR, FAIL, FAIL_IF_ERR, THROW_IF_ERR, IGNORE_ERR, FAIL_IF_CUDA_ERR]
  - path: src/common.cc
    symbols: [GetModelVersionFromString, GetEnvironmentVariableOrDefault, ShapeToString, GetElementCount, DecodeBase64, ValidateSharedMemoryKey]
---
## 一句话职责

把整个服务端都要用的常量、错误处理宏与工具函数集中在一处——一处定义，处处使用。

## 机制是什么

**`common.h` 只有 309 行，但它被所有源文件包含**——**它是整个 Triton 的「公共词汇表」**。

**三类内容**：

1. **协议常量**：**HTTP 头名、保留参数键、内部前缀**；
2. **错误处理宏**：**七种错误处理形态**；
3. **工具函数**：**在 `common.cc` 里实现**（**版本解析、环境变量、形状描述、base64 解码、共享内存键校验**）。

**第二类是最值得讨论的**——**因为它照出了 C API 错误处理的全部困难**。

**Triton 的错误模型是「返回 `TRITONSERVER_Error*` 指针」**——**成功是 `nullptr`，失败是一个错误对象**。**这是 C API 的经典形态**（**PG 的 `PGresult`、sqlite3 的 `sqlite3_stmt` 都是同一思路**）。

**但有了错误指针，就有一整套「怎么检查、怎么传播、怎么包装」的写法**——**七个宏各管一种**。

## 怎么实现的

**协议常量**：

```cpp
constexpr char kInferHeaderContentLengthHTTPHeader[] = "Inference-Header-Content-Length";
constexpr char kAcceptEncodingHTTPHeader[] = "Accept-Encoding";
constexpr char kContentEncodingHTTPHeader[] = "Content-Encoding";
constexpr char kContentTypeHeader[] = "Content-Type";
constexpr char kContentLengthHeader[] = "Content-Length";
```

**五个 HTTP 头名**——**注意 `kInferHeaderContentLengthHTTPHeader` 是 Triton 自定义的**（**用来告诉客户端「我的输入有多长」**）。

**错误消息常量**：

```cpp
// The error message for client shared memory is disabled by default.
constexpr char kClientShmDisabledErrorStr[] =
    "Client shared memory is disabled. Start the server with "
    "'--allow-client-shm=true' to enable.";

// Error for shared memory requests when no SharedMemoryManager is available
// (e.g. the in-process Python frontend; see DLIS-7194).
constexpr char kSharedMemoryManagerUnavailableErrorStr[] =
    "Shared memory is not supported in this server configuration. This can "
    "occur when the frontend is started through the in-process Python bindings "
    "(tritonfrontend); start the server with the tritonserver executable to "
    "use shared memory.";
```

**两条错误消息写得非常好**——**它们不仅说「不行」，还说了「怎么才行」**：

- 第一条：**「共享内存被禁用，用 `--allow-client-shm=true` 启动」**；
- 第二条：**「共享内存不被支持，因为这是在进程内 Python 绑定里启动的；用 tritonserver 可执行文件启动就能用」**。

**「错误消息要给出可操作的补救方法」**——**这是极好的实践**。**第二条还带了一个工单号 `DLIS-7194`**，**方便追溯**。

**保留参数键**：

```cpp
constexpr std::array<std::string_view, 7> kReservedParameterKeys{
    "sequence_id", "sequence_start", "sequence_end",      "priority",
    "timeout",     "headers",        "binary_data_output"};
```

**七个保留键**——**「sequence_id / sequence_start / sequence_end」是序列批处理的三个控制参数**（**见 [d02](d02-common.md) 之外的动态批处理**），**「priority」是优先级**，**「timeout」是请求超时**，**「binary_data_output」是输出格式开关**。

**注释还列出了「其他地方也有这份清单」**（**客户端的 `tritonclient/utils/__init__.py` 与文档**）——**「同一份约定要在多处维护，要互相指明」**。

**内部保留参数**：

```cpp
const std::vector<std::string> TRITON_RESERVED_REQUEST_PARAMS{
    "triton_enable_empty_final_response"};
```

**「`triton_` 前缀表示内部使用」**——**与公开的保留键分开**。

**其他常量**：

```cpp
constexpr int MAX_GRPC_MESSAGE_SIZE = INT32_MAX;
constexpr int WILDCARD_DIM = -1;
constexpr int32_t HTTP_MAX_JSON_NESTING_DEPTH = 100;
constexpr size_t HTTP_DEFAULT_MAX_INPUT_SIZE = 1 << 26;
```

**四个常量都是「安全/语义边界」**：

- **`MAX_GRPC_MESSAGE_SIZE = INT32_MAX`**：**gRPC 消息大小上限取最大值**（**等于不限制**）；
- **`WILDCARD_DIM = -1`**：**形状的某一维可以是任意大小**；
- **`HTTP_MAX_JSON_NESTING_DEPTH = 100`**：**JSON 嵌套深度上限**——**防栈溢出的经典措施**（**与主核的「不可信输入要显式设长度上限」完全同构**）；
- **`HTTP_DEFAULT_MAX_INPUT_SIZE = 1 << 26`**：**64MB 默认请求上限**（**见 [b01](b01-http.md)）**。

**七个错误宏**：

| 宏 | 行为 |
|---|---|
| `RETURN_IF_ERR(X)` | **出错就返回错误** |
| `RETURN_MSG_IF_ERR(X, MSG)` | **出错就包装一层消息再返回** |
| `GOTO_IF_ERR(X, T)` | **出错就 goto 到 T** |
| `FAIL(MSG)` | **打印并退出** |
| `FAIL_IF_ERR(X, MSG)` | **出错就打印详情并退出** |
| `THROW_IF_ERR(EX_TYPE, X, MSG)` | **出错就抛异常** |
| `IGNORE_ERR(X)` | **出错就忽略（但要删掉错误对象）** |

**`RETURN_IF_ERR` 的实现值得细看**：

```cpp
#define RETURN_IF_ERR(X)             \
  do {                               \
    TRITONSERVER_Error* err__ = (X); \
    if (err__ != nullptr) {          \
      return err__;                  \
    }                                \
  } while (false)
```

**三个细节**：

1. **「`do { ... } while (false)`」**——**这是宏的标准写法**，**保证「宏后面跟一个 `;`」不会变成 `if` 的 body**。**「宏必须是单语句」是 C/C++ 的基本纪律**；
2. **「`err__` 用双下划线后缀」**——**避免与调用处的变量名冲突**（**C 里没有局部作用域的临时变量可用**）；
3. **「`(X)` 加括号」**——**防止 X 是逗号表达式时出错**。

**`RETURN_MSG_IF_ERR` 更精细**：

```cpp
#define RETURN_MSG_IF_ERR(X, MSG)                                      \
  do {                                                                 \
    TRITONSERVER_Error* err__ = (X);                                   \
    if (err__ != nullptr) {                                            \
      auto new_err = TRITONSERVER_ErrorNew(                            \
          TRITONSERVER_ErrorCode(err__),                               \
          (std::string(MSG) + ": " + TRITONSERVER_ErrorMessage(err__)) \
              .c_str());                                               \
      TRITONSERVER_ErrorDelete(err__);                                 \
      return new_err;                                                  \
    }                                                                  \
  } while (false)
```

**它做了一件重要的事**：**新建一个带前缀消息的错误，**然后**删掉原来的错误**。

**「包装错误时要释放原错误」**——**否则就是内存泄漏**。**这行 `TRITONSERVER_ErrorDelete(err__)` 是最容易漏的一行**。

**`FAIL_IF_ERR` 的错误输出格式值得学**：

```cpp
      std::cerr << "error: " << (MSG) << ": "                     \
                << TRITONSERVER_ErrorCodeString(err__) << " - "   \
                << TRITONSERVER_ErrorMessage(err__) << std::endl;
```

**格式是「错误码字符串 - 错误消息」**——**错误码是稳定的标识，消息是给人看的**。**这与主核的「内部 `E_*` 码 → 公开 `DB_E_*` 码 + 消息」是同一结构**。

**`common.cc` 的六个工具函数**：

- **`GetModelVersionFromString`**：**把版本字符串解析成整数**，**失败时给出「版本应该是大于 0 的整数值」的清晰错误**；
- **`GetEnvironmentVariableOrDefault`**：**读环境变量，没有就用默认值**；
- **`ShapeToString`**：**把形状数组格式化成可读字符串**；
- **`GetElementCount`**：**算形状的元素总数**；
- **`DecodeBase64`**：**base64 解码**；
- **`ValidateSharedMemoryKey`**：**校验共享内存键是否合法**。

**`GetModelVersionFromString` 的错误处理写得很好**：

```cpp
  try {
    *version = std::stol(version_string);
  }
  catch (std::exception& e) {
    return TRITONSERVER_ErrorNew(
        TRITONSERVER_ERROR_INVALID_ARG,
        std::string(
            "failed to get model version from specified version string '" +
            version_string + "' (details: " + e.what() +
            "), version should be an integral value > 0")
            .c_str());
  }
```

**「把原始输入、异常详情、期望格式三者都放进错误消息」**——**这是高质量错误消息的三要素**。

## 关键取舍

**源码事实：** `src/common.h`（309 行）定义常量 `kInferHeaderContentLengthHTTPHeader` / `kAcceptEncodingHTTPHeader` / `kContentEncodingHTTPHeader` / `kContentTypeHeader` / `kContentLengthHeader` / `kClientShmDisabledErrorStr`（"Client shared memory is disabled. Start the server with '--allow-client-shm=true' to enable."）/ `kSharedMemoryManagerUnavailableErrorStr`（含工单号 DLIS-7194）/ `kTritonSharedMemoryRegionPrefix` / `MAX_GRPC_MESSAGE_SIZE` / `WILDCARD_DIM` / `HTTP_MAX_JSON_NESTING_DEPTH` / `HTTP_DEFAULT_MAX_INPUT_SIZE` / `kReservedParameterKeys`（七个）/ `TRITON_RESERVED_REQUEST_PARAMS`；宏 `RETURN_IF_ERR` / `RETURN_MSG_IF_ERR` / `GOTO_IF_ERR` / `FAIL` / `FAIL_IF_ERR` / `THROW_IF_ERR` / `IGNORE_ERR` / `FAIL_IF_CUDA_ERR`（均用 `do { ... } while (false)` 包裹，错误变量名 `err__`）。`src/common.cc`（201 行）含 `GetModelVersionFromString` / `GetEnvironmentVariableOrDefault` / `ShapeToString` / `GetElementCount` / `DecodeBase64` / `ValidateSharedMemoryKey`。

**架构推论：** 「错误消息要给出可操作的补救方法」是**「错误消息的最高标准」**。**Triton 的两条共享内存错误消息都精确告诉用户「怎么才能用上」**，**这是值得主核与 agent 都照搬的**。

**架构推论：** 「错误包装时必须释放原错误」揭示了**「C API 的错误对象是有所有权的手动资源」**。**这行代码极容易被漏掉**，**而且漏掉时不会有任何症状**（**只是内存缓慢泄漏**）。**这正是主核用 `docs/MODALITIES.md` 记录坑的原因**。

**架构推论：** 「`do { } while (false)` 包裹宏」是**「宏必须是单语句」的强制实现**。**主核是 C 语言，**同样的纪律必须遵守**。

**架构推论：** 「JSON 嵌套深度上限 100」是**「不可信输入要显式设长度上限」**的又一次体现。**这与 llama.cpp 的「token 名可能很长所以不用递归」完全同构**。

**架构推论：** 「保留参数键在多处维护，注释互相指明」是**「同一份约定要能被找到」**。**但更彻底的做法是「生成」**——**从一份定义生成客户端与文档**。

**架构推论：** 「`WILDCARD_DIM = -1` 表示形状的某一维任意」是**「形状表达式里要能表达『不定』」**。**这与主核的多模态「变长序列的形状描述」是同一类需求**。

**而有一处主核明显更强：「错误码体系是分层且完整的」。** **Triton 的 `TRITONSERVER_ErrorCode` 只有 `INVALID_ARG` / `INTERNAL` / `UNAVAILABLE` 等少数几个**，**而 PG 的 SQLSTATE 有五大类几十个码**。**「错误码的粒度决定客户端能自动做多少事」**——**PG 客户端能靠 `40xxx` 判断「必须回滚」，靠 `08xxx` 判断「要重连」，靠 `22xxx` 判断「改了再试」**。

对 agent 工程最直接的价值有五条。其一，**「错误消息要给出可操作的补救方法」**：agent 的错误提示要告诉用户怎么办。其二，**「错误包装时必须释放原对象」**：agent 的错误对象也要有明确的所有权约定。其三，**「不可信输入要显式设上限」**：agent 的 JSON 解析要有嵌套深度限制。其四，**「错误码的粒度决定客户端能自动做多少事」**：agent 的错误码要分层。其五，**「宏必须用 `do{}while(false)` 包裹」**：agent 若用 C 写宏，必须守这条纪律。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/common.h` | `kClientShmDisabledErrorStr` | 共享内存被禁用的错误（附补救方法） |
| `src/common.h` | `kSharedMemoryManagerUnavailableErrorStr` | 无共享内存管理器的错误（附工单号） |
| `src/common.h` | `kReservedParameterKeys` | 七个保留请求参数键 |
| `src/common.h` | `TRITON_RESERVED_REQUEST_PARAMS` | 内部保留参数（`triton_` 前缀） |
| `src/common.h` | `HTTP_MAX_JSON_NESTING_DEPTH` | JSON 嵌套深度上限（100） |
| `src/common.h` | `HTTP_DEFAULT_MAX_INPUT_SIZE` | 默认请求上限（64MB） |
| `src/common.h` | `WILDCARD_DIM` | 形状的任意维标记（-1） |
| `src/common.h` | `RETURN_IF_ERR` / `RETURN_MSG_IF_ERR` / `GOTO_IF_ERR` | 错误传播三形态 |
| `src/common.h` | `FAIL` / `FAIL_IF_ERR` / `THROW_IF_ERR` / `IGNORE_ERR` | 错误终止四形态 |
| `src/common.cc` | `GetModelVersionFromString` | 版本串解析（错误消息含三要素） |
| `src/common.cc` | `ValidateSharedMemoryKey` | 共享内存键校验 |
| `src/common.cc` | `GetEnvironmentVariableOrDefault` / `ShapeToString` / `GetElementCount` / `DecodeBase64` | 工具函数 |

## 参考

- [Triton Inference Server 源码仓库](https://github.com/triton-inference-server/server)
- [Triton 源码：src/common.h](https://github.com/triton-inference-server/server/blob/main/src/common.h)
- [Triton 源码：src/common.cc](https://github.com/triton-inference-server/server/blob/main/src/common.cc)
- [PostgreSQL 错误代码（SQLSTATE）](https://www.postgresql.org/docs/current/errcodes-appendix.html)

## 与主核 / AI 的关系

Triton 的公共定义层与主核（多模态数据库内核）的**公共基础设施层**在「**错误处理与公共词汇表怎么组织**」这个问题上同构——**而主核在这个领域有更完整的答案，也因此承担了更重的代价**。

**「七个错误宏各管一种传播形态」在主核里有精确对应：PostgreSQL 的 `ereport` 家族。** **PG 有一整套 `ereport` / `elog` 变体**：

- **`ereport(ERROR, ...)`**：**报告并中止当前语句**；
- **`ereport(WARNING, ...)`**：**报告并继续**；
- **`ereport(NOTICE, ...)`**：**报告并继续（但只给客户端）**；
- **`ereport(LOG, ...)`**：**只写服务端日志**；
- **`ereport(DEBUG1..DEBUG5, ...)`**：**分级调试输出**。

**这与 Triton 的「错误 → 抛异常 / 退出 / 忽略」是同一类分化**，**但 PG 的维度是「严重级别」，Triton 的维度是「控制流去向」**。

**这个对照点出一个重要区别**：**PG 的错误分级同时决定了「客户端看到什么」与「日志记什么」**——**`LOG` 级别的只进服务端日志，客户端不知道**。**Triton 的 `FAIL` 只写 `stderr` 然后退出**，**客户端只能看到连接断开**。

**「错误消息要给出可操作的补救方法」在主核里有极其精确的对应。** **PG 的错误消息经常带「怎么修」的提示**：

- **`ERROR: could not connect to server: Connection refused`**——**清楚**；
- **`ERROR: permission denied for table foo`**——**但不说「怎么授权」**（**这是个真实的抱怨**）；
- **`ERROR: canceling statement due to statement timeout`**——**清楚**。

**PG 也有做得好的例子**：`ERROR: current transaction is aborted, commands ignored until end of transaction block`——**这条消息明确告诉用户「现在的状态是什么、接下来该做什么」**。

**这正是 Triton 两条共享内存错误消息的水平**——**主核若要提升错误质量，这是明确的标杆**。

**「错误包装时必须释放原错误」在主核里有精确对应：PostgreSQL 的 `PG_TRY` / `PG_CATCH`。** **PG 用 `PG_TRY` / `PG_CATCH` 做异常安全的资源清理**——**在任何可能出错的路径上都要释放已获取的资源**。**主核用 `PG_ENSURE_ERROR_CLEANUP` 这样的宏**。

**主核（`engine/db/`）的对应做法是「成对的 init / cleanup」纪律**——**它把「谁分配谁释放」写进每个 API 的契约**，**并在 `docs/MODALITIES.md` 里记录坑**。

**「`do { } while (false)` 包裹宏」在主核里对应同一纪律**——**C 语言里这是必须的**，**主核的 `db_` 系列 API 如果用宏，就必须这样包**。

**「JSON 嵌套深度上限 100」在主核里有一个非常有意思的对应：PostgreSQL 的表达式嵌套限制。** **PG 有 `max_stack_depth`（默认 2MB）与表达式深度相关限制**——**递归 CTE 也有限制**。**主核的多模态内核解析嵌套结构（JSON、protobuf、图像元数据）时要有同样的防护**。

**「`WILDCARD_DIM = -1` 表示形状的某一维任意」在主核里有精确对应：PostgreSQL 的数组与 `ANY` 语义。** **PG 的数组可以声明为 `integer[]`（维度不定）**——**「形状的某一维可以是通的」**。**主核的多模态记录（一个字段是变长数组）需要同样的表达**。

**「保留参数键在多处维护，注释互相指明」在主核里有一个更好的对照：PostgreSQL 的 `GUC` 参数名。** **PG 的参数名有唯一的命名空间**（**`pg_settings` 视图**），**客户端与服务器都从同一份 `guc.c` 生成**。**「一份定义，多处生成」优于「多处手写，注释指明」**。

**而有一处主核明显更强：「错误码体系分层且能指导客户端行为」。** **Triton 的 `TRITONSERVER_ErrorCode` 只有少数几个码**（**`INVALID_ARG` / `INTERNAL` / `UNAVAILABLE` / `NOT_FOUND` / `ALREADY_EXISTS` / `UNSUPPORTED`**），**而 PG 的 SQLSTATE 有五个顶级类别、几十个具体码**。

**这个差距的实际后果是**：**一个 Triton 客户端拿到错误后，**很难判断「该重试」还是「该改请求」还是「该换后端」**——**这正是 agent 系统最需要的能力**（**「agent 怎么知道该重试还是该放弃」**）。

对 agent 工程最直接的价值有五条。其一，**「错误消息要给出可操作的补救方法」**：agent 的错误提示要告诉用户怎么办。其二，**「错误码要能指导客户端行为」**：agent 要能靠错误码判断「重试 / 改请求 / 换后端」。其三，**「错误包装时必须释放原对象」**：agent 的错误对象要有明确的所有权约定。其四，**「不可信输入要显式设上限」**：agent 的 JSON 解析要有嵌套深度限制。其五，**「公共词汇表要集中且可被引用」**：agent 的协议常量与保留键要集中定义并注明其他维护点。
