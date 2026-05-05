"""Minimal web dashboard for agnt stats."""

import json
import os
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HTML = """<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>agnt dashboard</title>
    <script src="https://cdn.jsdelivr.net/npm/chart.js@4"></script>
    <style>
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body { font-family: -apple-system, system-ui, sans-serif; background: #0d1117; color: #c9d1d9; padding: 24px; }
        h1 { font-size: 20px; margin-bottom: 24px; color: #58a6ff; }
        .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }
        .card { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 16px; }
        .card h2 { font-size: 14px; color: #8b949e; margin-bottom: 12px; text-transform: uppercase; letter-spacing: 0.5px; }
        .kpi { display: flex; gap: 24px; flex-wrap: wrap; margin-bottom: 24px; }
        .kpi-box { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 16px; min-width: 140px; }
        .kpi-box .value { font-size: 28px; font-weight: 700; color: #58a6ff; }
        .kpi-box .label { font-size: 12px; color: #8b949e; margin-top: 4px; }
        .kpi-box .delta { font-size: 13px; margin-top: 2px; }
        .delta-up { color: #3fb950; }
        .delta-down { color: #f85149; }
        canvas { max-height: 200px; }
        .tools { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
        .tool-tag { background: #1f2937; padding: 4px 10px; border-radius: 4px; font-size: 12px; }
        .tool-bar { height: 20px; background: #238636; border-radius: 3px; display: inline-block; }
    </style>
</head>
<body>
    <h1>agnt workload dashboard</h1>
    <div class="kpi" id="kpi"></div>
    <div class="grid">
        <div class="card"><h2>Tokens per session</h2><canvas id="chart_tokens"></canvas></div>
        <div class="card"><h2>Turns per session</h2><canvas id="chart_turns"></canvas></div>
        <div class="card"><h2>Tool calls per session</h2><canvas id="chart_tools"></canvas></div>
        <div class="card"><h2>Duration (seconds)</h2><canvas id="chart_dur"></canvas></div>
        <div class="card"><h2>Cost per session ($)</h2><canvas id="chart_cost"></canvas></div>
        <div class="card"><h2>Tool distribution</h2><div id="toolbars"></div></div>
    </div>

<script>
async function load() {
    const r = await fetch('/api/stats');
    const data = await r.json();

    // KPI
    document.getElementById('kpi').innerHTML = `
        <div class="kpi-box"><div class="value">${data.sessions}</div><div class="label">sessions</div></div>
        <div class="kpi-box"><div class="value">${(data.tokens_total/1000).toFixed(0)}k</div><div class="label">total tokens</div></div>
        <div class="kpi-box"><div class="value">$${data.cost_total_usd.toFixed(2)}</div><div class="label">total cost</div></div>
        <div class="kpi-box"><div class="value">${data.tool_error_pct.toFixed(1)}%</div><div class="label">error rate</div></div>
        <div class="kpi-box"><div class="value">${data.turns_median.toFixed(0)}</div><div class="label">median turns</div></div>
    `;

    // Trends
    const tr = await fetch('/api/trends');
    const trends = await tr.json();

    const labels = trends.dates || [];
    const colors = ['#58a6ff', '#3fb950', '#d29922', '#f85149', '#a371f7', '#79c0ff'];

    line('chart_tokens', labels, trends.tokens || [], 'tokens', colors[0]);
    line('chart_turns', labels, trends.turns || [], 'turns', colors[1]);
    line('chart_tools', labels, trends.tool_calls || [], 'tool calls', colors[2]);
    line('chart_dur', labels, trends.duration_ms || [], 'ms', colors[3]);
    line('chart_cost', labels, trends.cost || [], '$', colors[4]);

    // Tool bars
    const th = await fetch('/api/tools');
    const tools = await th.json();
    let tbars = '';
    for (const [name, count] of Object.entries(tools).sort((a,b) => b[1]-a[1]).slice(0,12)) {
        const max = Object.values(tools)[0] || 1;
        const pct = count/max*100;
        tbars += `<div style="margin:4px 0"><span style="width:100px;display:inline-block;font-size:12px">${name}</span>
            <span class="tool-bar" style="width:${pct}%"></span>
            <span style="font-size:12px;margin-left:8px">${count}</span></div>`;
    }
    document.getElementById('toolbars').innerHTML = tbars;
}

function line(id, labels, values, label, color) {
    new Chart(document.getElementById(id), {
        type: 'line',
        data: { labels, datasets: [{ label, data: values, borderColor: color, backgroundColor: color+'20', fill: true, tension: 0.3, pointRadius: 2 }] },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: { legend: { display: false } },
            scales: {
                x: { ticks: { color: '#8b949e', font: { size: 10 }, maxTicksLimit: 10 } },
                y: { ticks: { color: '#8b949e', font: { size: 10 } }, grid: { color: '#21262d' } }
            }
        }
    });
}

load();
</script>
</body>
</html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    cwd_filter: str | None = None

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._serve_html()
        elif self.path == "/api/stats":
            self._serve_json(self._get_stats())
        elif self.path == "/api/trends":
            self._serve_json(self._get_trends())
        elif self.path == "/api/tools":
            self._serve_json(self._get_tools())
        else:
            self.send_error(404)

    def _serve_html(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML.encode())

    def _serve_json(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

    def _get_stats(self):
        from agnt.stats import stats
        result = stats(cwd=self.cwd_filter, last=50)
        # Remove internal data
        result.pop("_metrics_list", None)
        return result

    def _get_trends(self):
        from agnt.stats import stats_trends
        return stats_trends(cwd=self.cwd_filter, last=50)

    def _get_tools(self):
        from agnt.stats import stats
        result = stats(cwd=self.cwd_filter, last=50)
        return result.get("tool_histogram", {})

    def log_message(self, format, *args):
        pass  # Quiet


def start_server(port: int = 8442, cwd: str | None = None):
    DashboardHandler.cwd_filter = cwd
    server = HTTPServer(("127.0.0.1", port), DashboardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()
