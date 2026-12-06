/* Silence only BrowserSkill-owned task windows. Native sendCommand is passed in explicitly to avoid recursion. */
(() => {
  let manager;
  const installed = new Set();
  const taskTabs = new Map();
  const lineage = id => {const item=taskTabs.get(id);return item&&manager?.findByWindowId(item.windowId)?item:undefined;};
  const owned = tab => Boolean(tab && (manager?.findByWindowId(tab.windowId) || lineage(tab.id)?.descendant));
  // A popup is a new Chrome target, so a tab mute or Page new-document script
  // on its opener does not protect it. Apply the browser's sandbox directive
  // before the response can execute. No allow-popups token is granted.
  const popupPolicy = 'sandbox allow-scripts allow-same-origin allow-forms allow-downloads allow-modals allow-pointer-lock allow-presentation allow-top-navigation-by-user-activation';
  // An existing site feature directive can take precedence over appended policy.
  // This supplements the new-document realm fence below; it does not replace it.
  const capturePolicy = 'microphone=(), camera=(), display-capture=()';
  const ruleWork = new Map();
  const canonical = value => JSON.stringify(value, (_, item) => item && typeof item === 'object' && !Array.isArray(item)
    ? Object.fromEntries(Object.keys(item).sort().map(key => [key,item[key]])) : item);
  const ruleFor = id => ({id,priority:10000,
    action:{type:'modifyHeaders',responseHeaders:[
      {header:'content-security-policy',operation:'append',value:popupPolicy},
      {header:'permissions-policy',operation:'append',value:capturePolicy}]},
    condition:{tabIds:[id],resourceTypes:['main_frame','sub_frame']}});
  const protectNavigation = async id => {
    const api=chrome.declarativeNetRequest;
    if(!api || !Number.isInteger(id) || id<=0)throw Error('OWNED_POPUP_BOUNDARY_UNAVAILABLE');
    const previous=ruleWork.get(id)||Promise.resolve();
    const pending=previous.catch(()=>{}).then(async()=>{
      const expected=ruleFor(id),before=(await api.getSessionRules()).find(rule=>rule.id===id);
      const legacy={...expected,action:{...expected.action,responseHeaders:expected.action.responseHeaders.slice(0,1)}};
      if(before && canonical(before)!==canonical(expected) && canonical(before)!==canonical(legacy))throw Error('OWNED_POPUP_RULE_COLLISION');
      if(!before || canonical(before)!==canonical(expected))await api.updateSessionRules({...(before?{removeRuleIds:[id]}:{}),addRules:[expected]});
      const actual=(await api.getSessionRules()).find(rule=>rule.id===id);
      if(canonical(actual)!==canonical(expected))throw Error('OWNED_POPUP_BOUNDARY_NOT_VERIFIED');
    });
    ruleWork.set(id,pending);
    try{await pending;}finally{if(ruleWork.get(id)===pending)ruleWork.delete(id);}
  };
  const quietTab = async id => {
    const before = await chrome.tabs.get(id);
    if (!owned(before)) return false;
    if(manager.findByWindowId(before.windowId))taskTabs.set(id,{windowId:before.windowId,descendant:false});
    if (!before.mutedInfo?.muted) await chrome.tabs.update(id, {muted:true});
    const after = await chrome.tabs.get(id);
    if (!owned(after) || !after.mutedInfo?.muted) throw Error('OWNED_TAB_SILENCE_NOT_VERIFIED');
    await protectNavigation(id);
    return true;
  };
  globalThis.__bskQuietWindow = async windowId => {
    if(!manager?.findByWindowId(windowId))throw Error('OWNED_WINDOW_NOT_VERIFIED');
    const tabs = await chrome.tabs.query({windowId});
    await Promise.all(tabs.map(async tab=>{if(!await quietTab(tab.id))throw Error('OWNED_WINDOW_NOT_VERIFIED');}));
    const actual = await chrome.tabs.query({windowId});
    if(actual.some(tab=>!tab.mutedInfo?.muted))throw Error('OWNED_WINDOW_SILENCE_NOT_VERIFIED');
  };
  globalThis.__bskInstallQuietGuard = value => {
    manager=value;
    const quiet=(id,windowId)=>{if(manager.findByWindowId(windowId)||lineage(id)?.descendant)void quietTab(id).catch(()=>{});};
    chrome.tabs.onCreated.addListener(tab=>{
      // Track an owned opener's descendant even when window.open asks for a
      // separate window. Never mute unrelated tabs in that new window.
      const parent=lineage(tab.openerTabId);
      if(parent)taskTabs.set(tab.id,{windowId:parent.windowId,descendant:true});
      quiet(tab.id,tab.windowId);
    });
    chrome.tabs.onAttached.addListener((id,info)=>{
      if(!manager.findByWindowId(info.newWindowId)&&!lineage(id)?.descendant)taskTabs.delete(id);
      quiet(id,info.newWindowId);
    });
    chrome.tabs.onUpdated.addListener((id,change,tab)=>{if(change.status||change.audible||change.mutedInfo)quiet(id,tab.windowId);});
    chrome.tabs.onRemoved.addListener(id=>{
      taskTabs.delete(id);installed.delete(id);
      void (async()=>{
        await ruleWork.get(id)?.catch(()=>{});
        const api=chrome.declarativeNetRequest;if(!api)return;
        const actual=(await api.getSessionRules()).find(rule=>rule.id===id);
        const expected=ruleFor(id),legacy={...expected,action:{...expected.action,responseHeaders:expected.action.responseHeaders.slice(0,1)}};
        if(actual && (canonical(actual)===canonical(expected)||canonical(actual)===canonical(legacy)))await api.updateSessionRules({removeRuleIds:[id]});
      })().catch(()=>{});
    });
    chrome.debugger.onDetach.addListener(debuggee=>installed.delete(debuggee.tabId));
    chrome.webNavigation?.onCreatedNavigationTarget?.addListener(event=>{
      const parent=lineage(event.sourceTabId);
      if(parent){taskTabs.set(event.tabId,{windowId:parent.windowId,descendant:true});void quietTab(event.tabId).catch(()=>{});}
    });
    chrome.webNavigation?.onCommitted?.addListener(event=>{
      // Keep the document guard across a human handoff or debugger lifecycle.
      // The pre-navigation CSP/owned-tab mute remains the admission boundary;
      // this event is additional protection, not proof of process isolation.
      if(!lineage(event.tabId)||!chrome.scripting?.executeScript)return;
      void chrome.tabs.get(event.tabId).then(tab=>{
        if(!owned(tab))return;
        return chrome.scripting.executeScript({target:{tabId:event.tabId,frameIds:[event.frameId]},
          world:'MAIN',injectImmediately:true,func:silenceDocument});
      }).catch(()=>{});
    });
    for(const session of manager.list())void globalThis.__bskQuietWindow(session.agentWindowId).catch(()=>{});
  };
  globalThis.__bskCreateQuietTab = async options => {
    if(!manager)throw Error('OWNED_SILENCE_MANAGER_UNAVAILABLE');
    if(!manager.findByWindowId(options.windowId))return chrome.tabs.create(options);
    const {url,...rest}=options;
    const tab=await chrome.tabs.create({...rest,url:'about:blank'});
    try{
      if(!await quietTab(tab.id))throw Error('OWNED_TAB_SILENCE_NOT_VERIFIED');
      return url ? await chrome.tabs.update(tab.id,{url}) : tab;
    }catch(error){await chrome.tabs.remove(tab.id).catch(()=>{});throw error;}
  };
  function silenceDocument(){
    // Also fence non-HTTP/blank documents and already protected pre-upgrade realms.
    // Blocking capture must never cancel or reconfigure another tab's devices.
    if(!globalThis.__opencodeNoCaptureTaskDocument){
      const denied=()=>new DOMException('Capture disabled in BrowserSkill-owned task documents.','NotAllowedError');
      if(globalThis.MediaDevices)for(const method of ['getUserMedia','getDisplayMedia']){
        if(typeof MediaDevices.prototype[method]==='function')Object.defineProperty(MediaDevices.prototype,method,
          {value:function(){return Promise.reject(denied());},writable:false,configurable:false});
      }
      if(globalThis.navigator)for(const method of ['getUserMedia','webkitGetUserMedia','mozGetUserMedia']){
        if(typeof navigator[method]==='function')Object.defineProperty(navigator,method,
          {value:function(_constraints,_success,failure){Promise.resolve().then(()=>failure?.(denied()));},writable:false,configurable:false});
      }
      Object.defineProperty(globalThis,'__opencodeNoCaptureTaskDocument',{value:true});
    }
    if(globalThis.__opencodeSilentTaskDocument)return;
    Object.defineProperty(globalThis,'__opencodeSilentTaskDocument',{value:true});
    // The ordinary user Chrome has no process-level speech-dispatcher fence.
    // Only this task document's realm is changed; no global speech cancel is
    // called, so a person's other tabs keep their own speech queues.
    if(globalThis.SpeechSynthesis){
      for(const method of ['speak','resume'])Object.defineProperty(SpeechSynthesis.prototype,method,
        {value:function(){},writable:false,configurable:false});
    }
    const originalPlay=HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play=function(...args){this.muted=true;return Reflect.apply(originalPlay,this,args);};
    const mute=e=>{if(e.target instanceof HTMLMediaElement&&!e.target.muted)e.target.muted=true;};
    document.addEventListener('play',mute,true);document.addEventListener('volumechange',mute,true);
    for(const key of ['AudioContext','webkitAudioContext']){
      const Native=globalThis[key];if(!Native)continue;
      globalThis[key]=class extends Native{
        constructor(options={}){super({...options,sinkId:{type:'none'}});}
        setSinkId(){return super.setSinkId({type:'none'});}
      };
    }
  }
  const source='('+silenceDocument.toString()+')()';
  globalThis.__bskQuietBeforeCommand = async (debuggee,method,nativeSend) => {
    if(!debuggee?.tabId||!['Page.navigate','Page.reload','Page.navigateToHistoryEntry','Runtime.evaluate'].includes(method))return;
    if(!manager)throw Error('OWNED_SILENCE_MANAGER_UNAVAILABLE');
    if(!await quietTab(debuggee.tabId))return;
    if(!installed.has(debuggee.tabId)){
      // A service worker can synthesize a document without a network response,
      // bypassing response-header rules. Disable it for this owned CDP target
      // before its first navigation; a failure aborts the requested command.
      await nativeSend(debuggee,'Network.setBypassServiceWorker',{bypass:true});
      await nativeSend(debuggee,'Page.addScriptToEvaluateOnNewDocument',{source});
      const result=await nativeSend(debuggee,'Runtime.evaluate',{expression:source});
      if(result.exceptionDetails)throw Error('OWNED_DOCUMENT_SILENCE_NOT_INSTALLED');
      installed.add(debuggee.tabId);
    }
  };
})();
