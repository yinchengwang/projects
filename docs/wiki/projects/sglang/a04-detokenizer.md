---
project: sglang
feature: detokenizer
title: 增量 detokenize
page_type: feature
schema_version: 1
refs:
  - path: python/sglang/srt/managers/detokenizer_manager.py
    symbols: [DetokenizerManager]
  - path: python/sglang/srt/managers/incremental_detokenize.py
    symbols: [DetokenizeState, DetokenizeStateTable, LimitedCapacityDict]
---

# 增量 detokenize

## 一句话职责

`DetokenizerManager` 是独立进程里的「token id → 文本」转换器：它按 `rid` 为每个请求维持一份 `DetokenizeState`，用「解码一段上下文 + 解码一段包含新 token 的上下文，取两者之差」的办法，把每步新增的几个 token 变成一段增量文本，再拼成 `BatchStrOutput` 交回 tokenizer 进程。

## 机制是什么

detokenize 看起来是「调 `tokenizer.decode`」，但它作为独立进程存在时，最核心的困境是**增量**：

**流式输出要求每一步只发新增的那几个字，而 BPE 类分词器的 decode 对上下文敏感。** 同一个 token 在不同上下文里可能拼成不同的字（一个中文词可能被切成两个 token，单看后一个 token 会得到 `�`）。于是「只 decode 新 token」会得到乱码，「每步 decode 全部 token」则是 O(n²)。

sglang 的答案是**双重解码取差**：

```
# ----- | --------- read_ids -------|
# ----- |   surr_ids  |
# xxxxx | xxxxxxxxxxx | xxxxxxxxxxx |
# ----- ^ ----------- ^ ----------- ^
# ----- 1 ----------- 2 ----------- 3
# 1: surr_offset
# 2: read_offset
# 3: last token
```

- `surr_ids = decode_ids[surr_offset:read_offset]` 是**上一轮已经产出文本的那部分**（surrounding context）。
- `read_ids = decode_ids[surr_offset:]` 包含它再加上**本轮新增的 token**。
- 两者都 decode 成文本，然后 `new_text = read_text[len(surr_text):]` ——**字符串差值就是增量**。

于是每步的开销是「解码一个固定大小的上下文 + 上一轮的上下文」，而不是「解码全部历史」。**代价是 `surr_offset` 必须滞后一步**，所以 `decode_ids` 里的旧 token 不能立刻丢（`surr_offset` 之前的那段 `xxxxx` 才是可以丢的）。

**第二个困境是「什么时候可以安全地发出文本」**。若新 token 只是半个 UTF-8 字符的前半段，decode 出来是 `�`（U+FFFD）。此时不能提交 `surr_offset`（否则下一轮会把 `�` 当成真实文本发出的前半），只能发出一部分可打印文本然后**保持偏移量不动，等下一轮更多 token 再试**。

## 怎么实现的

**`DetokenizeHeader` 是 scheduler 侧构建、只发一次的「解码输入清单」。**

```python
class DetokenizeHeader(msgspec.Struct, frozen=True, kw_only=True, array_like=True, gc=False):
    """A request's detokenization inputs. The scheduler sends it on the request's
    first output only; the detokenizer keeps it for the request's lifetime and
    decodes each row, the first included, from that row's output_ids."""

    # The prompt tail decoded ahead of the output as context; the output text
    # starts after it.
    prompt_tail_ids: array
    skip_special_tokens: bool
    spaces_between_special_tokens: bool
    no_stop_trim: bool
    http_worker_ipc: Optional[str]
```

**五处：**

1. **`frozen=True` + `array_like=True`** ——msgspec 的数组式编码（按字段顺序编成 list 而非 dict），**比字段名编码省一半以上字节**。而这五个字段在每次请求里只发一次，选择数组式主要是为了与其它高频结构保持一致的序列化风格。
2. **`gc=False`** ——告诉 msgspec 这个结构不需要 GC 追踪（里面只有 `array` / `bool` / `str`）。**在大批量消息场景下这是一项真实开销节省。**
3. **`kw_only=True`** ——构造时强制关键字，避免 `prompt_tail_ids` 与 `http_worker_ipc` 位置搞错。
4. **`prompt_tail_ids: array`** ——用标准库 `array` 而不是 `list`，**因为它是 token id（整数）数组，`array("q")` 比 list 省内存且序列化更快**。
5. **`http_worker_ipc` 在 header 里** ——它是传输身份，被存在 state 里以便「调度器忘了带」时兜底（见 `_route_rows`）。

**`build_detokenize_header` 用「padding 前的原始 prompt」的末尾 5 个 token 作上下文。**

```python
def build_detokenize_header(req: Req, *, output_prefix_len: int = 0) -> DetokenizeHeader:
    prompt_ids = req.origin_input_ids_unpadded
    surr_offset = max(len(prompt_ids) - PROMPT_TAIL_LEN, 0)
    prompt_tail_ids = prompt_ids[surr_offset:]
    if output_prefix_len:
        # tokens skipped before the first emission still provide decoding
        # context, but must not become part of the answer
        prompt_tail_ids = array("q", prompt_tail_ids)
        prompt_tail_ids.extend(req.output_ids[:output_prefix_len])
    sampling_params = req.sampling_params
    return DetokenizeHeader(
        prompt_tail_ids=prompt_tail_ids,
        skip_special_tokens=sampling_params.skip_special_tokens,
        spaces_between_special_tokens=sampling_params.spaces_between_special_tokens,
        no_stop_trim=sampling_params.no_stop_trim,
        http_worker_ipc=req.http_worker_ipc,
    )
```

**五处：**

