---
project: txtai
feature: database-sql
title: 文档数据库与 SQL 相似查询
page_type: feature
schema_version: 1
refs:
  - path: src/python/txtai/database/base.py
    symbols: [Database, search, embed, configure, registerfunctions]
  - path: src/python/txtai/database/factory.py
    symbols: [DatabaseFactory, resolve]
  - path: src/python/txtai/database/sql/base.py
    symbols: [SQL, tokenize, parse]
---
## 一句话职责

`Database` 把文档内容以 dict/object 形式持久化到 SQLite/DuckDB/客户端等后端，并自研一个只认识 `select ... from txtai` 的 SQL 子集解析器，把 `similar('...')` 调用替换成占位符，再在查询期回填向量检索得到的 `(indexid, score)`，从而实现「相似度结果 + 结构化 WHERE/ORDER BY/LIMIT」的一次查询。

## 机制是什么

**基类的 docstring 已经把分工定死**：`This class encapsulates a content database used for storing field content as dicts and objects. The database instance works in conjunction with a vector index to execute SQL-driven similarity search.` 即内容由 Database 管，向量由 ANN 管，两者通过 `similar()` 占位符机制拼接。

**`search()` 的 docstring 列出三种查询形态**。其一是「标准相似度查询」——`natural language processing`，只检索内容库拿回 id 对应文档；其二是「相似度查询作为 SQL」——`select * from txtai where similar('natural language processing')`，把相似结果与数据库结果合成一个结果集；其三是「纯 SQL 无相似度」——`select * from txtai where entry > '2021-01-01'`。还给出带附加列与附加子句的例子 `select id, text, score from txtai where similar('nlp')`，以及用 `:name` 绑定参数的 `parameters` 入参。`indexids=True` 时绕过 select 子句直接返回 `[(indexid, score)]`，这是图搜索等内部调用需要的模式。

**占位符机制是整篇的核心技巧**。`Database.search(query, similarity=None, limit=None, parameters=None, indexids=False)` 第一件事是 `if isinstance(query, str): query = self.parse(query)`；随后 `where = query.get("where")`；若 `select` 在 query 中且有 similarity，则对每条相似结果构造正则 `token = re.compile(rf"{Token.SIMILAR_TOKEN}{x}(?!\d)")` 并 `where = token.sub(self.embed(similarity, x), where)`——注意 `(?!\d)` 的注释原文是 `# Match the whole token, so that __SIMILAR__1 doesn't match the start of __SIMILAR__10`，这是为了避免 1 号占位符误替换 10 号。若不是 SQL 查询但有 similarity，则 `where = self.embed(similarity, 0)` 直接构造完整 where。最后 `query["where"] = where` 并 `return self.query(query, limit, parameters, indexids)`。`Token.SIMILAR_TOKEN = "__SIMILAR__"` 定义在 `database/sql/token.py`。

**`SQL` 类是一个自研的极小词法/句法分析器**，docstring 是 `Translates txtai SQL statements into database native queries.`。它只认 `CLAUSES = ["select", "from", "where", "group", "having", "order", "limit", "offset"]` 八个子句。`issql(query)` 的判定极严：先把查询转小写、压成单行、`strip(" ;")`，然后 `return query.startswith("select ") and (" from txtai " in query or query.endswith(" from txtai"))`——不是真正的 `from txtai` 就不算 SQL，整串会走 `{"similar": [[query]]}` 分支退回纯相似度搜索。多语句直接拒绝：`raise SQLError("Multiple SQL statements are not supported. Pass values that contain a semicolon as a bind parameter.")`。

**`configure(config)` 是配置装配中心**：保存 `self.config`；`self.sql = SQL(self)` 把自身作为列名解析器注入；`encoder = self.config.get("objects")` 时用 `EncoderFactory.create(encoder)` 创建对象编码器；从 `config["columns"]` 读 `text`（默认 `"text"`）与 `object`（默认 `"object"`）；`self.store` 的逻辑最有意思——`([] if columns["store"] is None else columns["store"]) if "store" in columns else None`，注释写明 `# JSON data storage. If not set, all columns are stored (default). Otherwise, only columns stored in store list are kept. If store is set to None, no columns are stored.`——三种状态 `None`/`[]`/list 分别表示「全存/不存/只存指定列」。最后 `registerfunctions()` 与 `registerexpressions()` 加载自定义函数与表达式。

## 怎么实现的

**`registerfunctions(config)` 把配置里的函数标准化成 `(name, argcount, fn, deterministic)` 四元组**：支持两种配置形态——可直接传 callable，也可传 `{"name": ..., "argcount": ..., "function": ..., "deterministic": ...}` 字典。对 callable 对象走 `hasattr(fn, "__call__")` 分支，`name = name if name else fn.__class__.__name__.lower()`、`fn = fn.__call__`；普通函数则 `name = name if name else fn.__name__.lower()`。结果存进 `self.functions`。`SQLite.addfunctions()` 再把它们逐个注册到 sqlite3 连接：`self.connection.create_function(name, argcount, fn, deterministic=deterministic if deterministic is not None else False)`，并先 `sqlite3.enable_callback_tracebacks(True)` 让 UDF 报错能回溯。

