"use strict"
/**
 * browser.js —— workbench 模块的浏览器入口
 *
 * 按依赖顺序预载模块，再挂载页面。
 * CommonJS 模块由 cjs-loader.js 负责加载（计划一、二的模块一字不改）。
 */

;(function () {
  "use strict"

  const CJS = window.CJS

  /** 按依赖顺序预载的模块路径 */
  const PRELOAD = [
    "/shared/core/id.js",
    "/shared/core/date.js",
    "/shared/core/format.js",
    "/shared/core/constants.js",
    "/shared/core/md2html.js",
    "/shared/core/md.js",
    "/shared/core/storage.js",
    "/shared/core/store.js",
    "/shared/core/theme.js",
    "/shared/core/with-theme.js",
    // ui.js / platform.js 虽然在外壳里也用 <script> 引过（挂到 window 上），
    // 但页面模块走的是 CommonJS require —— 那是 cjs-loader 的缓存，
    // 与 <script> 的全局挂载是两回事，必须在这里也预载一次。
    "/shared/ui.js",
    "/shared/platform.js",
    "/shared/workbench/keys.js",
    "/shared/workbench/seed.js",
    "/shared/workbench/codetools.js",
    "/shared/workbench/stores.js",
    // dashboard 页面同步 require 了这两个功能类，cjs-loader 要求先预载；core 先于 browser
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
    "/shared/features/settings/core.js",
    "/shared/features/settings/browser.js",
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
    // 10 个工具的 browser.js 都同步 require 此模板，必须先于工具 browser 预载
    "/shared/features/tools/_shared/browser-template.js",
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

  /** 模块内路径 → 页面文件路径 */
  const PAGES = {
    "/pages/dashboard/index": "/workbench/pages/dashboard/index.js",
    "/pages/profile/index": "/workbench/pages/profile/index.js",
    "/pages/tech/index": "/workbench/pages/tech/index.js",
    "/pages/tech/notes/index": "/workbench/pages/tech/notes/index.js",
    "/pages/tech/notes/detail": "/workbench/pages/tech/notes/detail.js",
    "/pages/tech/snippets/index": "/workbench/pages/tech/snippets/index.js",
    "/pages/tech/snippets/detail": "/workbench/pages/tech/snippets/detail.js",
    "/pages/tech/interview/index": "/workbench/pages/tech/interview/index.js",
    "/pages/tech/interview/detail": "/workbench/pages/tech/interview/detail.js",
    "/pages/tech/resources/index": "/workbench/pages/tech/resources/index.js",
    "/pages/life/index": "/workbench/pages/life/index.js",
    "/pages/life/reading/index": "/workbench/pages/life/reading/index.js",
    "/pages/life/fitness/index": "/workbench/pages/life/fitness/index.js",
    "/pages/life/mood/index": "/workbench/pages/life/mood/index.js",
    "/pages/life/schedule/index": "/workbench/pages/life/schedule/index.js",
    "/pages/projects/index": "/workbench/pages/projects/index.js",
    "/pages/insights/index": "/workbench/pages/insights/index.js",
    "/pages/tools/index": "/workbench/pages/tools/index.js"
  }

  let currentPage = null

  /**
   * 读取查询串，形状与小程序 onLoad(query) 的参数一致。
   * @returns {object}
   */
  function readQuery () {
    const out = {}
    const search = window.location.search || ""
    if (!search) return out
    new URLSearchParams(search).forEach(function (value, key) { out[key] = value })
    return out
  }

  function draw () {
    const rootEl = document.getElementById("app-main")
    if (!rootEl) return
    // children 是 HTMLCollection，没有 pop()；必须用 removeChild 逐个摘。
    while (rootEl.children.length) rootEl.removeChild(rootEl.children[0])
    if (!currentPage) return
    const node = currentPage.render(currentPage.state)
    if (node) rootEl.appendChild(node)
  }

  /**
   * 给页面补一个 setData：合并到 state 与 data 后重画。
   *
   * 为什么两份都要写：页面内部沿用小程序写法 —— 事件处理器读 this.data.xxx
   * （如 tech/notes/detail 的 onSave 读 this.data.formTitle），render 用的却是
   * this.state（见 loadPage 里的 state = Object.assign({}, data)，只有加载那一刻
   * 拷一次）。只写 state 会让表单填了读不到、tools 页 onOpen 后 active 仍为空。
   * 两条路径必须同步推进，嵌套 key 也要逐层补齐。
   *
   * @param {object} page 页面实例
   */
  function attach (page) {
    page.setData = function (patch) {
      Object.keys(patch || {}).forEach(function (key) {
        const parts = key.split(".")
        let nodeState = page.state
        let nodeData = page.data
        for (let i = 0; i < parts.length - 1; i++) {
          const part = parts[i]
          if (typeof nodeState[part] !== "object" || nodeState[part] === null) nodeState[part] = {}
          if (typeof nodeData[part] !== "object" || nodeData[part] === null) nodeData[part] = {}
          nodeState = nodeState[part]
          nodeData = nodeData[part]
        }
        const field = parts[parts.length - 1]
        nodeState[field] = patch[key]
        nodeData[field] = patch[key]
      })
      draw()
    }
  }

  function loadPage (pathname) {
    const key = pathname.replace(/^\/workbench/, "") || "/pages/dashboard/index"
    const file = PAGES[key]
    if (!file) {
      const rootEl = document.getElementById("app-main")
      if (rootEl) rootEl.appendChild(window.AlgoPlanUI.empty("页面不存在", key))
      return Promise.resolve(null)
    }
    return CJS.load(file).then(function (page) {
      // 切页时先让旧页面收尾，与 games / trip 模块对齐；
      // 页面单例被重复 loadPage 时，onUnmount 会卸掉上一轮挂的功能实例。
      if (currentPage && typeof currentPage.onUnmount === "function") currentPage.onUnmount()
      currentPage = page
      currentPage.state = Object.assign({}, currentPage.data)
      attach(currentPage)
      // 生命周期与小程序一致：onMount 建好容器与主题，onLoad 初始化，onShow 每次进入刷新。
      if (typeof currentPage.onMount === "function") currentPage.onMount(document.getElementById("app-main"))
      if (typeof currentPage.onLoad === "function") currentPage.onLoad(readQuery())
      if (typeof currentPage.onShow === "function") currentPage.onShow()
      // 这里不能再 draw()：13 个接入页的 onMount 都调了 refresh()/refreshNow()，
      // 经 setData 已经 draw 出容器并把功能实例挂在真实节点上；末尾再 draw 会清空
      // 重建整棵树，功能实例留在被摘除的旧容器上 → 首屏功能区全空。
      // 与 knowledge / trip / games / aitimer 四个模块的处理一致，删掉同款末尾 draw()。
      return currentPage
    })
  }

  function boot () {
    // 按依赖顺序串行预载
    let chain = Promise.resolve()
    // 先等会话探测完成：已登录则先切到远端存储，避免页面先按 localStorage 渲染再被覆盖。
    if (window.UPUP_SESSION && window.UPUP_SESSION.ready) {
      chain = chain.then(function () { return window.UPUP_SESSION.ready })
    }
    PRELOAD.forEach(function (p) {
      chain = chain.then(function () { return CJS.load(p) })
    })
    chain.then(function () {
      window.addEventListener("popstate", function () {
        loadPage(window.location.pathname)
      })
      return loadPage(window.location.pathname)
    }).catch(function (err) {
      const rootEl = document.getElementById("app-main")
      if (rootEl) {
        rootEl.appendChild(window.AlgoPlanUI.empty("模块加载失败", String(err && err.message ? err.message : err)))
      }
      console.error("[workbench] 加载失败", err)
    })
  }

  boot()
})()