1. **`origin_input_ids_unpadded`** ——用**未 padding** 的 prompt。**若用 padding 后的，prompt 末尾会是一串 pad token，那么「末尾 5 个」全是 pad，上下文就废了。**
2. **`PROMPT_TAIL_LEN = 5`** ——只取最后一小段。**因为它的唯一用途是「让第一个输出 token 有足够上下文解成正确的字」**（一个中文字可能跨 2–3 个 token，5 个足够）。
3. **`output_prefix_len` 那段注释说明了「上下文」与「答案」的分离** ——被跳过的输出 token（比如思考链的前缀被过滤掉）**仍要进解码上下文**，但**不能成为答案的一部分**。于是它们被拼到 `prompt_tail_ids` 尾部——**从解码器视角它们属于「前置上下文」，于是 `read_offset` 之后的差值自动不含它们。**
4. **`array("q", prompt_tail_ids)` 再 `extend`** ——`list` 切片得到的是 list，要变成 `array` 才能 `extend`。**`"q"` 是 8 字节有符号整数。**
5. **`sampling_params` 的三个开关被逐字段抄进 header** ——**而不是整个 `sampling_params` 传过去**。**因为 header 是「解码需要的全部信息」，传整个采样参数会让序列化体积变大、也把不需要的状态送到 detokenizer 进程。**

**`DetokenizeState` 的三个偏移量对应那张图，而 `from_header` 初始化保证「第一个 token 也要走一遍差值」。**

```python
@classmethod
def from_header(cls, *, header: DetokenizeHeader, vocab_size: Optional[int]) -> DetokenizeState:
    return cls(
        decode_ids=_clamp_decode_ids(header.prompt_tail_ids, vocab_size),
        surr_offset=0,
        read_offset=len(header.prompt_tail_ids),
        header=header,
    )
```

**四处：**

1. **`surr_offset=0`、`read_offset=len(prompt_tail_ids)`** ——于是初始状态里 `surr_ids` 是**整个 prompt 尾巴**，`read_ids` 与它相同（因为还没有输出 token）。**第一次 `decode_inputs` 会得到 `read_ids == surr_ids`，差值自然是空——但 `append_row` 已经把第一批输出 token 加进 `decode_ids` 了，所以 `read_ids` 会比 `surr_ids` 长。**
2. **header 的注释正是这个意思**：「decodes each row, the first included, from that row's output_ids」——**第一个输出也走同一套差值逻辑，没有特例分支。**
3. **`_clamp_decode_ids` 在入口就应用** ——于是 prompt 尾巴里的多模态占位 id 已经被换成 0。
4. **`vocab_size: Optional[int]`** ——`skip_tokenizer_init` 时为 `None`，此时只挡负数不挡上界。

**`_clamp_decode_ids` 的 docstring 把「为什么会有非法 token id」讲全了。**

```python
def _clamp_decode_ids(ids: List[int], vocab_size: Optional[int]) -> List[int]:
    """Map out-of-range token ids to 0 so the tokenizer can decode them.

    Multimodal placeholder ids (e.g. Inkling's negative -101/-102, or radix-cache
    pad-value hashes) are not real vocab tokens; tiktoken-style backends raise
    OverflowError on negative / out-of-range ids. These only appear in the
    surrogate-context prefix (before read_offset) and carry no text, and the clamp
    is applied identically to surr_ids and read_ids, so the incremental
    (read-minus-surr) output text is unchanged.
    """
    hi = vocab_size if vocab_size else None
    return [t if (0 <= t and (hi is None or t < hi)) else 0 for t in ids]
```

**四处：**

1. **「clamp 前后差值不变」是这段代码成立的关键论证** ——既然 `surr_ids` 与 `read_ids` 都做同样的替换，`read_text[len(surr_text):]` 的结果不受影响。**这是一条必须靠推理确认的不变量，因为替换本身是有损的。**
2. **两类非法 id 的来源**：多模态占位符（负值）与 radix-cache 的 pad 哈希（超出词表）。**后者说明「被缓存过的 token 序列」里可能夹着根本不是 token 的数值。**
3. **`hi = vocab_size if vocab_size else None`** ——**`vocab_size=0` 会被当成 `None`**（虽然不可能），这是一个小瑕疵。
4. **换成 `0` 而不是跳过** ——因为「位置数量」也要保持，否则 `surr_offset` / `read_offset` 的索引会全部错位。

**`append_row` 把「非 beam」与「beam」两种计数口径分开。**

```python
def append_row(self, *, rid: str, output_ids: List[int], completion_tokens: int,
               is_beam: bool, vocab_size: Optional[int]) -> None:
    if not is_beam:
        self._check_continuity(rid=rid, num_received=self.num_received_ids,
                              num_new=len(output_ids), completion_tokens=completion_tokens)
        # Resync to the scheduler's count; the two differ only after an alarm.
        self.num_received_ids = completion_tokens
    else:
        # A beam row's completion_tokens counts its returned sequences.
        self.num_received_ids += len(output_ids)
    self.decode_ids.extend(_clamp_decode_ids(output_ids, vocab_size))
```

**四处：**

1. **非 beam 时直接**采信调度器的计数**（`= completion_tokens`），而不是累加** ——注释说「Resync to the scheduler's count; the two differ only after an alarm」。**这是一个「以对方为准」的同步策略**：本地计数只用于检测断裂，纠正一律以调度器为准。
2. **beam 时累加** ——因为 beam 的 `completion_tokens` 是「返回的序列数」而不是「token 数」，口径不同。
3. **`_check_continuity` 在赋值之前** ——所以它比较的是「纠正前的旧值 + 新 token 数」与调度器报的总数。
4. **`decode_ids.extend` 在两个分支之外** ——**无论计数怎么算，token 都要追加。**

**`_check_continuity` 的失败处理是「CI 里报错、生产里告警」，而注释说明了这个选择的理由。**

```python
@staticmethod
def _check_continuity(*, rid: str, num_received: int, num_new: int, completion_tokens: int) -> None:
    if num_received + num_new != completion_tokens:
        # Outside CI an alarm only: the row is still decoded and routed.
        msg = (f"Output ids of {rid=} do not continue the "
               f"{num_received} received: {num_new} new for "
               f"{completion_tokens} in all.")
        if envs.SGLANG_IS_IN_CI.get():
            raise RuntimeError(msg)
        logger.warning(msg)
```

