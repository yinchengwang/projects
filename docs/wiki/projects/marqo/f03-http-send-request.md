---
project: marqo
feature: http-send-request
title: HttpRequests 统一四动词与错误翻译
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/_httprequests.py
    symbols: [HttpRequests, send_request, ALLOWED_OPERATIONS, OPERATION_MAPPING, __validate, __to_json]
  - path: src/marqo/config.py
    symbols: [Config, cluster_is_remote, timeout]
  - path: src/marqo/errors.py
    symbols: [MarqoApiError, MarqoTimeoutError, MarqoCommunicationError]
  - path: src/marqo/neural_search/utils.py
    symbols: [dicts_to_jsonl]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [add_documents, search, delete_index]
  - path: src/marqo/index.py
    symbols: [Index, refresh]
---

# HttpRequests 统一四动词与错误翻译

## 先讲个场景

你在排查一个"bulk 写入报 400"的问题。调用链看起来没问题：`add_documents` 把一批文档拼成 JSONL 字符串，交给 `HttpRequests.post(path="_bulk", body=...)`，再进 `send_request`。你打开抓包工具，发现请求体里本该是一行行独立 JSON 的字符串，却变成了外层再包一层引号的 JSON 字符串——每一条 `\n` 都成了字面的 `\n` 两个字符。问题出在 `send_request` 对 body 类型的分支上：它看到 `body` 是 `str` 就直接 `data=body`，按理说不会被二次序列化，但你手里的调用方却把 JSONL 先塞进了 `dict` 再传进来。这一类"到底谁负责序列化"的困惑，在 marqo 里全部收敛到一个 125 行的文件里。

同一个文件还要回答三个问题。第一，四个动词 `get` / `post` / `put` / `delete` 各自给请求头加了什么，`delete` 为什么可能根本没有 `Content-Type`。第二，一次 `post` 从拼 URL、带超时、带 TLS 校验开关，到 `raise_for_status` 抛错、错误被包成 `MarqoApiError` 并附上原始响应，中间发生了什么。第三，超时、连接失败、状态码失败三条出错路径拿到的异常对象，字段差别有多大——重试逻辑该按哪个字段分派。这一页把 `send_request` 逐行拆开，并把它的调用方和错误出口一并讲清楚。

## 一句话职责

`HttpRequests` 是 marqo 所有 HTTP 的唯一出口：四个便捷方法把请求转给同一个 `send_request`，后者校验方法白名单、深拷贝请求头、按 `bytes` / `str` / 其余三种形态决定 `data`、拼 `config.url + '/' + path` 并带上 `timeout` 与由 `cluster_is_remote` 决定的 `verify`，最后把 `raise_for_status` 抛出的 `HTTPError` 包成 `MarqoApiError`、把 `Timeout` / `ConnectionError` 分别转成 `MarqoTimeoutError` / `MarqoCommunicationError`。

## 机制是什么

### 四个动词都收口到一个 `send_request`

`get` / `post` / `put` / `delete` 四个方法本身没有请求逻辑，各自只是选好 `requests.get` 等 callable 并决定 `content_type`，然后调用 `send_request`。真正发请求、拼 URL、处理响应和错误的代码只有一份。这意味着任何调用方——无论是 `Client` 门面、`Index` 实例方法还是 `neural_search` 模块函数——最终都走同一条路径，行为一致。文件里还定义了 `OPERATION_MAPPING`（四个动词名到 callable 的字典），但 `send_request` 并不使用它；它接收的 `http_method` 是调用方直接传进来的 callable。

<figure class="wiki-viz" data-viz="marqo-http-body-flow" data-kind="flow-chart" data-title="send_request 对 bytes、str 与 dict 三种 body 的分支"></figure>

### body 的三种形态决定序列化责任

`send_request` 对 `body` 做三路判断：`isinstance(body, bytes)` 走 `data=body`；`isinstance(body, str)` 也走 `data=body`；其余一切（dict、list、以及 `None`）走 `data=json.dumps(body) if body else None`。所以字符串——包括 `dicts_to_jsonl` 产出的 JSONL——是原样发送的，不会被 `json.dumps` 再包一层。这是 bulk 路径能正常工作的前提：`neural_search.add_documents` 调 `post(path="_bulk", body=utils.dicts_to_jsonl(...))` 时，传进来的是 `str`，于是直接进 `data`。反过来，`get` 检索时传的是 dict，`json.dumps` 把它变成 JSON 字符串。

