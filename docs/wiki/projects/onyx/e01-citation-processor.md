---
project: onyx
feature: citation-processor
title: 流式引用改写
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/chat/citation_processor.py
    symbols: [DynamicCitationProcessor, CodeFenceTracker, cited_documents, citation_pattern, update_citation_mapping, process_token, _process_segment]
---
## 一句话职责

在 LLM 的流式 token 里识别 [1] / [1,2] / 【1】 这类引用标记，按三种模式把它们改写成超链接、保留原样或直接删除，且跳过代码块里的方括号。

## 机制是什么

`backend/onyx/chat/citation_processor.py` 有 777 行，模块开头那段 docstring 把能力列得很全：

```
- Accept citation number to SearchDoc mappings dynamically
- Process token streams from LLMs to extract citations
- Handle citations in three modes: REMOVE, KEEP_MARKERS, or HYPERLINK
- Emit CitationInfo objects for detected citations (in HYPERLINK mode)
- Track all seen citations regardless of mode
- Maintain a list of cited documents in order of first citation
```

**第一个机制是「三种模式」**。类 docstring 对每种模式的用例写得很具体：

- **`HYPERLINK`（默认）**：把 `[1]` 换成 `[[1]](url)`，同时 `emit CitationInfo`，用例是 `Final reports shown to users with clickable links`；
- **`KEEP_MARKERS`**：保留 `[1]` 原样、不发 `CitationInfo`，但继续追踪 seen citations，用例是 `When citations need later processing (e.g., renumbering)`；
- **`REMOVE`**：删除标记、不发 `CitationInfo`，仍追踪，用例是 `Research agent intermediate reports`。

**「三种模式都追踪 seen citations」是关键**：`get_seen_citations()` 在任何模式下都返回 `{1: SearchDoc, ...}`。这让「中间报告用 REMOVE 不打扰用户、最终报告用 HYPERLINK 给链接」这类两段式流程仍能知道「哪几篇文档被引用过」，用于统计与重编号。

**第二个机制是「边流边判定，输出不依赖 token 切分」**。`_process_segment` 的 docstring 写：

```
Yield the held segment up to the first citation that later text can
still change; `final` means no more text comes. The output does not
depend on how the stream splits into tokens.
```

**「输出与 token 切分无关」是流式改写的圣杯**。LLM 可能把 `[1]` 切 `[` + `1` + `]` 三个 token，也可能 `[1` + `]`；还可能 `[1]` 后面再跟一个 `[` 变成 `[[1]]`。处理器用 `possible_citation_pattern` 识别「可能还没完」的片段并暂缓输出：

```python
# Matches potential incomplete citations: '[', '[[', '[1', '[[1', '[1,', '[1, ', etc.
# Also matches unicode bracket variants: 【, ［
self.possible_citation_pattern = re.compile(
    r"([\[【［]+(?:\d+(?:, ?\d+)*(?:, ?)?)?$)"
)
```

**这里还藏着一处特别值得记的性能修复**。源码注释有 9 行解释为什么正则要写成 `\d+(?:, ?\d+)*` 而不是 `(?:\d+,? ?)*`：

```
The latter nests an unbounded quantifier (`\d+`) inside another unbounded
quantifier (`(?:...)*`) with optional separators, which makes a solid run
of digits ambiguous to parse. When the match ultimately fails the trailing
`$` anchor, the engine backtracks through exponentially many ways of
splitting the digits (O(2^n)), pinning a CPU core.
```

**「嵌套量词 + 末尾 `$` 失配 → 指数回溯 → 占满一个 CPU 核」**——这是一个被真实线上事故打磨过的注释。修法是要求数字之间必须有逗号，让每种数字串只有一种解析方式，把复杂度压回线性。注释还强调 `This must mirror citation_pattern below`，两处正则必须同步。

**第三个机制是「跳过代码块」**。`CodeFenceTracker` 的 docstring 写：

