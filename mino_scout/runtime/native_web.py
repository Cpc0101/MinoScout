"""One reviewed, anonymous Playwright Test per durable Scout attempt."""

import csv
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import nullcontext
from pathlib import Path


def runtimes():
    raw = os.getenv("MINO_PW_RUNTIMES")
    try:
        pins = (
            json.loads(raw)
            if raw is not None
            else {os.getenv("MINO_PW_REVISION", ""): os.getenv("MINO_PW_HOME", "")}
        )
        if not isinstance(pins, dict) or len(pins) > 16 or not shutil.which("node"):
            return {}
        return {
            sha: Path(folder)
            for sha, folder in pins.items()
            if re.fullmatch("[0-9a-f]{40}", sha)
            and isinstance(folder, str)
            and Path(folder).is_absolute()
            and (Path(folder) / "node_modules/@playwright/test/cli.js").is_file()
        }
    except (OSError, ValueError):
        return {}


def capabilities():
    from mino_scout.runtime.native_appium import slots
    from mino_scout.server_comm.protocol import native_ios_slot, native_pin

    features = []
    for revision, folder in runtimes().items():
        try:
            lock = hashlib.sha256(
                (folder / "package-lock.json").read_bytes()
            ).hexdigest()
        except OSError:
            continue
        features.append(native_pin(revision, lock))
    if not features:
        return []
    features.extend(["native_playwright_ts_v1", "native_pins_v1"])
    ios = slots()
    if ios:
        features.append("native_appium_ios_v1")
        features.extend(native_ios_slot(sn) for sn in ios)
    return sorted(features)


_REPORTER = r"""
const fs = require('node:fs');
const path = require('node:path');
const clean = s => (s || '').replace(/\x1b\[[0-9;]*m/g,'').slice(0,1200);
class Reporter {
  constructor(){this.tests=[];this.errors=[];}
  onBegin(config, suite) {
    this.selected = suite.allTests().map(t=>[path.basename(t.location.file),t.title]);
  }
  onError(e){this.errors.push(clean(e.message));}
  onTestEnd(test,r) {
    const steps=[];
    function walk(items) {
      for(const s of items) {
        if(s.category==='expect' && steps.length<40)
          steps.push({title:clean(s.title),line:s.location?.line,error:clean(s.error?.message)});
        walk(s.steps);
      }
    }
    walk(r.steps);
    const attachments=r.attachments.slice(0,12).map((a,i)=>{
      let file=a.path;
      if(a.body){
        file=path.join(process.env.PW_EVIDENCE,'attachment-'+i);
        fs.writeFileSync(file,a.body);
      }
      return {name:a.name,mime:a.contentType,file};
    });
    this.tests.push({status:r.status,retry:r.retry,duration:r.duration,steps,attachments,
      errors:r.errors.slice(0,10).map(e=>clean(e.message))});
  }
  onEnd(r){fs.writeFileSync(process.env.PW_RECEIPT, JSON.stringify({...this,status:r.status}));}
}
module.exports=Reporter;
"""


def _collect(result, output, store, payload):
    result["artifacts"] = []
    result["observations"] = {}
    for item in result.pop("attachments", []):
        if item["mime"] not in ("image/png", "application/zip", "application/json"):
            continue
        try:
            path = Path(item["file"]).resolve(strict=True)
            if (
                not path.is_relative_to(output)
                or not path.is_file()
                or path.stat().st_size > 32 << 20
            ):
                raise ValueError("artifact_invalid")
            data = path.read_bytes()
            ref = store.artifact(
                payload.task_id, payload.attempt_id, data, item["mime"]
            )
            result["artifacts"].append({"name": item["name"], **ref})
            if item["mime"] == "application/json" and len(data) <= 2048:
                result["observations"][item["name"]] = json.loads(data)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            result.setdefault("missing", []).append(item["name"])


def _source(payload, root):
    folder = root / "tests" / payload.inputs["source_id"] / "source"
    canonical = json.loads((folder / "canonical.json").read_bytes())
    with (folder / "cases.csv").open(encoding="utf-8-sig", newline="") as stream:
        header, *rows = csv.reader(stream)
    digest = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    hits = [r for r in rows if r and r[0] == payload.case_id]
    if (
        header != canonical["csv_columns"]
        or digest != canonical["content_sha256"]
        or digest != payload.inputs["source_sha256"]
        or len(rows) != canonical["expected_count"]
        or canonical["requirement_id"] != payload.inputs["source_id"]
        or len(hits) != 1
    ):
        raise ValueError("native_source_changed")
    row = dict(zip(header, hits[0], strict=True))
    return {
        "sha256": digest,
        "id": canonical["requirement_id"],
        "title": row["title"][:200],
        "steps": row["steps"][:1200],
        "expected": row["expected"][:1200],
    }


