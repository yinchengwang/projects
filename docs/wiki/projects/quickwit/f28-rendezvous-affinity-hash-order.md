---
project: quickwit
feature: rendezvous-affinity-hash-order
title: "用同一个哈希状态喂两次输入算出节点亲和性：键先喂、节点后喂，再靠一个反向包装把「最大」排到最前"
page_type: feature
schema_version: 2
refs:
  - path: quickwit/quickwit-common/src/rendezvous_hasher.rs
    symbols: [node_affinity, sort_by_rendez_vous_hash]
  - path: quickwit/quickwit-common/src/type_map.rs
    symbols: [TypeMap, contains, insert, get, get_mut]
  - path: quickwit/quickwit-common/src/rand.rs
    symbols: [append_random_suffix]
---

# 用同一个哈希状态喂两次输入算出节点亲和性：键先喂、节点后喂，再靠一个反向包装把「最大」排到最前

## 先讲个场景

一次查询被切成若干个作业，每个作业要分给一个节点。理想的分法满足两个要求：**同一份数据尽量落到同一台机器**（这样缓存与本地读都有效），以及**增删节点时大部分映射不变**（否则每次扩容都要重排全场）。

这两条正是 rendezvous hashing（也称最高随机权重哈希）的性质。它的做法极其朴素：对每个「节点 + 键」的组合算一个随机数，取随机数最大的那个节点。因为每个节点的分数是独立随机的，加入一个新节点只会影响那些「新节点的分恰好最高」的键——**其余映射不受影响**。

这段代码只提供两件东西：一个算分数的函数、一个把节点列表按分数降序排列的函数。


难点在于这两条要求会互相拉扯。最简单的分法是按哈希取模：`hash(key) % n`。它满足第一条（同一个键总去同一台），但完全不满足第二条——**`n` 从 4 变成 5 时，几乎每个键的目标节点都会变**。缓存全部失效，本地读全部落空。

rendezvous hashing 的解法是让「每个节点独立给这个键打分」，而不是让「键去算一个全局的模」。于是节点数的变化只影响那些「新节点的分恰好最高」的键。
## 一句话职责

`node_affinity(node, key)` 用**一个新建的 SipHasher 状态、先喂 key 再喂 node**，把两次输入折叠成一个 `u64` 分数。`sort_by_rendez_vous_hash(nodes, key)` 把整个节点切片按分数**降序**重排（用 `sort_by_cached_key` 配 `Reverse`），调用方取第一个即可。

## 机制是什么

### 一个状态喂两次，而不是两次哈希再组合

```
let mut state = SipHasher::new();
key.hash(&mut state);
node.hash(&mut state);
state.finish()
```

这是这段代码唯一的技术要点：**没有把两次哈希的结果做异或或相加，而是喂进同一个流式状态**。SipHasher 是流式设计，每次 `hash` 都在推进内部状态，于是最终结果依赖于「先喂了什么、后喂了什么」。

这条顺序带来的直接性质是：**键与节点不可交换**。`node_affinity(a, b)` 与 `node_affinity(b, a)` 通常不同（类型不同时甚至编译不过）。而在 rendezvous hashing 的定义里，把节点与键的角色互换没有意义——亲和性是「节点对键的分数」，本来就不对称。

**每次调用都 `SipHasher::new()`**：没有全局种子、没有盐、没有缓存。于是同一对输入在任何进程、任何时刻都得到同一个 `u64`——这是「映射稳定」这条要求在实现层面的落点。若用了随机种子，重启后整个映射就会重排。

`node_affinity` 的两个泛型参数都是 `T: Hash`，没有要求 `Eq`、没有要求 `Ord`。**只需要可哈希**，因为结果只用来排序分值，节点之间不需要互相比较。

<figure class="wiki-viz" data-viz="quickwit-f28-rendezvous-hash-order" data-kind="flow-chart" data-title="亲和性哈希的三步与喂入顺序"></figure>

### `Reverse` 把「最大」变成「最前」

`sort_by_cached_key(|node| Reverse(node_affinity(node, &key)))` 这一行的两个细节：

**其一，`Reverse` 是为了排序方向。** `sort_by_cached_key` 按 key 的升序排。亲和性是「越高越好」，所以要把它包进 `Reverse` 让降序出现。**用包装类型而不是传一个自定义比较器**，是因为 `sort_by_cached_key` 只接受 key 提取函数，不接受比较器。

