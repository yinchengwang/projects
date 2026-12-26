---
project: meilisearch
feature: build-info-describe-tag-classification
title: "把 git describe 的一串文字归成四种：原型名、正式版、预发布版、不是标签；以及构建脚本如何在没有 git 目录时也能拿到它"
page_type: feature
schema_version: 2
refs:
  - path: crates/build-info/src/lib.rs
    symbols: [BuildInfo, from_build, branch, describe, commit_sha1, commit_msg, commit_timestamp, DescribeResult, Prototype, Release, Prerelease, NotATag, new, from_build, as_tag, as_prototype, prototype_name, release_version, prerelease_version, option_env, Iso8601, OffsetDateTime]
  - path: crates/build-info/build.rs
    symbols: [main, emit_git_variables, GitclBuilder, Emitter, branch, commit_timestamp, commit_message, describe, sha, rerun]
---

# 把 git describe 的一串文字归成四种：原型名、正式版、预发布版、不是标签；以及构建脚本如何在没有 git 目录时也能拿到它

## 先讲个场景

构建时要报出「这是从哪个提交来的」：分支、提交号、提交信息、提交时间，还有一个 `git describe` 的输出。**最后那个是一串人看不整齐的文字**——可能是 `v1.7.2`、`v1.7.2-rc.3`、`prototype-tag-10`、也可能是 `v1.7.0-rc.1-1-ggga-dirty`。

代码要把这串东西**归类**，才能回答「这是一个正式发布的标签吗」「这是原型名吗」。

**紧接而来的麻烦**：构建过程拿这些数据靠环境变量；而 Dockerfile 在 git 目录之外构建时那些变量不存在——于是每种取值都必须能「没有」。


第二层麻烦在**「构建信息可能一项都没有」**。在 Dockerfile 里构建时当前目录不是 git 仓库，`git describe` 无从谈起——而构建还是要成功。

第二层麻烦在**「构建信息可能一项都没有」**。在 Dockerfile 里构建时当前目录不是 git 仓库，`git describe` 无从谈起——而构建还是要成功。

这两条合起来让「构建信息缺料」成为一种常态化情形，而不是异常。

第三种情形是站在调用方一侧——它要决定拿这个构建信息做什么。
## 一句话职责

`DescribeResult::new(describe)` 依次尝试三条解析：`prototype_name`、`release_version`、`prerelease_version`；三个都不成立就是 `NotATag`。`BuildInfo::from_build()` 用 `option_env!` 取各条构建期变量、缺了就是 `None`。`build.rs` 调 `vergen_gitcl` 生成那些变量，并支持 `MEILI_NO_VERGEN` 关闭。

## 机制是什么

### 四条解析规则，各自三道

**原型名**（`prototype_name`）：文档写了三条——必须 `prototype-` 开头；必须 `-<some_number>` 结尾；**且不能是 `<some_number>-<some_number>` 结尾**。

```
let mut rsplit_prototype = describe.rsplit('-');
rsplit_prototype.next()?.parse::<u64>().ok()?;    // 最后一段必须能解析成数
rsplit_prototype.next()?.parse::<u64>().err()?;    // 倒数第二段必须不能解析成数
```

**用 `.ok()?` 与 `.err()?` 表达两条相反的判断**：`parse::<u64>()` 返回 `Result`，`.ok()?` 在「解析失败」时变成 `None`、`.err()?` 在「解析成功」时变成 `None`。**这一段把「必须/必须不」写成了 Result 的两个方向。**

**正式版**（`release_version`）：必须 `v` 开头；**不能含 `-`**；从第二个字符开始按点切**恰好三段**、且三段都能解析成 `u64`。

`dots.next().is_some()` 那行要求「切三段之后**没剩**」——于是 `v1.7.2.4` 会被拒。

**预发布版**（`prerelease_version`）：从右切出一个后缀，必须以 `rc.` 开头、其后的数字能解析；**余下那一段必须是一个正式版**（调上面那个函数）。

<figure class="wiki-viz" data-viz="meili-f48-buildinfo-classify" data-kind="flow-chart" data-title="四种标签，先判原型再判版本"></figure>

### 「不是标签」也保留原串

```
NotATag { describe: &'static str },
```

**它带一个字段**——那个原始描述串。于是 `NotATag` 并不丢弃信息，**它只是「不承认这是某个已知形态」**。

而 `as_tag(&self)` 的匹配里 `NotATag { describe: _ } => None`——**用 `describe: _` 明确忽略那个字段**。`as_prototype` 同理。

