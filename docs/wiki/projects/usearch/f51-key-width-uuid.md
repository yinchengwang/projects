---
project: usearch
feature: key-width-uuid
title: 键宽与 128 位 UUID：万能键、整数渲染与单向列加宽
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/types.hpp
    symbols: [uuid128_t, uuid_of, identity_of, mix_bits]
  - path: c/usearch/types.h
    symbols: [usearch_key_t]
  - path: src/lib.hpp
    symbols: [uuid_of]
  - path: include/usearch/utilities/safegraphs_format.hpp
    symbols: [safegraphs_key_dtype, safegraphs_key_widens, safegraphs_widened_key]
  - path: include/usearch/utilities/ram_tables.hpp
    symbols: [chunked_multimap, mixed_hash_of, any_of_]
  - path: src/dense_index.cuh
    symbols: [usearch_dense_count, usearch_dense_get, usearch_dense_search]
  - path: c/usearch/dense_index.h
    symbols: [usearch_dense_search_t, usearch_dense_count_t]
---

## 先讲个场景

应用旧账上有从零开始自增的整数主键，外部资料却用按 UUID 格式打印的业务号。同一个索引接口应该怎样接纳它们，检索命中后的输出又要如何用原来的整数去对账？USearch 的 C 索引键固定为一个十六字节的 `usearch_key_t`，而文件里的键列可声明无符号三十二位、六十四位或十六字节的 UUID。两者并不矛盾：内存键保留统一表示，整数入口把值按大端映射到 UUID 尾部；读旧文件时可按单向规则把比较窄的列扩成较宽的列。这个方案让键宽成为表达与载入的边界，不是让内存的哈希算法随键宽变种。

<figure class="wiki-viz" data-viz="usearch-f51-keywidth-layout" data-kind="struct-layout" data-title="u32、u64、uuid 列与 16 字节内存键的字节顺序"></figure>

在原来的文本编号里，整数的尾部与非整数 UUID 是两个习惯；索引把这两个问题分开成用字节找到同一业务身份。输入先确定采用尾大端还是原始 UUID 的字节，随后才有哈希和比较。界面读回的字节不会能按小整数大小自动推断它原来来自什么列。


## 一句话职责

`uuid128_t` 与 C 的 `usearch_key_t` 都是十六字节；`uuid_of` 把非负整数排列到大端尾部，`identity_of` 只在能无损还原成六十四位整数时返回原值。C 侧的稠密入口将键经 `bit_cast` 交给内部，`std::hash` 为十六字节键混排两半。SafeGraphs 载入用 `safegraphs_key_dtype` 识别源列，`safegraphs_key_widens` 决定是否允许加宽，`safegraphs_widened_key` 负责补齐。

## 机制是什么

### 规范是表达，不是哈希规则

一个十六进制 UUID 字符串里是标志位、版本和业务位共同组成的值；在 USearch 中，十六字节的键不检查这些位。`uuid128_t` 只有 `std::byte bytes[16]`。`operator==` 用 `memcmp` 比所有字节；不存在据版本号或大小写将承载体拆分到不同桶的逻辑。C 入口把每个键的各字节原样保留，故换十六进制大小写当然只是外部文字不同，但把真实字节改成另一序，就成了一枚新键。UUID 在索引中主要是长度确定的身份标签，名称不代表必然经过 RFC 格式校验。

### 同样十六字节，两种输入约定

调用统计或导出时，整数 `k` 被序列化为尾部八个字节的大端，前面的八个字节补零；例如 `0x01020304` 对应前十二字节全零后接 `01 02 03 04`。读回时 `identity_of` 先拒绝任何非零的前导字节，再把尾部组成 `u64_t`；若调用方原本给的是超过六十四位表示范围的真正 UUID，此函数返回空，意味着没有整数身份。注意这是额外的可选转换，不是每个内存键都可还原为整数。`uuid_of` 返回的是值而非另一种查找类型：搜索先使用构造出的键，返回结果中的键也可由相同的字节反转回整数。

### 键列很窄的时刻

SafeGraphs 交换格式在列头里声明键 dtype。u32 与 u64 列比运行时内存键窄。载入者在 `safegraphs_key_widens` 允许时按列宽读取，并将值扩展为要求的键类型；同宽是直接拷字节，u64 变 UUID 也是走的同一套 `uuid_of` 尾部大端规则。顺序由这套规则定义，并不是把四个或八个字节平移到十六字节开头。相反，若目标键宽比源列窄，检查直接拒绝，因为一个所含高位的 UUID 无法由 u32 或 u64 无损表示。

### 内存结构为什么共用一份哈希

