/* eslint-disable @typescript-eslint/no-explicit-any */
import { createDecipheriv } from 'crypto';

import {
  DEFAULT_ORIGIN,
  DEF_MEDIA_HOST,
  extractMessageContent,
  getContentType,
  getMediaKeys,
  getUrlFromDirectPath,
} from '@whiskeysockets/baileys';

const AES_BLOCK_BYTES = 16;

function mediaUrl(media: any): string | undefined {
  if (!media.directPath) return media.url || undefined;
  const host = media.url && URL.canParse(media.url) ? new URL(media.url).host : DEF_MEDIA_HOST;
  return getUrlFromDirectPath(media.directPath, host);
}

/**
 * Download and decrypt the media of a WhatsApp message.
 *
 * Replaces Baileys' downloadMediaMessage, which pipes the HTTP body into its
 * decryption stream without an error listener: a connection reset during the
 * download is then an unhandled 'error' event that kills the process, and no
 * caller can catch it. Reading the whole body first makes it a rejection.
 */
export async function downloadMediaBuffer(msg: any): Promise<Buffer> {
  const content = extractMessageContent(msg?.message);
  const contentType = getContentType(content);
  const media = contentType ? (content as any)[contentType] : undefined;
  const url = media && typeof media === 'object' ? mediaUrl(media) : undefined;
  if (!contentType || !url) throw new Error('message has no downloadable media');

  const { cipherKey, iv } = await getMediaKeys(media.mediaKey, contentType.replace('Message', '') as any);
  const response = await fetch(url, { headers: { Origin: DEFAULT_ORIGIN } });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error(`media download failed with status ${response.status}`);
  }
  const body = Buffer.from(await response.arrayBuffer());

  // The file is whole AES blocks followed by a 10-byte MAC, which is not a full block.
  const encrypted = body.subarray(0, body.length - (body.length % AES_BLOCK_BYTES));
  const decipher = createDecipheriv('aes-256-cbc', cipherKey, iv);
  return Buffer.concat([decipher.update(encrypted), decipher.final()]);
}
