---
project: lancedb
feature: rest-client-retry-budget
title: REST 客户端与重试预算
page_type: feature
schema_version: 2
refs:
  - path: rust/lancedb/src/remote/retry.rs
    symbols: [RetryCounter, increment_request_failures, increment_from_error, increment_connect_failures, increment_read_failures, check_out_of_retries, next_sleep_time, ResolvedRetryConfig, resolve_retries, resolve_backoff, resolve_statuses, TryFrom, MAX_RETRY_SLEEP]
  - path: rust/lancedb/src/remote/client.rs
    symbols: [RestfulLanceDbClient, ClientConfig, TimeoutConfig, RetryConfig, TlsConfig, try_new, get_timeout, default_headers, resolve_user_id, validate, send_with_retry, send_logging, send_object_store, check_response, apply_dynamic_headers, dynamic_headers, extract_request_id, set_request_id, with_retries, resolve_max_bytes_per_request, resolve_max_request_duration, redact_sensitive_headers, DEFAULT_MAX_REQUEST_DURATION_DIVISOR]
  - path: rust/lancedb/src/error.rs
    symbols: [Error, Retry]
  - path: python/python/lancedb/remote/__init__.py
    symbols: [TimeoutConfig, RetryConfig, TlsConfig, ClientConfig]
  - path: python/python/lancedb/remote/errors.py
    symbols: [RetryError, HttpError, LanceDBClientError]
  - path: python/python/tests/test_remote_db.py
    symbols: [test_retry_error, test_connect_retry_error_preserves_transport_classification, test_add_retry_override, test_merge_retry_override_isolation]
  - path: python/src/error.rs
    symbols: [LanceError, http_from_rust_error]
---

# REST 客户端与重试预算

## 先讲个场景

深夜的批量任务调用企业版建表，日志里偶尔出现 `429 Too Many Requests` 或一次 `503`。有的请求能自己恢复，有的拖了几秒后抛出 Python 的 `RetryError`，还有的第一次 400 就立刻失败。为什么同样是失败，结局不同？

真正的循环在 `rust/lancedb/src/remote/client.rs` 的 `send_with_retry`：一条循环包着一次发送，循环前新建一份 `RetryCounter`，Python 侧不再另有一套循环。失败先被归到三类计数中的一类——请求失败、连接失败、读失败——再由 `check_out_of_retries` 统一判断是否到顶；没到顶就休眠 `next_sleep_time()` 算出的时长重放，到顶就把三类计数和最后一次的状态码一同包进 `Error::Retry`。Python 的 `ClientConfig` 只是这组配置的薄壳，真正的默认值与规则在 Rust。

可以先用一个思维实验定位问题：如果日志里 `request_failures` 一等一往上走，问题在服务端的应答本身；如果计数始终为零却立刻失败，那多半是状态码不在清单里、响应是结构化资源错误，或者请求在发送前就构建失败。把现象对到这三类计数上，比笼统地说"网络抖动"更能决定下一步是调参数还是改调用方。

<figure class="wiki-viz" data-viz="lancedb-retry-counter-fork" data-kind="flow-chart" data-title="请求失败后按错误类别计数的重试分叉"></figure>

## 一句话职责

`RestfulLanceDbClient` 是连接企业版时唯一被所有请求使用的 HTTP 客户端：它持有 `reqwest::Client`、解析后的 `ResolvedRetryConfig`、默认请求头与动态头提供者。`send_with_retry` 在其上实现"归类失败 → 计数 → 判额度 → 退避 → 重放"的循环，`RetryCounter` 是每请求的账本，`RetryError` 是账本亮红时的对外形态。

## 机制是什么

### 一个客户端，一个循环

`RestfulLanceDbClient::try_new` 接收解析后的 URL、region、host 覆盖与 `ClientConfig`，把这些配置固化成客户端字段。所有表、句柄通过同一个 `Arc` 客户端发请求；需要临时改重试次数的少数路径（如取 schema、等待新鲜度）调用 `with_retries` 克隆一份客户端副本并同时改写三类上限，原客户端不受影响。

### 三类失败、三个计数器

计数器是三个 `u8`：`request_failures`、`connect_failures`、`read_failures`。分类发生在 `send_with_retry` 的 `match` 里：`Err(err) if err.is_connect()` 走 `increment_connect_failures`；`is_timeout() || is_body() || is_decode()` 走 `increment_read_failures`；`Ok((status, response))` 且状态在重试清单里则 `check_response` 转成 `HttpErrorSource`，`http_error_details()` 为空时记入 `request_failures`。三种计数都与"重试次数"对照，它们不是三个独立的额度，而是同一本账的三列。

