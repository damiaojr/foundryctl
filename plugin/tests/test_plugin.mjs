import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import test from "node:test"
import vm from "node:vm"
import { fileURLToPath } from "node:url"

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_DIR = path.resolve(__dirname, "..")

function loadSanitizeLibrary() {
  const srcPath = path.join(PLUGIN_DIR, "Sanitize.js")
  const raw = fs.readFileSync(srcPath, "utf8")
  assert.match(raw, /^\.pragma library\r?\n/, "Sanitize.js must begin with .pragma library")
  const stripped = raw.replace(/^\.pragma library\r?\n/, "")
  const sandbox = {}
  vm.createContext(sandbox)
  vm.runInContext(stripped, sandbox, { filename: "Sanitize.js" })
  return sandbox
}

const Sanitize = loadSanitizeLibrary()

test("neutralizeMarkup neutralizes HTML/QML markup and tracker img tags", () => {
  const payload = '<img src="https://example.invalid/tracker"><b>Foundry</b> & <i>Alert</i>'
  const out = Sanitize.neutralizeMarkup(payload)
  assert.equal(out.includes("<"), false)
  assert.equal(out.includes(">"), false)
  assert.equal(out.includes("&"), false)
  assert.equal(out.includes("Foundry"), true)
  assert.equal(out.includes("Alert"), true)
})

test("neutralizeMarkup strips C0/C1 control chars and bidi overrides", () => {
  const payload = "World\u0000\u0007\n\r\t\u001B[31m\u202ECampaign\u2066\u2069\u007F\u009F!"
  const out = Sanitize.neutralizeMarkup(payload)
  assert.equal(/[\u0000-\u001F\u007F-\u009F\u202A-\u202E\u2066-\u2069]/.test(out), false)
  assert.equal(out, "World [31m Campaign !")
})

test("neutralizeMarkup enforces max length cap with ellipsis", () => {
  const longStr = "A".repeat(300)
  const out = Sanitize.neutralizeMarkup(longStr, 24)
  assert.equal(out.length, 24)
  assert.equal(out.endsWith("\u2026"), true)
  assert.equal(Sanitize.neutralizeMarkup("ABC", 1), "A")
  assert.equal(Sanitize.neutralizeMarkup(null), "")
  assert.equal(Sanitize.neutralizeMarkup(undefined), "")
})

test("sanitizeText strips control chars, normalizes whitespace, and bounds length", () => {
  assert.equal(Sanitize.sanitizeText("  Curse\tof\nStrahd\u0007  ", 40), "Curse of Strahd")
  const truncated = Sanitize.sanitizeText("X".repeat(100), 10)
  assert.equal(truncated.length, 10)
  assert.equal(truncated.endsWith("\u2026"), true)
})

test("sanitizeUrl accepts valid https and local http URLs only", () => {
  assert.equal(
    Sanitize.sanitizeUrl("https://cobalt-dragon-42.trycloudflare.com"),
    "https://cobalt-dragon-42.trycloudflare.com"
  )
  assert.equal(
    Sanitize.sanitizeUrl("https://vtt.example.org:8443/join?world=strahd"),
    "https://vtt.example.org:8443/join?world=strahd"
  )
  assert.equal(
    Sanitize.sanitizeUrl("http://127.0.0.1:30000"),
    "http://127.0.0.1:30000"
  )
  assert.equal(
    Sanitize.sanitizeUrl("http://localhost:30000/setup"),
    "http://localhost:30000/setup"
  )
})

test("sanitizeUrl rejects unsafe schemes, non-local http, whitespace, control chars, markup, and oversize URLs", () => {
  const badUrls = [
    "",
    null,
    12345,
    "javascript:alert(1)",
    "JAVASCRIPT:alert(1)",
    "file:///etc/passwd",
    "data:text/html,<script>alert(1)</script>",
    "http://example.com:30000",
    "http://localhost.evil.com:30000",
    "http://127.0.0.1.evil.com:30000",
    "https://127.0.0.1@evil.com",
    "https://foo.trycloudflare.com/path with space",
    "https://foo.trycloudflare.com/\nnewline",
    "https://foo.trycloudflare.com/\u0000null",
    "https://foo.trycloudflare.com/<img src=x>",
    "https://foo.trycloudflare.com/\"quote\"",
    "https://..bad.example.com",
    "https://foo.trycloudflare.com:99999",
    "https://foo.trycloudflare.com/" + "a".repeat(260)
  ]
  for (const url of badUrls) {
    assert.equal(Sanitize.sanitizeUrl(url), "", `Expected URL to be rejected: ${String(url)}`)
  }
})

