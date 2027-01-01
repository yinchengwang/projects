---
project: postgres
feature: network-types
page_type: feature
schema_version: 2
refs:
  - path: src/backend/utils/adt/network.c
    symbols: [network_in, network_out, inet_out]
  - path: src/backend/utils/adt/mac.c
    symbols: [macaddr_in, macaddr_out]
---

# 网络类型

<figure class="wiki-viz" data-viz="postgres-l08-network-types" data-kind="flow-chart" data-title="网络类型"></figure>

## 一句话职责


网络类型把 IP 地址与网段、MAC 地址解析成紧凑的定长二进制值，并在输出时按其族、掩码长度或固定格式还原文本。

讲网络类型：inet/cidr 共用的 inet 结构（family、bits、ipaddr，varlena 按族裁剪）、network_in/out 与 is_cidr 的校验与输出差异、前缀掩码的比较/包含/重叠与 inet_merge、macaddr 的解析与输出。

## 先讲个场景

存一个 IP 地址、一个网段（`192.168.1.0/24`）或一个 MAC 地址，PostgreSQL 提供专门的类型：`inet`（IPv4 或 IPv6 地址，可以带前缀长度）、`cidr`（IPv4/IPv6 网段，要求掩码右侧的位全是 0）、`macaddr`（6 字节链路层地址）与 `macaddr8`（8 字节 EUI-64）。它们的价值在于能把地址当作**结构化值**来比较、做子网包含/重叠判断并建索引，而不是当成普通字符串。

`inet` 与 `cidr` 共用同一个 `inet` 结构：`family`（IPv4/IPv6）、`bits`（前缀长度，即掩码有多少位）、`ipaddr`（最多 16 字节的地址本体），整体作为一个 `varlena` 存储（实际长度按地址族裁剪：IPv4 只存 4 字节地址），另有一个 `inet` 头里的 `vl_len_`。两者的区别只在**校验**与**输出**：`network_in(src, is_cidr, ...)` 是共享的输入函数，对 `cidr` 额外检查「掩码右侧的位是否全为 0」（否则 `invalid cidr value`）；`inet_out` 与 `cidr_out` 都调用共享的 `network_out(inet, is_cidr)`，仅 `cidr` 在输出缺少 `/` 时补写 `/<bits>` 后缀，而 `inet` 只在 `bits` 不是该族的默认值（IPv4 的 32、IPv6 的 128）时才带后缀。

`macaddr` 是另一套：六个字节的地址，没有「族/掩码」的概念；输入接受多种常见写法（冒号、连字符、点分、无分隔的十二位十六进制），输出固定成小写冒号分隔。

## 数据结构长什么样



### `inet` 结构

`inet`（`inet.h`）是一个 struct，开头是 `varlena` 头（`vl_len_`），之后是 `inet_family`（一个 enum/字节：`PGSQL_AF_INET` 或 `PGSQL_AF_INET6`）、`inet_bits`（`uint8`，前缀长度）、然后是一个按最大长度（`IP_MAX_IO_ADDRESS_SIZE = 16`）定义的地址字节数组（实际只存该族长度的地址）。结构体本身总是按「最大可能」大小定义，但内存里的 `varlena` 实际长度由 `SET_INET_VARSIZE(ptr)` 根据 `family` 设定（IPv4 为头 + `sizeof(inet_family)` + `sizeof(inet_bits)` + 4，IPv6 则为 +16）。访问宏：`ip_family(inet)`、`ip_bits(inet)`、`ip_addr(inet)`（返回地址字节指针）。`network_in` 里先 `palloc0` 一个零初始化的 `inet` 再判断族 —— 源码注释解释了原因：有些宏通过 `VARDATA_ANY` 读地址，而那时的头部长度还没写定。

### `pg_inet_net_pton` / `pg_inet_net_ntop` 与 `macaddr`