### 超限是 `>=`，不是 `>`

`check_out_of_retries` 判断三个计数器任一 `>=` 对应的上限字段。也就是说上限为 3 时，允许总共 3 次失败（第 3 次失败后返回 `Error::Retry`），实际只重放了两次。上限是 0 时第一次失败即超限。`RetryConfig` 字段名带 `retries`，语义接近"容忍的失败次数"，不要读成"额外重放次数 + 1"。

### 退避公式的细节

`next_sleep_time` 计算 `backoff_factor * 2^request_failures` 再加一个 `[0, backoff_jitter)` 的随机数，用 `Duration::try_from_secs_f32` 转换，转换失败（数值溢出）时饱和到 `MAX_RETRY_SLEEP = 3600` 秒。指数取的是 `request_failures` 而非总失败次数，所以纯连接失败或读失败不会推动退避增长——三次连接失败都按 factor × 1 等待。`u8` 上限 255，默认 factor 0.25 在约 66 次失败时溢出 32 位浮点秒的可表示范围，因此才需要这个饱和值。

### 状态码白名单可配置，但 5xx 另有开关

`RetryConfig.statuses` 默认 `[409, 429, 500, 502, 503, 504]`。`send_with_retry` 的第三个参数 `retry_5xx` 决定 5xx 状态码是否可重试：为 false 时，代码先构造 `non_5xx_statuses`（过滤掉 `is_server_error()` 的项），5xx 即使出现在清单里也不重放。非幂等写入便以此调用，避免"服务端已执行但响应丢失"时重复提交；多次重放的分片上传各自带事务标识，命中同一幂等语义，因此只是分片允许重试。

### 环境变量是二级来源

`ResolvedRetryConfig::resolve` 依次读：配置对象显式值 → 环境变量（`LANCE_CLIENT_MAX_RETRIES`、`LANCE_CLIENT_CONNECT_RETRIES`、`LANCE_CLIENT_READ_RETRIES`、`LANCE_CLIENT_RETRY_BACKOFF_FACTOR`、`LANCE_CLIENT_RETRY_BACKOFF_JITTER`、`LANCE_CLIENT_RETRY_STATUSES`）→ 内置默认。它接受注入的 `lookup` 闭包，测试因此不必改动进程环境。`TryFrom<RetryConfig>` 才把 `std::env::var` 接上。

## 数据结构长什么样

### 一、配置对象与解析结果

Python 侧的 `RetryConfig` 六个字段全部 `Optional` 默认 None：`retries`、`connect_retries`、`read_retries`、`backoff_factor`、`backoff_jitter`、`statuses: Optional[List[int]]`。Rust 的 `RetryConfig` 同理是 `Option<u8>`、`Option<f32>`、`Option<Vec<u16>>`。解析后的 `ResolvedRetryConfig` 把 None 换成具体值：`retries: u8`、`connect_retries: u8`、`read_retries: u8`、`backoff_factor: f32`、`backoff_jitter: f32`、`statuses: Vec<reqwest::StatusCode>`，常量 `DEFAULT_RETRIES`、`DEFAULT_CONNECT_RETRIES`、`DEFAULT_READ_RETRIES` 均为 3，`DEFAULT_BACKOFF_FACTOR` 与 `DEFAULT_BACKOFF_JITTER` 为 0.25，`DEFAULT_RETRY_STATUSES` 是六个 `u16`。

解析规则在 `resolve_retries`、`resolve_backoff`、`resolve_statuses` 三个函数里：计数经 `trim().parse::<u8>()`，失败报 "must be an integer between 0 and 255"；退避值必须非负且有限，负数和 `inf` 直接拒绝为 `Error::InvalidInput`；状态码环境变量按逗号分片、忽略空项，全空表示禁用状态码重试，`42` 这类非合法 HTTP 状态由 `StatusCode::from_u16` 拒绝。错误信息会指出哪个环境变量与哪个值。显式传入的配置永远胜过环境变量，未设置的其他字段继续走默认。

### 二、超时配置

