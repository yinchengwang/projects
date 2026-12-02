# 前端功能类化与测试补齐 —— 设计文档

- 日期：2026-12-02
- 状态：待评审
- 范围：`apps/upup/client/`（46 个页面）与 `apps/upup/shared/`（共用层），不涉及 `apps/upup/server/` 与 `apps/upup/wiki/`
- 前置：接续 `2026-11-30-upup-merge-design.md`（三进程已合并为 upup 单入口）

---

## 1. 背景与目标

### 1.1 现状（实测）

| 项 | 数值 | 说明 |
|---|---|---|
| 前端 JS 文件 | 85 个 | `client/` 下，不含 `shared/` |
| 页面 | 46 个 | workbench 18 / knowledge 17 / games 5 / trip 3 / aitimer 3 |
| 页面典型形态 | `withTheme({ data, render(state), onXxx(e) })` | **数据调用、渲染、事件三种职责混在一个文件** |
| 最大页面 | 291 行（`dashboard/index.js`） | 待办 + 心情 + 指标 + 快捷入口全在一个文件 |
| 测试文件 | 186 个 | web 51 / study 124 / server 11 |

**核心问题（用户原话）**：希望「单个功能都是一个文件，或者一个前端类里面的，这样我如果想要改这个功能到别的界面应该就只要改一下调用就可以了」。

**具体表现**：`client/workbench/pages/dashboard/index.js:105-246` 的待办逻辑（数据读写 + DOM 渲染 + 点击处理）与页面布局写在同一文件里。想把这个功能搬到别的页面，只能整段复制。

### 1.2 测试现状与真实缺口

**已有且强度足够**：

| 层 | 覆盖 | 强度 |
|---|---|---|
| `shared/core`（storage/store/id/date/format/theme） | 有专测 | 强 |
| `shared/*/stores.js`（12 数据域业务规则） | `wb-core` / `wb-life` / `wb-tech` / `kh-stores` / `trip-store` | 强 |
| `shared/games`（4 引擎 + 计分 + 存档迁移） | `games-engine` / `games-scoring` / `games-storage-migration` | 强 |
| 服务端 | server 11 + study 124 套件 | 强（鉴权/隔离/迁移/反代均有行为级测试） |
| 页面「能加载、能渲染」 | 各模块 `*-view.test.js` | 弱 |

**真实缺口（实测断言密度）**：

| 文件 | 行数 | assert 数 | 交互相关 |
|---|---|---|---|
| `wb-view.test.js` | 72 | 6 | **0** |
| `kh-view.test.js` | 143 | 27 | **0** |
| `trip-view.test.js` | 193 | 22 | **0** |
| `games-view.test.js` | 806 | 108 | 4 |

即：**页面层「点了按钮会怎样」几乎没有测试**，只有 `stores` 层兜底。功能类迁移期间若无交互测试，无法发现「事件绑到错元素」「调用参数传错」。

### 1.3 目标

1. 每个**功能**独立成一个文件（两层：逻辑核 + 浏览器渲染），页面只剩布局与组装
2. 搬到别的界面 = 在目标页面 `onMount` 加一行 `xxx.mount(容器)` + 一个容器节点
3. 逻辑核（`core.js`）**零 DOM、零 window**，可被小程序复用（`setData(core.view())`）
4. 每个功能类配行为级测试（逻辑核 + 渲染层），并加「可搬」架构护栏
5. 现有 186 个测试**一字不改仍全绿**（迁移安全网）

### 1.4 非目标

- 不改数据层：`shared/core/store.js`、`shared/*/stores.js` 接口一行不动
- 不改 `withTheme`、不改 `cjs-loader`、不改路由表、不改 PRELOAD 顺序
- 不引入构建工具、框架、任何 npm 依赖（仍是原生 ES2020 + CommonJS + `node:test`）
- 不改 CSS：class 名全部沿用
- 不动 `server/**`、不动 `wiki/**`（B4 只搬 study 的 9 个前端页面）
- 不追求覆盖率数字达标；不做截图/视觉回归测试
- **不做「一份渲染代码同时给浏览器和小程序」**——见 §5.2 的边界说明

