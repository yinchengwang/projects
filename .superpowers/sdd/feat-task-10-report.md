# Task 10 实施报告：workbench 18 页接入功能类（B1 批次收尾）

## 一、做了什么

把 18 个 workbench 页面中除 dashboard（Task 6 已接入）与两个聚合入口（tech/index、life/index）外的 15 个页面接入 Task 8/9 功能类：

- 列表页（notes/snippets/interview/resources/reading/fitness/mood/schedule/projects/insights）：`render()` 只输出功能容器 + 原页面自有面板；`onMount` 按 dashboard 范式包装 `setData`，重绘后 unmount/重挂功能实例，`__assignData()` 写兼容快照；旧事件方法与 setData 字段全部保留为薄包装。
- 详情页（notes/snippets/interview detail）：`onLoad` 的详情读取、`onSave`/`onDelete`/`onMarkReviewed` 优先走功能核（`view(id)` / `find(id)` / `update` / `remove` / `toggleReview`），表单渲染与全部事件方法保留。
- profile：`settings` 功能挂到 `#wb-profile-settings`，统计与数据管理留在页面；`onSetTheme` / `onSetPrimary` / `onSaveProfile` 优先走 settings core。
- tools：10 个工具功能类各挂一个容器（`wb-tool-json-format` / `wb-tool-json-minify` / `wb-tool-base64` / `wb-tool-url-codec` / `wb-tool-timestamp` / `wb-tool-uuid` / `wb-tool-hash` / `wb-tool-color` / `wb-tool-regex-test` / `wb-tool-diff`），按 `browser-template.js` 的 mount 语义调用；cron 无功能类，保留原页面逻辑；工具页 setData 包装不依赖 features 非空（选中工具切换时功能集合会变）。

新增 `tests/web/wb-interaction.test.js`（2 条断言）：按 lead 裁决验证 dom-stub 桩兜底（dashboard 待办快照来自 stores + `onToggleTodo` 薄包装）与 profile 薄包装 `onSetTheme` 改 store；不改任何现有测试文件。

## 二、改动清单（18 页逐页摘要）

| 页面 | 改动摘要 |
|---|---|
| dashboard/index | Task 6 已接入，本次未改；新交互测试覆盖其桩兜底路径 |
| profile/index | render 输出 `#wb-profile-settings` + 统计/数据面板；挂 settings/browser；onSetTheme/onSetPrimary/onSaveProfile 走 settings core；统计与导入导出/清空逻辑保留 |
| tech/index | 聚合入口，按简报保留不变 |
| tech/notes/index | 容器 `#wb-tech-notes`；挂 notes/browser；保留排序快照 items/count/pinnedCount 与 onOpen/onCreate/onLongPress |
| tech/notes/detail | onLoad 走 notes core `view(id).detail`；onSave 更新走 core.update；onDelete 走 core.remove；表单事件保留 |
| tech/snippets/index | 容器 `#wb-tech-snippets`；挂 snippets/browser；快照 items 字段 preview→excerpt 对齐；事件薄包装保留 |
| tech/snippets/detail | 详情读取与更新/删除走 snippets core；onCopyCode/onToggleFavorite 等保留 |
| tech/interview/index | 容器 `#wb-tech-interview`；挂 interview/browser；快照保留 difficultyLabel/reviewCount/starred |
| tech/interview/detail | 详情读取走 core.find；onMarkReviewed 走 core.toggleReview；保存/删除与表单事件保留 |
| tech/resources/index | 容器 `#wb-tech-resources`；挂 resources/browser（openUrl 注入）；编辑面板与全部表单事件保留 |
| life/index | 聚合入口，按简报保留不变 |
| life/reading/index | 容器 `#wb-life-reading`；挂 reading/browser；openPanel/onSave/onDelete 优先走 reading core；快照字段 percent/progressText 对齐 |
| life/fitness/index | 容器 `#wb-life-fitness`；挂 fitness/browser；本周统计继续由页面 refresh 产出；find/remove 走 fitness core |
| life/mood/index | 容器 `#wb-life-mood`；挂 mood/browser（今日打卡）；色带/历史/面板保留；onSetToday 有 core 时优先调 core |
| life/schedule/index | 容器 `#wb-life-schedule`；挂 schedule/browser；find/toggle/remove 走 schedule core；编辑面板保留 |
| projects/index | 容器 `#wb-projects`；挂 projects/browser；find/update/remove 走 projects core；编辑面板与复制链接保留 |
| insights/index | 容器 `#wb-insights`；挂 insights/browser；quickAdd/find/remove 走 insights core；编辑面板保留 |
| tools/index | 10 个工具容器常驻；按当前 active 挂对应功能类；cron 保留原页面面板与 run_cron；原事件/快照字段全部保留 |

