/* Shared lettering, palette, and Canvas 2D light rendering. */
(function(root){
'use strict';
const TAU=Math.PI*2;
const clamp=(x,a=0,b=1)=>Math.max(a,Math.min(b,x));
const smooth=x=>{x=clamp(x);return x*x*(3-2*x);};
const requireThat=(ok,message)=>{if(!ok)throw Error(message);};
const rgb=hex=>{
  requireThat(typeof hex==='string'&&/^#[0-9a-f]{6}$/i.test(hex),'Use #RRGGBB colors.');
  return [1,3,5].map(i=>parseInt(hex.slice(i,i+2),16));
};
class Lettering {
  constructor(data,preset,makeCanvas){
    this.data=data;this.preset=preset;this.makeCanvas=makeCanvas;
    const {width,height}=preset.render;
    this.width=width;this.height=height;this.scale=Math.min(width,height);
  }
  layouts(){
    const layout=this.preset.layout,fixed=this.data.fixed_line;
    if(!fixed)return {moving:layout};
    const moving={...layout,center:[layout.center[0],layout.center[1]-layout.height*.46],height:layout.height*.64};
    const anchor={...moving,center:[layout.center[0],layout.center[1]+layout.height*.46]};
    const ctx=this.makeCanvas(1,1).getContext('2d');
    const size=Math.min(...[...this.data.messages,fixed].map(line=>this.fitText(ctx,line.text,moving).size));
    return {moving,anchor,size};
  }
  resolveColor(line){
    const hasSlot=line.color_slot!==undefined;
    requireThat(hasSlot!==(line.color!==undefined),
      `"${line.text}" needs either color_slot or color.`);
    if(!hasSlot)return rgb(line.color);
    const palette=this.preset.palette;
    requireThat(typeof line.color_slot==='string'&&palette&&Object.hasOwn(palette,line.color_slot),
      `"${line.text}" uses unknown palette slot "${line.color_slot}".`);
    return rgb(palette[line.color_slot]);
  }
  fitText(ctx,text,layout){
    ctx.font=`${this.data.weight} 100px "${this.data.font}"`;
    const metrics=ctx.measureText(text);
    const ascent=metrics.actualBoundingBoxAscent||75;
    const descent=metrics.actualBoundingBoxDescent||1;
    const size=Math.min(this.width*layout.width/metrics.width*100,
      this.height*layout.height/(ascent+descent)*100);
    return {size,ascent,descent};
  }
  sampleText(text,layout,n,sharedSize){
    const c=this.makeCanvas(this.width,this.height),g=c.getContext('2d');
    const fit=this.fitText(g,text,layout),size=sharedSize??fit.size;
    g.font=`${this.data.weight} ${size}px "${this.data.font}"`;
    const metrics=g.measureText(text);
    const x=this.width*layout.center[0]-metrics.width/2;
    const y=this.height*layout.center[1]+(fit.ascent-fit.descent)*size/200;
    g.fillStyle='#fff';g.fillText(text,x,y);
    const pixels=g.getImageData(0,0,this.width,this.height).data;
    // A shared regular grid keeps each word evenly sampled. Binary-search the
    // spacing, then thin the resulting point set evenly to exactly n targets.
    const pointsAt=step=>{
      const points=[];
      for(let py=step/2;py<this.height;py+=step)for(let px=step/2;px<this.width;px+=step)
        if(pixels[(Math.floor(py)*this.width+Math.floor(px))*4+3]>160)points.push({x:px/this.scale,y:py/this.scale});
      return points;
    };
    let low=1,high=Math.max(this.width,this.height),best=pointsAt(low);
    requireThat(best.length>=n,'Text is too small for this many lights. Increase resolution or reduce count.');
    for(let i=0;i<18;i++){const step=(low+high)/2,points=pointsAt(step);if(points.length>=n){low=step;best=points;}else high=step;}
    const selected=Array.from({length:n},(_,i)=>best[Math.floor(i*best.length/n)]);
    return selected;
  }
}

class LightRenderer {
  constructor(preset,makeCanvas){
    this.settings=preset.lights;
    this.layer=makeCanvas(preset.render.width,preset.render.height);
    this.scale=Math.min(this.layer.width,this.layer.height);
    this.sprites=new Map();
    this.glow=makeCanvas(64,64);
    const ctx=this.glow.getContext('2d');
    const gradient=ctx.createRadialGradient(32,32,0,32,32,32);
    gradient.addColorStop(0,'rgba(255,255,255,1)');
    gradient.addColorStop(.12,'rgba(255,255,255,.95)');
    gradient.addColorStop(.30,'rgba(255,255,255,.30)');
    gradient.addColorStop(1,'rgba(255,255,255,0)');
    ctx.fillStyle=gradient;ctx.fillRect(0,0,64,64);
    if(this.settings.sparkle){
      this.star=makeCanvas(64,64);
      const ctx=this.star.getContext('2d');
      ctx.fillStyle='white';ctx.beginPath();
      for(let i=0;i<8;i++){
        const theta=i*TAU/8,r=i%2?3.5:30;
        ctx.lineTo(32+Math.cos(theta)*r,32+Math.sin(theta)*r);
      }
      ctx.closePath();ctx.fill();
    }
    this.makeCanvas=makeCanvas;
  }
  sprite(color){
    const key=color.join(',');
    if(this.sprites.has(key))return this.sprites.get(key);
    const tile=this.makeCanvas(64,64),ctx=tile.getContext('2d');
    ctx.drawImage(this.glow,0,0);
    ctx.globalCompositeOperation='source-in';ctx.fillStyle=`rgb(${key})`;ctx.fillRect(0,0,64,64);
    if(this.sprites.size>=512)this.sprites.clear();
    this.sprites.set(key,tile);
    return tile;
  }
  begin(){
    const ctx=this.layer.getContext('2d');
    ctx.globalAlpha=1;ctx.clearRect(0,0,this.layer.width,this.layer.height);
    ctx.globalCompositeOperation='lighter';ctx.lineCap='round';
    return ctx;
  }
  point(ctx,point,color,t,opacity=1){
    const l=this.settings,scale=this.scale;
    const x=point.x*scale,y=point.y*scale;
    const brightness=opacity*(1-l.twinkle*.5+l.twinkle*.5*Math.sin(point.phase+t*3));
    const radius=l.glow_radius*scale;
    ctx.globalAlpha=brightness;
    ctx.drawImage(this.sprite(color),x-radius,y-radius,radius*2,radius*2);
    ctx.fillStyle='rgba(255,245,235,.9)';
    ctx.beginPath();ctx.arc(x,y,l.radius*scale*.55,0,TAU);ctx.fill();
    this.glint(ctx,point,t,opacity);
  }
  glint(ctx,point,t,opacity){
    if(!this.star)return;
    const scale=this.scale,sparkle=this.settings.sparkle;
    // An individual phase and rate keep seeded flashes independent.
    const cycle=t*(1.1+.4*Math.sin(point.phase))+point.phase;
    const age=cycle-Math.floor(cycle);
    if(age>=sparkle.duty)return;
    const flash=Math.sin(Math.PI*age/sparkle.duty)**2;
    const r=sparkle.radius*scale*(.62+.38*flash);
    ctx.globalAlpha=flash*opacity;
    ctx.drawImage(this.star,point.x*scale-r,point.y*scale-r,r*2,r*2);
  }
  composite(ctx,background){
    ctx.globalAlpha=1;ctx.globalCompositeOperation='source-over';
    ctx.fillStyle=background;ctx.fillRect(0,0,this.layer.width,this.layer.height);
    ctx.drawImage(this.layer,0,0);
  }
}

const api={Lettering,LightRenderer,requireThat,clamp,smooth,rgb,TAU};
root.LightWriter=api;
if(typeof module!=='undefined')module.exports=api;
})(typeof globalThis!=='undefined'?globalThis:this);
