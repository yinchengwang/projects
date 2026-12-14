---
project: marqo
feature: error-model
title: 错误分层：五种 MarqoError 与 API 响应体解析
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/errors.py
    symbols: [MarqoError, MarqoApiError, MarqoNonNeuralIndexError, MarqoCommunicationError, MarqoTimeoutError, root_cause]
  - path: src/marqo/_httprequests.py
    symbols: [send_request, __validate, MarqoApiError, MarqoTimeoutError, MarqoCommunicationError]
  - path: src/marqo/neural_search/backend.py
    symbols: [get_index_info, MarqoNonNeuralIndexError]
  - path: src/marqo/neural_search/index_meta_cache.py
    symbols: [populate_cache, get_index_info]
  - path: src/marqo/neural_search/neural_search.py
    symbols: [MarqoError, MarqoApiError, validate_doc]
  - path: src/marqo/utils.py
    symbols: [construct_authorized_url, MarqoError]
---

# 错误分层：五种 MarqoError 与 API 响应体解析

## 先讲个场景

你写了一段"通用兜底"：`try: client.search(...) except MarqoError as e: log.error(str(e))`。本以为能兜住所有失败，结果几种漏网之鱼接连出现。第一，传了一个字段名叫 `__vector_title` 的查询，`validation` 抛的是 `MarqoError`，兜住了。第二，服务端返回 400，`__validate` 抛 `MarqoApiError`，它继承 `MarqoError`，也兜住了。第三，集群返回 200 但正文是网关的 HTML 错误页——`request.json()` 抛的是 `json.JSONDecodeError`，不是 `MarqoError`，直接穿透了你的兜底。第四，你想在日志里带上错误类型做聚合，却发现 `MarqoApiError` 的 `type` 有时是 `mapper_parsing_exception`、有时是空字符串，同一句报错为什么有时带类型有时不带？第五，你按日志文本前缀判断异常，`MarqoNonNeuralIndexError` 打印出来却是 `MarqoCommunicationError, ...`——前缀写错了类名。第六，你在跨索引检索里看到一次失败，却分不清它发生在缓存预热、网络传输还是服务端校验——因为三类异常的形状完全不同，而日志只留了字符串。这五个异常类的定义只有 63 行，但字段、字符串格式和触发位置藏着好几处不一致——这一页逐个拆开，给出一条"按异常类型而非文本分派"的排障路线，让每一次失败都能对回它的发生层。

## 一句话职责

`errors.py` 定义了一根异常基类和四个子类：`MarqoError` 只存 `message`，`MarqoApiError` 额外从 HTTP 响应体抽 `status_code` / `code` / `type` / `link` 四个字段，其余三个子类（`MarqoNonNeuralIndexError` / `MarqoCommunicationError` / `MarqoTimeoutError`）只是换了 `__str__` 文案；调用方 `except MarqoError` 能兜住这五个类型，但兜不住 JSON 解析失败等非 Marqo 异常。

## 机制是什么

### 继承关系：一根基类，四个子类

五个类全在同一个文件里。`MarqoError` 继承 Python 内建 `Exception`，四个子类都直接继承 `MarqoError`。没有多级继承，也没有 mixin。这意味着 `isinstance(e, MarqoError)` 对五者都为真，想按状态码分支必须先 `isinstance(e, MarqoApiError)` 再读字段，否则会拿到 `AttributeError`。四个子类中只有 `MarqoApiError` 重写了 `__init__` 并新增字段，其余三个只重写了 `__str__`——它们没有新字段，全部复用基类的 `message`。

<figure class="wiki-viz" data-viz="marqo-error-hierarchy" data-kind="graph-relate" data-title="MarqoError 到四个子类的继承与字段关系"></figure>

### 基类 `MarqoError` 只有 `message`