test("formatUptime produces concise durations", () => {
  assert.equal(Sanitize.formatUptime(0), "0s")
  assert.equal(Sanitize.formatUptime(-10), "0s")
  assert.equal(Sanitize.formatUptime("bad"), "0s")
  assert.equal(Sanitize.formatUptime(45), "45s")
  assert.equal(Sanitize.formatUptime(59), "59s")
  assert.equal(Sanitize.formatUptime(60), "1m")
  assert.equal(Sanitize.formatUptime(720), "12m")
  assert.equal(Sanitize.formatUptime(3600), "1h")
  assert.equal(Sanitize.formatUptime(8100), "2h 15m")
  assert.equal(Sanitize.formatUptime(86400), "1d")
  assert.equal(Sanitize.formatUptime(90000), "1d 1h")
})

test("parseStatusJson parses canonical status schema and sanitizes fields", () => {
  const payload = {
    schema_version: 1,
    updated_at: "2026-12-13T21:30:00Z",
    overall: "running",
    server: {
      state: "running",
      healthy: true,
      container_name: "foundryctl-server",
      image: "docker.io/felddy/foundryvtt:release",
      port: 30000,
      local_url: "http://127.0.0.1:30000",
      uptime_seconds: 8100,
      active_world: "Curse of\nStrahd",
      foundry_version: "12.331",
      error: null
    },
    tunnel: {
      enabled: true,
      mode: "quick",
      state: "connected",
      public_url: "https://cobalt-dragon.trycloudflare.com",
      error: null
    },
    watchdog: {
      running: true,
      pid: 4321,
      managed_by: "systemd",
      restart_count: 2,
      last_check_at: "2026-12-13T21:29:55Z",
      escalation_enabled: true,
      last_incident: null
    },
    agent: {
      active: true,
      pid: 9876,
      window_address: "0x55a1",
      conversation_id: "conv_1234",
      escalation_enabled: true,
      last_diagnosis_at: "2026-12-13T21:25:00Z",
      last_diagnosis_summary: "Tunnel recovered cleanly\u0007"
    },
    backups: {
      count: 4,
      last_backup_at: "2026-12-13T20:00:00Z",
      last_backup_id: "session_20261213_200000"
    },
    credentials_configured: true
  }

  const parsed = Sanitize.parseStatusJson(JSON.stringify(payload))
  assert.ok(parsed)
  assert.equal(parsed.overall, "running")
  assert.equal(parsed.server.state, "running")
  assert.equal(parsed.server.healthy, true)
  assert.equal(parsed.server.activeWorld, "Curse of Strahd")
  assert.equal(parsed.server.uptimeSeconds, 8100)
  assert.equal(parsed.server.localUrl, "http://127.0.0.1:30000")
  assert.equal(parsed.tunnel.publicUrl, "https://cobalt-dragon.trycloudflare.com")
  assert.equal(parsed.watchdog.running, true)
  assert.equal(parsed.watchdog.restartCount, 2)
  assert.equal(parsed.agent.active, true)
  assert.equal(parsed.agent.lastDiagnosisSummary, "Tunnel recovered cleanly")
  assert.equal(parsed.backups.count, 4)
  assert.equal(parsed.backups.lastBackupId, "session_20261213_200000")
  assert.equal(parsed.credentialsConfigured, true)
})

