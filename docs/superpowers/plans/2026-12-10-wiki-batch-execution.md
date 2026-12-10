# wiki v2 批量实施计划（阶段 A：42 项目盘点 + 阶段 B 试写）

> **给 agentic worker 的说明：** 本计划用 `subagent-driven-development` 执行。每个 task 派一个实现子智能体，完成后做规格合规 + 质量审查。步骤用 `- [ ]` 勾选跟踪。

**目标：** 按 `wiki-batch-execution-plan.md` 的设计，为 42 个待盘项目逐个产出 `<slug>_features.py` + `test_<slug>_features.py`（阶段 A），然后从已盘项目里挑 2 个写 v2 正文页 + 交互图验证流程（阶段 B）。

**架构：** 每个项目一个自包含任务，写入 `C:\code\projects\scripts\wiki\` 下两个新文件；测试沿用 `wiki_schema.py` 的 17 类骨架契约与现有门禁模式。每批 4 个项目并行派子智能体（写范围天然不重叠），批末做全量 `unittest discover` 回归。阶段 B 按样机 `docs/wiki/projects/hnswlib/a01-space-interface.md` 的格式写正文，配图抄 `scripts/wiki/viz_templates/<kind>.html`。

**技术栈：** Python 3（`py -3`）、`unittest`、现有 `wiki_schema` / `repo_index` / `repo_scale` 脚本；Windows PowerShell + Git Bash（跑 bash 辅助脚本）；阶段 B 用 headless Chrome 截图 + Pillow 验图。

## 全局约束（逐字抄自设计文档，所有 task 隐含遵守）

- **先读源码再盘特性。** 凭名字猜会出错；README 是二手描述，不可只读 README。
- **读源码后复核图规划。** 规划阶段的图标题是「猜的卡点」；读源码后逐张确认卡点真实存在，不存在就改数据文件，不要硬按错的规划写正文。
- **图不是配额，是配图的结果。** 只问「读者在哪卡住？文字和表格能否说清？」说不清就画。数据文件里不许有 `figs` 配额字段。
- **一页一特性**：T0 20–32 条 / T1 28–46 条 / T2 42–72 条 / T3 70–110 条。
- **零 0 图特性**；每张图理由第三段必须是「让读者看到……从而理解……」，禁止「展示 X」「介绍 X」等开头；同特性内不重复用同一骨架；全项目至少用 10 种骨架；平均图数 2–6。
- **深页判据**：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、多次状态跃迁、失败模式多），不看挂几张图。
- **门禁测试 10 类必含**：①特性数区间 ②无 0 图 ③骨架全在 `VIZ_KINDS`（17 类）④同特性不重复骨架 ⑤每张图有标题 + 理由 ≥14 字且为「让读者看到……从而理解……」⑥平均图数 2–6 ⑦至少 10 种骨架 ⑧防串词表（前序 10 项目专属词，带语境，不误禁通用术语）⑨源码符号真实性（`SYMBOLS` 一次扫源码目录，`@unittest.skipUnless` 保护，源码不在本机时跳过）⑩本项目核心覆盖（`CORE` 关键词表按本项目机制列）。
- **防串词表（前序 10 项目专属词，FAIL 时必须带语境）**：faiss HNSW `RaBitQ` `Panorama` `Cagra` `2Level` `MinimaxHeap` `VisitedTable` `IndexHNSW`；hnswlib `SpaceInterface` `pickle` `DELETE_MARK` `VisitedList` `LevelLogger` `mdb_page`；sqlite-vec `vec0` `IVF` `DiskANN`(sqlite 语境) `rescore` `xBestIndex` `sqlite-vss` `blob_reopen` `影子表`；sqlite-vector `TurboQuant` `BFloat16` `qtype` `SIMD 全扫描`(sqlite-vector 语境)；leveldb `LSM` `SSTable` `compaction` `MANIFEST` `VersionEdit` `bloom` `MemTable` `WriteBatch`；lmdb `COW` `mdb_page` `freelist`(lmdb 语境) `mmap 零拷贝` `MDB_cursor` `MDB_env`；memcached `slab class` `LRU crawler` `assoc` `CQ 队列` `item_alloc`；vectorchord `vchordg` `vchordrq` `rabitq varlena` `amrescan` `amgettuple`；aerospike `as_partition` `fabric` `as_record` `XDR` `sprig`；postgres `pd_lower` `pd_upper` `HeapTuple` `pg_class` `XID` `VACUUM` `MVCC`(PG 语境)。注意分寸：`DiskANN`/`RaBitQ`/`freelist` 是通名，带语境才禁；不要固化通用术语交叉门禁。
- **每项目只产出 2 个数据文件**（`<slug>_features.py` + `test_<slug>_features.py`），不碰其他文件；不许创建 `.tmp2`/`scratch-new` 等平行目录；不在仓库根放临时文件或调试脚本。
- **临时数据放 `%TEMP%\code-<任务ID>\`**，构建/测试产物放 `C:\code\projects\test-results\<目标>\`。
- **排重优先**：`rag-anything` 与 `RAG-Anything-main` 疑似重复；带 `-main` 后缀的 6 个是 clone 失败后的另一份。开工前核对 repo URL，重复就只盘一份，另一个标 alias（alias 项目产出一个只含 `ALIAS_OF` 说明的数据文件 + 一个断言 alias 关系的测试，不产特性清单）。
- **已盘完的 10 个不要重盘**：`pg`、`faiss_hnsw`、`hnswlib`、`sqlite_vec`、`sqlite_vector`、`leveldb`、`lmdb`、`memcached`、`vectorchord`、`aerospike`。
- **阶段 B 正文硬约束**：front-matter `schema_version: 2` / `page_type: feature`；汉字 ≥3200（标准页目标 4500，深页目标 6800）；H3 标准页 ≥6 / 深页 ≥10；十章节齐全；`数据结构长什么样` 挂 ≥1 个 viz 占位；无 mermaid、无盒线字符、无行号；`边界与常见误解` ≥3 条「很多人以为 X，实际是 Y」；`关键取舍` ≥2 条每条说清放弃什么；`参考` ≥2 个外链。
- **阶段 B 图硬约束**：单个自包含 HTML（内联 CSS+JS+SVG，零外部请求，SVG `xmlns` 除外）；≤200 KB；有交互，暴露 `window.__viz`；头部四行自声明 `viz: project=<slug> feature=<feature>` / `source: <path>#<Symbol>` / `kind: <kind>` / `steps: N`；数据用真实机制，抄 `scripts/wiki/viz_templates/<kind>.html` 模板。
- **提交纪律**：每个项目作为一个 commit 提交（`feat(wiki): 盘点 <slug> 特性清单与图规划`）；每个 commit 后立即 `git push` 到 `origin/main`（远程 `https://github.com/yinchengwang/projects.git`）；commit message 用简体中文。**但只提交本任务的两个文件，工作区里其他未提交改动一律不碰、不 add。**
- **验证命令**：单项 `cd C:\code\projects\scripts\wiki && py -3 -m unittest test_<slug>_features`；全量 `py -3 -m unittest discover -s . -p "test_*.py"`；批次结束跑 `python C:\code\scripts\audit_workspace.py`，唯一 WARN 是根目录 `C:\code\book`（既有空目录，非本任务产生，不用管）。
- **Git Bash 辅助脚本**：`C:\Users\yinch\.agents\skills\subagent-driven-development\scripts\`（`sdd-workspace`、`task-brief`、`review-package`），在 Git Bash 下运行。

---

## 任务总览（13 + 3 = 16 个 task）

| Task | 批次 | 项目 | 档位 | 条目区间 |
|---|---|---|---|---|
| 1 | 0 | 去重判定（7 个疑似 alias） | — | — |
| 2 | 1 | pgvector | T0 | 20–32 |
| 3 | 1 | pg-cron | T0 | 20–32 |
| 4 | 1 | pgsodium | T0 | 20–32 |
| 5 | 1 | pgaudit | T0 | 20–32 |
| 6 | 2 | pg_ivm | T0 | 20–32 |
| 7 | 2 | pg_tle | T0 | 20–32 |
| 8 | 2 | pgmq | T0 | 20–32 |
| 9 | 2 | pg-partman | T0 | 20–32 |
| 10 | 3 | pglogical | T0 | 20–32 |
| 11 | 3 | pg_duckdb | T0 | 20–32 |
| 12 | 3 | pgroonga | T0 | 20–32 |
| 13 | 3 | litefs | T0 | 20–32 |
| 14 | 4 | boltdb | T0 | 20–32 |
| 15 | 4 | ejdb | T0 | 20–32 |
| 16 | 4 | rabbitmq-server | T1 | 28–46 |
| 17 | 4 | mem0-main | T2 | 42–72 |
| 18 | 5 | sysbench | T0 | 20–32 |
| 19 | 5 | browsergym | T0 | 20–32 |
| 20 | 5 | vectordbbench | T1 | 28–46 |
| 21 | 5 | typechat | T0 | 20–32 |
| 22 | 6 | agents | T0 | 20–32 |
| 23 | 6 | agentlite | T0 | 20–32 |
| 24 | 6 | swarm | T0 | 20–32（或 alias 并入 agents）|
| 25 | 6 | deepep | T0 | 20–32 |
| 26 | 7 | RAG 组剩余（按去重结果） | T0–T2 | 按档位 |
| 27 | 8 | hyrise | T1 | 28–46 |
| 28 | 8 | TransformerEngine | T2 | 42–72 |
| 29 | 8 | DeepSpeed | T2 | 42–72 |
| 30 | 8 | text-generation-inference | T2 | 42–72 |
| 31 | 9 | pulsar | T3 | 70–110 |
| 32 | 9 | artemis | T3 | 70–110 |
| 33 | 9 | Megatron-LM | T3 | 70–110 |
| 34 | 10 | materialize | T4 | 70–110（按 T3 放宽）|
| 35 | 10 | risingwave | T4 | 70–110（按 T3 放宽）|
| 36 | 10 | redpanda | T4 | 70–110（按 T3 放宽）|
| 37 | 11 | flink | T5 | 70–110（按 T3 放宽）|
| 38 | B1 | 阶段 B 正文试写（leveldb LSM） | — | — |
| 39 | B2 | 阶段 B 正文试写（aerospike 分布式） | — | — |

> 任务数 39，比「每批 4 个共 11 批」多，是因为设计文档正文的 42 项里去重和 T3 条目数与批次表有出入。以 42 个 slug 的实际盘点为准；批次只是并行分组建议。

---

## 通用 Task 模板（Task 2–37 共用，逐项目实例化）

> 这一节定义所有盘点任务的共同要求。每个具体 task 的 brief 里只列出：**slug、档位、条目区间、源码根符号表方向、本项目 CORE 词方向、前序防串词附加项**。

**Files:**
- Create: `C:\code\projects\scripts\wiki\<slug>_features.py`
- Create: `C:\code\projects\scripts\wiki\test_<slug>_features.py`
- Read（不修改）: `C:\code\projects\scripts\wiki\wiki_schema.py`、`aerospike_features.py` / `hnswlib_features.py`（格式样例）、`wiki-v2-design.md`、`wiki-v2-sop.md`、`wiki-schema.md`

**Interfaces:**
- Consumes: `wiki_schema.VIZ_KINDS`（17 类）、`wiki_schema.VIZ_KIND_NAMES`、`repo_index.path_for(slug)`、`repo_scale.py --show <slug>`。
- Produces: 模块级 `DEEP`（深页特性标题集合）、`GROUPS`（`[(组名, [(特性, 用户能做什么, [(骨架, 图标题, 卡点理由), ...]), ...]), ...]`）、`totals()`（返回 `pages` / `deep` / `std` / `figs` / `words` 的 dict，其中 `words = deep*6800 + std*4500`）；测试模块中 `CORE`、`SYMBOLS`、防串词表。

**执行步骤（每个 task 都必须逐条做完）：**

- [ ] **Step 1：定位源码并确认档位**

```bash
cd C:\code\projects
py -3 -c "import sys;sys.path.insert(0,'scripts/wiki');import repo_index;print(repo_index.path_for('<slug>'))"
py -3 scripts/wiki/repo_scale.py --show <slug>
```
  没有源码就停，报告 BLOCKED，不要凭印象写。行数与档位不符时以 `repo_scale.py` 为准。

- [ ] **Step 2：读源码（不能只读 README）**

  先列文件树和行数（`Get-ChildItem -Recurse -File -Include *.c,*.h,*.cc,*.cpp,*.py,*.rs,*.go,*.sql | Group-Object Extension` 之类的统计），再读关键文件。源码锚点的行数、文件路径、符号必须来自实际读过的文件。README 里的功能声明要在源码里找到对应实现，找不到就在数据文件 docstring 里注明「README 说 X，源码实际是 Y」。

- [ ] **Step 3：写数据文件骨架（先失败测试）**

  写 `test_<slug>_features.py` 的 `TestGranularity` / `TestFigurePlan` 全部用例（抄 `test_hnswlib_features.py` 的结构，档位数字换成实际区间），此时 `<slug>_features.py` 还不存在。运行：

```bash
cd C:\code\projects\scripts\wiki
py -3 -m unittest test_<slug>_features
```
  期望：导入失败（RED）。

- [ ] **Step 4：写数据文件（GREEN）**

  按 `hnswlib_features.py` / `aerospike_features.py` 的格式写 `<slug>_features.py`：
  - 顶部 docstring 写清：源码锚点（文件路径 + 实测行数）、与同域前序项目的对照（哪些机制不是一套东西）、深页判据。
  - `DEEP` 只列真正跨多文件、多次状态跃迁、失败模式多的机制链。
  - `GROUPS` 按 4–8 个主题分组，每组 ≥3 条。
  - 每条图理由必须是「让读者看到……从而理解……」，且卡点具体（引用真实字段/函数/步骤），不能泛泛说「让读者看到架构从而理解设计」。
  - 骨架只用 `VIZ_KINDS` 里的 17 类；同条特性不重复骨架；全项目至少用 10 种；平均图数 2–6。
  - 末尾 `totals()` 按 `deep*6800 + std*4500` 计算字数。

- [ ] **Step 5：复核图规划（不能省）**

  逐张图回到源码确认：规划里写的卡点真的存在吗？不存在的改数据文件，不要硬按错的规划写。在报告里写清「复核了几张图、改了几处」。

- [ ] **Step 6：补齐门禁测试 10 类**

  在 `test_<slug>_features.py` 里补齐：
  1. 特性数区间（按档位）
  2. 无 0 图
  3. 骨架全在 `VIZ_KINDS`
  4. 同特性不重复骨架
  5. 每图标题 + 理由 ≥14 字且「让读者看到…从而理解…」
  6. 平均图数 2–6
  7. ≥10 种骨架
  8. 防串词表：抄设计文档 §6 的前序 10 项目专属词（带语境）；本项目与某前序项目同域时，额外加该项目的专属词到禁用表。例：pgvector 要加 `vectorchord` 的 `vchordg`/`vchordrq`/`rabitq varlena`/`amrescan`/`amgettuple`；boltdb 要加 lmdb 的 `mdb_page`/`MDB_`/`freelist`(lmdb 语境) 和 leveldb 的 `LSM`/`SSTable`/`compaction`/`MANIFEST`/`VersionEdit`。
  9. `SYMBOLS` 一次扫源码目录（`@unittest.skipUnless` 保护，源码不在本机跳过）；至少 30 个真实符号，覆盖核心机制。
  10. `CORE` 关键词表（按本项目机制列 20+ 个词），断言都在清单文本里出现。

- [ ] **Step 7：验证**

```bash
cd C:\code\projects\scripts\wiki
py -3 -m unittest test_<slug>_features
py -3 -m unittest discover -s . -p "test_*.py"
```
  必须全绿（其他 task 未完成导致的不存在的测试文件不算）。输出里不许有警告。

- [ ] **Step 8：提交并推送（只提交本任务的 2 个文件）**

```bash
cd C:\code\projects
git add scripts/wiki/<slug>_features.py scripts/wiki/test_<slug>_features.py
git commit -m "feat(wiki): 盘点 <slug> 特性清单与图规划"
git push origin main
```
  **不要 add 工作区里任何其他改动。** 工作区已有 25 个修改文件 + 69 个未跟踪文件（包括设计文档自身），那是用户的其他工作，一律不碰。

- [ ] **Step 9：自审并报告**

  按实现者模板自审：完整性、质量、纪律、测试。写报告到 `.superpowers/sdd/task-<N>-report.md`，返回状态 + commit SHA + 一行测试摘要 + 数字汇总（条目数 / 图数 / 深页数 / 标准页数 / 总字数 / 骨架种数 / 复核改动数）。

---

## 逐任务卡片（Task 2–39）

> 每个卡片的「流程」一律按上文 `## 通用 Task 模板（Task 2–37 共用，逐项目实例化）` 的 Step 1–9 逐条执行；卡片只给出该项目专属的值。Task 38/39 按各自的完整步骤执行。

