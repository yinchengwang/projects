"use strict"
/**
 * aitimer/doc/browser.js —— AI 定时任务文档浏览器渲染层
 *
 * 渲染代码迁自 client/aitimer/pages/doc.js，class 逐字保留（aitimer-page /
 * aitimer-md / aitimer-nav / aitimer-nav-link / aitimer-nav-empty / aitimer-note /
 * aitimer-links / aitimer-link）。core 只管数据与前后篇定位；Markdown → DOM 由
 * 注入的 mdBlock(md, md2html) 完成，不 require client/ 下的文件。
 *
 * 数据在磁盘上：只注入 api（不注入 doc）时，mount 会按 docId 异步拉正文并重绘。
 */

const createCore = require("./core.js").create
const ui = require("../../../ui.js")
const md2html = require("../../../core/md2html.js").md2html

function clearChildren (node) {
  const list = node.children || []
  while (list.length) node.removeChild(list[0])
}

/** 默认 mdBlock：用 shared/core/md2html 生成 HTML 写进容器（浏览器内生效） */
function defaultMdBlock (md) {
  const node = ui.el("div", { class: "aitimer-md" })
  const html = md2html(String(md || "").replace(/\[\[([^\]]+)\]\]/g, "$1"))
  node.innerHTML = html
  return node
}

/**
 * @param {HTMLElement} container
 * @param {{doc?: object, docId?: string, index?: object, api?: object,
 *          mdBlock?: Function, onChanged?: Function}} opts
 * @returns {{refresh: Function, unmount: Function, core: object}}
 */
function mount (container, opts) {
  const options = opts || {}
  const core = createCore(options)
  const mdBlock = options.mdBlock || defaultMdBlock
  let destroyed = false

  function refresh () {
    if (destroyed) return
    clearChildren(container)
    const vm = core.view()
    const meta = vm.meta || {}
    const tags = meta.tags || []
    const links = meta.links || []
    const metaPairs = [
      ["技术栈", meta.stack || "未标注"],
      ["难度", meta.difficulty || "未标注"],
      ["状态", meta.status || "未标注"],
      ["创建时间", meta.created || "未标注"],
      ["更新时间", meta.updated || "未标注"],
      ["标签", tags.length ? tags.join("、") : "无"]
    ]
    if (meta.ref && meta.ref.length) metaPairs.push(["参考", meta.ref.join("、")])

    const children = [
      ui.pageHead({
        eyebrow: vm.collectionName || "AI 定时任务",
        title: vm.title || "文档不存在",
        sub: vm.date ? vm.date + " · " + vm.sizeText : vm.sizeText
      })
    ]
    // 读盘失败要看得见，不能静默当成「文档不存在」
    if (vm.error) {
      children.push(ui.panel({ title: "读取失败", children: [ui.empty(vm.error, "检查 ai-timer/ 目录后重试")] }))
    }
    children.push(ui.panel({ title: "元信息", children: [ui.kv(metaPairs)] }))
    children.push(ui.panel({
      title: "正文",
      children: [
        mdBlock(vm.body, md2html),
        ui.el("p", { class: "aitimer-note", text: "注：解析器不支持 Markdown 表格与 wikilink，表格会显示为原始竖线文本。" })
      ]
    }))
    if (links.length) {
      children.push(ui.panel({
        title: "参考链接",
        children: [ui.el("div", { class: "aitimer-links" }, links.map(function (href) {
          return ui.el("a", {
            class: "aitimer-link", href: String(href), target: "_blank",
            rel: "noopener noreferrer", text: String(href)
          })
        }))]
      }))
    }

    const navChildren = []
    if (vm.prev) {
      navChildren.push(ui.el("a", {
        class: "aitimer-nav-link",
        href: "/aitimer/pages/doc?id=" + encodeURIComponent(vm.prev.id),
        text: "← 上一篇：" + vm.prev.title
      }))
    } else {
      navChildren.push(ui.el("span", { class: "aitimer-nav-empty", text: "已是第一篇" }))
    }
    if (vm.next) {
      navChildren.push(ui.el("a", {
        class: "aitimer-nav-link",
        href: "/aitimer/pages/doc?id=" + encodeURIComponent(vm.next.id),
        text: "下一篇：" + vm.next.title + " →"
      }))
    } else {
      navChildren.push(ui.el("span", { class: "aitimer-nav-empty", text: "已是最后一篇" }))
    }
    children.push(ui.el("div", { class: "aitimer-nav" }, navChildren))
    children.push(ui.el("div", { class: "aitimer-nav" }, [
      ui.el("a", { class: "aitimer-nav-link", href: "/aitimer/pages/index", text: "← 返回产物概览" }),
      ui.el("a", {
        class: "aitimer-nav-link",
        href: "/api/aitimer/raw?id=" + encodeURIComponent(vm.id),
        target: "_blank", rel: "noopener",
        text: "查看源文件（原始 Markdown）"
      })
    ]))

    container.appendChild(ui.el("div", { class: "aitimer-page" }, children))
    if (options.onChanged) options.onChanged(vm)
  }

  /** 拉数据后重绘（同源 series/browser.js 的 load 写法） */
  function load (id) {
    // core.loadDoc 自己把失败写进 vm.error，这里再接一层兜住
    // 「加载器本身抛错」（如 api 模块缺失），避免页面停在空态且控制台未处理拒绝。
    return core.loadDoc(id)
      .then(function () { refresh(); return core.view() })
      .catch(function (err) {
        if (!destroyed) refresh()
        return Object.assign(core.view(), { error: String((err && err.message) || err) })
      })
  }

  refresh()
  // 只注入 api 时先渲染空态，拿到 docId 就异步取正文，兑现后重绘
  if (options.docId && typeof core.loadDoc === "function") load(options.docId)

  return {
    refresh: refresh, load: load,
    unmount: function () { destroyed = true; clearChildren(container) },
    core: core
  }
}

module.exports = { mount: mount }
