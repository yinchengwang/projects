# B0 功能类契约验证结论笔记

日期：2026-12-02
批次：B0（契约验证批次，Task 1–6）
关联计划：`docs/superpowers/plans/2026-12-02-frontend-feature-modules-plan.md`
关联设计：`docs/superpowers/specs/2026-12-02-frontend-feature-modules-design.md`

本笔记是 B0 的收尾产物，只记录已发生的事实，供 B1–B4 实施者参考。B0 已交付：Task 1 测试脚手架与架构护栏、Task 2/3/4 三个样板功能类（todo / mood / game2048）、Task 5 搬家验证、Task 6 dashboard 页面接入。全程零 npm 依赖、零构建，现有测试一字不改且门禁全绿。

## 一、三个样板的实际搬动成本

三个样板都遵循同一形状：`shared/features/<功能>/core.js`（零 DOM 逻辑核）+ `browser.js`（浏览器渲染层），`browser.mount(container, opts)` 返回 `{refresh, unmount, core}`。实测搬动时**只改调用与容器，不改功能类本身**。

### 1. todo（`shared/features/todo/{core.js,browser.js}`）

- 页面接入：`client/workbench/pages/dashboard/index.js` 的 `render()` 只输出 `id="wb-todos"` 容器节点，`onMount` 里一行 `todoFeature.mount(box.todos, {...})` 挂到该容器，`onUnmount` 统一 `unmount()`。
- 搬家验证：`tests/features/todo-move.test.js`（2 个用例）把同一个 fake list store 挂到两个容器，在 c1 勾选后 store 变为 `done:true`，`h2.refresh()` 后 c2 的 `wb-check` 带 `is-done`；两个容器 `unmount()` 互不干扰。

### 2. mood（`shared/features/mood/{core.js,browser.js}`）

- 页面接入：同理挂在 `id="wb-moods"` 容器，class 名沿用 `wb-moods / wb-mood / is-active`。
- 搬家验证：`tests/features/mood-move.test.js`（1 个用例）把同一个 fake mood store 挂到两个容器，在 c1 点第 3 级按钮后 `h2.refresh()`，c2 恰好 1 个 `is-active` 且 `data-level === "3"`。

### 3. game2048（`shared/features/games/game2048/{core.js,browser.js}`）

- core 注入 `engine` + `adapter`，真实引擎在 `shared/games/game2048.js`，core 不直接引用页面；browser 注入 `getContext` / `getSize`，canvas 绘制、键盘注册与卸载都收在渲染层。
- 样板证明了 **canvas 类功能也可搬**：mouse/keyboard 与绘制都通过注入解耦，dom-stub 环境用调用计数代替像素断言。
- 已知缺口：最佳分存档（`gameStorage.get2048BestScore`）是原页面逻辑，本批次未搬；链路已透传 `mount(..., {bestScore})` → `core.create({..., bestScore})` → `engine.createInitialState(bestScore)`，实际存档值**留待 Task 14 页面接入时由外部传入**。

### 结论

搬动成本 = **新页面 `onMount` 加一行 `mount` + 一个容器节点**，不需要复制渲染代码或数据代码，也不需要改功能类。契约成立。B0 门禁实测：功能类 9/9 套件通过、web 51/51 组通过、e2e 5/5。

## 二、B0 发现的计划笔误与时序问题

以下几处都是计划简报与工程实际的偏差，均已由控制器裁决并记录到计划文档，这里如实复述，供后续任务直接采用裁决后的口径。

