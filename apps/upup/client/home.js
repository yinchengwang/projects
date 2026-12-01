"use strict"
/**
 * home.js —— 首页导航会话状态
 *
 * 已登录时把「登录」切成「退出登录」；退出时销毁远端实例（含镜像清理）
 * 再调 /api/logout，回到 localStorage 模式。
 * 会话探测统一由 session.js 负责（带超时兜底）。
 */
(function () {
  "use strict"
  if (!window.UPUP_SESSION) return
  const link = document.querySelector("#nav-login")
  if (!link) return

  window.UPUP_SESSION.ready.then(function (loggedIn) {
    if (!loggedIn) return
    link.textContent = "退出登录"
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
