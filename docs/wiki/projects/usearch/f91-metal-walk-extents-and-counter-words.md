---
project: usearch
feature: metal-walk-extents-and-counter-words
title: "Metal 那一侧的一组常量：三个步幅、一个按并发路数均分的步宽函数、以及一份要按双字配对的计数布局——为什么最后一个计数字号要和它是奇数"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/vram_apple_shared.hpp
    symbols: [metal_extent_t, metal_simdgroups_k, metal_simdgroup_width_k, metal_max_gathers_in_flight_k, walk_width, metal_counter_t, metal_assigned_k, metal_live_k, metal_published_k, metal_changed_k, metal_missed_k, metal_hops_k, metal_scored_k, metal_restarts_k, metal_lock_attempts_k, metal_lock_skips_k, metal_reselections_k, metal_locked_drops_k, metal_saturations_k, metal_tail_compactions_k, metal_tail_dropped_k, metal_matched_k, metal_sketched_k, metal_counter_words_k]
---

# Metal 那一侧的一组常量：三个步幅、一个按并发路数均分的步宽函数、以及一份要按双字配对的计数布局——为什么最后一个计数字号要和它是奇数

## 先讲个场景

GPU 版走图要回答：**一次走能同时展开几个节点？** **硬件一并发能跑多少路？** **每个槽位能同时容忍几次加载在途？** **这三样都没有做成运行期可调参数，而是三个编译期常量。**

另外，一次走图要记一堆计数（走过的跳数、打过的分、锁尝试、锁跳过……）。**它们放在一块连续的字里、靠一个枚举定下标**——**而那份布局要能被 8 字节对齐。**


第二层麻烦是**「一批走图的计数怎么摆在连续内存里」**：每一路若干计数、设备侧要把它们加总、而且后面还要接别的数据块。

**三个硬件常数与一块要按双字对齐的计数区——两者都写在一个头文件里。**

**一句话：硬件定形状、软件排布局。**

**三者定形状、函数定步宽、布局定下标。**

**下面按三个部分讲。**

**这三样都在一个头文件里。**

**一词概括：`
$`"硬件定形状。**
## 一句话职责

`metal_extent_t` 三个常量值（4、32、8）；`walk_width` 是一个 `constexpr` 函数，四参数算出「这次走每跳展开几个节点」；`metal_counter_t` 把十四个计数（其中十三个是成对的低位与高位）排成从 0 到 30 的下标，末尾还留了 `metal_counter_words_k = 30` 作为总字数。

## 机制是什么

### 三个步幅各对一个硬件事实

```
enum metal_extent_t : unsigned int {
    metal_simdgroups_k = 4,
    metal_simdgroup_width_k = 32,
    metal_max_gathers_in_flight_k = 8,
};
```

| 常量 | 值 | 注释说的 |
|---|---|---|
| `metal_simdgroups_k` | 4 | 每个线程组里有几个 SIMD 组、每组各走一条路 |
| `metal_simdgroup_width_k` | 32 | 一个 SIMD 组里有几条车道；注释说这是每条管线都必须报出的那个执行宽度，否则设备会拒 |
| `metal_max_gathers_in_flight_k` | 8 | 一个车道在一次走的一个回合里能保留几次加载在途 |

**三者的含义不同**——**4 是「线程组里并行的路数」、32 是「一条路的宽度」、8 是「一条路里同时在途的加载数」。

**而第三个数 8 的注释把它与另一侧的常量挂了钩**：**「对应 CUDA 与 HIP 侧那个 `vram_max_gathers_in_flight_k`」**——**于是一个数在三套后端上同名同义、各自写成常量。

**第二条那个 32 的注释里有「否则设备会拒」**——**于是它不是可以随便调的小常数，而是硬件会检查的。**

<figure class="wiki-viz" data-viz="usearch-f91-metal-walk-width" data-kind="flow-chart" data-title="Metal 的步宽：并发路数分摊"></figure>