**三处：**

1. **CI 里 `raise`、生产里 `warning`** ——注释「Outside CI an alarm only: the row is still decoded and routed」。**这是一个「严格度按环境切换」的模式**：CI 要早失败（暴露协议 bug），生产要可用（少丢一条用户响应比抛异常强）。
2. **「the row is still decoded and routed」明确了容错范围** ——只告警，不跳过该行。
3. **`envs.SGLANG_IS_IN_CI`** ——用环境变量判断运行环境。**这比「配置项」更隐晦，但避免了「生产里被人误开成严格模式」。**

**`decode_inputs` 是那两个切片的唯一来源。**

```python
def decode_inputs(self, *, finished_reason: Optional[Dict], trim_matched_stop: Callable) -> Tuple[List[int], List[int]]:
    """The (read_ids, surr_ids) this row decodes."""
    read_ids = trim_matched_stop(self.decode_ids[self.surr_offset:], finished_reason, self.header.no_stop_trim)
    surr_ids = self.decode_ids[self.surr_offset : self.read_offset]
    return read_ids, surr_ids
```

**三处：**

1. **`read_ids` 要经过 `trim_matched_stop`，`surr_ids` 不要** ——因为 `surr_ids` 是**已经发出过的文本**对应的 token，若也裁掉会让差值错位。**裁尾只对新增加的部分有意义。**
2. **`read_ids` 是 `decode_ids[surr_offset:]`（到末尾），`surr_ids` 是到 `read_offset` 为止** ——于是差集恰好是「上一轮之后新增的 token」。
3. **`trim_matched_stop` 作为可调用对象注入而不是方法** ——**因为它在 `DetokenizerManager` 上（要用 `no_stop_trim`、gpt-oss 特例与 `self.tool_close_token_ids`），而 `DetokenizeState` 是纯数据结构。** 依赖注入让状态对象不必知道分词器细节。

**`step` 是本页最密的一段：它同时处理「流式提交」「未完成字符」「终止裁剪」。**

```python
def step(self, *, read_text: str, surr_text: str, finished_reason: Optional[Dict],
         trim_matched_stop: Callable) -> str:
    """Advance by one row's decoded texts; return the text to send."""
    new_text = read_text[len(surr_text):]
    if finished_reason is None:
        # Streaming. Invariant: sent_offset >= decoded_text_len. The
        # gap (`pending`) is "printable but uncommitted" text emitted
        # in a prior "�" recovery step; we skip it from this step's
        # emission so we don't double-send.
        pending = self.sent_offset - self.decoded_text_len
        if new_text and not new_text.endswith("�"):
            # Clean text: commit to decoded_text and advance offsets.
            self.append_decoded_text(new_text)
            self.surr_offset = self.read_offset
            self.read_offset = len(self.decode_ids)
            self.sent_offset = self.decoded_text_len
            return new_text[pending:] if pending else new_text
        else:
            # Incomplete UTF-8: emit the printable prefix only; do not
            # commit (token offsets stay so the next iteration retries
            # with more tokens).
            printable = find_printable_text(new_text)
            self.sent_offset = self.decoded_text_len + len(printable)
            return printable[pending:] if pending else printable
    # Finished: materialize once, trim the matched stop, emit the tail.
    output_str = trim_matched_stop(self.get_decoded_text() + new_text, finished_reason, self.header.no_stop_trim)
    incremental_output = output_str[self.sent_offset:]
    self.sent_offset = len(output_str)
    return incremental_output
```

**八处：**

1. **`new_text = read_text[len(surr_text):]` 是「按字符长度切」而不是按 token 数** ——**因为 `surr_text` 是 `surr_ids` 的解码结果，它是 `read_text` 的前缀。** 这个假设成立是因为「更长 token 序列的解码结果一定以更短序列的解码结果开头」——**对多数分词器成立，但对会做后处理（如 `clean_up_tokenization_spaces`）的分词器不必然成立。** 代码没有断言这一点。
2. **`new_text.endswith("�")` 判断「末尾是不完整字符」** ——注意只查**末尾**，因为中间的 `�` 是真乱码（无法修复），而末尾的可以通过重试修复。
3. **分支内的顺序很重要**：先 `append_decoded_text`（提交文本）、再推进 `surr_offset` / `read_offset`、最后把 `sent_offset` 对齐到 `decoded_text_len`。**「先提交再推进」保证「推进成功则文本已在」**。
4. **`prompt_tail_ids` 之外的旧 token 永远不被丢弃** ——`surr_offset` 只是指向 `decode_ids` 内部，`decode_ids` 本身单调增长。**这意味着每个请求的状态占用与输出长度成正比**，而不是常量。**`surr_offset` 之前的那段 `xxxxx` 理论可以裁掉，但代码没有裁** ——这是一个明确的取舍（见「关键取舍」）。
5. **`pending` 的定义是 `sent_offset - decoded_text_len`** ——即「已经发给调用方、但还没进入 `decoded_text` 的字符数」。**它来自上一次的「��恢复」分支**：那个分支把 `sent_offset` 推到了 `decoded_text_len + len(printable)`，但**没有** `append_decoded_text`。
6. **两个分支都用 `[pending:]` 裁掉已经发过的前缀** ——**这是防止重复发送的核心**：上一个恢复步骤已经把 `printable` 的前 `len(printable)` 个字符发出去了，这一轮重算 `new_text` 时会重新包含它们。
7. **恢复分支不动 `surr_offset` / `read_offset`** ——注释「token offsets stay so the next iteration retries with more tokens」。**于是下一轮 `read_ids` 会包含这次的 token 再加上新的，`new_text` 会更长，`�` 可能变成完整字符。**
8. **终止分支一次性物化全文** ——`self.get_decoded_text() + new_text` 再 `trim_matched_stop` 再切 `[sent_offset:]`。**这一支允许 O(n) 开销，因为它只发生一次。**

