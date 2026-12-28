import QtQml
import QtQuick
import Quickshell.Io
import "Model.js" as Model

// Every Drive the widget holds: the one in the bar settings, which is always
// there, and one Service for each further account or added Shared Drive. The
// backend decides the list; this keeps one Service per profile alive across
// reloads, since dropping one would kill the command it is running.
Item {
  id: root

  property var settings: ({})
  property string currentProfile: ""
  property string lastError: ""
  property string primaryName: "Google Drive"

  property var added: []
  readonly property var drives: [primary].concat(added)
  readonly property var current: {
    for (var i = 0; i < drives.length; i++)
      if (drives[i] && drives[i].profile === currentProfile) return drives[i]
    return primary
  }

  readonly property var listArgs: [
    "--remote", primary.remoteName,
    "--folder", primary.configuredFolder,
    "--mount", primary.configuredMount,
    "--name=" + String(primary.setting("accountName", "")),
    "--accounts=" + String(primary.setting("accounts", ""))
  ]
  // By value: the settings object is replaced on every bar change.
  readonly property string listKey: JSON.stringify(listArgs)
  property bool settled: false
  property bool pending: false

  onListKeyChanged: if (settled) settle.restart()
  // The bar hands its settings over right after creation; a list read before
  // that would describe the defaults.
  onSettingsChanged: { settled = true; settle.restart() }

  function reload() {
    if (!settled) return
    if (process.running) { pending = true; return }
    process.askedFor = listKey
    process.command = ["python3", primary.helperPath, "sources", "--apply"].concat(listArgs)
    process.running = true
  }

  function apply(raw) {
    var parsed = Model.parseSources(raw)
    lastError = String(parsed.lastError || "")
    if (parsed.ok === false) return
    var wanted = parsed.sources.filter(function (source) { return source.profile !== "" })
    var first = parsed.sources[0]
    if (first && first.profile === "") primaryName = String(first.name)
    for (var i = rows.count - 1; i >= 0; i--) {
      var profile = rows.get(i).profile
      if (!wanted.some(function (source) { return source.profile === profile })) rows.remove(i)
    }
    for (var n = 0; n < wanted.length; n++) {
      var at = -1
      for (var m = n; m < rows.count; m++) if (rows.get(m).profile === wanted[n].profile) at = m
      if (at === -1) rows.insert(n, wanted[n])
      else {
        if (at !== n) rows.move(at, n, 1)
        rows.set(n, wanted[n])
      }
    }
    collect()
    if (Number(parsed.retiring || 0) > 0) retire.restart()
    else retire.stop()
  }

  function collect() {
    var list = []
    for (var i = 0; i < rows.count; i++) {
      var service = services.objectAt(i)
      if (service) list.push(service)
    }
    added = list
  }

  Service {
    id: primary
    settings: root.settings
    sourceName: root.primaryName
    onSharedChanged: root.reload()
  }

  ListModel { id: rows }

  Instantiator {
    id: services
    model: rows
    delegate: Service {
      required property var model
      settings: root.settings
      profile: model.profile
      sourceName: model.name
      sourceKind: model.kind
      sourceRemote: model.remote
      sourceFolder: model.folder
      sourceMount: model.mount
      onSharedChanged: root.reload()
    }
    onObjectAdded: Qt.callLater(root.collect)
    onObjectRemoved: Qt.callLater(root.collect)
  }

  // The backend stops a source that left the list only once it has been gone
  // for a while; this asks again after that.
  Timer {
    id: retire
    interval: 75000
    onTriggered: root.reload()
  }

  Timer {
    id: settle
    interval: 300
    onTriggered: root.reload()
  }

  Process {
    id: process
    property string askedFor: ""
    running: false
    command: []
    stdout: StdioCollector { id: output; waitForEnd: true }
    onExited: function (exitCode) {
      if (exitCode === 0 && process.askedFor === root.listKey) root.apply(String(output.text || ""))
      if (root.pending) { root.pending = false; root.reload() }
    }
  }
}