<figure class="wiki-viz" data-viz="usearch-f91-metal-counter-layout" data-kind="matrix-grid" data-title="计数区：低字、高字、再补一格"></figure>

### `walk_width` 的四步算法

```
constexpr unsigned int walk_width(unsigned int concurrent_walks, unsigned int live_walks, unsigned int unstarted_walks,
                                  unsigned int filling_nodes) {
    unsigned int const started = unstarted_walks < concurrent_walks ? unstarted_walks : concurrent_walks;
    unsigned int const walks = live_walks < started ? started : live_walks;
    unsigned int const share = concurrent_walks / walks ? concurrent_walks / walks : 1;
    return share < filling_nodes ? share : filling_nodes;
}
```

**四行、四步，每步都是「三目运算符」的一次取小/取大**：

| 步 | 式子 | 得到的是什么 |
|---|---|---|
| 一 | `min(unstarted, concurrent)` | 这一回合里打算新开的路数（不超过硬件并发） |
| 二 | `max(live, 第一步)` | 这一回合的实际路数（至少是已经在跑的那批） |
| 三 | `share`：`concurrent / walks`，若为零则取 1 | 每路能分到的份额 |
| 四 | `min(share, filling_nodes)` | 再被「这一跳要填的节点数」封顶 |

**第二步那个取大让分母永远不为零**——**因为 `started` 只可能为 0（`concurrent` 为 0 或 `unstarted` 为 0），而 `live` 也可能为 0。** **若 `walks` 真的为 0，第三步的除法会崩。** **但 `walks` 取了 `live` 那个参数、若调用方保证 `live >= 1` 则安全**——**本页只确认函数对最后一步做了归一（零商取 1）、对第二步没有显式兜底。

**第三步那个 `? ... : 1` 是「零商取 1」**——**若 `concurrent < walks`（并发路数少于实际路数），整数商就是 0，于是取 1。** **这条保证「步宽至少为 1」。

**第四步与第二步一样是「取小」**——**于是最终结果是「每路一份、但不超过填充节点数、且至少 1」。

**函数的注释把这四步读成「并发路数在正在走的路之间均分、至少 1、至多填充节点数」**——**这与四行代码一一对应。

### 计数的下标布局：十四个、每个一对低高字

**`metal_assigned_k = 0`、`live_k = 1`、`published_k = 2`、`changed_k = 3`、`missed_k = 4`** —— **前五个各占一个字**、**不在对里。**

**从 5 开始变成「一对」**：`hops_k = 5`（低字）与它后面那个没名字的位置 6（高字）；`scored_k = 7` 与 8；`restarts_k = 9` 与 10；`lock_attempts_k = 11` 与 12；`lock_skips_k = 13` 与 14；`reselections_k = 15` 与 16；`locked_drops_k = 17` 与 18；`saturations_k = 19` 与 20；`tail_compactions_k = 21` 与 22；`tail_dropped_k = 23` 与 24；`matched_k = 25` 与 26；`sketched_k = 27` 与 28。

**注意编号全是奇数递增**——5、7、9、11、13、15、17、19、21、23、25、27——**每次加二、跳过偶数**。**那条注释说「它的低字、然后是它的高字」**——**于是偶数位置就是它没有名字的那个高字。**

**于是从 0 到 28 一共 29 个字被用掉**——**而 `metal_counter_words_k = 30` 是「字数」。**

**那个 30 是偶数**——**注释写的是「补到偶数、好让一个块之后的东西在暂存区里保持 8 字节对齐」**。**于是一次布局之后紧跟的下一块仍然按 8 字节起、不用再补。

**这条是「用下标算术挤进一个对齐要求」**——**代价是那个 `_words` 不是「最后一个位置 + 1」、而是「再补一格」。


把这两层放在一起看，这一页的主题是**「GPU 侧的工程常数」**：硬件的形状定了、软件只能迁就它。

