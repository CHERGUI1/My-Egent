import React from 'react';
import {interpolate, spring, useCurrentFrame, useVideoConfig} from 'remotion';
import {amiri, C, arabic} from './theme';

export const clamp = {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'} as const;
export const useT = () => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  return {frame, fps, t: frame / fps};
};

// Scene: horizontal spring in / out
export const Scene: React.FC<{from: number; to: number; children: React.ReactNode}> = ({from, to, children}) => {
  const {frame, fps} = useT();
  const f0 = from * fps, f1 = to * fps;
  if (frame < f0 - 2 || frame > f1 + 16) return null;
  const enter = spring({frame: frame - f0, fps, durationInFrames: 22, config: {damping: 200}});
  const exit = interpolate(frame, [f1 - 6, f1 + 12], [0, 1], clamp);
  return (
    <div style={{position: 'absolute', inset: 0, transform: `translateX(${-(1 - enter) * 150 + exit * 150}px)`, opacity: Math.min(enter, 1 - exit)}}>
      {children}
    </div>
  );
};

const hill = (base: number, amp: number, f: number, ph: number, w = 1500) => {
  let d = `M0 1100 L0 ${base}`;
  for (let x = 0; x <= w; x += 30) d += ` L${x} ${(base + amp * Math.sin(x * f + ph) + amp * 0.4 * Math.sin(x * f * 2.3 + ph * 1.7)).toFixed(1)}`;
  return d + ` L${w} 1100 Z`;
};

// Layered sand hills with continuous parallax (never stops).
export const HillsBack: React.FC = () => {
  const {t} = useT();
  return (
    <>
      <svg width={1500} height={1100} style={{position: 'absolute', left: -210, top: 0, transform: `translateX(${Math.sin(t * 0.18) * 18}px)`}}>
        <path d={hill(500, 22, 0.006, 0.4)} fill={C.sand0} />
      </svg>
      <svg width={1500} height={1100} style={{position: 'absolute', left: -210, top: 0, transform: `translateX(${Math.sin(t * 0.22 + 1) * 34}px)`}}>
        <path d={hill(565, 26, 0.0048, 2.1)} fill={C.sand1} />
      </svg>
    </>
  );
};
export const HillsFront: React.FC<{boost?: number}> = ({boost = 0.3}) => {
  const {t} = useT();
  return (
    <>
      <svg width={1500} height={1100} style={{position: 'absolute', left: -210, top: 0, transform: `translateX(${Math.sin(t * 0.26 + 2) * 62}px)`}}>
        <path d={hill(655, 28, 0.0042, 4.2)} fill={C.sand2} />
      </svg>
      <Particles intensity={boost} />
    </>
  );
};
export const Particles: React.FC<{intensity: number}> = ({intensity}) => {
  const {t} = useT();
  return (
    <svg width={1080} height={1100} style={{position: 'absolute', inset: 0, pointerEvents: 'none'}}>
      {Array.from({length: 34}).map((_, i) => {
        const speed = 18 + ((i * 7) % 26);
        const y = 700 - ((t * speed + i * 97) % 760);
        const x = ((i * 173) % 1040) + 20 + Math.sin(t * 0.8 + i) * 14;
        const flick = 0.5 + 0.5 * Math.sin(t * 1.7 + i * 1.3);
        return <circle key={i} cx={x} cy={y} r={2.5 + (i % 4)} fill="#E6B93E" opacity={intensity * (0.25 + 0.5 * flick)} />;
      })}
    </svg>
  );
};

export const Badge: React.FC<{text: string; x: number; y: number; w?: number; at: number; size?: number; strong?: boolean}> = ({text, x, y, w = 620, at, size = 40, strong}) => {
  const {frame, fps, t} = useT();
  const s = spring({frame: frame - at * fps, fps, durationInFrames: 18, config: {damping: 14}});
  if (frame < at * fps) return null;
  const bob = Math.sin(t * 1.6 + x) * 5;
  return (
    <div style={{position: 'absolute', left: x - w / 2, top: y + bob, width: w, opacity: Math.min(s, 1), transform: `scale(${0.85 + 0.15 * s})`, ...arabic}}>
      <div style={{display: 'inline-block', maxWidth: w, padding: '16px 34px', borderRadius: 48, background: strong ? '#FFF3CF' : C.parch, border: `2px solid ${C.gold}`, boxShadow: '0 8px 22px rgba(139,105,60,0.22)', fontFamily: amiri, fontWeight: 700, fontSize: size, lineHeight: 1.4, color: C.ink}}>
        {text}
      </div>
    </div>
  );
};

