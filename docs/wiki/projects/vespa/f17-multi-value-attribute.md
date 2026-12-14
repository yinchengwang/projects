---
project: vespa
feature: multi-value-attribute
title: MultiValueAttribute：多值属性与权重存储
page_type: feature
schema_version: 2
refs:
  - path: searchlib/src/vespa/searchlib/attribute/multivalueattribute.h
    symbols: [MultiValueAttribute, IMultiValueAttribute, getWeight, getValueCount, applyAttributeChanges, make_read_view, onAddDoc, cull_values, _mvMapping]
  - path: searchlib/src/vespa/searchlib/attribute/multivalueattribute.hpp
    symbols: [apply_attribute_changes_to_array, apply_attribute_changes_to_wset, applyWeightChange, checkSetMaxValueCount, cull_values, getTotalValueCount]
  - path: searchlib/src/vespa/searchcommon/attribute/multivalue.h
    symbols: [WeightedValue, get_weight, get_value, ValueBuilder, weight, value]
  - path: searchlib/src/vespa/searchlib/attribute/multi_value_mapping.h
    symbols: [MultiValueMapping, get, set, make_read_view, getAddressSpaceUsage]
  - path: searchlib/src/vespa/searchcommon/attribute/i_multi_value_attribute.h
    symbols: [IMultiValueAttribute, make_read_view, ArrayTag, WeightedSetTag]
  - path: searchlib/src/vespa/searchlib/features/attributefeature.cpp
    symbols: [WeightedSetAttributeExecutor, getWeight, getCollectionType, getMaxValueCount]
  - path: searchlib/src/vespa/searchlib/features/dotproductfeature.cpp
    symbols: [IWeightedSetReadView, get_values, value, weight]
---

# MultiValueAttribute：多值属性与权重存储

## 先讲个场景

你在 `.sd` 里声明 `field tags type weightedset<string> { indexing: attribute }`，喂进一批文档后，每篇文档的 `tags` 里装着若干标签，每个标签带一个整数权重，比如 `["sports":9, "news":3, "ai":7]`。查询时你想问「这篇文档的标签里有没有权重不低于 5 的成员」，或者按「标签权重之和」参与排序。支撑这两件事的不是一份普通的定长属性列，而是 C++ 侧一个模板类 `MultiValueAttribute<B, M>`：它把一个文档对应的整段值存进底层 `MultiValueMapping`，每个元素是「值 + 权重」成对的结构，读写都按「先定位文档、再遍历该文档那段」的路径走。

这件事的麻烦点在于：一篇文档有几个成员是不定的，权重还会被增量更新反复改写。如果按定长列存，要么浪费，要么存不下；如果每次改权重都把整列重写，代价又太高。Vespa 的做法是让每个文档持有一个指向变长数组的引用，改变权重时先把这一文档的旧段读出来、在临时容器里按变更日志重算、再整段写回。理解这条「按文档分段、改权重重算本段」的路径，才能明白为什么权重阈值过滤不需要扫别的文档，也为什么一次权重更新实际重写的是这一篇文档的整段集合。

<figure class="wiki-viz" data-viz="vespa-mva-array-segments" data-kind="array-segments" data-title="多值属性按文档分段存值与权重的布局"></figure>

## 一句话职责

`MultiValueAttribute<B, M>` 是「一篇文档拥有变长成员集合」的 C++ 属性列模板：它用 `MultiValueMapping` 把每篇文档的成员存成一段连续的 `WeightedValue<T>`（值 + 权重），提供 `getValueCount` / `getWeight` 与按值类型分派的读视图，并在写入时按文档的变更日志重算该文档的整段值，使 array 与 weighted set 两种集合形态共用一套分段存储骨架。

## 机制是什么

### 一个模板，两种集合形态

