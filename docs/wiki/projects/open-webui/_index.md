---
project: open-webui
page_type: overview
display_name: Open WebUI
repo: https://github.com/open-webui/open-webui
license: NOASSERTION
language: Svelte
stars: 159239
stars_as_of: 2026-11-22
refs:
  - path: backend/open_webui/utils/auth.py
    symbols: [get_current_user, is_valid_token, revoke_user_tokens]
  - path: backend/open_webui/utils/router_models.py
    symbols: [resolve_router_model, heal_router_models]
  - path: backend/open_webui/retrieval/vector/main.py
    symbols: [VectorDBBase, hybrid_search]
  - path: backend/open_webui/utils/tool_calling.py
    symbols: [parse_arguments, prepare_tool_call]
---
## 一句话职责

自托管的 LLM WebUI 与多用户 AI 网关：后端用 Python 管认证、模型路由、RAG 检索、工具调用与存储，前端用 Svelte 呈现交互。

## 机制是什么

**本项目是一个大 monorepo：Svelte 前端在 `src/`，真正的机制集中在 Python 后端 `backend/open_webui/`。** 盘点范围为后端 340 个 py 文件、约 12.39 万行（`migrations/versions/` 76 文件、`utils/` 63 文件、`routers/` 38 文件、`models/` 37 文件、`retrieval/web/` 34 文件、`retrieval/vector/dbs/` 15 文件）。本组机制页只写后端，纯前端 UI 代码不建页。

**open-webui 有三个独有机制面。** 其一，**会话令牌的「服务端失效快照」**：JWT 里带 `session_stamp`，`is_valid_token` 每次请求都与数据库比对，密码修改 / MFA 重置改一次快照即可全局作废旧令牌，无需等 `exp`；Redis 只做可选的逐令牌撤销，且失败策略是「接受」而非数据库失败的「关闭」。其二，**Router Model 三级路由**：`resolve_router_model` 先正则 pattern（永远赢），再 Decisions 语义打分（5 秒超时、阈值 0.5），最后按 strategy 选默认，且系统提示词被显式排除在路由依据之外。其三，**工具调用协议净化**：`utils/tool_calling.py` 把模型的 JSON / Python 字面量 / 双重编码 / Markdown 围栏参数归一成严格 JSON，`tool_repetition_error` 在同参连续失败两次后强制模型收尾，而成功轮询可重复。

## 怎么实现的

本文按下列顺序组织 **5 个机制域、共 10 篇机制页**：

**A 认证与会话（2 篇）**、**B 模型与路由（2 篇）**、**C 检索与向量（2 篇）**、**D 工具调用（2 篇）**、**E 基础设施（2 篇）**。

**A 组讲「谁能进来」。** 会话那一篇讲 **`create_token` 注入 `jti`/`iat`**，`is_valid_token` 比对 `session_stamp`、token type、`AuthSessions`、`mfa_verified` 与 Redis 黑名单，`get_current_user` 三处取令牌（Bearer / cookie / request.state），API Key 端点校验用 `request.scope['path']` 防止 Host 头伪造（CVE-2026-48710），`create_session_response` 用 409 做乐观并发检查。MFA 那一篇讲 **挑战令牌只存哈希、`session_stamp` 绑定挑战**，`matching_step` 用三时间片 + `last_step` 防重放，`cipher` 用 HKDF 派生 Fernet 密钥，`load_challenge` 用 409 重试保证尝试计数不丢。

**B 组讲「请求打到哪个模型」。** 注册表那一篇讲 **`get_all_models` 的三级缓存**与四来源归并，`base_model_lookup` 的 Ollama 短名优先 + 精确 ID 覆盖，三处 anti-N+1 批量预取，`filter_ids.sort()` 为 RedisDict 内容签名保持稳定，`expires_at` 被排除在签名外，以及可用性差集事件首帧静默。路由那一篇讲 **pattern → condition → default 的三级策略**，Decisions 只取最近 6 条消息并中间截断，`heal_router_models` 用 `heal_lock` 幂等迁移旧 arena 配置，router 权限复用普通模型行。

