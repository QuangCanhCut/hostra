import React from 'react';
import {
  AbsoluteFill,
  Easing,
  interpolate,
  Sequence,
  useCurrentFrame,
} from 'remotion';
import { FONT_BODY, FONT_DISPLAY } from '../config/fonts';
import { THEME } from '../config/theme';
import { BrowserShowcase } from '../components/BrowserShowcase';
import { CheckCircleIcon, ShieldCheckIcon } from '../components/Icons';

const PartPresenters: React.FC = () => {
  const frame = useCurrentFrame();

  const copyOpacity = interpolate(frame, [0, 16, 204, 224], [0, 1, 1, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const copyX = interpolate(frame, [0, 20], [-26, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const badge1Opacity = interpolate(frame, [26, 42], [0.35, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const badge2Opacity = interpolate(frame, [105, 122], [0.35, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });

  return (
    <AbsoluteFill
      style={{
        padding: '64px 80px',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 48,
      }}
    >
      {/* Left Narrative Column */}
      <div
        style={{
          width: '37%',
          display: 'flex',
          flexDirection: 'column',
          gap: 22,
          opacity: copyOpacity,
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
          01 · CHUẨN BỊ NGƯỜI DẪN &amp; QUYỀN
        </div>

        <h2
          style={{
            fontFamily: FONT_DISPLAY,
            fontSize: 48,
            lineHeight: 1.16,
            fontWeight: 700,
            color: THEME.textPrimary,
            margin: 0,
          }}
        >
          Tư liệu người thật,{' '}
          <span style={{ color: THEME.gold }}>cấp phép minh bạch</span>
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
          Không dùng avatar 3D ảo. Quyền hình ảnh &amp; giọng nói do chủ thể xác
          nhận độc lập trước khi đưa vào phiên live.
        </p>

        {/* Two status callout cards synced with spotlights */}
        <div
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 14,
            marginTop: 8,
          }}
        >
          <div
            style={{
              backgroundColor: THEME.surface,
              border: `1.5px solid ${
                frame >= 26 && frame < 110
                  ? THEME.verifiedGreen
                  : THEME.border
              }`,
              borderRadius: 16,
              padding: '16px 20px',
              opacity: badge1Opacity,
              display: 'flex',
              alignItems: 'flex-start',
              gap: 14,
            }}
          >
            <CheckCircleIcon size={22} color={THEME.verifiedGreen} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 18,
                  fontWeight: 700,
                  color: THEME.verifiedGreen,
                }}
              >
                Đã duyệt · Quyền hợp lệ
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 16,
                  color: THEME.textSecondary,
                  marginTop: 4,
                }}
              >
                Gói clip của người dẫn Linh đã qua QC và sẵn sàng lên sóng.
              </div>
            </div>
          </div>

          <div
            style={{
              backgroundColor: THEME.surface,
              border: `1.5px solid ${
                frame >= 105 ? THEME.warningAmber : THEME.border
              }`,
              borderRadius: 16,
              padding: '16px 20px',
              opacity: badge2Opacity,
              display: 'flex',
              alignItems: 'flex-start',
              gap: 14,
            }}
          >
            <ShieldCheckIcon size={22} color={THEME.warningAmber} />
            <div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 18,
                  fontWeight: 700,
                  color: THEME.warningAmber,
                }}
              >
                Chờ chủ thể xác nhận · Cổng quyền
              </div>
              <div
                style={{
                  fontFamily: FONT_BODY,
                  fontSize: 16,
                  color: THEME.textSecondary,
                  marginTop: 4,
                }}
              >
                Chủ thể có quyền từ chối hoặc thu hồi bất cứ lúc nào.
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Right Browser Showcase */}
      <div
        style={{
          width: '63%',
          opacity: interpolate(frame, [202, 224], [1, 0], {
            extrapolateLeft: 'clamp',
            extrapolateRight: 'clamp',
          }),
        }}
      >
        <BrowserShowcase
          imageSrc="assets/02-presenters.png"
          urlLabel="studio.hostra.ai/presenters"
          imageAspectRatio={2756 / 1474}
          tiltDirection="left"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 36, scale: 1.28, focusX: 0.22, focusY: 0.72 },
            { frame: 105, scale: 1.28, focusX: 0.22, focusY: 0.72 },
            { frame: 140, scale: 1.32, focusX: 0.82, focusY: 0.76 },
            { frame: 220, scale: 1.26, focusX: 0.78, focusY: 0.72 },
          ]}
          spotlights={[
            {
              id: 'linh-valid',
              startFrame: 22,
              endFrame: 112,
              leftPct: 7.2,
              topPct: 77.2,
              widthPct: 16.2,
              heightPct: 5.5,
              label: 'Đã duyệt · Quyền hợp lệ',
              color: 'green',
            },
            {
              id: 'an-pending',
              startFrame: 112,
              endFrame: 215,
              leftPct: 69.2,
              topPct: 77.2,
              widthPct: 28.5,
              heightPct: 18.2,
              label: 'Chủ thể xác nhận độc lập',
              color: 'amber',
            },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};

const PartProductOcop: React.FC = () => {
  const frame = useCurrentFrame();

  const opacity = interpolate(frame, [0, 18], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const copyX = interpolate(frame, [0, 22], [-24, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  return (
    <AbsoluteFill
      style={{
        padding: '64px 80px',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 48,
        opacity,
      }}
    >
      {/* Left Narrative Column */}
      <div
        style={{
          width: '37%',
          display: 'flex',
          flexDirection: 'column',
          gap: 22,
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
          02 · HỒ SƠ SẢN PHẨM &amp; OCOP
        </div>

        <h2
          style={{
            fontFamily: FONT_DISPLAY,
            fontSize: 48,
            lineHeight: 1.16,
            fontWeight: 700,
            color: THEME.textPrimary,
            margin: 0,
          }}
        >
          Chuẩn hóa dữ liệu{' '}
          <span style={{ color: THEME.gold }}>trước khi lên sóng</span>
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
          Quy trình 4 bước từ thông tin SKU thực phẩm đóng gói đến tài liệu
          OCOP, chứng từ nguồn gốc và kiểm tra hợp lệ.
        </p>

        <div
          style={{
            backgroundColor: THEME.warningAmberSoft,
            border: `1.5px solid ${THEME.warningAmber}`,
            borderRadius: 16,
            padding: '20px 22px',
          }}
        >
          <div
            style={{
              fontFamily: FONT_BODY,
              fontSize: 14,
              fontWeight: 700,
              letterSpacing: '0.08em',
              color: THEME.warningAmber,
              marginBottom: 8,
            }}
          >
            NGUYÊN TẮC KIỂM CHỨNG OCOP
          </div>
          <div
            style={{
              fontFamily: FONT_BODY,
              fontSize: 19,
              fontWeight: 600,
              lineHeight: 1.45,
              color: THEME.textPrimary,
            }}
          >
            “Tải tài liệu không tự tạo trạng thái OCOP đã xác minh.”
          </div>
        </div>
      </div>

      {/* Right Browser Showcase */}
      <div style={{ width: '63%' }}>
        <BrowserShowcase
          imageSrc="assets/03-product-ocop.png"
          urlLabel="studio.hostra.ai/products/new"
          imageAspectRatio={2786 / 1480}
          tiltDirection="left"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.42 },
            { frame: 75, scale: 1.18, focusX: 0.22, focusY: 0.24 },
            { frame: 155, scale: 1.06, focusX: 0.5, focusY: 0.54 },
            { frame: 228, scale: 1.04, focusX: 0.5, focusY: 0.5 },
          ]}
          spotlights={[
            {
              id: 'ocop-rule',
              startFrame: 12,
              endFrame: 125,
              leftPct: 5.8,
              topPct: 13.5,
              widthPct: 58,
              heightPct: 18,
              label: '4 bước kiểm chứng · Không tự gắn nhãn OCOP',
              labelPosition: 'bottom',
              color: 'amber',
            },
            {
              id: 'sku-fields',
              startFrame: 105,
              endFrame: 224,
              leftPct: 5.8,
              topPct: 35.5,
              widthPct: 92,
              heightPct: 41.5,
              label: 'Hồ sơ SKU ML-006 · Hạt mắc ca sấy nứt vỏ',
              color: 'gold',
            },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};

export const Scene2Preparation: React.FC = () => {
  return (
    <AbsoluteFill>
      <Sequence from={0} durationInFrames={225}>
        <PartPresenters />
      </Sequence>
      <Sequence from={210} durationInFrames={228}>
        <PartProductOcop />
      </Sequence>
    </AbsoluteFill>
  );
};
