---
project: typesense
feature: system-metrics-proc-rounds
title: "系统指标的来源与取整：磁盘走 statvfs、内存走 jemalloc 计数器、CPU 靠两次 /proc/stat 相减"
page_type: feature
schema_version: 2
refs:
  - path: include/system_metrics.h
    symbols: [NUM_CPU_STATES, NUM_NETWORK_STATS, cpu_data_t, CPUStates, cpu_stat_t, SystemMetrics, NON_PROC_MEM_UPDATE_INTERVAL_SECONDS, non_proc_mem_last_access, non_proc_mem_bytes, get_total_time, get_active_time, _get_idle_time, compute_cpu_stats, format_dp, read_cpu_data, get_cpu_stats, used_memory_ratio, linux_get_network_data]
  - path: src/system_metrics.cpp
    symbols: [SystemMetrics, non_proc_mem_last_access, non_proc_mem_bytes, get, used_memory_ratio, linux_get_mem_available_bytes, get_memory_active_bytes, get_memory_used_bytes, get_memory_total_bytes, get_memory_non_proc_bytes, linux_get_network_data]
---

# 系统指标的来源与取整：磁盘走 statvfs、内存走 jemalloc 计数器、CPU 靠两次 /proc/stat 相减

## 先讲个场景

`/metrics.json` 要给出磁盘、内存、CPU、网络四类读数。这些东西没有统一来源：磁盘要知道挂载点的总块数与可用块数；内存既要知道进程用了多少，也要知道整机用了多少，而「整机已用」在不读 `/proc` 的情况下拿不到；CPU 的百分比必须先有两份采样才能算差。

Typesense 的做法是各找一个权威来源，再用一层薄封装把单位与类型统一成字符串。这一页把四个来源、两次采样与几处容易被读错的取整规则讲清楚。

一旦来源不同，口径也就不同：磁盘问的是「本文件系统还剩多少给普通用户」，内存问的是「分配器认为自己活跃占多少」而不是常驻，CPU 问的是「这 100 毫秒里忙的比例」。同一份 JSON 里的数字不能互相替代。

更麻烦的是这些读数会被直接用于决策：`collection.cpp` 里有一处 `return SystemMetrics::used_memory_ratio() > max_memory_ratio;`——内存比例的算法直接决定了是否拒绝写入。

## 一句话职责

`SystemMetrics::get(data_dir_path, result)` 往一个 `nlohmann::json` 里写四类字段：磁盘两个、进程内存六个加一个碎片率、整机内存两个、CPU 每核一个百分比、网络两个收发字节。头文件里的 `SystemMetrics` 负责 CPU 采样与百分比计算，`source/system_metrics.cpp` 负责其余来源与整个 JSON 的拼装。`used_memory_ratio()` 单独给上层做「内存是否超限」判断。

## 机制是什么

### 磁盘直接问 statvfs，只取两个数

`get` 开头调一次 `statvfs(data_dir_path.c_str(), &st)`，然后算两个值：`st.f_blocks * st.f_frsize` 是总字节，`(st.f_blocks - st.f_bavail) * st.f_frsize` 是已用字节。注意用的是 `f_bavail` 而不是 `f_bfree`——前者是「非特权用户可用块数」，后者含保留块。于是「已用」口径里把文件系统保留的那部分也算进去了。

`statvfs` 的返回值**没有被检查**。挂载点不存在或不可读时，`st` 是全零的 `{}` 初始化结构，两个字段都变成 0，JSON 里就出现 `system_disk_total_bytes = "0"`。这是一个静默降级：调用方看不出「路径有问题」与「磁盘真空」的区别。

### 进程内存来自 jemalloc 的六项计数器

内存部分先做两步准备：`impl_mallctl("thread.tcache.flush", nullptr, nullptr, nullptr, 0)` 冲掉线程缓存，再 `impl_mallctl("epoch", &epoch, &sz, &epoch, sz)` 推进一次 epoch——jemalloc 的统计是按 epoch 缓存的，不推进就拿到旧值。