### Task 2: pgvector

- slug `pgvector`；档位 T0-微（16,034 行）；条目 20–32。
- 源码方向：`src/vector.c` / `src/hnsw.c` / `src/ivfflat.c` / `src/sparse.c` 等，向量类型与三种索引的 SQL 接入。
- CORE 方向：vector 类型、hnsw、ivfflat、sparse、距离算子、KNN 排序、索引构建与 vacuum 交互。
- 附加防串词：vectorchord 的 `vchordg` `vchordrq` `rabitq varlena` `amrescan` `amgettuple`；faiss/HNSW 的 `IndexHNSW` `RaBitQ` `Panorama` `MinimaxHeap` `VisitedTable`。

### Task 3: pg-cron

- slug `pg-cron`；档位 T0-微（5,665 行）；条目 20–32。
- 源码方向：bgworker 调度、cron 表达式解析、任务表与锁、失败重试与日志。
- CORE 方向：bgworker、crontab 解析、job 表、定时任务执行、并发保护、错误记录。
- 附加防串词：postgres 内核专属 `pd_lower` `pd_upper` `HeapTuple` `VACUUM` `MVCC`（扩展不是内核）。

### Task 4: pgsodium

- slug `pgsodium`；档位 T0-微（5,032 行）；条目 20–32。
- 源码方向：libsodium 绑定、密钥管理、SQL 函数族、上下文与 secret 存储。
- CORE 方向：key 管理、加密/解密、签名、哈希、随机数、context 隔离、权限。
- 附加防串词：postgres 内核专属词同上；leveldb 的 `WriteBatch` 等。

