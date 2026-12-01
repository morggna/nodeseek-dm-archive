// ==UserScript==
// @name         NodeSeek 私信全量自动归档与历史检索
// @namespace    https://www.nodeseek.com/
// @version      1.1.1
// @description  自动增量同步 NodeSeek 全部私信到自建归档库，在私信页通过封闭 Shadow DOM 嵌入完整历史搜索面板，支持手动输入 UID 一键回补被挤出前 10 的旧对话
// @author       nodeseek-dm-archive
// @match        https://www.nodeseek.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_getValue
// @grant        GM_setValue
// @grant        GM_registerMenuCommand
// @grant        GM_addStyle
// @connect      __ARCHIVE_CONNECT_HOST__
// @connect      127.0.0.1
// @connect      localhost
// @connect      www.nodeseek.com
// ==/UserScript==

(function () {
  "use strict";

  const SITE_ID = "ns";
  const NS_API_BASE = "https://www.nodeseek.com/api";
  const SYSTEM_NOTIFY_UID = 5230;
  const REQUEST_DELAY_MS = 1500;
  const RATE_LIMIT_COOLDOWN_MS = 15 * 60 * 1000;
  const UPLOAD_CHUNK_SIZE = 400;

  // 以下两项通过归档服务端短效授权下载自动预填，仅驻留在脚本私有闭包内，绝不写入页面 DOM
  const BUILTIN_API_BASE = "__ARCHIVE_API_BASE__";
  const BUILTIN_TOKEN = "__ARCHIVE_TOKEN__";

  const STORE_KEYS = {
    apiBase: "nsdma_api_base",
    token: "nsdma_token",
    ownerUid: "nsdma_owner_uid",
    ownerName: "nsdma_owner_name",
    manualOwnerUid: "nsdma_manual_owner_uid",
    autoSyncMinutes: "nsdma_auto_sync_minutes",
    lastAutoSyncAt: "nsdma_last_auto_sync_at",
    rateLimitUntil: "nsdma_rate_limit_until",
  };

  function getConfig() {
    const savedBase = GM_getValue(STORE_KEYS.apiBase, "");
    const savedToken = GM_getValue(STORE_KEYS.token, "");
    const fallbackBase = BUILTIN_API_BASE.startsWith("__") ? "http://127.0.0.1:8790" : BUILTIN_API_BASE;
    const fallbackToken = BUILTIN_TOKEN.startsWith("__") ? "" : BUILTIN_TOKEN;
    return {
      apiBase: (savedBase || fallbackBase).replace(/\/+$/, ""),
      token: savedToken || fallbackToken,
      cachedOwnerUid: Number(GM_getValue(STORE_KEYS.ownerUid, 0)) || 0,
      cachedOwnerName: String(GM_getValue(STORE_KEYS.ownerName, "") || ""),
      manualOwnerUid: Number(GM_getValue(STORE_KEYS.manualOwnerUid, 0)) || 0,
      autoSyncMinutes: Math.max(1, Number(GM_getValue(STORE_KEYS.autoSyncMinutes, 10)) || 10),
    };
  }

  function saveConfig(patch) {
    if (patch.apiBase !== undefined) GM_setValue(STORE_KEYS.apiBase, String(patch.apiBase).trim().replace(/\/+$/, ""));
    if (patch.token !== undefined) GM_setValue(STORE_KEYS.token, String(patch.token).trim());
    if (patch.ownerUid !== undefined) GM_setValue(STORE_KEYS.ownerUid, Number(patch.ownerUid) || 0);
    if (patch.ownerName !== undefined) GM_setValue(STORE_KEYS.ownerName, String(patch.ownerName || "").trim());
    if (patch.manualOwnerUid !== undefined) GM_setValue(STORE_KEYS.manualOwnerUid, Number(patch.manualOwnerUid) || 0);
    if (patch.autoSyncMinutes !== undefined) {
      GM_setValue(STORE_KEYS.autoSyncMinutes, Math.max(1, Number(patch.autoSyncMinutes) || 10));
    }
  }

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function renderMessageText(text, highlight) {
    let safe = escapeHtml(text || "");
    safe = safe.replace(/(https?:\/\/[^\s<>"']+)/g, (url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    if (highlight) {
      const escapedQ = highlight.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const re = new RegExp(`(${escapedQ})`, "gi");
      safe = safe.replace(/(<[^>]+>)|([^<]+)/g, (_, tag, txt) => tag || txt.replace(re, "<mark>$1</mark>"));
    }
    return safe;
  }

  function parseUidsInput(raw) {
    const text = String(raw || "").trim();
    if (!text) return [];
    const uids = [];
    const seen = new Set();

    const addUid = (n) => {
      const id = Number(n);
      if (Number.isInteger(id) && id > 0 && !seen.has(id)) {
        seen.add(id);
        uids.push(id);
      }
    };

    const tokens = text.split(/[\s,，;；]+/).filter(Boolean);
    for (const token of tokens) {
      if (/^\d+$/.test(token)) {
        addUid(token);
        continue;
      }
      const mSpace = token.match(/\/space\/(\d+)/i);
      if (mSpace) {
        addUid(mSpace[1]);
        continue;
      }
      const mTalk = token.match(/[?&]to=(\d+)/i);
      if (mTalk) {
        addUid(mTalk[1]);
        continue;
      }
      const mWith = token.match(/\/with\/(\d+)/i);
      if (mWith) {
        addUid(mWith[1]);
      }
    }
    return uids;
  }

  // ==================== NodeSeek 同源只读请求（统一频控冷却） ====================

  function isRateLimited() {
    const until = Number(GM_getValue(STORE_KEYS.rateLimitUntil, 0)) || 0;
    return Date.now() < until;
  }

  async function nsGetJson(path) {
    if (isRateLimited()) {
      const remainMin = Math.max(1, Math.ceil((Number(GM_getValue(STORE_KEYS.rateLimitUntil, 0)) - Date.now()) / 60000));
      const err = new Error(`处于 NodeSeek 频控冷却期（剩余约 ${remainMin} 分钟），已自动暂停请求`);
      err.code = "RATE_LIMIT";
      throw err;
    }

    const res = await fetch(`${NS_API_BASE}${path}`, {
      method: "GET",
      credentials: "include",
      headers: {
        Accept: "application/json",
      },
    });
    if (res.status === 403 || res.status === 429) {
      GM_setValue(STORE_KEYS.rateLimitUntil, Date.now() + RATE_LIMIT_COOLDOWN_MS);
      const err = new Error(`NodeSeek 限流或拦截 (HTTP ${res.status})，已进入 15 分钟冷却`);
      err.code = "RATE_LIMIT";
      err.status = res.status;
      throw err;
    }
    if (!res.ok) {
      const err = new Error(`NodeSeek 请求失败 (HTTP ${res.status})`);
      err.status = res.status;
      throw err;
    }
    const data = await res.json();
    if (data && data.status === 404 && String(data.message || "").toUpperCase().includes("USER NOT FOUND")) {
      const err = new Error("NodeSeek 未登录");
      err.code = "NOT_LOGGED_IN";
      throw err;
    }
    return data;
  }

  function extractOwnerFromDom(doc) {
    try {
      const tempScript = doc.querySelector("script#temp-data");
      if (tempScript && tempScript.textContent) {
        const raw = tempScript.textContent.trim();
        let jsonStr = raw;
        if (!raw.startsWith("{")) {
          try {
            jsonStr = atob(raw);
          } catch (_) {
            jsonStr = raw;
          }
        }
        const parsed = JSON.parse(jsonStr);
        const user = parsed?.user || parsed?.member || parsed?.currentUser;
        if (user && Number(user.member_id || user.id) > 0) {
          return {
            uid: Number(user.member_id || user.id),
            name: String(user.member_name || user.username || ""),
          };
        }
      }
    } catch (_) {}

    const selectors = [
      ".user-head a[href^='/space/']",
      ".user-card a[href^='/space/']",
      "#nsk-right-panel-container .user-info a[href^='/space/']",
      "header a[href^='/space/']",
      ".nsk-head a[href^='/space/']",
    ];
    for (const sel of selectors) {
      const link = doc.querySelector(sel);
      if (!link) continue;
      const m = (link.getAttribute("href") || "").match(/\/space\/(\d+)/);
      if (m) {
        return { uid: Number(m[1]), name: (link.textContent || "").trim() };
      }
    }
    return null;
  }

  function inferOwnerFromMessageList(msgArray) {
    if (!Array.isArray(msgArray) || msgArray.length < 2) return 0;
    const freq = new Map();
    const pairs = [];
    for (const m of msgArray) {
      const s = Number(m?.sender_id || 0);
      const r = Number(m?.receiver_id || 0);
      if (s > 0 && r > 0 && s !== r) {
        pairs.push([s, r]);
        freq.set(s, (freq.get(s) || 0) + 1);
        freq.set(r, (freq.get(r) || 0) + 1);
      }
    }
    if (pairs.length < 2) return 0;
    const candidates = [...freq.entries()].filter(([, cnt]) => cnt === pairs.length);
    if (candidates.length === 1) {
      return candidates[0][0];
    }
    return 0;
  }

  function inferOwnerFromThread(peerUid, msgArray) {
    if (!Array.isArray(msgArray) || !msgArray.length) return 0;
    const otherUids = new Set();
    for (const m of msgArray) {
      const s = Number(m?.sender_id || 0);
      const r = Number(m?.receiver_id || 0);
      if (s > 0 && s !== peerUid) otherUids.add(s);
      if (r > 0 && r !== peerUid) otherUids.add(r);
    }
    if (otherUids.size === 1) return [...otherUids][0];
    return 0;
  }

  // 每次优先实时核验当前登录账号，避免切换 NodeSeek 账号后沿用旧缓存 UID 导致跨账号错归档
  let sessionVerifiedIdentity = null;

  async function resolveOwnerIdentity({ listItems = null, peerUid = 0, threadMsgs = null, forceRefresh = false } = {}) {
    const cfg = getConfig();

    // 1. 优先读取当前页面 DOM 登录态（零请求，立即感知账号切换）
    const fromDom = extractOwnerFromDom(document);
    if (fromDom && fromDom.uid > 0) {
      sessionVerifiedIdentity = fromDom;
      saveConfig({ ownerUid: fromDom.uid, ownerName: fromDom.name });
      return fromDom;
    }

    // 2. 从当前会话消息反推真实参与方（若与旧缓存不一致，以实时消息为准）
    if (peerUid > 0 && Array.isArray(threadMsgs) && threadMsgs.length > 0) {
      const fromThread = inferOwnerFromThread(peerUid, threadMsgs);
      if (fromThread > 0) {
        sessionVerifiedIdentity = { uid: fromThread, name: fromThread === cfg.cachedOwnerUid ? cfg.cachedOwnerName : "" };
        saveConfig({ ownerUid: fromThread, ownerName: sessionVerifiedIdentity.name });
        return sessionVerifiedIdentity;
      }
    }

    // 3. 从私信列表交集推断（纯只读）
    if (Array.isArray(listItems) && listItems.length >= 2) {
      const inferred = inferOwnerFromMessageList(listItems);
      if (inferred > 0) {
        sessionVerifiedIdentity = { uid: inferred, name: inferred === cfg.cachedOwnerUid ? cfg.cachedOwnerName : "" };
        saveConfig({ ownerUid: inferred, ownerName: sessionVerifiedIdentity.name });
        return sessionVerifiedIdentity;
      }
    }

    // 4. 当前页面生命周期内已核验过身份时复用
    if (!forceRefresh && sessionVerifiedIdentity && sessionVerifiedIdentity.uid > 0) {
      return sessionVerifiedIdentity;
    }

    // 5. 拉取首页 HTML 核验当前登录态（不信任跨页面旧缓存）
    try {
      const res = await fetch("https://www.nodeseek.com/", { credentials: "include" });
      if (res.ok) {
        const html = await res.text();
        const doc = new DOMParser().parseFromString(html, "text/html");
        const parsed = extractOwnerFromDom(doc);
        if (parsed && parsed.uid > 0) {
          sessionVerifiedIdentity = parsed;
          saveConfig({ ownerUid: parsed.uid, ownerName: parsed.name });
          return parsed;
        }
      }
    } catch (_) {}

    // 6. 读取系统通知会话（纯只读，绝不发送任何测试消息）
    try {
      const sys = await nsGetJson(`/notification/message/with/${SYSTEM_NOTIFY_UID}`);
      if (sys?.success && Array.isArray(sys.msgArray)) {
        const inferred = inferOwnerFromThread(SYSTEM_NOTIFY_UID, sys.msgArray);
        if (inferred > 0) {
          sessionVerifiedIdentity = { uid: inferred, name: "" };
          saveConfig({ ownerUid: inferred });
          return sessionVerifiedIdentity;
        }
      }
    } catch (_) {}

    // 7. 兜底使用用户通过油猴菜单手动指定的 UID
    if (cfg.manualOwnerUid > 0) {
      return { uid: cfg.manualOwnerUid, name: "" };
    }

    throw new Error("无法核验当前 NodeSeek 登录 UID，请刷新页面或通过油猴菜单手动指定 UID");
  }

  // ==================== Home 归档后端请求 (GM_xmlhttpRequest) ====================

  function archiveRequest(method, path, body = null) {
    const cfg = getConfig();
    if (!cfg.apiBase) {
      return Promise.reject(new Error("未配置归档服务地址"));
    }
    const headers = {
      Accept: "application/json",
    };
    if (cfg.token) {
      headers["X-Archive-Token"] = cfg.token;
    }
    if (body !== null) {
      headers["Content-Type"] = "application/json";
    }

    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url: `${cfg.apiBase}${path}`,
        headers,
        data: body !== null ? JSON.stringify(body) : undefined,
        timeout: 20000,
        onload(resp) {
          if (resp.status === 401) {
            reject(new Error("归档服务 Token 无效或未配置 (HTTP 401)"));
            return;
          }
          if (resp.status === 403) {
            reject(new Error("归档服务拒绝访问 (HTTP 403，请检查反代或访问白名单策略)"));
            return;
          }
          let parsed = null;
          try {
            parsed = JSON.parse(resp.responseText || "{}");
          } catch (_) {
            if (resp.status >= 200 && resp.status < 300) {
              resolve(resp.responseText);
              return;
            }
            reject(new Error(`归档服务响应异常 (HTTP ${resp.status})`));
            return;
          }
          if (resp.status < 200 || resp.status >= 300) {
            reject(new Error(parsed?.error || `归档服务错误 (HTTP ${resp.status})`));
            return;
          }
          resolve(parsed);
        },
        onerror() {
          reject(new Error(`无法连接归档服务 (${cfg.apiBase})，请确认服务在线且网络可达`));
        },
        ontimeout() {
          reject(new Error(`连接归档服务超时 (${cfg.apiBase})`));
        },
      });
    });
  }

  function archiveDownload(path, filename) {
    const cfg = getConfig();
    const headers = {};
    if (cfg.token) headers["X-Archive-Token"] = cfg.token;
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method: "GET",
        url: `${cfg.apiBase}${path}`,
        headers,
        timeout: 30000,
        onload(resp) {
          if (resp.status < 200 || resp.status >= 300) {
            reject(new Error(`导出失败 (HTTP ${resp.status})`));
            return;
          }
          const blob = new Blob([resp.responseText], { type: "text/plain;charset=utf-8" });
          const url = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = url;
          a.download = filename;
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
          resolve();
        },
        onerror: () => reject(new Error("导出连接失败")),
        ontimeout: () => reject(new Error("导出超时")),
      });
    });
  }

  // ==================== 同步引擎 ====================

  let syncInFlight = false;

  async function syncThreadByUid(peerUid, ownerIdentity = null) {
    const uid = Number(peerUid);
    if (!Number.isInteger(uid) || uid <= 0) {
      throw new Error(`无效 UID: ${peerUid}`);
    }
    const data = await nsGetJson(`/notification/message/with/${uid}`);
    if (!data || !data.success) {
      throw new Error(data?.message || `UID ${uid} 拉取失败`);
    }
    const talkTo = data.talkTo || {};
    const msgArray = Array.isArray(data.msgArray) ? data.msgArray : [];
    const peerName = String(talkTo.member_name || talkTo.username || "").trim();

    // 使用当前会话消息交叉核验登录身份，防止账号切换后错归档
    const owner = ownerIdentity || (await resolveOwnerIdentity({ peerUid: uid, threadMsgs: msgArray }));
    if (msgArray.length > 0) {
      const inferredFromThread = inferOwnerFromThread(uid, msgArray);
      if (inferredFromThread > 0 && inferredFromThread !== owner.uid) {
        sessionVerifiedIdentity = { uid: inferredFromThread, name: "" };
        saveConfig({ ownerUid: inferredFromThread, ownerName: "" });
        owner.uid = inferredFromThread;
        owner.name = "";
      }
    }

    // 分片上传，防止超长历史对话触发 5 MiB 请求体上限
    let totalInserted = 0;
    let totalMessages = 0;
    let resolvedPeerName = peerName;
    if (msgArray.length === 0) {
      const res = await archiveRequest("POST", "/api/sync/thread", {
        site: SITE_ID,
        owner_uid: owner.uid,
        owner_name: owner.name,
        peer_uid: uid,
        peer_name: peerName,
        messages: [],
      });
      totalMessages = res.total_messages || 0;
      resolvedPeerName = res.peer_name || peerName;
    } else {
      for (let i = 0; i < msgArray.length; i += UPLOAD_CHUNK_SIZE) {
        const chunk = msgArray.slice(i, i + UPLOAD_CHUNK_SIZE);
        const res = await archiveRequest("POST", "/api/sync/thread", {
          site: SITE_ID,
          owner_uid: owner.uid,
          owner_name: owner.name,
          peer_uid: uid,
          peer_name: peerName,
          messages: chunk,
        });
        totalInserted += res.inserted || 0;
        totalMessages = res.total_messages || totalMessages;
        resolvedPeerName = res.peer_name || resolvedPeerName;
      }
    }

    return {
      ownerUid: owner.uid,
      peerUid: uid,
      peerName: resolvedPeerName || `UID ${uid}`,
      fetched: msgArray.length,
      inserted: totalInserted,
      totalMessages,
    };
  }

  async function syncAllFromList({ forceAllThreads = false, silent = false, onProgress = null } = {}) {
    if (syncInFlight) return { skipped: true, reason: "sync_in_flight" };
    if (isRateLimited()) {
      if (!silent) showToast("近期触发过 NodeSeek 频控，稍后再试", "warn");
      return { skipped: true, reason: "rate_limited" };
    }
    const cfg = getConfig();
    if (!cfg.token) {
      if (!silent) showToast("尚未配置归档服务 Token，请通过油猴脚本菜单配置", "warn");
      return { skipped: true, reason: "no_token" };
    }

    syncInFlight = true;
    try {
      const listResp = await nsGetJson("/notification/message/list");
      if (!listResp?.success || !Array.isArray(listResp.msgArray)) {
        return { ok: false, skipped: true, reason: "empty_or_failed" };
      }

      const owner = await resolveOwnerIdentity({ listItems: listResp.msgArray });
      const syncRes = await archiveRequest("POST", "/api/sync/list", {
        site: SITE_ID,
        owner_uid: owner.uid,
        owner_name: owner.name,
        items: listResp.msgArray,
        live_complete: true,
      });

      let targetPeers = Array.isArray(syncRes.peers_needing_sync) ? [...syncRes.peers_needing_sync] : [];
      if (forceAllThreads) {
        const seen = new Set(targetPeers);
        for (const item of listResp.msgArray) {
          const s = Number(item?.sender_id || 0);
          const r = Number(item?.receiver_id || 0);
          const peer = s === owner.uid ? r : s;
          if (peer > 0 && !seen.has(peer)) {
            seen.add(peer);
            targetPeers.push(peer);
          }
        }
      }

      let totalInserted = 0;
      let syncedThreads = 0;
      let failedThreads = 0;
      let hitRateLimit = false;

      for (let i = 0; i < targetPeers.length; i++) {
        const pUid = targetPeers[i];
        if (onProgress) onProgress(`同步会话 ${i + 1}/${targetPeers.length} (UID ${pUid})...`);
        if (i > 0) await sleep(REQUEST_DELAY_MS);
        try {
          const tr = await syncThreadByUid(pUid, owner);
          totalInserted += tr.inserted;
          syncedThreads += 1;
        } catch (err) {
          failedThreads += 1;
          if (err?.code === "RATE_LIMIT") {
            hitRateLimit = true;
            failedThreads += targetPeers.length - i - 1;
            if (!silent) showToast("触发 NodeSeek 频控，已暂停剩余拉取，下次将自动续传", "warn");
            break;
          }
          console.warn(`[NodeSeek私信归档] 同步 UID ${pUid} 失败:`, err);
        }
      }

      // 仅在全部目标会话同步成功时推进后台冷却时间，失败会话下次会自动重试
      if (failedThreads === 0) {
        GM_setValue(STORE_KEYS.lastAutoSyncAt, Date.now());
      }

      if (!silent && !hitRateLimit) {
        if (failedThreads > 0) {
          showToast(`同步部分失败：成功 ${syncedThreads} 个（新增 ${totalInserted} 条），失败 ${failedThreads} 个`, "warn");
        } else if (totalInserted > 0) {
          showToast(`同步完成：更新 ${syncedThreads} 个会话，新增 ${totalInserted} 条消息`, "ok");
        } else {
          showToast(`已是最新（扫描 ${listResp.msgArray.length} 个会话，无新增消息）`, "ok");
        }
      }
      return {
        ok: failedThreads === 0,
        ownerUid: owner.uid,
        liveCount: listResp.msgArray.length,
        syncedThreads,
        failedThreads,
        totalInserted,
      };
    } catch (err) {
      if (!silent) showToast(err.message || String(err), "error");
      else console.debug("[NodeSeek私信归档] 静默同步跳过:", err?.message || err);
      return { ok: false, error: err?.message || String(err) };
    } finally {
      syncInFlight = false;
    }
  }

  async function syncActiveTalkFromHash(silent = true) {
    const m = window.location.hash.match(/mode=talk&to=(\d+)/);
    if (!m) return;
    if (isRateLimited()) return;
    const cfg = getConfig();
    if (!cfg.token) return;
    const peerUid = Number(m[1]);
    if (!peerUid) return;
    try {
      const res = await syncThreadByUid(peerUid);
      if (res.inserted > 0 && !silent) {
        showToast(`已归档与 ${res.peerName} 的 ${res.inserted} 条新消息`, "ok");
      }
    } catch (err) {
      console.debug("[NodeSeek私信归档] 当前对话同步跳过:", err?.message || err);
    }
  }

  // ==================== 页面轻量入口样式（仅按钮在宿主 DOM，面板内容全部封闭在 Shadow DOM） ====================

  GM_addStyle(`
    .nsdma-nav-btn {
      display: inline-flex; align-items: center; gap: 5px; margin-left: 8px;
      padding: 4px 10px; border-radius: 6px; border: 1px solid #0284c7;
      background: rgba(2, 132, 199, 0.12); color: #0284c7; font-size: 13px;
      font-weight: 600; cursor: pointer; vertical-align: middle;
    }
    .nsdma-nav-btn:hover { background: #0284c7; color: #fff; }
    .nsdma-fab {
      position: fixed; right: 20px; bottom: 20px; z-index: 99990;
      padding: 9px 14px; border-radius: 999px; border: 1px solid #0284c7;
      background: #0f172a; color: #e2e8f0; font-size: 13px; font-weight: 600;
      cursor: pointer; box-shadow: 0 8px 24px rgba(0,0,0,0.32);
    }
    .nsdma-fab:hover { background: #0284c7; color: #fff; }
  `);

  const SHADOW_CSS = `
    * { box-sizing: border-box; }
    .toast {
      position: fixed; right: 20px; bottom: 72px; z-index: 100020;
      padding: 10px 14px; border-radius: 10px; font-size: 13px; color: #f8fafc;
      background: #1e293b; border: 1px solid #334155; box-shadow: 0 10px 30px rgba(0,0,0,0.35);
      max-width: 380px; line-height: 1.45;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    }
    .toast.ok { border-color: #22c55e; }
    .toast.warn { border-color: #f59e0b; }
    .toast.error { border-color: #ef4444; }

    .backdrop {
      position: fixed; inset: 0; z-index: 100000;
      background: rgba(2, 6, 23, 0.72); backdrop-filter: blur(4px);
      display: flex; align-items: center; justify-content: center; padding: 18px;
      font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
      color: #e2e8f0;
    }
    .modal {
      width: min(1120px, 96vw); height: min(820px, 92vh);
      background: #0f172a; color: #e2e8f0; border: 1px solid #253659;
      border-radius: 14px; box-shadow: 0 24px 60px rgba(0,0,0,0.55);
      display: flex; flex-direction: column; overflow: hidden;
    }
    .header {
      padding: 12px 16px; background: #111c32; border-bottom: 1px solid #253659;
      display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    }
    .title { font-weight: 700; font-size: 15px; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
    .stats { font-size: 12px; color: #94a3b8; font-weight: 400; }
    .actions { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
    .btn {
      padding: 6px 11px; border-radius: 7px; border: 1px solid #2b3f66;
      background: #172542; color: #e2e8f0; font-size: 12px; cursor: pointer;
      text-decoration: none; display: inline-flex; align-items: center; gap: 4px;
    }
    .btn:hover { border-color: #38bdf8; background: #1e3257; }
    .btn.primary { background: #0284c7; border-color: #0284c7; color: #fff; font-weight: 600; }
    .btn.primary:hover { background: #0369a1; }
    .btn:disabled { opacity: 0.55; cursor: not-allowed; }

    .subbar {
      padding: 10px 16px; background: #13203a; border-bottom: 1px solid #253659;
      display: flex; flex-direction: column; gap: 8px;
    }
    .subbar.hidden { display: none; }
    .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .input {
      flex: 1; min-width: 180px; padding: 7px 10px; border-radius: 7px;
      border: 1px solid #2b3f66; background: #0b1220; color: #e2e8f0; font-size: 13px; outline: none;
    }
    .input:focus { border-color: #38bdf8; }
    .log { font-size: 12px; color: #94a3b8; max-height: 92px; overflow-y: auto; white-space: pre-wrap; }

    .body { flex: 1; min-height: 0; display: grid; grid-template-columns: 320px 1fr; }
    @media (max-width: 780px) {
      .body { grid-template-columns: 1fr; }
      .sidebar { max-height: 36vh; border-right: none; border-bottom: 1px solid #253659; }
    }
    .sidebar {
      display: flex; flex-direction: column; min-height: 0;
      background: #111c32; border-right: 1px solid #253659;
    }
    .search-wrap { padding: 10px; border-bottom: 1px solid #253659; display: flex; flex-direction: column; gap: 7px; }
    .pills { display: flex; gap: 5px; }
    .pill {
      flex: 1; padding: 4px 6px; border-radius: 6px; border: 1px solid #253659;
      background: transparent; color: #94a3b8; font-size: 12px; cursor: pointer;
    }
    .pill.active { background: rgba(56,189,248,0.14); color: #38bdf8; border-color: #38bdf8; }
    .list { flex: 1; overflow-y: auto; }
    .item {
      padding: 10px 12px; border-bottom: 1px solid rgba(37,54,89,0.55); cursor: pointer;
      display: flex; gap: 10px; align-items: flex-start;
    }
    .item:hover { background: rgba(56,189,248,0.06); }
    .item.active { background: rgba(56,189,248,0.14); border-left: 3px solid #38bdf8; padding-left: 9px; }
    .avatar { width: 34px; height: 34px; border-radius: 8px; flex-shrink: 0; background: #1e293b; object-fit: cover; }
    .item-main { flex: 1; min-width: 0; }
    .item-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
    .name { font-weight: 600; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .badge { font-size: 10px; padding: 1px 6px; border-radius: 999px; border: 1px solid #334155; flex-shrink: 0; }
    .badge.archived { color: #f59e0b; border-color: rgba(245,158,11,0.45); background: rgba(245,158,11,0.1); }
    .badge.live { color: #22c55e; border-color: rgba(34,197,94,0.4); background: rgba(34,197,94,0.1); }
    .badge.remark { color: #38bdf8; border-color: rgba(56,189,248,0.35); background: rgba(56,189,248,0.12); }
    .meta { font-size: 11px; color: #94a3b8; margin-top: 2px; display: flex; gap: 5px; align-items: center; flex-wrap: wrap; }
    .preview { font-size: 12px; color: #94a3b8; margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

    .main { display: flex; flex-direction: column; min-height: 0; background: #0b1220; }
    .thread-head {
      padding: 10px 14px; background: #111c32; border-bottom: 1px solid #253659;
      display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
    }
    .thread-head.hidden { display: none; }
    .msgs { flex: 1; overflow-y: auto; padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; }
    .empty { margin: auto; text-align: center; color: #94a3b8; max-width: 380px; padding: 24px; }
    .msg { display: flex; flex-direction: column; max-width: 80%; }
    .msg.self { align-self: flex-end; align-items: flex-end; }
    .msg.peer { align-self: flex-start; align-items: flex-start; }
    .msg-meta { font-size: 11px; color: #94a3b8; margin-bottom: 2px; }
    .bubble {
      padding: 9px 12px; border-radius: 11px; white-space: pre-wrap; word-break: break-word; line-height: 1.5; font-size: 13px;
    }
    .msg.self .bubble { background: #1d4ed8; color: #f8fafc; border-bottom-right-radius: 3px; }
    .msg.peer .bubble { background: #1e293b; border: 1px solid #2b3f66; border-bottom-left-radius: 3px; }
    .bubble a { color: #7dd3fc; text-decoration: underline; }
    .bubble mark { background: rgba(250, 204, 21, 0.35); color: inherit; border-radius: 3px; padding: 0 2px; }
  `;

  // 封闭 Shadow DOM 容器：页面脚本无法读取其中的归档私信或操作控件
  let shadowHost = null;
  let shadowRoot = null;

  function ensureShadowRoot() {
    if (shadowRoot && shadowHost && shadowHost.isConnected) return shadowRoot;
    shadowHost = document.createElement("div");
    shadowRoot = shadowHost.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = SHADOW_CSS;
    shadowRoot.appendChild(style);
    document.body.appendChild(shadowHost);
    return shadowRoot;
  }

  function showToast(message, type = "ok") {
    const root = ensureShadowRoot();
    const old = root.querySelector(".toast");
    if (old) old.remove();
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = `[私信归档] ${message}`;
    root.appendChild(el);
    setTimeout(() => {
      if (el.parentNode) el.remove();
    }, 3800);
  }

  const panelState = {
    open: false,
    filter: "all",
    query: "",
    ownerUid: null,
    selectedPeerUid: null,
    conversations: [],
    showBackfill: false,
  };

  let modalEl = null;

  function ownerQs(extra = {}) {
    const params = new URLSearchParams();
    if (panelState.ownerUid) params.set("owner_uid", String(panelState.ownerUid));
    for (const [k, v] of Object.entries(extra)) {
      if (v !== undefined && v !== null && v !== "") params.set(k, String(v));
    }
    const str = params.toString();
    return str ? `?${str}` : "";
  }

  async function openArchiveModal({ openBackfill = false } = {}) {
    if (modalEl) {
      panelState.showBackfill = openBackfill || panelState.showBackfill;
      updateSubbars();
      refreshModalData();
      return;
    }
    panelState.open = true;
    panelState.showBackfill = openBackfill;

    try {
      const owner = await resolveOwnerIdentity();
      panelState.ownerUid = owner.uid;
    } catch (_) {
      panelState.ownerUid = getConfig().cachedOwnerUid || null;
    }

    const root = ensureShadowRoot();
    const cfg = getConfig();
    const backdrop = document.createElement("div");
    backdrop.className = "backdrop";
    backdrop.innerHTML = `
      <div class="modal" role="dialog" aria-label="NodeSeek 完整私信归档">
        <div class="header">
          <div class="title">
            <span>NodeSeek 完整私信归档</span>
            <span class="stats" id="stats">连接中...</span>
          </div>
          <div class="actions">
            <button class="btn primary" id="syncNowBtn" type="button">立即同步</button>
            <button class="btn" id="backfillToggleBtn" type="button">按 UID 回补旧对话</button>
            <a class="btn" href="${escapeHtml(cfg.apiBase)}" target="_blank" rel="noopener">归档网页</a>
            <button class="btn" id="closeBtn" type="button">关闭</button>
          </div>
        </div>

        <div class="subbar ${panelState.showBackfill ? "" : "hidden"}" id="backfillBar">
          <div class="row">
            <input class="input" id="uidInput" type="text" placeholder="输入对方 UID（支持逗号/空格分隔多个，或直接粘贴 /space/12345、talk&to=12345 链接）" />
            <button class="btn primary" id="backfillRunBtn" type="button">一键拉取归档</button>
          </div>
          <div class="log" id="backfillLog">提示：多个 UID 之间会自动间隔 1.5 秒拉取，遇到频控会自动停止并冷却。凭据与地址配置请使用油猴扩展菜单。</div>
        </div>

        <div class="body">
          <aside class="sidebar">
            <div class="search-wrap">
              <input class="input" id="searchInput" type="search" placeholder="搜索用户名、备注、UID 或历史消息正文..." />
              <div class="pills">
                <button class="pill active" data-filter="all" type="button">全部</button>
                <button class="pill" data-filter="archived" type="button">已挤出前10</button>
                <button class="pill" data-filter="live" type="button">当前列表</button>
              </div>
            </div>
            <div class="list" id="convList"></div>
          </aside>

          <section class="main">
            <div class="thread-head hidden" id="threadHead">
              <div id="threadTitle" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;"></div>
              <div id="threadActions" style="display:flex;gap:6px;flex-wrap:wrap;"></div>
            </div>
            <div class="msgs" id="msgsPane">
              <div class="empty">选择左侧任意历史会话查看完整聊天记录，或点击上方「按 UID 回补旧对话」找回被挤出前 10 的旧联系人。</div>
            </div>
          </section>
        </div>
      </div>
    `;

    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeArchiveModal();
    });

    root.appendChild(backdrop);
    modalEl = backdrop;

    backdrop.querySelector("#closeBtn").addEventListener("click", closeArchiveModal);
    backdrop.querySelector("#backfillToggleBtn").addEventListener("click", () => {
      panelState.showBackfill = !panelState.showBackfill;
      updateSubbars();
      if (panelState.showBackfill) backdrop.querySelector("#uidInput").focus();
    });

    backdrop.querySelector("#syncNowBtn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      const oldText = btn.textContent;
      try {
        const res = await syncAllFromList({
          forceAllThreads: true,
          silent: false,
          onProgress: (msg) => {
            btn.textContent = msg;
          },
        });
        if (res?.ownerUid) panelState.ownerUid = res.ownerUid;
        await refreshModalData();
      } finally {
        btn.disabled = false;
        btn.textContent = oldText;
      }
    });

    backdrop.querySelector("#backfillRunBtn").addEventListener("click", runManualBackfill);
    backdrop.querySelector("#uidInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") runManualBackfill();
    });

    let searchTimer = null;
    backdrop.querySelector("#searchInput").addEventListener("input", (e) => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        panelState.query = e.target.value.trim();
        loadModalConversations();
      }, 220);
    });

    backdrop.querySelectorAll(".pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        backdrop.querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
        pill.classList.add("active");
        panelState.filter = pill.dataset.filter;
        loadModalConversations();
      });
    });

    refreshModalData();
  }

  function closeArchiveModal() {
    if (modalEl) {
      modalEl.remove();
      modalEl = null;
    }
    panelState.open = false;
  }

  function updateSubbars() {
    if (!modalEl) return;
    modalEl.querySelector("#backfillBar").classList.toggle("hidden", !panelState.showBackfill);
  }

  async function runManualBackfill() {
    if (!modalEl) return;
    const inputEl = modalEl.querySelector("#uidInput");
    const logEl = modalEl.querySelector("#backfillLog");
    const runBtn = modalEl.querySelector("#backfillRunBtn");
    const uids = parseUidsInput(inputEl.value);
    if (!uids.length) {
      logEl.textContent = "未能解析出有效的数字 UID，请输入如 12345 或 https://www.nodeseek.com/space/12345";
      return;
    }

    runBtn.disabled = true;
    const logs = [];
    let firstSuccessUid = null;
    try {
      for (let i = 0; i < uids.length; i++) {
        const uid = uids[i];
        logEl.textContent = [...logs, `正在拉取 (${i + 1}/${uids.length}) UID ${uid}...`].join("\n");
        if (i > 0) await sleep(REQUEST_DELAY_MS);
        try {
          const r = await syncThreadByUid(uid);
          if (r.ownerUid) panelState.ownerUid = r.ownerUid;
          if (r.totalMessages > 0) {
            logs.push(`✅ UID ${uid} (${r.peerName})：拉取 ${r.fetched} 条，新增 ${r.inserted} 条，库内共 ${r.totalMessages} 条`);
            if (firstSuccessUid === null) firstSuccessUid = uid;
          } else {
            logs.push(`ℹ️ UID ${uid} (${r.peerName})：与该用户暂无历史私信记录`);
          }
        } catch (err) {
          logs.push(`❌ UID ${uid}：${err.message || err}`);
          if (err?.code === "RATE_LIMIT") {
            logs.push("⚠️ 触发 NodeSeek 频控，已自动中止剩余回补任务。");
            break;
          }
        }
        logEl.textContent = logs.join("\n");
      }
      await refreshModalData();
      if (firstSuccessUid !== null) {
        await selectModalConversation(firstSuccessUid);
      }
    } catch (err) {
      logEl.textContent = `❌ 回补失败：${err.message || err}`;
    } finally {
      runBtn.disabled = false;
    }
  }

  async function refreshModalData() {
    if (!modalEl) return;
    const statsEl = modalEl.querySelector("#stats");
    try {
      const s = await archiveRequest("GET", `/api/stats${ownerQs()}`);
      if (!panelState.ownerUid && s.owner_uid) panelState.ownerUid = s.owner_uid;
      statsEl.textContent = `账号 #${panelState.ownerUid || "-"} · 会话 ${s.total_conversations}（已挤出前10: ${s.archived_only_conversations}）· 消息 ${s.total_messages}`;
      await loadModalConversations();
      if (panelState.selectedPeerUid) {
        await selectModalConversation(panelState.selectedPeerUid);
      }
    } catch (err) {
      statsEl.textContent = `未连接: ${err.message || err}`;
      modalEl.querySelector("#convList").innerHTML = `<div class="empty">${escapeHtml(err.message || String(err))}</div>`;
    }
  }

  async function loadModalConversations() {
    if (!modalEl) return;
    const res = await archiveRequest(
      "GET",
      `/api/conversations${ownerQs({ filter: panelState.filter, limit: 500, q: panelState.query })}`
    );
    if (!panelState.ownerUid && res.owner_uid) panelState.ownerUid = res.owner_uid;
    panelState.conversations = res.items || [];
    renderModalConversations();
  }

  function renderModalConversations() {
    if (!modalEl) return;
    const listEl = modalEl.querySelector("#convList");
    if (!panelState.conversations.length) {
      listEl.innerHTML = `<div class="empty">暂无匹配的归档记录</div>`;
      return;
    }
    listEl.innerHTML = panelState.conversations
      .map((c) => {
        const active = c.peer_uid === panelState.selectedPeerUid ? " active" : "";
        const name = c.peer_name || `UID ${c.peer_uid}`;
        const badge = c.in_live_list
          ? `<span class="badge live">列表中</span>`
          : `<span class="badge archived">已归档</span>`;
        const remark = c.remark ? `<span class="badge remark">${escapeHtml(c.remark)}</span>` : "";
        const preview =
          panelState.query && c.matched_snippet
            ? `[命中 ${c.matched_messages} 条] ${c.matched_snippet}`
            : c.last_message_content || "";
        return `
          <div class="item${active}" data-peer="${c.peer_uid}">
            <img class="avatar" src="https://www.nodeseek.com/avatar/${c.peer_uid}.png" alt="" loading="lazy" />
            <div class="item-main">
              <div class="item-top">
                <span class="name">${escapeHtml(name)} <span style="color:#64748b;font-weight:400;">#${c.peer_uid}</span></span>
                ${badge}
              </div>
              <div class="meta">
                ${remark}
                <span>${c.message_count} 条</span>
                <span>·</span>
                <span>${escapeHtml(formatTime(c.last_message_at))}</span>
              </div>
              <div class="preview">${escapeHtml(preview)}</div>
            </div>
          </div>`;
      })
      .join("");

    listEl.querySelectorAll(".item").forEach((node) => {
      node.addEventListener("click", () => selectModalConversation(Number(node.dataset.peer)));
    });
  }

  async function selectModalConversation(peerUid) {
    if (!modalEl) return;
    panelState.selectedPeerUid = peerUid;
    renderModalConversations();
    const data = await archiveRequest("GET", `/api/conversations/${peerUid}/messages${ownerQs()}`);
    const conv = data.conversation;
    const msgs = data.messages || [];
    const name = conv.peer_name || `UID ${conv.peer_uid}`;

    const headEl = modalEl.querySelector("#threadHead");
    headEl.classList.remove("hidden");
    modalEl.querySelector("#threadTitle").innerHTML =
      `<strong>${escapeHtml(name)}</strong>` +
      `<span style="font-size:12px;color:#94a3b8;">UID ${conv.peer_uid} · 共 ${msgs.length} 条</span>` +
      (conv.remark ? `<span class="badge remark">${escapeHtml(conv.remark)}</span>` : "");

    modalEl.querySelector("#threadActions").innerHTML =
      `<button class="btn" id="resyncPeerBtn" type="button">重新拉取此人</button>` +
      `<button class="btn" id="editRemarkBtn" type="button">编辑备注</button>` +
      `<button class="btn" id="exportMdBtn" type="button">导出 MD</button>` +
      `<a class="btn primary" id="jumpOrigLink" href="https://www.nodeseek.com/notification#/message?mode=talk&to=${conv.peer_uid}">直达原对话</a>`;

    modalEl.querySelector("#jumpOrigLink").addEventListener("click", () => {
      closeArchiveModal();
    });

    modalEl.querySelector("#resyncPeerBtn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const r = await syncThreadByUid(conv.peer_uid);
        if (r.ownerUid) panelState.ownerUid = r.ownerUid;
        showToast(`已刷新 ${r.peerName}：新增 ${r.inserted} 条，共 ${r.totalMessages} 条`, "ok");
        await refreshModalData();
      } catch (err) {
        showToast(err.message || String(err), "error");
      } finally {
        btn.disabled = false;
      }
    });

    modalEl.querySelector("#editRemarkBtn").addEventListener("click", async () => {
      const next = window.prompt(`设置 ${name} (#${conv.peer_uid}) 的备注：`, conv.remark || "");
      if (next === null) return;
      try {
        await archiveRequest("PATCH", `/api/conversations/${conv.peer_uid}/remark`, {
          remark: next,
          owner_uid: panelState.ownerUid,
        });
        await loadModalConversations();
        await selectModalConversation(conv.peer_uid);
      } catch (err) {
        showToast(err.message || String(err), "error");
      }
    });

    modalEl.querySelector("#exportMdBtn").addEventListener("click", async () => {
      try {
        await archiveDownload(
          `/api/export${ownerQs({ format: "markdown", peer_uid: conv.peer_uid })}`,
          `nodeseek-dm-uid${conv.peer_uid}.md`
        );
      } catch (err) {
        showToast(err.message || String(err), "error");
      }
    });

    const pane = modalEl.querySelector("#msgsPane");
    if (!msgs.length) {
      pane.innerHTML = `<div class="empty">该会话暂无逐条消息正文，可点击上方「重新拉取此人」抓取。</div>`;
      return;
    }
    pane.innerHTML = msgs
      .map((m) => {
        const cls = m.is_self ? "self" : "peer";
        const who = m.is_self ? "我" : name;
        return `
          <div class="msg ${cls}">
            <div class="msg-meta">${escapeHtml(who)} · ${escapeHtml(formatTime(m.created_at))} · #${m.message_id}</div>
            <div class="bubble">${renderMessageText(m.content, panelState.query)}</div>
          </div>`;
      })
      .join("");
    pane.scrollTop = pane.scrollHeight;
  }

  // ==================== 油猴特权菜单配置（凭据绝不渲染到网页 DOM） ====================

  function configureViaMenu() {
    const cfg = getConfig();
    const nextBase = window.prompt("归档服务地址（如 https://nsdm.example.com 或 http://192.168.1.100:8790）：", cfg.apiBase);
    if (nextBase === null) return;
    const nextToken = window.prompt("输入新的 ARCHIVE_TOKEN（留空则保持当前密钥不变）：", "");
    if (nextToken === null) return;
    const nextInterval = window.prompt("后台静默自动同步间隔（分钟）：", String(cfg.autoSyncMinutes));
    if (nextInterval === null) return;

    const patch = { apiBase: nextBase, autoSyncMinutes: nextInterval };
    if (nextToken.trim()) patch.token = nextToken.trim();
    saveConfig(patch);

    archiveRequest("GET", "/api/stats")
      .then(() => showToast("配置已保存，归档服务连接正常", "ok"))
      .catch((err) => showToast(`配置已保存，但连接测试失败：${err.message || err}`, "error"));
  }

  // ==================== 页面入口挂载与自动触发 ====================

  function isNotificationPage() {
    return window.location.pathname.startsWith("/notification");
  }

  function mountNotificationButtons() {
    if (!isNotificationPage()) return;

    const appSwitch = document.querySelector(".app-switch");
    const msgTab = appSwitch?.querySelector('a[href="#/message?mode=list"]');
    if (appSwitch && msgTab && !document.querySelector(".nsdma-nav-btn")) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "nsdma-nav-btn";
      btn.textContent = "完整私信归档";
      btn.addEventListener("click", () => openArchiveModal());
      msgTab.insertAdjacentElement("afterend", btn);
    }

    if (!document.querySelector(".nsdma-fab")) {
      const fab = document.createElement("button");
      fab.type = "button";
      fab.className = "nsdma-fab";
      fab.textContent = "完整私信归档";
      fab.addEventListener("click", () => openArchiveModal());
      document.body.appendChild(fab);
    }
  }

  function registerMenus() {
    GM_registerMenuCommand("打开完整私信归档面板", () => openArchiveModal());
    GM_registerMenuCommand("按 UID 回补旧对话", () => openArchiveModal({ openBackfill: true }));
    GM_registerMenuCommand("立即全量同步当前私信列表", () => syncAllFromList({ forceAllThreads: true, silent: false }));
    GM_registerMenuCommand("打开归档网页面板", () => {
      const cfg = getConfig();
      window.open(cfg.apiBase, "_blank", "noopener");
    });
    GM_registerMenuCommand("修改归档服务地址 / Token", configureViaMenu);
  }

  function setupListenersAndAutoSync() {
    registerMenus();

    if (isNotificationPage()) {
      mountNotificationButtons();
      let lastHash = window.location.hash;

      const onRoute = () => {
        mountNotificationButtons();
        if (window.location.hash.includes("mode=talk&to=")) {
          setTimeout(() => syncActiveTalkFromHash(true), 800);
        } else if (window.location.hash.includes("mode=list") || window.location.hash === "") {
          setTimeout(() => syncAllFromList({ silent: true }), 800);
        }
      };

      window.addEventListener("hashchange", onRoute);
      const observer = new MutationObserver(() => {
        mountNotificationButtons();
        if (window.location.hash !== lastHash) {
          lastHash = window.location.hash;
          onRoute();
        }
      });
      observer.observe(document.body, { childList: true, subtree: true });

      document.addEventListener("click", (e) => {
        if (!window.location.hash.includes("mode=talk&to=")) return;
        const target = e.target;
        if (target && target.closest && target.closest("button")) {
          const text = (target.textContent || "").trim();
          if (text.includes("发送") || text.includes("回复") || text.toLowerCase().includes("send")) {
            setTimeout(() => syncActiveTalkFromHash(true), 2000);
          }
        }
      });

      onRoute();
    } else {
      const cfg = getConfig();
      const lastAt = Number(GM_getValue(STORE_KEYS.lastAutoSyncAt, 0)) || 0;
      const intervalMs = cfg.autoSyncMinutes * 60 * 1000;
      if (cfg.token && Date.now() - lastAt >= intervalMs) {
        setTimeout(() => syncAllFromList({ silent: true }), 3500);
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupListenersAndAutoSync, { once: true });
  } else {
    setupListenersAndAutoSync();
  }
})();
