"""Opt-in iOS Appium slots; the endpoint is assigned locally, never by a caller."""

import http.client
import json
import os
import re
import subprocess
from contextlib import contextmanager


def slots():
    try:
        table = json.loads(os.getenv("MINO_APPIUM_IOS_JSON", "{}"))
        if (
            not isinstance(table, dict)
            or len(table) > 32
            or not all(
                re.fullmatch(r"[A-Fa-f0-9-]{16,64}", sn)
                and type(port) is int
                and 1024 <= port <= 65535
                for sn, port in table.items()
            )
            or len(set(table.values())) != len(table)
        ):
            return {}
        return table
    except ValueError:
        return {}


def simulators():
    allowed = slots()
    if not allowed:
        return []
    try:
        output = subprocess.check_output(
            ["xcrun", "simctl", "list", "devices", "booted", "--json"],
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
        return [
            (d["udid"], d["name"])
            for runtime, devices in json.loads(output)["devices"].items()
            if ".iOS-" in runtime
            for d in devices
            if d.get("udid") in allowed
            and d.get("state") == "Booted"
            and d.get("isAvailable")
        ]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return []


def _command(port, method, path, data=None):
    conn = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=120 if method == "POST" else 15
    )
    try:
        conn.request(
            method,
            path,
            None if data is None else json.dumps(data),
            {"Content-Type": "application/json"},
        )
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"appium_{method.lower()}_{response.status}")
        result = json.loads(response.read(1 << 20))["value"]
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError("appium_protocol_error")
        return result
    finally:
        conn.close()


@contextmanager
def session(payload, env):
    port = slots()[payload.sn]
    caps = {
        "platformName": "iOS",
        "appium:automationName": "XCUITest",
        "appium:udid": payload.sn,
        "appium:bundleId": payload.inputs["bundle_id"],
        "appium:noReset": True,
        "appium:newCommandTimeout": 90,
    }
    value = _command(port, "POST", "/session", {"capabilities": {"alwaysMatch": caps}})
    sid = value["sessionId"]
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid):
        raise RuntimeError("appium_session_invalid")
    try:
        actual = value["capabilities"]
        if (actual.get("udid") or actual.get("appium:udid")) != payload.sn or (
            actual.get("bundleId") or actual.get("appium:bundleId")
        ) != payload.inputs["bundle_id"]:
            raise RuntimeError("appium_target_changed")
        env["APPIUM_SESSION_URL"] = f"http://127.0.0.1:{port}/session/{sid}"
        env["APP_BUNDLE_ID"] = payload.inputs["bundle_id"]
        yield
    finally:
        if _command(port, "DELETE", "/session/" + sid) is not None:
            raise RuntimeError("appium_stop_unconfirmed")
        env.pop("APPIUM_SESSION_URL", None)