def run(payload, root, output, store, stop, interrupted):
    from mino_scout.runtime import native_appium

    mobile = payload.platform == "ios"
    if mobile and payload.sn not in native_appium.slots():
        raise ValueError("native_appium_slot_missing")
    home = runtimes().get(payload.revision)
    if not home:
        raise ValueError("native_install_or_pin_mismatch")
    project = root / "native"
    modules = home / "node_modules"
    if not (root / payload.script_path).is_file() or any(
        hashlib.sha256((directory / "package-lock.json").read_bytes()).hexdigest()
        != payload.inputs["lock_sha256"]
        for directory in (home, project)
    ):
        raise ValueError("native_install_or_pin_mismatch")
    lock = json.loads((project / "package-lock.json").read_bytes())
    for dependency in ("@playwright/test", "playwright", "playwright-core"):
        version = json.loads((modules / dependency / "package.json").read_bytes())[
            "version"
        ]
        if version != lock["packages"]["node_modules/" + dependency]["version"]:
            raise ValueError("native_dependency_changed")
    source = _source(payload, root)
    (project / "node_modules").symlink_to(modules, target_is_directory=True)
    output = output.resolve()
    reporter = output / "reporter.cjs"
    reporter.write_text(_REPORTER, encoding="utf-8")
    receipt = output / "result.json"
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "HOME",
            "TMPDIR",
            "PLAYWRIGHT_BROWSERS_PATH",
            "USERPROFILE",
            "SYSTEMROOT",
            "TEMP",
        )
        if key in os.environ
    }
    if not mobile:
        env["BASE_URL"] = payload.inputs["base_url"]
    env.update(PW_EVIDENCE=str(output), PW_RECEIPT=str(receipt), CI="1")
    spec = Path(payload.script_path).name
    cmd = [
        shutil.which("node"),
        str(modules / "@playwright/test/cli.js"),
        "test",
        r"(?:^|[\\/])" + re.escape(spec) + "$",
        "--workers=1",
        "--retries=0",
        "--trace=retain-on-failure",
        "--forbid-only",
        "--reporter=" + str(reporter),
        "--output=" + str(output / "results"),
    ]
    try:
        if stop.is_set() or interrupted.is_set():
            raise ValueError("native_lease_interrupted")
        with native_appium.session(payload, env) if mobile else nullcontext():
            result = _execute(
                payload,
                store,
                output,
                project,
                cmd,
                env,
                receipt,
                spec,
                source,
                stop,
                interrupted,
            )
        if mobile and result.get("native_result"):
            result["native_result"].update(
                driver="Appium / XCUITest", appium_session_closed=True
            )
            result["summary"] = result["summary"].replace("Playwright:", "Appium:")
        return result
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
        http.client.HTTPException,
    ) as exc:
        return {
            "status": "blocked",
            "reason_code": "native_receipt_unknown",
            "summary": f"未能确认原生执行或会话回收终态：{str(exc)[:300]}",
            "execution_started": "unknown",
            "resource_isolated": True,
            "failure_stage": "execution",
        }


def _execute(
    payload, store, output, project, cmd, env, receipt, spec, source, stop, interrupted
):
    deadline = time.monotonic() + payload.execution_timeout_sec
    for listing in (True, False):
        if interrupted.is_set() or stop.is_set():
            raise ValueError("native_lease_interrupted")
        receipt.unlink(missing_ok=True)
        with (output / "console.log").open("ab") as log:
            proc = subprocess.Popen(
                cmd + (["--list"] if listing else []),
                cwd=project,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
            while proc.poll() is None:
                if (
                    stop.wait(0.1)
                    or interrupted.is_set()
                    or time.monotonic() > deadline
                ):
                    proc.terminate()
                    try:
                        proc.wait(2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    return {
                        "status": "cancelled" if stop.is_set() else "blocked",
                        "reason_code": "native_interrupted",
                        "execution_started": "unknown",
                        "resource_isolated": True,
                        "summary": "执行已中断，待确认清理",
                    }
        if not receipt.is_file():
            raise RuntimeError("native_report_missing")
        report = json.loads(receipt.read_bytes())
        if report["selected"] != [[spec, payload.case_id]] or (
            listing and proc.returncode
        ):
            if listing:
                return {
                    "status": "declined",
                    "reason_code": "native_selection_mismatch",
                    "summary": "Playwright 发现的测试与发布清单不一致",
                    "execution_started": "no",
                    "failure_stage": "admission",
                    "browser_closed": True,
                }
            raise ValueError("native_selection_mismatch")
    if len(report["tests"]) != 1:
        raise RuntimeError("native_result_incomplete")
    result = report["tests"][0]
    result.update(
        source=source,
        exit_code=proc.returncode,
        runner_status=report["status"],
        runner_errors=report["errors"][:5],
    )
    _collect(result, output, store, payload)
    state = result["status"]
    if state == "passed" and (proc.returncode or report["status"] != "passed"):
        result["status"] = state = "interrupted"
    # No formal evidence contract in this lane. Even a green runner is not a Mino PASS.
    return {
        "status": "fail"
        if state == "failed"
        else "skipped"
        if state == "skipped"
        else "blocked",
        "reason_code": "native_" + state,
        "summary": "Playwright: " + state + " · 非正式验证",
        "execution_started": "yes",
        "browser_closed": True,
        "native_result": result,
    }