`TimeoutConfig` 四个 `Optional<Duration>`：`timeout`（整体，含连接、发送、读取，默认不设）、`connect_timeout`（默认 120 秒）、`read_timeout`（默认 300 秒，文档特别说明也覆盖等待上传响应头）、`pool_idle_timeout`（空闲连接，企业请求默认 300 秒）。Python 侧 `TimeoutConfig.__post_init__` 把数字按秒转成 `timedelta`；`_timeout_config_to_dict` 再转回浮点秒交给原生层。`get_timeout` 解析环境变量（`LANCE_CLIENT_TIMEOUT`、`LANCE_CLIENT_CONNECT_TIMEOUT`、`LANCE_CLIENT_READ_TIMEOUT`、`LANCE_CLIENT_CONNECTION_TIMEOUT`，均为整秒）。注意第四项在 Rust 里叫 `pool_idle_timeout`，其环境变量却沿用旧名 `LANCE_CLIENT_CONNECTION_TIMEOUT`，代码注释专门说明这是为了兼容旧 Python 同步客户端。

### 三、TLS 配置

`TlsConfig` 四个字段：`cert_file`、`key_file`、`ssl_ca_cert` 均为 `Option<String>` 路径，`assert_hostname: bool` 默认 true。三者可选：`cert_file` 与 `key_file` 必须成对出现才加载客户端身份（PEM 拼接后 `Identity::from_pem`）；`ssl_ca_cert` 单独 `add_root_certificate`；`assert_hostname=false` 映射到 `danger_accept_invalid_hostnames(true)`。

### 四、RestfulLanceDbClient 的字段

`client: reqwest::Client` 主客户端；`object_store_client: reqwest::Client` 专供预签名 URL 的直连读写，刻意不继承企业默认请求头，防止服务凭据流到对象存储；`host: String`；`retry_config: ResolvedRetryConfig`；`sender: S` 可替换为 `MockSender` 以便测试；`header_provider: Option<Arc<dyn HeaderProvider>>`、`read_consistency_interval` 等。另外 `max_bytes_per_request: Option<u64>`、`max_request_duration: Option<Duration>` 有特殊约定：在 `ClientConfig` 里 None 表示"回退到环境变量或默认"，在解析后的客户端里 None 表示"关闭该分片上限"，代码注释专门点出这个同名反义。

### 五、每请求账本

`RetryCounter<'a>` 结构极小：三个 `u8` 计数器、`config: &'a ResolvedRetryConfig`、`request_id: String`。它只在一次 `send_with_retry` 调用期间存在，循环的每次迭代共用同一份；函数返回时账本随之丢弃，下一次调用从全零重新计数。这样设计让"同一个请求最多失败几次"成为局部事实，不需要跨调用共享状态，服务端也就不会在一次操作内部看到无限次重放。测试 `test_resolve_retry_defaults_when_unset` 已验证默认解析出的各项数值；`test_increment_from_error_respects_global_limits` 展示了哪怕连接失败只记一次，只要另一个计数器已满，`check_out_of_retries` 依然判定超限。

从配置到运行值，各字段的归属可以按"谁来读"来区分：`TimeoutConfig` 四个值由 `try_new` 一次性交给 `reqwest::Client::builder`，运行期不再变化；`RetryConfig` 六个值由 `ResolvedRetryConfig::resolve` 合成，存进客户端后被每次 `RetryCounter::new` 借用；`TlsConfig` 只在构造客户端时按需读取文件；`header_provider` 与 `read_consistency_interval` 存进客户端，供每个请求的动态头刷新与新鲜度头使用。四类开关互不读取对方的字段。

## 怎么实现的

### 1. 构造期：配置先验证再落地

`try_new` 的第一步是 `client_config.validate()`，检查 `blob_request_concurrency == Some(0)` 与 `id_delimiter` 是否只能是 `$`。随后解析各项超时并组装 `reqwest::Client::builder()`：`connect_timeout`、`read_timeout`、`pool_idle_timeout` 始终设置，`timeout` 仅当有值才设置。主客户端挂上 `default_headers` 与 `user_agent`。`retry_config` 在此时经 `try_into()` 完成解析，环境变量非法数据会导致连接创建失败，而不是等到第一个请求。

### 2. 默认头的内容与脱敏

