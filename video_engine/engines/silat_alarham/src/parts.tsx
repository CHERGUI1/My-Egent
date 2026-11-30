import React from 'react';
import { useCurrentFrame, useVideoConfig, interpolate, Easing } from 'remotion';
import { T, F } from './theme';

// ─── Utility ────────────────────────────────────────────────────────────────
export function ease(frame: number, from: number, to: number, startF: number, endF: number, easing = Easing.out(Easing.cubic)) {
  return interpolate(frame, [startF, endF], [from, to], { extrapolateLeft: 'clamp', extrapolateRight: 'clamp', easing });
}

// ─── Mihrab Arch Border (full-frame pointed Islamic arch) ───────────────────
export function MihrabBorder() {
  const W = 1080, H = 1920;
  const pad = 36;
  const archW = W - pad * 2;
  const archH = H - pad * 2;
  const r = archW / 2;
  // Pointed arch: two arcs meeting at a point at the top center
  const cx1 = pad + r * 0.5, cx2 = pad + r * 1.5;
  const cy = pad + r;
  return (
    <svg style={{ position: 'absolute', inset: 0, pointerEvents: 'none', zIndex: 100 }}
      width={W} height={H} viewBox={`0 0 ${W} ${H}`}>
      <defs>
        <filter id="goldGlow">
          <feDropShadow dx="0" dy="0" stdDeviation="4" floodColor={T.gold} floodOpacity="0.5" />
        </filter>
      </defs>
      {/* Rectangular rounded base */}
      <rect x={pad} y={pad} width={archW} height={archH} rx="24" ry="24"
        fill="none" stroke={T.gold} strokeWidth="2" filter="url(#goldGlow)" />
      {/* Corner ornaments — 8-pointed stars */}
      {[[pad+18, pad+18],[W-pad-18, pad+18],[pad+18, H-pad-18],[W-pad-18, H-pad-18]].map(([cx,cy],i) => (
        <text key={i} x={cx} y={cy+6} textAnchor="middle" fontSize="20"
          fill={T.gold} fontFamily="serif" opacity="0.85">۞</text>
      ))}
      {/* Top pointed arch detail */}
      <path d={`M ${pad+60},${pad+120} Q ${W/2},${pad-20} ${W-pad-60},${pad+120}`}
        fill="none" stroke={T.gold} strokeWidth="1.5" opacity="0.6" />
      {/* Inner thin line */}
      <rect x={pad+10} y={pad+10} width={archW-20} height={archH-20} rx="18" ry="18"
        fill="none" stroke={T.gold} strokeWidth="0.8" opacity="0.35" />
    </svg>
  );
}

// ─── Parchment Gradient Mask (top 38%) ──────────────────────────────────────
export function ParchmentMask() {
  return (
    <div style={{
      position: 'absolute', top: 0, left: 0, right: 0, height: '42%',
      background: `linear-gradient(to bottom, ${T.canvas} 55%, transparent 100%)`,
      zIndex: 10, pointerEvents: 'none',
    }} />
  );
}

// ─── Header ─────────────────────────────────────────────────────────────────
export function Header({ title }: { title: string }) {
  const frame = useCurrentFrame();
  const op = ease(frame, 0, 1, 0, 20);
  return (
    <div style={{
      position: 'absolute', top: 68, left: 0, right: 0, zIndex: 20,
      display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 14,
      opacity: op, direction: 'rtl',
    }}>
      <span style={{ color: T.gold, fontSize: 28, lineHeight: 1 }}>۞</span>
      <span style={{ fontFamily: F.title, fontWeight: 700, fontSize: 42, color: T.emerald,
        textAlign: 'center', lineHeight: 1.2 }}>{title}</span>
      <span style={{ color: T.gold, fontSize: 28, lineHeight: 1 }}>۞</span>
    </div>
  );
}