**`find_printable_text` 是一个「从 HuggingFace 借来的启发式」，而它的每条规则对应一种语言。** *（代码注释明确标注了 borrow 的来源链接。）*

```python
def find_printable_text(text: str):
    """Returns the longest printable substring of text that contains only entire words."""
    # After the symbol for a new line, we flush the cache.
    if text.endswith("\n"):
        return text
    # If the last token is a CJK character, we print the characters.
    elif len(text) > 0 and _is_chinese_char(ord(text[-1])):
        return text
    # Otherwise if the penultimate token is a CJK character, we print the characters except for the last one.
    elif len(text) > 1 and _is_chinese_char(ord(text[-2])):
        return text[:-1]
    # Otherwise, prints until the last space char (simple heuristic to avoid printing incomplete words, ...)
    else:
        return text[: text.rfind(" ") + 1]
```

**四处：**

1. **四分支的优先级**：换行 → 末字符是 CJK → 倒数第二是 CJK → 退到最后一个空格。**CJK 分支是因为中日韩不用空格分词**，所以「等空格」在中文上永远等不到。
2. **`elif len(text) > 1 and _is_chinese_char(ord(text[-2])): return text[:-1]`** ——**这是「CJK 字符可能占两个 token」的直接编码**：若倒数第二个字符是 CJK，说明最后一个字符可能是它的后半，于是只发到倒数第二个。
3. **`text[: text.rfind(" ") + 1]`** ——`rfind` 在没找到时返回 `-1`，`+1` 得 `0`，**于是「没有空格」返回空串**。**这就是「一个特别长的英文单词会被完全扣住直到出现空格或终止」的原因**——对代码生成（大括号连写）会明显延迟输出。**注释自己也承认「simple heuristic」「there are probably smarter ways」。**
4. **换行直接 flush** ——因为换行之后不会再有「跨行的词」。

**`LimitedCapacityDict` 的容量检查在 `__setitem__` 里，而这带来一个必须由调用方绕开的陷阱。**

```python
class LimitedCapacityDict(OrderedDict):
    def __init__(self, capacity: int, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.capacity = capacity

    def __setitem__(self, key, value):
        if len(self) >= self.capacity:
            # Remove the oldest element (first item in the dict)
            self.popitem(last=False)
        super().__setitem__(key, value)
```

**四处：**

1. **`len(self) >= self.capacity` 的无条件判断** ——**若 key 已存在（更新而非新增），仍会先淘汰最老的另一个 key**，然后再覆盖。**这是这个类最需要小心的地方。**
2. **`DetokenizeStateTable.start` 用 `self._states.pop(rid, None)` 预先删除来规避这个陷阱**：

```python
def start(self, *, rid: str, header: DetokenizeHeader, vocab_size: Optional[int]) -> DetokenizeState:
    # A request's first output; it replaces any stale state of a reused rid.
    self._states.pop(rid, None)
    s = DetokenizeState.from_header(header=header, vocab_size=vocab_size)
    self._states[rid] = s
    return s
```

**「先删再插」让 `len` 回到 `capacity - 1`，于是不会误淘汰。** 而删除的语义正是「一个复用的 rid 要覆盖旧状态」——**两个需求刚好重合，所以这里没有问题。**
3. **淘汰是 LRU 的「插入序」而非「访问序」** ——`OrderedDict` 的 `get` 不移动元素，所以这是 **FIFO 而非 LRU**。**一个长时间活跃的老请求会被新请求挤掉**（尽管它在被频繁访问）。
4. **`capacity` 是构造函数参数，没有校验** ——`capacity=0` 会让每次插入都 `popitem` 失败（对空 dict 调用 `popitem` 抛 `KeyError`）。

**`DetokenizeStateTable` 的三个方法与「状态的三种消失方式」一一对应。**

```python
class DetokenizeStateTable:
    """The detokenizer's DetokenizeState by rid: started by a request's
    DetokenizeHeader, released by its finished row or a DetokenizeReleaseReq;
    past capacity, the oldest is evicted."""

    def __init__(self, capacity: int):
        self._states = LimitedCapacityDict(capacity=capacity)

    def start(self, *, rid, header, vocab_size) -> DetokenizeState: ...
    def get(self, rid: str) -> Optional[DetokenizeState]: ...
    def release(self, rid: str) -> None:
        self._states.pop(rid, None)
```

**三处：**

1. **docstring 明确了三条路径** ——header 出现时 `start`、收到终止行或 `DetokenizeReleaseReq` 时 `release`、**超容量时被淘汰**。**第三条是「不打招呼的消失」，于是消费方必须容忍 `get` 返回 `None`。**
2. **`release` 用 `pop(rid, None)`** ——已不存在时不报错（幂等）。**这是必需的：终止行与 `DetokenizeReleaseReq` 可能都到。**
3. **`start` 是唯一需要 `vocab_size` 的方法** ——因为 `_clamp_decode_ids` 只在初始化时对 prompt 尾巴做。**后续 `append_row` 也传 `vocab_size`，作用于输出 token。**

**`DetokenizerManager.event_loop` 只有五行，但 watchdog 的位置有讲究。**

```python
def event_loop(self):
    """The event loop that handles requests"""
    while True:
        with self.soft_watchdog.disable():
            recv_obj = sock_recv(self.recv_from_scheduler)
        output = self._request_dispatcher(recv_obj)
        if output is not None:
            sock_send(self.send_to_tokenizer, output)
        self.soft_watchdog.feed()
```

**四处：**

