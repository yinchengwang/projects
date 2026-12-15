---
project: faiss
feature: pretransform-chain
title: IndexPreTransform 预变换链：add 与 search 共用一条变换链
page_type: feature
schema_version: 2
refs:
  - path: faiss/IndexPreTransform.h
    symbols: [IndexPreTransform, chain, index, own_fields, prepend_transform, apply_chain, reverse_chain, SearchParametersPreTransform, index_params]
  - path: faiss/IndexPreTransform.cpp
    symbols: [IndexPreTransform, train, apply_chain, reverse_chain, add, search, reconstruct, get_distance_computer, PreTransformDistanceComputer, extract_index_search_params, check_compatible_for_merge]
  - path: faiss/index_factory.cpp
    symbols: [parse_VectorTransform, index_factory_sub]
  - path: faiss/impl/FaissException.h
    symbols: [TransformedVectors, own_x]
  - path: faiss/VectorTransform.h
    symbols: [VectorTransform, apply]
---

# IndexPreTransform 预变换链：add 与 search 共用一条变换链

## 先讲个场景

你有一批 768 维向量，想先用 PCA 压到 128 维，再做 L2 归一化，最后交给一个 IVF-PQ 索引。朴素做法是写两段业务代码：入库前手动对每批向量依次调用两个变换，查询前再对查询向量重复一遍。麻烦在于这两段代码必须严格对称——漏一次归一化，查询向量就落在一个不同的尺度上，返回的近邻全是错的。更麻烦的是训练：PCA 要先在原始向量上学主方向，IVF 的码本却要在变换后的向量上学，顺序不能颠倒。

faiss 把这件事收进一个对象：`IndexPreTransform` 持有一个 `std::vector<VectorTransform*> chain` 和一个内层 `Index* index`。你只管把变换按顺序挂进链里、`train` 一次、`add` 一次，之后每次 `search` 都自动把查询向量过一遍同一条链再送给内层索引。库的保证是「写入和查询共用同一条链」，而不是靠调用方记得写两遍。

这一页讲的是这条链怎么挂、训练时怎么逐段喂数据、`apply_chain` 怎么把中间缓冲接力下去、为什么 `reverse_chain` 要倒着走、以及链为空或未训练时各走哪条退化路径。它本身也是一个 `Index`，所以能被 `IndexRefine`、`IndexShards` 继续包一层。

## 一句话职责

`IndexPreTransform` 是把一串 `VectorTransform` 串在内层索引前面的组合索引：`train` 从第一个环节开始逐段训练并把上一段的输出喂给下一段，`add` 与 `search` 都先调 `apply_chain` 把向量变换到内层索引的维度再转发，`reconstruct` 则调 `reverse_chain` 逆向还原；链为空时它退化成纯透传包装。

## 机制是什么

### 两个成员就是全部结构

`IndexPreTransform.h` 里的主体只有两个持久成员：`std::vector<VectorTransform*> chain` 与 `Index* index`，外加一个 `bool own_fields`。`chain` 按「从原始输入到内层索引」的顺序存放变换指针，`index` 是链末端的那个真正存向量的索引。`own_fields` 为真时析构函数才会逐个 `delete chain[i]` 并 `delete index`。

这三个字段解释了它为什么仍然是一个 `Index`：构造时它从内层索引抄来 `d` 与 `metric_type`，`ntotal` 也直接抄内层索引的计数。对外的 `d` 是**链入口维度**，而 `index->d` 是**链出口维度**，两者可以不相等——这正是降维变换能嵌进来的原因。

### 挂变换只能从头部插

`prepend_transform` 是唯一的挂接入口。它先断言 `ltrans->d_out == d`（新变换的输出维度必须等于当前链入口维度），然后把 `is_trained` 更新为 `is_trained && ltrans->is_trained`，把新变换插到 `chain.begin()`，最后把 `d` 改写成 `ltrans->d_in`。