---

## 2. 核心设计：两层功能类契约

### 2.1 目录结构

```
shared/features/
├── todo/
│   ├── core.js            逻辑核：数据操作 + 状态推导（零 DOM）
│   └── browser.js         浏览器渲染层：core + DOM + 事件
├── mood/{core.js,browser.js}
├── notes/{core.js,browser.js}
├── snippets/  interview/  resources/  reading/  fitness/  schedule/
├── projects/  insights/
├── tools/                 10 个离线工具，每个一目录
│   └── json-format/{core.js,browser.js}  ...
├── knowledge/
│   ├── quiz/  review/  graph/  radar/  excerpt/  five-year/  roadmap/
│   └── interview/{bank,tracker,mock}/
├── games/
│   └── game2048/  snake/  sudoku/  match3/  leaderboard/
├── trip/  new-trip/  trip-detail/
└── aitimer/ series/  doc/
```

**放在 `shared/` 而非各模块目录下的理由**：功能要能跨模块搬。`shared/` 是两端都可用、且 `cjs-loader` 已预加载的纯 JS 层；`client/workbench/` 页面 require 它，`client/knowledge/` 页面也能 require 同一份。

### 2.2 `core.js` 契约

```js
// shared/features/todo/core.js
"use strict"
const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")

/**
 * 创建待办逻辑核。
 * @param {{visible?: number, store?: object}} [opts] store 可注入（测试/小程序可换实现）
 * @returns {{view: Function, toggle: Function, cyclePriority: Function,
 *            add: Function, toggleAll: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.todos
  const state = { visible: options.visible || 3, showAll: false }

  /** 纯数据 → 视图模型（不含 DOM，小程序层直接 setData） */
  function view () {
    const all = store.getAll()
    const open = store.getOpen()
    return {
      title: "今日待办 · " + open.length + " 项未完成",
      items: (state.showAll ? all : all.slice(0, state.visible)).map(function (item) {
        return {
          id: item.id, title: item.title, done: !!item.done,
          priorityLabel: constants.priority(item.priority).label,
          priorityKey: item.priority
        }
      }),
      moreCount: all.length - state.visible,
      showAll: state.showAll
    }
  }

  function toggle (id) { store.toggle(id); return view() }
  function cyclePriority (id) {
    const item = store.find(id)
    if (!item) return view()
    const order = ["high", "med", "low"]
    store.update(id, { priority: order[(order.indexOf(item.priority) + 1) % order.length] })
    return view()
  }
  function add (title) {
    store.add({ title: title, done: false, priority: "med", category: "work", dueDate: null })
    return view()
  }
  function toggleAll () { state.showAll = !state.showAll; return view() }

  return {
    view: view, toggle: toggle, cyclePriority: cyclePriority,
    add: add, toggleAll: toggleAll, state: state
  }
}

module.exports = { create: create }
```

**硬约束**：

1. `core.js` 及其 require 链**不得出现** `document` / `window` / `localStorage` / `indexedDB` / `requestAnimationFrame` / `canvas`
2. 每个动作方法**返回新的视图模型**（而非 void）——这是小程序 `setData` 的天然形状
3. `store` 可注入，便于测试替换和小程序适配
4. 不做异步副作用（网络请求、定时器）——这些属于渲染层或调用方

### 2.3 `browser.js` 契约

```js
// shared/features/todo/browser.js
"use strict"
const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/**
 * 把待办功能挂到容器上。
 * @param {HTMLElement} container 挂载点
 * @param {{visible?: number, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ visible: options.visible })
  let destroyed = false

  function refresh () {
    if (destroyed) return
    container.innerHTML = ""
    renderNodes(core.view()).forEach(function (node) { container.appendChild(node) })
  }

  /** 把 core 的动作包成 DOM 事件处理器 */
  function action (fn) {
    return function (e) {
      fn(e.currentTarget.dataset.id)
      refresh()
      if (options.onChanged) options.onChanged()
    }
  }

  /** 视图模型 → DOM 节点（逐字复用原页面渲染代码，class 不变） */
  function renderNodes (vm) { /* ... */ }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; container.innerHTML = "" },
    core: core
  }
}

module.exports = { mount: mount }
```

