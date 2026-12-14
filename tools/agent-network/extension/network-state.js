/* Browser-network evidence for ChatGPT generation.
   Observes request metadata only. Never reads headers or bodies. */
(() => {
  const CHAT_PATHS = new Set([
    '/backend-api/f/conversation',
    '/backend-api/conversation',
  ]);

  function completionRequest(details) {
    if (!Number.isInteger(details.tabId) || details.tabId < 0 ||
        details.method !== 'POST') return false;
    try {
      const u = new URL(details.url);
      return u.protocol === 'https:' && u.hostname === 'chatgpt.com' &&
        CHAT_PATHS.has(u.pathname.replace(/\/$/, ''));
    } catch {
      return false;
    }
  }

  // webRequest exposes status, not the response JSON. Be conservative only
  // for the exact ChatGPT completion endpoint (never uploads or prepare).
  function conversationLimitResponse(details) {
    return completionRequest(details) && details.statusCode === 413;
  }

  class TrafficTracker {
    constructor(options = {}) {
      this.active = new Map();
      this.endedAt = new Map();
      this.startedAt = new Map();
      this.idleEvidence = new Map();
      this.settleMs = options.settleMs ?? 1600;
      this.staleMs = options.staleMs ?? 10 * 60_000;
      this.recoveryMs = options.recoveryMs ?? 60_000;
      this.maxProbeGapMs = options.maxProbeGapMs ?? 45_000;
      this.maxProbeAgeMs = options.maxProbeAgeMs ?? 5000;
    }
    started(details, at = Date.now()) {
      if (!completionRequest(details)) return false;
      if (!this.active.has(details.tabId)) this.active.set(details.tabId, new Map());
      this.active.get(details.tabId).set(details.requestId, at);
      this.startedAt.set(details.tabId, at);
      this.idleEvidence.delete(details.tabId);
      return true;
    }
    finished(details, at = Date.now()) {
      if (!completionRequest(details)) return false;
      const requests = this.active.get(details.tabId);
      if (requests) {
        requests.delete(details.requestId);
        if (!requests.size) this.active.delete(details.tabId);
      }
      this.endedAt.set(details.tabId, at);
      this.idleEvidence.delete(details.tabId);
      return true;
    }
    lastStarted(tabId) { return this.startedAt.get(tabId) ?? -Infinity; }
    clear(tabId) {
      this.active.delete(tabId);
      this.endedAt.delete(tabId);
      this.startedAt.delete(tabId);
      this.idleEvidence.delete(tabId);
    }
    // A lost completion event must not veto PUSH forever. Only all-stale
    // requests, followed by sustained positive idle-composer observations,
    // can be forgotten. A timeout alone or absence of a stop button is not
    // enough. Keep lastStarted: it is also submission/deduplication evidence.
    // The DOM was sampled somewhere in [at, receivedAt]. Count elapsed
    // evidence from the latest possible first sample to the earliest possible
    // final sample, and bound gaps using the opposite conservative endpoints.
    observeIdle(tabId, dom, at = Date.now(), receivedAt = at) {
      if (!Number.isFinite(at) || !Number.isFinite(receivedAt) ||
          receivedAt < at || receivedAt - at > this.maxProbeAgeMs ||
          this.snapshot(tabId, at).phase !== 'unknown' ||
          dom?.ok !== true || dom.state !== 'idle' || dom.idleReady !== true ||
          !dom.url || !Number.isFinite(dom.composerActivityAt)) {
        this.idleEvidence.delete(tabId);
        return false;
      }
      const old = this.idleEvidence.get(tabId);
      if (!old || old.url !== dom.url || old.activity !== dom.composerActivityAt ||
          at < old.last || receivedAt - old.last > this.maxProbeGapMs) {
        this.idleEvidence.set(tabId, {since: receivedAt, last: at, url: dom.url,
          activity: dom.composerActivityAt});
        return false;
      }
      old.last = at;
      if (at - old.since < this.recoveryMs) return false;
      this.active.delete(tabId);
      this.idleEvidence.delete(tabId);
      return true;
    }
    snapshot(tabId, at = Date.now()) {
      const requests = this.active.get(tabId);
      const activeCount = requests?.size ?? 0;
      if (activeCount) {
        const newest = Math.max(...requests.values());
        return {
          phase: at - newest > this.staleMs ? 'unknown' : 'running',
          activeRequests: activeCount,
        };
      }
      const elapsed = at - (this.endedAt.get(tabId) ?? -Infinity);
      return {
        phase: elapsed >= 0 && elapsed < this.settleMs ? 'settling' : 'idle',
        activeRequests: 0,
      };
    }
  }

  function combineState(domState, network) {
    if (domState === 'exhausted') return {state:'exhausted', reason:'conversation_too_large'};
    // Network activity takes precedence over a missing or stale DOM spinner.
    if (network.phase === 'running' || network.phase === 'settling') {
      return { state: 'busy', reason: 'network ' + network.phase };
    }
    if (network.phase === 'unknown') {
      return { state: 'unknown', reason: 'stale network completion request' };
    }
    return {
      state: ['busy', 'idle', 'draft'].includes(domState) ? domState : 'unknown',
      reason: 'DOM with no active network completion request',
    };
  }

  const api = { completionRequest, conversationLimitResponse, TrafficTracker, combineState };
  globalThis.AgentNetworkTraffic = api;
  if (typeof module !== 'undefined') module.exports = api;
})();
