const selected = new Set();

const resultBanner = document.getElementById("result-banner");
const connStatus = document.getElementById("conn-status");
const historyList = document.getElementById("history-list");
const selectAllBtn = document.getElementById("select-all");
const selectClearBtn = document.getElementById("select-clear");
const cmdButtons = document.querySelectorAll(".cmd-buttons .btn");
const chips = document.querySelectorAll(".chip");

const STATE_MAP = { "1": "ON", "2": "OFF" };
const busy = new Set();

function authCheck(res) {
    if (res.status === 401) {
        window.location.href = "/login";
        throw new Error("unauthorized");
    }
    return res;
}

function showBanner(message, ok, persist) {
    resultBanner.textContent = message;
    resultBanner.className = "result-banner " + (ok ? "ok" : "err");
    if (!persist) {
        clearTimeout(showBanner._timer);
        showBanner._timer = setTimeout(() => {
            resultBanner.classList.add("hidden");
        }, 12000);
    }
}

function setConnStatus(state) {
    connStatus.className = "conn-status " + state;
    connStatus.textContent =
        state === "connected" ? "BMS Connected" :
        state === "disconnected" ? "BMS Disconnected" : "Checking BMS...";
}

function setChipStatus(stringNo, state, text) {
    const chip = document.querySelector(`.chip[data-string="${stringNo}"]`);
    const status = document.getElementById("chip-status-" + stringNo);
    if (chip) {
        chip.classList.remove("selected", "sending", "ok", "fail");
        if (state) chip.classList.add(state);
    }
    if (status) status.textContent = text || "";
}

function updateChipLive(stringNo, s) {
    const pre = document.getElementById("pre-" + stringNo);
    const main = document.getElementById("main-" + stringNo);
    if (!s || !s.fresh) {
        const live = document.getElementById("chip-live-" + stringNo);
        if (live) live.classList.add("stale");
        if (pre) pre.textContent = "Pre:-";
        if (main) main.textContent = "Main:-";
        return;
    }
    const live = document.getElementById("chip-live-" + stringNo);
    if (live) live.classList.remove("stale");
    if (pre) pre.textContent = "Pre:" + (STATE_MAP[s.preConSts] || "?");
    if (main) main.textContent = "Main:" + (STATE_MAP[s.mainConsSts] || "?");
}

function renderSelection() {
    chips.forEach((chip) => {
        const n = chip.dataset.string;
        const isSelected = selected.has(n);
        chip.classList.toggle("selected", isSelected);
        if (!isSelected && !busy.has(n)) setChipStatus(n, "", "");
    });
    setCmdButtonsDisabled();
}

function setCmdButtonsDisabled() {
    const hasSelection = selected.size > 0;
    const anyBusy = busy.size > 0;
    cmdButtons.forEach((btn) => {
        btn.disabled = !hasSelection || anyBusy;
    });
    selectAllBtn.disabled = anyBusy;
    selectClearBtn.disabled = anyBusy;
}

function prependHistory(message, ok, time) {
    const li = document.createElement("li");
    li.className = ok ? "ok" : "err";
    const msg = document.createElement("span");
    msg.className = "msg";
    msg.textContent = message;
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = time || "";
    li.appendChild(msg);
    li.appendChild(t);
    historyList.prepend(li);
    while (historyList.children.length > 50) {
        historyList.removeChild(historyList.lastChild);
    }
}

async function refreshStatus() {
    try {
        const res = await fetch("/api/status");
        authCheck(res);
        if (!res.ok) throw new Error("bad status");
        const data = await res.json();
        setConnStatus(data.connected ? "connected" : "disconnected");
        const strings = data.strings || {};
        Object.keys(strings).forEach((n) => {
            updateChipLive(n, strings[n]);
        });
    } catch (err) {
        setConnStatus("disconnected");
    }
}

async function sendCommand(action) {
    const strings = [...selected].sort();
    if (strings.length === 0) return;

    strings.forEach((n) => busy.add(n));
    setCmdButtonsDisabled();
    strings.forEach((n) => setChipStatus(n, "sending", "WAIT…"));

    try {
        const res = await fetch("/api/send", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ strings, action }),
        });
        authCheck(res);
        const data = await res.json();

        const results = data.results || [];
        const resultByString = {};
        results.forEach((r) => {
            resultByString[r.string] = r;
        });

        let allOk = true;
        let someFailed = false;
        strings.forEach((n) => {
            const r = resultByString[n];
            if (r && r.success) {
                setChipStatus(n, "ok", "OK");
            } else {
                allOk = false;
                someFailed = true;
                setChipStatus(n, "fail", "FAIL");
            }
        });

        showBanner(
            allOk
                ? `${action.toUpperCase()} confirmed on strings ${strings.join(", ")} ✔`
                : `FAILED — ${(resultByString[strings.find((n) => resultByString[n] && !resultByString[n].success)] || {}).message || "see log"}`,
            allOk,
            someFailed
        );

        results.forEach((r) => {
            prependHistory(r.message, r.success, r.sent_at);
        });
    } catch (err) {
        const msg = `Request failed: ${err.message}`;
        showBanner(msg, false, true);
        strings.forEach((n) => setChipStatus(n, "fail", "FAIL"));
        prependHistory(msg, false, new Date().toLocaleTimeString());
    } finally {
        strings.forEach((n) => busy.delete(n));
        setCmdButtonsDisabled();
        refreshStatus();
    }
}

