---
project: vespa
feature: schema-parser-jj
title: SchemaParser.jj：.sd 文法解析与源位置报错
page_type: feature
schema_version: 2
refs:
  - path: config-model/src/main/javacc/SchemaParser.jj
    symbols: [SchemaParser, PARSER_BEGIN, PARSER_END, rootSchema, rootSchemaItem, schema, fieldSet, importField, identifier, lbrace, newIndexingOperation, functionBody, getFeatureList]
  - path: config-model/src/main/java/com/yahoo/schema/parser/IntermediateCollection.java
    symbols: [IntermediateCollection, addSchemaFromString, addSchemaFromReader, addRankProfileFile, formatException, TokenMgrException]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ParsedSchema.java
    symbols: [ParsedSchema, addFieldSet, addImportedField, verifyThat, getFieldSets]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ParsedBlock.java
    symbols: [ParsedBlock, verifyThat, blockType, getExplanation]
  - path: vespajlib/src/main/java/com/yahoo/javacc/FastCharStream.java
    symbols: [FastCharStream, formatException, findErrPos, JAVACC_EXCEPTION_FORMAT, getBeginColumn, getEndColumn]
  - path: config-model/src/main/java/com/yahoo/schema/parser/ConvertSchemaCollection.java
    symbols: [ConvertSchemaCollection, convertTypes, convertToSchemas, resolveStructInheritance]
---

# SchemaParser.jj：.sd 文法解析与源位置报错

## 先讲个场景

你写了一份 `.sd`，搜索框上线后召回一直不对。翻到 `searchfields` 那一段，你发现字段清单里有一行写着 `titel, body`——`titel` 拼错了。如果你从没见过 Vespa 的部署报错，你可能会以为这个错误会在查询时以「字段为空」的形式悄悄出现。实际不是：部署阶段就炸了，而且报错不是干巴巴的一句「解析失败」，而是告诉你出错的行号、列号，加一行原始内容，再在下面用一个 `^` 指到那个位置。你据此一眼就找到拼错的地方。

这份能力不是 `SchemaParser` 手写的字符串处理，而是 JavaCC 文法文件 `SchemaParser.jj` 生成的解析器加上一层位置格式化共同完成的。`.jj` 里有 3409 行产生式，把 `schema`、`document`、`fieldset`、`import`、`rank-profile` 这些声明一条条吞成 `ParsedSchema` / `ParsedFieldSet` 这样的中间对象；`FastCharStream.formatException` 再把 JavaCC 吐出的「行列 -1 + 字符偏移」翻译成人能读的「第几行第几列」。两条错误路径也在这里分叉：记号不认识、括号不匹配这类是语法错，走 `TokenMgrException` / `ParseException`；字段名重复、继承环、导入声明少一个点这类是语义错，走 `IllegalArgumentException`。这一页就把这条从字符流到配置对象的推进链完整拆开，顺便讲清楚每个声明顺序为什么有文法上的硬约束。

## 一句话职责

`SchemaParser.jj` 用 JavaCC 文法把 `.sd` 文本解析成 `ParsedSchema` 系列中间对象：词法层用 `SKIP` 与 `TOKEN` 定义记号（换行 `<NL>` 单独成 token），语法层用 `schema()` → `rootSchema()` → `rootSchemaItem()` 等产生式逐条归约声明，辅助方法用 `backup()` 把字符流回退给索引语言与排序表达式的嵌套解析器；语法错由 `TokenMgrException` / `ParseException` 经 `IntermediateCollection.addSchemaFromString` 捕获后用 `stream.formatException(...)` 补上行列位置，语义错则由 `ParsedBlock.verifyThat` 等直接抛 `IllegalArgumentException`，两条路径在部署日志里长得不一样。

## 机制是什么

### 一个 `.jj` 文件，两套代码

`SchemaParser.jj` 的结构是 JavaCC 标准形态：`options { ... }` 声明解析选项，`PARSER_BEGIN(SchemaParser)` 与 `PARSER_END(SchemaParser)` 之间嵌入普通 Java 代码（`package com.yahoo.schema.parser` 与一堆 import、`DeployLogger` / `ModelContext.Properties` 字段、三个辅助方法），之后是 `SKIP`、`TOKEN` 词法声明和几百条产生式。JavaCC 据这个文件生成 `SchemaParser.java`，运行时执行的是生成物，但源码里的机制都写在 `.jj` 里，改文法要同步改 `integration/schema-language-server/language-server/src/main/ccc/SchemaParser.ccc`——源码注释专门提醒了这一点。

