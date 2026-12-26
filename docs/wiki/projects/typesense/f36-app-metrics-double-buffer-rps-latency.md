---
project: typesense
feature: app-metrics-double-buffer-rps-latency
title: "应用指标用两组双缓冲把「上一窗」与「这一窗」分开：四张稀疏哈希表 + 一把可共享的读写锁，读侧永远看已经冻结的那一窗"
page_type: feature
schema_version: 2
refs:
  - path: include/app_metrics.h
    symbols: [AppMetrics, mutex, counts, durations, current_counts, current_durations, access_log_path, access_log, SEARCH_LABEL, DOC_WRITE_LABEL, IMPORT_LABEL, DOC_DELETE_LABEL, METRICS_REFRESH_INTERVAL_MS, get_instance, increment_count, increment_duration, increment_write_metrics, window_reset, get, write_access_log, flush_access_log, shared_mutex, sparse_hash_map]
  - path: src/app_metrics.cpp
    symbols: [increment_write_metrics, get, window_reset, write_access_log, flush_access_log, is_doc_import_route, is_doc_write_route, is_doc_del_route, shared_lock, unique_lock, total_counts]
---

# 应用指标用两组双缓冲把「上一窗」与「这一窗」分开：四张稀疏哈希表 + 一把可共享的读写锁，读侧永远看已经冻结的那一窗

## 先讲个场景

一个服务要报「每秒处理多少请求」与「平均耗时多少」。这两条都要按窗口统计：每十秒统计一次，读完之后开始新的窗口。

麻烦在于**写入**与**读出**这两个动作可能同时发生。若读写共用一张表，「正在统计这一窗」时读出来的是半截数字——而且「清空重来」这一步会让读侧看到空表。

`AppMetrics` 的做法是**双缓冲**：一张表给「当前正在写」，另一张给「上一窗已冻结、供读」。读侧看后一张，写侧改前一张，两者在窗口切换时才交换指针。


第二层麻烦在**「每十秒要切一次窗口」**。切窗口若靠清空表，读侧就会在这一瞬间看到一张空表；若靠加锁挡住读侧，切窗口的耗时就会摊到请求上。**双缓冲让「切」变成三次指针赋值。**

第三层麻烦在**输出结构**。下游的 JSON 解析器希望字段恒存在——于是「这一窗没有任何搜索请求」时也要有 `search_rps`（值为零）。
## 一句话职责

`AppMetrics` 持四个 `sparse_hash_map` 指针（计数与时长的各两代）加一把 `mutable std::shared_mutex`。写入走 `unique_lock` 改 `current_*`；读取走 `shared_lock` 只读已冻结的 `counts`/`durations`；`window_reset()` 把四个指针两两交换并分配新表。读出的数字分两类：**计数 ÷ 窗口秒数 = 每秒速率**，**时长 ÷ 计数 = 平均耗时**。

## 机制是什么

### 双缓冲的两代各有名字

头文件里注释把这件事说得很直接：

```
// stores last complete window
spp::sparse_hash_map<std::string, uint64_t>* counts;
spp::sparse_hash_map<std::string, uint64_t>* durations;

// stores the current window
spp::sparse_hash_map<std::string, uint64_t>* current_counts;
spp::sparse_hash_map<std::string, uint64_t>* current_durations;
```

**四个指针、两组（计数与时长）、每代一份。** 「上一窗」是读侧可见的、已经冻结的；「这一窗」是写侧在动的。

`window_reset` 就是那条交换：

```
delete counts;
counts = current_counts;
current_counts = new spp::sparse_hash_map<std::string, uint64_t>();
```

**三步：删掉上一代、把当前代升为上一代、新建一张空表当新的当前代。** 计数与时长各做一遍。

<figure class="wiki-viz" data-viz="typesense-f36-app-metrics-double-buffer" data-kind="layer-graph" data-title="两个双缓冲一次切换"></figure>

### 一把读写锁让多个读者并发