### `Content-Type` 由四个便捷方法分别决定

`send_request` 只在 `content_type` 非空时往请求头里加 `Content-Type`。四个方法给的默认值不一样：`post` 的默认参数就是 `'application/json'`，所以任何 POST 默认都带类型头；`get` 与 `put` 默认 `None`，只有在 `body is not None` 时才补成 `'application/json'`；`delete` 压根没有 `content_type` 参数，调用 `send_request` 时也不传，所以 DELETE 请求永远没有 `Content-Type`，即使带了 body。这解释了"删改请求为什么可能缺类型头"。

### 错误出口分成三类

`send_request` 的 `try` 块只包住发请求与 `__validate` 两步，捕获两种 `requests` 异常：`Timeout` 转 `MarqoTimeoutError(str(err))`，`ConnectionError` 转 `MarqoCommunicationError(str(err))`。状态码错误不是在这里捕获，而是在 `__validate` 里：`raise_for_status()` 抛 `HTTPError`，被转成 `MarqoApiError(str(err), request)`——第二个参数把原始 `Response` 传了进去，于是 `MarqoApiError` 能从响应体里抽更多细节。三者都用 `raise ... from err` 保留原始异常链。

### `__to_json` 的空响应短路

`__validate` 在 `raise_for_status()` 之后调 `__to_json`：如果 `request.content == b''`，直接返回原始 `Response` 对象，不尝试解析 JSON；否则返回 `request.json()`。所以一次 204 或空体的 200 会让调用方拿到 `Response` 而不是 dict。注意 `__to_json` 本身不捕获 JSON 解析异常——如果响应体不是合法 JSON 又非空，`json.JSONDecodeError` 会原样冒出，不属于 marqo 自己的错误类型。

## 数据结构长什么样

### 白名单与"没用上"的映射表

| 名字 | 形态 | 是否生效 |
|---|---|---|
| `ALLOWED_OPERATIONS` | `{requests.delete, requests.get, requests.post, requests.put}` 构成的集合 | 生效：`send_request` 入口校验 callable 在集合里，否则抛 `ValueError` |
| `OPERATION_MAPPING` | `{'delete': requests.delete, 'get': requests.get, ...}` 字典 | 未生效：文件里定义了但 `send_request` 从不引用 |

白名单校验的是 callable 本身，不是字符串。`Index.refresh` 调 `self.http.post(...)` 传入的是 `requests.post` 这个对象，能通过校验；如果有人传一个自定义函数，即使语义上是 GET 也会被 `ValueError` 拒绝。

### `HttpRequests` 实例只有两个字段

`__init__` 里只有 `self.config = config` 与 `self.headers = dict()`。请求头初始为空字典，每次 `send_request` 用 `copy.deepcopy(self.headers)` 复制一份再加 `Content-Type`，所以便捷方法加的头不会污染 `self.headers`。当前源码里没有任何地方往 `self.headers` 写值—它始终为空—但深拷贝的设计为将来加认证头留了口子。注意 `Client` 的认证是把凭证嵌进 URL，而不是放这里。

### 三条错误路径的异常字段

| 触发 | 异常类 | 构造参数 | 额外字段 |
|---|---|---|---|
| `requests.exceptions.Timeout` | `MarqoTimeoutError` | `str(err)` | 无，只有继承来的 `message` |
| `requests.exceptions.ConnectionError` | `MarqoCommunicationError` | `str(err)` | 无，只有 `message` |
| `requests.exceptions.HTTPError` | `MarqoApiError` | `str(err), request` | `status_code`、`code`、`type`、`link` 从响应解析 |

前两条拿到的异常只有一条字符串消息；第三条拿到的对象带着 HTTP 状态码和从响应体抽出的结构化字段。这个差别是重试逻辑分派的依据：按异常类型就能区分"网络层失败"与"服务端明确拒绝了请求"。

### `__validate` 的两个返回形态

`__to_json` 的短路让 `__validate` 有两种截然不同的返回：状态码成功且响应体非空时返回 `request.json()` 的解析结果（通常是 dict 或 list），状态码成功但响应体为空时返回原始 `requests.Response`。也就是说，同一个 `HttpRequests.get` 在不同端点上可能返回 dict、也可能返回 `Response` 对象——调用方必须知道自己调的端点有没有响应体。像 `_bulk`、`_refresh`、`_cluster/settings` 这类写操作往往走空体分支，`delete_index` 拿到的就是原始 `Response`；而 `_mapping`、`_search`、`_aliases` 这类读操作返回解析后的 dict。这一差异不写在方法签名里（返回类型标注是宽泛的 `Any`），只能靠读端点语义判断。

