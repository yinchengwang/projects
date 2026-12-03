# 前端功能类化与测试补齐 —— 整体验收与总结

日期：2026-12-03
范围：`apps/upup/`（16 个任务 / B0–B4 五个批次，Task 1–16）
关联计划：`docs/superpowers/plans/2026-12-02-frontend-feature-modules-plan.md`
关联设计：`docs/superpowers/specs/2026-12-02-frontend-feature-modules-design.md`
前序笔记：`docs/superpowers/notes/2026-12-02-feature-contract-validation.md`（B0 契约验证）

本笔记是这条计划的收尾产物。只记录**已发生、已实测**的事实，供后续维护与小程序复用参考。

## 一、完成范围

### 1.1 功能类：52 个目录

`shared/features/<功能>/{core.js, browser.js}`，两层一目录。按域拆分：

| 域 | 数量 | 目录 |
|---|---|---|
| workbench | 13 | todo、mood、capture、notes、snippets、interview、resources、reading、fitness、schedule、projects、insights、settings |
| tools（workbench 内） | 10 | json-format、json-minify、base64、url-codec、timestamp、uuid、hash、color、regex-test、diff |
| knowledge | 10 | excerpt、five-year、graph、interview-bank、interview-mock、interview-tracker、quiz、radar、review、roadmap |
| trip | 3 | trips、new-trip、trip-detail |
| games | 5 | game2048、snake、sudoku、match3、leaderboard |
| aitimer | 2 | doc、series |
| study | 9 | session、unit、library、settings、supply、today、answer、review、rounds |

13 + 10 + 10 + 3 + 5 + 2 + 9 = **52**。

### 1.2 页面接入：40 页

| 批次 | 模块 | 页数 | 说明 |
|---|---|---|---|
| B0（Task 6） | workbench/dashboard | 1 | 样板页，todo + mood 双功能 |
| B1（Task 10） | workbench | 15 | 列表/表单页 12（notes、snippets、interview 三个列表 + resources、reading、fitness、mood、schedule、projects、insights + profile + tools）+ 详情页 3（notes/snippets/interview，只 require core） |
| B2（Task 12） | knowledge | 10 | excerpt、graph、radar、five-year、roadmap、quiz、review、interview-bank/-mock/-tracker |
| B3（Task 14） | trip / games / aitimer | 9 | trip 3 + games 4（snake/sudoku/match3/leaderboard）+ aitimer 2（doc/series） |
| B4（Task 15） | study | 5 | session、unit、library、settings、supply（在册页） |

合计 1 + 15 + 10 + 9 + 5 = **40 页**。

未接入的页面（有意为之）：workbench 的 `tech/`、`life/` 两个聚合入口；games 的 `index`（入口卡片）、
`history`（历史列表）、`game2048`（样板页只做到功能类，页面接入留作后续）；aitimer 的 `index`
（三集合概览页，与 `series` 功能类的「单系列」契约不符）；study 的 today/answer/review/rounds
四页（P2/P3 已退役，功能类保留但页面下线，`tests/study` 护栏要求文件在册）。

三个 workbench 详情页（`tech/notes/detail`、`tech/snippets/detail`、`tech/interview/detail`）
只 require `core.js` 取数据，不挂 `browser.js` —— 它们的渲染是纯表单，抽渲染层没有收益。

### 1.3 测试：108 个套件

```
tests/features/          108 个 *.test.js
  ├─ *-core.test.js       52
  ├─ *-browser.test.js    52
  ├─ todo-move.test.js     1
  ├─ mood-move.test.js     1
  ├─ architecture-guard.test.js  1
  └─ study-loading-order.test.js 1
```

交叉验算：52 × 2 + 2 + 1 + 1 = **108**。一键跑 `cd apps/upup && node tests/features/run-all.js`。

### 1.4 门禁实测（本次验收实跑）

| 门禁 | 命令 | 结果 |
|---|---|---|
| 功能类 | `node tests/features/run-all.js` | **108 / 108 套件通过** |
| web | `node tests/web/run-all.js` | **全部 54 组通过** |
| study | `node tests/study/run-all.js` | **123 / 124 套件通过**（唯一失败与本次改动无关，见下） |
| server | `node --test tests/server/*.test.js` | **56 / 56 通过**（tests 56 / pass 56 / fail 0） |
| e2e | `node tests/e2e-upup.js` | **5 / 5 入口可用**（含 wiki 200） |

study 的 1 例失败：`✖ 切换 Python 后 loader 的 NumPy 警告随同一份单元映射更新` ——
本机 NumPy 版本是 2.5.5，该用例的基线断言按 2.1.3 写死，属环境版本漂移，与本计划无关。