`mutable std::shared_mutex mutex` 这一行决定了三条路径的锁形态：

| 路径 | 取锁 | 为什么 |
|---|---|---|
| `increment_count` / `increment_duration` | `std::unique_lock` | 要改表 |
| `get` | `std::shared_lock` | 只读、可共享 |
| `window_reset` | `std::unique_lock` | 交换指针 |

**`get` 用共享锁意味着多个读者可以同时进**——这与「一个读者独占」相比，在指标被反复采集时会明显不同。而 `mutable` 说明 `mutex` 在一个 `const` 方法（`get` 是 `const`）里也要能被锁——**这条是 C++ 里「逻辑只读但需要同步」的标准写法**。


把这两层放在一起看，这个类只做一件事：**把「请求发生」变成「每十秒一组数字」**——写侧累加、每到窗口就换表、读侧把数字除成速率与平均值。四个字段、一把锁、一个切换方法，够了。

还有一处值得注意：读取侧算的是**平均耗时**（总时长 ÷ 次数），而不是中位数或分位数。**这条让「一两个慢请求」被平均掉**——数据只能反映均值。
## 数据结构长什么样

### 四个标签描述四个动作域

```
static inline const std::string SEARCH_LABEL = "search";
static inline const std::string DOC_WRITE_LABEL = "write";
static inline const std::string IMPORT_LABEL = "import";
static inline const std::string DOC_DELETE_LABEL = "delete";
```

**四类动作各有标签**：搜索、文档写入、导入、删除。这些标签**既是 `counts` 表的键，也是输出 JSON 的字段名前缀**（`SEARCH_LABEL + "_" + rps_key`）。

而 `METRICS_REFRESH_INTERVAL_MS = 10 * 1000` 是窗口长度——**十秒**，它出现在读取侧做除数：`kv.second / (METRICS_REFRESH_INTERVAL_MS / 1000)`，即「次数 ÷ 10」。

**注意那个 `/ 1000`**：窗口常量以毫秒计，转成秒再除。若忘了这一步，算出的速率会差一千倍——而 `static const uint64_t` 的类型是整数，`10 * 1000` 是精确的、`/ 1000` 也是整数除法得 10。

### `get_instance` 与两个 `= delete`

```
static AppMetrics & get_instance() {
    static AppMetrics instance;
    return instance;
}
AppMetrics(AppMetrics const&) = delete;
void operator=(AppMetrics const&) = delete;
```

**函数内静态变量是 Meyers 单例**——首次调用时构造、线程安全、进程内唯一。**拷贝构造与拷贝赋值被显式删除**，于是「指标对象到处复制一份」这条路被堵死。

构造函数里做了两件事：分配四张空表、**按配置决定是否打开访问日志文件**：

```
if(Config::get_instance().get_enable_access_logging() && !access_log_path.empty()) {
    access_log.open(access_log_path, std::ofstream::out | std::ofstream::app);
}
```

**`app` 是追加模式**，于是重启不会覆盖旧日志。而那条 `!access_log_path.empty()` 火花的判断让「没配路径」时不开文件。

<figure class="wiki-viz" data-viz="typesense-f36-metric-output-shape" data-kind="matrix-grid" data-title="输出 JSON 的三种形态"></figure>


### 为什么用稀疏哈希表而不是数组

四个表都是 `spp::sparse_hash_map<std::string, uint64_t>`——**键是字符串、值是 64 位计数**。标签名与自定义的「其它」路由标签都在同一张表里，于是不需要为每个动作开一个固定字段。

**选择稀疏哈希表而不是 `std::unordered_map` 的理由大概是内存**：稀疏实现不存空桶，于是「只有四五个键」的表不会为成千上万个桶分配内存。指标表的键数很少（四个标签加少量其它），这条稀疏性正好。

而 `get` 侧遍历整张表——**若键数恒定在个位数，遍历成本可忽略**。代价是每读一次都要做一次全表遍历，而「只读四个已知键」本可以更快；但那样会漏掉「其它」标签。

