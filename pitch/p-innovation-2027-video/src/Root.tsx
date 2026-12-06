import React from 'react';
import { Composition } from 'remotion';
import { HostraDemo } from './HostraDemo';
import {
  FPS,
  TOTAL_DURATION_IN_FRAMES,
  VIDEO_HEIGHT,
  VIDEO_WIDTH,
} from './config/timeline';

export const RemotionRoot: React.FC = () => {
  return (
    <Composition
      id="HostraDemo"
      component={HostraDemo}
      durationInFrames={TOTAL_DURATION_IN_FRAMES}
      fps={FPS}
      width={VIDEO_WIDTH}
      height={VIDEO_HEIGHT}
    />
  );
};