`MultiValueAttribute` 的声明是 `template <typename B, typename M> class MultiValueAttribute : public B, public attribute::IMultiValueAttribute`。两个模板参数分别是基类 `B`（承载定长属性列的通用能力，如 `AttributeVector`、`EnumAttribute`）与成员类型 `M`。`multivalueattribute.cpp` 里把它实例化成两大类：一类 `M` 是裸值类型（`int32_t`、`float`、`double`、`const char*` 等），对应 array 属性；另一类 `M` 是 `multivalue::WeightedValue<T>`，对应 weighted set 属性；还有带 `AtomicEntryRef` 的枚举版本，把字符串或数值先经字典压成引用再存。也就是说，array 与 weighted set 不是两份实现，而是同一个模板在不同 `M` 下的实例。

### 底层是「文档 → 变长数组」的映射

模板只有一个数据成员 `MultiValueMapping _mvMapping`。`MultiValueMapping<ElemT>` 内部持一个 `ArrayStore`，另有一个 `_indices` 数组把 docid 映射到 store 里的 `EntryRef`；`get(uint32_t docId)` 先取 ref 再从 store 拿到 `std::span<const ElemT>`。所以「第 d 篇文档的值」在物理上就是 ref 指向的那一段连续元素，长度由这段本身决定，不需要在所有文档间对齐。这正是 `array-segments` 图要展示的骨架：`_indices` 是指针表，`_mvMapping` 是挤在一起的值段，读者要按 docid 先找 ref 再读段。

### 「值 + 权重」是一个结构体

`multivalue::WeightedValue<T>` 只有两个字段：`T _v` 与 `int32_t _w`，默认构造时 `_w(1)`，也可以 `WeightedValue(T v, int32_t w)` 显式给值。`get_weight(const T&)` 对裸值返回 1，对 `WeightedValue<T>` 返回 `value.weight()`；`get_value` 与 `get_value_ref` 同理分派。这一层小模板的意义是：上层 `MultiValueAttribute` 的算法可以统一写成「对段内每个元素取 value 和 weight」，不必在 array 与 weighted set 之间写两套遍历。array 场景里每个元素的权重恒为 1，weighted set 里才是真实权重。

### 对外只暴露类型安全的读视图

`IMultiValueAttribute` 定义了一组重载的 `make_read_view`：`ArrayTag<T>` 返回 `IArrayReadView<T>`（元素裸值），`WeightedSetTag<T>` 返回 `IWeightedSetReadView<T>`（元素是 `WeightedValue<T>`），还有枚举版本 `ArrayEnumTag` / `WeightedSetEnumTag` 与 `ArrayBoolTag`。默认实现返回 `nullptr`，`MultiValueAttribute` 按 `M` 是否就是目标类型来决定返回原始视图还是拷贝转换视图。读视图统一继承 `IMultiValueReadView<MultiValueType>`，只有一个方法 `get_values(uint32_t docid)`。搜索期特征执行器据此按 docid 拿一段 span，而不是按列整体扫描。

### 写路径收在「按文档重算」上

属性写入不是直接改底层数组，而是先累积成 `Change` 日志。`applyAttributeChanges` 按 `hasArrayType()` / `hasWeightedSetType()` 分派到 `apply_attribute_changes_to_array` 或 `apply_attribute_changes_to_wset`。两者都先按 docid 聚合同一篇文档的变更，再构造新值向量，最后通过 `checkSetMaxValueCount` 更新最高值计数。区别在语义：array 版本按位置操作（`REMOVE_ELEMENT` 按下标 erase、`ASSIGN_ELEMENT` 按下标覆盖、`APPEND` 追加），weighted set 版本按值操作（用 `hash_map` 把同值合并，`INCREASEWEIGHT` / `MULWEIGHT` / `DIVWEIGHT` / `SETWEIGHT` 走 `applyWeightChange`）。这条分派解释了为什么「改一个成员的权重」最终是重写整段：weighted set 的更新先把旧段全部读进 hash map，在 map 上改权重，最后再整段写回 store。

<figure class="wiki-viz" data-viz="vespa-mva-collection-state" data-kind="collection-state" data-title="一篇文档的多值集合此刻的成员与权重状态"></figure>