解析与格式化用的是 PostgreSQL 自带的实现（`inet_net_pton.c` 里的 `pg_inet_net_pton` 与 `inet_net_ntop.c` 里的 `pg_inet_net_ntop`），而不是系统的 `inet_pton`：因为要同时支持 `/bits` 前缀、IPv6 的多种写法（`::` 压缩、内嵌 IPv4），并返回前缀长度（`pg_inet_net_pton` 的返回值是位数，-1 表示错误）。`macaddr` 是 `char data[6]` 的简单结构（`macaddr8` 是 `char data[8]`），没有 varlena 头（固定长度，`typlen = 6`）；`macaddr_in` 用若干次 `sscanf` 尝试不同格式，`%1s` 捕获尾随垃圾并要求恰好匹配六个字段。`cidr` 在 `pg_type` 里是另一个类型，但存储布局与 `inet` 完全相同（`typlen = -1`、`typstorage = 'x'`），它与 `inet` 之间有 `pg_cast`（`inet → cidr` 要求主机位为 0，`cidr → inet` 总是可行）。

### `inet` 的字段与 `SET_INET_VARSIZE` 的长度计算

`inet`（`inet.h`）的字段：`vl_len_`（varlena 头）、`inet_family`（`unsigned char`，值 `PGSQL_AF_INET = 2` 或 `PGSQL_AF_INET6 = 10` 之类 —— 注意不是系统的 `AF_INET`，而是 PostgreSQL 内部的族号，以便文本/二进制在不同平台一致）、`inet_bits`（`unsigned char`，前缀长度）、`inet_addr`（按最大 16 字节定义的地址数组）。`SET_INET_VARSIZE(dst)` 宏按 `family` 计算 `VARSIZE`：IPv4 为 `sizeof(inet) - 16 + 4`（结构体按 16 字节地址定义的，要减去多余部分再加真实的 4 字节），IPv6 为 `sizeof(inet)`。访问宏 `ip_family`、`ip_bits`、`ip_addr` 都基于这些字段。`inet` 的比较函数（`network_cmp_internal`）按「family → 地址字节 → bits」的顺序比较（不同版本细节略有差异，但「family 优先」是确定的，这让不同族的地址在排序时总在一块）。`cidr` 与 `inet` 在 `pg_type` 里是两行，但 `typlen`/`typalign`/`typstorage` 等一致。

### `macaddr` 与 `macaddr8` 的结构、操作符族

`macaddr` 是固定长度类型（`typlen = 6`，`typbyval = false`、`typalign = 'i'`？ 实际是 `'i'` 或 `'s'` 视版本），结构是 `typedef struct macaddr { unsigned char a, b, c, d, e, f; }`（或 `char data[6]`）。`macaddr8` 是 `char data[8]`（EUI-64：`macaddr8_in` 支持从 6 字节的 MAC 转成 8 字节的 EUI-64 —— 在第 3、4 字节之间插入 `FF FE`）。操作符族：`macaddr_ops`（btree，比较 `macaddr_cmp` 按字节序）、`macaddr8_ops`；`inet_ops` 是 GiST 操作符族（`network_gist.c`：把 `inet` 转成「地址区间」存进 GiST，支持 `<<`、`>>`、`&&`、`=` 等操作符），`inet_ops` 的 btree 版是 `network_cmp` 的排序。`network_in` 里 `pg_inet_net_pton` 的 `addrlen` 参数：对 `cidr` 传入地址字节数，让解析器对「前缀之后的主机位」做严格校验；对 `inet` 传 0（不严格）。

### 二进制格式与几个表驱动细节

`network_send`/`network_recv` 的二进制格式：先写 `family` 字节、`bits` 字节、再写 1 字节的「地址长度」（IPv4 为 4，IPv6 为 16），然后写地址字节 —— 不写 varlena 头，所以接收端 `network_recv` 先读出族、位数、地址长度，校验后 `SET_INET_VARSIZE`。文本会出现多种历史写法（IPv4 的 `192.168/24` 这种缩写、IPv6 的 `::` 压缩），但 `pg_inet_net_pton` 会统一成规范的字节地址，`network_out` 输出时用 `pg_inet_net_ntop` 的规范形式 —— 所以「输入多种、输出一种」。`inet_host`/`inet_netmask`/`broadcast` 等运算函数都读 `ip_bits` 来决定保留哪些位，并通过 `inet` 的 `pg_cast` 与 `network_host` 之类函数互转。

