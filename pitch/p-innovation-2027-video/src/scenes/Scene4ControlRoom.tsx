import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import { FONT_BODY, FONT_DISPLAY } from '../config/fonts';
import { RECORDINGS_META } from '../config/recordingsMeta';
import { THEME } from '../config/theme';
import { BrowserShowcase } from '../components/BrowserShowcase';
import {
  CheckCircleIcon,
  LayersIcon,
  SlidersIcon,
} from '../components/Icons';

export const Scene4ControlRoom: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const aiPausedFrame = Math.round(RECORDINGS_META.s4.aiPausedSec * fps); // ~146
  const drawerFrame = Math.round(RECORDINGS_META.s4.drawerOpenedSec * fps); // ~252
  const overviewFrame = Math.round(
    RECORDINGS_META.s4.switchedToOverviewSec * fps,
  ); // ~357

  const opacity = interpolate(frame, [0, 14], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const copyX = interpolate(frame, [0, 20], [-24, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const step1Active = frame < aiPausedFrame - 30;
  const step2Active =
    frame >= aiPausedFrame - 30 && frame < drawerFrame - 20;
  const step3Active = frame >= drawerFrame - 20;

  const currentUrl =
    frame < overviewFrame
      ? 'studio.hostra.ai/sessions/ses-014/control'
      : 'studio.hostra.ai/dashboard';

  return (
    <AbsoluteFill
      style={{
        padding: '60px 76px',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 44,
        opacity,
      }}
    >
      {/* Left Narrative Column */}
      <div
        style={{
          width: '35%',
          display: 'flex',
          flexDirection: 'column',
          gap: 18,
          transform: `translateX(${copyX}px)`,
        }}
      >
        <div
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            alignSelf: 'flex-start',
            padding: '7px 16px',
            borderRadius: 999,
            backgroundColor: THEME.goldSoft,
            border: `1px solid ${THEME.borderStrong}`,
            fontFamily: FONT_BODY,
            fontSize: 14,
            fontWeight: 700,
            letterSpacing: '0.1em',
            color: THEME.gold,
          }}
        >
          04 · VẬN HÀNH &amp; KIỂM SOÁT TRỰC TIẾP
        </div>

        <h2
          style={{
            fontFamily: FONT_DISPLAY,
            fontSize: 44,
            lineHeight: 1.15,
            fontWeight: 700,
            color: THEME.textPrimary,
            margin: 0,
          }}
        >
          Merchant giám sát &amp;{' '}
          <span style={{ color: THEME.gold }}>can thiệp tức thì</span>
        </h2>

        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 12,
            marginTop: 6,
          }}
        >
          <div
            style={{
              backgroundColor: step1Active
                ? THEME.surfaceElevated
                : THEME.surface,
              border: `1.5px solid ${
                step1Active ? THEME.verifiedGreen : THEME.border
              }`,
              borderRadius: 15,
              padding: '15px 18px',
              display: 'flex',
              alignItems: 'flex-start',
              gap: 12,
            }}
          >
            <CheckCircleIcon size={21} color={THEME.verifiedGreen} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 17,
                  fontWeight: 700,
                  color: THEME.textPrimary,
                }}
              >
                Ưu tiên hàng đợi câu hỏi
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Đẩy câu hỏi quan trọng lên trước và theo dõi trạng thái tách
                bạch.
              </div>
            </div>
          </div>

          <div
            style={{
              backgroundColor: step2Active
                ? THEME.surfaceElevated
                : THEME.surface,
              border: `1.5px solid ${step2Active ? THEME.gold : THEME.border}`,
              borderRadius: 15,
              padding: '15px 18px',
              display: 'flex',
              alignItems: 'flex-start',
              gap: 12,
            }}
          >
            <SlidersIcon size={21} color={THEME.gold} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 17,
                  fontWeight: 700,
                  color: THEME.textPrimary,
                }}
              >
                Tạm dừng AI không ngắt sóng
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Tạm dừng hoặc tiếp tục AI tức thì trong khi phiên live vẫn ổn
                định.
              </div>
            </div>
          </div>

          <div
            style={{
              backgroundColor: step3Active
                ? THEME.surfaceElevated
                : THEME.surface,
              border: `1.5px solid ${step3Active ? THEME.gold : THEME.border}`,
              borderRadius: 15,
              padding: '15px 18px',
              display: 'flex',
              alignItems: 'flex-start',
              gap: 12,
            }}
          >
            <LayersIcon size={21} color={THEME.gold} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 17,
                  fontWeight: 700,
                  color: THEME.textPrimary,
                }}
              >
                Chuyển SKU &amp; Tổng quan phiên
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Chọn sản phẩm đủ điều kiện tại điểm ngắt an toàn và nắm trọn
                workspace.
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Right Interactive Browser Recording */}
      <div style={{ width: '65%' }}>
        <BrowserShowcase
          videoSrc={RECORDINGS_META.s4.file}
          urlLabel={currentUrl}
          imageAspectRatio={1440 / 780}
          tiltDirection="right"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 180, scale: 1.02, focusX: 0.5, focusY: 0.52 },
            { frame: 280, scale: 1.02, focusX: 0.56, focusY: 0.5 },
            { frame: 378, scale: 1.0, focusX: 0.5, focusY: 0.5 },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};
