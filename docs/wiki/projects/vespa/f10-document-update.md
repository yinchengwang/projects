---
project: vespa
feature: document-update
title: DocumentUpdate：增量更新与字段路径修改
page_type: feature
schema_version: 2
refs:
  - path: document/src/main/java/com/yahoo/document/DocumentUpdate.java
    symbols: [DocumentUpdate, applyTo, prune, addFieldUpdate, addFieldPathUpdate, id2FieldUpdates, fieldPathUpdates, verifyType, createIfNonExistent]
  - path: document/src/main/java/com/yahoo/document/update/FieldUpdate.java
    symbols: [FieldUpdate, applyTo, valueUpdates, addValueUpdate, checkCompatibility]
  - path: document/src/main/java/com/yahoo/document/update/ValueUpdate.java
    symbols: [ValueUpdate, createAssign, checkCompatibility]
  - path: document/src/main/java/com/yahoo/document/fieldpathupdate/FieldPathUpdate.java
    symbols: [FieldPathUpdate, setFieldPath, setWhereClause, applyTo, getUpdateType, Type]
  - path: document/src/main/java/com/yahoo/document/fieldpathupdate/AssignFieldPathUpdate.java
    symbols: [AssignFieldPathUpdate, DocumentCalculator, ModificationStatus, getIteratorHandler, ARITHMETIC_EXPRESSION]
  - path: document/src/main/java/com/yahoo/document/fieldpathupdate/AddFieldPathUpdate.java
    symbols: [AddFieldPathUpdate, IteratorHandler, CollectionFieldValue]
  - path: document/src/main/java/com/yahoo/document/FieldPath.java
    symbols: [FieldPath, FieldPathEntry, getResultingDataType, startsWith, newInstance]
  - path: document/src/main/java/com/yahoo/document/datatypes/FieldPathIteratorHandler.java
    symbols: [FieldPathIteratorHandler, ModificationStatus, IndexValue, getVariables, onComplex]
---

# DocumentUpdate：增量更新与字段路径修改

## 先讲个场景

一篇音乐文档有十几个字段：标题、歌手、标签数组、每张唱片的结构体列表。现在只想把播放数加一、给标签数组追加一个词。把整篇文档读出来、改两个字段、再写回去，在网络上要传完整文档，在内容节点上要重建整棵字段树，还要跟其他写操作争夺版本。Vespa 提供的办法是发一条 `DocumentUpdate`：它里面只装"要改哪几个字段、怎么改"的指令，不装文档全文。

`DocumentUpdate` 内部有两条并行的通道。一条是 `Map<Integer, FieldUpdate> id2FieldUpdates`，按字段 id 存整字段的增量操作，适合"给计数器加一""清空某字段""整体替换某字段"；另一条是 `List<FieldPathUpdate> fieldPathUpdates`，适合"改数组第 3 个元素里的结构体字段""给 map 里 key 为 X 的值赋值"。后者要先把字符串路径（例如 `songs[2].title`）编译成 `FieldPath` 对象，它是一串 `FieldPathEntry`，每个条目要么按结构体字段名下钻，要么按数组下标、map 键定位。

这里有个必须点破的事实：源码注释明确写着"Each field update is applied atomically, but the entire document update is not"——**单个字段更新是原子的，但整次更新不是**。也就是说，一条 `DocumentUpdate` 里有两个字段更新时，第一个成功、第二个抛异常，文档就会停在一个中间状态。这与"整次更新要么全成功要么全失败"的直觉相反，也是理解这一页最关键的边界。这一页讲清两条通道怎么建、怎么应用、原子性到底覆盖到哪一层，以及字段路径为什么必须写全层级。

<figure class="wiki-viz" data-viz="vespa-docupdate-fieldpath-tree" data-kind="tree-ops" data-title="字段路径在文档结构上逐段下钻定位目标值"></figure>

## 一句话职责

`DocumentUpdate` 携带两类指令——按字段 id 索引的 `FieldUpdate`（内部是若干 `ValueUpdate`）和按路径定位的 `FieldPathUpdate`（内含 `FieldPath` 与可选 `whereClause`），`applyTo(Document)` 先校验类型再依次套用；每个 `FieldUpdate` 内部原子，整次更新不保证原子。

## 机制是什么

### 两类更新，两套容器

`DocumentUpdate` 的状态只有五个字段：`DocumentId docId`、`Map<Integer, FieldUpdate> id2FieldUpdates`、`List<FieldPathUpdate> fieldPathUpdates`、`DocumentType documentType`、`Boolean createIfNonExistent`。前两个容器对应两条更新通道：map 保证同一字段只出现一次（键是字段 id），list 允许任意多条路径更新共存。

为什么整字段更新用 map、路径更新用 list？因为整字段更新的"同一字段多条操作"可以合并进一个 `FieldUpdate` 的 `valueUpdates` 列表里顺序执行；而路径更新彼此可能指向同一字段的不同位置，无法用字段 id 做键去重，只能按加入顺序逐条应用。`addFieldUpdate` 遇到同 id 的旧更新时调用 `prevUpdate.addAll(update)` 把新内容并进去，`addFieldPathUpdate` 则直接 `fieldPathUpdates.add(...)`。

