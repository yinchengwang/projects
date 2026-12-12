---
project: typechat
feature: schema-first
title: schema-first prompt 与 system/user 分层
page_type: feature
schema_version: 2
refs:
  - path: typescript/src/typechat.ts
    symbols: [createSystemPrompt, createRequestPrompt, getLegacyPromptParts, legacyPromptParts, translate]
  - path: typescript/src/modelTypes.ts
    symbols: [PromptSection, PromptContent, TypeChatLanguageModel]
  - path: typescript/src/model.ts
    symbols: [normalizeMessages, responsesMessages, complete]
  - path: typescript/src/ts/program.ts
    symbols: [createProgramTranslator, describeProgram, createRepairPrompt]
  - path: typescript/src/result.ts
    symbols: [success, error, withResponseMetadata]
  - path: python/src/typechat/_internal/translator.py
    symbols: [_create_system_prompt, _create_request_prompt, _get_legacy_prompt_parts]
---

# schema-first prompt 与 system/user 分层

## 先讲个场景

你已经把 `createJsonTranslator` 调通了，日历事件能从一句话里翻出来。然后产品经理说：用户可能先问「我明天有什么安排」，再说「那后天呢」——第二句里的「那」指的是上一轮。于是你在 `translate` 的第二个参数里塞进上一轮的两条消息，跑一遍，失败。你以为是模型不行，把 `attemptRepair` 打开，还是一样。最后你把拼出来的 prompt 打印出来，发现模型收到的第一条消息里既有 schema，又有上一轮的对话，还有这一轮的请求，三者挤在一段文字里，中间只靠几个三引号分隔。

这就是 0.2 时代的提示词形态：**一条 user 消息装下所有东西**。schema、应用指令、历史、当前请求，全靠自然语言边界词（`The following is a user request:`）划开。模型分不清哪段是「规则」、哪段是「上次说的话」、哪段是「这次要翻译的句子」，于是它经常去翻译历史，或者把上一轮的答案当成这一轮的输入。

0.3 的做法是把这团文字拆成**有角色的消息**：schema 与输出规则只放 system，历史由调用方按原角色、原顺序放进中间，当前请求原样作为最后一条 user。这不是「换个更好的提示词」——提示词没变，变的是**消息边界**：模型服务端对 system 与 user 的处理方式本来就不同（system 是行为约束，user 是本次输入），把约束混进 user 等于自愿放弃这层区分。

这一页讲的就是这条分界线：谁有权往 system 里写、谁只能走 preamble、当前请求为什么必须单独一段，以及当你把旧代码的 `createRequestPrompt` 钩子原封不动带过来时，库为什么宁可报错也不肯静默降级。

## 一句话职责

schema-first 布局是 `createJsonTranslator` 的默认 prompt 形态：它把 `createSystemPrompt()` 的返回值（应用指令 + 围栏包住的 schema 文本 + 输出规则）作为唯一一条 system，把调用方传的 `promptPreamble` 按原角色原顺序铺在中间，把 `request` 原样作为最后一条 user，拼成一个 `PromptSection[]` 交给 `model.complete`；与 legacy 布局的差别不是文案，而是**schema 归 system、请求归 user、两者不再共用一段文字**，并且一旦发现调用方还留着会往 user 里塞指令的 `createRequestPrompt` 覆写，就在发请求之前返回错误。

## 机制是什么

### 它解决什么

三个具体问题，每个都对应 `translate` 里的一段代码：

1. **把「长期有效的约束」与「本次的输入」分开**。schema 在一次会话里不变，当前请求每次不同。混在一条消息里，模型只能靠措辞猜哪部分是规则；分成 system 与 user 之后，服务端与模型都能按角色区别对待。`createSystemPrompt()` 的注释把这条写成了硬约束：只放应用自己的指令、schema 与输出规则，**不放用户请求、模型输出、历史**。
2. **让历史有地方放，且不被误当成当前请求**。`promptPreamble` 的第二形态是 `PromptSection[]`——调用方按自己的需要放 user/assistant/system 段，翻译器只做「铺在 system 之后、当前请求之前」这一件事，不改角色、不改顺序、不改内容。于是「上一轮说了什么」与「这一轮要翻译什么」在消息层级上就是两件事，不靠自然语言边界词区分。
3. **让迁移可检测，而不是可祈祷**。0.2 的应用普遍覆写 `createRequestPrompt(request)`，在请求前后拼上自家指令。0.3 之后这段指令应该搬进 `createSystemPrompt()`。库没法自动搬，但它能**发现**：schema-first 下只要 `typeChat.createRequestPrompt` 与闭包里那个默认实现不是同一个函数身份，就返回 `error(...)`，一次 `complete` 都不发。宁可报错，也不让应用以为提示词生效了。

### 它不解决什么

四条边界，都是读代码时最容易高估它的地方：

- **不做多轮会话管理**。翻译器不保存任何历史：你不传 `promptPreamble`，它就只有 system + user 两段。它也不会把上一轮的 `translate` 结果记下来供下次使用——那是调用方的事。
- **不保证模型尊重角色**。它只负责把 `PromptSection[]` 交出去。有的模型（或网关）会把多段消息压平成一段，`prompt-layout.test.ts` 里就有一条用例专门验证：模型返回「只支持单条 user 消息」时，翻译器**不会**退化成压平版本再试一次，而是把那个错误原样返回。
- **不做 schema 与 system 文案的一致性检查**。`createSystemPrompt` 里那句任务描述是模板固定的，你覆写成「翻译成 SQL」而 schema 描述的是日历事件，库不会拦。
- **不缓存 schema 文本**。每轮 `translate` 都会重新调 `getTypeName()` 与 `getSchemaText()`；缓存（如果有）在校验器实现里。