`default_headers` 是关联函数，组装 `HeaderMap`：`api_key` 非空则插入 `x-api-key` 并调用 `set_sensitive(true)`；`region == "local"` 时设置 `Host` 为 `{db}.local.api.lancedb.com`；有 host 覆盖则插入 `x-lancedb-database` 与可选的 `x-lancedb-database-prefix`；`extra_headers` 逐条解析为 `HeaderName`/`HeaderValue`，非 ASCII 报 `InvalidInput`；解析顺序是：配置的 `user_id` → 环境变量 `LANCEDB_USER_ID` → `LANCEDB_USER_ID_ENV_KEY` 所指向的变量，空值跳过。最后 `redact_sensitive_headers` 把 `authorization`、`cookie`、`set-cookie`、`x-api-key` 等大小写不敏感地标为敏感。动态头由 `dynamic_headers` 从 `header_provider.get_headers().await` 获取，名称或值不合法的条目在 debug 日志里跳过而不中断请求，合法条目再经 `redact_sensitive_headers`。

### 3. 重试循环的前半段

`send_with_retry(req_builder, make_body, retry_5xx)` 先 `try_clone` 请求来提取或生成 `request_id`，构造 `RetryCounter::new(retry_config, request_id.clone())`。随后每次迭代：重新 `try_clone` 构建器；若有 `make_body` 就调用得到新的 `Body` 并挂上；`build_split` 得到客户端副本与 `Request`；`set_request_id` 写入 `x-request-id`；`apply_dynamic_headers` 是 async 的，在每次发送前都执行，因此 token 刷新能体现到重试上；最后 `sender.send(&c, request).await`。`sender` 是一个 trait 字段，`Sender` 的实现就是 `client.execute(request)`，测试用 `MockSender` 注入失败序列。`with_retries(Some(n))` 会同时把三类上限都改成 `n`，`None` 时原样返回克隆。

### 4. 重试循环的后半段

得到 `Result<Response, reqwest::Error>` 后分五支：成功状态直接返回 `(request_id, response)`；匹配 `(retry_5xx && statuses.contains(&status)) || non_5xx_statuses.contains(&status)` 时调 `check_response` 取错误，若 `http_error_details().is_some()` 说明是结构化的资源错误（例如带字段缺失等细节的领域错误），直接返回，不浪费重试；否则 `increment_request_failures`。连接错误、延迟读取错误分别计数。其余 `reqwest::Error`（含非重试状态码之外的 4xx 不会进这里——它们作为 `Ok` 返回）直接包装成 `Error::Http` 返回。任何分支只要计数返回 `Err(Error::Retry)` 循环即刻终止，不进入休眠。成功计数后统一 `tokio::time::sleep(retry_counter.next_sleep_time()).await` 并继续。

### 5. RetryCounter 的计数接口

四个方法都只是"加一后查账"：`increment_request_failures` 只在 `crate::Error::Http { status_code, .. }` 中样例取状态码；`increment_connect_failures` 与 `increment_read_failures` 取 `source.status()`；`increment_from_error` 是给外部按错误类型归类的等价物——它把 `Error::Http` 内的 `reqwest::Error` 按 `is_connect`、`is_timeout || is_body || is_decode` 归类，其余落到 `request_failures`。`check_out_of_retries` 构造的 `Error::Retry` 带 `request_id`、三类计数与三类上限、原始错误与状态码，错误显示格式为 "Hit retry limit for request_id=... (request_failures=x/y, ...)"

### 6. check_response 与错误内容

`send_with_retry` 在 2xx 时不做第二层校验，只有命中重试条件的状态码才会调用 `check_response`。`check_response` 读取 `RemoteErrorMetadata::from_headers(response.headers())`，尝试 `response.text().await`，成功则 `HttpErrorSource::new("{status}: {text}", Some(&text), metadata)`，读取失败则只用状态码。因此 3xx 等未列入的响应仍以 `Ok` 交回给调用方，由其判错。`extract_request_id` 会在请求头没有 `x-request-id` 时用 `Uuid::new_v4()` 生成，而 `send_logging`（非重试路径）与 `send_with_retry` 都设置 `x-request-id`，Python 测试 `test_retry_error` 正是靠比较服务端收到的头与 `RetryError.request_id` 来验证一致性。

### 7. Python 侧异常形态

