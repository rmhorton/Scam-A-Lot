/* Register a scene by naming its dataset and motion preset. */
const params=new URLSearchParams(location.search);
const effectName=params.get('effect')==='fireworks'?'fireworks':'swarm';
const lookName=params.get('look')==='pixie-dust'?'pixie-dust':'classic';
const sceneName=params.get('scene')==='superpower-suicide'?'superpower-suicide':'super-intelligence';
const originalFireworks=sceneName==='superpower-suicide'&&effectName==='fireworks';
const isSuperIntelligence=sceneName==='super-intelligence';
const DATA_FILE=isSuperIntelligence?'data/messages.json':
  (originalFireworks?'data/superpower-title.json':'data/superpower-to-suicide.json');
const PRESET_FILE=isSuperIntelligence?'presets/super-intelligence.json':
  (originalFireworks?'presets/aerial-embers.json':'presets/negotiating-lights.json');
const backgroundOptions={black:'#000000',green:'#00FF00',blue:'#0000FF'};
const requestedBackground=params.get('key');
let songData,preset,look,fireworksPreset,engine,loadError,startTime,endTime,fps,totalFrames,renderBackground;
let outputFrame=0,captureEnabled=false,captureStarting=false,captureReady=false,downloadURL=null;

P5Capture.setDefaultOptions({disableUi:true,disableScaling:true});

function status(message) { document.getElementById('status').textContent=message; }
function fail(error) { console.error(error);status(`Error: ${error.message || error}`);noLoop(); }
async function downloadReady(blob, context, next) {
  try {
    if (context.format === 'mp4') {
      status('Indexing MP4 keyframes…');
      blob = await repairMp4Keyframes(blob);
    }
    if (downloadURL) URL.revokeObjectURL(downloadURL);
    downloadURL = URL.createObjectURL(blob);
    const link = document.getElementById('download');
    link.href = downloadURL;
    link.download = context.filename;
    link.hidden = false;
    link.textContent = `Download ${context.filename} (${(blob.size / 1048576).toFixed(1)} MB)`;
    status('Video ready');
    // The capture library's continuation downloads its original blob.
    if (context.format === 'mp4') link.click();
    else next();
  } catch (error) {
    fail(error);
  }
}
function freshJSONURL(path) {
  const url=new URL(path,location.href);
  url.searchParams.set('_reload',String(Date.now()));
  return url.href;
}
function setupControls() {
  const form=document.getElementById('controls');
  form.elements.scene.value=sceneName;
  form.elements.effect.value=effectName;
  form.elements.look.value=lookName;
  form.elements.key.value=Object.hasOwn(backgroundOptions,requestedBackground)?requestedBackground:'';
  form.addEventListener('change',()=>form.requestSubmit(form.elements.replay));
}
function preload() {
  // p5 1.x waits for the JSON requests before setup.
  songData=loadJSON(freshJSONURL(DATA_FILE),()=>{},e=>{loadError=Error(`Cannot load ${DATA_FILE}: ${e?.message || e}`);});
  preset=loadJSON(freshJSONURL(PRESET_FILE),()=>{},e=>{loadError=Error(`Cannot load ${PRESET_FILE}: ${e?.message || e}`);});
  const path=`looks/${lookName}.json`;
  look=loadJSON(freshJSONURL(path),()=>{},e=>{loadError=Error(`Cannot load ${path}: ${e?.message || e}`);});
  if(isSuperIntelligence&&effectName==='fireworks'){
    const source='presets/aerial-embers.json';
    fireworksPreset=loadJSON(freshJSONURL(source),()=>{},e=>{loadError=Error(`Cannot load ${source}: ${e?.message || e}`);});
  }
}
function setup() {
  try {
    if(loadError) throw loadError;
    preset={...fireworksPreset,...preset,lights:{...preset.lights,...look.lights},
      sparks:{...fireworksPreset?.sparks,...preset.sparks,...look.fireworks_appearance?.sparks},
      glow:{...fireworksPreset?.glow,...preset.glow,...look.fireworks_appearance?.glow}};
    // The shared scene's cue starts are close together; shorten each launch
    // so it reads as part of its own cue.
    if(fireworksPreset)preset.launch={...preset.launch,duration:.26};
    setupControls();
    pixelDensity(preset.render.pixel_density);
    createCanvas(preset.render.width,preset.render.height).parent('stage');
    document.getElementById('stage').style.aspectRatio=`${preset.render.width} / ${preset.render.height}`;
    background(preset.render.background);
    fps=preset.render.frame_rate;frameRate(fps);noLoop();
    startTime=preset.export.start_seconds;
    endTime=preset.export.end_seconds ?? songData.duration;
    if(params.has('seconds')) {
      const seconds=Number(params.get('seconds'));
      if(!Number.isFinite(seconds)||seconds<=0) throw Error('seconds must be positive.');
      endTime=Math.min(endTime,startTime+seconds);
    }
    if(!(startTime>=0 && endTime>startTime && endTime<=songData.duration)) throw Error('Invalid export interval.');
    totalFrames=Math.ceil((endTime-startTime)*fps-1e-8);
    const exportRequested=params.get('export')==='1'||params.has('seconds');
    captureEnabled=preset.export.auto_start && exportRequested && params.get('preview')!=='1';
    const key=Object.hasOwn(backgroundOptions,requestedBackground)?backgroundOptions[requestedBackground]:undefined;
    renderBackground=key??(captureEnabled?(preset.export.background??preset.render.background):'#000000');
    const keyName=Object.keys(backgroundOptions).find(name=>backgroundOptions[name]===renderBackground);
    preset.palette={...preset.palette,...look.palette,...look.key_palettes?.[keyName]};
    if(preset.export.include_audio) throw Error('Audio muxing is not implemented; use include_audio:false.');
    status('Loading letter fonts…');
    const styles=songData.cues?songData.cues.map(cue=>cue.style):[songData];
    const fonts=[...new Set(styles.map(style=>`${style.weight} 100px "${style.font}"`))];
    Promise.all(fonts.map(font=>document.fonts.load(font))).then(()=>{
      const Effect=effectName==='fireworks'?FireworksText:MessageSwarm;
      engine=new Effect(songData,preset,(w,h)=>{
        const canvas=document.createElement('canvas');canvas.width=w;canvas.height=h;return canvas;
      });
      for(const warning of engine.warnings??[])console.warn(warning);
      status(captureEnabled?'Ready to export':'Preview');
      loop();
    }).catch(fail);
  } catch(e) {fail(e);}
}

