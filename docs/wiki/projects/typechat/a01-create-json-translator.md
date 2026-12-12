---
project: typechat
feature: create-json-translator
title: createJsonTranslator 把模型与校验器绑成一个翻译器
page_type: feature
schema_version: 2
refs:
  - path: typescript/src/typechat.ts
    symbols: [createJsonTranslator, TypeChatJsonTranslator, TypeChatJsonValidator, TypeChatTranslatorOptions, translate]
  - path: typescript/src/modelTypes.ts
    symbols: [TypeChatLanguageModel, PromptSection, PromptContent]
  - path: typescript/src/result.ts
    symbols: [Result, Success, withResponseMetadata]
  - path: typescript/src/schemaValidation.ts
    symbols: [typeChatSchemaValidation]
  - path: typescript/src/model.ts
    symbols: [createLanguageModel, createOpenAILanguageModel]
---

# createJsonTranslator 把模型与校验器绑成一个翻译器

## 先讲个场景

你在做一个日历助手，用户说「明天下午三点跟张伟开半小时会」。你想让模型把这句话变成一棵结构化对象，而不是一段散文。于是你手上恰好有两样东西：

- 一个**能收 prompt、吐文本**的模型对象。它可能是 `createLanguageModel(process.env)` 按环境变量挑出来的 OpenAI/Azure 封装，也可能是你自己用公司网关包的一层 `fetch`。
- 一个**能判对错**的校验器。TypeScript 项目里它是虚拟编译器（拿真 TS 编译器把 JSON 当字面量做类型检查），Zod 项目里它是 `safeParse`。

这两样东西的接口是完全不对称的：模型只会 `complete(prompt)` 给你一段字符串，它不知道「日历事件」长什么样；校验器知道「日历事件」长什么样，但它不会说话，也不会写 prompt。中间那层胶水——**把 schema 变成 system 消息、把用户请求变成 user 消息、从模型回复里截出 JSON、把校验失败翻译成一段模型看得懂的纠正指令、再问一次**——就是这一页要讲的 `createJsonTranslator`。

第一次读它的人通常会被两个地方绊住。第一，这个函数短得出奇：它没有任何网络调用、没有一次 `JSON.parse`、连 schema 都不碰一下，只是把一个对象字面量填满就返回了。第二，它返回的那个对象上居然有个 `stripNulls: false`，而同一个文件底部又有一个叫 `stripNulls` 的函数——同名两物，一个是实例上的布尔开关，一个是模块级的递归清理函数。这两件事合起来说明它的定位：**`createJsonTranslator` 是装配工，不是工人**。它把「谁会说话」和「谁会判对错」用闭包焊在一个普通对象上，真正的活儿全在 `translate` 被调用的那一刻才发生。

看清这一点之后，很多后续问题会自动回答：为什么换模型不用改校验器？为什么 `attemptRepair` 能在实例上关掉？为什么拼错 `promptLayout` 会立刻抛错而不是悄悄退回默认？为什么 `validateInstance` 默认值是个「什么都不做」的 `success`？

## 一句话职责

`createJsonTranslator` 是一个工厂函数：它接收一个 `TypeChatLanguageModel`（只会 `complete`）和一个 `TypeChatJsonValidator<T>`（会 `getSchemaText`、`getTypeName`、`validate`），把两者连同九个字段（`attemptRepair: true`、`stripNulls: false`、`validateInstance: success` 以及五个闭包方法）一次性装进一个普通对象，返回 `TypeChatJsonTranslator<T>`；**它自己不发请求、不解析 JSON、不碰 schema**，只是先做一道 `promptLayout` 合法性检查（只接受 `"schema-first"` 与 `"legacy"`），然后把「拼 prompt、截花括号、调校验器、失败修一次」的全部逻辑留到调用方调 `translate` 时才执行。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应工厂里的一段代码：

