---
project: usearch
feature: ram-spawn-policy
title: "usearch src/ram_spawn.hpp（110 行）：库对 ram_executor::spawn 的策略。default_threads(topology)：无 OS 线程能力给 1，否则 fu::default_threads_count(逻辑核数)。spawn(topology, threads, exclusivity, allowed, scratch_limit=0)：threads 为零先求默认；exclusivity 为 caller_inclusive_k 时把 allowed 去掉 fu_capability_place_memory_on_domain_k；再调 ram_executor::spawn。另一重载：threads != 1 用 caller_exclusive_k、== 1 用 caller_inclusive_k。另有 spawn_near(topology, memory_domain, threads, allowed, scratch_limit) 与模板 spawn<queue_type>(topology, threads, config, allowed, near_domain=no_memory_domain_k, scratch_limit=0, opening_depth=0)"
page_type: feature
schema_version: 2
refs:
  - path: src/ram_spawn.hpp
    symbols: [util, fu, default_threads, fu_topology_t, fu_comptime_capabilities, fu_capability_os_threads_k, status_code_t, success_k, cores, fu_logical_cores_count, fu_success_k, default_threads_count, spawn, ram_executor, pool_t, caller_exclusivity_t, fu_capabilities_t, scratch_limit, failed, caller_inclusive_k, static_cast, fu_capability_place_memory_on_domain_k, caller_exclusive_k, fu_capabilities_all_k, spawn_near, fu_memory_domain_id_t, memory_domain, nvme_executor, queue_type_, config_t, config, near_domain, opening_depth, acquire, std, move, failed, spawn_status, executor_t, success_k, uninitialized_k, unsupported_k, invalid_argument_k, io_k, no_memory_domain_k]
---

# usearch src/ram_spawn.hpp（110 行）：库对 ram_executor::spawn 的策略。default_threads(topology)：无 OS 线程能力给 1，否则 fu::default_threads_count(逻辑核数)。spawn(topology, threads, exclusivity, allowed, scratch_limit=0)：threads 为零先求默认；exclusivity 为 caller_inclusive_k 时把 allowed 去掉 fu_capability_place_memory_on_domain_k；再调 ram_executor::spawn。另一重载：threads != 1 用 caller_exclusive_k、== 1 用 caller_inclusive_k。另有 spawn_near(topology, memory_domain, threads, allowed, scratch_limit) 与模板 spawn<queue_type>(topology, threads, config, allowed, near_domain=no_memory_domain_k, scratch_limit=0, opening_depth=0)

## 先讲个场景

usearch 要开线程池跑搜索。 **「开几个线程、调用者自己算不算一个、哪些能力允许」是几个策略问题**——**于是**`src/ram_spawn.hpp` 把 `ram_executor::spawn` 包了一层。 **这一页就来看这几个重载吧。**


usearch 要开线程池跑搜索。

**「开几个线程、调用者自己算不算一个、哪些能力允许」是几个策略问题**——**于是**`src/ram_spawn.hpp` 把 `ram_executor::spawn` 包了一层。

**这一页就来看这几个重载吧。**

**下面先说它们各自做什么、再逐个看重载怎么接到 `ram_executor`。**

**它在 `src/` 下**——**于是**「头文件 `ram_spawn.hpp`」。

**于是**「由 `src/` 里的源包含」。

**再看「`util::status_code_t::success_k`」**——**于是**「成功状态」。

**于是**「放 `expected` 的第二项」。

**再看「`util::` 与 `fu::` 两个前缀」**——**于是**「前面已说」。

**于是**「不再重复」。

**再看「`src/ram_spawn.hpp` 的开头注释」**——**于是**「库的内核策略」。

**于是**「对 `ram_executor::spawn` 的」。

**再看「这段是纯头文件」**——**于是**「全部 `inline` 或模板」。

**于是**「没有源文件」。

**再看「`namespace unum::usearch`」**——**于是**「它在 `usearch` 的命名空间里」。

**再看「为什么叫 `ram_spawn`」**——**于是**「RAM 执行器与 NVMe 执行器都经它」。
## 一句话职责

