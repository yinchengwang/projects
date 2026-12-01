---
project: llama-factory
feature: mm-plugin
title: 多模态插件
page_type: feature
schema_version: 1
refs:
  - path: src/llamafactory/data/mm_plugin.py
    symbols: [MMPluginMixin, BasePlugin, register_mm_plugin, get_mm_plugin]
---
## 一句话职责

把十几种视觉/音频模型各自的图片/视频 token 插入与输入构造逻辑，隔离到一个个插件类里。

## 机制是什么

**多模态模型的核心差异是「图片/视频/音频怎么变成 token 插进文本序列」**——**LLaVA 用 `<image>` 占位符，InternVL 用不同的 token 展开规则，Qwen-VL 又不一样**。

**如果把这些差异塞进主流程，会有十几个 if 分支**。**LlamaFactory 的做法是「每种模型一个插件类」**：**`LlavaPlugin` / `InternVLPlugin` / `KimiVLPlugin` / `Gemma3Plugin` / `PixtralPlugin` …**（**十余个**）。

**核心抽象**：

- **`MMPluginMixin`**：**混入类**，**提供共享的图片/视频/音频处理能力**（**`_make_batched_images` 等**）；
- **`BasePlugin`**：**插件基类**；
- **`register_mm_plugin(name, plugin_class)`**：**注册表**；
- **`get_mm_plugin(name, ...)`**：**按名字取插件**。

**「注册表 + 插件基类 + 共享 mixin」是「策略模式 + 模板方法」的经典组合**。

**第二个要点是「重复注册要报错」**——**`if name in PLUGINS: raise ValueError(f"Multimodal plugin {name} already exists.")`**。**「静默覆盖会让调试变噩梦」**。

**第三个要点是「找不到插件要报错」**——**`if name not in PLUGINS: raise ValueError(f"Multimodal plugin '{name}' not found.")`**。**「明确的失败」**。

## 怎么实现的

**`register_mm_plugin` 与 `get_mm_plugin`**：

```python
def register_mm_plugin(name: str, plugin_class: type["BasePlugin"]) -> None:
    r"""Register a multimodal plugin."""
    if name in PLUGINS:
        raise ValueError(f"Multimodal plugin {name} already exists.")
    PLUGINS[name] = plugin_class


def get_mm_plugin(name: str, image_token=None, video_token=None, audio_token=None, **kwargs):
    r"""Get plugin for multimodal inputs."""
    if name not in PLUGINS:
        raise ValueError(f"Multimodal plugin `{name}` not found.")
    return PLUGINS[name](image_token, video_token, audio_token, **kwargs)
```

**三件事**：

1. **注册时拒绝重名**；
2. **获取时拒绝不存在**；
3. **实例化时传入三种模态 token + 任意额外参数**。

**「`**kwargs` 让插件有各自的配置」**——**统一接口 + 灵活参数**。

**`mm_plugin.py` 有 3502 行**——**这是整个项目最大的文件之一**。**十余个插件类 + 共享 mixin**。**「文件大是因为模态种类多，每类都要自己的插入逻辑」**——**这是合理的规模**，**但也是维护负担**。

**方法名揭示共享逻辑**：

- **`_get_paligemma_token_type_ids` / `_get_gemma3_token_type_ids`**：**某些模型需要特殊的 token type id**；
- **`_make_batched_images`**：**图片批处理**；
- **`register_mm_plugin` / `get_mm_plugin`**：**注册表**。

**「token type id 的特殊处理放进插件」**——**「模型特有逻辑不污染主流程」**。

## 关键取舍

**源码事实：** `src/llamafactory/data/mm_plugin.py`（3502 行）定义 `class MMPluginMixin` / `BasePlugin` / `MossVLPlugin` / `ErnieVLPlugin` / `Gemma3Plugin` / `Gemma3nPlugin` / `Gemma4Plugin` / `InternVLPlugin` / `KimiVLPlugin` / `Llama4Plugin` / `LlavaPlugin` / `LlavaNextPlugin` / `LlavaNextVideoPlugin` / `MiniCPMVPlugin` / `MiniCPMV4_6Plugin` / `MllamaPlugin` / `PaliGemmaPlugin` / `PixtralPlugin` 等十余个插件；`def register_mm_plugin(name, plugin_class)`（「if name in PLUGINS: raise ValueError(f"Multimodal plugin {name} already exists.")」）、`def get_mm_plugin(name, image_token=None, video_token=None, audio_token=None, **kwargs)`（「if name not in PLUGINS: raise ValueError(...)」）。

**架构推论：** 「注册表 + 插件基类 + 共享 mixin」是**「策略模式 + 模板方法」**。**与主核的 SPI、TE 的 Protocol 是同一族抽象**。

**架构推论：** 「重复注册报错」是**「静默覆盖是调试噩梦」**。**与主核的「重复定义报错」、TE 的「key 已存在报错」是同一纪律**。

