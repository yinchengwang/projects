---
project: lmdeploy
feature: response-parser
title: 响应解析器
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/serve/parsers/response_parser.py
    symbols: [ResponseParser, BaseResponseParser]
  - path: lmdeploy/serve/parsers/response_parser.py
    symbols: [validate_parser_names, normalize_chat_request]
---

# 响应解析器

## 一句话职责

把模型输出的「一串 token」变成协议要求的结构：普通文本、推理内容、工具调用——并且在流式输出中边收边切。

## 机制是什么

**模型输出的是纯文本流，协议要的是结构化对象。** 中间的转换有三类内容：

- **普通文本**：模型的回答本身；
- **推理内容**（reasoning / thinking）：**模型在给出答案前的思考过程**——**DeepSeek-R1、QwQ、GLM 这类模型会先输出一大段思考**；
- **工具调用**：模型要调用的工具名与参数。

**这三类内容在输出流里是交错的**，而且**它们用不同的标记分隔**——**不同的模型家族用不同的标记**。

**所以解析器要解决两个问题**：

- **「哪一段是推理、哪一段是正文、哪一段是工具调用」**——**这是「按标记切分」**；
- **「流式输出时，标记可能横跨两个 chunk」**——**这是「增量解析」**。

**第二个问题是真正的难点。** **流式返回的 chunk 是任意切分的**，**一个标记可能被切成「`<thi`」与 `nk>` 两半**。**解析器必须能跨 chunk 保持状态**。

**第三个问题是「推理内容要不要给用户看」。** **有些模型支持开关**（`enable_thinking`），**有些客户端要看到、有些不要**。

## 怎么实现的

**`ResponseParserManager = Registry('response_parser', locations=['lmdeploy.serve.parsers.response_parser'])`** 是整个机制的核心。

**这是一个「基于注册表的插件机制」**：**解析器实现类只要在这个模块里，名字就能被 `Registry` 自动发现**。**「不修改中央列表就能扩展」——这比手写 if-else 分派好得多**。

**注意 `locations` 参数**：**它指定「去哪个模块扫描」**。**这与 sglang 的 `parser_names.py`（手写列表 + 单元测试守着）是两种不同的做法**——**注册表是「自动发现」，手写列表是「显式声明」**。

**`validate_parser_names` 的 docstring 点出了它的时机**：

```python
def validate_parser_names(
    reasoning_parser_name: str | None = None,
    tool_parser_name: str | None = None,
    *,
    warn_legacy: bool = True,
) -> tuple[str | None, str | None]:
    """Validate parser registry names **before expensive engine startup**."""
```

**「在昂贵的引擎启动之前校验」**——**这是一个很好的设计**。**如果解析器名字写错了，等到引擎加载完（可能要几十秒甚至几分钟）才报错，用户体验极差**。**「启动前把能静态查的错误都查掉」是所有昂贵系统启动流程的纪律**。

**校验的内容有三块**：

```python
if reasoning_parser_name in LEGACY_REASONING_PARSER_NAMES:
    if warn_legacy:
        logger.warning(f'The reasoning parser {reasoning_parser_name} is deprecated, '
                       'please use the default reasoning parser instead.')
    reasoning_parser_name = 'default'

if reasoning_parser_name is not None and reasoning_parser_name not in ReasoningParserManager.module_dict:
    raise ValueError(f'The reasoning parser {reasoning_parser_name} is not in the parser list: '
                     f'{ReasoningParserManager.module_dict.keys()}')
```

- **「旧名字不报错，而是警告并替换成 default」**——**向后兼容的标准做法**。**`warn_legacy` 参数让调用方能关掉这个警告**（比如测试时）；
- **「名字不在注册表里就抛 `ValueError`」**，**并且错误信息里带上「可用的名字列表」**——**这让用户能立刻知道该用什么**。

**`_resolve_token_id_terminals` 是本组最精细的函数**，它决定「哪些 token 是「终止符」」：

```python
def _resolve_token_id_terminals(
    tokenizer, reasoning_parser_cls, tool_parser_cls,
) -> tuple[str, ...]:
    """Merge declarations and preserve the existing GLM/default entry point."""
```

**「合并声明」**——**推理解析器与工具解析器各自声明自己的终止符，合并起来**。

