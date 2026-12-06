import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from 'remotion';
import { FONT_BODY, FONT_DISPLAY } from '../config/fonts';
import { THEME } from '../config/theme';
import { LivePulseBadge } from '../components/LivePulseBadge';
import { LogoCard } from '../components/LogoCard';
import {
  CheckCircleIcon,
  ShieldCheckIcon,
  SlidersIcon,
} from '../components/Icons';

const PILLARS = [
  {
    id: 'rights',
    icon: CheckCircleIcon,
    title: 'Tư liệu người thật được cấp phép',
    desc: 'Chủ thể xác nhận & kiểm soát quyền hình ảnh, giọng nói độc lập.',
  },
  {
    id: 'verified',
    icon: ShieldCheckIcon,
    title: 'Tư vấn & OCOP có kiểm chứng',
    desc: 'Lời thoại bám sát tri thức đã duyệt và hồ sơ OCOP xác minh.',
  },
  {
    id: 'control',
    icon: SlidersIcon,
    title: 'Merchant toàn quyền kiểm soát',
    desc: 'Giám sát trực tiếp, tạm dừng AI, chuyển SKU và dừng khẩn cấp.',
  },
] as const;

export const Scene5Closing: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();

  // Beat 1 (0..145): 3 Value Pillars
  const beat1Opacity = interpolate(frame, [0, 14, 128, 146], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const beat1Y = interpolate(frame, [128, 146], [0, -16], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.4, 0, 0.2, 1),
  });

  // Beat 2 (138..270): Brand Closing Lockup + fade out synced with audio fade-out
  const beat2Local = Math.max(0, frame - 138);
  const beat2In = interpolate(frame, [138, 158], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const fadeOutEnd = interpolate(
    frame,
    [durationInFrames - 20, durationInFrames - 1],
    [1, 0],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );
  const beat2Opacity = beat2In * fadeOutEnd;

  const lockupSpring = spring({
    frame: Math.max(0, beat2Local - 8),
    fps,
    config: { damping: 18, stiffness: 115 },
  });
  const lockupY = interpolate(lockupSpring, [0, 1], [22, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill>
      {/* Beat 1: Three Pillars */}
      <AbsoluteFill
        style={{
          padding: '84px 104px',
          justifyContent: 'center',
          opacity: beat1Opacity,
          transform: `translateY(${beat1Y}px)`,
        }}
      >
        <div
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            alignSelf: 'flex-start',
            padding: '8px 18px',
            borderRadius: 999,
            backgroundColor: THEME.goldSoft,
            border: `1px solid ${THEME.borderStrong}`,
            fontFamily: FONT_BODY,
            fontSize: 15,
            fontWeight: 700,
            letterSpacing: '0.12em',
            color: THEME.gold,
            marginBottom: 22,
          }}
        >
          GIÁ TRỊ CỐT LÕI CHO DOANH NGHIỆP SME &amp; OCOP
        </div>

        <h2
          style={{
            fontFamily: FONT_DISPLAY,
            fontSize: 56,
            lineHeight: 1.15,
            fontWeight: 700,
            color: THEME.textPrimary,
            margin: '0 0 42px 0',
          }}
        >
          Livestream bền vững,{' '}
          <span style={{ color: THEME.gold }}>chuẩn xác &amp; minh bạch</span>
        </h2>

        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(3, 1fr)',
            gap: 28,
          }}
        >
          {PILLARS.map((pillar, idx) => {
            const pFrame = Math.max(0, frame - (10 + idx * 12));
            const pSpring = spring({
              frame: pFrame,
              fps,
              config: { damping: 20, stiffness: 120 },
            });
            const pOpacity = interpolate(pFrame, [0, 12], [0, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const pY = interpolate(pSpring, [0, 1], [28, 0], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const Icon = pillar.icon;

            return (
              <div
                key={pillar.id}
                style={{
                  backgroundColor: THEME.surface,
                  border: `1.5px solid ${THEME.border}`,
                  borderTop: `3px solid ${THEME.gold}`,
                  borderRadius: 20,
                  padding: '32px 30px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 16,
                  opacity: pOpacity,
                  transform: `translateY(${pY}px)`,
                  boxShadow: '0 22px 48px rgba(0, 0, 0, 0.36)',
                }}
              >
                <div
                  style={{
                    width: 48,
                    height: 48,
                    borderRadius: 12,
                    backgroundColor: THEME.goldSoft,
                    border: `1px solid ${THEME.borderStrong}`,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <Icon size={24} color={THEME.gold} />
                </div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 24,
                    fontWeight: 700,
                    lineHeight: 1.3,
                    color: THEME.textPrimary,
                  }}
                >
                  {pillar.title}
                </div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 19,
                    lineHeight: 1.5,
                    color: THEME.textSecondary,
                  }}
                >
                  {pillar.desc}
                </div>
              </div>
            );
          })}
        </div>
      </AbsoluteFill>

      {/* Beat 2: Closing Brand Lockup */}
      <AbsoluteFill
        style={{
          justifyContent: 'center',
          alignItems: 'center',
          padding: '80px 120px',
          opacity: beat2Opacity,
        }}
      >
        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            textAlign: 'center',
            maxWidth: 1080,
          }}
        >
          <LogoCard width={340} delayFrames={140} />

          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 18,
              marginTop: 32,
              marginBottom: 14,
              transform: `translateY(${lockupY}px)`,
            }}
          >
            <span
              style={{
                fontFamily: FONT_DISPLAY,
                fontSize: 70,
                fontWeight: 700,
                color: THEME.textPrimary,
              }}
            >
              HOSTRA <span style={{ color: THEME.gold }}>AI</span>
            </span>
            <LivePulseBadge label="LIVE" fontFamily={FONT_BODY} />
          </div>

          <p
            style={{
              fontFamily: FONT_BODY,
              fontSize: 28,
              fontWeight: 500,
              color: THEME.textSecondary,
              margin: '0 0 28px 0',
            }}
          >
            AI Livestream có kiểm chứng cho đặc sản &amp; sản phẩm OCOP
          </p>

          <div
            style={{
              padding: '12px 28px',
              borderRadius: 999,
              backgroundColor: THEME.gold,
              color: '#17120E',
              fontFamily: FONT_BODY,
              fontSize: 18,
              fontWeight: 700,
              letterSpacing: '0.14em',
              boxShadow: '0 12px 32px rgba(230, 196, 133, 0.25)',
            }}
          >
            P-INNOVATION 2027
          </div>
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