// ─── Footer Progress Bar ─────────────────────────────────────────────────────
export function Footer({ progress }: { progress: number }) {
  return (
    <div style={{ position: 'absolute', bottom: 54, left: 54, right: 54, zIndex: 20 }}>
      <div style={{ background: `${T.gold}44`, borderRadius: 4, height: 4, overflow: 'hidden' }}>
        <div style={{ background: T.gold, width: `${progress * 100}%`, height: '100%',
          borderRadius: 4, transition: 'width 0.1s linear' }} />
      </div>
      <div style={{ textAlign: 'center', marginTop: 10, fontFamily: F.ui, fontSize: 24,
        color: T.gold, letterSpacing: 3 }}>ATHAR ۞ أثر</div>
    </div>
  );
}

// ─── Karaoke Word Sync ───────────────────────────────────────────────────────
export function Karaoke({ words, currentTime }: {
  words: { word: string; start: number; end: number }[];
  currentTime: number;
}) {
  const activeIdx = words.findIndex(w => currentTime >= w.start && currentTime < w.end);
  // Show a window of words around the active word
  const windowStart = Math.max(0, activeIdx - 4);
  const windowEnd = Math.min(words.length, activeIdx + 8);
  const visible = words.slice(windowStart, windowEnd);

  return (
    <div style={{
      position: 'absolute', top: 155, left: 60, right: 60, zIndex: 15,
      direction: 'rtl', display: 'flex', flexWrap: 'wrap', gap: '6px 10px',
      justifyContent: 'center', alignItems: 'center',
    }}>
      {visible.map((w, i) => {
        const realIdx = windowStart + i;
        const isActive = realIdx === activeIdx;
        return (
          <span key={realIdx} style={{
            fontFamily: F.title, fontSize: isActive ? 42 : 38,
            color: isActive ? T.emerald : T.ink,
            background: isActive ? T.goldLight : 'transparent',
            borderRadius: isActive ? 12 : 0,
            padding: isActive ? '2px 10px' : '2px 4px',
            transform: isActive ? 'scale(1.05)' : 'scale(1)',
            transition: 'all 0.2s ease',
            display: 'inline-block',
            lineHeight: 1.5,
          }}>{w.word}</span>
        );
      })}
    </div>
  );
}

// ─── Chamfered Octagonal Badge ───────────────────────────────────────────────
export function Badge({
  text, x, y, width = 300, height = 90, variant = 'cream', delay = 0
}: {
  text: string; x: number; y: number;
  width?: number; height?: number;
  variant?: 'cream' | 'emerald' | 'terra';
  delay?: number;
}) {
  const frame = useCurrentFrame();
  const clip = 20;
  const bg = variant === 'emerald' ? T.emerald : variant === 'terra' ? T.terra : T.parchment;
  const textColor = variant === 'cream' ? T.ink : T.parchment;
  const borderColor = variant === 'terra' ? T.parchment : T.gold;
  const op = ease(frame, 0, 1, delay, delay + 18);
  const translateY = ease(frame, 20, 0, delay, delay + 18);
  return (
    <div style={{
      position: 'absolute', left: x - width / 2, top: y - height / 2,
      width, height, opacity: op, transform: `translateY(${translateY}px)`,
      clipPath: `polygon(${clip}px 0%, calc(100% - ${clip}px) 0%, 100% ${clip}px, 100% calc(100% - ${clip}px), calc(100% - ${clip}px) 100%, ${clip}px 100%, 0% calc(100% - ${clip}px), 0% ${clip}px)`,
      background: bg, border: `1.5px solid ${borderColor}`,
      display: 'flex', alignItems: 'center', justifyContent: 'center',
      zIndex: 30,
    }}>
      <span style={{ fontFamily: F.ui, fontWeight: 700, fontSize: 28,
        color: textColor, textAlign: 'center', direction: 'rtl', padding: '0 16px',
        lineHeight: 1.3 }}>{text}</span>
    </div>
  );
}