1. **把「能力」和「约束」解耦成两个可替换的参数**。如果不做这层解耦，一个「自然语言转日历事件」的模块会把三件事搅在一起：HTTP 细节（endpoint、鉴权、重试）、类型知识（日历事件的字段）、解析策略（从哪截 JSON）。任何一样变了都要改同一份代码。`createJsonTranslator` 把前两样变成构造参数、把第三样变成实例上可覆写的钩子，于是「换模型」「换 schema」「换修复文案」变成三个互不影响的动作。这也是为什么它的类型参数 `T` 只出现在第二个参数上——模型对类型一无所知，`T` 是校验器带来的。
2. **给「一次翻译」一个固定的收口**。调用方只想要一个 `Result<T>`：成功就是 `success: true` 加一个已校验的对象，失败就是 `success: false` 加一条能读的诊断。中间有多少种失败（模型报错、回复里没有花括号、JSON 语法错、schema 不匹配、业务钩子拒绝）不该泄漏到调用点。工厂返回的 `translate` 就是那个唯一收口：它把五种失败归一成同一个 `Error` 形状，并且只在需要时挂上元数据。
3. **让「默认行为」显式写在装配处，而不是藏在实现里**。`attemptRepair: true`、`stripNulls: false`、`validateInstance: success` 这三个默认值写在对象字面量里，读工厂的十几行就能看全一个翻译器的初始姿态；要改就在实例上赋值。对照的是「在 `translate` 内部 `if (options?.attemptRepair !== false)`」那种写法——默认值散落在分支条件里，读者必须把所有分支读完才知道出厂状态。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **不做模型与校验器的一致性检查**。`createJsonTranslator(calendarModel, coffeeShopValidator)` 在 TypeScript 里完全合法：`T` 从校验器推导出「咖啡店订单」，而模型那边可能被另一个 system prompt 教成了「日历事件」。工厂不比对、不预检、不警告。schema 与模型提示词是否说的是同一件事，责任在调用方。
- **不发请求，也不预检 schema**。`schema` 的合法性检查（`typeChatSchemaValidation` 那个唯一符号）发生在 `translate` 的第一行，而不是构造时。所以「坏 schema 不浪费一次模型请求」这条保证成立，但它的时机是翻译期。构造期唯一的失败是 `promptLayout` 拼错。
- **不保证 `attemptRepair` 是「每次失败都修」**。实例字段只是初值，`translate` 在开头把它快照成本地变量，修复一次之后把**本地变量**置 false；实例上的 `attemptRepair` 永远是 `true`（除非你自己改）。
- **不缓存任何东西**。同一个翻译器连续 `translate` 两次，`createSystemPrompt()` 会被调用两次、`getSchemaText()` 也会被调用两次。schema 文本的缓存（如果有）在校验器实现里，不在翻译器里。

### 上下游是谁

- **上游**：`createLanguageModel(env, options)` 或 `createOpenAILanguageModel(apiKey, model, endPoint, org, options)` 产出 `TypeChatLanguageModel`；`createTypeScriptJsonValidator`、`createZodJsonValidator` 之类的工厂产出 `TypeChatJsonValidator<T>`。这两个工厂都不依赖翻译器，翻译器依赖它们的**接口**而不是实现。
- **下游**：`translate` 的返回值是 `Result<T>`，由 `withResponseMetadata` 收口；调用方拿 `success` 分支的 `data` 直接用，拿失败分支的 `message` 与 `responseText` 做审计或重试。
- **邻居**：`createProgramTranslator` 是在这个工厂之上再包一层——它调用 `createJsonTranslator`，然后覆写 `createSystemPrompt` 与 `createRepairPrompt`。所以这一页讲的所有字段，在程序翻译器里都还在，只是有两个被换掉了。

<figure class="wiki-viz" data-viz="typechat-translator-ownership" data-kind="graph-relate" data-title="翻译器、模型、校验器与结果四者的拥有关系：model/validator 是构造参数，attemptRepair 与 stripNulls 是实例开关"></figure>

## 数据结构长什么样

### 两个构造参数的类型

工厂只要两个位置参数加一个可选选项对象，三者的形状决定了后面所有行为：

| 参数 | 类型 | 翻译器用它做什么 | 它自己不知道什么 |
|---|---|---|---|
| `model` | `TypeChatLanguageModel` | `translate` 里 `model.complete(prompt)` | 不知道 `T`、不知道 schema、不知道什么叫「合法 JSON 对象」 |
| `validator` | `TypeChatJsonValidator<T>` | 取 `getTypeName()` 与 `getSchemaText()` 拼 system 消息，取 `validate(jsonObject)` 判对错 | 不会说话，不会写 prompt，不会重试 |
| 选项 | `TypeChatTranslatorOptions` | 只读一个字段 `promptLayout` | 没有别的字段 |

`TypeChatLanguageModel` 的必填项只有一个方法 `complete(prompt: string | PromptSection[]): Promise<Result<string>>`，另外四个全是可选的调参字段：`retryMaxAttempts`、`retryPauseMs`、`timeoutMs`、`maxResponseBytes`。这五个字段共同定义了「模型」这个概念的最小面：**它就是「给一段 prompt，还你一段字符串或一个错误」**。注意 `complete` 收的是 `PromptSection[]` 而不仅是字符串——多段消息（system/user/assistant）从第一天起就在接口里，而不是后来打的补丁。

`TypeChatJsonValidator<T>` 有三个必填方法：`getSchemaText()` 返回 TypeScript 源码文本，`getTypeName()` 返回目标类型名，`validate(jsonObject: object): Result<T>` 返回校验结果。**`validate` 收的是对象不是文本**：文本层的截取与 `JSON.parse` 已经在翻译器里做完了，校验器只面对「一个已经被解析出来的 JS 值」。这条分界很重要，它解释了为什么花括号截取那件事必须留在翻译器里：任何校验器都不该重复实现「从散文里挖 JSON」。

### 一个可选的第四方法

`TypeChatJsonValidatorWithSchemaValidation<T>` 在三个方法之上多一个用唯一符号做键的方法：

```ts
export interface TypeChatJsonValidatorWithSchemaValidation<T extends object> extends TypeChatJsonValidator<T> {
    [typeChatSchemaValidation](): Result<void>;
}
```