选项里几个值直接决定行为：`UNICODE_INPUT = true` 支持 Unicode 标识符；`CACHE_TOKENS = false` 关掉 token 缓存；`DEBUG_PARSER = false` 不输出调试轨迹；`ERROR_REPORTING = true` 打开错误报告；`FORCE_LA_CHECK = true` 强制 lookahead 检查；`USER_CHAR_STREAM = true` 让解析器接受自定义字符流——这正是后面能用 `SimpleCharStream` 并在辅助方法里 `backup()` 的前提。

### 换行为什么单独成 token

`SKIP` 只列了空格、制表符、回车、换页四样：`" " | "\t" | "\r" | "\f"`。**换行不在其中**，`<NL: "\n">` 被声明成独立 token。原因在源码注释里写得很直白：newline 在若干产生式里有特殊含义。看 `lbrace()`：`(<NL>)* <LBRACE> (<NL>)*`，大括号前后允许任意数量换行；`rootSchema()` 里每条 `rootSchemaItem` 后面跟 `(<NL>)*`。如果把换行当空白跳掉，文法就无法区分「同一个块内的下一条声明」和「块结束后的换行」——`(<NL>)*` 的边界全靠这个 token 撑着。这也是为什么手写正则很难替代 JavaCC：不是认不出关键字，而是认不出「哪一行属于哪个块」。

### 记号与产生式：两层约束

词法层先决定一串字符是什么记号：`ANNOTATION`、`SCHEMA`、`SEARCH`、`DOCUMENT`、`FIELDSET`、`IMPORT`、`RANK_PROFILE` 等关键字各有 token；源码注释强调「新增 word token 必须同时加进 `identifier()` 产生式」，否则这个关键字就不能被当作标识符使用。语法层再决定记号序列是否合法：`rootSchemaItem` 只允许 15 种声明，顺序上用 `(rootSchemaItem(schema) (<NL>)*)*` 循环，每种声明内部又有自己的形状。写错一处形状就是语法错，写对形状但引用了不存在的东西就是语义错。

### 它不解决什么

文法不检查字段是否真实存在、类型是否相容、继承是否成环——这些留给解析后的 `InheritanceResolver` 与各类 processor。文法也不做配置生成：`ParsedSchema` 明确写着「Do not put complicated logic here!」，只是中间格式；真正变成 `Schema` 与配置对象是 `ConvertParsedSchemas` / `ConvertSchemaCollection` 的事。它更不负责运行期查询——这一页只到「.sd 变成配置对象」为止。

换句话说，`.jj` 守住的是「文本形状合法」这一条线：关键字拼写、大括号配对、声明内部的 token 顺序。越过这条线之后的正确性——引用是否存在、类型是否相容、继承是否有环——全部交给下游。把职责切在这里的好处是文法保持机械、可被 JavaCC 自动生成；坏处是语义错拿不到源位置，因为对象图上没有携带行列。理解这条分界，就不会指望文法去做它本来不做的事。

### 上下游是谁

- **上游**：`IntermediateCollection.addSchemaFromString` 把 `.sd` 文本包成 `SimpleCharStream` 并构造 `SchemaParser`；`addSchemaFromReader` 从 `NamedReader` 读文本并额外校验文件名必须与 schema 名一致。
- **下游**：`ConvertSchemaCollection.convertToSchemas()` 先解析结构体/注解继承，再由 `ConvertParsedSchemas.convertToSchemas()` 把 `ParsedSchema` 转成 `Schema`；`ApplicationBuilder` 把这些 `Schema` 装配成 `Application`。
- **邻居**：`rank-profile` 可以单独成文件，由 `IntermediateCollection.addRankProfileFile` 调 `parser.rankProfile(schema, null)` 解析后并入已有 schema；索引语言脚本与排序表达式各有自己的解析器，通过本页讲的 `backup()` 机制嵌进来。

<figure class="wiki-viz" data-viz="vespa-schema-parser-token-machine" data-kind="step-machine" data-title="文法逐个记号吞入并归约成配置对象的推进过程"></figure>

## 数据结构长什么样

解析产物分三层：词法记号、辅助方法的字符流状态、JavaCC 归约出的 `Parsed*` 家族。前两层是文法生成物与游标，最后一层才是业务对象。三层边界决定了「位置信息只在语法错那一刻算得出、字段名这类语义错不带行列」这个关键事实——只要记住中间对象不带源位置，很多报错样式就顺理成章。

### 词法层：SKIP、TOKEN 与 NL

`SKIP` 吞掉四种空白字符，`TOKEN` 声明几百个记号。第一个 token 是 `<NL: "\n">`，后面紧跟 `<ANNOTATION>`、`<ANNOTATIONREFERENCE>`、`<SCHEMA>`、`<SEARCH>`、`<DIVERSITY>`、`<DOCUMENT>` 等。所有 word token 都要在 `identifier()` 里列一遍，这样像 `document` 这种既是关键字又可能是用户想用的名字时，文法能明确它何时可作标识符。

### 辅助方法：三个嵌套解析器入口

