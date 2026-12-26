---
project: typesense
feature: cvt-trie-leaf-partial-prefix
title: "一棵只实现了叶子分支的前缀树：指针低位存类型、一块内存里塞三样东西，以及写与读的完成度并不一致"
page_type: feature
schema_version: 2
refs:
  - path: src/cvt.cpp
    symbols: [CVTrie, add, find]
  - path: include/array_base.h
    symbols: [array_base, in, size_bytes, length_bytes, length, min, max, required_bits, uncompress]
  - path: src/array_base.cpp
    symbols: [array_base, uncompress, getSizeInBytes, getLength, getMin, getMax]
---

# 一棵只实现了叶子分支的前缀树：指针低位存类型、一块内存里塞三样东西，以及写与读的完成度并不一致

## 先讲个场景

压缩整数数组（前缀编码的 ID 列表）需要一个容器。容器有两种典型做法：一是「一个对象持有若干字段」，二是「把元数据与负载拼在同一块连续内存里」。后者省一次分配、少一层间接，代价是所有偏移量都要手算。

同目录下的 `CVTrie`（压缩字典树）走得更远：它连「这是哪种节点」都不愿单独存一个字段，而是**把类型编码进指针的最低位**。这是低层数据结构里常见的做法，好处是节点本身只需要一个指针那么大。

但要读懂这段代码，必须先知道一件事：**`add` 与 `find` 的完成度不一样**。`add` 在空树时完整地造了一个叶子块，非空时的分支只写了一段注释和被注掉的伪代码；`find` 同样只实现了「根是叶子」那一条路径，遇到别的节点类型直接 `break` 到末尾返回空。

## 一句话职责

`CVTrie` 提供两个操作：`add(key, length, value)` 在树里登记一个键值对、`find(key, length)` 按键查回那个值指针。当前的实现只在「树为空」或「当前节点是叶子」时成立——**它是一棵尚未长出内部节点的树**。

同目录的 `array_base` 则是它要服务的另一半：一个把压缩 ID 数组与其元数据放在同一块内存里的基类，三个访问器加上一个 `uncompress`。

## 机制是什么

### 指针低位当标签用

`add` 里造节点的那一行是 `void* node = tag_ptr(value, 0, LEAF);`——把值指针、一个 0 位、以及一个 `LEAF` 标签合成一个指针大小的整数。随后这个 `node` 被 `memcpy` 写入块的前 8 字节。

**为什么要把类型塞进指针低位？** 因为对齐。堆上分配的指针低位本来恒为 0（按 8 或 16 字节对齐访问），于是那几位是「免费」的存储空间。用它们存一个小标签，就省掉了一个单独的类型字段、也省掉了「读类型」的又一次访存。

代价在可移植性上：这套做法依赖对齐保证，且要求标签位数不超过对齐位。一旦把指针序列化到磁盘或以非对齐方式使用，标签就会与真实地址冲突。

`find` 里对应的是 `uint8_t node_type = get_node_type(curr);` 与 `if (node_type == LEAF)`——**读标签也是一次位运算**，没有额外的分支或表查找。

<figure class="wiki-viz" data-viz="typesense-f34-cvt-two-paths" data-kind="layer-graph" data-title="写入与查找两条路径的完成度"></figure>

### 一个叶子块里塞三样东西

空树分支里 `new uint8_t[8 + 1 + length]` 一次分配出三段的连续空间，然后三次 `memcpy` 依次填：

```
std::memcpy(block, &node, sizeof(void*));              // 0..8   指针（含标签）
std::memcpy(block+sizeof(void*), &length, 1);          // 8..9   键长（1 字节）
std::memcpy(block+sizeof(void*)+1, key, length);       // 9..    键的字节
```

**偏移量全部写成 `sizeof(void*)` 加常数**，而不是硬编码 8。这条写法让同一份代码在 32 位与 64 位平台上都正确——`block + sizeof(void*)` 会自动变成 +4。