export const Card: React.FC<{x: number; y: number; w: number; at: number; children: React.ReactNode; tag?: string}> = ({x, y, w, at, children, tag}) => {
  const {frame, fps, t} = useT();
  const s = spring({frame: frame - at * fps, fps, durationInFrames: 20, config: {damping: 15}});
  if (frame < at * fps) return null;
  return (
    <div style={{position: 'absolute', left: x - w / 2, top: y + Math.sin(t * 1.2) * 4, width: w, opacity: Math.min(s, 1), transform: `scale(${0.9 + 0.1 * s})`}}>
      <div style={{background: C.parch, border: `2px solid ${C.gold}`, borderRadius: 18, padding: '34px 40px', boxShadow: '0 14px 34px rgba(139,105,60,0.28)', ...arabic}}>{children}</div>
      {tag && (
        <div style={{position: 'absolute', left: 22, bottom: -22, padding: '6px 22px', borderRadius: 24, background: C.gold, color: C.parch, fontFamily: amiri, fontWeight: 700, fontSize: 28}}>{tag}</div>
      )}
    </div>
  );
};

// Calligraphic circular medallion (never a face).
export const Medallion: React.FC<{label: string; x: number; y: number; size?: number; at?: number}> = ({label, x, y, size = 270, at = 0}) => {
  const {frame, fps} = useT();
  const s = spring({frame: frame - at * fps, fps, durationInFrames: 22, config: {damping: 14}});
  const r = size / 2;
  if (frame < at * fps) return null;
  return (
    <div style={{position: 'absolute', left: x - r, top: y - r, width: size, height: size, transform: `scale(${s})`}}>
      <div style={{position: 'absolute', inset: 0, borderRadius: '50%', background: C.parch, border: `3px solid ${C.gold}`, boxShadow: `0 0 ${26 + 10 * Math.sin(frame / 22)}px rgba(197,155,39,0.4)`}} />
      <svg width={size} height={size} style={{position: 'absolute', inset: 0, transform: `rotate(${frame * 0.25}deg)`}}>
        <circle cx={r} cy={r} r={r - 14} fill="none" stroke={C.gold} strokeOpacity={0.7} strokeWidth={1.8} strokeDasharray="3 9" />
        {Array.from({length: 12}).map((_, i) => {
          const a = (i / 12) * Math.PI * 2;
          return <circle key={i} cx={r + (r - 14) * Math.cos(a)} cy={r + (r - 14) * Math.sin(a)} r={3.4} fill={C.gold} />;
        })}
      </svg>
      <div style={{position: 'absolute', inset: 26, borderRadius: '50%', border: `1px solid rgba(197,155,39,0.6)`}} />
      <div style={{position: 'absolute', inset: 0, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: size * 0.14, ...arabic}}>
        <div style={{fontFamily: amiri, fontWeight: 700, fontSize: size * 0.2, lineHeight: 1.2, color: C.goldDark}}>{label}</div>
      </div>
    </div>
  );
};