## 三、PRELOAD 补充清单

`client/workbench/browser.js` 在原有 todo/mood 4 行后按 core→browser 顺序补 38 行 + 模板 1 行：

1. notes / snippets / interview / resources（各 core + browser，8 行）
2. settings / reading / fitness / schedule / projects / insights（各 core + browser，12 行）
3. `tools/_shared/browser-template.js`（工具 browser 共用模板，必须早于 10 个工具 browser 预载）
4. json-format / json-minify / base64 / url-codec / timestamp / uuid / hash / color / regex-test / diff（各 core + browser，20 行）

共 41 行新增（含 1 行中文注释）。顺序裁决：core 先于 browser、模板先于工具 browser、功能类先于页面。

## 四、简报与实际不符之处与裁决

1. **req 路径层级**：简报写 3 层 `../../../shared`，实际页面到 `apps/upup/shared` 需 4 层（tech/life 子目录页 5 层）。按关键事实与现有源码口径执行，未向 lead 重复提问。
2. **wb-interaction.test.js 断言**：简报 Step 4 代码断言 `page.features[0].core` 存在，但 dom-stub 节点无 querySelector（Task 6 裁决），实测 features=0。lead 裁决：改为验证桩兜底快照 + 薄包装事件；已照做。
3. **profile 的 updateTheme**：简报断言 `settingsFeature.core.updateTheme("dark")`，但桩下 features 为空且 profile 真事件方法为 `onSetTheme(e)`。lead 裁决：不造别名、不挂空 feature，改为 `page.onSetTheme({currentTarget:{dataset:{key:"dark"}}})` → 断言 store 的 theme；已照做。
4. **tools 工具数**：简报 PRELOAD 列 10 个工具功能类，页面 TOOLS 有 10 项但 cron 无功能类（Task 9 只做 10 个）。lead 裁决：10 个容器 + cron 保留原逻辑；已照做。
5. **工具模板预载**：简报 PRELOAD 未列 `tools/_shared/browser-template.js`，但 10 个工具 browser 同步 require 它。首次 wb-boot 报「同步 require 拿到未加载的模块：browser-template.js」，按同一依赖顺序原则补在工具 browser 之前。
6. **details 页无功能类 browser mount**：notes/snippets/interview 的 browser.js 只有列表 mount，没有详情表单 mount；按「功能类只提供逻辑核」的实际契约，详情页接 core 的 view(id)/find/update/remove/toggleReview，表单渲染留在页面。
7. **未改的页面**：dashboard（Task 6 已接入）、tech/index 与 life/index（聚合入口按简报保留）共 3 个页面未改文件。

显著偏离均按 lead 裁决执行，未自行扩大改动范围。

## 五、每页验证命令与关键输出

节奏：先跑基线 `cd apps/upup && node tests/web/run-all.js`（51 组全绿），先做 tech/notes 跑通模式后推广。

| 阶段 | 命令（cwd=`apps/upup`） | 关键输出 |
|---|---|---|
| 基线 | `node tests/web/run-all.js` | `全部 51 组通过` |
| tech/notes 首页面 | `node --check client/workbench/pages/tech/notes/index.js`；`node --test tests/web/wb-tech.test.js tests/web/wb-view.test.js tests/web/wb-pages.test.js` | 通过 48 项、43 项，失败 0 |
| 首页面 web 全量 | `node tests/web/run-all.js` | 首次 `✗ wb-boot.test`（notes/browser.js 未预载）；补 PRELOAD 2 行后恢复 |
| tech 四列表页 | `node --test tests/web/wb-boot.test.js tests/web/wb-tech.test.js tests/web/wb-view.test.js tests/web/wb-pages.test.js` | 补 snippets/interview/resources PRELOAD 后 `fail 0` |
| tech 三详情页 | `node --test tests/web/wb-tech.test.js tests/web/wb-view.test.js tests/web/wb-boot.test.js` | `通过 48 项，失败 0` |
| profile | `node --test tests/web/wb-boot.test.js tests/web/wb-pages.test.js` | 补 settings PRELOAD 后 `通过 43 项，失败 0` |
| life 四页 | `node --test tests/web/wb-boot.test.js tests/web/wb-life.test.js` | 补 reading/fitness/schedule PRELOAD 后 `通过 40 项，失败 0` |
| projects/insights | `node --test tests/web/wb-boot.test.js tests/web/wb-p5.test.js` | 补 projects/insights PRELOAD 后 `通过 30 项，失败 0` |
| tools | `node --test tests/web/wb-boot.test.js tests/web/wb-tools.test.js` | 首跑缺 browser-template 预载；补 1 行后 `通过 48 项，失败 0` |
| 新交互断言 | `node --test tests/web/wb-interaction.test.js` | `pass 2 / fail 0` |
| web 全量 | `node tests/web/run-all.js` | `全部 52 组通过`，退出码 0 |
| 功能类门门禁 | `node tests/features/run-all.js` | `51 / 51 功能类套件通过`，退出码 0 |
| 端到端 | `node tests/e2e-upup.js` | `端到端验收完全通过：5/5 入口可用（含 wiki 200）`，退出码 0 |

