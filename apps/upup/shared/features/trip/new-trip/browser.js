"use strict"
/**
 * trip/new-trip/browser.js —— 新建足迹浏览器渲染层
 *
 * 表单渲染与照片选择迁自 client/trip/pages/new-trip.js，class 逐字沿用
 * （trip-page / trip-field / trip-field-label / trip-input / trip-textarea /
 * trip-photo / trip-photo-img / trip-photo-del / trip-photos / trip-actions /
 * trip-btn）。照片选择用注入的 chooseMedia（默认 platform.chooseMedia），
 * 选出的 file 只作为 blob 交给 core.add，core 不碰字节。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const platform = require("../../../platform.js")
const format = require("../../../trip/format.js")

const MAX_PHOTOS = 9
const MAX_PHOTO_BYTES = 5 * 1024 * 1024

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/**
 * @param {HTMLElement} container
 * @param {{store: object, chooseMedia?: Function, onSaved?: Function}} opts
 * @returns {{refresh: Function, unmount: Function, core: object, form: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore({ store: options.store })
  const chooseMedia = options.chooseMedia || platform.chooseMedia
  const form = {
    title: "", date: format.todayISO(), weather: "", location: "",
    companions: "", tagsText: "", notes: ""
  }
  let files = []
  let saving = false
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const field = function (label, name, placeholder) {
      const input = ui.el("input", {
        class: "trip-input", "data-field": name,
        placeholder: placeholder || "", value: form[name] || ""
      })
      input.addEventListener("input", function (event) { form[name] = event.target.value })
      return ui.el("label", { class: "trip-field" }, [
        ui.el("span", { class: "trip-field-label", text: label }), input
      ])
    }
    const notes = ui.el("textarea", {
      class: "trip-textarea", "data-field": "notes",
      placeholder: "随便写点什么", text: form.notes || ""
    })
    notes.addEventListener("input", function (event) { form.notes = event.target.value })

    const photoNodes = files.map(function (f, i) {
      const del = ui.el("button", { class: "trip-photo-del", "data-index": String(i), text: "×" })
      del.addEventListener("click", function () { files.splice(i, 1); refresh() })
      return ui.el("div", { class: "trip-photo" }, [
        ui.el("img", { class: "trip-photo-img", src: f.path }), del
      ])
    })
    const pick = ui.el("button", { class: "trip-btn", text: "添加照片" })
    pick.addEventListener("click", function () {
      const room = MAX_PHOTOS - files.length
      if (room <= 0) {
        platform.showToast({ title: "最多 " + MAX_PHOTOS + " 张", icon: "none" })
        return Promise.resolve()
      }
      return Promise.resolve(chooseMedia({ count: room, mediaType: ["image"] })).then(function (list) {
        const accepted = []
        let oversize = 0
        ;(list || []).forEach(function (f) {
          if (accepted.length >= room) return
          if (Number(f.size) > MAX_PHOTO_BYTES) { oversize++; return }
          accepted.push({ path: f.path, size: f.size, file: f.file })
        })
        if (oversize) platform.showToast({ title: "有 " + oversize + " 张超过 5MB，已跳过", icon: "none" })
        if (accepted.length) { files = files.concat(accepted); refresh() }
      })
    })

    const save = ui.el("button", {
      class: "trip-btn primary", text: saving ? "保存中…" : "保存"
    })
    save.addEventListener("click", function () {
      if (saving) return Promise.resolve()
      const title = String(form.title || "").trim()
      const date = String(form.date || "").trim()
      if (!title) { platform.showToast({ title: "请填写标题", icon: "none" }); return Promise.resolve() }
      if (!date) { platform.showToast({ title: "请填写日期", icon: "none" }); return Promise.resolve() }
      saving = true
      refresh()
      return core.add({
        title: title, date: date, weather: form.weather, location: form.location,
        companions: form.companions, tagsText: form.tagsText, notes: form.notes,
        photos: files.map(function (f, i) { return { photoId: "p" + i + "-" + Date.now(), blob: f.file } })
      }).then(function (rec) {
        if (!rec) { saving = false; refresh(); return null }
        platform.showToast({ title: "已保存", icon: "success" })
        if (options.onSaved) options.onSaved(rec)
        return rec
      }).catch(function (err) {
        saving = false
        refresh()
        platform.showToast({
          title: "保存失败：" + (err && err.message ? err.message : "未知错误"), icon: "none"
        })
        return null
      })
    })

    container.appendChild(ui.el("div", { class: "trip-page" }, [
      ui.pageHead({ title: "新增记录", sub: "标题与日期必填，照片可选" }),
      ui.panel({
        title: "基本信息",
        children: [ui.el("div", { class: "trip-form" }, [
          field("标题", "title", "去了哪儿"),
          field("日期", "date", "2026-11-20"),
          field("地点", "location", "杭州 · 西湖"),
          field("天气", "weather", "晴"),
          field("同行", "companions", "谁一起"),
          field("标签", "tagsText", "逗号分隔，如：出差,亲子"),
          ui.el("label", { class: "trip-field" }, [
            ui.el("span", { class: "trip-field-label", text: "备注" }), notes
          ])
        ])]
      }),
      ui.panel({
        title: "照片（最多 " + MAX_PHOTOS + " 张，每张不超过 5MB）",
        children: [ui.el("div", { class: "trip-photos" }, photoNodes), pick]
      }),
      ui.el("div", { class: "trip-actions" }, [
        ui.el("a", { class: "trip-btn", href: "/trip/pages/index", text: "取消" }), save
      ])
    ]))
  }

  refresh()
  return {
    refresh: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core,
    form: form
  }
}

module.exports = { mount: mount }
