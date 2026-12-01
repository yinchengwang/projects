---
project: marker
feature: document-tree
title: 文档树与块寻址
page_type: feature
schema_version: 1
refs:
  - path: marker/schema/document.py
    symbols: [Document, DocumentOutput, get_page, get_next_block, contained_blocks]
  - path: marker/schema/blocks/base.py
    symbols: [Block, BlockId, structure_index, block_type]
  - path: marker/schema/text/line.py
    symbols: [Line, strip_trailing_hyphens]
---
## 一句话职责

用 Document → PageGroup → Block → Line/Span 的树组织一份文档，并给每个块一个可字符串化的 BlockId，让处理器与渲染器都能靠 id 精确定位与替换节点。

## 机制是什么

marker 的处理对象是**一棵可原地修改的树**，不是线性文本。三层骨架各有明确职责：

- `Document`（`schema/document.py`，110 行）持有 `pages: List[PageGroup]`、`table_of_contents`、`debug_data_path`；`DocumentOutput` 是渲染后的结果容器，含 `children` / `html` / `block_type`。
- `PageGroup`（`schema/groups/page.py`，379 行）是一页，`children` 存所有块，`structure` 存「本页顶层块的 id 顺序」。
- `Block`（`schema/blocks/base.py`，407 行）是基类，`structure` 存子节点 id 顺序；`Line` / `Span` / `Char` / `Table` / `Text` 都是它的子类。

**关键设计是「id 寻址而非对象引用」。** 父子之间只存 `BlockId`，取节点时必须走 `document.get_block(block_id)`。这让「替换一个块」变得统一：`PageGroup.replace_block` 先把新块加进 `children`，再在 structure 与所有子块的 structure 里换 id，最后给旧块打 `removed=True`。

`BlockId` 的字符串形如 `/page/3/Text/12`，`__str__` 在 `block_type` 或 `block_id` 为空时退化成 `/page/3`；`to_path()` 把斜杠换成下划线，给导出的图片命名。它同时重载了 `__eq__`（既接受 `BlockId` 也接受字符串）与 `__hash__`（三元组 hash），所以能直接当 dict key。

## 怎么实现的

**`Document.get_page` 是自愈 O(1) 缓存。** 源码注释写道「get_block is the hottest primitive in the pipeline; keep page lookup O(1). Rebuild the index on a miss so it self-heals if pages change」——它查 `_page_index`（`PrivateAttr`，pydantic 不序列化），miss 时用 `{p.page_id: p for p in self.pages}` 重建。这是全管线最热的操作，所以宁可缓存 + miss 重建也不做线性扫。

**`Block.structure_index` 是同一招的块级版本。** docstring 说得极清楚：「O(1) position of block_id within self.structure via a self-healing index cache (mirrors Document.get_page). The cached entry is validated on each lookup and the index rebuilt when it no longer matches, so it stays correct across structure mutations while turning the per-block get_next_block/get_prev_block scans (and the O(n^2) loops in ListProcessor/BlockquoteProcessor) into O(1) lookups」。校验条件是 `idx is None or idx >= len(structure) or structure[idx] != block_id`——所以结构被插入/删除后缓存会自动失效重建。

**`Document.get_next_block` 跨页查找。** 它先查当前页 `page.get_next_block(block, ignored)`；当前页没有就 `for page in self.pages[self.pages.index(page)+1:]` 顺序找下一页的第一个块。`ignored_block_types` 让页眉页脚不打断正文续接——这正是 `TextProcessor` 判定跨页续写时传的参数。

**`Block.contained_blocks` 是带剪枝的递归收集。** 它把 `block_types` 归一成 `frozenset`，并且明确剪掉 Line→Span→Char 的深层遍历：如果只要 Text 块，`btype == Line and not want_span_or_char` 就 `continue`，避免把整页的字符全翻出来。

**`Line.assemble_html` 做跨连字符处理。** 它把子 span 的 html 串起来，用 `remove_tags(template).strip()` 取纯文本，然后看 `parent_structure` 里的下一个块：`strip_trailing_hyphens(raw_text, next_line_raw_text, template)` 只在 `HYPHEN_REGEX`（行尾连字符）且 `NEXT_LOWER_REGEX`（下一行以小写字母开头）同时成立时，用 `replace_last` 删掉最后一个连字符。末行则 `template.strip(" ")`。

## 关键取舍

