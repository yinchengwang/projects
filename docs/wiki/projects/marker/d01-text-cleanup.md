---
project: marker
feature: text-cleanup
title: 文本与行合并清理
page_type: feature
schema_version: 1
refs:
  - path: marker/processors/__init__.py
    symbols: [BaseProcessor, block_types]
  - path: marker/processors/text.py
    symbols: [TextProcessor, column_gap_ratio, ignored_block_types]
  - path: marker/processors/line_merge.py
    symbols: [LineMergeProcessor, merge_lines, intersection_pct_threshold]
---
## 一句话职责

在文档树上做纯确定性清理：把跨栏/跨页被切开的正文标记为续写，把几何上属于同一行的碎行合并——不调模型、不改最终输出格式。

## 机制是什么

marker 有 27 个默认 processor，全部继承一个极简基类 `BaseProcessor`（`processors/__init__.py`，仅 17 行）：

```python
class BaseProcessor:
    block_types: Tuple[BlockTypes] | None = None  # 这个处理器负责哪些块类型
    def __init__(self, config=None):
        assign_config(self, config)
    def __call__(self, document: Document, *args, **kwargs):
        raise NotImplementedError
```

**契约就三件事**：一个 `block_types` 声明负责范围、`__init__` 用 `assign_config` 吃配置、`__call__` 原地改 `Document`。`PdfConverter.build_document` 拿到 processor 列表后只做一件事：`for processor in self.processor_list: processor(document)`。

`TextProcessor`（`processors/text.py`，102 行）的 docstring 直说职责——「A processor for merging text across pages and columns」。它的 `block_types=(Text, TextInlineMath)`，`ignored_block_types=(PageHeader, PageFooter)`，`column_gap_ratio=0.02`。

`LineMergeProcessor`（`processors/line_merge.py`，135 行）的 docstring 是「A processor for merging inline math lines」——它专治 PDF 把行内公式拆成多行的情况。`block_types` 覆盖 Text / TextInlineMath / Caption / Footnote / SectionHeader。

## 怎么实现的

**`TextProcessor.__call__` 对每个正文块找「下一个同类块」并判定是否续写。** 它跳过结构少于 2 行的块、跳过 `next_block` 为空/非正文/无结构/被 ignore 的情况，然后算 `column_gap = block.polygon.width * column_gap_ratio`。

跨栏判定（同一页）：`math.floor(next_block.polygon.y_start) <= math.ceil(block.polygon.y_start) and next_block.polygon.x_start > (block.polygon.x_end + column_gap)`——即下一块的顶部不比当前块低，且横向隔了一个列间距。跨页判定（不同页）：`page_break=True` 并检查下一块是否落在下一页的第一象限（`next_block_in_first_quadrant`）。

续写的三个前置信号：下一块是否缩进（`next_block_starts_indented`）、当前块最后一行是否满宽（`last_line_is_full_width`）、是否以连字符结尾（`HYPHEN_END_REGEX`）。最终判定是：

```python
if ((last_line_is_full_width or last_line_is_hyphentated)
        and not next_block_starts_indented
        and ((next_block_in_first_quadrant and page_break) or column_break)):
    block.has_continuation = True
```

**注意它只置一个布尔标记，不拼接文本、不删行**——真正的渲染处理在 `Markdownify.convert_p`：`has_continuation` 的段落若以连字符结尾就砍掉连字符，否则补一个空格（`f"{text} "`），从而让跨栏的两段在 Markdown 里连成一句。

**`LineMergeProcessor.merge_lines` 用几何重合度决定合并。** 它先滤掉竖排行（`ln.polygon.width * 5 > ln.polygon.height` 的才保留），把每行 bbox 横向扩 5%（`block_expand_threshold=0.05`），用 `matrix_intersection_area` 算 N×N 交点矩阵。然后逐个号判断能否并入当前 merge 段，三个条件同时成立才并：

1. `intersection_pct >= min_merge_pct`（0.015）——重叠足够；
2. `vertical_overlap_pct > vertical_overlap_pct_threshold`（0.8）——在同一水平行；
3. `merge_intersection / total_intersection > intersection_pct_threshold`（0.5）——重叠集中在这个 merge 段，而非别的行。

合并时 `line.merge(other_line)` 把 polygon/structure/formats 并起来，从 block.structure 里删掉 other_line.id 并打 `other_line.removed=True`。最后强制给结果行打 `formats=["math"]`——注释「It is probably math if we are merging provider lines like this」。

**`__call__` 在 `not self.use_llm` 时直接返回**——这个处理器默认关闭（`use_llm=False`），只在 LLM 路线才做行合并。