## 六、真实浏览器路径探针（临时脚本，验证后已删除）

为验证「功能类确实挂在重绘后的新容器上、setData 重挂不递归」，写两个临时探针（均在 `apps/upup/test-results/`，验证后删除）：

1. `probe-browser-mount.js`：在 vm 沙箱里按 wb-boot 的加载顺序跑 browser.js，但给 DOM 节点加真实语义的 `querySelector`。输出：
   - `OK dashboard 渲染文本长度=30`
   - `OK profile 渲染文本长度=28`
   - `OK notes 渲染文本长度=31`
   - `OK tools 渲染文本长度=26`
2. `probe-feature-mount.js`：原生 require 页面，把 render 节点放进带 querySelector 的根，onMount 后触发 setData，验证功能实例数量不变、不抛 RangeError。输出：
   - `OK dashboard features=2 afterSetData=2`
   - `OK profile features=1 afterSetData=1`
   - `OK notes features=1 afterSetData=1`
   - `OK notes-detail features=0 afterSetData=0`（详情页无列表功能，符合）
   - `OK tools features=0 afterSetData=0`（未选中工具，符合）

两个临时脚本均已 `Remove-Item` 并确认 `Test-Path = False`；未进入 commit。

## 七、改动范围与未改动项

commit 只 add `apps/upup/client/workbench/**` 与 `apps/upup/tests/web/wb-interaction.test.js`。

未改：`apps/upup/tests/web/**` 其它文件（含 dom-stub.js）、server / wiki / engine / CSS / withTheme / cjs-loader / 路由表；dashboard/index.js、tech/index.js、life/index.js 三个页面未改。工作区原有他人未提交的 `docs/wiki/projects/flashrag/*.md`（11 个文件）始终未 add、未修改。

## 八、Commit 与推送

- Commit message：`refactor(workbench): 18 页接入功能类并补交互断言`
- 只暂存 `client/workbench/**` + `tests/web/wb-interaction.test.js`，随后 `git push origin main`。
- 短 SHA 见最终答复。

---

# 审查后修复报告（2 Important + 可选 Minor）

## R1. Important 1：三个详情页 render 退化为只读占位

审查指出：`notes/detail.js`、`snippets/detail.js`、`interview/detail.js` 的 render 只剩 label + 只读 input(value) + pre，`onTitle/onContent/onCategory/onSave/onDelete/onTogglePreview` 等事件方法全部成为死代码；harness 测试因直接调事件方法而全绿。

选择**优先方案**：在 render 内恢复真实可编辑表单，并用 `ui.el` 的 `on*` 属性或 `addEventListener` 把控件事件绑到页面**已有**事件方法（方法名与字段均已逐文件读源码确认，非凭空猜测）：