**源码事实：** `marker/schema/document.py`（110 行）`get_page` 的源码注释原文是「get_block is the hottest primitive in the pipeline; keep page lookup O(1). Rebuild the index on a miss so it self-heals if pages change」，实现为查 `_page_index`（`PrivateAttr`）、miss 时 `{p.page_id: p for p in self.pages}` 重建。`marker/schema/blocks/base.py`（407 行）`structure_index` 的 docstring 原文点名「turning the per-block get_next_block/get_prev_block scans (and the O(n^2) loops in ListProcessor/BlockquoteProcessor) into O(1) lookups」，缓存校验条件是 `idx >= len(structure) or structure[idx] != block_id`。`PageGroup.replace_block`（`schema/groups/page.py`，379 行）先 `add_full_block` 再递归 `child.replace_block`，最后 `block.removed = True`。`Line.strip_trailing_hyphens`（`schema/text/line.py`，123 行）只在 `HYPHEN_REGEX` 与 `NEXT_LOWER_REGEX` 同时命中时删连字符。

**架构推论：** 「id 寻址而非对象引用」让块替换统一成一个入口，代价是每次访问都要走 `document.get_block` 的字典查找。

**架构推论：** 两处自愈缓存（`_page_index` / `_structure_index`）说明性能瓶颈是实测出来的，不是臆测——注释直接点名 O(n^2) 的具体调用方。

**架构推论：** `contained_blocks` 对 Line→Span→Char 的剪枝，是「递归遍历必须可按类型裁剪」的现实需求。

**而有一处主核明显更强：「结构变更要能被事务化与回放」。** marker 的 `replace_block` 原地改 structure 列表，中途失败没有回滚；主核用 WAL + `db_checkpoint`（`engine/db/include/db.h`）让页修改可崩溃恢复，`db_abandon` 甚至专门模拟 kill -9 来验证恢复。

对 agent 工程最直接的价值有五条。其一，**用稳定 id 而非对象引用**做节点寻址。其二，**热路径加自愈缓存**。其三，**删除用标记而非物理抹除**。其四，**性能瓶颈要能被剖析定位**。其五，**结构变更要能事务化回滚**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/schema/document.py` | `Document` / `DocumentOutput` | 文档树根与渲染结果容器 |
| `marker/schema/document.py` | `get_page` | 自愈 O(1) 页索引（110 行） |
| `marker/schema/document.py` | `get_next_block` | 跨页找下一块，支持忽略类型 |
| `marker/schema/document.py` | `contained_blocks` | 递归收集带类型剪枝 |
| `marker/schema/blocks/base.py` | `Block` / `structure_index` | 块基类与自愈位置缓存（407 行） |
| `marker/schema/blocks/base.py` | `BlockId` | `/page/3/Text/12` 式寻址 |
| `marker/schema/text/line.py` | `Line` / `strip_trailing_hyphens` | 行渲染与跨行连字符（123 行） |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/schema/document.py](https://github.com/datalab-to/marker/blob/main/marker/schema/document.py)
- [pydantic BaseModel 文档](https://docs.pydantic.dev/latest/concepts/models/)
- [主核 engine/db 公共 API](https://github.com/yinchengwang/projects/blob/main/engine/db/include/db.h)

## 与主核 / AI 的关系

文档树的「id 寻址 + 自愈索引」与主核（多模态数据库内核）在**「用稳定标识代替对象引用、用可观测量证明加速」**上同构。

**「BlockId 字符串寻址」对应主核的 RID / blob_id。** `db.h` 里 `db_blob_id` 是 `uint64_t`、图的 `db_graph_rid` 是「RID 的 u64 编码，不透明，调用方只用来回传」，节点槽和边槽各有独立 RID 空间「id 不能互相比较」——和 marker 用 `BlockId(page_id, block_id, block_type)` 三元组唯一定位一个块是同一种「逻辑地址」思路。

**「`get_page` 自愈缓存」对应主核的 buffer pool 页缓存。** 两者的共同纪律是：热路径不反复做 O(n) 查找，缓存未命中就重建。marker 用 `_page_index`，主核用 pager 的页框映射与共享缓冲池（`db_connect` 的注释明说连接间共享缓冲池）。

**「`removed=True` 软删除」对应主核 MVCC 与 blob 不可变对象。** `db.h` 明说 blob「对象不可变，没有 xmin/xmax，没有 MVCC」，而关系模态走版本链——marker 的块替换保留旧对象只打标记，是同一套「不原地抹掉历史」的保守做法。

**「`structure_index` 的 O(1) 化」对应主核 `EXPLAIN ANALYZE` 的执行路径意识。** 源码注释直接点名把「O(n^2) loops in ListProcessor/BlockquoteProcessor」变成 O(1)，这是性能剖析驱动的重构；主核用 `db_blob_page_reads` / `db_vec_page_reads` / `db_graph_reads` 这类诊断计数器把「少读了」变成可测量的事实。

对 agent 工程的启示：其一，**用稳定 id 而非对象引用**做节点寻址；其二，**热路径加自愈缓存**；其三，**删除用标记而非物理抹除**；其四，**性能瓶颈要能被剖析定位**；其五，**结构变更要能事务化回滚**。
