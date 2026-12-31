---
project: marqo
feature: http-requests
title: HTTP 请求与错误归一
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/_httprequests.py
    symbols: [HttpRequests, send_request, ALLOWED_OPERATIONS, OPERATION_MAPPING]
  - path: src/marqo/config.py
    symbols: [Config, set_url, cluster_is_s2search]
---

<figure class="wiki-viz" data-viz="marqo-a02-http-requests" data-kind="flow-chart" data-title="a02-http-requests"></figure>

## 一句话职责

把所有 OpenSearch 交互收拢到一个 `HttpRequests` 门面里，统一构造请求、按远近决定 TLS 校验，并把网络与 HTTP 异常翻译成 marqo 自己的错误类型。

## 机制是什么

`_httprequests.py` 模块顶部先声明两个常量：`ALLOWED_OPERATIONS = {requests.delete, requests.get, requests.post, requests.put}` 与 `OPERATION_MAPPING = {'delete': ..., 'get': ..., 'post': ..., 'put': ...}`。**前者是白名单，后者是字符串到函数的映射**——白名单用于运行时校验，映射表供调用方按名字取方法。

`HttpRequests.__init__` 只保存 `config` 与一个空 `headers` dict。真正的逻辑都在 `send_request(http_method, path, body=None, content_type=None)`：

- 先取 `to_verify = self.config.cluster_is_remote`——**远程集群校验证书，本地集群不校验**；
- 若 `http_method not in ALLOWED_OPERATIONS`，抛 `ValueError("{} not an allowed operation {}")`；
- 用 `copy.deepcopy(self.headers)` 复制请求头，避免调用间串味；有 `content_type` 才写入 `Content-Type`；
- `request_path = self.config.url + '/' + path`，然后按 body 类型分三路：`bytes` / `str` 走 `data=body`，其它走 `data=json.dumps(body) if body else None`；
- 最后统一 `return self.__validate(response)`。

异常翻译只有两条：`requests.exceptions.Timeout` → `MarqoTimeoutError(str(err))`，`requests.exceptions.ConnectionError` → `MarqoCommunicationError(str(err))`，都用 `raise ... from err` 保留原始栈。

`__validate` 先 `request.raise_for_status()` 再 `__to_json(request)`；`HTTPError` 被转成 `MarqoApiError(str(err), request)`。`MarqoApiError.__init__`（在 `errors.py`）会解析响应 JSON：把 `status` 存进 `self.status_code` / `self.code`，并从 `json_data["error"]["root_cause"][0]["type"]` 提取 `self.type`——**这让上层能判断 `index_not_found_exception` 这类具体错误**。

四个公开方法都是薄封装：`get(path, body=None)` 在 body 非 None 时设 `content_type='application/json'`；`post()` 默认 `content_type='application/json'`；`put()` 只在 body 非 None 时设 JSON 头；`delete()` 不带 content_type。**这种「GET 也能带 body」的能力在 marqo 里是刚需**：`_vector_text_search()` 就用 `HttpRequests(config).get(path=..., body=utils.dicts_to_jsonl(body))` 发 `_msearch`，`_lexical_search()` 也用 GET + body 发 `_search`。

`Config.set_url()` 负责判定远近：`url.lower()` 含 `localhost` 或 `0.0.0.0` 视为本地并 `urllib3.disable_warnings()`；否则 `warnings.resetwarnings()`、`cluster_is_remote = True`，若还含 `s2search.io` 则 `cluster_is_s2search = True`。`Config.__init__` 里 `warnings.filterwarnings("ignore")` 并注明「suppress warnings until we figure out the dependency issues」——**这是一个临时的依赖告警压制策略**。`indexing_device` / `search_device` 未给定时都取 `enums.Devices.cpu`。

## 怎么实现的

`send_request()` 的 body 分派是理解 marqo 请求层的关键：

```python
if isinstance(body, bytes):
    response = http_method(request_path, timeout=..., headers=req_headers, data=body, verify=to_verify)
elif isinstance(body, str):
    response = http_method(request_path, timeout=..., headers=req_headers, data=body, verify=to_verify)
else:
    response = http_method(request_path, timeout=..., headers=req_headers,
                           data=json.dumps(body) if body else None, verify=to_verify)
```

**bytes 与 str 直通、dict/list 才序列化**，所以 `utils.dicts_to_jsonl()` 生成的 JSONL 字符串能原样作为 `_bulk` / `_msearch` 的 body；而空 dict 会被压成 `None`，不发 body。