键长只有 1 字节，即上限 255。注释里给的例子是 `[0|PTRLEAF][3][f][o][o]`——第一个方括号是「带标签的指针」，第二个是长度 3，后面三个字节是键 `foo`。

`find` 读这三段时用的是同一组偏移：`*(uint8_t*)(root+sizeof(void*))` 取长度、`root + sizeof(void*) + 1 + i` 逐字节取键。**写入与读取共享同一套布局公式**，这是它能工作的唯一理由——两处若有一处偏移写错，读出来的就是垃圾。

<figure class="wiki-viz" data-viz="typesense-f34-cvt-leaf-layout" data-kind="matrix-grid" data-title="叶子块的三段与长度位"></figure>


把两段实现放在一起看，真正的机制只有一句话：**用一块连续内存承载一个节点**。类型靠指针低位、长度靠第 9 个字节、键靠后续字节——三个信息挤在同一段分配里，读的时候全靠同一套偏移公式。

值得注意的是 `find` 里那个 `while(true)` 只有一个迭代分支和一个 `break`。**这层循环当前不循环**——它为将来沿路径下降留了形状，但此刻它只是一次判断的包装。
## 数据结构长什么样

### `CVTrie` 只有一个字段，`array_base` 有六个

| 类型 | 字段 | 说明 |
|---|---|---|
| `CVTrie` | `root` | 指向根块的 `uint8_t*`，空树时为 `nullptr` |
| `array_base` | `in: uint8_t*` | 元数据 + 负载的连续块 |
| `array_base` | `size_bytes` | 已分配大小 |
| `array_base` | `length_bytes` | 实际使用大小 |
| `array_base` | `length` | 元素个数 |
| `array_base` | `min` / `max` | 元素最小值与最大值 |

`array_base` 的两个初值很值得看：`min = std::numeric_limits<uint32_t>::max()`、`max = std::numeric_limits<uint32_t>::min()`。**最小值从「最大可能值」起、最大值从「最小可能值」起**——这样第一次插入任何元素时，`min` 必然被压小、`max` 必然被抬高，不需要额外的「是否为空」判断。

构造函数是 `explicit array_base(const uint32_t n=2)`：默认容量 2 个元素、`size_bytes = METADATA_OVERHEAD + n * FOR_ELE_SIZE`（5 字节元数据 + 每元素 4 字节），然后 `malloc` 并 `memset` 清零。**`explicit` 修饰单参构造**，避免 `array_base a = 2;` 这种隐式转换。

`required_bits(v)` 用 `32 - __builtin_clz(v)` 算「表示 v 需要多少位」，并对 `v == 0` 特判返回 0——因为 `__builtin_clz(0)` 是未定义行为。

<figure class="wiki-viz" data-viz="typesense-f34-cvt-array-meta" data-kind="state-diff" data-title="两个类型的字段与两个哨兵初值"></figure>


### 为什么叶子块不单独定义一个结构体

把「指针 + 长度 + 键」写成一个 `struct` 再加 `malloc`，会让编译期算出对齐与填充，可能比手工布局更大——`struct` 里的 `void*` 之后、`uint8_t` 之前通常会有填充。**手工布局的收益就是把这些填充挤掉**，让一个叶子恰好是 `8 + 1 + 键长` 字节。

代价是所有读偏移都靠人算，没有编译期检查。`find` 里那三个 `root + sizeof(void*) + 1 + i` 一旦与 `add` 里的不一致，编译器不会报错。

`array_base` 的 `in` 字段是 `uint8_t*` 而不是 `uint32_t*`——**用字节指针承载整块内存**，于是元数据（5 字节常数）与元素（4 字节整数）可以混在同一段分配里。若用 `uint32_t*`，那 5 字节元数据就要单独对齐，反而浪费。

`size_bytes`、`length_bytes`、`length` 三个字段的分工：第一个是「分配了多少」，第二个是「编码后实际用了多少」，第三个是「解压后有多少元素」。**三者不是同一个量**，压缩率越高，第二个与第三个的差距越大。

