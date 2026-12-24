(() => {
  const field = id => document.getElementById(id);
  const availability = field("availability");
  const observed = field("observed-at");
  const interval = 2000;
  let delay = interval;
  let timer;
  let pending = false;
  let stopped = false;

  function memory(bytes) {
    for (const [size, unit] of [[2 ** 30, "GB"], [2 ** 20, "MB"], [1024, "KB"]]) {
      if (bytes >= size) return (bytes / size).toFixed(2) + " " + unit;
    }
    return bytes + " B";
  }

  function uptime(seconds) {
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor(seconds / 3600) % 24;
    const minutes = Math.floor(seconds / 60) % 60;
    if (days) return days + "d " + hours + "h";
    if (hours) return hours + "h " + minutes + "m";
    return minutes + "m " + seconds % 60 + "s";
  }

  function render({availability: state, observed_at, open_connections, memory_bytes, uptime_seconds}) {
    if (availability.textContent !== state) availability.textContent = state;
    availability.parentElement.className = "pill " + (state === "Live" ? "active" : "disabled");
    if (observed_at) {
      observed.dateTime = observed_at;
      observed.textContent = new Date(observed_at).toLocaleTimeString();
    } else if (observed_at === null) {
      observed.removeAttribute("datetime");
      observed.textContent = "";
    }
    field("connections").textContent = open_connections?.toLocaleString() ?? "—";
    field("memory").textContent = memory_bytes ? memory(memory_bytes) : "—";
    field("uptime").textContent = uptime_seconds == null ? "—" : uptime(uptime_seconds);
  }

  async function poll() {
    if (pending || stopped || document.hidden) return;
    pending = true;
    try {
      const response = await fetch("/ssm/status", {
        mode: "same-origin", cache: "no-store", signal: AbortSignal.timeout(6000),
        headers: {Accept: "application/json, text/html;q=0.1"}
      });
      if (response.status === 401 || response.status === 403) {
        stopped = true;
        render({availability: "Sign in required"});
        return;
      }
      if (!response.ok) throw new Error();
      const sample = await response.json();
      render(sample);
      stopped = sample.availability === "Disabled";
      delay = interval;
    } catch {
      render({availability: "Unavailable"});
      delay = Math.min(delay * 2, 30000);
    } finally {
      pending = false;
      if (!stopped && !document.hidden) timer = setTimeout(poll, delay);
    }
  }

  document.addEventListener("visibilitychange", () => {
    clearTimeout(timer);
    if (!document.hidden) poll();
  });
  poll();
})();
