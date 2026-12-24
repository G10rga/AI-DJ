const $=id=>document.getElementById(id), base='/api/v1/studio';
let state, current, rendered, songs=[], order=[], lineup=[], slot='a', players={}, heard=new Set(), busy=false;
const labels={a:'Prefer A',b:'Prefer B',good:'Both good',bad:'Both bad'};
const scored={...labels,a:'Prefer AI-DJ V2',b:'Prefer Spotify'};
const scorecard=job=>job?.mode==='benchmark'&&!job.blind;
const names=job=>scorecard(job)?scored:labels;
const active=job=>['running','queued'].includes(job.status);
const session=()=>state?.jobs.find(j=>j.id===current);
const make=(tag,text)=>{const item=document.createElement(tag);item.textContent=text;return item};
function message(text,error=false){$('message').textContent=text;$('message').classList.toggle('error',error)}
async function request(url,body,headers={}){
  const file=body instanceof File;
  const response=await fetch(url,body===undefined?{}:{method:'POST',headers:file?headers:{'Content-Type':'application/json'},body:file?body:JSON.stringify(body)});
  if(!response.ok)throw Error((await response.json().catch(()=>({}))).detail||'Request failed');
  return response.json();
}
async function run(fn){
  try{await fn()}catch(e){message(e.message,true)}
}
function action(id,fn){
  $(id).onclick=()=>run(async()=>{if(busy)return;busy=true;message('');try{await fn()}finally{busy=false}});
}
function options(id,items){
  const old=$(id).value;
  $(id).replaceChildren(...items.map(([label,value])=>new Option(label,value)));
  if(items.some(x=>x[1]===old))$(id).value=old;
}
async function library(){
  const data=await request('/api/v1/mix-projects');
  songs=data.library;
  options('projects',data.projects.map(p=>[p.name,p.id]));
  $('use-project').disabled=!data.projects.length;
  const list=songs.map(s=>[s.name,s.id]);
  for(const id of ['from','to','source','benchmark-source'])options(id,list);
  if($('from').value===$('to').value&&songs.length>1)$('to').selectedIndex=1;
}
async function references(){
  const refs=(await request('/api/v1/references')).references.filter(r=>r.draft_id);
  options('drafts',refs.map(r=>[r.title,r.draft_id]));
  $('drafts').onchange=()=>{
    const ref=refs.find(r=>r.draft_id===$('drafts').value);
    $('reviews').textContent=ref?ref.counts.included+' included / '+ref.counts.total+' transitions. Only saved, included reviews train the cue model.':'Import a recording to start reviewing.';
    $('annotate').href=ref?'/references?draft='+encodeURIComponent(ref.draft_id):'/references';
    $('train').disabled=!ref||ref.counts.included<2;
    $('measure').disabled=$('train').disabled;
    run(()=>measurements(ref?.draft_id));
  };
  $('drafts').onchange();
  const versions=await request('/api/v1/mix-projects/reference-models');
  options('models',versions.map(m=>[m.title+' / '+m.examples+' reviews / '+m.id.slice(0,8),m.id]));
}
const clock=s=>Math.floor(s/60)+':'+String(Math.floor(s%60)).padStart(2,'0');
async function measurements(draft){
  const data=draft?await request(base+'/measurements?draft_id='+encodeURIComponent(draft)):{measured:false};
  if(draft!==($('drafts').value||undefined))return;
  $('measured').hidden=!data.measured;
  $('measure').textContent=!data.measured?'Measure DJ techniques':data.stale?'Measure changed reviews':'Measure again';
  if(!data.measured)return;
  const found=data.techniques.map(t=>t.label+' ('+t.count+')').join(', ');
  $('measured-summary').textContent=(data.stale?'Your reviews changed since this measurement. ':'')+(found||'No clear techniques')+'. '+data.unclear+' unclear'+(data.skipped.length?', '+data.skipped.length+' skipped':'')+'.';
  const sides={exit:'where the DJ leaves a song',entry:'where the next song takes over'};
  $('measured-model').textContent=data.reason||Object.entries(sides).map(([side,text])=>{
    const ev=data.evaluation[side];
    if(!ev)return 'Not enough separate songs to test '+text+'.';
    return 'Predicting '+text+': '+(ev.beats_baseline?'beats':'does not reliably beat')+' the simple baseline on '+ev.examples+' held-out transitions ('+(ev.gain_bits>=0?'+':'')+ev.gain_bits.toFixed(2)+' bits, likely range '+ev.gain_interval.map(v=>v.toFixed(2)).join(' to ')+').';
  }).join(' ')+(data.usable.length?' V2 can use this model as an experimental ranking.':' V2 will not use this model yet.');
  $('measured-list').replaceChildren(...data.transitions.map(t=>{
    const item=make('li',t.names.join(' to ')+' / '+(t.label||'Unclear')+(t.mix_seconds===null||t.mix_seconds===undefined?'':' at '+clock(t.mix_seconds)));
    item.value=t.position+1;
    const moved=t.moved.map((m,i)=>m&&t.shift?['Outgoing','Incoming'][i]+' song position looks '+Math.abs(t.shift[i]).toFixed(1)+'s '+(t.shift[i]<0?'late':'early')+' in the review.':'').filter(Boolean);
    item.append(make('small',[t.reason,...moved].join(' ')));return item;
  }));
}
function stop(){
  for(const player of Object.values(players)){player.pause();player.removeAttribute('src');player.load()}
  players={};heard.clear();slot='a';
}
function transport(){
  const p=players[slot];if(!p)return;
  $('play').textContent=(p.paused?'Play ':'Pause ')+slot.toUpperCase();
  for(const key of ['a','b'])$(key).setAttribute('aria-pressed',String(key===slot));
  $('seek').value=p.currentTime;
  $('time').textContent='0:'+String(Math.floor(p.currentTime)).padStart(2,'0')+' / 0:36';
}
async function switchTo(next){
  const old=players[slot];if(!old||next===slot||!players[next])return;
  const play=!old.paused, time=old.currentTime;
  old.pause();slot=next;players[slot].currentTime=time;transport();
  if(play)await players[slot].play();
}
const judged=()=>scorecard(session())?heard.size===1&&$('spotify').checked:heard.size===2;
function votes(){
  const job=session(), saved=job?.vote, open=scorecard(job);
  $('votes').hidden=!!saved;
  for(const btn of $('votes').children){btn.disabled=!judged()||busy;btn.textContent=names(job)[btn.dataset.choice]}
  $('hint').textContent=saved?'Saved verdict / '+names(job)[saved.choice]:!judged()?(open?'Play the V2 clip and confirm that you played the Spotify transition.':'Play both clips before choosing.'):open?'Choose once to save.':'Choose once to save and reveal. Both good and both bad record no winner.';
}
function setup(job){
  const open=scorecard(job);
  $('tags').replaceChildren();
  $('switch').hidden=open;$('spotify-check').hidden=!open||!!job.vote;$('spotify').checked=false;
  $('help').textContent=open?'The transition is at 0:18. In Spotify, start about 20 seconds before the same transition at a similar volume. You know which is which here, so this counts separately from blind tests.':
    'Switch with A or B. Space plays or pauses. '+(job.mode==='benchmark'?'Both transitions happen around 0:18.':'Both clips meet at 0:18.');
  for(const key of ['a','b']){
    const group=make('fieldset','');group.append(make('legend','Problems in '+(open?{a:'AI-DJ V2',b:'Spotify'}[key]:key.toUpperCase())+' (optional)'));
    for(const tag of state.tags){
      const label=make('label',tag), box=document.createElement('input');
      box.type='checkbox';box.name=key;box.value=tag;box.disabled=!!job.vote;
      box.checked=!!job.vote?.tags[key].includes(tag);label.prepend(box);group.append(label);
    }
    $('tags').append(group);
    if(open&&key==='b')continue;
    const player=new Audio(base+'/'+job.id+'/audio/'+key);players[key]=player;
    player.preload='auto';
    player.ontimeupdate=()=>{if(players[slot]===player)transport()};
    player.onplaying=()=>{if(players[slot]===player){heard.add(key);votes();transport()}};
    player.onpause=transport;
    player.onerror=()=>{if(players[key]===player)message('Audio unavailable. Check the saved comparison.',true)};
  }
  $('reveal').hidden=!job.vote;
  $('reveal').replaceChildren(...(job.reveal||[]).map((c,i)=>make('div',(open?'':'AB'[i]+' / ')+c.label+(c.technique===undefined?' / found at '+clock(c.at)+' in your recording':' / '+c.technique+' / '+c.bars+' bars / incoming at '+c.entry.toFixed(2)+'s'+(c.unverified?' / beat check unsure':'')))));
  votes();transport();
}
function show(){
  const job=session(), key=job&&[job.id,job.status,job.vote?.choice].join('/');
  if(key!==rendered){
    stop();rendered=key;
    $('ready').hidden=job?.status!=='succeeded'||['import','measure'].includes(job.mode)||!!job.unplaced;
    if(!$('ready').hidden)setup(job);
  }
  $('history').replaceChildren(...state.jobs.map(j=>{
    const title=j.mode==='import'?'Reference import':j.mode==='measure'?'DJ measurement':(j.mode==='benchmark'?'Spotify: ':'')+j.names.join(' to ');
    const b=make('button',(j.vote?'Reviewed':j.unplaced?'No V2 mix':j.status)+' / '+title);
    b.title=title;b.setAttribute('aria-current',String(current===j.id));b.onclick=()=>{current=j.id;show()};return b;
  }));
  if(job){
    $('pair').textContent=job.mode==='import'?'DJ recording import':job.mode==='measure'?'DJ technique measurement':job.names.join(' to ');
    $('stage').textContent=job.error||(job.status==='succeeded'?(job.mode==='import'?'Recording prepared. Open Reference reviews to annotate transitions.':job.mode==='measure'?'Measurement finished. See What the DJ did below.':job.unplaced?'V2 could not mix this pair, which counts against it. '+job.unplaced:scorecard(job)?'Side-by-side scorecard / 36 seconds':'Matched loudness / 36 seconds'):job.stage);
    $('progress').hidden=!active(job);$('progress').value=job.progress;
    $('control').hidden=job.status==='succeeded';$('control').textContent=active(job)?'Cancel':'Retry';
  }
  const n=state.examples.length, pairs=new Set(state.examples.map(e=>e.sources.join('/'))).size;
  $('summary').textContent=Object.values(state.counts).reduce((a,b)=>a+b,0)+' verdicts';
  $('counts').replaceChildren(...Object.entries(labels).map(([id,label])=>{
    const el=make('div',label);el.prepend(make('strong',state.counts[id]));return el;
  }));
  const wins={}, issues={};
  for(const reviewed of state.jobs.filter(j=>j.vote&&j.mode!=='benchmark')){
    const {choice,tags}=reviewed.vote;
    if(['a','b'].includes(choice)){
      const winner=reviewed.reveal['ab'.indexOf(choice)];
      const name=reviewed.mode==='techniques'?winner.technique:winner.label;
      wins[name]=(wins[name]||0)+1;
    }
    for(const tag of [...tags.a,...tags.b])issues[tag]=(issues[tag]||0)+1;
  }
  const top=counts=>Object.entries(counts).sort((a,b)=>b[1]-a[1]).slice(0,3).map(([label,n])=>label+' ('+n+')').join(', ');
  $('patterns').textContent=[top(wins)&&'Wins by technique or model ? '+top(wins),top(issues)&&'Frequent tags ? '+top(issues)].filter(Boolean).join(' ? ');
  $('training').textContent=n+' technique preferences across '+pairs+' song pairs. Training requires six preferences and three pairs. Model comparisons stay out of training.';
  $('fit').disabled=n<6||pairs<3;
  const m=state.model;
  $('personal').disabled=!m;
  $('metrics').textContent=m?'Experimental model / '+m.comparisons+' examples / '+(m.held_out?Math.round(m.accuracy*100)+'% correct on '+m.held_out+' held-out votes':'No independent evaluation yet'):'';
}
function results(){
  const data=state.benchmark, n=data.blind.pairs+data.sighted.pairs;
  const percent=v=>Math.round(v*100)+'%';
  const lines=[['Blind',data.blind],['Side by side',data.sighted]].filter(([,r])=>r.pairs).map(([label,r])=>
    label+': V2 was at least as good on '+r.level+' of '+r.pairs+' song pairs ('+percent(r.level/r.pairs)+', likely range '+r.interval.map(percent).join(' to ')+').'+
    (r.pairs<data.enough?' Judge at least '+data.enough+' pairs before trusting this.':''));
  const unsure=data.blind.unverified.pairs+data.sighted.unverified.pairs;
  if(unsure)lines.push('The beat check could not confirm V2 on '+unsure+' of these. You judged '+(data.blind.unverified.level+data.sighted.unverified.level)+' of them at least as good as Spotify.');
  if(data.older)lines.push(data.older+' earlier results are for a previous V2 version and are not counted.');
  $('benchmark-result').textContent=n?lines.join(' '):lines.join(' ')||'No verdicts yet. Compare the same song pairs to see how often V2 matches Spotify.';
  const total=key=>data.blind[key]+data.sighted[key];
  $('benchmark-counts').hidden=!n;
  $('benchmark-counts').replaceChildren(...[['v2','V2 better'],['good','Both good'],['bad','Both bad'],['spotify','Spotify better'],['unplaced','V2 could not mix']].map(([key,label])=>{
    const el=make('div',label);el.prepend(make('strong',total(key)));return el;
  }));
  const weak={}, lost={};
  for(const r of [data.blind,data.sighted]){
    for(const w of r.weaknesses){weak[w.tag]=weak[w.tag]||[0,0];weak[w.tag][0]+=w.v2;weak[w.tag][1]+=w.spotify}
    for(const t of r.techniques)if(t.lost){lost[t.label]=lost[t.label]||[0,0];lost[t.label][0]+=t.lost}
    for(const t of r.techniques)if(lost[t.label])lost[t.label][1]+=t.pairs;
  }
  const top=Object.entries(weak).sort((a,b)=>b[1][0]-a[1][0]).slice(0,3).map(([tag,v])=>tag+' ('+v[0]+' for V2, '+v[1]+' for Spotify)');
  const losses=Object.entries(lost).map(([label,v])=>label+' lost '+v[0]+' of '+v[1]);
  $('benchmark-weak').textContent=[top.length&&'Most reported V2 problems: '+top.join(', ')+'.',losses.length&&'By technique: '+losses.join(', ')+'.'].filter(Boolean).join(' ');
}
async function refresh(id){
  state=await request(base);
  current=id||current||state.jobs[0]?.id;
  show();results();
}
async function generate(){
  const mode=$('mode').value;
  if(mode==='reference'&&!$('models').value)throw Error('Train from included reference reviews first.');
  const job=await request(base+'/generate',{mode,tracks:[$('from').value,$('to').value],model:mode==='reference'?$('models').value:state.model?.id});
  await refresh(job.id);
}
$('mode').onchange=()=>{$('version').hidden=$('mode').value!=='reference'};
action('generate',generate);
action('personal',async()=>{$('mode').value='personal';$('mode').onchange();await generate()});
action('control',async()=>{const job=await request(base+'/'+current+'/'+(active(session())?'cancel':'retry'),{});await refresh(job.id)});
action('fit',async()=>{await request(base+'/train',{});await refresh();message('Personal model saved for experimental comparisons.')});
action('measure',async()=>{
  const job=await request(base+'/measure',{draft_id:$('drafts').value});
  message('Separating the DJ recording around each included review. The first run also maps every song and can take a long time.');
  await refresh(job.id);
});
async function trackTraining(id){
  const data=await request('/api/v1/learning/state');
  const job=data.jobs.find(j=>j.id===id);
  if(!job)return;
  $('training-job').textContent=job.error||job.stage;
  if(active(job)){
    $('train').disabled=true;
    setTimeout(()=>run(()=>trackTraining(id)),4000);
  }else{
    await references();
    $('training-job').textContent=job.status==='succeeded'?'Training complete. Choose Reference model for a blind comparison.':job.error||job.stage;
  }
}
action('train',async()=>{
  const job=await request('/api/v1/learning/train',{draft_id:$('drafts').value});
  await trackTraining(job.id);
});
for(const key of ['a','b'])$(key).onclick=()=>run(()=>switchTo(key));
$('play').onclick=()=>run(async()=>{const p=players[slot];if(p.paused)await p.play();else p.pause()});
$('seek').oninput=()=>{players[slot].currentTime=Number($('seek').value)};
$('jump').onclick=()=>run(async()=>{players[slot].currentTime=12;await players[slot].play()});
document.onkeydown=e=>{
  if($('ready').hidden||e.ctrlKey||e.altKey||e.metaKey||e.target.matches('input,select,textarea')||e.key===' '&&e.target.matches('button,a'))return;
  if(['a','b',' '].includes(e.key)){e.preventDefault();$(e.key===' '?'play':e.key).click()}
};
for(const btn of $('votes').children)btn.onclick=()=>run(async()=>{
  if(busy||!judged())return;
  const id=current,tags={};
  for(const key of ['a','b'])tags[key]=Array.from(document.querySelectorAll('input[name='+key+']:checked'),x=>x.value);
  busy=true;votes();
  try{await request(base+'/'+id+'/vote',{choice:btn.dataset.choice,tags,listened:true,spotify:$('spotify').checked});await refresh(id)}
  finally{busy=false;votes()}
});
function listing(id,list){
  $(id).replaceChildren(...list.map((song,i)=>{
    const li=make('li',song.name+' '), remove=make('button','Remove');remove.onclick=()=>{list.splice(i,1);listing(id,list)};li.append(remove);return li;
  }));
}
const sequence=()=>listing('order',order);
action('add',()=>{const s=songs.find(s=>s.id===$('source').value);if(s)order.push(s);sequence()});
action('import',async()=>{
  const file=$('recording').files[0];if(!file||order.length<2)throw Error('Choose a recording and append at least two songs.');
  message('Uploading recording...');
  const job=await request(base+'/import',file,{'X-Title':encodeURIComponent(file.name),'X-Sources':JSON.stringify(order.map(s=>s.id))});
  message('Import queued.');await refresh(job.id);
});
action('benchmark-add',()=>{const s=songs.find(s=>s.id===$('benchmark-source').value);if(s)lineup.push(s);listing('benchmark-order',lineup)});
action('use-project',async()=>{
  const project=await request('/api/v1/mix-projects/'+encodeURIComponent($('projects').value));
  lineup.splice(0,lineup.length,...project.sources.map(s=>({id:s.id,name:s.name})));listing('benchmark-order',lineup);
});
$('spotify').onchange=votes;
action('benchmark-start',async()=>{
  if(lineup.length<2)throw Error('Add at least two songs.');
  const file=$('spotify-recording').files[0];
  if(file)message('Uploading recording...');
  const {ids}=await request(base+'/benchmark',file||new File([],'none'),{'X-Sources':JSON.stringify(lineup.map(s=>s.id))});
  message(ids.length+(ids.length===1?' comparison':' comparisons')+' queued. Each one can take several minutes.');
  await refresh(ids[0]);
});
$('files').onchange=()=>run(async()=>{
  for(const file of $('files').files)await request('/api/v1/learning/library',file,{'X-File-Name':encodeURIComponent(file.name)});
  await library();message('Songs added.');
});
await run(async()=>{await Promise.all([library(),references(),refresh()])});
setInterval(()=>{if(!busy&&state?.jobs.some(active))run(async()=>{
  const imports=state.jobs.filter(j=>active(j)&&['import','measure'].includes(j.mode));
  await refresh();
  if(imports.some(j=>!active(state.jobs.find(x=>x.id===j.id))))await references();
})},3000);
