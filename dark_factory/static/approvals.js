(() => {
  const el = name => document.getElementById("approval-" + name);
  const dialog = el("dialog"), inbox = el("inbox"), select = el("select");
  const seen = new Set(), drafts = new Map();
  let requests = [], current = null, saving = false, polling = false;
  const stamp = seconds => new Date(seconds * 1000).toLocaleString("en-GB");
  const label = row => [row.project, row.lane, row.job].join(" · ");

  const q = name => document.getElementById("question-" + name);
  const chat = q("chat"), reply = q("reply"), picker = q("select");
  const answers = new Map();
  let questions = [], selected = null, generation = 0, unavailable = [];
  const retryMessage = "Channel unavailable. Retrying…";

  function checkChannel() {
    q("send").disabled = !selected || unavailable.includes(selected.project);
    if (selected && q("send").disabled) q("status").textContent = retryMessage;
    else if (q("status").textContent === retryMessage) q("status").textContent = "";
  }

  function expand(value) {
    chat.hidden = !value;
    q("toggle").setAttribute("aria-expanded", String(value));
    if (value) questions.forEach(row => seen.add(row.id));
  }

  let choiceInputs = [];

  function draft() {
    if (!selected.options) return reply.value;
    return choiceInputs.filter(input => input.checked).map(input => input.value).join("\n");
  }

  function renderChoices(row, saved) {
    const options = row.options || [];
    reply.hidden = q("label").hidden = options.length > 0;
    q("choices").hidden = !options.length;
    q("instruction").textContent = row.multiple ? "Choose one or more" : "Choose one";
    q("options").replaceChildren();
    const picked = new Set(saved.split("\n"));
    choiceInputs = options.map((option, index) => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = row.multiple ? "checkbox" : "radio";
      input.name = "question-option";
      input.value = option;
      input.checked = picked.has(option);
      const text = document.createElement("span");
      text.textContent = option;
      label.append(input, text);
      if (row.recommended.includes(index + 1)) {
        const badge = document.createElement("strong");
        badge.textContent = "Agent recommends";
        label.append(badge);
      }
      q("options").append(label);
      return input;
    });
  }

  function choose(row) {
    if (selected) answers.set(selected.id, draft());
    selected = row;
    const saved = answers.get(row.id) || "";
    renderChoices(row, saved);
    reply.value = row.options ? "" : saved;
    picker.value = row.id;
    q("sender").textContent = row.project + " · " + row.sender;
    q("text").textContent = row.question;
    q("meta").textContent = stamp(row.issued) + " · " + row.id;
    q("status").textContent = "";
    checkChannel();
  }

  function renderQuestions(rows) {
    questions = rows;
    const active = questions.find(row => row.id === selected?.id);
    if (!active) {
      if (selected && document.activeElement === reply) reply.blur();
      selected = null;
      reply.value = "";
      q("status").textContent = "";
    }
    const ids = new Set(rows.map(row => row.id));
    for (const id of answers.keys()) if (!ids.has(id)) answers.delete(id);
    q("count").textContent = String(rows.length);
    q("dock").hidden = !rows.length;
    if (!rows.length) {
      expand(false);
      picker.replaceChildren();
      renderChoices({}, "");
      for (const name of ["sender", "text", "meta"]) q(name).textContent = "";
      return;
    }
    picker.hidden = rows.length < 2;
    picker.replaceChildren(...rows.map(row => new Option(
      [row.project, row.sender, row.question.slice(0, 55)].join(" · "), row.id)));
    if (!active || active.question !== selected.question) choose(active || rows[0]);
    else selected = active;
    picker.value = selected.id;
    checkChannel();
    if (!document.hidden && !dialog.open && !document.querySelector("dialog[open]")
        && rows.some(row => !seen.has(row.id))) {
      expand(true);
      alertOnce();
    }
  }

  async function sendReply() {
    if (!selected || saving || q("send").disabled) return;
    const {id, token, project} = selected;
    const note = draft().trim();
    if (!note) {
      q("status").textContent = selected.options ? "Select an option first." : "Write a reply first.";
      return;
    }
    generation++;
    saving = true;
    q("send").disabled = q("choices").disabled = reply.disabled = picker.disabled = true;
    q("status").textContent = "Sending…";
    try {
      const response = await fetch("/api/questions", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Dark-Factory-Approval": token},
        body: JSON.stringify({id, project, status: "answered", note}),
      });
      const result = await response.json();
      if (!response.ok) {
        q("status").textContent = result.error;
        return;
      }
      renderQuestions(questions.filter(row => row.id !== id));
    } catch {
      q("status").textContent = "Reply unconfirmed. Checking the inbox…";
    } finally {
      saving = false;
      q("choices").disabled = reply.disabled = picker.disabled = false;
      checkChannel();
      poll();
    }
  }

  q("toggle").onclick = () => expand(chat.hidden);
  q("minimize").onclick = () => expand(false);
  picker.onchange = () => choose(questions.find(row => row.id === picker.value));
  q("send").onclick = sendReply;
  chat.addEventListener("keydown", event => {
    if (event.key === "Escape") expand(false);
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      sendReply();
    }
  });

  const sound = el("sound");
  const muteKey = "df-approval-muted", alertedKey = "df-approval-alerted";
  let audio, muted = false;
  try { muted = localStorage.getItem(muteKey) === "yes"; } catch { /* Optional storage. */ }

  function soundLabel() {
    q("sound").textContent = sound.textContent = !muted && audio?.state === "running" ? "Mute sound" : "Enable sound";
  }

  function chime() {
    const start = audio.currentTime + 0.02;
    for (const [frequency, offset] of [[660, 0], [880, 0.14]]) {
      const tone = audio.createOscillator(), gain = audio.createGain();
      const at = start + offset;
      tone.frequency.value = frequency;
      gain.gain.setValueAtTime(0, at);
      gain.gain.linearRampToValueAtTime(0.09, at + 0.012);
      gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.36);
      tone.connect(gain).connect(audio.destination);
      tone.start(at);
      tone.stop(at + 0.37);
    }
  }

  async function alertOnce(preview = false) {
    if (muted || !window.AudioContext) return;
    try {
      if (!audio) {
        audio = new window.AudioContext();
        audio.onstatechange = soundLabel;
      }
      if (preview) await audio.resume();
      soundLabel();
      // Never queue a blocked chime that might play on an unrelated later click.
      if (audio.state !== "running" || muted) return;
      const ids = [...requests, ...questions].map(row => row.id);
      if (!preview) {
        try {
          const alerted = JSON.parse(localStorage.getItem(alertedKey) || "[]");
          if (ids.every(id => alerted.includes(id))) return;
        } catch { /* The page still tracks seen requests. */ }
      }
      chime();
      try { localStorage.setItem(alertedKey, JSON.stringify(ids)); } catch { /* Optional storage. */ }
    } catch { soundLabel(); }
  }

  if (window.AudioContext) {
    q("sound").hidden = sound.hidden = false;
    q("sound").onclick = sound.onclick = () => {
      muted = !muted && audio?.state === "running";
      try { localStorage.setItem(muteKey, muted ? "yes" : "no"); } catch { /* Optional storage. */ }
      if (muted) soundLabel();
      else alertOnce(true);
    };
    window.addEventListener("storage", event => {
      if (event.key === muteKey) {
        muted = event.newValue === "yes";
        soundLabel();
      }
    });
  }

  function show(row) {
    if (current) drafts.set(current.id, el("note").value);
    current = row;
    el("detail").hidden = !row;
    el("close").textContent = row ? "Later" : "Close";
    if (!row) return;
    select.value = row.id;
    el("lane").textContent = row.project + " · " + row.lane;
    el("job").textContent = row.job;
    el("scope").textContent = row.scope;
    el("files").textContent = row.paths.join("\n");
    el("revision").textContent = row.revision;
    el("time").textContent = stamp(row.issued) + " by " + row.sender;
    el("id").textContent = row.id;
    el("note").value = drafts.get(row.id) || "";
  }

  function open(message = "") {
    lock(false);
    el("choice").hidden = requests.length < 2;
    select.replaceChildren(...requests.map(row => new Option(label(row), row.id)));
    requests.forEach(row => seen.add(row.id));
    show(requests[0]);
    el("status").textContent = message || (current ? "" : "No pending requests.");
    if (!dialog.open) dialog.showModal();
  }

  function updateCount() {
    inbox.hidden = false;
    inbox.textContent = "Approvals · " + requests.length + (el("warning").hidden ? "" : " · partial");
    inbox.classList.toggle("pending", requests.length > 0);
  }

  async function poll() {
    if (polling || saving) return;
    polling = true;
    const started = generation;
    try {
      const response = await fetch("/api/approvals", {cache: "no-store"});
      const data = await response.json();
      if (saving || generation !== started) return;
      if (!response.ok) throw new Error();
      if (!data.enabled) {
        inbox.hidden = true;
        renderQuestions([]);
        if (dialog.open) dialog.close();
        return;
      }
      // A failed channel read is not a decision. Retain its last known pending items.
      unavailable = data.unavailable || [];
      const retained = rows => rows.filter(row => unavailable.includes(row.project));
      requests = [...data.requests, ...retained(requests)];
      el("warning").hidden = !data.unavailable?.length;
      el("warning").textContent = data.unavailable?.length
        ? "Retrying unavailable channels: " + data.unavailable.join(", ") : "";
      updateCount();
      el("history").hidden = !data.history.length;
      el("log").replaceChildren(...data.history.map(row => {
        const item = document.createElement("p");
        item.textContent = [label(row), row.status.toUpperCase() + " · " + stamp(row.decided),
          row.id, row.revision, row.paths.join(", "), row.scope, row.note].filter(Boolean).join("\n");
        return item;
      }));
      if (dialog.open && (current || !el("next").hidden)) {
        if (!requests.length) {
          dialog.close();
        } else if (current && !requests.some(row => row.token === current.token)) {
          show(null);
          el("choice").hidden = true;
          el("status").textContent = "Request closed or changed.";
          el("next").hidden = false;
        }
      }
      renderQuestions([...(data.questions || []), ...retained(questions)]);
      if (!document.hidden && !document.querySelector("dialog[open], input:focus, textarea:focus, select:focus, [contenteditable]:focus")
          && requests.some(row => !seen.has(row.id))) {
        open();
        alertOnce();
      }
    } catch {
      inbox.hidden = false;
      inbox.textContent = "Approvals · offline";
      if (dialog.open) el("status").textContent = "Inbox unavailable. Retrying…";
    } finally {
      polling = false;
      if (!saving && generation !== started) poll();
    }
  }

  function lock(value) {
    for (const name of ["approve", "decline", "close", "select", "note"]) el(name).disabled = value;
  }

  async function decide(status) {
    if (!current || saving) return;
    const {id, token, project, job, lane} = current;
    generation++;
    saving = true;
    lock(true);
    el("status").textContent = "Saving…";
    try {
      const response = await fetch("/api/approvals", {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Dark-Factory-Approval": token},
        body: JSON.stringify({id, project, status, note: el("note").value.trim()}),
      });
      const result = await response.json();
      if (!response.ok) {
        el("status").textContent = result.error;
        return;
      }
      requests = requests.filter(row => row.id !== id);
      updateCount();
      show(null);
      drafts.delete(id);
      el("choice").hidden = true;
      el("status").textContent = job + " " + status + ". Notices queued for " + lane + " and DF-orc-1.";
      el("next").hidden = !requests.length;
      if (!requests.length) dialog.close();
    } catch {
      el("status").textContent = "Save unconfirmed. Check recent decisions before retrying.";
    } finally {
      saving = false;
      lock(false);
      poll();
    }
  }

  dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    if (!dialog.open) { show(null); lock(false); el("next").hidden = true; }
  });
  el("close").onclick = () => dialog.close();
  el("next").onclick = () => { el("next").hidden = true; open(); };
  inbox.onclick = () => open();
  select.onchange = () => {
    lock(false);
    el("status").textContent = "";
    const selected = requests.find(row => row.id === select.value);
    show(selected);
    if (!selected) el("status").textContent = "This request closed. Reopen Approvals.";
  };
  el("approve").onclick = () => decide("approved");
  el("decline").onclick = () => decide("declined");
  poll();
  setInterval(poll, 5000);
})();