**其二，`sort_by_cached_key` 而不是 `sort_by_key`。** 前者对每个元素的 key **只计算一次**并缓存，后者可能重复计算。这里的 key 提取要跑一次哈希——**若用 `sort_by_key`，复杂度会多出一个 O(n log n) 的哈希次数**。

`key` 参数按值取（`key: U`）然后在闭包里 `&key` 借用，说明这个函数**不消费键**，只是把它借给每一次哈希。取 `&mut [T]` 切片说明它**原地排序**，不分配新数组。

<figure class="wiki-viz" data-viz="quickwit-f28-rendezvous-cached-key" data-kind="matrix-grid" data-title="排序的三处选择：Reverse、cached key、原地"></figure>

## 数据结构长什么样

### 两个自由函数，没有类型

| 名称 | 签名要点 | 说明 |
|---|---|---|
| `node_affinity` | `fn<T: Hash, U: Hash>(node: T, key: &U) -> u64` | 节点按值、键按引用 |
| `sort_by_rendez_vous_hash` | `fn<T: Hash, U: Hash>(nodes: &mut [T], key: U)` | 切片原地、键按值 |

注意两个函数的键参数形态相反：`node_affinity` 收 `&U`，`sort_by_rendez_vous_hash` 收 `U` 再在闭包里取 `&key`。**这样设计让「单个算分」的调用方不必交出键的所有权，而「批量排序」的调用方不必预先构造引用**。

**函数名里 `rendez_vous` 的拼写保留了法语空格习惯**，与更常见的 `rendezvous` 不同——这是源码里的实际拼写，检索时要按这个形找。

<figure class="wiki-viz" data-viz="quickwit-f28-type-map-downcast" data-kind="layer-graph" data-title="同目录的 TypeMap：一个键两种用途"></figure>

### 同目录的 `TypeMap`：用类型本身当键

`TypeMap(HashMap<TypeId, Box<dyn Any + Send + Sync>>)` 是这个仓里另一个「用极简结构解决一类问题」的例子：它把**类型的 `TypeId` 当键**，把该类型的实例装箱当值。于是「按类型存取任意值」变成一次哈希查找。

`insert<T>` 与 `get<T>` 的泛型参数带 `Any + Send + Sync` 三条界：`Any` 是为了让 `TypeId` 可用、`Send + Sync` 是为了让装箱值能跨线程共享。

`get` 的实现里有一句 `expect("Instance should be of type T.")`——**在一个「键就是类型」的映射里，downcast 理论上必然成功**。这条 `expect` 表达的是「若失败则说明这个映射本身被破坏了」，不是「输入可能是错的类型」。用 `expect` 而不是返回 `Option<Option<&T>>`，避免了把「没这个类型」与「类型不对」两种情形混在一起。

`contains<T>` 单独提供，而不是让调用方写 `get::<T>().is_some()`——**因为前者不需要 downcast**，只查键存在与否更便宜。

`#[derive(Debug, Default)]` 让空映射可以直接 `TypeMap::default()` 造出来。**没有 `new()`**，因为 `Default` 已经够用。

<figure class="wiki-viz" data-viz="quickwit-f28-random-suffix-capacity" data-kind="state-diff" data-title="另一个小工具：预留容量后再拼五字节"></figure>

### 同目录的 `append_random_suffix`：容量预留与实际长度

`append_random_suffix(string)` 在字符串后接一个连字符与**五个随机字母数字**。它先用 `String::with_capacity(string.len() + 6)` 一次预留够（1 个连字符加 5 个字符），再 `push_str`、`push('-')`、循环 `push` 五个字符。

**`+ 6` 这个常量与「连字符 1 个 + 随机 5 个」严格对应**，两者若有一处改动而另一处没改，预留就会偏小并触发重分配。这是一处「常量与行为绑定但无编译期检查」的地方。

测试的写法也值得看：它断言首字符是 `'-'`、`chars.clone().count()` 是 5、且 `chars.all(|ch| ch.is_ascii_alphanumeric())`。**`clone()` 的存在是因为 `count()` 会消费迭代器**，而后面还要再用它。**这三条断言只验证形状，不验证唯一性**——不像同目录 `coolid.rs` 的测试那样收集 100 个到 `HashSet` 里比长度。


