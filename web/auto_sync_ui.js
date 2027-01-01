/* Local automation controls, no external network dependencies. */
const connectWithoutAutoSync=renderConnect;
renderConnect=async function(token=seq){
 await connectWithoutAutoSync(token);if(token!==seq||active!=='connect')return;
 let section=panel('自动同步与处理','同一局域网内，已配对 iPhone 打开接入页面后自动同步原音并处理新录音。');
 let statusView=el('p','检查中…','muted'),toggle=el('input');toggle.type='checkbox';toggle.setAttribute('aria-label','自动同步与处理');let label=add(el('label',undefined,'setting-toggle'),toggle,el('span','开启全自动流程'));section.append(label,statusView);let header=$('content').querySelector('.page-header');if(header)header.after(section);else $('content').prepend(section);
 async function refresh(){if(!section.isConnected||token!==seq||active!=='connect')return;let state=await optional('/api/auday/auto-sync',5000);if(state){toggle.checked=!!state.enabled;statusView.textContent=state.detail||'等待已配对设备';if(state.processing?.state&&state.processing.state!=='idle')statusView.textContent+=' · 后续处理：'+({running:'运行中',pending:'等待处理',complete:'已完成',started:'已启动',blocked:'等待 GPU 或任务恢复'}[state.processing.state]||state.processing.state);if(state.checkedAt)statusView.textContent+=' · '+new Date(state.checkedAt).toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'})}else{statusView.textContent='自动同步暂不可用';toggle.disabled=true}}
 toggle.onchange=async()=>{toggle.disabled=true;try{await api('/api/auday/auto-sync',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:toggle.checked})});await refresh()}catch(e){msg(err(e),true);await refresh()}finally{toggle.disabled=false}};
 await refresh();let timer=setInterval(()=>{if(!section.isConnected||token!==seq||active!=='connect')clearInterval(timer);else refresh()},5000);
};
