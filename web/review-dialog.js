/* 复核对话共享状态机：范围签发、草稿轮换、更正选择、执行与取消。
 *
 * 只走新复核接口（/api/agent/dialog 的 execution_target=review_workflow、
 * /api/agent/review-runs），不把回复文字当授权，也不在业务端提前算影响。
 * 其余问答继续使用原有接口，不受本文件影响。
 */
(function (global) {
  "use strict";

  function create(options) {
    const opts = options || {};
    const sessionId = opts.sessionId || ("review-" + Math.random().toString(16).slice(2, 10));
    const state = {
      flowId: null, draftId: null, scopeRef: null, scope: null,
      changeId: null, executionRef: null, executionId: null,
      phase: "idle", round: 0, busy: false, result: null,
      clarify: null, error: null, events: [],
    };
    const listeners = new Set();

    function emit() {
      listeners.forEach((fn) => {
        try { fn(snapshot()); } catch (err) { /* 渲染失败不阻断状态机 */ }
      });
    }

    function snapshot() {
      return JSON.parse(JSON.stringify({
        flowId: state.flowId, draftId: state.draftId, scopeRef: state.scopeRef,
        scope: state.scope, changeId: state.changeId,
        executionRef: state.executionRef, executionId: state.executionId,
        phase: state.phase, round: state.round, busy: state.busy,
        result: state.result, clarify: state.clarify, error: state.error,
        events: state.events,
      }));
    }

    function note(stage, detail) {
      state.events.push({ stage: stage, detail: detail || null, at: new Date().toISOString() });
    }

    async function api(path, body) {
      const response = await fetch(path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      const text = await response.text();
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch (err) { data = { raw: text }; }
      if (!response.ok) {
        const message = (data && (data.detail || data.message)) || ("HTTP " + response.status);
        const error = new Error(message);
        error.status = response.status;
        throw error;
      }
      return data;
    }

    async function issueScope(selection) {
      const data = await api("/api/agent/scope", {
        region: selection.region || "yantai",
        run_id: selection.runId || null,
        event_ids: selection.eventIds || [],
      });
      state.scopeRef = data.scope_ref;
      state.scope = data.scope || null;
      note("scope", { digest: (data.scope || {}).scope_digest });
      return data;
    }

    /** 首轮：缺范围先追问；后端按已核验范围返回可选更正。 */
    async function start(message) {
      state.busy = true; state.error = null; state.round = 1;
      note("ask", { message: message });
      try {
        const data = await api("/api/agent/dialog", {
          message: message,
          session_id: sessionId,
          execution_target: "review_workflow",
          scope_ref: state.scopeRef,
          flow_id: state.flowId,
        });
        state.flowId = data.flow_id || state.flowId;
        state.draftId = data.draft_id || state.draftId;
        state.clarify = data.clarify || null;
        state.phase = data.ready_to_run ? "ready" : (data.clarify ? "clarify" : "answered");
        state.executionRef = data.execution_ref || state.executionRef;
        state.changeId = data.change_id || state.changeId;
        note("intent", { action: data.action, clarify: data.clarify || null });
        return data;
      } catch (err) {
        state.error = err.message; state.phase = "failed"; throw err;
      } finally { state.busy = false; emit(); }
    }

    /** 续轮：选择更正或补充信息；范围引用必须仍然有效。 */
    async function reply(message, changeRef) {
      if (!state.draftId) throw new Error("没有可续用的澄清草稿，请重新开始");
      state.busy = true; state.error = null; state.round += 1;
      note("reply", { message: message, change_ref: changeRef || null });
      try {
        const data = await api("/api/agent/dialog", {
          message: message,
          session_id: sessionId,
          draft_id: state.draftId,
          scope_ref: state.scopeRef,
          change_ref: changeRef || null,
          execution_target: "review_workflow",
          flow_id: state.flowId,
        });
        state.flowId = data.flow_id || state.flowId;
        state.draftId = data.draft_id || (data.clarify ? state.draftId : null);
        state.clarify = data.clarify || null;
        state.phase = data.ready_to_run ? "ready" : (data.clarify ? "clarify" : "answered");
        state.executionRef = data.execution_ref || state.executionRef;
        state.changeId = data.change_id || state.changeId;
        note("intent", { action: data.action, change_id: state.changeId });
        return data;
      } catch (err) {
        state.error = err.message; state.phase = "failed"; throw err;
      } finally { state.busy = false; emit(); }
    }

    async function run(idempotencyKey) {
      if (!state.executionRef) throw new Error("尚未准备执行，请先核清范围与更正");
      state.busy = true; state.error = null; state.phase = "running";
      note("submit", { execution_ref: state.executionRef });
      try {
        const data = await api("/api/agent/review-runs", {
          execution_ref: state.executionRef,
          idempotency_key: idempotencyKey || ("idem-" + Date.now().toString(36)),
        });
        state.executionId = data.execution_id;
        emit();
        return await poll();
      } catch (err) {
        state.error = err.message; state.phase = "failed"; throw err;
      } finally { state.busy = false; emit(); }
    }

    async function poll() {
      if (!state.executionId) throw new Error("没有执行号");
      const delays = [0, 120, 250, 400, 700, 1000, 1500, 2000, 3000];
      let lastError = null;
      for (const delay of delays) {
        if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
        const response = await fetch(
          "/api/agent/review-runs/" + encodeURIComponent(state.executionId),
          { credentials: "same-origin" });
        if (response.status === 401 || response.status === 403) {
          const error = new Error(response.status === 401
            ? "登录或权限已失效，旧执行结果不可继续使用" : "当前角色无权读取该执行");
          error.status = response.status;
          state.error = error.message; state.phase = "failed"; emit();
          throw error;
        }
        if (!response.ok) {
          lastError = new Error("执行状态读取失败 HTTP " + response.status);
          lastError.status = response.status;
          continue;
        }
        const data = await response.json();
        const remote = String(data.state || "");
        state.phase = remote === "completed" ? "completed"
          : remote === "failed" ? "failed"
          : (remote === "cancelled" || remote === "stopped") ? "cancelled"
          : "running";
        if (data.result) state.result = data.result;
        if (data.error) state.error = data.error.message || String(data.error);
        note("run", { state: remote, stage: data.stage });
        emit();
        if (state.phase !== "running") return data;
      }
      // 超时不是成功：保留失败环节，页面不得据空结果给出沿用或零值。
      const error = new Error(lastError
        ? ("执行状态读取超时：" + lastError.message)
        : "执行状态读取超时，未取得可核对的最终结果");
      error.status = lastError ? lastError.status : 0;
      state.error = error.message; state.phase = "failed"; emit();
      throw error;
    }

    async function cancel() {
      if (!state.executionId) { state.phase = "idle"; emit(); return null; }
      const data = await api("/api/agent/review-runs/" +
        encodeURIComponent(state.executionId) + "/cancel", {});
      state.phase = "cancelled";
      note("cancel", { execution_id: state.executionId });
      emit();
      return data;
    }

    async function observation() {
      if (!state.executionId) return null;
      const response = await fetch("/api/agent/review-runs/" +
        encodeURIComponent(state.executionId) + "/observation",
        { credentials: "same-origin" });
      if (!response.ok) return null;
      return response.json();
    }

    function reset() {
      state.flowId = null; state.draftId = null; state.scopeRef = null;
      state.scope = null; state.changeId = null; state.executionRef = null;
      state.executionId = null; state.phase = "idle"; state.round = 0;
      state.result = null; state.clarify = null; state.error = null;
      state.events = [];
      emit();
    }

    return {
      state: state, snapshot: snapshot, subscribe: function (fn) {
        listeners.add(fn); fn(snapshot()); return function () { listeners.delete(fn); };
      },
      issueScope: issueScope, start: start, reply: reply, run: run,
      poll: poll, cancel: cancel, observation: observation, reset: reset,
      sessionId: sessionId,
    };
  }

  const api = { create: create, version: "review-dialog.v1" };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  global.ReviewDialog = api;
})(typeof window !== "undefined" ? window : globalThis);