### Task 5: pgaudit

- slug `pgaudit`；档位 T0-微（2,507 行）；条目 20–32。
- 源码方向：utility hook、对象类型映射、审计日志格式、角色与会话过滤。
- CORE 方向：审计日志、hook、对象类型、class/command 映射、日志字段、过滤规则。
- 附加防串词：postgres 内核专属词同上。

### Task 6: pg_ivm

- slug `pg_ivm`；档位 T0-微（24,129 行）；条目 20–32。
- 源码方向：增量物化视图维护、触发器和变更捕获、delta 计算、刷新路径。
- CORE 方向：IVM、物化视图、增量刷新、delta、触发器、基表变更传播。
- 附加防串词：leveldb 的 `LSM` `SSTable` `compaction`；postgres 内核专属词。

### Task 7: pg_tle

- slug `pg_tle`；档位 T0-微（10,000 行）；条目 20–32。
- 源码方向：可信语言扩展、语言处理器、函数创建与安全边界、依赖管理。
- CORE 方向：可信语言、language handler、函数验证、安全隔离、扩展安装。
- 附加防串词：postgres 内核专属词。

### Task 8: pgmq

- slug `pgmq`；档位 T0-微（9,999 行）；条目 20–32。
- 源码方向：队列表、send/read/delete API、可见性超时、归档与分区。
- CORE 方向：队列、消息、可见性超时、ack、分区、归档、并发读取。
- 附加防串词：rabbitmq / pulsar 的专属词（本任务只在 pgmq 清单里禁，避免跨项目串）。