三个访问器 `getSizeInBytes`、`getLength`、`getMin`、`getMax` 里只有 `getLength` 是 `const` 成员函数，其余三个**没有标 `const`**——于是即便只是想读一下大小，也得持有一个非 const 的 `array_base`。这不是语义上的必要，而是签名写法上的遗漏，但它会影响调用方能否在 const 上下文里读这些值。

`CVTrie` 没有构造函数也没有析构函数——**空树与有树之间没有过渡**，也没有任何释放路径。这意味着当前这个类只要用一次就会泄漏那 12 字节块。对一段「只实现了叶子」的代码来说，这也是未完成的一部分。

`array_base` 则规范地成对写了构造与析构：构造里 `malloc` 并 `memset`，析构里 `free` 并把指针置 `nullptr`。**置空这一步是对二次释放的防御**，虽然 `free(nullptr)` 本身是合法的，但置空能让「用完的指针」在调试时一眼看出。
## 怎么实现的

### `add` 的非空分支是一段注释与被注掉的伪代码

```
uint8_t node_type = get_node_type(root);
if(node_type == LEAF) {
    // Compare new key with child key to identify common prefix
    // e.g. welcome vs welding (or) we vs welcome (or) welcome vs foobar
}

/*size_t num_siblings = 1;
size_t key_index = 0;
while(true) { ... }*/

return true;
```

**判了类型、写了意图注释、然后什么都不做地返回 `true`。** 那段被注释掉的伪代码说明了设计意图（按兄弟数遍历、按 `key_index` 推进），但它没有生效。

这意味着：若同一个 `CVTrie` 上第二次调 `add`，键并不会真的被加进去，但函数返回 `true`——**调用方会以为成功**。这是一个「返回值和实际行为不一致」的陷阱，而它在一段尚未完成的实现里是意料之中的。

`find` 的结构对称：先 `memcpy(&curr, root, sizeof curr)` 把带标签的指针读出来，再 `get_node_type(curr)`；是叶子就比对、不是就 `break`。**那个 `break` 出现在 `while(true)` 里面**，于是非叶子类型直接跳出循环落到 `return nullptr`。

`find` 的长度检查是 `if(key_index+key_len != length)`——**用「当前位置 + 叶子键长 == 查询键长」这一条代替了「查询键长等于叶子键长」**。在 `key_index` 恒为 0 的当前实现里两者等价；若未来接上内部节点（沿路径推进 `key_index`），这条表达式正好是「剩余长度与叶子键长匹配」的正确形式。**这是为未来留的形状。**

### `array_base::uncompress` 的输出长度可以大于自身长度

```
uint32_t actual_len = std::max(len, length);
uint32_t *out = new uint32_t[actual_len];
for_uncompress(in, out, length);
return out;
```

默认参数 `len=0`，于是 `actual_len` 取 `length`——输出正好是元素个数。若调用方传入一个更大的 `len`，会分配更大的缓冲，但**只解压 `length` 个元素**，多出来的位置没有写入。**「你要求更大我就给更大」而不做填充**，多出来的部分是未初始化内存。

这条设计是为「调用方已有更大缓冲、想复用同一块内存」的场景准备的；若调用方误以为多出来的位置被填了零，就会读到未初始化内存。

<figure class="wiki-viz" data-viz="typesense-f34-cvt-required-bits" data-kind="flow-chart" data-title="三个访问器与一次位数计算"></figure>


两个文件的实现风格差别很大：`cvt.cpp` 全靠手算偏移与位运算，`array_base.cpp` 则简单到只有几行访问器。**复杂度与「这块内存里塞了几样东西」成正比**——塞得越多，读的时候要算得越多。
## 一次操作里数据怎么变

设空 `CVTrie`，调 `add("foo", 3, some_value)`。

