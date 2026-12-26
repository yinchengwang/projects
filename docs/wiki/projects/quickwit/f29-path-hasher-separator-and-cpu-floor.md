---
project: quickwit
feature: path-hasher-separator-and-cpu-floor
title: "段与段之间必有一个分隔字节：增量哈希树路径、用摘要重造可克隆的哈希状态，以及三层回退的 CPU 数探测"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/path_hasher.rs
    symbols: [SEPARATOR, PathHasher, append, finish_leaf, finish_intermediate, hash_path, clone]
  - path: quickwit/quickwit-common/src/shared_consts.rs
    symbols: [FIELD_PRESENCE_FIELD_NAME, MINIMUM_DELETION_GRACE_PERIOD, split_deletion_grace_period, SCROLL_BATCH_LEN, SPLIT_FIELDS_FILE_NAME, DEFAULT_SHARD_THROUGHPUT_LIMIT, DEFAULT_SHARD_BURST_LIMIT, DEFAULT_SHARD_SCALE_UP_FACTOR, MIB]
  - path: quickwit/quickwit-common/src/cpus.rs
    symbols: [num_cpus, num_cpus_aux, parse_cpu_to_mcpu, get_num_cpus_from_env]
---

# 段与段之间必有一个分隔字节：增量哈希树路径、用摘要重造可克隆的哈希状态，以及三层回退的 CPU 数探测

## 先讲个场景

两件看似无关的事，做法却是同一种思路——**把一个「看起来能直接算」的东西，换成「按明确顺序逐层算出」的东西**：

- **树路径的哈希**：给定 `["a", "bc"]` 与 `["ab", "c"]`，逐段拼起来都是 `"abc"`。若不额外处理，这两条不同路径会得到同一个哈希——**这不是哈希碰撞，是输入本身相同**。
- **CPU 数的探测**：容器里 `available_parallelism` 给的可能是宿主的核数而不是配额（限流），而 K8s 与运维又各自给出字符串形式的配额。三层来源需要一个明确的优先顺序与兜底值。


这两件事还有一个共同点：**它们都不是「算一次就完」的纯函数，而是被反复调用、且必须给出一致结果的东西**。路径哈希在树遍历中被逐层调用、每一次都要与上一层的摘要对齐；CPU 数在每个分片决策里被问一次、答案必须全进程一致。于是两者都需要「一次初始化 + 稳定复现」这类结构。
## 一句话职责

`PathHasher` 是 `fnv::FnvHasher` 的一层薄包装，`append(segment)` 写内容**再写一个分隔字节**，`finish_leaf()` 取摘要，`finish_intermediate()` 在摘要之上**再哈希一次分隔字节**。`num_cpus()` 按「`QW_NUM_CPUS` 环境变量 → `KUBERNETES_LIMITS_CPU` → 操作系统 → 2」四层顺序取值，并用 `LazyLock` 只算一次。

## 机制是什么

### 分隔字节是「不给自然碰撞留机会」

```
const SEPARATOR: &[u8] = &[255];
```

注释给了两条理由，都值得记：

- **「我们用 255 当分隔符，因为它不会被 UTF-8 用到」**——这条让分隔符在**任何合法文本内容里都不可能自然出现**。于是「内容里的 255」与「分隔用的 255」不会混淆。
- **「Tantivy 用 1 因为它对范围查询更方便，但我们这里不关心排序」**——这条对照说明了选择取决于用途。**用 1 会让整条路径的字节序保持字典序**（因为 1 小于几乎全部可打印字节），于是范围查询能直接按字节比较；用 255 则破坏了这个性质，换来的是「不会与内容混淆」。本仓不需要按路径排序，所以选了后者。
- **「注意：改这个不向后兼容！」**——因为哈希值会变，而哈希值被用于持久化结构（比如存储路径或索引键）。改一个字节就要重建全部。

`append` 的实现是两行：`write(payload)` 再 `write(SEPARATOR)`。**关键是「每段之后都写」而不是「段之间写」**——最后一段之后也写一个。这条让「前缀」与「叶子」在字节层面可以区分。

<figure class="wiki-viz" data-viz="quickwit-f29-path-hasher-separator" data-kind="flow-chart" data-title="分隔符与叶子/中间的分工"></figure>

### 叶子与中间：一次额外的分隔哈希