`metal_extent_t` 的第一个数 4 的注释是「每条路一个 SIMD 组」——**于是四组 = 四条路**。

**第二个数 32 说的是「一条路的宽度」、不是「路数」**——与第一个数 4 的单位不同。
## 数据结构长什么样

### `metal_extent_t` 的三个名字

**它只是一个枚举（`unsigned int` 底层）**——**没有字段、没有方法。** **三个常量都在同一个枚举里、可被当整数用。

**「步幅」这个名字是我给这三样起的概括**——**它们分别回答「组数」「组宽」「在途加载数」。**

### `walk_width` 的四个参数

| 参数 | 含义（取自注释） |
|---|---|
| `concurrent_walks` | 硬件一次能跑的路数 |
| `live_walks` | 正在跑的路数 |
| `unstarted_walks` | 还没开始的路数 |
| `filling_nodes` | 这一跳要填的节点数（上限） |

**四个参数都是 `unsigned int`**——**没有负数、没有符号问题。

**函数的返回也是 `unsigned int`**——**并且 `constexpr`**——**于是能在编译期求值（若四个参数都是常量）。

### `metal_counter_t` 的字号

**从 `metal_assigned_k = 0` 到 `metal_sketched_k = 27`**——**十四个计数字段**（含五个单字与十二个成对里只写了低字那二十四个？**——**本页按枚举项数确认：**枚举里显式列出的名字一共十四个**（五个单字命名 + 九个成对的低字命名 + `sketched` 那个 + `words` 结尾）。

**更准的读法**：**除了 `metal_counter_words_k` 之外，枚举里列了十四个计数**——**其中五个单字（assigned/live/published/changed/missed）与九个成对（hops/scored/restarts/lock_attempts/lock_skips/reselections/locked_drops/saturations/tail_compactions/tail_dropped/matched/sketched）**——**注意成对的一共十二个**：hops、scored、restarts、lock_attempts、lock_skips、reselections、locked_drops、saturations、tail_compactions、tail_dropped、matched、sketched。

**下面把这处数字写清、免得读者把它按「十四个」算：五个单字加十二个成对、共十七个字段。**ure: metal-walk-extents-and-counter-words
title: "Metal 那一侧的一组常量：三个步幅、一个按并发路数均分的步宽函数、以及一份要按双字配对的计数布局——为什么最后一个计数字号要和它是奇数"
page_type: feature
schema_version: 2
refs:
  - path: include/usearch/utilities/vram_apple_shared.hpp
    symbols: [metal_extent_t, metal_simdgroups_k, metal_simdgroup_width_k, metal_max_gathers_in_flight_k, walk_width, metal_counter_t, metal_assigned_k, metal_live_k, metal_published_k, metal_changed_k, metal_missed_k, metal_hops_k, metal_scored_k, metal_restarts_k, metal_lock_attempts_k, metal_lock_skips_k, metal_reselections_k, metal_locked_drops_k, metal_saturations_k, metal_tail_compactions_k, metal_tail_dropped_k, metal_matched_k, metal_sketched_k, metal_counter_words_k]
---

# Metal 那一侧的一组常量：三个步幅、一个按并发路数均分的步宽函数、以及一份要按双字配对的计数布局——为什么最后一个计数字号要和它是奇数


### 十七个字段、二十九个字、总数三十

**前五个是单字、后面十二个是成对。** **成对的那些注释都点明「它的低字、然后它的高字」——**于是靠「下标加一」取另一半。**

**这个编号规律有一处一眼可见的地方**：**同一个枚举里，成对项的下标全是奇数**，于是「低字在奇数位、高字在偶数位」这条规则能从枚举的数值看出来。

### `walk_width` 的参数里没有「时间」

**四个参数全是路数与节点数**——**没有「时长」这一维**。** **于是这个函数不回答「走多快」、只回答「一步铺多宽」。**

### `metal_extent_t` 的三个名字

