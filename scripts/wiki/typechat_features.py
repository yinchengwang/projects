# -*- coding: utf-8 -*-
"""typechat 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / hnswlib_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。typechat 不是数据库、不是向量索引、
也不是缓存，而是一套「用类型约束 LLM 输出」的库：开发者写 TypeScript 类型
或 Python 类型，库把类型变成 prompt 里的 schema，模型回复被截出 JSON、按类型
校验，失败时把诊断回填进 prompt 做一次修复；还可以把自然语言翻成一段可安全
求值的 JSON 程序。卡点集中在 schema 文本生成、双 prompt 布局、花括号截取与
解析、校验器选择、修复循环、虚拟 TypeScript 编译器、枚举回填、诊断清洗、
Python 类型到 TS 声明的转换、传输层重试/限流/代理与各语言实现差异上。

源码锚点（实测自 D:\\opensource-repos\\ai-agent\\typechat，remote = microsoft/TypeChat）：
  typescript/src/typechat.ts         293 行 —— 翻译器工厂、prompt 构造、一次修复循环
  typescript/src/model.ts            713 行 —— OpenAI/Azure/fetch 模型、重试、代理、元数据
  typescript/src/modelTypes.ts        95 行 —— PromptSection/PromptContent 与模型接口
  typescript/src/result.ts           160 行 —— Result/Success/Error 与 usage 聚合
  typescript/src/schemaValidation.ts   4 行 —— 可选 schema-only preflight 的唯一符号
  typescript/src/ts/validate.ts      130 行 —— 虚拟文件系统上的 TS 编译器接线
  typescript/src/ts/compiler.ts      307 行 —— schema 预检、JSON 校验、枚举探测、诊断展开
  typescript/src/ts/validation.ts    396 行 —— TypeScript JSON validator 与枚举 wire 类型
  typescript/src/ts/program.ts       247 行 —— Program/@steps/@func/@ref 与 JSON 程序求值
  typescript/src/zod/validate.ts     313 行 —— Zod schema 转 TS 文本与 safeParse 校验
  typescript/src/interactive/interactive.ts 48 行 —— stdin/文件逐行请求循环
  python/src/typechat/_internal/translator.py 197 行 —— Python 翻译器与修复循环
  python/src/typechat/_internal/validator.py   79 行 —— pydantic TypeAdapter 严格校验
  python/src/typechat/_internal/model.py      631 行 —— httpx 模型、token provider、限流读取
  python/src/typechat/_internal/result.py      38 行 —— Success/Failure/Result
  python/src/typechat/_internal/ts_conversion/python_type_to_ts_nodes.py 726 行 —— Python 类型转换
  python/src/typechat/_internal/ts_conversion/ts_node_to_string.py 96 行 —— TS 声明文本渲染
  python/src/typechat/_internal/ts_conversion/ts_type_nodes.py 78 行 —— 类型节点定义
  全仓注册 8,347 行 / 35 文件 / T0-微档 / 目标 20–32 页；TS 与 Python 双实现并行，
  examples/ 下 sentiment、coffeeShop、calendar、math、music、multiSchema 等是范式展示。

**与同域前序项目的对照**：
  - pg / faiss / aerospike 这些前序项目都在解决「数据怎么存、怎么查」；typechat
    没有存储引擎、没有索引、没有网络分区，它的状态只在 prompt 数组和一次
    translate awaited 过程里流动。防串词表里列的是数据库/向量项目的专属词，
    不是 typechat 的机制。
  - README 说「用 schema 工程替代 prompt 工程」，源码里确实有 createSystemPrompt
    把 getSchemaText() 塞进 system 消息、validator.validate 做真实校验、失败时
    createRepairPrompt 回填诊断；但 README 没说的是 0.3 起的双布局、preflight
    唯一符号、字符串枚举 wire 类型与元数据 usage 聚合，这些从源码补。
  - Python 侧不是 TS 的薄封装：它自己把 Python 类型转成 TS 声明（726 行转换器），
    校验走 pydantic TypeAdapter 而非 TypeScript 编译器，修复上限常量
    _max_repair_attempts=1。双实现的差异单独成页，不互相抄条目。
  - .NET 目录只有 README，指向独立仓 TypeChat.net，本机无 C# 源码，不单独成页。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单把翻译器的 schema-first 布局、修复循环、虚拟 TS 编译器校验链、枚举 wire 类型、
Python 类型到 TS 转换链、传输层重试与元数据聚合列为深页；它们都跨多文件、
多次状态跃迁且失败模式多。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "schema-first prompt 与 system/user 分层",
    "一次修复循环与诊断回填",
    "TypeScript 虚拟编译器上的 JSON 校验链",
    "字符串枚举的 wire 类型回填",
    "Python 类型到 TypeScript 声明的转换",
    "模型请求的重试、超时与响应上限",
    "响应元数据与 token 用量聚合",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 类型到 prompt 的翻译入口", [
        ("createJsonTranslator 把模型与校验器绑成一个翻译器",
         "开发者只要给出一个 TypeChatLanguageModel 和一个 validator，就能拿到一个 translate 方法，不必自己拼 LLM prompt 或解析回复",
         [("graph-relate", "翻译器、模型、校验器与结果四者的拥有关系",
           "让读者看到 model/validator 是构造参数、attemptRepair 与 stripNulls 是实例开关，从而理解换实现只要替换其中一项"),
          ("struct-layout", "TypeChatJsonTranslator 上可配置字段的排布",
           "让读者看到 attemptRepair 默认 true、stripNulls 默认 false、validateInstance 默认 success，从而理解这些钩子为什么可以逐项覆盖"),
          ("flow-chart", "构造时 promptLayout 非法值的拒绝分支",
           "让读者看到只有 schema-first 与 legacy 两个合法值、其他值直接抛错，从而理解拼错布局名不会静默走默认")]),

        ("schema-first prompt 与 system/user 分层",
         "createSystemPrompt 生成的 system 消息只含应用指令与 schema，不含当前请求；history 由调用方以 preamble 传入，修复诊断再单独作为 assistant/user 追加",
         [("layer-graph", "system、preamble、user 三层消息与谁拥有 schema 文本",
           "让读者看到只有 system 含 getSchemaText()、preamble 保留调用方角色，从而理解为什么历史不会被误当成当前请求"),
          ("sequence-diagram", "translate 从取 schema 到模型 complete 的往返",
           "让读者看到 createSystemPrompt 无参、请求独立成 user 段，从而理解自定义指令为什么不能偷带当前请求"),
          ("state-diff", "默认布局与 legacy 布局的消息序列差异",
           "让读者看到 legacy 把 schema 和请求拼进同一条 user、schema-first 拆成两条，从而理解迁移时要搬的不是校验逻辑"),
          ("flow-chart", "自定义 createRequestPrompt 未迁移时的拒绝分支",
           "让读者看到 schema-first 下检测到请求钩子被覆盖就返回错误，从而理解静默降级不会发生在布局切换时")]),

        ("createSystemPrompt 与 getSchemaText 的类型注入",
         "开发者改一个类型定义，system 消息里的 TypeScript 声明就随之变化，不需要手工维护 prompt 模板",
         [("trace-path", "类型名与 schema 文本进入 system prompt 的轨迹",
           "让读者看到 getTypeName 与 getSchemaText 分别注入标题与代码块，从而理解改类型只需改源码一处"),
          ("array-segments", "system 消息里标题、围栏、schema、输出规则四段",
           "让读者看到 schema 用三反引号包住、规则要求 2 空格缩进且无 undefined，从而理解模型回复为何容易被截取解析"),
          ("state-diff", "增加联合分支前后 system prompt 的变化",
           "让读者看到只有 schema 段变长、输出规则不变，从而理解扩展意图不会改变解析协议")]),

        ("legacy 布局与 getLegacyPromptParts 迁移钩子",
         "老应用可以显式选 legacy 布局保持旧的单条 user 消息，多模态请求则通过前后缀钩子把图片插在中间",
         [("struct-layout", "legacy 用户消息里前缀、请求、后缀三段",
           "让读者看到前后缀由 getLegacyPromptParts 返回、请求夹在中间，从而理解多模态部分不会被字符串化"),
          ("flow-chart", "字符串请求与多部分请求在 legacy 下的分叉",
           "让读者看到自定义 createRequestPrompt 只接受字符串、多部分必须走前后缀钩子，从而理解图片请求为什么不会被静默拼坏"),
          ("state-diff", "迁移前后同一请求的消息角色变化",
           "让读者看到请求从 system 的一部分挪回 user，从而理解 0.3 的迁移边界在哪里")]),
     ]),

    ("B 回复解析、校验与修复", [
        ("花括号截取与 JSON 解析失败出口",
         "模型常在 JSON 前后写解释文字，翻译器取第一个 { 到最后一个 } 之间的文本交给 JSON.parse",
         [("trace-path", "模型原文到花括号子串再到 jsonObject 的轨迹",
           "让读者看到 startIndex/endIndex 用 indexOf 与 lastIndexOf 定位，从而理解为什么嵌套对象也能被完整取出"),
          ("flow-chart", "无花括号、JSON 语法错、解析成功三条出口",
           "让读者看到三条路径都构造同一个 failure 形状，从而理解后续修复逻辑不必区分失败种类"),
          ("state-diff", "截取前后 responseText 与 jsonText 的差异",
           "让读者看到原文保留在 failureContext、只截取部分送去解析，从而理解诊断里还能看到模型的解释文字")]),

        ("stripNulls 的可选属性清理",
         "某些模型会把可选字段写成 null，开启 stripNulls 后递归删掉 null 属性与数组里的 null",
         [("tree-ops", "递归遍历对象与数组删除 null 的路径",
           "让读者看到先收集 keysToDelete 再统一 delete、数组用 filter，从而理解遍历中改对象不会漏键"),
          ("collection-state", "一次清理里待删键集合与已保留值",
           "让读者看到 null 键先入暂存列表、非空对象继续下钻，从而理解嵌套结构也能被清理"),
          ("state-diff", "清理前后可选字段为 null 的对象",
           "让读者看到字段消失而不是变成 undefined，从而理解 schema 不允许 null 时校验为何能通过")]),

        ("schema 校验与 validateInstance 的串联",
         "类型校验器先按 schema 判定，成功后应用钩子再判定；两段诊断都进入同一个 Error",
         [("sequence-diagram", "jsonObject 经过 validator 再到钩子的往返",
           "让读者看到只在 schemaValidation.success 时才调用 validateInstance，从而理解哪一层产生了失败消息"),
          ("matrix-grid", "schema 通过/失败 × 业务钩子通过/失败的四种结果格",
           "让读者看到四格里只有一行返回 Success，从而理解保留 rejected data 的规则"),
          ("struct-layout", "失败 Result 里 message/data/responseText 三个字段",
           "让读者看到 data 优先取业务校验的 rejected 值、否则退回 schema 对象，从而理解调试时看到的是哪份数据")]),

        ("一次修复循环与诊断回填",
         "第一次失败后把被拒绝的回复作为 assistant、诊断作为 user 追加到 prompt，再问一次模型；第二次失败直接返回",
         [("step-machine", "一次 translate 里 attemptRepair 从 true 到 false 的推进",
           "让读者看到每轮只追加两条消息并把 attemptRepair 置 false，从而理解修复机会为什么只有一次"),
          ("timeline-gantt", "首轮请求、首轮失败、修复请求、成功或终态的时间轴",
           "让读者看到第二轮复用同一 prompt 数组且带上首轮回复，从而理解修复不是另起一次翻译"),
          ("state-diff", "修复前后 prompt 数组与 failureContext 的差异",
           "让读者看到 assistant 段是原文、user 段是 createRepairPrompt 的诊断，从而理解模型拿到的是可执行的纠正指令"),
          ("trace-path", "修复回复仍无法解析时 data 与 responseText 的来源轨迹",
           "让读者看到 data 可能来自首轮、responseText 来自第二轮，从而理解失败结果为什么会混合两轮")]),

        ("attemptRepair=false 与一次性失败",
         "应用可以关掉自动修复，让第一次校验失败立刻返回；诊断消息会额外附上被拒的 jsonText",
         [("flow-chart", "attemptRepair 开与关的两条失败出口",
           "让读者看到关闭时不追加消息直接 finish，从而理解延迟与成本的差别"),
          ("state-diff", "开修复与关修复时的失败 message",
           "让读者看到关闭时 message 多了 Validation failed 标记与被拒 jsonText，从而理解错误文案为何不同"),
          ("curve-plot", "修复开关对延迟与成功率的取舍",
           "让读者看到开修复多一次模型调用但提升合法率，从而理解何时该关掉修复")]),

        ("failure 结果里的 rejected data 与 responseText",
         "失败时保留最近一次被拒对象与最新模型原文；两者可能来自不同轮次，调用方据此做审计或回退",
         [("struct-layout", "Error 对象里 success/message/data/responseText/metadata 的排布",
           "让读者看到 data 与 responseText 都可缺省且有各自来源，从而理解为什么不能用 data 代替原文"),
          ("collection-state", "两轮尝试后 retained 字段的来源标记",
           "让读者看到 failureContext 在每轮合并、修复解析失败不覆盖 data，从而理解保留策略"),
          ("state-diff", "首轮失败与修复后失败的 retained 字段对照",
           "让读者看到只有 responseText 被第二轮刷新，从而理解字段语义的边界")]),
     ]),

    ("C 校验器家族", [
        ("TypeScript 虚拟编译器上的 JSON 校验链",
         "把 schema 和 JSON 对象写进虚拟文件系统，用真正的 TS 编译器把对象当作字面量做类型检查",
         [("arch-layers", "validator、compiler、虚拟 fs 与 TS API 的分层",
           "让读者看到 validator 只产出模块文本、compiler 负责 diagnostics，从而理解换宿主只要替换 CompilerHost"),
          ("step-machine", "createModuleTextFromJson 到 validateJson 的推进",
           "让读者看到先生成 const json: T = ... 再取 syntactic/semantic diagnostics，从而理解类型错误如何变成修复诊断"),
          ("sequence-diagram", "validator 与虚拟 fs 的 update/writeFile 往返",
           "让读者看到每次 validate 都写 json.ts 再 update snapshot，从而理解校验不是纯函数但有明确边界"),
          ("state-diff", "校验前后虚拟文件系统的文件集合",
           "让读者看到 tsconfig/lib.d.ts/schema/json/schema-validation 五文件常驻，从而理解为何编译器实例可以复用")]),

        ("schema-only preflight 与唯一符号",
         "翻译前先用可选的唯一符号检查 schema 本身是否合法，坏 schema 不必浪费一次模型请求",
         [("graph-relate", "typeChatSchemaValidation 符号、validator 与 translate 的指向",
           "让读者看到可选方法用 Symbol.for 约定、只有 TS/Zod 校验器实现，从而理解自定义校验器不必实现"),
          ("flow-chart", "preflight 失败与成功的分支",
           "让读者看到 preflight 失败直接返回 Schema validation failed，从而理解模型调用为何没发生"),
          ("state-diff", "preflight 前后翻译器状态的差异",
           "让读者看到 schema 校验结果被缓存、响应数组未变，从而理解多次 translate 不会重复预检")]),

        ("字符串枚举的 wire 类型回填",
         "string enum 的序列化值不是 enum 成员类型，库在 schema 中插入探测别名再把值映射回字面量联合",
         [("step-machine", "探测 enum 到插入别名再到恢复 schema 的推进",
           "让读者看到 getStringEnumTypeTexts 在 finally 中恢复原 schema，从而理解探测不会污染后续校验"),
          ("struct-layout", "JsonWire 辅助类型里 Enum/Object/Shape 四层的排布",
           "让读者看到条件类型按 string/number/boolean/数组分派，从而理解弱类型检查为何需要 & object 守卫"),
          ("trace-path", "诊断文本里内部别名被 normalizeDiagnosticText 清洗的轨迹",
           "让读者看到跳过字符串与模板字面量再替换别名，从而理解用户看到的仍是自己写的类型名"),
          ("flow-chart", "有字符串枚举与无字符串枚举的两条校验路径",
           "让读者看到没有枚举时直接用原 typeName，从而理解简单 schema 不付额外代价")]),

        ("Zod schema 到 TypeScript 文本的转换",
         "用 Zod 定义 schema 时，getSchemaText 会生成等价的 TS interface/type 供 prompt 使用",
         [("flow-chart", "按 Zod 类型分派到 string/array/union/intersection 的分支",
           "让读者看到 getTypeKind 读 _zod.def.type、每种 case 各有一段生成逻辑，从而理解新 Zod 类型要补哪一层"),
          ("graph-relate", "类型对象、类型身份与命名别名的指向",
           "让读者看到 object/enum/union 用 shape/entries/options 作身份，从而理解同名类型为何只声明一次"),
          ("trace-path", "递归类型被发现并报错的轨迹",
           "让读者看到 expandingTypes 集合命中即抛错，从而理解必须把递归类型注册为命名类型")]),

        ("Zod safeParse 校验与诊断路径",
         "Zod 校验器直接 safeParse，失败时把每个 issue 的 path 与 message 拼成可回填的诊断",
         [("struct-layout", "issue.path 到 [key] 片段的拼接格式",
           "让读者看到路径逐段 JSON 字符串化再拼成 [\"field\"]，从而理解修复模型能定位到具体字段"),
          ("state-diff", "safeParse 成功与失败时返回值的差异",
           "让读者看到失败带 data 与逐行消息、成功返回 inferred data，从而理解翻译器只认统一 Result"),
          ("collection-state", "一次校验里累积的 issue 列表",
           "让读者看到多条 issue 用换行拼接，从而理解一次修复能看到全部错误而不是第一条")]),
     ]),

    ("D 程序翻译与安全求值", [
        ("Program/@steps 的数据驱动程序表示",
         "开发者定义一个 API 类型，模型输出的 JSON 程序由 @steps 数组组成，每步是一个 @func 调用并可引用前一步结果",
         [("struct-layout", "Program、FunctionCall、Expression、ResultReference 的字段排布",
           "让读者看到 @steps/@func/@args/@ref 四个带 @ 的键，从而理解这是数据而不是可执行 JS"),
          ("graph-relate", "Program 到 Expression 的四类分支指向",
           "让读者看到 JsonValue 与 FunctionCall、ResultReference 是联合成员，从而理解参数里为何能嵌套调用"),
          ("matrix-grid", "@ref 索引合法/非法的四种情形",
           "让读者看到索引必须小于当前步数且对象只有一个键，从而理解引用不能越界或夹带其他字段")]),

        ("createModuleTextFromProgram 到类型检查",
         "把 JSON 程序转成 import API 的 TS 函数体，用虚拟编译器检查每一步调用是否符合 API 签名",
         [("step-machine", "@steps 逐条变成 const stepN/return 的推进",
           "让读者看到最后一步变成 return、中间步赋给 stepN，从而理解 @ref 为什么指向 step 序号"),
          ("trace-path", "@func 名经 isValidFunctionName 检查再生成 api.xxx 调用",
           "让读者看到先做 ASCII 标识符校验再拼 api.，从而理解原型链属性名不会变成可执行调用"),
          ("flow-chart", "非法 @func、非法 @ref 与合法表达式的分叉",
           "让读者看到任一错误置 hasError 并返回 error，从而理解坏程序不会进入求值阶段")]),

        ("evaluateJsonProgram 的安全求值",
         "程序由宿主逐个 evaluate，函数实际做什么由 onCall 回调决定，而不是让模型直接写 JS 执行",
         [("sequence-diagram", "每一步到 onCall 再回到 results 的往返",
           "让读者看到 onCall 是 async 回调、results 按顺序累积，从而理解宿主能完全控制外部资源访问"),
          ("collection-state", "results 数组与当前步的引用关系",
           "让读者看到 @ref 直接取 results[index]，从而理解前一步结果不会重新计算"),
          ("flow-chart", "对象、数组、@ref、@func 四类表达式的求值分叉",
           "让读者看到普通对象用 Promise.all 并发求值，从而理解嵌套表达式的顺序边界")]),

        ("createProgramTranslator 的 prompt 覆写",
         "程序翻译器在普通翻译器之上追加 Program 说明与 API schema，并换掉 createRepairPrompt",
         [("layer-graph", "普通 translator、program schema 与 API schema 的三层",
           "让读者看到 describeProgram 把两段 schema 都放进 system，从而理解模型为何同时知道程序格式和可用函数"),
          ("state-diff", "普通翻译器与程序翻译器的 system prompt 差异",
           "让读者看到多出 Program 类型定义段，从而理解覆写只发生在文案层"),
          ("trace-path", "schemaValidationTypeName 传 API 的校验轨迹",
           "让读者看到 createTypeScriptJsonValidator 用 Program 作目标、API 作预检目标，从而理解两套类型各管什么")]),

        ("本地解析器与模型路径的分流",
         "music 示例先试本地正则解析 play/pause/shuffle 等固定命令，没命中且配置了 PARSER_SERVICE_ENDPOINT 才把请求发给外部 parser 服务，仍无结果才交给模型翻译",
         [("flow-chart", "本地正则、外部服务与模型三条分叉",
           "让读者看到固定命令直接返回 @steps JSON、未命中先查 PARSER_SERVICE_ENDPOINT，从而理解哪条路径会发网络请求"),
          ("sequence-diagram", "parseOut 向 parser 服务 POST 文本再打印结果的往返",
           "让读者看到 axios.post 带 Text 字段且 AxiosError 被打印，从而理解外部 parser 失败不阻断本地解析"),
          ("state-diff", "本地程序与模型程序的 JSON 结构对照",
           "让读者看到两者都用 @steps/@func 格式，从而理解下游求值器完全共用"),
          ("trace-path", "@ref 0 引用 getLastTrackList 结果的轨迹",
           "让读者看到本地构造的两步程序直接用引用，从而理解上下文数据不靠提示词传递")]),
     ]),

    ("E 模型接入、传输与元数据", [
        ("createLanguageModel 按环境变量选 OpenAI/Azure",
         "设置 OPENAI_API_KEY 或 AZURE_OPENAI_API_KEY，工厂函数自动选出对应封装并补齐必需变量校验",
         [("flow-chart", "读 env 后选择 OpenAI、Azure 或抛错的分叉",
           "让读者看到先判 OPENAI_API_KEY 再判 AZURE_OPENAI_API_KEY，从而理解两个都设时谁优先"),
          ("struct-layout", "OpenAI 与 Azure 所需环境变量的字段表",
           "让读者看到 OpenAI 要 MODEL、Azure 要 ENDPOINT，从而理解缺少哪一项会在工厂期失败"),
          ("state-diff", "本地环境变量表与 factory 产物的对应关系",
           "让读者看到 key/endpoint/org 被装进 headers 与 params，从而理解配置不会渗透到 translator")]),

        ("Chat Completions 与 Responses API 双协议",
         "同一个 complete 接口可以走 /v1/chat/completions 或 /v1/responses，路径以 /responses 结尾时自动选后者",
         [("matrix-grid", "端点形态 × useResponsesApi 的四种选择格",
           "让读者看到显式 option 优先、否则从 URL 推断，从而理解 Azure 部署名不会误判协议"),
          ("struct-layout", "两种协议请求体里 messages 与 input 字段的差异",
           "让读者看到 responses 用 input、chat 用 messages 与 n，从而理解协议切换不换模型接口"),
          ("trace-path", "output_text 与 choices[0].message.content 的提取轨迹",
           "让读者看到两种响应都收敛成 Result<string>，从而理解上层解析器无需关心协议")]),

        ("configured-client 适配与 temperature 约定",
         "应用可以传入自己配置好的异步客户端，库不导入 SDK、不改设置、不加重试，只暴露 complete",
         [("arch-layers", "应用客户端、工厂与 TypeChatLanguageModel 的依赖方向",
           "让读者看到只要求 chat.completions.create 或 responses.create，从而理解换 SDK 不需要改 TypeChat"),
          ("matrix-grid", "API 形态 × temperature 缺省值的四格",
           "让读者看到 Chat 默认 0、Responses 默认省略，从而理解推理模型的默认行为差异"),
          ("flow-chart", "temperature 为 null/有限数/非法数的分支",
           "让读者看到 null 省字段、NaN 抛 TypeError，从而理解无效配置不会静默发请求"),
          ("sequence-diagram", "默认温度随请求体进入模型的往返",
           "让读者看到温度在工厂期解析、每次请求都带同一份约定，从而理解重试时省略行为保持一致"),
          ("state-diff", "默认与显式 temperature 的请求体差异",
           "让读者看到仅一个字段不同，从而理解重试时省略约定要被保留")]),

        ("模型请求的重试、超时与响应上限",
         "fetch 请求带 10 分钟超时与 100 MB 响应上限，429/5xx 与网络抖动按退避策略重试",
         [("step-machine", "一次 complete 里 dispatch、fetch、读取、重试的推进",
           "让读者看到 dispatcherPromise 只解析一次、retryCount 每次递增，从而理解代理配置不会重复加载"),
          ("flow-chart", "ok、瞬时错误、永久错误三条出口",
           "让读者看到 isTransientHttpError 只认 429/500/502/503/504，从而理解 400 不会重试"),
          ("timeline-gantt", "默认暂停、Retry-After 与重试上限的时间轴",
           "让读者看到 getRetryDelayMs 优先用服务端 Retry-After 且封顶，从而理解重试预算有硬上限"),
          ("trace-path", "读取流超过 maxResponseBytes 时 cancel 的轨迹",
           "让读者看到边读边累计字节、超限即 cancel，从而理解超大响应不会全量进内存")]),

        ("代理配置与 token provider",
         "显式 proxyUrl 或 HTTPS_PROXY/HTTP_PROXY/ALL_PROXY 都能启用代理，tokenProvider 按每次 HTTP 尝试供 token",
         [("graph-relate", "proxySettingsFromEnv、resolveProxyDispatcher 与 fetch 的指向",
           "让读者看到 env 设置被预解析成 ProxySettings、请求期只懒加载 undici，从而理解未配代理时不装依赖"),
          ("matrix-grid", "url 代理与 env 代理的 NO_PROXY 处理格",
           "让读者看到 env 模式用 EnvHttpProxyAgent 逐请求判断，从而理解 NO_PROXY 为什么被尊重"),
          ("flow-chart", "apiKey 与 tokenProvider 互斥的校验分叉",
           "让读者看到两者同时给或都不给都抛错，从而理解认证来源始终唯一"),
          ("state-diff", "显式 apiKey 与 tokenProvider 的请求头差异",
           "让读者看到每次尝试都重新取 token，从而理解轮换由调用方控制")]),

        ("响应元数据与 token 用量聚合",
         "每次 HTTP 响应留下 usage/filtering/refusals 记录，翻译结束后汇总到 Result.metadata",
         [("collection-state", "responses 数组在首轮与修复轮后的内容",
           "让读者看到每条记录只有 usage 或 filtering 元数据、不含正文，从而理解审计不保留敏感内容"),
          ("step-machine", "withResponseMetadata 累加三个 token 计数的推进",
           "让读者看到 reported/overflow 分别记录覆盖度，从而理解缺失计数不会被当成 0"),
          ("matrix-grid", "usageReporting 的 complete/partial/overflow 三态",
           "让读者看到 overflow 时省略 usage 总和，从而理解超大计数不会溢出安全整数"),
          ("state-diff", "带元数据与不带元数据的 Result 结构",
           "让读者看到没有 usage/filtering 时不挂 metadata，从而理解简单调用不被附带对象污染")]),
     ]),

    ("F Python 侧实现与迁移", [
        ("Python 类型到 TypeScript 声明的转换",
         "python_type_to_typescript_schema 把 TypedDict/dataclass/TypeAliasType 变成 TS interface/type，并给出目标类型名",
         [("arch-layers", "Python 类型、类型节点、TS 渲染与 schema 字符串的分层",
           "让读者看到转换分两阶段、节点定义独立，从而理解加一种类型形态要改哪一层"),
          ("step-machine", "undeclared_types 出队、declare_type、回填 declared_types 的推进",
           "让读者看到循环处理依赖类型直到队列空，从而理解互相引用的类型也能全部声明"),
          ("trace-path", "dataclass 字段经 _base_interface_properties 处理继承的轨迹",
           "让读者看到继承来的 InitVar 会被投影或省略，从而理解构造器语义如何映射到 JSON 字段"),
          ("state-diff", "转换前后同一个 dataclass 的表示",
           "让读者看到可选字段带问号、注释变成 // 行，从而理解 schema 文本如何保住文档信息")]),

        ("Python 翻译器的循环与 legacy 检测",
         "Python 翻译器自己拼 system/user 消息，并检查有没有未迁移的 _create_request_prompt 钩子",
         [("sequence-diagram", "构造期转换 schema 与 translate 期循环的往返",
           "让读者看到 schema 只在构造时转一次、每轮复用，从而理解类型错误为何在构造期就抛"),
          ("flow-chart", "_has_unmigrated_request_hook 的 MRO 扫描分支",
           "让读者看到沿 self 与 type(self).__mro__ 查替换钩子，从而理解实例覆盖不会被静默绕过"),
          ("state-diff", "新布局与 legacy 布局下 user 消息的内容",
           "让读者看到 legacy 把 schema+请求合成一条、新布局拆开，从而理解迁移钩子为何按 layout 分叉")]),

        ("pydantic 严格校验与诊断格式化",
         "Python validator 用 pydantic TypeAdapter 把对象先转 JSON 再严格校验，失败时把 loc 与 value 编成诊断",
         [("flow-chart", "validate_json 成功与非 JSON 输入的可恢复分支",
           "让读者看到不可序列化输入用占位文本而不是抛异常，从而理解校验永远返回 Failure 而非崩溃"),
          ("struct-layout", "诊断字符串里路径、值、原因三段",
           "让读者看到 loc 用点号连接、input 用 JSON dumps，从而理解修复 prompt 能读到具体字段"),
          ("state-diff", "严格校验前后的对象类型差异",
           "让读者看到 dict 被转成 dataclass/TypedDict 实例，从而理解 validate 的返回不是原对象")]),

        ("httpx 模型的重试、限流与取消",
         "Python 模型层用 httpx 流式读取、429/5xx 重试、content-length 预检并支持 __aenter__/__aexit__",
         [("step-machine", "token provider、stream POST、读取、重试的推进",
           "让读者看到 awaitable token 也被接受、每次尝试重新取，从而理解轮换与重试的组合"),
          ("flow-chart", "_read_capped 按 content-length 与分块累计两条拦截路径",
           "让读者看到 advertised 超限直接失败、流式超限取消，从而理解两种服务端行为都被覆盖"),
          ("timeline-gantt", "重试等待与主循环的时间重叠",
           "让读者看到 asyncio.sleep 在两次请求之间，从而理解并发调用不会共享退避计时"),
          ("state-diff", "Chat 与 Responses 模式下的请求体",
           "让读者看到 messages 与 input 字段不同但都带 stream=False，从而理解协议差异被封装在模型层")]),

        ("多 schema 路由与分类翻译器",
         "应用先用一个分类 translator 判断任务类型，再把请求交给注册过的子 agent",
         [("graph-relate", "router、taskClassifier、agentMap 与 handlerUnknownTask 的指向",
           "让读者看到 _taskTypes 与 _agentMap 同步注册，从而理解新增 agent 只需一次注册"),
          ("step-machine", "routeRequest 从分类到分派的推进",
           "让读者看到先 classify 再查表再 handleMessage，从而理解分类失败不会误调 agent"),
          ("flow-chart", "No Match、已注册类型与分类失败三条出口",
           "让读者看到未知任务走 handlerUnknownTask，从而理解兜底策略可替换"),
          ("state-diff", "注册 agent 前后 system prompt 的任务表",
           "让读者看到 createSystemPrompt 被包裹后追加任务表，从而理解路由信息不写进 schema")]),

        ("TS 与 Python 双实现的能力对齐与差异",
         "同一个 translate 协议在两种语言都有实现，但校验后端、修复次数与类型来源不同",
         [("matrix-grid", "TS 与 Python 在 schema 来源、校验器、修复次数上的对照格",
           "让读者看到 TS 用 TS 编译器且 attemptRepair 开关、Python 用 pydantic 且 _max_repair_attempts=1，从而理解移植示例时不能照搬"),
          ("layer-graph", "两种实现共享的 prompt 布局概念与各自的文件落点",
           "让读者看到 system/preamble/user 三段概念一致而文件不同，从而理解文档该按概念而不是类名写"),
          ("state-diff", "同一个请求在 TS 与 Python 下的消息序列",
           "让读者看到角色顺序一致、文案细节不同，从而理解跨语言迁移要看结构不要看字面")]),
     ]),
]


def totals():
    pages = figs = deep = 0
    for _, items in GROUPS:
        for feat, cap, figlist in items:
            pages += 1
            figs += len(figlist)
            if feat in DEEP:
                deep += 1
    words_lo = deep * 6800 + (pages - deep) * 4500
    return dict(pages=pages, figs=figs, deep=deep, std=pages - deep, words=words_lo)


if __name__ == "__main__":
    t = totals()
    print(f"特性 {t['pages']} 条 → 页 {t['pages']}")
    print(f"图 {t['figs']} 张，平均 {t['figs']/t['pages']:.1f}")
    print(f"深页 {t['deep']} / 标准 {t['std']}")
    print(f"正文约 {t['words']:,} 字")
    print()
    for name, items in GROUPS:
        n = sum(len(f) for _, _, f in items)
        print(f"  {name:<24}{len(items):>3} 页 {n:>3} 图  {n/len(items):.1f} 图/页")
