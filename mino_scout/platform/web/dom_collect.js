// Compact current-viewport observation. DOM handles stay inside this page; no HTML is transmitted.
(options) => {
  const root=options?.root || document;
  const MAX = 320, MAX_DEPTH = 4;
  const snapshot = `dom:${Date.now()}:${Math.random().toString(36).slice(2)}`;
  function identityOf(el) {
    let key='';
    for(let p=el;p;p=p.parentElement || p.getRootNode()?.host) {
      for(const attr of ['data-row-key','data-key','data-id']) {
        const value=p.getAttribute(attr);
        if(value!==null) {key=attr+':'+value;break;}
      }
      if(key) break;
    }
    return {id:el.id || '',tag:el.tagName,type:el.getAttribute('type') || '',role:el.getAttribute('role') || '',key};
  }
  const state = { snapshot, elements: new Map(), identityOf };
  window.__minoObservation = state;
  const out = [], seen = new Set(), missing = new Set();
  const refs=new WeakMap(), collectionElements=[], scrollElements=[];
  let frameCount=0;
  let truncated = false;
  const viewport = {left: 0, top: 0, right: innerWidth, bottom: innerHeight};
  const interactive = 'input,textarea,select,button,a,[role="button"],[role="link"],[role="textbox"],[role="checkbox"],[role="radio"],[role="tab"],[role="switch"],[role="menuitem"],[contenteditable]:not([contenteditable="false"]),[role="option"],[role="treeitem"]';
  const semantic = '[role=grid],[role=treegrid],[role=list],[role=listbox],[role=menu],[role=tree],[role=row],[role=gridcell],ul,ol,table,canvas,svg,img,iframe,frame,h1,h2,h3,h4,label,p,li,dt,dd,td,th,output,[role="heading"],[role="alert"],[role="status"],[role="dialog"],[aria-live],span,div';
  const clean = (s, n=200) => String(s || '').replace(/\s+/g,' ').trim().slice(0,n);
  function rootHit(el,x,y) {
    let hit=el.ownerDocument.elementFromPoint(x,y);
    const seen=new Set();
    while(hit?.shadowRoot && !seen.has(hit)) {
      seen.add(hit);
      const inner=hit.shadowRoot.elementFromPoint(x,y);
      if(!inner || inner===hit) break;
      hit=inner;
    }
    return hit;
  }
  function add(el, offset, clip, path, cross=false) {
    if (seen.has(el)) return;
    seen.add(el);
    const doc = el.ownerDocument, win = doc.defaultView;
    const style = win.getComputedStyle(el), r = el.getBoundingClientRect();
    for (let p=el; p; p=p.parentElement || p.getRootNode()?.host) {
      const ps=win.getComputedStyle(p);
      if (p.hidden || p.getAttribute('aria-hidden')==='true' || ps.display==='none' || ['hidden','collapse'].includes(ps.visibility) || Number(ps.opacity)===0) return;
    }
    if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || Number(style.opacity) === 0 || el.hidden || el.getAttribute('aria-hidden') === 'true') return;
    let clipped={left:r.left,top:r.top,right:r.right,bottom:r.bottom};
    for(let p=el.parentElement || el.getRootNode()?.host;p;p=p.parentElement || p.getRootNode()?.host) {
      const ps=win.getComputedStyle(p),pr=p.getBoundingClientRect();
      if(['hidden','clip','scroll','auto'].includes(ps.overflowX)) {
        clipped.left=Math.max(clipped.left,pr.left);clipped.right=Math.min(clipped.right,pr.right);
      }
      if(['hidden','clip','scroll','auto'].includes(ps.overflowY)) {
        clipped.top=Math.max(clipped.top,pr.top);clipped.bottom=Math.min(clipped.bottom,pr.bottom);
      }
    }
    clipped.left=Math.max(clipped.left,clip.left-offset.x);clipped.top=Math.max(clipped.top,clip.top-offset.y);
    clipped.right=Math.min(clipped.right,clip.right-offset.x);clipped.bottom=Math.min(clipped.bottom,clip.bottom-offset.y);
    if(clipped.right<=clipped.left || clipped.bottom<=clipped.top) return;
    const bounds = [r.left+offset.x,r.top+offset.y,r.right+offset.x,r.bottom+offset.y];
    if (r.width < 2 || r.height < 2 || bounds[2]<=clip.left || bounds[0]>=clip.right || bounds[3]<=clip.top || bounds[1]>=clip.bottom) return;
    const tag = el.tagName.toLowerCase(), typ = (el.getAttribute('type') || '').toLowerCase();
    const scrollable=(el.scrollHeight>el.clientHeight+1 && ['auto','scroll'].includes(style.overflowY)) || (el.scrollWidth>el.clientWidth+1 && ['auto','scroll'].includes(style.overflowX));
    const sensitive = typ === 'password';
    const role = el.getAttribute('role') || ({button:'button',a:'link',select:'combobox',textarea:'textbox',input:typ==='checkbox'?'checkbox':typ==='radio'?'radio':'textbox',h1:'heading',h2:'heading',h3:'heading',p:'paragraph',label:'label'}[tag] || 'text');
    const editable = !cross && (tag==='textarea' || tag==='input' && !['checkbox','radio','button','submit','hidden'].includes(typ) || el.isContentEditable);
    const clickable = !cross && (['button','a','select'].includes(tag) || ['button','link','tab','menuitem','checkbox','radio','switch'].includes(role) || el.onclick != null || style.cursor==='pointer');
    const directText = Array.from(el.childNodes).filter(n=>n.nodeType===3).map(n=>n.textContent).join(' ');
    const value = sensitive ? '' : clean(el.value);
    const text = sensitive ? '' : value || clean(clickable || editable || ['heading','alert','status','label','paragraph','row','listitem','option','treeitem','gridcell'].includes(role) ? el.innerText || el.textContent : directText);
    const labels = el.labels ? Array.from(el.labels).map(l=>clean(l.innerText)).join(' ') : '';
    const described = clean((el.getAttribute('aria-labelledby')||'').split(/\s+/).map(id=>el.getRootNode().getElementById?.(id)?.textContent||'').join(' '));
    const name = clean(el.getAttribute('aria-label') || described || labels || el.getAttribute('placeholder') || el.getAttribute('title'));
    if (!text && !name && !clickable && !editable && !cross && !['canvas','svg','img','iframe','frame','table','ul','ol'].includes(tag) && !['grid','treegrid','list','listbox','tree','menu','row','listitem','option','treeitem','gridcell'].includes(role) && !scrollable) return;
    if (tag==='canvas') missing.add('opaque_canvas');
    if (out.length >= MAX) { truncated = true; return; }
    const ref = `${snapshot}:${out.length}`;
    refs.set(el,ref);
    const checkable = ['checkbox','radio','switch'].includes(role) || ['checkbox','radio'].includes(typ);
    const ariaChecked = el.getAttribute('aria-checked');
    const checked = checkable ? (ariaChecked === 'true' ? true : ariaChecked === 'false' ? false : ariaChecked !== null ? null : ['checkbox','radio'].includes(typ) ? !!el.checked : null) : null;
    const hit = rootHit(el, (Math.max(clipped.left,0)+Math.min(clipped.right,innerWidth))/2, (Math.max(clipped.top,0)+Math.min(clipped.bottom,innerHeight))/2);
    const occluded = !hit || !(hit===el || el.contains(hit));
    const enabled = !el.disabled && el.getAttribute('aria-disabled')!=='true' && !el.closest('[inert]');
    const node = {node_ref:ref,snapshot_id:snapshot,resource_id:el.id||'',text,value,sensitive,
      content_desc:name,class:typ?`${tag}:${typ}`:tag,role,clickable,editable,enabled,checkable,checked,
      checked_known:checkable && checked!==null,selected:el.getAttribute('aria-selected')==='true',
      focused:doc.activeElement===el,visible:true,attached:el.isConnected,
      in_viewport:true,occluded,receives_events:!occluded && style.pointerEvents!=='none',
      visible_bounds:[clipped.left+offset.x,clipped.top+offset.y,clipped.right+offset.x,clipped.bottom+offset.y].map(Math.round),
      readonly:!!el.readOnly,scrollable,
      business_key:clean(identityOf(el).key),
      expanded:['true','false'].includes(el.getAttribute('aria-expanded')) ? el.getAttribute('aria-expanded')==='true' : null,
      row_index:Number(el.getAttribute('aria-rowindex') || el.getAttribute('aria-posinset')) || null,bounds:bounds.map(Math.round),
      center:[Math.round((clipped.left+clipped.right)/2+offset.x),Math.round((clipped.top+clipped.bottom)/2+offset.y)],frame_path:path,cross_origin:cross};
    if (!cross) state.elements.set(ref, {el,bounds:node.bounds,tag,type:typ,name,identity:identityOf(el)});
    out.push(node);
  }
  function walk(root, depth, offset, clip, path) {
    if (depth > MAX_DEPTH) { truncated=true; missing.add('depth_limit'); return; }
    for (const selector of [interactive,semantic]) {
      if(root.nodeType===1 && root.matches(selector)) add(root,offset,clip,path);
      for (const el of root.querySelectorAll(selector)) add(el,offset,clip,path);
    }
    for (const el of [...(root.nodeType===1 ? [root]:[]), ...root.querySelectorAll('*')]) {
      const style=getComputedStyle(el);
      if(el.matches('table,ul,ol,[role=grid],[role=treegrid],[role=list],[role=listbox],[role=tree]')) collectionElements.push(el);
      if((el.scrollHeight>el.clientHeight+1 && ['auto','scroll'].includes(style.overflowY)) || (el.scrollWidth>el.clientWidth+1 && ['auto','scroll'].includes(style.overflowX))) {
        scrollElements.push(el);add(el,offset,clip,path);
      }
      if (el.shadowRoot) walk(el.shadowRoot,depth+1,offset,clip,path);
      else if(el.tagName.includes('-')) missing.add('opaque_custom_element');
      if (!['IFRAME','FRAME'].includes(el.tagName)) continue;
      // Each document is collected in its own Frame so refs and selectors share a root.
      missing.add('frame_pending');frameCount++;
    }
  }
  walk(root,0,{x:0,y:0},viewport,'');
  const collectionSelector='table,ul,ol,[role=grid],[role=treegrid],[role=list],[role=listbox],[role=tree]';
  const collections=[];
  for(const el of collectionElements) {
    if(!refs.has(el)) continue;
    if(collections.length>=80) {missing.add('collection_limit');break;}
    const rows=Array.from(el.querySelectorAll('tr,li,[role=row],[role=listitem],[role=option],[role=treeitem]')).filter(r=>r.closest(collectionSelector)===el);
    const indices=Array.from(new Set(rows.map(r=>Number(r.getAttribute('aria-rowindex') || r.getAttribute('aria-posinset'))).filter(n=>Number.isInteger(n)&&n>0))).sort((a,b)=>a-b);
    const totalAttr=el.getAttribute('aria-rowcount') || el.getAttribute('data-total-count') || rows.find(r=>r.hasAttribute('aria-setsize'))?.getAttribute('aria-setsize');
    const total=totalAttr!==null && totalAttr!==undefined && /^\d+$/.test(totalAttr) ? Number(totalAttr):null;
    const scroll=scrollElements.includes(el) || scrollElements.some(e=>e.contains(el));
    const coverageComplete=total!==null && (total===0 && rows.length===0 || indices.length===total && indices.every((n,i)=>n===i+1));
    const virtualized=el.getAttribute('data-virtualized')==='true' || total!==null && (total>rows.length || indices.some((n,i)=>n!==i+1));
    if(virtualized || scroll && !coverageComplete) missing.add('collection_coverage_incomplete');
    collections.push({node_ref:refs.get(el),snapshot_id:snapshot,total_count:total,rendered_count:rows.length,
      visible_count:rows.filter(r=>refs.has(r)).length,observed_indices:indices.slice(0,320),
      business_keys:rows.map(r=>clean(r.getAttribute('data-row-key') || r.getAttribute('data-key') || r.getAttribute('data-id'))).filter(Boolean).slice(0,320),
      coverage_complete:coverageComplete,virtualized,scrollable:scroll});
  }
  const scrollContainers=scrollElements.filter(e=>refs.has(e)).slice(0,80).map(e=>({node_ref:refs.get(e),snapshot_id:snapshot,
    scroll_top:e.scrollTop,scroll_left:e.scrollLeft,scroll_height:e.scrollHeight,scroll_width:e.scrollWidth,
    client_height:e.clientHeight,client_width:e.clientWidth}));
  if(scrollElements.filter(e=>refs.has(e)).length>80) missing.add('scroll_container_limit');
  for(const {el} of state.elements.values()) {
    const node=out.find(n=>n.node_ref===refs.get(el));
    if(!node) continue;
    const related=[];
    for(const attr of ['aria-controls','aria-owns']) {
      const ids=(el.getAttribute(attr)||'').trim().split(/\s+/).filter(Boolean);
      for(const id of ids.slice(0,16)) {
        const target=el.getRootNode().getElementById?.(id);
        related.push({relation:attr,id:clean(id),node_ref:target ? refs.get(target) || null:null,observed:!!target && refs.has(target)});
      }
    }
    if(related.length) node.related_targets=related;
  }
  // Independent scope facts: compact-tree absence is never proof of form absence.
  const credentialForms = Array.from(document.forms).filter(f =>
    f.querySelector('input[type="email"],input[type="tel"],input[type="password"],input[autocomplete="one-time-code"]') &&
    f.querySelector('button[type="submit"],input[type="submit"],button:not([type])'));
  const form = credentialForms.length === 1 ? credentialForms[0] : null;
  const fr = form?.getBoundingClientRect();
  const opaque = Array.from(document.querySelectorAll('*')).some(e =>
    e.shadowRoot || e.tagName.includes('-') || ['CANVAS','SVG','IFRAME','FRAME','IMG'].includes(e.tagName) ||
    ((!['INPUT','TEXTAREA','SELECT','BUTTON','A','LABEL'].includes(e.tagName)) &&
     (e.onclick != null || getComputedStyle(e).cursor === 'pointer')));
  const formControls = {version:1,snapshot_id:snapshot,credential_forms:credentialForms.length,
    complete:Boolean(form && fr.width>0 && fr.height>0 && fr.left>=0 && fr.top>=0 && fr.right<=innerWidth && fr.bottom<=innerHeight &&
      document.readyState==='complete' && getComputedStyle(form).visibility==='visible' &&
      Array.from(state.elements.values()).some(v => form.contains(v.el) && v.el.matches('input[type="email"],input[type="tel"],input[type="password"],input[autocomplete="one-time-code"]')) && !opaque && !truncated && missing.size===0),
    checkable_count:document.querySelectorAll('input[type="checkbox"],input[type="radio"],[role="checkbox"],[role="radio"],[role="switch"]').length};
  // A visible form/dialog is only a candidate scope. Nexus must independently
  // confirm login purpose and visual absence; these facts never imply consent.
  const isVisible = e => {
    if(e.closest('defs,clipPath,mask,pattern,symbol')) return false;
    const r=e.getBoundingClientRect();
    for (let p=e;p;p=p.parentElement) {
      const s=getComputedStyle(p);
      if (p.hidden || p.getAttribute('aria-hidden')==='true' || s.display==='none' ||
          ['hidden','collapse'].includes(s.visibility) || Number(s.opacity)===0) return false;
    }
    return r.width>1 && r.height>1;
  };
  const candidates = Array.from(document.querySelectorAll('form,[role="dialog"],dialog[open]')).filter(e =>
    isVisible(e) && Array.from(e.querySelectorAll('input,textarea')).some(n =>
      isVisible(n) && !['hidden','checkbox','radio','button','submit','file'].includes(n.type)) &&
    Array.from(e.querySelectorAll('button,[role="button"],input[type="submit"]')).some(isVisible));
  let scopes=candidates.filter(e => !candidates.some(other => other!==e && e.contains(other)));
  let scopeKind='semantic';
  if (scopes.length===0) {
    // Custom dialogs often have neither <form> nor ARIA role. Use the outer
    // bounded container, not an input's nearest wrapper (terms may be siblings).
    // Geometry only nominates a scope; the independent image observer must
    // confirm exactly one complete login form before absence can be accepted.
    const anchors=Array.from(document.querySelectorAll('input[type="email"],input[type="tel"],input[type="password"],input[autocomplete="email"],input[autocomplete="username"],input[autocomplete="one-time-code"]')).filter(isVisible);
    const custom=new Set();
    for (const anchor of anchors) {
      let selected=null;
      for (let e=anchor.parentElement;e && !['MAIN','BODY','HTML'].includes(e.tagName);e=e.parentElement) {
        const r=e.getBoundingClientRect();
        if (isVisible(e) && r.width*r.height<innerWidth*innerHeight*0.95 &&
            r.left>=0 && r.top>=0 && r.right<=innerWidth && r.bottom<=innerHeight &&
            Array.from(e.querySelectorAll('button,[role="button"],input[type="submit"]')).some(isVisible)) selected=e;
      }
      if(selected) custom.add(selected);
    }
    scopes=Array.from(custom).filter(e => !Array.from(custom).some(other => other!==e && other.contains(e)));
    scopeKind='custom_bounded';
  }
  const scope=scopes.length===1?scopes[0]:null, sr=scope?.getBoundingClientRect();
  const descendants=scope?Array.from(scope.querySelectorAll('*')).filter(isVisible):[];
  const full = e => {const r=e.getBoundingClientRect();return r.left>=0 && r.top>=0 &&
    r.right<=innerWidth && r.bottom<=innerHeight && r.left>=sr.left-1 && r.top>=sr.top-1 &&
    r.right<=sr.right+1 && r.bottom<=sr.bottom+1 &&
    (!['auto','scroll'].includes(getComputedStyle(e).overflowX) || e.scrollWidth<=e.clientWidth+1) &&
    (!['auto','scroll'].includes(getComputedStyle(e).overflowY) || e.scrollHeight<=e.clientHeight+1);};
  const occluded=scope && [0.1,0.5,0.9].some(x => [0.1,0.5,0.9].some(y => {
    const top=document.elementFromPoint(sr.left+sr.width*x,sr.top+sr.height*y);
    return !top || !(top===scope || scope.contains(top));
  }));
  const incomplete=[];
  if(!scope) incomplete.push('scope_not_unique');
  if(document.readyState!=='complete') incomplete.push('document_not_ready');
  if(scope && (!full(scope) || !descendants.every(full))) incomplete.push('scope_clipped');
  if(occluded) incomplete.push('scope_occluded');
  if(truncated || missing.size) incomplete.push('observation_incomplete');
  if(descendants.some(e => e.shadowRoot || e.tagName.includes('-') || ['IFRAME','FRAME','CANVAS'].includes(e.tagName))) incomplete.push('scope_opaque');
  const loginScope={version:1,snapshot_id:snapshot,candidate_count:scopes.length,scope_kind:scopeKind,incomplete_reasons:incomplete,
    bounds:sr?[sr.left,sr.top,sr.right,sr.bottom].map(Math.round):[],
    complete:incomplete.length===0,
    checkable_count:scope?scope.querySelectorAll('input[type="checkbox"],input[type="radio"],[role="checkbox"],[role="radio"],[role="switch"],[aria-checked]').length:0};
  if(root!==document) {
    formControls.complete=false;
    loginScope.complete=false;
    loginScope.incomplete_reasons.push('scoped_observation');
  }
  return {nodes:out,observation:{version:1,snapshot_id:snapshot,scope:root===document ? 'viewport':'element',truncated,frame_count:frameCount,collections,scroll_containers:scrollContainers,
    missing:Array.from(missing),node_count:out.length,node_limit:MAX,source:'playwright',viewport_wh:[innerWidth,innerHeight],form_controls:formControls,login_scope:loginScope}};
}
