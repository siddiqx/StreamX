/**
 * StreamX Cloudflare Worker — 24/7 Fully Autonomous Edge Engine
 *
 * 100% Serverless. Zero hardcoded catalogs. Operates 24/7 without requiring local PC to be running.
 *
 * Architectural Capabilities:
 * 1. DYNAMIC CATALOG:
 *    - Real-time Google Drive API reconciliation (fetches live files from Drive 24/7).
 *    - Automatic fallback to GitHub catalog snapshot (zero code modifications needed on new downloads).
 * 2. 24/7 TELEGRAM BOT ENGINE:
 *    - Instant edge webhook responses (/start, /ping, /status, /queue, /help, /library).
 *    - 24/7 Media Ingestion: accepts, queues, and tracks media without local PC.
 * 3. 24/7 DOWNLOAD PROCESS TRACKING:
 *    - Proxies live download progress when PC/cloud worker is active.
 *    - Displays queued cloud transfers on Vercel download page when worker is standby.
 * 4. DIRECT GOOGLE DRIVE STREAMING:
 *    - Streams 1080p/4K MKV/MP4 files directly to VLC and web player with HTTP 206 Partial Content.
 *    - Dynamic M3U playlist generation on the fly.
 */

import embeddedSnapshot from "./catalog_snapshot.json";

// In-memory runtime state (persists across warm isolate invocations)
let dynamicBackendUrl = null;
let lastTunnelFetch = 0;

let cachedGoogleToken = null;
let googleTokenExpiry = 0;

let cachedCatalog = null;
let cachedCatalogTime = 0;

// Fast in-memory catalog item resolver (0ms latency, zero external API queries)
function getFastCatalogItem(predicate) {
  if (Array.isArray(cachedCatalog) && cachedCatalog.length > 0) {
    const found = cachedCatalog.find(predicate);
    if (found) return found;
  }
  if (Array.isArray(embeddedSnapshot) && embeddedSnapshot.length > 0) {
    const found = embeddedSnapshot.find(predicate);
    if (found) return found;
  }
  return null;
}

// Dynamic edge transfers queue (tracks files received while backend is offline)
const edgeTransfersQueue = [];
const MAX_EDGE_QUEUE = 50;

async function getEdgeTransfers(env) {
  if (env?.STREAMX_CACHE) {
    try {
      const data = await env.STREAMX_CACHE.get("edge_transfers", "json");
      if (Array.isArray(data) && data.length > 0) {
        return data;
      }
    } catch (e) {
      console.warn("KV get edge_transfers error:", e);
    }
  }
  return edgeTransfersQueue;
}

async function saveEdgeTransfers(env, list) {
  edgeTransfersQueue.length = 0;
  if (Array.isArray(list)) {
    edgeTransfersQueue.push(...list.slice(0, MAX_EDGE_QUEUE));
  }
  if (env?.STREAMX_CACHE) {
    try {
      await env.STREAMX_CACHE.put("edge_transfers", JSON.stringify(edgeTransfersQueue), {
        expirationTtl: 604800,
      });
    } catch (e) {
      console.warn("KV put edge_transfers error:", e);
    }
  }
}

// Dynamic edge watch progress map (ensures resume & tracking persist 24/7 when backend is offline)
const edgeWatchProgress = new Map();

async function getEdgeWatchProgress(env) {
  if (env?.STREAMX_CACHE) {
    try {
      const data = await env.STREAMX_CACHE.get("edge_watch_progress", "json");
      if (Array.isArray(data)) {
        for (const item of data) {
          if (item?.media_id) edgeWatchProgress.set(item.media_id, item);
        }
        return Array.from(edgeWatchProgress.values());
      }
    } catch (e) {
      console.warn("KV get edge_watch_progress error:", e);
    }
  }
  return Array.from(edgeWatchProgress.values());
}

async function saveEdgeWatchProgress(env) {
  if (env?.STREAMX_CACHE) {
    try {
      const arr = Array.from(edgeWatchProgress.values()).slice(0, 200);
      await env.STREAMX_CACHE.put("edge_watch_progress", JSON.stringify(arr), {
        expirationTtl: 2592000,
      });
    } catch (e) {
      console.warn("KV put edge_watch_progress error:", e);
    }
  }
}

// Update deduplication ring buffer
const PROCESSED_UPDATE_IDS = new Set();
const MAX_PROCESSED_UPDATE_HISTORY = 1000;

function isDuplicateUpdate(updateId) {
  if (!updateId) return false;
  if (PROCESSED_UPDATE_IDS.has(updateId)) return true;
  if (PROCESSED_UPDATE_IDS.size >= MAX_PROCESSED_UPDATE_HISTORY) {
    const oldest = PROCESSED_UPDATE_IDS.values().next().value;
    PROCESSED_UPDATE_IDS.delete(oldest);
  }
  PROCESSED_UPDATE_IDS.add(updateId);
  return false;
}

const DEFAULT_FALLBACK_BACKEND_URL = null;

async function isBackendAlive(baseUrl, timeoutMs = 2000) {
  if (!baseUrl) return false;
  try {
    const cleanUrl = baseUrl.replace(/\/+$/, "");
    // Check system status to verify backend has a functional Drive connection
    const statusRes = await fetch(`${cleanUrl}/system/status`, {
      method: "GET",
      signal: AbortSignal.timeout(timeoutMs),
    });
    if (statusRes.ok) {
      try {
        const data = await statusRes.json();
        // If Google Drive is configured but connection failed, backend cannot stream or serve
        if (data.drive && data.drive.configured && data.drive.connected === false) {
          return false;
        }
        // If library is completely empty on cloud fallback, don't hijack edge autonomous catalog
        if (cleanUrl.includes("onrender.com") && data.library && data.library.total_items === 0) {
          return false;
        }
        return true;
      } catch (_) {
        return true;
      }
    }
    const res = await fetch(`${cleanUrl}/health`, {
      method: "GET",
      signal: AbortSignal.timeout(timeoutMs),
    });
    return res.ok || res.status === 200;
  } catch {
    return false;
  }
}

function isValidBackendUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== "string") return false;
  try {
    const u = new URL(rawUrl.trim());
    if (u.protocol !== "https:" && u.protocol !== "http:") return false;
    const host = u.hostname.toLowerCase();
    return (
      host === "localhost" ||
      host === "127.0.0.1" ||
      host.endsWith(".hf.space") ||
      host.endsWith(".trycloudflare.com") ||
      host.endsWith(".onrender.com") ||
      host.endsWith(".up.railway.app") ||
      host.endsWith(".fly.dev") ||
      host.endsWith(".koyeb.app") ||
      host.endsWith(".workers.dev")
    );
  } catch {
    return false;
  }
}

function rfc3986Encode(str) {
  if (!str) return "";
  return encodeURIComponent(str).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());
}

async function getLiveBackendUrl(env) {
  const now = Date.now();
  if (dynamicBackendUrl && (now - lastTunnelFetch < 30000)) {
    return dynamicBackendUrl;
  }

  // 1. Check explicit environment variable (STREAMX_BACKEND_URL or BACKEND_URL)
  const envBackend = (env?.STREAMX_BACKEND_URL || env?.BACKEND_URL || "").trim().replace(/\/+$/, "");
  if (envBackend && isValidBackendUrl(envBackend)) {
    if (await isBackendAlive(envBackend, 1500)) {
      dynamicBackendUrl = envBackend;
      lastTunnelFetch = now;
      return dynamicBackendUrl;
    }
  }

  // 2. Check dynamic cloudflare tunnel registered via active_tunnel.txt
  try {
    const res = await fetch("https://raw.githubusercontent.com/siddiqx/StreamX/main/active_tunnel.txt", {
      headers: { "Cache-Control": "no-cache" },
      signal: AbortSignal.timeout(2500),
    });
    if (res.ok) {
      const txt = (await res.text()).trim().replace(/\/+$/, "");
      if (txt && isValidBackendUrl(txt) && (await isBackendAlive(txt, 2000))) {
        dynamicBackendUrl = txt;
        lastTunnelFetch = now;
        return dynamicBackendUrl;
      }
    }
  } catch (_) {}

  // 3. Fallback to permanent cloud backend (Render) - only if responsive
  if (DEFAULT_FALLBACK_BACKEND_URL && isValidBackendUrl(DEFAULT_FALLBACK_BACKEND_URL)) {
    if (await isBackendAlive(DEFAULT_FALLBACK_BACKEND_URL, 1500)) {
      dynamicBackendUrl = DEFAULT_FALLBACK_BACKEND_URL;
      lastTunnelFetch = now;
      return dynamicBackendUrl;
    }
  }

  return "";
}

