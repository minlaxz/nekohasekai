(() => {
  const field = id => document.getElementById(id);
  const availability = field("availability");
  const observed = field("observed-at");
  const usersAvailability = field("users-availability");
  const usersObserved = field("users-observed-at");
  const cells = document.querySelectorAll("[data-connections-for]");
  const disconnects = document.querySelectorAll("[data-disconnect-for]");
  const speeds = Array.from(document.querySelectorAll("[data-speed-for]"), cell => ({
    ref: cell.dataset.speedFor, upload: cell.querySelector("[data-upload-rate]"),
    download: cell.querySelector("[data-download-rate]")
  }));
  const activities = document.querySelectorAll("[data-activity-for] time");
  const revocations = document.querySelectorAll("[data-revocation-for]");
  const pause = field("pause-status");
  const interval = 2000;
  const windowMs = 60000;
  const points = [];
  const plot = document.querySelector(".traffic-plot svg").viewBox.baseVal;
  let lastObservation = 0;
  let lastReceipt = 0;
  let gap = true;
  let backoff = 0;
  let timer;
  let pending;
  let paused = false;
  let stopped = false;
  let latestUsers = null;

  function formatBytes(bytes) {
    for (const [size, unit] of [[2 ** 30, "GB"], [2 ** 20, "MB"], [1024, "KB"]]) {
      if (bytes >= size) return (bytes / size).toFixed(2) + " " + unit;
    }
    return Number(bytes.toFixed(2)) + " B";
  }

  function rate(value) {
    if (value == null) return "—";
    return value > 0 && value < 0.01 ? "<0.01 B/s" : formatBytes(value) + "/s";
  }

  function uptime(seconds) {
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor(seconds / 3600) % 24;
    const minutes = Math.floor(seconds / 60) % 60;
    if (days) return days + "d " + hours + "h";
    if (hours) return hours + "h " + minutes + "m";
    return minutes + "m " + seconds % 60 + "s";
  }

  function chart({availability, observed_at, download_bytes_per_second: download, upload_bytes_per_second: upload}) {
    field("download-rate").textContent = rate(download);
    field("upload-rate").textContent = rate(upload);
    const time = Date.parse(observed_at);
    const now = performance.now();
    if (availability !== "Live" || download == null || upload == null) {
      gap = true;
    } else if (time !== lastObservation) {
      if (time < lastObservation) points.length = 0;
      points.push({time, download, upload, gap: gap || time - lastObservation > interval * 1.5});
      lastObservation = time;
      lastReceipt = now;
      gap = false;
    }

    // Age the window even if the server keeps returning the same observation.
    const end = lastObservation + (now - lastReceipt);
    while (points.length > windowMs / interval + 1 || points[0]?.time < end - windowMs) points.shift();
    const peak = Math.max(1, ...points.map(p => Math.max(p.download, p.upload)));
    field("rate-peak").textContent = points.length ? rate(peak) : "—";
    for (const direction of ["download", "upload"]) {
      const path = points.map((point, i) => {
        const x = plot.width * (1 - (end - point.time) / windowMs);
        const y = plot.height * (1 - point[direction] / peak);
        // Round caps on a zero-length segment make isolated observations visible.
        return i === 0 || point.gap ? `M${x},${y}h0` : `L${x},${y}`;
      });
      field(direction + "-line").setAttribute("d", path.join(" "));
    }
  }

  function setState(label, state) {
    if (label.textContent !== state) label.textContent = state;
    label.parentElement.className = "pill " + (state === "Live" ? "active" : "disabled");
  }

  function setTime(element, time) {
    if (time) {
      element.dateTime = time;
      element.textContent = new Date(time).toLocaleTimeString();
    } else if (time === null) {
      element.removeAttribute("datetime");
      element.textContent = "";
    }
  }

  function ago(seconds) {
    for (const [unit, size] of [["d", 86400], ["h", 3600], ["m", 60]]) {
      if (seconds >= size) return Math.floor(seconds / size) + unit + " ago";
    }
    return "just now";
  }

  function updateDisconnects() {
    for (const button of disconnects) {
      const ref = button.dataset.disconnectFor;
      const ready = canPoll() && latestUsers?.availability === "Live" && latestUsers.complete;
      const token = ready && latestUsers.disconnect_tokens?.[ref];
      button.disabled = !token || token === button.dataset.used || button.hasAttribute("aria-busy");
      if (!button.dataset.used) {
        button.nextElementSibling.textContent = token ? "Access stays unchanged." : "Needs a fresh, complete observation.";
      }
    }
  }

  function disconnectMessage({result, targets, remaining, new: opened}) {
    const messages = {
      no_targets: "No open connections were observed.",
      gone: `All ${targets} original connections were gone at verification.`,
      partial: `${remaining} of ${targets} original connections remained open.`,
      failed: `All ${targets} original connections remained open.`,
      unverified: `Could not verify the outcome for ${targets} original connections.`,
      unavailable: "Connection control is unavailable.",
      stale: "The observation or identity changed. Check the latest count before trying again.",
      protected: "Remove the Admin flag before disconnecting this user.",
      busy: "Another disconnect is in progress. Try again after it finishes."
    };
    const message = messages[result] || "Could not verify the outcome.";
    return opened ? message + ` ${opened} new connections were observed and left alone.` : message;
  }

  for (const button of disconnects) {
    button.addEventListener("click", async () => {
      const {disconnectFor: identity_ref, username} = button.dataset;
      const token = latestUsers?.disconnect_tokens?.[identity_ref];
      const count = latestUsers?.counts?.[identity_ref];
      if (button.disabled || !token || count == null) return;
      if (!confirm(`Disconnect ${username}? Observed open connections: ${count}. Access stays unchanged. An authorized user can reconnect immediately.`)) return;
      const notice = button.nextElementSibling;
      button.dataset.used = token;
      button.setAttribute("aria-busy", "true");
      button.disabled = true;
      notice.textContent = "Disconnecting and checking the original connections…";
      try {
        const response = await fetch("/ssm/disconnect", {
          method: "POST", mode: "same-origin", cache: "no-store", signal: AbortSignal.timeout(12000),
          headers: {"Content-Type": "application/json", Accept: "application/json"},
          body: JSON.stringify({username, identity_ref, token})
        });
        notice.textContent = response.status === 401 ? "Sign in again." : disconnectMessage(await response.json());
      } catch {
        notice.textContent = "Could not verify the outcome. Check the latest count before trying again.";
      } finally {
        button.removeAttribute("aria-busy");
        updateDisconnects();
      }
    });
  }

  function renderUsers(users) {
    latestUsers = users;
    updateDisconnects();
    const live = users.availability === "Live";
    setState(usersAvailability, live && users.complete === false ? "Incomplete" : users.availability);
    setTime(usersObserved, users.observed_at);
    for (const cell of cells) {
      const count = live ? users.counts?.[cell.dataset.connectionsFor] : null;
      cell.textContent = count?.toLocaleString() ?? "—";
    }
    for (const {ref, upload, download} of speeds) {
      const current = live ? users.rates?.[ref] : null;
      upload.textContent = rate(current?.upload_bytes_per_second);
      download.textContent = rate(current?.download_bytes_per_second);
    }
    const revoked = new Set(live ? users.traffic_after_revocation : []);
    for (const warning of revocations) warning.hidden = !revoked.has(warning.dataset.revocationFor);
    for (const element of activities) {
      const cell = element.parentElement;
      const latest = users.last_activity?.[cell.dataset.activityFor];
      if (latest && (!element.dateTime || Date.parse(latest) >= Date.parse(element.dateTime))) {
        element.dateTime = latest;
        cell.parentElement.title = latest;
      }
      if (element.dateTime) element.textContent = ago((Date.now() - Date.parse(element.dateTime)) / 1000);
    }
  }

  function render(sample) {
    const {availability: state, observed_at, open_connections, memory_bytes, uptime_seconds, user_connections} = sample;
    setState(availability, state);
    setTime(observed, observed_at);
    if (usersAvailability) renderUsers(user_connections ?? {availability: stopped ? state : "Unavailable"});
    field("connections").textContent = open_connections?.toLocaleString() ?? "—";
    field("memory").textContent = memory_bytes ? formatBytes(memory_bytes) : "—";
    field("uptime").textContent = uptime_seconds == null ? "—" : uptime(uptime_seconds);
    const bandwidth = field("bandwidth");
    bandwidth.hidden = stopped;
    bandwidth.toggleAttribute("data-background-only", state === "Disabled");
    chart(sample);
  }

  function canPoll() {
    return !stopped && !paused && !document.hidden;
  }

  async function poll() {
    if (pending || !canPoll()) return;
    const started = performance.now();
    pending = new AbortController();
    const {signal} = pending;
    try {
      const response = await fetch("/ssm/status", {
        mode: "same-origin", cache: "no-store", signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]),
        headers: {Accept: "application/json, text/html;q=0.1"}
      });
      if (response.status === 401 || response.status === 403) {
        stopped = true;
        render({availability: "Sign in required"});
        return;
      }
      if (!response.ok) throw new Error();
      const sample = await response.json();
      if (signal.aborted) return;
      stopped = sample.availability === "Disabled" && !activities.length;
      render(sample);
      // A valid snapshot reports native health. Only failed HTTP reads back off.
      backoff = 0;
    } catch {
      if (signal.aborted) return;
      render({availability: "Unavailable"});
      backoff = Math.min((backoff || interval) * 2, 30000);
    } finally {
      pending = null;
      if (canPoll()) {
        const delay = backoff || Math.max(0, interval - (performance.now() - started));
        timer = setTimeout(poll, signal.aborted ? 0 : delay);
      }
    }
  }

  function refresh() {
    for (const button of disconnects) button.disabled = true;
    clearTimeout(timer);
    if (!canPoll()) {
      gap = true;
      pending?.abort();
    } else {
      poll();
    }
  }

  const directoryView = field("directory-view");
  if (directoryView) {
    const container = field("directory-users");
    const rows = Array.from(container.querySelectorAll(".user"));
    directoryView.hidden = false;
    field("apply-directory").addEventListener("click", () => {
      const focused = container.contains(document.activeElement) ? document.activeElement : null;
      const selection = focused && typeof focused.selectionStart === "number"
        ? [focused.selectionStart, focused.selectionEnd, focused.selectionDirection] : null;
      const filter = field("user-filter").value;
      const sort = field("user-sort").value;
      const live = latestUsers?.availability === "Live";
      const values = rows.map((row, index) => {
        const ref = row.querySelector("[data-connections-for]")?.dataset.connectionsFor;
        const count = live && ref ? latestUsers.counts?.[ref] : null;
        const rates = live && ref ? latestUsers.rates?.[ref] : null;
        const upload = rates?.upload_bytes_per_second;
        const download = rates?.download_bytes_per_second;
        const time = row.querySelector("[data-activity-for] time")?.dateTime;
        const activity = time ? Date.parse(time) : null;
        const revoked = live && ref && latestUsers.traffic_after_revocation?.includes(ref);
        const matches = filter === "all" || (filter === "open" && count > 0) ||
          (filter === "transferring" && (upload > 0 || download > 0)) ||
          (filter === "revoked" && revoked);
        const value = sort === "upload" ? upload : sort === "download" ? download :
          sort === "activity" && Number.isFinite(activity) ? activity : null;
        const unknown = filter !== "all" && (!live || !ref ||
          (filter === "open" && count == null) ||
          (filter === "transferring" && !matches && (upload == null || download == null)) ||
          (filter === "revoked" && count == null && !revoked));
        return {row, index, matches, unknown, value: Number.isFinite(value) ? value : null};
      });
      values.sort((a, b) => {
        if (sort === "default") return a.index - b.index;
        if (a.value === null) return b.value === null ? a.index - b.index : 1;
        if (b.value === null) return -1;
        return b.value - a.value || a.index - b.index;
      });
      const anyMatches = values.some(item => item.matches);
      const anyUnknown = values.some(item => item.unknown);
      const message = field("directory-empty");
      message.hidden = anyMatches && !anyUnknown;
      message.textContent = (anyMatches ? "" : anyUnknown ? "No known matches. " : "No users match this view. ") +
        (anyUnknown ? "Some users have unavailable or disputed observations." : "");
      for (const item of values) {
        item.row.hidden = !item.matches;
        container.append(item.row);
      }
      if (focused && !focused.closest(".user").hidden) {
        focused.focus({preventScroll: true});
        if (selection) focused.setSelectionRange(...selection);
      }
    });
  }

  pause.addEventListener("click", () => {
    paused = !paused;
    pause.textContent = paused ? "Resume updates" : "Pause updates";
    setState(availability, paused ? "Paused" : "Connecting");
    if (usersAvailability) setState(usersAvailability, paused ? "Paused" : "Connecting");
    refresh();
  });
  document.addEventListener("visibilitychange", refresh);
  document.querySelector('form[action="/ssm/logout"]')?.addEventListener("submit", () => {
    stopped = true;
    refresh();
  });
  poll();
})();
