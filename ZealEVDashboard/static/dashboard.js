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

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}) {
    const node = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
}

function niceCeil(value) {
    if (!Number.isFinite(value) || value <= 0) return 1;
    const pow = Math.pow(10, Math.floor(Math.log10(value)));
    const n = value / pow;
    let mult = 10;
    if (n <= 1) mult = 1;
    else if (n <= 2) mult = 2;
    else if (n <= 5) mult = 5;
    return mult * pow;
}

function todayIso() {
    const now = new Date();
    const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 10);
}

function buildLinePath(values, xFor, yFor) {
    let d = "";
    let drawing = false;
    values.forEach((value, index) => {
        if (value === null || value === undefined || Number.isNaN(value)) {
            drawing = false;
            return;
        }
        d += `${drawing ? "L" : "M"}${xFor(index).toFixed(1)},${yFor(value).toFixed(1)} `;
        drawing = true;
    });
    return d.trim();
}

function renderHourlyChart(payload) {
    const container = document.getElementById("hourly-chart");
    container.replaceChildren();
    const rows = payload.rows || [];
    const day = payload.date || "";

    if (!rows.length) {
        container.appendChild(el("div", "status-line", `No hourly battery data for ${day || "selected date"}`));
        setStatus("hourly-status", "No data");
        return;
    }

    const width = 760;
    const height = 320;
    const margin = { top: 24, right: 60, bottom: 42, left: 60 };
    const plotW = width - margin.left - margin.right;
    const plotH = height - margin.top - margin.bottom;

    const labels = rows.map((row) => row.polledTime || "");
    const chg = rows.map((row) => Number(row.totalChg || 0));
    const dchg = rows.map((row) => Math.abs(Number(row.totalDchg || 0)));
    const soc = rows.map((row) => {
        if (row.totalPack === null || row.totalPack === undefined) return null;
        const num = Number(row.totalPack);
        return Number.isNaN(num) ? null : num;
    });

    const energyMax = niceCeil(Math.max(...chg, ...dchg, 0.1));
    const xFor = (index) => margin.left + (rows.length === 1 ? plotW / 2 : (index / (rows.length - 1)) * plotW);
    const yEnergy = (value) => margin.top + plotH - (value / energyMax) * plotH;
    const ySoc = (value) => margin.top + plotH - (value / 100) * plotH;

    const svg = svgEl("svg", {
        viewBox: `0 0 ${width} ${height}`,
        role: "img",
        "aria-label": `Hourly battery chart for ${day}`,
        preserveAspectRatio: "xMidYMid meet",
    });
    svg.classList.add("hourly-svg");

    const energyTicks = 5;
    for (let i = 0; i <= energyTicks; i++) {
        const value = (energyMax / energyTicks) * i;
        const y = yEnergy(value);
        svg.appendChild(svgEl("line", {
            x1: margin.left, y1: y, x2: width - margin.right, y2: y, class: "chart-grid",
        }));
        const label = svgEl("text", {
            x: margin.left - 8, y: y + 4, class: "chart-axis-label", "text-anchor": "end",
        });
        label.textContent = value.toFixed(value < 10 ? 1 : 0);
        svg.appendChild(label);
    }

    for (let i = 0; i <= 4; i++) {
        const value = 100 - i * 25;
        const y = ySoc(value);
        const label = svgEl("text", {
            x: width - margin.right + 8, y: y + 4, class: "chart-axis-label", "text-anchor": "start",
        });
        label.textContent = `${value}%`;
        svg.appendChild(label);
    }

    const step = Math.max(1, Math.ceil(rows.length / 12));
    labels.forEach((labelText, index) => {
        if (index % step !== 0 && index !== rows.length - 1) return;
        const label = svgEl("text", {
            x: xFor(index), y: height - margin.bottom + 20,
            class: "chart-axis-label", "text-anchor": "middle",
        });
        label.textContent = labelText;
        svg.appendChild(label);
    });

    svg.appendChild(svgEl("line", {
        x1: margin.left, y1: margin.top, x2: margin.left, y2: margin.top + plotH, class: "chart-axis",
    }));
    svg.appendChild(svgEl("line", {
        x1: margin.left, y1: margin.top + plotH, x2: width - margin.right, y2: margin.top + plotH, class: "chart-axis",
    }));

    const series = [
        { values: chg, yFor: yEnergy, cls: "series-chg", label: "Charge" },
        { values: dchg, yFor: yEnergy, cls: "series-dchg", label: "Discharge" },
        { values: soc, yFor: ySoc, cls: "series-soc", label: "Pack SOC" },
    ];

    series.forEach((item) => {
        const path = svgEl("path", {
            d: buildLinePath(item.values, xFor, item.yFor),
            class: `chart-line ${item.cls}`,
            fill: "none",
        });
        svg.appendChild(path);

        item.values.forEach((value, index) => {
            if (value === null || value === undefined || Number.isNaN(value)) return;
            const dot = svgEl("circle", {
                cx: xFor(index), cy: item.yFor(value), r: 3, class: `chart-dot ${item.cls}`,
            });
            const title = svgEl("title");
            title.textContent = `${labels[index]} - ${item.label}: ${value.toFixed(2)}`;
            dot.appendChild(title);
            svg.appendChild(dot);
        });
    });

    const leftTitle = svgEl("text", {
        x: 16, y: height / 2, class: "chart-axis-title",
        transform: `rotate(-90 16 ${height / 2})`, "text-anchor": "middle",
    });
    leftTitle.textContent = "Energy (kWh)";
    svg.appendChild(leftTitle);

    const rightTitle = svgEl("text", {
        x: width - 12, y: height / 2, class: "chart-axis-title",
        transform: `rotate(90 ${width - 12} ${height / 2})`, "text-anchor": "middle",
    });
    rightTitle.textContent = "Pack SOC (%)";
    svg.appendChild(rightTitle);

    container.appendChild(svg);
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
    const input = document.getElementById("hourly-date");
    if (input && !input.value) {
        input.value = todayIso();
    }
    const day = input ? input.value : todayIso();
    try {
        const payload = await fetchJson(`/api/dashboard/hourly?date=${encodeURIComponent(day)}`);
        renderHourlyChart(payload);
    } catch (err) {
        const container = document.getElementById("hourly-chart");
        if (container) {
            container.replaceChildren(el("div", "status-line", `Error: ${err.message}`));
        }
        setStatus("hourly-status", `Error: ${err.message}`, true);
    }
}

const hourlyDate = document.getElementById("hourly-date");
if (hourlyDate) {
    hourlyDate.value = todayIso();
    hourlyDate.addEventListener("change", refreshHourly);
}

refreshLive();
refreshConvertor();
refreshHistory();
refreshHourly();

setInterval(refreshLive, LIVE_INTERVAL);
setInterval(refreshConvertor, LIVE_INTERVAL);
setInterval(refreshHistory, SLOW_INTERVAL);
setInterval(refreshHourly, SLOW_INTERVAL);