### 上下游是谁

- **上游**：`validator.getTypeName()` 与 `validator.getSchemaText()` 提供 system 消息里的两个变量；调用方提供 `request` 与可选的 `promptPreamble`；`promptLayout` 决定走哪条分支。
- **下游**：`model.complete(prompt)` 收 `PromptSection[]`。默认实现（`model.ts` 里的 `createFetchLanguageModel`）会先过 `normalizeMessages`，再按 Chat Completions 的 `messages` 或 Responses API 的 `input` 发出；`createOpenAILanguageModelFromClient` 走同一个归一函数，所以两种接入方式对分层的处理完全一致。
- **邻居**：`createProgramTranslator` 在构造完普通翻译器之后覆写 `createSystemPrompt`（前面拼 `describeProgram()`）与 `createRepairPrompt`（改成 JSON 程序口径），legacy 模式下再补一个 `getLegacyPromptParts`。它改的全是文案层，不碰分层本身。

<figure class="wiki-viz" data-viz="typechat-schema-first-layers" data-kind="layer-graph" data-title="schema-first 的三层消息：system 独占 schema 与输出规则，preamble 保留调用方角色，user 原样承载当前请求"></figure>

## 数据结构长什么样

### 三段消息的形状

`prompt` 的类型是 `PromptSection[]`，每一段只有两个字段：

| 字段 | 类型 | 谁写 | 写什么 |
|---|---|---|---|
| `role` | `"system" \| "user" \| "assistant"` | 翻译器或调用方 | 决定模型把这段当约束、输入还是自己的历史输出 |
| `content` | `PromptContent` | 同上 | 字符串，或文本/图片部分的有序数组 |

`PromptContent` 是联合类型：`string | MultimodalPromptContent[]`，而 `MultimodalPromptContent` 又是 `string | TextPromptContent | ImagePromptContent`——**数组元素允许是裸字符串**，模型层的归一函数会把裸字符串补成 `{ type: "text", text }`。`ImagePromptContent` 里嵌一个 `ImageUrl`：`url` 可以是托管地址也可以是 base64，`detail` 可选 `auto`/`low`/`high`。

这个"数组里还能放字符串"的宽松形状是刻意的：调用方从旧代码搬过来的 `content: ["PAST_USER", {type: "text", text: "CAPTION"}]` 不用改写就能用。

### 布局决定数组的合法形状

两种布局下 `prompt` 的初始形状完全不同，这是整页的结构性事实：

| 布局 | 初始 `prompt` | 段数 | schema 在哪 |
|---|---|---|---|
| `schema-first`（默认） | `[{role:"system", content: createSystemPrompt()}, ...preamble, {role:"user", content: request}]` | 2 + preamble 段数 | 第一条 system 的 `content` 字符串里 |
| `legacy` | `[...preamble, {role:"user", content: createRequestPrompt(request)}]` | 1 + preamble 段数 | 最后一条 user 的 `content` 里 |

注意 legacy 分支**根本没有 system 段**。它的 schema 藏在 user 的前缀里，和请求共享一条消息。这就是「0.2 形态」的字面含义：不是「system 里的文案不同」，而是「没有 system 这层」。

修复轮不改形状，只在尾部追加两段：`{role:"assistant", content: responseText}` 与 `{role:"user", content: createRepairPrompt(...)}`。所以一条 schema-first 的 prompt 最多 4 段（system、user、assistant、user）——preamble 为空时；有 preamble 就再加。

### 三个钩子的签名

| 方法 | 签名 | 关键约束 |
|---|---|---|
| `createSystemPrompt` | `() => string` | **无参**。拿不到 request、也拿不到 preamble——想按请求定制 system，只能在外面先算好再赋一个新函数 |
| `createRequestPrompt` | `(request: string) => PromptContent` | 只收字符串；返回值原样当 user 的 content，不会被当成 system |
| `getLegacyPromptParts` | `() => readonly [prefix: string, suffix: string]` | 可选；返回的两段文本会夹在请求前后，同一段 content 内拼成 `[text(prefix), ...request 各部分, text(suffix)]` |

`createSystemPrompt` 的「无参」不是风格选择。`prompt-layout.test.ts` 里有一条用例直接断言 `args` 为 `[]`——因为一旦允许传 `request`，覆写者就会自然地把请求拼进 system，0.3 的分层立刻失效。签名本身就是一道防线。

### 段对象是共享引用，不是深拷贝

`translate` 建 `prompt` 用的都是数组展开，没有 `structuredClone`。这意味着三处共享：

- **preamble 的段对象**直接进新数组。翻译器之后 push 的是新对象，所以不会污染调用方那个数组的长度，但段对象本身（以及它的 `content` 数组）仍是同一份。
- **schema-first 的 request** 作为 user 的 `content` 原样引用。多部分请求时，`prompt` 里那个 content 就是调用方传进来的那个数组。
- **legacy 多部分**是唯一的例外：它新建了一个 content 数组，把原始 parts 展开到中间。这个不对称让 legacy 的多部分请求天然与调用方解耦，schema-first 则没有。

