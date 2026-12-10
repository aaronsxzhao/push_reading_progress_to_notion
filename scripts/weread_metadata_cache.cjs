// Actions caches are readable by pull-request workflows. Only an authenticated,
// encrypted archive leaves this runner, including the names of its entries.
const fs = require('node:fs');
const path = require('node:path');
const { createCipheriv, createDecipheriv, createHmac, randomBytes } = require('node:crypto');
const { brotliCompressSync, brotliDecompressSync, constants } = require('node:zlib');

const filename = /^(?:book|chapters)-[0-9a-f]{64}\.json$/;
const nonceLength = 12;
const tagLength = 16;

function pack(directory, archive, key) {
  if (!fs.existsSync(directory)) return;
  const files = fs.readdirSync(directory, { withFileTypes: true });
  const entries = files.filter(file => file.isFile() && filename.test(file.name))
    .map(file => [file.name, fs.readFileSync(path.join(directory, file.name), 'utf8')]);
  if (!entries.length) return;

  const nonce = randomBytes(nonceLength);
  const cipher = createCipheriv('aes-256-gcm', key, nonce, { authTagLength: tagLength });
  const compressed = brotliCompressSync(Buffer.from(JSON.stringify(entries)), {
    params: { [constants.BROTLI_PARAM_QUALITY]: 4 },
  });
  const encrypted = Buffer.concat([cipher.update(compressed), cipher.final()]);
  fs.writeFileSync(archive, Buffer.concat([nonce, cipher.getAuthTag(), encrypted]), { mode: 0o600 });
  console.log(`Prepared encrypted cache for ${entries.length} book metadata files`);
}

function unpack(directory, archive, key) {
  if (!fs.existsSync(archive)) return;
  const payload = fs.readFileSync(archive);
  const decipher = createDecipheriv('aes-256-gcm', key, payload.subarray(0, nonceLength), { authTagLength: tagLength });
  decipher.setAuthTag(payload.subarray(nonceLength, nonceLength + tagLength));
  const compressed = Buffer.concat([decipher.update(payload.subarray(nonceLength + tagLength)), decipher.final()]);
  const entries = JSON.parse(brotliDecompressSync(compressed, { maxOutputLength: 32 * 1024 * 1024 }).toString());
  if (!Array.isArray(entries) || entries.some(entry => !Array.isArray(entry) ||
      !filename.test(entry[0]) || typeof entry[1] !== 'string')) throw new Error('Invalid cache');
  fs.mkdirSync(directory, { recursive: true });
  for (const [name, contents] of entries) fs.writeFileSync(path.join(directory, name), contents, { mode: 0o600 });
  console.log(`Restored ${entries.length} encrypted book metadata files`);
}

const directory = process.env.WEREAD_CHAPTER_CACHE_DIR;
const archive = process.env.WEREAD_METADATA_ARCHIVE;
const apiKey = process.env.WEREAD_API_KEY;
if (directory && archive && apiKey) {
  const key = createHmac('sha256', apiKey).update('weread-book-metadata-cache-v3').digest();
  try {
    if (process.argv[2] === 'pack') pack(directory, archive, key);
    else if (process.argv[2] === 'unpack') unpack(directory, archive, key);
  } catch {
    // A corrupt archive, key rotation, or I/O errors leave sync able to refetch.
    console.log('Book metadata cache unavailable; continuing without it');
  }
}