这个「只能前插」的约束有两层含义。其一，维度检查保证链式首尾相接：先挂 PCA(768→128)，再挂归一化(128→128)，第二次插时 `d` 已经是 128，检查通过；反过来先挂归一化再挂 PCA 就需要 128==768，直接抛异常。其二，每插一个变换，`d` 就往回退一格，最终 `d` 等于最外层变换的输入维度，也就是调用方看到的输入维度。工厂构造时之所以倒着 `prepend`，正是为了让字符串里从左到右书写的变换顺序在链里保持一致。

<figure class="wiki-viz" data-viz="faiss-pretransform-nest" data-kind="graph-relate" data-title="IndexPreTransform 到变换链与内层索引的嵌套指向：chain 与 index 是两个成员，own_fields 决定释放责任"></figure>

### 训练责任按段划分

`VectorTransform` 自己带 `is_trained`：默认构造为真，需要学参数的子类（`PCAMatrix`、`ITQTransform` 等）把自己改成假。`IndexPreTransform::train` 的任务是把「哪一段还没训好」找出来，按顺序训练它们，再把每段输出喂给下一段。`Index` 的 `is_trained` 在训练结束被无条件置为真——它只关心「这条链现在能不能用」，不分别记每个环节的状态。

### 写入、查询、重建共用一条链

`add`、`add_with_ids`、`search`、`range_search`、`search_subset`、`search_and_reconstruct`、`sa_encode` 七个入口都先调 `apply_chain`。反向的 `reconstruct`、`reconstruct_n`、`sa_decode` 则先让内层索引产出变换域向量，再调 `reverse_chain` 倒序还原。这种对称性不是靠调用方保证，而是靠每个方法自己调一次链函数保证——所以查询和入库不可能「只差一次变换」。

### 它不是一个透明代理

链为空时很多方法走捷径：`get_distance_computer` 直接返回内层的计算器，`sa_decode` 直接转发，`reconstruct` 直接把结果写进调用方缓冲。链非空时则要包一层 `PreTransformDistanceComputer`、多分配一块中间缓冲、倒序回放逆变换。这些分叉是理解组合索引开销的关键：空链几乎没有额外代价，非空链的代价随变换个数线性增长。

## 数据结构长什么样

### 成员与构造入口

| 成员 | 类型 | 作用 |
|---|---|---|
| `chain` | `std::vector<VectorTransform*>` | 从外到内的变换指针序列 |
| `index` | `Index*` | 链末端真正存向量、算距离的索引 |
| `own_fields` | `bool` | 决定是否由本对象释放链与内层索引 |
| `d` / `ntotal` / `is_trained` | 继承自 `Index` | `d` 为链入口维度，计数抄自内层索引 |

三个构造函数分别覆盖不同场景：无参构造把 `index` 与 `own_fields` 都置空/假，留给反序列化后填充；`IndexPreTransform(Index*)` 从一个现成索引抄 `d`、`metric_type`、`is_trained`、`ntotal`；`IndexPreTransform(VectorTransform*, Index*)` 在前者的基础上立刻 `prepend_transform(ltrans)`，所以注释说 `ltrans` 是「索引前的最后一个变换」。

### SearchParametersPreTransform 是一层薄信封

`SearchParametersPreTransform` 只比基类多一个 `SearchParameters* index_params`，注释明说「不拥有这个指针」，封装它属于可选项。`extract_index_search_params` 做一次动态类型转换：传入的确实是这个子类就返回它的 `index_params`，否则原样返回传入指针。于是调用方可以给内层索引传 `SearchParametersIVF` 之类的旋钮，而中间的 `IndexPreTransform` 不改它们。

### 三段缓冲的生命周期

`apply_chain` 每走一段就申请一块 `n * d_out` 的 `float` 缓冲，`unique_ptr` 在上一段的缓冲被替换时释放。入口若是原始 `x`，它不会被释放。整条链只在最后把所有权转交调用方——函数末尾 `(void)del.release()` 就是这个意思：返回的指针要么等于入参 `x`（全链都是原地变换时也有可能），要么是一块需要调用方负责的新缓冲。