### 超时与 TLS 开关的来源

`send_request` 每次请求都从 `config` 读两个值：`timeout` 与 `cluster_is_remote`。前者默认 `None`，意味着 requests 不设超时——一次卡住的远端请求会一直等到 TCP 层自己放弃。后者作为 `verify` 传给 requests，本机为假、远端为真。两个值都不是 `HttpRequests` 自己决定的，而是构造它的 `Config` 已经算好的；`HttpRequests` 只是把它们转成 requests 的参数。理解这一点就不会在 HTTP 层找"重试几次""超时多少"的逻辑——这个文件里一个都没有，重试与超时策略全在调用方或 requests 默认行为里。

<figure class="wiki-viz" data-viz="marqo-http-content-type" data-kind="matrix-grid" data-title="四个动词与各自 content_type 默认值的对应矩阵"></figure>

## 怎么实现的

### 第一步：白名单校验在发请求之前

`send_request` 的第一条语句是 `to_verify = self.config.cluster_is_remote`，把 TLS 开关先取成局部变量。紧接着 `if http_method not in ALLOWED_OPERATIONS: raise ValueError(...)`。这个检查发生在任何网络动作之前，所以传错 callable 的代价只是本地一次集合查找。它检查的是函数对象，四个 `requests` 模块级函数都是可哈希的，集合查找是常数时间。

### 第二步：深拷贝请求头并按需加类型头

`req_headers = copy.deepcopy(self.headers)` 复制出本次请求的头字典。然后 `if content_type is not None and content_type: req_headers['Content-Type'] = content_type`。这里有两个条件：既要非 `None` 又要真值，所以空字符串也不会写入。深拷贝保证四次便捷方法里对 `Content-Type` 的修改互不影响，也不写回 `self.headers`——这也是为什么 `self.headers` 在源码里始终是空的却不出错。

### 第三步：拼 URL，把 base 与 path 用斜杠相连

`request_path = self.config.url + '/' + path` 是纯字符串拼接，没有 `urljoin`、没有去掉重复斜杠、也没有对 `path` 做 URL 编码。如果 `config.url` 末尾带斜杠（比如用户写了 `http://localhost:9200/`），拼出来就是双斜杠 `//index/_search`。大多数 HTTP 服务端能容忍，但这不是库层做的规整——`Config.set_url` 只做小写判断和原样保存，不修剪尾斜杠。

### 第四步：body 的三路分支与序列化责任

`bytes` 分支与 `str` 分支的代码几乎逐字相同，都是 `data=body`，区别只在类型判断。这样做的实际效果是：`str` 类型（含 JSONL）原样发送，`bytes`（如图片二进制）也原样发送，只有 dict/list 才走 `json.dumps(body)`。而 `json.dumps(body) if body else None` 里那个真值判断意味着空 dict `{}`、空 list `[]`、`None` 都会被当作"没有 body"，发成 `data=None`——不是 `data='{}'`。这是一个容易踩的边界：想发一个空 JSON 对象时，这个实现会把它当成无请求体。

### 第五步：每个分支都带同一组公共参数

三个分支的调用都传了四个相同的关键字参数：`timeout=self.config.timeout`、`headers=req_headers`、`verify=to_verify`，以及各自的 `data=...`。`timeout` 默认 `None`（`Client` 不传），意味着 requests 不设超时；`verify` 是布尔，来自 `Config` 对 URL 的推断，本机为假、远端为真。把 `verify` 放在每个分支里而不是提取成公共变量，说明这段代码是复制粘贴式写的——好处是三路行为完全一致，坏处是改一处要改三处。

### 第六步：`__validate` 先抛状态码、再解 JSON

`send_request` 拿到响应后 `return self.__validate(response)`。`__validate` 里 `try` 块的第一句是 `request.raise_for_status()`：状态码 4xx/5xx 时 requests 抛 `HTTPError`，控制流立刻跳到 `except`，后面的 `__to_json` 根本不会执行。这个顺序很关键——服务端返回错误 JSON 时，调用方拿到的是被包装后的 `MarqoApiError`，而不是被解析出来的错误字典。只有状态码成功时，`__to_json` 才检查 `request.content == b''`：空体返回原始 `Response`，非空体返回 `request.json()`。

