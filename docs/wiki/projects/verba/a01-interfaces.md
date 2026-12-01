---
project: verba
feature: interfaces
title: 组件接口与能力探测
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/interfaces.py
    symbols: [VerbaComponent, Reader, Embedding, Chunker, Retriever, Generator]
---
## 一句话职责

定义 Reader/Embedding/Chunker/Retriever/Generator 五种组件的基类，并把「组件能不能用」做成一等元数据。

## 机制是什么

**Verba 是一个「组件目录式」的 RAG UI**——**用户可以在界面上挑「用哪个 reader、哪个 chunker、哪个 embedder」**。**要做到这一点，系统必须知道每个组件的「能力元数据」**。

**`VerbaComponent` 是基类**，**它定义了六个元数据字段**：

- **`name`**：**组件名**；
- **`requires_env`**：**需要的环境变量列表**（**比如 API key**）；
- **`requires_library`**：**需要的 Python 库列表**；
- **`description`**：**描述**；
- **`config`**：**配置 schema**（**每个配置项是一个 `InputConfig`**）；
- **`type`**：**组件类型**。

**核心方法是 `get_meta()` 与 `check_available()`**：

- **`check_available(envs, libs)`**：**检查「当前环境是否满足这个组件的所有依赖」**；
- **`get_meta(...)`**：**返回完整元数据，其中 `available` 字段就是 `check_available()` 的结果**。

**「能力探测是一等公民」是本项目的最大特色**——**前端直接根据 `available` 决定组件是否可选**，**而不是让用户选了之后运行时才报错**。

**第二个要点是「配置也是元数据」**——**`config` 里的每个 `InputConfig` 被 `model_dump()` 序列化进 meta**，**前端据此渲染配置表单**。**「配置 schema 由组件自己声明」**。

## 怎么实现的

**`VerbaComponent` 的元数据与能力检查**：

```python
class VerbaComponent:
    """
    Base Class for Verba Readers, Chunkers, Embedders, Retrievers, and Generators.
    """
    def __init__(self):
        self.name = ""
        self.requires_env = []
        self.requires_library = []
        self.description = ""
        self.config = {}
        self.type = ""

    def get_meta(self, envs, libs) -> dict:
        if len(self.config) > 0:
            config = {_c: self.config[_c].model_dump() for _c in self.config}
        else:
            config = {}
        return {
            "name": self.name, "variables": self.requires_env,
            "library": self.requires_library, "description": self.description,
            "type": self.type, "config": config,
            "available": self.check_available(envs, libs),
        }

    def check_available(self, envs, libs) -> bool:
        if self.requires_env:
            for _env in self.requires_env:
                if _env not in envs or not envs.get(_env, False):
                    return False
        if self.requires_library:
            for _lib in self.requires_library:
                if _lib not in libs or not libs.get(_lib, False):
                    return False
        return True
```

**三个关键点**：

1. **`config` 用 `model_dump()` 序列化**：**每个配置项是 pydantic 模型**，**dump 成 JSON dict 给前端**；
2. **`check_available` 双列表检查**：**环境变量 + Python 库**，**任一缺失就返回 False**；
3. **`available` 塞进 `get_meta()`**：**能力探测结果随元数据一起返回**，**前端一次请求就能知道「哪些能选」**。

**五种组件接口都继承 `VerbaComponent`**：**`Reader` / `Embedding` / `Chunker` / `Retriever` / `Generator`**。**每种接口再加自己的方法**（**如 `Reader.load()` 抛 NotImplementedError**）。

**「接口 + 能力元数据」的组合让「组件目录」成为可能**——**这是插件系统要考虑「用户可见性」时的标准做法**。

## 关键取舍

**源码事实：** `goldenverba/components/interfaces.py`（199 行）定义 `class VerbaComponent`（docstring「Base Class for Verba Readers, Chunkers, Embedders, Retrievers, and Generators」，字段 `name` / `requires_env` / `requires_library` / `description` / `config` / `type`，方法 `get_meta(envs, libs)` 返回含 `name` / `variables` / `library` / `description` / `type` / `config`（`self.config[_c].model_dump()`）/ `available` 的 dict，`check_available(envs, libs)` 逐个检查 env 与 lib，缺失即 False）以及 `Reader` / `Embedding` / `Chunker` / `Retriever` / `Generator` 五个子类（`Reader` 的 `type="FILE"`、`extension` 默认列表、`load()` 抛 NotImplementedError）。