随后读六项：`stats.active`、`stats.allocated`、`stats.resident`、`stats.metadata`、`stats.mapped`、`stats.retained`。变量都在构造时初始化为 1，`sz` 是 `sizeof(size_t)`。

> 源码在这段里把 `typesense_memory_resident_bytes` 的取值写成了 `std::to_string(active)` 而不是 `resident`。也就是说这一个字段报的是 active，不是常驻内存。这是本页要明确点出的一处口径问题：读这六个字段时不能按名字一一对应。

碎片率的算法是 `1.0f - (allocated / active)`，注释说明「与 Redis 的算法非常相似」并给了源码链接。它衡量「活跃分配里有多少还没被实际分发出去」，名字叫 fragmentation ratio 但并不是「碎片率」的常见定义。

<figure class="wiki-viz" data-viz="typesense-f32-metrics-sources" data-kind="layer-graph" data-title="四类指标各自的来源：statvfs、jemalloc 计数器、/proc/stat 两样本、/proc/net/dev"></figure>

### CPU 百分比靠两次采样相减

`get_cpu_stats` 的动作是：读一次 `/proc/stat` 得到 `cpu_data_prev`，`sleep_for(100ms)`，再读一次得到 `cpu_data_now`，交给 `compute_cpu_stats`。头文件里 `read_cpu_data` 只收以 `cpu` 开头的行；标签长度超过三字符（`cpu`）就裁掉前缀，否则视为总计行并把名字写成 `tot`。

每核一行的格式是标签后跟 10 个数字。`NUM_CPU_STATES = 10`，对应 `CPUStates` 的枚举顺序：用户、nice、系统、空闲、iowait、硬中断、软中断、steal、guest、guest_nice。解析用 `istringstream` 逐个 `>>` 进 `size_t` 数组。

百分比计算先分别累加两个「总时间」与「活跃时间」：`get_total_time` 累加前八项（**不含** guest 与 guest_nice），`get_active_time` 是 `total - idle`，而 `_get_idle_time` 把 iowait 也算作空闲。

<figure class="wiki-viz" data-viz="typesense-f32-metrics-cpu-rounds" data-kind="flow-chart" data-title="从两次快照到百分比：累加、相减、除零防护与两位小数"></figure>

## 数据结构长什么样

### 两个结构一个枚举

| 对象 | 内容 | 本页关注的边界 |
|---|---|---|
| `cpu_data_t` | `cpu` 标签 + `times[10]` | 只存原始计数，不存派生值。 |
| `cpu_stat_t` | `active`、`idle` 两个字符串 | 已是格式化后的两位小数文本。 |
| `CPUStates` | 10 个枚举值 | 顺序即 `/proc/stat` 字段顺序。 |

`cpu_stat_t` 里放的是**字符串**而不是浮点数：`format_dp` 用 `stringstream` 设 `fixed` 与 `precision(2)` 后输出，于是 JSON 里的百分比天然是两位小数的文本。这让读数在下游解析前不会因浮点表示而抖动，代价是丢掉原始精度。

`get_cpu_stats` 返回的向量长度等于第一次快照的行数。两次快照的行数若不相等（例如热插拔 CPU），`compute_cpu_stats` 只遍历 `cpu_data_prev.size()` 次，**越界风险落在 `cpu_data_now[i]` 上**——源码没有做长度一致性检查。

### JSON 里所有数值都是字符串

`result["system_disk_total_bytes"]` 之类字段全部用 `std::to_string` 塞进 `nlohmann::json`，包括本来可以写成数字的字节数。于是 `/metrics.json` 的每个指标都是**字符串形式的整数**，只有 CPU 百分比是从 `format_dp` 出来的字符串形式浮点。

