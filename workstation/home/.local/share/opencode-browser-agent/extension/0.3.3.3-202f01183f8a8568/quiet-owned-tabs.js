/* Silence only BrowserSkill-owned task windows. Native sendCommand is passed in explicitly to avoid recursion. */
(() => {
  let manager;
  const installed = new Set();
  const quietTab = async id => {
    const before = await chrome.tabs.get(id);
    if (!manager?.findByWindowId(before.windowId)) return false;
    if (!before.mutedInfo?.muted) await chrome.tabs.update(id, {muted:true});
    const after = await chrome.tabs.get(id);
    if (!manager.findByWindowId(after.windowId) || !after.mutedInfo?.muted) throw Error('OWNED_TAB_SILENCE_NOT_VERIFIED');
    return true;
  };
  globalThis.__bskQuietWindow = async windowId => {
    const tabs = await chrome.tabs.query({windowId});
    await Promise.all(tabs.map(tab => chrome.tabs.update(tab.id,{muted:true})));
    const actual = await chrome.tabs.query({windowId});
    if(actual.some(tab=>!tab.mutedInfo?.muted))throw Error('OWNED_WINDOW_SILENCE_NOT_VERIFIED');
  };
  globalThis.__bskInstallQuietGuard = value => {
    manager=value;
    const quiet=(id,windowId)=>{if(manager.findByWindowId(windowId))void quietTab(id).catch(()=>{});};
    chrome.tabs.onCreated.addListener(tab=>quiet(tab.id,tab.windowId));
    chrome.tabs.onAttached.addListener((id,info)=>quiet(id,info.newWindowId));
    chrome.tabs.onUpdated.addListener((id,change,tab)=>{if(change.status||change.audible||change.mutedInfo)quiet(id,tab.windowId);});
    chrome.debugger.onDetach.addListener(debuggee=>installed.delete(debuggee.tabId));
    for(const session of manager.list())void globalThis.__bskQuietWindow(session.agentWindowId).catch(()=>{});
  };
  globalThis.__bskCreateQuietTab = async options => {
    if(!manager?.findByWindowId(options.windowId))return chrome.tabs.create(options);
    const {url,...rest}=options;
    const tab=await chrome.tabs.create({...rest,url:'about:blank'});
    try{
      if(!await quietTab(tab.id))throw Error('OWNED_TAB_SILENCE_NOT_VERIFIED');
      return url ? await chrome.tabs.update(tab.id,{url}) : tab;
    }catch(error){await chrome.tabs.remove(tab.id).catch(()=>{});throw error;}
  };
  const source=`(()=>{
    if(globalThis.__opencodeSilentTaskDocument)return;
    Object.defineProperty(globalThis,'__opencodeSilentTaskDocument',{value:true});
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
  })()`;
  globalThis.__bskQuietBeforeCommand = async (debuggee,method,nativeSend) => {
    if(!debuggee?.tabId||!['Page.navigate','Page.reload','Page.navigateToHistoryEntry','Runtime.evaluate'].includes(method))return;
    if(!await quietTab(debuggee.tabId))return;
    if(!installed.has(debuggee.tabId)){
      await nativeSend(debuggee,'Page.addScriptToEvaluateOnNewDocument',{source});
      const result=await nativeSend(debuggee,'Runtime.evaluate',{expression:source});
      if(result.exceptionDetails)throw Error('OWNED_DOCUMENT_SILENCE_NOT_INSTALLED');
      installed.add(debuggee.tabId);
    }
  };
})();
