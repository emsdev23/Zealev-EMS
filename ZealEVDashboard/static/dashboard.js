const LIVE_INTERVAL = 10000;
const SLOW_INTERVAL = 60000;

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
}

function fmt(value, digits = 2) {
    if (value === null || value === undefined || value === "") return "-";
    const num = Number(value);
    if (Number.isNaN(num)) return String(value);
    return num.toFixed(digits);
}

function stateText(value) {
    if (value === null || value === undefined) return "-";
    if (value === "1" || value === 1) return "ON";
    if (value === "2" || value === 2) return "OFF";
    return String(value);
}

function setStatus(id, text, isError = false) {
    const node = document.getElementById(id);
    if (!node) return;
    node.textContent = text;
    node.classList.toggle("error", isError);
}

async function fetchJson(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    if (res.status === 401) {
        window.location.href = "/login";
        throw new Error("Unauthorized");
    }
    const body = await res.json().catch(() => ({}));
    if (!res.ok) {
        throw new Error(body.message || `HTTP ${res.status}`);
    }
    return body;
}

function renderBatteryLive(payload) {
    const connected = payload.connected;
    const status = document.getElementById("dash-status");
    if (status) {
        status.textContent = connected ? "Battery Connected" : "Battery Disconnected";
        status.className = `conn-status ${connected ? "connected" : "disconnected"}`;
    }
    setStatus("battery-live-status", connected ? "Live" : "No live data", !connected);

    const strings = payload.strings || {};
    document.querySelectorAll("#battery-cards .stat-card").forEach((card) => {
        const key = card.dataset.string;
        const data = strings[key] || {};
        card.classList.toggle("stale", !data.fresh);
        card.querySelector(".live-state").textContent = data.fresh ? (data.batterySts || "-") : "STALE";
        card.querySelector(".live-pre").textContent = stateText(data.preConSts);
        card.querySelector(".live-main").textContent = stateText(data.mainConsSts);
        card.querySelector(".live-volt").textContent = data.fresh ? `${fmt(data.batteryVolt)} V` : "-";
        card.querySelector(".live-current").textContent = data.fresh ? `${fmt(data.batteryCurent)} A` : "-";
    });
}

function renderHistory(payload) {
    const body = document.getElementById("history-body");
    body.replaceChildren();
    const rows = payload.rows || [];
    if (!rows.length) {
        const tr = el("tr");
        const td = el("td", "empty-cell", "No battery history available");
        td.colSpan = 10;
        tr.appendChild(td);
        body.appendChild(tr);
        setStatus("history-status", "No data");
        return;
    }
    rows.forEach((row) => {
        const tr = el("tr");
        tr.appendChild(el("td", null, row.recordTimestamp || "-"));
        tr.appendChild(el("td", null, row.strings ?? "-"));
        tr.appendChild(el("td", null, row.batteryStatus || "-"));
        tr.appendChild(el("td", null, `${fmt(row.batteryVoltage)} V`));
        tr.appendChild(el("td", null, `${fmt(row.batteryCurrent)} A`));
        tr.appendChild(el("td", null, fmt(row.packSOC, 1)));
        tr.appendChild(el("td", null, fmt(row.packUsableSOC, 1)));
        tr.appendChild(el("td", null, fmt(row.chargingEnergy)));
        tr.appendChild(el("td", null, fmt(row.dischargingEnergy)));
        tr.appendChild(el("td", null, fmt(row.availableEnergy)));
        body.appendChild(tr);
    });
    setStatus("history-status", `${rows.length} rows`);
}

function convertorCard(label, value, unit) {
    const card = el("div", "stat-card");
    card.appendChild(el("div", "stat-card-title", label));
    const row = el("div", "stat-row");
    row.appendChild(el("span", null, "Value"));
    row.appendChild(el("b", null, unit ? `${value} ${unit}` : value));
    card.appendChild(row);
    return card;
}