```
pub fn finish_leaf(&self) -> u64 { self.hasher.finish() }
pub fn finish_intermediate(&self) -> u64 {
    let mut intermediate = fnv::FnvHasher::with_key(self.hasher.finish());
    intermediate.write(SEPARATOR);
    intermediate.finish()
}
```

`finish_leaf` 直接返回摘要。`finish_intermediate` 做的是：**以当前摘要为种子新建一个哈希器，写一个分隔字节，再取摘要**。

为什么中间节点要额外哈希一次？因为若只返回当前摘要，**一条路径的叶子摘要与它的父节点摘要会相同**——`["a"]` 的叶子与 `["a"]` 作为「中间节点」的值一样。额外哈希一次把两者分开：`["a"]` 的中间值不是它自己的叶子值，而是「叶子值 + 分隔」的哈希。

这条设计的收益是**树的每一层都有独立的标识**：可以在前缀索引里存中间节点而不与叶子混淆。代价是每个中间节点多一次哈希。

### 克隆靠「摘要即状态」

```
impl Clone for PathHasher {
    fn clone(&self) -> PathHasher { PathHasher { hasher: fnv::FnvHasher::with_key(self.hasher.finish()) } }
}
```

`fnv::FnvHasher` 没有实现 `Clone`。于是这里的克隆不是「复制内部状态」，而是**把当前摘要当成新哈希器的种子**。

这是一条近似：**新哈希器与原哈希器在「已经吃过这些字节」这一点上并不等价**，但它对「继续追加同样的字节得到同样结果」这件事是等价的吗？不完全是——`finish()` 之后再 `with_key(finish())` 得到的内部状态与原来的内部状态不同，于是**同一个后续追加在两者上可能给出不同摘要**。

换句话说：这份 `Clone` 保证的是「**同一前缀派生出多条子路径时，各子路径基于同一个摘要起点**」，而不是「克隆体等同于原件」。对树遍历来说这正是需要的——**从某节点出发去探不同子分支时，每个分支都从该节点的摘要重新开始**。

注释也点明了动机：「work around the lack of Clone in the fnv Hasher」。**这是一处为了满足 trait 要求而做的语义近似**，值得在读代码时记住它不等价。

## 数据结构长什么样

### 一个字段、零额外状态

`PathHasher` 只有一个字段 `hasher: fnv::FnvHasher`，`#[derive(Default)]` 让它能零成本创建。**没有缓存、没有段计数、没有已写字节数**——全部状态就在那个哈希器里。

`hash_path` 是 `#[cfg(any(test, feature = "testsuite"))]` 的辅助函数：把 `&[&[u8]]` 逐段 `append` 再 `finish_leaf`。**它只在测试与测试套件特性下编译**，说明生产路径不需要一次性哈希整条路径——总是增量地构建。

### `shared_consts.rs`：常量按「谁改谁负责」分类

这个文件的常量分三类：

| 类别 | 例子 | 特点 |
|---|---|---|
| 持久化名字 | `FIELD_PRESENCE_FIELD_NAME`、`SPLIT_FIELDS_FILE_NAME`、`INGESTER_SHARDS_PREFIX` | 改动会破坏兼容 |
| 运行期默认值 | `SCROLL_BATCH_LEN = 1000`、`DEFAULT_SHARD_THROUGHPUT_LIMIT = 5 MiB` | 可调但影响性能 |
| 上下界 | `MINIMUM_DELETION_GRACE_PERIOD = 5 min`、`MAXIMUM = 48 h` | 用于夹取环境变量 |

`INGESTER_SHARDS_PREFIX` 的注释特别值得一看：**「primary shard 与 replica shard 的概念已不存在，但旧前缀为向后兼容而保留」**——这是「名字里的历史」被明确写下来的例子。改这个名字不会改行为，只会让旧集群的键对不上。

`DEFAULT_SHARD_THROUGHPUT_LIMIT` 的注释给了它的来源：**「大致是单核的索引吞吐，即 PIPELINE_THROUGHPUT / PIPELINE_FULL_CAPACITY」**——**默认值不是拍的，是从两个既存量算出来的**。这条让「5 MiB」这个数字有了可复查的依据。

<figure class="wiki-viz" data-viz="quickwit-f29-cpu-four-sources" data-kind="matrix-grid" data-title="CPU 数的四层来源与夹取"></figure>

### `split_deletion_grace_period`：环境变量 + 夹取 + 警告