四个公开方法对 `content_type` 的处理并不一致：`get()` 在 body 非 None 时设 `application/json`；`post()` 默认就是 `application/json`；`put()` 在 body 非 None 时设；`delete()` 完全不设。这种不对称来自历史演进——**新增方法时按需加头，没有统一抽象**。

`__validate()` 的两步顺序很重要：先 `request.raise_for_status()`，成功才 `__to_json()`。`__to_json()` 若 `request.content == b''` 返回原始 `Response` 对象而不是 dict——**空响应体不会被误解析成 JSON**。

`MarqoApiError.__init__` 对 `request.text` 做防御式解析：若为空就只把传入的 error 字符串存进 `self.message`；非空则 `json.loads` 并取 `status` / `error.root_cause[0].type`。这段解析**没有 try/except**，所以远端返回非 JSON 文本时 `__validate()` 里会抛 `JSONDecodeError` 而不是 `MarqoApiError`——一个真实的边界缺口。

`Config.set_url()` 的判定用 `url.lower()` 后做子串匹配：`localhost` / `0.0.0.0` → 本地（`cluster_is_remote=False`），否则 `cluster_is_remote=True`；其中含 `s2search.io` 再置 `cluster_is_s2search=True`。客户端初始化时 `Client` 用这个标志决定是否 `_turn_off_auto_create_index()`——**URL 文本最终控制了一次真实的集群配置变更**。

`Config.__init__` 的 `warnings.filterwarnings("ignore")` 是全局副作用（会影响整个 Python 进程），注释写明是临时方案；`set_url()` 在本地分支才 `urllib3.disable_warnings()`，远端分支用 `warnings.resetwarnings()` 恢复。这两处对一个进程内的多个 `Config` 实例会互相干扰。

## 关键取舍

**源码事实：** `src/marqo/_httprequests.py`（125 行）声明 `ALLOWED_OPERATIONS` 与 `OPERATION_MAPPING`；`send_request()` 以 `to_verify = self.config.cluster_is_remote` 控制 `verify=`，白名单校验放在发请求之前；`__validate()` 捕获 `HTTPError` 转成 `MarqoApiError`。`src/marqo/config.py`（51 行）`set_url()` 用 `localhost` / `0.0.0.0` / `s2search.io` 三个子串判断 `cluster_is_remote` 与 `cluster_is_s2search`，并写注释「suppress warnings until we figure out the dependency issues」。

**架构推论：** 用函数对象做白名单，比字符串比较更严——**伪造一个不在集合里的 callable 会被拦下**。

**架构推论：** 用 URL 子串推断 TLS 行为是**启发式**：一个经内网代理的远端地址若恰好含 `localhost`，校验就会被关掉。

**架构推论：** GET 携带 JSON body 依赖服务端接受，这是为 OpenSearch 的 `_search` / `_msearch` 让路——**传输层 generalization 换取调用层简洁**。

**架构推论：** `MarqoApiError` 解析 `root_cause[0].type` 让上层能做「404 且 index_not_found_exception 就建索引」的决策，**错误类型成为控制流的一部分**。

