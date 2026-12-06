import React from 'react';
import { AbsoluteFill, interpolate, useCurrentFrame, useVideoConfig } from 'remotion';
import { THEME } from '../config/theme';

export const BackgroundStage: React.FC = () => {
  const frame = useCurrentFrame();
  const { durationInFrames } = useVideoConfig();

  const glowX = interpolate(frame, [0, durationInFrames], [28, 72], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const glowY = interpolate(frame, [0, durationInFrames], [24, 62], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const progressPct = interpolate(frame, [0, durationInFrames - 1], [0, 100], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill
      style={{
        backgroundColor: THEME.bg,
        overflow: 'hidden',
      }}
    >
      {/* Warm champagne ambient glow */}
      <div
        style={{
          position: 'absolute',
          inset: 0,
          background: `radial-gradient(960px 620px at ${glowX}% ${glowY}%, rgba(230, 196, 133, 0.09) 0%, rgba(230, 196, 133, 0.025) 45%, rgba(18, 15, 13, 0) 75%)`,
          pointerEvents: 'none',
        }}
      />
      {/* Secondary bronze corner glow */}
      <div
        style={{
          position: 'absolute',
          inset: 0,
          background:
            'radial-gradient(720px 460px at 14% 88%, rgba(137, 102, 65, 0.08) 0%, rgba(18, 15, 13, 0) 72%)',
          pointerEvents: 'none',
        }}
      />
      {/* Subtle architectural hairline frame */}
      <div
        style={{
          position: 'absolute',
          top: 24,
          left: 24,
          right: 24,
          bottom: 24,
          border: '1px solid rgba(58, 47, 36, 0.45)',
          borderRadius: 18,
          pointerEvents: 'none',
        }}
      />
      {/* Bottom timeline progress hairline */}
      <div
        style={{
          position: 'absolute',
          left: 0,
          right: 0,
          bottom: 0,
          height: 4,
          backgroundColor: 'rgba(58, 47, 36, 0.45)',
          zIndex: 50,
        }}
      >
        <div
          style={{
            width: `${progressPct}%`,
            height: '100%',
            background: `linear-gradient(90deg, ${THEME.borderStrong} 0%, ${THEME.gold} 100%)`,
          }}
        />
      </div>
    </AbsoluteFill>
  );
};
