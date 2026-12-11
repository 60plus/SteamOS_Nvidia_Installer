// Idempotent runtime for styles compiled by the installed CSS Loader.
// The host daemon owns the lease; a crash or disconnect removes these styles.
async function embeddedThemeBridge(command) {
  const key='__steamosNvidiaThemeBridge';
  const attribute='data-steamos-nvidia-theme-bridge';
  let state=window[key];
  const remove=reason=>{
    document.querySelectorAll(`style[${attribute}]`).forEach(e=>e.remove());
    if(state){clearTimeout(state.lease);state.signature=null;state.styleCount=0;state.reason=reason;}
  };
  if(command.action==='remove'){remove('disabled');return {active:false,styleCount:0};}
  if(document.title!=='Steam Big Picture Mode')return {active:false,reason:'not-main-window'};
  if(!document.getElementById('MainNavMenuContainer')||!document.getElementById('QuickAccess-NA')){
    remove('embedded-ui-absent');return {active:false,reason:'embedded-ui-absent'};
  }
  if(!state){state={signature:null,styleCount:0,lease:null,reason:null};window[key]=state;}
  const renew=()=>{
    clearTimeout(state.lease);
    state.lease=setTimeout(()=>remove('bridge-disconnected'),15000);
  };
  if(command.action==='heartbeat'){
    if(state.signature!==command.signature)return {active:false,reason:'needs-sync'};
    if(document.querySelectorAll(`style[${attribute}]`).length!==state.styleCount)return {active:false,reason:'needs-sync'};
    if(state.loaderReady&&!state.loaderReady()){remove('waiting-for-css-loader');return {active:false,reason:'waiting-for-css-loader'};}
    renew();return {active:state.styleCount>0,styleCount:state.styleCount,signature:state.signature};
  }
  if(command.action!=='sync')throw new Error('Unknown theme bridge action');
  const profiles={
    stable:{main:'#MainNavMenuContainer',quick:'#QuickAccess-NA',toast:'._3sjShm2vhP7aWXeim3vaHq:has(>._3YTh805w3-xgPkHE_22XcA)'},
    beta:{main:'#MainNavMenuContainer',quick:'#QuickAccess-NA',toast:'.jnna0vSyrXw-'}
  };
  const profile=profiles[command.profile];
  if(!profile)throw new Error('Unreviewed Steam profile');
  if(!document.getElementById('test_css_loaded')){
    remove('css-loader-not-ready');return {active:false,reason:'css-loader-not-ready'};
  }
  const fnv=text=>{
    let n=2166136261;
    for(const b of new TextEncoder().encode(text))n=Math.imul(n^b,16777619)>>>0;
    return n.toString(16).padStart(8,'0');
  };
  const cache=new WeakMap();
  const loaderReady=()=>{
    if(!document.getElementById('test_css_loaded'))return false;
    const existing=new Set(Array.from(document.querySelectorAll('style.css-loader-style')).map(e=>{
      const text=e.textContent,previous=cache.get(e);
      if(previous?.text===text)return previous.hash;
      const hash=fnv(text);cache.set(e,{text,hash});return hash;
    }));
    return Object.values(command.snapshot.witnesses).every(hashes=>!hashes.length||hashes.some(hash=>existing.has(hash)));
  };
  if(!loaderReady()){remove('waiting-for-css-loader');return {active:false,reason:'waiting-for-css-loader'};}
  // Adapt declarations addressed to a popup's document root to its embedded root.
  // Complex root selectors are retained; they cannot escape the enclosing scope.
  const prepareRules=rules=>Array.from(rules).map(rule=>{
    if(rule.type===CSSRule.STYLE_RULE){
      let selector=rule.selectorText;
      if(/^(?:\s*(?::root|html|body)\s*,?)+$/.test(selector))selector=':scope';
      return `${selector}{${rule.style.cssText}}`;
    }
    if(rule.type===CSSRule.MEDIA_RULE||rule.type===CSSRule.SUPPORTS_RULE||rule.constructor.name==='CSSLayerBlockRule'){
      const prelude=rule.cssText.slice(0,rule.cssText.indexOf('{'));
      return `${prelude}{${prepareRules(rule.cssRules)}}`;
    }
    // Name-defining rules are not isolated by @scope. Do not silently leak them
    // into the main document. They must already be supplied by the main sheet.
    if(rule.type===CSSRule.FONT_FACE_RULE||rule.type===CSSRule.KEYFRAMES_RULE||rule.type===CSSRule.IMPORT_RULE){
      throw new Error('Window-only font, animation or import needs a main-page definition');
    }
    throw new Error('Unsupported window stylesheet rule: '+rule.constructor.name);
  }).join('\n');
  const nodes=[];
  const errors=[];
  for(const item of command.snapshot.entries){
    try{
      const scopes=item.surfaces.map(s=>profile[s]);
      if(!scopes.length||scopes.some(s=>!s))throw new Error('Unknown embedded surface');
      const original=new CSSStyleSheet();original.replaceSync(item.css);
      const css=`@scope (${scopes.join(',')}){${prepareRules(original.cssRules)}}`;
      const parsed=new CSSStyleSheet();parsed.replaceSync(css);
      if(parsed.cssRules.length!==1||parsed.cssRules[0].constructor.name!=='CSSScopeRule')throw new Error('CSS scopes unavailable');
      const node=document.createElement('style');
      node.setAttribute(attribute,item.id);node.textContent=css;nodes.push(node);
    }catch(error){errors.push({theme:item.theme,error:String(error.message)});}
  }
  // Compilation errors remove stale bridge styles instead of retaining the old theme.
  if(errors.length){remove('unsupported-stylesheet');return {active:false,reason:'unsupported-stylesheet',errors};}
  const old=Array.from(document.querySelectorAll(`style[${attribute}]`));
  const fragment=document.createDocumentFragment();nodes.forEach(n=>fragment.append(n));
  document.head.append(fragment);old.forEach(n=>n.remove());
  state.signature=command.signature;state.styleCount=nodes.length;state.reason=null;
  state.loaderReady=loaderReady;
  renew();
  return {active:nodes.length>0,styleCount:nodes.length,signature:state.signature,profile:command.profile};
}