1. **`recv` 在 `watchdog.disable()` 里** ——因为**阻塞等待上游消息是正常的**，不该被判成「卡住」。**这是一个「软看门狗必须知道哪些阻塞是健康的」的例子。**
2. **`feed()` 在处理完一条消息后** ——于是「看门狗被喂」等于「我还在推进」。
3. **`output is not None` 才回发** ——`handle_freeze_gc_req` / `handle_configure_logging_req` 返回 `None`（控制消息不回响应），`handle_batch_token_id_out` 返回 `BatchStrOutput`。
4. **同步阻塞式 `sock_recv`** ——detokenizer 是纯 CPU 转换，**单线程阻塞循环就够**，不需要 asyncio。**这与 `TokenizerManager` 的 `zmq.asyncio` 形成对比：那里要同时处理多个并发请求的等待，这里只是流水线的一站。**

**`_grouped_batch_decode` 的三层优化，每一层都对应一个真实开销。**

```python
# Empty token spans decode to "" but tokenizer.batch_decode (and the
# slow per-row decode_without_hf_kwargs path) still pays per-row
# overhead; under high-concurrency streaming this adds up. Filter
# empties out, decode the rest, then scatter back.
keep_idx: Optional[List[int]] = None
if not all(ids_list):
    keep_idx = [i for i, ids in enumerate(ids_list) if ids]
    if not keep_idx:
        return [""] * n
    ids_list = [ids_list[i] for i in keep_idx]
    ...
```

```python
if not getattr(self.tokenizer, "is_fast", False):
    decoded = [decode_without_hf_kwargs(self.tokenizer, ids, skip) for ids, skip in zip(ids_list, skip_list)]
else:
    # fast path: all rows share the same (skip, space) flags.
    first_skip, first_space = skip_list[0], space_list[0]
    if all(s == first_skip and sp == first_space for s, sp in zip(skip_list, space_list)):
        decoded = self.tokenizer.batch_decode(ids_list, skip_special_tokens=first_skip, spaces_between_special_tokens=first_space)
    else:
        groups: Dict[Tuple[bool, bool], List[int]] = defaultdict(list)
        ...
```

**五处：**

1. **第一层：过滤空 span** ——流式解码时 `surr_ids` 通常非空、但某些行可能为空（状态缺失的行走 `read_ids=[]`）。**空 span 走一遍 batch_decode 仍要付 per-row 开销。**
2. **第二层：`is_fast` 判断** ——慢分词器（非 fast）**不支持 `spaces_between_special_tokens`**，必须走 `decode_without_hf_kwargs` 的逐行路径。
3. **第三层：标志是否全一致** ——全一致时一次 `batch_decode` 搞定；不一致时按 `(skip, space)` 四象限分组，每组一次 `batch_decode`。**最多四次调用，而不是 n 次。**
4. **散布回原位（scatter back）** ——过滤后解码的结果要按 `keep_idx` 放回原长度列表。**这一层是为了「保持行序与 `rids` 对齐」，否则后续按索引取状态会错位。**
5. **`_grouped_batch_decode` 被调用两次**（`surr_ids` 一次、`read_ids` 一次）——**于是每行每步要 decode 两段**。这是「双重解码取差」策略的直接成本，也是本页最重要的性能事实。

**`trim_matched_stop` 处理「按字符串停」与「按 token 停」两种终止，而 gpt-oss 有一处特例。**

```python
if isinstance(matched, str) and isinstance(output, str):
    pos = output.find(matched)
    if pos == -1:
        return output
    end = pos + len(matched)
    return output[:end] if no_stop_trim else output[:pos]

if isinstance(matched, int) and isinstance(output, list):
    if no_stop_trim:
        return output
    # 200012 <|call|> is the tool call token and one of eos tokens for gpt-oss model
    if output[-1] == 200012 and self.is_tool_call_parser_gpt_oss:
        return output
    if output[-1] in self.tool_close_token_ids:
        return output
    assert len(output) > 0
    # NOTE: We can always assume the last token is the matched stop token
    return output[:-1]
```

**六处：**

1. **`no_stop_trim` 的语义是「保留停用词本身」** ——`output[:end]` vs `output[:pos]`。**字符串路径里两种都保留/丢弃了 `matched`，而 token 路径里 `no_stop_trim` 直接原样返回（连后续两个特例都跳过）。**
2. **`pos == -1` 时返回原值** ——`matched` 是停用字符串但输出里没找到，说明它跨了增量块的边界。**此时不裁剪是对的**（否则会误剪）。
3. **`200012` 是硬编码的 token id** ——注释说明它是 gpt-oss 的 `<|call|>` 且同时是 eos。**「工具调用 token 不能当停用词裁掉」是模型特例。**
4. **`self.tool_close_token_ids` 来自 `init_running_status`** ——由 `tool_close_token_ids(parser, tokenizer)` 算出，于是「哪些 token 是工具调用结束标记」由解析器决定。
5. **`assert len(output) > 0`** ——在 `output[-1]` 之后才断言，**顺序有问题**：若 `output` 为空，`output[-1]` 已经抛 `IndexError`。**这是一个位置的失误**（断言本应在访问之前）。
6. **「We can always assume the last token is the matched stop token」** ——**这条假设只在「调度器检测到停用 token 就立刻终止」时成立。** 代码用 `assert`（在生产会被 `-O` 去掉），实际依赖调用方约束。

**`_route_rows` 的优先级注释揭示了一个并发场景。**

```python
@staticmethod
def _route_rows(recv_obj: BatchTokenIDOutput, headers: List[Optional[DetokenizeHeader]]) -> List[Optional[str]]:
    ipcs = [None if header is None else header.http_worker_ipc for header in headers]
    own_ipcs = recv_obj.http_worker_ipcs
    if own_ipcs is not None:
        # A row's own route wins: the stored header may be missing (evicted)
        # or another request's (one rid in flight on two workers).
        for i, ipc in enumerate(own_ipcs):
            if ipc is not None:
                ipcs[i] = ipc
    return ipcs
```

**四处：**