## 机制是什么



`inet` 与 `cidr` 共用 `inet` 结构：`family` 表示 IPv4 或 IPv6、`bits` 是掩码位数、`ipaddr` 是最多 16 字节的地址本体，整体作为 varlena 存储。`inet` 允许地址携带主机位，`cidr` 则要求掩码右侧的位全为 0。`macaddr` 是六个字节的结构化值，只表示链路层地址，不参与 IP 掩码语义。

这些类型负责地址文本 I/O 与地址本身的表示，不负责子网匹配的规划器优化语义（如操作符族选择）、也不负责索引实现；地址运算（加减、掩码合并）在此之上按子类型比较与位运算实现。`inet_out` 是 `inet` 类型的输出入口，它复用共享的 `network_out`，仅以 `is_cidr` 参数区分是否补写掩码后缀。

`inet` 与 `cidr` 在存储上是同一个 `inet` 结构：`family`（IPv4/IPv6）、`bits`（前缀长度）、地址字节（按族 4 或 16 字节），整体是 `varlena` 且长度按族裁剪。两者的差别只体现在**入口校验**与**输出**：`network_in` 对 `cidr` 多一步「掩码右侧位必须全 0」的检查（`addressOK`），`network_out` 对 `cidr` 总补 `/<bits>` 后缀，而 `inet` 只在其 `bits` 不等于该族默认值时补。地址的比较与子网谓词都基于「前缀」：`bits` 是前缀长度，`<<`/`>>` 判断是否严格包含，`&&` 判断是否重叠，`inet_merge` 求两个网络的公共最小前缀 —— 实现是位运算（比较前 `bits` 位是否相同）而不是字符串前缀比较。`macaddr`/`macaddr8` 是另一个家族：固定长度的链路层地址结构，输入容错多种书写法、输出固定为小写冒号分隔，没有掩码概念。

网络类型的设计核心是「把前缀关系当作一等公民」：`inet`/`cidr` 用 `bits` 表示掩码的位数，地址字节是原样存储的。由此出发：**比较**（`network_cmp`）给出一个全序（族 → 地址 → 位数），用于排序与 btree 索引；**包含**（`<<`、`<<=`、`>>`、`>>=`）与**重叠**（`&&`）是基于「前缀长度 + 前 bits 位」的位运算；**计算**（`inet_netmask`、`inet_masklen`、`inet_set_masklen`、`inet_merge`、`host`、`broadcast`）也是位操作。`inet` 与 `cidr` 用同一个结构，区别在输入校验（`cidr` 主机位全 0）与输出（`cidr` 总带 `/bits`，`inet` 仅在非默认掩码时带）—— 这样两种类型在存储和比较上可以互操作（有 `pg_cast`、有共同的运算符），又能在文本上区分。`macaddr` 是另一条线：固定 6 字节、无掩码、可排序、可索引，输入宽容输出统一。

## 怎么实现的



1. `network_in` 先分配零初始化 `inet` 并判断族：源串含 `:` 视为 IPv6，否则按 IPv4 处理。零初始化是必要的，因为访问宏通过 `VARDATA_ANY` 读地址，而在 `SET_INET_VARSIZE` 完成前头部尚未写定。
2. 用 `pg_inet_net_pton` 解析地址与可选 `/bits`。对 `cidr` 传入地址字节长度以便严格校验，返回值必须是合法前缀长度（不超过该族最大位数），否则报非法输入语法。
3. 若是 `cidr`，再用 `addressOK` 检查掩码右侧位是否全零；不满足则报 `invalid cidr value` 并提示存在掩码右侧的置位。
4. 写入 `ip_bits` 后调用 `SET_INET_VARSIZE`，按族与位数确定实际 varlena 长度。`inet_in` 与 `cidr_in` 只把 `is_cidr` 传给同一实现。
5. `network_out` 用 `pg_inet_net_ntop` 格式化地址与前缀到固定缓冲；格式化失败报错误。仅当 `is_cidr` 且输出中没有 `/` 时才追加 `/<bits>`，避免重复。`inet_out` 以 `is_cidr=false` 调用它，故 `inet` 只在位数为默认掩码时省略后缀。
6. `macaddr_in` 依次尝试多种常见书写法（冒号/连字符分隔、点分、分隔成对或无分隔的十二位十六进制），要求 `sscanf` 恰好匹配六个字段且无尾随垃圾；任一八位组超出 0–255 报越界错误。`macaddr_out` 固定输出小写十六进制、冒号分隔的六段。

