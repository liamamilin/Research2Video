import React from 'react';
import {type Story} from './StoryDirection';
import {extent,fitFrame,transformFor} from './Framing';

export type Rect = {x:number;y:number;width:number;height:number};
export type ShotPlan = {version:1;profile:'brief'|'balanced'|'explain';summary_beat_id?:string;
  closing?:'overview'|'hold';cues:{beat_id:string;targets:string[]}[]};
type Scene = {component?:string;start_frame:number;end_frame:number;
  previous_scene?:Scene;props:{shot_plan?:ShotPlan;scene_flow?:{entry:string;profile:keyof typeof PACING};story?:Story;images?:any[];focus_indices?:number[]};
  beats:{id:string;frame:number;target_id?:string}[]};
export type Shot = {kind:'overview'|'carry'|'focus'|'summary';frame:number;targets:string[]};
type Pose = {zoom:number;x:number;y:number};
export const PACING = {
  brief:{overview:27,hold:42,summary:30,transition:10,maxZoom:1.65,minScene:150},
  balanced:{overview:39,hold:57,summary:42,transition:13,maxZoom:1.8,minScene:180},
  explain:{overview:48,hold:75,summary:54,transition:17,maxZoom:1.9,minScene:210},
};
const identity:Pose = {zoom:1,x:0,y:0};
const clamp = (x:number,low:number,high:number)=>Math.max(low,Math.min(high,x));

export function pacingFor(scene:Scene) {
  const base=PACING[scene.props.shot_plan?.profile??scene.props.scene_flow?.profile??'balanced'];
  const story=scene.props.story;
  if(!story)return base;
  const factors={question:[.7,.95,.7],explain:[1,1,1],compare:[1.1,1.3,1.15],
    result:[.65,1.15,1.5],bridge:[.4,.8,.4],recap:[.65,1.25,1.45]}[story.role];
  const reading=(story.density==='dense'?1.15:1)*(story.importance==='key'?1.15:story.importance==='support'?.85:1);
  const hold=Math.max(18,Math.min(Math.round(base.hold*factors[1]*reading),Math.floor((scene.end_frame-scene.start_frame)*.22)));
  return {...base,overview:Math.round(base.overview*factors[0]),hold,
    summary:Math.round(base.summary*factors[2])};
}

// Keep beats anchored to speech; settle motion by that anchor after retiming.
export const visualStart=(scene:Scene,at:number,duration=pacingFor(scene).transition)=>
  Math.max(scene.start_frame,at-duration);

export function carriesPicture(scene:Scene):boolean {
  const previous=scene.previous_scene;
  if(scene.props.scene_flow?.entry!=='carry'||!previous||scene.component!==previous.component
    ||scene.props.story?.recap?.length||previous.props.story?.recap?.length)return false;
  const keys:Record<string,string[]>={object_showcase:['images','focus_indices'],material_collage:['images','focus_indices'],
    scatter_chart:['points','x_label','x_unit','y_label','y_unit','x_hint','y_hint'],
    data_chart:['kind','categories','series','unit'],comparison:['left','right']};
  const fields=keys[scene.component??''];
  return !!fields&&fields.every(key=>JSON.stringify((scene.props as any)[key])===JSON.stringify((previous.props as any)[key]));
}

export function comparisonAt(scene:Scene,frame:number):{opacity:number;target?:string} {
  const carried=carriesPicture(scene);
  const t=clamp((frame-scene.start_frame)/12,0,1);
  const target=scene.beats.filter(b=>b.target_id?.startsWith('side:')&&visualStart(scene,b.frame)<=frame).slice(-1)[0]?.target_id;
  return {opacity:carried?1:1-Math.pow(1-t,3),target:target??(carried?
    comparisonAt(scene.previous_scene!,scene.previous_scene!.end_frame-1).target:undefined)};
}

// Links exist only in the renderer. Beat references keep the carried pose correct
// after voice or speed changes without storing absolute camera timestamps.
export function linkScenes<T extends Scene>(scenes:T[]):T[] {
  const linked:T[]=[];
  scenes.forEach(scene=>linked.push({...scene,previous_scene:linked[linked.length-1]}));
  return linked;
}

export function transitionAt(scene:Scene,frame:number) {
  const previous=scene.previous_scene, flow=scene.props.scene_flow;
  const entry=carriesPicture(scene)?'carry':flow?.entry==='carry'?'dissolve':flow?.entry??'cut';
  const length=previous?Math.max(1,Math.min(pacingFor(scene).transition,
    Math.floor((scene.end_frame-scene.start_frame)/4),Math.floor((previous.end_frame-previous.start_frame)/4))):1;
  const t=clamp((frame-scene.start_frame)/length,0,1);
  return {entry,active:!!previous && entry==='dissolve' && t<1,progress:t*t*(3-2*t),length};
}