### 第七步：`HTTPError` 被包成带响应的 `MarqoApiError`

`except requests.exceptions.HTTPError as err: raise MarqoApiError(str(err), request) from err`。这里把原始 `Response` 作为第二个参数传进去，`MarqoApiError.__init__` 会立即读它的 `status_code` 与 `text`：有 `text` 就 `json.loads` 并抽 `status` / `error.root_cause[0].type`，没有就把传进来的错误字符串当 `message`。所以调用方 `except MarqoApiError as e` 之后，既能拿到 `e.status_code`，也能拿到解析后的 `e.message`——"异常里为什么还有响应体"的答案就在这句构造调用里。

### 第八步：`Timeout` 与 `ConnectionError` 只带消息

`send_request` 的两个 `except` 分支分别 `raise MarqoTimeoutError(str(err)) from err` 与 `raise MarqoCommunicationError(str(err)) from err`。它们只把 `requests` 异常的字符串消息传给 marqo 异常，没有传 `Response`——因为这两种失败根本拿不到 HTTP 响应。于是这两个异常对象只有继承来的 `message` 字段，没有 `status_code`。上层按 `isinstance` 就能分辨：拿到 `MarqoApiError` 说明服务端回了明确的状态码，拿到另外两个说明请求没能完成一次完整的 HTTP 往返。

### 第九步：`__to_json` 不兜 JSON 解析失败

`__to_json` 对非空响应直接 `request.json()`，没有 `try/except`。所以一个 200 但正文是 HTML 或乱码的响应会让 `json.JSONDecodeError` 冒到调用方，不属于三种 marqo 异常中的任何一种。`HttpRequests` 的"错误翻译"只覆盖网络层两种失败和服务端状态码失败，不覆盖响应体格式错误——这是它的职责边界。

### 第十步：便捷方法里的 `content_type` 差异

`get` 与 `put` 的写法几乎一样：`content_type = None`，`if body is not None: content_type = 'application/json'`，再转 `send_request`。`post` 直接把默认参数设为 `'application/json'`，无条件带类型头。`delete` 的签名里没有 `content_type`，调用 `send_request(requests.delete, path, body)` 时按位置传参，第四个参数 `content_type` 保持默认 `None`。这四条差异合起来就是"删改请求可能缺类型头"的全部原因：DELETE 永远没有，GET/PUT 无 body 时没有，只有 POST 总有。

### 第十一步：调用方怎么用它

`neural_search.add_documents` 用 `post(path="_bulk", body=dicts_to_jsonl(...))` 走 str 分支；`search` 与 `_vector_text_search` 用 `get(path=..., body={...})` 走 dict 分支并经 `json.dumps`；`delete_index` 用 `delete(path=index_name)` 走无 body 的 else 分支；`Index.refresh` 用 `post(path=.../_refresh)` 走有默认类型头、无 body 的 post。`backend.add_customer_field_properties` 则直接 `put(path=..., body=json.dumps(body))`，把 dict 先自己序列化成 str——这说明调用方有时也会主动走 str 分支，来避免 `send_request` 的 `json.dumps` 带来的格式差异。文件里还有 `OPERATION_MAPPING` 这个字典，但它是死代码：没有任何一处用它做动词到 callable 的查找。

### 第十二步：`Index` 门面上的 refresh 为什么也走这里

`Index.refresh` 只有一行 `return self.http.post(path=F"{self.index_name}/_refresh")`。它不带 body，于是 `post` 仍给它加上默认的 `Content-Type: application/json`，但 `send_request` 的 body 分支走 else 且 `body` 为 `None`，最后发出 `data=None`。也就是说这个 POST 带着 JSON 类型头、却没有请求体——服务端只看路径，不在意头。这条路径演示了"便捷方法默认类型头"与"body 分支"是两套独立逻辑：类型头在 `post` 里决定，`data` 在 `send_request` 里决定，一个 POST 可以同时有 JSON 头和空 body。

### 第十三步：多字段检索为什么也靠 str 分支

