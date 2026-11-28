const $ = (id) => document.getElementById(id);

const state = {
  sarvamKeySet: false,
  recording: false,
  audioCtx: null,
  mediaStream: null,
  audioWs: null,
  eventsWs: null,
};

function renderStatus(status) {
  $("resolverBadge").textContent = `Resolver: ${status.active_resolver_label}`;
  $("modeBadge").textContent = `Bridge: ${status.bridge_mode_label}`;

  state.sarvamKeySet = Boolean(status.sarvam_key_set);
  const micBtn = $("micBtn");
  micBtn.disabled = !state.sarvamKeySet;
  micBtn.title = state.sarvamKeySet ? "Toggle microphone" : "SARVAM_API_KEY not set";

  const banners = [];
  if (!status.gemini_key_set) {
    banners.push("GEMINI_API_KEY not set — using Offline rule-based parser.");
  }
  if (!status.sarvam_key_set) {
    banners.push("SARVAM_API_KEY not set — browser microphone STT is disabled. Text input works normally.");
  }
  $("banners").innerHTML = banners.map((b) => `<div class="banner">${escapeHtml(b)}</div>`).join("");

  if (status.mapping) {
    const m = status.mapping;
    $("mappingInfo").textContent = `Mapped headers on row ${m.header_row}: item=col ${m.item + 1}, good=col ${m.good_qty + 1}, expired=col ${m.expired_qty + 1}, flag=col ${m.flag_note + 1}`;
  } else {
    $("mappingInfo").textContent = "";
  }

  if (status.sheet) {
    renderSheet(status.sheet, status.mapping ? status.mapping.header_row : 1);
  }
}

function renderSheet(sheet, headerRow) {
  const rows = sheet.rows || [];
  const lastRow = sheet.last_written_row;
  const flagged = new Set(sheet.flagged_rows || []);

  const html = rows
    .map((row, idx) => {
      const rowNum = idx + 1;
      const classes = [];
      if (rowNum === headerRow) classes.push("header-row");
      if (rowNum === lastRow) classes.push("new-row");
      if (flagged.has(rowNum)) classes.push("flagged-row");
      const cells = row
        .map((cell) => `<td>${cell === null || cell === undefined ? "" : escapeHtml(String(cell))}</td>`)
        .join("");
      return `<tr class="${classes.join(" ")}"><td class="muted">${rowNum}</td>${cells}</tr>`;
    })
    .join("");
  $("sheetBody").innerHTML = html;
}

async function refreshLog() {
  const res = await fetch("/api/log");
  const data = await res.json();
  const entries = data.entries || [];
  $("logList").innerHTML = entries
    .map((e) => {
      const tag = e.outcome ? `${e.stage}: ${e.outcome}` : e.stage;
      const err = e.error ? ` — ${escapeHtml(e.error)}` : "";
      return `<div class="log-item"><strong>[${escapeHtml(tag)}]</strong> ${escapeHtml(e.raw_transcript || "")}${err}</div>`;
    })
    .join("");
}

async function sendTranscript() {
  const input = $("transcriptInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  $("liveTranscript").textContent = `Sent: ${text}`;
  const res = await fetch("/api/transcript", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ transcript: text }),
  });
  const data = await res.json();
  if (data.error) {
    $("statusBox").textContent = `Error: ${data.error}`;
  }
  await refreshLog();
}

function connectEvents() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  state.eventsWs = ws;

  ws.onopen = () => {
    $("wsBadge").textContent = "WS: connected";
  };
  ws.onclose = () => {
    $("wsBadge").textContent = "WS: reconnecting";
    setTimeout(connectEvents, 1500);
  };
  ws.onmessage = async (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "init" || msg.type === "sheet_update") {
      if (msg.status) renderStatus(msg.status);
      if (msg.type === "sheet_update") await refreshLog();
    } else if (msg.type === "partial") {
      $("liveTranscript").textContent = `[Partial] ${msg.text}`;
    } else if (msg.type === "final") {
      $("liveTranscript").textContent = `[Final] ${msg.text}`;
    } else if (msg.type === "status") {
      $("statusBox").textContent = msg.message;
    } else if (msg.type === "tone") {
      const dot = $("toneDot");
      dot.className = `dot ${msg.tone === "clean" ? "" : msg.tone}`;
    } else if (msg.type === "error") {
      $("statusBox").textContent = `Error: ${msg.message}`;
    }
  };
}

async function toggleMic() {
  if (state.recording) {
    stopMic();
    return;
  }
  if (!state.sarvamKeySet) return;

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const ctx = new AudioContext();
    await ctx.audioWorklet.addModule("/static/pcm-worklet.js");

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/audio`);
    ws.binaryType = "arraybuffer";

    const source = ctx.createMediaStreamSource(stream);
    const worklet = new AudioWorkletNode(ctx, "pcm16-processor", {
      processorOptions: { inputRate: ctx.sampleRate },
    });
    worklet.port.onmessage = (e) => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(e.data);
      }
    };
    source.connect(worklet);

    state.audioCtx = ctx;
    state.mediaStream = stream;
    state.audioWs = ws;
    state.recording = true;
    $("micBtn").textContent = "Stop Mic";
    $("micBtn").classList.add("recording");
  } catch (err) {
    $("statusBox").textContent = `Mic error: ${err.message || err}`;
    stopMic();
  }
}

function stopMic() {
  state.recording = false;
  $("micBtn").textContent = "Start Mic";
  $("micBtn").classList.remove("recording");
  if (state.audioWs) {
    state.audioWs.close();
    state.audioWs = null;
  }
  if (state.mediaStream) {
    state.mediaStream.getTracks().forEach((t) => t.stop());
    state.mediaStream = null;
  }
  if (state.audioCtx) {
    state.audioCtx.close();
    state.audioCtx = null;
  }
}

function escapeHtml(str) {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

$("sendBtn").addEventListener("click", sendTranscript);
$("transcriptInput").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendTranscript();
});
$("micBtn").addEventListener("click", toggleMic);
$("resetBtn").addEventListener("click", async () => {
  const res = await fetch("/api/reset", { method: "POST" });
  renderStatus(await res.json());
});
$("messyBtn").addEventListener("click", async () => {
  const res = await fetch("/api/demo/messy", { method: "POST" });
  renderStatus(await res.json());
});

(async () => {
  const res = await fetch("/api/status");
  renderStatus(await res.json());
  await refreshLog();
  connectEvents();
})();
