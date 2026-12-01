---
project: open-webui
feature: async-db
title: 双引擎数据库层
page_type: feature
schema_version: 1
refs:
  - path: backend/open_webui/internal/db.py
    symbols: [get_async_db, get_async_db_context, JSONField, dumps_json_for_db, _make_async_url, RDSIAMTokenAuth]
---
## 一句话职责

在启动时建好同步与异步两套 SQLAlchemy 引擎，统一 JSON 编解码与 SQLite PRAGMA，并为运行时代码提供短生命周期的异步会话上下文。

## 机制是什么

**open-webui 把数据库访问分成两个世界**：同步引擎只用于「启动期」——迁移、配置加载、Alembic、健康检查；异步引擎用于「所有运行时操作」。文件顶部注释写得很直白：`# Sync engine (used only for: startup migrations, config loading, Alembic, peewee migration, health checks)` 与 `# Async engine (used for all runtime database operations)`。

**这个分层解决的是 FastAPI 异步请求里不能阻塞事件循环的问题**。运行时代码通过 `get_async_db()`（`@asynccontextmanager`）拿 session，`async with` 退出即关闭；依赖注入场景用 `get_async_session()` 生成器；`get_async_db_context(db=None)` 则在开启 `DATABASE_ENABLE_SESSION_SHARING` 且传入了现成 session 时直接复用，否则新建一个。

**JSON 存储有一个专门的坑**。PostgreSQL 的 `json` 类型会原样保存 `\u0000` 转义，但任何 `->` / `->>` / `#>>` 操作碰到它就报错——docstring 直言 "one such row breaks any query navigating the column"；孤立代理项则直接被拒绝。`dumps_json_for_db` 是**所有 JSON 写入的唯一路径**：先 `JSONCodec.dumps(value, ensure_ascii=False)`，若发现 `\u0000` 或非 ASCII 且含代理项，就用 `strip_unstorable_json` 清洗后重新序列化。**「单点清洗」让每个模型都不必自己记着这件事**。

**`JSONField(types.TypeDecorator)` 是把上述能力接到 SQLAlchemy 的桥**：`impl = types.UnicodeText`、`cache_ok = True`，`process_bind_param` 调 `dumps_json_for_db`，`process_result_value` 调 `JSONCodec.loads`。**用 TEXT 而非原生 JSON 是为了 SQLite/PostgreSQL 可移植**——docstring 写明 "Used instead of native JSON columns for portability across SQLite and PostgreSQL."

## 怎么实现的

**URL 规范化分两个阶段**：`extract_ssl_params_from_url` 从 PostgreSQL URL 里剥出 `sslmode` / `sslrootcert` / `sslcert` / `sslkey` / `sslcrl`（优先 `sslmode` 而非裸 `ssl`），返回 `(干净 URL, ssl_dict)`；同步引擎用 `reattach_ssl_params_to_url` 把参数以 libpq 规范形式贴回去给 psycopg2/Alembic；异步引擎则走 `_make_async_url`：SQLite 换成 `sqlite+aiosqlite://`，`postgresql://` / `postgres://` / `postgresql+psycopg2://` 统一换成 `postgresql+psycopg://`，注释说明 psycopg v3 原生讲 libpq，"all standard connection-string parameters ... are passed through without any translation"。**同步和异步对 SSL 参数的处理故意不同**，因为两个驱动的能力不同。

**`_json_codec_kwargs` 给两个 `create_engine` 包装器设 `json_serializer=dumps_json_for_db` / `json_deserializer=JSONCodec.loads`**，注释点明原生 JSON 列默认走 stdlib json，这里换成应用 codec。

**SQLite 侧有两段硬核处理**。其一，`on_connect` 事件里 `_apply_sqlite_pragmas` 配置 WAL/DELETE journal、synchronous、busy_timeout、cache_size、temp_store、mmap_size、journal_size_limit，**每个 PRAGMA 在环境变量为空时跳过，允许 opt-out**。其二，注册了一个自定义 `like` 函数（2 参和 3 参各一次）来模拟 ILIKE：把 `%` / `_` 模式编译成正则，用原子组 `(?>.*?segment)` 保证 `%` 不回溯，缓存最多 512 条，注释解释 "SQLite LIKE folds ASCII only; SQLAlchemy SQLite ILIKE compiles to lower(x) LIKE lower(?)"。

**异步 SQLite 连接池默认 512**（`DATABASE_POOL_SIZE` 未设正数时），注释 "Generous default — async coroutines + no session sharing = high connection demand."；并且**不设 `pool_pre_ping`**，因为本地文件不会掉连接，ping 要付一次 worker-thread 往返加 SELECT 1。还有一个 `handle_error` 监听器：若原始异常是 `asyncio.CancelledError`，设 `context.is_disconnect = False`，注释 "invalidating here would close the connection inside the cancelled task, and that close is lost"——**防止被取消的任务错误地关闭连接**。

**`RDSIAMTokenAuth` 支持 AWS RDS IAM 临时口令**：`_refresh_after = timedelta(minutes=14)`，`get_password` 在 token 未过期时复用，否则用 boto3 `generate_db_auth_token` 重取；`enable_iam_token_auth` 通过 `do_connect` 事件注入，**但会校验 host/port/user 是否匹配签发对象**，不匹配就 warn 并跳过，注释 "The token is bound to one host/port/user pair; leave other databases on their own credentials."

**`strip_nul_from_json` 是运维工具**：遍历 `information_schema.columns` 找所有 `json` 列，用 `strpos(column::text, '\u0000')` 找历史脏行（注释 "json keeps its input text verbatim, so the escape is findable without parsing every row"），按 `ctid` 逐行 UPDATE。

## 关键取舍