`Error::Retry` 在 `python/src/error.rs` 被映射为 Python 的 `RetryError`，构造时附带 `__cause__`（一个 `HttpError`，由 `http_from_rust_error` 从 `source` 与状态码构造）。`RetryError` 的文档写明其属性：`message`、`request_id`、`request_failures`、`connect_failures`、`read_failures`、三个 `max_*` 与 `status_code`。`test_connect_retry_error_preserves_transport_classification` 断言连接被拒时 `__cause__.is_transport_error` 为 True，说明"最后一次失败是传输层还是 HTTP 响应"在异常树上仍可分辨。Python `ClientConfig` 的 `__post_init__` 允许 retry_config、timeout_config、tls_config 以 dict 传入并转成对应 dataclass。

### 8. 对象存储直读走另一条路

`send_object_store` 使用 `object_store_client` 直接向预签名 URL 发 range GET。它对超时且 `retry_config.read_retries > 0`、或连接异常且 `connect_retries > 0` 的请求最多重试一次（`OBJECT_STORE_MAX_ATTEMPTS`）；若预签名已过期则返回 `PresignedReadError::Expired`。这条路径不经过 `RetryCounter` 与退避，与主 REST 重试是两套机制，不要混为一谈。

<figure class="wiki-viz" data-viz="lancedb-client-config-layout" data-kind="struct-layout" data-title="超时、重试与 TLS 配置字段的布局"></figure>

## 一次操作里数据怎么变

以取表列表 `table_names()` 遇到一次 429、第二次成功为例。出发时客户端已被 `try_new` 建好：`ResolvedRetryConfig` 为 3/3/3、factor 0.25、jitter 0.25、statuses 六个。第一步，调用方 `client.get("/v1/table/list/...")` 得到构建器。第二步，`send_with_retry` 克隆出临时请求并提取 `request_id`，新建 `RetryCounter`，三个计数器都是 0。第三步进入循环：再克隆构建器、无 `make_body`、`build_split`、`set_request_id`、`apply_dynamic_headers`，发出请求。第四步收到 429：命中 statuses 且非 5xx 清单之外的重试条件，`check_response` 读响应体得 `HttpErrorSource`，`http_error_details()` 为空 → `increment_request_failures` 将 `request_failures` 置 1 → 1 < 3 通过 → `next_sleep_time` 取 factor × 2^1 = 0.5 秒加抖动并休眠。第五步回到循环顶部：表达式重新克隆、重新挂动态头（若 `header_provider` 已刷新 token，新值生效）、`x-request-id` 仍是同一个。第六步收到 200：`status.is_success()` 分支返回 `Ok((request_id, response))`，响应体未读，`RetryCounter` 随函数结束被丢弃，客户端字段没有任何变化。

<figure class="wiki-viz" data-viz="lancedb-retry-backoff-timeline" data-kind="timeline-gantt" data-title="多次重试在时间轴上的退避间隔"></figure>

如果三次都是 429：第一次记 1 后休眠 factor×2 加抖动，第二次记 2 后休眠 factor×4 加抖动，第三次记 3 后 `check_out_of_retries` 发现 `>= 3`，返回 `Error::Retry`，`__cause__` 是第三次的 `HttpError`，`status_code` 为 429。全程总耗时约为三次请求耗时加两次退避，注：超时与重试额度是两组独立约束。

把视角切到三类混合失败上，读表的过程会更清楚。假设前一次请求先连不上（`connect_failures` 记 1，退避按 `request_failures=0` 取 factor × 2^0），重试后连上了但响应头迟迟不来触发读超时（`read_failures` 记 1，退避仍按 `request_failures=0`），再重试时服务端返回 500（`request_failures` 记 1，此后退避才随它增长）。三列合计已经计入三次失败，只要每列都未达自己的上限 3，循环仍会继续；`Error::Retry` 里的三组计数与上限正是为了让现场保留这种混合轨迹。

再换一类失败看对照：服务端对同一请求始终返回 400。`send_with_retry` 的匹配条件全部不成立，落入 `Ok((_, response))` 这一支，不调用 `check_response`、不计任何数、不休眠，`request_id` 原样交回，由调用方后续检查 HTTP 状态并转成 `HttpError`。因此"重试多少次也没用"的错误在这里只出现一次。

最后看失败信息如何回到用户。超限时 `Error::Retry` 被 `python/src/error.rs` 转成 `RetryError`，构造时附带 `__cause__` 的 `HttpError`；后者携带最后一次响应的状态码、文本与 `is_transport_error` 标记。调用方据此可区分"服务端一直 503"与"始终连不上被拒端口"，前者应查服务容量，后者应查网络与地址。测试 `test_retry_error` 与 `test_connect_retry_error_preserves_transport_classification` 各自固定了这两种形态。

