---
project: qanything
feature: api-security
title: Sanic API 路由与路径安全
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/qanything_server/sanic_api.py
    symbols: [init_local_doc_qa, start_server_and_open_browser]
  - path: qanything_kernel/utils/path_security.py
    symbols: [validate_filename, safe_join]
---
## 一句话职责

注册问答系统的全部 HTTP 路由并在启动时初始化单例 `LocalDocQA`，同时用 `validate_filename` + `safe_join` 阻止用户可控的文件名逃逸出上传根目录。

## 机制是什么

`sanic_api.py`（104 行）是一个**薄入口层**：`app.before_server_start` 里 `init_local_doc_qa` 构造一个 `LocalDocQA(args.port)` 并 `init_cfg(args)`，存进 `app.ctx.local_doc_qa` 供所有 handler 共享；然后把二十多个 handler 用 `app.add_route` 注册到 `/api/local_doc_qa/...`。请求体上限设为 `128 * 1024 * 1024`（128MB），静态资源挂 `/qanything/`。

`path_security.py`（52 行）是近期安全修复的产物（克隆 commit `0698b62 fix: prevent upload filename path traversal`），提供两个函数：

- **`validate_filename`**：校验文件名是单个非目录组件——NFKC 归一化、拒绝 `.`/`..`、控制字符、路径分隔符（`/ \ \x00 :`）、绝对/UNC/盘符路径、尾部空格点、Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）。
- **`safe_join`**：`os.path.realpath` 解析 base 与候选，`os.path.commonpath` 必须在 base 下，否则抛 `ValueError("path escapes its permitted directory")`。

**「入口薄 + 安全下沉到工具函数」是这里的架构选择**：路由本身不处理业务逻辑，路径校验集中在 utils 里被 `general_document.py` / `docstrore.py` 等多处调用。

## 怎么实现的

**启动顺序：** `init_local_doc_qa` 在 `before_server_start` 构造并配置 `LocalDocQA`（内部创建 embeddings/rerank/MySQL/Milvus/ES/ParentRetriever 六个组件），打印 `init local_doc_qa cost ...s`；两个 `after_server_start` 监听器分别打印启动耗时、尝试 `webbrowser.open("http://host:port/qanything/")`——**后者用 try/except 包住，服务器环境打不开浏览器也不影响启动**。

**路由清单覆盖了完整业务面：** 新建/删除/重命名知识库、上传文件/网页/FAQ、问答（local_doc_chat）、列表查询、状态查询、清理、文档完整内容、QA 日志、用户 ID、bot 管理、chunk 更新、文件 base64。Handler 实现在 `handler.py`（1475 行），入口只做注册。

**`validate_filename` 的 8 道检查顺序：** ① 非字符串或空 → ValueError；② `unicodedata.normalize("NFKC", filename)`（防止全角/兼容字符绕过）；③ `normalized in {".", ".."}`；④ 控制字符 `ord(char) < 32 or == 127`；⑤ 分隔符 `("/","\\","\x00",":")`；⑥ `PurePosixPath.is_absolute()`；⑦ `PureWindowsPath.is_absolute() or .drive`（挡住 `C:` 与 UNC `\\server\share`）；⑧ `normalized.rstrip(" .") != normalized`（尾部空格/点）；⑨ `stem = normalized.split(".", 1)[0].upper()` 在 `_WINDOWS_RESERVED_NAMES` 里就拒绝。**返回的是原始 filename 而非 normalized**——校验用归一化形式、返回原值，避免改变实际文件名。

**`safe_join` 的路径逃逸判定：** `base = os.path.realpath(os.path.abspath(base_dir))`、`candidate = os.path.realpath(os.path.join(base, *parts))`，`commonpath((base, candidate)) != base` 就拒绝。用 `realpath` 意味着**符号链接逃逸也会被挡住**——这是比字符串前缀检查更严格的做法。`except ValueError` 对应不同盘符（Windows 上 `commonpath` 会抛）。

**调用点：** `general_document.py` 的 `LocalFileForInsert.__init__` 对 URL/本地文件都先 `validate_filename(self.file_name)` 再 `safe_join(UPLOAD_ROOT_PATH, user_id, kb_id, file_id, file_name)`；`docstrore.py` 的 `mget` 取回父文档时也 `validate_filename(file_name)` 再 `safe_join` 重建本地缓存路径。**两个方向（写入、回读）都防守**。

## 关键取舍

