---
project: lmdeploy
feature: input-process
title: 输入预处理
page_type: feature
schema_version: 1
refs:
  - path: lmdeploy/pytorch/engine/input_process.py
    symbols: [BaseModelInputProcessor, DefaultModelInputProcessor, PreprocessInputResult]
---

# 输入预处理

## 一句话职责

把「已 token 化的请求」变成「模型能吃的前向输入」：带上多模态数据、带上模型特有的元信息。

## 机制是什么

**注意这一层的位置很靠后。** 它的输入已经是 `input_ids: list[int]`——**tokenize 与提示词模板拼接都已经在别处完成了**。

**那它还做什么？**

**第一件事是「多模态数据的绑定」。** 一个多模态请求里除了 token 序列，还有图像、音频、视频这些**非文本数据**。**它们要被转成模型能用的张量**（图像要 patchify、缩放到特定尺寸、归一化；音频要重采样、转成频谱）。

**第二件事是「模型特有元信息」。** **每个模型家族对多模态的处理不一样**：

- **Qwen-VL** 的图像占多少个 token 是按「图像分辨率 ÷ patch 大小」算的，**算出来的结果要影响后续的 position id**；
- **LLaVA** 的图像 token 数量是固定的；
- **InternVL** 的动态分块（dynamic tiling）会决定图像被切成几块。

**这些「模型怎么理解一张图」的知识，必须在预处理阶段注入**。

**第三件事是「多模态占位符的展开」。** **提示词里的 `<image>` 这样的占位符，最终要被替换成 N 个具体的 token**——**而 N 取决于模型与图像尺寸**。**这意味着「tokenize 之后再展开」是有顺序要求的**：**占位符的展开会改变 token 序列的长度与位置**。

**这三点合起来，就是「把 token 序列 + 多模态数据，变成模型专属的输入结构」**。

## 怎么实现的

**这一层的代码非常薄——总共只有 44 行**，但结构清晰：

```python
TypeModelMetas = dict[str, Any]
InputMultiModalType = list[dict[str, Any]]


@dataclass
class PreprocessInputResult:
    """Results of preprocess input."""
    input_ids: list[int]
    input_multimodals: MultiModalInputs | None = None
    model_metas: TypeModelMetas | None = None


class BaseModelInputProcessor(ABC):
    """Processor of model inputs."""

    @abstractmethod
    def preprocess_input(self,
                         input_ids: list[int],
                         input_mms: InputMultiModalType = None,
                         **kwargs) -> PreprocessInputResult:
        """Preprocess input."""
        raise NotImplementedError('Not implemented.')
```

**`PreprocessInputResult` 的三个字段就是「输出的全部内容」**：

- **`input_ids`**：**token 序列本身**——**注意它可能被修改**（多模态占位符展开会让它变长）；
- **`input_multimodals`**：**转换后的多模态张量**；
- **`model_metas`**：**模型特有的元信息**——**类型是 `dict[str, Any]`，这意味着它是「每个模型自己定义」的**。

**「`model_metas` 用 `dict[str, Any]` 而不是具体的类型」是关键的解耦点**：**框架不知道每个模型需要什么元信息，所以让它是个开放字典**。**代价是「拼错了 key 不会报错，要到模型 forward 里才发现」**。

**`BaseModelInputProcessor` 只有一个抽象方法**，且**默认实现是一个「什么也不做」的直通**：

```python
class DefaultModelInputProcessor(BaseModelInputProcessor):
    """Default model input processor."""

    def preprocess_input(self,
                         input_ids: list[int],
                         input_mms: MultiModalInputs = None,
                         **kwargs) -> PreprocessInputResult:
        """Preprocess input."""
        return PreprocessInputResult(
            input_ids=input_ids,
            input_multimodals=input_mms,
        )
```

**注意默认实现把 `input_mms` 直接透传给 `input_multimodals`——它没有做任何张量转换**。**这说明「多模态数据的原始格式」与「模型要的格式」在默认情况下是一致的**——**大多数模型的多模态输入格式是统一的**（图像 → patch 张量、音频 → 频谱）。

**「薄抽象 + 厚默认实现」是这个层次的设计特色**。**与 lmdeploy 的 `OpsBackend`（厚抽象、强制实现一堆方法）形成鲜明对比**。

