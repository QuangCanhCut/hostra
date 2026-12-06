import React from 'react';
import { Video } from '@remotion/media';
import {
  Easing,
  Img,
  interpolate,
  staticFile,
  useCurrentFrame,
} from 'remotion';
import { THEME } from '../config/theme';
import { FONT_BODY } from '../config/fonts';

export type CameraKeyframe = {
  readonly frame: number;
  readonly scale: number;
  readonly focusX: number; // 0..1
  readonly focusY: number; // 0..1
};

export type SpotlightColor = 'gold' | 'green' | 'amber' | 'red';

export type SpotlightItem = {
  readonly id: string;
  readonly startFrame: number;
  readonly endFrame: number;
  readonly leftPct: number;
  readonly topPct: number;
  readonly widthPct: number;
  readonly heightPct: number;
  readonly label?: string;
  readonly labelPosition?: 'top' | 'bottom';
  readonly color?: SpotlightColor;
};

type BrowserShowcaseProps = {
  readonly imageSrc?: string;
  readonly videoSrc?: string;
  readonly urlLabel: string;
  readonly imageAspectRatio?: number;
  readonly keyframes: readonly CameraKeyframe[];
  readonly spotlights?: readonly SpotlightItem[];
  readonly tiltDirection?: 'left' | 'right' | 'center';
  readonly enterFrames?: number;
  readonly maxWidth?: number | string;
  readonly children?: React.ReactNode;
};

const COLOR_MAP: Record<
  SpotlightColor,
  { border: string; glow: string; badgeBg: string; badgeText: string }
> = {
  gold: {
    border: THEME.gold,
    glow: 'rgba(230, 196, 133, 0.35)',
    badgeBg: THEME.gold,
    badgeText: '#1A140E',
  },
  green: {
    border: THEME.verifiedGreen,
    glow: 'rgba(34, 197, 94, 0.35)',
    badgeBg: '#16A34A',
    badgeText: '#FFFFFF',
  },
  amber: {
    border: THEME.warningAmber,
    glow: 'rgba(245, 158, 11, 0.35)',
    badgeBg: '#D97706',
    badgeText: '#FFFFFF',
  },
  red: {
    border: THEME.liveRed,
    glow: 'rgba(220, 38, 38, 0.4)',
    badgeBg: THEME.liveRed,
    badgeText: '#FFFFFF',
  },
};

const clamp = (val: number, min: number, max: number) =>
  Math.min(max, Math.max(min, val));

