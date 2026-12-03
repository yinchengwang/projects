"use strict"
/**
 * trip/trips/browser.js —— 足迹列表浏览器渲染层
 *
 * 渲染代码迁自 client/trip/pages/index.js，class 逐字保留（trip-page / trip-row /
 * trip-row-date / trip-row-title / trip-row-loc / trip-btn）。列表只渲染元数据，
 * 照片不进本层（由详情页用 shared/photos.js 处理）。
 * store 由 opts 注入（页面挂载时传真实 shared/trip/store.js）。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store: object, onChanged?: Function}} opts
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const groups = vm.groups.map(function (g) {
      const rows = g.items.map(function (t) {
        const del = ui.el("button", {
          class: "trip-row-del", "data-id": t.id, text: "删除"
        })
        del.addEventListener("click", function () { core.remove(t.id); refresh(); notify() })
        return ui.el("div", { class: "trip-row" }, [
          ui.el("span", { class: "trip-row-date", text: t.dateShort }),
          ui.el("span", { class: "trip-row-title", text: t.title }),
          ui.el("span", { class: "trip-row-loc", text: t.location }),
          del
        ])
      })
      return ui.panel({ title: g.label, children: rows })
    })

    container.appendChild(ui.el("div", { class: "trip-page" }, [
      ui.pageHead({ eyebrow: "足迹", title: "共 " + vm.total + " 条记录", sub: "记录走过的地方" }),
      ui.el("div", { class: "trip-actions" }, [
        ui.el("a", { class: "trip-btn primary", href: "/trip/pages/new-trip", text: "新增记录" })
      ]),
      vm.total === 0
        ? ui.panel({ children: [ui.empty("还没有足迹", "点上面的按钮记下第一条")] })
        : ui.el("div", {}, groups)
    ]))
    if (options.onChanged) options.onChanged(vm)
  }

  function notify () { if (options.onChanged) options.onChanged(core.view()) }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