```
static SPLIT_DELETION_GRACE_PERIOD_SECS_LOCK: LazyLock<Duration> = LazyLock::new(|| {
    let deletion_grace_period_secs: u64 = crate::get_from_env("QW_SPLIT_DELETION_GRACE_PERIOD_SECS",
        DEFAULT_DELETION_GRACE_PERIOD.as_secs(), false);
    let clamped = deletion_grace_period_secs.clamp(MINIMUM.as_secs(), MAXIMUM.as_secs());
    if clamped != deletion_grace_period_secs { warn!(...) }
    Duration::from_secs(clamped)
});
```

三层：**环境变量带默认值 → 夹到 `[5 分钟, 48 小时]` → 若被夹了就 warn 一次 → 转成 `Duration`**。

`LazyLock` 保证这段**只执行一次**：`warn!` 因此只打一条，而不是每次调用都打。`clamp` 同时处理「太小」与「太大」，而那条 `if` 只在真的被改过时才警告。

函数的 Javadoc 解释了为什么要有个「宽限期」：**「我们不能立刻删除 split，因为：进行中的查询可能已经选中了这个 split；scroll 查询也可能在这批 split 上有时间点。我们用宽限期来处理：先标记删除（于是不再被搜索选中），几分钟后再实际删除。」**

这段说明把「先标记、后删除」这条两步式流程的理由写得很完整。**而上下界的存在意味着：把宽限期配成 0 是不允许的**——最小 5 分钟，因为「进行中的查询」需要时间结束。


`SCROLL_BATCH_LEN` 这类「批量大小」常量与 `DEFAULT_SHARD_SCALE_UP_FACTOR` 这类「放大系数」常量放在同一个文件里，**是因为它们都属于「运维可见、但改了会牵动行为」的一类**。区分它们的只有注释：前者写「为了与 scroll 摊薄，我们多取一些文档」、后者写「指数级扩容与温和扩容之间的折中」。

把这两条注释写清楚，比把常量放进配置结构里更有价值——**因为它们是「默认值的理由」，而理由不能被配置化**。
## 怎么实现的

### CPU 数的四层顺序与一次夹取

`num_cpus_aux` 的取值顺序在 Javadoc 里写明：`QW_NUM_CPUS` → `KUBERNETES_LIMITS_CPU` → 操作系统 → 2。代码的顺序与文档一致，但**注意它先各自算出来、再按优先级取**：

```
let num_cpus_from_os_opt = available_parallelism()...;
let num_cpus_from_env_opt = get_num_cpus_from_env(QW_NUM_CPUS_ENV_KEY);
let num_cpus_from_k8s_limit = get_num_cpus_from_env(KUBERNETES_LIMITS_CPU);

if let Some(n) = num_cpus_from_env_opt { return n; }
if let Some(n) = num_cpus_from_k8s_limit { info!(...); return n; }
if let Some(n) = num_cpus_from_os_opt { info!(...); return n; }
warn!(...); 2
```

**操作系统那一层被提前算了**（即使前两层会命中），代价是一次多余的系统调用；收益是日志里能同时打出「k8s 限制值」与「系统值」，那句 `info!` 里就带着 `num_cpus_from_env_opt` 的占位。**这是一处为诊断信息而放弃惰性的取舍。**

### `parse_cpu_to_mcpu`：两种格式、一个单位

```
if let Some(val_str) = trimmed.strip_suffix('m') {
    val_str.parse::<usize>().map_err(|_| "invalid millicore value")
} else {
    let value = trimmed.parse::<f64>().map_err(|_| "invalid float value")?;
    Ok((value * 1000.0f64) as usize)
}
```

以 `m` 结尾的是**毫核**（`"500m"` → 500），否则是**核数**（`"2"` → 2000，`"0.5"` → 500）。这是 K8s 的 CPU 配额写法。

先 `trim()` 再判——于是 `" 500m "` 与 `"0.75 "` 都能过。空串与纯空白在 `is_empty()` 处就被拒（`trim` 之后判），于是它们是**明确的错误而不是零**。

`(value * 1000.0) as usize` 这一句**只做截断，不取整**：`"0.75"` 得 750、`"0.7501"` 得 750。而外层 `get_num_cpus_from_env` 用 `div_ceil(1000)` 把毫核**向上取整**成核数——于是 `"500m"` 得 1 核、`"2500m"` 得 3 核。

**「截断到毫核、再向上取整到核」这两步合起来的效果是：任何非零配额都至少得到 1 核。** 这条保证很重要——若直接用 `as usize` 把 `0.5` 折成 0 核，后续按核数分片的代码就会炸。

