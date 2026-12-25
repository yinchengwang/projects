---
project: sonic
feature: config-runtime-params
title: 配置分组与运行时参数：五个分组怎么装载，alternates_try 怎么当预算花
page_type: feature
schema_version: 2
refs:
  - path: core/src/config.rs
    symbols: [Config, NormalizationConfig, TokenizationConfig, StopwordsConfig, SearchConfig, UnicodeNormalization, validate, to_stopwords]
  - path: server/src/config.rs
    symbols: [Config, parse, defaults_toml, read_config, migrate_channel_search]
  - path: server/src/main.rs
    symbols: [make_app_args, DEFAULT_CONFIG_FILE_PATHS, read_config, AppArgs]
  - path: core/src/executor/search.rs
    symbols: [search, query_alternates_try, higher_limit, merge_suggestions, unchecked_sub]
  - path: core/src/lexer/token.rs
    symbols: [Preprocessor, normalization_config, tokenization_config, preprocess]
---

# 配置分组与运行时参数：五个分组怎么装载，alternates_try 怎么当预算花

## 先讲个场景

你把 Sonic 的 `query_alternates_try` 从默认的 4 改成 16，期望「错字查询能多召回一些候选」。重启后一测，同一个错字查询确实多返回了几条 id；但再试一个热门错拼词，结果数量没有增加，而查询耗时明显变长。你翻配置文档，只看到一句「后备尝试次数」，不知道 16 到底表示「最多尝试 16 个词」还是「最多收 16 个 id」。看源码才发现：这个数是**整次查询共享的 id 预算**，前缀后备和纠错后备都从同一个计数器里 `unchecked_sub(1)` 扣，扣到 0 就全停。一个热门错拼词的候选列表一口气就能把预算吃光，后面的词一个都轮不到。

同时你改了 `[search] query_limit_default`，发现 `LIMIT` 没带的时候返回条数变了；改 `[normalization] unicode_normalization = "nfkc"`，入库与查询都变了，但老数据的词还是按旧规则存的；改 `[tokenization] compat_split_special_patterns = false`，邮箱地址这类特殊 token 的切法又变了。这三类参数分属五个配置分组，装载路径也不同：有的在启动时反序列化一次，有的需要在 main 里交叉校验，有的只在某一次 executor 调用里当预算用。

这一页把配置从「命令行 / 文件 / 环境变量」一路追到 `SearchConfig.query_alternates_try` 的扣减点，再说明哪些参数一改就要重建索引、哪些只是调一次查询的预算。

## 一句话职责

`core::Config` 把参数分成 `normalization`、`tokenization`、`stopwords`、`search`、`store` 五组；server 侧 `Config::parse` 用 config crate 把内置默认值、指定或搜索到的 TOML 文件、`SONIC_` 前缀环境变量三层叠加，反序列化后再做兼容迁移与交叉校验；其中 `search.query_alternates_try` 在 `Executor::search` 里被当作整次查询的后备 id 预算，前缀与模糊两条分支共用同一个递减计数器。

## 机制是什么

### 五个分组各管一段生命周期

`core/src/config.rs` 的 `Config` 结构只有五个字段，却是全仓参数的唯一归口：

| 分组 | 结构 | 代表字段 | 生效阶段 |
|---|---|---|---|
| `normalization` | `NormalizationConfig` | `unicode_normalization`、`diacritic_folding_enabled`、`stemming_enabled` | 入库与查询分词时，改变词的形态 |
| `tokenization` | `TokenizationConfig` | `detect_special_patterns`、`compat_split_special_patterns` | Lexer 切词时，改变 token 的边界 |
| `stopwords` | `StopwordsConfig` | `allow`、`deny` | 预处理器过滤词，入库与查询共用 |
| `search` | `SearchConfig` | 三个 limit、`query_alternates_try`、两个 IDF 阈值、`typo_factor_word_lengths` | 查询期预算与打分 |
| `store` | `StoreConfig` | `kv`、`fst` 两个子结构 | 存储打开与后台整理 |

分组不是装饰：`Preprocessor` 构造时分别拿 `tokenization_config`、`normalization_config`、`stopwords_config`，`Executor::search` 拿 `app_conf.search.*` 与 `app_conf.store.kv.retain_word_objects`。所以「改哪个分组会影响已有索引」这个问题可以按组回答——前两组改变词的形态，改了必须重建；`search` 组只改变怎么查，改完重启即可。