### Task 9: pg-partman

- slug `pg-partman`；档位 T0-微（1,007 行）；条目 20–32。
- 源码方向：分区创建/删除/保留策略、约束排除、维护函数族。
- CORE 方向：分区管理、分区创建、保留策略、约束排除、维护任务。
- 附加防串词：postgres 内核专属词；不要因项目小就按函数切到 20 条以下。

### Task 10: pglogical

- slug `pglogical`；档位 T0-微（27,381 行）；条目 20–32。
- 源码方向：逻辑复制插件、发布/订阅、复制槽、冲突处理、DDL 复制。
- CORE 方向：逻辑复制、publisher、subscriber、replication slot、冲突、DDL。
- 附加防串词：postgres 内核专属词；aerospike 的 `fabric` `XDR` `as_partition`。

### Task 11: pg_duckdb

- slug `pg_duckdb`；档位 T0-微（20,219 行）；条目 20–32。
- 源码方向：DuckDB 嵌入 PG、查询下推、执行器桥接、类型映射、外部数据扫描。
- CORE 方向：嵌入执行、查询下推、类型映射、扫描、事务边界、扩展注册。
- 附加防串词：postgres 内核专属词；hyrise 的列存词（本任务不涉及）。

### Task 12: pgroonga

- slug `pgroonga`；档位 T0-微（33,834 行）；条目 20–32。
- 源码方向：Groonga 全文检索集成、索引方法、查询语法、分词与 scored 结果。
- CORE 方向：全文检索、索引方法、分词、查询语法、打分、更新同步。
- 附加防串词：向量项目词、postgres 内核专属词。

