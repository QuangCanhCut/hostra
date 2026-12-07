import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const videoRoot = path.resolve(__dirname, '..');
const audioDir = path.resolve(videoRoot, 'public/audio');
const tmpDir = path.resolve(videoRoot, '.tmp-tts');
const metaPath = path.resolve(videoRoot, 'src/config/voiceMeta.ts');

const FPS = 30;

const TRACK_SPECS = [
  {
    id: 's1',
    file: 'audio/vo-s1.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+16%',
    pitch: '+0Hz',
    fromFrame: 12,
    maxSec: 8.1,
    volume: 1.0,
    text: 'Duy trì livestream đặc sản dễ thiếu nhân sự và sai thông tin. Hốt-tra AI giúp livestream có kiểm chứng từ tư liệu người thật.',
  },
  {
    id: 's2a',
    file: 'audio/vo-s2a-presenter.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+14%',
    pitch: '+0Hz',
    fromFrame: 279,
    maxSec: 5.7,
    volume: 1.0,
    text: 'Trước khi lên sóng, chủ thể tự xác nhận quyền hình ảnh và giọng nói độc lập qua Cổng quyền.',
  },
  {
    id: 's2b',
    file: 'audio/vo-s2b-ocop.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+15%',
    pitch: '+0Hz',
    fromFrame: 462,
    maxSec: 6.9,
    volume: 1.0,
    text: 'Hồ sơ sản phẩm qua bốn bước kiểm chứng rõ ràng, tải tài liệu không tự tạo trạng thái ô cốp đã xác minh.',
  },
  {
    id: 's3-intro',
    file: 'audio/vo-s3-narrator.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+15%',
    pitch: '+0Hz',
    fromFrame: 699,
    maxSec: 7.4,
    volume: 1.0,
    text: 'Trong phòng live riêng tư, khi khách hàng đặt câu hỏi, hệ thống tự động lọc bình luận và đối chiếu tri thức ô cốp đã duyệt.',
  },
  {
    id: 's3-ai-reply',
    file: 'audio/vo-s3-ai-reply.mp3',
    role: 'ai-presenter',
    voice: 'vi-VN-HoaiMyNeural',
    rate: '+20%',
    pitch: '+2Hz',
    fromFrame: 969,
    maxSec: 8.2,
    volume: 1.0,
    text: 'Chào Minh Anh! Mứt Mận Mường Lát ML 001 đã xác minh ô cốp, túi 500 gam giá 118 nghìn đồng, bảo quản nơi khô ráo thoáng mát.',
  },
  {
    id: 's4',
    file: 'audio/vo-s4-control.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+16%',
    pitch: '+0Hz',
    fromFrame: 1242,
    maxSec: 11.0,
    volume: 1.0,
    text: 'Tại phòng điều khiển, chủ shop luôn giám sát trực tiếp: ưu tiên câu hỏi, tạm dừng AI không ngắt sóng, chuyển sản phẩm an toàn và nắm trọn phiên trên một màn hình.',
  },
  {
    id: 's5',
    file: 'audio/vo-s5-closing.mp3',
    role: 'narrator',
    voice: 'vi-VN-NamMinhNeural',
    rate: '+16%',
    pitch: '+0Hz',
    fromFrame: 1587,
    maxSec: 7.6,
    volume: 1.0,
    text: 'Người thật được cấp phép, tư vấn chuẩn xác và toàn quyền kiểm soát. Hốt-tra AI — giải pháp livestream cho đặc sản và ô cốp.',
  },
];

function findCompositorBinary(name) {
  const candidates = [
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-win32-x64-msvc',
      `${name}.exe`,
    ),
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-linux-x64-gnu',
      name,
    ),
    path.join(
      videoRoot,
      'node_modules/@remotion/compositor-darwin-arm64',
      name,
    ),
  ];
  for (const c of candidates) {
    if (fs.existsSync(c)) return c;
  }
  return name;
}

function measureAudioSec(ffprobeBin, filePath) {
  const res = spawnSync(
    ffprobeBin,
    [
      '-v',
      'error',
      '-show_entries',
      'format=duration',
      '-of',
      'default=noprint_wrappers=1:nokey=1',
      filePath,
    ],
    { encoding: 'utf8' },
  );
  if (res.status !== 0) {
    throw new Error(
      `ffprobe failed for ${filePath} (status=${res.status}): ${res.stderr}`,
    );
  }
  const sec = Number.parseFloat(res.stdout.trim());
  if (!Number.isFinite(sec) || sec <= 0) {
    throw new Error(
      `Invalid duration from ffprobe for ${filePath}: ${res.stdout}`,
    );
  }
  return sec;
}

