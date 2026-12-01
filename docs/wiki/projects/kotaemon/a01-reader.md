---
project: kotaemon
feature: reader
title: 文档读取器
page_type: feature
schema_version: 1
refs:
  - path: libs/kotaemon/kotaemon/loaders/base.py
    symbols: [BaseReader, AutoReader, LIReaderMixin]
---
## 一句话职责

把 PDF / Word / 网页等多种格式的文件读成统一的 `Document` 对象，屏蔽各格式解析器的差异。

## 机制是什么

**RAG 的第一步是「把各种格式的文件变成文本」**——**PDF、DOCX、HTML、图片各有各的解析器**。**如果每种格式在主流程里写一个分支，会爆炸**。

**kotaemon 的做法是「Reader 抽象 + 自动发现」**：

- **`BaseReader`**：**所有 reader 的基类**；
- **`AutoReader`**：**按 reader_type 字符串或类自动选择底层解析器**；
- **`LIReaderMixin`**：**复用 LlamaIndex 的 reader 生态**。

**第二个要点是「直接导入优先于下载」**——**`AutoReader.__init__` 的 docstring 说明**：

> When a string is given, first attempts a direct import from `llama_index.readers.file` (works in uv/pip-less venvs where the package is already installed). Falls back to the deprecated `download_loader` only if the direct import fails.

**「先尝试直接 import，失败才用已弃用的 download_loader」**——**因为 `download_loader` 有 pip 安装副作用**，**在没有 pip 的 uv 虚拟环境里会失败**。

**这是「兼容层要有明确的降级路径」的实务做法**：**新路径优先、旧路径兜底、注释说明为什么**。

**第三个要点是「统一 Document 类型」**——**`load_data` 把 LlamaIndex 的 Document 转成 kotaemon 自己的 Document**（`Document.from_dict(doc.to_dict())`）。**「用转换而非直接用第三方类型」让上层不依赖 LlamaIndex 的具体类**。

## 怎么实现的

**`AutoReader.__init__` 的两级查找**：

```python
def __init__(self, reader_type: Union[str, Type["LIBaseReader"]]) -> None:
    import importlib
    if isinstance(reader_type, str):
        # Try direct import first — avoids pip-install side-effect of
        # download_loader, which fails in venvs without pip (e.g. uv).
        try:
            module = importlib.import_module("llama_index.readers.file")
            reader_cls = getattr(module, reader_type)
            self._reader = reader_cls()
        except (ImportError, AttributeError):
            from llama_index.core import download_loader
            self._reader = download_loader(reader_type)()
    else:
        self._reader = reader_type()
    super().__init__()
```

**三个分支**：

1. **字符串 + 直接 import 成功**：**从 `llama_index.readers.file` 取类**；
2. **字符串 + 失败**：**退回 `download_loader`**（**已弃用但有兼容价值**）；
3. **直接传类**：**直接实例化**。

**「`except (ImportError, AttributeError)`」捕获两种失败**——**模块不存在 或 类不存在**。**「异常类型要精确」**。

**`load_data` 的类型转换**：

```python
documents = self._reader.load_data(file=file, **kwargs)
converted_documents = [Document.from_dict(doc.to_dict()) for doc in documents]
```

**「通过 dict 中转转换类型」**——**`to_dict()` → `from_dict()`**，**不直接依赖对方的内部结构**。**这是「用序列化格式作为转换中介」的技巧**，**对两边类型都解耦**。

## 关键取舍

**源码事实：** `libs/kotaemon/kotaemon/loaders/base.py`（99 行）定义 `class BaseReader(BaseComponent)`（「The base class for all readers」）、`class AutoReader(BaseReader)`（docstring「General auto reader for a variety of files. (based on llama-hub)」，构造里「first attempts a direct import from llama_index.readers.file…Falls back to the deprecated download_loader only if the direct import fails」，`except (ImportError, AttributeError)`）、`load_data`（`Document.from_dict(doc.to_dict())`）、`class LIReaderMixin`。

**架构推论：** 「新路径优先、旧路径兜底」是**「兼容层要有降级路径」**。**这与 TE 的「弃用 API 保留转发」是同一手法**，**但 kotaemon 更进一步——把降级原因（uv 环境无 pip）写进注释**。

