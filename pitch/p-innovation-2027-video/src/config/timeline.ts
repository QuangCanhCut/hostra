export const VIDEO_WIDTH = 1920;
export const VIDEO_HEIGHT = 1080;
export const FPS = 30;

export const AUDIO_DURATION_SEC = 61.6722;
export const TOTAL_DURATION_IN_FRAMES = Math.ceil(AUDIO_DURATION_SEC * FPS);

export const TRANSITION_FRAMES = 18;

export const SCENE_1_FRAMES = 279; // 0.0s – 9.0s
export const SCENE_2_FRAMES = 438; // 8.7s – 23.0s
export const SCENE_3_FRAMES = 558; // 22.7s – 41.0s
export const SCENE_4_FRAMES = 378; // 40.7s – 53.0s
export const SCENE_5_FRAMES = 270; // 52.7s – 61.67s

const COMPUTED_TOTAL =
  SCENE_1_FRAMES +
  SCENE_2_FRAMES +
  SCENE_3_FRAMES +
  SCENE_4_FRAMES +
  SCENE_5_FRAMES -
  4 * TRANSITION_FRAMES;

if (COMPUTED_TOTAL !== TOTAL_DURATION_IN_FRAMES) {
  throw new Error(
    `Timeline mismatch: expected ${TOTAL_DURATION_IN_FRAMES}, got ${COMPUTED_TOTAL}`,
  );
}