`_vector_text_search` 在拼多字段查询时，把一串 dict 交给 `dicts_to_jsonl` 变成 JSONL，再调 `get(path=..., body=...)`。这里有个反直觉之处：`get` 的便捷方法看到 `body is not None` 就补 `Content-Type: application/json`，而 `send_request` 看到 body 是 `str` 就直接放进 `data`——于是这是一次"GET 请求 + JSON 类型头 + JSONL 字符串请求体"的组合。GET 带 body 在 HTTP 规范里并不常见，但 OpenSearch 的 `_msearch` 正是这样要求的。marqo 的 `get` 方法名因此不代表"无请求体的读取"，它只代表"用 requests.get 这个动词"。

### 第十四步：错误翻译发生在哪个调用栈层

把整条栈拉平：`Client` / `Index` / `neural_search` 负责"发起哪个动词、拼哪个 path、body 是什么"；`HttpRequests` 的便捷方法负责"决定内容类型"；`send_request` 负责"发请求、翻译网络错误"；`__validate` 负责"翻译状态码错误、决定是否解析 JSON"；`MarqoApiError.__init__` 负责"从响应体抽结构化字段"。任何一层都不重试，也不改上层的调用意图。出错时上层拿到的异常类型直接对应到某一层：`ValueError` 说明参数没过白名单（send_request 入口），`MarqoTimeoutError` / `MarqoCommunicationError` 说明请求没完成往返（网络层），`MarqoApiError` 说明往返完成但服务端拒绝了（状态码层），`JSONDecodeError` 说明往返成功但响应体不可解析（解析层）。这张映射表不写在源码里，而是由四段代码的行为自然形成的。

### 第十五步：为什么 `verify` 不在便捷方法里决定

四个便捷方法都不碰 `verify`，它只在 `send_request` 里被读成 `to_verify = self.config.cluster_is_remote`。这意味着同一个 `HttpRequests` 实例的四个动词共享同一个 TLS 策略，不会因为动词不同而对证书校验态度不同。要把 TLS 策略挪到便捷方法里就得改四处，而现在只需在 `send_request` 里读一次配置。这个细节也说明 `Config` 为什么把 `cluster_is_remote` 当成配置字段而不是请求参数——它是客户端级别的事实，不是单次请求级别的选择。

### 第十六步：类型标注与实现的一个错位

`send_request` 的 `body` 参数标注是 `Optional[Union[Dict[str, Any], List[Dict[str, Any]], List[str], str]]`——里面没有 `bytes`。但函数体的第一个分支偏偏检查 `isinstance(body, bytes)`。也就是说，实现支持 bytes，类型标注却不承认它。静态类型检查器会把"传 bytes 进来"判为类型错误，而运行时它能正常工作。同样地，标注里也没有 `List[str]` 之外的其他序列类型，但 else 分支对任何非 bytes、非 str 的值都一视同仁地 `json.dumps`。这类"标注比实现窄"的情况说明标注是后补的、没跟着实现同步。读这一页时如果只信类型标注，会漏掉 bytes 这条真实存在的路径。文件顶部还 `import pprint`，但通篇没有一次调用——又一处导入与实现不对齐的证据。

### 第十七步：从一次 `get` 看完整的信息流

`HttpRequests(config).get(path=f"{index_name}/_mapping")` 是缓存预热时的调用。沿着它走一遍：`get` 看到 `body is None`，`content_type` 保持 `None`；`send_request` 收到 `http_method=requests.get`、`body=None`、`content_type=None`；白名单校验通过；`copy.deepcopy(self.headers)` 得到空字典，没有 `Content-Type`；拼出 `config.url + '/' + f"{index}/_mapping"`；body 走 else 分支、`json.dumps(None) if None else None` 得到 `data=None`；请求带 `timeout=None` 与 `verify=cluster_is_remote` 发出；`__validate` 先 `raise_for_status()`，再 `__to_json`——响应非空就返回 `json()` 的 dict，调用方据此读 `_meta` 与 `properties`。这条链上没有任何一处做重试、分页或缓存，`get` 只是"一次 GET 加一次解析"。理解这条最简路径，再回头看 bulk 的 str 分支与检索的 dict 分支，差异就只剩 body 那一步。

### 第十八步：为什么这个文件不填 `Authorization`

`self.headers` 是空字典，四个便捷方法只往里加 `Content-Type`，从不加认证头。原因在 `Client.__init__`：它把 `main_user` / `main_password` 通过 `utils.construct_authorized_url` 嵌进 URL，形成 `scheme://user:pass@domain` 的形式，再把这个 URL 交给 `Config`。于是 `HttpRequests.send_request` 拼出的 `request_path` 已经带凭证，requests 会从 URL 里解析出 basic auth 信息。这就是为什么 HTTP 层完全不需要认证逻辑——认证发生在更早的 URL 构造阶段，而不是请求头里。也正因为如此，`Config.set_url` 看到的 URL 是带凭证版本，它仅仅对整串做小写判断，凭证部分既不帮忙也不干扰归因。

### 第十九步：请求路径拼接的一个隐含约定

`request_path = self.config.url + '/' + path` 假设 `path` 是不带前导斜杠的相对路径。所有调用方都遵守这个约定：`"_aliases"`、`f"{index_name}/_search"`、`f"{index}/_mapping"` 都不以斜杠开头。如果某处传进 `"/_bulk"`，拼出来就是 `url//_bulk`，双斜杠虽然多数服务端能容忍，但库层不做纠正。这个约定 nowhere 写进文档，只靠调用方的写法一致来维持。换句话说，`HttpRequests` 的 path 参数不是"URL 片段"而是"相对路径"，理解这一点才能解释为什么它从不调用 `urljoin` 或 `quote`——它假设调用方已经把路径拼好、编码好，自己只负责加一个斜杠。

### 第二十步：把四类异常映射到排障动作

把这一页的错误路径汇总成一张可执行的排障表：`ValueError` 出现时，问题在调用方传了不在 `ALLOWED_OPERATIONS` 里的 callable，改调用方即可；`MarqoTimeoutError` 出现时，请求已经发出但超过 `config.timeout`，先查服务端是否卡住、再考虑给 `Config` 传一个非零超时；`MarqoCommunicationError` 出现时，连接根本没建立，查 URL、DNS、TLS 证书（注意 `verify` 由 URL 子串推断，远端地址会校验证书）；`MarqoApiError` 出现时，服务端明确回了状态码，`status_code` 与 `type` 字段已经解析好，直接按 `error.root_cause[0].type` 判断是映射错误、查询语法错误还是资源不足。第五种情况——`JSONDecodeError` 原样冒出——意味着服务端回了 200 但正文不是 JSON，通常指向代理或网关返回了 HTML 错误页。这五种异常形状互不相同，按 `isinstance` 就能分派，不需要去匹配字符串。

<figure class="wiki-viz" data-viz="marqo-http-post-sequence" data-kind="sequence-diagram" data-title="一次 post 从拼 URL 到 __validate 抛错的往返时序"></figure>

## 一次操作里数据怎么变

拿一次 `post(path="_bulk", body=dicts_to_jsonl([...]))` 走完整条链，只看几个观察点。

| 步 | 动作 | `data` 形态 | `headers` | 结果 |
|---|---|---|---|---|
| 0 | `HttpRequests(config)` | — | `{}` | 实例只有 config 与空 headers |
| 1 | `post()` 定 content_type | — | `{'Content-Type': 'application/json'}`（局部） | 传 `requests.post` 给 send_request |
| 2 | 白名单与深拷贝 | — | 复制出 req_headers | callable 通过校验 |
| 3 | body 类型判断 | `str` → 原样 | 不变 | 不经过 `json.dumps` |
| 4 | 拼 URL 与发请求 | `url + '/' + '_bulk'` | 带 timeout / verify | 一次 HTTP POST |
| 5 | 状态码 200 | — | — | `__to_json` 返回解析后的 dict |
| 5′ | 状态码 400 | — | — | `raise_for_status` 抛 `HTTPError` → `MarqoApiError` |
| 5″ | 超时 / 断连 | — | — | `MarqoTimeoutError` / `MarqoCommunicationError` |

第 3 步是排查"JSONL 被二次序列化"的关键：因为 `dicts_to_jsonl` 返回的是 `str`，`send_request` 直接把它放进 `data`，所以请求体就是一行行独立 JSON，不会被外再包一层。如果调用方误把 JSONL 包进一个 dict（如 `{"body": jsonl_string}`），就会走 else 分支被 `json.dumps` 序列化，那才会出现"字面 `\n`"的现象。

第 5′ 步里，`MarqoApiError` 的构造发生在 `raise_for_status` 之后、`__to_json` 之前，所以即便服务端返回的是 400 加一段错误 JSON，调用方也不会拿到解析后的错误字典，而是拿到异常对象。第 5″ 步里两种异常都只有消息，没有 `status_code`——重试逻辑若想按状态码分派，只能对 `MarqoApiError` 生效，对另外两种要按异常类型分派。

