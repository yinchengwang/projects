---
project: usearch
feature: sequence-alphabet-byte-similarity-tables
title: "把 24 个字母的替换打分表摊成 256×256 的字节矩阵：字节类合并、大小写折叠与「非字母归一」"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/sequence/alphabet.hpp
    symbols: [alignment_byte_alphabet_k, byte_similarities_span_t, protein_letters_k, blosum62_k, protein_gap_k, protein_class, protein_similarities, dna_letters_k, dna_gap_k, dna_class, dna_similarities, dna_complement]
---

# 把 24 个字母的替换打分表摊成 256×256 的字节矩阵：字节类合并、大小写折叠与「非字母归一」

## 先讲个场景

蛋白序列比对与 DNA 重叠打分的核心是一张**打分表**：给定两个残基（或两个核苷酸），查出一个整数分。生物学里这张表按「字母」定义——BLOSUM62 是一张 24×24 的表（20 种氨基酸 + B/Z/X 三个模糊码 + 终止符），DNA 只有 4 个字母。

但索引层的载荷是**字节**：序列在内存里就是 `uint8_t` 数组，任意字节都可能出现——小写字母、`U`（RNA 里的尿嘧啶）、甚至乱码。于是实现要做一次展开：把 24×24 的字母表摊成 **256×256 的字节矩阵**，让查表退化成一次定址。


序列索引与向量索引的差别在于：向量是连续的浮点，两两之间用一个度量函数算距离；序列是离散的字母，两两之间**查一张表**。表里没有公式，只有从生物学实验与统计里得出的整数分。于是「查表」这件事就成了整个模态的性能入口——它必须变成一次内存访问，而不是一次字母映射加一次查表。
## 一句话职责

`alphabet.hpp` 只提供四样东西：一个就绪的 256×256 相似度矩阵缓冲（`byte_similarities_span_t`）、两个 `constexpr` 填充函数（`protein_similarities` / `dna_similarities`）、两个把任意字节归到字母类的 `constexpr` 映射（`protein_class` / `dna_class`），以及一个 DNA 互补映射 `dna_complement`。它不持有索引、不持有状态，全部是编译期可求值的纯函数与常量。

## 机制是什么

### 矩阵的边长是 256，不是 24

`alignment_byte_alphabet_k = std::size_t{1} << 8`，也就是 256。`byte_similarities_span_t` 是 `std::span<std::int8_t, 256 * 256>`——**定长 span**，编译期就知道要 65536 个 `int8`。

这条选择带来两个直接后果：其一是查表变成 `similarities[a * 256 + b]` 的乘法定址，没有任何分支；其二是填充函数要跑 65536 次内层循环，但因为整个循环是 `constexpr`，这次填充在**编译期**完成，运行期只是读一段静态数据。

`int8_t` 而不是浮点：BLOSUM62 的分数都是小整数（−4 到 11），DNA 的分数只有 0/1/2。用一个字节存一个分，65536 字节 = 64KB 的表，正好落在缓存可容纳的量级。

<figure class="wiki-viz" data-viz="usearch-f88-alphabet-matrix-shape" data-kind="matrix-grid" data-title="24×24 的字母表与 256×256 的字节矩阵"></figure>

### 「字节 → 类」只做三件事：折大小写、查表、归一

`protein_class(byte)` 的实现是三行：先把 `a`–`z` 折成大写（`byte - ('a' - 'A')`），再在 `protein_letters_k` 里找这个字母的位置，找不到就返回 `X` 的位置。

`protein_letters_k = "ARNDCQEGHILKMFPSTWYVBZX*"`——注释说明这是 **BLOSUM62 的顺序**：20 种氨基酸，然后 B、Z、X，最后是终止符 `*`。

`dna_class(byte)` 结构相同，只是表换成 `"ACGT"`、找不到时归到 `T`。注释写明 `U` 按 `T` 读——这是 RNA 与 DNA 混排时的约定。

两处的「找不到就归一」选择不同：蛋白归一到一个明确的模糊码 `X`（BLOSUM62 里 X 与任何东西的分都低但不为零），DNA 归一到一个具体碱基 `T`。**这不是随手取的默认值**：DNA 只有四字母，没有模糊码可用，于是退而求其次把它当成一个具体碱基。

<figure class="wiki-viz" data-viz="usearch-f88-alphabet-class-fold" data-kind="layer-graph" data-title="字节到类的三步：折大小写、查字母表、归一"></figure>


这两件事——「把表摊平」与「把字节归类」——构成了整个序列模态的度量底座。上层索引只管「给两个序列、要一个相似度」，具体到每一对字节的分数就落在这张 64KB 的矩阵上。
## 数据结构长什么样

### 四个常量、两张字母表、两个映射