这条选择影响下游解析：直接把 JSON 当数字读会得到类型错误，必须显式转字符串再转数。它也避免了大整数在 JSON 数字表示上的精度问题——`uint64_t` 的字节数若写成 JSON number，在某些解析器里会因双精度而丢低位。

| 类别 | 字段前缀 | 值的形态 |
|---|---|---|
| 磁盘 | `system_disk_` | 字符串整数（字节） |
| 进程内存 | `typesense_memory_` | 字符串整数，碎片率为字符串两位小数 |
| 整机内存 | `system_memory_` | 字符串整数（字节） |
| CPU | `system_cpu` + 核号 + `_active_percentage` | 字符串两位小数 |
| 网络 | `system_network_` | 字符串整数（字节） |

第五类只在 Linux 分支下出现；在 macOS 上 `get` 跳过整个 `#if __linux__` 段，于是 CPU 与网络字段完全缺席。缺失与取值为零在 JSON 里可区分（键不存在 vs 键值为 `"0"`），但调用方需要自己判断。`cpu_stat_t` 里放的是**字符串**而不是浮点数：`format_dp` 用 `stringstream` 设 `fixed` 与 `precision(2)` 后输出，于是 JSON 里的百分比天然是两位小数的文本。这让读数在下游解析前不会因浮点表示而抖动，代价是丢掉原始精度。

### 一个静态变量的时间窗口

`non_proc_mem_bytes` 与 `non_proc_mem_last_access` 是类静态成员，前者缓存「进程之外的已用内存」，后者的注释写明「只在需要时更新，因为很贵」。`get_memory_non_proc_bytes` 每次调用都对比当前时间与上次访问时间：差值超过 `NON_PROC_MEM_UPDATE_INTERVAL_SECONDS = 60` 才重算，否则直接返回缓存值；无论是否重算，最后都会把访问时间更新为「现在」。

注意重算条件用的是 `>` 而不是 `>=`，且时间戳是秒级截断。于是「60 秒内不再重算」这条语义在实现上意味着「第 61 秒才会重算」。

## 怎么实现的

### 整机内存两侧各有算法

`get_memory_total_bytes` 在 Linux 上读 `sysinfo(&sys_info)` 的 `totalram`；在 macOS 上用 `sysconf(_SC_PHYS_PAGES)` 乘 `sysconf(_SC_PAGE_SIZE)`，两个分支各自一条路径。

`get_memory_used_bytes` 在 Linux 上是「总量减可用」：总量走上面的 `sysinfo`，可用走 `linux_get_mem_available_bytes`——它逐 token 扫 `/proc/meminfo`，遇到 `MemAvailable:` 就读下一个 token 作 kB、乘 1024 返回；读不到数或扫完都没有该行则返回 0。macOS 上则用 `host_statistics64` 取 `active_count + wire_count` 乘页大小。

`used_memory_ratio` 是上层用到的判据：`(get_memory_active_bytes() + get_memory_non_proc_bytes()) / get_memory_total_bytes()`。它把 jemalloc 的活跃分配与「进程外已用」相加，再除以整机总量——也就是说这个比值描述的是「整机内存压力」，而不是「本进程占多少」。

### 网络只认两个网卡名，读到第一个就停

`linux_get_network_data` 逐行读 `/proc/net/dev`，先 `trim`，再判断行首是否是 `ens5` 或 `eth0`。命中就用流提取跳过标签，然后读 16 个数字（`NUM_NETWORK_STATS = 16`），第 0 个是收字节、第 8 个是发字节，读完后 `break`。

两个硬编码的接口名加「首命中即停」的组合，让「机器上既有 `eth0` 又有 `ens5`」时只报其中一个；若两个名字都不在（例如网卡叫 `enp3s0`），两个字段都是 0。源码在这行上方留了注释「this probably needs to be handled better」，说明这是已知的粗糙处。

