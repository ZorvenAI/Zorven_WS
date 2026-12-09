// Launch Chromium with the scripted WAV as its fake microphone and run the page.
//
//   node drive.mjs out/script.wav 780 [port] [threshold]
//
// Uses the frontend's own Playwright install, so no new dependency.
import { createRequire } from 'node:module';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const require = createRequire(
  path.join(here, '..', 'ai-brand-automator-frontend', 'package.json'),
);
const { chromium } = require('@playwright/test');

const [wav, seconds, port = '8765', threshold = '0.02'] = process.argv.slice(2);
const browser = await chromium.launch({
  args: [
    '--use-fake-device-for-media-stream',
    '--use-fake-ui-for-media-stream',
    `--use-file-for-fake-audio-capture=${path.resolve(wav)}`,
    '--autoplay-policy=no-user-gesture-required',
  ],
});
const page = await browser.newPage();
page.on('console', (m) => console.log('[page]', m.text()));
await page.goto(`http://localhost:${port}/`);
const result = await page.evaluate(
  ([s, t]) => window.runSpike(s, t),
  [Number(seconds), Number(threshold)],
);
console.log('page result', result);
await browser.close();