## 数据结构长什么样

### MultiValueMapping 的两层索引

看 `multi_value_mapping.h`：`MultiValueMapping` 继承 `MultiValueMappingBase`，模板参数是元素类型 `ElemT` 与引用类型 `RefT = EntryRefT<19>`。私有成员 `ArrayStore _store` 存所有文档的段；基类里的 `_indices` 是按 docid 索引的引用数组。`get(docId)` 的实现是 `_store.get(acquire_entry_ref(docId))`，`getDataForIdx(idx)` 绕过 docid 直接按 ref 取段。构造期用 `optimizedConfigForHugePage` 配大页与小页、最大 type id、min entries per new buffer、grow factor 与 `enable_free_lists`——这意味着 store 的内部是按元素数量分型（不同 buffer type）并为频繁变长的集合留了空闲链表，而不是每文档一次分配。`getAddressSpaceUsage` / `getArrayStoreMemoryUsage` 把 store 的地址空间与内存占用报给上层统计。

### WeightedValue 的布局与比较语义

`WeightedValue<T>` 的 `_v` 与 `_w` 排在一起，`value()` / `value_ref()` 取值，`weight()` 取权。值得留意它的比较运算符：`operator==` / `<` / `>` 只比 `_v`，完全不看 `_w`。这是 weighted set 语义的关键——集合以值作为身份，权重只是附加属性；所以 `wset_inserted` 能用值作哈希键把同一标签的多次变更合并，而 `cull_values` 也能按值找 tombstone。反过来，array 版本的元素没有权重，值本身就足以定位。

### Word 视图的三种形态

`make_read_view(ArrayTag<ValueType>, stash)` 在 `M == ValueType` 时返回 `RawMultiValueReadView<M>`（零拷贝，直接暴露 store 里的 span），否则返回 `CopyMultiValueReadView<ValueType, M>`（逐元素转换，例如把 `AtomicEntryRef` 经字典还原成字符串）。`make_read_view(WeightedSetTag<ValueType>, stash)` 同理，在 `M == WeightedValue<ValueType>` 时返回原始视图，否则拷贝成 `WeightedValue<ValueType>` 视图。读视图的生命周期由传入的 `Stash` 管理，读者只在自己持有的 generation guard 内使用——这与 Vespa 其他单写多读结构一致。

### 编译实例化的完整矩阵

`multivalueattribute.cpp` 末尾把模板实例成一张完整矩阵：裸值版覆盖 int8/int16/int32/int64/float/double，加权版覆盖同样的六种 `WeightedValue<T>`，枚举版覆盖 string 与五种数值的 `AtomicEntryRef`，枚举加权版再覆盖同样六种。这份矩阵说明一件事：Vespa 在编译期就把「底层类型 × 集合形态 × 是否字典压缩」全部展开，运行期不再做类型分支。每种实例共享同一份 `multivalueattribute.hpp` 算法，差异只在 `M` 是不是 `WeightedValue`、是不是 `AtomicEntryRef`。读视图的 Raw/Copy 分派也建立在这张矩阵上——若请求的类型与实例化时的 `M` 一致就走零拷贝，否则在 `CopyMultiValueReadView` 里逐元素转换。

### 变更日志的几种 opcode

`apply_attribute_changes_to_array` 处理 `CLEARDOC`（清空新值并清 tombstone）、`REMOVE_ELEMENT`（按下标 erase）、`APPEND`（用 `ValueBuilder<M>::build(data, current->_weight)` 构造新元素）、`ASSIGN_ELEMENT`（按下标覆盖，权重记 1）、`REMOVE`（记 tombstone 延迟到最后统一剔除）。`apply_attribute_changes_to_wset` 则处理 `CLEARDOC`（清 hash map）、`APPEND`（写 map，覆盖旧权重）、`REMOVE`（erase key）、以及四类权重变更。权重变更的范围由一个区间判断给定：`current->_type >= ChangeBase::INCREASEWEIGHT && current->_type <= ChangeBase::SETWEIGHT`。这些 opcode 是变更向量的语义，`extractChangeData` 负责把具体 `Change` 拆成数据与非原子值。