`TransformedVectors` 是配套的小 RAII 工具：构造时记住原始指针和变换后指针，`own_x = (x_orig != x_in)`，析构时仅在两者不等时 `delete[] x`。`add`、`sa_encode`、`range_search` 等用它管理临时缓冲，避免每个入口都写一遍 if-else。`own_fields` 则是对象级的所有权开关：为真时析构 delete 整条链与内层索引，为假时只借用外部指针；工厂构造出来的组合索引把它置真，反序列化后手动挂接的场景保持为假。

### 构造期维度链的形成过程

把三个构造函数连起来看，维度约束是逐步建立的。无参构造只把 `index` 置 `nullptr`、`own_fields` 置 `false`，留空壳给反序列化；`IndexPreTransform(Index*)` 从内层抄 `d`、`metric_type`、`is_trained`、`ntotal`，此时对外 `d` 等于内层维度；`IndexPreTransform(VectorTransform*, Index*)` 在抄完之后立刻 `prepend_transform(ltrans)`，于是 `ltrans->d_out == d` 这道断言当场生效——挂上去的变换出口必须接得上内层入口。多次 `prepend_transform` 就形成「原始输入 → T0 → T1 → … → 内层索引」的完整链，每挂一级 `d` 往回退一格，最终 `d` 等于最外层变换的入口维度。反序列化路径跳过所有断言，靠读进来的链自身保证一致；这也是为什么构造期不做全局校验——空壳阶段链还没拼完。

### `own_fields` 的两种所有权来源

`own_fields` 决定析构时是否逐个删除 `chain` 里的变换指针与 `index` 指针。它的取值完全由构造来源决定：`index_factory` 拼出的索引会显式置 `own_fields = true`，变换与内层索引都由工厂 `new` 出来、也由组合索引一并释放；而用户手工 `new IndexPreTransform(vt, sub_index)` 的对象默认 `false`，生命周期要调用方自己兜。这个布尔和 `IndexHNSW::own_fields` 是同一种设计——用一位标志把「借用」与「拥有」区分开，代价是漏置就泄漏或双重释放。`chain` 是指针数组而非值数组，正是为了让变换能多态、也能在多个索引间共享；共享场景就必须保持 `own_fields = false`。

<figure class="wiki-viz" data-viz="faiss-pretransform-seq" data-kind="sequence-diagram" data-title="写入与查询各走一遍变换链的时序：两条方向相反的路径终点分别是内层索引的 add 与 search"></figure>

## 怎么实现的

### 构造函数把内外两层维度焊在一起

`IndexPreTransform(Index* index_in)` 的初始化列表直接写 `Index(index_in->d, index_in->metric_type)`，随后把 `is_trained` 与 `ntotal` 也抄过来。这意味着刚构造出的组合索引对外表现得和内层索引一模一样——维度相同、训练状态相同、条目数相同。真正让它们分叉的是后面每一次 `prepend_transform`：只有这一步会把对外 `d` 改写。

无参构造是给反序列化用的：先造一个空壳，读文件时再往 `chain` 里填变换、`index` 指向读出来的内层索引。构造期间没有任何维度检查，因为那时候链还没挂完。

### prepend_transform 的三步顺序不能换

函数体只有四行，但顺序严格：先断言 `ltrans->d_out == d`，再更新 `is_trained`，再 `chain.insert(chain.begin(), ltrans)`，最后 `d = ltrans->d_in`。如果把 `d` 的改写提前，断言就会拿新维度跟自己比，失去校验意义。把变换插到头部而不是尾部，是为了让「链的第一个元素」永远是离原始输入最近的那个，`apply_chain` 的顺序遍历才与书写顺序一致。

`is_trained` 的更新用逻辑与而不是赋值：链里只要有一个变换还没训好，组合索引整体就是未训练状态。这个标志随后被 `add` / `search` 当作门槛使用，未训练就抛异常。