### 装载顺序：默认值 → 文件 → 环境变量

`server/src/config.rs::Config::parse` 的 builder 链是固定的三步。`defaults_toml()` 给出全量 TOML 默认值字符串，先 `add_source(File::from_str(..., Toml))`；再 `add_source(source)`，这里的 `source` 来自 `read_config`；最后 `add_source(Environment::with_prefix("SONIC").separator("__").prefix_separator("_"))`。后加的覆盖先加的，所以环境变量最后生效，容器部署用它覆盖镜像里的默认配置不必改文件。前缀规则意味着 `SONIC_SEARCH__QUERY_LIMIT_DEFAULT=20` 映射到 `[search] query_limit_default`——`SONIC_` 是前缀，`__` 是层级分隔符，字段内部的下划线用单 `_` 保留。

<figure class="wiki-viz" data-viz="sonic-config-groups-layout" data-kind="struct-layout" data-title="Config 五个分组的字段布局：哪些改变词形态，哪些只改查询预算"></figure>

### 文件来源：命令行指定优先，否则按固定顺序搜索

`main.rs::make_app_args` 用 clap 解析唯一的 `-c/--config` 参数，产出一个只有 `config: Option<String>` 字段的 `AppArgs`。`read_config(custom_path)` 拿到它后分两条路：给了路径就要求文件必须存在，否则 `panic!("Cannot find config file at …")`，然后 `std::path::absolute` 转绝对路径读；没给就按 `DEFAULT_CONFIG_FILE_PATHS` 顺序找第一个存在的：`./config.cfg`、`/etc/sonic.cfg`、`/etc/sonic/config.toml`、`/etc/sonic/sonic.cfg.toml`、`/etc/sonic/sonic.cfg`。前两个条目带着 COMPAT 注释，说明是为了兼容历史默认位置。一个都找不到就用空字符串走默认值，不报错。

### 反序列化分两次，还有一次兼容迁移

叠加完成后的 `config::Config` 被 `clone()` 成两份：一份 `try_deserialize::<ServerConfigTemp>()` 只取 `channel` 与 `server`，另一份 `try_deserialize::<sonic::Config>()` 取 core 的五个分组。接着 `back_compat::migrate_channel_search` 处理已弃用的 `[channel.search]`：它把那里出现的字段逐个覆盖到 `core_config.search`，只覆盖显式给的，没给的不动；并打一条 warning 说以后要用 `[search]`。这个迁移在测试里被验证过——`channel.search.list_limit_default = 42` 会覆盖 `search.list_limit_default`，但 `query_limit_maximum` 没在旧段里给就保留新段的值。

### 交叉校验分散在三个地方

`core_config.validate()` 查三条时序与数值不变量（`write_buffer` 非零、KV 的 `flush_after < inactive_after`、FST 的 `consolidate_after < inactive_after`），违反直接 `panic!`。`main` 里还有一段 stopwords 校验：`allow` 与 `deny` 两个 `HashSet` 的交集非空就打日志并 `process::exit(1)`。序列化层面则有 `#[serde(deny_unknown_fields)]` 与自定义 deserializer 兜底——`to_stopwords` 把列表里每个词做 NFKD 归一后存进 `HashSet`，`compression_type` 只接受白名单值。三层校验分别管时序、语义冲突、类型与取值，没有统一入口。

<figure class="wiki-viz" data-viz="sonic-config-load-order" data-kind="flow-chart" data-title="命令行与配置文件到 Config 的覆盖顺序：三层 source、两次反序列化与三处校验"></figure>

### `alternates_try` 是一个共享预算

`Executor::search` 开头把两个量绑在一起：`higher_limit = app_conf.store.kv.retain_word_objects`（默认 1000），`alternates_try = app_conf.search.query_alternates_try`（默认 4）。精确匹配阶段不看这个预算；只有精确结果不足 `higher_limit` 且预算大于 0 时，才进入前缀后备（第 162 行条件）与模糊后备（第 196 行条件）。两条分支都调用 `merge_suggestions`，把预算以 `&mut usize` 传进去。