这个符号是 `Symbol.for("typechat.schemaValidation")`，用 `Symbol.for` 而不是 `Symbol()` 是因为它要能跨模块实例、跨打包边界被认出来。翻译器不要求校验器实现它——`translate` 里用可选调用 `schemaValidator[typeChatSchemaValidation]?.()` 探一下，没有就跳过预检。所以自定义校验器不实现这个方法也能用，只是少了「schema 坏掉时不浪费一次模型请求」这条优化。

### 实例上的十个字段

工厂返回的对象字面量有 9 个键，接口上第 10 个是可选的 `getLegacyPromptParts`（默认不赋值，读出来是 `undefined`）：

| 字段 | 类型 | 出厂值 | 谁在什么时候读它 |
|---|---|---|---|
| `model` | `TypeChatLanguageModel` | 第一个参数，原样存 | `translate` 每轮循环开头 `model.complete(prompt)` |
| `validator` | `TypeChatJsonValidator<T>` | 第二个参数，原样存 | 拼 system 消息时取 schema，解析成功后 `validate` |
| `attemptRepair` | `boolean` | `true` | `translate` 开头快照成本地变量，之后只读本地变量 |
| `stripNulls` | `boolean` | `false` | `JSON.parse` 成功之后、`validate` 之前 |
| `createSystemPrompt` | `() => string` | 闭包函数 | schema-first 组装 prompt 时**无参**调用 |
| `createRequestPrompt` | `(request: string) => PromptContent` | 闭包函数 | 只在 legacy 布局且 request 是字符串时调用 |
| `getLegacyPromptParts` | `() => readonly [string, string]` | 未赋值 | `legacyPromptParts` 里先看实例有没有，有就抢先 |
| `createRepairPrompt` | `(validationError: string) => string` | 闭包函数 | 首轮失败、追加修复消息时 |
| `validateInstance` | `(instance: T) => Result<T>` | `success`（恒等包装） | schema 校验**通过之后**才调用 |
| `translate` | `(request, promptPreamble?) => Promise<Result<T>>` | 闭包函数 | 调用方唯一入口 |

三点值得单独看。

**第一，出厂值是「三个常量 + 五个函数」。** 三个常量是 `attemptRepair: true`、`stripNulls: false` 与 `validateInstance: success`（前两个是布尔，第三个直接引用了 `result.ts` 里的 `success`）；五个函数里四个是内部闭包、`success` 是模块导入。没有 `null`、没有 `undefined`（除了那个刻意留空的可选钩子），也没有在函数体里 `if` 出来的默认值。这意味着 `createJsonTranslator(model, validator)` 与 `createJsonTranslator(model, validator, { promptLayout: "schema-first" })` 得到**行为完全相同**的两个对象（只是第三个参数那次解构的路径不同）。

**第二，`validateInstance: success` 是「一层的恒等包装」。** `success` 来自 `result.ts`，签名是 `success<T>(data: T): Success<T>`，实现就是返回 `{ success: true, data }`。所以默认钩子做的事情是：把一个已经通过 schema 校验的对象再包一层 `Success`。为什么要包而不是直接不调用？因为 `translate` 里那段是 `schemaValidation.success ? typeChat.validateInstance(schemaValidation.data) : schemaValidation`——写成三元的用意是「成功才有第二道关」，而「第二道关默认放行」用一个真函数表达，比用 `if (typeChat.validateInstance)` 表达更统一：钩子永远存在、永远返回 `Result<T>`，调用点不需要额外分支。

**第三，`stripNulls` 这个键是布尔，不是函数。** 模块底部那个 `stripNulls(obj: any)` 函数是另一件东西：它递归删掉值为 `null` 的属性，遇到数组就 `filter` 掉 `null` 元素。工厂里 `stripNulls(jsonObject)` 调的是模块函数（闭包里没有同名局部绑定，键名不构成局部变量）；而 `if (typeChat.stripNulls)` 读的是实例上的布尔开关。同名两物在同一个文件里共存，是这一页最容易读错的一处。

<figure class="wiki-viz" data-viz="typechat-translator-fields" data-kind="struct-layout" data-title="TypeChatJsonTranslator 上可配置字段的排布：attemptRepair 默认 true、stripNulls 默认 false、validateInstance 默认 success"></figure>

### 闭包，而不是类

返回的对象没有原型链上的方法、没有 `constructor`、没有 `this`。所有函数都是 `createJsonTranslator` 内部的函数声明，通过闭包抓到 `model`、`validator` 和 `typeChat` 三个名字。

这个形状有两个直接后果：

- **方法可以整体换掉，且换掉之后内部调用会生效**。`typeChat.createSystemPrompt()` 这种写法是「通过实例读字段再调用」，所以 `translator.createSystemPrompt = () => "..."` 之后再 `translate`，新函数真的会被用上。这就是 `createProgramTranslator` 覆写 prompt 的实现方式。
- **拆开一个方法不会连带别的**。`createSystemPrompt` 与 `createRepairPrompt` 是两个独立字段，前者在拼 prompt 时读、后者在追加修复消息时读。把其中一个换成自定义实现，另一个保持默认，是正常用法而不是特例。