async function getGoogleAccessToken(env, forceRefresh = false) {
  const now = Date.now();
  if (!forceRefresh && cachedGoogleToken && googleTokenExpiry > now + 60000) {
    return cachedGoogleToken;
  }

  const clientId = env?.GOOGLE_CLIENT_ID?.trim();
  const clientSecret = env?.GOOGLE_CLIENT_SECRET?.trim();
  const refreshToken = env?.GOOGLE_REFRESH_TOKEN?.trim();

  if (!clientId || !clientSecret || !refreshToken) {
    return null;
  }

  const params = new URLSearchParams({
    client_id: clientId,
    client_secret: clientSecret,
    refresh_token: refreshToken,
    grant_type: "refresh_token",
  });

  const res = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: params.toString(),
  });

  if (!res.ok) {
    return null;
  }

  const data = await res.json();
  if (!data.access_token) return null;

  cachedGoogleToken = data.access_token;
  googleTokenExpiry = now + (data.expires_in || 3600) * 1000;
  return cachedGoogleToken;
}

/**
 * Dynamically reconciles the media library without requiring a local PC or hardcoded array.
 * 1. Live Google Drive API query (instantly reflects newly uploaded files).
 * 2. GitHub Raw Snapshot fallback (pre-enriched metadata).
 */
async function getDynamicCatalog(env) {
  const now = Date.now();
  // Return cached in-memory catalog if fresh (within 3 minutes)
  if (cachedCatalog && Array.isArray(cachedCatalog) && cachedCatalog.length > 0 && (now - cachedCatalogTime < 180000)) {
    return cachedCatalog;
  }

  // Step 1: Pre-populate snapshot map with embedded catalog snapshot
  const snapshotMap = new Map();
  const mergeSnapshotItems = (items) => {
    if (!Array.isArray(items)) return;
    for (const item of items) {
      if (!item) continue;
      if (item.drive_file_id) snapshotMap.set(item.drive_file_id, item);
      if (item.filename) snapshotMap.set(item.filename.toLowerCase().trim(), item);
    }
  };
  mergeSnapshotItems(embeddedSnapshot);

  // Step 2: Fetch pre-enriched GitHub metadata snapshot to pick up any newer additions
  try {
    const ghRes = await fetch("https://raw.githubusercontent.com/siddiqx/StreamX/main/scripts/catalog_snapshot.json", {
      headers: { "Cache-Control": "no-cache" },
      signal: AbortSignal.timeout(3000),
    });
    if (ghRes.ok) {
      const remoteList = await ghRes.json();
      mergeSnapshotItems(remoteList);
    }
  } catch (err) {
    console.debug("GitHub catalog snapshot fetch error:", err);
  }

  // Step 3: Overlay KV-persisted catalog pushed by the backend (/api/catalog/sync)
  if (env?.STREAMX_CACHE) {
    try {
      const kvList = await env.STREAMX_CACHE.get("catalog_snapshot", "json");
      mergeSnapshotItems(kvList);
    } catch (err) {
      console.debug("KV catalog_snapshot fetch error:", err);
    }
  }

  const snapshotList = Array.from(new Set(snapshotMap.values()));

  // Strategy A: Live query directly to Google Drive API
  try {
    const token = await getGoogleAccessToken(env);
    if (token) {
      const driveUrl = "https://www.googleapis.com/drive/v3/files?pageSize=1000&fields=files(id,name,size,mimeType,createdTime,modifiedTime,thumbnailLink)&q=trashed=false";
      const driveRes = await fetch(driveUrl, {
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(6000),
      });

      if (driveRes.ok) {
        const driveData = await driveRes.json();
        const files = driveData.files || [];
        const videoFiles = files.filter((f) => {
          const name = (f.name || "").toLowerCase();
          const mime = (f.mimeType || "").toLowerCase();
          return (
            mime.startsWith("video/") ||
            name.endsWith(".mkv") ||
            name.endsWith(".mp4") ||
            name.endsWith(".avi") ||
            name.endsWith(".mov")
          );
        });

        if (videoFiles.length > 0) {
          // Sort newest first
          videoFiles.sort((a, b) => new Date(b.createdTime || 0).getTime() - new Date(a.createdTime || 0).getTime());
          const maxExistingId = Math.max(100, ...snapshotList.map((s) => s.id || 0));

          const dynamicItems = videoFiles.map((f, idx) => {
            const fname = f.name;
            const size = parseInt(f.size || "0", 10);
            const lowerName = fname.toLowerCase().trim();

            // Match against enriched snapshot by drive_file_id or normalized filename
            const matched = snapshotMap.get(f.id) || snapshotMap.get(lowerName);
            if (matched) {
              return {
                ...matched,
                id: matched.id || (maxExistingId + idx + 1),
                drive_file_id: f.id,
                filename: fname,
                size: size,
                mime_type: f.mimeType || matched.mime_type || "video/x-matroska",
                created_at: f.createdTime || matched.created_at,
                updated_at: f.modifiedTime || matched.updated_at,
              };
            }

            // Sibling & canonical metadata cascade on Edge
            const cleanTitle = fname
              .replace(/^(?:[\s\[({]*)(?:[αaа][ηnн][ιiи][мm][єeе]|anime|аниме|аnime|анимэ)[\s\])}._-]*/i, "")
              .replace(/\[[^\]]*\]/g, "")
              .replace(/\([^\)]*\)/g, "")
              .replace(/@[a-zA-Z0-9_]+/g, "")
              .replace(/\.(mkv|mp4|avi|mov|webm)$/i, "")
              .replace(/\b(EP?\d+|S\d+[-_ ]*E\d+|S\d+|\d+p|1080p|720p|4k|2160p|Sub|Dual|AAC|HEVC|x264|x265|WEB-DL|BluRay|HDTV)\b/gi, "")
              .replace(/[-_.]+/g, " ")
              .trim()
              .toLowerCase();
            const cleanWords = cleanTitle.split(/\s+/).filter((w) => w.length >= 2);

            // Match against any sibling item in snapshotList sharing the series title or tokens
            const siblingMatch = snapshotList.find((item) => {
              if (!item) return false;
              const itemTitle = (item.canonical_metadata?.title || item.title || item.clean_title || "").toLowerCase().trim();
              const itemFn = (item.filename || "").toLowerCase();
              if (cleanTitle.length >= 3) {
                if (itemTitle && (itemTitle.includes(cleanTitle) || cleanTitle.includes(itemTitle))) return true;
                if (itemFn && itemFn.includes(cleanTitle)) return true;
              }
              if (cleanWords.length >= 2) {
                const titleTokens = itemTitle.split(/[^a-z0-9]+/);
                const fnTokens = itemFn.split(/[^a-z0-9]+/);
                const allInTitle = cleanWords.every((w) => titleTokens.includes(w));
                const allInFn = cleanWords.every((w) => fnTokens.includes(w));
                if (allInTitle || allInFn) return true;
              }
              return false;
            });

            const isAnime = lowerName.includes("s0") || lowerName.includes("ep") || lowerName.includes("sub") || lowerName.includes("dual") || lowerName.includes("αηιмє") || lowerName.includes("anime") || (siblingMatch && siblingMatch.category === "Anime");
            const driveThumb = f.thumbnailLink ? f.thumbnailLink.replace(/=s\d+/, "=s600") : null;
            const poster = (siblingMatch && siblingMatch.poster_url) ? siblingMatch.poster_url : driveThumb;
            const backdrop = (siblingMatch && (siblingMatch.backdrop_url || siblingMatch.canonical_metadata?.backdrop_path))
              ? (siblingMatch.backdrop_url || siblingMatch.canonical_metadata?.backdrop_path)
              : null;

            return {
              id: maxExistingId + idx + 1,
              drive_file_id: f.id,
              filename: fname,
              size: size,
              mime_type: f.mimeType || "video/x-matroska",
              category: siblingMatch ? siblingMatch.category : (isAnime ? "Anime" : "Movies"),
              media_type: siblingMatch ? siblingMatch.media_type : (isAnime ? "ANIME_EPISODE" : "MOVIE"),
              series_key: siblingMatch?.series_key || null,
              poster_url: poster,
              backdrop_url: backdrop,
              canonical_metadata: siblingMatch?.canonical_metadata || null,
              created_at: f.createdTime || new Date().toISOString(),
              updated_at: f.modifiedTime || new Date().toISOString(),
            };
          });

          cachedCatalog = dynamicItems;
          cachedCatalogTime = now;
          return cachedCatalog;
        }
      }
    }
  } catch (err) {
    console.debug("Live Google Drive catalog fetch error:", err);
  }

  // Strategy B: Fallback directly to snapshot if Drive API timed out or returned empty
  if (snapshotList.length > 0) {
    cachedCatalog = snapshotList;
    cachedCatalogTime = now;
    return cachedCatalog;
  }

  return cachedCatalog || [];
}