### 零权重与缺失成员的开关

weighted set 更新里有两个分支值得单列：`if (existing->second == 0 && getInternalCollectionType().removeIfZero())` 会从 map 里删掉该成员；若成员不存在，只有 `createIfNonExistant()` 为真时才按 `applyWeightChange(0, *current)` 从 0 起算新权重并插入。这两处把声明期的 `removeIfZero` / `createIfNonExistant` 开关落到了写入路径——上一页讲的 `Attribute` 在构造时从 weighted set 类型读出这两个布尔量并导出到 cfg，C++ 侧在这里消费它们。换句话说，「权重改成 0 是否删成员」在 Java 声明期就定了，C++ 只在写时照办。

<figure class="wiki-viz" data-viz="vespa-mva-curve-plot" data-kind="curve-plot" data-title="权重阈值放宽时命中集合的扩张曲线"></figure>

## 怎么实现的

### 第一步：构造期把映射配置好

`MultiValueAttribute` 构造器做一件事：用 `MultiValueMapping::optimizedConfigForHugePage(array_store_max_type_id, HUGEPAGE_SIZE, NORMAL_PAGE_SIZE, default_max_buffer_size, 8 * 1024, cfg.getGrowStrategy().getMultiValueAllocGrowFactor(), enable_free_lists)` 建配置，再以 `default_max_buffer_size`、grow strategy 与内存分配器构造 `_mvMapping`。`enable_free_lists` 在这个命名空间里被常量设为 true。这一步决定段存储用大页、按元素数量分型、开启空闲链表——后面所有按文档读写都建立在这个之上。

### 第二步：addDoc 扩映射并在必要时推进代际

`addDoc(DocId& doc)` 先判断 `_mvMapping.isFull()`，记下是否需要 incGen，然后调 `_mvMapping.addDoc(doc)`、`incNumDocs()`、`updateUncommittedDocIdLimit(doc)`。`onAddDoc(doc)` 给子类一个扩展钩子，返回是否改了底层结构；只要任一处理导致结构扩张，就 `incGeneration()` 推进代际，否则 `reclaim_unused_memory()` 回收。`onAddDocs(lidLimit)` 则一次性 `_mvMapping.reserve(lidLimit)` 预留空间。代际推进与回收成对出现，保证持有旧读视图的读者还能安全读完。

### 第三步：读路径按 docid 取段

`getValueCount(doc)` 先挡 `doc >= getNumDocs()` 返回 0，再 `_mvMapping.get(doc).size()`。`getWeight(doc, idx)` 取段后判断 `idx < values.size()`，越界返回 1，否则返回 `multivalue::get_weight(values[idx])`。`getTotalValueCount()` 直接问 `_mvMapping.getTotalValueCnt()`。注意 `getWeight` 的越界默认值是 1 而不是 0——这与 array 语义「没有权重概念，成员权重恒为 1」一致，也让 weighted set 里缺失下标的访问不至于返回误导性的 0。

### 第四步：变更进入后先按文档分组

`applyAttributeChanges` 拿 `this->_changes.getDocIdInsertOrder()` 得到按 docid 插入顺序排列的变更迭代器。外层循环每次锁定一个 docid，内层先把同一 docid 的所有变更扫一遍，找最后一个 `CLEARDOC` 的位置——若有，就把当前指针直接跳到那条 clear，之前的变更全部作废。这是个省事而重要的优化：一次文档重建前的所有旧变更不必逐条回放。随后从 `_mvMapping.get(doc)` 取旧值段，按集合类型进入 array 或 wset 分支。

### 第五步：array 分支做位置级重算

