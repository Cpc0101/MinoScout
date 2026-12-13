"""Native browser events and HTML media through the leased Scout page."""
from __future__ import annotations

import base64
import hashlib
import math
import mimetypes
import os
import stat
from pathlib import Path
import time
import uuid
from typing import Any

from mino_scout.runtime.script_contract import ScriptHalt


class _Operation:
    def __init__(self, app: Any, capability: str, params: dict[str, Any], timeout_ms: int):
        from mino_scout.platform.web.playwright_hub import get_hub
        from mino_scout.runtime.script_contract import ScriptAbort
        if app._platform != "web" or type(timeout_ms) is not int or not 1000 <= timeout_ms <= 120000:
            raise ScriptAbort("Web 组件需要有效平台和 1000..120000 毫秒超时", reason_code="data_binding_invalid", status="blocked")
        app._guard()
        app._require_channel()
        self.app, self.capability = app, capability
        self.identity = dict(run_id=app.run_id, actor=app._actor, context_id=app._context_id, page_id=app._page_id)
        self.hub = get_hub()
        self.page = self.hub.current_page(app._sn, **self.identity)
        if self.page is None:
            raise ScriptAbort("缺少 Chromium 会话", reason_code="channel_missing", status="blocked")
        self.started = time.monotonic()
        self.deadline = self.started + timeout_ms/1000
        self.writing = False
        app._begin_action(capability, params)

    def write(self) -> None:
        from mino_scout.runtime.script_contract import ScriptAbort
        self.guard()
        self.app._guard_write_connection()
        if self.hub.current_page(self.app._sn,**self.identity) is not self.page:
            raise ScriptAbort("组件 Page 租约身份已变化",reason_code="component_page_changed",status="blocked")
        self.writing = True
        self.app.touched = True

    def guard(self) -> None:
        from mino_scout.runtime.script_contract import ScriptAbort
        self.app._guard()
        if self.hub.current_page(self.app._sn, **self.identity) is not self.page:
            raise ScriptAbort("组件 Page 租约身份已变化", reason_code="component_page_changed", status="blocked")
        if time.monotonic() >= self.deadline:
            raise ScriptAbort("Web 组件等待超时", reason_code="component_timeout", status="blocked")

    def remaining_ms(self) -> int:
        self.guard()
        return max(1, int((self.deadline - time.monotonic()) * 1000))

    def finish(self, data: dict[str, Any], summary: str, *, image: Any = None, expected_page: Any = None) -> Any:
        from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
        self.app._guard()
        if self.hub.current_page(self.app._sn, **self.identity) is not (expected_page if expected_page is not None else self.page):
            raise ScriptAbort("组件结果的 Page 身份已变化", reason_code="component_page_changed", status="blocked")
        if time.monotonic() >= self.deadline:
            raise ScriptAbort("组件结果超过操作期限", reason_code="component_timeout", status="blocked")
        self.app._observation_id, self.app._artifact_id = "obs_"+uuid.uuid4().hex, ""
        result = ActionResult(ok=True, status="pass", summary=summary, data={**data,
            "execution":{"execution_started":"yes" if self.writing else "no", "phase":"completed"}})
        body = self.app._report(self.capability, result, "playwright", int((time.monotonic()-self.started)*1000),
                         image=image, extra={"observation_id":self.app._observation_id})
        self.app._artifact_id = str((body or {}).get("artifact_id") or "")
        return result

    def fail(self, exc: BaseException, *, image: Any = None) -> None:
        from mino_scout.runtime.script_contract import ActionResult, ScriptAbort
        reason = getattr(exc, "reason_code", None) or ("write_outcome_unknown" if self.writing else "preflight_failed")
        data: dict[str, Any] = {**(exc.details if isinstance(exc, ScriptAbort) else {}), "reason_code": reason,
            "execution": {"execution_started": "unknown" if self.writing else "no",
                          "phase": "executor" if self.writing else "preflight"}}
        if self.writing:
            data["execution_control"] = {"stop_run": True, "reason_code": reason,
                "resource_isolated": False, "write_blocked": True,
                "isolation_scope": "case_write_latch", "stop_confirmed": False}
        error = ScriptAbort("Web 组件操作未完成", reason_code=reason, status="blocked", details=data)
        # The write latch precedes record I/O, which can itself fail.
        if self.writing:
            self.app.case._latched_error = self.app.case._latched_error or error
        try:
            body = self.app._report(self.capability, ActionResult(ok=False, status="blocked",
                summary=str(error), data=data), "playwright",
                int((time.monotonic()-self.started)*1000), image=image)
            self.app._artifact_id = str((body or {}).get("artifact_id") or "")
            if self.app._artifact_id:
                error.details["artifact_id"] = self.app._artifact_id
        except Exception:
            error.details["report_failed"] = True
        if isinstance(exc, ScriptHalt):
            raise exc
        raise error from exc


