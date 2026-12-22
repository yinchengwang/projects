---
project: vespa
feature: to-tensor-expression
title: ToTensorExpression：用数组下标追加张量维度
page_type: feature
schema_version: 2
refs:
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToTensorExpression.java
    symbols: [ToTensorExpression, doExecute, fromTensors, fromScalars, validateInputType, validateInputAndOutput, validateOutputType, valueTypeIsCompatible, useMappedDimension, withoutDimension, withDimension, outputValueType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java
    symbols: [Expression, execute, doExecute, requiresInput, setInputType, setOutputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java
    symbols: [StatementExpression, resolveForwards, resolveBackwards, setInputType, setOutputType]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ExecutionContext.java
    symbols: [ExecutionContext, getCurrentValue, setCurrentValue, getFieldValue]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/OutputExpression.java
    symbols: [OutputExpression, doExecute, getFieldName, setInputType]
  - path: indexinglanguage/src/main/javacc/IndexingParser.jj
    symbols: [TO_TENSOR, ToTensorExpression]
  - path: indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/SimpleDocumentFieldValues.java
    symbols: [SimpleDocumentFieldValues, setOutputValue, getFieldType]
  - path: docprocs/src/main/java/com/yahoo/docprocs/indexing/DocumentScript.java
    symbols: [DocumentScript, execute, removeAnyLinguisticsSpanTree]
  - path: document/src/main/java/com/yahoo/document/datatypes/TensorFieldValue.java
    symbols: [TensorFieldValue, tensor, serializedTensor, dataType, getTensor, assignTypeFrom, assign]
---

# ToTensorExpression：用数组下标追加张量维度

## 先讲个场景

要记录同一批模型结果，可使输入成为张量数组。假设模型输出按两个位置存储，后继向量运算才把 `parts` 声明为新增的张量维。若元素都是数字，则只产生以 `parts` 标记的一维张量；若元素已经是带旧坐标的张量，每个元素原来的格子都要保留坐标再添 `parts`。本页就此区分数组位置和元素地址，并考察非空数组的格子搬移、空数组的上下文变化，以及 `useMappedDimension` 怎样依赖输出声明。重点不在如何训练模型，而在 `to_tensor` 如何把已有数据与类型限制接上索引管线，使其后的输出表达式能看见一个明确的新字段值。

这页不把它讲成“数组拍平”。保留每个张量原有的格子与标签，严格遵守只能增加一个维度、不能重命名或吃掉数据；输入若只是数字，则造的是单维张量。输出字段的声明也不只是查个类型：值类型、新维的标记性质、被包装的数组元素类型都会相互约束。实现里两类输入各有循环，但共同接受这个追加维名的规则。下面用例子区分形状与维度标记，再看源码为什么必须从输入、输出两侧合计约束。

## 一句话职责

`ToTensorExpression` 保存一个新维度名称 `dimension`。运行遇到数组时，把非空数组转成单个 `TensorFieldValue`；元素是 `TensorDataType` 走 `fromTensors`，是 `NumericDataType` 走 `fromScalars`。验证时检查数组元素是否可以是张量或数值，输入的已有维度是否与新名冲突，以及输出类型是否真的包含这个新增维度。

## 机制是什么

### 造出来不是“一组张量”，而是一张多维格子表

在 [Tensor 接口](/D:/opensource-repos/vector/vespa/vespajlib/src/main/java/com/yahoo/tensor/Tensor.java#L36-L57)的语义里，格子以维度名和标签组成的地址定位。数组位置只是有序列表，不是天然的张量地址。`ToTensorExpression.fromTensors` 读元素的 `Tensor.cellIterator()` 与 `valueType.dimensions()`，将数组下标 `i` 作为给定新维的标签，再按原有各维的标记搬入旧坐标，并顺便设置值。于是单个元素的一个旧格子，最终变成一个带新旧坐标的格子；不是先把每个输入张量变成同一行的整段不受约束向量，再去猜坐标的含义。

源结构已经具备标签，转换就照搬；对 indexed 维使用 `numericLabel(d)`，对 mapped 维使用 `label(d)`，最后都通过 `cellBuilder.label(name, label)` 加入地址。这条标记区分很重要：数字字符“1”与索引位置 1 在语义上都可看起来像，但源码依据声明选择取哪一种取法，不通过 parsing 某个标签来补修正。整个构建过程中 `Tensor.Builder` 为中心，既有维顺序和类型从元素张量取得；只有新名、输出值类型和新增维形式由这个表达式及外部类型推得。

表达式自己只是持有一个 `final String dimension`。`toString()` 形成 `to_tensor` 加名称，`equals()` 与 `hashCode()` 只以维度名判定。这允许两个小对象识别为同形表达式，但不等于任意同名不同数据张量相同；对象相等用于表达式比较，并不做数据比较。`getDimension()` 只是读取该不可变成员。运行时无需持有模型或自动推断新增维名字；名称来自索引语言构造时的参数，字段输出则另有 `OutputExpression`。

### 入口不只认“张量数组”字面，数值数组也是合法输入

`doExecute` 的两种元素类型不是各自任意生成形状，而是共用两个保证。其一，只有 `Array` 可执行，非数组抛 `IllegalArgumentException`；元素为非张量且非数值也抛异常。其二，空数组直接 `context.setCurrentValue(null)` 然后返回，绝不继续创建无格子的张量包装。非空数组则按声明的嵌套类型构造：元素 Tensor 走 `fromTensors`，数值走 `fromScalars`，产出的 `TensorFieldValue` 回写 `currentValue`。前一管道下一步取得的是新值，原数组仍可作为输出文档的其他字段独立存在；若要保留数组原文和合并后的向量两个查询入口，可在模式中给两者各自指定写入字段。

`fromScalars` 先选元素对应的张量值类型，再建立类型。对于数字数组：

| 数字数组元素声明 | 推得的新张量值类型 |
|---|---|
| `INT` | `FLOAT` |
| `FLOAT16` | `BFLOAT16` |
| `FLOAT` | `FLOAT` |
| `BYTE` | `INT8` |
| 其余数值声明 | `DOUBLE`，包含 `getOutputType` 未指定张量数值精度时的 `LONG` |

`builder.cell().label(dimension, i).value(getNumber().doubleValue())` 分别登记每个非空输入位置。数值不是“把长数组丢进预先存在的向量切片”，构造式的第一步是确定类型。元素为张量时则反复取每个元素内部地址并追加新坐标；输入格子的缺失与张量本身的缺失要区分，后续看到的 `tensor == null` 只是后者。

### 同一句 to_tensor，默认 mapped 与已指定的 indexed

`useMappedDimension` 先看 `getOutputType()` 是否已带一张量类型并找到了新增同名维；有则依据 `isMapped` 返回真假；否则返回 `true`。从数值的路径明确用这个选择：`fromScalars` 在 `true` 时造 `typeBuilder.mapped(dimension)`；在 `false` 时写 `typeBuilder.indexed(dimension, array.size())`。从张量的路径调用 `withDimension(elementType, outputValueType(elementType), array.size())`，其参数 `size` 只用于被选到的 indexed 维，mapped 分支不使用该长度作为上限。两张量路径不是简单拼一份固定长度的数组形状。

`withDimension` 先复制 `type.dimensions()`，随后添加新维，最后构建。复制的是维度声明，不会把已有张量的数值带过去；数值填充发生在之后的 builder cell 调用。如果旧张量已经有与新名重名的维，验证 `validateInputType` 会拒绝，因为追加不能造两个同名的维。`withoutDimension` 是从输出类型中滤掉新名以便猜元素类型，与 `withDimension` 是决定方向不同的两个构造器；在输出类型尚没有该名时，`validateOutputType` 报的是“需要包含新名”，而不是借 `withoutDimension` 悄悄替换一个维。

用示意输出标记 `new` 强调它是表达式参数，而非源码里固定的字段名：数组 `[x, y]`。若 `x` 是二维坐标处的 0.25，`y` 是另一个二维坐标处的 0.75，追加以后可以出现地址 `(new=0, 原坐标_x)=0.25` 与 `(new=1, 原坐标_y)=0.75`。若用声明为 indexed 的新维，两块在同一长度 2 的轴上分担位置；若声明为 mapped，新轴把下表式位置当标签，输出是另一个维类型，而不是仅拷了一份 JSON 文本。不要从这一结构推断所有 indexed 格子都被填上；`Tensor` 的注释说只有已定义的格子可观察，承诺的不是把未定义项自动补零。

<figure class="wiki-viz" data-viz="vespa-totensor-array-segments" data-kind="array-segments" data-title="新增维保留原坐标，按元素分段装入"></figure>

## 数据结构长什么样

### 三层结构：数组、元素张量、合并结果

输入是一个 `Array<?>`。`getDataType().getNestedType()` 记录元素的数据类型，运行时据此在 `TensorDataType` 与 `NumericDataType` 之间分支。数组长度是一个 Java `int`，所以 `fromTensors`/`fromScalars` 循环和新增维登记的长度都取 `array.size()`，不是张量的格子总数。向外观察的索引攻略是元素次序 `i` 决定新维标签；与元素自身还有多少旧格无关。同一元素的多条旧坐标共用同一个新标签，重新组成一组格子并非把整个数组长度乘在每个元素上。

对张量输入，元素是 `TensorFieldValue`，数据是 `Tensor` 接口，声明类型可从内部元素类型获取。`fromTensors` 调用 `builder.cell()` 取得 `Tensor.Builder.CellBuilder`，用它逐项添加标签并设置原格子的值，最后交给 builder。`Tensor.Builder.of` 选择实际实现，类型由 tensor 字段值保持；输出字段仍是通用字段值，不是对某种具体 Java 类的强转。

对数值输入，`NumericFieldValue.getNumber().doubleValue()` 被用为 `Builder` 的值。形成的类型只有一个名为 `dimension` 的维。即使数值元素是 `INT`，张量值类型仍用 FLOAT；即使元素是 `BYTE`，输出值类型映射到 `TensorType.Value.INT8`。这只是本表达式的类型推得规则，不宜推广为整个张量值的通用数值转换。转换时传入的旧维名与值无关，所以处理空数组时没有可供枚举的己有内容，提前的 `null` 路径独立决定结果。

### 输出类型能告诉验证什么，不能告诉验证什么

`setInputType` 先调用基类登记输入。如果输入非空且不是 `AnyDataType`，则先 `validateInputType`，再用 `getOutputType(context)` 做两侧校验。函数注释说明，新增轴长度是数组长度，验证输入形态时不必收齐数据，因此返回的是已给或由上下文求出的输出类型；若输出仍是 `null`，表达式不能在这里凭空给出一个长度。`setOutputType` 在非空且非 `AnyDataType` 时先 `validateOutputType`，再验证输入/输出兼容，然后 `withoutDimension(outputTensorType)`。这个去维后的类型 `rank()==0` 时输入不确定，直接返回 `getInputType(context)`；否则可以把它封装为 `new ArrayDataType(new TensorDataType(elementType))`。

这给管道一个容易忽视的顺序：`statement | to_tensor 名 | attribute` 的类型约束不是先等算出真实数组再验证。后面的输出字段声明张量维度，`StatementExpression` 能沿前向和反向传播中间类型，`to_tensor` 再核对自己增加的那个维度是哪个及有多宽。可是去掉新增维后若什么都不剩，它可以来自数值数组，也可以来自 rank-0 张量数组，单看输出张量不能唯一确定输入声明，所以源结构里留了 `rank()==0` 这个例外。

`validateInputType` 检查数组外层以及嵌套元素，拒绝非数组或数组元素既非 Tensor 也非 Numeric；对张量元素若 `TensorType` 可读且已声明了同名新增维，抛 `VerificationException`。`validateOutputType` 则要求输出是拥有 `TensorType` 的 Tensor 数据，而且这个类型有同名维，否则拒绝；输出是数值或其他数据不行。两端的 `AnyDataType`/无类型能表示信息尚未确定，方法没有因此给出虚假的精度或形状保证。

### 两个维都占位，索引和映射各有不同

| 关心的问题 | indexed 新维 | mapped 新维 |
|---|---|---|
| 类型声明 | `indexed(名, 长度)` | `mapped(名)` |
| 数组末端一个元素 | 对应一个下标标签，但标签位置本身不能据此认定有值 | 对应一个非连续映射键 |
| 数值输入时成立条件 | 两端没有指定 `TensorType` 时 `useMappedDimension` 为假；或输出新维显式 indexed | 默认无指定输出时 true，或显式 mapped |
| 张量输入时元素范围 | 仍须满足元素的维声明与输出核对 | 新标记不能覆盖元素里已经存在的旧坐标 |
| 过程保留 | 旧维定义和旧维标签；新下标为整数标签 | 旧维定义和旧维标签；新标签为数字字符串 |

这张对照表描述的是 `ToTensorExpression` 里的选择，不是说输出一定在磁盘上采用某个具体布局。数组的有序分支给两种形式提供确定的替换关系；结果值进入 `TensorFieldValue` 之后，由更大的张量存储系统接手。不要把本例的 `fromScalars` 循环误记为只走 mapped 路；`fromScalars` 明确在两种分支中择一，`fromTensors` 也通过 `withDimension` 取同一个判定。

## 怎么实现的

### 从索引语句到“什么能写进目标字段”

[`IndexingParser.jj`](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/javacc/IndexingParser.jj)的词表写有 `to_tensor`，相应规则建立 `new ToTensorExpression(dimension)`，输入维名的形式与语法解析属于语言层；这一页重在对象在执行路径中做什么。这个表达式继承 `Expression`，通过 `Expression.execute(ExecutionContext)` 入口检查当前值。公共入口先按 `requiresInput()` 判断是否要值；继承来的默认需要输入为真，`currentValue` 为空时直接返回，所以 `doExecute` 收到的是非空值而类型未必合法。

当转换接在 `input body` 后，表达式收到的不是整个文档或整个上下文而是当前字段值。转换结果写回 `currentValue`，`OutputExpression` 负责把新值交给声明的输出字段。`SimpleDocumentFieldValues.setOutputValue` 查字段后调用 `output.setFieldValue`；`TensorFieldValue` 并非在字段赋值时再跑一遍张量构造。`IndexingValidation` 是在运行时之前检查类型的处理，`DocumentScript` 构造时 `resolve` 已在实际的文档类型上运行。需要看一条语句怎么配置、什么类型当作输入时，分别找源字段和目的字段声明，不只看 `to_tensor` 的字面。

`ToTensorExpression.setInputType` 与 `setOutputType` 都先超类登记，再验证当前真正拿到的一半信息。若它通过与一个字段相连的管道收到输出约束，`withoutDimension` 可以暗示输入数组的元素是哪种 TensorType；但此时 `getInputType` 有可能是空，返回值也就可能不确定。不能拿一次方法返回的空当作发现“不接收任何输入”或“不需要验证”。这就是为什么同一个方法按已知条件选分支，并且上下调用者需要反复从两边推导，而非一次单向安装类型就结束。

### 两层类型检查：字段声明和真实格子

`validateInputType` 先把不是 `ArrayDataType` 的输入直接挡掉，错误文本区分期望的是“张量或数字队列”。它取数组 `getNestedType()`，对于 `TensorDataType` 取 `getTensorType()` 后在特定名上查 `dimension(dimension).isPresent()`，有就报旧张量已有维；对于其他元素允许 NumericDataType；最后都不得落到外围函数不支持的类。这项检查主要回答**要包装什么**，还没有数据格子可枚举。那张量声明里面可以有一些旧维、不同标记，输出是否与它们相容要接着往下看。

`validateInputAndOutput` 先吸收还没有足够类型信息的情形：无输入/无输出，或者不是原本期望的两端，就针对尚未被判定的那一端放行。真正比较时，输出 TensorType 必须已经包含新增维；否则 `validateOutputType` 报出需要包含该维。若输入数组的元素是数字，先取 `withoutDimension(outputTensorType)`，只看去掉这维后的张量还剩下多少维：大于零则拒绝，因为数值没有旧维可供拼成二维或更高维的结果。数值和标量张量的区别在这里直接决定输出允许增加几维；一个只增一维的表达式不可能把数字数组变大成多维向量表。

`valueTypeIsCompatible` 有一个关键例外。当期望输出不是 `INT8` 时，方法直接 `return true`，源码注释来源张量声明和输出精度的规则并非完全一样：允许 float 浮点精度类型之间自动转换，不能把它读成每个精度完全相等。若期望是 `INT8`，来源必须是声明值类型也是 `INT8` 的 TensorDataType，或者精确是 `DataType.BYTE` 的数值数组；普通 FLOAT 数组不可因此蒙混过关。在输入的 TensorType 缺少 declaration 时，这项具体检查有边界；`validateOutputType` 与运行时 `TensorFieldValue` 各管不同类型的对象。把这些检查混成一概“运行时自动转成 INT8”，会漏掉这个明确的拒绝分支。

### 构建日期：数组下标的处理不是替换原标签

`fromTensors` 先取数组非空元素类型，`withDimension` 复制旧维并按决定加新维，然后由 `Tensor.Builder.of` 选择实现。逐元素遍历时，`array.get(i)` 得到 `TensorFieldValue`，`getTensor().orElse(null)` 为局部 `tensor`。如果这个元素的值本身没有 Tensor，源码用 `continue` 跳过该元素；并**不**因为它空就设置整个转换结果为 `null`。空数组走的是 `doExecute` 的提前返回，两者含义不同。整个外层数组已非空，一个元素无实际数据，其余元素仍可能有格子，输出保留能搬过来的内容。

在内层，对元素张量的 `cellIterator()` 每取得一格就为它创建输出 `cellBuilder`。它先标新维为 `i`，再对旧维逐个走 `elementDimension.isIndexed()`，分别写数值标签或字符串标签，把这些标签和值交给输出 builder。新标签选择走哪个重载在源码中为传入 `i` 的 `label(dimension, i)`。因此不是对旧 `TensorAddress` 直接调用一个原地修改方法；输出构建器从旧坐标与新维合成新地址。元素类型决定 builder 的维定义，实际每个元素提供的 `valueType` 还驱动读取旧标签。已构建的输入值本身没被改写成新形状的对象；合并数据属于输出张量。

在 `fromTensors` 里，设定输出值类型调用 `outputValueType(elementType)`：有对应已声明张量类型则取该类型 `valueType()`，否则取输入声明的 `elementType.valueType()`。这与数值分支的重载不同：数字声明 INT 需要映射为 FLOAT，因此另有一个接收 `NumericDataType` 的 `outputValueType`。两个重载同名，不能把数值分支的规则套用到张量分支。若输出维的精度是受约束的，这个信息也通过 `outputType()` 带到 `Tensor.Builder.of(withDimension(...))`；旧的维声明与地址标注由这一条显式构造流传入，并非看数据里恰好长得像什么。

### 输入映射与输出映射：fromScalars 里各自怎样构造

`fromScalars` 中先按输出声明选择值类型，再做 `new TensorType.Builder(valueType)`。`useMappedDimension` 返回 true 时索引时 builder 的维声明写 `mapped`；非索引时把数组长度设作 indexed 大小。两个分支对数值序列来说都要遍历数组写值，`TensorType.Builder` 的不同登记方式给出维度声明，实际构建时当前值由标签与数值提交。通过 `builder.cell().label(dimension, i).value(...)` 的实际写法，数值分支无论选哪个类型都在构建时登记新的标签与当前那个值。构建时如果输出标记要求索引、且 inferred 长度与声明限制不相容，就由 tensor 类型检查按源码契约来判定，不在本方法里对数值再做一层可否定型的截断或补零。

`useMappedDimension` 本身的注释/命名容易让人误以为“mapped 总更通用，所以全用 mapped”。但实际先查 `getOutputType()`，它若能直接提供一个包含该名的 `TensorType`，则以这个声明为准；如果没有可用输出声明或其中不存在新增维，返回 true 后才能作为通用工厂行为。当字段实际已指定 indexed，这条路径返回 false，并不是最终输出被退回映射张量。像是把同一个 `to_tensor` 放在两个不同输出声明前，数值分支选择就不同。不过两边若包含同名旧维冲突、无法组合成兼容类型，仍由验证阶段拒绝。

### 没有输入值时的空，不是数组为空时造出的张量

`Expression` 的公共执行器先处理当前值为空：若一个表达式需要输入而值没有，直接返回，不调 `doExecute`。所以把输出字段先前值当转会输入没有这种语义。进入 `ToTensorExpression` 后若数组对象存在但 `array.isEmpty()` 为真，源码设置 `currentValue=null` 并返回；方法本身没返回一个 `new TensorFieldValue` 的空对象，也没给下游一个带零格子的张量。随后如果下一表达式需要非空值，它会在公共入口早退。若后续是能自行处理空或忽视输入的表达式，当前语境的返回值和写字段行为由那表达式决定；`to_tensor` 不把 null 变成数字 0。

这也能分辨几种空缺：某个数组位置是空的张量元素，但外层其他位置有格子时，内层的 `continue` 只使该位置缺席；如果构造完成但实际没有任何已定义格子，输出是 builder 构建的张量对象，不因此等同于“未执行数组为空分支”；若目标字段在声明期不匹配，则已经失败，不能靠给数组一个空值绕过。不同层的缺失对应不同代码和不同对象，把“张量空”和“字段空”混写会让下游分辨不出该零值还是该无数据。真正空数组路径的存在仅保证当前值设为 null，不承担数据库层的删除或清字段语义。

<figure class="wiki-viz" data-viz="vespa-totensor-error-fork" data-kind="flow-chart" data-title="转换前校验与转换时的三类门槛"></figure>

### 维标签的搬移与结果对象交付

值转换最后的几步仍各有可核对的对象。`Tensor.Builder.CellBuilder` 由 `builder.cell()` 返回，`label` 先登记标签，然后 `value(double)` 才把地址及标值提交。所以“标签多个，格子却未定义”并非内部有一种文本模板；builder 支持在不同调用中按已提交地址组织值。对旧张量的一格，`cellIterator` 提供的临时 `Cell` 可读到键和值，在下一轮之前使用；这里上游已经把需要信息转成输出标签与数值，不保存一个无限期引用，源码没有把外部输出 builder 的地址和旧迭代对象混用。

`Tensor.Builder.of(type)` 按 `hasIndexedDimensions` 与 `hasMappedDimensions` 选 MixedTensor、MappedTensor、IndexedTensor 的具体 builder。`withDimension` 与 `fromScalars` 传的只是 TensorType 和在决定时其他上下文，选择由类型进行，不在 `ToTensorExpression` 内重复硬编码内核。最终 `build()` 返回 `Tensor`，仍被包成 `new TensorFieldValue(...)` 才写入上下文。`TensorFieldValue` 本身的构造若给了 `Tensor`，会把 `tensor.type()` 封装成 `TensorDataType` 并存入 `Optional.of(tensor)`。这一条说明转换结果表明了什么：当前值是出来的一张张量及其类型，并不是只记下一个稍后追加的命令。

进一步的声明检查在 `TensorFieldValue.assignTypeFrom` 与 `assign` 也出现：同形 FLOAT 到 BFLOAT16 的过程中会尝试 `cellCast`；其他可赋类型必须由 `isAssignableTo` 或豁免分支认可，否则抛类型不匹配。这里的值适配与 `ToTensorExpression.validateInputAndOutput` 的阶段不同，命名、调用和发生的对象不同。对做 DSL 实现的人而言，可复用点是造张量的显式 `Builder` 和类型检查；只取出元素数组，转成浮点列表再转回单张量，很可能弄丢原维标签、mapped/indexed 属性或输出要求的 INT8 声明。

### 在文本与向量检索之间的实际落点

将模型输出按文档的数组字段顺序组织时，每篇文档通常各自构造自己的张量，索引脚本不把文档间记录的数组合起来。一个 `to_tensor` 给元素张量加名为参数的标识维，也不从相似度里猜测该维名称。没有真实格子或数字的数组元素可以被跳过；使用这个功能前仍要确认输入张量的维定义、输出声明和值类型对应，不能只在输入样本上看起来等长便假定验证安全。

如果还要索引原来的数组原件，应保留原来的读取输出路径；转换只是另一个表达式节点的值，把它交给目标字段后仍能由别处的表达式选择原件。目标字段若是向量，之后如何选距离、量化和留念由张量索引层处理；若只在内存里张量相加但没有按声明输出，也不等于已经写成了可供检索的属性。这样就能分别定位哪步是“增加一名”，哪步是“把已有内容存进新的字段”。对本章所有分支，调用方先辨清外层数组、数组元素的本体类型、真实格子，再辨清内层与新轴属性的约束。

### 取一个邻近区域，对照验证异常与真实异常

设想一个二维坐标张量元素，其旧维为 `x`、`y`，输出以另一直观的维 `parts` 追加一条 regions 字段。如果元素本身已经有 `parts`，`validateInputType` 拒绝；如果字段声明只有 `x,y`，`validateOutputType` 会要求输出含有新增维；若字段声明包含新维但不是 Tensor 字段，则拒绝。输出去掉新轴后非零秩意味着可由张量数组供数；数值数组在同样声明前会经由 `validateInputAndOutput` 被挡。即使用张量输入，仍需看值类型是否能承接声明的 INT8 等要求，那是声明约束不是成功转换时再自动处理的细节。再往下细分，遇到一个元素 `getTensor()` 为空与整数组为空产生不同结果：前者跳过，后者拿到空当前值；而脚本公共空检查时甚至不会进到此处。解析规则成立只给出表达式对象，完整发布和运行由这些分支分别交代。

## 一次操作里数据怎么变

### 完整文档转换到一个可被下游用的字段

1. **语句已经解析，类型由上下文收紧。** `ToTensorExpression` 只含新增维名称。模式字段声明、语句的输入输出以及其他节点的要求提供类型约束；从输入侧可核对数组外型和旧维是否撞名，从输出侧可推好输入是不是数组，并告知新维是 index 还是 mapped 及值精度。
2. **把数组给当前值。** 表达式执行前，文档适配器里可能是 `input` 或前一步函数取得的数组。上下文传入 `FieldValue`，没有数据的输入直接被公共 `execute` 的空值判断短路；有对象再进入 `doExecute`，它马上检查是否确为 `Array<?>`，不是就抛异常。
3. **为空则收束。** 对非空检查之前看的是 `array.isEmpty()`；真的没有元素时，`setCurrentValue(null)`，不创建任何新 `TensorFieldValue`。下游收到缺值，非必需输入的表达式可能仍能执行，不应把这句翻译成清空整篇文档。
4. **选元素类型并建类型。** 按 `Array` 实际的 `getNestedType()` 看 Tensor 或 Numeric；无论外层已有哪一种数据，都走对应构造函数。Tensor 分支从元素声明与指定输出选输出精度，复制原维并追加新维；Numeric 分支按映射或索引抉择建立单维类型，把 `INT`、`FLOAT16`、`FLOAT`、`BYTE` 等数值声明映射到相应张量精度。
5. **搬格子或者写数字。** Tensor 分支每个元素内逐格取键，标签地址先写 `(dimension,i)` 再译写旧维，标值写到新地址；若元素没有 `Tensor`，跳过它。Numeric 分支逐个取 Number 的 `doubleValue`，按它的单维新标签写入，不引入旧坐标。
6. **还原上下文与字段。** 结果 `builder.build()` 被封装成 `TensorFieldValue` 并写回 `currentValue`。如果后面还有表达式，就在新的当前值上继续读取该张量对象；到输出表达式才通过适配器写目标，数组如果另存摘要或属性则与这张量各自有落点。

<figure class="wiki-viz" data-viz="vespa-totensor-value-diff" data-kind="state-diff" data-title="张量数组与数字数组输出后的形状与内容"></figure>

可以观察这张值流表而不依赖运行引擎：对一个按数组位置 `i` 寻址的输入，张量分支是把每个元素原来的 `(旧坐标→值)` 投影为 `(新维=i, 旧坐标→值)` 的并集，遇到空元素跳过；数值分支则直接写 `(新维=i→数)` 并得到一维张量。即使未填的元素在某条被跳过，也不意味着其他元素被合并得更紧；`i` 来自数组位置，不是非空格子的连续编号。源数据未被重写，值转换后旧数组若另有落点可以继续存在。若输出目标又被迫改类型，那是声明适配与写入层的工作，并非 `to_tensor` 已用输入数值的类型自行揣测目标。

### 声明验证的时间比实际求值更早，失败点不可混

对同一个数组，验证器可以在数据来之前检查输入是否为 `ArrayDataType`、是否同名旧维、元素是 Tensor 或 Numeric；运行时没有收到数组或收到另一种对象时再报错。在声明明确指定 `INT8` 输出时，声明器看元素类型或 BYTE，不能把普通浮点数组当成可交付；如果声明信息缺失，部分验证方法先留空给后续解析收敛，并不是对未确定的精度放行到数据库。实际求值接触 null、元素缺张量和其他不支持值类时各自有不同结局，信息是判断实际路径所需的证据。

当数组位置多于枚举的长度时不用通过整个张量格子数估容量：索引轴长度是元素数组长度，而元素自己的其他维度由张量声明承载。结果单位的类型在出来时已由输出声明或源张量约定；`to_tensor` 并不规定下游必须如何处理张量。若是接距离计算器，它之后再绑定查询向量、按文档取向量算距离。这一页把变化停在“产生能交给上下文的新字段值”这一明确边界。对索引语言实现，可以进一步对照该表达式只给一条新轴而非扩展已有两条轴；增的新维来源是数组，因此它与把两张量进行普通算术组合的维度规则不同。

### 不需要一字段就固定一种格式：两个真实含义的数组

在信息检索里，一个文档可能同时带模型的若干结果。只有朴素数字计数时，可以用一维张量表达 `节点→数字`；只有当元素已有自己的坐标，才保留横向的旧地址再增添一层数组位置。索引脚本不需要检查数据值的幸运情况来决定表达式类型；`getNestedType()` 的声明就决定执行哪个构造函数，`TensorType` 输出声明进一步决定新维的标记、值精度，以及某些数字数组能否通过验证。如果此后的检索只消费张量，字段原有的数字序列可以只当输入；假使用户仍需读回各模型原格子的位置，数组字段应另有输出归属。

### 让空值停在转换边界，不把数据缺失当成零向量

从外面看，`to_tensor` 最容易被误以为只是把数组中的数直接收拢。源码空数组令当前值为 `null`，一个元素取不到张量只 `continue`；还有字段值适配器、脚本入口及输出字段在不同层次。若它们混作一个概念，后续计算可能在一份不存在的输入上捕错，或者把缺了一个模型的数据填成零向量，改变向量相似度和候选顺序。占位零也许符合某个外部模型的业务约定，但不是本表达式缺元素的默认行为。所以这页的操作数据表与异常图分别画，宁可让读者多辨认一层，也不把无值、零元素、空张量与零分相叠。

## 关键取舍

### 新增轴来自容器位置，而不是把元素标签拿来猜

数组自带第一层顺序，张量已经带更细的坐标层。`fromTensors` 分别读取两层，给每个旧格子加下标标签，避免丢掉旧标签后两条不同坐标误落到一项；这也要逐格枚举的代价。先用类型做可分步验证，再在真实数组时逐格搬，而不是把整个值规整成无标记矩阵。若旧张量已经声明同名维，没有暂用别名来代替的策略：传入的 `dimension` 就是输出需有一维，重名时拒绝保证准确。对想在不同目标之间并列多个结果，新增的键就是那个有语义的名字，不应由一个无关位置假设代替。

### 支持数字和标量张量两路，但只增加一个小维度

数值输入用一维类型和显式类型映射，可以在很多场景跳过原来把每个数字分别建张量的对象开销；张量数组可以保留原结构。两条路径都接受同一个新增维但输出元素精度和推断依据不同。尤其数值路径不能产生含旧坐标的高维张量，验证直接检查这一点，运行时也不凭空多造索引坐标。一旦输入是一个未定义数据的秩零张量数组，同样会落入 output 中去除新轴之后秩零的分支，这也是为何单独从结果形状无法唯一推定来源。

### 用类型表确定映射与索引，不把默认值固定为某一种

指定 `TensorType` 的名字存在便按那段声明判断 `useMappedDimension`；只有没提供信息时才选择映射。这避免用户声明了定长的索引向量后又被始终构造成映射张量。其结果是对同一表达式，不同输出限制可以改变建造方式；类型必须在发布配置中写清。好处是表达精确，代价是调用者需要让两端有足够的类型信息，有歧义时不会自动把名字当成用户随意挑选的标签。

### 缺失值和零格子的区别由调用路径保留

`getTensor().orElse(null)` 只是该倍感要素的负证据，跳过不中止整数组；数组自己为空则把上下文值置 null。这更符合保留确已产生格子的建模方式，但使用者也必须处理空上下文。至少在 `Expression` 的公共入口，空值会让需要输入的下一节点停止，而不会自动变为空张量；下游要干嘛由下游决定。放弃一个额外补全行为，换得“零计算”与“没有值”不与真实数字零混杂，是张量值系统里值得保留的区分。

## 边界与常见误解

- **“给每个张量元素补一个维就能任意生成高维。”** 输入元素若是数字，没有旧维，只可生成新增维的一维张量；有张量旧维时，数值分支的类型推得也可能在去掉目标新增维后得到秩零；这仍不是数值数组节点的分支。数值数组按自己的精度映射构造，张量数组才保留原坐标。输出声明如删掉新维后仍带别的维，就只让张量来源具备产生结果的条件。若真实元素为空，数组内真实被写入的旧坐标还要另看每项的迭代结果。
- **“名字已在旧张量里就把它当数组索引，直接覆盖映射标签。”** `validateInputType` 存在同名维即拒绝。`withDimension` 的追加不会绕过这条；同样 `validateOutputType` 要求输出数据类型包括那个维度。不能用你自己构造的“有旧维但名字相同也算”的示例来概括这段源码。
- **“张量输入永远映射，数字输入永远索引。”** 选择权由 `useMappedDimension` 从输出 TensorType 看是否已指定。下游缺指定则张量、数值两路都默认映射；给出 indexed 输出则两路走 indexed 分支。数值路径在输出值类型约束下写 `mapped`/`indexed`，张量路径在 `withDimension` 写相同的选择。
- **“空张量元素等于没有给出数组。”** 非空的 `Array` 中一个 `TensorFieldValue` 解不出 subtensor 时，只是 `continue` 跳过那个数组位置；`array.isEmpty()` 为真才提前设 `currentValue(null)`。若执行前的公共输入为空，连 `doExecute` 都不执行。几种空值没有统一保存成大小为 0 的张量。
- **“输出值类型不限，至少都能浮点。”** `valueTypeIsCompatible` 对预期 INT8 明确有要求；数值和标量张量来自 BYTE 或 INT8 才通过该项。其他非 INT8 浮点精度间自动转换与具体数值在运行中的处理分开；不要把允许涵盖的类型名说得比源码更宽。
- **“对象相等、JSON 相等、字段转换就已经被索引。”** `equals` 只比新增维名称。`doExecute` 写的是当前字段值，`OutputExpression` 才写输出字段，更远的索引、属性或张量近邻索引是另一个阶段。本页图中空返回、写张量、没写文档之间，不能相互代替。

## 源码落点

| 源码 | 具体证据 | 对应机制 |
|---|---|---|
| [ToTensorExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToTensorExpression.java) #L34-L56 | `setInputType`、`setOutputType`、回推元素类型 | 两类数组输入声明与上界约束 |
| [ToTensorExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToTensorExpression.java) #L58-L108 | `validateInputType`、`validateInputAndOutput`、`valueTypeIsCompatible`、`validateOutputType` | 旧维冲突、维数、元素精度 |
| [ToTensorExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToTensorExpression.java) #L110-L167 | `doExecute`、`fromTensors`、`fromScalars`、两重载 `outputValueType` | 数组数据分派、Builder 与类型输出 |
| [ToTensorExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/ToTensorExpression.java) #L169-L228 | `输出值类型(NumericDataType)`、`withDimension`、`withoutDimension`、`useMappedDimension` | 值类型、维声明、映射与索引 |
| [Expression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/Expression.java) #L250-L257 | `execute(ExecutionContext)` | 空输入、进入 `doExecute`、返回上下文值 |
| [StatementExpression.java](/D:/opensource-repos/vector/vespa/indexinglanguage/src/main/java/com/yahoo/vespa/indexinglanguage/expressions/StatementExpression.java) #L80-L105 | `resolveForwards`、`resolveBackwards` | 管道双向类型传播 |
| [MixedTensor.java](/D:/opensource-repos/vector/vespa/vespajlib/src/main/java/com/yahoo/tensor/MixedTensor.java) #L322-L389 | `cell(TensorAddress, float/double)` 的构建入口 | 类型选定后的格子提交
| [TensorType.java](/D:/opensource-repos/vector/vespa/vespajlib/src/main/java/com/yahoo/tensor/TensorType.java) #L34-L39 | `Value`：`DOUBLE`、`FLOAT`、`BFLOAT16`、`INT8` | 数字声明映射到的值类型集合 |

## 参考

- [Vespa 文档：张量数据类型、维度标记与值类型](https://docs.vespa.ai/en/tensor-user-guide.html)：读者定位；本页的具体分支来自所读实现。
- [Vespa 文档：索引语言](https://docs.vespa.ai/en/reference/advanced-indexing-language.html)：查表达式文本与字段的用法边界，切勿以文字例子替代源码的运行时约定。
- [Tensor.java 的内置函数](/D:/opensource-repos/vector/vespa/vespajlib/src/main/java/com/yahoo/tensor/Tensor.java)：例如 `cellIterator` 与 `cellBuilder` 的取样及构建语义；不同求值方法不意味着 `to_tensor` 也执行它们。

## 与主核 / AI 的关系

AI 检索的典型数据路径是输入多个编码结果，或输入一组数值让检索侧组合使用。本表达式只在字段写入链中负责把已有数组变成明确带新增轴的一个张量。它不加载模型、不做归一化，也不决定建立哪种向量索引；旧数组的保留与结果写字段由脚本其他部分处理。没有业务训练任务中的微调用、词向量大小变化或自定义维逻辑，只按现有数组的格子与声明转换。和核内 HNSW 索引实现相比，这里的是文档值格式转换，离开此入口之后才是属性存储、距离与查询阶段。