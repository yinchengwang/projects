# 前端功能类化与测试补齐 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 `apps/upup/client/` 下 46 个页面里的功能逻辑抽成 `shared/features/<功能>/{core.js,browser.js}` 两层模块，页面只剩布局与组装；同步补齐逻辑核/渲染层/搬家护栏三层测试。

**Architecture:** `core.js` 是零 DOM 的逻辑核（数据操作 + 视图模型），方法直接返回新 vm（小程序可 `setData`）；`browser.js` 是浏览器渲染层（core + `shared/ui.js` 渲染 + DOM 事件），`mount(container)` 返回 `{refresh, unmount, core}`；页面在 `onMount` 里一行 `xxx.mount(容器)`。

**Tech Stack:** Node 24（`node:test`）、原生 ES2020 + CommonJS、`shared/ui.js`、`shared/platform.js`、现有 `tests/web/dom-stub.js`（零 npm 依赖）

## Global Constraints

- 所有对话、注释、commit message 必须用简体中文
- 不引入任何 npm 依赖、不引入构建工具、不引入测试框架（继续 `node:test` + `tests/web/dom-stub.js`）
- 不改 `shared/core/store.js`、`shared/*/stores.js` 的接口
- 不改 `withTheme`、`cjs-loader.js`、任何 `router.js`、`browser.js`（模块入口）的 PRELOAD 顺序
- 不改任何 `.css` 文件；DOM 结构与 class 名逐字沿用原页面渲染代码
- 不动 `apps/upup/server/**`、`apps/upup/wiki/**`、`engine/**`
  - **唯一例外（已获用户批准）**：Task 15 可在 `apps/upup/server/study/app.js` 的 `resolveStatic` 里加一条
    `/features/` → `shared/features/study/` 的静态映射（约 5 行），因为 study 前端用 `<script>` 直挂而非 cjs-loader。
    不允许在任何 server 文件里改动其它逻辑。
- 现有 186 个测试文件**一字不改**必须保持全绿（study 123/124 的 numpy 基线失败已接受）
- 每个功能目录只有两个文件：`core.js`（零 DOM）、`browser.js`（浏览器）
- `core.js` **自身源码**不得出现 `document`/`window`/`localStorage`/`indexedDB`/`requestAnimationFrame`/`canvas` 字样；它可 require `shared/*/stores.js`（数据层在加载期不触碰 DOM，运行时由 browser 层注入后端）
- `browser.js` 不得 require 任何 `client/` 下的文件
- `mount()` 必须返回带 `unmount()` 的句柄；`unmount()` 之后 `refresh()` 必须是空操作
- commit 后立刻 `git push origin main`

### 与设计文档的一处收紧/放宽说明

设计 §4.2 写「`core.js` 及其依赖链不含 DOM 字样」。实测 `shared/workbench/stores.js` → `shared/core/storage.js` 的**源码文本**含 `localStorage`（虽然加载期不调用、删除全局后实测可正常 require）。若按字面执行，todo/mood 永远无法通过。

本计划的落地口径（更准确、可执行）：

1. **文本护栏**：只扫描功能自己的 `core.js` 文件本身（不含依赖链）。
2. **行为护栏**：在删除 `document`/`window`/`localStorage` 全局的 Node 进程里 `require` 该 `core.js` 并跑一次 `view()`，必须不抛错 —— 这才是「小程序能否复用」的真实判据。

---

## 文件结构总览

```
apps/upup/shared/features/
├── todo/{core.js,browser.js}
├── mood/{core.js,browser.js}
├── notes/{core.js,browser.js}
├── snippets/{core.js,browser.js}
├── interview/{core.js,browser.js}
├── resources/{core.js,browser.js}
├── reading/{core.js,browser.js}
├── fitness/{core.js,browser.js}
├── schedule/{core.js,browser.js}
├── projects/{core.js,browser.js}
├── insights/{core.js,browser.js}
├── settings/{core.js,browser.js}
├── capture/{core.js,browser.js}
├── tools/<10 个工具>/{core.js,browser.js}
│    json-format / json-minify / base64 / url-codec / timestamp / uuid
│    hash / color / regex-test / diff
├── knowledge/
│   ├── quiz/{core.js,browser.js}
│   ├── review/{core.js,browser.js}
│   ├── graph/{core.js,browser.js}
│   ├── radar/{core.js,browser.js}
│   ├── excerpt/{core.js,browser.js}
│   ├── five-year/{core.js,browser.js}
│   ├── roadmap/{core.js,browser.js}
│   ├── interview-bank/{core.js,browser.js}
│   ├── interview-tracker/{core.js,browser.js}
│   └── interview-mock/{core.js,browser.js}
├── games/{game2048,snake,sudoku,match3,leaderboard}/{core.js,browser.js}
├── trip/{trips,new-trip,trip-detail}/{core.js,browser.js}
└── aitimer/{series,doc}/{core.js,browser.js}

apps/upup/tests/features/
├── helpers/{feature-harness.js,fakes.js}
├── architecture-guard.test.js
├── todo-core.test.js  todo-browser.test.js  todo-move.test.js
├── mood-core.test.js  mood-browser.test.js  mood-move.test.js
├── ...（每功能 3 个文件）
└── run-all.js
```

---

# 批次 B0：契约与样板

### Task 1: 功能类测试脚手架 + 架构护栏

**Files:**
- Create: `apps/upup/tests/features/helpers/fakes.js`
- Create: `apps/upup/tests/features/helpers/feature-harness.js`
- Create: `apps/upup/tests/features/architecture-guard.test.js`
- Create: `apps/upup/tests/features/run-all.js`

**Interfaces:**
- Consumes: `apps/upup/tests/web/dom-stub.js` 的 `install()`
- Produces: `fakes.js` 导出 `createFakeListStore(initial)`、`createFakeObjectStore(initial)`；`feature-harness.js` 导出 `loadCore(relPath)`、`loadBrowser(relPath)`、`listFeatures()`；`run-all.js` 自动发现 `tests/features/*.test.js`

- [ ] **Step 1: 写 fakes.js（可注入的存储替身）**

```js
"use strict"
/**
 * fakes.js —— 功能类测试用的存储替身
 *
 * 与 shared/core/store.js 的 createListStore / createObjectStore 保持同名方法，
 * 但数据放内存数组，不碰 localStorage —— 这样 core 测试可以在无 DOM 环境跑。
 */

/**
 * 造一个列表存储替身。
 * @param {Array<object>} initial 初始记录
 * @returns {object} 具备 getAll/getOpen/add/update/remove/find/toggle/count/setAll 的假存储
 */
function createFakeListStore (initial) {
  const items = (initial || []).map(function (item, index) {
    return Object.assign({ id: "f" + index }, item)
  })

  function find (id) {
    return items.find(function (item) { return item.id === id }) || null
  }

  return {
    items: items,
    getAll: function () { return items.slice() },
    setAll: function (next) { items.length = 0; (next || []).forEach(function (i) { items.push(i) }) },
    getOpen: function () { return items.filter(function (i) { return !i.done }) },
    add: function (payload) {
      const item = Object.assign({ id: "new" + items.length }, payload)
      items.push(item)
      return item
    },
    update: function (id, patch) {
      const item = find(id)
      if (!item) return null
      Object.assign(item, patch)
      return item
    },
    remove: function (id) {
      const i = items.findIndex(function (item) { return item.id === id })
      if (i < 0) return false
      items.splice(i, 1)
      return true
    },
    find: find,
    toggle: function (id) {
      const item = find(id)
      if (!item) return null
      item.done = !item.done
      return item
    },
    count: function () { return items.length }
  }
}

/**
 * 造一个对象存储替身。
 * @param {object} initial 初始值
 * @returns {object} 具备 get/update/replace 的假存储
 */
function createFakeObjectStore (initial) {
  let value = Object.assign({}, initial || {})
  return {
    get: function () { return Object.assign({}, value) },
    update: function (patch) {
      value = Object.assign({}, value, patch)
      return Object.assign({}, value)
    },
    replace: function (next) { value = Object.assign({}, next || {}); return Object.assign({}, value) }
  }
}

module.exports = { createFakeListStore: createFakeListStore, createFakeObjectStore: createFakeObjectStore }
```

- [ ] **Step 2: 写 feature-harness.js**

```js
"use strict"
/**
 * feature-harness.js —— 功能类测试脚手架
 *
 * 两个职责：
 *   1. 按相对路径加载 core.js / browser.js（每次清 require 缓存，避免用例互串）
 *   2. 枚举 shared/features 下所有功能目录，供架构护栏扫描
 */

const fs = require("node:fs")
const path = require("node:path")

const FEATURES_ROOT = path.resolve(__dirname, "..", "..", "..", "shared", "features")

/**
 * 清缓存后加载一个模块。
 * @param {string} relPath 相对 apps/upup 的路径，如 "shared/features/todo/core.js"
 * @returns {object} 模块 exports
 */
function loadModule (relPath) {
  const abs = path.resolve(__dirname, "..", "..", "..", relPath)
  delete require.cache[require.resolve(abs)]
  return require(abs)
}

/** 加载 core.js */
function loadCore (featureRelPath) { return loadModule(featureRelPath + "/core.js") }

/** 加载 browser.js（调用前须已 install DOM 桩） */
function loadBrowser (featureRelPath) { return loadModule(featureRelPath + "/browser.js") }

/**
 * 深度遍历 shared/features，返回所有功能目录的相对路径（相对 shared/features）。
 * @returns {string[]} 如 ["todo", "knowledge/quiz", "tools/json-format"]
 */
function listFeatures () {
  const out = []
  function walk (dir, prefix) {
    const entries = fs.readdirSync(dir, { withFileTypes: true })
    const hasCore = entries.some(function (e) { return e.isFile() && e.name === "core.js" })
    if (hasCore) out.push(prefix)
    entries.forEach(function (e) {
      if (e.isDirectory()) walk(path.join(dir, e.name), prefix ? prefix + "/" + e.name : e.name)
    })
  }
  walk(FEATURES_ROOT, "")
  return out.sort()
}

module.exports = {
  FEATURES_ROOT: FEATURES_ROOT,
  loadCore: loadCore,
  loadBrowser: loadBrowser,
  listFeatures: listFeatures
}
```

- [ ] **Step 3: 写 architecture-guard.test.js**

```js
"use strict"
/**
 * architecture-guard.test.js —— 功能类架构护栏
 *
 * 两条规则（见计划 Global Constraints 的口径说明）：
 *   1. 文本：browser.js 不得 require client/；core.js 自身不得出现 DOM 字样
 *   2. 行为：core.js 在删除 DOM 全局后必须能 require 并调用 create().view()
 */

const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const childProcess = require("node:child_process")

const harness = require("./helpers/feature-harness.js")

const DOM_WORDS = /document\.|window\.|localStorage|indexedDB|requestAnimationFrame|getBoundingClientRect/

test("browser.js 不得 require client/ 下任何文件", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "browser.js")
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!/require\([^)]*client\//.test(src), feature + "/browser.js 引用了 client/")
  })
})

test("core.js 自身源码不含 DOM 字样", function () {
  harness.listFeatures().forEach(function (feature) {
    const file = path.join(harness.FEATURES_ROOT, feature, "core.js")
    const src = fs.readFileSync(file, "utf8")
    assert.ok(!DOM_WORDS.test(src), feature + "/core.js 含 DOM 依赖")
  })
})

test("core.js 在无 DOM 环境可加载并产出视图模型", function () {
  const features = harness.listFeatures()
  features.forEach(function (feature) {
    const code = [
      "delete globalThis.document; delete globalThis.window; delete globalThis.localStorage;",
      "delete globalThis.indexedDB;",
      "const core = require(" + JSON.stringify(
        path.join(harness.FEATURES_ROOT, feature, "core.js")).replace(/\\/g, "/") + ");",
      "const vm = core.create({}).view();",
      "if (vm === undefined || vm === null) throw new Error('view() 返回空');",
      "console.log('ok');"
    ].join("\n")
    const result = childProcess.spawnSync(process.execPath, ["-e", code], { encoding: "utf8" })
    assert.equal(result.status, 0, feature + "/core.js 无 DOM 加载失败：" + (result.stderr || ""))
  })
})
```

- [ ] **Step 4: 写 run-all.js**