## 关键取舍

**源码事实：** `marker/processors/__init__.py`（17 行）`BaseProcessor` 的注释 `block_types: Tuple[BlockTypes] | None = None  # What block types this processor is responsible for`，`__call__` 直接 `raise NotImplementedError`。`marker/processors/text.py`（102 行）`TextProcessor` 的 docstring 是「A processor for merging text across pages and columns」，`ignored_block_types=(PageHeader, PageFooter)`、`column_gap_ratio=0.02`；跨栏判定 `math.floor(next_block.polygon.y_start) <= math.ceil(block.polygon.y_start) and next_block.polygon.x_start > (block.polygon.x_end + column_gap)`，续写需 `(last_line_is_full_width or last_line_is_hyphentated) and not next_block_starts_indented and ((next_block_in_first_quadrant and page_break) or column_break)`，命中后只置 `block.has_continuation = True`。`marker/processors/line_merge.py`（135 行）`merge_lines` 跳过竖线（`ln.polygon.width * 5 > ln.polygon.height`），三个阈值 `min_merge_pct=0.015`、`vertical_overlap_pct_threshold=0.8`、`intersection_pct_threshold=0.5`，合并后强制给 line 打 `formats=["math"]`；`__call__` 在 `not self.use_llm` 时直接返回。

**架构推论：** 处理器只置标记（`has_continuation`）而不直接删文本，把「怎么渲染续写」留给 `Markdownify.convert_p`——判定与表现分离。

**架构推论：** `LineMergeProcessor` 默认关闭（`use_llm=False`），说明行合并是为 LLM 路线服务的可选优化，不是所有模式的必经之路。

**架构推论：** 几何阈值（0.02 / 0.015 / 0.5）都是「版面不完美」的现实妥协，注释与常量名都体现调试痕迹。

**而有一处主核明显更强：「清理规则要能被版本化与回放」。** marker 的处理器原地改树，判定不留痕；主核的 WAL + `db_checkpoint`（`db.h`）让每一步变更可崩溃恢复，`db_abandon` 专门模拟 kill -9 验证。

对 agent 工程最直接的价值有五条。其一，**处理器契约要极简**。其二，**判定与表现分离**。其三，**昂贵优化默认关闭**。其四，**几何阈值要可配置**。其五，**清理规则要能版本化回放**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/processors/__init__.py` | `BaseProcessor` / `block_types` | 处理器基类（17 行） |
| `marker/processors/text.py` | `TextProcessor` | 跨栏/跨页文本续接（102 行） |
| `marker/processors/text.py` | `column_gap_ratio` / `ignored_block_types` | 跨栏阈值与忽略页眉页脚 |
| `marker/processors/line_merge.py` | `LineMergeProcessor` | 行合并（135 行） |
| `marker/processors/line_merge.py` | `merge_lines` / `intersection_pct_threshold` | 重合度判据 |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/processors/text.py](https://github.com/datalab-to/marker/blob/main/marker/processors/text.py)
- [marker 源码：marker/processors/line_merge.py](https://github.com/datalab-to/marker/blob/main/marker/processors/line_merge.py)
- [主核 engine/db 公共 API](https://github.com/yinchengwang/projects/blob/main/engine/db/include/db.h)

## 与主核 / AI 的关系

文本清理处理器的「原地标记 + 阈值判定」与主核（多模态数据库内核）在**「用轻量规则做预处理、把最终决定留给下游」**上同构。

**「`has_continuation` 标记」对应主核 MVCC 的 xmin/xmax 标记。** `engine/db/src/txn/mvcc.h` 用版本标记决定可见性，不立刻物理删除；`TextProcessor` 只给块打续写标记，`Markdownify.convert_p` 后续据此决定输出格式。

**「`ignored_block_types` 忽略页眉页脚」对应主核 `COPY` 的过滤。** `COPY ... WHERE` 在入口就滤掉不要的行，避免它们进入执行路径；`TextProcessor` 忽略页眉页脚，避免它们打断正文续接。

**「`merge_lines` 默认关闭」对应主核的可选能力协商。** `DB_E_NOTSUP` 表示「这张表/这个索引没这个能力」——能力可选且显式声明；行合并也是只在 `use_llm` 时启用。

**「几何阈值」对应主核 `pg_settings.source`。** 阈值可调意味着「配置来源」要可追溯，否则同样的输入跑出不同结果却无从解释。

对 agent 工程的启示：其一，**处理器契约要极简**；其二，**判定与表现分离**；其三，**昂贵优化默认关闭**；其四，**几何阈值要可配置**；其五，**清理规则要能版本化回放**。
