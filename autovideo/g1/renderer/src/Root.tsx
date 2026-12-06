import React from 'react';
import {ContentStyleContext, BrandHeaderContext, VisualScaleContext, type ContentStyle, type BrandHeader} from './ContentStyle';
import {DataChart} from './DataChart';
import {ScatterChart} from './ScatterChart';
import {VisualObject, SvgVisualObject, visualFor} from './VisualObjects';
import {fitComparison,fitHeading,measureText,SANS_FONT,SERIF_FONT} from './TextFit';
import {fitFrame,transformFor} from './Framing';
import {flowPresentation} from './RelationLayout';
import {RelationIndex} from './RelationIndex';
import {ObjectFlow,FlowMap} from './ObjectFlow';
import {flowCameraAt, carriesPicture, linkScenes, transitionAt, comparisonAt, visualStart} from './ShotDirector';
import {DirectedMaterials} from './DirectedMaterials';
import {CodeDemo} from './CodeDemo';
import {StoryObjects,objectColor,revealFrames} from './StoryDirection';
import {AbsoluteFill, Audio, Composition, Img, interpolate, staticFile, useCurrentFrame} from 'remotion';
import {CornerBadge, type Badge} from './Packaging';
import {CreativeVideo, type CreativePreset} from './CreativeForms';
import {IllustratedVideo} from './Illustrated';

type Beat = {id: string; action: string; target_id: string; frame: number; order: number};
type Scene = {id: string; component: string; purpose: string; visual_intent: object; props: any; start_frame: number; end_frame: number; beats: Beat[]; narration_segment_ids: string[]; previous_scene?: Scene; image_reading?: {width:number;height:number;box:number[]}[]; price_layout?: {number_size: number; side_size: number; label_size: number; label_width: number; badge_size: number; unit_size: number; row_gap: number; unit_gap: number; stacked_label: boolean}};
type Segment = {id: string; text: string; start_ms: number; end_ms: number};
type Timeline = {schema_version: string; video: {title: string; width: number; height: number; fps: number; duration_ms: number}; narration: {audio_asset_id: string; segments: Segment[]}; scenes: Scene[]; total_frames: number; audio_public_file: string; caption_cues?: Pick<Segment, 'text' | 'start_ms' | 'end_ms'>[]; presentation?: {preset: 'information_motion' | 'explanation' | 'illustrated_explainer' | CreativePreset; density?: 'large'}; content_structure?: {chapters: {id: string; title: string; narration_segment_ids: string[]}[]}};

const colors = {bg: '#0B1020', panel: '#121B2E', border: '#293750', text: '#F3F6FC', muted: '#A9B7CD', cyan: '#4ED5E6', blue: '#6798FF', orange: '#FFAA55', red: '#FF6175', green: '#64D8A5'};
const font = SANS_FONT;

const activeBeats = (scene: Scene, frame: number) => scene.beats.filter((b) => frame >= b.frame);
const has = (beats: Beat[], action: string, target?: string) => beats.some((b) => b.action === action && (target === undefined || b.target_id === target));
const targetVisible = (beats: Beat[], target: string, sceneId: string) => {
  let visible = has(beats, 'reveal', 'scene') || has(beats, 'reveal', target) || has(beats, 'activate_path', target);
  for (const beat of beats) if (beat.target_id === target || beat.target_id === 'scene') {
    if (beat.action === 'hide') visible = false;
    if (beat.action === 'reveal') visible = true;
  }
  return visible || sceneId === '__default_visible__';
};

// Commands, flags, code and versions must read exactly as written. These fonts draw "-" edge to edge,
// so "--models" looked like "–models": keep a small gap between consecutive hyphens, and keep each
// ASCII token whole on one line when it fits. Must match g2/technical_text.py.
const HYPHEN_GAP_EM = 0.12;
const TECH_RUN = /`[^`\n]{1,40}`|[!-~]{2,40}/g;
const hyphenPieces = (text: string) => {
  const pieces: string[] = [];
  let start = 0;
  for (let i = 0; i < text.length-1; i++) if (text[i] === '-' && text[i+1] === '-') { pieces.push(text.slice(start, i+1)); start = i+1; }
  return [...pieces, text.slice(start)];
};
const Tech = ({text}: {text: string}) => {
  const parts: React.ReactNode[] = [], pattern = new RegExp(TECH_RUN.source, 'g');
  let last = 0, match: RegExpExecArray | null;
  while ((match = pattern.exec(text))) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    const pieces = hyphenPieces(match[0]);
    parts.push(/^[A-Za-z0-9]+$/.test(match[0]) ? match[0] : <span key={match.index} style={{display:'inline-block', maxWidth:'100%'}}>{pieces.map((piece, i) => i < pieces.length-1 ? <span key={i} style={{marginRight:`${HYPHEN_GAP_EM}em`}}>{piece}</span> : piece)}</span>);
    last = match.index + match[0].length;
  }
  parts.push(text.slice(last));
  return <>{parts}</>;
};
const svgTech = (text: string, size: number) => hyphenPieces(text).map((piece, i) => <tspan key={i} dx={i ? size*HYPHEN_GAP_EM : undefined}>{piece}</tspan>);
const Text = ({children, x, y, size = 34, color = colors.text, anchor = 'middle', weight = 500}: any) => <text x={x} y={y} textAnchor={anchor} dominantBaseline="middle" fill={color} fontFamily={font} fontSize={size} fontWeight={weight}>{typeof children === 'string' ? svgTech(children, size) : children}</text>;
const Panel = ({x, y, w, h, fill = colors.panel, stroke = colors.border, r = 24, opacity = 1}: any) => <rect x={x} y={y} width={w} height={h} rx={r} fill={fill} stroke={stroke} strokeWidth="2" opacity={opacity}/>;

function ProcessDiagram({scene, frame}: {scene: Scene; frame: number}) {
  const scale=React.useContext(VisualScaleContext);
  const presentation=React.useMemo(()=>flowPresentation(scene,scale),[scene,scale]);
  if(presentation.mode==='index')return <>
    <svg width="1920" height="1080" viewBox="0 0 1920 1080"><Text x={960} y={220} size={48} weight={650}>{scene.props.title}</Text></svg>
    <RelationIndex scene={scene} frame={frame} layout={presentation.index!}/>
  </>;
  const {nodes, edges, title, takeaway} = scene.props;
  const camera = flowCameraAt(scene,frame,presentation.reason==='capacity-unmet'),layout=camera.layout;
  const beats = activeBeats(scene, frame);
  const highlights = beats.filter((b) => b.action === 'highlight');
  const focusFrame = highlights[highlights.length-1]?.frame;
  const focused = new Set(highlights.filter((b) => b.frame === focusFrame).map((b) => b.target_id));
  if (camera.shot.kind === 'focus') camera.shot.targets.forEach(target => focused.add(target));
  const revealed = (target: string) => beats.find((b) => b.action === 'reveal' && b.target_id === target);
  const alpha = (target: string) => {
    const beat = revealed(target);
    return beat ? interpolate(frame-beat.frame, [0, 10], [.65, 1], {extrapolateLeft:'clamp', extrapolateRight:'clamp'}) : .65;
  };
  const complete = nodes.every((n: any) => revealed(`node:${n.id}`)) && edges.every((e: any) => revealed(`edge:${e.id}`));
  const edgeMap = Object.fromEntries(edges.map((e: any) => [e.id, e]));
  const blockedTargets = new Set(edges.filter((e: any) => e.relation === 'blocked' && focused.has(`edge:${e.id}`)).map((e: any) => e.to));
  const markerId = `${scene.id}_layout_arrow`;
  const positionAlong = (points: any[], t: number) => {
    const lengths = points.slice(1).map((p: any, i: number) => Math.hypot(p.x-points[i].x, p.y-points[i].y));
    let remaining = lengths.reduce((a: number, b: number) => a+b, 0)*t;
    for (let i=0; i<lengths.length; i++) {
      if (remaining <= lengths[i]) {
        const p=points[i], q=points[i+1], f=remaining/Math.max(.001, lengths[i]);
        return {x:p.x+(q.x-p.x)*f, y:p.y+(q.y-p.y)*f};
      }
      remaining-=lengths[i];
    }
    return points[points.length-1];
  };
  return <svg width="1920" height="1080" viewBox="0 0 1920 1080">
    <Text x={960} y={220} size={48} weight={650}>{title}</Text>
    <g transform="translate(180 300)">
      <defs><marker id={markerId} viewBox="0 0 12 12" refX="11" refY="6" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0 L12,6 L0,12 z" fill={colors.cyan}/></marker></defs>
      <defs><clipPath id={`${scene.id}_camera_clip`}><rect width={camera.view.width} height={500}/></clipPath></defs>
      <g clipPath={`url(#${scene.id}_camera_clip)`}><g transform={camera.transform}>
      {layout.edges.map((route: any) => {
        const edge=edgeMap[route.id], target=`edge:${route.id}`;
        const active=focused.has(target), blocked=edge.relation === 'blocked', color=blocked ? colors.red : active ? colors.cyan : colors.muted;
        const point=positionAlong(route.points, ((frame-(focusFrame || 0))%55)/55);
        return <g key={route.id} opacity={alpha(target)}>
          <polyline points={route.points.map((p: any) => `${p.x},${p.y}`).join(' ')} fill="none" stroke={color} strokeWidth={active ? 5 : 3} strokeLinejoin="round" strokeDasharray={blocked ? '14 9' : undefined} markerEnd={blocked ? undefined : `url(#${markerId})`}/>
          {active && !blocked && <circle cx={point.x} cy={point.y} r={8} fill="#FFFFFF"/>}
          {blocked && <g transform={`translate(${route.points[route.points.length-1].x} ${route.points[route.points.length-1].y})`} stroke={colors.red} strokeWidth={4}><line x1={-8} y1={-8} x2={8} y2={8}/><line x1={-8} y1={8} x2={8} y2={-8}/></g>}
          {edge.label && <><rect x={route.label_x-(edge.label.length*layout.edge_font_size+18)/2} y={route.label_y-layout.edge_font_size/2-4} width={edge.label.length*layout.edge_font_size+18} height={layout.edge_font_size+8} rx={6} fill={colors.bg}/><Text x={route.label_x} y={route.label_y} size={layout.edge_font_size} color={color}>{edge.label}</Text></>}
        </g>;
      })}
      {layout.nodes.map((node: any) => {
        const target=`node:${node.id}`, active=focused.has(target), blocked=blockedTargets.has(node.id), icon=visualFor(scene,target);
        const glyphSize=54*layout.scale;
        return <g key={node.id} opacity={alpha(target)}>
          <Panel x={node.x} y={node.y} w={node.width} h={node.height} fill={blocked ? '#372331' : active ? '#183C50' : colors.panel} stroke={blocked ? colors.red : active ? colors.cyan : colors.border} r={18}/>
          {active && <rect x={node.x+8} y={node.y+8} width={node.width-16} height={node.height-16} rx={12} fill="none" stroke={blocked ? colors.red : colors.cyan} opacity={.12+.09*Math.sin(frame/7)}/>}
          {icon && <SvgVisualObject scene={scene} target={target} frame={frame} x={node.x+(node.width-glyphSize)/2} y={node.y+22*layout.scale} size={glyphSize} color={colors.cyan}/>}
          {node.label_lines.map((line: string, i: number) => <Text key={i} x={node.x+node.width/2} y={icon ? node.y+(112+i*46)*layout.scale : node.y+node.height/2+(i-(node.label_lines.length-1)/2)*layout.font_size*1.28} size={layout.font_size} weight={active ? 650 : 500}>{line}</Text>)}
        </g>;
      })}
      </g></g>
      {camera.showMap&&<FlowMap scene={scene} targets={camera.shot.targets}/>}
    </g>
    {complete && <Text x={960} y={852} size={30} color={colors.muted}>{takeaway}</Text>}
  </svg>;
}