def _remove_listener(page: Any, event: str, handler: Any, *, strict: bool = False,
                     operation: Any = None) -> None:
    try:
        page.remove_listener(event, handler)
    except Exception:
        # A live failed listener must not keep responding after its action returns.
        try:
            if operation is not None:
                operation.hub.close_case(operation.app._sn, **operation.identity)
            elif not page.is_closed():
                page.close()
        except Exception:
            pass
        if strict:
            from mino_scout.runtime.script_contract import ScriptAbort
            raise ScriptAbort("组件事件监听清理失败", reason_code="component_listener_cleanup_failed", status="blocked") from None


def _locator(operation: _Operation, css: str, frame: Any) -> Any:
    from mino_scout.platform.web.playwright_context import resolve_locator_scope
    from mino_scout.runtime.script_contract import ScriptAbort, _frame_chain
    if not isinstance(css,str) or not css.strip():
        raise ScriptAbort("缺少组件 CSS 定位",reason_code="locator_invalid",status="blocked")
    scope = resolve_locator_scope(operation.page, {"frame_path":_frame_chain(frame)})
    loc = scope.locator(css)
    if int(loc.count()) != 1:
        raise ScriptAbort("组件缺失或不唯一",reason_code="locator_ambiguous",status="blocked")
    return loc


def tap_dialog(app: Any, *, css: str, expected_message: str, dialog_type: str = "confirm",
               accept: bool = True, prompt_text: str = "", frame: Any = None, timeout_ms: int = 10000) -> Any:
    from mino_scout.runtime.script_contract import ScriptAbort
    from mino_scout.runtime.secret_redaction import remember
    if dialog_type not in {"alert","confirm","prompt"} or type(accept) is not bool or not isinstance(expected_message,str):
        raise ScriptAbort("无效对话框契约",reason_code="data_binding_invalid",status="blocked")
    if not isinstance(prompt_text,str) or len(prompt_text)>100000 or prompt_text and (dialog_type!="prompt" or not accept):
        raise ScriptAbort("prompt_text 仅用于接受 prompt",reason_code="data_binding_invalid",status="blocked")
    remember(prompt_text)
    op = _Operation(app,"tap_element",{"css":css,"dialog_type":dialog_type,
        "expected_message_sha256":hashlib.sha256(expected_message.encode()).hexdigest()},timeout_ms)
    events: list[dict[str, Any]] = []
    callback_errors: list[BaseException] = []

    def handler(dialog: Any) -> None:
        try:
            matched = not events and dialog.type == dialog_type and dialog.message == expected_message
            event = {"type":dialog.type,"message_sha256":hashlib.sha256(dialog.message.encode()).hexdigest(),
                     "matched":matched,"response":"accept" if matched and accept else "dismiss"}
            events.append(event)
            op.write()
            if matched and accept:
                dialog.accept(prompt_text=prompt_text if dialog_type=="prompt" else "")
            else:
                # Cancel mismatching dialogs rather than accepting unknown prompts.
                dialog.dismiss()
        except (Exception, ScriptHalt) as exc:
            callback_errors.append(exc)
            # Closing only the owned lease releases an unresolved modal without answering it.
            try:
                op.hub.close_case(app._sn, **op.identity)
            except Exception:
                pass

    attached = False
    try:
        loc = _locator(op,css,frame)
        loc.click(trial=True,timeout=op.remaining_ms())
        op.page.on("dialog",handler)
        attached = True
        op.write()
        loc.click(timeout=op.remaining_ms())
        while not events and not callback_errors:
            op.guard()
            op.page.wait_for_timeout(25)
        if callback_errors:
            raise callback_errors[0]
        quiet_until=min(op.deadline,time.monotonic()+.1)
        while time.monotonic()<quiet_until:
            op.guard()
            op.page.wait_for_timeout(20)
        if callback_errors:
            raise callback_errors[0]
        if len(events)!=1 or not events[0]["matched"]:
            raise ScriptAbort("对话框类型、文案或数量不符合契约",reason_code="dialog_contract_mismatch",status="blocked",details={"dialogs":events})
        _remove_listener(op.page, "dialog", handler, strict=True, operation=op)
        attached = False
        return op.finish({"dialog":events[0],"prompt_length":len(prompt_text),"business_verified":False},"网页对话框已按契约处理")
    except (Exception, ScriptHalt) as exc:
        op.fail(callback_errors[0] if callback_errors else exc)
    finally:
        if attached:
            _remove_listener(op.page,"dialog",handler,operation=op)