`PARSER_BEGIN` 块里定义了三个关键方法。`newIndexingOperation` 把 `token_source.input_stream` 强制转成 `SimpleCharStream`，若 `token.next != null` 就 `input.backup(token.next.image.length())` 回退刚读过的字符，然后调 `IndexingOperation.fromStream(...)`，`finally` 里 `token.next = null; jj_ntk = -1;` 重置 lookahead。`functionBody` 用同样手法把函数体交给 `Utils.parseFunctionBody`，捕获 `IOException` 抛「Unexpected end of input in the body of function ...」。`getFeatureList` 把 token image 交给 `FeatureList`，把排序表达式解析器的异常包成本解析器的 `ParseException`，并拼上 `getBeginLine()` / `getBeginColumn()`。

### `ParsedSchema` 与 `ParsedBlock`

`ParsedSchema extends ParsedBlock`，用简单容器存中间结果：`myDocument`、`importedFields`、`fieldSets`、`rankProfiles`、`extraFields`、`extraIndexes`、`extraStructs` 等，都是 `ArrayList` 或 `LinkedHashMap`。类注释重复了两遍同样的告诫：用尽量简单的数据结构，不要把复杂逻辑放进来。这意味着解析期不做任何跨声明的推断——集合引用了哪些字段、导入字段指向哪个 schema、rank profile 继承了谁，都只是被记进列表或 map，留待后续 processor 处理。这种「先全收进来，再统一校验」的形态是 `ParsedSchema` 能保持简单的关键。`ParsedBlock` 则提供 `name()`、`blockType()`、`getExplanation()`、`setExplanation()` 与 `verifyThat(check, msg, details...)`；后者在条件不成立时抛 `IllegalArgumentException`，消息前缀是 `blockType + " '" + name + "' error: "`。语义校验就靠它，比如 `ParsedSchema.addFieldSet` 用 `verifyThat(!fieldSets.containsKey(fsName), "already has fieldset", fsName)` 拒绝重名，`ParsedStruct` 用相同方式拒绝自继承与重复 resolve。要注意这批异常都发生在解析之后，字符流已经不再指向出错位置，所以它们不带行列——这正是下一节要展开的语法/语义两路分叉。

### `SimpleCharStream` 与位置信息

`SimpleCharStream extends FastCharStream`，只多实现了两个 `CharStream` 接口，本身没有额外逻辑。`FastCharStream` 用 `inputStr` 与 `inputArr` 保存输入，`tokenPos` / `readPos` 两个游标记录当前 token 起点与读到的位置；`getBeginColumn()` 返回 `tokenPos + 1`，`getEndColumn()` 返回 `readPos + 1`，而 `getBeginLine()` / `getEndLine()` 都返回 `-1` 表示「未设置」。这个 `-1` 是后面位置格式化的关键锚点。

两份输入表示各司其职：`inputArr` 是字符数组，供 `readChar()` 逐字符前进，配合 `backup(int amount)` 只做 `readPos -= amount` 就能把游标退回；`inputStr` 保留完整字符串，供 `getImage()` 取 `substring(tokenPos, readPos)`，以及 `formatException` 从头遍历算行列。正是这种「数组推进 + 字符串回溯」的双表示，让嵌套解析器既能共享同一条流、又能在出错时反查任意字符偏移。这一层没有任何 schema 语义，它只管字符与游标。

<figure class="wiki-viz" data-viz="vespa-schema-parser-error-fork" data-kind="flow-chart" data-title="语法错与语义错两条报错路径的分叉图"></figure>

## 怎么实现的

### 第一步：`options` 决定生成物的形态

`.jj` 开头那组选项不是装饰。`USER_CHAR_STREAM = true` 让生成的解析器构造签名接受 `SimpleCharStream`，这才使得 `IntermediateCollection` 能传入自己的字符流；`FORCE_LA_CHECK = true` 强制 lookahead 检查，让 `rootSchemaItem` 这种多分支选择在选择前就确认记号；`ERROR_REPORTING = true` 打开 JavaCC 的错误报告，异常串里才会带 `line -1, column N` 这类可被 `formatException` 识别的格式；`CACHE_TOKENS = false` 关掉缓存，配合辅助方法里直接操作 `input_stream` 与 `backup()` 的写法。改这些选项会改变生成代码的行为，不是单纯的风格问题。

### 第二步：`PARSER_BEGIN` 块注入三个嵌套解析入口

生成出来的 `SchemaParser` 类里，JavaCC 会把 `PARSER_BEGIN` 与 `PARSER_END` 之间的 Java 代码原样搬进去。`deployLogger` 与 `properties` 两个字段挂在实例上，供产生式里的动作调用。`newIndexingOperation` 有两个重载：简版用 `SimpleLinguistics` 与 `throwsOnUse` 的 chunker/embedder/generator，测试用；完整版接收外部注入的语言学组件。两个版本都先 `input.backup(token.next.image.length())`——把当前 token 的字符数从流里退回去，让索引语言解析器从同一个位置重新开始读。