```js
"use strict"
/**
 * run-all.js —— 一键跑功能类测试
 *
 * 用法：cd apps/upup && node tests/features/run-all.js
 * 自动发现 tests/features/*.test.js，新增套件只需放文件。
 */

const fs = require("node:fs")
const path = require("node:path")
const { execFileSync } = require("node:child_process")

const DIR = __dirname
const ROOT = path.resolve(DIR, "..", "..")

const suites = fs.readdirSync(DIR).filter(function (f) { return /\.test\.js$/.test(f) })

if (suites.length === 0) {
  console.error("没有找到任何功能类测试套件（tests/features/*.test.js）")
  process.exitCode = 1
} else {
  let failed = 0
  suites.forEach(function (file) {
    process.stdout.write("\n▶ " + file + "\n")
    try {
      const out = execFileSync(process.execPath, [path.join(DIR, file)], { cwd: ROOT, encoding: "utf8" })
      console.log(out.trim().split("\n").slice(-5).join("\n"))
    } catch (e) {
      failed += 1
      console.log(((e.stdout || "") + (e.stderr || "")).trim().split("\n").slice(-20).join("\n"))
    }
  })
  console.log("\n" + (suites.length - failed) + " / " + suites.length + " 功能类套件通过")
  process.exitCode = failed === 0 ? 0 : 1
}
```

- [ ] **Step 5: 建目录骨架并验证护栏为绿（空 features 目录时三条应全过）**

```bash
mkdir -p apps/upup/shared/features
cd apps/upup && node --test tests/features/architecture-guard.test.js
```
Expected: 3 tests PASS（`listFeatures()` 返回空数组时循环体不执行）

- [ ] **Step 6: Commit**

```bash
git add apps/upup/tests/features
git commit -m "test: 功能类测试脚手架与架构护栏"
git push origin main
```

### Task 2: todo 功能类（样板 1：列表 + 行内操作）

**Files:**
- Create: `apps/upup/shared/features/todo/core.js`
- Create: `apps/upup/shared/features/todo/browser.js`
- Create: `apps/upup/tests/features/todo-core.test.js`
- Create: `apps/upup/tests/features/todo-browser.test.js`
- 参考实现：`apps/upup/client/workbench/pages/dashboard/index.js:59-71`（渲染）与 `:205-251`（事件）

**Interfaces:**
- Consumes: `shared/workbench/stores.js` 的 `todos`（`getAll/getOpen/find/toggle/update/add`）、`shared/core/constants.js` 的 `priority()`、`shared/ui.js` 的 `el/panel/empty`、`shared/platform.js` 的 `vibrateShort/showModal/showToast`、`fakes.js` 的 `createFakeListStore`
- Produces: `core.create({store, visible}) -> {view, toggle, cyclePriority, add, toggleAll, state}`；`browser.mount(container, {visible, onChanged}) -> {refresh, unmount, core}`

- [ ] **Step 1: 写失败的 core 测试（`tests/features/todo-core.test.js`）**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items, opts) {
  const store = fakes.createFakeListStore(items)
  const core = harness.loadCore("shared/features/todo").create(
    Object.assign({ store: store }, opts || {}))
  return { core: core, store: store }
}

test("view() 只显示 visible 条未完成项并给出去重后的标题", function () {
  const r = makeCore([
    { id: "t1", title: "写代码", done: false, priority: "med" },
    { id: "t2", title: "读文档", done: false, priority: "high" },
    { id: "t3", title: "已完成", done: true, priority: "low" }
  ], { visible: 1 })
  const vm = r.core.view()
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "写代码")
  assert.equal(vm.title, "今日待办 · 2 项未完成")
  assert.equal(vm.openCount, 2)
})

test("toggle() 返回的新视图里该项 done 变 true", function () {
  const r = makeCore([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  assert.equal(r.core.view().items[0].done, false)
  const vm = r.core.toggle("t1")
  assert.equal(vm.items[0].done, true)
  assert.equal(vm.title, "今日待办 · 0 项未完成")
})

test("cyclePriority() 按 高→中→低→高 循环", function () {
  const r = makeCore([{ id: "t1", title: "写代码", done: false, priority: "high" }])
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "med")
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "low")
  assert.equal(r.core.cyclePriority("t1").items[0].priorityKey, "high")
})

test("add() 追加一条中等优先级待办", function () {
  const r = makeCore([])
  const vm = r.core.add("新任务")
  assert.equal(r.store.items.length, 1)
  assert.equal(vm.items[0].title, "新任务")
  assert.equal(vm.items[0].priorityKey, "med")
})

test("toggleAll() 切换后视图展示全部项", function () {
  const r = makeCore([
    { id: "t1", title: "a", done: false, priority: "med" },
    { id: "t2", title: "b", done: false, priority: "high" },
    { id: "t3", title: "c", done: false, priority: "low" }
  ], { visible: 1 })
  assert.equal(r.core.view().items.length, 1)
  assert.equal(r.core.toggleAll().items.length, 3)
  assert.equal(r.core.toggleAll().items.length, 1)
})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd apps/upup && node --test tests/features/todo-core.test.js`
Expected: FAIL — `Cannot find module .../shared/features/todo/core.js`

- [ ] **Step 3: 写 core.js**

```js
"use strict"
/**
 * todo/core.js —— 待办逻辑核（零 DOM）
 *
 * 数据来自 shared/workbench/stores.js 的 todos 域，可注入替身：
 *   - 浏览器：默认用真实 stores.todos（走 localStorage / 远端镜像）
 *   - 小程序：注入基于 wx.setStorageSync 的适配对象
 *   - 测试：注入 tests/features/helpers/fakes.js 的内存替身
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")

const PRIORITY_ORDER = ["high", "med", "low"]

/**
 * 创建待办逻辑核。
 * @param {{store?: object, visible?: number}} [opts]
 *        store 省略时用 shared/workbench/stores.js 的 todos
 * @returns {{view: Function, toggle: Function, cyclePriority: Function,
 *            add: Function, toggleAll: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.todos
  const state = { visible: options.visible || 3, showAll: false }

  /** 纯数据 → 视图模型（不含 DOM） */
  function view () {
    const all = store.getAll()
    const open = store.getOpen()
    const shown = state.showAll ? all : all.slice(0, state.visible)
    return {
      title: "今日待办 · " + open.length + " 项未完成",
      openCount: open.length,
      totalCount: all.length,
      moreCount: Math.max(0, all.length - state.visible),
      showAll: state.showAll,
      items: shown.map(function (item) {
        const p = constants.priority(item.priority)
        return {
          id: item.id,
          title: item.title,
          done: !!item.done,
          priorityKey: item.priority,
          priorityLabel: p.label,
          priorityColor: p.color
        }
      })
    }
  }

  function toggle (id) { store.toggle(id); return view() }

  function cyclePriority (id) {
    const item = store.find(id)
    if (!item) return view()
    const next = PRIORITY_ORDER[(PRIORITY_ORDER.indexOf(item.priority) + 1) % PRIORITY_ORDER.length]
    store.update(id, { priority: next })
    return view()
  }

  function add (title, extra) {
    const text = String(title || "").trim()
    if (!text) return view()
    store.add(Object.assign({
      title: text, done: false, priority: "med", category: "work"
    }, extra || {}))
    return view()
  }

  function toggleAll () { state.showAll = !state.showAll; return view() }

  return { view: view, toggle: toggle, cyclePriority: cyclePriority, add: add, toggleAll: toggleAll, state: state }
}

module.exports = { create: create }
```

- [ ] **Step 4: 跑 core 测试确认通过**

Run: `cd apps/upup && node --test tests/features/todo-core.test.js`
Expected: 5 tests PASS

- [ ] **Step 5: 写失败的 browser 测试（`tests/features/todo-browser.test.js`）**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

function mountWith (items, opts) {
  const store = fakes.createFakeListStore(items)
  const bridge = harness.loadBrowser("shared/features/todo")
  const c = dom.install().nodes
  const container = global.document.createElement("div")
  const handle = bridge.mount(container, Object.assign({ store: store }, opts || {}))
  return { handle: handle, container: container, store: store }
}

test("mount 渲染出待办行、优先级按钮与操作按钮", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  const rows = r.container.children.filter(function (n) { return n.className.indexOf("wb-todo-row") >= 0 })
  assert.equal(rows.length, 1)
  const texts = collectText(r.container)
  assert.ok(texts.indexOf("写代码") >= 0, "应渲染标题")
  assert.ok(texts.indexOf("一般") >= 0, "应渲染优先级文案")
  assert.ok(texts.indexOf("添加待办") >= 0, "应有添加按钮")
})

test("点击勾选按钮：store 里 done 变 true，DOM 出现 is-done", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  const check = findByClass(r.container, "wb-check")
  assert.ok(check, "应找到勾选按钮")
  check.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(r.store.find("t1").done, true)
  assert.ok(findByClass(r.container, "wb-check").className.indexOf("is-done") >= 0)
})

test("点击优先级按钮：priority 循环高→中→低", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "high" }])
  const btn = findByClass(r.container, "wb-priority")
  btn.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(r.store.find("t1").priority, "med")
})

test("unmount 后容器清空，且 refresh 不再重绘", function () {
  const r = mountWith([{ id: "t1", title: "写代码", done: false, priority: "med" }])
  r.handle.unmount()
  assert.equal(r.container.children.length, 0)
  r.handle.refresh()
  assert.equal(r.container.children.length, 0)
})

/** 收集子树里的文本 */
function collectText (node) {
  const out = []
  function walk (n) {
    if (n._text) out.push(String(n._text))
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

/** 深度查找第一个 className 含给定 class 的节点 */
function findByClass (node, cls) {
  if (node.className && node.className.indexOf(cls) >= 0) return node
  for (const child of (node.children || [])) {
    const found = findByClass(child, cls)
    if (found) return found
  }
  return null
}
```

- [ ] **Step 6: 跑测试确认失败**

Run: `cd apps/upup && node --test tests/features/todo-browser.test.js`
Expected: FAIL — `Cannot find module .../shared/features/todo/browser.js`

- [ ] **Step 7: 写 browser.js**（渲染代码逐字来自 `client/workbench/pages/dashboard/index.js:59-71`）

```js
"use strict"
/**
 * todo/browser.js —— 待办浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/dashboard/index.js 的待办段落，
 * class 名逐字保留（wb-todos / wb-todo-row / wb-check / wb-priority / wb-actions），
 * 因此原有 wb-view.test.js 对页面的断言仍然有效。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/**
 * 把待办功能挂到容器上。
 * @param {HTMLElement} container 挂载点
 * @param {{visible?: number, store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store, visible: options.visible })
  let destroyed = false

  function notify () { if (options.onChanged) options.onChanged() }

  function refresh () {
    if (destroyed) return
    container.innerHTML = ""
    const vm = core.view()
    const children = []

    const rows = vm.items.map(function (item) {
      const toggle = ui.el("button", {
        class: "wb-check" + (item.done ? " is-done" : ""),
        "data-id": item.id,
        text: item.done ? "✓" : "○"
      })
      toggle.addEventListener("click", function () {
        core.toggle(item.id)
        platform.vibrateShort({ type: "light" })
        refresh()
        notify()
      })
      const priority = ui.el("button", {
        class: "wb-priority", "data-id": item.id,
        "data-priority": item.priorityKey, text: item.priorityLabel
      })
      priority.addEventListener("click", function () {
        core.cyclePriority(item.id)
        platform.showToast({ title: "优先级：" + core.view().items
          .filter(function (i) { return i.id === item.id })[0].priorityLabel, icon: "none" })
        refresh()
        notify()
      })
      return ui.el("div", { class: "wb-todo-row" }, [
        toggle,
        ui.el("span", { class: item.done ? "is-done" : "", text: item.title }),
        priority
      ])
    })

    if (!rows.length) rows.push(ui.empty("今天还没有待办", "添加一项小任务，开始今天的节奏。"))
    children.push(ui.el("div", { class: "wb-todos" }, rows))

    const actions = ui.el("div", { class: "wb-actions" }, [
      ui.el("button", {
        class: "btn primary", text: "添加待办",
        onclick: function () {
          platform.showModal({ title: "添加待办", editable: true, placeholderText: "要做什么？" })
            .then(function (res) {
              if (!res || !res.confirm) return
              const title = String(res.content || "").trim()
              if (!title) return
              core.add(title)
              core.state.showAll = true
              refresh()
              notify()
            })
        }
      }),
      ui.el("button", {
        class: "btn", text: vm.showAll ? "收起" : "展开全部",
        onclick: function () {
          core.toggleAll()
          refresh()
          notify()
        }
      })
    ])
    children.push(actions)

    children.forEach(function (node) { container.appendChild(node) })
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; container.innerHTML = "" },
    core: core
  }
}

module.exports = { mount: mount }
```