**源码事实：** `backend/open_webui/internal/db.py`（583 行）顶部注释区分 sync/async 引擎用途；`dumps_json_for_db`（第 130 行）docstring 写明 PostgreSQL `json` 列的 `\u0000` 会让 `->`/`->>`/`#>>` 失败；`JSONField`（第 172 行）`impl = types.UnicodeText`、`cache_ok = True`；`_make_async_url`（第 283 行）把 psycopg2 URL 换成 `postgresql+psycopg://`，SQLite 换 `sqlite+aiosqlite://`；SQLite async 池默认 `512`（第 510 行），注释 "Generous default"；第 523 行 `handle_error` 监听 `CancelledError` 设 `is_disconnect = False`；`RDSIAMTokenAuth`（第 212 行）`_refresh_after = 14` 分钟，`enable_iam_token_auth`（第 260 行）校验 host/port/user；`strip_nul_from_json`（第 145 行）用 `strpos` + `ctid` 修复历史数据。

**架构推论：** 「同步仅启动期、异步管运行时」把阻塞操作关在启动阶段——**事件循环不被数据库 I/O 卡住**。

**架构推论：** 「所有 JSON 写入走单一函数」把数据清洗收敛到一个点——**新模型不必知道 PostgreSQL json 的坑**。

**架构推论：** 「SQLite 自定义 LIKE 函数」用可移植性换一点点复杂度——**同一套 ORM 代码跑两种数据库**。

**架构推论：** 「取消任务不关连接」是对异步取消语义的深入理解——**取消不是断线信号**。

**而有一处主核明显更强：「连接池与会话状态的可观测性」。** 主核有 `pg_stat_activity`（每个后端的 state、wait_event_type、query）、`pg_stat_database`（连接数、事务数）、`EXPLAIN ANALYZE`（真实执行统计）；open-webui 的池大小、会话生命周期、JSON 清洗都是代码里的常量与事件监听，**没有系统视图能回答「当前多少连接、会话在做什么、哪行 JSON 被清洗过」**。

对 agent 工程最直接的价值有五条。其一，**「同步/异步引擎按生命周期分层」**：agent 的阻塞操作只在启动期。其二，**「数据清洗走单一路径」**：agent 的序列化要有唯一入口。其三，**「可移植性用适配层换取」**：agent 的多后端要有一层薄适配。其四，**「取消不等于断线」**：agent 的异步任务要正确处理取消。其五，**「连接池与会话要可观测」**：agent 的资源状态要能查。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/internal/db.py` | `dumps_json_for_db` | JSON 写入单点清洗（去 NUL/代理项） |
| `backend/open_webui/internal/db.py` | `strip_unstorable_json` | 递归清洗不可存储字符 |
| `backend/open_webui/internal/db.py` | `JSONField` | TEXT 后端 JSON 类型装饰器 |
| `backend/open_webui/internal/db.py` | `_make_async_url` | 同步 URL → 异步驱动 URL |
| `backend/open_webui/internal/db.py` | `get_async_db` / `get_async_db_context` | 运行时异步会话上下文 |
| `backend/open_webui/internal/db.py` | `RDSIAMTokenAuth` | AWS IAM 临时口令（14 分钟刷新） |
| `backend/open_webui/internal/db.py` | `strip_nul_from_json` | 历史脏数据运维修复 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 数据库层源码：backend/open_webui/internal/db.py](https://github.com/open-webui/open-webui/blob/main/backend/open_webui/internal/db.py)
- [SQLAlchemy 异步引擎文档](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html)
- [PostgreSQL json 类型文档](https://www.postgresql.org/docs/current/datatype-json.html)

## 与主核 / AI 的关系

open-webui 的双引擎数据库层与多模态数据库内核在「**如何让同一份业务代码跑在不同存储后端上，同时守住数据质量**」这个问题上同构——而 PG 的连接管理、类型系统与 `pg_stat_activity` 是经典答案。

**「同步仅启动期、异步管运行时」在主核里对应后台 worker 与前端的连接分工。** PG 的 autovacuum、checkpointer 是独立后台进程，不占用客户端连接槽；open-webui 把迁移与配置加载放在同步引擎，运行时全走异步池——**「不同生命周期的数据库操作要分开」**。

**「JSON 写入单点清洗」在主核里对应 `to_jsonb` 的类型转换。** PG 在转换时统一处理非法字符，open-webui 用 `dumps_json_for_db` 做同一件事——**「序列化要集中」**。

**「SQLite 自定义 LIKE 函数」在主核里对应 `ILIKE` 与排序规则（collation）。** 主核用内核实现语义，open-webui 用注册函数模拟——**「可移植性要靠适配层」**。

**「取消不关连接」在主核里对应 `pg_terminate_backend` 与 `pg_cancel_backend` 的区别。** PG 明确区分「取消查询」与「终止连接」，open-webui 把 `CancelledError` 当作前者——**「取消任务不等于断线」**。

**「连接池与会话可观测性」在主核里有教科书级对应：`pg_stat_activity` / `pg_stat_database` / `EXPLAIN ANALYZE`。** 主核能查连接数、等待事件、真实执行统计，open-webui 的池与清洗都藏在代码里——**「资源状态要能像系统表一样查询」是 agent 工程要补的一课**。

对 agent 工程最直接的价值有五条。其一，**「同步/异步引擎按生命周期分层」**：agent 的阻塞操作只在启动期。其二，**「数据清洗走单一路径」**：agent 的序列化要有唯一入口。其三，**「可移植性用适配层换取」**：agent 的多后端要有一层薄适配。其四，**「取消不等于断线」**：agent 的异步任务要正确处理取消。其五，**「连接池与会话要可观测」**：agent 的资源状态要能查。
