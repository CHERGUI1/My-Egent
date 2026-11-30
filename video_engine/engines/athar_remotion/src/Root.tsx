import React from 'react';
import {Composition} from 'remotion';
import {Athar} from './Athar';
import timings from './timings.json';

export const FPS = 30;
export const EPISODE_TITLE = 'أصل الإسلام: الشهادتان';

export const Root: React.FC = () => (
  <Composition id="Athar" component={Athar} width={1080} height={1920} fps={FPS} durationInFrames={Math.ceil(timings.duration * FPS)} />
);