// ─── Verse / Hadith Card ─────────────────────────────────────────────────────
export function VerseCard({ verse, source, delay = 0 }: {
  verse: string; source: string; delay?: number;
}) {
  const frame = useCurrentFrame();
  const op = ease(frame, 0, 1, delay, delay + 25);
  const scale = ease(frame, 0.9, 1, delay, delay + 25, Easing.out(Easing.back(1.2)));
  return (
    <div style={{
      position: 'absolute', left: 80, right: 80, top: '50%',
      transform: `translateY(-50%) scale(${scale})`,
      opacity: op, zIndex: 25,
      background: T.parchment, padding: '40px 48px', borderRadius: 8,
      border: `2px solid ${T.gold}`,
      outline: `6px solid ${T.gold}44`,
      outlineOffset: 4,
      boxShadow: `0 20px 60px ${T.emerald}33`,
    }}>
      <p style={{ fontFamily: F.title, fontSize: 38, fontWeight: 700,
        color: T.ink, direction: 'rtl', textAlign: 'center',
        lineHeight: 1.9, marginBottom: 20 }}>{verse}</p>
      <p style={{ fontFamily: F.ui, fontSize: 26, color: T.gold,
        textAlign: 'center', letterSpacing: 2 }}>{source}</p>
    </div>
  );
}

// ─── Faceless Silhouette ─────────────────────────────────────────────────────
export function Silhouette({ x, y, scale = 1, color = T.emerald, rimLight = true }: {
  x: number; y: number; scale?: number; color?: string; rimLight?: boolean;
}) {
  const h = 220 * scale, w = 100 * scale;
  return (
    <svg style={{ position: 'absolute', left: x - w/2, top: y - h, pointerEvents: 'none' }}
      width={w} height={h} viewBox="0 0 100 220">
      <defs>
        <radialGradient id={`sil-${x}`} cx="30%" cy="20%" r="70%">
          <stop offset="0%" stopColor={T.sage} />
          <stop offset="100%" stopColor={color} />
        </radialGradient>
      </defs>
      {/* Head — simple circle, NO facial features */}
      <circle cx="50" cy="30" r="22" fill={`url(#sil-${x})`} />
      {/* Neck */}
      <rect x="43" y="50" width="14" height="12" fill={color} />
      {/* Body — draped robe shape */}
      <path d="M 20 62 Q 10 120 8 180 Q 50 195 92 180 Q 90 120 80 62 Q 65 55 50 55 Q 35 55 20 62 Z"
        fill={`url(#sil-${x})`} />
      {/* Shoulder drape overlay */}
      <path d="M 15 70 Q 50 110 85 70 Q 70 60 50 58 Q 30 60 15 70 Z"
        fill={T.sage} opacity="0.5" />
      {rimLight && (
        <path d="M 25 65 Q 15 115 13 175 L 10 180 Q 8 130 10 68 Z"
          fill={T.gold} opacity="0.25" />
      )}
    </svg>
  );
}

// ─── Dust Motes / Particles ──────────────────────────────────────────────────
export function DustMotes({ count = 18, opacity = 0.5 }: { count?: number; opacity?: number }) {
  const frame = useCurrentFrame();
  const particles = React.useMemo(() => Array.from({ length: count }, (_, i) => ({
    x: (i * 137.508) % 1080,
    y: (i * 97.3) % 1920,
    r: 2 + (i % 4),
    speed: 0.2 + (i % 5) * 0.08,
    phase: i * 0.7,
  })), [count]);
  return (
    <svg style={{ position: 'absolute', inset: 0, pointerEvents: 'none', zIndex: 5 }}
      width={1080} height={1920}>
      {particles.map((p, i) => {
        const y = (p.y - frame * p.speed * 30) % 1920;
        const drift = Math.sin(frame * 0.02 + p.phase) * 20;
        return (
          <circle key={i} cx={p.x + drift} cy={y < 0 ? y + 1920 : y}
            r={p.r} fill={T.gold} opacity={opacity * (0.3 + 0.4 * Math.sin(frame * 0.03 + p.phase))} />
        );
      })}
    </svg>
  );
}

