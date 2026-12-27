"""Fills the mimamori server of the test with data. Runs inside the server's container:

    python server_data.py init | change | remove-drive | revoke | new-token

Hosts and drives are reported through the real agent protocol; status checks and Docker images
go straight into the database, so that the test needs no network.
"""
import http.cookiejar
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, "/app")
from agent import AgentClient  # noqa: E402 - mimamori's own agent, part of the server image

SERVER = "http://127.0.0.1:8000"
STATE = Path("/data/test-state.json")
GIB = 1024**3

db = sqlite3.connect("/data/mimamori.db", timeout=20, isolation_level=None)
db.execute("PRAGMA foreign_keys=ON")


class Browser:
    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf = ""
        self.open("/login")
        self.open("/login", username="test", password="only-for-this-test")
        self.open("/settings")

    def open(self, path, **form):
        data = urllib.parse.urlencode({**form, "csrf_token": self.csrf}).encode() if form else None
        with self.opener.open(SERVER + path, data, timeout=20) as resp:
            page = resp.read().decode()
        if match := re.search(r'name="csrf_token" value="([^"]+)"', page):
            self.csrf = match[1]
        return page

    def new_token(self):
        return re.search(r"mmr_[\w-]{43}", self.open("/settings/api-tokens", name="test"))[0]


def hdd(device, serial, reallocated=0):
    def attr(number, raw):
        return {"id": number, "name": f"attr {number}", "value": 100, "worst": 100, "thresh": 10,
                "raw": {"value": raw}}
    return {"device": device, "smartctl": {
        "device": {"name": device, "protocol": "ATA"}, "model_name": "TestCorp HD4000",
        "serial_number": serial, "firmware_version": "1.0", "rotation_rate": 7200,
        "user_capacity": {"bytes": 4 * 10**12}, "smart_status": {"passed": True},
        "temperature": {"current": 35}, "power_on_time": {"hours": 2400},
        "ata_smart_attributes": {"table": [attr(5, reallocated), attr(197, 0)]}}}


NVME = {"device": "/dev/nvme0", "smartctl": {
    "device": {"name": "/dev/nvme0", "protocol": "NVMe"}, "model_name": "TestCorp NV1",
    "serial_number": "PRIVATE-NVME", "firmware_version": "2", "smart_status": {"passed": True},
    "nvme_smart_health_information_log": {
        "temperature": 41, "percentage_used": 12, "media_errors": 0, "critical_warning": 0,
        "power_on_hours": 480}}}


def report(agent_key, *devices):
    db.execute("UPDATE agents SET last_report = 1")  # lifts the pause between two reports
    agent = AgentClient(SERVER, agent_key)
    about = {"version": "test", "hostname": "private-hostname"}
    agent.post("heartbeat", about)
    agent.post("report", {**about, "devices": devices, "filesystems": [
        {"name": "root", "fstype": "ext4", "total": 100 * GIB, "used": 40 * GIB,
         "free": 60 * GIB, "disks": ["sda"]}]})


def insert(table, **row):
    db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
               tuple(row.values()))


def push(url):
    urllib.request.urlopen(urllib.request.Request(SERVER + url, b"", method="POST"), timeout=20)


def init():
    browser, now = Browser(), int(time.time())
    page = browser.open("/agents", name="private-nas", location="Cellar")
    key = re.search(r"AGENT_KEY=(\S+?)</pre>", page)[1]
    report(key, hdd("/dev/sda", "PRIVATE-SDA"), NVME)
    checked = {"created": now, "last_check": now, "interval": 86400}
    insert("monitors", name="Web", kind="http", target="https://private-target.test/",
           status="up", last_ms=23, tls_expires=now + 30 * 86400, **checked)
    insert("monitors", name="Mail", kind="tcp", target="private-mail.test", status="down",
           last_error="refused", **checked)
    checked = {"created": now, "checked": now, "track": "stable"}
    insert("images", name="nginx", image="docker.io/library/nginx", version="1.27.2",
           latest="1.27.3", newer='["1.27.3"]', **checked)
    insert("images", name="redis", image="docker.io/library/redis", version="7.4.1", **checked)
    insert("images", name="broken", image="docker.io/library/broken", version="1.0",
           error="not found", **checked)
    page = browser.open("/status/push/new", name="Backup", interval=86400, grace_minutes=120)
    url = re.search(r"/api/push/v1/[\w-]{43}", page)[0]
    push(url)
    STATE.write_text(json.dumps({"agent_key": key, "push_url": url}))
    print(browser.new_token())


def change():
    """A drive fails, another one is new, and the backup fails."""
    state = json.loads(STATE.read_text())
    report(state["agent_key"], hdd("/dev/sda", "PRIVATE-SDA", reallocated=8),
           hdd("/dev/sdb", "PRIVATE-SDB"), NVME)
    push(state["push_url"] + "/fail")


match sys.argv[1]:
    case "init":
        init()
    case "change":
        change()
    case "remove-drive":
        db.execute("DELETE FROM drives WHERE serial = 'PRIVATE-NVME'")
    case "revoke":
        db.execute("DELETE FROM api_tokens")
    case "new-token":
        print(Browser().new_token())
    case other:
        sys.exit(f"unknown action {other}")