实现细节：**`network_in`** 的流程：`palloc0` 一个 `inet`（按最大 16 字节）→ 判断 `family`（`strchr(src, ':')` 是否非空认定 IPv6）→ `pg_inet_net_pton(family, src, &dst->ip_addr, addrlen)` 返回 `bits`（对 `cidr` 传的 `addrlen` 是地址字节数，让解析器做更严格的校验）→ 若 `bits < 0` 报错 → `if (is_cidr && !addressOK(...))` 报 `invalid cidr value` → `ip_bits(dst) = bits` → `SET_INET_VARSIZE(dst)`。**`network_out`**：先用 `pg_inet_net_ntop` 把地址写到缓冲，若 `is_cidr` 则（无论有无 `/`）保证输出带 `/bits`（它判断输出里是否已有 `/` 以免重复追加），最后复制到 `palloc` 的结果字符串。**`network_cmp`/`network_cmp_internal`**（`inet_cmp` 等）：按 family、地址（`bitncmp` 逐位/逐字节比较 `addr1` 与 `addr2` 的前 `min(bits1, bits2)`？ 不 —— `network_cmp` 先比 family，再比地址字节（完整地址），再比 `bits`）—— 不同版本规则略有差异，但「先族、再地址、再掩码」是基本原则。**子网谓词**：`network_sub`（`A << B`：`bitsA > bitsB` 且 A 的地址在 B 的前 `bitsB` 位内）、`network_subeq`（`A <<= B`：`bitsA >= bitsB` 且前缀相同）、`network_sup`/`network_supeq` 是反向、`network_overlap`（`&&`：两者有共同地址，即较短前缀那个的地址落在另一个的前缀内）。**`inet_merge`**：把两个地址（按各自 `bits` 掩码后）逐个位比较，找到第一个不同的位，取共同前缀长度为 `min(bits1, bits2, 第一个不同位的位置)`，再构造结果（清零该长度之后的位）；若族不同或没有共同前缀（不同位在第 0 位）则报错。**`macaddr_in`**：用一组 `sscanf` 格式串逐格式尝试（`%2x:%2x:...` 之类 6 段、`%2x-%2x-...`、点分、12 位无分隔），每个后跟 `%1s` 检查无尾随；匹配 6 个值则成功；超过 255 的组在 `sscanf` 的 `%2x` 下最多 255（或单独校验）→ 源码检查 `if (a[0] > 255 ...)` 报越界。

**`pg_inet_net_pton` 的返回值**：它解析地址并返回「前缀长度」（未给 `/` 时返回该族的默认长度），失败返回 -1；它接受 IPv6 的 `::` 压缩、IPv4 内嵌形式（`::ffff:1.2.3.4`）；对 `cidr` 传 `addrlen` 时还会检查「前缀之后的主机位是否全 0」（`addressOK` 在 `network_in` 里另做，或在 pton 内做，视版本）。**`addressOK(addr, bits, family)`**：逐位检查 `bits` 之后的位是否全 0（用字节掩码判断）；若否，`network_in` 报 `invalid cidr value` 并给出「has bits set to right of mask」的细节。**`pg_inet_net_ntop`**：按族格式化地址（IPv4 点分十进制、IPv6 压缩表示）并处理是否附加 `/bits`；它返回 `const char *` 写的缓冲。**位运算**：`bitncmp(l, r, n)` 比较两个地址的前 `n` 位（按字节比较再按位）；`network_overlap`（`&&`）的实现：若 `bitsA <= bitsB`，则检查 A 的地址前 `bitsA` 位与 B 的地址前 `bitsA` 位是否相同（即 B 是否在 A 的前缀内），否则交换。**`inet_merge`**：逐位找第一个不同（`bitpos`），公共前缀长度为第一个不同位之前；再 `set_masklen` 到该长度并清零主机位；若二者无共同前缀（不同位在第 0 位）或族不同，报错 `cannot merge addresses from different families`（或返回 /0）。**`macaddr_in`**：它依次尝试 `sscanf`：`"%2x:%2x:%2x:%2x:%2x:%2x%1s"`（8 个参数，前 6 个是字节值，第 7 个捕获尾随垃圾 —— 用 `%1s` 判断「后面还有没有别的」）、`"%2x-%2x-..."`、点分格式、无分隔的 `"%2x%2x..."`；若一种成功（返回 6 且尾随串为空）则接受；最后校验各字节在 0..255。`macaddr_out` 用 `sscanf`-反的 `snprintf` 输出 `%02x:%02x:...`。

