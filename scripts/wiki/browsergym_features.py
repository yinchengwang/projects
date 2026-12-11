# -*- coding: utf-8 -*-
r"""browsergym 的特性清单与图规划（wiki v2）。

**这份文件与 aerospike_features.py / pgvector_features.py 同构，但条目零复用**：
可迁移的只有三条颗粒度判据与 17 类骨架。前序十个项目全是数据库/存储/向量
引擎（LSM、B+ 树、分区、复制、向量索引），browsergym 一个都不是：它是一套
把「让 agent 在真实浏览器里完成网页任务」包成 Gymnasium 环境的框架。核心机制
链是 BrowserEnv 的 reset/step → Playwright 页面与活动页追踪 → bid 标注与
CDP 观察提取 → 高层动作的源码拼接与解析 → 任务 setup/validate 奖励 →
ExpArgs 评测循环与结果落盘。卡点集中在跨进程（Python ↔ JS ↔ CDP）的状态
跃迁、iframe/shadow DOM 的递归、以及「同样的动作字符串如何变成可执行代码」。

源码锚点（实测自 D:\opensource-repos\ai-agent\browsergym，全仓 57 个源码文件 / 11,560 行）：
  browsergym/core/src/browsergym/core/env.py                 690 行 —— BrowserEnv lifecycle / reset / step / post_step
  browsergym/core/src/browsergym/core/observation.py         624 行 —— bid 标注、CDP DOM/AXTree 提取、截图
  browsergym/core/src/browsergym/core/action/highlevel.py    624 行 —— ACTION_SUBSETS 与代码拼接
  browsergym/core/src/browsergym/core/action/functions.py    658 行 —— 每个高层动作的最终 Playwright 调用
  browsergym/core/src/browsergym/core/action/parsers.py       92 行 —— pyparsing 高层动作语法
  browsergym/core/src/browsergym/core/action/base.py          73 行 —— AbstractActionSet / execute_python_code
  browsergym/core/src/browsergym/core/action/python.py       112 行 —— PythonActionSet
  browsergym/core/src/browsergym/core/task.py                111 行 —— AbstractBrowserTask / OpenEndedTask
  browsergym/core/src/browsergym/core/registration.py         76 行 —— register_task / frozen_partial
  browsergym/core/src/browsergym/core/chat.py                 95 行 —— Chat 双浏览器窗口
  browsergym/core/src/browsergym/core/spaces.py              140 行 —— Unicode / AnyBox 等 Gym space
  browsergym/core/src/browsergym/core/constants.py             5 行 —— bid / visibility / som / 重试上限
  browsergym/core/src/browsergym/core/javascript/frame_mark_elements.js 275 行 —— bid/SOM/visibility 写入
  browsergym/core/src/browsergym/utils/obs.py                469 行 —— DOM/AXTree 文本化与过滤
  browsergym/experiments/src/browsergym/experiments/loop.py 1027 行 —— ExpArgs / StepInfo / ExpResult
  browsergym/experiments/src/browsergym/experiments/agent.py 112 行 —— Agent / obs_preprocessor
  browsergym/experiments/src/browsergym/experiments/callbacks.py 749 行 —— 生命周期回调
  browsergym/experiments/src/browsergym/experiments/benchmark/base.py 222 行 —— Benchmark / 依赖图
  browsergym/webarena/src/browsergym/webarena/task.py       217 行 —— WebArena 任务与 evaluator
  browsergym/webarenalite/src/browsergym/webarenalite/evaluators.py 337 行 —— 打分器路由
  browsergym/miniwob/src/browsergym/miniwob/base.py         159 行 —— MiniWoB seed 与奖励桥接

**与同域前序项目的对照**：
  - 前序十项目都在盘「字节怎么落盘、索引怎么查」；browsergym 没有 WAL、LSM、
    B+ 树、分区、副本、向量距离。动作不是 SQL 也不是 RPC，而是拼出来的
    Python 源码；观察不是查询结果，而是 CDP 快照 + JS 写进 DOM 的临时属性。
  - 唯一相似的是「分层」这个词：这里的层是 Playwright browser → context →
    page → frame → shadowRoot，不是存储层级；唯一相似的「树」是 DOM/AXTree，
    不是 B+ 树或红黑树；唯一相似的「集合状态」是 page_history / 动作哈希，
    不是 memtable 或 arena。
  - README 声明支持多种 benchmark；源码里确实有 miniwob / webarena /
    webarenalite / visualwebarena / assistantbench / weblinx / timewarp /
    knows 的入口，但 workarena / weblinx / timewarp / knows 的实现不在本仓
    （_get_env_name 只是 lazy import），规划里只对仓库内可见的机制单独成页。

深页判据按设计文档 §3.2：只看「怎么实现的」是否真需要 ≥2,500 字，不看挂几张图。
本清单把跨多文件、多次状态跃迁、失败模式多的 10 条机制链列为深页：
reset 重建、参数覆盖、活动页追踪、动作子集组装、动作解析、bid 递归、
ARIA 暂存清理、AXTree 合并、WebArena 打分路由、StepInfo 数据流。
"""
# 深页白名单：跨三四文件、多次状态跃迁、失败模式多的机制链。
DEEP = {
    "BrowserEnv 的 reset 与 close 生命周期",
    "任务参数覆盖与 Playwright 启动",
    "活动页追踪与 page_history",
    "HighLevelActionSet 的子集组装",
    "高层动作的 pyparsing 解析",
    "bid 标注与 iframe 递归",
    "ARIA 属性的暂存与清理",
    "DOMSnapshot 与 AXTree 多帧合并",
    "WebArena 任务配置与 evaluator_router",
    "StepInfo 的三段数据流与时间戳",
}

# (分组, [(特性, 用户能做什么, 图列表)])
# 图列表里每项 (骨架, 图标题, 解决的卡点)
GROUPS = [

    ("A 环境与 Gym 接入", [
        ("BrowserEnv 的 reset 与 close 生命周期",
         "研究者可以把任何网页任务当成一个 gym 环境：reset 开一局，step 走一步，close 收干净浏览器与聊天窗口",
         [("step-machine", "reset 从 teardown 旧任务到返回首帧 obs 的推进",
           "让读者看到 reset 先 teardown/close 四个对象再建 task、browser、context、chat、page，从而理解为什么漏关一个就会泄漏进程"),
          ("sequence-diagram", "reset 中 task.setup、Chat、goal 消息与 _get_obs 的往返",
           "让读者看到 task.setup 返回的 goal 先转成 goal_object 再逐条进 chat，从而理解多模态目标为什么不用改环境接口"),
          ("state-diff", "close 前后 task/chat/context/browser 四个句柄的变化",
           "让读者看到 close 把四个句柄依次置 None，从而理解重入 close 不会二次关闭"),
          ("graph-relate", "BrowserEnv、AbstractBrowserTask、Chat 与 Playwright 对象的拥有关系",
           "让读者看到 env 同时持有任务与两套浏览器，从而理解任务 validate 和观察提取为什么必须同页同步")]),

        ("任务参数覆盖与 Playwright 启动",
         "调试者可以临时改视口、慢放、超时与地区，不必改任务类；覆盖值会记录警告，任务原有难度仍可恢复",
         [("flow-chart", "override_property 在 env 值与 task 值之间的分支",
           "让读者看到 env_value 为 None 才回退 task 值、非 None 就打警告日志，从而理解覆盖是显式行为而不是静默替换"),
          ("struct-layout", "override_property 读写的 env 与 task 双来源",
           "让读者看到值同时挂在 env 的同名属性与 task 的默认字段上，从而理解覆盖只是把 env 侧改掉而 task 侧不变"),
          ("matrix-grid", "resizeable_window × record_video_dir 对启动参数的组合效果",
           "让读者看到可缩放窗口走 no_viewport 与 --window-size、录像走 record_video_dir，从而理解两个开关作用在不同对象上"),
          ("curve-plot", "slow_mo 调大时动作时长与调试可观察性的取舍",
           "让读者看到慢放拉长每步时间但更容易看清鼠标轨迹，从而理解它只该在调试时开")]),

        ("活动页追踪与 page_history",
         "agent 打开弹窗或切标签后，环境仍能认出哪个是当前页；用户手动关掉活动页时会自动回退到最近用过的页",
         [("graph-relate", "context.pages、page_history 字典与 self.page 的指向",
           "让读者看到 page_history 用页面对象当 key、值是 None 占位，从而理解「最近使用」顺序就是字典插入顺序"),
          ("sequence-diagram", "JS 事件触发 browsergym_page_activated 绑定回 Python 的往返",
           "让读者看到 expose_binding 把 focus/load/mousemove 等事件统一回调到 _activate_page_from_js，从而理解 Playwright 没有 active page 概念也能追踪"),
          ("collection-state", "多标签切换后 page_history 中键的重排",
           "让读者看到已存在的页被 pop 再写回末尾，从而理解重复激活同一页不会留下两条记录"),
          ("state-diff", "活动页被关闭前后 self.page 与 page_history 的变化",
           "让读者看到 _active_page_check 从尾部弹出旧键并换上最近页，从而理解关闭页不会让后续 step 打在死对象上")]),

        ("Chat 窗口与 infeasible 终止",
         "用户可以在旁边的聊天框里插话，agent 也能明确报告任务不可行；一旦发出 infeasible，整局会按配置结束",
         [("sequence-diagram", "agent 发消息、用户回消息与 wait_for_user_message 的往返",
           "让读者看到 chat 是独立 browser/page 且用 USER_MESSAGE_RECEIVED 标志轮询，从而理解等待用户输入不占用任务页"),
          ("struct-layout", "chat.messages 里 role/timestamp/message 三条字段",
           "让读者看到只有 user/user_image/assistant/infeasible 会入历史、info 只显示不记录，从而理解 validate 拿到的消息列表不含调试信息"),
          ("flow-chart", "terminate_on_infeasible 与 infeasible_message_received 的终止分叉",
           "让读者看到 post_step 把 done 与 infeasible 标志合成 terminated，从而理解 agent 不用直接改 Gym 终止信号")]),
    ]),

    ("B 动作空间", [
        ("HighLevelActionSet 的子集组装",
         "评测者可以给不同 benchmark 选不同动作子集：WebArena 用 id 点击，MiniWoB 用坐标，确保各 agent 公平地用同一套动作",
         [("collection-state", "ACTION_SUBSETS 字典里的子集名与动作函数列表",
           "让读者看到 chat/bid/coord/nav/tab 等键各自列函数、noop 永远在允许集里，从而理解空子集也不会让 agent 无动作可用"),
          ("graph-relate", "子集名、动作函数与 HighLevelAction.action_set 的指向",
           "让读者看到 allowed_actions 经 dict.fromkeys 去重后逐条变成 action_set 项，从而理解重复子集不会生成重复动作描述"),
          ("array-segments", "python_includes 里 import、demo 标志、utils 与动作源码的拼接顺序",
           "让读者看到 include 按固定顺序累加、动作源码随后追加，从而理解生成代码里函数调用发生在定义之后")]),

        ("高层动作的 pyparsing 解析",
         "agent 可以直接写 click('a12') 这样的伪 Python 调用，解析器把它变成函数加参数，不要求模型输出完整脚本",
         [("flow-chart", "strict 用 parse_string 与宽松用 search_string 的分叉",
           "让读者看到宽松模式跳过无关文字、严格模式要求整段可解析，从而理解模型自由发挥时该关掉 strict"),
          ("tree-ops", "element/dict/list/tuple 递归构成 function_call 语法树",
           "让读者看到 pp.Forward 递归定义嵌套字面量、ast.literal_eval 负责求值，从而理解复杂参数不需要自己写转义"),
          ("matrix-grid", "多动作与 multiaction 开关的四种结果格",
           "让读者看到关掉 multiaction 时多调用直接抛 ValueError，从而理解限制单步动作是在解析期生效"),
          ("state-diff", "解析前后一段含注释文本变成 (函数名, 参数) 列表的差异",
           "让读者看到 python_style_comment 被忽略、命名参数变成 NamedArgument，从而理解注释不会污染动作序列")]),

        ("inspect.getsource 拼接可执行代码",
         "研究者不用维护两份动作实现：改一次 functions.py，动作描述与真正执行的代码同时更新",
         [("sequence-diagram", "构造动作集时 getmembers、getsource 与 action_docstring_parser 的往返",
           "让读者看到函数源码与 docstring 被同一遍循环消费，从而理解描述与实际执行不会漂移"),
          ("array-segments", "生成的 python_code 中 include 段与调用段的边界",
           "让读者看到 to_python_code 先拼 python_includes 再逐行追加 repr(arg) 调用，从而理解生成代码能直接 exec"),
          ("arch-layers", "functions.py 占位符、highlevel.py 组装与 base.py exec 的分层",
           "让读者看到 functions.py 里的 page 只是模块级占位符、真正值在 exec globals 里注入，从而理解源码复用不依赖 import 顺序")]),

        ("execute_python_code 的 globals 注入",
         "环境把当前 page、发消息函数和不可行回调塞进执行上下文，agent 代码不用自己初始化任何东西",
         [("struct-layout", "exec globals 里 page/send_message_to_user/report_infeasible/DEMO_MODE 四槽",
           "让读者看到四个键固定写在 globals 字典里，从而理解 agent 代码拿到的 page 就是环境持有的同一个对象"),
          ("graph-relate", "回调、Chat、task.validate 与 exec globals 的引用",
           "让读者看到 send_message_to_user 与 report_infeasible_instructions 都指向 env 的闭包，从而理解动作里的停止会直接影响 reward"),
          ("state-diff", "demo_mode 开启前后同一动作的调用序列差异",
           "让读者看到 demo 模式换成逐字 delay 与光标高亮、关闭时直接 fill，从而理解视觉演示不改变最终页面状态")]),
    ]),

    ("C 观察与标注", [
        ("bid 标注与 iframe 递归",
         "agent 看到的每个可交互元素都有一个短 id；跨 iframe 与 shadow DOM 时 id 会自动加前缀，不会撞号",
         [("tree-ops", "_pre_extract 从 main_frame 递归下切子 frame 的路径",
           "让读者看到 mark_frames_recursive 用父 frame 元素的 bid 当前缀，从而理解嵌套 iframe 里的元素仍能唯一定位"),
          ("trace-path", "一个元素从 querySelectorAll 到写入 bid 属性的轨迹",
           "让读者看到 shadowRoot 元素被插进数组保持顺序、再统一设置属性，从而理解遍历顺序与 bid 递增稳定"),
          ("flow-chart", "标准 HTML 标签过滤与 all 模式的分支",
           "让读者看到 standard_html 用 html_tags 集合做白名单、all 直接放行，从而理解默认模式为何减少噪声 bid"),
          ("sequence-diagram", "JS 标注与 Python 等待 IntersectionObserver 的往返",
           "让读者看到 frame_mark_elements.js 用 until 等 1000ms 再返回警告，从而理解可见性标注是异步的而不是瞬时完成")]),

        ("ARIA 属性的暂存与清理",
         "同一份 bid 既出现在 DOM 快照也出现在无障碍树，提取完后临时属性被清掉，不会污染页面原有语义",
         [("struct-layout", "push_bid_to_attribute 写入 aria-roledescription 的字符串布局",
           "让读者看到新值是 browsergym_id_<bid> 加原始内容、原内容保留在后，从而理解清理时能还原用户页面的 ARIA"),
          ("array-segments", "__DATA_REGEXP 把 ARIA 字符串切成数据项与原文两段",
           "让读者看到正则用捕获组分离 browsergym_id 与原始描述，从而理解多段数据不会被误当成正文"),
          ("state-diff", "提取前后 DOM 与 AXTree 中临时属性的差异",
           "让读者看到 pop_bids_from_attribute 与 AXTree 遍历各自清一次，从而理解两条提取路径互不依赖"),
          ("sequence-diagram", "_pre_extract、captureSnapshot、_post_extract 的往返",
           "让读者看到 post 清理放在观察提取之后且异常路径也执行，从而理解失败重试不会留下脏 DOM")]),

        ("set-of-marks 与可见性判定",
         "agent 可以只盯可见且可点的元素；set-of-marks 会把被遮挡或太小的候选排除，减少误点",
         [("graph-relate", "browsergym_visibility_ratio、set_of_marks 与 extra_properties 的对应",
           "让读者看到 IntersectionObserver 写可见比例、JS 再按中心点击判定写 SOM 标志，从而理解两个信号来源不同"),
          ("flow-chart", "whoCapturesCenterClick 三种结果对 SOM 标记的分叉",
           "让读者看到只有 self/child 才继续检查面积与父节点，从而理解被前景遮挡的元素不会误标为可点"),
          ("curve-plot", "可见阈值 0.5 对保留元素数与信息损失的取舍",
           "让读者看到阈值抬高会丢掉半露元素但降低噪声，从而理解过滤参数不是越严越好")]),

        ("DOMSnapshot 与 AXTree 多帧合并",
         "一次观察同时拿到完整 DOM 结构树和无障碍树，iframe 内容被接进同一棵树，agent 不必自己遍历子页面",
         [("tree-ops", "Page.getFrameTree 栈式遍历收集 frame_id 的路径",
           "让读者看到 frames_to_process 用 pop+extend 遍历子帧，从而理解合并顺序与页面嵌套顺序一致"),
          ("layer-graph", "各 frame 的 AXTree 与 merged_axtree 的节点来源",
           "让读者看到所有 frame 节点被 extend 到同一 nodes 数组，从而理解合并只是拼接不是重排"),
          ("flow-chart", "Iframe 节点用 DOM.describeNode 找回 frameId 的分支",
           "让读者看到找不到 frameId 时打警告并跳过，从而理解空 frame 不会让整次提取失败"),
          ("graph-relate", "backendDOMNodeId、childIds 与 frame_root_node 的指向",
           "让读者看到 iframe 节点的 childIds 追加对应树根节点，从而理解跨帧的可访问性层级在合并后仍可导航")]),

        ("extra_element_properties 的绝对坐标与缩放",
         "agent 拿到的是相对整个视口的坐标，iframe 滚动偏移和页面缩放已被折算进去，点击位置不会偏",
         [("struct-layout", "extra_properties[bid] 中 visibility/bbox/clickable/set_of_marks 四字段",
           "让读者看到四字段都由 CDP 快照回填、bid 作 key，从而理解文本化和过滤能共用同一份元数据"),
          ("space-scale", "父 frame 节点位置、scrollOffset 与绝对坐标的分段",
           "让读者看到绝对坐标等于父节点绝对位置加相对位置再减滚动偏移，从而理解 iframe 内滚动不会让坐标漂移"),
          ("trace-path", "一个 bbox 从 CDP bounds 到 scaled_bbox 的轨迹",
           "让读者看到最后一步乘 _bgym_scale_factor，从而理解 MiniWoB 放大截图后点击仍能对准原元素")]),
    ]),

    ("D 任务、目标与奖励", [
        ("AbstractBrowserTask 的 seed 与 setup/validate 契约",
         "任务作者只需实现 setup 与 validate，就能把任意网站包装成可复现的 gym 任务",
         [("step-machine", "从 __init__ 建 RandomState 到 teardown 的任务推进",
           "让读者看到 seed 只进 RandomState、viewport/slow_mo/timeout 都有默认值，从而理解任务作者不必自己管浏览器"),
          ("struct-layout", "基类 __init__ 硬编码的 seed 与五项浏览器默认值",
           "让读者看到基类 __init__ 只收 seed、viewport/slow_mo/timeout/locale/timezone_id 五项直接写死，从而理解子类不必自己管浏览器参数"),
          ("graph-relate", "get_task_id、register_task 与 gym id 的映射",
           "让读者看到 register_task 给 id 加 browsergym/ 前缀并包成 frozen_partial，从而理解环境创建时冻结参数不可改")]),

        ("goal_object 多模态目标与 legacy 兼容",
         "任务目标可以是纯文字，也可以夹图片；旧 agent 只读字符串时会自动拿到降级文本，不破坏老脚本",
         [("array-segments", "goal_object 列表里 text 与 image_url 消息的排列",
           "让读者看到每条消息按 type 分派到 add_message 的不同 role，从而理解图片目标不会塞进纯文本字段"),
          ("state-diff", "str 目标转成单元素 goal_object 与 legacy goal 的差异",
           "让读者看到 _try_to_extract_legacy_goal 遇到非 text 消息会插警告串，从而理解旧 agent 不会被静默误导"),
          ("matrix-grid", "None/str/list 三种 task_goal 的处理格",
           "让读者看到 None 变空列表、list 原样保留、其他类型直接报错，从而理解目标格式错误在 reset 期就暴露")]),

        ("validate 的页面保护与恢复",
         "任务校验可能自己跳页去找证据；环境会在校验后把活动页与历史恢复回去，避免评分把 agent 带偏",
         [("state-diff", "validate 前后 prev_active_page 与 page_history 的差异",
           "让读者看到校验里换页会被检测并写回旧对象，从而理解评分副作用不会污染下一步观察"),
          ("sequence-diagram", "_task_validate 备份、调用 validate、恢复的往返",
           "让读者看到备份发生在调用之前、比较发生在返回之后，从而理解恢复只在真的被改动时触发"),
          ("flow-chart", "页面未变与页面已变两条出口",
           "让读者看到只有对象或历史不一致才打 debug 日志并恢复，从而理解正常路径没有额外开销")]),

        ("MiniWoB 的显示隐藏与随机重放",
         "MiniWoB 任务可以重放同一个随机种子，同时把计时器与得分板从 DOM 里藏掉，agent 只看到任务本身",
         [("step-machine", "setup 中隐藏 display、注入 seedrandom、等 WOB_TASK_READY 的推进",
           "让读者看到 seed 用 self.random 生成再写进页面脚本，从而理解同种子能复现同一局任务"),
          ("timeline-gantt", "显示隐藏、getUtterance 与 endEpisode 的时间重叠",
           "让读者看到调用原始函数前后各做一次 bringBack/remove，从而理解页面显示对页面脚本透明"),
          ("state-diff", "setup 前后 DOM 中 reward-display/click-canvas 节点的变化",
           "让读者看到节点被 remove 但存在 __display_divs 里，从而理解清理是可逆的而不是删死")]),

        ("WebArena 任务配置与 evaluator_router",
         "同一套环境能跑成百上千个 WebArena 任务：按 id 或模板挑配置、替换站点地址，再按配置选打分器",
         [("flow-chart", "task_id 与 intent_template_id 二选一的校验分支",
           "让读者看到两者都给或都不给都直接 ValueError，从而理解任务标识不会歧义"),
          ("sequence-diagram", "读 test.raw.json、替换 URL、写临时文件、router 出打分器的往返",
           "让读者看到配置被 dump 到 NamedTemporaryFile 再交给 evaluator_router，从而理解外部打分库只需文件路径"),
          ("graph-relate", "sites、ui_login、geolocation 与 start_url 的配置指向",
           "让读者看到登录、定位和起始页都来自同一份 config，从而理解换任务不需要换环境代码"),
          ("struct-layout", "trajectory 里伪造的 last_action 与 answer 字段",
           "让读者看到 validate 只把 chat 最后一条消息塞进 answer，从而理解外部打分器看到的轨迹是最小可用子集")]),
    ]),

    ("E 评测循环", [
        ("ExpArgs.run 的 episode 主循环",
         "研究者一次调用就能跑完整局评测循环：建 agent、建环境、逐步决策、记录每一步，最后无论成功失败都落盘",
         [("step-machine", "从 on_exp_start 到 on_exp_end 的主循环推进",
           "让读者看到 while not step_info.is_done 每轮先 from_action 再 from_step，从而理解 agent 与环境交替驱动"),
          ("timeline-gantt", "agent 思考、env.step、保存截图与回调的时间重叠",
           "让读者看到回调分布在步骤前后而保存发生在两者之间，从而理解计时数据不会漏段"),
          ("flow-chart", "action 为 None 与抛异常的两条提前结束路径",
           "让读者看到 None 会置 truncated、异常会被记 err_msg 再进 finally，从而理解失败也留下可诊断文件")]),

        ("StepInfo 的三段数据流与时间戳",
         "每一步的观察、动作、奖励与耗时都被打包成一个可序列化对象，既能回放也能做统计",
         [("sequence-diagram", "from_reset、from_action、from_step 依次填充同一对象的往返",
           "让读者看到 reset 步只有 obs、动作步只有 action、环境步补齐 reward，从而理解跨步快照为什么要合并两个对象"),
          ("struct-layout", "StepInfo 中 obs/reward/action/stats/profiling/task_info 的字段排布",
           "让读者看到 profiling 是独立 dataclass、stats 在 from_action 里生成，从而理解计时与统计不会互相覆盖"),
          ("timeline-gantt", "action_exec_timeout 从 env_info 反推真实执行时长的时间线",
           "让读者看到 action_exec_stop 减去 timeout 才是执行时间，从而理解页面等待不会被误算成动作耗时"),
          ("state-diff", "回调快照合并前后两个 StepInfo 的字段来源",
           "让读者看到新快照的身份字段来自上一步、环境字段来自当前步，从而理解回调拿到的是不改动原对象的一致性视图")]),

        ("obs_preprocessor 的文本化观察",
         "默认预处理把巨大的 DOM/AXTREE 对象压成可读文本和裁剪后的 HTML，同时删掉原始对象便于落盘",
         [("flow-chart", "dom_txt/axtree_txt/pruned_html 三条派生与两条删除的分支",
           "让读者看到浅拷贝后再删原始键，从而理解调用方持有的 obs 不会被就地改坏"),
          ("array-segments", "预处理后 obs 中保留字段与新增字段的分段",
           "让读者看到新字段插在末尾、原始大对象被移除，从而理解记录体积与可读性的交换"),
          ("state-diff", "预处理前后 obs 键集合的差异",
           "让读者看到 screenshot 与 goal_object 仍在但 dom_object 不在，从而理解文本 agent 不必承受二进制快照")]),

        ("callbacks 生命周期与异常隔离",
         "用户挂上日志、预算限制或流式回调后，主循环会在固定点位 firing；单个回调出错不会拖垮实验",
         [("sequence-diagram", "五个 hook 在 ExpArgs.run 里的 firing 顺序",
           "让读者看到 on_exp_start 在 agent 创建前、on_exp_end 在 finally 里，从而理解回调能看到完整生命周期"),
          ("collection-state", "CallbackList 持有的回调列表与空列表默认",
           "让读者看到 callbacks 为空时零开销、非空时逐个派发，从而理解默认路径没有额外成本"),
          ("arch-layers", "AbstractCallback、EpisodeAbortedError 与具体回调的分层",
           "让读者看到只有继承 EpisodeAbortedError 的异常会向上抛，从而理解监控型回调的失败被吞掉而护栏型回调能刹车")]),
    ]),

    ("F 结果与基准", [
        ("summary_info 与 stats 聚合",
         "实验结束后会写出一份汇总：累计奖励、步数、各统计量的求和与最大值，失败时还带错误与堆栈",
         [("collection-state", "summary_info 里的 n_steps/cum_reward/err_msg 字段来源",
           "让读者看到 err_msg 先从 agent_info 提取、再写回最后一步，从而理解顶层字段与逐步字段始终一致"),
          ("array-segments", "_aggregate_episode_stats 对 cum_/max_ 两类值的拼接",
           "让读者看到同一 key 同时产出求和与最大值两项，从而理解 token 峰值与总量都能查"),
          ("curve-plot", "cum_reward 与 n_steps 在早停与正常结束时的差异",
           "让读者看到早停步数少但可能已有奖励，从而理解只看奖励不看步数会误判效率")]),

        ("ExpResult 惰性加载与 tape 导出",
         "分析者可以按需读取某一步截图或序列化轨迹，不必把整局实验一次性读进内存",
         [("layer-graph", "exp_args/steps_info/summary_info 三层惰性属性",
           "让读者看到每个属性第一次访问才读盘并缓存，从而理解移动实验目录后只需改一次 exp_dir"),
          ("trace-path", "从 step 文件到补回 screenshot 与 goal_object 的加载轨迹",
           "让读者看到 goal_object 为 None 是「另存文件」的哨兵，从而理解占位值不会被当成真实目标"),
          ("state-diff", "原始 obs 与导出 tape 段的字段差异",
           "让读者看到 screenshot 被换成文件路径、动作被拆成 name/arguments，从而理解 tape 便于外部工具消费")]),

        ("Benchmark 元数据与依赖图",
         "评测者可以按 split、正则或比例切子集，并用任务依赖图决定哪些实验必须串行、哪些能并行",
         [("graph-relate", "Benchmark、task_metadata 与 env_args_list 的拥有关系",
           "让读者看到 __post_init__ 保证每个 env_args 的任务都在元数据里，从而理解切子集不会丢任务定义"),
          ("matrix-grid", "四种 subset 方法对应的过滤维度",
           "让读者看到 split 走 browsergym_split 列、glob 走正则、ratio 走随机洗牌，从而理解它们作用于同一份 env_args"),
          ("tree-ops", "从 depends_on 列到 env_args 依赖图的展开路径",
           "让读者看到先抽任务依赖再按 supports_parallel_seeds 展开，从而理解并行种子不会破坏前后置关系")]),

        ("EnvArgs.make_env 的 gym.make 注入",
         "实验参数对象负责把 seed、录像、动作映射等转成 gym.make 关键字，agent 自己决定动作怎么解释",
         [("sequence-diagram", "EnvArgs 到 gym.make 再回 BrowserEnv 的往返",
           "让读者看到 action_mapping 来自 agent.action_set.to_python_code，从而理解同一观察在不同动作空间下可比"),
          ("struct-layout", "extra_kwargs 里 record_video/viewport/slow_mo/storage_state 的组装",
           "让读者看到字段按条件写入同一个字典再展开，从而理解可选参数不会传 None 给 Playwright"),
          ("matrix-grid", "task_name 前缀与 lazy import 模块的对应格",
           "让读者看到 _get_env_name 按前缀导入不同 benchmark 包，从而理解未安装的可选后端不会在无关实验里报错")]),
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