### 一个 FieldUpdate 是一串 ValueUpdate

`FieldUpdate` 持有 `Field field` 和 `List<ValueUpdate> valueUpdates`。`ValueUpdate` 是抽象基类，具体变体包括 `AssignValueUpdate`（整体赋值）、`ClearValueUpdate`（清空）、`AddValueUpdate`（往集合加元素）、`RemoveValueUpdate`（从集合删元素）、`ArithmeticValueUpdate`（算术增减）、`MapValueUpdate`（改 map 项），以及针对张量的 `TensorAddUpdate` / `TensorModifyUpdate` / `TensorRemoveUpdate`。`addValueUpdate` 在加入前调用 `valueUpdate.checkCompatibility(field.getDataType())`，类型不符当场抛异常——这是构造期的防线，把错误挡在发送之前。

### 路径更新是"路径 + 条件 + 处理器"三件套

`FieldPathUpdate` 有四个关键字段：`FieldPath fieldPath`、`DocumentSelector selector`、`String originalFieldPath`、`String whereClause`，外加 `Type updType`（ASSIGN/REMOVE/ADD 三选一）和 `DocumentType docType`。构造时先 `setWhereClause`（把 where 字符串解析成 `DocumentSelector`），再 `setFieldPath`（调 `docType.buildFieldPath(fieldPath)` 把路径字符串编译成 `FieldPath`）。所以路径的合法性在构造期就校验完了，不会拖到应用期。

三种具体子类各提供一个 `FieldPathIteratorHandler`：`AssignFieldPathUpdate` 有简单赋值与算术表达式两个处理器，`AddFieldPathUpdate` 的处理器往集合里加元素，`RemoveFieldPathUpdate` 的处理器删除命中的值。处理器决定"走到目标位置后干什么"，`FieldPath` 决定"怎么走到那里"。

### FieldPath 是一串不可变条目

`FieldPath` 只包一个 `List<FieldPathEntry> list`，构造时用 `Collections.unmodifiableList` 包起来。`FieldPathEntry.getType()` 有五种：`STRUCT_FIELD`（结构体字段，渲染成 `.name`）、`ARRAY_INDEX`（数组下标 `[n]`）、`MAP_KEY`（键 `{k}`）、`MAP_ALL_KEYS`（`.key`）、`MAP_ALL_VALUES`（`.value`）、`VARIABLE`（变量 `[$v]` 或 `{$v}`）。`toString()` 按条目类型还原出路径文本，`getResultingDataType()` 返回最后一条目的类型，`startsWith` 判断一个路径是否是另一个的前缀。这些能力让路径既能被序列化传输，也能被反序列化端重建。

### 每个字段更新原子，整次更新不原子

`DocumentUpdate` 的类注释是这一页最该记住的一句话：每个 `FieldUpdate` 对文档的修改是原子的，但整个 `DocumentUpdate` 不是。`applyTo` 的顺序是先遍历 `id2FieldUpdates.values()` 逐个 `fieldUpdate.applyTo(doc)`，再遍历 `fieldPathUpdates` 逐个 `fieldPathUpdate.applyTo(doc)`。任何一步抛异常，方法直接退出，前面已经应用成功的更新不会回滚。这是源码明确承认的语义，不是缺陷隐瞒。

<figure class="wiki-viz" data-viz="vespa-docupdate-apply-machine" data-kind="step-machine" data-title="增量更新逐条套用到文档的推进过程"></figure>

## 数据结构长什么样

### DocumentUpdate 的五个字段

```java
public class DocumentUpdate extends DocumentOperation implements Iterable<FieldPathUpdate> {
    private DocumentId docId;
    private final Map<Integer, FieldUpdate> id2FieldUpdates;
    private final List<FieldPathUpdate> fieldPathUpdates;
    private DocumentType documentType;
    private Boolean createIfNonExistent;
}
```

`CLASSID = 0x1000 + 6` 是它在 vespa 序列化框架里的类 id。三个构造函数分别对应：正常构造（给定 docType 与 docId，初始化两个空容器）、从 `DocumentUpdateReader` 读回（先建空容器再 `reader.read(this)`）、拷贝构造（浅拷贝两个容器——`new HashMap<>(update.id2FieldUpdates)` 与 `new ArrayList<>(update.fieldPathUpdates)`）。`equals` 把 docId、documentType、两个容器、createIfNonExistent、`getCondition()` 全部纳入比较，说明条件也是更新身份的一部分。

### ValueUpdate 家族与 FieldUpdate 的协作

`FieldUpdate.applyTo` 对每个 `ValueUpdate` 做同一套流程：拿 `doc.getFieldValue(field)` 得到旧值；旧值不存在就 `dataType.createFieldValue()` 造一个空的；`newValue = vupd.applyTo(oldValue)`；若返回 `null` 就 `doc.removeFieldValue(field)`，否则 `doc.setFieldValue(field, newValue)`。这里有个细节：第一次 `ValueUpdate` 造出的空 `FieldValue` 并没有立刻写回文档，只有后续 `setFieldValue` 才落盘；如果 `vupd.applyTo` 抛异常，文档保持原样——这正是"单个 FieldUpdate 原子"的实现基础。

