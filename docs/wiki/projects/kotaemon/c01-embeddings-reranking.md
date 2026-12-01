---
project: kotaemon
feature: embeddings-reranking
title: 嵌入与重排抽象
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/embeddings/base.py
    symbols: [BaseEmbeddings]
  - path: libs/kotaemon/kotaemon/rerankings/base.py
    symbols: [BaseReranking]
---
## 一句话职责

用两个极小的基类定义「文本 → 向量」与「文档列表 → 排序后列表」的接口，让具体实现可替换。

## 机制是什么

**RAG 里有两个必须可替换的模型环节：嵌入（embedding）与重排（reranking）**。**供应商很多（OpenAI / 本地模型 / Cohere / BGE…），**不能让主流程绑定某一家**。

**kotaemon 的做法是「两个极小的抽象基类」**：

- **`BaseEmbeddings`**：**输入文本或 Document，输出 `DocumentWithEmbedding`**；
- **`BaseReranking`**：**输入文档列表 + query，输出重排后的文档列表**。

**「接口极小」让「接入一个新供应商」只需实现一两个方法**。

**第二个要点是「同步/异步双接口」**——**`invoke` / `ainvoke` 成对**。**这是 LLM 应用的现实需求**（**Web 服务要异步**）。

**第三个要点是「输入归一化」**——**`prepare_input` 把 `str` / `Document` / list 统一转成 `list[Document]`**。**「统一入口接受多种输入形态」**。

## 怎么实现的

**`BaseEmbeddings`**：

```python
class BaseEmbeddings(BaseComponent):
    def run(self, text, *args, **kwargs) -> list[DocumentWithEmbedding]:
        return self.invoke(text, *args, **kwargs)

    def invoke(self, text, *args, **kwargs) -> list[DocumentWithEmbedding]:
        raise NotImplementedError

    async def ainvoke(self, text, *args, **kwargs) -> list[DocumentWithEmbedding]:
        raise NotImplementedError

    def prepare_input(self, text):
        if isinstance(text, (str, Document)):
            return [Document(content=text)]
        elif isinstance(text, list):
            return [Document(content=_) for _ in text]
        return text
```

**四层**：**`run`（统一入口）→ `invoke`（同步实现）/`ainvoke`（异步实现）→ `prepare_input`（输入归一化）**。

**「`run` 直接转发到 `invoke`」**——**`BaseComponent` 的约定入口**，**具体实现只需覆盖 `invoke`**。

**`prepare_input` 的三分支**：**单个 str/Document 包成列表、list 逐项包成 Document、已经是 list[Document] 直接返回**。**「幂等的输入归一化」**。

**`BaseReranking` 极简（13 行）**：

```python
class BaseReranking(BaseComponent):
    @abstractmethod
    def run(self, documents: list[Document], query: str) -> list[Document]:
        """Main method to transform list of documents (re-ranking, filtering, etc)"""
        ...
```

**一个抽象方法**——**docstring 说「re-ranking, filtering, etc」**，**说明「过滤」也算重排的一种**。**「用同一个接口覆盖相关操作」**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/embeddings/base.py`（29 行）定义 `class BaseEmbeddings(BaseComponent)`（`run` 转发到 `invoke`，`invoke` / `ainvoke` 抛 `NotImplementedError`，`prepare_input` 把 str/Document/list 归一化成 `list[Document]`）；`libs/kotaemon/kotaemon/rerankings/base.py`（13 行）定义 `class BaseReranking(BaseComponent)`（抽象方法 `run(documents, query) -> list[Document]`，docstring「Main method to transform list of documents (re-ranking, filtering, etc)」）。

**架构推论：** 「极小接口」是**「抽象要薄到只表达本质」**。**嵌入本质就是「文本→向量」，重排本质就是「文档列表→排序列表」**。

**架构推论：** 「同步/异步双接口」是**「Web 服务的现实需求」**。**但两个方法都要实现，增加了供应商接入成本**——**这是必要的代价**。

**架构推论：** 「输入归一化幂等」是**「接口要宽容」**。**接受多种输入、统一内部表示**——**与 LlamaFactory 的 converter 是同一纪律**。

**架构推论：** 「过滤也算重排」是**「用同一接口覆盖相关操作」**。**减少接口数量**。

**而有一处主核明显更强：「模型能力要能被探测与限制」。** **kotaemon 的基类不表达「这个嵌入模型支持多少维、什么语言」**；**TE 的能力探测返回 `(bool, str)`**——**「能力要可查询」是更成熟的形态**。

对 agent 工程最直接的价值有五条。其一，**「抽象要薄到只表达本质」**：agent 的工具接口只定义核心方法。其二，**「同步/异步双接口」**：agent 的工具要支持两种调用。其三，**「输入归一化要幂等」**：agent 的工具要接受多种输入形态。其四，**「相关操作共用一个接口」**：agent 的过滤与排序可统一。其五，**「能力要能被探测」**：agent 的工具能力要可查询。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/embeddings/base.py` | `BaseEmbeddings` | 嵌入模型基类（29 行） |
| `libs/kotaemon/kotaemon/embeddings/base.py` | `invoke` / `ainvoke` | 同步与异步接口 |
| `libs/kotaemon/kotaemon/embeddings/base.py` | `prepare_input` | 输入归一化（幂等） |
| `libs/kotaemon/kotaemon/rerankings/base.py` | `BaseReranking` | 重排/过滤基类（13 行） |
| `libs/kotaemon/kotaemon/rerankings/base.py` | `run` | 重排抽象方法 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/embeddings/base.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/embeddings/base.py)
- [RAG 重排综述（arXiv:2309.01431）](https://arxiv.org/abs/2309.01431)
- [Transformer Engine 能力探测设计](https://github.com/NVIDIA/TransformerEngine)

## 与主核 / AI 的关系

kotaemon 的模型抽象与主核（多模态数据库内核）在「**用极小接口让多种实现可替换**」这个问题上同构。

**「极小接口」在主核里有极其精确的对应：PostgreSQL 的 `TableAmRoutine` 与 `IndexAmRoutine`。** **PG 的访问方法接口虽然函数不少，但每个函数职责单一**——**「接口表达本质操作，不掺入实现细节」**。

**「同步/异步双接口」在主核里有精确对应：PG 的 `libpq` 同步 API 与 `libpq` 的 async API（`PQsendQuery` / `PQgetResult`）**——**「同一能力两种调用形态」**。

**「输入归一化幂等」在主核里有精确对应：PG 的 `Datum` 与 `coerce_to_target_type`。** **PG 接受多种输入类型并归一到目标类型**，**已经是目标类型就直接返回**——**「幂等归一化」**。

**「过滤也算重排」在主核里有精确对应：PG 的 `WHERE` 与 `ORDER BY` 在 planner 里都是「对候选集的变换」**——**「相关操作共用框架」**。

**「能力要能被探测」在主核里有精确对应：PG 的 `pg_am` 的 `amcanorder` / `amcanorderbyop` 等能力标志**——**planner 据此判断「这个索引能不能支持 ORDER BY」**。**kotaemon 的基类没有能力标志**——**这是差距**。

对 agent 工程最直接的价值有五条。其一，**「抽象要薄到只表达本质」**：agent 的工具接口只定义核心方法。其二，**「同步/异步双接口」**：agent 的工具要支持两种调用。其三，**「输入归一化要幂等」**：agent 的工具要接受多种输入形态。其四，**「相关操作共用一个接口」**：agent 的过滤与排序可统一。其五，**「能力要能被探测」**：agent 的工具能力要可查询。**