<figure class="wiki-viz" data-viz="typesense-f32-metrics-fastpath" data-kind="matrix-grid" data-title="读数的三种退化：路径无效、网卡名不匹配、meminfo 缺行"></figure>

## 一次操作里数据怎么变

请求 `/metrics.json`：`get` 先 statvfs 拿磁盘两项，再 flush 线程缓存、推进 epoch、读六项 jemalloc 计数，写入 JSON 并把碎片率算成两位小数文本。然后写整机内存两项——`get_memory_total_bytes` 走一次 `sysinfo`，`get_memory_used_bytes` 再走一次 `sysinfo` 减一次 `/proc/meminfo` 扫描。接着在 Linux 分支里取 CPU：读一次 `/proc/stat`、睡 100 毫秒、再读一次、逐核算差与百分比，写成 `system_cpu_active_percentage`（第 0 核不加序号）与 `system_cpuN_active_percentage`。最后读 `/proc/net/dev`，命中 `ens5` 或 `eth0` 时写收发字节。

换算到具体数值：设两次快照的总时间差为 400 个单位、活跃时间差为 40，则 active 百分比是 10.00、idle 是 90.00；若两次快照的总时间完全相同（间隔太短没采到变化），`now_total == prev_total` 成立，active 直接给 0，idle 给 100.00——这是唯一的除零防护，副作用是「真的没变化」与「间隔太短」被报成同一种结果。

再看 60 秒窗口：第一次 `used_memory_ratio` 调用时静态变量为零、访问时间为零，差值极大，于是重算一次；同一分钟内再调用两次，都返回缓存值。第 61 秒时差值超过 60，才重新读一次整机内存与 jemalloc active。

第三个场景是「读不到」：若机器上没有 `ens5` 也没有 `eth0`，网络两个字段都写成 `"0"`；若 `/proc/meminfo` 里没有 `MemAvailable:` 行，`linux_get_mem_available_bytes` 返回 0，于是 `get_memory_used_bytes` 得到「总量减零」也就是整机总量，`used_memory_ratio` 立刻逼近 1.0——这会让上层的内存超限判断直接为真。同一份缺失在不同函数里的后果不同：磁盘字段只是显示 0，内存字段却能改变准入结果。

第四个场景对比两次调用：连续请求两次 `/metrics.json`，磁盘与进程内存两项每次都重读（statvfs 与 mallctl 都很便宜），整机内存的真实读取每 60 秒一次，其余时刻 `get_memory_non_proc_bytes` 只返回缓存。CPU 每次都重新采两个样本、每次都阻塞 100 毫秒。于是这个接口的实际延迟主要由 CPU 采样决定，而不是由磁盘或内存读取决定。

第五个场景是字段命名：`cpu_stat_t` 的字符串直接以 `system_cpu..._active_percentage` 落盘，第 0 项写 `system_cpu_active_percentage`（无核号），其余写 `system_cpu1_`、`system_cpu2_`……于是「总览」与「逐核」在 JSON 里共享一个前缀族，靠有没有数字区分。第一项的数据本身也是 `cpu` 总计行的结果——`read_cpu_data` 把名字裁成空串或 `tot`，而 `compute_cpu_stats` 返回的向量里第 0 项对应的正是这一行。

## 关键取舍

- **各指标各找权威来源，不做统一抽象。** 磁盘、内存、CPU、网络各自直接读各自的接口；代价是四处各自处理单位、边界与退化，且平台分支散落各处。
- **CPU 百分比用 100 毫秒两样本。** 拿到的是短窗口内的瞬时占用率；代价是这个调用本身阻塞 100 毫秒，且窗口太短时容易得到「无变化」的零值。
- **进程外内存缓存 60 秒。** 避免每次请求都读一遍整机内存；代价是 `used_memory_ratio` 在窗口内用的是旧值，可能滞后。
- **片段率沿用 Redis 的算式。** 复用成熟口径；代价是「1 - allocated/active」在不同规模下的可解释性不同，读它的人容易按名字误解。