## 一次操作里数据怎么变


再看一次「用 `<<` 判断子网」与一次「`inet_merge`」。

**`inet << inet`**：`SELECT '192.168.1.0/25'::inet << '192.168.1.0/24'::inet`。`<<` 在 `pg_operator` 里对应 `network_sub`？ —— 实际是 `inet` 的 `<<` 运算符（内部函数 `inet_sub`/`network_before` 等，具体名以源码为准；语义是 `A` 是否是 `B` 的严格子网）。比较步骤：两者都是 IPv4（`family` 相同）、`A.bits = 25 > B.bits = 24`（更长前缀 = 更小的网段）；再比较 `A` 的地址与 `B` 的地址在前 `24` 位上是否相同：`192.168.1.0` 的 `/24` 前缀是 `192.168.1`，`A` 的地址前 24 位同样落在 `192.168.1`（因为 `A` 是 `192.168.1.0/25`，它的地址以 .0 结尾，前 24 位等于 `192.168.1`）→ `A` 在 `B` 之内 → `<<` 为真。若 `A = 192.168.2.0/25`，则前 24 位与 `B` 不同 → false。实现用位运算：把地址按 `bits` 做前缀比较（`network_cmp` 中的 `bitncmp` 之类）。

**`inet_merge`**：`SELECT inet_merge('192.168.1.0/24', '192.168.2.0/24')` → `192.168.0.0/22`？ 结果取决于实现：它找两个网络地址的最长公共前缀，取「能同时包含两者的最短前缀长度」再按该前缀清零主机位。两个 /24 在第三个字节（1 与 2）有差异，最长公共前缀是前 22 位（`192.168.0.0/22` 覆盖 `192.168.0.0`~`192.168.3.255`）→ 返回 `192.168.0.0/22`。如果两者不能合并（如一个 IPv4 一个 IPv6，或公共前缀长度为 0 且不允许），报错。若两个网络的族不同会报错，若公共前缀是 0 位则返回 `0.0.0.0/0`（或报错，源码规定不能合并时 `ereport(ERROR, "cannot merge addresses from different families")`）。

### `host` 与 `broadcast`

`SELECT host('192.168.1.5/24'::cidr)` → `192.168.1.5`？ 对 `cidr` 而言主机位本来全 0，`host()` 返回该网络的「主机地址」即其网络地址本身（`192.168.1.0`）。对 `inet '192.168.1.5/24'`：`host()`（`inet_host`/`network_host`）取「地址部分按位与上 `~mask` 得到的主机位 + 网络位」？ 实际上 `host(inet)` 返回的是「去掉掩码信息？」—— 不：`host()` 返回地址的**主机部分**。PostgreSQL 文档说：`host(inet)` 返回「IP 地址的文本表示，不带掩码」，即 `'192.168.1.5'`（保留主机位、去掉 `/24`）。实现上：复制地址、按 `bits` 将前缀之外的位保留（原样），返回一个 `inet` 值但把 `bits` 置为族的默认（32/128），这样 `inet_out` 就不输出后缀。`broadcast('192.168.1.5/24'::inet)` → 把掩码之后的主机位全置 1：`192.168.1.255/24`，实现是把地址与 `~mask` 或起来（对 IPv4），返回一个同 `bits` 的 `inet`。`netmask('192.168.1.5/24'::inet)` → `255.255.255.0/24`（掩码本身表示成地址，`bits` 仍 24）。

### `inet` 与 `cidr` 的转换