function draw() {
  try {
    if(!engine) return;
    // start() initializes the MP4 encoder asynchronously. Freeze animation until
    // it resolves; the initializing draw finishes before capture begins.
    if(captureEnabled && !captureReady) {
      if(!captureStarting) {
        captureStarting=true;noLoop();status('Initializing video encoder…');
        const capture=P5Capture.getInstance();
        capture.start({format:preset.export.format,framerate:fps,
          duration:totalFrames,bitrate:preset.export.bitrate_kbps,verbose:true,
          baseFilename:()=>`light-writer-${sceneName}-${effectName}-${lookName}`,beforeDownload:downloadReady})
          .then(()=>{
            if(capture.state!=='capturing') throw Error('Video encoder failed to start. Check the browser console.');
            captureReady=true;loop();
          }).catch(fail);
      }
      return;
    }
    if(outputFrame>=totalFrames) {
      noLoop();
      if(captureEnabled) {
        const capture=P5Capture.getInstance();
        // The preceding frame has already passed through the capture post-hook.
        // Do not depend on another post-hook to notice the duration limit.
        if(capture.state==='capturing') {
          status('Finalizing video…');capture.stop();
        } else if(capture.state==='encoding') status('Encoding video…');
      } else status('Preview finished. Reload to replay.');
      return;
    }
    const t=startTime+outputFrame/fps;
    engine.draw(t);
    engine.renderer.composite(drawingContext,renderBackground);
    if(outputFrame%fps===0) status(`${captureEnabled?'Exporting':'Preview'} · ${t.toFixed(1)} / ${endTime.toFixed(1)} s · ${engine.activeParticles} lights`);
    outputFrame++;
  } catch(e) {fail(e);}
}
