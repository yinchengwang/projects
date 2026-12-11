# 5 个「已有 v1 wiki」项目的 manifest 处置说明

## 现状

这 5 个项目既在本轮 42 个盘点清单里，**又**已有 v1 版 wiki（每个 10 页真实正文 + 10 页 manifest）：

| 项目 | 目录 | 现有 v1 页 | 本轮盘点条数 |
|---|---|---:|---:|
| mem0 | `docs/wiki/projects/mem0` | 10 | 48 |
| TransformerEngine | `docs/wiki/projects/transformer-engine` | 10 | 60 |
| DeepSpeed | `docs/wiki/projects/deepspeed` | 10 | 54 |
| TGI | `docs/wiki/projects/tgi` | 10 | 56 |
| Megatron-LM | `docs/wiki/projects/megatron-lm` | 10 | 107 |

标题层面几乎不重合（重合 0–2 条）：v1 是按模块切的粗粒度页，v2 盘点是按机制切的细粒度页，两者不是同一套分法。

## 为什么没有覆盖它们的 manifest

`gen_project_manifests.py` 刻意跳过已有 `_manifest.yml` 的目录，理由有两条：

1. **覆盖会破坏 refs 契约**。`wiki_manifest_lint.lint_page_refs` 要求「页面里写出的 refs 与 manifest 逐条相等」。v1 那 10 页的 refs 是按各自的源码落点写的；生成的 v2 manifest 用的是项目级共用锚点（`SOURCE_REFS`），与既有页面必然失配，覆盖后这 5 个项目的 50 页会全部报 refs 不符。

2. **v1 正文是真实内容，不该被生成器擦掉**。这 10 页已经通过门禁、能被检索；在没有对应 v2 正文之前删 manifest，等于让这 50 页失去契约归属。

## 正确的处置时机

写这 5 个项目的 v2 正文页时，**逐项目**走这一步：

1. 保留 v1 的 `_manifest.yml` 与 10 页不动；
2. 新写的 v2 页追加到同一个 manifest 的 `pages` 列表末尾（`schema_version` 升到 2）；
3. 全部 v2 页写完后，再决定 v1 那 10 页是保留（作为粗粒度索引）还是归档。

在此之前，这 5 个项目的状态账本 `state` 仍是 `inventoried`（盘点完成、正文未写），与另外 35 个项目一致。

## 与另外 35 个项目的差别

那 35 个是新目录：`_manifest.yml` 的 `refs` 是项目级共用锚点，属于**占位**，写每一页时必须替换成该页真正引用的文件与符号。这在 `gen_project_manifests.py` 的 `SOURCE_REFS` 注释里已写明。