// ─── SCENE 1: Desert Oasis with Light Path ───────────────────────────────────
export function OasisScene() {
  const frame = useCurrentFrame();
  const parallax = frame * 0.08;
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920} viewBox="0 0 1080 1920">
      <defs>
        <linearGradient id="sky1" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#E8DEC8" />
          <stop offset="60%" stopColor="#D5C3A1" />
          <stop offset="100%" stopColor="#C4A882" />
        </linearGradient>
        <linearGradient id="ground1" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#C4A882" />
          <stop offset="100%" stopColor="#A88A65" />
        </linearGradient>
        <radialGradient id="glow1" cx="50%" cy="60%" r="40%">
          <stop offset="0%" stopColor={T.gold} stopOpacity="0.3" />
          <stop offset="100%" stopColor={T.gold} stopOpacity="0" />
        </radialGradient>
        <filter id="blur1"><feGaussianBlur stdDeviation="8" /></filter>
      </defs>
      {/* Sky */}
      <rect width="1080" height="1920" fill="url(#sky1)" />
      {/* Ground */}
      <ellipse cx="540" cy="1400" rx="800" ry="300" fill="url(#ground1)" />
      {/* Far palm layer */}
      {[200, 350, 500, 700, 850, 950].map((px, i) => (
        <PalmTree key={i} x={px + parallax * 0.3} y={1200} scale={0.6 + (i % 3) * 0.1}
          color={T.emerald} opacity={0.4 + (i % 2) * 0.2} />
      ))}
      {/* Near palm layer */}
      {[80, 280, 820, 1000].map((px, i) => (
        <PalmTree key={i} x={px + parallax * 0.6} y={1350} scale={0.9 + (i % 2) * 0.15}
          color={T.emerald} opacity={0.9} />
      ))}
      {/* Houses */}
      <TraditionalHouse x={300} y={1180} scale={0.8} />
      <TraditionalHouse x={780} y={1200} scale={0.75} />
      {/* Golden light path between houses */}
      <ellipse cx="540" cy="1340" rx="200" ry="30" fill="url(#glow1)" />
      <path d={`M 300 1180 Q 540 1100 780 1200`} fill="none"
        stroke={T.gold} strokeWidth="4" opacity="0.7"
        strokeDasharray="20 12" strokeDashoffset={-frame * 2} />
      {/* Ambient glow */}
      <circle cx="540" cy="1250" r="180" fill="url(#glow1)" />
    </svg>
  );
}

function PalmTree({ x, y, scale = 1, color = T.emerald, opacity = 1 }: {
  x: number; y: number; scale?: number; color?: string; opacity?: number;
}) {
  const h = 160 * scale;
  return (
    <g transform={`translate(${x},${y})`} opacity={opacity}>
      {/* trunk */}
      <path d={`M -6 0 Q -3 ${-h*0.5} 0 ${-h}`} stroke={T.terra} strokeWidth={8*scale}
        fill="none" strokeLinecap="round" />
      {/* fronds */}
      {[-70,-45,-20,5,25,50,75].map((angle, i) => (
        <path key={i}
          d={`M 0 ${-h} Q ${Math.cos((angle)*Math.PI/180)*60*scale} ${Math.sin((angle-90)*Math.PI/180)*40*scale} ${Math.cos((angle)*Math.PI/180)*90*scale} ${Math.sin((angle-90)*Math.PI/180)*65*scale}`}
          stroke={color} strokeWidth={4*scale} fill="none" strokeLinecap="round" opacity={0.8} />
      ))}
    </g>
  );
}

