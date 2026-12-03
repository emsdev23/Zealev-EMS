const logsBody = document.getElementById("logs-body");
const logsStatus = document.getElementById("logs-status");
const logsDir = document.getElementById("logs-dir");
const logsRefreshBtn = document.getElementById("logs-refresh");

function formatSize(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    if (bytes < 1024 * 1024 * 1024) return (bytes / 1024 / 1024).toFixed(1) + " MB";
    return (bytes / 1024 / 1024 / 1024).toFixed(2) + " GB";
}

async function fetchLogs() {
    if (!logsBody) return;
    logsStatus.textContent = "Loading...";
    logsStatus.className = "logs-status";
    try {
        const res = await fetch("/api/logs");
        if (res.status === 401) {
            window.location.href = "/login";
            return;
        }
        if (!res.ok) throw new Error("bad response");
        const data = await res.json();
        if (!data.success) throw new Error(data.message || "failed to list logs");
        if (logsDir) logsDir.textContent = data.log_dir ? "Source: " + data.log_dir : "";
        const files = data.files || [];
        logsBody.innerHTML = "";
        if (files.length === 0) {
            logsStatus.textContent = "No .log files found.";
            return;
        }
        logsStatus.textContent = `${files.length} .log file(s) found.`;
        files.forEach((f) => {
            const tr = document.createElement("tr");
            const nameTd = document.createElement("td");
            nameTd.className = "log-name";
            nameTd.textContent = f.name;
            const sizeTd = document.createElement("td");
            sizeTd.textContent = formatSize(f.size);
            const mtimeTd = document.createElement("td");
            mtimeTd.textContent = f.mtime_str || "";
            const dlTd = document.createElement("td");
            const a = document.createElement("a");
            a.className = "btn btn-download";
            a.textContent = "Download";
            a.href = "/api/logs/download?file=" + encodeURIComponent(f.name);
            a.setAttribute("download", f.name);
            dlTd.appendChild(a);
            tr.appendChild(nameTd);
            tr.appendChild(sizeTd);
            tr.appendChild(mtimeTd);
            tr.appendChild(dlTd);
            logsBody.appendChild(tr);
        });
    } catch (err) {
        logsStatus.textContent = "Failed to load logs: " + err.message;
        logsStatus.className = "logs-status error";
    }
}

if (logsRefreshBtn) {
    logsRefreshBtn.addEventListener("click", fetchLogs);
}

fetchLogs();
setInterval(fetchLogs, 10000);