import React from 'react';
import { useCurrentFrame, useVideoConfig, Audio, staticFile } from 'remotion';
import { globalCss } from './theme';
import {
  OasisScene, KinshipRings, IslamicSanctuary, CourtyardVignettes,
  BridgeScene, NightTerrace, GardenArches,
  MihrabBorder, ParchmentMask, Header, Footer, Karaoke, Badge, VerseCard,
  DustMotes, Silhouette, ease
} from './parts';
import { T, F } from './theme';
import timingsData from './timings.json';

const FPS = 30;
const TOTAL = Math.round(timingsData.duration * FPS); // 2327 frames

type SceneDef = { id: number; start: number; end: number };

function toFrame(t: number) { return Math.round(t * FPS); }

export function SilatAlArhamComposition() {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();
  const currentTime = frame / FPS;
  const progress = frame / durationInFrames;

  const scenes = timingsData.scenes as SceneDef[];
  const currentScene = scenes.find(s => currentTime >= s.start && currentTime < s.end) ?? scenes[scenes.length - 1];

  // Cross-fade: last 15 frames of each scene
  const sceneStart = toFrame(currentScene.start);
  const sceneEnd = toFrame(currentScene.end);
  const sceneLocal = frame - sceneStart;
  const sceneLen = sceneEnd - sceneStart;
  const fadeOut = sceneLen - 15;
  const sceneOp = sceneLocal < 15
    ? ease(frame, 0, 1, sceneStart, sceneStart + 15)
    : sceneLocal > fadeOut
    ? ease(frame, 1, 0, sceneStart + fadeOut, sceneEnd)
    : 1;

  const SceneComponents: Record<number, React.ReactNode> = {
    1: <OasisScene />,
    2: <KinshipRings />,
    3: <IslamicSanctuary />,
    4: <CourtyardVignettes />,
    5: <BridgeScene />,
    6: <NightTerrace />,
    7: <GardenArches />,
  };

  return (
    <div style={{ width: 1080, height: 1920, overflow: 'hidden', position: 'relative',
      background: T.canvas, fontFamily: F.title }}>
      <style>{globalCss}</style>

      {/* Audio */}
      <Audio src={staticFile('audio.mp3')} />

      {/* Scene background — cross-fade */}
      <div style={{ position: 'absolute', inset: 0, opacity: sceneOp }}>
        {SceneComponents[currentScene.id]}
      </div>

      {/* Dust particles — always present */}
      <DustMotes count={20} opacity={0.4} />

      {/* Parchment gradient mask (top zone for text) */}
      <ParchmentMask />

      {/* Header */}
      <Header title="صلة الأرحام: عبادة عظيمة" />

      {/* Karaoke */}
      <Karaoke words={timingsData.words} currentTime={currentTime} />

      {/* Scene-specific overlay elements */}
      <SceneOverlay scene={currentScene.id} frame={sceneLocal} />

      {/* Mihrab arch border — always on top */}
      <MihrabBorder />

      {/* Footer progress */}
      <Footer progress={progress} />
    </div>
  );
}

// ─── Per-scene overlays (badges, verse cards, etc.) ────────────────────────
function SceneOverlay({ scene, frame }: { scene: number; frame: number }) {
  switch (scene) {
    case 1:
      return (
        <>
          <Badge text="قُرِنَت بتقوى الله" x={740} y={850} variant="cream" delay={30} />
          <Badge text="من أظهر علامات الإيمان" x={340} y={950} variant="emerald" delay={50} width={340} />
        </>
      );
    case 2:
      return (
        <>
          <Badge text="الوالدان والأجداد" x={540} y={650}  variant="cream"   delay={20} />
          <Badge text="الإخوة والأخوات"  x={540} y={760}  variant="emerald" delay={35} />
          <Badge text="الأعمام والأخوال" x={540} y={870}  variant="terra"   delay={50} />
          <Badge text="سائر ذوي النَّسَب" x={540} y={980}  variant="cream"   delay={65} width={360} />
        </>
      );
    case 3:
      return (
        <VerseCard
          verse="﴿وَاتَّقُوا اللَّهَ الَّذِي تَسَاءَلُونَ بِهِ وَالْأَرْحَامَ إِنَّ اللَّهَ كَانَ عَلَيْكُمْ رَقِيبًا﴾"
          source="۞ سورة النساء – آية 1 ۞"
          delay={20}
        />
      );
    case 4:
      return (
        <>
          <VignetteSpotlight frame={frame} />
          <Badge text="الزيارة"           x={300} y={800}  variant="cream"   delay={10} />
          <Badge text="الاتصال والسؤال"   x={780} y={850}  variant="emerald" delay={30} width={280} />
          <Badge text="المساعدة بالمال"   x={300} y={1050} variant="terra"   delay={50} width={300} />
          <Badge text="الكلمة الطيبة"     x={780} y={1100} variant="cream"   delay={70} />
        </>
      );
    case 5:
      return (
        <Badge text="صِلْ مَن قطعَك" x={540} y={780} variant="emerald" delay={20} width={380} />
      );
    case 6:
      return (
        <VerseCard
          verse='مَن كان يؤمنُ باللهِ واليومِ الآخرِ فليَصِلْ رَحِمَه'
          source="۞ رواه البخاري ومسلم ۞"
          delay={20}
        />
      );
    case 7:
      return (
        <>
          <Badge text="مكالمة بسيطة… رضا الله" x={540} y={780}
            variant="cream" delay={20} width={480} height={110} />
          <Badge text="ابدأ اليوم" x={540} y={920}
            variant="emerald" delay={40} width={240} />
        </>
      );
    default:
      return null;
  }
}

function VignetteSpotlight({ frame }: { frame: number }) {
  const idx = Math.floor(frame / 90) % 4;
  const positions = [
    { x: 300, y: 900 }, { x: 780, y: 950 },
    { x: 300, y: 1150 }, { x: 780, y: 1200 },
  ];
  const pos = positions[idx];
  return (
    <div style={{
      position: 'absolute',
      left: pos.x - 90, top: pos.y - 90,
      width: 180, height: 180,
      borderRadius: '50%',
      background: `radial-gradient(circle, ${T.gold}33 0%, transparent 70%)`,
      transition: 'all 0.4s ease',
      zIndex: 12,
      pointerEvents: 'none',
    }} />
  );
}