`access_log` 是 `std::ofstream`，与四个哈希表并列但**不共用任何锁**。它是唯一的另一份共享状态——而它的写入路径（`write_access_log`）不做同步。

这条「两份共享状态、一份有锁一份没锁」的形态说明：**访问日志被假定只由一个线程写**（大概是请求处理线程），而计数表被多个线程读写。

`increment_count` 与 `increment_duration` 是定义在头文件里的两个内联方法——**它们只有两行：取锁、累加**。放在头文件里是为了让调用方能内联。

析构函数里那四个 `delete` 与构造函数里四次 `new` 一一对应——**这是手写指针的所有权约定**，也是「用裸指针而不是智能指针」的代价。
## 怎么实现的

### 写入按路由分派：三个 `if` 各自一对调用

`increment_write_metrics(route_hash, duration)` 是一条 `if / else if / else if`：

```
if(is_doc_import_route(route_hash)) {
    AppMetrics::get_instance().increment_duration(AppMetrics::IMPORT_LABEL, duration);
    AppMetrics::get_instance().increment_count(AppMetrics::IMPORT_LABEL, 1);
}
else if(is_doc_write_route(route_hash)) { ... DOC_WRITE_LABEL ... }
else if(is_doc_del_route(route_hash)) { ... DOC_DELETE_LABEL ... }
```

**每一条分支都做两件事**：把时长加进 `durations`、把计数加一。**而且每次都用 `get_instance()` 重新取单例**——单例取的是同一个引用，所以这三次取本身无害，只是写法上没把它提成一个局部变量。

而 `is_doc_*_route(route_hash)` 三个判定各看一个**路由哈希**——于是「这条请求属于哪类动作」由路由决定，而不是由调用方传一个枚举。**这条让埋点因为只传一个哈希值，不会因为传错标签而记错桶。**

### 读取侧的两段循环

`get(rps_key, latency_key, result)` 的第一段遍历 `counts`：

```
for(const auto& kv: *counts) {
    if(kv.first == SEARCH_LABEL) result[SEARCH_RPS_KEY] = double(kv.second) / (METRICS_REFRESH_INTERVAL_MS / 1000);
    ...
    else { result[rps_key][kv.first] = ...; total_counts += kv.second; }
}
```

**四个已知标签各写进一个带前缀的字段，其它标签一律写进 `result[rps_key]` 这个子对象里**。而 `total_counts` 只加「其它」那部分——**于是 `total_` 字段统计的是「除四个已知动作之外」的总量**。这条容易误读成「全部请求总数」。

第二段遍历 `durations`、用 `counts->find(kv.first)` 找对应计数、**只有计数非零时才做除法**：

```
if(counter_it != counts->end() && counter_it->second != 0) {
    ... result[SEARCH_LATENCY_KEY] = double(kv.second) / counter_it->second; ...
}
```

**这条「计数为零则跳过」是防除零**。注意它检查的是「计数表里有没有这一项且非零」——于是若某个标签只在 `durations` 里出现、没有对应的计数，平均耗时就不会被算出来。

### 最后一圈补零

遍历完两张表之后还有一圈：

```
std::vector<std::string> keys_to_check = { SEARCH_RPS_KEY, IMPORT_RPS_KEY, ... };
for(auto& key: keys_to_check) {
    if(!result.contains(key)) result[key] = 0;
}
```

**八个键（四个速率 + 四个平均耗时）若在遍历里没有被填过，就补成 0。** 这条让「这一窗没有任何搜索请求时」也产出 `search_rps: 0` 而不是缺字段——**于是下游的 JSON 解析不必处理「字段可能不存在」**。


`window_reset` 里那个 `std::unique_lock lock(mutex)` 与 `increment_count` 用的是同一种锁——**于是「切窗口」与「累加」互斥**。这条互斥保证了「不会有写入落在已经升为上一窗的那张表里」。