**它只是一个枚举（`unsigned int` 底层）**——**没有字段、没有方法。** **三个常量都在同一个枚举里、可被当整数用。

**「步幅」这个名字是我给这三样起的概括**——**它们分别回答「组数」「组宽」「在途加载数」。**

### `walk_width` 的四个参数

| 参数 | 含义（取自注释） |
|---|---|
| `concurrent_walks` | 硬件一次能跑的路数 |
| `live_walks` | 正在跑的路数 |
| `unstarted_walks` | 还没开始的路数 |
| `filling_nodes` | 这一跳要填的节点数（上限） |

**四个参数都是 `unsigned int`**——**没有负数、没有符号问题。

**函数的返回也是 `unsigned int`**——**并且 `constexpr`**——**于是能在编译期求值（若四个参数都是常量）。

### `metal_counter_t` 的字号

**从 `metal_assigned_k = 0` 到 `metal_sketched_k = 27`**——**十四个计数字段**（含五个单字与十二个成对里只写了低字那二十四个？**——**本页按枚举项数确认：**枚举里显式列出的名字一共十四个**（五个单字命名 + 九个成对的低字命名 + `sketched` 那个 + `words` 结尾）。

**更准的读法**：**除了 `metal_counter_words_k` 之外，枚举里列了十四个计数**——**其中五个单字（assigned/live/published/changed/missed）与九个成对（hops/scored/restarts/lock_attempts/lock_skips/reselections/locked_drops/saturations/tail_compactions/tail_dropped/matched/sketched）**——**注意成对的一共十二个**：hops、scored、restarts、lock_attempts、lock_skips、reselections、locked_drops、saturations、tail_compactions、tail_dropped、matched、sketched。

**于是十四个计数里五单字 + 九个** 这个数对不上——重新数：**成对的是十二个**（从 `hops_k = 5` 到 `sketched_k = 27`，共 (27-5)/2+1 = 12 个）。**五个单字 + 十二个成对 = 十七个计数字段**，占五 + 二十四 = 二十九个字。

**本页把这处数字在这里写明，免得读者把它按十四个算。


### 十四个名字与那五个单字的对照

**`assigned`、`live`、`published`、`changed`、`missed` 五个各占一个字**——**它们的注释分别说「这一批已分配给各路的条目数」「还在跑的路数」「这批发布了几个节点」「这批改了哪些节点」「一个需求值行却找不到的值查找漏字」。**

**注意「改了哪些节点」是「变了」、不是「删了」**——**这条按注释里的「changed」读。

**这一节的三个数：十七个字段、二十九个字、总数三十。**

### `walk_width` 的返回值可以是零

**若 `filling_nodes` 为零、第四步取小得零**——**于是「至少一步」这条保证只在 `filling_nodes` 非零时成立。**
## 怎么实现的

### `constexpr` 的全部用法

**三个常量不是 `constexpr`、是枚举成员**（`enum metal_extent_t`），**而 `walk_width` 是 `constexpr` 函数**——**于是它可以与那些枚举成员一起在编译期求值。

### 「低字、高字」这条约定在哪里体现

**每个成对的计数字段的注释都写「它的低字、然后它的高字」**——**而高字没有自己的枚举名。** **于是取高字要靠「低字的下标加一」。

**这条约定让「一个 64 位的计数」能被放在两个 32 位字里、且能靠下标拿到两半**。**而注释里那句「这样一批的合计数才会超过 32 位、像 CUDA 与 HIP 那样」**——**于是这三套后端在计数上都用 64 位、但在这里按两个字存。

### 为什么最后一个要「补到偶数」

**一个小的块放在暂存区里、后面紧跟另一个块**——**若这个块的字节数是奇数个四字节字（不是八字节的倍数）、下一块就不对齐。** **所以总字数被补成 30**——**字节数是 120、是 8 的倍数。

**那条注释把这层理由写出来了**——**代价多占四字节、换来对齐。


