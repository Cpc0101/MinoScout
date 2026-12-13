"""Explicit editor adapters: keyboard writes, model reads, no DOM model mutation."""
from __future__ import annotations

import hashlib
from typing import Any

from mino_scout.platform.web.native_components import _Operation
from mino_scout.runtime.script_contract import ScriptHalt


_RESOLVE = """(root, params) => {
    const {kind,ref}=params;
    let editor=null;
    if(kind==='codemirror6' || kind==='prosemirror') {
        editor=ref.split('.').reduce((v,k)=>v?.[k],window);
        const node=kind==='codemirror6' ? editor?.dom : editor?.dom;
        if(!node || !(node===root || root.contains(node))) throw new Error('adapter_unavailable');
        if(!editor.state?.doc || typeof editor.focus!=='function') throw new Error('editor_model_missing');
    } else if(kind==='monaco') {
        if(!window.monaco?.editor?.getEditors) throw new Error('adapter_unavailable');
        const editors=window.monaco.editor.getEditors().filter(e=>{
            const node=e.getDomNode();return node && (node===root || root.contains(node));
        });
        if(editors.length!==1) throw new Error('editor_not_unique');
        editor=editors[0];
        if(!editor.getModel()) throw new Error('editor_model_missing');
    } else if(kind==='codemirror5') {
        const nodes=[...(root.matches('.CodeMirror') ? [root]:[]),...root.querySelectorAll('.CodeMirror')];
        const editors=nodes.map(e=>e.CodeMirror).filter(Boolean);
        if(editors.length!==1) throw new Error('editor_not_unique');
        editor=editors[0];
    } else if(kind==='contenteditable') {
        const nodes=[...(root.isContentEditable ? [root]:[]),...root.querySelectorAll('[contenteditable]')].filter(e=>e.isContentEditable);
        if(nodes.length!==1) throw new Error('editor_not_unique');
        editor=nodes[0];
    } else throw new Error('adapter_unsupported');
    return {root,editor,kind,ref,model:kind==='monaco' ? editor.getModel():null};
}"""
_READ = r"""h => {
    if(!h.root.isConnected) throw new Error('editor_detached');
    if(h.kind==='monaco') {
        const model=h.editor.getModel();
        if(!model || model.isDisposed()) throw new Error('editor_model_missing');
        if(model!==h.model) throw new Error('editor_model_changed');
        const node=h.editor.getDomNode();
        if(!node?.isConnected || !(node===h.root || h.root.contains(node))) throw new Error('editor_detached');
        if(!window.monaco.editor.getEditors().includes(h.editor)) throw new Error('editor_model_changed');
        return {value:model.getValue(),model_id:String(model.uri),readonly:!!h.editor.getOption(window.monaco.editor.EditorOption.readOnly)};
    }
    if(h.kind==='codemirror6' || h.kind==='prosemirror') {
        if(h.ref.split('.').reduce((v,k)=>v?.[k],window)!==h.editor) throw new Error('editor_model_changed');
        if(!h.editor.dom.isConnected || !(h.editor.dom===h.root || h.root.contains(h.editor.dom)) || h.editor.destroyed || h.editor.isDestroyed) throw new Error('editor_detached');
        const value=h.kind==='codemirror6' ? h.editor.state.doc.toString() : h.editor.state.doc.textBetween(0,h.editor.state.doc.content.size,'\n');
        return {value,model_id:null,readonly:h.kind==='codemirror6' ? !!h.editor.state.readOnly || !h.editor.contentDOM.isContentEditable : !h.editor.editable};
    }
    if(h.kind==='codemirror5') {
        const node=h.editor.getWrapperElement();
        if(!node?.isConnected || !(node===h.root || h.root.contains(node))) throw new Error('editor_detached');
        if(node.CodeMirror!==h.editor) throw new Error('editor_model_changed');
        return {value:h.editor.getValue(),model_id:null,readonly:!!h.editor.getOption('readOnly')};
    }
    if(!h.editor.isConnected || !(h.editor===h.root || h.root.contains(h.editor))) throw new Error('editor_detached');
    return {value:h.editor.innerText || '',model_id:null,readonly:!h.editor.isContentEditable || h.editor.getAttribute('aria-readonly')==='true'};
}"""