### train 先算出「最后一个未训练环节」

`train` 开头有一个关键变量 `last_untrained`。若 `index->is_trained` 为假，说明内层索引也要训，那么 `last_untrained = chain.size()`——循环会多走一格，走到 `i == chain.size()` 时调用 `index->train`。若内层已训好，它从链尾往前扫，遇到第一个 `!chain[i]->is_trained` 就把 `i` 记作 `last_untrained` 并跳出。

这个「从后往前找」的选择保证：只需要训练到最后那个未训练环节为止，后面的环节如果已经训好就不用重训；但同时前面所有环节都要走一遍，因为它们要为后面的训练产生输入。如果链里全是已训练变换且内层也已训练，`last_untrained` 保持 0，循环在 `i=0` 处训练检查后立刻 `break`，等于什么都没做。

### train 的逐段喂数据是一个流水线

循环体从 `prev_x = x` 开始。第 `i` 步：若 `i < chain.size()` 且 `chain[i]` 未训练，就调 `chain[i]->train(n, prev_x)`；若 `i == chain.size()`，就调 `index->train(n, prev_x)`。训练完当前段后，如果不是最后一段，就 `float* xt = chain[i]->apply(n, prev_x)` 产生下一段的输入，并释放上一段的临时缓冲（`prev_x != x` 时才 `del.reset()`）。

所以 PCA 学的是原始向量，IVF 码本学的是 PCA 之后的向量——这正是「先旋转降维再建索引」能被自动完成的机制。`verbose` 打开时会打印 `training chain 0 to N`、每段 `Training chain component i/N`、以及 `Applying transform i/N`，读日志就能看到训练推进到哪一段。对 `OPQMatrix` 还有一个特判：训练前把它的 `verbose` 打开，方便观察 OPQ 自身的迭代。

### apply_chain 是整条链的唯一正向入口

`apply_chain(n, x)` 用一个局部 `unique_ptr<const float[]> del` 保存上一段的输出。循环里每段都 `float* xt = chain[i]->apply(n, prev_x)`，再用 `del2.swap(del)` 把旧缓冲交给 `del` 释放，把 `xt` 记成新的 `prev_x`。循环结束后 `del.release()` 故意放弃所有权，把最后一块缓冲返回给调用方。

这段代码说明三件事。其一，变换链不修改原始 `x`，`apply` 总是分配新缓冲。其二，中间缓冲生命周期只覆盖到下一段被消费完，n 条向量经过 m 段变换的峰值额外内存大约是一段变换的输出大小，而不是 m 段之和。其三，返回值可能是 `x` 本身这一注释——实际实现里 `VectorTransform::apply` 总会分配，但接口允许变换返回同一指针，调用方必须能处理「返回的指针等于入参」的情况，所以 `search` 里才写 `unique_ptr<const float[]> del(xt == x ? nullptr : xt)`。

### add 与 search 只差终点

`add` 先断言 `is_trained`，再 `TransformedVectors tv(x, apply_chain(n, x))`，然后 `index->add(n, tv.x)`，最后把 `ntotal` 抄成 `index->ntotal`。`search` 同样先断言 `k > 0` 与 `is_trained`，再做 `apply_chain`，然后 `index->search(n, xt, k, distances, labels, extract_index_search_params(params))`。两条路径前半段完全相同，终点一个是 `add` 一个是 `search`。

`range_search`、`search_subset`、`search_and_reconstruct`、`sa_encode` 都是同一模子的复制。这解释了一个常见疑问：查询向量是否重复过变换链？是的，每次查询都过一遍，而且必须过——因为内层索引里的向量已经是变换域的，查询不变换就等于拿两种坐标系比较。

### TransformedVectors 把「是否该释放」变成对象状态

