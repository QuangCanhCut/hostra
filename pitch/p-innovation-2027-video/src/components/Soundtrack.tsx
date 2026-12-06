import React from 'react';
import { Audio } from '@remotion/media';
import {
  interpolate,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import {
  AUDIO_FADE_IN_SEC,
  AUDIO_FADE_OUT_SEC,
  AUDIO_VOLUME,
} from '../config/theme';

export const Soundtrack: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  const fadeInFrames = Math.round(AUDIO_FADE_IN_SEC * fps);
  const fadeOutFrames = Math.round(AUDIO_FADE_OUT_SEC * fps);
  const fadeOutStart = Math.max(fadeInFrames + 1, durationInFrames - fadeOutFrames);

  const volume = interpolate(
    frame,
    [0, fadeInFrames, fadeOutStart, durationInFrames - 1],
    [0, AUDIO_VOLUME, AUDIO_VOLUME, 0],
    {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
    },
  );

  return <Audio src={staticFile('audio/sound.wav')} volume={volume} />;
};
