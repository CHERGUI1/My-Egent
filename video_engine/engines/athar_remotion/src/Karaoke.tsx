import React from 'react';
import {interpolate, useCurrentFrame, useVideoConfig} from 'remotion';
import {amiri, C, arabic} from './theme';
import timings from './timings.json';

type W = {text: string; start: number; end: number};

const Word: React.FC<{w: W; next?: number; t: number}> = ({w, next, t}) => {
  const end = next ?? w.end;
  const on = interpolate(t, [w.start - 0.05, w.start + 0.1], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const off = interpolate(t, [end, end + 0.25], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const opacity = 0.25 + 0.75 * on; // muted -> full
  const active = on * (1 - off);
  const color = active > 0.5 ? C.goldDark : on > 0.5 ? C.ink : C.muted;
  return (
    <span
      style={{
        ...arabic, display: 'inline-block', color, opacity: on > 0.5 ? 1 : opacity,
        transform: `scale(${1 + 0.08 * active})`,
        textShadow: active > 0.05 ? `0 0 ${24 * active}px rgba(197,155,39,${0.5 * active})` : 'none',
      }}
    >
      {w.text}
    </span>
  );
};

// One page (sentence) at a time, whole words only — never split into letters.
export const Karaoke: React.FC = () => {
  const frame = useCurrentFrame();
  const {fps} = useVideoConfig();
  const t = frame / fps;
  const page = timings.pages.find((p) => t >= p.from - 0.2 && t < p.to - 0.05);
  if (!page) return null;
  const fade =
    interpolate(t, [page.from - 0.2, page.from + 0.05], [0, 1], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'}) *
    interpolate(t, [page.to - 0.3, page.to - 0.05], [1, 0], {extrapolateLeft: 'clamp', extrapolateRight: 'clamp'});
  const rise = (1 - fade) * 14;
  return (
    <div
      style={{
        position: 'absolute', top: 240, height: 540, left: 90, right: 90,
        display: 'flex', alignItems: 'center', justifyContent: 'center',
        opacity: fade, transform: `translateY(${rise}px)`,
      }}
    >
      <div
        style={{
          ...arabic, display: 'flex', flexWrap: 'wrap', justifyContent: 'center', gap: '8px 20px',
          fontFamily: amiri, fontWeight: 700, fontSize: 48, lineHeight: 1.95,
        }}
      >
        {page.words.map((w, i) => (
          <Word key={i} w={w} t={t} next={page.words[i + 1]?.start} />
        ))}
      </div>
    </div>
  );
};