## 边界与常见误解

- **`typesense_memory_resident_bytes` 报的是 active。** 源码把 `resident` 变量读了却没用，字段值取自 `active`；把这个字段当常驻内存会高估或低估，取决于分配器状态。
- **`statvfs` 失败不报错。** 路径无效时结构全零，磁盘字段报 0；「0 字节」不能被当作真正的磁盘状况。
- **网络只统计 `ens5` 或 `eth0` 之一。** 其他接口名一律为 0，且命中即 `break`，多网卡不会累加。
- **CPU 的 total 不含 guest 两项，idle 含 iowait。** 这两条口径决定了百分比的分母与分子；按 `/proc/stat` 的完整字段自行解释会得到不同数字。
- **两次快照长度不一致时不做检查。** 遍历次数取自第一次快照，第二次快照短于它时会越界读。
- **macOS 上 CPU 与网络字段直接缺席。** `get` 的这两段在 `#if __linux__` 里，非 Linux 构建的 `/metrics.json` 只有磁盘与内存；把「键不存在」当成「读数为零」会误判。
- **`MemAvailable` 缺失会让内存比例逼近 1。** `get_memory_used_bytes` 变成「总量减零」，`used_memory_ratio` 随之失真，进而影响 `collection.cpp` 里那条写入准入判断。
- **碎片率不是「碎片占比」。** 它是 `1 - allocated/active`，衡量「活跃区里有多少还没被实际分配出去」；把它读成「内存碎片率」并按常见阈值判断会得出相反结论。
- **CPU 第 0 项是总计行，不是 0 号核。** 字段名不带核号的那一项对应 `/proc/stat` 的 `cpu` 汇总行；把它当单核读数会高估单核占用。

## 源码落点

- [字段、枚举与容器](/D:/opensource-repos/search/typesense/include/system_metrics.h#L10-L40)：`NUM_CPU_STATES`、`cpu_data_t`、`CPUStates` 十个值、`cpu_stat_t` 与两个静态成员。
- [累加口径与百分比](/D:/opensource-repos/search/typesense/include/system_metrics.h#L42-L92)：`get_total_time` 前八项、`_get_idle_time` 含 iowait、除零防护与 `format_dp`。
- [采样与解析](/D:/opensource-repos/search/typesense/include/system_metrics.h#L102-L165)：`read_cpu_data` 的行过滤与标签裁剪、`get_cpu_stats` 的两次读加 100 毫秒、`get`/`used_memory_ratio` 声明。
- [磁盘与进程内存六项](/D:/opensource-repos/search/typesense/src/system_metrics.cpp#L29-L85)：statvfs 两项、tcache flush 与 epoch 推进、六项 mallctl 与碎片率。
- [整机内存与 60 秒窗口](/D:/opensource-repos/search/typesense/src/system_metrics.cpp#L95-L175)：`meminfo` 逐 token 扫、`sysinfo` 总量、`used = total - available`、非进程内存的缓存条件。
- [网络读取](/D:/opensource-repos/search/typesense/src/system_metrics.cpp#L177-L223)：两个硬编码接口名、16 个字段里的第 0 与第 8、命中即停。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`include/system_metrics.h` 与 `src/system_metrics.cpp`，本页符号出处。
- [jemalloc 的 stats.active 语义](http://jemalloc.net/jemalloc.3.html#stats.active)：源码注释直接引用该页；本页只用它确认「active 是已分配页数乘页大小」这一前提。

## 与主核 / AI 的关系

这些读数决定了「内存是否超限、磁盘是否写满」这类自动判断，而它们各自的来源与口径并不一致：磁盘用非特权可用块、内存用分配器的 active 而非 RSS、CPU 用 100 毫秒窗口、网络只认两个网卡名。把 `/metrics.json` 里的字段当成同质指标去设阈值，会在路径无效、网卡改名、窗口过短这几处得出错误结论。