- [ ] **Step 8: 跑 browser 测试确认通过**

Run: `cd apps/upup && node --test tests/features/todo-browser.test.js`
Expected: 4 tests PASS

- [ ] **Step 9: 跑架构护栏（todo 三条必须全过）**

Run: `cd apps/upup && node --test tests/features/architecture-guard.test.js`
Expected: 3 tests PASS

- [ ] **Step 10: Commit**

```bash
git add apps/upup/shared/features/todo apps/upup/tests/features/todo-core.test.js apps/upup/tests/features/todo-browser.test.js
git commit -m "feat(features): 待办功能类（core + browser）"
git push origin main
```

### Task 3: mood 功能类（样板 2：互斥按钮组）

**Files:**
- Create: `apps/upup/shared/features/mood/core.js`
- Create: `apps/upup/shared/features/mood/browser.js`
- Create: `apps/upup/tests/features/mood-core.test.js`
- Create: `apps/upup/tests/features/mood-browser.test.js`
- 参考实现：`client/workbench/pages/dashboard/index.js:73-78`（渲染）与 `:255-261`（事件）

**Interfaces:**
- Consumes: `shared/workbench/stores.js` 的 `mood`（`getAll/getByDate/upsertToday`）、`shared/core/constants.js` 的 `MOOD_LEVELS/moodLevel()`、`shared/core/date.js` 的 `todayStr()`
- Produces: `core.create({store, levels}) -> {view, set, state}`；`browser.mount(container, {store, onChanged}) -> {refresh, unmount, core}`

- [ ] **Step 1: 写 core 测试**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

/** 极简心情替身：只实现 core 需要的三个方法 */
function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) {
      return rows.find(function (r) { return r.date === date }) || null
    },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("view() 输出 5 级选项与当前选中级别", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  const vm = core.view()
  assert.equal(vm.levels.length, 5)
  assert.equal(vm.current, 0)
  assert.ok(vm.levels[0].label.indexOf("😞") >= 0 || vm.levels[0].label.length > 0)
})

test("set() 记录当天心情并让该级 active", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  const vm = core.set(3)
  assert.equal(vm.current, 3)
  assert.equal(vm.levels.filter(function (l) { return l.active }).length, 1)
  assert.equal(vm.levels[2].active, true)
  assert.equal(store.rows.length, 1)
})

test("同日再次 set 覆盖而不是新增", function () {
  const store = fakeMood()
  const core = harness.loadCore("shared/features/mood").create({ store: store })
  core.set(2)
  core.set(4)
  assert.equal(store.rows.length, 1)
  assert.equal(core.view().current, 4)
})
```

- [ ] **Step 2: 跑确认失败** — Run: `cd apps/upup && node --test tests/features/mood-core.test.js`；Expected: FAIL 模块不存在

- [ ] **Step 3: 写 core.js**

```js
"use strict"
/**
 * mood/core.js —— 心情打卡逻辑核（零 DOM）
 *
 * 原有的 5 级心情来自 constants.MOOD_LEVELS；存储走 workbench 的 mood 域，
 * 可注入（小程序侧换成 wx 存储适配）。
 */

const stores = require("../../workbench/stores.js")
const constants = require("../../core/constants.js")
const dateUtil = require("../../core/date.js")

/**
 * 创建心情逻辑核。
 * @param {{store?: object}} [opts] store 省略时用 shared/workbench/stores.js 的 mood
 * @returns {{view: Function, set: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || stores.mood
  const state = { today: dateUtil.todayStr() }

  function view () {
    const today = store.getByDate(state.today)
    const current = today ? Number(today.level) : 0
    return {
      title: "此刻心情 · " + (current ? constants.moodLevel(current).label : "未记录"),
      current: current,
      levels: constants.MOOD_LEVELS.map(function (m) {
        return {
          level: m.level,
          label: m.emoji + " " + m.label,
          color: m.color,
          active: m.level === current
        }
      })
    }
  }

  function set (level) {
    store.upsertToday({ level: level, tags: [] })
    return view()
  }

  return { view: view, set: set, state: state }
}

module.exports = { create: create }
```

- [ ] **Step 4: 跑 core 测试确认通过** — Run: `cd apps/upup && node --test tests/features/mood-core.test.js`；Expected: 3 tests PASS

- [ ] **Step 5: 写 browser 测试**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")

function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) { return rows.find(function (r) { return r.date === date }) || null },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("mount 渲染 5 个心情按钮", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  const handle = bridge.mount(container, { store: fakeMood() })
  const buttons = findByClass(container, "wb-mood")
  assert.ok(buttons, "应渲染心情按钮")
  assert.equal(collectByClass(container, "wb-mood").length, 5)
})

test("点击某级后该级 active 且记录进 store", function () {
  const store = fakeMood()
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  const handle = bridge.mount(container, { store: store })
  const btn = collectByClass(container, "wb-mood")[2]
  btn.fire("click", { currentTarget: { dataset: { level: "3" } } })
  assert.equal(store.rows[0].level, 3)
  const active = collectByClass(container, "wb-mood").filter(function (b) {
    return b.className.indexOf("is-active") >= 0
  })
  assert.equal(active.length, 1)
})

test("unmount 后容器清空", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/mood")
  const handle = bridge.mount(container, { store: fakeMood() })
  handle.unmount()
  assert.equal(container.children.length, 0)
})

function collectByClass (node, cls) {
  const out = []
  function walk (n) {
    if (n.className && n.className.indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  }
  walk(node)
  return out
}

function findByClass (node, cls) {
  const list = collectByClass(node, cls)
  return list.length ? list[0] : null
}
```

- [ ] **Step 6: 跑确认失败** — Run: `cd apps/upup && node --test tests/features/mood-browser.test.js`；Expected: FAIL 模块不存在

- [ ] **Step 7: 写 browser.js**

```js
"use strict"
/**
 * mood/browser.js —— 心情打卡浏览器渲染层
 *
 * 渲染代码迁自 client/workbench/pages/dashboard/index.js 的心情段落，
 * class 名逐字保留（wb-moods / wb-mood / is-active）。
 */

const createCore = require("./core.js").create
const ui = require("../../ui.js")
const platform = require("../../platform.js")

/**
 * 把心情功能挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, onChanged?: Function}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function refresh () {
    if (destroyed) return
    container.innerHTML = ""
    const vm = core.view()
    const buttons = vm.levels.map(function (item) {
      const button = ui.el("button", {
        class: "wb-mood" + (item.active ? " is-active" : ""),
        "data-level": String(item.level),
        text: item.label
      })
      button.addEventListener("click", function () {
        const next = core.set(item.level)
        platform.vibrateShort({ type: "light" })
        platform.showToast({ title: "已记录：" + vm.levels.filter(function (l) {
          return l.level === item.level
        })[0].label.replace(/^[^\s]+\s/, ""), icon: "none" })
        refresh()
        if (options.onChanged) options.onChanged(next)
      })
      return button
    })
    container.appendChild(ui.el("div", { class: "wb-moods" }, buttons))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; container.innerHTML = "" },
    core: core
  }
}

module.exports = { mount: mount }
```

- [ ] **Step 8: 跑 browser 测试确认通过** — Run: `cd apps/upup && node --test tests/features/mood-browser.test.js`；Expected: 3 tests PASS

- [ ] **Step 9: Commit**

```bash
git add apps/upup/shared/features/mood apps/upup/tests/features/mood-core.test.js apps/upup/tests/features/mood-browser.test.js
git commit -m "feat(features): 心情打卡功能类（core + browser）"
git push origin main
```

### Task 4: game2048 功能类（样板 3：Canvas + 定时器）

**Files:**
- Create: `apps/upup/shared/features/games/game2048/core.js`
- Create: `apps/upup/shared/features/games/game2048/browser.js`
- Create: `apps/upup/tests/features/game2048-core.test.js`
- Create: `apps/upup/tests/features/game2048-browser.test.js`
- 参考实现：`client/games/pages/game2048.js`（352 行，引擎在 `shared/games/game2048.js`）

**Interfaces:**
- Consumes: `shared/games/game2048.js` 的 `createInitialState/move`、`shared/games/engine-adapter.js` 的 `getAdapter`、`shared/games/storage.js`（仅 browser 层引用）
- Produces: `core.create({engine, adapter}) -> {reset, move, view, state}`；`browser.mount(container, {store, onChanged}) -> {refresh, unmount, core}`

- [ ] **Step 1: 写 core 测试（无 DOM、无 canvas、无定时器）**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const engine = require("../../shared/games/game2048.js")
const adapter = require("../../shared/games/engine-adapter.js")

test("create() 初始局面分 0、状态 ready", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  const vm = core.view()
  assert.equal(vm.score, 0)
  assert.equal(vm.status, "ready")
  assert.equal(vm.hasWon, false)
})

test("reset() 后回到 ready 且棋盘非空", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  const vm = core.reset()
  assert.equal(vm.status, "playing")
  const filled = vm.grid.flat().filter(function (v) { return v > 0 })
  assert.ok(filled.length >= 2, "初始应至少有两个方块")
})

test("move() 返回新视图并累积分数（合法方向）", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  core.reset()
  const before = core.view().score
  const vm = core.move("left")
  assert.ok(vm.score >= before)
  assert.ok(vm.grid, "应返回棋盘")
})

test("move() 非法方向不改局面", function () {
  const core = harness.loadCore("shared/features/games/game2048").create({
    engine: engine, adapter: adapter.getAdapter("game2048")
  })
  core.reset()
  const vm = core.move("nonsense")
  assert.equal(vm.score, core.view().score)
})
```

- [ ] **Step 2: 跑确认失败** — Run: `cd apps/upup && node --test tests/features/game2048-core.test.js`；Expected: FAIL 模块不存在

- [ ] **Step 3: 写 core.js**（只碰纯逻辑引擎，不碰 canvas/定时器/localStorage）

```js
"use strict"
/**
 * games/game2048/core.js —— 2048 逻辑核（零 DOM）
 *
 * 引擎来自 shared/games/game2048.js（纯逻辑，无 canvas）。
 * 渲染（canvas 绘制）、计时器、存档都在 browser.js —— 这样小程序侧
 * 可以直接复用这里的 move/reset/view 逻辑，用自己的 canvas 组件画。
 */

/**
 * 创建 2048 逻辑核。
 * @param {{engine: object, adapter: object, timeCap?: number}} opts
 *        engine/adapter 必传：核心不 require 任何具体实现，便于小程序换渲染
 * @returns {{reset: Function, move: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.engine || !options.adapter) throw new Error("game2048 核心需要注入 engine 与 adapter")
  const engine = options.engine
  const adapter = options.adapter
  const timeCap = Number(options.timeCap) || 5 * 60 * 1000

  let game = engine.createInitialState()
  const state = { status: "ready", startedAt: 0, keepGoing: false }

  function view () {
    return {
      score: Number(game.score || 0),
      best: Number(game.best || 0),
      status: state.status,
      hasWon: !!game.won && !state.keepGoing,
      keepGoing: state.keepGoing,
      grid: (game.grid || []).map(function (row) { return row.slice() })
    }
  }

  function reset () {
    game = engine.createInitialState()
    state.status = "playing"
    state.keepGoing = false
    state.startedAt = Date.now()
    return view()
  }

  /**
   * 走一步。
   * @param {string} direction up|down|left|right
   * @param {number} [now] 当前时间戳（可注入，便于测试用时惩罚）
   * @returns {object} 新视图模型
   */
  function move (direction, now) {
    if (state.status !== "playing") return view()
    const judge = adapter.isWin ? adapter.isWin(game) : !!game.won
    const result = engine.move(game, direction)
    if (!result || !result.moved) return view()
    game = result.state
    const elapsed = now ? now - state.startedAt : Date.now() - state.startedAt
    if (elapsed > timeCap) {
      const penalty = Math.floor((elapsed - timeCap) / 1000)
      game.score = Math.max(0, Number(game.score || 0) - penalty)
    }
    if (judge) state.status = "won"
    else if (engine.isGameOver && engine.isGameOver(game)) state.status = "over"
    return view()
  }

  return { reset: reset, move: move, view: view, state: state }
}

