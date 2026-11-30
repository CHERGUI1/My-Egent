import React from 'react';
import {AbsoluteFill, useCurrentFrame, useVideoConfig} from 'remotion';
import {amiri, C, arabic} from './theme';

// Warm parchment page, gold inset border, fixed title + divider, footer watermark.
export const Frame: React.FC<{title: string}> = ({title}) => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const t = frame / fps;
  const glow = 0.5 + 0.12 * Math.sin(t * 0.9);
  return (
    <>
      <AbsoluteFill
        style={{
          backgroundColor: C.parch,
          backgroundImage: `radial-gradient(circle at 50% 38%, rgba(255,246,222,${glow}) 0%, rgba(243,231,210,0) 60%), radial-gradient(circle at 50% 50%, rgba(243,231,210,0) 55%, rgba(139,105,60,0.16) 100%)`,
        }}
      />
      <div style={{position: 'absolute', inset: 40, border: `1.5px solid rgba(197,155,39,${0.55 + 0.1 * Math.sin(t * 1.5)})`}} />
      <div style={{position: 'absolute', top: 90, width: '100%', ...arabic}}>
        <div style={{fontFamily: amiri, fontWeight: 700, fontSize: 68, color: C.goldDark, lineHeight: 1.25}}>{title}</div>
      </div>
      <div style={{position: 'absolute', top: 205, left: 140, right: 140, height: 20, display: 'flex', alignItems: 'center'}}>
        <div style={{flex: 1, height: 1.5, background: `linear-gradient(90deg, transparent, ${C.gold})`}} />
        <div style={{width: 16, height: 16, margin: '0 18px', background: C.gold, transform: `rotate(45deg) scale(${1 + 0.12 * Math.sin(t * 2)})`}} />
        <div style={{flex: 1, height: 1.5, background: `linear-gradient(270deg, transparent, ${C.gold})`}} />
      </div>
    </>
  );
};

// Drawn above the scenery so it stays readable on the sand.
export const Footer: React.FC = () => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  return (
    <div style={{position: 'absolute', bottom: 110, width: '100%', textAlign: 'center', fontFamily: amiri, fontWeight: 700, fontSize: 30, letterSpacing: 4, color: '#6B4E2A', opacity: 0.8 + 0.12 * Math.sin((frame / fps) * 1.3)}}>
      • ATAR | أثر •
    </div>
  );
};