把一次失败的 POST 再单独走一遍，能看清响应内容在三层之间怎么变形。假设 bulk 请求返回 400，正文是 `{"error":{"root_cause":[{"type":"mapper_parsing_exception"}]},"status":400}`：第一层 `requests` 把状态码和正文装进一个 `Response` 对象；第二层 `raise_for_status()` 抛 `HTTPError`，字符串形如 `400 Client Error: Bad Request for url: ...`，此时正文还安静地躺在 `Response.text` 里；第三层 `MarqoApiError(str(err), request)` 拿到 `Response` 后立刻 `json.loads(request.text)`，抽出 `code = 400`（来自顶层 `status` 字段）、`type = "mapper_parsing_exception"`（来自 `error.root_cause[0].type`），并把整个解析后的字典写成 `message`。调用方 `except MarqoApiError as e` 时，`e.message` 是字典而不是字符串，`str(e)` 则由 `MarqoApiError.__str__` 拼成一行完整描述。注意这条链里没有任何"重试"动作——`send_request` 发一次就算一次，400 只是被翻译成异常往上抛，重试与否完全由更上层的 `add_documents` 或调用方决定。

反过来，若同一请求在 DNS 解析阶段就失败，`requests.post` 抛的是 `ConnectionError`，`send_request` 直接转成 `MarqoCommunicationError(str(err))`；这条链里根本不存在 `Response`，所以异常里没有 `status_code`、没有响应体，也不可能有 `type` 字段。两种失败对调用方呈现为完全不同的异常形状，这正是"按异常名就知道卡在哪一层"——网络层失败连响应都没拿到，服务端失败则带着完整的结构化信息。

<figure class="wiki-viz" data-viz="marqo-http-error-state" data-kind="state-diff" data-title="超时、连接失败与状态码失败三条出路的异常字段差异"></figure>

## 关键取舍

### 取舍一：把序列化责任交给 body 类型，而不是调用方显式声明

`send_request` 用 `isinstance` 判断决定要不要 `json.dumps`，好处是调用方可以直接传 dict 而不必每次手写序列化；代价是"字符串到底该不该再序列化"变成隐式约定——JSONL 这类已经序列化的字符串必须靠"它是 str 类型"来避免二次加工。一旦调用方把字符串塞进 dict，就会出错且难以察觉。

### 取舍二：四个动词各自决定 `Content-Type`，而不是统一入口

便捷方法各写各的默认类型头，好处是每个方法的默认值贴合自己的常见用法（POST 带 body 是常态，GET/DELETE 无 body 是常态）；代价是行为不齐：`delete` 永远没有类型头，`get`/`put` 无 body 时也没有。这不是一个统一策略，而是四段独立代码。

### 取舍三：只翻译三类错误，不包裹 JSON 解析失败

`send_request` 捕获两种 requests 网络异常，`__validate` 捕获一种状态码异常，三者都转成 marqo 异常。其余异常（JSON 解析失败、`ValueError`、未知异常）原样冒出。好处是不隐藏编程错误，代价是调用方 `except MarqoError` 并不能兜住"200 但正文坏掉"这类情况。

### 取舍四：错误类携带原始响应，而不是只留消息

`MarqoApiError(str(err), request)` 把 `Response` 传进异常构造器，让调用方能读 `status_code`、`code`、`type`。好处是排障信息完整，代价是异常对象持有整个响应（包括可能的二进制内容），且构造器里立即做 `json.loads`——如果响应体不是合法 JSON，会在异常构造过程中抛 `JSONDecodeError`，掩盖原本的 HTTP 错误。

## 边界与常见误解

**误解一：以为 `OPERATION_MAPPING` 被用来把动词字符串映射到 callable。** 不是。它定义了但没被引用，真正生效的是 `ALLOWED_OPERATIONS` 集合校验，方法以 callable 形式直接传入。

**误解二：以为 `delete` 会自动带 `application/json`。** 它的签名没有 `content_type` 参数，调用 `send_request` 时也不传，所以 DELETE 请求永远没有 `Content-Type`，哪怕带了 body。

**误解三：以为空 dict 会被发成 `{}`。** `data=json.dumps(body) if body else None` 的真值判断让 `{}` 走 `None` 分支，请求体为空。想发空 JSON 对象时这个实现不会如你所愿。

