"use strict"
/**
 * study/library/browser.js —— 单元库页浏览器渲染层
 *
 * 渲染代码迁自 client/study/pages/library.js，class 名与 UI 构件调用逐字保留。
 * ui 与 api 均由 opts 注入（study 有自己的 client/study/ui.js）。
 *
 * 浏览器里从 UMD 全局取 Core；Node 下仍能 module.exports。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory()
  } else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.library = bucket.library || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.library
    if (!slot || !slot.Core) {
      throw new Error("study/library 缺少 Core：请确认 features/study/library/core.js 先加载")
    }
    return slot.Core
  }

  /** 改地址栏 hash（浏览器里触发 hashchange，页面自己重绘） */
  function gotoHash (hash, opts) {
    const go = opts && opts.go
    if (typeof go === "function") return go(hash)
    const loc = typeof location !== "undefined" ? location : null
    if (loc) loc.hash = hash
  }

  /**
   * 把单元库挂到容器上。
   * @param {HTMLElement} container
   * @param {{api: object, ui: object, filter?: {track?: string, q?: string},
   *          go?: Function, onChanged?: Function, Core?: object}} opts
   * @returns {{refresh: Function, unmount: Function, core: object}}
   */
  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/library 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/library 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const Core = resolveCore(options)
    const core = Core.create({ api: options.api })
    core.setFilter(options.filter || {})
    let destroyed = false

    /**
     * 清空容器。
     *
     * study 的 UI 是注入的（options.ui），契约里没有 clear；注入方（client/study/ui.js）
     * 若有 clear 就用它，否则退到本地实现 —— 这样测试里的 fake ui 不必被迫实现 clear。
     * 不用 innerHTML=""：测试桩的节点是普通对象，赋值不会清空 children。
     */
    function clearContainer (container) {
      if (options.ui && typeof options.ui.clear === "function") return options.ui.clear(container)
      if (!container || !container.children) return
      if (typeof container.removeChild === "function") {
        while (container.children.length) container.removeChild(container.children[0])
      } else {
        container.children.length = 0
      }
    }

    function notify (vm) { if (options.onChanged) options.onChanged(vm) }
    function commit (vm) { refresh(); notify(vm) }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      const f = vm.filter

      const head = UI.pageHead({
        eyebrow: "单元库",
        title: "单元库",
        sub: "共 " + String(vm.total || 0) + " 个单元" +
          (vm.hasFilter ? "（当前有筛选：轨道 " + (f.track || "全部") + "，关键词 " + (f.q || "无") + "）" : ""),
      })

      const trackButtons = Core.TRACK_FILTERS.map(function (t) {
        const active = String(f.track || "") === t.key
        return el("button", {
          class: "btn" + (active ? " active" : ""),
          id: "library-track-" + (t.key || "all"),
          text: t.label,
          onclick: function () {
            gotoHash("#/library" + (t.key ? "?track=" + encodeURIComponent(t.key) : ""), options)
          },
        })
      })
      const search = el("input", { id: "library-q", type: "text", placeholder: "搜标题、编号、知识点" })
      search.value = String(f.q || "")
      const heroKids = [
        el("div", { class: "row" }, trackButtons),
        el("div", { class: "row" }, [
          search,
          el("button", {
            class: "btn",
            id: "library-search",
            text: "搜索",
            onclick: function () {
              const q = String(search.value || "").trim()
              core.setFilter({ track: f.track, q: q })
              core.load().then(commit)
            },
          }),
        ]),
        UI.statGrid([
          { label: "当前条数", value: String(vm.count || 0), tone: "accent" },
          { label: "算法", value: String((vm.trackCounts && vm.trackCounts.algorithm) || 0) },
          { label: "数据库", value: String((vm.trackCounts && vm.trackCounts.database) || 0) },
          { label: "AI", value: String((vm.trackCounts && vm.trackCounts.ai) || 0) },
        ]),
      ]

      const listKids = []
      if (vm.isEmpty) {
        listKids.push(UI.empty("没有可显示的单元", String(vm.emptyHint || "")))
      } else {
        vm.rows.forEach(function (row) {
          listKids.push(el("div", { class: "unit-row" }, [
            el("div", { class: "unit-row-main" }, [
              el("span", { class: "unit-row-title", text: row.title }),
              el("span", { class: "muted", text: row.id }),
              row.difficulty ? el("span", { class: "faint", text: "难度 " + row.difficulty }) : null,
            ]),
            el("div", { class: "unit-row-tags" }, [
              UI.pill(row.trackLabel, ""),
              UI.pill(row.kindLabel, ""),
              UI.pill(row.statusLabel, row.statusTone),
            ]),
            el("button", {
              class: "btn",
              text: "打开",
              onclick: function () { gotoHash(row.href, options) },
            }),
          ]))
        })
      }

      const quiet = UI.panel({
        title: "说明",
        className: "quiet",
        children: [el("p", {
          class: "muted",
          text: "筛选由服务端做（GET /api/units?track=&q=）。点「打开」会跳到单元页，左栏读、右栏做。",
        })],
      })

      container.appendChild(head)
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }),
          el("p", { class: "error", text: vm.error }),
        ]))
      }
      container.appendChild(UI.hero({
        title: "找单元",
        sub: "按轨道筛，或者直接搜标题、编号、知识点。",
        children: heroKids,
      }))
      container.appendChild(UI.panel({ title: "单元列表", children: listKids }))
      container.appendChild(quiet)
    }

    refresh()
    return {
      refresh: refresh,
      unmount: function () { destroyed = true; clearContainer(container) },
      core: core,
      load: function () { return core.load().then(commit) },
    }
  }

  return { mount: mount }
})
