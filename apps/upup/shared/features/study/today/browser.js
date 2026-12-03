"use strict"
/**
 * study/today/browser.js —— 今日页浏览器渲染层（ui/api 注入）
 * 浏览器从 UMD 全局取 Core；Node 下 module.exports。
 */
;(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory()
  else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.today = bucket.today || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.today
    if (!slot || !slot.Core) throw new Error("study/today 缺少 Core：core.js 要先加载")
    return slot.Core
  }

  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/today 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/today 渲染层需要注入 ui")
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

    function nextPanel (vm) {
      const action = vm.action
      if (!action) {
        return el("section", { class: "panel hero" }, [
          el("h2", { text: "下一步" }),
          el("p", { class: "muted", text: "现在没有该做的事：没有到期的复习卡片，也没有没做的轮次条目。" }),
        ])
      }
      const buttons = []
      if (action.problemId) {
        buttons.push(el("button", {
          class: "primary",
          text: action.kind === "review" ? "去复习这道" : "去作答",
          onclick: function () { if (options.go) options.go(action.kind === "review" ? "review" : "answer") },
        }))
      } else if (action.roundId) {
        buttons.push(el("button", {
          class: "primary",
          text: "去轮次页勾掉它",
          onclick: function () { if (options.go) options.go("rounds") },
        }))
      }
      return el("section", { class: "panel hero" }, [
        el("h2", { text: "下一步" }),
        el("div", { class: "kv" }, [
          el("div", {}, [document.createTextNode("类型："), el("span", { text: vm.actionLabel })]),
          el("div", {}, [el("span", { text: action.title || "" })]),
          el("div", {}, [el("span", { text: "这一步大约 " + action.estimatedMinutes + " 分钟" })]),
          el("div", {}, [el("span", { text: vm.reviewQueueLength + " 张" })]),
        ]),
        el("p", { class: "reason", text: action.reason || "" }),
        el("div", { class: "row" }, buttons),
      ])
    }

    function progressPanel (vm) {
      const q = vm.quota || {}
      const stats = [
        { label: "今天做题", value: vm.solved + " 道" },
        { label: "今天复习", value: vm.reviewed + " 张" },
        { label: "复习用时", value: vm.reviewMinutes + " 分钟" },
        {
          label: "复习配额",
          value: (q.questions || 0) + "/" + (q.limitQuestions || 0) + " 题",
          hint: (q.minutes || 0) + "/" + (q.limitMinutes || 0) + " 分钟",
          tone: q.exhausted ? "warn" : "",
        },
      ]
      const children = [
        el("h2", { text: "今日进度" }),
        UI.statGrid(stats),
        el("div", { class: "bar" }, [el("div", { class: "fill", style: "width:" + vm.quotaPercent + "%" })]),
      ]
      if (q.exhausted) {
        children.push(el("p", { class: "warn-text", text: "今天的复习配额用完了，接下来推新题。" }))
      }
      return el("section", { class: "panel" }, children)
    }

    function healthPanel (vm) {
      const h = vm.health || {}
      const learning = vm.learning || {}
      const bank = vm.bank || {}
      return el("section", { class: "panel quiet" }, [
        el("h2", { text: "运行状态" }),
        el("div", { class: "kv" }, [
          el("div", {}, [el("span", { text: String(h.node || "?") })]),
          el("div", {}, [el("span", { text: String(bank.problemCount || 0) })]),
          el("div", {}, [el("span", { text: String(h.attempts || 0) })]),
          el("div", {}, [el("span", { text: learning.root || "（未连接）" })]),
        ]),
        el("p", { class: "muted", text: learning.reason || "" }),
        UI.pill(vm.learningOk ? "已连接 learning 仓" : "纯本地模式", vm.learningOk ? "ok" : "warn"),
      ])
    }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      container.appendChild(UI.pageHead({
        eyebrow: "今日",
        title: "今天该做什么",
        sub: "下一步由到期复习、轮次清单和掌握度共同决定——做完记得在轮次页勾掉。",
      }))
      if (vm.error) {
        container.appendChild(el("section", { class: "panel" }, [
          el("h2", { text: "加载失败" }),
          el("p", { class: "error", text: vm.error }),
        ]))
        return
      }
      container.appendChild(nextPanel(vm))
      container.appendChild(progressPanel(vm))
      container.appendChild(healthPanel(vm))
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