**`input_mms` 的类型注解有两处不一致**：

- **抽象方法签名写 `input_mms: InputMultiModalType = None`**（即 `list[dict[str, Any]]`）；
- **默认实现签名写 `input_mms: MultiModalInputs = None`**。

**这两个类型不一致是一个真实的小瑕疵**——**抽象方法承诺的类型与实现声明的类型不同**。**在 Python 里这不会被运行时拦住**，**但它会让类型检查器与阅读者困惑**。**「接口类型与实现类型不一致」是渐进式重构中常见的遗留**。

**`**kwargs` 的存在是为了「让子类能接收额外参数而不必改基类签名」**——**这是一个务实的扩展点**。

## 关键取舍

**源码事实：** `PreprocessInputResult` 是 dataclass，字段 `input_ids: list[int]` / `input_multimodals: MultiModalInputs | None = None` / `model_metas: TypeModelMetas | None = None`；`TypeModelMetas = dict[str, Any]`。

**源码事实：** `BaseModelInputProcessor` 是 ABC，只有一个抽象方法 `preprocess_input(input_ids, input_mms=InputMultiModalType, **kwargs)`，抛 `NotImplementedError('Not implemented.')`。

**源码事实：** `DefaultModelInputProcessor.preprocess_input` 把 `input_ids` 与 `input_mms` 直接透传，返回 `PreprocessInputResult(input_ids=input_ids, input_multimodals=input_mms)`——**未设置 `model_metas`**。

**源码事实：** 抽象方法把 `input_mms` 标为 `InputMultiModalType = list[dict[str, Any]]`，实现方法标为 `MultiModalInputs`——**两处类型标注不一致**。

**架构推论：** 「薄抽象」适合**「大多数模型不需要特殊处理」**的场景。**lmdeploy 支持的模型里，多模态是少数、纯文本是多数**——**为少数情况建一个重抽象会让多数情况写起来更麻烦**。**「默认实现是直通」是最省事的设计**。

**架构推论：** 「`model_metas` 用开放字典」是把「模型专属知识」外置的机制。**框架不可能知道 Qwen-VL 要多少 position id、LLaVA 的图像占几个 token**——**所以只能提供一个袋子让模型自己往里放**。**代价是「键名错误在编译期与框架层都发现不了」**。

**架构推论：** 「`input_ids` 在预处理后可能被修改」揭示了**「tokenize 与多模态展开是两步」**。**这与「tokenize 一次就定型」的直觉相反**——**但只有这样，图像占位符才能按实际图像尺寸展开**。**代价是「缓存前缀时要注意：展开后的前缀才是真正的前缀」**。

**架构推论：** 「抽象与实现的类型标注不一致」说明**这个抽象是逐步演进的**：**最初签名是 `list[dict]`，后来多模态类型被抽象成了 `MultiModalInputs`，但抽象方法的签名没跟上**。**这在 Python 里是安全的**（运行时 duck typing），**但它是「重构没做完」的痕迹**。

对 agent 工程最直接的价值有五条。其一，**「模型专属知识要外置」**：agent 若支持多种模型，**每种模型的特殊参数（多模态占位、位置编码偏移）要有自己的注入点**。其二，**「默认实现是直通」**：agent 的多数模型不需要特殊处理时，**别让它们都写一遍模板方法**。其三，**「tokenize 之后仍可能改 token 序列」**：agent 的工具结果注入、图片上传都要改 token 序列，**缓存键必须用最终序列**。其四，**「开放字典的代价」**：agent 的模型适配层若用开放字典传参，**必须有测试覆盖每个模型的键名**。其五，**「薄抽象 vs 厚抽象要看分布」**：agent 的框架层该薄还是厚，**取决于特例的比例**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `lmdeploy/pytorch/engine/input_process.py` | `PreprocessInputResult` | 预处理结果（token + 多模态 + 模型元信息） |
| `lmdeploy/pytorch/engine/input_process.py` | `BaseModelInputProcessor` | 预处理抽象基类 |
| `lmdeploy/pytorch/engine/input_process.py` | `BaseModelInputProcessor.preprocess_input` | 唯一抽象方法 |
| `lmdeploy/pytorch/engine/input_process.py` | `DefaultModelInputProcessor` | 默认直通实现 |
| `lmdeploy/pytorch/engine/input_process.py` | `TypeModelMetas` | 模型元信息的开放字典类型 |

