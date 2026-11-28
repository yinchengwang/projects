---
project: tgi
feature: tokens
title: 采样与停止
page_type: feature
schema_version: 1
refs:
  - path: server/text_generation_server/utils/tokens.py
    symbols: [NextTokenChooser, StopSequenceCriteria, StoppingCriteria, Sampling, Greedy, HeterogeneousNextTokenChooser, HeterogeneousSampling, create_n_gram_speculation]
---
## 一句话职责

决定「下一个 token 是什么」与「什么时候该停」——并且要处理「同一个批里每个请求的参数都不一样」。

## 机制是什么

**这一层解决三个问题**：

1. **停止条件**：**什么时候结束生成？**（**EOS token、停止字符串、最大长度**）；
2. **采样策略**：**从 logits 里怎么选？**（**贪心、温度、top-k、top-p、典型、n-gram 惩罚**）；
3. **异构批次**：**一个批里有的请求要贪心、有的要 top-p、有的要不同的停止串**——**怎么在一次 kernel 调用里处理不同的参数？**

**第三点是 TGI 最有特色的部分**，**它叫「异构（heterogeneous）」**。

**「异构」的技术含义**：**采样本该是「按序列分组做」（grouped sampling）**——**把要 top-k 的序列放一起、要做 top-p 的放一起、要做 argmax 的单独做**。**这样每种操作都能用最优的 kernel**。

**但分组会打乱批次的连续性**——**每步都要重新分组，而分组的代价可能超过收益**。

**TGI 的选择是「不分组，用掩码实现」**——**同一个 kernel 跑所有序列，用 per-sequence 的参数与掩码来区分行为**。

## 怎么实现的

**`StopSequenceCriteria` 是「停止字符串」判定**：

```python
class StopSequenceCriteria:
    def __init__(self, stop_sequence: str):
        stop_sequence = re.escape(stop_sequence)
        self.regex = re.compile(f"{stop_sequence}$")

    def __call__(self, output: str) -> bool:
        if self.regex.findall(output):
            return True
        return False
```

**三个细节**：

1. **`re.escape(stop_sequence)`**——**停止序列是用户给的任意字符串**，**必须转义**，**否则 `(` 会变成正则分组**。**这是一个真实的注入面**；
2. **`f"{stop_sequence}$"`**——**锚定在结尾**——**停止序列必须是「刚生成出来的」，而不是「出现在中间」**；
3. **`self.regex.findall(output)`**——**每步都在整个输出上重新匹配**。

**第 3 点是个明显的性能问题**：**每生成一个 token 都要对整个已生成文本重新跑一次正则**。**输出越长越慢**。

**更高效的做法是「只匹配新追加的部分 + 保留一个尾巴窗口」**——**但 TGI 选了简单直接的写法**。

**`StoppingCriteria` 是「停止条件的聚合」**：

```python
class StoppingCriteria:
    def __init__(self, eos_token_ids, stop_sequence_criterias, max_new_tokens=20, ignore_eos_token=False):
        if eos_token_ids is None:
            eos_token_ids = set()
        elif isinstance(eos_token_ids, int):
            eos_token_ids = set([eos_token_ids])
        elif isinstance(eos_token_ids, set):
            eos_token_ids = eos_token_ids
        else:
            raise RuntimeError(f"eos_token_ids is of invalid type {type(eos_token_ids)}, expected int, None or set[int]")
```

**「`eos_token_ids` 接受 int / set / None 三种形态」**——**因为不同模型的 API 给法不同**。**「入口处消化输入的多样性」**——**这与 ollama 的「模型名大小写不敏感比较」是同一纪律**。

**「`else` 分支 `raise RuntimeError` 并说明期望类型」**——**错误信息里写清「期望什么」**。

**`__call__(self, last_token, last_output) -> Tuple[bool, Optional[str]]`**——**返回「是否停止」与「停止原因」**。**返回 `FinishReason` 枚举**——**这样客户端能知道是「长度到了」还是「模型说完了」**。

