"use strict"
/**
 * study/rounds/browser.js —— 轮次页浏览器渲染层（ui/api 注入；页面已退役，功能类保留可测）
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.rounds = bucket.rounds || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.rounds
    if (!slot || !slot.Core) throw new Error("study/rounds 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/rounds 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/rounds 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const core = resolveCore(options).create({ api: options.api })
    if (options.patchApi) core.state.patchApi = options.patchApi
    core.state.currentRoundId = String(options.currentRoundId || "")
    core.state.focusItemId = String(options.focusItemId || "")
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

    function roundPanel (round, vm, isCurrent) {
      const out = el("div", { class: "result" })
      const rows = (round.items || []).map(function (item) {
        const box = el("input", { type: "checkbox", class: "item-check" })
        box.checked = item.status === "done"
        box.addEventListener("change", function () {
          out.textContent = "写回中…"
          core.setItem(round.id, item.id, box.checked === true).then(function (nextVm) {
            out.textContent = ""
            out.appendChild(el("p", { class: "ok-text", text: "已写回 learning 仓（没有自动提交）。" }))
            const write = nextVm.writes[item.id] || {}
            out.appendChild(el("pre", { class: "diff", text: write.diff || "（没有变化）" }))
          })
        })
        return el("tr", { class: item.id === vm.focusItemId ? "focus-row" : "" }, [
          el("td", {}, [box]),
          el("td", { text: item.id }),
          el("td", { text: item.title }),
          el("td", {}, [UI.pill(item.status === "done" ? "已完成" : "待完成", item.status === "done" ? "ok" : "")]),
          el("td", { text: item.doneDate || "" }),
        ])
      })
      const total = (round.items || []).length
      const done = (round.items || []).filter(function (i) { return i.status === "done" }).length
      const percent = total === 0 ? 0 : Math.round(done / total * 100)
      const body = [
        UI.statGrid([
          { label: "轮次号", value: round.id },
          { label: "状态", value: round.status === "done" ? "已完成" : "进行中", tone: round.status === "done" ? "ok" : "accent" },
          { label: "已完成条目", value: done + "/" + total, hint: percent + "%" },
        ]),
        el("div", { class: "bar" }, [el("div", { class: "fill", style: "width:" + percent + "%" })]),
        UI.kv([["目标", round.goal || "（没写目标）"]]),
        total === 0 ? el("p", { class: "muted", text: "这个轮次没解析出清单条目。" })
          : el("table", {}, [
            el("thead", {}, [el("tr", {}, [
              el("th", { text: "" }), el("th", { text: "ID" }), el("th", { text: "名称" }),
              el("th", { text: "状态" }), el("th", { text: "完成时间" }),
            ])]),
            el("tbody", {}, rows),
          ]),
        out,
      ]
      const title = round.title || round.id
      return isCurrent ? UI.hero({ title: title, children: body }) : UI.panel({ title: title, children: body })
    }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      container.appendChild(UI.pageHead({
        eyebrow: "轮次", title: "轮次清单",
        sub: "勾选会把结果写回 learning 仓对应的那一行——不自动提交，提交与否由你决定。",
      }))
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }), el("p", { class: "error", text: vm.error }),
        ]))
        return
      }
      if (vm.warnings.length > 0) {
        container.appendChild(el("section", { class: "panel warn-panel" }, [
          el("h2", { text: "解析告警（" + vm.warnings.length + "）" }),
          el("ul", {}, vm.warnings.map(function (w) { return el("li", { text: w }) })),
        ]))
      }
      if (vm.rounds.length === 0) {
        container.appendChild(UI.empty("没有解析到轮次", "learning/progress/ 下没有轮次文件，或文件里没有清单表格。"))
        return
      }
      const heroId = vm.rounds.some(function (r) { return r.id === vm.currentRoundId })
        ? vm.currentRoundId : vm.rounds[0].id
      vm.rounds.forEach(function (round) {
        container.appendChild(roundPanel(round, vm, round.id === heroId))
      })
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