## 参考

- [lmdeploy 源码仓库](https://github.com/InternLM/lmdeploy)
- [lmdeploy 源码：lmdeploy/pytorch/engine/input_process.py](https://github.com/InternLM/lmdeploy/blob/main/lmdeploy/pytorch/engine/input_process.py)
- [lmdeploy 文档：多模态推理](https://lmdeploy.readthedocs.io/en/latest/index.html)
- [Qwen2-VL 技术报告（arXiv:2409.12191）](https://arxiv.org/abs/2409.12191)

## 与主核 / AI 的关系

lmdeploy 的输入预处理与主核（多模态数据库内核）在「**同一段内容，因为消费者不同而要有不同形态**」这个问题上同构——**但两边对「消费者是谁」的判断恰好相反，这构成了一个有意思的对照**。

**「数据形态由消费者决定」在主核里是核心原则。** 主核是「多模态数据库内核」——**同一个库里可以有文本、图像、音频、视频**。**每种模态有自己的存储布局、索引类型、算子实现**。**「同一份用户输入，不同模态走不同的存储路径」在主核是根本性的**。

**但 lmdeploy 的这一层恰恰是「同一种输入，不同模型走不同的处理路径」**——**变的是消费者（模型），不是数据本身**。**「多模态输入」在 lmdeploy 里是统一的张量格式，在主核里是四种独立的模态体系**。

**这个差别导致了两层结构的不同**：

- **主核的模态分层是「往下的」**——**L4 modalities/ 层是独立的，模态之间禁互相 include**（见仓库的分层纪律），**因为它们的数据结构、索引、算子都不同**；
- **lmdeploy 的多模态处理是「往旁」的**——**`MultiModalInputs` 是一个统一的数据容器，具体模型在 `model_metas` 里放各自的差异**。

**「差异外置到字典」的代价两边不同。** 主核用**分层隔离**（编译期保证模态不互相依赖），lmdeploy 用**运行时字典**（编译期不管，靠模型自己填）。**编译期隔离更安全但更重；运行时字典更灵活但把正确性责任推给了模型作者**。

**「tokenize 之后 token 序列仍可能改变」在数据库里有个精确对应：主键的规范化。** PostgreSQL 的 `citext`（大小写不敏感文本类型）在**插入时**就把值规范化成小写存起来——**「存储的形态由后续的比较方式决定」**。lmdeploy 的多模态占位符展开是同一形态：**「最终存储的 token 序列由模型对图像的理解方式决定」**。

**但两者的一个关键差别在于「缓存键」。** PostgreSQL 的规范化在插入时完成，**所以索引与存储的内容是一致的**；**而 lmdeploy 的前缀缓存键必须是「展开后的 token 序列」**——**如果用展开前的序列做键，同一个前缀会算出不同的实际 token，导致缓存命中但结果不对**。**「规范化必须发生在缓存键计算之前」这是一条硬纪律**。

**「薄抽象适合特例占比低的场景」在主核里不成立。** 主核的多模态是**核心能力**，不是特例——**所以它必须建完整的分层**。**lmdeploy 的多模态是「锦上添花」**（纯文本仍是主力），**所以薄抽象就够**。**「抽象的厚度要匹配需求的普遍性」是一条通用原则**。

对 agent 工程最直接的价值有五条。其一，**「模型专属知识要外置」**：agent 若支持多种模型，每种模型的特殊参数要有自己的注入点。其二，**「默认实现是直通」**：agent 的多数模型不需要特殊处理时，别让它们都写一遍模板方法。其三，**「tokenize 之后仍可能改 token 序列」**：agent 的工具结果注入、图片上传都要改序列，**缓存键必须用最终序列**。其四，**「开放字典的代价」**：agent 的模型适配层若用开放字典传参，必须有测试覆盖每个模型的键名。其五，**「抽象的厚度要匹配需求的普遍性」**：agent 的框架层该薄还是厚，取决于特例的比例。
