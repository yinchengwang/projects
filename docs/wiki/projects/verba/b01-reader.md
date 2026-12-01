---
project: verba
feature: reader
title: 文档读取器
page_type: feature
schema_version: 1
refs:
  - path: goldenverba/components/reader/BasicReader.py
    symbols: [BasicReader]
  - path: goldenverba/components/reader/GitReader.py
    symbols: [GitReader]
---
## 一句话职责

把 20 多种文件类型（文本/代码/PDF/DOCX/表格）与 Git 仓库转成统一的 Document，并声明各自需要的库。

## 机制是什么

**Verba 有七个 Reader 实现**：`BasicReader`（文本/代码/PDF/DOCX/CSV/Excel）、`GitReader`（代码仓库）、`HTMLReader`、`FirecrawlReader`（网页）、`AssemblyAIReader`（音频转写）、`UnstructuredReader`、`UpstageDocumentParseReader`。

**`BasicReader` 的特点**：**一个 reader 支持 20+ 扩展名**（**`.txt` / `.py` / `.pdf` / `.docx` / `.xlsx` / `.csv` / `.tsx` / `.go` / `.rs` / `.swift` …**），**按扩展名分派到不同的解析库**。

**第二个要点是「依赖显式声明」**——**`requires_library = ["pypdf", "docx", "spacy", "pandas", "openpyxl"]`**。**这与 `VerbaComponent.check_available()` 配合**：**缺库时这个 reader 在界面上不可用**。

**第三个要点是 `GitReader`**——**把整个代码仓库作为文档源**，**这在其他 RAG 项目里不常见**。

## 怎么实现的

**`BasicReader` 的声明**：

```python
class BasicReader(Reader):
    """
    The BasicReader reads text, code, PDF, DOCX, CSV, and Excel files.
    """
    def __init__(self):
        super().__init__()
        self.name = "Default"
        self.description = "Ingests text, code, PDF, DOCX, CSV, and Excel files"
        self.requires_library = ["pypdf", "docx", "spacy", "pandas", "openpyxl"]
        self.extension = [".txt", ".py", ".js", ".html", ".css", ".md", ".mdx",
                          ".json", ".pdf", ".docx", ".pptx", ".xlsx", ".xls",
                          ".csv", ".ts", ".tsx", ".vue", ".svelte", ".astro",
                          ".php", ".rb", ".go", ".rs", ".swift", ".kt", ...]
```

**「一个列表声明所有支持的扩展名」**——**前端据此决定「这个文件能不能传」**。**「能力声明驱动 UI」**。

**`requires_library` 与扩展名的关系**：**PDF 需要 pypdf、DOCX 需要 docx、Excel 需要 pandas/openpyxl**——**「格式 → 依赖库」的映射隐含在 reader 里**。

**`GitReader`（211 行）**——**专门处理代码仓库**。**代码文件的切分与自然语言不同**（**要按函数/类边界**），**所以单独一个 reader**。

**「Reader 用 `type` 区分 FILE / URL」**——**`Reader.__init__` 里 `self.type = "FILE"  # "URL"`**，**注释说明还有 URL 类型**。**「类型是开放枚举」**。

## 关键取舍

**源码事实：** `goldenverba/components/reader/BasicReader.py`（325 行）定义 `class BasicReader(Reader)`（docstring「reads text, code, PDF, DOCX, CSV, and Excel files」，`requires_library = ["pypdf", "docx", "spacy", "pandas", "openpyxl"]`，`extension` 含 20+ 种后缀）；`goldenverba/components/reader/GitReader.py`（211 行）定义 `class GitReader`。`components/interfaces.py` 中 `Reader.__init__` 设 `self.type = "FILE"  # "URL"` 与默认 extension 列表，`load()` 抛 NotImplementedError。

**架构推论：** 「一个 reader 支持多格式并按扩展名分派」是**「入口收敛、内部发散」**。**用户只看到一个「Default」reader**，**内部按格式选库**。