def edit_editor(app: Any, *, scope_css: str, text: str, adapter: str,
                frame: Any = None, timeout_ms: int = 10000, editor_ref: str = "") -> Any:
    from mino_scout.platform.web.playwright_context import resolve_locator_scope
    from mino_scout.runtime.script_contract import ScriptAbort, _frame_chain

    if app._platform != "web" or adapter not in {"monaco","codemirror5","codemirror6","prosemirror","contenteditable"}:
        raise ScriptAbort("不支持的编辑器适配", reason_code="editor_adapter_unavailable", status="blocked")
    if not isinstance(scope_css,str) or not scope_css or not isinstance(text,str) or len(text)>100000:
        raise ScriptAbort("编辑器需要明确作用域和最多 100000 字的文本",reason_code="data_binding_invalid",status="blocked")
    if type(timeout_ms) is not int or not 1000<=timeout_ms<=120000:
        raise ScriptAbort("编辑器超时必须为 1000..120000 毫秒",reason_code="data_binding_invalid",status="blocked")
    import re
    if adapter in {"codemirror6","prosemirror"} and (not isinstance(editor_ref,str) or
        not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*",editor_ref) or
        any(part in {"__proto__","prototype","constructor"} for part in editor_ref.split('.'))):
        raise ScriptAbort("编辑器需要显式、安全的全局 view 引用",reason_code="data_binding_invalid",status="blocked")
    from mino_scout.runtime.secret_redaction import remember
    remember(text)
    params={"scope_css":scope_css,"frame_path":_frame_chain(frame)}
    op = _Operation(app, "input_text", {**params,"text":text,"editor_adapter":adapter}, timeout_ms)
    page = op.page
    handle = None
    try:
        scope=resolve_locator_scope(page,params)
        scope.wait_for(state="visible",timeout=op.remaining_ms())
        handle=scope.evaluate_handle(_RESOLVE,{"kind":adapter,"ref":editor_ref})
        before=handle.evaluate(_READ)
        if before["readonly"]:
            raise ScriptAbort("编辑器只读",reason_code="preflight_failed",status="blocked")
        op.write()
        if adapter=='contenteditable':
            element_handle=handle.evaluate_handle("h=>h.editor")
            try:
                element=element_handle.as_element()
                element.fill(text,timeout=op.remaining_ms())
            finally:
                element_handle.dispose()
        else:
            handle.evaluate("h=>h.editor.focus()")
            op.write()
            page.keyboard.press("ControlOrMeta+A")
            op.write()
            page.keyboard.press("Backspace")
            for index,line in enumerate(text.replace('\r\n','\n').split('\n')):
                op.write()
                if index:
                    page.keyboard.press("Enter")
                if line:
                    op.write()
                    page.keyboard.insert_text(line)
        wanted=text.replace('\r\n','\n')
        while True:
            op.guard()
            after=handle.evaluate(_READ)
            if after["model_id"]!=before["model_id"]:
                raise ScriptAbort("输入期间编辑器模型被替换",reason_code="editor_model_changed",status="blocked")
            actual=after["value"].replace('\r\n','\n')
            if actual==wanted:
                break
            if op.remaining_ms() <= 50:
                raise ScriptAbort("编辑器模型未接受预期文本",reason_code="editor_model_mismatch",status="blocked")
            page.wait_for_timeout(min(50, op.remaining_ms()))
        data={"adapter":adapter,"model_matches":True,"value_length":len(after["value"]),
              "value_sha256":hashlib.sha256(after["value"].encode()).hexdigest(),"model_id":after["model_id"],
              "saved_verified":False,"execution":{"execution_started":"yes","phase":"completed"}}
        return op.finish(data, "编辑器输入已由模型回读确认")
    except (Exception, ScriptHalt) as exc:
        if not isinstance(exc, (ScriptAbort, ScriptHalt)):
            reason = "editor_adapter_unavailable" if not op.writing else "write_outcome_unknown"
            for code in ("editor_model_changed", "editor_detached"):
                if code in str(exc):
                    reason = code
                    break
            exc = ScriptAbort("编辑器操作未完成", reason_code=reason, status="blocked")
        op.fail(exc)
    finally:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass
