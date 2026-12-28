// Pure helpers for the Google Drive folder widget. Kept free of QML types so
// the parsing and formatting can be reasoned about (and tested) on their own.

var FOLDER_GLYPH = "󰉋"
var SYNCED_GLYPH = "󰉖"

function defaultStatus() {
  return {
    ok: true,
    installed: false,
    authenticated: false,
    syncing: false,
    statusText: "Unavailable",
    folderPath: "",
    mountPath: "",
    remoteName: "",
    selectedCount: 0,
    rootFiles: true,
    localBytes: 0,
    usedBytes: 0,
    quotaBytes: 0,
    usagePercent: 0,
    quotaKnown: false,
    browseMounted: false,
    timerEnabled: false,
    lastResult: "",
    lastFinishedTs: 0,
    lastDurationSec: 0,
    baseline: false,
    warning: "",
    lastError: ""
  }
}

function parseJson(raw, fallbackFactory, failureMessage) {
  var text = String(raw || "").trim()
  if (text === "") return fallbackFactory()
  try {
    var parsed = JSON.parse(text)
    if (!parsed || typeof parsed !== "object") return fallbackFactory()
    return parsed
  } catch (e) {
    var failed = fallbackFactory()
    failed.ok = false
    failed.lastError = failureMessage
    return failed
  }
}

function parseStatus(raw) {
  return parseJson(raw, defaultStatus, "Failed to parse Google Drive status")
}

function parseFolders(raw) {
  var parsed = parseJson(raw, function () {
    return { ok: false, folders: [], staleBytes: 0, rootFiles: true, lastError: "" }
  }, "Failed to parse the Google Drive folder list")
  parsed.folders = Array.isArray(parsed.folders) ? parsed.folders : []
  parsed.staleBytes = Number(parsed.staleBytes || 0)
  return parsed
}

function parseShared(raw) {
  var parsed = parseJson(raw, function () { return { ok: false, drives: [] } }, "Failed to parse the Shared Drive list")
  parsed.drives = Array.isArray(parsed.drives) ? parsed.drives : []
  return parsed
}

function parseSources(raw) {
  var parsed = parseJson(raw, function () { return { ok: false, sources: [], lastError: "" } }, "Failed to parse the account list")
  parsed.sources = Array.isArray(parsed.sources) ? parsed.sources : []
  return parsed
}

// The rows the panel lists: by name, or with the synced ones first, or the
// synced ones alone. Goes by what the backend confirmed, so a row does not
// jump away under the pointer the moment it is ticked.
function visibleFolders(folders, syncedFirst, onlySynced) {
  var rows = Array.isArray(folders) ? folders : []
  var on = rows.filter(function (row) { return row && row.selected === true })
  if (onlySynced) return on
  if (!syncedFirst) return rows
  return on.concat(rows.filter(function (row) { return row && row.selected !== true }))
}

// One line for the bar over every Drive: a failure first, then a sync in
// progress, then whatever keeps one from being up to date.
function overallStatus(drives) {
  var list = Array.isArray(drives) ? drives : []
  if (list.length === 0) return "Unavailable"
  if (list.length === 1) return list[0].statusText
  var order = [
    function (d) { return d.lastResult === "error" },
    function (d) { return d.syncing },
    // One with nothing picked is idle, not behind.
    function (d) { return d.statusText !== "Synced" && d.statusText !== "Nothing selected" }
  ]
  for (var i = 0; i < order.length; i++) {
    var hits = list.filter(order[i])
    if (hits.length > 0) return hits[0].sourceName + ": " + hits[0].statusText
  }
  return "Synced"
}

function anyDrive(drives, key) {
  return (Array.isArray(drives) ? drives : []).some(function (d) { return d && d[key] === true })
}

function anyFailed(drives) {
  return (Array.isArray(drives) ? drives : []).some(function (d) { return d && d.lastResult === "error" })
}

function sharedMeta(shared) {
  if (!shared) return ""
  if (shared.missing) return "No longer available to this account"
  return shared.added ? "Added · pick its folders in its own tab" : "Not added"
}

function elide(text, limit) {
  var value = String(text || "")
  return value.length > limit ? value.substring(0, limit - 1) + "…" : value
}