### FieldPathUpdate 的字段与三种类型

```java
public abstract class FieldPathUpdate {
    public enum Type { ASSIGN(0), REMOVE(1), ADD(2); }
    private FieldPath fieldPath;
    private DocumentSelector selector;
    private String originalFieldPath;
    private String whereClause;
    private final Type updType;
    private final DocumentType docType;
}
```

`Type.valueOf(int code)` 把序列化里的整数码还原成枚举，未知码抛"Field path update type N not supported"。`create(Type, DocumentType, DocumentUpdateReader)` 是工厂，按类型造出三种子类之一。`getOriginalFieldPath()` / `getOriginalWhereClause()` 保留原始字符串，方便 `toString()` 与诊断——编译后的 `FieldPath` 是结构化对象，但日志里人要看的是原始写法。

### 一张更新类型对照表

| 通道 | 容器 | 定位方式 | 典型用途 |
|---|---|---|---|
| 整字段 | `Map<Integer, FieldUpdate>` | 字段 id | 计数器 +1、整体赋值、清空 |
| 路径 | `List<FieldPathUpdate>` | `FieldPath` 条目序列 | 数组第 n 项、map 键、结构体嵌套字段 |
| 条件 | `getCondition()` | 文档选择器 | 只有满足谓词才应用 |
| 缺失处理 | `createIfNonExistent` | 布尔开关 | 目标文档不存在时先造空文档 |

### 条件与标志位的存放方式

`DocumentUpdate` 继承 `DocumentOperation`，条件通过 `getCondition()` / `setCondition()` 存取，并不在本类自己的字段里。构造函数的三态字段 `Boolean createIfNonExistent` 用包装类型而非基本类型，是为了在序列化与 `equals` 里区分"调用方没设置"和"显式设为 false"两种状态——`getOptionalCreateIfNonExistent()` 把这个三态原样暴露为 `Optional<Boolean>`。`hashCode()` 没有把 `createIfNonExistent` 算进去，而 `equals()` 算了，这是实现现状与 `equals`/`hashCode` 契约不完全一致的地方，读源码时不必替它圆场，但要知道实际行为：内容相同、仅 `createIfNonExistent` 不同的两个更新，`equals` 为 false，哈希码却可能相同。

`CLASSID = 0x1000 + 6` 是它在 vespa 序列化框架里的身份号，与 `DocumentPut`、`DocumentRemove` 等操作共享同一套 `Identifiable` 编号空间。序列化时靠这个 id 让反序列化端知道该造哪个操作对象；`serialize(DocumentUpdateWriter)` 把整个对象交给写入器，反向则由 `DocumentUpdate(DocumentUpdateReader)` 先建空容器再 `reader.read(this)` 填回。`FieldPathUpdate` 也有对称的一对：子类各自实现 `serialize`，反序列化用 `FieldPathUpdate.create(Type, DocumentType, DocumentUpdateReader)` 工厂按类型码分派。

### 字段路径的内部表示

`FieldPath` 只持一个 `private final List<FieldPathEntry> list`，构造时用 `Collections.unmodifiableList` 包成只读；空路径用 `List.of()`。`FieldPathEntry` 每条记录一个 `Type` 与对应载荷：结构体字段带 `Field` 引用，数组下标带整数 index，map 键带 `FieldValue` 键，变量带变量名。`FieldPath.toString()` 按条目类型还原文本——结构体字段拼 `.name`（首条不加前导点）、数组下标拼 `[n]`、map 键拼 `{k}`、`.key`/`.value` 对应遍历全部键或值、变量按前驱类型拼成 `[$v]` 或 `{$v}`。

`getResultingDataType()` 返回最后一条目的 `getResultingDataType()`，让反序列化端知道路径末端值的类型；`startsWith(FieldPath other)` 逐条比对，判断一条路径是不是另一条的前缀——这个能力在选择器与路径更新共用同一段路径时很有用。`newInstance(DataType, String)` 是便捷工厂，只是 `fieldType.buildFieldPath(fieldPath)` 的代理。这些方法都不改状态，整条路径是不可变值对象。

<figure class="wiki-viz" data-viz="vespa-docupdate-fork" data-kind="flow-chart" data-title="整字段替换与路径定位两种更新的分叉"></figure>

## 怎么实现的

### 第一步：构造期把路径字符串编译成 FieldPath

