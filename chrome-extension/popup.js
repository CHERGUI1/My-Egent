const statusPill = document.getElementById("statusPill");
const secretInput = document.getElementById("secretInput");
const saveBtn = document.getElementById("saveBtn");
const clearBtn = document.getElementById("clearBtn");
const errBox = document.getElementById("errBox");

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "popup_status" }, (resp) => {
    if (chrome.runtime.lastError || !resp) {
      statusPill.textContent = "Disconnected";
      statusPill.className = "pill off";
      return;
    }
    if (resp.connected) {
      statusPill.textContent = "Connected to JARVIS";
      statusPill.className = "pill ok";
    } else if (resp.hasSecret) {
      statusPill.textContent = "Paired · Waiting for JARVIS";
      statusPill.className = "pill off";
    } else {
      statusPill.textContent = "Not Paired";
      statusPill.className = "pill off";
    }
    errBox.textContent = resp.lastError || "";
  });
}

saveBtn.addEventListener("click", () => {
  const secret = secretInput.value.trim();
  if (secret.length < 16) {
    errBox.textContent = "Paste the full pairing secret from JARVIS.";
    return;
  }
  errBox.textContent = "";
  chrome.runtime.sendMessage({ type: "popup_set_secret", secret }, () => {
    secretInput.value = "";
    setTimeout(refreshStatus, 500);
  });
});

clearBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "popup_clear_secret" }, () => {
    setTimeout(refreshStatus, 300);
  });
});

refreshStatus();