array 分支把旧段拷进 `ValueVector new_values`，建 `Tombstones` hash map。遍历变更：`REMOVE` 只记 `tombstones[data] = new_values.size()` 把「该值在此位置之后全删」记下来；`REMOVE_ELEMENT` 与 `ASSIGN_ELEMENT` 先 `cull_values` 把已标记的 tombstone 从当前新值里剔掉，再按下标操作；`APPEND` 把 `ValueBuilder<M>::build(data, weight)` 的结果追加。循环结束再 `cull_values` 一次。`cull_values` 的实现是遍历新值，遇到 tombstone 里记录的位置 `<=` 当前下标就跳过该元素——这让「删除」能在一次遍历里完成，而不是每删一个值就移动一次数组。

### 第六步：wset 分支做值级重算

wset 分支先把旧段拆进 `hash_map<NonAtomicValueType, int32_t> wset_inserted`：键是值，值是权重。map 大小按 `(old_values.size() + max_elems_inserted) * 2` 预留，减少 rehash。`APPEND` 直接用 `current->_weight` 覆盖该键的权重；`REMOVE` 删键；四类权重变更用 `applyWeightChange` 在旧权重上做加/乘/除/赋值。这里能看到 `applyWeightChange` 定义在 `AttributeVector` 里而不在这个模板内——`MultiValueAttribute` 通过 `this->applyWeightChange(...)` 复用基类逻辑，array 与 wset 共用同一套权重算术。处理完所有变更后，用 `wset_inserted.for_each` 把 map 重新物化成 `std::vector<M>`，每个元素经 `ValueBuilder<M>::build(value, weight)` 变回带权结构。

### 第七步：整段写回并更新统计

两个分支最后都调 `checkSetMaxValueCount(new_values.size())` 与 `docValues.emplace_back(doc, std::move(new_values))`。返回的 `DocumentValues` 交给上层统一替换底层段（这里不直接调 `_mvMapping.set`，因为上层还要处理枚举字典等协作）。`checkSetMaxValueCount` 只在高水位时更新 `_highestValueCount`，供上层统计与容量规划使用。换句话说，一次权重更新走到这里虽然重算了本文档整段，但只影响这一篇文档，不会触碰其他文档的段——这正是分段存储的好处。

### 第八步：读取侧如何按权重筛成员

以上述写入形成的段为基础，搜索期特征读到的是读视图。`attributefeature.cpp` 的 `WeightedSetAttributeExecutor::execute` 先把属性填进 `_buffer`，逐元素比较 `_buffer[i].getValue()` 与查询给的 `_key`，命中后输出 `value`、`weight`、`contains`、`count` 四个数；权重就是 `_buffer[i].getWeight()`，阈值过滤可以在 ranking 表达式里拿这个输出做比较。`dotproductfeature.cpp` 的 `SingleDotProductByWeightedValueExecutor::execute` 更直接：从 `IWeightedSetReadView` 取 `get_values(docId)` 的 span，线性找 `values[i].value() == _key`，找到就输出 `values[i].weight() * _value`，否则输出 0。两条路径都只读当前 docid 的段，不跨文档扫描——这就是「权重阈值筛成员不用扫别的文档」的具体落点。

### 第九步：清理与缩容

`clearDocs(lidLow, lidLimit, ...)` 把一段 lid 交给 `_mvMapping.clearDocs`，并在回调里 `clearDoc(docId)`；`onShrinkLidSpace()` 按 `getCommittedDocIdLimit()` 调 `_mvMapping.shrink` 并重设 doc 数。`populate_address_space_usage` 把 `_mvMapping.getAddressSpaceUsage()` 记入 `AddressSpaceComponents::multi_value`。这些收尾路径与 `addDoc` 的代际推进配合，构成「扩张—使用—回收」的完整生命周期。

回看九步，`MultiValueAttribute` 的机制可以概括为：用 `_mvMapping` 把每篇文档映射成一段变长加权元素，读取靠类型安全的读视图按 docid 取 span，写入靠按文档分组的变更重算整段，而 array 与 weighted set 两种语义通过模板参数 `M` 和两条 opcode 分支统一在同一骨架里。权重阈值过滤之所以便宜，正是因为段是按文档切分的；权重改动之所以要重写整段，正是因为值段以连续数组形式存在 store 里。