### Task 13: litefs

- slug `litefs`；档位 T0-微（14,625 行）；条目 20–32。
- 源码方向：FUSE 文件系统、SQLite 写事务转发、WAL 复制、租约与选主。
- CORE 方向：FUSE、写转发、WAL、复制、租约、选主、SQLite 交互。
- 附加防串词：leveldb 的 `LSM` `SSTable`；lmdb 的 `COW` `mdb_page`；sqlite-vec 的 `vec0`。

### Task 14: boltdb

- slug `boltdb`；档位 T0-微（6,281 行）；条目 20–32。
- 源码方向：B+ 树、COW、事务、freelist、页布局、游标。
- CORE 方向：B+ 树、COW、事务、freelist、page、cursor、bucket。
- 附加防串词：lmdb 的 `mdb_page` `MDB_` `lmdb`；leveldb 的 `LSM` `SSTable` `compaction` `MANIFEST` `VersionEdit`。注意 `freelist` 是 B+ 树通用词，boltdb 自己有，不要误禁。

### Task 15: ejdb

- slug `ejdb`；档位 T0-微（30,723 行）；条目 20–32。
- 源码方向：嵌入式 JSON 数据库、B+ 树索引、查询语言、持久化。
- CORE 方向：JSON 存储、索引、查询、持久化、事务、游标。
- 附加防串词：lmdb 的 `mdb_page` `MDB_`；leveldb 的 `LSM` `SSTable`；vectorchord 专属词。

### Task 16: rabbitmq-server

- slug `rabbitmq-server`；档位 T1-小（38,552 行）；条目 28–46。
- 源码方向：AMQP 信道、交换机/队列绑定、镜像队列、确认与流控。
- CORE 方向：exchange、queue、binding、channel、confirm、镜像、流控。
- 附加防串词：pulsar / artemis / redpanda 的专属词；pgmq 的队列词（本任务不涉及）。

### Task 17: mem0-main

- slug `mem0-main`；档位 T2-中（123,516 行）；条目 42–72。
- 前置：Task 1 去重判定；若判为 alias，改产出 alias 说明文件与测试。
- 源码方向：记忆抽取、存储后端、检索与排序、图记忆、API 层。
- CORE 方向：记忆、抽取、存储、检索、图、排序、API。
- 附加防串词：向量项目专属词（`vec0` `HNSW` `IVF` 等）只在 mem0 自己不实现这些算法时禁。

### Task 18: sysbench

- slug `sysbench`；档位 T0-微（13,381 行）；条目 20–32。
- 源码方向：基准驱动、线程模型、oltp 脚本、随机数与统计。
- CORE 方向：基准、线程、oltp、统计、随机数、事件、报告。

### Task 19: browsergym

- slug `browsergym`；档位 T0-微（11,560 行）；条目 20–32。
- 源码方向：浏览器环境、动作空间、观察与奖励、任务定义、评测循环。
- CORE 方向：环境、动作、观察、奖励、任务、评测循环。

### Task 20: vectordbbench