测试覆盖了五种情形：毫核、整数核、小数核、带空白、以及六种非法输入（`""`、`"   "`、`"abc"`、`"1a"`、`"m500"`、`"500m1"`）。**注意 `"m500"` 被拒是因为 `strip_suffix('m')` 不命中而 `parse::<f64>()` 失败**；`"500m1"` 同理。这两条断言明确了「`m` 只能出现在末尾」。

## 一次操作里数据怎么变

设要哈希路径 `["docs", "2024"]`。`append("docs")` 写入 `d o c s` 与 255；`append("2024")` 写入 `2 0 2 4` 与 255。字节流是 `docs␀2024␀`（此处 `␀` 代表 255）。`finish_leaf()` 返回这串的 FNV 摘要。

对比 `["doc", "s2024"]`：字节流是 `doc␀s2024␀`——**与前者不同**。于是两条路径分开了。**若没有分隔，两者都是 `docs2024`，哈希相同。**

再看 `finish_intermediate()`：它拿 `docs␀2024␀` 的摘要当种子，新建哈希器、写 255、取摘要。这个中间值**不等于**同一条路径的叶子值——于是「`docs/2024` 作为目录」与「`docs/2024` 作为叶子文件」在哈希上是两个东西。

再设要求 CPU 数、环境里 `QW_NUM_CPUS=2`、`KUBERNETES_LIMITS_CPU=1500m`、宿主 16 核。三层都算出来：env 得 `Some(2)`、k8s 得 `Some(2)`（1500 毫核 `div_ceil(1000)` = 2）、os 得 `Some(16)`。按顺序取第一个：返回 2。**日志里会打出「num cpus from k8s limit: 2, possibly overriding os value Some(2)」——而实际上没有被 k8s 覆盖，是 env 生效了**。这句日志的措辞（`possibly overriding os value`）承认了它只在 k8s 那一层被命中时打印，但因为 env 先命中，这句根本不会打——**实际打印的是 env 那一层，而 env 那一层没有任何日志**。

最后看宽限期：设 `QW_SPLIT_DELETION_GRACE_PERIOD_SECS=10`。默认 32 分钟，夹到 `[300, 172800]` 得 300，与输入不同，于是 `warn!` 打一条「clamped to 300 seconds, provided 10」。之后所有调用都拿这个缓存值。


第六个场景是「同一路径的两种收尾」：同一条 `docs␀2024␀` 字节流，`finish_leaf` 给一个值、`finish_intermediate` 给另一个值。**这两个值都合法、都稳定，但含义不同**——前者表示「这是一个文件」，后者表示「这是一个目录」。若某处把两者混用，会出现「目录与同名文件撞键」这种难以定位的问题。

第七个场景是「环境变量给了 0」：`QW_SPLIT_DELETION_GRACE_PERIOD_SECS=0` 被夹到 300 秒。**于是「关掉宽限期」这个意图无法通过环境变量实现**——最小 5 分钟是硬下界。这一点对运维很重要：想在测试里快速清理 split 只能改代码或改常量，不能只改配置。

第八个场景是「同一进程里两次问 CPU 数」：第一次触发 `LazyLock` 初始化、算出 2 并缓存；第二次直接返回 2。**若两次之间环境变量被改了，第二次仍然返回 2**——因为初始化只发生一次。

这条行为在容器里是优点（启动后配额不会变）、在本地开发时是缺点（改了配置必须重启进程）。**这也是 `LazyLock` 在这类「读一次配置」的场合被广泛使用的原因**：它把「一致性」与「不重复计算」用同一行代码解决。
## 关键取舍

- **用 255 当分隔符而不是 1。** 不会与 UTF-8 内容混淆；代价是失去字节序的字典序。
- **每段之后都写分隔（含最后一段）。** 前缀与叶子可区分；代价是多一字节。
- **中间节点再哈希一次。** 每层有独立标识；代价是每个中间值多一次哈希。
- **`Clone` 用摘要重造而非复制状态。** 满足 trait 且有确定起点；代价是克隆体与原件不等价。
- **CPU 数四层回退且 `LazyLock` 缓存。** 只算一次、优先级明确；代价是配置改动需要重启。
- **带上下界的夹取 + 一次警告。** 坏配置不会造成破坏；代价是「配了就给」这条预期不成立。
- **毫核截断后向上取整。** 任何非零配额至少 1 核；代价是 0.1 核与 1 核等价。

## 边界与常见误解