1. **默认从 state 里的 header 取** ——这是「调度器没带时」的兜底。
2. **消息自带的 `http_worker_ipcs` 优先** ——注释给了两个理由：**header 可能已被淘汰**（`get` 返回 `None`），**或者 header 属于另一个请求**（「one rid in flight on two workers」）。
3. **「同一个 rid 在两个 worker 上在飞」是一个真实场景** ——于是「按 rid 索引的状态」可能与当前消息不匹配。**这正是 `MultiDetokenizerRouter` 必须按 rid 固定路由的原因：固定路由让这个场景不发生，但兜底逻辑仍然保留。**
4. **逐行 `if ipc is not None`** ——空值不覆盖，于是「消息里该行为 `None`」时仍用 header 的值。**两级兜底。**

**`handle_batch_token_id_out` 是「几乎纯转发」的一站，但转发的字段有四十多个。**

```python
def handle_batch_token_id_out(self, recv_obj: BatchTokenIDOutput):
    maybe_perturb_batch_token_id_out(recv_obj)
    states = self._update_detokenize_states(recv_obj)
    headers = [None if s is None else s.header for s in states]
    # Beam decoding is additive: a batch may mix beam leaders with normal
    # requests, so every item still goes through the standard decode.
    if is_beam_search_batch(recv_obj):
        decode_beam_search_output(recv_obj, headers, tokenizer=self.tokenizer,
                                  disable_batch_decode=self.disable_tokenizer_batch_decode,
                                  trim_matched_stop=self.trim_matched_stop)
    # If handling idle batch, set output_strs to [].
    output_strs = (self._decode_batch_token_id_output(recv_obj, states) if len(recv_obj.rids) > 0 else [])
    routed_experts = self._b64_encode_per_request(recv_obj.routed_experts)
    indexer_topk = self._b64_encode_per_request(recv_obj.indexer_topk)
    return BatchStrOutput(rids=recv_obj.rids, http_worker_ipcs=self._route_rows(recv_obj, headers), ...)
```

**五处：**

1. **beam 解码是「加法」而不是「分支」** ——注释说明「a batch may mix beam leaders with normal requests, so every item still goes through the standard decode」。**于是 beam 的输出先被填进 `recv_obj`，然后普通路径照常跑一遍。**
2. **`_b64_encode_per_request` 在 detokenizer 侧做** ——它的 docstring 说「off the tokenizer hot path」。**把 base64 编码从 tokenizer 进程挪到这里，是因为这一站本来就是纯 CPU 转换站，而 tokenizer 进程要处理请求入向。**
3. **`len(recv_obj.rids) == 0` 时跳过解码得到 `[]`** ——idle batch 不解码，但仍回一个空 `BatchStrOutput`（让上游知道「我还活着」）。
4. **四十多个字段逐个 `recv_obj.x` 复制** ——**没有 `**vars(recv_obj)` 之类的通用复制**，而是显式列举。**好处是「新字段必须显式加」；坏处是「加一个字段要改两处（上游结构与这里）」。**
5. **`placeholder_tokens_idx=None` / `placeholder_tokens_val=None` 显式写 `None`** ——说明这两个字段在此路径上恒为空但接口要求存在。

**`_update_detokenize_states` 的告警文案带容量与 issue 链接。**

```python
logger.warning(
    f"Dropped the text of an output for {rid=}, which has no detokenize "
    "state: it was evicted, or already released when the request "
    "ended outside the output stream. The detokenizer keeps at most "
    f"SGLANG_DETOKENIZER_MAX_STATES={DETOKENIZER_MAX_STATES} states. "
    "For more details, see: https://github.com/sgl-project/sglang/issues/2812"
)
```

**三处：**

1. **文案给出了两个可能原因** ——「evicted」或「already released when the request ended outside the output stream」。**第二种说明「用 `DetokenizeReleaseReq` 提前释放」与「终止行自动释放」两条路可能竞争。**
2. **把容量上限写进告警** ——运维看到这条能立刻判断「是不是并发太高把状态挤掉了」。
3. **带 issue 链接** ——`#2812` 是这个问题的追踪号。**这是「告警里带可查的后续」的正确做法。**

**`DetokenizerManager.init_tokenizer` 里的 `vocab_size` 获取有两条路径。**

```python
try:
    self.vocab_size = len(self.tokenizer)
except TypeError:
    self.vocab_size = getattr(self.tokenizer, "vocab_size", None)
```

**两处：**

1. **优先 `len(tokenizer)`** ——因为多数分词器的 `__len__` 就是词表大小。
2. **`TypeError` 时退到 `.vocab_size`** ——有些封装对象没有 `__len__`。**再取不到就是 `None`，于是 `_clamp_decode_ids` 只挡负数不挡上界。**

**`init_running_status` 里三个字段决定了裁剪行为。**

```python
self.disable_tokenizer_batch_decode = get_serving().disable_tokenizer_batch_decode
self.is_tool_call_parser_gpt_oss = get_serving().tool_call_parser == "gpt-oss"
self.tool_close_token_ids = tool_close_token_ids(get_serving().tool_call_parser, self.tokenizer)

self.soft_watchdog = Watchdog.create(
    debug_name="DetokenizerManager",
    watchdog_timeout=get_device().soft_watchdog_timeout,
    soft=True,
    test_stuck_time=envs.SGLANG_TEST_STUCK_DETOKENIZER.get(),
)
```

**三处：**

1. **`disable_tokenizer_batch_decode` 是「逃生阀」** ——注释在解码处说「Do not use batch decode to prevent some detokenization edge cases (e.g., gpt-oss)」。**`batch_decode` 与逐行 `decode` 在某些分词器上结果不同，于是需要一个开关退回安全路径。**
2. **`tool_close_token_ids` 在构造期算一次** ——因为它要遍历分词器（可能慢），而每个批次都要用。
3. **`test_stuck_time` 从环境变量读** ——测试里可以故意让看门狗触发。**「为了可测性留的后门」在产品代码里是常见且必要的。**

