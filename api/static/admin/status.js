(() => {
  const field = id => document.getElementById(id);
  const availability = field("availability");
  const observed = field("observed-at");
  const pause = field("pause-status");
  const interval = 2000;
  const windowMs = 60000;
  const points = [];
  let lastObservation = 0;
  let lastReceipt = 0;
  let gap = true;
  let delay = interval;
  let timer;
  let pending;
  let paused = false;
  let stopped = false;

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
        const x = 600 * (1 - (end - point.time) / windowMs);
        const y = 100 * (1 - point[direction] / peak);
        // Round caps on a zero-length segment make isolated observations visible.
        return i === 0 || point.gap ? `M${x},${y}h0` : `L${x},${y}`;
      });
      field(direction + "-line").setAttribute("d", path.join(" "));
    }
  }

  function setState(state) {
    if (availability.textContent !== state) availability.textContent = state;
    availability.parentElement.className = "pill " + (state === "Live" ? "active" : "disabled");
  }

  function render(sample) {
    const {availability: state, observed_at, open_connections, memory_bytes, uptime_seconds} = sample;
    setState(state);
    if (observed_at) {
      observed.dateTime = observed_at;
      observed.textContent = new Date(observed_at).toLocaleTimeString();
    } else if (observed_at === null) {
      observed.removeAttribute("datetime");
      observed.textContent = "";
    }
    field("connections").textContent = open_connections?.toLocaleString() ?? "—";
    field("memory").textContent = memory_bytes ? formatBytes(memory_bytes) : "—";
    field("uptime").textContent = uptime_seconds == null ? "—" : uptime(uptime_seconds);
    field("bandwidth").hidden = stopped;
    chart(sample);
  }

  async function poll() {
    if (pending || stopped || paused || document.hidden) return;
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
      stopped = sample.availability === "Disabled";
      render(sample);
      delay = interval;
    } catch {
      if (signal.aborted) return;
      render({availability: "Unavailable"});
      delay = Math.min(delay * 2, 30000);
    } finally {
      pending = null;
      if (!stopped && !paused && !document.hidden) timer = setTimeout(poll, signal.aborted ? 0 : delay);
    }
  }

  function refresh() {
    clearTimeout(timer);
    if (paused || document.hidden || stopped) {
      gap = true;
      pending?.abort();
    } else {
      poll();
    }
  }

  pause.addEventListener("click", () => {
    paused = !paused;
    pause.textContent = paused ? "Resume updates" : "Pause updates";
    setState(paused ? "Paused" : "Connecting");
    refresh();
  });
  document.addEventListener("visibilitychange", refresh);
  document.querySelector('form[action="/ssm/logout"]')?.addEventListener("submit", () => {
    stopped = true;
    refresh();
  });
  poll();
})();
