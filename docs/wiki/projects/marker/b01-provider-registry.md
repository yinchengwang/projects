---
project: marker
feature: provider-registry
title: 格式后端选择
page_type: feature
schema_version: 1
refs:
  - path: marker/providers/registry.py
    symbols: [provider_from_filepath, provider_from_ext, DOCTYPE_MATCHERS]
  - path: marker/providers/__init__.py
    symbols: [BaseProvider, ProviderOutput, ProviderPageLines]
---
## 一句话职责

在转换开始前判定输入文件到底是什么格式，并选出对应 provider（PDF / 图片 / HTML / EPUB / DOCX / XLSX / PPTX），让后续 builder 只面对统一的「页 + 文本行」接口。

## 机制是什么

`providers/registry.py` 只有 83 行，做两件事：**内容嗅探优先，扩展名兜底**。

`DOCTYPE_MATCHERS` 是一张「逻辑格式 → filetype matcher 类列表」的表：`"image": IMAGE`、`"pdf": [archive.Pdf]`、`"epub": [archive.Epub]`、`"doc": [document.Docx]`、`"xls": [document.Xlsx]`、`"ppt": [document.Pptx]`。`load_matchers(doctype)` 把每个类实例化，`load_extensions(doctype)` 取每个类的 `EXTENSION`。

`provider_from_filepath(filepath)` 的判定顺序是硬编码的：

1. `filetype.image_match(filepath)` 非空 → `ImageProvider`；
2. `file_match(filepath, load_matchers("pdf"))` → `PdfProvider`；
3. 依次 epub / doc / xls / ppt；
4. 用 `open(filepath, "r", encoding="utf-8")` + `BeautifulSoup(f.read(), "html.parser")`，`bool(soup.find())` 为真 → `HTMLProvider`；
5. 前面全失败 → `provider_from_ext(filepath)` 兜底。

注意第 4 步包在 `try/except Exception: pass` 里——二进制文件读成 UTF-8 会抛异常，这时静默跳过 HTML 判定。

`provider_from_ext` 纯看扩展名：`filepath.rsplit(".", 1)[-1].strip()`，空扩展名默认 `PdfProvider`；依次比对 image/pdf/doc/xls/ppt/epub 的 `EXTENSION` 列表，`ext in ["html"]` 给 `HTMLProvider`，最后是 `PdfProvider`。**「PDF 是默认格式」这一点贯穿整个注册表**——因为 marker 的主战场就是 PDF。

`BaseProvider`（`providers/__init__.py`，83 行）是所有后端的契约：`__len__`、`get_images(idxs, dpi)`、`get_page_bbox(idx)`、`get_page_lines(idx)`、`get_page_refs(idx)`，加 `__enter__`/`__exit__` 上下文管理。它还有一个静态工具 `get_font_css()`，用 weasyprint 的 `CSS` / `FontConfiguration` 生成 `@font-face`（指向 `settings.FONT_PATH`），供需要把 HTML 转 PDF 的后端使用。`ProviderOutput` 是「一行文本」的 pydantic 模型：`line` + `spans` + 可选 `chars`，`raw_text` 属性把 spans 拼起来，`__hash__` 用 `tuple(self.line.polygon.bbox)`。`ProviderPageLines = Dict[int, List[ProviderOutput]]` 是页号到行的映射类型别名。

## 怎么实现的

**「内容嗅探先于扩展名」解决的是「文件后缀骗人」。** 一个扫描件可能叫 `.pdf` 但内容是图片，一个网页存档可能叫 `.txt`；`filetype` 库读文件头签名字节，比后缀可靠。marker 把 PDF 放在嗅探序列第二位（图片之后），是因为图片检测最便宜、最不容易误判。

**HTML 判定放在最后且用 BeautifulSoup。** `filetype` 没有 HTML 签名，所以只能尝试 decode 后看有没有 HTML 标签。这里有个细节：`soup.find()` 只要找到任意一个标签就返回真——连 `<br>` 这种极简片段也算，所以真正的兜底逻辑是「如果连标签都没有，就按扩展名猜」。

**provider 的生命周期由 converter 管。** `PdfConverter.build_document` 用 `with provider_cls(filepath, self.config) as provider:` ——所以 provider 的 `__exit__` 负责释放文件句柄；`PdfProvider.get_doc()` 用 `@contextlib.contextmanager` 每次 `pdfium.PdfDocument(path)` 开一个临时文档、`finally: doc.close()`，因为 pypdfium2 不是线程安全的，渲染必须「开—渲染—关」而非长期持有。

## 关键取舍