`merge_suggestions` 里，每个后备词先跳过与原词相同的项，再算 hash、读 KV 的 term→IIDs、过最低 IDF、乘上 bm25 分数；然后遍历候选 IID，`take(*alternates_try)` 限制本词最多取多少，并且**每取一个就 `*alternates_try = unsafe { alternates_try.unchecked_sub(1) }`**。旁边的安全注释是「最多只能走到 alternates_try 次」。这个写法省掉每次边界检查，但把正确性完全押在 `take` 的上限上；一旦将来有人改了 `take` 的范围而没同步改扣减，就会 u32 下溢而不是停在 0。

### 三个阈值决定后备怎么打分

`query_minimum_term_idf_default`（默认 0.1）与 `query_minimum_term_idf_minimum_object_count`（默认 100）是一对：桶里对象数低于后者时，前者被直接归零，即小索引不做 IDF 过滤。IDF 的计算在两处出现：`(document_count / document_frequency).ln()` 用于过滤，`bm25_lite_idf` 用于打分，前者阈值 0.1 相当于「文档频率不超过总数的约 90%」才保留。`typo_factor_word_lengths`（默认 `[4, 7, 10]`）把词长分段映射到允许的错字个数：4 字起允许 1 个错、7 字起 2 个、10 字起 3 个，空数组表示完全关闭纠错。

### limit 三兄弟各归各的分组

`query_limit_default` / `query_limit_maximum` 管 `QUERY` 的 `LIMIT` 元参数；`suggest_limit_default` / `suggest_limit_maximum` 管 `SUGGEST`；`list_limit_default` / `list_limit_maximum` 管 `LIST`。三组都在 `search` 分组里，但只在各自命令的 dispatch 里读取。默认值分别是 10/100、5/20、100/500。改 `query_alternates_try` 不会改变返回条数上限——它只影响「拿到多少候选 id 去打分」，最终仍由 `LIMIT` 截断。

## 数据结构长什么样

### `SearchConfig` 的十个字段

```rust
pub struct SearchConfig {
    pub query_limit_default: u16,
    pub query_limit_maximum: u16,
    pub query_alternates_try: usize,
    pub query_minimum_term_idf_default: f32,
    pub query_minimum_term_idf_minimum_object_count: u64,
    pub suggest_limit_default: u16,
    pub suggest_limit_maximum: u16,
    pub list_limit_default: u16,
    pub list_limit_maximum: u16,
    pub typo_factor_word_lengths: Vec<usize>,
}
```

按用途分：三个 limit 对决定命令层的参数边界；`query_alternates_try` 是后备预算；两个 IDF 字段决定小索引豁免与过滤阈值；`typo_factor_word_lengths` 决定纠错档位。类型也暗示了用法——limit 是 `u16`，因为协议里的 `LIMIT(N)` 是 16 位；预算是 `usize`，因为它直接喂给迭代器的 `take`。

### 归一与分词分组的字段形态

`NormalizationConfig` 有三个字段：`unicode_normalization: Option<UnicodeNormalization>`（枚举只有 `Nfc` 与 `Nfkc`，`serde(rename_all = "snake_case")` 让配置写 `nfc`/`nfkc`；`none` 通过 `none_string_as_none` 映射成 `None`）、`diacritic_folding_enabled: bool`、`stemming_enabled: bool`（带 `#[cfg(feature = "stemming")]`，feature 关掉时字段根本不存在）。`TokenizationConfig` 只有两个 bool：`detect_special_patterns` 与 `compat_split_special_patterns`（后者带别名 `split_special_patterns`，老配置名仍可用）。

`Preprocessor::preprocess` 的语种检测逻辑把三组参数串起来：用户传了 `LANG(...)` 就用它；没传但 `filter_stopwords` 为真就 `detect_lang`；`filter_stopwords` 为假但词干化开启时也检测；否则不检测。随后 Lexer 用 `tokenization_config` 切词，Normalizer 用 `normalization_config` 归一，停用词检查用 `stopwords_config`，词干化按 `stemming_enabled` 决定是否调 snowball。四个配置分组在一次 preprocess 里依次被读到。

### 停用词的两集合语义

`StopwordsConfig` 的 `allow` 与 `deny` 都是 `HashSet<String>`，由 `to_stopwords` 把每个词 NFKD 归一。`main` 里检查两者交集必须为空；`is_stopword` 的判定顺序是 deny 命中即停用 → 无语种走默认表 → allow 命中即保留 → 查语言表。所以 `allow` 是白名单覆盖，`deny` 是黑名单强制，`stopwords` 分组同时影响入库与查询——改它而不重建索引，会让旧词仍按旧规则入过或滤过。

