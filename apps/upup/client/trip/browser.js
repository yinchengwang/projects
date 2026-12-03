"use strict"
/**
 * browser.js —— trip 模块的浏览器入口
 *
 * 与 workbench 的 browser.js 同构：按依赖顺序预载 CommonJS 模块，再挂载页面。
 *
 * 注意 PAGES 里的路径是 **URL 路径**（静态根是 apps/web/web/），
 * 所以是 "/trip/pages/index.js"，不是文件系统里的 "web/trip/..."。
 */

;(function () {
  "use strict"

  const CJS = window.CJS

  /**
   * 按依赖顺序预载的模块路径。
   *
   * ui.js / platform.js 也在其中：页面模块用 require() 取它们，
   * 而 cjs-loader 的同步 require 只认已载入缓存的模块。
   */
  const PRELOAD = [
    "/shared/ui.js",
    "/shared/platform.js",
    "/shared/core/id.js",
    "/shared/core/storage.js",
    "/shared/photos.js",
    "/shared/trip/format.js",
    "/shared/trip/store.js",
    "/shared/trip/export.js",
    // trip 功能类：core 先于 browser，且都在页面之前预载。
    "/shared/features/trip/trips/core.js",
    "/shared/features/trip/trips/browser.js",
    "/shared/features/trip/new-trip/core.js",
    "/shared/features/trip/new-trip/browser.js",
    "/shared/features/trip/trip-detail/core.js",
    "/shared/features/trip/trip-detail/browser.js"
  ]

  /** 模块内路径 → 页面文件路径（URL 路径） */
  const PAGES = {
    "/pages/index": "/trip/pages/index.js",
    "/pages/new-trip": "/trip/pages/new-trip.js",
    "/pages/detail": "/trip/pages/detail.js"
  }

  let currentPage = null

  function draw () {
    const rootEl = document.getElementById("app-main")
    if (!rootEl) return
    while (rootEl.children.length) rootEl.removeChild(rootEl.children[0])
    if (!currentPage) return
    const node = currentPage.render(currentPage.state)
    if (node) rootEl.appendChild(node)
    // 画布必须在进 DOM 之后才能量尺寸
    if (typeof currentPage.attachCanvas === "function") currentPage.attachCanvas()
  }

  /**
   * 给页面补一个 setData：合并到 state 后重画。
   * 页面内部继续沿用小程序写法（setData + render），这里一处适配即可。
   * @param {object} page
   */
  function attach (page) {
    page.setData = function (patch) {
      Object.keys(patch || {}).forEach(function (key) {
        page.state[key] = patch[key]
      })
      draw()
    }
  }

  function showError (title, detail) {
    const rootEl = document.getElementById("app-main")
    if (rootEl && window.AlgoPlanUI) rootEl.appendChild(window.AlgoPlanUI.empty(title, detail))
  }

  /**
   * 把地址栏路径归一成模块内路径。
   *
   * 多认一种写法：`/pages/index/index` 与 `/pages/index` 等价 ——
   * 小程序里的页面目录名与文件名相同时（pages/index/index），容易被写成重复一段。
   * @param {string} pathname
   * @returns {string}
   */
  function normalizeKey (pathname) {
    const key = pathname.replace(/^\/trip/, "").split("?")[0] || "/pages/index"
    if (PAGES[key]) return key
    if (/\/index$/.test(key) && PAGES[key.replace(/\/index$/, "")]) return key.replace(/\/index$/, "")
    return key
  }

  function loadPage (pathname) {
    const key = normalizeKey(pathname)
    const file = PAGES[key]
    if (!file) {
      showError("页面不存在", key)
      return Promise.resolve(null)
    }
    return CJS.load(file).then(function (page) {
      if (currentPage && typeof currentPage.onUnmount === "function") currentPage.onUnmount()
      currentPage = page
      currentPage.state = Object.assign({}, currentPage.data)
      attach(currentPage)
      // onMount 里的 refresh()/setData 已通过 draw() 渲染出容器并挂好功能实例；
      // 这里再 draw() 会清空重建整棵树，把功能实例挂着的容器从 DOM 摘除，
      // 而 trip 模块不像 workbench 那样在 onMount 后调 onLoad/onShow，没有
      // 后续 setData 触发重挂 → 首屏空白。
      if (typeof currentPage.onMount === "function") currentPage.onMount(document.getElementById("app-main"))
      return currentPage
    })
  }

  function boot () {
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
      showError("模块加载失败", String(err && err.message ? err.message : err))
      console.error("[trip] 加载失败", err)
    })
  }

  boot()
})()