- slug `vectordbbench`；档位 T1-小（52,189 行）；条目 28–46。
- 源码方向：向量索引基准、数据集加载、指标计算、结果汇总。
- CORE 方向：基准、数据集、索引适配、召回、QPS、结果汇总。
- 附加防串词：faiss/hnswlib 的 `IndexHNSW` `SpaceInterface` 等（若只是被测对象则带语境处理）。

### Task 21: typechat

- slug `typechat`；档位 T0-微（8,347 行）；条目 20–32。
- 源码方向：类型定义到 prompt、LLM 输出校验、修复循环、翻译层。
- CORE 方向：类型驱动、schema、校验、修复、翻译、LLM 输出。

### Task 22: agents

- slug `agents`；档位 T0-微（8,463 行）；条目 20–32。
- 前置：Task 1 对 `swarm` 的判定；若 swarm 并入，本清单需覆盖其机制。
- 源码方向：Agent 循环、工具调用、记忆、规划、多 agent 协作。
- CORE 方向：agent、工具、记忆、规划、循环、协作。

### Task 23: agentlite

- slug `agentlite`；档位 T0-微（1,815 行）；条目 20–32。
- 源码方向：极简 Agent 框架、动作注册、链与规划、记忆。
- CORE 方向：agent、action、chain、planner、memory。

### Task 24: swarm

- slug `swarm`；档位 T0-微（512 行）；条目 20–32，或按 Task 1 判定为 alias 并入 `agents`。
- 前置：Task 1。若判为 alias，产出 alias 说明文件 + 断言测试，不做 20 条清单。

### Task 25: deepep

- slug `deepep`；档位 T0-微（8,944 行）；条目 20–32。
- 源码方向：MoE 通信库、专家并行、all-to-all、缓冲与同步。
- CORE 方向：MoE、专家并行、all-to-all、通信、缓冲、同步。

### Task 26: RAG 组剩余

- 前置：Task 1 的去重表。对 `rag-anything` / `cognita-main` / `HippoRAG-main` / `KAG-master` / `openrag-main` / `quivr-main` 中判定为 canonical 的每个 slug 各产 2 文件；alias 的产 alias 说明文件 + 测试。
- 档位按 `repo_scale.py --show <slug>` 实测；条目按实测档位区间。
- 源码方向：按各自 README + 源码确认 RAG 管线阶段（检索/重排/生成/记忆/图），不要互相抄条目。
- 附加防串词：其他 RAG 项目的专属类名与 API 名（带语境）。

### Task 27: hyrise

- slug `hyrise`；档位 T1-小（99,027 行）；条目 28–46。
- 源码方向：列式内存数据库、执行引擎、压缩、MVCC、查询优化。
- CORE 方向：列存、压缩、执行引擎、MVCC、优化器、段与 chunk。
- 附加防串词：postgres 内核 `HeapTuple` `VACUUM`；leveldb 的 LSM 词。

### Task 28: TransformerEngine

- slug `TransformerEngine`；档位 T2-中（214,173 行）；条目 42–72。
- 源码方向：FP8 训练、量化与缩放、注意力实现、并行层、C++/Python 边界。
- CORE 方向：FP8、缩放、量化、注意力、并行、内核。

### Task 29: DeepSpeed

- slug `DeepSpeed`；档位 T2-中（202,554 行）；条目 42–72。
- 源码方向：ZeRO 分片、混合精度、通信优化、推理、训练引擎。
- CORE 方向：ZeRO、分片、混合精度、通信、推理、训练引擎。
- 附加防串词：Megatron-LM 的专属词（本任务不涉及）。

### Task 30: text-generation-inference

- slug `text-generation-inference`；档位 T2-中（121,852 行）；条目 42–72。
- 源码方向：推理服务、批处理调度、KV cache、量化后端、路由。
- CORE 方向：推理服务、批处理、KV cache、量化、后端、路由。

### Task 31: pulsar

- slug `pulsar`；档位 T3-大（582,795 行）；条目 70–110。
- 源码方向：分层存储、topic/partition、bookkeeper 写入、订阅与游标、消息确认。
- CORE 方向：topic、partition、bookkeeper、订阅、游标、确认、分层存储。

### Task 32: artemis

- slug `artemis`；档位 T3-大（400,413 行）；条目 70–110。
- 源码方向：消息代理、地址与队列、持久化、集群、协议桥接。
- CORE 方向：address、queue、持久化、集群、协议、消费者。
- 附加防串词：pulsar / rabbitmq 的专属词。

### Task 33: Megatron-LM

- slug `Megatron-LM`；档位 T3-大（395,166 行）；条目 70–110。
- 源码方向：张量/流水/数据并行、注意力内核、检查点、通信域。
- CORE 方向：并行、张量并行、流水并行、注意力、检查点、通信。
- 附加防串词：DeepSpeed 的 `ZeRO` 等专属词。

### Task 34: materialize

