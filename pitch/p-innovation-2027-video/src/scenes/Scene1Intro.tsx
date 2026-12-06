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
  AlertOctagonIcon,
  ClockIcon,
  LayersIcon,
} from '../components/Icons';

const PAIN_POINTS = [
  {
    id: 'schedule',
    icon: ClockIcon,
    title: 'Phụ thuộc lịch & kỹ năng MC',
    desc: 'Khó giữ nhịp phát sóng đều đặn cho các đợt giới thiệu đặc sản theo mùa vụ.',
  },
  {
    id: 'cost',
    icon: LayersIcon,
    title: 'Chi phí vận hành liên tục',
    desc: 'Tốn nguồn lực chuẩn bị kịch bản, dẫn sóng và theo dõi bình luận lặp đi lặp lại.',
  },
  {
    id: 'accuracy',
    icon: AlertOctagonIcon,
    title: 'Rủi ro sai lệch thông tin',
    desc: 'Dễ nhầm giá bán, nguồn gốc hoặc chứng nhận OCOP khi tư vấn liên tục.',
  },
] as const;

export const Scene1Intro: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  // Beat 1 (0..135): Problem framing
  const beat1Opacity = interpolate(frame, [0, 14, 120, 140], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const beat1TranslateY = interpolate(frame, [120, 140], [0, -18], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.4, 0, 0.2, 1),
  });

  const headlineIn = spring({
    frame,
    fps,
    config: { damping: 20, stiffness: 110 },
  });
  const headlineY = interpolate(headlineIn, [0, 1], [28, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  // Beat 2 (130..279): HOSTRA AI Brand Reveal
  const beat2Local = Math.max(0, frame - 132);
  const beat2Opacity = interpolate(frame, [132, 152], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const brandTitleSpring = spring({
    frame: Math.max(0, beat2Local - 10),
    fps,
    config: { damping: 18, stiffness: 120 },
  });
  const brandTitleY = interpolate(brandTitleSpring, [0, 1], [24, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const subtitleOpacity = interpolate(beat2Local, [22, 42], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill
      style={{
        padding: '72px 96px',
        justifyContent: 'center',
        alignItems: 'center',
      }}
    >
      {/* Beat 1: Practical Pain Points */}
      <AbsoluteFill
        style={{
          padding: '84px 104px',
          justifyContent: 'center',
          opacity: beat1Opacity,
          transform: `translateY(${beat1TranslateY}px)`,
        }}
      >
        <div
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 10,
            alignSelf: 'flex-start',
            padding: '8px 18px',
            borderRadius: 999,
            backgroundColor: THEME.goldSoft,
            border: `1px solid ${THEME.borderStrong}`,
            fontFamily: FONT_BODY,
            fontSize: 15,
            fontWeight: 600,
            letterSpacing: '0.12em',
            color: THEME.gold,
            marginBottom: 24,
          }}
        >
          BÀI TOÁN LIVESTREAM ĐẶC SẢN &amp; OCOP
        </div>

        <h1
          style={{
            fontFamily: FONT_DISPLAY,
            fontSize: 64,
            lineHeight: 1.14,
            fontWeight: 700,
            color: THEME.textPrimary,
            margin: '0 0 46px 0',
            maxWidth: 1260,
            transform: `translateY(${headlineY}px)`,
          }}
        >
          Duy trì phiên live đều đặn{' '}
          <span style={{ color: THEME.gold }}>
            và tư vấn chuẩn xác
          </span>{' '}
          không hề dễ dàng
        </h1>

        <div
          style={{
            display: 'grid',
            gridTemplateColumns: 'repeat(3, 1fr)',
            gap: 28,
            width: '100%',
          }}
        >
          {PAIN_POINTS.map((item, idx) => {
            const cardDelay = 18 + idx * 14;
            const cardFrame = Math.max(0, frame - cardDelay);
            const cardSpring = spring({
              frame: cardFrame,
              fps,
              config: { damping: 20, stiffness: 120 },
            });
            const cardOpacity = interpolate(cardFrame, [0, 12], [0, 1], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const cardY = interpolate(cardSpring, [0, 1], [32, 0], {
              extrapolateLeft: 'clamp',
              extrapolateRight: 'clamp',
            });
            const Icon = item.icon;

            return (
              <div
                key={item.id}
                style={{
                  backgroundColor: THEME.surface,
                  border: `1.5px solid ${THEME.border}`,
                  borderTop: `3px solid ${THEME.gold}`,
                  borderRadius: 20,
                  padding: '32px 30px',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 16,
                  opacity: cardOpacity,
                  transform: `translateY(${cardY}px)`,
                  boxShadow: '0 22px 48px rgba(0, 0, 0, 0.35)',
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
                    fontSize: 25,
                    fontWeight: 700,
                    lineHeight: 1.3,
                    color: THEME.textPrimary,
                  }}
                >
                  {item.title}
                </div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 20,
                    fontWeight: 400,
                    lineHeight: 1.5,
                    color: THEME.textSecondary,
                  }}
                >
                  {item.desc}
                </div>
              </div>
            );
          })}
        </div>
      </AbsoluteFill>

      {/* Beat 2: HOSTRA AI Brand Reveal */}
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
            maxWidth: 1180,
          }}
        >
          <LogoCard width={330} delayFrames={134} />

          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 18,
              marginTop: 34,
              marginBottom: 18,
              transform: `translateY(${brandTitleY}px)`,
            }}
          >
            <span
              style={{
                fontFamily: FONT_DISPLAY,
                fontSize: 74,
                fontWeight: 700,
                letterSpacing: '0.03em',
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
              fontSize: 30,
              fontWeight: 500,
              lineHeight: 1.48,
              color: THEME.textSecondary,
              margin: '0 0 28px 0',
              opacity: subtitleOpacity,
            }}
          >
            Nền tảng AI Livestream có kiểm chứng — kết hợp tư liệu người thật
            được cấp phép và quy trình giám sát chủ động cho sản phẩm OCOP.
          </p>

          <div
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 10,
              padding: '10px 22px',
              borderRadius: 999,
              backgroundColor: THEME.surface,
              border: `1px solid ${THEME.borderStrong}`,
              fontFamily: FONT_BODY,
              fontSize: 16,
              fontWeight: 600,
              letterSpacing: '0.14em',
              color: THEME.gold,
              opacity: subtitleOpacity,
            }}
          >
            P-INNOVATION 2027
          </div>
        </div>
      </AbsoluteFill>
    </AbsoluteFill>
  );
};
