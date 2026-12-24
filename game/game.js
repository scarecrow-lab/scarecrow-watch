// Before the Harvest: rules only, no drawing. State S is plain JSON so it can be saved.
if (typeof module !== 'undefined') Object.assign(globalThis, require('./data.js'));
const WEEKS = 12;
const LEVEL = {
  calm:  {ap:4, sig:2, grow:1.5, start:0},
  tense: {ap:4, sig:3, grow:1.55, start:6},
  storm: {ap:3, sig:3, grow:1.42, start:6}
};
const clamp = (v,a=0,b=100) => Math.max(a, Math.min(b, v));
const Game = {
  S:null,
  rnd(){ const S=this.S; S.r=(S.r+0x6D2B79F5)|0; let t=Math.imul(S.r^S.r>>>15,1|S.r); t=t+Math.imul(t^t>>>7,61|t)^t; return ((t^t>>>14)>>>0)/4294967296; },
  pick(a){ return a[Math.floor(this.rnd()*a.length)]; },
  shuffle(a){ a=a.slice(); for(let i=a.length-1;i>0;i--){ const j=Math.floor(this.rnd()*(i+1)); [a[i],a[j]]=[a[j],a[i]]; } return a; },
  start(level, seed, mode){
    const L=LEVEL[level]; this.S={v:1,level,mode:mode||'free',seed,r:seed|0,week:1,ap:L.ap,access:50,trust:50,cred:55,lev:1,risk:{},mon:[],sig:[],clues:[],out:[],flags:[],seen:[],file:null,lock:0,next:1,over:null,log:[],stat:{right:0,checks:0,acts:0,false:0,late:0},apnext:0};
    const S=this.S; for(const p in PROV) S.risk[p]=clamp(PROV[p].start+L.start+Math.floor(this.rnd()*7)-3);
    S.boss=this.pick(SUS).id; const b=SUS.find(s=>s.id===S.boss).a;
    S.bag=this.shuffle(Object.keys(CLUE).filter(k=>!b.includes(k)));
    const T=this.shuffle(SIG.map((x,i)=>i).filter(i=>SIG[i].r)), F=this.shuffle(SIG.map((x,i)=>i).filter(i=>!SIG[i].r)); S.deck=[];
    while(T.length||F.length){ const n=T.splice(0,2).concat(F.splice(0,1)); S.deck.push(...this.shuffle(n)); }
    this.deal(); return S;
  },
  deal(){
    const S=this.S, L=LEVEL[S.level]; let n=L.sig+(S.week>=8&&S.level!=='calm'&&S.week%2===0?1:0);
    while(n-->0&&S.deck.length){
      const k=S.deck.shift(), w=[]; for(const p in PROV){ const busy=S.sig.filter(x=>x.p===p).length; if(busy<2) for(let i=0;i<8+S.risk[p]/(busy?9:3);i++) w.push(p); }
      if(w.length) S.sig.push({id:S.next++,k,p:this.pick(w),age:0,st:'new',tried:[]});
    }
  },
  sig(id){ return this.S.sig.find(x=>x.id===id); },
  fx(d){ // apply effects, return what changed
    const S=this.S, r=[]; for(const k in d){ const v=d[k]; if(!v) continue;
      if(k==='clue'){ for(let i=0;i<v;i++) { const c=this.clue(); if(c) r.push(['clue',c]); } continue; }
      if(k==='ap'){ S.apnext+=v; r.push(['ap',v]); continue; }
      if(k==='lev'){ S.lev=clamp(S.lev+v,0,4); r.push(['lev',v]); continue; }
      if(PROV[k]){ S.risk[k]=clamp(S.risk[k]+v); r.push([k,v]); continue; }
      S[k]=clamp(S[k]+v); r.push([k,v]); }
    this.fall(); return r;
  },
  clue(){ const c=this.S.bag.shift(); if(c) this.S.clues.push(c); return c; },
  fall(){ const S=this.S; if(S.over) return; for(const m of ['access','trust','cred']) if(S[m]<=0) S.over={k:m}; for(const p in PROV) if(S.risk[p]>=100) S.over={k:'risk',p}; },
  check(id,m){ const S=this.S,x=this.sig(id),d=SIG[x.k]; if(S.ap<1||x.st!=='new'||x.tried.includes(m)) return null; S.ap--; S.stat.checks++;
    if(d.m!==m){ x.tried.push(m); return {ok:false}; }
    S.stat.right++; x.st=d.r?'true':'false'; let c=null; if(d.r){ if(this.rnd()<.42) c=this.clue(); } else S.cred=clamp(S.cred+3);
    return {ok:true,real:d.r,clue:c}; },
  preview(id,ch){ const S=this.S,x=this.sig(id),d=SIG[x.k],c=CH[ch]; return Math.round((4+3.5*d.s)*(.35+S[c.m]/100)*(c.best.includes(d.f)?1.4:.7)*(x.st==='true'?1:.6)); },
  act(id,ch){ const S=this.S,x=this.sig(id),d=SIG[x.k],c=CH[ch]; if(S.ap<1||(c.lev&&S.lev<1)) return null; S.ap--; S.stat.acts++; if(c.lev) S.lev--;
    S.sig=S.sig.filter(y=>y!==x);
    if(!d.r){ S.stat.false++; const e={cred:ch==='pub'?-20:-12,trust:-5}; return {wrong:true,fx:this.fx(e)}; }
    const cut=this.preview2(x,ch); const e={...c.d,[x.p]:-cut}; return {wrong:false,fx:this.fx(e)}; },
  preview2(x,ch){ this.S.sig.push(x); const v=this.preview(x.id,ch); this.S.sig.pop(); return v; },
  drop(id){ this.S.sig=this.S.sig.filter(x=>x.id!==id); },
  debunk(id){ const S=this.S,x=this.sig(id); if(S.ap<1||x.st!=='false') return null; S.ap--; this.drop(id); return this.fx({cred:5,trust:2,[x.p]:-6}); },
  bridge(m){ if(this.S.ap<1) return null; this.S.ap--; return this.fx({[m]:8}); },
  monitor(p){ const S=this.S; if(S.mon.includes(p)){ S.mon=S.mon.filter(q=>q!==p); return true; } if(S.ap<1||S.mon.length>=3) return false; S.ap--; S.mon.push(p); return true; },
  sendFile(sid){ const S=this.S; if(S.ap<2||S.file||S.lock>S.week) return null; S.ap-=2;
    if(sid===S.boss){ S.file={w:S.week,ok:true}; const e={cred:8,access:-4}; for(const p in PROV) e[p]=-6; return {ok:true,fx:this.fx(e)}; }
    S.lock=S.week+2; if(!S.out.includes(sid)) S.out.push(sid); return {ok:false,fx:this.fx({cred:-18,access:-6})}; },
  story(){ const S=this.S; const can=STORY.filter(s=>s.wk.includes(S.week)&&!S.seen.includes(s.id)&&(!s.need||S.flags.includes(s.need))); if(!can.length) return null;
    const must=can.filter(s=>s.wk.length===1||(s.need&&s.wk[s.wk.length-1]-S.week<=1)); if(!must.length&&this.rnd()<.12) return null; return this.pick(must.length?must:can); },
  choose(s,i){ const S=this.S,c=s.c[i]; S.seen.push(s.id); if(c.fl) S.flags.push(c.fl); return this.fx(c.d); },
  can(c){ if(!c.need) return true; for(const k in c.need) if(this.S[k]<c.need[k]) return false; return true; },
  endWeek(){ const S=this.S,L=LEVEL[S.level],rep=[]; const g=L.grow*(S.file?.72:1), before={...S.risk};
    for(const p in PROV) S.risk[p]=clamp(S.risk[p]+Math.max(0,((S.week>6?3.4:2.2)-(S.mon.includes(p)?2:0))*g));
    for(const x of S.sig.slice()){ const d=SIG[x.k]; x.age++; const mon=S.mon.includes(x.p)?.6:1;
      if(d.r){ if(x.age>=2){ const v=Math.round((5+4*d.s)*g*mon); S.risk[x.p]=clamp(S.risk[x.p]+v); S.trust=clamp(S.trust-3); S.stat.late++; rep.push({k:'late',x,v}); this.drop(x.id); } else S.risk[x.p]=clamp(S.risk[x.p]+(1+d.s)*g*mon); }
      else if(x.age>=2){ rep.push({k:'faded',x}); this.drop(x.id); } }
    for(const p in PROV) if(before[p]>=65) for(const q of ADJ[p]) S.risk[q]=clamp(S.risk[q]+1.5*g);
    if(S.week===WEEKS-1&&!S.file){ for(const p in PROV) S.risk[p]=clamp(S.risk[p]+7); rep.push({k:'boss'}); }
    for(const p in PROV) S.risk[p]=Math.round(S.risk[p]); this.fall();
    if(!S.over&&S.week>=WEEKS){ S.over={k:'win'}; }
    if(!S.over){ S.week++; S.ap=Math.max(1,L.ap+S.apnext); S.apnext=0; if(S.week%3===0) S.lev=clamp(S.lev+1,0,4); this.deal(); }
    return rep; },
  score(){ const S=this.S,R=Object.values(S.risk),avg=R.reduce((a,b)=>a+b,0)/R.length,max=Math.max(...R); const win=S.over&&S.over.k==='win';
    const pts=Math.max(0,Math.round((win?300:S.week*12)+(100-avg)*4+(S.access+S.trust+S.cred)+(S.file?150:0)-S.stat.false*20)); const g=!win?'–':S.file&&max<45?'S':max<45||(S.file&&max<65)?'A':max<80?'B':'C'; return {pts,g,avg:Math.round(avg),max:Math.round(max)}; }
};
if (typeof module !== 'undefined') module.exports = Game;