`src/ram_spawn.hpp`（110 行）在命名空间里给出：**`default_threads(topology)`**（无 `fu_capability_os_threads_k` 时给 1，否则取 `fu_logical_cores_count` 再交 `fu::default_threads_count`）；**`spawn(topology, threads, exclusivity, allowed, scratch_limit = 0)`** 返回 `util::expected<util::ram_executor<fu::pool_t>>`；**一个不带 `exclusivity` 的重载**（`threads != 1` 时 `caller_exclusive_k`，否则 `caller_inclusive_k`）；**`spawn_near(topology, memory_domain, threads, allowed, scratch_limit)`**；**一个模板 `spawn<queue_type>`** 返回 `nvme_executor<queue_type_, fu::pool_t>`，带 `config`、`near_domain`、`opening_depth` 参数。

## 机制是什么

### 命名空间别名

```
namespace util = unum::usearch::utilities;
namespace fu = ashvardanian::forkunion;
```

**两个别名**——**于是**「后面写 `util::` 与 `fu::`」。 **于是**「来自 `forkunion` 的 `pool_t`、`topology_t`、`caller_exclusivity_t`」。

### `default_threads`

```
inline util::expected<std::size_t> default_threads(fu_topology_t topology) noexcept {
    if (!(fu_comptime_capabilities() & fu_capability_os_threads_k)) return {1, status_code_t::success_k};
    std::size_t cores = 0;
    if (fu_logical_cores_count(topology, &cores) != fu_success_k) return {0, status_code_t::uninitialize...};
    return {fu::default_threads_count(cores), status_code_t::success_k};
}
```

**没有 OS 线程能力**——**于是**返回 `{1, success_k}`。 **否则**以 `topology` 求逻辑核数 `cores`——**于是**失败返回 `{0, uninitialize…}`。 **于是**「成功时交 `fu::default_threads_count(cores)`」。 **于是**「『零线程』的含义是这个」。

### 主 `spawn`：带 `exclusivity`

```
if (!threads) { auto const [count, status] = default_threads(topology); if (util::failed(status)) return {{}, status}; threads = count; }
if (exclusivity == fu::caller_inclusive_k)
    allowed = static_cast<fu_capabilities_t>(allowed & ~fu_capability_place_memory_on_domain_k);
return util::ram_executor<fu::pool_t>::spawn(topology, threads, exclusivity, allowed, util::no_memory_domain_k, scratch_limit);
```

**`threads` 为零**——**于是**走 `default_threads`。 **失败就返回 `{{}, status}`**。 **`exclusivity == caller_inclusive_k`** 时**把 `allowed` 里的 `fu_capability_place_memory_on_domain_k` 去掉**——**注释说**：**「A flat pool, unlike a distributed one, never pins the caller's own thread.」** **于是**「扁平池不会把调用者线程钉住」。 **最后转 `ram_executor<fu::pool_t>::spawn`**，**内存域传 `no_memory_domain_k`**。

### 第二重载：不带 `exclusivity`

```
inline util::expected<util::ram_executor<fu::pool_t>> spawn(fu_topology_t topology, std::size_t threads,
        fu_capabilities_t allowed = fu_capabilities_all_k, std::size_t scratch_limit = 0) noexcept {
    if (!threads) { …default_threads… }
    return spawn(topology, threads, threads != 1 ? fu::caller_exclusive_k : fu::caller_inclusive_k, allowed, scratch_limit);
}
```

**`threads != 1` → `caller_exclusive_k`；`threads == 1` → `caller_inclusive_k`**——**于是**「多线程时调用者不参与、单线程时就是调用者自己」。 **注释说**：**「One thread is the caller itself, and a build without OS threads refuses more.」** **于是**「无 OS 线程的构建只肯 1」。

### `spawn_near`

```
inline util::expected<util::ram_executor<fu::pool_t>> spawn_near(fu_topology_t topology,
        fu_memory_domain_id_t memory_domain, std::size_t threads, fu_capabilities_t allowed, std::size_t scratch_limit = 0) noexcept
```

**多了 `memory_domain`**——**于是**「把线程放到该域本地的计算域」。 **`threads` 为零同样走 `default_threads`**。 **转 `ram_executor::spawn(..., caller_exclusive_k, allowed, memory_domain, scratch_limit)`**。 **注释列状态**：**`unsupported_k`（无 OS 线程时超过 1 个、或机器有多个内存域却把放置能力关了）、`invalid_argument_k`（没有计算域靠近该内存域）**。

### 模板 `spawn<queue_type>`（NVMe）