基类的 `__init__` 把 `message` 存进 `self.message`，再 `super().__init__(self.message)` 把同一条消息交给 `Exception`。`__str__` 返回 `f'MarqoError. Error message: {self.message}'`。没有错误码、没有分类枚举、没有 cause 链字段（`raise ... from err` 形成的 `__cause__` 是 Python 异常机制自带的，不在这个类里）。所以捕获基类时，调用方唯一能稳定读到的自定义字段就是 `message`。

### `MarqoApiError` 多出四个字段

它的 `__init__(self, error: str, request: Response)` 先把 `status_code = request.status_code`，再把 `code` / `link` / `type` 都初始化为 `None`。接下来分两路：如果 `request.text` 非空，`json.loads(request.text)` 得到字典，`message` 被设成整个字典；`code` 取字典的顶层 `status` 字段；`link` 设成空串 `''`（注意不是 None，也不是从响应里读的值）；`type` 只有当字典里同时有 `error` 键、`error` 是字典且含 `root_cause`、且 `root_cause` 列表长度大于零时，才取 `error.root_cause[0].get('type')`。否则 `message` 就是传进来的 `error` 字符串——通常是 `raise_for_status()` 生成的那段英文。

### `__str__` 的两个分支由 `code` 与 `link` 的真值决定

`MarqoApiError.__str__` 判断 `if self.code and self.link`：两者都真时返回一条包含 `code`、`message`、`link`、`type` 的完整描述；否则只返回 `f'MarqoApiError. {self.message}'`。由于构造器里 `link` 只要进了 JSON 分支就被设成 `''`（空串为假），**即使响应体里有 `status` 字段，`if self.code and self.link` 也不会成立**——`link` 永远为空串，没有任何地方给它赋非空值。所以实际运行中 `MarqoApiError.__str__` 几乎总是走简化分支，那条"完整描述"是一段走不到的代码。

### 另外三个子类只换字符串前缀

`MarqoNonNeuralIndexError.__str__` 返回 `f'MarqoCommunicationError, {self.message}'`——前缀写的是 "MarqoCommunicationError" 而不是类名本身，这是一处明显的复制粘贴错误。`MarqoCommunicationError.__str__` 同样返回 `MarqoCommunicationError, {message}`，两者前缀完全相同，只靠异常类名区分。`MarqoTimeoutError.__str__` 返回 `f'MarqoTimeoutError, {self.message}'`，是三者里唯一前缀与类名一致的。这些前缀只影响人类可读的日志，不参与类型判断——`isinstance` 看的是类，不是 `str()` 的文本。

### `root_cause` 的抽取为什么时有时无

同一句 HTTP 报错，有时 `e.type` 是具体错误类型，有时是空串，分叉点就在 `error.root_cause` 这个嵌套结构上。OpenSearch 的错误响应通常长成 `{"error": {"root_cause": [{"type": "..."}]}, "status": 400}`，这时能抽到 `type`。但若是网关返回的简化错误体、或非 OpenSearch 来源的 4xx，`error` 键可能不存在、`root_cause` 可能为空列表、甚至第一项里没有 `type` 键——任一情况都让 `type` 停在空串 `''`。这是"响应体形状决定异常字段"的典型例子：异常类本身不生成错误类型，它只是把服务端响应里的一个可选字段抄过来。

<figure class="wiki-viz" data-viz="marqo-error-root-cause" data-kind="flow-chart" data-title="MarqoApiError 从响应体抽 root_cause 的分支"></figure>

## 数据结构长什么样

### 五个类的字段对照

| 类 | 自定义字段 | `__init__` | `__str__` 前缀 |
|---|---|---|---|
| `MarqoError` | `message` | 存 message 并 `super()` | `MarqoError. Error message:` |
| `MarqoApiError` | `message`（dict 或 str）、`status_code`、`code`、`link`、`type` | 解析 HTTP 响应 | `MarqoApiError.` 或完整描述（实际不可达） |
| `MarqoNonNeuralIndexError` | 无新增 | 继承基类 | `MarqoCommunicationError,`（文案错写成别的类名） |
| `MarqoCommunicationError` | 无新增 | 继承基类 | `MarqoCommunicationError,` |
| `MarqoTimeoutError` | 无新增 | 继承基类 | `MarqoTimeoutError,` |