代价是没有继承：没有子类可以 `super.translate` 再加工。要给 `translate` 加日志，只能在外面包一层 `async function loggedTranslate(...)`，或者替换 `model.complete`。这是一次有意的换取——见「关键取舍」。

## 怎么实现的

### 第一步：三个参数的解构决定了默认值落在哪里

```ts
export function createJsonTranslator<T extends object>(
    model: TypeChatLanguageModel, validator: TypeChatJsonValidator<T>, { promptLayout = "schema-first" }: TypeChatTranslatorOptions = {}
): TypeChatJsonTranslator<T> {
```

第三个参数的写法值得逐字看：`{ promptLayout = "schema-first" }: TypeChatTranslatorOptions = {}`。这里有两层默认值：

- 外层 `= {}` 管「第三个参数整个没传」——`createJsonTranslator(model, validator)` 里的选项是 `undefined`，被换成空对象，否则解构会抛错。
- 内层 `promptLayout = "schema-first"` 管「传了选项对象但没有这个字段，或显式传了 `undefined`」——`{ promptLayout: undefined }` 与 `{}` 等价。

所以「默认布局」这个语义由**解构默认值**表达，而不是由函数体里 `promptLayout = promptLayout ?? "schema-first"` 表达。差别在可读性上：读签名就知道缺省是什么，不用往下翻。

### 第二步：类型参数 T 只从 validator 来

签名里 `T extends object` 出现两次：一次在 `validator: TypeChatJsonValidator<T>`，一次在返回值 `TypeChatJsonTranslator<T>`。`model` 的类型里没有 `T`。

于是 `T` 的推导路径只有一条：**从第二个实参的校验器类型反推**。`createTypeScriptJsonValidator<CalendarEvent>(schema, "CalendarEvent")` 返回 `TypeChatJsonValidator<CalendarEvent>`，工厂就得到 `T = CalendarEvent`，返回值就是 `TypeChatJsonTranslator<CalendarEvent>`，`translate` 的返回就是 `Promise<Result<CalendarEvent>>`。

这条单向推导同时解释了一个「看起来该有但没有」的约束：`T extends object` 限制了目标类型不能是 `string`、`number`、`boolean` 这类原始类型，也不能是数组吗？数组是 `object`，所以 `T = CalendarEvent[]` 在类型上合法，但 `translate` 里那句 `jsonObject: object = {}` 与花括号截取（找第一个 `{` 到最后一个 `}`）会让顶层数组的回复截不出来——这是类型允许但实现不支持的组合，属于边界而不是 bug。

### 第三步：先做一道运行时检查，再装字段

```js
if (promptLayout !== "schema-first" && promptLayout !== "legacy") {
    throw new Error(`Unknown promptLayout: ${promptLayout}. Expected "schema-first" or "legacy".`);
}
```

这四行是函数体里**唯一可能抛错**的地方，也是唯一的提前退出。为什么要在一个已经被 TypeScript 约束成联合类型的字段上再做一次字符串比较？因为这道闸防的不是类型错误，是**类型系统之外**的三种输入：从 JSON 配置文件读出来的 `promptLayout`、被 `as any` 强转过的值、以及不走 TypeScript 的 JS 调用方。对一个做 0.3 迁移的库来说，这三条路都很真实——应用从 README 抄了一段配置，把 `"schema-first"` 抄成 `"schemaFirst"`，如果静默走默认布局，症状会是「schema 好像没生效」，而不是一条明确的错误。

注意检查用的是**白名单**（必须等于两个合法值之一）而不是黑名单（不等于 `"legacy"` 就当 schema-first）。白名单的代价是多写一次比较，收益是任何新加的布局名、任何拼写错误、任何大小写差异都会在构造瞬间暴露。

### 第四步：九个字段一次摆好，然后 `return`

```js
const typeChat: TypeChatJsonTranslator<T> = {
    model,
    validator,
    attemptRepair: true,
    stripNulls: false,
    createSystemPrompt,
    createRequestPrompt,
    createRepairPrompt,
    validateInstance: success,
    translate
};
return typeChat;
```

对象字面量在前、`return` 在后，中间没有别的语句。这个顺序是被闭包需要的：`createSystemPrompt` 等五个函数声明写在 `return` **之后**（函数声明会提升，所以能先被引用），它们体内引用 `typeChat`——如果 `return` 之后还有代码，那些代码就永远不会执行。把 `const typeChat = {...}; return typeChat;` 放最前面，等于宣告「这个函数体里除了函数声明，只有这一件事」。

字段顺序也不是随意的：前两个是构造参数（外部给的能力），中间四个是行为开关与钩子（外部可改的策略），最后一个是入口。读这个字面量等于读一遍「一个翻译器由什么组成」。

### 第五步：promptLayout 的两道闸分处两个时刻

`promptLayout` 影响两件事，但两件事的检查时点不同：