`write_access_log` 与 `flush_access_log` 都先判 `!access_log_path.empty()`——**这两条判断重复了构造函数里那次**。于是「没配路径」时，构造函数不开文件、写入与刷新的路径也不碰它；三处一致。
## 一次操作里数据怎么变

设一个窗口开始时，`counts` 是上一窗的旧表、`current_counts` 是新分配的空表。

这十秒内若干次搜索请求：每次 `increment_write_metrics(hash, duration)` → 若哈希属于搜索路由则走哪个分支——**注意搜索不在三个 `is_doc_*` 里**，于是搜索的计数是由别处直接调 `increment_count(SEARCH_LABEL, 1)` 记的。`increment_count` 取唯一锁，把 `current_counts["search"]` 加一。

同时某处来读：`get(...)` 取共享锁，**读的是 `counts`（上一窗）**。于是它报出的数字是在这个窗口**开始之前**的那十秒——**有一个窗口的滞后**。

十秒到、`window_reset()`：删掉旧 `counts`、`counts = current_counts`（刚才写入的那张成为新的「上一窗」）、新建一张空表。**下一轮的 `get` 就能读到刚才那十秒的数据**。

再看访问日志：一次请求到达、调 `write_access_log(epoch_millis, remote_ip, path)`。若 `access_log_path` 非空，就往 `access_log` 流里写 `epoch_millis`、制表符、`remote_ip`、制表符、`path`、换行。**这里没有取锁**——它只动 `access_log` 这个 `ofstream`，与四个哈希表无关。


第六个场景是「导入了一万条文档」：每条都过 `increment_write_metrics` 一次，于是 `current_durations["import"]` 累加一万次时长、`current_counts["import"]` 加一一万次。**每一次都取一次 `unique_lock`**——这条是写入路径的主要开销。

代价换来的是计数器永远一致。若要更快，可以按线程分片或批量累加，但那样读侧看到的就不是精确值了。**这里选了精确。**

第七个场景是「`get` 被两个采集线程同时调」：两者都取 `shared_lock`，**可以同时进**。它们遍历的都是同一张已冻结的表——于是同一时刻读到的数字必然一致。

**这条「同时读到一致的数字」正是双缓冲换来的**：若读写共用一张表，两个读者之间可能夹着一次写入，于是各自看到不同的中间状态。

第八个场景是「一次也没写过就切窗口」：`window_reset` 把空表升为上一窗、再建一张空表；之后 `get` 遍历两张空表、最后一圈把八个键补零——**于是输出是八个零字段**。

这条「空窗也产出完整结构」是补零那圈的用处。**否则下游会拿到一个只剩 `rps_key` 与 `latency_key` 两个空对象的 JSON。**
## 关键取舍

- **双缓冲而不是读写同表。** 读侧永远看到完整窗口；代价是数据滞后一个窗口。
- **读写锁（shared_mutex）。** 多个读者可并发；代价是写路径取的是独占锁。
- **`get_instance()` 是函数内静态单例且禁拷贝。** 全局唯一；代价是取用时每处都要写长名。
- **写入按路由哈希分派。** 埋点只传哈希、不会传错桶；代价是三个 `is_doc_*` 判定在每次写入时都要跑。
- **读取只认四个已知标签，其余进子对象。** 输出结构固定；代价是 `total_` 字段只统计「其它」部分。
- **计数为零时不算平均耗时。** 防除零；代价是那条标签在该窗不产出平均耗时。
- **最后补零八个键。** 下游不必判字段存在；代价是 `0` 与「本窗没有数据」不可区分。
- **访问日志不加锁。** 路径简单；代价是若多处并发写同一个 `ofstream` 就不可靠。


八条取舍的共同背景是**这是一条被反复采集的热路径**：每条请求调一次计数、每十秒被读一次。于是「读时算」比「写时算」更省——除法只在读取侧做一次。
## 边界与常见误解