### 第三步：`finally` 块重置 lookahead

`backup()` 之后必须把 `token.next` 清空并把 `jj_ntk` 置 `-1`。`jj_ntk` 是 JavaCC 生成的 lookahead 记号缓存，若不重置，主解析器还会以为下一个记号已经在 `token.next` 里，于是嵌套解析器读完的内容会被主解析器重复消费，或者直接错位。`functionBody` 也做同样处理。这两个 `finally` 块是「两个文法共享一条字符流」能正确工作的核心，改的时候不能拆开。

### 第四步：`schema()` 决定顶层只有两种入口

`ParsedSchema schema()` 的产生式是 `(<NL>)* (schema = rootSchema() | schema = rootDocument()) { return schema; }`。也就是说一个 `.sd` 文件要么是一个带名字的 `schema` / `search` 块，要么是一串纯 document 声明（`rootDocument`），没有第三种。前者用于正常搜索定义，后者用于只声明文档类型供继承引用。开头允许任意换行，但两种入口互斥——写一半 `schema` 写一半 document 会在这一步就报语法错。

### 第五步：`rootSchema()` 钉死 schema 头的顺序

`rootSchema()` 的形状是 `<SCHEMA> | <SEARCH>` 后跟 `name = identifier()`，可选的 `<INHERITS> inherited = identifier()`，再 `lbrace()`，接着 `(rootSchemaItem(schema) (<NL>)*)*`，最后 `<RBRACE> (<NL>)* <EOF>`。这个顺序是硬约束：关键字必须在名字前，`inherits` 只能在名字后，右大括号之后只允许换行直到文件结尾。动作里 `schema = new ParsedSchema(name)`，若有继承名就 `schema.inherit(inherited)`。忘记右大括号或在大括号后写多余内容都会在 `<EOF>` 处被拒。

### 第六步：`rootSchemaItem()` 列出全部合法声明

`rootSchemaItem` 是一个 15 路分支：document、explanation、documentId、rawAsBase64、searchStemming、importField、rankingConstant、rankProfile、documentSummary、fieldOutsideDoc、indexOutsideDoc、structOutside、annotationOutside、fieldSet、onnxModelInSchema。每条内层声明只能出现在这个列表里，顺序不限，但每一种都有自己的块结构。值得注意的是 `rankingConstant` 与 `onnxModelInSchema` 标了「Deprecated: TODO: Vespa > 8: Emit warning」——文法仍然接受它们，只是规划在未来版本移除。

### 第七步：`fieldSet()` 展示「形状正确」的归约

`fieldSet(schema)` 先 `<FIELDSET> name = identifier() lbrace()`，`lbrace()` 吞掉可选换行与左大括号；块内至少一项，三选一：`<FIELDS> <COLON> name = identifier()` 后跟任意个 `<COMMA> name = identifier()`，或 `<QUERY_COMMAND> <COLON>` 后跟 `identifierWithDash()` 或 `quotedString()`，或 `matchSettings(fieldSet.matchSettings())`；每项之后 `(<NL>)*`。闭合 `<RBRACE>` 后动作里 `schema.addFieldSet(fieldSet)`。这条产生式把「字段名清单」「查询命令」「匹配设置」三种内容收进一个 `ParsedFieldSet`，但**不检查字段名是否存在**——那是后面 processor 的事，这正是语法层与语义层的分界。

### 第八步：`importField()` 把点号规格拆成三段

`importField` 的形状是 `<IMPORT> <FIELD> fieldRefSpec = identifier() <AS> aliasFieldName = identifier() lbrace() <RBRACE>`。动作里先 `Utils.count(fieldRefSpec, '.')` 数点号，不等于 1 就抛 `IllegalArgumentException("Illegal field reference spec ... Does not include a single '.'")`；等于 1 则用 `indexOf('.')` 切出 `documentReferenceFieldName` 与 `foreignFieldName`，最后 `schema.addImportedField(aliasFieldName, documentReferenceFieldName, foreignFieldName)`。注意这里抛的是未包装的 `IllegalArgumentException`——它是**语义错**，不经过 `formatException`，所以报错里没有行列位置；这是「同一处写错为什么报错信息不一样」的一个具体例子。

### 第九步：`identifier()` 的枚举与保留字

`identifier()` 是一长串替代项，从 `<ALIAS>`、`<ALWAYS>`、`<ANNOTATION>` 一直列到许多类型关键字。源码注释写着「When a word token is added it MUST be added to the identifier() production rule」——新增关键字若不加入这个列表，用户就再也不能把它当字段名或集合名。这个枚举也解释了为什么有些看起来像普通单词的写法会被文法当作标识符接受：它们本来就在列表里。

