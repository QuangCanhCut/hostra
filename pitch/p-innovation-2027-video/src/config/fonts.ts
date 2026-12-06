import { loadFont as loadPlayfair } from '@remotion/google-fonts/PlayfairDisplay';
import { loadFont as loadBeVietnam } from '@remotion/google-fonts/BeVietnamPro';

const playfair = loadPlayfair('normal', {
  weights: ['600', '700'],
  subsets: ['vietnamese', 'latin'],
});

const beVietnam = loadBeVietnam('normal', {
  weights: ['400', '500', '600', '700'],
  subsets: ['vietnamese', 'latin'],
});

export const FONT_DISPLAY = playfair.fontFamily;
export const FONT_BODY = beVietnam.fontFamily;
