import React from 'react';
import { Audio } from '@remotion/media';
import {
  Sequence,
  interpolate,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import {
  AI_REPLY_VOLUME,
  AUDIO_FADE_IN_SEC,
  AUDIO_FADE_OUT_SEC,
  AUDIO_VOLUME,
  BGM_DUCK_VOLUME,
  BGM_IDLE_VOLUME,
  VOICEOVER_VOLUME,
} from '../config/theme';
import { VOICE_TRACKS } from '../config/voiceMeta';

const DUCK_IN_FRAMES = 10;
const DUCK_OUT_FRAMES = 14;

function computeDuckMultiplier(frame: number): number {
  let maxSpeechFactor = 0;
  for (const track of VOICE_TRACKS) {
    const start = track.fromFrame - DUCK_IN_FRAMES;
    const end = track.endFrame + DUCK_OUT_FRAMES;
    if (frame >= start && frame <= end) {
      const factor = interpolate(
        frame,
        [start, track.fromFrame, track.endFrame, end],
        [0, 1, 1, 0],
        { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
      );
      if (factor > maxSpeechFactor) {
        maxSpeechFactor = factor;
      }
    }
  }
  return interpolate(
    maxSpeechFactor,
    [0, 1],
    [BGM_IDLE_VOLUME, BGM_DUCK_VOLUME],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );
}

const BackgroundMusic: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  const fadeInFrames = Math.round(AUDIO_FADE_IN_SEC * fps);
  const fadeOutFrames = Math.round(AUDIO_FADE_OUT_SEC * fps);
  const fadeOutStart = Math.max(
    fadeInFrames + 1,
    durationInFrames - fadeOutFrames,
  );

  const masterEnvelope = interpolate(
    frame,
    [0, fadeInFrames, fadeOutStart, durationInFrames - 1],
    [0, AUDIO_VOLUME, AUDIO_VOLUME, 0],
    {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
    },
  );

  const bgmVolume = masterEnvelope * computeDuckMultiplier(frame);

  return <Audio src={staticFile('audio/sound.wav')} volume={bgmVolume} />;
};

export const Soundtrack: React.FC = () => {
  return (
    <>
      <BackgroundMusic />
      {VOICE_TRACKS.map((track) => {
        const trackVolume =
          track.volume *
          (track.role === 'ai-presenter' ? AI_REPLY_VOLUME : VOICEOVER_VOLUME) *
          AUDIO_VOLUME;
        return (
          <Sequence
            key={track.id}
            name={`Voice: ${track.id}`}
            from={track.fromFrame}
            durationInFrames={track.durationFrames}
          >
            <Audio src={staticFile(track.file)} volume={trackVolume} />
          </Sequence>
        );
      })}
    </>
  );
};