### 四张表的默认值对照

| 参数 | core 测试默认 | server 实际默认 | 差异说明 |
|---|---|---|---|
| `diacritic_folding_enabled` | `true` | `false` | 服务端默认更保守，带 TODO(major) 计划改 |
| `compat_split_special_patterns` | `false` | `true` | 服务端保留兼容行为，也带 TODO(major) |
| `unicode_normalization` | `"none"` | `"none"` | 两边一致，但都标注计划改 nfkc |
| `query_alternates_try` | 4 | 4 | 一致 |
| `typo_factor_word_lengths` | `[4,7,10]` | `[4,7,10]` | 一致 |

注意 core 的 `defaults_toml()` 只是测试夹具（`#[cfg(test)]` 里的 `defaults_toml()` 函数），真正决定服务行为的是 server 的同名函数。写测试时若照抄 core 的默认值，会得到与线上不同的行为。

### 预算的扣减结构

`merge_suggestions` 的签名里 `alternates_try: &mut usize` 与 `higher_limit: usize` 并列：

```rust
for suggested_iid in suggested_iids.into_iter().take(*alternates_try) {
    *alternates_try = unsafe { alternates_try.unchecked_sub(1) };
    let inserted = update_score(/* … */);
    if inserted && scoring_matrix.len() >= higher_limit { break; }
}
```

`take(*alternates_try)` 在循环开始时求值一次，所以本词最多取 N 个；循环体每次扣 1，扣到最后一次后预算为 0。下一次调用 `merge_suggestions` 时 `take(0)` 立刻结束，前缀与模糊分支的 `alternates_try > 0` 条件也挡住后续词。预算是**按 id 计**而不是按词计——一个词的 100 个候选会吃掉 100 次预算，哪怕配置值只有 4。

这也是「预算」与「返回条数」必须分开理解的原因：预算决定有多少候选 id 进入打分池，而 `query_limit_default`（默认 10）决定最终从打分池里取几条返回。预算 4 时打分池至少有 5 个候选，但查询默认只回 10 条以内；预算 16 时打分池有 17 个候选，返回上限仍是 10。两者一个管「看多少」，一个管「给多少」，分属不同的字段，也分属不同的代码路径——前者在 `search` 的 `merge_suggestions`，后者在 `dispatch_query` 的 limit 解析。

<figure class="wiki-viz" data-viz="sonic-config-alternates-budget" data-kind="state-diff" data-title="query_alternates_try 调整前后的召回量：同一个错字查询，预算 4 与 16 的候选扣减过程"></figure>

## 怎么实现的

### 第一步：clap 只解析一个参数

`make_app_args` 构造 `Command::new(clap::crate_name!())`，挂一个 `Arg::new("config").short('c').long("config")`，然后 `matches.get_one::<String>("config").cloned()` 填进 `AppArgs`。没有别的命令行开关——所有行为调参都走配置或环境变量。这也解释了为什么「运行时参数」在这个项目里其实是「启动时参数 + 查询期预算」两类，没有 `global SET` 命令；`CONFIG` 仅在 `experimental-api` feature 下作为 control 模式命令，按 collection 接收 `SET`/`RESET` 少量实验键并会关闭重开该 collection 的 KV 库（见 [`f16-runtime-config-reopen-per-collection.md`](f16-runtime-config-reopen-per-collection.md)），其余参数改动仍要重启。

### 第二步：文件来源两条路

`read_config(Some(path))` 先检查存在性，不存在直接 panic；存在则 `std::path::absolute` 转成绝对路径，用 `config::File::from(path).format(Toml)` 作为 source。`read_config(None)` 遍历 `DEFAULT_CONFIG_FILE_PATHS`，第一个存在的路径胜出；全都不存在就用 `File::from_str("", Toml)` 作为空 source，等价于纯默认值。两个分支最后都汇入 `Config::parse(source)`。

### 第三步：三层叠加的实现细节

`config::Config::builder()` 的三次 `add_source` 顺序决定覆盖优先级。环境变量那层用 `Environment::with_prefix("SONIC")`，前缀分隔符默认是 `_`，层级分隔符显式设成 `__`。所以 `SONIC_STORE_KV_DATABASE__WRITE_AHEAD_LOG` 的路径是：去掉 `SONIC_` → `STORE_KV_DATABASE__WRITE_AHEAD_LOG` → 按 `__` 切成 `STORE_KV_DATABASE` 与 `WRITE_AHEAD_LOG` → 映射成 `[store.kv.database] write_ahead_log`。中间层级的下划线不会误当分隔符，因为只有双下划线才是层级。