`sort_by_rendez_vous_hash` 的名字与 `node_affinity` 的注释都是英文的，而这段代码的其余部分（比如 `type_map.rs`）没有文档注释——**这个仓的注释密度不均匀**，只有「不直观的地方」才写。哈希喂入顺序正是不直观的地方，所以它被写了下来。
## 一次操作里数据怎么变

设四个节点 `["node-4", "node-3", "node-1", "node-2"]`、键 `"key"`。

对每个节点各算一次分数：`node_affinity("node-4", &"key")` → 新建状态、先喂 `"key"`、再喂 `"node-4"`、取 `u64`。四次哈希之后得到四个互不相关的数（因为状态独立）。

`sort_by_cached_key` 按 `Reverse(分数)` 升序排——等价于按分数降序。得到一份有序列表。**调用方取第一个就是「最亲」的节点**。

现在假设 `"node-3"` 下线。测试里的做法是：把三个节点的列表单独排序，再与「四节点排好序后过滤掉 node-3」的结果比较——**两者必须相等**。这条断言正是 rendezvous hashing 的核心性质：**移除一个节点不改变其余节点之间的相对顺序**。

为什么成立？因为每个节点的分数只依赖「键 + 该节点自己」，与列表里有几个节点无关。去掉一个，其余三个的分数一点没变，于是它们的相对次序也不变。**这条性质在代码里没有任何显式保证，它是「每次独立新建状态」这个实现的数学后果。**

长度维度同理：两个节点的列表排好序，等于四节点列表过滤掉另外两个——测试里第二段就是这么写的。

最后看 `TypeMap` 一次存取：`insert::<Config>(cfg)` 把 `TypeId::of::<Config>()` 与装箱后的 `cfg` 放进映射；`get::<Config>()` 用同一个 `TypeId` 取出并 `downcast_ref`。**同一个类型必然得到同一个 `TypeId`**，于是这条映射在类型层面天然自洽。


第六个场景是「同一键在不同进程里得到同一结果」：因为状态每次新建且无盐，一台机器上算出的分数与另一台完全一致。**这条一致性是「映射稳定」在实际部署里的形态**——不需要把映射表同步到所有节点，每个节点各自算一遍就得到相同答案。

代价是哈希算法本身成为协议的一部分：换了哈希器实现，整个映射会重排。源码没有为此加版本号或迁移机制。

第七个场景是「全部节点都不可用」：排序照常完成，但取第一个的调用方拿到的是一个负载已超标的节点。**亲和性排序本身不判断可用性**——它只给顺序，准入是另一层的事。
## 怎么实现的

### 三个函数各自的「只做一件事」

`node_affinity` 只算一个数，不管排序；`sort_by_rendez_vous_hash` 只管排序，不管「取第几个」；`append_random_suffix` 只管拼接，不管唯一性的证明。**每处都停在「本函数能负责的那一步」**，于是调用方可以把它们按需要组合。

以路由为例：作业派发那边先算负载、再按亲和性排序、再按负载准入筛选——三步分别由不同的代码负责。**把「排序」与「准入」分开，是这条路由能同时照顾亲和性与负载的原因**：亲和性只决定尝试顺序，负载才决定是否接受。

### `expect` 与 `unwrap` 的分工

`node_affinity` 里没有任何 `unwrap`——它不返回 `Result`，因为输入是两个可哈希值，没有失败的可能。而 `TypeMap::get` 里有 `expect`，因为 `downcast` 在类型系统角度看是运行时操作。**两者都不是「懒得处理错误」**：前者确实没有错误路径，后者确实需要一条不可达分支。
## 关键取舍

- **一个流式状态喂两次，而不是两次哈希再组合。** 顺序被编码进结果；代价是语义上依赖具体哈希器的流式性质。
- **每次调用新建状态、不加盐。** 跨进程结果一致；代价是无法防御针对哈希的构造性攻击。
- **`sort_by_cached_key` 而不是 `sort_by_key`。** 每个元素的哈希只算一次；代价是要额外存一份 key 数组。
- **`Reverse` 包装而不是自定义比较器。** 符合 `sort_by_cached_key` 的签名；代价是读代码时要多想一层方向。
- **`TypeMap` 的键是 `TypeId`，downcast 用 `expect`。** 语义上必然成功；代价是若映射被破坏就 panic 而不是返回错误。


