import React from 'react';
import {AbsoluteFill, Audio, staticFile} from 'remotion';
import {Footer, Frame} from './Frame';
import {Karaoke} from './Karaoke';
import {Stage} from './Stage';
import {EPISODE_TITLE} from './Root';

export const Athar: React.FC = () => (
  <AbsoluteFill>
    <Frame title={EPISODE_TITLE} />
    <Karaoke />
    <Stage />
    <Footer />
    <Audio src={staticFile('athar.mp3')} />
  </AbsoluteFill>
);