**构造期**：它必须是两个合法字符串之一，否则 `throw`。这是上面第三步那道闸。

**翻译期**：布局决定 prompt 的段数与角色，而 legacy 布局还要额外检查「调用方是不是自定义了 `createRequestPrompt`」。这段判断在 `translate` 里：

```js
if (typeChat.createRequestPrompt !== createRequestPrompt) {
    return error('A custom createRequestPrompt requires { promptLayout: "legacy" }. ...');
}
```

`!==` 比较的是**函数身份**，右边是闭包里那个默认实现。所以只要调用方给实例赋过一个新函数，这个比较就成立，schema-first 布局就直接返回一个 `Error` 而不是继续拼 prompt。这个设计解决的是一个很难靠文档约束的问题：0.2 时代应用普遍覆写 `createRequestPrompt` 来改提示词，0.3 把 schema 挪进 system 消息之后，那条自定义提示词不该再被塞进 user 消息。静默忽略会让应用以为提示词生效了；报错则逼它把内容搬到 `createSystemPrompt` 或 `promptPreamble`。

legacy 分支里还有一道更细的闸：多部分请求（带图片的数组）不允许走自定义 `createRequestPrompt`，因为那个函数的签名只收字符串。这时返回的 `Error` 明说「用 `getLegacyPromptParts` 或把图片放进 `promptPreamble`」。

<figure class="wiki-viz" data-viz="typechat-prompt-layout-guard" data-kind="flow-chart" data-title="构造时 promptLayout 非法值的拒绝分支：只有 schema-first 与 legacy 两个合法值，其他值直接抛错"></figure>

### 第六步：translate 读实例字段的三种时机

`translate` 是闭包里最长的函数，它读实例字段的方式很有讲究：

- `typeChat.attemptRepair` 在**循环之前**读一次，存进 `let attemptRepair`。之后循环里改的是这个局部变量。所以「一次翻译最多修一次」这条语义不依赖实例字段被改回 true，实例字段也不会被这次翻译污染。
- `typeChat.stripNulls` 在**每次解析成功之后**读。理论上循环第二轮可以读到不同的值，但修复轮之前不可能有代码去改它，所以实践上等价于只读一次。
- `typeChat.validateInstance` 与 `typeChat.createRepairPrompt` 都是**用时再读**，所以翻译进行中替换它们会影响下一轮。这既是灵活性也是坑：替换发生在 `await model.complete` 的间隙里，行为就不再是「这次翻译用同一套策略」。

三个字段合起来体现一条纪律：**能快照的快照，必须动态读的动态读，且选哪种要能说出理由**。`attemptRepair` 快照是因为它是「本次调用的一次性预算」；`stripNulls` 与钩子动态读是因为它们属于「实例策略」，随时可换。

### 第七步：闭包让「换一个方法」变成一次赋值

`translate` 里所有对策略的调用都写成 `typeChat.xxx()`，而不是直接调内部的函数声明。这个写法差异是整页最关键的一处：

```js
// 拼 system 消息时
prompt = [{ role: "system", content: typeChat.createSystemPrompt() }, ...];

// 追加修复消息时
prompt.push({ role: "user", content: typeChat.createRepairPrompt(failure.message) });
```

同样是内部函数，如果写成 `createSystemPrompt()`（不带 `typeChat.`），读到的永远是闭包里那个默认实现，覆写实例字段完全不生效。加了前缀之后，「读实例字段、再调用」成为唯一路径，`translator.createSystemPrompt = () => "..."` 才有意义。

这条纪律有一个代价需要说清：**它让钩子可以在 `translate` 执行中途被换掉**。`await model.complete` 期间，另一段代码把 `typeChat.createRepairPrompt` 换成新函数，这次翻译的修复轮就会用新文案。多数场景下这不是问题（钩子在构造后就不动了），但对「每次翻译用同一套策略」有强要求的应用，得自己在外面加锁或提前快照。

反过来的例子也在同一个函数里：`validator` 与 `model` 都是闭包捕获的构造参数，`translate` 里调的是 `validator.validate(...)` 与 `model.complete(...)`，用的是捕获值而非 `typeChat.validator.validate(...)`。所以给 `translator.validator` 或 `translator.model` 赋一个新对象**不会**影响任何后续翻译——它们仍然是构造时那两个。想换模型或校验器只能重新 `createJsonTranslator`。（如果想在不动闭包的前提下换行为，办法是改**那个对象自己的方法**：`model` 是引用，`model.complete = myComplete` 会生效，因为闭包和实例字段指向同一个对象。）两处相邻代码用两种写法，是这一页最容易看漏的不对称。

### 第八步：返回值统一从 finish 出去

`translate` 里有十几处 `return`，但只有两种形状：

```js
const responses: TypeChatResponseMetadata[] = [];
const finish = (result: Result<T>) => withResponseMetadata(result, responses);
```