`TransformedVectors` 的构造只有一句 `own_x(x_orig != x_in)`，析构里 `if (own_x) delete[] x;`。它把「apply_chain 可能返回原指针也可能返回新缓冲」这个不确定性封装掉，调用方无论走哪条分支都只写一次 `index->add(n, tv.x)`。同类对象在 `VectorTransform.cpp` 里也被 PCAMatrix 等复用，说明这是 faiss 里处理变换缓冲的通用手法，不是 `IndexPreTransform` 专属。

### reverse_chain 必须倒着走

`reverse_chain(n, xt, x)` 从 `chain.size()-1` 往 0 遍历，每段调 `chain[i]->reverse_transform(n, next_x, prev_x)`；当 `i == 0` 时 `prev_x` 直接指向调用方的输出缓冲 `x`，否则新分配一块 `n * chain[i]->d_in` 的中间缓冲。每轮结束把 `next_x` 更新为刚写出的 `prev_x`。

倒序是数学上的必然：正向是 `x → T0(x) → T1(T0(x))`，还原必须先撤销 T1 再撤销 T0。`NormalizationTransform::reverse_transform` 按注释只能给出恒等近似，`PCAMatrix` 只有 `is_orthonormal` 为真时才允许用 `transform_transpose` 还原——所以 `reverse_chain` 的注释明确说「可能对某些变换未实现，或只返回近似结果」。调用 `reconstruct` 得到的是近似原向量，不是逐位复原。

### reconstruct 与 sa_decode 先出变换域再还原

`reconstruct` 先断言 `index` 非空，然后 `float* x = chain.empty() ? recons : new float[index->d]`——空链直接让内层写进调用方缓冲，非空链先写进一块内层维度的临时缓冲，紧接着 `reverse_chain(1, x, recons)`。`reconstruct_n` 同理，只是缓冲大小是 `ni * index->d`，还原时 `reverse_chain(ni, ...)`。`search_and_reconstruct` 在内层搜索得到 `n * k * index->d` 的重构结果后，一次性 `reverse_chain(n * k, recons_temp, recons)` 全部还原。

`sa_decode` 的分叉更直接：链为空就 `index->sa_decode(n, bytes, x)` 一步到位；否则先解码到 `float[] x1`（大小 `index->d * n`），再 `reverse_chain(n, x1.get(), x)`。这几处共同体现一个原则：**逆变换永远发生在内层索引产出之后**，从来不试图在编码域里做。

### get_distance_computer 给链包一层计算器

`PreTransformDistanceComputer` 是一个局部匿名命名空间里的 `DistanceComputer` 实现。它持有 `const IndexPreTransform* index`、`std::unique_ptr<DistanceComputer> sub_dc`（来自 `index_in->index->get_distance_computer()`）和 `std::unique_ptr<const float[]> query`。`set_query(x)` 先 `index->apply_chain(1, x)`，若返回的指针等于 `x` 就直接 `sub_dc->set_query(x)`，否则把新缓冲存进 `query` 再设给内层计算器。

`symmetric_dis`、`operator()`、`distances_batch_4` 全部原样转发给 `sub_dc`。也就是说，查询变换只发生在 `set_query` 一次，而不是每次算距离都重做——这让链上的变换开销按查询数计，而不是按候选数计。`get_distance_computer` 本身在链为空时直接返回内层的计算器，非空时才 `new PreTransformDistanceComputer(this)`。这个包装让 `IndexPreTransform` 可以被 HNSW 图内核当作存储索引使用：图借用计算器，计算器内部先把查询过一遍链。

### 参数透传不改写内层旋钮

`extract_index_search_params` 用 `dynamic_cast<const SearchParametersPreTransform*>` 判断外层参数类型。若调用方传进来的是这个信封，就只把里面的 `index_params` 交给内层——注意这里不再递归解包，内层拿到什么就是什么。若传进来的直接是 `SearchParametersIVF` 这类内层参数，就原样转发。因此 `IndexPreTransform` 自己没有可下调的搜索预算，所有预算旋钮都归内层索引所有。

