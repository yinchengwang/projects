---
project: fastgpt
feature: dal-repository
title: 双引擎 DAL 仓储与索引同步
page_type: feature
schema_version: 1
refs:
  - path: packages/dal/db/container.ts
    symbols: [defineRepoToken, injectRepo]
  - path: packages/dal/db/mongo/collection.ts
    symbols: [defineMongoCollection]
  - path: packages/dal/db/mongo/indexSync.ts
    symbols: [syncMongoCollectionIndexes]
---
## 一句话职责

用惰性 Proxy 在 Mongo/OceanBase 双引擎间解析领域仓储，并在声明期约束集合定义、在启动期只增补建受管索引。

## 机制是什么

`packages/dal` 是 FastGPT 的数据访问层，核心抽象是 `RepoToken<TRepo>` 与 `injectRepo`。`defineRepoToken(name, providers)` 声明一个领域仓储的双引擎实现：`providers.mongo` 必填，`providers.oceanbase` 可选。注释说明「模块加载期零副作用；运行时按 `DbRuntime` 生命周期缓存单例，混合模式下未实现 OceanBase 的 Mongo 专用仓储自动解析到伴生 Mongo `DbRuntime`，纯 OceanBase 模式保持 fail-closed」。

**惰性注入是关键。** `injectRepo(token)` 返回一个 `Proxy({})`，`get` 陷阱在第一次访问属性时才 `resolveRepoInstance(token)`，并把方法 `bind(instance)` 后返回。这样模块导入与 `new XxxService()` 阶段都不触发数据库连接，便于测试与循环依赖管理。`then` 属性返回 `undefined` 防止 Proxy 被误当 Promise；`Symbol.toStringTag` 返回 `InjectedRepo(<name>)` 便于调试。

第二层是集合声明约束。`defineMongoCollection` 接收原生 Mongoose `Schema`（保留 `.virtual()`/`.pre()` 表达力），但强制拦截字段级隐式索引：`FORBIDDEN_FIELD_INDEX_OPTIONS = ['index', 'unique', 'sparse', 'text', 'expires']`，命中即抛 `DbConfigurationError`，错误信息明确要求「via defineMongoCollection({ indexes }), not inline option」。受管索引名若以 `fg_` 开头必须符合 `^fg_[a-z0-9_]+$` 且 ≤63 ASCII 字节；重复索引名也拒绝。实际 `Model` 由 `MongoRepositoryBase` 在 constructor 内按 `DbRuntime` 幂等绑定。

第三层是启动期索引同步 `syncMongoCollectionIndexes`。它有完整的报告类型：`created` / `skippedExisting` / `ttlUpdated` / `optionDriftWarnings` / `errors`，以及独立的 `inspectMongoIndexes`（`missingIndexes`/`optionMismatches`/`extraManagedIndexes`/`legacyOrCustomerIndexes`）。注释强调「启动期 Mongo 同步仅做异步只增补建，绝不自动删除索引」，且 `detectNonTtlOptionDrift` 对 partial/unique/sparse/collation 做双向比对——「声明为全量索引但现网带有 partialFilterExpression / unique / sparse / collation，必须判为漂移而绝不静默放行」。

## 怎么实现的

`resolveRepoInstance(token)` 先取 `getDbRuntime()`；若主引擎是 oceanbase 且 token 不支持（`supportsDialect('oceanbase') === false`），尝试 `getConfiguredDbRuntime('mongo')` 作为伴生运行时，找不到就 fail-closed 抛错。然后按 `WeakMap<DbRuntime, Map<RepoToken, object>>` 缓存实例——用 WeakMap 让运行时销毁时缓存自动回收。`defineRepoToken` 的 `resolveFactory(dialect)` 在 oceanbase 分支检查 `providers.oceanbase === undefined` 时抛 `DbConfigurationError('OceanBase ${name} is not yet implemented')`，其余返回 mongo provider。

`defineMongoCollection` 的 `assertNoInlineFieldIndexes` 遍历 `schema.paths`，对每个 `schemaType.options` 检查五个禁用键；定义期还校验空 key、非法 `fg_` 名称、重名索引。通过校验后把 `indexes` 逐个 `schema.index(idx.key, idx.options)` 注册（用 `appliedSchemas: WeakSet<Schema>` 防重复），最后 `Object.freeze` 返回描述符。

`indexSync.ts` 的归一化函数是精度关键：`normalizeValue` 递归排序对象键；`normalizeCollation` 忽略 ICU `version` 并补齐 MongoDB 默认值（`caseLevel: false`、`strength: 3` 等），`locale === 'simple'` 归一化为 `undefined`；`buildNormalizedMongoKeySignature` 把 `_fts`/`_ftsx` + `weights` 的复合 text 索引压成 `$text` 占位 + 排序后的字段列表，避免字段顺序差异误判。`isTextIndexSpec` 通过 `key._fts === 'text'`、`textIndexVersion` 或 `weights` 判断。`dropManagedMongoIndexIfExists` 返回 `dropped`/`missing`/`skipped_mismatch` 三态，按名/键/选项精确清理并遵循 `MONGO_DEPRECATE_INDEX`——**只清受管索引，保留客户 DBA 自建与来源不明索引**。

## 关键取舍