| 名称 | 形态 | 内容 |
|---|---|---|
| `alignment_byte_alphabet_k` | `std::size_t = 256` | 矩阵边长 |
| `byte_similarities_span_t` | `std::span<std::int8_t, 65536>` | 定长矩阵视图 |
| `protein_letters_k` | `std::string_view` | `"ARNDCQEGHILKMFPSTWYVBZX*"`，24 个 |
| `blosum62_k` | `std::int8_t[24][24]` | BLOSUM62 原始表 |
| `protein_gap_k` | `std::int8_t = 7` | 蛋白空位罚分 |
| `dna_letters_k` | `std::string_view` | `"ACGT"` |
| `dna_gap_k` | `std::int8_t = 2` | DNA 空位罚分 |
| `dna_complement` | `constexpr char(char)` | 互补碱基，其他字节返回 0 |

`blosum62_k` 是完整写出的 24 行 × 24 行常量数组。它的对角线是自匹配分（A=4、C=9、W=11……），最后一行/列对应终止符 `*`，值全是 −4，只有 `*` 对 `*` 是 1。

`protein_gap_k = 7` 与 `dna_gap_k = 2` 是两套独立罚分：蛋白比对里开一个空位代价更高。这两个常量不参与矩阵，它们是**比对算法**用的，本文件只提供数值。

### DNA 的分数是「算出来的」而蛋白的是「抄来的」

蛋白侧：`protein_similarities` 逐格写 `blosum62_k[protein_class(row)][protein_class(column)]`——就是一次二维索引，把 24×24 摊成 256×256。

DNA 侧：`dna_similarities` 不用任何表，而是按类的关系现算：`first == second ? 2 : (first & 1) == (second & 1) ? 1 : 0`。

这条表达式编码了遗传学的一条事实：`dna_letters_k = "ACGT"` 的下标是 A=0、C=1、G=2、T=3。**偶数位是嘌呤（A、G），奇数位是嘧啶（C、T）**——注释原话是「嘌呤占偶数位、嘧啶占奇数位」。于是：

- 同类（`first == second`）得 2 分；
- 两者同为偶数或同为奇数（`(first & 1) == (second & 1)`）得 1 分，这是**转换**（transition，嘌呤↔嘌呤或嘧啶↔嘧啶），保持碱基类别；
- 其余（一偶一奇）得 0 分，这是**颠换**（transversion，嘌呤↔嘧啶）。

**用一个最低位就把「转换 / 颠换」这条生物学区分编码出来了。** 这比抄一张 4×4 表更紧凑，也让「为什么字母表顺序是 ACGT 而不是别的」有了硬约束——换顺序就得重写这条表达式。

<figure class="wiki-viz" data-viz="usearch-f88-alphabet-dna-score" data-kind="state-diff" data-title="DNA 三种关系的分数：同类 2、转换 1、颠换 0"></figure>


### 为什么用 `std::span` 而不是传指针

`byte_similarities_span_t` 是**带长度的定长 span**，长度 `65536` 写进类型里。于是填充函数的签名自己就声明了「你必须准备这么大的缓冲」，调用方传错大小会在编译期被拒，而不是运行期越界。

这条定长约束还让 `protein_similarities` 与 `dna_similarities` 的双层循环不需要任何边界检查：`row` 与 `column` 都跑满 256，正好写完 65536 格。

`blosum62_k` 虽然写成二维数组，但填充时按 `blosum62_k[protein_class(row)][protein_class(column)]` 读——于是「二维」只是书写形式，语义上它是一张以类为下标的表。矩阵摊平后，一行的 24 个有效值会被复制到 256 行里多个位置：所有归到 `A` 的字节（`A` 与 `a`）共享同一行，所有归到 `X` 的字节（B、Z、X 之外的那些）共享另一行。

这意味着 256×256 里**真正不同的格子只有 24×24 那么多**，其余是重复。用空间换的正是「查表前不需要做类映射」这一分支。

`protein_letters_k` 的顺序与 `blosum62_k` 的行列顺序**必须完全一致**——这张表是从 NCBI 发布文件抄来的，行与列都按同一个字母序排。若有人改了字母表的顺序而没有同步改表，摊平后的矩阵会静默地把分错配到别的字母上。源码没有对这条一致性做任何断言，它靠的是「两处都是硬编码常量、改动者必须同时看」。
## 怎么实现的

### 大小写折叠只处理 `a`–`z`

两处的折叠都是 `static_cast<char>(byte >= 'a' && byte <= 'z' ? byte - ('a' - 'A') : byte)`。它只对 ASCII 小写字母生效，且**直接用 32 这个差值**而不是 `std::tolower`。

