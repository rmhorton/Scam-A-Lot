/* Seeded 2D light swarm. Targets are claimed locally; motion uses steering,
 * neighbor separation, alignment, and occasional mutually beneficial swaps. */
(function(root){
'use strict';
const {Lettering,LightRenderer,requireThat,clamp,smooth,rgb,TAU}=root.LightWriter??require('./lights.js');
const distance2=(a,b)=>(a.x-b.x)**2+(a.y-b.y)**2;
class MessageSwarm {
  constructor(data,preset,makeCanvas){
    this.data=data;this.preset=preset;this.makeCanvas=makeCanvas;this.validate();
    this.width=preset.render.width;this.height=preset.render.height;this.scale=Math.min(this.width,this.height);
    this.fps=preset.render.frame_rate;this.warnings=[];
    this.seed=data.seed>>>0;
    const glyphs=new Lettering(data,preset,makeCanvas);
    const {moving,anchor,size}=glyphs.layouts();
    const count=preset.swarm.count,fixed=data.fixed_line;
    const fixedCount=fixed?Math.floor(count/2):0;
    this.formations=data.messages.map(m=>({
      ...m,color:glyphs.resolveColor(m),
      targets:this.shuffle(glyphs.sampleText(m.text,moving,count-fixedCount,size))
    }));
    this.fixedColor=fixed?glyphs.resolveColor(fixed):null;
    this.fixedLights=fixed?this.shuffle(glyphs.sampleText(fixed.text,anchor,fixedCount,size)).map(point=>({
      ...point,vx:0,vy:0,phase:this.random()*TAU,history:[]
    })):[];
    this.initialSeed=this.seed;this.reset();
    this.renderer=new LightRenderer(preset,makeCanvas);
  }
  validate(){
    const d=this.data,p=this.preset,s=p.swarm;
    requireThat(d.schema_version==='1.0.0'&&p.schema_version==='1.0.0'&&p.sketch==='message-swarm','Incorrect dataset or preset schema.');
    requireThat(d.time_units==='seconds'&&d.duration>0&&Number.isInteger(d.seed),'Invalid duration, seed, or time units.');
    requireThat(Array.isArray(d.messages)&&d.messages.length>=2,'Supply at least two messages.');
    requireThat(d.messages[0].at===0,'The first message must start at 0.');
    requireThat(typeof d.font==='string'&&/^[\w ,.-]+$/.test(d.font),'Invalid font family.');
    requireThat(['bold','normal','100','200','300','400','500','600','700','800','900'].includes(String(d.weight)),'Invalid font weight.');
    if(d.fixed_line!==undefined){
      requireThat(typeof d.fixed_line?.text==='string'&&d.fixed_line.text.trim()&&
        !/[\r\n]/.test(d.fixed_line.text),'fixed_line.text must be a nonempty single line.');
    }
    if(p.export?.background!==undefined)rgb(p.export.background);
    let previousEnd=0;
    d.messages.forEach((m,i)=>{
      requireThat(typeof m.text==='string'&&m.text.trim()&&!/[\r\n]/.test(m.text),'Messages must be nonempty single lines.');
      requireThat(Number.isFinite(m.at)&&m.at>=previousEnd&&m.at<d.duration,'Message timings overlap or lie outside the video.');
      if(i){
        requireThat(Number.isFinite(m.arrive_by)&&m.arrive_by>m.at&&m.arrive_by<=d.duration,
          `Message ${i+1} (${m.text}) needs arrive_by after at and within the duration.`);
        previousEnd=m.arrive_by;
      }
    });
    requireThat(Number.isInteger(s.count)&&s.count>=10&&s.count<=5000,'swarm.count must be an integer from 10 through 5000.');
    for(const k of ['maximum_speed','maximum_acceleration','steering_response','arrival_response','separation_distance','swap_interval_frames'])requireThat(Number.isFinite(s[k])&&s[k]>0,'Invalid swarm.'+k);
    for(const k of ['separation_strength','alignment_strength','wander_strength','release_spread_seconds','swap_minimum_improvement','deadline_pull'])requireThat(Number.isFinite(s[k])&&s[k]>=0,'Invalid swarm.'+k);
    requireThat(d.messages.slice(1).every(m=>s.release_spread_seconds<m.arrive_by-m.at),'Release spread must be shorter than every transition.');
    requireThat(p.layout.width>0&&p.layout.width<=1&&p.layout.height>0&&p.layout.height<=1&&p.layout.center.length===2&&p.layout.center.every(Number.isFinite),'Invalid layout.');
    requireThat([p.render.width,p.render.height,p.render.frame_rate].every(x=>Number.isInteger(x)&&x>0)&&p.render.width%2===0&&p.render.height%2===0,'Use positive integer dimensions/fps and even MP4 dimensions.');
    requireThat(Number.isInteger(p.lights.trail_frames)&&p.lights.trail_frames>=0&&p.lights.trail_frames<=60,'trail_frames must be 0 through 60.');
  }
  random(){let t=this.seed+=0x6D2B79F5;t=Math.imul(t^t>>>15,t|1);t^=t+Math.imul(t^t>>>7,t|61);return ((t^t>>>14)>>>0)/4294967296;}
  shuffle(a){for(let i=a.length-1;i>0;i--){const j=Math.floor(this.random()*(i+1));[a[i],a[j]]=[a[j],a[i]];}return a;}
  reset(){
    this.seed=this.initialSeed;this.frame=0;this.formationIndex=0;this.transition=null;
    this.particles=this.formations[0].targets.map((p,id)=>({id,x:p.x,y:p.y,vx:0,vy:0,target:id,
      generation:0,phase:this.random()*TAU,release:0,history:[]}));
    this.activeParticles=this.particles.length+this.fixedLights.length;this.swapCount=0;this.claimCount=0;
  }
  beginTransition(index){
    this.formationIndex=index;
    const f=this.formations[index],s=this.preset.swarm;
    this.transition={formation:f,claimed:new Int32Array(f.targets.length).fill(-1)};
    for(const p of this.particles){
      // A loose left-to-right release wave, with individual variation.
      p.release=f.at+s.release_spread_seconds*(.6*clamp(p.x*this.scale/this.width)+.4*this.random());
    }
  }
  grid(){
    const cell=this.preset.swarm.separation_distance*2,grid=new Map();
    for(const p of this.particles){const x=Math.floor(p.x/cell),y=Math.floor(p.y/cell),key=x+','+y;
      if(!grid.has(key))grid.set(key,[]);grid.get(key).push(p);}
    return {cell,grid};
  }
  neighbors(p,spatial){
    const x=Math.floor(p.x/spatial.cell),y=Math.floor(p.y/spatial.cell),list=[];
    for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){const cell=spatial.grid.get((x+dx)+','+(y+dy));if(cell)list.push(...cell);}
    return list;
  }
  claim(p){
    const tr=this.transition;let best=-1,cost=Infinity;
    for(let i=0;i<tr.claimed.length;i++)if(tr.claimed[i]===-1){const d=distance2(p,tr.formation.targets[i]);if(d<cost){cost=d;best=i;}}
    requireThat(best!==-1,'No unclaimed target remains.');
    tr.claimed[best]=p.id;p.target=best;p.generation=this.formationIndex;this.claimCount++;
  }
  step(){
    const t=(this.frame+1)/this.fps,dt=1/this.fps,s=this.preset.swarm;
    const next=this.formations[this.formationIndex+1];if(next&&t>=next.at)this.beginTransition(this.formationIndex+1);
    if(this.transition){
      // Rotate processing order so the same IDs do not always get first choice.
      const offset=this.frame%this.particles.length;
      for(let i=0;i<this.particles.length;i++){const p=this.particles[(i+offset)%this.particles.length];
        if(p.generation!==this.formationIndex&&t>=p.release)this.claim(p);}
    }
    const spatial=this.grid();
    if(this.transition&&this.frame%s.swap_interval_frames===0){
      const targets=this.transition.formation.targets;
      for(const p of this.particles){
        if(p.generation!==this.formationIndex)continue;
        for(const q of this.neighbors(p,spatial)){
          if(q.id<=p.id||q.generation!==p.generation)continue;
          const old=Math.sqrt(distance2(p,targets[p.target]))+Math.sqrt(distance2(q,targets[q.target]));
          const swapped=Math.sqrt(distance2(p,targets[q.target]))+Math.sqrt(distance2(q,targets[p.target]));
          // Both agents must benefit. A margin prevents swaps back and forth.
          if(old-swapped>s.swap_minimum_improvement&&distance2(p,targets[q.target])<distance2(p,targets[p.target])&&distance2(q,targets[p.target])<distance2(q,targets[q.target])){
            [p.target,q.target]=[q.target,p.target];this.transition.claimed[p.target]=p.id;this.transition.claimed[q.target]=q.id;this.swapCount++;
          }
        }
      }
    }
    const velocities=[];
    for(const p of this.particles){
      const f=this.formations[p.generation],target=f.targets[p.target];
      const dx=target.x-p.x,dy=target.y-p.y,dist=Math.hypot(dx,dy);
      const progress=p.generation===0?1:clamp((t-f.at)/(f.arrive_by-f.at));
      const urgency=1+s.deadline_pull*smooth((progress-.55)/.45);
      const speed=Math.min(s.maximum_speed,dist*s.arrival_response*urgency);
      let ax=((dist?dx/dist*speed:0)-p.vx)*s.steering_response*urgency;
      let ay=((dist?dy/dist*speed:0)-p.vy)*s.steering_response*urgency;
      let separateX=0,separateY=0,alignX=0,alignY=0,n=0;
      for(const q of this.neighbors(p,spatial)){
        if(q===p)continue;const rx=p.x-q.x,ry=p.y-q.y,d=Math.hypot(rx,ry);
        if(d>0&&d<s.separation_distance){const force=(1-d/s.separation_distance);separateX+=rx/d*force;separateY+=ry/d*force;}
        if(d<spatial.cell){alignX+=q.vx;alignY+=q.vy;n++;}
      }
      // Separation and wandering taper near the destination, preserving legibility.
      const activity=clamp(dist/.03);
      ax+=separateX*s.separation_strength*activity;
      ay+=separateY*s.separation_strength*activity;
      if(n){ax+=(alignX/n-p.vx)*s.alignment_strength*activity;ay+=(alignY/n-p.vy)*s.alignment_strength*activity;}
      ax+=Math.cos(p.phase+t*2.1)*s.wander_strength*activity;
      ay+=Math.sin(p.phase*.83+t*1.7)*s.wander_strength*activity;
      const accel=Math.hypot(ax,ay);if(accel>s.maximum_acceleration){ax*=s.maximum_acceleration/accel;ay*=s.maximum_acceleration/accel;}
      let vx=p.vx+ax*dt,vy=p.vy+ay*dt;const v=Math.hypot(vx,vy);
      if(v>s.maximum_speed){vx*=s.maximum_speed/v;vy*=s.maximum_speed/v;}
      velocities.push({vx,vy});
    }
    this.particles.forEach((p,i)=>{
      if(this.preset.lights.trail_frames){p.history.push({x:p.x,y:p.y});if(p.history.length>this.preset.lights.trail_frames)p.history.shift();}
      p.vx=velocities[i].vx;p.vy=velocities[i].vy;p.x+=p.vx*dt;p.y+=p.vy*dt;
    });
    this.frame++;
  }
  lightColor(p,t){
    if(p.generation===undefined)return this.fixedColor;
    const f=this.formations[p.generation];if(!p.generation)return f.color;
    const from=this.formations[p.generation-1].color;
    const fadeSeconds=Math.min(1.1,f.arrive_by-p.release);
    const u=smooth((t-p.release)/fadeSeconds);
    return f.color.map((v,i)=>Math.round(from[i]+(v-from[i])*u));
  }
  draw(t){
    const targetFrame=Math.max(0,Math.round(t*this.fps));
    if(targetFrame<this.frame)this.reset();
    while(this.frame<targetFrame)this.step();
    const ctx=this.renderer.begin();
    this.drawLights(ctx,t,this.scale,this.preset.lights);
  }
  drawLights(ctx,t,scale,l){
    ctx.globalCompositeOperation='lighter';ctx.lineCap='round';
    for(const light of [...this.particles,...this.fixedLights]){
      const color=this.lightColor(light,t),rgbString=color.join(','),speed=Math.hypot(light.vx,light.vy);
      if(light.history.length>1&&speed>.001){
        ctx.globalAlpha=1;
        for(let i=1;i<light.history.length;i++){
          ctx.strokeStyle=`rgba(${rgbString},${l.trail_opacity*i/light.history.length})`;ctx.lineWidth=l.radius*scale;
          ctx.beginPath();ctx.moveTo(light.history[i-1].x*scale,light.history[i-1].y*scale);ctx.lineTo(light.history[i].x*scale,light.history[i].y*scale);ctx.stroke();
        }
      }
      this.renderer.point(ctx,light,color,t);
    }
    ctx.globalAlpha=1;ctx.globalCompositeOperation='source-over';
  }
}
root.MessageSwarm=MessageSwarm;if(typeof module!=='undefined')module.exports={MessageSwarm};
})(typeof globalThis!=='undefined'?globalThis:this);