`FieldPathUpdate(String fieldPath, String whereClause)` 构造函数里先 `setWhereClause(whereClause)`，再 `setFieldPath(fieldPath)`。`setWhereClause` 在字符串非空时 `new DocumentSelector(whereClause)`，解析失败包成 `IllegalArgumentException`；`setFieldPath` 保存原始串后调 `docType.buildFieldPath(fieldPath)`。`buildFieldPath` 定义在 `DataType` 上，按路径语法逐段解析：遇到结构体字段名就委托 `StructuredDataType.buildFieldPath`，遇到数组下标就委托 `ArrayDataType.buildFieldPath`，遇到 map 键就委托 `MapDataType.buildFieldPath`，层层递归直到路径耗尽。

这意味着 `songs[2].title` 这样的路径在构造时就被拆成"结构体字段 songs → 数组下标 2 → 结构体字段 title"三个条目。如果字段名拼错、下标写成非数字、map 键类型不匹配，错误在**构造期**抛出，不会等到文档已经改到一半才炸。这是整条链上最重要的防线：把路径解析成本前移，应用期只做确定的树上行走。

### 第二步：DocumentUpdate 把两类更新分开存

构造函数把 `id2FieldUpdates` 初始化为 `new HashMap<>()`、`fieldPathUpdates` 初始化为 `new ArrayList<>()`。`fieldUpdates()` 与 `fieldPathUpdates()` 都返回 `Collections.unmodifiableCollection(...)`，外部只能读不能改——更新内容只能通过 `addFieldUpdate` / `addFieldPathUpdate` 这类方法进入，保证 map 的键始终是合法字段 id。

`addFieldUpdate` 先 `int fieldId = update.getField().getId()`，再查 `documentType.getField(fieldId)`，为 null 就抛"Document type 'X' does not have field 'Y'"。这个检查让"给一个不存在的字段发更新"在客户端就失败，而不是到内容节点才被拒。检查通过后，若 map 里已有同 id 的更新且不是同一个对象，就 `prevUpdate.addAll(update)` 把新更新并入旧更新；否则直接 put。

### 第三步：addFieldUpdate 的合并语义

`addAll(ValueUpdate)` 把一个 `FieldUpdate` 里的所有 `ValueUpdate` 追加到另一个的 `valueUpdates` 列表。这个合并让"先赋值再 +1"和"一次性加两条 ValueUpdate"等价——顺序保持不变。源码注释明确说 `setFieldUpdates` 之后不能对顺序做任何假设，因为同字段的更新可能被合并、也可能被重排。所以业务代码若依赖"先清空再加元素"的顺序，必须用同一个 `FieldUpdate` 里的两个 `ValueUpdate` 显式表达，而不是分两次 `addFieldUpdate`。

`addAll(DocumentUpdate update)` 是把整条更新并入另一条：先检查 docId 相等、documentType 相等，不一致抛异常；然后 `addFieldUpdates(update.fieldUpdates())` 加每个字段更新，再逐条 `addFieldPathUpdate`。这个"先校验再合并"的顺序保证不会把别的文档的更新悄悄并进来。

### 第四步：applyTo 的顺序与类型校验

`applyTo(Document doc)` 第一句是 `verifyType(doc)`：若 `!documentType.equals(doc.getDataType())` 就抛"Document … with type … must have same type as update, which is type …"。类型校验放在最前面，意味着类型不匹配时一条更新都不会应用。接着先遍历 `id2FieldUpdates.values()`，再遍历 `fieldPathUpdates`。两个循环之间没有事务边界：第一个循环里某字段更新抛异常，第二个循环根本不会执行，但第一个循环里已经成功的字段更新不会撤销。

这个顺序也解释了为什么路径更新排在后面：整字段更新按字段 id 操作，是粗粒度、确定的；路径更新要走树，可能失败、可能依赖 whereClause 的筛选结果。把确定的先做、复杂的后做，至少保证"简单操作先落地"。但源码没有为"复杂操作失败后回滚简单操作"做任何设计——这是调用方必须自行承担的语义。

### 第五步：FieldUpdate 逐个 ValueUpdate 应用

`FieldUpdate.applyTo` 的核心是那个 for 循环。对每个 `ValueUpdate vupd`：先取旧值 `doc.getFieldValue(field)`；`boolean existed = (oldValue != null)`；如果不存在就 `oldValue = dataType.createFieldValue()` 造空值；`FieldValue newValue = vupd.applyTo(oldValue)`。若返回 null，只在 `existed` 为真时 `doc.removeFieldValue(field)`——也就是说，对一个原本就不存在的字段执行"清空"，不会凭空创建一个再删掉；若返回非 null，则 `doc.setFieldValue(field, newValue)`。

`ValueUpdate` 的六种基本变体各自实现不同的 `applyTo`：`AssignValueUpdate` 直接 `assign` 新值；`ClearValueUpdate` 返回 null 触发删除；`AddValueUpdate` 把值加进集合；`RemoveValueUpdate` 从集合移除；`ArithmeticValueUpdate` 做数值增减；`MapValueUpdate` 按 key 改 map 项。`checkCompatibility` 是每种变体各自实现的钩子，例如 `ArithmeticValueUpdate.checkCompatibility` 要求字段类型是数值型。构造期这道检查让类型错误不会流到应用期。

### 第六步：prune 剪掉不会改变值的更新

