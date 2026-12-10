# -*- coding: utf-8 -*-
"""agents（含 swarm 并入）的特性清单与图规划（wiki v2）。

**与同域前序项目的对照**：`openai_agents_mechanism_specs.py` 盘的是 OpenAI
官方 Agents SDK 的 `src/agents/` 主包（Runner / 护栏 / 会话 / MCP / 追踪），
这里的 `agents` 仓是 Microsoft 365 Agents SDK 的作品与示例仓，主代码分布在
`samples/` 与 `automation/teams-sample-sync/`；`swarm`（openai/swarm，512 行）
是已被 OpenAI Agents SDK 取代的实验性教学仓，按 Task 1 裁决并入本清单，
不单独成项目。三者只是同域，不是同一套代码：这里的 `AgentApplication` 不是
`Runner`，`TurnState` 不是 `RunState`，swarm 的 `handoff` 也不是官方 SDK 的
handoff 实现。swarm 的 `client.run()` 循环、`context_variables`、function
calling、streaming、`Response` 续跑与弃用演进必须覆盖，作为交叉引用。

源码锚点（实测自 D:\\opensource-repos\\ai-agent）：
  swarm/swarm/core.py                 292 行 —— Swarm.run / run_and_stream / 工具分派
  swarm/swarm/types.py                 41 行 —— Agent / Response / Result
  swarm/swarm/util.py                  87 行 —— function_to_json / merge_chunk
  swarm/swarm/repl/repl.py             87 行 —— run_demo_loop / 流式打印
  swarm/README.md                     357 行 —— 弃用说明与 run() 参数表
  agents/samples/python/quickstart/src/agent.py 64 行 —— AgentApplication 骨架
  agents/samples/python/production-reference/src/agent.py 96 行 —— after_turn / 保存顺序
  agents/samples/python/production-reference/src/issue_capture.py 27 行 —— 阶段状态机
  agents/samples/python/production-reference/src/storage.py 41 行 —— ETag 乐观写
  agents/samples/python/production-reference/src/config.py 103 行 —— 生产配置护栏
  agents/samples/python/teams/agent-targeted-messages/src/agent.py 450 行 —— 命令路由与主动续话
  agents/samples/python/teams/agent-targeted-messages/src/reminders.py 144 行 —— 定时调度
  agents/samples/python/azure-ai-streaming/src/agent.py 145 行 —— streaming_response
  agents/samples/python/otel/src/instrumentation.py 131 行 —— 追踪与指标
  agents/samples/nodejs/quickstart/src/index.ts 43 行 —— TypeScript TurnState
  agents/automation/teams-sample-sync/src/agent-runner.ts 390 行 —— 写权限与会话护栏
  agents/automation/teams-sample-sync/src/sync-session.ts 391 行 —— 计划冻结与自审
  agents/automation/teams-sample-sync/src/state.ts 148 行 —— version-3 状态契约
  agents/schema/README.md             212 行 —— 配置 schema 预览边界
  repo_scale.py --show agents：8,463 行 / 69 个源码文件 / T0-微 / 20–30 页；
  swarm：512 行 / 6 个源码文件。本清单 30 条（两仓合计按 T0-微档计）。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字。这里只有
跨多文件、多次状态跃迁、失败模式多的机制链列 DEEP；README 说 Swarm「完全
无状态」，源码实际靠 `Response.messages/agent/context_variables` 由调用方
回灌实现续跑（`simple_loop_no_helpers.py` 与 `repl.py` 都是这种循环），
不是框架内部存状态；README 说 Agents SDK 是「agent 容器」，源码实际由
`AgentApplication` + `TurnState` + `CloudAdapter` 三者拼成，没有内置 LLM
执行器，模型调用在示例里自行接 OpenAI / Semantic Kernel / LangChain。
"""

# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "Agent 原语与 instructions/functions 字段",
    "handoff 交接与 active_agent 切换",
    "client.run() 主循环与工具调用往返",
    "context_variables 从 schema 隐藏到函数注入",
    "run_and_stream 的增量合并与尾响应",
    "Response 状态续跑与 REPL 多轮",
    "agent 容器：AgentApplication 与 TurnState",
    "issue_capture 阶段状态机与保存顺序",
    "ReminderScheduler 定时、取消与主动续话",
    "teams-sample-sync 的计划冻结与写权限护栏",
}

# (分组, [(特性, 用户能做什么, [(骨架, 图标题, 解决的卡点)])])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A swarm 两个原语与执行循环", [
        ("Agent 原语与 instructions/functions 字段",
         "开发者用一个 Agent 对象同时写下身份、模型、提示词和可调用函数；instructions 还能是读取上下文的函数，同一个原语既能表示角色也能表示一段工作流，多个 Agent 之间靠 handoff 形成协作网络",
         [("struct-layout", "Agent 六个字段与默认值的排布",
           "让读者看到 name/model/instructions/functions/tool_choice/parallel_tool_calls 在 pydantic 模型里的声明顺序与默认值，从而理解为什么一个 Agent 既是提示词也是工具清单"),
          ("matrix-grid", "字符串 instructions 与可调用 instructions 的两条路径",
           "让读者看到 get_chat_completion 里 callable 分支先求值再拼 system 消息，从而理解动态提示词不是另一套 API"),
          ("graph-relate", "Agent、AgentFunction 与 Response 的引用关系",
           "让读者看到 functions 里放的是函数对象而不是 schema、Response.agent 又指回 Agent，从而理解交接与工具为什么能共用同一个原语")]),

        ("handoff 交接与 active_agent 切换",
         "开发者让某个函数返回一个别的 Agent，当前对话就切到那个 Agent 继续；多个 handoff 同时发生时只有最后一个生效",
         [("step-machine", "一次 handoff 从工具返回到 active_agent 改写的推进",
           "让读者看到 handle_tool_calls 先把 Agent 包成 Result、再由 run 循环更新 active_agent，从而理解切换发生在循环边界而不是模型内部"),
          ("state-diff", "交接前后 system 提示与 chat history 的差异",
           "让读者看到 instructions 换了而 history 没换，从而理解换角色不会把之前说过的话抹掉"),
          ("collection-state", "多工具调用的 partial_response.agent 覆盖过程",
           "让读者看到每次 result.agent 都覆盖上一条，从而理解 README 里「只有最后一次交接生效」不是文档笔误"),
          ("flow-chart", "Result 里带 agent、裸 Agent 与普通字符串的三条出口",
           "让读者看到三种返回值在 handle_function_result 里被归一成 Result，从而理解任意函数都能触发交接")]),

        ("Result 三合一返回值",
         "开发者可以在一个函数里同时回文本、切换到另一个 Agent、并更新上下文变量；也可以只回其中一项",
         [("struct-layout", "Result 的 value/agent/context_variables 三段字段",
           "让读者看到三个字段各有默认值且彼此独立，从而理解部分返回不会把另外两项清空"),
          ("state-diff", "裸字符串返回与 Result 返回在 partial_response 上的差异",
           "让读者看到裸返回值只进 messages、Result 还能同时改 context_variables 与 agent，从而理解什么时候必须显式构造 Result"),
          ("trace-path", "一次 Result 从 handle_function_result 到 run 返回的轨迹",
           "让读者看到 value 进 tool 消息、context_variables 进 update、agent 进下一轮循环，从而理解一个返回值被拆到三个去处"),
          ("space-scale", "聊天历史、工具结果与上下文变量三块空间的增长",
           "让读者看到 history 随每轮追加两类消息、context_variables 只按键更新，从而理解长轮次的 token 预算主要花在历史一侧")]),

        ("client.run() 主循环与工具调用往返",
         "开发者只调一次 run，框架自己完成「取补全 → 执行工具 → 把结果追加进历史 → 再取补全」的多轮往返，直到没有工具调用或达到轮数上限",
         [("sequence-diagram", "run 一轮里客户端、模型与工具函数的往返",
           "让读者看到 get_chat_completion 与 handle_tool_calls 在 while 里交替执行，从而理解 run 为什么比 chat.completions.create 多承担一层"),
          ("step-machine", "while 条件、active_agent 判空与 break 的推进",
           "让读者看到 len(history)-init_len < max_turns 与 active_agent 两条守卫，从而理解无工具调用时循环怎样自然终止"),
          ("state-diff", "一轮前后 history、context_variables 与 active_agent 的变化",
           "让读者看到 history 追加 assistant 与 tool 两类消息、上下文被 update，从而理解多轮状态只由这三个变量承载"),
          ("collection-state", "init_len 之前的历史与之后的新增消息分段",
           "让读者看到 Response.messages 只切 history[init_len:]，从而理解调用方拿到的不是整段对话")]),

        ("max_turns 与 execute_tools 终止条件",
         "开发者可以限制最多几轮，也可以在模型刚提出工具调用时先看原始 tool_calls 而不真正执行",
         [("flow-chart", "max_turns、execute_tools 与无 tool_calls 的分叉",
           "让读者看到 execute_tools=False 时 break 仍把 tool_calls 留在最后一条消息里，从而理解「拦截」不是「丢弃」"),
          ("matrix-grid", "execute_tools 开关与有无工具调用的四种结果格",
           "让读者看到只有 execute_tools=True 且有调用时才进入函数执行，从而理解测试里 execute_tools=False 为什么能断言函数未被调用"),
          ("curve-plot", "max_turns 从 1 增到多轮时成本与完成度的取舍",
           "让读者看到轮数放大能完成更长链路但每轮都多一次补全调用，从而理解默认值 float('inf') 为什么需要外层 deadline"),
          ("collection-state", "execute_tools=False 时停留在工具调用阶段的计划状态",
           "让读者看到工具调用被留在最后一条消息而不执行，从而理解规划阶段可以先看模型打算做什么再决定是否放行")]),
    ]),

    ("B swarm 上下文与函数调用", [
        ("context_variables 从 schema 隐藏到函数注入",
         "开发者把一个 dict 传进 run，函数签名里写 context_variables 就能拿到它，而模型侧看到的工具 schema 里完全没有这个参数",
         [("step-machine", "上下文从深拷贝、schema 剥离到函数实参的推进",
           "让读者看到 run 先 deepcopy、get_chat_completion 再 pop 属性与 required、handle_tool_calls 最后按 co_varnames 注入，从而理解同一参数对模型隐藏对人可见"),
          ("struct-layout", "工具 schema 里 properties 与 required 被改写的两段",
           "让读者看到 __CTX_VARS_NAME__ 同时从 properties 和 required 移除，从而理解模型不会自己编造这个参数"),
          ("state-diff", "一次工具调用前后 context_variables 的合并差异",
           "让读者看到 result.context_variables.update 只覆盖出现过的键，从而理解局部更新不会抹掉用户传入的其他键"),
          ("flow-chart", "函数是否声明 context_variables 的两条分派路径",
           "让读者看到 co_varnames 检查后才塞进 args，从而理解没有该参数的函数不会被意外传参")]),

        ("instructions 可调用时的上下文注入",
         "开发者可以让提示词函数读取用户姓名等上下文，每次 run 都重新算一次 system 提示，而不是把变量写死在字符串里",
         [("sequence-diagram", "get_chat_completion 求值 instructions 到拼 system 消息的往返",
           "让读者看到 callable 分支把 context_variables 直接传给 instructions，从而理解动态提示词依赖的是运行期值"),
          ("state-diff", "同一个 Agent 在不同 context_variables 下的 system 消息",
           "让读者看到只有首条 system 消息随用户上下文变化、history 不变，从而理解个性化不靠改历史"),
          ("trace-path", "context_variables 从 run 参数流到 instructions 的轨迹",
           "让读者看到 defaultdict(str, context_variables) 先补默认值再求值，从而理解缺键不会抛异常")]),

        ("function_to_json 签名到工具 schema",
         "开发者只要写普通 Python 函数与类型注解，框架就把签名转成 Chat Completions 的 tools 规格，docstring 变成描述",
         [("struct-layout", "type_map 把 Python 类型映到 JSON type 的表",
           "让读者看到 str/int/float/bool/list/dict/None 的固定映射与默认 string，从而理解为什么枚举类型会退化"),
          ("array-segments", "properties 段与 required 段的生成顺序",
           "让读者看到 required 只收没有默认值的参数，从而理解带默认值的 location 为什么模型可以不传"),
          ("flow-chart", "inspect.signature 取值失败与未知注解的两条错误路径",
           "让读者看到 ValueError 与 KeyError 分别来自签名解析和 type_map 查询，从而理解坏函数在开始调用前就被拒")]),

        ("handle_tool_calls 函数映射与参数注入",
         "开发者把函数列表挂在 Agent 上，模型按名字选中其中一个；参数由 JSON 反序列化后按名字传进去",
         [("collection-state", "function_map 按 __name__ 索引的当前函数表",
           "让读者看到同名后定义覆盖前定义，从而理解函数命名冲突不是报错而是替换"),
          ("step-machine", "一次 tool_call 从 name 解析到 raw_result 的推进",
           "让读者看到先 json.loads(arguments) 再注入上下文才调用，从而理解参数错误发生在调用前"),
          ("trace-path", "tool_call.id 从请求到 tool 响应消息的轨迹",
           "让读者看到每条回复消息都带同一个 tool_call_id，从而理解模型能对应哪条调用结果")]),

        ("缺失工具与非法返回的恢复",
         "开发者调用了一个模型臆造的函数名，或函数返回了无法转成字符串的值，循环不会崩而是把错误写回消息或抛明确异常",
         [("flow-chart", "工具名命中、未命中与转换失败的三条出口",
           "让读者看到未命中只追加一条 Error 消息并 continue，从而理解一次幻觉不会终止整轮"),
          ("state-diff", "错误恢复前后 messages 尾部的差异",
           "让读者看到错误消息的 role 仍是 tool 且带原 tool_call_id，从而理解模型下一轮能读懂失败的来源"),
          ("curve-plot", "容错严格度与调试噪音的取舍",
           "让读者看到 debug=True 会打印工具缺失与转换失败细节，从而理解生产环境默认静默的成本")]),

        ("模型调用参数拼装与 model_override",
         "开发者可以给某次 run 临时指定模型，工具存在时还自动带上 parallel_tool_calls，不传工具时 tools 是 None",
         [("struct-layout", "create_params 里 model/messages/tools/tool_choice/stream 的排布",
           "让读者看到 model_override or agent.model 的优先级，从而理解覆盖只作用于本次调用"),
          ("matrix-grid", "有无工具与 parallel_tool_calls 是否下发的组合",
           "让读者看到只有 tools 非空才写 parallel_tool_calls，从而理解空工具列表不会带无意义参数"),
          ("state-diff", "stream=False 与 stream=True 时同一个 create_params 的差异",
           "让读者看到只有 stream 一位不同、其余字段完全一致，从而理解两条执行路径共享参数拼装")]),
    ]),

    ("C swarm 流式、续跑与演进", [
        ("run_and_stream 的增量合并与尾响应",
         "开发者打开 stream=True 后能逐块拿到文本和工具调用片段，循环结束时还会收到一份聚合好的 Response",
         [("step-machine", "delta 从 chunk 到 merge_chunk 再到 message 的推进",
           "让读者看到每块先 json 解析、去掉 role/sender 再合并，从而理解增量片段怎么拼回一条完整消息"),
          ("struct-layout", "message.tool_calls 用 defaultdict 按 index 占位的布局",
           "让读者看到同一个 index 的多段 arguments 字符串被累加到同一槽，从而理解分片参数不会错序"),
          ("sequence-diagram", "start、delta、end 与 response 四类事件的先后",
           "让读者看到 response 事件在 while 结束后才 yield，从而理解聚合结果一定在最后")]),

        ("Response 状态续跑与 REPL 多轮",
         "开发者把上一次的 messages、agent 和 context_variables 再喂给 run，就能接着上一轮继续，不必框架保存会话",
         [("state-diff", "两次 run 之间 Response 三字段的交接",
           "让读者看到 simple_loop_no_helpers 把 response.messages/agent 直接赋回循环变量，从而理解「无状态」是调用方持有状态"),
          ("step-machine", "run_demo_loop 从输入、run 到 messages.extend 的推进",
           "让读者看到每轮都 append 用户消息再 extend 响应消息，从而理解历史为什么不会丢"),
          ("trace-path", "Response 从 swarm/types.py 到 repl.py 的轨迹",
           "让读者看到 Response 只是 pydantic 容器、repl 自己负责打印和续传，从而理解框架边界在哪里"),
          ("tree-ops", "REPL 把 Response 接回下一轮的闭环（状态流转）",
           "让读者看到 messages.extend 与 agent 赋值形成一条自环边，从而理解多轮循环没有隐藏的会话树"),
          ("graph-relate", "Agent、Response、messages 与 context_variables 的指向",
           "让读者看到 Response.agent 指下一次起始 Agent、context_variables 指同一份字典的更新版，从而理解续跑需要三件东西一起带")]),

        ("弃用演进：Swarm 到 OpenAI Agents SDK",
         "读者能从 Swarm 的 README 提示出发，知道生产用法应迁到 OpenAI Agents SDK，并把这里的机制当作教材而不是新项目",
         [("timeline-gantt", "Swarm 实验项目到 Agents SDK 接班的时间线",
           "让读者看到 README 顶部已声明 replaced（已被取代），从而理解本清单为什么把它并入而不是另起一个项目"),
          ("arch-layers", "Swarm 原语层与官方 SDK 机制清单的对应层",
           "让读者看到 Agent/handoff/run 循环在两边都有概念对应但实现不同，从而理解交叉引用不能当同构代码读"),
          ("state-diff", "Swarm 的 Response 续跑与官方 SDK 会话状态的差异",
           "让读者看到前者由调用方回灌三字段、后者由会话模块持有，从而理解迁移时状态归属会变")]),
    ]),

    ("D agents 容器、路由与消息", [
        ("agent 容器：AgentApplication 与 TurnState",
         "开发者构造一个 AgentApplication 并挂上存储、适配器与授权，就得到一个能跨渠道收消息的 agent 容器",
         [("arch-layers", "AgentApplication、CloudAdapter、TurnState 与存储的分层",
           "让读者看到 agent 本体只管路由与状态、网络与鉴权交给适配器，从而理解换渠道不改业务逻辑"),
          ("struct-layout", "AgentApplication 构造参数里的 storage/adapter/authorization",
           "让读者看到 quickstart 把 MemoryStorage 与 MsalConnectionManager 一起传入，从而理解容器是拼装而不是继承"),
          ("graph-relate", "TurnContext、TurnState 与 activity 的拥有关系",
           "让读者看到每个 handler 同时拿到上下文与状态，从而理解消息和状态为什么分开传"),
          ("matrix-grid", "Python 与 TypeScript quickstart 的同构 API 格",
           "让读者看到 AgentApplication/TurnState/MemoryStorage 在两边同名，从而理解跨语言示例可以对照读")]),

        ("装饰器与谓词路由注册",
         "开发者用 message 正则、activity 类型、conversation_update 或 add_route 注册处理器，按事件类型分发",
         [("flow-chart", "message、activity、conversation_update 三条注册分支",
           "让读者看到 quickstart 用 re.compile('^hello$') 与 activity('message') 并存，从而理解精确匹配与通用兜底可以叠加"),
          ("matrix-grid", "路由类型 × 触发条件的分派表",
           "让读者看到 invoke 路由走 add_route 且带 is_invoke=True，从而理解反馈卡片为什么不当普通消息处理"),
          ("trace-path", "一条 activity 从适配器到装饰器的轨迹",
           "让读者看到 context.activity.text 是路由后的入口，从而理解处理器不需要自己解析协议"),
          ("state-diff", "注册顺序调整前后 hello 与通用 message 的命中",
           "让读者看到通用 message 要放在精确路由之后，从而理解注释里 MUST BE AFTER 的原因")]),

        ("TurnContext 消息发送与 activity 字段",
         "开发者读 context.activity 的 text、from_property、mentions 等字段，再用 send_activity 回一条消息",
         [("struct-layout", "activity 中 text/serviceUrl/conversation 等字段的用途",
           "让读者看到提醒器把 conversation.id 切开分号作为存储键，从而理解会话 id 里还编码了其他信息"),
          ("sequence-diagram", "入站 activity 到 send_activity 回包的往返",
           "让读者看到处理器只通过 context 发送、不直接拿 socket，从而理解多渠道一致性由适配器保证"),
          ("graph-relate", "Activity、ChannelAccount 与 targeted payload 的关系",
           "让读者看到 from/recipient 决定定向消息的可见者，从而理解「只有你能看到」不是客户端过滤")]),

        ("streaming_response 分块与标记",
         "开发者一边等模型输出一边 queue_text_chunk，还能设置反馈回路、AI 生成标记和敏感度标签",
         [("step-machine", "set_* 标记、informative_update、text_chunk、end_stream 的推进",
           "让读者看到标记必须在流开始前设置、end_stream 放在 finally，从而理解异常时也能收尾"),
          ("collection-state", "一次流式回复里的文本块与信息块队列",
           "让读者看到两类 update 都进同一个 streaming_response，从而理解提示语与正文按入队顺序呈现"),
          ("state-diff", "正常结束与异常取消时 streaming_response 的差异",
           "让读者看到异常分支也 queue 一句错误文本再 end_stream，从而理解客户端不会卡在半截回复")]),

        ("invoke 反馈路由与回包",
         "开发者处理卡片按钮或反馈提交时回一个 InvokeResponse(status=200)，再补一条确认文字",
         [("sequence-diagram", "invoke 请求、谓词命中、回包与确认文字的往返",
           "让读者看到 is_feedback_invoke 先判 name 再判 actionName，从而理解反馈不会误入普通消息"),
          ("struct-layout", "invoke_response 的 status 与 value 字段",
           "让读者看到 InvokeResponse 只带 status 而不带正文，从而理解确认文字必须另发一条 activity"),
          ("flow-chart", "feedback 与 adaptiveCard/action 两条 invoke 分叉",
           "让读者看到 card_actions 按 data.action 查表，从而理解新增卡片按钮不必改路由框架")]),
    ]),

    ("E agents 状态、记忆与主动触达", [
        ("MemoryStorage 与 version-3 状态契约",
         "开发者把会话状态按语言与样例名存进 memory 或 Blob 等存储后端（这就是 agent 的记忆），写成 lock 文件；不完整或版本不对的状态直接拒绝，replay 旧 plan 不会污染当前状态",
         [("struct-layout", "version-3 状态信封的必填字段",
           "让读者看到 version/upstreamCommit/sourceTree/inputDigest/outputDigest/componentDigests 齐备才通过，从而理解旧状态不会被当成已验证结果"),
          ("matrix-grid", "version 1/2/3 状态的信任级别格",
           "让读者看到旧状态只作为历史来源、不作为验证输出，从而理解升级不会把旧格式误判为可信"),
          ("flow-chart", "readState 校验失败与 createState 前置条件的分叉",
           "让读者看到 createState 要求 validation.passed 才能写，从而理解没验证过的输出进不了状态文件")]),

        ("VersionedBlobStorage 乐观写入",
         "开发者把会话状态放到 Blob，多副本同时写时靠 ETag 让落后者失败，而不是静默覆盖",
         [("step-machine", "读 ETag、写 IfNotModified、回写新 ETag 的推进",
           "让读者看到 _read_item 把 etag 挂在 StoreItem 上、_write_item 用 MatchConditions 发出，从而理解并发冲突在存储层就暴露"),
          ("state-diff", "冲突写前后 blob 与 item._blob_etag 的差异",
           "让读者看到成功后才更新本地 ETag，从而理解重试要用新版本而不是旧版本"),
          ("curve-plot", "并发度与写冲突概率的取舍",
           "让读者看到并发 replica 越多 IfNotModified 命中失败越频繁，从而理解重放整轮会重复渠道回复的风险")]),

        ("issue_capture 阶段状态机与保存顺序",
         "开发者用一个纯函数驱动「摘要→影响→完成」三段式信息收集，并先把状态持久化再回确认消息",
         [("step-machine", "summary、impact、complete 三阶段的推进",
           "让读者看到只有合法 impact 才进 complete、重复输入停在 complete，从而理解状态机不会倒退"),
          ("state-diff", "一次 advance_issue_capture 前后 state 与 reply 的变化",
           "让读者看到返回的是新 dict 而不是原地改，从而理解状态写入点由调用方控制"),
          ("sequence-diagram", "state.set_value、state.save 与 send_activity 的先后",
           "让读者看到 save 在 send 之前，从而理解崩溃后重放不会造成重复渠道回复"),
          ("flow-chart", "空输入、非法 impact 与版本不符的拒绝路径",
           "让读者看到 version != 1 直接抛 ValueError、空输入只回提示不改阶段，从而理解坏输入不会污染状态")]),

        ("ReminderScheduler 定时、取消与主动续话",
         "开发者让 agent 记住一个稍后要发的提醒，到点后从原会话上下文重新进入通道，把消息发给指定用户",
         [("step-machine", "parse_reminder、schedule_reminder、continue_conversation 的推进",
           "让读者看到 reminder 先入 state.reminders 再排定时器，从而理解取消能在触发前生效"),
          ("collection-state", "AgentState 里 reminders/cancellations/tasks 三个集合",
           "让读者看到 task 结束回调会同时清掉两个集合，从而理解已完成的定时器不会永久占位"),
          ("sequence-diagram", "定时到期后适配器重新进入会话的往返",
           "让读者看到 continue_conversation 用保存的 service_url 与 conversation_id，从而理解主动消息不需要用户再发一句"),
          ("state-diff", "成功发送与发送失败时 reminders 表项的差异",
           "让读者看到 finally 里 pop 掉表项，从而理解失败也不会留下幽灵提醒")]),

        ("targeted messages 与定向命令",
         "开发者把卡片与文字包成只有被 @ 的用户可见的定向消息，并让按钮回调走同一套命令路由",
         [("struct-layout", "targeted payload 里 entities 与 suggestedActions 的排布",
           "让读者看到 AIGeneratedContent 实体与命令建议并列，从而理解通道元数据与交互提示是两层"),
          ("flow-chart", "slash 命令、卡片 action 与 invoke 三条入口的合流",
           "让读者看到三条路径最后都进 route_command，从而理解命令逻辑只写一遍"),
          ("matrix-grid", "_remind @某人 与 remind me 的目标接收人格",
           "让读者看到 mention 决定 target_id、SELF_PATTERN 决定 for_self，从而理解谁收到提醒是可判定的")]),
    ]),

    ("F agents 工具、验证与配置护栏", [
        ("外部工具框架接入",
         "开发者把 Semantic Kernel 插件、LangChain 工具或 Azure 模型客户端挂到同一个 agent 上，模型负责挑工具、示例负责渲染结果",
         [("arch-layers", "agent 处理器、工具框架与渠道渲染的分层",
           "让读者看到 weatherAgent 把 Zod schema 校验放在工具返回之前，从而理解坏结果不会流到卡片构造"),
          ("step-machine", "追问、调工具、校验、出卡片的推进",
           "让读者看到 maximumHistoryMessages 限制历史长度，从而理解长对话不会无限增长提示词"),
          ("matrix-grid", "Python pydantic 与 TypeScript Zod 的校验格",
           "让读者看到两边都要求 version 1.5 与 MSN 动作，从而理解跨语言示例共享同一份契约")]),

        ("生产配置校验与身份选择",
         "开发者用同一份环境变量在开发与生产间切换；生产必须走托管身份并校验策略，缺一项就启动失败",
         [("flow-chart", "production 开关下 client_secret 与 managed identity 的分叉",
           "让读者看到生产分支禁止 connection string 与 secret，从而理解凭证不会悄悄回退到弱模式"),
          ("struct-layout", "expected_policy 里六项生产策略的键与值",
           "让读者看到 AUTHTYPE/VALIDATE_ISSUER/OutboundHostValidator 等逐一比对，从而理解配置漂移在启动时被抓住"),
          ("state-diff", "开发与生产两份 AppConfig 的差异",
           "让读者看到生产要求 https Blob URL 与 UUID 格式的租户号，从而理解本地 Azurite 配置不能直接上生产")]),

        ("teams-sample-sync 的计划冻结与写权限护栏",
         "自动化任务先生成迁移计划并哈希冻结，之后才开写权限；执行完必须交出自审，验证不通过就停在失败状态；实现阶段靠 skills 提供领域规范",
         [("step-machine", "计划哈希、setWriteAccess、自审、验证的推进",
           "让读者看到冻结计划之后才开写权限，从而理解实现阶段不能临时改目标"),
          ("graph-relate", "agent-runner、sync-session、state 与 validate 的依赖",
           "让读者看到 runMigrationSession 同时握着 session 与 validate 回调，从而理解写权限与验证结果必须由同一层裁决"),
          ("flow-chart", "deadline、缺 Self-audit 与 outcome 不一致的失败出口",
           "让读者看到三种失败各自关写权限或抛 SyncError，从而理解卡住的会话不会继续改文件"),
          ("collection-state", "permissionFor 允许与拒绝的请求种类集合",
           "让读者看到 read 只放行仓内真实路径、write 只在写权限开启且限于样例根，从而理解工具调用被沙箱约束")]),

        ("遥测：追踪、指标与日志",
         "开发者把对话轮次接入 OpenTelemetry，给每轮开 span、统计成功失败并导出到 OTLP",
         [("arch-layers", "instrumentation、agent 与 provider 的分层",
           "让读者看到 configure_otel_providers 在应用创建前装好插桩，从而理解入站请求不会漏掉首轮"),
          ("collection-state", "tracer、counter、histogram 与日志处理器四个出口",
           "让读者看到 turns.add 与 failed_span 分别记成功与失败，从而理解失败轮次不会伪装成成功"),
          ("trace-path", "一次 message 从 span 开启到异常标记的轨迹",
           "让读者看到 except 里调 telemetry.failure 再抛，从而理解上层错误处理器还能补发友好消息")]),

        ("配置 schema 预览与边界",
         "开发者可以拿 JSON Schema 校验配置文件结构，但校验通过不代表运行时支持某个字段或鉴权方式",
         [("matrix-grid", "结构合法与运行时支持的组合格",
           "让读者看到 settings 允许未知扩展字段、但 schema 不保证 SDK 认得它，从而理解「校验通过」不等于「能连上」"),
          ("arch-layers", "schema 预览层与三个语言 SDK 的关系",
           "让读者看到 schema 只定义 camelCase 文档结构，从而理解它不替代任何语言的加载器"),
          ("flow-chart", "connections 与 connectionsMap 至少一个存在的准入分支",
           "让读者看到两者可各自为空但不能同时缺失，从而理解最小合法配置为什么必须带连接信息")]),
    ]),
]


def totals() -> dict:
    """按页型逐节累加字数：标准页 4,500 字，深页 6,800 字。"""
    pages = len([1 for _, items in GROUPS for _ in items])
    deep = len(DEEP)
    std = pages - deep
    figs = sum(len(figs) for _, items in GROUPS for _, _, figs in items)
    return {
        "pages": pages,
        "deep": deep,
        "std": std,
        "figs": figs,
        "words": deep * 6800 + std * 4500,
    }
