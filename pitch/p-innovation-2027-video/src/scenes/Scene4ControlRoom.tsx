import React from 'react';
import {
  AbsoluteFill,
  Easing,
  Sequence,
  interpolate,
  useCurrentFrame,
} from 'remotion';
import { FONT_BODY, FONT_DISPLAY } from '../config/fonts';
import { THEME } from '../config/theme';
import { BrowserShowcase } from '../components/BrowserShowcase';
import {
  AlertOctagonIcon,
  CheckCircleIcon,
  SlidersIcon,
} from '../components/Icons';

const PartControlRoom: React.FC = () => {
  const frame = useCurrentFrame();

  const opacity = interpolate(frame, [0, 16, 228, 248], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const copyX = interpolate(frame, [0, 20], [-24, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const step1Active = frame >= 16 && frame < 96;
  const step2Active = frame >= 96 && frame < 176;
  const step3Active = frame >= 176;

  return (
    <AbsoluteFill
      style={{
        padding: '64px 76px',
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
            gap: 8,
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
          04 · PHÒNG ĐIỀU KHIỂN LIVESTREAM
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
              opacity: frame >= 12 ? 1 : 0.45,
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
                Trạng thái tách bạch rõ ràng
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Theo dõi độc lập Phiên phát, AI, Media &amp; Đường truyền.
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
              opacity: frame >= 92 ? 1 : 0.45,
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
                Tạm dừng AI · Chuyển SKU · Hàng đợi
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Pause AI mà không ngắt sóng; ưu tiên hoặc bỏ qua câu hỏi chờ.
              </div>
            </div>
          </div>

          <div
            style={{
              backgroundColor: step3Active
                ? THEME.liveRedSoft
                : THEME.surface,
              border: `1.5px solid ${
                step3Active ? THEME.liveRed : THEME.border
              }`,
              borderRadius: 15,
              padding: '15px 18px',
              opacity: frame >= 172 ? 1 : 0.45,
              display: 'flex',
              alignItems: 'flex-start',
              gap: 12,
            }}
          >
            <AlertOctagonIcon size={21} color={THEME.liveRed} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 17,
                  fontWeight: 700,
                  color: THEME.textPrimary,
                }}
              >
                Dừng khẩn cấp an toàn
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 15,
                  color: THEME.textSecondary,
                  marginTop: 3,
                }}
              >
                Operator được phân quyền có thể ngắt phiên ngay và ghi audit.
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Right Browser Showcase */}
      <div style={{ width: '65%' }}>
        <BrowserShowcase
          imageSrc="assets/05-control-room.png"
          urlLabel="studio.hostra.ai/sessions/014/control"
          imageAspectRatio={2750 / 1472}
          tiltDirection="right"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 36, scale: 1.22, focusX: 0.28, focusY: 0.22 },
            { frame: 90, scale: 1.22, focusX: 0.28, focusY: 0.22 },
            { frame: 118, scale: 1.03, focusX: 0.52, focusY: 0.68 },
            { frame: 170, scale: 1.03, focusX: 0.52, focusY: 0.68 },
            { frame: 198, scale: 1.3, focusX: 0.86, focusY: 0.16 },
            { frame: 248, scale: 1.26, focusX: 0.84, focusY: 0.18 },
          ]}
          spotlights={[
            {
              id: 'status-strip',
              startFrame: 16,
              endFrame: 96,
              leftPct: 6.2,
              topPct: 20.4,
              widthPct: 56.2,
              heightPct: 5.5,
              label: 'Phiên LIVE · AI · Media ổn định',
              labelPosition: 'bottom',
              color: 'green',
            },
            {
              id: 'pause-switch-bar',
              startFrame: 96,
              endFrame: 176,
              leftPct: 7.0,
              topPct: 92.6,
              widthPct: 17.0,
              heightPct: 6.0,
              label: 'Tạm dừng AI · Chuyển SKU',
              color: 'gold',
            },
            {
              id: 'queue-panel',
              startFrame: 96,
              endFrame: 176,
              leftPct: 60.6,
              topPct: 67.4,
              widthPct: 37.8,
              heightPct: 24.0,
              label: 'Ưu tiên / Bỏ qua trước khi AI đọc',
              color: 'gold',
            },
            {
              id: 'emergency-stop',
              startFrame: 176,
              endFrame: 242,
              leftPct: 88.6,
              topPct: 10.4,
              widthPct: 10.2,
              heightPct: 6.2,
              label: 'Dừng khẩn cấp',
              labelPosition: 'bottom',
              color: 'red',
            },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};

const PartWorkspaceOverview: React.FC = () => {
  const frame = useCurrentFrame();

  const opacity = interpolate(frame, [0, 16], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const copyX = interpolate(frame, [0, 20], [-20, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  return (
    <AbsoluteFill
      style={{
        padding: '64px 76px',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 44,
        opacity,
      }}
    >
      <div
        style={{
          width: '35%',
          display: 'flex',
          flexDirection: 'column',
          gap: 20,
          transform: `translateX(${copyX}px)`,
        }}
      >
        <div
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 8,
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
          TỔNG QUAN WORKSPACE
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
          Một màn hình{' '}
          <span style={{ color: THEME.gold }}>nắm trọn mọi phiên</span>
        </h2>

        <p
          style={{
            fontFamily: FONT_BODY,
            fontSize: 22,
            lineHeight: 1.52,
            color: THEME.textSecondary,
            margin: 0,
          }}
        >
          Nhận diện ngay kịch bản cần phê duyệt, chứng cứ OCOP còn thiếu và mở
          nhanh phòng điều khiển Phiên #014.
        </p>
      </div>

      <div style={{ width: '65%' }}>
        <BrowserShowcase
          imageSrc="assets/01-overview.png"
          urlLabel="studio.hostra.ai/overview"
          imageAspectRatio={2756 / 1472}
          tiltDirection="right"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 75, scale: 1.15, focusX: 0.25, focusY: 0.72 },
            { frame: 146, scale: 1.15, focusX: 0.78, focusY: 0.72 },
          ]}
          spotlights={[
            {
              id: 'action-center',
              startFrame: 12,
              endFrame: 90,
              leftPct: 6.0,
              topPct: 53.5,
              widthPct: 53.6,
              heightPct: 36.8,
              label: 'Công việc ưu tiên cần duyệt',
              color: 'amber',
            },
            {
              id: 'recent-session',
              startFrame: 66,
              endFrame: 142,
              leftPct: 60.6,
              topPct: 53.5,
              widthPct: 38.0,
              heightPct: 36.8,
              label: 'Phiên #014 · Đang phát trực tiếp',
              color: 'green',
            },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};

export const Scene4ControlRoom: React.FC = () => {
  return (
    <AbsoluteFill>
      <Sequence from={0} durationInFrames={248}>
        <PartControlRoom />
      </Sequence>
      <Sequence from={232} durationInFrames={146}>
        <PartWorkspaceOverview />
      </Sequence>
    </AbsoluteFill>
  );
};