**停止条件的判定顺序**：

```python
def __call__(self, last_token: int, last_output: str) -> Tuple[bool, Optional[str]]:
    self.current_tokens += 1
    if self.current_tokens >= self.max_new_tokens:
        return True, FinishReason.FINISH_REASON_LENGTH
    if isinstance(last_token, int) and last_token in self.eos_token_ids:
        return True, FinishReason.FINISH_REASON_EOS_TOKEN
    ...
```

**「长度检查在最前」**——**这是一个有意的顺序选择**：**长度上限是硬约束，应该最先判断**（**「便宜的检查先做」**）。

**`ignore_eos_token` 的存在说明「有些场景要忽略 EOS」**——**比如「基座模型作为草稿模型」时不能停**。

**`NextTokenChooser` 是「下一 token 的选择器」**——**把 logits 处理与实际采样合在一起**。

**`Sampling` 是「采样策略」的基类**，**`Greedy` 是「贪心」实现**。

**`HeterogeneousNextTokenChooser` 与 `HeterogeneousSampling` 是「异构版本」**——**这是本组的核心**。

**`HeterogeneousNextTokenChooser` 的思路是**：**所有序列用同一个 kernel（比如一次 softmax + 一次 multinomial），但每个序列带自己的参数**：

- **温度**：**通过在 softmax 前除以温度实现**；
- **top-k / top-p**：**通过 per-sequence 的掩码实现**；
- **贪心**：**通过把非 argmax 的位置置为 -inf 实现**。

**「贪心是「其他采样策略的退化」」**——**把除了最大值以外的全置成 `-inf`，softmax 后就是 one-hot**。**这是一个很漂亮的统一**。

**`create_n_gram_speculation` 是「n-gram 投机」**——**用「最近生成过的一段文本」来预测下一个 token**（**这对应「prompt lookup decoding」**）。**它不训练任何模型，纯粹靠查表**——**这在有大量重复内容的场景（代码补全、文档问答）里效果很好**。

## 关键取舍

**源码事实：** `server/text_generation_server/utils/tokens.py` 共 645 行；类 `NextTokenChooser` / `StopSequenceCriteria` / `StoppingCriteria` / `HeterogeneousNextTokenChooser` / `Sampling` / `Greedy` / `HeterogeneousSampling`；函数 `create_n_gram_speculation` / `batch_top_tokens`。

**源码事实：** `StopSequenceCriteria.__init__` 做 `re.escape(stop_sequence)` 并编译 `f"{stop_sequence}$"`；`StoppingCriteria.__init__` 把 `eos_token_ids` 的 `None` / `int` / `set` 三种形态归一为 `set`，其他类型 `raise RuntimeError(f"eos_token_ids is of invalid type {type(eos_token_ids)}, expected int, None or set[int]")`；`__call__` 先判 `self.current_tokens >= self.max_new_tokens` 返回 `FinishReason.FINISH_REASON_LENGTH`，再判 EOS。

**架构推论：** 「异构采样用掩码而非分组」是**「避免每步重排的代价」**的取舍。**分组采样的 kernel 更优，但分组要重排 batch、要同步、要处理边界**——**在短序列、小批次下，重排开销超过 kernel 收益**。**vllm 后来走向了分组，sglang 的「异构批」也做了类似权衡**。

**架构推论：** 「贪心是其他策略的退化」是一个**「用统一机制表达特例」**的典范。**`Greedy` 类与温度/top-k 走同一套代码路径**，**意味着「贪心不会走另一条未经测试的分支」**。**这与主核的「NULL 是一种特殊的值而不是旁路」是同一设计哲学**。

**架构推论：** 「停止序列用正则、每步全量匹配」是**「简单正确 vs 高效」**的取舍。**代价是「输出越长越慢」**——**而这在长生成场景里是明显的 O(n²)**。**更高效的做法是「只匹配尾部窗口」**。