**这对方法的存在让调用方不必手写 `match`**：想知道「有没有可展示的标签名」调 `as_tag`；想知道「是不是原型名」调 `as_prototype`。

### 那些构建变量用 `option_env!`

```
let branch: Option<&'static str> = option_env!("VERGEN_GIT_BRANCH");
```

**`option_env!` 与 `env!` 的差别是「不在就编译失败」还是「不在就得到 `None`」**。这里用前者——于是「构建环境里没有这个变量」不影响编译。

`commit_timestamp` 还要把字符串解析成 `time::OffsetDateTime`：

```
let commit_timestamp = commit_timestamp.and_then(|commit_timestamp| {
    time::OffsetDateTime::parse(commit_timestamp, &Iso8601::DEFAULT).ok()
});
```

**`and_then` 里 `.ok()` 把解析失败也变成 `None`**——于是「没有时间戳」与「时间戳格式不对」都得到 `None`。

<figure class="wiki-viz" data-viz="meili-f48-option-env-chain" data-kind="matrix-grid" data-title="取值缺失时的四条路"></figure>


把这两层放在一起看，这一页的主题是**「让一个可能缺失的东西可表达，并让它被处理得体」**：四种归类把「不确定」收进一个变体、`Option` 把「缺失」收进一个值。

把这两层放在一起看，这一页的主题是**「让一个可能缺失的东西可表达，并让它被处理得体」**：四种归类把「不确定」收进一个变体、`Option` 把「缺失」收进一个值。


## 数据结构长什么样

### `BuildInfo` 五个字段，全是可选

| 字段 | 类型 | 缺了是什么 |
|---|---|---|
| `branch` | `Option<&'static str>` | `None` |
| `describe` | `Option<DescribeResult>` | `None` |
| `commit_sha1` | `Option<&'static str>` | `None` |
| `commit_msg` | `Option<&'static str>` | `None` |
| `commit_timestamp` | `Option<time::OffsetDateTime>` | `None` |

**五个字段全带 `Option`——没有一项是必需的**。这条让「在 Dockerfile 里构建、拿不到 git 信息」成为合法构建。

### 四个变体的值到底带什么

`DescribeResult` 四个变体各自携带的东西不同：

- `Prototype { name }`——一个名字；
- `Release { version, major, minor, patch }`——**全串 + 三段数字**；
- `Prerelease { version, major, minor, patch, rc }`——**全串 + 三段数字 + 一个候选号**；
- `NotATag { describe }`——原串。

**`version` 与 `major`/`minor`/`patch` 并存的意思是「保留原文，同时把解析结果也带上」**——于是展示用 `version`、比较版本大小用那三段数字。


### 为什么 `DescribeResult` 要拆成四个变体

这四种情形对调用方的意义不同：**原型名是一个开发期的占位标签（不该发布）、正式版可用于版本比较、预发布版带一个候选号、`NotATag` 表示「这不是一个可用的版本标识」**。

**拆成变体让「我能不能用它做版本号」这个判断在类型上表达出来**——而不是靠调用方去猜字符串格式。

而 `version` 与三段数字并存这一点也重要：**展示用原串，比较用数字**。若只存数字，展示时就拼不回原样（前导零之类）；若只存原串，比较就要每次重新解析。

### `Option` 的六重嵌套？不，是五个独立的 `Option`

每个字段各自 `Option`，彼此独立：分支有了、提交号没有，是合法的组合。**于是「这个构建知道自己的分支但不知道提交号」是一个可表达的状态**。

### 为什么 `DescribeResult` 要拆成四个变体

这四种情形对调用方的意义不同：**原型名是一个开发期的占位标签（不该发布）、正式版可用于版本比较、预发布版带一个候选号、`NotATag` 表示「这不是一个可用的版本标识」**。

**拆成变体让「我能不能用它做版本号」这个判断在类型上表达出来**——而不是靠调用方去猜字符串格式。

### 两个 `as_` 方法其实是两个不同的问题

`as_tag()` 与 `as_prototype()` 各回答一个问题：**`as_tag` 是「有没有一个可当成标签名的字符串」——原型与两个版本都算有；`as_prototype` 是「这是不是原型名」。**

于是 `Release` 的 `as_prototype` 返回 `None`、`Prototype` 的 `as_tag` 返回 `Some`。**两条判断并不互斥（一个原型名也算一个标签名）**——这从两个方法的匹配模式就能读出来。

