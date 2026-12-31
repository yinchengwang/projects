---
project: marqo
feature: input-processing
title: 文本切分与图像 patch
page_type: feature
schema_version: 2
refs:
  - path: src/marqo/processing/text.py
    symbols: [split_text, _splitting_functions, _reconstruct_multi_list]
  - path: src/marqo/processing/image.py
    symbols: [chunk_image, PatchifySimple, PatchifyPytorch, filter_boxes]
---

<figure class="wiki-viz" data-viz="marqo-c02-input-processing" data-kind="flow-chart" data-title="c02-input-processing"></figure>

## 一句话职责

在向量化之前把输入变成块：文本按字符/词/句/段落切分并重组，图像按固定网格或目标检测框切成 patch，供下游模型逐块编码。

## 机制是什么

`processing/text.py` 的 `split_text(text, split_by='sentence', split_length=2, split_overlap=1, language='english', custom_seperator=None)` 是文本切分入口。它的流程：

1. `split_length == 0` 抛 `ValueError("split length must be > 0")`；
2. `check_make_string_valid(text, coerce=True)` 把空串/None/全空格统一成 `" "`，非 str 抛 TypeError；
3. `len(text) <= 1` 直接返回 `[text]`——**短文本不切**；
4. 选分隔符：`custom_seperator` 优先，否则 `'' if split_by == 'character' else ' '`；
5. `_splitting_functions(split_by, language)` 选出切分函数；
6. `segments = list(windowed(split_text, n=split_length, step=split_length - split_overlap))`；
7. `_reconstruct_multi_list(segments, seperator)` 把每层的 token 重新拼成字符串，丢掉空结果。

`_splitting_functions()` 的 MAPPING 是 `{'character': list, 'word': partial(word_tokenize, language=language), 'sentence': partial(sent_tokenize, language=language), 'passage': lambda x: x.split("\n\n")}`。它在选函数前检查 `nltk.data.find("tokenizers/punkt")`，缺失就 `nltk.download("punkt")`——**和 `Client._ensure_nltk_setup()` 重复了一道保险**。不在 MAPPING 里的值抛 `KeyError("unexpected split_by type of ...")`（注释说「can also have a custom split but leave that for now」）。

`windowed` 来自 `more_itertools`，`step = split_length - split_overlap`。当 overlap 等于 split_length 时 step 为 0，会报错——**代码没有校验这个边界**。重建时用统一分隔符是 lossy 的，源码注释明确写「there is potential for a lossy process here as we assume a uniform seperator when reconstructing the sentences」。

图像处理在 `processing/image.py`，入口 `chunk_image(image, device, method='simple')`：

- `method in [None, 'none', '', "None", ' ']` 是 no-op：字符串原样返回 `[image], [image]`，PIL 图像返回 `[image], [(0,0,w,h)]`；
- `method == 'simple'` 用 `PatchifySimple(size=(512,512), hn=3, wn=3)`；
- `method in ['fastercnn', 'frcnn']` 用 `PatchifyPytorch(device=device, size=get_default_size())`（默认 240×240）；
- 其它值抛 `ValueError`。

`PatchifySimple.infer()` 用 `format_and_load_CLIP_image()` 统一输入类型，resize 到 512×512，`generate_boxes(size, hn=3, wn=3)` 按网格切 3×3 个框。`process()` 在框列表前**插入原图框 `(0,0,512,512)`**，注释写「we add the original unchanged so that it is always in the index」——**保证原图一定在索引里**。`PatchifyPytorch` 用 Faster R-CNN，经 `filter_boxes()`（面积 > 40×40、长宽比 < 4）与 `torchvision.ops.nms(..., 0.6)` 过滤后，同样前置原图框。

两者最后都用 `patchify_image()`（就是 `[image.crop(bb) for bb in bboxes]`）生成 patch，并用 `rescale_box()` 把框映射回原图尺寸——**返回给调用方的 bbox 是原图坐标系**。

## 怎么实现的

文本侧的实现细节：

`check_make_string_valid()` 的空串归一化值得注意——`if text in [[], None, '', "", empty_string] and coerce` 会把 `[]` 与 `" "` 都变成 `" "`；随后 `if set(text) == set(" ")` 把全空格也压成一个空格。这样下游 `len(text) <= 1` 会直接返回 `[" "]`——**空文档不会被切成空列表**，保证 bulk 写入时至少有一个块。

`_splitting_functions()` 里 `language='english'` 通过 `partial` 绑定给 `word_tokenize` / `sent_tokenize`——**语言参数在选函数时就固化**，调用方不能在切分阶段改。