| 任务 | 计划原文 / 预期 | 实际情况 | 裁决与处理 |
|---|---|---|---|
| Task 1 | `feature-harness.js` 的 `loadModule` 用两级 `..` | 从 `tests/features/helpers/` 到 `apps/upup` 需三级 `..`；同文件的 `FEATURES_ROOT` 本就是三级，两级会解析到错误路径 | 改为 `path.resolve(__dirname, "..", "..", "..", relPath)`，JSDoc 与三级口径自洽 |
| Task 2 | 测试用 `container.children.filter(...)` 查 `wb-todo-row`；断言优先级文案「一般」；用 `innerHTML = ""` 清空 | 行在 `wb-todos` 内层，直接子节点 filter 查不到；`constants.priority("med").label` 是「中」（「一般」是 mood 的文案）；dom-stub 节点是普通对象，`innerHTML` 赋值不动 `children` | 改测试为深度遍历 `collectByClass` 查 `wb-todo-row`、文案断言改「中」；实现保留 `clearChildren` 逐节点 `removeChild` 兼容桩，不改 core 语义、不丢 `wb-todos` 容器 |
| Task 3 | mood 测试按子串匹配 class | 子串会把 `wb-moods` 容器也算成 `wb-mood` 按钮（6 个而非 5 个），active 过滤可能选错节点 | 改用**精确 token 匹配**（`className.split(/\s+/)` 找整 token）；`clearChildren` 同 Task 2 兼容桩 |
| Task 4 | 按简报 API 直写：取 `result.state`、`game.grid` / `game.best` / `game.won`、`engine.isGameOver(game)`、移动前判胜、`innerHTML` 清空 | 真实引擎 `engine.move(state, direction)` 原地改 state，只返回 `{moved, mergedTile}`；真实字段是 `board` / `bestScore` / `hasWon`；没有 `engine.isGameOver`；胜利要在移动后判；`innerHTML` 在桩里无效 | core 内部做**最小适配**（读真实字段、判胜移到 `engine.move` 之后、`adapter.isOver` 兜底、`clearChildren`），**vm 对外字段保持简报口径**（`grid` / `best` / `hasWon`），测试代码不改 |
| Task 6 | require 三层 `..`；`onMount` 直接 `root.querySelector(...)`；删 5 个事件方法与待办/心情 setData 字段；未按 setData 重绘时序；PRELOAD 未含功能类 | 页面到 `apps/upup/shared` 需四层 `../../../../`；dom-stub 的 `document.body` 没有 `querySelector`；旧 `wb-pages.test.js` 有 20+ 处依赖事件方法与字段；workbench 的 `draw()` 每次 setData 清空重建 DOM，首次挂载会落在随后被摘除的旧容器上；cjs-loader 同步 require 缺预载会崩 | require 按四层修正；`__findFeatureBox` 做方法存在性检查，取不到就走 stores 快照兜底；保留兼容薄包装与快照字段；`onMount` 包装 `setData`，重绘后重挂功能并保留 `showAll`（`remounting` 重入守卫 + `__assignData` 防递归）；`PRELOAD` 按 core→browser 补 4 行 |

### 契约结论

**「渲染代码逐字迁自原页面 + class 名不变」是契约成立的关键**——旧断言里查 DOM 的用例因此无需改动。测试桩与真实 DOM 的差异（`innerHTML`、`querySelector`）不是功能缺陷，需在功能类 / 页面里用兼容写法吸收（`clearChildren`、方法存在性检查、`__assignData`），而不是改测试或改契约。

另有一处计划级收紧（预检阶段即修正）：设计 §4.2 写「core 及其依赖链不含 DOM 字样」，但 `shared/workbench/stores.js → shared/core/storage.js` 源码文本含 `localStorage`（加载期不调用）。落地口径改为：文本护栏只扫功能自己的 `core.js`；行为护栏在删除 DOM 全局的子进程里 `require` 并跑 `view()`。

## 三、B1–B4 可复用的接入范式

给后续批次实施者照做的顺序：

1. 先跑该批旧测试确认基线绿（一字不改）
2. `core.create({store|api|engine,...})` → `{view, ...动作}`，零 DOM
3. `browser.mount(container, {...})` → `{refresh, unmount, core}`，只 require `shared/`
4. 写 core 测试（无 DOM）+ browser 测试（dom-stub）+ 搬家测试（两容器）
5. 页面 `render` 输出容器节点；`onMount` 挂功能、`onUnmount` 卸载
6. 若页面 `setData` 会重绘整树（workbench 系），需包装 `setData` 重挂并保留状态
7. `PRELOAD` 按 core→browser→页面 顺序补齐
8. 跑该批旧测试 + features 全量，仍绿才 commit

## 四、旧断言兼容做法（Task 6 的具体经验）

- **保留页面旧事件方法为薄包装**：`onToggleTodo` / `onCyclePriority` / `onAddTodo` / `onToggleAllTodos` / `onSetMood` 不删，内部调 stores，**有 `feature.core` 时优先调 core**，再写回页面 data；harness（无 DOM 挂载、`features` 为空）里直接走 stores 并 `refresh()`。
- **保留 setData 快照字段**：`todoItems` / `todoOpenCount` / `todoTotal` / `todoMoreCount` 与 `moodLevels` / `moodToday` / `moodLabel` 继续由 `refresh()` 或快照写回产出，字段形状与功能类 vm 对齐（todo 含 `barColor` / `categoryLabel`）。写快照时用 `__assignData()` 只改 `data` / `state`、不触发整树重绘，避免清空刚挂好的功能节点。
- **不会双重触发**：真实浏览器里功能类按钮绑定的是自己的事件处理函数，页面的薄包装只在 harness 测试路径起作用，用户不会直接触发它。
- **重挂保留状态**：`onMount` 幂等包装 `setData`（用函数引用判定，避免 CJS 单例二次进入形成包装链），每次整树重绘后先 `unmount` 旧功能，再把旧 `core.state.showAll` 写回新实例；`remounting` 重入守卫 + `__assignData` 防止「写快照 → 重挂 → 写快照」无限递归。`onUnmount` 由 `withTheme` 转发，切页时（workbench `loadPage`）显式调用以统一卸载。
- **测试桩兜底**：`__findFeatureBox` 检查 `root.querySelector` 是否存在，取不到容器则 `features` 为空，走 stores 快照，harness 里 `wb-view` / `wb-pages` 的 DOM 形状与数据断言都保持通过。