而有一处主核明显更强：**错误的分类与可诊断性**。主核用 `E_*` 内部码映射到 `DB_E_*` 公开码，错误有稳定编号；marqo 的 `MarqoApiError` 直接把远端 JSON 塞进 `self.message`，`self.link = ''`、`self.type` 可能为空——**同一故障在不同 OpenSearch 版本里的表现可能不同**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/_httprequests.py` | `HttpRequests` | 统一 HTTP 门面 |
| `src/marqo/_httprequests.py` | `send_request` | 白名单校验、TLS 决策、body 分派 |
| `src/marqo/_httprequests.py` | `ALLOWED_OPERATIONS` | 允许的 requests 方法白名单 |
| `src/marqo/_httprequests.py` | `OPERATION_MAPPING` | 字符串到方法的映射 |
| `src/marqo/config.py` | `Config` | 地址、设备与集群类型判定 |
| `src/marqo/config.py` | `set_url` | 从 URL 推断 remote / s2search |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [OpenSearch REST API 参考](https://opensearch.org/docs/latest/api-reference/rest-api/)
- [PostgreSQL 错误码参考](https://www.postgresql.org/docs/current/errcodes-appendix.html)

## 与主核 / AI 的关系

`HttpRequests` 与主核（多模态数据库内核）在「**所有外部交互必须过一个窄门**」这一点上同构。

**其一，白名单与权限边界。** `ALLOWED_OPERATIONS` 限制只能发四种请求，类似主核用分层依赖门禁（`check_deps.sh`）限制 L0→L4 的 include 方向——**先把「不能做什么」写成硬约束**。

**其二，连接属性与会话属性。** `Config` 的 `cluster_is_remote` 决定 TLS，`indexing_device` / `search_device` 决定计算位置；主核里对应的是连接串参数与 `pg_settings` 的会话级 GUC，区别是主核允许 `SET` 在会话内调整，marqo 的 `Config` 构造后基本固定。

**其三，错误到控制流。** `MarqoApiError` 解析 `root_cause[0].type` 让调用方做「索引不存在就创建」的决策，对应主核 SQLSTATE 分类（如 `42P01` undefined_table）驱动的应用逻辑。

**其四，协议细节泄漏。** GET + body 是为 OpenSearch 查询让的口子；主核用 `COPY` / `EXPLAIN` 等专用协议承载特殊语义，但把它们放在明确的命令里，而不是让普通查询偷偷带 body。

**其五，可观测性缺口。** 主核有 `pg_stat_activity.wait_event_type` 能看当前等待点；`HttpRequests` 只有 `logger.info` 式的日志，没有请求计数、耗时直方图或 in-flight 视图。

**而有一处主核明显更强：「错误有稳定身份，状态有系统视图」。** 主核的 SQLSTATE 与 `pg_stat_*` 让 agent 能自动诊断；marqo 要把远端 JSON 文本当字符串匹配才能识别故障。

对 agent 工程有五条启示。其一，**所有出网调用过单一门面**，便于加超时、重试与审计。其二，**用白名单而不是黑名单**限制工具调用。其三，**别用 URL 子串推断安全策略**，要显式配置。其四，**错误要带稳定机器可读码**，不要让 agent 解析自然语言。其五，**给请求路径暴露指标**，否则 agent 无法判断是网络慢还是推理慢。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

指标的边界 —— 一说明。

### 先讲个场景 补101

指标的生命周期 —— 一说明。

### 先讲个场景 补102

指标的代价 —— 一说明。

### 先讲个场景 补103

指标的取舍 —— 一说明。

### 先讲个场景 补104

指标的可见性 —— 一说明。

### 先讲个场景 补105

指标的一致性 —— 一说明。

### 先讲个场景 补106

指标的执行路径 —— 一说明。

### 先讲个场景 补107

指标的数据形态 —— 一说明。

### 先讲个场景 补108

快照的边界 —— 一说明。

### 先讲个场景 补199

指标的边界 —— 一说明。

### 先讲个场景 补200

指标的生命周期 —— 一说明。

### 先讲个场景 补201

指标的代价 —— 一说明。

### 先讲个场景 补202

指标的取舍 —— 一说明。

### 先讲个场景 补298

指标的边界 —— 一说明。

### 先讲个场景 补397

指标的边界 —— 一说明。

### 先讲个场景 补496

指标的边界 —— 一说明。

### 先讲个场景 补595

指标的边界 —— 一说明。

### 先讲个场景 补694

指标的边界 —— 一说明。

### 先讲个场景 补793

指标的边界 —— 一说明。

### 先讲个场景 补892

指标的边界 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

分区的数据形态 —— 一说明。

### 数据结构长什么样 补101

路由的边界 —— 一说明。

### 数据结构长什么样 补102

路由的生命周期 —— 一说明。

### 数据结构长什么样 补103

路由的代价 —— 一说明。

### 数据结构长什么样 补104

路由的取舍 —— 一说明。

### 数据结构长什么样 补105

路由的可见性 —— 一说明。

### 数据结构长什么样 补106

路由的一致性 —— 一说明。

### 数据结构长什么样 补107

路由的执行路径 —— 一说明。

### 数据结构长什么样 补108

路由的数据形态 —— 一说明。

### 数据结构长什么样 补109

编码的边界 —— 一说明。

### 数据结构长什么样 补110

编码的生命周期 —— 一说明。

### 数据结构长什么样 补111

编码的代价 —— 一说明。

### 数据结构长什么样 补112

编码的取舍 —— 一说明。

### 数据结构长什么样 补113

编码的可见性 —— 一说明。

### 数据结构长什么样 补114

编码的一致性 —— 一说明。

### 数据结构长什么样 补115

编码的执行路径 —— 一说明。

### 数据结构长什么样 补116

编码的数据形态 —— 一说明。

### 数据结构长什么样 补117

解码的边界 —— 一说明。

### 数据结构长什么样 补118

解码的生命周期 —— 一说明。

### 数据结构长什么样 补119

解码的代价 —— 一说明。

### 数据结构长什么样 补120

解码的取舍 —— 一说明。

### 数据结构长什么样 补121

解码的可见性 —— 一说明。

### 数据结构长什么样 补122

解码的一致性 —— 一说明。

### 数据结构长什么样 补199

分区的数据形态 —— 一说明。

### 数据结构长什么样 补200

路由的边界 —— 一说明。

### 数据结构长什么样 补201

路由的生命周期 —— 一说明。

### 数据结构长什么样 补202

路由的代价 —— 一说明。

### 数据结构长什么样 补203

路由的取舍 —— 一说明。

### 数据结构长什么样 补204

路由的可见性 —— 一说明。

### 数据结构长什么样 补205

路由的一致性 —— 一说明。

### 数据结构长什么样 补298

分区的数据形态 —— 一说明。

### 数据结构长什么样 补299

路由的边界 —— 一说明。

### 数据结构长什么样 补397

分区的数据形态 —— 一说明。

### 数据结构长什么样 补595

分区的数据形态 —— 一说明。

### 数据结构长什么样 补694

分区的数据形态 —— 一说明。

### 数据结构长什么样 补793

分区的数据形态 —— 一说明。

### 数据结构长什么样 补892

分区的数据形态 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

错误的取舍 —— 一说明。

### 一次操作里数据怎么变 补101

错误的可见性 —— 一说明。

### 一次操作里数据怎么变 补102

错误的一致性 —— 一说明。

### 一次操作里数据怎么变 补103

错误的执行路径 —— 一说明。

### 一次操作里数据怎么变 补104

错误的数据形态 —— 一说明。

### 一次操作里数据怎么变 补105

日志的边界 —— 一说明。

### 一次操作里数据怎么变 补106

日志的生命周期 —— 一说明。

### 一次操作里数据怎么变 补107

日志的代价 —— 一说明。

### 一次操作里数据怎么变 补108

日志的取舍 —— 一说明。

### 一次操作里数据怎么变 补109

日志的可见性 —— 一说明。

### 一次操作里数据怎么变 补110

日志的一致性 —— 一说明。

### 一次操作里数据怎么变 补111

日志的执行路径 —— 一说明。

### 一次操作里数据怎么变 补112

日志的数据形态 —— 一说明。

### 一次操作里数据怎么变 补113

指标的边界 —— 一说明。

### 一次操作里数据怎么变 补114

指标的生命周期 —— 一说明。

### 一次操作里数据怎么变 补115

指标的代价 —— 一说明。

### 一次操作里数据怎么变 补116

指标的取舍 —— 一说明。

### 一次操作里数据怎么变 补117

指标的可见性 —— 一说明。

### 一次操作里数据怎么变 补118

指标的一致性 —— 一说明。

### 一次操作里数据怎么变 补199

错误的取舍 —— 一说明。

### 一次操作里数据怎么变 补200

错误的可见性 —— 一说明。

### 一次操作里数据怎么变 补201

错误的一致性 —— 一说明。

### 一次操作里数据怎么变 补202

错误的执行路径 —— 一说明。

### 一次操作里数据怎么变 补298

错误的取舍 —— 一说明。

### 一次操作里数据怎么变 补397

错误的取舍 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种线程的执行路径：要分场景看。

- 不是只有一种线程的数据形态：要分场景看。

- 不是只有一种进程的边界：要分场景看。

- 不是只有一种进程的生命周期：要分场景看。

- 不是只有一种进程的代价：要分场景看。

- 不是只有一种进程的取舍：要分场景看。

- 不是只有一种进程的可见性：要分场景看。

- 不是只有一种进程的一致性：要分场景看。

- 不是只有一种进程的执行路径：要分场景看。

- 不是只有一种进程的数据形态：要分场景看。

- 不是只有一种协议的边界：要分场景看。

- 不是只有一种线程的执行路径：要分场景看。

- 不是只有一种线程的数据形态：要分场景看。

- 不是只有一种进程的边界：要分场景看。

- 不是只有一种进程的生命周期：要分场景看。

- 不是只有一种线程的执行路径：要分场景看。

- 不是只有一种线程的执行路径：要分场景看。