**架构推论：** 「通过 dict 中转转换第三方类型」是**「用序列化格式解耦两边类型」**。**比直接访问对方内部字段稳健**，**代价是额外的序列化开销**（**对文档加载这一步可忽略**）。

**架构推论：** 「Reader 抽象屏蔽格式差异」是**「策略模式在数据接入层的应用」**。**与 LlamaFactory 的 converter、PG 的类型输入函数是同一族抽象**。

**而有一处主核明显更强：**「reader 的注册与能力要能被枚举」。**kotaemon 的 `AutoReader` 靠字符串动态 import，没有「列出所有支持的格式」的能力**；**PG 的 `pg_type` / `pg_am` 是可查询的系统表**。

对 agent 工程最直接的价值有五条。其一，**「新路径优先旧路径兜底」**：agent 的工具调用要有兼容降级。其二，**「用序列化格式解耦类型」**：agent 的跨组件数据交换用统一格式。其三，**「异常类型要精确」**：agent 的错误处理要区分失败原因。其四，**「Reader 抽象屏蔽格式差异」**：agent 的多源输入用统一接口。其五，**「能力要能被枚举」**：agent 的输入格式支持要能列出。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `libs/kotaemon/kotaemon/loaders/base.py` | `BaseReader` | 所有读取器的基类 |
| `libs/kotaemon/kotaemon/loaders/base.py` | `AutoReader` | 按字符串或类自动选择解析器 |
| `libs/kotaemon/kotaemon/loaders/base.py` | `__init__` 两级查找 | 直接 import 优先、download_loader 兜底 |
| `libs/kotaemon/kotaemon/loaders/base.py` | `load_data` | 第三方 Document → kotaemon Document |
| `libs/kotaemon/kotaemon/loaders/base.py` | `LIReaderMixin` | 复用 LlamaIndex reader 生态 |

## 参考

- [kotaemon 源码仓库](https://github.com/Cinnamon/kotaemon)
- [kotaemon 源码：libs/kotaemon/kotaemon/loaders/base.py](https://github.com/Cinnamon/kotaemon/blob/main/libs/kotaemon/kotaemon/loaders/base.py)
- [LlamaIndex Reader 文档](https://docs.llamaindex.ai/en/stable/api_reference/readers/)
- [PostgreSQL `pg_type` 文档](https://www.postgresql.org/docs/current/catalog-pg-type.html)

## 与主核 / AI 的关系

kotaemon 的文档读取器与主核（多模态数据库内核）在「**多种外部格式怎么归一成内部统一类型**」这个问题上同构。

**「Reader 抽象屏蔽格式差异」在主核里有极其精确的对应：PostgreSQL 的类型输入函数。** **PG 的 `COPY` 与 SQL 解析都通过统一的 `OidInputFunctionCall` 调用各类型的 `typinput`**，**不管输入是文本还是二进制**——**「统一接口 + 各格式自己实现」**。

**「通过 dict 中转转换第三方类型」在主核里有精确对应：PG 的逻辑备份（`pg_dump`）格式。** **`pg_dump` 把内部数据转成中立的 SQL/COPY 文本**，**`pg_restore` 再读回来**——**「用中立格式作为转换中介」让两边解耦**。

**「新路径优先旧路径兜底」在主核里有精确对应：PG 的 GUC 兼容处理。** **PG 遇到旧参数名会给 WARNING 并映射到新参数**——**「兼容旧行为但不推荐」**。

**「异常类型要精确」在主核里有教科书级对应：PG 的错误码体系。** **PG 用 `errcode(ERRCODE_UNDEFINED_TABLE)` 这样的五字符 SQLSTATE 精确区分错误**，**而不是笼统报错**。

**「reader 能力要能被枚举」在主核里有精确对应：PG 的 `pg_type` / `pg_am` 系统表。** **kotaemon 靠字符串动态 import，没有「列出支持格式」的能力**——**这是明确的差距**。

对 agent 工程最直接的价值有五条。其一，**「新路径优先旧路径兜底」**：agent 的工具调用要有兼容降级。其二，**「用序列化格式解耦类型」**：agent 的跨组件数据交换用统一格式。其三，**「异常类型要精确」**：agent 的错误处理要区分失败原因。其四，**「Reader 抽象屏蔽格式差异」**：agent 的多源输入用统一接口。其五，**「能力要能被枚举」**：agent 的输入格式支持要能列出。**