`chunked_multimap` 用 `std::hash<key_t>` 经 `mixed_hash_of` 混合后决定首槽与标签，读时以相同键与相同布尔条件比较。对 `uuid128_t` 的特化先以 `bit_cast` 看到高低各八个字节，做 `mix_bits(halves.low ^ mix_bits(halves.high))`。这既能纳入全部十六字节，又把两半折叠到平台的 `size_t` 表示范围，因而三十二位键与十六字节键可共享统一的键类型结构。这里的 `key_t` 是模板暴露的形态；传入 UUID 的 `operator()` 在哈希名称下是特化而不是类型转换。混排的前置变换不是额外加密或带碰撞承诺，键相等才是匹配依据，哈希决定探索起点和同键探针标签。

## 数据结构长什么样

`uuid128_t` 是逐个字节排列的十六字节结构，且被 `static_assert` 约束为可平凡复制；C 的 `usearch_key_t` 也是 `usearch_byte_t bytes[16]`。两边由 `src/lib.hpp` 的 `uuid_of` 做 `bit_cast`，不是逐字段解码。在大端形式的十六字节缓冲里，从下标零到七是高位八字节，下标八到十五是低位八字节；`uuid_of` 从尾空间开始写整数的低位。`identity_of` 的循环先扫描前八字节的每个字节，遇到非零即放弃；通过后扫描全十六字节拼出整数，结果只保留原来数值。`std::hash` 的实现用两个主机端 `u64_t` 的位模式；与接口大端显示并不冲突，因为哈希统一处理十六字节后再混到平台宽度，而相等比较不受主机端序影响。有 `std::memcmp` 的字节序比较实现与整数序并不等价；要按整数排序应自己用 `identity_of` 或独立的整数类型，不能把 UUID 的字典顺位直接当数值顺位。

存储时 SafeGraphs 键列是每节点一个标量元素，`safegraphs_key_dtype` 按键类型的 `sizeof` 认出四、八、十六字节。列的 `shape` 需为标量，不能当变长键数组；一列不只读头，还会检查字节数与节点数的整除关系。`staged_keys` 逐节点装进目标键类型，正好是一个内存键的大小。数据的顺序差异在原生同宽时按字节保存；如果源是窄整数，它先作为整数被读，再转为目标整数或大端尾部 UUID。它把文件层的原始列与内存哈希侧的键值语义连接起来，并没有另造一个三键宽的哈希表。

字节顺序在所有节点是相同的；更窄的整数值在 VALUES 中占位更少，由文件范围而不是由逐行实际值控制。高位字节的零值既是可表示的填充，也是 `identity_of` 判断能否还原的依据。真实的 UUID 不具有默认的一串零，读回时不必强求整数；只在同宽复制方向不需解释。转换不接受有信息损失的行，不是因为该行刚好超过三十二位，而是因为整个源类型可能包含这样的值。

列的类型还参与加载长度校验：标量元素按 `dtype_bytes` 逐行切出源字节，键与各节点的行数必须与值、边等列对齐。长度不整除字节宽时是损坏列而非新一种压缩格式。窄键到 UUID 的扩充把原始数值保留在尾部，原列宽并未保存在每行的容器里。

## 怎么实现的

### 整数入口如何落在大端尾部

`u64_t` 的值被拆成八次右移，每次取一字节，写入索引从十五回退到八的位置；前八项保持零值初始化。最低八位落在字节十五，最高八位落在字节八。对 u32 的低到高顺序，在尾部仍是先 0 后原值尾端，较前面更长的零段只起高位补零作用。C 侧 `usearch_dense_count` 与 `usearch_dense_get` 都先调用 `uuid_of(arguments->key)`；`usearch_dense_search` 对查询键做同样转换，所以查一个由 C 输入的整数键，从旧范围中取回的十六字节值也要按相同规则解释。传给不认识的底层类型后发生的哈希和距离计算不会读取原始的整数类型标签，因为进入索引时该标签已经不在键中。

### 交换格式中的宽度检查

`load` 先把请求的 `key_t` 转成 `wanted_key_dtype`。`safegraphs_key_widens` 允许相等或三种单向的宽化；例如存成 u32 的列加载成 u64，存入的数值直接零扩展，不需要为源值寻回 n 或记录其原宽。源为 u64 而内存为 u32，则即使多数值很小也不会通过这一检查，因为 dtype 是整列而不是逐条判断。窄列先按各自大小从 `saved.keys` 取字节，将值变为 `number`，然后在整数目标上用 `static_cast`，在 UUID 目标上用 `uuid_of`，从而把原来的数值身份保留下来。对 uuid 列加载到 uuid, 原字节不变；若声明 uuid 而要整数，宽化表没有这个方向，结果是不能靠身份降宽。