`prune(Document doc)` 是发送前的优化：它遍历 `id2FieldUpdates`，对每个非空更新取最后一个 `ValueUpdate last`。若 `last` 是 `AssignValueUpdate` 且文档当前值已经等于 `last.getValue()`，就 `iter.remove()` 把整条更新剪掉；若 `last` 是 `ClearValueUpdate`，则当前值为 null 时剪掉，或者把当前值 clone 后 clear、若与原值相等也剪掉。

为什么只看最后一个 `ValueUpdate`？因为一串更新作用后的最终值由最后一个决定——如果最后一步是赋值，前面所有步骤的效果都被覆盖，只需比较最后一步的目标值与当前值。`prune` 不改变语义，只减少网络传输和内容节点的计算量。注意它只处理 `id2FieldUpdates`，不碰 `fieldPathUpdates`——路径更新可能命中多个位置，剪枝的判定成本高、收益不确定，源码选择不做。

### 第七步：字段路径更新走树上遍历

`FieldPathUpdate.applyTo(Document doc)` 分两种情况。没有 whereClause 时：`handler = getIteratorHandler(doc)`，然后 `doc.iterateNested(fieldPath, 0, handler)`。`iterateNested` 是定义在 `FieldValue` 上的递归方法，按 `FieldPath` 的条目序列一层层下钻：结构体值按字段名找子字段，数组值按下标定位元素，map 值按键定位条目，每走到一个位置就调用 handler 的钩子。数组下标条目还会把 `new FieldPathIteratorHandler.IndexValue(i)` 放进 `handler.getVariables()`，让后续表达式能引用当前下标。

`FieldPathIteratorHandler` 提供四个可扩展点：`doModify(FieldValue fv)` 在命中叶子时执行修改，返回 `MODIFIED` / `REMOVED` / `NOT_MODIFIED`；`onComplex(FieldValue fv)` 决定是否继续深入复杂值；`createMissingPath()` 决定路径中缺失的部分要不要补造；`getVariables()` 拿到遍历过程中积累的下标和键变量。`AssignFieldPathUpdate` 的两个处理器都把 `onComplex` 设为返回 false——赋值只作用于叶子，不深入复合值内部。

### 第八步：whereClause 的筛选与变量注入

有 whereClause 时路径更新走另一条分支：`ResultList results = selector.getMatchingResultList(new DocumentPut(doc))`，得到一个结果列表；源码用 `results.getResults().listIterator(results.getResults().size())` 从末尾往前遍历，对每个 `ResultPair rp`，只有 `rp.getResult() == Result.TRUE` 才处理。每处理一个命中项前先 `handler.getVariables().clear()` 再 `putAll(rp.getVariables())`，把选择器匹配出的变量注入处理器，然后 `doc.iterateNested(fieldPath, 0, handler)`。

倒序遍历不是随意的：路径更新可能改变数组长度或 map 键集合，正序遍历时前面的修改会让后面的下标失效；从后往前走则前面的索引不受影响。`getMatchingResultList` 返回的变量里可能包含 map 的键或数组下标，`AssignFieldPathUpdate.MathAssignIteratorHandler.doModify` 会把 `IndexValue` 转成表达式变量——键是 `FieldValue` 就取 `.getNumber()`，否则取 `.getIndex()`——让 `$key` 这类表达式能在算术更新里引用当前位置。

### 第九步：三种 FieldPathUpdate 的处理器差异

`AssignFieldPathUpdate` 既可以赋字面值也可以赋算术表达式。`setNewValue(FieldValue)` 把 `fieldValue` 设上、`expression` 清空；`setExpression(String)` 反过来。字面赋值走 `SimpleAssignIteratorHandler.doModify`：先检查 `fv.getDataType().equals(newValue.getDataType())`，不等就抛"Trying to assign X of type … to an instance of …"；若 `removeIfZero` 打开且新值是数值 0，返回 `REMOVED`；否则 `fv.assign(newValue)` 返回 `MODIFIED`。算术赋值走 `MathAssignIteratorHandler`：只接受 `NumericFieldValue`，其他类型抛异常；构造 `DocumentCalculator(expression)` 并在 `doModify` 里 `calc.evaluate(doc, vars)` 求值；除以零抛 `IllegalArgumentException` 时被 catch 并当作 `NOT_MODIFIED` 忽略——这是个刻意的容错，让表达式里偶发的除零不至于中断整次更新。

`AddFieldPathUpdate` 的 `IteratorHandler.doModify` 把 `newValues`（一个 `Array`）里的每个元素 `((CollectionFieldValue)fv).add(...)` 加到目标集合。`createMissingPath()` 返回 true，所以数组或 map 不存在时会补造路径。`RemoveFieldPathUpdate` 的处理器做反向删除。三种处理器的 `onComplex` 都返回 false，统一约定：路径更新只改叶子值，不深入复合值内部。

### 第十步：createIfNonExistent 与条件更新