### 第十步：`SimpleCharStream` 把字符流变成可回退的游标

`FastCharStream` 保存 `inputStr` 与 `inputArr` 两份表示：`inputStr` 用于取子串与定位，`inputArr` 用于逐字符读。`beginToken()` 把 `tokenPos = readPos` 再读一个字符，`getImage()` 返回 `inputStr.substring(tokenPos, readPos)`。`backup(int amount)` 只是 `readPos -= amount`，配合辅助方法里的 `input.backup(token.next.image.length())` 就能把刚 consumed 的 token 退回。这个设计让索引语言与排序表达式可以「借用」主解析器的字符流，而不需要各自再读一遍文件。

### 第十一步：语法错的捕获与位置重写

`IntermediateCollection.addSchemaFromString` 里 `new SimpleCharStream(input)` → `new SchemaParser(stream, deployLogger)` → `parser.schema()`。若 schema 为 null 抛 `IllegalArgumentException("No schema content")`；若已存在同名 schema 抛 `Duplicate schemas named ...`。两个 catch 分开处理：`TokenMgrException` → `new ParseException(stream.formatException("Unknown symbol: " + Exceptions.toMessageString(e)))`；`ParseException` → `new ParseException(stream.formatException(Exceptions.toMessageString(pe)))`。两条都调用 `formatException` 把「未知符号」和「解析失败」的消息补上位置信息。

### 第十二步：`formatException` 如何从 `-1` 算出行列

`FastCharStream.formatException` 先 `findErrPos(parseException)` 从异常串里找 `JAVACC_EXCEPTION_FORMAT`（常量值 `"line -1, column "`），取出其后的数字作为字符偏移 `errPos`。然后从输入开头遍历到 `errPos - 1`，遇到 `\n` 就把行号加一、列号归零，否则列号加一。接着把原消息里的 `line -1, column N` 替换成 `line X, column Y`，再追加 `"\nAt position:\n"`、出错那一行的原文，以及 `errColumn` 个空格加一个 `^`。若偏移为负或超出输入长度，就原样返回消息不改写——这就是报错能精确指到某一行某一列的实现。

### 第十三步：`addSchemaFromReader` 补上文件名校验

`addSchemaFromStringWithFileName` 先调 `addSchemaFromString`，再用 `baseName(fileName)` 取去掉目录与扩展名的文件名，与 `parsed.name()` 比较；不等就抛 `IllegalArgumentException`，要求文件必须叫 `<schema 名>.sd`。`addSchemaFromReader` 在更高一层把 `ParseException` 包成 `"Failed parsing schema from '<文件名>'"`，把 `IOException` 包成 `"Failed reading from '<文件名>'"`。于是最终部署日志里的错误是三层叠加：文件名上下文 + 格式化后的行列 + 原始解析消息。

### 第十四步：语义错由 `verifyThat` 直接抛

`ParsedBlock.verifyThat` 在校验失败时抛 `IllegalArgumentException`，消息前缀是 `blockType + " '" + name + "' error: "`。`ParsedSchema.addFieldSet` 用它拒绝重名集合，`ParsedStruct` 用它拒绝自继承与重复 resolve，`ParsedSchema.resolveInherit` 用它检查「非继承名不可 resolve」。这些错误不经过 `formatException`，所以没有行列信息——它们在解析完成后才被发现，字符流已经不再指向出错位置。想给出位置只能在解析时把行列附到中间对象上，而当前实现没有这么做。

### 第十六步：token 声明与 `identifier()` 必须同步维护

词法层每加一个 word token，`identifier()` 产生式就要同步加一项，源码注释用大写 MUST 强调这件事。原因在产生式结构：`identifier()` 是一长串 `<ALIAS> | <ALWAYS> | <ANNOTATION> | ...` 的替代项，从 3223 行一直列到文件尾附近。像 `<DOCUMENT>`、`<AS>`、`<CONSTANT>` 这样的记号既承担语法关键字的角色，又必须在 `identifier()` 里出现，用户才能把它们写成字段名、集合名或别名。如果只加 token 不加替代项，这个单词在 schema 里就再也不能当标识符用——原本能写的字段名突然报语法错，而且报错点离真正的改动很远，排查起来非常别扭。这条约束把词法层与语法层绑成一个整体：改一处必须改另一处。

### 第十七步：`rootDocument()` 是纯文档类型的第二入口