### 行数、偏移与变长键

`header.key.offsets` 非空或 `header.key.shape` 不是标量时，加载计划返回 `config_mismatch_k`。键列必须与节点数逐行对应，不应把一个可变的字节串列直接当普通索引键。随后检查 `header.key.data.size() % key_bytes`，若最后留半条则报 `malformed_k`；源列字节数除以源宽得到 `nodes`。预检还看上界与邻接、值列是否都对应同样多的行，以免仅有窄键列通过而被另外几列错配。若类型标记把宽键误写为窄键，同样总字节数会折成不同的节点数，边列行数不匹配就会暴露；因此“换个 dtype 再读”并非无检查的强转。

### 哈希特化的真实边界

`uuid128_t` 的相等和哈希都拥有真实符号。相等遍历整键；哈希先取两半，在低位混排值里再异或高位混排值。`chunked_multimap::mixed_hash_of` 对 `std::hash` 的结果再调用 `mix_bits`，低部分决定探测起点，顶端七位进 `probe_tag_of`。因此符号输入的过程是量化成一个混合后的数，而不是直接截取尾整数。一旦真实 UUID 在前八字节不同，仅截取尾三十二位就会把它们错误看成同一键，不能用“只存整数”的办法代替这个哈希。`safegraphs_widened_key` 从列移到内存时认的是 `safegraphs_key_dtype<key_type_>()`；如果宽表判定通过，还需要临时读源变更的字节顺序能够带来数值保持，以及目标类型的位宽可以包含其值。

### 对比三个宽化的含义

源 u32 变目标 u64：数本身不变，按键中的存储字段增大，零放在高位一侧。源整数变 UUID：数值在十六字节数组的尾部按大端排列，前边是零，不是直接把值的两个字节或三个字节拷到目标起始地址。源 u64 变 UUID：保留同样的尾部第一项到第八项，仅前八字节新增零高位。反过来从 UUID 读成窄整数，即使此 UUID 的字节碰巧全在尾部，也会先被整列的宽度检查拒绝，而不是对它逐行检查。这一点决定了不是“读到哪个值小就偷偷收窄”，数据格式的选择由整体契约约束。

## 一次操作里数据怎么变

设想旧列中有 `V = 0x01020304`。u32 文件按自身宽度存放四字节；加载成 u64 时得到同一个整数，再加载成 UUID 时得到 `00 00 00 00 00 00 00 00 00 00 00 00 01 02 03 04`。这时业务无关的字节表示变了，但经 `identity_of` 得到原值 V。真实 UUID 若形如 `A1 B2 ...` 开头有非零字节，则原样从 UUID 到 UUID 的载入继续保留 A1，而查 `identity_of` 返回无值；它不会被塞入 u64 列，也不会因鼻端非零而丢失。内存里 `memcmp` 与哈希看到的是已决定好的十六字节；表中将该键多条节点命中的处理仍是哈希槽的相等键记录，扩容不重建键值本身。

旧索引先把键列判断为 u32 再搬入目标键数组。若该旧文件有一个新增行、若干邻接和向量，键宽化只改变目标 `staged_keys` 的内容，不会横向加宽各节点向量的存储位置，旁边邻居列仍按节点索引。某个键值较大的时候，最后的缩窄检查不依据此值大不大，而看整个 `stored` 列类型；所以即使只发现一个高位为 1，仍不能通过检查。只要反方向转换是另一种索引的加载需求，必须在写文件阶段另选更宽的列，或者在该端声明一个自己能表示源 UUID 的宽度。校验后读入节点 N 的键，`uuid_of` 则用于求出供检索或回写使用的等价字节；不是对整份索引的向量行进行拷贝。反复 save/load 同宽键数据类型应保留原字节；窄宽化有规定的数值等价转换，但向窄。

<figure class="wiki-viz" data-viz="usearch-f51-keywidth-matrix" data-kind="matrix-grid" data-title="SafeGraphs 存储列宽与目标内存键宽：只有同宽及向右宽化可行"></figure>

没有对旧值做回写：在节点内，指定读取键的类型足够宽时，已有字节映射到目标键；原有 u64 高位补零，范围和语义由列 dtype 保证。对于只在小整数输入才成立的快捷路径，不能用当前一行的数字小就跳过整列检查。哈希只接受完整键并检查键相等，不读来自原始输入宽度的编号。明晰两种来源后，一个值从小数变成大尾字节不改变身份，非零的高位真实 UUID 本身又不可能由 `identity_of` 返回整数。