### `MarqoApiError` 四个字段的赋值来源

| 字段 | 初值 | 响应体非空时 | 响应体为空时 |
|---|---|---|---|
| `status_code` | `request.status_code` | 不变 | 不变（始终有值） |
| `code` | `None` | `json_data.get('status')` | 保持 `None` |
| `link` | `None` | `''`（空串） | 保持 `None` |
| `type` | `None` | `error.root_cause[0].get('type')` 或 `''` | 保持 `None` |
| `message` | — | 整个解析后的 dict | 传进来的 `error` 字符串 |

注意 `link` 的三态：响应体为空时是 `None`，非空时是 `''`，从来没有非空值。`__str__` 的 `if self.code and self.link` 因此永远为假——`None` 和 `''` 都是假值。这是一处"字段存在但永远不参与分支"的死逻辑。

### 五个异常类的触发位置

| 类 | 主要触发处 |
|---|---|
| `MarqoError` | `validation.py` 的字段校验、`index.py` 的 batch size、`utils.py` 的 URL 解析、`neural_search.py` 的多处参数检查 |
| `MarqoApiError` | `_httprequests.__validate`：`raise_for_status()` 抛 `HTTPError` 时转换 |
| `MarqoCommunicationError` | `_httprequests.send_request`：`requests.ConnectionError` 时转换 |
| `MarqoTimeoutError` | `_httprequests.send_request`：`requests.Timeout` 时转换 |
| `MarqoNonNeuralIndexError` | `backend.get_index_info`：mapping 缺 `_meta` / `model` / `neural_settings` 时抛 |

### `message` 的两种类型

基类的注解写的是 `message: str`，但 `MarqoApiError` 在响应体非空时把 `message` 设成 `json.loads` 后的整个字典。这意味着同一个字段名在不同子类里类型不同：简单子类与空响应体的 API 错误里是字符串，非空响应体的 API 错误里是 dict。调用方若写 `e.message.startswith(...)` 会在 JSON 分支上抛 `AttributeError`。想稳定读文本应该用 `str(e)`，想读结构化内容则先 `isinstance(e, MarqoApiError)` 再判断 `isinstance(e.message, dict)`。基类注解给出的"字符串"契约实际上被子类打破了。

### `type` 字段的三种"无"

`MarqoApiError.type` 的取值可以分成三档：响应体含 `error.root_cause[0].type` 时是具体字符串；响应体非空但缺这个嵌套结构时是 `''`；响应体为空时是 `None`。三种情况在日志里看起来都是"没有错误类型"，但用 `is None` 判断只能识别出其中一种。这一处不一致是"响应体形状决定异常字段"最直接的证据：异常类并不定义错误类型枚举，它只是把服务端响应的一个可选字段抄了过来。对 agent 来说，写 `if e.type:` 比 `if e.type is not None:` 更安全。

### 异常链里的 `__cause__`

三个由 `_httprequests` 转换出来的异常都用了 `raise ... from err`，因此 `e.__cause__` 指向原始 `requests` 异常。这条链不写进 `__str__`，也不出现在 `message` 里，只有显式访问 `e.__cause__` 才能看到。它给了调用方一个"回到网络层"的入口：想区分同样是 `MarqoCommunicationError` 的 DNS 失败与 TLS 证书失败，只能去看 `__cause__` 的具体类型与文本。异常体系的这段"下层信息"没有对应的字段抽象，排障时需要自己拆。

<figure class="wiki-viz" data-viz="marqo-error-trigger-matrix" data-kind="matrix-grid" data-title="五种错误类与触发位置的对应矩阵"></figure>

## 怎么实现的

### 第一步：基类构造与字符串化

`MarqoError.__init__` 只有两行：`self.message = message` 与 `super().__init__(self.message)`。把 message 同时放在自定义字段和 `Exception.args[0]` 里，是为了让调用方既能 `e.message` 又能 `str(e)` 拿到内容。`__str__` 加了 `MarqoError. Error message: ` 前缀，所以 `str(e)` 与 `e.args[0]` 并不相同——前者带前缀，后者是裸消息。