测试里对这条语义有两条正向断言：`history` 在 `translate` 之后仍与克隆副本逐项相等（说明翻译器没改它），`parts` 同理。要防的是「翻译器偷偷给调用方的数组 push 了修复消息」——它 push 的是 `prompt`，而 `prompt` 是新数组。

### 段的顺序由构造处决定，之后只追加

`prompt` 的段序列有两个不变式，读代码时值得记牢：

1. **首段是 system 或 user，永远是同一段**。schema-first 下是 system；legacy 下是 preamble 的第一段（若 preamble 为空就是那条合并 user）。修复轮不会往前面插东西。
2. **末段永远是 user**。首轮是请求本身，修复轮是诊断。模型看到的最后一句总是「这次要我做什么」——这是修复轮能起作用的前提。

两个不变式都是靠「只 push 尾部」维持的。没有 `unshift`、没有 `splice`、没有按 role 重排。这就是为什么 `prompt-layout.test.ts` 里那条修复断言可以写成 `repair.slice(0, -2)` 与 `initial` 逐项相等：前缀一动不动。

<figure class="wiki-viz" data-viz="typechat-schema-first-vs-legacy" data-kind="state-diff" data-title="同一请求在 schema-first 与 legacy 下的消息序列：schema 从共用一条 user 变成独占 system"></figure>

## 怎么实现的

### 第一步：preamble 先归一，再谈布局

`translate` 的前四件事有严格顺序：schema 预检、request 形态检查、preamble 归一、布局分支。

```js
const preamble: PromptSection[] =
    typeof promptPreamble === "string" ? [{ role: "user", content: promptPreamble }] : promptPreamble ?? [];
```

一行的三元同时处理三种输入：字符串包成一条 user；数组原样用；`undefined` 变成空数组。注意它对字符串的处理是**包成 user**，不是 system——调用方传一段「用户是张伟，偏好下午」的上下文，它进的是 user 角色，不是约束层。这个选择很关键：上下文属于「本次会话的信息」，不是「长期行为约束」，混进 system 会污染所有后续请求。

归一是无条件的，发生在看 `promptLayout` 之前。也就是说 legacy 分支拿到的 preamble 与 schema-first 完全一样，两者的差别只在后面怎么用。preamble 的**数组本身**被展开进新的 `prompt`，调用方传进来的那个数组不会被 push 任何东西；但段对象是共享引用，翻译器既不复制也不改写它们。

### 第二步：schema-first 分支，一条数组字面量定下全部顺序

```js
prompt = [{ role: "system", content: typeChat.createSystemPrompt() }, ...preamble, { role: "user", content: request }];
```

这一行是整页的中心。三个要点：

- **system 永远在最前，且只有一条**。数组字面量里它是第一个元素，`preamble` 展开在它之后，所以即使 preamble 里含 `role: "system"` 的段，默认那条 system 仍然排在更前面。
- **`createSystemPrompt()` 在这里被调用，每轮 `translate` 一次**。不在构造期调，也不缓存。改校验器的 schema 文本（比如 Zod 侧的类型定义变了）不需要重建翻译器，下一次 `translate` 就能看到新文本。
- **`request` 原样进 user**。没有 `prefix + request + suffix`，没有三引号包裹，没有 trim。测试里用的请求串带前后空格、带 `"""`、带 `\r\n`，断言模型收到的就是那个原串——分层靠 role，不靠文本边界词。

这一行也解释了「schema 只出现一次」：`getSchemaText()` 只在 `createSystemPrompt()` 内部被调，`translate` 不另外拼一份。

### 第三步：createSystemPrompt 的三段拼接

默认实现是三段字符串相加，缺一不可：

```js
return `Translate user requests into JSON objects of type "${validator.getTypeName()}" using the following TypeScript definitions:\n` +
    `\`\`\`\n${validator.getSchemaText()}\n\`\`\`\n` +
    `Return only the JSON object with 2 spaces of indentation and no properties with the value undefined.`;