**几个精心处理的分支**：

```python
if tokenizer is None:
    return ()

reasoning_terminals = getattr(reasoning_parser_cls, 'token_id_terminals', ())

# Preserve legacy mixed configurations unless reasoning explicitly opts in.
if (tool_parser_cls is Glm47ToolParser and reasoning_parser_cls not in (None, ReasoningParser)
        and not reasoning_terminals):
    return ()

terminals = reasoning_terminals + getattr(tool_parser_cls, 'token_id_terminals', ())
```

**「除非推理解析器显式选择加入，否则保持遗留的混合配置」**——**这是「为兼容旧行为而保留特例」**。

**然后是 GLM 的识别逻辑**：

```python
if reasoning_parser_cls is ReasoningParser and tool_parser_cls in (None, Glm47ToolParser):
    reasoning_tags = (reasoning_parser_cls.get_reasoning_open_tag(),
                      reasoning_parser_cls.get_reasoning_close_tag())
    is_glm = tool_parser_cls is Glm47ToolParser
    if not is_glm:
        get_added_vocab = getattr(tokenizer, 'get_added_vocab', None)
        added = get_added_vocab() if get_added_vocab is not None else {}
        # Identify the protocol before validating required tags, so a
        # missing control token cannot silently disable the fix.
        glm_markers = {'[gMASK]', '<sop>', '<|observation|>'}
        glm_tags = reasoning_tags + Glm47ToolParser.token_id_terminals
        is_glm = glm_markers.issubset(added) or set(glm_tags).issubset(added)
    if is_glm:
        terminals = reasoning_tags + terminals
```

**「用 tokenizer 的 added_vocab 来识别模型是不是 GLM」**——**检查 `[gMASK]` / `<sop>` / `<|observation|>` 这些特征控制 token 是否存在**。**这是「通过词表特征识别模型家族」的实用手法**。

**注释特别值得注意**：

> Identify the protocol before validating required tags, **so a missing control token cannot silently disable the fix**.

**「先识别协议，再校验必需的标签，这样『缺少控制 token』不会悄悄让这个修复失效」**——**这是一个「防止修复被静默禁用」的设计**。**如果先校验标签、发现缺了就跳过，那么「缺标签」这个现象会掩盖「协议不匹配」这个真实原因**。

**「`tuple(dict.fromkeys(terminals))` 做去重且保序」**——**`dict.fromkeys` 保序（Python 3.7+），`tuple` 包一层变成不可变**。**「有序去重」是终止符集合的正确语义**（**顺序可能影响匹配的优先级**）。

**`_parse_tool_call_arguments_dict` 是「工具参数解析」**：

```python
def _parse_tool_call_arguments_dict(arguments: Any) -> dict[str, Any] | None:
    """Return dict-like tool arguments for request message normalization.

    Raises ValueError if arguments is a string but contains invalid JSON. Returns None if arguments is not a string or
    JSON parses to non-dict.
    """
    if not isinstance(arguments, str):
        return None
    try:
        parsed_arguments = json.loads(arguments)
    except json.JSONDecodeError as e:
        raise ValueError(
            f'Tool call arguments contain invalid JSON at position {e.pos} '
            f'(line {e.lineno}, column {e.colno})'
        ) from e
    ...
    if isinstance(parsed_arguments, dict):
        return parsed_arguments
    return None
```

**三个返回约定的区分很讲究**：

- **不是字符串 → `None`**（**「不是我的活」**）；
- **是字符串但 JSON 非法 → 抛 `ValueError`**（**「是��的活但做错了，要报错」**）；
- **JSON 合法但不是字典 → `None`**（**「是字符串但不是我要的形状」**）。

**错误信息里带了 `e.pos` / `e.lineno` / `e.colno`**——**「JSON 解析错误要给出精确位置」**。**这对用户排查工具调用参数错误极其有用**。

**「返回 None vs 抛异常」的区分**——**这与 [f01](f01-api-server.md) 里 `find_session` 返回 None 是同一个原则**：「不是我的活」用 None，「做错了」用异常。

## 关键取舍

**源码事实：** `ResponseParserManager = Registry('response_parser', locations=['lmdeploy.serve.parsers.response_parser'])`。