`setCreateIfNonExistent(boolean)` 打开后，文档不存在时先造一个空文档再应用更新。字段 `createIfNonExistent` 是 `Boolean` 而非 `boolean`，`getCreateIfNonExistent()` 只在非 null 且为 true 时返回 true，`getOptionalCreateIfNonExistent()` 则把 null 原样包成 `Optional.empty()`——这个三态设计是为了区分"没设置"和"显式设为 false"，序列化时能如实还原。`equals` 把 `getCreateIfNonExistent()` 纳入比较，`hashCode` 没有纳入——又是一处实现现状与理想契约不完全一致的地方。

条件来自 `DocumentOperation.getCondition()`，`equals` 里用 `Objects.equals(getCondition(), that.getCondition())` 比较。条件与 whereClause 是两层不同的筛选：前者决定整条更新是否作用于某篇文档，后者决定路径更新命中文档内的哪些位置。两者可以在同一条更新里同时存在。

### 第十一步：原子性的真实边界

把第十步和第四步合起来看，原子性有三层。最内层：`ValueUpdate` 拿旧值、造新值、`setFieldValue` 三步在同一个字段更新里，中间不写回文档，所以单个 `FieldUpdate` 对外表现为原子。中间层：`DocumentUpdate.applyTo` 依次应用所有 `FieldUpdate` 和 `FieldPathUpdate`，但没有任何回滚机制，所以整次更新不原子。最外层：`createIfNonExistent` 和 `getCondition()` 影响的是"更新是否发生"，与事务无关。

结论必须写清楚：**一条更新失败不会自动回滚已经成功的部分**。"不会出现半新半旧的文档"这个说法只在单个字段更新内部成立；跨字段、跨路径的更新完全可能留下中间状态。调用方如果要求全有或全无，只能把多个字段的修改打包成一个 `FieldUpdate` 里的多个 `ValueUpdate`（共享原子边界），或者自己实现重试/补偿。这是选材时容易讲错的地方，也是这一页最该守住的事实。

### 第十二步：序列化与反序列化的对称路径

`serialize(DocumentUpdateWriter data)` 只有一句 `data.write(this)`，把更新交给序列化器按 CLASSID 写出。反向构造 `DocumentUpdate(DocumentUpdateReader reader)` 先建空容器，再 `reader.read(this)` 填充。`FieldPathUpdate` 也有对称的 `serialize(DocumentSerializer data)` 与 `FieldPathUpdate(Type, DocumentType, DocumentUpdateReader)` 构造。

反序列化端的 `getFieldPath().getResultingDataType()` 是路径上的关键方法：`VespaJsonDocumentReader` 和 `VespaDocumentDeserializer6` 都拿它来决定把字段路径更新的值按什么类型读回。因为 `FieldPath` 在构造期已经编译好，`getResultingDataType()` 能 O(1) 返回末端类型，读回时不必再解析字符串。这再次说明"构造期编译路径"的设计贯穿了序列化的两端。

### 第十三步：为什么消息里带类型信息而不是只带字节

增量更新要在容器节点与内容节点之间跨进程传输，两端对"这个更新改的是什么类型"必须有一致认识。`DocumentUpdate` 的序列化不仅写出 docId、documentType、条件与两类更新容器，还借 `FieldPath.getResultingDataType()` 把路径末端类型写进消息——这样反序列化端不必持有完整的文档实例就能知道该按 `int` 还是 `string` 读回路径值。对一个需要在网络上传输百万条更新的系统，这项设计省掉了"先取文档再看类型"的往返。

`FieldPathUpdate.Type` 的整数码（ASSIGN=0、REMOVE=1、ADD=2）是另一处跨端契约：发送端由枚举的 `getCode()` 写出，接收端由 `Type.valueOf(int)` 还原，未知码抛"Field path update type N not supported"。三态的 `createIfNonExistent` 则由 `getOptionalCreateIfNonExistent()` 暴露成"没设置 / true / false"三种原样状态，让"调用方显式要求不创建"和"调用方压根没提这事"在协议层可区分。这些编码细节共同保证一条增量更新在跨进程后仍保持原意，而不是退化成一堆失去语义的字节。

## 一次操作里数据怎么变

拿一篇文档和一条更新走完整条链：文档含字段 `plays`（int）、`tags`（string 数组）、`songs`（结构体数组，每个结构体有 `title` 与 `year`）。更新要做三件事：`plays` 加一、`tags` 追加 "new"、"songs[1].year" 赋值为 2024。

| 步 | 动作 | `id2FieldUpdates` | `fieldPathUpdates` | 文档状态 |
|---|---|---|---|---|
| 0 | 构造 `DocumentUpdate` | 空 map | 空 list | 原样 |
| 1 | `addFieldUpdate(plays +1)` | `{plays: [Arithmetic +1]}` | 空 | 原样 |
| 2 | `addFieldUpdate(tags add)` | 增加 `{tags: [Add "new"]}` | 空 | 原样 |
| 3 | `buildFieldPath("songs[1].year")` | 不变 | 编译出三条目路径 | 原样 |
| 4 | `addFieldPathUpdate(assign 2024)` | 不变 | 增加一条 ASSIGN | 原样 |
| 5 | `prune(doc)` | 若 plays 当前不等于目标则保留 | 不处理 | 原样 |
| 6 | `applyTo(doc)` 第一循环 | 每个 FieldUpdate 内部造新值再写回 | 不变 | plays/tags 已改 |
| 7 | `applyTo(doc)` 第二循环 | 不变 | 树上走到 songs[1].year | songs[1].year 已改 |
| 8 | 若第 7 步类型不符抛异常 | 不回滚 | 中途退出 | plays/tags 已改、year 未改 |