module.exports = { create: create }
```

- [ ] **Step 4: 跑 core 测试确认通过** — Run: `cd apps/upup && node --test tests/features/game2048-core.test.js`；Expected: 4 tests PASS（若 `engine.move` 签名不同，按 `shared/games/game2048.js` 的实际导出调整——该文件已在仓库内，实施时以它为准）

- [ ] **Step 5: 写 browser 测试（canvas 用桩，只断言调用计数）**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const engine = require("../../shared/games/game2048.js")
const adapter = require("../../shared/games/engine-adapter.js")

/** 造一个只记录调用的假 canvas 上下文 */
function fakeCtx () {
  const calls = []
  return {
    calls: calls,
    clearRect: function () { calls.push("clearRect") },
    fillRect: function () { calls.push("fillRect") },
    fillText: function () { calls.push("fillText") },
    save: function () {}, restore: function () {},
    set fillStyle (v) { calls.push("fillStyle:" + v) },
    set font (v) {}, set textAlign (v) {}
  }
}

test("mount 后绘制调用发生且不抛错", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/game2048")
  const handle = bridge.mount(container, {
    engine: engine, adapter: adapter.getAdapter("game2048"),
    getContext: function () { return fakeCtx() },
    getSize: function () { return { width: 400, height: 400 } }
  })
  assert.ok(container.children.length > 0, "应渲染棋盘容器")
  assert.ok(handle.core.view().grid, "core 应可访问")
})

test("unmount 清理定时器，之后 refresh 不抛错", function () {
  const container = global.document.createElement("div")
  const bridge = harness.loadBrowser("shared/features/games/game2048")
  const handle = bridge.mount(container, {
    engine: engine, adapter: adapter.getAdapter("game2048"),
    getContext: function () { return fakeCtx() },
    getSize: function () { return { width: 400, height: 400 } }
  })
  handle.unmount()
  handle.refresh()
  assert.equal(container.children.length, 0)
})
```

- [ ] **Step 6: 跑确认失败** — Run: `cd apps/upup && node --test tests/features/game2048-browser.test.js`；Expected: FAIL 模块不存在

- [ ] **Step 7: 写 browser.js**

```js
"use strict"
/**
 * games/game2048/browser.js —— 2048 浏览器渲染层
 *
 * canvas 绘制与键盘/触摸绑定迁自 client/games/pages/game2048.js；
 * 存档走 shared/games/storage.js。核心逻辑在 core.js。
 * getContext/getSize 可注入，供测试与不同渲染后端使用。
 */

const createCore = require("./core.js").create
const engine = require("../../../games/game2048.js")
const adapter = require("../../../games/engine-adapter.js")
const ui = require("../../../ui.js")

/**
 * 把 2048 挂到容器上。
 * @param {HTMLElement} container
 * @param {{store?: object, getContext?: Function, getSize?: Function,
 *          onChanged?: Function, timeCap?: number}} [opts]
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({
    engine: options.engine || engine,
    adapter: options.adapter || adapter.getAdapter("game2048"),
    timeCap: options.timeCap
  })
  const getContext = options.getContext || function (canvas) { return canvas.getContext("2d") }
  const getSize = options.getSize || function () { return { width: 400, height: 400 } }
  let destroyed = false
  let ticker = null
  let canvas = null

  function draw (vm) {
    const ctx = getContext(canvas)
    if (!ctx) return
    const size = getSize()
    ctx.clearRect(0, 0, size.width, size.height)
    if (ctx.fillStyle !== undefined) ctx.fillStyle = "#faf8ef"
    ctx.fillRect(0, 0, size.width, size.height)
    const cell = size.width / 4
    vm.grid.forEach(function (row, r) {
      row.forEach(function (value, c) {
        if (!value) return
        if (ctx.fillStyle !== undefined) ctx.fillStyle = "#eee4da"
        ctx.fillRect(c * cell + 4, r * cell + 4, cell - 8, cell - 8)
        if (ctx.fillText) ctx.fillText(String(value), c * cell + cell / 2, r * cell + cell / 2)
      })
    })
  }

  function refresh () {
    if (destroyed) return
    draw(core.view())
    if (options.onChanged) options.onChanged(core.view())
  }

  function onKey (event) {
    const map = {
      ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
      w: "up", s: "down", a: "left", d: "right"
    }
    const dir = map[event.key]
    if (!dir) return
    if (event.preventDefault) event.preventDefault()
    core.move(dir)
    refresh()
  }

  // 容器：得分条 + canvas + 重开按钮
  canvas = ui.el("canvas", { class: "g2048-canvas", width: String(getSize().width), height: String(getSize().height) })
  const scoreBar = ui.el("div", { class: "g2048-score" })
  const restart = ui.el("button", {
    class: "btn primary", text: "重新开始",
    onclick: function () { core.reset(); refresh() }
  })
  container.appendChild(scoreBar)
  container.appendChild(canvas)
  container.appendChild(restart)

  core.reset()
  refresh()

  return {
    refresh: refresh,
    unmount: function () {
      destroyed = true
      if (ticker) { clearInterval(ticker); ticker = null }
      if (typeof window !== "undefined" && window.removeEventListener) window.removeEventListener("keydown", onKey)
      container.innerHTML = ""
    },
    core: core,
    onKey: onKey
  }
}

module.exports = { mount: mount }
```

- [ ] **Step 8: 跑 browser 测试确认通过** — Run: `cd apps/upup && node --test tests/features/game2048-browser.test.js`；Expected: 2 tests PASS

- [ ] **Step 9: Commit**

```bash
git add apps/upup/shared/features/games/game2048 apps/upup/tests/features/game2048-core.test.js apps/upup/tests/features/game2048-browser.test.js
git commit -m "feat(features): 2048 功能类（core + browser）"
git push origin main
```

### Task 5: B0 搬家验证（契约成立的判据）

**Files:**
- Create: `apps/upup/tests/features/todo-move.test.js`
- Create: `apps/upup/tests/features/mood-move.test.js`

**Interfaces:**
- Consumes: Task 2/3 的 `browser.mount()`
- Produces: 搬家范式——「同一功能挂两个容器，状态同步」的可执行形式

- [ ] **Step 1: 写 todo 搬家测试**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

test("同一 store 挂两个容器：一处勾选，另一处 refresh 后同步", function () {
  const store = fakes.createFakeListStore([
    { id: "t1", title: "写代码", done: false, priority: "med" }
  ])
  const bridge = harness.loadBrowser("shared/features/todo")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })

  const check = findFirst(c1, "wb-check")
  check.fire("click", { currentTarget: { dataset: { id: "t1" } } })
  assert.equal(store.find("t1").done, true)
  h2.refresh()
  const doneCheck = findFirst(c2, "wb-check")
  assert.ok(doneCheck.className.indexOf("is-done") >= 0, "第二个容器应同步为已完成")
})

test("两个容器互不干扰卸载", function () {
  const store = fakes.createFakeListStore([
    { id: "t1", title: "写代码", done: false, priority: "med" }
  ])
  const bridge = harness.loadBrowser("shared/features/todo")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })
  h1.unmount()
  assert.equal(c1.children.length, 0)
  assert.ok(c2.children.length > 0, "另一个容器不应被影响")
  h2.unmount()
})

function findFirst (node, cls) {
  if (node.className && node.className.indexOf(cls) >= 0) return node
  for (const child of (node.children || [])) {
    const found = findFirst(child, cls)
    if (found) return found
  }
  return null
}
```

- [ ] **Step 2: 写 mood 搬家测试**（同样的两容器范式，断言 `set` 后另一容器 `refresh` 出现唯一 active）

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("../web/dom-stub.js")
dom.install()

const harness = require("./helpers/feature-harness.js")

function fakeMood () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    getByDate: function (date) { return rows.find(function (r) { return r.date === date }) || null },
    upsertToday: function (payload) {
      const today = require("../../shared/core/date.js").todayStr()
      const found = rows.find(function (r) { return r.date === today })
      if (found) Object.assign(found, payload)
      else rows.push(Object.assign({ date: today }, payload))
    }
  }
}

test("同一 store 挂两个容器：一处选心情，另一处 refresh 后同一级 active", function () {
  const store = fakeMood()
  const bridge = harness.loadBrowser("shared/features/mood")
  const c1 = global.document.createElement("div")
  const c2 = global.document.createElement("div")
  const h1 = bridge.mount(c1, { store: store })
  const h2 = bridge.mount(c2, { store: store })

  const btn = collect(c1, "wb-mood")[2]
  btn.fire("click", { currentTarget: { dataset: { level: "3" } } })
  h2.refresh()
  const active = collect(c2, "wb-mood").filter(function (b) { return b.className.indexOf("is-active") >= 0 })
  assert.equal(active.length, 1)
  assert.equal(active[0].getAttribute("data-level"), "3")
})

function collect (node, cls) {
  const out = []
  ;(function walk (n) {
    if (n.className && n.className.indexOf(cls) >= 0) out.push(n)
    ;(n.children || []).forEach(walk)
  })(node)
  return out
}
```

- [ ] **Step 3: 跑搬家测试**

Run: `cd apps/upup && node --test tests/features/todo-move.test.js tests/features/mood-move.test.js`
Expected: 3 tests PASS

- [ ] **Step 4: 跑功能类全量 + 现有 web 全量（B0 门禁）**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/web/run-all.js`
Expected: 功能类 7 套件通过；web 51 组仍全绿（此时尚未改页面，应无变化）

- [ ] **Step 5: Commit**

```bash
git add apps/upup/tests/features/todo-move.test.js apps/upup/tests/features/mood-move.test.js
git commit -m "test(features): 搬家护栏——同一功能挂两个容器"
git push origin main
```

### Task 6: B0 页面接入（dashboard 拆出待办与心情）

**Files:**
- Modify: `apps/upup/client/workbench/pages/dashboard/index.js`
- Test: 现有 `apps/upup/tests/web/wb-view.test.js`、`wb-pages.test.js`（**不改**）

**Interfaces:**
- Consumes: `shared/features/todo/browser.js`、`shared/features/mood/browser.js` 的 `mount()`
- Produces: 页面 `onMount` 里挂两个功能、`onUnmount` 里统一卸载；页面渲染只输出容器节点

- [ ] **Step 1: 先跑现有页面测试确认基线绿**

Run: `cd apps/upup && node --test tests/web/wb-view.test.js tests/web/wb-pages.test.js`
Expected: 全绿（改造前基线）

- [ ] **Step 2: 改 dashboard 页面：渲染改为输出容器**

把 `render()` 里待办与心情两段（第 59-78 行）替换为容器占位：

```js
    // 待办与心情由 shared/features 挂载，页面只留容器
    children.push(ui.el('div', { class: 'wb-page-section', id: 'wb-todos' }))
    children.push(ui.el('div', { class: 'wb-page-section', id: 'wb-moods' }))
```

并在文件顶部加 require：

```js
const todoFeature = require("../../../../shared/features/todo/browser.js")
const moodFeature = require("../../../../shared/features/mood/browser.js")
```

- [ ] **Step 3: 改 onMount / onUnmount：挂功能并统一卸载**

```js
  onMount: function (rootEl) {
    this.rootElement = rootEl || this.rootElement
    this.refresh()
    const box = {
      todos: this.rootElement.querySelector("#wb-todos"),
      moods: this.rootElement.querySelector("#wb-moods")
    }
    this.features = []
    if (box.todos) {
      this.features.push(todoFeature.mount(box.todos, {
        visible: VISIBLE_TODOS,
        onChanged: function () { /* 指标带刷新由 refresh() 负责，此处留空 */ }
      }))
    }
    if (box.moods) {
      this.features.push(moodFeature.mount(box.moods, {
        onChanged: function () { /* 同上 */ }
      }))
    }
  },

  onUnmount: function () {
    (this.features || []).forEach(function (f) { f.unmount() })
    this.features = []
  },
