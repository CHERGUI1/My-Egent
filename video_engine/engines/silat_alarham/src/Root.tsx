import React from 'react';
import { Composition } from 'remotion';
import { SilatAlArhamComposition } from './Stage';
import timings from './timings.json';

const FPS = 30;

export const Root: React.FC = () => (
  <Composition
    id="SilatAlArham"
    component={SilatAlArhamComposition}
    width={1080}
    height={1920}
    fps={FPS}
    durationInFrames={Math.ceil(timings.duration * FPS)}
  />
);