```

- 第一段给出**目标类型名**，来自 `getTypeName()`。类型名是给模型看的锚点，也是校验器回报错误时用的名字。
- 第二段用三个反引号把 schema 文本围起来，前后各补一个换行。围栏的作用是让模型知道「这是代码，不是要我执行的自然语言」，也让人读 prompt 时一眼看到边界。
- 第三段是**输出规则**：只返回 JSON 对象、2 空格缩进、不出现 `undefined` 值的属性。三件事分别对应后面的解析链——只返回 JSON 让花括号截取更稳；2 空格缩进不影响解析但便于人读日志；禁止 `undefined`（JSON 里本来就没有 `undefined`，模型却常写成 `"field": undefined` 这种非法 JSON）直接降低 `JSON.parse` 失败率。

三段之间没有任何「以下是用户请求」之类的过渡句。因为过渡句的活由消息边界干了。

### 第四步：两个 getter 的调用时机

`getTypeName()` 与 `getSchemaText()` 都在 `createSystemPrompt` 内部被调，而 `createSystemPrompt` 在 `translate` 里被调。这条链决定了三件事：

1. **构造期不碰 schema**。`createJsonTranslator` 只存 validator 引用，所以「schema 写错了」在构造时不会暴露。
2. **每次 `translate` 调一次**。同一个翻译器连续翻译两条请求，`getSchemaText()` 被调两次。
3. **覆写 `createSystemPrompt` 就等于同时接管了这两个 getter 的调用**。`createProgramTranslator` 正是这么做的：它的新 system 构建函数里既拼 `describeProgram()`（Program/FunctionCall/ResultReference 的形状说明），又自己再拼一次 `validator.getSchemaText()`，完全不经过默认实现。

还有一个细节：`legacyPromptParts()` 也会调 `getTypeName()` 与 `getSchemaText()`，但这些调用全部发生在**拼 prompt 的那一刻**，不在构造期。所以两条路在「schema 文本不缓存」这件事上完全一致：每次 `translate` 生成一次，两条请求就是两次。

### 第五步：legacy 分支没有 system 段

```js
prompt = [...preamble, { role: "user", content }];
```

与 schema-first 那一行对比，少了 system 元素、少了 `createSystemPrompt()` 的调用，多了个 `content` 变量。`content` 由两条路产生：字符串请求走 `typeChat.createRequestPrompt(request)`，多部分请求走「前后缀 + 原始 parts」拼数组。

默认 `createRequestPrompt` 的实现只有一行 `const [prefix, suffix] = legacyPromptParts(); return prefix + request + suffix;`。而 `legacyPromptParts()` 先看实例上有没有 `getLegacyPromptParts`，有就抢先调用，没有才用内置模板。这个「先看实例、再看默认」的写法与 `createSystemPrompt` 不同——后者在 `translate` 里是 `typeChat.createSystemPrompt()`，直接读实例字段，没有第二层兜底。两种写法都能被覆写，但 `getLegacyPromptParts` 多了一层「实例字段优先」的探测，因为它是可选方法，出厂时压根没有赋值。

内置的 legacy 模板有个容易看漏的差异：schema 与收尾围栏之间**没有换行**（`${schema}\`\`\``），而 schema-first 的模板有（`${schema}\n\`\`\``）。两段文案不是同一份拷贝改出来的，迁移比对 prompt 时别以为只有段落结构变了。

### 第六步：content 在两种布局下的复制语义不同

字符串请求下，两条分支都调一个钩子拿 content，差别不大。**多部分请求**下差异明显：

- schema-first：`content: request`，直接把调用方传进来的那个数组塞进 user 段。**同一个数组对象引用**，不复制。
- legacy：`content = [{ type: "text", text: prefix }, ...request, { type: "text", text: suffix }]`，**新建**数组，原始 parts 被展开到中间，前后各加一个文本部分。

这个不对称有两个后果。第一，legacy 多部分请求的图片位置被前缀文本挤到后面，但顺序与数量不变，测试断言 `current.content.slice(1, -1)` 与原始 parts 逐项相等。第二，schema-first 下如果你在 `await model.complete` 期间改了那个数组，模型可能读到改后的内容——共享引用是省一次拷贝换来的，代价是调用方要守约。

### 第七步：两处身份比较，三种输入组合

`createRequestPrompt` 默认实现的函数名在同一作用域里可直接引用，于是「有没有被覆写」可以精确地判成一次身份比较：

```js
if (typeChat.createRequestPrompt !== createRequestPrompt) { ... }
```

这行在 schema-first 分支里出现一次、legacy 多部分分支里出现一次，加上「legacy 字符串分支根本不比较」这条，五行覆盖全部组合：

| 布局 | 请求形态 | `createRequestPrompt` 被覆写？ | 结果 |
|---|---|---|---|
| schema-first | 字符串或多部分 | 否 | 正常拼三段 prompt |
| schema-first | 字符串或多部分 | 是 | `error(...)`，指示搬到 `createSystemPrompt` 或改用 `promptPreamble`，**不发请求** |
| legacy | 字符串 | 是 | **用覆写版本**，不报错（这是 0.2 的合法用法） |
| legacy | 多部分 | 是 | `error(...)`，指示改用 `getLegacyPromptParts`，**不发请求** |
| legacy | 字符串或多部分 | 否 | 正常拼单段 user（多部分走前后缀夹住 parts） |

第三行是关键：**同样的覆写，在 legacy 字符串分支下被尊重，在 schema-first 下被拒绝**。这不是双重标准，而是「覆写的内容归属哪一层」的问题——那个钩子的返回值是 user 消息，schema-first 认为 user 只能装请求本身，于是它合法存在的理由消失了。legacy 恰好相反：它本来就只有 user 段，覆写正落在该落的地方。

还要注意第三行是唯一**不做身份比较**的分支：`content = typeChat.createRequestPrompt(request)` 直接取返回值，连比较都不需要。身份比较只出现在「legacy 多部分」与「schema-first 任意形态」两处——前者是因为钩子收不了数组，后者是因为钩子的产物不该存在。两处比较的动机完全不同，代码却长得一模一样，这是读这段最容易混淆的地方。

<figure class="wiki-viz" data-viz="typechat-schema-first-guard" data-kind="flow-chart" data-title="布局与请求形态决定 createRequestPrompt 覆写的五种去向：schema-first 一律拒绝，legacy 只在字符串请求时直接采用"></figure>

### 第八步：为什么身份比较比布尔位可靠

如果用 `translator.isCreateRequestPromptCustomized = true` 标记，覆写者要记得两件事：赋新函数、置标记。忘一次就是静默失效。