### 第四步：两次反序列化为什么不能合并

`Config` 结构无法用 `#[serde(flatten)] sonic: sonic::Config` 把两组并进来——注释写明 flatten 会破坏 config crate 的类型强转，导致所有非字符串字段都要自定义反序列化。于是代码先 `try_deserialize::<ServerConfigTemp>()`，再 `try_deserialize::<sonic::Config>()`，各自从同一份叠加结果里取自己那部分。这个决定的代价是 `ServerConfigTemp` 必须手工列出 `channel` 与 `server` 两个字段，新增 server 级配置时容易忘记加。

### 第五步：兼容迁移的覆盖规则

`migrate_channel_search` 只在 `channel.search` 存在时运行，逐字段 `if let Some(v)` 覆盖。测试 `test_channel_search_migration_mixed` 验证了混合场景：旧段给 `list_limit_default=42`、新段给 `query_limit_maximum=8`，结果是前者覆盖、后者保留。这个迁移会打 warning，但不会拒绝配置——所以线上若同时出现两段，应该尽快把旧段删掉，否则改新段时容易误判哪个生效。

### 第六步：校验的三个入口

`validate()` 是 core 侧方法，在 `Config::parse` 末尾调用；stopwords 交集检查在 `main` 里，用 `process::exit(1)` 退出；serde 的类型与白名单在反序列化时报错，错误经 `expect("syntax error in config")` 变成 panic。三层都不返回 `Result`，全部是 fail-fast——配置错误只在启动期暴露，不会有「运行中降级」的状态。

### 第七步：预算在 search 里的三个扣减点

`alternates_try` 被扣减只发生在 `merge_suggestions` 一处，但它被检查在三个地方：进入前缀分支前 `alternates_try > 0`、进入模糊分支前 `alternates_try > 0`、模糊分支的 `while alternates_try > 0 && typo_factor <= max_typo_factor`。第 162 与 196 行都还要求 `scoring_matrix.len() < higher_limit`——候选已经攒够 1000 个时，即使预算没花完也不再后备。所以预算和 `higher_limit` 是两道并联的闸门，谁先关都停。

### 第八步：典型的一次后备流程

查询 `exampla`（错拼 example），假定精确匹配只找到 1 个 id、预算 4：`lookup_begins` 返回前缀词 `example`，`prefix_score` 给一个接近 1 的分数；`merge_suggestions` 读 `example` 的 IID 列表，取 min(列表长度, 4) 个 id，每个扣 1 预算。若列表有 4 个以上，预算瞬间归零，后面的 typo 分支完全不跑。改成 16 后，同一个词能吃掉 16 个候选，召回变多但耗时也涨——这正是「16 不一定比 4 好」的原因：预算被**一个热门词**垄断，而不是均摊到所有后备词。

<figure class="wiki-viz" data-viz="sonic-config-alternates-steps" data-kind="step-machine" data-title="alternates_try 从 4 到 0 的逐次扣减：一次错字查询里前缀与模糊分支谁先花掉预算"></figure>

## 一次操作里数据怎么变

以「改 `query_alternates_try = 4 → 16` 并重启，查同一个错拼词」为例，只跟踪六个量：

| 步 | 动作 | 配置值 | `alternates_try` | `scoring_matrix.len()` | 走了哪些后备 |
|---|---|---|---|---|---|
| 0 | 旧进程启动叠加 | 文件 4 | 4（每查询重置） | — | — |
| 1 | 一次查询：精确匹配 | 4 | 4（未动） | 1 | 无 |
| 2 | 进入前缀后备 | 4 | 4 → 0 | 1 → 5 | `lookup_begins` 一个词吃掉 4 个 id |
| 3 | 模糊分支条件检查 | 4 | 0 | 5 | 不进入 |
| 4 | 改文件为 16、重启 | 16 | 16（每查询重置） | — | 新 `Options` 与配置都已重建 |
| 5 | 同一查询：前缀后备 | 16 | 16 → 0 | 1 → 17 | 仍是同一个热门词吃掉全部预算 |

