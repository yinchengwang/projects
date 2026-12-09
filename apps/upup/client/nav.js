"use strict"
/**
 * nav.js —— 侧栏当前页高亮
 *
 * 左侧竖排导航里，当前所在的那一项要看得出来。纯前端做，不靠服务端渲染：
 * 用 address 的 pathname 跟每个 .nav-item 的 href 比，前缀命中且最长的那条算当前页。
 *
 * 为什么用「最长前缀」而不是「相等」：
 *   /workbench/pages/tech/notes/detail 这类详情页没有自己的导航项，
 *   它应该点亮它所属的 /workbench/pages/tech/index。
 *
 * 为什么不用 data-* 标记：六个模块的外壳各写一遍标记容易漏，
 * 这里一处逻辑覆盖全部页面，加页面不用改导航。
 */
;(function () {
  "use strict"

  /**
   * 在给定的导航项里挑出当前页。
   *
   * 两级匹配，取最长命中：
   *   1. 精确相等，或 href 目录前缀命中（/workbench/pages/tech/ 命中 tech/index）
   *   2. 把 href 末尾的 /index 去掉再当目录前缀试一次 —— 详情页
   *      （/workbench/pages/tech/notes/detail）没有自己的导航项，
   *      应该点亮它所属的 /workbench/pages/tech/index。
   * @param {string} pathname 当前地址（不含 search / hash）
   * @param {Array<{href: string}>} items
   * @returns {object|null}
   */
  function pickActive (pathname, items) {
    const path = String(pathname || "").split("?")[0].split("#")[0]
    let best = null
    let bestLen = -1
    ;(items || []).forEach(function (item) {
      const href = String((item && item.href) || "")
      if (!href) return
      if (href === "/") {
        // 根路径只有精确匹配时才算当前页，否则任何路径都会点亮「返回 upup」
        if (path === "/" && bestLen < 0) {
          best = item
          bestLen = 0
        }
        return
      }
      const dir = href.replace(/\/index$/, "").replace(/\/$/, "")
      const exact = path === href
      const prefix = path === dir || path.indexOf(dir + "/") === 0
      if (!exact && !prefix) return
      // 命中长度用 dir 算：这样 /tech/index 与 /tech/notes/index 比较时后者更长、更精确
      const len = exact ? href.length + 1 : dir.length
      if (len > bestLen) {
        best = item
        bestLen = len
      }
    })
    return best
  }

  /**
   * 给当前页对应的导航项加 .active。
   * @param {ParentNode} [root] 限定范围；sidebar.js 重建导航后需要再点一次
   */
  function highlight (root) {
    if (typeof document === "undefined" || !document.querySelectorAll) return
    const scope = root || document
    const items = Array.prototype.slice.call(scope.querySelectorAll(".app-nav .nav-item"))
    const active = pickActive(
      typeof location !== "undefined" ? location.pathname : "",
      items.map(function (node) { return { node: node, href: node.getAttribute("href") } })
    )
    if (!active) return
    items.forEach(function (node) {
      node.classList.remove("active")
      node.removeAttribute("aria-current")
    })
    active.node.classList.add("active")
    active.node.setAttribute("aria-current", "page")
  }

  if (typeof module === "object" && module.exports) module.exports = { pickActive: pickActive }

  // 浏览器里挂到全局：sidebar.js 重建导航后要复用同一套匹配逻辑，
  // 不能自己再写一遍前缀比较 —— 两份实现迟早会漂移。
  if (typeof window !== "undefined") window.UpupNav = { pickActive: pickActive, highlight: highlight }

  if (typeof document !== "undefined" && typeof location !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", highlight)
    } else {
      highlight()
    }
  }
})(typeof globalThis !== "undefined" ? globalThis : this)