第 8 步就是"整次更新不原子"的具体表现：文档停在半新半旧状态。源码没有为这种情况提供任何自动补偿，调用方要么在构造期用 `checkCompatibility` 把类型错误挡掉，要么接受这个语义。

把第 6 步的 FieldUpdate 内部再拆细一层：对 `plays +1`，`ArithmeticValueUpdate.applyTo(oldValue)` 拿到旧值后并不原地修改它——它先 clone 或构造一个新的 `NumericFieldValue`，把增减结果写进新值再返回。`FieldUpdate.applyTo` 拿到这个新值后才 `doc.setFieldValue(field, newValue)`。这个"先造新值、最后一次性写回"的顺序是单字段原子性的技术基础：若 `applyTo` 中途抛异常，文档里原来的 `plays` 值没有被碰过。对 `tags add "new"` 同理：`AddValueUpdate` 在集合副本上做追加，成功后才整体写回。所以"单个 FieldUpdate 原子"并不是靠锁或事务实现的，而是靠"不在中途修改文档"这个约定——每个 ValueUpdate 必须返回新值，而不是偷偷改旧值再返回它。这条约定写在 `ValueUpdate.applyTo` 的契约里，新增自定义 ValueUpdate 时若违反它，原子性就会悄悄失效。

第 3 步的路径编译还值得回头看一眼：`songs[1].year` 被拆成"结构体字段 songs → 数组下标 1 → 结构体字段 year"三个条目后，路径里并不保存"文档当前有几首歌"这个信息。下标 1 是否有效，要到第 7 步 `iterateNested` 真正走到数组时才能判定。也就是说，路径编译只能校验字段名和语法，不能校验运行时数据是否恰好有那个下标——这是构造期校验能力的边界。一个路径字符串完全可能在构造时合法、应用时因为数组太短而找不到目标，此时 `FieldPathIteratorHandler.createMissingPath()` 决定是补造还是跳过。这个分工把"静态合法性"和"运行时可达性"清楚地切成两段。

再看条件与路径筛选叠加的场景：假设整条更新带 `getCondition()` 要求文档状态为 `published`，路径更新又带 whereClause `songs[$i].year > 2000`。两层筛选分别在文档级和文档内位置级生效：条件不满足时整条更新不应用；条件满足但某首歌年份不满足时，只有那一首歌的 year 不被赋值。两层互不干扰，也互不承担对方的责任——这是理解"为什么更新没生效"时最容易混淆的两处。

再看 whereClause 的对照场景：假设路径更新写的是 `songs[$i].year` 且 whereClause 是 `songs[$i].title == "old"`。选择器先跑出一组命中的 `$i` 变量，处理器对每个命中项清空并注入变量，再走一次 `iterateNested`。倒序遍历保证前面命中项对数组的修改不会影响后面尚未处理的下标。

## 关键取舍

**整字段用 map、路径用 list。** map 让同一字段的多次更新自动合并，代价是依赖字段 id 必须存在（构造期就查 `documentType.getField`）；list 保留路径更新的顺序与重复，代价是无法按字段去重。这个选择直接反映了两类更新的语义差异：整字段更新可交换、可合并，路径更新未必。

**构造期编译路径，应用期只走树。** 把 `buildFieldPath` 放在构造函数里，错误在发送前就暴露；代价是构造一条更新的成本略高，且需要完整的 `DocumentType` 才能解析。收益是应用期不需要再做字符串解析，序列化两端也能靠 `getResultingDataType()` 直接知道值的类型。

**单字段原子、整次不原子。** 源码明确选择不做跨字段事务：省掉回滚日志与锁的开销，代价是调用方必须自己处理部分失败。对"一次只改一两个字段"的典型负载，这个取舍是合理的；对要求强一致的多字段更新，调用方得把修改塞进同一个 `FieldUpdate` 或自己实现补偿。

**处理器用钩子而不是硬编码。** `FieldPathIteratorHandler` 把"怎么走"（FieldPath）与"走到后干什么"（doModify 等）分开，让 ASSIGN/ADD/REMOVE 三种语义复用同一套遍历代码。代价是多一层抽象、调试时要同时在路径和处理器两处下断点；收益是新增一种更新语义只需写一个新处理器，不必改遍历逻辑。

## 边界与常见误解

**误解一：以为整条 `DocumentUpdate` 是原子的。** 不是。类注释明确说每个 field update 原子、整个 document update 不原子。一个字段成功、另一个失败会留下中间状态。