身份比较把状态**从对象本身推出来**：`typeChat.createRequestPrompt` 是普通可写字段，读它拿到什么函数就是什么函数，不需要第二个地方记录「改过没有」。它也不会被序列化、被浅拷贝、被 `Object.assign` 弄丢——而这些正是布尔位容易失真的地方。

代价是它只认「赋一个不同函数」这一种覆写方式。有人在原函数上包一层再赋回去？身份变了，会被判成覆写。有人写 `translator.createRequestPrompt = translator.createRequestPrompt`？身份没变，被判成未覆写——但这也确实没改行为，判对了。

### 第九步：prompt 交出去之后，模型层还有一次归一

`translate` 只负责拼数组。数组进 `model.complete` 之后，默认实现会先过 `normalizeMessages`：

```js
const sections = typeof prompt === "string" ? [{ role: "user", content: prompt }] : prompt;
```

第一行就是一条分层的降级规则：**传字符串等于只有一条 user 消息**。所以任何绕过 `translate`、直接拿字符串调 `complete` 的代码，都会丢掉 system 那层——schema 也就没了。

`normalizeMessages` 逐段校验：role 必须是三种之一；`content` 是字符串就原样收；是数组就逐个元素归一，裸字符串补成 `{type:"text",text}`，`{type:"text"}` 校验 `text` 是字符串，`{type:"image_url"}` 校验 `url` 与 `detail`。任一不合法返回 `error(...)`，不发请求。

### 第十步：图片只允许出现在 user 段

归一的最后一段有明确分叉：

```js
if (role === "user") { messages.push({ role, content: parts }); }
else { /* 逐 part 检查，非 text 直接 error */ }
```

非 user 段（system、assistant）里出现图片部分，返回「Image prompt parts are supported only in user messages.」。这条限制是协议层的（Chat Completions 的 system 消息只收文本），所以放在模型层而不是翻译器里——翻译器不管你的 preamble 里放了什么，它照铺。结果是：把图片放进 `promptPreamble` 的 system 段，翻译器正常拼、模型层拒绝、`translate` 把这个拒绝当成模型失败原样返回。**错误在第二次分层时才出现**，这是调试时容易迷路的一条。

### 第十一步：Responses API 的映射保留了角色

`responsesMessages` 把同一份 `ClientMessage[]` 映射成 Responses API 的 `input` 数组，并把文本部分按角色改名：`role === "assistant"` 用 `output_text`，其余用 `input_text`；图片映射成 `input_image` 并补 `detail ?? "auto"`。

这意味着分层的**语义**在两个协议上一致，只是字段名不同。对写页面文档的人来说，值得记的是：`role` 这个概念从头到尾没变，变的只是它挂在 `messages[].role` 还是 `input[].role` 上。

### 第十二步：修复轮只追加，不重建

`while (true)` 里的两行 push 是分层设计的延续：

```js
prompt.push({ role: "assistant", content: responseText });
prompt.push({ role: "user", content: typeChat.createRepairPrompt(failure!.message) });
```

模型自己的错误回复进 assistant，诊断进 user。加上首轮的 system 与 user，第二轮模型看到的是完整的四段对话：约束、请求、我上次答的、为什么不对。它不需要重新理解任务，只需要改一个字段——这是「修复轮成功率通常不低」的机制解释。

反过来说，如果 0.2 那样把诊断拼进同一条 user，模型看到的仍然是「一段要求我重答的长文字」，没有「这是我刚才的输出」这层指代关系。分层在修复轮上的收益比首轮更明显。

### 第十三步：失败判定与分层无关

分层只决定 prompt 长什么样；**成功判定全在循环里**，且与布局无关：

1. `model.complete(prompt)` 返回 `success: false` 且有 `failureContext` 时，合并后返回；没有就直接返回模型那个错误。
2. 成功则取 `data` 作 `responseText`，找第一个 `{` 与最后一个 `}`，截出 `jsonText`。
3. `JSON.parse` 成功后才 `stripNulls`（若开）、再 `validator.validate(jsonObject)`。
4. schema 通过才调 `validateInstance`；两段都 `success` 才 `finish(validation)`。

四种情况会在**一次模型调用都没发生**时直接返回 `error(...)`：schema 预检失败、request 既不是字符串也不是数组、schema-first 下 `createRequestPrompt` 被覆写、legacy 多部分下 `createRequestPrompt` 被覆写。四条错误都发生在拼 prompt 之前或之中，所以「布局配置错了不烧钱」这条保证成立。

### 第十四步：四道前置闸的顺序是成本顺序

把 `translate` 开头的几件事按顺序列出来，会看到一条明确的成本递增，而「直接 `return error`」的四道闸恰好都排在最贵的那一步之前：

1. schema 预检（`[typeChatSchemaValidation]?.()`）——纯本地，不读网络，不生成 prompt。坏 schema 在这里就返回。
2. request 形态检查——一次 `typeof` 与 `Array.isArray`，最便宜。
3. preamble 归一——一次三元，可能建一个单元素数组。这一步不是闸，只是把三种输入捏成一种。
4. 身份比较 + 分支——需要读实例字段，但仍然是纯本地。这里是第三、第四道闸所在。
5. `createSystemPrompt()` 求值——**会调 `getTypeName()` 与 `getSchemaText()`**，这两次调用可能不便宜（TS 校验器要渲染 schema 文本，Zod 校验器要遍历类型树）。

