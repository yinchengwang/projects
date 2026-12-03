"use strict"
/**
 * trip/trip-detail/browser.js —— 足迹详情浏览器渲染层
 *
 * 渲染代码迁自 client/trip/pages/detail.js，class 逐字沿用（trip-page /
 * trip-photo-img / trip-photos / trip-actions / trip-btn / trip-btn danger）。
 * 记录与照片 URL 由 core 从注入的 store 取；objectURL 的 revoke 由页面接入时负责。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store: object, recordId?: string, onDeleted?: Function}} opts
 * @returns {{refresh: Function, load: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  const recordId = options.recordId || ""
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const t = vm.trip
    if (!t) {
      container.appendChild(ui.el("div", { class: "trip-page" }, [
        ui.pageHead({ title: "详情" }),
        // 读失败与「记录不存在」是两件事：有 error 先报错，别让用户以为记录丢了
        ui.panel({ children: [vm.error ? ui.empty("读取失败", vm.error) : ui.empty("记录不存在或已删除", "返回列表看看别的")] }),
        ui.el("div", { class: "trip-actions" }, [
          ui.el("a", { class: "trip-btn", href: "/trip/pages/index", text: "返回列表" })
        ])
      ]))
      return
    }

    const photoNodes = vm.photos.map(function (p) {
      const img = ui.el("img", { class: "trip-photo-img", src: p.url })
      img.addEventListener("click", function () {
        const urls = vm.photos.map(function (x) { return x.url }).filter(Boolean)
        platform.previewImage({ current: p.url, urls: urls })
      })
      return img
    })
    const del = ui.el("button", { class: "trip-btn danger", text: "删除" })
    del.addEventListener("click", function () {
      platform.showModal({
        title: "删除记录",
        content: "确定要删除这条足迹吗？照片也会一并删除。",
        confirmText: "删除", confirmColor: "#d33"
      }).then(function (r) {
        if (!r || !r.confirm) return null
        return options.store.remove(t.id).then(function () {
          platform.showToast({ title: "已删除", icon: "success" })
          if (options.onDeleted) options.onDeleted(t.id)
          else refresh()
          return true
        })
      })
    })

    const parts = [
      ui.pageHead({ eyebrow: t.dateText, title: t.title, sub: t.location }),
      ui.panel({
        title: "记录",
        children: [
          ui.kv([
            ["日期", t.dateText], ["地点", t.location || "未填"],
            ["天气", t.weather || "未填"], ["同行", t.companions || "未填"],
            ["标签", t.tagsText || "无"]
          ]),
          t.notes ? ui.block({ title: "备注", children: [ui.el("p", { text: t.notes })] }) : null
        ].filter(Boolean)
      })
    ]
    if (photoNodes.length) {
      parts.push(ui.panel({
        title: "照片 · " + photoNodes.length + " 张",
        children: [ui.el("div", { class: "trip-photos" }, photoNodes)]
      }))
    }
    parts.push(ui.el("div", { class: "trip-actions" }, [
      ui.el("a", { class: "trip-btn", href: "/trip/pages/index", text: "返回" }), del
    ]))
    container.appendChild(ui.el("div", { class: "trip-page" }, parts))
  }

  function load (id) {
    // core.load 自己把失败写进 state.error；这里再接一层兜住加载器本身抛错的情况
    return core.load(id || recordId)
      .then(function () { refresh(); return core.view() })
      .catch(function (err) {
        if (!destroyed) refresh()
        return Object.assign(core.view(), { error: String((err && err.message) || err) })
      })
  }

  refresh()
  if (recordId) load(recordId)
  return { refresh: refresh, load: load, unmount: function () { destroyed = true; clearChildren(container) }, core: core }
}

module.exports = { mount: mount }