**误解二：以为 `addFieldUpdate` 同字段会追加成两条。** 不是。它按字段 id 查 map，已有则 `prevUpdate.addAll(update)` 合并进同一个 `FieldUpdate` 的 `valueUpdates` 列表。

**误解三：以为路径字符串在应用时才解析。** 不是。`FieldPathUpdate` 构造函数里就 `docType.buildFieldPath(fieldPath)` 编译成 `FieldPath` 对象，路径错误在构造期抛。

**误解四：以为 `whereClause` 和 `getCondition()` 是一回事。** 不是。前者筛选文档内被路径命中的位置并注入变量，后者是 `DocumentOperation` 层面的条件，决定整条更新是否作用于文档。

**误解五：以为 `prune` 会剪掉所有无效更新。** 不是。它只看 `id2FieldUpdates`，且只看最后一个 `ValueUpdate`；`fieldPathUpdates` 完全不参与剪枝。

**误解六：以为 `createMissingPath()` 对所有处理器都是 true。** 不是。`AssignFieldPathUpdate` 的两个处理器由构造参数设置（默认 `createMissingPath = true`，但可通过标志位关闭），`AddFieldPathUpdate` 的处理器返回 true，`onComplex` 则统一返回 false。

**误解七：以为算术更新遇到除零会中断整次更新。** 不是。`MathAssignIteratorHandler.doModify` 捕获 `IllegalArgumentException`（注释写"Ignore divide by zero"）并返回 `NOT_MODIFIED`，该位置保持原值。

**误解八：以为 `FieldPath.toString()` 只是调试用。** 不是。它是路径的规范文本形式，序列化/反序列化与 `getOriginalFieldPath()` 一起支撑"路径以字符串传输、以结构对象应用"的双形态。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `document/src/main/java/com/yahoo/document/DocumentUpdate.java` | `applyTo` / `verifyType` | 两类更新依次应用、先校验类型 |
| `document/src/main/java/com/yahoo/document/DocumentUpdate.java` | `addFieldUpdate` / `prune` | 同 id 合并与发送前剪枝 |
| `document/src/main/java/com/yahoo/document/update/FieldUpdate.java` | `applyTo` / `valueUpdates` | 单字段内多值更新与原子边界 |
| `document/src/main/java/com/yahoo/document/update/ValueUpdate.java` | `checkCompatibility` | 构造期类型兼容性检查 |
| `document/src/main/java/com/yahoo/document/fieldpathupdate/FieldPathUpdate.java` | `setFieldPath` / `applyTo` | 路径编译、where 筛选与树上遍历 |
| `document/src/main/java/com/yahoo/document/fieldpathupdate/AssignFieldPathUpdate.java` | `DocumentCalculator` / `ModificationStatus` | 字面/算术赋值与除零容错 |
| `document/src/main/java/com/yahoo/document/fieldpathupdate/AddFieldPathUpdate.java` | `IteratorHandler` | 往集合追加元素的路径处理器 |
| `document/src/main/java/com/yahoo/document/FieldPath.java` | `FieldPathEntry` / `getResultingDataType` | 路径条目与末端类型查询 |
| `document/src/main/java/com/yahoo/document/datatypes/FieldPathIteratorHandler.java` | `ModificationStatus` / `IndexValue` | 遍历钩子与下标/键变量 |

## 参考

- [Vespa 官方文档：Document updates](https://docs.vespa.ai/en/reference/document-json-format.html)：字段更新与字段路径更新的 JSON 写法。
- [Vespa 源码：document 模块](https://github.com/vespa-engine/vespa/tree/master/document/src/main/java/com/yahoo/document)：`DocumentUpdate` 与 `fieldpathupdate` 包的完整实现。
- [Vespa 官方文档： feeding 与更新语义](https://docs.vespa.ai/en/feeding.html)：增量更新在部署与喂数据侧的语义说明。

## 与主核 / AI 的关系

主核（多模态数据库内核）的 UPDATE 语义与 Vespa 的 `DocumentUpdate` 有三点值得对照：

1. **路径更新是"编译期解析 + 运行期遍历"的典范。** 把 `songs[1].year` 在构造期编译成 `FieldPath`，运行时只走树不做字符串解析，且两端靠 `getResultingDataType()` 对齐类型。agent 系统里若允许对结构化记忆做细粒度修改，也应把路径先编译成结构化对象，而不是每次现切字符串。

2. **原子性边界要写进契约，不能靠直觉。** Vespa 明确承认"单字段原子、整次不原子"，调用方据此决定是把多个修改打包进一个 `FieldUpdate` 还是自己做补偿。任何提供批量更新的系统都该把这条边界写在文档第一行——含糊的"原子更新"承诺比明确的有限原子更危险。

3. **"怎么走"与"走到后干什么"要分开。** `FieldPath` 管定位、`FieldPathIteratorHandler` 管修改，新增一种更新语义只需写新处理器。这种分层让系统在不改遍历代码的前提下扩展操作种类，是 agent 工具系统里"定位器 × 执行器"组合的现成范例。
