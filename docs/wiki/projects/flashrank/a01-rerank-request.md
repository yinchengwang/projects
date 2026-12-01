---
project: flashrank
feature: rerank-request
title: 重排请求数据结构
page_type: feature
schema_version: 1
refs:
  - path: flashrank/Ranker.py
    symbols: [RerankRequest, query, passages]
---
## 一句话职责

用一个只有 `query` 和 `passages` 两个字段的类，把「查什么、重排谁」打包成 `rerank` 的唯一入口参数。

## 机制是什么

**`RerankRequest` 是 flashrank 里唯一的数据结构类，定义在 `Ranker.py` 的第 15–25 行**，**它甚至没有数据类装饰器**——就是一个手写的 `__init__`：

```python
class RerankRequest:
    def __init__(self, query: Optional[str] = None,
                 passages: Optional[List[Dict[str, Any]]] = None):
        self.query: Optional[str] = query
        self.passages: List[Dict[str, Any]] = passages if passages is not None else []
```

**两个字段的类型标注很讲究：`query` 是 `Optional[str]`，`passages` 是 `List[Dict[str, Any]]`。** 查询文本可以是 `None`——因为重排的语义是「给定查询，判断每个 passage 的相关性」，查询为空在类型层面没有被拒绝；`passages` 则是「字典列表」而非某个自定义 `Passage` 类。**README 的例子里 passage 带 `id`、`text`、`meta` 三个键，但类定义只承诺 `Dict[str, Any]`——结构完全由调用方决定**。

**docstring 把意图写得很直白**：「Represents a reranking request with a query and a list of passages.」，attributes 段落分别列 `query (Optional[str]): The query for which the passages need to be reranked.` 与 `passages (List[Dict[str, Any]]): The list of passages to be reranked.`。**这是「请求对象只做载体，不做校验」的典型——类里没有任何 assert / raise，也没有对 passage 键的检查**。

**第二个关键点是缺省值 `passages if passages is not None else []`。** 它把「没传 passages」归一成空列表，而不是 `None`。**这样下游 `rerank` 里 `len(passages)`、`for passage in passages`、`passages.sort(...)` 都可以无脑调用，不必到处判空**。

## 怎么实现的

**构造阶段只有两次赋值，没有计算。** `self.query = query` 直接保存引用；`self.passages = passages if passages is not None else []` 做一次「None → 空列表」的归一。**注意这里没有深拷贝**——传进来的列表对象被直接持有，后面 `rerank` 对 passage dict 写 `score`、对列表 `sort`，都会反映到调用方原来的对象上。

**消费阶段在 `Ranker.rerank`（第 178 行起）。** 方法开头就把两个字段取出来：

```python
query = request.query
passages = request.passages
```

之后所有逻辑都只围绕这两个局部变量展开：**pairwise 分支用 `passage["text"]` 拼 `(query, passage_text)` 对；listwise 分支用 `query` 填提示词模板、用 `passage["text"]` 拼 `[rank+1] ...` 消息**。两个分支都没有回头去读 `request`，说明 `RerankRequest` 是纯输入载体，不被推理过程修改。

**`meta` 与 `id` 字段全程不被读取，但会被原样带回。** README 的输出示例里，每个 score 写回后的 dict 仍保留 `id` 和 `meta`——**因为 `rerank` 直接在原 passage dict 上加键，而不是构造新 dict**。这正是「`Dict[str, Any]` 而非强类型类」的用意：调用方挂什么元数据，输出就带什么元数据。

**边界处理集中在 `passages` 的缺省值上。** 若调用方写 `RerankRequest(query="q")`，`passages` 是 `[]`；pairwise 分支会 `encode_batch([])` 得到空数组，`scores` 为空，`for score, passage in zip(...)` 不执行，`passages.sort()` 对空列表无操作，返回 `[]`。**listwise 分支同理：`num_of_passages = 0`，`result_map` 为空，LLM 仍会被调用一次**——这是「轻量载体不设防」带来的一个小陷阱，但源码里确实没有针对空列表的短路。

## 关键取舍

