"""The integration in a real Home Assistant with a real mimamori server.

    python tests/end_to_end.py [Home Assistant version] [--server image]

Starts both in Docker containers of its own, goes through the dialogs like a user, and removes
the containers at the end. Exits with 1 if a check fails.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
HA_IMAGE = "ghcr.io/home-assistant/home-assistant"
SERVER_IMAGE = "ghcr.io/pascal2108/mimamori:latest"
FLOW = "/api/config/config_entries/flow"
OPTIONS_FLOW = "/api/config/config_entries/options/flow"
# No default_config: nothing here should search the network or call home
CONFIGURATION = "frontend:\nconfig:\napi:\ndiagnostics:\nlogger:\n  default: warning\n"

# Log lines about mimamori that belong to the test
EXPECTED_LOG = re.compile(
    r"custom integration mimamori which has not been tested|is reached over plain HTTP"
    r"|Error fetching mimamori data: mimamori: CannotConnect|The API token was rejected")

# {host} is mimamori's random ID of the host
EXPECTED_STATES = {
    "server_status": "critical", "server_problem": "on",
    "host_{host}_online": "on", "host_{host}_filesystem_root": "40",
    "drive_1_health": "healthy", "drive_1_temperature": "35", "drive_1_power_on_hours": "100",
    "drive_1_reallocated_sectors": "0", "drive_2_wear": "12", "drive_2_media_errors": "0",
    "monitor_1_status": "on", "monitor_2_status": "off", "monitor_1_certificate_expiring": "off",
    "push_1_problem": "off", "push_1_running": "off",
    "image_1_image": "on", "image_2_image": "off", "image_3_image": "unknown",
}

failed: list[str] = []


def check(name: str, passed: bool, found=None) -> None:
    print(f"ok    {name}" if passed else f"FAIL  {name}: {found}", flush=True)
    if not passed:
        failed.append(name)


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if done.returncode:
        raise RuntimeError(f"docker {args[0]}: {done.stderr.strip()[-1500:]}")
    return done.stdout.strip()


class Containers:
    """One server and one Home Assistant in a network of their own."""

    def __init__(self, version: str, server_image: str) -> None:
        self.network = f"mimamori-test-{secrets.token_hex(4)}"
        self.server, self.ha = f"{self.network}-server", f"{self.network}-ha"
        self.version, self.server_image = version, server_image

    def __enter__(self) -> Containers:
        try:
            docker("network", "create", self.network)
            docker("run", "-d", "--name", self.server, "--network", self.network, "-v", "/data",
                   "-e", "ADMIN_USER=test", "-e", "ADMIN_PASSWORD=only-for-this-test",
                   "-e", "UNSAFE_HTTP=true", "-e", "BEHIND_PROXY=false", self.server_image)
            docker("cp", str(ROOT / "tests/server_data.py"), f"{self.server}:/data/")
            docker("create", "--name", self.ha, "--network", self.network,
                   "-p", "127.0.0.1::8123", f"{HA_IMAGE}:{self.version}")
            with tempfile.TemporaryDirectory() as folder:
                Path(folder, "configuration.yaml").write_text(CONFIGURATION)
                docker("cp", f"{folder}/.", f"{self.ha}:/config")
            docker("cp", str(ROOT / "custom_components"), f"{self.ha}:/config/")
            docker("start", self.ha)
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_) -> None:
        for args in (("rm", "-fv", self.ha), ("rm", "-fv", self.server),
                     ("network", "rm", self.network)):
            with contextlib.suppress(RuntimeError):
                docker(*args)

    def data(self, action: str) -> str:
        return docker("exec", self.server, "python", "/data/server_data.py", action)

    def ha_log(self) -> str:
        done = subprocess.run(["docker", "logs", self.ha], capture_output=True, text=True,
                              check=False)
        return done.stdout + done.stderr


class HomeAssistant:
    """Its REST and websocket APIs, as the web page uses them."""

    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        self.session, self.url, self.headers = session, url, {}
        self.entry_id, self._ws, self._id = "", None, 0

    async def start(self) -> None:
        for _ in range(120):
            with contextlib.suppress(aiohttp.ClientError):
                async with self.session.get(self.url + "/api/onboarding") as resp:
                    if resp.status == 200:
                        break
            await asyncio.sleep(1)
        else:
            raise RuntimeError("Home Assistant did not start")
        client = self.url + "/"
        user = await self.post("/api/onboarding/users", {
            "client_id": client, "name": "test", "username": "test",
            "password": "only-for-this-test", "language": "en"})
        async with self.session.post(self.url + "/auth/token", data={
                "client_id": client, "grant_type": "authorization_code",
                "code": user["auth_code"]}) as resp:
            token = (await resp.json())["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}
        self._ws = await self.session.ws_connect(self.url + "/api/websocket", max_msg_size=0)
        await self._ws.receive_json()
        await self._ws.send_json({"type": "auth", "access_token": token})
        await self._ws.receive_json()

    async def request(self, method: str, path: str, data=None):
        async with self.session.request(method, self.url + path, headers=self.headers,
                                        json=data) as resp:
            return await resp.json()

    async def post(self, path: str, data=None):
        return await self.request("POST", path, data)

    async def command(self, kind: str, **data) -> dict:
        self._id += 1
        await self._ws.send_json({"id": self._id, "type": kind, **data})
        while (answer := await self._ws.receive_json())["id"] != self._id:
            pass
        return answer

    async def entities(self) -> dict[str, dict]:
        """The states of mimamori's entities by unique ID, without the entry's ID in front."""
        states = {s["entity_id"]: s for s in await self.request("GET", "/api/states")}
        registry = (await self.command("config/entity_registry/list"))["result"]
        return {e["unique_id"].removeprefix(self.entry_id + "_"): states.get(e["entity_id"], {})
                for e in registry if e["platform"] == "mimamori"}

    async def devices(self) -> dict[str, dict]:
        found = {}
        for device in (await self.command("config/device_registry/list"))["result"]:
            for domain, ident in device["identifiers"]:
                if domain == "mimamori":
                    found[ident.removeprefix(self.entry_id + "_")] = device
        return found

    async def remove_device(self, device_id: str) -> dict:
        answer = await self.command("config/device_registry/remove", device_id=device_id)
        if not answer["success"] and answer["error"]["code"] == "unknown_command":
            answer = await self.command(  # before Home Assistant 2026.12
                "config/device_registry/remove_config_entry", device_id=device_id,
                config_entry_id=self.entry_id)
        return answer

    async def expect(self, name: str, wanted: dict[str, str], *, refresh: bool = True,
                     seconds: int = 45) -> None:
        """Waits until the entities have these states. Home Assistant holds a refresh back for
        ten seconds after the one before, and a request may take 20 seconds until it fails."""
        start = time.monotonic()
        end = start + seconds
        if refresh:
            entity = next(s["entity_id"] for s in (await self.entities()).values() if s)
            await self.post("/api/services/homeassistant/update_entity", {"entity_id": entity})
        while True:
            now = await self.entities()
            found = {key: now.get(key, {}).get("state") for key in wanted}
            if found == wanted or time.monotonic() > end:
                break
            await asyncio.sleep(0.5)
        check(f"{name} ({time.monotonic() - start:.0f} s)", found == wanted, found)


async def dialog(ha: HomeAssistant, server: str, other: str, token: str) -> None:
    """Setting up the integration, first with every mistake."""
    async def submit(url: str, api_token: str) -> dict:
        flow = (await ha.post(FLOW, {"handler": "mimamori"}))["flow_id"]
        answer = await ha.post(f"{FLOW}/{flow}", {
            "url": url, "api_token": api_token, "verify_ssl": True})
        if answer["type"] == "form":  # closed, as the page does
            await ha.request("DELETE", f"{FLOW}/{flow}")
        return answer

    host = server.removesuffix(":8000")
    for name, url, api_token, errors in (
            ("not an address", "ftp://x", token, {"url": "invalid_url"}),
            ("not a token", server, "abc", {"api_token": "invalid_token_format"}),
            ("wrong token", server, "mmr_" + "x" * 43, {"base": "invalid_auth"}),
            ("nothing there", f"{host}:9", token, {"base": "cannot_connect"}),
            ("redirect to a login page", f"{server}/x", token, {"url": "redirected"}),
            ("another server", other, token, {"base": "not_mimamori"})):
        answer = await submit(url, api_token)
        check(f"dialog: {name}", answer.get("errors") == errors, answer)
    answer = await submit(server + "/", token)
    if answer["type"] != "create_entry":
        raise RuntimeError(f"the integration could not be set up: {answer}")
    ha.entry_id = answer["result"]["entry_id"]
    answer = await submit(server, token)
    check("dialog: the same server twice", answer.get("reason") == "already_configured", answer)


async def first_data(ha: HomeAssistant, private: list[str]) -> None:
    entities = await ha.entities()
    host = next(key.split("_")[1] for key in entities if key.startswith("host_"))
    for key, wanted in EXPECTED_STATES.items():
        found = entities.get(key.format(host=host), {}).get("state")
        check(f"state: {key} is {wanted}", (found or "").removesuffix(".0") == wanted, found)
    check("a hard drive has no wear", "drive_1_wear" not in entities)
    missing = [key for key, state in entities.items() if not state]
    check("every entity has a state", not missing, missing)

    devices = await ha.devices()
    server, nas = devices[ha.entry_id], devices[f"host_{host}"]
    parents = {key: devices[key]["via_device_id"] for key in ("drive_1", "monitor_1", "image_1")}
    check("devices: server > host > drive", nas["via_device_id"] == server["id"] and parents == {
        "drive_1": nas["id"], "monitor_1": server["id"], "image_1": server["id"]}, parents)
    areas = (await ha.command("config/area_registry/list"))["result"]
    check("a host's location is its area",
          nas["area_id"] in {a["area_id"] for a in areas if a["name"] == "Cellar"}, areas)

    answer = await ha.request("GET", f"/api/diagnostics/config_entry/{ha.entry_id}")
    text = json.dumps(answer["data"]).lower()
    leaks = [word for word in private if word.lower() in text]
    check("diagnostics without private data", "summary" in answer["data"] and not leaks, leaks)


async def changes(ha: HomeAssistant, box: Containers) -> None:
    drive = (await ha.devices())["drive_2"]["id"]
    check("a device that still exists stays", not (await ha.remove_device(drive))["success"])
    box.data("change")
    await ha.expect("failing drive, new drive, failed backup", {
        "drive_1_health": "failing", "drive_1_problem": "on", "drive_3_health": "healthy",
        "push_1_problem": "on"})
    docker("stop", "-t", "2", box.server)
    await ha.expect("server down", {"server_status": "unavailable"})
    docker("start", box.server)
    await ha.expect("server back", {"server_status": "critical"})

    flow = (await ha.post(OPTIONS_FLOW, {"handler": ha.entry_id}))["flow_id"]
    answer = await ha.post(f"{OPTIONS_FLOW}/{flow}", {"scan_seconds": 30})
    check("options: saved", answer["type"] == "create_entry", answer)
    await asyncio.sleep(2)  # the reload
    box.data("remove-drive")
    # Without asking for it: only the new interval (instead of 60 seconds) can bring this
    await ha.expect("options: new interval in use", {
        "drive_2_health": "unavailable", "server_status": "critical"}, refresh=False)
    answer = await ha.remove_device(drive)
    check("a removed drive can be deleted", answer["success"], answer)


async def new_settings(ha: HomeAssistant, box: Containers, server: str, token: str) -> None:
    flow = await ha.post(FLOW, {"handler": "mimamori", "entry_id": ha.entry_id})
    answer = await ha.post(f"{FLOW}/{flow['flow_id']}", {
        "url": server, "api_token": token, "verify_ssl": True})
    check("reconfigure", answer.get("reason") == "reconfigure_successful", answer)
    await asyncio.sleep(2)  # the reload
    box.data("revoke")
    await ha.expect("token revoked", {"server_status": "unavailable"})
    flows = [f for f in (await ha.command("config_entries/flow/progress"))["result"]
             if f["handler"] == "mimamori" and f["context"]["source"] == "reauth"]
    check("token revoked: asks for a new one", len(flows) == 1, flows)
    if flows:
        answer = await ha.post(f"{FLOW}/{flows[0]['flow_id']}",
                               {"api_token": box.data("new-token")})
        check("new token", answer.get("reason") == "reauth_successful", answer)
        await ha.expect("new token: values again", {"server_status": "critical"})
    await ha.request("DELETE", f"/api/config/config_entries/entry/{ha.entry_id}")
    left = await ha.entities()
    check("removed without leftovers", not left, list(left))


async def run(box: Containers) -> None:
    server = f"http://{box.server}:8000"
    url = "http://" + docker("port", box.ha, "8123").splitlines()[0]
    async with aiohttp.ClientSession() as session:
        ha = HomeAssistant(session, url)
        await ha.start()
        token = box.data("init")
        await dialog(ha, server, f"http://{box.ha}:8123", token)
        await first_data(ha, [token, box.server, "private-"])
        await changes(ha, box)
        await new_settings(ha, box, server, token)
    lines = [line for line in box.ha_log().splitlines()
             if "mimamori" in line and re.search(r" (WARNING|ERROR|CRITICAL) ", line)
             and not EXPECTED_LOG.search(line)]
    check("nothing unexpected in the log", not lines, "\n      ".join(["", *lines]))


def main() -> int:
    parser = argparse.ArgumentParser(description="Tests the integration in Home Assistant.")
    parser.add_argument("version", nargs="?", default="stable", help="of Home Assistant")
    parser.add_argument("--server", default=SERVER_IMAGE, help="the mimamori image")
    args = parser.parse_args()
    with Containers(args.version, args.server) as box:
        try:
            asyncio.run(run(box))
        except Exception:
            print(box.ha_log()[-6000:], file=sys.stderr)
            raise
    print(f"\nHome Assistant {args.version}: "
          + (f"{len(failed)} failed: {', '.join(failed)}" if failed else "all checks passed"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