function TraditionalHouse({ x, y, scale = 1 }: { x: number; y: number; scale?: number }) {
  const w = 120 * scale, h = 100 * scale;
  return (
    <g transform={`translate(${x - w/2},${y - h})`}>
      <rect width={w} height={h} fill="#C4A882" stroke="#A08060" strokeWidth={2*scale} />
      <polygon points={`0,0 ${w/2},-${h*0.4} ${w},0`} fill="#B09070" />
      <rect x={w*0.4} y={h*0.5} width={w*0.2} height={h*0.5} fill={T.emerald} rx={2} />
      {/* Window */}
      {[0.15, 0.65].map((wx, i) => (
        <rect key={i} x={w*wx} y={h*0.2} width={w*0.18} height={h*0.25}
          fill="#D4B896" stroke="#A08060" strokeWidth={1} rx={2} />
      ))}
    </g>
  );
}

// ─── SCENE 2: Kinship Rings (top-down concentric courtyard) ──────────────────
export function KinshipRings() {
  const frame = useCurrentFrame();
  const rot = frame * 0.1;
  const rings = [
    { r: 100, label: 'الوالدان والأجداد', count: 2, color: T.gold },
    { r: 220, label: 'الإخوة والأخوات', count: 4, color: T.sage },
    { r: 340, label: 'الأعمام والأخوال', count: 6, color: T.emerald },
    { r: 460, label: 'سائر ذوي النَّسَب', count: 8, color: `${T.emerald}88` },
  ];
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <radialGradient id="courtyard-bg" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor="#EDE4D4" />
          <stop offset="100%" stopColor="#D5C9B4" />
        </radialGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#courtyard-bg)" />
      {/* Geometric tile pattern */}
      {Array.from({ length: 12 }, (_, i) =>
        Array.from({ length: 20 }, (_, j) => (
          <rect key={`${i}-${j}`} x={i*90-10} y={j*100-10} width={88} height={98}
            fill="none" stroke={T.gold} strokeWidth="0.5" opacity="0.2" rx="2" />
        ))
      )}
      <g transform="translate(540 1050)">
        {rings.map((ring, ri) => {
          const op = ease(frame, 0, 1, ri * 15, ri * 15 + 25);
          return (
            <g key={ri} opacity={op}>
              {/* Ring */}
              <circle r={ring.r} fill="none" stroke={ring.color} strokeWidth="2.5"
                strokeDasharray="12 8" transform={`rotate(${rot * (ri % 2 === 0 ? 1 : -1)})`} />
              {/* Dots at ring */}
              {Array.from({ length: ring.count }, (_, si) => {
                const angle = (si / ring.count) * Math.PI * 2 + rot * 0.015;
                const sx = Math.cos(angle) * ring.r;
                const sy = Math.sin(angle) * ring.r;
                return (
                  <g key={si} transform={`translate(${sx},${sy})`}>
                    <TopViewSilhouette scale={0.5} color={ring.color} />
                  </g>
                );
              })}
            </g>
          );
        })}
        {/* Center figure */}
        <TopViewSilhouette scale={0.9} color={T.emerald} />
        {/* Center glow */}
        <circle r="30" fill={T.gold} opacity="0.2" />
        <circle r="12" fill={T.gold} opacity="0.6" />
      </g>
    </svg>
  );
}

function TopViewSilhouette({ scale = 1, color = T.emerald }: {
  scale?: number; color?: string;
}) {
  const s = scale;
  return (
    <g>
      <circle r={18*s} fill={color} opacity="0.9" />
      <ellipse rx={28*s} ry={20*s} cy={30*s} fill={color} opacity="0.7" />
    </g>
  );
}

// ─── SCENE 3: Islamic Sanctuary / Deep Emerald Arches ───────────────────────
export function IslamicSanctuary() {
  const frame = useCurrentFrame();
  const beamOp = 0.15 + 0.08 * Math.sin(frame * 0.04);
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <linearGradient id="sanctuary-bg" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#16332C" />
          <stop offset="60%" stopColor="#1E433A" />
          <stop offset="100%" stopColor="#122B24" />
        </linearGradient>
        <linearGradient id="beam" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={T.gold} stopOpacity="0.6" />
          <stop offset="100%" stopColor={T.gold} stopOpacity="0" />
        </linearGradient>
        <radialGradient id="floor-glow" cx="50%" cy="100%" r="60%">
          <stop offset="0%" stopColor={T.gold} stopOpacity="0.15" />
          <stop offset="100%" stopColor="transparent" />
        </radialGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#sanctuary-bg)" />
      <rect width="1080" height="1920" fill="url(#floor-glow)" />
      {/* Islamic arches — pointed horseshoe style */}
      {[0, 270, 540, 810, 1080].map((ax, i) => (
        <PointedArch key={i} cx={ax} baseY={1920} height={1600} width={260} />
      ))}
      {/* Light beams from above */}
      {[200, 540, 880].map((bx, i) => (
        <polygon key={i}
          points={`${bx-50},0 ${bx+50},0 ${bx+120},1920 ${bx-120},1920`}
          fill="url(#beam)" opacity={beamOp * (0.7 + 0.3 * Math.sin(frame * 0.03 + i))} />
      ))}
      {/* Floor pattern */}
      {Array.from({ length: 8 }, (_, i) => (
        <line key={i} x1={i*140} y1={1920} x2={540} y2={1200}
          stroke={T.gold} strokeWidth="1" opacity="0.1" />
      ))}
      {/* Stars in upper arch area */}
      {[[150,200],[400,120],[700,180],[950,240],[270,320],[820,290]].map(([sx,sy],i) => (
        <text key={i} x={sx} y={sy} textAnchor="middle"
          fill={T.gold} fontSize="24" opacity={0.3 + 0.3 * Math.sin(frame * 0.05 + i)}>✦</text>
      ))}
    </svg>
  );
}

function PointedArch({ cx, baseY, height, width }: {
  cx: number; baseY: number; height: number; width: number;
}) {
  const hw = width / 2;
  const archH = height * 0.7;
  const tipY = baseY - height;
  const shoulderY = baseY - archH;
  return (
    <path
      d={`M ${cx-hw} ${baseY} L ${cx-hw} ${shoulderY} Q ${cx-hw} ${tipY+40} ${cx} ${tipY} Q ${cx+hw} ${tipY+40} ${cx+hw} ${shoulderY} L ${cx+hw} ${baseY}`}
      fill="none" stroke={T.gold} strokeWidth="2" opacity="0.3"
    />
  );
}

// ─── SCENE 4: Courtyard Vignettes ───────────────────────────────────────────
export function CourtyardVignettes() {
  const frame = useCurrentFrame();
  const vignettes = [
    { icon: '🚶', label: 'الزيارة', desc: 'زيارة القريب' },
    { icon: '📞', label: 'الاتصال', desc: 'الهاتف والسؤال' },
    { icon: '💰', label: 'المساعدة', desc: 'العطاء بالمال' },
    { icon: '🤝', label: 'الكلمة الطيبة', desc: 'الود والتواصل' },
  ];
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <linearGradient id="courtyard-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#EAE0CE" />
          <stop offset="100%" stopColor="#D4C5A9" />
        </linearGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#courtyard-grad)" />
      {/* Colonnade arches across top */}
      {[0, 216, 432, 648, 864, 1080].map((ax, i) => (
        <ColonnadeArch key={i} x={ax} />
      ))}
      {/* Geometric floor tiles */}
      {Array.from({ length: 15 }, (_, i) =>
        Array.from({ length: 20 }, (_, j) => (
          <rect key={`${i}-${j}`} x={i*72} y={1400+j*30} width={70} height={28}
            fill={i%2===j%2 ? '#D4C5A9' : '#C4B599'}
            stroke="#B8A88A" strokeWidth="0.5" />
        ))
      )}
    </svg>
  );
}