`root == nullptr` 成立：分配 `8 + 1 + 3 = 12` 字节。`tag_ptr(some_value, 0, LEAF)` 得到带标签的指针，写入块的前 8 字节；`length = 3` 写入第 9 字节；`"foo"` 三字节写入第 10 到 12 字节。`root = block`，返回 `true`。

调 `find("foo", 3)`：`memcpy(&curr, root, 8)` 读出带标签的指针，`get_node_type` 得到 `LEAF`。`key_len = 3`，`0 + 3 == 3` 成立。逐字节比对 `f`、`o`、`o` 全等，于是 `get_ptr(curr)` 返回原值指针。

调 `find("foobar", 6)`：`key_len = 3`，`0 + 3 != 6`，立刻返回 `nullptr`。**长度检查在逐字节比较之前**，省掉三次无用比对。

再调 `add("bar", 3, other_value)`：`root` 非空，`node_type == LEAF` 成立，进入那个只有注释的分支，然后 `return true`。**`"bar"` 没有被加入，也没有被拒绝。** 之后 `find("bar", 3)` 会把查询键与叶子的 `"foo"` 逐字节比，第一个字节就不等，返回 `nullptr`。

再看 `array_base` 一侧：构造默认容量 2，`size_bytes = 5 + 8 = 13`、`malloc(13)`、`memset` 全零。此时 `length = 0`、`min` 是 `UINT32_MAX`、`max` 是 0。调 `uncompress()`：`actual_len = max(0, 0) = 0`，`new uint32_t[0]` 返回一个合法指针，`for_uncompress` 循环零次，返回这个空数组。**长度为 0 时也分配**，调用方必须自己释放。


第六个场景是 `find` 的「值指针带标签」：返回前要 `get_ptr(curr)` 把低位的类型标签剥掉。若直接返回 `curr`，调用方拿到的是一个**低位置位的地址**——它看起来像个指针，解引用却会崩溃或读到错位数据。这条剥离是唯一一处把标签去掉的地方。

第七个场景是 `required_bits` 的应用：`32 - __builtin_clz(v)` 对 `v = 1` 得 1、对 `v = 255` 得 8、对 `v = 65536` 得 17。**对 `v == 0` 必须特判**，因为 `__builtin_clz(0)` 在未定义行为上——实现里用三元表达式返回 0，绕过了这个坑。

第八个场景是「键长为零」：`add("", 0, v)` 会分配 `8 + 1 + 0 = 9` 字节，长度位写 0、键一个字节都不写。`find("", 0)` 里 `0 + 0 == 0` 成立，逐字节循环零次，于是**空键能正确命中**。这条边界由「长度相等才继续」的判据自然覆盖，不需要单独分支。

第九个场景是 `uncompress` 的调用方若传了一个比自身长度更小的 `len`：`std::max(len, length)` 会让实际分配仍按自身长度走，**传入更小的值不起作用**。也就是说这个参数只能放大不能缩小，语义上它不是「要多少」而是「至少给多少」。

第十个场景是「同一树上的第二次 `add` 之后再 `find` 原来那个键」：`find("foo", 3)` 仍然能命中——因为根块没被改动。**非空分支不做事这一点反而是无害的**，它既没破坏已有叶子，也没制造新叶子。
## 关键取舍

- **类型标签塞进指针低位。** 节点只需一个指针大小；代价是依赖对齐保证，且不可直接序列化。
- **叶子块一次分配、三段手算偏移。** 少一次分配、少一层间接；代价是任何一处偏移写错都读不出数据。
- **偏移写成 `sizeof(void*)` 加常数。** 32/64 位通用；代价是读代码时要心算。
- **`find` 的长度判据写成「已达长度 + 叶子键长 == 查询键长」。** 当前等价于简单比较，但为将来接内部节点留了正确形状。
- **`uncompress` 允许输出长度大于自身长度。** 支持复用更大缓冲；代价是多出来的位置未初始化。