### 1.5 抽检：「改到别的界面只要改调用」

**做法**：在 `client/workbench/pages/profile/index.js` 的 `onMount` 末尾**临时**加一行，把 todo
功能类挂到 profile 页的 `#wb-profile-settings` 容器上（同一份 `stores.todos`），然后跑
`node --test tests/web/wb-view.test.js` 与 `node --test tests/features/todo-move.test.js`。
验证后已移除该行（`git diff` 为空，工作区无残留）。

**结果**：两处并存无冲突，两个套件均全绿。

```
wb-view.test.js     tests 4 / pass 4 / fail 0
todo-move.test.js   tests 2 / pass 2 / fail 0
```

顺带跑了 `wb-interaction.test.js`（2/2）与 `wb-pages.test.js`（全过），确认 profile 页原有断言
与 setData 重挂链路没有被这次临时挂载扰动。

**结论**：契约成立 —— 换界面只需在 `onMount` 改一行 `mount(容器)`，功能类本身零改动；
同一 store 被两个容器同时消费时，各自 `refresh()` 即可同步，`unmount()` 互不干扰
（这条正是 `todo-move.test.js` / `mood-move.test.js` 在护栏住的）。

## 二、三层测试结构

| 层 | 文件 | 环境 | 断言什么 | 拦住什么 |
|---|---|---|---|---|
| L1a 逻辑核 | `tests/features/<功能>-core.test.js` | 纯 Node，无 DOM | `create()` 出来的 vm 形状与动作语义（勾选、循环优先级、翻页、计分、SM-2 排程……） | 逻辑回归 |
| L1b 渲染层 | `tests/features/<功能>-browser.test.js` | `tests/web/dom-stub.js` | 挂载后节点/class 正确、事件绑定生效、`unmount()` 清空容器 | 渲染与摘除泄漏 |
| L2 搬家 | `todo-move.test.js`、`mood-move.test.js` | dom-stub，两个容器 | 同一 store 挂两处：一处改，另一处 `refresh()` 后同步；卸载互不影响 | 功能类偷存单例、绑死容器 |
| L3 架构护栏 | `architecture-guard.test.js` | 文本扫描 + 子进程 | 4 条见下 | 分层被侵蚀 |
| L3 加载顺序 | `study-loading-order.test.js` | 按 `client/study/index.html` 真实 `<script>` 顺序 | 页面能拿到功能类、能挂上 | 浏览器路径静默失效 |

**架构护栏 4 条**（`tests/features/architecture-guard.test.js`）：

1. `browser.js` 不得 `require(...client/...)`（正则扫全部 require，不止顶行）；
2. `core.js` 自身源码（剥注释后）不含 `document.` / `window.` / `localStorage` / `indexedDB` /
   `requestAnimationFrame` / `getBoundingClientRect`；
3. 删掉 DOM 全局的**子进程**里仍能 `require` core 并导出 `create`（行为护栏，只验加载期）；
4. 每个功能目录 `core.js` 与 `browser.js` 必须成对存在。

护栏 2 只扫功能自己的 `core.js`，不扫依赖链 —— 因为 `shared/workbench/stores.js →
shared/core/storage.js` 的源码文本里确实有 `localStorage`（加载期不调用），按「依赖链无 DOM
字样」的口径执行会让 todo/mood 永远过不了。这是计划预检时就修正的口径。

**为什么需要 L3 加载顺序这条**：dom-stub 测的是 `require` 路径，浏览器走的是 `<script>` 全局
路径。两者不一致时，Node 全绿而真实浏览器全空白 —— B3/B4 各踩了一次（见下节缺陷 4、5）。

## 三、实施过程中发现并修复的真实浏览器缺陷

这是本计划最有价值的部分：**Node 测试全绿，但真实浏览器里功能是坏的**。八条都在实施/审查中
实际复现、修复并补了护栏。

### 1. dashboard 的 setData 重挂无限递归（栈溢出）

workbench 的 `draw()` 在每次 `setData()` 后清空重建 `#app-main`。为让功能类挂在新容器上，
`onMount` 包装了 `this.setData`：先 `unmount` 旧实例，再从当前 DOM 重挂。但重挂后写回快照又会
触发 `setData` → 再重挂 → 再写快照，**无限递归直到栈溢出**，页面白屏。

修法：`remounting` 重入守卫 + `__assignData()`（只写 `data`/`state`，不触发 `draw`）。
Node 测试为什么没发现：harness 的 `setData` 不 `draw`，且没有真实 `querySelector`。