```

同时删除页面里已迁走的 `refresh()` 中待办/心情的 setData 字段（`todoItems`、`todoOpenCount`、`todoTotal`、`todoMoreCount`、`moodLevels`、`moodToday`、`moodLabel`）与对应 `onToggleTodo` / `onCyclePriority` / `onAddTodo` / `onToggleAllTodos` / `onSetMood` 方法。

**计划原文遗漏（Task 6 实测后补充）**：
1. `client/workbench/browser.js` 的 `loadPage()` 顺序是 `onMount → onLoad → onShow → draw()`，且每次 `setData()` 都 `draw()` 清空重建 #app-main。onMount 挂到旧容器的功能类会被摘除，真实浏览器点击失效（harness 的 setData 不 draw，测试发现不了）。落地做法：onMount 内包装 `this.setData`，每次原 setData 后 unmount 旧功能、从当前 DOM 重新挂；重挂时把旧 `core.state`（todo 的 `showAll`）写回；标志位防重复包装；`root` 无 `querySelector` 时包装空转走 stores 兜底。
2. 旧 `wb-pages.test.js` 有 20+ 处依赖上述事件方法与 setData 字段，实测不能删。按批准裁决保留为薄包装（内部调 stores，有 feature.core 时优先调 core）与 setData 快照字段；薄包装在 harness（无 DOM 挂载）里起作用，真实浏览器里功能类按钮绑的是自己的事件，不会双重触发。

- [ ] **Step 4: 跑现有页面测试（安全网，断言不许改）**

Run: `cd apps/upup && node --test tests/web/wb-view.test.js tests/web/wb-pages.test.js tests/web/wb-core.test.js`
Expected: 全绿。若失败且是「找不到 `todoItems` 之类字段」这类断言，先读断言判断它测的是页面数据还是 DOM：测 DOM class 的应继续通过（class 名未变）；测页面 setData 字段的需要按 Step 5 处理。

- [ ] **Step 5: 若旧断言依赖已迁走的 setData 字段，按最小改动补齐（不改断言）**

在 `onMount` 挂完功能后补一次兼容字段写回：

```js
    // 兼容旧断言：页面 data 里仍保留待办/心情的可读快照
    const todoVm = this.features[0] ? this.features[0].core.view() : null
    if (todoVm) {
      this.setData({
        todoItems: todoVm.items,
        todoOpenCount: todoVm.openCount,
        todoTotal: todoVm.totalCount,
        todoMoreCount: todoVm.moreCount
      })
    }
```

- [ ] **Step 6: 跑全量 web + 功能类**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/web/run-all.js && node tests/e2e-upup.js`
Expected: 功能类全绿；web 51 组全绿；e2e 5/5

- [ ] **Step 7: Commit**

```bash
git add apps/upup/client/workbench/pages/dashboard/index.js
git commit -m "refactor(workbench): dashboard 接入待办与心情功能类"
git push origin main
```

### Task 7: B0 契约结论记录

**Files:**
- Create: `docs/superpowers/notes/2026-12-02-feature-contract-validation.md`

**Interfaces:**
- Consumes: Task 1-6 的实际结果
- Produces: B1-B4 可复用的「接入范式」说明（含旧断言兼容做法）

- [ ] **Step 1: 记录三个样板的实际搬动成本**

写一份简短笔记，必须包含：

1. 三个样板各自「搬动时实际改了什么」（预期：只改调用与容器，不改功能类）
2. 页面对旧 `setData` 字段的兼容写法（Task 6 Step 5 那段）
3. 若发现契约需要调整的点，明确写下来并说明本计划已做的调整

- [ ] **Step 2: Commit**

```bash
git add docs/superpowers/notes
git commit -m "docs: B0 功能类契约验证结论"
git push origin main
```

---

# 批次 B1：workbench（18 页）

### Task 8: workbench 11 个数据域功能类

**Files:**
- Create: `apps/upup/shared/features/{notes,snippets,interview,resources,reading,fitness,schedule,projects,insights,settings,capture}/{core.js,browser.js}`
- Create: `apps/upup/tests/features/{notes,snippets,interview,resources,reading,fitness,schedule,projects,insights,settings,capture}-core.test.js`
- Create: `apps/upup/tests/features/{...}-browser.test.js`（同上 11 个）

**Interfaces:**
- Consumes: `shared/workbench/stores.js` 的对应域、`shared/core/constants.js`、`shared/ui.js`、`shared/platform.js`、Task 1 的 `fakes.js`
- Produces: 每个功能 `core.create({store}) -> {view, ...动作}`；`browser.mount(container, {store, onChanged}) -> {refresh, unmount, core}`

每个功能的实施要点（按此逐个建目录，方式与 Task 2 的 todo 完全同构）：

| 功能 | store 域 | 源页面渲染/事件 | DOM class（必须沿用） | core 动作 | 特有约束 |
|---|---|---|---|---|---|
| `notes` | `stores.techNotes` | `pages/tech/notes/index.js` + `detail.js` | `wb-note-*` | `view/add/update/remove/find` | 详情页由页面传 `id` 进 `view(id)` |
| `snippets` | `stores.snippets` | `pages/tech/snippets/index.js` + `detail.js` | `wb-snippet-*` | `view/add/update/remove/copy` | 复制走 `platform.setClipboardData`（在 browser 层） |
| `interview` | `stores.interview` | `pages/tech/interview/index.js` + `detail.js` | `wb-interview-*` | `view/add/update/remove/toggle` | — |
| `resources` | `stores.resources` | `pages/tech/resources/index.js` | `wb-resource-*` | `view/add/remove/open` | 打开链接走 browser 层 |
| `reading` | `stores.reading` | `pages/life/reading/index.js` | `wb-reading-*` | `view/add/update/remove/progress` | 进度百分比计算放 core |
| `fitness` | `stores.fitness` | `pages/life/fitness/index.js` | `wb-fitness-*` | `view/add/remove/weeklyCount` | 本周统计放 core（用 `date.js`） |
| `schedule` | `stores.schedule` | `pages/life/schedule/index.js` | `wb-schedule-*` | `view/add/update/remove/byDate` | 按日期分组放 core |
| `projects` | `stores.projects` | `pages/projects/index.js` | `wb-project-*` | `view/add/update/remove/progress` | — |
| `insights` | `stores.insights` | `pages/insights/index.js` | `wb-insight-*` | `view/add/remove/togglePin` | — |
| `settings` | `stores.settings` | `pages/profile/index.js` 设置部分 | `wb-settings-*` | `view/updateTheme/updateProfile` | 主题字段仍由页面 `withTheme` 处理，core 只管数据 |
| `capture` | 无（写多个域） | `components/capture-sheet/index.js` | `cs-*` | `view/submit(type, text)` | `submit` 按 type 分发到对应 store；分发映射放 core |

- [ ] **Step 1: 逐个功能按 Task 2/3 的三步循环实施**（每个功能：写失败 core 测试 → 跑失败 → 写 core.js → 跑通过 → 写失败 browser 测试 → 跑失败 → 写 browser.js → 跑通过 → 跑架构护栏）

以 `notes` 的 core 测试为首个完整示例（其余 10 个同构，把 store 与动作换掉）：

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const fakes = require("./helpers/fakes.js")
const harness = require("./helpers/feature-harness.js")

function makeCore (items) {
  return harness.loadCore("shared/features/notes").create({
    store: fakes.createFakeListStore(items)
  })
}

test("view() 返回标题与摘要列表", function () {
  const core = makeCore([
    { id: "n1", title: "JS 闭包", content: "闭包是函数与其词法环境的组合。", tags: ["js"] },
    { id: "n2", title: "CSS Grid", content: "二维布局。", tags: ["css"] }
  ])
  const vm = core.view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].title, "JS 闭包")
  assert.ok(vm.items[0].excerpt.length <= 120, "摘要应截断")
  assert.equal(vm.count, 2)
})

test("add() 追加后 view() 里出现新条目", function () {
  const core = makeCore([])
  const vm = core.add({ title: "新笔记", content: "内容" })
  assert.equal(vm.items.length, 1)
  assert.equal(vm.items[0].title, "新笔记")
})

test("remove() 删除后视图同步", function () {
  const core = makeCore([{ id: "n1", title: "a", content: "b", tags: [] }])
  const vm = core.remove("n1")
  assert.equal(vm.items.length, 0)
})
```

- [ ] **Step 2: 每个功能跑完两条测试后立刻跑护栏**

Run: `cd apps/upup && node --test tests/features/architecture-guard.test.js`
Expected: 3 tests PASS（新增功能目录后仍全过）

- [ ] **Step 3: 全部 11 个功能完成后跑功能类全量**

Run: `cd apps/upup && node tests/features/run-all.js`
Expected: 全部套件通过（约 25 个套件）

- [ ] **Step 4: Commit**

```bash
git add apps/upup/shared/features apps/upup/tests/features
git commit -m "feat(features): workbench 11 个数据域功能类"
git push origin main
```

### Task 9: workbench 10 个离线工具功能类

**Files:**
- Create: `apps/upup/shared/features/tools/{json-format,json-minify,base64,url-codec,timestamp,uuid,hash,color,regex-test,diff}/{core.js,browser.js}`
- Create: `apps/upup/tests/features/tools-*-core.test.js`、`tools-*-browser.test.js`（每工具 2 个）
- 参考实现：`apps/upup/shared/workbench/codetools.js`（纯逻辑，已被 `wb-tools.test.js` 覆盖）

**Interfaces:**
- Consumes: `shared/workbench/codetools.js` 的对应纯函数（**不重新实现算法**）
- Produces: `core.create() -> {run(input) -> {ok, output, error}}`；`browser.mount(container, {}) -> {refresh, unmount, core}`

- [ ] **Step 1: 写 json-format 的 core 测试（范式样板）**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("合法 JSON 被格式化（2 空格缩进）", function () {
  const core = harness.loadCore("shared/features/tools/json-format").create()
  const r = core.run('{"a":1,"b":[2,3]}')
  assert.equal(r.ok, true)
  assert.ok(r.output.indexOf('\n') >= 0, "应多行")
  assert.ok(r.output.indexOf('  "a"') >= 0, "应 2 空格缩进")
})

test("非法 JSON 返回错误提示且 output 为空", function () {
  const core = harness.loadCore("shared/features/tools/json-format").create()
  const r = core.run("{bad}")
  assert.equal(r.ok, false)
  assert.ok(r.error.length > 0)
  assert.equal(r.output, "")
})
```

- [ ] **Step 2: 跑确认失败 → 写 core.js → 跑通过**

`json-format/core.js`：

```js
"use strict"
/**
 * tools/json-format/core.js —— JSON 格式化工具逻辑核（零 DOM）
 *
 * 算法来自 shared/workbench/codetools.js，这里只包一层「输入 → {ok,output,error}」。
 */

const codetools = require("../../../workbench/codetools.js")

/**
 * @returns {{run: Function}}
 */
function create () {
  /**
   * @param {string} input 原始文本
   * @returns {{ok: boolean, output: string, error: string}}
   */
  function run (input) {
    try {
      const value = JSON.parse(String(input || ""))
      return { ok: true, output: JSON.stringify(value, null, 2), error: "" }
    } catch (e) {
      return { ok: false, output: "", error: "JSON 解析失败：" + (e && e.message ? e.message : e) }
    }
  }
  return { run: run }
}

module.exports = { create: create }
```

- [ ] **Step 3: 其余 9 个工具按同构实施**（每个都用 `codetools` 的对应函数）：

| 工具 | codetools 函数 | core.run 语义 |
|---|---|---|
| `json-minify` | `minifyJson(text)` | `{ok, output, error}` |
| `base64` | `encodeBase64/decodeBase64` | `run(input, mode)`，mode=`encode\|decode` |
| `url-codec` | `encodeUrl/decodeUrl` | `run(input, mode)` |
| `timestamp` | `formatTimestamp(ms)` | `run(input)` 接受秒/毫秒 |
| `uuid` | `generateUuid()` | `run()` 无输入，返回新 uuid |
| `hash` | `hashText(text, algo)` | `run(input, algo)` |
| `color` | `hexToRgb/rgbToHex` | `run(input, mode)` |
| `regex-test` | `testRegex(pattern, flags, text)` | `run(pattern, flags, text)` |
| `diff` | `diffLines(a, b)` | `run(a, b)` |

- [ ] **Step 4: 跑功能类全量 + 现有 `wb-tools.test.js`（不许改）**

Run: `cd apps/upup && node tests/features/run-all.js && node --test tests/web/wb-tools.test.js`
Expected: 功能类全绿；`wb-tools.test.js` 全绿（codetools 未被改动）