function formatBytes(bytes) {
  var value = Number(bytes || 0)
  if (!isFinite(value) || value <= 0) return "0 B"
  var units = ["B", "KB", "MB", "GB", "TB", "PB"]
  var index = 0
  while (value >= 1000 && index < units.length - 1) {
    value = value / 1000
    index++
  }
  var decimals = value >= 100 || index === 0 ? 0 : (value >= 10 ? 1 : 2)
  return value.toFixed(decimals).replace(/\.0+$/, "").replace(/(\.\d)0$/, "$1") + " " + units[index]
}

function relativeTime(timestampSec, nowMs) {
  var ts = Number(timestampSec || 0)
  if (!isFinite(ts) || ts <= 0) return "Never"
  var now = nowMs === undefined ? Date.now() : Number(nowMs)
  var diff = Math.max(0, Math.floor((now - ts * 1000) / 1000))
  if (diff < 45) return "Just now"
  var minutes = Math.floor(diff / 60)
  if (minutes < 60) return Math.max(1, minutes) + "m ago"
  var hours = Math.floor(minutes / 60)
  if (hours < 24) return hours + "h ago"
  var days = Math.floor(hours / 24)
  if (days < 30) return days + "d ago"
  var months = Math.floor(days / 30)
  if (months < 12) return months + "mo ago"
  return Math.floor(days / 365) + "y ago"
}

function usageText(usedBytes, quotaBytes, quotaKnown) {
  if (quotaKnown && Number(quotaBytes || 0) > 0)
    return formatBytes(usedBytes) + " of " + formatBytes(quotaBytes)
  return formatBytes(usedBytes)
}

// One line describing what the folder currently holds.
function folderSummary(status) {
  if (!status) return ""
  var count = Number(status.selectedCount || 0)
  var parts = []
  parts.push(count === 0 ? "No folders" : (count === 1 ? "1 folder" : count + " folders"))
  if (status.rootFiles) parts.push("root files")
  parts.push((status.localBytesApprox ? "≈ " : "") + formatBytes(status.localBytes) + " on disk")
  return parts.join(" · ")
}

function folderMeta(folder) {
  if (!folder) return ""
  var bytes = (folder.approx ? "≈ " : "") + formatBytes(folder.localBytes)
  if (folder.missing) return "Not in Drive · " + bytes + " on disk"
  if (folder.stale) return "No longer syncing · " + bytes
  if (folder.selected) return folder.onDisk ? bytes + " on disk" : "Waiting for first sync"
  return "Not synced"
}

function folderGlyph(folder) {
  return folder && folder.selected ? SYNCED_GLYPH : FOLDER_GLYPH
}

// The loose files at the very top of Drive, which belong to no folder.
function rootFilesMeta(count, bytes, localCount, localBytes) {
  var n = Number(count || 0)
  var have = Number(localCount || 0)
  var onDisk = Number(localBytes || 0)
  var kept = have > 0 ? " · " + formatBytes(onDisk) + " on disk" : ""
  if (n <= 0) return have > 0 ? have + (have === 1 ? " file" : " files") + kept : "Files that sit in no folder"
  return n + (n === 1 ? " file" : " files") + " · " + formatBytes(bytes) + kept
}

function shortHomePath(path, home) {
  var value = String(path || "")
  var prefix = String(home || "")
  if (prefix !== "" && value === prefix) return "~"
  if (prefix !== "" && value.indexOf(prefix + "/") === 0) return "~" + value.substring(prefix.length)
  return value
}

if (typeof module !== "undefined") {
  module.exports = {
    defaultStatus: defaultStatus,
    parseStatus: parseStatus,
    parseFolders: parseFolders,
    parseShared: parseShared,
    parseSources: parseSources,
    visibleFolders: visibleFolders,
    overallStatus: overallStatus,
    anyDrive: anyDrive,
    anyFailed: anyFailed,
    sharedMeta: sharedMeta,
    elide: elide,
    formatBytes: formatBytes,
    relativeTime: relativeTime,
    usageText: usageText,
    folderSummary: folderSummary,
    folderMeta: folderMeta,
    folderGlyph: folderGlyph,
    rootFilesMeta: rootFilesMeta,
    shortHomePath: shortHomePath
  }
}