五条取舍的共同点是**把「不确定性」压到最小**：不加盐、不引入全局状态、不重复计算。代价是这套哈希不适合对抗性场景——一个知道算法的调用方可以构造出让某些键集中到同一节点的输入。但对内部路由来说这不是威胁模型。

值得注意的是 `node_affinity` 的返回类型是 `u64` 而不是 `f64`。用整数比较没有精度问题，也不会出现 `NaN` 那种破坏排序全序的值。**这是把「分数」限定在整数域的一个实用理由**，尽管概率论上分数可以是实数。
## 边界与常见误解

- **亲和性是「节点对键」，不是对称的。** 键先喂、节点后喂，交换两者结果不同。
- **分数不依赖节点列表的大小。** 这是「增删节点只影响局部」的根本原因。
- **`sort_by_rendez_vous_hash` 原地排序、不分配新数组。** 切片被直接改写。
- **`TypeMap` 的 downcast 失败会 panic。** 那条 `expect` 表达的是「映射被破坏」，不是「输入类型错」。
- **`append_random_suffix` 的容量常量 `+6` 与行为绑定但无编译期检查。** 改字符数必须同时改常量。

- **按哈希取模不满足「增删只影响局部」。** `n` 一变几乎全部重排；这正是 rendezvous 要解决的问题。
- **不需要 `Eq`/`Ord` 界。** 节点只要可哈希，因为只有分数参与排序。
- **键参数形态在两个函数里相反。** 单个算分收引用、批量排序收值再借。
- **跨进程结果一致，因为无盐且每次新建。** 各节点各自算一遍即可对齐，不必同步映射表。
- **哈希器实现是协议的一部分。** 换实现会让全部映射重排，源码没有版本号保护。
- **排序不判断可用性。** 它只给顺序，是否可用由准入层另行决定。
- **返回 `u64` 而非浮点。** 整数比较没有精度与 `NaN` 问题，排序的全序天然成立。
## 源码落点

- [两次喂入的哈希](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/rendezvous_hasher.rs#L19-L27)：`SipHasher::new()`、`key.hash(&mut state)`、`node.hash(&mut state)`、`state.finish()`。
- [降序排序的实现](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/rendezvous_hasher.rs#L29-L34)：`sort_by_cached_key` 与 `Reverse(node_affinity(node, &key))`。
- [移除节点后的顺序不变](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/rendezvous_hasher.rs#L36-L60)：两段测试断言「三节点的顺序 == 四节点过滤掉那一个」。
- [用 `TypeId` 当键的映射](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/type_map.rs#L17-L45)：`HashMap<TypeId, Box<dyn Any + Send + Sync>>`、`insert`/`get`/`get_mut` 的泛型界与 `expect`。
- [随机后缀的容量预留](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/rand.rs#L16-L27)：`with_capacity(len + 6)`、`push('-')`、`take(5)`。
- [只验形状的测试](/D:/opensource-repos/search/quickwit/quickwit/quickwit-common/src/rand.rs#L29-L42)：`chars.clone().count()` 与 `is_ascii_alphanumeric`。

## 参考

- [Quickwit 源码仓库](https://github.com/quickwit-oss/quickwit)：`quickwit/quickwit-common/src/` 下的 `rendezvous_hasher.rs`、`type_map.rs`、`rand.rs`，本页所有符号的出处。
- [Rendezvous hashing 概述（Wikipedia）](https://en.wikipedia.org/wiki/Rendezvous_hashing)：本页只用它确认「加权最高的节点负责该键、增删节点只影响局部映射」这两条性质的定义。

## 与主核 / AI 的关系

这是「用一个廉价的哈希把亲和性表达成排序」的最小实现：分数只依赖键与节点自己，于是增删节点不必重排全场。需要记住的三条边界是——喂入顺序被编码进结果因此不可交换、分数与列表规模无关才是稳定的来源、以及 `TypeMap` 的 downcast 失败等于映射被破坏而非输入有误。把第一条忽略而随手交换参数，会得到一组「看起来也在波动」的分数，从而误判为哈希不稳定。