**`registerexpressions(config)` 把 SQL 表达式片段提前解析并缓存**：对每条 `{"name": ..., "expression": ..., "index": ...}`，`expression = entry.get("expression", name)`，存成 `expressions[name] = {"expression": self.sql.snippet(expression), "index": entry.get("index", False)}`。`SQL.snippet(text)` 走 `tokens, _ = self.tokenize(text); return self.expression(tokens)`，把片段也过一遍同样的词法与表达式解析器。

**`tokenize(query)` 是一个用 `shlex` 搭的简易 SQL 词法器**，源码注释逐条解释设计取舍：`Runs of punctuation chars are grouped, which builds multi-character comparison operators (<=, !=, ||)`、`Arithmetic operators are standalone tokens, so a sign never merges with an operator (a=-1 is a, =, -, 1). shlex adds - * / to wordchars when punctuation_chars is set, remove them.`、`Add additional wordchars to prevent splitting on those values`、`Disable comments`。具体取值 `shlex(StringIO(query), punctuation_chars="=!<>|")`，`tokens.wordchars = tokens.wordchars.translate(str.maketrans("", "", "-*/")) + ":@#"`，`tokens.commenters = ""`。随后一段循环修复科学计数法：`if tokens[x][-1] in "eE" and tokens[x+1] in ("+", "-") and Token.NUMERIC.fullmatch("".join(tokens[x:x+3])): tokens[x:x+3] = ["".join(...)]`，注释 `# Rejoin signed exponents split on punctuation (1e-3 is tokenized as 1e, -, 3)`。`Token.NUMERIC` 正则是 `(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?`。最后扫描 token 记录八个子句的起始位置，对 `group`/`order` 还校验下一个 token 是 `by`。

**`parse(tokens, positions, name, offset=1, alias=False, aliases=None, similar=None)` 负责切子句**：`end = [positions.get(x, len(tokens)) for x in SQL.CLAUSES[SQL.CLAUSES.index(name)+1:]]`，`end = min(end) if end else len(tokens)`，`clause = tokens[positions[name] + offset : end]`，再 `self.expression(clause, alias, aliases, similar)`。`SQL.__call__` 一次性产出 `select`/`where`/`groupby`/`having`/`orderby`/`limit`/`offset` 七个键，并把 `similar` 与 `aliases` 作为附加键塞进结果。`Expression.similar()` 的注释写明 `# Add placeholder for embedding similarity results`，写入 `tokens[x] = f"{Token.SIMILAR_TOKEN}{len(similar)}"` 并把参数追加进 `similar` 列表。

**工厂 `DatabaseFactory.create(config)` 按 `content` 字段分派**：`if content is True: content = "sqlite"`；`duckdb` → `DuckDB(config)`，`sqlite` → `SQLite(config)`；其他值先 `urlparse(content)`，若 `content == "client" or url.scheme` 则 `Client(config)`（走数据库服务器 URL），否则 `DatabaseFactory.resolve(content, config)` 解析自定义类。结尾 `config["content"] = content` 回写标准化后的后端名。`resolve()` 用 `Resolver()(backend, Database)(config)` 强制自定义类必须是 `Database` 子类，失败时 `raise ImportError(f"Unable to resolve database backend: '{backend}'") from e`。SQLite 实现的 `connect()` 还响应 `self.setting("wal")`：`if self.setting("wal"): connection.execute("PRAGMA journal_mode=WAL")`。

## 关键取舍

**源码事实：** `src/python/txtai/database/base.py`（349 行）中 `search()` 的 docstring 原文为 `Runs a search against the database. Supports the following methods:` 并列出三种模式，占位符替换使用 `token = re.compile(rf"{Token.SIMILAR_TOKEN}{x}(?!\d)")`，注释原文为 `# Match the whole token, so that __SIMILAR__1 doesn't match the start of __SIMILAR__10`；`configure()` 中 `self.store` 的表达式是 `([] if columns["store"] is None else columns["store"]) if "store" in columns else None`；`registerfunctions()` 把函数标准化为 `(name, argcount, fn, deterministic)`。`src/python/txtai/database/factory.py`（78 行）的 `create()` 对 `content is True` 标准化为 `"sqlite"`，对带 scheme 的 URL 走 `Client(config)`。`src/python/txtai/database/sql/base.py`（201 行）的 `issql()` 判定式为 `query.startswith("select ") and (" from txtai " in query or query.endswith(" from txtai"))`，`tokenize()` 用 `shlex(StringIO(query), punctuation_chars="=!<>|")`。