`SELECT '192.168.1.5/24'::inet::cidr` → 报错 `invalid cidr value`（主机位 5 非 0）。`SELECT '192.168.1.0/24'::inet::cidr` → 通过（主机位全 0）。`SELECT '192.168.1.0/24'::cidr::inet` → 总是通过（`cidr` 是合法的 `inet`）。这个 cast 在 `pg_cast` 里有专门函数（`cidr` 的输入函数就是对 `inet` 检查主机位；`inet → cidr` 的转换函数可能是 `cidr` 的 `in` 函数加上 `is_cidr=true` 校验，或者一个 `inet_to_cidr` 函数）。

## 边界与常见误解


- **误解：`inet` 与 `cidr` 是同一个类型。** 不是：结构共用，但 `cidr` 要求掩码右侧位全为 0（`inet '192.168.1.5/24'` 合法，`cidr '192.168.1.5/24'` 报 `invalid cidr value`）。
- **误解：`inet` 的 `=` 按网络地址比较。** 不：`inet` 的 `=` 是字节级比较（地址与掩码都相同才相等）；要按网络语义比较用 `<<`、`>>`、`&&` 等操作符。
- **误解：`inet` 不写掩码时输出不带 `/32`，所以它没有 `bits`。** `bits` 是存在的，且默认为该族全长（32 或 128）；只是 `inet_out` 对默认掩码省略后缀，而 `cidr` 总带后缀。
- **误解：IPv6 地址也是 4 字节。** 不：IPv6 是 16 字节（`varlena` 长度按族裁剪；结构体按最大 16 字节定义）。
- **误解：`macaddr` 也是 `inet` 的一种。** 不：`macaddr` 是 6 字节固定值（`macaddr8` 是 8 字节），没有 `family`/`bits` 字段，也没有掩码语义。
- **误解：`inet` 的输入不校验前缀长度。** 不：`pg_inet_net_pton` 返回的前缀长度必须在 `[0, 32]`（IPv4）或 `[0, 128]`（IPv6）内，否则报非法语法。
- **边界**：本页讲 `inet`/`cidr`/`macaddr` 的表示、文本 I/O 与地址比较。子网匹配的规划器优化（操作符族选择、GiST 的 `inet_ops` 索引结构）在别的页面。

- 误解：`inet` 与 `cidr` 的 `=` 语义相同。两者的 `=` 都是按字节比较（地址与掩码都要相同）；但如果想判断「同一网段」要用 `<<=` 或 `inet_same_family` 加掩码比较。`inet '192.168.1.5/24' = '192.168.1.0/24'::inet` 是 false（地址不同），尽管它们属于同一网段。
- 边界：`inet` 没有 IPv6 的 zone id（scope id，如 `fe80::1%eth0`）支持 —— 输入带 `%` 的地址会报错；IPv6 的连接性地址（如 `::1`）是支持的。

## 关键取舍


- **源码事实：**`inet` 与 `cidr` 共用同一存储结构并以 `is_cidr` 参数区分校验与输出，`cidr` 额外要求掩码右侧位为零。**架构推论：**共享表示让两者在存储与比较上互操作，代价是校验分支必须在输入入口显式区分；若各建一套结构，类型转换与索引操作符需成对实现。
- **源码事实：**`inet_out` 复用 `network_out` 且 `is_cidr=false`，只有 `cidr` 输出会在缺少 `/` 时补掩码。**架构推论：**这避免 `inet` 值被误写成看起来像 `cidr` 的带掩码文本；若统一补后缀，`inet` 与 `cidr` 的文本表示将无法区分。
- **源码事实：**`macaddr_in` 用 `%1s` 匹配尾随垃圾并要求 `count == 6`，逐格式回退尝试。**架构推论：**以多次 `sscanf` 尝试换取容错输入，代价是失败路径要做多轮扫描；若只接受单一格式，用户常见写法需要先手工规范化。