export function shotsFor(scene:Scene):Shot[] {
  const plan=scene.props.shot_plan, start=scene.start_frame, end=scene.end_frame;
  const carried=carriesPicture(scene)?shotsFor(scene.previous_scene!).slice(-1)[0].targets:undefined;
  const overview:Shot={kind:carried?'carry':'overview',frame:start,targets:carried??[]};
  if(!plan)return [overview];
  const pace=pacingFor(scene);
  if(scene.props.story?.role==='bridge')return [overview];
  if(end-start<pace.minScene){
    // A short final part already has its context from the previous page. Keep
    // that view, then restore the overview for its closing sentence.
    return carried && plan.closing!=='hold' && end-start>=pace.hold+pace.summary+pace.transition
      ? [overview,{kind:'summary',frame:end-pace.summary,targets:[]}]:[overview];
  }
  const beats=new Map(scene.beats.map(b=>[b.id,b.frame]));
  const summaryBeat=plan.summary_beat_id ? beats.get(plan.summary_beat_id) : undefined;
  const candidates=plan.cues.map(c=>({...c,frame:beats.get(c.beat_id)}))
    .filter((c):c is typeof c & {frame:number}=>c.frame!==undefined)
    .sort((a,b)=>a.frame-b.frame);
  const lastCue=candidates[candidates.length-1]?.frame??start;
  const summaryAt=summaryBeat===undefined?undefined:visualStart(scene,summaryBeat);
  const finish=plan.closing==='hold'?end:summaryBeat!==undefined?(summaryBeat>=lastCue?summaryAt!:end):
    lastCue>end-pace.summary-pace.hold?end:end-pace.summary;
  const focus:Shot[]=[];
  for(const cue of candidates){
    const at=visualStart(scene,cue.frame);
    if(at>=finish)continue;
    const previous=focus[focus.length-1];
    const interrupted=summaryAt!==undefined&&previous&&previous.frame<summaryAt&&at>=summaryAt;
    if(!previous && carried?.join('|')===cue.targets.join('|'))continue;
    if(previous && !interrupted && previous.targets.join('|')===cue.targets.join('|'))continue;
    if(previous && !interrupted && at-previous.frame<pace.hold){
      // Dense speech gets a sustained view of the related objects, rather than
      // a series of short pans. Their native reveals still follow the voice.
      previous.targets=Array.from(new Set([...previous.targets,...cue.targets]));
      continue;
    }
    focus.push({kind:'focus',frame:at,targets:[...cue.targets]});
  }
  const closing=plan.closing==='hold'?undefined:summaryAt??(finish<end?finish:undefined);
  return [overview,...focus,...(closing===undefined?[]:[{kind:'summary' as const,frame:closing,targets:[]}])]
    .sort((a,b)=>a.frame-b.frame);
}

function poseFor(shot:Shot,rects:Record<string,Rect>,view:Rect,maxZoom:number,margin: {x:number;y:number}):Pose {
  const found=shot.targets.map(t=>rects[t]).filter(Boolean);
  if(!['focus','carry'].includes(shot.kind)||!found.length)return identity;
  const x=Math.min(...found.map(r=>r.x)), y=Math.min(...found.map(r=>r.y));
  const right=Math.max(...found.map(r=>r.x+r.width)), bottom=Math.max(...found.map(r=>r.y+r.height));
  const zoom=Math.max(1,Math.min(maxZoom,view.width/(right-x+margin.x),view.height/(bottom-y+margin.y)));
  return {zoom,
    x:clamp(view.x+view.width/2-(x+right)/2*zoom,(view.x+view.width)*(1-zoom),view.x*(1-zoom)),
    y:clamp(view.y+view.height/2-(y+bottom)/2*zoom,(view.y+view.height)*(1-zoom),view.y*(1-zoom))};
}

export function cameraAt(scene:Scene,frame:number,rects:Record<string,Rect>,view:Rect,margin={x:120,y:90},overview?:{targets:string[];hold?:boolean}) {
  const shots=shotsFor(scene), pace=pacingFor(scene);
  let index=0;
  shots.forEach((shot,i)=>{if(shot.frame<=frame)index=i;});
  const overviewPose=overview?.targets.length?poseFor({kind:'focus',frame:scene.start_frame,targets:overview.targets},rects,view,pace.maxZoom,margin):identity;
  const poseForShot=(shot:Shot)=>overview?.hold||shot.kind==='overview'||shot.kind==='summary'?overviewPose:poseFor(shot,rects,view,pace.maxZoom,margin);
  const shot=shots[index], target=poseForShot(shot);
  const previous=poseForShot(shots[Math.max(0,index-1)]);
  const t=clamp((frame-shot.frame)/pace.transition,0,1), ease=t*t*(3-2*t);
  const pose={zoom:previous.zoom+(target.zoom-previous.zoom)*ease,
    x:previous.x+(target.x-previous.x)*ease,y:previous.y+(target.y-previous.y)*ease};
  return {shot,pose,transform:`matrix(${pose.zoom},0,0,${pose.zoom},${pose.x},${pose.y})`};
}