- slug `materialize`；档位 T4-巨（1,140,444 行）；条目按 T3 放宽 70–110。
- 源码方向：增量视图维护、timely/differential dataflow、持久化、集群。
- CORE 方向：增量视图、dataflow、集合、时间、持久化、集群。

### Task 35: risingwave

- slug `risingwave`；档位 T4-巨（917,916 行）；条目按 T3 放宽 70–110。
- 源码方向：流处理、状态后端、流表、watermark、并行执行。
- CORE 方向：流、状态、watermark、并行、执行、存储。

### Task 36: redpanda

- slug `redpanda`；档位 T4-巨（730,205 行）；条目按 T3 放宽 70–110。
- 源码方向：Kafka 兼容、日志段、raft 复制、seastar 调度、压缩。
- CORE 方向：日志段、raft、复制、seastar、压缩、消费者组。
- 附加防串词：pulsar / artemis 的专属词。

### Task 37: flink

- slug `flink`；档位 T5-超巨（1,552,674 行）；条目按 T3 放宽 70–110。
- 源码方向：流批一体、checkpoint、状态后端、watermark、网络栈、调度。
- CORE 方向：流、批、checkpoint、状态、watermark、网络、调度。
- 附加防串词：risingwave / materialize 的专属词。

---

## Task 1：去重判定（分批前置任务）

**Files:**
- Create: 无（只读检查）
- Modify: 无
- 输出到报告文件：`.superpowers/sdd/task-1-report.md`

**背景：** 设计文档 §3.7 列出 7 个疑似重复项目：`rag-anything` / `RAG-Anything-main`、`cognita-main`、`HippoRAG-main`、`KAG-master`、`openrag-main`、`quivr-main`、`mem0-main`（带 `-main` 的是 catalog clone 失败后拉的另一份）。`swarm` 也需要判定是否值得单独成项目。

- [ ] **Step 1：读 `repo_index.py`，找到所有 slug 到路径的映射**

```bash
cd C:\code\projects
py -3 -c "import sys;sys.path.insert(0,'scripts/wiki');import repo_index;print(repo_index.ALL)" 2>&1
```
  如果 `ALL` 不存在，直接读 `repo_index.py` 找出映射结构。

- [ ] **Step 2：逐对核对 repo URL**

  对每个疑似重复组，读两份源码的 `.git/config` 或 `git -C <path> remote get-url origin`，比较 URL 与 HEAD commit。URL 相同或一方是另一方 fork/镜像的，判为 alias。

- [ ] **Step 3：读 README / package.json / pyproject.toml 确认是否同一项目**

  URL 不一致时，读两边的 README 头部与依赖清单，判断是否同一个项目的不同版本/副本。`rag-anything` 与 `RAG-Anything-main` 高度疑似，重点核。

- [ ] **Step 4：判定 `swarm`**

  读 `repo_scale.py --show swarm`（512 行）和 README，判断是否值得单独成项目。不值得就建议并入 `agents`，并说明 `agents` 的清单里应覆盖 swarm 的哪些机制。

- [ ] **Step 5：输出判定表**

  写报告：slug → canonical / alias-of / 独立项目，附 URL 与 commit 证据。这个报告是后续 Task 26（RAG 组）和 Task 17/24 的输入，不提交（只读任务，不产代码文件）。

---

## Task 38：阶段 B 正文试写（leveldb LSM 写入路径）

**Files:**
- Create: `C:\code\projects\docs\wiki\projects\leveldb\a01-write-path.md`（或按 `_index.md` 现状选编号）
- Create: `C:\code\projects\docs\wiki\projects\leveldb\_viz\<feature>.html`（2–4 张图）
- Read（不修改）: `docs/wiki/projects/hnswlib/a01-space-interface.md`（样机）、`scripts/wiki/viz_templates/<kind>.html`、`scripts/wiki/leveldb_features.py`、`scripts/wiki/wiki_lint.py` / `wiki_depth_lint.py` / `wiki_viz_lint.py` / `wiki_refs.py`

**Interfaces:**
- Consumes: `leveldb_features.GROUPS` 里选一个机制链完整的特性（建议 `WriteBatch` → `MemTable` → `WAL` 的写入路径，跨文件多、失败模式清晰）。
- Produces: 一个过四道门禁的 v2 正文页 + 配套交互图。

- [ ] **Step 1：读样机与门禁脚本**

  读 `docs/wiki/projects/hnswlib/a01-space-interface.md`，记下十章节的写法、汉字密度、viz 占位的形态、四行自声明的格式。读 `wiki_schema.py` 的 `REQUIRED_SECTIONS` / `V2_SECTIONS` / 各节字数下限。

- [ ] **Step 2：选特性并复核图规划**

  从 `leveldb_features.py` 选一个深页，回到源码逐张复核 §5 第 5 步的卡点。不存在的图改掉，不硬写。

- [ ] **Step 3：写正文页**

  严格按十章节 + front-matter（`schema_version: 2` / `page_type: feature`）+ 汉字 ≥3200 + H3 ≥6（深页 ≥10）+ `边界与常见误解` ≥3 条 + `关键取舍` ≥2 条 + `参考` ≥2 外链。禁止 mermaid / 盒线字符 / 行号。用 `[Text.UTF8Encoding]::new($false)` 或 edit 工具写文件，避免 BOM。

