"use strict"
/**
 * knowledge/graph/core.js —— 知识图谱逻辑核（零 DOM）
 *
 * 数据来自 shared/knowledge/stores.js 的 knowledge 列表域（节点 + links），
 * 坐标算法调用 shared/knowledge/graph-layout.js 的纯函数 layout/domainColor。
 * 绘制组件在 client/ 下，core 不引用；browser.mount 注入 createGraph 工厂。
 */

const khStores = require("../../../knowledge/stores.js")
const khc = require("../../../knowledge/kh-constants.js")
const graphLayout = require("../../../knowledge/graph-layout.js")

/**
 * @param {{store?: object, links?: Array, layout?: object, activeDomain?: string}} [opts]
 * @returns {{view: Function, select: Function, filter: Function, adjust: Function, close: Function, state: object}}
 */
function create (opts) {
  const options = opts || {}
  const store = options.store || khStores.knowledge
  const links = options.links || khStores.knowledge.links || []
  const box = options.layout || { width: 320, height: 360 }
  const state = { activeDomain: options.activeDomain || "", selectedId: "" }

  function toItem (n) {
    return {
      id: n.id,
      name: n.name,
      domain: n.domain,
      level: n.level,
      color: graphLayout.domainColor(n.domain)
    }
  }

  function view () {
    const nodes = store.getAll()
    const rows = nodes.map(toItem)
    const shown = state.activeDomain ? rows.filter(function (n) { return n.domain === state.activeDomain }) : rows
    const selected = state.selectedId ? rows.filter(function (n) { return n.id === state.selectedId })[0] || null : null
    const related = []
    if (state.selectedId) {
      links.forEach(function (l) {
        if (l.source === state.selectedId && l.target) related.push({ id: l.target, dir: "后续" })
        if (l.target === state.selectedId && l.source) related.push({ id: l.source, dir: "前置" })
      })
    }
    const relatedRows = related.map(function (r) {
      const n = rows.filter(function (x) { return x.id === r.id })[0]
      return {
        id: r.id,
        name: n ? n.name : r.id,
        domain: n ? n.domain : "",
        dir: r.dir,
        color: n ? n.color : "#64748B"
      }
    })

    return {
      list: shown,
      domains: khc.KNOWLEDGE_DOMAINS.map(function (d) { return { key: d.key, label: d.label, color: d.color } }),
      activeDomain: state.activeDomain,
      selectedId: state.selectedId,
      selected: selected,
      related: relatedRows,
      layout: graphLayout.layout(nodes, links, box)
    }
  }

  function select (id) { state.selectedId = String(id || ""); return view() }
  function filter (domain) { state.activeDomain = String(domain || ""); return view() }
  function close () { state.selectedId = ""; return view() }

  function adjust (delta) {
    const id = state.selectedId
    if (!id) return view()
    const node = store.find(id)
    if (!node) return view()
    const level = Math.max(1, Math.min(4, Number(node.level) + Number(delta)))
    if (store.updateNodeLevel) store.updateNodeLevel(id, level)
    else store.update(id, { level: level })
    return view()
  }

  return { view: view, select: select, filter: filter, adjust: adjust, close: close, state: state }
}

module.exports = { create: create }