<figure class="wiki-viz" data-viz="lancedb-request-trace-path" data-kind="trace-path" data-title="一次请求从拼装到得到响应的轨迹"></figure>

## 关键取舍

- **计数而非计时**：重试额度按失败次数算，不设总时长上限；实际最坏耗时为上限次数乘单次超时加退避之和，运维要靠调低 read_timeout、timeout 或计数来收紧。
- **三类上限互相封顶**：`check_out_of_retries` 用或关系，任一满即停。这避免了混合失败场景无限延长，代价是某一类失败足以让其他类也得不到重试。
- **退避只看 `request_failures`**：连接与读失败不推动指数增长，避免误以为"三类失败共享指数"。
- **请求可克隆是重试前提**：`try_clone` 失败直接报 `Error::Runtime`，流式 body 必须用 `make_body` 重建，这也是原生重试流程要求 `try_clone()` 成功的原因。
- **5xx 重放由调用方开关**：幂等与否的知识留在调用点，传输层只提供按钮；结构化资源错误绝不重试。

## 边界与常见误解

- **"`retries=3` 表示首次之外还能重试 3 次"不对**：`>=` 判断使上限 3 在第三次失败时即终止，实际只重放两次；设 0 表示完全不重试。
- **"所有失败都会重试"不对**：只有 `reqwest` 报连接、超时/读体/解码错误与清单内状态码才进入重试；400 这类不在清单的状态作为 `Ok` 返回响应，由调用方报错；清单之外的结构化资源错误绝不重放。
- **"共有三个独立预算"只是计数视角**：三列各有上限，但 `check_out_of_retries` 任一超限即失败，且退避指数只用 `request_failures`。`with_retries(n)` 会把三列同时改成同一数字。
- **"超时和重试共享总预算"没有这回事**：`TimeoutConfig` 管每次传输的超时，`RetryConfig` 管次数与间隔，客户端没有全局截止时间字段。
- **"对象存储直读也走这套重试"不对**：`send_object_store` 是独立的单次重试逻辑并检查预签名过期，不消耗 `RetryCounter`，也不套用状态码清单。
- **"默认值写在 Python 里"不准确**：Python dataclass 字段默认全是 None，默认数（3、0.25、六个状态码、120 秒、300 秒）都在 Rust 解析时确定，环境变量只填补未显式设置的字段。
- **"重试次数会被别的请求消耗"不会**：计数只存在当前调用栈的 `RetryCounter` 里，并发请求各记各的；服务端看到的 `x-request-id` 也是每个请求各自生成，不跨调用复用。

## 源码落点

- [client.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/client.rs)：`RestfulLanceDbClient`、`ClientConfig`、`TimeoutConfig`、`RetryConfig`、`TlsConfig`、`try_new`、`default_headers`、`send_logging`、`send_object_store`、`send_with_retry`、`check_response`、`with_retries`。
- [retry.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/remote/retry.rs)：`RetryCounter`、`ResolvedRetryConfig` 及解析函数、`MAX_RETRY_SLEEP` 与全部单测。
- [error.rs](/D:/opensource-repos/vector/lancedb/rust/lancedb/src/error.rs)：`Error::Retry` 变体。
- [remote/__init__.py](/D:/opensource-repos/vector/lancedb/python/python/lancedb/remote/__init__.py)：Python `TimeoutConfig`、`RetryConfig`、`TlsConfig`、`ClientConfig`。
- [python/src/error.rs](/D:/opensource-repos/vector/lancedb/python/src/error.rs)：`Error::Retry` 到 `RetryError` 的映射。

## 参考

- [LanceDB 配置文档](https://lancedb.com/docs/configuration/)：环境变量与客户端选项的背景说明。
- [reqwest 错误文档](https://docs.rs/reqwest/latest/reqwest/struct.Error.html)：`is_connect`、`is_timeout`、`is_body`、`is_decode` 等方法语义。

## 与主核 / AI 的关系

远端客户端承接远端表的所有查询、写入与管理调用，检索与数据加载的延迟直接由退避、超时与重试次数决定。对批量向量化后的大写入，重试策略尤其关键：结果不明的写入不能盲目重放，而超时阈值过短会让长尾请求反复触发退避。本篇描述的是一次请求在 HTTP 层的寿命；它发生在 LanceDB 内核收到操作之前，也把许多治理选项（次数、间隔、超时）留在调用方可控范围内。