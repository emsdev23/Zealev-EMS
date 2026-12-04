const LIVE_INTERVAL = 10000;
const SLOW_INTERVAL = 60000;
const STALE_AFTER_SECONDS = 15 * 60;
let liveInFlight = false;
let convertorInFlight = false;
let historyInFlight = false;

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

function formatTimestamp(value) {
    if (!value) return "-";
    return String(value).replace("T", " ").slice(0, 19);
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
    const strings = payload.strings || {};
    const values = Object.values(strings);
    const freshCount = values.filter((item) => item.fresh).length;
    const connected = payload.connected ?? freshCount > 0;
    const partial = freshCount > 0 && freshCount < values.length;

    const status = document.getElementById("dash-status");
    if (status) {
        status.textContent = connected ? (partial ? "Battery Partial" : "Battery Connected") : "Battery Stale";
        status.className = `conn-status ${connected ? "connected" : "disconnected"}`;
    }
    setStatus(
        "battery-live-status",
        connected ? (partial ? `Live (${freshCount}/${values.length} fresh)` : "Live") : "STALE",
        !connected
    );

    document.querySelectorAll("#battery-cards .stat-card").forEach((card) => {
        const key = card.dataset.string;
        const data = strings[key] || {};
        const fresh = data.fresh === true;
        card.classList.toggle("stale", !fresh);
        card.querySelector(".live-state").textContent = fresh ? (data.batterySts || "-") : "STALE";
        card.querySelector(".live-pre").textContent = fresh ? stateText(data.preConSts) : "-";
        card.querySelector(".live-main").textContent = fresh ? stateText(data.mainConsSts) : "-";
        card.querySelector(".live-volt").textContent = fresh ? `${fmt(data.batteryVolt)} V` : "-";
        card.querySelector(".live-current").textContent = fresh ? `${fmt(data.batteryCurent)} A` : "-";
        const updated = card.querySelector(".live-updated");
        if (updated) {
            updated.textContent = data.recordTimestamp ? formatTimestamp(data.recordTimestamp) : "-";
        }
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
    const isStale = data.stale === true || Number(data.ageSeconds) > STALE_AFTER_SECONDS;
    const lastUpdate = data.lastUpdated ? formatTimestamp(data.lastUpdated) : "unknown";

    const warning = document.getElementById("convertor-warning");
    if (warning) {
        warning.hidden = !isStale;
        warning.textContent = isStale
            ? `No converter data in the last 15 minutes; showing last update ${lastUpdate}`
            : "";
    }

    if (!Object.keys(data).length) {
        container.appendChild(el("div", "status-line", "No convertor data available"));
        setStatus("convertor-status", "No data", true);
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
        ["Last Update", lastUpdate, ""],
    ];
    cards.forEach(([label, value, unit]) => {
        const card = convertorCard(label, value, unit);
        card.classList.toggle("stale", isStale);
        container.appendChild(card);
    });
    setStatus("convertor-status", isStale ? `STALE · last update ${lastUpdate}` : "Live", isStale);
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

    // Add CSS for series highlighting
    const style = document.createElement("style");
    style.textContent = `
        .series-highlighted {
            stroke-width: 3.5 !important;
            filter: drop-shadow(0 0 3px rgba(255, 255, 255, 0.5));
        }
        .hover-dot-highlighted {
            filter: drop-shadow(0 0 4px rgba(255, 255, 255, 0.8));
        }
    `;
    document.head.appendChild(style);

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

    const crosshair = svgEl("line", {
        x1: margin.left, y1: margin.top, x2: margin.left, y2: margin.top + plotH,
        class: "hover-line",
    });
    crosshair.setAttribute("visibility", "hidden");
    svg.appendChild(crosshair);

    const hoverDots = series.map((item) => {
        const dot = svgEl("circle", { r: 4.5, class: `hover-dot ${item.cls}` });
        dot.setAttribute("visibility", "hidden");
        svg.appendChild(dot);
        return dot;
    });

    const overlay = svgEl("rect", {
        x: margin.left, y: margin.top, width: plotW, height: plotH, class: "chart-overlay",
    });
    svg.appendChild(overlay);

    const tooltip = el("div", "chart-tooltip");
    tooltip.hidden = true;

    const hideHover = () => {
        crosshair.setAttribute("visibility", "hidden");
        hoverDots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
        tooltip.hidden = true;
    };

    const showHover = (event) => {
        const point = svg.createSVGPoint();
        point.x = event.clientX;
        point.y = event.clientY;
        const local = point.matrixTransform(svg.getScreenCTM().inverse());
        if (local.x < margin.left || local.x > width - margin.right) {
            hideHover();
            return;
        }

        const ratio = (local.x - margin.left) / plotW;
        const index = rows.length === 1
            ? 0
            : Math.min(rows.length - 1, Math.max(0, Math.round(ratio * (rows.length - 1))));
        const x = xFor(index);

        // Find which series is closest to the hover point
        let closestSeries = -1;
        let minDistance = Infinity;
        const hoverY = local.y;

        series.forEach((item, seriesIndex) => {
            const value = item.values[index];
            if (value === null || value === undefined || Number.isNaN(value)) return;

            const seriesY = item.yFor(value);
            const distance = Math.abs(hoverY - seriesY);
            if (distance < minDistance) {
                minDistance = distance;
                closestSeries = seriesIndex;
            }
        });

        // Show crosshair and highlight closest series
        crosshair.setAttribute("x1", x);
        crosshair.setAttribute("x2", x);
        crosshair.setAttribute("visibility", "visible");

        // Reset all series styles
        series.forEach((item, seriesIndex) => {
            const path = svg.querySelector(`.chart-line.${item.cls}`);
            if (path) {
                path.classList.remove("series-highlighted");
            }
        });

        // Highlight closest series
        if (closestSeries >= 0) {
            const highlightedPath = svg.querySelector(`.chart-line.${series[closestSeries].cls}`);
            if (highlightedPath) {
                highlightedPath.classList.add("series-highlighted");
            }
        }

        // Show hover dots for closest series only
        hoverDots.forEach((dot, seriesIndex) => {
            const value = series[seriesIndex].values[index];
            if (value === null || value === undefined || Number.isNaN(value)) {
                dot.setAttribute("visibility", "hidden");
                return;
            }

            if (seriesIndex === closestSeries) {
                dot.setAttribute("cx", x);
                dot.setAttribute("cy", series[seriesIndex].yFor(value));
                dot.setAttribute("visibility", "visible");
                dot.classList.add("hover-dot-highlighted");
            } else {
                dot.setAttribute("visibility", "hidden");
                dot.classList.remove("hover-dot-highlighted");
            }
        });

        // Build tooltip with only non-null values for closest series
        tooltip.replaceChildren();
        
        // Add title with exact time
        const timeTitle = el("div", "chart-tooltip-title");
        timeTitle.textContent = labels[index] || "";
        tooltip.appendChild(timeTitle);

        // Add series indicator
        if (closestSeries >= 0) {
            const seriesIndicator = el("div", "chart-tooltip-series");
            const seriesName = series[closestSeries].label;
            const seriesColor = series[closestSeries].cls.replace("series-", "");
            seriesIndicator.innerHTML = `<span class="series-indicator ${seriesColor}"></span> ${seriesName}`;
            tooltip.appendChild(seriesIndicator);
        }

        // Add data rows for closest series (if any)
        let hasData = false;
        if (closestSeries >= 0) {
            const item = series[closestSeries];
            const value = item.values[index];
            if (value !== null && value !== undefined && !Number.isNaN(value)) {
                const unit = item.label === "Pack SOC" ? "%" : "kWh";
                const row = el("div", "chart-tooltip-row");
                row.appendChild(el("span", null, "Value"));
                row.appendChild(el("b", null, `${fmt(value, item.label === "Pack SOC" ? 1 : 2)} ${unit}`));
                tooltip.appendChild(row);
                
                // Add raw value
                const rawRow = el("div", "chart-tooltip-row chart-tooltip-raw");
                rawRow.appendChild(el("span", null, "Raw"));
                rawRow.appendChild(el("b", null, `${value}`));
                tooltip.appendChild(row);
                
                hasData = true;
            }
        }

        // Show "No data" if no series has data at this point
        if (!hasData) {
            const noDataRow = el("div", "chart-tooltip-no-data");
            noDataRow.textContent = "No data available for this time";
            tooltip.appendChild(noDataRow);
        }

        tooltip.hidden = false;
        const rect = container.getBoundingClientRect();
        let left = event.clientX - rect.left + 14;
        let top = event.clientY - rect.top + 14;
        const tooltipWidth = tooltip.offsetWidth;
        const tooltipHeight = tooltip.offsetHeight;
        if (left + tooltipWidth > rect.width - 8) left = event.clientX - rect.left - tooltipWidth - 14;
        if (top + tooltipHeight > rect.height - 8) top = event.clientY - rect.top - tooltipHeight - 14;
        tooltip.style.left = `${Math.max(8, left)}px`;
        tooltip.style.top = `${Math.max(8, top)}px`;
    };

    overlay.addEventListener("pointermove", showHover);
    overlay.addEventListener("pointerleave", hideHover);
    overlay.addEventListener("pointercancel", hideHover);

    container.appendChild(svg);
    container.appendChild(tooltip);
    setStatus("hourly-status", `${rows.length} hours`);
}

async function refreshLive() {
    if (liveInFlight) return;
    liveInFlight = true;
    try {
        renderBatteryLive(await fetchJson("/api/dashboard/battery/live"));
    } catch (err) {
        setStatus("battery-live-status", `Error: ${err.message}`, true);
        const status = document.getElementById("dash-status");
        if (status) {
            status.textContent = "Battery Unavailable";
            status.className = "conn-status disconnected";
        }
    } finally {
        liveInFlight = false;
    }
}

async function refreshConvertor() {
    if (convertorInFlight) return;
    convertorInFlight = true;
    try {
        renderConvertor(await fetchJson("/api/dashboard/convertor"));
    } catch (err) {
        setStatus("convertor-status", `Error: ${err.message}`, true);
    } finally {
        convertorInFlight = false;
    }
}

async function refreshHistory() {
    if (historyInFlight) return;
    historyInFlight = true;
    try {
        renderHistory(await fetchJson("/api/dashboard/battery/history?limit=50"));
    } catch (err) {
        setStatus("history-status", `Error: ${err.message}`, true);
    } finally {
        historyInFlight = false;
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