四个变体的 `as_tag` 里三个返回 `Some(version)` 或 `Some(name)`——**只有 `NotATag` 返回 `None`**。
## 怎么实现的

### `build.rs` 里的 `MEILI_NO_VERGEN` 与「缺省为真」

```
let has_vergen =
    !matches!(std::env::var_os("MEILI_NO_VERGEN"), Some(x) if x != "false" && x != "0");
anyhow::ensure!(has_vergen, "disabled via `MEILI_NO_VERGEN`");
```

**这段读起来绕**：`matches!` 的模式是「变量存在、且它的值不是 `false` 也不是 `"0"`」——**满足这个条件时 `!matches!` 为假、于是 `ensure!` 报错**。

**换句话说**：`MEILI_NO_VERGEN` 被设成任何非 `false`、非 `0` 的值时，就关掉生成代码；**没设、或者设成 `false`/`0` 时，照常生成**。

**这条「设了就是关、`false` 也算关」的语义**可以用 `MEILI_NO_VERGEN=1` 来关闭——而 `=false` 等于没关闭。

### 不把这个失败当成错误

```
fn main() {
    if let Err(err) = emit_git_variables() {
        println!("cargo:warning=vergen: {}", err);
    }
}
```

**`emit_git_variables()` 失败时不 `panic`，而是打一行 `cargo:warning`**。于是「没有 git 信息」不会让整个构建失败——**那些变量没有，`option_env!` 各自得到 `None`**。

这条「构建期信息缺失是警告不是错误」与上面五字段全 `Option` 是同一件事的两面。

### 构建脚本里那五行配置

```
builder.branch(true);
builder.commit_timestamp(true);
builder.commit_message(true);
builder.describe(true, true, None);
builder.sha(false);
```

**`sha(false)`** 明确关掉了 sha 的生成——虽然 `BuildInfo` 里有 `commit_sha1` 字段。**这条值得注意**：字段在、但构建脚本不生成它，于是它恒为 `None`。

**注释解释了为什么要在 Dockerfile 里手工传这些变量**：

> 「any code that needs VERGEN_ environment variables should take care to define them manually in the Dockerfile and pass them in the corresponding GitHub workflow ... due to the Dockerfile building the binary outside of the git directory.」

<figure class="wiki-viz" data-viz="meili-f48-example-classifications" data-kind="layer-graph" data-title="七个例子各自的归类"></figure>


测试里有四个辅助函数（`assert_not_a_tag` 等）各对应一种变体——**它们让「断言某个串归到哪一类」读起来是一句话**。这条命名上的便利在读写测试时价值不小。

测试里有四个辅助函数（`assert_not_a_tag` 等）各对应一种变体——**它们让「断言某个串归到哪一类」读起来是一句话**。

那条注释「any code that needs VERGEN_ environment variables should take care to define them manually in the Dockerfile」说明了**为什么 `option_env!` 的缺失必须被容忍**：在 Dockerfile 里构建时那些变量靠手工传，很可能就不在。

`DescribeResult::from_build()` 用 `?` 直接绑定 `option_env!("VERGEN_GIT_DESCRIBE")`——**变量不在就让整个函数返回 `None`**。于是没有 `describe` 时不调 `new`。
## 一次操作里数据怎么变

设 `VERGEN_GIT_DESCRIBE` 的值是 `v1.7.2`。`DescribeResult::from_build()` 读到它、调 `new`。

`new` 依次尝试：`prototype_name("v1.7.2")`——不以 `prototype-` 开头，`None`；`release_version("v1.7.2")`——以 `v` 开头、不含 `-`、切三段 `1`/`7`/`2` 全是数字、无剩余，成立 → `Release { version: "v1.7.2", major: 1, minor: 7, patch: 2 }`。

于是 `describe` 是 `Some(Release { ... })`，`as_tag()` 返回 `Some("v1.7.2")`。

若值是 `v1.7.2-rc.3`：`prototype_name` 失败（不以 `prototype-` 开头）；`release_version` 失败（含 `-`）；`prerelease_version` 从右切出 `rc.3`、以 `rc.` 开头、`3` 能解析；余下 `v1.7.2` 交给 `release_version`、成立 → `Prerelease { version: "v1.7.2-rc.3", major: 1, minor: 7, patch: 2, rc: 3 }`。

若值是 `v1.7.0-rc.1-1-ggga-dirty`（测试里的例子）：三条依次都失败——`prerelease_version` 从右切出的是 `dirty`、不以 `rc.` 开头 → `NotATag { describe: "v1.7.0-rc.1-1-ggga-dirty" }`。**一条「带脏标记的版本」被归为「不是标签」。**