### sa_encode 先变换再交给内层编码

`sa_code_size()` 只有一句 `return index->sa_code_size()`——码长完全由内层索引决定，链上的变换不贡献额外字节。`sa_encode` 用 `TransformedVectors tv(x, apply_chain(n, x))` 得到变换域向量，再 `index->sa_encode(n, tv.x, bytes)`，把编码完全交给内层。`sa_decode` 则按链是否为空分叉：空链一步 `index->sa_decode(n, bytes, x)`；非空链先解码到一块 `index->d * n` 的临时缓冲 `x1`，再 `reverse_chain(n, x1.get(), x)` 还原到原始维度。这条路径与 `reconstruct` 同构——逆变换永远发生在内层索引产出之后，从不在编码域里做。

### 合并前逐个检查链是否相同

`check_compatible_for_merge` 先把 `otherIndex` 转成 `IndexPreTransform`，断言类型相同、链长度相同，再逐个 `chain[i]->check_identical(*other->chain[i])`，最后才让 `index->check_compatible_for_merge(*other->index)`。`merge_from` 先调这个检查，再 `index->merge_from(*other->index, add_id)` 并同步 `ntotal`。

这条纪律解释为什么每个 `VectorTransform` 子类都必须实现 `check_identical`：两条链若只是「形状一样」但 PCA 主方向不同，合并后同一段码会被两种坐标系解释，检索结果就静默错了。宁可合并失败，也不允许这种错配悄悄发生。

### 工厂字符串怎么拼出这条链

`index_factory.cpp` 在处理括号之前先扫变换前缀：循环 `re_match(description, "([^,]+),(.*)", sm)` 并用 `parse_VectorTransform(sm[1], d)` 试解析，成功就 `vts.emplace_back(vt)` 并把 `d` 更新为 `vts.back()->d_out`。循环停下的位置交给 `index_factory_sub(d, description, metric)` 造内层索引，再 `new IndexPreTransform(sub_index.get())`、`own_fields = true`、`sub_index.release()`。

最后一步是倒序 `prepend_transform(vts.back().release())` 直到栈空。因为扫描时 `d` 一路被改写成变换出口维度，内层索引用的是最终维度；倒序前插又让链恢复成字符串书写的先后顺序。形如「PCA64,IVF100,PQ16」这条字符串因此先造出维度 64 的 IVFPQ，再把 PCA(→64) 挂到链头，组合索引对外的 `d` 回到原始维度。

### 与 ITQTransform 内部的链要分清

`ITQTransform` 自己内部也串了归一化、PCA 与旋转，但那是**一个变换对象**的内部实现，对 `IndexPreTransform` 而言它只是链里的一个元素，有自己的 `d_in` / `d_out` 与 `is_trained`。把 ITQ 挂进链之后，外面再挂 `NormalizationTransform` 是两次独立变换，不是 ITQ 内部那一步。`check_identical` 比较的是整个 ITQ 对象的参数，不会把内部步骤拆开对齐——这也是「变换是黑盒、链是白盒」的边界。

<figure class="wiki-viz" data-viz="faiss-pretransform-fork" data-kind="flow-chart" data-title="训练与退化路径的分叉：内层未训练时多走一格，链为空时计算器与解码直接透传"></figure>

## 一次操作里数据怎么变

以 `PCA(768→128)` + `Normalization(L2)` 两个变换、内层 `IndexIVFPQ` 为例。构造期先造维度 128 的内层索引，再前插归一化（断言 `d_out=128 == d=128`，`d` 保持 128），最后前插 PCA（断言 `d_out=128 == d=128`，`d` 改成 768）。对外看到的 `d` 是 768。

`train(n, x)` 时内层未训练，所以 `last_untrained = 2`。第 0 步 PCA 未训练，在原始 `x` 上学主方向，`apply` 得到 `x1`（n×128）；第 1 步归一化无需训练，直接 `apply` 得到 `x2`（n×128，范数统一）；第 2 步 `index->train(n, x2)` 在变换域学 IVF 中心与 PQ 码本。结束时 `is_trained = true`，`x1`/`x2` 被 RAII 释放。