**源码事实：** `qanything_kernel/qanything_server/sanic_api.py`（104 行）里 `app.config.REQUEST_MAX_SIZE = 128 * 1024 * 1024`；`init_local_doc_qa` 在 `before_server_start` 构造单例；`start_server_and_open_browser` 用 try/except 包住 `webbrowser.open`。`path_security.py`（52 行）里 `validate_filename` 用 `unicodedata.normalize("NFKC", ...)`，拒绝 `PureWindowsPath(normalized).drive`，并返回原始 `filename`；`safe_join` 用 `os.path.realpath` + `os.path.commonpath`，注释「Join paths and reject any result outside base_dir」。克隆 HEAD commit 信息为 `fix: prevent upload filename path traversal`。

**架构推论：** 「NFKC 归一化校验 + 返回原值」兼顾安全与行为一致，但不同 Unicode 形式的文件名可能指向同一路径，需依赖底层文件系统语义。

**架构推论：** `realpath` 能挡符号链接逃逸，但如果 base 目录本身是符号链接，`realpath(base)` 解析后行为正确——这是有意设计。

**架构推论：** 路径安全函数被多个调用点重复调用（`__init__` 与 `mget`），说明没有在数据源头（上传 API）做一次彻底净化，而是「处处防守」。

**架构推论：** 128MB 请求上限是上传大文件的需求，但没有流式上传/分块，内存压力集中。

**而有一处主核明显更强：「权限检查要由数据层统一强制而非调用点自觉」。** PG 的 `pg_hba.conf` 在连接层做认证、`GRANT/REVOKE` 在对象层做授权、`row_security` 在行层做隔离——**三层强制，不依赖应用记得调用**；QAnything 的 `safe_join` 需要每个调用点都记得用，漏一处就是漏洞（这正是该 commit 修复的问题类型）。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/qanything_server/sanic_api.py` | `init_local_doc_qa` | 启动时构造单例 LocalDocQA |
| `qanything_kernel/qanything_server/sanic_api.py` | `start_server_and_open_browser` | 启动后打开浏览器（软失败） |
| `qanything_kernel/utils/path_security.py` | `validate_filename` | 文件名单组件校验（NFKC + 8 道检查） |
| `qanything_kernel/utils/path_security.py` | `safe_join` | realpath + commonpath 防逃逸 |
| `qanything_kernel/core/retriever/general_document.py` | `LocalFileForInsert` | 调用路径安全函数重建上传路径 |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：path_security.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/utils/path_security.py)
- [OWASP Path Traversal 说明](https://owasp.org/www-community/attacks/Path_Traversal)
- [PostgreSQL 角色与权限文档](https://www.postgresql.org/docs/current/ddl-priv.html)

## 与主核 / AI 的关系

路径安全与主核在「**访问控制放在哪一层**」这个问题上给出两种答案——而 PG 的分层强制是更可靠的参照。

**「validate_filename + safe_join 在调用点」对应 PG 的 `GRANT/REVOKE` 与 `row_security`。** PG 把授权绑在对象与行上，无论应用怎么查都生效；QAnything 的校验是应用工具函数，**必须每个调用点都记得调用**——漏一处就有漏洞，最新 commit 正是修这类问题。

**「NFKC 归一化」对应 PG 的排序规则与 `citext`。** 都在处理「不同表示形式的同一值」问题；PG 的 collation 是声明式且可用于索引，QAnything 的归一化只在校验时做一次、返回值仍是原串。

**「realpath 挡符号链接」对应 PG 的 `pg_locks` 与 `pg_hba.conf`。** PG 的连接层认证与锁管理由系统统一执行；QAnything 的路径检查依赖文件系统语义，且没有「谁访问了哪个文件」的审计视图。

**「128MB 请求上限」对应 PG 的 `max_locks_per_transaction` 等资源上限。** 都是防止单个请求耗尽资源，但 PG 的限额可通过 `ALTER SYSTEM` 调整且有 `pg_settings.source` 追溯，QAnything 硬编码。

**而有一处主核明显更强：「安全策略要集中强制且可查询」。** PG 的 `pg_hba.conf` 是单一认证入口、`information_schema.role_table_grants` 能查授权、`row_security` 是对象属性；QAnything 的安全靠散落的 `safe_join` 调用，**没有「哪些路径被允许、谁在何时访问了什么」的集中视图**。

对 agent 工程最直接的价值有五条。其一，**「文件名校验用 NFKC + 保留名检查」**：防止 Unicode 与 Windows 保留名绕过。其二，**「路径拼接用 realpath + commonpath」**：比字符串前缀更严格。其三，**「入口层保持薄」**：路由只注册、单例在启动时构造。其四，**「浏览器打开这类副作用要软失败」**：服务器环境不能因它崩溃。其五，**「安全要在数据源头做一次并在消费端复核」**：不要只靠单一调用点。
