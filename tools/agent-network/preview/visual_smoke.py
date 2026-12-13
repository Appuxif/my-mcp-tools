"""Exercise actual extension UI with synthetic Chrome APIs in isolated Chrome.

The temporary profile has no user sessions or credentials. Generated
screenshots are for manual visual evaluation, never loaded into live ChatGPT.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from urllib.request import urlopen

from websockets.sync.client import connect
from generate_preview import generate, GENERATED, ROOT


class CDP:
    def __init__(self, socket):
        self.socket = socket
        self.seq = 0
        self.exceptions = []

    def call(self, method, **params):
        self.seq += 1
        current = self.seq
        self.socket.send(json.dumps({"id":current,"method":method,"params":params}))
        while True:
            result = json.loads(self.socket.recv(timeout=10))
            if result.get("method") == "Runtime.exceptionThrown":
                self.exceptions.append(result["params"]["exceptionDetails"].get("text","Runtime error"))
            if result.get("id") == current:
                if "error" in result:
                    raise RuntimeError(f"{method}: {result['error']}")
                return result.get("result",{})

    def evaluate(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in result:
            raise AssertionError(result["exceptionDetails"])
        return result.get("result",{}).get("value")

    def until(self, expression, seconds=8):
        deadline = time.monotonic()+seconds
        while time.monotonic()<deadline:
            if self.evaluate(expression):
                return
            time.sleep(.075)
        raise AssertionError("UI assertion timed out: "+expression)

    def viewport(self, width, height):
        self.call("Emulation.setDeviceMetricsOverride",width=width,height=height,
                  deviceScaleFactor=1,mobile=False)

    def navigate(self, filename, condition):
        self.call("Page.navigate",url=(GENERATED/filename).as_uri())
        self.until(condition)

    def screenshot(self, name):
        path=ROOT/"screenshots"/name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(base64.b64decode(self.call("Page.captureScreenshot",format="png")["data"]))
        assert path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def smoke(cdp):
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("Emulation.setEmulatedMedia",features=[{"name":"prefers-color-scheme","value":"dark"}])
    cdp.viewport(390,600)
    cdp.navigate("popup.html","document.getElementById('overview-pending')?.textContent==='2'")
    assert cdp.evaluate("document.getElementById('agent-settings').open===false")
    assert cdp.evaluate("document.documentElement.scrollWidth<=document.documentElement.clientWidth+1")
    assert cdp.evaluate("document.getElementById('stop').getBoundingClientRect().bottom<innerHeight")
    cdp.screenshot("01-popup-dark.png")
    cdp.evaluate("document.getElementById('popup-palette-open').click()")
    cdp.until("document.getElementById('popup-palette').open")
    cdp.evaluate("document.getElementById('popup-palette-search').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}))")
    assert cdp.evaluate("document.activeElement.parentElement.id==='popup-palette-list'")
    cdp.screenshot("02-popup-commands.png")
    cdp.evaluate("document.getElementById('popup-palette-close').click()")

    cdp.viewport(1440,900)
    cdp.navigate("c/hud.html","globalThis.previewHudRoot?.getElementById('pending')?.textContent==='2'")
    root="previewHudRoot"
    assert cdp.evaluate(f"{root}.getElementById('jobs-tab-count').textContent==='2'")
    assert cdp.evaluate(f"!{root}.getElementById('current-job-section').hidden")
    assert cdp.evaluate(f"{root}.getElementById('current-job').textContent.includes('1/4 шагов')")
    cdp.screenshot("03-hud-overview.png")
    # Reload the actual document, not a simulated show event.
    cdp.evaluate(f"{root}.getElementById('collapse').click()")
    cdp.until("JSON.parse(sessionStorage.getItem('agent-network-preview-hud')).prefs['demo-dev'].mode==='collapsed'")
    cdp.evaluate("globalThis.beforeReload=true")
    cdp.call("Page.reload")
    cdp.until("!globalThis.beforeReload && document.readyState==='complete' && document.getElementById('agent-network-hud')?.dataset.mode==='collapsed' && !document.getElementById('agent-network-hud').hidden")
    cdp.evaluate(f"{root}.getElementById('hide').click()")
    cdp.until("JSON.parse(sessionStorage.getItem('agent-network-preview-hud')).visible===false")
    assert cdp.evaluate("getComputedStyle(document.getElementById('agent-network-hud')).display==='none'")
    cdp.evaluate("globalThis.beforeReload=true")
    cdp.call("Page.reload")
    cdp.until("!globalThis.beforeReload && document.readyState==='complete' && globalThis.previewHudHasChoice===true && !document.getElementById('agent-network-hud')")
    cdp.evaluate("document.getElementById('show-preview').click()")
    cdp.until(f"{root}?.getElementById('pending')?.textContent==='2'")
    assert cdp.evaluate("document.getElementById('agent-network-hud').dataset.mode==='full'")
    print("PASS HUD reload, hide, explicit reopen and current Job badge")
    cdp.evaluate(f"{root}.getElementById('tab-jobs').click()")
    cdp.until(f"!{root}.getElementById('panel-jobs').hidden")
    assert cdp.evaluate(f"{root}.getElementById('jobs').textContent.includes('regression')")
    cdp.screenshot("04-hud-jobs.png")
    cdp.evaluate(f"{root}.getElementById('collapse').click()")
    cdp.until("document.getElementById('agent-network-hud').dataset.mode==='collapsed'")
    cdp.screenshot("05-hud-compact.png")
    cdp.evaluate(f"{root}.getElementById('collapse').click();{root}.getElementById('hud-settings').click()")
    cdp.evaluate(f"{root}.getElementById('dock-left').click()")
    cdp.evaluate(f"(()=>{{const e={root}.getElementById('hud-width');e.value='400';e.dispatchEvent(new Event('change'));}})()")
    cdp.until("document.getElementById('agent-network-hud').dataset.dock==='left'")
    assert cdp.evaluate(f"Math.round({root}.querySelector('.card').getBoundingClientRect().width)===400")
    cdp.evaluate(f"(()=>{{const e={root}.getElementById('hud-theme');e.value='light';e.dispatchEvent(new Event('change'));}})()")
    cdp.evaluate(f"(()=>{{const e={root}.getElementById('widget-counts-toggle');e.checked=false;e.dispatchEvent(new Event('change'));}})()")
    assert cdp.evaluate(f"{root}.getElementById('widget-counts').hidden")
    cdp.screenshot("06-hud-settings-light.png")
    cdp.evaluate(f"{root}.getElementById('hud-settings').click();{root}.getElementById('tab-overview').click()")
    cdp.viewport(400,420)
    cdp.until(f"{root}.querySelector('.card').getBoundingClientRect().right<=innerWidth+1")
    assert cdp.evaluate(f"{root}.querySelector('.footer').getBoundingClientRect().bottom<=innerHeight+1")
    cdp.screenshot("07-hud-small-viewport.png")

    cdp.viewport(360,780)
    cdp.navigate("sidepanel.html","document.getElementById('agent-list')?.textContent.includes('MCP-Reviewer')")
    assert cdp.evaluate("document.documentElement.scrollWidth<=document.documentElement.clientWidth+1")
    assert cdp.evaluate("document.querySelector('.workspace-footer').getBoundingClientRect().bottom<=innerHeight+1")
    cdp.screenshot("08-workspace-dark.png")
    cdp.evaluate("document.getElementById('tab-chats').click()")
    cdp.until("document.getElementById('peer-select').options.length>1")
    cdp.evaluate("(()=>{const e=document.getElementById('peer-select');e.value='demo-review';e.dispatchEvent(new Event('change'));})()")
    cdp.until("document.getElementById('chat-list').textContent.includes('синтетические')")
    cdp.screenshot("09-workspace-chats.png")
    cdp.evaluate("document.getElementById('tab-history').click()")
    cdp.evaluate("(()=>{const e=document.getElementById('history-agent');e.value='demo-dev';e.dispatchEvent(new Event('change'));})()")
    cdp.until("document.getElementById('history-list').textContent.includes('Runtime migration')")
    cdp.screenshot("10-workspace-history.png")
    cdp.evaluate("document.getElementById('tab-agents').click();(()=>{const e=document.getElementById('theme');e.value='light';e.dispatchEvent(new Event('change'));})()")
    assert cdp.evaluate("document.documentElement.dataset.theme==='light'")
    cdp.screenshot("11-workspace-light.png")
    # Check the actual computed theme and native control color-scheme,
    # not just data attributes. Simulate storage invalidation in open views.
    theme_cases = [
        ("popup.html", "document.getElementById('overview-pending')?.textContent==='2'", "document.documentElement", "document.querySelector('#overview')"),
        ("sidepanel.html", "document.getElementById('agent-list')?.textContent.includes('MCP-Reviewer')", "document.documentElement", "document.querySelector('.agent-card')"),
        ("queue.html", "document.getElementById('status')?.textContent!=='Загрузка очереди…'", "document.documentElement", "document.querySelector('.panel')"),
        ("c/hud.html", "globalThis.previewHudRoot?.getElementById('pending')?.textContent==='2'", "document.getElementById('agent-network-hud')", "previewHudRoot.querySelector('.card')"),
    ]
    for filename, condition, host, panel in theme_cases:
        cdp.navigate(filename,condition)
        for choice, system, expected in [
            ("dark","light","dark"),("light","dark","light"),
            ("system","light","light"),("system","dark","dark"),("dark","dark","dark"),
        ]:
            cdp.call("Emulation.setEmulatedMedia",features=[{"name":"prefers-color-scheme","value":system}])
            cdp.evaluate(f"void chrome.storage.local.set({{workspaceTheme:'{choice}'}})")
            cdp.until(f"({host})?.dataset.theme==='{choice}' && getComputedStyle({host}).colorScheme==='{expected}'")
            background = "rgb(255, 255, 255)" if expected=="light" else "rgb(25, 35, 50)"
            assert cdp.evaluate(f"getComputedStyle({panel}).backgroundColor")==background,(filename,choice,system)
            if filename=="c/hud.html":
                assert cdp.evaluate("getComputedStyle(previewHudRoot.getElementById('hud-theme')).colorScheme")==expected
                assert cdp.evaluate("getComputedStyle(previewHudRoot.querySelector('.hud-chat-dialog')).backgroundColor")==background
        print("PASS theme colors and live invalidation:",filename)
    assert not cdp.exceptions,cdp.exceptions
    print("PASS isolated Chrome: popup hierarchy, command palette, actual HUD tabs, compact/resize/dock, theme/widgets, viewport bounds, workspace chats/history")


def main():
    generate()
    executable=os.environ.get("CHROME_BIN") or shutil.which("google-chrome") or shutil.which("chromium")
    if not executable:
        raise SystemExit("Chrome/Chromium required for the visual smoke")
    with tempfile.TemporaryDirectory(prefix="mcp-ui-v2-browser-") as tmp:
        profile=Path(tmp)/"profile"
        with (Path(tmp)/"chrome.log").open("wb") as log:
            process=subprocess.Popen([
                executable,"--headless=new","--disable-gpu","--no-first-run","--no-default-browser-check",
                "--disable-background-networking","--disable-component-update","--disable-sync",
                "--remote-debugging-address=127.0.0.1","--remote-debugging-port=0",
                f"--user-data-dir={profile}","about:blank",
            ],stdout=log,stderr=log)
            try:
                portfile=profile/"DevToolsActivePort"
                deadline=time.monotonic()+12
                while not portfile.exists() and time.monotonic()<deadline and process.poll() is None:
                    time.sleep(.1)
                assert portfile.exists(),"Isolated Chrome did not start"
                port=portfile.read_text().splitlines()[0]
                with urlopen(f"http://127.0.0.1:{port}/json/list",timeout=5) as response:
                    targets=json.load(response)
                target=next(t for t in targets if t["type"]=="page")
                with connect(target["webSocketDebuggerUrl"],open_timeout=5,max_size=10_000_000) as socket:
                    smoke(CDP(socket))
            finally:
                process.terminate()
                try:process.wait(timeout=8)
                except subprocess.TimeoutExpired:process.kill();process.wait()


if __name__=="__main__":
    main()