再看「没有 git 信息」：`emit_git_variables` 返回 `Err`、`main` 打一条 `cargo:warning`、构建继续。`from_build()` 里每个 `option_env!` 都得到 `None`，`describe` 也是 `None`。


第六条是「`prototype-tag-10`」：以 `prototype-` 开头、从右切成 `10`（能解析成数，通过）与 `tag`（不能解析，通过另一条判断），于是归为原型名。

第七条是「`prototype-tag-0-1`」：从右切成 `1`（能解析）与 `0`（也能解析）——于是「倒数第二段必须不是数字」这条规则把它拒掉。**这条规则是一道刻意的边。**

第八条是「`v1.7.2.4`」：`release_version` 里那段 `dots.next().is_some()` 发现多出一段、返回 `None`。**这条「恰好三段」的规则把四点版本拒掉。**

第九条是「`v1.7.2-rc`（没有 `.` 与数字）」：`prerelease_version` 里 `prerelease.starts_with("rc.")` 为假（是 `rc` 不是 `rc.`），于是整支失败、落到 `NotATag`。

第十条是「`prototype-long-name-tag-10`（测试里的例子）」：从右切成 `10` 与 `tag`——`tag` 不是数字，于是通过。**它说明这条不算「倒数第二段」是哪一段——只是紧挨最后一段的那一段。**

第十一条是「`dirty` 串 `v1.7.0-1-ggga-dirty`」：`prerelease_version` 从右切出 `dirty`、不以 `rc.` 开头 → `NotATag`。**一条脏版本是这里最常见的「不是标签」。**

第十二条是「`build` 时设了 `MEILI_NO_VERGEN=1`」：`emit_git_variables` 里的 `ensure!` 返回错误、`main` 打一条警告——**于是所有 `option_env!` 都得到 `None`**。

第十三条是「设了 `MEILI_NO_VERGEN=false`」：`matches!` 不成立、`!matches!` 为真——**于是照常生成**。

第十四条是「`describe` 的值是 `whatever`（测试里的例子）」：三条解析都不成立 → `NotATag`。

第十五条是「`prototype-tag-0`」：从右切成 `0`（能解析）与 `tag`（不能解析）——通过，是一条合法的原型名。

第十六条是「`commit_timestamp` 是一串不合法的 ISO 时间」：`OffsetDateTime::parse` 返回错误、`.ok()` 变 `None`。

第十七条是「分支名不为空、提交号为空」：两个字段各是 `Some`/`None`——**五个 `Option` 彼此独立，这种组合是合法的**。
## 关键取舍

- **四种归类、依次尝试。** 一个字符串落到恰一个变体；代价是「原型名」优先于「版本名」——若某串两样都像，归原型。
- **`.ok()?` 与 `.err()?` 表达两条相反判断。** 紧凑；代价是「必须不是数字」这类读起来要停一下。
- **`NotATag` 也保留原串。** 不丢信息；代价是它仍是一个「带值」的变体、不是单元变体。
- **五个字段全 `Option`。** 缺构建信息也能编译；代价是每个用到它的地方都要处理 `None`。
- **`option_env!` 而不是 `env!`。** 变量缺失不致编译失败；代价是「忘了设」是静默的。
- **构建脚本失败只警告。** 不阻断构建；代价是「构建信息缺失」可能不被注意。
- **`sha(false)`。** 不生成 sha；代价是 `commit_sha1` 字段恒为 `None`。
- **`MEILI_NO_VERGEN` 用「设了就是关」的语义。** 一条变量能关整个环节；代价是 `=false` 等于没关。


八条取舍的共同背景是**这是一段构建期信息的代码**：它只被 `from_build` 调一次、结果展示给人看。于是「别让构建失败」比「别丢信息」更要紧——所有错误都被降级成了 `None`。

八条取舍的共同背景是**这是一段构建期信息的代码**：它只被 `from_build` 调一次、结果展示给人看。于是「别让构建失败」比「别丢信息」更要紧——所有错误都被降级成了 `None`。
## 边界与常见误解