function ColonnadeArch({ x }: { x: number }) {
  return (
    <g>
      <line x1={x} y1={600} x2={x} y2={1400} stroke={T.emerald} strokeWidth="22" opacity="0.5" />
      <path d={`M ${x-108} 600 Q ${x} 500 ${x+108} 600`}
        fill="none" stroke={T.emerald} strokeWidth="22" opacity="0.5" />
    </g>
  );
}

// ─── SCENE 5: Bridge of Reconciliation ──────────────────────────────────────
export function BridgeScene() {
  const frame = useCurrentFrame();
  const bridgeProgress = ease(frame, 0, 1, 15, 60);
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <linearGradient id="canyon-sky" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#2B1810" />
          <stop offset="40%" stopColor="#8B3A1A" />
          <stop offset="70%" stopColor="#C57A3A" />
          <stop offset="100%" stopColor="#D4A060" />
        </linearGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#canyon-sky)" />
      {/* Canyon walls */}
      <path d="M 0 0 L 350 0 L 350 1100 Q 300 1200 0 1300 Z" fill={T.terra} opacity="0.8" />
      <path d="M 1080 0 L 730 0 L 730 1100 Q 780 1200 1080 1300 Z" fill={T.terra} opacity="0.8" />
      {/* Stars */}
      {[[100,100],[200,250],[900,150],[800,300],[500,80]].map(([sx,sy],i) => (
        <circle key={i} cx={sx} cy={sy} r={3+i%3}
          fill="white" opacity={0.4 + 0.3 * Math.sin(frame * 0.04 + i)} />
      ))}
      {/* Bridge arc — growing */}
      <path
        d={`M 350 1100 Q 540 ${1100 - bridgeProgress * 300} 730 1100`}
        fill="none" stroke={T.gold} strokeWidth="8"
        strokeDasharray={`${bridgeProgress * 1000} 1000`} />
      {/* Silhouettes on each side */}
      <Silhouette x={270} y={1100} scale={1.1} />
      <Silhouette x={810} y={1120} scale={1.0} />
      {/* Light glow at center of bridge */}
      {bridgeProgress > 0.7 && (
        <circle cx="540" cy="880" r={30 * bridgeProgress}
          fill={T.gold} opacity={0.5 * bridgeProgress} />
      )}
    </svg>
  );
}

// ─── SCENE 6: Night Terrace with Crescent & Lantern ─────────────────────────
export function NightTerrace() {
  const frame = useCurrentFrame();
  const lanternSwing = Math.sin(frame * 0.05) * 8;
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <radialGradient id="night-sky" cx="40%" cy="30%" r="70%">
          <stop offset="0%" stopColor="#1A2B4A" />
          <stop offset="60%" stopColor="#0D1A2E" />
          <stop offset="100%" stopColor="#060E1A" />
        </radialGradient>
        <radialGradient id="lantern-glow" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stopColor={T.gold} stopOpacity="0.6" />
          <stop offset="100%" stopColor={T.gold} stopOpacity="0" />
        </radialGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#night-sky)" />
      {/* Stars */}
      {Array.from({ length: 50 }, (_, i) => (
        <circle key={i} cx={(i * 211) % 1080} cy={(i * 157) % 900 + 50}
          r={1 + (i % 3)} fill="white"
          opacity={0.3 + 0.5 * Math.sin(frame * 0.03 + i * 0.7)} />
      ))}
      {/* Crescent moon */}
      <circle cx="750" cy="250" r="80" fill="#F0D890" opacity="0.9" />
      <circle cx="800" cy="220" r="70" fill="url(#night-sky)" />
      {/* Terrace floor */}
      <rect x="0" y="1500" width="1080" height="420" fill={T.emerald} />
      <rect x="0" y="1480" width="1080" height="30" fill={T.sage} />
      {/* Terrace railing */}
      {Array.from({ length: 11 }, (_, i) => (
        <rect key={i} x={i*108} y={1360} width="12" height="130" fill={T.parchment} rx="4" />
      ))}
      <rect x="0" y="1350" width="1080" height="20" fill={T.parchment} rx="4" />
      {/* Hanging lantern */}
      <g transform={`translate(540 300) rotate(${lanternSwing})`}>
        <line x1="0" y1="0" x2="0" y2="80" stroke={T.gold} strokeWidth="2" />
        <Lantern />
        <ellipse cx="0" cy="300" rx="120" ry="40" fill="url(#lantern-glow)" />
      </g>
      {/* Silhouette on terrace */}
      <Silhouette x={540} y={1480} scale={1.2} />
    </svg>
  );
}