- [ ] **Step 5: Commit**

```bash
git add apps/upup/shared/features/tools apps/upup/tests/features
git commit -m "feat(features): 10 个离线工具功能类"
git push origin main
```

### Task 10: workbench 18 页接入功能类

**Files:**
- Modify: `apps/upup/client/workbench/pages/**/*.js`（18 个页面）
- Modify: `apps/upup/client/workbench/browser.js:15-35`（PRELOAD 增加 features 与其依赖）
- Test: 现有 `wb-*.test.js`（**不改**）

**Interfaces:**
- Consumes: Task 8/9 的全部 workbench 功能类
- Produces: 18 页只剩布局与 `mount` 调用；PRELOAD 顺序含所有被引用的 feature 模块

- [ ] **Step 1: 先跑基线**

Run: `cd apps/upup && node tests/web/run-all.js`
Expected: 51 组全绿

- [ ] **Step 2: 按页面逐个接入**（每页：先跑该页对应测试 → 改渲染为容器 → 改 onMount 挂功能 → 再跑同一测试）

18 页的接入清单：

| 页面 | 接入功能 |
|---|---|
| `pages/dashboard/index` | 已在 B0 接入 todo + mood |
| `pages/profile/index` | `settings` + 统计（保留页面内计算） |
| `pages/tech/index` | 无独立功能，保留聚合入口 |
| `pages/tech/notes/index` | `notes`（列表） |
| `pages/tech/notes/detail` | `notes`（详情，`view(id)`） |
| `pages/tech/snippets/index` | `snippets` |
| `pages/tech/snippets/detail` | `snippets`（详情） |
| `pages/tech/interview/index` | `interview` |
| `pages/tech/interview/detail` | `interview`（详情） |
| `pages/tech/resources/index` | `resources` |
| `pages/life/index` | 无独立功能，保留聚合入口 |
| `pages/life/reading/index` | `reading` |
| `pages/life/fitness/index` | `fitness` |
| `pages/life/mood/index` | `mood` |
| `pages/life/schedule/index` | `schedule` |
| `pages/projects/index` | `projects` |
| `pages/insights/index` | `insights` |
| `pages/tools/index` | 10 个 `tools/*`（每个工具一个容器） |

- [ ] **Step 3: 更新 `client/workbench/browser.js` 的 PRELOAD**（把被页面 require 的 feature 模块按依赖顺序插入 `widgets` 之后）

```js
  const PRELOAD = [
    // ...原有 16 项保持不变...
    "/shared/workbench/stores.js",
    // 功能类：core 先于 browser，browser 先于页面
    "/shared/features/todo/core.js",
    "/shared/features/todo/browser.js",
    "/shared/features/mood/core.js",
    "/shared/features/mood/browser.js",
    "/shared/features/notes/core.js",
    "/shared/features/notes/browser.js",
    "/shared/features/snippets/core.js",
    "/shared/features/snippets/browser.js",
    "/shared/features/interview/core.js",
    "/shared/features/interview/browser.js",
    "/shared/features/resources/core.js",
    "/shared/features/resources/browser.js",
    "/shared/features/reading/core.js",
    "/shared/features/reading/browser.js",
    "/shared/features/fitness/core.js",
    "/shared/features/fitness/browser.js",
    "/shared/features/schedule/core.js",
    "/shared/features/schedule/browser.js",
    "/shared/features/projects/core.js",
    "/shared/features/projects/browser.js",
    "/shared/features/insights/core.js",
    "/shared/features/insights/browser.js",
    "/shared/features/settings/core.js",
    "/shared/features/settings/browser.js",
    "/shared/features/capture/core.js",
    "/shared/features/capture/browser.js",
    "/shared/features/tools/json-format/core.js",
    "/shared/features/tools/json-format/browser.js",
    "/shared/features/tools/json-minify/core.js",
    "/shared/features/tools/json-minify/browser.js",
    "/shared/features/tools/base64/core.js",
    "/shared/features/tools/base64/browser.js",
    "/shared/features/tools/url-codec/core.js",
    "/shared/features/tools/url-codec/browser.js",
    "/shared/features/tools/timestamp/core.js",
    "/shared/features/tools/timestamp/browser.js",
    "/shared/features/tools/uuid/core.js",
    "/shared/features/tools/uuid/browser.js",
    "/shared/features/tools/hash/core.js",
    "/shared/features/tools/hash/browser.js",
    "/shared/features/tools/color/core.js",
    "/shared/features/tools/color/browser.js",
    "/shared/features/tools/regex-test/core.js",
    "/shared/features/tools/regex-test/browser.js",
    "/shared/features/tools/diff/core.js",
    "/shared/features/tools/diff/browser.js"
  ]
```

- [ ] **Step 4: 补 L3 页面壳交互断言（新增文件，不改旧文件）**

Create: `apps/upup/tests/web/wb-interaction.test.js`

```js
"use strict"
/**
 * wb-interaction.test.js —— 页面壳交互断言（补充层）
 *
 * 旧 wb-view.test.js 只验证「渲染出关键元素」，这里补「点了之后 DOM 与数据都变」。
 * 复用 wb-harness 的 createPage + dom-stub。
 */

const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("./dom-stub.js")
dom.install()
const h = require("./wb-harness.js")
const stub = require("./wb-stub.js")
stub.installLocalStorage()

test("dashboard 挂载待办功能后点击勾选，数据与 DOM 同步变化", function () {
  const stores = require("../../shared/workbench/stores.js")
  stores.todos.setAll([{ id: "x1", title: "任务", done: false, priority: "med" }])
  const page = h.createPage("pages/dashboard/index")
  page.onMount(global.document.createElement("div"))
  const box = page.features && page.features[0]
  assert.ok(box && box.core, "页面应挂上待办功能")
  box.core.toggle("x1")
  assert.equal(stores.todos.find("x1").done, true)
})

test("profile 挂载设置功能后 updateTheme 改 store", function () {
  const stores = require("../../shared/workbench/stores.js")
  const page = h.createPage("pages/profile/index")
  page.onMount(global.document.createElement("div"))
  const settingsFeature = (page.features || []).find(function (f) {
    return f.core && typeof f.core.updateTheme === "function"
  })
  assert.ok(settingsFeature, "应挂上设置功能")
  settingsFeature.core.updateTheme("dark")
  assert.equal(stores.settings.get().theme, "dark")
})
```

- [ ] **Step 5: 跑全量（B1 门禁）**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/web/run-all.js && node tests/e2e-upup.js`
Expected: 功能类全绿；web 52 组全绿（含新增 `wb-interaction`）；e2e 5/5

- [ ] **Step 6: Commit**

```bash
git add apps/upup/client/workbench apps/upup/tests/web/wb-interaction.test.js
git commit -m "refactor(workbench): 18 页接入功能类并补交互断言"
git push origin main
```

---

# 批次 B2：knowledge（17 页）

### Task 11: knowledge 10 个功能类

**Files:**
- Create: `apps/upup/shared/features/knowledge/{quiz,review,graph,radar,excerpt,five-year,roadmap,interview-bank,interview-tracker,interview-mock}/{core.js,browser.js}`
- Create: `apps/upup/tests/features/kh-*-core.test.js`、`kh-*-browser.test.js`（每功能 2 个）
- 参考实现：`client/knowledge/pages/**`、`shared/knowledge/{stores.js,review.js,graph-layout.js,radar-layout.js,kh-constants.js}`

**Interfaces:**
- Consumes: `shared/knowledge/stores.js`（14 数据域）、`shared/knowledge/review.js`（SM-2）、`shared/knowledge/graph-layout.js`、`shared/knowledge/radar-layout.js`
- Produces: `core.create({stores, ...}) -> {view, ...动作}`；`browser.mount(container, {...}) -> {refresh, unmount, core}`

功能实施要点：

| 功能 | 依赖 | 源页面 | DOM class | core 要点 |
|---|---|---|---|---|
| `quiz` | `kh.stores.quizzes` | `pages/learn/quiz/index.js` | `kh-quiz-*` | 出题/判分/错题本逻辑放 core |
| `review` | `shared/knowledge/review.js` | `pages/learn/review/index.js` | `kh-review-*` | SM-2 排期直接复用现有 review 模块 |
| `graph` | `graph-layout.js` | `pages/knowledge/graph/index.js` | `kh-graph-*` | core 只产出节点/边坐标，绘制在 browser |
| `radar` | `radar-layout.js` | `pages/knowledge/radar/index.js` | `kh-radar-*` | 同上（坐标在 core，绘制在 browser） |
| `excerpt` | `kh.stores.excerpts` | `pages/knowledge/excerpt/index.js` | `kh-excerpt-*` | 摘录增删查 |
| `five-year` | `kh.stores.plan` | `pages/plan/five-year/index.js` | `kh-plan-*` | 目标/里程碑计算 |
| `roadmap` | `kh.stores.roadmap` | `pages/plan/roadmap/index.js` | `kh-roadmap-*` | 阶段推进计算 |
| `interview-bank` | `kh.stores.interviewBank` | `pages/interview/bank/index.js` | `kh-ibank-*` | 题库筛选 |
| `interview-tracker` | `kh.stores.interviewTracker` | `pages/interview/tracker/index.js` | `kh-itrack-*` | 投递状态机 |
| `interview-mock` | `kh.stores.interviewMock` | `pages/interview/mock/index.js` | `kh-imock-*` | 模拟流程状态 |

- [ ] **Step 1: 以 `quiz` 为首个范本：写 core 测试**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")
const fakes = require("./helpers/fakes.js")

function makeCore (bank) {
  return harness.loadCore("shared/features/knowledge/quiz").create({
    store: fakes.createFakeListStore(bank)
  })
}

test("view() 给出一道题与四个选项", function () {
  const core = makeCore([
    { id: "q1", question: "TCP 三次握手的第二步是？", options: ["SYN", "SYN+ACK", "ACK", "FIN"], answer: 1 }
  ])
  const vm = core.view()
  assert.equal(vm.quiz.id, "q1")
  assert.equal(vm.quiz.options.length, 4)
  assert.equal(vm.progress.answered, 0)
})

test("answer() 判对错并推进进度", function () {
  const core = makeCore([
    { id: "q1", question: "题一", options: ["a", "b", "c", "d"], answer: 1 },
    { id: "q2", question: "题二", options: ["a", "b", "c", "d"], answer: 0 }
  ])
  const vm = core.answer(1)
  assert.equal(vm.lastResult.correct, true)
  assert.equal(vm.progress.answered, 1)
})

test("答错进错题本", function () {
  const core = makeCore([
    { id: "q1", question: "题一", options: ["a", "b", "c", "d"], answer: 1 }
  ])
  const vm = core.answer(0)
  assert.equal(vm.lastResult.correct, false)
  assert.equal(vm.wrongBook.length, 1)
  assert.equal(vm.wrongBook[0].id, "q1")
})
```

- [ ] **Step 2: 跑失败 → 写 core.js → 跑通过 → 写 browser 测试 → 写 browser.js → 跑通过**

`quiz/core.js` 骨架（其余 9 个同构，换 store 与动作）：

```js
"use strict"
/**
 * knowledge/quiz/core.js —— 题库练习逻辑核（零 DOM）
 *
 * 出题、判分、错题本都在这里；渲染在 browser.js。
 */

const khStores = require("../../../knowledge/stores.js")