**架构推论：** 「入口处把 `eos_token_ids` 归一为 set」是**「把多态消解在边界」**的纪律。**内部只处理一种形态**，**这让后续代码不必到处写 `isinstance` 判断**。

**架构推论：** 「长度检查先于 EOS 检查」是**「便宜的检查先做」**。**长度检查是一个整数比较，EOS 检查是一次集合查询**——**都很便宜，但顺序仍反映了「硬约束优先」**。

**架构推论：** 「n-gram 投机不训练模型」是**「零成本加速」**的典范。**它不需要任何额外资源，只需要看已生成的文本**——**在代码、文档等高重复内容上收益显著**。**这与主核的「用统计信息零成本优化计划」是同一思路**。

对 agent 工程最直接的价值有五条。其一，**「异构批用掩码而非分组」**：agent 的批内参数不同是常态，**要选好掩码还是重排的权衡**。其二，**「贪心是其他策略的退化」**：agent 的采样实现要有统一路径。其三，**「停止序列必须转义」**：agent 的用户输入进正则前必须 `re.escape`。其四，**「入口处归一化多态输入」**：agent 的参数解析要把多种形态收敛成一种。其五，**「零成本加速」**：agent 可用 n-gram 投机、缓存等无需额外资源的手段提速。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/text_generation_server/utils/tokens.py` | `StopSequenceCriteria` | 停止字符串判定（转义后锚定结尾的正则） |
| `server/text_generation_server/utils/tokens.py` | `StoppingCriteria` | 停止条件聚合（长度 / EOS / 停止串） |
| `server/text_generation_server/utils/tokens.py` | `NextTokenChooser` | 下一 token 选择器 |
| `server/text_generation_server/utils/tokens.py` | `HeterogeneousNextTokenChooser` | 异构批次的选择器（掩码实现） |
| `server/text_generation_server/utils/tokens.py` | `Sampling` / `Greedy` | 采样策略基类与贪心实现 |
| `server/text_generation_server/utils/tokens.py` | `HeterogeneousSampling` | 异构采样 |
| `server/text_generation_server/utils/tokens.py` | `create_n_gram_speculation` | n-gram 投机（零成本加速） |
| `server/text_generation_server/utils/tokens.py` | `batch_top_tokens` | 批量 top-k |

## 参考

- [TGI 源码仓库](https://github.com/huggingface/text-generation-inference)
- [TGI 源码：server/text_generation_server/utils/tokens.py](https://github.com/huggingface/text-generation-inference/blob/main/server/text_generation_server/utils/tokens.py)
- [Prompt Lookup Decoding（arXiv:2311.04902）](https://arxiv.org/abs/2311.04902)
- [Hugging Face 文本生成推理文档](https://huggingface.co/docs/text-generation-inference)

## 与主核 / AI 的关系

TGI 的采样与停止层与主核（多模态数据库内核）在「**一批不同参数的操作要一起做**」与「**用户给的任意字符串要安全地参与匹配**」这两个问题上同构——**而主核在第一点上的解法（分组执行）与 TGI 正好相反，这个对照极有价值**。

**「异构批用掩码而非分组」在主核里有精确对应：PostgreSQL 的并行查询。** **PG 的并行计划有两种模式**——**「并行 Hash Join」按 leader/worker 分工，各 worker 处理不同的行**，**「并行 Seq Scan」则所有 worker 扫同一张表的不同部分**。**「行级分工（分组）」与「同批不同参数（掩码）」是两种思路**。

**更贴近的对照是「并行 Append」与「Append 节点」**：**不同分区用不同的子计划**，**但 PG 选择的是「按分区分组、每组一个子计划」**——**也就是分组路线**。

**这个对照说明了一个重要事实：数据库选了分组，TGI 选了掩码，原因是「成本结构不同」。** **PG 的分组代价是「建哈希表分桶 + 交换数据」，在数据量大时值得**；**TGI 的分组代价是「每步重排 batch」，在每步只有一次小 kernel 调用的场景下不值得**。**「同样的抽象，不同的最优解」**。

**「贪心是其他策略的退化」在主核里有非常漂亮的对应：SQL 的 `NULL` 处理。** **PG 里 `NULL` 不是「没有值」，而是「未知的值」**——**`NULL = NULL` 是 UNKNOWN 而不是 TRUE**。**但 `COALESCE` 提供了「把 NULL 当作某个具体值」的机制**。**「特殊行为是通用机制的参数化」这一思想在两边一致**。

**而这个对照还能引出一个更深的点：** **TGI 的「把非 argmax 置为 -inf」在语义上就是「把其他候选的概率置为零」**——**这与 PG 的「`IS NOT DISTINCT FROM` 能用部分索引而普通 `=` 不能」是同一类「通过改写查询来启用优化」**。

**「停止序列必须 `re.escape`」在主核里有教科书级对应：SQL 注入与参数化查询。** **PG 的 `LIKE` 模式来自用户时，推荐用 `LIKE ... ESCAPE` 或参数化**，**而不是把用户输入直接拼进 SQL**。**TGI 把用户的停止序列拼进正则，**`re.escape` 就是那个「安全边界」**。

**「每步对整个输出重跑正则」在主核里对应 PostgreSQL 的 `text_pattern_ops` 与索引的取舍。** **PG 的 `LIKE 'abc%'` 能用 B-tree（靠 `text_pattern_ops` 的排序规则把前缀连续的串排在一起）**，**但 `LIKE '%abc'` 不能**——**「前缀匹配可索引、任意位置匹配不可索引」**。**TGI 的停止序列判定是「后缀匹配」，如果每次只匹配尾部窗口就能做到 O(1)**。

**「入口处归一化多态输入」在主核里有精确对应：PostgreSQL 的类型解析。** **PG 把 `'1'`、`1`、`'1'::int` 都归一成同一个内部表示**（`int4` 的 Datum），**内部的比较、运算只有一套代码**。**TGI 把 `eos_token_ids` 的三种形态归一为 `set` 是同一纪律**。

**「长度检查先于 EOS 检查」在主核里对应 PostgreSQL 的「限制子句的求值顺序」**：**`LIMIT` 与 `WHERE` 的执行顺序由优化器决定，但语义上 `LIMIT` 一定生效**。**「硬约束先判」是两边共同的语义纪律**。

**「n-gram 投机是零成本加速」在主核里有精确对应：PostgreSQL 的索引扫描与「索引提示」。** **PG 在选择扫描路径时会考虑「同一索引能否被复用」**；**更贴近的是「Memoize 节点」**——**PG 13 引入的 Memoize 会把「某个参数值 → 某个结果」缓存起来**，**后续相同参数直接命中**。**这与「用已生成文本预测下一个 token」是同一类「用重复性换时间」**。

**而有一处 TGI 明显更简单：「停止条件的种类有限」。** **PG 的停止条件有 `LIMIT` / `OFFSET` / `FETCH` / `WHERE` / 「执行器内部的中断」**——**每种都有自己的取消路径**；**TGI 只有三类**（长度、EOS、停止串）。**主核在「如何取消一个正在执行的查询」上要处理得多**——**这是数据库比推理引擎复杂的地方之一**。

对 agent 工程最直接的价值有五条。其一，**「异构批用掩码还是分组要看成本结构」**：agent 的批内参数不同是常态，**要按每步重排成本与 kernel 收益权衡**。其二，**「特殊行为是通用机制的参数化」**：agent 的贪心、拒绝采样都该走同一套路径。其三，**「用户输入进正则前必须转义」**：agent 的停止串、过滤词都要先 `re.escape`。其四，**「入口处归一化多态输入」**：agent 的参数解析要把多种形态收敛成一种。其五，**「取消机制是数据库比推理引擎复杂的地方」**：agent 的长任务取消要处理得更细。