第 5 步是最反直觉的地方：预算从 4 涨到 16，多出来的 12 个名额依然被**第一个后备词**吃掉，而不是分给后续词。因为 `take` 与扣减都不限制「每个词最多几个」，只限制「整次查询总共几个」。想要更均衡的召回，得改代码而不是改配置。

还有一个易忽略的细节：预算是每次 `search` 调用时从配置里重新读的局部变量，不是跨请求共享的计数器。所以「预算被一个热门词吃光」只影响这一次查询，下一次查询又拿到完整的 16。这解释了为什么调大预算后 QPS 不变但单次延迟上升——总量恒定，只是每次都多干一些活。

### 另外几类参数的生效时点

| 改动 | 需要重启 | 需要重建索引 | 原因 |
|---|---|---|---|
| `query_limit_default` | 是 | 否 | 只在命令 dispatch 读取，不落盘 |
| `normalization.unicode_normalization` | 是 | **是** | 改变词的归一形态，旧词以旧形态存在 KV/FST |
| `tokenization.compat_split_special_patterns` | 是 | **是** | 改变 token 边界，同一个输入切成不同词 |
| `stopwords.allow/deny` | 是 | **是** | 改变哪些词入库，旧词条不会自动删除 |
| `typo_factor_word_lengths` | 是 | 否 | 只在查询时决定 Levenshtein 距离档位 |
| `store.kv.database.*` | 是 | 否 | 打开 DB 时翻译成 Options，旧 SST 不重写 |

### 环境变量覆盖的一个实例

容器里常写 `SONIC_SEARCH__QUERY_ALTERNATES_TRY=8`。它会在三层叠加的最后一步覆盖文件里的 4；但如果同时存在已弃用的 `[channel.search] query_alternates_try = 6`，迁移发生在叠加之后，会把 8 再覆盖成 6——**兼容迁移的优先级高于环境变量**。这是一个很容易踩的坑：以为环境变量最后生效，实际上旧段迁移在它之后。排障时要同时看文件里的 `channel.search` 段。

## 关键取舍

### 取舍一：配置结构分五组，而不是扁平表

好处是 `Preprocessor`、`Executor`、`KvStorePool` 各自只拿自己需要的组，函数签名短且不会误用别组参数。代价是同一个概念（比如「limit」）分散在 `search` 组的不同字段里，而 `channel` 组又属于 server 侧，查一个参数要走两步。`ServerConfigTemp` 的手工字段列表是另一处代价。

### 取舍二：fail-fast 校验，而不是启动后自检

`validate()` 用 `panic!`，stopwords 冲突用 `exit(1)`，反序列化错误用 `expect`。这让配置错误不可能潜伏到运行期，代价是没有任何「降级运行」——一个写错的压缩名会让服务起不来。对搜索服务而言这是合理选择：错了不如早点停下来。

### 取舍三：预算按 id 计，不按词计

`alternates_try` 每收一个候选 id 就扣 1，让总工作量有确定上界；代价是热门词可以垄断预算，调大预算不一定改善召回的多样性。若要按词均摊，需要给 `merge_suggestions` 再传一个「每词上限」参数，但那会让接口更复杂，Sonic 选择不引入。

### 取舍四：`unsafe { unchecked_sub(1) }` 换掉边界检查

在热路径上省一次比较，靠 `take(*alternates_try)` 保证不会下溢。代价是安全不变量写在注释里而不是类型里；将来任何改动 `take` 的重构都必须同步审查这行。这是典型的「用注释换性能」，适合小仓库、不适合多人高频改动的代码。

### 取舍五：兼容段优先级最高

`migrate_channel_search` 在三层叠加之后运行，让老用户升级后配置继续生效；代价是环境变量看似最高优先级却会被旧段覆盖。文档里只有一条 warning 提示，没有强制迁移路径，所以老配置可能长期潜伏。

## 边界与常见误解

**误解一：以为改 `query_alternates_try` 能改变返回条数。** 它只控制后备候选 id 的数量，最终返回多少由 `LIMIT` 与 `query_limit_maximum` 决定。预算变大只是给打分池更多候选。

**误解二：以为预算按「后备词个数」计。** 它按 id 计：`take(*alternates_try)` 与每次 `unchecked_sub(1)` 都是逐个候选 id 扣，一个热门词就能吃光全部预算。