### 2. knowledge 的 `loadPage` 末尾多余 `draw()` 导致 10 页首屏空白

`client/knowledge/browser.js` 的生命周期是 `attach → onMount → onLoad → onShow → draw()`。
`onMount` 里的 `refresh()` 已通过 `setData` 触发过一次 `draw`，功能类已经挂在 DOM 里；末尾
再 `draw()` 会清空重建整棵树，**把刚挂好的功能容器摘掉** —— 10 个改造页首屏全空。

修法：删掉 `loadPage` 末尾的 `draw()`（前提逐页核实过：每个页面的 `onMount` 内都有 `setData`
触发 `draw`），并补一条**走真实 `loadPage` 流程**的首屏非空断言。同样的病灶在 trip / games /
aitimer 三个 `browser.js` 里各有一份，Task 14 一并删掉。

### 3. knowledge 4 页对象字面量重复 `onMount`/`onUnmount`，旧版覆盖新版

`review`、`graph`、`radar`、`interview-mock` 四页的对象字面量里各有**两份同名方法**：先写的新版
（含 `__mountFeatures`），后面又跟了一份旧版。JS 字面量后者覆盖前者，**实际生效的是旧版**，
于是 canvas `destroy`、`stopTimer`、功能类卸载全都不执行。

修法：删掉后定义的旧版，把 canvas 销毁与定时器停止合并进唯一一份。护栏：按
`^\s*onMount\s*[:(]` / `^\s*onUnmount\s*[:(]` 逐页计数，每页恰好一份。

### 4. games 4 页 + aitimer 2 页的旧 render 根节点缺 `id`，功能类根本没挂载

功能类靠 `root.querySelector("#gm-feature-root")` 找容器。这 6 个页面的旧 `render()` 根节点
**没有 id**，`querySelector` 返回 `null` → `features = []` → 功能类一次都没 mount。而页面看起来
「有内容」，是因为旧 render 的占位还在 —— **首屏非空是假象**。

修法：给旧 render 根补 id 自举；护栏是真实 `querySelector` 探针，逐页断言 `features.length === 1`。

### 5. study 5 页的 `feature` 常量在 IIFE 顶部固化为 `null`

`client/study/index.html` 里 `<script>` 顺序是**页面脚本在前、功能类脚本在后**。页面在 IIFE
顶部写 `const feature = window.StudyHubFeatures.session || null`，求值时功能类还没加载，
常量永远是 `null` —— 浏览器路径接入全部失效。

修法：改成 `render` 时求值 `currentFeature()`。护栏：
`study-loading-order.test.js` 按 `index.html` 的真实顺序加载，做过变异验证（把求值挪回顶部，
5/5 全红）。

### 6. workbench 三个详情页 render 退化为只读占位，表单事件方法成死代码

接入功能类时把详情页的 `render()` 简化成了只读展示，但 `onInput` / `onSave` / `onDelete`
等方法还在 —— 页面能显示，却不能编辑。这是审查发现的：**测试只断言「渲染出节点」，没断言
「能编辑」**。

修法：恢复可编辑表单并绑定真实事件方法；`wb-interaction` 补浏览器挂载用例。

### 7. match3 回合结算不同步 goals，真实引擎永远无法通关

`swap()` 里消除、计分、下落都做了，但**没有把消除结果写回 `game.goals`**，于是
`engine.checkGoalsComplete(game)` 永远返回 false —— 玩到死也过不了关。

修法：加 `syncGoals()`，每轮消除后同步目标进度；补「真实引擎连续消除直到通关」的断言。

### 8. graph 注入组件的边字段 `{from,to}` vs `{source,target}` 不匹配，连线全丢

`knowledge/graph/core.js` 内部读 `l.source` / `l.target`（D3 风格），但注入的组件按
`{from, to}` 给边 —— 字段名对不上，**画布上有节点没有一条线**，且不报错。审查发现后统一到
`source`/`target`。

### 这八条的共同教训

1. **Node 绿 ≠ 浏览器可用**。dom-stub 与真实 DOM 的差异（`innerHTML`、`querySelector`、
   生命周期时序、`<script>` 加载顺序）恰好是故障高发区，必须有一条「走真实加载流程」的断言。
2. **断言要断言行为，不是断言形状**。「render 出了节点」放过了缺陷 6；「首屏非空」放过了缺陷 4。
3. **同名方法重复定义不会报错**，只会静默覆盖（缺陷 3）。这类问题只能靠结构性 grep 护栏。

## 四、已知取舍与遗留

### 4.1 明确不做（有意取舍）