function FlowDiagram({scene, frame}: {scene: Scene; frame: number}) {
  if (scene.props.layout) return <ProcessDiagram scene={scene} frame={frame}/>;
  const {nodes, edges, paths} = scene.props;
  const beats = activeBeats(scene, frame);
  const positions: Record<string, [number, number]> = {};
  nodes.forEach((n: any, i: number) => { positions[n.id] = [[390, 960, 1530, 680, 1240, 960, 390, 1530][i], [440, 440, 440, 680, 680, 800, 800, 800][i]]; });
  const activatedPathIds = paths.filter((p: any) => has(beats, 'activate_path', `path:${p.id}`));
  const activatedEdges = new Set(activatedPathIds.flatMap((p: any) => p.edge_ids));
  const shownNodeIds = new Set(nodes.filter((n: any) => targetVisible(beats, `node:${n.id}`, scene.id)).map((n: any) => n.id));
  const shownEdges = edges.filter((e: any) => targetVisible(beats, `edge:${e.id}`, scene.id) && shownNodeIds.has(e.from) && shownNodeIds.has(e.to));
  const contentVisible = shownNodeIds.size > 0 || shownEdges.length > 0;
  return <svg width="1920" height="1080" viewBox="0 0 1920 1080">
    <defs><marker id="arrow" markerWidth="12" markerHeight="12" refX="9" refY="6" orient="auto"><path d="M0,0 L12,6 L0,12 z" fill={colors.muted}/></marker><marker id="arrowActive" markerWidth="12" markerHeight="12" refX="9" refY="6" orient="auto"><path d="M0,0 L12,6 L0,12 z" fill={colors.cyan}/></marker></defs>
    {contentVisible && <><Text x={960} y={218} size={45} weight={650}>信息如何穿过信道？</Text><Text x={960} y={280} size={25} color={colors.muted}>发送端　→　传输路径　→　接收端</Text></>}
    {shownEdges.map((edge: any) => {
      const from = positions[edge.from], to = positions[edge.to];
      const disrupted = has(beats, 'mark_disrupted', `edge:${edge.id}`);
      const active = activatedEdges.has(edge.id);
      const highlighted = has(beats, 'highlight', `edge:${edge.id}`);
      const stroke = disrupted ? colors.red : highlighted ? colors.orange : active ? colors.cyan : colors.muted;
      const y = from[1] === to[1] ? from[1] : (from[1] + to[1]) / 2;
      const x1 = from[0] + (to[0] > from[0] ? 130 : 0), x2 = to[0] - (to[0] > from[0] ? 130 : 0);
      const pulse = frame % 38;
      const dotX = x1 + (x2 - x1) * (pulse / 38);
      return <g key={edge.id}>
        <line x1={x1} y1={y} x2={x2} y2={y} stroke={stroke} strokeWidth={active || highlighted ? 12 : 6} strokeDasharray={disrupted ? '22 12' : undefined} markerEnd={`url(#${active && !disrupted ? 'arrowActive' : 'arrow'})`} opacity={disrupted ? 0.95 : 0.75}/>
        {active && !disrupted && <circle cx={dotX} cy={y} r="16" fill="#FFFFFF" stroke={colors.cyan} strokeWidth="7"/>}
        {disrupted && <g><path d={`M${dotX-20},${y-35} l18,25 -14,8 20,25 18,-36 -15,5 12,-27`} fill={colors.orange} stroke="#FFF0CD" strokeWidth="3"/><circle cx={dotX} cy={y} r="26" fill="none" stroke={colors.red} strokeWidth="3" opacity="0.65"/></g>}
      </g>;
    })}
    {nodes.map((node: any) => {
      const point = positions[node.id];
      const shown = targetVisible(beats, `node:${node.id}`, scene.id);
      if (!shown) return null;
      const highlighted = has(beats, 'highlight', `node:${node.id}`);
      const active = edges.some((e: any) => activatedEdges.has(e.id) && (e.from === node.id || e.to === node.id));
      return <g key={node.id}>
        <rect x={point[0]-130} y={point[1]-66} width="260" height="132" rx="28" fill={highlighted ? '#243856' : colors.panel} stroke={highlighted ? colors.orange : active ? colors.cyan : colors.border} strokeWidth={highlighted ? 6 : 4}/>
        <Text x={point[0]} y={point[1]} size={node.label.length > 7 ? 30 : 38} weight={650}>{node.label}</Text>
      </g>;
    })}
    {has(beats, 'mark_disrupted') && <g><Panel x={660} y={565} w={600} h={76} fill="#321D2A" stroke={colors.red} r={18}/><Text x={960} y={603} size={27} color={colors.orange}>噪声正在干扰传输</Text></g>}
  </svg>;
}