- [ ] **Step 4：写交互图**

  每张图抄 `scripts/wiki/viz_templates/<kind>.html` 模板，内联 CSS+JS+SVG，暴露 `window.__viz`，头部四行自声明。数据用 leveldb 真实机制（真实字段名/函数名/步骤），≤200 KB。

- [ ] **Step 5：跑四道门禁**

```bash
cd C:\code\projects
P=docs/wiki/projects/leveldb
R=<repo_index.path_for('leveldb') 的输出>
py -3 scripts/wiki/wiki_lint.py        $P --quiet
py -3 scripts/wiki/wiki_depth_lint.py  $P --quiet
py -3 scripts/wiki/wiki_viz_lint.py    $P
py -3 scripts/wiki/wiki_refs.py        $P --repo-root "$R" --quiet
```
  全绿。

- [ ] **Step 6：验图不是白屏**

  headless Chrome `--screenshot` + Pillow 数非白像素（>5% 非白、>50 色）。截图放 `C:\code\projects\test-results\wiki-viz-leveldb\`，不放仓库根。截图是临时验证产物，验完删除目录内容，保留空目录即可。

- [ ] **Step 7：提交并推送**

```bash
cd C:\code\projects
git add docs/wiki/projects/leveldb/
git commit -m "feat(wiki): 试写 leveldb LSM 写入路径正文页与交互图"
git push origin main
```
  只 add 本任务创建的文件。

- [ ] **Step 8：自审并报告**

  报告字数 / H3 数 / 图数 / 四道门禁结果 / 截图非白像素比例 / 自审发现。

---

## Task 39：阶段 B 正文试写（aerospike 分布式机制）

**Files:**
- Create: `C:\code\projects\docs\wiki\projects\aerospike\a01-<feature>.md`
- Create: `C:\code\projects\docs\wiki\projects\aerospike\_viz\<feature>.html`（2–4 张图）
- Read（不修改）: 同 Task 38 的样机与门禁脚本、`aerospike_features.py`

**Interfaces:**
- Consumes: `aerospike_features.GROUPS` 里选一个深页（建议分区归属 / 复制 ack 时序 / fabric 心跳握手之一）。
- Produces: 一个过四道门禁的 v2 正文页 + 配套交互图。

- [ ] **Step 1–8**：完全按 Task 38 的步骤，把 `leveldb` 换成 `aerospike`，特性换成选中的深页，commit message 换成 `feat(wiki): 试写 aerospike 分布式机制正文页与交互图`。

- [ ] **Step 9：阶段 B 收尾**

  在报告里对比两个试写页：哪个流程卡点更多、SOP 哪一步需要补说明。跑 `python C:\code\scripts\audit_workspace.py`，确认无新增 WARN（唯一 WARN 是 `C:\code\book`，既有空目录）。

---

## 收尾（所有 task 完成后）

- [ ] **全量回归**：`cd C:\code\projects\scripts\wiki && py -3 -m unittest discover -s . -p "test_*.py"` 全绿。
- [ ] **工作区审计**：`python C:\code\scripts\audit_workspace.py`，无新增 WARN。
- [ ] **交付对照**：按设计文档 §10 检查清单逐项确认（只产 2 文件 / 单测全量全绿 / 审计无新 WARN / 根目录无临时文件 / 每项目复核图规划 / 防串词带语境 / 用户能看到数字汇总）。
- [ ] **数字汇总表**：给用户输出 42 个 slug 的 条目数 / 图数 / 深页数 / 标准页数 / 总字数 / 骨架种数。
- [ ] **最终整体审查**：派一个 code-reviewer 子智能体审全部变更（用 `review-package MERGE_BASE HEAD` 生成 diff 包）。

## 自我审查记录（写完计划后对照原设计文档）

- **规格覆盖**：§0 目标 → 任务总览；§1 必读文档 → 全局约束与模板 Step 2；§2 状态 → 任务总览（已盘 10 个、已写 1 个均标为不重做）；§3 42 项目 → Task 2–37；§3.7 去重 → Task 1；§4 批次 → 任务总览的批次列；§5 SOP → 通用模板 Step 1–7；§6 防串词 → 全局约束 + 模板 Step 6.8；§7 阶段 B → Task 38/39；§8 已知坑 → 全局约束与 Step 2/3；§9 工作区规则 → 全局约束；§10 检查清单 → 收尾。无遗漏。
- **占位符扫描**：无 TBD/TODO；每个代码步骤给出完整命令或格式说明；具体 slug 的符号表/CORE 词由实现者读源码后填（这是设计文档明确要求「按本项目机制列」，不是占位符）。
- **类型一致性**：`DEEP` / `GROUPS` / `totals()` / `CORE` / `SYMBOLS` 在模板与具体 task 中名称一致；与现有 `hnswlib_features.py` / `aerospike_features.py` 的模式一致。