**C 组讲「知识怎么被检索」。** 向量后端那一篇讲 **`VectorDBBase` 八个抽象方法 + 可选 `hybrid_search` 返回 None**，工厂支持十几种后端与多租户变体，`get_vector_db_client` 双重检查锁实现 slim 延迟初始化。融合那一篇讲 **RRF 风格 `rank_constant=60.0` 融合向量与全文候选**，`KEYS_TO_EXCLUDE` 剔除 10 个大字段，`process_metadata` 做类型转换与字符串清洗，过滤协议只收窄到 `$eq`/`$in`。

**D 组讲「模型怎么调用外部能力」。** 协议净化那一篇讲 **`parse_arguments` 多层解析**、`_check_json_value` 深度 32 与有限数校验、`_coerce` 对歧义 schema 不猜、`prepare_tool_call` 返回可操作错误、`recover_tool_calls` 要求整段只有调用包装、`tool_repetition_error` 只拦失败重复、`final_answer_payload` 关工具强制收尾。延迟发现那一篇讲 **按 schema 字节阈值挑延迟工具**、`<available_tools>` 指令去尖括号防注入、`apply_tool_search` 注册两个隐藏工具、`rank_deferred_tools` 三引擎分派，`search_tools_with_embeddings` 的 LRU 缓存绑定嵌入函数对象引用。

**E 组讲「底座」。** 数据库那一篇讲 **同步仅启动期、异步管运行时**，`dumps_json_for_db` 作为所有 JSON 写入的单点清洗，`JSONField` 用 TEXT 换可移植性，`_make_async_url` 处理两种驱动差异，SQLite 默认池 512 且取消不算断线，`RDSIAMTokenAuth` 14 分钟刷新。存储那一篇讲 **`StorageProvider` 四方法抽象**，云后端复用 `LocalStorageProvider` 做暂存与下载缓存，S3 标签清洗与 key 前缀隔离，`delete_all_files` 不误伤他人对象，slim 模式只允许 local/s3。

## 关键取舍

**open-webui 最重要的取舍是「撤销靠服务端快照而非黑名单」。** JWT 保留无状态的可伸缩性，但带上 `session_stamp` 这一个服务端锚点，让撤销变成一次数据库字段变更；Redis 黑名单只是可选的加速层，且故障策略按数据可信度分级。

**第二个取舍是「供应商差异收敛到抽象 + 工厂」。** 向量库（十几种后端）、文件存储（4 种）、模型来源（Ollama/OpenAI/函数/自定义）都用同一模式：**上游只认接口，差异在选择点分支**。

**第三个取舍是「把模型输出当不可信输入」。** 工具参数的多层解析、严格 JSON 校验、清单去尖括号、系统提示不参与路由——**每一处都假设 LLM 输出可能是攻击载荷**。

**第四个取舍是「确定性优先于概率、可用性优先于最优」。** 路由 pattern 永远赢过 Decisions 打分，Decisions 失败就降级默认路由；工具重复只拦失败、不拦成功轮询。

**与主核（多模态数据库内核）的关系**：两者在「快照可见性、命名与命名空间、抽象与能力声明、大字段按需加载、多步写入的原子性」五个问题上同构，但成熟度差距明显。**主核有 `pg_stat_activity`（连接状态与 wait_event_type）、`pg_settings.source`（配置来源）、`EXPLAIN ANALYZE`（执行路径）、`pg_locks`、`VACUUM FULL`、TOAST 与 MVCC 可见性规则；open-webui 的撤销、路由决策、后端能力、连接池与存储对象状态都没有等价的系统视图**——「系统当前处于什么状态、为什么这样、跑了什么」必须能回答。