`schema()` 的两个分支里，`rootDocument()` 处理只含 document 声明的文件。它的形状是 `(schema = rootDocumentItem(schema) (<NL>)*)* <EOF>`，没有 `<SCHEMA>` 头、没有大括号包裹，靠 `rootDocumentItem` 逐条收集 document 级声明直到文件结束。这条入口服务于文档类型继承：一份文件可以只声明若干文档类型供别的 schema `inherits` 引用，而不是一份完整的可搜索定义。与 `rootSchema()` 相比，它少了 schema 名与继承声明，也少了外层花括号——两种入口互斥，`schema()` 一旦选了 rootSchema 就不会再尝试 rootDocument，反过来也一样。把 document 声明写到一半又混进 schema 头，会在 `<EOF>` 附近被拒。

### 第十八步：`rankProfile` 支持独立文件追加

`rankProfile(ParsedSchema schema, ParsedRankProfile outer)` 的形状是 `(<MODEL> | <RANK_PROFILE>) name = identifierWithDash()`，可选 `inheritsRankProfile(profile)`，然后 `lbrace()`、若干 `rankProfileItem`、闭合 `<RBRACE>`。参数 `outer` 用于嵌套 profile，`identifierWithDash()` 允许名字里带连字符——这是排序配置里常见的命名习惯。这个文件入口由 `IntermediateCollection.addRankProfileFile` 驱动：它先按名字找到已解析的 `ParsedSchema`，再用同一个 `SimpleCharStream` 调 `parser.rankProfile(schema, null)`，把结果并进已有 schema。捕获 `ParseException | TokenMgrException` 后，异常被包成带文件名的消息再交给 `stream.formatException`。也就是说，rank profile 可以脱离主 `.sd` 单独成文件，但解析仍复用同一个文法类与同一套位置格式化。

### 第十九步：`importField()` 的语义错为什么没有位置

`importField` 是「形状合法但语义非法」的典型。文法只要求 `<IMPORT> <FIELD> fieldRefSpec = identifier() <AS> aliasFieldName = identifier()` 加一对空大括号；`fieldRefSpec` 是不是真的形如 `refField.targetField`，要到动作代码里才查。动作先 `Utils.count(fieldRefSpec, '.')`，不等于 1 就抛 `IllegalArgumentException("Illegal field reference spec '" + fieldRefSpec + "': Does not include a single '.'")`。这个异常是动作里直接抛的，不经过 `IntermediateCollection` 的两个 catch（它们只抓 `TokenMgrException` 与 `ParseException`），所以既不会被 `formatException` 包装，也没有行列信息。一个点都没有、或者有两个点，都会在这里被拒——写错时日志里只有规格串本身和别名，没有指向 .sd 的 `^`。这正是「语法层管形状、语义层管合法性」这条分界线的直接体现。

### 第二十步：`finally` 块漏写会静默错位

`newIndexingOperation` 与 `functionBody` 都有 `finally { token.next = null; jj_ntk = -1; }`。这两行不是清理风格的讲究，而是正确性的前提。`jj_ntk` 是 JavaCC 生成的 lookahead 记号缓存，记录「下一个记号是什么」；`token.next` 是已经预读过的记号。嵌套解析器通过 `backup()` 把字符流退回后，主解析器必须忘记先前预读的内容，否则它会以为下一个记号已经在手里，从而跳过一段输入或重复消费。因为两个解析器共享同一个 `SimpleCharStream`，任何一方的游标残留都会污染另一方。这类 bug 不会抛异常，只会让解析结果静默错位——表现是某个字段莫名其妙丢失或函数体被截断。所以这两个 `finally` 块是整个嵌套机制的枢纽，改动时必须成对保留。

### 第十五步：解析完成后 Who 接手

`IntermediateCollection.resolveInternalConnections()` 调 `InheritanceResolver.resolveInheritance()`，后者查父 schema 是否存在、做 `inheritanceCycleCheck` 环检测，失败同样抛 `IllegalArgumentException`。再往后 `ConvertSchemaCollection.convertToSchemas()` 先 `resolveStructInheritance()` 与 `resolveAnnotationInheritance()`，然后 `ConvertParsedSchemas.convertToSchemas()`：`typeConverter.convert(false)`，遍历 `orderedInput`，`parsed.getInherited()` 为空则无继承、一个则 `Optional.of`、多个直接抛「cannot inherit more than once」，造出 `Schema` 后 `inherited.ifPresent(parentName -> ... schema.setInheritedSchema(possibleParent))`，最后 `convertSchema(schema, parsed)`。文法在这里交棒，后面的机制就不再属于 `.jj` 了。

回看这二十步，值得记住的是文法只做「形状 + 归约」两件事：它保证声明按产生式排列、把记号收进 `Parsed*` 容器，然后把存在性、类型、继承这类判断交给下游。位置信息是唯一的例外——它不是存在对象里，而是在语法错抛出的一瞬间由 `formatException` 从字符流临时反算出来。理解这个分工，就既能解释为什么括号写错能精确到列，也能解释为什么字段名拼错只能报对象名：两者分属两段流水线，报错样式自然不同。