**误解三：以为环境变量优先级最高。** 兼容迁移在三层叠加之后运行，`[channel.search]` 里显式给的值会覆盖环境变量的结果，是事实上的最高优先级。

**误解四：以为 core 的 `defaults_toml()` 是服务默认值。** 它只是 `#[cfg(test)]` 下的测试夹具，其中 `diacritic_folding_enabled = true`、`compat_split_special_patterns = false`；服务实际用的是 server 的同名函数，两者在四项上有差异。

**误解五：以为 `stemming_enabled` 总是可配。** 字段带 `#[cfg(feature = "stemming")]`，feature 没编进来时配置里写它会因 `deny_unknown_fields` 或 deserialize 失败而报错。

**误解六：以为 `CONFIG` 命令只能读取参数。** 它挂在 `experimental-api` feature 下，是 control 模式命令；`CONFIG <collection> SET …` 与 `RESET …` 是写路径，只覆盖六个实验键（三个 `sonic.disable_*` 与三个 `rocksdb.*`），并会关闭重开该集合的 KV 库；启动期的其余配置仍要重启才生效。

**误解七：以为停词配置只影响查询。** `StopwordsConfig` 被 `Preprocessor` 同时用于入库与查询；改 `allow`/`deny` 后旧索引里的词条不会自动重算。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `core/src/config.rs` | `Config` | 五个配置分组的唯一归口 |
| `core/src/config.rs` | `SearchConfig` | limit 三兄弟、预算、IDF 阈值与 typo 档位 |
| `core/src/config.rs` | `validate` | 三条启动期时序与数值不变量 |
| `core/src/config.rs` | `to_stopwords` | NFKD 归一后进 `HashSet` |
| `server/src/config.rs` | `Config::parse` | 三层 source 叠加与两次反序列化 |
| `server/src/config.rs` | `read_config` | 命令行路径与五个默认搜索路径 |
| `server/src/config.rs` | `migrate_channel_search` | 旧段覆盖新段的兼容迁移 |
| `server/src/main.rs` | `make_app_args` | clap 解析唯一的 `-c/--config` |
| `core/src/executor/search.rs` | `merge_suggestions` | 预算的 `take` 与 `unchecked_sub` 扣减点 |
| `core/src/lexer/token.rs` | `preprocess` | 四个配置分组在分词流程中的读取顺序 |

## 参考

- [Sonic 源码仓库](https://github.com/valeriansaliou/sonic)：`Config`、`SearchConfig`、`merge_suggestions` 等全部符号的出处。
- [Sonic CONFIGURATION.md](https://github.com/valeriansaliou/sonic/blob/master/CONFIGURATION.md)：五个配置分组的用户侧说明与默认值。
- [config crate 文档](https://docs.rs/config/latest/config/)：`File`、`Environment`、source 叠加与 `try_deserialize` 的语义。
- [clap 文档](https://docs.rs/clap/latest/clap/)：`Command` / `Arg` 的解析行为。
- [Rust `Iterator::take` 文档](https://doc.rust-lang.org/std/iter/trait.Iterator.html#method.take)：预算扣减依赖的上限语义。

## 与主核 / AI 的关系

主核（`engine/db/`）把配置校验写成独立层与可查询元数据；Sonic 把五个分组塞进一个结构、把校验散在 `validate`、`main`、serde 三处、把运行时预算做成一次查询里的可变整数。五条工程启示：

1. **参数分组要对齐生命周期。** 改变词形态的参数与只改查询预算的参数放在同一个 `search` 分组里会让运维误判「重启就行」；分组边界应当反映「改了要不要重建」。
2. **兼容迁移的优先级必须写进文档。** Sonic 的旧段在环境变量之后覆盖，属于事实上的最高优先级；agent 生成的配置示例若同时出现新旧两段，会制造难以诊断的行为。
3. **预算的计量单位决定调参效果。** 「后备次数」听起来像按词计，实现却按 id 计；给 agent 的参数描述必须带计量单位，否则调优建议会系统性偏差。
4. **fail-fast 优于静默降级。** 三类校验都在启动期终止，避免服务带着坏配置运行；这套纪律值得复制到任何有持久状态的系统。
5. **`unsafe` 不变量要配可检验的边界。** `unchecked_sub(1)` 靠 `take` 保证安全，注释是唯一凭证；让 agent 写这类代码时，应当要求相邻的不变量有测试或断言守护，而不只是一句 SAFETY 注释。