function Lantern() {
  return (
    <g transform="translate(-20 80)">
      <rect x="0" y="0" width="40" height="60" rx="4"
        fill={T.gold} opacity="0.9" />
      <rect x="4" y="8" width="32" height="44" rx="2"
        fill="#FFE070" opacity="0.5" />
      <rect x="10" y="0" width="20" height="10" fill={T.gold} />
    </g>
  );
}

// ─── SCENE 7: Call to Action — Garden Arches ────────────────────────────────
export function GardenArches() {
  const frame = useCurrentFrame();
  const bloom = ease(frame, 0, 1, 0, 40, Easing.out(Easing.cubic));
  return (
    <svg style={{ position: 'absolute', inset: 0 }} width={1080} height={1920}
      viewBox="0 0 1080 1920">
      <defs>
        <linearGradient id="garden-sky" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#B4E0C8" />
          <stop offset="50%" stopColor={T.sage} />
          <stop offset="100%" stopColor={T.emerald} />
        </linearGradient>
        <radialGradient id="sunrise" cx="50%" cy="80%" r="60%">
          <stop offset="0%" stopColor={T.gold} stopOpacity="0.5" />
          <stop offset="100%" stopColor="transparent" />
        </radialGradient>
      </defs>
      <rect width="1080" height="1920" fill="url(#garden-sky)" />
      <rect width="1080" height="1920" fill="url(#sunrise)" />
      {/* Garden arches */}
      {[150, 400, 650, 900].map((ax, i) => (
        <GardenArch key={i} x={ax} progress={bloom} delay={i * 0.1} />
      ))}
      {/* Flower garden bed */}
      <ellipse cx="540" cy="1750" rx="500" ry="120" fill={`${T.sage}88`} />
      {Array.from({ length: 20 }, (_, i) => {
        const fx = 100 + (i * 46) % 880;
        const fy = 1680 + (i % 4) * 30;
        return (
          <circle key={i} cx={fx} cy={fy} r={12 * bloom}
            fill={i % 3 === 0 ? T.gold : i % 3 === 1 ? T.parchment : T.terra}
            opacity={0.8 * bloom} />
        );
      })}
      {/* Silhouette with phone */}
      <Silhouette x={400} y={1480} scale={1.1} />
      <Silhouette x={700} y={1480} scale={1.0} color={T.sage} />
      {/* Light rays */}
      {[-3,-1,0,1,3].map((angle, i) => (
        <line key={i} x1="540" y1="1920" x2={540 + angle * 400} y2="800"
          stroke={T.gold} strokeWidth="2" opacity={0.08 * bloom} />
      ))}
    </svg>
  );
}

function GardenArch({ x, progress, delay }: { x: number; progress: number; delay: number }) {
  const p = Math.max(0, Math.min(1, (progress - delay) / 0.9));
  return (
    <g opacity={p}>
      <line x1={x-50} y1={1500} x2={x-50} y2={800} stroke={T.parchment} strokeWidth="18" />
      <line x1={x+50} y1={1500} x2={x+50} y2={800} stroke={T.parchment} strokeWidth="18" />
      <path d={`M ${x-50} 800 Q ${x} ${800 - 100*p} ${x+50} 800`}
        fill="none" stroke={T.parchment} strokeWidth="18" />
      <path d={`M ${x-50} 800 Q ${x} ${800 - 100*p} ${x+50} 800`}
        fill="none" stroke={T.gold} strokeWidth="4" />
    </g>
  );
}