- **源码事实：`inet` 与 `cidr` 共用同一存储结构并以 `is_cidr` 参数区分校验与输出，`cidr` 额外要求掩码右侧位为零。** 架构推论：共享表示让两者在存储与比较上互操作，代价是校验分支必须在输入入口显式区分；若各建一套结构，类型转换与索引操作符需成对实现。
- **源码事实：`inet_out` 复用 `network_out` 且 `is_cidr = false`，只有 `cidr` 输出会在缺少 `/` 时补掩码。** 架构推论：这避免 `inet` 值被误写成看起来像 `cidr` 的带掩码文本；若统一补后缀，`inet` 与 `cidr` 的文本表示将无法区分。
- **源码事实：`macaddr_in` 用 `%1s` 匹配尾随垃圾并要求 `count == 6`，逐格式回退尝试。** 架构推论：以多次 `sscanf` 尝试换取容错输入，代价是失败路径要做多轮扫描；若只接受单一格式，用户常见写法需要先手工规范化。

## 源码落点


| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `src/backend/utils/adt/network.c` | `network_in` | 判定地址族、解析地址与掩码并对 cidr 校验右侧零位。 |
| `src/backend/utils/adt/network.c` | `network_out` | 由族、地址与位数格式化文本，按需追加掩码后缀。 |
| `src/backend/utils/adt/network.c` | `inet_out` | `inet` 类型的输出入口，复用共享输出且不强制补后缀。 |
| `src/backend/utils/adt/mac.c` | `macaddr_in` | 尝试多种 MAC 书写格式解析六个八位组并校验范围。 |
| `src/backend/utils/adt/mac.c` | `macaddr_out` | 以固定冒号分隔小写十六进制格式输出 MAC 地址。 |

- `src/backend/utils/adt/network.c`：`network_in`、`inet_in`、`cidr_in`、`network_out`、`inet_out`、`cidr_out`、`network_send`/`network_recv`、`network_cmp`、`network_eq`、`network_sub`、`network_subeq`、`network_sup`、`network_supeq`、`network_overlap`、`inet_netmask`、`inet_masklen`、`inet_set_masklen`、`inet_merge`、`inet_host`、`broadcast`、`addressOK`。
- `src/backend/utils/adt/inet_net_pton.c`：`pg_inet_net_pton`；`src/backend/utils/adt/inet_net_ntop.c`：`pg_inet_net_ntop`。
- `src/backend/utils/adt/mac.c`：`macaddr_in`、`macaddr_out`、`macaddr_cmp`、`macaddr_lt`、`macaddr_sortsupport`；`src/backend/utils/adt/mac8.c`：`macaddr8_in`、`macaddr8_out` 等。
- `src/include/utils/inet.h`：`inet` 结构、`PGSQL_AF_INET`/`PGSQL_AF_INET6`、`ip_family`/`ip_bits`/`ip_addr`、`SET_INET_VARSIZE`；`macaddr` 定义。

## 参考

- [PostgreSQL 文档：网络地址类型](https://www.postgresql.org/docs/current/datatype-net-types.html) —— 说明 inet/cidr/macaddr 的语义与掩码规则。
- [PostgreSQL 官方源码：inet/cidr 实现](https://github.com/postgres/postgres/blob/master/src/backend/utils/adt/network.c) —— 对照地址解析、校验与输出格式。

## 与主核 / AI 的关系


暂无直接对应。主核如需网络类型，应复用标准地址解析库并明确 `inet` 与 `cidr` 的校验差异，避免文本表示歧义。

网络类型是把「地址」变成结构化数据的一个典型：地址不是字符串，而是「族 + 前缀长度 + 字节」；掩码用「前缀位数」表示，于是包含/重叠/合并都变成位运算，可以建 GiST 索引做快速子网查询。对自研内核的启发：其一，给领域对象定义专门类型（而不是存成 text）能让语义（包含、相等）明确且可索引；其二，`inet` 与 `cidr` 共享存储、只在校验与输出上区分，这是一种「同一结构、不同约束」的轻量设计，但要注意它们的相等比较并不按「网络语义」（`inet` 的 `=` 是字节级）；其三，`macaddr` 的输入容错多格式、输出统一规范化，是「宽进严出」的解析策略。对 AI/应用侧，用于 IP 白名单/网段匹配时应使用 `<<`/`>>`/`&&` 而不是字符串前缀比较。