**误解四：以为 `send_request` 会规整 URL。** 它只是 `config.url + '/' + path` 的字符串拼接，不去重斜杠、不做 URL 编码。base 末尾带斜杠会产生双斜杠。

**误解五：以为状态码失败会先解析错误 JSON。** 不会。`__validate` 里 `raise_for_status()` 在 `__to_json()` 之前，HTTPError 一抛就跳到 `except`，响应体是在 `MarqoApiError` 构造器里被解析的，而不是在 `__validate` 的正常路径里。

**误解六：以为 `self.headers` 里存放着认证信息。** 它始终是空字典；`Client` 的认证是把凭证嵌进 URL，而不是用 Authorization 头。

**误解七：以为 200 空响应会返回 `None`。** `__to_json` 在 `request.content == b''` 时返回原始 `Response` 对象，不是 `None`，也不是 dict。

**误解八：以为 `except MarqoError` 能兜住所有失败。** JSON 解析失败（`json.JSONDecodeError`）与请求头白名单失败（`ValueError`）都不是 MarqoError，会原样冒出。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/_httprequests.py` | `HttpRequests` | 唯一 HTTP 出口；`__init__` 只存 config 与空 headers |
| `src/marqo/_httprequests.py` | `send_request` | 白名单校验、body 三路分支、拼 URL、错误翻译 |
| `src/marqo/_httprequests.py` | `ALLOWED_OPERATIONS` | 四个 requests callable 组成的白名单 |
| `src/marqo/_httprequests.py` | `OPERATION_MAPPING` | 定义了但未使用的动词映射字典 |
| `src/marqo/_httprequests.py` | `__validate` | `raise_for_status` 在解 JSON 之前；HTTPError → MarqoApiError |
| `src/marqo/_httprequests.py` | `__to_json` | 空 content 返回原始 response，否则 `json()` |
| `src/marqo/config.py` | `cluster_is_remote` | 转成 `verify` 参数 |
| `src/marqo/neural_search/utils.py` | `dicts_to_jsonl` | 产出 JSONL 字符串，走 str 分支原样发送 |
| `src/marqo/neural_search/neural_search.py` | `add_documents` | bulk 写入调用 `post(path="_bulk", body=...)` |
| `src/marqo/errors.py` | `MarqoApiError` | 从响应体抽 `status_code` / `code` / `type` |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`HttpRequests`、`send_request` 与错误类的源码出处，本页所有符号的出处。
- [requests 快速上手：请求体与响应](https://requests.readthedocs.io/en/latest/user/quickstart/)：`data=` 与 `json=` 的区别、`raise_for_status()` 的语义，对应 body 分支与 `__validate` 的行为。
- [OpenSearch Bulk API 文档](https://opensearch.org/docs/latest/api-reference/document-apis/bulk/)：`_bulk` 端点要求的 JSONL 请求体格式，解释为什么 bulk 路径依赖 str 分支不二次序列化。

## 与主核 / AI 的关系

主核的执行层把"请求构造、状态码判定、错误分类"拆成可单独测试的几段，而 marqo 把它们压进一个 125 行的类里。对照这一页，五条工程启示：

1. **序列化责任要显式。** body 类型隐式决定是否 `json.dumps`，会让"已序列化的字符串"这类输入踩坑。给 agent 写 HTTP 层时，应当提供明确的 `json=` 与 `data=` 入口，而不是靠 `isinstance` 猜。
2. **同类入口的默认值要对齐。** 四个动词各有各的 `Content-Type` 策略，DELETE 永远缺头。接口设计时应让"是否带类型头"由一个统一策略决定，避免调用方记四个规则。
3. **错误翻译要覆盖完整。** 三类异常被翻译，JSON 解析失败却原样冒出，破坏了"统一错误类型"的承诺。给 agent 写的客户端应当把响应解析失败也纳入错误分层，否则 `except` 兜不全。
4. **异常携带上下文要克制。** `MarqoApiError` 在构造器里立即 `json.loads` 原始响应，解析失败会掩盖原本的 HTTP 错误。上下文应该懒加载或用防御式解析，别让"加信息"变成"加新的失败点"。
5. **死代码是理解的陷阱。** `OPERATION_MAPPING` 看起来像动词分发的核心，实际毫无作用。给 agent 读代码时，逐条确认"定义处"与"使用处"是否成对，能挡住这类"看起来重要其实没用"的误判。