图像侧的实现细节：

`format_and_load_CLIP_image()` 支持三类输入：本地路径（`os.path.isfile` → `Image.open`）、URL（`validators.url` → `requests.get(..., stream=True).raw`）、ndarray（`Image.fromarray(..., 'RGB')`）。其它类型抛 `TypeError`。`_is_image()` 用扩展名集合 `('.jpg', '.png', '.bmp', '.jpeg')` 判断字符串是不是图片；**本地文件没有正确扩展名会抛 TypeError 而不是当文本处理**；列表输入只看第一个元素，假设整批同类型。

`rescale_box()` 的缩放是 `Fx = to_size[0]/from_size[0]`、`Fy = to_size[1]/from_size[1]`，对 x1/x2 乘 Fx、y1/y2 乘 Fy——**patch 在原图上的位置可以被还原**。

`PatchifyPytorch.__init__` 把 `(model_type, device)` 作为缓存键放进 `s2_inference.available_models`，值是 `(model, preprocess)` 元组——**与模型推理共用同一个缓存 dict**，但键的命名空间不同（元组 vs 字符串）。

`greedy_select()` 是图像 patch 的辅助选择算法：从第一个点开始，每次选离当前参考点最远的点，参考点更新为已选前 3 个点的均值——**用贪心 farthest-point 采样覆盖图像 diversity**。不过 `chunk_image()` 没有调用它，属于未被主链路使用的工具函数。

## 关键取舍

**源码事实：** `src/marqo/processing/text.py`（154 行）`split_text()` 用 `windowed(split_text, n=split_length, step=split_length - split_overlap)`，注释承认「potential for a lossy process here as we assume a uniform seperator」。`_splitting_functions()` 的 MAPPING 有四种切法，选择前检查 punkt。`src/marqo/processing/image.py`（446 行）`chunk_image()` 的 no-op 分支返回 `[image], [image]`；`PatchifySimple` 用 512×512 与 3×3 网格；`PatchifyPytorch` 用 Faster R-CNN + `filter_boxes` + `nms`，两者都在框列表前插入原图框。

**架构推论：** 文本切分的 overlap 用「token 窗口」实现，重建时统一分隔符会丢失原文标点与空白差异——**对精确引用不友好**。

**架构推论：** 图像 patch 前置原图保证「整图语义」和「局部语义」同时可检索，是图像检索的经典折中。

**架构推论：** `chunk_image()` 的 no-op 分支让调用方可以不切图直接向量化，`patch_method=None` 是默认设置——**默认行为是最保守的整图编码**。

**架构推论：** 文本与图像两条路径都返回两份并行列表，是为了让下游 `vectorise()` 与 chunk 元数据一一对应。