```
Line-aware tracker of fenced code blocks in streamed markdown. Unlike
counting backticks, it ignores inline ``` in prose and respects fence char
and length (e.g. a ```` fence wrapping ``` lines). Simplified CommonMark:
handles blockquote and list containers, and closes a block when its
container ends.
```

**「数反引号是不够的」**——行内 ```、四反引号包三反引号、blockquote 与列表容器里的围栏，都会让简单的计数法误判。它用 `_transitions` 偏移量列表加 `bisect_right` 判断某个 offset 是否在代码块内：

```python
def in_code_block_at(self, offset: int) -> bool:
    if offset >= self._line_start and self._container_ended(self._partial_line):
        return False
    return bisect_right(self._transitions, offset) % 2 == 1
```

**奇偶切换表示「进/出代码块」**——简洁且 O(log n)。`may_open_at` 还处理「当前行还没结束，可能开块」的悬而未决状态。

**第四个机制是「CitationInfo 先于文本发出」**。`_process_segment` 里的注释：

```python
# Yield CitationInfo objects BEFORE the citation text
# This allows the frontend to receive citation metadata before the token
# that contains [[n]](link), enabling immediate rendering
```

**这是流式协议设计的一处细节**：元数据包必须在包含链接的 token 之前到达，前端才能「立刻渲染」而不是等下一个 token 补信息。

## 怎么实现的

**`update_citation_mapping` 默认不覆盖重复键**：

```python
if update_duplicate_keys:
    self.citation_to_doc.update(citation_mapping)
else:
    duplicate_keys = set(citation_mapping.keys()) & set(self.citation_to_doc.keys())
    non_duplicate_mapping = {
        k: v for k, v in citation_mapping.items() if k not in duplicate_keys
    }
    self.citation_to_doc.update(non_duplicate_mapping)
```

docstring 解释了原因：`the OpenURL may have the same citation number as a Web Search result - in those cases, we keep the web search citation and snippet etc.`。**「先到先得」在这里是安全策略**：网页搜索结果带摘要，后到的 OpenURL 若覆盖掉它，引用会变得没有上下文。

**`process_token(None)` 是流结束信号**：

```python
if token is None:
    self.code_fence_tracker.flush()
    yield from self._process_segment(final=True)
    return
```

`flush()` 会处理最后那半行并关闭未闭合的代码块——**「流结束时也要给 fence tracker 一个收尾」**，否则末尾的半行可能残留悬而未决状态。

**`process_token` 的 stop-stream 逻辑处理了「停止词跨 token」**：

```python
next_hold = self.hold + token
if self.stop_stream in next_hold:
    stop_pos = next_hold.find(self.stop_stream)
    text_before_stop = next_hold[:stop_pos]
    ...
elif next_hold == self.stop_stream[: len(next_hold)]:
    self.hold = next_hold
    return
else:
    token = next_hold
    self.hold = ""
```

**三种情况**：停止词已完整出现 → 处理它之前的文本；当前内容是停止词的前缀 → 继续 hold；否则 → 把 hold 拼回 token 正常处理。这与 `possible_citation_pattern` 是同一套「暂缓输出」模式，**一个针对停止词、一个针对引用标记**。

**`_process_segment` 里对「空格」的处理很细**：

```python
# A citation needs no added space after whitespace or right
# after another citation, in this token or an earlier one.
start = segment_offset + match_span[0]
has_leading_space = start == self.last_citation_end or (
    start > 0 and self.llm_out[start - 1].isspace()
)
```

**判断「引用前是否已有空格」不只看当前片段，还看 `self.llm_out` 全局历史**——因为空格可能是上个 token 发出来的。`last_citation_end` 记录上一处引用的结束位置，处理「两个引用紧挨着」的情况。

**`REMOVE` 模式专门处理「标点前留空格」**：

```python
# - "text [1] more" -> "text  more" (double space)
# - "text [1]." -> "text ." (space before punctuation)
if intermatch_str[-1].isspace() and remaining_text:
    first_char = remaining_text[0]
    if first_char.isspace() or first_char in ".,;:!?)]}":
        intermatch_str = intermatch_str.rstrip()
```

**删掉引用标记后，前后是否要缩空格要看下一个字符是不是标点**——这种细节正是「流式改写」难做对的地方，作者用三条注释把两种情况都列了出来。

**`recent_cited_documents` + `non_citation_count` 是「去重窗口」**：

```python
if self.non_citation_count > 5:
    self.recent_cited_documents.clear()
```

**隔了超过 5 个非引用字符就清空「最近引用过的文档」集合**——避免长文本里反复提到的同一文档被当成「连续重复引用」而压制。5 这个数字是经验值，没有常量名，但也写在明面上。

## 关键取舍

**源码事实：** `backend/onyx/chat/citation_processor.py`（777 行）定义 `class DynamicCitationProcessor`、`class CodeFenceTracker`、`class _OpenFence`、`cited_documents`、`_strip_quotes`、`_width`、`_indent`。`DynamicCitationProcessor.__init__` 默认 `citation_mode: CitationMode = CitationMode.HYPERLINK`、`stop_stream: str | None = STOP_STREAM_PAT`；类 docstring 列三种模式用例 `Final reports shown to users with clickable links` / `When citations need later processing (e.g., renumbering)` / `Research agent intermediate reports`，并写 `Always tracks seen citations regardless of mode`、`Handles unicode bracket variants (【】, ［］)`、`Skips citation processing inside code blocks`。`possible_citation_pattern` 的九行注释原文含 `backtracks through exponentially many ways of splitting the digits (O(2^n)), pinning a CPU core... This must mirror citation_pattern below`；`citation_pattern` 为 `r"([\[【［]{2}\d+[\]】］]{2})|([\[【［]\d+(?:, ?\d+)*[\]】］])"`。`CodeFenceTracker` docstring 原文 `Unlike counting backticks, it ignores inline ``` in prose and respects fence char and length`；`in_code_block_at` 用 `bisect_right(self._transitions, offset) % 2 == 1`。`_process_segment` docstring 原文 `The output does not depend on how the stream splits into tokens.`；HYPERLINK 模式注释 `Yield CitationInfo objects BEFORE the citation text`；REMOVE 模式注释列 `"text [1] more" -> "text  more"` 与 `"text [1]." -> "text ."`。`update_citation_mapping` 默认 `update_duplicate_keys=False`，docstring 原文 `we keep the web search citation and snippet etc.`。`process_token(None)` 先 `self.code_fence_tracker.flush()` 再 `_process_segment(final=True)`。

**架构推论：** 「输出与 token 切分无关」是流式改写的核心正确性要求。用 `possible_citation_pattern` 暂缓可能未完成的片段、用 `final=True` 收尾，把「网络/模型怎么切 token」这个不可控变量完全隔离在输出之外。**任何按单 token 做字符串替换的实现都会在 `[` + `1` + `]` 这种切分下出错。**

**架构推论：** 正则里的嵌套量词陷阱是**「看似无害的模式会变成 CPU 拒绝服务」**。9 行注释把「为什么这样写、不能怎样写、两处正则要同步」全部写进源码——这类注释的价值远高于抽象成工具函数，因为下一个人改正则时正需要看到它。

**架构推论：** `CodeFenceTracker` 用偏移量奇偶切换而不是「当前是否在块内」的布尔值，是**把历史状态压成可二分的结构**。这样能回答「任意历史 offset 处是否在代码块里」，而不只是「现在是否在」——`process_token` 的暂停判定需要这个能力。

**架构推论：** CitationInfo 先于文本发出，是**用协议顺序换前端简单性**。若反过来，前端就得缓存文本等元数据，复杂度会被推到每个客户端。

**架构推论：** `update_citation_mapping` 默认「先到先得」，是**用确定性解决「两个来源抢同一个引用号」**。谁先注册谁保留，调用方可以显式传 `update_duplicate_keys=True` 改变策略，但默认行为不会让「更丰富的网页搜索引用」被「贫瘠的 OpenURL 引用」覆盖。

**而有一处主核明显更强：「引用的有效性要能被验证」。** onyx 在 HYPERLINK 模式把 `[1]` 换成链接，但**不校验 `1` 是否真在 `citation_to_doc` 里、`SearchDoc` 的 URL 是否真的存在**——模型编造的 `[99]` 会原样漏出去。主核的外键约束会直接拒绝指向不存在行的引用。

对 agent 工程最直接的价值有五条。其一，**流式改写必须「输出与 token 切分无关」**：用暂缓窗口把不可控切分隔离掉。其二，**正则要警惕嵌套量词的指数回溯**：把「为什么这样写」留在代码旁。其三，**代码块识别要用行级状态机**：数反引号在 Markdown 里必然出错。其四，**元数据包先于文本包**：协议顺序决定前端复杂度。其五，**引用有效性要校验**：agent 输出引用时必须检查编号在映射里真实存在——这是 onyx 明确缺失、主核外键更强的一层。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/chat/citation_processor.py` | `DynamicCitationProcessor` | 流式引用改写主类（777 行），三种 CitationMode |
| `backend/onyx/chat/citation_processor.py` | `process_token` | token 入口：`None` 收尾、stop-stream、暂缓判定 |
| `backend/onyx/chat/citation_processor.py` | `_process_segment` | 找完整引用、按模式改写、先发 CitationInfo |
| `backend/onyx/chat/citation_processor.py` | `CodeFenceTracker` | 行级代码块跟踪，`bisect_right` 判 offset 状态 |
| `backend/onyx/chat/citation_processor.py` | `citation_pattern` / `possible_citation_pattern` | 完整引用与「可能未完」两套正则 |
| `backend/onyx/chat/citation_processor.py` | `update_citation_mapping` | 动态注册引用号到 SearchDoc，默认先到先得 |
| `backend/onyx/chat/citation_processor.py` | `cited_documents` | 从引用号映射中筛出已知文档 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：chat/citation_processor.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/chat/citation_processor.py)
- [CommonMark 规范：fenced code blocks](https://spec.commonmark.org/0.31.2/#fenced-code-blocks)
- [PostgreSQL 外键约束](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

`DynamicCitationProcessor` 与主核 `engine/db/` 在「**如何在流式/增量输入中识别并改写结构化标记**」上同构。

**引用映射与外键关系。** `citation_to_doc: dict[int, SearchDoc]` 是「引用号 → 文档」的内存映射，等价于 PG 的外键关系。差别是 PG 的 `REFERENCES` 会在插入时拒绝不存在的目标；onyx 的处理器只查映射，缺失引用号时未做硬校验——**模型编造的 `[99]` 会被原样处理**。

**`bisect_right` 状态切换与 MVCC 快照。** `CodeFenceTracker._transitions` 用偏移量奇偶表示「进/出代码块」，等价于 MVCC 用 `xmin`/`xmax` 判断某行在某时刻是否可见。两者都把「历史状态」压成可查询的结构——PG 用系统列，onyx 用偏移列表。

**CitationInfo 前置与 WAL 先行写。** 元数据包必须在文本包之前到达，等价于 WAL 先行写（write-ahead）：先把「发生了什么」记下来，再让数据可见。前端收到 CitationInfo 才能立即渲染，就像恢复进程先读 WAL 再重放数据页。

**三种模式与 `pg_settings.source` 的多来源配置。** HYPERLINK / KEEP_MARKERS / REMOVE 对应「最终展示 / 二次处理 / 中间报告」三种上下文，等价于 PG 同一参数可能来自配置文件、命令行或会话 SET。onyx 用显式 enum 区分，比字符串开关更可枚举。

**暂缓窗口与 buffer pool 的 pin。** `possible_citation_pattern` 命中的片段被暂缓在 `curr_segment` 里，等价于 buffer pool 把页 pin 住不让它被换出——**都是「暂时不释放，等信息完整再决定」**。

**对 agent 的启示。** 其一，流式改写要保证输出与 token 切分无关；其二，正则里的嵌套量词要警惕指数回溯；其三，代码块这类上下文识别必须用行级状态机而非简单计数；其四，元数据协议包先于数据包发出；其五，引用号必须校验是否真实存在于映射中——这是 onyx 相对主核外键约束的明确差距，agent 引用溯源尤其要补上这一层。