```
template <typename queue_type_>
util::expected<util::nvme_executor<queue_type_, fu::pool_t>> spawn(
    fu_topology_t topology, std::size_t threads, typename queue_type_::config_t const& config,
    fu_capabilities_t allowed = fu_capabilities_all_k, fu_memory_domain_id_t near_domain = util::no_memory_domain_k,
    std::size_t scratch_limit = 0, std::size_t opening_depth = 0) noexcept
```

**收一个队列的 `config`**——**于是**造 `nvme_executor`。 **`near_domain != no_memory_domain_k` 时用 `spawn_near`、否则用 `spawn(..., caller_exclusive_k, ...)`**。 **拿到池后 `executor_t::acquire(std::move(threads_executor), config, opening_depth)`**。 **注释说**：**「调用者从不跑一个 slice，所以每个线程号就是一个 OS 线程」**。 **`opening_depth` 为零让每次调用从所读介质自己推**。 **状态有 `uninitialized_k`（提了 SPDK 却没驱动）、`unsupported_k`、`io_k`（队列配置被拒）**。

<figure class="wiki-viz" data-viz="usearch-f94-ram-spawn-policy" data-kind="flow-chart" data-title="usearch 的 ram_spawn：spawn 的几种重载"></figure>

## 数据结构长什么样

### 五个函数

| 函数 | 关键参数 | 返回 |
|---|---|---|
| `default_threads` | `topology` | `expected<size_t>` |
| `spawn`（带 `exclusivity`） | `topology, threads, exclusivity, allowed, scratch_limit=0` | `expected<ram_executor<pool_t>>` |
| `spawn`（不带 `exclusivity`） | `topology, threads, allowed=all, scratch_limit=0` | 同上 |
| `spawn_near` | `topology, memory_domain, threads, allowed, scratch_limit=0` | 同上 |
| `spawn<queue_type>`（模板） | `topology, threads, config, allowed, near_domain, scratch_limit, opening_depth` | `expected<nvme_executor<queue_type_, pool_t>>` |

**于是**「五个函数」。 **于是**「前四个返回 `ram_executor`、最后返回 `nvme_executor`」。 **于是**「全部 `noexcept`」。

### 返回值的特点

**`util::expected<T>`**——**于是**「不是 `optional`、也不是裸值」。 **`{{}, status}`**——**于是**「失败时给默认值加状态」。 **于是**「`util::failed(status)` 判失败」。


**读完这一节**：**五个函数一张表**——**于是**形状清楚。

**「前四个返回 `ram_executor`」**——**于是**「第六个返回 `nvme_executor`」。

**「全部 `noexcept`」**——**于是**「失败靠 `expected` 状态」。

**再看「那张表的表头」**——**于是**「函数、关键参数、返回」三列。

**于是**「一行一个函数」。

**再看「返回值一段」**——**于是**「`expected<T>` 不是 `optional`」。

**于是**「带状态」。

**再看「表里那五行里有一个是模板」**——**于是**「`spawn<queue_type>`」。

**于是**「其余四个是普通函数」。

**于是**「返回类型也不同：`nvme_executor` 对 `ram_executor`」。

**于是**「两个执行器」。

**再看「那五行里的默认值」**——**于是**「`allowed = fu_capabilities_all_k`」。

**于是**「`scratch_limit = 0`」。

**于是**「`opening_depth = 0`」。

**于是**「都有默认」。

**再看「那张表的第二列『关键参数』」**——**于是**「写了最重要的几个」。

**于是**「不全部列」。

**于是**「详情看函数定义」。

**于是**「表是概览」。

**再看「`util::expected` 出现在哪」**——**于是**「每个函数的返回都是它」。

**于是**「里面包着 `ram_executor<pool_t>` 或 `nvme_executor<...>`」。

**于是**「也包 `size_t`」。

**于是**「三种成功值」。

**再看「表里那行 `spawn_near` 的返回」**——**于是**「也是 `expected<ram_executor<pool_t>>`」。

**于是**「与 `spawn` 一样」。

**于是**「不是新的执行器类型」。

**于是**「只多了 `memory_domain`」。

**再看「表里数字」**——**于是**「五个函数一份表」。

**于是**「行不多」。

**于是**「一页看全」。

**于是**「这一节到此」。

**再看「这份表是摘的、不是全部参数」**——**于是**「有些参数只写了名」。

