const pill = document.getElementById("status-pill");
const btnPersonal = document.getElementById("btn-personal");
const btnWork = document.getElementById("btn-work");
const btnToggle = document.getElementById("btn-toggle");
const btnDetach = document.getElementById("btn-detach");
const socketInfo = document.getElementById("socket-info");
const errorInfo = document.getElementById("error-info");

let currentState = null;

function render(s) {
  currentState = s;
  btnPersonal.className = s.profile === "personal" ? "active-personal" : "";
  btnWork.className = s.profile === "work" ? "active-work" : "";
  btnToggle.textContent = s.enabled ? "Pause" : "Resume";
  btnToggle.disabled = !s.profile;
  btnDetach.textContent = `Detach (${s.attachedCount || 0})`;

  if (!s.profile) {
    pill.textContent = "Unconfigured";
    pill.className = "pill warn";
    socketInfo.textContent = "Pick 1 Abhik (personal) or 2 Work (work) once for this profile.";
  } else if (!s.enabled) {
    pill.textContent = "Paused";
    pill.className = "pill";
    socketInfo.textContent = `Profile "${s.profile}" paused.`;
  } else if (s.connected) {
    pill.textContent = "Connected";
    pill.className = "pill ok";
    socketInfo.textContent = `~/Library/Caches/helium-bridge/${s.profile}.sock`;
  } else {
    pill.textContent = "Disconnected";
    pill.className = "pill err";
    socketInfo.textContent = `Waiting for native host (${s.profile}.sock)…`;
  }
  errorInfo.textContent = s.lastError && !s.connected ? s.lastError : "";
}

async function refresh() {
  const s = await chrome.runtime.sendMessage({ action: "getStatus" });
  render(s);
}

btnPersonal.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ action: "setProfile", profile: "personal" });
  setTimeout(refresh, 250);
});

btnWork.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ action: "setProfile", profile: "work" });
  setTimeout(refresh, 250);
});

btnToggle.addEventListener("click", async () => {
  if (!currentState) return;
  await chrome.runtime.sendMessage({ action: "setEnabled", enabled: !currentState.enabled });
  setTimeout(refresh, 200);
});

btnDetach.addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ action: "detachAll" });
  refresh();
});

refresh();
