/* Version 2: filled, freely falling letter particles. Canvas-based text/particle renderer, hosted by p5.js. All motion is evaluated
 * from absolute time; the random generator is used only during construction. */
(function(root) {
  'use strict';
  const {Lettering,LightRenderer,TAU,clamp,smooth,requireThat,rgb}=root.LightWriter??require('./lights.js');
  const mix=(a,b,x)=>a+(b-a)*x;
  const chars=text=>Array.from(text);
  const finite=Number.isFinite;
  const toHex=color=>'#'+color.map(n=>n.toString(16).padStart(2,'0')).join('');

  // Native v2.1 cue files go straight to the original compiler. Shared message
  // scenes supply generated cue timings and may pin a separate line of lights.
  function adaptMessages(scene,preset,makeCanvas) {
    const lettering=new Lettering(scene,preset,makeCanvas);
    const {moving,anchor,size}=lettering.layouts();
    const timing=preset.fireworks;
    const fixed=scene.fixed_line;
    const anchorLine=fixed?{
      color:lettering.resolveColor(fixed),
      points:lettering.sampleText(fixed.text,anchor,Math.floor(preset.swarm.count/2),size).map((point,i)=>({
        ...point,phase:(i*2.39996323)%TAU
      }))
    }:null;
    const cues=scene.messages.map((message,index)=>{
      const defaults={...timing,...message.fireworks};
      const letters=chars(message.text);
      const color=toHex(lettering.resolveColor(message));
      return {id:`message-${index+1}`,text:message.text,
        layout:{...moving,align:'center',line_spacing:1.3},
        fontSize:size,
        style:{font:scene.font,weight:scene.weight,colors:[color],color_mode:'single'},
        defaults,
        letter_timings:[{line:0,starts:letters.map((_,i)=>message.at+
          (defaults.letter_starts?.[i]??i*defaults.letter_interval))}]
      };
    });
    return {data:{...scene,cues},anchorLine};
  }
  class FireworksText {
    constructor(data,preset,makeCanvas) {
      this.renderer=new LightRenderer(preset,makeCanvas);
      const adapted=data.cues?{data}:adaptMessages(data,preset,makeCanvas);
      this.data=adapted.data;this.anchorLine=adapted.anchorLine;
      this.preset=preset;this.makeCanvas=makeCanvas;
      this.validate();
      this.width=preset.render.width;this.height=preset.render.height;
      this.scale=Math.min(this.width,this.height);
      this.seed=this.data.seed>>>0;this.letters=[];this.sources=[];this.particles=[];
      this.launches=[];this.colors=[];this.warnings=[];
      this.colorIndex(preset.glow.hot_core_color);
      const measurement=makeCanvas(1,1).getContext('2d');
      for(const cue of this.data.cues)this.compileCue(cue,measurement);
      this.particles.sort((a,b)=>a.born-b.born);
      this.lastRenderedTime=0;this.activeParticles=0;
    }
    validate() {
      const d=this.data,p=this.preset;
      requireThat(d.schema_version==='1.0.0' && p.schema_version==='1.0.0','Expected schema_version 1.0.0.');
      requireThat(d.time_units==='seconds','time_units must be seconds.');
      requireThat(finite(d.duration)&&d.duration>0,'duration must be positive.');
      requireThat(Number.isInteger(d.seed),'seed must be an integer.');
      requireThat(Array.isArray(d.cues)&&d.cues.length>0,'Provide at least one text cue.');
      requireThat(p.letters&&p.launch&&p.sparks,'Fireworks particle settings are missing.');
      requireThat([p.render.width,p.render.height,p.render.frame_rate].every(x=>Number.isInteger(x)&&x>0),'Invalid render dimensions/frame rate.');
      requireThat(p.render.width%2===0 && p.render.height%2===0,'MP4 dimensions must be even.');
      requireThat(['filled','outline'].includes(p.letters.fill_mode),'fill_mode must be filled or outline.');
      requireThat(p.letters.sample_spacing_px>=1 && Number.isInteger(p.letters.maximum_sources_per_letter)&&p.letters.maximum_sources_per_letter>0,'Invalid letter sampling settings.');
      for(const key of ['position_jitter_px','ignition_spread_seconds','emission_duration','initial_velocity_spread'])
        requireThat(finite(p.letters[key])&&p.letters[key]>=0,'Invalid letters.'+key);
      requireThat(p.letters.lifetime_variation.length===2&&p.letters.lifetime_variation[0]>0&&p.letters.lifetime_variation[1]>=p.letters.lifetime_variation[0],'Invalid lifetime_variation.');
      requireThat(finite(p.sparks.gravity)&&p.sparks.gravity>=0,'gravity must be nonnegative.');
      requireThat(finite(p.sparks.turbulence_strength)&&p.sparks.turbulence_strength>=0&&p.sparks.turbulence_scale>0&&p.sparks.turbulence_speed>0,'Invalid turbulence settings.');
      requireThat(p.sparks.emission_per_source_per_second>=0 && Number.isInteger(p.sparks.initial_per_source)&&p.sparks.initial_per_source>0,'Invalid emission settings.');
      requireThat(p.sparks.drag_per_second>0 && p.sparks.drag_per_second<=1,'drag_per_second must be in (0,1].');
      requireThat(p.sparks.tail_samples>=1 && p.sparks.tail_seconds>=0,'Invalid tails.');
      requireThat(p.launch.duration>0,'launch.duration must be positive.');
      const ids=new Set();
      for(const cue of d.cues) {
        requireThat(typeof cue.id==='string'&&!ids.has(cue.id),'Cue ids must be unique strings.');ids.add(cue.id);
        requireThat(typeof cue.text==='string'&&cue.text.trim().length,'Cue text must be nonempty.');
        const lines=cue.text.replace(/\r\n?/g,'\n').split('\n');
        requireThat(['center','left','right'].includes(cue.layout.align),'align must be left, center or right.');
        requireThat(cue.layout.center.length===2&&cue.layout.center.every(finite),'Invalid layout.center.');
        requireThat(cue.layout.width>0&&cue.layout.width<=1 && (cue.layout.height??.43)>0 && cue.layout.line_spacing>0,'Invalid text box.');
        requireThat(['single','per_line','per_letter'].includes(cue.style.color_mode),'Unknown color_mode.');
        requireThat(Array.isArray(cue.style.colors)&&cue.style.colors.length>0,'Supply at least one color.');
        cue.style.colors.forEach(rgb);
        requireThat(typeof cue.style.font==='string' && /^[\w ,.-]+$/.test(cue.style.font),'Invalid font family name.');
        requireThat(['normal','bold','100','200','300','400','500','600','700','800','900'].includes(String(cue.style.weight)),'Invalid font weight.');
        for(const key of ['reveal_duration','hold_duration','decay_duration'])
          requireThat(finite(cue.defaults[key])&&cue.defaults[key]>=0,'Invalid '+key);
        requireThat(cue.letter_timings.length===lines.length,'Provide one letter_timings entry per line.');
        const seen=new Set();
        for(const timing of cue.letter_timings) {
          requireThat(Number.isInteger(timing.line)&&timing.line>=0&&timing.line<lines.length&&!seen.has(timing.line),'Invalid/duplicate timing line.');seen.add(timing.line);
          requireThat(Array.isArray(timing.starts)&&timing.starts.length===chars(lines[timing.line]).length,
            `${cue.id}: line ${timing.line} needs ${chars(lines[timing.line]).length} start times (including spaces).`);
          requireThat(timing.starts.every(t=>finite(t)&&t>=0&&t<d.duration),'Letter start times must lie within the clip.');
        }
        const overrides=new Set();
        for(const o of cue.letter_overrides||[]) {
          requireThat(Number.isInteger(o.line)&&o.line>=0&&o.line<lines.length&&Number.isInteger(o.character)&&o.character>=0&&o.character<chars(lines[o.line]).length,'Invalid letter override index.');
          const key=o.line+':'+o.character;requireThat(!overrides.has(key),'Duplicate letter override.');overrides.add(key);
          if(o.color)rgb(o.color);
          for(const name of ['reveal_duration','hold_duration','decay_duration'])if(o[name]!==undefined)
            requireThat(finite(o[name])&&o[name]>=0,'Invalid override '+name);
        }
      }
    }
    random() {
      let t=this.seed+=0x6D2B79F5;t=Math.imul(t^t>>>15,t|1);
      t^=t+Math.imul(t^t>>>7,t|61);return ((t^t>>>14)>>>0)/4294967296;
    }
    range(a) {return mix(a[0],a[1],this.random());}
    colorIndex(hex) {
      let index=this.colors.findIndex(c=>c.hex.toLowerCase()===hex.toLowerCase());
      if(index<0){index=this.colors.length;this.colors.push({hex,rgb:rgb(hex)});}return index;
    }
    compileCue(cue,ctx) {
      const lines=cue.text.replace(/\r\n?/g,'\n').split('\n');
      const font=size=>`${cue.style.weight} ${size}px "${cue.style.font}"`;
      ctx.font=font(100);
      const metrics=ctx.measureText('Hgj'),ascent=metrics.actualBoundingBoxAscent||76,descent=metrics.actualBoundingBoxDescent||22;
      const widthAt100=Math.max(...lines.map(line=>ctx.measureText(line).width));
      const blockAt100=ascent+descent+(lines.length-1)*100*cue.layout.line_spacing;
      const fontSize=cue.fontSize??Math.min(this.width*cue.layout.width/widthAt100*100,
        this.height*(cue.layout.height??.43)/blockAt100*100);
      ctx.font=font(fontSize);
      const blockHeight=blockAt100*fontSize/100;
      const baseline=cue.layout.center[1]*this.height-blockHeight/2+ascent*fontSize/100;
      const boxLeft=(cue.layout.center[0]-cue.layout.width/2)*this.width,boxWidth=cue.layout.width*this.width;
      let colorLetter=0;
      for(let li=0;li<lines.length;li++) {
        const line=chars(lines[li]),lineWidth=ctx.measureText(lines[li]).width;
        const left=boxLeft+(cue.layout.align==='center'?(boxWidth-lineWidth)/2:cue.layout.align==='right'?boxWidth-lineWidth:0);
        const y=baseline+li*fontSize*cue.layout.line_spacing;
        const times=cue.letter_timings.find(x=>x.line===li).starts;
        for(let ci=0;ci<line.length;ci++) {
          if(/\s/.test(line[ci]))continue;
          const override=(cue.letter_overrides||[]).find(o=>o.line===li&&o.character===ci)||{};
          const palette=cue.style.colors;
          const col=override.color||palette[(cue.style.color_mode==='per_line'?li:cue.style.color_mode==='per_letter'?colorLetter:0)%palette.length];colorLetter++;
          const x=left+ctx.measureText(line.slice(0,ci).join('')).width;
          const glyph={cue:cue.id,line:li,character:ci,text:line[ci],start:times[ci],
            reveal:override.reveal_duration??cue.defaults.reveal_duration,
            hold:override.hold_duration??cue.defaults.hold_duration,
            decay:override.decay_duration??cue.defaults.decay_duration,color:this.colorIndex(col),
            x:(x+ctx.measureText(line[ci]).width/2)/this.scale,y:(y-fontSize*.38)/this.scale};
          glyph.holdEnd=glyph.start+glyph.reveal+glyph.hold;
          glyph.end=glyph.holdEnd+glyph.decay;
          if(glyph.end>this.data.duration)this.warnings.push(`${cue.id}: letter ${li}:${ci} is clipped by the end of the video.`);
          this.letters.push(glyph);
          const points=this.glyphPoints(line[ci],font(fontSize),x,y,ctx);
          requireThat(points.length>0,`No visible points for character ${line[ci]}. Check the font.`);
          for(const point of points) {
            const jitter=this.preset.letters.position_jitter_px/this.scale;
            const source={x:point.x+(this.random()-.5)*jitter,y:point.y+(this.random()-.5)*jitter,
              phase:this.random()*TAU,speed:this.range([12,25]),size:this.range([.00065,.0011]),
              ignite:glyph.start+this.random()*glyph.reveal+this.random()*this.preset.letters.ignition_spread_seconds,glyph};
            this.sources.push(source);this.sourceParticles(source);
          }
          if(this.preset.launch.enabled)this.makeLaunch(glyph);
        }
      }
    }
    glyphPoints(char,font,x,baseline,ctx) {
      ctx.font=font;const m=ctx.measureText(char),pad=4;
      const left=m.actualBoundingBoxLeft||0,right=m.actualBoundingBoxRight||m.width;
      const ascent=m.actualBoundingBoxAscent||1,descent=m.actualBoundingBoxDescent||0;
      const w=Math.max(1,Math.ceil(left+right)+pad*2),h=Math.max(1,Math.ceil(ascent+descent)+pad*2);
      const c=this.makeCanvas(w,h),g=c.getContext('2d');g.font=font;g.fillStyle='#fff';
      g.fillText(char,pad+left,pad+ascent);
      const mask=g.getImageData(0,0,w,h).data;
      const alpha=(a,b)=>a<0||b<0||a>=w||b>=h?0:mask[(b*w+a)*4+3];
      const spacing=Math.max(2,Math.round(this.preset.letters.sample_spacing_px));
      const edge=Math.max(1,Math.ceil(spacing*.55)),points=[];
      // Pick a visible edge pixel per grid cell, avoiding gaps in thin strokes.
      for(let gy=pad;gy<h-pad;gy+=spacing)for(let gx=pad;gx<w-pad;gx+=spacing) {
        let selected=null;
        for(let py=gy;py<Math.min(gy+spacing,h-pad)&&!selected;py++)for(let px=gx;px<Math.min(gx+spacing,w-pad);px++) {
          if(alpha(px,py)>150 && (this.preset.letters.fill_mode==='filled'||[alpha(px-edge,py),alpha(px+edge,py),alpha(px,py-edge),alpha(px,py+edge)].some(v=>v<80))) {
            selected={x:(x-left+px-pad)/this.scale,y:(baseline-ascent+py-pad)/this.scale};break;
          }
        }
        if(selected)points.push(selected);
      }
      const cap=this.preset.letters.maximum_sources_per_letter;
      if(points.length<=cap)return points;
      return Array.from({length:cap},(_,i)=>points[Math.floor(i*points.length/cap)]);
    }
    sourceParticles(source) {
      const cfg=this.preset.sparks,g=source.glyph;
      const end=Math.min(this.data.duration,source.ignite+this.preset.letters.emission_duration);
      for(let i=0;i<cfg.initial_per_source;i++)this.spark(source,source.ignite+this.random()*.035,1.3);
      if(cfg.emission_per_source_per_second===0)return;
      const interval=1/cfg.emission_per_source_per_second;
      for(let t=source.ignite+this.random()*interval;t<end;t+=interval) {
        const brightness=t>g.holdEnd?clamp(1-(t-g.holdEnd)/Math.max(g.decay,1e-6)):1;
        this.spark(source,t,brightness);
      }
    }
    spark(source,born,power) {
      const cfg=this.preset.sparks,g=source.glyph,angle=this.random()*TAU,speed=this.random()*this.preset.letters.initial_velocity_spread;
      const variation=this.range(this.preset.letters.lifetime_variation);
      this.addParticle({born,x:source.x,y:source.y,
        vx:Math.cos(angle)*speed,vy:Math.sin(angle)*speed,
        life:Math.max(.05,(g.reveal+g.hold+g.decay)*variation),hold:(g.reveal+g.hold)*variation,
        letter:true,radius:this.range(cfg.radius),power,
        phase:this.random()*TAU,color:g.color});
    }
    addParticle(p) {
      requireThat(this.particles.length<this.preset.limits.maximum_total_particles,
        'Particle budget exceeded. Reduce source count/emission, shorten holds, or increase the preset limit.');
      this.particles.push(p);
    }
    makeLaunch(glyph) {
      const cfg=this.preset.launch;
      const launch={start:Math.max(0,glyph.start-cfg.duration),end:glyph.start,
        x0:glyph.x+(this.random()-.5)*cfg.horizontal_offset,x1:glyph.x,
        y0:cfg.origin_y*this.height/this.scale,y1:glyph.y,color:this.colorIndex(cfg.color)};
      if(launch.end<=launch.start)return;
      this.launches.push(launch);
      for(let t=launch.start;t<launch.end;t+=1/cfg.sparks_per_second) {
        const q=this.launchPoint(launch,t);
        this.addParticle({born:t,x:q.x,y:q.y,vx:(this.random()-.5)*.008,vy:this.range([.015,.04]),
          life:this.range([.12,.30]),radius:this.range([.00055,.001]),power:.8,
          phase:this.random()*TAU,color:launch.color});
      }
    }
    launchPoint(l,t) {
      const u=clamp((t-l.start)/(l.end-l.start));
      return {x:mix(l.x0,l.x1,u),y:mix(l.y0,l.y1,1-Math.pow(1-u,1.4))};
    }
    position(p,age) {
      const s=this.preset.sparks,k=-Math.log(s.drag_per_second);
      const integral=k<1e-8?age:(1-Math.exp(-k*age))/k;
      const gravityIntegral=k<1e-8?age*age/2:(age-integral)/k;
      // A smooth spatial wave field adds deterministic wandering, with no
      // frame-by-frame randomness. Scale is the spatial wavelength.
      const phase=(p.x*.83+p.y*.57)/s.turbulence_scale*TAU;
      const phase2=(p.x*-.41+p.y*.91)/s.turbulence_scale*TAU;
      const u=age*s.turbulence_speed;
      const amplitude=s.turbulence_strength*age;
      const nx=amplitude*((Math.sin(phase+u)-Math.sin(phase))+.35*(Math.sin(phase2+u*1.73)-Math.sin(phase2)));
      const ny=amplitude*((Math.cos(phase2+u*.87)-Math.cos(phase2))+.35*(Math.cos(phase+u*1.41)-Math.cos(phase)));
      return {x:p.x+p.vx*integral+s.wind_acceleration*gravityIntegral+nx,
        y:p.y+p.vy*integral+s.gravity*gravityIntegral+ny};
    }
    draw(t) {
      const ctx=this.renderer.begin();
      const p=this.preset,scale=this.scale;
      const glints=[];
      const bins=7,paths=this.colors.map(()=>Array.from({length:bins},()=>new Path2D()));
      const dots=this.colors.map(()=>Array.from({length:bins},()=>new Path2D()));
      const hot=Array.from({length:bins},()=>new Path2D());
      const dot=(x,y,r,color,intensity,core=true)=>{
        const b=Math.floor(clamp(intensity)*(bins-1));if(b===0)return;
        const path=dots[color][b];path.moveTo((x+r)*scale,y*scale);path.arc(x*scale,y*scale,r*scale,0,TAU);
        if(core) {const cr=r*p.glow.hot_core_fraction;hot[b].moveTo((x+cr)*scale,y*scale);hot[b].arc(x*scale,y*scale,cr*scale,0,TAU);}
      };
      const segment=(a,b,color,intensity)=>{
        const bin=Math.floor(clamp(intensity)*(bins-1));if(bin===0)return;
        const path=paths[color][bin];path.moveTo(a.x*scale,a.y*scale);path.lineTo(b.x*scale,b.y*scale);
      };
      let active=0;
      for(const particle of this.particles) {
        if(particle.born>t)break;
        const age=t-particle.born;if(age>particle.life)continue;active++;
        const fade=particle.letter
          ? Math.pow(clamp(1-Math.max(0,age-particle.hold)/Math.max(.001,particle.life-particle.hold)),p.sparks.fade_power)
          : Math.pow(1-age/particle.life,p.sparks.fade_power);
        const ignition=particle.letter?smooth(age/Math.max(.025,particle.life*.025)):1;
        const twinkle=1-p.sparks.twinkle*.5+p.sparks.twinkle*.5*Math.sin(particle.phase+age*30);
        const intensity=particle.power*fade*twinkle*ignition;
        const end=this.position(particle,age),tail=Math.min(age,p.sparks.tail_seconds);
        let previous=this.position(particle,age-tail);
        for(let i=1;i<=p.sparks.tail_samples;i++) {
          const point=this.position(particle,age-tail+tail*i/p.sparks.tail_samples);
          segment(previous,point,particle.color,intensity*(.2+.8*i/p.sparks.tail_samples));previous=point;
        }
        dot(end.x,end.y,particle.radius,particle.color,intensity);
        if(this.renderer.star&&intensity>.35&&particle.phase<.8){
          glints.push({x:end.x,y:end.y,phase:particle.phase*7.9,intensity});
        }
      }
      for(const launch of this.launches) {
        if(t<launch.start||t>=launch.end)continue;
        const a=this.launchPoint(launch,Math.max(launch.start,t-p.launch.tail_seconds)),b=this.launchPoint(launch,t);
        segment(a,b,launch.color,.7);dot(b.x,b.y,.0013,launch.color,.9);
      }
      // Batched paths keep thousands of sparks from requiring individual blurs.
      for(let c=0;c<this.colors.length;c++) {
        const rgbString=this.colors[c].rgb.join(',');
        for(let b=1;b<bins;b++) {
          const alpha=b/(bins-1);
          for(let pass=p.glow.passes;pass>=1;pass--) {
            ctx.strokeStyle=`rgba(${rgbString},${alpha*p.glow.opacity/(p.glow.passes*1.5)})`;
            ctx.lineWidth=p.glow.radius*scale*2*pass/p.glow.passes;
            ctx.stroke(paths[c][b]);ctx.stroke(dots[c][b]);
          }
          ctx.strokeStyle=`rgba(${rgbString},${alpha*.8})`;ctx.lineWidth=.00075*scale;ctx.stroke(paths[c][b]);
          ctx.fillStyle=`rgba(${rgbString},${alpha})`;ctx.fill(dots[c][b]);
        }
      }
      const core=this.colors[0].rgb.join(',');
      for(let b=1;b<bins;b++){ctx.fillStyle=`rgba(${core},${b/(bins-1)*.85})`;ctx.fill(hot[b]);}
      ctx.globalAlpha=1;
      if(this.anchorLine){
        for(const point of this.anchorLine.points)this.renderer.point(ctx,point,this.anchorLine.color,t);
      }
      for(const point of glints)this.renderer.glint(ctx,point,t,point.intensity);
      ctx.globalAlpha=1;ctx.globalCompositeOperation='source-over';
      this.activeParticles=active+(this.anchorLine?.points.length??0);this.lastRenderedTime=t;
    }
  }
  root.FireworksText=FireworksText;
  if(typeof module!=='undefined')module.exports={FireworksText};
})(typeof globalThis!=='undefined'?globalThis:this);