## 关键取舍

**源码事实：** `DetokenizeHeader` 是 `msgspec.Struct(frozen=True, kw_only=True, array_like=True, gc=False)`，五字段（`prompt_tail_ids: array` + 三个采样开关 + `http_worker_ipc`）；`build_detokenize_header` 用 `req.origin_input_ids_unpadded` 的末 `PROMPT_TAIL_LEN = 5` 个 token 作上下文，`output_prefix_len` 时把这些被跳过的输出 token 追加进上下文（注释：still provide decoding context, but must not become part of the answer）。

**源码事实：** `DetokenizeState` 用三个偏移量（`surr_offset` / `read_offset` / 末尾）表示「可丢弃前缀 / 上一轮上下文 / 本轮新增」，`from_header` 初始化 `surr_offset=0`、`read_offset=len(prompt_tail_ids)`；`decode_inputs` 返回 `(trim_matched_stop(decode_ids[surr_offset:]), decode_ids[surr_offset:read_offset])`，**只对 `read_ids` 裁停用**。

**源码事实：** `step` 用 `new_text = read_text[len(surr_text):]` 取增量；流式分支里 `pending = sent_offset - decoded_text_len`，干净文本走「提交 + 推进两个偏移 + `sent_offset = decoded_text_len`」并返回 `new_text[pending:]`，`endswith("�")` 时只发 `find_printable_text(new_text)` 且**不推进 token 偏移**；终止分支一次性物化并 `trim_matched_stop` 后切 `[sent_offset:]`。

**源码事实：** `append_decoded_text` / `get_decoded_text` 与 `ReqState` 用同一套「chunks + 惰性 join」模式；`_check_continuity` 在 CI（`envs.SGLANG_IS_IN_CI`）里 `raise RuntimeError`、生产里只 `logger.warning`（注释：Outside CI an alarm only: the row is still decoded and routed）；非 beam 行把 `num_received_ids` 直接重同步为调度器的 `completion_tokens`，beam 行才累加。

**源码事实：** `_clamp_decode_ids` 把负数与超出 `vocab_size` 的 id 映射成 `0`，docstring 说明多模态占位符（负值）与 radix-cache pad 哈希两类来源，并论证「clamp 对 `surr_ids` 与 `read_ids` 同样应用，故差值文本不变」。

**源码事实：** `find_printable_text` 四分支（换行 flush / 末字符是 CJK / 倒数第二是 CJK 则去掉最后一个 / 否则切到最后一个空格），docstring 与注释标注它借自 HuggingFace streamers，并承认「simple heuristic」「there are probably smarter ways」。

**源码事实：** `LimitedCapacityDict` 在 `__setitem__` 里做 `len(self) >= capacity` → `popitem(last=False)`，淘汰按**插入序（FIFO）**；`DetokenizeStateTable.start` 先 `pop(rid, None)` 再插入以规避「更新已存在 key 时误淘汰」；`release` 用 `pop(rid, None)` 保证幂等。

**源码事实：** `DetokenizerManager.event_loop` 把阻塞 `sock_recv` 包在 `soft_watchdog.disable()` 里、处理完一条消息后 `feed()`；`output is not None` 才回发。

**源码事实：** `_grouped_batch_decode` 三层优化（过滤空 span 后散布回原位 / 非 fast 分词器走 `decode_without_hf_kwargs` 逐行 / fast 分词器在标志全一致时一次 `batch_decode`、否则按 `(skip, space)` 分组每组一次）；每行每步要 decode `surr_ids` 与 `read_ids` 两段。

**源码事实：** `trim_matched_stop` 分字符串与 token 两条路径；`no_stop_trim` 在字符串路径上决定是否保留 `matched`、在 token 路径上直接原样返回；token 路径对 `200012`（gpt-oss 的 `<|call|>`）与 `self.tool_close_token_ids` 特判不裁；`assert len(output) > 0` 出现在 `output[-1]` 访问之后。

**源码事实：** `_route_rows` 以 header 的 `http_worker_ipc` 为默认、消息自带的 `http_worker_ipcs` 逐行覆盖（注释：the stored header may be missing (evicted) or another request's (one rid in flight on two workers)）；`_update_detokenize_states` 缺状态时告警并带上 `SGLANG_DETOKENIZER_MAX_STATES` 与 issue 2812 链接，且该行仍被解码并路由（`read_ids=[]`、`skip=True`、`space=True`）。

**源码事实：** `handle_batch_token_id_out` 先把 beam 输出「加法」填进 `recv_obj` 再统一走标准解码；`len(rids) == 0` 时 `output_strs = []`；`routed_experts` / `indexer_topk` 用 `_b64_encode_per_request` 在 detokenizer 侧做 base64（docstring：off the tokenizer hot path）；`BatchStrOutput` 逐字段显式复制四十余个字段，`placeholder_tokens_idx` / `placeholder_tokens_val` 恒为 `None`。

**架构推论：** 「双重解码取差」是增量 detokenize 最自然的解法，而它的代价是**每步要 decode 两段**——`_grouped_batch_decode` 的三层优化全都在压这个成本。**同时它带来一个隐含假设：`surr_text` 必须是 `read_text` 的前缀（因为用字符长度切）。** 这条假设对会做后处理的 tokenizer 不必然成立，而代码没有断言。**凡是「用长度切字符串来实现差值」的地方，都该有一条断言或一个容错分支。**

**架构推论：** 「未完成字符」的处理必然是「发一部分、不提交偏移、下一轮重试」。这个模式要求**三个偏移量（`surr_offset` / `read_offset` / `sent_offset`）各自独立推进**，而任何一个推进错了都会导致重复或丢失文本。`pending` 这个「已发但未提交」的差值正是这套三个偏移量互相配合的产物——**它的存在说明「发送」与「提交」确实是两个动作**。