- **`v1.7.2-rc.3` 是 `Prerelease`，不是 `NotATag`。** `v1.7.0-rc.1-1-ggga-dirty` 才落 `NotATag`。
- **`as_tag()` 对 `NotATag` 返回 `None`。** 对 `Prototype` 返回那个名字。
- **`commit_sha1` 恒为 `None`。** 构建脚本里 `sha(false)`。
- **构建脚本失败只打 `cargo:warning`。** 不阻断构建。
- **`MEILI_NO_VERGEN=false` 不关闭。** 语义是「设了非 false/0 就是关」。
- **「必须不是数字」用 `.err()?` 写。** 读 `parse` 的结果方向时不要搞反。
- **`build.rs` 需要手动传变量。** Dockerfile 在 git 目录外构建，要靠手工传。

- **`prototype-tag-0-1` 被拒。** 倒数第二段也是数字，触发 `.err()?` 失败。
- **`version` 与三段数字并存。** 展示用原串、比较用数字。
- **`prototype-tag-0-1` 被拒。** 倒数第二段也是数字。
- **版本串与三段数字并存。** 展示用原串、比较用数字。
- **`v1.7.2.4` 被拒。** 「恰好三段」那条规则。
- **两条 `as_` 判断不互斥。** 原型名的 `as_tag` 也返回 `Some`。
- **只有最后一个连字符前的段要判「不是数字」。** 跟它再前面的段无关。
- **脏版本是最常见的 `NotATag`。** 构建时没提交干净就会得到它。
- **`Option` 的五个字段彼此独立。** 分支有了提交号没有也是合法组合。
- **`MEILI_NO_VERGEN=1` 切到「都没有」那一路。** 设了非 false/0 就是关。
- **一处 `sha(false)` 让 `commit_sha1` 恒为 `None`。** 字段在、值没有。
- **`whatever` 不是标签。** 三条都不成立就落 `NotATag`。
- **`prototype-tag-0` 是合法原型名。** 最后一个连字符后面的段可解析成数、前一段不可。
## 源码落点

- [`BuildInfo` 的五个可选字段](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L4-L13)：`branch`、`describe`、`commit_sha1`、`commit_msg`、`commit_timestamp` 全是 `Option`。
- [用 `option_env!` 取构建变量](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L15-L31)：四条 `option_env!`、`commit_timestamp.and_then(... .ok())` 的两段转换。
- [四种归类的构造与 `from_build`](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L33-L62)：`DescribeResult` 四个变体、`new` 的三条尝试与 `NotATag` 兜底、`from_build` 的 `option_env!("VERGEN_GIT_DESCRIBE")?`。
- [`as_tag` 与 `as_prototype`](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L64-L80)：两处 `NotATag { describe: _ } => None`。
- [原型名的三条与 `.ok()?`/`.err()?`](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L82-L97)：`starts_with("prototype-")`、`rsplit('-')`、两条相反的解析判断。
- [正式版的三段数字](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L99-L117)：`starts_with('v')`、`contains('-')` 拒绝、`dots.next().is_some()` 拒多段。
- [预发布版借正式版解析](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L119-L134)：`rsplit('-')` 切后缀、`starts_with("rc.")`、`release_version(release)?`。
- [测试里的三类断言](/D:/opensource-repos/search/meilisearch/crates/build-info/src/lib.rs#L136-L186)：`assert_not_a_tag`、`assert_proto`、`assert_release`、`assert_prerelease` 四个辅助与四个测试。
- [`MEILI_NO_VERGEN` 的「设了就是关」](/D:/opensource-repos/search/meilisearch/crates/build-info/build.rs#L1-L16)：`matches!` 与 `!matches!` 的那两行、`anyhow::ensure!`。
- [五行 `GitclBuilder` 配置](/D:/opensource-repos/search/meilisearch/crates/build-info/build.rs#L18-L32)：`branch`/`commit_timestamp`/`commit_message`/`describe`/`sha(false)` 与那段 Dockerfile 注释。

## 参考

- [Meilisearch 源码仓库](https://github.com/meilisearch/meilisearch)：`crates/build-info/src/lib.rs` 与 `crates/build-info/build.rs`，本页所有符号的出处。
- [Rust `option_env!` 的文档](https://doc.rust-lang.org/std/macro.option_env.html)：本页只用它确认「变量不在时得到 `None` 而不是编译错误」这条语义。

## 与主核 / AI 的关系

这是「把一坨构建期文字归成有限几种」的一组做法：四条解析规则、`NotATag` 保留原串、五个字段全可选、构建失败只警告。需要记住的三条边界是——带脏标记的版本归为「不是标签」、`commit_sha1` 恒为 `None`、以及 `MEILI_NO_VERGEN=false` 并不关闭。把第一条当成「带后缀也是发布版」，会在一个带 `-dirty` 的构建上得到一个「是标签」的错误结论。