一种是直接 `return response;`（模型本身失败且没有 `failureContext` 需要合并时），另一种是 `return finish(...)`。`finish` 的唯一作用是尝试把 `responses` 里累积的元数据挂到结果上；`withResponseMetadata` 内部还有一道判断——如果所有记录都不带 `usage`、`filtering`、`error`，它就**原样返回结果**，连 `metadata` 字段都不加。所以「简单调用不背一个空 metadata 对象」这条保证，落在这个函数里。

顺带一个容易看漏的细节：每轮开头是 `responses.push(...(response.metadata?.responses ?? [{}]))`。模型没给元数据时推一个**空对象占位**，保证 `responses` 长度与尝试次数一致。这样才能让 `withResponseMetadata` 里的 `reported === responses.length` 判断（完整/部分覆盖）有意义。

## 一次操作里数据怎么变

拿一个 schema-first、`attemptRepair` 保持默认 `true` 的翻译器走一遍快乐路径，再看失败时它怎么分叉。假设 `T = CalendarEvent`，校验器是 TypeScript 虚拟编译器那个。

| 步 | 动作 | 局部状态变化 | 实例字段有没有被改 |
|---|---|---|---|
| 0 | 构造完成 | 九个字段就位，闭包抓到 `model`/`validator` | 否 |
| 1 | 调用 `translate("明天下午三点开会")` | 进入闭包，`schemaValidator` 加宽类型 | 否 |
| 2 | 可选预检 `[typeChatSchemaValidation]?.()` | 校验器没实现该方法 → `preflight` 为 `undefined`，跳过 | 否 |
| 3 | 检查 request 形态 | 字符串 → 通过 | 否 |
| 4 | 归一 `promptPreamble` | 未传 → `preamble = []` | 否 |
| 5 | schema-first 分支，身份检查 `createRequestPrompt` | 与默认相同 → 通过 | 否 |
| 6 | 组装 prompt | 三段：`system`（含 schema 文本）、无 preamble、`user`（原始请求） | 否 |
| 7 | 快照 `attemptRepair` | `let attemptRepair = true`；`failureContext = undefined`；`responses = []` | 否 |
| 8 | `await model.complete(prompt)` | 一次 HTTP | 否 |
| 9 | 收元数据 | `responses.push(...(metadata?.responses ?? [{}]))` | 否 |
| 10 | 截花括号 | 找到第一个 `{` 与最后一个 `}` → `jsonText` | 否 |
| 11 | `JSON.parse(jsonText)` | `parsed = true`，`jsonObject` 是普通对象 | 否 |
| 12 | `if (typeChat.stripNulls)` | 出厂 `false` → 不进递归清理 | 否（只读） |
| 13 | `validator.validate(jsonObject)` | 返回 `Success<CalendarEvent>` | 否 |
| 14 | `typeChat.validateInstance(data)` | 默认 `success` → 再包一层 `Success` | 否（只读） |
| 15 | `return finish(validation)` | 结果上挂或不挂 `metadata` | 否 |

失败路径只在第 10 步之后分叉，且分叉点决定「修不修」：

| 失败点 | `failure` 的形状 | 还修吗 | 最终返回 |
|---|---|---|---|
| 模型自己返回 `success: false` | 无 `failureContext` 时直接返回模型那个 `Error` | 不修 | 模型的 `message`，可能带 `responseText` |
| 没有花括号 | `Response is not JSON:\n<原文>` | 首轮修 | 修复后仍失败则返回这条（`responseText` 是第二轮原文） |
| `JSON.parse` 抛 `SyntaxError` | `SyntaxError.message` | 首轮修 | 同上 |
| schema 不匹配或业务钩子拒绝 | 校验器的 `message`，`data` 取 rejected 值 | 首轮修 | 若 `attemptRepair` 为 false 则加 `JSON validation failed:` 前缀与被拒 `jsonText` |

要修的时候，`translate` 做三件事然后回到第 8 步：

1. `failureContext` 合并成 `{ data?, responseText }`（`data` 只在失败里有时才带上）；
2. `prompt.push({ role: "assistant", content: responseText })`——把模型的原始回复原样放回去，注意是**原文**，不是截出来的 `jsonText`；
3. `prompt.push({ role: "user", content: typeChat.createRepairPrompt(failure.message) })`——默认修复提示形如 `The JSON object is invalid for the following reason:` 加三引号包住的诊断，再一句 `The following is a revised JSON object:`；
4. `attemptRepair = false`，循环继续。

第二轮如果再失败，`attemptRepair` 已经是 `false`，代码走 `return finish(failure)`，不再追加任何消息。所以**整个 `translate` 里模型最多被调用两次**，`prompt` 最多四段（system、user、assistant、user）。

一个容易误解的细节：第二轮复用的是**同一个 `prompt` 数组**，不是新建一个。这意味着模型看到的是完整对话——首轮的请求、它自己的错误回复、以及纠正指令。这也是为什么修复轮的成功率通常不低：模型不需要重新理解任务，只需要改一个字段。

## 关键取舍

### 取舍一：闭包 + 对象字面量，而不是 class