- `notes/detail.js`：标题 input → `onTitle`（`detail.value`）；分类按钮 → `onCategory`（`currentTarget.dataset.key`，来自 `state.categories[].key`）；标签 input → `onTags`；内容 textarea → `onContent`；预览按钮 → `onTogglePreview`；保存/删除按钮 → `onSave` / `onDelete`（删除按钮仅 `isEdit` 时渲染）。预览态仍用 `wb-record-preview` pre 展示 `state.html`，编辑控件不受影响；未新增 class，沿用页面/样式表中已有的 `wb-field`/`wb-input`/`wb-textarea`/`wb-choice-row`/`wb-actions`/`btn`/`is-active`/`wb-label`/`wb-muted`。
- `snippets/detail.js`：标题 → `onTitle`；语言按钮 → `onLanguage`（`state.languages[].key`）；描述 → `onDescription`；标签 → `onTags`；代码 textarea → `onCode`（行数标签读 `state.lineCount`）；收藏/复制/保存/删除 → `onToggleFavorite`/`onCopyCode`/`onSave`/`onDelete`。
- `interview/detail.js`：题目 → `onQuestion`；分类/难度按钮 → `onCategory`/`onDifficulty`（`state.categories[].key`、`state.difficulties[].key`）；答案 textarea → `onAnswer`；收藏/标记复习/保存/删除 → `onToggleStar`/`onMarkReviewed`/`onSave`/`onDelete`；复习次数文案读 `state.reviewCount` / `state.lastReviewedText`。

未引入新 class；没有改动三个页面的 data 字段、事件方法或 feature 容器（这三个详情页本轮没有 feature 容器）。

`wb-pages.test.js` 与 `wb-tech.test.js` 的详情页断言保持全绿（未改测试）。

## R2. Important 2：tools 页 onChoose 入口断裂

`pages/tools/index.js` 工具卡点击回调调用 `this.onChoose(...)`，但页面只定义了 `onOpen(e)`，全仓无其他 `onChoose`。核对 `:142` 调用参数为 `{ currentTarget: { dataset: { id: item.id } } }`，与 `onOpen(e)` 的 `e.currentTarget.dataset.id` 签名完全匹配，因此采用**优先的最小改动**：把 `onChoose` 直接改为 `onOpen`，不新增转发函数。

## R3. Minor 取舍（按本轮指示均不实施）

- `pages/tech/notes/index.js` 中未使用的 `const raw = stores.techNotes.find(item.id)`：审查者称在 `:2290`，非本任务引入，记为遗留，未改。
- 15 页各复制约 40 行 setData 包装（约 600 行）：本轮不抽公共 helper，风险收益不划算，记为已知取舍。
- tools 页每次 setData 无条件重挂工具功能会重置 mode/flags：记为 Minor 遗留（正常工具操作不触发 setData），未改。
- `wb-interaction.test.js` 补一条用例：造带 `querySelector` 的最小 root（按 id 从 dom-stub 的 `document` 取容器），先 `onOpen({json})` 并渲染使 10 个功能容器注册，再 `onMount(root)`，断言 `features.length >= 1`；触发一次 `page.setData({query:'abc'})` 后再断言数量不增，防止包装链导致重复挂载。未改 `dom-stub.js`。

## R4. 验证（实际输出摘要）

1. `cd apps/upup && node --test tests/web/wb-pages.test.js tests/web/wb-tools.test.js tests/web/wb-interaction.test.js`
   - `wb-pages.test.js` 通过 43 项、失败 0；`wb-tools.test.js` 通过 48 项、失败 0；`wb-interaction.test.js` 含新增用例共 4 个测试，`pass 4 / fail 0`。
2. `cd apps/upup && node tests/web/run-all.js`
   - 末尾输出 `全部 52 组通过`，其中 wb-tech 48/48、wb-tools 48/48、wb-interaction 通过。
3. `cd apps/upup && node tests/features/run-all.js`
   - 末尾输出 `51 / 51 功能类套件通过`。
4. `cd apps/upup && node tests/e2e-upup.js`
   - `端到端验收完全通过：5/5 入口可用（含 wiki 200）`。
5. 最小浏览器探针（临时 `apps/upup/.detail-probe.js`，dom-stub + wb-harness 模拟 render 后 DOM）：
   - notes：`input=2 textarea=1 可点击容器=1`，绑定 input 的控件=3、绑定 click 的按钮=1 → PASS
   - snippets：`input=3 textarea=1 可点击容器=1`，绑定 input 的控件=4、绑定 click 的按钮=1 → PASS
   - interview：`input=1 textarea=1 可点击容器=2`，绑定 input 的控件=2、绑定 click 的按钮=2 → PASS
   - 三页均确认存在可编辑控件且 input/click 事件已绑定（非只读占位）。临时脚本已删除，`Test-Path = False`。

## R5. 改动范围与提交

只改本任务允许的 5 个文件：三个详情页、`pages/tools/index.js`、`tests/web/wb-interaction.test.js`，以及本报告。工作区原有未跟踪/他人修改的 `docs/wiki/projects/flashrag/*.md` 未 add、未修改。Commit message 中文，commit 后立即 `git push origin main`。