**架构推论：** 「能力探测是一等元数据」是**「让用户可选之前先知道能不能用」**。**与 TE 的 `is_*_available()` 返回 `(bool, str)` 是同一纪律**，**但 Verba 更进一步——把探测结果塞进组件目录，前端直接消费**。

**架构推论：** 「配置 schema 由组件声明并序列化」是**「配置表单自动生成」**。**前端不用为每个组件写表单**。

**架构推论：** 「环境变量 + 库双检查」是**「依赖要显式声明」**。**这与主核的 `check_deps.sh` 依赖门禁是同一纪律**。

**架构推论：** 「五种组件继承同一基类」是**「统一组件模型」**。**与 kotaemon 的 `BaseComponent` 是同一思想**。

**而有一处主核明显更强：「能力探测要给出原因」。** **TE 的 `is_*_available()` 返回 `(bool, str)`，str 解释「为什么不可用」**；**Verba 的 `check_available()` 只返回 bool**——**「缺哪个库/变量」前端知道（因为有 `variables`/`library` 列表），但不直接说明缺哪个**。

对 agent 工程最直接的价值有五条。其一，**「能力探测是一等元数据」**：agent 的工具目录要标注是否可用。其二，**「配置 schema 由组件声明」**：agent 的工具配置要自动生成表单。其三，**「依赖要显式声明」**：agent 的组件要列出所需环境。其四，**「统一组件模型」**：agent 的多种能力用同一基类。其五，**「能力探测要给出原因」**：agent 的可用性检查要说明缺什么。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/interfaces.py` | `VerbaComponent` | 组件基类（199 行） |
| `goldenverba/components/interfaces.py` | `get_meta` | 元数据 + available 一并返回 |
| `goldenverba/components/interfaces.py` | `check_available` | 环境变量 + 库双检查 |
| `goldenverba/components/interfaces.py` | `Reader` / `Embedding` / `Chunker` | 三种组件接口 |
| `goldenverba/components/interfaces.py` | `Retriever` / `Generator` | 另两种组件接口 |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/interfaces.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/interfaces.py)
- [Transformer Engine 能力探测设计](https://github.com/NVIDIA/TransformerEngine)
- [主数据库内核依赖门禁 `engine/db/tools/check_deps.sh`](https://github.com/yinchengwang/projects)

## 与主核 / AI 的关系

Verba 的组件接口与主核（多模态数据库内核）在「**扩展点的能力要能被声明与检查**」这个问题上同构。

**「能力探测是一等元数据」在主核里有极其精确的对应：PostgreSQL 的 `pg_am` 能力标志（`amcanorder` / `amcanorderbyop` / `amcanreturn`）。** **PG 在 `pg_am` 里声明「这个访问方法支持什么」**，**planner 据此判断能否用于 `ORDER BY` / index-only scan**——**「能力随组件一起注册」**。

**「配置 schema 由组件声明并序列化」在主核里有精确对应：PG 的 `reloptions` 与 AM 的 options 解析函数（`amoptions`）**——**「每种访问方法自己定义支持的参数」**。

**「环境变量 + 库双检查」在主核里有极其精确的对应：`engine/db/tools/check_deps.sh` 依赖方向门禁。** **主核用脚本强制「L0 不依赖任何层、L1 只依赖 common」**，**Verba 用运行时检查强制「组件依赖的环境与库都在」**——**「依赖要显式声明并检查」**。

**「统一组件模型」在主核里有精确对应：PG 的 `Node` 结构与 `TableAmRoutine`**——**所有扩展点共享一套结构**。

**「能力探测要给出原因」在主核里有教科书级对应：PG 的错误码与 `pg_settings.source`。** **PG 不只说「不行」，还说「为什么不行、当前值来自哪」**——**Verba 只返回 bool**。

对 agent 工程最直接的价值有五条。其一，**「能力探测是一等元数据」**：agent 的工具目录要标注是否可用。其二，**「配置 schema 由组件声明」**：agent 的工具配置要自动生成表单。其三，**「依赖要显式声明」**：agent 的组件要列出所需环境。其四，**「统一组件模型」**：agent 的多种能力用同一基类。其五，**「能力探测要给出原因」**：agent 的可用性检查要说明缺什么。**