export const BrowserShowcase: React.FC<BrowserShowcaseProps> = ({
  imageSrc,
  videoSrc,
  urlLabel,
  imageAspectRatio = 1440 / 780,
  keyframes,
  spotlights = [],
  tiltDirection = 'left',
  enterFrames = 24,
  maxWidth = '100%',
  children,
}) => {
  const frame = useCurrentFrame();

  const enterProgress = interpolate(frame, [0, enterFrames], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const baseRotateY =
    tiltDirection === 'left' ? -2.0 : tiltDirection === 'right' ? 2.0 : 0;
  const driftRotateY = interpolate(
    frame,
    [0, 300],
    [baseRotateY, baseRotateY * 0.35],
    {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
    },
  );
  const driftRotateX = interpolate(frame, [0, 300], [1.2, 0.35], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  const framesList = keyframes.map((k) => k.frame);
  const scale =
    keyframes.length === 1
      ? keyframes[0].scale
      : interpolate(
          frame,
          framesList,
          keyframes.map((k) => k.scale),
          {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
            easing: Easing.bezier(0.25, 1, 0.5, 1),
          },
        );
  const focusX =
    keyframes.length === 1
      ? keyframes[0].focusX
      : interpolate(
          frame,
          framesList,
          keyframes.map((k) => k.focusX),
          {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
            easing: Easing.bezier(0.25, 1, 0.5, 1),
          },
        );
  const focusY =
    keyframes.length === 1
      ? keyframes[0].focusY
      : interpolate(
          frame,
          framesList,
          keyframes.map((k) => k.focusY),
          {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
            easing: Easing.bezier(0.25, 1, 0.5, 1),
          },
        );

  const maxOffsetPct = ((scale - 1) / 2) * 100;
  const txPct = clamp((0.5 - focusX) * scale * 100, -maxOffsetPct, maxOffsetPct);
  const tyPct = clamp((0.5 - focusY) * scale * 100, -maxOffsetPct, maxOffsetPct);

  const cardOpacity = interpolate(enterProgress, [0, 0.65], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const cardScale = interpolate(enterProgress, [0, 1], [0.95, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const cardTranslateY = interpolate(enterProgress, [0, 1], [22, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <div
      style={{
        width: maxWidth,
        opacity: cardOpacity,
        transform: `perspective(1800px) translateY(${cardTranslateY}px) scale(${cardScale}) rotateY(${driftRotateY}deg) rotateX(${driftRotateX}deg)`,
        borderRadius: 18,
        backgroundColor: THEME.surface,
        border: `1.5px solid ${THEME.borderStrong}`,
        boxShadow:
          '0 32px 72px rgba(0, 0, 0, 0.62), 0 0 0 1px rgba(230, 196, 133, 0.12)',
        overflow: 'hidden',
      }}
    >
      {/* Minimal browser top chrome */}
      <div
        style={{
          height: 36,
          backgroundColor: '#171310',
          borderBottom: `1px solid ${THEME.border}`,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          padding: '0 16px',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 7 }}>
          <span
            style={{
              width: 9,
              height: 9,
              borderRadius: '50%',
              backgroundColor: '#503E2D',
            }}
          />
          <span
            style={{
              width: 9,
              height: 9,
              borderRadius: '50%',
              backgroundColor: '#503E2D',
            }}
          />
          <span
            style={{
              width: 9,
              height: 9,
              borderRadius: '50%',
              backgroundColor: '#503E2D',
            }}
          />
        </div>
        <div
          style={{
            fontFamily: FONT_BODY,
            fontSize: 12,
            fontWeight: 500,
            color: THEME.textSecondary,
            backgroundColor: '#231D18',
            border: `1px solid ${THEME.border}`,
            borderRadius: 999,
            padding: '3px 14px',
            letterSpacing: '0.02em',
          }}
        >
          {urlLabel}
        </div>
        <div style={{ width: 42 }} />
      </div>

      {/* Viewport with exact media aspect ratio */}
      <div
        style={{
          position: 'relative',
          width: '100%',
          aspectRatio: `${imageAspectRatio}`,
          overflow: 'hidden',
          backgroundColor: THEME.bg,
        }}
      >
        <div
          style={{
            position: 'relative',
            width: '100%',
            height: '100%',
            transformOrigin: 'center center',
            transform: `translate(${txPct}%, ${tyPct}%) scale(${scale})`,
          }}
        >
          {videoSrc ? (
            <Video
              src={staticFile(videoSrc)}
              muted
              style={{
                width: '100%',
                height: '100%',
                display: 'block',
                objectFit: 'cover',
              }}
            />
          ) : imageSrc ? (
            <Img
              src={staticFile(imageSrc)}
              style={{
                width: '100%',
                height: '100%',
                display: 'block',
              }}
            />
          ) : null}

          {/* Pixel-locked spotlight regions */}
          {spotlights.map((spot) => {
            const fadeIn = interpolate(
              frame,
              [spot.startFrame, spot.startFrame + 14],
              [0, 1],
              { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
            );
            const fadeOut = interpolate(
              frame,
              [spot.endFrame - 12, spot.endFrame],
              [1, 0],
              { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
            );
            const alpha = Math.min(fadeIn, fadeOut);
            if (alpha <= 0.01) {
              return null;
            }

            const pulse = 1 + Math.sin(frame * 0.22) * 0.018;
            const palette = COLOR_MAP[spot.color ?? 'gold'];
            const placeBottom =
              spot.labelPosition === 'bottom' || spot.topPct < 14;

            return (
              <div
                key={spot.id}
                style={{
                  position: 'absolute',
                  left: `${spot.leftPct}%`,
                  top: `${spot.topPct}%`,
                  width: `${spot.widthPct}%`,
                  height: `${spot.heightPct}%`,
                  opacity: alpha,
                  transform: `scale(${pulse})`,
                  borderRadius: 12,
                  border: `2.5px solid ${palette.border}`,
                  backgroundColor: 'rgba(230, 196, 133, 0.06)',
                  boxShadow: `0 0 0 4px rgba(18, 15, 13, 0.55), 0 0 26px ${palette.glow}`,
                  pointerEvents: 'none',
                }}
              >
                {spot.label ? (
                  <div
                    style={{
                      position: 'absolute',
                      left: 0,
                      ...(placeBottom
                        ? { top: 'calc(100% + 8px)' }
                        : { bottom: 'calc(100% + 8px)' }),
                      backgroundColor: palette.badgeBg,
                      color: palette.badgeText,
                      fontFamily: FONT_BODY,
                      fontSize: 13,
                      fontWeight: 700,
                      padding: '5px 12px',
                      borderRadius: 999,
                      whiteSpace: 'nowrap',
                      boxShadow: '0 6px 18px rgba(0, 0, 0, 0.45)',
                    }}
                  >
                    {spot.label}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>

        {/* Unscaled foreground overlay slot (e.g., Live AI reply caption bar) */}
        {children}
      </div>
    </div>
  );
};