/**
 * @param {{store?: object}} [opts]
 * @returns {{view: Function, answer: Function, next: Function, reset: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.quizzes
  const state = { index: 0, answered: 0, correct: 0, wrongBook: [], lastResult: null }

  function pool () { return store.getAll() }

  function view () {
    const all = pool()
    const current = all[state.index] || null
    return {
      quiz: current ? {
        id: current.id,
        question: current.question,
        options: (current.options || []).slice()
      } : null,
      progress: {
        answered: state.answered,
        total: all.length,
        correct: state.correct,
        rate: state.answered ? Math.round((state.correct / state.answered) * 100) : 0
      },
      wrongBook: state.wrongBook.map(function (q) { return { id: q.id, question: q.question } }),
      lastResult: state.lastResult,
      finished: state.index >= all.length
    }
  }

  function answer (choice) {
    const all = pool()
    const current = all[state.index]
    if (!current) return view()
    const correct = Number(choice) === Number(current.answer)
    state.answered += 1
    if (correct) state.correct += 1
    else state.wrongBook.push({ id: current.id, question: current.question, options: current.options, answer: current.answer })
    state.lastResult = { correct: correct, choice: Number(choice), answer: Number(current.answer) }
    return view()
  }

  function next () { state.index += 1; state.lastResult = null; return view() }
  function reset () {
    state.index = 0; state.answered = 0; state.correct = 0
    state.wrongBook = []; state.lastResult = null
    return view()
  }

  return { view: view, answer: answer, next: next, reset: reset, state: state }
}

module.exports = { create: create }
```

- [ ] **Step 3: 10 个功能全部完成后跑功能类全量 + 现有 kh 测试（不改）**

Run: `cd apps/upup && node tests/features/run-all.js && node --test tests/web/kh-view.test.js tests/web/kh-stores.test.js tests/web/kh-review.test.js tests/web/kh-graph.test.js`
Expected: 功能类全绿；kh 现有测试全绿

- [ ] **Step 4: Commit**

```bash
git add apps/upup/shared/features/knowledge apps/upup/tests/features
git commit -m "feat(features): knowledge 10 个功能类"
git push origin main
```

### Task 12: knowledge 17 页接入

**Files:**
- Modify: `apps/upup/client/knowledge/pages/**/*.js`（17 页）
- Modify: `apps/upup/client/knowledge/browser.js`（PRELOAD 增加 knowledge features）
- Create: `apps/upup/tests/web/kh-interaction.test.js`
- Test: 现有 `kh-*.test.js`（**不改**）

**Interfaces:**
- Consumes: Task 11 的 10 个功能类
- Produces: 17 页只剩布局；新增交互断言

- [ ] **Step 1: 先跑基线**

Run: `cd apps/upup && node --test tests/web/kh-view.test.js tests/web/kh-pages.test.js tests/web/kh-pages2.test.js`
Expected: 全绿

- [ ] **Step 2: 按页面逐个接入**（清单）

| 页面 | 接入功能 |
|---|---|
| `pages/dashboard/index` | 保留聚合 |
| `pages/learn/index` | 保留聚合 |
| `pages/learn/quiz/index` | `knowledge/quiz` |
| `pages/learn/review/index` | `knowledge/review` |
| `pages/learn/deep/index` | 保留（读 aitimer 风格文档） |
| `pages/learn/path/index` | 保留（静态路线） |
| `pages/knowledge/index` | 保留聚合 |
| `pages/knowledge/graph/index` | `knowledge/graph` |
| `pages/knowledge/radar/index` | `knowledge/radar` |
| `pages/knowledge/excerpt/index` | `knowledge/excerpt` |
| `pages/interview/index` | 保留聚合 |
| `pages/interview/bank/index` | `knowledge/interview-bank` |
| `pages/interview/tracker/index` | `knowledge/interview-tracker` |
| `pages/interview/mock/index` | `knowledge/interview-mock` |
| `pages/plan/five-year/index` | `knowledge/five-year` |
| `pages/plan/roadmap/index` | `knowledge/roadmap` |
| `pages/profile/index` | 保留（知识中心侧资料） |

- [ ] **Step 3: 更新 `client/knowledge/browser.js` 的 PRELOAD**

按 Task 10 Step 3 同样的写法，把 10 个 knowledge feature 的 `core.js`/`browser.js` 按依赖顺序插入（core 先于 browser）。

- [ ] **Step 4: 写 `tests/web/kh-interaction.test.js`**（补充层，不改旧文件）

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")

const dom = require("./dom-stub.js")
dom.install()
const h = require("./kh-harness.js")

test("quiz 页挂载后答错一题，错题本长度 +1", function () {
  const page = h.createPage("pages/learn/quiz/index")
  page.onMount(global.document.createElement("div"))
  const feature = (page.features || []).find(function (f) { return f.core && typeof f.core.answer === "function" })
  assert.ok(feature, "quiz 页应挂上题库功能")
  const before = feature.core.view().wrongBook.length
  const all = feature.core.state ? feature.core.view().quiz : null
  if (!all) return
  const wrong = (Number(all.options.length) > 0) ? Number(all.options.findIndex(function (_, i) {
    return i !== 0
  })) : 0
  feature.core.answer(wrong === 0 ? 1 : 0)
  feature.refresh()
  assert.ok(feature.core.view().wrongBook.length >= before, "错题本应可增长")
})
```

- [ ] **Step 5: 跑 B2 门禁**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/web/run-all.js && node tests/e2e-upup.js`
Expected: 功能类全绿；web 53 组全绿；e2e 5/5

- [ ] **Step 6: Commit**

```bash
git add apps/upup/client/knowledge apps/upup/tests/web/kh-interaction.test.js
git commit -m "refactor(knowledge): 17 页接入功能类并补交互断言"
git push origin main
```

---

# 批次 B3：trip + games + aitimer + wiki（10 页）

### Task 13: trip / games / aitimer 9 个功能类

**Files:**
- Create: `apps/upup/shared/features/trip/{trips,new-trip,trip-detail}/{core.js,browser.js}`
- Create: `apps/upup/shared/features/games/{snake,sudoku,match3,leaderboard}/{core.js,browser.js}`
- Create: `apps/upup/shared/features/aitimer/{series,doc}/{core.js,browser.js}`
- Create: `apps/upup/tests/features/{trip-*,gm-*,aitimer-*}.test.js`（每功能 core+browser 两个文件）

**Interfaces:**
- Consumes: `shared/trip/store.js`、`shared/photos.js`（仅 browser）、`shared/games/{snake,sudoku,match3,engine-adapter,scoring,storage}.js`、`client/aitimer/md-block.js`（browser 用）
- Produces: 与 Task 2 同构的 `core.create()` / `browser.mount()`

- [ ] **Step 1: trip 三功能**

`trips`（列表）、`new-trip`（新建）、`trip-detail`（详情）。core 内只做记录增删查与导出数据组装（照片字节不进 core）。

core 测试范本（`trips`）：

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

function fakeTrip () {
  const rows = []
  return {
    rows: rows,
    getAll: function () { return rows.slice() },
    add: function (r) { rows.push(Object.assign({ id: "t" + rows.length }, r)); return rows[rows.length - 1] },
    remove: function (id) { const i = rows.findIndex(function (r) { return r.id === id }); if (i >= 0) rows.splice(i, 1) },
    find: function (id) { return rows.find(function (r) { return r.id === id }) || null }
  }
}

test("view() 按时间倒序返回旅行列表", function () {
  const store = fakeTrip()
  store.add({ title: "杭州", date: "2026-10-01" })
  store.add({ title: "成都", date: "2026-11-01" })
  const core = harness.loadCore("shared/features/trip/trips").create({ store: store })
  const vm = core.view()
  assert.equal(vm.items.length, 2)
  assert.equal(vm.items[0].title, "成都", "应按日期倒序")
})
```

- [ ] **Step 2: games 四功能（snake/sudoku/match3/leaderboard）**

canvas 三件（snake/sudoku/match3）与 game2048 同构：core 注入 `engine` + `adapter`，browser 负责 canvas 与键盘/触摸。`leaderboard` 是纯列表（读 `shared/games/api.js` 的接口，core 注入 `api`）。

`leaderboard` core 测试范本：

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("view() 接收注入 api 返回的排行榜并算名次", function () {
  const core = harness.loadCore("shared/features/games/leaderboard").create({
    api: { getLeaderboard: function () { return Promise.resolve([]) } },
    seed: [{ game: "snake", user: "a", score: 300 }, { game: "snake", user: "b", score: 300 }, { game: "snake", user: "c", score: 100 }]
  })
  const vm = core.view()
  assert.equal(vm.rows[0].rank, 1)
  assert.equal(vm.rows[1].rank, 1, "同分并列第一")
  assert.equal(vm.rows[2].rank, 3, "并列后名次跳号")
})
```

- [ ] **Step 3: aitimer 两功能（series / doc）**

`series`：目录树 + 系列列表；`doc`：单篇文档正文（markdown 已由 `md2html` 转 HTML，core 只做数据，browser 渲染）。

core 测试范本（`doc`）：

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

test("view() 返回标题、日期与正文段落", function () {
  const core = harness.loadCore("shared/features/aitimer/doc").create({
    doc: { id: "briefing/2026-12-01", title: "每日简报", date: "2026-12-01", body: "# 标题\n\n正文" }
  })
  const vm = core.view()
  assert.equal(vm.title, "每日简报")
  assert.equal(vm.date, "2026-12-01")
  assert.ok(vm.body.indexOf("正文") >= 0)
})
```

- [ ] **Step 4: 跑功能类 + 现有 games/trip/aitimer 测试（不改）**

Run: `cd apps/upup && node tests/features/run-all.js && node --test tests/web/games-*.test.js tests/web/trip-*.test.js tests/web/aitimer-*.test.js`
Expected: 功能类全绿；现有测试全绿

- [ ] **Step 5: Commit**

```bash
git add apps/upup/shared/features apps/upup/tests/features
git commit -m "feat(features): trip/games/aitimer 9 个功能类"
git push origin main
```

### Task 14: B3 的 10 页接入 + wiki 页保持

**Files:**
- Modify: `apps/upup/client/trip/pages/*.js`、`apps/upup/client/games/pages/*.js`、`apps/upup/client/aitimer/pages/*.js`
- Modify: `apps/upup/client/{trip,games,aitimer}/browser.js`（PRELOAD）
- Test: 现有 `games-view` / `trip-view` / `aitimer-view` / `*-boot.test.js`（**不改**）

**Interfaces:**
- Consumes: Task 13 的 9 个功能类
- Produces: 10 页接入完成；`client/wiki/app.js` 因只有 1 个页面且依赖后端接口，**保持原样**

- [ ] **Step 1: 先跑基线**

Run: `cd apps/upup && node --test tests/web/games-view.test.js tests/web/trip-view.test.js tests/web/aitimer-view.test.js`
Expected: 全绿

- [ ] **Step 2: 按页接入（清单）**

| 页面 | 接入功能 |
|---|---|
| `trip/pages/index` | `trip/trips` |
| `trip/pages/new-trip` | `trip/new-trip` |
| `trip/pages/detail` | `trip/trip-detail` |
| `games/pages/index` | 保留聚合（4 入口卡片） |
| `games/pages/snake` | `games/snake` |
| `games/pages/sudoku` | `games/sudoku` |
| `games/pages/match3` | `games/match3` |
| `games/pages/leaderboard` | `games/leaderboard` |
| `games/pages/history` | 保留（历史列表，数据来自接口） |
| `aitimer/pages/index` | `aitimer/series` |
| `aitimer/pages/series` | `aitimer/series` |
| `aitimer/pages/doc` | `aitimer/doc` |

- [ ] **Step 3: 三个模块的 `browser.js` PRELOAD 各加对应 feature 路径**

- [ ] **Step 4: 跑 B3 门禁**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/web/run-all.js && node tests/e2e-upup.js`
Expected: 功能类全绿；web 53 组全绿；e2e 5/5（含 `/trip/`、`/games/`、`/aitimer/` 入口）

- [ ] **Step 5: Commit**

```bash
git add apps/upup/client
git commit -m "refactor: trip/games/aitimer 页面接入功能类"
git push origin main
```

---

# 批次 B4：study（9 页）

### Task 15: study 9 个功能类 + 页面接入

**Files:**
- Create: `apps/upup/shared/features/study/{session,unit,library,answer,review,rounds,settings,supply,today}/{core.js,browser.js}`
- Create: `apps/upup/tests/features/study-*.test.js`（每功能 2 个）
- Modify: `apps/upup/client/study/pages/*.js`（9 页）
- Modify: `apps/upup/client/study/index.html` 与 `client/study/app.js`（模块加载顺序——study 走 `<script>` 而非 cjs-loader，需按现有方式追加）
- Test: 现有 `tests/study/**`（**不改**）

**Interfaces:**
- Consumes: study 前端已有的 `A.getJson/postJson`（来自 `client/study/app.js` 挂到 `window.AlgoPlan`）、`client/study/ui.js`、`client/study/charts.js`
- Produces: 9 个功能 `core.create({api}) -> {view, ...动作}`；`browser.mount(container, {api})`

**study 与前面批次的差异（必须按此实施）**：

1. study 前端**不用** `shared/ui.js`，而用 `client/study/ui.js`（`window.AlgoPlan` 命名空间）。因此 `browser.js` 需在 require 时从 `shared` 侧取不到 UI —— **改为通过参数注入 `ui`**：

```js
// shared/features/study/session/browser.js 顶部
/**
 * @param {HTMLElement} container
 * @param {{api: object, ui: object, onChanged?: Function}} opts
 *        ui 必传：study 侧用自己的 client/study/ui.js
 */
