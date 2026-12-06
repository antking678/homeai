#!/usr/bin/env python3
"""Boot-time network helper (runs as root, started by systemd at boot).

1. After boot, wait up to WAIT seconds for a network (cable or a saved Wi-Fi). Online → exit.
2. Offline → open a Wi-Fi hotspot (name from the config) with a setup page at http://10.42.0.1:8888.
3. The user joins the hotspot by phone, opens the page, picks the home Wi-Fi and types the password → the machine
   joins it; on success the hotspot closes and this exits, on failure the hotspot comes back showing the reason.
Python standard library + nmcli only. Never logs a password.
"""
import html
import json
import os
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

CONF = "/etc/ai-netsetup.json"
WAIT = 75
PORT = 8888
HOTSPOT_CON = "ai-setup-hotspot"


def conf():
    with open(CONF) as f:
        return json.load(f)


def sh(*args, timeout=60):
    p = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


def online():
    """A default route counts as online (hotspot mode adds none; a LAN without internet also counts)."""
    rc, out = sh("ip", "route", "show", "default", timeout=10)
    return rc == 0 and bool(out.strip())


def wifi_dev():
    rc, out = sh("nmcli", "-t", "-f", "DEVICE,TYPE", "device")
    for line in out.splitlines():
        dev, _, typ = line.partition(":")
        if typ == "wifi":
            return dev
    return None