**架构推论：** 「3502 行因模态种类多而大」是**「领域复杂度真实存在」**。**这不是坏味道，而是「模态差异无法无损压缩」的反映**。

**架构推论：** 「特殊 token type id 放进插件」是**「模型特有逻辑不污染主流程」**。**这是插件架构的核心价值**。

**而有一处主核明显更强：「插件注册要能被枚举与检查」。** **PG 的 `pg_am` / `pg_extension` 是可查询的系统表**，**能看「装了哪些插件、什么版本」**；**LlamaFactory 的 `PLUGINS` 是 Python 字典**，**没有对外查询能力**。

对 agent 工程最直接的价值有五条。其一，**「策略模式 + 模板方法」**：agent 的多后端用注册表 + 基类 + mixin。其二，**「重复注册要报错」**：agent 的工具注册要拒绝重名。其三，**「领域复杂度无法无损压缩时要隔离」**：agent 的复杂性要封装在插件里。其四，**「特有逻辑不污染主流程」**：agent 的适配逻辑要放进插件。其五，**「插件注册要能被枚举」**：agent 的工具体系要能列出已注册项。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/llamafactory/data/mm_plugin.py` | `MMPluginMixin` | 共享多模态处理混入类 |
| `src/llamafactory/data/mm_plugin.py` | `BasePlugin` | 插件基类 |
| `src/llamafactory/data/mm_plugin.py` | `register_mm_plugin` | 注册表（拒绝重名） |
| `src/llamafactory/data/mm_plugin.py` | `get_mm_plugin` | 按名取插件（拒绝不存在） |
| `src/llamafactory/data/mm_plugin.py` | `LlavaPlugin` / `InternVLPlugin` 等 | 十余个模型插件 |
| `src/llamafactory/data/mm_plugin.py` | `_make_batched_images` | 共享图片批处理 |
| `src/llamafactory/data/mm_plugin.py` | `_get_gemma3_token_type_ids` 等 | 模型特有的 token type 处理 |

## 参考

- [LlamaFactory 源码仓库](https://github.com/hiyouga/LlamaFactory)
- [LlamaFactory 源码：src/llamafactory/data/mm_plugin.py](https://github.com/hiyouga/LlamaFactory/blob/main/src/llamafactory/data/mm_plugin.py)
- [LLaVA 论文（arXiv:2304.08485）](https://arxiv.org/abs/2304.08485)
- [PostgreSQL `pg_extension` 文档](https://www.postgresql.org/docs/current/catalog-pg-extension.html)

## 与主核 / AI 的关系

LlamaFactory 的多模态插件与主核（多模态数据库内核）在「**多种模态/多种格式怎么在一个统一框架里共存**」这个问题上同构——**而主核的 SPI 与模态层是最直接的对照**。

**「注册表 + 插件基类 + mixin」在主核里有极其精确的对应：PostgreSQL 的 `pg_am`（访问方法注册表）+ `TableAmRoutine`（函数指针表）。** **每种模态/访问方法注册自己的实现**，**共享执行器骨架**——**这是主核「模态之间禁互相 include、通过 SPI 隔离」的成熟形态**。

**「十余个插件、3502 行」在主核里有精确对应：主核的 modalities/ 目录。** **文本、向量、图、全文各有自己的处理逻辑**，**文件规模大是因为「模态差异无法无损压缩」**——**这是领域复杂度的真实反映，不是坏味道**。

**「重复注册报错」在主核里有精确对应：PG 的 `CREATE EXTENSION` 重复创建报错。** **「静默覆盖是调试噩梦」**——**两边都选择明确失败**。

**「token type id 放进插件」在主核里有精确对应：PG 的每个 AM 自己的 `amgettuple` 实现。** **索引特有的逻辑放进 AM，不进通用扫描节点**——**「特有逻辑不污染主流程」**。

**「插件要能被枚举」在主核里有教科书级对应：PG 的 `pg_extension` / `pg_am` 系统表。** **`SELECT * FROM pg_extension` 能看装了什么**；**LlamaFactory 的 `PLUGINS` 字典没有对外查询**——**这是差距**。

**对 agent 的启示非常直接**：**agent 若有多模态能力（文本/图片/音频工具），**每种模态一个插件、共享骨架、注册表管理**，**并且「装了哪些模态插件」必须能被列出**——**这与主核的多模态架构完全一致**。

对 agent 工程最直接的价值有五条。其一，**「策略模式 + 模板方法」**：agent 的多后端用注册表 + 基类 + mixin。其二，**「重复注册要报错」**：agent 的工具注册要拒绝重名。其三，**「领域复杂度无法无损压缩时要隔离」**：agent 的复杂性要封装在插件里。其四，**「特有逻辑不污染主流程」**：agent 的适配逻辑要放进插件。其五，**「插件注册要能被枚举」**：agent 的工具体系要能列出已注册项。**