**源码事实：** `packages/dal/db/container.ts`（91 行）`defineRepoToken` 注释「模块加载期零副作用……混合模式下未实现 OceanBase 的 Mongo 专用仓储自动解析到伴生 Mongo `DbRuntime`，纯 OceanBase 模式保持 fail-closed」；`injectRepo` 返回 Proxy，`then` 返回 undefined，`Symbol.toStringTag` 返回 `InjectedRepo(...)`；`runtimeInstanceCache` 是 `WeakMap<DbRuntime, ...>`。`packages/dal/db/mongo/collection.ts`（128 行）`FORBIDDEN_FIELD_INDEX_OPTIONS` 五键拦截；`fg_` 索引名正则 + 63 字节上限。`packages/dal/db/mongo/indexSync.ts`（1109 行）报告类型含 `created`/`skippedExisting`/`ttlUpdated`/`optionDriftWarnings`/`errors`；注释「启动期 Mongo 同步仅做异步只增补建，绝不自动删除索引」。

**架构推论：** 「惰性 Proxy」把仓储解析推迟到实际调用，代价是类型系统无法在编译期发现缺失方法。

**架构推论：** 「双引擎 token 声明」让迁移期按仓储粒度渐进切换，未实现的 OceanBase仓储显式 fail-closed 而非静默降级。

**架构推论：** 「声明期禁字段级索引」把索引定义收敛到单一位置，避免隐式索引散落。

**架构推论：** 「只增补建 + 精确清理」尊重客户自建索引，把 schema 变更拆成两版本 Expand-Contract。

而有一处主核明显更强：**索引状态的可查询性**。FastGPT 有 `inspectMongoIndexes` 报告，但需要主动调用；PG 的 `pg_index.indisvalid`/`indisready` 与 `pg_stat_user_indexes.idx_scan` 在系统视图中持续可见，且 `REINDEX` 有完整生命周期。**「索引状态持续可查」是主核更强的观测能力。**

对 agent 工程最直接的价值有五条。其一，**「惰性注入」**：模块加载零副作用。其二，**「双引擎渐进迁移」**：按组件粒度切换存储。其三，**「定义期约束」**：把隐式配置收敛到单一入口。其四，**「只增补建索引」**：迁移不破坏客户数据。其五，**「漂移要显式报告」**：配置不一致不静默放行。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `packages/dal/db/container.ts` | `defineRepoToken` | 双引擎仓储 Token 声明（91 行） |
| `packages/dal/db/container.ts` | `injectRepo` | 惰性 Proxy 注入 |
| `packages/dal/db/mongo/collection.ts` | `defineMongoCollection` | 集合描述符与索引声明约束 |
| `packages/dal/db/mongo/indexSync.ts` | `syncMongoCollectionIndexes` | 启动期只增补建索引同步（1109 行） |

## 参考

- [FastGPT DAL 容器源码](https://github.com/labring/FastGPT/blob/main/packages/dal/db/container.ts)
- [FastGPT Mongo 集合声明](https://github.com/labring/FastGPT/blob/main/packages/dal/db/mongo/collection.ts)
- [PostgreSQL 索引状态视图](https://www.postgresql.org/docs/current/catalog-pg-index.html)
- [MongoDB 索引管理文档](https://www.mongodb.com/docs/manual/indexes/)

## 与主核 / AI 的关系

FastGPT 的 DAL 与主核（多模态数据库内核）在「**存储抽象与迁移纪律**」这个问题上高度同构——PG 的访问方法、系统目录与索引生命周期就是答案。

**「双引擎 RepoToken」在主核里有精确对应：PG 的表访问方法（TableAm）。** 上层计划/执行器不关心底层是 heap 还是其他存储；FastGPT 的业务代码通过 token 间接访问仓储。但 PG 的 `pg_class.relam` 可查询，FastGPT 的 token 解析路径只在运行时确定。

**「惰性 Proxy 注入」在主核里有对照：PG 的 `relcache` 按需加载。** 系统表条目在第一次访问时载入并缓存，之后复用。

**「声明期禁字段级索引」在主核里有对照：PG 的 DDL 统一入口。** 索引只能通过 `CREATE INDEX` 声明，不能藏在列定义里（除 PRIMARY KEY 约束）。

**「只增补建 + 两版本收缩」在主核里有对应：PG 的 `CREATE INDEX CONCURRENTLY` + `DROP INDEX CONCURRENTLY`。** 都是为了避免阻塞线上流量而把变更拆成阶段。

**「选项漂移检测」在主核里有对应：PG 的 `pg_index.indisvalid` 与 `REINDEX`。** 索引损坏或定义变化时标记失效并重建。

而有一处成熟度差距值得警惕：**FastGPT 的索引报告需要主动调用，PG 把索引状态与使用率放进 `pg_index`/`pg_stat_user_indexes` 系统视图持续可查**。**「状态要可观测、不需要主动探测」是主核更强的方向。**

对 agent 工程最直接的价值有五条。其一，**「惰性注入」**：模块加载零副作用。其二，**「双引擎渐进迁移」**：按组件切换存储。其三，**「单一定义入口」**：禁止隐式配置。其四，**「变更不破坏存量」**：只增补建索引。其五，**「漂移显式化」**：配置不一致必须报告。