function TitleCard({scene, frame}: {scene: Scene; frame: number}) {
  const beats = activeBeats(scene, frame), p = scene.props;
  const showTitle = targetVisible(beats, 'title', scene.id);
  const showSubtitle = Boolean(p.subtitle) && targetVisible(beats, 'subtitle', scene.id);
  const emphasize = has(beats, 'emphasize', 'title');
  const emphasizeSubtitle = has(beats, 'emphasize', 'subtitle');
  return <svg width="1920" height="1080">{(showTitle || showSubtitle) && <Panel x={220} y={310} w={1480} h={380} />}{showTitle && <Text x={960} y={450} size={emphasize ? 78 : 68} weight={700}>{p.title}</Text>}{showSubtitle && <Text x={960} y={565} size={emphasizeSubtitle ? 42 : 34} color={emphasizeSubtitle ? colors.orange : colors.muted}>{p.subtitle}</Text>}</svg>;
}

function ConceptReveal({scene, frame}: {scene: Scene; frame: number}) {
  const beats = activeBeats(scene, frame), p = scene.props;
  const anyLineShown = p.lines.some((_: string, i: number) => targetVisible(beats, `line:${i}`, scene.id));
  const titleVisible = targetVisible(beats, 'scene', scene.id) || anyLineShown;
  const titleHighlighted = has(beats, 'highlight', 'title');
  return <svg width="1920" height="1080">{titleVisible && <Text x={960} y={250} size={58} color={titleHighlighted ? colors.orange : colors.text} weight={700}>{p.title}</Text>}{p.lines.map((line: string, i: number) => {
    const id = `line:${i}`, shown = targetVisible(beats, id, scene.id) || targetVisible(beats, 'title', scene.id);
    if (!shown) return null;
    const high = has(beats, 'highlight', id);
    return <g key={i}><Panel x={330} y={350+i*130} w={1260} h={92} stroke={high ? colors.orange : colors.border}/><Text x={960} y={396+i*130} size={34} color={high ? colors.orange : colors.text}>{line}</Text></g>;
  })}</svg>;
}

function Comparison({scene, frame}: {scene: Scene; frame: number}) {
  const beats = activeBeats(scene, frame), p = scene.props, diff = has(beats, 'emphasize_difference', 'diff');
  return <svg width="1920" height="1080">{(['left', 'right'] as const).map((side, idx) => {
    if (!targetVisible(beats, `side:${side}`, scene.id)) return null;
    const x = idx ? 1010 : 220, data = p[side], highlighted = has(beats, 'highlight', `side:${side}`) || diff;
    return <g key={side}><Panel x={x} y={310} w={690} h={500} stroke={highlighted ? colors.orange : colors.border}/><Text x={x+345} y={385} size={42} weight={700}>{data.label}</Text>{data.items.map((item: string, i: number) => <Text key={i} x={x+345} y={485+i*76} size={31} color={highlighted ? colors.orange : colors.text}>{item}</Text>)}</g>;
  })}{diff && <Text x={960} y={870} size={30} color={colors.orange}>两种状态的差异</Text>}</svg>;
}

function Timeline({scene, frame}: {scene: Scene; frame: number}) {
  const beats = activeBeats(scene, frame), p = scene.props, spacing = 1120 / (p.events.length - 1);
  return <svg width="1920" height="1080"><line x1="400" y1="520" x2="1520" y2="520" stroke={colors.border} strokeWidth="8"/>{p.events.map((event: any, i: number) => {
    if (!targetVisible(beats, `event:${event.id}`, scene.id)) return null;
    const x = 400+i*spacing, highlighted = has(beats, 'highlight', `event:${event.id}`);
    return <g key={event.id}><circle cx={x} cy="520" r="24" fill={highlighted ? colors.orange : colors.cyan}/><Text x={x} y="590" size={26} color={highlighted ? colors.orange : colors.text}>{event.label}</Text></g>;
  })}</svg>;
}

function BarChart({scene, frame}: {scene: Scene; frame: number}) {
  const beats = activeBeats(scene, frame), p = scene.props, max = Math.max(...p.values, 1), chartTop = 360, chartBottom = 770, slot = 1200 / p.values.length;
  return <svg width="1920" height="1080"><line x1="360" y1={chartBottom} x2="1560" y2={chartBottom} stroke={colors.muted} strokeWidth="3"/><Text x={960} y={275} size={30} color={colors.muted}>单位：{p.unit}</Text>{p.values.map((v: number, i: number) => {
    if (!targetVisible(beats, `bar:${i}`, scene.id)) return null;
    const h = (chartBottom-chartTop)*(v/max), x = 360+i*slot+20, highlighted = has(beats, 'highlight', `bar:${i}`);
    return <g key={i}><rect x={x} y={chartBottom-h} width={slot-40} height={h} rx="14" fill={highlighted ? colors.orange : colors.blue}/><Text x={x+(slot-40)/2} y={chartBottom-h-32} size={26}>{v}</Text><Text x={x+(slot-40)/2} y={chartBottom+48} size={24}>{p.categories[i]}</Text></g>;
  })}</svg>;
}

function SceneVisual({scene, frame}: {scene: Scene; frame: number}) {
  switch (scene.component) {
    case 'title_card': return <TitleCard scene={scene} frame={frame}/>;
    case 'concept_reveal': return <ConceptReveal scene={scene} frame={frame}/>;
    case 'flow_diagram': return <FlowDiagram scene={scene} frame={frame}/>;
    case 'comparison': return <Comparison scene={scene} frame={frame}/>;
    case 'timeline': return <Timeline scene={scene} frame={frame}/>;
    case 'bar_chart': return <BarChart scene={scene} frame={frame}/>;
    default: return null;
  }
}

