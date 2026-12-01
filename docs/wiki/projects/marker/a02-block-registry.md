---
project: marker
feature: block-registry
title: 块类型注册与标签映射
page_type: feature
schema_version: 1
refs:
  - path: marker/schema/registry.py
    symbols: [BLOCK_REGISTRY, register_block_class, get_block_class]
  - path: marker/schema/labels.py
    symbols: [SURYA_LABEL_TO_BLOCK_TYPE, surya_label_to_block_type, block_type_to_surya_label]
---
## 一句话职责

用一个全局 `BLOCK_REGISTRY` 把 `BlockTypes` 枚举映射到真正的 Block 子类（含字符串延迟加载），并在布局模型标签与 marker 块类型之间做双向映射。

## 机制是什么

marker 的块类型有 31 种（`schema/__init__.py` 的 `BlockTypes(str, Enum)`：`Line`、`Span`、`Char`、`FigureGroup`、`TableGroup`、`ListGroup`、`PictureGroup`、`Page`、`Caption`、`Code`、`Figure`、`Footnote`、`Form`、`Equation`、`Handwriting`、`TextInlineMath`、`ListItem`、`PageFooter`、`PageHeader`、`Picture`、`SectionHeader`、`Table`、`Text`、`TableOfContents`、`Document`、`ComplexRegion`、`TableCell`、`Reference`、`Bibliography`、`ChemicalBlock`、`Diagram`）。

但「枚举类型」和「具体实现类」是两件事：`schema/registry.py` 用 `BLOCK_REGISTRY: Dict[BlockTypes, str]` 保存映射，**值不是类对象而是字符串路径** `f"{block_cls.__module__}.{block_cls.__name__}"`。`get_block_class` 再做 `module_name, class_name = class_path.rsplit(".", 1)` + `import_module(module_name)` + `getattr` 延迟加载。

**为什么要延迟加载？** 因为 `override_map` 允许用户用自定义 Block 类替换默认类（`PdfConverter.__init__` 遍历 `override_map.items()` 调 `register_block_class`）。存字符串路径可以让注册表在 import 期只依赖枚举与模块名，不必把所有子类提前实例化；也便于替换成用户自己模块里的类。

**第二张映射表是标签层。** `schema/labels.py` 的 `SURYA_LABEL_TO_BLOCK_TYPE` 把 Surya/Indra 布局模型的标签（`"Text"`、`"SectionHeader"`、`"PageFooter"`、`"Table"`、`"Equation"`、`"Formula"`→Equation……）翻译成 `BlockTypes`。`BLANK_PAGE_LABEL = "BlankPage"` 被单独处理——`LayoutBuilder.add_blocks_to_pages` 看到这个标签 `continue`，把页留空。反向的 `BLOCK_TYPE_TO_SURYA_LABEL` 还要为 marker 专有类型（`TextInlineMath`、`Handwriting`、`ListItem`、`ComplexRegion`）补映射，缺省回退到 `"Text"`。

## 怎么实现的

**`register_block_class` 的写入是「覆盖式」的。** 它直接 `BLOCK_REGISTRY[block_type] = f"{module}.{name}"`，不检查是否已存在——这正是 override 能生效的原因。`PdfConverter` 的 `override_map: Annotated[Dict[BlockTypes, Type[Block]], ...]` docstring 写明「keys are BlockTypes enum values... values are corresponding Block class implementations to use instead of the defaults」。所以用户传 `override_map={BlockTypes.Text: MyText}`，注册表的 Text 项就在 converter 初始化时被替换掉，后续所有 `get_block_class(BlockTypes.Text)` 都拿到自定义类。

**`get_block_class` 的读取是「每次 import」。** 它不做类缓存：`class_path = BLOCK_REGISTRY[block_type]` → `rsplit(".", 1)` → `import_module` → `getattr`。Python 的模块缓存让 `import_module` 本身很便宜，而「每次现取」保证了 override 之后立刻生效。

**模块底部的两个断言是注册表的自检。** `assert len(BLOCK_REGISTRY) == len(BlockTypes)` 确保每个枚举值都注册了；`assert all(get_block_class(k).model_fields["block_type"].default == k for k, _ in BLOCK_REGISTRY.items())` 确保每个类的 `block_type` 字段默认值与注册的 key 一致——防止「注册成 Table、类里却写 Text」这种静默错配。

**标签映射的三个函数是其外围。** `surya_label_to_block_type(label)` 就是 `SURYA_LABEL_TO_BLOCK_TYPE.get(label)`，docstring 说「None means the box should be dropped (unknown or BlankPage)」；`block_type_to_surya_label(block_type)` 走反表并 `.get(block_type, "Text")` 兜底。`OcrBuilder` / `TableProcessor` 在给 OCR 构造 `LayoutBox` 时靠它把 marker 块类型翻译回模型标签。

## 关键取舍

