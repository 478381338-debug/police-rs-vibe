/* 统一演示会话辅助模块：仅在显式启用本地隔离演示（demo_mode=true）时引导最低必要权限 reviewer 会话。
 * 生产鉴权边界保持不变：未开启 demo_mode 且未登录时，不自动建立会话，仅提示前往登录。
 */
(function (global) {
  "use strict";

  var cachedUser = null;
  var inflight = null;
  var attemptedAutoLogin = false;

  async function fetchJson(url, opts) {
    var response = await fetch(url, Object.assign({ credentials: "same-origin" }, opts || {}));
    var data = null;
    try { data = await response.json(); } catch (_) { data = null; }
    return { ok: response.ok, status: response.status, data: data };
  }

  async function getMe() {
    var res = await fetchJson("/api/auth/me");
    if (!res.ok || !res.data) {
      return { authenticated: false, user: null, demo_mode: false, error: "HTTP " + res.status };
    }
    if (res.data.authenticated && res.data.user) {
      cachedUser = res.data.user;
    }
    return res.data;
  }

  async function ensureSession(options) {
    var opts = options || {};
    var allowRetry = !!opts.force;
    if (cachedUser && !allowRetry) return { ok: true, user: cachedUser, autoLoggedIn: false };
    if (inflight && !allowRetry) return inflight;

    inflight = (async function () {
      var me = await getMe();
      if (me && me.authenticated && me.user) {
        return { ok: true, user: me.user, demo_mode: !!me.demo_mode, autoLoggedIn: false };
      }
      if (!me || !me.demo_mode) {
        return {
          ok: false,
          user: null,
          demo_mode: false,
          reason: "auth_required",
          message: "当前未登录（非演示模式），请前往工作台登录后返回原页面。"
        };
      }
      if (attemptedAutoLogin && !allowRetry) {
        return {
          ok: false,
          user: null,
          demo_mode: true,
          reason: "auto_login_exhausted",
          message: "演示会话已失效，请刷新页面或前往工作台重新选择身份。"
        };
      }
      attemptedAutoLogin = true;
      var loginRes = await fetchJson("/api/auth/gate-login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({})
      });
      if (loginRes.ok && loginRes.data && loginRes.data.user) {
        cachedUser = loginRes.data.user;
        return { ok: true, user: cachedUser, demo_mode: true, autoLoggedIn: true };
      }
      return {
        ok: false,
        user: null,
        demo_mode: true,
        reason: "login_failed",
        status: loginRes.status,
        message: (loginRes.data && loginRes.data.detail) || ("无法建立演示会话（HTTP " + loginRes.status + "）")
      };
    })();

    try {
      return await inflight;
    } finally {
      inflight = null;
    }
  }

  function clearCache() {
    cachedUser = null;
  }

  function loginUrl() {
    var next = encodeURIComponent(global.location.pathname + global.location.search);
    return "/workspace?next=" + next;
  }

  global.DemoSession = {
    getMe: getMe,
    ensureSession: ensureSession,
    clearCache: clearCache,
    loginUrl: loginUrl,
    currentUser: function () { return cachedUser; }
  };
})(window);