这条写法的好处是 `constexpr` 友好（`std::tolower` 在部分实现上不是编译期可求值的），代价是不处理非 ASCII 的大小写——比如带重音的字母、土耳其语的 `İ`。对生物序列来说这不是问题，因为字母表本来就限定在 24 个 ASCII 字符内；对任意字节输入则统一归到 `X`/`T`。

`protein_letters_k.find(letter)` 返回 `std::string_view::npos` 时再 `find('X')`——**第二次查找是常量折叠的**，因为 `'X'` 一定在表里。这一步让「找不到」的返回值也是一个合法下标，不需要 `if` 分支去返回一个特殊的哨兵值。

### 互补映射是一个 `switch`，不是查表

`dna_complement` 用十一个 `case`（四个大写、四个小写、`U`/`u` 各一）加一个 `default: return 0`。互补关系是 A↔T、C↔G，且 `U` 按 `T` 处理（返回 A）。

返回 `0` 作为「不是核苷酸」的标记，而不是 `'\0'` 字符串意义上的空——注释写「其他任何字节返回零」。选择 `0` 而不是让函数返回 `std::optional<char>`，是因为它要在热路径上用：调用方拿到 `0` 就知道这个字节不该被当成碱基。

`case 'T': case 'U': return 'A';` 这种两个标签共用一个 `return` 的写法，让「U 与 T 同义」这条规则落在语法层面，不需要额外注释解释。

## 一次操作里数据怎么变

设一次 DNA 序列索引的初始化。调用方准备好 `std::array<std::int8_t, 65536>`，把它包成 `byte_similarities_span_t`，调 `dna_similarities(span)`。

矩阵第一格：`row = 0`（字节 0）、`column = 0`。`dna_class(0)`：0 不是小写字母，故 `letter = 0`；`"ACGT".find(0)` 返回 `npos`，再 `find('T') = 3`。于是 `first = second = 3`，`first == second` 成立，得 2 分。

再看 `row = 'A'`（65）、`column = 'a'`（97）：两者都经 `dna_class` 折成 `A` 的下标 0，同类，得 2 分——**大小写折叠让两种写法得到同一个分**。

再看 `row = 'A'`(0)、`column = 'G'`(2)：都是偶数，`(0 & 1) == (2 & 1)` 成立，得 1 分（转换）。而 `row = 'A'`(0)、`column = 'C'`(1)：一偶一奇，`(0&1) != (1&1)`，得 0 分（颠换）。

蛋白侧同理但不现算：`protein_similarities` 的 `row = 'W'`、`column = 'W'` 经 `protein_class` 折成 `W` 在下标 17，`blosum62_k[17][17] = 11`——**自匹配的最高分**。

最后看乱码字节 0xFF：`dna_class(0xFF)` 折叠（非小写）后仍是 0xFF，`find` 失败归到 `T` 的下标 3；`protein_class(0xFF)` 归到 `X` 的下标 22。于是「任何一个字节都有一行一列」——矩阵是全定义的，查表永不越界。

再看空位：`protein_gap_k = 7` 与 `dna_gap_k = 2` 不参与这两个填充函数。它们是比对算法在「插入一个空位」时单独扣的分数，与替换矩阵正交。


第五个场景是蛋白对 DNA 的「错配」：把一段蛋白序列喂给 DNA 矩阵。每个蛋白字母（如 `W`）经 `dna_class` 折叠后找不到，归到 `T` 的下标 3；于是这一格恒为 3，与另一侧是什么无关——除非另一侧也是 `T` 或同样归到 `T` 的字节。**用错字母表不会报错，只会得到一串看起来像分数的数字。**

再看一个与 `int8_t` 边界有关的场景：BLOSUM62 的最大分是 `W`-`W` 的 11、最小是终止符对的 −4，DNA 的最大是 2。这些都在 `int8_t` 的 −128..127 里。但若有人把这张矩阵当作通用打分载体、往里塞大于 127 的值，会**静默溢出成负数**——填充函数不做范围检查。

第六个场景是 `dna_complement` 在反向互补上的用法：给定一条序列，逐字节求互补得到另一条链。大写 `A` 得 `T`、小写 `a` 得 `t`——**大小写被保留**，不是统一折成大写。这条与 `dna_class` 的处理不同：后者折成大写再归类，前者保留大小写只换字母。

把七个场景合起来看，矩阵的「全定义」性质是最关键的一条：任何一个字节都有一行一列，任何一对字节都有一个分。这让上层的比对算法完全不需要处理「未知字符」这种情形——它只需要在**空位**上做额外的扣分（那两个 gap 常量），而替换分永远有值。
## 关键取舍

