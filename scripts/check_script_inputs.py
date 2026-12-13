#!/usr/bin/env python3
"""Exercise offline script inputs in a disposable repository; no devices or provider calls."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mino_scout.runtime import repo_apps_sync, reuse_plan, script_check, script_validation
from mino_scout.runtime import script_config, script_contract, script_pages, script_yaml


def run(root: Path) -> None:
    config = root / "config.yaml"
    config.write_text("""apps:
  SHOP:
    platform: android
    package: org.example.shop
    fixtures: {currency: CNY, item: '01'}
    envs:
      pre:
        fixtures: {item: '02'}
""", encoding="utf-8")
    page = root / "pages/SHOP/account.yml"
    page.parent.mkdir(parents=True)
    page.write_text("""page_key: profile
states:
  - nodes: [{kind: resource_id, value: account}]
    anchors: [账户]
""", encoding="utf-8")
    apps, problem = reuse_plan._load_apps(root)
    assert not problem and apps == script_validation._read_yaml(config)["apps"]
    identity, _ = repo_apps_sync.extract_apps_payload(config.read_text(encoding="utf-8"))
    assert identity["SHOP"]["package"] == "org.example.shop" and "fixtures" not in identity["SHOP"]
    (root / "demo.py").write_text(
        "import adbutils\ndef run(case):\n    case.scout.wait(0)\n    case.scout.missing()\n", encoding="utf-8")
    invalid = page.with_name("invalid.yml")
    invalid.write_text("controls: [{locator_spec: {adb: {selector: {kind: ocr_text}}}}]", encoding="utf-8")
    hints = script_check.check_repo(root)
    assert any(h.code == "ocr_config" and h.path.endswith("invalid.yml") for h in hints)
    invalid.unlink()
    assert {(h.line, h.code) for h in hints if h.path == "demo.py"} == {
        (1, "forbidden"), (4, "sdk_method_unknown"),
    }
    ref = script_config._Config(apps, "pre").SHOP
    assert ref.fixture("currency") == "CNY" and ref.fixture("item") == "02"
    assert script_config._Config(apps, "other").SHOP.fixture("item") == "01"

    files = {page.relative_to(root).as_posix(): page.read_bytes()}
    snapshot = script_pages.pages_from_snapshot(files)
    assert snapshot == script_pages._load_pages(root)
    page.unlink()
    assert script_pages.pages_from_snapshot(files) == snapshot
    assert "mino_scout.runtime.script_exec" not in sys.modules

    from mino_scout.runtime import debug_session, script_exec as runtime, script_sdk

    assert debug_session.pages_from_snapshot is script_pages.pages_from_snapshot
    assert runtime.parse_yaml is script_yaml.parse_yaml
    assert runtime._Scout is script_sdk._Scout and runtime._Nexus is script_sdk._Nexus
    assert runtime._Scope is script_sdk._Scope
    assert runtime.ActionResult is script_contract.ActionResult
    assert runtime.ScriptAbort is script_contract.ScriptAbort
    assert runtime.ScriptHalt is script_contract.ScriptHalt
    assert runtime._BANNED is script_check._BANNED
    assert isinstance(ref, runtime.AppRef)
    try:
        ref.fixture("absent")
    except runtime.ScriptAbort as exc:
        assert exc.reason_code == "fixture_missing"
    else:
        raise AssertionError("a missing fixture was accepted")

    fields = {"nodes": [{"text": "账户", "resource_id": "other", "sensitive": True, "value": "hidden"}]}
    nodes = runtime._locator_nodes(fields)
    assert "value" not in nodes[0] and runtime._hierarchy_evidence(fields, nodes) == {"nodes": nodes}
    profile = snapshot["SHOP"]["profile"]
    assert runtime._anchors_match(profile, "账户")
    assert not runtime._anchors_match({**profile, "_live_nodes": nodes}, "账户")
    assert runtime._anchors_match({**profile, "_live_nodes": [{"resource_id": "account"}]}, "")
    framed = {"clickable": True, "frame_selectors": ["iframe"]}
    rows = runtime._locator_nodes({"nodes": [{"text": "main"}] * 161 + [framed] * 81})
    assert len(rows) == 240 and rows[160:] == [framed] * 80


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="mino-script-inputs-") as tmp:
        run(Path(tmp))
    print("OK: import boundary, script policy, config inheritance, page snapshots, anchor precedence and locator evidence")