### 第二步：`MarqoApiError` 构造器的初始化顺序

先看 `request.status_code` 存进 `status_code`，再把 `code` / `link` / `type` 三个都设成 `None`。这个顺序保证即使后面 `json.loads` 抛异常，对象也已经部分初始化——不过对象会在构造器里直接抛出，不会被返回。判断 `if request.text:` 用的是字符串真值，空响应体 `''` 走 else 分支。

### 第三步：JSON 分支里的字段抽取

`json.loads(request.text)` 后，把整个字典写进 `self.message`。`code = json_data.get('status')` 取顶层 `status` 字段（HTTP 状态码的数值，如 400），不是 `error.code`。`link = ''` 是硬编码——源码里没有任何从响应体取文档链接的逻辑，这个字段实质上永远是空的。`type` 的抽取写成了一个跨行的条件 `if 'error' in json_data and 'root_cause' in json_data["error"] and len(...)>0`，三个条件缺一不可：有 `error`、有 `root_cause`、列表非空。任一不满足，`type` 保持 `''`。

### 第四步：非 JSON 分支只用原始错误串

`else: self.message = error` 把传进来的字符串直接当消息。在 `_httprequests.__validate` 的调用点，这个字符串来自 `str(err)`，即 `requests` 的 `HTTPError` 文本，形如 `400 Client Error: Bad Request for url: ...`。此时 `code` / `link` / `type` 都是 `None`——注意是 `None` 不是 `''`，因为初始化发生在 if/else 之前。调用方若在这条分支上读 `e.type`，得到的是 `None`；在 JSON 分支但无 root_cause 时得到 `''`。两种"没有类型"的表示并存，这是字段不一致的又一处。

### 第五步：`__str__` 的不可达完整分支

`if self.code and self.link` 要求 `link` 为真，但 `link` 的取值只有 `None`（空响应体）和 `''`（JSON 响应体）两种，都是假值。所以这个分支永远不会进，实际总是返回简化描述。那段包含 `Error code` / `Error documentation` / `Error type` 的完整格式是一段死代码——读源码时不能因为它写得完整就以为调用方能看到这些字段拼接的结果。

### 第六步：三个简单子类的字符串前缀

`MarqoNonNeuralIndexError` 与 `MarqoCommunicationError` 的 `__str__` 逐字相同，都是 `f'MarqoCommunicationError, {self.message}'`。前者在类名上是"非神经索引"，字符串里却自称"通信错误"，这是复制粘贴时没改前缀留下的。`MarqoTimeoutError` 的前缀与类名一致。这些前缀只影响日志文本，不影响异常匹配——排障时若靠 `str(e)` 的字符前缀判断类型，`MarqoNonNeuralIndexError` 会被误判成通信错误。

### 第七步：HTTP 层怎样构造这三类异常

`_httprequests.send_request` 的两个 except 分支分别 `raise MarqoTimeoutError(str(err)) from err` 与 `raise MarqoCommunicationError(str(err)) from err`，只传消息。`__validate` 的 except 分支 `raise MarqoApiError(str(err), request) from err`，传消息与原响应——这正是 `MarqoApiError.__init__` 能解析响应体的前提。三条路径都用 `from err` 保留原始 `requests` 异常，调用方可以通过 `e.__cause__` 拿到底层异常。

### 第八步：非神经索引异常怎样触发

`backend.get_index_info` 在 GET `{index}/_mapping` 后做三次检查：响应里有没有 `_meta`、有没有 `model`、有没有 `neural_settings`。任一缺失就 `raise errors.MarqoNonNeuralIndexError(...)`。`index_meta_cache.populate_cache` 会在预热时捕获这个异常并 `pass` 掉，把非神经索引静默跳过。所以这个异常通常在缓存预热阶段被内部消化，只有在直接调 `get_index_info` 时才会冒到调用方。