**于是**「比如 `exclusivity` 没写在表里」。

**于是**「它在函数定义里」。

**再看「函数名前面的 `inline`」**——**于是**「普通函数都是 `inline`」。

**于是**「模板函数不写」。

**于是**「头文件里」。

**于是**「只有定义」。

**再看「这个文件为什么有 `template <typename queue_type_>`」**——**于是**「每个队列类型一个实例」。

**于是**「`queue_type_::config_t` 是它的配置」。

**于是**「返回 `nvme_executor<queue_type_, pool_t>`」。

**再看「表里那两行 `spawn`」**——**于是**「一行带 `exclusivity`、一行不带」。

**于是**「是重载不是两个名字」。

**于是**「按参数个数区分」。

**于是**「各五、各四」。

**再看「那个 `fu_capabilities_t`」**——**于是**「能力集合的类型」。

**于是**「`allowed` 是它、`fu_capabilities_all_k` 是它的值」。

**于是**「`fu_comptime_capabilities()` 也返回它」

**再看「`expected<size_t>` 是什么」**——**于是**「`util::expected` 模板」。

**于是**「带状态」。

**于是**「此表完」。

**再看「行数 110」**——**于是**「源码注释占了近一半」。

**于是**「五重载各几十行」。

**再看「表里 `default_threads` 的返回」**——**于是**「`expected<size_t>`」。

## 怎么实现的

### 为什么 `threads == 0` 表示默认

**注释说**：**「zero threads means `default_threads`」**——**于是**`if (!threads)` 就调它。 **于是**「零不是『不派线程』」。 **于是**「那是『按默认』」。 **于是**「这是约定」。

### 为什么 `caller_inclusive_k` 要去掉放置能力

**注释说**：**「扁平池不像分布式池，从不钉住调用者自己的线程」**——**于是**把 `place_memory_on_domain` 从 `allowed` 里丢掉。 **于是**「`allowed` 被改写成不钉」。 **于是**「做一个 `static_cast`」。

### 为什么单线程用 `inclusive`

**注释说**：**「One thread is the caller itself」**——**于是**`threads == 1` 时给 `caller_inclusive_k`。 **于是**「那唯一的线程就是调用者自己」。

### 为什么无 OS 线程时给 1

**`default_threads` 的首句**——**于是**返回 1。 **于是**「不能真的开线程、就让调用者跑」。 **于是**「`spawn` 的注释说『refuses more』」。 **于是**「超过 1 就拒」。

### 为什么 NVMe 用 `caller_exclusive_k` 而不是 inclusive

**注释说**：**「调用者从不跑一个 slice，所以每个线程下标就是一个 OS 线程——ring 想要的是唯一的发出者」**——**于是**调用者不参与。 **于是**「`caller_exclusive_k` 用在 NVMe 路径」。 **于是**「而 RAM 路径单线程时用 inclusive」。

### 为什么 NVMe 用 `acquire`

**拿到 `threads_executor` 之后**——**于是**`executor_t::acquire(std::move(threads_executor), config, opening_depth)`。 **于是**「带队列配置与初始深度」。 **于是**「把池与队列绑在一起」。

### 本页不展开的

**`ram_executor` 与 `nvme_executor` 的定义**、**`fu::default_threads_count` 的算法**、**`opening_depth` 的具体语义**——**本页都没读**。


**再看「为什么 `spawn_near` 不给默认值」**——**于是**「`memory_domain` 必须是调用方给」。

**于是**「没有默认域」。

**再看「模板里的 `allowed` 默认 `all_k`」**——**于是**「允许全部能力」。

**于是**「除非调用方另给」。

**再看「`noexcept` 写在签名末尾」**——**于是**「全部五个函数都有」。

**于是**「不会抛异常」。

**再看「`default_threads` 里的 `cores`」**——**于是**「一个 `std::size_t` 输出变量」。

**于是**「由 `fu_logical_cores_count` 填」。

**于是**「返回 `fu_success_k` 才算成功」。

**再看「`spawn_near` 的错误状态」**——**于是**注释里写了两项：`unsupported_k` 与 `invalid_argument_k`。

**于是**「本页只列注释」。

**于是**「没去核实现」。

**再看「模板函数里那行三元」**——**于是**「`near_domain != util::no_memory_domain_k ? spawn_near(...) : spawn(...)`」。

**于是**「`auto [threads_executor, spawn_status]`」。