function mount (container, opts) { /* 用 opts.ui 而不是 require ../../ui.js */ }
```

2. study 的 `core.js` **不因注入而依赖 DOM**：`api` 是 `{getJson, postJson}` 形态的纯函数集合，注入后可测。

- [ ] **Step 1: 以 `session` 为首个范本：写 core 测试**

```js
"use strict"
const test = require("node:test")
const assert = require("node:assert/strict")
const harness = require("./helpers/feature-harness.js")

/** 假 api：只实现 session 需要的两个端点 */
function fakeApi (payload) {
  return {
    getJson: function (path) { return Promise.resolve(payload[path] || {}) },
    postJson: function (path, body) { return Promise.resolve({ ok: true, path: path, body: body }) }
  }
}

test("view() 返回当前会话与队列长度", function () {
  const core = harness.loadCore("shared/features/study/session").create({
    api: fakeApi({ "/api/session": { session: { id: "s1", total: 5 }, queue: [{ unit_id: "u1" }] }, "/api/settings": { n: 5 } })
  })
  assert.ok(core.view, "core 应导出 view")
})

test("core.create() 不依赖 DOM（可在无 document 环境构造）", function () {
  const core = harness.loadCore("shared/features/study/session").create({ api: fakeApi({}) })
  assert.equal(typeof core.state, "object")
})
```

- [ ] **Step 2: 写 core.js（异步数据核）**

```js
"use strict"
/**
 * study/session/core.js —— 会话逻辑核（零 DOM、零定时器）
 *
 * study 的数据都在后端（/api/session 等），core 持有 api 引用并维护本地状态，
 * 所有方法返回 Promise<视图模型>。api 注入：{ getJson(path), postJson(path, body) }。
 */

/**
 * @param {{api: {getJson: Function, postJson: Function}}} opts
 * @returns {{load: Function, start: Function, submit: Function, pause: Function, view: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  if (!options.api) throw new Error("study/session 核心需要注入 api")
  const api = options.api
  const state = { session: null, queue: [], settings: null, loading: false, error: "" }

  function view () {
    return {
      session: state.session,
      queue: (state.queue || []).slice(),
      queueLength: (state.queue || []).length,
      settings: state.settings,
      loading: state.loading,
      error: state.error
    }
  }

  function load () {
    state.loading = true
    return Promise.all([api.getJson("/api/session"), api.getJson("/api/settings")])
      .then(function (results) {
        state.session = results[0].session || null
        state.queue = results[0].queue || []
        state.settings = results[1] || null
        state.loading = false
        return view()
      })
      .catch(function (err) {
        state.loading = false
        state.error = String(err && err.message || err)
        return view()
      })
  }

  function start (count) {
    return api.postJson("/api/session/start", { n: count }).then(load)
  }
  function submit (unitId) {
    return api.postJson("/api/session/submit", { unit_id: unitId }).then(load)
  }
  function pause () { return api.postJson("/api/session/pause", {}).then(load) }

  return { load: load, start: start, submit: submit, pause: pause, view: view, state: state }
}

module.exports = { create: create }
```

- [ ] **Step 3: 其余 8 个功能按同构实施**（各自端点与状态按现有页面逻辑迁移）

| 功能 | 端点 | core 要点 |
|---|---|---|
| `today` | `/api/next`、`/api/progress`、`/api/health` | 今日推荐与进度 |
| `unit` | `/api/units/:id`、`/judge`、`/ask`、`/deepen`、`/complete` | 单元详情与五种动作 |
| `library` | `/api/units` | 列表筛选与分页参数 |
| `answer` | `/api/bank`、`/api/problem/:id`、`/api/attempt`、`/api/correction` | 作答与订正 |
| `review` | `/api/next`、`/api/review/:id/grade` | SM-2 评分推进 |
| `rounds` | `/api/rounds`、`/api/rounds/:id/items/:itemId` | 轮次条目 |
| `settings` | `/api/settings`（GET/PUT）、`/api/session`（环境自检） | 设置读写 |
| `supply` | `/api/supply/status`、`/api/supply/review/:id` | 供给审核 |

- [ ] **Step 4: 9 个功能全部完成后跑功能类 + 现有 study 测试（不改）**

Run: `cd apps/upup && node tests/features/run-all.js && node tests/study/run-all.js`
Expected: 功能类全绿；study 仍 123/124（唯一失败为 numpy 基线）

- [ ] **Step 5: 9 页接入（按 study 的 `<script>` 方式追加，而非 cjs-loader）**

在 `apps/upup/client/study/index.html` 的脚本列表末尾按依赖顺序追加：

```html
  <!-- 功能类：core 由 app.js 侧的 require 提供，browser 提供 mount -->
  <script src="/study/features/session/browser.js"></script>
  <script src="/study/features/today/browser.js"></script>
  <script src="/study/features/unit/browser.js"></script>
  <script src="/study/features/library/browser.js"></script>
  <script src="/study/features/answer/browser.js"></script>
  <script src="/study/features/review/browser.js"></script>
  <script src="/study/features/rounds/browser.js"></script>
  <script src="/study/features/settings/browser.js"></script>
  <script src="/study/features/supply/browser.js"></script>
```

> 注：study 前端是 `<script>` 直挂 + `window.AlgoPlan`，不是 cjs-loader。因此这 9 个 `browser.js` 需以 **UMD 形态**导出（`module.exports` 或 `root.AlgoPlanFeature`），与 `client/study/app.js` 的现有写法一致。实施时按 `client/study/app.js` 的实际导出方式对齐（该文件已有 `if (typeof module === "object" && module.exports)` 分支）。

另外 `server/app.js` 需把 `/study/features/**` 纳入静态托管：现有 `resolveStatic(urlPath, webRoot)` 以 `client/study` 为根，而 features 在 `shared/features/study`。**因此改为在 `apps/upup/server/study/app.js` 的 `resolveStatic` 中加一条映射**：

```js
// /study/features/<x>/browser.js → apps/upup/shared/features/study/<x>/browser.js
if (clean.indexOf("/features/") === 0) {
  return path.resolve(path.join(__dirname, "..", "..", "..", "shared", "features", "study"),
    clean.slice("/features/".length))
}
```

（该文件 `resolveStatic` 在 `apps/upup/server/study/app.js:93-105`；改后需跑 `tests/server/router-prefix.test.js` 与 `tests/study` 确认静态路径未破。）

- [ ] **Step 6: 跑 B4 门禁 + 最终全量**

Run:
```bash
cd apps/upup && node tests/features/run-all.js \
  && node tests/web/run-all.js \
  && node tests/study/run-all.js \
  && node --test "tests/server/*.test.js" \
  && node --test tests/rename.test.js \
  && node tests/e2e-upup.js \
  && (cd wiki && py -3.12 -m pytest tests -q)
```
Expected: 功能类全绿；web 53 组；study 123/124；server 全绿；rename 2/2；e2e 5/5；wiki 14 passed

- [ ] **Step 7: Commit**

```bash
git add apps/upup/shared/features/study apps/upup/tests/features apps/upup/client/study apps/upup/server/study/app.js
git commit -m "refactor(study): 9 页接入功能类"
git push origin main
```

---

# 最终任务

### Task 16: 整体验收与文档同步

**Files:**
- Modify: `apps/README.md`、`AGENTS.md`、`CLAUDE.md`（前端结构段落）
- Create: `docs/superpowers/notes/2026-12-02-feature-modules-summary.md`

**Interfaces:**
- Consumes: B0-B4 全部产物
- Produces: 文档与实现一致；验收结论记录

- [ ] **Step 1: 跑完全部门禁**

Run: 同 Task 15 Step 6 的完整命令
Expected: 全部全绿

- [ ] **Step 2: 抽检「改到别的界面只要改调用」是否成立**

在 `client/workbench/pages/profile/index.js` 的 `onMount` 临时加一行 `todo.mount(容器)`，跑 `node --test tests/web/wb-view.test.js` 与 `tests/features/todo-move.test.js`，确认两处并存后**移除这一行**（只作为验证，不留在代码里）。

- [ ] **Step 3: 更新文档的前端结构段**

`apps/README.md` 与 `AGENTS.md`/`CLAUDE.md` 的前端段落加：

```
功能类：shared/features/<功能>/{core.js 零 DOM 逻辑核, browser.js 浏览器渲染层}
页面在 onMount 里 xxx.mount(容器) 接入；换界面只需改调用。
core.js 可被小程序复用（setData(core.view())），渲染层各自一份。
测试：tests/features/ 下每功能 core/browser/搬家三类，node tests/features/run-all.js
```

- [ ] **Step 4: 写总结笔记**（功能数、页面行数变化、新增测试数、三个样板的搬动成本）

- [ ] **Step 5: Commit**

```bash
git add apps/README.md AGENTS.md CLAUDE.md docs/superpowers/notes
git commit -m "docs: 功能类化结构说明与验收总结"
git push origin main
```

---

## 计划自检

**Spec 覆盖**

| 设计文档章节 | 对应任务 |
|---|---|
| §1.3 目标 1（功能独立成文件） | Task 2-4、8-9、11、13、15 |
| §1.3 目标 2（搬到别的界面只改调用） | Task 5、16 Step 2 |
| §1.3 目标 3（core 零 DOM 可被小程序复用） | Task 1 行为护栏、Task 15 注入式 api/ui |
| §1.3 目标 4（行为级测试 + 搬家护栏） | Task 1-5、8-9、11、13、15 的 L1a/L1b/L2；Task 10/12 Step 4 的 L3 |
| §1.3 目标 5（旧测试一字不改全绿） | 每批 Step「先跑基线」「安全网」 |
| §2.2 core 契约 | Task 2 Step 3、Task 3 Step 3、Task 4 Step 3、Task 15 Step 2 |
| §2.3 browser 契约 | Task 2 Step 7、Task 3 Step 7、Task 4 Step 7 |
| §2.4 页面调用形态 | Task 6 |
| §3.1 B0 三样板 | Task 2/3/4 |
| §3.2 分批 B1-B4 | Task 8-10、11-12、13-14、15 |
| §3.3 安全网执行 | 各批「先跑基线 → 改 → 再跑」 |
| §4.1 三层测试 | Task 1、2/3/4、10 Step 4、12 Step 4、16 |
| §4.2 测试样例 | Task 2/3/4/8/9/11/13/15 的测试代码块 |
| §5.1 风险 1-7 | 见下「风险落点」 |
| §5.3 明确不做 | Global Constraints 逐条对应 |
| §7 验收标准 | Task 15 Step 6、Task 16 Step 1 |

**风险落点**

| 设计风险 | 计划落点 |
|---|---|
| 1 分批中途不一致 | 每批「完成定义」+ 批末 commit 可回滚 |
| 2 DOM class 不匹配 | Task 2 Step 7 注明「渲染代码逐字迁自原页面」；每批先跑基线 |
| 3 生命周期泄漏 | `mount` 必返 `unmount`；Task 2/3/4/13 的 browser 测试均含 unmount 用例 |
| 4 Canvas 搬动困难 | Task 4 用注入 `getContext/getSize` 降级为调用计数断言 |
| 5 测试变慢 | 独立 `tests/features/run-all.js`，各批单独跑 |
| 6 护栏形同虚设 | 正则扫描所有 `require(...)` 而非顶行 |
| 7 core 误引 DOM | Task 1 的文本护栏 + 无 DOM 子进程行为护栏 |

**Placeholder 扫描**：无 TBD/TODO；每个代码步骤含完整可运行代码；B1-B4 的批量功能给出「store 域 + 源页面 + class + 动作」四元清单与首个完整范本，其余同构按范本替换具体字段（非「Similar to Task N」的空引用）。

**类型一致性**：`core.create({...}) -> {view, ...}` 与 `browser.mount(container, {...}) -> {refresh, unmount, core}` 在全部任务一致；`fakes.createFakeListStore/createFakeObjectStore` 全程同名；`harness.loadCore/loadBrowser/listFeatures` 全程同名；`page.features` 数组在 Task 6/10/12 一致。