export function materialAt(scene:Scene & {component?:string;props:any},frame:number) {
  const shots=shotsFor(scene), pair=scene.component==='material_collage' && scene.props.images.length===2;
  let index=0;
  shots.forEach((shot,i)=>{if(shot.frame<=frame)index=i;});
  const selection=(until:number)=>{
    let chosen=[scene.props.focus_indices[0]];
    for(const shot of shots.slice(0,until+1)){
      const images=Array.from(new Set(shot.targets.filter(t=>/^(image|region):/.test(t)).map(t=>Number(t.split(':')[1]))));
      if(images.length)chosen=images.slice(-2);
    }
    return pair ? [0,1] : chosen;
  };
  const images=selection(index), previous=selection(Math.max(0,index-1));
  const transition=pacingFor(scene).transition;
  const t=clamp((frame-shots[index].frame)/transition,0,1);
  const ease=t*t*(3-2*t),blend=images.join('|')===previous.join('|')?1:ease;
  const weight=(shot:Shot,image:number)=>{
    const selected=Array.from(new Set(shot.targets.filter(target=>/^(image|region):/.test(target)).map(target=>Number(target.split(':')[1]))));
    return images.length===2 && ['focus','carry'].includes(shot.kind) && selected.length===1 && images.includes(selected[0])
      ? (selected[0]===image ? .65 : .35) : 1/images.length;
  };
  const weights=images.map(image=>weight(shots[Math.max(0,index-1)],image)*(1-ease)+weight(shots[index],image)*ease);
  return {shot:shots[index],images,previous,blend,weights};
}

export function flowRects(props:any):Record<string,Rect> {
  return Object.fromEntries(props.layout.nodes.map((n:any)=>[`node:${n.id}`,
    {x:n.x,y:n.y,width:n.width,height:n.height}]));
}

export function flowCameraAt(scene:any,frame:number,overviewOnly=false) {
  const p=scene.props,whole=p.layout,view={x:0,y:0,width:1560,height:500};
  const bounds=(layout:any)=>extent([...Object.values(flowRects({layout})),...(layout.edges??[]).flatMap((edge:any)=>{
    const label=(p.edges??[]).find((e:any)=>e.id===edge.id)?.label??'';
    return [...edge.points.map((point:any)=>({...point,width:0,height:0})),...(label&&edge.label_x!==undefined?
      [{x:edge.label_x-(label.length*layout.edge_font_size+20)/2,y:edge.label_y-layout.edge_font_size/2-6,
        width:label.length*layout.edge_font_size+20,height:layout.edge_font_size+12}]:[])];
  })]);
  const wholePose=fitFrame(bounds(whole),view,{x:60,y:40},36/whole.font_size);
  const shots=shotsFor(scene),shot=shots.filter(s=>s.frame<=frame).slice(-1)[0]??shots[0];
  const detail=(p.layout_views??[]).find((v:any)=>v.targets.length===shot.targets.length&&v.targets.every((t:string)=>shot.targets.includes(t)));
  const useDetail=!overviewOnly && whole.font_size*wholePose.zoom<30 && shot.kind==='focus' && !!detail;
  const layout=useDetail?detail.layout:whole;
  // A view containing the complete graph is already its own context. A
  // duplicate overview must not consume the space needed to read that graph.
  const showMap=useDetail&&detail.targets.length<p.nodes.length;
  const viewport=showMap?{...view,width:1180}:view;
  const pose=useDetail?fitFrame(bounds(layout),viewport,{x:60,y:40},36/layout.font_size):wholePose;
  return {shot,pose,transform:transformFor(pose),view:viewport,layout,
    visibleTargets:useDetail?detail.targets:null,detail:useDetail,showMap,
    readable:layout.font_size*pose.zoom>=30,
    effectiveFont:layout.font_size*pose.zoom};
}

export function CameraAxis({sceneId,svg,zoom}:{sceneId:string;svg:string;zoom:number}) {
  // At close range the fixed units and metric cards give context. Fade ticks
  // before the camera would crop them halfway through a number.
  const opacity=clamp(1-(zoom-1)/.12,0,1);
  return <div data-shot-axis={sceneId} style={{position:'absolute',inset:0}}>
    <style>{`[data-shot-axis="${sceneId}"] text {opacity:${opacity}}`}</style>
    <div style={{position:'absolute',inset:0}} dangerouslySetInnerHTML={{__html:svg}}/>
  </div>;
}

export function ShotLayer({scene,frame,rects,view,width,height,children}:
  {scene:Scene;frame:number;rects:Record<string,Rect>;view:Rect;width:number;height:number;children:React.ReactNode}) {
  const camera=cameraAt(scene,frame,rects,view);
  if(!scene.props.shot_plan)return <div style={{position:'absolute',inset:0}}>{children}</div>;
  return <div style={{position:'absolute',left:view.x,top:view.y,width:view.width,height:view.height,overflow:'hidden'}}>
    <div style={{position:'absolute',left:-view.x,top:-view.y,width,height,transformOrigin:'0 0',transform:camera.transform}}>{children}</div>
  </div>;
}