def scan(dev):
    sh("nmcli", "device", "wifi", "rescan", "ifname", dev, timeout=30)
    time.sleep(4)
    rc, out = sh("nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev)
    nets = {}
    for line in out.splitlines():
        parts = line.replace("\\:", "\u0000").split(":")
        if len(parts) < 3:
            continue
        ssid = parts[0].replace("\u0000", ":")
        if not ssid or ssid == conf()["hotspot_ssid"]:
            continue
        sig = int(parts[1] or 0)
        if ssid not in nets or nets[ssid][0] < sig:
            nets[ssid] = (sig, parts[2].replace("\u0000", ":"))
    return sorted(nets.items(), key=lambda x: -x[1][0])


def hotspot_up(dev):
    c = conf()
    sh("nmcli", "connection", "delete", HOTSPOT_CON)
    rc, out = sh("nmcli", "device", "wifi", "hotspot", "ifname", dev, "con-name", HOTSPOT_CON,
                 "ssid", c["hotspot_ssid"], "password", c["hotspot_password"], "band", "bg")
    print(f"NETSETUP|HOTSPOT_UP|rc={rc}", flush=True)
    return rc == 0


def hotspot_down():
    sh("nmcli", "connection", "down", HOTSPOT_CON)
    sh("nmcli", "connection", "delete", HOTSPOT_CON)


STATE = {"nets": [], "msg": "", "done": False, "dev": None}

PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>HomeAI · connect to a network</title>
<style>body{{font:16px -apple-system,"Segoe UI",Roboto,sans-serif;max-width:480px;margin:24px auto;padding:0 16px;color:#1d2229}}
h2{{font-size:20px}}label{{display:block;margin:14px 0 4px;font-weight:600}}select,input,button{{font:inherit;width:100%;padding:10px;border:1px solid #ccd;border-radius:8px;box-sizing:border-box}}
button{{background:#2f6fde;color:#fff;border:0;margin-top:18px}}.msg{{background:#fff4d6;padding:10px 12px;border-radius:8px;margin:12px 0}}
.muted{{color:#6b7380;font-size:14px}}</style></head><body>
<h2>Connect HomeAI to your Wi-Fi</h2>{msg}
<form method="post"><label>Choose your Wi-Fi</label><select name="ssid">{options}<option value="">(not listed: type it below ↓)</option></select>
<label>Or type the Wi-Fi name</label><input name="ssid_manual" placeholder="for hidden or unlisted networks">
<label>Wi-Fi password</label><input name="password" type="password" placeholder="empty for open networks">
<button>Connect</button></form>
<p class="muted">After Connect, this machine closes the “{hotspot}” hotspot and joins your Wi-Fi; your phone drops off the hotspot.<br>
About a minute later: if it worked, your phone gets a push (if ntfy/Bark is set up) and the site is at <b>https://{host}.local</b>;
if the password was wrong, the “{hotspot}” hotspot comes back: join it again and reopen this page to see why.</p>
<p class="muted"><a href="/rescan">Scan Wi-Fi again</a></p></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def page(self):
        opts = "".join(f'<option value="{html.escape(s)}">{html.escape(s)}(signal {sig}%{", secured" if sec else ", open"})</option>'
                       for s, (sig, sec) in STATE["nets"])
        msg = f'<div class="msg">{html.escape(STATE["msg"])}</div>' if STATE["msg"] else ""
        body = PAGE.format(msg=msg, options=opts, hotspot=html.escape(conf()["hotspot_ssid"]),
                           host=html.escape(os.uname().nodename)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/rescan"):
            STATE["msg"] = "Scanned again (the hotspot may drop briefly while scanning; rejoin it if so)"
            hotspot_down(); STATE["nets"] = scan(STATE["dev"]) or STATE["nets"]; hotspot_up(STATE["dev"])
            self.send_response(303); self.send_header("Location", "/"); self.end_headers(); return
        self.page()

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(n).decode(), keep_blank_values=True)
        ssid = (form.get("ssid_manual", [""])[0] or form.get("ssid", [""])[0]).strip()
        pw = form.get("password", [""])[0]
        if not ssid:
            STATE["msg"] = "Choose or type a Wi-Fi name"; return self.page()
        body = f"""<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font:16px sans-serif;max-width:480px;margin:24px auto;padding:0 16px"><h2>Connecting to “{html.escape(ssid)}” …</h2>
<p>Your phone will drop off this hotspot. In about a minute: on success you get a push; then open <b>https://{html.escape(os.uname().nodename)}.local</b>.
If it fails, the “{html.escape(conf()['hotspot_ssid'])}” hotspot comes back: join it and reload this page to see why.</p></body>""".encode()
        self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        self.wfile.flush()
        time.sleep(2)
        try_connect(ssid, pw)


def try_connect(ssid, pw):
    dev = STATE["dev"]
    hotspot_down()
    time.sleep(3)
    args = ["nmcli", "device", "wifi", "connect", ssid, "ifname", dev]
    if pw:
        args += ["password", pw]
    rc, out = sh(*args, timeout=90)
    ok = rc == 0
    for _ in range(20):
        if ok and online():
            print("NETSETUP|WIFI_CONNECTED", flush=True)
            STATE["done"] = True
            return
        time.sleep(3)
    # failed: delete the bad connection profile, reopen the hotspot
    sh("nmcli", "connection", "delete", ssid)
    reason = "wrong password" if "secrets" in out.lower() or "password" in out.lower() else (out.splitlines()[-1] if out else "timed out")
    STATE["msg"] = f"Could not join “{ssid}”: {reason}. Please try again."
    print("NETSETUP|WIFI_FAILED", flush=True)
    hotspot_up(dev)


def main():
    if not os.path.exists(CONF):
        print("NETSETUP|NO_CONF"); return 0
    for _ in range(WAIT // 5):
        if online():
            print("NETSETUP|ONLINE", flush=True); return 0
        time.sleep(5)
    dev = wifi_dev()
    if not dev:
        print("NETSETUP|NO_WIFI_DEVICE", flush=True); return 1
    STATE["dev"] = dev
    STATE["nets"] = scan(dev)
    if not hotspot_up(dev):
        return 1
    srv = HTTPServer(("0.0.0.0", PORT), H)
    srv.timeout = 2
    deadline = time.time() + 6 * 3600
    while not STATE["done"] and time.time() < deadline:
        srv.handle_request()
        if online() and not STATE["done"]:
            # a cable was plugged in meanwhile
            print("NETSETUP|ONLINE_DURING_SETUP", flush=True); hotspot_down(); return 0
    srv.server_close()
    if not STATE["done"]:
        hotspot_down()
    return 0


if __name__ == "__main__":
    sys.exit(main())