### 第九步：通用 `MarqoError` 的散点触发

`MarqoError` 被直接抛出的位置很多：`validation.py` 的字段名校验（必须为 str、非空、不以保留前缀开头）、`index.py` 的 batch size 小于一、`utils.py` 的 URL 解析失败、`neural_search.py` 的文档 ID 类型错误与结果数越界等。这些抛出点共用一个基类，没有更细的子类，所以调用方只能靠 `message` 文本区分——这是"错误层级扁平"的直接后果。

## 一次操作里数据怎么变

拿一次服务端返回 400 的 bulk 写入走完整条链，看异常对象怎么成形。

| 步 | 对象 | 内容 |
|---|---|---|
| 0 | `Response` | `status_code=400`，`text='{"error":{"root_cause":[{"type":"mapper_parsing_exception"}]},"status":400}'` |
| 1 | `HTTPError` | `str(err)='400 Client Error: Bad Request for url: ...'` |
| 2 | `MarqoApiError.__init__` | `status_code=400`；`code`/`link`/`type` 先置 `None` |
| 3 | JSON 分支 | `message` = 解析后的 dict；`code=400`；`link=''`；`type='mapper_parsing_exception'` |
| 4 | `str(e)` | 走简化分支：`MarqoApiError. {'error': ...}`（dict 的字符串） |
| 5 | 调用方 | `isinstance(e, MarqoApiError)` 为真；`e.status_code=400`、`e.type='mapper_parsing_exception'` |

如果把第 0 步的响应体换成空串，第 3 步走 else：`message` 变成第 1 步那段英文，`code`/`link`/`type` 保持 `None`。如果响应体是有 `error` 但没有 `root_cause` 的 JSON，`type` 是 `''` 而不是 `None`。三种"无类型"的表现（`None`、空串、有具体值）并存，调用方判断时应写成 `if e.type:` 而不是 `if e.type is None:`。

再走一次"连不上集群"的路径：`requests.post` 抛 `ConnectionError`，`send_request` 转成 `MarqoCommunicationError(str(err))`。这个对象只有 `message`，没有 `status_code` 也没有 `type`。`isinstance(e, MarqoError)` 为真，`isinstance(e, MarqoApiError)` 为假——所以"先判基类再读子类字段"的顺序会出错，必须反过来：先判最具体的 `MarqoApiError`，再退化到基类。

把 `MarqoNonNeuralIndexError` 的生命周期再单独走一遍，能看到异常被内部消化的完整路径。`Client.__init__` 调 `index_meta_cache.populate_cache` 预热时，先 GET `_aliases` 拿索引名集合，再对每个名字调 `backend.get_index_info`。若其中有个索引叫 `sys`、mapping 里缺 `_meta.model`，`get_index_info` 抛 `MarqoNonNeuralIndexError`，`populate_cache` 用 `except errors.MarqoNonNeuralIndexError as e: pass` 直接跳过，缓存里只留下合法的神经索引。用户从构造期看不到任何异常，只是缓存少了一项。后果在后面的检索里显现：搜这个索引时 `_vector_text_search` 拿不到 `IndexInfo`，走的是另一条"非神经索引"判断；若调用方直接调 `get_index_info`，才会第一次见到这个异常——而它的字符串前缀还写着 `MarqoCommunicationError`，容易被误读成网络问题。

最后把"按类型分派"的排障顺序固定下来：第一层 `except MarqoApiError` 处理服务端明确拒绝，`e.status_code` 与 `e.type` 可用；第二层 `except (MarqoTimeoutError, MarqoCommunicationError)` 处理网络层失败，只有 `message` 与 `__cause__`；第三层 `except MarqoNonNeuralIndexError` 处理索引元数据不合规范；第四层 `except MarqoError` 兜住字段校验与参数错误；第五层 `except (json.JSONDecodeError, ValueError)` 单独处理那些穿透基类的非 Marqo 异常。这个顺序从最具体到最宽泛，正好补上"except MarqoError 看似完整其实有缺口"的漏洞。