## 一次操作里数据怎么变

拿一篇文档走一遍。初始文档 docid=7，weighted set 段是 `[("sports",9), ("news",3), ("ai",7)]`，底层 store 里这段连续存着三个 `WeightedValue<string>`（真实实现里 string 走枚举，值位是 `AtomicEntryRef`，这里用字符串代替以便阅读），`_indices[7]` 指向这段的 `EntryRef`。

第一步，喂入增量更新：把 `news` 的权重乘 2，再删掉 `ai`。更新先变成两条 `Change`，按 docid 冒泡到 `applyAttributeChanges`。它看到 `hasWeightedSetType()` 为真，进入 `apply_attribute_changes_to_wset`。旧段被读进 `wset_inserted` map，得到 `{"sports":9, "news":3, "ai":7}`。

第二步，回放变更：`MULWEIGHT` 命中 `news`，`applyWeightChange(3, change)` 按 `weight * change._weight` 得到 6，map 变成 `{"sports":9, "news":6, "ai":7}`；`REMOVE` 命中 `ai`，map  erase 掉该键，剩 `{"sports":9, "news":6}`。如果此时 `removeIfZero()` 为真而某成员权重变 0，还会在写回前把它从 map 里删掉；若更新的是一个原本不存在的值且 `createIfNonExistant()` 为假，这条变更会被忽略。

第三步，物化写回：`for_each` 遍历 map，用 `ValueBuilder<WeightedValue<string>>::build(value, weight)` 生成两个新元素，顺序由 hash map 决定（这是实现的一个可见细节：weighted set 段内的顺序不保证与插入顺序一致）。`checkSetMaxValueCount(2)` 更新统计，新段交给上层替换 store 里 docid=7 的那段，旧段因为可能还有读者持有而进入待回收，等代际推进后才释放。

第四步，查询时：ranking 表达式求 `attribute(tags).weight`，`WeightedSetAttributeExecutor` 把 docid=7 的段填进 buffer，线性找到键 `sports`，输出 weight=9；若表达式写 `weight > 5`，命中；若查一个不存在的键，`contains` 输出 0、`weight` 输出 0，不会误命中。若用 `dotproduct(tags, queryVector)`，走的是 `SingleDotProductByWeightedValueExecutor`，它从读视图取 span、按键找 `weight()`、乘查询侧的值输出。两个执行器都不读其他文档的段。

第五步，若这时把 `news` 权重从 6 改到 0 且 `removeIfZero()` 为真：wset 分支在 `applyWeightChange` 后检查 `existing->second == 0`，直接 erase `news`，写回后的段只剩 `sports`。若 `createIfNonExistant()` 也为真，一个原本不存在的值可以从 0 起算插入——这两个开关让「权重归零」在不同声明下有完全不同的结果。把这条路径与上一页 `Attribute` 的导出逻辑连起来看：用户在 `.sd` 里写的 weighted set 参数，经 Java 构造期读出、cfg 导出、C++ 侧 `getInternalCollectionType()` 读取，最终决定的是这段内存里的成员会不会被删。

第六步，看查询侧两种读法的差异。若 ranking 表达式只想要「这个标签有没有、权重多少」，`WeightedSetAttributeExecutor` 会把段填进 buffer 后线性查键，输出四个标量：`value`、`weight`、`contains`、`count`。若表达式是 `dotproduct(tags, queryVector)`，走的是另一条：`SingleDotProductByWeightedValueExecutor` 从 `IWeightedSetReadView` 取 `get_values(docId)` 的 span，按键找到 `weight()` 后乘查询侧 `_value` 输出。两条路径都只针对当前 docid，差别只在「按单个键取值」还是「按查询向量逐键累加」。当阈值是 5 时，`sports`(9) 通过、`news`(6) 通过；阈值升到 8 就只剩 `sports`——阈值本质上是精度与召回的调节钮，放宽（降低）会让更多成员命中，同时也把低权重噪声放进来。

