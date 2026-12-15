"use strict";

(() => {
  const panel = document.getElementById("orchestrator-channel");
  const history = document.getElementById("channel-history");
  const historyLabel = document.getElementById("channel-history-label");
  const status = document.getElementById("channel-status");
  const inboxPanel = document.getElementById("channel-inbox");
  const inboxStatus = document.getElementById("channel-inbox-status");
  const unreadList = document.getElementById("channel-unread");
  const inboxCommand = document.getElementById("channel-inbox-command");
  let loading = false;

  function messageRow(message) {
    const row = document.createElement("li");
    row.className = "channel-card";
    const meta = document.createElement("p");
    meta.className = "channel-meta";

    const route = document.createElement("span");
    route.className = "channel-route";
    const sender = document.createElement("bdi");
    sender.textContent = message.sender;
    const recipient = document.createElement("bdi");
    recipient.textContent = message.to === "all" ? "all lanes" : message.to;
    route.append("From ", sender, " to ", recipient);

    const time = document.createElement("time");
    const created = new Date(message.created * 1000);
    time.setAttribute("datetime", created.toISOString());
    time.textContent = displayTime(created);
    const acknowledgements = document.createElement("span");
    acknowledgements.textContent = message.acked_by.length
      ? `Acknowledged by ${message.acked_by.join(", ")}`
      : "No acknowledgements";
    meta.append(route, time, acknowledgements);
    const text = document.createElement("p");
    text.className = "channel-message";
    text.setAttribute("dir", "auto");
    text.textContent = message.text;
    row.append(meta, text);
    return row;
  }

  function renderInbox(inbox) {
    inboxPanel.hidden = !inbox;
    if (!inbox) return "";
    const {lane, project, unread, messages} = inbox;
    const label = unread === null ? `${lane} inbox unavailable` : `${lane} inbox · ${unread} unread`;
    const remaining = unread > messages.length;
    inboxStatus.textContent = remaining ? `${label} · Showing the oldest ${messages.length}` : label;
    unreadList.replaceChildren(...messages.map(messageRow));
    unreadList.hidden = !messages.length;
    inboxCommand.hidden = !unread;
    inboxCommand.textContent = unread
      ? `integrations/roadside/df-channel --project ${project} --lane ${lane} inbox --limit 100`
      : "";
    return label;
  }

  function render(messages, inbox, error = "") {
    const rows = messages.map(messageRow);
    const latest = messages[0];
    let summary = error ? "Unavailable" : "0 messages";
    if (latest) {
      const count = rows.length === 1 ? "1 recent message" : `${rows.length} recent messages`;
      summary = `${count} · Latest from ${latest.sender} to ${latest.to}`;
    }
    const inboxSummary = renderInbox(inbox);
    panelSummary(panel.id, inboxSummary ? `${inboxSummary} · ${summary}` : summary);
    history.replaceChildren(...rows);
    history.hidden = !rows.length;
    historyLabel.hidden = !inbox || !rows.length;
    status.hidden = !!rows.length;
    status.textContent = error || "No orchestrator messages.";
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch(factoryUrl("/api/orchestrator-channel"), {
        cache: "no-store", signal: AbortSignal.timeout(10000),
      });
      if (!response.ok) throw new Error("Channel history unavailable");
      const {messages, inbox} = await response.json();
      render(messages, inbox);
    } catch {
      render([], null, "Channel history unavailable.");
    } finally { loading = false; }
  }

  panel.addEventListener("toggle", () => { if (panel.open) refresh(); });
  document.getElementById("refresh").addEventListener("click", refresh);
  refresh();
})();