**与 AI 工程的关系**：**本组十个机制对 agent 系统直接有用**。其一，**「令牌带服务端快照」**——agent 的长期凭证要能即时撤销。其二，**「确定性规则优先于概率判定」**——agent 的路由要有硬规则。其三，**「内容签名要确定且排除易变字段」**——agent 的缓存键不能被扰动。其四，**「把模型输出当不可信输入」**——agent 的工具参数要严格校验。其五，**「缓存绑定依赖身份」**——agent 的向量缓存换模型要失效。其六，**「多步外部写入要有状态视图与补偿」**——agent 的对象存储不能假装原子。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/open_webui/utils/auth.py` | `is_valid_token` / `revoke_user_tokens` | 会话快照校验与撤销 |
| `backend/open_webui/utils/mfa.py` | `matching_step` / `load_challenge` | TOTP 防重放与挑战校验 |
| `backend/open_webui/utils/models.py` | `get_all_models` | 模型目录聚合中枢 |
| `backend/open_webui/utils/router_models.py` | `resolve_router_model` | 三级路由决策 |
| `backend/open_webui/retrieval/vector/main.py` | `VectorDBBase` | 向量库抽象 |
| `backend/open_webui/retrieval/vector/utils.py` | `merge_hybrid_search_results` | RRF 混合融合 |
| `backend/open_webui/utils/tool_calling.py` | `parse_arguments` / `prepare_tool_call` | 工具参数净化 |
| `backend/open_webui/utils/tool_search.py` | `apply_tool_search` / `rank_deferred_tools` | 延迟工具发现 |
| `backend/open_webui/internal/db.py` | `get_async_db` / `dumps_json_for_db` | 双引擎数据库层 |
| `backend/open_webui/storage/provider.py` | `StorageProvider` / `get_storage_provider` | 文件存储抽象 |

## 参考

- [open-webui 源码仓库](https://github.com/open-webui/open-webui)
- [open-webui 官方文档](https://docs.openwebui.com/)
- [PostgreSQL 系统目录文档](https://www.postgresql.org/docs/current/catalogs.html)
- [OWASP LLM Top 10](https://genai.owasp.org/llm-top-10/)

## 与主核 / AI 的关系

open-webui 后端与多模态数据库内核在五个核心问题上给出同构的答案，但成熟度差距明显——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，快照可见性。** `is_valid_token` 的 `session_stamp` 与 MFA 挑战的 `session_stamp` 对应 PG 的 MVCC 快照与 `xmin`/`xmax`——**「凭证携带快照标识，服务端用当前状态裁决」**，但 PG 有完整可见性规则，open-webui 只有一个字段的相等比较。

**其二，命名与命名空间。** S3 的 `key_prefix`、API Key 的端点白名单、router 路由的模型 ID 对应 PG 的 schema / `search_path` / `pg_settings.source`——**「共享资源里要有可区分的命名空间与安全来源」**。

**其三，抽象与能力声明。** `VectorDBBase` / `StorageProvider` / `hybrid_search` 返回 None 对应 PG 的 `pg_am` 访问方法族与 `amcan*` 能力标志——**思路相同，但 PG 的能力是系统化声明的，open-webui 靠 `getattr` 运行时探测**。

**其四，大字段按需加载。** 向量元数据剔除 10 个大字段、云存储复用本地暂存对应 PG 的 TOAST 与 buffer pool 页——**「大对象不进快速路径」**。

**其五，多步写入的原子性。** 「本地写 + 远端上传」没有事务，对应 PG 的事务、`pg_locks` 与 `VACUUM FULL` 的生命周期——**「多步外部写入要有状态视图与补偿」是 open-webui 明确缺失的一层**。

**但有一处成熟度差距值得主核与 agent 特别警惕：「系统状态、配置来源、执行路径要能查询」。** 主核有 `pg_stat_activity`、`pg_settings.source`、`EXPLAIN ANALYZE`、`pg_locks`，能回答「现在有哪些会话、配置从哪来、查询怎么跑、锁在谁手里」；open-webui 的撤销、路由决策、后端能力、连接池与存储对象状态都藏在代码与进程内存里——**这三类问题必须能回答**。

**对 AI 工程，本组十个机制直接可用。** 其一，**「令牌带服务端快照」**：agent 的长期凭证要能即时撤销。其二，**「确定性规则优先于概率判定」**：agent 的路由要有硬规则。其三，**「内容签名要确定且排除易变字段」**：agent 的缓存键不能被扰动。其四，**「把模型输出当不可信输入」**：agent 的工具参数要严格校验。其五，**「缓存绑定依赖身份」**：agent 的向量缓存换模型要失效。其六，**「多步外部写入要有状态视图与补偿」**：agent 的对象存储不能假装原子。