顺序恰好是从最便宜到最贵，而且最贵的第 5 步排在所有闸之后。这不是巧合而是收口的自然结果：所有「不打算发请求」的判断都写在拼 prompt 之前，于是拼 prompt 成了「确定要发请求」的同义词。读代码时可以把它当成一条分界线——`translate` 前半段是校验与决策，后半段才是组装与循环。

### 第十五步：错误文案本身就是迁移文档

两处身份闸返回的错误串不是泛泛的「参数非法」，而是带动作的指令：

- schema-first 那条：`A custom createRequestPrompt requires { promptLayout: "legacy" }. To migrate, move application instructions to createSystemPrompt() and pass context as promptPreamble.`
- legacy 多部分那条：`A custom createRequestPrompt accepts string requests. Use getLegacyPromptParts instead for multipart requests, or pass images in promptPreamble with a string request.`

两条都同时给出「为什么」与「怎么改」，并且点名了三个具体符号：`createSystemPrompt`、`promptPreamble`、`getLegacyPromptParts`。这在库设计里是一个值得抄的做法：升级期最贵的成本不是改代码，而是搞清「该改哪一处」。把迁移路径写进错误串，等于让报错替文档干活。

对照的是「静默降级 + 一条 console.warn」的做法。警告在 CI 里会被刷掉、在日志里会被忽略、在测试里没人断言；而一条 `success: false` 的 `Result` 会被调用方的 `if` 拦住，藏不住。

## 一次操作里数据怎么变

拿一个默认布局的翻译器走一遍，`T` 是日历事件，preamble 传一段历史。

| 步 | 动作 | `prompt` 变成什么 | 模型调用 |
|---|---|---|---|
| 0 | 调 `translate(request, history)` | 未创建 | 0 |
| 1 | 可选预检 `[typeChatSchemaValidation]?.()` | 未创建（失败则直接返回 error） | 0 |
| 2 | request 形态检查 | 未创建 | 0 |
| 3 | preamble 归一（数组原样） | 未创建 | 0 |
| 4 | 身份比较 `createRequestPrompt` | 未创建（被覆写则返回 error） | 0 |
| 5 | 求值 `createSystemPrompt()` | 字符串已生成，含类型名与 schema | 0 |
| 6 | 数组字面量 | `[system, ...history, user(request)]` | 0 |
| 7 | 快照 `attemptRepair` | 不变 | 0 |
| 8 | `model.complete(prompt)` | 不变 | 1 |
| 9 | 归一成 messages | 不变 | 0 |
| 10 | 截花括号 + `JSON.parse` | 不变 | 0 |
| 11 | `validator.validate` + `validateInstance` | 不变 | 0 |
| 12 | 成功 → `finish` | 不变 | 0 |

失败时第 12 步换成追加两段再回到第 8 步，表里唯一变化的是「模型调用」从 1 变成 2：

| 失败点 | 追加到 `prompt` 的两段 | 第二轮看到的段序列 |
|---|---|---|
| 没有花括号 | assistant = 模型原文；user = 修复提示 | system, ..., user, assistant, user |
| `JSON.parse` 抛错 | 同上 | 同上 |
| schema 或业务钩子拒绝 | 同上 | 同上 |
| 模型自己返回失败 | 不追加（有 `failureContext` 时也只合并结果） | 无第二轮 |

值得单独看的是第 5 步：`createSystemPrompt()` 的求值发生在身份比较**之后**。所以被拒绝的调用连 schema 文本都不会生成——这道闸不只是省一次 HTTP，连 `getSchemaText()` 都省了。

再看 legacy 走的同一张表，前六步的差别集中在一处：

| 步 | schema-first | legacy |
|---|---|---|
| 5 | `createSystemPrompt()` 生成 system 内容 | 不调用 |
| 6 | `[system, ...preamble, user(request)]` | `[...preamble, user(prefix+request+suffix)]` |
| 7 之后 | 完全相同 | 完全相同 |

也就是说，从第 7 步「快照 attemptRepair」到最后的收口，两种布局走的是同一份代码。迁移 layout 不会改变校验、修复与元数据行为——README 里那句「Validation, repair, and model retry settings are independent of layout」在源码上就是这个意思。

### 一个真实的多轮例子，逐段看

假设应用这样调：

```js
await translator.translate("那后天呢", [
  { role: "user", content: "我明天有什么安排" },
  { role: "assistant", content: '{"intent":"list","date":"2026-12-13"}' }
]);
```

第 6 步之后数组是四段：

| 序 | role | content 来源 | 长度量级 |
|---|---|---|---|
| 0 | system | `createSystemPrompt()` 的返回值 | 数百字（schema 决定） |
| 1 | user | 应用传的第一段历史，原样 | 7 字 |
| 2 | assistant | 应用传的第二段历史，原样 | 一行 JSON |
| 3 | user | 请求串「那后天呢」，原样 | 4 字 |

这里有个容易忽略的点：**assistant 段里那个 JSON 是应用自己构造的，不是模型真说过的话**。翻译器不校验历史消息的语义，它只保证角色与顺序。所以「伪造一段模型历史来给模型暗示」在 schema-first 下是合法操作，也是常见的 few-shot 手段——把示例答案放 assistant，把示例问题放 user。