放弃的是继承与 `super` 调用。没有子类能在 `super.translate()` 前后插逻辑，也没有「只覆写一个 protected 方法」的细粒度扩展点。要为 `translate` 加日志、加埋点、加超时包装，只能在外面套一层函数，或者替换 `model.complete`。

换来的有三样：没有 `this` 绑定问题（把 `translator.translate` 解构出来单独传给别人调用，仍然正常工作）；实例是普通对象，可以被 `Object.keys`、被浅拷贝、被测试替身整体替换；覆写钩子不需要知道「原来的实现是什么」——`createProgramTranslator` 直接赋一个新函数就行，不用 `super`。对一个「装配三个东西」的工厂来说，这三样比继承实用得多。

### 取舍二：T 只从校验器推导，不要求模型也带类型

放弃的是编译期的一致性保证：模型与校验器说的可能不是同一件事，而 TypeScript 不会报错。如果要强一致，就得让 `TypeChatLanguageModel` 也带一个类型参数，或者要求工厂再做一次「schema 与模型提示词比对」——后者在原理上做不到（模型的提示词是一段自然语言）。

换来的是**模型可以完全与类型无关**。同一个 `model` 实例可以被十个不同 `T` 的翻译器共用，这正是 TypeChat 允许「一个应用里多个 schema 各自成翻译器」的前提。代价被显式接受：schema 与模型提示词的对齐责任落在调用方与 `createSystemPrompt` 上。

### 取舍三：`promptLayout` 用运行时字符串加运行时抛错，而不是两个工厂函数
放弃的是「类型系统层面不可能传错」。如果拆成 `createJsonTranslator` 与 `createLegacyJsonTranslator` 两个函数，拼错布局名在类型检查阶段就是错误，连运行时检查都不需要。

换来的是 0.3 迁移可以**按应用灰度**：同一个调用点，改一个配置值就从新布局切回旧布局，不用改导入的函数名、不用同时维护两条调用路径。这与「多一个字段、多一次字符串比较、多一个错误消息」的代价相比是划算的。而且白名单检查让错误消息能带上非法值本身，比类型报错更容易定位到配置文件的哪一行。

## 边界与常见误解

**误解一：以为 `createJsonTranslator` 会发一次请求或校验一次 schema。** 它一个网络请求都不发、`getSchemaText()` 都不调用。整个函数体只有四件事：检查 `promptLayout`、装九个字段、`return`、以及五个提升到顶部的函数声明。第一次调用模型发生在 `translate` 里，第一次碰 schema 也发生在 `translate` 里。

**误解二：以为 `attemptRepair` 是「每次失败都修」。** 一次 `translate` 最多修一次：循环入口把实例值快照成局部变量，追加修复消息后把**局部变量**置 false；第二轮失败就走 `return finish(failure)`。实例上的 `attemptRepair` 从头到尾没被改过，仍然是 `true`。

**误解三：以为改实例上的 `attemptRepair` 能影响正在进行的 `translate`。** 不能。快照发生在循环之前，`await model.complete` 期间你把 `translator.attemptRepair` 改成 `false`，这次调用仍然会修一轮。要让它生效得在下一次 `translate` 之前改。

**误解四：以为实例上的 `stripNulls` 是个函数，可以 `translator.stripNulls(obj)`。** 实例上它是布尔开关；`obj.stripNulls(obj)` 会抛「not a function」。同名的递归清理函数是模块级的私有函数，没有挂在实例上，也没被导出。

**误解五：以为 `{ promptLayout: undefined }` 会抛错。** 不会。解构默认值 `promptLayout = "schema-first"` 对 `undefined` 生效，所以显式传 `undefined` 与不传等价。会抛错的是任何**非 undefined 又不是两个合法值**的东西：`"schemaFirst"`、`""`、`null`、`0`。

**误解六：以为 schema-first 布局下自定义 `createRequestPrompt` 会被静默忽略。** `translate` 用函数身份比较（`typeChat.createRequestPrompt !== createRequestPrompt`）发现了就返回 `error(...)`，一句请求都不发。这个错误文案还指明了迁移动作：把应用指令搬进 `createSystemPrompt()`，把上下文走 `promptPreamble`。

**误解七：以为 `T` 由模型决定，或者以为给 `translator.model` 赋个新对象就能换模型。** `model` 的类型里没有 `T`，`T` 只来自第二个实参；而且 `translate` 里用的是闭包捕获的 `model`，不是实例字段，重新赋值不会生效（改那个对象自己的 `complete` 才会）。

**误解八：以为 `validator.validate` 收到的是模型原文。** 收到的是 `JSON.parse` 之后的普通对象。文本层的问题（没有花括号、语法错）在翻译器里就已经分流出去了，校验器永远面对「一个合法的 JS 值」。

