"""Rasterize only an explicitly selected, published Dara chart, never model HTML or SQL."""
import asyncio
from hashlib import sha256
from html import unescape
import json
from pathlib import Path
import re
import sys


def _hash(data):
    return sha256(data).hexdigest()


def _render(html):
    from agent.data_agent import viz
    from playwright.sync_api import sync_playwright

    # The application emits JSON after this marker. Only trusted vendored JS runs.
    body = html.decode("utf8").partition("\n<body>")[2]
    options, _ = json.JSONDecoder().raw_decode(body.partition("\n    ch.setOption(")[2])
    if not isinstance(options, dict) or not options.get("series"):
        raise ValueError("missing chart series")
    labels = re.findall(r'<h1>(.*?)</h1>|<p class="muted">(.*?)</p>', body, flags=re.S)
    with sync_playwright() as pw:
        channel = "msedge" if sys.platform == "win32" and not Path(pw.chromium.executable_path).exists() else None
        browser = pw.chromium.launch(channel=channel)
        try:
            page = browser.new_page(offline=True, viewport={"width": 1200, "height": 800})
            page.set_content('<style>body{margin:0;font:16px sans-serif}main{padding:24px}'
                             'h1{font-size:24px;margin:0 0 16px}#plot{height:600px}</style>'
                             '<main><h1></h1><div id="subtitle"></div><div id="plot"></div></main>')
            page.add_script_tag(path=viz._ECHARTS_PATH)
            drawn = page.evaluate("""([title, subtitle, option]) => {
                document.querySelector('h1').textContent = title;
                document.querySelector('#subtitle').textContent = subtitle;
                const chart = echarts.init(document.querySelector('#plot'));
                chart.setOption({...option, animation:false});
                chart.getZr().flush();
                return chart.getZr().storage.getDisplayList().length;
            }""", [unescape(labels[0][0]), unescape(labels[1][1]) if len(labels) > 1 else "", options])
            if not drawn:
                raise ValueError("chart did not render")
            return page.locator("main").screenshot(type="png"), browser.version
        finally:
            browser.close()


async def export_selected(runner, delivery):
    selected = runner.model.calls[-1].get("candidate_chart_sha256")
    path = f"/conversations/{delivery['conversation_id']}/messages/{delivery['receipt']['id']}/artifacts"
    items = (await runner.api.get(path)).raise_for_status().json()["items"]
    charts = [item for item in items if item["kind"] == "chart" and item.get("verified_html_hash")
              and _hash(item["id"].encode()) == selected]
    if len(charts) != 1:
        raise ValueError("missing selected and verified chart")
    chart = charts[0]
    html = (await runner.api.get(f"{path}/{chart['id']}/view")).raise_for_status().content
    if "sha256:" + _hash(html) != chart["verified_html_hash"]:
        raise ValueError("published chart digest mismatch")
    png, version = await asyncio.to_thread(_render, html)
    for name, data in (("chart.html", html), ("chart.png", png)):
        with (runner.out / name).open("xb") as stream:
            stream.write(data)
    return dict(ref=chart["id"], html_sha256=_hash(html), png_sha256=_hash(png), chromium=version)


def check_export(run, folder, refs):
    record = run.get("chart_export")
    if not refs and record is None:
        return
    if refs != {"chart.png"} or not record:
        raise ValueError("unbound chart export")
    ref = record["ref"]
    task = run["tasks"][-1]
    verified = any(ref in check["evidence_refs"] for verdict in task["verification"]
                   if verdict["status"] == "passed" and verdict["result_ref"] == task["result_ref"]
                   for check in verdict["checks"] if check["id"] == "chart_provenance" and check["status"] == "passed")
    if not verified or _hash(ref.encode()) != run["model_inputs"][-1].get("candidate_chart_sha256"):
        raise ValueError("chart selection mismatch")
    for ext in ("html", "png"):
        path = folder / ("chart." + ext)
        if path.is_symlink() or not path.is_file() or _hash(path.read_bytes()) != record[ext + "_sha256"]:
            raise ValueError("chart file digest mismatch")