`add(n, x)` 依次产生 `x1`、`x2`，把 `x2` 交给内层 `add`，`ntotal` 同步为内层的条目数。原始 `x` 从不进入内层索引——库里只保存变换后的向量。

`search(q, k)` 先把 q 过 PCA 再归一化得到 `qt`，内层在 128 维空间返回 k 个标签与近似距离。`reconstruct(id)` 则反向：内层 reconstruct 出 128 维向量，归一化先用恒等近似还原，PCA 用 `A^T` 投影回 768 维。得到的向量与原始向量不逐位相同——两次有损/近似叠加的结果。

`merge_from` 另一个组合索引时，先逐个比变换对象是否 identical，比完才把内层的倒排列表并过来。若两边 PCA 主方向不同，合并直接抛异常，不会污染索引。

### 一次 add 里的缓冲接力与峰值内存

把第 2、3 步再放大看：`apply_chain` 从 `prev_x = x`（768 维）开始，第一级 PCA 的 `apply` 分配一块 768×128 的矩阵乘输出 `x1`（n×128），`del2.swap(del)` 让上一块缓冲（这里是空）被释放；第二级归一化再分配 `x2`（n×128），`del` 此时才释放 `x1`。循环结束 `del.release()` 把 `x2` 的所有权交给 `TransformedVectors tv`，`index->add(n, tv.x)` 把 `x2` 拷进内层，`tv` 析构时 `own_x` 为真、`delete[] x2`。峰值额外内存是一段变换的输出（n×128 的 float），而不是两段之和——这是 `del2.swap(del)` 逐段释放的直接结果。

### 查询路径的对称核对

`search(q, 10)` 的前半段与 `add` 逐字相同：查 `is_trained` → `apply_chain` 依次产出 q1（128 维）、qt（128 维且范数统一）→ `unique_ptr` 接住最后一块。终点换成 `index->search` 与 `extract_index_search_params(params)`。若走 `PreTransformDistanceComputer`（例如内层是 HNSW），查询变换只发生在 `set_query` 一次，之后 `symmetric_dis`、`operator()` 全部转发给内层计算器——变换开销按查询数计，不按候选数计。这一细节让「查询也过链」的代价在大候选集上仍可承受。

### reconstruct 的两次近似

`reconstruct(id)` 的内层先吐出 128 维的变换域向量。归一化反变换只是 memcpy（范数丢了，恒等近似），PCA 在 `is_orthonormal` 为真时用 `A^T` 投影回 768 维。两次叠加后得到的向量与原始向量不逐位相同——这是接口允许 approximate 的直接后果。链越长、不可逆环节越多，`reconstruct` 的结果越只能当「大致方向」而非原始数据。

## 关键取舍

**把对称性做成结构，而不是约定。** 七种正向入口都调 `apply_chain`，三种反向入口都调 `reverse_chain`，调用方无法「忘掉一次变换」。代价是每个入口都要写一遍链调用和缓冲管理，代码有重复；收益是查询与入库的坐标域永远一致，这类 bug 在手写预处理里极其常见。

**变换做黑盒，链做白盒。** 链只要求每个元素实现 `d_in`/`d_out`/`train`/`apply`/`reverse_transform`/`check_identical`，不关心 PCA 用幂迭代还是 ITQ 用 SVD。这让链可以任意拼接，但逆变换只能是「尽力而为」——`NormalizationTransform` 明确不可逆，`PCAMatrix` 非正交时也不能逆。

**中间缓冲按段释放。** `apply_chain` 只保留上一段输出，峰值内存约等于一段变换的输出，而不是所有段的输出之和。代价是每段都要新分配一块内存，无法原地累计；对大批量向量来说，分配次数与变换段数成正比。