**误解九：以为 `translate` 失败时会 reject。** 五种失败（模型返回失败、无花括号、JSON 语法错、schema 不匹配、业务钩子拒绝）都被 `resolve` 成 `Error` 形状的 `Result`；`request` 形态非法也只是 `return error(...)`。唯一的同步 `throw` 在构造期（`promptLayout` 非法）。**但有一个例外要说清**：`await model.complete(prompt)` 是直连调用，如果你自己实现的模型对象让 `complete` reject，那个拒绝会原样穿透 `translate`。库自带的 fetch 模型不 reject（它把网络错误包成 `Error`），所以「不 reject」这条保证的边界是「模型实现守约」。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `typescript/src/typechat.ts` | `createJsonTranslator` | 全页主角：三参数解构、布局白名单检查、九字段装配 |
| `typescript/src/typechat.ts` | `TypeChatJsonTranslator` | 实例接口：两个构造参数、四个开关/钩子、五个方法 |
| `typescript/src/typechat.ts` | `TypeChatJsonValidator` | 校验器的三条契约，`validate` 收对象不收文本 |
| `typescript/src/typechat.ts` | `TypeChatTranslatorOptions` | 只有一个字段 `promptLayout`，默认 `"schema-first"` |
| `typescript/src/typechat.ts` | `translate` | 预检、拼 prompt、截花括号、一次修复循环、元数据收口 |
| `typescript/src/typechat.ts` | `stripNulls` | 模块级递归清理函数（与实例上的布尔开关同名两物） |
| `typescript/src/modelTypes.ts` | `TypeChatLanguageModel` | 模型的最小面：一个 `complete` 加四个可选调参字段 |
| `typescript/src/modelTypes.ts` | `PromptSection` | system/user/assistant 三段角色，prompt 的数组元素类型 |
| `typescript/src/modelTypes.ts` | `PromptContent` | 字符串或文本/图片部分数组，多模态入口 |
| `typescript/src/result.ts` | `Result` | `Success<T>` 与 `Error` 的联合，`translate` 的唯一返回形状 |
| `typescript/src/result.ts` | `Success` | 成功分支，`data` 是已校验对象 |
| `typescript/src/result.ts` | `withResponseMetadata` | `finish` 的实现：没有元数据就原样返回 |
| `typescript/src/schemaValidation.ts` | `typeChatSchemaValidation` | 唯一符号键，预检方法的可选契约 |
| `typescript/src/model.ts` | `createLanguageModel` | 按环境变量挑 OpenAI/Azure，产出一个 `TypeChatLanguageModel` |
| `typescript/src/model.ts` | `createOpenAILanguageModel` | 显式传 key/endpoint 的模型工厂，同样是翻译器的合法输入 |

## 参考

- [microsoft/TypeChat](https://github.com/microsoft/TypeChat)：本文所有符号的出处，`typescript/src/typechat.ts` 里的工厂、`modelTypes.ts` 的两条接口与 `result.ts` 的 `Result` 覆盖了整条装配链。
- [TypeChat TypeScript README](https://github.com/microsoft/TypeChat/blob/main/typescript/README.md)：`createJsonTranslator` 的官方用法与 0.3 的 `promptLayout` 迁移说明，是本文「两道闸」那一段的文档依据。
- [TypeScript Handbook: Generics](https://www.typescriptlang.org/docs/handbook/2/generics.html)：`T extends object` 的约束与类型推导规则，解释了为什么 `T` 只能从校验器实参反推。
- [MDN: Closures](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Closures)：函数声明如何捕获 `model`、`validator`、`typeChat` 三个名字，是「闭包而不是类」那一段的语言层依据。

## 与主核 / AI 的关系

主核里也有「按运行期配置装配一批组件」的入口（存储层按 profile 选择 pager、索引层按配置选择索引实现），但那些装配通常在构造期就把配置**读完了**，运行期不再回看。对照这一页，五条工程启示：

1. **工厂的产出应该是「能工作的对象」，不是「配置的拷贝」。** `createJsonTranslator` 返回的对象上 `model` 与 `validator` 是可用的活引用，`translate` 随时能跑；它没有先做一次自检、没有 lazy init 状态机。凡是「构造完还要调一次 `init()` 才能用」的设计，都多了一个可以被遗忘的状态。
2. **默认值写在装配处，不写在分支里。** 三个默认值全在对象字面量上，读十行就知道出厂姿态。把默认值藏在 `if (options?.x !== false)` 里的写法，让「默认是什么」变成需要推理的结论而不是可读的事实。
3. **类型参数的来源要唯一。** `T` 只从校验器来，于是「换模型不改类型」成立。若一个工厂从两个参数同时推导同一个类型参数，两处不一致时编译器只会挑一个，错配就被掩盖了。
4. **身份比较是一种合法的能力探测。** 用 `!==` 比较函数引用，判断「调用方有没有覆写这个钩子」，比维护一个 `isCustomized` 布尔位更可靠——布尔位会与真实状态脱节，函数身份不会。给 agent 写这类钩子时，优先让状态**可从对象本身推出**。
5. **失败要收敛成一种形状，而不是每种失败一个异常类型。** 五种失败都变成 `Result` 的 `Error` 分支，调用点只有一个 `if (result.success)`。这样「首轮失败、修复轮成功」与「首轮成功」在调用方看来只差一次 `await` 的时长，不需要两套处理逻辑。