test("parseStatusJson rejects invalid, unrelated, or oversized JSON and strips malicious fields", () => {
  assert.equal(Sanitize.parseStatusJson(""), null)
  assert.equal(Sanitize.parseStatusJson("not json"), null)
  assert.equal(Sanitize.parseStatusJson("[]"), null)
  assert.equal(Sanitize.parseStatusJson("{}"), null)
  assert.equal(Sanitize.parseStatusJson('{"unrelated": true}'), null)
  assert.equal(
    Sanitize.parseStatusJson(JSON.stringify({ overall: "running", pad: "x".repeat(70000) })),
    null
  )

  const hostile = Sanitize.parseStatusJson(JSON.stringify({
    overall: "evil_state",
    server: {
      state: "<script>",
      port: 999999,
      local_url: "javascript:alert(1)",
      uptime_seconds: -500
    },
    tunnel: {
      mode: "bogus",
      state: "hacked",
      public_url: "http://evil.invalid/phish"
    },
    watchdog: {
      running: "yes",
      restart_count: -10
    },
    backups: {
      count: "NaN",
      last_backup_id: "../etc/passwd"
    }
  }))

  assert.ok(hostile)
  assert.equal(hostile.overall, "stopped")
  assert.equal(hostile.server.state, "stopped")
  assert.equal(hostile.server.port, 65535)
  assert.equal(hostile.server.localUrl, "http://127.0.0.1:65535")
  assert.equal(hostile.server.uptimeSeconds, 0)
  assert.equal(hostile.tunnel.mode, "quick")
  assert.equal(hostile.tunnel.state, "stopped")
  assert.equal(hostile.tunnel.publicUrl, "")
  assert.equal(hostile.watchdog.running, false)
  assert.equal(hostile.watchdog.restartCount, 0)
  assert.equal(hostile.backups.count, 0)
  assert.equal(hostile.backups.lastBackupId, "")
})

test("parseActionJson sanitizes CLI action responses including nested backup.id", () => {
  const nestedBackup = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    backup: { id: "20261213-213000-session" },
    pruned: []
  }))
  assert.equal(nestedBackup.hasJson, true)
  assert.equal(nestedBackup.ok, true)
  assert.equal(nestedBackup.backupId, "20261213-213000-session")

  const hostileBackup = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    backup: { id: "../etc/passwd" }
  }))
  assert.equal(hostileBackup.backupId, "")

  const okRes = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    backup_id: "session_20261213",
    url: "https://dice.trycloudflare.com"
  }))
  assert.equal(okRes.ok, true)
  assert.equal(okRes.backupId, "session_20261213")
  assert.equal(okRes.url, "https://dice.trycloudflare.com")

  const badRes = Sanitize.parseActionJson("broken")
  assert.equal(badRes.hasJson, false)
  assert.equal(badRes.ok, false)
  assert.equal(badRes.status, null)
})

test("extractStartProblem flags error and degraded start/restart payloads instead of false success", () => {
  const exitedContainer = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    overall: "error",
    server: { state: "exited", healthy: false, error: "Container exited with code 137" },
    tunnel: { state: "stopped", error: null }
  }))
  const exitedProblem = Sanitize.extractStartProblem(exitedContainer)
  assert.ok(exitedProblem)
  assert.equal(exitedProblem.kind, "error")
  assert.equal(exitedProblem.detail, "Container exited with code 137")

  const degradedTunnel = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    overall: "degraded",
    server: { state: "running", healthy: true, error: null },
    tunnel: { state: "error", error: "cloudflared handshake timed out" }
  }))
  const degradedProblem = Sanitize.extractStartProblem(degradedTunnel)
  assert.ok(degradedProblem)
  assert.equal(degradedProblem.kind, "warning")
  assert.equal(degradedProblem.detail, "cloudflared handshake timed out")

  const healthyStart = Sanitize.parseActionJson(JSON.stringify({
    ok: true,
    overall: "running",
    server: { state: "running", healthy: true, error: null },
    tunnel: { state: "connected", public_url: "https://dice.trycloudflare.com", error: null }
  }))
  assert.equal(Sanitize.extractStartProblem(healthyStart), null)
})

function extractPlaceholders(str) {
  const matches = str.match(/%\d+/g) || []
  return [...new Set(matches)].sort()
}

