import test from 'node:test';
import assert from 'node:assert/strict';
import { createCipheriv, randomBytes } from 'node:crypto';

import { getMediaKeys } from '@whiskeysockets/baileys';

import { downloadMediaBuffer } from './media_download.js';

const MAC_BYTES = 10;

async function encryptedFile(plain: Buffer, mediaKey: Buffer, type: 'image' | 'audio'): Promise<Buffer> {
  const { cipherKey, iv } = await getMediaKeys(mediaKey, type);
  const cipher = createCipheriv('aes-256-cbc', cipherKey, iv);
  return Buffer.concat([cipher.update(plain), cipher.final(), randomBytes(MAC_BYTES)]);
}

async function withFetch<T>(stub: (url: string) => Response, run: () => Promise<T>): Promise<T> {
  const original = globalThis.fetch;
  globalThis.fetch = (async (url: unknown) => stub(String(url))) as typeof fetch;
  try {
    return await run();
  } finally {
    globalThis.fetch = original;
  }
}

test('a connection reset halfway through a download rejects instead of crashing the bridge', { timeout: 30_000 }, async () => {
  const mediaKey = randomBytes(32);
  const file = await encryptedFile(randomBytes(4096), mediaKey, 'image');
  let pulls = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      pulls += 1;
      if (pulls === 1) controller.enqueue(new Uint8Array(file.subarray(0, 1024)));
      else controller.error(new TypeError('terminated'));
    },
  });

  await withFetch(() => new Response(body), async () => {
    await assert.rejects(
      downloadMediaBuffer({ message: { imageMessage: { url: 'https://media.example.test/file', mediaKey } } }),
      /terminated/,
    );
  });
});

test('downloads and decrypts media from its direct path', async () => {
  const mediaKey = randomBytes(32);
  // Sizes around the AES block boundary exercise padding and the trailing MAC.
  for (const size of [1, 15, 16, 17, 5000]) {
    const plain = randomBytes(size);
    const file = await encryptedFile(plain, mediaKey, 'audio');
    const urls: string[] = [];
    const result = await withFetch(
      (url) => {
        urls.push(url);
        return new Response(new Uint8Array(file));
      },
      () => downloadMediaBuffer({
        message: {
          audioMessage: { url: 'https://media.example.test/other', directPath: '/v/synthetic', mediaKey },
        },
      }),
    );
    assert.deepEqual(result, plain);
    assert.deepEqual(urls, ['https://media.example.test/v/synthetic']);
  }
});

test('reads media inside a disappearing-message wrapper', async () => {
  const mediaKey = randomBytes(32);
  const plain = randomBytes(100);
  const file = await encryptedFile(plain, mediaKey, 'image');
  const imageMessage = { url: 'https://media.example.test/file', mediaKey };
  const result = await withFetch(
    () => new Response(new Uint8Array(file)),
    () => downloadMediaBuffer({ message: { ephemeralMessage: { message: { imageMessage } } } }),
  );
  assert.deepEqual(result, plain);
});

test('an HTTP error, a message without media and a missing key are rejected', async () => {
  const mediaKey = randomBytes(32);
  const imageMessage = { url: 'https://media.example.test/file', mediaKey };
  await withFetch(() => new Response('gone', { status: 410 }), async () => {
    await assert.rejects(downloadMediaBuffer({ message: { imageMessage } }));
    await assert.rejects(downloadMediaBuffer({ message: { conversation: 'synthetic' } }));
    await assert.rejects(downloadMediaBuffer({}));
  });
  await withFetch(() => new Response('data'), async () => {
    await assert.rejects(downloadMediaBuffer({ message: { imageMessage: { url: imageMessage.url } } }));
  });
});
