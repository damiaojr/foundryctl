import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Sanitize.js" as Sanitize

BarWidget {
  id: root
  moduleName: "anansi.foundryctl"
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property string homeDir: Quickshell.env("HOME") || ""
  readonly property string stateBaseDir: Quickshell.env("XDG_STATE_HOME") || (homeDir !== "" ? (homeDir + "/.local/state") : "")
  readonly property string localBinPath: homeDir !== "" ? (homeDir + "/.local/bin/foundryctl") : ""
  readonly property string stateFilePath: stateBaseDir !== "" ? (stateBaseDir + "/foundryctl/state.json") : ""

  readonly property color popupText: Commons.Color.popups.text
  readonly property color popupMutedText: Util.alpha(Commons.Color.popups.text, 0.68)
  readonly property int trailingTextAlign: Commons.I18n.rightToLeft ? Text.AlignLeft : Text.AlignRight

  property bool popupOpen: false
  property string overallStatus: "stopped"
  property string serverStatus: "stopped"
  property bool serverHealthy: false
  property string activeWorld: ""
  property string foundryVersion: ""
  property int uptimeSeconds: 0
  property string localUrl: "http://127.0.0.1:30000"
  property bool tunnelEnabled: true
  property string tunnelMode: "quick"
  property string tunnelStatus: "stopped"
  property string publicUrl: ""
  property bool watchdogRunning: false
  property int watchdogRestarts: 0
  property bool agentActive: false
  property bool agentEscalation: false
  property string lastDiagnosis: ""
  property int backupCount: 0
  property string lastBackupAt: ""
  property bool credentialsConfigured: false
  property string activeOperation: ""
  property string bannerKind: ""
  property string bannerMessage: ""

  property string bannerKey: ""
  property var bannerParams: ({})
  property string foundryctlBin: "foundryctl"
  property string pendingToggleTarget: ""
  property bool statusRefreshManual: false

  readonly property bool isBusy: root.activeOperation !== "" || root.overallStatus === "starting"
  readonly property bool serverActive: root.overallStatus === "running"
    || root.overallStatus === "starting"
    || root.overallStatus === "degraded"
    || root.serverStatus === "running"
    || root.serverStatus === "starting"
  readonly property bool canRestart: root.overallStatus === "running"
    || root.overallStatus === "degraded"
    || root.serverStatus === "running"

  readonly property string safePublicUrl: Sanitize.sanitizeUrl(root.publicUrl)
  readonly property string safeLocalUrl: Sanitize.sanitizeUrl(root.localUrl)
  readonly property string inviteUrl: {
    if (root.safePublicUrl !== "") return root.safePublicUrl
    if (root.serverActive && root.safeLocalUrl !== "") return root.safeLocalUrl
    return ""
  }

  readonly property string barGlyph: {
    if (root.overallStatus === "stopped" && root.activeOperation === "") {
      return "󰗪"
    }
    return "󱅕"
  }

  readonly property bool barUrgent: root.overallStatus === "degraded" || root.overallStatus === "error"
  readonly property bool barActive: root.barUrgent || root.overallStatus === "starting" || root.activeOperation !== ""
  readonly property bool barDimmed: root.overallStatus === "stopped" && root.activeOperation === ""

  readonly property color statusAccent: {
    if (root.overallStatus === "running") return Commons.Color.accent
    if (root.overallStatus === "starting") return Commons.Color.accent
    if (root.overallStatus === "degraded") return Commons.Color.warning
    if (root.overallStatus === "error") return Commons.Color.urgent
    return Commons.Color.muted
  }

  readonly property color bannerAccent: {
    if (root.bannerKind === "success") return Commons.Color.accent
    if (root.bannerKind === "warning") return Commons.Color.warning
    return Commons.Color.urgent
  }

  readonly property string overallLabel: strings.t("status." + root.overallStatus, strings.t("status.stopped"))

  readonly property string serverRowValue: {
    if (!root.credentialsConfigured && root.overallStatus === "stopped") {
      return strings.t("status.notConfigured")
    }
    if (root.serverActive) {
      var upText = Sanitize.formatUptime(root.uptimeSeconds)
      if (root.activeWorld !== "") {
        return strings.t("server.worldUptime").arg(root.activeWorld).arg(upText)
      }
      var healthLabel = root.serverHealthy
        ? strings.t("status.healthy")
        : strings.t("status." + root.serverStatus, strings.t("status.starting"))
      if (root.uptimeSeconds > 0) {
        return strings.t("server.statusUptime").arg(healthLabel).arg(upText)
      }
      return healthLabel
    }
    return strings.t("status." + root.serverStatus, strings.t("status.stopped"))
  }

  readonly property color serverRowColor: {
    if (!root.credentialsConfigured && root.overallStatus === "stopped") return Commons.Color.warning
    if (root.overallStatus === "error" || root.serverStatus === "error") return Commons.Color.urgent
    if (root.overallStatus === "degraded") return Commons.Color.warning
    if (root.serverActive && root.serverHealthy) return root.popupText
    return root.popupMutedText
  }

  readonly property string tunnelIcon: {
    if (!root.tunnelEnabled || root.tunnelMode === "none") return "󰅤"
    if (root.tunnelStatus === "connected" || root.safePublicUrl !== "") return "󰅠"
    if (root.tunnelStatus === "starting") return "󰘿"
    if (root.tunnelStatus === "error") return "󰧠"
    return "󰅤"
  }

  readonly property string tunnelRowValue: {
    if (!root.tunnelEnabled || root.tunnelMode === "none") {
      return strings.t("tunnel.disabled")
    }
    if (root.safePublicUrl !== "") {
      return root.safePublicUrl
    }
    return strings.t("tunnel." + root.tunnelStatus, strings.t("tunnel.stopped"))
  }

  readonly property color tunnelRowColor: {
    if (root.tunnelStatus === "error") return Commons.Color.urgent
    if (root.safePublicUrl !== "" || root.tunnelStatus === "connected") return root.popupText
    return root.popupMutedText
  }

  readonly property string watchdogRowValue: {
    if (!root.watchdogRunning) return strings.t("state.off")
    if (root.watchdogRestarts > 0) {
      return strings.tn("watchdog.onWithRestarts", root.watchdogRestarts)
        .arg(Commons.I18n.formatNumber(root.watchdogRestarts, 0))
    }
    return strings.t("state.on")
  }

  readonly property string agentRowValue: root.agentActive ? strings.t("agent.active") : strings.t("state.off")

  readonly property string backupsFooterText: {
    if (root.backupCount <= 0) return ""
    var countText = Commons.I18n.formatNumber(root.backupCount, 0)
    var formattedDate = root.formatLocalizedDate(root.lastBackupAt)
    if (formattedDate !== "") {
      return strings.tn("backups.countWithDate", root.backupCount).arg(countText).arg(formattedDate)
    }
    return strings.tn("backups.count", root.backupCount).arg(countText)
  }

  readonly property string effectiveBannerText: {
    if (root.bannerKey !== "") {
      var p = root.bannerParams || ({})
      if (root.bannerKey === "banner.error") {
        return strings.t("banner.error").arg(p.detail || "")
      }
      if (root.bannerKey === "banner.backupCreatedId") {
        return strings.t("banner.backupCreatedId").arg(p.id || "")
      }
      return strings.t(root.bannerKey)
    }
    return Sanitize.sanitizeText(root.bannerMessage, Sanitize.MAX_ERROR_LEN)
  }

  readonly property string rawTooltip: {
    if (root.activeOperation !== "") {
      var opLabel = strings.t("op." + root.activeOperation, root.overallLabel)
      return strings.t("tooltip.busy").arg(opLabel)
    }
    var tunnelTip = (!root.tunnelEnabled || root.tunnelMode === "none")
      ? strings.t("tunnel.disabled")
      : (root.safePublicUrl !== "" ? root.safePublicUrl : strings.t("tunnel." + root.tunnelStatus, strings.t("tunnel.stopped")))
    var wdTip = root.watchdogRunning ? strings.t("state.on") : strings.t("state.off")
    var agTip = root.agentActive ? strings.t("agent.active") : strings.t("state.off")
    return strings.t("tooltip.summary")
      .arg(root.overallLabel)
      .arg(tunnelTip)
      .arg(wdTip)
      .arg(agTip)
  }

  function close() {
    popupOpen = false
  }

  function formatLocalizedDate(isoText) {
    var d = Sanitize.parseIsoDate(isoText)
    if (!d) return ""
    var loc = Qt.locale(Commons.I18n.formatLocale)
    return d.toLocaleString(loc, Locale.ShortFormat)
  }

  function setBannerKey(kind, key, params) {
    bannerKind = kind
    bannerKey = key
    bannerParams = params || ({})
    bannerMessage = ""
  }

  function clearBanner() {
    bannerKind = ""
    bannerKey = ""
    bannerParams = ({})
    bannerMessage = ""
  }

  function applyParsedStatus(parsed) {
    if (!parsed) return
    overallStatus = parsed.overall
    serverStatus = parsed.server.state
    serverHealthy = parsed.server.healthy
    activeWorld = parsed.server.activeWorld
    foundryVersion = parsed.server.foundryVersion
    uptimeSeconds = parsed.server.uptimeSeconds
    localUrl = parsed.server.localUrl
    tunnelEnabled = parsed.tunnel.enabled
    tunnelMode = parsed.tunnel.mode
    tunnelStatus = parsed.tunnel.state
    publicUrl = parsed.tunnel.publicUrl
    watchdogRunning = parsed.watchdog.running
    watchdogRestarts = parsed.watchdog.restartCount
    agentActive = parsed.agent.active
    agentEscalation = parsed.agent.escalationEnabled
    lastDiagnosis = parsed.agent.lastDiagnosisSummary
    backupCount = parsed.backups.count
    lastBackupAt = parsed.backups.lastBackupAt
    credentialsConfigured = parsed.credentialsConfigured
  }

  function applyStatusText(raw) {
    var parsed = Sanitize.parseStatusJson(raw)
    if (!parsed) return
    applyParsedStatus(parsed)
  }

  function resolveCliAndRefresh() {
    if (localBinPath !== "" && !probeLocalBinProc.running) {
      probeLocalBinProc.command = ["/usr/bin/test", "-x", localBinPath]
      probeLocalBinProc.running = true
      return
    }
    refreshStatus(false)
  }

  function refreshStatus(manual) {
    if (statusProc.running) return
    statusRefreshManual = manual === true
    statusProc.handledExit = false
    statusProc.command = [root.foundryctlBin, "status", "--json"]
    statusProc.running = true
  }

  function runCliAction(opName, args, toggleTarget) {
    if (actionProc.running) return
    activeOperation = opName
    pendingToggleTarget = toggleTarget || ""
    actionProc.handledExit = false
    var argv = [root.foundryctlBin]
    for (var i = 0; i < args.length; i++) {
      argv.push(args[i])
    }
    actionProc.command = argv
    actionProc.running = true
  }

  function toggleServer() {
    if (root.activeOperation !== "") return
    if (root.serverActive) {
      runCliAction("stop", ["stop", "--json"], "")
    } else {
      runCliAction("start", ["start", "--json"], "")
    }
  }

  function restartServer() {
    if (root.activeOperation !== "" || !root.canRestart) return
    runCliAction("restart", ["restart", "--json"], "")
  }

  function toggleWatchdog() {
    if (root.activeOperation !== "") return
    var sub = root.watchdogRunning ? "stop" : "start"
    runCliAction("watchdog", ["watchdog", sub, "--json"], sub)
  }

  function toggleAgent() {
    if (root.activeOperation !== "") return
    var sub = root.agentActive ? "stop" : "start"
    runCliAction("agent", ["agent", sub, "--json"], sub)
  }

  function openAgentTerminal() {
    if (root.activeOperation !== "" || !root.agentActive) return
    runCliAction("agentOpen", ["agent", "open", "--json"], "")
  }

  function copyInviteUrl() {
    if (root.activeOperation !== "") return
    if (root.inviteUrl === "") {
      setBannerKey("warning", "banner.noUrl", {})
      return
    }
    runCliAction("copy", ["url", "--copy", "--json"], "")
  }

  function openInviteUrl() {
    var safeUrl = Sanitize.sanitizeUrl(root.inviteUrl)
    if (safeUrl === "") {
      setBannerKey("warning", "banner.noUrl", {})
      return
    }
    if (openUrlProc.running) return
    openUrlProc.command = ["xdg-open", safeUrl]
    openUrlProc.running = true
  }

  function createBackup() {
    if (root.activeOperation !== "") return
    runCliAction("backup", ["backup", "create", "--label", "session", "--json"], "")
  }

  function handleActionFinished(op, toggleTarget, exitCode, exitStatus, stdoutText, stderrText) {
    activeOperation = ""
    pendingToggleTarget = ""

    var parsed = Sanitize.parseActionJson(stdoutText)
    if (parsed.status) {
      applyParsedStatus(parsed.status)
    }

    if (exitCode === 127 && String(stdoutText || "").trim() === "") {
      setBannerKey("error", "banner.cliMissing", {})
      return
    }

    var crashed = exitStatus !== undefined && exitStatus !== 0
    var succeeded = !crashed && exitCode === 0 && parsed.error === "" && (!parsed.hasJson || parsed.ok)
    if (!succeeded) {
      var detail = parsed.error || parsed.message || Sanitize.sanitizeText(stderrText, Sanitize.MAX_ERROR_LEN)
      if (detail === "") {
        detail = strings.t("status.error")
      }
      setBannerKey("error", "banner.error", { detail: detail })
      refreshStatus(false)
      return
    }

    if (op === "start" || op === "restart") {
      var problem = Sanitize.extractStartProblem(parsed)
      if (problem) {
        var problemDetail = problem.detail !== ""
          ? problem.detail
          : strings.t("status." + (parsed.status ? parsed.status.overall : "error"), strings.t("status.error"))
        setBannerKey(problem.kind, "banner.error", { detail: problemDetail })
      } else {
        setBannerKey("success", op === "start" ? "banner.started" : "banner.restarted", {})
      }
    } else if (op === "stop") {
      setBannerKey("success", "banner.stopped", {})
    } else if (op === "watchdog") {
      setBannerKey("success", toggleTarget === "start" ? "banner.watchdogOn" : "banner.watchdogOff", {})
    } else if (op === "agent") {
      setBannerKey("success", toggleTarget === "start" ? "banner.agentOn" : "banner.agentOff", {})
    } else if (op === "agentOpen") {
      setBannerKey("success", "banner.agentOpened", {})
    } else if (op === "copy") {
      setBannerKey("success", "banner.urlCopied", {})
    } else if (op === "backup") {
      if (parsed.backupId !== "") {
        setBannerKey("success", "banner.backupCreatedId", { id: parsed.backupId })
      } else {
        setBannerKey("success", "banner.backupCreated", {})
      }
    }

    refreshStatus(false)
    if (stateFile.path !== "") {
      stateFile.reload()
    }
  }

  onPopupOpenChanged: {
    if (popupOpen) {
      refreshStatus()
      if (stateFile.path !== "") {
        stateFile.reload()
      }
    }
  }

  Component.onCompleted: {
    resolveCliAndRefresh()
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  FileView {
    id: stateFile
    path: root.stateFilePath
    watchChanges: true
    printErrors: false
    onFileChanged: reload()
    onLoaded: root.applyStatusText(text())
  }

  // Only active while the popup is open, starting up, or running an action.
  // Stopped completely when idle so the widget never polls in the background.
  Timer {
    id: activeRefreshTimer
    interval: 2500
    repeat: true
    running: root.popupOpen || root.overallStatus === "starting" || root.activeOperation !== ""
    onTriggered: root.refreshStatus()
  }

  Process {
    id: probeLocalBinProc
    onExited: function(exitCode) {
      if (exitCode === 0 && root.localBinPath !== "") {
        root.foundryctlBin = root.localBinPath
      }
      root.refreshStatus(false)
    }
  }

  Process {
    id: statusProc
    property bool handledExit: false
    stdout: StdioCollector { id: statusStdout; waitForEnd: true }
    stderr: StdioCollector { id: statusStderr; waitForEnd: true }
    onExited: function(exitCode, exitStatus) {
      handledExit = true
      var manual = root.statusRefreshManual
      root.statusRefreshManual = false
      if (exitCode === 0 && exitStatus === 0) {
        root.applyStatusText(statusStdout.text)
      } else if (manual) {
        if (exitCode === 127 && String(statusStdout.text || "").trim() === "") {
          root.setBannerKey("error", "banner.cliMissing", {})
        } else {
          var detail = Sanitize.sanitizeText(statusStderr.text, Sanitize.MAX_ERROR_LEN) || strings.t("status.error")
          root.setBannerKey("error", "banner.error", { detail: detail })
        }
      }
    }
    onRunningChanged: {
      if (!running && !handledExit) {
        var manual = root.statusRefreshManual
        root.statusRefreshManual = false
        if (manual) {
          root.setBannerKey("error", "banner.cliMissing", {})
        }
      }
    }
  }

  Process {
    id: actionProc
    property bool handledExit: false
    stdout: StdioCollector { id: actionStdout; waitForEnd: true }
    stderr: StdioCollector { id: actionStderr; waitForEnd: true }
    onExited: function(exitCode, exitStatus) {
      handledExit = true
      root.handleActionFinished(
        root.activeOperation,
        root.pendingToggleTarget,
        exitCode,
        exitStatus,
        actionStdout.text,
        actionStderr.text
      )
    }
    onRunningChanged: {
      if (!running && !handledExit && root.activeOperation !== "") {
        root.activeOperation = ""
        root.pendingToggleTarget = ""
        root.setBannerKey("error", "banner.cliMissing", {})
      }
    }
  }

  Process {
    id: openUrlProc
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.barGlyph
    active: root.barActive
    activeColor: root.barUrgent
      ? (root.bar ? root.bar.urgent : Commons.Color.urgent)
      : Commons.Color.accent
    dimmed: root.barDimmed
    tooltipText: Sanitize.neutralizeMarkup(root.rawTooltip, Sanitize.MAX_TOOLTIP_LEN)
    onPressed: function(mouseButton) {
      if (mouseButton === Qt.RightButton) {
        if (root.serverActive && root.inviteUrl !== "") {
          root.copyInviteUrl()
        } else {
          root.popupOpen = !root.popupOpen
        }
      } else if (mouseButton === Qt.LeftButton) {
        root.popupOpen = !root.popupOpen
      }
    }
  }

  PopupCard {
    id: popup
    anchorItem: root
    bar: root.bar
    owner: root
    open: root.popupOpen
    contentWidth: popup.fittedContentWidth(Style.space(340))
    contentHeight: popup.fittedContentHeight(column.implicitHeight)

    Column {
      id: column
      width: parent.width
      spacing: Style.space(10)

      // Header row: D20 icon + title + status pill + refresh button
      Row {
        id: headerRow
        width: parent.width
        spacing: Style.space(6)

        PlainText {
          id: headerIcon
          text: "󱅕"
          font.pixelSize: Style.font.icon
          color: root.overallStatus === "running" ? Commons.Color.accent : root.popupText
          anchors.verticalCenter: parent.verticalCenter
        }

        PlainText {
          text: strings.t("title")
          font.pixelSize: Style.font.subtitle
          font.bold: true
          width: Math.max(0, headerRow.width - headerIcon.implicitWidth - statusPill.implicitWidth - refreshBtn.implicitWidth - headerRow.spacing * 3)
          anchors.verticalCenter: parent.verticalCenter
        }

        BorderSurface {
          id: statusPill
          implicitWidth: pillText.implicitWidth + Style.space(14)
          implicitHeight: pillText.implicitHeight + Style.space(6)
          radius: Style.cornerRadius > 0 ? implicitHeight / 2 : 0
          color: Util.alpha(root.statusAccent, 0.16)
          borderSpec: Border.controlSpec("normal", root.statusAccent, root.statusAccent)
          anchors.verticalCenter: parent.verticalCenter

          PlainText {
            id: pillText
            anchors.centerIn: parent
            text: root.overallLabel
            font.pixelSize: Style.font.caption
            font.bold: true
            color: root.statusAccent
          }
        }

        Button {
          id: refreshBtn
          iconText: "󰑐"
          iconSize: Style.font.body
          iconSpinning: statusProc.running || root.isBusy
          foreground: root.popupText
          horizontalPadding: Style.space(6)
          verticalPadding: Style.space(4)
          tooltipText: Sanitize.neutralizeMarkup(strings.t("tooltip.refresh"), Sanitize.MAX_TOOLTIP_LEN)
          anchors.verticalCenter: parent.verticalCenter
          onClicked: root.refreshStatus(true)
        }
      }

      // Status summary card
      BorderSurface {
        width: parent.width
        implicitHeight: summaryColumn.implicitHeight + Style.space(16)
        height: implicitHeight
        radius: Style.cornerRadius
        color: Style.normalFillFor(root.popupText, Commons.Color.accent)
        borderSpec: Border.controlSpec("normal", root.popupText, Commons.Color.accent)

        Column {
          id: summaryColumn
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          anchors.leftMargin: Style.space(10)
          anchors.rightMargin: Style.space(10)
          spacing: Style.space(6)

          // Server row
          Row {
            id: serverRow
            width: parent.width
            spacing: Style.space(8)

            PlainText {
              id: serverIcon
              text: root.serverActive ? "󰒋" : "󰒏"
              font.pixelSize: Style.font.body
              color: root.serverRowColor
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              id: serverLabel
              text: strings.t("row.server")
              font.pixelSize: Style.font.bodySmall
              color: root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              text: root.serverRowValue
              font.pixelSize: Style.font.bodySmall
              font.bold: root.serverActive
              color: root.serverRowColor
              horizontalAlignment: root.trailingTextAlign
              width: Math.max(0, serverRow.width - serverIcon.implicitWidth - serverLabel.implicitWidth - serverRow.spacing * 2)
              anchors.verticalCenter: parent.verticalCenter
            }
          }

          // Tunnel row
          Row {
            id: tunnelRow
            width: parent.width
            spacing: Style.space(8)

            PlainText {
              id: tunnelIconItem
              text: root.tunnelIcon
              font.pixelSize: Style.font.body
              color: root.tunnelRowColor
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              id: tunnelLabel
              text: strings.t("row.tunnel")
              font.pixelSize: Style.font.bodySmall
              color: root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              text: root.tunnelRowValue
              font.pixelSize: Style.font.bodySmall
              color: root.tunnelRowColor
              horizontalAlignment: root.trailingTextAlign
              width: Math.max(0, tunnelRow.width - tunnelIconItem.implicitWidth - tunnelLabel.implicitWidth - tunnelRow.spacing * 2)
              anchors.verticalCenter: parent.verticalCenter
            }
          }

          // Watchdog row
          Row {
            id: watchdogRow
            width: parent.width
            spacing: Style.space(8)

            PlainText {
              id: watchdogIcon
              text: root.watchdogRunning ? "󰕥" : "󰳈"
              font.pixelSize: Style.font.body
              color: root.watchdogRunning ? Commons.Color.accent : root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              id: watchdogLabel
              text: strings.t("row.watchdog")
              font.pixelSize: Style.font.bodySmall
              color: root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              text: root.watchdogRowValue
              font.pixelSize: Style.font.bodySmall
              color: root.watchdogRunning ? root.popupText : root.popupMutedText
              horizontalAlignment: root.trailingTextAlign
              width: Math.max(0, watchdogRow.width - watchdogIcon.implicitWidth - watchdogLabel.implicitWidth - watchdogRow.spacing * 2)
              anchors.verticalCenter: parent.verticalCenter
            }
          }

          // Gemini Agent row
          Row {
            id: agentRow
            width: parent.width
            spacing: Style.space(8)

            PlainText {
              id: agentIcon
              text: root.agentActive ? "󰚩" : "󱙺"
              font.pixelSize: Style.font.body
              color: root.agentActive ? Commons.Color.accent : root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              id: agentLabel
              text: strings.t("row.agent")
              font.pixelSize: Style.font.bodySmall
              color: root.popupMutedText
              anchors.verticalCenter: parent.verticalCenter
            }

            PlainText {
              text: root.agentRowValue
              font.pixelSize: Style.font.bodySmall
              color: root.agentActive ? root.popupText : root.popupMutedText
              horizontalAlignment: root.trailingTextAlign
              width: Math.max(0, agentRow.width - agentIcon.implicitWidth - agentLabel.implicitWidth - agentRow.spacing * 2)
              anchors.verticalCenter: parent.verticalCenter
            }
          }

          // Last Gemini diagnosis badge (shown when present)
          BorderSurface {
            visible: root.lastDiagnosis !== ""
            width: parent.width
            implicitHeight: diagText.implicitHeight + Style.space(8)
            height: implicitHeight
            radius: Style.cornerRadius
            color: Util.alpha(Commons.Color.accent, 0.12)
            borderSpec: Border.controlSpec("normal", Commons.Color.accent, Commons.Color.accent)

            PlainText {
              id: diagText
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              anchors.leftMargin: Style.space(8)
              anchors.rightMargin: Style.space(8)
              text: Sanitize.sanitizeText(root.lastDiagnosis, Sanitize.MAX_TEXT_LEN)
              font.pixelSize: Style.font.caption
              color: root.popupText
              wrapMode: Text.Wrap
              maximumLineCount: 2
            }
          }

          // Backups caption (shown when backups exist)
          PlainText {
            visible: root.backupsFooterText !== ""
            width: parent.width
            text: root.backupsFooterText
            font.pixelSize: Style.font.caption
            color: root.popupMutedText
          }
        }
      }

      // Action banner (smooth motion: 180ms in / 120ms out, scale 0.97..1, Style.easeOut)
      BorderSurface {
        id: resultBanner
        readonly property bool shown: root.effectiveBannerText !== ""
        property string lastText: ""
        property color lastAccent: Commons.Color.accent
        readonly property color activeAccent: shown ? root.bannerAccent : lastAccent
        visible: shown || opacity > 0.01
        clip: true
        width: parent.width
        implicitHeight: shown ? (bannerRow.implicitHeight + Style.space(12)) : 0
        height: implicitHeight
        radius: Style.cornerRadius
        color: Util.alpha(activeAccent, 0.14)
        borderSpec: Border.controlSpec("normal", activeAccent, activeAccent)
        opacity: shown ? 1 : 0
        scale: shown ? 1 : 0.97

        onShownChanged: {
          if (shown) {
            lastText = root.effectiveBannerText
            lastAccent = root.bannerAccent
          }
        }

        Connections {
          target: root
          function onEffectiveBannerTextChanged() {
            if (root.effectiveBannerText !== "") {
              resultBanner.lastText = root.effectiveBannerText
              resultBanner.lastAccent = root.bannerAccent
            }
          }
          function onBannerAccentChanged() {
            if (root.effectiveBannerText !== "") {
              resultBanner.lastAccent = root.bannerAccent
            }
          }
        }

        Component.onCompleted: {
          if (root.effectiveBannerText !== "") {
            lastText = root.effectiveBannerText
            lastAccent = root.bannerAccent
          }
        }

        Behavior on implicitHeight {
          NumberAnimation {
            duration: Style.duration(resultBanner.shown ? 180 : 120)
            easing.type: Easing.OutCubic
          }
        }

        Behavior on opacity {
          NumberAnimation {
            duration: Style.duration(resultBanner.shown ? 180 : 120)
            easing.type: Easing.OutCubic
          }
        }

        Behavior on scale {
          NumberAnimation {
            duration: Style.duration(resultBanner.shown ? 180 : 120)
            easing.type: Easing.Bezier
            easing.bezierCurve: Style.easeOut
          }
        }

        Row {
          id: bannerRow
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          anchors.leftMargin: Style.space(10)
          anchors.rightMargin: Style.space(6)
          spacing: Style.space(6)

          PlainText {
            width: Math.max(0, bannerRow.width - closeBannerBtn.implicitWidth - bannerRow.spacing)
            text: root.effectiveBannerText !== "" ? root.effectiveBannerText : resultBanner.lastText
            font.pixelSize: Style.font.bodySmall
            color: root.popupText
            wrapMode: Text.Wrap
            elide: Text.ElideNone
            anchors.verticalCenter: parent.verticalCenter
          }

          Button {
            id: closeBannerBtn
            iconText: "󰅖"
            iconSize: Style.font.bodySmall
            foreground: root.popupText
            horizontalPadding: Style.space(4)
            verticalPadding: Style.space(4)
            tooltipText: Sanitize.neutralizeMarkup(strings.t("tooltip.dismiss"), Sanitize.MAX_TOOLTIP_LEN)
            anchors.verticalCenter: parent.verticalCenter
            onClicked: root.clearBanner()
          }
        }
      }

      PanelSeparator {
        width: parent.width
        foreground: root.popupText
      }

      // Primary server controls: Start/Stop + Restart (when running/degraded)
      Row {
        id: serverControlsRow
        width: parent.width
        spacing: Style.space(8)

        Button {
          id: serverToggleBtn
          width: restartBtn.visible
            ? Math.max(0, serverControlsRow.width - restartBtn.implicitWidth - serverControlsRow.spacing)
            : serverControlsRow.width
          iconText: root.serverActive ? "󰓛" : "󰐊"
          text: {
            if (root.activeOperation === "start") return strings.t("action.starting")
            if (root.activeOperation === "stop") return strings.t("action.stopping")
            return root.serverActive ? strings.t("action.stopServer") : strings.t("action.startServer")
          }
          foreground: root.popupText
          accent: root.serverActive ? Commons.Color.urgent : Commons.Color.accent
          bordered: true
          selected: !root.serverActive
          enabled: root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.5
          onClicked: root.toggleServer()
        }

        Button {
          id: restartBtn
          visible: root.canRestart
          iconText: "󰜉"
          text: root.activeOperation === "restart" ? strings.t("action.restarting") : strings.t("action.restart")
          foreground: root.popupText
          bordered: true
          enabled: root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.5
          onClicked: root.restartServer()
        }
      }

      // Watchdog toggle button
      Button {
        width: parent.width
        iconText: root.watchdogRunning ? "󰕥" : "󰳈"
        text: root.watchdogRunning ? strings.t("action.watchdogOn") : strings.t("action.watchdogOff")
        foreground: root.popupText
        accent: Commons.Color.accent
        bordered: true
        selected: root.watchdogRunning
        enabled: root.activeOperation === ""
        opacity: enabled ? 1.0 : 0.5
        onClicked: root.toggleWatchdog()
      }

      // Gemini Agent toggle + Open terminal button (when active)
      Row {
        id: agentControlsRow
        width: parent.width
        spacing: Style.space(8)

        Button {
          width: openAgentBtn.visible
            ? Math.max(0, agentControlsRow.width - openAgentBtn.implicitWidth - agentControlsRow.spacing)
            : agentControlsRow.width
          iconText: root.agentActive ? "󰚩" : "󱙺"
          text: root.agentActive ? strings.t("action.agentOn") : strings.t("action.agentOff")
          foreground: root.popupText
          accent: Commons.Color.accent
          bordered: true
          selected: root.agentActive
          enabled: root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.5
          onClicked: root.toggleAgent()
        }

        Button {
          id: openAgentBtn
          visible: root.agentActive
          iconText: "󰆍"
          text: strings.t("action.agentOpen")
          foreground: root.popupText
          bordered: true
          enabled: root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.5
          onClicked: root.openAgentTerminal()
        }
      }

      PanelSeparator {
        width: parent.width
        foreground: root.popupText
      }

      // Session utilities row: Copy URL, Open, Backup
      Row {
        id: utilsRow
        width: parent.width
        spacing: Style.space(6)
        readonly property real cellWidth: Math.floor((width - spacing * 2) / 3)

        Button {
          width: utilsRow.cellWidth
          iconText: "󰆏"
          text: strings.t("action.copyUrl")
          fontSize: Style.font.bodySmall
          iconSize: Style.font.body
          foreground: root.popupText
          bordered: true
          horizontalPadding: Style.space(6)
          verticalPadding: Style.space(5)
          enabled: root.inviteUrl !== "" && root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.copyInviteUrl()
        }

        Button {
          width: utilsRow.cellWidth
          iconText: "󰏌"
          text: strings.t("action.openUrl")
          fontSize: Style.font.bodySmall
          iconSize: Style.font.body
          foreground: root.popupText
          bordered: true
          horizontalPadding: Style.space(6)
          verticalPadding: Style.space(5)
          enabled: root.inviteUrl !== "" && root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.openInviteUrl()
        }

        Button {
          width: Math.max(0, utilsRow.width - utilsRow.cellWidth * 2 - utilsRow.spacing * 2)
          iconText: "󰁯"
          text: root.activeOperation === "backup" ? strings.t("action.backingUp") : strings.t("action.backup")
          fontSize: Style.font.bodySmall
          iconSize: Style.font.body
          foreground: root.popupText
          bordered: true
          horizontalPadding: Style.space(6)
          verticalPadding: Style.space(5)
          enabled: root.activeOperation === ""
          opacity: enabled ? 1.0 : 0.45
          onClicked: root.createBackup()
        }
      }
    }
  }
}