把这五层放到一次真实的多索引检索里看，价值会更清楚：假设集群里同时有神经索引 `a` 和普通索引 `sys`，一次跨索引搜索可能在缓存预热阶段就遇到 `sys` 的 `MarqoNonNeuralIndexError`，被 `populate_cache` 默默跳过；真正发往 `a` 的查询若碰上服务端的映射冲突，`__validate` 抛 `MarqoApiError`，`type` 字段告诉调用方是 `mapper_parsing_exception` 还是别的类型；若查询卡在超时，`MarqoTimeoutError` 只留一条消息，调用方只能靠 `__cause__` 判断是读超时还是连接超时。三种失败发生在同一次用户调用的不同阶段，呈现为三种不同形状的异常对象——这正是分层设计的意义：把"哪里断了"编码进类型，让排障不必逐行读栈。

## 关键取舍

### 取舍一：子类只换字符串，不扩字段

三个简单子类没有新字段，只有 `__str__` 不同。好处是异常对象很轻，构造就是 `super().__init__(message)`；代价是类型信息只体现在类名上，`str(e)` 的前缀还写错了一个。调用方若只记录字符串日志，会丢失"这是非神经索引错误"这个关键分类。

### 取舍二：从响应体抽字段，而不是统一错误码

`MarqoApiError` 直接把 OpenSearch 风格响应里的 `status` 与 `root_cause[0].type` 抄进字段，好处是保留了服务端的原始错误类型；代价是字段有无完全取决于响应体形状，同一类 HTTP 错误可能因服务端实现不同而带或不带 `type`。`link` 字段更是永远为空，没有提供文档指引能力。

### 取舍三：`message` 在 JSON 分支里是 dict

基类契约里 `message` 是字符串，但 `MarqoApiError` 的 JSON 分支把它设成整个字典。好处是调用方能读完整错误响应；代价是 `str(e)` 里拼进去的是 dict 的字符串表示，且 `MarqoError.__str__` 的 `f'...{self.message}'` 假设是字符串——虽然 Python 能格式化 dict，但类型契约已经悄悄破坏了。

### 取舍四：错误翻译覆盖三类，不覆盖解析失败

`send_request` 与 `__validate` 只把 `Timeout` / `ConnectionError` / `HTTPError` 转成 marqo 异常。`json.JSONDecodeError`、`ValueError` 等原样冒出。好处是编程错误不被包装成"服务端错误"——传错 HTTP callable 时程序员看到的是 `ValueError` 而不是某个"Marqo 通信错误"，定位更快；代价是 `except MarqoError` 这个看似完整的兜底实际上有漏网之鱼，尤其在网关返回 HTML 错误页这种运维常见场景下，异常会以完全陌生的类型冒出来。选择"只翻译已知的三类"本质上是把"未知错误"留在明处，而不是硬塞进统一类型里，但调用方必须知道自己面对的兜底并不完整。

## 边界与常见误解

**误解一：以为 `except MarqoError` 能兜住所有失败。** 只能兜住这五个类。`json.JSONDecodeError`（200 但正文非 JSON）、`ValueError`（HTTP 方法不在白名单）等都不是 `MarqoError`，会穿透。

**误解二：以为 `MarqoApiError.__str__` 会输出错误码和文档链接。** 那行完整格式要求 `code` 与 `link` 都为真，但 `link` 只有 `None` 和 `''` 两种取值，都是假值。实际总是走简化分支。

**误解三：以为 `link` 字段来自响应体。** 不是。构造器里硬编码 `link = ''`，没有任何从响应读取文档链接的逻辑。`code` 倒是来自顶层的 `status` 字段。

**误解四：以为 `type` 字段一定有值。** 只有响应体含 `error.root_cause` 且列表非空时才抽取第一项的 `type`；否则是 `''`（JSON 分支）或 `None`（空响应体分支）。判断时应写 `if e.type:`。