如果这次失败需要修复，第 4、5 段会变成：assistant = 模型这轮的真实原文（不是那个伪造的示例），user = 诊断。于是模型看到「两个 assistant、三个 user、一个 system」——历史示例与首轮错误回复混在一起。这通常有益（示例还在），但如果你不希望示例干扰修复，可以在重试时换用新的 `promptPreamble`。

## 关键取舍

### 取舍一：用消息角色分层，而不是把边界词写得更清楚

放弃的是「一段文本走天下」的兼容性。有些自建网关只接受一条 user 消息，或者把多段消息压平成一段；对这种后端，schema-first 拼出来的 prompt 会被压平，system 的约束力随之下降，甚至直接报「不支持多消息」。`prompt-layout.test.ts` 里那条用例说明库的态度：不猜、不降级，把后端的错误原样返回，让应用自己选 `{ promptLayout: "legacy" }`。

换来的是与主流模型服务的语义对齐：system 是行为约束、user 是本次输入，这层区分在服务端就有实现，不靠提示词措辞去模拟。对一个「用类型约束输出」的库来说，把 schema 放进 system 是它唯一能表达「这是规则不是输入」的手段。

### 取舍二：拒绝未迁移的钩子，而不是静默忽略

放弃的是升级的平滑度。0.2 的应用升级到 0.3，如果只是换了版本号没改代码，第一次 `translate` 就会拿到一条错误，而不是「看起来能跑但提示词没生效」。这会让升级变成一次必须动手的迁移。

换来的是**故障可见**。静默忽略的后果极难诊断：应用的指令没进 prompt，模型的输出质量下降但格式仍然合法，测试全绿，只有线上效果变差。报错把这种「静默降级」变成一次性、带迁移指引的失败——错误文案直接告诉你搬到 `createSystemPrompt()` 还是用 `promptPreamble`。

### 取舍三：`createSystemPrompt` 无参，而不是收一个上下文对象

放弃的是「按请求生成 system」的便利。想根据当前请求调整 system（比如「这次只允许翻译成过去时」），你必须在外面算好再赋一个新函数，且那个函数要能拿到你需要的信息——它拿不到 `request`，因为签名里没有。

换来的是**结构上不可能把请求漏进 system**。这条约束不需要文档、不需要 code review，签名本身就是防线：覆写者写不出 `createSystemPrompt(request)`，也就不会把用户输入拼进约束层。代价被接受了：per-request 的规则该走 `promptPreamble`，那本来就是它该在的层。

## 边界与常见误解

**误解一：以为 legacy 布局只是「system 文案不同」。** legacy 分支根本不生成 system 段，`createSystemPrompt()` 一次都不会被调用。它的 schema 在 user 消息的前缀里，和请求同处一段字符串——「0.2 形态」指的是消息结构，不是措辞。

**误解二：以为 schema-first 下装 `getLegacyPromptParts` 也会生效。** 不会。`legacyPromptParts()` 只在 legacy 分支被调用，schema-first 分支压根不走那条路，而且它**不触发身份闸**（闸只比较 `createRequestPrompt`）。于是最坏的情况是：你装了前后缀，以为它在起作用，实际它被完全忽略且没有任何提示。这是本页唯一一个「静默无效」的钩子。

**误解三：以为 `createSystemPrompt` 能拿到当前请求。** 它无参。测试直接断言 `args` 为 `[]`，而且断言 system 内容里不含请求串、不含历史里的标记词、不含 base64。想在 system 里放「本次只翻译日历」这类条件，只能走 preamble。

**误解四：以为 `promptPreamble` 里的 system 段会覆盖默认 system。** 不会覆盖，只是排在它后面。默认 system 永远是数组第一个元素，你的 system 段是第二个——模型看到两条 system，服务端怎么合并由它决定，库不保证后者压过前者。

**误解五：以为当前请求会被加三引号或做转义。** schema-first 不加。`content: request` 就是原样：带前后空格、带 `"""`、带 `\r\n` 都原样发出去。三引号包裹是 legacy 模板的特征（`The following is a user request:\n"""\n`），迁移后如果依赖那层包裹来防注入，得自己补。

**误解六：以为覆写 `createRequestPrompt` 在两种布局下等价。** 同样的覆写有三态：legacy + 字符串会被尊重并使用；legacy + 多部分直接报错（钩子只收字符串）；schema-first 一律报错。移植代码时按「布局 × 请求形态」查那张表，别只看布局。

**误解七：以为图片可以放进 `promptPreamble` 的 system 段。** 翻译器会正常拼进去，`normalizeMessages` 会在模型层拒绝并返回错误，`translate` 把它当模型失败原样返回。症状看起来像「模型不支持图片」，实际是角色放错了——图片只能在 user 段。

**误解八：以为 schema 文本会随翻译器构造缓存下来。** 每次 `translate` 都重新调 `getTypeName()` 与 `getSchemaText()`，legacy 下甚至可能调两次。改 schema 不需要重建翻译器；反过来，如果你指望「构造时固化的 schema 才稳定」，得自己在校验器里缓存。