**硬约束**：

1. 只依赖 `shared/`，**不得 require 任何 `client/` 下的文件**
2. `mount` 必须返回带 `unmount()` 的句柄；`unmount` 后 `refresh()` 必须是空操作
3. DOM 结构与 class 名**逐字沿用**原页面渲染代码（保证旧 view 测试仍通过）
4. 主题不掺和：由页面壳的 `withTheme` 负责

### 2.4 页面调用方（改动形态）

```js
// client/workbench/pages/dashboard/index.js — 改造后
const todo = require("../../../shared/features/todo/browser.js")

module.exports = withTheme({
  data: { title: "今日" },
  render: function (state) {
    // 只放页头、指标带、快捷入口、心情等其他布局
    return [ui.pageHead({...}), ui.statGrid(...), container("#wb-todos"), ...]
  },
  onMount: function (root) {
    const todosBox = root.querySelector("#wb-todos")
    this.features = [todo.mount(todosBox, { visible: 3, onChanged: () => this.refreshStats() })]
  },
  onUnmount: function () {
    (this.features || []).forEach(function (f) { f.unmount() })
  }
})
```

**「改到别的界面只要改调用」的成立形式**：在另一个页面的 `onMount` 里加一行 `todo.mount(另一容器)`，无需复制任何渲染/数据代码。

---

## 3. 迁移策略

### 3.1 B0：契约验证（3 个样板）

| 样板 | 形态 | 验证动作 |
|---|---|---|
| `todo` | 列表 + 行内操作（勾选/优先级/新增） | 挂到 `dashboard` 与 `profile` 两处，两处同时可用 |
| `mood` | 互斥按钮组 + 即时反馈 | 挂到 `dashboard` 与 `insights` 两处，状态同步 |
| `games/game2048` | Canvas + 定时器 + 存档 | 从 `games` 页搬到 `tools` 页仍能玩、分数进同一份存档 |

**门禁**：若任一功能搬动需要修改功能类本身（而非仅改调用），视为契约不成立 → 停止，先改契约再继续。

### 3.2 分批计划

| 批次 | 内容 | 页面数 | 验收门禁 |
|---|---|---|---|
| **B0 契约** | `shared/features/` 骨架 + todo/mood/game2048 三样板 + 搬家验证 | 3 | 3 页旧测试全绿 + 搬家演示测试 |
| **B1 workbench** | 12 数据域功能 + 10 离线工具 + 3 组件（capture-sheet 等） | 18 | `wb-view` / `wb-core` / `wb-life` / `wb-tech` / `wb-tools` / `wb-pages` / `wb-p5` 全绿 |
| **B2 knowledge** | quiz / review / graph / radar / excerpt / five-year / roadmap / interview 全部 | 17 | `kh-view` / `kh-pages` / `kh-pages2` / `kh-graph` / `kh-review` / `kh-stores` 全绿 |
| **B3 trip+games+aitimer+wiki** | trips / 4 游戏 / series+doc / wiki 单页 | 10 | 对应 view/boot 测试全绿 |
| **B4 study** | 9 个页面（session/unit/library/answer/review/rounds/settings/supply/today） | 9 | `tests/study` 保持 123/124（numpy 基线已知） |

**每批完成定义**：

1. 该批所有页面只剩布局代码，功能逻辑全部在 `shared/features/`
2. 该批旧测试**一字未改**仍全绿（若为通过而改旧断言，安全网失效）
3. 新增「同一功能挂两个容器」的搬家测试
4. 新增该批功能类的 `core` + `browser` 双层测试

### 3.3 安全网执行方式

- 改页面前先跑该批旧测试 → 确认绿
- 替换为调用功能类 → 再跑同一批 → 仍绿才 commit
- 若某个旧断言无法通过「功能类输出相同 class」对齐 → 视为契约缺陷，回 B0 修契约，不在页面侧打补丁