**架构推论：** 「占位符 + 正则回填」让 SQL 解析器完全不需要理解向量检索——它只负责把 `similar()` 挖出来留下 `__SIMILAR__n`，向量侧的结果由 `embed()` 填回；这是两个子系统之间极薄的接口。

**架构推论：** 「只认 `from txtai` 的严格判定」牺牲了通用 SQL 兼容性，换来了实现体积的可控（201 行）；任何不匹配的查询自动退化为纯相似度搜索，不会误把普通文本当 SQL 执行。

**架构推论：** 「词法器手写科学计数法修复」说明自研解析器的边界成本集中在细节（`1e-3`、`a=-1`、多字符操作符）；用 shlex 打底再加补丁，比引入完整 SQL parser 轻，但需要持续维护边界用例。

**架构推论：** 「`content` 字段三态」把「全存/不存/只存指定列」压进一个配置项，配合 `EncoderFactory` 的对象编码，使同一套文档 API 能服务轻量索引与富内容应用。

**而有一处主核明显更强：** 主核 `engine/db/` 的 SQL 由 `parser.c` / `parser_stmt.c` / `lexer.c` 完整实现，`exec_explain.c` 的注释写明「如果 EXPLAIN 自己算一遍代价、执行时再算一遍，两份代码迟早分叉」，并让 `EXPLAIN` 与真实执行共用代价函数；还有 `mvcc_visible` 的快照可见性与 WAL 恢复。txtai 的 `SQL` 只做词法与子句切分，没有类型系统、没有计划器、没有事务可见性，`execute()` 也只是 `try: return function(*args) except Exception as e: raise SQLError(e) from None`——出错时无法回答「这条查询为什么这样执行」。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `src/python/txtai/database/base.py` | `Database` | 内容库基类（349 行） |
| `src/python/txtai/database/base.py` | `search` / `embed` | 相似度占位符回填 |
| `src/python/txtai/database/base.py` | `configure` / `registerfunctions` | 配置与 UDF 注册 |
| `src/python/txtai/database/factory.py` | `DatabaseFactory` / `resolve` | 后端选择与自定义类解析 |
| `src/python/txtai/database/sql/base.py` | `SQL` / `issql` | SQL 子集识别 |
| `src/python/txtai/database/sql/base.py` | `tokenize` / `parse` | shlex 词法与子句切分 |

## 参考

- [txtai 源码仓库](https://github.com/neuml/txtai)
- [SQLite WAL 模式官方文档](https://www.sqlite.org/wal.html)
- [txtai SQL 查询文档](https://docs.txtai.io/latest/fundamentals/sql)

## 与主核 / AI 的关系

txtai 的 `Database` 与主核的 SQL 层在做同一件事：让用户用结构化查询表达过滤条件，同时保留向量/全文检索能力。主核 `engine/db/src/query/` 有 `lexer.c`、`parser.c`、`parser_stmt.c`、`exec_scan.c`、`exec_explain.c`，`engine/db/src/txn/mvcc.c` 提供 `mvcc_snapshot` / `mvcc_visible`，`engine/db/src/storage/pager.c` 用 `pager_get` / `pager_read_page` 管理 buffer pool 页帧，WAL 层负责恢复；txtai 把这些能力外包给 SQLite/DuckDB，自己只保留「相似查询专用 SQL 方言」这一层。

**逐项对照：** `SQL.tokenize` 对应 `lexer.c` 的词法分析，但主核有完整 token 类型系统；`Database.parse` 对应 `parser_stmt.c` 的语法树构造，txtai 只产出子句文本字典；`SQL.__call__` 的 `similar` 列表对应主核把向量/全文排序显式排除在 SQL 谓词之外的判决——两边都承认「相关性分数不是普通列」；`SQLite.connect` 的 `PRAGMA journal_mode=WAL` 对应主核自己的 WAL 层；`registerfunctions` 对应主核的 SPI/函数注册；`Database.execute` 的错误包装对应主核 `DB_E_*` 公开错误码映射。主核 `EXPLAIN ANALYZE` 能给出执行路径与代价，txtai 没有任何对应的计划输出。

对 agent 工程最直接的五条启示。其一，**子系统之间用占位符而非共享 AST 耦合**（`__SIMILAR__n`），接口可以极薄；其二，**严格限定方言范围**比追求通用解析器更实际，不匹配时优雅退化；其三，**词法边界要写注释并配用例**（科学计数法、负号、多字符比较符）；其四，**内容存储三态配置**让同一 API 覆盖不同资源场景；其五，**查询可解释性是硬需求**——agent 需要像主核 `EXPLAIN` 那样回答「为什么命中这几条、走了哪条路径」，而不能只拿到最终 dict 列表。