<figure class="wiki-viz" data-viz="vespa-schema-parser-source-segments" data-kind="array-segments" data-title="源文件行列位置到配置对象的索引分段布局"></figure>

## 一次操作里数据怎么变

同一段输入，正确写法与错误写法走的是两条完全不同的路。把两条路并排走一遍，前面讲的记号推进、语义校验、位置格式化就都能落到具体字符上。

拿一段包含 `schema music { fieldset searchfields { fields: title, body } }` 的输入走一遍。字符流从 `SimpleCharStream` 开始，`tokenPos` 与 `readPos` 都是 0。`schema()` 先跳过开头换行，进入 `rootSchema()`：`<SCHEMA>` 被认出，`identifier()` 归约出 `music`，`lbrace()` 吞掉换行与 `{`，`rootSchemaItem` 选到 `fieldSet(schema)`。

`fieldSet()` 里 `<FIELDSET>`、`identifier()` 归约出 `searchfields`，`lbrace()` 再吞换行与 `{`。`<FIELDS>` 与 `<COLON>` 连续匹配，`identifier()` 归约出 `title`，`schema.addFieldSet(fieldSet)` 之前的动作把每个名字 `fieldSet.addField(name)` 塞进 `ParsedFieldSet`。逗号与 `body` 重复一次，闭合 `}` 后 `schema.addFieldSet(fieldSet)` 把集合放进 `ParsedSchema.fieldSets`。此时还没有任何字段存在性检查。

现在把 `title` 改成 `titel` 但 schema 里没有这个字段：文法照常归约成功，因为 `titel` 也是合法的 `identifier()`。错误要到 processor 阶段才被抓到——`FieldSetSettings.checkFieldNames` 用 `schema.getField(f) == null` 发现它，抛 `Field 'titel' in fieldset 'searchfields' does not exist.`。那种报错没有行列信息，因为解析期字符流早已走完。

再换一种错法：把 `fieldset` 写成 `fieldset searchfields { field: title }`（`field` 不是 `<FIELDS>` token）。`rootSchemaItem` 选到 `fieldSet` 分支后期待 `<FIELDS>` 或 `<QUERY_COMMAND>` 或 match 设置，遇到未知记号就抛 `TokenMgrException` / `ParseException`。`IntermediateCollection.addSchemaFromString` 的两个 catch 分别把它们包装：`TokenMgrException` 走 `"Unknown symbol: " + Exceptions.toMessageString(e)`，`ParseException` 走 `Exceptions.toMessageString(pe)`，两者都再经 `stream.formatException(...)`。后者从异常串里取出字符偏移，重算行列，把内部格式换成 `line X, column Y`，再追加一行原文与 `^` 指向的消息。两类错误在日志里一眼可分：带行列与 `^` 的是语法错，不带的是语义错——同一个 `.sd` 文件里不同的写错方式，落在这条流水线的不同位置，报错样式自然不一样。把这段输入保存成文件再部署时，`addSchemaFromReader` 还会先用 `baseName(fileName)` 校验文件名与 schema 名一致，不一致又是一层不带行列的 `IllegalArgumentException`——它连解析器都还没进。

最后看嵌套解析器的走法。走到 `function` 声明的函数体时，主解析器已经 consumed 到 `{`，`functionBody` 把 `input_stream` 转成 `SimpleCharStream`，若 `token.next` 非 null 就 `backup(token.next.image.length())`，把下一个 token 的字符退回，再交给 `Utils.parseFunctionBody` 读完整段表达式；`finally` 里清空 `token.next` 并把 `jj_ntk` 置 `-1`，主解析器随后从正确位置继续。索引语言脚本则走 `newIndexingOperation`：同样先回退，再 `IndexingOperation.fromStream(input, multiline, linguistics, chunkers, embedders, generators)`，让脚本解析器接手。两个入口共用一套「回退 → 嵌套解析 → 重置 lookahead」的模板，区别只在把字符流交给谁。

## 关键取舍

**换行独立成 token vs 当空白跳过。** 独立成 token 让 `lbrace()` 与 `(<NL>)*` 能精确表达块边界，代价是每个产生式都要显式写 `(<NL>)*`，文法啰嗦但行为可预测；当空白跳过会让「同一块内的下一条声明」变得无法区分。

**语法错带位置 vs 语义错不带位置。** 语法错在字符流还在当前位置时抛出，`formatException` 能把偏移翻成行列；语义错在解析完成后的对象图上抛出，没有流可查。当前实现选择不在中间对象上携带源位置，换来 `ParsedSchema` 的简洁，代价是字段名拼错这类错误只能报对象名，不能报行列。

