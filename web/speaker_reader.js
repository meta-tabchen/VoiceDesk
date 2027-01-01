
/* Speaker reading view. Uses the existing local APIs; never predicts a name. */
function vdPersonNumber(r){
  const value=r?.speaker_number??/^vdw-(\d+)$/i.exec(String(r?.id||r?.display_global_id||r?.speaker_id||''))?.[1];
  return /^\d+$/.test(String(value))&&Number.isSafeInteger(+value)?+value:null;
}
function vdIdentityState(r){
  if(r?.corrected)return r.confirmed_name||r.display_name||r.name||r.identity_source==='human_confirmed'?'已确认':'已标为匿名';
  if(r?.identity_source==='approved_reference_overlay'||r?.recognized_name)return '声纹识别';
  if(r?.identity_source==='w2v_anonymous'||r?.identity_source==='anonymous')return '匿名';
  return r?.name||r?.confirmed_name||r?.identity_source==='human_confirmed'?'已确认':'匿名';
}
function vdPersonStatus(r){
  const state=vdIdentityState(r),label=el('span',state,'sr-state');
  label.dataset.state=state;
  label.title=state==='声纹识别'?'根据已审核声纹自动匹配，仍可纠正':state==='已确认'?'已人工确认姓名或发言归属':'编号用于查找档案，同一人可能有多个匿名编号';
  return label;
}
function vdVoiceFacts(r){
  return [r.voice_turns!=null?nfmt(r.voice_turns)+' 次发言':null,r.voice_days!=null?nfmt(r.voice_days)+' 天':null,r.voice_last_day?'最近 '+String(r.voice_last_day).slice(0,10):null].filter(Boolean).join(' · ');
}
function vdNumericQuery(value){
  const match=/^(?:说话人|匿名|编号|vdw-|#)?\s*0*(\d+)$/i.exec(value.normalize('NFKC').trim());
  return match?Number(match[1]):null;
}
function vdMatchPeople(rows,value){
  const q=value.trim().toLowerCase(),number=vdNumericQuery(q);
  if(!q)return rows;
  if(number!=null)return rows.filter(r=>vdPersonNumber(r)===number||r.name===q);
  return rows.filter(r=>[speakerLabel(r),r.context?.nickname||"",r.context?.relation||"",...(r.context?.tags||[]),...(r.aliases||[])].some(n=>String(n).toLowerCase().includes(q)));
}
function vdMountDirectory({list,search,rows,selected,open,preview,scope,onchange}){
  const header=el('div',undefined,'sl-match-info'),limit=60;
  header.setAttribute('role','status');list.before(header);
  let all=scope==='all'?rows:null,loadingAll=null,timer,page=0,results=[],query='',failed=false;
  let resume=false;
  const draw=()=>{
    const number=vdNumericQuery(query),extended=number!=null;
    results=vdMatchPeople(extended&&all?all:rows,query);
    const pick=search.dataset.peopleGroup;
    if(pick)results=results.filter(r=>pick==='未命名'?!r.name:pick==='媒体'?r.context?.media:pick==='现实'?!r.context?.media:pick==='待核对'?r.context?.suggested:[r.context?.relation,...(r.context?.tags||[])].includes(pick));
    if(!query&&!pick&&scope==='candidate')results=results.filter(r=>!r.name&&r.state==='candidate');
    if(!query&&!pick&&scope==='confirmed')results=results.filter(r=>!!r.name);
    if(resume){const at=results.findIndex(r=>r.id===selected);page=at>=0?Math.floor(at/limit):Math.min(page,Math.max(0,Math.ceil(results.length/limit)-1));resume=false}
    const pos=results.findIndex(r=>r.id===selected),start=page*limit;
    if(page===0&&pos>=limit&&!query){page=Math.floor(pos/limit);return draw()}
    list.replaceChildren();list.scrollTop=0;header.replaceChildren();
    const batch=results.slice(start,start+limit);
    header.append(el('span',query?(extended?'按编号查找':'搜索结果')+' · '+nfmt(results.length):results.length>limit?(start+1)+'–'+(start+batch.length)+' / '+nfmt(results.length):'共 '+nfmt(results.length)+' 份档案'));
    if(results.length>limit){
      const prev=btn('上一页',()=>{selected=null;page--;draw()},'small ghost'),next=btn('下一页',()=>{selected=null;page++;draw()},'small ghost');
      prev.disabled=page===0;next.disabled=start+limit>=results.length;header.append(prev,next);
    }
    const groups=[['已命名',batch.filter(r=>r.name&&!r.context?.media)],['影视与广播',batch.filter(r=>r.context?.media)],['匿名',batch.filter(r=>!r.name&&!r.context?.media)]];
    if(scope==='candidate')groups.reverse();
    for(const [title,subset] of groups){
      if(!subset.length)continue;
      const group=add(el('section',undefined,'sl-group'),el('h3',title));
      if(title==='匿名')group.title='匿名编号用于查找档案，同一人可能有多个编号';
      const secondary=!pick&&!query&&groups[0][1].length&&((scope==='confirmed'&&title==='匿名')||(scope==='candidate'&&title==='已命名'));
      const fold=secondary?add(el('details',undefined,'sl-other-profiles'),el('summary','展开'+title+'档案 · '+nfmt(subset.length))):null;
      if(fold){group.firstChild.remove();fold.open=subset.some(r=>r.id===selected);fold.append(group)}
      for(const r of subset){
        const b=speakerRosterItem(r,selected,open);
        const line=add(el('div',undefined,'toolbar'),b);
        if(preview){
          const quick=btn('',()=>{selected=r.id;preview(r)},'sl-quick ghost','right');
          quick.title='预览 '+speakerLabel(r);quick.setAttribute('aria-label',quick.title);line.append(quick);
        }
        const card=add(el('article',undefined,'person-card'),line);card.dataset.personId=r.id;group.append(card);
      }
      list.append(fold||group);
    }
    if(!batch.length&&extended&&!all){
      if(failed)list.append(btn('全库查找失败，重试',()=>{failed=false;draw()},'small ghost','refresh'));
      else{
        list.append(el('p','正在查找全部编号…','muted'));
        clearTimeout(timer);timer=setTimeout(async()=>{
          if(!list.isConnected||all)return;
          loadingAll??=optional('/api/history/speakers?scope=all',12000);
          const data=await loadingAll;loadingAll=null;
          if(Array.isArray(data))all=data;else failed=true;
          if(list.isConnected&&vdNumericQuery(query)!=null)draw();
        },180);
      }
    }else if(!batch.length)list.append(el('p',query?'没有匹配的人物，试试姓名或完整编号。':'暂无此类人物。','muted'));
    if(onchange)onchange(batch.find(r=>r.id===selected)||batch[0]);
  };
  list.afterNaming=(person,saved,label)=>{
    const oldScroll=list.scrollTop,original=results.findIndex(x=>x.id===person.id);
    const removed=new Set([person.id,...(saved.merged_ids||[])]);
    const eligible=x=>x&&!x.name&&!removed.has(x.id)&&(scope!=='candidate'||search.dataset.peopleGroup||x.state==='candidate');
    const order=original<0?results:[...results.slice(original+1),...results.slice(0,original).reverse()];
    let next=order.find(x=>eligible(x)&&!!x.context?.media===!!person.context?.media)||order.find(eligible);
    const id=saved.canonical_id||person.id;
    for(const pool of new Set([rows,all,speakerRosterRows])){
      if(!pool)continue;
      for(let i=pool.length-1;i>=0;--i){
        const x=pool[i];x.identity_revision=saved.revision;
        if(removed.has(x.id)&&x.id!==id){pool.splice(i,1);continue}
        if(x.id===id){x.name=label;x.state='confirmed'}
      }
    }
    if(query&&!next&&vdNumericQuery(query)!=null){query=search.value='';next=rows.find(eligible)}
    if(!next&&!query&&!search.dataset.peopleGroup)next=rows.find(eligible);
    selected=next?.id||null;speakerRosterSelected=selected;
    if(scope==='collecting'||(scope==='confirmed'&&search.dataset.peopleGroup==='未命名')){
      for(let i=rows.length-1;i>=0;i--)if(rows[i].id===id)rows.splice(i,1);
    }
    resume=true;draw();
    list.scrollTop=oldScroll;
    const b=list.querySelector('.selected');
    if(b){
     const box=b.getBoundingClientRect(),viewport=list.getBoundingClientRect();
     if(box.bottom>viewport.bottom)list.scrollTop+=box.bottom-viewport.bottom+4;
     else if(box.top<viewport.top)list.scrollTop+=box.top-viewport.top-4;
    }
    list.refreshCounts?.();
  };
  search.oninput=()=>{query=search.value.trim();page=0;clearTimeout(timer);draw()};
  search.onkeydown=e=>{if(e.key==='Enter'&&!e.isComposing&&results[page*limit]){e.preventDefault();open(results[page*limit])}};
  search.oninput();
}
function vdClipURL(x){
  return '/api/history/audio/'+encodeURIComponent(x.sha)+'/clip?'+new URLSearchParams({start:x.start,end:Math.min(Number(x.end),Number(x.start)+120)});
}
function vdPauseOthers(audio){
  for(const other of document.querySelectorAll('audio'))if(audio!==other&&!other.paused)other.pause();
}

function srPersonIcon(){const svg=icon('people');svg.querySelector('path').setAttribute('d','M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8M4 21v-2a8 8 0 0 1 16 0v2');return svg}
function srPauseIcon(){const svg=icon('play');svg.querySelector('path').setAttribute('d','M9 5v14M15 5v14');return svg}
function openSpeakerReader(person,initial={}){
  captureSpeakerLibrary(person);
  const token=++seq;active='speakers';document.body.dataset.page='speakers';navUpdate();
  const c=$('content'),sheet=el('section',undefined,'speaker-reader'),layout=el('div',undefined,'speaker-person-layout');
  sheet.id='speakerReader';
  const name=el('h1',speakerLabel(person));
  const tag=vdPersonStatus(person);
  const facts=el('p','正在获取发言…','sr-facts');let currentPerson={...person};
  const actions=el('div',undefined,'sr-header-actions');
  const header=add(el('header',undefined,'sr-header'),
    add(el('div',undefined,'sr-title'),add(el('div',undefined,'sr-avatar'),srPersonIcon()),
      add(el('div',undefined,'fill'),add(el('div',undefined,'sr-name'),name,tag),facts)),actions);
  const registered=btn('读取声纹状态…',()=>setView('samples'),'small ghost');
  registered.title='查看声纹样本和审核状态';facts.after(registered);
  optional('/api/voice-registration/'+encodeURIComponent(person.id),12000).then(info=>{
    if(!info){registered.textContent='查看声纹样本';return}
    registered.textContent=info.active?'自动识别 · '+info.approved+' 条参考声纹':info.approved?'已审核 '+info.approved+' 条 · 未启用':'未登记声纹';
    registered.title=info.active?'已加入自动识别库，匹配结果仍需核实':'姓名和备注不会自动登记声纹。点击核查样本。'
  });
  const refreshName=(saved,label)=>openSpeakerReader({...currentPerson,speaker_number:saved.canonical_id&&saved.canonical_id!==currentPerson.id?null:currentPerson.speaker_number,id:saved.canonical_id||currentPerson.id,name:label,identity_revision:saved.revision??currentPerson.identity_revision});
  const rename=btn('编辑人物',()=>sheet.querySelector('.pc-card').editProfile(currentPerson),'small','edit');
  const more=el('details',undefined,'sr-more');more.append(el('summary','⋯'),add(el('div',undefined,'sr-more-items'),btn('返回声纹库',returnSpeakerLibrary,'small ghost')));more.querySelector('summary').setAttribute('aria-label','更多人物操作');
  actions.append(btn('查看声纹',()=>setView('samples'),'small ghost'),rename,more);
  const search=el('input');search.type='search';search.placeholder='搜索此人说过的话…';search.setAttribute('aria-label','搜索此人发言');search.maxLength=200;
  const from=el('input');from.type='date';from.setAttribute('aria-label','起始日期');
  const to=el('input');to.type='date';to.setAttribute('aria-label','结束日期');
  const recording=el('select');recording.setAttribute('aria-label','按录音筛选');recording.append(el('option','全部录音'));recording.firstChild.value='';
  const availability=el('select');availability.setAttribute('aria-label','原音可用性');
  for(const [value,label] of [['all','全部原音状态'],['available','仅有原音'],['missing','仅缺失原音']]){let o=el('option',label);o.value=value;availability.append(o)}
  const order=el('select');order.setAttribute('aria-label','发言排序');
  for(const [value,label] of [['newest','最新在前'],['oldest','按时间正序']]){let o=el('option',label);o.value=value;order.append(o)}
  const filter=el('form',undefined,'sr-filter'),filterRow=add(el('div',undefined,'sr-filter-row'),search,btn('搜索',()=>load(0),'primary','search'));
  const filterDetail=add(el('div',undefined,'sr-filter-detail'),add(el('label'),el('span','日期'),from),el('span','至','muted'),to,recording,availability,order,
    btn('重置',()=>{search.value=from.value=to.value=recording.value='';order.value='newest';availability.value='all';load(0)},'ghost small'));
  const filterFold=el('details',undefined,'sr-filter-fold');filterFold.append(el('summary','筛选此人物的发言'),filterDetail);
  filter.append(filterRow,filterFold);filter.onsubmit=e=>{e.preventDefault();load(0)};
  search.addEventListener('search',()=>{if(!search.value)load(0)});
  const restore=initial.filters||{};
  search.value=restore.q||'';from.value=restore.from||'';to.value=restore.to||'';order.value=restore.order||'newest';availability.value=restore.audio||'all';filterFold.open=!!restore.expanded;
  for(const e of [from,to,recording,availability,order])e.onchange=()=>load(0);
  const statusLine=el('div','发言记录','sr-results'),list=el('div',undefined,'sr-list'),pager=el('div',undefined,'pagination');
  const viewTabs=el('nav',undefined,'sr-view-tabs'),quality=el('section',undefined,'sr-quality');quality.hidden=true;let view='words';
  const audio=el('audio');audio.preload='none';audio.setAttribute('aria-label','人物原始录音播放器');audio.className='sr-audio-engine';
  const audioTitle=el('strong','选择一句话试听原音'),audioMeta=el('span','','muted'),timeLabel=el('span','0:00 / 0:00','sr-player-time'),seek=el('input');seek.type='range';seek.min='0';seek.max='1';seek.value='0';seek.step='.01';seek.disabled=true;seek.setAttribute('aria-label','播放进度');
  const playToggle=btn('',()=>{if(!playing)return;if(audio.paused)audio.play().catch(()=>{});else audio.pause()},'sr-player-toggle','play');playToggle.disabled=true;
  const speed=el('select');speed.setAttribute('aria-label','播放速度');for(const x of [.75,1,1.25,1.5,2]){let o=el('option',x+'x');o.value=x;speed.append(o)}speed.value='1';speed.onchange=()=>audio.playbackRate=Number(speed.value);
  let currentOffset=initial.offset||0;
  const sourceRecording=x=>{
    const filters={q:search.value,from:from.value,to:to.value,sha:recording.value,order:order.value,audio:availability.value,expanded:filterFold.open};
    const saved={filters,offset:currentOffset,scroll:window.scrollY,view};
    openHistory(x.sha,0,x.audio_available===false?null:x.start,()=>openSpeakerReader(currentPerson,saved));
  };
  const context=btn('完整录音',()=>{if(playing)sourceRecording(playing)},'sr-context ghost','right');
  const replay=btn('从头播放',()=>{if(playing)play(playing,playing.start)},'small');
  playToggle.setAttribute('aria-label','开始播放');context.disabled=replay.disabled=true;
  const playback=add(el('section',undefined,'sr-playback'),playToggle,add(el('div',undefined,'sr-player-copy'),audioTitle,audioMeta),timeLabel,seek,replay,speed,context,audio);
  sheet.append(header,vdContextCard(person,refreshName),viewTabs,add(el('div',undefined,'sr-tools-line'),statusLine,filter),list,quality,pager,playback);layout.append(speakerDetailRoster(person),sheet);c.replaceChildren(layout);
  if(!initial.scroll)window.scrollTo({top:0,behavior:'instant'});
  seek.oninput=()=>{if(Number.isFinite(audio.duration))audio.currentTime=Number(seek.value)};
  const updatePlayer=()=>{const d=Number.isFinite(audio.duration)?audio.duration:0;seek.max=String(d||1);seek.value=String(audio.currentTime||0);seek.disabled=!playing||!d;timeLabel.textContent=stamp(audio.currentTime||0).slice(-5)+' / '+stamp(d).slice(-5);if(playing&&audio.paused){const row=rowsByKey.get(keyOf(playing));if(row)highlightEstimated(row,clipStart+audio.currentTime)}};
  for(const event of ['loadedmetadata','timeupdate','durationchange'])audio.addEventListener(event,updatePlayer);
  let request=0,playing=null,playVersion=0,hasOptions=false,clipStart=0,frame=0;
  let rowsByKey=new Map();
  const keyOf=x=>x.sha+':'+x.start+':'+x.end+':'+(x.segment_ref?.segment_index??'');
  const wall=x=>x.recorded_at?String(x.recorded_at).slice(11,19):stamp(x.start);
  const alive=()=>token===seq&&sheet.isConnected;
  const clearActive=()=>{if(!playing)return;const n=rowsByKey.get(keyOf(playing));if(n){n.classList.remove('sr-playing','sr-selected');highlightEstimated(n,null)}};
  function stop(){
    ++playVersion;audio.pause();clearActive();playing=null;audio.removeAttribute('src');audio.load();replay.disabled=context.disabled=true;cancelAnimationFrame(frame);playback.hidden=false;playToggle.disabled=true;seek.disabled=true;timeLabel.textContent='0:00 / 0:00';audioTitle.textContent='尚未选择原声';audioMeta.textContent='点击发言文字回听 · 字级定位为估算';
  }
  const observer=new MutationObserver(()=>{if(!sheet.isConnected){stop();observer.disconnect()}});
  observer.observe(c,{childList:true,subtree:false});
  function play(x,target=x.start){
    if(!alive()||!x.audio_available)return;
    const pv=++playVersion;clipStart=Math.max(x.start,Math.min(target,x.end-.001));const clipEnd=Math.min(x.end,clipStart+120);
    const source='/api/history/audio/'+encodeURIComponent(x.sha)+'/clip?'+new URLSearchParams({start:clipStart,end:clipEnd});
    audio.pause();clearActive();vdPauseOthers(audio);playing=x;replay.disabled=context.disabled=false;
    rowsByKey.get(keyOf(x))?.classList.add('sr-selected');
    playback.hidden=false;playToggle.disabled=false;audioTitle.textContent=String(x.text||'原录音片段').slice(0,68);
    audioMeta.textContent=(x.recorded_at?dlabel(x.recorded_at):'日期未确定')+' · 原始混合音频'+(clipEnd<x.end?' · 前120秒':'');
    audio.src=source;audio.defaultPlaybackRate=audio.playbackRate=Number(speed.value);audio.load();
    audio.play().catch(()=>{if(pv===playVersion&&alive())audioMeta.textContent='点按播放器 ▶ 开始播放'});
  }
  function tick(){if(!playing||audio.paused||!alive())return;let row=rowsByKey.get(keyOf(playing));if(row)highlightEstimated(row,clipStart+audio.currentTime);frame=requestAnimationFrame(tick)}
  audio.addEventListener('playing',()=>{playToggle.setAttribute('aria-label','暂停');playToggle.replaceChildren(srPauseIcon());if(playing)rowsByKey.get(keyOf(playing))?.classList.add('sr-playing');cancelAnimationFrame(frame);tick()});
  audio.addEventListener('pause',()=>{playToggle.setAttribute('aria-label','继续播放');playToggle.replaceChildren(icon('play'));if(playing)rowsByKey.get(keyOf(playing))?.classList.remove('sr-playing')});
  audio.addEventListener('ended',()=>{playToggle.setAttribute('aria-label','重新播放');playToggle.replaceChildren(icon('play'));if(playing)rowsByKey.get(keyOf(playing))?.classList.remove('sr-playing')});
  audio.addEventListener('error',()=>{if(playing&&alive())audioMeta.textContent='原音暂不可播放，可打开完整录音重试'});
  const selected=new Map();let currentItems=[],qualityItems=[],pendingItems=[],qualityBusy=false,qualityLoaded=false,qualityError='';
  const qualityRoute='/api/history/speakers/'+encodeURIComponent(person.id)+'/quality/';
  const anchorOf=x=>({sha:x.sha,start:Number(x.start),end:Math.min(Number(x.end),Number(x.start)+20)});
  const anchorKey=x=>x.sha+':'+x.start+':'+x.end;
  const qualityLabel={
    source_unavailable_or_span_invalid:'原音缺失或范围不可用',clip_decode_failed:'检测窗解码失败',clip_too_short_for_reference:'片段太短，无法作为参考样本',
    speech_too_short:'有效讲话过短',too_much_nonspeech:'非讲话比例过高',fragmented_speech:'讲话不连续',overlap:'存在重叠语音',mixed_speakers:'混有多人',
    clipped:'削波失真',low_snr:'信噪比偏低',non_normal_speech:'非正常说话',reviewed_outlier:'已判为离群',
    speech_s:'有效讲话时长',longest_speech_s:'连续讲话时长',overlap_s:'重叠讲话时长',mixed_speakers:'多人混叠',snr_db:'信噪比',
    normal_speech:'自然说话状态',human_membership_confirmation:'本人归属人工确认',membership:'人物归属',independent_consistency:'独立声纹一致性',source_group:'独立来源分组',
    clipping_ratio:'削波比例'
  };
  function labels(values){return (values||[]).map(x=>qualityLabel[x]||x).join('、')}
  async function setView(v){
    view=v;drawTabs();list.hidden=statusLine.hidden=v==='samples';quality.hidden=v!=='samples';
    if(v==='samples'){renderQuality();if(!qualityLoaded)await refreshReview()}
  }
  function drawTabs(){viewTabs.replaceChildren(tabs([['words','说过的话'],['samples','声纹样本']],view,setView))}
  drawTabs();
  async function refreshReview(){
    try{let r=await api(qualityRoute+'review');if(!alive())return;qualityLoaded=true;pendingItems=r.items||[];qualityError=''}
    catch(e){if(!alive())return;qualityError='审核清单暂不可读取：'+err(e)}
    if(view==='samples'&&alive())renderQuality();
  }
  async function inspectSelected(){
    if(!selected.size||qualityBusy)return;
    qualityBusy=true;qualityError='';qualityItems=[];renderQuality();
    try{let r=await postJSON(qualityRoute+'check',{clips:[...selected.values()]});if(!alive())return;qualityItems=r.items||[]}
    catch(e){if(alive())qualityError='检测未完成：'+err(e)}
    finally{qualityBusy=false;if(alive()&&view==='samples'){renderQuality();quality.querySelector('#srQualityResults')?.scrollIntoView({block:'start'})}}
  }
  async function reviewAction(row,operation){
    if(qualityBusy)return;
    if(operation==='request_review'&&!confirm('将这个已检测片段加入待审核清单？仅保存审核请求，不会注册声纹。'))return;
    if(operation==='withdraw'&&!confirm('撤销该样本的待审核申请？'))return;
    qualityBusy=true;qualityError='';renderQuality();
    try{
      let r=await postJSON(qualityRoute+'review',{clip:{sha:row.sha,start:row.start,end:row.end},evidence_id:row.evidence_id,operation,confirmed:true});
      if(!alive())return;
      const hit=qualityItems.find(x=>x.evidence_id===r.evidence_id);if(hit)hit.review_status=r.review_status;
      await refreshReview();msg(operation==='request_review'?'已申请审核 · 未入声纹基底':'已撤销申请');
    }catch(e){if(alive())qualityError='操作未完成：'+err(e)}
    finally{qualityBusy=false;if(alive()&&view==='samples')renderQuality()}
  }
  function renderQuality(){
    if(view!=='samples')return;
    const scrollTop=quality.querySelector('.sr-quality-candidates')?.scrollTop||0;
    const activeRequests=pendingItems.filter(r=>r.operation==='request_review');
    const base=add(el('section',undefined,'sr-quality-section'),el('h2','声纹基底'),el('p','已确认的姓名和用于识别的参考声纹分开管理。此处的片段须先检测，再由人工审核。提交申请不会直接改变识别结果。','muted'));
    if(person.name_only)base.append(el('p','人工确认姓名','sr-state'));
    else if(person.voice_turns!=null)base.append(el('p','有效发言 '+nfmt(person.voice_turns)+' 次，需单独核对样本质量。','muted'));
    else if(person.samples!=null)base.append(el('p','已有声纹证据 '+nfmt(person.samples)+' 组','muted'));
    else base.append(el('p','已有模型证据请在声纹库查看；与下方人工审核清单独立。','muted'));
    const choose=add(el('section',undefined,'sr-quality-section'),el('h2','挑选候选片段'),el('p','从当前发言记录选择最多 8 个片段。单段最多取前 20 秒，检测仅针对片段前 4 秒，不等同于完整声纹质量。','muted'));
    const check=btn(qualityBusy?'检测或提交中…':('检测所选 · '+selected.size+'/8'),inspectSelected,'primary');check.disabled=!selected.size||qualityBusy;
    const clear=btn('清空选择',()=>{selected.clear();qualityItems=[];renderQuality()},'small ghost');clear.disabled=qualityBusy;choose.append(add(el('div',undefined,'sr-quality-toolbar'),check,clear));
    const candidates=el('div',undefined,'sr-quality-candidates');
    for(let x of currentItems){
      let a=anchorOf(x),key=anchorKey(a),eligible=!!x.segment_ref&&x.audio_available&&Number.isFinite(a.start)&&a.end>a.start;
      let box=el('input');box.type='checkbox';box.checked=selected.has(key);box.disabled=!eligible||(!box.checked&&selected.size>=8)||qualityBusy;
      box.onchange=()=>{if(box.checked){if(selected.size<8)selected.set(key,a)}else selected.delete(key);qualityItems=[];renderQuality()};
      let body=add(el('div',undefined,'fill'),el('p',String(x.text||'').slice(0,180)),el('small',[x.recorded_at?dlabel(x.recorded_at,true):'日期未知',stamp(a.start)+'–'+stamp(a.end),eligible?(Number(x.end)-a.start>20?'前20秒候选':'可检测'):'无可用音频或归属锚点'].join(' · '),'muted'));
      const candidate=add(el('label',undefined,'sr-quality-choice'),box,body);
      const listen=btn('试听',()=>play({...x,end:a.end}),'small ghost','play');listen.disabled=!x.audio_available;
      candidates.append(add(el('div',undefined,'sr-quality-line'),candidate,listen));
    }
    if(!currentItems.length)candidates.append(el('p','此页没有已归属发言。可调整日期或录音筛选。','muted'));
    choose.append(candidates);
    const result=add(el('section',undefined,'sr-quality-section'),el('h2','检测结果'));result.id='srQualityResults';
    if(!qualityItems.length)result.append(el('p',qualityBusy?'检测或操作进行中…':'选择片段后手动检测，未检测不能申请审核。','muted'));
    for(let r of qualityItems){
      const bad=r.quality_status==='reject',pending=r.review_status==='pending'||activeRequests.some(x=>x.evidence_id===r.evidence_id),m=r.metrics||{};
      let card=add(el('article',undefined,'sr-quality-result'),add(el('div',undefined,'section-head'),el('strong',stamp(r.start)+'–'+stamp(r.end)),pill(bad?'不适合':pending?'待审核':'需人工审核',bad?'warn':pending?'':'warn')));
      card.append(el('p','实际检测窗 '+stamp(r.analysis_start)+'–'+stamp(r.analysis_end)+' · '+(r.playable?'原音可回听':'原音不可回听'),'muted'));
      card.append(el('p',r.membership==='human_confirmed'?'该句已人工确认归属':'该句归属仍为弱证据','muted'));
      if(r.reasons?.length)card.append(el('p','风险：'+labels(r.reasons),'sr-quality-warning'));
      if(r.missing?.length)card.append(el('p','尚未取得：'+labels(r.missing),'muted'));
      if(r.metrics){let stats=[];if(Number.isFinite(m.duration_s))stats.push('检测时长 '+m.duration_s.toFixed(2)+'s');if(Number.isFinite(m.rms_dbfs))stats.push('响度 '+m.rms_dbfs.toFixed(1)+' dBFS');if(Number.isFinite(m.clipping_ratio))stats.push('削波 '+(m.clipping_ratio*100).toFixed(2)+'%');if(Number.isFinite(m.snr_db))stats.push('信噪比 '+m.snr_db.toFixed(1)+' dB');else stats.push('信噪比未知');card.append(el('p',stats.join(' · '),'muted'))}
      let actions=el('div',undefined,'sr-quality-toolbar');
      if(r.playable)actions.append(btn('试听检测窗',()=>play({...r,start:r.analysis_start,end:r.analysis_end,audio_available:true}),'small ghost','play'));
      actions.append(btn('原始转录',()=>sourceRecording(r),'small ghost','right'));
      if(pending||(!bad&&r.playable)){let b=btn(pending?'撤销申请':'申请审核',()=>reviewAction(r,pending?'withdraw':'request_review'),'small '+(pending?'ghost':'primary'));b.disabled=qualityBusy;actions.append(b)}
      card.append(actions);result.append(card)
    }
    const pending=add(el('section',undefined,'sr-quality-section'),el('h2','人工审核清单'),el('p','待审核 '+activeRequests.length+' 个 · 未入模','muted'));
    if(!activeRequests.length)pending.append(el('p',qualityLoaded?'尚无待审核申请。':'审核清单尚未读取。','muted'));
    for(let r of activeRequests){let b=btn('撤销申请',()=>reviewAction(r,'withdraw'),'small ghost');b.disabled=qualityBusy;pending.append(add(el('div',undefined,'list-row'),add(el('div',undefined,'fill'),el('strong',stamp(r.start)+'–'+stamp(r.end)),el('small','已申请 · 未注册','muted')),btn('原始转录',()=>sourceRecording(r),'small ghost'),b))}
    if(qualityError)result.append(el('p',qualityError,'dialog-error'));
    quality.replaceChildren(base,choose,result,pending);candidates.scrollTop=scrollTop
  }
  function paragraph(x){
    const time=el('time',x.recorded_at?String(x.recorded_at).slice(11,16):stamp(x.start),'sr-time'+(!x.audio_available?' no-audio':''));
    const playBtn=btn('',()=>play(x,x.start),'sr-inline-play icon-only ghost','play');playBtn.disabled=!x.audio_available;playBtn.setAttribute('aria-label',x.audio_available?'试听原音':'原音未缓存');
    const edit=x.segment_ref?btn('纠正',()=>openCorrection(x.sha,x,0,()=>{
      if(!alive())return;
      selected.clear();qualityItems=[];qualityLoaded=false;
      load(currentOffset,{scroll:window.scrollY});
    }),'sr-correct ghost small'):null;
    if(edit)edit.setAttribute('aria-label','纠正 '+wall(x)+' 的说话人');
    const meta=add(el('div',undefined,'sr-paragraph-meta'),time,playBtn,x.audio_available?null:el('span','仅文字','sl-muted'),vdPersonStatus(x),el('span','|','sr-separator'),btn('原始录音',()=>sourceRecording(x),'sr-source ghost small'),edit);
    const body=add(el('div',undefined,'sr-paragraph-body'),estimatedText(x.text,Number(x.start),Number(x.end),x.audio_available?t=>play(x,t):null,'sr-text'));
    const row=add(el('article',undefined,'sr-paragraph'),meta,body);
    rowsByKey.set(keyOf(x),row);return row;
  }
  async function load(offset=0,options={}){
    const local=++request;stop();list.replaceChildren(loading());pager.replaceChildren();rowsByKey=new Map();currentItems=[];if(view==='samples')renderQuality();
    statusLine.textContent='读取发言中…';
    const params=new URLSearchParams({q:search.value.trim(),limit:'60',offset:String(offset),order:order.value,audio:availability.value});
    if(from.value)params.set('from_date',from.value);
    if(to.value)params.set('to_date',to.value);
    const selectedRecording=recording.value||(!hasOptions&&restore.sha)||'';
    if(selectedRecording)params.set('sha',selectedRecording);
    if(from.value&&to.value&&from.value>to.value){statusLine.textContent='请检查筛选';list.replaceChildren(empty('日期范围不正确','起始日期不能晚于结束日期。','warning'));return}
    try{
      const v=await api('/api/history/speakers/'+encodeURIComponent(person.id)+'/transcripts?'+params);
      if(!alive()||local!==request)return;
      if(offset>0&&!(v.items||[]).length&&offset>=v.total)return load(Math.max(0,Math.floor((v.total-1)/60)*60));
      currentOffset=offset;
      currentItems=v.items||[];if(view==='samples')renderQuality();
      currentPerson={...currentPerson,...v.speaker,id:v.speaker?.id||person.id,speaker_number:v.speaker?.speaker_number??currentPerson.speaker_number??currentItems.find(x=>x.speaker_number!=null)?.speaker_number,identity_revision:v.identity_revision};
      if(v.speaker?.name){delete currentPerson.identity_source;delete currentPerson.recognized_name}
      tag.textContent=vdIdentityState(currentPerson);tag.dataset.state=tag.textContent;
      tag.title=vdPersonStatus(currentPerson).title;
      name.textContent=speakerLabel(currentPerson);
      const first=(v.recordings||[]).map(r=>r.recorded_at).filter(Boolean).sort()[0];
      facts.textContent=nfmt(v.all_segments)+' 段 · 累计 '+dur(currentPerson.voice_seconds??v.all_matched_seconds)+(currentPerson.voice_days!=null?' · '+nfmt(currentPerson.voice_days)+' 天':'')+(first?'　|　首次记录：'+String(first).slice(0,10).replace(/^(\d{4})-(\d{2})-(\d{2})$/,'$1年$2月$3日'):'');
      availability.options[1].textContent='有原音 · '+nfmt(v.audio_available_count);availability.options[2].textContent='缺失原音 · '+nfmt(v.audio_missing_count);
      if(!hasOptions){
        hasOptions=true;let number=0;
        for(const rec of v.recordings||[]){
          const o=el('option','录音 '+(++number)+' · '+(rec.recorded_at?dlabel(rec.recorded_at,true):'日期未确定')+' · '+nfmt(rec.segment_count)+' 段');o.value=rec.sha;recording.append(o);
        }
        if(selectedRecording)recording.value=selectedRecording;
      }
      statusLine.replaceChildren(el('h2','人物时光档案'),el('span',nfmt(v.total)+' 段 · '+dur(v.matched_seconds),'muted'));
      list.replaceChildren();
      if(!v.items?.length)list.append(empty(v.all_segments?'没有符合条件的发言':'暂没有可定位的发言文字',v.all_segments?'试试其他关键词、日期或录音。':'已有声纹证据仍可在声纹库试听；不会用未确认的文字填充。','wave'));
      const days=new Map();
      for(const x of v.items||[]){
        const day=x.date||'undated';if(!days.has(day))days.set(day,new Map());
        const hour=x.recorded_at?String(x.recorded_at).slice(11,13):'unknown',groups=days.get(day);
        if(!groups.has(hour))groups.set(hour,[]);groups.get(hour).push(x);
      }
      for(const [day,groups] of days){
        list.append(el('h3',day==='undated'?'日期未确定':day.replace(/^(\d{4})-(\d{2})-(\d{2})$/,'$1年$2月$3日'),'sr-date'));
        for(const [hour,items] of groups){
          const section=el('section',undefined,'sr-hour'),time=hour==='unknown'?'时间未确认':hour+':00 – '+String(Number(hour)+1).padStart(2,'0')+':00';
          const hasAudio=items.some(x=>x.audio_available),head=add(el('header',undefined,'sr-hour-title'),el('span','','sr-hour-dot'+(!hasAudio?' hollow':'')),el('h4',time),el('strong','原始录音'),pill(nfmt(items.length)+' 段'),!hasAudio?pill('仅文字'):null);
          const body=el('div',undefined,'sr-hour-body');for(const x of items)body.append(paragraph(x));section.append(head,body);list.append(section);
        }
      }
      if(initial.segment&&!offset){const x=(v.items||[]).find(y=>keyOf(y)===keyOf(initial.segment));if(x?.audio_available){play(x,x.start);initial.segment=null}}
      if(offset||v.next_offset!=null)pager.append(btn('上一页',()=>load(Math.max(0,offset-60),{paging:true}),'small', 'left'),el('span',(offset+1)+'–'+Math.min(offset+60,v.total)+' / '+v.total,'muted'),btn('下一页',()=>load(v.next_offset,{paging:true}),'small','right'));
      if(pager.childElementCount){pager.firstChild.disabled=!offset;pager.lastChild.disabled=v.next_offset==null}
      if(options.scroll!=null)requestAnimationFrame(()=>{if(alive())window.scrollTo({top:options.scroll,behavior:'instant'})});
      else if(options.paging||offset)list.scrollIntoView({block:'start'});
    }catch(e){if(alive()&&local===request){statusLine.textContent='读取失败';list.replaceChildren(empty('发言暂不可读取',err(e),'warning',btn('重试',()=>load(offset),'small','refresh')))}}
  }
  load(currentOffset,{scroll:initial.scroll});if(initial.view==='samples')setView('samples');
}


function vdContextPicker(input){
 const sel=el('select',undefined,'pc-picker');sel.setAttribute('aria-label','按关系与标签筛选');
 for(const t of ['全部关系与标签','未命名','亲人','公司','老板','同事','朋友','媒体','现实','待核对']){
  const o=el('option',t==='媒体'?'影视与广播':t==='现实'?'排除影视与广播':t);o.value=sel.options.length?t:'';sel.append(o)
 }
 sel.onchange=()=>{input.dataset.peopleGroup=sel.value;input.oninput?.()};
 return sel;
}
function vdContextCard(person,onSaved){
 const root=el('section',undefined,'pc-card'),body=el('div'),title=el('strong','人物小结');
 const head=add(el('div',undefined,'pc-head'),title);
 root.editProfile=openEditor;
 const tags=el('div',undefined,'pc-tags'),note=el('p',undefined,'pc-note');
 root.append(head,tags,note,body);
 let card=person.context||{},story={};
 const paint=()=>{
   tags.replaceChildren();
   for(const t of new Set([card.relation,...(card.tags||[])].filter(Boolean)))tags.append(el('span',t));
   if(card.nickname&&person.name)tags.append(el('span',card.nickname));
   if(card.use===false)tags.append(el('small','备注仅在人物页显示','muted'));
   if(card.suggested)tags.append(el('small','推测 · 待核对','muted'));
   if(card.media)tags.append(el('small','不计入个人经历','muted'));
   note.hidden=!card.note;note.textContent='人物备注 · '+(card.note||'');
   body.replaceChildren();
   if(story.story){
     body.append(el('p',story.story));
     const links=el('div',undefined,'pc-links'),audio=el('audio');audio.controls=true;audio.hidden=true;audio.preload='none';
     for(const x of story.clips||[]){
       const b=btn(x.clock+' 时',()=>{vdPauseOthers(audio);audio.hidden=false;audio.src=vdClipURL(x);audio.play().catch(()=>msg('暂时无法播放这段录音',true))},'small ghost','play');
       b.title=x.text;links.append(b)
     }
     body.append(links,audio);
   }else body.append(el('small','暂未形成可靠小结，仍可添加人物备注。','muted'));
 };
 paint();
 optional('/api/history/speakers/'+encodeURIComponent(person.id)+'/context',10000).then(data=>{
  if(!data)return;
  if((data.context?.revision||0)>=(card.revision||0))card=data.context||{};
  story=data.summary||{};paint()
 });
 return root;
 function openEditor(identity=person){
  const dialog=el('dialog',undefined,'pc-editor'),form=el('form');
  const close=()=>dialog.close();
  dialog.onclose=()=>dialog.remove();
  const heading=add(el('div',undefined,'pc-head'),el('h2','编辑人物'),btn('关闭',close,'small ghost'));
  heading.querySelector('button').type='button';
  form.append(heading,el('p',speakerLabel(person)+' · 仅本机保存','muted'));
  function field(label,value,placeholder,max,multi=false){
    const x=el(multi?'textarea':'input');x.value=value||'';x.placeholder=placeholder;x.maxLength=max;
    form.append(add(el('label',undefined,'pc-field'),el('span',label),x));return x
  }
  const input=field('确认姓名',identity.name,'未命名',100),names=el('datalist'),help=el('small','','muted');
  form.append(names,help);
 names.id='slNameDialogOptions';input.setAttribute('list',names.id);
 input.placeholder='输入或选择确认姓名';input.setAttribute('aria-label','确认姓名');help.setAttribute('aria-live','polite');
 const known=new Set();
 const hint=()=>{
   const duplicate=known.has(input.value.trim());
   help.textContent=duplicate?'已有同名人物，保存后会自动归并。':'留空可只整理档案。姓名相同会合并人物。';
   help.classList.toggle('sl-merge-warning',duplicate);
 };
 const fill=rows=>{
   names.replaceChildren();known.clear();
   for(const row of rows||[]){
     if(!row.name||row.id===identity.id||known.has(row.name.trim()))continue;
     const o=el('option');o.value=row.name.trim();known.add(o.value);names.append(o);
   }
   hint();
 };
 fill(speakerRosterRows);input.oninput=hint;
 confirmedNames(identity.identity_revision).then(rows=>{if(dialog.isConnected)fill(rows)}).catch(()=>{});
  const nick=field('档案称呼',card.nickname,'例如：项目负责人，不改动已确认姓名',40);
  const relation=field('与我的关系',card.relation,'输入或点选关系',20);
  const choices=el('div',undefined,'pc-tags');
  for(const t of ['亲人','配偶','朋友','同事','老板','客户','影视角色']){
   const b=btn(t,()=>{relation.value=t;
     const list=tagsList(),wasMedia=media.checked;
     media.checked=t==='影视角色';
     if(media.checked){list.delete('亲人');list.delete('公司');list.add('电视剧')}
     else if(wasMedia){for(const k of ['电视剧',...communityMediaTags])list.delete(k);if(card.suggested)nick.value=''}
     if(['老板','同事'].includes(t))list.add('公司');
     if(['亲人','配偶'].includes(t))list.add('亲人');
     fields.value=[...list].join('，')},'small ghost');
   b.type='button';choices.append(b)
  }
  form.append(choices);
  const fields=field('标签',card.tags?.join('，'),'公司、产品组、周会',210);
  const tagsList=()=>new Set(fields.value.split(/[,，、\n]+/).map(t=>t.trim()).filter(Boolean));
  const memo=field('人物备注',card.note,'这个人是谁、平时怎么称呼、常聊哪些事…',300,true);
  const check=(text,v)=>{const x=el('input');x.type='checkbox';x.checked=v;form.append(add(el('label',undefined,'pc-check'),x,el('span',text)));return x};
  const media=check('影视或广播，排除在个人经历之外',!!card.media);
  const use=check('回顾时参考这个人的称呼、关系、标签和备注',card.use!==false);
  const error=el('p','','pc-error'),save=el('button','保存人物档案','primary');save.type='submit';
  const read=()=>({revision:baseRevision,nickname:nick.value,relation:relation.value,tags:[...tagsList()],note:memo.value,use:use.checked,media:media.checked});
  const baseRevision=card.revision||0;
  let initial=JSON.stringify(read());
  const extra=el('div',undefined,'pc-tags');
  function action(label,fn){
   const b=btn(label,()=>{
    if((JSON.stringify(read())!==initial||input.value.trim()!==(identity.name||''))&&!confirm('放弃未保存的修改并继续？'))return;
    close();fn(identity)
   },'small ghost');b.type='button';extra.append(b)
  }
  if(identity.identity_revision!=null){if(identity.name)action('管理别名',identityAliases);action('合并人物',identityDialog)}
  form.append(extra,add(el('div',undefined,'pc-footer'),error,save));dialog.append(form);document.body.append(dialog);dialog.showModal();
  dialog.oncancel=e=>{if(save.disabled)e.preventDefault()};
  form.onsubmit=async e=>{
   e.preventDefault();error.textContent='';
   const label=input.value.trim(),rename=label!==(identity.name||''),payload=read(),dirty=JSON.stringify(payload)!==initial;
   if(rename&&!label){error.textContent='请保留已确认姓名或填写新姓名。';return}
   if(payload.tags.length>10){error.textContent='最多填写 10 个标签';return}
   if(rename&&dirty&&known.has(label)){error.textContent='同名会归并。请先单独保存姓名，再编辑合并后的档案。';return}
   if(rename&&!confirm('确认将「'+speakerLabel(identity)+'」命名为「'+label+'」？请先试听核对身份并取得同意。同名会自动归并。'))return;
   form.inert=true;save.disabled=true;
   let saved=false;
   try{
    if(dirty){
     const v=await postJSON('/api/history/speakers/'+encodeURIComponent(person.id)+'/context',payload);
     saved=true;initial=JSON.stringify(payload);
     person.context=card=v;
    for(const row of speakerRosterRows||[])if(row.id===person.id)row.context=v;
    paint();
    const picker=document.querySelector('.pc-picker');
    if(picker)for(const t of [v.relation,...v.tags])if(t&&![...picker.options].some(o=>o.value===t)){const option=el('option',t);option.value=t;picker.append(option)}
    for(const node of document.querySelectorAll('.sl-person-button'))if(node.dataset.personId===person.id)node.querySelector('.sl-person-name').textContent=speakerLabel(person);
    const h=root.closest('.sl-detail,.speaker-reader')?.querySelector('h1');if(h)h.textContent=speakerLabel(person);
    if(typeof speakerLibraryView!=='undefined'&&speakerLibraryView)speakerLibraryView.stale=true;
    }
    if(rename){
     const result=await postJSON('/api/history/speakers/'+encodeURIComponent(identity.id)+'/name',{name:label,confirmed:true,revision:identity.identity_revision});
     close();finishPersonName(identity,result,label,onSaved)
    }else{close();if(saved)msg('人物档案已保存')}
   }catch(ex){form.inert=false;error.textContent=(saved?"档案已保存，姓名未更新。":"")+err(ex);save.disabled=false}
  }
 }
}