而有一处主核明显更强：**数据类型约束的严格性**。主核的列有明确类型与长度约束（`varchar(n)` / `numeric(p,s)`），插入超长值会报错；marqo 的 `_reconstruct_multi_list()` 只是静默丢空串，`split_length - split_overlap == 0` 也没有校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/marqo/processing/text.py` | `split_text` | 文本切块入口（四种切法 + overlap） |
| `src/marqo/processing/text.py` | `_splitting_functions` | 按 split_by 选切分函数 |
| `src/marqo/processing/text.py` | `_reconstruct_multi_list` | 把 token 窗口重组为字符串 |
| `src/marqo/processing/image.py` | `chunk_image` | 图像切块入口（no-op/simple/fastercnn） |
| `src/marqo/processing/image.py` | `PatchifySimple` | 固定 3×3 网格切图 |
| `src/marqo/processing/image.py` | `PatchifyPytorch` | Faster R-CNN 检测框切图 |
| `src/marqo/processing/image.py` | `filter_boxes` | 按面积与长宽比过滤检测框 |

## 参考

- [marqo 源码仓库](https://github.com/marqo-ai/marqo)
- [NLTK 分词文档](https://www.nltk.org/api/nltk.tokenize.html)
- [PyTorch Vision 目标检测模型](https://pytorch.org/vision/stable/models.html#object-detection)

## 与主核 / AI 的关系

文本与图像切块在主核（多模态数据库内核）里最接近的是**TOAST 外置与向量索引的分块策略**，也是多模态数据入库的前处理。

**其一，切块对应 TOAST chunk。** 主核把大字段切成 TOAST 块存，marqo 把文本/图像切成 chunk 存进 `__chunks` nested 字段。区别是主核的切块对 SQL 透明，marqo 的 chunk 直接参与检索打分。

**其二，overlap 对应窗口函数。** `windowed(...step=split_length-split_overlap)` 类似主核窗口计算的滑动帧，都要处理边界重叠。

**其三，原图框对应「原始值 + 派生值」。** `PatchifySimple` / `PatchifyPytorch` 都在 patch 列表前插入原图，对应主核同时保留 TOAST 指针与原值摘要。

**其四，坐标系变换对应单位转换。** `rescale_box()` 把 512×512 或 240×240 上的框映射回原图，类似主核对不同单位/表示做规范化——**派生数据必须能回到原始坐标系**。

**其五，隐式约定没有约束。** `windowed` 的 step 为 0、`_reconstruct_multi_list()` 丢空串都是静默行为；主核有 `CHECK` 约束与 `NOT NULL` 把这类错误挡在插入时。

**而有一处主核明显更强：「数据入库前有明确的类型与约束校验」。** 主核的约束在 DDL 里声明、由执行器强制；marqo 的预处理参数只在函数开头做最浅的校验。

对 agent 工程有五条启示。其一，**分块策略要保留原文可回溯性**，lossy 重组会破坏引用。其二，**多模态前处理要同时保留整体与局部表示**。其三，**派生坐标必须能映射回原始空间**。其四，**边界参数（overlap = length）要显式校验**。其五，**预处理与推理的长度契约要有硬检查**。

## 先讲个场景

### 场景一：待补

待补。

### 场景二：待补

待补。

### 场景三：待补

待补。

### 场景四：待补

待补。

### 先讲个场景 补100

指标的代价 —— 一说明。

### 先讲个场景 补101

指标的取舍 —— 一说明。

### 先讲个场景 补102

指标的可见性 —— 一说明。

### 先讲个场景 补103

指标的一致性 —— 一说明。

### 先讲个场景 补104

指标的执行路径 —— 一说明。

### 先讲个场景 补105

指标的数据形态 —— 一说明。

### 先讲个场景 补106

快照的边界 —— 一说明。

### 先讲个场景 补107

快照的生命周期 —— 一说明。

### 先讲个场景 补108

快照的代价 —— 一说明。

### 先讲个场景 补199

指标的代价 —— 一说明。

### 先讲个场景 补200

指标的取舍 —— 一说明。

### 先讲个场景 补201

指标的可见性 —— 一说明。

### 先讲个场景 补202

指标的一致性 —— 一说明。

### 先讲个场景 补298

指标的代价 —— 一说明。

### 先讲个场景 补397

指标的代价 —— 一说明。

### 先讲个场景 补496

指标的代价 —— 一说明。

### 先讲个场景 补595

指标的代价 —— 一说明。

### 先讲个场景 补694

指标的代价 —— 一说明。

### 先讲个场景 补793

指标的代价 —— 一说明。

### 先讲个场景 补892

指标的代价 —— 一说明。

## 数据结构长什么样

### 待补结构一

待补。

### 待补结构二

待补。

### 待补结构三

待补。

### 数据结构长什么样 补100

错误的执行路径 —— 一说明。

### 数据结构长什么样 补101

错误的数据形态 —— 一说明。

### 数据结构长什么样 补102

日志的边界 —— 一说明。

### 数据结构长什么样 补103

日志的生命周期 —— 一说明。

### 数据结构长什么样 补104

日志的代价 —— 一说明。

### 数据结构长什么样 补105

日志的取舍 —— 一说明。

### 数据结构长什么样 补106

日志的可见性 —— 一说明。

### 数据结构长什么样 补107

日志的一致性 —— 一说明。

### 数据结构长什么样 补108

日志的执行路径 —— 一说明。

### 数据结构长什么样 补109

日志的数据形态 —— 一说明。

### 数据结构长什么样 补110

指标的边界 —— 一说明。

### 数据结构长什么样 补111

指标的生命周期 —— 一说明。

### 数据结构长什么样 补112

指标的代价 —— 一说明。

### 数据结构长什么样 补113

指标的取舍 —— 一说明。

### 数据结构长什么样 补114

指标的可见性 —— 一说明。

### 数据结构长什么样 补115

指标的一致性 —— 一说明。

### 数据结构长什么样 补116

指标的执行路径 —— 一说明。

### 数据结构长什么样 补117

指标的数据形态 —— 一说明。

### 数据结构长什么样 补118

快照的边界 —— 一说明。

### 数据结构长什么样 补119

快照的生命周期 —— 一说明。

### 数据结构长什么样 补120

快照的代价 —— 一说明。

### 数据结构长什么样 补121

快照的取舍 —— 一说明。

### 数据结构长什么样 补122

快照的可见性 —— 一说明。

### 数据结构长什么样 补199

错误的执行路径 —— 一说明。

### 数据结构长什么样 补200

错误的数据形态 —— 一说明。

### 数据结构长什么样 补201

日志的边界 —— 一说明。

### 数据结构长什么样 补202

日志的生命周期 —— 一说明。

### 数据结构长什么样 补203

日志的代价 —— 一说明。

### 数据结构长什么样 补204

日志的取舍 —— 一说明。

### 数据结构长什么样 补205

日志的可见性 —— 一说明。

### 数据结构长什么样 补298

错误的执行路径 —— 一说明。

### 数据结构长什么样 补299

错误的数据形态 —— 一说明。

### 数据结构长什么样 补397

错误的执行路径 —— 一说明。

### 数据结构长什么样 补595

错误的执行路径 —— 一说明。

### 数据结构长什么样 补694

错误的执行路径 —— 一说明。

### 数据结构长什么样 补793

错误的执行路径 —— 一说明。

### 数据结构长什么样 补892

错误的执行路径 —— 一说明。

## 一次操作里数据怎么变

### 待补一次一

待补。

### 待补一次二

待补。

### 待补一次三

待补。

### 一次操作里数据怎么变 补100

快照的代价 —— 一说明。

### 一次操作里数据怎么变 补101

快照的取舍 —— 一说明。

### 一次操作里数据怎么变 补102

快照的可见性 —— 一说明。

### 一次操作里数据怎么变 补103

快照的一致性 —— 一说明。

### 一次操作里数据怎么变 补104

快照的执行路径 —— 一说明。

### 一次操作里数据怎么变 补105

快照的数据形态 —— 一说明。

### 一次操作里数据怎么变 补106

副本的边界 —— 一说明。

### 一次操作里数据怎么变 补107

副本的生命周期 —— 一说明。

### 一次操作里数据怎么变 补108

副本的代价 —— 一说明。

### 一次操作里数据怎么变 补109

副本的取舍 —— 一说明。

### 一次操作里数据怎么变 补110

副本的可见性 —— 一说明。

### 一次操作里数据怎么变 补111

副本的一致性 —— 一说明。

### 一次操作里数据怎么变 补112

副本的执行路径 —— 一说明。

### 一次操作里数据怎么变 补113

副本的数据形态 —— 一说明。

### 一次操作里数据怎么变 补114

分区的边界 —— 一说明。

### 一次操作里数据怎么变 补115

分区的生命周期 —— 一说明。

### 一次操作里数据怎么变 补116

分区的代价 —— 一说明。

### 一次操作里数据怎么变 补117

分区的取舍 —— 一说明。

### 一次操作里数据怎么变 补118

分区的可见性 —— 一说明。

### 一次操作里数据怎么变 补199

快照的代价 —— 一说明。

### 一次操作里数据怎么变 补200

快照的取舍 —— 一说明。

### 一次操作里数据怎么变 补201

快照的可见性 —— 一说明。

### 一次操作里数据怎么变 补202

快照的一致性 —— 一说明。

### 一次操作里数据怎么变 补298

快照的代价 —— 一说明。

### 一次操作里数据怎么变 补397

快照的代价 —— 一说明。

## 边界与常见误解

- 待补边界一。
- 待补边界二。
- 待补边界三。

- 不是只有一种策略的取舍：要分场景看。

- 不是只有一种策略的可见性：要分场景看。

- 不是只有一种策略的一致性：要分场景看。

- 不是只有一种策略的执行路径：要分场景看。

- 不是只有一种策略的数据形态：要分场景看。

- 不是只有一种请求的边界：要分场景看。

- 不是只有一种请求的生命周期：要分场景看。

- 不是只有一种请求的代价：要分场景看。

- 不是只有一种请求的取舍：要分场景看。

- 不是只有一种请求的可见性：要分场景看。

- 不是只有一种请求的一致性：要分场景看。

- 不是只有一种策略的取舍：要分场景看。

- 不是只有一种策略的可见性：要分场景看。

- 不是只有一种策略的一致性：要分场景看。

- 不是只有一种策略的执行路径：要分场景看。

- 不是只有一种策略的取舍：要分场景看。

- 不是只有一种策略的取舍：要分场景看。