test("i18n catalogs have exact key parity, placeholder parity, and valid plural forms", () => {
  const locales = ["en", "pt-BR", "da"]
  const catalogs = {}
  for (const loc of locales) {
    const filePath = path.join(PLUGIN_DIR, "i18n", `${loc}.json`)
    assert.equal(fs.existsSync(filePath), true, `Missing i18n/${loc}.json`)
    catalogs[loc] = JSON.parse(fs.readFileSync(filePath, "utf8"))
  }

  const baseKeys = Object.keys(catalogs.en).sort()
  assert.ok(baseKeys.length > 20, "Expected complete i18n catalog")

  const allowedPluralKeys = {
    en: ["one", "other"],
    da: ["one", "other"],
    "pt-BR": ["one", "many", "other"]
  }

  for (const loc of locales) {
    const keys = Object.keys(catalogs[loc]).sort()
    assert.deepEqual(keys, baseKeys, `Key mismatch in i18n/${loc}.json`)

    for (const key of baseKeys) {
      const enVal = catalogs.en[key]
      const locVal = catalogs[loc][key]

      if (typeof enVal === "string") {
        assert.equal(typeof locVal, "string", `${loc}:${key} must be a string`)
        assert.ok(locVal.trim().length > 0, `${loc}:${key} must not be empty`)
        assert.deepEqual(
          extractPlaceholders(locVal),
          extractPlaceholders(enVal),
          `Placeholder mismatch in ${loc}:${key}`
        )
      } else {
        assert.equal(typeof locVal, "object", `${loc}:${key} must be a plural object`)
        assert.ok(locVal !== null && !Array.isArray(locVal), `${loc}:${key} must be a plain object`)
        const forms = Object.keys(locVal).sort()
        assert.deepEqual(
          forms,
          [...allowedPluralKeys[loc]].sort(),
          `Plural categories mismatch in ${loc}:${key}`
        )
        const expectedPlaceholders = extractPlaceholders(enVal.other)
        for (const form of forms) {
          assert.equal(typeof locVal[form], "string", `${loc}:${key}.${form} must be a string`)
          assert.ok(locVal[form].trim().length > 0, `${loc}:${key}.${form} must not be empty`)
          assert.deepEqual(
            extractPlaceholders(locVal[form]),
            expectedPlaceholders,
            `Placeholder mismatch in ${loc}:${key}.${form}`
          )
        }
      }
    }
  }
})

test("manifest.json conforms to Omarchy plugin schema", () => {
  const manifestPath = path.join(PLUGIN_DIR, "manifest.json")
  const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"))
  assert.equal(manifest.schemaVersion, 1)
  assert.equal(manifest.id, "anansi.foundryctl")
  assert.equal(manifest.name, "FoundryVTT Control")
  assert.ok(Array.isArray(manifest.kinds) && manifest.kinds.includes("bar-widget"))
  assert.equal(manifest.entryPoints.barWidget, "BarWidget.qml")
  assert.equal(manifest.barWidget.defaultSection, "tray")
  assert.equal(manifest.barWidget.allowMultiple, false)
  assert.equal(fs.existsSync(path.join(PLUGIN_DIR, manifest.entryPoints.barWidget)), true)
})

test("QML files follow Omarchy UI safety and command hygiene rules", () => {
  const plainTextQml = fs.readFileSync(path.join(PLUGIN_DIR, "PlainText.qml"), "utf8")
  assert.match(plainTextQml, /textFormat:\s*Text\.PlainText/)

  const barWidgetQml = fs.readFileSync(path.join(PLUGIN_DIR, "BarWidget.qml"), "utf8")
  assert.equal(/\bText\s*\{/.test(barWidgetQml), false, "BarWidget.qml should use PlainText instead of raw Text")
  assert.equal(/\bsh\s*-c\b/.test(barWidgetQml), false, "Must never invoke sh -c")
  assert.equal(/root\.bar\.run\s*\(/.test(barWidgetQml), false, "Must use Process argv arrays instead of bar.run")
  assert.match(barWidgetQml, /tooltipText:\s*Sanitize\.neutralizeMarkup\(/)
  assert.match(barWidgetQml, /Style\.duration\(/)
  assert.match(barWidgetQml, /Style\.easeOut/)
  assert.match(barWidgetQml, /XDG_STATE_HOME/, "Should honor XDG_STATE_HOME for state.json")
  assert.match(barWidgetQml, /Sanitize\.extractStartProblem\(/, "Should guard start/restart against error/degraded status")
  assert.match(barWidgetQml, /Commons\.I18n\.rightToLeft\s*\?\s*Text\.AlignLeft\s*:\s*Text\.AlignRight/, "Should flip summary value alignment in RTL")
  assert.equal(/horizontalAlignment:\s*Text\.AlignRight/.test(barWidgetQml), false, "Should not hardcode Text.AlignRight in RTL-mirrored popup")
  assert.match(barWidgetQml, /Behavior on implicitHeight/, "resultBanner should smoothly animate collapse")
  assert.equal(/\bbinProbed\b/.test(barWidgetQml), false, "Dead binProbed branch should be removed")
  assert.equal(
    /^\s*property\s+\w+\s+(state|visible|enabled|width|opacity)\s*:/m.test(barWidgetQml),
    false,
    "Must not shadow built-in QML Item properties"
  )
})
