import React from 'react';
import {
  Img,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import { THEME } from '../config/theme';

type LogoCardProps = {
  readonly width?: number;
  readonly delayFrames?: number;
};

export const LogoCard: React.FC<LogoCardProps> = ({
  width = 340,
  delayFrames = 0,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const localFrame = Math.max(0, frame - delayFrames);
  const entrance = spring({
    frame: localFrame,
    fps,
    config: { damping: 18, stiffness: 120 },
  });

  const scale = interpolate(entrance, [0, 1], [0.88, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const opacity = interpolate(localFrame, [0, 14], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  const sheenX = interpolate(localFrame, [10, 56], [-130, 170], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <div
      style={{
        position: 'relative',
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        backgroundColor: THEME.logoCardBg,
        borderRadius: 28,
        padding: '20px 30px',
        border: `2px solid ${THEME.gold}`,
        boxShadow:
          '0 24px 60px rgba(0, 0, 0, 0.55), 0 0 42px rgba(230, 196, 133, 0.16)',
        opacity,
        transform: `scale(${scale})`,
        overflow: 'hidden',
      }}
    >
      <Img
        src={staticFile('assets/LOGO_HOSTRA_AI.jpg')}
        style={{
          width,
          height: 'auto',
          display: 'block',
          borderRadius: 14,
          mixBlendMode: 'multiply',
          filter: 'brightness(1.09) contrast(1.12)',
        }}
      />
      <div
        style={{
          position: 'absolute',
          inset: 0,
          background:
            'linear-gradient(115deg, rgba(255,255,255,0) 35%, rgba(255,255,255,0.48) 50%, rgba(255,255,255,0) 65%)',
          transform: `translateX(${sheenX}%)`,
          pointerEvents: 'none',
        }}
      />
    </div>
  );
};
