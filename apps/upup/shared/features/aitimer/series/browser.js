"use strict"
/**
 * aitimer/series/browser.js —— 每日一特性系列列表浏览器渲染层
 *
 * 渲染代码迁自 client/aitimer/pages/series.js，class 逐字沿用（aitimer-page /
 * aitimer-item / aitimer-item-date / aitimer-item-main / aitimer-item-title /
 * aitimer-item-meta / aitimer-item-desc / aitimer-nav / aitimer-nav-link）。
 * 标签与状态用 ui.pill，难度中文化同原页面。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

function difficultyLabel (v) {
  const map = { easy: "简单", medium: "中等", hard: "困难" }
  return map[String(v).toLowerCase()] || String(v)
}

function statusTone (v) {
  const s = String(v).toLowerCase()
  if (s === "done" || s === "已完成") return "ok"
  if (s === "todo" || s === "doing" || s === "进行中") return "warn"
  return ""
}

function buildMeta (d) {
  const out = []
  const meta = d.meta || {}
  if (d.isIndex) out.push(ui.pill("系列首页", "accent"))
  if (meta.difficulty) out.push(ui.pill(difficultyLabel(meta.difficulty)))
  if (meta.status) out.push(ui.pill(meta.status, statusTone(meta.status)))
  ;(meta.tags || []).forEach(function (t) {
    out.push(ui.el("span", { class: "aitimer-item-desc", text: "#" + t }))
  })
  return out
}

/**
 * @param {HTMLElement} container
 * @param {{seriesId?: string, index?: object, api?: object, onChanged?: Function}} opts
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore(options)
  let destroyed = false

  /** 同步渲染当前视图（mount 时先画一帧，异步数据随后由 refresh 补上） */
  function render () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const back = ui.el("div", { class: "aitimer-nav" }, [
      ui.el("a", { class: "aitimer-nav-link", href: "/aitimer/pages/index", text: "← 返回产物概览" })
    ])
    if (vm.loading) {
      container.appendChild(ui.el("div", { class: "aitimer-page" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "加载中…" }),
        ui.panel({ children: [ui.empty("加载中…", "正在读取领域系列")] })
      ]))
      return
    }
    if (vm.error) {
      container.appendChild(ui.el("div", { class: "aitimer-page" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "系列加载失败" }),
        ui.panel({ children: [ui.empty("系列加载失败", vm.error)] }), back
      ]))
      return
    }
    if (!vm.series) {
      container.appendChild(ui.el("div", { class: "aitimer-page" }, [
        ui.pageHead({ eyebrow: "每日一特性", title: "系列不存在" }),
        ui.panel({ children: [ui.empty("找不到该领域系列", "返回概览页重新选择")] }), back
      ]))
      return
    }
    const rows = vm.docs.map(function (d) {
      return ui.el("a", {
        class: "aitimer-item", href: "/aitimer/pages/doc?id=" + encodeURIComponent(d.id)
      }, [
        ui.el("span", { class: "aitimer-item-date", text: d.date || "" }),
        ui.el("span", { class: "aitimer-item-main" }, [
          ui.el("span", { class: "aitimer-item-title", text: d.title || d.id }),
          ui.el("span", { class: "aitimer-item-meta" }, buildMeta(d))
        ])
      ])
    })
    container.appendChild(ui.el("div", { class: "aitimer-page" }, [
      ui.pageHead({
        eyebrow: "每日一特性", title: vm.series.name, sub: vm.series.desc
      }),
      ui.panel({
        title: "系列文章 · " + vm.docs.length + " 篇",
        children: rows.length ? rows : [ui.empty("该系列还没有文章", "定时任务跑一次就会出现")]
      }),
      back
    ]))
    if (options.onChanged) options.onChanged(vm)
  }

  /** 拉数据后重绘；缺 seriesId 也走一次 core.refresh 以呈现错误态 */
  function refresh (seriesId) {
    return core.refresh(seriesId).then(function () { render(); return core.view() })
  }

  render()
  return {
    refresh: refresh, load: refresh,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