**架构推论：** 「容量驱动的状态淘汰」与「按 rid 的增量状态」是一对矛盾：**淘汰会让一个仍在活跃的请求失去文本（而不是报错）**。这里的选择是「告警 + 空文本继续」（`read_ids=[]` → `output_strs` 为空串），于是**用户会看到「输出突然变空」而不是「请求失败」**。主核里做「按事务/连接的状态表」时同理：**淘汰策略必须与「状态丢失的可见后果」一起设计**，否则会得到一个「不报错但结果不对」的系统。

**架构推论：** 「严格度按环境切换」（CI 报错、生产告警）是一个务实的工程妥协，但它把「协议 bug」变成了「只有 CI 能发现的问题」。**这类开关应当同时暴露成指标**（连续检测失败次数），否则生产上的持续不连续会静默累积成「文本偶发缺失」而无人归因。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager` | detokenize 进程主体（IPC 通道、tokenizer、状态表、事件循环） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager.event_loop` | 单 worker 主循环（阻塞收、处理、回发、喂看门狗） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager.init_ipc_channels` | 收调度器 / 回 tokenizer 两条通道（多 worker 时后者不建） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager.init_running_status` | 状态表、批解码开关、gpt-oss 与工具结束 token、软看门狗 |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager.handle_batch_token_id_out` | 批输出主处理（更新状态 → beam 加成 → 解码 → 组装 `BatchStrOutput`） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager._update_detokenize_states` | 按 header 起步或按 rid 取状态，缺状态时告警并容错 |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager._decode_batch_token_id_output` | 双重解码取差与终止释放 |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager._grouped_batch_decode` | 三层批解码优化（空 span / fast / 标志分组） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager.trim_matched_stop` | 停用裁剪（字符串 / token，含 gpt-oss 特例） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager._route_rows` | 结果行回向路由（消息自带优先于 header 缓存） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `DetokenizerManager._b64_encode_per_request` | 逐请求张量在 detokenizer 侧做 base64（离 tokenizer 热路径） |
| `python/sglang/srt/managers/detokenizer_manager.py` | `run_detokenizer_process` | 进程入口（异常时清 socket 并向父进程发 SIGQUIT） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `DetokenizeHeader` | 只发一次的「解码输入清单」（msgspec 数组式、冻结、关 GC） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `build_detokenize_header` | 由 `Req` 构造 header（prompt 末 5 token 作上下文） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `DetokenizeState` | 增量解码状态（三个偏移、`decode_ids`、已解码文本） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `DetokenizeState.decode_inputs` / `step` | 双重解码取差与「未完成字符」重试 |
| `python/sglang/srt/managers/incremental_detokenize.py` | `DetokenizeState.append_row` / `_check_continuity` | 追加输出 token 并检测断裂（CI 报错、生产告警） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `_clamp_decode_ids` | 非法 token id 映射为 0（保证差值不变） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `find_printable_text` / `_is_chinese_char` | 可打印前缀启发式（CJK 与空格分词差异） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `LimitedCapacityDict` | 定容 `OrderedDict`（插入序淘汰） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `DetokenizeStateTable` | 按 rid 的状态表（start / get / release） |
| `python/sglang/srt/managers/incremental_detokenize.py` | `PROMPT_TAIL_LEN` / `DETOKENIZER_MAX_STATES` | 上下文长度常量与状态表容量上限 |

## 参考

- [sglang 源码仓库](https://github.com/sgl-project/sglang)
- [sglang 源码：python/sglang/srt/managers/incremental_detokenize.py](https://github.com/sgl-project/sglang/blob/main/python/sglang/srt/managers/incremental_detokenize.py)
- [HuggingFace transformers：streamers 的增量文本切分](https://github.com/huggingface/transformers/blob/main/src/transformers/generation/streamers.py)
- [Unicode 标准：CJK 统一表意文字区块](https://www.unicode.org/charts/PDF/U4E00.pdf)

## 与主核 / AI 的关系

增量 detokenize 在主核（多模态数据库内核）里没有直接对应物，但它对应的是一类通用问题：**把一个单调增长的序列，转成「可增量提交的、对上下文敏感的派生数据」**。最接近的类似物是 WAL 解析、`toast` 解压、以及流式视图输出的增量刷新。

**第一，「差值」必须建立在「前缀性质」这个假设上，且该假设应当被断言。** `new_text = read_text[len(surr_text):]` 依赖「更长 token 序列的解码结果以更短序列的为前缀」。主核里做「增量解析」时同理（例如增量恢复 WAL 记录、增量刷新物化视图）：**只要派生逻辑有任何全局后处理（规范化、合并、重排），前缀性质就不成立**，此时必须改成「每步全量派生 + 对齐」而不是「取差值」。

**第二，「发送」与「提交」必须是两个动作。** `sent_offset` 与 `decoded_text_len` 分离，才可能「发了一部分但还不承认它已经定稿」。主核里做「流式查询结果」时同理：**把「已经写给客户端」与「已经确认不再回滚」分开记账**，否则回滚或重试会导致重复输出。

**第三，容量驱动的淘汰必须与「丢失的可见后果」一起设计。** 状态被挤掉时这里选择「告警 + 空文本继续」，于是故障表现为「文本突然变短」而不是「请求失败」。主核里 `shared_buffers` 淘汰脏页、`toast` 表清理、预备语句缓存淘汰都面临同一问题：**淘汰是正常的，但「淘汰了什么」必须能被观测，否则会表现为「偶发结果不对」。**

**第四，「严格度按环境切换」需要配指标。** CI 报错、生产告警让协议 bug 只在 CI 暴露；若生产持续不连续却不被计数，最终会表现为「某些回答缺几个字」而无法归因。**这就是 agent 工程里最该抄的一条：流式链路的每一段都要有「本段输入与上游声明不一致」的计数器**——它比日志更有用，因为它是可聚合的。