- **摊成 256×256 而不是每次做字母映射。** 查表变成一次乘法定址；代价是 64KB 静态数据与一次编译期全表填充。
- **`int8_t` 而不是浮点。** 分数都是小整数、一字节一个分；代价是分数范围被限制在 −128..127，未来若要支持更大的打分矩阵就得换类型。
- **「找不到」归一到一个合法下标而不是哨兵。** 免除查表后的分支；代价是「乱码字节」与「合法字母」在类空间里不可区分。
- **DNA 分数用最低位现算而不是抄表。** 编码了嘌呤/嘧啶的生物学区分且更紧凑；代价是字母表顺序被硬约束，换顺序必须改表达式。
- **大小写折叠手写 32 差值。** `constexpr` 可求值；代价是不处理非 ASCII 大小写。


这三条合起来的效果是：一条长度为 n 的序列与一条长度为 m 的序列比对，替换分的计算是 n·m 次数组定址，每次一条乘法加一次读。没有分支、没有映射调用、没有类型转换——这正是把「语义」压进「布局」的意义。
## 边界与常见误解

- **矩阵边长是 256，不是字母数。** `alignment_byte_alphabet_k` 是 `1 << 8`；24 与 4 只是字母表长度。
- **找不到字母时返回的是「合法下标」。** `protein_class` 返回 `X` 的位置、`dna_class` 返回 `T` 的位置，都不是 `npos`。
- **DNA 的 1 分是转换、0 分是颠换，不是「有点像」与「完全不像」。** 这条来自嘌呤/嘧啶的奇偶划分。
- **`dna_complement` 对非核苷酸返回 `0`。** 调用方必须自己判断这个 0，而不是把它当成某种有效碱基。
- **两个 gap 常量不参与相似度矩阵。** 它们是比对算法用的独立参数。

- **`std::span` 的长度是 65536，不是 256。** 它是整张矩阵的元素数，不是一行。
- **错配字母表不会报错。** `dna_class` 与 `protein_class` 对任何字节都有返回值，用错只会得到无意义的分数。
- **256×256 里只有 24×24 个不同值。** 其余是同一类的重复复制，空间换的是免除映射分支。
- **填充函数不检查分数范围。** 把超过 `int8_t` 上限的值写进矩阵会静默溢出。
- **`dna_complement` 保留大小写。** `A` 得 `T`、`a` 得 `t`；这与 `dna_class` 折成大写再归类是两套处理。
- **字母表顺序与 BLOSUM62 行列顺序必须一致，源码不断言。** 改顺序而不改表会静默错配。
- **矩阵是全定义的，没有「未知字符」这条分支。** 上层只需处理空位扣分，不必处理未知字母。
## 源码落点

- [矩阵边长与定长视图](/D:/opensource-repos/vector/usearch/include/usearch/sequence/alphabet.hpp#L16-L22)：`1 << 8` 与 `std::span<std::int8_t, 65536>`。
- [蛋白字母表与 BLOSUM62](/D:/opensource-repos/vector/usearch/include/usearch/sequence/alphabet.hpp#L24-L52)：`"ARNDCQEGHILKMFPSTWYVBZX*"` 的顺序注释与 24 行常量表。
- [蛋白类映射与摊平](/D:/opensource-repos/vector/usearch/include/usearch/sequence/alphabet.hpp#L56-L72)：`protein_gap_k = 7`、折大小写的 32 差值、`find('X')` 归一、双层循环写满 65536 格。
- [DNA 字母表与奇偶划分](/D:/opensource-repos/vector/usearch/include/usearch/sequence/alphabet.hpp#L74-L92)：`"ACGT"` 与「嘌呤偶数、嘧啶奇数」的注释、`dna_gap_k = 2`、`first == second / (first&1)==(second&1) / 其余` 的三元链。
- [DNA 互补映射](/D:/opensource-repos/vector/usearch/include/usearch/sequence/alphabet.hpp#L94-L110)：十一个 `case` 与 `default: return 0`、`T` 与 `U` 共用返回值。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/sequence/alphabet.hpp`，本页所有符号的出处。
- [BLOSUM62 替换矩阵（NCBI）](https://ftp.ncbi.nlm.nih.gov/blast/matrices/BLOSUM62)：本页只引用它确认「24 个字母的顺序与分值取自 NCBI 发布版本」这一事实，不复制其说明文字。

## 与主核 / AI 的关系

这是「把领域词汇表编译进内存布局」的一个具体做法：字母表负责语义、字节矩阵负责速度、归一规则负责全定义。需要记住的三条边界是——矩阵边长由字节空间决定而不是字母数、找不到字母返回的是合法下标而非哨兵、以及 DNA 的 0/1/2 分分别对应颠换/转换/同类（顺序与直觉相反）。把最后这条搞反，会让「两个不同碱基」与「两个相同碱基」的排序颠倒，而分数本身仍然「看起来合理」。