**空链退化成透传。** 链为空时计算器、解码、重构都直接转发，组合索引几乎零开销；这让「先包一层再加变换」成为安全用法。代价是 `IndexPreTransform` 自身不提供任何搜索预算旋钮，参数必须透传给内层。

## 边界与常见误解

- **`d` 不等于 `index->d`。** 组合索引的 `d` 是链入口维度，`index->d` 是出口维度。降维链里两者不等是正常状态，把内层的 `d` 当成对外维度会导致查询向量长度错误。
- **`is_trained` 是整链的标志，不是每个环节的。** `prepend_transform` 用逻辑与合并状态，`train` 结束无条件置真。想知道某个变换单独的状态只能问它自己；「组合索引已训练」只保证整条链可用。
- **逆变换不保证还原原向量。** `NormalizationTransform` 的注释把恒等映射当近似，`PCAMatrix` 只有 `is_orthonormal` 为真才可逆。`reconstruct` 出来的是近似值，不该当成原始向量做精确比较。
- **查询每次都要过链，不是只在 add 时过一次。** 内层索引存的是变换域向量，查询向量若不过链，比较发生在两个坐标系之间，结果没有意义。`PreTransformDistanceComputer::set_query` 每个新查询调一次 `apply_chain(1, x)`，就是在守这条纪律。
- **参数信封里的指针不归组合索引所有。** `SearchParametersPreTransform::index_params` 注释写得很清楚，生命周期由调用方负责；传一个栈上的 `SearchParametersIVF` 进来，只在本次调用期间有效。
- **合并检查比的是变换对象，不只是维度。** 两个 PCA 都输出 128 维但主方向不同，`check_identical` 仍会拒绝合并。维度相同不等于坐标系相同。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `faiss/IndexPreTransform.h` | `IndexPreTransform` | 组合索引主体、`chain` 与 `index` 两个成员 |
| `faiss/IndexPreTransform.cpp` | `train` | 找 `last_untrained`、逐段训练并喂数据 |
| `faiss/IndexPreTransform.cpp` | `apply_chain` / `reverse_chain` | 正向与逆向的缓冲接力 |
| `faiss/IndexPreTransform.cpp` | `PreTransformDistanceComputer` | 查询过链后转发给内层计算器 |
| `faiss/impl/FaissException.h` | `TransformedVectors` | 临时变换缓冲的 RAII 管理 |
| `faiss/index_factory.cpp` | `parse_VectorTransform` | 字符串前缀到变换链的解析与倒序挂接 |

## 参考

- [faiss 源码仓库](https://github.com/facebookresearch/faiss)
- [faiss Wiki：Indexes and factories](https://github.com/facebookresearch/faiss/wiki/Faiss-indexes)
- [PCA 与随机 SVD 教程（Halko et al.）](https://arxiv.org/abs/1004.3741)
- [ITQ 原始论文（Gong et al.）](https://hal.inria.fr/inria-00609399)

## 与主核 / AI 的关系

**与主核的关系**：`IndexPreTransform` 对应主核里「写入路径与查询路径共用同一套变换」的约束——索引是派生结构，变换参数与码本一起持久化，重建时不重复学习。不同的是，主核把这类约束做成可查询的系统目录与执行计划，faiss 把它藏在 C++ 对象方法里：链拓扑要靠 `chain` 成员才能看到，外部没有「本索引挂了哪些变换」的自描述视图。

**与 AI 工程的关系**：其一，凡是有预处理的数据管道，写入与查询必须共用同一段代码，链式包装是把「对称性」变成结构的有效手法。其二，训练顺序依赖数据流的拓扑——先学的环节产出的向量是后学环节的输入，agent 应在流水线里显式记录这个依赖。其三，逆变换是近似操作，召回后不要把向量还原当成无损解码。其四，组合对象的参数要显式透传给内层，不要让中间的包装层偷改旋钮。其五，合并前比参数而非比形状，维度一致不代表语义一致。