---

## 4. 测试方案

### 4.1 三层测试

| 层 | 测什么 | 数量级 | 时机 |
|---|---|---|---|
| **L1a 逻辑核** | `core.create()` 的 `view()` 输出、每个动作方法返回值、可注入 store | 每类 3-5 条 → 约 150 条 | 与 core.js 同批 |
| **L1b 渲染层** | `browser.mount()` 的 DOM 结构、事件后 DOM+数据双变、`unmount` 清理 | 每类 3-4 条 → 约 130 条 | 与 browser.js 同批 |
| **L2 搬家护栏** | 同一功能挂两容器状态同步；功能类不 require `client/`；`core.js` 链无 DOM 字样 | 每类 2 条 → 约 80 条 | B0 定模板 |
| **L3 页面壳** | 已有 `*-view.test.js` 补交互断言（点击后 DOM 与数据都变） | 每模块 5-10 条 → 约 40 条 | 各批替换时顺手补 |

### 4.2 测试样例

```js
// tests/features/todo-core.test.js —— 逻辑核测试，无 DOM
const todo = require("../../shared/features/todo/core.js")

test("toggle 后 view() 里该项 done 变 true", function () {
  const fake = {
    items: [{ id: "t1", title: "写代码", done: false, priority: "med" }],
    getAll: function () { return this.items },
    getOpen: function () { return this.items.filter(function (i) { return !i.done }) },
    find: function (id) { return this.items.find(function (i) { return i.id === id }) },
    toggle: function (id) { this.find(id).done = !this.find(id).done },
    update: function (id, patch) { Object.assign(this.find(id), patch) },
    add: function (item) { this.items.push(Object.assign({ id: "new" }, item)) }
  }
  const core = todo.create({ store: fake })
  const vm1 = core.view()
  assert.equal(vm1.items[0].done, false)
  const vm2 = core.toggle("t1")
  assert.equal(vm2.items[0].done, true)
})

test("cyclePriority 按 高→中→低 循环", function () {
  const core = todo.create({ store: fakeWith({ priority: "high" }) })
  assert.equal(core.cyclePriority("t1").items[0].priorityKey, "med")
  assert.equal(core.cyclePriority("t1").items[0].priorityKey, "low")
  assert.equal(core.cyclePriority("t1").items[0].priorityKey, "high")
})
```

```js
// tests/features/todo-browser.test.js —— 渲染层测试，用现有 dom-stub
const dom = require("../web/dom-stub.js"); dom.install()
const bridge = require("../../shared/features/todo/browser.js")

test("勾选后 store 更新且 DOM 出现已完成样式", function () {
  const c = dom.create("div")
  const h = bridge.mount(c, { visible: 1 })
  c.querySelector(".wb-check").dispatchEvent({ type: "click" })
  assert.ok(c.querySelector(".wb-check").className.indexOf("is-done") >= 0)
})

test("unmount 后容器清空且 refresh 不再重绘", function () {
  const c = dom.create("div")
  const h = bridge.mount(c)
  h.unmount()
  assert.equal(c.innerHTML, "")
  h.refresh()
  assert.equal(c.innerHTML, "")
})
```

```js
// tests/features/architecture-guard.test.js —— 架构护栏
const fs = require("node:fs")
const path = require("node:path")

test("browser.js 不得 require client/ 下任何文件", function () {
  forEachFeature("browser.js", function (src, file) {
    assert.ok(!/require\([^)]*client\//.test(src), file + " 引用了 client/")
  })
})

test("core.js 及其依赖链不含 DOM 字样", function () {
  forEachFeature("core.js", function (src, file) {
    assert.ok(!/document\.|window\.|localStorage|indexedDB|requestAnimationFrame/.test(src),
      file + " 含 DOM 依赖")
  })
})
```

### 4.3 三条原则