function normalizeAudio(ffmpegBin, srcPath, destPath) {
  const res = spawnSync(
    ffmpegBin,
    ['-y', '-i', srcPath, '-ar', '44100', '-ac', '1', '-b:a', '128k', destPath],
    { encoding: 'utf8' },
  );
  if (res.status !== 0) {
    throw new Error(
      `ffmpeg failed normalizing ${srcPath} (status=${res.status}): ${res.stderr}`,
    );
  }
}

function synthesizeTrack(spec, rawDir) {
  const outMp3 = path.join(rawDir, `${spec.id}.mp3`);
  for (let attempt = 1; attempt <= 3; attempt++) {
    const res = spawnSync(
      'python',
      [
        '-m',
        'edge_tts',
        '--voice',
        spec.voice,
        `--rate=${spec.rate}`,
        `--pitch=${spec.pitch}`,
        '--text',
        spec.text,
        '--write-media',
        outMp3,
      ],
      { encoding: 'utf8' },
    );
    if (res.status === 0 && fs.existsSync(outMp3)) {
      return outMp3;
    }
    if (attempt === 3) {
      throw new Error(
        `python -m edge_tts failed for ${spec.id} (status=${res.status}): ${res.stderr}\n${res.stdout}`,
      );
    }
  }
  return outMp3;
}

function main() {
  const ffmpegBin = findCompositorBinary('ffmpeg');
  const ffprobeBin = findCompositorBinary('ffprobe');

  fs.rmSync(tmpDir, { recursive: true, force: true });
  fs.mkdirSync(tmpDir, { recursive: true });
  fs.mkdirSync(audioDir, { recursive: true });

  const onlyArg = process.argv.find((a) => a.startsWith('--only='));
  const onlySet = onlyArg
    ? new Set(onlyArg.replace('--only=', '').split(',').filter(Boolean))
    : null;

  const results = [];
  const warnings = [];
  try {
    for (const spec of TRACK_SPECS) {
      const destFile = path.join(videoRoot, 'public', spec.file);
      if (!onlySet || onlySet.has(spec.id) || !fs.existsSync(destFile)) {
        const rawFile = synthesizeTrack(spec, tmpDir);
        normalizeAudio(ffmpegBin, rawFile, destFile);
      }
      const durationSec = measureAudioSec(ffprobeBin, destFile);
      const durationFrames = Math.ceil(durationSec * FPS);

      if (durationSec > spec.maxSec) {
        warnings.push(
          `Track ${spec.id} (${spec.file}) is ${durationSec.toFixed(2)}s > max ${spec.maxSec}s`,
        );
      }

      const item = {
        id: spec.id,
        file: spec.file,
        role: spec.role,
        voice: spec.voice,
        fromFrame: spec.fromFrame,
        durationSec: Number(durationSec.toFixed(3)),
        durationFrames,
        endFrame: spec.fromFrame + durationFrames,
        volume: spec.volume,
      };
      results.push(item);
      console.log(
        `[OK] ${item.id.padEnd(12)} ${item.voice.padEnd(20)} ${item.durationSec.toFixed(2)}s / max ${spec.maxSec}s (${item.fromFrame}..${item.endFrame})`,
      );
    }

    if (warnings.length > 0) {
      throw new Error(`Duration limits exceeded:\n${warnings.join('\n')}`);
    }

    for (let i = 1; i < results.length; i++) {
      const prev = results[i - 1];
      const cur = results[i];
      if (prev.endFrame >= cur.fromFrame) {
        throw new Error(
          `Overlap detected: ${prev.id} ends at frame ${prev.endFrame} >= ${cur.id} starts at ${cur.fromFrame}`,
        );
      }
    }

    const aiReply = results.find((r) => r.id === 's3-ai-reply');
    if (!aiReply) {
      throw new Error('Missing s3-ai-reply track');
    }

    const tsContent =
      `// Auto-generated by scripts/generate-voiceover.mjs\n` +
      `export const VOICE_TRACKS = ${JSON.stringify(results, null, 2)} as const;\n\n` +
      `export const AI_REPLY_VOICE = ${JSON.stringify(aiReply, null, 2)} as const;\n`;
    fs.writeFileSync(metaPath, tsContent, 'utf8');
    console.log('Wrote voice metadata to', metaPath);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

main();
