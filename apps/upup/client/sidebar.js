"use strict"
/**
 * sidebar.js —— 侧栏交互层（渐进增强）
 *
 * 页面里的 .app-side 本来就是一串 <a class="nav-item">，静态可用。
 * 这个脚本在它之上补齐六个交互：
 *
 *   1. 滑动指示器   切换菜单时高亮块平移过去，而不是原地消失再出现
 *   2. 折叠侧边栏   只改 --side-w 一个变量，侧栏与主内容区同一条 grid 轨道联动
 *   3. 手风琴       二级菜单 grid-template-rows 0fr → 1fr，子项按 --i 依次入场
 *   4. 浮出菜单     收起时点一级图标直接弹二级，不用先展开侧栏
 *   5. 拖拽宽度     右缘手柄拖动，拖动时关掉过渡做 1:1 跟手
 *   6. 拖拽排序     行让位用 Web Animations 补间，松手写回顺序
 *
 * 窄屏（≤860px）与无 .app-nav（study / wiki）不接管；localStorage 不可用时静默降级。
 * 状态（收起 / 宽度 / 展开的组 / 顺序）落 localStorage，
 * 键统一走 upup.sidebar.v1，跨页面一致。
 */
;(function () {
  "use strict"

  var MOBILE = "(max-width: 860px)"
  var KEY = "upup.sidebar.v1"
  var W_MIN = 184
  var W_MAX = 380
  var W_DEFAULT = 216
  var RAIL = 64

  /* ------------------------------------------------------------ 图标 */

  var ICON = {
    home: '<path d="M3.4 10.9 12 3.6l8.6 7.3"/><path d="M5.7 9.7V20h12.6V9.7"/>',
    terminal: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M7.5 9.5 10.5 12l-3 2.5"/><path d="M13 14.5h4"/>',
    code: '<path d="M8.5 6.5 3.5 12l5 5.5"/><path d="M15.5 6.5 20.5 12l-5 5.5"/>',
    heart: '<path d="M12 20.2c-.4 0-6.9-4.3-6.9-9A4 4 0 0 1 12 8.6a4 4 0 0 1 6.9 2.6c0 4.7-6.5 9-6.9 9Z"/>',
    wrench: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.1-3.1a6 6 0 0 1-7.3 7.3l-6.6 6.6a2.1 2.1 0 0 1-3-3l6.6-6.6a6 6 0 0 1 7.3-7.3l-3.1 3.1Z"/>',
    user: '<circle cx="12" cy="8" r="3.6"/><path d="M5 20c0-3.4 3.1-5.2 7-5.2s7 1.8 7 5.2"/>',
    book: '<path d="M4.5 5.4A2.4 2.4 0 0 1 6.9 3H19v14.6H6.9a2.4 2.4 0 0 0-2.4 2.4V5.4Z"/><path d="M4.5 20A2.4 2.4 0 0 1 6.9 17.6H19V21H6.9"/>',
    "book-open": '<path d="M12 6.6C10.4 5.2 8.3 4.6 4 4.6v12.9c4.3 0 6.4.6 8 2 1.6-1.4 3.7-2 8-2V4.6c-4.3 0-6.4.6-8 2Z"/><path d="M12 6.6v12.9"/>',
    mic: '<rect x="9" y="3" width="6" height="10.5" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0"/><path d="M12 17.5V21"/>',
    layers: '<path d="M12 3.2 3.2 8 12 12.8 20.8 8Z"/><path d="M3.2 12.8 12 17.6l8.8-4.8"/>',
    calendar: '<rect x="3.4" y="5.2" width="17.2" height="15.4" rx="2.2"/><path d="M8 3v4.2"/><path d="M16 3v4.2"/><path d="M3.4 10.4h17.2"/>',
    clock: '<circle cx="12" cy="12" r="8.4"/><path d="M12 7.4V12l3.2 2"/>',
    "map-pin": '<path d="M12 21.2s6.2-5.9 6.2-10.2a6.2 6.2 0 1 0-12.4 0c0 4.3 6.2 10.2 6.2 10.2Z"/><circle cx="12" cy="10.8" r="2.2"/>',
    gamepad: '<rect x="2.4" y="7.4" width="19.2" height="9.6" rx="4.8"/><path d="M7.2 10.4v3.2"/><path d="M5.6 12h3.2"/><circle cx="16.4" cy="11" r="0.9" fill="currentColor" stroke="none"/><circle cx="18.2" cy="13.2" r="0.9" fill="currentColor" stroke="none"/>',
    graduation: '<path d="M2.6 8.6 12 4.2l9.4 4.4L12 13Z"/><path d="M6.2 11v4.2c0 1.6 2.6 2.9 5.8 2.9s5.8-1.3 5.8-2.9V11"/><path d="M21.4 8.6v5.6"/>',
    search: '<circle cx="11" cy="11" r="6.4"/><path d="M15.8 15.8 20.6 20.6"/>',
    trophy: '<path d="M8 4h8v3.6a4 4 0 0 1-8 0Z"/><path d="M8 5.2H5.2v1.2A3.2 3.2 0 0 0 8 9.6"/><path d="M16 5.2h2.8v1.2A3.2 3.2 0 0 1 16 9.6"/><path d="M12 11.6v3.2"/><path d="M9.2 19h5.6"/><path d="M10.4 14.8h3.2V19h-3.2z"/>',
    history: '<path d="M3.6 12a8.4 8.4 0 1 0 2.6-6.1"/><path d="M3 4.2v5h5"/><path d="M12 8v4.4l3 1.8"/>',
    plus: '<path d="M12 5.2v13.6"/><path d="M5.2 12h13.6"/>',
    login: '<path d="M14.4 4h3.4a1.6 1.6 0 0 1 1.6 1.6v12.8a1.6 1.6 0 0 1-1.6 1.6h-3.4"/><path d="M9.6 8 13.6 12l-4 4"/><path d="M3.4 12h10.2"/>',
    "arrow-left": '<path d="M20 12H4.6"/><path d="M10.4 6 4.4 12l6 6"/>',
    grid: '<rect x="3.6" y="3.6" width="7" height="7" rx="1.6"/><rect x="13.4" y="3.6" width="7" height="7" rx="1.6"/><rect x="3.6" y="13.4" width="7" height="7" rx="1.6"/><rect x="13.4" y="13.4" width="7" height="7" rx="1.6"/>',
    file: '<path d="M6.2 3.4h7.4l4.2 4.2v13H6.2Z"/><path d="M13.4 3.4v4.4h4.4"/>',
    chevron: '<path d="M9.5 6 15.5 12l-6 6"/>',
    dot: '<circle cx="12" cy="12" r="3"/>'
  }

  /** 先具体、后笼统 —— 顺序不能反，否则 /workbench/ 会盖掉 /workbench/pages/tech */
  var RULES = [
    [/^\/$/, "home"],
    [/workbench\/pages\/dashboard/, "home"],
    [/workbench\/pages\/tech/, "code"],
    [/workbench\/pages\/life/, "heart"],
    [/workbench\/pages\/tools/, "wrench"],
    [/workbench\/pages\/profile/, "user"],
    [/^\/workbench/, "terminal"],
    [/knowledge\/pages\/dashboard/, "home"],
    [/knowledge\/pages\/learn/, "book-open"],
    [/knowledge\/pages\/interview/, "mic"],
    [/knowledge\/pages\/knowledge/, "layers"],
    [/knowledge\/pages\/plan/, "calendar"],
    [/knowledge\/pages\/profile/, "user"],
    [/^\/knowledge/, "book"],
    [/^\/aitimer/, "clock"],
    [/^\/trip\/pages\/new/, "plus"],
    [/^\/trip/, "map-pin"],
    [/^\/games\/pages\/leaderboard/, "trophy"],
    [/^\/games\/pages\/history/, "history"],
    [/^\/games/, "gamepad"],
    [/^\/study/, "graduation"],
    [/^\/wiki/, "search"],
    [/login/, "login"]
  ]

  function iconFor (href) {
    for (var i = 0; i < RULES.length; i += 1) {
      if (RULES[i][0].test(href)) return RULES[i][1]
    }
    return "dot"
  }

  function iconSvg (name) {
    var body = ICON[name] || ICON.dot
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>"
  }

  /* ------------------------------------------------------------ 状态 */

  function readState () {
    var raw = {}
    try { raw = JSON.parse(localStorage.getItem(KEY) || "{}") || {} } catch (e) { raw = {} }
    return {
      collapsed: !!raw.collapsed,
      width: typeof raw.width === "number" && raw.width > 0 ? raw.width : 0,
      open: raw.open && typeof raw.open === "object" ? raw.open : {},
      order: raw.order && typeof raw.order === "object" ? raw.order : {}
    }
  }

  var state = readState()

  function writeState () {
    try { localStorage.setItem(KEY, JSON.stringify(state)) } catch (e) { /* 隐私模式：忽略 */ }
  }

  /* ------------------------------------------------------------ 运行时 */

  var side = null
  var shell = null
  var originalHTML = ""
  var originalClass = ""
  var rafSync = 0
  var suppressClick = false
  var drag = null
  var toggleBtn = null
  var flyout = null
  var tip = null
  var flyOwner = null
  var flyTimer = 0
  var tipTimer = 0
  var globalBound = false
  var sideBound = false

  function clamp (v, lo, hi) {
    return v < lo ? lo : (v > hi ? hi : v)
  }

  function firstDirect (node, cls) {
    for (var i = 0; i < node.children.length; i += 1) {
      if (node.children[i].classList.contains(cls)) return node.children[i]
    }
    return null
  }

  /* -------------------------------------------------------- 构建导航 */

  function makeRow (link) {
    var row = document.createElement("div")
    row.className = "nav-row"
    row.dataset.key = link.getAttribute("href") || ""

    link.classList.add("nav-item")
    link.setAttribute("draggable", "false")

    if (!link.querySelector(".nav-ico")) {
      var ico = document.createElement("span")
      ico.className = "nav-ico"
      ico.innerHTML = iconSvg(iconFor(row.dataset.key))
      link.insertBefore(ico, link.firstChild)
    }

    if (!link.querySelector(".nav-label")) {
      var label = document.createElement("span")
      label.className = "nav-label"
      while (link.childNodes.length > 1) label.appendChild(link.childNodes[1])
      label.textContent = label.textContent.trim()
      link.appendChild(label)
    }

    row.appendChild(link)

    var grip = document.createElement("span")
    grip.className = "nav-grip"
    grip.setAttribute("aria-hidden", "true")
    row.appendChild(grip)

    return row
  }

  function buildList (items, key, label) {
    var sec = document.createElement("div")
    sec.className = "nav-sec"
    sec.setAttribute("data-sec", key)

    if (label) {
      var head = document.createElement("p")
      head.className = "nav-group"
      head.textContent = label
      sec.appendChild(head)
    }

    var inner = document.createElement("div")
    inner.className = "nav-sec-inner"
    items.forEach(function (a) { inner.appendChild(makeRow(a)) })
    applyOrder(inner, key)
    reindex(inner)
    bindDrag(inner)
    sec.appendChild(inner)
    return sec
  }

  /** 展开箭头：aria-controls 指向稳定的 .nav-sec-body id（修正设计 §8 偏差） */
  function makeChevron (bodyId) {
    var btn = document.createElement("button")
    btn.type = "button"
    btn.className = "nav-chev"
    btn.setAttribute("aria-expanded", "false")
    btn.setAttribute("aria-controls", bodyId)
    btn.setAttribute("aria-label", "展开子菜单")
    btn.innerHTML = iconSvg("chevron")
    btn.addEventListener("click", function (e) {
      e.preventDefault()
      e.stopPropagation()
      toggleSection(btn.closest(".nav-sec"))
    })
    return btn
  }

  function buildTree (node) {
    var parentLink = firstDirect(node, "nav-item")
    var body = firstDirect(node, "nav-sec-body")
    var key = node.getAttribute("data-sec") || (parentLink ? parentLink.getAttribute("href") : "")
    var bodyId = "sb-body-" + (key || Math.random().toString(36).slice(2)).replace(/[^\w-]/g, "-")

    var sec = document.createElement("div")
    sec.className = "nav-sec"
    if (key) sec.setAttribute("data-sec", key)

    if (parentLink) {
      var row = makeRow(parentLink)
      // 只有带二级的分组才是「父项」；叶子模块（学习中枢 / Wiki 检索）按普通行处理，
      // 否则收起态点击会被 preventDefault 拦掉，而 showFlyout 又因没有二级直接返回 —— 完全不响应
      if (body) {
        row.classList.add("nav-row--parent")
        row.appendChild(makeChevron(bodyId))
      }
      sec.appendChild(row)
      if (body) bindParentRow(row, sec)
      else bindLeafRow(row)
    }

    if (body) {
      var inner = document.createElement("div")
      inner.className = "nav-sec-inner"
      Array.prototype.forEach.call(Array.prototype.slice.call(body.querySelectorAll(".nav-item")), function (a) {
        inner.appendChild(makeRow(a))
      })
      applyOrder(inner, key)
      reindex(inner)
      bindDrag(inner)

      var wrap = document.createElement("div")
      wrap.className = "nav-sec-body"
      wrap.id = bodyId
      wrap.appendChild(inner)
      sec.appendChild(wrap)
    }

    return sec
  }

  function enhanceNav (nav) {
    var blocks = []
    var current = null

    Array.prototype.forEach.call(Array.prototype.slice.call(nav.children), function (node) {
      if (node.classList.contains("nav-group")) {
        current = { kind: "label", label: node.textContent.trim(), items: [] }
        blocks.push(current)
      } else if (node.classList.contains("nav-sec")) {
        current = null
        blocks.push({ kind: "tree", node: node })
      } else if (node.classList.contains("nav-item")) {
        if (!current) { current = { kind: "flat", items: [] }; blocks.push(current) }
        current.items.push(node)
      }
    })

    nav.textContent = ""
    nav.classList.add("nav-tree")

    var ind = document.createElement("span")
    ind.className = "nav-ind"
    ind.setAttribute("aria-hidden", "true")
    nav.appendChild(ind)

    blocks.forEach(function (b) {
      if (b.kind === "tree") nav.appendChild(buildTree(b.node))
      else if (b.kind === "label") nav.appendChild(buildList(b.items, "label:" + b.label, b.label))
      else nav.appendChild(buildList(b.items, "flat:" + (b.items[0] ? b.items[0].getAttribute("href") : "0"), ""))
    })
  }

  /* ---------------------------------------------------- 滑动指示器 */

  function syncIndicator () {
    Array.prototype.forEach.call(side.querySelectorAll(".nav-tree"), function (nav) {
      var ind = nav.querySelector(".nav-ind")
      if (!ind) return
      var active = nav.querySelector(".nav-item.active")
      var target = null

      if (active) {
        var row = active.closest(".nav-row")
        var owner = active.closest(".nav-sec")
        // 收起用 grid-template-rows: 0fr 压外层，子行自身高度仍是 38px，
        // 所以「行高 > 2」判不出折叠；以所属分组是否 is-open 为准
        var isChild = row && owner && firstDirect(owner, "nav-row") !== row
        var ownerOpen = owner && owner.classList.contains("is-open")
        if (row && (!isChild || ownerOpen) && row.getBoundingClientRect().height > 2) target = row
        else {
          var prow = owner ? firstDirect(owner, "nav-row") : null
          if (prow) target = prow
        }
      }

      Array.prototype.forEach.call(nav.querySelectorAll(".nav-row.is-descendant"), function (r) {
        r.classList.remove("is-descendant")
      })

      if (!target) { ind.style.opacity = "0"; return }
      if (target.classList.contains("nav-row--parent")) target.classList.add("is-descendant")

      var nr = nav.getBoundingClientRect()
      var tr = target.getBoundingClientRect()
      ind.style.width = tr.width + "px"
      ind.style.height = tr.height + "px"
      ind.style.transform = "translate(" + (tr.left - nr.left) + "px," + (tr.top - nr.top) + "px)"
      ind.style.opacity = "1"
    })
  }

  /** 动画期间连续跟一下，指示器不会等动画结束才归位 */
  function follow (ms) {
    if (rafSync) cancelAnimationFrame(rafSync)
    var t0 = performance.now()
    function step () {
      syncIndicator()
      if (performance.now() - t0 < ms) rafSync = requestAnimationFrame(step)
      else rafSync = 0
    }
    rafSync = requestAnimationFrame(step)
  }

  /* ------------------------------------------------------ 折叠 / 宽度 */

  /** 侧栏与内容区共用一条 grid 轨道，只改这一个变量就能同帧联动 */
  function setRail (px) {
    if (!shell) return
    shell.style.setProperty("--side-w", px + "px")
  }

  function setCollapsed (v) {
    state.collapsed = !!v
    writeState()
    side.classList.toggle("is-collapsed", v)
    setRail(v ? RAIL : (state.width || W_DEFAULT))
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", String(!v))
      toggleBtn.setAttribute("aria-label", v ? "展开侧边栏" : "收起侧边栏")
    }
    hideFlyout()
    hideTip()
    follow(360)
  }

  /* ------------------------------------------------------------ 手风琴 */

  function setSection (sec, open) {
    if (!sec) return
    sec.classList.toggle("is-open", open)
    var row = firstDirect(sec, "nav-row")
    var btn = row ? row.querySelector(".nav-chev") : null
    if (btn) btn.setAttribute("aria-expanded", open ? "true" : "false")
    var key = sec.getAttribute("data-sec")
    if (key) { state.open[key] = open; writeState() }
  }

  function toggleSection (sec, force) {
    if (!sec) return
    var open = typeof force === "boolean" ? force : !sec.classList.contains("is-open")
    if (open && sec.parentNode) {
      Array.prototype.forEach.call(sec.parentNode.children, function (sib) {
        if (sib !== sec && sib.classList && sib.classList.contains("nav-sec") &&
            sib.classList.contains("is-open")) setSection(sib, false)
      })
    }
    setSection(sec, open)
    follow(380)
  }

  function initOpenStates () {
    Array.prototype.forEach.call(side.querySelectorAll(".nav-tree"), function (nav) {
      var secs = Array.prototype.filter.call(nav.querySelectorAll(".nav-sec"), function (s) {
        return !!firstDirect(s, "nav-sec-body")
      })
      var active = nav.querySelector(".nav-item.active")
      var chosen = null

      if (active) {
        var owner = active.closest(".nav-sec")
        if (owner && firstDirect(owner, "nav-sec-body")) chosen = owner
      }
      if (!chosen) {
        for (var i = 0; i < secs.length; i += 1) {
          if (state.open[secs[i].getAttribute("data-sec")]) { chosen = secs[i]; break }
        }
      }
      secs.forEach(function (s) { setSection(s, s === chosen) })
    })
  }

  /* ------------------------------------------------------------ 拖拽宽度 */

  function bindResizer () {
    var rz = document.createElement("div")
    rz.className = "sb-resizer"
    rz.tabIndex = 0
    rz.setAttribute("role", "separator")
    rz.setAttribute("aria-orientation", "vertical")
    rz.setAttribute("aria-label", "拖动调整侧边栏宽度，双击复位")
    rz.setAttribute("aria-valuemin", String(W_MIN))
    rz.setAttribute("aria-valuemax", String(W_MAX))
    rz.setAttribute("aria-valuenow", String(Math.round(state.width || W_DEFAULT)))
    side.appendChild(rz)

    var startX = 0
    var startW = 0
    var dragging = false

    function begin (e) {
      if (e.button !== 0) return
      dragging = true
      startX = e.clientX
      startW = state.width || W_DEFAULT
      side.classList.add("is-resizing")
      if (shell) shell.classList.add("is-resizing")
      document.body.classList.add("sb-resizing")
      try { rz.setPointerCapture(e.pointerId) } catch (err) { /* 忽略 */ }
      e.preventDefault()
    }

    function move (e) {
      if (!dragging) return
      var w = clamp(startW + (e.clientX - startX), W_MIN, W_MAX)
      state.width = w
      setRail(w)
      rz.setAttribute("aria-valuenow", String(Math.round(w)))
      syncIndicator()
    }

    function end () {
      if (!dragging) return
      dragging = false
      side.classList.remove("is-resizing")
      if (shell) shell.classList.remove("is-resizing")
      document.body.classList.remove("sb-resizing")
      writeState()
      follow(80)
    }

    rz.addEventListener("pointerdown", begin)
    rz.addEventListener("pointermove", move)
    rz.addEventListener("pointerup", end)
    rz.addEventListener("pointercancel", end)
    rz.addEventListener("dblclick", function () {
      state.width = W_DEFAULT
      setRail(W_DEFAULT)
      rz.setAttribute("aria-valuenow", String(W_DEFAULT))
      writeState()
      follow(340)
    })
    rz.addEventListener("keydown", function (e) {
      var base = state.width || W_DEFAULT
      var step = e.shiftKey ? 24 : 8
      var next = null
      if (e.key === "ArrowLeft") next = base - step
      else if (e.key === "ArrowRight") next = base + step
      else if (e.key === "Home") next = W_MIN
      else if (e.key === "End") next = W_MAX
      if (next === null) return
      e.preventDefault()
      next = clamp(next, W_MIN, W_MAX)
      state.width = next
      setRail(next)
      rz.setAttribute("aria-valuenow", String(Math.round(next)))
      writeState()
      follow(340)
    })
  }
  /* ------------------------------------------------------------ 拖拽排序 */

  function reindex (inner) {
    Array.prototype.forEach.call(inner.children, function (row, i) {
      row.style.setProperty("--i", String(i))
    })
  }

  function applyOrder (inner, key) {
    var want = state.order[key]
    if (!want || !want.length) return
    var rows = Array.prototype.slice.call(inner.children)
    var byKey = {}
    rows.forEach(function (r) { if (!byKey[r.dataset.key]) byKey[r.dataset.key] = r })
    want.forEach(function (k) {
      var r = byKey[k]
      if (r) { inner.appendChild(r); delete byKey[k] }
    })
    // 第一遍已把 want 中的行按保存顺序 append；第二遍只补未命中的剩余项，避免覆盖排序
    rows.forEach(function (r) { if (byKey[r.dataset.key] === r) inner.appendChild(r) })
  }

  function persistOrder (inner) {
    var sec = inner.closest(".nav-sec")
    var key = sec ? sec.getAttribute("data-sec") : ""
    if (!key) return
    state.order[key] = Array.prototype.map.call(inner.children, function (r) { return r.dataset.key })
    writeState()
  }

  function bindDrag (inner) {
    inner.addEventListener("pointerdown", onRowDown)
  }

  function onRowDown (e) {
    if (e.button !== 0) return
    if (e.pointerType === "touch") return // 触摸优先保证滚动
    if (side.classList.contains("is-collapsed")) return
    if (e.target.closest(".nav-chev")) return
    var row = e.target.closest(".nav-row")
    if (!row || row.parentNode !== e.currentTarget) return

    drag = { row: row, inner: e.currentTarget, y0: e.clientY, x0: e.clientX, on: false }
    document.addEventListener("pointermove", onRowMove)
    document.addEventListener("pointerup", onRowUp)
    document.addEventListener("pointercancel", onRowUp)
  }

  function onRowMove (e) {
    if (!drag) return

    if (!drag.on) {
      if (Math.abs(e.clientY - drag.y0) < 5) return
      drag.on = true
      drag.row.classList.add("is-dragging")
      document.body.classList.add("sb-dragging")
      suppressClick = true
      try { drag.row.setPointerCapture(e.pointerId) } catch (err) { /* 忽略 */ }
    }

    var rows = Array.prototype.slice.call(drag.inner.children)
    var ref = null
    for (var i = 0; i < rows.length; i += 1) {
      var r = rows[i]
      if (r === drag.row) continue
      var box = r.getBoundingClientRect()
      if (e.clientY < box.top + box.height / 2) { ref = r; break }
    }
    if (ref === drag.row || ref === drag.row.nextElementSibling) return

    var before = rows.map(function (r) { return r.getBoundingClientRect().top })
    drag.inner.insertBefore(drag.row, ref)

    rows.forEach(function (r, idx) {
      if (r === drag.row) return
      var dy = before[idx] - r.getBoundingClientRect().top
      if (Math.abs(dy) > 1 && r.animate) {
        r.animate(
          [{ transform: "translateY(" + dy + "px)" }, { transform: "translateY(0)" }],
          { duration: 200, easing: "cubic-bezier(.2,.8,.25,1)" }
        )
      }
    })
    reindex(drag.inner)
  }

  function onRowUp () {
    document.removeEventListener("pointermove", onRowMove)
    document.removeEventListener("pointerup", onRowUp)
    document.removeEventListener("pointercancel", onRowUp)
    if (drag && drag.on) {
      drag.row.classList.remove("is-dragging")
      document.body.classList.remove("sb-dragging")
      persistOrder(drag.inner)
      syncIndicator()
      // click 在 pointerup 之后同步派发，这里放下一轮再解除抑制
      setTimeout(function () { suppressClick = false }, 0)
    }
    drag = null
  }

  /** 键盘排序：Alt + ↑/↓ 把当前项上移 / 下移一格 */
  function onRowKeydown (e) {
    if (!e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return
    if (side.classList.contains("is-collapsed")) return
    var row = e.target.closest(".nav-row")
    if (!row) return
    var inner = row.parentNode
    if (!inner || !inner.classList.contains("nav-sec-inner")) return
    e.preventDefault()

    var sib = e.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling
    if (!sib) return
    var rows = Array.prototype.slice.call(inner.children)
    var before = rows.map(function (r) { return r.getBoundingClientRect().top })
    if (e.key === "ArrowUp") inner.insertBefore(row, sib)
    else inner.insertBefore(sib, row)

    // 按插入前快照遍历（与 onRowMove 一致）：快照 idx 对应旧 top，才能算出真实位移
    Array.prototype.forEach.call(rows, function (r, idx) {
      var dy = before[idx] - r.getBoundingClientRect().top
      if (Math.abs(dy) > 1 && r.animate) {
        r.animate(
          [{ transform: "translateY(" + dy + "px)" }, { transform: "translateY(0)" }],
          { duration: 180, easing: "cubic-bezier(.2,.8,.25,1)" }
        )
      }
    })
    reindex(inner)
    persistOrder(inner)
    syncIndicator()
    var link = row.querySelector(".nav-item")
    if (link) link.focus()
  }

  /* ---------------------------------------------------------- 浮出菜单 */

  function ensureFlyout () {
    if (!flyout) {
      flyout = document.createElement("div")
      flyout.className = "sb-flyout"
      flyout.setAttribute("role", "menu")
      flyout.addEventListener("pointerenter", function () { clearTimeout(flyTimer) })
      flyout.addEventListener("pointerleave", scheduleHideFlyout)
      document.body.appendChild(flyout)
    }
    return flyout
  }

  function showFlyout (sec) {
    if (!sec) return
    clearTimeout(flyTimer)
    var inner = sec.querySelector(".nav-sec-inner")
    if (!inner || !inner.children.length) return

    var fly = ensureFlyout()
    fly.textContent = ""

    var parentRow = firstDirect(sec, "nav-row")
    var anchor = parentRow ? parentRow.querySelector(".nav-item") : null
    if (anchor) {
      var title = anchor.cloneNode(true)
      title.className = "sb-flyout-title"
      title.removeAttribute("id")
      fly.appendChild(title)
    }

    Array.prototype.forEach.call(inner.querySelectorAll(".nav-item"), function (a) {
      var item = a.cloneNode(true)
      item.className = "sb-flyout-item" + (a.classList.contains("active") ? " active" : "")
      item.removeAttribute("id")
      fly.appendChild(item)
    })

    var base = (parentRow || sec).getBoundingClientRect()
    var fw = fly.offsetWidth
    var fh = fly.offsetHeight
    var left = base.right + 8
    var top = base.top - 6
    if (left + fw > window.innerWidth - 8) left = Math.max(8, base.left - fw - 8)
    if (top + fh > window.innerHeight - 8) top = Math.max(8, window.innerHeight - fh - 8)
    if (top < 8) top = 8

    fly.style.left = Math.round(left) + "px"
    fly.style.top = Math.round(top) + "px"
    fly.classList.add("is-open")
    flyOwner = sec
    if (parentRow) parentRow.classList.add("is-open")
  }

  function hideFlyout () {
    clearTimeout(flyTimer)
    if (flyout) flyout.classList.remove("is-open")
    if (flyOwner) {
      var row = firstDirect(flyOwner, "nav-row")
      if (row) row.classList.remove("is-open")
    }
    flyOwner = null
  }

  function scheduleHideFlyout () {
    clearTimeout(flyTimer)
    flyTimer = setTimeout(hideFlyout, 150)
  }

  /* ------------------------------------------------------------ 轻提示 */

  function showTip (row) {
    clearTimeout(tipTimer)
    var link = row.querySelector(".nav-item")
    if (!link) return
    var label = link.querySelector(".nav-label")
    var text = label ? label.textContent : link.textContent
    if (!text) return

    if (!tip) {
      tip = document.createElement("div")
      tip.className = "sb-tip"
      tip.setAttribute("role", "tooltip")
      document.body.appendChild(tip)
    }
    tip.textContent = text.trim()
    tip.style.left = "0px"
    tip.style.top = "0px"
    tip.classList.add("is-open")

    var box = row.getBoundingClientRect()
    var th = tip.offsetHeight
    var tw = tip.offsetWidth
    var left = box.right + 8
    if (left + tw > window.innerWidth - 8) left = Math.max(8, window.innerWidth - tw - 8)
    tip.style.left = Math.round(left) + "px"
    tip.style.top = Math.round(box.top + box.height / 2 - th / 2) + "px"
  }

  function hideTip () {
    clearTimeout(tipTimer)
    if (tip) tip.classList.remove("is-open")
  }

  function scheduleHideTip () {
    clearTimeout(tipTimer)
    tipTimer = setTimeout(hideTip, 80)
  }

  /** 收起态下点一级项只弹二级菜单；hover 90ms 弹、移出 150ms 收 */
  function bindParentRow (row, sec) {
    row.addEventListener("pointerenter", function () {
      if (!side.classList.contains("is-collapsed")) return
      clearTimeout(flyTimer)
      flyTimer = setTimeout(function () { showFlyout(sec) }, 90)
    })
    row.addEventListener("pointerleave", function () {
      if (!side.classList.contains("is-collapsed")) return
      scheduleHideFlyout()
    })
    row.addEventListener("click", function (e) {
      if (!side.classList.contains("is-collapsed")) return
      if (e.target.closest(".nav-chev")) return
      e.preventDefault()
      if (flyOwner === sec && flyout && flyout.classList.contains("is-open")) hideFlyout()
      else showFlyout(sec)
    })
  }

  /**
   * 叶子模块（没有二级的分组）在收起态只出轻提示，不拦截点击 —— 直接跳转。
   * 键盘 focusin / focusout 由 side 上的统一监听负责，这里只管指针，避免双份提示。
   */
  function bindLeafRow (row) {
    row.addEventListener("pointerenter", function () {
      if (!side.classList.contains("is-collapsed")) return
      showTip(row)
    })
    row.addEventListener("pointerleave", function () {
      if (!side.classList.contains("is-collapsed")) return
      scheduleHideTip()
    })
  }

  function bindGlobal () {
    // 拖拽落定后的那一次 click 属于误触，capture 阶段拦掉，再交还后续事件
    document.addEventListener("click", function (e) {
      if (suppressClick) {
        e.preventDefault()
        e.stopPropagation()
        suppressClick = false
        return
      }
      if (flyout && flyout.classList.contains("is-open") &&
          !flyout.contains(e.target) && !side.contains(e.target)) {
        hideFlyout()
      }
    }, true)

    document.addEventListener("keydown", function (e) {
      if (e.key !== "Escape") return
      hideFlyout()
      hideTip()
    })

    var lastW = window.innerWidth
    window.addEventListener("resize", function () {
      if (rafSync) return
      rafSync = requestAnimationFrame(function () {
        rafSync = 0
        if (window.innerWidth !== lastW) {
          lastW = window.innerWidth
          syncIndicator()
        }
      })
    })

    if (typeof ResizeObserver === "function") {
      var ro = new ResizeObserver(function () { if (!rafSync) syncIndicator() })
      ro.observe(side)
    }
  }

  /**
   * 全局监听只绑一次。
   * 窄屏冷启动时 boot 早退，bindGlobal 从未执行；之后拖宽到 >860px 由 mq 回调补跑，
   * 反复跨越断点时若不挡住第二次，同一个 click / keydown / resize 回调会被叠加多份。
   * teardown() 不摘这些监听（它们自己判空，保留更省事），所以靠这个标记守住幂等。
   */
  function ensureGlobal () {
    if (globalBound) return
    globalBound = true
    bindGlobal()
  }

  /* ------------------------------------------------------------ 装配 */

  /** 在品牌区塞一个折叠按钮；点击时翻转折叠状态 */
  function bindBrand () {
    var brand = side.querySelector(".app-brand")
    if (!brand) return
    brand.classList.add("sb-brand")

    toggleBtn = document.createElement("button")
    toggleBtn.type = "button"
    toggleBtn.className = "sb-toggle"
    toggleBtn.setAttribute("aria-expanded", "true")
    toggleBtn.setAttribute("aria-label", "收起侧边栏")
    toggleBtn.innerHTML =
      '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<rect x="3.2" y="4.4" width="17.6" height="15.2" rx="2.6"/>' +
      '<path d="M9.2 4.4v15.2"/>' +
      '<path class="sb-arrow" d="M15.8 9.4 13.2 12l2.6 2.6"/></svg>'
    toggleBtn.addEventListener("click", function () { setCollapsed(!state.collapsed) })
    brand.appendChild(toggleBtn)
  }

  function enhance () {
    if (side.dataset.sb === "1") return
    side.dataset.sb = "1"
    originalHTML = side.innerHTML
    originalClass = side.className

    side.classList.add("app-side--enh")
    shell = side.closest(".app-shell")
    if (shell) shell.classList.add("app-shell--sb")

    bindBrand()

    Array.prototype.forEach.call(Array.prototype.slice.call(side.querySelectorAll(".app-nav")), enhanceNav)

    bindResizer()

    // side 上的三个监听与全局监听同理：每跨一次 860px 边界都会重跑 enhance()，
    // 而 teardown() 只还原 innerHTML / className，side 始终是同一个节点，监听会跟着留下，
    // 一次 Alt+↑ 就会移动 N 格、落盘 N 次。所以同样用标记守住幂等，只挂一次；
    // 回调自身都判空，teardown 之后留着是安全的，也就没必要再写一套 removeEventListener。
    if (!sideBound) {
      sideBound = true
      side.addEventListener("keydown", onRowKeydown)
      side.addEventListener("focusin", function (e) {
        if (!side.classList.contains("is-collapsed")) return
        var row = e.target.closest && e.target.closest(".nav-row")
        if (!row) return
        if (row.classList.contains("nav-row--parent")) showFlyout(row.closest(".nav-sec"))
        else showTip(row)
      })
      side.addEventListener("focusout", function () {
        if (!side.classList.contains("is-collapsed")) return
        scheduleHideFlyout()
        scheduleHideTip()
      })
    }

    setRail(state.collapsed ? RAIL : (state.width || W_DEFAULT))
    side.classList.toggle("is-collapsed", state.collapsed)
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", String(!state.collapsed))
      toggleBtn.setAttribute("aria-label", state.collapsed ? "展开侧边栏" : "收起侧边栏")
    }

    if (window.UpupNav && window.UpupNav.highlight) window.UpupNav.highlight()
    initOpenStates()
    syncIndicator()
  }

  function teardown () {
    if (!side) return
    // 先清掉悬停定时器与浮层拥有者，再移除 DOM，避免残留回调操作已卸载的节点
    clearTimeout(flyTimer)
    clearTimeout(tipTimer)
    flyOwner = null
    if (flyout) flyout.classList.remove("is-open")
    if (tip) tip.classList.remove("is-open")
    side.innerHTML = originalHTML
    side.className = originalClass
    delete side.dataset.sb
    if (shell) {
      shell.classList.remove("app-shell--sb")
      shell.style.removeProperty("--side-w")
    }
    if (flyout) { flyout.remove(); flyout = null }
    if (tip) { tip.remove(); tip = null }
    document.body.classList.remove("sb-resizing", "sb-dragging")
    toggleBtn = null
    if (window.UpupNav && window.UpupNav.highlight) window.UpupNav.highlight()
  }

  function boot () {
    side = document.querySelector(".app-side")
    if (!side) return
    if (!side.querySelector(".app-nav")) return // study / wiki 自有一套侧栏，不接管

    // 先注册视口监听：窄屏冷启动时也要能收到「转宽」事件，再决定是否增强
    var mq = window.matchMedia ? window.matchMedia(MOBILE) : null
    if (mq) {
      var onChange = function (e) {
        if (e.matches) teardown()
        else { side.dataset.sb = ""; enhance(); ensureGlobal() }
      }
      if (mq.addEventListener) mq.addEventListener("change", onChange)
      else if (mq.addListener) mq.addListener(onChange)
    }

    if (mq && mq.matches) return
    enhance()
    ensureGlobal()
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot)
    } else {
      boot()
    }
  }
})()