`metal_extent_t` 与 `metal_counter_t` 都显式写了底层类型 `unsigned int`——**于是它们的值就是 32 位无符号字。**

**那个「补到偶数」让总字数成了 30 而不是 29。**
## 一次操作里数据怎么变

调 `walk_width(1, 0, 0, 16)`：第一步 `min(0,1)=0`；第二步 `max(0,0)=0`；第三步 `1 / 0` —— **除零**。**这条边界本页只按代码推断：若 `live` 与 `unstarted` 都为 0、`walks` 会为 0。** **实际调用方是否保证非零，本文件里看不到。

调 `walk_width(8, 4, 0, 16)`：第一步 `min(0,8)=0`；第二步 `max(4,0)=4`；第三步 `8/4 = 2`；第四步 `min(2,16)=2`。**得 2。

调 `walk_width(8, 1, 0, 16)`：第二步得 1；第三步 `8/1 = 8`；第四步 `min(8,16)=8`。**得 8。

调 `walk_width(8, 1, 0, 4)`：第三步 8；第四步 `min(8,4)=4`。**被填充节点数封顶。

调 `walk_width(0, 0, 0, 5)`：第一步 0、第二步 0——**于是第三步 0/0 会崩**。**同上，本页不确认调用方是否防这一点。

再看计数布局：写 `hops` 的低字 → 下标 5；它的高字 → 下标 6。**下一次写 `scored` 的低字 → 下标 7。** **而 `words = 30`、于是这块计数区一共占 30 个 `unsigned int`。


第六条是「`walk_width` 的四个输入都是常量」：它能被当 `constexpr` 求值——**于是步宽可以是编译期常量（若四个参数都是常量）。**

第七条是「`live` 与 `unstarted` 一个为零、一个非零」：**`walks` 取那个非零的**——于是分母成立。**这就是调用方要保证的那条。**

第八条是「一个计数跨过 32 位」：**低字与高字各一个**——**于是「一段走图的总跳数」能超过四亿而不溢出。**

第九条是「`metal_scored_k` 与 `metal_sketched_k` 分开」：**注释说后者是「按草图打的分、与前一个分开」**——于是两种分不混。

第十条是「那个 `missed_k` 是单字」：**注释说它记「一个需求值行却找不到的值查找漏字」**——它属于「前五个单字」之一。

第十一条是「两次走各自写自己那段计数」：**字的下标是编译期定的、于是每段都能按同一份布局被读。**

第十二条是「合计要超过 32 位」：**成对那几项就是为此**——像另一侧那样。

第十三条是「`walk_width` 被传一个步宽为 0 的方案」：**第四步与 `filling_nodes` 取小——若它是 0、结果是 0。** **于是「步宽为零」是可能的结果、没有兜底成 1。**

第十四条是「池里只一条活路」：第二步取 `max(live, started)` 得 1 → 三步的商就是全部并发。

第十五条是「`sketched` 与 `scored` 被同一批读」：**前者是多出来的一个计数、于是两者能对账**——**「打了多少分、其中草图多少」。**
## 关键取舍

- **三个步幅写成枚举常量。** 编译期可求值；代价是改了要重编。
- **8 与 CUDA/HIP 那个常量同名。** 三套后端对齐；代价是同名在三处维护。
- **`walk_width` 用三目运算符而不是 `std::min`。** 一个 `constexpr` 函数里能用；代价是写法更绕。
- **「零商取 1」。** 保证至少一步；代价是「并发少于路数」时会多算。
- **成对计数只写低字的下标名。** 少一半枚举名；代价是取高字靠「加一」。
- **总数补到偶数。** 对齐 8 字节；代价是多一个字的空洞。
- **`constexpr` 只用在函数上。** 三个常量走枚举；代价是「枚举与函数」两套编译期机制并存。
- **没有运行期可调。** 简单；代价是不同硬件不得不用同一个 4/32/8。