**架构推论：** 「依赖显式声明驱动可用性」是**「能力探测与组件声明结合」**。**缺库时 UI 直接置灰**，**比运行时报错友好**。

**架构推论：** 「代码仓库单独 reader」是**「不同内容形态需要不同处理」**。**代码有结构边界，不能用普通文本切分**。

**架构推论：** 「类型是开放枚举（FILE/URL）」是**「用字符串类型表达分类」**。**灵活但缺乏编译期检查**。

**而有一处主核明显更强：「格式解析错误要能定位到具体文件与行」。** **Verba 的 reader 解析失败通常只给出异常**；**PG 的 `COPY` 会指出「第 N 行第 M 列格式错误」**。

对 agent 工程最直接的价值有五条。其一，**「入口收敛、内部发散」**：agent 的多格式输入用一个入口。其二，**「依赖声明驱动可用性」**：agent 的工具缺依赖时置灰。其三，**「不同内容形态不同处理」**：agent 的代码与文本要分开。其四，**「开放枚举要文档化」**：agent 的类型取值要说明。其五，**「解析错误要能定位」**：agent 的输入错误要指出位置。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `goldenverba/components/reader/BasicReader.py` | `BasicReader` | 多格式读取器（325 行） |
| `goldenverba/components/reader/BasicReader.py` | `requires_library` | 显式依赖声明 |
| `goldenverba/components/reader/BasicReader.py` | `extension` | 20+ 扩展名列表 |
| `goldenverba/components/reader/GitReader.py` | `GitReader` | 代码仓库读取器（211 行） |
| `goldenverba/components/interfaces.py` | `Reader` | 读取器接口（type=FILE/URL） |

## 参考

- [Verba 源码仓库](https://github.com/weaviate/verba)
- [Verba 源码：goldenverba/components/reader/BasicReader.py](https://github.com/weaviate/verba/blob/main/goldenverba/components/reader/BasicReader.py)
- [Unstructured 文档解析项目](https://github.com/Unstructured-IO/unstructured)
- [PostgreSQL `COPY` 错误定位](https://www.postgresql.org/docs/current/sql-copy.html)

## 与主核 / AI 的关系

Verba 的读取器与主核（多模态数据库内核）在「**多格式入口怎么收敛、依赖怎么驱动可用性**」这个问题上同构。

**「一个 reader 支持多格式并按扩展名分派」在主核里有极其精确的对应：PostgreSQL 的类型输入函数注册（`pg_type.typinput`）。** **PG 按类型 OID 找到对应输入函数**，**用户只写「一个值」，内核按类型分派解析**——**「入口统一、内部分派」**。

**「依赖显式声明驱动 UI 置灰」在主核里有极其精确的对应：`engine/db/tools/check_deps.sh` 依赖方向门禁。** **主核在构建时检查「L1 只依赖 common」，Verba 在运行时检查「库都在」**——**「依赖显式声明 + 检查」**。

**「代码仓库单独 reader」在主核里有精确对应：PG 的 `pg_am` 各访问方法。** **不同数据形态（普通表 / 分区 / 外部表）用不同访问方法**——**「形态不同、处理不同」**。

**「开放枚举（FILE/URL）」在主核里有对照**：**PG 的 `pg_class.relkind` 是字符枚举（r/v/m/f…）**，**同样是字符串分类**——**灵活但靠约定**。

**「解析错误要能定位」在主核里有教科书级对应：PG 的 `COPY` 错误消息（「ERROR: invalid input syntax for type integer: "abc" at line 3」）**——**精确到行与值**。

对 agent 工程最直接的价值有五条。其一，**「入口收敛、内部发散」**：agent 的多格式输入用一个入口。其二，**「依赖声明驱动可用性」**：agent 的工具缺依赖时置灰。其三，**「不同内容形态不同处理」**：agent 的代码与文本要分开。其四，**「开放枚举要文档化」**：agent 的类型取值要说明。其五，**「解析错误要能定位到位置」**：agent 的输入错误要指出位置。**