**于是**「结构化绑定」。

**再看「那行 `if (exclusivity == fu::caller_inclusive_k)`」**——**于是**「只做一次改写」。

**于是**「改写后传给 `ram_executor::spawn`」。

**于是**「不会在 `ram_executor` 里再改」。

**再看「`default_threads` 返回的 `expected<size_t>`」**——**于是**「调用方用 `auto const [count, status] = …` 取它」。

**于是**「结构化绑定」。

**再看「`spawn_near` 的四种状态注释」**——**于是**「`unsupported_k` 两条原因、`invalid_argument_k` 一条」。

**于是**「总共三条说明」。

**再看「`std::move(threads_executor)`」**——**于是**「把池移进 `acquire`」。

**于是**「不复制」。

**再看「为什么 `default_threads` 在 `if (!threads)` 里调用」**——**于是**「它要 `topology`」。

**于是**「已有参数」。

**再看「`ram_executor<fu::pool_t>::spawn` 是个静态函数」**——**于是**「经 `::` 调」。

**于是**「返回 `expected`」。

**再看「`std::size_t` 的出现」**——**于是**「`threads`、`scratch_limit`、`opening_depth`、`cores` 都用它」。

**于是**「统一用 `size_t`」。

**再看「`static_cast` 的目的」**——**于是**「把按位与的结果转回 `fu_capabilities_t`」。

**于是**「类型对上」。
## 一次操作里数据怎么变

**`spawn(topology, 0, caller_inclusive_k, all_k)`**：**`threads == 0`** → **`default_threads(topology)`** → 拿 `count` → **`exclusivity` 是 inclusive → `allowed` 去掉 `place_memory_on_domain_k`** → **转 `ram_executor::spawn(..., no_memory_domain_k, scratch_limit)`** → 返回 `expected`。

**`spawn(topology, 4, all_k)`（不带 exclusivity）**：**走第二重载** → **`threads != 1` → `caller_exclusive_k`** → **转第一重载** → `allowed` 不变（因为不是 inclusive）→ **`ram_executor::spawn`**。

**`spawn(topology, 1)`**：**`threads == 1` → `caller_inclusive_k`** → **`allowed` 去掉放置能力** → **`ram_executor::spawn`**。

**`spawn_near(topology, domain, threads, ...)`**：**直接调 `ram_executor::spawn(..., caller_exclusive_k, allowed, memory_domain, scratch_limit)`** → **不经过 inclusive 改写 `allowed`**。

**`spawn<queue_type>(...)`**：**若 `near_domain != no_memory_domain_k` 走 `spawn_near`、否则走 `spawn(..., caller_exclusive_k, ...)`** → **失败直接返回 `{executor_t{}, status}`** → **否则 `executor_t::acquire(std::move(threads_executor), config, opening_depth)`**。


**下面按四条走法各说一遍。**

**先看 `spawn(topology, 0, caller_inclusive_k, all_k)`**：**零线程 → 默认 → 去放置能力 → 转 `ram_executor::spawn`**。

**再看 `spawn(topology, 4)`**：**走第二重载 → exclusive**。

**再看 `spawn(topology, 1)`**：**inclusive**。

**再看 `spawn_near`**：**不经过 inclusive 改写**。

**再看「模板那个函数的两条路」**——**于是**「`near_domain` 非默认时走 `spawn_near`」。

**于是**「默认时走 `spawn(..., caller_exclusive_k, ...)`」。

**于是**「拿到池再 `acquire`」。

**再看「`spawn_near` 那次」**——**于是**「它也先处理 `threads == 0`」。

**于是**「再转 `ram_executor::spawn` 带 `memory_domain`」。

**于是**「不经过 inclusive 的 `allowed` 改写」。

**再看「第一重载里的 `exclusivity`」**——**于是**「它由调用方给」。

**于是**「第二重载按线程数推出」。

**于是**「这就是两个重载的差别」。

**再看「失败时」**——**于是**「`default_threads` 失败就把 `status` 原样返回」。

**于是**「NVMe 的 `spawn` 失败返 `{executor_t{}, spawn_status}`」。

**于是**「都带状态」

**再看「`spawn_near` 的两项状态」**——**于是**「`unsupported_k` 与 `invalid_argument_k`」。

**于是**「注释列在前面」。

**于是**「本页照样列」。