1. **不引测试框架**：继续 `node:test` + 现有 `dom-stub.js`，零 npm 依赖不变
2. **只测行为，不测实现**：断言 DOM class 与数据值，不断言「第 5 行调了哪个函数」
3. **测试跟着代码走**：功能类落地时同步交 L1a+L1b+L2，不留「回头补测试」的债

---

## 5. 风险与边界

### 5.1 风险清单

| # | 风险 | 缓解 |
|---|---|---|
| 1 | 46 页一次性重构成多批，中途状态不一致 | 每批以「该批页面全部接完 + 该批测试全绿」为完成定义；批末 commit 可独立回滚 |
| 2 | DOM 结构与 class 不匹配导致旧断言失效 | 渲染代码逐字复用，只搬位置不改节点名；B0 用现有 view 测试验证 |
| 3 | `withTheme` 与功能类生命周期冲突（定时器/resize 泄漏） | 契约强制返回 `unmount()`；每类必须有 unmount 测试 |
| 4 | Canvas 类功能（4 游戏 + 图谱 + 雷达）搬动困难 | B0 用 game2048 试点并接受 dom-stub 简化；其余进 B3，允许以「逻辑层 + 渲染调用计数」代替像素断言 |
| 5 | 测试量翻倍导致跑得慢 | 功能类测试放 `tests/features/` 独立目录；`run-all` 已有并行子进程机制 |
| 6 | 「可搬」护栏形同虚设 | 源码扫描正则匹配所有 `require(...)` 中的 `client/`、`pages/` 字样，不只顶行 |
| 7 | `core.js` 误引 DOM 导致小程序崩 | 架构护栏测试断言 `core.js` 依赖链无 DOM 字样 |

### 5.2 明确的能力边界

`core.js` 能做到**环境无关**（实测 `platform.js` / `ui.js` / `core/storage.js` / `workbench/stores.js` 在删除 `document`/`window`/`localStorage` 后均可正常加载）。

但**渲染代码不能一份通用**：浏览器是 DOM API + `canvas`，小程序是 `view`/`canvas 2d` 组件树，二者本质不同。

准确表述：**逻辑（数据 + 状态 + 业务规则）一份，渲染各自一份**。

小程序复用的具体形式：小程序页面写 `xxx.wxml` 布局 + 在事件里 `this.setData(core.toggle(id))`——业务逻辑一行不用重写，`core` 的方法直接返回新视图模型，正是 `setData` 需要的形状。

### 5.3 明确不做

1. 不改数据层（`store.js` / `stores.js` 接口）
2. 不改 `withTheme` / `cjs-loader` / 路由表 / PRELOAD 顺序
3. 不引入构建工具、框架、npm 依赖
4. 不改 CSS（class 名沿用）
5. 不动 `server/**` 与 `wiki/**`
6. 不追求覆盖率数字；不做截图/视觉回归

---

## 6. 交付形态

| 项 | 结果 |
|---|---|
| `shared/features/` | 约 40 个功能目录，每个含 `core.js` + `browser.js` |
| 46 个页面文件 | 平均从 ~250 行降到 ~80 行（布局 + 组装） |
| `tests/features/` | 新增约 400 条测试（逻辑核 + 渲染层 + 搬家护栏） |
| 旧测试 | 186 个文件一字不改，全绿 |
| 「改到别的界面」 | 目标页面 `onMount` 加一行 `xxx.mount(容器)` + 一个容器节点 |
| 小程序复用 | `core.js` 直接可用，渲染层小程序自写 |

---

## 7. 验收标准

每一批完成后必须通过：

1. 该批旧测试全绿（`tests/web/run-all.js` 或 `tests/study/run-all.js`）
2. 该批新增的功能类测试全绿（`tests/features/`）
3. 搬家护栏测试全绿（同一功能挂两容器 + 架构扫描）
4. e2e 验收全绿（`tests/e2e-upup.js` 五个入口）
5. B4 完成后 `tests/study` 保持 123/124（唯一失败为 numpy 版本基线，已接受）

最终整体验收：全部 46 页改造完成 + 约 400 条新测试全绿 + 任意页面可拆装任一功能。
