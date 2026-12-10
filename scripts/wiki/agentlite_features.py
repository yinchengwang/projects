# -*- coding: utf-8 -*-
"""agentlite 的特性清单与图规划（wiki v2）。

**这份文件与 agents / swarm 同域但不共用任何条目**：能复用的只有颗粒度判据
和 17 类骨架。agentlite 既不是微软 agents 仓的规范/插件生态，也不是 swarm 的
function-calling handoff 循环，更不是 typechat 的 schema→校验翻译器。它是一个
约 1,815 行的 Python 研究型 Agent 框架：核心是一条「任务包 → 动作链 → 观察」
的 while 循环，动作由 BaseAction 注册，内置 Think/Plan/Finish 三种内省动作，
短期记忆按 task_id 存 (action, observation) 链，prompt 由 BasePromptGen 按
PROMPT_TOKENS 分段拼装，ManagerAgent 继承 BaseAgent 并把成员名字当成可调用
的 action。卡点集中在动作字符串解析、完成状态跃迁、记忆键冲突、prompt 分段、
经理的递归委派，以及 LLM 后端分派这几处。

源码锚点（实测自 D:\\opensource-repos\\ai-agent\\agentlite，core 共 1,815 行 / 30 文件）：
  agentlite/agents/ABCAgent.py          47 行 —— 名字校验与 name_join_time id
  agentlite/agents/BaseAgent.py        276 行 —— 装配、主循环、解析、forward
  agentlite/agents/ManagerAgent.py     187 行 —— team、双通道解析与递归委派
  agentlite/agents/agent_utils.py       55 行 —— parse_action / act_match / 常量
  agentlite/actions/BaseAction.py       40 行 —— action_name/desc/params_doc
  agentlite/actions/InnerActions.py     56 行 —— Think / Plan / Finish
  agentlite/actions/__init__.py          7 行 —— 三个单例动作与 INNER_ACTIONS
  agentlite/commons/AgentAct.py         18 行 —— pydantic AgentAct 与 ActObsChainType
  agentlite/commons/TaskPackage.py      18 行 —— pydantic 任务包与默认字段
  agentlite/memory/AgentSTMemory.py     39 行 —— 抽象接口与 DictAgentSTMemory
  agentlite/memory/memory_utils.py       2 行 —— task / act_obs 两个键常量
  agentlite/agent_prompts/BasePrompt.py 251 行 —— 示例集合与两类 action_prompt
  agentlite/agent_prompts/prompt_utils.py 90 行 —— PROMPT_TOKENS 与格式函数
  agentlite/llm/LLMConfig.py            18 行 —— 配置默认值与字典合并
  agentlite/llm/agent_llms.py          124 行 —— 四种 LLM 类与后端分派
  agentlite/logging/base.py             44 行 —— 八个日志钩子
  agentlite/logging/terminal_logger.py  87 行 —— 着色、TLDR 截断、调试开关
  agentlite/logging/streamlit_logger.py 65 行 —— UILogger 的会话落点
  benchmark/hotpotqa/hotpotagents.py   346 行 —— 四种 reasoning_type 的示例构造
  以上为机制落点；全仓 .py 实测 70 文件，scan_repo 口径计入 1,815 行（T0-微）。

**README 与源码的出入**：README 把 xLAM 列在 News 里，源码实际只在
app/pages/Philosophers.py 留了一段被注释掉的 xlam_v2 配置，库本身没有 xLAM
后端；README 说的 UI Supporting 在源码里是 app/Homepage.py + app/pages/
Philosophers.py + UILogger 三者，确实存在，但 streamlit 依赖在 requirements.txt
里是被注释掉的，属于「按需解注释」能力。本清单只对源码可见的机制成页。
另一个源码自身的坑：ManagerAgent.create_TP 传的是 task_creator/task_executor，
而 TaskPackage 只声明 creator/executor 字段，pydantic 2 实测这两个值被忽略，
委派出来的任务包创建者与执行者仍是空串——清单里按源码实际而不是按意图写。

**与同域前序项目的对照**：
  - swarm 的 core.py 以 context_variables 贯穿全程，靠 tool_calls 切 active_agent；
    agentlite 没有上下文变量，也没有 handoff，成员切换是把成员名字塞进 action
    doc、再由 ManagerAgent.forward 同步递归调用，返回值就是 observation。
  - 微软 agents 仓是规范、插件与 samples 的集合，不是这里的 Python 运行时；
    它的 ActivityHandler / CopilotStudio 词在这里一律禁用。
  - typechat 做的是自然语言到 schema 的校验修复循环；agentlite 的 parse_action
    只做一层正则加 json.loads，没有 schema 校验，也没有重试修复。
  - 可复用的只有图的形状：swarm 的 handoff ≈ 这里 manager 的成员递归调用
    （sequence-diagram）；typechat 的校验循环 ≈ 这里 PARSE_FLAG 失败兜底
    （flow-chart）。agentlite 自己的 action / chain / memory 不是串词。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字（跨多文件、
多次状态跃迁、失败模式多），不看挂几张图。这里只把五条真正跨文件、带状态
跃迁、失败模式明确的机制链标成深页；内置动作、reasoning_type 组合与 LLM 分派
实现很浅（一个函数或几个数据类），按标准页写就够，不硬凑深页。
"""
# 深页白名单：跨多个文件、多次状态跃迁、失败模式真的多的机制链。
DEEP = {
    "assign→execute→respond 三步主循环",
    "parse_action 的正则、JSON 与 PARSE_FLAG",
    "DictAgentSTMemory 的两级字典结构",
    "action_prompt 的分段组装顺序",
    "成员调用的 create_TP、Task 参数与递归",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A Agent 身份与主循环", [
        ("ABCAgent 的身份、名字校验与 id 生成",
         "开发者给 agent 起一个单词名字和角色描述，框架自动拼出带时间戳的唯一 id，名字里有空格会直接断言失败",
         [("struct-layout", "ABCAgent 四个实例字段的声明顺序",
           "让读者看到 name/role/join_time/id 按构造顺序赋值、id 由 f-string 拼出，从而理解为什么同名 agent 也不会撞 id"),
          ("flow-chart", "name_checking 对空白字符的三条判定分支",
           "让读者看到空格、换行、制表符逐一被扫，从而理解为什么 prompt 里出现的名字必须是不带空白的单词"),
          ("state-diff", "构造前后 agent 实例字段的差异",
           "让读者看到只有 name/role 来自入参、其余字段由框架补齐，从而理解开发者自定义 agent 时需要传什么")]),

        ("TaskPackage 的字段契约与默认值陷阱",
         "开发者把一个任务包交给 agent，框架拿 instruction 当任务文本，但构造时传入的创建者与执行者关键字会被忽略，字段仍保持默认值",
         [("struct-layout", "TaskPackage 八个字段的默认值与类型",
           "让读者看到 completion 默认 active、answer 默认空串、priority 默认 5，从而理解任务包不需要填完所有字段也能进主循环"),
          ("state-diff", "两次构造任务包时 task_id 与 timestamp 的默认行为",
           "让读者看到默认值在类定义时求值一次而不是每次构造重算，从而理解不显式传 id 时多个任务会共用同一个记忆键"),
          ("flow-chart", "传入 task_creator/task_executor 与字段取值的分叉",
           "让读者看到模型只声明 creator/executor 两个字段、传入 task_ 前缀的关键字会被 pydantic 忽略，从而理解经理委派后 executor 仍是空串"),
          ("trace-path", "instruction 到 completion 再到 answer 的字段轨迹",
           "让读者看到只有 Finish 动作会同时写 answer 与 completion，从而理解任务包的状态不是调用方手改的")]),

        ("BaseAgent 的装配顺序与依赖注入",
         "开发者把 llm、actions、角色、约束和日志器交给 BaseAgent，框架补齐提示词生成器、短期记忆和内置动作",
         [("arch-layers", "调用方、Agent、prompt/memory/llm/log 五个依赖层",
           "让读者看到 agent 只通过构造参数拿依赖、不自己 import 具体实现，从而理解换 LLM 或换日志器不需要改主循环"),
          ("graph-relate", "BaseAgent 到 prompt_gen、short_term_memory 与 actions 的持有关系",
           "让读者看到 prompt_gen 与 memory 都在 __init__ 里创建、actions 来自入参，从而理解哪些状态跨任务复用"),
          ("step-machine", "__init__ 中 prompt_gen→memory→inner actions 的推进",
           "让读者看到 __add_inner_actions__ 放在最后并把 actions 去重，从而理解内置动作和自定义动作如何合成同一列表")]),

        ("assign→execute→respond 三步主循环",
         "开发者调用一次 agent(task)，框架把任务登记进记忆、反复选动作执行直到完成或触顶，最后只返回答案文本",
         [("sequence-diagram", "receive_task、assign、execute、respond 的调用往返",
           "让读者看到 __call__ 只做四步转发、真正的状态变化都在 execute 里，从而理解日志器为什么能贯穿全过程"),
          ("flow-chart", "completion 为 active 且未达 max_exec_steps 的循环判定",
           "让读者看到两个条件任一不满足就退出、step_size 每轮加一，从而理解 agent 不会无限调用 LLM"),
          ("timeline-gantt", "多轮里 prompt、LLM、action、observe 四段时间重叠",
           "让读者看到每轮都串行走完四段、下一轮才取新动作链，从而理解短任务为什么比长任务便宜"),
          ("state-diff", "一次 __call__ 前后任务包与记忆的变化",
           "让读者看到 task_pool 增加一条、记忆里从无动作链到有若干 (动作,观察)，从而理解返回值之外的副作用落在哪里")]),

        ("完成任务判定与未完成任务回话",
         "调用方拿到的字符串在任务完成时是 answer，没完成时是一句固定的拒绝话术，不会拿到半截推理过程",
         [("matrix-grid", "completion 取值与 respond 返回内容的对应关系",
           "让读者看到只有 completed 返回 answer、其余都返回 not_completed，从而理解为什么未完成时不暴露中间结果"),
          ("state-diff", "触顶退出与 Finish 退出两种路径的字段差异",
           "让读者看到两者 completion 不同、answer 是否为空也不同，从而理解 max_exec_steps 不是一种成功"),
          ("flow-chart", "respond 里 completion 字符串匹配的分支",
           "让读者看到判断只认 completed 一个值，从而理解自定义 completion 字符串不会被视为完成")]),
    ]),

    ("B 动作空间与执行", [
        ("BaseAction 的三要素与可调用契约",
         "开发者继承 BaseAction 并给一个动作名、一段描述和参数文档，LLM 就能读懂它并在运行时用参数调用它",
         [("struct-layout", "BaseAction 的 action_name/action_desc/params_doc 三字段",
           "让读者看到三个属性都由构造参数直接赋值、__call__ 留空抛异常，从而理解子类必须同时补属性和调用体"),
          ("graph-relate", "动作对象、Agent.actions 列表与 prompt 文档三者的指向",
           "让读者看到同一对象既参与派发又被渲染进 action_doc，从而理解改描述只影响 LLM 选择而不影响执行"),
          ("flow-chart", "__get_kwargs__ 用 signature 读取调用签名的路径",
           "让读者看到参数签名来自 __call__ 而不是 params_doc，从而理解文档和签名必须人工保持一致")]),

        ("Think/Plan/Finish 三种内置动作与 OK 观察",
         "开发者不写任何工具就能让 agent 先思考或规划再结束，思考类动作只回一句 OK，结束类动作把参数当答案",
         [("matrix-grid", "三种内置动作的 action_name 与返回值对照格",
           "让读者看到 Think/Plan 都回 DEF_INNER_ACT_OBS、Finish 回传入的 response，从而理解哪种动作会改变任务状态"),
          ("state-diff", "一次 Think 与一次 Finish 前后任务包字段的变化",
           "让读者看到 Think 只留下观察、Finish 同时写 answer 与 completion，从而理解推理动作不负责交付答案"),
          ("sequence-diagram", "内置动作单例从 actions/__init__ 到 Agent.actions 的流转",
           "让读者看到 ThinkAct 等三个实例在包导入时创建、随后被拼进每个 agent，从而理解内置动作是共享单例")]),

        ("reasoning_type 四种组合的动作集合",
         "开发者选 react、act、planact 或 planreact，框架据此为 planner（规划器）和思考动作决定是否进入动作空间",
         [("matrix-grid", "四种 reasoning_type 与 Think/Plan/Finish 的勾选表",
           "让读者看到 act 只留 Finish、planact 加 Plan、react 加 Think、planreact 三者全开，从而理解这是动作集合而不是执行器分支"),
          ("collection-state", "__add_inner_actions__ 执行前的 actions 列表快照",
           "让读者看到列表先由调用方传入、再追加内置动作、最后 list(set()) 去重，从而理解重复动作不会在 prompt 里出现两次"),
          ("flow-chart", "未知 reasoning_type 走 Warning 分支的兜底",
           "让读者看到非法值只警告并检查 Finish 是否存在，从而理解拼错字符串不会立刻报错但可能让任务永不完成")]),

        ("parse_action 的正则、JSON 与 PARSE_FLAG",
         "开发者看到 LLM 输出的 Action:Name[{...}] 文本后，框架把它拆成可执行的动作名和参数字典，解析失败会带上标志位",
         [("flow-chart", "parse_action 从 strip 到正则匹配再到 json.loads 的分支",
           "让读者看到先去掉首尾标点再匹配 ^(\\w+)\\[(.+)\\]$，从而理解多余冒号或句号为什么不会破坏解析"),
          ("trace-path", "一条合法动作串变成 name 与 params 的轨迹",
           "让读者看到正则分组先切名字再切参数、参数交给 json.loads，从而理解参数必须是合法 JSON 而不是 Python 字面量"),
          ("state-diff", "JSON 失败与正则失败两条路径的返回值差异",
           "让读者看到两条失败路径都把原串当名字返回、PARSE_FLAG 置 False，而 __action_parser__ 从不读这个标志，从而理解解析成败最终靠 act_match 按名字兜底")]),

        ("act_match 精确匹配与未命中兜底",
         "框架用动作名在可用动作里找对应实现，找不到就回一句错误提示而不是抛异常中断整个执行",
         [("flow-chart", "action_name 相等与不等的两条出口",
           "让读者看到这里只做字符串相等判断、注释里的模糊匹配尚未实现，从而理解大小写不同就会被当成未命中"),
          ("matrix-grid", "动作名命中、成员名命中与两者都不命中的结果格",
           "让读者看到 BaseAgent 只认动作、ManagerAgent 先认成员再认动作，从而理解同一种输出在不同 agent 里含义不同"),
          ("state-diff", "未命中时 observation 与 completion 的取值",
           "让读者看到未命中只返回 ACION_NOT_FOUND_MESS、completion 仍是 active，从而理解一次错误调用会消耗一步执行预算")]),

        ("forward 派发与 Finish 的状态跃迁",
         "框架把解析出的动作真正调用一遍，拿到 observation，遇到 Finish 时顺手把任务标记为完成并写入答案",
         [("sequence-diagram", "动作循环、act_match、调用与写回的往返",
           "让读者看到 act_found_flag 先置位再调用 action(**params)，从而理解动作函数拿到的就是 LLM 生成的关键字参数"),
          ("step-machine", "从 active 到 completed 的状态推进",
           "让读者看到只有 agent_act.name 等于 FinishAct.action_name 才写字段，从而理解手写 Finish 字符串之外的别名不会触发完成"),
          ("state-diff", "一次普通动作与一次 Finish 的字段差异",
           "让读者看到普通动作只影响 observation、Finish 才影响 answer 与 completion，从而理解短期记忆里两种观察的语义不同")]),
    ]),

    ("C 短期记忆与动作链", [
        ("DictAgentSTMemory 的两级字典结构",
         "框架为每个任务单独保存一条记录和一串动作观察，下一轮 LLM 调用前把这条链原样回放给模型",
         [("struct-layout", "memory 字典、task_id 键与内层两个键的排布",
           "让读者看到外层按 task_id 索引、内层只有 task 与 act_obs 两个键，从而理解记忆不是按 agent 全局拼接的"),
          ("graph-relate", "TaskPackage、AgentAct 与 (动作,观察) 元组的引用关系",
           "让读者看到 act_obs 里存的是对象引用而不是字符串快照，从而理解后续改任务字段会影响记忆里的同一对象"),
          ("space-scale", "多任务并存时每个 task_id 占用的记忆份额",
           "让读者看到每个任务独立占一个字典槽、链越长槽越大，从而理解长期任务会让 prompt 越来越长")]),

        ("add_new_task 与 add_act_obs 的写入路径",
         "开发者把任务交给 agent 时框架先建槽，之后每执行一步就往槽里追加一条 (动作,观察) 记录",
         [("step-machine", "assign 触发 add_new_task 再触发 add_act_obs 的推进",
           "让读者看到先建槽再追加，从而理解没经过 assign 直接 execute 会因为找不到槽而报错"),
          ("array-segments", "act_obs 列表里元组按轮次连续追加的布局",
           "让读者看到列表只 append 不覆盖、每项固定是 (AgentAct, str)，从而理解历史顺序就是执行顺序"),
          ("state-diff", "一步执行前后内存字典的差异",
           "让读者看到只有 act_obs 列表变长、task 指针不变，从而理解记忆写入不会复制任务包")]),

        ("get_action_chain 回放与 prompt 注入",
         "框架在每轮选动作前取出该任务的整条历史，交给提示词生成器渲染成 Observation 行",
         [("trace-path", "从 memory 取链到 prompt 的 [Execution] 段的路径",
           "让读者看到 action_chain 不经过加工直接传给 prompt_gen，从而理解历史格式完全由 action_chain_format 决定"),
          ("sequence-diagram", "execute、get_action_chain 与 llm_layer 的往返",
           "让读者看到每轮都重新取一次链、不是只在开始时取，从而理解新观察能在下一轮立刻影响决策"),
          ("collection-state", "某一时刻任务槽里已积累的动作观察条目",
           "让读者看到列表按 append 顺序排列、没有截断逻辑，从而理解超过 LLM 上下文长度时框架不会自动裁剪")]),

        ("add_example 的少样本沉淀与索引读取",
         "开发者把一段成功的动作观察链注册成示例，框架把它渲染进后续 prompt 教模型按同样格式输出",
         [("collection-state", "examples 字典按 example_type 分桶的当前内容",
           "让读者看到每个类型一个列表、默认键是 action，从而理解不同示例类型不会互相污染"),
          ("graph-relate", "add_example、task_chain_format 与 prompt_gen 的指向",
           "让读者看到入参先经 task_chain_format 变成文本再存，从而理解示例和实时历史用同一种渲染格式"),
          ("flow-chart", "有 example 入参与无 example 时的 prompt 分支",
           "让读者看到传入 example 就跳过自存示例、否则取 __get_examples__，从而理解两个来源的优先级")]),
    ]),

    ("D 提示词生成与协议", [
        ("action_prompt 的分段组装顺序",
         "框架把指令、角色、约束、动作文档、示例、执行历史和 Action: 尾巴拼成一段文本，交给 LLM 续写",
         [("array-segments", "action_prompt 七段文本的拼接顺序",
           "让读者看到 instruction 在最前、Action: 在最后，从而理解模型为什么知道该接着写动作而不是解释"),
          ("step-machine", "从空串到完整 prompt 的逐步追加",
           "让读者看到每步只 += 一段、示例存在与否改变中间一段，从而理解调试 prompt 时该从哪段查起"),
          ("graph-relate", "BasePromptGen、ManagerPromptGen 与 prompt_utils 的调用关系",
           "让读者看到两类生成器共用 __act_doc_prompt__ 与 task_chain_format，从而理解经理 prompt 的差异集中在 team 段")]),

        ("PROMPT_TOKENS 分隔符与 [Execution] 尾部",
         "开发者读日志时能通过 [Role]、[Action_Doc]、[Team_Doc]、[Execution] 这些标记快速定位模型看到的是哪一段",
         [("struct-layout", "PROMPT_TOKENS 八组 begin/end 标记的排布",
           "让读者看到每组标记都是成对字符串常量，从而理解标记本身不参与模型语义只是视觉分隔"),
          ("trace-path", "一段 prompt 里各标记的出现的先后轨迹",
           "让读者看到 [Execution] 总在 [Example] 之后、Action: 之前，从而理解历史先于续写位置"),
          ("state-diff", "有无 team 段时 prompt 标记集合的差异",
           "让读者看到只有 ManagerPromptGen 多出 [Team_Doc]，从而理解角色段和动作段在两类生成器里是一致的")]),

        ("action_format 的 Action:Name[{json}] 协议",
         "框架用同一个格式化函数把动作变成模型能模仿的字符串，输出侧再用同样的形状解析回来",
         [("array-segments", "一条动作串的名字段、括号段与 JSON 段",
           "让读者看到 action_trigger 决定前面是否带 Action:，从而理解示例渲染与解析正则为什么要求方括号紧贴名字"),
          ("flow-chart", "action_trigger 为真与为假的两条渲染分支",
           "让读者看到关闭触发器只去掉前缀、其余不变，从而理解协议形状不随触发器改变"),
          ("state-diff", "格式化前后 AgentAct 对象与字符串的差异",
           "让读者看到 params 经 json.dumps 变成文本、desc 不出现在串里，从而理解描述只用于 prompt 文档")]),

        ("params_doc 与 format_act_params_example 的 KeyError",
         "开发者给动作写参数说明后，框架自动生成一条调用示例；忘了写就会在构造 prompt 时直接抛 KeyError",
         [("flow-chart", "params_doc 为空与非空的两条分支",
           "让读者看到空字典直接 raise KeyError、非空才构建 AgentAct，从而理解错误发生在选动作之前而不是执行时"),
          ("struct-layout", "params_doc 字典到 AgentAct.params 再到 JSON 串的映射",
           "让读者看到参数说明被当成示例参数值而非 schema，从而理解示例里的值只是占位不是真实输入"),
          ("matrix-grid", "有无 action doc 与有无 params_doc 的四种组合结果",
           "让读者看到只有两者都齐才能生成格式示例，从而理解内置动作为什么都自带 params_doc")]),

        ("task_chain_format 与 action_chain_format 的历史渲染",
         "框架把任务指令和每一轮动作观察都转成固定行文本，模型看到的历史和开发者写的示例长得完全一样",
         [("array-segments", "历史文本里 Task 行与若干 Observation 行的分段",
           "让读者看到 task_chain_format 先写 Task 行再接动作链，从而理解模型从哪里读当前任务"),
          ("trace-path", "一条 (动作,观察) 元组变成两行文本的轨迹",
           "让读者看到 action_format 产出动作行、Observation 行紧随其后，从而理解解析出的字符串能被再次解析"),
          ("state-diff", "渲染前后内存对象与文本的差异",
           "让读者看到对象里的 desc 字段在文本中消失，从而理解历史回放不携带动作说明")]),
    ]),

    ("E 多智能体编排", [
        ("ManagerAgent 的继承与 team 装配",
         "开发者把若干普通 agent 交给 ManagerAgent，经理像普通 agent 一样被调用，但动作空间里多了成员名字",
         [("arch-layers", "调用方、ManagerAgent、team 成员与底层 BaseAgent 的分层",
           "让读者看到经理继承普通 agent 的全部方法、只替换 prompt_gen 与 team，从而理解复用边界在哪里"),
          ("graph-relate", "team 列表、LaborAgent 与 BaseAgent 实例的持有关系",
           "让读者看到 team 里放的是 agent 实例而不是描述字符串，从而理解调用成员时不需要再查注册表"),
          ("state-diff", "经理与普通 agent 在构造后的字段差异",
           "让读者看到 team 与 ManagerPromptGen 只在经理里出现，从而理解同一个 __call__ 为什么有不同行为")]),

        ("agent_match 精确名称匹配与 add_member",
         "开发者可以用 add_member 追加成员，框架按成员 name 精确匹配模型输出的动作名，找不到就当作动作处理",
         [("flow-chart", "agent_name 与 member.name 相等与否的分支",
           "让读者看到这里只做精确相等、注释里的模糊匹配尚未实现，从而理解 prompt 里的成员名必须一字不差"),
          ("matrix-grid", "成员名命中、动作名命中与都不命中的三格结果",
           "让读者看到成员优先于动作被检查，从而理解成员叫 Finish 时会遮蔽内置结束动作"),
          ("state-diff", "add_member 前后 team 列表与 prompt 文档的变化",
           "让读者看到列表 append 后下一次 action_prompt 才包含新成员，从而理解成员变更不回溯已发出的 prompt")]),

        ("ManagerPromptGen 的 [Team_Doc] 与调用示例",
         "框架把所有成员的名字和角色渲染成一张团队表，并自动补一条带 Task 参数的成员调用示例",
         [("array-segments", "经理 prompt 里 team 段与动作段的先后顺序",
           "让读者看到 __team_prompt__ 插在约束之后、动作文档之前，从而理解模型先知道能找谁再知道能做什么"),
          ("graph-relate", "team 字典、format_agent_call_example 与 AGENT_CALL_ARG_KEY 的指向",
           "让读者看到示例参数键来自 agent_utils 的常量，从而理解成员函数签名必须接受同名参数"),
          ("state-diff", "team 为空与有多个成员时示例串的差异",
           "让读者看到空字典生成空串、多成员各占一行，从而理解团队为空时经理其实没有可委派对象")]),

        ("成员调用的 create_TP、Task 参数与递归",
         "经理把模型给出的 Task 文本包成一个新任务包，直接调用成员 agent，并把成员的返回值当作自己的观察",
         [("sequence-diagram", "经理 forward 到 create_TP 再到成员 __call__ 的往返",
           "让读者看到成员调用是同步递归、返回后立即 return，从而理解经理一轮只派一个成员"),
          ("timeline-gantt", "经理一轮与成员完整主循环的时间重叠",
           "让读者看到成员的多轮执行整体嵌在经理的一轮里，从而理解嵌套层级会放大调用成本"),
          ("trace-path", "Task 参数从模型输出到新任务包 instruction 的路径",
           "让读者看到 AGENT_CALL_ARG_KEY 取出的值直接成为 instruction，从而理解成员看到的任务文本来自经理的 JSON 参数"),
          ("state-diff", "委派前后两个任务包的字段差异",
           "让读者看到新包的 instruction 被重写、completion 回到 active，而 creator/executor 仍是默认空串，从而理解委派是一次新的任务生命周期")]),

        ("经理的双通道解析与未命中风险",
         "经理的解析器先试成员名再试动作名，两边都不匹配时局部变量没有兜底赋值，后续会用未绑定变量",
         [("flow-chart", "成员匹配、动作匹配与都未命中的三条路径",
           "让读者看到两个 if 都没有 else、agent_act 只在命中分支里赋值，从而理解畸形动作名会让解析阶段抛异常"),
          ("matrix-grid", "成员名与动作名同时命中时的覆盖结果",
           "让读者看到动作分支后执行会覆盖先前的 agent_act，从而理解同名冲突时动作通道胜出"),
          ("state-diff", "合法输出与畸形输出下 agent_act 的绑定状态",
           "让读者看到前者有对象、后者没有，从而理解这里的失败模式不是返回错误提示而是运行时异常")]),
    ]),

    ("F LLM、日志与可运行性", [
        ("LLMConfig 与 get_llm_backend 的分派",
         "开发者只给一个模型名和少量参数，框架按模型名清单选择 Langchain 的对话或文本后端，并合并环境变量里的密钥",
         [("struct-layout", "LLMConfig 默认字段与 __dict__.update 的覆盖关系",
           "让读者看到 llm_name/temperature/max_tokens/stop 先给默认值再被配置字典覆盖，从而理解未填字段会落到默认值"),
          ("flow-chart", "get_llm_backend 按两份模型清单分派的四条出口",
           "让读者看到 chat 清单选 ChatModel、其余一律落到 LangchainLLM，从而理解 OpenAIChatLLM 不在默认分派路径上"),
          ("matrix-grid", "模型名、清单归属与实际后端类的对照格",
           "让读者看到 text-davinci-003 与未知名都走同一个分支，从而理解自定义模型需要自己构造后端类")]),

        ("BaseLLM 与三种 run 后端",
         "框架用统一的 run(prompt) 接口包住 OpenAI SDK、Langchain 文本链和 Langchain 对话链，agent 只认这一个接口",
         [("arch-layers", "BaseLLM 抽象层与三个具体后端的依赖方向",
           "让读者看到 agent 只调 llm.run、不碰底层 client，从而理解换后端不需要改 prompt 生成代码"),
          ("sequence-diagram", "一次 llm_layer 调用到具体后端返回的往返",
           "让读者看到 OpenAIChatLLM 走 chat.completions.create、Langchain 链走 run，从而理解失败重试必须由调用方或后端自己做"),
          ("state-diff", "三种后端构造后持有的字段差异",
           "让读者看到 BaseLLM 存配置、子类多出 client 或 llm_chain，从而理解为什么配置字段在子类里仍然存在")]),

        ("日志钩子、DefaultLogger 与终端/UI 两种落点",
         "框架在收任务、执行、取动作、拿观察等关键节点回调日志器，开发者可换终端或 Streamlit 落点",
         [("arch-layers", "BaseAgentLogger 钩子接口与两种实现的分层",
           "让读者看到钩子方法在基类里多为 pass、子类各自实现，从而理解不换日志器也不会中断主循环"),
          ("flow-chart", "一次 __call__ 中各日志钩子的触发顺序",
           "让读者看到 receive_task→execute_task→take_action→get_obs→end_execute，从而理解日志顺序就是执行顺序"),
          ("state-diff", "终端日志与 UI 日志的落点差异",
           "让读者看到前者 print 加追加文件、后者写 st.chat_message 与 session_state，从而理解同一条观察能被两种界面消费")]),

        ("AgentLogger 的着色、TLDR 截断与调试开关",
         "开发者可以关掉终端打印、截断超长观察、只在调试时输出 prompt 和 LLM 原文，避免长观察刷屏",
         [("curve-plot", "观察长度与输出体积在截断前后的变化",
           "让读者看到超过 OBS_OFFSET 的部分被换成 [TLDR]，从而理解截断是体积换信息的直接取舍"),
          ("state-diff", "PROMPT_DEBUG_FLAG 开关下日志文件的条目差异",
           "让读者看到关闭时 get_prompt/get_llm_output 不落盘、打开才写，从而理解默认日志里看不到原始 prompt"),
          ("array-segments", "一条终端日志里颜色码与正文的分段",
           "让读者看到 str_color_remove 用 \\x1B 正则去色后写文件，从而理解终端可读与文件干净可以兼得")]),

        ("基准与示例：四套评测与动作模板复用",
         "开发者照 benchmark 里的四套评测和 example 里的搜索/天气示例，直接复用 BaseAction 模板搭自己的 agent",
         [("matrix-grid", "hotpotqa、webshop、tool、tool-operation 四套评测的对照格",
           "让读者看到每套都由 actions/env/agents/evaluate 几类文件组成，从而理解新增评测该补哪几块"),
          ("graph-relate", "示例动作类、BaseAction 与 Agent.actions 的指向",
           "让读者看到 WikipediaSearch 等示例动作都继承同一个基类，从而理解动作模板跨评测复用"),
          ("collection-state", "hotpotagents 里四种 reasoning_type 的示例集合",
           "让读者看到同一任务按不同推理类型构造不同长度的动作链，从而理解示例本身也是可复用的训练资源")]),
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