function renderConvertor(payload) {
    const container = document.getElementById("convertor-cards");
    container.replaceChildren();
    const data = payload.data || {};
    if (!Object.keys(data).length) {
        container.appendChild(el("div", "status-line", "No convertor data available"));
        setStatus("convertor-status", "No data");
        return;
    }

    const cards = [
        ["System Mode", data.systemMode || "-", ""],
        ["Main Contactor", data.mainContactorStatus || "-", ""],
        ["Total Battery Current", fmt(data.totalBatteryCurrent), "A"],
        ["Avg Battery Voltage", fmt(data.avgBatteryVoltage), "V"],
        ["DC Voltage", fmt(data["afeconvertordcvoltage/1000"]), "V"],
        ["DC Current", fmt(data["afeconvertordccurrent/1000"]), "A"],
        ["Max DC Power", fmt(data.maxdcpower), "kW"],
        ["Active Power", fmt(data["afeconvertoractivepower/1000"]), "kW"],
        ["Reactive Power", fmt(data["afeconvertorreactivepower/1000"]), "kVAr"],
        ["Apparent Power", fmt(data["afeconvertorapparentpower/1000"]), "kVA"],
        ["VAB Voltage", fmt(data["afeconvertorvabvoltage/1000"]), "V"],
        ["VBC Voltage", fmt(data["afeconvertorvbcvoltage/1000"]), "V"],
        ["VCA Voltage", fmt(data["afeconvertorvcavoltage/1000"]), "V"],
        ["Phase A Current", fmt(data["afeconvertoriacurrent/1000"]), "A"],
        ["Phase B Current", fmt(data["afeconvertoribcurrent/1000"]), "A"],
        ["Phase C Current", fmt(data["afeconvertoriccurrent/1000"]), "A"],
    ];
    cards.forEach(([label, value, unit]) => container.appendChild(convertorCard(label, value, unit)));
    setStatus("convertor-status", "Live");
}

function sumValues(values) {
    const nums = values.filter((v) => v !== null && v !== undefined).map(Number).filter((n) => !Number.isNaN(n));
    if (!nums.length) return null;
    return nums.reduce((a, b) => a + b, 0);
}

function renderHourly(payload) {
    const body = document.getElementById("hourly-body");
    body.replaceChildren();
    const rows = payload.rows || [];
    if (!rows.length) {
        const tr = el("tr");
        const td = el("td", "empty-cell", "No hourly battery data available");
        td.colSpan = 6;
        tr.appendChild(td);
        body.appendChild(tr);
        setStatus("hourly-status", "No data");
        return;
    }
    rows.forEach((row) => {
        const avail = sumValues([row.availEn1, row.availEn2, row.availEn3, row.availEn4, row.availEn5]);
        const tr = el("tr");
        tr.appendChild(el("td", null, row.polledTime || "-"));
        tr.appendChild(el("td", null, fmt(row.totalChg)));
        tr.appendChild(el("td", null, fmt(row.totalDchg)));
        tr.appendChild(el("td", null, fmt(row.totalPack, 1)));
        tr.appendChild(el("td", null, fmt(avail)));
        tr.appendChild(el("td", null, fmt(row.idle, 1)));
        body.appendChild(tr);
    });
    setStatus("hourly-status", `${rows.length} hours`);
}

async function refreshLive() {
    try {
        renderBatteryLive(await fetchJson("/api/dashboard/battery/live"));
    } catch (err) {
        setStatus("battery-live-status", `Error: ${err.message}`, true);
        const status = document.getElementById("dash-status");
        if (status) {
            status.textContent = "Battery Unavailable";
            status.className = "conn-status disconnected";
        }
    }
}

async function refreshConvertor() {
    try {
        renderConvertor(await fetchJson("/api/dashboard/convertor"));
    } catch (err) {
        setStatus("convertor-status", `Error: ${err.message}`, true);
    }
}

async function refreshHistory() {
    try {
        renderHistory(await fetchJson("/api/dashboard/battery/history?limit=50"));
    } catch (err) {
        setStatus("history-status", `Error: ${err.message}`, true);
    }
}

async function refreshHourly() {
    try {
        renderHourly(await fetchJson("/api/dashboard/hourly"));
    } catch (err) {
        setStatus("hourly-status", `Error: ${err.message}`, true);
    }
}

refreshLive();
refreshConvertor();
refreshHistory();
refreshHourly();

setInterval(refreshLive, LIVE_INTERVAL);
setInterval(refreshConvertor, LIVE_INTERVAL);
setInterval(refreshHistory, SLOW_INTERVAL);
setInterval(refreshHourly, SLOW_INTERVAL);