| 项 | 取舍 | 理由 |
|---|---|---|
| 15 个 workbench 页各复制约 40 行 `setData` 包装（合计约 600 行） | 不抽公共 helper | 抽出来的抽象要覆盖 15 种不同容器/快照形状，风险收益不划算；同构代码可读性尚可 |
| 功能类只复用逻辑，不复用渲染 | 保持 | 小程序侧必须有自己的 wxml；强行复用渲染会把 `client/` 拖进 `core` 的依赖面 |
| `tools` 页 10 个工具功能类共用一页 | 保持 | 一个页面 10 个容器常驻，由 `onMount` 挂当前选中的那个 |
| study 4 个退役页（today/answer/review/rounds）功能类保留但不接页面 | 保持 | `tests/study` 护栏要求文件在册；删了会破旧测试 |

### 4.2 Minor 遗留（记录在案，本轮不修）

- **`set()` 无 level 校验**（mood core）：传越界 level 不报错，只是 vm 里查不到标签。
- **`toast` 去 emoji 依赖脆弱**（mood browser）：靠字符串处理取文案，emoji 改了会漏。
- **非法 base64 / URL 尽力还原未锁测试**（tools）：还原策略没有测试固定，未来可能被无意改动。
- **`timestamp` 负数输入、`diff` 超长输入**（tools）：边界未覆盖。
- **`tools` 页 `setData` 会重置当前工具的 mode/flags**：正常工具操作不触发 `setData`，暂不影响。
- **`interview-mock` 计时器切题不停止**：`unmount` 会停，但切题路径不停。
- **`interview-tracker` 状态大小写判断**：store 里存的是大写，比较用小写，靠 `toLowerCase` 兜。
- **`five-year` 日期解析**：`quickCheck` 按简化口径解析，不处理非法日期。
- **`graph` / `radar` 的 `__graph` / `__radar` 死分支**：页面里还留着旧实例字段，已无读者。
- **`onChanged` 快照滞后**（knowledge 等 10 页）：回调里不立即写快照，等下一轮 `refresh()`。
- **`snake` 的 `computeScore` 重复扣分**：时间惩罚在一次结算里可能被算两次。
- **`aitimer` 错误态无返回链接**：加载失败时只能靠浏览器后退。
- **study 的 4 个退役页无页面接入**，只有功能类测试覆盖。
- **`pages/tech/notes/index.js` 的死变量 `const raw = stores.techNotes.find(item.id)`**：非本次
  引入，保留不动。

## 五、给后续小程序复用的说明

### 5.1 能复用：`core.js`

`core.js` 是零 DOM 的逻辑核，数据全靠注入：

```js
const core = require("shared/features/<功能>/core.js").create({
  store: myStore,   // 或 api / engine / ui，按功能而定
  /* 其余选项 */
})
core.view()         // -> 纯 vm（可序列化）
core.someAction(id) // -> 新 vm；方法不原地改状态
```

小程序侧接入形态：

```js
const page = {
  data: { vm: null },
  onLoad() {
    this.core = require('../../../../shared/features/todo/core.js').create({ store })
    this.setData({ vm: this.core.view() })
  },
  onToggleTodo(e) {
    this.setData({ vm: this.core.toggle(e.currentTarget.dataset.id) })
  }
}
```

**不可复用：`browser.js`**。它是 DOM 渲染层（`document.createElement` + 事件绑定），
小程序要用自己的 wxml + `setData(core.view())` 重新写一份渲染。功能类化省下的是**逻辑与测试**，
不是模板。

**跨端复用前先跑一遍护栏**：`node tests/features/architecture-guard.test.js` 确认目标 `core.js`
确实零 DOM。52 个目录都已过。

### 5.2 移植成本

搬一个新界面到另一个端，工作量是：

1. 写一份渲染（web 复用现成 `browser.js` 的 class 名即可；小程序写 wxml）；
2. `onMount` 里 `mount(容器)`、`onUnmount` 里 `unmount()`；
3. 传对 store / api（`core.create` 的 opts 就是唯一的数据契约）。

功能类本身**一行不改** —— 这一条已被 B0 三样板、Task 5 搬家测试、Task 16 抽检共同验证：
同一 store 挂两个容器能同步、卸载互不干扰。

### 5.3 加载通道备忘

- web 侧 workbench / knowledge / trip / games / aitimer 走 `client/cjs-loader.js`，
  新增功能类必须在模块 `browser.js` 的 `PRELOAD` 里按 **core → browser** 顺序补两行；
- web 侧 study 走 UMD + `<script>` 全局（`window.StudyHubFeatures.<功能>`），页面里必须在
  **渲染时**求值，不能缓存成常量；
- 小程序侧两条都不适用，直接 `require` core。