**源码事实：** `marker/providers/registry.py`（83 行）`provider_from_filepath` 的判定顺序是 image → pdf → epub → doc → xls → ppt → HTML（`BeautifulSoup(f.read(), "html.parser")` + `bool(soup.find())`，包在 `try/except Exception: pass` 里）→ `provider_from_ext` 兜底。`DOCTYPE_MATCHERS` 把 `"image": IMAGE`、`"pdf": [archive.Pdf]` 等映射到 filetype matcher 类，`load_extensions` 取类的 `EXTENSION`。`provider_from_ext` 空扩展名与未知扩展名都返回 `PdfProvider`。`marker/providers/__init__.py`（83 行）`BaseProvider` 声明 `get_images` / `get_page_bbox` / `get_page_lines` / `get_page_refs` 与 `__enter__`/`__exit__`，`ProviderOutput` 有 `raw_text` 属性与基于 bbox 的 `__hash__`。

**架构推论：** 「内容嗅探优先」让后缀不可信的输入也能正确分派，代价是要读文件头/试解码。

**架构推论：** HTML 判定放最后且吞异常，说明注册表优先保证「不因判定失败而崩」，宁可回退到扩展名。

**架构推论：** `PdfProvider` 作为双重默认（空扩展名 + 未知扩展名）说明 PDF 是主路径，其他格式是扩展。

**而有一处主核明显更强：「格式判定结果要能对外声明与查询」。** marker 的 `provider_from_filepath` 返回的类只在进程内使用，用户看不到「为什么这个文件被判成 PDF」；主核的 `db.h` 里 `DB_E_NOTSUP`（「操作不支持（能力协商）」）与 `db_graph_exists` / `db_vec_exists` / `db_ft_exists` / `db_ts_exists` 等 existence API，让「这个库支持哪些模态」成为公开可查询的状态。

对 agent 工程最直接的价值有五条。其一，**内容嗅探优先于后缀**。其二，**判定失败要有兜底且不能崩**。其三，**统一接口隔离格式差异**。其四，**资源生命周期用上下文管理器**。其五，**能力/类型判定要能对外声明**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/providers/registry.py` | `provider_from_filepath` | 内容嗅探分派（83 行） |
| `marker/providers/registry.py` | `provider_from_ext` | 扩展名兜底，PDF 默认 |
| `marker/providers/registry.py` | `DOCTYPE_MATCHERS` | 格式 → filetype matcher 表 |
| `marker/providers/__init__.py` | `BaseProvider` | 后端契约 + 上下文管理 |
| `marker/providers/__init__.py` | `ProviderOutput` / `ProviderPageLines` | 文本行模型与页行映射 |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/providers/registry.py](https://github.com/datalab-to/marker/blob/main/marker/providers/registry.py)
- [filetype 库（文件签名检测）](https://github.com/h2non/filetype.py)
- [主核 engine/db 公共 API](https://github.com/yinchengwang/projects/blob/main/engine/db/include/db.h)

## 与主核 / AI 的关系

格式后端的「内容嗅探 + 扩展名兜底」与主核（多模态数据库内核）在**「入口分流要把不确定性收敛成明确类型」**上同构。

**「`provider_from_filepath` 的嗅探序列」对应主核的多模态分流。** `db.h` 公开了 blob / graph / vector / full-text / geo / timeseries 六种模态，每种都有自己的 `db_*_exists` 与专用 API（如 `db_blob_create`、`db_vec_create`、`db_ft_add`）——主核在「这个库有哪些模态」上走显式声明，marker 在「这个文件是什么格式」上走自动嗅探，两者的目标都是让后续路径拿到确定的类型。

**「`PdfProvider` 双重默认」对应主核「没有图」与「图是空的」要区分。** `db_graph_exists` 注释明说「没建图时 graph_nodes / graph_edges 这两张表也不存在」——默认不是「空」，而是「不存在」；marker 的未知扩展名默认当 PDF，是另一种「默认路径」选择。

**「`ProviderOutput` 统一行模型」对应主核的虚拟表元数据路径。** `ft_docs` / `geo_points` / `ts_readings` 把各模态的元数据暴露成统一 SQL 表，让上游不必知道内部实现；`ProviderOutput.line/spans/chars` 让 builder 不必知道文本来自 pdftext 还是 OCR。

**「`get_doc()` 开—渲染—关」对应主核的连接模型。** `db_connect` 的注释说「共享：缓冲池、catalog、WAL；不共享：当前事务号、当前快照」——marker 因为 pypdfium2 非线程安全而选择每次临时开文档，主核用连接抽象实现并发隔离，都是「资源所有权要Explicit」。

对 agent 工程的启示：其一，**内容嗅探优先于后缀**；其二，**判定失败要有兜底且不能崩**；其三，**统一接口隔离格式差异**；其四，**资源生命周期用上下文管理器**；其五，**能力/类型判定要能对外声明**。
