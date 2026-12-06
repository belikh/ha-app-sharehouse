import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const vendorDir = resolve(__dirname, '../src/styles/vendor');
const BASE_URL = 'https://github.com/belikh/design/releases/latest/download';
const FILES = ['jupiter.css', 'jupiter-tailwind.css'];

mkdirSync(vendorDir, { recursive: true });

for (const file of FILES) {
  const dest = resolve(vendorDir, file);
  const url = `${BASE_URL}/${file}`;
  try {
    const res = await fetch(url, { redirect: 'follow' });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status} fetching ${url}`);
    }
    const text = await res.text();
    writeFileSync(dest, text, 'utf8');
    console.log(`Fetched ${file} (${text.length} bytes)`);
  } catch (err) {
    if (existsSync(dest)) {
      console.warn(`Warning: failed to fetch ${file}, using existing cached copy (${String(err)})`);
    } else {
      throw err;
    }
  }
}
