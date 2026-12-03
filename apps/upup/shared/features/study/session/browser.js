"use strict"
/**
 * study/session/browser.js —— 会话页浏览器渲染层
 *
 * 渲染代码迁自 client/study/pages/session.js，class 名与 UI 构件调用逐字保留，
 * 因此 study 的旧 DOM 断言仍然存在。ui 由 opts 注入（study 用自己的 client/study/ui.js，
 * browser.js 绝不能 require client/ 或 shared/ui.js）。
 *
 * 浏览器里从 UMD 全局取 Core（core.js script 先加载）；Node 下仍能 module.exports，
 * 测试用 harness.loadBrowser + 显式注入 Core 亦可直接 mount。
 */

;(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory()
  } else {
    const bucket = (root.StudyHubFeatures = root.StudyHubFeatures || {})
    const slot = (bucket.session = bucket.session || {})
    slot.Browser = factory()
    slot.mount = slot.Browser.mount
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict"

  function resolveCore (opts) {
    if (opts && opts.Core) return opts.Core
    if (typeof module === "object" && module.exports) return require("./core.js")
    const root = typeof globalThis !== "undefined" ? globalThis : this
    const slot = root.StudyHubFeatures && root.StudyHubFeatures.session
    if (!slot || !slot.Core) {
      throw new Error("study/session 缺少 Core：请确认 features/study/session/core.js 先加载")
    }
    return slot.Core
  }

  /**
   * 把会话功能挂到容器上。
   * @param {HTMLElement} container
   * @param {{api: object, ui: object, onChanged?: Function, Core?: object,
   *          extraWarnings?: string[]}} opts
   * @returns {{refresh: Function, unmount: Function, core: object}}
   */
  function mount (container, opts) {
    const options = opts || {}
    if (!options.api) throw new Error("study/session 渲染层需要注入 api")
    if (!options.ui) throw new Error("study/session 渲染层需要注入 ui")
    const el = options.ui.el
    const UI = options.ui
    const core = resolveCore(options).create({ api: options.api })
    if (Array.isArray(options.extraWarnings)) core.state.extraWarnings = options.extraWarnings.slice()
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
    function errorPanel (title, err) {
      return el("section", { class: "panel" }, [
        el("h2", { text: title }),
        el("p", { class: "error", text: String((err && err.message) || err) }),
      ])
    }

    /** 一行队列 */
    function queueRowNode (row, vm) {
      const children = [
        el("span", { class: "queue-mark", text: row.mark }),
        el("span", { class: "queue-title", text: row.title }),
        el("span", { class: "queue-meta", text: vm.tracksMeta[row.track] || row.track || "" }),
        UI.pill(row.label, row.tone),
      ]
      if (row.state === "current") {
        children.push(el("button", {
          class: "queue-action",
          text: "完成这个",
          onclick: function () { core.submit(row.unit_id).then(commit) },
        }))
      }
      return el("div", { class: "queue-item " + row.cls }, children)
    }

    /** 主卡：当前会话的队列 */
    function queueHero (vm) {
      const s = vm.summary
      const children = [
        UI.statGrid([
          { label: "本次共", value: s.total + " 个", tone: "accent" },
          { label: "已完成", value: s.done + " 个", tone: "ok" },
          { label: "正在学", value: s.current + " 个", tone: s.current > 0 ? "warn" : "" },
          { label: "还剩", value: s.left + " 个" },
        ]),
        el("div", { class: "queue" }, vm.queue.map(function (row) {
          return queueRowNode(row, vm)
        })),
      ]
      children.push(el("div", { class: "row" }, [
        el("button", {
          text: "暂停会话",
          onclick: function () { core.pause().then(commit) },
        }),
      ]))
      return UI.hero({
        title: "本次会话的队列",
        sub: "按跨轨权重排好的一条队列——已完成打勾、正在学标黄、没开始置灰。",
        children: children,
      })
    }

    /** 普通卡：会话本身的信息 */
    function sessionPanel (vm) {
      const session = vm.session
      return UI.panel({
        title: "会话信息",
        children: [UI.kv([
          ["会话编号", String(session.id || "")],
          ["开始时间", String(session.started_at || "")],
          ["计划单元", String(session.planned_count || 0) + " 个"],
          ["已完成", String(session.done_count || 0) + " 个"],
          ["涉及轨道", vm.totalTracks.length > 0 ? vm.totalTracks.join("、") : "—"],
        ])],
      })
    }

    /** 静默卡：三轨概况 */
    function trackPanel (tracks) {
      const items = tracks.map(function (track) {
        return {
          label: track.label,
          value: track.planned + " 个",
          hint: track.enabled ? "可学 " + track.unit_count + " 个" : "已关闭",
          tone: track.enabled ? "" : "warn",
        }
      })
      return UI.panel({
        title: "三轨概况",
        className: "quiet",
        children: [
          UI.statGrid(items),
          el("p", {
            class: "faint",
            text: "这里摆的是「这次排了什么、各轨还能学多少」；掌握度要到诊断页看。",
          }),
        ],
      })
    }

    /** 还没有会话 / 排不出单元 / 学完了：给开始按钮 */
    function emptyHero (vm, title, sub) {
      return UI.hero({
        title: title,
        sub: sub,
        children: [
          UI.statGrid([
            { label: "默认每次", value: vm.defaultCount + " 个单元", tone: "accent" },
            { label: "可学单元", value: vm.totalUnits + " 个" },
            { label: "已排队列", value: "0 个" },
          ]),
          el("div", { class: "row" }, [
            el("button", {
              class: "primary",
              text: "开始一次学习",
              onclick: function () { core.start(vm.defaultCount).then(commit) },
            }),
          ]),
        ],
      })
    }

    function refresh () {
      if (destroyed) return
      clearContainer(container)
      const vm = core.view()
      // 轨代码 → 中文：core 的 tracks 里已有 label，按 code 建索引给队列行用
      vm.tracksMeta = {}
      vm.tracks.forEach(function (t) { vm.tracksMeta[t.code] = t.label })
      container.appendChild(UI.pageHead({
        eyebrow: "学习中枢",
        title: "本次学习",
        sub: "会话按单元数计，不按天——点开就开始学，中断了也不会丢。",
      }))
      if (vm.error) {
        container.appendChild(errorPanel("加载失败", vm.error))
        return
      }
      const notice = core.noticeText(core.state.payload, vm.summary)
      if (notice !== "") {
        container.appendChild(el("div", { class: "notice" }, [
          el("p", { class: "notice-title", text: "接着上次" }),
          el("p", { class: "notice-text", text: notice }),
        ]))
      }
      if (vm.warnings.length > 0) {
        container.appendChild(el("div", { class: "notice" }, [
          el("p", { class: "notice-title", text: "要注意" }),
        ].concat(vm.warnings.map(function (line) {
          return el("p", { class: "notice-text", text: line })
        }))))
      }
      if (vm.status === "idle") {
        container.appendChild(emptyHero(vm, "还没有会话",
          "点「开始一次学习」就会按跨轨权重排一条队列——算法、数据库、AI 混着排，中断了也不会丢。"))
      } else if (vm.status === "empty-pool") {
        container.appendChild(emptyHero(vm, "这次排不出单元",
          "候选池里没有可学的单元了。去「供给」补内容，或在设置里打开被关掉的轨，再点一次。"))
      } else if (vm.status === "done") {
        container.appendChild(emptyHero(vm, "这次学完了", "这次的单元都做完了。点「开始一次学习」排下一次。"))
      } else {
        container.appendChild(queueHero(vm))
        container.appendChild(sessionPanel(vm))
      }
      container.appendChild(trackPanel(vm.tracks))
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