## 关键取舍

使用统一十六字节键的收益是哈希、调用协议和子分片之间共用表示；应用不必为 u32、u64、UUID 分别维护不同调用。代价是轻量整数键在容器中仍按十六字节记录，不能假定它自动保存成四字节而同类键仍走相同的槽。SafeGraphs 读取较窄的整数列时只做零扩展并构造目标键，避免每个值重编码哈希；反方向被拒绝，优先保持载入不悄悄丢失信息。整数身份与 UUID 的直接表达也分开：后者支持任意十六字节值，而前者若不满足前八字节为零便不存在整数的无损映射。混合哈希两半成本高于简单四字节标识的哈希，但换来完整键参与寻址，多重记录仍由相等键验证承担。

## 边界与常见误解

- **不是三种键运行模式**。C 侧的 `usearch_key_t` 固定为 `bytes[16]`，内存稠密索引模板的默认键是 `uuid128_t`；u32、u64 是 SafeGraphs 列的 dtype 或模板来源类型，不是说 `usearch_dense_search` 有个模式的开关可以选四字节键。明明有效的宽化方向，也不能把目标哈希算法想成从列宽选择的另一套算法。
- **不是直接把整数复制在键的开头**。`uuid_of` 输出大端尾部，看 C 的原始字节必须转成整数显示后对齐，才能对出原来的数。`identity_of` 非空要求高位全零，真实带高位字节的 UUID 不能总往返为 u64。
- **不是可以降宽后再按小值还原**。`safegraphs_key_widens` 的输入是列 dtype。u64 文件要载入 u32，即使全部值都小于二的三十二次方，该表也拒绝；UUID 载入整数更不会通过，无论前导字节是否为空。
- **不是把哈希值存作原文**。相同的十六字节键才应得到相同结果，哈希的混排值只用来挑起始槽与标签。`identity_of` 的检查遍历前八字节与后八字节拼值，不负责验证 UUID 的版本字段，也不替调用方解释外部号码的排序规则。截断前八字节、只保留数值、或在小整数上比较原文都不能代替统一键的精确相等。

<figure class="wiki-viz" data-viz="usearch-f51-keywidth-int-to-uuid" data-kind="flow-chart" data-title="整数从十六进制所见的前导零到尾部大端八字节"></figure>


## 源码落点

- `include/usearch/utilities/types.hpp`：`uuid128_t`、`uuid_of`、`identity_of`、`std::hash<uuid128_t>`、`mix_bits`。哈希特化合并两半，相等判断不按数值排序。
- `c/usearch/types.h`：`usearch_key_t`；`src/lib.hpp` 的 `uuid_of(usearch_key_t)` 以 `bit_cast` 进入内部类型。`src/dense_index.cuh` 的 `usearch_dense_count`、`usearch_dense_get`、`usearch_dense_search` 展示整数键入口如何落到相同 C 类型。
- `include/usearch/utilities/safegraphs_format.hpp`：`safegraphs_key_dtype`、`safegraphs_key_widens`、`safegraphs_widened_key`；列与节点行数及载荷字节对齐在加载计划的校验处。不同输入解释在字段层完成，进入哈希表后不再附带原 width。

## 参考

- [USearch 仓库](https://github.com/unum-cloud/usearch)、[NumKong](https://github.com/ashvardanian/NumKong)、[稠密索引接口](../usearch/c/usearch/dense_index.h) 与 [格式/键定义](../usearch/include/usearch/utilities/types.hpp)。
- 页面中的字节与哈希示意不报告基准或吞吐；检查点完整流水线见 [io-checkpoint](f07-io-checkpoint.md)，检查点载荷匹配在 [存储/查询标量分离](f35-storage-query-scalar-dual.md) 只有宽度不同的相近问题，本篇不把标量量化当键转换。

<figure class="wiki-viz" data-viz="usearch-f51-keywidth-hash" data-kind="graph-relate" data-title="键字节、哈希与相等比较在存储查找中的分工"></figure>

## 与主核 / AI 的关系

关系型主核给整数列、定长唯一标识与 UUID 类型通常有各自索引和比较算子；USearch 更接近定长身份载荷在前端收束成统一十六字节。跨服务标识如果要与 SQL 整数主键对账，就需要明确定义原值到尾部 UUID 的映射，不能只按字符串规范格式化。向量嵌入、召回节点与业务键是不同层，键的字节形式不对向量距离引入权重。给 agent 做跨工具检索时保留整数用户 ID 或 UUID 只影响身份和查找，是否能解释身份保护位、时间排序或松散语义，要由业务系统定义。
