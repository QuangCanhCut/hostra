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
import { CheckCircleIcon, ShieldCheckIcon } from '../components/Icons';

export const Scene2Preparation: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const switchedFrame = Math.round(RECORDINGS_META.s2.switchedToProductsSec * fps);
  const ocopStepFrame = Math.round(RECORDINGS_META.s2.enteredOcopStepSec * fps);

  const inPresentersPhase = frame < switchedFrame;
  const inOcopPhase = frame >= switchedFrame;

  const copyX = interpolate(frame, [0, 20], [-24, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const phase1Opacity = interpolate(
    frame,
    [0, 14, switchedFrame - 12, switchedFrame + 6],
    [0, 1, 1, 0],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );

  const phase2Opacity = interpolate(
    frame,
    [switchedFrame - 6, switchedFrame + 14],
    [0, 1],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );

  const currentUrl =
    frame < switchedFrame
      ? 'studio.hostra.ai/presenters'
      : 'studio.hostra.ai/products/new';

  return (
    <AbsoluteFill
      style={{
        padding: '60px 76px',
        flexDirection: 'row',
        alignItems: 'center',
        gap: 44,
      }}
    >
      {/* Left Narrative Column */}
      <div
        style={{
          position: 'relative',
          width: '36%',
          height: 540,
          transform: `translateX(${copyX}px)`,
        }}
      >
        {/* Phase A: AI Presenter Rights */}
        <div
          style={{
            position: 'absolute',
            inset: 0,
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'center',
            gap: 20,
            opacity: phase1Opacity,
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
            01 · CHUẨN BỊ NGƯỜI DẪN &amp; QUYỀN
          </div>

          <h2
            style={{
              fontFamily: FONT_DISPLAY,
              fontSize: 46,
              lineHeight: 1.15,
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
              fontSize: 21,
              lineHeight: 1.5,
              color: THEME.textSecondary,
              margin: 0,
            }}
          >
            Lọc nhanh người dẫn đã duyệt QC, tách biệt rạch ròi với hồ sơ đang
            chờ chủ thể xác nhận qua Cổng quyền độc lập.
          </p>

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
                backgroundColor: THEME.surfaceElevated,
                border: `1.5px solid ${
                  inPresentersPhase && frame >= 30 && frame < 110
                    ? THEME.verifiedGreen
                    : THEME.border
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
                    color: THEME.verifiedGreen,
                  }}
                >
                  Đã duyệt · Quyền hợp lệ
                </div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 15,
                    color: THEME.textSecondary,
                    marginTop: 3,
                  }}
                >
                  Người dẫn đạt QC &amp; có quyền sử dụng hợp lệ mới được phát.
                </div>
              </div>
            </div>

            <div
              style={{
                backgroundColor: THEME.surface,
                border: `1.5px solid ${
                  inPresentersPhase && frame >= 110
                    ? THEME.warningAmber
                    : THEME.border
                }`,
                borderRadius: 15,
                padding: '15px 18px',
                display: 'flex',
                alignItems: 'flex-start',
                gap: 12,
              }}
            >
              <ShieldCheckIcon size={21} color={THEME.warningAmber} />
              <div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 17,
                    fontWeight: 700,
                    color: THEME.warningAmber,
                  }}
                >
                  Chờ chủ thể xác nhận · Cổng quyền
                </div>
                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 15,
                    color: THEME.textSecondary,
                    marginTop: 3,
                  }}
                >
                  Chủ thể tự đồng ý hoặc thu hồi quyền bất cứ lúc nào.
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* Phase B: Products & OCOP Wizard */}
        <div
          style={{
            position: 'absolute',
            inset: 0,
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'center',
            gap: 20,
            opacity: phase2Opacity,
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
            02 · HỒ SƠ SẢN PHẨM &amp; OCOP
          </div>

          <h2
            style={{
              fontFamily: FONT_DISPLAY,
              fontSize: 46,
              lineHeight: 1.15,
              fontWeight: 700,
              color: THEME.textPrimary,
              margin: 0,
            }}
          >
            Nhập &amp; kiểm chứng{' '}
            <span style={{ color: THEME.gold }}>từng bước rõ ràng</span>
          </h2>

          <p
            style={{
              fontFamily: FONT_BODY,
              fontSize: 21,
              lineHeight: 1.5,
              color: THEME.textSecondary,
              margin: 0,
            }}
          >
            Điền thông tin SKU thực phẩm đóng gói, mã quyết định OCOP và tài
            liệu chứng minh qua quy trình 4 bước.
          </p>

          <div
            style={{
              backgroundColor:
                inOcopPhase && frame >= ocopStepFrame
                  ? THEME.warningAmberSoft
                  : THEME.surface,
              border: `1.5px solid ${
                inOcopPhase && frame >= ocopStepFrame
                  ? THEME.warningAmber
                  : THEME.borderStrong
              }`,
              borderRadius: 16,
              padding: '18px 20px',
            }}
          >
            <div
              style={{
                fontFamily: FONT_BODY,
                fontSize: 13,
                fontWeight: 700,
                letterSpacing: '0.08em',
                color: THEME.warningAmber,
                marginBottom: 6,
              }}
            >
              NGUYÊN TẮC KIỂM CHỨNG OCOP
            </div>
            <div
              style={{
                fontFamily: FONT_BODY,
                fontSize: 19,
                fontWeight: 600,
                lineHeight: 1.42,
                color: THEME.textPrimary,
              }}
            >
              “Tải tài liệu không tự tạo trạng thái OCOP đã xác minh.”
            </div>
          </div>
        </div>
      </div>

      {/* Right Interactive Browser Recording */}
      <div style={{ width: '64%' }}>
        <BrowserShowcase
          videoSrc={RECORDINGS_META.s2.file}
          urlLabel={currentUrl}
          imageAspectRatio={1440 / 780}
          tiltDirection="left"
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 180, scale: 1.03, focusX: 0.54, focusY: 0.45 },
            { frame: 330, scale: 1.02, focusX: 0.52, focusY: 0.52 },
            { frame: 438, scale: 1.0, focusX: 0.5, focusY: 0.5 },
          ]}
        />
      </div>
    </AbsoluteFill>
  );
};