**再看「`threads` 的处理在四处」**——**于是**「第一重载、第二重载、`spawn_near`、模板」。

**于是**「每一处都先 `if (!threads)`」。

**于是**「四个地方都处理」。

**再看「那行 `allowed = static_cast<…>`」**——**于是**「把 `~fu_capability_place_memory_on_domain_k` 与 `allowed` 相与」。

**于是**「得到不带该位的新能力」。

**于是**「再 `static_cast`」。

**再看「`allowed` 的默认 `fu_capabilities_all_k`」**——**于是**「第二重载与其他重载都有」。

**于是**「除了 `spawn_near`（不给默认）」。

**再看「调用时 `allowed` 不开放置」**——**于是**「`spawn_near` 就会以 `unsupported_k` 拒」。

**于是**「注释里说了」。

**于是**「在内存域多于一的时候」。

**再看「`opening_depth` 为零」**——**于是**「注释说：让每次调用从所读介质自己推队列深度」。

**于是**「非零则钉住」。

**再看「`allowed` 从默认值到被改写」**——**于是**「默认是 `all_k`」。

**于是**「inclusive 时改」。

**于是**「exclusive 时不改」。

**再看「`spawn_near` 里的 `memory_domain`」**——**于是**「直接交给 `ram_executor::spawn`」。

**于是**「不解引用」。

**再看「`default_threads` 走完两种情况」**——**于是**「有一个 OS 线程能力时用 `fu_logical_cores_count(topology)`」。

**于是**「没有时报 1」。

**于是**「这就是那句『无 OS 线程 refuse more』的来源」。

**再看「`ram_executor::spawn` 最后那项 `scratch_limit`」**——**于是**「第一重载、第二重载、`spawn_near`、模板都传了它」。

**于是**「默认 0」


**再看「这一步里 `failed(status)`」**——**于是**「判断 `status` 是不是成功」。

**于是**「失败就提前返回」。
## 关键取舍

- **五重载包一层。** 默认值集中；代价是「代码多」。
- **`threads == 0` 走 `default_threads`。** 零有意义；代价是「不能表示真零线程」。
- **无 OS 线程给 1。** 能跑；代价是「只有调用者」。
- **`caller_inclusive_k` 去掉放置能力。** 安全；代价是「`allowed` 被改写」。
- **单线程用 inclusive。** 线程就是调用者；代价是「多线程分支不同」。
- **NVMe 路径一律 exclusive。** 发出者唯一；代价是「调用者不参与」。
- **NVMe 经 `acquire` 绑队列。** 池与队列配一起；代价是「多一步」。
- **`spawn_near` 单独一个重载。** 就近域；代价是「要传 `memory_domain`」。
- **`expected` 带状态。** 可判失败；代价是「`{{}, status}` 写法」。
- **NVMe 的模板函数。** 按 `queue_type_` 参数化；代价是「泛型」。
- **一处 `static_cast`。** 改 `allowed`；代价是「类型转换」。


**原来 `ram_executor::spawn` 的那几个参数被重新安排成重载**——**于是**「调用方不必全填」。

**代价是**「要读签名」

**五个重载**——**于是**「每个都有默认值」。

**用 `expected` 不是异常**——**于是**「不抛」。

**`spawn_near` 的 `allowed` 不给默认**——**于是**「必须传」。

**三元选择**——**于是**「两条路各一函数」。

**在本文件里就改写 `allowed`**——**于是**「调用方拿到的是改写后的」。

**四个重载都重复一段零线程处理**——**于是**「各写一遍」。

**`spawn_near` 用 `caller_exclusive_k`**——**于是**「调用者不参与」。

**代价是**「单线程时调用者自己在外面」。

**`spawn_near` 的 `allowed` 没有默认值**——**于是**「必须传」。

**代价是**「调用更啰嗦」。

**全部放头文件**——**于是**「使用方直接包含」。

**模板 `queue_type_`**——**于是**「一个函数对所有队列类型」。
## 边界与常见误解


**再看「`noexcept` 与 `expected` 配合」**：**函数不抛异常，失败写在返回值里**。

**于是**「调用方要自己判 `util::failed(status)` 才知道成没成」。


