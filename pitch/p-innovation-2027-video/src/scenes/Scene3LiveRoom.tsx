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
import {
  SCENE_1_FRAMES,
  SCENE_2_FRAMES,
  TRANSITION_FRAMES,
} from '../config/timeline';
import { AI_REPLY_VOICE } from '../config/voiceMeta';
import { BrowserShowcase } from '../components/BrowserShowcase';
import { LivePulseBadge } from '../components/LivePulseBadge';
import {
  CheckCircleIcon,
  MessageSquareIcon,
  MicIcon,
  ShieldCheckIcon,
  VideoCameraIcon,
} from '../components/Icons';

const AI_REPLY_TEXT =
  'Chào Minh Anh! Mứt Mận Mường Lát ML-001 đã xác minh OCOP, túi 500g giá 118.000đ, bảo quản nơi khô ráo thoáng mát.';
const AI_REPLY_WORDS = AI_REPLY_TEXT.split(' ');

const BAR_HEIGHTS = [0.45, 0.85, 0.65, 1.0, 0.72, 0.92, 0.55] as const;

const SCENE_3_GLOBAL_START =
  SCENE_1_FRAMES + SCENE_2_FRAMES - 2 * TRANSITION_FRAMES;

export const Scene3LiveRoom: React.FC = () => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  const commentSentFrame = Math.round(RECORDINGS_META.s3.commentSentSec * fps); // ~252
  const verifyStartFrame = commentSentFrame + 6; // ~258
  const replyStartFrame = Math.max(
    verifyStartFrame + 24,
    AI_REPLY_VOICE.fromFrame - SCENE_3_GLOBAL_START,
  ); // 969 - 681 = 288
  const replyEndFrame = replyStartFrame + AI_REPLY_VOICE.durationFrames; // 288 + 243 = 531
  const lipsyncStartFrame = replyStartFrame + 95; // ~383

  const isAiSpeaking = frame >= replyStartFrame && frame <= replyEndFrame;

  const pipelineSteps = [
    {
      step: '01',
      title: 'Tiếp nhận & lọc bình luận',
      desc: 'Khách gửi câu hỏi vào hàng đợi phòng live',
      startFrame: 90,
      icon: MessageSquareIcon,
    },
    {
      step: '02',
      title: 'Kiểm chứng tri thức & OCOP',
      desc: 'Đối chiếu dữ liệu đã duyệt & hồ sơ ML-001',
      startFrame: verifyStartFrame,
      icon: ShieldCheckIcon,
    },
    {
      step: '03',
      title: 'Clone giọng nói (TTS)',
      desc: 'Tổng hợp lời thoại từ giọng được cấp phép',
      startFrame: replyStartFrame,
      icon: MicIcon,
    },
    {
      step: '04',
      title: 'Đồng bộ khẩu hình',
      desc: 'Fallback sang cảnh sản phẩm nếu render chậm',
      startFrame: lipsyncStartFrame,
      icon: VideoCameraIcon,
    },
  ] as const;

  const headerOpacity = interpolate(frame, [0, 18], [0, 1], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
  });
  const headerY = interpolate(frame, [0, 20], [-14, 0], {
    extrapolateLeft: 'clamp',
    extrapolateRight: 'clamp',
    easing: Easing.bezier(0.16, 1, 0.3, 1),
  });

  const pipelineTrackPct = interpolate(
    frame,
    [90, lipsyncStartFrame + 55],
    [8, 100],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );

  // Phase A: Verification pill inside presenter stage
  const verifyOverlayOpacity = interpolate(
    frame,
    [
      verifyStartFrame,
      verifyStartFrame + 10,
      replyStartFrame - 8,
      replyStartFrame + 4,
    ],
    [0, 1, 1, 0],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );

  // Phase B: AI Verified Answer Caption Bar synced to AI_REPLY_VOICE
  const replyOverlayOpacity = interpolate(
    frame,
    [replyStartFrame, replyStartFrame + 14],
    [0, 1],
    { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
  );
  const replyOverlayY = interpolate(
    frame,
    [replyStartFrame, replyStartFrame + 16],
    [14, 0],
    {
      extrapolateLeft: 'clamp',
      extrapolateRight: 'clamp',
      easing: Easing.bezier(0.16, 1, 0.3, 1),
    },
  );

  const visibleWordCount = Math.floor(
    interpolate(
      frame,
      [replyStartFrame + 6, replyEndFrame - 14],
      [2, AI_REPLY_WORDS.length],
      { extrapolateLeft: 'clamp', extrapolateRight: 'clamp' },
    ),
  );
  const visibleReplyText = AI_REPLY_WORDS.slice(0, visibleWordCount).join(' ');

  return (
    <AbsoluteFill
      style={{
        padding: '40px 72px 34px 72px',
        justifyContent: 'space-between',
        gap: 16,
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
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          <div
            style={{
              fontFamily: FONT_BODY,
              fontSize: 14,
              fontWeight: 700,
              letterSpacing: '0.12em',
              color: THEME.gold,
            }}
          >
            03 · PHÒNG LIVE RIÊNG TƯ &amp; TƯ VẤN TƯƠNG TÁC THẬT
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
            Khách bình luận —{' '}
            <span style={{ color: THEME.gold }}>AI kiểm chứng &amp; trả lời</span>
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

      {/* Center Interactive Live Room Recording */}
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
          videoSrc={RECORDINGS_META.s3.file}
          urlLabel="live.hostra.ai/live/ses-014"
          imageAspectRatio={1440 / 780}
          tiltDirection="center"
          maxWidth={1120}
          keyframes={[
            { frame: 0, scale: 1.0, focusX: 0.5, focusY: 0.5 },
            { frame: 180, scale: 1.02, focusX: 0.56, focusY: 0.52 },
            { frame: 320, scale: 1.02, focusX: 0.52, focusY: 0.48 },
            { frame: 558, scale: 1.0, focusX: 0.5, focusY: 0.5 },
          ]}
        >
          {/* Phase A: Verifying badge over bottom of presenter video pane */}
          {verifyOverlayOpacity > 0.02 ? (
            <div
              style={{
                position: 'absolute',
                left: '11.4%',
                top: '46.5%',
                width: '45.5%',
                display: 'flex',
                justifyContent: 'center',
                opacity: verifyOverlayOpacity,
                pointerEvents: 'none',
              }}
            >
              <div
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 9,
                  padding: '9px 18px',
                  borderRadius: 999,
                  backgroundColor: 'rgba(18, 15, 13, 0.92)',
                  border: `1.5px solid ${THEME.verifiedGreen}`,
                  boxShadow: '0 12px 30px rgba(0, 0, 0, 0.6)',
                  fontFamily: FONT_BODY,
                  fontSize: 13.5,
                  fontWeight: 700,
                  color: THEME.verifiedGreen,
                }}
              >
                <CheckCircleIcon size={17} color={THEME.verifiedGreen} />
                <span>
                  Đang kiểm chứng hồ sơ ML-001 · OCOP đã xác minh
                </span>
              </div>
            </div>
          ) : null}

          {/* Phase B: AI Verified Answer Caption + Equalizer synced to AI Linh voice */}
          {replyOverlayOpacity > 0.02 ? (
            <div
              style={{
                position: 'absolute',
                left: '11.4%',
                bottom: '42.2%',
                width: '45.5%',
                opacity: replyOverlayOpacity,
                transform: `translateY(${replyOverlayY}px)`,
                pointerEvents: 'none',
              }}
            >
              <div
                style={{
                  backgroundColor: 'rgba(18, 15, 13, 0.93)',
                  border: `1.5px solid ${THEME.gold}`,
                  borderRadius: 14,
                  padding: '11px 14px',
                  boxShadow:
                    '0 18px 40px rgba(0, 0, 0, 0.65), 0 0 24px rgba(230, 196, 133, 0.16)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 6,
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 8,
                    }}
                  >
                    {/* Animated Audio Waveform */}
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'flex-end',
                        gap: 2.5,
                        height: 15,
                      }}
                    >
                      {BAR_HEIGHTS.map((base, idx) => {
                        const wave = isAiSpeaking
                          ? 0.35 +
                            0.65 *
                              Math.abs(Math.sin(frame * 0.42 + idx * 0.9))
                          : 0.22;
                        const h = Math.max(3, Math.round(15 * base * wave));
                        return (
                          <span
                            key={idx}
                            style={{
                              width: 2.5,
                              height: h,
                              borderRadius: 99,
                              backgroundColor: THEME.gold,
                            }}
                          />
                        );
                      })}
                    </div>
                    <span
                      style={{
                        fontFamily: FONT_BODY,
                        fontSize: 11,
                        fontWeight: 700,
                        letterSpacing: '0.08em',
                        color: THEME.gold,
                      }}
                    >
                      AI PRESENTER LINH TRẢ LỜI · MINH ANH
                    </span>
                  </div>

                  <span
                    style={{
                      fontFamily: FONT_BODY,
                      fontSize: 10.5,
                      fontWeight: 600,
                      color: THEME.verifiedGreen,
                      backgroundColor: 'rgba(34, 197, 94, 0.14)',
                      border: '1px solid rgba(34, 197, 94, 0.4)',
                      borderRadius: 999,
                      padding: '2px 8px',
                    }}
                  >
                    Nguồn: ML-001 · Đã duyệt
                  </span>
                </div>

                <div
                  style={{
                    fontFamily: FONT_BODY,
                    fontSize: 13.5,
                    fontWeight: 500,
                    lineHeight: 1.42,
                    color: THEME.textPrimary,
                  }}
                >
                  “{visibleReplyText}”
                </div>
              </div>
            </div>
          ) : null}
        </BrowserShowcase>
      </div>

      {/* Bottom 4-Step Pipeline Dock */}
      <div
        style={{
          position: 'relative',
          backgroundColor: THEME.surface,
          border: `1.5px solid ${THEME.border}`,
          borderRadius: 20,
          padding: '16px 22px',
          display: 'flex',
          flexDirection: 'column',
          gap: 12,
        }}
      >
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
          {pipelineSteps.map((item, idx) => {
            const nextStart =
              idx < pipelineSteps.length - 1
                ? pipelineSteps[idx + 1].startFrame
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
                  padding: '13px 16px',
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
                    backgroundColor: isActive ? THEME.gold : THEME.goldSoft,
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