五条取舍里最需要记住的是「完成度不一致」这一条：`add` 与 `find` 都只实现了叶子分支，于是这个类当前的行为等价于「一个只能存一个键值对的容器」。把它当成可用的前缀树会得到错误结论。
## 边界与常见误解

- **`add` 在非空树上返回 `true` 但没做任何事。** 非空分支只有注释与被注掉的伪代码。
- **`find` 只实现叶子分支。** 遇到别的节点类型会跳出循环返回空。
- **键长上限 255。** 长度字段只有 1 字节。
- **`uncompress` 长度大于自身长度时多出来的位置未初始化。** 只解压 `length` 个元素。
- **`min` 与 `max` 的初值是反的。** 最小值从最大可能值起、最大值从最小可能值起，靠第一次插入纠正。
- **`array_base` 的构造是 `explicit`。** 单个整数参数不能隐式转成对象。

- **返回前必须剥掉类型标签。** 直接把带标签的指针交出去会得到非法地址。
- **手工布局省掉的是结构体填充。** 一个叶子恰好 `8 + 1 + 键长` 字节，没有对齐填充。
- **`in` 是字节指针。** 元数据与元素共用一段分配，靠字节指针承载。
- **`required_bits(0)` 必须特判。** `__builtin_clz(0)` 是未定义行为，实现用三元表达式返回 0。
- **空键合法。** 长度 0 时分配 9 字节、比对循环零次，`find` 能命中。
- **四个访问器里只有 `getLength` 是 const。** 其余三个缺 `const`，影响 const 上下文里的可读性。
- **`CVTrie` 没有析构，用一次就泄漏。** 那 12 字节块没有任何释放路径。
- **`uncompress` 的 `len` 只能放大不能缩小。** 语义是「至少给多少」，传更小的值无效果。
## 源码落点

- [空树时造叶子块](/D:/opensource-repos/search/typesense/src/cvt.cpp#L6-L20)：`new uint8_t[8 + 1 + length]`、`tag_ptr`、三次 `memcpy` 与注释里的 `[0|PTRLEAF][3][f][o][o]`。
- [非空分支的待办](/D:/opensource-repos/search/typesense/src/cvt.cpp#L22-L42)：`get_node_type` 判叶子、意图注释、被注释掉的 `num_siblings` 循环、无条件 `return true`。
- [查询路径](/D:/opensource-repos/search/typesense/src/cvt.cpp#L45-L70)：`memcpy(&curr, root, ...)`、`key_index+key_len != length` 的判据、逐字节比较、非叶子 `break`。
- [压缩数组基类的字段与初值](/D:/opensource-repos/search/typesense/include/array_base.h#L12-L43)：`min`/`max` 的反向初值、`explicit` 构造、`METADATA_OVERHEAD + n * FOR_ELE_SIZE`、`required_bits` 的零特判。
- [`uncompress` 与三个访问器](/D:/opensource-repos/search/typesense/src/array_base.cpp#L3-L25)：`std::max(len, length)` 与只解压 `length` 个元素。

## 参考

- [Typesense 源码仓库](https://github.com/typesense/typesense)：`src/cvt.cpp`、`include/array_base.h` 与 `src/array_base.cpp`，本页所有符号的出处。
- [Lemire 的 SIMD 交集实现](https://github.com/lemire/SIMDCompressionAndIntersection)：本仓库有序 uint32 集合运算的出处，本页只引它说明该系列算法在仓内的来源。

## 与主核 / AI 的关系

这是「把元数据与负载塞进同一块内存」的一个具体做法：类型进指针低位、键长与键进同一块连续空间、偏移量用 `sizeof` 表达。需要记住的三条边界是——`add` 在非空树上返回成功但什么都不做、`find` 只实现了叶子分支、以及 `uncompress` 的输出长度可以大于自身长度而多出来的位置未初始化。把第一条忽略，会在「加了第二个键」之后仍以为数据在，然后查不到却不知道为什么。