**源码事实：** `marker/schema/registry.py`（93 行）的 `BLOCK_REGISTRY: Dict[BlockTypes, str]` 存的是字符串路径，`register_block_class` 写 `f"{block_cls.__module__}.{block_cls.__name__}"`，`get_block_class` 用 `rsplit(".", 1)` + `import_module` + `getattr` 每次现取，不做类缓存。模块底部两个断言：`assert len(BLOCK_REGISTRY) == len(BlockTypes)` 与 `assert all(get_block_class(k).model_fields["block_type"].default == k ...)`。`marker/converters/pdf.py`（227 行）的 `override_map` 在 `PdfConverter.__init__` 里遍历 `register_block_class(block_type, override_block_type)`。`marker/schema/labels.py`（49 行）的 `SURYA_LABEL_TO_BLOCK_TYPE` 把 `"Formula"` 与 `"Equation"` 都映射到 `BlockTypes.Equation`，`BLANK_PAGE_LABEL = "BlankPage"`，反表以 `.get(block_type, "Text")` 兜底。

**架构推论：** 「存字符串路径而非类对象」让注册表不依赖具体模块，配合 override 实现可替换——这是「延迟绑定 + 单一注册表」的组合。

**架构推论：** 两个 import 期断言把「注册完整性」与「类定义一致性」变成硬门禁，比运行时静默错配好得多。

**架构推论：** 标签映射的 `"Text"` 兜底说明布局模型的标签空间比 marker 的块类型粗，反向映射必须接受信息损失。

**而有一处主核明显更强：「类型注册表要能被引擎与客户端共同查询」。** marker 的 `BLOCK_REGISTRY` 只是 Python 进程内的字典，外部看不到；主核的 `db.h` 通过 `DB_E_NOTSUP`（「操作不支持（能力协商：这张表/这个索引没这个能力）」）把能力差异暴露为公开错误码，`ft_docs` / `geo_points` 等虚拟表让元数据可从 SQL 读到。

对 agent 工程最直接的价值有五条。其一，**注册表存路径而非实例**以支持替换。其二，**import 期断言守卫一致性**。其三，**标签映射要有兜底**。其四，**未知类型要能被显式丢弃**。其五，**能力/类型要能被外部查询**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/schema/registry.py` | `BLOCK_REGISTRY` | BlockTypes → 类路径的全局注册表（93 行） |
| `marker/schema/registry.py` | `register_block_class` | 注册/覆盖（支持 override_map） |
| `marker/schema/registry.py` | `get_block_class` | 延迟 import 取类 |
| `marker/converters/pdf.py` | `override_map` | 用户自定义块类替换入口 |
| `marker/schema/labels.py` | `SURYA_LABEL_TO_BLOCK_TYPE` | 布局标签 → BlockTypes（49 行） |
| `marker/schema/labels.py` | `block_type_to_surya_label` | 反向映射，缺省回退 Text |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/schema/registry.py](https://github.com/datalab-to/marker/blob/main/marker/schema/registry.py)
- [Python importlib 文档](https://docs.python.org/3/library/importlib.html)
- [Surya 布局模型仓库](https://github.com/datalab-to/surya)

## 与主核 / AI 的关系

块注册表的「枚举 → 实现延迟绑定」与主核（多模态数据库内核）在**「类型系统是引擎与插件的公共契约」**上同构。

**「`BLOCK_REGISTRY` 的延迟加载」对应主核的 SPI 注册表。** `engine/db/src/spi/registry.h` / `registry.c` 用访问方法接口（`index_am.h`）把「逻辑操作」与「具体实现」解耦；marker 用字符串路径把枚举与类解耦，两者都在避免把实现写死在调用方。

**「两个 import 期断言」对应主核的分层依赖门禁。** `engine/db/tools/check_deps.sh` 强制 L0–L4 的 include 方向（`L2 index/txn/catalog 禁依赖 query/spi/modalities`），把结构错误在构建期拦下；marker 的断言在 import 期拦下注册错配。

**「`override_map` 覆盖默认类」对应主核 `DB_E_NOTSUP` 的能力协商。** `db.h` 的注释明说这是「操作不支持（能力协商：这张表/这个索引没这个能力）」——显式声明能力边界，让调用方知道该换哪条路径。marker 的 override 则是显式声明「这个块类型换实现」。

**「标签映射以 Text 兜底」对应主核各模态的虚拟表。** `ft_docs`、`geo_points`、`ts_readings` 是元数据路径，相关性/距离/空间谓词走专用 API（`db_ft_search` / `db_vec_knn` / `db_geo_window`）——SQL 表达不了的东西就划到专用接口，与 marker 把 marker-only 类型回退成 Text 一样，是「接口边界要如实反映能力差异」。

对 agent 工程的启示：其一，**注册表存路径而非实例**以支持替换；其二，**import 期断言守卫一致性**；其三，**标签映射要有兜底**；其四，**未知类型要能被显式丢弃**；其五，**能力/类型要能被外部查询**。