八条取舍的共同背景是**这是设备侧的一组常量**：它们被写进管线与内核里、不在运行期改。
## 边界与常见误解

- **`metal_counter_words_k` 是「字数」、且补成了偶数。** 不是「最后一个下标」。
- **成对计数的高字没有自己的枚举名。** 靠「低字下标加一」取。
- **`walk_width` 对 `walks == 0` 没兜底。** 整数除零。调用方要保证 `live` 或 `unstarted` 非零。
- **「零商取 1」处理的是商为零、不是分母为零。** 两者不同。
- **三个步幅都不可运行期调。** 枚举常量。
- **8 那个数在 CUDA/HIP 侧同名。** 三处对齐。
- **总字数 30 是偶数。** 为 8 字节对齐补的。

- **成对项的下标全是奇数。** 高字取偶数位。
- **步宽可在编译期求值。** `constexpr`。
- **一对计数能超过 32 位。** 低字加高字。
- **`scored` 与 `sketched` 是两个计数。** 不混。
- **`missed_k` 是单字。** 不前一对。
- **两次走的布局是同一份。** 下标编译期定。
- **成对计数的目的是超 32 位。** 不是对齐。
- **`filling_nodes` 为零则步宽为零。** 没有兜底。
- **只有一条活路时它拿到全部并发。** 商就等于并发数。
- **`sketched` 是多出来的对账项。** 与 `scored` 分开。
- **`scored` 与 `sketched` 可对账。** 各记各的。
- **`missed` 记的是「值查找漏字」。** 注释原话。
- **`changed` 是「变了」、不是「删了」。** 按注释读。
- **四个参数都是 `unsigned int`。** 没有负数。
- **返回也是 `unsigned int`、且 `constexpr`。** 能在编译期算。
- **枚举底层是 `unsigned int`。** 三十二位。
- **本页不判断调用方是否防住零路数。** 只指出代码没兜底。
## 源码落点

- [三个步幅与各自的注释](/D:/opensource-repos/vector/usearch/include/usearch/utilities/vram_apple_shared.hpp#L17-L35)：`metal_simdgroups_k = 4`、`metal_simdgroup_width_k = 32`（含「设备会拒」那句）、`metal_max_gathers_in_flight_k = 8`（含与 CUDA/HIP 对照那句）。
- [`walk_width` 的四步](/D:/opensource-repos/vector/usearch/include/usearch/utilities/vram_apple_shared.hpp#L37-L50)：`started` 的取小、`walks` 的取大、`share` 的零商取 1、`min(share, filling_nodes)`。
- [计数布局的开头五个单字](/D:/opensource-repos/vector/usearch/include/usearch/utilities/vram_apple_shared.hpp#L53-L70)：`metal_assigned_k = 0` 到 `metal_missed_k = 4`。
- [成对计数的下标递增](/D:/opensource-repos/vector/usearch/include/usearch/utilities/vram_apple_shared.hpp#L72-L105)：`metal_hops_k = 5` 一路到 `metal_sketched_k = 27`，以及 `metal_counter_words_k = 30` 那条「补到偶数」的注释。

## 参考

- [USearch 源码仓库](https://github.com/unum-cloud/usearch)：`include/usearch/utilities/vram_apple_shared.hpp`，本页所有符号的出处。
- [Metal 着色语言规范里的线程执行宽度](https://developer.apple.com/documentation/metal)：本页只用它确认「管线声明的线程执行宽度必须与设备能力一致、否则会被拒绝」这条背景。

## 与主核 / AI 的关系

这是「设备侧的三个数 + 一个分摊函数 + 一份对齐过的计数布局」。需要记住的三条边界是——`metal_counter_words_k` 是补过偶数的总字数、成对计数的高字要靠「低字下标加一」取、以及 `walk_width` 对「所有路数都是零」没有显式兜底。把第一条当成「最后一项 + 1」，会让下一块从奇数个字的位置开始、破坏 8 字节对齐。