**源码事实：** `validate_parser_names` 的 docstring 写「Validate parser registry names before expensive engine startup.」；旧名走 `logger.warning` 并替换为 `'default'`（`warn_legacy` 可关警告）；名字不在 `module_dict` 则抛 `ValueError` 并附可用名字列表。

**源码事实：** `_resolve_token_id_terminals` 在 `tokenizer is None` 时返回空；`reasoning_terminals` 与 `tool_parser_cls` 的 `token_id_terminals` 合并；GLM 特例在 `reasoning_parser_cls is ReasoningParser and tool_parser_cls in (None, Glm47ToolParser)` 时通过 added_vocab 里的 `[gMASK]` / `<sop>` / `<|observation|>` 识别；注释写「Identify the protocol before validating required tags, so a missing control token cannot silently disable the fix.」；最终 `tuple(dict.fromkeys(terminals))` 有序去重。

**源码事实：** `_parse_tool_call_arguments_dict` 对非字符串返回 None，对非法 JSON 抛 `ValueError`（错误信息含 `e.pos` / `e.lineno` / `e.colno`），对合法但非 dict 的 JSON 返回 None。

**架构推论：** 「注册表 vs 手写列表」是**「自动发现 vs 显式声明」的取舍**。**注册表的优点是「加了文件就能用」，缺点是「拼错了文件里的类名要到运行时才发现」**；**手写列表（sglang 的做法）的优点是「拼错了在单测里就发现」，缺点是「加解析器要改两个地方」**。**lmdeploy 用注册表 + 启动前校验的组合，取了两者的好处**。

**架构推论：** 「在昂贵的引擎启动之前校验」是**「把能静态查的错误提前到最便宜的时刻」**这条普遍原则的具体化。**错误发现得越早、发现时的成本越低**——**这与「fail fast」是同一条原则**，但这里更进一步：**不只是早失败，而是要在「还没做重活之前」失败**。

**架构推论：** 「通过词表特征识别模型家族」是**「用数据而非配置来判断」的实用手法**。**模型可以换、配置可以写错，但 added_vocab 里的控制 token 是模型训练时就定下的**。**代价是「若模型换掉了控制 token，识别会失效」**——**所以注释特别强调「先识别协议再校验标签」，避免失效被静默掩盖**。

**架构推论：** 「返回 None vs 抛异常」的三分（不是我的活 / 做错了 / 形状不对）是**「错误分类的精确化」**。**把「形状不对」也归为异常会误伤；归为 None 会掩盖真问题**。**「形状不对」这一档确实难归类——lmdeploy 选择归为 None，代价是「调用方无法区分『没参数』与『参数形状错』」**。

**架构推论：** 「JSON 错误带精确位置」是**「错误信息要能直接指导修复」**。**「Invalid JSON」 useless，「Invalid JSON at position 42」直接可用**。**这是所有面向用户的数据校验都该做的**。

对 agent 工程最直接的价值有五条。其一，**「启动前校验」**：agent 的模型加载很贵，**解析器名、工具名这类配置要在加载前就查**。其二，**「注册表 + 启动前校验的组合」**：agent 的解析器插件既要能自动发现，又要有静态校验。其三，**「用词表特征识别模型」**：agent 若要自动适配不同模型的标记体系，**这是可靠依据**。其四，**「先识别协议再校验标签」**：agent 的修复逻辑不能被「前置条件不满足」悄悄禁用。其五，**「错误信息要给精确位置」**：agent 的工具参数错误必须指出位置才能被修好。


## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/serve/parsers/response_parser.py` | `ResponseParser` | 响应解析器接口 |
| `lmdeploy/serve/parsers/response_parser.py` | `BaseResponseParser` | 解析器基类 |
| `lmdeploy/serve/parsers/response_parser.py` | `ResponseParserManager` | 解析器注册表 |
| `lmdeploy/serve/parsers/response_parser.py` | `validate_parser_names` | 启动前校验解析器名字 |
| `lmdeploy/serve/parsers/response_parser.py` | `normalize_chat_request` | 请求消息归一化 |
| `lmdeploy/serve/parsers/response_parser.py` | `_resolve_token_id_terminals` | 合并并识别终止符（含 GLM 判定） |
| `lmdeploy/serve/parsers/response_parser.py` | `_parse_tool_call_arguments_dict` | 工具参数 JSON 解析与错误定位 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/serve/parsers/response_parser.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/serve/parsers/response_parser.py)
- [lmdeploy 文档：OpenAI 兼容接口](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [OpenAI Chat Completions API 文档](https://platform.openai.com/docs/api-reference/chat)

## 与主核 / AI 的关系

lmdeploy 的响应解析器与主核（多模态数据库内核）在「**同一段字节流要按规则切成不同语义的部分**」这个问题上同构，而这一层恰好是主核做得多、而推理引擎做得少的。

**「按标记切分语义」在主核里有非常直接的对应：PostgreSQL 的 SQL 解析与 `COPY` 协议。** **PG 的 lexer 把字节流切成 token，再按语法切成语句**；**`COPY FROM` 的文本格式解析器要按分隔符（制表符）切列、按行结束符切行**——**这就是「一段流切出不同语义部分」的经典形态**。

**而 lmdeploy 的切分难点比数据库更棘手，原因在「切分点由模型生成」。** **PG 的切分点是确定的**——**制表符就是制表符，解析器不需要猜**；**而模型输出的标记是「模型自己生成的」，模型可能写错、可能漏写、可能写一半**。

**这导致一个本质差别：数据库的解析是「确定性函数」，推理的解析是「带容错的启发式」。** **PG 遇到非法输入会报错并回退到「把整行当一列」的宽松模式**；**推理的解析器遇到不符合预期的输出，只能尽力切，切不出就当普通文本**。**「解析失败时的降级策略」是推理解析器必须有的能力，而数据库可以更严格**。

**「先识别协议再校验标签，防止修复被静默禁用」在主核里对应「扩展的可用性检查要先于能力检查」。** **PG 的扩展机制要先检查「这个扩展在当前平台可用吗」，再检查「它的版本兼容吗」**——**顺序反了会导致「用错误的理由拒绝一个其实可用的扩展」**。**lmdeploy 的注释点出的正是这个错误模式的推理版**。

**「通过词表特征识别模型家族」在主核里有精确对应：`pg_config` 的能力探测。** **PG 的 `pg_config` 报告编译时的能力**（有没有 JIT、能不能用 SSL、有没有特定扩展），**运行时据此决定走哪条路径**。**lmdeploy 用 added_vocab 的控制 token 判断是不是 GLM，是同一类探测**。

**但两者的探测可靠性不同。** **PG 的能力探测读的是编译期常量，**「装了这个二进制就有这个能力」**是确定的**；**lmdeploy 探测的是模型文件里的词表，**「这个模型恰好带这些 token」**是一个经验规律**。**「探测依据的性质决定了结论的强度」**。

**「用注册表做插件发现」在主核里有更成熟的对应：PostgreSQL 的访问方法（AM）与扩展机制。** **PG 的索引类型通过 `amhandler` 注册，扩展通过 `pg_available_extensions` 视图暴露**——**新增一个索引类型不需要改核心代码**。**lmdeploy 的 `Registry` 是同一形态的轻量版**。

**「启动前校验」在主核里对应「postmaster 启动时的配置校验」。** **PG 有一整套 `check_XXX_config()` 在启动早期跑**，**把配置错误在「还没打开数据目录、还没起后端」时就报出来**。**「配置校验要早于重活」这条纪律，两边完全一致**。

**而有一处推理引擎领先于数据库：「流式增量解析」。** **PG 的 SQL 解析是「拿到完整语句再解析」，不需要处理「标记被切在两个 chunk 里」的问题**；**而 LLM 的流式输出天然就是任意切分的**。**「跨 chunk 保持解析状态」是推理独有的需求**——**它把「解析」变成了一个「有状态的流式状态机」**。

对 agent 工程最直接的价值有五条。其一，**「启动前校验」**：agent 的模型加载很贵，解析器名、工具名这类配置要在加载前就查。其二，**「注册表 + 启动前校验的组合」**：agent 的解析器插件既要能自动发现，又要有静态校验。其三，**「用词表特征识别模型」**：agent 若要自动适配不同模型的标记体系，这是可靠依据。其四，**「先识别协议再校验标签」**：agent 的修复逻辑不能被「前置条件不满足」悄悄禁用。其五，**「错误信息要给精确位置」**：agent 的工具参数错误必须指出位置才能被修好。