**误解九：以为模型拒绝多段消息时库会自动压平重试。** 不会。模型返回的任何 `success: false` 都不会触发布局回退，也不会被当成「需要修复」——修复只针对「回复里没有可用 JSON」这类内容问题。这是有意的：静默压平等于让分层悄悄失效。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `typescript/src/typechat.ts` | `createSystemPrompt` | system 消息的三段拼接：类型名、围栏包住的 schema、输出规则 |
| `typescript/src/typechat.ts` | `createRequestPrompt` | legacy 的最终 user 内容；身份比较的另一端 |
| `typescript/src/typechat.ts` | `getLegacyPromptParts` | 可选钩子，实例字段优先于内置模板 |
| `typescript/src/typechat.ts` | `legacyPromptParts` | 前后缀的取用点，schema-first 不经过它 |
| `typescript/src/typechat.ts` | `translate` | preamble 归一、两种布局的数组字面量、两处身份闸、修复轮追加 |
| `typescript/src/modelTypes.ts` | `PromptSection` | role 与 content 两字段，分层的载体 |
| `typescript/src/modelTypes.ts` | `PromptContent` | 字符串或文本/图片部分数组，原样承载请求 |
| `typescript/src/modelTypes.ts` | `TypeChatLanguageModel` | `complete(prompt)` 收字符串或段数组；传字符串等于只有一条 user |
| `typescript/src/model.ts` | `normalizeMessages` | 段数组到 messages 的归一；图片只许 user 段 |
| `typescript/src/model.ts` | `responsesMessages` | 同一份段数组映射到 Responses API 的 input 角色 |
| `typescript/src/model.ts` | `complete` | 两种接入方式共用的请求发出点 |
| `typescript/src/ts/program.ts` | `createProgramTranslator` | 覆写 system 与修复文案，分层结构不变的范例 |
| `typescript/src/ts/program.ts` | `describeProgram` | 程序翻译器在 system 前追加的 Program 说明 |
| `typescript/src/ts/program.ts` | `createRepairPrompt` | 程序口径的修复提示，只改文案不改层 |
| `typescript/src/result.ts` | `success` | 分层不影响成功判定：校验通过后仍用同一形状收口 |
| `typescript/src/result.ts` | `error` | 四道前置闸（预检、形态、两处钩子）统一走它 |
| `typescript/src/result.ts` | `withResponseMetadata` | `finish` 的实现，与布局无关的收口 |
| `python/src/typechat/_internal/translator.py` | `_create_system_prompt` | Python 侧同一分层的文案（措辞不同、规则更短） |
| `python/src/typechat/_internal/translator.py` | `_create_request_prompt` | Python 侧 legacy 合并消息的钩子 |
| `python/src/typechat/_internal/translator.py` | `_get_legacy_prompt_parts` | Python 侧的前后缀模板 |

Python 侧有两处值得对照：它同样先 append system 再 extend preamble 最后 append user，但未迁移钩子的处理是**抛 `ValueError`** 而不是返回 `Failure`；它的 system 文案里没有「Return only the JSON object」那句，输出规则被写成「You translate each user request into...」。跨语言移植时按结构对齐，别按字面对齐。

## 参考

- [microsoft/TypeChat](https://github.com/microsoft/TypeChat)：本页所有符号的出处，`typescript/src/typechat.ts` 的两个 prompt 构建函数与 `model.ts` 的消息归一是分层的全部实现。
- [TypeChat TypeScript 用法文档](https://microsoft.github.io/TypeChat/docs/typescript/basic-usage/)：0.3 的 prompt 布局说明与 `promptLayout: "legacy"` 的迁移指引，本页「两处身份闸」那一段的文档依据。
- [OpenAI Chat Completions API 参考](https://platform.openai.com/docs/api-reference/chat)：`messages[].role` 的三种取值与 system 消息的语义，解释了为什么把 schema 放进 system 比放进 user 更可靠。
- [OpenAI Responses API 参考](https://platform.openai.com/docs/api-reference/responses)：`input` 数组里的角色与 `input_text`/`output_text` 区分，对应本文「Responses API 的映射保留了角色」那一节。

## 与主核 / AI 的关系

主核里也有「把约束与输入分开」的对应物：SQL 层把 schema 与查询文本分开、协议层把头部与载荷分开。对照这一页，五条工程启示：

1. **约束与输入不要在同一个通道里靠措辞区分。** 三段消息能做的事，一段长字符串也能勉强做，但后者的边界只存在于读者的理解里，前者的边界在协议里。给 agent 拼 prompt 时，先问「这段内容属于哪一层」，再问「怎么写」。
2. **默认值要能表达成「结构」而不是「约定」。** `createSystemPrompt` 无参、schema-first 是默认布局，两件事都是结构性的——前者让错误写法无法通过类型检查，后者让正确写法成为默认。约定靠文档维持，结构靠编译器维持。
3. **迁移期要能检测旧用法。** 函数身份比较让「这个钩子被覆写了吗」成为可判定事实，比维护一个 `isCustomized` 标记可靠。凡是「升级后行为静默变化」的风险，都值得配一道这样的探测。
4. **拒绝要比降级更早。** 四道前置闸都在发请求之前返回，一次 `complete` 都不发生。把失败拦在花钱那一步之前，是这类库最划算的设计。
5. **失败要收敛成一种形状，且与配置无关。** 两种布局、两种请求形态、五种失败原因，最终都落到同一个 `Result` 上；调用点只有一个 `if (result.success)`。分层是内部的复杂度，不该泄漏成调用方要分支处理的多种返回。
