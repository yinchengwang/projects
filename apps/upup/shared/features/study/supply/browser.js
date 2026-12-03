"use strict"
/**
 * study/supply/browser.js —— 供给页浏览器渲染层（ui/api 注入）
 * 浏览器从 UMD 全局取 Core；Node 下 module.exports。
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.supply = bucket.supply || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.supply
    if (!slot || !slot.Core) throw new Error("study/supply 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/supply 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/supply 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const Core = resolveCore(options)
    const core = Core.create({ api: options.api })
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

    function nextPanel (vm) {
      const children = [el("h2", { text: "下一步" })]
      const g = vm.gapCounts
      children.push(el("p", {
        class: "reason",
        text: "还差 " + vm.gaps.length + " 处：缺断言脚本 " + (g.asserts || 0) + " 个、缺讲解正文 " +
          (g.statement || 0) + " 个、缺测试用例 " + (g.cases || 0) + " 个、缺参考解法 " + (g.solution || 0) + " 个。",
      }))
      if (vm.reviewable.length > 0) {
        children.push(el("div", { class: "row" }, [
          el("button", {
            class: "primary", text: "抽检第一个",
            onclick: function () { core.review(vm.reviewable[0].id, true).then(commit) },
          }),
          el("button", {
            text: "打回第一个",
            onclick: function () { core.review(vm.reviewable[0].id, false).then(commit) },
          }),
        ]))
      }
      return UI.hero({ title: "下一步", children: children.slice(1) })
    }

    function trackPanel (vm) {
      const t = vm.totals
      const children = [UI.statGrid([
        { label: "待补内容", value: t.todo + " 个" },
        { label: "待校验", value: t.draft + " 个" },
        { label: "已验证", value: t.verified + " 个" },
        { label: "已打回", value: t.rejected + " 个" },
      ])]
      vm.tracks.forEach(function (item) {
        const code = String(item.track || "")
        children.push(el("div", { class: "kv" }, [
          el("span", { text: (Core.TRACK_LABELS[code] || code) + "：共 " + item.total + " 个" }),
          UI.pill("待校验 " + item.draft + " 个"),
          UI.pill("已验证 " + item.verified + " 个"),
          UI.pill("已打回 " + item.rejected + " 个"),
        ]))
      })
      return UI.panel({ title: "各轨进度", children: children })
    }

    function gapPanel (vm) {
      const children = []
      if (vm.gaps.length === 0) children.push(el("p", { class: "muted", text: "没有缺口。" }))
      vm.gaps.forEach(function (gap) {
        const kinds = (gap.missing || []).map(function (kind) { return Core.GAP_LABELS[kind] || kind })
        children.push(el("div", { class: "kv" }, [
          el("span", { text: String(gap.id || "") + "　" + String(gap.title || "") }),
          el("span", { text: "缺：" + kinds.join("、") }),
        ]))
      })
      return UI.panel({ title: "缺口清单", children: children })
    }

    function reviewPanel (vm) {
      const children = []
      if (vm.reviewable.length === 0) {
        children.push(el("p", { class: "muted", text: "没有待抽检的单元（都被人看过了，或者还没通过校验）。" }))
      }
      vm.reviewable.forEach(function (item) {
        children.push(el("div", { class: "kv" }, [
          el("span", { text: String(item.id || "") + "　" + String(item.title || "") }),
          el("div", { class: "row" }, [
            UI.pill("已验证"),
            el("button", {
              class: "primary", text: "通过",
              onclick: function () { core.review(item.id, true).then(commit) },
            }),
            el("button", {
              text: "打回",
              onclick: function () { core.review(item.id, false).then(commit) },
            }),
          ]),
        ]))
      })
      return UI.panel({ title: "待抽检", children: children })
    }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      container.appendChild(UI.pageHead({
        eyebrow: "供给", title: "供给状态",
        sub: "缺口是「还没补齐的东西」，只能跑命令行补；抽检是「人看过之后给个结论」，只对已通过的单元开放。",
      }))
      if (vm.error && !vm.tracks.length) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
        return
      }
      container.appendChild(nextPanel(vm))
      container.appendChild(trackPanel(vm))
      container.appendChild(gapPanel(vm))
      container.appendChild(reviewPanel(vm))
      container.appendChild(el("p", { class: "muted", text: vm.notice || "" }))
      container.appendChild(UI.panel({
        title: "运行状态与提醒", className: "quiet",
        children: vm.warnings.length === 0
          ? [el("p", { class: "muted", text: "没有提醒。" })]
          : vm.warnings.map(function (text) { return el("p", { class: "muted", text: text }) }),
      }))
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