**嵌套解析器共享字符流 vs 各自重新读。** `backup()` + `jj_ntk` 重置让索引语言与排序表达式共用一条流，省掉重复读取与位置换算；代价是两段文法必须严格约定 consumed 到哪里，`finally` 块一旦漏写就会静默错位。

## 边界与常见误解

- **误解一：`.sd` 解析在查询时进行。** 不是。解析发生在部署期，`IntermediateCollection` → `ConvertSchemaCollection` → `ApplicationBuilder`，运行期只消费生成好的配置。
- **误解二：报错里的 `line -1, column N` 是 bug。** 不是。`FastCharStream.getBeginLine()` 故意返回 `-1` 表示「未设置」，`formatException` 从异常串里识别 `JAVACC_EXCEPTION_FORMAT` 后再换成真实行列；`-1` 只是内部锚点。
- **误解三：字段名拼错会报带行列的语法错。** 不会。`titel` 是合法 `identifier()`，文法照常归约，错误在后续 processor 里以 `IllegalArgumentException` 抛出，没有行列信息。
- **误解四：`ParsedSchema` 已经是可用的 Schema。** 不是。它明确写着「Do not put complicated logic here!」，只是中间格式；字段解析、继承展开、配置生成都在 `ConvertParsedSchemas` 与 processor 里。
- **误解五：改 `.jj` 只需要改一个文件。** 源码注释提醒：`SchemaParser.ccc`（language server）要同步改，否则编辑器里的语法高亮与部署期解析会不一致。
- **误解六：`import field ref.target as alias {}` 里的点号由文法校验。** 不是。文法只要求 `fieldRefSpec` 是一个 `identifier()`，点数由动作里的 `Utils.count(fieldRefSpec, '.')` 检查，不等 1 抛的是不带行列的 `IllegalArgumentException`。
- **误解七：导入字段的目标名写错会带行列报错。** 不会。它经文法归约成 `ParsedSchema.ImportedField` 后要等 `ImportedFieldsResolver` 用 `targetSearch().getField(...)` 解析，目标不存在这类错在 processor 阶段抛出，同样不带行列。带行列的只有形状错。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `config-model/src/main/javacc/SchemaParser.jj` | `SchemaParser`、`rootSchema`、`rootSchemaItem`、`fieldSet`、`importField` | 文法主体与产生式 |
| `config-model/src/main/javacc/SchemaParser.jj` | `newIndexingOperation`、`functionBody`、`getFeatureList` | 嵌套解析器与字符流回退 |
| `config-model/src/main/java/com/yahoo/schema/parser/IntermediateCollection.java` | `addSchemaFromString`、`addSchemaFromReader`、`addRankProfileFile` | 解析入口与错误包装 |
| `config-model/src/main/java/com/yahoo/schema/parser/ParsedSchema.java` | `ParsedSchema`、`addFieldSet`、`addImportedField` | 中间对象 |
| `config-model/src/main/java/com/yahoo/schema/parser/ParsedBlock.java` | `ParsedBlock`、`verifyThat` | 语义校验的异常出口 |
| `vespajlib/src/main/java/com/yahoo/javacc/FastCharStream.java` | `FastCharStream`、`formatException`、`findErrPos` | 字符偏移到行列的换算 |
| `config-model/src/main/java/com/yahoo/schema/parser/ConvertSchemaCollection.java` | `convertToSchemas`、`resolveStructInheritance` | 中间对象到 Schema 的转换 |

## 参考

- [Vespa 官方文档：schema 语法参考](https://docs.vespa.ai/en/reference/schemas/schemas.html)
- [JavaCC 官方文档](https://javacc.github.io/javacc/)
- [Vespa 源码仓库：config-model 模块](https://github.com/vespa-engine/vespa/tree/master/config-model)

## 与主核 / AI 的关系

**与主核的关系**：`SchemaParser.jj` 相当于主核的 SQL 词法/语法分析器——都把声明式文本变成中间 AST，再交给后续阶段做语义校验与执行计划。差别在主核把 `pg_settings.source`、`EXPLAIN` 这类来源信息做成可查询视图，而 Vespa 只在报错时临时算出行列，中间对象不携带源位置；这导致「字段名拼错」这类语义错没有精确位置。对主核而言，值得坚持的是把 source position 一路带到 AST 节点上，而不是只在语法错误时计算一次。

**与 AI 工程的关系**：agent 系统里大量配置（工具 schema、检索策略、提示词模板）也需要「文本 → 对象」的解析。Vespa 的教训有两条：其一，语法层与语义层要分清——形状错误能带精确位置，引用错误需要另一套校验；其二，嵌套语言共享字符流时必须成对处理回退与 lookahead 重置，否则会静默错位。给 LLM 生成配置文件做校验时，这两条同样成立：既要报告「哪一行格式不对」，也要报告「哪个引用不存在」，而且两者的报错样式应当可区分。