function LegacyVideo({ir, sceneBackdrops = {}, badge}: {ir: Timeline; sceneBackdrops?: Record<string, string>; badge?: Badge}) {
  const frame = useCurrentFrame();
  const scene = ir.scenes.find((candidate) => frame >= candidate.start_frame && frame < candidate.end_frame) ?? ir.scenes[ir.scenes.length-1];
  const chapters = ir.content_structure?.chapters || [];
  const chapterIndex = chapters.findIndex((c) => c.narration_segment_ids.includes(scene.narration_segment_ids[0]));
  const backdropPath = sceneBackdrops[scene.id];
  const safeBackdrop = typeof backdropPath === 'string' && /^assets\/scene-backgrounds\/scene-\d{2}\.png$/.test(backdropPath)
    ? staticFile(backdropPath) : null;
  const sceneProgress = (frame - scene.start_frame) / Math.max(1, scene.end_frame - scene.start_frame - 1);
  const zoom = interpolate(sceneProgress, [0, 1], [1.035, 1.095], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const panX = interpolate(sceneProgress, [0, 1], [10, -10], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const caption = (ir.caption_cues ?? ir.narration.segments).find((s) => {
    const start = Math.floor((s.start_ms*ir.video.fps+500)/1000), end = Math.floor((s.end_ms*ir.video.fps+500)/1000);
    return frame >= start && frame < end;
  });
  return <AbsoluteFill style={{backgroundColor: colors.bg, color: colors.text, fontFamily: font}}>
    {safeBackdrop && <Img src={safeBackdrop} style={{position: 'absolute', zIndex: 0, width: '100%', height: '100%', objectFit: 'cover', opacity: 0.58, filter: 'blur(18px)', transformOrigin: 'center', transform: `translateX(${panX}px) scale(${zoom * 1.08})`}}/>}
    {safeBackdrop && <AbsoluteFill style={{zIndex: 1, background: 'linear-gradient(90deg, rgba(5,10,19,.50), rgba(5,10,19,.36) 50%, rgba(5,10,19,.50)), linear-gradient(0deg, rgba(5,10,19,.72), rgba(5,10,19,.22) 48%, rgba(5,10,19,.46)'}}/>}
    <AbsoluteFill style={{zIndex: 2}}>{badge ? <CornerBadge badge={badge} dark/> : <div style={{position: 'absolute', left: 80, top: 54, color: colors.cyan, fontSize: 24, letterSpacing: 2}}>AUTOVIDEO　/　G1 · Video IR 0.2</div>}<div style={{position: 'absolute', right: 82, top: 56, color: colors.muted, fontSize: 22}}>知识动画　·　真实中文旁白</div><SceneVisual scene={scene} frame={frame}/>{chapterIndex >= 0 && <div style={{position: 'absolute', left: 180, top: 124, color: colors.muted, fontSize: 26}}>第 {chapterIndex+1} / {chapters.length} 章 · <Tech text={chapters[chapterIndex].title}/></div>}</AbsoluteFill>
    <AbsoluteFill style={{zIndex: 3, justifyContent: 'flex-end', alignItems: 'center', paddingBottom: 92, pointerEvents: 'none'}}>{caption && <div style={{minWidth: 320, maxWidth: 1680, minHeight: 72, padding: '13px 28px', borderRadius: 18, background: 'rgba(5,10,19,.88)', border: `1px solid ${colors.border}`, color: colors.text, textAlign: 'center', fontSize: caption.text.length > 32 ? 30 : 38, lineHeight: 1.4, overflowWrap: 'anywhere', boxSizing: 'border-box'}}><Tech text={caption.text}/></div>}</AbsoluteFill>
    <Audio src={staticFile(ir.audio_public_file)} volume={Math.pow(10, 0/20)}/>
  </AbsoluteFill>;
}

// A separate presentation for the same validated, registered content components.
const paper = {bg:'#F7F8F5', ink:'#202D28', muted:'#69756E', green:'#17784B', line:'#E1E8E1'};
const defaultPaper = paper;
const darkPaper = {bg:'#161513', bgImage:'radial-gradient(ellipse 75% 65% at 50% 42%, #26231F 0%, #171614 65%, #11100E 100%)', surface:'rgba(246,243,237,0.038)', activeSurface:'rgba(246,243,237,0.09)', ink:'#F6F3ED', muted:'#A8A49C', green:'#E85D4A', line:'rgba(246,243,237,0.10)'};
const CHAPTER_ACCENTS = [
  {light:'#AD3523', soft:'#F4EAE5', dark:'#E85D4A', darkSoft:'rgba(246,243,237,0.09)'},
  {light:'#9B650C', soft:'#F6EFE2', dark:'#E5B25D', darkSoft:'rgba(246,243,237,0.09)'},
  {light:'#2F5D73', soft:'#EBF1F4', dark:'#74B0CC', darkSoft:'rgba(246,243,237,0.09)'},
  {light:'#346252', soft:'#EAF1EE', dark:'#6DC2A4', darkSoft:'rgba(246,243,237,0.09)'},
];
const LIGHT_LOCKED_COMPONENTS = new Set(['object_showcase','material_collage','data_chart','scatter_chart','code_demo','flow_diagram']);
const DARK_ELIGIBLE_COMPONENTS = new Set(['title_card','concept_reveal','big_number','comparison']);
function isDarkScene(scene: Scene, ir: Timeline, sceneIndex?: number): boolean {
  if (LIGHT_LOCKED_COMPONENTS.has(scene.component)) return false;
  if (scene.component === 'title_card') return true;
  if (!DARK_ELIGIBLE_COMPONENTS.has(scene.component)) return false;
  const role = scene.props?.story?.role;
  const hasRecap = Boolean(scene.props?.story?.recap?.length);
  const wantsDark = hasRecap || role === 'recap' || role === 'question' || role === 'result';
  if (!wantsDark) return false;
  if (hasRecap || role === 'recap') return true;
  // Prevent back-to-back dark slides unless explicitly title/recap.
  const idx = sceneIndex ?? ir.scenes.indexOf(scene);
  if (idx > 0) {
    const prev = ir.scenes[idx - 1];
    if (prev && !LIGHT_LOCKED_COMPONENTS.has(prev.component)) {
      const prevRole = prev.props?.story?.role;
      const prevDark = prev.component === 'title_card' || Boolean(prev.props?.story?.recap?.length) || prevRole === 'recap' || prevRole === 'question' || (prevRole === 'result' && DARK_ELIGIBLE_COMPONENTS.has(prev.component));
      if (prevDark) return false;
    }
  }
  return true;
}
function sceneAccent(scene: Scene, ir: Timeline, isDark: boolean, contentStyle: ContentStyle | null): {chapterIndex: number; chapterAccent: typeof CHAPTER_ACCENTS[number] | null; accent: string; softTint: string} {
  const chapters = ir.content_structure?.chapters || [];
  const chapterIndex = chapters.findIndex((c) => c.narration_segment_ids.includes(scene.narration_segment_ids[0]));
  const chapterAccent = chapters.length >= 2 && chapterIndex >= 0 ? CHAPTER_ACCENTS[chapterIndex % CHAPTER_ACCENTS.length] : null;
  const lightGreen = contentStyle ? contentStyle.accent : defaultPaper.green;
  const primaryLight = contentStyle ? lightGreen : (chapterAccent ? chapterAccent.light : lightGreen);
  const chapterLight = chapterIndex === 0 ? primaryLight : (chapterAccent ? chapterAccent.light : primaryLight);
  const accent = isDark ? (chapterAccent ? chapterAccent.dark : darkPaper.green) : chapterLight;
  const softTint = isDark ? (chapterAccent?.darkSoft ?? 'rgba(227,106,86,0.14)') : (chapterIndex === 0 && contentStyle ? contentStyle.soft : (chapterAccent?.soft ?? '#F2E8E1'));
  return {chapterIndex, chapterAccent, accent, softTint};
}
function InformationOverlay({ir, frame, isDark, accent}: {ir: Timeline; frame: number; isDark: boolean; accent: string}) {
  const large = ir.presentation?.density === 'large';
  const caption = (ir.caption_cues ?? ir.narration.segments).find((s) => frame >= Math.floor((s.start_ms*30+500)/1000) && frame < Math.floor((s.end_ms*30+500)/1000));
  const textStyle = {overflowWrap:'anywhere', whiteSpace:'normal', wordBreak:'normal', textWrap:'pretty'} as React.CSSProperties;
  return <>
    <div style={{position:'absolute',bottom:60,left:120,right:120,display:'flex',justifyContent:'center',alignItems:'flex-end',minHeight:80}}>{caption && <div style={{maxWidth:1560,padding:'13px 26px',boxSizing:'border-box',background:isDark?'rgba(12,11,10,0.88)':'rgba(28,27,25,0.86)',border:isDark?'1px solid rgba(246,243,237,0.15)':undefined,boxShadow:isDark?'0 12px 30px rgba(0,0,0,0.46)':'0 8px 20px rgba(25,27,26,0.12)',color:'#F6F3ED',borderRadius:14,fontSize:large ? (caption.text.length > 32 ? 36 : 44) : caption.text.length > 32 ? 30 : 38,lineHeight:1.45,textAlign:'center',...textStyle}}><Tech text={caption.text}/></div>}</div>
    <div style={{position:'absolute',left:0,bottom:0,height:4,width:`${100*(frame+1)/ir.total_frames}%`,background:accent}}/>
    <Audio src={staticFile(ir.audio_public_file)}/>
  </>;
}
const ease = (value: number) => 1-Math.pow(1-Math.max(0, Math.min(1, value)), 3);
function InformationVideo({ir, badge, sceneOverride, frameOverride, stageOnly=false, hideStage=false, hideOverlay=false}:
  {ir: Timeline; badge?: Badge; sceneOverride?:Scene; frameOverride?:number; stageOnly?:boolean; hideStage?:boolean; hideOverlay?:boolean}) {
  const contentStyle = React.useContext(ContentStyleContext);
  const brandHeader = React.useContext(BrandHeaderContext);
  const visualScale = React.useContext(VisualScaleContext);
  const lightPaper = contentStyle ? {bg:contentStyle.background, ink:contentStyle.text, muted:contentStyle.muted,
    green:contentStyle.accent, line:contentStyle.line} : defaultPaper;
  const currentFrame = useCurrentFrame(), frame=frameOverride??currentFrame;
  const sceneIndex = sceneOverride?ir.scenes.indexOf(sceneOverride):Math.max(0, ir.scenes.findIndex((s) => frame >= s.start_frame && frame < s.end_frame));
  const scene = sceneOverride??ir.scenes[sceneIndex], p = scene.props;
  const chapters = ir.content_structure?.chapters || [];
  const isDark = !stageOnly && isDarkScene(scene, ir, sceneIndex);
  const {chapterIndex, accent, softTint} = sceneAccent(scene, ir, isDark, contentStyle);
  const paper = isDark
    ? {...darkPaper, green: accent}
    : {...lightPaper, green: accent};
  // Short videos (presentation.density 'large') scale every text size by 1.3; g2/information_motion.py::scaled() mirrors this for text fit.
  const large = ir.presentation?.density === 'large';
  const S = (size: number) => large ? Math.round(size * 1.3) : size;
  const caption = (ir.caption_cues ?? ir.narration.segments).find((s) => frame >= Math.floor((s.start_ms*30+500)/1000) && frame < Math.floor((s.end_ms*30+500)/1000));
  const reveals = scene.beats.filter((b) => b.action === 'reveal');
  const shown = reveals.filter((b) => b.frame <= frame);
  const latest = shown[shown.length-1]?.target_id;
  const comparison=scene.component==='comparison'?comparisonAt(scene,frame):undefined;
  const comparisonFit=React.useMemo(()=>scene.component==='comparison'?fitComparison(p,undefined,large?1.3:1):null,[p,large,scene.component]);
  const motion = (target: string): React.CSSProperties => {
    const beat = reveals.find((b) => b.target_id === target);
    // A comparison needs both subjects as readable context from the beginning.
    // Spoken beats select emphasis, independently of the panels' entrance.
    const t=comparison&&target.startsWith('side:')?comparison.opacity:beat?ease((frame-beat.frame)/revealFrames(scene)):0;
    return {opacity:t, transform:`translateY(${(1-t)*22}px)`, willChange:'transform, opacity'};
  };
  // 'pretty' keeps a line from ending on a single orphaned character ("美" / "分"). 'balance' was tried for headings and
  // split phrases worse ("账" / "从 10 美元…"), because Chinese text has no word gaps to balance on.
  const textStyle = {overflowWrap:'anywhere', whiteSpace:'normal', wordBreak:'normal', textWrap:'pretty'} as React.CSSProperties;
  const panelStyle: React.CSSProperties = isDark
    ? {background:darkPaper.surface, border:`1px solid ${darkPaper.line}`, borderRadius:22, boxShadow:'0 16px 36px rgba(0,0,0,.28)', boxSizing:'border-box'}
    : {background:contentStyle?.surface??'#FFFFFF', border:`1px solid ${paper.line}`, borderRadius:22, boxShadow:'0 12px 32px rgba(26,50,35,.045)', boxSizing:'border-box'};
  const chartLike = scene.component === 'comparison' || scene.component === 'bar_chart';
  const originalHeading = chartLike ? scene.purpose : p.title;
  const chartHeading = scene.component === 'bar_chart' || scene.component === 'data_chart';
  const [heading, chartSubhead] = React.useMemo(() => {
    if (!chartHeading) return [originalHeading, ''];
    const split = originalHeading.lastIndexOf(' · ');
    const main = split > 0 ? originalHeading.slice(0, split) : originalHeading;
    if (split <= 0 || measureText(main, 46, 700, SERIF_FONT) > 1600) return [originalHeading, ''];
    const detail = originalHeading.slice(split + 3);
    // The bars already repeat their explicit unit next to each value.
    return [main, scene.component === 'bar_chart' && detail === p.unit ? '' : detail];
  }, [chartHeading, originalHeading, p.unit, scene.component]);
  const headingSize = React.useMemo(()=>chartHeading ? fitHeading(heading,1600,64,46,measureText,SERIF_FONT) : undefined,[chartHeading,heading]);
  const materialScene = ['object_showcase','material_collage'].includes(scene.component);
  const previous=scene.previous_scene;
  const recapSources=(p.story?.recap??[]).map((id:string)=>ir.scenes.find(s=>s.id===id)).filter(Boolean) as Scene[];
  const sameHeading=!!previous?.props.scene_flow && (chartLike?previous.purpose:previous.props.title)===originalHeading;
  const headingMotion=chartHeading||carriesPicture(scene)||sameHeading?{}:scene.component==='comparison' && p.visuals?.length
    ? {opacity:ease((frame-scene.start_frame)/16)} : motion(scene.component === 'comparison' ? 'side:left' : scene.component === 'flow_diagram'||materialScene ? 'scene' : 'title');
  return <AbsoluteFill style={{background:stageOnly?'transparent':paper.bg, color:paper.ink, fontFamily:font, backgroundImage:stageOnly?undefined:isDark?darkPaper.bgImage:contentStyle?undefined:'radial-gradient(#DDE5DB .8px, transparent .8px)', backgroundSize:isDark?undefined:'26px 26px'}}>
    {!stageOnly&&<>{brandHeader ? <div data-brand-header="content" style={{position:'absolute',left:brandHeader.left,top:brandHeader.top,width:1920-brandHeader.left-brandHeader.right-brandHeader.width-brandHeader.gap,height:brandHeader.height,overflow:'hidden'}}>
      <div style={{position:'absolute',top:20,left:0,right:0,fontSize:21,lineHeight:'28px',color:paper.muted,whiteSpace:'nowrap',overflow:'hidden',textOverflow:'ellipsis'}}>{chapterIndex >= 0 && chapters.length > 1 ? <><span style={{color:paper.green,fontWeight:700,marginRight:10}}>{String(chapterIndex+1).padStart(2,'0')} ·</span>{chapters[chapterIndex].title}</> : (badge?.text||ir.video.title)}</div>
      <div style={{position:'absolute',top:56,left:0,width:40,height:2,borderRadius:1,background:paper.green,opacity:0.78}}/>
    </div> : <><CornerBadge badge={badge} dark={isDark}/><div style={{position:'absolute', right:140, top:72, color:paper.muted, fontSize:22}}>{chapterIndex >= 0 && chapters.length > 1 ? <Tech text={chapters[chapterIndex].title}/> : null}</div></>}
    {scene.component!=='title_card'&&<div style={{position:'absolute',left:140,top:148,width:1640,fontFamily:SERIF_FONT,fontSize:headingSize??(scene.image_reading?(heading.length>24?40:54):materialScene&&heading.length>40?40:large ? (heading.length > 22 ? S(46) : S(55)) : heading.length > 24 ? 54 : 64),fontWeight:700,lineHeight:chartHeading?1.16:1.3,...textStyle,...(chartHeading?{textWrap:'balance'}:{}),...headingMotion}}><Tech text={heading}/>{chartSubhead&&<div style={{fontFamily:SANS_FONT,fontSize:30,fontWeight:500,color:paper.muted,marginTop:6}}><Tech text={chartSubhead}/></div>}</div>}</>}
    <div style={{position:'absolute',inset:0,display:hideStage?'none':undefined}}>
    {recapSources.length ? <div data-story-recap={scene.id} style={{position:'absolute',left:140,top:300,width:1640,height:560,display:'flex',justifyContent:'center',gap:40,alignItems:'center'}}>
      {recapSources.map((source,i)=>{
        const width=recapSources.length===2?800:1120,scale=(width-48)/1640;
        const at=reveals.find(b=>b.target_id===`line:${i}`)?.frame??scene.start_frame+18+i*24;
        const alpha=ease((frame-at)/revealFrames(scene));
        const identities=source.props.story?.entities.slice(0,3)??[],color=identities[0]?.color??paper.green;
        const takeaway=source.props.takeaway||source.props.title||source.purpose;
        return <div key={source.id} style={{width,flex:'none',padding:22,...panelStyle,borderTop:`4px solid ${color}`,opacity:alpha,transform:`translateY(${(1-alpha)*16}px)`}}>
          <div style={{position:'relative',width:width-48,height:620*scale,overflow:'hidden',borderRadius:12}}>
            <div style={{position:'absolute',left:-140*scale,top:-270*scale,width:1920,height:1080,transform:`scale(${scale})`,transformOrigin:'0 0'}}>
              <VisualScaleContext.Provider value={visualScale*scale}><InformationVideo ir={ir} sceneOverride={source} frameOverride={source.end_frame-1} stageOnly/></VisualScaleContext.Provider>
            </div>
          </div>
          <div style={{fontFamily:SERIF_FONT,fontSize:takeaway.length>45?26:30,fontWeight:650,color,lineHeight:1.4,marginTop:18,...textStyle}}><Tech text={takeaway}/></div>
          {!!identities.length&&<div style={{display:'flex',gap:20,fontSize:24,lineHeight:1.4,marginTop:7}}>{identities.map((entity:any)=><span key={entity.id} style={{color:entity.color}}>{entity.name}</span>)}</div>}
        </div>;
      })}
    </div> : scene.component === 'title_card' ? <div style={{position:'absolute',left:180,top:285,width:1520}}>
      <div style={{...motion('title'), ...textStyle, fontFamily:SERIF_FONT, fontSize:large ? (p.title.length > 20 ? S(66) : S(83)) : p.title.length > 30 ? 76 : 92, lineHeight:1.35,fontWeight:700,letterSpacing:-1,maxWidth:1450}}><Tech text={p.title}/></div>
      <div style={{...motion('title'),width:84,height:5,background:paper.green,marginTop:38,borderRadius:3}}/>
      {p.subtitle && <div style={{...motion('subtitle'),...textStyle,maxWidth:1380,marginTop:40,fontSize:p.subtitle.length > 65 ? S(36) : S(42),lineHeight:1.65,color:paper.muted}}><Tech text={p.subtitle}/></div>}
    </div> : <>
      {materialScene && <DirectedMaterials scene={scene} frame={frame}/>}
      {scene.component === 'code_demo' && <CodeDemo scene={scene} frame={frame}/>}
      {scene.component === 'concept_reveal' && <div style={{position:'absolute',left:140,top:p.lines.length === 4 ? 295 : 320,width:1640,display:'grid',gridTemplateColumns:`repeat(${p.lines.length === 4 ? 2 : p.lines.length}, 1fr)`,gap:28}}>
        {p.lines.map((line: string,i: number) => {
          const match = line.match(/^([^：:]{1,16})[：:]\s*([\s\S]+)$/);
          const label = match ? match[1] : line, body = match ? match[2] : '';
          const target=`line:${i}`, active = latest === target, compact = p.lines.length === 4, icon=visualFor(scene,target);
          const labelStyle={...textStyle,fontWeight:650,fontSize:S(compact || label.length > 10 ? 36 : 42),lineHeight:1.4};
          // Establish the objects before the narration reaches their details.
          // Spoken cues still reveal the body and select the active card.
          const cardAccent = active ? paper.green : (isDark ? '#A8A49C' : '#7A7974');
          const cardBg = isDark ? (active ? darkPaper.activeSurface : darkPaper.surface) : panelStyle.background;
          return <div key={i} style={{...panelStyle,position:'relative',overflow:'hidden',background:cardBg,opacity:ease((frame-scene.start_frame)/12),height:compact ? 240 : 400,padding:compact ? '26px 34px' : '34px 36px',border:`1px solid ${active ? (isDark?'rgba(246,243,237,0.22)':paper.line) : paper.line}`,boxShadow:active?(isDark?'0 18px 40px rgba(0,0,0,.38)':'0 14px 34px rgba(25,27,26,.07)'):panelStyle.boxShadow}}>
            {active && <div style={{position:'absolute',left:0,right:0,top:0,height:3,background:paper.green}}/>}
            {icon ? compact ? <div style={{display:'flex',alignItems:'center',gap:18}}><VisualObject scene={scene} target={target} frame={frame} size={52} color={cardAccent}/><div style={{...labelStyle,flex:1}}><Tech text={label}/></div></div> : <><div style={{display:'flex',alignItems:'center',justifyContent:'space-between',marginBottom:22}}><VisualObject scene={scene} target={target} frame={frame} size={64} color={cardAccent}/><span style={{fontSize:20,color:paper.muted}}>{String(i+1).padStart(2,'0')}</span></div><div style={labelStyle}><Tech text={label}/></div></> : <><div style={{fontSize:22,color:active?paper.green:paper.muted,fontWeight:600,letterSpacing:2,marginBottom:compact ? 10 : 29}}>{String(i+1).padStart(2,'0')}</div><div style={labelStyle}><Tech text={label}/></div></>}
            {body && <div style={{...textStyle,...motion(target),color:paper.muted,fontSize:S(compact ? 28 : p.lines.length === 3 ? 30 : 34),lineHeight:compact ? 1.5 : 1.6,marginTop:compact ? 10 : 22}}><Tech text={body}/></div>}
          </div>;
        })}
      </div>}
      {scene.component === 'comparison' && (() => { const fit=comparisonFit!; const cardHeight=Math.min(fit.height, Math.max(350, Math.ceil(Math.max(fit.sides.left.height, fit.sides.right.height))+48)); const compTop=295+Math.round((520-cardHeight)*0.32); return <div style={{position:'absolute',left:140,top:compTop,width:1640,display:'grid',gridTemplateColumns:'1fr 1fr',gap:44}}>
        {(['left','right'] as const).map((side) => {
          const fitted=fit.sides[side];
          const hasFocus=Boolean(comparison?.target);
          const active=comparison?.target===`side:${side}`;
          const inactive=hasFocus && !active;
          const baseMotion=motion(`side:${side}`);
          const panelOpacity=(typeof baseMotion.opacity==='number'?baseMotion.opacity:1)*(inactive?0.54:1);
          const panelTransform=active?'scale(1.012)':baseMotion.transform;
          const iconColor = active ? paper.green : (isDark ? '#A8A49C' : (side==='right' && !hasFocus ? paper.green : '#7A7974'));
          const labelColor = isDark ? (active ? '#F6F3ED' : '#C2BDB4') : (active ? paper.green : (side==='right' && !hasFocus ? paper.ink : '#4E4D49'));
          const sideBg = isDark ? (active ? darkPaper.activeSurface : darkPaper.surface) : (active ? softTint : (!hasFocus && side==='right' ? softTint : '#FFFFFF'));
          return <div key={side} style={{...panelStyle,...baseMotion,position:'relative',overflow:'hidden',opacity:panelOpacity,transform:panelTransform,height:cardHeight,padding:fit.padding,boxSizing:'border-box',background:sideBg,border:`1px solid ${active?(isDark?'rgba(246,243,237,0.22)':paper.line):paper.line}`,boxShadow:active?(isDark?'0 18px 42px rgba(0,0,0,.40)':'0 16px 36px rgba(25,27,26,.08)'):panelStyle.boxShadow}}>
            {active && <div style={{position:'absolute',left:0,right:0,top:0,height:3,background:paper.green}}/>}
            <div style={{display:'flex',alignItems:'center',gap:20,height:fitted.headerHeight,marginBottom:fit.headerGap}}><VisualObject scene={scene} target={`side:${side}`} frame={frame} size={fit.icon} color={iconColor}/><div style={{...textStyle,flex:1,minWidth:0,color:labelColor,fontSize:fit.label,lineHeight:fit.lineHeight,fontWeight:650}}>{fitted.labels.map((line:string,i:number)=><div key={i}><Tech text={line}/></div>)}</div></div>
            <div data-comparison-fits={fit.fits} style={{display:'flex',flexDirection:'column',gap:fit.gap}}>{fitted.items.map((lines:string[],i:number)=><div key={i} style={{display:'flex',gap:15,fontSize:fit.body,lineHeight:fit.lineHeight}}><span style={{color:paper.green,width:15,flex:'none'}}>·</span><div style={{...textStyle,minWidth:0}}>{lines.map((line:string,j:number)=><div key={j} style={{whiteSpace:'nowrap'}}><Tech text={line}/></div>)}</div></div>)}</div>
          </div>;
        })}
      </div>; })()}
      {scene.component === 'flow_diagram' && <ObjectFlow scene={scene} frame={frame}/>}
      {scene.component === 'scatter_chart' && <ScatterChart scene={scene} frame={frame}/>}
      {scene.component === 'data_chart' && <DataChart scene={scene} frame={frame}/>}
      {scene.component === 'big_number' && (() => {
        const entry=ease((frame-scene.start_frame)/12);
        const valBeat=reveals.find((b)=>b.target_id==='line:0');
        const lblBeat=reveals.find((b)=>b.target_id==='line:1');
        const noteBeat=reveals.find((b)=>b.target_id==='line:2');
        const popT=valBeat?Math.max(0,Math.min(1,(frame-valBeat.frame)/16)):0;
        const valScale=1+0.045*Math.sin(popT*Math.PI);
        const lblFocus=lblBeat?ease((frame-lblBeat.frame)/12):entry;
        const noteT=noteBeat?ease((frame-noteBeat.frame)/12):ease((frame-scene.start_frame-18)/12);
        return <div style={{position:'absolute',left:140,top:330,width:1640,height:500,...panelStyle,padding:'0 72px',borderTop:`4px solid ${paper.green}`,display:'flex',flexDirection:'column',justifyContent:'center',alignItems:'center',textAlign:'center'}}>
          {/* Keep the number legible from entry while speech beats accentuate value, label and note. */}
          <div style={{opacity:entry,transform:`scale(${valScale})`,...textStyle,fontSize:p.value.length <= 6 ? 220 : p.value.length <= 9 ? 180 : 140,fontWeight:750,lineHeight:1.1,letterSpacing:-2,color:paper.green}}><Tech text={p.value}/></div>
          <div style={{width:96,height:5,borderRadius:3,background:paper.green,opacity:0.25+0.75*lblFocus,marginTop:14}}/>
          <div style={{...textStyle,opacity:entry*(0.76+0.24*lblFocus),fontSize:S(46),fontWeight:650,lineHeight:1.35,marginTop:18,maxWidth:1496}}><Tech text={p.label}/></div>
          {p.note && <div style={{...textStyle,opacity:Math.max(entry*0.35,noteT),transform:`translateY(${(1-noteT)*10}px)`,fontSize:S(32),lineHeight:1.5,color:paper.muted,marginTop:18,maxWidth:1496}}><Tech text={p.note}/></div>}
        </div>;
      })()}
      {scene.component === 'price_change' && (() => {
        // Compiler and planner use the same measured geometry. It is derived
        // from the unchanged strings rather than requested from the model.
        const rows = p.rows, layout = scene.price_layout;
        const size = layout?.number_size ?? (rows.length === 1 ? 180 : 128), side = layout?.side_size ?? Math.round(size*.42), badge = layout?.badge_size ?? S(52);
        const Value = ({text, color, opacity = 1}: {text: string; color: string; opacity?: number}) => {
          const m = text.match(/^(\D*?)(\d[\d,]*(?:\.\d+)?)(.*)$/), parts = m ? [m[1], m[2], m[3]] : ['', text, ''];
          return <span style={{color, opacity, whiteSpace:'nowrap', fontWeight:750, letterSpacing:-2, lineHeight:1.1}}><span style={{fontSize:side}}>{parts[0]}</span><span style={{fontSize:size}}>{parts[1]}</span><span style={{fontSize:side,fontWeight:650}}>{parts[2]}</span></span>;
        };
        return <div style={{position:'absolute',left:140,top:330,width:1640,height:500,...panelStyle,padding:'0 56px',borderTop:`3px solid ${paper.green}`,display:'flex',flexDirection:'column',justifyContent:'center',boxSizing:'border-box'}}>
          {p.unit && <div style={{...motion('title'),...textStyle,fontSize:layout?.unit_size ?? S(36),lineHeight:1.4,color:paper.muted,marginBottom:layout?.unit_gap ?? 20}}><Tech text={p.unit}/></div>}
          <div style={{display:'flex',flexDirection:'column',gap:layout?.row_gap ?? 34}}>
            {rows.map((row: any, i: number) => {
              const rowTarget = `line:${p.staged ? i*3 : i}`;
              const beat = reveals.find((b) => b.target_id === rowTarget);
              const oldOpacity = beat ? ease((frame-beat.frame)/14) : 0;
              const later = (delay: number) => {
                const target = p.staged ? reveals.find(b => b.target_id === `line:${i*3+(delay===8?1:2)}`) : beat;
                return target ? ease((frame-target.frame-(p.staged?0:delay))/14) : 0;
              };
              const label = <div style={{...textStyle,width:layout?.stacked_label?undefined:layout?.label_width ?? 400,flex:layout?.stacked_label?1:'none',minWidth:0,fontSize:layout?.label_size ?? S(46),fontWeight:650,lineHeight:1.35}}><Tech text={row.label}/></div>;
              const delta = row.change && <div style={{flex:'none',padding:'6px 26px',borderRadius:18,background:row.direction === 'down' ? '#E3F3E9' : '#FBE8E4',color:row.direction === 'down' ? paper.green : '#B3402E',fontSize:badge,fontWeight:750,lineHeight:1.3,opacity:later(20),whiteSpace:'nowrap'}}>{row.direction === 'down' ? '−' : '+'}{row.change}</div>;
              return <div key={i} data-price-layout={layout?.stacked_label?'stacked':'row'} style={{...motion('title'),display:'flex',flexDirection:layout?.stacked_label?'column':'row',alignItems:layout?.stacked_label?'stretch':'center',gap:layout?.stacked_label?12:36,lineHeight:1.1}}>
                {layout?.stacked_label?<div style={{display:'flex',alignItems:'center',gap:36}}>{label}{delta}</div>:label}
                <div style={{flex:1,display:'flex',alignItems:'center',minWidth:0,justifyContent:layout?.stacked_label?'center':undefined}}>
                  {/* Establish a readable comparison immediately; speech strengthens emphasis. */}
                  <Value text={row.before} color={paper.muted} opacity={.65+.35*oldOpacity}/>
                  <svg width={Math.round(size*.62)} height={Math.round(size*.5)} viewBox="0 0 62 50" style={{margin:`0 ${Math.round(size*.18)}px`,flex:'none',opacity:.65+.35*Math.min(oldOpacity,later(8))}}><path d="M2 25 H52 M34 5 L56 25 L34 45" fill="none" stroke={paper.green} strokeWidth="6" strokeLinecap="round" strokeLinejoin="round"/></svg>
                  <Value text={row.after} color={objectColor(scene,rowTarget,paper.green)} opacity={.65+.35*later(8)}/>
                </div>
                {!layout?.stacked_label&&delta}
              </div>;
            })}
          </div>
        </div>;
      })()}
      {scene.component === 'source_card' && <div style={{position:'absolute',left:140,top:330,width:1640,height:500,...panelStyle,padding:'0 56px',borderTop:`3px solid ${paper.green}`,display:'flex',flexDirection:'column',justifyContent:'center',gap:26,boxSizing:'border-box'}}>
        {p.sources.map((source: any, i: number) => <div key={i} style={motion(`line:${i}`)}>
          <div style={{display:'flex',justifyContent:'space-between',alignItems:'baseline',gap:40}}>
            <div style={{...textStyle,fontSize:S(34),fontWeight:650,lineHeight:1.3}}><Tech text={source.title}/></div>
            <div style={{flex:'none',fontSize:S(30),color:paper.muted,whiteSpace:'nowrap'}}>{source.date}</div>
          </div>
          <div style={{fontSize:S(28),lineHeight:1.5,color:paper.green}}><Tech text={source.domain}/></div>
        </div>)}
      </div>}
      {scene.component === 'bar_chart' && (() => {
        const top = Math.max(...p.values, 0) || 1, count = p.categories.length;
        // Keep the full frame of reference visible while speech beats spotlight the active bar.
        const grow = ease((frame - scene.start_frame) / 16);
        const focus = reveals.filter(b => b.target_id.startsWith('bar:') && visualStart(scene,b.frame)<=frame).at(-1)?.target_id;
        const shownValue = (value: number) => `${value.toLocaleString('en-US', {maximumFractionDigits: 3})} ${p.unit}`;
        return <div style={{position:'absolute',left:140,top:330,width:1640,height:500,...panelStyle,padding:'0 56px',borderTop:`3px solid ${paper.green}`,display:'flex',flexDirection:'column',justifyContent:'center',gap:count > 4 ? 22 : 34}}>
          {p.categories.map((category: string, i: number) => {
            const barId = `bar:${i}`;
            const isFocus = focus === barId;
            const dimmed = Boolean(focus) && !isFocus;
            const barColor = objectColor(scene, barId, paper.green);
            return <div key={i} style={{display:'flex',alignItems:'center',gap:32,opacity:dimmed?0.42:1}}>
              <div style={{...textStyle,width:large ? 440 : 360,flex:'none',fontSize:S(count > 4 ? 30 : 34),fontWeight:isFocus?750:600,lineHeight:1.3,color:isFocus?paper.ink:paper.muted}}><Tech text={category}/></div>
              <div style={{flex:1,display:'flex',alignItems:'center',gap:20,minWidth:0}}>
                <div style={{height:count > 4 ? 44 : 58,borderRadius:10,background:barColor,width:`${Math.max(1.2, p.values[i]/top*72*grow)}%`,flex:'none',boxShadow:isFocus?`0 8px 22px ${barColor}44`:undefined}}/>
                <div style={{...textStyle,fontSize:S(count > 4 ? 32 : 38),fontWeight:isFocus?750:650,whiteSpace:'nowrap',color:isFocus?barColor:paper.ink}}><Tech text={shownValue(p.values[i])}/></div>
              </div>
            </div>;
          })}
        </div>;
      })()}
    </>}
    </div>
    {!stageOnly&&scene.component==='concept_reveal'&&(()=>{const anchor=(p.takeaway||(scene.purpose!==heading?scene.purpose:''))?.trim();const safeCaption=!caption||caption.text.length<=48;if(!anchor||anchor===heading||anchor.length>28||!safeCaption)return null;const showAt=scene.start_frame+Math.round((scene.end_frame-scene.start_frame)*0.45);const a=ease((frame-showAt)/16);if(a<=0.01)return null;return <div style={{position:'absolute',left:140,right:140,top:836,textAlign:'center',fontFamily:SERIF_FONT,fontSize:28,fontWeight:600,lineHeight:1.3,color:isDark?paper.green:paper.muted,opacity:a,transform:`translateY(${(1-a)*8}px)`,whiteSpace:'nowrap',overflow:'hidden',textOverflow:'ellipsis'}}><Tech text={anchor}/></div>;})()}
    {!stageOnly&&!hideOverlay&&<InformationOverlay ir={ir} frame={frame} isDark={isDark} accent={paper.green}/>}
  </AbsoluteFill>;
}

function ExplanationVideo({ir, badge}: {ir: Timeline; badge?: Badge}) {
  const frame = useCurrentFrame();
  const contentStyle = React.useContext(ContentStyleContext);
  const scenes=React.useMemo(()=>linkScenes(ir.scenes),[ir.scenes]);
  const linked={...ir,scenes};
  const sceneIdx = scenes.findIndex(s => frame >= s.start_frame && frame < s.end_frame);
  const resolvedIdx = sceneIdx >= 0 ? sceneIdx : scenes.length - 1;
  const scene = scenes[resolvedIdx];
  if (['object_showcase', 'material_collage'].includes(scene.component) && !scene.props.shot_plan) {
    const preset = scene.component === 'material_collage' ? 'dynamic_collage' : 'object_showcase';
    return <CreativeVideo ir={{...ir,presentation:{preset}}} badge={badge} showCaptions/>;
  }
  const transition=transitionAt(scene,frame),previous=scene.previous_scene;
  if(!transition.active||!previous)return <InformationVideo ir={linked} badge={badge}/>;
  const prevIdx = scenes.indexOf(previous);
  const prevDark = isDarkScene(previous, linked, prevIdx >= 0 ? prevIdx : undefined);
  const currDark = isDarkScene(scene, linked, resolvedIdx);
  if (prevDark !== currDark) {
    const {accent} = sceneAccent(scene, linked, currDark, contentStyle);
    return <AbsoluteFill>
      <AbsoluteFill style={{opacity:1-transition.progress}}><InformationVideo ir={linked} badge={badge} sceneOverride={previous} frameOverride={previous.end_frame-1} hideOverlay/></AbsoluteFill>
      <AbsoluteFill style={{opacity:transition.progress}}><InformationVideo ir={linked} badge={badge} sceneOverride={scene} frameOverride={frame} hideOverlay/></AbsoluteFill>
      <InformationOverlay ir={linked} frame={frame} isDark={currDark} accent={accent}/>
    </AbsoluteFill>;
  }
  // Only the picture area dissolves. There is one uninterrupted audio track,
  // caption layer and header; scene timing and chapter boundaries stay intact.
  return <AbsoluteFill>
    <InformationVideo ir={linked} badge={badge} hideStage/>
    <AbsoluteFill style={{clipPath:'inset(280px 80px 150px 80px)'}}>
      <AbsoluteFill style={{opacity:1-transition.progress}}><InformationVideo ir={linked} sceneOverride={previous} frameOverride={previous.end_frame-1} stageOnly/></AbsoluteFill>
      <AbsoluteFill style={{opacity:transition.progress}}><InformationVideo ir={linked} sceneOverride={scene} frameOverride={frame} stageOnly/></AbsoluteFill>
    </AbsoluteFill>
  </AbsoluteFill>;
}

// Hybrid clips contain only the picture. FFmpeg adds one continuous voice and
// caption track after joining them with the still cards.
type FastCardBackgrounds = Record<string,{path:string;still:boolean}>;
function FastCardsVideo({ir, backgrounds}: {ir: Timeline; backgrounds: FastCardBackgrounds}) {
  const frame=useCurrentFrame();
  const scenes=React.useMemo(()=>linkScenes(ir.scenes),[ir.scenes]);
  const linked={...ir,scenes};
  const scene=scenes.find(s=>frame>=s.start_frame&&frame<s.end_frame)??scenes[scenes.length-1];
  const transition=transitionAt(scene,frame),previous=scene.previous_scene;
  // Fit the shared content stage into the hybrid card's picture slot. The
  // comparison panel can use the full native stage height without being cut
  // off by a hand-tuned translate/scale pair in this embedding surface.
  const picture=(current:Scene,at:number)=>{
    const stagePose=fitFrame(current.image_reading?{x:140,y:290,width:1640,height:610}:{x:140,y:300,width:1640,height:590},
      {x:0,y:0,width:1640,height:531},undefined,1),stageTransform=transformFor(stagePose);
    return <AbsoluteFill>
    <Img src={staticFile(backgrounds[current.id].path)} style={{width:1920,height:1080}}/>
    {!backgrounds[current.id].still&&<div style={{position:'absolute',left:140,top:275,width:1640,height:531,overflow:'hidden'}}>
      <div style={{position:'absolute',left:0,top:0,width:1920,height:1080,transform:stageTransform,transformOrigin:'0 0'}}>
        <VisualScaleContext.Provider value={stagePose.zoom}><InformationVideo ir={linked} sceneOverride={current} frameOverride={at} stageOnly/></VisualScaleContext.Provider>
      </div>
    </div>}
  </AbsoluteFill>;
  };
  return <AbsoluteFill>{picture(scene,frame)}
    {transition.active&&previous&&<AbsoluteFill style={{opacity:1-transition.progress}}>{picture(previous,previous.end_frame-1)}</AbsoluteFill>}
  </AbsoluteFill>;
}

type VideoProps = {ir: Timeline; sceneBackdrops?: Record<string, string>; badge?: Badge; fastCardBackgrounds?:FastCardBackgrounds; contentStyle?:ContentStyle;brandHeader?:BrandHeader};
function Video(props: VideoProps) {
  return <ContentStyleContext.Provider value={props.contentStyle}><BrandHeaderContext.Provider value={props.brandHeader}><VideoContent {...props}/></BrandHeaderContext.Provider></ContentStyleContext.Provider>;
}

function VideoContent(props: VideoProps) {
  if(props.fastCardBackgrounds)return <FastCardsVideo ir={props.ir} backgrounds={props.fastCardBackgrounds}/>;
  if (props.ir.presentation?.preset === 'explanation') return <ExplanationVideo {...props}/>;
  if (props.ir.presentation?.preset === 'illustrated_explainer') return <IllustratedVideo ir={props.ir} badge={props.badge}/>;
  if (['information_cards', 'kinetic_typography', 'image_slideshow', 'chat_dialogue', 'object_showcase', 'dynamic_collage'].includes(props.ir.presentation?.preset || '')) return <CreativeVideo ir={props.ir} badge={props.badge}/>;
  return props.ir.presentation?.preset === 'information_motion' ? <InformationVideo ir={props.ir} badge={props.badge}/> : <LegacyVideo {...props}/>;
}

const defaults: Timeline = {schema_version:'0.2', video:{title:'G1',width:1920,height:1080,fps:30,duration_ms:1000}, narration:{audio_asset_id:'audio',segments:[]}, scenes:[], total_frames:30, audio_public_file:'assets/communications_noise.wav'};

export const Root: React.FC = () => <Composition id="G1CommunicationNoise" component={Video} defaultProps={{ir: defaults, sceneBackdrops: {}}} width={1920} height={1080} fps={30} durationInFrames={30} calculateMetadata={({props}) => ({durationInFrames: (props as any).ir.total_frames, fps:30, width:1920, height:1080})}/>;