chips.forEach((chip) => {
    chip.addEventListener("click", () => {
        const n = chip.dataset.string;
        if (busy.has(n)) return;
        if (selected.has(n)) {
            selected.delete(n);
        } else {
            selected.add(n);
        }
        renderSelection();
    });
});

selectAllBtn.addEventListener("click", () => {
    chips.forEach((chip) => selected.add(chip.dataset.string));
    renderSelection();
});

selectClearBtn.addEventListener("click", () => {
    selected.clear();
    renderSelection();
});

cmdButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
        sendCommand(btn.dataset.action);
    });
});

renderSelection();
refreshStatus();
setInterval(refreshStatus, 5000);

// --------------------- Converter Control ---------------------

const convOnBtn = document.getElementById("conv-on");
const convOffBtn = document.getElementById("conv-off");
const convAmps = document.getElementById("conv-amps");
const convHexPreview = document.getElementById("conv-hex-preview");
const convStepLog = document.getElementById("conv-step-log");
const convConn = document.getElementById("conv-conn");
let convBusy = false;

function convMode() {
    const checked = document.querySelector('input[name="conv-mode"]:checked');
    return checked ? checked.value : "CHG";
}

function setConvConn(state) {
    convConn.className = "conn-status " + state;
    convConn.textContent =
        state === "connected" ? "Converter Connected" :
        state === "disconnected" ? "Converter Disconnected" : "Checking Converter...";
}

function addConvStep(step, ok) {
    const line = document.createElement("div");
    line.className = "step-line" + (ok ? "" : " error");
    const t = new Date().toLocaleTimeString();
    let html = `<span class="time">[${t}]</span> ${step.step}`;
    if (step.sent) html += ` &nbsp;<span class="sent">sent ${step.sent}</span>`;
    if (step.response) html += `<br><span class="resp">→ ${step.response}</span>`;
    line.innerHTML = html;
    convStepLog.prepend(line);
    while (convStepLog.children.length > 30) {
        convStepLog.removeChild(convStepLog.lastChild);
    }
}

function clearConvLog() {
    convStepLog.innerHTML = "";
}

async function updateHexPreview() {
    const amps = parseFloat(convAmps.value) || 0;
    try {
        const res = await fetch(
            `/api/conv/setcurrent?mode=${convMode()}&amps=${amps}`
        );
        authCheck(res);
        const data = await res.json();
        convHexPreview.textContent = data.hex ? `frame: ${data.hex}` : "";
    } catch (err) {
        convHexPreview.textContent = "";
    }
}

async function refreshConvStatus() {
    try {
        const res = await fetch("/api/conv/status");
        authCheck(res);
        if (!res.ok) throw new Error("bad status");
        const data = await res.json();
        setConvConn(data.connected ? "connected" : "disconnected");
    } catch (err) {
        setConvConn("disconnected");
    }
}

async function convAction(endpoint) {
    if (convBusy) return;
    const amps = parseFloat(convAmps.value);
    const mode = convMode();

    if (endpoint === "on") {
        if (!(amps > 0 && amps <= 400)) {
            showBanner("Amps must be between 0 and 400", false, true);
            return;
        }
    }

    convBusy = true;
    convOnBtn.disabled = true;
    convOffBtn.disabled = true;
    clearConvLog();

    try {
        const res = await fetch(endpoint === "on" ? "/api/conv/on" : "/api/conv/off", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(endpoint === "on" ? { mode, amps } : {}),
        });
        authCheck(res);
        const data = await res.json();

        (data.steps || []).forEach((step) => addConvStep(step, !step.error));
        if (data.message) {
            showBanner(
                data.success
                    ? `${data.message}${endpoint === "on" ? ` (${mode}, ${amps}A)` : ""}`
                    : data.message,
                data.success,
                !data.success
            );
            prependHistory(data.message, data.success, new Date().toLocaleTimeString());
        }
    } catch (err) {
        const msg = `Converter request failed: ${err.message}`;
        showBanner(msg, false, true);
        prependHistory(msg, false, new Date().toLocaleTimeString());
    } finally {
        convBusy = false;
        convOnBtn.disabled = false;
        convOffBtn.disabled = false;
        refreshConvStatus();
    }
}

convOnBtn.addEventListener("click", () => convAction("on"));
convOffBtn.addEventListener("click", () => convAction("off"));
convAmps.addEventListener("input", updateHexPreview);
document.querySelectorAll('input[name="conv-mode"]').forEach((r) =>
    r.addEventListener("change", updateHexPreview)
);

updateHexPreview();
refreshConvStatus();
setInterval(refreshConvStatus, 10000);