def open_popup(app: Any, *, css: str, expected_url: str = "", activate: bool = True,
               frame: Any = None, timeout_ms: int = 10000) -> Any:
    from mino_scout.runtime.script_contract import ScriptAbort
    if type(activate) is not bool or not isinstance(expected_url,str):
        raise ScriptAbort("无效弹出窗口契约",reason_code="data_binding_invalid",status="blocked")
    op = _Operation(app,"open_tab",{"css":css,"activate":activate},timeout_ms)
    popups: list[Any] = []
    attached = False
    def handler(page: Any) -> None:
        popups.append(page)
    try:
        loc = _locator(op,css,frame)
        loc.click(trial=True,timeout=op.remaining_ms())
        op.page.on("popup",handler)
        attached = True
        op.write()
        loc.click(timeout=op.remaining_ms())
        while not popups:
            op.guard()
            op.page.wait_for_timeout(25)
        popup=popups[0]
        if not expected_url:
            popup.wait_for_load_state("domcontentloaded",timeout=max(1,int((op.deadline-time.monotonic())*1000)))
        while expected_url and popup.url!=expected_url:
            op.guard()
            if popup.is_closed():
                raise ScriptAbort("弹出窗口已关闭",reason_code="popup_closed",status="blocked")
            popup.wait_for_timeout(25)
        quiet_until = min(op.deadline, time.monotonic() + .1)
        while time.monotonic() < quiet_until:
            op.guard()
            op.page.wait_for_timeout(20)
        if len(popups)!=1 or popup.is_closed():
            raise ScriptAbort("弹出窗口数量异常或已关闭",reason_code="popup_contract_mismatch",status="blocked")
        _remove_listener(op.page, "popup", handler, strict=True, operation=op)
        attached = False
        if activate:
            op.write()
            selected=op.hub.switch_tab(app._sn,**op.identity,target_page=popup)
            if selected is not popup:
                raise ScriptAbort("弹出窗口身份不一致",reason_code="popup_identity_mismatch",status="blocked")
        return op.finish({"popup_url_sha256":hashlib.sha256(popup.url.encode()).hexdigest(),
                          "url_matched":popup.url==expected_url if expected_url else None,"activated":activate},"弹出窗口已捕获并绑定", expected_page=popup if activate else op.page)
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)
    finally:
        if attached:
            _remove_listener(op.page,"popup",handler,operation=op)


def drop_files(app: Any, *, css: str, paths: list[str], frame: Any = None, timeout_ms: int = 10000) -> Any:
    from mino_scout.runtime.script_contract import ScriptAbort
    if not isinstance(paths,list) or not 1<=len(paths)<=20 or any(not isinstance(p,str) or not p for p in paths):
        raise ScriptAbort("拖放需要 1..20 个明确文件路径",reason_code="data_binding_invalid",status="blocked")
    app.case._require_web_capability("file_upload")
    op = _Operation(app,"upload_file",{"css":css,"file_count":len(paths)},timeout_ms)
    handle=None
    try:
        payload=[]
        metadata=[]
        total=0
        for value in paths:
            path=Path(value)
            op.guard()
            fd=os.open(path,os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd,"rb") as stream:
                info=os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise ScriptAbort("拖放只接受普通文件",reason_code="data_binding_invalid",status="blocked")
                content=stream.read(20*1024*1024-total+1)
            total+=len(content)
            if total>20*1024*1024:
                raise ScriptAbort("拖放文件总量超过 20 MiB",reason_code="data_binding_invalid",status="blocked")
            mime=mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            payload.append({"name":path.name,"mime":mime,"base64":base64.b64encode(content).decode("ascii")})
            metadata.append({"name":path.name,"size":len(content),"sha256":hashlib.sha256(content).hexdigest()})
        loc=_locator(op,css,frame)
        loc.click(trial=True,timeout=op.remaining_ms())
        handle=loc.evaluate_handle("""(e,files) => {
            const transfer=new DataTransfer();
            for(const f of files) {
                const raw=atob(f.base64),bytes=Uint8Array.from(raw,c=>c.charCodeAt(0));
                transfer.items.add(new File([bytes],f.name,{type:f.mime}));
            }
            return transfer;
        }""",payload)
        for event in ("dragenter","dragover","drop","dragleave"):
            op.guard()
            op.write()
            loc.dispatch_event(event,{"dataTransfer":handle},timeout=op.remaining_ms())
        return op.finish({"files":metadata,"event_delivery":"synthetic_drag_events",
                          "upload_verified":False},"文件拖放事件已发送")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)
    finally:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass


_MEDIA = """e => {
    if(!(e instanceof HTMLMediaElement)) throw new Error('not_media_element');
    if(!e.isConnected) throw new Error('media_detached');
    const finite=n=>Number.isFinite(n)?n:null;
    const cues=[];
    for(let i=0;i<Math.min(e.textTracks.length,32) && cues.length<128;i++) {
        const active=e.textTracks[i].activeCues;
        for(let j=0;j<Math.min(active?.length || 0,128) && cues.length<128;j++) {
            const c=active[j];cues.push({start:c.startTime,end:c.endTime,text:(c.text || '').slice(0,2000)});
        }
    }
    return {tag:e.tagName.toLowerCase(),paused:e.paused,ended:e.ended,seeking:e.seeking,
        current_time:finite(e.currentTime),duration:finite(e.duration),ready_state:e.readyState,
        network_state:e.networkState,error_code:e.error?.code || null,muted:e.muted,volume:e.volume,
        playback_rate:e.playbackRate,video_width:e.videoWidth || 0,video_height:e.videoHeight || 0,
        buffered:Array.from({length:Math.min(e.buffered.length,256)},(_,i)=>[e.buffered.start(i),e.buffered.end(i)]),
        cues};
}"""


def observe_media(app: Any, *, css: str, frame: Any = None) -> Any:
    op = _Operation(app,"hierarchy",{"css":css},10000)
    try:
        data=_locator(op,css,frame).evaluate(_MEDIA)
        return op.finish(data,"已读取媒体播放状态")
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)


def control_media(app: Any, *, css: str, action: str, position: float | None = None,
                  frame: Any = None, timeout_ms: int = 10000) -> Any:
    from mino_scout.runtime.script_contract import ScriptAbort
    if action not in {"play","pause","seek"} or action=="seek" and (type(position) not in {int,float} or not math.isfinite(position) or position<0):
        raise ScriptAbort("无效媒体操作",reason_code="data_binding_invalid",status="blocked")
    if action!="seek" and position is not None:
        raise ScriptAbort("position 仅用于 seek",reason_code="data_binding_invalid",status="blocked")
    op=_Operation(app,"tap_element",{"css":css,"media_action":action,"position":position},timeout_ms)
    try:
        loc=_locator(op,css,frame)
        before=loc.evaluate(_MEDIA)
        if action=="seek" and (before["duration"] is None or position>before["duration"]):
            raise ScriptAbort("媒体时长未知或目标时间越界",reason_code="preflight_failed",status="blocked")
        op.write()
        loc.evaluate("""async (e,p)=>{
            if(p.action==='play') {
                let timer;
                try {await Promise.race([e.play(),new Promise((_,reject)=>{
                    timer=setTimeout(()=>reject(new Error('media_play_timeout')),p.timeout);
                })]);} finally {clearTimeout(timer);}
            }
            else if(p.action==='pause') e.pause();
            else e.currentTime=p.position;
        }""",{"action":action,"position":position,"timeout":max(1,int((op.deadline-time.monotonic())*1000))})
        while True:
            op.guard()
            data=loc.evaluate(_MEDIA)
            matched=action=="play" and not data["paused"] or action=="pause" and data["paused"] or action=="seek" and not data["seeking"] and data["current_time"] is not None and abs(data["current_time"]-position)<.15
            if data["error_code"]:
                raise ScriptAbort("媒体播放出现错误",reason_code="media_error",status="blocked")
            if matched:
                return op.finish({**data,"action":action,"content_verified":False},"媒体状态已回读确认")
            op.page.wait_for_timeout(25)
    except (Exception, ScriptHalt) as exc:
        op.fail(exc)