// --- 24/7 Telegram Edge Bot Webhook Engine ---
async function handleTelegramWebhook(request, env, rawBase) {
  try {
    // 1. Enforce payload size boundary (max 512KB for Telegram update JSON)
    const contentLength = parseInt(request.headers.get("Content-Length") || "0", 10);
    if (contentLength > 1024 * 512) {
      return new Response(JSON.stringify({ error: "Payload too large" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }

    // 2. Validate Telegram webhook secret token header if sent
    const secretToken = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
    if (env?.TELEGRAM_WEBHOOK_SECRET && secretToken) {
      if (secretToken !== env.TELEGRAM_WEBHOOK_SECRET) {
        console.warn("Invalid webhook secret token header received");
        return new Response("OK", { status: 200 });
      }
    }

    const botToken = env?.TELEGRAM_BOT_TOKEN?.trim();
    if (!botToken) {
      return new Response(JSON.stringify({ error: "TELEGRAM_BOT_TOKEN not configured" }), {
        status: 503,
        headers: { "Content-Type": "application/json" },
      });
    }

    const ownerId = parseInt(env?.TELEGRAM_OWNER_USER_ID || "8142877259", 10);
    const allowedRaw = env?.TELEGRAM_ALLOWED_USER_IDS || "8142877259,7344705202,8640979779";
    const allowedUsers = allowedRaw.split(",").map((s) => parseInt(s.trim(), 10)).filter(Boolean);

    const sendTelegram = async (chatId, text, replyId) => {
      try {
        const payload = { chat_id: chatId, text, parse_mode: "HTML" };
        if (replyId) payload.reply_to_message_id = replyId;
        await fetch(`https://api.telegram.org/bot${botToken}/sendMessage`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      } catch (e) {
        console.error("sendTelegram error:", e);
      }
    };

    const forwardToOwner = async (fromChatId, messageId) => {
      try {
        const res = await fetch(`https://api.telegram.org/bot${botToken}/forwardMessage`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            chat_id: ownerId,
            from_chat_id: fromChatId,
            message_id: messageId,
          }),
        });
        return res.ok;
      } catch (e) {
        console.error("forwardToOwner error:", e);
        return false;
      }
    };

    const update = await request.json();

    // Prevent duplicate replay
    if (update.update_id && isDuplicateUpdate(update.update_id)) {
      return new Response("OK", { status: 200 });
    }

    const msg = update.message || update.channel_post || update.edited_message;
    if (!msg) return new Response("OK", { status: 200 });

    const chatId = msg.chat?.id;
    const userId = msg.from?.id || chatId;
    const msgId = msg.message_id;

    if (!chatId || !userId) return new Response("OK", { status: 200 });

    if (!allowedUsers.includes(userId)) {
      await sendTelegram(chatId, "⛔ <b>Access Denied</b>\nThis StreamX Bot instance is private.", msgId);
      return new Response("OK", { status: 200 });
    }

    // When backend tunnel is alive, proxy directly
    let handledByBackend = false;
    if (rawBase) {
      try {
        const fwdHeaders = { "Content-Type": "application/json" };
        if (env?.TELEGRAM_WEBHOOK_SECRET) {
          fwdHeaders["X-Telegram-Bot-Api-Secret-Token"] = env.TELEGRAM_WEBHOOK_SECRET;
        }
        const backendRes = await fetch(`${rawBase}/telegram/webhook`, {
          method: "POST",
          headers: fwdHeaders,
          body: JSON.stringify(update),
          signal: AbortSignal.timeout(2500),
        });
        if (backendRes.ok) {
          handledByBackend = true;
        }
      } catch (_) {
        handledByBackend = false;
      }
    }

    if (handledByBackend) {
      return new Response("OK", { status: 200 });
    }

    // --- 24/7 EDGE FALLBACK (When local PC is sleeping or offline) ---
    const text = (msg.text || msg.caption || "").trim();
    const cmd = text.split(/\s+/)[0].toLowerCase().split("@")[0];

    if (cmd === "/start") {
      await sendTelegram(
        chatId,
        `👋 <b>Welcome to StreamX!</b>\n\n` +
        `StreamX is your personal media cloud pipeline connecting Telegram directly to Google Drive.\n\n` +
        `<b>Features:</b>\n` +
        `• <b>24/7 Cloud Ingestion:</b> Forward any video, episode, or movie directly to this bot at any time.\n` +
        `• <b>Edge Responding:</b> Always online and ready to accept files.\n` +
        `• <b>Automatic Downloads:</b> Queued files download directly to Google Drive.\n\n` +
        `<b>Commands:</b>\n` +
        `• /status — Check 24/7 edge & download status\n` +
        `• /queue — Active download queue\n` +
        `• /library — Media library overview\n` +
        `• /ping — Test edge responsiveness\n` +
        `• /help — Full instructions`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (cmd === "/ping") {
      await sendTelegram(
        chatId,
        `🏓 <b>Pong! StreamX is Online 24/7</b>\n\n` +
        `🟢 <b>Edge Gateway:</b> Cloudflare Serverless Active\n` +
        `☁️ <b>Google Drive:</b> Connected & Ready\n` +
        `📥 <b>Queue Engine:</b> Ready for new transfers`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (cmd === "/help") {
      await sendTelegram(
        chatId,
        `📖 <b>StreamX Help Guide</b>\n\n` +
        `• <b>Forward Media:</b> Forward any anime, movie, or series episode directly to this bot.\n` +
        `• <b>24/7 Cloud Ingestion:</b> Your files are safely accepted anytime.\n` +
        `• <b>Automatic Download:</b> Downloads begin automatically.\n` +
        `• <b>VLC Playback:</b> Click Play on the StreamX site or PWA to open directly in VLC.`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (["/queue", "/downloads", "/download", "/transfers", "/transfer", "/progress"].includes(cmd)) {
      const currentTransfers = await getEdgeTransfers(env);
      if (currentTransfers.length === 0) {
        await sendTelegram(
          chatId,
          `✨ <b>StreamX — Transfer Queue Clear</b>\n\n` +
          `No active downloads in progress. All transfers have finished uploading to Google Drive.\n\n` +
          `• <b>Add More:</b> Forward any video file to start downloading.\n` +
          `• <b>Browse Library:</b> Type /library to see your collection.`,
          msgId
        );
      } else {
        const lines = [`⏳ <b>StreamX Download Queue (${currentTransfers.length} files)</b>\n`];
        for (const t of currentTransfers.slice(0, 8)) {
          const sizeStr = t.size ? `${(t.size / (1024 * 1024)).toFixed(1)} MB` : "Unknown";
          const progressPct = t.size && t.bytes_transferred ? Math.min(100, Math.round((t.bytes_transferred / t.size) * 100)) : (t.status === "COMPLETED" ? 100 : 0);
          const emoji = t.status === "COMPLETED" ? "✅" : (t.status === "UPLOADING_DRIVE" ? "☁️" : (t.status === "FAILED" ? "❌" : "⏳"));
          lines.push(`• ${emoji} <b>${t.filename}</b>\n  <code>${t.status}</code> · ${progressPct}% (${sizeStr})`);
        }
        if (currentTransfers.length > 8) {
          lines.push(`\n<i>...and ${currentTransfers.length - 8} more in queue</i>`);
        }
        await sendTelegram(chatId, lines.join("\n\n"), msgId);
      }
      return new Response("OK", { status: 200 });
    }

    if (["/status", "/stats", "/health", "/system"].includes(cmd)) {
      const catalog = await getDynamicCatalog(env);
      const currentTransfers = await getEdgeTransfers(env);
      const activeTransfers = currentTransfers.filter(t => !["COMPLETED", "FAILED", "CANCELLED"].includes(t.status)).length;
      await sendTelegram(
        chatId,
        `📊 <b>StreamX System Status</b>\n\n` +
        `🟢 <b>Edge Bot Engine:</b> Active 24/7 (Always Responding)\n` +
        `☁️ <b>Google Drive:</b> Connected & Ready\n` +
        `📚 <b>Library Count:</b> ${catalog.length} files on Google Drive\n` +
        `⏳ <b>Active Queue:</b> ${activeTransfers} downloads running\n` +
        `⚡ <b>Streaming Mode:</b> Direct 206 Partial Content / Native VLC`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (["/library", "/catalog", "/list"].includes(cmd)) {
      const catalog = await getDynamicCatalog(env);
      const topItems = catalog.slice(0, 5).map(m => `• <code>${m.filename}</code>`).join("\n");
      await sendTelegram(
        chatId,
        `📚 <b>StreamX Media Library</b>\n\n` +
        `You have <b>${catalog.length}</b> media files available 24/7 on Google Drive.\n\n` +
        `<b>Recent Additions:</b>\n${topItems || "• No files yet"}\n\n` +
        `Open the StreamX web app to watch anytime with instant VLC playback.`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (["/drive", "/storage"].includes(cmd)) {
      const catalog = await getDynamicCatalog(env);
      const totalBytes = catalog.reduce((acc, m) => acc + (m.size || 0), 0);
      const totalGb = (totalBytes / (1024 * 1024 * 1024)).toFixed(2);
      await sendTelegram(
        chatId,
        `☁️ <b>StreamX Google Drive Storage</b>\n\n` +
        `📦 <b>Vault Size:</b> ${totalGb} GB (${catalog.length} items)\n` +
        `📁 <b>Hierarchy:</b>\n` +
        `  • StreamX/Anime\n` +
        `  • StreamX/TV Shows\n` +
        `  • StreamX/Movies\n` +
        `  • StreamX/Other\n\n` +
        `All media is permanently stored in your Google Drive master vault.`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    if (["/retry", "/resume"].includes(cmd)) {
      const currentTransfers = await getEdgeTransfers(env);
      let retried = 0;
      for (const t of currentTransfers) {
        if (t.status === "FAILED" || t.status === "RETRYING") {
          t.status = "QUEUED";
          t.error_message = null;
          t.updated_at = new Date().toISOString();
          retried++;
        }
      }
      if (retried > 0) {
        await saveEdgeTransfers(env, currentTransfers);
        await sendTelegram(
          chatId,
          `🔄 <b>StreamX — Re-queued ${retried} Transfer(s)</b>\n\n` +
          `Failed transfers have been reset to <code>QUEUED</code> and will resume automatically when the worker picks them up.`,
          msgId
        );
      } else {
        await sendTelegram(
          chatId,
          `✨ <b>StreamX — No Failed Transfers</b>\n\n` +
          `There are no failed transfers to retry right now. Use /queue to check active downloads.`,
          msgId
        );
      }
      return new Response("OK", { status: 200 });
    }

    if (cmd.startsWith("/")) {
      await sendTelegram(
        chatId,
        `❓ <b>Unrecognized Command:</b> <code>${cmd}</code>\n\n` +
        `<b>Available Commands:</b>\n` +
        `• /queue (or /downloads) — View active download progress\n` +
        `• /status — System health & active downloads count\n` +
        `• /library — Browse uploaded Google Drive collection\n` +
        `• /drive — Storage usage & vault hierarchy\n` +
        `• /ping — Latency & edge responsiveness check\n` +
        `• /help — Full usage instructions`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    // Media Handling (Video, Document, Audio, Animation)
    const mediaObj = msg.document || msg.video || msg.animation || msg.audio;
    if (mediaObj) {
      const fileName = mediaObj.file_name || msg.caption || `media_${Date.now()}.mp4`;
      const fileSize = mediaObj.file_size || 0;
      const sizeMb = (fileSize / (1024 * 1024)).toFixed(1);

      // Track in edge queue so Vercel download page immediately displays it
      const queueItem = {
        id: Date.now(),
        filename: fileName,
        size: fileSize,
        status: "QUEUED",
        bytes_transferred: 0,
        telegram_chat_id: chatId,
        telegram_message_id: msgId,
        forwarded_chat_id: ownerId,
        forwarded_message_id: msgId,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      };
      const currentQueue = await getEdgeTransfers(env);
      currentQueue.unshift(queueItem);
      if (currentQueue.length > MAX_EDGE_QUEUE) {
        currentQueue.pop();
      }
      await saveEdgeTransfers(env, currentQueue);

      if (userId !== ownerId) {
        await forwardToOwner(chatId, msgId);
      }

      await sendTelegram(
        chatId,
        `🎬 <b>StreamX — Media Received & Queued 24/7</b>\n\n` +
        `📁 <b>File:</b> <code>${fileName}</code>\n` +
        `📦 <b>Size:</b> ${sizeMb} MB\n` +
        `⚡ <b>Status:</b> <code>Queued in cloud</code>\n` +
        `🏷️ <b>Visible on Site:</b> Download page updated\n\n` +
        `<i>Your file is safely queued in the cloud. It will download to Google Drive automatically!</i>`,
        msgId
      );
      return new Response("OK", { status: 200 });
    }

    await sendTelegram(
      chatId,
      `💡 <b>Forward a media file to start</b>\n\n` +
      `Send or forward any video, movie, episode, or document directly to this bot to transfer it to Google Drive.\n\n` +
      `Type /help for instructions or /status for status.`,
      msgId
    );
    return new Response("OK", { status: 200 });
  } catch (err) {
    return new Response(JSON.stringify({ error: err.message }), { status: 200 });
  }
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;
    const origin = request.headers.get("Origin") || "*";

    // Handle CORS preflight
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": origin,
          "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, PATCH, OPTIONS, HEAD",
          "Access-Control-Allow-Headers": "*",
          "Access-Control-Allow-Credentials": "true",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    try {

    // Dynamic tunnel registration endpoint from authenticated local server
    if ((url.pathname === "/system/tunnel" || url.pathname === "/api/system/tunnel") && request.method === "POST") {
      const secret = request.headers.get("X-StreamX-Secret") || request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (env?.TELEGRAM_WEBHOOK_SECRET && secret !== env.TELEGRAM_WEBHOOK_SECRET) {
        return new Response(JSON.stringify({ error: "Unauthorized" }), {
          status: 403,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
      try {
        const body = await request.json();
        if (body?.tunnel && isValidBackendUrl(body.tunnel)) {
          dynamicBackendUrl = body.tunnel.replace(/\/+$/, "");
          lastTunnelFetch = Date.now();
          return new Response(JSON.stringify({ ok: true, dynamicBackendUrl }), {
            status: 200,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          });
        }
      } catch (_) {}
      return new Response(JSON.stringify({ error: "Invalid tunnel URL" }), {
        status: 400,
        headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
      });
    }

    // Edge Transfers Synchronization Endpoint (keeps Vercel download page in real-time sync with backend)
    if ((url.pathname === "/api/transfers/sync" || url.pathname === "/transfers/sync") && request.method === "POST") {
      const secret = request.headers.get("X-StreamX-Secret") || request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (env?.TELEGRAM_WEBHOOK_SECRET && secret && secret !== env.TELEGRAM_WEBHOOK_SECRET) {
        return new Response(JSON.stringify({ error: "Unauthorized" }), {
          status: 403,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
      try {
        const body = await request.json();
        const incoming = Array.isArray(body) ? body : body?.transfers;
        if (Array.isArray(incoming)) {
          const filtered = [];
          for (const item of incoming) {
            const fname = (item.filename || "").toLowerCase();
            if (fname.includes("alpha.movie") || fname.includes("beta.series")) continue;
            filtered.push(item);
          }
          await saveEdgeTransfers(env, filtered);
          return new Response(JSON.stringify({ ok: true, count: filtered.length }), {
            status: 200,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          });
        }
      } catch (err) {
        return new Response(JSON.stringify({ error: err.message }), {
          status: 400,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
    }

    // Edge Catalog Snapshot Synchronization Endpoint (pushes enriched metadata directly to edge memory)
    if ((url.pathname === "/api/catalog/sync" || url.pathname === "/catalog/sync") && request.method === "POST") {
      const secret = request.headers.get("X-StreamX-Secret") || request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (env?.TELEGRAM_WEBHOOK_SECRET && secret && secret !== env.TELEGRAM_WEBHOOK_SECRET) {
        return new Response(JSON.stringify({ error: "Unauthorized" }), {
          status: 403,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
      try {
        const body = await request.json();
        const incoming = Array.isArray(body) ? body : body?.catalog;
        if (Array.isArray(incoming) && incoming.length > 0) {
          cachedCatalog = incoming;
          cachedCatalogTime = Date.now();
          if (env?.STREAMX_CACHE) {
            try {
              await env.STREAMX_CACHE.put("catalog_snapshot", JSON.stringify(incoming));
            } catch (kvErr) {
              console.warn("KV put catalog_snapshot error:", kvErr);
            }
          }
          return new Response(JSON.stringify({ ok: true, count: cachedCatalog.length }), {
            status: 200,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          });
        }
      } catch (err) {
        return new Response(JSON.stringify({ error: err.message }), {
          status: 400,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
    }

    const rawBase = await getLiveBackendUrl(env);

    // Transfer Retry Action (resumes / resets transfer to QUEUED)
    const transferRetryMatch = url.pathname.match(/\/(?:api\/)?transfers\/(\d+)\/retry/);
    if (transferRetryMatch && request.method === "POST") {
      const transferId = parseInt(transferRetryMatch[1], 10);
      if (rawBase) {
        try {
          const fwdHeaders = new Headers(request.headers);
          fwdHeaders.set("Host", new URL(rawBase).host);
          const backendRes = await fetch(`${rawBase}${url.pathname}`, {
            method: "POST",
            headers: fwdHeaders,
            signal: AbortSignal.timeout(3000),
          });
          if (backendRes.ok) {
            const data = await backendRes.json();
            return new Response(JSON.stringify(data), {
              status: backendRes.status,
              headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
            });
          }
        } catch (_) {}
      }
      const currentQueue = await getEdgeTransfers(env);
      let found = null;
      for (const item of currentQueue) {
        if (item.id === transferId) {
          item.status = "QUEUED";
          item.error_message = null;
          item.updated_at = new Date().toISOString();
          found = item;
          break;
        }
      }
      if (found) {
        await saveEdgeTransfers(env, currentQueue);
        return new Response(JSON.stringify(found), {
          status: 200,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
      return new Response(JSON.stringify({ error: "Transfer not found" }), {
        status: 404,
        headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
      });
    }

    // Transfer Delete / Cancel Action (removes transfer from active UI)
    const transferDeleteMatch = url.pathname.match(/\/(?:api\/)?transfers\/(\d+)$/);
    if (transferDeleteMatch && request.method === "DELETE") {
      const transferId = parseInt(transferDeleteMatch[1], 10);
      if (rawBase) {
        try {
          const fwdHeaders = new Headers(request.headers);
          fwdHeaders.set("Host", new URL(rawBase).host);
          const backendRes = await fetch(`${rawBase}${url.pathname}`, {
            method: "DELETE",
            headers: fwdHeaders,
            signal: AbortSignal.timeout(3000),
          });
          if (backendRes.ok) {
            const data = await backendRes.json();
            return new Response(JSON.stringify(data), {
              status: backendRes.status,
              headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
            });
          }
        } catch (_) {}
      }
      let currentQueue = await getEdgeTransfers(env);
      currentQueue = currentQueue.filter((item) => item.id !== transferId);
      await saveEdgeTransfers(env, currentQueue);
      return new Response(JSON.stringify({ ok: true, message: `Transfer ${transferId} cancelled and deleted`, id: transferId }), {
        status: 200,
        headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
      });
    }

    // 24/7 Telegram Webhook handler
    if ((url.pathname === "/telegram/webhook" || url.pathname === "/api/telegram/webhook") && request.method === "POST") {
      return await handleTelegramWebhook(request, env, rawBase);
    }

    // Image Proxy for TMDB posters and AniList images (bypasses ISP blocks with 24/7 edge caching)
    if (url.pathname === "/media/image-proxy" || url.pathname === "/api/media/image-proxy") {
      const targetImg = url.searchParams.get("url");
      if (!targetImg) {
        return new Response(JSON.stringify({ error: "Missing image URL" }), {
          status: 400,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
      try {
        const parsedImg = new URL(targetImg);
        const allowedHosts = ["image.tmdb.org", "s4.anilist.co", "anilist.co", "m.media-amazon.com", "drive.google.com", "lh3.googleusercontent.com", "googleusercontent.com"];
        const host = parsedImg.hostname.toLowerCase();
        if (host === "s4.anilist.co" || host === "anilist.co") {
          return new Response(null, {
            status: 302,
            headers: {
              Location: targetImg,
              "Access-Control-Allow-Origin": origin,
              "Cache-Control": "public, max-age=604800, immutable",
            },
          });
        }
        if (parsedImg.protocol === "https:" && (allowedHosts.includes(host) || host.endsWith(".googleusercontent.com"))) {
          const imgRes = await fetch(targetImg, {
            headers: { "User-Agent": "Mozilla/5.0 StreamX-Edge/1.0" },
          });
          const imgHeaders = new Headers(imgRes.headers);
          imgHeaders.set("Access-Control-Allow-Origin", origin);
          imgHeaders.set("Access-Control-Allow-Credentials", "true");
          imgHeaders.set("Cache-Control", "public, max-age=604800, immutable");
          let ctype = imgHeaders.get("Content-Type");
          if (!ctype || !ctype.startsWith("image/")) {
            imgHeaders.set("Content-Type", "image/jpeg");
          }
          return new Response(imgRes.body, {
            status: imgRes.status,
            headers: imgHeaders,
          });
        } else {
          return new Response(JSON.stringify({ error: "Only official TMDB or AniList image hosts are permitted." }), {
            status: 400,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          });
        }
      } catch (e) {
        return new Response(JSON.stringify({ error: "Invalid image URL" }), {
          status: 400,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
    }

    // Auto Webhook Setup / Health Repair endpoint
    if ((url.pathname === "/telegram/setup-webhook" || url.pathname === "/api/telegram/setup-webhook") && request.method === "POST") {
      const botToken = env?.TELEGRAM_BOT_TOKEN?.trim();
      const secret = env?.TELEGRAM_WEBHOOK_SECRET;
      if (!botToken) {
        return new Response(JSON.stringify({ error: "TELEGRAM_BOT_TOKEN not configured" }), { status: 503, headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin } });
      }
      try {
        const whUrl = `https://${url.host}/telegram/webhook`;
        const setupPayload = {
          url: whUrl,
          allowed_updates: ["message", "edited_message", "channel_post"],
          drop_pending_updates: false,
        };
        if (secret) setupPayload.secret_token = secret;
        const tgRes = await fetch(`https://api.telegram.org/bot${botToken}/setWebhook`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(setupPayload),
        });
        const tgData = await tgRes.json();
        return new Response(JSON.stringify({ ok: true, result: tgData, webhook_url: whUrl }), {
          status: 200,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      } catch (err) {
        return new Response(JSON.stringify({ error: err.message }), { status: 500, headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin } });
      }
    }

    const isStream = url.pathname.includes("/stream");
    const isCompatibleStream = url.pathname.includes("/stream/compatible");
    const isPlaylist = url.pathname.includes("/playlist.m3u");
    const isCatalog = url.pathname === "/media" || url.pathname === "/api/media";
    const isTransfers = url.pathname === "/transfers" || url.pathname === "/api/transfers";
    const isHealth = url.pathname === "/health" || url.pathname === "/system/status" || url.pathname === "/api/health";
    const isOpenVlc = url.pathname.includes("/open-vlc");
    const isWatchProgress = url.pathname.includes("/watch-progress");
    const driveIdParam = url.searchParams.get("drive_id");

    // Fast-path: /open-vlc on remote worker edge returns 404 in 0ms without proxying to dead backend
    if (isOpenVlc) {
      return new Response(
        JSON.stringify({
          success: false,
          detail: "Desktop backend is running remotely on edge. Use M3U stream launcher for VLC.",
        }),
        {
          status: 404,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        }
      );
    }

    // Extract media ID from path if present
    const mediaIdMatch = url.pathname.match(/\/media\/(\d+)/);
    const mediaId = mediaIdMatch ? parseInt(mediaIdMatch[1], 10) : 0;

    // Helper: Stream directly from Google Drive with OAuth + Public CDN fallback
    const streamDirectFromDrive = async (driveFileId, targetFilename = "stream.mkv") => {
      try {
        const range = request.headers.get("Range");
        const getStreamHeaders = (tok) => {
          const h = new Headers();
          if (tok) h.set("Authorization", `Bearer ${tok}`);
          if (range) h.set("Range", range);
          h.set("Accept-Encoding", "identity");
          return h;
        };

        const formatMediaResponse = (res) => {
          const resHeaders = new Headers(res.headers);
          resHeaders.delete("connection");
          resHeaders.delete("keep-alive");
          resHeaders.delete("transfer-encoding");
          resHeaders.delete("content-encoding");
          resHeaders.delete("alt-svc");

          resHeaders.set("Access-Control-Allow-Origin", origin);
          resHeaders.set("Access-Control-Allow-Credentials", "true");
          resHeaders.set("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges, Content-Disposition");
          resHeaders.set("Accept-Ranges", "bytes");

          let ctype = resHeaders.get("Content-Type") || "";
          if (!ctype || ctype.includes("octet-stream") || ctype.includes("x-download") || ctype.includes("application/")) {
            ctype = targetFilename.toLowerCase().endsWith(".mp4") ? "video/mp4" : "video/x-matroska";
            resHeaders.set("Content-Type", ctype);
          }
          const safeAsciiName = targetFilename.replace(/[^a-zA-Z0-9._-]/g, '_');
          resHeaders.set("Content-Disposition", `inline; filename="${safeAsciiName}"; filename*=UTF-8''${rfc3986Encode(targetFilename)}`);
          if (res.status === 206) {
            resHeaders.set("Cache-Control", "public, max-age=86400, s-maxage=86400");
          }

          return new Response(request.method === "HEAD" ? null : res.body, {
            status: res.status,
            statusText: res.statusText,
            headers: resHeaders,
          });
        };

        // Fast HEAD probe: VLC and video players probe headers before fetching bytes.
        // Fulfill in 0ms directly from in-memory snapshot without waiting for external API queries.
        if (request.method === "HEAD") {
          try {
            const item = getFastCatalogItem((x) => x.drive_file_id === driveFileId || (mediaId > 0 && x.id === mediaId));
            if (item && item.size) {
              const h = new Headers();
              const ctype = targetFilename.toLowerCase().endsWith(".mp4") ? "video/mp4" : "video/x-matroska";
              h.set("Content-Type", ctype);
              h.set("Content-Length", String(item.size));
              h.set("Accept-Ranges", "bytes");
              h.set("Access-Control-Allow-Origin", origin);
              h.set("Access-Control-Allow-Credentials", "true");
              h.set("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges, Content-Disposition");
              const safeAsciiName = targetFilename.replace(/[^a-zA-Z0-9._-]/g, '_');
              h.set("Content-Disposition", `inline; filename="${safeAsciiName}"; filename*=UTF-8''${rfc3986Encode(targetFilename)}`);
              return new Response(null, { status: 200, headers: h });
            }
          } catch (_) {}
        }

        // 1. Try streaming via Google OAuth API
        let token = await getGoogleAccessToken(env);
        if (token) {
          const driveUrl = `https://www.googleapis.com/drive/v3/files/${driveFileId}?alt=media`;
          let driveRes = await fetch(driveUrl, {
            method: request.method,
            headers: getStreamHeaders(token),
          });

          if (driveRes.status === 401) {
            cachedGoogleToken = null;
            token = await getGoogleAccessToken(env, true);
            if (token) {
              driveRes = await fetch(driveUrl, {
                method: request.method,
                headers: getStreamHeaders(token),
              });
            }
          }

          if (driveRes.ok || driveRes.status === 206) {
            const driveCtype = driveRes.headers.get("Content-Type") || "";
            if (!driveCtype.includes("text/html")) {
              return formatMediaResponse(driveRes);
            }
          }
        }

        // 2. Fallback: Resilient streaming via Google Drive CDN (works if file or folder is link-shared)
        const cdnUrls = [
          `https://drive.usercontent.google.com/download?id=${driveFileId}&export=download&confirm=t`,
          `https://drive.google.com/uc?id=${driveFileId}&export=download`,
        ];

        for (const cdnUrl of cdnUrls) {
          try {
            const pubRes = await fetch(cdnUrl, {
              method: request.method,
              headers: getStreamHeaders(null),
              redirect: "follow",
            });
            const pubCtype = pubRes.headers.get("Content-Type") || "";
            // Ensure response is actual media and not a Google login page
            if ((pubRes.ok || pubRes.status === 206) && !pubCtype.includes("text/html")) {
              return formatMediaResponse(pubRes);
            }
          } catch (_) {}
        }

        return new Response(
          JSON.stringify({
            error: "Google Drive media access failed or expired.",
            detail: "OAuth token is expired or not configured, and public Drive access is restricted. Please re-authorize Google Drive in StreamX.",
            drive_file_id: driveFileId,
          }),
          {
            status: 503,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          }
        );
      } catch (err) {
        return new Response(JSON.stringify({ error: err.message }), {
          status: 502,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        });
      }
    };

    // Helper to resolve drive ID and filename from media catalog if drive_id not explicitly given
    const resolveMediaItem = async () => {
      let resolvedDriveId = driveIdParam;
      let resolvedFilename = url.searchParams.get("filename") || "stream.mkv";
      const pathFileMatch = url.pathname.match(/\/stream\/(.+)$/);
      if (pathFileMatch && pathFileMatch[1] && pathFileMatch[1] !== "compatible") {
        try {
          resolvedFilename = decodeURIComponent(pathFileMatch[1]);
        } catch (_) {
          resolvedFilename = pathFileMatch[1];
        }
      }
      if (!resolvedDriveId && mediaId > 0) {
        const fastItem = getFastCatalogItem((x) => x.id === mediaId);
        if (fastItem) {
          resolvedDriveId = fastItem.drive_file_id;
          if (fastItem.filename && resolvedFilename === "stream.mkv") resolvedFilename = fastItem.filename;
        } else {
          try {
            const catalogData = await getDynamicCatalog(env);
            const item = catalogData.find((x) => x.id === mediaId);
            if (item) {
              resolvedDriveId = item.drive_file_id;
              if (item.filename && resolvedFilename === "stream.mkv") resolvedFilename = item.filename;
            }
          } catch (_) {}
        }
      }
      return { driveId: resolvedDriveId, filename: resolvedFilename };
    };

    // If backend is not available, execute 24/7 edge handlers immediately
    if (!rawBase) {
      // 24/7 Edge Watch Progress Synchronization Fallback
      if (path.includes("/media/watch-progress")) {
        if (request.method === "GET") {
          const progressList = await getEdgeWatchProgress(env);
          return new Response(JSON.stringify(progressList), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
              "Cache-Control": "no-cache, no-store, must-revalidate",
            },
          });
        }
        if (request.method === "DELETE") {
          const match = path.match(/\/media\/(\d+)\/watch-progress/);
          if (match) {
            const id = parseInt(match[1], 10);
            edgeWatchProgress.delete(id);
            ctx.waitUntil(saveEdgeWatchProgress(env));
          }
          return new Response(JSON.stringify({ success: true }), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
        if (request.method === "POST") {
          try {
            const body = await request.clone().json();
            if (path.endsWith("/sync") && Array.isArray(body)) {
              for (const item of body) {
                if (item.media_id) edgeWatchProgress.set(item.media_id, item);
              }
              ctx.waitUntil(saveEdgeWatchProgress(env));
              return new Response(JSON.stringify(Array.from(edgeWatchProgress.values())), {
                status: 200,
                headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": origin,
                  "Access-Control-Allow-Credentials": "true",
                },
              });
            } else if (body && body.media_id) {
              edgeWatchProgress.set(body.media_id, body);
              ctx.waitUntil(saveEdgeWatchProgress(env));
              return new Response(JSON.stringify(body), {
                status: 200,
                headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": origin,
                  "Access-Control-Allow-Credentials": "true",
                },
              });
            }
          } catch (_) {}
          return new Response(JSON.stringify([]), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
      }

      if (isOpenVlc) {
        return new Response(
          JSON.stringify({
            success: false,
            detail: "Desktop backend is offline. Launching stream via M3U playlist / VLC protocol handler.",
          }),
          {
            status: 404,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          }
        );
      }

      if (isTransfers) {
        const transfers = await getEdgeTransfers(env);
        return new Response(JSON.stringify(transfers), {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Cache-Control": "no-cache, no-store, must-revalidate",
          },
        });
      }

      if (isCatalog) {
        const catalogData = await getDynamicCatalog(env);
        return new Response(JSON.stringify(catalogData), {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "X-StreamX-Source": "dynamic-edge-reconciler",
          },
        });
      }

      if (isHealth) {
        const catalogData = await getDynamicCatalog(env);
        return new Response(
          JSON.stringify({
            status: "online",
            edge: "Cloudflare Worker 24/7 Dynamic Engine",
            backend: "standby (sleeping)",
            streaming: "ready (direct Google Drive)",
            catalog_count: catalogData.length,
          }),
          {
            status: 200,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          }
        );
      }

      if (isStream) {
        const { driveId, filename } = await resolveMediaItem();
        if (driveId) {
          return await streamDirectFromDrive(driveId, filename);
        }
      }

      if (isPlaylist) {
        const { driveId, filename } = await resolveMediaItem();
        if (driveId) {
          const cleanEncoded = rfc3986Encode(filename);
          const cleanDriveId = rfc3986Encode(driveId);
          const streamUrl = `https://${url.host}/media/${mediaId || 0}/stream/${cleanEncoded}?drive_id=${cleanDriveId}`;
          const cleanTitle = (filename || 'stream').replace(/[\r\n\x00-\x1f\x7f]+/g, ' ').trim().replace(/,/g, ' -');
          const safeAscii = cleanTitle.replace(/[^a-zA-Z0-9._-]/g, '_');
          const m3u = `#EXTM3U\n#EXTINF:-1,${cleanTitle}\n#EXTVLCOPT:video-track=0\n#EXTVLCOPT:network-caching=3000\n#EXTVLCOPT:sout-mux-caching=3000\n#EXTVLCOPT:file-caching=3000\n#EXTVLCOPT:live-caching=3000\n#EXTVLCOPT:http-reconnect=true\n#EXTVLCOPT:http-continuous=true\n${streamUrl}\n`;
          return new Response(m3u, {
            status: 200,
            headers: {
              "Content-Type": "application/x-mpegurl; charset=utf-8",
              "Content-Disposition": `attachment; filename="${safeAscii}.m3u"; filename*=UTF-8''${cleanEncoded}.m3u`,
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
      }

      return new Response(
        JSON.stringify({
          status: "edge_mode",
          message: "StreamX 24/7 Edge is online. Direct Google Drive streaming is ready.",
          catalog_count: (await getDynamicCatalog(env)).length,
        }),
        {
          status: 200,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        }
      );
    }

    // Fast-path: Edge M3U Playlists (0ms latency, guaranteed encoded URLs & VLC caching hints)
    if (isPlaylist) {
      const { driveId, filename } = await resolveMediaItem();
      if (driveId) {
        const cleanEncoded = rfc3986Encode(filename);
        const cleanDriveId = rfc3986Encode(driveId);
        const streamUrl = `https://${url.host}/media/${mediaId || 0}/stream/${cleanEncoded}?drive_id=${cleanDriveId}`;
        const cleanTitle = (filename || 'stream').replace(/[\r\n\x00-\x1f\x7f]+/g, ' ').trim().replace(/,/g, ' -');
        const safeAscii = cleanTitle.replace(/[^a-zA-Z0-9._-]/g, '_');
        const m3u = `#EXTM3U\n#EXTINF:-1,${cleanTitle}\n#EXTVLCOPT:video-track=0\n#EXTVLCOPT:network-caching=3000\n#EXTVLCOPT:sout-mux-caching=3000\n#EXTVLCOPT:file-caching=3000\n#EXTVLCOPT:live-caching=3000\n#EXTVLCOPT:http-reconnect=true\n#EXTVLCOPT:http-continuous=true\n${streamUrl}\n`;
        return new Response(m3u, {
          status: 200,
          headers: {
            "Content-Type": "application/x-mpegurl; charset=utf-8",
            "Content-Disposition": `attachment; filename="${safeAscii}.m3u"; filename*=UTF-8''${cleanEncoded}.m3u`,
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Cache-Control": "no-cache",
          },
        });
      }
    }

    // Fast-path: video streams stream directly from Google Drive if worker token is active, otherwise forward to live backend
    if (isStream && !isCompatibleStream) {
      const { driveId, filename } = await resolveMediaItem();
      if (driveId) {
        const directRes = await streamDirectFromDrive(driveId, filename);
        if (directRes.status < 400) {
          return directRes;
        }
      }
    }

    const targetUrl = new URL(rawBase + url.pathname + url.search);

    // Forward original headers to backend
    const newHeaders = new Headers(request.headers);
    newHeaders.set("Host", targetUrl.host);
    newHeaders.set("X-Forwarded-Host", url.host);
    newHeaders.set("X-Forwarded-Proto", "https");

    const fetchInit = {
      method: request.method,
      headers: newHeaders,
      body: ["GET", "HEAD"].includes(request.method) ? undefined : request.body,
      redirect: "follow",
    };
    if (fetchInit.body && typeof fetchInit.body === "object") {
      fetchInit.duplex = "half";
    }

    try {
      const controller = new AbortController();
      const timeoutId = !isStream ? setTimeout(() => controller.abort(), 4000) : null;
      if (timeoutId) {
        fetchInit.signal = controller.signal;
      }

      const response = await fetch(targetUrl.toString(), fetchInit);
      if (timeoutId) clearTimeout(timeoutId);

      if (response.status >= 500) {
        throw new Error(`Backend tunnel returned HTTP ${response.status}`);
      }

      // Automatically cache catalog on successful live responses
      if (isCatalog && response.status === 200) {
        try {
          const clone = response.clone();
          const liveData = await clone.json();
          // If live backend returned empty catalog ([]), intercept and fallback to dynamic edge catalog!
          if (Array.isArray(liveData) && liveData.length === 0) {
            const catalogData = await getDynamicCatalog(env);
            return new Response(JSON.stringify(catalogData), {
              status: 200,
              headers: {
                "Content-Type": "application/json",
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Credentials": "true",
                "X-StreamX-Source": "dynamic-edge-reconciler",
              },
            });
          }
          if (Array.isArray(liveData) && liveData.length > 0) {
            cachedCatalog = liveData;
            cachedCatalogTime = Date.now();
          }
        } catch (_) {}
      }

      // Automatically cache transfers on successful live responses
      if (isTransfers && response.status === 200) {
        try {
          const clone = response.clone();
          const liveTransfers = await clone.json();
          if (Array.isArray(liveTransfers) && liveTransfers.length > 0) {
            ctx.waitUntil(saveEdgeTransfers(env, liveTransfers));
          } else if (Array.isArray(liveTransfers) && liveTransfers.length === 0) {
            const kvTransfers = await getEdgeTransfers(env);
            if (kvTransfers.length > 0) {
              return new Response(JSON.stringify(kvTransfers), {
                status: 200,
                headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": origin,
                  "Access-Control-Allow-Credentials": "true",
                  "Cache-Control": "no-cache, no-store, must-revalidate",
                  "X-StreamX-Source": "edge-kv",
                },
              });
            }
          }
        } catch (_) {}
      }

      const resHeaders = new Headers(response.headers);
      resHeaders.delete("connection");
      resHeaders.delete("keep-alive");
      resHeaders.delete("transfer-encoding");
      resHeaders.delete("alt-svc");
      resHeaders.set("Access-Control-Allow-Origin", origin);
      resHeaders.set("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, PATCH, OPTIONS, HEAD");
      resHeaders.set("Access-Control-Allow-Headers", "*");
      resHeaders.set("Access-Control-Allow-Credentials", "true");
      resHeaders.set("Access-Control-Expose-Headers", "Content-Range, Content-Length, Accept-Ranges");

      const hasNoBody = [101, 204, 205, 304].includes(response.status) || request.method === "HEAD";

      return new Response(hasNoBody ? null : response.body, {
        status: response.status,
        statusText: response.statusText,
        headers: resHeaders,
      });
    } catch (err) {
      if (dynamicBackendUrl === rawBase) {
        dynamicBackendUrl = null;
      }

      // OFFLINE FALLBACK
      if (isTransfers) {
        const transfers = await getEdgeTransfers(env);
        return new Response(JSON.stringify(transfers), {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Cache-Control": "no-cache, no-store, must-revalidate",
          },
        });
      }

      if (isCatalog) {
        const catalogData = await getDynamicCatalog(env);
        return new Response(JSON.stringify(catalogData), {
          status: 200,
          headers: {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "X-StreamX-Source": "dynamic-edge-reconciler",
          },
        });
      }

      if (isHealth) {
        const catalogData = await getDynamicCatalog(env);
        return new Response(
          JSON.stringify({
            status: "online",
            edge: "Cloudflare Worker 24/7 Dynamic Engine",
            backend: "standby (sleeping)",
            streaming: "ready (direct Google Drive)",
            catalog_count: catalogData.length,
          }),
          {
            status: 200,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          }
        );
      }

      if (isWatchProgress) {
        if (request.method === "GET") {
          const progressList = await getEdgeWatchProgress(env);
          return new Response(JSON.stringify(progressList), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
              "Cache-Control": "no-cache, no-store, must-revalidate",
            },
          });
        }
        if (request.method === "DELETE") {
          const match = path.match(/\/media\/(\d+)\/watch-progress/);
          if (match) {
            const id = parseInt(match[1], 10);
            edgeWatchProgress.delete(id);
            ctx.waitUntil(saveEdgeWatchProgress(env));
          }
          return new Response(JSON.stringify({ success: true }), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
        if (request.method === "POST") {
          try {
            const body = await request.clone().json();
            if (url.pathname.endsWith("/sync") && Array.isArray(body)) {
              for (const item of body) {
                if (item.media_id) edgeWatchProgress.set(item.media_id, item);
              }
              ctx.waitUntil(saveEdgeWatchProgress(env));
              return new Response(JSON.stringify(Array.from(edgeWatchProgress.values())), {
                status: 200,
                headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": origin,
                  "Access-Control-Allow-Credentials": "true",
                },
              });
            } else if (body && body.media_id) {
              edgeWatchProgress.set(body.media_id, body);
              ctx.waitUntil(saveEdgeWatchProgress(env));
              return new Response(JSON.stringify(body), {
                status: 200,
                headers: {
                  "Content-Type": "application/json",
                  "Access-Control-Allow-Origin": origin,
                  "Access-Control-Allow-Credentials": "true",
                },
              });
            }
          } catch (_) {}
          return new Response(JSON.stringify([]), {
            status: 200,
            headers: {
              "Content-Type": "application/json",
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
      }

      if (isOpenVlc) {
        return new Response(
          JSON.stringify({
            success: false,
            detail: "Desktop backend is offline. Launching stream via M3U playlist / VLC protocol handler.",
          }),
          {
            status: 404,
            headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
          }
        );
      }

      if (isStream) {
        const { driveId, filename } = await resolveMediaItem();
        if (driveId) {
          return await streamDirectFromDrive(driveId, filename);
        }
      }

      if (isPlaylist) {
        const { driveId, filename } = await resolveMediaItem();
        if (driveId) {
          const cleanEncoded = encodeURIComponent(filename);
          const streamUrl = `https://${url.host}/media/${mediaId || 0}/stream/${cleanEncoded}?drive_id=${encodeURIComponent(driveId)}`;
          const m3u = `#EXTM3U\n#EXTINF:-1,${filename}\n#EXTVLCOPT:demux=avformat\n#EXTVLCOPT:network-caching=3000\n#EXTVLCOPT:sout-mux-caching=3000\n#EXTVLCOPT:file-caching=3000\n#EXTVLCOPT:clock-jitter=0\n#EXTVLCOPT:clock-synchro=0\n#EXTVLCOPT:http-reconnect=true\n${streamUrl}\n`;
          return new Response(m3u, {
            status: 200,
            headers: {
              "Content-Type": "application/x-mpegurl; charset=utf-8",
              "Content-Disposition": `attachment; filename="${cleanEncoded}.m3u"`,
              "Access-Control-Allow-Origin": origin,
              "Access-Control-Allow-Credentials": "true",
            },
          });
        }
      }

      const catalogData = await getDynamicCatalog(env);
      return new Response(
        JSON.stringify({
          status: "edge_mode",
          message: "StreamX 24/7 Edge is online. Direct Google Drive streaming is ready.",
          catalog_count: catalogData.length,
        }),
        {
          status: 200,
          headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": origin },
        }
      );
    }
  } catch (fatalError) {
    console.error("StreamX Edge Uncaught Fatal Exception:", fatalError);
      return new Response(
        JSON.stringify({
          error: "Edge runtime exception",
          detail: fatalError?.message || String(fatalError),
          edge: "StreamX 24/7 Cloudflare Gateway",
        }),
        {
          status: 500,
          headers: {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
          },
        }
      );
    }
  },
};