// ---------- flat-vector scenery ----------
export const Gate: React.FC = () => {
  const {t} = useT();
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      <defs>
        <linearGradient id="gl" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stopColor="#FFF1C4" /><stop offset="1" stopColor="#E9C46A" /></linearGradient>
      </defs>
      <path d="M470 330 A70 70 0 0 1 610 330 Z" fill="#D9C193" stroke="#B89B5E" strokeWidth={3} transform="translate(0,-30)" />
      <path d="M540 230 l-12 14 a14 14 0 1 0 12 -6 z" fill={C.gold} transform="translate(0,-16)" opacity={0.0} />
      <rect x={380} y={330} width={320} height={330} fill="#EFE2C6" stroke="#B89B5E" strokeWidth={3} />
      {[0, 1, 2, 3, 4, 5].map((i) => <rect key={i} x={380 + i * 56} y={314} width={36} height={18} fill="#EFE2C6" stroke="#B89B5E" strokeWidth={3} />)}
      <path d="M455 660 V480 A85 85 0 0 1 625 480 V660 Z" fill="url(#gl)" stroke="#B89B5E" strokeWidth={4} />
      <path d="M455 660 V480 A85 85 0 0 1 625 480 V660 Z" fill="none" stroke={C.gold} strokeWidth={2} transform="translate(0,0) scale(1)" opacity={0.0} />
      <circle cx={540} cy={300} r={14 + Math.sin(t * 2)} fill={C.gold} opacity={0} />
    </svg>
  );
};
export const Key: React.FC<{x: number; y: number}> = ({x, y}) => {
  const {t} = useT();
  const bob = Math.sin(t * 1.8) * 12;
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      <circle cx={x} cy={y + bob} r={90 + 8 * Math.sin(t * 2)} fill="#FFE9A0" opacity={0.35} />
      <g transform={`translate(${x},${y + bob}) rotate(-28)`} stroke="#C59B27" strokeWidth={9} strokeLinecap="round" fill="none">
        <circle cx={-52} cy={0} r={20} />
        <line x1={-32} y1={0} x2={56} y2={0} />
        <line x1={34} y1={0} x2={34} y2={22} />
        <line x1={56} y1={0} x2={56} y2={28} />
      </g>
    </svg>
  );
};
export const Pillar: React.FC<{x: number}> = ({x}) => (
  <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
    <rect x={x - 64} y={610} width={128} height={34} fill="#D9C193" stroke="#B89B5E" strokeWidth={3} />
    <rect x={x - 42} y={330} width={84} height={282} fill="#EFE2C6" stroke="#B89B5E" strokeWidth={3} />
    {[-20, 0, 20].map((o) => <line key={o} x1={x + o} y1={350} x2={x + o} y2={600} stroke="#D9C193" strokeWidth={4} />)}
    <rect x={x - 62} y={296} width={124} height={36} fill="#D9C193" stroke="#B89B5E" strokeWidth={3} />
    <path d={`M${x - 74} 296 h148 l-12 -24 h-124 z`} fill="#EFE2C6" stroke={C.gold} strokeWidth={3} />
  </svg>
);
export const Figure: React.FC<{x: number}> = ({x}) => {
  const {t} = useT();
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      <defs>
        <linearGradient id="ray" gradientUnits="userSpaceOnUse" x1="0" y1="380" x2="0" y2="-260"><stop offset="0" stopColor="#F2C94C" stopOpacity="0.55" /><stop offset="1" stopColor="#F2C94C" stopOpacity="0" /></linearGradient>
      </defs>
      {Array.from({length: 11}).map((_, i) => (
        <polygon key={i} points={`${x - 16},380 ${x + 16},380 ${x},-260`} fill="url(#ray)" transform={`rotate(${(i - 5) * 11} ${x} 380)`} opacity={0.35 + 0.3 * Math.sin(t * 1.5 + i * 0.8)} />
      ))}
      {/* faceless geometric silhouette in a robe */}
      <path d={`M${x - 70} 660 L${x - 34} 430 Q${x} 408 ${x + 34} 430 L${x + 70} 660 Z`} fill="#4A3A28" />
      <path d={`M${x - 34} 436 L${x - 62} 560 L${x - 42} 566 L${x - 22} 470 Z`} fill="#5A4630" />
      <path d={`M${x + 34} 436 L${x + 62} 560 L${x + 42} 566 L${x + 22} 470 Z`} fill="#5A4630" />
      <circle cx={x} cy={392} r={30} fill="#4A3A28" />
      <path d={`M${x - 36} 392 Q${x - 36} 352 ${x} 352 Q${x + 36} 352 ${x + 36} 392 L${x + 44} 440 L${x - 44} 440 Z`} fill="#3B2A1A" opacity={0.0} />
      <path d={`M${x - 34} 388 Q${x - 34} 354 ${x} 354 Q${x + 34} 354 ${x + 34} 388 Q${x} 376 ${x - 34} 388 Z`} fill="#F8F1E2" />
    </svg>
  );
};
export const Town: React.FC = () => {
  const blocks: [number, number, number][] = [[40, 120, 120], [170, 90, 170], [270, 130, 100], [410, 100, 150], [620, 110, 160], [740, 130, 110], [880, 100, 140], [990, 90, 100]];
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      <path d="M840 480 A80 80 0 0 1 1000 480 Z" fill="#B79A68" opacity={0.75} transform="translate(0,-40)" />
      <rect x={846} y={440} width={148} height={190} fill="#B79A68" opacity={0.75} />
      <rect x={1004} y={330} width={20} height={310} fill="#B79A68" opacity={0.75} />
      {blocks.map(([x, w, h], i) => (
        <g key={i}>
          <rect x={x} y={655 - h} width={w} height={h} fill="#CDAE7E" stroke="#A98A57" strokeWidth={3} />
          <rect x={x - 4} y={650 - h} width={w + 8} height={10} fill="#BF9F6E" stroke="#A98A57" strokeWidth={2} />
          <rect x={x + w * 0.3} y={655 - h * 0.62} width={w * 0.18} height={h * 0.22} fill="#6F5636" />
          <rect x={x + w * 0.62} y={655 - h * 0.35} width={w * 0.2} height={h * 0.35} fill="#6F5636" opacity={0.85} />
        </g>
      ))}
    </svg>
  );
};
export const Mosque: React.FC<{x: number; scale?: number; color?: string}> = ({x, scale = 1, color = '#9C7F52'}) => (
  <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
    <g transform={`translate(${x},650) scale(${scale}) translate(${-x},-650)`} fill={color}>
      <rect x={x - 150} y={560} width={300} height={95} />
      <path d={`M${x - 90} 560 A90 90 0 0 1 ${x + 90} 560 Z`} transform="translate(0,-4)" />
      <rect x={x - 3} y={440} width={6} height={30} />
      <circle cx={x} cy={436} r={9} />
      {[-190, 190].map((o) => (
        <g key={o}>
          <rect x={x + o - 13} y={420} width={26} height={235} />
          <path d={`M${x + o - 19} 420 L${x + o} 380 L${x + o + 19} 420 Z`} />
        </g>
      ))}
      {[-60, 0, 60].map((o) => <path key={o} d={`M${x + o - 14} 655 V610 A14 14 0 0 1 ${x + o + 14} 610 V655 Z`} fill="#F2D88A" opacity={0.85} />)}
    </g>
  </svg>
);
export const Rings: React.FC<{t0: number; t1: number}> = ({t0, t1}) => {
  const {t} = useT();
  const p = interpolate(t, [t0, t1], [0, 1], clamp);
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      {[250, 830].map((x) => (
        <g key={x}>
          <rect x={x - 28} y={470} width={56} height={185} fill="#EFE2C6" stroke="#B89B5E" strokeWidth={3} />
          <circle cx={x} cy={370} r={106} fill={C.parch} stroke={C.gold} strokeWidth={10} />
          <circle cx={x} cy={370} r={84} fill="none" stroke={C.gold} strokeWidth={2} strokeDasharray="4 9" transform={`rotate(${t * 12} ${x} 370)`} />
        </g>
      ))}
      <path d="M356 368 Q540 250 724 368" fill="none" stroke={C.gold} strokeWidth={20} strokeLinecap="round" pathLength={1} strokeDasharray={1} strokeDashoffset={1 - p} />
    </svg>
  );
};
export const Arches: React.FC = () => {
  const {t} = useT();
  return (
    <svg width={1080} height={700} style={{position: 'absolute', inset: 0}}>
      <defs>
        <linearGradient id="beam" gradientUnits="userSpaceOnUse" x1="0" y1="260" x2="0" y2="660"><stop offset="0" stopColor="#FFE9A8" stopOpacity="0.6" /><stop offset="1" stopColor="#FFE9A8" stopOpacity="0" /></linearGradient>
      </defs>
      {[260, 540, 820].map((x, i) => (
        <g key={x}>
          <path d={`M${x - 120} 660 V440 A120 120 0 0 1 ${x + 120} 440 V660 Z`} fill="#F3E7D2" stroke={C.gold} strokeWidth={4} />
          <path d={`M${x - 84} 660 V450 A84 84 0 0 1 ${x + 84} 450 V660 Z`} fill="#FFF4D2" opacity={0.9} />
          <polygon points={`${x - 30},300 ${x + 30},300 ${x + 110 + Math.sin(t + i) * 12},660 ${x - 110 + Math.sin(t + i) * 12},660`} fill="url(#beam)" opacity={0.7} />
        </g>
      ))}
      {/* garden silhouettes */}
      {[40, 150, 330, 470, 610, 760, 900, 1020].map((x, i) => (
        <g key={x}>
          <ellipse cx={x} cy={640} rx={64} ry={34 + (i % 3) * 8} fill={i % 2 ? C.teal : C.olive} opacity={0.92} />
          <ellipse cx={x + 40} cy={612} rx={20} ry={58} fill={i % 2 ? C.olive : C.teal} opacity={0.92} />
        </g>
      ))}
    </svg>
  );
};
