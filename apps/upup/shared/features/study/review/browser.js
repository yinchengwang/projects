"use strict"
/**
 * study/review/browser.js —— 复习页浏览器渲染层（ui/api 注入；页面已退役，功能类保留可测）
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.review = bucket.review || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.review
    if (!slot || !slot.Core) throw new Error("study/review 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/review 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/review 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const core = resolveCore(options).create({ api: options.api })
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
      container.appendChild(UI.pageHead({
        eyebrow: "复习", title: "间隔复习",
        sub: "按 SM-2 排期：答得越顺，间隔拉得越长。给四个直觉档，间隔算法自己算。",
      }))
      container.appendChild(el("section", { class: "panel" }, [
        el("h2", { text: "到期复习" }),
        UI.statGrid([
          { label: "到期卡片", value: vm.reviewQueueLength + " 张", tone: vm.reviewQueueLength > 0 ? "accent" : "" },
        ]),
      ]))
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
        return
      }
      const action = vm.action
      if (vm.reviewable) {
        const out = el("div", { class: "result" })
        const buttons = vm.buttons.map(function (item) {
          return el("button", {
            text: item.label,
            onclick: function () {
              out.textContent = "记录中…"
              core.grade(item.quality).then(function (nextVm) {
                if (nextVm.grade && nextVm.grade.nextReviewAt) {
                  out.textContent = ""
                  out.appendChild(el("p", {
                    class: "ok-text",
                    text: "记下了（" + item.label + "）。下次复习：" + String(nextVm.grade.nextReviewAt).slice(0, 10) +
                      "，间隔 " + nextVm.grade.intervalDays + " 天。",
                  }))
                } else commit(nextVm)
              })
            },
          })
        })
        container.appendChild(el("section", { class: "panel hero" }, [
          el("h2", { text: "该复习这道" }),
          el("div", { class: "kv" }, [el("span", { text: action.title || "" })]),
          el("p", { class: "reason", text: action.reason || "" }),
          el("div", { class: "row" }, buttons), out,
        ]))
      } else {
        container.appendChild(UI.empty("暂时没有要复习的卡片", "没有到期的卡片，或者今天的复习配额已经用完。"))
      }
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