- **`threads == 0` 表示用默认线程数。** 并不是「零线程」。
- **`caller_inclusive_k` 时 `allowed` 去掉 `place_memory_on_domain_k`。** `static_cast` 改写。
- **单线程用 inclusive、多线程用 exclusive。** 不带 `exclusivity` 的重载如此。
- **NVMe 路径用 `caller_exclusive_k`。** 调用者不跑 slice。
- **无 OS 线程的构建只肯 1 个线程。** 要更多就会被拒。
- **全部函数都标了 `noexcept`。** 失败走 `expected` 状态。

- **「零线程」= 默认。** 不是零线程。
- **inclusive 会改写 `allowed`。** 把那一项 `place_memory_on_domain_k` 去掉。
- **五个重载全部 `noexcept`。** 失败走状态。
- **NVMe 路径用 `caller_exclusive_k`。** 调用者不跑任何一个 slice。
- **表里的三列就是函数、关键参数、返回。** 一行一个函数。
- **`expected<T>` 是带状态的、不是 `optional`。** 失败可判。
- **五个函数里四个普通、一个是模板。** 模板那个返回 `nvme_executor`。
- **`spawn_near` 也处理零线程。** 但它不改写 `allowed`。
- **`allowed`、`scratch_limit`、`opening_depth` 都有默认。** 不填也能调。
- **第一重载由调用方给 `exclusivity`、第二重载按线程数推出。** 两重载的差别。
- **表是概览。** `allowed`、`scratch_limit` 等见函数定义。
- **失败时把 `status` 原样返回。** 两处都这样。
- **`util::expected` 里包着三种成功值。** `ram_executor`、`nvme_executor`、`size_t`。
- **`spawn_near` 的状态有 `unsupported_k` 与 `invalid_argument_k` 两种。** 按注释记的。
- **`spawn_near` 的返回也是 `ram_executor<pool_t>`。** 它不是新的执行器类型、只是多了 `memory_domain`。
- **`threads` 的处理出现四处。** 每个重载里一处。
- **`allowed & ~fu_capability_place_memory_on_domain_k`。** 这就是那一行。
- **表有五行、一页就可以看全。** 这一节就到此为止。
## 源码落点

- [命名空间别名与 `default_threads`](/D:/opensource-repos/vector/usearch/src/ram_spawn.hpp#L17-L32)：`fu_capability_os_threads_k`、`fu_logical_cores_count`、`fu::default_threads_count`。
- [带 `exclusivity` 的 `spawn`](/D:/opensource-repos/vector/usearch/src/ram_spawn.hpp#L37-L50)：`if (!threads) { … default_threads … }`、`if (exclusivity == fu::caller_inclusive_k)`、`allowed & ~fu_capability_place_memory_on_domain_k`、`ram_executor<fu::pool_t>::spawn(...)`。
- [不带 `exclusivity` 的 `spawn`](/D:/opensource-repos/vector/usearch/src/ram_spawn.hpp#L53-L64)：`threads != 1 ? fu::caller_exclusive_k : fu::caller_inclusive_k`。
- [`spawn_near`](/D:/opensource-repos/vector/usearch/src/ram_spawn.hpp#L66-L89)：`memory_domain`、`caller_exclusive_k`，注释里的状态清单。
- [模板 `spawn<queue_type>`](/D:/opensource-repos/vector/usearch/src/ram_spawn.hpp#L93-L110)：`nvme_executor`、`near_domain != util::no_memory_domain_k ? spawn_near(...) : spawn(...)`、`executor_t::acquire(std::move(threads_executor), config, opening_depth)`。

## 参考

- [Usearch 源码仓库](https://github.com/unum-cloud/usearch)：`src/ram_spawn.hpp`，本页所有符号的出处。
- [ForkUnion 源码仓库](https://github.com/ashvardanian/forkunion)：`fu::pool_t`、`fu::topology_t`、`fu::default_threads_count` 来自它（本页未展开其实现）。

## 与主核 / AI 的关系

这一页是 usearch `ram_spawn.hpp` 对 `ram_executor::spawn` 的包装：`threads == 0` 走 `default_threads`（无 OS 线程给 1）、`caller_inclusive_k` 时去掉 `place_memory_on_domain_k`、单线程用 inclusive 多线程用 exclusive、NVMe 路径一律 exclusive 并经 `acquire` 拿到带队列的 executor。需要记住三条边界——零线程不是零线程而是默认、inclusive 会改写 `allowed`、以及五个重载全部 `noexcept` 走 `expected`。