## 关键取舍

**分段存储 vs 定长列。** 每文档一段变长数组让成员数不定的集合天然落位，代价是段内顺序不保证、`_indices` 多一层间接、以及改一个成员要重写整段。定长列可以原地改一格，却要为最大成员数预留空间。Vespa 把 array 与 weighted set 都归到这套分段骨架，等于用「按文档重算」换来了成员数自由。

**原始读视图 vs 拷贝读视图。** `M` 恰好等于请求类型时返回零拷贝视图，否则逐元素转换。这避免了为每种组合写一套访问器，代价是枚举属性（字符串或数值经 `AtomicEntryRef` 间接）在读取时要额外走字典还原。`IWeightedSetReadView<T>` 把这条差异藏在类型标签背后，调用方只看到 `get_values(docid)`。

**hash map 重算 vs 就地更新。** weighted set 分支选择把旧段读进 hash map 再物化，而不是在 store 里原地改权重。这让同值的多次变更能合并、让 removeIfZero / createIfNonExistant 有统一的落点，代价是一次更新要遍历旧段、重建 map、再写回新段。对「少量成员、频繁小改」的场景，这条路径比原地改更重，但换来了语义清晰与枚举压缩的兼容。

**按值比较 vs 按权重比较。** `WeightedValue` 的 `==` / `<` / `>` 只看值不看权重，集合身份由值决定。这让基于值的去重、删除、查找都成立；代价是「权重相同的两个不同成员」不会被当成同一个，也不会因为权重变化而改变集合结构。

## 边界与常见误解

- **误解一：`MultiValueAttribute` 是属性列的顶层类。** 不是。它是模板，实际列由 `multivalueattribute.cpp` 里那批显式实例化生成，分别绑定不同的基类 `B` 与成员类型 `M`；顶层入口是 `AttributeVector` / `IAttributeVector`。
- **误解二：array 属性的每个成员也有独立权重。** 没有。array 分支里 `ASSIGN_ELEMENT` 用 `ValueBuilder::build(data, 1)` 写死权重 1，`get_weight(const T&)` 对裸值返回 1；只有 weighted set 分支才存真实权重。
- **误解三：改一个标签的权重只改那一个格子。** 不对。weighted set 分支先把整段读进 `wset_inserted` hash map，改完再整段物化写回；请求只影响一篇文档的段，但段内所有成员都被重新构造了一遍。
- **误解四：段内成员顺序与插入顺序一致。** 不一致。wset 分支用 hash_map 收集再 `for_each` 物化，顺序由哈希决定；array 分支才保持位置语义（且 REMOVE 会按 tombstone 剔除）。
- **误解五：权重归零一定删成员。** 不一定。只有 `getInternalCollectionType().removeIfZero()` 为真才删；该开关来自声明期 weighted set 配置，缺省并非总是开。
- **误解六：更新一个不存在的成员总会创建它。** 不会。只有 `createIfNonExistant()` 为真时才从 0 起算插入，否则该变更被静默忽略。
- **误解七：`getWeight(doc, idx)` 越界返回 0。** 返回 1。`multivalueattribute.hpp` 里越界分支写的是 `return 1`，与 array 语义「无权重概念」一致。
- **误解八：读视图可以直接跨代际持有。** 不行。读视图由 `Stash` 持有，注释明确要求读者先有 generation guard；写侧在结构扩张时 `incGeneration()`，旧段要等读者退出才回收。
- **误解九：权重阈值过滤会扫全列。** 不会。`attributefeature.cpp` 与 `dotproductfeature.cpp` 的执行器都按当前 docid 从读视图取 span，只遍历这一篇文档的成员。
- **误解十：`WeightedValue` 的相等比较含权重。** 不含。`operator==` 只比 `_v`；权重是附加属性，不参与集合成员的身份判定。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `searchlib/src/vespa/searchlib/attribute/multivalueattribute.h` | `MultiValueAttribute`、`IMultiValueAttribute`、`getWeight`、`getValueCount`、`applyAttributeChanges` | 模板声明、读视图入口与变更重算骨架 |
| `searchlib/src/vespa/searchlib/attribute/multivalueattribute.hpp` | `apply_attribute_changes_to_array`、`apply_attribute_changes_to_wset`、`applyWeightChange`、`checkSetMaxValueCount`、`cull_values` | 两条分支的按文档重算实现 |
| `searchlib/src/vespa/searchlib/attribute/multi_value_mapping.h` | `MultiValueMapping`、`get`、`set`、`make_read_view`、`getAddressSpaceUsage` | 文档到变长段的映射与 store 统计 |
| `searchlib/src/vespa/searchcommon/attribute/multivalue.h` | `WeightedValue`、`get_weight`、`get_value`、`ValueBuilder` | 值 + 权重的元素结构与泛型取值 |
| `searchlib/src/vespa/searchcommon/attribute/i_multi_value_attribute.h` | `IMultiValueAttribute`、`make_read_view`、`ArrayTag`、`WeightedSetTag` | 类型安全的读视图标签分派 |
| `searchlib/src/vespa/searchcommon/attribute/i_multi_value_read_view.h` | `IMultiValueReadView`、`IWeightedSetReadView`、`get_values` | 读视图按 docid 取 span 的统一接口 |
| `searchlib/src/vespa/searchlib/features/attributefeature.cpp` | `WeightedSetAttributeExecutor`、`getWeight` | 权重特征输出 value/weight/contains/count |
| `searchlib/src/vespa/searchlib/features/dotproductfeature.cpp` | `IWeightedSetReadView`、`get_values`、`weight` | 点积特征按键取权重 |

