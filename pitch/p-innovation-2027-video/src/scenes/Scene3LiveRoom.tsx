import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  useCurrentFrame,
} from 'remotion';
import { FONT_BODY, FONT_DISPLAY } from '../config/fonts';
import { THEME } from '../config/theme';
import { BrowserShowcase } from '../components/BrowserShowcase';
import { LivePulseBadge } from '../components/LivePulseBadge';
import {
  MessageSquareIcon,
  MicIcon,
  ShieldCheckIcon,
  VideoCameraIcon,
} from '../components/Icons';

const PIPELINE_STEPS = [
  {
    step: '01',
    title: 'Tiếp nhận & lọc bình luận',
    desc: 'Gom nhóm câu hỏi theo chủ đề & xếp lịch trả lời',
    startFrame: 40,
    icon: MessageSquareIcon,
  },
  {
    step: '02',
    title: 'Kiểm chứng tri thức & OCOP',
    desc: 'Đối chiếu dữ liệu đã duyệt & hồ sơ sản phẩm',
    startFrame: 170,
    icon: ShieldCheckIcon,
  },
  {
    step: '03',
    title: 'Clone giọng nói (TTS)',
    desc: 'Tổng hợp lời thoại từ giọng được cấp phép',
    startFrame: 300,
    icon: MicIcon,
  },
  {
    step: '04',
    title: 'Đồng bộ khẩu hình',
    desc: 'Fallback sang cảnh sản phẩm nếu render chậm',
    startFrame: 420,
    icon: VideoCameraIcon,
  },
] as const;