**源码事实：** `flashrank/Ranker.py`（250 行）的 `RerankRequest`（15–25 行）用 `Optional[str] = None` 与 `Optional[List[Dict[str, Any]]] = None` 两个缺省参数，docstring 写「Represents a reranking request with a query and a list of passages」，构造体是 `self.passages = passages if passages is not None else []`，没有任何校验语句。`rerank`（178 行起）开头 `query = request.query`、`passages = request.passages`，之后只读 `passage["text"]`。

**架构推论：** 「无校验的 dict 载体」把 schema 定义权交给调用方，接入成本几乎为零——任何上游检索结果都能直接喂进来。

**架构推论：** 「None → 空列表」是唯一一处防御，把空输入的语义固定下来，避免下游 `len()` / `sort()` 崩在 `None` 上。

**架构推论：** 「不拷贝直接持有」意味着 `rerank` 会就地改调用方的列表（写 `score`、重排序），调用方若复用同一批 passage 对象需要注意副作用。

**架构推论：** 「用 dict 而非自定义 Passage 类」牺牲了字段约束，换来元数据透传——`id` / `meta` 等任意键都能原样带出。

**而有一处主核明显更强：** 主核用 `TupleDesc`/`HeapTuple` 给每一行强类型约束，类型错配在解析阶段就被拦；flashrank 的 passage 只有运行时 `passage["text"]` 一处硬取，**缺键要等到推理时才抛 `KeyError`**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `flashrank/Ranker.py` | `RerankRequest` | 请求类（15–25 行） |
| `flashrank/Ranker.py` | `query` | 查询文本字段 |
| `flashrank/Ranker.py` | `passages` | passage 列表字段，缺省 `[]` |

## 参考

- [flashrank 源码仓库](https://github.com/PrithivirajDamodaran/FlashRank)
- [flashrank 源码：flashrank/Ranker.py](https://github.com/PrithivirajDamodaran/FlashRank/blob/main/flashrank/Ranker.py)
- [RAG 重排综述（arXiv:2309.01431）](https://arxiv.org/abs/2309.01431)

## 与主核 / AI 的关系

**与主核同构的点：`RerankRequest` 相当于主核查询路径的「参数对象」。** 主核里 `query/` 层把 SQL 解析结果整理成 `Query` / `PlannedStmt` 再往执行层传，flashrank 则用只有 `query` + `passages` 两个字段的 `RerankRequest` 把「查什么、重排谁」打包。差别在于：PG 的 `PlannedStmt` 携带 `paramListInfo`、`queryId`、`commandType` 等完整上下文，而 `RerankRequest` 只带最小二元组。

**`passages` 是 `List[Dict[str, Any]]` 而非强类型对象。** 主核对 tuples 用 `TupleDesc` + `HeapTuple` 的强类型约束（每一列有 `atttypid`、`attlen`、`attbyval`），任何类型错配在 `coerce_to_target_type` 阶段就会被拦；flashrank 的 passage dict 完全靠约定——`rerank` 只硬取 `passage["text"]`，其余 `id` / `meta` 字段原样带回。这换来极低的接入成本，但把字段校验责任推给调用方。

**`passages` 缺省 `[]` 的写法对应 PG 的空结果集语义。** PG 里 `heap_getnext` 扫完返回 NULL 时执行器自然收束，flashrank 里 `passages if passages is not None else []` 让空请求进入 `rerank` 后得到空输出而不是异常——**「空输入不报错」是轻量库的常态，但主核会用 `SELECT ... WHERE false` 的 plan 明确表达空集**。

**可变对象直接引用：** `RerankRequest.__init__` 把传进来的 `passages` 直接赋给 `self.passages`，不做拷贝；`rerank` 又直接在原 dict 上写 `passage["score"]` 并 `passages.sort(...)`。**这等于主核里对 `HeapTuple` 内存的就地修改**——低成本、零拷贝，但调用方传入的列表会被重排和加字段，这在主核里会由 MVCC 快照与 tuple 可见性规则严格隔离。

对 agent 工程最直接的价值有五条。其一，**请求载体要极小**：只保留真正参与计算的字段，其余元数据由调用方挂。其二，**缺省值用空容器而非 None**：避免下游到处判空。其三，**强类型换灵活度要有意识**：dict 入口降低接入成本，但要在边界层校验必需键。其四，**就地修改要写进契约**：如果 API 会改传入对象，必须在文档里说清。其五，**空输入要有明确定义**：空 passages 返回空结果比抛异常更适合检索管线。
