.pragma library

var MAX_JSON_BYTES = 65536
var MAX_TEXT_LEN = 160
var MAX_TOOLTIP_LEN = 220
var MAX_ERROR_LEN = 160
var MAX_URL_LEN = 256
var MAX_ID_LEN = 64
var MAX_TIMESTAMP_LEN = 64

var CONTROL_CHARS_RE = /[\u0000-\u001F\u007F-\u009F\u202A-\u202E\u2066-\u2069]/g
var HAS_UNSAFE_URL_CHARS_RE = /[\u0000-\u001F\u007F-\u009F\u202A-\u202E\u2066-\u2069\s<>"'`\\]/
var SAFE_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/
var SAFE_TIMESTAMP_RE = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/

var HTTPS_URL_RE = /^https:\/\/([A-Za-z0-9.-]+)(?::(\d{1,5}))?(?:\/[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]*)?$/
var LOCAL_HTTP_URL_RE = /^http:\/\/(127\.0\.0\.1|localhost)(?::(\d{1,5}))?(?:\/[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]*)?$/

var OVERALL_STATES = {
  stopped: true,
  starting: true,
  running: true,
  degraded: true,
  error: true
}

var SERVER_STATES = {
  stopped: true,
  starting: true,
  running: true,
  exited: true,
  error: true
}

var TUNNEL_MODES = {
  quick: true,
  named: true,
  none: true
}

var TUNNEL_STATES = {
  stopped: true,
  starting: true,
  connected: true,
  error: true
}

var MANAGED_BY_VALUES = {
  systemd: true,
  pid: true,
  none: true
}

function normalizeLimit(maxLen, fallback) {
  if (typeof maxLen === "number" && isFinite(maxLen) && maxLen > 0) {
    return Math.floor(maxLen)
  }
  return fallback
}

function truncateWithEllipsis(str, limit) {
  if (str.length <= limit) return str
  if (limit <= 1) return str.slice(0, limit)
  return str.slice(0, limit - 1).replace(/\s+$/, "") + "\u2026"
}

function stripControlChars(value) {
  var s = value === null || value === undefined ? "" : String(value)
  s = s.replace(CONTROL_CHARS_RE, " ")
  s = s.replace(/\s+/g, " ").trim()
  return s
}

function sanitizeText(value, maxLen) {
  var limit = normalizeLimit(maxLen, MAX_TEXT_LEN)
  var s = stripControlChars(value)
  return truncateWithEllipsis(s, limit)
}

// Neutralizes markup-significant characters (<, >, &) and control characters
// before passing dynamic text to Omarchy-owned AutoText sinks (e.g. tooltips
// or notifications). Uses visual homoglyphs so rich-text parsers cannot parse
// HTML tags or entities while remaining human-readable.
function neutralizeMarkup(value, maxLen) {
  var limit = normalizeLimit(maxLen, MAX_TEXT_LEN)
  var s = stripControlChars(value)
  s = s.replace(/&/g, "\uFF06")
  s = s.replace(/</g, "\u2039")
  s = s.replace(/>/g, "\u203A")
  return truncateWithEllipsis(s, limit)
}

function sanitizeId(value) {
  var s = stripControlChars(value)
  if (s.length === 0 || s.length > MAX_ID_LEN) return ""
  if (!SAFE_ID_RE.test(s)) return ""
  if (s.indexOf("..") !== -1) return ""
  return s
}

function sanitizeTimestamp(value) {
  var s = stripControlChars(value)
  if (s.length === 0 || s.length > MAX_TIMESTAMP_LEN) return ""
  if (!SAFE_TIMESTAMP_RE.test(s)) return ""
  return s
}

function parseIsoDate(value) {
  var ts = sanitizeTimestamp(value)
  if (!ts) return null
  var d = new Date(ts)
  if (isNaN(d.getTime())) return null
  return d
}

function validHost(host) {
  if (!host || host.length > 253) return false
  if (host.charAt(0) === "." || host.charAt(host.length - 1) === ".") return false
  if (host.indexOf("..") !== -1) return false
  if (host.charAt(0) === "-" || host.charAt(host.length - 1) === "-") return false
  var labels = host.split(".")
  for (var i = 0; i < labels.length; i++) {
    var label = labels[i]
    if (label.length === 0 || label.length > 63) return false
    if (label.charAt(0) === "-" || label.charAt(label.length - 1) === "-") return false
  }
  return true
}

function validPort(portStr) {
  if (!portStr) return true
  var n = Number(portStr)
  return isFinite(n) && Math.floor(n) === n && n >= 1 && n <= 65535
}

// Accepts ONLY https://... or http://127.0.0.1... / http://localhost...
// Rejects whitespace, control characters, javascript:/file:/data:, markup,
// userinfo, invalid hosts/ports, and strings longer than MAX_URL_LEN.
function sanitizeUrl(value) {
  if (typeof value !== "string") return ""
  var s = value.trim()
  if (s.length === 0 || s.length > MAX_URL_LEN) return ""
  if (HAS_UNSAFE_URL_CHARS_RE.test(s)) return ""

  var m = HTTPS_URL_RE.exec(s)
  if (m) {
    if (!validHost(m[1])) return ""
    if (!validPort(m[2])) return ""
    return s
  }

  m = LOCAL_HTTP_URL_RE.exec(s)
  if (m) {
    if (!validPort(m[2])) return ""
    return s
  }

  return ""
}

function clampInt(value, minVal, maxVal, fallback) {
  if (value === null || value === undefined || value === "") return fallback
  var n = Number(value)
  if (!isFinite(n)) return fallback
  n = Math.round(n)
  if (n < minVal) return minVal
  if (n > maxVal) return maxVal
  return n
}

function pickEnum(value, allowed, fallback) {
  var s = stripControlChars(value).toLowerCase()
  return allowed[s] === true ? s : fallback
}

function formatUptime(seconds) {
  var total = clampInt(seconds, 0, 315360000, 0)
  if (total < 60) {
    return total + "s"
  }
  if (total < 3600) {
    return Math.floor(total / 60) + "m"
  }
  if (total < 86400) {
    var hours = Math.floor(total / 3600)
    var mins = Math.floor((total % 3600) / 60)
    return mins > 0 ? (hours + "h " + mins + "m") : (hours + "h")
  }
  var days = Math.floor(total / 86400)
  var remHours = Math.floor((total % 86400) / 3600)
  return remHours > 0 ? (days + "d " + remHours + "h") : (days + "d")
}

function safeParseObject(rawText) {
  if (typeof rawText !== "string") return null
  if (rawText.length === 0 || rawText.length > MAX_JSON_BYTES) return null
  var trimmed = rawText.trim()
  if (trimmed.length === 0 || trimmed.charAt(0) !== "{") return null
  try {
    var parsed = JSON.parse(trimmed)
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null
    return parsed
  } catch (e) {
    return null
  }
}

function isPlainObject(val) {
  return Boolean(val) && typeof val === "object" && !Array.isArray(val)
}

function parseStatusJson(rawText) {
  var obj = safeParseObject(rawText)
  if (!obj) return null

  var hasCanonicalShape = ("overall" in obj) || ("server" in obj) || ("schema_version" in obj)
  if (!hasCanonicalShape) return null

  var srv = isPlainObject(obj.server) ? obj.server : {}
  var tun = isPlainObject(obj.tunnel) ? obj.tunnel : {}
  var wd = isPlainObject(obj.watchdog) ? obj.watchdog : {}
  var ag = isPlainObject(obj.agent) ? obj.agent : {}
  var bk = isPlainObject(obj.backups) ? obj.backups : {}

  var port = clampInt(srv.port, 1, 65535, 30000)
  var localUrl = sanitizeUrl(srv.local_url)
  if (!localUrl) {
    localUrl = "http://127.0.0.1:" + port
  }

  return {
    schemaVersion: clampInt(obj.schema_version, 1, 99, 1),
    updatedAt: sanitizeTimestamp(obj.updated_at || ""),
    overall: pickEnum(obj.overall, OVERALL_STATES, "stopped"),
    server: {
      state: pickEnum(srv.state, SERVER_STATES, "stopped"),
      healthy: srv.healthy === true,
      containerName: sanitizeId(srv.container_name || ""),
      image: sanitizeText(srv.image || "", 128),
      port: port,
      localUrl: localUrl,
      uptimeSeconds: clampInt(srv.uptime_seconds, 0, 315360000, 0),
      activeWorld: sanitizeText(srv.active_world || "", 80),
      foundryVersion: sanitizeText(srv.foundry_version || "", 32),
      error: sanitizeText(srv.error || "", MAX_ERROR_LEN)
    },
    tunnel: {
      enabled: tun.enabled !== undefined ? (tun.enabled === true) : true,
      mode: pickEnum(tun.mode, TUNNEL_MODES, "quick"),
      state: pickEnum(tun.state, TUNNEL_STATES, "stopped"),
      publicUrl: sanitizeUrl(tun.public_url || ""),
      error: sanitizeText(tun.error || "", MAX_ERROR_LEN)
    },
    watchdog: {
      running: wd.running === true,
      pid: clampInt(wd.pid, 1, 4194304, 0),
      managedBy: pickEnum(wd.managed_by, MANAGED_BY_VALUES, "none"),
      restartCount: clampInt(wd.restart_count, 0, 100000, 0),
      lastCheckAt: sanitizeTimestamp(wd.last_check_at || ""),
      escalationEnabled: wd.escalation_enabled === true,
      lastIncident: sanitizeText(wd.last_incident || "", MAX_ERROR_LEN)
    },
    agent: {
      active: ag.active === true,
      pid: clampInt(ag.pid, 1, 4194304, 0),
      windowAddress: sanitizeText(ag.window_address || "", 64),
      conversationId: sanitizeId(ag.conversation_id || ""),
      escalationEnabled: ag.escalation_enabled === true,
      lastDiagnosisAt: sanitizeTimestamp(ag.last_diagnosis_at || ""),
      lastDiagnosisSummary: sanitizeText(ag.last_diagnosis_summary || "", MAX_TEXT_LEN)
    },
    backups: {
      count: clampInt(bk.count, 0, 100000, 0),
      lastBackupAt: sanitizeTimestamp(bk.last_backup_at || ""),
      lastBackupId: sanitizeId(bk.last_backup_id || "")
    },
    credentialsConfigured: obj.credentials_configured === true
  }
}

function parseActionJson(rawText) {
  var obj = safeParseObject(rawText)
  if (!obj) {
    return {
      hasJson: false,
      ok: false,
      message: "",
      error: "",
      url: "",
      backupId: "",
      status: null
    }
  }

  var okVal = obj.ok === true || (obj.ok === undefined && !obj.error)
  var urlCandidate = sanitizeUrl(obj.url || obj.public_url || obj.invite_url || "")
  var nestedBackupId = isPlainObject(obj.backup) ? (obj.backup.id || "") : ""
  var backupId = sanitizeId(nestedBackupId || obj.backup_id || obj.id || "")
  var embeddedStatus = isPlainObject(obj.status)
    ? parseStatusJson(JSON.stringify(obj.status))
    : (("overall" in obj || "server" in obj) ? parseStatusJson(rawText) : null)

  return {
    hasJson: true,
    ok: okVal,
    message: sanitizeText(obj.message || "", MAX_TEXT_LEN),
    error: sanitizeText(obj.error || "", MAX_ERROR_LEN),
    url: urlCandidate,
    backupId: backupId,
    status: embeddedStatus
  }
}

function extractStartProblem(parsedAction) {
  if (!parsedAction || !parsedAction.status) return null
  var st = parsedAction.status
  var srvErr = st.server ? st.server.error : ""
  var tunErr = st.tunnel ? st.tunnel.error : ""
  var overall = st.overall || ""
  if (overall === "error" || srvErr !== "") {
    return {
      kind: "error",
      detail: srvErr || tunErr || parsedAction.error || parsedAction.message || ""
    }
  }
  if (overall === "degraded" || tunErr !== "") {
    return {
      kind: "warning",
      detail: tunErr || parsedAction.error || parsedAction.message || ""
    }
  }
  return null
}