**误解五：以为 `MarqoNonNeuralIndexError` 的字符串前缀是自己的类名。** 不是。它的 `__str__` 写的是 `MarqoCommunicationError, {message}`，与 `MarqoCommunicationError` 的前缀逐字相同。排障要靠 `type(e).__name__`，不能靠日志文本前缀。

**误解六：以为 `MarqoApiError.message` 是字符串。** 响应体非空时它是 `json.loads` 后的整个字典；只有空响应体时才是传进来的错误字符串。

**误解七：以为 `MarqoNonNeuralIndexError` 会冒到调用方。** 在缓存预热路径上它被 `populate_cache` 捕获并 `pass` 掉，非神经索引被静默跳过；只有直接调 `backend.get_index_info` 时才会看到它。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/marqo/errors.py` | `MarqoError` | 基类，只存 `message`；`__str__` 带固定前缀 |
| `src/marqo/errors.py` | `MarqoApiError` | 从响应体抽 `status_code` / `code` / `type` / `link` |
| `src/marqo/errors.py` | `MarqoNonNeuralIndexError` | 只改 `__str__`，前缀误写成通信错误 |
| `src/marqo/errors.py` | `MarqoCommunicationError` | 连接失败时抛出；只有 `message` |
| `src/marqo/errors.py` | `MarqoTimeoutError` | 超时时抛出；只有 `message` |
| `src/marqo/_httprequests.py` | `__validate` | HTTPError → MarqoApiError，传原响应 |
| `src/marqo/neural_search/backend.py` | `get_index_info` | mapping 校验失败抛 `MarqoNonNeuralIndexError` |
| `src/marqo/neural_search/index_meta_cache.py` | `populate_cache` | 捕获并跳过非神经索引异常 |
| `src/marqo/neural_search/neural_search.py` | `validate_doc` | 文档校验失败抛通用 `MarqoError` |
| `src/marqo/utils.py` | `construct_authorized_url` | URL 解析失败抛通用 `MarqoError` |

## 参考

- [marqo 官方仓库](https://github.com/marqo-ai/marqo)：`errors.py` 五个异常类的源码出处，本页所有符号的出处。
- [Python 异常层次文档](https://docs.python.org/3/library/exceptions.html)：`Exception` 基类、`raise ... from err` 与 `__cause__` 的语义，对应五个类的继承与异常链。
- [OpenSearch 错误响应格式](https://opensearch.org/docs/latest/api-reference/index-apis/get-index/)：`error.root_cause[0].type` 与顶层 `status` 字段的结构，解释 `MarqoApiError` 为什么按这个形状抽字段。

## 与主核 / AI 的关系

主核把错误码、消息与上下文分开存放，调用方能稳定按码分支；marqo 的异常层级扁平，字段有无取决于响应体形状。对照这一页，五条工程启示：

1. **兜底基类要有稳定的机器可读字段。** `MarqoError` 只有 `message`，子类字段形状不一，调用方 `except MarqoError` 之后还得 `isinstance` 一层。给 agent 写错误体系时，应让基类就带一个稳定错误码，避免"按字符串或按子类字段猜错误类型"。
2. **不要让字符串前缀承载类型信息。** `MarqoNonNeuralIndexError` 的前缀误写成别的类名，靠文本排障会直接误判。日志里应输出 `type(e).__name__` 这种稳定标识，而不是手工拼前缀。
3. **字段的"无"要统一表示。** `type` 在三种情况下分别是具体值、空串、`None`，调用方得写 `if e.type:` 才安全。错误字段的空值应统一成一种，否则每多一个调用点就多一处判断分歧。
4. **死代码要清理或标注。** `MarqoApiError.__str__` 的完整分支因 `link` 永远为空而不可达。给 agent 读代码时，逐条检查"分支条件是否被字段取值满足"，能挡住这类"看着完整其实走不到"的误判。
5. **解析失败也要纳入错误分层。** 200 但正文非 JSON 时 `JSONDecodeError` 穿透兜底，破坏了"统一错误类型"的承诺。客户端应把响应解析失败也转成自己的异常，否则 agent 的 `except` 兜底永远有缺口。