- **读侧数据滞后一个窗口。** `get` 永远读上一窗的 `counts`。
- **`total_` 字段只统计四个已知标签之外的部分。** 不是全部请求总数。
- **计数为零时那条平均耗时不会产出。** 防除零的跳过。
- **八个键最后一律补零。** 字段恒存在，但「0」与「没数据」不区分。
- **`app` 模式是追加。** 重启不覆盖访问日志。
- **访问日志的写入不取锁。** 与哈希表的同步没关系。
- **`METRICS_REFRESH_INTERVAL_MS` 是毫秒、除数是秒。** 那个 `/ 1000` 不能省。

- **写入路径每次累加都取一次独占锁。** 这是主要开销；换来计数精确。
- **稀疏哈希让「键很少」的表不浪费内存。** 代价是读侧要遍历全表。
- **两个读者可以同时进 `get`。** 它们读的是同一张已冻结的表。
- **`window_reset` 与 `increment_*` 共用同一种独占锁。** 于是不会有写入落进已升为上一窗的表。
- **空窗也产出完整的零字段。** 补零那一圈让字段恒存在。
- **读取侧只有均值，没有分位数。** 算的是「总时长 ÷ 次数」。
- **访问日志被假定只由一个线程写。** 它的写入路径不做同步。
- **四张表是手写 `new`/`delete` 管理的。** 构造函数与析构函数要一一对应。
## 源码落点

- [四个指针与两代命名](/D:/opensource-repos/search/typesense/include/app_metrics.h#L17-L30)：`counts`/`durations`（last complete window）与 `current_counts`/`current_durations`（current window）、`mutable shared_mutex`。
- [构造与析构的四张表](/D:/opensource-repos/search/typesense/include/app_metrics.h#L32-L50)：构造里四次 `new`、`Config::get_instance().get_access_log_path()`、`app` 模式的 `open`、析构里四次 `delete`。
- [四个标签与十秒窗口](/D:/opensource-repos/search/typesense/include/app_metrics.h#L53-L60)：`SEARCH_LABEL` 等四个字符串、`METRICS_REFRESH_INTERVAL_MS = 10 * 1000` 与函数内静态单例。
- [两个写入方法](/D:/opensource-repos/search/typesense/include/app_metrics.h#L64-L73)：`increment_count` / `increment_duration` 各取 `std::unique_lock` 改 `current_*`。
- [按路由分派的三分支](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L4-L19)：`is_doc_import_route` / `is_doc_write_route` / `is_doc_del_route` 与每个分支的一对调用。
- [读取的共享锁与两段遍历](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L21-L60)：`std::shared_lock`、四个已知标签的分支、`else` 里累加 `total_counts`、`double(kv.second) / (METRICS_REFRESH_INTERVAL_MS / 1000)`。
- [平均耗时与防除零](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L62-L86)：`counts->find(kv.first)`、`counter_it->second != 0` 的判断、四个已知标签各算一次。
- [最后补零八个键](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L88-L98)：`keys_to_check` 的八项与 `if(!result.contains(key)) result[key] = 0;`。
- [窗口切换的三步](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L101-L112)：`window_reset` 的两次 `delete` + 两次指针交换 + 两次 `new`。
- [三列一行的访问日志](/D:/opensource-repos/search/typesense/src/app_metrics.cpp#L114-L120)：`write_access_log` 的制表符分隔与 `flush_access_log` 的 `std::flush`。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/app_metrics.h` 与 `src/app_metrics.cpp`，本页所有符号的出处。
- [C++ 的 `std::shared_mutex`](https://en.cppreference.com/w/cpp/thread/shared_mutex)：本页只用它确认「多个读者可同时持共享锁、写者取独占锁」这条语义。

## 与主核 / AI 的关系

这是「把读与写分到两张表上，用一次指针交换让读侧永远看到完整窗口」的做法：四个指针、一把读写锁、读取侧滞后一窗。需要记住的三条边界是——`total_` 只统计「其它」动作、零计数导致该标签不出平均耗时、以及最后那圈补零让「没数据」与「零」不可区分。把第一条当作全部总量，会得到一个比真实值小得多的数字。
