"use strict"
/**
 * home.js —— 首页导航会话状态
 *
 * 已登录时把「登录」切成「退出登录」；退出时销毁远端实例（含镜像清理）
 * 再调 /api/logout，回到 localStorage 模式。
 * 会话探测统一由 session.js 负责（带超时兜底）。
 * 另外读取登录页因 hydrate 失败写入的 sessionStorage 提示，展示后清除。
 */
(function () {
  "use strict"

  // 登录页在云端数据加载失败、但仍回首页时留下的提示；读完即清，避免下次重复出现。
  try {
    const hint = sessionStorage.getItem("upup:login-hint")
    if (hint) {
      sessionStorage.removeItem("upup:login-hint")
      const box = document.createElement("p")
      box.className = "reason"
      box.textContent = hint
      const hero = document.querySelector(".hero")
      if (hero) hero.appendChild(box)
    }
  } catch (e) {}

  if (!window.UPUP_SESSION) return
  const link = document.querySelector("#nav-login")
  if (!link) return

  window.UPUP_SESSION.ready.then(function (loggedIn) {
    if (!loggedIn) return
    // sidebar.js 会把文字包进 .nav-label，直接改 textContent 会把图标一起冲掉
    const label = link.querySelector(".nav-label")
    if (label) label.textContent = "退出登录"
    else link.textContent = "退出登录"
    link.href = "#logout"
    link.addEventListener("click", function (event) {
      event.preventDefault()
      window.UPUP_SESSION.disableRemoteStorage()
      fetch("/api/logout", { method: "POST", credentials: "same-origin" }).then(function () {
        location.href = "/"
      }, function () {
        // 请求失败也回首页：本地会话状态已经清掉，不会让旧实例继续写镜像。
        location.href = "/"
      })
    })
  })
})()
