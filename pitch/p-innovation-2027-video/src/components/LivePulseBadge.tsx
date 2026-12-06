import React from 'react';
import { interpolate, useCurrentFrame } from 'remotion';
import { THEME } from '../config/theme';

type LivePulseBadgeProps = {
  readonly label?: string;
  readonly fontFamily?: string;
};

export const LivePulseBadge: React.FC<LivePulseBadgeProps> = ({
  label = 'LIVE',
  fontFamily,
}) => {
  const frame = useCurrentFrame();
  const pulse = (Math.sin(frame * 0.28) + 1) * 0.5;
  const ringScale = interpolate(pulse, [0, 1], [1, 1.75], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const ringOpacity = interpolate(pulse, [0, 1], [0.75, 0.1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <div
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 10,
        padding: '8px 18px',
        borderRadius: 999,
        backgroundColor: THEME.liveRed,
        color: '#FFFFFF',
        fontFamily,
        fontSize: 16,
        fontWeight: 700,
        letterSpacing: '0.1em',
        boxShadow: '0 8px 24px rgba(220, 38, 38, 0.32)',
      }}
    >
      <span
        style={{
          position: 'relative',
          width: 12,
          height: 12,
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        <span
          style={{
            position: 'absolute',
            width: 10,
            height: 10,
            borderRadius: '50%',
            backgroundColor: '#FFFFFF',
            opacity: ringOpacity,
            transform: `scale(${ringScale})`,
          }}
        />
        <span
          style={{
            width: 8,
            height: 8,
            borderRadius: '50%',
            backgroundColor: '#FFFFFF',
          }}
        />
      </span>
      <span>{label}</span>
    </div>
  );
};
