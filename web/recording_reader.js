
/* Recording reader: original timestamps, real media and a quiet reading hierarchy. */
const readerColors=['#8fbba4','#9db3d9','#c8a7d1','#d8b18d','#96c7cc','#c5c98e'];
const offsetClock=s=>{let n=Math.max(0,Math.floor(Number(s)||0));return n>=3600?stamp(n):String(Math.floor(n/60)).padStart(2,'0')+':'+String(n%60).padStart(2,'0')};
const hrText=h=>String(h).padStart(2,'0')+':00';
const hourTitle=h=>hrText(h)+' – '+(h===23?'24:00':hrText(h+1));
const readAssetPlay='/api/history/audio/';
const recordingAudioLabel=r=>r?.play||r?.has_audio||r?.audio_status==='available'?(r?.has_pending_audio?'含原音 · 待同步':'含原音'):r?.has_pending_audio||r?.audio_status==='pending'?'原音待同步':r?.audio_status==='unlocated'?'原音待定位':'仅文字';
function personTone(key){let hash=0;for(let l of String(key||''))hash=(hash*31+l.charCodeAt(0))>>>0;return readerColors[hash%readerColors.length]}
function readerAudioButton(label,fn,ic){let b=btn('',fn,'rd-control',ic);b.title=label;b.setAttribute('aria-label',label);return b}
/* Estimated reading positions: use actual segment bounds, never label these aligned. */
const rdGraphemes=typeof Intl.Segmenter==='function'?new Intl.Segmenter('zh',{granularity:'grapheme'}):null;
function estimateReadingUnits(text,start,end){
 const graphemes=rdGraphemes?Array.from(rdGraphemes.segment(String(text||'')),x=>x.segment):Array.from(String(text||''));
 if(!Number.isFinite(start)||!Number.isFinite(end)||end<=start)return [];
 const weights=graphemes.map(g=>/^\s+$/u.test(g)?0:/^[，、,；;：:]$/u.test(g)?.35:/^[。！？!?．.]$/u.test(g)?.65:/^\p{P}+$/u.test(g)?.15:1);
 const total=weights.reduce((a,b)=>a+b,0);if(!total)return [];
 let c=0;return graphemes.map((text,i)=>{let a=start+(end-start)*c/total;c+=weights[i];return {text,start:a,end:start+(end-start)*c/total}});
}
function estimatedText(text,start,end,seek,cls='rd-text',wallLabel=null){
 const original=text;text=displayTerms(text);
 const p=el('p',String(text||''),cls),units=seek?estimateReadingUnits(text,start,end):[];
 if(original!==text)p.title='原始转录：'+original;
 if(!units.length)return p;
 p.replaceChildren(...units.map(x=>{let span=el('span',x.text,'rd-word');span.dataset.wordStart=x.start;span.dataset.wordEnd=x.end;if(wallLabel)span.dataset.seekHint='从此处播放 · 约 '+wallLabel(x.start);return span}));
 p.classList.add('rd-seekable');p.title=wallLabel?'点按文字，从估算位置回听':'点击文字估算定位到原音';p.tabIndex=0;p.setAttribute('aria-keyshortcuts','Enter Space');
 p.onclick=e=>{if(getSelection()?.toString())return;let t=Number(e.target.closest('.rd-word')?.dataset.wordStart);seek(Number.isFinite(t)?Math.min(t,end-.001):start)};
 p.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();seek(start)}};
 return p;
}
const rdHighlighted=new WeakMap();
function highlightEstimated(row,time){
 let state=rdHighlighted.get(row);
 if(!state){state={words:row.querySelectorAll('.rd-word'),current:null};rdHighlighted.set(row,state)}
 let old=state.current,next=null;
 if(time!=null){
  if(old&&Number(old.dataset.wordStart)<=time&&time<Number(old.dataset.wordEnd))return;
  let lo=0,hi=state.words.length;
  while(lo<hi){let mid=(lo+hi)>>1;if(Number(state.words[mid].dataset.wordEnd)<=time)lo=mid+1;else hi=mid}
  if(lo<state.words.length&&Number(state.words[lo].dataset.wordStart)<=time)next=state.words[lo];
 }
 state.current=next;
 if(old!==next){old?.classList.remove('rd-word-active');next?.classList.add('rd-word-active')}
}
function mediaDesk({total=0,clips=[],hasPending=false,url=null,sha=null,onTime=()=>{},onUnavailable=()=>{},hourStyle=false,hour=0}={}){
 let wrap=el('section',undefined,'rd-player player-panel'),audio=el('audio');audio.preload='none';audio.hidden=true;if(hourStyle)wrap.classList.add('rd-hour-player');let alive=true,current=null,pending=null,position=0,seekVersion=0;
 let validTotal=Number(total)||0;let scrubbing=false;let rail=el('div',undefined,'rd-rail'),range=el('input');range.type='range';range.min=0;range.max=Math.max(1,validTotal);range.step=.1;range.value=0;range.setAttribute('aria-label','录音进度');let needle=el('i',undefined,'rd-needle'),coverage=el('div',undefined,'rd-coverage'),clock=el('strong','00:00','rd-time'),length=el('span',offsetClock(validTotal),'rd-duration'),status=el('span',clips.length||url?'点击进度条或文字播放':'本小时未缓存音频','rd-status'),detail=el('div',undefined,'rd-controls'),rate=el('select');rate.setAttribute('aria-label','播放速度');for(let x of [.75,1,1.25,1.5,1.75,2]){let o=el('option',x+'×');o.value=x;rate.append(o)}rate.value='1';rate.onchange=()=>audio.playbackRate=Number(rate.value);
 const wall=el('span','','rd-wall-clock'),locate=btn('定位原文',()=>onTime(position,true,current?.sha,true),'rd-text-button rd-locate');
 locate.hidden=true;
 function report(message,mode='ready'){
  wrap.dataset.playback=mode;
  if(status.textContent!==message)status.textContent=message;
  wrap.classList.toggle('rd-status-visible',mode==='error');
  let action=pending?'取消加载':audio.paused?'播放':'暂停';
  toggle.title=action;toggle.setAttribute('aria-label',action);
  toggle.classList.toggle('is-playing',!audio.paused);
  toggle.replaceChildren(icon(pending||!audio.paused?'pause':'play'));
  locate.hidden=!current||mode==='error';
 }
 function clipAt(t){
  return clips.find(s=>t>=s.hour_start&&t<s.hour_end);
 }
 let toggle=btn('',()=>{
  if(pending){++seekVersion;pending=null;audio.pause();report('已暂停','paused');return}
  if(!audio.paused){audio.pause();return}
  let t=position,clip=current&&t>=current.hour_start&&t<current.hour_end?current:null;
  if(url&&validTotal&&t>=validTotal-.001)t=0;
  if(!url&&!clip&&!clipAt(t))t=(clips.find(c=>c.hour_start>=t)||clips[0])?.hour_start??t;
  seek(t,true,t===position?clip:null)
 },'rd-play','play');
 paths.pause='M9 5v14 M15 5v14';
 let derived=btn('本机重转录',()=>{if(current?.sha){stop();openHistory(current.sha,0,Math.max(0,current.file_start+position-current.hour_start),()=>showPage('records'))}},'rd-text-button','right');derived.hidden=true;
 let follow=el('input');follow.type='checkbox';follow.checked=true;let followLabel=add(el('label',undefined,'rd-follow'),follow,el('span','跟随文字'));
 function setPosition(t){
  position=Math.max(0,Math.min(validTotal||t,Number(t)||0));
  range.value=position;
  const percent=(100*position/(validTotal||1))+'%';
  needle.style.left=percent;range.style.setProperty('--rd-progress',percent);
  const next=offsetClock(position),point=hourStyle?hourWallClock(hour,position):next;
  if(clock.textContent!==next)clock.textContent=next;
  if(wall.textContent!==point){wall.textContent=point;range.setAttribute('aria-valuetext',point)}
  onTime(position,follow.checked&&!audio.paused&&!scrubbing&&!pending,scrubbing?clipAt(position)?.sha:current?.sha);
 }
 function renderCoverage(){coverage.replaceChildren();coverage.setAttribute('aria-hidden','true');for(let c of clips){let i=el('span');i.style.left=(100*c.hour_start/(validTotal||1))+'%';i.style.width=(100*(c.hour_end-c.hour_start)/(validTotal||1))+'%';coverage.append(i)}if(url){let i=el('span');i.style.width='100%';coverage.append(i)}}
 function selectClip(c){current=c;derived.hidden=!!url||!c?.sha;}
 function playPending(){
  if(!pending||!alive||!audio.isConnected||audio.readyState<1||audio.currentSrc!==pending.src)return;
  const target=pending;pending=null;
  audio.currentTime=Math.min(Math.max(0,target.file),Number.isFinite(audio.duration)?audio.duration:target.file);
  if(!target.play){audio.pause();report('已暂停','paused');return}
  audio.play().then(()=>{
   if(alive&&target.version===seekVersion&&!audio.paused)report('正在播放','playing');
  }).catch(()=>{
   if(alive&&target.version===seekVersion)report('请点播放继续','error');
  });
 }
 function stop(){++seekVersion;pending=null;audio.pause();if(current)report('已暂停','paused')}
 function seek(t,play=true,explicit=null){
  if(!alive)return;
  const version=++seekVersion,n=Math.max(0,Math.min(validTotal||t,Number(t)||0));
  const c=explicit||clipAt(n)||(url?{url,sha,hour_start:0,hour_end:validTotal||Infinity,file_start:0,file_end:validTotal||Infinity}:null);
  if(!c){
   pending=null;selectClip(null);audio.pause();
   if(audio.hasAttribute('src')){audio.removeAttribute('src');audio.load()}
   setPosition(n);report('此处无原音，点播放可跳至有声处','error');onUnavailable();return;
  }
  const src=c.url||'/api/parity/archive-audio/'+encodeURIComponent(c.sha);
  selectClip(c);
  pending={file:c.file_start+(n-c.hour_start),play,src:new URL(src,location.href).href,version};
  setPosition(n);report('正在定位原音…','loading');
  if(audio.getAttribute('src')!==src||audio.error){audio.pause();audio.src=src;audio.load()}
  else if(audio.readyState>=1)playPending();
 }
 function seekRow(row,target=row.offset){
  const c=row.play&&clips.find(x=>x.sha===row.play.sha&&row.offset>=x.hour_start&&row.offset<x.hour_end);
  if(!c){stop();report('该段没有可定位的原音','error');return}
  seek(Math.max(row.offset,Math.min(target,c.hour_end-.001)),true,c);
 }
 range.addEventListener('pointerdown',()=>{scrubbing=true});
 range.addEventListener('input',()=>{setPosition(Number(range.value))});
 range.addEventListener('change',()=>{scrubbing=false;seek(Number(range.value),!audio.paused)});
 for(let event of ['pointerup','pointercancel','lostpointercapture','blur'])range.addEventListener(event,()=>{scrubbing=false});
 audio.addEventListener('loadedmetadata',()=>{
  if(!alive)return;
  audio.playbackRate=Number(rate.value);
  if(!validTotal&&url&&Number.isFinite(audio.duration)){
   validTotal=audio.duration;range.max=validTotal;length.textContent=offsetClock(validTotal);
   if(current){current.hour_end=validTotal;current.file_end=validTotal}
   renderCoverage();
  }
  playPending()
 });
 function finish(){
  const end=current.hour_end,next=clips.find(c=>c!==current&&c.hour_start>=end&&c.hour_start-end<.5);
  audio.pause();
  if(next){seek(next.hour_start,true,next);return}
  setPosition(end);report('已到原音末尾','ended');
 }
 audio.addEventListener('timeupdate',()=>{
  if(!alive||!current||pending||scrubbing||audio.error)return;
  const t=current.hour_start+audio.currentTime-current.file_start;
  if(t>=current.hour_end){finish();return}
  setPosition(t);
 });
 let animation=0,lastFrame=0;
 function frame(t){
  if(!alive||audio.paused||!current)return;
  if(t-lastFrame>50&&!pending&&!scrubbing){
   lastFrame=t;let value=current.hour_start+audio.currentTime-current.file_start;
   if(value<current.hour_end)setPosition(value);
  }
  animation=requestAnimationFrame(frame)
 }
 audio.addEventListener('playing',()=>{
  if(!alive||audio.paused||pending)return;
  report('正在播放','playing');setPosition(position);
  cancelAnimationFrame(animation);animation=requestAnimationFrame(frame);
 });
 audio.addEventListener('waiting',()=>{if(alive&&!audio.paused&&!pending)report('原音缓冲中…','loading')});
 audio.addEventListener('pause',()=>{
  if(!audio.paused)return;
  cancelAnimationFrame(animation);
  if(alive&&current&&!pending&&!audio.ended&&!audio.error&&wrap.dataset.playback!=='ended')report('已暂停','paused');
 });
 audio.addEventListener('ended',()=>{if(alive&&current&&!pending&&audio.ended&&wrap.dataset.playback!=='ended')finish()});
 audio.addEventListener('error',()=>{
  if(alive&&(current||url)&&(!pending||!audio.currentSrc||audio.currentSrc===pending.src)){
   pending=null;report('原音无法读取，文字仍可查看','error');
  }
 });
 renderCoverage();rail.append(coverage,needle,range);status.setAttribute('role','status');
 let fromHead=btn('从头播放',()=>seek(url?0:(clips[0]?.hour_start??0),true),'small ghost'),timeDisplay=add(el('div',undefined,'rd-timing'),clock,el('span','/'),length);
 if(hourStyle){
  const info=el('details',undefined,'rd-player-info');
  info.append(add(el('summary'),el('span','回听设置'),el('span','⌄')),add(el('div',undefined,'rd-player-info-menu'),followLabel,derived,el('small','字词位置依照段落时长估算。')));
  info.onkeydown=e=>{if(e.key==='Escape'){info.open=false;info.querySelector('summary').focus()}};
  info.onfocusout=e=>{if(e.relatedTarget&&!info.contains(e.relatedTarget))info.open=false};
  fromHead.classList.add('rd-restart');
  fromHead.setAttribute('aria-label','从头播放');fromHead.title='从头播放';
  paths.rdRestart='M5 5v14 M19 5 8 12l11 7z';
  fromHead.prepend(icon('rdRestart'));
  detail.append(toggle,timeDisplay,rail,fromHead,rate,info);
  wrap.append(audio,detail,add(el('div',undefined,'rd-player-foot'),wall,status,locate));
 }
 else{detail.append(fromHead,toggle,timeDisplay,el('div',undefined,'spacer'),rate,followLabel);let ruler=el('div',undefined,'rd-ruler');if(!url)for(let i=0;i<=4;i++)ruler.append(el('span',i*15+':00'));wrap.append(audio,rail,detail,add(el('div',undefined,'rd-player-foot'),status,derived));}
 const emptyTitle=el('strong'),emptyText=el('p',undefined,'muted'),emptyAudio=add(el('div',undefined,'rd-noaudio-note'),icon('wave'),add(el('div'),emptyTitle,emptyText));wrap.append(emptyAudio);function refreshControls(){let unavailable=!url&&!clips.length;wrap.classList.toggle('rd-noaudio',unavailable);emptyAudio.hidden=!unavailable;emptyAudio.style.display=unavailable?'':'none';emptyTitle.textContent=hasPending?'原音待同步':'仅保留文字';emptyText.textContent=hasPending?'已发现源音频，下载校验完成后此处可直接试听。':'本小时暂无可定位的原始音频。';for(let e of [toggle,range,rate,follow,...detail.querySelectorAll('.rd-control')])e.disabled=unavailable;if(unavailable)status.textContent=hasPending?'原音待同步':'本小时未缓存原音';else if(!current){wall.textContent=hourStyle?hourWallClock(hour,position):'';report('点文字回听 · 字词位置为估算')}}refreshControls();
 // Remove old media and pending work when navigating to a different recording.
 let observer=new MutationObserver(()=>{if(!wrap.isConnected){alive=false;++seekVersion;pending=null;audio.pause();audio.removeAttribute('src');audio.load();observer.disconnect()}});queueMicrotask(()=>{if(wrap.isConnected)observer.observe(document.body,{childList:true,subtree:true})});
 return {a:audio,wrap,seek,seekRow,follow,setClips(next,waiting){clips=next;hasPending=!!waiting;if(hourStyle&&clips.length){validTotal=Math.max(...clips.map(c=>Number(c.hour_end)||0));range.max=Math.max(1,validTotal);length.textContent=offsetClock(validTotal);setPosition(Math.min(position,validTotal))}renderCoverage();refreshControls()},attach(f){onTime=f},stop,get position(){return position}};
}
function connectReadingPlayer(desk,list){
 let activeSet=new Set(),last=null,rows=[];
 function collect(){
  rows=Array.from(list.querySelectorAll('[data-rd-start]'),node=>({node,start:Number(node.dataset.rdStart),end:Number(node.dataset.rdEnd),sha:node._rdSha}));
  activeSet.clear();last=null;
  if(desk.a.hasAttribute('src')&&desk.wrap.dataset.playback!=='error')update(desk.position,false,lastSha);
 }
 let lastSha=null;
 const observer=new MutationObserver(collect);observer.observe(list,{childList:true});collect();
 function update(time,follow,sha,force=false){
  lastSha=sha;
  const next=new Set();
  for(const row of rows)if(row.start<=time&&time<row.end&&(!row.sha||row.sha===sha))next.add(row.node);
  for(const row of activeSet)if(!next.has(row)){row.classList.remove('reading-active');highlightEstimated(row,null)}
  for(const row of next){if(!activeSet.has(row))row.classList.add('reading-active');highlightEstimated(row,time)}
  activeSet=next;
  const first=next.values().next().value;
  if(force&&!first){msg('当前位置没有对应原文，可检查筛选条件或原稿来源。');return}
  if(first&&follow&&(force||first!==last)){
   const b=first.getBoundingClientRect(),bottom=desk.wrap.getBoundingClientRect().top;
   if(force||b.top<75||b.bottom>Math.min(bottom,innerHeight)-12)first.scrollIntoView({block:'center',behavior:'auto'});
  }
  last=follow?first:null;
 }
 desk.attach(update);
 desk.follow.onchange=()=>{if(desk.follow.checked&&!desk.a.paused)update(desk.position,true,lastSha,true)};
}
// Keep existing entry points and edit/correction controls, with a common polished player.
const originalPlayer=player;
player=function(url,title){let sha=url.startsWith(readAssetPlay)?url.slice(readAssetPlay.length):null;let d=mediaDesk({url,sha});d.a._recordDesk=d;d.wrap.classList.add('rd-single');d.wrap.insertBefore(add(el('div',undefined,'rd-player-label'),icon('wave'),el('span',title)),d.wrap.firstChild);d.a.preload='metadata';d.a.src=url;return d};
const oldJump=jump;
jump=function(a,t){if(a?._recordDesk){a._recordDesk.seek(Number(t)||0,true);return}oldJump(a,t)};
// Never use a raw cluster label, opaque id or biometric prediction as a confirmed name.
function rdIdentity(r,hourRow=false){
 const source=r.identity_source||'';
 if(source==='non_speech')return {kind:'non_speech',key:'__sound__',label:'非语音标记',state:'',number:null,id:null,name:''};
 const number=Number.isSafeInteger(r.speaker_number)&&r.speaker_number>0?r.speaker_number:null;
 const id='display_global_id' in r?r.display_global_id:r.global_id;
 let name='display_name' in r?r.display_name:(r.confirmed_name||r.recognized_name||(hourRow?r.speaker:r.name));
 name=String(name||'').trim();
 if(name===String(id)||/^(?:unknown|未知(?:说话人)?|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[a-f0-9]{32,})$/i.test(name))name='';
 if((source==='w2v_anonymous'&&!r.corrected)||/^vdw-\d+$/i.test(name))name='';
 const inferred=!r.corrected&&source!=='human_confirmed'&&(source==='approved_reference_overlay'||!!r.recognized_name);
 let kind='anonymous',state='匿名',detail='未匹配到已确认姓名，编号用于区分说话人。';
 if(r.profile_media&&!r.corrected){
  state=r.profile_guess?'疑似影视 / 广播':'影视 / 广播';detail='档案标记的外放内容，不用于个人经历。';
 }else if(name&&inferred){
  kind='inferred';state='声纹识别';
  detail='由声纹自动匹配，尚未人工确认。';
 }else if(name&&(r.corrected||r.confirmed_name||source==='human_confirmed')){
  kind='confirmed';state='已确认';detail=r.corrected?'此段由人工纠正。':'此姓名已人工确认。';
 }else if(name){
  kind='labelled';state='';detail='原稿中的说话人标注。';
 }else if(r.corrected){
  state='已标为匿名';detail='此段已手动标为未知说话人。';
 }else if(source==='w2v_pending'){
  kind='pending';state='声纹待处理';detail='新录音或参考样本有变化，姓名将在重新核验后显示。';
 }else if(source==='b6_pending'||source==='b6_held'||source==='b6_abstained'){
  state=source==='b6_pending'?'声纹待处理':source==='b6_held'?'声纹待复核':'身份待核';
  detail='此段暂无可确认的姓名。';
 }
 return {number,id,name,kind,state,detail};
}
function rdIdentityBadge(identity){
 if(!identity.state)return null;
 const badge=el('small',identity.state,'rd-identity');
 badge.dataset.identity=identity.kind;badge.title=identity.detail;
 return badge;
}
segmentView=function(s,a,actions=[]){
 const time=Number(s.start),end=Number(s.end),identity=rdIdentity(s);
 const {number,id,name}=identity;
 const marker=identity.kind==='non_speech';
 const key=number?'person:'+number:s.speaker?JSON.stringify([s.segment_ref?.model??null,s.segment_ref?.chunk_index??null,s.speaker]):id||'';
 const row=el('article',undefined,'rd-line segment'),ts=el('span',offsetClock(time),'rd-stamp');
 const labels=a._recordSpeakerLabels??=new Map();
 if(!marker&&key&&!labels.has(key))labels.set(key,'说话人 '+(number||labels.size+1));
 const labelName=name||labels.get(key)||'未知说话人';
 if(marker)row.classList.add('rd-sound-marker');
 const label=marker?el('span',identity.label,'rd-sound-label'):id?btn(labelName,()=>openSpeakerReader({id,name:name||null,speaker_number:number}),'rd-person rd-person-link'):el('span',labelName,'rd-person');
 label.style.setProperty('--speaker',personTone(key||name));
 const p=estimatedText(s.text||'',time,end,t=>jump(a,t));
 const body=add(el('div',undefined,'rd-line-body'),add(el('div',undefined,'rd-speaker-head'),label,rdIdentityBadge(identity),el('div',undefined,'spacer'),marker?null:add(el('div',undefined,'rd-line-actions'),actions)),p);
 row.append(ts,body);
 row.dataset.rdColor=personTone(key||name);row.dataset.rdStart=time;
 row.dataset.rdEnd=Number.isFinite(end)&&end>time?end:time+.5;row.dataset.start=time;row.dataset.end=row.dataset.rdEnd;
 return row;
};
bindActive=function(a,list){list.classList.add('rd-transcript');if(a._recordDesk){let desk=a._recordDesk;if(desk.wrap.parentNode===list.parentNode)list.after(desk.wrap);connectReadingPlayer(desk,list)}};
let hourAudioScope='all',hourSelection=null;
const priorArchiveReader=renderPhone,priorSelectArchiveRecord=selectArchiveRecord;
selectArchiveRecord=function(r){if(r.kind==='transcript'&&sourceDay(r)&&sourceTime(r)!=='—'){let f=filters.records;f.date=sourceDay(r);f.month=f.date.slice(0,7);f.kind='transcript';f.hour='';f.q='';f.mode='keyword';f.offset=0;f.selectedId=r.id;hourSelection={date:f.date,hour:Number(sourceTime(r).slice(0,2)),record:r.id};hourAudioScope='all';showPage('records')}else priorSelectArchiveRecord(r)};
renderPhone=async function(page='records',token=seq){let f=filters[page];if(page==='records'&&f.kind==='transcript'&&!f.q&&f.mode==='keyword'&&f.date!=='undated')return renderHourArchive(token);return priorArchiveReader(page,token)};
/* Hour reading follows one continuous paper: summary, highlights, original. */
paths.hourSpeaker='M3 9h4l5-4v14l-5-4H3z M16 8a6 6 0 0 1 0 8 M19 5a10 10 0 0 1 0 14';paths.hourBookmark='M6 3h12v18l-6-4-6 4z';
const hourDateLabel=value=>{let [y,m,d]=String(value||'').split('-');return y&&m&&d?`${y}年${+m}月${+d}日`:'选择日期'};
const hourDuration=value=>{let n=Math.max(0,Math.round(Number(value)||0)),m=Math.floor(n/60),seconds=n%60;return seconds?`${m}分${seconds}秒`:`${m}分钟`};
function hourWallClock(hour,offset){let t=Math.max(0,Math.floor(hour*3600+Number(offset||0)));return [Math.floor(t/3600)%24,Math.floor(t/60)%60,t%60].map(n=>String(n).padStart(2,'0')).join(':')}
function hourSourceClock(value,hour,offset){let m=String(value||'').match(/[T ](\d\d:\d\d(?::\d\d)?)/);return m?m[1].length===5?m[1]+':00':m[1]:Number.isFinite(Number(offset))&&offset!=null?hourWallClock(hour,offset):'—'}
function hourTopic(version,saved=[]){let first=String(version?.text||'').split(/\n/).find(t=>t.trim())||'',heading=first.match(/^#{1,4}\s+(.+)/)?.[1]?.trim()||(version?.text?.includes('\n\n')?first:'');if(heading&&heading.length<=40&&!/^(?:小时|本小时|本地|AI|会议)?(?:总结|回顾|摘要)(?:\s|$|[:：])/i.test(heading))return heading;let title=saved.find(x=>x.title&&String(x.title).length<=40)?.title;return title||''}
async function renderHourArchive(token){
 const f=filters.records,c=$('content'),index=el('aside',undefined,'archive-index rd-index'),body=el('section',undefined,'reader-pane rd-reader'),list=el('div',undefined,'record-index-list rd-hour-list'),pager=el('div',undefined,'index-pager'),count=el('div',undefined,'rd-index-count'),filtersTop=el('div',undefined,'rd-index-filters');
 let search=el('input');search.type='search';search.placeholder='搜索全部录音';search.value=f.q;search.setAttribute('aria-label','搜索全部录音');search.onkeydown=e=>{if(e.key==='Enter'){f.q=search.value.trim();f.offset=0;renderPhone('records',++seq)}};
 let kindsSel=el('select');kindsSel.setAttribute('aria-label','记录类型');for(let [v,t] of Object.entries(kinds)){let o=el('option',t);o.value=v;kindsSel.append(o)}kindsSel.value='transcript';kindsSel.onchange=()=>{f.kind=kindsSel.value;f.offset=0;f.selectedId=null;renderPhone('records',++seq)};
 let audioSel=el('select');audioSel.setAttribute('aria-label','筛选录音音频');for(let [v,t] of [['all','全部小时'],['with','有可播原音'],['pending','原音待同步'],['without','仅文字档案']]){let o=el('option',t);o.value=v;audioSel.append(o)}audioSel.value=hourAudioScope;audioSel.onchange=()=>{hourAudioScope=audioSel.value;f.offset=0;hourSelection=null;renderPhone('records',++seq)};
 const switchDate=v=>{f.date=v;f.month=(v&&v!=='undated')?v.slice(0,7):f.month;f.hour='';f.offset=0;f.selectedId=null;hourSelection=null;renderPhone('records',++seq)};
 const dateInput=el('input');dateInput.type='date';dateInput.value=f.date||'';dateInput.setAttribute('aria-label','日期筛选');dateInput.onchange=()=>switchDate(dateInput.value);let dateDisplay=el('span',f.date?hourDateLabel(f.date):'选择日期');let datePicker=btn('',()=>{try{dateInput.showPicker?.()}catch{dateInput.focus()}},'rd-date-picker');datePicker.append(dateDisplay,el('span','⌄','rd-date-chevron'));datePicker.setAttribute('aria-label','选择日期');let previous=readerAudioButton('前一天',()=>switchDate(shiftDay(dateInput.value||dkey(new Date()),-1)),'left');
 const following=readerAudioButton('后一天',()=>switchDate(shiftDay(dateInput.value||dkey(new Date()),1)),'right');
 filtersTop.append(add(el('div',undefined,'rd-date-head'),previous,add(el('div',undefined,'rd-date-field'),datePicker,dateInput),following));
 let filterMore=el('details',undefined,'rd-index-more');filterMore.append(el('summary','查找与筛选'),add(el('div',undefined,'rd-index-search'),search,readerAudioButton('搜索',()=>{f.q=search.value.trim();f.offset=0;renderPhone('records',++seq)},'search')),add(el('div',undefined,'rd-index-selects'),kindsSel,audioSel),add(el('div',undefined,'rd-index-more-actions'),btn('今天',()=>switchDate(dkey(new Date())),'rd-text-button'),btn('全部',()=>switchDate(''),'rd-text-button'),btn('本地录音',()=>showPage('local'),'rd-text-button'),btn('未标日期',()=>switchDate('undated'),'rd-text-button')));filterMore.open=hourAudioScope!=='all';const indexTop=add(el('div',undefined,'rd-index-top'),filtersTop,filterMore);
 index.append(indexTop,list,pager,count);let layout=add(el('div',undefined,'reader-layout rd-layout rd-hour-layout'),index,body);c.replaceChildren(add(el('section',undefined,'archive-page hour-design'),layout));body.append(loading());list.append(loading());let readerEpoch=0,desk=null,axisCollapsed=false;const hourURL=h=>'/api/parity/hour-reader?date='+encodeURIComponent(h.date)+'&hour='+h.hour;let knownHour=f.hour!==''?Number(f.hour):hourSelection?.date===f.date?hourSelection.hour:null;let preload=f.date&&knownHour!==null&&Number.isInteger(knownHour)?{date:f.date,hour:knownHour,promise:api(hourURL({date:f.date,hour:knownHour})).catch(()=>null)}:null;
 async function openHour(h,button,scroll=false){
  let local=++readerEpoch;f.hour=String(h.hour);if(desk){desk.stop();desk.wrap.remove()}desk=null;hourSelection={date:h.date,hour:h.hour,record:hourSelection?.date===h.date&&hourSelection?.hour===h.hour?hourSelection.record:null};let selectedRecord=hourSelection.record;
  list.querySelectorAll('.record-index-row').forEach(x=>{x.classList.toggle('active',x===button);x.setAttribute('aria-pressed',String(x===button))});body.replaceChildren(loading());
  if(scroll){hourSelection.record=null;selectedRecord=null;body.scrollIntoView({block:'start'});revealHour(button,false)}
  const summaryKey=new URLSearchParams({granularity:'hour',day:h.date,hour:h.hour,quick:true}).toString();const fetchSummary=()=>api('/api/insights/summary/versions?'+summaryKey);
  try{
   let data=null;if(preload?.date===h.date&&preload.hour===h.hour){let request=preload.promise;preload=null;data=await request}if(token!==seq||local!==readerEpoch)return;if(!data)data=await api(hourURL(h));if(token!==seq||local!==readerEpoch)return;
   let primary=data.records||[],original=data.original_records||primary,records=primary,trans=records.filter(x=>x.kind==='transcript'),clips=(data.clips||[]).sort((a,b)=>a.hour_start-b.hour_start),hasPending=!!data.has_pending_audio;
   let named=new Map(),anon=new Map(),sourceInfo=data.transcript_sources||{},sourceChoice=selectedRecord&&!primary.some(r=>r.id===selectedRecord)&&original.some(r=>r.id===selectedRecord)?'phone':'local';if(sourceChoice==='phone'){records=original;trans=records.filter(x=>x.kind==='transcript')}
   const identities=new WeakMap();
   const identityFor=r=>identities.get(r);
   function rawPersonKey(r){
    const key=r.raw_speaker_key||(!r.display_global_id&&!r.global_id?r.speaker_key:null);
    return key?JSON.stringify([r.play?.sha,r.segment_ref?.model,r.segment_ref?.chunk_index,key]):null;
   }
   function personKey(r){return identityFor(r)?.key||'__unknown__'}
   const speechRow=r=>r.identity_source!=='non_speech';
   const speechCount=rows=>rows.reduce((sum,r)=>sum+Number(r.kind==='transcript'&&speechRow(r)),0);
   function buildPeople(){
    named.clear();anon.clear();
    // Keep legacy numbering independent of filters, edits and the order of named turns.
    const stable=new Map(),reserved=new Set(trans.filter(speechRow).map(r=>r.speaker_number).filter(Number.isSafeInteger));
    let next=1;
    for(const r of trans){
     const identity=rdIdentity(r,true),{number,id,name}=identity;
     if(!speechRow(r)){identities.set(r,identity);continue}
     const raw=rawPersonKey(r)||(!name&&id?'legacy:'+id:null);
     if(raw&&!stable.has(raw)){
      while(reserved.has(next))++next;
      stable.set(raw,number||next++);
     }
     const labelNumber=number||stable.get(raw);
     const key=name?(id?'named:'+id:'label:'+name):number?'number:'+number:raw||'__unknown__';
     const label=name||r.profile_label||(labelNumber?'说话人 '+labelNumber:'未知说话人');
     if(name)named.set(key,label);
     else if(key!=='__unknown__')anon.set(key,label);
     identities.set(r,{...identity,key,label});
    }
   }
   function peopleLabel(){
    const parts=[];
    if(named.size)parts.push(named.size+' 个姓名');
    if(anon.size)parts.push(anon.size+' 个匿名组');
    return parts.join(' · ')||(trans.length&&!trans.some(speechRow)?'仅非语音标记':'说话人未确认');
   }
   buildPeople();
   function audioDuration(){let merged=[];for(let span of clips.slice().sort((a,b)=>a.hour_start-b.hour_start)){let p=merged.at(-1);if(p&&span.hour_start<=p[1])p[1]=Math.max(p[1],span.hour_end);else merged.push([span.hour_start,span.hour_end])}return merged.reduce((n,x)=>n+x[1]-x[0],0)}
   function audioLabel(){return clips.length?hourDuration(audioDuration())+(hasPending?' · 部分待同步':''):hasPending?'原音待同步':'仅文字'}
   let title=el('span',''),audioSummary=el('span',audioLabel()),peopleSummary=el('span',peopleLabel()),highlightCount=el('span','— 个重点');
   let dateParts=h.date.split('-'),dateLine=add(el('div',undefined,'rd-document-date'),el('span',dateParts[0]+'年','rd-date-year'),el('span',Number(dateParts[1])+'月'+Number(dateParts[2])+'日','rd-date-day'));
   let axisToggle=readerAudioButton(axisCollapsed?'展开时间轴':'收起时间轴',()=>{axisCollapsed=!axisCollapsed;layout.classList.toggle('rd-axis-hidden',axisCollapsed);axisToggle.setAttribute('aria-expanded',String(!axisCollapsed));if(!axisCollapsed)revealHour(button);axisToggle.title=axisCollapsed?'展开时间轴':'收起时间轴';axisToggle.setAttribute('aria-label',axisToggle.title);axisToggle.replaceChildren(icon(axisCollapsed?'right':'left'))},axisCollapsed?'right':'left');axisToggle.classList.add('rd-axis-toggle');dateLine.prepend(axisToggle);
   axisToggle.setAttribute('aria-expanded',String(!axisCollapsed));
   dateLine.append(btn('返回时光',()=>showPage('overview'),'rd-text-button rd-back-time','left'));
   let bar=el('nav',undefined,'rd-tabs'),header=add(el('header',undefined,'rd-hero'),dateLine,add(el('div',undefined,'rd-title-row'),add(el('h1',undefined,'rd-hour-title'),el('span',hourTitle(h.hour)),title),bar),add(el('div',undefined,'rd-meta'),add(el('span',undefined,'rd-meta-item'),icon('timeline'),el('span',hourDateLabel(h.date))),add(el('span',undefined,'rd-meta-item'),icon('clock'),audioSummary),add(el('span',undefined,'rd-meta-item'),icon('people'),peopleSummary),add(el('span',undefined,'rd-meta-item'),icon('hourBookmark'),highlightCount)));
   const summarySection=el('section',undefined,'rd-reading-section rd-overview-summary'),highlightSection=el('section',undefined,'rd-reading-section rd-overview-highlights'),transcriptSection=el('section',undefined,'rd-reading-section rd-original-section');summarySection.id='hourSummary';highlightSection.id='hourHighlights';transcriptSection.id='hourTranscript';
   bar.setAttribute('aria-label','本小时目录');
   const extras=data.gap_readings||[],supplement=el('section',undefined,'rd-reading-section rd-gap-checks');
   const tabsList=[['总结',summarySection],['重点',highlightSection],['原文',transcriptSection]];
   if(extras.length){
    tabsList.push(['补录',supplement]);supplement.id='hourSupplement';
    supplement.append(el('h2','1.7B 补录 · '+extras.length+' 条'),el('p','Qwen3-ASR 1.7B 从原音空档识别，已按时间插入原文。点击时间回听。','rd-quiet'));
    for(const x of extras){
     const stamp=btn(hourWallClock(h.hour,x.offset),()=>playerRef.seekRow(x),'rd-highlight-time');
     supplement.append(add(el('article',undefined,'rd-highlight-row'),stamp,el('p',displayTerms(x.text))))
    }
   }
   let tabButtons=[];for(let [i,[label,node]] of tabsList.entries()){let b=btn(label,()=>{tabButtons.forEach(x=>{x.classList.toggle('active',x===b);x.setAttribute('aria-current',x===b?'location':'false')});node.scrollIntoView({block:'start',behavior:matchMedia('(prefers-reduced-motion: reduce)').matches?'auto':'smooth'})},'rd-doc-tab');b.classList.toggle('active',i===0);b.setAttribute('aria-current',i===0?'location':'false');bar.append(b);tabButtons.push(b)}
   let scope='all',who='',query='',kind='',out=el('div',undefined,'rd-transcript'),match=el('span',undefined,'rd-match'),q=el('input');q.type='search';q.placeholder='查找本小时发言';q.setAttribute('aria-label','查找本小时发言');let audioFilter=el('select');audioFilter.setAttribute('aria-label','筛选原音');for(let [v,t] of [['all','全部段落'],['with','有可播原音'],['pending','原音待同步'],['without','仅文字或未定位']]){let o=el('option',t);o.value=v;audioFilter.append(o)}let people=el('select');people.setAttribute('aria-label','筛选说话人');
   const peopleKeys=new Map();
   const focusVoice=f.voiceFocus;
   f.voiceFocus=null;
   if(focusVoice?.day===h.date&&focusVoice.hour===Number(h.hour)){
    const person=focusVoice.number&&trans.find(r=>r.speaker_number===focusVoice.number);
    if(person)who=personKey(person);
    if(['anonymous','inferred','confirmed'].includes(focusVoice.kind))kind=focusVoice.kind;
   }
   function refreshPeople(){
    const all=el('option','全部说话人');all.value='';people.replaceChildren(all);peopleKeys.clear();
    const options=[...named,...anon];
    if(trans.some(r=>personKey(r)==='__unknown__'))options.push(['__unknown__','未知说话人']);
    for(const [key,label] of options){
     const option=el('option',label);
     option.value=String(peopleKeys.size+1);peopleKeys.set(option.value,key);
     people.append(option);option.selected=key===who;
    }
   }
   refreshPeople();
   const identityFilter=el('select');identityFilter.setAttribute('aria-label','筛选身份来源');
   const version=el('select');version.setAttribute('aria-label','逐字稿来源');
   for(const [value,label] of [['local','本地转录优先'],['phone','手机原稿']]){
    const option=el('option',label);option.value=value;version.append(option);
   }
   const sourceHint=el('span',undefined,'rd-source-hint');
   function refreshSourceHint(){
    const localCount=primary.filter(r=>r.kind==='transcript'&&r.origin==='local_asr'&&speechRow(r)).length;
    const fallback=primary.filter(r=>r.kind==='transcript'&&r.origin==='auday_fallback'&&speechRow(r)).length;
    let hint=sourceChoice==='phone'?'手机原稿':localCount?'本地转录 '+localCount+' 条'+(fallback?' · 手机补足 '+fallback+' 条':''):sourceInfo.policy==='local_unavailable'?'本地转录暂不可读 · 手机原稿':sourceInfo.local?'本地转录'+(fallback?' · 手机补足 '+fallback+' 条':''):'手机原稿';
    if(sourceChoice==='local'&&sourceInfo.supplement)hint=(localCount||fallback?hint+' · ':'')+'1.7B 补录 '+sourceInfo.supplement+' 条';
    if(!trans.length)hint=sourceChoice==='phone'?'暂无手机原稿':'暂无转录';
    sourceHint.textContent=hint;
   }
   refreshSourceHint();version.value=sourceChoice;
   let pointCount=0;
   function refreshPeopleMeta(){
    peopleSummary.textContent=peopleLabel();
    const counts=new Map();
    for(const r of trans){const type=identityFor(r).kind;counts.set(type,(counts.get(type)||0)+1)}
    if(kind&&!counts.has(kind))kind='';
    identityFilter.replaceChildren();
    for(const [value,label] of [['','全部身份'],['confirmed','已确认'],['inferred','声纹识别'],['anonymous','匿名'],['pending','声纹待处理'],['labelled','原稿标注'],['non_speech','非语音标记']]){
     if(value&&!counts.has(value))continue;
     const option=el('option',value?label+' · '+counts.get(value):label);
     option.value=value;identityFilter.append(option);
    }
    identityFilter.value=kind;
    identityFilter.hidden=counts.size<2&&!kind;
   }
   refreshPeopleMeta();
   version.onchange=()=>{
    if(batchMode)exitBatch(false);
    sourceChoice=version.value;records=sourceChoice==='phone'?original:primary;
    trans=records.filter(r=>r.kind==='transcript');who='';kind='';
    buildPeople();refreshPeople();refreshPeopleMeta();refreshSourceHint();redraw();
   };
   const copy=btn('复制文字',async()=>{
    try{
     const lines=Array.from(out.querySelectorAll('.rd-line'),n=>[n.querySelector('.rd-stamp'),n.querySelector('.rd-person,.rd-sound-label'),n.querySelector('.rd-text')].map(x=>x?.textContent).filter(Boolean).join('  '));
     await navigator.clipboard.writeText(lines.join('\n'));msg('已复制 '+lines.length+' 条原文');
    }catch{msg('请选择文字手动复制。',true)}
   },'rd-text-button');
   const resetFilters=btn('清除筛选',()=>{
    q.value=query='';people.value=who='';identityFilter.value=kind='';audioFilter.value=scope='all';redraw();
   },'rd-text-button rd-reset');
   const tools=el('details',undefined,'rd-original-tools');
   tools.append(el('summary','原稿来源与筛选'),add(el('div',undefined,'rd-transcript-tools'),version,q,audioFilter,copy));
   const filterRow=add(el('div',undefined,'rd-filter-row'),sourceHint,people,identityFilter,match,resetFilters);
   match.setAttribute('role','status');
   desk=mediaDesk({total:clips.length?Math.max(...clips.map(x=>x.hour_end)):3600,clips,hasPending,hourStyle:true,hour:h.hour});let playerRef=desk;connectReadingPlayer(desk,out);
   let summaryBody=el('div',undefined,'rd-summary-copy'),highBody=el('div',undefined,'rd-highlight-list'),summaryControls=el('details',undefined,'rd-summary-controls');summaryControls.append(el('summary','来源、版本与刷新'));let phoneNotes=el('div',undefined,'rd-phone-originals'),summaryVersions=[],selectedVersion=0,summaryEpoch=0,summaryResult=null;
   const savedSummary=original.filter(r=>r.kind==='summary'&&!machineOnlyRecord(r)),savedHighlights=original.filter(r=>r.kind==='highlight'&&!machineOnlyRecord(r));
   function setHourCard(topic,n){
    pointCount=n;if(!button)return;
    const name=button.querySelector('.rd-hour-name'),meta=button.querySelector('.rd-hour-row-details');
    if(name){name.textContent=topic||'录音记录';name.hidden=false}
    if(meta)meta.textContent=[audioLabel(),n?n+' 个重点':speechCount(primary)+' 条发言'].filter(Boolean).join(' · ');
   }
   function onCitation(r){if(r.origin!=='local_asr'||!r.sha)return false;let clip=clips.find(c=>c.sha===r.sha&&Number(r.file_start)>=c.file_start&&Number(r.file_start)<c.file_end);if(!clip)return false;playerRef.seek(clip.hour_start+Number(r.file_start)-clip.file_start,true,clip);return true}
   function savedText(r){let row=el('p',recordDisplayText(r)||r.title||'','rd-saved-note');return row}
   function savedPoint(r){let row=el('article',undefined,'rd-highlight-row'),time=hourSourceClock(r.start,h.hour,r.offset).slice(0,5),stamp=r.play?btn(time,()=>playerRef.seekRow(r),'rd-highlight-time'):el('span',time,'rd-highlight-time rd-noplay');row.append(stamp,el('p',recordDisplayText(r)||r.title||''));return row}
   function drawSummary(){
    let v=summaryVersions[selectedVersion]||null,topic=hourTopic(v,savedSummary);title.textContent=topic;title.hidden=!topic;summaryBody.replaceChildren();highBody.replaceChildren();summaryControls.replaceChildren(el('summary','来源、版本与刷新'));phoneNotes.replaceChildren();
    let points=v?.highlights?.length?v.highlights:null,n=points?.length??savedHighlights.length;highlightSection.querySelector('h2').textContent=n?`重点（${n}）`:'重点';highlightCount.textContent=n+' 个重点';setHourCard(topic,n);
    if(v){let prose=periodSummaryText(v.text);if(prose.firstElementChild?.tagName==='H3'&&prose.firstElementChild.textContent===topic)prose.firstElementChild.remove();summaryBody.append(prose);if(v.freshness==='stale'||v.coverage?.provisional)summaryBody.prepend(el('p',v.freshness==='stale'?'原文已变更 · 此版本待更新':'临时版本 · 转录尚未完成','rd-summary-alert'))}
    else if(savedSummary.length){summaryBody.append(el('small','手机原稿','rd-source-label'),...savedSummary.map(savedText))}
    else summaryBody.append(el('p',summaryResult?(!trans.length&&!hasPending&&clips.length?'本小时有录音，暂无可供总结的转录文字。可以直接回听原音。':'暂无已保存总结'):'总结读取中…','rd-quiet'));
    if(points){for(let p of points){let row=el('article',undefined,'rd-highlight-row'),refs=p.citations||((v.citations||[]).filter(c=>(p.source_ids||[]).includes(c.id))),first=refs[0],time=hourSourceClock(first?.start,h.hour,null).slice(0,5);let seek=first?periodCitation(first,onCitation):el('span','—','rd-highlight-time rd-noplay');if(first){seek.textContent=time;seek.className='rd-highlight-time';seek.title='查看该重点的原始证据'}row.append(seek,el('p',p.text||''));if(refs.length>1){let detail=el('details',undefined,'rd-point-citations');detail.append(el('summary',`其他依据 ${refs.length-1} 条`),...refs.slice(1).map(x=>periodCitation(x,onCitation)));row.lastElementChild.append(detail)}highBody.append(row)}}else if(savedHighlights.length){highBody.append(el('small','手机原稿','rd-source-label'),...savedHighlights.map(savedPoint))}else highBody.append(el('p',summaryResult?'暂无已保存重点':'重点读取中…','rd-quiet'));
    if(v){let meta=el('div',undefined,'rd-summary-version-meta');meta.append(el('p',coverageText(v.coverage),'muted'),el('p',`依据 ${nfmt(v.reviewed_records)} / ${nfmt(v.eligible_records)} 条证据`,'muted'));if(v.coverage_note)meta.append(el('p',v.coverage_note,'muted'));if(v.citations?.length){let cites=el('details');cites.append(el('summary',`原始依据 · ${v.citations.length} 条`),...v.citations.map(x=>periodCitation(x,onCitation)));meta.append(cites)}summaryControls.append(meta)}
    if(summaryVersions.length){let select=el('select');select.setAttribute('aria-label','总结版本');for(let [i,x] of summaryVersions.entries()){let o=el('option',(i===0?'最新 · ':'旧版 · ')+(x.worker||'AI')+' · '+String(x.created_at||'').replace('T',' ').slice(0,16));o.value=i;select.append(o)}select.value=String(selectedVersion);select.onchange=()=>{selectedVersion=Number(select.value);drawSummary()};summaryControls.append(select)}summaryControls.append(btn('刷新总结',()=>loadSummary(fetchSummary().then(value=>({value}),error=>({error}))),'rd-text-button','refresh'));
    if(v&&savedSummary.length){let d=el('details');d.append(el('summary','手机原始总结'),...savedSummary.map(savedText));summaryControls.append(d)}if(points&&savedHighlights.length){let d=el('details');d.append(el('summary','手机原始重点'),...savedHighlights.map(savedPoint));summaryControls.append(d)}
   }
   async function loadSummary(request){let epoch=++summaryEpoch;let result=await request;if(token!==seq||local!==readerEpoch||epoch!==summaryEpoch||!body.isConnected)return;if(result.error){summaryVersions=[];selectedVersion=0;summaryResult={};drawSummary();if(!savedSummary.length)summaryBody.replaceChildren(el('p','总结暂不可读取','rd-quiet'));if(!savedHighlights.length)highBody.replaceChildren(el('p','重点暂不可读取','rd-quiet'));return}summaryResult=result.value;summaryVersions=summaryResult.versions||[];selectedVersion=0;drawSummary()}
   let batchCycle=0,visibleBatch=new Set(),batchMode=false,batchBusy=false,batchUndo=null,batchSelected=new Map(),lastPerson=null,batchScope='selected',batchUndoKey='voicedesk.batch-undo:'+h.date+':'+h.hour;try{batchUndo=sessionStorage.getItem(batchUndoKey)}catch{}
    let batchToggle=btn('批量改说话人',()=>batchMode?exitBatch():enterBatch(),'rd-text-button rd-batch-toggle'),batchBar=el('div',undefined,'rd-batch-bar'),batchCount=el('strong','已选 0 段'),batchHint=el('small','只纠正选中的本地发言，不登记声纹。','muted'),batchChoice=el('select'),batchName=el('input'),batchError=el('small','','rd-batch-error'),batchClear=btn('取消选择',()=>{batchSelected.clear();lastPerson=null;batchScope='selected';redraw()},'rd-text-button'),batchSame=btn('选中同一说话人',()=>{if(lastPerson===null)return;batchScope='same_speaker_selection';for(const r of trans)if(sameGroup(r))batchSelected.set(batchKey(r),r);redraw()},'rd-text-button'),batchSave=btn('保存所选发言',()=>saveBatch(),'primary rd-batch-save'),batchUndoBtn=btn('撤销上次批量修改',()=>undoBatch(),'rd-text-button rd-batch-undo');
    batchChoice.setAttribute('aria-label','批量归属到已有姓名');batchName.placeholder='或输入新姓名';batchName.maxLength=100;batchName.setAttribute('aria-label','批量输入新姓名');batchChoice.onchange=()=>{batchName.value='';refreshBatch()};batchName.oninput=()=>{batchChoice.value='';refreshBatch()};batchBar.hidden=true;batchUndoBtn.hidden=true;
    batchSame.title='只扩展到这份录音的同一局部分组，跳过其他人工纠正。';
    batchError.setAttribute('role','alert');batchCount.setAttribute('role','status');
    function batchEligible(r){return speechRow(r)&&sourceChoice==='local'&&r.origin==='local_asr'&&!!r.play?.sha&&Number.isInteger(r.segment_ref?.correction_revision)&&Number.isInteger(r.segment_ref?.identity_revision)}
    function batchKey(r){let x=r.segment_ref;return JSON.stringify([r.play.sha,x.model,x.chunk_index,x.segment_index])}
    function sameGroup(r){
     if(!lastPerson||!batchEligible(r)||!rawPersonKey(lastPerson)||rawPersonKey(r)!==rawPersonKey(lastPerson))return false;
     return r===lastPerson||!r.corrected;
    }
    function refreshBatch(){
     batchToggle.textContent=batchMode?'退出批量修改':'批量改说话人';
     const editable=trans.some(batchEligible);
     batchToggle.disabled=batchBusy||(!batchMode&&!editable);
     batchToggle.hidden=!editable&&!batchMode;
     batchToggle.setAttribute('aria-expanded',String(batchMode));
     batchBar.hidden=!batchMode;
     let hidden=0;
     for(const key of batchSelected.keys())if(!visibleBatch.has(key))hidden++;
     batchCount.textContent='已选 '+batchSelected.size+' 段'+(hidden?'（筛选外 '+hidden+' 段）':'');
     batchHint.textContent=lastPerson?'同组仅限本录音的同一分组，跳过其他人工纠正。':'勾选发言后可扩展到同一分组。修改不会登记声纹。';
     batchSame.disabled=batchBusy||!lastPerson||!trans.some(r=>sameGroup(r)&&!batchSelected.has(batchKey(r)));
     batchClear.disabled=batchBusy||!batchSelected.size;
     batchSave.disabled=batchBusy||!batchSelected.size||(!batchChoice.value&&!batchName.value.trim());
     batchChoice.disabled=batchBusy;batchName.disabled=batchBusy;version.disabled=batchBusy;
     batchUndoBtn.hidden=!batchUndo||sourceChoice!=='local';batchUndoBtn.disabled=batchBusy||batchMode;
     for(const x of out.querySelectorAll('.rd-batch-check'))x.disabled=batchBusy;
    }
    async function enterBatch(){let cycle=++batchCycle;batchMode=true;batchSelected.clear();lastPerson=null;batchScope='selected';batchError.textContent='';batchName.value='';let o=el('option','选择已有姓名');o.value='';batchChoice.replaceChildren(o);redraw();let names;try{names=await confirmedNames(trans.find(batchEligible)?.segment_ref?.identity_revision??null)}catch{if(cycle!==batchCycle)return;batchError.textContent='姓名列表暂不可读取，可输入姓名。';return}if(cycle!==batchCycle||!batchMode||token!==seq||local!==readerEpoch)return;for(let n of names.filter(x=>x.name)){let o=el('option',n.name);o.value=n.id;batchChoice.append(o)}}
    function exitBatch(paint=true){if(batchBusy)return;++batchCycle;batchMode=false;batchSelected.clear();lastPerson=null;batchError.textContent='';if(paint)redraw()}
    async function saveBatch(){if(batchBusy||!batchSelected.size)return;let name=batchName.value.trim(),id=batchChoice.value;if(!name&&!id)return;const target=name||batchChoice.selectedOptions[0]?.textContent,hidden=[...batchSelected.keys()].filter(k=>!visibleBatch.has(k)).length;if(!confirm('将所选 '+batchSelected.size+' 段发言'+(hidden?'（含筛选外 '+hidden+' 段）':'')+'归属为「'+target+'」？只修改这些发言，不自动加入声纹。'))return;batchBusy=true;refreshBatch();batchError.textContent='';try{let items=[...batchSelected.values()].map(r=>({sha:r.play.sha,...r.segment_ref}));let saved=await api('/api/history/corrections/batch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items,selection_scope:batchScope,operation:name?'assign_name':'assign',...(name?{name}:{speaker_id:id}),confirmed:true})});invalidateSpeakerLibrary(true);if(token!==seq||local!==readerEpoch)return;batchUndo=saved.batch_id;try{sessionStorage.setItem(batchUndoKey,batchUndo)}catch{}++batchCycle;batchMode=false;batchSelected.clear();lastPerson=null;msg('已纠正 '+saved.count+' 段发言');await reloadCorrected()}catch(e){if(e.status===409){batchSelected.clear();lastPerson=null;await reloadCorrected(false);batchError.textContent='发言或姓名已更新，请重新选择。'}else batchError.textContent=err(e)}finally{batchBusy=false;refreshBatch()}}
    async function undoBatch(){if(!batchUndo||batchBusy||!confirm('撤销上次批量说话人纠正，恢复修改前的归属？'))return;batchBusy=true;refreshBatch();try{let saved=await api('/api/history/corrections/batch/'+encodeURIComponent(batchUndo)+'/undo',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmed:true})});invalidateSpeakerLibrary(true);if(token!==seq||local!==readerEpoch)return;batchUndo=null;try{sessionStorage.removeItem(batchUndoKey)}catch{}msg('已撤销 '+saved.count+' 段纠正');await reloadCorrected()}catch(e){msg(e.status===409?'部分发言已再次修改，为避免覆盖，未撤销任何发言。':err(e),true)}finally{batchBusy=false;refreshBatch()}}
    batchBar.append(add(el('div',undefined,'rd-batch-row'),batchCount,batchSame,batchClear),add(el('div',undefined,'rd-batch-row rd-batch-target'),batchChoice,batchName,batchSave),batchHint,batchError);
    summarySection.append(el('h2','总结'),summaryBody,summaryControls);highlightSection.append(el('h2','重点'),highBody);transcriptSection.append(add(el('div',undefined,'rd-original-head'),el('h2','原文'),add(el('div',undefined,'rd-original-actions'),batchToggle,batchUndoBtn,tools)),filterRow,batchBar,out);
   let correctionEpoch=0,correctionPending=new Set();
   function optimisticCorrection(change){
    if(token!==seq||local!==readerEpoch)return ()=>{};
    ++correctionEpoch;let keys=new Set(change.items.map(r=>correctionRefKey(r.sha,r))),saved=[];
    for(let node of out.querySelectorAll('[data-correction-key]'))if(keys.has(node.dataset.correctionKey)){
      let person=node.querySelector('.rd-person-edit');if(!person)continue;
      saved.push([node,person,person.textContent]);correctionPending.add(node.dataset.correctionKey);person.disabled=true;
      if(change.operation!=='reset')person.textContent=change.name||'未知说话人';
      node.classList.add('rd-correction-pending');node.setAttribute('aria-busy','true');
    }
    return ()=>{for(let [node,person,label] of saved){correctionPending.delete(node.dataset.correctionKey);person.textContent=label;person.disabled=false;node.classList.remove('rd-correction-pending');node.removeAttribute('aria-busy')}};
   }
   function completedCorrection(change){
    if(token!==seq||local!==readerEpoch)return;
    if(change.replaceGroup&&change.saved.batch_id){batchUndo=change.saved.batch_id;try{sessionStorage.setItem(batchUndoKey,batchUndo)}catch{}refreshBatch()}
    reloadCorrected();
   }
   function openTurn(r){
    const identity=identityFor(r),time=Number(r.offset),end=Number(r.end_offset);
    const fileEnd=Number.isFinite(end)&&end>time?Number(r.play.start)+end-time:undefined;
    playerRef.stop();
    openCorrection(r.play.sha,{
     ...r,start:r.play.start,end:r.play.end??fileEnd,audio_available:true,
     display_name:identity.name||null,display_global_id:identity.id
    },0,{optimistic:optimisticCorrection,completed:completedCorrection});
   }
   function turnPerson(r,node,stamp){
    const {label}=identityFor(r);
    if(!speechRow(r)){node.classList.add('rd-sound-marker');return el('span',label,'rd-sound-label')}
    if(batchMode){
     const person=el('span',label,'rd-person');
     if(!batchEligible(r))return add(el('span',undefined,'rd-batch-person'),person,el('small','不可批量纠正','muted'));
     const key=batchKey(r),check=el('input');
     check.type='checkbox';check.className='rd-batch-check';check.checked=batchSelected.has(key);check.disabled=batchBusy;
     check.setAttribute('aria-label','选择 '+stamp+' '+label+' 的发言');
     check.onchange=()=>{
      batchScope='selected';
      if(check.checked){batchSelected.set(key,r);lastPerson=rawPersonKey(r)?r:null}
      else{batchSelected.delete(key);if(lastPerson===r)lastPerson=null}
      node.classList.toggle('rd-batch-selected',check.checked);refreshBatch();
     };
     node.classList.toggle('rd-batch-selected',check.checked);
     return add(el('label',undefined,'rd-batch-person'),check,person);
    }
    if(!r.segment_ref||!r.play?.sha||sourceChoice==='phone')return el('span',label,'rd-person');
    const person=btn(label,()=>openTurn(r),'rd-person rd-person-link rd-person-edit');
    person.title='纠正说话人 · 可修改本句或本录音同组';
    person.setAttribute('aria-label',label+'，纠正说话人');
    person.setAttribute('aria-haspopup','dialog');
    person.disabled=correctionPending.has(batchKey(r));node.dataset.correctionKey=batchKey(r);
    return person;
   }
   function redraw(){
    const lower=query.toLowerCase();
    const rows=trans.filter(r=>(scope==='all'||(scope==='with'&&!!r.play)||(scope==='pending'&&r.audio_status==='pending')||(scope==='without'&&!r.play&&r.audio_status!=='pending'))&&(!who||who===personKey(r))&&(!kind||identityFor(r).kind===kind)&&(!query||String(r.text||r.title||'').toLowerCase().includes(lower)));
    const filtered=!!(who||kind||query||scope!=='all');
    resetFilters.hidden=!filtered;copy.disabled=!rows.length;
    const spoken=speechCount(rows),markers=rows.length-spoken;
    match.textContent=kind==='non_speech'?markers+' 个标记':spoken+(filtered?' / '+speechCount(trans):'')+' 条发言';
    match.title=markers?'另有 '+markers+' 个非语音标记，不计入发言。':'';
    visibleBatch=new Set(batchMode?rows.filter(batchEligible).map(batchKey):[]);
    refreshBatch();
    if(!rows.length){
     out.replaceChildren(empty(filtered?'没有匹配的发言':'暂无可读原文',filtered?'清除筛选或更换原稿来源。':sourceChoice==='phone'?'可以切换至本地转录优先。':'本小时暂无可用的转录文字。','file'));return;
    }
    const fragment=document.createDocumentFragment();
    for(const r of rows){
     const n=el('article',undefined,'rd-line'),time=r.offset==null?NaN:Number(r.offset),end=Number(r.end_offset);
     const playable=!!r.play?.sha&&Number.isFinite(time);
     const stamp=hourSourceClock(r.start,h.hour,r.offset),ts=el('span',stamp,'rd-stamp'+(!playable?' rd-mutedtime':''));
     const identity=identityFor(r),person=turnPerson(r,n,stamp);
     const p=estimatedText(r.text||r.title||'',time,end,playable?t=>playerRef.seekRow(r,t):null,'rd-text',t=>hourWallClock(h.hour,t));
     const heading=add(el('div',undefined,'rd-speaker-head'),person,rdIdentityBadge(identity));
     if(!playable)heading.append(el('small',recordingAudioLabel(r),'rd-noaudio-tag'));
     if(r.origin==='qwen17')heading.append(el('small','1.7B 补录','rd-noaudio-tag'));
     if(sourceChoice==='local'&&r.origin==='auday_fallback'&&sourceInfo.local)heading.append(el('small','手机补足','rd-noaudio-tag'));
     const content=add(el('div',undefined,'rd-line-body'),heading,p);
     let timeCell=ts;
     if(playable){
      const play=readerAudioButton('从 '+stamp+' 回听这段原音',()=>playerRef.seekRow(r),'hourSpeaker');
      play.classList.add('rd-line-play');play.prepend(ts);timeCell=play;
      if(!p.classList.contains('rd-seekable')){
       p.classList.add('rd-seekable');p.tabIndex=0;p.title='点击回听这段原音';
       p.onclick=()=>{if(!getSelection()?.toString())playerRef.seekRow(r)};
       p.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();playerRef.seekRow(r)}};
      }
      n._rdSha=r.play.sha;
      if(speechRow(r))n.dataset.rdColor=personTone(personKey(r));n.dataset.rdStart=time;n.dataset.rdEnd=Math.max(time+.1,end||time+.1);
     }
     if(r.id===selectedRecord)n.classList.add('rd-selected');
     n.dataset.rdSource=sourceChoice==='phone'?'phone':r.origin||'phone';
     n.append(timeCell,content);fragment.append(n);
    }
    out.replaceChildren(fragment);

   }
   async function reloadCorrected(saved=true){let requestEpoch=++correctionEpoch;try{let latest=await api(hourURL(h));if(token!==seq||local!==readerEpoch||requestEpoch!==correctionEpoch)return;primary=latest.records||[];original=latest.original_records||primary;sourceInfo=latest.transcript_sources||{};records=sourceChoice==='phone'?original:primary;trans=records.filter(x=>x.kind==='transcript');correctionPending.clear();buildPeople();if(who&&!trans.some(r=>personKey(r)===who))who='';refreshPeople();refreshPeopleMeta();refreshSourceHint();setHourCard(title.textContent,pointCount);redraw()}catch(e){if(token!==seq||local!==readerEpoch||requestEpoch!==correctionEpoch)return;correctionPending.clear();redraw();msg(saved?'已保存纠正，刷新此小时后查看':'刷新失败，请重新打开此小时。',!saved)}}
   q.oninput=()=>{query=q.value.trim();redraw()};audioFilter.onchange=()=>{scope=audioFilter.value;redraw()};people.onchange=()=>{who=peopleKeys.get(people.value)||'';redraw()};
   identityFilter.onchange=()=>{kind=identityFilter.value;redraw()};
   body.replaceChildren(header,summarySection,highlightSection,transcriptSection);if(extras.length)body.append(supplement);layout.append(desk.wrap);redraw();drawSummary();
   optional('/api/insights/summary/preview?day='+encodeURIComponent(h.date),6000).then(v=>{
    if(token!==seq||local!==readerEpoch||!body.isConnected||summaryVersions.length)return;
    const text=v?.hours?.[h.hour];if(text)summaryBody.replaceChildren(periodSummaryText(text))
   });setTimeout(()=>{if(token===seq&&local===readerEpoch&&body.isConnected)loadSummary(fetchSummary().then(value=>({value}),error=>({error})))},200);
   if(selectedRecord)out.querySelector('.rd-selected')?.scrollIntoView({block:'center'});
   async function refreshAudio(){
    if(token!==seq||local!==readerEpoch||!body.isConnected||!hasPending)return;
    const epoch=correctionEpoch;
    try{
     const latest=await api(hourURL(h));
     if(token!==seq||local!==readerEpoch)return;
     if(epoch!==correctionEpoch||batchBusy||batchMode||correctionPending.size){setTimeout(refreshAudio,10000);return}
     const next=(latest.clips||[]).sort((a,b)=>a.hour_start-b.hour_start);
     const fresh=latest.records||[],freshOriginal=latest.original_records||fresh;
     const changed=!!latest.has_pending_audio!==hasPending||next.length!==clips.length||fresh.length!==primary.length||freshOriginal.length!==original.length||
      [primary,original].some((list,i)=>list.some((r,j)=>{
       const v=(i===0?fresh:freshOriginal)[j];return !v||r.id!==v.id||r.audio_status!==v.audio_status||r.play?.sha!==v.play?.sha||r.play?.start!==v.play?.start
      }));
     if(changed){
      hasPending=!!latest.has_pending_audio;clips=next;primary=fresh;original=freshOriginal;
      sourceInfo=latest.transcript_sources||{};records=sourceChoice==='phone'?original:primary;
      trans=records.filter(x=>x.kind==='transcript');buildPeople();
      if(who&&!trans.some(r=>personKey(r)===who))who='';
      refreshPeople();refreshPeopleMeta();refreshSourceHint();
      playerRef.setClips(clips,hasPending);audioSummary.textContent=audioLabel();setHourCard(title.textContent,pointCount);redraw();
     }
    }catch{}
    if(hasPending&&token===seq&&local===readerEpoch)setTimeout(refreshAudio,10000)
   }
   if(hasPending)setTimeout(refreshAudio,10000);
  }catch(e){if(token===seq&&local===readerEpoch)body.replaceChildren(empty('读取录音失败',err(e),'warning',btn('重试',()=>openHour(h,button),'small','refresh')))}
 }
 function revealHour(target,center=true){
  if(!target||axisCollapsed)return;
  if(matchMedia('(max-width:850px)').matches){
   list.scrollLeft=target.offsetLeft-(list.clientWidth-target.offsetWidth)/2;
   return;
  }
  const bounds=target.getBoundingClientRect(),head=indexTop.getBoundingClientRect().bottom,area=index.getBoundingClientRect();
  if(center||bounds.top<head||bounds.bottom>area.bottom){
   let first=target;
   while(first.previousElementSibling&&bounds.top-first.previousElementSibling.getBoundingClientRect().top<(area.bottom-head-bounds.height)/2)first=first.previousElementSibling;
   index.scrollTop+=first.getBoundingClientRect().top-head-9;
  }
 }
 filterMore.ontoggle=()=>{if(!filterMore.open)revealHour(list.querySelector('.active'),false)};
 try{
  let params=new URLSearchParams({limit:30,offset:f.offset,audio:hourAudioScope});if(f.date&&f.date!=='undated')params.set('date',f.date);if(f.hour&&!f.date)params.set('hour',f.hour);let x=await api('/api/parity/transcript-hours?'+params);if(token!==seq)return;let rows=x.hours||[],defaultHour=rows[0]?.hour;
  if(!f.date&&rows.length){f.date=rows[0].date;f.month=f.date.slice(0,7);f.offset=0;rows=rows.filter(r=>r.date===f.date);x={...x,total:rows.length,nextOffset:null};dateInput.value=f.date;dateDisplay.textContent=hourDateLabel(f.date)}
  rows.sort((a,b)=>a.date.localeCompare(b.date)||a.hour-b.hour);count.textContent=nfmt(x.total)+' 个小时';pager.replaceChildren();if(x.nextOffset!=null||f.offset)pager.append(pagination(f.offset,x.nextOffset,30,n=>{f.offset=n;hourSelection=null;renderPhone('records',++seq)}));list.replaceChildren();let selected=-1,buttons=[];
  for(let [i,r] of rows.entries()){let b=btn('',()=>openHour(r,b,true),'record-index-row rd-hour-row');b.append(add(el('div',undefined,'rd-hour-row-title'),el('strong',hourTitle(r.hour))),el('div',r.title||'', 'rd-hour-name'),el('div',r.duration?hourDuration(r.duration)+' · '+(r.local_processed?'本机处理完成':recordingAudioLabel(r)):r.count?`${r.count} 条 · ${recordingAudioLabel(r)}`:recordingAudioLabel(r),'rd-hour-row-details'));list.append(b);buttons.push(b);if(knownHour!==null&&r.hour===knownHour&&r.date===f.date||knownHour===null&&hourSelection?.date===r.date&&hourSelection?.hour===r.hour)selected=i}
  if(!rows.length){body.replaceChildren(empty('没有匹配的录音','请选择其他日期或筛选','wave'));return}if(selected<0)selected=Math.max(0,rows.findIndex(r=>r.hour===defaultHour));
  revealHour(buttons[selected]);
  if(typeof ResizeObserver==='function'){
   let width=layout.clientWidth;
   const resize=new ResizeObserver(()=>{
    if(!layout.isConnected){resize.disconnect();return}
    if(layout.clientWidth!==width){width=layout.clientWidth;revealHour(list.querySelector('.active'))}
   });
   resize.observe(layout);
  }
  await openHour(rows[selected],buttons[selected]);
  async function refreshBadges(){if(token!==seq||!list.isConnected)return;try{let latest=await api('/api/parity/transcript-hours?'+params);if(token!==seq)return;let lookup=new Map((latest.hours||[]).map(r=>[r.date+':'+r.hour,r]));for(let [i,r] of rows.entries()){let v=lookup.get(r.date+':'+r.hour);if(!v)continue;let label=buttons[i].querySelector('.rd-hour-row-details');if(label&&!buttons[i].classList.contains('active'))label.textContent=v.duration?hourDuration(v.duration)+' · '+(v.local_processed?'本机处理完成':recordingAudioLabel(v)):v.count?`${v.count} 条 · ${recordingAudioLabel(v)}`:recordingAudioLabel(v);Object.assign(r,v)}}catch{}if(token===seq&&rows.some(r=>r.has_pending_audio))setTimeout(refreshBadges,12000)}if(rows.some(r=>r.has_pending_audio))setTimeout(refreshBadges,12000);
 }catch(e){if(token===seq)body.replaceChildren(empty('无法读取小时目录',err(e),'warning',btn('使用原记录列表',()=>priorArchiveReader('records',++seq),'small','right')))}
}