export const Scene3LiveRoom: React.FC = () => {
  const frame = useCurrentFrame();

  const headerOpacity = interpolate(frame, [0, 18], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const headerY = interpolate(frame, [0, 20], [-14, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const pipelineTrackPct = interpolate(frame, [40, 460], [8, 100], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill
      style={{
        padding: '44px 72px 38px 72px',
        justifyContent: 'space-between',
        gap: 18,
      }}
    >
      {/* Top Header Strip */}
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          opacity: headerOpacity,
          transform: `translateY(${headerY}px)`,
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div
            style={{
              fontFamily: FONT_BODY,
              fontSize: 14,
              fontWeight: 700,
              letterSpacing: '0.12em',
              color: THEME.gold,
            }}
          >
            03 · PHÒNG LIVE RIÊNG TƯ &amp; LÕI TƯ VẤN CÓ KIỂM CHỨNG
          </div>
          <h2
            style={{
              fontFamily: FONT_DISPLAY,
              fontSize: 42,
              lineHeight: 1.12,
              fontWeight: 700,
              color: THEME.textPrimary,
              margin: 0,
            }}
          >
            Tư vấn trực tiếp <span style={{ color: THEME.gold }}>chuẩn xác</span>{' '}
            từ tri thức đã duyệt
          </h2>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
          <div
            style={{
              fontFamily: FONT_BODY,
              fontSize: 15,
              fontWeight: 600,
              color: THEME.textSecondary,
              padding: '8px 16px',
              borderRadius: 999,
              backgroundColor: THEME.surface,
              border: `1px solid ${THEME.borderStrong}`,
            }}
          >
            Private Live Room · Invite-only
          </div>
          <LivePulseBadge label="LIVE" fontFamily={FONT_BODY} />
        </div>
      </div>

      {/* Center Hero Browser Showcase */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'center',
          alignItems: 'center',
          flex: 1,
          minHeight: 0,
        }}
      >
        <BrowserShowcase
          imageSrc="assets/04-live-room.png"
          urlLabel="live.hostra.ai/private/muong-lat"
          imageAspectRatio={2786 / 1474}
          tiltDirection="center"
          maxWidth={1120}
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 135, scale: 1.05, focusX: 0.48, focusY: 0.48 },
            { frame: 195, scale: 1.36, focusX: 0.34, focusY: 0.65 },
            { frame: 315, scale: 1.36, focusX: 0.34, focusY: 0.65 },
            { frame: 375, scale: 1.34, focusX: 0.74, focusY: 0.32 },
            { frame: 558, scale: 1.24, focusX: 0.64, focusY: 0.42 },
          ]}
          spotlights={[
            {
              id: 'live-host-badge',
              startFrame: 20,
              endFrame: 155,
              leftPct: 10.6,
              topPct: 11.4,
              widthPct: 14.2,
              heightPct: 5.0,
              label: 'Người dẫn AI phát trực tiếp',
              labelPosition: 'bottom',
              color: 'red',
            },
            {
              id: 'ocop-product-card',
              startFrame: 155,
              endFrame: 335,
              leftPct: 10.0,
              topPct: 60.2,
              widthPct: 45.4,
              heightPct: 12.2,
              label: 'Mứt Mận Mường Lát · OCOP đã xác minh',
              color: 'green',
            },
            {
              id: 'viewer-question',
              startFrame: 335,
              endFrame: 545,
              leftPct: 58.2,
              topPct: 16.8,
              widthPct: 30.2,
              heightPct: 10.2,
              label: 'Câu hỏi thực tế từ người xem',
              color: 'gold',
            },
          ]}
        />
      </div>

      {/* Bottom 4-Step Pipeline Dock */}
      <div
        style={{
          position: 'relative',
          backgroundColor: THEME.surface,
          border: `1.5px solid ${THEME.border}`,
          borderRadius: 20,
          padding: '18px 22px',
          display: 'flex',
          flexDirection: 'column',
          gap: 14,
        }}
      >
        {/* Animated horizontal progress line */}
        <div
          style={{
            position: 'relative',
            height: 4,
            borderRadius: 999,
            backgroundColor: THEME.border,
            overflow: 'hidden',
          }}
        >
          <div
            style={{
              width: `${pipelineTrackPct}%`,
              height: '100%',
              background: `linear-gradient(90deg, ${THEME.borderStrong} 0%, ${THEME.gold} 100%)`,
            }}
          />
        </div>

        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(4, 1fr)',
            gap: 16,
          }}
        >
          {PIPELINE_STEPS.map((item, idx) => {
            const nextStart =
              idx < PIPELINE_STEPS.length - 1
                ? PIPELINE_STEPS[idx + 1].startFrame
                : 9999;
            const isStarted = frame >= item.startFrame;
            const isActive = frame >= item.startFrame && frame < nextStart;
            const localProgress = interpolate(
              frame,
              [item.startFrame, item.startFrame + 18],
              [0, 1],
              { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
            );
            const Icon = item.icon;

            return (
              <div
                key={item.step}
                style={{
                  backgroundColor: isActive
                    ? THEME.surfaceElevated
                    : 'rgba(18, 15, 13, 0.55)',
                  border: `1.5px solid ${
                    isActive
                      ? THEME.gold
                      : isStarted
                        ? THEME.borderStrong
                        : THEME.border
                  }`,
                  borderRadius: 14,
                  padding: '14px 16px',
                  opacity: isStarted
                    ? interpolate(localProgress, [0, 1], [0.55, 1], {
                        extrapolateLeft: 'clamp',
                        extrapolateRight: 'clamp',
                      })
                    : 0.42,
                  transform: `translateY(${interpolate(
                    localProgress,
                    [0, 1],
                    [6, 0],
                    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
                  )}px)`,
                  display: 'flex',
                  alignItems: 'flex-start',
                  gap: 12,
                }}
              >
                <div
                  style={{
                    width: 38,
                    height: 38,
                    borderRadius: 10,
                    backgroundColor: isActive
                      ? THEME.gold
                      : THEME.goldSoft,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    flexShrink: 0,
                  }}
                >
                  <Icon
                    size={20}
                    color={isActive ? '#17120E' : THEME.gold}
                  />
                </div>
                <div style={{ minWidth: 0 }}>
                  <div
                    style={{
                      fontFamily: FONT_BODY,
                      fontSize: 13,
                      fontWeight: 700,
                      letterSpacing: '0.08em',
                      color: THEME.gold,
                    }}
                  >
                    BƯỚC {item.step}
                  </div>
                  <div
                    style={{
                      fontFamily: FONT_BODY,
                      fontSize: 17,
                      fontWeight: 700,
                      lineHeight: 1.28,
                      color: THEME.textPrimary,
                      marginTop: 2,
                    }}
                  >
                    {item.title}
                  </div>
                  <div
                    style={{
                      fontFamily: FONT_BODY,
                      fontSize: 14,
                      lineHeight: 1.38,
                      color: THEME.textSecondary,
                      marginTop: 4,
                    }}
                  >
                    {item.desc}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </AbsoluteFill>
  );
};
