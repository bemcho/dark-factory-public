"use strict";

const filesPanel = document.getElementById("project-files");
const fileSearch = document.getElementById("file-search");
const fileChooser = document.getElementById("file-choice");
const fileOutput = document.getElementById("file-output");
const fileStatus = document.getElementById("file-status");
const filePathHeading = document.getElementById("file-path");
const fileView = document.getElementById("file-view");
let browsingTask = null;
let listedRevision = null;
let trackedFiles = [];
let currentFile = null;
let requestedPath = null;
let listingRequest = 0;
let fileRequest = 0;
let listingPending = false;
let listingError = "";
let restoredBrowser = window.darkFactoryReloadView?.fileBrowser;

function projectFileView() {
  if (!browsingTask) return restoredBrowser;
  return {
    path: requestedPath,
    query: fileSearch.value,
    mode: currentFile ? fileView.value : restoredBrowser?.mode,
    scroll: currentFile ? fileOutput.scrollTop : restoredBrowser?.scroll,
  };
}

function updateFilesSummary() {
  let text = "Select a task";
  if (browsingTask) {
    if (listedRevision) {
      const count = trackedFiles.length;
      text = [filesPanel.open ? null : "Last browsed", listedRevision.slice(0, 12),
        count + (count === 1 ? " file" : " files"), requestedPath].filter(Boolean).join(" · ");
    } else {
      text = browsingTask + " · " + (listingError ||
        (filesPanel.open && listingPending ? "Loading file list…" : "Open to load files"));
    }
  }
  panelSummary("project-files", text);
}

function browserRoute(route, values = {}) {
  return factoryUrl(route + "?" + new URLSearchParams({task: browsingTask, ...values}));
}

function imageRoute(path) {
  return trackedFiles.includes(path) && /\.(png|jpe?g|gif|webp|svg)$/i.test(path)
    ? browserRoute("/api/project-image", {path, revision: listedRevision}) : null;
}

function clearFile() {
  currentFile = null;
  fileView.hidden = true;
  filePathHeading.textContent = "";
  fileOutput.replaceChildren();
}

function updateFileChoices() {
  const query = fileSearch.value.trim().toLowerCase();
  const matches = trackedFiles.filter((name) => name.toLowerCase().includes(query));
  fileChooser.replaceChildren();
  // Bound rendered select entries, while filtering the full retained index.
  for (const name of matches.slice(0, 750)) {
    const item = document.createElement("option");
    item.value = name;
    item.textContent = name;
    fileChooser.append(item);
  }
  if (matches.includes(requestedPath) && !matches.slice(0, 750).includes(requestedPath)) {
    const selected = document.createElement("option");
    selected.value = requestedPath;
    selected.textContent = requestedPath;
    fileChooser.prepend(selected);
  }
  fileChooser.value = requestedPath || "";
  document.getElementById("file-count").textContent = matches.length > 750
    ? matches.length + " matches · refine to see all" : matches.length + " files";
}

function renderFile() {
  if (!currentFile) return;
  const {name, data} = currentFile;
  filePathHeading.textContent = name;
  fileOutput.replaceChildren();
  fileView.hidden = data.kind === "image" || !isMarkdown(name);
  if (data.kind === "image") {
    const image = document.createElement("img");
    image.className = "browser-image";
    image.src = imageRoute(name);
    image.alt = name;
    image.onerror = () => { fileOutput.textContent = "Image unavailable."; };
    fileOutput.append(image);
  } else if (!fileView.hidden && fileView.value === "rendered") {
    fileOutput.append(renderReadme(data.text, name, imageRoute, openFile));
  } else {
    fileOutput.append(sourceView(data.text, highlightLanguage(name)));
  }
  if (data.truncated) {
    const note = document.createElement("p");
    note.className = "notice";
    note.textContent = "Preview truncated after 512 KiB. Additional content omitted.";
    fileOutput.append(note);
  }
}

async function openFile(name) {
  if (!trackedFiles.includes(name)) return;
  const request = ++fileRequest;
  requestedPath = name;
  updateFilesSummary();
  fileChooser.value = name;
  clearFile();
  fileOutput.textContent = "Loading " + name + "…";
  try {
    const response = await fetch(browserRoute("/api/project-file", {path: name, revision: listedRevision}),
      {cache: "no-store", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error("File unavailable at this revision (binary or unreadable).");
    const data = await response.json();
    if (request !== fileRequest || !filesPanel.open) return;
    currentFile = {name, data};
    fileView.value = restoredBrowser?.path === name && restoredBrowser.mode === "source"
      ? "source" : "rendered";
    renderFile();
    if (restoredBrowser?.path === name) fileOutput.scrollTop = restoredBrowser.scroll || 0;
    restoredBrowser = null;
  } catch (error) {
    if (request === fileRequest) fileOutput.textContent = error.message;
  }
}

async function refreshFileIndex() {
  if (!filesPanel.open || !browsingTask || listingPending) return;
  const request = ++listingRequest;
  listingPending = true;
  updateFilesSummary();
  try {
    const response = await fetch(browserRoute("/api/project-files"),
      {cache: "no-store", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error("No committed project files available for this task.");
    const data = await response.json();
    if (request !== listingRequest || !filesPanel.open) return;
    listingError = "";
    if (listedRevision !== data.revision) {
      listedRevision = data.revision;
      trackedFiles = data.files;
      fileStatus.textContent = "Committed revision " + data.revision.slice(0, 12) +
        (data.truncated ? " · file index limited to first 2 MiB" : "");
      requestedPath = trackedFiles.includes(requestedPath) ? requestedPath
        : trackedFiles.find((name) => /^readme(?:\.md|\.markdown)?$/i.test(name)) || trackedFiles[0];
      updateFileChoices();
      if (requestedPath) openFile(requestedPath);
      else clearFile();
    }
  } catch (error) {
    if (request === listingRequest) {
      fileStatus.textContent = error.message;
      listingError = "Snapshot unavailable";
      listedRevision = null;
      trackedFiles = [];
      ++fileRequest;
      fileChooser.replaceChildren();
      document.getElementById("file-count").textContent = "";
      clearFile();
    }
  } finally {
    listingPending = false;
    updateFilesSummary();
    if (request !== listingRequest && filesPanel.open) refreshFileIndex();
  }
}

function renderProjectFiles(state, id) {
  if (id === browsingTask) return;
  browsingTask = state?.tasks[id] ? id : null;
  ++listingRequest;
  ++fileRequest;
  listedRevision = null;
  trackedFiles = [];
  listingError = "";
  if (id === window.darkFactoryReloadView?.selected && restoredBrowser) {
    requestedPath = restoredBrowser.path || null;
    fileSearch.value = restoredBrowser.query || "";
  } else {
    restoredBrowser = null;
    requestedPath = null;
    fileSearch.value = "";
  }
  fileChooser.replaceChildren();
  document.getElementById("file-count").textContent = "";
  fileStatus.textContent = "";
  clearFile();
  updateFilesSummary();
  if (browsingTask) refreshFileIndex();
}

fileSearch.addEventListener("input", updateFileChoices);
fileChooser.addEventListener("change", () => openFile(fileChooser.value));
fileView.addEventListener("change", renderFile);
filesPanel.addEventListener("toggle", () => {
  if (filesPanel.open) {
    // Detect an interrupted load while collapsed and refresh the snapshot.
    if (!currentFile) listedRevision = null;
    refreshFileIndex();
  } else {
    ++fileRequest;
  }
  updateFilesSummary();
});
setInterval(refreshFileIndex, 10000);