## 参考

- [Vespa 官方文档：属性字段参考](https://docs.vespa.ai/en/reference/schema-reference.html#attribute)
- [Vespa 官方文档：weighted set 属性](https://docs.vespa.ai/en/reference/schema-reference.html#weightedset)
- [Vespa 源码仓库：multivalueattribute.h](https://github.com/vespa-engine/vespa/blob/master/searchlib/src/vespa/searchlib/attribute/multivalueattribute.h)

## 与主核 / AI 的关系

**与主核的关系**：`MultiValueAttribute` 对应主核里「数组列 / 多值列」的存储形态。主核通常把变长值放进独立的 toast 或元素表，用行定位符间接寻址；Vespa 用 `_indices` + `ArrayStore` 的 ref 表做同样的事，并把读写都按文档分段。差别在于 Vespa 把权重作为元素结构的一部分内建进列，主核若要表达「标签 + 权重」通常得另建子表或复合类型。值得借鉴的是「一次更新只重算一篇文档的段」这一边界：它把写放大限制在单文档内，而主核的变长列更新往往还要处理跨页与 WAL。主核值得坚持的是把这类写放大做成可 `EXPLAIN ANALYZE` 的统计；Vespa 这里只暴露 `_highestValueCount` 与地址空间用量，查询侧看不到一次权重更新实际重写了多少元素。

**与 AI 工程的关系**：给 agent 的检索 schema 里，带权标签是非常常见的形态（兴趣权重、类别置信度、路由偏好）。`MultiValueAttribute` 给出三条可迁移的纪律：其一，把集合成员做成「值 + 权重」的成对结构，让阈值过滤与点积都只遍历当前文档的段；其二，把增量更新收敛成变更日志按文档重算，避免跨文档写放大；其三，把 removeIfZero / createIfNonExistant 这类语义开关前移到声明期，在写入路径只做消费。给 LLM 生成检索配置时，同样应该在部署前回答「这个集合建成 array 还是 weighted set、权重归零会怎样、阈值过滤走哪条读视图」，而不是等线上召回异常再回头查。