- **分隔符改动不向后兼容。** 哈希值会变，持久化的键对不上。
- **最后一段之后也写分隔。** 不是「段之间」，而是「每段之后」。
- **`Clone` 出的哈希器与原件不等价。** 它只保证同一前缀下各分支从同一摘要起步。
- **宽限期有上下界，配 0 会被夹到 5 分钟。** 不是「配了就给」。
- **`LazyLock` 让配置只读一次。** 改环境变量需重启才生效。
- **`num_cpus` 的环境变量层不打日志。** 只有 k8s 与操作系统层会打。
- **毫核截断、核数向上取整。** 任何非零配额至少 1 核。

- **同一条路径的叶子值与中间值不同。** 混用会造成「目录与同名文件撞键」。
- **宽限期无法通过环境变量关掉。** 配 0 会被夹到 5 分钟。
- **`LazyLock` 让 CPU 数在进程内只读一次。** 改了环境变量必须重启。
- **FnvHasher 的克隆不是状态复制。** 它用摘要当新种子，只在「同一前缀起点」意义上等价。
- **`"m500"` 与 `"500m1"` 都是非法输入。** 毫核格式要求 `m` 只出现在末尾。
- **非零毫核配额最少给 1 核。** 截断后向上取整，`"1m"` 与 `"999m"` 都得 1 核。
- **`hash_path` 只在测试构建里存在。** 生产路径总是增量地逐段构建。
## 源码落点

- [分隔符的三条注释](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/path_hasher.rs#L17-L27)：`&[255]`、与 Tantivy 用 1 的对照、以及「改这个不向后兼容」。
- [薄包装与克隆](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/path_hasher.rs#L29-L45)：`#[derive(Default)]`、`with_key(self.hasher.finish())` 的重造写法。
- [追加与两种收尾](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/path_hasher.rs#L47-L66)：`write(payload)` 后写分隔、`finish_leaf` 直接取值、`finish_intermediate` 再哈希一次分隔。
- [只给测试用的整路径哈希](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/path_hasher.rs#L37-L45)：`#[cfg(any(test, feature = "testsuite"))]` 与逐段 `append`。
- [持久化名字与历史前缀](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/shared_consts.rs#L21-L56)：`FIELD_PRESENCE_FIELD_NAME`、`INGESTER_SHARDS_PREFIX` 的「概念已不存在但前缀保留」。
- [夹取的环境变量宽限期](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/shared_consts.rs#L26-L52)：`MINIMUM` 5 分钟、`MAXIMUM` 48 小时、`clamp` 与那条只在改动时打的 `warn!`。
- [吞吐默认值的来源](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/shared_consts.rs#L62-L70)：`DEFAULT_SHARD_THROUGHPUT_LIMIT = 5 MiB` 与「单核索引吞吐 = PIPELINE_THROUGHPUT / PIPELINE_FULL_CAPACITY」的注释。
- [四层回退与提前计算](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/cpus.rs#L22-L50)：`LazyLock` 缓存、三层各自算出来再按序取、以及两处 `info!` 与最后的 `warn!` + 2。
- [毫核解析](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/cpus.rs#L52-L70)：`strip_suffix('m')` 的两支、`trim` 与空串拒绝、`(value * 1000.0) as usize` 的截断。
- [向上取整到核](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/cpus.rs#L72-L88)：`mcpus.div_ceil(1000)` 与解析失败时的 `warn!`。
- [五种情形的测试](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/cpus.rs#L90-L124)：毫核、整数核、小数核、带空白、以及六种非法输入（含 `"m500"` 与 `"500m1"`）。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/` 下的 `path_hasher.rs`、`shared_consts.rs`、`cpus.rs`，本页所有符号的出处。
- [Kubernetes 的 CPU 资源单位](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)：本页只用它确认「`500m` 表示 500 毫核、`0.5` 表示半核」这条配额写法。

## 与主核 / AI 的关系

这是「把容易出错的拼接与探测各加一道明确的边界」的一个具体做法：哈希前的分段边界用一个不会自然出现的字节钉住、中间节点与叶子各给一个不同的值、配置读取用夹取挡住破坏性取值、CPU 数用四层回退给出确定结果。需要记住的三条边界是——分隔符改动不向后兼容、`Clone` 出的哈希器与原件不等价、以及宽限期配 0 会被夹到 5 分钟。把第二条当成「可以随便复制」，会在树遍历里得到「同一前缀的两条分支哈希不同」这种难以解释的不一致。
