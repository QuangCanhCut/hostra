import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const wavPath = path.resolve(__dirname, '../public/audio/sound.wav');
const buf = fs.readFileSync(wavPath);

if (buf.toString('ascii', 0, 4) !== 'RIFF' || buf.toString('ascii', 8, 12) !== 'WAVE') {
  throw new Error(`Invalid WAV file: ${wavPath}`);
}

let offset = 12;
let sampleRate = 0;
let channels = 0;
let bitsPerSample = 0;
let dataBytes = 0;

while (offset + 8 <= buf.length) {
  const chunkId = buf.toString('ascii', offset, offset + 4);
  const chunkSize = buf.readUInt32LE(offset + 4);
  const chunkDataOffset = offset + 8;

  if (chunkId === 'fmt ') {
    channels = buf.readUInt16LE(chunkDataOffset + 2);
    sampleRate = buf.readUInt32LE(chunkDataOffset + 4);
    bitsPerSample = buf.readUInt16LE(chunkDataOffset + 14);
  } else if (chunkId === 'data') {
    dataBytes = chunkSize;
  }

  offset = chunkDataOffset + chunkSize + (chunkSize % 2);
}

if (!sampleRate || !channels || !bitsPerSample || !dataBytes) {
  throw new Error('Could not parse WAV fmt/data chunks');
}

const bytesPerSample = bitsPerSample / 8;
const totalSamples = dataBytes / (channels * bytesPerSample);
const durationSec = totalSamples / sampleRate;
const fps = 30;
const durationInFrames = Math.ceil(durationSec * fps);

console.log(
  JSON.stringify(
    {
      file: 'public/audio/sound.wav',
      channels,
      sampleRate,
      bitsPerSample,
      totalSamples,
      durationSec: Number(durationSec.toFixed(4)),
      fps,
      durationInFrames,
    },
    null,
    2,
  ),
);
